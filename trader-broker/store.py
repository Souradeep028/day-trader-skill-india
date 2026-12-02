"""trader-broker's files: the broker log and the portfolio, their lock, and the clock they are stamped with.

Every write of trader/state/broker.json and trader/state/portfolio.json goes through write_json (logged first in
ledger.sqlite3, then written whole or not at all), under state_lock (trader/state/broker.lock), and a fill's writes
to both are one transaction (atomic). load_state, latest and status_of read the log back."""

import contextlib
import os
import re
import sqlite3
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import ledger  # noqa: E402
import tradercore  # noqa: E402
from tradercore import fingerprint  # noqa: E402


class TicketError(Exception):
    pass


# ---------------------------------------------------------------- time (India, IST)

# the time helpers: core/tradercore.py has the one copy
ist_offset, to_ist, ist_to_utc = tradercore.ist_offset, tradercore.to_ist, tradercore.ist_to_utc


def parse_now(text):
    """--now -> naive UTC (core/tradercore.py's parse_now, raising this tool's error)."""
    return tradercore.parse_now(text, TicketError)


def ist_iso(now_utc):
    """naive UTC -> "2026-10-19T10:15:00+05:30" (IST wall clock with its offset)."""
    return "%s+05:30" % to_ist(now_utc).replace(microsecond=0).isoformat()


# ---------------------------------------------------------------- files

def read_json(path, what, required=True):
    return tradercore.read_json(path, what, TicketError, required)


BACKED_UP = ("broker.json", "portfolio.json")   # the only record of every fill: a copy a day, the last BACKUP_DAYS
BACKUP_DAYS = 14


def write_json(path, data):
    """Write the whole file durably: to a temporary file, flushed to the disk, renamed over the old one, and the
    folder flushed too, so a power cut or a killed container leaves the old file or the new one, never an empty
    one. The broker log and the paper portfolio are logged in the ledger first (ledger.py: trader/state/
    ledger.sqlite3), and keep a copy from before each day's first write (backups/, next to them)."""
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    if os.path.basename(path) in BACKED_UP and os.path.exists(path):
        _daily_backup(path)
    if os.path.basename(path) not in ledger.FILES:
        ledger.write_file(path, data)
        return
    folder = _ledger_dir(path)
    txn = getattr(_LOCAL, "txn", None)
    try:
        with ledger.Ledger(folder) as lg:
            lg.write(path, data, _writer(), txn[1] if txn and txn[0] == folder else None)
    except (ledger.LedgerError, sqlite3.Error) as e:
        # the file is the record every tool reads: it is written whatever the ledger says, and the miss is noted
        # (doctor fails on it; the next write logs the file as an outside edit)
        ledger.mark_broken(folder, "%s: %s" % (os.path.basename(path), e))
        print("WARNING: the ledger did not take this write of %s (%s): the file is written anyway" % (path, e),
              file=sys.stderr)
        ledger.write_file(path, data)


def _ledger_dir(path):
    """The ledger beside the broker log: the folder of the broker log's lock this thread holds, else the broker
    log's own folder, else (a portfolio written without the lock) its state/ folder when there is one."""
    for lock, depth in getattr(_LOCAL, "held", {}).items():
        if depth:
            return os.path.dirname(lock)
    here = os.path.dirname(os.path.abspath(path))
    if os.path.basename(path) == "broker.json":
        return here
    state = os.path.join(here, "state")
    return state if os.path.isdir(state) else here


def _writer():
    """Who wrote: 'ticket.py fill', 'autopilot.py run', 'guardian.py run' (the program and its command)."""
    words = [x for x in sys.argv[1:2] if re.match(r"^[a-z][a-z-]*$", x)]
    return " ".join([os.path.basename(sys.argv[0] or "python")] + words)


_fsync_dir = ledger._fsync_dir


def _daily_backup(path):
    """trader/state/backups/broker-2026-11-05.json: the file as it was before today's first write. Never raises:
    a backup that cannot be made must not stop a fill being logged."""
    import shutil
    try:
        folder = os.path.join(os.path.dirname(path) or ".", "backups")
        stem = os.path.splitext(os.path.basename(path))[0]
        dest = os.path.join(folder, "%s-%s.json" % (stem, time.strftime("%Y-%m-%d")))
        if os.path.exists(dest):
            return
        os.makedirs(folder, exist_ok=True)
        shutil.copy2(path, dest)
        mine = sorted(f for f in os.listdir(folder) if f.startswith(stem + "-") and f.endswith(".json"))
        for old in mine[:-BACKUP_DAYS]:
            os.remove(os.path.join(folder, old))
    except OSError:
        pass


STATE_WAIT = 300.0      # seconds a writer waits for the broker log (an autopilot pass is stopped at 240)
_LOCAL = threading.local()   # .held: lock path -> how deeply this thread holds it (state_lock is re-entrant)


