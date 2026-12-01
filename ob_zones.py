"""Order blocks, VWAP, volume profile (POC / value area), support and resistance for the stocks bot (System 2).
Everything is worked out from the 15m candles Fyers already gives (open, high, low, close, volume). Message and picture only - it never trades.

Rules (fixed, so you can check them on a chart):
  Bullish order block = the last RED 15m candle before a strong move up: within the next 3 candles one closes above its high
                        AND that move (close minus the block's low) is at least 1.5 x the average candle range of the last 14 candles.
                        The zone is the block candle's low-high. Bearish = the mirror.
  A zone is known only when the breaking candle has closed (no peeking).
  untested  = price has not come back into the zone since it formed.
  tested    = price came back into it but no candle closed through the far side.
  mitigated = a candle closed through the far side (zone is used up).
  VWAP = volume-weighted price of the session (resets every day 9:15). POC = busiest price of the last session,
  value area = the price range holding 70% of the volume. Buy share / delta are ESTIMATES from where each candle closed in its range.
  S1/S2 = nearest swing lows below price, R1/R2 = nearest swing highs above price.
"""
from datetime import datetime

from fyers_daily import IST

SESSION_START, SESSION_END = 9 * 60 + 15, 15 * 60 + 30
K_ATR, LOOK, ATR_N = 1.5, 3, 14
SHOW_BARS = 75


def _mins(t):
    d = datetime.fromtimestamp(t, IST)
    return d.hour * 60 + d.minute


def _day(t):
    return datetime.fromtimestamp(t, IST).strftime("%Y-%m-%d")


def prep(raw, now_ts):
    """Finished 15m candles inside the session: [(t, o, h, l, c, v)], oldest first."""
    seen = {}
    for c in raw:
        seen[int(c[0])] = c
    rows = []
    for t in sorted(seen):
        c = seen[t]
        if t + 900 > now_ts:
            continue
        if not (SESSION_START <= _mins(t) < SESSION_END):
            continue
        rows.append((t, float(c[1]), float(c[2]), float(c[3]), float(c[4]), float(c[5]) if len(c) > 5 and c[5] is not None else 0.0))
    return rows


def find_obs(rows):
    obs = []
    rng = [r[2] - r[3] for r in rows]
    for i in range(ATR_N, len(rows) - 1):
        atr = sum(rng[i - ATR_N:i]) / ATR_N
        if atr <= 0:
            continue
        t, o, h, l, c, v = rows[i]
        for j in range(i + 1, min(i + 1 + LOOK, len(rows))):
            cj = rows[j][4]
            side = 0
            if c < o and cj > h and cj - l >= K_ATR * atr:
                side = 1
            elif c > o and cj < l and h - cj >= K_ATR * atr:
                side = -1
            if side:
                obs.append({"side": side, "lo": l, "hi": h, "t": t, "i": i, "j": j, "known": rows[j][0] + 900,
                            "status": "untested", "dead": None})
                break
    for z in obs:
        for m in range(z["j"] + 1, len(rows)):
            _, o, h, l, c, v = rows[m]
            if (z["side"] == 1 and c < z["lo"]) or (z["side"] == -1 and c > z["hi"]):
                z["status"], z["dead"] = "mitigated", rows[m][0]
                break
            if l <= z["hi"] and h >= z["lo"]:
                z["status"] = "tested"
    return obs


def vwap_series(rows):
    """VWAP of each candle, reset every day. Falls back to the typical price if a day has no volume."""
    out, cum_pv, cum_v, day = [], 0.0, 0.0, None
    for (t, o, h, l, c, v) in rows:
        d = _day(t)
        if d != day:
            day, cum_pv, cum_v = d, 0.0, 0.0
        tp = (h + l + c) / 3.0
        cum_pv += tp * v
        cum_v += v
        out.append(cum_pv / cum_v if cum_v > 0 else tp)
    return out


