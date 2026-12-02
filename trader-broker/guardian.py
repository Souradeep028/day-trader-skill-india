#!/usr/bin/env python3
"""The live guardian for trader-broker: keeps every live intraday position protected at Zerodha, by itself.
Standard library only.

    python3 guardian.py login --request-token TOKEN     # once a day: KITE_API_KEY and KITE_API_SECRET in the env
    python3 guardian.py run                             # DRY RUN: reads Kite every 5 seconds, prints what it would do
    python3 guardian.py run --arm                       # live: does it, 9:15 to 15:30 IST, then exits
    python3 guardian.py once --arm                      # one pass
    python3 guardian.py plan --positions pos.json --broker-orders ord.json --now "2026-11-05 10:05"   # offline

Why. Kite has no bracket order for stocks, so a live entry's stop-loss and target are separate orders placed AFTER
the entry fills, each behind its own approval in Kite. Until then the position is unprotected, and when the target
fills nothing cancels the stop, which can later open the opposite position. The guardian closes that gap without
anyone at the keyboard.

What it may do. It can only REDUCE or PROTECT what is already open. Every action is decided from one snapshot of
Kite's positions and orders, then checked again against a FRESH snapshot just before it is sent, and dropped if it
no longer holds. A snapshot reads the positions on both sides of the orders and is taken only when they held still,
so a fill between the two requests cannot make a stop look missing (snapshot()):
  protect     an open MIS position whose stop-losses cover fewer shares than it holds gets an SL-M on the closing
              side for the shortfall, at the stop you approved (trader/state/broker.json). A position the pack did
              not plan gets one at the max loss a live entry would get now (the max loss per trade after the
              drawdown cut and the live ramp) from its average price (guardian_unplanned "max_loss", the
              default; "alert" only alerts). Never more stop shares than the position holds.
  restore     a stop moved further from the price than the approved stop is moved back to it (only ever tighter).
  through     the price is already past the approved stop and the stops do not cover the position: the closing
              orders are cancelled and the position is closed at market. A position the pack did not plan is
              never closed this way, only alerted.
  trim        stops or targets for more shares than are held (the extra would open the opposite position): the
              pack's own (tag dts...) are cancelled or cut down to the position.
  orphan      a stop or target of the pack's (tag dts...) still open on a symbol that is now flat: cancelled. An
              entry order still waiting is left alone.
  flat-by     at your flat_by (15:10): every pending MIS order other than a position's stops is cancelled; then each
              stop is turned into a MARKET order in one modify (so the position is never left without one) and
              whatever the stops do not cover is closed at market. More stops than shares, or a stop Kite would
              not convert: the stops are cancelled and the position closed at market. After 5 rejected closes on
              a symbol it stops sending and alerts (Zerodha's own square-off at about 15:20 is then the backstop).
It never opens or adds to a position, never places an order on a symbol it does not hold, never touches delivery
(CNC) positions or another exchange, and never widens a stop. After 2 rejected stops on a symbol it stops placing
stops there: a position you approved is then closed at market (its targets cancelled first), one the pack did not
plan is alerted. A timed-out order is never re-sent blind: the next pass finds it by its tag (dtsg...).

Kite's rules. Every MARKET and SL-M order carries market_protection (-1, Kite's automatic protection, unless
"guardian_market_protection" in trader/config.json says otherwise; null leaves it out): from 1 April 2026 Kite
rejects API market orders without it. Orders are only accepted from the static IP registered with your Kite app:
set "kite_static_ip" in the config and an armed guardian checks this machine's address at the start, and alerts
at once when Kite refuses an order for its IP. Requests are paced (110 ms apart, under Kite's 10 a second) and
a 429, which Kite did nothing with, is tried again after 1 and 2 seconds. Ticks: NSE sets each stock's tick from last month's close, so the
guardian reads every NSE stock's tick from Kite's instrument list once a day (trader/state/ticks.json, which
exit.py and trader-risk use too); without it a stop it computes goes on the tick of the band above the price,
which is valid either way.

Arming. Without --arm nothing is sent: each pass prints the actions it would take. --arm also needs "paper": false
in trader/config.json. The stop switch (trader/STOP) does not stop the guardian: it only ever gets you out.
Kite credentials: KITE_API_KEY and KITE_ACCESS_TOKEN in the environment, or trader/state/kite_session.json written by
`login` (readable by you only). Kite's access token expires every morning; the API secret is never stored. Typed
into a terminal or a file, never into the chat.

Order updates. Kite pushes every order change (a fill above all) to its WebSocket the moment it happens; the
looping, armed guardian listens there (kitews.py) and runs its next pass at once instead of at the end of the 5
seconds, so a fresh fill gets its stop in about a second. The message only wakes it: what it does is still decided
from a fresh read of Kite's book. A dropped link reconnects by itself and the 5-second reads go on throughout.
"guardian_order_updates": false in trader/config.json turns it off.

Fills. On a live account each pass also logs Kite's executed trades in trader/state/broker.json and
trader/portfolio.json (ticket.py sync: once each, by trade id), so the risk check's daily, weekly, streak and
drawdown limits count the stops and closes it placed, not only the fills typed in by hand. --no-sync turns it off.

Liveness. Every pass writes trader/state/guardian.json; trader-risk blocks live entries unless it is armed and
checked in within 60 seconds ("require_guardian"), the scheduler alerts when it goes quiet during the session,
and doctor reports it. A crash, Ctrl-C or docker stop during the session sends an alert on the way down. For an
alert even when this machine dies, set GUARDIAN_PING_URL to a dead-man's switch (a healthchecks.io check, say):
it is pinged once a minute while armed, and the service tells you when the pings stop.

Alerts go to NOTIFY_URL (as the scheduler's), the actions to trader/state/guardian-log.jsonl, the heartbeat to
trader/state/guardian.json. Check SEBI's and Zerodha's rules for orders sent through the API (a registered static IP,
market protection on market orders) at developers.kite.trade before arming it. Not financial advice.
"""

