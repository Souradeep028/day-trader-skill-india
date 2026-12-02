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
import csv
import datetime
import hashlib
import json
import math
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
import reconcile  # noqa: E402
import orderticket  # noqa: E402  (the Kite call for an order)
import check  # noqa: E402
import daylimits  # noqa: E402
import livegate  # noqa: E402
import riskbase  # noqa: E402
import kitews  # noqa: E402  (Kite's pushed order updates: a pass at once on a fill)

TAG = "dtsg"                      # the guardian's own orders; the pack's are all "dts..."
POLL = 5                          # seconds between passes
ROUNDS = 3                        # decide and act up to this many times a pass (a cancel, then the close)
MAX_REJECTS = 2                   # rejected guardian stops (or closes) on one symbol today before it changes course
MAX_FLAT_REJECTS = 5              # rejected flat-by closes on one symbol before it stops sending and only alerts
FAIL_ALERT = 3                    # consecutive failed reads of Kite before an alert
BASE = "https://api.kite.trade"
OPEN = datetime.time(9, 15)
CLOSE = datetime.time(15, 30)
STATE_DIR = os.path.join("trader", "state")
SESSION = os.path.join(STATE_DIR, "kite_session.json")
HEARTBEAT = os.path.join(STATE_DIR, "guardian.json")
LOG = os.path.join(STATE_DIR, "guardian-log.jsonl")
TICKS = os.path.join(STATE_DIR, "ticks.json")
CENT = 0.005
CONVERT_FAILED = set()            # stops Kite would not turn into a MARKET order today: closed the old way instead
IP_REFUSED = re.compile(r"\bIP\b|ip address|whitelist|static ip", re.I)


class GuardianError(Exception):
    pass


class KiteError(Exception):
    def __init__(self, message, kind=None, status=None):
        super().__init__(message)
        self.kind, self.status = kind, status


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


# ---------------------------------------------------------------- decide: one snapshot -> actions

def unplanned_max_loss(cfg, state, forward, today):
    """The max loss a position the pack did not plan gets its stop at: what trader-risk would allow a live entry
    right now, after the drawdown cut and the live ramp (25 %, 50 %, 100 %). With the live lock closed, the first
    step of the ramp."""
    c = dict(check.DEFAULTS)
    c.update(check.inr_keys(cfg or {}))
    rates = c.get("charges")
    dd = tradercore.drawdown(state, check._f(c.get("budget")), rates)
    cap, _ = daylimits.max_loss_now(c, dd)
    base = check._f(c.get("max_loss_per_trade_inr")) or 500.0
    cap = cap or base
    if livegate.live_gate(forward, today)[0]:
        factor = livegate.live_ramp(forward, state, today, rates)["factor"]
    else:
        factor = riskbase.RAMP[0]
    return round(min(cap, base * factor), 2)


def rejected_today(orders):
    """How many of the guardian's own orders Kite rejected today: {(SYM, "stop" | "market"): n} for the symbol,
    and {(SYM, "stop" | "market", tag): n} for one position's orders (each approved entry has its own tag, so
    a stock whose stops were rejected this morning does not count against a new position in it this
    afternoon)."""
    out = {}
    for o in orders:
        if o["status"] != "REJECTED":
            continue
        # the guardian's own, and a pack stop it turned into a market close at the flat-by (it keeps its dts tag)
        if o["tag"].startswith(TAG) or (o["tag"].startswith("dts") and o["type"] == "MARKET"):
            k = (o["symbol"], "market" if o["type"] == "MARKET" else "stop")
            out[k] = out.get(k, 0) + 1
            out[k + (o["tag"],)] = out.get(k + (o["tag"],), 0) + 1
    return out


