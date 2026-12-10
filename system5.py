"""System 5 - 75 EMA (15m) + daily EMA3 high/low alerts + Hilega exit watch (stocks, 15m chart). Signals only: it never places an order.
A separate file: delete system5.py and the bot simply stops offering System 5.

ALERT 1  A 15m candle CLOSES above / below the 75 EMA (close source, 15m). Fires on the FIRST close on the new side
         (the candle before it closed on the other side). Message + chart, with the change (points and %) and the volume,
         like the TradingView hover.
ALERT 2  A 15m candle OPENS on one side and CLOSES on the other side of the daily EMA3 of HIGH or of LOW
         (the line of the last closed day). Message + chart, with the candle colour (green / red).
TRADES   You enter by hand: send the stock name (any capitals), e.g.  reliance   or   buy RELIANCE   /   sell RELIANCE   /   RELIANCE 2451.5
         The bot works out the side from the Hilega panel on the 15m chart: RSI line (red) ABOVE the price line (green) = BUY, BELOW = SELL.
EXIT     A BUY is exited when the RSI line (red) crosses BELOW the price line (green); a SELL when it crosses ABOVE it (the opposite crossover only).
NO ALERT of any kind for a candle that closes after 2 p.m. IST (variable S5_LAST_ALERT_HOUR).
         You get an EXIT message with a chart. Send  out RELIANCE  when you are out.
Messages: <name> | buy <name> | sell <name> | <name> <price> | out <name> | list | chart <name> | help | system 1/2/5
"""
import io
import re
import time
from datetime import datetime

import requests

import fyers_daily as FD
from fyers_daily import IST, env

LABEL = "System 5 - 75 EMA + daily EMA3"
DESC = ("15m alerts: a candle closes above/below the 75 EMA, a candle crosses the daily EMA3 high/low, and an exit warning when the Hilega RSI "
        "crosses back against your trade. Charts included. Enter by sending the stock name")
EMA_LEN = int(env("S5_EMA_LEN", "75"))
RSI_LEN = 9
LEVEL = 50
LAST_ALERT_MIN = int(env("S5_LAST_ALERT_HOUR", "14")) * 60   # no alert for a candle that closes after this time (IST); 14 = 2 p.m.
HIST_DAYS = int(env("S5_HIST_DAYS", "30"))
MAX_AGE_MIN = int(env("S5_MAX_AGE_MIN", "20"))
CHARTS_MAX = int(env("S5_CHARTS_MAX", "6"))
CHART_CANDLES = int(env("S5_CHART_CANDLES", "110"))
PACE = float(env("S5_PACE_SECONDS", "0.35"))      # seconds between two stocks (Fyers allows about 10 calls a second)
SESSION_START, SESSION_END = 9 * 60 + 15, 15 * 60 + 30
B15 = 900
LINE = "━━━━━━━━━━━━━━━━"
NORM = lambda s: s.strip().upper()
WAIT_FOR_CANDLE = None                                   # set by tsi_stocks.py
ALIAS = {"L&T": "LT", "LNT": "LT", "LARSEN": "LT", "LARSENTOUBRO": "LT", "LARSEN&TOUBRO": "LT"}


def _norm(text):
    """Any capitals / small letters / spaces -> the NSE symbol (the bot's own matcher, plus a few extra aliases)."""
    n = NORM(text)
    return ALIAS.get(n, n)


# ------------------------------------ small helpers ------------------------------------
def num(x, d=2):
    return ("{:,.%df}" % d).format(x)


def vol(v):
    v = float(v or 0)
    for lim, suf in ((1e7, " Cr"), (1e5, " L"), (1e3, "K")):
        if v >= lim:
            return "%.2f%s" % (v / lim, suf)
    return "%d" % v


def hm(ts):
    return datetime.fromtimestamp(ts, IST).strftime("%H:%M")


def stamp(ts):
    return datetime.fromtimestamp(ts, IST).strftime("%d %b %H:%M")


def mins(ts):
    d = datetime.fromtimestamp(ts, IST)
    return d.hour * 60 + d.minute


def day_of(ts):
    return datetime.fromtimestamp(ts, IST).strftime("%Y-%m-%d")


