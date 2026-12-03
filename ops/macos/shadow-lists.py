#!/usr/bin/env python3
"""Tracking tests on two more lists: the frozen Nifty 50 rule's shadow on NIFTY LargeMidcap 250 and NIFTY Smallcap
250, every signal, replayed after the close. Installed by ops/macos/install.sh. Run by com.daytrader.shadowlists at 16:25 IST on weekdays (launchd runs
a time the Mac slept through as soon as it wakes), and by hand.

Why: the user wants all three lists tracked (2026-12-03). They cannot be traded every 5 minutes (about 545 stocks is
over 1,000 Kite requests a pass, at about 3 a second), and the edge reports say the rule does not hold up on them
(LargeMidcap 250: +0.032 R, -0.04 out-of-sample; Smallcap 250: -0.017 R, -0.13). So each is a shadow-only forward
test, frozen 2026-12-03 in trader/forward-lm250.json and trader/forward-sc250.json: no paper or live trades, and
nothing in the run reads their verdicts (the live lock reads trader/forward.json only).

Each run replays the sessions since the last one it stored (so a day the Mac slept through is filled in), with the
pinned code (forward.py shadow), and says each list's running total through the alert relay.
    python3 shadow-lists.py            # replay what is due
    python3 shadow-lists.py --check    # only say what it would replay
"""

import datetime
import json
import os
import subprocess
import sys
import urllib.request

TRADING = os.environ.get("TRADER_HOME") or os.path.expanduser("~/trading")
CODE = os.path.expanduser("~/day-trader-run")
PY = sys.executable or "/opt/homebrew/bin/python3"
RELAY = os.environ.get("DT_RELAY", "http://127.0.0.1:8737/")
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
LISTS = [("LargeMidcap 250", "trader/forward-lm250.json", "trader/largemidcap250.txt"),
         ("Smallcap 250", "trader/forward-sc250.json", "trader/smallcap250.txt")]
QUIET = (datetime.time(9, 0), datetime.time(15, 40))     # the live run's hours: it has Kite's request budget


def now_ist():
    return datetime.datetime.now(IST).replace(tzinfo=None)


def say(text):
    print(text)
    try:
        req = urllib.request.Request(RELAY, data=text.encode("utf-8"), method="POST",
                                     headers={"Title": "Day trader run"})
        urllib.request.urlopen(req, timeout=5).close()
    except Exception:  # noqa: BLE001
        pass


def due_from(path, today):
    """The first session to replay: the day after the last one stored, or the test's start; None if up to date.
    Raises OSError when the test was never frozen here."""
    with open(os.path.join(TRADING, path), encoding="utf-8") as fh:
        test = json.load(fh)
    done = sorted((test.get("shadow") or {}).get("sessions") or {})
    first = test["started"]
    if done:
        first = max(first, (datetime.date.fromisoformat(done[-1]) + datetime.timedelta(days=1)).isoformat())
    return first if first <= today else None


def main():
    now = now_ist()
    today = now.date().isoformat()
    check = "--check" in sys.argv[1:]
    if not check and now.weekday() < 5 and QUIET[0] <= now.time() < QUIET[1]:
        print("%s shadow-lists: market hours, the live run's Kite budget: not now" % now.strftime("%Y-%m-%d %H:%M"))
        return 0
    lines, ok = [], True
    for label, path, watch in LISTS:
        try:
            first = due_from(path, today)
        except (OSError, ValueError, KeyError):
            print("%s: no test frozen in %s: skipped (forward.py start --file %s --edge ...)" % (label, path, path))
            continue
        if first is None:
            print("%s: up to date" % label)
            continue
        if check:
            print("would replay %s from %s to %s" % (label, first, today))
            continue
        out = subprocess.run([PY, os.path.join(CODE, "trader-broker", "forward.py"), "shadow", "--file", path,
                              "--watchlist", watch, "--from", first, "--today", today],
                             cwd=TRADING, capture_output=True, text=True, timeout=1500)
        text = (out.stdout + out.stderr).strip()
        print("== %s %s, %s from %s\n%s" % (now.strftime("%Y-%m-%d %H:%M"), label, path, first, text))
        if out.returncode != 0:
            if "no sessions from" in text:               # a holiday, or the data not in yet
                continue
            ok = False
            lines.append("%s: failed (%s)" % (label, text.splitlines()[-1][:160] if text else out.returncode))
            continue
        total = [ln for ln in text.splitlines() if ln.startswith("Shadow so far")]
        lines.append("%s: %s" % (label, total[-1][len("Shadow so far: "):] if total else "replayed"))
    if lines:
        say("Tracking (shadow only, no trades): " + " | ".join(lines))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
