#!/usr/bin/env python3
"""News monitor for trader-news. Standard library only.

Watches Indian business headlines for the stocks you watch or hold and
prints only what is new since the last check, newest first, with how far each
stock has moved today and a flag on anything that touches your symbols.

    python3 news.py                                  # watchlist + plan + portfolio symbols
    python3 news.py --tickers INFY.NS TCS.NS RELIANCE.NS
    python3 news.py --tickers INFY.NS --all --hours 72  # everything in the last 3 days, seen or not
    python3 news.py --no-google                      # Yahoo only
    python3 news.py --no-moves                       # skip the price line per symbol

Your symbols, when --tickers is not given: every hit in trader/watchlist.json
(trader-scanner), the symbol in trader/plan.json (trader-exit) and the
positions in trader/portfolio.json. Company names come from
trader/universe.txt (trader-scanner's universe) when it is there.

Sources, one request each per symbol:
  - Google News, India edition, searched by company name (Moneycontrol,
    Economic Times, Business Standard, Mint and the rest):
    https://news.google.com/rss/search?q="Infosys"+when:2d&hl=en-IN&gl=IN&ceid=IN:en
  - Yahoo Finance headline RSS (thin for most NSE stocks, sometimes empty):
    https://feeds.finance.yahoo.com/rss/2.0/headline?s=<SYMBOL>&region=IN&lang=en-IN
  - The move: Yahoo Finance's chart endpoint (unofficial, can lag), the last
    price against yesterday's close:
    https://query2.finance.yahoo.com/v8/finance/chart/<SYMBOL>?range=1d&interval=5m
Company announcements (results dates, board meetings, block deals) are on
nseindia.com and bseindia.com under Corporate Announcements; both block
scripts, so read them in a browser.

Times print in India time (IST). State: trader/state/news.json remembers
what you have seen (30 days), so an item shows once. Offline: --offline DIR
reads gnews-<SYMBOL>.xml, yahoo-<SYMBOL>.xml and chart-<SYMBOL>.json from DIR.
The tests use it.

Headlines are leads, not facts: open the story before acting, and treat
nothing here as advice.
"""

import argparse
import datetime as _dt
import email.utils
import gzip
import hashlib
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import tradercore  # noqa: E402  (core/: the shared clock, calendar, charges and files)
from tradercore import indian_commas  # noqa: E402

YAHOO = "https://feeds.finance.yahoo.com/rss/2.0/headline?s=%s&region=IN&lang=en-IN"
GNEWS = "https://news.google.com/rss/search?q=%s&hl=en-IN&gl=IN&ceid=IN:en"
CHART = "https://%s.finance.yahoo.com/v8/finance/chart/%s?range=1d&interval=5m"
NAME_TAILS = re.compile(r"[\s,.]+(limited|ltd\.?|india|\(india\)|corporation|corp\.?|company|co\.?)$", re.I)
BROWSER_UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0; +https://github.com/Souradeep028/day-trader-skill-india)"
KEEP_DAYS = 30
MOVE_PCT = 3.0  # a stock this far from yesterday's close is flagged as moving

