#!/usr/bin/env python3
"""The pack's operations log: what the daily run did and did not do, kept as data. Standard library only.

The scheduler appends one JSON line per job it runs ({"event": "job", "job", "seconds", "exit"}) and one per
stretch in which nothing ran while autopilot passes were due ({"event": "gap", "from", "to", "missed"}): the
machine asleep (a closed laptop lid on battery sleeps it whatever caffeinate says), the scheduler stopped, or a
job that overran. The lines go to trader/state/metrics-YYYY-MM.jsonl, a file a month, kept.

    python3 metrics.py                 # the last 5 trading days: passes run of those due, gaps, failures, durations
    python3 metrics.py --days 20
    python3 metrics.py --json

The daily report shows the day's pass coverage and gaps from it, and doctor warns when the last day's coverage
was short. Nothing here trades or changes a file other than its own log.
"""

import argparse
import datetime
import glob
import json
import os
import subprocess
import sys

for _p in (os.path.dirname(os.path.abspath(__file__)),
           os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "core")):
    if os.path.isfile(os.path.join(_p, "tradercore.py")) and _p not in sys.path:
        sys.path.append(_p)  # the shared clock and tables: core/tradercore.py (beside this file in a skill zip)
import tradercore  # noqa: E402

FOLDER = os.path.join("trader", "state")
FIRST_PASS = datetime.time(9, 16)
LAST_PASS = datetime.time(15, 31)
PASS_WINDOW = datetime.timedelta(minutes=4)       # a pass not run within 4 minutes of its slot is skipped
MIN_COVERAGE = 0.9                                # under this share of the passes due, a day is flagged


def path_for(day):
    return os.path.join(FOLDER, "metrics-%s.jsonl" % str(day)[:7])


