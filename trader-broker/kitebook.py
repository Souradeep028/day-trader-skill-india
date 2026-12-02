"""The book: Kite's positions, orders and today's plans, in one shape the guardian decides from.

snapshot reads Kite (positions, orders) and the day's plans; book puts each open intraday position with its
stop, its target and the guardian's own orders (tagged guard_tag); pending is an order still working;
tick_for and tick_away put a price on the stock's real tick (Kite's instrument list, else NSE's table)."""

import csv
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import reconcile  # noqa: E402
import ticket  # noqa: E402
import tradercore  # noqa: E402
from kiteapi import KiteError  # noqa: E402


TAG = "dtsg"                      # the guardian's own orders; the pack's are all "dts..."
STATE_DIR = os.path.join("trader", "state")
TICKS = os.path.join(STATE_DIR, "ticks.json")


# ---------------------------------------------------------------- the book: Kite's view, in one shape

def book(positions_doc, orders_doc):
    """Kite's positions and orders -> (positions, orders, others).
    positions {SYM.NS: {"qty", "avg", "ltp"}} for NSE MIS (intraday); others: [SYM.NS (product)] it leaves alone;
    orders [{"id", "symbol", "side", "type", "product", "qty", "pending", "status", "trigger", "price", "tag"}]."""
    pos, others = {}, []
    for p in reconcile.position_rows(positions_doc):
        q = ticket._f(p.get("quantity"))
        if not q:
            continue
        sym = str(p.get("tradingsymbol", "")).upper() + ".NS"
        prod = str(p.get("product") or "MIS").upper()
        if str(p.get("exchange", "NSE")).upper() != "NSE" or prod != "MIS":
            others.append("%s (%s %s)" % (sym, p.get("exchange", "NSE"), prod))
            continue
        x = pos.setdefault(sym, {"qty": 0.0, "avg": None, "ltp": None})
        x["qty"] += q
        x["avg"] = ticket._f(p.get("average_price")) or x["avg"]
        x["ltp"] = ticket._f(p.get("last_price")) or x["ltp"]
    orders = []
    for o in reconcile._rows(orders_doc, "data", "orders"):
        if str(o.get("exchange", "NSE")).upper() != "NSE":
            continue
        q = ticket._f(o.get("quantity")) or 0
        orders.append({"id": str(o.get("order_id") or o.get("id") or "?"),
                       "symbol": str(o.get("tradingsymbol", "")).upper() + ".NS",
                       "side": str(o.get("transaction_type", "")).lower(),
                       "type": str(o.get("order_type", "")).upper(),
                       "product": str(o.get("product") or "MIS").upper(), "qty": q,
                       "pending": ticket._f(o.get("pending_quantity")) if o.get("pending_quantity") is not None else q,
                       "status": str(o.get("status", "")).upper(), "trigger": ticket._f(o.get("trigger_price")),
                       "price": ticket._f(o.get("price")), "tag": str(o.get("tag") or "")})
    return pos, orders, others


SNAPSHOT_TRIES = 3                # reads of the orders before a book that keeps changing is taken as it is


def position_key(positions_doc):
    """What a fill changes in Kite's positions: each row's quantity (not its last price, which moves all the time)."""
    return sorted((str(p.get("tradingsymbol", "")).upper(), str(p.get("exchange", "")).upper(),
                   str(p.get("product", "")).upper(), ticket._f(p.get("quantity")) or 0.0)
                  for p in reconcile.position_rows(positions_doc))


def snapshot(kite, tries=SNAPSHOT_TRIES):
    """One consistent book from Kite: (positions, orders, others), as book().
    Kite's positions and orders are two requests. A fill between them pairs shares still held with a stop that has
    already sold some of them, so the stop looks short and a second stop goes on, for shares that are gone. So the
    positions are read on both sides of the orders, and the book is taken only when they did not change in between.
    A book that keeps changing (a fill landing in every read) is taken after `tries` reads of the orders with the
    positions read AFTER them: never older than the orders, so a filled stop shows as fewer shares held, never as
    a stop gone missing."""
    before = kite.positions()
    for _ in range(max(1, tries)):
        orders = kite.orders()
        after = kite.positions()
        if position_key(after) == position_key(before):
            break
        before = after
    return book(after, orders)


