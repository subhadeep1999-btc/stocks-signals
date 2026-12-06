#!/usr/bin/env python3
"""
backtest_s2.py - tests SYSTEM 2 (5 EMA of 30m candles, read on the 15m chart) on your stocks with a fixed money plan.
Nothing here places an order. It only reads FYERS history and prints / sends the result.

RULES (as agreed)
  period      : 1 Jan 2026 .. 30 Nov 2026 (BT_FROM / BT_TO)
  money       : Rs 9,000 = two parts of Rs 4,500. Max 2 trades open together. Parts are fixed (profits are not re-invested).
  size        : 10 shares; fewer if (shares x price / leverage) is more than Rs 4,500. A trade needs at least 2 shares.
  entry       : System 2 signal, at the CLOSE of the signal candle. No entry from a candle that closes after 14:45.
  stop        : 10 points (rupees per share) from the entry.
  first target: +10 points -> sell half the shares at that price.
  rest        : stop moves to entry + 5, then follows 5 points behind the best price (it only moves in your favour).
  EMA exit    : a 15m candle that CLOSES on the other side of the EMA closes the whole remaining position (System 2 rule).
  end of day  : everything still open is closed at 15:15 (the close of the 15:00 candle). Intraday only.
  free slot   : when a trade ends, the next signal (any stock) takes the slot. Two signals in one candle -> bigger body % first.
  one candle touches both stop and target -> the STOP is counted first (cautious). A candle that opens beyond the stop fills at the open.
  costs       : shown before and after (brokerage min(Rs 20, 0.03%) per order, STT, exchange, SEBI, GST, stamp duty).

Run (in GitHub, workflow "backtest-s2"):  python backtest_s2.py
Test without FYERS:                       python backtest_s2.py --demo
"""
import csv
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, date, timedelta

import requests

import fyers_daily as FD
import ema_system as S2
from fyers_daily import IST, env

BT_FROM = env("BT_FROM", "2026-01-01")
BT_TO = env("BT_TO", "2026-11-30")
CAPITAL = float(env("BT_CAPITAL", "9000"))
SLOTS = int(env("BT_SLOTS", "2"))
SHARES = int(env("BT_SHARES", "10"))
STOP_PTS = float(env("BT_STOP", "10"))
TARGET_PTS = float(env("BT_TARGET", "10"))
LOCK_PTS = float(env("BT_LOCK", "5"))          # stop after the half is sold = entry + this
TRAIL_PTS = float(env("BT_TRAIL", "5"))        # then follows this far behind the best price
LEVS = [float(x) for x in env("BT_LEVERAGES", "1,3,5,10").split(",")]
MAIN_LEV = float(env("BT_MAIN_LEV", "5"))
USE_EMA_EXIT = env("BT_EMA_EXIT", "1") == "1"
WARM_DAYS = 12
CHUNK_DAYS = 60                                 # FYERS gives at most 100 days of intraday candles per request
LAST_SIGNAL_OPEN_MIN = S2.LAST_ENTRY_MIN - 15   # candle that OPENS later than 14:30 closes after 14:45
SQUARE_OFF_OPEN_MIN = 15 * 60                   # the 15:00 candle closes at 15:15

# ----------------------------------- data -----------------------------------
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
            tok, new_refresh = FD.refresh_access(refresh, pin)
            return tok
    except Exception as e:
        print("automatic login did not work:", e)
    code = env("AUTH_CODE")
    if code:                                                  # login right here with the code you pasted
        tok = FD.get_token(code)
        os.makedirs(".token", exist_ok=True)
        with open(env("FYERS_TOKEN_FILE", ".token/fyers_token.json"), "w") as f:
            json.dump({"day": today, "token": tok, "ts": int(now.timestamp())}, f)
        if FD.LAST_REFRESH:
            with open(env("FYERS_REFRESH_FILE", ".token/fyers_refresh.json"), "w") as f:
                json.dump({"refresh_token": FD.LAST_REFRESH, "issued": today}, f)
        with open(".token/new", "w") as f:
            f.write("new")
        FD.send("✅ FYERS login OK. The backtest is starting now.")
        return tok
    FD.send("🔐 FYERS login needed for the backtest.\n1) Tap this link and log in:\n%s\n"
            "2) After login copy the WHOLE address of the page you land on (it contains auth_code=).\n"
            "3) In GitHub: Actions > backtest-s2 > Run workflow, paste that address in the auth_code box, run. "
            "Do it within 1-2 minutes: the code works only once and expires fast." % FD.login_link())
    raise SystemExit(0)


