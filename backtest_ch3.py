#!/usr/bin/env python3
"""
backtest_ch3.py - the BTC "3 EMA channel" idea on your 25 stocks (15m candles) + a 75 EMA "flat" filter. Test only, no orders.
Uses the same login / data / cost code as backtest_s2.py (it must be in the same folder). Run in GitHub: workflow "backtest-ch3".

SIGNALS (on a finished 15m candle; H / L = daily 3 EMA of the HIGHS / LOWS of the last CLOSED day)
  H-Buy : close crosses above H (previous close at/below H)   channel exit: a candle closes back below H
  H-Sell: close crosses below H (previous close at/above H)   channel exit: a candle opens below L and closes above L
  L-Sell: close crosses below L                               channel exit: a candle closes back above L
  L-Buy : close crosses above L                               channel exit: a candle opens above H and closes below H
  One trade per stock at a time. Two signals on one candle: L-Buy, H-Buy, H-Sell, L-Sell.
75 EMA FILTER: the 75 EMA (of closes, 15m) never gives a signal. If its highest and lowest value over the last 10 candles differ by
  12 points or less, the signal is skipped. The test is run WITH and WITHOUT this filter so you can see if it helps.
ENTRY  : open of the candle after the signal candle (not after 14:45).
EXIT   : stop 10 points from entry | +10 points -> sell half | rest: stop moves to the low (buy) / high (sell) of each finished candle,
         starting when the candle that FOLLOWS the target candle has closed, and only in your favour | channel exit at the candle close | 15:15 square-off.
MONEY  : Rs 9,000 = 2 parts of Rs 4,500, max 2 trades together, 10 shares (fewer if leverage is too low; leverage 0 = "as much as needed").
         Signals are looked at on every finished 15m candle; a free slot takes the best new signals of that moment (bigger candle body % first).
         A signal that comes while both slots are busy is lost (not saved for later).
"""
import sys
import time
from bisect import bisect_left
from collections import defaultdict
from datetime import datetime, date, timedelta

import requests

import backtest_s2 as B
import fyers_daily as FD
from fyers_daily import IST, env

FLAT_PTS = float(env("CH_FLAT_PTS", "12"))
FLAT_N = int(env("CH_FLAT_N", "10"))
SLOW = 75
STOP = float(env("BT_STOP", "10"))
TARGET = float(env("BT_TARGET", "10"))
LEVS = [float(x) for x in env("BT_LEVERAGES", "3,5,10,0").split(",")]
MAIN_LEV = float(env("BT_MAIN_LEV", "5"))
SESS_START, LAST_ENTRY_OPEN, SQUARE_OPEN = 9 * 60 + 15, 14 * 60 + 45, 15 * 60
PRIO = ("LB", "HB", "HS", "LS")
NAMES = {"HB": "H-Buy", "HS": "H-Sell", "LS": "L-Sell", "LB": "L-Buy"}


def fetch_res(token, symbol, res, d0, d1, chunk):
    rows, s = {}, d0
    headers = {"Authorization": "%s:%s" % (FD.APP_ID, token)}
    while s <= d1:
        e = min(s + timedelta(days=chunk - 1), d1)
        params = {"symbol": symbol, "resolution": res, "date_format": "1", "range_from": s.isoformat(), "range_to": e.isoformat(), "cont_flag": "1"}
        for k in range(4):
            try:
                r = requests.get(FD.DATA_BASE + "/history", params=params, headers=headers, timeout=40)
                j = r.json()
                if r.status_code == 429 or j.get("code") == -429:
                    time.sleep(8); continue
                if j.get("s") == "ok":
                    for c in j.get("candles") or []:
                        rows[int(c[0])] = c
                    break
                if "no data" in str(j.get("message", "")).lower():
                    break
                time.sleep(3)
            except Exception as ex:
                print("  %s network problem: %s" % (symbol, ex)); time.sleep(3)
        time.sleep(getattr(FD, "PACE_SECONDS", 1.0))
        s = e + timedelta(days=1)
    return [rows[k] for k in sorted(rows)]


