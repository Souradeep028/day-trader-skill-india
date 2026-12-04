"""The research's data: reading it, checking it, and the two outside sources it is held against.

load_folder reads a folder of 1- or 5-minute bars (CSV or Yahoo's chart JSON, gzipped or not); read_members and
member_on give point-in-time index membership (no survivorship); read_burned and burned_on keep out the sessions an
earlier search already looked at. check_data refuses a session with gaps, bad prints or a holiday; bhavcopy_charts
reads NSE's own daily files; crosscheck holds a vendor's bars against the archive."""

import array
import csv
import datetime
import gzip
import io
import json
import os
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import archive  # noqa: E402
import edge  # noqa: E402


EPOCH = datetime.datetime(1970, 1, 1)


class ResearchError(Exception):
    pass


# ---------------------------------------------------------------- data

def _num(x):
    x = str(x).strip().replace(",", "")
    return float(x) if x not in ("", "-", "null", "None", "nan") else None


def parse_time(text):
    """A timestamp -> epoch seconds (UTC). India time when the text has no offset."""
    t = str(text).strip()
    if t.replace(".", "", 1).isdigit():
        v = float(t)
        return int(v / 1000 if v > 1e11 else v)
    t = t.replace("T", " ").replace("Z", "+00:00")
    off = None
    for sign in ("+", "-"):
        i = t.rfind(sign)
        if i > 10 and ":" in t[i:]:
            hh, mm = t[i + 1:].split(":")[:2]
            off = (1 if sign == "+" else -1) * (int(hh) * 60 + int(mm))
            t = t[:i].strip()
            break
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%Y%m%d %H:%M:%S",
                "%Y%m%d %H:%M"):
        try:
            local = datetime.datetime.strptime(t.split(".")[0], fmt)
            break
        except ValueError:
            continue
    else:
        raise ResearchError("cannot read the time %r" % text)
    off = 330 if off is None else off
    return int((local - EPOCH).total_seconds()) - off * 60


def read_csv(text, sym):
    """CSV text -> [[epoch, o, h, l, c, v]] in time order."""
    out = list(iter_csv(io.StringIO(text), sym))
    out.sort()
    return out


def iter_csv(lines, sym):
    """[epoch, o, h, l, c, v] for each row of a CSV with a header, in the file's order, one at a time."""
    reader = csv.reader(lines)
    first = next(reader, None)
    if first is None:
        raise ResearchError("%s: an empty file" % sym)
    head = [h.strip().lower() for h in first]

    def col(*names):
        for n in names:
            if n in head:
                return head.index(n)
        return None
    ts, d, tm = col("datetime", "timestamp", "date_time", "time_stamp"), col("date"), col("time")
    o, h, l, c, v = col("open"), col("high"), col("low"), col("close"), col("volume", "vol")
    if None in (o, h, l, c) or (ts is None and d is None):
        raise ResearchError("%s: the header needs a timestamp (or date and time), open, high, low and close; it "
                            "has %s" % (sym, ", ".join(head)))
    for r in reader:
        if not r or len(r) < len(head):
            continue
        when = r[ts] if ts is not None else (r[d] + (" " + r[tm] if tm is not None else ""))
        vals = [_num(r[i]) for i in (o, h, l, c)]
        if None in vals:
            continue
        yield [parse_time(when)] + vals + [_num(r[v]) or 0 if v is not None else 0]


def interval_of(rows):
    gaps = [b[0] - a[0] for a, b in zip(rows, rows[1:]) if 0 < b[0] - a[0] <= 3600]
    return statistics.median(gaps) if gaps else 300


