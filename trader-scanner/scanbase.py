"""The scanner's clock, its chart readers and the stock universe: the pure parts, no network.

parse_now and parse_hhmm read --now and --at; ts_to_ist, clock_label and day_label put bars in India time;
parse_chart and parse_spark read Yahoo's chart and spark answers (load_offline the saved ones); build_universe
reads NSE's EQUITY_L and sec_list files into the symbols to scan. ScanError is the scanner's refusal."""

import csv
import datetime
import gzip
import io
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import tradercore  # noqa: E402


NSE_FILES = ("EQUITY_L.csv", "sec_list.csv")
BAR_MIN = 5
MIN_DAILY_BARS = 30
OPEN = datetime.time(9, 15)
CLOSE = datetime.time(15, 30)


class ScanError(Exception):
    pass


# ---------------------------------------------------------------- time

# the time helpers: core/tradercore.py has the one copy
ist_offset, to_ist, ist_to_utc = tradercore.ist_offset, tradercore.to_ist, tradercore.ist_to_utc


def ts_to_ist(ts):
    """Unix seconds -> naive IST time. Never uses the machine's time zone."""
    return to_ist(datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=int(ts)))


def parse_now(text):
    """--now -> naive UTC (core/tradercore.py's parse_now, raising this tool's error)."""
    return tradercore.parse_now(text, ScanError)


def parse_hhmm(text, flag="--at"):
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", text or "")
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ScanError("%s wants an IST time like 10:15" % flag)
    return datetime.time(int(m.group(1)), int(m.group(2)))


def clock_label(t):
    """datetime or time -> '10:15 AM'."""
    h = t.hour % 12 or 12
    return "%d:%02d %s" % (h, t.minute, "AM" if t.hour < 12 else "PM")


def day_label(d):
    return "%s %s" % (d.strftime("%a"), d.isoformat())


def from_yahoo(sym):
    """Yahoo's name back to ours: an NSE symbol (BAJAJ-AUTO.NS, M&M.NS) stays as it is."""
    s = str(sym).upper()
    return s if s.endswith(".NS") else s.replace("-", ".")


# ---------------------------------------------------------------- parsing

def series_from_result(res):
    """A Yahoo chart result (v8 or one spark response) -> plain lists."""
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
    t = res.get("timestamp") or []
    n = len(t)

    def col(k):
        v = q.get(k)
        return list(v) + [None] * (n - len(v)) if isinstance(v, list) else None
    return {"t": list(t), "c": col("close") or [None] * n, "o": col("open"), "h": col("high"),
            "l": col("low"), "v": col("volume"), "meta": res.get("meta") or {}}


def parse_spark(text_or_doc, wanted=None):
    """Spark JSON -> {SYM: series}. Symbols Yahoo does not know are simply missing
    from the answer. `wanted` maps Yahoo symbols back to ours (BRK-B -> BRK.B)."""
    doc = json.loads(text_or_doc) if isinstance(text_or_doc, str) else text_or_doc
    sp = (doc or {}).get("spark") if isinstance(doc, dict) else None
    if not isinstance(sp, dict):
        raise ScanError("Yahoo's spark answer is not the shape this tool knows")
    err = sp.get("error")
    out = {}
    for item in sp.get("result") or []:
        resp = item.get("response") or []
        if not resp:
            continue
        ysym = item.get("symbol") or (resp[0].get("meta") or {}).get("symbol") or ""
        sym = (wanted or {}).get(ysym.upper(), from_yahoo(ysym))
        out[sym] = series_from_result(resp[0])
    if err and not out:
        raise ScanError("Yahoo spark: %s" % (err.get("description") or err.get("code") or err))
    return out


def parse_chart(text_or_doc, sym=""):
    """v8 chart JSON -> series. Raises ScanError for Yahoo's 'no data' answers."""
    try:
        doc = json.loads(text_or_doc) if isinstance(text_or_doc, str) else text_or_doc
        chart = doc["chart"]
    except (ValueError, KeyError, TypeError):
        raise ScanError("Yahoo returned something unexpected for %s" % sym)
    res = chart.get("result")
    if not res:
        err = chart.get("error") or {}
        raise ScanError("no data for %s: %s" % (sym, err.get("description", "unknown ticker")))
    return series_from_result(res[0])


def _read_maybe_gz(path):
    if path.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return fh.read()
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _stem(name):
    for ext in (".json.gz", ".json"):
        if name.endswith(ext):
            return name[:-len(ext)]
    return name