def flat_by_actions(pos, orders, plans, flat_by, rejected, no_convert=()):
    """At the flat-by: out of every MIS position, never without a stop on the way. Per symbol, in rounds:
    1. cancel every pending order that is not a stop or a market order on the closing side (entries still
       waiting, targets); the stops stay on while they go;
    2. turn each stop into a MARKET order (one modify: it covers the same shares the moment it changes) and close
       what the stops do not cover at market. More stops than shares, or a stop Kite would not convert
       (no_convert): cancel the stops, and close at market on the next round."""
    acts, alerts = [], []
    hh = flat_by.strftime("%H:%M")
    for sym in sorted(set(pos) | {o["symbol"] for o in pending(orders)}):
        q = pos.get(sym, {}).get("qty", 0.0)
        live = pending(orders, sym)
        if abs(q) < 1e-9:
            for o in live:
                acts.append({"do": "cancel", "symbol": sym, "order_id": o["id"], "phase": "flat-by",
                             "why": "flat-by %s: cancel %s %s %s" % (hh, o["type"], o["side"].upper(),
                                                                      ticket._str_num(o["pending"]))})
            continue
        closing = "sell" if q > 0 else "buy"
        stops = [o for o in live if o["side"] == closing and o["type"] in reconcile.STOP_TYPES]
        markets = [o for o in live if o["side"] == closing and o["type"] == "MARKET"]
        rest = [o for o in live if o not in stops and o not in markets]
        for o in rest:
            acts.append({"do": "cancel", "symbol": sym, "order_id": o["id"], "phase": "flat-by",
                         "why": "flat-by %s: cancel %s %s %s first (the stops stay on)"
                                % (hh, o["type"], o["side"].upper(), ticket._str_num(o["pending"]))})
        if rest:
            continue                      # convert and close on the next round, once they are gone
        if rejected.get((sym, "market"), 0) >= MAX_FLAT_REJECTS:
            alerts.append("%s: %d market closes rejected at the flat-by; the guardian has stopped sending them. %s "
                          "is still open: close it yourself (Zerodha squares off MIS at about 15:20)"
                          % (sym, rejected[(sym, "market")], describe(sym, q)))
            continue
        left = abs(q) - sum(o["pending"] for o in markets)
        covered = sum(o["pending"] for o in stops)
        if covered > left + 1e-9 or any(o["id"] in no_convert for o in stops):
            for o in stops:
                acts.append({"do": "cancel", "symbol": sym, "order_id": o["id"], "phase": "flat-by",
                             "why": "flat-by %s: cancel %s %s %s, then close at market"
                                    % (hh, o["type"], o["side"].upper(), ticket._str_num(o["pending"]))})
            continue
        for o in stops:
            acts.append({"do": "modify", "symbol": sym, "order_id": o["id"], "order_type": "MARKET",
                         "phase": "flat-by", "why": "flat-by %s: turn stop %s (%s %s) into a market close"
                                                    % (hh, o["id"], o["side"].upper(), ticket._str_num(o["pending"]))})
        if left - covered > 1e-9:
            n = left - covered
            acts.append(close_at_market(sym, n if q > 0 else -n, plans.get(sym), "flat-by",
                                        "flat-by %s: close %s" % (hh, describe(sym, n if q > 0 else -n))))
    return acts, alerts


def decide(pos, orders, plans, now_ist, cfg, max_loss=None, ticks=None, no_convert=()):
    """Pure. Returns (actions, alerts). Each action: {"do": place|cancel|modify, "symbol", "why", "phase", ...}.
    max_loss: the rupees an unplanned position's stop is set at (unplanned_max_loss); default the config's.
    ticks: {SYM: tick} from Kite's instrument list (load_ticks). no_convert: stop order ids Kite would not turn
    into a MARKET order at the flat-by.

    At or after the flat-by: flat_by_actions. Before it, each stock in turn: a flat one's leftover orders
    (_flat_stock); a position's stop level (_stop_level), then, in order, through the stop (_through_stop),
    a stop moved away (_restore), more stops or targets than shares (_trim), and shares no stop covers
    (_protect)."""
    acts, alerts = [], []
    flat_by = riskbase.hhmm(cfg.get("flat_by") or "15:10", "flat_by")
    t = now_ist.time().replace(second=0, microsecond=0)
    unplanned = str(cfg.get("guardian_unplanned") or "max_loss").lower()
    max_loss = max_loss or ticket._f(cfg.get("max_loss_per_trade_inr")) or 500.0
    rejected = rejected_today(orders)

    if flat_by and t >= flat_by:
        return flat_by_actions(pos, orders, plans, flat_by, rejected, no_convert)

    for sym in sorted(set(pos) | {o["symbol"] for o in pending(orders)}):
        q = pos.get(sym, {}).get("qty", 0.0)
        live = pending(orders, sym)
        if abs(q) < 1e-9:
            _flat_stock(sym, live, plans.get(sym), acts, alerts)
            continue
        long = q > 0
        closing = "sell" if long else "buy"
        x = {"sym": sym, "q": q, "long": long, "closing": closing, "ltp": pos[sym].get("ltp"),
             "stops": [o for o in live if o["type"] in reconcile.STOP_TYPES and o["side"] == closing],
             "others": [o for o in live if o["type"] not in reconcile.STOP_TYPES and o["side"] == closing
                        and not closing_market(o)],
             "closing_now": sum(o["pending"] for o in live if closing_market(o) and o["side"] == closing)}
        x["cover"] = sum(o["pending"] for o in x["stops"])
        x["want"], x["planned"], x["plan"] = _stop_level(x, pos[sym], plans.get(sym), ticks, unplanned, max_loss,
                                                         alerts)
        if _through_stop(x, acts, alerts):
            continue
        _restore(x, acts)
        _trim(x, acts, alerts)
        _protect(x, rejected, max_loss, acts, alerts)
    return acts, alerts


