"""Kite Connect's market data, in the shape the pack reads Yahoo's in. Standard library only, Python 3.8 and later.

Why. The pack decides on Yahoo's bars and a live order fills at Zerodha. Yahoo's NSE prices are a re-broadcast with
their own delay, bad prints and gaps, so a rule proven on them is not quite proven on the prices it trades at. With
"data_source": "kite" in trader/config.json, every intraday chart the tools read (the autopilot, the shadow replay,
the daily report, the edge report, the archive) comes from Kite Connect instead: the 5- and 1-minute candles from
its historical API and the last trade from its quote API, put into Yahoo's chart JSON so nothing downstream changes.
A chart Kite cannot give (no session, a symbol it does not list, an error) falls back to Yahoo's, with a note
(edge.NOTES) that the autopilot's heartbeat and the daily report show: a day on mixed data is visible.

What it needs. A Kite Connect app with the market data (historical and quote) APIs, and the day's session:
KITE_API_KEY and KITE_ACCESS_TOKEN in the environment, or trader/state/kite_session.json (written by
trader-broker's kite_setup.py or guardian.py login). The instrument tokens come from Kite's instrument list, read
once a day into trader/state/instruments.json. Read-only: nothing here places, changes or cancels an order.
"""

import csv
import datetime
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import tradercore  # the clock (core/, beside this file)

BASE = "https://api.kite.trade"
SESSION = os.path.join("trader", "state", "kite_session.json")
INSTRUMENTS = os.path.join("trader", "state", "instruments.json")
CONFIG = os.path.join("trader", "config.json")
INDICES = {"^NSEI": "NIFTY 50", "^INDIAVIX": "INDIA VIX", "^NSEBANK": "NIFTY BANK"}
INTERVALS = {"1m": ("minute", 60), "5m": ("5minute", 300), "15m": ("15minute", 900), "1d": ("day", 86400)}
MAX_DAYS = {"minute": 60, "5minute": 100, "15minute": 200, "day": 2000}   # Kite's longest span per request
GAP = 0.35                # seconds between historical requests: Kite's historical API takes 3 a second
QUOTE_GAP = 1.05          # seconds between quote requests: Kite's quote API takes 1 a second
QUOTE_BATCH = 200         # instruments a quote request (Kite takes up to 500; a shorter URL is safer)
EPOCH = datetime.datetime(1970, 1, 1)
_LAST = {}                # endpoint kind -> when it was last asked (time.monotonic)


class KiteDataError(Exception):
    pass


class KiteNoAnswer(KiteDataError):
    """Kite could not be reached at all (no network, a name that does not resolve, a timeout): not Kite saying no."""


def source(path=CONFIG):
    """"kite" or "yahoo": TRADER_DATA_SOURCE, else "data_source" in trader/config.json, else "yahoo"."""
    env = os.environ.get("TRADER_DATA_SOURCE")
    if env:
        return env.strip().lower()
    try:
        with open(path, encoding="utf-8") as fh:
            return str(json.load(fh).get("data_source") or "yahoo").strip().lower()
    except (OSError, ValueError, AttributeError):
        return "yahoo"


def source_name(path=CONFIG):
    """"Kite" or "Yahoo", for what the tools print: the feed the charts are asked of."""
    return "Kite" if source(path) == "kite" else "Yahoo"


def session(path=SESSION):
    """(api_key, access_token) from the environment or the day's session file."""
    key, token = os.environ.get("KITE_API_KEY"), os.environ.get("KITE_ACCESS_TOKEN")
    if key and token:
        return key, token
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        doc = {}
    if isinstance(doc, dict) and doc.get("api_key") and doc.get("access_token"):
        return doc["api_key"], doc["access_token"]
    raise KiteDataError("no Kite session (kite_setup.py, or KITE_API_KEY and KITE_ACCESS_TOKEN)")


def _shared_dir(path=SESSION):
    """Where every process using this Kite login paces itself, so that together they keep under Kite's limits
    (they are per login, and several trading folders share one): KITE_PACE_DIR, else the folder the session file
    really lives in (another trading folder links to ~/trading's). None without a session file (the tests, a
    login from the environment): then each process paces only itself."""
    env = os.environ.get("KITE_PACE_DIR")
    if env:
        return env
    return os.path.dirname(os.path.realpath(path)) if os.path.isfile(path) else None


