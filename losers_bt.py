#!/usr/bin/env python3
"""
losers_bt.py - 1-year BACKTEST of "yesterday's top losers, after today's first 5-minute candle".
Nothing here places an order. It reads FYERS history and sends the result to Telegram.

RULES (as agreed)
  every trading day D of the last 365 days:
  1. Look at the close of the day before (D-1). Keep a stock only if
       - it fell that day (close lower than the close of the day before that),
       - its D-1 close is between 1200 and 2500,
       - its beta is 0.4 or more (beta vs NIFTY 50, last 250 daily returns up to D-1, no upper limit).
  2. Of those, take the 50 biggest losers of D-1 (biggest % fall first).
  3. On day D wait for the FIRST 5-minute candle (9:15-9:20) to close. Its close is the starting price.
  4. From 9:20 to 15:30 look how far the price went DOWN from that starting price:
       - to the lowest price of the day after 9:20  (at least 1% / 2% / 3% below the 9:20 close)
       - to the closing price of the day            (same three levels)
  5. Count stock-days, days and months. Full list is sent as a csv file.

Run (in GitHub, workflow "losers-backtest"):  python losers_bt.py
Test without FYERS:                           python losers_bt.py --demo
"""
import csv
import json
import os
import random
import sys
import time
from collections import defaultdict
from datetime import datetime, date, timedelta

import requests

import fyers_daily as FD
from fyers_daily import IST, env

PMIN = float(env("LB_PMIN", "1200"))
PMAX = float(env("LB_PMAX", "2500"))
BMIN = float(env("LB_BMIN", "0.4"))
TOPN = int(env("LB_TOPN", "50"))
DAYS = int(env("LB_DAYS", "365"))
BETA_RET = 250                                  # daily returns used for beta
MIN_RET = 100                                   # fewer than this: no beta, stock is skipped that day
LEVELS = (1.0, 2.0, 3.0)
PACE = float(env("LB_PACE", "0.38"))            # seconds between FYERS calls (stays below about 170 a minute)
BLOCK = 95                                      # FYERS gives at most 100 days of 5-minute candles per request
NIFTY = "NSE:NIFTY50-INDEX"
DEMO = "--demo" in sys.argv
LAST = [""]                                     # the last reply FYERS gave (shown when something fails)


# ----------------------------------------------------------------------------------------------------------------------
# login (same way as the other backtests)
# ----------------------------------------------------------------------------------------------------------------------
def load_token(today):
    try:
        with open(env("FYERS_TOKEN_FILE", ".token/fyers_token.json")) as f:
            j = json.load(f)
        if j.get("day") == today and j.get("token"):
            return j["token"]
    except Exception:
        pass
    return None


def get_token():
    now = datetime.now(IST)
    today = now.strftime("%Y-%m-%d")
    tok = load_token(today)
    if tok:
        return tok
    pin = env("FYERS_PIN")
    try:
        with open(env("FYERS_REFRESH_FILE", ".token/fyers_refresh.json")) as f:
            refresh = json.load(f)["refresh_token"]
        if pin:
            tok, _new = FD.refresh_access(refresh, pin)
            return tok
    except Exception as e:
        print("automatic login did not work:", e)
    code = env("AUTH_CODE")
    if code:
        tok = FD.get_token(code)
        os.makedirs(".token", exist_ok=True)
        with open(env("FYERS_TOKEN_FILE", ".token/fyers_token.json"), "w") as f:
            json.dump({"day": today, "token": tok, "ts": int(now.timestamp())}, f)
        if FD.LAST_REFRESH:
            with open(env("FYERS_REFRESH_FILE", ".token/fyers_refresh.json"), "w") as f:
                json.dump({"refresh_token": FD.LAST_REFRESH, "issued": today}, f)
        with open(".token/new", "w") as f:
            f.write("new")
        FD.send("✅ FYERS login OK. The top-losers backtest is starting now (about 30-40 minutes).")
        return tok
    FD.send("🔐 FYERS login needed for the top-losers backtest.\n1) Tap this link and log in:\n%s\n"
            "2) After login copy the WHOLE address of the page you land on (it contains auth_code=).\n"
            "3) In GitHub: Actions > losers-backtest > Run workflow, paste that address in the auth_code box, run. "
            "Do it within 1-2 minutes: the code works only once and expires fast." % FD.login_link())
    raise SystemExit(0)