import argparse
import datetime
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import tradercore  # noqa: E402  (core/: the shared clock, calendar, charges and files)
tradercore.use("trader-risk")
import ticket  # noqa: E402
import check  # noqa: E402
import riskbase  # noqa: E402
import kitews  # noqa: E402  (Kite's pushed order updates: a pass at once on a fill)
from kiteapi import Kite, KiteError, send  # noqa: E402
from kitebook import (  # noqa: E402
    STATE_DIR, book, load_ticks,
    plans_today, snapshot)
from guardrules import decide, unplanned_max_loss, validate  # noqa: E402

POLL = 5                          # seconds between passes
ROUNDS = 3                        # decide and act up to this many times a pass (a cancel, then the close)
FAIL_ALERT = 3                    # consecutive failed reads of Kite before an alert
OPEN = datetime.time(9, 15)
CLOSE = datetime.time(15, 30)
SESSION = os.path.join(STATE_DIR, "kite_session.json")
HEARTBEAT = os.path.join(STATE_DIR, "guardian.json")
LOG = os.path.join(STATE_DIR, "guardian-log.jsonl")
CONVERT_FAILED = set()            # stops Kite would not turn into a MARKET order today: closed the old way instead
IP_REFUSED = re.compile(r"\bIP\b|ip address|whitelist|static ip", re.I)


class GuardianError(Exception):
    pass


# ---------------------------------------------------------------- one pass

def session_open(now_ist):
    d = now_ist.date()
    if d.weekday() >= 5 or riskbase.NSE_HOLIDAYS.get(d.isoformat()):
        return False
    return OPEN <= now_ist.time() < CLOSE


