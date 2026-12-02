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
import datetime
import json
import os
import re
import sys
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
from tradercore import as_float as _f, fingerprint  # noqa: E402
from store import (  # noqa: E402
    TicketError, atomic, ist_iso, kind_of, latest, load_state,
    parse_now, read_json, rec_day, state_lock, status_of, to_ist,
    write_json)
from orderticket import (  # noqa: E402
    _money, _p, _str_num, is_bracket, max_loss,
    parse_yes, plain, render, ticket_json, tool_input)
from fills import apply_fill, day_pnl, log_fill  # noqa: E402
from journal import cmd_journal, cmd_tax  # noqa: E402
from reconcile import kite_book, paper_book, reconcile, sync  # noqa: E402

FRESH_MINUTES = 15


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
