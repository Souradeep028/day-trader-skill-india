"""A fill into the portfolio and the broker log, to the paisa.

apply_fill moves cash and shares in trader/portfolio.json (a short is a negative position; a sale relieves the
lots it closes, each in proportion), money_check holds the portfolio's cash and charges to the sum of the fills
since it opened, log_fill appends the fill record to trader/state/broker.json, and day_pnl adds up a day."""

import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import tradercore  # noqa: E402
from orderticket import _money, _p, _str_num  # noqa: E402
from store import TicketError, ist_iso, load_state, read_json, rec_day, write_json  # noqa: E402
from tradercore import order_charges  # noqa: E402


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
