#!/usr/bin/env python3
"""Session guard for the paper run on this MacBook. Started by com.daytrader.awake at 08:30 IST on weekdays.

Why: on 30 Nov 2026 the lid was closed on battery at 09:53 and the Mac went into clamshell sleep, which no
caffeinate can stop; the autopilot ran 10 of 76 passes and nothing said so. This keeps the Mac awake while it is on
power and, with macOS notifications (nothing leaves the machine), tells you when the run is at risk:
  - on battery during the session (at once, then every 15 minutes): plug in, or the run stops when the lid closes
  - the Mac was asleep (a gap of more than 3 minutes between checks): which stretch of passes was missed
  - the scheduler's heartbeat (trader/state/scheduler.json "alive") older than 10 minutes, from 09:20
  - coverage: fewer autopilot passes so far than the 5-minute slots since 09:16 (2 or more missing)
  - a new error in the autopilot's heartbeat (trader/state/autopilot.json "errors")
  - the local alert relay (com.daytrader.notify, the scheduler's NOTIFY_URL) not answering
  - "data_source": "kite" in the config but no Kite Connect login for today (the run would fall back to Yahoo)
and at 15:36 posts the day's coverage (passes run of 76, errors) and appends it to trader/state/coverage.jsonl.

It lives outside the pinned code (~/day-trader-run) on purpose: it changes nothing the forward test fingerprints.
    python3 session-guard.py          # guard until 15:55 IST (exits at once on weekends, holidays, after hours)
    python3 session-guard.py --test   # print the state now and send one test notification
"""

import datetime
import json
import os
import subprocess
import sys
import time
import urllib.request

TRADING = os.path.expanduser("~/trading")
CORE = os.path.expanduser("~/day-trader-run/core")
LOG = os.path.join(TRADING, "trader", "logs", "session-guard.log")
STATE = os.path.join(TRADING, "trader", "state")
HEARTBEAT = os.path.join(STATE, "scheduler.json")
AUTOPILOT = os.path.join(STATE, "autopilot.json")
COVERAGE = os.path.join(STATE, "coverage.jsonl")
RELAY = "http://127.0.0.1:8737/"
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

GUARD_FROM, GUARD_UNTIL = datetime.time(8, 25), datetime.time(15, 55)
SESSION_FROM, SESSION_UNTIL = datetime.time(9, 15), datetime.time(15, 35)
FIRST_PASS, LAST_PASS = datetime.time(9, 16), datetime.time(15, 31)   # the scheduler's passes, every 5 minutes
SUMMARY_AT = datetime.time(15, 36)
EVERY = 30              # seconds between checks
GAP = 180               # seconds: a longer gap between checks means the Mac slept
STALE = 600             # seconds: the scheduler's heartbeat is overdue
REPEAT = 900            # seconds between repeats of the same warning
PASS_GRACE = 180        # seconds a pass may take to be counted after its slot
MISSING = 2             # newly missing passes before coverage warns again


def now_ist():
    return datetime.datetime.now(IST).replace(tzinfo=None)


def log(text):
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write("%s %s\n" % (now_ist().strftime("%Y-%m-%d %H:%M:%S"), text))


def notify(text, title="Day trader run"):
    """Through the alert relay (a Mac notification, the log, and your phone via ntfy); straight to a Mac
    notification only when the relay does not answer."""
    log("NOTIFY " + text)
    try:
        req = urllib.request.Request(RELAY, data=text.encode("utf-8"), method="POST", headers={"Title": title})
        with urllib.request.urlopen(req, timeout=5) as r:
            if r.status == 200:
                return
    except Exception:  # noqa: BLE001
        pass
    # the text goes in as an argument, never into the script, so no quoting can break it
    subprocess.call(["/usr/bin/osascript", "-e", "on run argv", "-e",
                     'display notification (item 1 of argv) with title (item 2 of argv) sound name "Basso"',
                     "-e", "end run", text, title])