def s5(st):
    S = st.setdefault("s5", {})
    S.setdefault("trades", {})
    S.setdefault("pending", {})
    S.setdefault("seen", [])
    S.setdefault("chart_req", [])
    return S


# ------------------------------------ maths ------------------------------------
def ema_series(values, n):
    out, e, k = [None] * len(values), None, 2.0 / (n + 1)
    for i, v in enumerate(values):
        if v is None:
            continue
        e = v if e is None else e + k * (v - e)
        out[i] = e
    return out


def wma_series(values, n):
    out = [None] * len(values)
    w = n * (n + 1) / 2.0
    for i in range(len(values)):
        win = values[i - n + 1:i + 1] if i >= n - 1 else None
        if win and all(v is not None for v in win):
            out[i] = sum(v * (k + 1) for k, v in enumerate(win)) / w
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


def prep(raw, now_ts):
    """Finished 15m candles inside the session: list of dicts, oldest first."""
    seen = {}
    for c in raw:
        seen[int(c[0])] = c
    rows = []
    for t in sorted(seen):
        c = seen[t]
        if t + B15 > now_ts or not (SESSION_START <= mins(t) < SESSION_END):
            continue
        rows.append({"t": t, "end": t + B15, "o": float(c[1]), "h": float(c[2]), "l": float(c[3]), "c": float(c[4]),
                     "v": float(c[5]) if len(c) > 5 and c[5] is not None else 0.0})
    return rows


def analyze(raw, now_ts):
    rows = prep(raw, now_ts)
    if len(rows) < EMA_LEN + 30:
        return None
    closes = [r["c"] for r in rows]
    rsi = wilder_rsi(closes, RSI_LEN)
    ctx = {"rows": rows, "ema": ema_series(closes, EMA_LEN), "rsi": rsi, "wma": wma_series(rsi, 21), "ema3r": ema_series(rsi, 3)}
    # daily EMA3 of the day's high and low; a candle uses the line of the LAST CLOSED day (a step line that moves each morning)
    days, order = {}, []
    for r in rows:
        d = day_of(r["t"])
        if d not in days:
            days[d] = [r["h"], r["l"]]
            order.append(d)
        days[d][0] = max(days[d][0], r["h"])
        days[d][1] = min(days[d][1], r["l"])
    eh = el = None
    after = {}
    for d in order:
        eh = days[d][0] if eh is None else eh + 0.5 * (days[d][0] - eh)
        el = days[d][1] if el is None else el + 0.5 * (days[d][1] - el)
        after[d] = (eh, el)
    prev = {}
    for k, d in enumerate(order):
        prev[d] = after[order[k - 1]] if k > 0 else None
    ctx["daily"] = [prev[day_of(r["t"])] for r in rows]
    return ctx


def rsi_side(ctx, i):
    """Hilega-Milega crossover state: +1 = RSI line (red) ABOVE the price line (green) = BUY side, -1 = below = SELL side."""
    a, b = ctx["wma"][i], ctx["ema3r"][i]
    if a is None or b is None or a == b:
        return None
    return 1 if a > b else -1


def hilega_text(ctx, i):
    f = lambda v: "n/a" if v is None else "%.2f" % v
    return "Hilega: RSI %s · RSI line (red) %s · price line (green) %s" % (f(ctx["rsi"][i]), f(ctx["wma"][i]), f(ctx["ema3r"][i]))


def change_text(ctx, i):
    rows = ctx["rows"]
    prev_c = rows[i - 1]["c"] if i > 0 else rows[i]["o"]
    d = rows[i]["c"] - prev_c
    return "%s%s (%s%.2f%%)" % ("+" if d >= 0 else "-", num(abs(d)), "+" if d >= 0 else "-", abs(d) / prev_c * 100.0 if prev_c else 0.0)