class MinuteOpens:
    """One session's minute opens, {minute of the day: open} to its readers, kept as one array of floats from
    9:15 to 15:29 (a dict of floats took about 48 MB a stock over two years of 1-minute bars; this, about a
    tenth). A minute with no trade is NaN inside and missing outside."""
    __slots__ = ("a",)
    FIRST, COUNT = None, 15 * 60 + 30            # FIRST is edge.OPEN_MIN, set below; COUNT is trimmed to the session

    def __init__(self):
        self.a = array.array("d", [float("nan")]) * self.COUNT

    def _i(self, m):
        i = m - self.FIRST if isinstance(m, int) else -1
        return i if 0 <= i < self.COUNT else -1

    def __setitem__(self, m, v):
        i = self._i(m)
        if i < 0:
            raise KeyError(m)
        self.a[i] = v

    def get(self, m, default=None):
        i = self._i(m)
        v = self.a[i] if i >= 0 else default
        return default if v != v else v       # NaN: no trade that minute

    def __getitem__(self, m):
        v = self.get(m)
        if v is None:
            raise KeyError(m)
        return v

    def __contains__(self, m):
        return self.get(m) is not None

    def __len__(self):
        return sum(1 for v in self.a if v == v)

    def __bool__(self):
        return any(v == v for v in self.a)

    def items(self):
        return [(self.FIRST + i, v) for i, v in enumerate(self.a) if v == v]


MinuteOpens.FIRST = edge.OPEN_MIN
MinuteOpens.COUNT = 15 * 60 + 30 - edge.OPEN_MIN


def roll_up(rows, minutes=5):
    """1-minute rows -> 5-minute rows on the grid from 9:15 India time (each bar's open time), and the minute
    opens {date: {minute of the day: open}} for the fills."""
    step = minutes * 60
    bars, opens = {}, {}
    for t, o, h, l, c, v in rows:
        local = edge.tradercore.ist_of_epoch(t)
        m = local.hour * 60 + local.minute
        if not edge.OPEN_MIN <= m < 15 * 60 + 30:
            continue
        day = local.date().isoformat()
        if day not in opens:
            opens[day] = MinuteOpens()
        opens[day][m] = o
        start = t - (t - (edge.OPEN_MIN - 330) * 60) % step
        b = bars.get(start)
        if b is None:
            bars[start] = [start, o, h, l, c, v]
        else:
            b[2], b[3], b[4], b[5] = max(b[2], h), min(b[3], l), c, b[5] + v
    return [bars[k] for k in sorted(bars)], opens


class _NotInOrder(Exception):
    pass


def _stream_minutes(path, sym):
    """(5-minute rows, minute opens) of a 1-minute CSV, rolled up as it is read: none of its rows are kept, so two
    years of a stock's minutes do not sit in memory at once. None when the file is empty, is not 1-minute data or
    is not in strict time order: read_csv's sorted rows then, as before."""
    gaps, last = array.array("q"), [None]

    def in_order(rows):
        for row in rows:
            t = row[0]
            if last[0] is not None:
                if t <= last[0]:
                    raise _NotInOrder()
                if t - last[0] <= 3600:
                    gaps.append(t - last[0])
            last[0] = t
            yield row
    opener = gzip.open if path.endswith(".gz") else open
    try:
        with opener(path, "rt", encoding="utf-8", newline="") as fh:
            five, opens = roll_up(in_order(iter_csv(fh, sym)))
    except _NotInOrder:
        return None
    if last[0] is None or (statistics.median(gaps) if gaps else 300) >= 300:
        return None
    return five, opens


def raw_rows(folder):
    """{sym: [[epoch, o, h, l, c, v]]} for every .csv or .json file in the folder, as stored."""
    return dict(iter_raw_rows(folder))