@contextlib.contextmanager
def state_lock(state_path, wait=None, say=None):
    """Hold trader/state/broker.lock (next to the broker log) while reading and writing the log and the paper
    portfolio. Every writer takes it: ticket.py's commands, the guardian's fill sync and the paper autopilot from
    its first read of the log to its last write (its charts are fetched before, so it holds the lock for well
    under a second). Without it, a writer that read the log and wrote it later would silently drop a record
    written in between. Taking it settles the ledger first (settle). Re-entrant within one thread. Waits up to `wait` seconds (STATE_WAIT), telling `say` once that
    it is waiting, then raises TicketError. A lock left by a crashed process is freed by the system (or, where
    there are no file locks, expires after 15 minutes)."""
    wait = STATE_WAIT if wait is None else wait
    path = os.path.join(os.path.dirname(os.path.abspath(state_path)), "broker.lock")
    held = _LOCAL.__dict__.setdefault("held", {})
    if held.get(path):
        held[path] += 1
        try:
            yield path
        finally:
            held[path] -= 1
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        import fcntl
    except ImportError:
        fcntl = None
    deadline, told, handle = time.time() + wait, False, None
    while handle is None:
        try:
            if fcntl:
                fh = open(path, "a+")
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    handle = fh
                except OSError:
                    fh.close()
            else:
                if os.path.exists(path) and time.time() - os.path.getmtime(path) > 900:
                    os.remove(path)
                handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except OSError:
            handle = None
        if handle is not None:
            break
        if time.time() >= deadline:
            raise TicketError("the broker log is busy (%s is held, by an autopilot pass or another command) for "
                              "over %d seconds: try again in a minute" % (path, int(wait)))
        if say and not told:
            say("Waiting for %s: another command or an autopilot pass is writing the broker log." % path)
            told = True
        time.sleep(0.2)
    held[path] = 1
    try:
        settle(os.path.dirname(path), say)
        yield path
    finally:
        held[path] = 0
        if fcntl:
            handle.close()
        else:
            os.close(handle)
            try:
                os.remove(path)
            except OSError:
                pass


def settle(folder, say=None):
    """With the lock just taken: the ledger rolls back a fill a dead process left half-written and brings the
    broker log and the portfolio back in line with it (ledger.Ledger.reconcile). Never raises: a ledger that
    cannot be read must not stop the trading day (doctor and ledger.py verify say so). Also clears the temporary
    files a write killed before its rename left here and beside the portfolio (tradercore.sweep_temps)."""
    for d in (folder, os.path.dirname(os.path.abspath(folder))):
        tradercore.sweep_temps(d)
    if not ledger.exists(folder):
        return []
    try:
        with ledger.Ledger(folder) as lg:
            notes = lg.reconcile()
    except (ledger.LedgerError, sqlite3.Error, OSError, ValueError) as e:
        notes = ["the ledger could not be checked (%s): python3 trader-broker/ledger.py verify" % e]
    for n in notes:
        (say or (lambda m: print(m, file=sys.stderr)))("Ledger: " + n)
    return notes


@contextlib.contextmanager
def atomic(state_path, say=None):
    """One fill as one change: the writes inside (the leg, the portfolio, the log's fill record) are one ledger
    transaction, under the broker log's lock. A process killed part-way is rolled back the next time the lock
    is taken, so the portfolio never holds a fill the log does not. An exception raised inside keeps what was
    written, as it always has: only a process that died mid-way is undone."""
    with state_lock(state_path, say=say) as lock:
        folder = os.path.dirname(lock)
        if getattr(_LOCAL, "txn", None):
            yield
            return
        try:
            with ledger.Ledger(folder) as lg:
                tid = lg.begin(_writer())
        except (ledger.LedgerError, sqlite3.Error) as e:
            ledger.mark_broken(folder, "a transaction did not open: %s" % e)
            yield
            return
        _LOCAL.txn = (folder, tid)
        try:
            yield
        finally:
            _LOCAL.txn = None
            try:
                with ledger.Ledger(folder) as lg:
                    lg.end(tid)
            except (ledger.LedgerError, sqlite3.Error) as e:
                ledger.mark_broken(folder, "transaction %d did not close: %s" % (tid, e))


def rec_day(rec):
    """The trading day a decision belongs to: its "date" (the day it was made under), else the day of "at"."""
    return str(rec.get("date") or str(rec.get("at", ""))[:10])


# ---------------------------------------------------------------- state

def load_state(path):
    return read_json(path, "broker state", required=False) or {"orders": []}


def latest(state, fp, today):
    """The latest decision recorded today for this fingerprint, or None."""
    found = None
    for rec in state.get("orders", []):
        if rec.get("fingerprint") == fp and rec_day(rec) == today:
            found = rec
    return found


def risk_verdict(risk, fp, today):
    if not risk:
        return None, "trader-risk has not checked these orders (run check.py)"
    if risk.get("date") != today:
        return None, "the risk check is from %s, not today; run check.py again" % risk.get("date")
    for r in risk.get("results", []):
        if r.get("fingerprint") == fp:
            return r, None
    return None, "this exact order was not in the last risk check (it changed or is new); run check.py again"


def status_of(order, risk, state, today):
    """(ready, label, risk_result)"""
    fp = fingerprint(order)
    rv, why = risk_verdict(risk, fp, today)
    if rv is None:
        return False, "NOT READY: " + why, None
    if rv.get("verdict") != "PASS":
        return False, "BLOCKED by trader-risk: " + "; ".join(rv.get("reasons", [])), rv
    rec = latest(state, fp, today)
    if rec:
        st = rec.get("status")
        if st == "approved":
            return False, "APPROVED by you at %s, waiting for the order to be placed" % rec.get("at"), rv
        return False, "DONE: %s at %s" % (st, rec.get("at")), rv
    return True, "READY: trader-risk PASS, waiting for your yes", rv


def kind_of(order, rv):
    """entry or exit, as trader-risk saw it (older checks: a buy is an entry)."""
    if rv and rv.get("kind"):
        return rv["kind"]
    return "entry" if str(order.get("side", "")).lower() == "buy" else "exit"