def candle_events(ctx, i):
    """Alerts for candle i: [("ema75", dir), ("dhigh", dir), ("dlow", dir)] with dir +1 above / -1 below."""
    rows, ema = ctx["rows"], ctx["ema"]
    r = rows[i]
    out = []
    if i > 0 and ema[i] is not None and ema[i - 1] is not None:
        now_up = r["c"] > ema[i]
        was_up = rows[i - 1]["c"] > ema[i - 1]
        if now_up != was_up:
            out.append(("ema75", 1 if now_up else -1))
    d = ctx["daily"][i]
    if d:
        for kind, v in (("dhigh", d[0]), ("dlow", d[1])):
            if r["o"] < v < r["c"]:
                out.append((kind, 1))
            elif r["o"] > v > r["c"]:
                out.append((kind, -1))
    return out


# ------------------------------------ chart ------------------------------------
def draw_chart(sym, ctx, path, title, mark_t=None, trade=None):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.patches import Rectangle
    except Exception as e:
        print("no chart:", str(e)[:80], flush=True)
        return None
    try:
        n = min(CHART_CANDLES, len(ctx["rows"]))
        rows = ctx["rows"][-n:]
        sl = slice(len(ctx["rows"]) - n, None)
        fig, (a1, a2) = plt.subplots(2, 1, figsize=(13, 8), gridspec_kw={"height_ratios": [3, 1.3]}, sharex=True)
        fig.patch.set_facecolor("#10151c")
        for a in (a1, a2):
            a.set_facecolor("#10151c")
            a.tick_params(colors="#9aa5b1")
            for s in a.spines.values():
                s.set_color("#2a3441")
        lo, hi = min(r["l"] for r in rows), max(r["h"] for r in rows)
        for k, r in enumerate(rows):
            if mark_t and r["t"] == mark_t:
                a1.axvspan(k - 0.5, k + 0.5, color="#ffd54f", alpha=0.18, lw=0)
                a2.axvspan(k - 0.5, k + 0.5, color="#ffd54f", alpha=0.18, lw=0)
            col = "#26a69a" if r["c"] >= r["o"] else "#ef5350"
            a1.plot([k, k], [r["l"], r["h"]], color=col, lw=1)
            a1.add_patch(Rectangle((k - 0.35, min(r["o"], r["c"])), 0.7, max(abs(r["c"] - r["o"]), (hi - lo) * 0.002), color=col))
        e = ctx["ema"][sl]
        xs = [k for k, v in enumerate(e) if v is not None]
        if xs:
            a1.plot(xs, [e[k] for k in xs], color="#ffb300", lw=1.5, label="EMA%d (15m) %s" % (EMA_LEN, num(e[xs[-1]])))
            lo, hi = min(lo, min(e[k] for k in xs)), max(hi, max(e[k] for k in xs))
        dl = ctx["daily"][sl]
        xd = [k for k, d in enumerate(dl) if d]
        if xd:
            hh, ll = [dl[k][0] for k in xd], [dl[k][1] for k in xd]
            a1.step(xd, hh, where="mid", color="#ff8a80", lw=1.3, label="daily EMA3 HIGH %s" % num(hh[-1]))
            a1.step(xd, ll, where="mid", color="#b388ff", lw=1.3, label="daily EMA3 LOW %s" % num(ll[-1]))
            lo, hi = min(lo, min(ll)), max(hi, max(hh))
        if trade:
            a1.axhline(trade["entry"], color="#e6edf3", ls="--", lw=1)
            a1.text(n - 0.4, trade["entry"], " entry %s" % num(trade["entry"]), color="#e6edf3", va="bottom", ha="right", fontsize=9)
            lo, hi = min(lo, trade["entry"]), max(hi, trade["entry"])
        pad = (hi - lo) * 0.06
        a1.set_ylim(lo - pad, hi + pad)
        a1.set_xlim(-1, n)
        a1.legend(loc="upper left", fontsize=8, facecolor="#10151c", edgecolor="#2a3441", labelcolor="#e6edf3")
        a1.set_title(re.sub(r"[^\x20-\x7e]", "", title).strip(" |-"), color="#e6edf3", fontsize=11)
        a1.grid(color="#1c2530", lw=0.5)
        rs, ws, es = ctx["rsi"][sl], ctx["wma"][sl], ctx["ema3r"][sl]
        x2 = [k for k, v in enumerate(rs) if v is not None]
        y2 = [rs[k] for k in x2]
        a2.fill_between(x2, LEVEL, y2, where=[y >= LEVEL for y in y2], interpolate=True, color="#e57373", alpha=0.55, lw=0)
        a2.fill_between(x2, LEVEL, y2, where=[y < LEVEL for y in y2], interpolate=True, color="#26c6da", alpha=0.55, lw=0)
        a2.plot([k for k, v in enumerate(ws) if v is not None], [v for v in ws if v is not None], color="#ff5252", lw=1.2, label="RSI line WMA21 %s" % (num(ws[-1]) if ws and ws[-1] is not None else ""))
        a2.plot([k for k, v in enumerate(es) if v is not None], [v for v in es if v is not None], color="#66bb6a", lw=1.2, label="price line EMA3 %s" % (num(es[-1]) if es and es[-1] is not None else ""))
        a2.plot(x2, y2, color="#ffffff", lw=1.4, label="RSI%d %s" % (RSI_LEN, num(rs[-1]) if rs and rs[-1] is not None else ""))
        a2.axhline(LEVEL, color="#9aa5b1", lw=0.8)
        allv = y2 + [v for v in ws if v is not None] + [v for v in es if v is not None] + [LEVEL]
        if allv:
            a2.set_ylim(max(0, min(allv) - 4), min(100, max(allv) + 4))
        a2.legend(loc="upper left", fontsize=8, ncol=3, facecolor="#10151c", edgecolor="#2a3441", labelcolor="#e6edf3")
        a2.set_ylabel("Hilega-Milega", color="#9aa5b1")
        ticks = list(range(0, n, 10))
        a2.set_xticks(ticks)
        a2.set_xticklabels([datetime.fromtimestamp(rows[k]["t"], IST).strftime("%d %H:%M") for k in ticks], fontsize=8)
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
    except Exception as e:
        print("photo not sent:", e, flush=True)


