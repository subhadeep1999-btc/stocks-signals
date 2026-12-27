"""
TSI signals for Indian stocks on FYERS data (signals only - this program never places an order).

  * TSI(25,13,13) is calculated on 45-minute candles and READ ON THE 1-HOUR CHART exactly as TradingView draws it:
    each 1h candle shows the TSI of the 45m candle that OPENED last before the 1h candle closed (mapping "B").
    NSE candles start at 9:15, so the 1h candles are 9:15, 10:15 ... 14:15 and a short 15:15-15:30 one, and the 45m
    candles are 9:15, 10:00, 10:45, 11:30, 12:15, 13:00, 13:45, 14:30 and a short 15:15-15:30 one. The readings
    therefore become known at 10:45, 11:30, 12:15, 13:45, 14:30, 15:15 and 15:30 IST.
  * RULE 1: BULLISH crossover (TSI crosses above its signal line) on any stock in stocks.txt -> Telegram alert.
  * RULE 2: EMA 5 (source close) on 2-hour candles, compared with every finished 1h candle close:
      TSI bullish -> alert when a 1h candle CLOSES BELOW the 2h 5 EMA (first close on that side)
      TSI bearish -> alert when a 1h candle CLOSES ABOVE the 2h 5 EMA (first close on that side)
    (the TSI state used is the latest 45m reading already finished at that moment.)
  * Alerts found in one run are combined into one message with an "I bought SYMBOL" button per stock.
  * You tell the bot about a trade by just sending the stock name (or pressing that button): RELIANCE
    The bot tracks the stock FROM ITS LATEST BULLISH SIGNAL (a bullish TSI crossover or a 1h close above the
    2h 5 EMA, whichever is newer; its time and price = the entry).
  * Every morning, until you press Out, it sends how each tracked stock performs since that entry signal.
  * When the 1h TSI turns BEARISH on a stock you are in, it sends "TIME TO EXIT" with an "I am out" button and a
    "Still holding" button; EMA alerts on a tracked stock carry the same two buttons. Pressing "I am out"
    (or sending: out RELIANCE) makes it stop tracking that stock.
  * Intraday or overnight is your decision: positions stay tracked until you press Out. Other messages: list | help

Two systems live in this repo. SYSTEM 1 = everything above (hourly TSI + 2h EMA). SYSTEM 2 = 5 EMA(30m) on the 15m chart (ema_system.py).
You choose with the buttons / messages "system 1" and "system 2"; the choice is remembered (st["system"]).

Commands (GitHub workflow "tsi-stocks"):  --login-link | --login | --refresh | --check | --scan | --poll | --ema
The FYERS token (valid until 6:30 AM next day) is kept in the GitHub Actions cache by the workflow, never in the repo.
"""
import base64
import bisect
import difflib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

import ema_system as S2
import fyers_daily as FD
from fyers_daily import IST, env, send

STATE_FILE = env("STOCK_STATE_FILE", "stock_state.json")
TOKEN_FILE = env("FYERS_TOKEN_FILE", ".token/fyers_token.json")
REFRESH_FILE = env("FYERS_REFRESH_FILE", ".token/fyers_refresh.json")
NEW_TOKEN_MARK = env("FYERS_NEWTOKEN_MARK", ".token/new")      # exists only when THIS run created a new login (the workflow then caches it)
LOGIN_WAIT_MIN = int(env("LOGIN_WAIT_MIN", "15"))             # minutes the morning run waits for the code you send on Telegram
SCAN_LOGIN_WAIT_MIN = int(env("SCAN_LOGIN_WAIT_MIN", "5"))
REFRESH_DAYS = 15                                         # a FYERS refresh token lasts 15 days
HIST_DAYS = int(env("HIST_DAYS", "45"))                    # calendar days of 15m candles (about 30 trading days)
SESSION_START, SESSION_END = 9 * 60 + 15, 15 * 60 + 30    # minutes of the day, IST
LAST_ENTRY = env("LAST_ENTRY_IST", "15:30")               # BUY alerts are sent for readings known up to this time (15:30 = the whole session)
REMIND_AT = env("EOD_NOTE_IST", "15:15")                # one note per day listing the positions I am still tracking
MAX_AGE_MIN = int(env("MAX_SIGNAL_AGE_MIN", "100"))      # a BUY reading older than this when we see it is not alerted
TG_TOKEN, TG_CHAT_ID = FD.TG_TOKEN, FD.TG_CHAT_ID
MIN_BARS = 150
PROBE_MAX_SEC = int(env("PROBE_MAX_SEC", "90"))           # how long a run waits for FYERS to publish the candle that just closed
EMA_LEN = int(env("EMA_LEN", "5"))


def hm(text):
    h, m = text.split(":")
    return int(h) * 60 + int(m)


# ----------------------------------- candles -----------------------------------
def completed_15m(candles, now_ts):
    seen = {}
    for c in candles:
        seen[int(c[0])] = c
    out = []
    for t in sorted(seen):
        if t + 900 > now_ts:
            continue                                      # still forming
        c = seen[t]
        out.append((t, float(c[1]), float(c[2]), float(c[3]), float(c[4])))
    return out


def aggregate(c15, length_min, merge_tail=False):
    """Session-aligned candles built from 15m candles. A candle is kept only if ALL its 15m parts exist."""
    groups = {}
    full = (SESSION_END - SESSION_START) // length_min
    for (t, o, h, l, c) in c15:
        dt = datetime.fromtimestamp(t, IST)
        m = dt.hour * 60 + dt.minute
        if m < SESSION_START or m >= SESSION_END:
            continue
        slot = (m - SESSION_START) // length_min
        if merge_tail and slot >= full:
            slot = full - 1                                   # TradingView has no separate 15:15-15:30 45m candle: it belongs to the 14:30 one
        groups.setdefault((dt.date(), slot), []).append((t, o, h, l, c))
    bars = []
    for (d, slot), g in sorted(groups.items()):
        g.sort()
        start_m = SESSION_START + slot * length_min
        end_m = min(start_m + length_min, SESSION_END)
        if merge_tail and slot == full - 1:
            end_m = SESSION_END
        if len(g) != (end_m - start_m) // 15:
            continue
        first = datetime.fromtimestamp(g[0][0], IST)
        if first.hour * 60 + first.minute != start_m:
            continue
        bars.append({"t": g[0][0], "end": g[0][0] + (end_m - start_m) * 60, "date": d, "start_m": start_m, "end_m": end_m,
                     "o": g[0][1], "h": max(x[2] for x in g), "l": min(x[3] for x in g), "c": g[-1][4]})
    return bars


TSI_SRC = env("TSI_SOURCE", "hl2")                      # the price the 45m TSI is built from (matched TradingView best)


def b45_bars(c15):
    return aggregate(c15, 45, merge_tail=True)


def src45(bars):
    if TSI_SRC == "close":
        return [b["c"] for b in bars]
    return [(b["h"] + b["l"]) / 2.0 for b in bars]