def profile(rows, bins=40):
    """POC and 70% value area of the given candles (volume spread evenly over each candle's low-high)."""
    if not rows:
        return None
    lo, hi = min(r[3] for r in rows), max(r[2] for r in rows)
    if hi <= lo:
        return None
    step = (hi - lo) / bins
    vol = [0.0] * bins
    for (t, o, h, l, c, v) in rows:
        a = max(0, min(bins - 1, int((l - lo) / step)))
        b = max(0, min(bins - 1, int((h - lo) / step)))
        share = v / (b - a + 1)
        for k in range(a, b + 1):
            vol[k] += share
    total = sum(vol)
    if total <= 0:
        return None
    p = max(range(bins), key=lambda k: vol[k])
    a = b = p
    got = vol[p]
    while got < 0.7 * total and (a > 0 or b < bins - 1):
        up = vol[b + 1] if b < bins - 1 else -1
        dn = vol[a - 1] if a > 0 else -1
        if up >= dn:
            b += 1
            got += vol[b]
        else:
            a -= 1
            got += vol[a]
    return {"poc": lo + (p + 0.5) * step, "va_lo": lo + a * step, "va_hi": lo + (b + 1) * step}


def swings(rows, n=3):
    lows, highs = [], []
    for i in range(n, len(rows) - n):
        w = rows[i - n:i + n + 1]
        if rows[i][3] == min(x[3] for x in w):
            lows.append(rows[i][3])
        if rows[i][2] == max(x[2] for x in w):
            highs.append(rows[i][2])
    return lows, highs


def _levels(vals, price, below, count=2, gap=0.0015):
    pick = sorted([v for v in vals if (v < price if below else v > price)], key=lambda v: abs(v - price))
    out = []
    for v in pick:
        if all(abs(v - u) / price > gap for u in out):
            out.append(v)
        if len(out) == count:
            break
    return out


def analyze(raw, now_ts):
    """Everything for one stock, or None when there are too few candles."""
    rows = prep(raw, now_ts)
    if len(rows) < ATR_N + 6:
        return None
    last_day = _day(rows[-1][0])
    sess = [r for r in rows if _day(r[0]) == last_day]
    price = rows[-1][4]
    vw = vwap_series(rows)
    buy = sum(r[5] * ((r[4] - r[3]) / (r[2] - r[3]) if r[2] > r[3] else 0.5) for r in sess)
    tot = sum(r[5] for r in sess)
    delta = sum(r[5] * (2 * ((r[4] - r[3]) / (r[2] - r[3]) if r[2] > r[3] else 0.5) - 1) * (r[2] + r[3] + r[4]) / 3 for r in sess)
    lows, highs = swings(rows[-150:])
    return {"rows": rows, "price": price, "day": last_day, "obs": find_obs(rows), "vwap": vw, "vwap_now": vw[-1],
            "prof": profile(sess), "S": _levels(lows, price, True), "R": _levels(highs, price, False),
            "buy_share": (buy / tot * 100.0) if tot > 0 else None, "delta_cr": delta / 1e7}


def _zt(z):
    return "%s OB %.2f-%.2f (%s)" % ("bullish" if z["side"] == 1 else "bearish", z["lo"], z["hi"], z["status"])