def _flat_stock(sym, live, plan, acts, alerts):
    """No position: the pack's orders that would open one (not today's planned entry) are cancelled; another
    stop order still open is said."""
    for o in live:
        entry = plan and o["side"] == plan["side"]
        if o["tag"].startswith("dts") and not entry:
            acts.append({"do": "cancel", "symbol": sym, "order_id": o["id"], "phase": "orphan",
                         "plan_side": plan["side"] if plan else None,
                         "why": "orphan: %s %s %s still open on a flat %s; it would open a new position"
                                % (o["type"], o["side"].upper(), ticket._str_num(o["pending"]), sym)})
        elif o["type"] in reconcile.STOP_TYPES and not entry:
            alerts.append("%s is flat but stop order %s (not the pack's) is still open: check it" % (sym, o["id"]))


def _stop_level(x, p, plan, ticks, unplanned, max_loss, alerts):
    """(the stop the position should have, planned or not, the plan or None): today's approved stop on the
    stock's tick (tighter, never wider), else for an unplanned position the max-loss level from its average
    price ("guardian_unplanned": "max_loss"), else None with an alert."""
    sym, q, long = x["sym"], x["q"], x["long"]
    if plan and plan.get("stop") and plan["side"] == ("buy" if long else "sell"):
        want = plan["stop"]
        tk = (ticks or {}).get(sym)
        if tk and not tradercore.on_tick(want, tk):
            # off the stock's real tick, the exchange would reject it: the nearest tick toward the price
            # (tighter, never wider)
            want = tick_away(want, not long, tk)
        return want, True, plan
    want = None
    if plan:
        alerts.append("%s: the position is %s but today's approved entry was a %s: managed as unplanned"
                      % (sym, "long" if long else "short", plan["side"]))
        plan = None
    if unplanned == "max_loss" and p.get("avg"):
        lvl = p["avg"] - max_loss / abs(q) if long else p["avg"] + max_loss / abs(q)
        want = tick_away(lvl, long, tick_for(lvl, sym, ticks))
        if want <= 0:
            want = None
    if not want:
        alerts.append("%s: %s with no approved stop%s" % (sym, describe(sym, q),
                                                           "" if x["cover"] >= abs(q) else ", and it is unprotected"))
    return want, False, plan