def iter_raw_rows(folder, symbols=None):
    """(sym, [[epoch, o, h, l, c, v]]) for each .csv or .json file in the folder (only these symbols, the index and
    VIX when symbols are given), as stored, one file at a time."""
    want = set(symbols) | {edge.INDEX, edge.VIX} if symbols else None
    for f in sorted(os.listdir(folder)):
        base = f[:-3] if f.endswith(".gz") else f
        if base.endswith(".csv"):
            sym = base[:-4].replace("%5E", "^")
            if want is not None and sym not in want:
                continue
            opener = gzip.open if f.endswith(".gz") else open
            with opener(os.path.join(folder, f), "rt", encoding="utf-8") as fh:
                yield sym, read_csv(fh.read(), sym)
        elif base.endswith(".json"):
            sym = base[:-5].replace("%5E", "^")
            if want is not None and sym not in want:
                continue
            r = json.loads(edge.read_offline(folder, sym))["chart"]["result"][0]
            q = r["indicators"]["quote"][0]
            rows = []
            for i, t in enumerate(r.get("timestamp") or []):
                vals = [q[k][i] for k in ("open", "high", "low", "close")]
                if t is None or None in vals:
                    continue
                rows.append([int(t)] + [float(x) for x in vals] + [q.get("volume", [0] * (i + 1))[i] or 0])
            yield sym, rows


def load_folder(folder, symbols=None):
    """-> ({sym: chart text}, {sym: minute opens or None}, kind) for every file in the folder."""
    charts, minutes, kinds = {}, {}, set()
    want = set(symbols) | {edge.INDEX, edge.VIX} if symbols else None
    for f in sorted(os.listdir(folder)):
        base = f[:-3] if f.endswith(".gz") else f
        if base.endswith(".csv"):
            sym = base[:-4].replace("%5E", "^")
            if want is not None and sym not in want:
                continue                          # not asked for: not read (a folder can hold several lists)
            streamed = _stream_minutes(os.path.join(folder, f), sym)
            if streamed:
                charts[sym] = json.dumps(archive.to_chart(sym, streamed[0], "5m"))
                minutes[sym] = streamed[1]
                kinds.add("1m")
                continue
            opener = gzip.open if f.endswith(".gz") else open
            with opener(os.path.join(folder, f), "rt", encoding="utf-8") as fh:
                rows = read_csv(fh.read(), sym)
            if not rows:
                continue
            if interval_of(rows) < 300:
                five, opens = roll_up(rows)
                minutes[sym] = opens
                kinds.add("1m")
            else:
                five, opens = rows, None
                kinds.add("5m")
            charts[sym] = json.dumps(archive.to_chart(sym, five, "5m"))
        elif base.endswith(".json"):
            sym = base[:-5].replace("%5E", "^")
            if want is not None and sym not in want:
                continue
            charts[sym] = edge.read_offline(folder, sym)
            minutes[sym] = None
            kinds.add("5m")
    if not charts:
        raise ResearchError("no .csv or .json bars in %s" % folder)
    return charts, minutes, "1m" if kinds == {"1m"} else ("mixed" if len(kinds) > 1 else "5m")


def read_members(path):
    """symbol,from,to CSV -> {sym: [(from, to or None)]}."""
    with open(path, encoding="utf-8") as fh:
        rows = list(csv.reader(fh))
    head = [h.strip().lower() for h in rows[0]]
    if not {"symbol", "from"} <= set(head):
        raise ResearchError("%s needs the columns symbol, from, to" % path)
    out = {}
    for r in rows[1:]:
        if not r:
            continue
        d = dict(zip(head, [x.strip() for x in r]))
        out.setdefault(d["symbol"].upper(), []).append((d["from"], d.get("to") or None))
    return out


def member_on(members, sym, day):
    if members is None:
        return True
    return any(f <= day and (t is None or day <= t) for f, t in members.get(sym, []))


def read_burned(path):
    """burned.json -> [(from, to or None, why)]: the sessions no test may count."""
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    rows = doc.get("windows", []) if isinstance(doc, dict) else doc
    return windows_of(rows)


def windows_of(rows):
    out = []
    for r in rows or []:
        if isinstance(r, dict):
            r = (r.get("from"), r.get("to"), r.get("why", ""))
        frm, to, why = (list(r) + [None, None, ""])[:3]
        if not frm:
            raise ResearchError("a burned window needs a from date: %r" % (r,))
        out.append((str(frm), str(to) if to else None, why or ""))
    return out


def burned_on(windows, day):
    """The reason this session is burned, or None."""
    for frm, to, why in windows or ():
        if frm <= day and (to is None or day <= to):
            return why or "burned"
    return None


