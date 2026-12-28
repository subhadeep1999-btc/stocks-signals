"""System 6 - EHO stock scanner: your TradingView indicator "EMA + Hilega + Order Block Signals" (EHO), run on Indian stocks.
Signals only: it never places an order. A separate file: delete system6.py and the bot simply stops offering System 6.

WHAT IT DOES (Mon-Fri)
  1. STOCK LIST   Every NSE stock is filtered by: last close price, last full-day volume, beta against NIFTY 50.
                  The list is rebuilt once a day after the market closes and saved in the bot's memory.
  2. STRATEGY     Your EHO settings, on 1-hour and 4-hour candles (NSE: 4h candles are 9:15-13:15 and 13:15-15:30):
                  Defaults = your TradingView screenshots: EMA signal (20 EMA of the low; candle opens below it and closes above it)
                  AND EMA crossover signal (EMA1 crosses EMA2), both ticked and "minimum signals" 0 = they must agree,
                  + trend rule (no BUY while EMA1 < EMA2) + ADX filter (ADX below 31),
                  or the "candle across both EMAs" exception (BUY*, type C). Cooldown 3 candles. SELL side OFF.
  3. LISTS        1h list at 10:15 ... 15:15, 4h list at 13:15 and 16:00 (all changeable). Highest beta first.
                  Each line: stock, close price, candle size (high - low), body size (open to close), in points.
  4. TRADES       bought NAME [price]  ->  exit watch on the 1h chart (Hilega: white RSI crosses below the green price line),
                  plus a morning update. out NAME stops it.
  5. CHARTS       Each list comes with a chart per stock (last 150 candles, both EMAs, BUY signals, order blocks). chart NAME sends one on request.
  6. SETTINGS     settings -> numbered list; "3 150000" changes setting 3; help -> commands; status -> what is going on.

Messages: help | settings | <number> <value> | reset all | status | stocks | scan now | rebuild | list | chart <name> [4h] | bought <name> [price] | out <name>
"""
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import requests

import fyers_daily as FD
import watchlist as W
from fyers_daily import IST, env

LABEL = "System 6 - EHO stock scanner (1h / 4h lists)"
DESC = ("scans high-beta stocks inside your price and volume range with your EHO strategy and sends the 1-hour and 4-hour BUY lists, "
        "with an exit watch for stocks you bought. Send settings to see and change everything")
NORM = lambda s: s.strip().upper()
WAIT_FOR_CANDLE = None                                       # set by tsi_stocks.py (not used here)
LINE = "━━━━━━━━━━━━━━━━"
PACE = float(env("S6_PACE_SECONDS", "0.35"))                 # seconds between two FYERS calls (FYERS allows about 10 a second)
HIST_DAYS = int(env("S6_HIST_DAYS", "95"))                   # calendar days of 60m candles (FYERS gives at most 100 per request)
BUILD_BUDGET_NIGHT = int(env("S6_BUILD_BUDGET_SEC", "840"))  # seconds one run may spend on building the stock list after the close
BUILD_BUDGET_DAY = int(env("S6_BUILD_BUDGET_DAY_SEC", "200"))
SESSION_START, SESSION_END = 9 * 60 + 15, 15 * 60 + 30
LAST_1H_START = 15 * 60 + 15
NIFTY = "NSE:NIFTY50-INDEX"
BETA_DAYS = 250
EARLY_SEC = int(env("S6_EARLY_SEC", "420"))                 # a run may start up to 7 minutes before the list time and then waits for the candle
FAST_GAP = float(env("S6_FAST_GAP", "0.16"))                # seconds between FYERS calls when several are made at once (about 8 a second)
FAST_WORKERS = 3

# ----------------------------------------------------------------------------------------------------------------------
# SETTINGS  (the number of a setting never changes: new ones are only added at the end)
# (group, key, label, kind, default, help, choices)   kind: bool | int | float | choice | times
# ----------------------------------------------------------------------------------------------------------------------
_RAW = [
    ("STOCK FILTERS (which stocks are scanned)", [
        ("pmin", "Minimum close price (Rs)", "float", 1000.0, "last closing price must be at least this", None),
        ("pmax", "Maximum close price (Rs)", "float", 2500.0, "last closing price must be at most this", None),
        ("vmin", "Minimum daily volume (shares)", "float", 100000.0, "volume of the last full day. 100000 = 1 lakh", None),
        ("vmax", "Maximum daily volume (0 = no limit)", "float", 0.0, "0 means no upper limit", None),
        ("bmin", "Minimum beta", "float", 1.0, "beta against NIFTY 50 (1 year of daily moves)", None),
        ("bmax", "Maximum beta (0 = no limit)", "float", 0.0, "0 means no upper limit", None),
    ]),
    ("LISTS AND TIMES", [
        ("sort", "Sort each list by", "choice", "beta", "highest first", {"beta": "beta", "candle": "candle size (high - low)", "body": "body size (open to close)"}),
        ("t1h", "1-hour list times (IST)", "times", "10:15,11:15,12:15,13:15,14:15,15:15", "the 1h candle that closed at that time is checked. Several times with commas. none = off", None),
        ("t4h", "4-hour list times (IST)", "times", "13:15,16:00", "13:15 = first 4h candle (9:15-13:15) just closed, 16:00 = last one (13:15-15:30). none = off", None),
        ("mode", "List shows", "choice", "new", "new = stocks that gave a signal on that candle, all = every stock now in a buy (or sell) state",
         {"new": "new signal on that candle", "all": "all stocks currently in the state"}),
        ("empty", "Send a message when nothing is found", "bool", True, "on = you get 'no stock' lines too, off = silence", None),
    ]),
    ("BUY AND SELL", [
        ("buy_on", "BUY side ON", "bool", True, "BUY signals and BUY exit", None),
        ("sell_on", "SELL side ON", "bool", False, "SELL signals and SELL exit", None),
        ("cool", "Do not repeat a same-side signal within N candles", "int", 3, "0 = no cooldown", None),
    ]),
    ("EMA SIGNAL", [
        ("use_ema", "Use EMA signal", "bool", True, "the main entry signal", None),
        ("ema_len", "EMA length", "int", 20, "", None),
        ("ema_src", "EMA source", "choice", "low", "price used for the EMA", {"open": "open", "high": "high", "low": "low", "close": "close"}),
        ("ema_mode", "EMA signal type", "choice", "1", "how the candle must act on the EMA",
         {"1": "candle opens below the EMA and closes above it", "2": "close crosses the EMA", "3": "green candle closes above the EMA"}),
    ]),
    ("EMA 2 AND TREND RULE", [
        ("ema2_len", "EMA 2 length", "int", 50, "", None),
        ("ema2_src", "EMA 2 source", "choice", "low", "", {"open": "open", "high": "high", "low": "low", "close": "close"}),
        ("use_x", "Use EMA crossover signal", "bool", True, "a second entry signal: EMA 1 crosses above EMA 2 (type: setting 22). With 29 = 0 both signals must agree", None),
        ("x_type", "Crossover type", "choice", "1", "", {"1": "EMA 1 crosses EMA 2", "2": "price crosses EMA 2"}),
        ("trend_on", "Trend rule", "bool", True, "no BUY while EMA 1 is below EMA 2 (downtrend), no SELL while above", None),
        ("gap_exc", "Exception 1: allow when the EMA gap is small", "bool", False, "still allow the signal against the trend if the gap between EMA 1 and EMA 2 is small", None),
        ("gap_unit", "Gap unit", "choice", "percent", "", {"percent": "percent of price", "points": "points"}),
        ("gap_max", "Gap limit", "float", 5.0, "allowed when the gap is at most this many percent / points", None),
        ("bar_exc", "Exception 2: candle across both EMAs", "bool", True, "a candle across both EMAs gives a signal even against the trend (BUY*)", None),
        ("bar_type", "Candle across both EMAs: type", "choice", "C", "",
         {"A": "opens below the lower EMA and closes above the higher one", "B": "opens between the two EMAs and closes above the higher one", "C": "either A or B"}),
    ]),
    ("SIGNAL AGREEMENT (only matters if the crossover signal is ON)", [
        ("min_sig", "Minimum signals that must agree", "int", 0, "0 = all ticked ones (EMA signal and crossover)", None),
        ("win", "Max gap in candles between the two signals", "int", 0, "0 = same candle", None),
    ]),
    ("ADX FILTER", [
        ("use_adx", "Use ADX filter", "bool", True, "signals are dropped when ADX fails the test below", None),
        ("adx_len", "ADX: DI length", "int", 14, "", None),
        ("adx_smooth", "ADX: smoothing", "int", 14, "", None),
        ("adx_level", "ADX level", "float", 31.0, "", None),
        ("adx_mode", "Keep signals when ADX is", "choice", "below", "", {"below": "below the level", "above": "above the level"}),
    ]),
    ("EXIT (HILEGA)", [
        ("exit_on", "Hilega exit ON", "bool", True, "BUY exits when the white RSI crosses below the green price line (SELL: above)", None),
        ("rsi_len", "RSI length", "int", 9, "", None),
        ("price_len", "Price line (EMA of RSI) length", "int", 3, "", None),
    ]),
    ("CHARTS AND ORDER BLOCKS", [
        ("chart_on", "Send a chart with every list", "bool", True, "one picture per stock in the list: candles, both EMAs, BUY signals, order blocks", None),
        ("chart_n", "Candles in each chart", "int", 150, "30 to 300", None),
        ("chart_max", "Charts per list (0 = none)", "int", 8, "highest beta first; the rest of the list stays as text", None),
        ("ob_len", "Order block swing size", "int", 10, "same as your indicator", None),
        ("ob_keep", "Active order blocks to keep", "int", 20, "same as your indicator", None),
        ("ob_hist", "Keep used-up order blocks on the chart", "bool", True, "bullish used-up = green, bearish used-up = red", None),
    ]),
]

