#!/usr/bin/env python3
"""The day's schedule for trader-broker, in one long-running process: what cron does, for a container.

Run it from the trading folder (in Docker, /data, the folder mounted from your machine). Every NSE weekday, in
India time whatever the machine's clock zone:

    08:40           the morning brief (trader-scanner morning.py), with the pre-flight's GO or NO-GO
    09:03           when a gap-up test decides on pre-open snapshots and today's is not saved yet, an alert:
                    save it before 9:08 (preopen.py save FILE), or the test skips the day
    09:16 - 15:31   a paper autopilot pass a minute after each 5-minute bar closes (the pre-flight first, if
                    today's is missing, so a late start still trades on a GO only)
    15:45           today's 5-minute and 1-minute bars saved (trader-timemachine archive.py)
    15:50           the daily report, then the trade audit page (trader/audit/index.html)

Several trading folders can share one machine and one Kite login: each folder's trader/config.json may set its
"watchlist", "pass_every_min" (5, 10 or 15), "pass_offset_min" and "evening_offset_min" (folder_settings).

A container that starts late catches up: the passes from now on, and the evening jobs if they have not run
today. Weekends are skipped here; the tools themselves skip NSE holidays. Paper only: nothing here can place
a live order. Each job's output goes to trader/logs/<job>.log (rotated at 5 MB); trader/state/scheduler.json
says what ran, on which code. Each step has its own time limit (a pass 4 minutes, under the 5 between passes),
so a stuck download cannot hold up the next pass; the tools write their files atomically, so a stopped step
leaves no half-written file.

Alerts (off unless NOTIFY_URL is set, e.g. an ntfy.sh topic URL only you know): one line on a NO-GO morning,
on a job that failed, and after the daily report. On a live account it also watches the live guardian
(guardian.py, which you start yourself): an alert when it goes quiet during the session, one when it is back. Whatever service the URL points at receives those lines.

    python3 scheduler.py run                  # forever (the container's command)
    python3 scheduler.py setup                # a new trading folder: the lists, and a config from the example
    python3 scheduler.py now daily            # one job right away: morning, preflight, pass, archive, daily
    python3 scheduler.py plan [--now "2026-11-11 08:00"]
"""

import argparse
import datetime
import urllib.request
import json
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import tradercore  # noqa: E402  (core/: the shared clock, calendar, charges and files)
CODE = os.path.dirname(HERE)
import metrics  # noqa: E402  (the operations log: each job's time and exit, and the stretches nothing ran)
STATE = os.path.join("trader", "state", "scheduler.json")
LOGS = os.path.join("trader", "logs")
PY = sys.executable or "python3"


def tool(*parts):
    return [PY, os.path.join(CODE, *parts)]


JOBS = {
    "morning": [tool("trader-scanner", "morning.py")],
    "preflight": [tool("trader-broker", "preflight.py")],
    "pass": [tool("trader-broker", "autopilot.py") + ["run", "--once"]],
    "preopen": [tool("trader-broker", "preopen.py") + ["remind"]],
    "archive": [tool("trader-timemachine", "archive.py") + ["save"],
                tool("trader-timemachine", "archive.py") + ["save", "--interval", "1m"]],
    "daily": [tool("trader-broker", "daily.py"), tool("trader-broker", "audit.py")],
}
TIMEOUT = {"morning": 900, "preflight": 180, "pass": 240, "archive": 900, "daily": 1200,
           "preopen": 60}   # seconds a step
LOG_MAX = 5 * 1024 * 1024
MORNING = datetime.time(8, 40)
PREOPEN = datetime.time(9, 3)       # the pre-open auction takes orders from 9:00 to 9:08
PREOPEN_ENDS = datetime.time(9, 8)
FIRST_PASS = datetime.time(9, 16)
LAST_PASS = datetime.time(15, 31)
ARCHIVE = datetime.time(15, 45)
DAILY = datetime.time(15, 50)
CONFIG = os.path.join("trader", "config.json")
WATCHLIST_TOOLS = ("autopilot.py", "daily.py", "audit.py", "archive.py", "morning.py")   # the steps that take one
DEFAULT_SETTINGS = {"watchlist": None, "every": 5, "offset": 0, "evening": 0}