def one_pass(kite, state, cfg, now_utc, armed, say=print, log=None, forward=None, ticks=None):
    """Read Kite, decide, act (if armed), up to ROUNDS times. Returns {"actions": [...], "alerts": [...]}."""
    now_ist = check.to_ist(now_utc)
    today = now_ist.date().isoformat()
    plans = plans_today(state, today)
    loss = unplanned_max_loss(cfg, state, forward, today)
    done, alerts, seen = [], [], set()
    for _ in range(ROUNDS):
        pos, orders, others = snapshot(kite)
        if others and not done:
            say("not managed (delivery or another exchange): %s" % ", ".join(others))
        acts, al = decide(pos, orders, plans, now_ist, cfg, loss, ticks, CONVERT_FAILED)
        alerts.extend(x for x in al if x not in alerts)
        acts = [a for a in acts if key(a) not in seen]
        if not acts:
            break
        for a in acts:
            seen.add(key(a))
            fpos, forders, _ = snapshot(kite) if armed else (pos, orders, others)
            why_not = validate(a, fpos, forders)
            rec = {"at": check.to_ist(now_utc).strftime("%Y-%m-%dT%H:%M:%S+05:30"), "action": a, "armed": armed}
            if why_not:
                rec["result"] = "skipped: " + why_not
            elif not armed:
                rec["result"] = "dry run"
            else:
                o = next((x for x in forders if x["id"] == a.get("order_id")), None)
                try:
                    rec["result"] = send(kite, a, o, cfg)
                except KiteError as e:
                    rec["result"] = "failed: %s" % e
                    alerts.append("%s: %s failed: %s" % (a["symbol"], a["why"], e))
                    if a["do"] == "modify" and a.get("order_type") == "MARKET":
                        CONVERT_FAILED.add(a["order_id"])          # cancel and close it the old way instead
                    if IP_REFUSED.search(str(e)):
                        alerts.append("Kite refuses orders from this machine's IP address (%s): register this "
                                      "machine's static IP with your Kite app (developers.kite.trade, IP Whitelist) "
                                      "and set \"kite_static_ip\". Until then the guardian can place, change and "
                                      "cancel nothing: positions are NOT protected" % e)
            say("%s  %s  [%s]" % (a["phase"].upper(), a["why"], rec["result"]))
            if log:
                log(rec)
            done.append(rec)
        if not armed:
            break
    return {"actions": done, "alerts": alerts}


def sync_fills(kite, state_path, portfolio_path, cfg, now_utc, say=print):
    """Today's executed Kite trades into the broker log and the portfolio (ticket.py sync), so the risk check's
    limits see every live fill, the guardian's own stops and closes included. Returns the records added."""
    try:
        with ticket.state_lock(state_path, wait=10):
            added, warns = ticket.sync(kite.trades(), state_path, portfolio_path, cfg, now_utc)
    except ticket.TicketError as e:
        say("fills not synced this pass: %s" % e)
        return []
    for r in added:
        say("FILL  logged %s (Kite order %s)" % (r["plain"], r["broker_order_id"]))
    for w in warns:
        say("WARNING  " + w)
    return added


def key(a):
    return (a["do"], a["symbol"], a.get("order_id"), a.get("side"), a.get("order_type"), a.get("phase"))


# ---------------------------------------------------------------- files, credentials, the loop

def append_log(path):
    def write(rec):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
    return write


def credentials(path=SESSION):
    key_, token = os.environ.get("KITE_API_KEY"), os.environ.get("KITE_ACCESS_TOKEN")
    if key_ and token:
        return key_, token
    doc = ticket.read_json(path, "Kite session", required=False) or {}
    if doc.get("api_key") and doc.get("access_token"):
        return doc["api_key"], doc["access_token"]
    raise GuardianError("no Kite session: set KITE_API_KEY and KITE_ACCESS_TOKEN, or run guardian.py login "
                        "--request-token <token from Kite's login redirect>")


def notify(text):
    try:
        import scheduler
        return scheduler.notify("guardian: " + text)
    except Exception:  # noqa: BLE001  (an alert that cannot be sent must not stop the guardian)
        return False


def heartbeat(path, now_utc, armed, res=None, error=None, stopped=None):
    """trader/state/guardian.json: when it last checked in (IST), armed or not, the last error, and why it stopped.
    trader-risk blocks live entries unless it is armed and fresh; the scheduler and doctor read it too."""
    try:
        doc = ticket.read_json(path, "guardian heartbeat", required=False) or {}
    except ticket.TicketError:
        doc = {}
    today = check.to_ist(now_utc).date().isoformat()
    if doc.get("date") != today:
        doc = {"date": today, "actions": 0}
    doc.update({"alive": check.to_ist(now_utc).strftime("%Y-%m-%d %H:%M:%S"), "armed": armed, "error": error,
                "stopped": stopped})
    if res:
        doc["actions"] = doc.get("actions", 0) + sum(1 for r in res["actions"] if r["result"] not in ("dry run",)
                                                     and not r["result"].startswith("skipped"))
        doc["alerts"] = res["alerts"][-10:]
    ticket.write_json(path, doc)


