#!/usr/bin/env python3
"""Settle paper legs a sleeping Mac left open past the flat-by. Run by com.daytrader.settle at 15:40 and 08:20 IST
on weekdays (launchd runs a time it slept through as soon as it wakes), and by hand.

Why: on 2026-12-01 the Mac slept from 10:21 with the lid closed, no pass ran at 15:10, and two paper shorts were
left open overnight. The next morning's pre-flight then says NO-GO ("leftovers") and no new trade is taken all
day: one afternoon asleep costs the next day too.

Any trading folder: TRADER_HOME (default ~/trading), one agent a folder (ops/macos/add-folder.sh). What it does,
for each day with a paper leg still open once that day's session is over: saves that day's charts of the stocks
left open, Nifty 50 and India VIX (Kite's, or Yahoo's) to a temporary folder and runs the pinned autopilot as the pass that never happened, at 15:16 that day,
offline on those charts (autopilot.py run --once --now "DAY 15:16" --offline DIR). Entries are past their 14:45
cut-off then, so it can only exit: each leg closes at its stop or target if a bar reached it, else at the 15:10
flat-by bar's close, as the shadow replay fills it. The day's pre-flight and limits records are put back as they
were, so the next morning's own pre-flight still runs. It says what it closed through the alert relay.
    python3 settle-missed.py            # settle what is left open
    python3 settle-missed.py --check    # only say what it would settle
"""

import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

TRADING = os.environ.get("TRADER_HOME") or os.path.expanduser("~/trading")
CODE = os.path.expanduser("~/day-trader-run")
PY = sys.executable or "/opt/homebrew/bin/python3"
STATE = os.path.join(TRADING, "trader", "state")
RELAY = os.environ.get("DT_RELAY", "http://127.0.0.1:8737/")
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
SESSION_OVER = datetime.time(15, 31)


def now_ist():
    return datetime.datetime.now(IST).replace(tzinfo=None)


def say(text):
    if os.path.realpath(TRADING) != os.path.realpath(os.path.expanduser("~/trading")):
        text = "[%s] %s" % (os.path.basename(os.path.normpath(TRADING)), text)    # which folder, when there are several
    print(text)
    try:
        req = urllib.request.Request(RELAY, data=text.encode("utf-8"), method="POST",
                                     headers={"Title": "Day trader run"})
        urllib.request.urlopen(req, timeout=5).close()
    except Exception:  # noqa: BLE001
        pass


def stale_days(now):
    """The days with an open paper leg whose session is over (any earlier day; today after 15:31)."""
    with open(os.path.join(STATE, "broker.json"), encoding="utf-8") as fh:
        legs = json.load(fh).get("paper_legs", [])
    today = now.date().isoformat()
    days = {}
    for leg in legs:
        d = leg.get("date")
        if leg.get("status") == "open" and d and (d < today or (d == today and now.time() >= SESSION_OVER)):
            days.setdefault(d, []).append(leg.get("symbol"))
    return days


def watchlist():
    """The folder's watchlist file ("watchlist" in trader/config.json, as the scheduler passes it), else None."""
    try:
        with open(os.path.join(TRADING, "trader", "config.json"), encoding="utf-8") as fh:
            wl = json.load(fh).get("watchlist")
    except (OSError, ValueError, AttributeError):
        return None
    return wl.strip() if isinstance(wl, str) and wl.strip() else None


def save_charts(day, folder, syms):
    """The charts of the stocks left open (the pass can only exit them), Nifty and VIX, into folder."""
    sys.path[:0] = [os.path.join(CODE, "trader-timemachine"), os.path.join(CODE, "core")]
    import edge
    age = (now_ist().date() - datetime.date.fromisoformat(day)).days
    rng = "5d" if age <= 3 else "60d"
    failed = []
    for i, s in enumerate(syms + ["^NSEI", edge.VIX]):
        try:
            if i:
                time.sleep(edge.PAUSE)
            text = edge.fetch(s, "60d" if s == edge.VIX else rng)
            with open(os.path.join(folder, s + ".json"), "w", encoding="utf-8") as fh:
                fh.write(text)
        except Exception as e:  # noqa: BLE001
            failed.append("%s (%s)" % (s, str(e)[:40]))
    return failed


def settle(day, syms):
    keep = {}
    for name in ("preflight.json", "limits.json"):
        p = os.path.join(STATE, name)
        if os.path.exists(p):
            with open(p, "rb") as fh:
                keep[name] = fh.read()
    tmp = tempfile.mkdtemp(prefix="settle-")
    try:
        failed = save_charts(day, tmp, syms)
        held = [s for s in syms if os.path.exists(os.path.join(tmp, s + ".json"))]
        if not held:
            say("Settle %s: could not fetch the charts of %s; the legs stay open: %s" % (day, ", ".join(syms),
                                                                                       "; ".join(failed)))
            return False
        wl = watchlist()
        out = subprocess.run([PY, os.path.join(CODE, "trader-broker", "autopilot.py"), "run", "--once", "--now",
                              "%s 15:16" % day, "--offline", tmp] + (["--watchlist", wl] if wl else []),
                             cwd=TRADING, capture_output=True, text=True, timeout=300)
        lines = [l for l in (out.stdout + out.stderr).splitlines() if l.strip()]
        with open(os.path.join(TRADING, "trader", "logs", "autopilot.log"), "a", encoding="utf-8") as fh:
            fh.write("== %s settle-missed: the %s 15:16 pass, offline\n%s\n" % (
                now_ist().strftime("%Y-%m-%d %H:%M:%S"), day, "\n".join(lines)))
        closed = [l for l in lines if "(flat-by" in l or "stop" in l.lower() or "target" in l.lower()]
        say("Settled %s's open paper legs as the 15:16 pass that never ran: %s"
            % (day, "; ".join(closed) or "(no exit printed: see trader/logs/autopilot.log)"))
        return out.returncode == 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        for name, blob in keep.items():          # the next morning's pre-flight must still run itself
            p = os.path.join(STATE, name)
            with open(p + ".restore", "wb") as fh:
                fh.write(blob)
            os.replace(p + ".restore", p)


def main():
    os.chdir(TRADING)                              # the tools read trader/config.json (Kite or Yahoo) from here
    now = now_ist()
    try:
        days = stale_days(now)
    except (OSError, ValueError) as e:
        print("settle-missed: no broker log to read (%s)" % e)
        return 0
    if not days:
        print("%s settle-missed: nothing left open" % now.strftime("%Y-%m-%d %H:%M"))
        return 0
    if "--check" in sys.argv[1:]:
        for d, syms in sorted(days.items()):
            print("would settle %s: %s" % (d, ", ".join(syms)))
        return 0
    ok = all([settle(d, syms) for d, syms in sorted(days.items())])
    left = stale_days(now_ist())
    if left:
        say("Still open after settling: %s. Run ticket.py reconcile --paper before the pre-flight."
            % "; ".join("%s %s" % (d, ", ".join(s)) for d, s in sorted(left.items())))
        return 1
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