def context_line(ctx, direction):
    """One line for a signal: is the entry at a zone that supports it, and what blocks it."""
    if not ctx:
        return ""
    px = ctx["price"]
    act = [z for z in ctx["obs"] if z["status"] != "mitigated"]
    mine = [z for z in act if z["side"] == direction and z["lo"] * 0.998 <= px <= z["hi"] * 1.002]
    parts = []
    if mine:
        parts.append("AT " + _zt(mine[-1]))
    else:
        below = [z for z in act if z["side"] == direction and ((z["hi"] < px) if direction == 1 else (z["lo"] > px))]
        below.sort(key=lambda z: abs((z["lo"] + z["hi"]) / 2 - px))
        if below and abs((below[0]["lo"] + below[0]["hi"]) / 2 - px) / px <= 0.015:
            z = below[0]
            parts.append("%s %.1f%% %s" % (_zt(z), abs((z["lo"] + z["hi"]) / 2 - px) / px * 100, "below" if direction == 1 else "above"))
    block = [z for z in act if z["side"] == -direction and ((z["lo"] > px) if direction == 1 else (z["hi"] < px))]
    block.sort(key=lambda z: abs((z["lo"] + z["hi"]) / 2 - px))
    if block and abs((block[0]["lo"] + block[0]["hi"]) / 2 - px) / px <= 0.015:
        z = block[0]
        parts.append("%s %.1f%% %s" % (_zt(z), abs((z["lo"] + z["hi"]) / 2 - px) / px * 100, "above" if direction == 1 else "below"))
    return "OB: " + (" | ".join(parts) if parts else "no active order block close by")


def summary_text(sym, ctx):
    """For the 'chart NAME' command and the picture caption."""
    px = ctx["price"]
    act = sorted([z for z in ctx["obs"] if z["status"] != "mitigated"], key=lambda z: abs((z["lo"] + z["hi"]) / 2 - px))[:4]
    lines = ["%s  last %.2f  (%s)" % (sym, px, ctx["day"]), "VWAP %.2f (%+.2f%%)" % (ctx["vwap_now"], (px - ctx["vwap_now"]) / ctx["vwap_now"] * 100)]
    if ctx["prof"]:
        lines.append("POC %.2f | value area %.2f-%.2f" % (ctx["prof"]["poc"], ctx["prof"]["va_lo"], ctx["prof"]["va_hi"]))
    if ctx["buy_share"] is not None:
        lines.append("Buy share about %.0f%% | volume delta about %+.1f cr (estimate)" % (ctx["buy_share"], ctx["delta_cr"]))
    if ctx["S"]:
        lines.append("Support: " + "  ".join("S%d %.2f" % (k + 1, v) for k, v in enumerate(ctx["S"])))
    if ctx["R"]:
        lines.append("Resistance: " + "  ".join("R%d %.2f" % (k + 1, v) for k, v in enumerate(ctx["R"])))
    lines.append("Active order blocks near price: " + ("; ".join(_zt(z) for z in act) if act else "none"))
    return "\n".join(lines)