def demo_rows(seed, d0, d1, res):
    import random
    rnd = random.Random(seed); rows, px, d = [], 500 + seed * 37, d0
    while d <= d1:
        if d.weekday() < 5:
            base = datetime(d.year, d.month, d.day, 9, 15, tzinfo=IST); day = []
            for i in range(25):
                o = px; c = o + rnd.gauss(0, 2.2); h = max(o, c) + abs(rnd.gauss(0, 1.2)); l = min(o, c) - abs(rnd.gauss(0, 1.2))
                day.append([int((base + timedelta(minutes=15 * i)).timestamp()), o, h, l, c, 1000]); px = c
            if res == "15":
                rows += day
            else:
                rows.append([int(datetime(d.year, d.month, d.day, tzinfo=IST).timestamp()), day[0][1], max(x[2] for x in day), min(x[3] for x in day), day[-1][4], 1])
        d += timedelta(days=1)
    return rows


def prep(raw15, rawD):
    """List of candles with the daily lines, the 75 EMA flat flag and the 4 signal flags."""
    ddates, dh, dl = [], [], []
    for c in rawD:
        ddates.append(datetime.fromtimestamp(int(c[0]), IST).date())
    eh = FD.ema([float(c[2]) for c in rawD], 3) if rawD else []
    el = FD.ema([float(c[3]) for c in rawD], 3) if rawD else []
    seen = {}
    for c in raw15:
        seen[int(c[0])] = c
    cs = []
    for t in sorted(seen):
        x = seen[t]; dt = datetime.fromtimestamp(t, IST); m = dt.hour * 60 + dt.minute
        if SESS_START <= m <= 15 * 60 + 15:
            cs.append({"t": t, "d": dt.date(), "m": m, "o": float(x[1]), "h": float(x[2]), "l": float(x[3]), "c": float(x[4])})
    e75 = FD.ema([x["c"] for x in cs], SLOW) if cs else []
    prev = None
    for i, x in enumerate(cs):
        k = bisect_left(ddates, x["d"]) - 1                  # last day that finished BEFORE this candle's day
        x["H"], x["L"] = (eh[k], el[k]) if k >= 4 else (None, None)
        w = e75[max(0, i - FLAT_N + 1):i + 1]
        x["flat"] = i >= SLOW and len(w) == FLAT_N and (max(w) - min(w)) <= FLAT_PTS
        x["sig"] = None
        if prev is not None and x["H"] is not None and prev["H"] is not None:
            pc, pH, pL, cl, H, L = prev["c"], prev["H"], prev["L"], x["c"], x["H"], x["L"]
            x["sig"] = {"LB": pc <= pL and cl > L, "HB": pc <= pH and cl > H, "HS": pc >= pH and cl < H, "LS": pc >= pL and cl < L}
        prev = x
    return cs


def channel_exit(r, x):
    H, L = x["H"], x["L"]
    if H is None:
        return False
    if r == "HB": return x["c"] < H
    if r == "HS": return x["o"] < L and x["c"] > L
    if r == "LS": return x["c"] > L
    return x["o"] > H and x["c"] < H


def leg(tr, q, p, why):
    if q > 0:
        tr["legs"].append((q, p, why))
    tr["rem"] -= q
    tr["why"] = why


