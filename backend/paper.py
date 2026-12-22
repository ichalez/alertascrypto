"""
Registro SIMULADO de la regla RSI 30/70 -> 50 en BTCUSDT 5m. No ejecuta órdenes.

Reglas (fijas a propósito: si se cambian a mitad, el registro deja de valer):
  - LARGO cuando el RSI-14 cruza por debajo de 30; CORTO cuando cruza por encima de 70.
  - Se cierra cuando el RSI vuelve a pasar de 50. Una posición a la vez. Sin stop
    (el del 3 % se calcula en paralelo a partir del máximo en contra).
  - Precio de entrada/salida: el bid/ask real de Binance PAPER_DELAY segundos después
    del cierre de la vela (compra al ask, vende al bid), para imitar que operas a mano.

Va aparte de monitor.py: ni usa ni modifica las alarmas, los umbrales ni el "running".
"""
import os
import csv
import io
import math
import time
import asyncio
import logging

import httpx

from . import store, notify
from .indicators import rsi_series
from .monitor import DATA_BASE, _in_quiet_hours

log = logging.getLogger("paper")

ENABLED = os.environ.get("PAPER_ENABLED", "1") == "1"
DELAY = float(os.environ.get("PAPER_DELAY", "20"))

SYMBOL = "BTCUSDT"
INTERVAL_MS = 5 * 60 * 1000
PERIOD, LOW, HIGH, EXIT = 14, 30.0, 70.0, 50.0
REVIEW_AT = 300       # operaciones antes de sacar conclusiones
SAFETY_SL = 3.0       # % stop de emergencia que se calcula en paralelo, solo para comparar
MIN_MEAN = 0.02       # % medio neto mínimo por operación

PATH = os.path.join(store.DATA_DIR, "paper.json")
FIELDS = ["id", "side", "signal_time", "entry_time", "entry", "entry_rsi", "exit_time",
          "exit", "exit_rsi", "pct", "mae_pct", "late"]


def load():
    return store._read_json(PATH, {"last_candle": None, "position": None, "trades": []})


def save(st):
    store._write_json(PATH, st)


# ----------------------- Lógica pura (sin red) -----------------------
def wants_exit(side, rsi):
    return rsi > EXIT if side == "long" else rsi < EXIT


def wants_entry(prev_rsi, rsi):
    """Solo al CRUZAR, para no entrar a mitad de zona al arrancar el servicio."""
    if prev_rsi is None:
        return None
    if rsi < LOW <= prev_rsi:
        return "long"
    if rsi > HIGH >= prev_rsi:
        return "short"
    return None


def pct(side, entry, exit_):
    r = (exit_ / entry - 1) * 100
    return r if side == "long" else -r


def adverse(side, entry, high, low):
    """% máximo en contra dentro de una vela (>= 0)."""
    return max(0.0, -pct(side, entry, low if side == "long" else high))


def stats(trades):
    """Las operaciones 'late' (servicio caído al salir) se cuentan aparte."""
    r = [t["pct"] for t in trades if not t["late"]]
    n = len(r)
    out = {"n": n, "late": len(trades) - n, "review_at": REVIEW_AT}
    if not n:
        return out
    mean = sum(r) / n
    out.update(win_pct=round(100 * sum(x > 0 for x in r) / n, 1), mean_pct=round(mean, 4),
               total_pct=round(sum(r), 2), worst_pct=round(min(r), 2),
               worst_mae_pct=round(max(t["mae_pct"] for t in trades), 2))
    sl = [-SAFETY_SL if t["mae_pct"] >= SAFETY_SL else t["pct"] for t in trades if not t["late"]]
    out["mean_with_sl3_pct"] = round(sum(sl) / n, 4)
    if n > 1:
        se = math.sqrt(sum((x - mean) ** 2 for x in r) / (n - 1)) / math.sqrt(n)
        out["ci95_pct"] = [round(mean - 1.96 * se, 4), round(mean + 1.96 * se, 4)]
    if n < REVIEW_AT:
        out["verdict"] = f"Aún no: {n}/{REVIEW_AT}"
    elif mean <= MIN_MEAN:
        out["verdict"] = "Descartar: no supera el mínimo"
    elif out["ci95_pct"][0] <= 0:
        out["verdict"] = "No concluyente: aún puede ser suerte"
    else:
        out["verdict"] = "Ventaja positiva hasta ahora"
    return out


# ----------------------- Red -----------------------
async def _klines(client):
    r = await client.get(f"{DATA_BASE}/api/v3/klines",
                         params={"symbol": SYMBOL, "interval": "5m", "limit": 500}, timeout=12)
    r.raise_for_status()
    now = time.time() * 1000
    return [{"t": k[0], "high": float(k[2]), "low": float(k[3]), "close": float(k[4])}
            for k in r.json() if k[0] + INTERVAL_MS <= now]


async def _quote(client):
    r = await client.get(f"{DATA_BASE}/api/v3/ticker/bookTicker",
                         params={"symbol": SYMBOL}, timeout=12)
    r.raise_for_status()
    q = r.json()
    return float(q["bidPrice"]), float(q["askPrice"])