def _through_stop(x, acts, alerts):
    """The price is at or past the stop. Covered by stops at or inside it: the exchange triggers them, nothing
    to do. Not covered: a planned position is closed at market (its stops and targets cancelled first); an
    unplanned one is said, never closed. Returns True when the stock is done for this pass."""
    sym, q, long, want, ltp, stops, others = x["sym"], x["q"], x["long"], x["want"], x["ltp"], x["stops"], x["others"]
    through = bool(want and ltp and ((long and ltp <= want + CENT) or (not long and ltp >= want - CENT)))
    if not through:
        return False
    inside = all(o["trigger"] and want and ((long and o["trigger"] >= want - CENT) or
                                            (not long and o["trigger"] <= want + CENT)) for o in stops)
    if x["cover"] >= abs(q) - 1e-9 and inside:
        return True                       # the stops cover it at or inside the plan: the exchange triggers them
    if not x["planned"]:
        alerts.append("%s: %s is at %s, past its max-loss level %s, and not fully covered: close it yourself "
                      "(the guardian never closes a position the pack did not plan, before the flat-by)"
                      % (sym, describe(sym, q), ticket._p(ltp), ticket._p(want)))
        return True
    for o in stops + others:
        acts.append({"do": "cancel", "symbol": sym, "order_id": o["id"], "phase": "close",
                     "why": "through the stop: %s is at %s, the stop is %s; cancel %s %s first"
                            % (sym, ticket._p(ltp), ticket._p(want), o["type"], o["id"])})
    left = abs(q) - x["closing_now"]
    if not stops and not others and left > 1e-9:
        acts.append(close_at_market(sym, left if long else -left, x["plan"], "close",
                                    "through the stop: %s is at %s, past the approved stop %s: close %s at "
                                    "market" % (sym, ticket._p(ltp), ticket._p(want), describe(sym, q))))
    return True


def _restore(x, acts):
    """A planned position's stop moved away from the approved one is moved back (only ever tighter)."""
    if not x["planned"]:
        return
    want, long = x["want"], x["long"]
    for o in x["stops"]:
        if o["trigger"] and ((long and o["trigger"] < want - CENT) or (not long and o["trigger"] > want + CENT)):
            acts.append({"do": "modify", "symbol": x["sym"], "order_id": o["id"], "trigger": want, "phase": "restore",
                         "why": "stop moved away: %s triggers at %s, the approved stop is %s: move it back"
                                % (o["id"], ticket._p(o["trigger"]), ticket._p(want))})


def _trim(x, acts, alerts):
    """The pack's stops and targets cut to the position, the newest first; more that are not the pack's are
    said."""
    sym, q = x["sym"], x["q"]
    for group, word in ((x["stops"], "stops"), (x["others"], "targets")):
        total = sum(o["pending"] for o in group)
        extra = total - abs(q)
        if extra <= 1e-9:
            continue
        mine = sorted((o for o in group if o["tag"].startswith("dts")), key=lambda o: o["id"], reverse=True)
        for o in mine:
            if extra <= 1e-9:
                break
            if o["pending"] <= extra + 1e-9:
                acts.append({"do": "cancel", "symbol": sym, "order_id": o["id"], "phase": "trim",
                             "why": "%s for %s shares on a %s-share position: cancel %s"
                                    % (word, ticket._str_num(total), ticket._str_num(abs(q)), o["id"])})
                extra -= o["pending"]
            else:
                acts.append({"do": "modify", "symbol": sym, "order_id": o["id"], "qty": o["pending"] - extra,
                             "phase": "trim", "why": "%s for %s shares on a %s-share position: cut %s to %s"
                             % (word, ticket._str_num(total), ticket._str_num(abs(q)), o["id"],
                                ticket._str_num(o["pending"] - extra))})
                extra = 0
        if extra > 1e-9:
            alerts.append("%s: %s for %s shares more than the %s held, not the pack's orders: cancel the extra "
                          "yourself" % (sym, word, ticket._str_num(extra), ticket._str_num(abs(q))))