def folder_settings(path=CONFIG):
    """This trading folder's own schedule, from trader/config.json, for several folders on one machine and one
    Kite login: "watchlist" (a list file passed to every step that takes one; default the tools' own, the Nifty
    50), "pass_every_min" (5, 10 or 15: a pass sees a signal on the last two closed bars, so 10 still sees every
    one, later), "pass_offset_min" (passes that many minutes after 09:16, under pass_every_min, so folders take
    turns) and "evening_offset_min" (the archive and the daily report that much after 15:45 and 15:50, up to
    120). A value out of range is the default."""
    cfg = tradercore.read_json_or_none(path) or {}
    out = dict(DEFAULT_SETTINGS)
    if isinstance(cfg.get("watchlist"), str) and cfg["watchlist"].strip():
        out["watchlist"] = cfg["watchlist"].strip()
    if cfg.get("pass_every_min") in (5, 10, 15):
        out["every"] = cfg["pass_every_min"]
    off, ev = cfg.get("pass_offset_min"), cfg.get("evening_offset_min")
    if isinstance(off, int) and not isinstance(off, bool) and 0 <= off < out["every"]:
        out["offset"] = off
    if isinstance(ev, int) and not isinstance(ev, bool) and 0 <= ev <= 120:
        out["evening"] = ev
    return out


def ist_now():
    return tradercore.ist_now()


def plan(day, settings=None):
    """[(IST datetime, job)] for one day, in order, by the folder's settings (folder_settings). Nothing on a
    Saturday or Sunday."""
    if day.weekday() >= 5:
        return []
    st = settings or DEFAULT_SETTINGS
    at = lambda t: datetime.datetime.combine(day, t)  # noqa: E731
    late = datetime.timedelta(minutes=st["evening"])
    out = [(at(MORNING), "morning"), (at(PREOPEN), "preopen")]
    t = at(FIRST_PASS) + datetime.timedelta(minutes=st["offset"])
    while t <= at(LAST_PASS):
        out.append((t, "pass"))
        t += datetime.timedelta(minutes=st["every"])
    out += [(at(ARCHIVE) + late, "archive"), (at(DAILY) + late, "daily")]
    return sorted(out, key=lambda x: x[0])


def due(now, done, settings=None):
    """The jobs to run now and the next time to wake. done: {job: date ran last}. A pass is due only in its own
    5-minute slot (a missed pass is not worth running late); the morning brief until 9:15; the evening jobs any
    time later that day if they have not run."""
    today = now.date().isoformat()
    run = []
    for t, job in plan(now.date(), settings):
        if t > now:
            continue
        if job == "pass":
            if now - t < datetime.timedelta(minutes=4) and done.get("pass_at") != t.strftime("%Y-%m-%d %H:%M"):
                run = [j for j in run if j != "pass"] + ["pass"]
        elif done.get(job) != today:
            if job == "morning" and now.time() >= datetime.time(9, 15):
                continue
            if job == "preopen" and now.time() >= PREOPEN_ENDS:      # too late to save one: no use reminding
                continue
            run.append(job)
    later = [t for t, _ in plan(now.date(), settings) if t > now]
    if not later:
        d = now.date() + datetime.timedelta(days=1)
        while not plan(d, settings):
            d += datetime.timedelta(days=1)
        later = [plan(d, settings)[0][0]]
    return run, later[0]


def preflight_today(today):
    p = os.path.join("trader", "state", "preflight.json")
    try:
        with open(p, encoding="utf-8") as fh:
            return json.load(fh).get("date") == today
    except (OSError, ValueError):
        return False


def notify(text, url=None):
    """One line to NOTIFY_URL (an HTTP POST of plain text, as ntfy.sh takes it). Never raises: an alert that
    cannot be sent must not stop the trading day."""
    url = url if url is not None else os.environ.get("NOTIFY_URL", "")
    if not url:
        return False
    try:
        req = urllib.request.Request(url, data=text.encode("utf-8")[:1000], method="POST",
                                     headers={"Title": "day-trader", "Content-Type": "text/plain; charset=utf-8"})
        with urllib.request.urlopen(req, timeout=10):
            return True
    except Exception:  # noqa: BLE001  (any failure to alert is only logged by the caller's absence of a send)
        return False