def fetch(token, symbol, d0, d1):
    """15m candles [ts,o,h,l,c,v] from d0 to d1 (dates), in chunks."""
    rows = {}
    s = d0
    headers = {"Authorization": "%s:%s" % (FD.APP_ID, token)}
    while s <= d1:
        e = min(s + timedelta(days=CHUNK_DAYS - 1), d1)
        params = {"symbol": symbol, "resolution": "15", "date_format": "1", "range_from": s.isoformat(), "range_to": e.isoformat(), "cont_flag": "1"}
        for k in range(4):
            try:
                r = requests.get(FD.DATA_BASE + "/history", params=params, headers=headers, timeout=40)
                j = r.json()
                if r.status_code == 429 or j.get("code") == -429:
                    time.sleep(8)
                    continue
                if j.get("s") == "ok":
                    for c in j.get("candles") or []:
                        rows[int(c[0])] = c
                    break
                if "no data" in str(j.get("message", "")).lower():
                    break
                print("  %s %s..%s: %s" % (symbol, s, e, str(j.get("message") or j)[:100]))
                time.sleep(3)
            except Exception as ex:
                print("  %s network problem: %s" % (symbol, ex))
                time.sleep(3)
        time.sleep(FD.PACE_SECONDS if hasattr(FD, "PACE_SECONDS") else 1.0)
        s = e + timedelta(days=1)
    return [rows[k] for k in sorted(rows)]


def demo_rows(seed, d0, d1):
    """Made-up 15m candles (random walk) so the program can be tested without FYERS."""
    import random
    rnd = random.Random(seed)
    rows, px, d = [], 500 + seed * 37, d0
    while d <= d1:
        if d.weekday() < 5:
            base = datetime(d.year, d.month, d.day, 9, 15, tzinfo=IST)
            for i in range(25):
                t = int((base + timedelta(minutes=15 * i)).timestamp())
                o = px
                c = o + rnd.gauss(0, 2.2)
                h = max(o, c) + abs(rnd.gauss(0, 1.2))
                l = min(o, c) - abs(rnd.gauss(0, 1.2))
                rows.append([t, o, h, l, c, 1000])
                px = c
        d += timedelta(days=1)
    return rows


# ----------------------------------- costs -----------------------------------
def order_cost(value, side):
    brok = min(20.0, 0.0003 * value)
    txn = 0.0000297 * value
    sebi = 0.000001 * value
    gst = 0.18 * (brok + txn + sebi)
    stt = 0.00025 * value if side == "sell" else 0.0
    stamp = 0.00003 * value if side == "buy" else 0.0
    return brok + txn + sebi + gst + stt + stamp


# ----------------------------------- the simulation -----------------------------------
def prepare(raw_by_sym, d0, d1):
    """Per stock: candle dictionary and the signals inside the test period."""
    cand, sigs = {}, defaultdict(list)
    for sym, raw in raw_by_sym.items():
        c15 = S2.to_candles(raw, 4102444800)               # every candle counts as finished
        at = S2.ema_lookup(c15)
        cand[sym] = {"c": {t: (o, h, l, c) for (t, o, h, l, c, _) in c15}, "ema": at}
        for (t, o, h, l, c, _) in c15:
            dt = datetime.fromtimestamp(t, IST)
            if not (d0 <= dt.date() <= d1):
                continue
            m = dt.hour * 60 + dt.minute
            if m < S2.SESSION_START or m > LAST_SIGNAL_OPEN_MIN:
                continue
            d = S2.candle_signal(o, h, l, c, at(t))
            if d:
                sigs[t].append({"sym": sym, "dir": d, "price": c, "body": abs(c - o) / c if c else 0.0})
    return cand, sigs


def manage(tr, o, h, l, c, e, last):
    """One finished 15m candle for an open trade. Returns True when the trade is finished."""
    d, E = tr["dir"], tr["entry"]
    stop = tr["stop"]
    tr["last_c"] = c
    if d * (o - stop) <= 0:                                  # opened beyond the stop: filled at the open
        close_rest(tr, o, "trail" if tr["half"] else "stop")
        return True
    adverse, fav = (l, h) if d == 1 else (h, l)
    if d * (adverse - stop) <= 0:                            # stop first (cautious)
        close_rest(tr, stop, "trail" if tr["half"] else "stop")
        return True
    if not tr["half"] and d * (fav - (E + d * TARGET_PTS)) >= 0:
        q = tr["qty"] // 2
        tr["legs"].append((q, E + d * TARGET_PTS, "target"))
        tr["rem"] -= q
        tr["half"] = True
    if d * (fav - tr["best"]) > 0:
        tr["best"] = fav
    if tr["half"]:                                           # takes effect from the NEXT candle
        a, b = E + d * LOCK_PTS, tr["best"] - d * TRAIL_PTS
        if d == 1:
            tr["stop"] = max(a, b)
        else:
            tr["stop"] = min(a, b)
    if USE_EMA_EXIT and e is not None and d * (c - e) < 0:
        close_rest(tr, c, "ema")
        return True
    if last:
        close_rest(tr, c, "eod")
        return True
    return False