SETTINGS = []                                                # list of dicts, number = position + 1
for _g, _items in _RAW:
    for _k, _label, _kind, _def, _help, _ch in _items:
        SETTINGS.append({"n": len(SETTINGS) + 1, "group": _g, "key": _k, "label": _label, "kind": _kind, "default": _def, "help": _help, "choices": _ch})
BY_KEY = {s["key"]: s for s in SETTINGS}
BY_NUM = {s["n"]: s for s in SETTINGS}
MIN_VALUE = {"ema_len": 1, "ema2_len": 1, "adx_len": 1, "adx_smooth": 1, "rsi_len": 2, "price_len": 1, "cool": 0, "min_sig": 0, "win": 0,
             "pmin": 0, "pmax": 0, "vmin": 0, "vmax": 0, "bmin": -10, "bmax": 0, "gap_max": 0, "adx_level": 0, "chart_n": 30, "chart_max": 0, "ob_len": 1, "ob_keep": 1}


def s6(st):
    S = st.setdefault("s6", {})
    S.setdefault("cfg", {})
    S.setdefault("trades", {})
    S.setdefault("jobs", [])
    S.setdefault("sent", [])
    S.setdefault("seen", [])
    return S


def cfg(S):
    return {s["key"]: S["cfg"].get(s["key"], s["default"]) for s in SETTINGS}


def fmt_num(v):
    if isinstance(v, bool):
        return "ON" if v else "OFF"
    if isinstance(v, (int, float)):
        return str(int(v)) if float(v) == int(v) else ("%.4f" % v).rstrip("0").rstrip(".")
    return str(v)


def show_value(item, v):
    k = item["kind"]
    if k == "bool":
        return "ON" if v else "OFF"
    if k == "times":
        return v if v else "none"
    if k == "choice":
        return "%s" % v
    return fmt_num(v)


def parse_value(item, text):
    """-> new value, or raises ValueError with a short reason."""
    t = text.strip()
    kind = item["kind"]
    if kind == "bool":
        low = t.lower()
        if low in ("on", "yes", "y", "true", "1", "enable", "enabled"):
            return True
        if low in ("off", "no", "n", "false", "0", "disable", "disabled"):
            return False
        raise ValueError("send on or off")
    if kind in ("int", "float"):
        try:
            v = float(t.replace(",", ""))
        except ValueError:
            raise ValueError("send a number")
        if kind == "int":
            v = int(round(v))
        lo = MIN_VALUE.get(item["key"], 0)
        if v < lo:
            raise ValueError("must be %s or more" % fmt_num(lo))
        if item["key"] == "adx_level" and v > 100:
            raise ValueError("ADX level is 0 to 100")
        return v
    if kind == "choice":
        low = t.lower()
        for ck in item["choices"]:
            if low == ck.lower():
                return ck
        for ck, desc in item["choices"].items():
            if low and desc.lower().startswith(low):
                return ck
        raise ValueError("choose one of: " + ", ".join(item["choices"]))
    if kind == "times":
        if t.lower() in ("none", "off", "-", "no"):
            return ""
        out = []
        for p in re.split(r"[,\s;]+", t):
            if not p:
                continue
            m = re.fullmatch(r"(\d{1,2}):?(\d{2})", p)
            if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
                raise ValueError("send times like 10:15,11:15 (24-hour clock)")
            out.append("%02d:%02d" % (int(m.group(1)), int(m.group(2))))
        if not out:
            raise ValueError("send times like 10:15,11:15 or none")
        return ",".join(sorted(set(out)))
    raise ValueError("unknown setting type")


def example_for(item):
    n, k = item["n"], item["kind"]
    if k == "bool":
        return "%d %s" % (n, "off" if item["default"] else "on")
    if k == "choice":
        keys = list(item["choices"])
        alt = next((c for c in keys if c != item["default"]), keys[0])
        return "%d %s" % (n, alt)
    if k == "times":
        return "%d 10:15,12:15" % n
    return "%d %s" % (n, fmt_num(item["default"] * 2 if item["default"] else 5))


def settings_text(S):
    C = cfg(S)
    lines = ["⚙️ SYSTEM 6 · SETTINGS", LINE,
             "To change one: send  number value  (example below each line).",
             "reset all = every setting back to the starting values.", ""]
    group = None
    for it in SETTINGS:
        if it["group"] != group:
            group = it["group"]
            lines.append("")
            lines.append("▶ " + group)
        v = C[it["key"]]
        mark = "" if v == it["default"] else "  ✎"
        lines.append("%d · %s: %s%s" % (it["n"], it["label"], show_value(it, v), mark))
        extra = it["help"]
        if it["kind"] == "choice":
            extra = (extra + " · " if extra else "") + " · ".join("%s = %s" % (k, d) for k, d in it["choices"].items())
        lines.append("    ↳ %s%s" % (extra + ". " if extra else "", "Change: " + example_for(it)))
    lines.append("")
    lines.append("✎ = different from the starting value.")
    return "\n".join(lines)


def help_text():
    return ("📖 SYSTEM 6 · HELP\n%s\n"
            "WHAT YOU RECEIVE (Mon-Fri, automatic)\n"
            "  1h BUY list at 10:15, 11:15, 12:15, 13:15, 14:15, 15:15\n"
            "  4h BUY list at 13:15 and 16:00\n"
            "  Each line: stock · close price · candle size · body size (points). Highest beta first.\n"
            "  A chart for each stock (candles, both EMAs, BUY signals, order blocks).\n"
            "  A morning update for stocks you bought, and an EXIT message when the Hilega exit comes.\n\n"
            "COMMANDS\n"
            "  settings        → every setting, numbered, with its value\n"
            "  3 150000        → change setting 3 (number, space, value)\n"
            "  reset all       → all settings back to the starting values\n"
            "  status          → what the scanner is doing, next list times\n"
            "  stocks          → the stocks that pass your filters now (highest beta first)\n"
            "  scan now        → send the latest 1h and 4h lists at the next run\n"
            "  rebuild         → rebuild the stock list at the next run\n"
            "  bought RELIANCE        → start the exit watch (entry = last signal's close)\n"
            "  bought RELIANCE 1245.5 → same, with your own entry price\n"
            "  out RELIANCE    → stop the watch\n"
            "  chart RELIANCE  → chart of any stock (add 4h for the 4-hour chart)\n"
            "  list            → stocks you are watching\n"
            "  help            → this message\n"
            "  system 1 / 2 / 5 / 6 → switch system\n\n"
            "Messages are read at the next run (a few minutes to an hour)." % LINE)


# ----------------------------------------------------------------------------------------------------------------------
# small helpers
# ----------------------------------------------------------------------------------------------------------------------
def num(x, d=2):
    return ("{:,.%df}" % d).format(x)


def hm(ts):
    return datetime.fromtimestamp(ts, IST).strftime("%H:%M")


def stamp(ts):
    return datetime.fromtimestamp(ts, IST).strftime("%d %b %H:%M")


def mins(ts):
    d = datetime.fromtimestamp(ts, IST)
    return d.hour * 60 + d.minute


def day_of(ts):
    return datetime.fromtimestamp(ts, IST).strftime("%Y-%m-%d")


def fyers_sym(sym):
    return "NSE:%s-EQ" % sym


def short_sym(full):
    m = re.match(r"^NSE:(.+)-EQ$", full or "")
    return m.group(1) if m else (full or "")


def sym_of(c):
    return c[0]


# ----------------------------------------------------------------------------------------------------------------------
# maths (same as TradingView's ta.ema / ta.rma / ta.rsi / ta.dmi)
# ----------------------------------------------------------------------------------------------------------------------
def ema_series(values, n):
    out, e, k = [None] * len(values), None, 2.0 / (n + 1)
    for i, v in enumerate(values):
        if v is None:
            continue
        e = v if e is None else e + k * (v - e)
        out[i] = e
    return out


def rma_series(values, n):
    out, win, prev = [None] * len(values), [], None
    for i, v in enumerate(values):
        if v is None:
            continue
        if prev is None:
            win.append(v)
            if len(win) == n:
                prev = sum(win) / n
                out[i] = prev
        else:
            prev = (v + (n - 1) * prev) / n
            out[i] = prev
    return out


def wilder_rsi(closes, n):
    out = [None] * len(closes)
    if len(closes) <= n:
        return out
    up = [max(closes[i] - closes[i - 1], 0.0) for i in range(1, len(closes))]
    dn = [max(closes[i - 1] - closes[i], 0.0) for i in range(1, len(closes))]
    ag, al = sum(up[:n]) / n, sum(dn[:n]) / n
    for i in range(n, len(closes)):
        if i > n:
            ag = (ag * (n - 1) + up[i - 1]) / n
            al = (al * (n - 1) + dn[i - 1]) / n
        out[i] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    return out