def _protect(x, rejected, max_loss, acts, alerts):
    """The shares no stop covers (a market close on its way covers its own) get an SL-M at the stop. After
    MAX_REJECTS stops refused today for this position, a planned one is closed at market instead (unless market
    orders were refused as often), and an unplanned one is said."""
    sym, q, long, want, plan, planned = x["sym"], x["q"], x["long"], x["want"], x["plan"], x["planned"]
    short = abs(q) - x["cover"] - x["closing_now"]
    if short <= 1e-9 or not want:
        return
    tag = guard_tag(plan)          # this position's own orders: an earlier trade's rejects do not count
    n_stop, n_mkt = rejected.get((sym, "stop", tag), 0), rejected.get((sym, "market", tag), 0)
    if n_stop >= MAX_REJECTS:
        if planned and n_mkt < MAX_REJECTS:
            # a stop Kite will not take leaves the position open with nothing under it: get out instead
            for o in x["others"]:
                acts.append({"do": "cancel", "symbol": sym, "order_id": o["id"], "phase": "close",
                             "why": "%d stops rejected: cancel %s %s first, then close at market"
                                    % (n_stop, o["type"], o["id"])})
            if not x["others"]:
                acts.append(close_at_market(sym, short if long else -short, plan, "close",
                                            "%d stops rejected today: %s has no stop for %s shares: close "
                                            "them at market" % (n_stop, describe(sym, q), ticket._str_num(short))))
            alerts.append("%s: %d stop orders rejected today: closing the unprotected %s shares at market"
                          % (sym, n_stop, ticket._str_num(short)))
        else:
            alerts.append("%s: %d stop orders rejected today; the guardian has stopped trying. %s is "
                          "UNPROTECTED for %s shares: act now" % (sym, n_stop, describe(sym, q),
                                                                 ticket._str_num(short)))
        return
    acts.append({"do": "place", "symbol": sym, "side": x["closing"], "order_type": "SL-M", "qty": short,
                 "trigger": want, "tag": guard_tag(plan), "phase": "protect",
                 "why": "unprotected: %s, stops cover %s; SL-M %s %s at %s (%s)"
                        % (describe(sym, q), ticket._str_num(x["cover"]), x["closing"].upper(), ticket._str_num(short),
                           ticket._p(want), "the approved stop" if planned
                           else "%s, the max loss a live entry gets now" % check.money(max_loss))})


def close_at_market(sym, q, plan, phase, why):
    return {"do": "place", "symbol": sym, "side": "sell" if q > 0 else "buy", "order_type": "MARKET", "qty": abs(q),
            "trigger": None, "tag": guard_tag(plan), "phase": phase, "why": why}


def describe(sym, q):
    return "%s %s %s" % ("long" if q > 0 else "short", ticket._str_num(abs(q)), sym)


# ---------------------------------------------------------------- validate: the action against a FRESH snapshot

