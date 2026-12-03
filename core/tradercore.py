"""The pack's shared tables, in one place: the NSE calendar and tick sizes (core/nse.json) and each broker's charges
(core/brokers/<broker>.json). Every skill reads these files instead of keeping its own copy.

Where the files are found, in order:
  1. TRADER_CORE (an environment variable naming a folder), for tests and unusual installs;
  2. the folder this file is in (core/ in the repo, or a standalone skill zip built by core/package.py);
  3. ../core next to a skill folder.
Standard library only, Python 3.8 and later.
"""

import datetime
import decimal
import gzip
import hashlib
import json
import os
import re
import socket
import sys
import tempfile
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
_CACHE = {}


# ---------------------------------------------------------------- network
# A connection tries a host's addresses in the order the resolver gives, each with the request's whole timeout, and
# the resolver puts IPv6 first. On a network that hands out IPv6 addresses but carries no IPv6 traffic (this Mac's
# Wi-Fi from 2026-12-03 15:20) every request then waits out 20 to 60 seconds before IPv4 answers: a 5-minute pass
# overran, the archive hit its limit twice and the evening jobs ran for hours. Every tool imports this module, so it
# puts IPv4 first for the whole process (IPv6 is still tried when IPv4 fails); kitedata, Yahoo, the news and kiteapi
# all connect through socket.create_connection, which looks the name up through socket.getaddrinfo.
_GETADDRINFO = socket.getaddrinfo


def _ipv4_first(*args, **kwargs):
    """socket.getaddrinfo with the IPv4 addresses ahead of the IPv6 ones, each group in the resolver's order."""
    return sorted(_GETADDRINFO(*args, **kwargs), key=lambda info: info[0] != socket.AF_INET)


socket.getaddrinfo = _ipv4_first


def _folders():
    env = os.environ.get("TRADER_CORE")
    out = [env] if env else []
    out += [HERE, os.path.join(os.path.dirname(HERE), "core")]
    return out


def use(*skills):
    """Put sibling skill folders on the import path, right after this script's own folder, for a tool that imports
    another skill's module (trader-broker's autopilot reads trader-risk's check). The one place a tool adds a skill
    folder to sys.path; a folder that is not there (a standalone skill zip) is skipped and the import then says so."""
    code = os.path.dirname(HERE)   # core/ in the repo, or the skill folder of a standalone zip: its parent
    for skill in skills:
        p = os.path.join(code, skill)
        if os.path.isdir(p) and p not in sys.path:
            sys.path.insert(1, p)


def _read(rel):
    if rel in _CACHE:
        return _CACHE[rel]
    for base in _folders():
        path = os.path.join(base, rel)
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                _CACHE[rel] = json.load(fh)
            return _CACHE[rel]
    raise FileNotFoundError("the pack's shared table %s is missing (looked in %s): reinstall the plugin, or keep the "
                            "core folder next to the skill folders" % (rel, ", ".join(_folders())))


# ---------------------------------------------------------------- time
# Inside the pack a moment is a naive UTC datetime; India's wall clock (IST, UTC+5:30, no daylight saving) is what
# people read and type. Each tool's parse_now (its --now) reads its own formats and raises its own error, then
# comes here.

IST_SECONDS = 19800        # 5:30, for times kept as seconds since 1970


def ist_offset(utc):
    """Hours from UTC for India: always +5.5 (IST, UTC+5:30, has no daylight saving)."""
    return 5.5


def to_ist(utc):
    """Naive (or aware) UTC -> naive India wall-clock time."""
    if utc.tzinfo is not None:
        utc = utc.astimezone(datetime.timezone.utc)
    return utc.replace(tzinfo=None) + datetime.timedelta(hours=ist_offset(utc))


def ist_to_utc(local):
    """Naive India wall-clock time -> naive UTC."""
    return local - datetime.timedelta(hours=ist_offset(local))


def utc_now():
    """Now, naive UTC, to the microsecond."""
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


EPOCH = datetime.datetime(1970, 1, 1)


def utc_of(ts):
    """Unix seconds -> naive UTC, without the machine's time zone."""
    return EPOCH + datetime.timedelta(seconds=int(ts))