def card(text, path):
    print(text, flush=True)
    if path:
        send_photo(path, text)
        return None
    return (text, None)


# ------------------------------------ messages ------------------------------------
def alert_text(sym, ctx, i, kind, d):
    r = ctx["rows"][i]
    colour = "🟢 green" if r["c"] >= r["o"] else "🔴 red"
    head_time = "%s–%s" % (hm(r["t"]), hm(r["end"]))
    tail = "Change: %s · Volume: %s\n%s" % (change_text(ctx, i), vol(r["v"]), hilega_text(ctx, i))
    if kind == "ema75":
        return ("%s CLOSED %s %d EMA · %s · 15m\n%s\nCandle %s · %s\nClose %s · EMA%d %s\n%s" % (
            "🟢" if d == 1 else "🔴", "ABOVE" if d == 1 else "BELOW", EMA_LEN, sym, LINE, head_time, colour, num(r["c"]), EMA_LEN, num(ctx["ema"][i]), tail))
    v = ctx["daily"][i][0 if kind == "dhigh" else 1]
    return ("🔔 CROSSED daily EMA3 %s · %s · 15m\n%s\nCandle %s · %s\n%s: open %s → close %s · line %s\n%s" % (
        "HIGH" if kind == "dhigh" else "LOW", sym, LINE, head_time, colour, "Closed ABOVE" if d == 1 else "Closed BELOW",
        num(r["o"]), num(r["c"]), num(v), tail))


def trade_pl(tr, price):
    pts = tr["side"] * (price - tr["entry"])
    return pts, (pts / tr["entry"] * 100.0 if tr["entry"] else 0.0)


def word(side):
    return "BUY" if side == 1 else "SELL"


def exit_text(sym, tr, ctx, i):
    r = ctx["rows"][i]
    pts, pc = trade_pl(tr, r["c"])
    return ("🚪 EXIT SIGNAL · %s trade · %s\n%s\nRSI line (red) crossed %s the price line (green): the opposite crossover\nCandle %s–%s · close %s\n"
            "Change: %s\n%s\n\nEntry %s (%s) → now %s\nIf you exit now: %s%s pts (%s%.2f%%)\nSend  out %s  when you are out" % (
                word(tr["side"]), sym, LINE, "BELOW" if tr["side"] == 1 else "ABOVE",
                hm(r["t"]), hm(r["end"]), num(r["c"]), change_text(ctx, i), hilega_text(ctx, i), num(tr["entry"]), tr.get("entry_label", ""), num(r["c"]),
                "+" if pts >= 0 else "-", num(abs(pts)), "+" if pc >= 0 else "-", abs(pc), sym))