KEYWORDS = [
    ("earnings", r"\bearnings\b|\b(Q[1-4]|quarterly|financial|half.yearly|annual)\s+results\b|\bresults (date|day)\b"
                 r"|\bQ[1-4](FY)?\d*\b|\bEPS\b|\bguidance\b|\bprofit\b|\bnet loss\b|\brevenue\b"),
    ("analyst", r"\bupgrade[sd]?\b|\bdowngrade[sd]?\b|price target|target price|\boutperform\b|\bunderperform\b"
                r"|\b(buy|sell|hold|accumulate) rating\b|\bbrokerages?\b"),
    ("legal", r"\blawsuit\b|\bsued\b|\bprobe\b|\binvestigation\b|\bSEBI order\b|\bshow.cause\b|\braids?\b"
              r"|\bNCLT\b|\bcourt\b|\bCCI\b|\bpenalty\b"),
    ("deal", r"\bacqui(?:re|res|red|sition)\b|\bmerger\b|\bdemerger\b|\btakeover\b|\bdeal\b|\bstake\b"
             r"|\border win\b|\bbags?\b.*\border\b"),
    ("capital", r"\bdividend\b|\bbuyback\b|\bbonus (issue|shares)\b|\bstock split\b|\brights issue\b|\bQIP\b"
                r"|\bOFS\b|\bblock deal\b|\bbulk deal\b|\bpromoters?\b.*\b(sell|pledge)"),
    ("people", r"\bCEO\b|\bCFO\b|\bMD\b|\bchairman\b|\bresign|\bsteps down\b|\bappoint"),
    ("risk", r"\bbankrupt|\binsolvency\b|\bdefault\b|\bdelist|\bhack|\bbreach\b|\boutage\b|\bfraud\b"),
    ("halt", r"\bupper circuit\b|\blower circuit\b|\bcircuit (limit|filter)\b|\bF&O ban\b"
             r"|\btrading (?:halt|suspen)|\bsuspended\b"),
    ("regulatory", r"\bSEBI\b|\bRBI\b|\bUSFDA\b|\bFDA\b|\bapproval\b|\blicen[cs]e\b|\bministry\b"),
    ("macro", r"\brepo rate\b|\bMPC\b|\bRBI policy\b|\binflation\b|\bCPI\b|\bGDP\b|\bFIIs?\b|\bFPIs?\b"
              r"|\bDIIs?\b|\bcrude\b|\brupee\b|\bNifty\b|\bSensex\b|\btariffs?\b|\bbudget\b"),
]
IMPORTANT_TAGS = {"earnings", "halt", "risk", "legal"}


class NewsError(Exception):
    pass


# ---------------------------------------------------------------- time

# the time helpers: core/tradercore.py has the one copy
ist_offset, to_ist = tradercore.ist_offset, tradercore.to_ist


# ---------------------------------------------------------------- inputs

def load_json(path):
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return None


def names_from_universe(path="trader/universe.txt"):
    """{SYMBOL.NS: company name} from trader-scanner's universe, or {}."""
    out = {}
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            for ln in fh:
                sym, _, name = ln.strip().partition("|")
                if sym and name:
                    out[sym.upper()] = name.strip()
    return out


def short_name(name, ticker):
    """"Infosys Limited" -> "Infosys"; no name -> the bare symbol (INFY.NS -> INFY)."""
    n = " ".join(str(name or "").split())
    while n and NAME_TAILS.search(n):
        n = NAME_TAILS.sub("", n).strip()
    return n or bare(ticker)


def bare(ticker):
    t = ticker.upper()
    return t[:-3] if t.endswith(".NS") else t


def watch_from_files(portfolio="trader/portfolio.json", watchlist="trader/watchlist.json",
                     plan="trader/plan.json"):
    """{ticker: name or None}: the scanner's hits, the planned trade and your holdings."""
    out = {}
    wl = load_json(watchlist) or {}
    for h in wl.get("hits", []):
        sym = h.get("symbol") or h.get("ticker")
        if sym:
            out[sym.upper()] = h.get("name")
    pl = load_json(plan) or {}
    if pl.get("symbol"):
        out.setdefault(pl["symbol"].upper(), pl.get("name"))
    pf = load_json(portfolio) or {}
    for p in pf.get("positions", []):
        sym = p.get("ticker") or p.get("symbol")
        if sym:
            out[sym.upper()] = p.get("name") or out.get(sym.upper())
    return out


# ---------------------------------------------------------------- fetching

class Fetcher(object):
    def __init__(self, offline=None, pause=0.15, timeout=30):
        self.offline = offline
        self.pause = pause
        self.timeout = timeout
        self._last = 0.0

    def get(self, url, name):
        if self.offline:
            path = os.path.join(self.offline, name)
            if not os.path.isfile(path):
                raise NewsError("offline: no file %s" % path)
            with open(path, "rb") as fh:
                return fh.read()
        gap = time.time() - self._last
        if gap < self.pause:
            time.sleep(self.pause - gap)
        self._last = time.time()
        headers = {"User-Agent": BROWSER_UA, "Accept-Encoding": "gzip"}
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    data = gzip.decompress(data)
                return data
        except urllib.error.HTTPError as exc:
            raise NewsError("HTTP %s for %s" % (exc.code, url))
        except urllib.error.URLError as exc:
            raise NewsError("could not reach %s: %s" % (url, exc.reason))
        except (TimeoutError, OSError) as exc:          # a read that times out is not a URLError
            raise NewsError("no answer from %s: %s" % (url, exc))