def parse_now(text, error=ValueError, loose=False):
    """A tool's --now -> naive UTC; none is now, to the second. A time without an offset is IST, and Z or an offset
    makes it absolute. loose (trader-entry, trader-exit) also takes a trailing " IST" and a bare 10:15 for today.
    error is the tool's own exception, raised on a time it cannot read."""
    if not text:
        return utc_now().replace(microsecond=0)
    t = text.strip()
    if loose:
        if t.upper().endswith(" IST"):
            t = t[:-4].strip()
        if re.match(r"^\d{1,2}:\d{2}$", t):
            t = "%s %s" % (to_ist(utc_now()).date().isoformat(), t.zfill(5))
    t = t.replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise error('--now wants an IST time like "2026-11-05 09:40" (or ...Z for UTC)' if loose else
                    '--now wants a time like "2026-11-05 09:40" (IST) or ...Z (UTC)')
    if dt.tzinfo is None:
        return ist_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def ampm(t):
    """09:40 -> "9:40 AM"."""
    h = t.hour % 12 or 12
    return "%d:%02d %s" % (h, t.minute, "AM" if t.hour < 12 else "PM")


def ist_of_epoch(seconds):
    """Seconds since 1970 (UTC, as Yahoo's and Kite's bars carry them) -> naive India wall-clock time."""
    return to_ist(datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=seconds))


def ist_now():
    """Now on India's wall clock (naive)."""
    return to_ist(utc_now())


def ist_today():
    """Today's date in India, 'YYYY-MM-DD'."""
    return ist_now().date().isoformat()


def parse_utc(text):
    """An ISO time (an offset or Z, or naive taken as UTC) -> naive UTC, or None when it is missing or unreadable."""
    if not text:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(text).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = (dt - dt.utcoffset()).replace(tzinfo=None)
    return dt


def nse():
    """The NSE calendar: holidays, calendar_years, early_close, special_sessions, ticks, top_tick."""
    return _read("nse.json")


def holidays():
    return dict(nse()["holidays"])


def calendar_years():
    return tuple(nse()["calendar_years"])


def early_close():
    return dict(nse()["early_close"])


def special_sessions():
    return dict(nse()["special_sessions"])


OPEN = datetime.time(9, 15)       # the NSE equity session, India time
CLOSE = datetime.time(15, 30)
EARLY = datetime.time(13, 0)      # the close on an early-close day (NSE has none scheduled)


def trading_day(d):
    """(is_trading_day, reason). Weekends and the NSE holiday list."""
    if d.weekday() >= 5:
        return False, "weekend"
    name = holidays().get(d.isoformat())
    if name:
        return False, "NSE holiday: " + name
    return True, ""


def session(d):
    """(open_time, close_time) in India time, or None if closed all day."""
    ok, _ = trading_day(d)
    if not ok:
        return None
    return OPEN, (EARLY if d.isoformat() in early_close() else CLOSE)


def next_trading_day(d):
    """The first trading day after d (within two weeks), or None."""
    for i in range(1, 15):
        n = d + datetime.timedelta(days=i)
        if trading_day(n)[0]:
            return n
    return None


def ticks(kind=float):
    """((price below, tick), ...) and the tick above the last band, as floats or, with kind=Decimal, Decimals."""
    n = nse()
    return tuple((kind(str(a)), kind(t)) for a, t in n["ticks"]), kind(n["top_tick"])


def broker(name="zerodha"):
    """A broker's charges table: {"name", "source", "read", "charges": {...}}."""
    safe = "".join(ch for ch in str(name).lower() if ch.isalnum() or ch in "-_")
    return _read(os.path.join("brokers", safe + ".json"))


def charges(name="zerodha"):
    return dict(broker(name)["charges"])


# ---------------------------------------------------------------- money
# Money is worked in whole paise (ints) and decimals, never in binary floats: round(2.675, 2) is 2.67 and 0.03 % of
# Rs 50 (exactly 0.015) rounds to 0.01 as a float. A half paisa goes up (away from zero), as written on paper.
# Files keep rupees as JSON numbers with two decimals (rupees() prints as "7337.25"), so nothing that reads them
# changes; only the arithmetic between a read and a write is exact.