def ping(url):
    """A dead-man's switch (GUARDIAN_PING_URL, e.g. a healthchecks.io check): a GET each minute while armed and
    passing. The service alerts you when the pings stop, even if this machine is off. Never raises."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "day-trader-guardian"}),
                                    timeout=5):
            return True
    except Exception:  # noqa: BLE001
        return False


def check_ip(cfg, say=print, lookup=None):
    """An armed guardian's first look: is this machine's public IP the static IP registered with the Kite app
    ("kite_static_ip")? Kite refuses API orders from any other address (1 April 2026). Says and alerts; never
    refuses to run (reading positions works from anywhere, and the lookup itself can be wrong). Returns
    True (it matches), False (it does not) or None (unknown)."""
    want = tradercore.static_ips(cfg)
    if not want:
        say("WARNING  \"kite_static_ip\" is not set in trader/config.json: Kite takes API orders only from the "
            "static IP registered with your app, so the guardian cannot check it is sending from that address")
        return None
    got = (lookup or tradercore.public_ip)()
    if not got:
        say("WARNING  could not look up this machine's public IP: is it %s, the one Kite has?" % " or ".join(want))
        return None
    if got in want:
        return True
    msg = ("this machine's public IP is %s, not the static IP registered with Kite (%s): Kite will refuse every "
           "order the guardian sends. Positions are NOT protected until it runs from that address"
           % (got, " or ".join(want)))
    say("ALERT  " + msg)
    notify(msg)
    return False


def stop_reason_of(e):
    if isinstance(e, KeyboardInterrupt):
        return "stopped by hand (Ctrl-C)"
    if isinstance(e, SystemExit):
        return "stopped by a signal (exit %s)" % e.code
    return "crashed: %s: %s" % (type(e).__name__, e)


def acquire(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fh = open(path, "a+")
    try:
        import fcntl
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except ImportError:
        pass
    except OSError:
        fh.close()
        raise GuardianError("another guardian is running (%s is held)" % path)
    return fh


def load_cfg(path):
    cfg = dict(check.DEFAULTS)
    cfg.update(check.inr_keys(ticket.read_json(path, "config", required=False) or {}))
    return cfg


def save_session(path, api_key, access_token, now_utc=None):
    """Today's Kite session, readable by you only. The API secret is never written."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"api_key": api_key, "access_token": access_token,
                   "date": check.to_ist(now_utc or check.parse_now(None)).date().isoformat()}, fh)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def cmd_login(a):
    key_, secret = os.environ.get("KITE_API_KEY"), os.environ.get("KITE_API_SECRET")
    if not key_ or not secret:
        raise GuardianError("set KITE_API_KEY and KITE_API_SECRET in the environment (never in the chat)")
    data = Kite(key_, None).session(a.request_token, secret)
    save_session(a.session, key_, data["access_token"])
    print("Kite session saved to %s (you only). It expires tomorrow morning." % a.session)
    return 0


def cmd_plan(a):
    pos, orders, others = book(ticket.read_json(a.positions, "Kite positions"),
                               ticket.read_json(a.broker_orders, "Kite orders"))
    now_ist = check.to_ist(check.parse_now(a.now))
    state, today = ticket.load_state(a.state), now_ist.date().isoformat()
    cfg = load_cfg(a.config)
    acts, alerts = decide(pos, orders, plans_today(state, today), now_ist, cfg,
                          unplanned_max_loss(cfg, state, ticket.read_json(a.forward, "forward test", required=False),
                                             today))
    if a.json:
        print(json.dumps({"actions": acts, "alerts": alerts, "not_managed": others}, indent=2))
        return 0
    for x in acts:
        bad = validate(x, pos, orders)
        print("%s  %s%s" % (x["phase"].upper(), x["why"], ("  [would be skipped: %s]" % bad) if bad else ""))
    for x in alerts:
        print("ALERT  " + x)
    if not acts and not alerts:
        print("OK: every MIS position is covered, nothing left over")
    return 0