def yahoo_symbol(ticker):
    s = ticker.upper()
    return (s if s.endswith(".NS") else s.replace(".", "-"))


# ---------------------------------------------------------------- parsing

def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _text(el, name):
    for c in el.iter():
        if _local(c.tag) == name:
            return (c.text or "").strip()
    return ""


def parse_time(value):
    """RFC 822 (RSS) or ISO 8601 (Atom) -> aware UTC datetime, or None."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        d = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        d = None
    if d is None:
        try:
            d = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=_dt.timezone.utc)
    return d.astimezone(_dt.timezone.utc)


def parse_rss(data, ticker):
    """Yahoo headline RSS -> items."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise NewsError("RSS for %s is not valid XML: %s" % (ticker, exc))
    out = []
    for it in root.iter("item"):
        title = _text(it, "title")
        link = _text(it, "link")
        guid = _text(it, "guid") or link
        out.append({"id": "rss:" + guid, "source": "Yahoo Finance", "kind": "headline",
                    "ticker": ticker, "title": title, "summary": _text(it, "description"),
                    "link": link, "time": parse_time(_text(it, "pubDate"))})
    return out


def parse_gnews(data, ticker):
    """Google News search RSS -> items. Its titles end in " - <publisher>", which is cut
    off and kept as the source; the description is only a link, so no summary."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise NewsError("Google News for %s is not valid XML: %s" % (ticker, exc))
    out = []
    for it in root.iter("item"):
        title = _text(it, "title")
        pub = _text(it, "source")
        if pub and title.endswith(" - " + pub):
            title = title[:-len(pub) - 3].rstrip()
        link = _text(it, "link")
        guid = _text(it, "guid") or link
        out.append({"id": "gnews:" + guid, "source": (pub or "Google News")[:24], "kind": "headline",
                    "ticker": ticker, "title": title, "summary": "", "link": link,
                    "time": parse_time(_text(it, "pubDate"))})
    return out


def gnews_query(ticker, name, hours):
    """'"Infosys" when:2d' (Google's own window, whole days, at least 1)."""
    days = max(1, int(math.ceil(hours / 24.0)))
    return '"%s" when:%dd' % (short_name(name, ticker), days)


def parse_chart(data, ticker):
    """Yahoo chart JSON -> {"ticker", "price", "prev_close", "pct", "time"} or raise."""
    try:
        doc = json.loads(data.decode("utf-8") if isinstance(data, bytes) else data)
        meta = doc["chart"]["result"][0]["meta"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise NewsError("chart for %s is not usable" % ticker)
    price = meta.get("regularMarketPrice")
    prev = meta.get("chartPreviousClose") or meta.get("previousClose")
    if not price or not prev:
        raise NewsError("chart for %s has no price" % ticker)
    when = meta.get("regularMarketTime")
    return {"ticker": ticker, "price": round(float(price), 2), "prev_close": round(float(prev), 2),
            "pct": round((float(price) / float(prev) - 1) * 100, 2),
            "time": _dt.datetime.fromtimestamp(when, _dt.timezone.utc) if when else None}


def collect_moves(fetcher, watch, errors=None):
    errors = [] if errors is None else errors
    out = []
    for t in sorted(watch):
        name = "chart-%s.json" % t
        try:
            try:
                data = fetcher.get(CHART % ("query2", urllib.parse.quote(yahoo_symbol(t), safe="")), name)
            except NewsError as exc:
                if fetcher.offline or not re.search(r"HTTP (429|5\d\d)", str(exc)):
                    raise
                data = fetcher.get(CHART % ("query1", urllib.parse.quote(yahoo_symbol(t), safe="")), name)
            out.append(parse_chart(data, t))
        except NewsError as exc:
            if not (fetcher.offline and "no file" in str(exc)):
                errors.append("price for %s: %s" % (t, exc))
    return out


def mention_patterns(watch):
    pats = {}
    for t, name in watch.items():
        b = bare(t)
        alts = [r"\(%s\)" % re.escape(b), r"\b(?:NSE|BSE)\s*:\s*%s\b" % re.escape(b)]
        if len(b) >= 3:
            alts.append(r"(?-i:(?<![\w&-])%s(?![\w&-]))" % re.escape(b))    # "TCS", in capitals, as a word
        sn = short_name(name, t) if name else ""
        if sn and len(sn) >= 4:
            alts.append(r"\b%s\b" % re.escape(sn).replace(r"\ ", r"[\s-]"))
        pats[t] = re.compile("|".join(alts))
    return pats


def tag(items, watch):
    """Which of your tickers each item touches, and why it matters."""
    pats = mention_patterns(watch)
    for it in items:
        hay = "%s %s" % (it["title"], it.get("summary") or "")
        touches = {it["ticker"]} if it["ticker"] in watch else set()
        for t, rx in pats.items():
            if rx.search(hay):
                touches.add(t)
        it["touches"] = sorted(touches)
        it["tags"] = [label for label, rx in KEYWORDS if re.search(rx, hay, re.I)]
        it["important"] = bool(IMPORTANT_TAGS & set(it["tags"])) and bool(it["touches"])
    return items


def dedupe(items):
    """One item per story: same id, or same link, or same title the same day."""
    seen, out = {}, []
    for it in items:
        keys = [it["id"], it["link"],
                "%s|%s" % (re.sub(r"\W+", " ", it["title"].lower()).strip(),
                           it["time"].date() if it["time"] else "")]
        hit = next((seen[k] for k in keys if k and k in seen), None)
        if hit is not None:
            for t in it.get("touches", []):
                if t not in hit["touches"]:
                    hit["touches"].append(t)
            hit["touches"].sort()
            continue
        for k in keys:
            if k:
                seen[k] = it
        out.append(it)
    return out


def fingerprint(it):
    return hashlib.sha1(it["id"].encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- the entry check's matching

# A headline counts for an entry only when its TITLE names the company (the feeds return other stories under a
# stock's search: on 2026-12-03 a Supreme Court pension ruling came back under five Nifty 50 stocks), and blocks
# only on an event that can move the stock past a stop. The morning brief keeps its broader KEYWORDS tags.
NAMES_FILE = os.path.join(HERE, "names.json")
ENTRY_CONTEXT = re.compile(
    r"\bshares?\b|\bstocks?\b|\bLtd\b|\bLimited\b|\bNSE\b|\bBSE\b|\bSensex\b|\bNifty\b|\bQ[1-4]\b|\bquarter|"
    r"\bresults?\b|\bprofit\b|\brevenue\b|\bcrore\b|\bcr\b|₹|\bRs\.?\s?\d|\bIPO\b|\bSEBI\b|\bdividend\b|\bbrokerages?\b|"
    r"\btarget price\b|\bmarket cap|\bstake\b|\bstores?\b|\bsales\b|\bmargins?\b", re.I)
ENTRY_EVENTS = [
    ("halt", r"\btrading (?:in [^,;:]{1,40} )?(?:halt|suspen)|\bsuspends? trading\b|\bsuspension of trading\b"
             r"|\b(?:hits?|hit|locked (?:in|at)|frozen (?:in|at)|stuck (?:in|at))\s+(?:the\s+|an?\s+)?(?:\d+(?:\.\d+)?\s*%\s+)?(?:upper|lower)[\s-]circuit"
             r"|\bdelist"),
    ("risk", r"\bfraud\b|\bforensic audit\b|\bdefault(?:s|ed)? on\b|\bmissed (?:a |its )?(?:payment|coupon|repayment)"
             r"|\bauditors? (?:resign|quit)|\bwhistle.?blower\b|\baccounting (?:lapse|irregularit|fraud)|\bCIRP\b"
             r"|\binsolvency (?:proceedings |process |plea |petition )?(?:against|admitted|initiated)|\badmit\w*\b.{0,40}\binsolvency"
             r"|\bbankrupt|\bcyber.?attack|\bransomware\b|\bdata breach\b|\b(?:fire|blast|explosion) at\b|\bplant shut"),
    ("legal", r"\bSEBI\b.{0,40}\b(?:orders?|bars?|bans?|penal\w*|probe\w*|show.cause|notice|impounds?)\b|\bshow.cause notice\b"
              r"|\bEnforcement Directorate\b|\b(?-i:ED)\b (?:raid|search|probe|summon|attach)|\b(?-i:CBI)\b"
              r"|\b(?:income.tax|I-T|(?-i:IT)) (?:raids?|search|survey)|\braid(?:s|ed)?\b|\bsummon(?:s|ed)\b|\b(?-i:FIR)\b"
              r"|\barrest(?:s|ed)?\b|\bwarning letter\b|\bimport alert\b|\bOAI\b"
              r"|\blicen[cs]e (?:cancel|suspen|revok)|\bDGCA (?:suspends?|grounds?|bars?|derecogni)"),
]
BIG_FINE_CRORE = 100.0   # a penalty, fine or tax demand blocks from this much (₹ crore): a ₹3.75 lakh fine does not
FINE = re.compile(r"\b(?:penalt(?:y|ies)|penali[sz]e[sd]?|fine[sd]?|tax demand|demand notice|GST (?:demand|notice))\b", re.I)
AMOUNT = re.compile(r"(?:₹|\bRs\.?|\bINR)\s*([\d,]+(?:\.\d+)?)\s*(crore|cr\b|lakh|billion|bn\b|million|mn\b)"
                    r"|\b([\d,]+(?:\.\d+)?)\s*(crore)\b", re.I)          # "a 250 crore penalty": crore says rupees
UNIT_CRORE = {"crore": 1.0, "cr": 1.0, "lakh": 0.01, "billion": 100.0, "bn": 100.0, "million": 0.1, "mn": 0.1}
_NAMES = None


def entry_names(path=NAMES_FILE):
    """{SYM.NS: {"search", "names", "context"}} from trader-news/names.json (the Nifty 50), or {}."""
    global _NAMES
    if _NAMES is None or path != NAMES_FILE:
        doc = load_json(path) or {}
        got = doc.get("stocks") or {}
        if path != NAMES_FILE:
            return got
        _NAMES = got
    return _NAMES


def _word(rx):
    return r"(?<![\w&])(?:%s)(?![\w&])" % rx


def entry_matcher(ticker, name, names=None):
    """title -> bool: does the title name this company? names.json's entry when there is one, else the company's
    name less Ltd/Limited, its short name when two words or more (a one-word name needs a market word too), and the
    bare ticker in capitals."""
    e = (entry_names() if names is None else names).get(ticker)
    if e:
        strong, weak = list(e.get("names") or []), list(e.get("context") or [])
    else:
        b = bare(ticker)
        strong, weak = ([r"(?-i:%s)" % re.escape(b)] if len(b) >= 3 else []), []
        full = re.sub(r"[\s,.]+(limited|ltd\.?)$", "", " ".join(str(name or "").split()), flags=re.I)
        sn = short_name(name, ticker) if name else ""
        for n in {full, sn}:
            if n and len(n) >= 3:
                (strong if " " in n else weak).append(re.escape(n).replace(r"\ ", r"[\s-]"))
    srx = re.compile("|".join(_word(x) for x in strong), re.I) if strong else None
    wrx = re.compile("|".join(_word(x) for x in weak), re.I) if weak else None

    def names_it(title):
        return bool((srx and srx.search(title)) or (wrx and wrx.search(title) and ENTRY_CONTEXT.search(title)))
    # any of its names, no market word needed: for a few words of a title already known to be about it
    names_it.loose = lambda text: bool((srx and srx.search(text)) or (wrx and wrx.search(text)))
    return names_it


def big_fine(title):
    """A penalty, fine or tax demand of BIG_FINE_CRORE or more in the title."""
    if not FINE.search(title):
        return False
    for a, b, c, d in AMOUNT.findall(title):
        num, unit = (a, b) if a else (c, d)
        try:
            crore = float(num.replace(",", "")) * UNIT_CRORE[unit.lower().rstrip(".")]
        except (ValueError, KeyError):
            continue
        if crore >= BIG_FINE_CRORE:
            return True
    return False


def entry_tags(title, names_it=None):
    """The events in a title that can move a stock past a stop: halt, risk, legal (trader-risk's news_block_tags).
    An insolvency plea the company itself filed against someone else is not its risk."""
    tags = [label for label, rx in ENTRY_EVENTS if re.search(rx, title, re.I)]
    if "risk" in tags and re.search(r"\binsolvency\b", title, re.I) and not re.search(
            r"\bfraud\b|\bdefault|\bbankrupt|\bCIRP\b", title, re.I):
        m = re.search(r"\bagainst\b(.*)$", title, re.I)
        if m and names_it is not None and not getattr(names_it, "loose", names_it)(m.group(1)):
            tags.remove("risk")                     # "rejects Bharti Airtel's insolvency plea against DSM Infocom"
    if "legal" not in tags and big_fine(title):
        tags.append("legal")
    return tags


def entry_items(ticker, name, items, names=None):
    """The items whose title names the company, each with its entry tags (halt, risk, legal) and the brief's."""
    names_it = entry_matcher(ticker, name, names)
    out = []
    for it in items:
        if names_it(it["title"]):
            out.append(dict(it, tags=entry_tags(it["title"], names_it), topics=list(it.get("tags") or [])))
    return out


# ---------------------------------------------------------------- the check

def collect(fetcher, watch, state, google=True, hours=48, errors=None, queries=None):
    errors = [] if errors is None else errors
    items = []
    for t in sorted(watch):
        if google:
            try:
                q = urllib.parse.quote((queries or {}).get(t) or gnews_query(t, watch.get(t), hours), safe="")
                items += parse_gnews(fetcher.get(GNEWS % q, "gnews-%s.xml" % t), t)
            except NewsError as exc:
                if not (fetcher.offline and "no file" in str(exc)):
                    errors.append("Google News for %s: %s" % (t, exc))
        try:
            items += parse_rss(fetcher.get(YAHOO % urllib.parse.quote(yahoo_symbol(t), safe=""),
                                           "yahoo-%s.xml" % t), t)
        except NewsError as exc:
            if not (fetcher.offline and "no file" in str(exc)):
                errors.append("Yahoo headlines for %s: %s" % (t, exc))
    return items


def entry_check(watch, now, hours=24, fetcher=None, google=True):
    """{SYM: {"checked", "items": [{"time", "title", "source", "tags"}], "error"}}: each stock's dated headlines of
    the last `hours`, newest first, tagged, for trader-risk's news rule (skip_on_news). The autopilot asks for a
    signalled stock only, so a few requests a day. Remembers nothing: trader/state/news.json is the brief's."""
    fetcher = fetcher or Fetcher()
    since, ahead = now - _dt.timedelta(hours=hours), now + _dt.timedelta(minutes=10)
    days = max(1, int(math.ceil(hours / 24.0)))
    out = {}
    for t in sorted(watch):
        one = {t: watch[t]}
        errors = []
        search = (entry_names().get(t) or {}).get("search")
        search = [search] if isinstance(search, str) else (search or [])
        queries = {t: '%s when:%dd' % (" OR ".join('"%s"' % x for x in search), days)} if search else None
        items = dedupe(tag(collect(fetcher, one, {}, google=google, hours=hours, errors=errors, queries=queries), one))
        items = entry_items(t, watch[t], items)
        keep = sorted((it for it in items if it["time"] is not None and since <= it["time"] <= ahead),
                      key=lambda it: it["time"], reverse=True)
        out[t] = {"checked": now.isoformat(), "error": "; ".join(errors) or None,
                  "items": [{"time": it["time"].isoformat(), "title": it["title"], "source": it["source"],
                             "tags": it["tags"], "topics": it["topics"]} for it in keep]}
    return out


def select(items, state, now, hours=48, show_all=False):
    """Items within the window; only unseen ones unless show_all."""
    seen = state.setdefault("seen", {})
    cutoff = now - _dt.timedelta(hours=hours)
    ahead = now + _dt.timedelta(minutes=10)  # a pinned --now: nothing from after it
    out = []
    for it in items:
        if it["time"] is not None and (it["time"] < cutoff or it["time"] > ahead):
            continue
        fp = fingerprint(it)
        it["new"] = fp not in seen
        if it["new"] or show_all:
            out.append(it)
    out.sort(key=lambda i: (i["time"] or now), reverse=True)
    return out


def remember(items, state, now):
    seen = state.setdefault("seen", {})
    stamp = now.isoformat()
    for it in items:
        seen.setdefault(fingerprint(it), stamp)
    cutoff = (now - _dt.timedelta(days=KEEP_DAYS)).isoformat()
    state["seen"] = {k: v for k, v in seen.items() if v >= cutoff}
    state["last_check"] = stamp


def render_moves(moves, move_pct=MOVE_PCT):
    out = []
    for m in moves:
        flag = "MOVING" if abs(m["pct"]) >= move_pct else ""
        when = (" at %s IST" % to_ist(m["time"]).strftime("%H:%M")) if m.get("time") else ""
        out.append("%-12s %s %+.2f%% vs yesterday's close %s%s  %s" % (
            m["ticker"], indian_commas("{:.2f}".format(m["price"])), m["pct"], indian_commas("{:.2f}".format(m["prev_close"])),
            when, flag))
    return out


def render(items, errors, now, moves=None, move_pct=MOVE_PCT):
    out = render_moves(moves or [], move_pct)
    if out:
        out.append("")
    if not items:
        out.append("Nothing new.")
    for it in items:
        when = to_ist(it["time"]).strftime("%Y-%m-%d %H:%M IST") if it["time"] else "time unknown"
        mark = "!" if it.get("important") else " "
        who = ",".join(it["touches"]) or it["ticker"]
        out.append("%s %s  %-12s %-16s %s" % (mark, when, who, it["source"][:16], it["title"]))
        extra = []
        if it["tags"]:
            extra.append("tags: " + ", ".join(it["tags"]))
        extra.append(it["link"])
        out.append("      " + "  ".join(extra))
    for e in errors:
        out.append("note: %s" % e)
    out.append("Checked %s. Headlines are leads, not facts; open the story before acting. "
               "Not financial advice." % to_ist(now).strftime("%Y-%m-%d %H:%M IST"))
    return "\n".join(out) + "\n"


def _json_ready(items):
    out = []
    for it in items:
        d = dict(it)
        d["time"] = it["time"].isoformat() if it["time"] else None
        out.append(d)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--tickers", nargs="*", help="NSE symbols like INFY.NS (default: watchlist + plan + portfolio)")
    ap.add_argument("--universe", default="trader/universe.txt", help="company names (trader-scanner's universe)")
    ap.add_argument("--portfolio", default="trader/portfolio.json")
    ap.add_argument("--watchlist", default="trader/watchlist.json")
    ap.add_argument("--plan", default="trader/plan.json")
    ap.add_argument("--state", default="trader/state/news.json")
    ap.add_argument("--hours", type=float, default=48, help="ignore items older than this")
    ap.add_argument("--all", action="store_true", help="show seen items too")
    ap.add_argument("--no-google", action="store_true", help="Yahoo headlines only")
    ap.add_argument("--no-moves", action="store_true", help="skip the price line per ticker")
    ap.add_argument("--move-pct", type=float, default=MOVE_PCT, help="flag a move this big (percent)")
    ap.add_argument("--offline", metavar="DIR")
    ap.add_argument("--now", help="ISO time, for reproducible runs")
    ap.add_argument("--dry-run", action="store_true", help="do not update the state file")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if args.tickers:
        watch = {t.upper(): None for t in args.tickers}
        known = watch_from_files(args.portfolio, args.watchlist, args.plan)
        watch.update({t: known[t] for t in watch if known.get(t)})
    else:
        watch = watch_from_files(args.portfolio, args.watchlist, args.plan)
    names = names_from_universe(args.universe)
    for t in watch:
        if not watch[t] and names.get(t):
            watch[t] = names[t]
    if not watch:
        print("news: no tickers. Pass --tickers, or run /trader-scanner first (it writes "
              "trader/watchlist.json).", file=sys.stderr)
        return 2
    now = parse_time(args.now) if args.now else _dt.datetime.now(_dt.timezone.utc)
    state = load_json(args.state) or {}
    errors = []
    fetcher = Fetcher(offline=args.offline)
    items = collect(fetcher, watch, state, google=not args.no_google, hours=args.hours, errors=errors)
    items = dedupe(tag(items, watch))
    shown = select(items, state, now, hours=args.hours, show_all=args.all)
    moves = [] if args.no_moves else collect_moves(fetcher, watch, errors)
    if args.json:
        mv = [dict(m, time=m["time"].isoformat() if m.get("time") else None,
                   moving=abs(m["pct"]) >= args.move_pct) for m in moves]
        print(json.dumps({"checked": now.isoformat(), "moves": mv, "items": _json_ready(shown),
                          "notes": errors}, indent=2))
    else:
        sys.stdout.write(render(shown, errors, now, moves, args.move_pct))
    if not args.dry_run:
        remember(items, state, now)
        tradercore.write_json(args.state, state)
    return 0 if any(i["new"] for i in shown) else 1


if __name__ == "__main__":
    sys.exit(main())
