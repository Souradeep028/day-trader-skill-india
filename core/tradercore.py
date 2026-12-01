"""The pack's shared tables, in one place: the NSE calendar and tick sizes (core/nse.json) and each broker's charges
(core/brokers/<broker>.json). Every skill reads these files instead of keeping its own copy.

Where the files are found, in order:
  1. TRADER_CORE (an environment variable naming a folder), for tests and unusual installs;
  2. the folder this file is in (core/ in the repo, or a standalone skill zip built by core/package.py);
  3. ../core next to a skill folder.
Standard library only, Python 3.8 and later.
"""

import datetime
import json
import os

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


def order_charges(side, value, rates=None, name="zerodha"):
    """Charges on one executed intraday order of this value (rupees), each to the paisa: brokerage (a percent, capped
    per order), STT on a sale, exchange and SEBI fees, stamp duty on a buy, and GST on brokerage and fees. rates
    overrides the broker's table key by key ("charges" in trader/config.json). The one copy: every skill calls this."""
    r = charges(name)
    r.update(rates or {})
    v = float(value)
    if v <= 0:
        return {"brokerage": 0.0, "stt": 0.0, "exchange": 0.0, "sebi": 0.0, "stamp": 0.0, "gst": 0.0, "total": 0.0}
    out = {"brokerage": round(min(v * r["brokerage_pct"] / 100.0, r["brokerage_max"]), 2),
           "stt": round(v * r["stt_sell_pct"] / 100.0, 2) if side == "sell" else 0.0,
           "exchange": round(v * r["exchange_pct"] / 100.0, 2),
           "sebi": round(v * r["sebi_per_crore"] / 1e7, 2),
           "stamp": round(v * r["stamp_buy_pct"] / 100.0, 2) if side == "buy" else 0.0}
    out["gst"] = round((out["brokerage"] + out["exchange"] + out["sebi"]) * r["gst_pct"] / 100.0, 2)
    out["total"] = round(sum(out.values()), 2)
    return out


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