def readings(c15):
    """One reading per finished 1h candle, taken at that 1h candle's close (10:15, 11:15 ... 15:15), exactly what a chart set to
    '45m, wait for timeframe closes' shows at that moment: the newest 45m candle that has FINISHED by then."""
    b45, b60 = b45_bars(c15), aggregate(c15, 60)
    if len(b45) < MIN_BARS:
        return []
    tsi, sig = FD.tsi_series(src45(b45))
    ends45 = [b["end"] for b in b45]
    out = []
    for hb in b60:
        if hb["end_m"] - hb["start_m"] < 60:
            continue                                            # the short 15:15-15:30 candle: no hourly message for it
        k = bisect.bisect_right(ends45, hb["end"]) - 1
        if k < 0:
            continue
        out.append({"h": hb, "b": b45[k], "known": hb["end"], "price": hb["c"], "tsi": tsi[k], "sig": sig[k], "diff": tsi[k] - sig[k]})
    return out


def crossovers(rs):
    """Crossover events between consecutive readings: [(direction, reading)]."""
    ev = []
    for prev, cur in zip(rs, rs[1:]):
        if prev["diff"] <= 0 < cur["diff"]:
            ev.append((1, cur))
        elif prev["diff"] >= 0 > cur["diff"]:
            ev.append((-1, cur))
    return ev


def ema_signals(c15):
    """2h EMA(5) of closes vs every finished 1h candle close.
    A 1h close is compared with the EMA of the last 2h candle that had already closed before that 1h candle's
    close (same side as comparing with the still-forming 2h EMA). Returns {"events": [...], "last": {...}}.
    Event: {"dir": +1 close above / -1 close below, "h": 1h candle, "close", "ema", "tsi_state": +1/-1/0, "known"}."""
    b45, b60, b120 = b45_bars(c15), aggregate(c15, 60), aggregate(c15, 120)
    if len(b120) < EMA_LEN + 3 or len(b45) < MIN_BARS:
        return {"events": [], "last": None}
    e2 = FD.ema([b["c"] for b in b120], EMA_LEN)
    ends2 = [b["end"] for b in b120]
    tsi, sig = FD.tsi_series(src45(b45))
    ends45 = [b["end"] for b in b45]
    rows = []
    for hb in b60:
        j = bisect.bisect_right(ends2, hb["t"]) - 1            # last 2h candle finished at or before this 1h candle OPENED
        if j < EMA_LEN:
            continue
        k = bisect.bisect_right(ends45, hb["end"]) - 1          # latest 45m candle finished when this 1h candle closed
        state = 0
        if k >= 0:
            d = tsi[k] - sig[k]
            state = 1 if d > 0 else -1 if d < 0 else 0
        side = 1 if hb["c"] > e2[j] else -1 if hb["c"] < e2[j] else 0
        if hb["end_m"] - hb["start_m"] < 60:
            continue
        rows.append({"h": hb, "close": hb["c"], "ema": e2[j], "side": side, "state": state, "known": hb["end"]})
    events = []
    for prev, cur in zip(rows, rows[1:]):
        if prev["side"] <= 0 < cur["side"] or prev["side"] >= 0 > cur["side"]:
            if cur["side"] != 0:
                events.append({"dir": cur["side"], **{k: cur[k] for k in ("h", "close", "ema", "state", "known")}})
    return {"events": events, "last": rows[-1] if rows else None}


def alert_events(es):
    """The events you asked for: TSI bullish + close below the EMA, TSI bearish + close above the EMA."""
    return [e for e in es["events"] if (e["state"] == 1 and e["dir"] == -1) or (e["state"] == -1 and e["dir"] == 1)]


# ----------------------------------- state -----------------------------------
def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    with open(STATE_FILE, "w") as f:
        json.dump(st, f, indent=1, sort_keys=True)


def load_token(today, now=None):
    """Today's saved login. A FYERS login dies at 6:30 AM, so one made at 00:34 is already dead by 9:30."""
    try:
        with open(TOKEN_FILE) as f:
            j = json.load(f)
        if j.get("day") == today and j.get("token"):
            if now is not None and j.get("ts"):
                made = datetime.fromtimestamp(j["ts"], IST)
                dies = made.replace(hour=6, minute=30, second=0, microsecond=0)
                if dies <= made:
                    dies += timedelta(days=1)
                if now >= dies:
                    return None
            return j["token"]
    except Exception:
        pass
    return None


# ----------------------------------- telegram: buttons and messages -----------------------------------
def send_buttons(text, rows):
    """Send a message with tappable buttons. rows = [[(label, callback_data), ...], ...]"""
    print(text, flush=True)
    payload = {"chat_id": TG_CHAT_ID, "text": text[:3900],
               # a keyboard under the message: tapping a key SENDS its text as a normal message from you ("I bought XYZ");
               # the bot reads that message the next time it runs
               "reply_markup": {"keyboard": [[{"text": re.sub(r"^[^\w]+", "", a)} for a, b in row] for row in rows],
                                "resize_keyboard": True, "one_time_keyboard": True}}
    try:
        r = requests.post("https://api.telegram.org/bot%s/sendMessage" % TG_TOKEN, json=payload, timeout=20)
        if not r.json().get("ok"):
            print("Telegram error:", r.text, flush=True)
            send(text)                                           # fall back to a plain message
    except Exception as e:
        print("Telegram send failed:", e, flush=True)
        send(text)


def out_buttons(sym):
    return [[("✅ I am out of %s" % sym, "out:" + sym), ("🔄 Still holding %s" % sym, "hold:" + sym)]]


# ----------------------------------- telegram: what you send -----------------------------------
WORDS = {"list", "/list", "status", "/status", "help", "/help", "/start", "start", "hi", "hello", "ok", "thanks"}


ALIASES = {"POLICYBAZAAR": "POLICYBZR", "COCHINSHIPYARD": "COCHINSHIP", "GARDENREACH": "GRSE", "MAHANAGARGAS": "MGL",
           "TUBEINVESTMENTS": "TIINDIA", "TATACONSUMER": "TATACONSUM", "AUROBINDOPHARMA": "AUROPHARMA", "AUROBINDO": "AUROPHARMA",
           "PIDILITE": "PIDILITIND", "PIDILITEINDUSTRIES": "PIDILITIND", "DEEPAKNITRITE": "DEEPAKNTR", "DEEPAKFERTILIZER": "DEEPAKFERT",
           "DEEPAKFERTILIZERS": "DEEPAKFERT", "ADANIENTERPRISES": "ADANIENT", "ADANIENERGYSOLUTIONS": "ADANIENSOL",
           "SUNPHARMACEUTICAL": "SUNPHARMA", "SUNPHARMACEUTICALS": "SUNPHARMA", "ESCORTSKUBOTA": "ESCORTS", "VOLTASLIMITED": "VOLTAS"}


def known_symbols():
    try:
        return [FD.short(s) for s in FD.symbols()]
    except Exception:
        return []