def adx_series(H, L, Cl, dlen, slen):
    n = len(H)
    tr, pdm, mdm = [None] * n, [None] * n, [None] * n
    for i in range(n):
        tr[i] = H[i] - L[i] if i == 0 else max(H[i] - L[i], abs(H[i] - Cl[i - 1]), abs(L[i] - Cl[i - 1]))
        if i > 0:
            up, dn = H[i] - H[i - 1], -(L[i] - L[i - 1])
            pdm[i] = up if (up > dn and up > 0) else 0.0
            mdm[i] = dn if (dn > up and dn > 0) else 0.0
    trr, pr, mr = rma_series(tr, dlen), rma_series(pdm, dlen), rma_series(mdm, dlen)
    plus, minus = [None] * n, [None] * n
    lp = lm = None
    for i in range(n):
        if trr[i] is not None and trr[i] != 0 and pr[i] is not None:
            lp = 100.0 * pr[i] / trr[i]
        if trr[i] is not None and trr[i] != 0 and mr[i] is not None:
            lm = 100.0 * mr[i] / trr[i]
        plus[i], minus[i] = lp, lm                       # fixnan: carry the last value
    dx = [None] * n
    for i in range(n):
        if plus[i] is not None and minus[i] is not None:
            s = plus[i] + minus[i]
            dx[i] = abs(plus[i] - minus[i]) / (1.0 if s == 0 else s)
    return [None if v is None else 100.0 * v for v in rma_series(dx, slen)]


# ----------------------------------------------------------------------------------------------------------------------
# candles: 60m rows from FYERS, and 4h candles built from them (NSE: 9:15-13:15 and 13:15-15:30)
# ----------------------------------------------------------------------------------------------------------------------
def bar_end(t):
    return t + 3600 if mins(t) < LAST_1H_START else t + 900


def prep60(raw, now_ts):
    seen = {}
    for c in raw:
        seen[int(c[0])] = c
    rows = []
    for t in sorted(seen):
        c = seen[t]
        m = mins(t)
        if not (SESSION_START <= m < SESSION_END):
            continue
        end = bar_end(t)
        if end > now_ts:
            continue
        rows.append({"t": t, "end": end, "o": float(c[1]), "h": float(c[2]), "l": float(c[3]), "c": float(c[4]),
                     "v": float(c[5]) if len(c) > 5 and c[5] is not None else 0.0})
    return rows


def agg4h(rows60):
    groups, order = {}, []
    for r in rows60:
        k = (day_of(r["t"]), 0 if mins(r["t"]) < 13 * 60 + 15 else 1)
        if k not in groups:
            groups[k] = []
            order.append(k)
        groups[k].append(r)
    out = []
    for k in order:
        g = groups[k]
        need = 4 if k[1] == 0 else 3                     # 9:15 10:15 11:15 12:15  |  13:15 14:15 15:15
        if len(g) != need:
            continue
        out.append({"t": g[0]["t"], "end": g[-1]["end"], "o": g[0]["o"], "h": max(x["h"] for x in g), "l": min(x["l"] for x in g),
                    "c": g[-1]["c"], "v": sum(x["v"] for x in g)})
    return out


def target_end(tf, ts):
    """End time (epoch) of the candle that a list sent at time ts is about. None when no candle had closed yet that day."""
    d = datetime.fromtimestamp(ts, IST)
    day = d.replace(hour=0, minute=0, second=0, microsecond=0)

    def at(h, m):
        return int(day.replace(hour=h, minute=m).timestamp())
    ends = [at(10, 15), at(11, 15), at(12, 15), at(13, 15), at(14, 15), at(15, 15), at(15, 30)] if tf == "1h" else [at(13, 15), at(15, 30)]
    ok = [e for e in ends if e <= ts]
    return ok[-1] if ok else None


# ----------------------------------------------------------------------------------------------------------------------
# the strategy (your EHO indicator)
# ----------------------------------------------------------------------------------------------------------------------
def fire(bsE, bsX, useE, useX, minSig, win):
    used = (1 if useE else 0) + (1 if useX else 0)
    need = 0 if used == 0 else (used if minSig == 0 else min(minSig, used))
    if need == 1:
        return (useE and bsE == 0) or (useX and bsX == 0)
    if need == 2:
        return (bsX == 0 and bsE <= win) or (bsE == 0 and bsX <= win)
    return False


def analyse(rows, C):
    """Walks over the candles like the indicator does. Returns arrays: buy, sell (signals), exitL, exitS, inL, inS and the lines."""
    n = len(rows)
    if n < max(C["ema2_len"], 2 * C["adx_len"], C["rsi_len"] * 3) + 15:
        return None
    O, H, L, K = [r["o"] for r in rows], [r["h"] for r in rows], [r["l"] for r in rows], [r["c"] for r in rows]
    src = {"open": O, "high": H, "low": L, "close": K}
    e1, e2 = ema_series(src[C["ema_src"]], C["ema_len"]), ema_series(src[C["ema2_src"]], C["ema2_len"])
    adx = adx_series(H, L, K, C["adx_len"], C["adx_smooth"])
    rsi = wilder_rsi(K, C["rsi_len"])
    pl = ema_series(rsi, C["price_len"])
    R = {"buy": [False] * n, "sell": [False] * n, "exitL": [False] * n, "exitS": [False] * n, "inL": [False] * n, "inS": [False] * n,
         "str": [False] * n, "e1": e1, "e2": e2, "adx": adx, "rsi": rsi, "pl": pl}
    lastEb = lastEs = lastXb = lastXs = None
    lastBuy = lastSell = None
    inL = inS = False
    mode = C["ema_mode"]
    for i in range(n):
        e, f = e1[i], e2[i]
        eb = es = xb = xs = False
        if e is not None:
            if mode == "1":
                eb, es = O[i] < e and K[i] > e, O[i] > e and K[i] < e
            elif mode == "2":
                if i > 0 and e1[i - 1] is not None:
                    eb, es = K[i] > e and K[i - 1] <= e1[i - 1], K[i] < e and K[i - 1] >= e1[i - 1]
            else:
                eb, es = K[i] > e and K[i] > O[i], K[i] < e and K[i] < O[i]
        if C["use_x"] and i > 0 and e is not None and f is not None and e1[i - 1] is not None and e2[i - 1] is not None:
            if C["x_type"] == "1":
                xb, xs = e > f and e1[i - 1] <= e2[i - 1], e < f and e1[i - 1] >= e2[i - 1]
            else:
                xb, xs = K[i] > f and K[i - 1] <= e2[i - 1], K[i] < f and K[i - 1] >= e2[i - 1]
        lastEb = i if eb else lastEb
        lastEs = i if es else lastEs
        lastXb = i if xb else lastXb
        lastXs = i if xs else lastXs
        bsEb = i - lastEb if lastEb is not None else 9999
        bsEs = i - lastEs if lastEs is not None else 9999
        bsXb = i - lastXb if lastXb is not None else 9999
        bsXs = i - lastXs if lastXs is not None else 9999
        # trend rule and candle across both EMAs
        buyTrendOk = sellTrendOk = True
        strB = strS = False
        if e is not None and f is not None:
            lowE, hiE = min(e, f), max(e, f)
            gap = hiE - lowE
            gv = gap if C["gap_unit"] == "points" else (gap / K[i] * 100.0 if K[i] else None)
            small = gv is not None and gv <= C["gap_max"]
            if C["trend_on"]:
                buyTrendOk = (not e < f) or (C["gap_exc"] and small)
                sellTrendOk = (not e > f) or (C["gap_exc"] and small)
            if C["bar_exc"]:
                a_b, b_b = O[i] < lowE and K[i] > hiE, lowE <= O[i] <= hiE and K[i] > hiE
                a_s, b_s = O[i] > hiE and K[i] < lowE, lowE <= O[i] <= hiE and K[i] < lowE
                if C["bar_type"] == "A":
                    strB, strS = a_b, a_s
                elif C["bar_type"] == "B":
                    strB, strS = b_b, b_s
                else:
                    strB, strS = O[i] <= hiE and K[i] > hiE, O[i] >= lowE and K[i] < lowE
        a = adx[i]
        adxOk = (not C["use_adx"]) or (a is not None and ((a < C["adx_level"]) if C["adx_mode"] == "below" else (a > C["adx_level"])))
        useE, useX = C["use_ema"], C["use_x"]
        normalBuy = C["buy_on"] and adxOk and fire(bsEb, bsXb, useE, useX, C["min_sig"], C["win"]) and buyTrendOk
        normalSell = C["sell_on"] and adxOk and fire(bsEs, bsXs, useE, useX, C["min_sig"], C["win"]) and sellTrendOk
        strBuyNow = C["buy_on"] and adxOk and strB
        strSellNow = C["sell_on"] and adxOk and strS
        rawBuy, rawSell = normalBuy or strBuyNow, normalSell or strSellNow
        buySig = sellSig = False
        if rawBuy and not rawSell and (lastBuy is None or i - lastBuy > C["cool"]):
            buySig, lastBuy = True, i
        if rawSell and not rawBuy and (lastSell is None or i - lastSell > C["cool"]):
            sellSig, lastSell = True, i
        R["buy"][i], R["sell"][i] = buySig, sellSig
        R["str"][i] = (buySig and strBuyNow and not normalBuy) or (sellSig and strSellNow and not normalSell)
        dn = i > 0 and rsi[i] is not None and pl[i] is not None and rsi[i - 1] is not None and pl[i - 1] is not None and rsi[i] < pl[i] and rsi[i - 1] >= pl[i - 1]
        upx = i > 0 and rsi[i] is not None and pl[i] is not None and rsi[i - 1] is not None and pl[i - 1] is not None and rsi[i] > pl[i] and rsi[i - 1] <= pl[i - 1]
        if buySig:
            inL, inS = True, False
        elif sellSig:
            inS, inL = True, False
        else:
            if inL and dn:
                inL = False
                R["exitL"][i] = C["exit_on"]
            if inS and upx:
                inS = False
                R["exitS"][i] = C["exit_on"]
        R["inL"][i], R["inS"][i] = inL, inS
    return R