async def _tell(client, text):
    cfg = store.get_config()
    if not cfg.get("channels", {}).get("telegram") or _in_quiet_hours(cfg.get("schedule", {})):
        return
    tg = cfg.get("telegram", {})
    await notify.send_telegram(client, tg.get("token"), tg.get("chat_id"), text)


def _hhmm(ts):
    return time.strftime("%d/%m %H:%M", time.localtime(ts))


# ----------------------- Un paso por vela cerrada -----------------------
async def step(client, candles, sleep=asyncio.sleep):
    """Procesa las velas nuevas. Devuelve True si había alguna."""
    st = load()
    last = candles[-1]["t"]
    if st["last_candle"] is not None and last <= st["last_candle"]:
        return False
    rsis = rsi_series([c["close"] for c in candles], PERIOD)
    new = [i for i, c in enumerate(candles)
           if st["last_candle"] is None or c["t"] > st["last_candle"]]
    if st["last_candle"] is None:
        new = new[-1:]
    rsi, prev = rsis[-1], rsis[-2]
    close_ts = (last + INTERVAL_MS) / 1000

    pos = st["position"]
    exit_now, late = False, False
    if pos:
        for i in new:
            pos["mae_pct"] = max(pos["mae_pct"],
                                 adverse(pos["side"], pos["entry"], candles[i]["high"], candles[i]["low"]))
        hits = [i for i in new if wants_exit(pos["side"], rsis[i])]
        exit_now = bool(hits)
        late = exit_now and hits[0] != len(candles) - 1
    # si el servicio arranca tarde respecto al cierre, no se inventa una entrada
    fresh = time.time() - close_ts < 60
    side = wants_entry(prev, rsi) if (fresh and (not pos or exit_now)) else None

    msgs = []
    if exit_now or side:
        await sleep(max(0.0, close_ts + DELAY - time.time()))
        bid, ask = await _quote(client)
        now = int(time.time())
        if exit_now:
            px = bid if pos["side"] == "long" else ask
            t = {**pos, "exit_time": now, "exit": px, "exit_rsi": round(rsi, 1),
                 "pct": round(pct(pos["side"], pos["entry"], px), 4),
                 "mae_pct": round(pos["mae_pct"], 4), "late": late or not fresh}
            st["trades"].append(t)
            st["position"] = None
            s = stats(st["trades"])
            msgs.append(
                f"{'✅' if t['pct'] > 0 else '❌'} SIMULADO BTC · CERRAR {'LARGO' if t['side'] == 'long' else 'CORTO'}\n"
                f"{t['entry']:.2f} → {px:.2f}  ({t['pct']:+.3f} %)"
                + ("\n⚠️ Cierre tardío: no cuenta en la media" if t["late"] else "")
                + (f"\nLlevas {s['n']}/{REVIEW_AT} · aciertos {s['win_pct']:.0f} % · media {s['mean_pct']:+.3f} %"
                   if s["n"] else ""))
        if side:
            px = ask if side == "long" else bid
            st["position"] = {"id": len(st["trades"]) + 1, "side": side, "signal_time": int(close_ts),
                              "entry_time": now, "entry": px, "entry_rsi": round(rsi, 1), "mae_pct": 0.0}
            msgs.append(f"📝 SIMULADO BTC · ABRIR {'LARGO' if side == 'long' else 'CORTO'}\n"
                        f"Entrada {px:.2f} · RSI {rsi:.1f}\nSalida: cuando el RSI vuelva a 50, ganando o perdiendo.\n"
                        f"Stop de emergencia (solo referencia, {SAFETY_SL:g} %): {px * (1 - SAFETY_SL / 100 if side == 'long' else 1 + SAFETY_SL / 100):.2f}")
    st["last_candle"] = last
    save(st)   # guardar antes de avisar: un fallo de Telegram no debe duplicar operaciones
    for m in msgs:
        log.info(m.replace("\n", " | "))
        await _tell(client, m)
    return True


async def run_paper():
    if not ENABLED:
        log.info("Registro simulado desactivado (PAPER_ENABLED=0)")
        return
    log.info("Registro simulado arrancado")
    async with httpx.AsyncClient() as client:
        while True:
            wait = 5.0   # reintento corto si falla o la vela aún no está publicada
            try:
                await step(client, await _klines(client))
                now = time.time()
                st = load()
                nxt = (st["last_candle"] + 2 * INTERVAL_MS) / 1000 + 2
                wait = max(5.0, nxt - now)
            except Exception as e:  # noqa: BLE001
                log.error("ciclo: %s", e)
            await asyncio.sleep(wait)


# ----------------------- Para la API -----------------------
def summary():
    st = load()
    return {"rule": "BTCUSDT 5m · RSI14 30/70 → 50 · sin stop", "delay_s": DELAY,
            "position": st["position"], "stats": stats(st["trades"]),
            "last_trades": st["trades"][-20:][::-1]}


def to_csv():
    buf = io.StringIO()
    w = csv.DictWriter(buf, FIELDS)
    w.writeheader()
    for t in load()["trades"]:
        row = {k: t[k] for k in FIELDS}
        for k in ("signal_time", "entry_time", "exit_time"):
            row[k] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(row[k]))
        w.writerow(row)
    return buf.getvalue()