def help_text():
    return ("📖 SYSTEM 5 · HELP\n%s\nEnter a trade: send the stock name, e.g. reliance\n"
            "  or  buy RELIANCE · sell RELIANCE · RELIANCE 2451.5 (your own price)\n"
            "Side: RSI line (red) above the price line (green) = BUY, below = SELL\n"
            "Exit: the opposite crossover, you get an EXIT message\n"
            "No alerts after 2 p.m. IST\n"
            "Info: list · chart <name> · out <name>\n"
            "Switch: system 1 · 2 · 5" % LINE)


# ------------------------------------ typed messages ------------------------------------
def handle_text(st, text, when):
    S = s5(st)
    t = text.strip()
    low = t.lower()
    if low in ("help", "/help", "codes", "/codes", "start", "/start"):
        return [(help_text(), None)]
    if low in ("list", "/list", "status", "/status"):
        if not S["trades"] and not S["pending"]:
            return [("📋 POSITIONS\n%s\nNone. Send a stock name to track a trade, e.g. reliance" % LINE, None)]
        lines = ["📋 POSITIONS · PAPER (no orders)", LINE]
        for sym, tr in sorted(S["trades"].items()):
            lines.append("%s · %s from %s (%s)%s" % (sym, word(tr["side"]), num(tr["entry"]), tr.get("entry_label", ""),
                                                      (" · now %s · %s%s%%" % (num(tr["last"]), "+" if tr["last_pc"] >= 0 else "-", num(abs(tr["last_pc"])))) if tr.get("last") else ""))
        for sym in sorted(S["pending"]):
            lines.append("%s · entry being worked out…" % sym)
        return [("\n".join(lines), None)]
    m = re.match(r"^/?(?:chart|zones?)\s+([A-Za-z0-9&\-\.: ]+?)\s*$", t, re.I)
    if m:
        sym = _norm(m.group(1))
        if sym not in S["chart_req"]:
            S["chart_req"].append(sym)
        return [("📊 Chart for %s noted. The picture comes at my next check (a few minutes)." % sym, None)]
    m = re.match(r"^/?(?:i\s+(?:am\s+)?)?(?:out|exit|close|sold|squareoff)(?:\s+of)?\s+([A-Za-z0-9&\-\.: ]+?)(?:\s+[0-9.]+)?\s*$", t, re.I)
    if m:
        sym = _norm(m.group(1))
        tr = S["trades"].pop(sym, None)
        S["pending"].pop(sym, None)
        if not tr:
            return [("ℹ️ I was not tracking %s." % sym, None)]
        out = ["👍 OUT · %s\n%s\nStopped tracking. %s from %s." % (sym, LINE, word(tr["side"]), num(tr["entry"]))]
        if tr.get("last"):
            pts, pc = trade_pl(tr, tr["last"])
            out[0] += "\nLast price %s → %s%s pts (%s%.2f%%)" % (num(tr["last"]), "+" if pts >= 0 else "-", num(abs(pts)), "+" if pc >= 0 else "-", abs(pc))
        return [(out[0], None)]
    m = re.match(r"^/?(?:(buy|sell|long|short|in)\s+)?([A-Za-z][A-Za-z0-9&\-\. ]{0,29}?)(?:\s+([0-9]+(?:\.[0-9]+)?))?\s*$", t, re.I)
    if m and not re.match(r"^(system|sys|menu|systems)\b", low):
        w = (m.group(1) or "").lower()
        side = 1 if w in ("buy", "long") else -1 if w in ("sell", "short") else None
        sym = _norm(m.group(2))
        if sym in S["trades"]:
            tr = S["trades"][sym]
            return [("ℹ️ Already tracking %s: %s from %s." % (sym, word(tr["side"]), num(tr["entry"])), None)]
        S["pending"][sym] = {"when": when, "side": side, "price": float(m.group(3)) if m.group(3) else None}
        return [("✍️ NOTED · %s\n%s\nI am working out the entry from the last closed 15m candle. The card follows in a few minutes." % (sym, LINE), None)]
    return None