def record(event, now_ist, folder=FOLDER, **fields):
    """One line to this month's log. Never raises: the log must not stop the trading day."""
    try:
        os.makedirs(folder, exist_ok=True)
        rec = dict({"at": now_ist.strftime("%Y-%m-%dT%H:%M:%S"), "event": event}, **fields)
        with open(os.path.join(folder, os.path.basename(path_for(now_ist.date().isoformat()))), "a",
                  encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
        return rec
    except (OSError, TypeError, ValueError):
        return None


def read(folder=FOLDER):
    """Every record in the monthly logs, oldest first. A line that does not read is skipped."""
    out = []
    for p in sorted(glob.glob(os.path.join(folder, "metrics-*.jsonl"))):
        try:
            with open(p, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(rec, dict) and rec.get("at"):
                        out.append(rec)
        except OSError:
            continue
    return sorted(out, key=lambda r: r["at"])


def pass_slots(day):
    """The autopilot's pass times on a weekday, as the scheduler plans them (09:16 to 15:31, every 5 minutes)."""
    if day.weekday() >= 5:
        return []
    t, end, out = datetime.datetime.combine(day, FIRST_PASS), datetime.datetime.combine(day, LAST_PASS), []
    while t <= end:
        out.append(t)
        t += datetime.timedelta(minutes=5)
    return out


def missed_between(prev, now):
    """The passes whose 4-minute window fell wholly between two moments nothing ran in (naive IST datetimes)."""
    if prev is None or now <= prev:
        return []
    out, d = [], prev.date()
    while d <= now.date():
        out += [t for t in pass_slots(d) if prev < t and t + PASS_WINDOW <= now]
        d += datetime.timedelta(days=1)
    return out


def on_battery():
    """True when this Mac runs on battery, False on power, None when it cannot tell (not a Mac, no pmset)."""
    if sys.platform != "darwin":
        return None
    try:
        out = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    if "Battery Power" in out:
        return True
    return False if "AC Power" in out else None


def _pct(values, q):
    s = sorted(values)
    return s[min(len(s) - 1, int(round(q * (len(s) - 1))))] if s else None


def summary(records, trading_day=None, now_ist=None):
    """{date: {"due", "run", "coverage", "gaps": [{from, to, missed}], "failures": [...], "jobs": {job: {n, p50,
    p95, max}}}} for each day in the records. trading_day(date) -> bool leaves holidays out of the passes due;
    now_ist: today's passes are due only up to now."""
    days = {}
    for r in records:
        day = r["at"][:10]
        x = days.setdefault(day, {"run": 0, "gaps": [], "failures": [], "seconds": {}})
        if r.get("event") == "job":
            if r.get("job") == "pass":
                x["run"] += 1
            if r.get("seconds") is not None:
                x["seconds"].setdefault(r["job"], []).append(float(r["seconds"]))
            if any(r.get("exit") or []):
                x["failures"].append({"at": r["at"][11:16], "job": r.get("job"), "exit": r.get("exit")})
        elif r.get("event") == "gap":
            x["gaps"].append({k: r.get(k) for k in ("from", "to", "missed")})
    for day, x in days.items():
        d = datetime.date.fromisoformat(day)
        slots = pass_slots(d) if trading_day is None or trading_day(d) else []
        if now_ist is not None and d == now_ist.date():
            slots = [t for t in slots if t + PASS_WINDOW <= now_ist]
        x["due"] = len(slots)
        x["coverage"] = round(min(1.0, x["run"] / float(x["due"])), 3) if x["due"] else None
        x["jobs"] = {j: {"n": len(v), "p50": _pct(v, 0.5), "p95": _pct(v, 0.95), "max": max(v)}
                     for j, v in sorted(x.pop("seconds").items())}
    return days


def day_line(day_summary):
    """One line for the daily report: '10 of 76 passes ran (13 %); nothing ran 09:53 to 13:11 (39 passes)...'."""
    x = day_summary
    if not x or not x.get("due"):
        return None
    line = "%d of %d passes ran (%d %%)" % (min(x["run"], x["due"]), x["due"], round(100 * (x["coverage"] or 0)))
    if x["gaps"]:
        line += "; nothing ran %s" % ", ".join("%s to %s (%s passes)" % (str(g["from"])[11:16], str(g["to"])[11:16],
                                                                         g["missed"]) for g in x["gaps"])
        line += ": the machine asleep (a closed lid on battery sleeps a Mac whatever caffeinate says), the " \
                "scheduler stopped, or a job overran"
    return line + "."


def text(days, last=5):
    out = []
    for day in sorted(days)[-last:]:
        x = days[day]
        head = day_line(x) or "no passes due"
        out.append("%s  %s" % (day, head))
        for f in x["failures"]:
            out.append("    failed: %s at %s (exit %s)" % (f["job"], f["at"], f["exit"]))
        for j, s in x["jobs"].items():
            out.append("    %-9s %3d runs, %5.1f s typical, %5.1f s at the 95th percentile, %5.1f s at most"
                       % (j, s["n"], s["p50"], s["p95"], s["max"]))
    return out or ["No operations log yet (trader/state/metrics-*.jsonl): the scheduler writes it."]


def _trading_day():
    """check.trading_day from trader-risk, when it is there; else every weekday counts."""
    here = os.path.dirname(os.path.abspath(__file__))
    p = os.path.join(os.path.dirname(here), "trader-risk")
    try:
        if p not in sys.path:
            sys.path.append(p)
        import check
        return lambda d: check.trading_day(d)[0]
    except Exception:  # noqa: BLE001  (a summary without the calendar still counts weekdays)
        return None


def main(argv=None):
    ap = argparse.ArgumentParser(description="The operations log: passes run, gaps, failures, job durations.")
    ap.add_argument("--days", type=int, default=5, help="how many of the last days logged (default 5)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--folder", default=FOLDER)
    a = ap.parse_args(argv)
    now = tradercore.ist_now()
    days = summary(read(a.folder), _trading_day(), now)
    if a.json:
        print(json.dumps({k: days[k] for k in sorted(days)[-a.days:]}, indent=2, sort_keys=True))
    else:
        print("\n".join(text(days, a.days)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