def manage(tr, x, idx):
    """One finished candle for an open trade. True = trade finished."""
    d, E = tr["dir"], tr["entry"]
    stop = tr["stop"]
    nm = "trail" if tr["half"] and stop != E - d * STOP else "stop"
    if d * (x["o"] - stop) <= 0:
        leg(tr, tr["rem"], x["o"], nm); return True
    adv, fav = (x["l"], x["h"]) if d == 1 else (x["h"], x["l"])
    if d * (adv - stop) <= 0:
        leg(tr, tr["rem"], stop, nm); return True
    if not tr["half"] and d * (fav - (E + d * TARGET)) >= 0:
        leg(tr, tr["qty"] // 2, E + d * TARGET, "target")
        tr["half"], tr["half_idx"] = True, idx
    if channel_exit(tr["rule"], x):
        leg(tr, tr["rem"], x["c"], "channel"); return True
    if x["m"] >= SQUARE_OPEN:
        leg(tr, tr["rem"], x["c"], "eod"); return True
    if tr["half"] and idx > tr["half_idx"]:                  # trailing: the stop stays until the candle AFTER the target candle has closed, then moves to that candle's low/high, then every candle
        nstop = x["l"] if d == 1 else x["h"]
        if d * (nstop - stop) > 0:
            tr["stop"] = nstop
    return False


def simulate(data, lev, use_flat):
    per_part = B.CAPITAL / B.SLOTS
    idx_by = {s: {x["t"]: (i, x) for i, x in enumerate(cs)} for s, cs in data.items()}
    times = sorted({t for d in idx_by.values() for t in d})
    open_t, done, pend, blocked, missed = [], [], [], 0, 0
    for t in times:
        # 1) entries at the OPEN of this candle, for signals found on the previous candle
        free = B.SLOTS - len(open_t)
        busy = {tr["sym"] for tr in open_t}
        keep = []
        for p in sorted(pend, key=lambda z: -z["body"]):
            if p["t"] + 900 != t or t not in idx_by[p["sym"]]:
                continue
            x = idx_by[p["sym"]][t][1]
            if x["m"] > LAST_ENTRY_OPEN:
                continue
            if free <= 0 or p["sym"] in busy:
                missed += 1; continue
            px = x["o"]
            qty = B.SHARES if lev <= 0 else min(B.SHARES, int(per_part * lev // px))
            if qty < 2:
                continue
            d = p["dir"]
            open_t.append({"sym": p["sym"], "dir": d, "rule": p["rule"], "entry": px, "qty": qty, "rem": qty, "half": False, "half_idx": -1,
                           "stop": px - d * STOP, "t": t, "legs": [], "why": "", "need": qty * px / per_part})
            busy.add(p["sym"]); free -= 1
        pend = []
        # 2) manage every open trade with this candle
        still = []
        for tr in open_t:
            hit = idx_by[tr["sym"]].get(t)
            if hit is None:
                still.append(tr); continue
            (done if manage(tr, hit[1], hit[0]) else still).append(tr)
        open_t = still
        # 3) new signals from this candle's close (used at the next candle's open)
        busy = {tr["sym"] for tr in open_t}
        for s, dct in idx_by.items():
            hit = dct.get(t)
            if hit is None or s in busy:
                continue
            x = hit[1]
            if not x["sig"] or x["m"] >= SQUARE_OPEN:
                continue
            for r in PRIO:
                if x["sig"][r]:
                    if use_flat and x["flat"]:
                        blocked += 1
                    else:
                        pend.append({"sym": s, "rule": r, "dir": 1 if r in ("LB", "HB") else -1, "t": t, "body": abs(x["c"] - x["o"]) / x["c"]})
                    break
    for tr in open_t:                                          # safety: nothing is carried over
        leg(tr, tr["rem"], tr.get("last", tr["entry"]), "eod"); done.append(tr)
    for tr in done:
        d, E = tr["dir"], tr["entry"]
        tr["gross"] = sum(q * d * (p - E) for q, p, _ in tr["legs"])
        cost = B.order_cost(tr["qty"] * E, "buy" if d == 1 else "sell")
        for q, p, _ in tr["legs"]:
            cost += B.order_cost(q * p, "sell" if d == 1 else "buy")
        tr["cost"], tr["net"] = cost, tr["gross"] - cost
    done.sort(key=lambda z: z["t"])
    return done, blocked, missed


def report(res, d0, d1, n):
    L = ["📊 CHANNEL 3 EMA + 75 EMA FILTER, %d stocks, %s to %s (15m candles)" % (n, d0.strftime("%d %b %Y"), d1.strftime("%d %b %Y")),
         "Rs %.0f in %d parts | up to %d shares | stop %.0f | half off at +%.0f | rest trails the last candle's low/high | channel exits on | 15:15 square-off | 75 EMA flat = %.0f points in %d candles"
         % (B.CAPITAL, B.SLOTS, B.SHARES, STOP, TARGET, FLAT_PTS, FLAT_N), ""]
    L.append("PROFIT ON YOUR Rs %.0f (leverage 0 = as much as needed for 10 shares)" % B.CAPITAL)
    for lev in LEVS:
        for uf in (True, False):
            trs, bl, ms = res[(lev, uf)]
            g, nn = B.stats(trs, "gross"), B.stats(trs, "net")
            tag = "with 75 EMA filter   " if uf else "WITHOUT 75 EMA filter"
            if not g:
                L.append("  %gx %s : no trades" % (lev, tag)); continue
            L.append("  %gx %s : trades %4d | before costs %+7.0f | AFTER costs %+7.0f (%+.1f%%) | winners %.0f%% | worst fall %.0f | skipped by filter %d"
                     % (lev, tag, g["n"], g["total"], nn["total"], 100 * nn["total"] / B.CAPITAL, nn["win"], nn["dd"], bl))
    lev = MAIN_LEV if (MAIN_LEV, True) in res else LEVS[0]
    for uf in (True, False):
        trs = res[(lev, uf)][0]
        g, nn = B.stats(trs, "gross"), B.stats(trs, "net")
        if not g:
            continue
        L += ["", "DETAILS AT %gx, %s" % (lev, "WITH 75 EMA filter" if uf else "WITHOUT filter"),
              "  trades %d | winners %.0f%% | average per trade %+.1f before, %+.1f after costs | profit factor %.2f | costs paid Rs %.0f"
              % (nn["n"], nn["win"], g["avg"], nn["avg"], nn["pf"], sum(x["cost"] for x in trs))]
        why = defaultdict(int)
        for x in trs:
            why[x["why"]] += 1
        L.append("  last exit: " + ", ".join("%s %d" % (k, v) for k, v in sorted(why.items(), key=lambda z: -z[1])))
        L.append("  reached +%.0f target: %d of %d trades | by rule: %s" % (TARGET, sum(1 for x in trs if x["half"]), len(trs),
                 ", ".join("%s %+.0f (%d)" % (NAMES[r], sum(x["net"] for x in trs if x["rule"] == r), sum(1 for x in trs if x["rule"] == r)) for r in PRIO)))
        if uf:
            bm = defaultdict(list)
            for x in trs:
                bm[B.month_of(x)].append(x)
            L.append("  per month (after costs): " + " | ".join("%s %+.0f" % (k[5:], sum(x["net"] for x in v)) for k, v in sorted(bm.items())))
    trs = res[(0.0, True)][0] if (0.0, True) in res else []
    if trs:
        L += ["", "LEVERAGE NEEDED for 10 shares from Rs %.0f: average %.1fx, highest %.1fx" % (B.CAPITAL / B.SLOTS, sum(x["need"] for x in trs) / len(trs), max(x["need"] for x in trs))]
    L += ["", "Notes: entry at the next candle's open with no slippage; stop first if one candle touches stop and target; a candle that opens beyond the stop fills at its open."]
    return "\n".join(L)


def save_csv(trs, name):
    import csv
    with open(name, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "entry_time", "stock", "rule", "side", "entry", "shares", "half_sold", "last_exit", "gross", "costs", "net"])
        for x in trs:
            dt = datetime.fromtimestamp(x["t"], IST)
            w.writerow([dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M"), FD.short(x["sym"]), NAMES[x["rule"]], "BUY" if x["dir"] == 1 else "SELL",
                        round(x["entry"], 2), x["qty"], "yes" if x["half"] else "no", x["why"], round(x["gross"], 2), round(x["cost"], 2), round(x["net"], 2)])


def main():
    d0, d1 = date.fromisoformat(B.BT_FROM), date.fromisoformat(B.BT_TO)
    demo = "--demo" in sys.argv
    syms = FD.symbols() if not demo else ["NSE:AAA-EQ", "NSE:BBB-EQ", "NSE:CCC-EQ", "NSE:DDD-EQ"]
    token = None if demo else B.get_token()
    data = {}
    for i, sym in enumerate(syms, 1):
        if demo:
            r15, rD = demo_rows(i, d0 - timedelta(days=60), d1, "15"), demo_rows(i, d0 - timedelta(days=60), d1, "D")
        else:
            r15 = fetch_res(token, sym, "15", d0 - timedelta(days=14), d1, 60)
            rD = fetch_res(token, sym, "D", d0 - timedelta(days=60), d1, 300)
        print("%d/%d %s: %d x 15m, %d daily" % (i, len(syms), FD.short(sym), len(r15), len(rD)), flush=True)
        if len(r15) > 200 and len(rD) > 10:
            cs = prep(r15, rD)
            for x in cs:                                       # only the test period may signal
                if not (d0 <= x["d"] <= d1):
                    x["sig"] = None
            data[sym] = cs
    if not data:
        raise SystemExit("No candles were downloaded.")
    res = {}
    for lev in LEVS:
        for uf in (True, False):
            res[(lev, uf)] = simulate(data, lev, uf)
    text = report(res, d0, d1, len(data))
    lev = MAIN_LEV if (MAIN_LEV, True) in res else LEVS[0]
    save_csv(res[(lev, True)][0], "backtest_trades.csv")
    save_csv(res[(lev, False)][0], "backtest_trades_nofilter.csv")
    open("backtest_report.txt", "w").write(text)
    if demo or not (FD.TG_TOKEN and FD.TG_CHAT_ID):
        print(text)
    else:
        FD.send(text)


if __name__ == "__main__":
    main()