# ------------------------------------ the run ------------------------------------
def last_index_before(ctx, ts):
    k = None
    for i, r in enumerate(ctx["rows"]):
        if r["end"] <= ts:
            k = i
    return k


def resolve_pending(token, S, now_ts, out):
    for sym in list(S["pending"]):
        p = S["pending"][sym]
        try:
            raw = FD.history(token, "NSE:%s-EQ" % sym, resolution="15", days=HIST_DAYS)
            ctx = analyze(raw, now_ts)
        except FD.FyersError as e:
            S["pending"].pop(sym, None)
            out.append(("⚠️ %s: Fyers could not give candles (%s). Check the name and send it again." % (sym, str(e)[:100]), None))
            continue
        if not ctx:
            S["pending"].pop(sym, None)
            out.append(("⚠️ %s: not enough candles to work out the entry. Check the name." % sym, None))
            continue
        i = last_index_before(ctx, p["when"] + 5) if p["when"] < now_ts - 60 else len(ctx["rows"]) - 1
        if i is None:
            i = len(ctx["rows"]) - 1
        side = p.get("side") or rsi_side(ctx, i)
        if side is None:
            S["pending"].pop(sym, None)
            out.append(("⚠️ %s: RSI and the line are equal, cannot tell BUY from SELL. Send buy %s or sell %s." % (sym, sym, sym), None))
            continue
        r = ctx["rows"][i]
        entry = p["price"] if p.get("price") else r["c"]
        rs = rsi_side(ctx, i)
        tr = {"side": side, "entry": entry, "entry_ts": r["end"], "entry_label": "candle %s–%s close" % (hm(r["t"]), hm(r["end"])) if not p.get("price") else "your price",
              "last_checked": r["t"], "last": r["c"]}
        tr["last_pc"] = trade_pl(tr, r["c"])[1]
        S["trades"][sym] = tr
        S["pending"].pop(sym, None)
        why = "you chose %s" % word(side).lower() if p.get("side") else "RSI line (red) is %s the price line (green)" % ("ABOVE" if rs == 1 else "BELOW")
        text = ("📌 TRACKING · %s · %s · PAPER\n%s\nEntry: %s (%s)\nWhy %s: %s\nExit: when the RSI line (red) crosses %s the price line (green)\n%s" % (
                    word(side), sym, LINE, num(entry), tr["entry_label"], word(side), why, "BELOW" if side == 1 else "ABOVE", hilega_text(ctx, i)))
        path = draw_chart(sym, ctx, "s5_entry.png", "%s %s - entry %s" % (word(side), sym, num(entry)), mark_t=r["t"], trade=tr)
        res = card(text, path)
        if res:
            out.append(res)