def pending(orders, sym=None):
    return [o for o in orders if o["status"] in reconcile.OPEN_STATUSES and o["product"] == "MIS"
            and (sym is None or o["symbol"] == sym)]


def closing_market(o):
    """The guardian's own market close: never cancelled by the guardian, and counted as covering its shares."""
    return o["tag"].startswith(TAG) and o["type"] == "MARKET"


def plans_today(state, today):
    """{SYM: {"side", "stop", "qty", "tag"}}: today's approved live entries, the stop you said yes to."""
    out = {}
    for r in (state or {}).get("orders", []):
        if (r.get("status") == "approved" and ticket.rec_day(r) == today and r.get("kind", "entry") == "entry"
                and not r.get("paper")):
            out[str(r.get("symbol", "")).upper()] = {
                "side": str(r.get("side", "")).lower(), "stop": ticket._f(r.get("stop")), "qty": ticket._f(r.get("qty")),
                "tag": "dts" + str(r.get("fingerprint", ""))[:8], "fingerprint": str(r.get("fingerprint", ""))}
    return out


def guard_tag(plan):
    return (TAG + plan["fingerprint"][:8]) if plan and plan.get("fingerprint") else TAG + "manual"


def tick_away(x, long, tick=None):
    """A stop on the NSE tick, away from the price: down for a long's stop, up for a short's."""
    tick = tick or tick_for(x)
    n = math.floor(x / tick + 1e-6) if long else math.ceil(x / tick - 1e-6)
    return round(n * tick, 2)


def tick_for(price, sym=None, ticks=None):
    """The stock's NSE tick: Kite's instrument list when there is one (NSE sets it from last month's close), else
    a tick that is valid whichever band last month's close was in (tradercore.safe_tick)."""
    if ticks and sym in ticks:
        return ticks[sym]
    return tradercore.safe_tick(price)


def parse_instruments(text):
    """Kite's instrument list (CSV, /instruments/NSE) -> {SYM.NS: tick} for NSE stocks and ETFs (EQ)."""
    out = {}
    for row in csv.DictReader(text.splitlines()):
        if (row.get("exchange") or "NSE") != "NSE" or (row.get("instrument_type") or "") != "EQ":
            continue
        if (row.get("segment") or "NSE") != "NSE":
            continue
        try:
            t = float(row.get("tick_size") or 0)
        except ValueError:
            continue
        sym = str(row.get("tradingsymbol") or "").strip().upper()
        if sym and t > 0:
            out[sym + ".NS"] = t
    return out


def load_ticks(kite, today, path=TICKS, say=print):
    """Today's ticks: trader/state/ticks.json when it was read today, else from Kite (and saved), else the file
    from earlier this month (NSE revises ticks monthly), else None."""
    try:
        doc = ticket.read_json(path, "tick sizes", required=False) if os.path.exists(path) else None
        if doc and doc.get("date") == today and doc.get("ticks"):
            return {k: float(v) for k, v in doc["ticks"].items()}
    except (ticket.TicketError, ValueError, TypeError, AttributeError):
        pass                              # a broken file is read again from Kite below
    try:
        got = parse_instruments(kite.instruments("NSE"))
        if not got:
            raise KiteError("Kite's instrument list had no NSE stocks")
        ticket.write_json(path, {"date": today, "source": "Kite instruments, NSE", "ticks": got})
        return got
    except Exception as e:  # noqa: BLE001  (a tick list that cannot be read must never stop the guarding)
        old = tradercore.kite_ticks(path, today)
        say("WARNING  could not read Kite's tick sizes (%s): %s" % (
            e, "using this month's saved list" if old else "stops go on the tick of the band above the price"))
        return old