def norm(sym):
    """Turns what you typed into the NSE symbol: spaces and small spelling slips are forgiven for your 25 stocks
    ("sun pharma", "Sun Pharama" -> SUNPHARMA). Other names are passed on as typed (FYERS says if it does not know them)."""
    sym = sym.strip().upper()
    if sym.startswith("NSE:"):
        sym = sym[4:]
    sym = sym[:-3] if sym.endswith("-EQ") else sym
    sym = re.sub(r"[^A-Z0-9&\-]", "", sym)
    sym = ALIASES.get(sym, sym)
    known = known_symbols()
    if sym not in known:
        close = difflib.get_close_matches(sym, known, n=1, cutoff=0.86)
        if close:
            sym = close[0]
    return sym


def fyers_symbol(sym):
    return "NSE:%s-EQ" % sym


try:                                                             # System 5 is an optional file: delete system5.py and the bot simply stops offering it
    import system5 as S5
except Exception as _e:
    S5 = None
try:                                                             # System 6 is an optional file too: delete system6.py and the bot simply stops offering it
    import system6 as S6
except Exception as _e:
    S6 = None
EXTRA = {5: S5, 6: S6}


def switch_rows():
    rows = [[("System 1 - TSI hourly", "sys:1"), ("System 2 - 5 EMA 15m", "sys:2")]]
    extra = [(m.LABEL, "sys:%d" % n) for n, m in sorted(EXTRA.items()) if m is not None]
    return rows + ([extra] if extra else [])


SWITCH_ROWS = switch_rows()


def switch_system(st, n):
    """You chose System 1 or 2. Only the active one scans and sends alerts; the other one's tracked trades are kept but not watched."""
    if n not in (1, 2) and EXTRA.get(n) is None:
        return ("System %d is not installed (its file is not in the repo). Active stays System %d." % (n, st.get("system", 1)), SWITCH_ROWS)
    st["system"] = n
    note = ""
    if n == 1 and st.get("s2", {}).get("trades"):
        note = "\n⚠️ You still have System 2 trades open (%s). They are NOT watched while System 1 is active." % ", ".join(sorted(st["s2"]["trades"]))
    if n == 2 and st.get("holdings"):
        note = "\n⚠️ System 1 is tracking %s. It is NOT watched while System 2 is active." % ", ".join(sorted(st["holdings"]))
    if n == 1:
        what = "hourly TSI crossover + 2h EMA alerts, as before"
    elif n == 2:
        what = "5 EMA (30m) on the 15m chart. Signals come as one green (bullish) list and one red (bearish) list, with BUY / SELL buttons below"
    else:
        what = EXTRA[n].DESC
    if n in (5, 6) and st.get("s2", {}).get("trades"):
        note += "\n⚠️ You still have System 2 trades open (%s). They are NOT watched while System %d is active." % (", ".join(sorted(st["s2"]["trades"])), n)
    if n == 6:
        note += "\n\nSystem 6: send help for the commands, settings for the numbered settings, status to see what it is doing."
    return ("✅ System %d is now active: %s.%s\n\nSwitch any time: tap a button or send system 1 / 2 / 5 / 6." % (n, what, note), SWITCH_ROWS)


def poll_commands(st, now_ts):
    """Read what you sent the bot since last time. A plain stock name = "I bought it, track it".
    Returns the replies as [(text, buttons or None)]."""
    replies = []
    try:
        r = requests.get("https://api.telegram.org/bot%s/getUpdates" % TG_TOKEN,
                         params={"offset": st.get("tg_offset", 0), "timeout": 0}, timeout=20).json()
    except Exception as e:
        print("Telegram read failed:", e, flush=True)
        return replies
    if not r.get("ok"):
        print("Telegram read problem:", r, flush=True)
        return replies
    holdings = st.setdefault("holdings", {})

    def track(sym, when):
        if sym in holdings:
            replies.append(("You are already tracked in %s." % sym, out_buttons(sym)))
        else:
            holdings[sym] = {"since": when, "entry_ts": None}      # the entry is worked out from its bullish crossover in the scan

    def untrack(sym):
        h = holdings.pop(sym, None)
        replies.append(("👍 Noted - you are out of %s. I stopped tracking it." % sym if h else "I was not tracking %s." % sym, None))
        if h:
            st.setdefault("closed", []).append({"sym": sym, "entry_price": h.get("entry_price"), "entry_label": h.get("entry_label")})

    for u in r.get("result", []):
        st["tg_offset"] = u["update_id"] + 1
        cq = u.get("callback_query")
        if cq:                                                   # you pressed a button
            chat = ((cq.get("message") or {}).get("chat") or {}).get("id")
            if str(chat) != str(TG_CHAT_ID):
                continue
            try:
                requests.post("https://api.telegram.org/bot%s/answerCallbackQuery" % TG_TOKEN, data={"callback_query_id": cq["id"]}, timeout=10)
            except Exception:
                pass
            action, _, sym = (cq.get("data") or "").partition(":")
            if action == "out":
                untrack(sym)
            elif action == "hold":
                replies.append(("🔄 OK, still holding %s - I keep watching and will warn you on the next bearish crossover." % sym, None))
            elif action == "in":
                track(sym, int((cq.get("message") or {}).get("date") or now_ts))
            continue
        m = u.get("message") or {}
        if str((m.get("chat") or {}).get("id")) != str(TG_CHAT_ID):
            continue
        text = re.sub(r"^[^\w/]+", "", (m.get("text") or "").strip())          # drop a leading emoji
        when = int(m.get("date") or now_ts)
        low = text.lower()
        if looks_like_code(text):
            try_code(st, m.get("message_id"), text, m.get("date"))
            continue
        msw = re.match(r"^/?(?:system|sys)\s*([1256])\b", text, re.I) or re.match(r"^s([1256])$", low)
        if msw:
            replies.append(switch_system(st, int(msw.group(1))))
            continue
        if low in ("system", "/system", "menu", "/menu", "systems"):
            replies.append(("Active: System %d.\nSystem 1 = hourly TSI crossover + 2h EMA alerts.\nSystem 2 = 5 EMA (30m) on the 15m chart with BUY / SELL buttons.%s\nTap one:" % (st.get("system", 1), "".join("\nSystem %d = %s." % (n, m.DESC) for n, m in sorted(EXTRA.items()) if m is not None)), SWITCH_ROWS))
            continue
        cur = st.get("system", 1)
        if cur in (2, 5, 6) or re.match(r"^sl\s", text, re.I):
            mod = EXTRA.get(cur) if cur in (5, 6) else S2
            r2 = (mod or S2).handle_text(st, text, when)
            if r2 is not None:
                replies += r2
            elif cur in (2, 5, 6) and text:
                replies.append(("System %d is active. I did not understand \"%s\". Messages: help | list | OUT <name> | system 1 / 2 / 5 / 6" % (cur, text[:40]), None))
            continue
        mo = re.match(r"^/?(?:i\s+(?:am\s+)?)?(?:out|sell|sold|exit|close)(?:@\w+)?(?:\s+of)?\s+([A-Za-z0-9&\-\.: ]+?)(?:\s+[0-9.]+)?\s*$", text, re.I)
        mi = re.match(r"^/?(?:i\s+)?(?:in|buy|bought|long)(?:@\w+)?\s+([A-Za-z0-9&\-\.: ]+?)(?:\s+[0-9.]+)?\s*$", text, re.I)
        mh = re.match(r"^still\s+holding\s+([A-Za-z0-9&\-\.: ]+?)\s*$", text, re.I)
        if mo:
            untrack(norm(mo.group(1)))
        elif mi:
            track(norm(mi.group(1)), when)
        elif mh:
            replies.append(("🔄 OK, still holding %s - I keep watching and will warn you on the next bearish crossover." % norm(mh.group(1)), None))
        elif low in ("list", "/list", "status", "/status"):
            if holdings:
                replies.append(("Tracking your position(s):\n" + "\n".join("%s%s" % (s, " from %s at about %.2f" % (h["entry_label"], h["entry_price"])
                                                                                  if h.get("entry_ts") else " (working out the entry)") for s, h in sorted(holdings.items())), None))
            else:
                replies.append(("No positions tracked. Just send me a stock name, for example: RELIANCE", None))
        elif low in WORDS:
            replies.append(("Just send me the stock name when you buy, for example: RELIANCE\nI track it from its latest bullish signal, "
                            "send you its performance every morning, and warn you when the 1h TSI turns bearish.\n"
                            "Other messages: list | out RELIANCE", None))
        elif re.match(r"^[A-Za-z0-9&\-\. ]{1,30}$", text):
            track(norm(text), when)
        elif text:
            replies.append(("I did not understand \"%s\". Send a stock name, for example: RELIANCE" % text[:40], None))
    return replies


