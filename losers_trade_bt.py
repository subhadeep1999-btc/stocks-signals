#!/usr/bin/env python3
"""
losers_trade_bt.py - 1-year BACKTEST of a breakout trade on yesterday's top losers. Nothing here places an order.

LIST (every trading day, from the close of the day before)
  stock fell that day, close between 1200 and 2500, beta 0.5 or more (vs NIFTY 50, last 250 daily returns), the 50 biggest losers.

TWO TESTS (each stock-day is one trade at most, buy or sell, whichever side breaks first)
  Test 1: the 5-minute candle 9:15-9:20.   After it closes: price above its HIGH = BUY, price below its LOW = SELL.
  Test 2: the 15-minute candle 9:45-10:00. After it closes: price above its HIGH = BUY, price below its LOW = SELL.
  A trade can START only before 12:00. No new trade after that.

TRADE
  entry   : at the broken high / low (if a candle opens beyond it, at that open).
  stop    : 0.5% against the entry.
  trail   : profit reaches +1.0%  -> stop moves to +0.5%
            profit reaches +1.5%  -> stop moves to +1.0%
            profit reaches +2.0%  -> exit with +2.0%
  end     : a trade still open at the end of the day closes at the close of the last candle (15:25-15:30).
  one candle touches both stop and target -> the STOP counts first. A candle that opens beyond the stop exits at that open.
  entry candle itself: only its CLOSE is used (nobody knows what came first inside it).
  an entry candle that breaks BOTH high and low without a gap is skipped (it cannot be known which came first).
  costs   : shown before and after (brokerage min(Rs 20, 0.03%) per order, STT, exchange, SEBI, GST, stamp duty), Rs 1,00,000 per trade.

Run (in GitHub, workflow "losers-trade-backtest"):  python losers_trade_bt.py
Test without FYERS:                                 python losers_trade_bt.py --demo
"""
import csv
import gzip
import json
import os
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, date, timedelta

import losers_bt as LB
import fyers_daily as FD
from fyers_daily import IST, env

LB.BMIN = float(env("LB_BMIN", "0.5"))
LB.PACE = 0.0                                                      # pacing is done here, for all threads together
GAP = float(env("LB_GAP", "0.33"))                                 # seconds between two FYERS calls, all threads together (about 180 a minute)
WORKERS = int(env("LB_WORKERS", "3"))
SL = float(env("LB_SL", "0.5"))
LOCK1_AT, LOCK1 = float(env("LB_T1", "1.0")), float(env("LB_L1", "0.5"))
LOCK2_AT, LOCK2 = float(env("LB_T2", "1.5")), float(env("LB_L2", "1.0"))
TP = float(env("LB_TP", "2.0"))
ENTRY_END = int(env("LB_ENTRY_END", "720"))                        # minutes after midnight: 12:00
CACHE = env("LB_CACHE", ".cache/closes.json.gz")
CACHE_DAYS = 3
TRADE_VALUE = float(env("LB_VALUE", "100000"))
TESTS = (("T1 · 5-minute candle 9:15", 9 * 60 + 15, 1), ("T2 · 15-minute candle 9:45", 9 * 60 + 45, 3))

_lock = threading.Lock()
_last = [0.0]


def fetch(token, sym, res, d0, d1):
    with _lock:
        wait = _last[0] + GAP - time.time()
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.time()
    return LB.fetch_range(token, sym, res, d0, d1)


# ----------------------------------------------------------------------------------------------------------------------
# the trade
# ----------------------------------------------------------------------------------------------------------------------
def cost_pct(value=TRADE_VALUE):
    brk = min(20.0, 0.0003 * value)
    exch = 0.0000297 * value
    one_way_fixed = 2 * brk + 2 * exch + 2 * 0.000001 * value
    gst = 0.18 * (2 * brk + 2 * exch)
    return (one_way_fixed + gst + 0.00025 * value + 0.00003 * value) / value * 100.0


COST = cost_pct()


def day_candles(rows):
    out = []
    for c in sorted(rows, key=lambda c: int(c[0])):
        t = datetime.fromtimestamp(int(c[0]), IST)
        out.append((t.hour * 60 + t.minute, float(c[1]), float(c[2]), float(c[3]), float(c[4])))
    return out


