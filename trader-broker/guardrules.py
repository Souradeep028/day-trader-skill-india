"""What the guardian does about one snapshot of the book, and the check each action passes before it is sent.

decide turns the book into actions: a stop for a position without one, the flat-by close, a target, the
unplanned max loss (the drawdown cut and the live ramp included). validate re-reads a FRESH snapshot and refuses
an action the book no longer needs (already flat, already protected, a stop on the wrong side of the price)."""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import check  # noqa: E402
import daylimits  # noqa: E402
import livegate  # noqa: E402
import reconcile  # noqa: E402
import riskbase  # noqa: E402
import ticket  # noqa: E402
import tradercore  # noqa: E402
from kitebook import TAG, closing_market, guard_tag, pending, tick_away, tick_for  # noqa: E402


MAX_REJECTS = 2                   # rejected guardian stops (or closes) on one symbol today before it changes course
MAX_FLAT_REJECTS = 5              # rejected flat-by closes on one symbol before it stops sending and only alerts
CENT = 0.005


# ---------------------------------------------------------------- decide: one snapshot -> actions

def unplanned_max_loss(cfg, state, forward, today):
    """The max loss a position the pack did not plan gets its stop at: what trader-risk would allow a live entry
    right now, after the drawdown cut and the live ramp (25 %, 50 %, 100 %). With the live lock closed, the first
    step of the ramp."""
    c = dict(check.DEFAULTS)
    c.update(check.inr_keys(cfg or {}))
    rates = c.get("charges")
    dd = tradercore.drawdown(tradercore.since_opened(state, c.get("account_opened")), check._f(c.get("budget")), rates)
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

def _validate_place(a, sym, q, ltp, closing, stop_cover, market_cover, all_cover):
    """A new order: only a whole number of shares on the closing side, within what is not already covered, a stop's
    trigger on the right side of the price."""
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


def _validate_cancel(a, o, q, closing, stop_cover):
    """A cancel: the flat-by's and the close's, an orphan of the pack's, or a closing order whose loss leaves the
    position covered; never the guardian's own market close."""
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


def _validate_modify(a, o, q, ltp, closing, stop_cover, all_cover):
    """A modify: only a closing order of an open position; a stop to market only at the flat-by; a quantity only cut,
    and never below cover; a stop only moved closer."""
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
        return _validate_place(a, sym, q, ltp, closing, stop_cover, market_cover, all_cover)
    o = next((x for x in orders if x["id"] == a["order_id"]), None)
    if not o or o not in live:
        return "order %s is no longer pending" % a["order_id"]
    if a["do"] == "cancel":
        return _validate_cancel(a, o, q, closing, stop_cover)
    if a["do"] == "modify":
        return _validate_modify(a, o, q, ltp, closing, stop_cover, all_cover)
    return "unknown action %r" % a["do"]