# ----------------------------------------------------------------------------------------------------------------------
# FYERS history by date range
# ----------------------------------------------------------------------------------------------------------------------
def fetch_range(token, symbol, resolution, d0, d1):
    """[[ts, o, h, l, c, v], ...] oldest first. [] when FYERS has nothing (new listing, no trades)."""
    if DEMO:
        return demo_fetch(symbol, resolution, d0, d1)
    headers = {"Authorization": "%s:%s" % (FD.APP_ID, token)}
    params = {"symbol": symbol, "resolution": resolution, "date_format": "1", "range_from": d0.isoformat(), "range_to": d1.isoformat(), "cont_flag": "1"}
    out = []
    for k in range(6):
        time.sleep(PACE)
        try:
            r = requests.get(FD.DATA_BASE + "/history", params=params, headers=headers, timeout=40)
            j = r.json()
        except Exception as ex:
            print("  %s network problem: %s" % (symbol, str(ex)[:80]), flush=True)
            time.sleep(5)
            continue
        LAST[0] = "HTTP %s %s" % (r.status_code, str(j)[:250])
        if r.status_code == 429 or j.get("code") == -429:
            print("  %s: FYERS says too many requests, waiting" % symbol, flush=True)
            time.sleep(min(15 + 10 * k, 40))
            continue
        if j.get("s") == "ok":
            out = j.get("candles") or []
            break
        if "no data" in str(j.get("message", "")).lower():
            break
        print("  %s %s..%s: %s" % (symbol, d0, d1, str(j.get("message") or j)[:100]), flush=True)
        break
    return sorted(out, key=lambda c: int(c[0]))


def to_date(ts):
    return datetime.fromtimestamp(int(ts), IST).date()


def daily_closes(rows):
    return {to_date(c[0]): float(c[4]) for c in rows if c[4]}


# ----------------------------------------------------------------------------------------------------------------------
# beta and the daily lists
# ----------------------------------------------------------------------------------------------------------------------
def beta_at(cl, mk, j):
    """Beta from the daily returns that end at index j (aligned lists, None = no price that day)."""
    lo = max(1, j - BETA_RET + 1)
    rs, rm = [], []
    for i in range(lo, j + 1):
        a, b = cl[i - 1], cl[i]
        if a is None or b is None or mk[i - 1] is None or mk[i] is None:
            continue
        rs.append(b / a - 1.0)
        rm.append(mk[i] / mk[i - 1] - 1.0)
    if len(rs) < MIN_RET:
        return None
    mr, ms = sum(rm) / len(rm), sum(rs) / len(rs)
    var = sum((x - mr) ** 2 for x in rm)
    if var <= 0:
        return None
    return sum((x - mr) * (y - ms) for x, y in zip(rm, rs)) / var


def build_lists(closes, nifty, test_days):
    """{day: [(change %, symbol, close of D-1, beta), ...]} - the TOPN biggest losers of the day before that pass price and beta."""
    ndates = sorted(nifty)
    idx = {d: i for i, d in enumerate(ndates)}
    mk = [nifty[d] for d in ndates]
    lists = defaultdict(list)
    for n, (sym, cmap) in enumerate(closes.items(), 1):
        cl = [cmap.get(d) for d in ndates]
        for d in test_days:
            k = idx[d]
            if k < 2:
                continue
            c1, c2 = cl[k - 1], cl[k - 2]
            if c1 is None or c2 is None or c1 >= c2 or not (PMIN <= c1 <= PMAX):
                continue
            b = beta_at(cl, mk, k - 1)
            if b is None or b < BMIN:
                continue
            lists[d].append(((c1 / c2 - 1.0) * 100.0, sym, c1, b))
    for d in lists:
        lists[d].sort(key=lambda x: (x[0], x[1]))
        lists[d] = lists[d][:TOPN]
    return lists


# ----------------------------------------------------------------------------------------------------------------------
# the morning of each day
# ----------------------------------------------------------------------------------------------------------------------
def measure(candles):
    """candles of one day (5 minute, oldest first) -> dict or None."""
    if not candles:
        return None
    first = candles[0]
    t0 = datetime.fromtimestamp(int(first[0]), IST)
    if t0.hour * 60 + t0.minute != 9 * 60 + 15:
        return None                                     # the 9:15 candle is missing
    rest = [c for c in candles[1:] if datetime.fromtimestamp(int(c[0]), IST).hour * 60 + datetime.fromtimestamp(int(c[0]), IST).minute >= 9 * 60 + 20]
    if not rest:
        return None
    c1 = float(first[4])
    low = min(float(c[3]) for c in rest)
    last = float(rest[-1][4])
    return {"open": float(first[1]), "c1": c1, "low": low, "close": last,
            "d_low": (c1 - low) / c1 * 100.0, "d_close": (c1 - last) / c1 * 100.0, "first_pct": (c1 / float(first[1]) - 1.0) * 100.0}