def simulate(cs, sig_start, sig_n):
    """cs = [(minute, o, h, l, c)] of one day. -> None (no data) | {"none"} | {"both"} | trade dict."""
    by = {c[0]: c for c in cs}
    sig = [by.get(sig_start + 5 * k) for k in range(sig_n)]
    if any(s is None for s in sig):
        return None
    H, L = max(s[2] for s in sig), min(s[3] for s in sig)
    sig_end = sig_start + 5 * sig_n
    after = [c for c in cs if c[0] >= sig_end]
    for i, c in enumerate(after):
        if c[0] >= ENTRY_END:
            break
        mn, o, h, l, cl = c
        up, dn = h > H, l < L
        if not (up or dn):
            continue
        if up and dn:
            if o > H:
                dn = False
            elif o < L:
                up = False
            else:
                return {"both": True}
        d = 1 if up else -1
        entry = max(H, o) if d == 1 else min(L, o)
        pnl = lambda p: d * (p / entry - 1.0) * 100.0
        stop = -SL
        # the entry candle: only its close is used
        p = pnl(cl)
        if p <= stop:
            return {"side": d, "t": mn, "entry": entry, "pct": stop, "why": "stop %+.1f%%" % stop}
        if p >= TP:
            return {"side": d, "t": mn, "entry": entry, "pct": TP, "why": "target %+.1f%%" % TP}
        if p >= LOCK2_AT:
            stop = max(stop, LOCK2)
        elif p >= LOCK1_AT:
            stop = max(stop, LOCK1)
        for c2 in after[i + 1:]:
            _m, o2, h2, l2, c2c = c2
            adv, fav = (l2, h2) if d == 1 else (h2, l2)
            po = pnl(o2)
            if po <= stop:
                return {"side": d, "t": mn, "entry": entry, "pct": po, "why": ("stop %+.1f%%" if stop < 0 else "trail %+.1f%%") % stop}
            if pnl(adv) <= stop:
                return {"side": d, "t": mn, "entry": entry, "pct": stop, "why": ("stop %+.1f%%" if stop < 0 else "trail %+.1f%%") % stop}
            if po >= TP:
                return {"side": d, "t": mn, "entry": entry, "pct": po, "why": "target %+.1f%%" % TP}
            f = pnl(fav)
            if f >= TP:
                return {"side": d, "t": mn, "entry": entry, "pct": TP, "why": "target %+.1f%%" % TP}
            if f >= LOCK2_AT:
                stop = max(stop, LOCK2)
            elif f >= LOCK1_AT:
                stop = max(stop, LOCK1)
        last = after[-1][4] if after else cl
        return {"side": d, "t": mn, "entry": entry, "pct": pnl(last), "why": "end of day"}
    return {"none": True}


# ----------------------------------------------------------------------------------------------------------------------
def pf(v):
    return "%.2f" % v


def block(name, trades, n_days, skipped_none, skipped_both, no_data):
    n = len(trades)
    lines = ["▶ %s" % name]
    if not n:
        return "\n".join(lines + ["  no trade."])
    g = [t["pct"] for t in trades]
    net = [x - COST for x in g]
    win_g = sum(1 for x in g if x > 0)
    win_n = sum(1 for x in net if x > 0)
    pos, neg = sum(x for x in net if x > 0), -sum(x for x in net if x < 0)
    cum = peak = dd = 0.0
    for t in sorted(trades, key=lambda t: (t["day"], t["t"])):
        cum += t["pct"] - COST
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    lines.append("  trades: %d (no break before 12:00: %d · skipped, both sides in one candle: %d · no data: %d)" % (n, skipped_none, skipped_both, no_data))
    for sd, nm in ((1, "BUY "), (-1, "SELL")):
        ts = [t for t in trades if t["side"] == sd]
        if ts:
            lines.append("  %s %d trades · average %+.3f%% before charges" % (nm, len(ts), sum(t["pct"] for t in ts) / len(ts)))
    lines.append("  win rate: %.1f%% before charges · %.1f%% after charges" % (100.0 * win_g / n, 100.0 * win_n / n))
    lines.append("  average per trade: %+.3f%% before · %+.3f%% after charges (%.3f%% charges)" % (sum(g) / n, sum(net) / n, COST))
    lines.append("  profit factor after charges: %s · total %+.1f%% (1 unit per trade) · worst drop in the running total: %.1f%%" % (pf(pos / neg) if neg else "-", sum(net), dd))
    why = defaultdict(int)
    for t in trades:
        why[t["why"]] += 1
    lines.append("  exits: " + " · ".join("%s %d" % (k, v) for k, v in sorted(why.items(), key=lambda kv: -kv[1])))
    mon = defaultdict(list)
    for t in trades:
        mon[t["day"].strftime("%Y-%m")].append(t["pct"] - COST)
    lines.append("  by month (trades · win% · avg after charges):")
    for m in sorted(mon):
        v = mon[m]
        lines.append("    %s · %d · %.0f%% · %+.2f%%" % (m, len(v), 100.0 * sum(1 for x in v if x > 0) / len(v), sum(v) / len(v)))
    return "\n".join(lines)