def validate(a, pos, orders):
    """None when the action still only reduces or protects in this fresh snapshot, else why not. The last line of
    defence: whatever decide() got wrong, nothing here can open, add to or unprotect a position."""
    sym = a["symbol"]
    if not str(sym).endswith(".NS"):
        return "not an NSE symbol"
    q = pos.get(sym, {}).get("qty", 0.0)
    ltp = pos.get(sym, {}).get("ltp")
    live = pending(orders, sym)
    closing = "sell" if q > 0 else "buy"
    stop_cover = sum(o["pending"] for o in live if o["type"] in reconcile.STOP_TYPES and o["side"] == closing)
    market_cover = sum(o["pending"] for o in live if closing_market(o) and o["side"] == closing)
    all_cover = sum(o["pending"] for o in live if o["side"] == closing)
    if a["do"] == "place":
        if abs(q) < 1e-9:
            return "%s is flat now" % sym
        if a["side"] != closing:
            return "a %s would add to the %s position" % (a["side"], "long" if q > 0 else "short")
        qty = a["qty"]
        if qty < 1 or abs(qty - round(qty)) > 1e-9:
            return "qty %r is not a whole number of shares" % qty
        if a["order_type"] == "SL-M":
            if qty > abs(q) - stop_cover - market_cover + 1e-9:
                return "stops and closes would cover %s of a %s-share position" % (
                    ticket._str_num(stop_cover + market_cover + qty), ticket._str_num(abs(q)))
            trig = a.get("trigger")
            if not trig or trig <= 0:
                return "no trigger price"
            if ltp and ((q > 0 and trig >= ltp - CENT) or (q < 0 and trig <= ltp + CENT)):
                return "the trigger %s is on the wrong side of the last price %s" % (ticket._p(trig), ticket._p(ltp))
            return None
        if a["order_type"] == "MARKET":
            if qty > abs(q) - all_cover + 1e-9:
                return "closing orders for %s shares are still open on a %s-share position" % (
                    ticket._str_num(all_cover), ticket._str_num(abs(q)))
            return None
        return "order type %s is not one the guardian places" % a["order_type"]
    o = next((x for x in orders if x["id"] == a["order_id"]), None)
    if not o or o not in live:
        return "order %s is no longer pending" % a["order_id"]
    if a["do"] == "cancel":
        if closing_market(o):
            return "the guardian's own market close is never cancelled"
        if a["phase"] in ("flat-by", "close"):
            return None
        if abs(q) < 1e-9:
            if a["phase"] != "orphan" or not o["tag"].startswith("dts") or o["side"] == a.get("plan_side"):
                return "not an orphan of the pack's"
            return None
        if o["side"] != closing:
            return "cancelling an order on the opening side is not the guardian's to do before the flat-by"
        if o["type"] in reconcile.STOP_TYPES and stop_cover - o["pending"] < abs(q) - 1e-9:
            return "cancelling it would leave the position under-protected"
        if o["type"] not in reconcile.STOP_TYPES and not o["tag"].startswith("dts"):
            return "not one of the pack's orders"
        return None
    if a["do"] == "modify":
        if abs(q) < 1e-9 or o["side"] != closing:
            return "not a closing order of an open position"
        if a.get("order_type") is not None:
            if a["order_type"] != "MARKET" or a["phase"] != "flat-by":
                return "only a stop, and only at the flat-by, is turned into a market order"
            if o["type"] not in reconcile.STOP_TYPES:
                return "not a stop"
            if all_cover > abs(q) + 1e-9:
                return "closing orders for %s shares are open on a %s-share position" % (
                    ticket._str_num(all_cover), ticket._str_num(abs(q)))
            return None
        if a.get("qty") is not None:
            new = a["qty"]
            cover = stop_cover if o["type"] in reconcile.STOP_TYPES else all_cover - stop_cover
            if new < 1 or new > o["pending"] - 1e-9:
                return "a modify may only cut the quantity"
            if o["type"] in reconcile.STOP_TYPES and cover - o["pending"] + new < abs(q) - 1e-9:
                return "cutting it would leave the position under-protected"
        if a.get("trigger") is not None:
            new, old = a["trigger"], o["trigger"]
            if o["type"] not in reconcile.STOP_TYPES or old is None:
                return "not a stop"
            if (q > 0 and new <= old + CENT) or (q < 0 and new >= old - CENT):
                return "a modify may only move a stop closer"
            if ltp and ((q > 0 and new >= ltp - CENT) or (q < 0 and new <= ltp + CENT)):
                return "the trigger %s is on the wrong side of the last price %s" % (ticket._p(new), ticket._p(ltp))
        return None
    return "unknown action %r" % a["do"]


# ---------------------------------------------------------------- Kite Connect (v3), standard library only

REQUEST_GAP = 0.11                # seconds between Kite requests: under Kite Connect's 10 a second per API key
RATE_RETRIES = (1.0, 2.0)         # waits before trying again after Kite's 429 (too many requests: nothing was done)