def hilega_cross(rows, C, side):
    """Indexes where the Hilega exit crossover happens for a trade of this side (1 BUY, -1 SELL)."""
    K = [r["c"] for r in rows]
    rsi = wilder_rsi(K, C["rsi_len"])
    pl = ema_series(rsi, C["price_len"])
    out = []
    for i in range(1, len(rows)):
        if None in (rsi[i], pl[i], rsi[i - 1], pl[i - 1]):
            continue
        if side == 1 and rsi[i] < pl[i] and rsi[i - 1] >= pl[i - 1]:
            out.append(i)
        if side == -1 and rsi[i] > pl[i] and rsi[i - 1] <= pl[i - 1]:
            out.append(i)
    return out


# ----------------------------------------------------------------------------------------------------------------------
# FYERS calls
# ----------------------------------------------------------------------------------------------------------------------
def history(token, sym, resolution, days):
    name = fyers_sym(sym) if not sym.startswith("NSE:") else sym
    for tries in range(4):
        try:
            return FD.history(token, name, resolution=resolution, days=days)
        except FD.RateLimited:
            if tries == 3:
                raise
            time.sleep(8 + 8 * tries)


def quotes(token, syms):
    """{SYMBOL: (last price, volume today)} for up to 50 stocks in one call."""
    base = getattr(FD, "DATA_BASE", None) or env("FYERS_DATA_BASE", "https://api-t1.fyers.in/data")
    app = getattr(FD, "APP_ID", None) or env("FYERS_APP_ID")
    r = requests.get(base + "/quotes", params={"symbols": ",".join(fyers_sym(s) for s in syms)},
                     headers={"Authorization": "%s:%s" % (app, token)}, timeout=30)
    if r.status_code == 429:
        raise FD.RateLimited("FYERS says too many requests (429)")
    try:
        j = r.json()
    except Exception:
        raise FD.FyersError("quotes: HTTP %s %s" % (r.status_code, r.text[:120]))
    out = {}
    for d in j.get("d") or []:
        v = d.get("v") or {}
        name = d.get("n") or v.get("symbol") or ""
        lp = v.get("lp") if v.get("lp") is not None else v.get("ltp")
        if not name or lp is None:
            continue
        out[short_sym(name)] = (float(lp), float(v.get("volume") or v.get("vol_traded_today") or 0))
    if not out and j.get("s") != "ok":
        raise FD.FyersError("quotes: %s" % str(j.get("message") or j)[:150])
    return out


# ----------------------------------------------------------------------------------------------------------------------
# the stock list (price, daily volume, beta). Built after the close, in steps, so a slow day never loses the work.
# ----------------------------------------------------------------------------------------------------------------------
def daily_stats(raw, now, nifty):
    rows = {}
    for c in raw:
        d = datetime.fromtimestamp(int(c[0]), IST).date()
        rows[d] = (float(c[4]), float(c[5]) if len(c) > 5 and c[5] is not None else 0.0)
    dates = sorted(rows)
    if dates and dates[-1] == now.date() and now.hour * 60 + now.minute < 15 * 60 + 45:
        dates.pop()                                      # today's daily candle is not final yet
    if len(dates) < 40:
        return None
    close, vol = rows[dates[-1]]
    common = [d for d in dates if d in nifty][-(BETA_DAYS + 1):]
    beta = None
    if len(common) >= 100:
        rs, rm = [], []
        for a, b in zip(common, common[1:]):
            rs.append(rows[b][0] / rows[a][0] - 1.0)
            rm.append(nifty[b] / nifty[a] - 1.0)
        mr, ms = sum(rm) / len(rm), sum(rs) / len(rs)
        var = sum((x - mr) ** 2 for x in rm)
        if var > 0:
            beta = round(sum((x - mr) * (y - ms) for x, y in zip(rm, rs)) / var, 3)
    return {"p": round(close, 2), "v": vol, "b": beta, "d": dates[-1].isoformat()}


def start_build(S, C, now):
    rows, full = W.load_master()
    syms = sorted(rows)
    if len(syms) < 300:
        raise FD.FyersError("the NSE stock list could not be downloaded (%d names)" % len(syms))
    lo, hi = C["pmin"] * 0.7, (C["pmax"] * 1.4 if C["pmax"] else 1e9)
    S["build"] = {"stage": "quotes", "todo": syms, "cand": [], "recs": [], "band": [lo, hi], "checked": len(syms), "started": int(now.timestamp()), "nifty": None}
    S.pop("rebuild", None)


def build_step(token, S, C, now, budget):
    """Works for at most `budget` seconds. Returns a short status text, or '' when nothing needs saying."""
    B = S.get("build")
    if not B:
        return ""
    t0 = time.time()
    lo, hi = B["band"]
    note = ""
    if B["stage"] == "quotes":
        failed = 0
        while B["todo"] and time.time() - t0 < budget:
            batch = B["todo"][:50]
            try:
                q = quotes(token, batch)
            except FD.RateLimited:
                time.sleep(20)
                break
            except FD.FyersError as e:
                failed += 1
                if failed >= 2 and not B["cand"]:
                    note = "⚠️ Price quotes did not work (%s). Using the slower way: daily candles for every stock." % str(e)[:80]
                    B["cand"], B["todo"] = list(B["todo"]), []
                    break
                B["todo"] = B["todo"][50:]
                continue
            for s in batch:
                if s in q and lo <= q[s][0] <= hi:
                    B["cand"].append(s)
            B["todo"] = B["todo"][50:]
            time.sleep(PACE)
        if not B["todo"]:
            B["stage"], B["todo"], B["cand"] = "hist", B["cand"], []
    if B["stage"] == "hist" and time.time() - t0 < budget:
        if B.get("nifty") is None:
            raw = history(token, NIFTY, "D", 360)
            B["nifty"] = [[datetime.fromtimestamp(int(c[0]), IST).date().isoformat(), float(c[4])] for c in raw]
        nifty = {datetime.strptime(d, "%Y-%m-%d").date(): v for d, v in B["nifty"]}
        while B["todo"] and time.time() - t0 < budget:
            chunk = B["todo"][:45]
            got = {}

            def one(sym):
                _pace(FAST_GAP)
                try:
                    return sym, history(token, sym, "D", 360)
                except Exception as e:
                    return sym, e
            with ThreadPoolExecutor(max_workers=FAST_WORKERS) as ex:
                got = dict(ex.map(one, chunk))
            limited = False
            for sym in chunk:
                raw = got.get(sym)
                if isinstance(raw, FD.RateLimited):
                    limited = True
                    continue                                   # stays in the to-do list
                B["todo"].remove(sym)
                if isinstance(raw, Exception):
                    continue
                st_ = daily_stats(raw, now, nifty)
                if st_ and lo <= st_["p"] <= hi:
                    B["recs"].append({"s": sym, "p": st_["p"], "v": st_["v"], "b": st_["b"]})
            if limited:
                time.sleep(20)
        if not B["todo"]:
            S["uni"] = {"built": int(now.timestamp()), "date": now.strftime("%Y-%m-%d"), "band": B["band"], "checked": B["checked"], "recs": B["recs"]}
            S.pop("build", None)
            n = len(filtered(S, C))
            return note + ("\n" if note else "") + "📋 STOCK LIST READY · %d of %d stocks pass your filters (price %s-%s, volume %s+, beta %s+)." % (
                n, B["checked"], fmt_num(C["pmin"]), fmt_num(C["pmax"]), fmt_num(C["vmin"]), fmt_num(C["bmin"]))
    left = len(B["todo"]) if S.get("build") else 0
    return note + ("\n" if note else "") + ("⏳ Stock list: still building (%d to go). It continues at the next run." % left if left else "")


def filtered(S, C):
    U = S.get("uni")
    if not U:
        return []
    out = []
    for r in U["recs"]:
        if not (C["pmin"] <= r["p"] <= (C["pmax"] or 1e12)):
            continue
        if r["v"] < C["vmin"] or (C["vmax"] and r["v"] > C["vmax"]):
            continue
        if r["b"] is None or r["b"] < C["bmin"] or (C["bmax"] and r["b"] > C["bmax"]):
            continue
        out.append(r)
    out.sort(key=lambda r: (-r["b"], r["s"]))
    return out


