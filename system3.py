"""System 3 - ORDER BLOCK alerts (stocks, 15m chart). A separate file: delete system3.py and the bot simply stops offering System 3.
Needs ob_zones.py. Signals only - it never places orders.

When a finished 15m candle touches an active order block and holds it, you get an alert:
  🟢 BULLISH = the candle touched a bullish block (a support zone) and closed green, not below the block
  🔴 BEARISH = the candle touched a bearish block (a resistance zone) and closed red, not above the block
Each line says 'first touch' (the zone had not been visited since it formed) or 'retest'. A chart picture is sent per stock.
Messages you can send: chart <name> | list | help | system 1/2/3/4
"""
import time
from datetime import datetime

import fyers_daily as FD
import ob_zones as OB
from fyers_daily import IST, env

LABEL = "System 3 - order blocks"
DESC = "order block alerts on the 15m chart: a candle touches a bullish (green) or bearish (red) block and holds it. Alerts come as one green list and one red list, with chart pictures"
SESSION_START, SESSION_END = 9 * 60 + 15, 15 * 60 + 30
MAX_AGE_MIN = int(env("S3_MAX_AGE_MIN", "20"))
CHARTS_MAX = int(env("S3_CHARTS_MAX", "6"))
FIRST_ONLY = env("S3_FIRST_TOUCH_ONLY", "0") == "1"      # 1 = only the first visit to a block, no retests
PACE = float(env("S2_PACE_SECONDS", "0.7"))
HIST_DAYS = int(env("S2_HIST_DAYS", "8"))
LAST_ENTRY_MIN = 14 * 60 + 45
WAIT_FOR_CANDLE = None                                   # set by tsi_stocks.py


def s3(st):
    return st.setdefault("s3", {"seen": [], "chart_req": []})


def handle_text(st, text, when):
    r = OB.chart_cmd(s3(st), text)
    if r is not None:
        return r
    if text.strip().lower() in ("help", "/help", "list", "/list", "status", "/status", "start", "/start"):
        return [("System 3 (order blocks, 15m). Alerts: a candle touches a bullish/bearish order block and holds it. Messages: chart <name> | system 1 | system 2 | system 4", None)]
    return None


def message(hits, now):
    green = [h for h in hits if h["dir"] == 1]
    red = [h for h in hits if h["dir"] == -1]

    def line(h):
        late = "   ⏰ after 14:45" if (datetime.fromtimestamp(h["close_ts"], IST).hour * 60 + datetime.fromtimestamp(h["close_ts"], IST).minute) > LAST_ENTRY_MIN else ""
        return "%s  close %.2f | %s | candle %s-%s%s%s" % (h["sym"], h["c"], OB.zone_text(h["zone"], h["first"]), OB.fmt_time(h["t"]), OB.fmt_time(h["close_ts"]), late,
                                                          ("\n    " + h["note"]) if h.get("note") else "")
    parts = []
    if green:
        parts.append("🟢 BULLISH - touched a bullish order block and held (%d):\n%s" % (len(green), "\n".join(line(h) for h in sorted(green, key=lambda x: x["sym"]))))
    if red:
        parts.append("🔴 BEARISH - touched a bearish order block and held (%d):\n%s" % (len(red), "\n".join(line(h) for h in sorted(red, key=lambda x: x["sym"]))))
    text = "🧱 System 3 - 15m candle closed %s\n\n%s\n\nTap Chart to get the picture with zones, VWAP and support/resistance." % (
        OB.fmt_time(max(h["close_ts"] for h in hits)), "\n\n".join(parts))
    syms = sorted(set(h["sym"] for h in hits))
    keys = [("📊 Chart %s" % s, "chart:%s" % s) for s in syms]
    return text, [keys[i:i + 2] for i in range(0, len(keys), 2)]


def run(token, st, now, full=True):
    S = s3(st)
    now_ts = int(now.timestamp())
    out = OB.do_chart_requests(token, S, now_ts, PACE)
    minute = now.hour * 60 + now.minute
    if not (now.weekday() < 5 and SESSION_START <= minute <= SESSION_END + 5) or not full:
        return out
    syms = sorted(set(FD.short(s) for s in FD.symbols()))
    if WAIT_FOR_CANDLE and syms:
        WAIT_FOR_CANDLE(token, syms[0], now)
    hits, errors, stopped = [], [], None
    for n, sym in enumerate(syms):
        if n:
            time.sleep(PACE)
        try:
            raw = FD.history(token, "NSE:%s-EQ" % sym, resolution="15", days=HIST_DAYS)
        except FD.RateLimited as e:
            stopped = "%s (stopped after %d of %d stocks)" % (e, n, len(syms))
            break
        except FD.FyersError as e:
            errors.append("%s: %s" % (sym, e))
            continue
        try:
            ctx = OB.analyze(raw, now_ts)
            if not ctx:
                errors.append("%s: too few candles" % sym)
                continue
            for h in OB.touches(ctx, now_ts, MAX_AGE_MIN):
                key = "%s|%d|%d" % (sym, h["t"], h["dir"])
                if key in S["seen"] or (FIRST_ONLY and not h["first"]):
                    continue
                S["seen"].append(key)
                h["sym"], h["ctx"] = sym, ctx
                h["note"] = OB.context_line(ctx, h["dir"]).replace("OB: ", "Around: ", 1)
                hits.append(h)
        except Exception as e:
            errors.append("%s: %s" % (sym, str(e)[:80]))
    del S["seen"][:-400]
    if hits:
        shown = 0
        for h in sorted(hits, key=lambda x: (-x["dir"], x["sym"])):
            if shown >= CHARTS_MAX:
                break
            path = OB.draw_chart(h["sym"], h["ctx"], "s3_chart_%d.png" % shown, "%s %s  %s" % ("BULLISH" if h["dir"] == 1 else "BEARISH", h["sym"], OB.zone_text(h["zone"], h["first"])),
                                 mark_t=h["t"], title_color="#1a9850" if h["dir"] == 1 else "#d73027")
            if path:
                OB.send_photo(path, "%s %s - candle %s-%s closed %.2f at a %s" % ("🟢" if h["dir"] == 1 else "🔴", h["sym"], OB.fmt_time(h["t"]), OB.fmt_time(h["close_ts"]), h["c"], OB.zone_text(h["zone"], h["first"])))
                shown += 1
        out.append(message(hits, now))
    if stopped:
        out.append(("⚠️ " + stopped, None))
    if errors:
        out.append(("⚠️ %d stock problem(s): %s" % (len(errors), "; ".join(errors[:6])), None))
    return out
