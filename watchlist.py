"""watchlist.py - the stock WATCHLIST and the name matching, shared by every system (today System 5; a future System 6 can use the same file).
Not a strategy: it only knows (1) the whole NSE stock list, downloaded from Fyers when a typed name has to be understood,
(2) how to turn any typing ("hdfc bank", "SBI", "m and m", "relaince") into a symbol, and (3) the saved list of stocks you want watched.
The list is saved in the bot's state file (key "watchlist"), so it is the same whichever strategy is running. Until you set one, stocks.txt is used.
"""
import csv
import difflib
import io
import re

import requests

import fyers_daily as FD
from fyers_daily import env

MASTER_URL = env("NSE_MASTER_URL", "https://public.fyers.in/sym_details/NSE_CM.csv")
WATCH_MAX = int(env("S5_WATCH_MAX", "60"))
_MASTER = None
ALIASES = {"SBI": "SBIN", "LANDT": "LT", "LNT": "LT", "LARSEN": "LT", "HDFC": "HDFCBANK", "KOTAK": "KOTAKBANK", "ICICI": "ICICIBANK",
           "AXIS": "AXISBANK", "BAJAJFINANCE": "BAJFINANCE", "MARUTI": "MARUTI", "TATAMOTOR": "TATAMOTORS", "RIL": "RELIANCE",
           "SUNPHARMA": "SUNPHARMA", "ULTRATECH": "ULTRACEMCO", "NESTLE": "NESTLEIND", "HUL": "HINDUNILVR", "TECHM": "TECHM"}


def key(s):
    """Capitals/small, spaces, dots, dashes and & all disappear: 'Hdfc  Bank' -> HDFCBANK, 'M&M' and 'm and m' -> MANDM."""
    s = s.upper().replace("&", " AND ")
    s = re.sub(r"\b(LIMITED|LTD)\b", " ", s)
    return re.sub(r"[^A-Z0-9]", "", s)


def load_master():
    """(dict symbol -> company name, True if it is the full NSE list). Downloaded only when a typed name has to be understood."""
    global _MASTER
    if _MASTER is not None:
        return _MASTER
    try:
        txt = requests.get(MASTER_URL, timeout=60).text
        rows = {}
        for row in csv.reader(io.StringIO(txt)):
            tick = next((c.strip() for c in row if re.match(r"^NSE:[A-Z0-9&_\-]+-EQ$", c.strip())), None)
            if tick:
                rows[tick[4:-3]] = (row[1].strip() if len(row) > 1 else tick[4:-3])
        if len(rows) < 300:
            raise ValueError("only %d stocks in the file" % len(rows))
        _MASTER = (rows, True)
        print("NSE list: %d stocks" % len(rows), flush=True)
    except Exception as e:
        print("NSE list not available (%s) - using stocks.txt names only" % str(e)[:80], flush=True)
        _MASTER = ({FD.short(s): FD.short(s) for s in FD.symbols()}, False)
    return _MASTER


def resolve(q, strict=False):
    """-> ("ok", SYMBOL, note) | ("ask", [SYMBOLS]) | ("none", [closest SYMBOLS]). strict = exact / unique-prefix only (used to split names)."""
    rows, _full = load_master()
    k = key(q)
    if len(k) < 2:
        return ("none", [])
    idx = {s: (key(s), key(n)) for s, n in rows.items()}
    if k in ALIASES and ALIASES[k] in rows:
        return ("ok", ALIASES[k], "")
    ex = [s for s, (sk, nk) in idx.items() if sk == k]
    if ex:
        return ("ok", ex[0], "")
    ex = [s for s, (sk, nk) in idx.items() if nk == k]
    if len(ex) == 1:
        return ("ok", ex[0], "")
    pre = [s for s, (sk, nk) in idx.items() if sk.startswith(k) or nk.startswith(k)]
    if len(pre) == 1:
        return ("ok", pre[0], "")
    if strict:
        return ("none", [])
    if pre:
        return ("ask", sorted(pre, key=lambda s: (len(s), s))[:8])
    if len(k) >= 4:
        con = [s for s, (sk, nk) in idx.items() if k in sk or k in nk]
        if len(con) == 1:
            return ("ok", con[0], "")
        if con:
            return ("ask", sorted(con, key=lambda s: (len(s), s))[:8])
    pool = {}
    for s, (sk, nk) in idx.items():
        pool.setdefault(sk, s)
        pool.setdefault(nk, s)
    close = difflib.get_close_matches(k, list(pool), n=4, cutoff=0.78)
    syms = []
    for c in close:
        if pool[c] not in syms:
            syms.append(pool[c])
    if len(syms) == 1 or (syms and difflib.SequenceMatcher(None, k, key(syms[0])).ratio() >= 0.9 and (len(syms) == 1 or
                          difflib.SequenceMatcher(None, k, key(syms[0])).ratio() - difflib.SequenceMatcher(None, k, key(syms[1])).ratio() > 0.08)):
        return ("ok", syms[0], "corrected")
    if syms:
        return ("ask", syms)
    return ("none", [])


def split_names(text):
    """'reliance, hdfc bank' / 'reliance tcs infy' / 'hdfc bank sbi' -> ['reliance', 'hdfc bank', ...]."""
    t = text.strip()
    if re.search(r"[,;\n+/]", t):
        return [p.strip() for p in re.split(r"[,;\n+/]", t) if p.strip()]
    words = t.split()
    if len(words) <= 1:
        return words
    if resolve(t, strict=True)[0] == "ok":
        return [t]
    names, i = [], 0
    while i < len(words):
        for j in range(min(len(words), i + 4), i, -1):
            cand = " ".join(words[i:j])
            if resolve(cand, strict=True)[0] == "ok" or j == i + 1:
                names.append(cand)
                i = j
                break
    return names


def default_watch():
    return [FD.short(s) for s in FD.symbols()]


def get_watch(st):
    """The list in use: the one you set, else stocks.txt."""
    w = st.get("watchlist")
    return list(w) if w is not None else default_watch()


def is_custom(st):
    return st.get("watchlist") is not None


def set_watch(st, symbols):
    st["watchlist"] = list(symbols)


def ask_card(raw, options, rows):
    lines = ["❓ WHICH ONE? · \"%s\"" % raw, "━━━━━━━━━━━━━━━━"]
    for n, s in enumerate(options, 1):
        lines.append("%d · %s · %s" % (n, s, (rows.get(s) or "")[:36]))
    lines.append("Reply with the number, e.g. 1 (or 1 3 for several)")
    return "\n".join(lines)
