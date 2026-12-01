#!/usr/bin/env python3
"""Order tickets and the decision log for trader-broker. Standard library only.

This tool never talks to a broker and never places a real order. It does
its work around the one moment that matters, your yes:

  show        renders each proposed order as a plain-English ticket plus the
              exact calls to the Kite connector's orders tool (mode place) Claude would make (the MIS
              entry, then the SL-M stop-loss and the LIMIT target once the
              entry fills). A bracket shows the max loss at the stop with
              charges. An order is READY only if trader-risk passed THIS exact
              order today (matched by fingerprint) and nobody has decided on it.
  approve     records your explicit yes for ONE order, with your reply word for
              word. It refuses "yes to all", "sure", "ok", a yes that names a
              different stock or amount, and any order that is not READY.
  decline     records a no.
  paper       PAPER account ("paper": true, the default): fills an approved
              order itself at the live price (--price, or a fresh price in
              trader/prices.json) and keeps the bracket's stop-loss and target
              as open paper orders. No broker is involved.
  paper-check fills open paper stop-losses and targets the price has reached
              (an SL-M fills at the price, which can be worse than the stop;
              a target fills at its limit) and prints the day's P&L.
  result      LIVE account: records what happened after Kite's approval of
              card: placed (with Kite's order id), denied, or failed.
  fill        records a fill in trader/portfolio.json (cash, shares, charges).
  flatten     builds a sell ticket that closes a symbol's open position by
              flat_by. It still goes through trader-risk and your yes.
  reconcile   compares what the broker holds with what should be there: every open
              position has ONE stop on the closing side for its full qty, no stop or
              target is left over from a closed trade (it would open the opposite
              position), no entry filled twice, no stop moved further from the plan,
              nothing open past the flat-by. Live: the JSON of the Kite connector's
              portfolio (mode positions) and orders (mode list); paper: the paper account.
              Exit 1 with the fix for each.
  sync        LIVE account: logs Kite's executed trades (the JSON of orders, mode all_trades) as fills, once each by
              trade id, one record per order, so the risk check's daily, weekly, streak and drawdown limits
              see every live fill. Fills already logged by hand are not counted twice. The guardian runs it
              after every pass.
  nofill      LIVE account: records that an approved entry never filled (with why), which clears
              trader-risk's missing-fills block for that stock and day.
  log         prints today's decisions and the realised P&L after charges.
  journal     every closed trade (paper, live or both): win rate, average R, P&L
              after charges, the longest run of losses, by day and by stock.
  tax         a financial year's intraday round trips as a worksheet: gross P&L,
              charges by type, net, and the turnover the tax-audit limits use.

    python3 ticket.py show                    # every order, READY or not
    python3 ticket.py show --index 1 --json   # one ticket as JSON
    python3 ticket.py approve --index 1 --reply "yes"
    python3 ticket.py paper --index 1 --price 1160.50
    python3 ticket.py paper-check --price INFY.NS=1164.80
    python3 ticket.py result --index 1 --status placed --broker-id 251105000123456
    python3 ticket.py fill --symbol INFY.NS --side buy --qty 41 --price 1160.50
    python3 ticket.py flatten --symbol INFY.NS --qty 41
    python3 ticket.py reconcile --paper
    python3 ticket.py reconcile --positions positions.json --broker-orders orders.json
    python3 ticket.py sync --trades trades.json
    python3 ticket.py log

Everything is written to trader/state/broker.json (append only). Every command that writes it (approve,
decline, result, paper, paper-check, fill) holds trader/state/broker.lock while it reads and writes, as the
paper autopilot does, so neither can overwrite the other's records. Each write of the log and the portfolio is
logged first in trader/state/ledger.sqlite3 (ledger.py), and a fill's writes to both are one transaction. Dates are
IST dates; --now "2026-11-05 09:40" pins the clock. Charges are Zerodha's
equity intraday rates on the NSE; "charges" in trader/config.json overrides.
"""

import argparse
import contextlib
import datetime
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import threading
import time
_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (_HERE, os.path.join(os.path.dirname(_HERE), "core")):  # the shared tables: core/tradercore.py
    if os.path.isfile(os.path.join(_p, "tradercore.py")) and _p not in sys.path:
        sys.path.append(_p)
import tradercore  # noqa: E402
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import ledger  # noqa: E402

ORDER_FIELDS = ("symbol", "exchange", "product", "side", "qty", "notional", "type", "time_in_force",
                "limit_price", "stop_price", "trail_price", "trail_percent", "extended_hours", "client_order_id",
                "order_class", "take_profit_limit_price", "stop_loss_stop_price",
                "stop_loss_limit_price", "advanced_instructions")
TIF_WORDS = {"day": "good for today", "ioc": "immediate or cancel"}
PRODUCT_WORDS = {"MIS": "intraday (MIS)", "CNC": "delivery (CNC)"}
KITE_TYPES = {"market": "MARKET", "limit": "LIMIT", "stop": "SL-M", "stop_limit": "SL"}
CHARGES = tradercore.charges("zerodha")  # equity intraday on the NSE: core/brokers/zerodha.json
FRESH_MINUTES = 15
KITE_TOOL = "orders"      # Zerodha's hosted Kite connector (mcp.kite.trade): one tool, the action in "mode"
MARKET_PROTECTION = -1   # Kite's automatic market protection: API MARKET and SL-M orders without it are rejected
                         # (from 1 April 2026); a percentage 1 to 100 sets it by hand
YES_WORDS = ("yes", "y")
BATCH_WORDS = {"all", "every", "everything", "rest", "remaining", "them", "both", "batch", "each"}
DOUBT_WORDS = {"no", "not", "dont", "don't", "wait", "cancel", "stop", "but", "maybe", "later",
               "hold", "unless", "if"}


class TicketError(Exception):
    pass


# ---------------------------------------------------------------- time (India, IST)

# the time helpers: core/tradercore.py has the one copy
ist_offset, to_ist, ist_to_utc = tradercore.ist_offset, tradercore.to_ist, tradercore.ist_to_utc


def parse_now(text):
    """ISO time -> naive UTC. A time without an offset is taken as IST time."""
    if not text:
        return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    t = text.strip().replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise TicketError("--now wants a time like \"2026-11-05 09:40\" (IST) or ...Z (UTC)")
    if dt.tzinfo is None:
        return ist_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def ist_iso(now_utc):
    """naive UTC -> "2026-10-19T10:15:00+05:30" (IST wall clock with its offset)."""
    return "%s+05:30" % to_ist(now_utc).replace(microsecond=0).isoformat()


# ---------------------------------------------------------------- files

def read_json(path, what, required=True):
    if not path or not os.path.exists(path):
        if required:
            raise TicketError("no %s at %s" % (what, path))
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except json.JSONDecodeError as e:
        raise TicketError("%s is not valid JSON: %s" % (path, e))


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


# ---------------------------------------------------------------- the order