class Kite:
    def __init__(self, api_key, access_token, base=BASE, timeout=7, gap=REQUEST_GAP, sleep=time.sleep,
                 clock=time.monotonic):
        self.api_key, self.token, self.base, self.timeout = api_key, access_token, base.rstrip("/"), timeout
        self.gap, self.sleep, self.clock, self.last = gap, sleep, clock, None

    def _pace(self):
        """Never two requests closer than REQUEST_GAP: a flat-by pass with three positions makes about 25 calls,
        and Kite refuses what goes over its rate limit, at the moment the exits matter most."""
        if self.last is not None:
            wait = self.gap - (self.clock() - self.last)
            if wait > 0:
                self.sleep(wait)
        self.last = self.clock()

    def _req(self, method, path, data=None, auth=True):
        """One request, paced. A 429 (too many requests) is tried again after RATE_RETRIES: Kite did nothing with
        it, so even an order is safe to send again. Anything else, a timeout above all, is never retried here."""
        for wait in RATE_RETRIES + (None,):
            try:
                return self._send(method, path, data, auth)
            except KiteError as e:
                if e.status != 429 or wait is None:
                    raise
                self.sleep(wait)

    def _send(self, method, path, data=None, auth=True):
        self._pace()
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        headers = {"X-Kite-Version": "3", "User-Agent": "day-trader-guardian"}
        if auth:
            headers["Authorization"] = "token %s:%s" % (self.api_key, self.token)
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(self.base + path, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                doc = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                doc = json.loads(e.read().decode("utf-8"))
            except ValueError:
                doc = {}
            raise KiteError(doc.get("message") or str(e), doc.get("error_type"), e.code)
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise KiteError("no answer from Kite: %s" % e, "NetworkException")
        if doc.get("status") != "success":
            raise KiteError(doc.get("message") or "Kite said no", doc.get("error_type"))
        return doc.get("data")

    def positions(self):
        return {"data": self._req("GET", "/portfolio/positions")}

    def orders(self):
        return {"data": self._req("GET", "/orders")}

    def trades(self):
        return {"data": self._req("GET", "/trades")}

    def profile(self):
        return self._req("GET", "/user/profile")

    def place(self, params):
        return (self._req("POST", "/orders/regular", params) or {}).get("order_id")

    def modify(self, order_id, params):
        return self._req("PUT", "/orders/regular/%s" % urllib.parse.quote(order_id), params)

    def cancel(self, order_id):
        return self._req("DELETE", "/orders/regular/%s" % urllib.parse.quote(order_id))

    def instruments(self, exchange="NSE"):
        """Kite's instrument list for one exchange, as its CSV text (a few MB, once a day)."""
        headers = {"X-Kite-Version": "3", "User-Agent": "day-trader-guardian",
                   "Authorization": "token %s:%s" % (self.api_key, self.token)}
        req = urllib.request.Request("%s/instruments/%s" % (self.base, urllib.parse.quote(exchange)), headers=headers)
        self._pace()
        try:
            with urllib.request.urlopen(req, timeout=max(self.timeout, 30)) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raise KiteError("Kite's instrument list: %s" % e, None, e.code)
        except (urllib.error.URLError, OSError) as e:
            raise KiteError("no answer from Kite: %s" % e, "NetworkException")

    def session(self, request_token, api_secret):
        checksum = hashlib.sha256((self.api_key + request_token + api_secret).encode()).hexdigest()
        return self._req("POST", "/session/token", {"api_key": self.api_key, "request_token": request_token,
                                                     "checksum": checksum}, auth=False)


def protection(cfg):
    """market_protection for MARKET and SL-M orders: the config's "guardian_market_protection", default -1 (Kite's
    automatic protection); null in the config leaves it out."""
    return cfg.get("guardian_market_protection", orderticket.MARKET_PROTECTION) if cfg is not None else \
        orderticket.MARKET_PROTECTION


def place_params(a, cfg):
    p = {"tradingsymbol": orderticket.tradingsymbol(a["symbol"]), "exchange": "NSE",
         "transaction_type": a["side"].upper(), "order_type": a["order_type"], "quantity": int(round(a["qty"])),
         "product": "MIS", "validity": "DAY", "tag": a["tag"][:20]}
    if a["order_type"] == "SL-M":
        p["trigger_price"] = "%.2f" % a["trigger"]
    mp = protection(cfg)
    if a["order_type"] in ("MARKET", "SL-M") and mp is not None:
        p["market_protection"] = mp
    return p


def send(kite, a, o, cfg):
    """One validated action to Kite. Returns a short result string."""
    if a["do"] == "place":
        return "order %s" % kite.place(place_params(a, cfg))
    if a["do"] == "cancel":
        kite.cancel(a["order_id"])
        return "cancelled"
    if a.get("order_type") == "MARKET":
        # a stop turned into a market close: the same shares, the same order, no gap without one
        params = {"order_type": "MARKET", "validity": "DAY", "quantity": int(round(o["pending"]))}
        mp = protection(cfg)
        if mp is not None:
            params["market_protection"] = mp
        kite.modify(a["order_id"], params)
        return "modified to MARKET"
    params = {"order_type": o["type"], "validity": "DAY"}
    params["quantity"] = int(round(a["qty"] if a.get("qty") is not None else o["pending"]))
    if o["type"] in reconcile.STOP_TYPES:
        params["trigger_price"] = "%.2f" % (a["trigger"] if a.get("trigger") is not None else o["trigger"])
    if o["type"] in ("LIMIT", "SL") and o.get("price"):
        params["price"] = "%.2f" % o["price"]
    kite.modify(a["order_id"], params)
    return "modified"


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