def trading_day(day):
    if day.weekday() >= 5:
        return False
    try:
        sys.path.insert(0, CORE)
        import tradercore
        return day.isoformat() not in tradercore.holidays()
    except Exception as e:  # the calendar is the pinned run's; never let it stop the guard
        log("calendar unreadable (%s): guarding anyway" % e)
        return True


def on_battery():
    out = subprocess.run(["/usr/bin/pmset", "-g", "batt"], capture_output=True, text=True).stdout
    first = out.splitlines()[0] if out else ""
    pct = ""
    for part in out.split():
        if part.endswith("%;"):
            pct = part[:-1]
    return "Battery Power" in first, pct


def read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def heartbeat_age(now):
    try:
        alive = datetime.datetime.strptime(read_json(HEARTBEAT)["alive"], "%Y-%m-%d %H:%M:%S")
        return (now - alive).total_seconds()
    except Exception:
        return None


def relay_up():
    try:
        with urllib.request.urlopen(RELAY, timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


def kite_login_missing(now):
    """With "data_source": "kite" the run needs today's Kite Connect session; without it every chart silently falls
    back to Yahoo's. Nothing to check while the config reads Yahoo."""
    cfg = read_json(os.path.join(TRADING, "trader", "config.json")) or {}
    if str(cfg.get("data_source") or "yahoo").lower() != "kite":
        return False
    sess = read_json(os.path.join(STATE, "kite_session.json")) or {}
    return sess.get("date") != now.date().isoformat() or not sess.get("access_token")


def expected_passes(now):
    """The scheduler's 5-minute slots from 09:16 to 15:31 whose pass should have finished by now."""
    day = now.date()
    slot = datetime.datetime.combine(day, FIRST_PASS)
    last = datetime.datetime.combine(day, LAST_PASS)
    n = 0
    while slot <= last and (now - slot).total_seconds() >= PASS_GRACE:
        n += 1
        slot += datetime.timedelta(minutes=5)
    return n


def autopilot_today(now):
    hb = read_json(AUTOPILOT) or {}
    if hb.get("date") != now.date().isoformat():
        return 0, [], None
    passes = scheduler_passes(now)
    return (int(hb.get("passes") or 0) if passes is None else passes), list(hb.get("errors") or []), \
        hb.get("last_ok")


def scheduler_passes(now):
    """Today's passes as the scheduler logged them (trader-broker/metrics.py: the count doctor and the daily report
    show), so every report gives one coverage figure. None when that log cannot be read: then the autopilot's own
    heartbeat count is used."""
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(CORE), "trader-broker"))
        import metrics
        day = metrics.summary(metrics.read(STATE)).get(now.date().isoformat())
        return int(day["run"]) if day else 0
    except Exception as e:  # noqa: BLE001  (an older pin without metrics, or an unreadable log)
        log("metrics unreadable (%r): counting the autopilot's heartbeat" % e)
        return None


def in_session(t):
    return SESSION_FROM <= t < SESSION_UNTIL