def _pace_shared(fname, gap, sleep):
    """Wait until gap seconds after the last request any process made through fname, then mark this one. The
    lock is held while waiting, so processes queue rather than all going at once."""
    import fcntl
    with open(fname, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.seek(0)
        try:
            last = float(fh.read().strip() or 0)
        except ValueError:
            last = 0.0
        wait = gap - (time.time() - last)
        if 0 < wait <= gap:
            sleep(wait)
        fh.seek(0)
        fh.truncate()
        fh.write("%.6f" % time.time())
        fh.flush()


def _pace(path, sleep=time.sleep, clock=time.monotonic, shared=None):
    """Kite's rate limits are per endpoint: the quote API takes 1 request a second, the rest 3 or more. Across
    processes when they share a login (_shared_dir), else within this one."""
    kind, gap = ("quote", QUOTE_GAP) if path.startswith("/quote") else ("other", GAP)
    d = _shared_dir() if shared is None else shared
    if d:
        try:
            return _pace_shared(os.path.join(d, ".kite-pace-%s" % kind), gap, sleep)
        except (ImportError, OSError):
            pass                                   # no file locks here: pace this process alone
    if kind in _LAST:
        wait = gap - (clock() - _LAST[kind])
        if wait > 0:
            sleep(wait)
    _LAST[kind] = clock()


def _http(path, auth, timeout=20):
    """One GET to Kite, paced, as text. A 429 (too many requests) is tried once more after a second."""
    for attempt in (0, 1):
        _pace(path)
        req = urllib.request.Request(BASE + path, headers={"X-Kite-Version": "3", "User-Agent": "day-trader-data",
                                                           "Authorization": "token %s:%s" % auth})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt == 0:
                time.sleep(1.0)
                continue
            try:
                msg = json.loads(e.read().decode("utf-8")).get("message")
            except (ValueError, AttributeError):
                msg = None
            raise KiteDataError("Kite answered HTTP %d%s" % (e.code, (": " + msg) if msg else ""))
        except (urllib.error.URLError, OSError) as e:
            raise KiteNoAnswer("no answer from Kite: %s" % (getattr(e, "reason", e),))
    raise KiteDataError("Kite kept answering 429 (too many requests)")


def _json(path, auth, get=None):
    text = (get or _http)(path, auth)
    try:
        doc = json.loads(text)
    except ValueError:
        raise KiteDataError("Kite sent something that is not JSON for %s" % path.split("?")[0])
    if doc.get("status") != "success":
        raise KiteDataError("Kite said no: %s" % (doc.get("message") or doc.get("error_type") or "?"))
    return doc.get("data")


# ---------------------------------------------------------------- instruments: symbol -> instrument token

def parse_tokens(text):
    """Kite's NSE instrument list (CSV) -> {SYM.NS: token} for stocks and ETFs, and {"^NSEI": token, ...} for the
    indices the pack reads."""
    by_name = {v: k for k, v in INDICES.items()}
    out = {}
    for row in csv.DictReader(text.splitlines()):
        if (row.get("exchange") or "NSE") != "NSE":
            continue
        try:
            tok = int(row.get("instrument_token") or 0)
        except ValueError:
            continue
        sym = str(row.get("tradingsymbol") or "").strip().upper()
        if not tok or not sym:
            continue
        seg = row.get("segment") or ""
        if seg == "INDICES" and sym in by_name:
            out[by_name[sym]] = tok
        elif seg == "NSE" and (row.get("instrument_type") or "") == "EQ":
            out[sym + ".NS"] = tok
    return out


def tokens(today, auth, path=INSTRUMENTS, get=None):
    """{symbol: instrument token}: trader/state/instruments.json when it was read today, else Kite's list (saved)."""
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
        if doc.get("date") == today and doc.get("tokens"):
            return {k: int(v) for k, v in doc["tokens"].items()}
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    got = parse_tokens((get or _http)("/instruments/NSE", auth))
    if not got:
        raise KiteDataError("Kite's NSE instrument list had no stocks in it")
    tradercore.write_json(path, {"date": today, "source": "Kite instruments, NSE", "tokens": got}, indent=None)
    return got


# ---------------------------------------------------------------- candles and the last trade, in Yahoo's shape

def span_days(rng):
    """Yahoo's range ("5d", "60d", "6mo", "1y", "10y") -> calendar days to ask Kite for. A range of trading days
    is stretched by 7/5 and a few days of holidays, so "5d" still holds five sessions over a long weekend."""
    m = re.match(r"^(\d+)(d|mo|y)$", str(rng).strip().lower())
    if not m:
        raise KiteDataError("a range Kite cannot be asked for: %r" % rng)
    n, unit = int(m.group(1)), m.group(2)
    if unit == "d":
        return int(math.ceil(n * 7 / 5.0)) + 4
    return n * 31 if unit == "mo" else n * 366


def candle_time(text):
    """Kite's "2026-11-05T09:15:00+0530" -> seconds since 1970 (UTC)."""
    dt = datetime.datetime.strptime(str(text), "%Y-%m-%dT%H:%M:%S%z")
    return int(((dt - dt.utcoffset()).replace(tzinfo=None) - EPOCH).total_seconds())


def ist_seconds(text):
    """Kite's quote time "2026-11-05 10:05:23" (IST) -> seconds since 1970 (UTC), or None."""
    try:
        dt = datetime.datetime.strptime(str(text)[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return int((tradercore.ist_to_utc(dt) - EPOCH).total_seconds())


def quote_name(sym):
    """INFY.NS -> "NSE:INFY", ^NSEI -> "NSE:NIFTY 50": the name Kite's quote API takes."""
    if sym in INDICES:
        return "NSE:" + INDICES[sym]
    return "NSE:" + (sym[:-3] if sym.endswith(".NS") else sym)


def candles(token, interval, start, end, auth, get=None):
    """[[time, o, h, l, c, v], ...] from start to end (naive IST datetimes), in Kite's longest spans."""
    kint = INTERVALS[interval][0]
    out, a = [], start
    while a <= end:
        b = min(end, a + datetime.timedelta(days=MAX_DAYS[kint] - 1))
        q = urllib.parse.urlencode({"from": a.strftime("%Y-%m-%d %H:%M:%S"), "to": b.strftime("%Y-%m-%d %H:%M:%S")})
        data = _json("/instruments/historical/%d/%s?%s" % (token, kint, q), auth, get) or {}
        out += data.get("candles") or []
        a = b + datetime.timedelta(seconds=1)
    return out


def last_trade(sym, auth, get=None):
    """(last price, seconds since 1970 of the last trade) from Kite's quote, or (None, None)."""
    name = quote_name(sym)
    try:
        data = _json("/quote?" + urllib.parse.urlencode({"i": name}), auth, get) or {}
    except KiteDataError:
        return None, None
    q = data.get(name) or {}
    return q.get("last_price"), ist_seconds(q.get("last_trade_time") or q.get("timestamp") or "")


def last_trades(syms, auth=None, get=None):
    """{sym: (last price, seconds since 1970 of the last trade)} for many symbols in a few quote requests (QUOTE_BATCH
    a request, at 1 a second), for a pass over a long watchlist instead of one quote request a stock. A symbol Kite
    has no price for is left out. Raises KiteDataError (KiteNoAnswer when Kite cannot be reached)."""
    auth = auth or session()
    syms = list(dict.fromkeys(syms))
    out = {}
    for i in range(0, len(syms), QUOTE_BATCH):
        names = {quote_name(s): s for s in syms[i:i + QUOTE_BATCH]}
        data = _json("/quote?" + urllib.parse.urlencode([("i", n) for n in names]), auth, get) or {}
        for n, s in names.items():
            q = data.get(n) or {}
            if q.get("last_price"):
                out[s] = (q["last_price"], ist_seconds(q.get("last_trade_time") or q.get("timestamp") or ""))
    return out


def chart(sym, rng="60d", interval="5m", now_utc=None, auth=None, get=None, instruments=INSTRUMENTS, last=None):
    """Kite's candles for sym as Yahoo's chart JSON text ({"chart": {"result": [{"meta", "timestamp",
    "indicators": {"quote": [{open, high, low, close, volume}]}}]}}), so edge.sessions_of and the rest read it as
    they read Yahoo's. meta has the last trade's price and time (regularMarketPrice, regularMarketTime), which the
    autopilot uses to count only finished bars and to measure how far behind the data is. last: that (price,
    seconds) already read for many stocks at once (last_trades), so this chart asks for its candles only."""
    if interval not in INTERVALS:
        raise KiteDataError("an interval Kite is not asked for here: %r" % interval)
    auth = auth or session()
    now_utc = now_utc or datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    now_ist = tradercore.to_ist(now_utc)
    tok = tokens(now_ist.date().isoformat(), auth, instruments, get).get(sym)
    if not tok:
        raise KiteDataError("Kite's NSE instrument list has no %s" % sym)
    start = datetime.datetime.combine(now_ist.date() - datetime.timedelta(days=span_days(rng)), datetime.time(0, 0))
    rows = candles(tok, interval, start, now_ist.replace(microsecond=0), auth, get)
    if not rows:
        raise KiteDataError("Kite has no candles for %s" % sym)
    ts, o, h, l, c, v = [], [], [], [], [], []
    for row in rows:
        try:
            t = candle_time(row[0])
        except (ValueError, TypeError, IndexError):
            continue
        ts.append(t)
        o.append(row[1]), h.append(row[2]), l.append(row[3]), c.append(row[4])
        v.append(row[5] if len(row) > 5 else 0)
    meta = {"symbol": sym, "dataSource": "kite", "dataGranularity": interval}
    px, at = last if last is not None else last_trade(sym, auth, get)
    if px:
        meta["regularMarketPrice"] = float(px)
    if at:
        meta["regularMarketTime"] = at
    return json.dumps({"chart": {"result": [{"meta": meta, "timestamp": ts, "indicators": {
        "quote": [{"open": o, "high": h, "low": l, "close": c, "volume": v}]}}], "error": None}})