def forever(a, clock=None, sleep=time.sleep, runner=None, loops=None):
    """--forever (the Docker service): guard every session, wait out the nights and weekends, and read the day's Kite
    session afresh each morning. With no session (or one that expired) it alerts once a day and tries again every
    minute, so `guardian.py login` in the container is all a morning needs. A crash still ends it (the container
    restarts it)."""
    clock = clock or (lambda: check.parse_now(None))
    runner = runner or run
    told, n = None, 0
    while loops is None or n < loops:
        n += 1
        now_ist = check.to_ist(clock())
        today = now_ist.date().isoformat()
        if not session_open(now_ist):
            sleep(60)
            continue
        try:
            credentials(a.session)
        except GuardianError as e:
            if told != today:
                told = today
                notify("no Kite session for %s: run guardian.py login. Positions are NOT being guarded" % today)
                print("guardian: %s" % e, file=sys.stderr, flush=True)
            sleep(60)
            continue
        try:
            code = runner(a, loop=True)
        except GuardianError as e:                     # refused (a paper config, another guardian running)
            if told != today + "!":
                told = today + "!"
                notify("cannot guard today: %s" % e)
                print("guardian: %s" % e, file=sys.stderr, flush=True)
            code = 2
        if code:                                       # the session expired, or it was refused: try again soon
            sleep(60)
    return 0


SETTLE = 0.3                      # seconds after a pushed order update before the pass: Kite's positions follow


def start_order_updates(cfg, kite, wake, say=None):
    """Listen to Kite's pushed order updates in a background thread; each one sets `wake`, so the loop runs a pass
    at once instead of at the end of its 5 seconds. Off with "guardian_order_updates": false. Returns the stop
    event (set it to end the thread), or None."""
    if cfg.get("guardian_order_updates", True) is False or not getattr(kite, "api_key", None):
        return None
    stop = threading.Event()
    t = threading.Thread(target=kitews.order_updates, name="kite-order-updates", daemon=True,
                         args=(kitews.kite_url(kite.api_key, kite.token), lambda data: wake.set(), stop),
                         kwargs={"say": say or (lambda s: print(s, flush=True))})
    t.start()
    return stop


def wait_for_pass(every, wake, sleep=time.sleep):
    """Until the next pass: `every` seconds, or less when Kite pushes an order update (then SETTLE more, so the
    positions the pass reads have caught up with the fill). Returns True when an update woke it."""
    if wake.wait(every):
        wake.clear()
        sleep(SETTLE)
        return True
    return False


def _guard(a, kite, cfg, armed, now, now_ist, st):
    """One guarded pass: the day's ticks, one_pass, the fills synced, new alerts sent, the heartbeat, the ping.
    st: what the loop keeps between passes ({"told", "last_ping", "ping_url", "ticks", "ticks_day"})."""
    say = lambda s: print(s, flush=True)  # noqa: E731
    today = now_ist.date().isoformat()
    if st["ticks_day"] != today:
        st["ticks_day"] = today
        st["ticks"] = load_ticks(kite, today, say=say)
    state = ticket.load_state(a.state)
    res = one_pass(kite, state, cfg, now, armed, say=say, log=append_log(LOG),
                   forward=ticket.read_json(a.forward, "forward test", required=False), ticks=st["ticks"])
    if not cfg.get("paper", True) and not a.no_sync:
        sync_fills(kite, a.state, a.portfolio, cfg, now, say=say)
    for x in res["alerts"]:
        if x not in st["told"]:
            st["told"].add(x)
            print("ALERT  " + x, flush=True)
            notify(x)
    heartbeat(HEARTBEAT, now, armed, res)
    if armed and st["ping_url"] and time.time() - st["last_ping"] >= 60:
        st["last_ping"] = time.time() if ping(st["ping_url"]) else st["last_ping"]