_PAISA = decimal.Decimal("0.01")


def dec(x):
    """A number as the decimal it was written as: a float by its shortest repr (2.675 -> Decimal('2.675'), not the
    binary 2.67499...), a string or int as is. None is 0. A bool is refused: it is never money."""
    if isinstance(x, bool):
        raise TypeError("a bool is not an amount of money")
    if x is None:
        return decimal.Decimal(0)
    if isinstance(x, decimal.Decimal):
        return x
    if isinstance(x, float):
        return decimal.Decimal(repr(x))
    return decimal.Decimal(str(x).strip().replace(",", ""))


def _to_paise(d):
    return int(d.quantize(_PAISA, rounding=decimal.ROUND_HALF_UP) * 100)


def paise(x):
    """Rupees (float, int, str or Decimal) -> whole paise, a half paisa away from zero."""
    return _to_paise(dec(x))


def rupees(p):
    """Whole paise -> rupees as a float that prints with at most two decimals (733725 -> 7337.25)."""
    return int(p) / 100.0


def value_paise(qty, price):
    """qty shares at price, in whole paise (3 x 271.4 is 814.20, not the binary 814.1999...)."""
    return _to_paise(dec(qty) * dec(price))


def money_sum(amounts):
    """The exact sum of rupee amounts, as rupees."""
    return rupees(sum(paise(a) for a in amounts))


_CHARGE_KEYS = ("brokerage", "stt", "exchange", "sebi", "stamp", "gst")


def order_charges(side, value, rates=None, name="zerodha"):
    """Charges on one executed intraday order of this value (rupees), each to the paisa: brokerage (a percent, capped
    per order), STT on a sale, exchange and SEBI fees, stamp duty on a buy, and GST on brokerage and fees. rates
    overrides the broker's table key by key ("charges" in trader/config.json). The one copy: every skill calls this.
    Worked in decimals, each charge rounded half up to the paisa and the total the exact sum of the parts."""
    r = charges(name)
    r.update(rates or {})
    v = dec(value)
    if v <= 0:
        return dict({k: 0.0 for k in _CHARGE_KEYS}, total=0.0)
    hundred = decimal.Decimal(100)
    p = {"brokerage": min(_to_paise(v * dec(r["brokerage_pct"]) / hundred), paise(r["brokerage_max"])),
         "stt": _to_paise(v * dec(r["stt_sell_pct"]) / hundred) if side == "sell" else 0,
         "exchange": _to_paise(v * dec(r["exchange_pct"]) / hundred),
         "sebi": _to_paise(v * dec(r["sebi_per_crore"]) / decimal.Decimal(10000000)),
         "stamp": _to_paise(v * dec(r["stamp_buy_pct"]) / hundred) if side == "buy" else 0}
    p["gst"] = _to_paise(decimal.Decimal(p["brokerage"] + p["exchange"] + p["sebi"]) / hundred
                         * dec(r["gst_pct"]) / hundred)
    out = {k: rupees(p[k]) for k in _CHARGE_KEYS}
    out["total"] = rupees(sum(p[k] for k in _CHARGE_KEYS))
    return out


def round_trip(qty, buy_price, sell_price, rates=None):
    """Charges for buying qty at buy_price and selling them at sell_price (a short reverses the sides)."""
    return round(order_charges("buy", qty * buy_price, rates)["total"]
                 + order_charges("sell", qty * sell_price, rates)["total"], 2)


def since_opened(state, opened):
    """The broker log with only the fills from the day the account was opened on ("account_opened" in the config,
    an ISO date) for the loss limits and the drawdown: fills before it belong to an earlier account (2026-12-04: the
    Nifty 50 paper account went from Rs 15,000 to Rs 5,000, and the old account's losses would have counted
    against the new one's weekly limit and its peak). The log itself is never filtered: only what is counted."""
    if not opened or not state:
        return state
    opened = str(opened)
    keep = [r for r in state.get("orders", []) if r.get("status") != "filled"
            or str(r.get("date") or str(r.get("at", ""))[:10]) >= opened]
    return dict(state, orders=keep)