def _absorb(doc, name_hint, data, errors):
    """One parsed offline JSON doc -> data / errors."""
    if isinstance(doc, dict) and "spark" in doc:
        data.update(parse_spark(doc))
    elif isinstance(doc, dict) and "chart" in doc:
        sym = name_hint
        if not sym:
            try:
                sym = (doc["chart"].get("result") or [{}])[0]["meta"]["symbol"]
            except (AttributeError, KeyError, TypeError, IndexError):
                raise ScanError("an offline v8 chart without a symbol: name the file <TICKER>.json")
        sym = from_yahoo(sym)
        try:
            data[sym] = parse_chart(doc, sym)
        except ScanError as e:
            errors[sym] = str(e)
    elif isinstance(doc, dict):
        for k, v in doc.items():
            _absorb(v, k, data, errors)
    else:
        raise ScanError("offline file %s is not a spark answer, a v8 chart or a bundle" % name_hint)


def load_offline(path):
    """A folder of <T>.json(.gz) files or one file -> ({SYM: series}, {SYM: error})."""
    data, errors = {}, {}
    if os.path.isdir(path):
        names = sorted(f for f in os.listdir(path) if f.endswith((".json", ".json.gz")))
        if not names:
            raise ScanError("no .json files in %s" % path)
        for f in names:
            try:
                doc = json.loads(_read_maybe_gz(os.path.join(path, f)))
            except ValueError as e:
                raise ScanError("%s is not valid JSON: %s" % (f, e))
            if isinstance(doc, dict) and ("chart" in doc or "spark" in doc):
                _absorb(doc, "" if "spark" in doc else _stem(f), data, errors)
            else:
                _absorb(doc, "", data, errors)
    elif os.path.isfile(path):
        try:
            doc = json.loads(_read_maybe_gz(path))
        except ValueError as e:
            raise ScanError("%s is not valid JSON: %s" % (path, e))
        _absorb(doc, "", data, errors)
    else:
        raise ScanError("no offline file or folder at %s" % path)
    return data, errors


# ---------------------------------------------------------------- universe

SERIES_IN = ("EQ",)   # BE and BZ are trade-for-trade: delivery only, no intraday
SERIES_WORDS = {"BE": "trade-for-trade (BE, delivery only)", "BZ": "trade-for-trade (BZ, delivery only)",
                "SM": "SME board", "ST": "SME board", "IV": "InvIT", "RR": "REIT"}
NSE_SYMBOL = re.compile(r"^[A-Z0-9&\-]{1,20}$")


def parse_csv(text, what):
    """NSE archive CSV -> rows as dicts with trimmed keys and values."""
    rows = list(csv.reader(io.StringIO(text.replace("\r", "").lstrip("\ufeff"))))
    if not rows:
        raise ScanError("%s is empty" % what)
    hdr = [h.strip().upper() for h in rows[0]]
    return [dict(zip(hdr, [c.strip() for c in r])) for r in rows[1:] if any(c.strip() for c in r)]


def build_universe(texts):
    """{"EQUITY_L.csv": text, "sec_list.csv": text} -> (kept [(SYM.NS, name)], counts, bands).

    kept: every EQ-series stock in NSE's equity list. bands: {SYM.NS: 2 | 5 | 10 | 20 | None}
    from NSE's price band list, None for "No Band" (F&O stocks: a dynamic band instead)."""
    for f in NSE_FILES:
        if f not in texts:
            raise ScanError("missing %s" % f)
    eq = parse_csv(texts["EQUITY_L.csv"], "EQUITY_L.csv")
    if not eq or "SYMBOL" not in eq[0] or "SERIES" not in eq[0]:
        raise ScanError("EQUITY_L.csv does not look like NSE's equity list (no SYMBOL and SERIES columns)")
    kept, counts = {}, {"rows": len(eq)}
    for r in eq:
        sym, series = r.get("SYMBOL", "").upper(), r.get("SERIES", "").upper()
        if series not in SERIES_IN:
            why = SERIES_WORDS.get(series, "series %s" % (series or "blank"))
        elif not NSE_SYMBOL.match(sym):
            why = "not a plain symbol"
        else:
            why = "keep"
            kept[sym + ".NS"] = " ".join(r.get("NAME OF COMPANY", "").split())
        counts[why] = counts.get(why, 0) + 1
    bands = {}
    sl = parse_csv(texts["sec_list.csv"], "sec_list.csv")
    if sl and not {"SYMBOL", "SERIES", "BAND"} <= set(sl[0]):
        raise ScanError("sec_list.csv does not look like NSE's price band list (no Symbol, Series, Band)")
    for r in sl:
        if r.get("SERIES", "").upper() not in SERIES_IN:
            continue
        sym = r.get("SYMBOL", "").upper() + ".NS"
        band = r.get("BAND", "")
        try:
            bands[sym] = float(band)
        except ValueError:
            bands[sym] = None
    return sorted(kept.items()), counts, bands
