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
import json
import os
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
_CACHE = {}


def _folders():
    env = os.environ.get("TRADER_CORE")
    out = [env] if env else []
    out += [HERE, os.path.join(os.path.dirname(HERE), "core")]
    return out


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