def burned_text(windows):
    return "; ".join("%s to %s: %s" % (f, t or "now", w) for f, t, w in windows)


# ---------------------------------------------------------------- the data check

SPLIT_RATIOS = (0.5, 1 / 3.0, 0.25, 0.2, 0.1, 2.0, 3.0, 5.0, 10.0)


def check_data(rows_by_sym, members=None, holidays=None):
    """Faults in the bars before any test: -> {"symbols": {sym: {...}}, "bad": {(sym, date): reason}}.
    Refused sessions: an overnight jump that looks like an unadjusted split or bonus (the price halves, or
    a fifth), bad prints (a bar 8 % away from the bars on both sides), prices that do not add up (high under
    low, zero or less), and sessions with a fifth of their bars missing. Reported only: duplicate times, bars
    outside 9:15 to 15:30, weekend and known-holiday sessions, and member stocks with no file."""
    holidays = holidays if holidays is not None else set()
    out, bad = {}, {}
    for sym, rows in sorted(rows_by_sym.items()):
        info = {"bars": len(rows), "duplicates": 0, "outside": 0, "sessions": 0, "short_sessions": 0,
                "split_like": [], "bad_prints": 0, "broken": 0, "closed_days": []}
        seen, by_day = set(), {}
        step = interval_of(rows) if rows else 300
        for r in rows:
            if r[0] in seen:
                info["duplicates"] += 1
                continue
            seen.add(r[0])
            local = edge.tradercore.ist_of_epoch(r[0])
            m = local.hour * 60 + local.minute
            if not edge.OPEN_MIN <= m < 15 * 60 + 30:
                info["outside"] += 1
                continue
            by_day.setdefault(local.date().isoformat(), []).append(r)
        per_day = 375 * 60 / float(step) if step else 75
        days = sorted(by_day)
        info["sessions"] = len(days)
        prev_close = None
        for d in days:
            rs_ = by_day[d]
            wd = datetime.date.fromisoformat(d).weekday()
            if wd >= 5 or d in holidays:
                info["closed_days"].append(d)
            if len(rs_) < 0.8 * per_day:
                info["short_sessions"] += 1
                bad.setdefault((sym, d), "%d of about %d bars" % (len(rs_), per_day))
            for r in rs_:
                if min(r[1:5]) <= 0 or r[2] < r[3] or not r[3] <= r[1] <= r[2] or not r[3] <= r[4] <= r[2]:
                    info["broken"] += 1
                    bad.setdefault((sym, d), "a bar whose prices do not add up")
            for a, b, c in zip(rs_, rs_[1:], rs_[2:]):
                ref = (a[4] + c[1]) / 2.0
                if ref > 0 and max(abs(b[2] / ref - 1), abs(b[3] / ref - 1)) > 0.08 \
                        and abs(c[1] / a[4] - 1) < 0.02:
                    info["bad_prints"] += 1
                    bad.setdefault((sym, d), "a bad print at %s"
                                    % edge.tradercore.ist_of_epoch(b[0]).strftime("%H:%M"))
            if prev_close:
                jump = rs_[0][1] / prev_close
                if abs(jump - 1) > 0.25:
                    near = min(SPLIT_RATIOS, key=lambda x: abs(jump / x - 1))
                    if abs(jump / near - 1) < 0.08:
                        info["split_like"].append("%s (x%.2f)" % (d, jump))
                        bad[(sym, d)] = ("opened at %.2f x the last close: an unadjusted split or bonus? adjust "
                                         "the prices before %s" % (jump, d))
            prev_close = rs_[-1][4]
        out[sym] = info
    missing = sorted(s for s in (members or {}) if s not in rows_by_sym)
    return {"symbols": out, "bad": bad, "missing_members": missing}