class Guard(object):
    def __init__(self, start):
        self.last = start
        self.warned = {}
        self.errors_seen = None
        self.summarized = False
        self.missing_warned = 0

    def warn(self, kind, text, now, every=REPEAT):
        if (now - self.warned.get(kind, datetime.datetime.min)).total_seconds() >= every:
            self.warned[kind] = now
            notify(text)

    def check(self, now):
        gap = (now - self.last).total_seconds()
        if gap > GAP and (in_session(self.last.time()) or in_session(now.time())):
            notify("The Mac was asleep %s to %s: autopilot passes in that stretch were missed."
                   % (self.last.strftime("%H:%M"), now.strftime("%H:%M")))
        self.last = now

        battery, pct = on_battery()
        if battery:
            self.warn("battery", "On battery (%s). Plug in and keep the lid open, or the run stops when it sleeps."
                      % (pct or "?"), now)
        else:
            self.warned.pop("battery", None)

        if kite_login_missing(now):
            self.warn("kite", "data_source is kite but there is no Kite login for today: run "
                      "python3 ~/day-trader-run/trader-broker/kite_setup.py in ~/trading, or today's bars fall back "
                      "to Yahoo and the test runs on mixed data.", now)

        if not relay_up():
            self.warn("relay", "The alert relay is not answering: the scheduler's alerts are lost. "
                      "launchctl kickstart -k gui/$(id -u)/com.daytrader.notify", now)

        # from 09:20: before the first pass (09:16) the heartbeat is legitimately ~13 minutes old
        age = heartbeat_age(now)
        if datetime.time(9, 20) <= now.time() < SESSION_UNTIL and (age is None or age > STALE):
            self.warn("scheduler", "The scheduler has not checked in for %s. Check: launchctl list | grep daytrader"
                      % ("ever" if age is None else "%d min" % (age // 60)), now)

        passes, errors, last_ok = autopilot_today(now)
        if self.errors_seen is None:
            self.errors_seen = len(errors)     # errors from before the guard started were already there
        if len(errors) > self.errors_seen:
            notify("Autopilot error: %s (see trader/logs/autopilot.log)" % str(errors[-1])[:300])
            self.errors_seen = len(errors)
        # warn when passes go missing, once per new shortfall: a stretch already lost is not repeated all day
        due = expected_passes(now)
        missing = due - passes
        if now.time() < SUMMARY_AT and missing - self.missing_warned >= MISSING:
            self.missing_warned = missing
            notify("Coverage: %d of %d autopilot passes so far today (last good %s)."
                   % (passes, due, last_ok or "none"))

        if now.time() >= SUMMARY_AT and not self.summarized:
            self.summarized = True
            self.summary(now, passes, errors, due)

    def summary(self, now, passes, errors, due):
        rec = {"date": now.date().isoformat(), "passes": passes, "expected": due, "errors": len(errors),
               "coverage": round(passes / due, 3) if due else None}
        os.makedirs(STATE, exist_ok=True)
        with open(COVERAGE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
        notify("Session coverage %s: %d of %d passes (%.0f%%), %d autopilot error(s)."
               % (rec["date"], passes, due, 100.0 * passes / due if due else 0, len(errors)))


def guard():
    start = now_ist()
    if not (GUARD_FROM <= start.time() < GUARD_UNTIL) or not trading_day(start.date()):
        log("not a session window (%s): nothing to guard" % start.strftime("%a %H:%M"))
        return 0
    # keep the system and disk awake for as long as this guard lives (-s only holds on AC power: on battery a
    # closed lid still sleeps, which is what the battery warning is for)
    caf = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-s", "-m", "-w", str(os.getpid())])
    log("guarding until %s (caffeinate pid %d)" % (GUARD_UNTIL.strftime("%H:%M"), caf.pid))
    g = Guard(start)
    while True:
        now = now_ist()
        if now.time() >= GUARD_UNTIL:
            break
        try:
            g.check(now)
        except Exception as e:  # a check that breaks must never end the guard (and its caffeinate)
            log("check failed: %r" % e)
        time.sleep(EVERY)
    if not g.summarized:  # the Mac slept through 15:36: post the summary late rather than never
        passes, errors, _ = autopilot_today(now)
        g.summary(now, passes, errors, expected_passes(now))
    log("session over: stopping")
    caf.terminate()
    return 0


def test():
    now = now_ist()
    battery, pct = on_battery()
    age = heartbeat_age(now)
    passes, errors, last_ok = autopilot_today(now)
    print("now %s IST, trading day %s, on battery %s %s, scheduler heartbeat %s s old, relay up %s, "
          "autopilot %d of %d passes (%d errors, last good %s)"
          % (now.strftime("%Y-%m-%d %H:%M"), trading_day(now.date()), battery, pct,
             "n/a" if age is None else int(age), relay_up(), passes, expected_passes(now), len(errors), last_ok))
    notify("Test: session guard notifications work.")
    return 0


if __name__ == "__main__":
    sys.exit(test() if "--test" in sys.argv[1:] else guard())