def run(a, loop):
    if loop and getattr(a, "forever", False) and not a.now:
        a.forever = False
        try:
            return forever(a)
        finally:
            a.forever = True
    cfg = load_cfg(a.config)
    armed = bool(a.arm)
    if armed and cfg.get("paper", True):
        raise GuardianError("--arm needs a live account (\"paper\": false in %s): on paper there is nothing at the "
                            "broker to guard" % a.config)
    kite = Kite(*credentials(a.session))
    lock = acquire(os.path.join(STATE_DIR, "guardian.lock"))
    print("guardian %s, every %ss, flat-by %s" % ("ARMED" if armed else "DRY RUN (add --arm to act)", a.every,
                                                    cfg.get("flat_by")), flush=True)
    fails = 0
    st = {"told": set(), "last_ping": 0.0, "ping_url": os.environ.get("GUARDIAN_PING_URL", ""), "ticks": None,
          "ticks_day": None}
    if armed:
        check_ip(cfg, say=lambda s: print(s, flush=True))
    wake = threading.Event()
    updates = start_order_updates(cfg, kite, wake) if loop and armed and not a.now else None
    try:
        import signal
        old_term = signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))    # docker stop: say so, then go
    except (ImportError, ValueError):
        signal, old_term = None, None
    try:
        while True:
            now = check.parse_now(a.now) if a.now else check.parse_now(None)
            now_ist = check.to_ist(now)
            if not a.now and not session_open(now_ist):
                if loop and now_ist.time() >= CLOSE:
                    print("the session is over", flush=True)
                    heartbeat(HEARTBEAT, now, armed, stopped="the session is over")
                    return 0
                if not loop:
                    print("the market is not open (%s IST): nothing to guard" % now_ist.strftime("%a %H:%M"))
                    return 0
                time.sleep(a.every)
                continue
            try:
                _guard(a, kite, cfg, armed, now, now_ist, st)
                fails = 0
            except KiteError as e:
                fails += 1
                heartbeat(HEARTBEAT, now, armed, error=str(e))
                print("Kite: %s" % e, flush=True)
                if e.kind == "TokenException":
                    notify("the Kite session has expired: run guardian.py login. Positions are NOT being guarded")
                    heartbeat(HEARTBEAT, now, armed, error=str(e), stopped="the Kite session expired")
                    return 1
                if fails == FAIL_ALERT:
                    notify("cannot read Kite (%s), %d passes in a row: positions are NOT being guarded" % (e, fails))
            if not loop:
                return 0
            wait_for_pass(a.every, wake)
    except BaseException as e:            # a crash, Ctrl-C or docker stop: say so before going
        why = stop_reason_of(e)
        now = check.parse_now(a.now) if a.now else check.parse_now(None)
        try:
            heartbeat(HEARTBEAT, now, armed, error=why if not isinstance(e, (KeyboardInterrupt, SystemExit)) else None,
                      stopped=why)
        except Exception:  # noqa: BLE001  (the alert below matters more than the file)
            pass
        if armed and (a.now or session_open(check.to_ist(now))):
            notify("STOPPED during the session, %s: live positions are NOT being guarded" % why)
        print("guardian %s" % why, file=sys.stderr, flush=True)
        if isinstance(e, Exception):
            raise
        return 130 if isinstance(e, KeyboardInterrupt) else 143
    finally:
        if signal is not None and old_term is not None:
            signal.signal(signal.SIGTERM, old_term)
        if updates is not None:
            updates.set()
        lock.close()


def main(argv=None):
    p = argparse.ArgumentParser(description="Keeps live intraday positions protected at Zerodha (risk-only).")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--config", default="trader/config.json")
        sp.add_argument("--state", default="trader/state/broker.json")
        sp.add_argument("--session", default=SESSION)

    for name in ("run", "once"):
        sp = sub.add_parser(name)
        common(sp)
        sp.add_argument("--arm", action="store_true", help="send the orders (default: a dry run)")
        sp.add_argument("--every", type=float, default=POLL, help="seconds between passes")
        sp.add_argument("--now", help="pretend it is this IST time (tests)")
        sp.add_argument("--forever", action="store_true",
                        help="run: every session, waiting out nights and weekends (the Docker service)")
        sp.add_argument("--portfolio", default="trader/portfolio.json")
        sp.add_argument("--forward", default="trader/forward.json", help="the forward test (for the live ramp)")
        sp.add_argument("--no-sync", action="store_true",
                        help="do not log Kite's executed trades (by default each pass does, on a live account)")
    sp = sub.add_parser("plan", help="offline: what it would do with saved Kite positions and orders answers")
    common(sp)
    sp.add_argument("--positions", required=True)
    sp.add_argument("--broker-orders", required=True)
    sp.add_argument("--forward", default="trader/forward.json")
    sp.add_argument("--now")
    sp.add_argument("--json", action="store_true")
    sp = sub.add_parser("login", help="trade Kite's request token for today's access token")
    sp.add_argument("--request-token", required=True)
    sp.add_argument("--session", default=SESSION)
    a = p.parse_args(argv)
    if getattr(a, "now", None) and a.cmd == "run":
        a.cmd = "once"                    # a pinned clock is one pass, never a loop
    try:
        if a.cmd == "login":
            return cmd_login(a)
        if a.cmd == "plan":
            return cmd_plan(a)
        return run(a, loop=a.cmd == "run")
    except (GuardianError, ticket.TicketError, check.RiskError, KiteError) as e:
        print("guardian: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
