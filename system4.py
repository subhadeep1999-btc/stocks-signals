"""System 4 - 5 EMA signal AT an ORDER BLOCK (stocks, 15m chart). A separate file: delete system4.py and the bot simply stops offering System 4.
Needs ob_zones.py and ema_system.py (System 2). Signals only - trading stays manual.

It is System 2 with a filter: the 5 EMA (30m) signal candle must also touch an active order block that supports it
  (BUY: a bullish block, SELL: a bearish block). Signals that happen away from a block are NOT sent.
Trades work exactly like System 2: tap BUY / SELL, choose the stop loss, get 1:1, 1:2 ... alerts and the exit (System 2 follows them).
Messages you can send: chart <name> | list | OUT <name> | <name> <price> | system 1/2/3/4
"""
import time
from datetime import datetime

import ema_system as S2
import fyers_daily as FD
import ob_zones as OB

LABEL = "System 4 - EMA + order block"
DESC = "System 2's 5 EMA signal, but only when the signal candle is AT an order block that supports it. Same BUY / SELL buttons, stop loss and 1:N alerts as System 2"
WAIT_FOR_CANDLE = None                                   # set by tsi_stocks.py


def s4(st):
    return st.setdefault("s4", {"seen": [], "chart_req": []})


def handle_text(st, text, when):
    r = OB.chart_cmd(s4(st), text)
    if r is not None:
        return r
    return S2.handle_text(st, text, when)


def at_block(ctx, sg):
    """The active order block this signal candle touched and that supports the direction, or None."""
    rows = {r[0]: r for r in ctx["rows"]}
    cand = rows.get(sg["t"])
    if not cand:
        return None
    t, o, h, l, c, v = cand
    best = None
    for z in ctx["obs"]:
        if z["side"] != sg["dir"] or z["known"] > t or (z["dead"] is not None and z["dead"] <= t):
            continue
        if l <= z["hi"] and h >= z["lo"] and (best is None or z["t"] > best["t"]):
            best = z
    return best


def run(token, st, now, full=True):
    S4 = s4(st)
    S = S2.s2(st)
    now_ts = int(now.timestamp())
    out = OB.do_chart_requests(token, S4, now_ts, S2.PACE, ema_factory=lambda raw, n: S2.ema_lookup(S2.to_candles(raw, n)))
    out += S2.run(token, st, now, full=False)            # watch the trades you took (stop, 1:N, exit) - same as System 2
    minute = now.hour * 60 + now.minute
    if not full or not (now.weekday() < 5 and S2.SESSION_START <= minute <= S2.SESSION_END + 5):
        return out
    S["pending"] = {k: v for k, v in S["pending"].items() if datetime.fromtimestamp(v["close_ts"], FD.IST).strftime("%Y-%m-%d") == now.strftime("%Y-%m-%d")}
    syms = sorted(set(FD.short(s) for s in FD.symbols()))
    if WAIT_FOR_CANDLE and syms:
        WAIT_FOR_CANDLE(token, syms[0], now)
    sigs, charts, errors, stopped = [], {}, [], None
    for n, sym in enumerate(syms):
        if n:
            time.sleep(S2.PACE)
        if sym in S["trades"]:
            continue
        try:
            raw = FD.history(token, S2.fyers_symbol(sym), resolution="15", days=S2.HIST_DAYS)
        except FD.RateLimited as e:
            stopped = "%s (stopped after %d of %d stocks)" % (e, n, len(syms))
            break
        except FD.FyersError as e:
            errors.append("%s: %s" % (sym, e))
            continue
        try:
            c15 = S2.to_candles(raw, now_ts)
            if not c15:
                errors.append("%s: no candles" % sym)
                continue
            at = S2.ema_lookup(c15)
            found = S2.find_signals(sym, c15, now_ts, at)
            if not found:
                continue
            ctx = OB.analyze(raw, now_ts)
            if not ctx:
                continue
            for sg in found:
                key = "%s|%d" % (sym, sg["t"])
                if key in S4["seen"]:
                    continue
                z = at_block(ctx, sg)
                S4["seen"].append(key)                       # looked at once; a signal away from a block is dropped for good
                if z is None:
                    continue
                sg["zone"] = z
                sg["ob"] = OB.context_line(ctx, sg["dir"])
                sigs.append(sg)
                charts[key] = (ctx, at)
                S["pending"][sym] = {"dir": sg["dir"], "c": sg["c"], "t": sg["t"], "close_ts": sg["close_ts"], "ema": sg["ema"]}
        except Exception as e:
            errors.append("%s: %s" % (sym, str(e)[:80]))
    del S4["seen"][:-400]
    if sigs:
        free = S2.MAX_OPEN - len(S["trades"])
        shown = 0
        for sg in sorted(sigs, key=lambda s: (-s["dir"], s["sym"])):
            if shown >= S2.CHARTS_MAX:
                break
            ctx, at = charts["%s|%d" % (sg["sym"], sg["t"])]
            path = OB.draw_chart(sg["sym"], ctx, "s4_chart_%d.png" % shown, "%s %s  EMA signal at %s" % ("BULLISH" if sg["dir"] == 1 else "BEARISH", sg["sym"], OB.zone_text(sg["zone"])),
                                 ema_at=at, mark_t=sg["t"], title_color="#1a9850" if sg["dir"] == 1 else "#d73027")
            if path:
                OB.send_photo(path, "%s %s - 15m candle %s-%s closed %.2f, EMA %.2f, at a %s" % (S2.mark(sg["dir"]), sg["sym"], S2.fmt_time(sg["t"]), S2.fmt_time(sg["close_ts"]),
                                                                                              sg["c"], sg["ema"], OB.zone_text(sg["zone"])))
                shown += 1
        text, rows = S2.signal_message(sigs, now, free)
        text = text.replace("📈 System 2", "🧱 System 4 (EMA signal at an order block)", 1)
        notes = {sg["sym"]: sg["ob"] for sg in sigs}
        lines = []
        for ln in text.split("\n"):
            lines.append(ln)
            head = ln.split("  close ")[0]
            if "  close " in ln and head in notes:
                lines.append("    " + notes[head])
        text = "\n".join(lines)
        out.append((text, rows))
    if stopped:
        out.append(("⚠️ " + stopped, None))
    if errors:
        out.append(("⚠️ %d stock problem(s): %s" % (len(errors), "; ".join(errors[:6])), None))
    return out