def run(token, st, now, full=True):
    S = s5(st)
    out = []
    now_ts = int(now.timestamp())
    if S["pending"]:
        resolve_pending(token, S, now_ts, out)
    for n, sym in enumerate(S["chart_req"][:4]):
        try:
            if n:
                time.sleep(PACE)
            ctx = analyze(FD.history(token, "NSE:%s-EQ" % sym, resolution="15", days=HIST_DAYS), now_ts)
            if not ctx:
                out.append(("%s: too few candles for a chart." % sym, None))
                continue
            path = draw_chart(sym, ctx, "s5_chart.png", "%s - 15m" % sym, trade=S["trades"].get(sym))
            i = len(ctx["rows"]) - 1
            res = card("📊 CHART · %s · 15m\n%s\nClose %s · EMA%d %s\nChange: %s\n%s" % (
                sym, LINE, num(ctx["rows"][i]["c"]), EMA_LEN, num(ctx["ema"][i]), change_text(ctx, i), hilega_text(ctx, i)), path)
            if res:
                out.append(res)
        except Exception as e:
            out.append(("⚠️ Chart for %s failed: %s" % (sym, str(e)[:100]), None))
    S["chart_req"] = []
    minute = now.hour * 60 + now.minute
    if not full or not (now.weekday() < 5 and SESSION_START <= minute <= LAST_ALERT_MIN + 5):
        return out
    syms = sorted(set(FD.short(s) for s in FD.symbols()) | set(S["trades"]))
    if WAIT_FOR_CANDLE and syms:
        t0 = time.time()
        WAIT_FOR_CANDLE(token, syms[0], now)
        now_ts += int(time.time() - t0)                                          # the run may have waited for the candle to close
    errors, stopped = [], None
    shown, extra = [0], []

    def emit(h):
        """Send one alert the moment it is found (chart + caption)."""
        ctx, i, sym = h["ctx"], h["i"], h["sym"]
        r = ctx["rows"][i]
        if h["kind"] == "exit":
            text = exit_text(sym, S["trades"][sym], ctx, i)
            title = "EXIT %s %s" % (sym, word(S["trades"][sym]["side"]))
        else:
            text = alert_text(sym, ctx, i, h["kind"], h["dir"])
            title = text.split("\n")[0]
        if shown[0] < CHARTS_MAX or h["kind"] == "exit":
            path = draw_chart(sym, ctx, "s5_%d.png" % shown[0], title, mark_t=r["t"], trade=S["trades"].get(sym))
            res = card(text, path)
            if res:
                FD.send(res[0])
            shown[0] += 1
        else:
            extra.append(text.split("\n")[0] + " · close %s · %s" % (num(r["c"]), change_text(ctx, i)))

    for n, sym in enumerate(syms):
        if n:
            time.sleep(PACE)
        try:
            raw = FD.history(token, "NSE:%s-EQ" % sym, resolution="15", days=HIST_DAYS)
        except FD.RateLimited as e:
            stopped = "%s (stopped after %d of %d stocks)" % (e, n, len(syms))
            break
        except FD.FyersError as e:
            errors.append("%s: %s" % (sym, str(e)[:60]))
            continue
        try:
            ctx = analyze(raw, now_ts)
            if not ctx:
                errors.append("%s: too few candles" % sym)
                continue
            rows = ctx["rows"]
            for i in range(len(rows) - 1, max(len(rows) - 4, 0), -1):          # the last 3 finished candles
                r = rows[i]
                if now_ts - r["end"] > MAX_AGE_MIN * 60:
                    break
                if mins(r["end"]) > LAST_ALERT_MIN:                              # no alert after 2 p.m.
                    continue
                for kind, d in candle_events(ctx, i):
                    key = "%s|%s|%d|%d" % (kind, sym, r["t"], d)
                    if key in S["seen"]:
                        continue
                    S["seen"].append(key)
                    emit({"sym": sym, "ctx": ctx, "i": i, "kind": kind, "dir": d})
            tr = S["trades"].get(sym)
            if tr:
                for i in range(len(rows)):
                    if rows[i]["t"] <= tr.get("last_checked", 0) or i == 0:
                        continue
                    a, b = rsi_side(ctx, i - 1), rsi_side(ctx, i)
                    if a is not None and b is not None and a != b and b == -tr["side"] and rows[i]["end"] > tr["entry_ts"]:
                        key = "x|%s|%d" % (sym, rows[i]["t"])
                        if key not in S["seen"] and now_ts - rows[i]["end"] <= MAX_AGE_MIN * 60 and mins(rows[i]["end"]) <= LAST_ALERT_MIN:
                            S["seen"].append(key)
                            emit({"sym": sym, "ctx": ctx, "i": i, "kind": "exit", "dir": b})
                tr["last_checked"] = rows[-1]["t"]
                tr["last"] = rows[-1]["c"]
                tr["last_pc"] = trade_pl(tr, rows[-1]["c"])[1]
        except Exception as e:
            errors.append("%s: %s" % (sym, str(e)[:60]))
    del S["seen"][:-600]
    if extra:
        out.append(("➕ MORE ALERTS (%d, no chart)\n%s\n%s\nSend chart <name> for any picture." % (len(extra), LINE, "\n".join(extra)), None))
    if stopped:
        out.append(("⚠️ PROBLEM · system 5\n%s\n%s" % (LINE, stopped), None))
    if errors:
        out.append(("⚠️ %d stock problem(s) · system 5\n%s\n%s" % (len(errors), LINE, "; ".join(errors[:6])), None))
    return out
