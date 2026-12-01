#!/usr/bin/env python3
"""Quarterly results calculator for trader-analyst. Standard library only, no network.

Indian companies file their quarterly results with the NSE and BSE as a PDF
(Regulation 33 of SEBI's listing rules), within 45 days of the quarter's end
(60 for the fourth quarter). No free, script-friendly feed carries those
numbers reliably, so the figures are read from the filing itself and this tool
does the arithmetic, exactly, so nothing is rounded twice or compared wrongly.

    python3 results.py show trader/results/INFY.json        # the table: growth, margins, TTM
    python3 results.py show trader/results/INFY.json --json
    python3 results.py show trader/results/INFY.json --metrics trader/metrics.json
    python3 results.py template INFY.NS > trader/results/INFY.json   # an empty file to fill in
    python3 results.py event INFY.NS 2026-10-16 --what "Q2 FY27 results"   # trader-risk skips that day
    python3 results.py event INFY.NS 2026-10-28 --what "ex-dividend 21.50"   # an ex-date: that day only
    python3 results.py event MARKET 2026-12-04 --what "RBI policy"            # no entries at all that day
    python3 results.py events                                # the dates from today on

The results dates (trader/events.json) come from the company's board meeting
notice: the NSE (Corporate Filings, Board Meetings) or BSE announcement that
says when the board meets to approve the results, filed days ahead. Results
often come out after the 15:30 close, so trader-risk blocks new entries in
the stock on that date AND the next trading day.

The results file (one company, one basis, one unit):

    {"symbol": "INFY.NS", "name": "Infosys", "basis": "consolidated", "unit": "crore",
     "source": "NSE filing, Financial Results, 2026-10-16",
     "quarters": [
       {"end": "2026-09-30", "revenue": 12345.6, "ebitda": 3086.4, "operating_profit": 2716.0,
        "pat": 2100.0, "eps": 5.06, "exceptional": 0, "other_income": 410.0},
       ...]}

  end               the quarter's last day (labels it: 2026-09-30 is Q2 FY27,
                    India's financial year runs April to March)
  revenue           revenue from operations (not total income)
  ebitda            optional; banks and insurers leave it out
  operating_profit  optional: profit before other income, finance cost and tax
  pat               profit after tax attributable to the owners (the line EPS uses)
  eps               diluted EPS in rupees
  exceptional, other_income   optional, to flag a profit the business did not earn

Growth is against the same quarter a year earlier (YoY), quarter-on-quarter
(QoQ) is shown too. TTM = the last four quarters, only when all four are there
and back to back. Margins are in percent of revenue. Exit code 0 = a table.
"""

import argparse
import datetime
import json
import os
import re
import sys
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (_HERE, os.path.join(os.path.dirname(_HERE), "core")):  # the shared tables: core/tradercore.py
    if os.path.isfile(os.path.join(_p, "tradercore.py")) and _p not in sys.path:
        sys.path.append(_p)
import tradercore  # noqa: E402  (write_json: files written whole or not at all)

FIELDS = ("revenue", "ebitda", "operating_profit", "pat", "eps", "exceptional", "other_income")
BASES = ("consolidated", "standalone")
UNITS = {"crore": "crore", "cr": "crore", "lakh": "lakh", "lakhs": "lakh", "million": "million",
         "mn": "million", "rupees": "rupees"}


class ResultsError(Exception):
    pass