def close_rest(tr, price, why):
    tr["legs"].append((tr["rem"], price, why))
    tr["rem"] = 0
    tr["why"] = why


def simulate(cand, sigs, lev):
    per_part = CAPITAL / SLOTS
    times = sorted(set(sigs) | {t for s in cand.values() for t in s["c"]})
    open_t, done, skipped = [], [], 0
    cur_day = None
    for t in times:
        dt = datetime.fromtimestamp(t, IST)
        m = dt.hour * 60 + dt.minute
        if cur_day != dt.date():                             # safety: nothing is carried to the next day
            for tr in open_t:
                close_rest(tr, tr["last_c"], "eod")
                done.append(tr)
            open_t = []
            cur_day = dt.date()
        keep = []
        for tr in open_t:
            cd = cand[tr["sym"]]["c"].get(t)
            if cd is None:
                keep.append(tr)
                continue
            fin = manage(tr, cd[0], cd[1], cd[2], cd[3], cand[tr["sym"]]["ema"](t), m >= SQUARE_OFF_OPEN_MIN)
            (done if fin else keep).append(tr)
        open_t = keep
        free = SLOTS - len(open_t)
        if free <= 0 or t not in sigs:
            continue
        busy = {tr["sym"] for tr in open_t}
        for s in sorted(sigs[t], key=lambda x: -x["body"]):
            if free <= 0:
                break
            if s["sym"] in busy:
                continue
            qty = min(SHARES, int(per_part * lev // s["price"]))
            if qty < 2:
                skipped += 1
                continue
            d = s["dir"]
            tr = {"sym": s["sym"], "dir": d, "entry": s["price"], "qty": qty, "rem": qty, "half": False, "t": t,
                  "stop": s["price"] - d * STOP_PTS, "best": s["price"], "legs": [], "last_c": s["price"], "why": ""}
            open_t.append(tr)
            busy.add(s["sym"])
            free -= 1
    for tr in open_t:
        close_rest(tr, tr["last_c"], "eod")
        done.append(tr)
    for tr in done:
        d, E = tr["dir"], tr["entry"]
        tr["gross"] = sum(q * d * (p - E) for q, p, _ in tr["legs"])
        side_in = "buy" if d == 1 else "sell"
        side_out = "sell" if d == 1 else "buy"
        cost = order_cost(tr["qty"] * E, side_in)
        for q, p, _ in tr["legs"]:
            if q > 0:
                cost += order_cost(q * p, side_out)
        tr["cost"] = cost
        tr["net"] = tr["gross"] - cost
    done.sort(key=lambda x: x["t"])
    return done, skipped


# ----------------------------------- report -----------------------------------
def drawdown(vals):
    peak = cur = worst = 0.0
    for v in vals:
        cur += v
        peak = max(peak, cur)
        worst = min(worst, cur - peak)
    return worst


def stats(trs, key):
    n = len(trs)
    if not n:
        return None
    pnl = [x[key] for x in trs]
    wins = [p for p in pnl if p > 0]
    losses = [-p for p in pnl if p < 0]
    return {"n": n, "total": sum(pnl), "win": 100.0 * len(wins) / n, "avg": sum(pnl) / n,
            "pf": (sum(wins) / sum(losses)) if losses else float("inf"), "dd": drawdown(pnl)}


def month_of(tr):
    return datetime.fromtimestamp(tr["t"], IST).strftime("%Y-%m")


def report(res, d0, d1, n_syms):
    L = []
    L.append("📊 SYSTEM 2 BACKTEST  %s to %s  (%d stocks)" % (d0.strftime("%d %b %Y"), d1.strftime("%d %b %Y"), n_syms))
    L.append("Money Rs %.0f in %d parts of Rs %.0f | %d shares | stop %.0f | half off at +%.0f | rest: stop entry+%.0f then %.0f behind | EMA exit %s | square-off 15:15"
             % (CAPITAL, SLOTS, CAPITAL / SLOTS, SHARES, STOP_PTS, TARGET_PTS, LOCK_PTS, TRAIL_PTS, "on" if USE_EMA_EXIT else "off"))
    L.append("")
    L.append("RESULT FOR DIFFERENT LEVERAGE (the profit on your Rs %.0f):" % CAPITAL)
    for lev in LEVS:
        trs, sk = res[lev]
        g, n = stats(trs, "gross"), stats(trs, "net")
        if not g:
            L.append("  %gx : no trades" % lev)
            continue
        L.append("  %gx : trades %d | BEFORE costs %+.0f | AFTER costs %+.0f (%+.1f%%) | skipped (too few shares) %d"
                 % (lev, g["n"], g["total"], n["total"], 100 * n["total"] / CAPITAL, sk))
    trs, sk = res[MAIN_LEV] if MAIN_LEV in res else res[LEVS[0]]
    lev = MAIN_LEV if MAIN_LEV in res else LEVS[0]
    g, n = stats(trs, "gross"), stats(trs, "net")
    if not g:
        return "\n".join(L)
    L.append("")
    L.append("DETAILS AT %gx LEVERAGE" % lev)
    L.append("  Trades %d | winners %.0f%% (after costs %.0f%%) | average per trade %+.1f before, %+.1f after costs"
             % (n["n"], g["win"], n["win"], g["avg"], n["avg"]))
    L.append("  Profit factor %.2f (after costs) | worst fall in profit (after costs) Rs %.0f | costs paid Rs %.0f"
             % (n["pf"], n["dd"], sum(x["cost"] for x in trs)))
    why = defaultdict(int)
    for x in trs:
        why[x["why"]] += 1
    L.append("  Last exit of each trade: " + ", ".join("%s %d" % (k, v) for k, v in sorted(why.items(), key=lambda z: -z[1])))
    half = sum(1 for x in trs if x["half"])
    L.append("  Reached the +%.0f target (half sold): %d of %d trades (%.0f%%) | average shares %.1f" % (TARGET_PTS, half, len(trs), 100.0 * half / len(trs), sum(x["qty"] for x in trs) / len(trs)))
    L.append("")
    L.append("PER MONTH (after costs)")
    bm = defaultdict(list)
    for x in trs:
        bm[month_of(x)].append(x)
    for k in sorted(bm):
        v = bm[k]
        L.append("  %s : %+7.0f  (%d trades, %.0f%% winners)" % (k, sum(x["net"] for x in v), len(v), 100.0 * sum(1 for x in v if x["net"] > 0) / len(v)))
    L.append("")
    L.append("PER STOCK (after costs)")
    bs = defaultdict(list)
    for x in trs:
        bs[x["sym"]].append(x)
    for k, v in sorted(bs.items(), key=lambda z: -sum(x["net"] for x in z[1])):
        L.append("  %-12s %+7.0f  (%d trades, %.0f%% winners)" % (FD.short(k)[:12], sum(x["net"] for x in v), len(v), 100.0 * sum(1 for x in v if x["net"] > 0) / len(v)))
    L.append("")
    L.append("Notes: entry at the signal candle close with no slippage; stop counted first if one candle touches both; a candle that opens beyond the stop fills "
             "at its open; after the half is sold, the new stop starts working from the next candle. Real fills can be a little worse.")
    return "\n".join(L)


def save_csv(trs, name):
    with open(name, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "time", "stock", "side", "entry", "shares", "half_sold", "last_exit", "gross", "costs", "net"])
        for x in trs:
            dt = datetime.fromtimestamp(x["t"], IST)
            w.writerow([dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M"), FD.short(x["sym"]), "BUY" if x["dir"] == 1 else "SELL", round(x["entry"], 2),
                        x["qty"], "yes" if x["half"] else "no", x["why"], round(x["gross"], 2), round(x["cost"], 2), round(x["net"], 2)])


def main():
    d0, d1 = date.fromisoformat(BT_FROM), date.fromisoformat(BT_TO)
    demo = "--demo" in sys.argv
    syms = FD.symbols() if not demo else ["NSE:AAA-EQ", "NSE:BBB-EQ", "NSE:CCC-EQ", "NSE:DDD-EQ"]
    token = None if demo else get_token()
    raw = {}
    for i, sym in enumerate(syms, 1):
        rows = demo_rows(i, d0 - timedelta(days=WARM_DAYS), d1) if demo else fetch(token, sym, d0 - timedelta(days=WARM_DAYS), d1)
        print("%d/%d %s: %d candles" % (i, len(syms), FD.short(sym), len(rows)), flush=True)
        if len(rows) > 100:
            raw[sym] = rows
    if not raw:
        raise SystemExit("No candles were downloaded.")
    cand, sigs = prepare(raw, d0, d1)
    print("signals in the period: %d" % sum(len(v) for v in sigs.values()), flush=True)
    res = {lev: simulate(cand, sigs, lev) for lev in LEVS}
    text = report(res, d0, d1, len(raw))
    lev = MAIN_LEV if MAIN_LEV in res else LEVS[0]
    save_csv(res[lev][0], "backtest_trades.csv")
    with open("backtest_report.txt", "w") as f:
        f.write(text)
    if demo or not (FD.TG_TOKEN and FD.TG_CHAT_ID):
        print(text)
    else:
        FD.send(text)


if __name__ == "__main__":
    main()