# ----------------------------------------------------------------------------------------------------------------------
# order blocks (your indicator's own rule) and charts
# ----------------------------------------------------------------------------------------------------------------------
def order_blocks(rows, length=10, keep=20):
    """Swing high/low pivots; when a close breaks the last swing high a bullish block appears at the lowest candle since that swing
    (bearish: the highest candle since the swing low). A block is used up when a close goes through it."""
    n = len(rows)
    H, L, K = [r["h"] for r in rows], [r["l"] for r in rows], [r["c"] for r in rows]
    blocks, active = [], []
    hiLvl = hiIdx = loLvl = loIdx = None
    hiCrossed = loCrossed = True
    for i in range(n):
        if i >= 2 * length:
            c = i - length
            if all(H[j] < H[c] for j in range(c - length, c)) and all(H[j] <= H[c] for j in range(c + 1, i + 1)):
                hiLvl, hiIdx, hiCrossed = H[c], c, False
            if all(L[j] > L[c] for j in range(c - length, c)) and all(L[j] >= L[c] for j in range(c + 1, i + 1)):
                loLvl, loIdx, loCrossed = L[c], c, False
        for b in list(active):                                           # used up: a close went through the block
            if (b["bias"] == 1 and K[i] < b["lo"]) or (b["bias"] == -1 and K[i] > b["hi"]):
                b["end"], b["used"] = i, True
                active.remove(b)
        for bias, lvl, idx, crossed in ((1, hiLvl, hiIdx, hiCrossed), (-1, loLvl, loIdx, loCrossed)):
            if lvl is None or crossed:
                continue
            if (bias == 1 and K[i] > lvl) or (bias == -1 and K[i] < lvl):
                if bias == 1:
                    hiCrossed = True
                else:
                    loCrossed = True
                back = min(i - idx, 400)
                ext, off = None, 0
                for j in range(back + 1):
                    v = L[i - j] if bias == 1 else H[i - j]
                    if ext is None or (bias == 1 and v < ext) or (bias == -1 and v > ext):
                        ext, off = v, j
                pi = i - off
                blk = {"hi": H[pi], "lo": L[pi], "idx": pi, "born": i, "bias": bias, "end": None, "used": False}
                if len(active) >= keep:
                    old = active.pop()
                    old["end"] = i
                active.insert(0, blk)
                blocks.append(blk)
    return blocks