def pct(a, b):
    return "%.1f%%" % (100.0 * a / b) if b else "-"


def report(rows, test_days, lists, d0, d1):
    n = len(rows)
    days_with = {r["day"] for r in rows}
    lines = ["📉 TOP-LOSERS BACKTEST · %s to %s" % (d0.strftime("%d %b %Y"), d1.strftime("%d %b %Y")), "━━━━━━━━━━━━━━━━━━━━",
             "Yesterday's biggest losers (top %d) with price %d-%d and beta %.1f or more; then, after the first 5-minute candle (9:20 close), how far did each go DOWN further." % (TOPN, PMIN, PMAX, BMIN),
             "",
             "Days tested: %d · days with a list: %d · stock-days: %d · about %.1f stocks a day" % (len(test_days), len(days_with), n, n / max(1, len(days_with)))]
    if not n:
        lines.append("\nNo stock-day matched. Nothing to count.")
        return "\n".join(lines)
    lines += ["", "FELL FURTHER, at some time after 9:20 (the day's low after 9:20):"]
    for lv in LEVELS:
        a = sum(1 for r in rows if r["d_low"] >= lv)
        dd = len({r["day"] for r in rows if r["d_low"] >= lv})
        lines.append("  at least %d%%: %d of %d stock-days (%s) · on %d of %d days" % (lv, a, n, pct(a, n), dd, len(days_with)))
    lines += ["", "STILL LOWER AT THE DAY'S CLOSE (close of the day vs the 9:20 close):"]
    for lv in LEVELS:
        a = sum(1 for r in rows if r["d_close"] >= lv)
        lines.append("  at least %d%%: %d of %d stock-days (%s)" % (lv, a, n, pct(a, n)))
    up = sum(1 for r in rows if r["d_close"] < 0)
    lines.append("  closed ABOVE the 9:20 close: %d (%s)" % (up, pct(up, n)))
    lines += ["", "BY MONTH (stock-days · share that fell at least 1% / 2% / 3% after 9:20):"]
    mon = defaultdict(list)
    for r in rows:
        mon[r["day"].strftime("%Y-%m")].append(r)
    for m in sorted(mon):
        rs = mon[m]
        lines.append("  %s · %d · %s / %s / %s" % (m, len(rs), pct(sum(1 for r in rs if r["d_low"] >= 1), len(rs)),
                                                  pct(sum(1 for r in rs if r["d_low"] >= 2), len(rs)), pct(sum(1 for r in rs if r["d_low"] >= 3), len(rs))))
    lines += ["", "Method: fall = (9:20 close - lowest low from 9:20 to 15:30) / 9:20 close. Stop-loss, charges and slippage are NOT included; this only counts how far price went."]
    return "\n".join(lines)


def send_file(path, caption):
    if DEMO or not (FD.TG_TOKEN and FD.TG_CHAT_ID):
        return
    try:
        with open(path, "rb") as f:
            r = requests.post("https://api.telegram.org/bot%s/sendDocument" % FD.TG_TOKEN, data={"chat_id": FD.TG_CHAT_ID, "caption": caption}, files={"document": f}, timeout=60)
        if not r.json().get("ok"):
            print("file not sent:", r.text[:150], flush=True)
    except Exception as e:
        print("file not sent:", e, flush=True)


# ----------------------------------------------------------------------------------------------------------------------
# demo data (only for testing the program without FYERS)
# ----------------------------------------------------------------------------------------------------------------------
_DEMO = {}


def _demo_series(sym, d0, d1):
    if sym in _DEMO:
        return _DEMO[sym]
    rnd = random.Random(sum(map(ord, sym)))
    beta = 0.2 + rnd.random() * 1.6
    base = rnd.choice([800, 1300, 1600, 2000, 2400, 3000])
    market = random.Random(7)
    p, m = base, 20000.0
    out = {}
    d = date.today() - timedelta(days=760)
    while d <= date.today():
        if d.weekday() < 5:
            mr = market.gauss(0.0003, 0.009)
            m *= 1 + mr
            o = p
            p = p * (1 + beta * mr + rnd.gauss(0, 0.012))
            out[d] = (o, p, m)
        d += timedelta(days=1)
    _DEMO[sym] = out
    return out