# ----------------------------------- scan -----------------------------------
def fmt_time(ts):
    return datetime.fromtimestamp(ts, IST).strftime("%H:%M")


def fmt_when(ts):
    return datetime.fromtimestamp(ts, IST).strftime("%d %b %H:%M")


def entry_from(rs, c15, es):
    """Entry = the latest BULLISH signal: a bullish TSI crossover or a 1h close above the 2h 5 EMA (whichever is newer).
    Returns (entry_ts, price, label, warning)."""
    ev = crossovers(rs)
    cands = [(e[1]["known"], e[1]["price"], "bullish TSI crossover, %s" % fmt_when(e[1]["known"])) for e in ev if e[0] == 1]
    cands += [(e["known"], e["close"], "1h close above the 2h 5 EMA, %s" % fmt_when(e["known"])) for e in es["events"] if e["dir"] == 1]
    if not cands:
        px = c15[-1][4]
        return int(c15[-1][0] + 900), px, "now (no bullish signal in the last %d days)" % HIST_DAYS, ""
    ts, px, label = max(cands, key=lambda x: x[0])
    warn = ""
    if ev and ev[-1][0] == -1 and ev[-1][1]["known"] > ts:
        warn = "\n⚠️ The 1h TSI already turned BEARISH on %s - you may be late." % fmt_when(ev[-1][1]["known"])
    return ts, px, label, warn


def ema_text(es):
    last = es["last"] if es else None
    if not last:
        return ""
    return "\n   2h 5 EMA %.2f: last 1h close %.2f is %s it" % (last["ema"], last["close"], "ABOVE" if last["side"] > 0 else "BELOW" if last["side"] < 0 else "on")


def performance_line(sym, h, c15, rs, es=None):
    px = c15[-1][4]
    since = [c for c in c15 if c[0] >= h["entry_ts"] - 900]
    hi = max([c[2] for c in since] or [px])
    lo = min([c[3] for c in since] or [px])
    days = len({datetime.fromtimestamp(c[0], IST).date() for c in since}) or 1
    e = h["entry_price"]
    state = "still bullish" if rs and rs[-1]["diff"] > 0 else "BEARISH now"
    tsi = "TSI %.1f vs signal %.1f (%s)" % (rs[-1]["tsi"], rs[-1]["sig"], state) if rs else ""
    return ("%s - since the entry signal (%s, about %.2f): now %.2f (%+.2f%%) | trading day %d\n"
            "   highest since entry %.2f (%+.2f%%), lowest %.2f (%+.2f%%)\n   %s%s" % (
                sym, h["entry_label"], e, px, (px / e - 1) * 100, days, hi, (hi / e - 1) * 100, lo, (lo / e - 1) * 100, tsi, ema_text(es)))