def fingerprint(order):
    """Same function as trader-risk/check.py: identifies the exact order."""
    core = {k: order[k] for k in ORDER_FIELDS if k in order and order[k] is not None}
    blob = json.dumps(core, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _str_num(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        f = float(v)
        return str(int(f)) if f == int(f) else repr(f)
    return str(v)


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def order_charges(side, value, rates=None):
    """Charges on one executed intraday order of this value (rupees), each to the paisa: core/tradercore.py's
    order_charges, the one copy, on this module's CHARGES (core/brokers/zerodha.json)."""
    r = dict(CHARGES)
    r.update(rates or {})
    return tradercore.order_charges(side, value, r)


def tradingsymbol(sym):
    """INFY.NS -> INFY: Kite names NSE stocks without Yahoo's suffix."""
    s = str(sym or "").strip().upper()
    return s[:-3] if s.endswith(".NS") else s


def _kite_price(v):
    return round(float(v), 2)


def kite_call(order, side, typ, qty, price=None, trigger=None):
    """One order for the Kite connector's orders tool (mode place). Kite takes numbers as numbers."""
    out = {"mode": "place", "variety": "regular", "exchange": str(order.get("exchange") or "NSE").upper(),
           "tradingsymbol": tradingsymbol(order.get("symbol")), "transaction_type": side.upper(),
           "quantity": int(round(float(qty))), "product": str(order.get("product") or "MIS").upper(),
           "order_type": KITE_TYPES.get(typ, typ.upper()),
           "validity": str(order.get("time_in_force") or "day").upper()}
    if price is not None:
        out["price"] = _kite_price(price)
    if trigger is not None:
        out["trigger_price"] = _kite_price(trigger)
    if out["order_type"] in ("MARKET", "SL-M"):
        out["market_protection"] = MARKET_PROTECTION
    out["tag"] = "dts" + fingerprint(order)[:8]
    return out


def tool_input(order):
    """The Kite calls for this order, in the order Claude makes them:
    [{"step", "when", "tool", "input"}]. A bracket is three orders: Kite has no
    bracket for equity, so the stop-loss and the target go in after the entry
    fills, and the one left open is canceled when the other fills.
    "why" and "plan" are ours and are never sent."""
    side = str(order.get("side", "buy")).lower()
    typ = str(order.get("type", "market")).lower()
    qty = order.get("qty")
    first = kite_call(order, side, typ, qty,
                      order.get("limit_price") if typ in ("limit", "stop_limit") else None,
                      order.get("stop_price") if typ in ("stop", "stop_limit") else None)
    calls = [{"step": "entry" if side == "buy" or is_bracket(order) else "order", "when": "now", "tool": KITE_TOOL,
              "input": first}]
    if is_bracket(order):
        out = "sell" if side == "buy" else "buy"
        if order.get("stop_loss_stop_price") is not None:
            if order.get("stop_loss_limit_price") is not None:
                leg = kite_call(order, out, "stop_limit", qty, order["stop_loss_limit_price"],
                                order["stop_loss_stop_price"])
            else:
                leg = kite_call(order, out, "stop", qty, None, order["stop_loss_stop_price"])
            calls.append({"step": "stop-loss", "when": "after the entry fills", "tool": KITE_TOOL, "input": leg})
        if order.get("take_profit_limit_price") is not None:
            calls.append({"step": "target", "when": "after the entry fills", "tool": KITE_TOOL,
                          "input": kite_call(order, out, "limit", qty, order["take_profit_limit_price"])})
    return calls


def indian_commas(text):
    """"1234567.89" or "1,234,567.89" -> "12,34,567.89" (Indian lakh and crore grouping)."""
    s = str(text).replace(",", "")
    sign = "-" if s.startswith("-") else ""
    whole, dot, frac = s.lstrip("-").partition(".")
    if len(whole) > 3:
        head, groups = whole[:-3], [whole[-3:]]
        while head:
            groups.insert(0, head[-2:])
            head = head[:-2]
        whole = ",".join(groups)
    return sign + whole + dot + frac


def _money(v):
    f = float(v)
    s = indian_commas("{:.2f}".format(f))
    return "₹" + (s[:-3] if s.endswith(".00") else s)


def _p(v):
    return "%.2f" % float(v)


def is_bracket(order):
    oc = str(order.get("order_class") or "").lower()
    legs = order.get("take_profit_limit_price") is not None or order.get("stop_loss_stop_price") is not None
    return oc == "bracket" or (not oc and legs)


def max_loss(order):
    """(rupees, stop) lost if the stop fills exactly at the stop, charges included, or (None, stop)."""
    stop = _f(order.get("stop_loss_stop_price")) or _f((order.get("plan") or {}).get("stop"))
    q = _f(order.get("qty"))
    if not stop or not q:
        return None, stop
    plan = order.get("plan") or {}
    if str(order.get("type", "market")) == "limit" and _f(order.get("limit_price")):
        entry = _f(order["limit_price"])
    elif _f(plan.get("max_loss")) is not None:
        return round(_f(plan["max_loss"]), 2), stop
    else:
        entry = _f(plan.get("entry"))
    if not entry:
        return None, stop
    risk = abs(entry - stop)
    buy, sell = (entry, stop) if stop < entry else (stop, entry)       # a stop overhead is a short's buy back
    ch = order_charges("buy", q * buy)["total"] + order_charges("sell", q * sell)["total"]
    return round(q * int(round(risk * 100)) / 100.0 + ch, 2), stop


def plain_parts(order):
    """The ticket in plain words, one part per line."""
    side = str(order.get("side", "")).upper()
    sym = order.get("symbol", "?")
    typ = str(order.get("type", "market"))
    tif = TIF_WORDS.get(str(order.get("time_in_force", "day")), order.get("time_in_force"))
    prod = str(order.get("product") or "MIS").upper()
    tif = "%s, %s" % (PRODUCT_WORDS.get(prod, prod), tif)
    if is_bracket(order):
        how = "limit %s" % _p(order["limit_price"]) if typ == "limit" and order.get("limit_price") else typ
        parts = ["%s %s %s, %s, %s" % ("SELL SHORT" if side == "SELL" else side, _str_num(order.get("qty")), sym,
                                       how, tif)]
        if order.get("stop_loss_stop_price") is not None:
            leg = "stop-loss %s" % _p(order["stop_loss_stop_price"])
            if order.get("stop_loss_limit_price") is not None:
                leg += " (limit %s)" % _p(order["stop_loss_limit_price"])
            parts.append(leg)
        if order.get("take_profit_limit_price") is not None:
            parts.append("target %s" % _p(order["take_profit_limit_price"]))
        loss, stop = max_loss(order)
        if loss is not None:
            parts.append("max loss about %s with charges if the stop fills at %s (it can fill worse in a fast "
                         "market)" % (_money(loss), _p(stop)))
        return parts
    if order.get("notional") is not None:
        what = "%s of %s" % (_money(order["notional"]), sym)
    else:
        q = _str_num(order.get("qty"))
        what = "%s share%s of %s" % (q, "" if q == "1" else "s", sym)
    if typ == "limit":
        how = "limit order at %s" % _money(order.get("limit_price"))
    elif typ == "stop":
        how = "stop order at %s" % _money(order.get("stop_price"))
    elif typ == "stop_limit":
        how = "stop %s, limit %s" % (_money(order.get("stop_price")), _money(order.get("limit_price")))
    else:
        how = "%s order" % typ.replace("_", " ")
    return ["%s %s, %s, %s" % (side, what, how, tif)]


def plain(order):
    """BUY 41 INFY.NS, market, intraday (MIS), good for today / stop-loss 1149.80 / target 1181.90 /
    max loss about ₹489 with charges ..."""
    return " / ".join(plain_parts(order))


def amount_numbers(order):
    nums = []
    for k in ("notional", "qty", "limit_price", "stop_loss_stop_price", "take_profit_limit_price",
              "stop_loss_limit_price"):
        if order.get(k) is not None:
            v = _f(order[k])
            if v is not None:
                nums.append(v)
    loss, _ = max_loss(order)
    if loss is not None:
        nums.append(loss)
    return nums


def parse_yes(reply, order, batch_symbols=()):
    """Is this reply an explicit yes for THIS one order? Returns (ok, why)."""
    raw = (reply or "").strip()
    if not raw:
        return False, "the reply is empty"
    if "?" in raw:
        return False, "the reply is a question, not a yes"
    words = re.findall(r"[a-z']+", raw.lower())
    if not words or words[0] not in YES_WORDS:
        return False, "only a reply that starts with \"yes\" counts (not ok, sure, go, do it)"
    if BATCH_WORDS & set(words):
        return False, "a yes covers one order at a time, not a batch"
    if DOUBT_WORDS & set(words[1:]):
        return False, "the reply has a condition or a doubt in it; ask again"
    sym = str(order.get("symbol", "")).upper()
    tokens = set(re.findall(r"[A-Z][A-Z0-9&.\-]{0,19}", raw.upper()))
    tokens |= {t[:-3] for t in tokens if t.endswith(".NS")}
    others = {s.upper() for s in batch_symbols} - {sym}
    others |= {o[:-3] for o in others if o.endswith(".NS")}
    others -= {sym[:-3] if sym.endswith(".NS") else sym}
    named = tokens & others
    if named:
        return False, "the reply names %s, but this order is for %s" % (", ".join(sorted(named)), sym)
    nums = [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", raw)]
    if nums:
        want = amount_numbers(order)
        if not any(abs(n - w) < 0.005 for n in nums for w in want):
            return False, "the reply says %s, but this order is %s" % (
                ", ".join(_str_num(n) for n in nums), plain(order))
    return True, "explicit yes for %s" % plain(order)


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


# ---------------------------------------------------------------- rendering

def broker_name(cfg):
    b = str(cfg.get("broker", "zerodha")).lower()
    return {"zerodha": "Zerodha Kite", "kite": "Zerodha Kite"}.get(b, b)


def render(order, idx, total, cfg, risk, state, today):
    ready, label, rv = status_of(order, risk, state, today)
    paper = cfg.get("paper", True)
    acct = "PAPER account (filled here, no broker)" if paper else "LIVE ACCOUNT, REAL MONEY, %s" % broker_name(cfg)
    lines = ["ORDER %d of %d, %s" % (idx, total, acct)]
    for part in plain_parts(order):
        lines.append("  " + part)
    if order.get("why"):
        lines.append("  why: " + order["why"])
    lines.append("  " + label)
    for w in (rv or {}).get("warnings", []):
        lines.append("  note: " + w)
    calls = tool_input(order)
    if paper:
        lines.append("  On your yes, ticket.py paper fills it at the live price. For a live account Claude")
        lines.append("  would make these calls to the Kite connector's orders tool:")
    else:
        lines.append("  Claude will call the Kite connector's orders tool with exactly:")
    for c in calls:
        lines.append("    %s (%s): %s" % (c["step"], c["when"], json.dumps(c["input"])))
    if is_bracket(order):
        lines.append("  Kite has no bracket for stocks: the stop-loss and the target go in once the entry fills,")
        lines.append("  and when one of them fills the other must be canceled (orders, mode cancel).")
    if ready:
        lines.append("  Reply \"yes\" to %s this one order, or \"no\" to skip it."
                     % ("paper trade" if paper else "place"))
        if not paper:
            lines.append("  Kite then asks again (its approval form, or a link to sign in and confirm): nothing is")
            lines.append("  placed until you approve it there.")
    return "\n".join(lines), ready


def ticket_json(order, idx, cfg, risk, state, today):
    ready, label, rv = status_of(order, risk, state, today)
    loss, stop = max_loss(order)
    return {"index": idx, "ready": ready, "status": label, "plain": plain(order),
            "fingerprint": fingerprint(order), "paper": bool(cfg.get("paper", True)),
            "broker": cfg.get("broker", "zerodha"), "tool": KITE_TOOL,
            "calls": tool_input(order), "why": order.get("why", ""),
            "bracket": is_bracket(order), "max_loss": loss, "stop": stop}


# ---------------------------------------------------------------- fills -> portfolio

def apply_fill(portfolio_path, cfg, symbol, side, qty, price, date, short=False):
    """Record a filled order in trader/portfolio.json: cash and shares, with a
    cost-basis lot per buy (oldest lots are relieved first on a sell). The
    order's charges come out of cash too. short=True lets a sale open a short
    (negative shares, a lot of what it sold for); a buy covers a short first."""
    pf = read_json(portfolio_path, "portfolio", required=False)
    if pf is None:
        budget = cfg.get("budget")
        if not budget:
            raise TicketError("no %s yet and no budget in the config to start it from" % portfolio_path)
        # opened_with: the cash it started from, so money_check can replay every fill to today's cash
        pf = {"cash": tradercore.rupees(tradercore.paise(budget)), "opened_with": tradercore.rupees(
            tradercore.paise(budget)), "opened_on": date, "positions": []}
    symbol = symbol.upper()
    qty, price = float(qty), float(price)
    if not (math.isfinite(qty) and math.isfinite(price)) or qty <= 0 or price <= 0:
        raise TicketError("a fill needs a positive qty and price (got %r at %r)" % (qty, price))
    cost_p = tradercore.value_paise(qty, price)
    charges_p = tradercore.paise(order_charges(side, tradercore.rupees(cost_p), cfg.get("charges"))["total"])
    cost = tradercore.rupees(cost_p)
    pos = None
    for p in pf.setdefault("positions", []):
        if str(p.get("ticker", "")).upper() == symbol:
            pos = p
    held = float(pos.get("shares", 0)) if pos else 0.0
    if side == "buy" and held < -1e-9:
        if qty > -held + 1e-9:
            raise TicketError("cannot record buying %s %s: that covers a %s-share short and more; buy back the "
                              "short first, then buy" % (_str_num(qty), symbol, _str_num(-held)))
        _relieve(pos, "short_lots", "proceeds", qty)
        pos["shares"] = round(held + qty, 6)
        if abs(pos["shares"]) <= 1e-9:
            pf["positions"].remove(pos)
        flow = -cost_p
    elif side == "sell" and held <= 1e-9 and short:
        if pos is None:
            pos = {"ticker": symbol, "shares": 0.0, "lots": []}
            pf["positions"].append(pos)
        lots = pos.setdefault("short_lots", [])
        lots.append({"id": "%s-S%d" % (symbol, len(lots) + 1), "date": date, "shares": qty, "proceeds": cost})
        pos["shares"] = round(held - qty, 6)
        flow = cost_p
    elif side == "buy":
        if pos is None:
            pos = {"ticker": symbol, "shares": 0.0, "lots": []}
            pf["positions"].append(pos)
        lots = pos.setdefault("lots", [])
        lots.append({"id": "%s-%d" % (symbol, len(lots) + 1), "date": date, "shares": qty, "cost": cost})
        pos["shares"] = round(float(pos.get("shares", 0)) + qty, 6)
        flow = -cost_p
    else:
        if pos is None or float(pos.get("shares", 0)) + 1e-9 < qty:
            raise TicketError("cannot record selling %s %s: the portfolio holds %s"
                              % (_str_num(qty), symbol, pos.get("shares", 0) if pos else 0))
        _relieve(pos, "lots", "cost", qty)
        pos["shares"] = round(float(pos["shares"]) - qty, 6)
        if pos["shares"] <= 1e-9:
            pf["positions"].remove(pos)
        flow = cost_p
    pf["cash"] = tradercore.rupees(tradercore.paise(pf.get("cash", 0)) + flow - charges_p)
    pf["charges_paid"] = tradercore.rupees(tradercore.paise(pf.get("charges_paid", 0)) + charges_p)
    write_json(portfolio_path, pf)
    return pf


def money_check(state, pf):
    """Does the portfolio's money match the broker log, to the paisa? Every fill is written to both (apply_fill and
    log_fill, one transaction), so: charges_paid is the sum of the fills' charges, and cash is what the portfolio
    opened with, plus every sale's value, less every purchase's, less the charges. (ok, one line). A portfolio
    from before opened_with was recorded has its charges checked only."""
    pf = pf or {}
    since = pf.get("opened_on")                 # fills before this portfolio was opened belong to an older one
    fills = [o for o in (state or {}).get("orders", [])
             if o.get("status") == "filled" and not (since and str(o.get("date") or "") < since)]
    ch_p = sum(tradercore.paise(o.get("charges")) for o in fills)
    flow_p = sum((1 if o.get("side") == "sell" else -1) * tradercore.value_paise(o.get("qty"), o.get("price"))
                 for o in fills)
    problems = []
    got_ch = tradercore.paise(pf.get("charges_paid", 0))
    if got_ch != ch_p:
        problems.append("charges paid %s, the %d fills' charges add to %s (off by %.2f)"
                        % (_money(tradercore.rupees(got_ch)), len(fills), _money(tradercore.rupees(ch_p)),
                           tradercore.rupees(abs(got_ch - ch_p))))
    if pf.get("opened_with") is None:
        note = "cash not checked: the portfolio has no opened_with (it predates the record)"
    else:
        want = tradercore.paise(pf["opened_with"]) + flow_p - ch_p
        got = tradercore.paise(pf.get("cash", 0))
        if got != want:
            problems.append("cash %s, the fills say %s (off by %.2f)" % (_money(tradercore.rupees(got)),
                            _money(tradercore.rupees(want)), tradercore.rupees(abs(got - want))))
        note = "cash and charges match %d fills to the paisa" % len(fills)
    if problems:
        return False, "; ".join(problems)
    return True, note if pf.get("opened_with") is not None else "charges match %d fills; %s" % (len(fills), note)


def _relieve(pos, key, field, qty):
    """Take qty shares off a position's lots (oldest first), each lot's cost or proceeds cut in whole paise: its
    share of the lot, half up, and the last share of a lot takes whatever is left, so the parts relieved always sum
    to the lot exactly."""
    left = qty
    for lot in sorted(pos.get(key, []), key=lambda l: l.get("date", "")):
        if left <= 1e-9:
            break
        shares = float(lot["shares"])
        take = min(left, shares)
        total_p = tradercore.paise(lot[field])
        if take >= shares - 1e-9:
            off_p = total_p
        else:
            off_p = tradercore.paise(tradercore.dec(total_p) * tradercore.dec(take) / tradercore.dec(shares)
                                     / 100) if shares else 0
        lot[field] = tradercore.rupees(total_p - off_p)
        lot["shares"] = round(shares - take, 6)
        left -= take
    pos[key] = [l for l in pos.get(key, []) if float(l["shares"]) > 1e-9]


def log_fill(state_path, now, today, symbol, side, qty, price, cfg=None, paper=False, note=None):
    """A fill in the log, with its charges, for the day's P&L."""
    state = load_state(state_path)
    # charged on the same exact value as apply_fill, so the log and the portfolio agree to the paisa
    ch = order_charges(side, tradercore.rupees(tradercore.value_paise(qty, price)), (cfg or {}).get("charges"))
    rec = {"at": ist_iso(now), "date": today, "status": "filled", "symbol": symbol.upper(), "side": side,
           "qty": _str_num(float(qty)), "price": float(price), "charges": ch["total"],
           "plain": "%s %s %s at %s" % (side.upper(), _str_num(float(qty)), symbol.upper(), _p(price))}
    if paper:
        rec["paper"] = True
    if note:
        rec["note"] = note
    state.setdefault("orders", []).append(rec)
    write_json(state_path, state)
    return rec


def day_pnl(state, today):
    """Realised P&L today after charges, per symbol: [(symbol, bought, sold, pnl or None, charges)].
    pnl is None while shares are still open."""
    per = {}
    for r in state.get("orders", []):
        if r.get("status") != "filled" or rec_day(r) != today:
            continue
        d = per.setdefault(str(r.get("symbol", "")).upper(), {"bq": 0.0, "bv": 0.0, "sq": 0.0, "sv": 0.0, "ch": 0.0})
        q, p = float(r.get("qty") or 0), float(r.get("price") or 0)
        if r.get("side") == "buy":
            d["bq"] += q
            d["bv"] += q * p
        else:
            d["sq"] += q
            d["sv"] += q * p
        d["ch"] += float(r.get("charges") or 0)
    out = []
    for sym, d in sorted(per.items()):
        closed = abs(d["bq"] - d["sq"]) < 1e-9
        out.append((sym, d["bq"], d["sq"], round(d["sv"] - d["bv"] - d["ch"], 2) if closed else None,
                    round(d["ch"], 2)))
    return out


# ---------------------------------------------------------------- journal and tax

def fy_bounds(label):
    """'FY27' -> ('2026-04-01', '2027-03-31'): India's financial year runs April to March."""
    m = re.match(r"^FY ?(\d{2}|\d{4})$", str(label).strip().upper())
    if not m:
        raise TicketError("--fy wants a financial year like FY27 (April 2026 to March 2027)")
    end = int(m.group(1)) % 100 + 2000
    return "%d-04-01" % (end - 1), "%d-03-31" % end


def round_trips(state, date_from=None, date_to=None, paper=None, rates=None):
    """The day's fills per symbol, paired into round trips (bought and sold back to flat that day).
    Returns (trades, open_positions). A trade: date, symbol, qty, buy and sell value, charges by type,
    gross and net P&L, the entry's planned risk (from the stop recorded with its yes) and R."""
    fills, stops = {}, {}
    for r in state.get("orders", []):
        d = rec_day(r)
        if (date_from and d < date_from) or (date_to and d > date_to):
            continue
        if r.get("status") in ("approved", "placed") and r.get("kind", "entry") == "entry" and _f(r.get("stop")):
            stops[(d, str(r.get("symbol", "")).upper())] = _f(r["stop"])
        if r.get("status") != "filled":
            continue
        if paper is not None and bool(r.get("paper")) != paper:
            continue
        fills.setdefault((d, str(r.get("symbol", "")).upper()), []).append(r)
    trades, still_open = [], []
    for (d, sym), rs in sorted(fills.items()):
        rs = sorted(rs, key=lambda r: str(r.get("at") or ""))      # in fill order: a synced fill can be logged late
        pos, cur, cp = 0.0, None, None
        for r in rs:
            q, px, side = float(r.get("qty") or 0), float(r.get("price") or 0), r.get("side")
            if cur is None:
                cur = {"date": d, "symbol": sym, "bought": 0.0, "sold": 0.0, "paper": bool(r.get("paper")),
                       "side": "long" if side == "buy" else "short"}
                # money in whole paise while it adds up: values, and each charge by type
                cp = {"buy": 0, "sell": 0, "charges": dict.fromkeys(("brokerage", "stt", "exchange", "sebi",
                                                                     "stamp", "gst", "total"), 0)}
            v_p = tradercore.value_paise(q, px)
            ch = order_charges(side, tradercore.rupees(v_p), rates)
            for k in cp["charges"]:
                cp["charges"][k] += tradercore.paise(ch[k])
            if side == "buy":
                cur["bought"] += q
                cp["buy"] += v_p
                pos += q
            else:
                cur["sold"] += q
                cp["sell"] += v_p
                pos -= q
            if abs(pos) < 1e-9:
                cur["qty"] = cur["bought"]
                cur["buy_value"], cur["sell_value"] = tradercore.rupees(cp["buy"]), tradercore.rupees(cp["sell"])
                cur["charges"] = {k: tradercore.rupees(v) for k, v in cp["charges"].items()}
                cur["gross"] = tradercore.rupees(cp["sell"] - cp["buy"])
                cur["net"] = tradercore.rupees(cp["sell"] - cp["buy"] - cp["charges"]["total"])
                stop = stops.get((d, sym))
                avg_buy = cur["buy_value"] / cur["bought"] if cur["bought"] else 0
                avg_sell = cur["sell_value"] / cur["sold"] if cur["sold"] else 0
                if cur["side"] == "long":
                    cur["risk"] = round(cur["qty"] * (avg_buy - stop), 2) if stop and avg_buy > stop else None
                else:
                    cur["risk"] = round(cur["qty"] * (stop - avg_sell), 2) if stop and stop > avg_sell else None
                cur["R"] = round(cur["net"] / cur["risk"], 3) if cur["risk"] else None
                cur["stop"] = stop
                cur["avg_buy"], cur["avg_sell"] = round(avg_buy, 4), round(avg_sell, 4)
                trades.append(cur)
                cur = None
        if cur is not None:
            still_open.append({"date": d, "symbol": sym, "qty": round(pos, 6)})
    return trades, still_open


def entry_slippage(state, trades):
    """The autopilot's entry slippage on these round trips: how much worse each fill was than its signal, from
    the paper positions it recorded. {"trades", "per_share", "R", "rupees"} or None when there is none.
    R is the slippage over the risk a share at the signal (signal to stop): what the delay cost in R. bp is the
    slippage in basis points of the signal price: the price's drift between the signal and the pass, on top of the
    bp the paper fill already pays. Not a cost to give edge.py --slippage-bp: paper fills at Yahoo's last trade, so
    the spread and the queue only show on live fills."""
    keys = {(t["date"], t["symbol"]) for t in trades}
    got = []
    for leg in (state or {}).get("paper_legs", []):
        if leg.get("auto") and (leg.get("date"), leg.get("symbol")) in keys and leg.get("signal") is not None:
            risk = abs(float(leg["signal"]) - float(leg["stop"]))
            sl = float(leg.get("slippage") or 0)
            bp = 1e4 * sl / float(leg["signal"]) if float(leg["signal"]) else 0.0
            got.append((sl, sl / risk if risk else 0.0, sl * float(leg.get("qty") or 0), bp))
    if not got:
        return None
    n = len(got)
    return {"trades": n, "per_share": round(sum(g[0] for g in got) / n, 2), "R": round(sum(g[1] for g in got) / n, 3),
            "rupees": round(sum(g[2] for g in got), 2), "bp": round(sum(g[3] for g in got) / n, 2)}


def performance(trades, capital=None):
    """Profit factor (rupees won / rupees lost), payoff ratio (the average win / the average loss), expectancy (the
    average net a trade) and the worst fall of the running net from its high, in rupees and as a % of `capital`.
    trades: in time order, each with "net" (after charges). None where a number cannot be worked out."""
    nets = [float(t["net"]) for t in trades]
    if not nets:
        return {"trades": 0}
    won = [n for n in nets if n > 0]
    lost = [-n for n in nets if n <= 0]
    cum = peak = dd = 0.0
    for n in nets:
        cum += n
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    return {"trades": len(nets),
            "profit_factor": round(sum(won) / sum(lost), 2) if sum(lost) > 0 else None,
            "payoff": round((sum(won) / len(won)) / (sum(lost) / len(lost)), 2) if won and lost and sum(lost) > 0 else None,
            "expectancy": round(sum(nets) / len(nets), 2), "max_drawdown": round(dd, 2),
            "max_drawdown_pct": round(100.0 * dd / capital, 2) if capital else None}


def performance_text(p):
    """One line for the reports."""
    if not p or not p.get("trades"):
        return ""
    pf = "n/a (no losing trade)" if p["profit_factor"] is None else "%.2f" % p["profit_factor"]
    return "profit factor %s, payoff %s, expectancy %s a trade, worst fall %s%s" % (
        pf, "n/a" if p["payoff"] is None else "%.2f" % p["payoff"], _signed(p["expectancy"]), _money(p["max_drawdown"]),
        (" (%.2f %% of the budget)" % p["max_drawdown_pct"]) if p.get("max_drawdown_pct") is not None else "")


def journal_summary(trades, capital=None):
    if not trades:
        return {"trades": 0}
    nets = [t["net"] for t in trades]
    wins = [n for n in nets if n > 0]
    streak = worst = 0
    for n in nets:
        streak = streak + 1 if n <= 0 else 0
        worst = max(worst, streak)
    rs = [t["R"] for t in trades if t["R"] is not None]
    by_day, by_sym = {}, {}
    for t in trades:
        by_day[t["date"]] = tradercore.money_sum((by_day.get(t["date"], 0), t["net"]))
        by_sym[t["symbol"]] = tradercore.money_sum((by_sym.get(t["symbol"], 0), t["net"]))
    return {"trades": len(trades), "wins": len(wins), "win_pct": round(100.0 * len(wins) / len(trades), 1),
            "net": tradercore.money_sum(nets), "gross": tradercore.money_sum(t["gross"] for t in trades),
            "charges": tradercore.money_sum(t["charges"]["total"] for t in trades),
            "avg_R": round(sum(rs) / len(rs), 3) if rs else None, "best": max(nets), "worst": min(nets),
            "longest_losing_streak": worst, "by_day": by_day, "by_symbol": by_sym,
            "performance": performance(trades, capital)}


def _signed(x):
    return "%s%s" % ("-" if x < 0 else "+", _money(abs(x)))


def stop_slippage(trades):
    """How far past the stop the trades that went out at or through it filled, in basis points of the stop:
    {"live": {...}, "paper": {...}}, each {"trades", "avg_bp", "p80_bp", "worst_bp"}, or None for none. The live
    figure is what "stop_slippage_bp" in trader/config.json should cover (paper only pays the modelled bp)."""
    out = {}
    for kind in ("live", "paper"):
        bps = []
        for t in trades:
            stop = t.get("stop")
            if not stop or bool(t.get("paper")) != (kind == "paper"):
                continue
            if t["side"] == "long" and t.get("avg_sell") and t["avg_sell"] <= stop + 0.005:
                bps.append(1e4 * (stop - t["avg_sell"]) / stop)
            elif t["side"] == "short" and t.get("avg_buy") and t["avg_buy"] >= stop - 0.005:
                bps.append(1e4 * (t["avg_buy"] - stop) / stop)
        if bps:
            bps.sort()
            out[kind] = {"trades": len(bps), "avg_bp": round(sum(bps) / len(bps), 1),
                         "p80_bp": round(bps[min(len(bps) - 1, int(0.8 * len(bps)))], 1), "worst_bp": round(bps[-1], 1)}
        else:
            out[kind] = None
    return out


def cmd_journal(a):
    cfg = read_json(a.config, "config", required=False) or {}
    state = load_state(a.state)
    paper = True if a.paper else False if a.live else None
    trades, still_open = round_trips(state, a.date_from, a.date_to, paper, cfg.get("charges"))
    s = journal_summary(trades, cfg.get("budget"))
    if a.json:
        print(json.dumps({"summary": s, "trades": trades, "open": still_open,
                          "entry_slippage": entry_slippage(state, trades), "stop_slippage": stop_slippage(trades)},
                         indent=2))
        return 0 if trades else 1
    if not trades:
        print("No closed trades%s in %s." % (" in that range" if a.date_from or a.date_to else "", a.state))
        return 1
    print("%-10s %-14s %5s %12s %12s %10s %10s %7s" % ("date", "symbol", "qty", "bought", "sold", "charges", "net",
                                                         "R"))
    for t in trades:
        print("%-10s %-14s %5s %12s %12s %10s %10s %7s%s" % (
            t["date"], t["symbol"], _str_num(t["qty"]), _money(t["buy_value"]), _money(t["sell_value"]),
            _money(t["charges"]["total"]), _signed(t["net"]), ("%+.2f" % t["R"]) if t["R"] is not None else "-",
            "  paper" if t["paper"] else ""))
    print("")
    print("%d trades, %d won (%.1f %%). Net %s after %s of charges (%s before). Average R %s." % (
        s["trades"], s["wins"], s["win_pct"], _signed(s["net"]), _money(s["charges"]), _signed(s["gross"]),
        ("%+.2f" % s["avg_R"]) if s["avg_R"] is not None else "n/a (no stop recorded)"))
    print("Best %s, worst %s, longest run of losing trades %d." % (_signed(s["best"]), _signed(s["worst"]),
                                                                  s["longest_losing_streak"]))
    print(performance_text(s["performance"])[:1].upper() + performance_text(s["performance"])[1:] + ".")
    slip = entry_slippage(state, trades)
    if slip:
        print("Entry slippage (the autopilot's fills against their signals): %+.2f a share, %+.1f bp, %+.3f R a trade "
              "on average, %s over %d trade%s." % (slip["per_share"], slip.get("bp", 0), slip["R"],
                                                   _money(slip["rupees"]), slip["trades"],
                                                   "" if slip["trades"] == 1 else "s"))
    ss = stop_slippage(trades)
    for kind in ("live", "paper"):
        x = ss.get(kind)
        if x:
            print("Stop slippage, %s (%d trade%s out at or past the stop): %+.1f bp on average, %+.1f bp at the 80th "
                  "percentile, %+.1f bp worst, against the stop.%s"
                  % (kind, x["trades"], "" if x["trades"] == 1 else "s", x["avg_bp"], x["p80_bp"], x["worst_bp"],
                     (" Your stop_slippage_bp is %s: the 80th percentile is the figure to cover%s."
                      % (_str_num(float(cfg.get("stop_slippage_bp") or 0)),
                         "" if x["trades"] >= 20 else ", once there are 20 such trades")) if kind == "live" else ""))
    for o in still_open:
        print("Still open: %s %s on %s (not counted)." % (_str_num(o["qty"]), o["symbol"], o["date"]))
    if s["trades"] < 30:
        print("Under 30 trades says little either way: keep the journal going before judging the setup.")
    print("Charges here are worked from Zerodha's rates; your contract notes are the final word.")
    return 0


def cmd_tax(a):
    cfg = read_json(a.config, "config", required=False) or {}
    start, end = fy_bounds(a.fy)
    state = load_state(a.state)
    trades, still_open = round_trips(state, start, end, True if a.include_paper == "only" else
                                     None if a.include_paper == "yes" else False, cfg.get("charges"))
    gross = tradercore.money_sum(t["gross"] for t in trades)          # the tax year's figures: exact sums
    ch = {k: tradercore.money_sum(t["charges"][k] for t in trades) for k in ("brokerage", "stt", "exchange", "sebi",
                                                                             "stamp", "gst", "total")}
    turnover = tradercore.money_sum(abs(t["gross"]) for t in trades)
    doc = {"fy": a.fy.upper().replace(" ", ""), "from": start, "to": end, "trades": len(trades), "gross": gross,
           "charges": ch, "net": tradercore.money_sum((gross, -ch["total"])), "turnover": turnover,
           "paper": a.include_paper, "open": still_open}
    if a.csv:
        import csv
        d = os.path.dirname(a.csv)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(a.csv, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["date", "symbol", "qty", "buy_value", "sell_value", "gross_pnl", "brokerage", "stt",
                        "exchange", "sebi", "stamp", "gst", "charges", "net_pnl", "paper"])
            for t in trades:
                c = t["charges"]
                w.writerow([t["date"], t["symbol"], _str_num(t["qty"]), "%.2f" % t["buy_value"], "%.2f" % t["sell_value"],
                            "%.2f" % t["gross"], c["brokerage"], c["stt"], c["exchange"], c["sebi"], c["stamp"],
                            c["gst"], c["total"], "%.2f" % t["net"], "yes" if t["paper"] else "no"])
    if a.json:
        print(json.dumps(doc, indent=2))
        return 0
    print("%s (%s to %s), intraday equity: speculative business income." % (doc["fy"], start, end))
    if a.include_paper != "no":
        print("PAPER trades are included: they are not real income.")
    print("  %d round trips. Gross P&L %s." % (len(trades), _signed(gross)))
    print("  Charges %s: brokerage %s, STT %s, exchange %s, SEBI %s, stamp duty %s, GST %s." % (
        _money(ch["total"]), _money(ch["brokerage"]), _money(ch["stt"]), _money(ch["exchange"]), _money(ch["sebi"]),
        _money(ch["stamp"]), _money(ch["gst"])))
    print("  Net after charges %s." % _signed(doc["net"]))
    print("  Turnover for the tax-audit limits (each trade's profit or loss, added up without signs): %s."
          % _money(turnover))
    for o in still_open:
        print("  Still open: %s %s on %s (not counted)." % (_str_num(o["qty"]), o["symbol"], o["date"]))
    if a.csv:
        print("Wrote %s, one row per trade." % a.csv)
    print("A worksheet, not tax advice. Speculative losses only set off against speculative income. File with "
          "ITR-3; check it against your broker's tax P&L (Zerodha Console) and ask a chartered accountant.")
    return 0


# ---------------------------------------------------------------- commands

def _clock(a):
    now = parse_now(getattr(a, "now", None))
    today = getattr(a, "today", None) or to_ist(now).date().isoformat()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", today):
        raise TicketError("--today wants a date like 2026-11-05")
    return now, today


def _load(a):
    doc = read_json(a.orders, "orders file (run trader-budget, or ticket.py flatten, first)")
    orders = doc.get("orders", doc) if isinstance(doc, dict) else doc
    if not isinstance(orders, list) or not orders:
        raise TicketError("no orders in %s" % a.orders)
    cfg = read_json(a.config, "config", required=False) or {}
    risk = read_json(a.risk, "risk check", required=False)
    state = load_state(a.state)
    now, today = _clock(a)
    return orders, cfg, risk, state, today, now


def _pick(orders, index):
    if index is None:
        raise TicketError("say which order: --index N")
    if not 1 <= index <= len(orders):
        raise TicketError("there is no order %d (there are %d)" % (index, len(orders)))
    return orders[index - 1]


def cmd_show(a):
    orders, cfg, risk, state, today, now = _load(a)
    picks = [(a.index, _pick(orders, a.index))] if a.index else list(enumerate(orders, 1))
    if a.json:
        out = [ticket_json(o, i, cfg, risk, state, today) for i, o in picks]
        print(json.dumps(out[0] if a.index else out, indent=2))
        return 0 if any(t["ready"] for t in out) else 1
    blocks, any_ready = [], False
    for i, o in picks:
        text, ready = render(o, i, len(orders), cfg, risk, state, today)
        blocks.append(text)
        any_ready = any_ready or ready
    print("\n\n".join(blocks))
    print("\nOne order at a time: a yes covers one ticket, never the batch. Education and tooling, "
          "not financial advice.")
    return 0 if any_ready else 1


def cmd_approve(a):
    orders, cfg, risk, state, today, now = _load(a)
    order = _pick(orders, a.index)
    ready, label, rv = status_of(order, risk, state, today)
    if not ready:
        raise TicketError("order %d is not ready: %s" % (a.index, label))
    ok, why = parse_yes(a.reply, order, [o.get("symbol", "") for o in orders])
    if not ok:
        print("Not recorded: %s. Ask the user again with the ticket for order %d." % (why, a.index))
        return 1
    loss, stop = max_loss(order)
    if rv and _f(rv.get("max_loss")) is not None:
        loss = round(_f(rv["max_loss"]), 2)          # what trader-risk passed, with its stop-slippage buffer
    rec = {"at": ist_iso(now), "date": today, "index": a.index, "fingerprint": fingerprint(order),
           "symbol": str(order.get("symbol", "")).upper(), "side": order.get("side"),
           "qty": order.get("qty"), "kind": kind_of(order, rv), "max_loss": loss, "stop": stop,
           "plain": plain(order), "status": "approved", "reply": a.reply,
           "paper": bool(cfg.get("paper", True)), "broker": cfg.get("broker", "zerodha")}
    state.setdefault("orders", []).append(rec)
    write_json(a.state, state)
    print("Recorded your yes for order %d: %s." % (a.index, plain(order)))
    if cfg.get("paper", True):
        print("Paper account: fill it with ticket.py paper --index %d --price <live price>" % a.index)
        print("(or run trader-alerts' alerts.py quote %s --write first and leave out --price)." % rec["symbol"])
        return 0
    calls = tool_input(order)
    print("Now call the Kite connector's orders tool with exactly:")
    print(json.dumps(calls[0]["input"], indent=2))
    for c in calls[1:]:
        print("When the entry fills, the %s: orders %s" % (c["step"], json.dumps(c["input"])))
    print("Kite asks for your approval before anything is placed. Then: ticket.py result --index %d --status "
          "placed|denied|failed --broker-id <Kite order id>" % a.index)
    return 0


def cmd_decline(a):
    orders, cfg, risk, state, today, now = _load(a)
    order = _pick(orders, a.index)
    rec = {"at": ist_iso(now), "date": today, "index": a.index, "fingerprint": fingerprint(order),
           "symbol": str(order.get("symbol", "")).upper(), "side": order.get("side"),
           "plain": plain(order), "status": "declined", "reply": a.reply or "no"}
    state.setdefault("orders", []).append(rec)
    write_json(a.state, state)
    print("Recorded: you said no to order %d (%s). Nothing was sent." % (a.index, plain(order)))
    return 0


def cmd_result(a):
    orders, cfg, risk, state, today, now = _load(a)
    order = _pick(orders, a.index)
    fp = fingerprint(order)
    rec = latest(state, fp, today)
    if not rec or rec.get("status") != "approved":
        raise TicketError("order %d has no yes recorded today; a result can only follow an approval" % a.index)
    new = {"at": ist_iso(now), "date": today, "index": a.index, "fingerprint": fp, "symbol": rec["symbol"],
           "side": rec["side"], "plain": rec["plain"], "status": a.status}
    for k in ("qty", "kind", "max_loss", "stop"):
        if rec.get(k) is not None:
            new[k] = rec[k]
    if a.broker_id:
        new["broker_order_id"] = a.broker_id
    if a.note:
        new["note"] = a.note
    state["orders"].append(new)
    write_json(a.state, state)
    print("Recorded order %d as %s." % (a.index, a.status))
    if a.status == "placed" and a.filled_qty and a.filled_price:
        with atomic(a.state):
            apply_fill(a.portfolio, cfg, rec["symbol"], rec["side"], a.filled_qty, a.filled_price, today)
            log_fill(a.state, now, today, rec["symbol"], rec["side"], a.filled_qty, a.filled_price, cfg)
        print("Added the fill to %s." % a.portfolio)
    elif a.status == "placed":
        print("When it fills, record it: ticket.py fill --symbol %s --side %s --qty Q --price P"
              % (rec["symbol"], rec["side"]))
        if rec.get("kind") == "entry" and is_bracket(order):
            print("Once it fills, place the stop-loss and the target (ticket.py show lists both calls). When one")
            print("fills, cancel the other with cancel_order, and record that sell the same way.")
    return 0


def _fresh_price(path, sym, now):
    """A price for sym from trader/prices.json if it is under FRESH_MINUTES old, else None."""
    doc = read_json(path, "prices", required=False) or {}
    p = _f((doc.get("prices") or {}).get(sym))
    if not p:
        return None
    det = (doc.get("detail") or {}).get(sym) or {}
    when = None
    for key in (det.get("time"), det.get("fetched"), doc.get("as_of")):
        if key:
            try:
                dt = datetime.datetime.fromisoformat(str(key).replace("Z", "+00:00"))
                when = (dt - dt.utcoffset()).replace(tzinfo=None) if dt.tzinfo else dt
                break
            except ValueError:
                continue
    if when is None or not -60 <= (now - when).total_seconds() <= FRESH_MINUTES * 60:
        return None
    return p


def _parse_prices(items):
    """["INFY.NS=1164.80", ...] -> {SYM: price}."""
    out = {}
    for it in items or []:
        if "=" not in it:
            raise TicketError("--price wants SYMBOL=PRICE, like INFY.NS=1164.80")
        k, v = it.split("=", 1)
        if _f(v) is None or _f(v) <= 0:
            raise TicketError("--price %s is not a price" % it)
        out[k.strip().upper()] = _f(v)
    return out


def cmd_paper(a):
    orders, cfg, risk, state, today, now = _load(a)
    if not cfg.get("paper", True):
        raise TicketError("this is a LIVE account (\"paper\": false): orders go through the Kite connector, "
                          "not ticket.py paper")
    order = _pick(orders, a.index)
    fp = fingerprint(order)
    rec = latest(state, fp, today)
    if not rec or rec.get("status") != "approved":
        raise TicketError("order %d has no yes recorded today: ticket.py approve comes first" % a.index)
    sym = str(order.get("symbol", "")).upper()
    price = _f(a.price) if a.price else _fresh_price(a.prices, sym, now)
    if not price or price <= 0:
        raise TicketError("no live price for %s: pass --price, or run alerts.py quote %s --write (a price under "
                          "%d minutes old)" % (sym, sym, FRESH_MINUTES))
    side = str(order.get("side", "buy")).lower()
    typ = str(order.get("type", "market")).lower()
    if typ == "limit":
        lim = _f(order.get("limit_price"))
        if (side == "buy" and price > lim + 0.005) or (side == "sell" and price < lim - 0.005):
            print("Not filled: %s is at %s, %s your limit %s. Run ticket.py paper again when it gets there."
                  % (sym, _p(price), "above" if side == "buy" else "below", _p(lim)))
            return 1
        price = lim
    elif typ in ("stop", "stop_limit"):
        raise TicketError("paper trading fills market and limit orders; a stop order waits for its trigger")
    qty = float(order.get("qty"))
    pf = read_json(a.portfolio, "portfolio", required=False) or {}
    held = sum(_f(p.get("shares")) or 0 for p in pf.get("positions", [])
               if str(p.get("ticker", "")).upper() == sym)
    opening_short = side == "sell" and held <= 1e-9 and rec.get("kind") == "entry"
    if opening_short and not cfg.get("allow_short"):
        raise TicketError("this sale would open a short and \"allow_short\" is off in the config")
    if side == "sell" and not opening_short and held + 1e-9 < qty:
        raise TicketError("the paper account holds %s %s, not %s" % (_str_num(held), sym, _str_num(qty)))
    closing = (side == "sell" and held > 1e-9) or (side == "buy" and held < -1e-9)
    paper_id = "PAPER-%s-%d" % (fp[:8], len(state.get("orders", [])) + 1)
    new = {"at": ist_iso(now), "date": today, "index": a.index, "fingerprint": fp, "symbol": rec["symbol"],
           "side": rec["side"], "plain": rec["plain"], "status": "placed", "paper": True,
           "broker_order_id": paper_id}
    for k in ("qty", "kind", "max_loss", "stop"):
        if rec.get(k) is not None:
            new[k] = rec[k]
    state["orders"].append(new)
    if closing:
        for leg in state.get("paper_legs", []):
            if leg.get("status") == "open" and leg.get("symbol") == sym:
                leg["status"] = "canceled"
                leg["closed_at"] = ist_iso(now)
    if is_bracket(order) and not closing:
        state.setdefault("paper_legs", []).append({
            "symbol": sym, "side": "short" if side == "sell" else "long",
            "qty": _str_num(qty), "entry": price, "stop": _f(order.get("stop_loss_stop_price")),
            "target": _f(order.get("take_profit_limit_price")), "date": today, "opened_at": ist_iso(now),
            "fingerprint": fp, "status": "open",
            "flat_by": (order.get("plan") or {}).get("flat_by") or cfg.get("flat_by") or "15:10"})
    with atomic(a.state):
        write_json(a.state, state)
        apply_fill(a.portfolio, cfg, sym, side, qty, price, today, short=opening_short)
        filled = log_fill(a.state, now, today, sym, side, qty, price, cfg, paper=True, note=paper_id)
    print("PAPER %s %s %s at %s (%s charges). Order id %s." % ("SELL SHORT" if opening_short else side.upper(),
                                                              _str_num(qty), sym, _p(price),
                                                              _money(filled["charges"]), paper_id))
    if is_bracket(order) and not closing:
        print("Open paper orders: %sstop-loss %s and target %s. ticket.py paper-check fills whichever the price "
              "reaches first." % ("buy-back " if opening_short else "", _p(order["stop_loss_stop_price"]),
                                  _p(order["take_profit_limit_price"])))
    return 0


def cmd_paper_check(a):
    cfg = read_json(a.config, "config", required=False) or {}
    now, today = _clock(a)
    state = load_state(a.state)
    legs = [l for l in state.get("paper_legs", []) if l.get("status") == "open"]
    given = _parse_prices(a.price)
    if not legs:
        print("No open paper orders.")
    for leg in legs:
        sym = leg["symbol"]
        p = given.get(sym) or _fresh_price(a.prices, sym, now)
        if not p:
            print("%s: no live price (pass --price %s=P or run alerts.py check); stop %s, target %s still open"
                  % (sym, sym, _p(leg["stop"]), _p(leg["target"])))
            continue
        hit = None
        short = leg.get("side") == "short"
        if leg.get("stop") and ((p >= leg["stop"] - 1e-9) if short else (p <= leg["stop"] + 1e-9)):
            hit, fill = "stop-loss", p
        elif leg.get("target") and ((p <= leg["target"] + 1e-9) if short else (p >= leg["target"] - 1e-9)):
            hit, fill = "target", leg["target"]
        if not hit:
            line = "%s %s: between the stop %s and the target %s, still open" % (sym, _p(p), _p(leg["stop"]),
                                                                                 _p(leg["target"]))
            flat = leg.get("flat_by")
            if flat and leg.get("date") == today and to_ist(now).strftime("%H:%M") >= flat:
                line += ". It is past flat_by %s: ticket.py flatten --symbol %s" % (flat, sym)
            print(line)
            continue
        leg["status"] = "filled"
        leg["closed_at"] = ist_iso(now)
        leg["exit"] = fill
        leg["exit_reason"] = hit
        out = "buy" if short else "sell"
        with atomic(a.state):
            write_json(a.state, state)
            apply_fill(a.portfolio, cfg, sym, out, float(leg["qty"]), fill, today)
            rec = log_fill(a.state, now, today, sym, out, float(leg["qty"]), fill, cfg, paper=True,
                           note="paper %s" % hit)
        state = load_state(a.state)
        gapped = hit == "stop-loss" and ((fill > leg["stop"] + 0.005) if short else (fill < leg["stop"] - 0.005))
        print("PAPER %s filled: %s %s %s at %s (%s charges)%s; the %s is canceled."
              % (hit, out.upper(), leg["qty"], sym, _p(fill), _money(rec["charges"]),
                 " (%s the stop %s: an SL-M fills at the market)" % ("over" if short else "under", _p(leg["stop"]))
                 if gapped else "", "target" if hit == "stop-loss" else "stop-loss"))
    for sym, bq, sq, pnl, ch in day_pnl(load_state(a.state), today):
        if pnl is None:
            print("%s: %s bought, %s sold, still open (charges so far %s)" % (sym, _str_num(bq), _str_num(sq),
                                                                             _money(ch)))
        else:
            print("%s: closed, P&L after %s charges %s%s" % (sym, _money(ch), "-" if pnl < 0 else "+",
                                                             _money(abs(pnl))))
    return 0


def cmd_fill(a):
    cfg = read_json(a.config, "config", required=False) or {}
    now = parse_now(a.now)
    date = a.date or to_ist(now).date().isoformat()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        raise TicketError("--date wants a date like 2026-11-05")
    with atomic(a.state):
        pf = apply_fill(a.portfolio, cfg, a.symbol, a.side, a.qty, a.price, date, short=bool(cfg.get("allow_short")))
        rec = log_fill(a.state, now, date, a.symbol, a.side, a.qty, a.price, cfg)
    print("Recorded %s %s %s at %s on %s in %s (about %s charges). Cash now %s."
          % (a.side, a.qty, a.symbol.upper(), _money(a.price), date, a.portfolio, _money(rec["charges"]),
             _money(pf["cash"])))
    return 0


def cmd_flatten(a):
    cfg = read_json(a.config, "config", required=False) or {}
    sym = a.symbol.strip().upper()
    now, today = _clock(a)
    source = "the broker, portfolio (mode positions)"
    side = "sell"
    if a.qty is not None:
        qty = _f(a.qty)
        if qty is None or qty <= 0:
            raise TicketError("--qty wants the number of shares you hold, like --qty 41")
        if a.short:
            side = "buy"
    else:
        pf = read_json(a.portfolio, "portfolio", required=False) or {}
        held = sum(_f(p.get("shares", p.get("qty"))) or 0 for p in pf.get("positions", [])
                   if str(p.get("ticker") or p.get("symbol") or "").upper() == sym)
        source = a.portfolio
        if abs(held) <= 1e-9:
            raise TicketError("nothing to flatten: no %s shares in %s. Check the broker (portfolio, mode positions) "
                              "and pass --qty if you do hold some" % (sym, a.portfolio))
        qty, side = abs(held), ("buy" if held < 0 else "sell")
    plan = read_json(a.plan, "plan", required=False) or {}
    flat_by = (plan.get("flat_by") if str(plan.get("symbol", "")).upper() == sym else None) \
        or cfg.get("flat_by") or "15:10"
    order = {"symbol": sym, "exchange": "NSE", "product": str(cfg.get("product") or "MIS").upper(), "side": side,
             "qty": _str_num(qty), "type": "market", "time_in_force": "day",
             "why": "flat by %s IST: %s the %s day trade before the close (qty from %s)"
             % (flat_by, "buys back the short in" if side == "buy" else "closes", sym, source)}
    old = read_json(a.orders, "orders", required=False)
    replaced = len(old.get("orders", [])) if isinstance(old, dict) else 0
    doc = {"created_by": "trader-broker", "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "status": "proposed",
           "paper": bool(cfg.get("paper", True)),
           "note": "Flatten ticket. Nothing is placed until trader-risk passes it and you say yes in the chat.",
           "source": "ticket.py flatten %s on %s" % (sym, today), "orders": [order]}
    write_json(a.orders, doc)
    print("Flatten %s: %s (flat by %s IST)." % (sym, plain(order), flat_by))
    print("Wrote it to %s%s." % (a.orders, (" (it replaced %d earlier proposal%s)"
                                             % (replaced, "" if replaced == 1 else "s")) if replaced else ""))
    if a.qty is None:
        print("The qty comes from %s. Check it against the broker's positions before you say yes." % source)
    print("Next:")
    print("  1. trader-risk: check.py. An order that only closes what you hold (or buys back a short) is never")
    print("     blocked by the daily limits or the entry window.")
    print("  2. ticket.py show, then the user's yes for this one order.")
    if cfg.get("paper", True):
        print("  3. ticket.py paper --index 1: it %s at the live price and cancels the open paper stop-loss"
              % ("buys back" if side == "buy" else "sells"))
        print("     and target.")
    else:
        print("  3. Cancel the open stop-loss and target first, or they could close the same shares twice:")
        print("     orders (mode list), then orders (mode cancel) for each open one. Then orders (mode place) with")
        print("     the ticket. Zerodha squares off what is still open at about 3:20 PM for 50 rupees + GST.")
    return 0


# ---------------------------------------------------------------- reconcile: the broker against the plan

OPEN_STATUSES = {"OPEN", "TRIGGER PENDING", "OPEN PENDING", "MODIFY PENDING", "VALIDATION PENDING",
                 "PUT ORDER REQ RECEIVED", "AMO REQ RECEIVED", "MODIFY VALIDATION PENDING"}
STOP_TYPES = {"SL", "SL-M"}


def _rows(doc, *keys):
    """Kite answers as a list, {"data": [...]}, or {"net": [...], "day": [...]} for positions."""
    if isinstance(doc, list):
        return doc
    if not isinstance(doc, dict):
        return []
    for k in keys:
        v = doc.get(k)
        if isinstance(v, list):
            return v
        if isinstance(v, dict):
            got = _rows(v, *keys)
            if got:
                return got
    return []


def position_rows(doc):
    """Kite's positions as one row per position: the "net" rows. Kite Connect answers {"net": [...], "day": [...]};
    the hosted connector answers one list whose rows say "view": "day" or "net" (the day rows repeat today's
    activity: adding them to the net rows would double every position)."""
    rows = _rows(doc, "net", "data")
    if any(isinstance(r, dict) and "view" in r for r in rows):
        rows = [r for r in rows if isinstance(r, dict) and str(r.get("view", "")).lower() == "net"]
    return rows


def kite_book(positions_doc, orders_doc):
    """Kite's positions and orders -> ({SYM.NS: qty}, [order dicts], {SYM.NS: product})."""
    pos, prod = {}, {}
    for p in position_rows(positions_doc):
        if str(p.get("exchange", "NSE")).upper() != "NSE":
            continue
        q = _f(p.get("quantity"))
        sym = str(p.get("tradingsymbol", "")).upper() + ".NS"
        if q:
            pos[sym] = pos.get(sym, 0) + q
            prod[sym] = str(p.get("product") or "MIS").upper()
    orders = []
    for o in _rows(orders_doc, "data", "orders"):
        if str(o.get("exchange", "NSE")).upper() != "NSE":
            continue
        orders.append({"id": str(o.get("order_id") or o.get("id") or "?"),
                       "symbol": str(o.get("tradingsymbol", "")).upper() + ".NS",
                       "side": str(o.get("transaction_type", "")).lower(),
                       "type": str(o.get("order_type", "")).upper(), "qty": _f(o.get("quantity")) or 0,
                       "pending": _f(o.get("pending_quantity")) if o.get("pending_quantity") is not None
                       else _f(o.get("quantity")) or 0,
                       "status": str(o.get("status", "")).upper(), "trigger": _f(o.get("trigger_price")),
                       "price": _f(o.get("price")), "tag": str(o.get("tag") or ""),
                       "filled": _f(o.get("filled_quantity")) or 0})
    return pos, orders, prod


def paper_book(portfolio, state):
    """The paper account in the same shape: positions from trader/portfolio.json, open stop-losses and
    targets from the open paper legs, and the paper entries as filled orders."""
    pos = {}
    for p in (portfolio or {}).get("positions", []):
        sym = str(p.get("ticker") or p.get("symbol") or "").upper()
        q = _f(p.get("shares", p.get("qty")))
        if sym and q:
            pos[sym] = pos.get(sym, 0) + q
    orders = []
    for i, leg in enumerate((state or {}).get("paper_legs", [])):
        if leg.get("status") != "open":
            continue
        out = "buy" if leg.get("side") == "short" else "sell"
        tag = "dts" + str(leg.get("fingerprint", ""))[:8]
        q = _f(leg.get("qty")) or 0
        if leg.get("stop"):
            orders.append({"id": "paper-stop-%d" % i, "symbol": leg["symbol"], "side": out, "type": "SL-M",
                           "qty": q, "pending": q, "status": "TRIGGER PENDING", "trigger": leg["stop"],
                           "price": None, "tag": tag, "filled": 0})
        if leg.get("target"):
            orders.append({"id": "paper-target-%d" % i, "symbol": leg["symbol"], "side": out, "type": "LIMIT",
                           "qty": q, "pending": q, "status": "OPEN", "trigger": None, "price": leg["target"],
                           "tag": tag, "filled": 0})
    return pos, orders, {s: "MIS" for s in pos}


def reconcile(pos, orders, state, today, now_ist_hhmm, flat_by="15:10", product=None):
    """Pure function. Returns {"ok": [...], "problems": [{"symbol", "what", "fix"}], "warnings": [...]}."""
    product = product or {}
    plan = {}          # today's approved entries: what the stop and the size should be
    for r in (state or {}).get("orders", []):
        if r.get("status") == "approved" and rec_day(r) == today and r.get("kind", "entry") == "entry":
            plan[str(r.get("symbol", "")).upper()] = {"side": r.get("side"), "stop": _f(r.get("stop")),
                                                     "qty": _f(r.get("qty")), "tag": "dts" + str(r.get("fingerprint", ""))[:8]}
    probs, ok, warns = [], [], []
    syms = sorted(set(pos) | {o["symbol"] for o in orders})
    for sym in syms:
        q = pos.get(sym, 0)
        mine = [o for o in orders if o["symbol"] == sym]
        live = [o for o in mine if o["status"] in OPEN_STATUSES]
        closing_side = "sell" if q > 0 else "buy"
        stops = [o for o in live if o["type"] in STOP_TYPES and o["side"] == closing_side]
        targets = [o for o in live if o["type"] == "LIMIT" and o["side"] == closing_side]
        p = plan.get(sym) or {}
        tag = p.get("tag")
        if p and tag:
            filled_entries = [o for o in mine if o["tag"] == tag and o["status"] == "COMPLETE"
                              and o["side"] == p.get("side") and o["type"] in ("MARKET", "LIMIT")]
            if len(filled_entries) > 1:
                probs.append({"symbol": sym, "what": "duplicate: %d entry orders with tag %s filled (%s): the "
                              "trade was placed twice" % (len(filled_entries), tag,
                                                          ", ".join(o["id"] for o in filled_entries)),
                              "fix": "close the extra %s shares now (a closing order through trader-risk and your "
                                     "yes), then reconcile again" % _str_num(sum(o["filled"] or o["qty"]
                                                                               for o in filled_entries[1:]))})
            pending_entries = [o for o in live if o["tag"] == tag and o["side"] == p.get("side")
                               and o["type"] in ("MARKET", "LIMIT") and not (q and o in targets)]
            if pending_entries:
                warns.append("%s: entry order %s is still %s at the broker. Do NOT place it again: wait for it "
                             "or cancel it" % (sym, pending_entries[0]["id"], pending_entries[0]["status"].lower()))
        if abs(q) < 1e-9:
            for o in live:
                if o["type"] in STOP_TYPES or (o["type"] == "LIMIT" and o["tag"].startswith("dts")
                                               and not (p and o["side"] == p.get("side"))):
                    probs.append({"symbol": sym, "what": "orphan: %s %s %s %s is still open but %s is flat; if it "
                                  "fills it opens a new %s position" % (o["type"], o["side"].upper(),
                                                                        _str_num(o["pending"]), sym, sym,
                                                                        "short" if o["side"] == "sell" else "long"),
                                  "fix": "cancel_order %s (Needs approval)" % o["id"]})
            continue
        side_word = "long" if q > 0 else "short"
        if not stops:
            want = p.get("stop")
            probs.append({"symbol": sym, "what": "unprotected: %s %s %s with no open stop-loss" %
                          (side_word, _str_num(abs(q)), sym),
                          "fix": ("orders %s" % json.dumps(kite_call({"symbol": sym, "product": product.get(sym, "MIS")},
                                                                          closing_side, "stop", abs(q), None, want)))
                          if want else "place a %s SL-M stop for %s shares at the plan's stop now, or close the "
                                       "position" % (closing_side.upper(), _str_num(abs(q)))})
        else:
            cover = sum(o["pending"] for o in stops)
            if cover + 1e-9 < abs(q):
                probs.append({"symbol": sym, "what": "under-protected: the stop covers %s of %s shares"
                              % (_str_num(cover), _str_num(abs(q))),
                              "fix": "modify_order %s to qty %s, or add a stop for the rest" % (stops[0]["id"],
                                                                                       _str_num(abs(q)))})
            elif cover > abs(q) + 1e-9:
                probs.append({"symbol": sym, "what": "over-protected: stops for %s shares on a %s-share position; "
                              "the extra would open a %s position" % (_str_num(cover), _str_num(abs(q)),
                                                                       "short" if q > 0 else "long"),
                              "fix": "cancel the extra stop%s: %s" % ("s" if len(stops) > 2 else "",
                                                                        ", ".join(o["id"] for o in stops[1:]))})
            want = p.get("stop")
            for o in stops:
                trig = o["trigger"]
                if want and trig and ((q > 0 and trig < want - 0.005) or (q < 0 and trig > want + 0.005)):
                    probs.append({"symbol": sym, "what": "stop moved away: order %s triggers at %s, the plan's "
                                  "stop is %s, so the loss can be bigger than the one you approved"
                                  % (o["id"], _p(trig), _p(want)),
                                  "fix": "modify_order %s trigger_price %s" % (o["id"], _p(want))})
        tq = sum(o["pending"] for o in targets)
        if tq > abs(q) + 1e-9:
            probs.append({"symbol": sym, "what": "targets for %s shares on a %s-share position" % (_str_num(tq),
                                                                                                 _str_num(abs(q))),
                          "fix": "cancel the extra target: %s" % ", ".join(o["id"] for o in targets[1:])})
        if p.get("qty") and abs(q) > p["qty"] + 1e-9:
            warns.append("%s: %s shares held, %s approved today" % (sym, _str_num(abs(q)), _str_num(p["qty"])))
        if product.get(sym, "MIS") == "MIS" and now_ist_hhmm >= (flat_by or "15:10"):
            probs.append({"symbol": sym, "what": "past the flat-by %s with %s %s still open" % (flat_by, side_word,
                                                                                         _str_num(abs(q))),
                          "fix": "ticket.py flatten --symbol %s, then trader-risk and your yes; cancel the stop "
                                 "and target first" % sym})
        if not [x for x in probs if x["symbol"] == sym]:
            ok.append("%s: %s %s, stop %s%s" % (sym, side_word, _str_num(abs(q)),
                                               ", ".join("%s %s" % (o["type"], _p(o["trigger"])) for o in stops),
                                               (", target %s" % ", ".join(_p(o["price"]) for o in targets))
                                               if targets else ", no target"))
    return {"ok": ok, "problems": probs, "warnings": warns}


def cmd_reconcile(a):
    cfg = read_json(a.config, "config", required=False) or {}
    now, today = _clock(a)
    state = load_state(a.state)
    if a.paper or (not a.positions and cfg.get("paper", True)):
        pos, orders, prod = paper_book(read_json(a.portfolio, "portfolio", required=False), state)
        where = "the paper account"
    else:
        if not (a.positions and a.broker_orders):
            raise TicketError("a live reconcile needs the broker's own view: save the JSON of the Kite tools "
                              "portfolio (mode positions) and orders (mode list), then --positions FILE --broker-orders FILE")
        pos, orders, prod = kite_book(read_json(a.positions, "positions"), read_json(a.broker_orders, "orders"))
        where = "Kite (%s, %s)" % (a.positions, a.broker_orders)
    res = reconcile(pos, orders, state, today, to_ist(now).strftime("%H:%M"), cfg.get("flat_by") or "15:10", prod)
    if a.json:
        print(json.dumps(res, indent=2))
    else:
        print("Reconcile against %s at %s IST:" % (where, to_ist(now).strftime("%H:%M")))
        if not res["ok"] and not res["problems"]:
            print("  nothing open, no open orders.")
        for line in res["ok"]:
            print("  OK       " + line)
        for pr in res["problems"]:
            print("  PROBLEM  %s: %s" % (pr["symbol"], pr["what"]))
            print("           Fix: %s" % pr["fix"])
        for w in res["warnings"]:
            print("  Note     " + w)
        if res["problems"]:
            print("Fix these first: every change to a live order is a Kite call with its own approval.")
    return 1 if res["problems"] else 0


# ---------------------------------------------------------------- sync: Kite's executed trades into the log

def kite_trades(doc, today):
    """Kite's executed trades (orders, mode all_trades) -> [{"trade_id", "order_id", "symbol", "side", "qty", "price", "at", "date", "product"}],
    NSE only, oldest first. Times are Kite's (IST); a trade without one is dated today."""
    out = []
    for t in _rows(doc, "data", "trades"):
        if str(t.get("exchange", "NSE")).upper() != "NSE":
            continue
        q, px = _f(t.get("quantity")), _f(t.get("average_price") or t.get("price"))
        tid = str(t.get("trade_id") or "").strip()
        if not q or not px or not tid:
            continue
        stamp = str(t.get("fill_timestamp") or t.get("exchange_timestamp") or t.get("order_timestamp") or "").strip()
        m = re.match(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})", stamp)
        at = ("%sT%s+05:30" % m.groups()) if m else None
        out.append({"trade_id": tid, "order_id": str(t.get("order_id") or tid), "product": str(t.get("product") or "MIS").upper(),
                    "symbol": str(t.get("tradingsymbol", "")).upper() + ".NS",
                    "side": str(t.get("transaction_type", "")).lower(), "qty": q, "price": px,
                    "at": at, "date": m.group(1) if m else today})
    return sorted(out, key=lambda x: (x["at"] or "", x["order_id"], x["trade_id"]))


def sync_plan(state, trades, today):
    """Pure. Which of Kite's trades are not in the log yet: (new fill records, warnings).
    A trade whose id is already logged is skipped. Live fills logged by hand (ticket.py fill or result, no trade id)
    count against Kite's trades of the same day, symbol and side, oldest first, so nothing is counted twice. The
    trades of one order become one record (Zerodha caps the brokerage per order, not per partial fill)."""
    logged, by_hand = set(), {}
    for r in (state or {}).get("orders", []):
        if r.get("status") != "filled" or r.get("paper"):
            continue
        ids = r.get("trade_ids") or []
        if ids:
            logged.update(str(i) for i in ids)
        else:
            k = (rec_day(r), str(r.get("symbol", "")).upper(), r.get("side"))
            by_hand[k] = by_hand.get(k, 0.0) + (_f(r.get("qty")) or 0.0)
    groups, warns = {}, []
    for t in trades:
        if t["trade_id"] in logged or t["side"] not in ("buy", "sell"):
            continue
        g = groups.setdefault((t["date"], t["order_id"]), {"trades": [], "symbol": t["symbol"], "side": t["side"],
                                                             "date": t["date"], "product": t["product"]})
        g["trades"].append(t)
    new = []
    for key in sorted(groups, key=lambda k: (groups[k]["trades"][0]["at"] or "", k)):
        g = groups[key]
        qty = sum(t["qty"] for t in g["trades"])
        value = sum(t["qty"] * t["price"] for t in g["trades"])
        k = (g["date"], g["symbol"], g["side"])
        hand = by_hand.get(k, 0.0)
        if hand > 1e-9:
            took = min(hand, qty)
            by_hand[k] = hand - took
            if took >= qty - 1e-9:
                continue                               # already logged by hand
            value *= (qty - took) / qty
            qty -= took
        new.append({"date": g["date"], "at": g["trades"][-1]["at"], "symbol": g["symbol"], "side": g["side"],
                    "qty": qty, "price": round(value / qty, 4), "order_id": key[1], "product": g["product"],
                    "trade_ids": [t["trade_id"] for t in g["trades"]]})
    for (d, sym, side), left in sorted(by_hand.items()):
        if left > 1e-9 and any(t["date"] == d and t["symbol"] == sym and t["side"] == side for t in trades):
            warns.append("%s: %s %s shares logged by hand on %s that Kite's trades do not show: check them"
                         % (sym, _str_num(left), side, d))
    return new, warns


def sync(trades_doc, state_path, portfolio_path, cfg, now, today=None):
    """Kite's executed trades into the broker log (and the portfolio), so the risk check's daily, weekly and
    drawdown limits see every live fill, including the stops and closes the guardian placed. Safe to run again:
    returns (records added, warnings). Hold state_lock around it."""
    today = today or to_ist(now).date().isoformat()
    with atomic(state_path):                    # the portfolio's fills and the log's records land together
        state = load_state(state_path)
        new, warns = sync_plan(state, kite_trades(trades_doc, today), today)
        added = []
        for n in new:
            try:
                apply_fill(portfolio_path, cfg, n["symbol"], n["side"], n["qty"], n["price"], n["date"],
                           short=bool(cfg.get("allow_short")))
            except TicketError as e:
                warns.append("%s: the fill is logged but %s was not updated: %s" % (n["symbol"], portfolio_path, e))
            # the same exact value apply_fill charged, so the log and the portfolio agree to the paisa
            ch = order_charges(n["side"], tradercore.rupees(tradercore.value_paise(n["qty"], n["price"])),
                               cfg.get("charges"))
            rec = {"at": n["at"] or ist_iso(now), "date": n["date"], "status": "filled", "symbol": n["symbol"],
                   "side": n["side"], "qty": _str_num(n["qty"]), "price": n["price"], "charges": ch["total"],
                   "plain": "%s %s %s at %s" % (n["side"].upper(), _str_num(n["qty"]), n["symbol"], _p(n["price"])),
                   "source": "kite", "broker_order_id": n["order_id"], "trade_ids": n["trade_ids"],
                   "product": n["product"]}
            state.setdefault("orders", []).append(rec)
            added.append(rec)
        if added:
            write_json(state_path, state)
    return added, warns


def cmd_sync(a):
    cfg = read_json(a.config, "config", required=False) or {}
    if cfg.get("paper", True):
        raise TicketError("this is a paper account (\"paper\": true): its fills come from ticket.py paper, there "
                          "is nothing at the broker to sync")
    now = parse_now(a.now)
    added, warns = sync(read_json(a.trades, "Kite trades"), a.state, a.portfolio, cfg, now)
    for r in added:
        print("Logged %s (Kite order %s, %d trade%s)" % (r["plain"], r["broker_order_id"], len(r["trade_ids"]),
                                                          "" if len(r["trade_ids"]) == 1 else "s"))
    for w in warns:
        print("WARNING: " + w)
    if not added:
        print("Nothing new: every Kite trade is already in %s" % a.state)
    return 0


def cmd_nofill(a):
    """Record that a live entry never filled (a limit that expired, an order Kite rejected): it clears trader-risk's
    missing-fills block for that stock and day. A fill that did happen goes in with ticket.py fill --date."""
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", a.date or ""):
        raise TicketError("--date wants a date like 2026-11-05")
    if not (a.note or "").strip():
        raise TicketError("say why it never filled (--note), from Kite's order history: the log keeps it")
    now = parse_now(a.now)
    state = load_state(a.state)
    sym = a.symbol.strip().upper()
    sym = sym if sym.endswith(".NS") else sym + ".NS"
    state.setdefault("orders", []).append({"at": ist_iso(now), "date": a.date, "status": "no-fill", "symbol": sym,
                                           "note": a.note.strip()})
    write_json(a.state, state)
    print("Recorded: %s did not fill on %s (%s)." % (sym, a.date, a.note.strip()))
    return 0


def cmd_log(a):
    state = load_state(a.state)
    now, today = _clock(a)
    rows = [r for r in state.get("orders", []) if a.all or rec_day(r) == today]
    if not rows:
        print("No decisions recorded%s." % ("" if a.all else " today"))
        return 1
    for r in rows:
        extra = (" id " + r["broker_order_id"]) if r.get("broker_order_id") else ""
        reply = (' reply "%s"' % r["reply"]) if r.get("reply") and r["status"] in ("approved", "declined") else ""
        loss = (" max loss %s" % _money(r["max_loss"])) if r.get("max_loss") is not None and r["status"] == "placed" else ""
        idx = ("#%s" % r["index"]) if r.get("index") is not None else "  "
        print("%s  %s %-9s %s%s%s%s" % (r.get("at"), idx, r.get("status"), r.get("plain"), reply, loss, extra))
    placed = sum(1 for r in rows if r.get("status") == "placed")
    print("%d placed%s." % (placed, "" if a.all else " today"))
    if not a.all:
        for sym, bq, sq, pnl, ch in day_pnl(state, today):
            if pnl is None:
                print("%s: still open (%s bought, %s sold)" % (sym, _str_num(bq), _str_num(sq)))
            else:
                print("%s: P&L after %s charges %s%s" % (sym, _money(ch), "-" if pnl < 0 else "+", _money(abs(pnl))))
    return 0


WRITERS = ("approve", "decline", "result", "paper", "paper-check", "fill", "sync", "nofill")   # the commands that write the log


def parser():
    """ticket.py's commands and their options."""
    ap = argparse.ArgumentParser(description="Order tickets and your yes (trader-broker). Never places orders.")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("show", help="render the tickets")
    order_args(p)
    p.add_argument("--index", type=int)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("approve", help="record the user's explicit yes for one order")
    order_args(p)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--reply", required=True, help="the user's reply, word for word")
    p = sub.add_parser("decline", help="record a no")
    order_args(p)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--reply")
    p = sub.add_parser("paper", help="paper account: fill an approved order at the live price")
    order_args(p)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--price", help="the live price (default: a fresh price in trader/prices.json)")
    p.add_argument("--prices", default="trader/prices.json")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p = sub.add_parser("paper-check", help="fill open paper stop-losses and targets the price has reached")
    p.add_argument("--price", action="append", metavar="SYM=PRICE", help="a live price (repeatable)")
    p.add_argument("--prices", default="trader/prices.json")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--state", default="trader/state/broker.json")
    clock_args(p)
    p = sub.add_parser("result", help="live account: record what happened after Kite's approval of the order")
    order_args(p)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--status", required=True, choices=["placed", "denied", "failed"])
    p.add_argument("--broker-id")
    p.add_argument("--note")
    p.add_argument("--filled-qty")
    p.add_argument("--filled-price")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p = sub.add_parser("fill", help="record a fill in trader/portfolio.json")
    p.add_argument("--symbol", required=True)
    p.add_argument("--side", required=True, choices=["buy", "sell"])
    p.add_argument("--qty", required=True)
    p.add_argument("--price", required=True)
    p.add_argument("--date", help="YYYY-MM-DD (default: today in India)")
    p.add_argument("--now")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--state", default="trader/state/broker.json")
    more_commands(sub)
    return ap


def more_commands(sub):
    """flatten, the reports (journal, tax, reconcile, log), and the live account's sync and nofill."""
    p = sub.add_parser("flatten", help="a sell ticket that closes a symbol's position by flat_by")
    p.add_argument("--symbol", required=True)
    p.add_argument("--qty", help="shares you hold, from get_open_position (default: trader/portfolio.json)")
    p.add_argument("--short", action="store_true", help="with --qty: the position is a short, so buy it back")
    p.add_argument("--orders", default="trader/orders.json", help="where the ticket is written")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--plan", default="trader/plan.json")
    p.add_argument("--config", default="trader/config.json")
    clock_args(p)
    p = sub.add_parser("journal", help="closed trades: win rate, average R, P&L after charges")
    p.add_argument("--state", default="trader/state/broker.json")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--from", dest="date_from", help="YYYY-MM-DD")
    p.add_argument("--to", dest="date_to", help="YYYY-MM-DD")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--paper", action="store_true", help="paper trades only")
    g.add_argument("--live", action="store_true", help="live trades only")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("tax", help="a financial year's intraday P&L, charges and turnover (a worksheet)")
    p.add_argument("--fy", required=True, help="FY27 = April 2026 to March 2027")
    p.add_argument("--state", default="trader/state/broker.json")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--include-paper", choices=["no", "yes", "only"], default="no")
    p.add_argument("--csv", metavar="PATH", help="also write one row per trade")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("reconcile", help="the broker against the plan: unprotected positions, orphan orders")
    p.add_argument("--paper", action="store_true", help="the paper account (the default on a paper config)")
    p.add_argument("--positions", help="the JSON of the Kite connector's portfolio, mode positions")
    p.add_argument("--broker-orders", help="the JSON of the Kite connector's orders, mode list")
    p.add_argument("--state", default="trader/state/broker.json")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--json", action="store_true")
    clock_args(p)
    p = sub.add_parser("sync", help="live account: Kite's executed trades into the log and the portfolio")
    p.add_argument("--trades", required=True, help="the JSON of the Kite connector's orders, mode all_trades")
    p.add_argument("--state", default="trader/state/broker.json")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--now")
    p = sub.add_parser("nofill", help="live account: an approved entry that never filled, from Kite's order history")
    p.add_argument("--symbol", required=True)
    p.add_argument("--date", required=True, help="YYYY-MM-DD, the day of the entry")
    p.add_argument("--note", required=True, help="why, e.g. \"limit expired unfilled\"")
    p.add_argument("--state", default="trader/state/broker.json")
    p.add_argument("--now")
    p = sub.add_parser("log", help="today's decisions")
    p.add_argument("--state", default="trader/state/broker.json")
    clock_args(p)
    p.add_argument("--all", action="store_true")


def clock_args(p):
    """The clock options every command takes."""
    p.add_argument("--now", help="pretend it is this IST time, e.g. \"2026-11-05 09:40\"")
    p.add_argument("--today", help="YYYY-MM-DD (default: today in India)")


def order_args(p):
    """The files the order commands read, and the clock."""
    p.add_argument("--orders", default="trader/orders.json")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--risk", default="trader/state/risk.json")
    p.add_argument("--state", default="trader/state/broker.json")
    clock_args(p)


def main(argv=None):
    ap = parser()
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        run = {"show": cmd_show, "approve": cmd_approve, "decline": cmd_decline, "result": cmd_result,
               "paper": cmd_paper, "paper-check": cmd_paper_check,
               "fill": cmd_fill, "flatten": cmd_flatten, "reconcile": cmd_reconcile, "log": cmd_log, "journal": cmd_journal,
               "tax": cmd_tax, "sync": cmd_sync, "nofill": cmd_nofill}[a.cmd]
        if a.cmd in WRITERS:
            with state_lock(a.state, say=lambda m: print(m, file=sys.stderr)):
                return run(a)
        return run(a)
    except TicketError as e:
        print("ticket.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