def D(x, what):
    if x is None:
        return None
    try:
        return Decimal(str(x).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        raise ResultsError("%s is not a number: %r" % (what, x))


def q(x, places="0.1"):
    return x.quantize(Decimal(places), rounding=ROUND_HALF_UP)


def fy_label(end):
    """2026-09-30 -> 'Q2 FY27'. India's financial year ends on 31 March."""
    m, y = end.month, end.year
    if m in (4, 5, 6):
        return "Q1 FY%02d" % ((y + 1) % 100)
    if m in (7, 8, 9):
        return "Q2 FY%02d" % ((y + 1) % 100)
    if m in (10, 11, 12):
        return "Q3 FY%02d" % ((y + 1) % 100)
    return "Q4 FY%02d" % (y % 100)


def load(doc):
    """Check and normalise a results document. Raises ResultsError with the reason."""
    if not isinstance(doc, dict):
        raise ResultsError("the results file is not a JSON object")
    basis = str(doc.get("basis") or "").lower()
    if basis not in BASES:
        raise ResultsError("basis must be \"consolidated\" or \"standalone\" (never mix the two)")
    unit = UNITS.get(str(doc.get("unit") or "").lower())
    if not unit:
        raise ResultsError("unit must be crore, lakh, million or rupees: the filing says which, at the top "
                           "of the table")
    rows = []
    seen = set()
    for i, r in enumerate(doc.get("quarters") or []):
        if not isinstance(r, dict) or not r.get("end"):
            raise ResultsError("quarters[%d] needs an \"end\" date" % i)
        try:
            end = datetime.date.fromisoformat(str(r["end"]))
        except ValueError:
            raise ResultsError("quarters[%d] end %r is not a date like 2026-09-30" % (i, r["end"]))
        if end.month not in (3, 6, 9, 12):
            raise ResultsError("quarters[%d] end %s is not a quarter end (March, June, September, December)"
                               % (i, end))
        if end in seen:
            raise ResultsError("the quarter ending %s is in the file twice" % end)
        seen.add(end)
        row = {"end": end, "label": fy_label(end)}
        for f in FIELDS:
            row[f] = D(r.get(f), "%s for %s" % (f, end))
        if row["revenue"] is None or row["revenue"] <= 0:
            raise ResultsError("the quarter ending %s needs a positive revenue (revenue from operations)" % end)
        if row["pat"] is None:
            raise ResultsError("the quarter ending %s needs pat (profit after tax)" % end)
        rows.append(row)
    if not rows:
        raise ResultsError("no quarters in the file")
    rows.sort(key=lambda r: r["end"])
    return {"symbol": str(doc.get("symbol") or "").upper(), "name": doc.get("name") or "", "basis": basis,
            "unit": unit, "source": doc.get("source") or "", "quarters": rows}


def months_between(a, b):
    return (b.year - a.year) * 12 + (b.month - a.month)


def growth(new, old):
    """Percent change, or None. A swing across zero has no meaningful percent."""
    if new is None or old is None or old == 0 or (old < 0 < new) or (new < 0 < old):
        return None
    return q((new - old) / abs(old) * 100)


def margin(part, whole):
    if part is None or whole in (None, 0):
        return None
    return q(part / whole * 100)


def analyse(res):
    rows = res["quarters"]
    by_end = {r["end"]: r for r in rows}
    out = []
    for i, r in enumerate(rows):
        prev = rows[i - 1] if i and months_between(rows[i - 1]["end"], r["end"]) == 3 else None
        ya = next((x for e, x in by_end.items() if months_between(e, r["end"]) == 12), None)
        row = {"label": r["label"], "end": r["end"].isoformat()}
        for f in ("revenue", "ebitda", "pat", "eps"):
            row[f] = r[f]
            row[f + "_yoy"] = growth(r[f], ya[f]) if ya else None
            row[f + "_qoq"] = growth(r[f], prev[f]) if prev else None
        row["ebitda_margin"] = margin(r["ebitda"], r["revenue"])
        row["pat_margin"] = margin(r["pat"], r["revenue"])
        row["yoy_vs"] = ya["label"] if ya else None
        notes = []
        if r["exceptional"]:
            notes.append("exceptional items of %s %s are inside PAT" % (num(r["exceptional"]), res["unit"]))
        if r["operating_profit"] is not None and r["pat"] > r["operating_profit"]:
            notes.append("PAT is above operating profit: other income or one-offs are inside it")
        elif r["other_income"] is not None and r["pat"] > 0 and r["other_income"] > r["pat"] * Decimal("0.25"):
            notes.append("other income is %s%% of PAT" % q(r["other_income"] / r["pat"] * 100, "1"))
        row["notes"] = notes
        out.append(row)
    ttm = None
    last4 = rows[-4:]
    if len(last4) == 4 and all(months_between(a["end"], b["end"]) == 3 for a, b in zip(last4, last4[1:])):
        ttm = {"to": last4[-1]["label"], "revenue": sum(r["revenue"] for r in last4),
               "pat": sum(r["pat"] for r in last4)}
        eps = [r["eps"] for r in last4]
        ttm["eps"] = sum(eps) if None not in eps else None
        ttm["pat_margin"] = margin(ttm["pat"], ttm["revenue"])
    return out, ttm


def num(x):
    if x is None:
        return "-"
    s = format(q(x, "0.01"), "f")
    whole, _, frac = s.lstrip("-").partition(".")
    if len(whole) > 3:
        head, groups = whole[:-3], [whole[-3:]]
        while head:
            groups.insert(0, head[-2:])
            head = head[:-2]
        whole = ",".join(groups)
    frac = frac.rstrip("0")
    return ("-" if s.startswith("-") else "") + whole + ("." + frac if frac else "")


def pct(x):
    return "-" if x is None else "%+.1f%%" % x


def render(res, rows, ttm):
    lines = ["%s%s, %s results, in rupees %s (EPS in rupees)%s"
             % (res["name"] or res["symbol"], (" (%s)" % res["symbol"]) if res["name"] and res["symbol"] else "",
                res["basis"], res["unit"], ("; " + res["source"]) if res["source"] else "")]
    lines.append("")
    lines.append("%-9s %14s %8s %8s %12s %8s %12s %8s %8s %8s"
                 % ("quarter", "revenue", "YoY", "QoQ", "PAT", "YoY", "EBITDA", "margin", "EPS", "YoY"))
    for r in rows:
        lines.append("%-9s %14s %8s %8s %12s %8s %12s %8s %8s %8s"
                     % (r["label"], num(r["revenue"]), pct(r["revenue_yoy"]), pct(r["revenue_qoq"]),
                        num(r["pat"]), pct(r["pat_yoy"]), num(r["ebitda"]),
                        ("%.1f%%" % r["ebitda_margin"]) if r["ebitda_margin"] is not None else "-",
                        num(r["eps"]), pct(r["eps_yoy"])))
    lines.append("")
    last = rows[-1]
    lines.append("Latest, %s: revenue %s %s (%s on %s), PAT %s %s (%s), PAT margin %s."
                 % (last["label"], num(last["revenue"]), res["unit"], pct(last["revenue_yoy"]),
                    last["yoy_vs"] or "no year-ago quarter in the file", num(last["pat"]), res["unit"],
                    pct(last["pat_yoy"]), ("%.1f%%" % last["pat_margin"]) if last["pat_margin"] is not None else "-"))
    for r in rows:
        for n in r["notes"]:
            lines.append("NOTE %s: %s." % (r["label"], n))
    if ttm:
        lines.append("Last four quarters to %s: revenue %s %s, PAT %s %s (%s margin)%s."
                     % (ttm["to"], num(ttm["revenue"]), res["unit"], num(ttm["pat"]), res["unit"],
                        ("%.1f%%" % ttm["pat_margin"]) if ttm["pat_margin"] is not None else "-",
                        (", EPS %s" % num(ttm["eps"])) if ttm["eps"] is not None else ""))
    else:
        lines.append("No TTM: it needs the last four quarters, back to back.")
    lines.append("Figures as filed, %s basis. Not financial advice." % res["basis"])
    return lines


def metrics_row(res, rows, ttm):
    last = rows[-1]

    def f(x):
        return float(x) if x is not None else None
    return {"ticker": res["symbol"], "name": res["name"], "basis": res["basis"], "unit": res["unit"],
            "quarter": last["label"], "period_end": last["end"], "revenue": f(last["revenue"]),
            "revenue_growth_yoy": f(last["revenue_yoy"]), "pat": f(last["pat"]), "pat_growth_yoy": f(last["pat_yoy"]),
            "eps": f(last["eps"]), "eps_growth_yoy": f(last["eps_yoy"]), "ebitda_margin": f(last["ebitda_margin"]),
            "pat_margin": f(last["pat_margin"]), "revenue_ttm": f(ttm["revenue"]) if ttm else None,
            "pat_ttm": f(ttm["pat"]) if ttm else None, "eps_ttm": f(ttm["eps"]) if ttm else None,
            "source": res["source"] or "the company's results filing"}


def _jsonable(x):
    if isinstance(x, Decimal):
        return float(x)
    if isinstance(x, (datetime.date,)):
        return x.isoformat()
    if isinstance(x, dict):
        return {k: _jsonable(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_jsonable(v) for v in x]
    return x


def cmd_show(a):
    try:
        with open(a.file, encoding="utf-8") as fh:
            doc = json.load(fh)
    except FileNotFoundError:
        raise ResultsError("no results file at %s (results.py template SYMBOL makes one)" % a.file)
    except ValueError as e:
        raise ResultsError("%s is not valid JSON: %s" % (a.file, e))
    res = load(doc)
    rows, ttm = analyse(res)
    if a.metrics:
        old = {}
        if os.path.exists(a.metrics):
            with open(a.metrics, encoding="utf-8") as fh:
                old = json.load(fh) or {}
        comp = [c for c in old.get("companies", []) if c.get("ticker") != res["symbol"]]
        comp.append(metrics_row(res, rows, ttm))
        tradercore.write_json(a.metrics, _jsonable({"as_of": datetime.date.today().isoformat(), "companies": comp}))
    if a.json:
        print(json.dumps(_jsonable({"company": {k: v for k, v in res.items() if k != "quarters"},
                                    "quarters": rows, "ttm": ttm}), indent=2))
    else:
        print("\n".join(render(res, rows, ttm)))
        if a.metrics:
            print("Wrote %s." % a.metrics)
    return 0


def cmd_template(a):
    sym = a.symbol.upper()
    if not sym.endswith(".NS"):
        sym += ".NS"
    doc = {"symbol": sym, "name": "", "basis": "consolidated", "unit": "crore",
           "source": "NSE filing, Financial Results, <date filed>",
           "quarters": [{"end": "YYYY-MM-DD", "revenue": None, "ebitda": None, "operating_profit": None,
                         "pat": None, "eps": None, "exceptional": None, "other_income": None}]}
    print(json.dumps(doc, indent=2))
    return 0


def read_events(path):
    if not os.path.exists(path):
        return {"created_by": "trader-analyst", "events": []}
    with open(path, encoding="utf-8") as fh:
        try:
            doc = json.load(fh)
        except ValueError:
            raise ResultsError("%s is not valid JSON" % path)
    if not isinstance(doc, dict) or not isinstance(doc.get("events"), list):
        raise ResultsError("%s has no \"events\" list" % path)
    return doc


def cmd_event(a):
    sym = a.symbol.upper()
    if sym in ("MARKET", "*"):
        sym = "MARKET"
    elif not sym.endswith(".NS"):
        sym += ".NS"
    try:
        datetime.date.fromisoformat(a.date)
    except ValueError:
        raise ResultsError("the date wants YYYY-MM-DD, not %r" % a.date)
    doc = read_events(a.events)
    doc["events"] = [e for e in doc["events"] if not (e.get("symbol") == sym and e.get("date") == a.date)]
    kind = a.kind or ("market" if sym == "MARKET" else
                      "ex-date" if re.search(r"\bex[- ]|dividend|split|bonus|rights|demerger", a.what, re.I) else "results")
    what = a.what if (a.what != "results" or kind == "results") else {"market": "a market event",
                                                                       "ex-date": "an ex-date"}[kind]
    doc["events"].append({"symbol": sym, "date": a.date, "what": what, "kind": kind})
    doc["events"].sort(key=lambda e: (e.get("date", ""), e.get("symbol", "")))
    tradercore.write_json(a.events, doc)        # trader-risk blocks entries from it: whole or not at all
    print("%s: %s on %s. %s" % (sym, what, a.date, {
        "results": "trader-risk blocks new entries in it that day and the next trading day.",
        "ex-date": "trader-risk blocks new entries in it that day.",
        "market": "trader-risk blocks every new entry that day."}[kind]))
    return 0


def cmd_events(a):
    doc = read_events(a.events)
    today = a.today or datetime.date.today().isoformat()
    rows = [e for e in doc["events"] if a.all or e.get("date", "") >= today]
    if not rows:
        print("No results dates%s in %s." % ("" if a.all else " from %s on" % today, a.events))
        return 0
    for e in rows:
        print("%s  %-14s %s" % (e["date"], e["symbol"], e.get("what") or "results"))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Quarterly results calculator (trader-analyst).")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("show", help="growth, margins and TTM from a results file")
    p.add_argument("file")
    p.add_argument("--metrics", metavar="PATH", help="also write one row to this metrics file")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("template", help="print an empty results file")
    p.add_argument("symbol")
    p = sub.add_parser("event", help="record a results date in trader/events.json (trader-risk skips that day)")
    p.add_argument("symbol")
    p.add_argument("date", help="the board meeting date, YYYY-MM-DD")
    p.add_argument("--what", default="results", help='e.g. "Q2 FY27 results", "ex-dividend 21.50", "RBI policy"')
    p.add_argument("--kind", choices=("results", "ex-date", "market"),
                   help="default: market for MARKET, ex-date when --what says dividend/split/bonus, else results")
    p.add_argument("--events", default="trader/events.json")
    p = sub.add_parser("events", help="list the results dates from today on")
    p.add_argument("--events", default="trader/events.json")
    p.add_argument("--today", help="YYYY-MM-DD")
    p.add_argument("--all", action="store_true", help="past dates too")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"show": cmd_show, "template": cmd_template, "event": cmd_event, "events": cmd_events}[a.cmd](a)
    except ResultsError as e:
        print("results.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