def check_folder(folder, members=None, holidays=None, symbols=None):
    """check_data on the folder's files one at a time (two years of 1-minute bars for 250 stocks do not fit in
    memory at once): the same answer as check_data(raw_rows(folder)), for these symbols only when given."""
    out, bad, seen = {}, {}, set()
    for sym, rows in iter_raw_rows(folder, symbols):
        one = check_data({sym: rows}, None, holidays)
        out.update(one["symbols"])
        bad.update(one["bad"])
        seen.add(sym)
    missing = sorted(s for s in (members or {}) if s not in seen)
    return {"symbols": dict(sorted(out.items())), "bad": bad, "missing_members": missing}


def check_lines(chk):
    L = ["Data check: %d files, %d stock-sessions refused." % (len(chk["symbols"]), len(chk["bad"]))]
    for sym, i in chk["symbols"].items():
        notes = []
        for k, label in (("duplicates", "duplicate times"), ("outside", "bars outside 9:15-15:30"),
                         ("short_sessions", "short sessions"), ("bad_prints", "bad prints"),
                         ("broken", "broken bars")):
            if i[k]:
                notes.append("%d %s" % (i[k], label))
        if i["split_like"]:
            notes.append("split-like jumps on " + ", ".join(i["split_like"][:5]))
        if i["closed_days"]:
            notes.append("%d sessions on a weekend or NSE holiday (%s)" % (len(i["closed_days"]),
                                                                          ", ".join(i["closed_days"][:3])))
        L.append("  %-14s %6d sessions  %s" % (sym, i["sessions"], "; ".join(notes) if notes else "clean"))
    if chk["missing_members"]:
        L.append("Members with no file: %s." % ", ".join(chk["missing_members"][:20]))
    return L


# ---------------------------------------------------------------- NSE's daily files (bhavcopy)

def read_bhavcopy(text):
    """One NSE equity bhavcopy (the old format, SYMBOL/SERIES/OPEN..., or the UDiFF one since July 2024,
    TckrSymb/SctySrs/OpnPric...) -> {(symbol, series): (date, open, high, low, close, prev_close, volume)}.
    NSE's OPEN is the pre-open auction price; its PREVCLOSE is adjusted for the day's corporate actions."""
    rows = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
    head = [h.strip().upper() for h in rows[0]]
    old = "SYMBOL" in head
    names = (("SYMBOL", "SERIES", "OPEN", "HIGH", "LOW", "CLOSE", "PREVCLOSE", "TOTTRDQTY", "TIMESTAMP") if old else
             ("TCKRSYMB", "SCTYSRS", "OPNPRIC", "HGHPRIC", "LWPRIC", "CLSPRIC", "PRVSCLSGPRIC", "TTLTRADGVOL",
              "TRADDT"))
    if not all(n in head for n in names):
        raise ResearchError("not an NSE equity bhavcopy: the header is %s" % ", ".join(head[:12]))
    ix = [head.index(n) for n in names]
    out = {}
    for r in rows[1:]:
        if len(r) < len(head):
            continue
        sym, ser, o, h, l, c, pc, v, dt = (r[i].strip() for i in ix)
        for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d-%m-%Y", "%d%m%Y"):
            try:
                d = datetime.datetime.strptime(dt.title() if fmt == "%d-%b-%Y" else dt, fmt).date().isoformat()
                break
            except ValueError:
                continue
        else:
            raise ResearchError("cannot read the bhavcopy date %r" % dt)
        vals = [_num(x) for x in (o, h, l, c, pc)]
        if None in vals:
            continue
        out[(sym.upper(), ser.upper())] = (d,) + tuple(vals) + (_num(v) or 0,)
    return out