def draw_chart(sym, rows, a, C, title, path, mark_t=None, entry=None):
    """Candles + EMA 1 + EMA 2 + BUY signals + order blocks. Returns the file path or None."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.patches import Rectangle
    except Exception as e:
        print("no chart:", str(e)[:80], flush=True)
        return None
    try:
        total = len(rows)
        n = max(30, min(int(C["chart_n"]), 300, total))
        off = total - n
        vis = rows[off:]
        fig, ax = plt.subplots(figsize=(12.5, 7), dpi=100)
        fig.patch.set_facecolor("#10151c")
        ax.set_facecolor("#10151c")
        ax.tick_params(colors="#9aa5b1")
        for sp in ax.spines.values():
            sp.set_color("#2a3441")
        lo, hi = min(r["l"] for r in vis), max(r["h"] for r in vis)
        span = (hi - lo) or 1.0
        # order blocks first (behind the candles)
        for b in order_blocks(rows, C["ob_len"], C["ob_keep"]):
            if b["used"] and not C["ob_hist"]:
                continue
            left = b["born"] - off
            right = (b["end"] - off) if b["end"] is not None else n
            if right < 0 or left > n:
                continue
            left = max(left, 0) - 0.5
            if b["used"]:
                col, al = ("#26a69a", 0.22) if b["bias"] == 1 else ("#ef5350", 0.22)
            elif b["end"] is not None:
                col, al = "#9aa5b1", 0.15
            else:
                col, al = ("#2157f3", 0.28) if b["bias"] == 1 else ("#f23645", 0.28)
            ax.add_patch(Rectangle((left, b["lo"]), max(right - left - 0.5, 0.8), b["hi"] - b["lo"], color=col, alpha=al, lw=0, zorder=1))
        for k, r in enumerate(vis):
            if mark_t and r["t"] == mark_t:
                ax.axvspan(k - 0.5, k + 0.5, color="#ffd54f", alpha=0.15, lw=0, zorder=0)
            col = "#26a69a" if r["c"] >= r["o"] else "#ef5350"
            ax.plot([k, k], [r["l"], r["h"]], color=col, lw=1, zorder=2)
            ax.add_patch(Rectangle((k - 0.35, min(r["o"], r["c"])), 0.7, max(abs(r["c"] - r["o"]), span * 0.002), color=col, zorder=3))
        for key, colr, lab in (("e1", "#ffb300", "EMA %d (%s)" % (C["ema_len"], C["ema_src"])), ("e2", "#42a5f5", "EMA %d (%s)" % (C["ema2_len"], C["ema2_src"]))):
            e = a[key][off:]
            xs = [k for k, v in enumerate(e) if v is not None]
            if xs:
                ax.plot(xs, [e[k] for k in xs], color=colr, lw=1.6, label="%s  %s" % (lab, num(e[xs[-1]])), zorder=4)
                lo, hi = min(lo, min(e[k] for k in xs)), max(hi, max(e[k] for k in xs))
        pad = (hi - lo) * 0.06
        for k in range(n):
            i = off + k
            r = vis[k]
            if a["buy"][i]:
                ax.scatter([k], [r["l"] - pad * 0.45], marker="^", s=90, color="#00e5ff" if a["str"][i] else "#69f0ae", zorder=5)
                ax.annotate("BUY*" if a["str"][i] else "BUY", (k, r["l"] - pad * 0.9), color="#00e5ff" if a["str"][i] else "#69f0ae", fontsize=8, ha="center", va="top", zorder=5)
            if a["sell"][i]:
                ax.scatter([k], [r["h"] + pad * 0.45], marker="v", s=90, color="#f48fb1", zorder=5)
                ax.annotate("SELL", (k, r["h"] + pad * 0.9), color="#f48fb1", fontsize=8, ha="center", va="bottom", zorder=5)
            if a["exitL"][i] or a["exitS"][i]:
                ax.annotate("EXIT", (k, r["h"] + pad * 0.5), color="#e1bee7", fontsize=7, ha="center", va="bottom", zorder=5)
        if entry:
            ax.axhline(entry, color="#e6edf3", ls="--", lw=1, zorder=4)
            ax.text(n - 0.4, entry, " entry %s" % num(entry), color="#e6edf3", va="bottom", ha="right", fontsize=9)
            lo, hi = min(lo, entry), max(hi, entry)
        ax.set_ylim(lo - pad * 1.6, hi + pad * 1.6)
        ax.set_xlim(-1, n + 0.5)
        ax.legend(loc="upper left", fontsize=8, facecolor="#10151c", edgecolor="#2a3441", labelcolor="#e6edf3")
        ax.set_title(re.sub(r"[^\x20-\x7e]", "", title).strip(" |-"), color="#e6edf3", fontsize=11)
        ax.grid(color="#1c2530", lw=0.5, zorder=0)
        ticks = list(range(0, n, 18))
        ax.set_xticks(ticks)
        ax.set_xticklabels([datetime.fromtimestamp(vis[k]["t"], IST).strftime("%d %b\n%H:%M") for k in ticks], fontsize=8, rotation=0)
        fig.savefig(path, format="png", dpi=100, bbox_inches="tight", facecolor=fig.get_facecolor())
        plt.close(fig)
        return path
    except Exception as e:
        print("chart problem:", str(e)[:150], flush=True)
        return None


def send_photo(path, caption):
    try:
        with open(path, "rb") as f:
            r = requests.post("https://api.telegram.org/bot%s/sendPhoto" % FD.TG_TOKEN,
                              data={"chat_id": FD.TG_CHAT_ID, "caption": caption[:1020]}, files={"photo": f}, timeout=40)
        if not r.json().get("ok"):
            print("photo error:", r.text[:150], flush=True)
            return False
        return True
    except Exception as e:
        print("photo not sent:", e, flush=True)
        return False


# ----------------------------------------------------------------------------------------------------------------------
# lists
# ----------------------------------------------------------------------------------------------------------------------
def sort_items(items, C):
    key = {"beta": lambda x: (-x["b"], x["s"]), "candle": lambda x: (-x["cs"], x["s"]), "body": lambda x: (-x["bs"], x["s"])}[C["sort"]]
    return sorted(items, key=key)


def send_charts(items, tf, label, side, C, S, manual=False):
    """One chart per stock of the list (the first chart_max of them, in list order)."""
    if not C["chart_on"] or not C["chart_max"] or not items:
        return 0
    sent = 0
    for x in sort_items(items, C)[:C["chart_max"]]:
        tr = S["trades"].get(x["s"])
        path = draw_chart(x["s"], x["rows"], x["a"], C, "%s · %s · %s · %s" % (x["s"], tf, "latest" if manual else label, "BUY" if side == 1 else "SELL"),
                          "s6_chart_%d.png" % sent, mark_t=x["rows"][-1]["t"], entry=tr["entry"] if tr else None)
        if path:
            send_photo(path, "%s · %s %s · close ₹%s · candle %s · body %s" % (x["s"], tf, "BUY" if side == 1 else "SELL", num(x["c"]), num(x["cs"]), num(x["bs"])))
            sent += 1
    return sent


def list_text(tf, label, side, items, total, span, C, manual=False):
    icon, word = ("🟢", "BUY") if side == 1 else ("🔴", "SELL")
    head = "%s %s %s LIST · %s%s" % (icon, tf.upper(), word, "latest" if manual else label, " (manual)" if manual else "")
    lines = [head, LINE]
    if span:
        lines.append("Candle %s to %s · %d stocks checked" % (span[0], span[1], total))
    if not items:
        lines.append("No stock in your filters gave a %s %s." % (word, "on this candle" if C["mode"] == "new" else "state now"))
        return "\n".join(lines)
    items = sort_items(items, C)
    lines.append("%d stock%s · %s first" % (len(items), "" if len(items) == 1 else "s", {"beta": "highest beta", "candle": "biggest candle", "body": "biggest body"}[C["sort"]]))
    lines.append("")
    w = max(len(x["s"]) for x in items)
    for k, x in enumerate(items, 1):
        lines.append("%d. %s  ₹%s  candle %s  body %s" % (k, x["s"].ljust(w), num(x["c"]), num(x["cs"]), num(x["bs"])))
    lines.append("")
    lines.append("candle = high − low · body = open to close (points)")
    return "\n".join(lines)


def slot_times(C, now):
    out = []
    if now.weekday() >= 5:
        return out
    for key in ("t1h", "t4h"):
        for lab in [x for x in C[key].split(",") if x]:
            out.append(int(now.replace(hour=int(lab[:2]), minute=int(lab[3:]), second=0, microsecond=0).timestamp()))
    return out


def due_slots(S, C, now, now_ts):
    out = []
    if now.weekday() >= 5:
        return out
    for tf, key in (("1h", "t1h"), ("4h", "t4h")):
        for lab in [x for x in C[key].split(",") if x]:
            h, m = int(lab[:2]), int(lab[3:])
            ts = int(now.replace(hour=h, minute=m, second=0, microsecond=0).timestamp())
            if ts - EARLY_SEC <= now_ts <= ts + 1500:
                k = "%s|%s|%s" % (now.strftime("%Y-%m-%d"), tf, lab)
                if k not in S["sent"]:
                    out.append({"tf": tf, "label": lab, "ts": ts, "key": k, "manual": False})
    return out


_pace_lock = threading.Lock()
_pace_last = [0.0]


def _pace(gap):
    with _pace_lock:
        wait = _pace_last[0] + gap - time.time()
        if wait > 0:
            time.sleep(wait)
        _pace_last[0] = time.time()


def fetch_all(token, syms, days):
    """60m candles for many stocks, a few calls at once (about 6 a second). {symbol: rows or the error}.
    Stocks that hit the FYERS limit are asked again after a short rest, so none is silently dropped."""
    def one(sym):
        _pace(FAST_GAP)
        try:
            return sym, history(token, sym, "60", days)
        except Exception as e:
            return sym, e
    with ThreadPoolExecutor(max_workers=FAST_WORKERS) as ex:
        res = dict(ex.map(one, syms))
    for rnd in range(2):
        bad = [x for x in syms if isinstance(res.get(x), FD.RateLimited)]
        if not bad:
            break
        print("rate limit: asking again for %d stocks" % len(bad), flush=True)
        time.sleep(15)
        for x in bad:
            _pace(0.3)
            try:
                res[x] = history(token, x, "60", days)
            except Exception as e:
                res[x] = e
    return res


def merge_raw(old, new):
    d = {int(c[0]): c for c in old}
    for c in new:
        d[int(c[0])] = c                                  # the newer copy of a candle wins (the old one may have been unfinished)
    return [d[k] for k in sorted(d)]


def wait_for_bar(token, sym, need_end, slot_ts, max_sec=120):
    """Wait until FYERS has published the 60m candle that ends at need_end (probe one stock every 5 s)."""
    early = slot_ts - int(time.time())
    if 0 < early <= EARLY_SEC:
        print("slot in %d s - waiting" % early, flush=True)
        time.sleep(early + 2)
    waited = 0
    while True:
        try:
            raw = FD.history(token, fyers_sym(sym), resolution="60", days=5)
            if any(bar_end(int(c[0])) == need_end for c in raw):
                return True
        except FD.RateLimited:
            time.sleep(10)
        except FD.FyersError as e:
            print("probe problem:", e, flush=True)
        if waited >= max_sec:
            return False
        time.sleep(5)
        waited += 5


def scan(token, S, C, due, now, now_ts, out):
    uni = filtered(S, C)
    uni_set = {r["s"]: r for r in uni}
    do_1h = any(d["tf"] == "1h" for d in due)
    tracked = sorted(S["trades"]) if do_1h else []
    syms = [r["s"] for r in uni] + [t for t in tracked if t not in uni_set]
    if not syms:
        out.append(("ℹ️ System 6: no stock passes your filters (or none tracked), so there is nothing to scan. Send stocks to see the list.", None))
        return
    for d in due:
        d["te"] = None if d["manual"] else target_end(d["tf"], d["ts"])
    ends = [d["te"] for d in due if d["te"]]
    scheduled = bool(ends) and not any(d["manual"] for d in due)
    raws = {}
    if scheduled:
        slot_ts = max(d["ts"] for d in due)
        if slot_ts - time.time() > 20:                     # early: load the old candles now, before the hour ends
            print("early start: loading history of %d stocks, then waiting for the candle" % len(syms), flush=True)
            raws = fetch_all(token, syms, HIST_DAYS)
        if not wait_for_bar(token, syms[0], max(ends), slot_ts):
            wk = "warn|" + due[0]["key"]
            if wk not in S["seen"]:
                S["seen"].append(wk)
                out.append(("ℹ️ System 6: FYERS has not published the %s candle yet (or the market is closed today). I will try again at the next run." % hm(max(ends)), None))
            return
        now_ts = int(time.time())
        if raws:                                           # the candle is out: fetch only the last days and merge
            fresh = fetch_all(token, syms, 3)
            for sym in syms:
                if isinstance(raws.get(sym), list) and isinstance(fresh.get(sym), list):
                    raws[sym] = merge_raw(raws[sym], fresh[sym])
                elif isinstance(fresh.get(sym), Exception):
                    raws[sym] = fresh[sym]
        else:
            raws = fetch_all(token, syms, HIST_DAYS)
    else:
        raws = fetch_all(token, syms, HIST_DAYS)
    res = {d["key"]: {"items": [], "span": None, "ok": 0, "skip": 0} for d in due}
    errors, stopped = [], None
    exits = []
    for n, sym in enumerate(syms):
        raw = raws.get(sym)
        if isinstance(raw, FD.RateLimited):
            stopped = "%s (some stocks were not read)" % raw
            continue
        if isinstance(raw, Exception) or raw is None:
            errors.append("%s: %s" % (sym, str(raw)[:50]))
            continue
        try:
            rows60 = prep60(raw, now_ts)
            r1h = None
            for d in due:
                rows = rows60 if d["tf"] == "1h" else agg4h(rows60)
                if d["te"] is not None:
                    rows = [r for r in rows if r["end"] <= d["te"]]
                R = res[d["key"]]
                if sym not in uni_set:
                    continue
                if not rows or (d["te"] is not None and rows[-1]["end"] != d["te"]):
                    R["skip"] += 1
                    continue
                a = analyse(rows, C)
                if a is None:
                    R["skip"] += 1
                    continue
                R["ok"] += 1
                i = len(rows) - 1
                last = rows[i]
                R["span"] = (hm(last["t"]), hm(last["end"]))
                rec = uni_set[sym]
                for side, sig, state in ((1, a["buy"], a["inL"]), (-1, a["sell"], a["inS"])):
                    if (side == 1 and not C["buy_on"]) or (side == -1 and not C["sell_on"]):
                        continue
                    hit = sig[i] if C["mode"] == "new" else state[i]
                    if hit:
                        R["items"].append({"s": sym, "b": rec["b"], "c": last["c"], "cs": last["h"] - last["l"], "bs": abs(last["c"] - last["o"]), "side": side, "rows": rows, "a": a})
            if sym in S["trades"] and do_1h:
                tr = S["trades"][sym]
                rows = rows60
                for i in hilega_cross(rows, C, tr["side"]):
                    r = rows[i]
                    if r["t"] > tr.get("last_checked", 0) and r["end"] > tr["entry_ts"] and C["exit_on"]:
                        key = "x|%s|%d" % (sym, r["t"])
                        if key not in S["seen"]:
                            S["seen"].append(key)
                            exits.append((sym, tr, r))
                if rows:
                    tr["last_checked"] = rows[-1]["t"]
                    tr["last"] = rows[-1]["c"]
        except Exception as e:
            errors.append("%s: %s" % (sym, str(e)[:50]))
    for d in due:
        R = res[d["key"]]
        total = R["ok"]
        for side in (1, -1):
            if (side == 1 and not C["buy_on"]) or (side == -1 and not C["sell_on"]):
                continue
            its = [x for x in R["items"] if x["side"] == side]
            if not its and not C["empty"] and not d["manual"]:
                continue
            FD.send(list_text(d["tf"], d["label"], side, its, total, R["span"], C, d["manual"]))
            try:
                send_charts(its, d["tf"], d["label"], side, C, S, d["manual"])
            except Exception as e:
                out.append(("⚠️ Charts could not be made: %s" % str(e)[:100], None))
        if R["skip"] and R["ok"] == 0 and uni:
            out.append(("ℹ️ System 6 · %s list %s: no stock had a finished candle to check (market closed or data late)." % (d["tf"], d["label"]), None))
        S["sent"].append(d["key"])
    for sym, tr, r in exits:
        pc = (r["c"] / tr["entry"] - 1.0) * 100.0 * tr["side"]
        out.append(("⚠️ EXIT · %s %s\n%s\nHilega: the white RSI crossed %s the green price line on the 1h candle %s-%s.\nClose ₹%s · your entry ₹%s (%s%.2f%%)\nSend  out %s  when you are out." % (
            sym, "BUY" if tr["side"] == 1 else "SELL", LINE, "below" if tr["side"] == 1 else "above", hm(r["t"]), hm(r["end"]), num(r["c"]), num(tr["entry"]),
            "+" if pc >= 0 else "-", abs(pc), sym), None))
    del S["sent"][:-80]
    del S["seen"][:-600]
    if stopped:
        out.append(("⚠️ PROBLEM · system 6\n%s\n%s" % (LINE, stopped), None))
    if errors:
        out.append(("⚠️ %d stock problem(s) · system 6\n%s\n%s" % (len(errors), LINE, "; ".join(errors[:6])), None))


# ----------------------------------------------------------------------------------------------------------------------
# trades you tell the bot about, and the morning update
# ----------------------------------------------------------------------------------------------------------------------
def process_jobs(token, S, C, now_ts, out):
    jobs, S["jobs"] = S["jobs"], []
    for job in jobs:
        sym = job["sym"]
        if job.get("verb") == "chart":
            try:
                rows60 = prep60(history(token, sym, "60", HIST_DAYS), now_ts)
                rows = rows60 if job["tf"] == "1h" else agg4h(rows60)
                a = analyse(rows, C)
                if not a:
                    out.append(("⚠️ Not enough candles for a %s chart of %s." % (job["tf"], sym), None))
                    continue
                tr = S["trades"].get(sym)
                path = draw_chart(sym, rows, a, C, "%s · %s · last candle %s" % (sym, job["tf"], hm(rows[-1]["end"])), "s6_chart_req.png", mark_t=rows[-1]["t"], entry=tr["entry"] if tr else None)
                if path and send_photo(path, "%s · %s chart · close ₹%s" % (sym, job["tf"], num(rows[-1]["c"]))):
                    continue
                out.append(("⚠️ The chart for %s could not be made." % sym, None))
            except Exception as e:
                out.append(("⚠️ Chart for %s failed: %s" % (sym, str(e)[:100]), None))
            continue
        try:
            rows = prep60(history(token, sym, "60", HIST_DAYS), now_ts)
        except Exception as e:
            out.append(("⚠️ Could not read %s just now (%s). Send the message again later." % (sym, str(e)[:80]), None))
            continue
        if not rows:
            out.append(("⚠️ No candles for %s. Is the name right?" % sym, None))
            continue
        side = job["side"]
        a = analyse(rows, C)
        idx = None
        if a:
            for i in range(len(rows) - 1, -1, -1):
                if (a["buy"] if side == 1 else a["sell"])[i]:
                    idx = i
                    break
        if job.get("price"):
            entry, ets, label = job["price"], job["when"], "your price"
        elif idx is not None:
            entry, ets, label = rows[idx]["c"], rows[idx]["end"], "last %s signal %s" % ("BUY" if side == 1 else "SELL", stamp(rows[idx]["end"]))
        else:
            entry, ets, label = rows[-1]["c"], rows[-1]["end"], "no signal in the last %d days, so the latest close" % HIST_DAYS
        S["trades"][sym] = {"side": side, "entry": entry, "entry_ts": ets, "label": label, "last_checked": rows[-1]["t"], "last": rows[-1]["c"], "since": job["when"]}
        out.append(("✅ WATCHING · %s %s\n%s\nEntry ₹%s (%s)\nNow ₹%s. I will warn you at the Hilega exit on the 1h chart and send a morning update.\nSend  out %s  to stop." % (
            sym, "BUY" if side == 1 else "SELL", LINE, num(entry), label, num(rows[-1]["c"]), sym), None))


def morning_update(token, S, C, now, now_ts, out):
    today = now.strftime("%Y-%m-%d")
    if not S["trades"] or S.get("morning_day") == today or now.weekday() >= 5 or now.hour * 60 + now.minute < 8 * 60:
        return
    lines = ["🌅 MORNING UPDATE · %s" % now.strftime("%d %b %Y"), LINE]
    for sym, tr in sorted(S["trades"].items()):
        try:
            rows = prep60(history(token, sym, "60", HIST_DAYS), now_ts)
        except Exception as e:
            lines.append("%s: could not read (%s)" % (sym, str(e)[:50]))
            continue
        since = [r for r in rows if r["end"] > tr["entry_ts"]]
        if not rows:
            continue
        px = rows[-1]["c"]
        sd = tr["side"]
        pc = (px / tr["entry"] - 1.0) * 100.0 * sd
        hi = max([r["h"] for r in since] or [px])
        lo = min([r["l"] for r in since] or [px])
        best = ((hi if sd == 1 else lo) / tr["entry"] - 1.0) * 100.0 * sd
        worst = ((lo if sd == 1 else hi) / tr["entry"] - 1.0) * 100.0 * sd
        days = len({day_of(r["t"]) for r in since}) + (0 if since and day_of(since[0]["t"]) == day_of(tr["entry_ts"]) else 1)
        tr["last"] = px
        lines.append("%s · %s from ₹%s · now ₹%s (%s%.2f%%) · best %+.2f%% · worst %+.2f%% · day %d" % (
            sym, "BUY" if sd == 1 else "SELL", num(tr["entry"]), num(px), "+" if pc >= 0 else "-", abs(pc), best, worst, days))
    if len(lines) > 2:
        out.append(("\n".join(lines), None))
    S["morning_day"] = today


# ----------------------------------------------------------------------------------------------------------------------
# typed messages
# ----------------------------------------------------------------------------------------------------------------------
def next_slots(C, now):
    """Text with the next list time."""
    times = []
    for tf, key in (("1h", "t1h"), ("4h", "t4h")):
        for lab in [x for x in C[key].split(",") if x]:
            times.append((lab, tf))
    times.sort()
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for _ in range(8):
        if day.weekday() < 5:
            for lab, tf in times:
                t = day.replace(hour=int(lab[:2]), minute=int(lab[3:]))
                if t > now:
                    return "%s %s (%s list)" % ("today" if t.date() == now.date() else t.strftime("%a"), lab, tf)
        day = datetime.fromtimestamp(day.timestamp() + 86400 + 3600, IST).replace(hour=0, minute=0, second=0, microsecond=0)
    return "none (no times set)"


def status_text(S, C):
    now = datetime.now(IST)
    U = S.get("uni")
    lines = ["📊 SYSTEM 6 · STATUS", LINE]
    if U:
        lines.append("Stock list: %d stocks pass your filters (built %s, %d stocks checked)" % (len(filtered(S, C)), stamp(U["built"]), U["checked"]))
    else:
        lines.append("Stock list: not built yet. It is built at the first run (about 5-10 minutes) and then every day after the close.")
    if S.get("build"):
        lines.append("Building now: %d to go" % len(S["build"]["todo"]))
    lines.append("Filters: price %s-%s · volume %s+%s · beta %s+%s" % (fmt_num(C["pmin"]), fmt_num(C["pmax"]), fmt_num(C["vmin"]),
                 (" to " + fmt_num(C["vmax"])) if C["vmax"] else "", fmt_num(C["bmin"]), (" to " + fmt_num(C["bmax"])) if C["bmax"] else ""))
    lines.append("Sides: BUY %s · SELL %s · lists show: %s · sorted by %s" % ("ON" if C["buy_on"] else "OFF", "ON" if C["sell_on"] else "OFF", C["mode"], C["sort"]))
    lines.append("1h lists: %s" % (C["t1h"] or "off"))
    lines.append("4h lists: %s" % (C["t4h"] or "off"))
    lines.append("Next list: %s" % next_slots(C, now))
    if S.get("rebuild"):
        lines.append("Stock list will be rebuilt at the next run.")
    if S.get("force"):
        lines.append("A manual 'scan now' is waiting for the next run.")
    lines.append("Watching %d stock%s for the exit" % (len(S["trades"]), "" if len(S["trades"]) == 1 else "s") + (": " + ", ".join(sorted(S["trades"])) if S["trades"] else ""))
    lines.append("Settings changed from the starting values: %d (send settings)" % sum(1 for s in SETTINGS if S["cfg"].get(s["key"], s["default"]) != s["default"]))
    return "\n".join(lines)


def stocks_text(S, C):
    U = S.get("uni")
    if not U:
        return "📋 The stock list is not built yet. It is built at the next run."
    f = filtered(S, C)
    lines = ["📋 STOCKS · %d pass your filters (built %s)" % (len(f), stamp(U["built"])), LINE, "name · close · volume · beta (highest beta first)"]
    for r in f[:70]:
        lines.append("%s · ₹%s · %s · %.2f" % (r["s"], num(r["p"], 0), num(r["v"], 0), r["b"]))
    if len(f) > 70:
        lines.append("... and %d more" % (len(f) - 70))
    return "\n".join(lines)


def trade_match(S, name):
    k = W.key(name)
    if not k:
        return None
    for sym in S["trades"]:
        if W.key(sym) == k:
            return sym
    cand = [sym for sym in S["trades"] if W.key(sym).startswith(k)]
    return cand[0] if len(cand) == 1 else None


def handle_text(st, text, when):
    S = s6(st)
    t = text.strip()
    low = t.lower()
    if low in ("help", "/help", "codes", "/codes", "start", "/start", "commands"):
        return [(help_text(), None)]
    if low in ("settings", "/settings", "setting", "set", "config"):
        return [(settings_text(S), None)]
    if low in ("reset all", "reset settings", "reset", "/reset"):
        S["cfg"] = {}
        return [("✅ All settings are back to the starting values. Send settings to see them.", None)]
    if low in ("status", "/status", "info"):
        return [(status_text(S, cfg(S)), None)]
    if low in ("stocks", "/stocks", "universe", "stock list"):
        return [(stocks_text(S, cfg(S)), None)]
    if low in ("scan now", "scan", "/scan", "scannow"):
        S["force"] = True
        return [("✍️ NOTED · scan now. The latest 1h and 4h lists come at the next run.", None)]
    if low in ("rebuild", "/rebuild", "rebuild list"):
        S["rebuild"] = True
        return [("✍️ NOTED · the stock list will be rebuilt at the next run (about 5-10 minutes).", None)]
    if low in ("list", "/list", "trades", "/trades"):
        if not S["trades"]:
            return [("📋 WATCHING\n%s\nNothing. Send  bought <name>  to start an exit watch." % LINE, None)]
        lines = ["📋 WATCHING (exit watch, no orders)", LINE]
        for sym, tr in sorted(S["trades"].items()):
            pc = (tr["last"] / tr["entry"] - 1.0) * 100.0 * tr["side"] if tr.get("last") else None
            lines.append("%s · %s from ₹%s (%s)%s" % (sym, "BUY" if tr["side"] == 1 else "SELL", num(tr["entry"]), tr.get("label", ""),
                                                    (" · last ₹%s (%s%.2f%%)" % (num(tr["last"]), "+" if pc >= 0 else "-", abs(pc))) if pc is not None else ""))
        return [("\n".join(lines), None)]
    m = re.match(r"^/?(\d{1,2})\s+(.+)$", t)
    if m:
        n = int(m.group(1))
        it = BY_NUM.get(n)
        if not it:
            return [("ℹ️ There is no setting number %d. Send settings to see the list (1 to %d)." % (n, len(SETTINGS)), None)]
        try:
            v = parse_value(it, m.group(2))
        except ValueError as e:
            return [("❌ Setting %d (%s) not changed: %s.\nExample: %s" % (n, it["label"], e, example_for(it)), None)]
        C = cfg(S)
        old = C[it["key"]]
        if v == it["default"]:
            S["cfg"].pop(it["key"], None)
        else:
            S["cfg"][it["key"]] = v
        msg = "✅ %d · %s\n%s → %s" % (n, it["label"], show_value(it, old), show_value(it, v))
        if it["kind"] == "choice":
            msg += " (%s)" % it["choices"][v]
        U = S.get("uni")
        if it["key"] in ("pmin", "pmax") and U:
            C2 = cfg(S)
            lo, hi = U["band"]
            if C2["pmin"] < lo or (C2["pmax"] and C2["pmax"] > hi):
                S["rebuild"] = True
                msg += "\nThe new price range is wider than the saved stock list, so I rebuild the list at the next run (5-10 minutes)."
        if it["key"] in ("pmin", "pmax", "vmin", "vmax", "bmin", "bmax") and U:
            msg += "\nNow %d stocks pass your filters." % len(filtered(S, cfg(S)))
        return [(msg, None)]
    mo = re.match(r"^/?(?:i\s+(?:am\s+)?)?(?:out|exit|close|sold|sell|squareoff)(?:\s+of)?\s+(.+?)(?:\s+[0-9.]+)?\s*$", t, re.I)
    if mo:
        sym = trade_match(S, mo.group(1))
        if not sym:
            return [("ℹ️ I am not watching \"%s\". Send list to see what I watch." % mo.group(1).strip(), None)]
        tr = S["trades"].pop(sym)
        msg = "👍 OUT · %s\n%s\nStopped watching. %s from ₹%s." % (sym, LINE, "BUY" if tr["side"] == 1 else "SELL", num(tr["entry"]))
        if tr.get("last"):
            pc = (tr["last"] / tr["entry"] - 1.0) * 100.0 * tr["side"]
            msg += "\nLast price ₹%s → %s%.2f%%" % (num(tr["last"]), "+" if pc >= 0 else "-", abs(pc))
        return [(msg, None)]
    mc = re.match(r"^/?chart\s+(.+?)(?:\s+(1h|4h|60m|1 h|4 h))?\s*$", t, re.I)
    if mc:
        names = W.split_names(mc.group(1))[:1]
        r = W.resolve(names[0]) if names else ("none", [])
        if r[0] == "ask":
            return [("❓ Which one? %s\nSend the exact name again, e.g. chart %s" % (", ".join(r[1][:6]), r[1][0]), None)]
        if r[0] != "ok":
            return [("❓ I could not find a stock called \"%s\"." % (names[0] if names else mc.group(1)), None)]
        tf = "4h" if (mc.group(2) or "").lower().startswith("4") else "1h"
        S["jobs"].append({"verb": "chart", "sym": r[1], "tf": tf, "when": when})
        return [("📊 NOTED · %s %s chart. The picture comes at the next run." % (r[1], tf), None)]
    mi = re.match(r"^/?(bought|buy|in|long|enter|entered|track|short)\s+(.+?)(?:\s+([0-9]+(?:\.[0-9]+)?))?\s*$", t, re.I)
    if mi:
        verb = mi.group(1).lower()
        side = -1 if verb == "short" else 1
        if side == -1 and not cfg(S)["sell_on"]:
            return [("ℹ️ The SELL side is OFF (setting 13). Send 13 on first, then short <name>.", None)]
        names = W.split_names(mi.group(2))[:1]
        if not names:
            return [("ℹ️ Which stock? Example: bought RELIANCE", None)]
        r = W.resolve(names[0])
        if r[0] == "ask":
            return [("❓ Which one? %s\nSend the exact name again, e.g. bought %s" % (", ".join(r[1][:6]), r[1][0]), None)]
        if r[0] != "ok":
            return [("❓ I could not find a stock called \"%s\". %s" % (names[0], ("Did you mean: " + ", ".join(r[1][:4])) if r[1] else ""), None)]
        S["jobs"].append({"sym": r[1], "side": side, "price": float(mi.group(3)) if mi.group(3) else None, "when": when})
        return [("✍️ NOTED · %s %s. The card follows at the next run." % ("BUY" if side == 1 else "SELL", r[1]), None)]
    return None


# ----------------------------------------------------------------------------------------------------------------------
# the run
# ----------------------------------------------------------------------------------------------------------------------
def run(token, st, now, full=True):
    S = s6(st)
    C = cfg(S)
    out = []
    now_ts = int(now.timestamp())
    try:
        if S["jobs"]:
            process_jobs(token, S, C, now_ts, out)
        morning_update(token, S, C, now, now_ts, out)
    except FD.FyersError as e:
        out.append(("⚠️ System 6 problem: %s" % str(e)[:150], None))
    if not full:
        return out
    today = now.strftime("%Y-%m-%d")
    minute = now.hour * 60 + now.minute
    force = S.pop("force", False)
    due = due_slots(S, C, now, now_ts)
    if force:
        due += [{"tf": "1h", "label": "now", "ts": now_ts, "key": "manual|1h|%d" % now_ts, "manual": True},
                {"tf": "4h", "label": "now", "ts": now_ts, "key": "manual|4h|%d" % now_ts, "manual": True}]
    after_close = now.weekday() < 5 and minute >= 15 * 60 + 45
    stepped = False
    try:
        if not S.get("uni") and not S.get("build"):                       # first time: nothing can be scanned without the list
            start_build(S, C, now)
        if S.get("build") and not S.get("uni"):
            stepped = True
            msg = build_step(token, S, C, now, BUILD_BUDGET_NIGHT)
            if msg:
                out.append((msg, None))
        if due and S.get("uni"):
            scan(token, S, C, due, now, now_ts, out)
        elif due:
            out.append(("ℹ️ System 6: the stock list is not ready yet, so the list for this time was skipped. Send status to see the progress.", None))
        if not S.get("build") and S.get("uni") and (S.get("rebuild") or (after_close and S["uni"]["date"] != today)):
            start_build(S, C, now)                                        # after the close: rebuild with today's final price, volume and beta
        near_slot = bool(due) or any(0 <= ts_ - now_ts <= 2400 for ts_ in slot_times(C, now))
        if S.get("build") and not stepped and not near_slot:
            msg = build_step(token, S, C, now, BUILD_BUDGET_NIGHT)
            if msg:
                out.append((msg, None))
    except FD.RateLimited as e:
        out.append(("⚠️ System 6: FYERS rate limit (%s). It continues at the next run." % str(e)[:80], None))
    except FD.FyersError as e:
        out.append(("⚠️ System 6 problem: %s" % str(e)[:200], None))
    return out