def wait_for_candle(token, sym, now):
    """The run may start up to ~2.5 minutes BEFORE a quarter-hour (the cron job fires early to cover GitHub's start-up time).
    Then sleep until the candle closes, and check one stock every 3 s (at most PROBE_MAX_SEC) until FYERS has published it."""
    now_ts = int(time.time())
    to_next = ((now_ts // 900) + 1) * 900 - now_ts
    if 0 < to_next <= 150:
        print("candle closes in %d s - waiting" % to_next, flush=True)
        time.sleep(to_next + 1)
    now_ts = int(time.time())
    exp_start = (now_ts // 900) * 900 - 900                     # IST is a whole number of quarter-hours from UTC
    d = datetime.fromtimestamp(exp_start, IST)
    if d.date() != datetime.now(IST).date() or not (SESSION_START <= d.hour * 60 + d.minute <= SESSION_END - 15):
        return True
    if now_ts - exp_start > 900 + 300:
        return True                                              # a late run: that candle was published long ago
    waited = 0
    while True:
        try:
            if any(int(c[0]) == exp_start for c in FD.history(token, fyers_symbol(sym), resolution="15", days=3)):
                if waited:
                    print("candle %s appeared after %d s" % (fmt_time(exp_start), waited), flush=True)
                return True
        except FD.RateLimited:
            return False
        except FD.FyersError as e:
            print("probe problem:", e, flush=True)
        if waited >= PROBE_MAX_SEC:
            print("candle %s not published after %d s - scanning anyway" % (fmt_time(exp_start), waited), flush=True)
            return False
        time.sleep(3)
        waited += 3


def scan(token, st, now, poll_only=False):
    """poll_only: just read your Telegram taps/messages and start tracking a stock you just bought; no alerts, no morning note."""
    now_ts = int(now.timestamp())
    today = now.strftime("%Y-%m-%d")
    minute = now.hour * 60 + now.minute
    holdings = st.setdefault("holdings", {})
    out = []                                                     # [(text, buttons)]

    morning = (not poll_only) and st.get("day") != today                             # first run of a new day
    if morning:
        st.update(day=today, reminded=False, summary=False)

    out += poll_commands(st, now_ts)

    # before the first reading of the day (10:45) nothing new can exist: only look at your positions
    if poll_only:
        syms = sorted(s for s, h_ in holdings.items() if not h_.get("entry_ts"))
    elif minute < hm("10:10"):
        syms = sorted(set(holdings))
    else:
        syms = sorted(set(FD.short(s) for s in FD.symbols()) | set(holdings))
    watermarks = st.setdefault("watermark", {})
    if syms and not poll_only:
        wait_for_candle(token, syms[0], now)
    buys, emas, exits, errors, scanned, stopped = [], [], [], [], 0, None
    seen = {}
    for n, sym in enumerate(syms):
        if n:
            time.sleep(FD.PACE_SECONDS)
        try:
            candles = FD.history(token, fyers_symbol(sym), resolution="15", days=HIST_DAYS)
        except FD.RateLimited as e:
            stopped = "%s (stopped after %d of %d stocks)" % (e, n, len(syms))
            break
        except FD.FyersError as e:
            errors.append("%s: %s" % (sym, e))
            if sym in holdings and not holdings[sym].get("entry_ts"):
                holdings.pop(sym)
                out.append(("⚠️ I could not read %s from FYERS (%s), so I am not tracking it. Check the stock name." % (sym, e), None))
            continue
        c15 = completed_15m(candles, now_ts)
        rs = readings(c15)
        if not rs:
            errors.append("%s: not enough candles" % sym)
            continue
        scanned += 1
        es = ema_signals(c15)
        seen[sym] = (c15, rs, es)
        mark = watermarks.get(sym)
        if not poll_only:
            watermarks[sym] = min(now_ts, c15[-1][0] + 900)     # never move past data FYERS has not published yet
        h = holdings.get(sym)
        if h is not None and not h.get("entry_ts"):             # a stock you just told me about: find its bullish crossover
            h["entry_ts"], h["entry_price"], h["entry_label"], warn = entry_from(rs, c15, es)
            px = c15[-1][4]
            out.append(("✅ Tracking %s from its latest bullish signal (%s, about %.2f). Now about %.2f (%+.2f%%).%s\n"
                        "I will send its performance every morning and warn you when the 1h TSI turns bearish or the EMA alerts fire." % (
                            sym, h["entry_label"], h["entry_price"], px, (px / h["entry_price"] - 1) * 100, warn), out_buttons(sym)))
        if poll_only or mark is None:
            continue                                            # first time we see this stock: start from now, no old alerts
        for d, rd in crossovers(rs):
            known = rd["known"]
            if not (mark < known <= now_ts):
                continue
            kt = datetime.fromtimestamp(known, IST)
            if d == 1:
                if kt.hour * 60 + kt.minute > hm(LAST_ENTRY) or now_ts - known > MAX_AGE_MIN * 60:
                    continue
                buys.append((sym, rd, known))
            elif h is not None and h.get("entry_ts") and known > h["entry_ts"]:
                exits.append((sym, rd, known))
        for e in alert_events(es):
            if mark < e["known"] <= now_ts and now_ts - e["known"] <= MAX_AGE_MIN * 60 \
                    and datetime.fromtimestamp(e["known"], IST).hour * 60 + datetime.fromtimestamp(e["known"], IST).minute <= hm(LAST_ENTRY):
                emas.append((sym, e))

    for sym, rd, known in exits:
        h, (c15, rs, es_) = holdings[sym], seen[sym]
        px = c15[-1][4]
        out.append(("🔴 TIME TO EXIT %s - the 1h TSI turned BEARISH.\n1h candle %s-%s, confirmed %s IST | now about %.2f | TSI %.1f vs signal %.1f\n"
                    "Since the entry signal (%s, about %.2f): %+.2f%%.\nWhen you have sold, press the button." % (
                        sym, fmt_time(rd["h"]["t"]), fmt_time(rd["h"]["end"]), fmt_time(known), px, rd["tsi"], rd["sig"],
                        h["entry_label"], h["entry_price"], (px / h["entry_price"] - 1) * 100), out_buttons(sym)))
    if buys or emas:
        parts, rows_, seen_b = [], [], set()
        if buys:
            parts.append("🟢 BULLISH 1h TSI crossover (%d):\n%s" % (len(buys), "\n".join(
                "%s  about %.2f | 1h candle %s-%s, confirmed %s | TSI %.1f vs signal %.1f" % (
                    sym, rd["price"], fmt_time(rd["h"]["t"]), fmt_time(rd["h"]["end"]), fmt_time(known), rd["tsi"], rd["sig"])
                for sym, rd, known in sorted(buys, key=lambda x: x[0]))))
        if emas:
            lines = []
            for sym, e in sorted(emas, key=lambda x: x[0]):
                if e["dir"] == -1:
                    what = "closed BELOW the 2h 5 EMA while the TSI is bullish"
                else:
                    what = "closed ABOVE the 2h 5 EMA while the TSI is bearish"
                lines.append("%s  1h candle %s-%s %s: close %.2f vs EMA %.2f%s" % (
                    sym, fmt_time(e["h"]["t"]), fmt_time(e["h"]["end"]), what, e["close"], e["ema"], "  (you are tracking this)" if sym in holdings else ""))
            parts.append("🔔 2h 5 EMA alert (%d):\n%s" % (len(emas), "\n".join(lines)))
        for sym in sorted({x[0] for x in buys} | {x[0] for x in emas}):
            if sym in seen_b:
                continue
            seen_b.add(sym)
            rows_.append([("✅ I am out of %s" % sym, "out:" + sym), ("🔄 Still holding %s" % sym, "hold:" + sym)] if sym in holdings
                         else [("📌 I bought %s" % sym, "in:" + sym)])
        foot = "\n\nIf you buy, press the button (or just send me the stock name)." if any(r[0][1].startswith("in:") for r in rows_) else \
            "\n\nPress I am out when you have sold, or Still holding to keep watching."
        out.append(("\n\n".join(parts) + foot, rows_))

    if morning and holdings:                                     # every morning until you press Out
        lines = [performance_line(s, h, *seen[s]) for s, h in sorted(holdings.items()) if h.get("entry_ts") and s in seen]
        if lines:
            out.append(("☀️ Morning update - %s (price as of the last finished 15-minute candle):\n\n%s\n\nPress a button when you are out." % (
                now.strftime("%d %b"), "\n\n".join(lines)), [[("✅ I am out of %s" % s, "out:" + s)] for s in sorted(holdings) if s in seen and holdings[s].get("entry_ts")]))
    if env("EOD_NOTE", "0") == "1" and holdings and not st.get("reminded") and minute >= hm(REMIND_AT):
        out.append(("ℹ️ Market closes at 15:30. I am still tracking: %s. Close intraday trades yourself; I keep watching the rest until you press Out." %
                    ", ".join(sorted(holdings)), None))
        st["reminded"] = True
    if env("DAILY_SUMMARY", "0") == "1" and minute >= hm("15:30") and not st.get("summary"):
        out.append(("✅ Scan summary %s: %d stocks scanned, %d problem(s)." % (today, scanned, len(errors)), None))
        st["summary"] = True
    if stopped:
        out.append(("⚠️ " + stopped, None))
    if errors:
        out.append(("⚠️ %d stock problem(s): %s" % (len(errors), "; ".join(errors[:6])), None))
    for text, buttons in out:
        send_buttons(text, buttons) if buttons else send(text)
    return [t for t, _ in out]


# ----------------------------------- commands -----------------------------------
def tv_diag(c15):
    """Find out which way of building the candles / source reproduces TradingView's number (default: ADANIPOWER, 1h candle
    14:15-15:15 on 16 Nov 2026 shows TSI -2.5311, signal 5.1983)."""
    target_end = datetime.strptime(env("TV_END", "2026-11-16 15:15"), "%Y-%m-%d %H:%M").replace(tzinfo=IST)
    want_t, want_s = float(env("TV_TSI", "-2.5311")), float(env("TV_SIG", "5.1983"))
    te = int(target_end.timestamp())
    srcs = {"close": lambda b: b["c"], "open": lambda b: b["o"], "hl2": lambda b: (b["h"] + b["l"]) / 2,
            "hlc3": lambda b: (b["h"] + b["l"] + b["c"]) / 3, "ohlc4": lambda b: (b["o"] + b["h"] + b["l"] + b["c"]) / 4}
    sets = {}
    for n in (15, 30, 45, 60, 120):
        full = aggregate(c15, n)
        sets["%dm" % n] = full
        sets["%dm no short last candle" % n] = [b for b in full if b["end_m"] - b["start_m"] == n]
    for n in (45, 60):                                           # the short closing candle folded into the day's last full candle
        merged = []
        for b in aggregate(c15, n):
            if merged and merged[-1]["date"] == b["date"] and b["end_m"] - b["start_m"] < n:
                m = merged[-1]
                m.update({"end": b["end"], "end_m": b["end_m"], "h": max(m["h"], b["h"]), "l": min(m["l"], b["l"]), "c": b["c"]})
            else:
                merged.append(dict(b))
        sets["%dm closing candle merged into the last one" % n] = merged
    sets["15m"] = [{"t": t, "end": t + 900, "o": o, "h": h, "l": l, "c": c, "start_m": 0, "end_m": 15} for (t, o, h, l, c) in c15]
    rows = []
    for name, bars in sets.items():
        for sname, f in srcs.items():
            if sname != "close" and not name.startswith(("45m", "60m")):
                continue
            if len(bars) < 60:
                continue
            t, sg = FD.tsi_series([f(b) for b in bars])
            cand = [(abs(t[k] - want_t) + abs(sg[k] - want_s), k) for k, b in enumerate(bars)
                    if datetime.fromtimestamp(b["t"], IST).date() == target_end.date()]
            if not cand:
                continue
            dist, k = min(cand)
            rows.append((dist, name, sname, t[k], sg[k], "%s-%s" % (fmt_time(bars[k]["t"]), fmt_time(bars[k]["end"]))))
    print("--- which setup and candle give TradingView's TSI %.4f / signal %.4f on %s? (closest first) ---" % (want_t, want_s, target_end.strftime("%d %b")))
    for dist, name, sname, t, sg, when in sorted(rows)[:12]:
        print("%-22s %-5s candle %-11s TSI %8.4f  signal %8.4f  gap %.3f" % (name[:22], sname, when, t, sg, dist))
    print("--- end of search ---")


def cmd_check(token, now):
    sym = FD.short(FD.symbols()[0])
    candles = FD.history(token, fyers_symbol(sym), resolution="15", days=HIST_DAYS)
    now_ts = int(now.timestamp())
    c15 = completed_15m(candles, now_ts)
    print("%s: %d fifteen-minute candles received, %d finished." % (sym, len(candles), len(c15)))
    if candles:
        for label, c in (("first", candles[0]), ("last", candles[-1])):
            print("%s candle: epoch %s -> %s IST  O %s H %s L %s C %s" % (label, c[0], datetime.fromtimestamp(int(c[0]), IST), c[1], c[2], c[3], c[4]))
    days = {}
    for c in c15:
        d = datetime.fromtimestamp(c[0], IST)
        days.setdefault(d.date(), []).append(d.strftime("%H:%M"))
    if days:
        d = max(days)
        print("Latest day %s: first candle starts %s, last candle starts %s, %d candles (a full day has 25: 09:15 to 15:15)" % (
            d, days[d][0], days[d][-1], len(days[d])))
    b45, b60 = b45_bars(c15), aggregate(c15, 60)
    print("45m candles: %d | 1h candles: %d" % (len(b45), len(b60)))
    if len(b45) >= MIN_BARS:
        t45, s45 = FD.tsi_series(src45(b45))
        print("--- every 45m candle of the last days: close, TSI, signal (compare with TradingView) ---")
        for k in range(max(0, len(b45) - 32), len(b45)):
            print("%s %s-%s  close %.2f  TSI %.4f  signal %.4f" % (datetime.fromtimestamp(b45[k]["t"], IST).strftime("%d %b"),
                  fmt_time(b45[k]["t"]), fmt_time(b45[k]["end"]), b45[k]["c"], t45[k], s45[k]))
        print("--- end of table; %d 45m candles were used for the calculation ---" % len(b45))
    tv_diag(c15)
    rs = readings(c15)
    for rd in rs[-6:]:
        print("1h %s-%s closes -> newest finished 45m candle %s-%s: TSI %.2f signal %.2f diff %+.2f" % (
            fmt_time(rd["h"]["t"]), fmt_time(rd["h"]["end"]), fmt_time(rd["b"]["t"]), fmt_time(rd["b"]["end"]),
            rd["tsi"], rd["sig"], rd["diff"]))
    for d, rd in crossovers(rs)[-3:]:
        print("Recent crossover: %s on 1h candle %s %s-%s" % ("BULLISH" if d == 1 else "BEARISH",
                                                            datetime.fromtimestamp(rd["h"]["t"], IST).date(), fmt_time(rd["h"]["t"]), fmt_time(rd["h"]["end"])))
    es = ema_signals(c15)
    if es["last"]:
        l = es["last"]
        print("2h 5 EMA %.2f | last finished 1h candle %s-%s close %.2f is %s the EMA | TSI state %s" % (
            l["ema"], fmt_time(l["h"]["t"]), fmt_time(l["h"]["end"]), l["close"], "above" if l["side"] > 0 else "below",
            "bullish" if l["state"] > 0 else "bearish"))
    for e in es["events"][-3:]:
        print("Recent EMA cross: 1h close %s the 2h EMA on %s %s-%s (TSI %s) -> %s" % (
            "ABOVE" if e["dir"] > 0 else "BELOW", datetime.fromtimestamp(e["h"]["t"], IST).date(), fmt_time(e["h"]["t"]), fmt_time(e["h"]["end"]),
            "bullish" if e["state"] > 0 else "bearish", "ALERT" if e in alert_events(es) else "no alert"))
    print("Check finished: no orders exist in this program.")


def find_code(text):
    """The FYERS authorisation code inside what you sent: a whole page address, the code alone, or the code with words around it."""
    t = (text or "").strip()
    m = re.search(r"auth_code=([^&\s]+)", t)
    if m:
        return m.group(1)
    m = re.search(r"eyJ[\w\-\.]{40,}", t)                      # FYERS codes are long and start with eyJ
    if m:
        return m.group(0)
    if len(t) >= 80 and " " not in t:
        return t
    return None


def looks_like_code(text):
    return find_code(text) is not None


def code_age_seconds(code):
    """How old the FYERS code was when I read it (the code carries its own issue time). None if it cannot be read."""
    try:
        part = (code or "").split(".")[1]
        part += "=" * (-len(part) % 4)
        iat = json.loads(base64.urlsafe_b64decode(part)).get("iat")
        return int(time.time() - int(iat)) if iat else None
    except Exception:
        return None


def ist_clock(ts):
    return datetime.fromtimestamp(ts, IST).strftime("%H:%M:%S")


def human_wait(sec):
    sec = max(int(sec), 0)
    return "%d s" % sec if sec < 90 else "%d min %d s" % (sec // 60, sec % 60)


def try_code(st, message_id, text, sent_ts=None):
    """You pasted a code: say so at once, try the login, and ALWAYS tell you how it went. True when the login worked."""
    tg_delete(message_id)
    nowt = time.time()
    age = code_age_seconds(find_code(text))
    bits = []
    if sent_ts:
        bits.append("you sent it %s, I read it %s: it waited %s" % (ist_clock(sent_ts), ist_clock(nowt), human_wait(nowt - sent_ts)))
    if age is not None:
        bits.append("FYERS made the code %s before I read it" % human_wait(age))
    print("login code timing: %s" % ("; ".join(bits) or "unknown"), flush=True)
    send("🔑 Code received%s - logging in to FYERS..." % ((" (" + "; ".join(bits) + ")") if bits else ""))
    try:
        cmd_login(find_code(text), datetime.now(IST))
        return True
    except FD.FyersError as e:
        age = code_age_seconds(find_code(text))
        if age is None:
            hint = "I could not read the time this code was made."
        elif age > 150:
            hint = "This code was already %d minutes %d seconds old when I read it. FYERS accepts a code only for a minute or two, so it had expired." % (age // 60, age % 60)
        else:
            hint = "This code was only %d seconds old, so it was fresh and FYERS still refused it. That points to the app id or secret, or to a code that was already used once." % age
        send("❌ That code did not work (%s)\n\n%s\nTap the new link I send next and paste the new code AT ONCE, while I am listening." % (str(e)[:160], hint))
    except (Exception, SystemExit) as e:
        send("❌ Login problem: %s" % (str(e)[:250] or type(e).__name__))
    st["login_prompt_day"] = ""                                  # a code that failed earns ONE fresh link
    return False


def tg_delete(message_id):
    try:
        requests.post("https://api.telegram.org/bot%s/deleteMessage" % TG_TOKEN, data={"chat_id": TG_CHAT_ID, "message_id": message_id}, timeout=10)
    except Exception:
        pass


LOGIN_DAYS = [d.strip()[:3].title() for d in env("LOGIN_DAYS", "Mon,Tue,Wed,Thu,Fri").split(",") if d.strip()]   # days the login link may be sent


def may_prompt(st, now):
    """The login link goes out ONCE per day: only on LOGIN_DAYS, only between LOGIN_FROM_IST and 15:15, and never twice the same day."""
    minute = now.hour * 60 + now.minute
    return (now.strftime("%a") in LOGIN_DAYS and hm(env("LOGIN_FROM_IST", "08:00")) <= minute <= hm("15:15")
            and st.get("login_prompt_day") != now.strftime("%Y-%m-%d"))


def login_prompt(minutes=None):
    tail = ("I am listening for the next %d minutes, so send the code as soon as you have it. After that I read it at my next check." % minutes) if minutes else \
           "You can do this ANY time until 15:15. I read your message at my next check (every few minutes while the poll job runs); " \
           "if the code has expired by then I send you a fresh link."
    send("🔑 FYERS login needed today.\n\n1) Press and hold this link, choose Copy, open it in Chrome and log in:\n%s\n\n"
         "2) You land on a page showing the authorisation code. Press and hold the long code, select all, copy it.\n"
         "3) SEND THE CODE TO ME HERE in this chat.\n\n%s" % (FD.login_link(), tail))


def wait_for_login(st, now, minutes, quiet=False):
    """Listen on Telegram for the code you send. Returns True when the login worked."""
    deadline = time.time() + minutes * 60
    while time.time() < deadline:
        try:
            r = requests.get("https://api.telegram.org/bot%s/getUpdates" % TG_TOKEN,
                             params={"offset": st.get("tg_offset", 0), "timeout": 15}, timeout=30).json()
        except Exception as e:
            print("Telegram read failed:", e, flush=True)
            time.sleep(3)
            continue
        for u in r.get("result", []) if r.get("ok") else []:
            m = u.get("message") or {}
            if str((m.get("chat") or {}).get("id")) != str(TG_CHAT_ID):
                st["tg_offset"] = u["update_id"] + 1
                continue
            text = (m.get("text") or "").strip()
            if not looks_like_code(text):
                continue                                         # keep other messages for the normal scan
            st["tg_offset"] = u["update_id"] + 1
            if try_code(st, m.get("message_id"), text, m.get("date")):
                return True
        time.sleep(2)
    if not quiet:
        send("⏰ I did not get a login code in %d minutes. Run login-link in GitHub or wait for the next prompt." % minutes)
    return False


def save_token(token, now):
    os.makedirs(os.path.dirname(TOKEN_FILE) or ".", exist_ok=True)
    with open(TOKEN_FILE, "w") as f:
        json.dump({"day": now.strftime("%Y-%m-%d"), "token": token, "ts": int(now.timestamp())}, f)
    with open(NEW_TOKEN_MARK, "w") as f:
        f.write("new")


def save_refresh(refresh, now):
    os.makedirs(os.path.dirname(REFRESH_FILE) or ".", exist_ok=True)
    with open(REFRESH_FILE, "w") as f:
        json.dump({"refresh_token": refresh, "issued": now.strftime("%Y-%m-%d")}, f)


def cmd_login(code, now):
    token = FD.get_token(code)
    save_token(token, now)
    extra = ""
    if FD.LAST_REFRESH:
        save_refresh(FD.LAST_REFRESH, now)
        extra = " Automatic daily renewal is armed for the next %d days." % REFRESH_DAYS
    send("✅ FYERS login OK for %s. The stock scans can run now.%s" % (now.strftime("%d %b %Y"), extra))


def try_refresh(now):
    """Every morning: get today's token without you (FYERS_PIN secret + the refresh token of your last login).
    Returns "" when it worked, otherwise the reason it did not."""
    pin = env("FYERS_PIN")
    if not pin:
        return "no FYERS_PIN secret is set"
    try:
        with open(REFRESH_FILE) as f:
            r = json.load(f)
        refresh, issued = r["refresh_token"], r.get("issued", "")
    except Exception:
        return "no refresh token saved yet (this is normal before your first login)"
    try:
        token, new_refresh = FD.refresh_access(refresh, pin)
    except FD.FyersError as e:
        return str(e)
    save_token(token, now)
    if new_refresh:
        save_refresh(new_refresh, now)
        issued = now.strftime("%Y-%m-%d")
    try:
        left = REFRESH_DAYS - (now.date() - datetime.strptime(issued, "%Y-%m-%d").date()).days
    except Exception:
        left = None
    note = ""
    if left is not None:
        note = " Manual login is needed again in about %d day(s)." % max(left, 0) if left <= 4 else " (%d days of automatic renewal left)" % left
    send("✅ FYERS auto-login OK for %s.%s" % (now.strftime("%d %b %Y"), note))
    return ""


def telegram_login(st, now, minutes, why=""):
    if why:
        print("Automatic renewal did not work:", why, flush=True)
    login_prompt(minutes)
    return wait_for_login(st, now, minutes)


def morning_report(token, st, now):
    """Once a day, right after the login: for every stock, is the 1h TSI bullish or bearish, and when was the last BULLISH crossover."""
    today = now.strftime("%Y-%m-%d")
    if st.get("report_day") == today:
        return
    now_ts = int(now.timestamp())
    holdings = st.get("holdings", {})
    syms = sorted(set(FD.short(s) for s in FD.symbols()) | set(holdings))
    bull, bear, errors, stopped = [], [], [], False
    for n, sym in enumerate(syms):
        if n:
            time.sleep(FD.PACE_SECONDS)
        try:
            candles = FD.history(token, fyers_symbol(sym), resolution="15", days=HIST_DAYS)
        except FD.RateLimited:
            errors.append("stopped early: FYERS rate limit")
            stopped = True
            break
        except FD.FyersError as e:
            errors.append("%s: %s" % (sym, e))
            continue
        rs = readings(completed_15m(candles, now_ts))
        if not rs:
            errors.append("%s: not enough candles" % sym)
            continue
        ev = crossovers(rs)
        ups = [r for d, r in ev if d == 1]
        last_up = ("last bullish crossover %s" % fmt_when(ups[-1]["known"])) if ups else "no bullish crossover in the last %d days" % HIST_DAYS
        last = rs[-1]
        mark = " (you are tracking)" if sym in holdings else ""
        if last["diff"] > 0:
            bull.append("%s  BULLISH%s - %s | TSI %.1f vs signal %.1f" % (sym, mark, last_up, last["tsi"], last["sig"]))
        else:
            downs = [r for d, r in ev if d == -1]
            since = " since %s" % fmt_when(downs[-1]["known"]) if downs else ""
            bear.append("%s  bearish%s%s | %s" % (sym, mark, since, last_up))
    text = "📋 TSI status for your stocks - %s (1h chart, TSI 25/13/13 on 45m; times are the 1h candle close)\n" % now.strftime("%d %b %Y")
    if bull:
        text += "\n🟢 Bullish now (%d):\n%s\n" % (len(bull), "\n".join(bull))
    if bear:
        text += "\n🔴 Bearish now (%d):\n%s\n" % (len(bear), "\n".join(bear))
    if errors:
        text += "\n⚠️ %s" % "; ".join(errors[:5])
    send(text)
    if not stopped:
        st["report_day"] = today


S2.NORM = norm
if S5 is not None:
    S5.NORM = norm
if S6 is not None:
    S6.NORM = norm
S2.SEND_BUTTONS = send_buttons
S2.WAIT_FOR_CANDLE = wait_for_candle
for _m in (S5, S6):
    if _m is not None:
        _m.WAIT_FOR_CANDLE = wait_for_candle


def deliver(replies):
    for text, buttons in replies:
        send_buttons(text, buttons) if buttons else send(text)


def main():
    now = datetime.now(IST)
    today = now.strftime("%Y-%m-%d")
    try:
        os.remove(NEW_TOKEN_MARK)                                # set again only if this run creates a login
    except OSError:
        pass
    if "--login" in sys.argv:
        if not env("AUTH_CODE"):                                 # "login" without a code: just send the login link
            login_prompt()
            return
        cmd_login(env("AUTH_CODE"), now)
        return
    st = load_state()
    try:
        if "--login-link" in sys.argv:                           # send the link and stay a few minutes for the code
            if load_token(today, now) is None:
                if may_prompt(st, now):
                    listen = int(env("LOGIN_LISTEN_MIN", "8"))
                    st["login_prompt_day"] = today
                    login_prompt(listen)
                    wait_for_login(st, now, listen, quiet=True)
                else:
                    print("No login link sent: not a login day / outside the login hours / already sent today.", flush=True)
            else:
                send("✅ You are already logged in to FYERS for today.")
            return
        if "--refresh" in sys.argv:                              # the morning job: automatic login, else the link, and it reads your code like a poll run
            sys.argv.append("--poll")
        token = load_token(today, now)
        if not token:
            minute = now.hour * 60 + now.minute
            deliver(poll_commands(st, int(now.timestamp())))     # a code you sent is turned into a login right here
            token = load_token(today, now)
            if not token and now.strftime("%a") in LOGIN_DAYS and hm(env("LOGIN_FROM_IST", "08:00")) <= minute <= hm("15:15"):
                if st.get("refresh_day") != today:
                    st["refresh_day"] = today
                    try_refresh(now)                              # automatic login first, if a PIN is set
                    token = load_token(today, now)
                if not token and may_prompt(st, now):
                    st["login_prompt_day"] = today
                    login_prompt(int(env("LOGIN_LISTEN_MIN", "8")))
                    # stay a few minutes so a code sent right away is used while it is still fresh; later codes are read by the next runs
                    if wait_for_login(st, now, int(env("LOGIN_LISTEN_MIN", "8")), quiet=True):
                        token = load_token(today, now)
            if not token:
                print("No FYERS token yet.")
                return
        sysn = st.get("system", 1)
        if sysn in EXTRA and EXTRA[sysn] is None:                 # you deleted that system's file: go back to System 1
            st["system"], sysn = 1, 1
            send("ℹ️ The system you had active is not in the repo any more, so System 1 is active again.")
        if sysn in (2, 5, 6) and "--check" not in sys.argv:     # Systems 2, 5 and 6: read your messages first (so "system 1" works at once), then their own run
            deliver(poll_commands(st, int(now.timestamp())))
            sysn = st.get("system", 1)                            # you may have switched system in that message
        if sysn in (2, 5, 6) and "--check" not in sys.argv:
            deliver((S2 if sysn == 2 else EXTRA[sysn]).run(token, st, now, full="--poll" not in sys.argv))
            return
        if "--ema" in sys.argv:
            print("System 1 is active, so the System 2 (ema) job did nothing.", flush=True)
            return
        if "--check" not in sys.argv:
            try:
                morning_report(token, st, now)
            except Exception as e:                               # a problem here must never lose the login or stop the scan
                send("⚠️ Could not build the morning status: %s" % str(e)[:200])
        if "--check" in sys.argv:
            cmd_check(token, now)
        elif "--poll" in sys.argv:
            scan(token, st, now, poll_only=True)
        elif "--scan" in sys.argv:
            scan(token, st, now)
        else:
            raise SystemExit("Use --login-link, --login, --refresh, --check, --poll, --scan or --ema.")
    finally:
        save_state(st)


if __name__ == "__main__":
    try:
        main()
    except (FD.FyersError, SystemExit) as e:
        if isinstance(e, SystemExit) and not e.code:
            raise
        send("❌ Stock TSI problem: %s" % (e.code if isinstance(e, SystemExit) else e))
        raise SystemExit(1)