def summary_line(today):
    """The daily report's one-line gist for an alert: the forward test's 'So far' and verdict lines."""
    p = os.path.join("trader", "daily", "%s.md" % today)
    try:
        with open(p, encoding="utf-8") as fh:
            text = fh.read().splitlines()
        lines = [ln[2:] for ln in text if ln.startswith(("- So far", "- Paper"))]
        lines += [ln[2:202] for ln in text if ln.startswith("- Data")]        # last, short: never the verdict's room
    except OSError:
        return "Daily report: not written today (see trader/logs/daily.log)."
    return "Daily report %s. %s" % (today, " ".join(lines)[:600])


def rotate(path):
    try:
        if os.path.getsize(path) > LOG_MAX:
            os.replace(path, path + ".1")
    except OSError:
        pass


def with_watchlist(argv, watchlist):
    """A step's command with the folder's watchlist, when it has one and the tool takes one."""
    if watchlist and os.path.basename(argv[1]) in WATCHLIST_TOOLS:
        return list(argv) + ["--watchlist", watchlist]
    return list(argv)


def run_job(job, now, settings=None):
    os.makedirs(LOGS, exist_ok=True)
    codes = []
    path = os.path.join(LOGS, "%s.log" % ("autopilot" if job == "pass" else job))
    rotate(path)
    with open(path, "a", encoding="utf-8") as log:
        log.write("== %s IST %s\n" % (now.strftime("%Y-%m-%d %H:%M:%S"), job))
        log.flush()
        wl = (settings or DEFAULT_SETTINGS)["watchlist"]
        steps = [(job, with_watchlist(argv, wl)) for argv in JOBS[job]]
        if job == "pass" and not preflight_today(now.date().isoformat()):
            steps = [("preflight", argv) for argv in JOBS["preflight"]] + steps
        for name, argv in steps:
            try:
                codes.append(subprocess.call(argv, stdout=log, stderr=subprocess.STDOUT, timeout=TIMEOUT[name]))
            except subprocess.TimeoutExpired:
                log.write("stopped: over the %d-second limit for %s\n" % (TIMEOUT[name], name))
                codes.append(124)
    return codes


def code_version():
    try:
        import forward
        return forward.code_version(CODE)
    except Exception:  # noqa: BLE001  (a fingerprint is a nicety, never a reason to stop)
        return None


def alerts(job, codes, now, done):
    """At most one alert of each kind a day: a failed job, a NO-GO morning, the evening's summary."""
    today = now.date().isoformat()
    sent = done.setdefault("alerted", {})
    if sent.get("date") != today:
        sent.clear()
        sent["date"] = today
    if job == "preopen":
        if codes == [3] and not sent.get("preopen"):
            sent["preopen"] = notify("%s: save the pre-open snapshot before 9:08 (preopen.py save FILE), or the "
                                     "gap-up test skips today" % today) or True
        elif any(c not in (0, 3) for c in codes) and not sent.get("fail_preopen"):
            sent["fail_preopen"] = notify("%s %s: the pre-open reminder failed (exit %s): see trader/logs/preopen.log"
                                          % (today, now.strftime("%H:%M"), codes)) or True
        return
    if any(codes) and job != "pass" and not sent.get("fail_" + job):
        sent["fail_" + job] = notify("%s %s: the %s job failed (exit %s): see trader/logs/%s.log"
                                     % (today, now.strftime("%H:%M"), job, codes, job)) or True
    if any(codes) and job == "pass" and not sent.get("fail_pass"):
        sent["fail_pass"] = notify("%s %s: an autopilot pass failed (exit %s): see trader/logs/autopilot.log"
                                   % (today, now.strftime("%H:%M"), codes)) or True
    if job in ("morning", "pass") and not sent.get("nogo"):
        try:
            with open(os.path.join("trader", "state", "preflight.json"), encoding="utf-8") as fh:
                pre = json.load(fh)
        except (OSError, ValueError):
            pre = {}
        if pre.get("date") == today and not pre.get("go") and not pre.get("closed"):
            sent["nogo"] = notify("%s: pre-flight NO-GO, no new paper trades today: %s"
                                  % (today, "; ".join(pre.get("no_go") or [])[:400])) or True
    if job == "daily" and not sent.get("daily"):
        sent["daily"] = notify(summary_line(today)) or True
    if job == "morning":
        holidays_reminder(now, done)