def draw_chart(sym, ctx, path, title, ema_at=None, mark_t=None, title_color="#333333"):
    """Candles + VWAP + order block boxes + S/R + POC picture. Returns the path, or None if matplotlib is missing."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception:
        return None
    rows = ctx["rows"][-SHOW_BARS:]
    off = len(ctx["rows"]) - len(rows)
    n = len(rows)
    lo_v, hi_v = min(r[3] for r in rows), max(r[2] for r in rows)
    pad = (hi_v - lo_v) * 0.06
    y0, y1 = lo_v - pad, hi_v + pad
    fig, ax = plt.subplots(figsize=(7.4, 4.8), dpi=110)
    if ctx["prof"]:
        ax.axhspan(ctx["prof"]["va_lo"], ctx["prof"]["va_hi"], color="#4575b4", alpha=0.07, lw=0)
    px = ctx["price"]
    zones = [z for z in ctx["obs"] if z["hi"] >= y0 and z["lo"] <= y1 and (z["status"] != "mitigated" or z["dead"] and z["dead"] >= rows[0][0])]
    zones.sort(key=lambda z: abs((z["lo"] + z["hi"]) / 2 - px))
    zones = [z for z in zones if z["status"] != "mitigated"][:5] + [z for z in zones if z["status"] == "mitigated"][:2]
    for z in zones:
        gone = z["status"] == "mitigated"
        x_from = max(z["j"] - off, 0)
        x_to = (next((k for k, r in enumerate(rows) if r[0] == z["dead"]), n - 1)) if gone else n + 2
        col = "#1a9850" if z["side"] == 1 else "#d73027"
        ax.add_patch(plt.Rectangle((x_from - 0.5, z["lo"]), x_to - x_from + 0.5, z["hi"] - z["lo"], facecolor=col, alpha=0.10 if gone else 0.22,
                                   edgecolor=col, ls="--", lw=0.9))
        ax.text(max(x_from, 0) + 0.3, z["hi"], "%s OB %.2f-%.2f%s" % ("Bullish" if z["side"] == 1 else "Bearish", z["lo"], z["hi"],
                " mitigated" if gone else (" tested" if z["status"] == "tested" else " untested")),
                fontsize=6.3, color=col, va="bottom", bbox=dict(boxstyle="round,pad=0.2", fc="white", ec=col, lw=0.6, alpha=0.9))
    for i, (t, o, h, l, c, v) in enumerate(rows):
        col = "#1a9850" if c >= o else "#d73027"
        ax.plot([i, i], [l, h], color=col, lw=0.8)
        ax.add_patch(plt.Rectangle((i - 0.3, min(o, c)), 0.6, max(abs(c - o), 1e-9), color=col))
    vw = ctx["vwap"][off:]
    seg_start = 0
    for i in range(1, n + 1):
        if i == n or _day(rows[i][0]) != _day(rows[seg_start][0]):
            ax.plot(range(seg_start, i), vw[seg_start:i], color="#3b3b98", lw=1.5, label="VWAP" if seg_start == 0 else None)
            seg_start = i
    if ema_at:
        ev = [(k, ema_at(r[0])) for k, r in enumerate(rows)]
        ev = [(k, v) for k, v in ev if v is not None]
        if ev:
            ax.step([k for k, _ in ev], [v for _, v in ev], where="post", color="#2166ac", lw=1.2, ls=":", label="EMA 5 (30m)")
    if ctx["prof"] and y0 <= ctx["prof"]["poc"] <= y1:
        ax.axhline(ctx["prof"]["poc"], color="#0868ac", lw=0.9, ls="--")
        ax.text(n + 2.4, ctx["prof"]["poc"], "POC %.2f" % ctx["prof"]["poc"], fontsize=6.5, color="#0868ac", va="center", ha="right")
    for k, v in enumerate(ctx["S"]):
        if y0 <= v <= y1:
            ax.axhline(v, color="#1a9850", lw=0.7, ls=":")
            ax.text(-0.8, v, "S%d %.2f" % (k + 1, v), fontsize=6.5, color="#1a9850", va="bottom")
    for k, v in enumerate(ctx["R"]):
        if y0 <= v <= y1:
            ax.axhline(v, color="#d73027", lw=0.7, ls=":")
            ax.text(-0.8, v, "R%d %.2f" % (k + 1, v), fontsize=6.5, color="#d73027", va="bottom")
    ax.axhline(px, color="#222", lw=0.7, ls="-")
    ax.text(n + 2.4, px, " %.2f" % px, fontsize=7, color="white", va="center", ha="right", bbox=dict(fc="#222", ec="none", pad=1.5))
    if mark_t is not None:
        for i, r in enumerate(rows):
            if r[0] == mark_t:
                ax.axvline(i, color="#888", lw=0.8, ls="--")
    ticks = [i for i, r in enumerate(rows) if _mins(r[0]) == SESSION_START or i == n - 1]
    ax.set_xticks(ticks)
    ax.set_xticklabels([datetime.fromtimestamp(rows[i][0], IST).strftime("%d %b %H:%M") for i in ticks], fontsize=7)
    ax.set_xlim(-1, n + 3)
    ax.set_ylim(y0, y1)
    ax.set_title(title, fontsize=10, color=title_color)
    ax.legend(loc="lower left", fontsize=6.5)
    ax.grid(alpha=0.15)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)
    return path


# ----------------------------------- shared helpers for System 3 and System 4 -----------------------------------
import re
import time

import requests

import fyers_daily as FD


def fmt_time(ts):
    return datetime.fromtimestamp(ts, IST).strftime("%H:%M")


def touches(ctx, now_ts, max_age_min=20):
    """Recent finished 15m candles that touched an active order block and HELD it.
    BUY  = touched a bullish block, closed green and not below the block.   SELL = touched a bearish block, closed red and not above it."""
    rows = ctx["rows"]
    hits = []
    for idx in range(len(rows) - 1, -1, -1):
        t, o, h, l, c, v = rows[idx]
        if now_ts - (t + 900) > max_age_min * 60:
            break
        for z in ctx["obs"]:
            if z["known"] > t or (z["dead"] is not None and z["dead"] <= t):
                continue
            if not (l <= z["hi"] and h >= z["lo"]):
                continue
            if z["side"] == 1 and c > o and c >= z["lo"]:
                d = 1
            elif z["side"] == -1 and c < o and c <= z["hi"]:
                d = -1
            else:
                continue
            first = not any(rows[m][3] <= z["hi"] and rows[m][2] >= z["lo"] for m in range(z["j"] + 1, idx))
            hits.append({"dir": d, "t": t, "close_ts": t + 900, "o": o, "h": h, "l": l, "c": c, "zone": z, "first": first})
    best = {}
    for hh in hits:                                              # one per direction and candle: the most recently formed block
        k = (hh["dir"], hh["t"])
        if k not in best or hh["zone"]["t"] > best[k]["zone"]["t"]:
            best[k] = hh
    return sorted(best.values(), key=lambda x: x["t"])


def zone_text(z, first=None):
    return "%s OB %.2f-%.2f%s" % ("bullish" if z["side"] == 1 else "bearish", z["lo"], z["hi"],
                                  "" if first is None else (" - first touch" if first else " - retest"))


def send_photo(path, caption):
    try:
        with open(path, "rb") as f:
            requests.post("https://api.telegram.org/bot%s/sendPhoto" % FD.TG_TOKEN, data={"chat_id": FD.TG_CHAT_ID, "caption": caption[:900]},
                          files={"photo": f}, timeout=40)
    except Exception as e:
        print("photo not sent:", e, flush=True)


def chart_cmd(bucket, text):
    """'chart NAME' (also zones NAME / ob NAME). Returns a reply [(text, None)] or None when the text is not this command."""
    m = re.match(r"^/?(?:chart|zones?|ob)\s+([A-Za-z0-9&\-\.]+)\s*$", text.strip(), re.I)
    if not m:
        return None
    sym = m.group(1).upper()
    if sym not in set(FD.short(x) for x in FD.symbols()):
        return [("I do not have %s in my stock list. Send for example: chart RELIANCE" % sym, None)]
    reqs = bucket.setdefault("chart_req", [])
    if sym not in reqs:
        reqs.append(sym)
    return [("📊 Chart for %s noted. The picture comes at my next check (a few minutes)." % sym, None)]


def do_chart_requests(token, bucket, now_ts, pace=0.7, ema_factory=None, days=8):
    """Send the pictures asked for with 'chart NAME'. Works any time of day (after hours it shows the last session)."""
    reqs = bucket.get("chart_req") or []
    bucket["chart_req"] = []
    out = []
    for n, sym in enumerate(reqs[:4]):
        try:
            if n:
                time.sleep(pace)
            raw = FD.history(token, "NSE:%s-EQ" % sym, resolution="15", days=days)
            ctx = analyze(raw, now_ts)
            if not ctx:
                out.append(("%s: too few candles for a chart." % sym, None))
                continue
            path = draw_chart(sym, ctx, "req_chart_%d.png" % n, "%s  15m  zones, VWAP, S/R" % sym, ema_at=ema_factory(raw, now_ts) if ema_factory else None)
            if path:
                send_photo(path, summary_text(sym, ctx))
            else:
                out.append((summary_text(sym, ctx), None))
        except Exception as e:
            out.append(("Chart for %s failed: %s" % (sym, str(e)[:150]), None))
    return out