def drawdown(state, start_equity, rates=None):
    """(peak, equity, percent under the peak) from every round trip closed so far, in order, after charges,
    starting from start_equity (the budget). Each day's fills per symbol are paired back to flat."""
    if not start_equity:
        return None
    per, eq = {}, float(start_equity)
    peak = eq
    rows = sorted((r for r in (state or {}).get("orders", []) if r.get("status") == "filled"),
                  key=lambda r: (str(r.get("date") or str(r.get("at", ""))[:10]), str(r.get("at", ""))))
    for r in rows:
        key = (str(r.get("date") or str(r.get("at", ""))[:10]), str(r.get("symbol", "")).upper())
        x = per.setdefault(key, {"pos": 0.0, "cash": 0.0})
        q, px, side = as_float(r.get("qty")) or 0, as_float(r.get("price")) or 0, r.get("side")
        x["cash"] += (-1 if side == "buy" else 1) * q * px - order_charges(side, q * px, rates)["total"]
        x["pos"] += q if side == "buy" else -q
        if abs(x["pos"]) < 1e-9:
            eq += x["cash"]
            peak = max(peak, eq)
            per[key] = {"pos": 0.0, "cash": 0.0}
    return round(peak, 2), round(eq, 2), round(100.0 * (peak - eq) / peak, 2) if peak > 0 else 0.0


# ---------------------------------------------------------------- numbers and words

def as_float(x):
    """A number, or None for anything that is not one."""
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def plain_number(x):
    """12.0 -> "12", 12.5 -> "12.50"."""
    x = float(x)
    return str(int(x)) if x == int(x) else "%.2f" % x


def indian_commas(text):
    """"1234567.89" or "1,234,567.89" -> "12,34,567.89" (Indian lakh and crore grouping)."""
    s = str(text).replace(",", "")
    sign = "-" if s.startswith("-") else ""
    whole, dot, frac = s.lstrip("-").partition(".")
    if len(whole) > 3:
        head, groups = whole[:-3], [whole[-3:]]
        while head:
            groups.insert(0, head[-2:])
            head = head[:-2]
        whole = ",".join(groups)
    return sign + whole + dot + frac


def rupees_whole(x):
    """-12345.6 -> "-₹12,346": whole rupees, Indian grouping, the sign before the ₹."""
    return ("-" if x < 0 else "") + "₹" + indian_commas("%.0f" % abs(x))


# ---------------------------------------------------------------- orders
# The fields that make an order the order it is: trader-risk's PASS and trader-broker's READY name the same order
# only when these hash the same.
ORDER_FIELDS = ("symbol", "exchange", "product", "side", "qty", "notional", "type", "time_in_force",
                "limit_price", "stop_price", "trail_price", "trail_percent", "extended_hours", "client_order_id",
                "order_class", "take_profit_limit_price", "stop_loss_stop_price",
                "stop_loss_limit_price", "advanced_instructions")