def demo_fetch(sym, resolution, d0, d1):
    rnd = random.Random(sum(map(ord, sym)) + int(resolution != "D"))
    ser = _demo_series(NIFTY if sym == NIFTY else sym, d0, d1)
    rows = []
    for d, (o, c, m) in sorted(ser.items()):
        if not (d0 <= d <= d1):
            continue
        base = datetime(d.year, d.month, d.day, tzinfo=IST)
        if sym == NIFTY:
            if resolution == "D":
                rows.append([int(base.timestamp()), m, m, m, m, 0])
            continue
        if resolution == "D":
            rows.append([int(base.timestamp()), o, max(o, c), min(o, c), c, 100000])
        else:
            p = o
            for i in range(75):
                t = base + timedelta(hours=9, minutes=15 + 5 * i)
                q = p + (c - o) / 75.0 + p * rnd.gauss(0, 0.002)
                rows.append([int(t.timestamp()), p, max(p, q) * 1.0005, min(p, q) * 0.9995, q, 1000])
                p = q
    return rows


# ----------------------------------------------------------------------------------------------------------------------
def main():
    now = datetime.now(IST)
    today = now.date()
    token = None if DEMO else get_token()
    a0 = today - timedelta(days=DAYS - 1)
    b1, b0 = a0 - timedelta(days=1), a0 - timedelta(days=361)
    if DEMO:
        syms = ["NSE:S%02d-EQ" % i for i in range(40)]
    else:
        import watchlist as W
        rows, _full = W.load_master()
        syms = ["NSE:%s-EQ" % s for s in sorted(rows)]
    print("stocks: %d · test period %s .. %s" % (len(syms), a0, today - timedelta(days=1)), flush=True)

    nifty = daily_closes(fetch_range(token, NIFTY, "D", b0, b1)) if True else {}
    nifty.update(daily_closes(fetch_range(token, NIFTY, "D", a0, today)))
    if len(nifty) < 300:
        raise SystemExit("NIFTY 50 history could not be read (%d days)." % len(nifty))

    closes = {}
    for i, sym in enumerate(syms, 1):
        rowsA = fetch_range(token, sym, "D", a0, today)
        cm = daily_closes(rowsA)
        if not any(PMIN * 0.95 <= v <= PMAX * 1.05 for v in cm.values()):
            continue                                     # this stock was never in the price range this year
        cm.update({d: v for d, v in daily_closes(fetch_range(token, sym, "D", b0, b1)).items() if d not in cm})
        closes[sym] = cm
        if i % 200 == 0:
            print("daily candles: %d/%d stocks read, %d in the price range" % (i, len(syms), len(closes)), flush=True)
    print("stocks that were in the price range some time: %d" % len(closes), flush=True)

    test_days = [d for d in sorted(nifty) if a0 <= d < today]
    lists = build_lists(closes, nifty, test_days)
    pairs = [(d, x) for d in sorted(lists) for x in lists[d]]
    print("stock-days in the lists: %d on %d days" % (len(pairs), len(lists)), flush=True)

    need = defaultdict(set)                              # symbol -> blocks of 95 days that hold a needed day
    for d, x in pairs:
        need[x[1]].add((d - a0).days // BLOCK)
    intraday = {}
    total_blocks = sum(len(v) for v in need.values())
    done = 0
    for sym, blocks in need.items():
        got = defaultdict(list)
        for b in sorted(blocks):
            s = a0 + timedelta(days=b * BLOCK)
            e = min(s + timedelta(days=BLOCK - 1), today)
            for c in fetch_range(token, sym, "5", s, e):
                got[to_date(c[0])].append(c)
            done += 1
        intraday[sym] = got
        if done % 100 < len(blocks):
            print("5-minute candles: %d/%d blocks" % (done, total_blocks), flush=True)

    out = []
    for d, (chg, sym, c1, beta) in [(d, x) for d, x in pairs]:
        m = measure(intraday.get(sym, {}).get(d))
        if m:
            m.update({"day": d, "sym": sym[4:-3], "prev_chg": chg, "prev_close": c1, "beta": beta})
            out.append(m)
    text = report(out, test_days, lists, a0, today - timedelta(days=1))
    with open("losers_report.txt", "w") as f:
        f.write(text)
    with open("losers_trades.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "stock", "prev_day_change_%", "prev_close", "beta", "first_candle_open", "first_candle_close(9:20)", "first_candle_%", "low_after_9:20", "close_of_day",
                    "fall_to_low_%", "fall_to_close_%"])
        for r in out:
            w.writerow([r["day"], r["sym"], round(r["prev_chg"], 2), round(r["prev_close"], 2), round(r["beta"], 2), round(r["open"], 2), round(r["c1"], 2), round(r["first_pct"], 2),
                        round(r["low"], 2), round(r["close"], 2), round(r["d_low"], 2), round(r["d_close"], 2)])
    if DEMO or not (FD.TG_TOKEN and FD.TG_CHAT_ID):
        print(text)
    else:
        FD.send(text)
        send_file("losers_trades.csv", "All stock-days of the backtest (csv)")


if __name__ == "__main__":
    main()