def load_cache(today):
    try:
        with gzip.open(CACHE, "rt") as f:
            j = json.load(f)
        built = date.fromisoformat(j["built"])
        if (today - built).days <= CACHE_DAYS:
            closes = {s: {date.fromisoformat(d): v for d, v in m.items()} for s, m in j["closes"].items()}
            nifty = {date.fromisoformat(d): v for d, v in j["nifty"].items()}
            print("daily prices loaded from the saved copy of %s (%d stocks)" % (built, len(closes)), flush=True)
            return closes, nifty, date.fromisoformat(j["a0"])
    except Exception:
        pass
    return None


def save_cache(today, a0, closes, nifty):
    try:
        os.makedirs(os.path.dirname(CACHE) or ".", exist_ok=True)
        with gzip.open(CACHE, "wt") as f:
            json.dump({"built": today.isoformat(), "a0": a0.isoformat(), "nifty": {d.isoformat(): v for d, v in nifty.items()},
                       "closes": {s: {d.isoformat(): v for d, v in m.items()} for s, m in closes.items()}}, f)
    except Exception as e:
        print("could not save the daily prices:", e, flush=True)


def main():
    now = datetime.now(IST)
    today = now.date()
    demo = LB.DEMO
    token = None if demo else LB.get_token()
    a0 = today - timedelta(days=LB.DAYS - 1)
    got = load_cache(today)
    if got:
        closes, nifty, a0 = got
    else:
        b1, b0 = a0 - timedelta(days=1), a0 - timedelta(days=361)
        if demo:
            syms = ["NSE:S%02d-EQ" % i for i in range(40)]
        else:
            import watchlist as W
            rows, _full = W.load_master()
            syms = ["NSE:%s-EQ" % s for s in sorted(rows)]
        print("stocks: %d · period %s .. %s" % (len(syms), a0, today - timedelta(days=1)), flush=True)
        nifty = LB.daily_closes(fetch(token, LB.NIFTY, "D", b0, b1))
        nifty.update(LB.daily_closes(fetch(token, LB.NIFTY, "D", a0, today)))
        if len(nifty) < 300:
            msg = "NIFTY 50 history could not be read (%d days). Last FYERS reply: %s" % (len(nifty), LB.LAST[0] or "none")
            print(msg, flush=True)
            if FD.TG_TOKEN and FD.TG_CHAT_ID:
                FD.send("⚠️ Breakout backtest stopped.\n" + msg[:600])
            raise SystemExit(msg)
        closes = {}
        count = [0]

        def one(sym):
            cm = LB.daily_closes(fetch(token, sym, "D", a0, today))
            if cm and any(LB.PMIN * 0.95 <= v <= LB.PMAX * 1.05 for v in cm.values()):
                for d, v in LB.daily_closes(fetch(token, sym, "D", b0, b1)).items():
                    cm.setdefault(d, v)
                closes[sym] = cm
            count[0] += 1
            if count[0] % 200 == 0:
                print("daily prices: %d/%d stocks read, %d in the price range" % (count[0], len(syms), len(closes)), flush=True)
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            list(ex.map(one, syms))
        save_cache(today, a0, closes, nifty)
    print("stocks that were in the price range some time: %d" % len(closes), flush=True)

    test_days = [d for d in sorted(nifty) if a0 <= d < today]
    lists = LB.build_lists(closes, nifty, test_days)
    pairs = [(d, x[1]) for d in sorted(lists) for x in lists[d]]
    print("stock-days in the lists: %d on %d days" % (len(pairs), len(lists)), flush=True)

    need = defaultdict(set)
    for d, sym in pairs:
        need[sym].add((d - a0).days // LB.BLOCK)
    want = defaultdict(set)
    for d, sym in pairs:
        want[sym].add(d)
    tasks = [(sym, b) for sym, bl in need.items() for b in sorted(bl)]
    intraday = defaultdict(lambda: defaultdict(list))
    done = [0]

    def get_block(task):
        sym, b = task
        s = a0 + timedelta(days=b * LB.BLOCK)
        e = min(s + timedelta(days=LB.BLOCK - 1), today)
        rows = fetch(token, sym, "5", s, e)
        with _lock:
            for c in rows:
                d = LB.to_date(c[0])
                if d in want[sym]:
                    intraday[sym][d].append(c)
            done[0] += 1
            if done[0] % 100 == 0:
                print("5-minute candles: %d/%d blocks" % (done[0], len(tasks)), flush=True)
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        list(ex.map(get_block, tasks))

    parts = ["📈 TOP-LOSERS BREAKOUT BACKTEST · %s to %s" % (a0.strftime("%d %b %Y"), (today - timedelta(days=1)).strftime("%d %b %Y")), "━━━━━━━━━━━━━━━━━━━━",
             "Yesterday's top %d losers · price %d-%d · beta %.1f+ · %d stock-days on %d days" % (LB.TOPN, LB.PMIN, LB.PMAX, LB.BMIN, len(pairs), len(lists)),
             "Trade: buy above the candle high / sell below the candle low, only before 12:00. Stop %.1f%%. At +%.1f%% stop to +%.1f%%, at +%.1f%% stop to +%.1f%%, exit at +%.1f%%. Open trades close at the end of the day." % (
                 SL, LOCK1_AT, LOCK1, LOCK2_AT, LOCK2, TP), ""]
    all_trades = []
    for name, st, n in TESTS:
        trades, none_, both, nodata = [], 0, 0, 0
        for d, sym in pairs:
            cs = day_candles(intraday.get(sym, {}).get(d, []))
            r = simulate(cs, st, n) if cs else None
            if r is None:
                nodata += 1
            elif r.get("none"):
                none_ += 1
            elif r.get("both"):
                both += 1
            else:
                r.update({"day": d, "sym": sym[4:-3], "test": name})
                trades.append(r)
        all_trades += trades
        parts.append(block(name, trades, len(lists), none_, both, nodata))
        parts.append("")
    parts.append("Charges are estimated for Rs %s per trade. Every stock-day is its own trade; no limit on how many trade together." % format(int(TRADE_VALUE), ","))
    text = "\n".join(parts)
    with open("losers_trade_report.txt", "w") as f:
        f.write(text)
    with open("losers_trade_trades.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["test", "date", "stock", "side", "entry_time", "entry_price", "result_%_before_charges", "result_%_after_charges", "exit"])
        for t in sorted(all_trades, key=lambda t: (t["test"], t["day"], t["t"])):
            w.writerow([t["test"], t["day"], t["sym"], "BUY" if t["side"] == 1 else "SELL", "%02d:%02d" % divmod(t["t"], 60), round(t["entry"], 2), round(t["pct"], 3), round(t["pct"] - COST, 3), t["why"]])
    if demo or not (FD.TG_TOKEN and FD.TG_CHAT_ID):
        print(text)
    else:
        chunk = ""
        for ln in text.split("\n"):
            if len(chunk) + len(ln) > 3500:
                FD.send(chunk)
                chunk = ""
            chunk += ln + "\n"
        if chunk.strip():
            FD.send(chunk)
        LB.send_file("losers_trade_trades.csv", "Every trade of the backtest (csv)")


if __name__ == "__main__":
    main()