def fingerprint(order):
    """The exact order, as 16 hex characters: the ORDER_FIELDS that are set, and nothing else (not the why)."""
    core = {k: order[k] for k in ORDER_FIELDS if k in order and order[k] is not None}
    blob = json.dumps(core, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def inr_keys(cfg):
    """Old configs said max_order_usd and so on: read them as the _inr keys."""
    out = dict(cfg)
    for k, v in cfg.items():
        if isinstance(k, str) and k.endswith("_usd"):
            out.setdefault(k[:-4] + "_inr", v)
            del out[k]
    return out


# ---------------------------------------------------------------- Yahoo's charts
UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0; +https://github.com/Souradeep028/day-trader-skill-india)"
YAHOO_HOSTS = ("query2", "query1")


def yahoo_ticker(sym):
    """BRK.B -> BRK-B for Yahoo; an NSE symbol like RELIANCE.NS stays as it is."""
    s = sym.upper()
    return s if s.endswith(".NS") else s.replace(".", "-")


def http_get(url, timeout=20):
    """GET a URL as text, as this pack (UA)."""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def yahoo_get(path, error, opener, sleep, backoff):
    """GET a Yahoo path: query2 first, query1 when query2 answers 429 or 5xx. An HTTP 429 gets one retry on the
    same host after backoff seconds; a 404 returns Yahoo's JSON reason (an unknown ticker) when it gives one.
    error is the tool's exception; opener(url) and sleep(seconds) are the tool's, so its tests can stand in."""
    last = "no answer"
    for host in YAHOO_HOSTS:
        url = "https://%s.finance.yahoo.com%s" % (host, path)
        for attempt in (0, 1):
            try:
                return opener(url)
            except urllib.error.HTTPError as e:
                code, body = e.code, None
                try:
                    if code == 404:     # Yahoo says why in the body: an unknown ticker
                        body = e.read().decode("utf-8", "replace")
                except Exception:
                    body = None
                finally:
                    e.close()
                if code == 404:
                    if body:
                        return body
                    raise error("Yahoo has no chart at %s (HTTP 404)" % url.split("?")[0])
                last = "HTTP %d" % code
                if code == 429 and attempt == 0:
                    sleep(backoff)
                    continue
                if code == 429 or code >= 500:
                    break
                raise error("Yahoo answered HTTP %d for %s" % (code, url.split("?")[0]))
            except urllib.error.URLError as e:
                last = "could not connect: %s" % (e.reason,)
                break
            except OSError as e:
                last = "network error: %s" % (e,)
                break
    raise error("Yahoo did not answer (%s on query2 and query1): wait a minute and try again" % last)


def observed_tick(prices, min_count=12):
    """The NSE tick a stock is really trading at, from its own prices: the largest tick every price is
    a multiple of. NSE sets each stock's tick in a monthly review, so a stock that just crossed 1,000 or
    5,000 can keep its old, smaller tick for weeks. None with too few prices to tell."""
    vals = [int(round(float(p) * 100)) for p in prices if p]
    if len(vals) < min_count:
        return None
    for t in (500, 100, 50, 10, 5):
        if all(v % t == 0 for v in vals):
            return t / 100.0
    return 0.01


# ---------------------------------------------------------------- files
# A file another tool decides from (the day's limits, the stop and target plan, events, the stop switch, ...) is
# written whole or not at all: to a temporary file of its own in the same folder (two writers never share one),
# flushed to the disk, renamed over the old file, and the folder flushed, so a crash or a power cut leaves the old
# file or the new one, never half of one.

def fsync_dir(d):
    try:
        fd = os.open(d or ".", os.O_RDONLY)
    except OSError:
        return                                   # Windows cannot open a folder: the rename is all it gets
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def write_text(path, text):
    """The whole file, durably (see above)."""
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", suffix=".tmp", dir=d or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            if os.path.exists(path):
                os.chmod(tmp, os.stat(path).st_mode & 0o777)   # keep a private file private
            else:
                mask = os.umask(0)                            # a new file: as open() would make it, not mkstemp's 0600
                os.umask(mask)
                os.chmod(tmp, 0o666 & ~mask)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    fsync_dir(d)


def sweep_temps(folder, older_than=600, now=None):
    """Remove the temporary files a write killed before its rename left behind in folder (write_text's
    .NAME.XXXX.tmp, and an older NAME.tmp), once they are older_than seconds: a live write takes milliseconds, so
    one that old is dead. Returns the names removed. Never raises."""
    import time
    now = time.time() if now is None else now
    gone = []
    try:
        names = os.listdir(folder or ".")
    except OSError:
        return gone
    for name in names:
        if not name.endswith(".tmp"):
            continue
        path = os.path.join(folder or ".", name)
        try:
            if os.path.isfile(path) and now - os.path.getmtime(path) >= older_than:
                os.remove(path)
                gone.append(name)
        except OSError:
            pass
    return sorted(gone)


def read_text(path):
    """A text file, gzipped (.gz) or not."""
    if path.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return fh.read()
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def read_json(path, what, error=ValueError, required=True):
    """A JSON file, or None when it is missing and not required. error is the tool's exception, raised with the
    file's name for a missing required file or one that is not JSON."""
    if not path or not os.path.exists(path):
        if required:
            raise error("no %s at %s" % (what, path))
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except json.JSONDecodeError as e:
        raise error("%s is not valid JSON: %s" % (path, e))


def read_json_or_none(path):
    """A JSON file, or None when it is missing or not JSON (for reports that carry on without it)."""
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def write_json(path, doc, indent=2):
    """A JSON document, durably. It is serialized before anything touches the disk, so a document that cannot be
    written leaves the old file as it was."""
    write_text(path, json.dumps(doc, indent=indent) + "\n")


def slipped_stop(stop, long, bp):
    """Where an SL-M stop is assumed to fill: bp basis points past its trigger (stop_slippage_bp), to the paisa,
    away from the entry. 0 bp is the trigger itself."""
    bp = float(bp or 0)
    if bp <= 0:
        return stop
    cents = stop * 100.0 * (1 - bp / 1e4) if long else stop * 100.0 * (1 + bp / 1e4)
    import math
    return (math.floor(cents + 1e-6) if long else math.ceil(cents - 1e-6)) / 100.0


def tick_of_price(price, kind=float):
    """The NSE tick for this price by the table. NSE sets a stock's tick each month from the LAST month-end close
    (CMTR/67133), not today's price, so near a band edge this can be the wrong one: see safe_tick and kite_ticks."""
    table, top = ticks(kind)
    for below, size in table:
        if price < below:
            return size
    return top


def safe_tick(price, kind=float):
    """A tick every price on which is valid whichever side of a band edge last month's close was: the tick of the
    band ABOVE this price's (each band's tick is a multiple of the one below it). For an order that must not be
    rejected when the stock's real tick (Kite's instrument list) is not known."""
    table, top = ticks(kind)
    sizes = [size for _, size in table] + [top]
    for i, (below, _) in enumerate(table):
        if price < below:
            return sizes[i + 1]
    return top


def on_tick(x, tick):
    """Is this price a whole number of ticks?"""
    x, tick = float(x), float(tick)
    return tick > 0 and abs(round(x / tick) * tick - x) < 1e-6


TICKS_FILE = os.path.join("trader", "state", "ticks.json")


def kite_ticks(path=TICKS_FILE, today=None):
    """{SYM.NS: tick} from Kite's instrument list (trader/state/ticks.json, which the live guardian writes when it
    starts), or None when there is none for this month: NSE revises ticks from each month's first trading day,
    so a list read earlier in the same month still holds. today: "YYYY-MM-DD" (default: no month check)."""
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("ticks"), dict):
        return None
    if today and str(doc.get("date", ""))[:7] != str(today)[:7]:
        return None
    try:
        return {str(k): float(v) for k, v in doc["ticks"].items()}
    except (TypeError, ValueError):
        return None


def public_ip(url=None, timeout=5):
    """This machine's public IP address, as a plain-text lookup service sees it (PUBLIC_IP_URL, default
    api.ipify.org), or None. Kite takes API orders only from the static IP registered with the app."""
    import urllib.request
    url = url or os.environ.get("PUBLIC_IP_URL") or "https://api.ipify.org"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "day-trader"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            text = r.read(100).decode("ascii", "replace").strip()
    except Exception:  # noqa: BLE001  (no answer is an answer: unknown)
        return None
    return text if text and len(text) < 64 and all(ch in "0123456789abcdefABCDEF.:" for ch in text) else None


def static_ips(cfg):
    """The static IPs registered with the Kite app ("kite_static_ip" in trader/config.json: one or a list)."""
    v = (cfg or {}).get("kite_static_ip")
    if not v:
        return []
    return [str(x).strip() for x in (v if isinstance(v, (list, tuple)) else [v]) if str(x).strip()]


def charges_read(name="zerodha"):
    return broker(name)["read"]


def brokers():
    for base in _folders():
        folder = os.path.join(base, "brokers")
        if os.path.isdir(folder):
            return sorted(f[:-5] for f in os.listdir(folder) if f.endswith(".json"))
    return []
