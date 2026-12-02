"""The broker against the plan, and Kite's executed trades into the log.

kite_book and paper_book put Kite's positions and orders, or the paper legs, in one shape; reconcile says what does
not match the plan (a position without its stop, a stop for a position that is gone, a quantity off); sync_plan
and sync write the trades Kite executed that the log does not have yet, each a fill, the same way a recorded fill is."""

import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import tradercore  # noqa: E402
from fills import apply_fill  # noqa: E402
from orderticket import _p, _str_num, kite_call  # noqa: E402
from store import TicketError, atomic, ist_iso, load_state, rec_day, to_ist, write_json  # noqa: E402
from tradercore import as_float as _f, order_charges  # noqa: E402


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


def _todays_plan(state, today):
    """Today's approved entries, by symbol: what the stop, the size and the tag should be."""
    plan = {}          # today's approved entries: what the stop and the size should be
    for r in (state or {}).get("orders", []):
        if r.get("status") == "approved" and rec_day(r) == today and r.get("kind", "entry") == "entry":
            plan[str(r.get("symbol", "")).upper()] = {"side": r.get("side"), "stop": _f(r.get("stop")),
                                                     "qty": _f(r.get("qty")), "tag": "dts" + str(r.get("fingerprint", ""))[:8]}
    return plan


def _entry_checks(sym, q, p, tag, mine, live, targets, probs, warns):
    """An entry filled twice (a duplicate to close), or still working at the broker (not to place again)."""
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


def _orphan_checks(sym, p, live, probs):
    """A flat symbol with a stop (or the pack's own limit) still open: if it fills it opens a new position."""
    for o in live:
        if o["type"] in STOP_TYPES or (o["type"] == "LIMIT" and o["tag"].startswith("dts")
                                       and not (p and o["side"] == p.get("side"))):
            probs.append({"symbol": sym, "what": "orphan: %s %s %s %s is still open but %s is flat; if it "
                          "fills it opens a new %s position" % (o["type"], o["side"].upper(),
                                                                _str_num(o["pending"]), sym, sym,
                                                                "short" if o["side"] == "sell" else "long"),
                          "fix": "cancel_order %s (Needs approval)" % o["id"]})


def _stop_checks(sym, q, p, stops, closing_side, side_word, product, probs):
    """An open position's stops: none, too few or too many shares, or moved away from the plan's stop."""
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


def reconcile(pos, orders, state, today, now_ist_hhmm, flat_by="15:10", product=None):
    """Pure function. Returns {"ok": [...], "problems": [{"symbol", "what", "fix"}], "warnings": [...]}."""
    product = product or {}
    plan = _todays_plan(state, today)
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
            _entry_checks(sym, q, p, tag, mine, live, targets, probs, warns)
        if abs(q) < 1e-9:
            _orphan_checks(sym, p, live, probs)
            continue
        side_word = "long" if q > 0 else "short"
        _stop_checks(sym, q, p, stops, closing_side, side_word, product, probs)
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