def bhavcopy_charts(folder, series=("EQ",)):
    """Every bhavcopy in a folder -> {SYM.NS: daily chart text}, back-adjusted for splits, bonuses and other
    corporate actions with NSE's own adjusted previous close: where a day's PREVCLOSE differs from the last
    CLOSE, every earlier bar is scaled by their ratio. -> (charts, {sym: [(date, factor)]})."""
    bars = {}
    for f in sorted(os.listdir(folder)):
        base = f[:-3] if f.endswith(".gz") else f
        if not base.lower().endswith(".csv"):
            continue
        opener = gzip.open if f.endswith(".gz") else open
        with opener(os.path.join(folder, f), "rt", encoding="utf-8", errors="replace") as fh:
            for (sym, ser), row in read_bhavcopy(fh.read()).items():
                if ser in series:
                    bars.setdefault(sym, {})[row[0]] = row
    charts, actions = {}, {}
    for sym, days in bars.items():
        ds = sorted(days)
        factor, adj = 1.0, {}
        for i in range(len(ds) - 1, -1, -1):              # newest first: each action scales everything before it
            d, o, h, l, c, pc, v = days[ds[i]]
            adj[d] = (o * factor, h * factor, l * factor, c * factor, v / factor if factor else v)
            if i and pc:
                last_close = days[ds[i - 1]][4]
                ratio = pc / last_close if last_close else 1.0
                if abs(ratio - 1) > 0.005:
                    factor *= ratio
                    actions.setdefault(sym + ".NS", []).append((d, round(ratio, 4)))
        rows = []
        for d in ds:
            t = int((datetime.datetime.combine(datetime.date.fromisoformat(d), datetime.time(9, 15)) - EPOCH)
                    .total_seconds()) - edge.tradercore.IST_SECONDS
            o, h, l, c, v = adj[d]
            rows.append([t, round(o, 2), round(h, 2), round(l, 2), round(c, 2), int(v)])
        charts[sym + ".NS"] = json.dumps(archive.to_chart(sym + ".NS", rows, "1d"))
    return charts, actions


# ---------------------------------------------------------------- the vendor cross-check

def crosscheck(vendor_rows, archive_root, interval="1m"):
    """A vendor's bars against the pack's own archive (archive.py, Yahoo's minutes) on the days both have.
    For each stock: the shift in minutes that best lines up their closes (anything but 0 means the vendor labels
    bars by their END, so a test would see each minute's close a minute early: a look-ahead), the share of bars
    within 0.05 % at that shift, and the median gap in bp. -> {sym: {...}}."""
    days = set(archive.days_in(archive_root, interval))
    ours = {}
    for d in days:
        for sym, rows in archive.read_day(archive_root, interval, d).items():
            ours.setdefault(sym, {}).update({int(r[0]): r for r in rows})
    out = {}
    for sym, rows in sorted(vendor_rows.items()):
        mine = ours.get(sym)
        if not mine:
            continue
        theirs = {int(r[0]): r for r in rows}
        best = None
        for shift in (-2, -1, 0, 1, 2):
            pairs = [(theirs[t], mine[t + 60 * shift]) for t in theirs if t + 60 * shift in mine]
            if len(pairs) < 30:
                continue
            gaps = sorted(abs(a[4] / b[4] - 1) * 1e4 for a, b in pairs if b[4])
            close = sum(1 for g in gaps if g <= 5) / float(len(gaps))
            if best is None or close > best["match"]:
                best = {"shift_min": shift, "match": close, "median_gap_bp": round(gaps[len(gaps) // 2], 2),
                        "bars": len(pairs)}
        if best:
            best["match"] = round(100 * best["match"], 1)
            best["ok"] = best["shift_min"] == 0 and best["match"] >= 90
            out[sym] = best
    return out


def crosscheck_lines(res):
    if not res:
        return ["Cross-check: no stock-days in both the vendor's files and the archive (trader/bars/1m). Ask the "
                "vendor for a sample covering days the archive already has."]
    L = ["Cross-check against the archive (Yahoo's minutes, labelled by their start):"]
    for sym, r in res.items():
        L.append("  %-14s %5d bars, %5.1f %% within 0.05 %%, median gap %.1f bp, best shift %+d min  %s" % (
            sym, r["bars"], r["match"], r["median_gap_bp"], r["shift_min"],
            "OK" if r["ok"] else ("LABELLED BY THE END: shift it, or every test sees the future"
                                  if r["shift_min"] else "prices disagree: ask the vendor why")))
    return L