def holidays_reminder(now, done):
    """In December, while next year's NSE holidays are not in core/nse.json: a phone alert once a week, and every
    morning from the 24th. Without them the pre-flight says NO-GO and nothing trades from 1 January."""
    if now.month != 12:
        return False
    nxt = now.year + 1
    try:
        years = tradercore.calendar_years()
    except Exception:  # noqa: BLE001  (a reminder is never a reason for the morning job to fail)
        return False
    if nxt in years:
        return False
    key = now.strftime("%G-W%V") if now.day < 24 else now.date().isoformat()
    if done.get("holidays_reminded") == key:
        return False
    done["holidays_reminded"] = key
    notify("%s: NSE's %d trading holidays are not in core/nse.json yet (NSE publishes them in late December). "
           "Add them, or nothing trades from 1 January: the pre-flight says NO-GO" % (now.date().isoformat(), nxt))
    return True


GUARDIAN_GRACE = datetime.time(9, 16)     # the guardian starts at 9:14 (cron) or by hand: a minute to check in
SESSION = (datetime.time(9, 15), datetime.time(15, 30))


def _livegate():
    tradercore.use("trader-risk")
    import livegate
    return livegate


def guardian_watch(now, done, cfg_path=os.path.join("trader", "config.json"),
                   hb_path=os.path.join("trader", "state", "guardian.json")):
    """The watchdog: on a live account ("paper": false, "require_guardian" on), during the session, one alert when
    the live guardian goes quiet (not armed, not checked in for a minute, failing, stopped) and one when it is back.
    Returns True while it is watching (the loop then wakes every 30 seconds)."""
    try:
        with open(cfg_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        return False
    if cfg.get("paper", True) is not False or cfg.get("require_guardian", True) is False:
        return False
    if now.weekday() >= 5 or not SESSION[0] <= now.time() < SESSION[1]:
        return False
    livegate = _livegate()
    if tradercore.holidays().get(now.date().isoformat()):
        return False
    if now.time() < GUARDIAN_GRACE:
        return True
    try:
        with open(hb_path, encoding="utf-8") as fh:
            hb = json.load(fh)
    except (OSError, ValueError):
        hb = None
    ok, why = livegate.guardian_state(hb, tradercore.ist_to_utc(now))
    sent = done.setdefault("guardian", {})
    if sent.get("date") != now.date().isoformat():
        sent.clear()
        sent["date"] = now.date().isoformat()
    if not ok and not sent.get("down"):
        notify("%s %s: guardian DOWN: %s. Live positions are not being guarded and new live entries are blocked; "
               "start it: guardian.py run --arm" % (now.date().isoformat(), now.strftime("%H:%M"), why))
        sent["down"] = now.strftime("%H:%M:%S")
        print("%s IST guardian DOWN: %s" % (now.strftime("%H:%M"), why), flush=True)
    elif ok and sent.get("down"):
        notify("%s %s: guardian is back (down since %s)" % (now.date().isoformat(), now.strftime("%H:%M"), sent["down"]))
        print("%s IST guardian back" % now.strftime("%H:%M"), flush=True)
        sent["down"] = None
    return True


def read_state():
    try:
        with open(STATE, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def write_state(doc):
    tradercore.write_json(STATE, doc)


def note_gap(st, now, say=None):
    """A stretch since the scheduler last checked in (st["alive"]) in which autopilot passes were due and nothing
    ran: logged (metrics.py), printed and alerted, with the likely cause. Returns the gap, or None."""
    try:
        prev = datetime.datetime.strptime(st.get("alive") or "", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    try:
        open_day = lambda d: tradercore.trading_day(d)[0]  # noqa: E731
        missed = [t for t in metrics.missed_between(prev, now) if open_day(t.date())]
    except Exception:  # noqa: BLE001  (without the calendar, every weekday pass counts)
        missed = metrics.missed_between(prev, now)
    if not missed:
        return None
    gap = {"from": prev.strftime("%Y-%m-%d %H:%M"), "to": now.strftime("%Y-%m-%d %H:%M"), "missed": len(missed)}
    metrics.record("gap", now, **gap)
    msg = ("%s: nothing ran from %s to %s IST, %d autopilot pass%s missed: the machine asleep, the scheduler "
           "stopped, or a job overran%s" % (now.date().isoformat(), gap["from"][11:], gap["to"][11:], len(missed),
                                            "" if len(missed) == 1 else "es",
                                            " (this Mac is on battery: with the lid closed it sleeps whatever "
                                            "caffeinate says; keep it on power with the lid open)"
                                            if metrics.on_battery() else ""))
    (say or (lambda x: print(x, flush=True)))("%s IST %s" % (now.strftime("%H:%M"), msg))
    notify(msg)
    return gap


def loop(once=False):
    while True:
        now = ist_now()
        st = read_state()
        done = st.setdefault("done", {})
        note_gap(st, now)
        settings = folder_settings()
        jobs, wake = due(now, done, settings)
        for job in jobs:
            t0 = time.monotonic()
            codes = run_job(job, now, settings)
            metrics.record("job", now, job=job, seconds=round(time.monotonic() - t0, 1), exit=codes)
            if job == "pass":
                done["pass_at"] = [t for t, j in plan(now.date(), settings) if j == "pass" and t <= now][-1].strftime(
                    "%Y-%m-%d %H:%M")
            else:
                done[job] = now.date().isoformat()
            st.setdefault("last", {})[job] = {"at": now.strftime("%Y-%m-%d %H:%M"), "exit_codes": codes}
            print("%s IST %s: exit %s" % (now.strftime("%H:%M"), job, codes), flush=True)
            alerts(job, codes, now, done)
        watching = guardian_watch(ist_now(), done)
        st["alive"] = ist_now().strftime("%Y-%m-%d %H:%M:%S")
        st["alerts"] = "on" if os.environ.get("NOTIFY_URL") else "off"
        st["code"] = code_version()
        st["next"] = wake.strftime("%Y-%m-%d %H:%M")
        write_state(st)
        if once:
            return 0
        time.sleep(max(5.0, min(30.0 if watching else 300.0, (wake - ist_now()).total_seconds() + 5)))


def setup():
    """A new trading folder: NSE's lists from the pack, and trader/config.json from the example (paper)."""
    os.makedirs(os.path.join("trader", "state"), exist_ok=True)
    made = []
    src = os.path.join(CODE, "trader")
    for f in sorted(os.listdir(src)):
        dst = os.path.join("trader", f)
        if not os.path.exists(dst):
            shutil.copy(os.path.join(src, f), dst)
            made.append(dst)
    cfg = os.path.join("trader", "config.json")
    if not os.path.exists(cfg):
        shutil.copy(os.path.join(CODE, "trader-budget", "config.example.json"), cfg)
        made.append(cfg)
    print("Trading folder %s: %s." % (os.getcwd(), ("added " + ", ".join(made)) if made else "nothing to add"))
    if not os.path.exists(os.path.join("trader", "forward.json")):
        print("No frozen rule yet: forward.py start --rule ... (see the README), or copy your trader/forward.json in.")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="The day's schedule in one process (trader-broker).")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("run").add_argument("--once", action="store_true", help="one check, then exit (tests)")
    sub.add_parser("setup")
    n = sub.add_parser("now")
    n.add_argument("job", choices=sorted(JOBS))
    p = sub.add_parser("plan")
    p.add_argument("--now", help="pretend it is this IST time, YYYY-MM-DD HH:MM")
    a = ap.parse_args(argv)
    if a.cmd == "run":
        print("scheduler: trading folder %s, code %s (%s), India time %s, alerts %s" % (
            os.getcwd(), CODE, code_version(), ist_now().strftime("%Y-%m-%d %H:%M"),
            "on" if os.environ.get("NOTIFY_URL") else "off"), flush=True)
        return loop(a.once)
    if a.cmd == "setup":
        return setup()
    if a.cmd == "now":
        codes = run_job(a.job, ist_now(), folder_settings())
        print("%s: exit %s (log in %s)" % (a.job, codes, LOGS))
        return 0 if all(c == 0 for c in codes) else 1
    if a.cmd == "plan":
        now = datetime.datetime.strptime(a.now, "%Y-%m-%d %H:%M") if a.now else ist_now()
        jobs, wake = due(now, read_state().get("done", {}), folder_settings())
        print("At %s IST: due now %s; next wake %s." % (now.strftime("%Y-%m-%d %H:%M"), ", ".join(jobs) or "nothing",
                                                     wake.strftime("%Y-%m-%d %H:%M")))
        return 0
    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
