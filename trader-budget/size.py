#!/usr/bin/env python3
"""Position sizing for trader-budget. Standard library only, no network.

Default mode: sizes ONE day trade from trader/plan.json (written by
trader-exit) to your budget and your max loss per trade, then writes one
bracket order (an intraday MIS entry on the NSE, a stop-loss and a target)
to trader/orders.json. It never places anything: trader-risk checks the
order and trader-broker turns it into Zerodha Kite orders once you say yes.

    python3 size.py                                  # trader/plan.json + trader/config.json
    python3 size.py --write                          # write trader/orders.json
    python3 size.py --limit                          # a limit order at the plan's entry
    python3 size.py --limit 1160.00 --write          # a limit order at 1160.00
    python3 size.py --now "2026-11-05 09:40" --json  # pin the clock (IST time)

How many shares. Whole shares only (NSE equity trades in lots of one).

    shares = the smallest of
      max loss       the most shares whose loss at the stop PLUS the round
                     trip's charges fits max_loss_per_trade_inr
      position cap   budget x max_position_pct / entry
      max order      max_order_inr / entry
      cash           (budget minus the cash buffer) x intraday_leverage / entry
                     (and no more than the cash in trader/portfolio.json, if you have one)

Charges are Zerodha's equity intraday rates on the NSE (zerodha.com/charges,
read 2026-11-08): brokerage 0.03% or 20 rupees an order, whichever is lower;
STT 0.025% on the sell; exchange 0.00307%; SEBI 10 rupees a crore; stamp duty
0.003% on the buy; GST 18% on brokerage, exchange and SEBI. Another broker's
rates go in "charges" in trader/config.json. intraday_leverage is 1 (no
borrowing) unless you set it and "allow_margin": true.

The entry it sizes at: a limit order's limit price; for a market order the
plan's entry, or the price in trader/prices.json if that is fresh (under 15
minutes old) and higher, because a price that ran up since the plan means a
bigger loss at the same stop. Zero shares (the stop is too far away for your
max loss) is a plain refusal: no order is written. So is a reward:risk under
min_reward_risk (the price ran toward the target since the plan), and so are
charges at the stop over max_charges_pct_of_risk (15) % of the risk on price:
with a stop that close, charges eat the trade. trader-timemachine's edge.py
found exactly that: across the Nifty 50, trades whose charges were over 15 %
of the risk lost about 0.2 R a trade more than the rest.

Weights mode (kept from v1, no longer the headline): split a budget across a
list of stocks by weight.

    python3 size.py --weights RELIANCE.NS=40,TCS.NS=30,INFY.NS=30 --budget 100000
    python3 size.py --targets my-weights.json --budget 5000 --write
    python3 size.py --weights ... --whole-shares --prices trader/prices.json

  1. cash buffer   budget x cash_buffer_pct stays in cash, never invested
  2. weights       renormalised to 100 over the stocks you keep (blocked
                   tickers are dropped first; --top N keeps the N biggest)
  3. cap           no stock gets more than max_position_pct of the budget;
                   anything over the cap is shared out to the others by
                   weight, again and again until nobody is over
  4. min order     a slice under min_order_inr is dropped and its weight
                   shared out, so you never place a ₹2 order
  5. rounding      whole rupees by default (--cents for paise); the rounding
                   rupee goes to the biggest position that is not capped
  6. whole shares  with --whole-shares or "fractional": false; needs prices

Money that cannot be invested is reported as "left idle", never hidden.
"""

import argparse
import datetime
import json
import math
import os
import sys
_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (_HERE, os.path.join(os.path.dirname(_HERE), "core")):  # the shared tables: core/tradercore.py
    if os.path.isfile(os.path.join(_p, "tradercore.py")) and _p not in sys.path:
        sys.path.append(_p)
import tradercore  # noqa: E402

# v2 defaults: the contract's config.example.json. Missing keys fall back to these.
DEFAULTS = {
    "budget": None,
    "cash_buffer_pct": 10,
    "max_position_pct": 75,
    "max_order_inr": 75000,
    "min_order_inr": 500,
    "max_loss_per_trade_inr": 500,
    "max_daily_loss_inr": 1500,
    "max_weekly_loss_inr": 3000,
    "max_monthly_loss_inr": 6000,
    "max_same_side_risk_inr": 1000,
    "drawdown_cut_pct": 5,
    "drawdown_size_factor": 0.5,
    "max_trades_per_day": 3,
    "max_orders_per_day": 10,
    "min_reward_risk": 1.0,
    "max_charges_pct_of_risk": 15,
    "require_stop": True,
    "no_entries_before": "09:30",
    "no_entries_after": "14:45",
    "flat_by": "15:10",
    "fractional": False,
    "broker": "zerodha",
    "exchange": "NSE",
    "product": "MIS",
    "paper": True,
    "blocked": [],
    "allow_options": False,
    "allow_margin": False,
    "allow_short": False,
    "intraday_leverage": 1,
    "stop_slippage_bp": 0,
    "charges": {},
}
CHARGES = tradercore.charges("zerodha")  # equity intraday on the NSE: core/brokers/zerodha.json
MAX_LEVERAGE = 5.0
EPS = 1e-9
FRESH_MINUTES = 15
SETUP_WORDS = {"orb": "opening-range breakout", "flag": "flag", "bounce": "oversold bounce"}


class SizeError(Exception):
    pass


# ---------------------------------------------------------------- time (India, IST)

# the time helpers: core/tradercore.py has the one copy
ist_offset, to_ist, ist_to_utc = tradercore.ist_offset, tradercore.to_ist, tradercore.ist_to_utc
parse_utc = tradercore.parse_utc


def parse_now(text):
    """ISO time -> naive UTC. A time without an offset is taken as IST time."""
    if not text:
        return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    t = text.strip().replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise SizeError("--now wants a time like \"2026-11-05 09:40\" (IST) or ...Z (UTC)")
    if dt.tzinfo is None:
        return ist_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def utc_iso(now_utc=None):
    now_utc = now_utc or datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    return now_utc.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- inputs

def read_json(path, what):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        raise SizeError("no %s at %s" % (what, path))
    except json.JSONDecodeError as e:
        raise SizeError("%s is not valid JSON: %s" % (path, e))


def inr_keys(cfg):
    """Old configs said max_order_usd and so on: read them as the _inr keys."""
    out = dict(cfg)
    for k, v in cfg.items():
        if isinstance(k, str) and k.endswith("_usd"):
            out.setdefault(k[:-4] + "_inr", v)
            del out[k]
    return out


def load_config(path):
    cfg = dict(DEFAULTS)
    if path and os.path.exists(path):
        cfg.update(inr_keys(read_json(path, "config")))
    return cfg


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def parse_weights(data):
    """Accept a weights file, a {ticker: weight} dict or a list of rows.

    Returns [{"ticker", "name", "weight"}] with weight as a float."""
    if isinstance(data, dict) and "weights" in data:
        data = data["weights"]
    rows = []
    if isinstance(data, dict):
        for t, w in data.items():
            rows.append({"ticker": t, "name": "", "weight": w})
    elif isinstance(data, list):
        for i, r in enumerate(data):
            if not isinstance(r, dict):
                raise SizeError("weights[%d] is not an object" % i)
            t = r.get("ticker") or r.get("symbol")
            w = r.get("weight", r.get("weight_pct", r.get("pct")))
            if not t or w is None:
                raise SizeError("weights[%d] needs a ticker and a weight" % i)
            rows.append({"ticker": t, "name": r.get("name", ""), "weight": w})
    else:
        raise SizeError("weights must be a list or an object")
    out = []
    for r in rows:
        try:
            w = float(r["weight"])
        except (TypeError, ValueError):
            raise SizeError("weight for %s is not a number: %r" % (r["ticker"], r["weight"]))
        out.append({"ticker": str(r["ticker"]).strip().upper(), "name": r["name"] or "", "weight": w})
    return out


def weights_from_arg(text):
    """AAPL=22.04,AXP=17.14 -> {ticker: weight}"""
    out = {}
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise SizeError("--weights wants TICKER=WEIGHT pairs, got %r" % part)
        t, w = part.split("=", 1)
        out[t.strip().upper()] = w.strip()
    return out


def load_prices(path):
    if not path:
        return {}
    data = read_json(path, "prices")
    prices = data.get("prices", data) if isinstance(data, dict) else {}
    out = {}
    for t, p in prices.items():
        try:
            out[str(t).upper()] = float(p)
        except (TypeError, ValueError):
            continue
    return out


def price_time(doc, sym):
    """When this symbol's price is from: the quote's own time (detail[sym].time), else when it
    was fetched (detail[sym].fetched), else the file's as_of."""
    det = ((doc or {}).get("detail") or {}).get(sym) or {}
    for key in ("time", "fetched"):
        t = parse_utc(det.get(key))
        if t:
            return t
    return parse_utc((doc or {}).get("as_of"))


def fresh_price(doc, sym, now_utc, minutes=FRESH_MINUTES):
    """(price, fetched_utc, fresh) for sym from a prices.json doc, or (None, None, False)."""
    if not isinstance(doc, dict):
        return None, None, False
    p = _f((doc.get("prices") or {}).get(sym))
    if p is None or p <= 0:
        return None, None, False
    t = price_time(doc, sym)
    if t is None:
        return p, None, False
    age = (now_utc - t).total_seconds()
    return p, t, -60 <= age <= minutes * 60


# ---------------------------------------------------------------- money helpers

def order_charges(side, value, rates=None):
    """Charges on one executed intraday order of this value (rupees), each to the paisa: core/tradercore.py's
    order_charges, the one copy, on this module's CHARGES (core/brokers/zerodha.json)."""
    r = dict(CHARGES)
    r.update(rates or {})
    return tradercore.order_charges(side, value, r)


def round_trip(qty, buy_price, sell_price, rates=None):
    """Charges for buying qty at buy_price and selling them at sell_price."""
    return round(order_charges("buy", qty * buy_price, rates)["total"]
                 + order_charges("sell", qty * sell_price, rates)["total"], 2)


def round_cent(x):
    """Round a price to the cent (half up)."""
    return math.floor(float(x) * 100 + 0.5 + EPS) / 100.0


def shares_for(usd, per_share):
    """Whole shares that fit in usd at per_share, in exact integer cents."""
    u, p = int(round(float(usd) * 100)), int(round(float(per_share) * 100))
    if p <= 0 or u <= 0:
        return 0
    return u // p


def _price(x):
    """1149.8 -> "1149.80": prices are kept as strings in orders.json."""
    return "%.2f" % round_cent(x)


def _num(x):
    """1250 -> "1250", 1118.13 -> "1118.13" (kept as strings in orders.json)."""
    x = round(float(x), 2)
    if abs(x - round(x)) < 0.005:
        return str(int(round(x)))
    return "%.2f" % x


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


def money(x):
    x = float(x)
    if abs(x - round(x)) < 0.005:
        return "₹" + indian_commas("{:.0f}".format(round(x)))
    return "₹" + indian_commas("{:.2f}".format(x))


# ---------------------------------------------------------------- plan mode (the default)

def drawdown(state, start_equity, rates=None):
    """(peak, equity, percent under the peak) from every round trip closed so far, in order, after charges,
    starting from start_equity (the budget). Each day's fills per symbol are paired back to flat."""
    if not start_equity:
        return None
    per, eq = {}, float(start_equity)
    peak = eq
    rows = sorted((r for r in (state or {}).get("orders", []) if r.get("status") == "filled"),
                  key=lambda r: (str(r.get("date") or str(r.get("at", ""))[:10]), str(r.get("at", ""))))
    for r in rows:
        key = (str(r.get("date") or str(r.get("at", ""))[:10]), str(r.get("symbol", "")).upper())
        x = per.setdefault(key, {"pos": 0.0, "cash": 0.0})
        q, px, side = _f(r.get("qty")) or 0, _f(r.get("price")) or 0, r.get("side")
        x["cash"] += (-1 if side == "buy" else 1) * q * px - order_charges(side, q * px, rates)["total"]
        x["pos"] += q if side == "buy" else -q
        if abs(x["pos"]) < 1e-9:
            eq += x["cash"]
            peak = max(peak, eq)
            per[key] = {"pos": 0.0, "cash": 0.0}
    return round(peak, 2), round(eq, 2), round(100.0 * (peak - eq) / peak, 2) if peak > 0 else 0.0


def max_loss_now(c, dd):
    """The max loss per trade after the drawdown rule: drawdown_size_factor (0.5) of it while the account is
    drawdown_cut_pct (5) % or more under its peak. Returns (max loss, the note, or None)."""
    base = _f(c.get("max_loss_per_trade_inr"))
    cut, factor = _f(c.get("drawdown_cut_pct")), _f(c.get("drawdown_size_factor"))
    if base and cut and factor and dd and dd[2] >= cut - 1e-9:
        return round(base * factor, 2), ("the account is %.1f%% under its peak (%s, now %s), at or past your %s%% "
                                         "drawdown_cut_pct: the max loss per trade is cut to %s until it is back "
                                         "within %s%%" % (dd[2], money(dd[0]), money(dd[1]), _num(cut),
                                                          money(round(base * factor, 2)), _num(cut)))
    return base, None


def live_rules(c, forward, state, today):
    """trader-risk's live lock and ramp, so the size it proposes is one the risk check passes. Returns
    (refusal or None, the ramp's size factor, a note or None). Paper is always open."""
    if c.get("paper", True):
        return None, 1.0, None
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(os.path.dirname(here), "trader-risk")
    if path not in sys.path:
        sys.path.insert(0, path)
    try:
        import check as risk
    except ImportError:
        return None, 1.0, "trader-risk is not next to trader-budget: the live lock is checked there"
    day = today or to_ist(parse_now(None)).date().isoformat()
    ok, why = risk.live_gate(forward, day)
    if not ok:
        return ("live trading is locked: %s. Paper trade (\"paper\": true) until it passes. No order." % why), 0.0, None
    ramp = risk.live_ramp(forward, state, day, c.get("charges"))
    if ramp["stop"]:
        return "live trading stopped: %s. Back to paper. No order." % ramp["stop"], 0.0, None
    if ramp["factor"] < 1:
        return None, ramp["factor"], ("live ramp: %d live trades since the forward test passed, so %d %% of the max "
                                      "loss per trade" % (ramp["trades"], int(ramp["factor"] * 100)))
    return None, 1.0, None


def size_trade(plan, cfg, budget=None, limit=None, price=None, cash=None, today=None, state=None, forward=None):
    """Pure function: one plan + your rules -> the sizing (a dict). qty may be 0.

    limit  the limit price for a limit order (None = market)
    price  a FRESH latest price; a market order is sized at the higher of it and the plan's entry
    cash   the cash in trader/portfolio.json, if there is one
    today  IST date (YYYY-MM-DD); a plan for another day is refused
    state  trader-broker's log (trader/state/broker.json): its closed trades drive the drawdown rule
    forward trader-broker's forward test (trader/forward.json): on a live account it unlocks trading and
           sets the ramp

    The steps: _the_plan (what is traded, checked), _the_prices (the entry it is sized at, the stop and the
    target, in whole paise), _the_cash (the budget less the buffer, or the cash if less), _leverage, _the_limits
    (max loss, position cap, max order, cash: the fewest shares wins), _the_outcome and _refusal."""
    c = dict(DEFAULTS)
    c.update(inr_keys(cfg or {}))
    sym, side, long, entry_plan, stop, target = _the_plan(plan, c, today)
    budget = float(budget if budget is not None else (c.get("budget") or 0))
    if budget <= 0:
        raise SizeError("no budget: pass --budget or set \"budget\" in trader/config.json")
    buf_pct = float(c.get("cash_buffer_pct") or 0)
    if not 0 <= buf_pct < 100:
        raise SizeError("cash_buffer_pct must be between 0 and 100")
    p = _the_prices(entry_plan, stop, target, long, limit, price, c)
    p.update(c=c, sym=sym, long=long, rates=c.get("charges") or {}, budget=budget)
    cash_buffer, available, cash_note = _the_cash(budget, buf_pct, cash)
    lev = _leverage(c)
    limits, max_loss, dd, dd_note, live_refusal = _the_limits(p, available, cash_note, lev, state, forward, today)
    qty = max(0, min(l["shares"] for l in limits))
    bound = [l["name"] for l in limits if l["shares"] == qty]
    for l in limits:
        l["binds"] = l["name"] == bound[0]
    o = _the_outcome(p, qty)
    refusal = live_refusal or _refusal(p, qty, bound[0], limits, max_loss, o)
    return {
        "symbol": sym, "side": side, "setup": plan.get("setup", ""), "date": plan.get("date"),
        "entry_time": plan.get("entry_time", ""), "entry_plan": round_cent(entry_plan),
        "entry": p["ref"], "entry_from": p["ref_from"], "stop": p["stop"], "target": p["target"],
        "risk_per_share": p["risk"], "reward_risk": round(p["reward_c"] / float(p["risk_c"]), 2),
        "stop_slippage_bp": p["slip_bp"], "stop_fill": p["stop_fill"], "loss_per_share": p["loss_c"] / 100.0,
        "stop_label": plan.get("stop_label", ""), "target_label": plan.get("target_label", ""),
        "budget": budget, "cash_buffer_pct": buf_pct, "cash_buffer": cash_buffer, "cash_available": available,
        "max_loss_per_trade_inr": max_loss, "limits": limits, "qty": qty, "bound_by": bound[0],
        "cost": o["cost"], "loss_at_stop": o["loss_price"], "charges_at_stop": o["charges_stop"],
        "max_loss": o["loss"], "charges_at_target": o["charges_target"], "gain_at_target": o["gain"],
        "reward_risk_net": o["net_rr"], "charges_pct_of_risk": o["cost_pct"], "leverage": lev, "drawdown": dd,
        "drawdown_note": dd_note, "exchange": str(c.get("exchange") or "NSE").upper(),
        "product": str(c.get("product") or "MIS").upper(),
        "flat_by": plan.get("flat_by") or c.get("flat_by"),
        "order_type": "limit" if limit is not None else "market", "refusal": refusal,
    }


def _the_plan(plan, c, today):
    """(symbol, side, long, entry, stop, target) from the plan, or SizeError: a side the account cannot take
    (a short with shorting off, or not intraday), another day's plan, a price missing, a blocked stock."""
    if not isinstance(plan, dict):
        raise SizeError("the plan is not a JSON object")
    sym = str(plan.get("symbol") or "").strip().upper()
    if not sym:
        raise SizeError("the plan has no symbol (run trader-exit)")
    side = str(plan.get("side") or "buy").strip().lower()
    side = {"long": "buy", "short": "sell"}.get(side, side)
    if side not in ("buy", "sell"):
        raise SizeError("the plan's side is %r: buy or sell" % side)
    long = side == "buy"
    if not long:
        if not c.get("allow_short"):
            raise SizeError("this plan is a short sale and short selling is off: set \"allow_short\": true in "
                            "trader/config.json to size intraday (MIS) shorts")
        if str(c.get("product") or "MIS").upper() != "MIS":
            raise SizeError("a short sale on the NSE cash market must be intraday (MIS): a delivery (CNC) short "
                            "cannot be held overnight. Set \"product\": \"MIS\"")
    if today and plan.get("date") and str(plan["date"]) != today:
        raise SizeError("the plan is for %s and today is %s in India: make a new plan with trader-exit"
                        % (plan["date"], today))
    entry_plan, stop, target = _f(plan.get("entry")), _f(plan.get("stop")), _f(plan.get("target"))
    for name, v in (("entry", entry_plan), ("stop", stop), ("target", target)):
        if v is None or v <= 0:
            raise SizeError("the plan needs a positive %s (run trader-exit); a bracket order needs entry, "
                            "stop and target" % name)
    blocked = {str(b).upper() for b in (c.get("blocked") or [])}
    if sym in blocked:
        raise SizeError("%s is on your blocked list" % sym)
    return sym, side, long, entry_plan, stop, target


def _the_prices(entry_plan, stop, target, long, limit, price, c):
    """The entry sized at (the limit; else a fresh price worse than the plan's entry; else the plan's), the stop
    and the target to the paisa, checked to be on the right sides, and the risk, reward and loss a share in
    whole paise (the loss with the stop's slippage: an SL-M fills past its trigger)."""
    if limit is not None:
        ref, ref_from = round_cent(limit), "limit"
    elif price is not None and ((round_cent(price) > round_cent(entry_plan)) if long
                                else (round_cent(price) < round_cent(entry_plan))):
        ref, ref_from = round_cent(price), "price"
    else:
        ref, ref_from = round_cent(entry_plan), "plan"
    stop, target = round_cent(stop), round_cent(target)
    if long and stop >= ref:
        raise SizeError("the stop %s is not below the entry %s; a long trade needs its stop underneath"
                        % (_price(stop), _price(ref)))
    if not long and stop <= ref:
        raise SizeError("the stop %s is not above the entry %s; a short needs its stop overhead"
                        % (_price(stop), _price(ref)))
    if (target <= ref) if long else (target >= ref):
        raise SizeError("the target %s is not %s the entry %s: the move has already happened. "
                        "Skip it or make a new plan with trader-exit"
                        % (_price(target), "above" if long else "below", _price(ref)))
    slip_bp = _f(c.get("stop_slippage_bp")) or 0.0
    if slip_bp < 0:
        raise SizeError("stop_slippage_bp must be 0 or more")
    risk_c = int(round(abs(ref - stop) * 100))
    stop_fill = tradercore.slipped_stop(stop, long, slip_bp)       # where the SL-M is assumed to fill
    return {"ref": ref, "ref_from": ref_from, "stop": stop, "target": target, "slip_bp": slip_bp,
            "risk_c": risk_c, "risk": risk_c / 100.0, "reward_c": int(round(abs(target - ref) * 100)),
            "stop_fill": stop_fill,
            "loss_c": int(round(abs(ref - stop_fill) * 100))}      # the risk a share the max loss is sized on


def _rt(p, q, out):
    """The round trip's charges: a buy at the entry and a sale at out, or the reverse for a short."""
    return round_trip(q, p["ref"], out, p["rates"]) if p["long"] else round_trip(q, out, p["ref"], p["rates"])


def _the_cash(budget, buf_pct, cash):
    """(the buffer kept back, the cash a trade may use, how that was worked out): the budget less the buffer,
    or the portfolio's cash less the buffer when that is less."""
    cash_buffer = round(budget * buf_pct / 100.0, 2)
    available = budget - cash_buffer
    cash_note = "budget %s minus the %s cash buffer" % (money(budget), money(cash_buffer))
    if cash is not None and cash - cash_buffer < available - 0.005:
        available = cash - cash_buffer
        cash_note = "cash %s in trader/portfolio.json minus the %s buffer" % (money(cash), money(cash_buffer))
    return cash_buffer, max(round(available, 2), 0.0), cash_note


def _leverage(c):
    lev = _f(c.get("intraday_leverage")) or 1.0
    if lev < 1:
        raise SizeError("intraday_leverage must be 1 or more (1 = no borrowing)")
    if lev > 1 and not c.get("allow_margin"):
        raise SizeError("intraday_leverage %s borrows money: set \"allow_margin\": true to use it, or set it to 1"
                        % _num(lev))
    if lev > MAX_LEVERAGE:
        raise SizeError("intraday_leverage %s is over %s, the most an NSE intraday position gets under SEBI's "
                        "margin rules" % (_num(lev), _num(MAX_LEVERAGE)))
    return lev


def _the_limits(p, available, cash_note, lev, state, forward, today):
    """Each limit on the share count (max loss with its charges, the position cap, the max order, the cash),
    and the max loss as the drawdown rule and a live account's ramp set it. Returns (limits, max loss,
    drawdown, its note, a live account's refusal)."""
    c, budget, ref, loss_c = p["c"], p["budget"], p["ref"], p["loss_c"]
    limits = []
    dd = drawdown(state, budget, p["rates"]) if state else None
    max_loss, dd_note = max_loss_now(c, dd)
    live_refusal, ramp_factor, ramp_note = live_rules(c, forward, state, today)
    if ramp_factor < 1 and max_loss:
        max_loss = round(min(max_loss, (_f(c.get("max_loss_per_trade_inr")) or 0) * ramp_factor), 2)
    if ramp_note:
        dd_note = (dd_note + "; " if dd_note else "") + ramp_note
    if max_loss:
        n = shares_for(max_loss, loss_c / 100.0)
        while n > 0 and n * loss_c / 100.0 + _rt(p, n, p["stop_fill"]) > max_loss + 0.005:
            n -= 1
        slip = (", the stop filling %s bp past %s" % (_num(p["slip_bp"]), _price(p["stop"]))) if p["slip_bp"] else ""
        limits.append({"name": "max loss", "usd": max_loss, "per": loss_c / 100.0, "shares": n,
                       "how": "%s max loss / (%s risk a share%s + charges)"
                              % (money(max_loss), _price(loss_c / 100.0), slip)})
    cap_pct = _f(c.get("max_position_pct"))
    if cap_pct:
        cap = round(budget * cap_pct / 100.0, 2)
        limits.append({"name": "position cap", "usd": cap, "per": ref, "shares": shares_for(cap, ref),
                       "how": "%s%% of %s = %s / %s" % (_num(cap_pct), money(budget), money(cap), _price(ref))})
    max_order = _f(c.get("max_order_inr"))
    if max_order:
        limits.append({"name": "max order", "usd": max_order, "per": ref, "shares": shares_for(max_order, ref),
                       "how": "%s / %s" % (money(max_order), _price(ref))})
    buying = round(available * lev, 2)
    limits.append({"name": "cash", "usd": buying, "per": ref, "shares": shares_for(buying, ref),
                   "how": "%s = %s%s / %s" % (cash_note, money(available),
                                               (" x %s leverage" % _num(lev)) if lev > 1 else "", _price(ref))})
    return limits, max_loss, dd, dd_note, live_refusal


def _the_outcome(p, qty):
    """qty shares' cost, loss at the stop (price and charges), gain at the target after charges, the net
    reward:risk and the charges as a share of the price risk."""
    charges_stop = _rt(p, qty, p["stop_fill"]) if qty else 0.0
    charges_target = _rt(p, qty, p["target"]) if qty else 0.0
    loss_price = round(qty * p["loss_c"] / 100.0, 2)
    loss = round(loss_price + charges_stop, 2)
    gain = round(qty * p["reward_c"] / 100.0 - charges_target, 2)
    return {"cost": round(qty * p["ref"], 2), "loss_price": loss_price, "charges_stop": charges_stop,
            "charges_target": charges_target, "loss": loss, "gain": gain,
            "net_rr": round(gain / loss, 2) if loss > 0 else 0.0,
            "cost_pct": round(100.0 * charges_stop / loss_price, 1) if loss_price > 0 else 0.0}


def _refusal(p, qty, bound, limits, max_loss, o):
    """Why no order, or None: not one share fits a limit, the net reward:risk is under the minimum, charges eat
    too much of the risk, or the order is under the minimum size."""
    c, sym, ref, stop, risk = p["c"], p["sym"], p["ref"], p["stop"], p["risk"]
    cost_cap = _f(c.get("max_charges_pct_of_risk"))
    if qty == 0:
        if bound == "max loss":
            return ("one share risks %s (%s), more than your %s max loss per trade. "
                    "No order. Skip this trade, or plan a closer stop with trader-exit."
                    % (money(risk), ("entry %s minus stop %s" % (_price(ref), _price(stop))) if p["long"] else
                       ("stop %s minus entry %s" % (_price(stop), _price(ref))), money(max_loss)))
        return ("one share of %s costs %s, more than your %s limit (%s). No order."
                % (sym, money(ref), bound, limits[[l["name"] for l in limits].index(bound)]["how"]))
    if _f(c.get("min_reward_risk")) and o["net_rr"] < _f(c["min_reward_risk"]) - EPS:
        return ("reward:risk after charges is %.2f (win %s at the target, lose %s at the stop) under your "
                "minimum %s, so trader-risk would block it. No order. Skip it, or make a new plan with "
                "trader-exit." % (o["net_rr"], money(o["gain"]), money(o["loss"]), _num(c["min_reward_risk"])))
    if cost_cap and o["cost_pct"] > cost_cap + EPS:
        return ("charges at the stop are %s, %.1f%% of the %s you risk on price, over your %s%% limit "
                "(max_charges_pct_of_risk): with a stop this close (%s a share, %.2f%% of the price) charges eat "
                "the trade. No order. Plan a wider stop with trader-exit (about %s a share or more, like the "
                "range low) or skip it." % (money(o["charges_stop"]), o["cost_pct"], money(o["loss_price"]),
                                             _num(cost_cap), _price(risk), 100.0 * risk / ref,
                                             _price(math.ceil(risk * o["cost_pct"] / cost_cap * 100) / 100.0)))
    if o["cost"] < float(c.get("min_order_inr") or 0) - 0.005:
        return ("%d share%s of %s is %s, under your %s minimum order. No order."
                % (qty, "" if qty == 1 else "s", sym, money(o["cost"]), money(c["min_order_inr"])))
    return None


def setup_words(s):
    if s.get("side") == "sell" and s.get("setup") == "orb":
        return "opening-range breakdown"
    return SETUP_WORDS.get(s.get("setup"), s.get("setup") or "day trade")


def bracket_order(s):
    """The one proposed order (trader-broker turns it into calls to the Kite connector's orders tool) plus why and plan."""
    if s["refusal"] or s["qty"] <= 0:
        return None
    o = {"symbol": s["symbol"], "exchange": s["exchange"], "product": s["product"], "side": s.get("side", "buy"),
         "qty": str(int(s["qty"])), "type": s["order_type"], "time_in_force": "day"}
    if s["order_type"] == "limit":
        o["limit_price"] = _price(s["entry"])
    setup = setup_words(s)
    why = ("%s on %s: %d shares, bound by your %s (%d x %s = %s at the stop + %s charges = %s)"
           % (setup, s["symbol"], s["qty"], {"max loss": "%s max loss per trade" % money(s["max_loss_per_trade_inr"] or 0),
                                             "position cap": "position cap", "max order": "max order",
                                             "cash": "cash after the buffer"}[s["bound_by"]],
              s["qty"], _price(s.get("loss_per_share", s["risk_per_share"])), money(s["loss_at_stop"]),
              money(s["charges_at_stop"]),
              money(s["max_loss"])))
    o.update({
        "order_class": "bracket",
        "take_profit_limit_price": _price(s["target"]),
        "stop_loss_stop_price": _price(s["stop"]),
        "why": why,
        "plan": {"entry": s["entry"], "stop": s["stop"], "target": s["target"],
                 "risk_per_share": s["risk_per_share"], "max_loss": s["max_loss"],
                 "charges_at_stop": s["charges_at_stop"], "charges_at_target": s["charges_at_target"],
                 "gain_at_target": s["gain_at_target"], "setup": s["setup"],
                 "entry_time": s["entry_time"], "flat_by": s["flat_by"]},
    })
    return o


def plan_report(s, order, notes=()):
    lines = []
    setup = setup_words(s)
    short_ = s.get("side") == "sell"
    lines.append("%s %s, %s, entry %s%s" % (s["symbol"], "SHORT (sell first, buy back by the flat-by)" if short_
                                            else "buy", setup, _price(s["entry_plan"]),
                                            (" at " + s["entry_time"]) if s["entry_time"] else ""))
    lines.append("Stop %s%s. Target %s%s." % (_price(s["stop"]), (": " + s["stop_label"]) if s["stop_label"] else "",
                                             _price(s["target"]),
                                             (": " + s["target_label"]) if s["target_label"] else ""))
    for n in notes:
        lines.append(n)
    if s.get("drawdown_note"):
        lines.append(("Drawdown: " if "under its peak" in s["drawdown_note"] else "Size: ") + s["drawdown_note"] + ".")
    src = {"plan": "the plan's entry", "price": "the latest price, %s the plan's entry" % ("below" if short_ else "above"),
           "limit": "your limit price"}[s["entry_from"]]
    lines.append("Sized at %s (%s). Risk %s a share (%s). Reward:risk %.2f on price."
                 % (_price(s["entry"]), src, _price(s["risk_per_share"]),
                    ("stop %s minus entry %s" % (_price(s["stop"]), _price(s["entry"]))) if short_ else
                    ("entry %s minus stop %s" % (_price(s["entry"]), _price(s["stop"]))), s["reward_risk"]))
    lines.append("")
    lines.append("Limits (whole shares; the smallest one wins):")
    for l in s["limits"]:
        lines.append("  %-13s %-58s %3d shares%s" % (l["name"], l["how"], l["shares"],
                                                      "  <- binds" if l["binds"] else ""))
    lines.append("")
    if order is None:
        lines.append("No order: " + s["refusal"])
        lines.append("Education and tooling, not financial advice.")
        return "\n".join(lines)
    lines.append("Size: %d shares of %s = %s at %s%s."
                 % (s["qty"], s["symbol"], money(s["cost"]), _price(s["entry"]),
                    (", %s of it borrowed (%sx intraday leverage)" % (money(s["cost"] - s["cost"] / s["leverage"]),
                                                                    _num(s["leverage"])))
                    if s["leverage"] > 1 and s["cost"] > s["cash_available"] else ""))
    lines.append("At the stop:   lose %d x %s = %s, plus %s charges = %s (charges %.1f%% of the risk)."
                 % (s["qty"], _price(s.get("loss_per_share", s["risk_per_share"])), money(s["loss_at_stop"]),
                    money(s["charges_at_stop"]),
                    money(s["max_loss"]), s["charges_pct_of_risk"]))
    lines.append("At the target: win %s after %s charges. Reward:risk after charges %.2f."
                 % (money(s["gain_at_target"]), money(s["charges_at_target"]), s["reward_risk_net"]))
    lines.append("A stop is an order, not a promise: in a fast market it can fill %s %s."
                 % ("above" if short_ else "below", _price(s["stop"])))
    lines.append("")
    lines.append("Proposed bracket (nothing has been placed):")
    how = "limit %s" % order["limit_price"] if order["type"] == "limit" else "market"
    lines.append("  %s %s %s on the %s, %s, %s (intraday), stop-loss %s, target %s"
                 % ("sell short" if short_ else "buy", order["qty"], order["symbol"], order["exchange"], how,
                    order["product"],
                    order["stop_loss_stop_price"], order["take_profit_limit_price"]))
    if s["flat_by"]:
        lines.append("Flat by %s IST: anything still open then gets closed (trader-alerts rings, "
                     "trader-broker flatten)." % s["flat_by"])
    lines.append("")
    lines.append("Next: trader-risk checks it, then trader-broker asks you yes or no.")
    lines.append("Education and tooling, not financial advice.")
    return "\n".join(lines)


# ---------------------------------------------------------------- weights mode (v1)

def normalise(rows, blocked=(), top=None):
    """Drop blocked and non-positive weights, keep the top N, renormalise to 100."""
    blocked = {str(b).upper() for b in (blocked or [])}
    dropped, keep, seen = [], [], set()
    for r in rows:
        if r["ticker"] in seen:
            raise SizeError("%s is listed twice in the weights" % r["ticker"])
        seen.add(r["ticker"])
        if r["ticker"] in blocked:
            dropped.append({"ticker": r["ticker"], "reason": "on your blocked list"})
        elif r["weight"] <= 0:
            dropped.append({"ticker": r["ticker"], "reason": "weight is zero or negative"})
        else:
            keep.append(dict(r))
    keep.sort(key=lambda r: -r["weight"])
    if top:
        for r in keep[top:]:
            dropped.append({"ticker": r["ticker"], "reason": "outside the top %d" % top})
        keep = keep[:top]
    total = sum(r["weight"] for r in keep)
    for r in keep:
        r["source_weight"] = r["weight"]
        r["weight"] = 100.0 * r["weight"] / total if total else 0.0
    return keep, dropped


def allocate(rows, investable, cap):
    """Exact (unrounded) dollars per ticker with the cap enforced.

    Proportional to weight; any stock over the cap is pinned at the cap and
    the rest of the money is shared over the others, repeated until no stock
    is over. Returns ({ticker: dollars}, set of capped tickers)."""
    alloc, capped = {}, set()
    active = [r for r in rows]
    money_left = investable
    while active:
        wsum = sum(r["weight"] for r in active)
        trial = {r["ticker"]: money_left * r["weight"] / wsum for r in active}
        over = [r for r in active if trial[r["ticker"]] > cap + EPS]
        if not over:
            alloc.update(trial)
            break
        for r in over:
            alloc[r["ticker"]] = cap
            capped.add(r["ticker"])
            money_left -= cap
        active = [r for r in active if r["ticker"] not in capped]
        if money_left <= EPS:
            for r in active:
                alloc[r["ticker"]] = 0.0
            break
    return alloc, capped


def round_to_unit(exact, capped, order, cap, unit):
    """Round to whole dollars (unit 1) or cents (unit 0.01) and keep the total.

    The total placed is the exact total rounded DOWN to the unit, so it never
    spends money you do not have. Each slice is rounded to the nearest unit,
    then the difference (usually one unit) goes to the biggest stock that is
    not capped, then the next, never pushing anyone over the cap."""
    def units(x):
        return int(math.floor(x / unit + EPS))

    cap_u = units(cap)
    total_u = units(sum(exact.values()))
    out = {}
    for t, v in exact.items():
        out[t] = cap_u if t in capped else int(math.floor(v / unit + 0.5 + EPS))
    diff = total_u - sum(out.values())
    takers = [t for t in order if t not in capped]
    guard = 0
    while diff != 0 and takers and guard < 100000:
        moved = False
        for t in takers:
            if diff == 0:
                break
            if diff > 0 and out[t] + 1 <= cap_u:
                out[t] += 1
                diff -= 1
                moved = True
            elif diff < 0 and out[t] > 0:
                out[t] -= 1
                diff += 1
                moved = True
        if not moved:
            break
        guard += 1
    return {t: round(u * unit, 2) for t, u in out.items()}


def whole_shares(dollars, prices, order, cap, cash):
    """Whole shares: floor each slice, then buy one more share at a time for the
    stock furthest below its slice while cash lasts and the cap holds."""
    shares = {}
    for t in order:
        shares[t] = int(math.floor(dollars[t] / prices[t] + EPS)) if dollars[t] > 0 else 0
    spent = sum(shares[t] * prices[t] for t in order)
    left = cash - spent
    while True:
        best, gap = None, None
        for t in order:
            p = prices[t]
            if p > left + EPS or (shares[t] + 1) * p > cap + EPS:
                continue
            g = dollars[t] - shares[t] * p
            if best is None or g > gap + EPS:
                best, gap = t, g
        if best is None:
            break
        shares[best] += 1
        left -= prices[best]
    return shares


def size(rows, cfg, budget=None, prices=None, whole=None, cents=False, top=None):
    """Weights mode. Pure function: weights + rules -> the full sizing result (a dict)."""
    cfg = inr_keys(cfg or {})
    budget = float(budget if budget is not None else (cfg.get("budget") or 0))
    if budget <= 0:
        raise SizeError("no budget: pass --budget or set \"budget\" in trader/config.json")
    buf_pct = float(cfg.get("cash_buffer_pct", 10))
    cap_pct = float(cfg.get("max_position_pct", 25))
    min_order = float(cfg.get("min_order_inr", 5) or 0)
    if not 0 <= buf_pct < 100:
        raise SizeError("cash_buffer_pct must be between 0 and 100")
    if not 0 < cap_pct <= 100:
        raise SizeError("max_position_pct must be above 0 and at most 100")
    if whole is None:
        whole = not cfg.get("fractional", True)
    prices = prices or {}

    keep, dropped = normalise(rows, cfg.get("blocked"), top)
    if not keep:
        raise SizeError("nothing to size: no weights left after the blocked list")

    cash_buffer = round(budget * buf_pct / 100.0, 2)
    investable = round(budget - cash_buffer, 2)
    cap = round(budget * cap_pct / 100.0, 2)
    unit = 0.01 if (cents or whole) else 1.0

    if whole:
        missing = [r["ticker"] for r in keep if not prices.get(r["ticker"])]
        if missing:
            raise SizeError("whole shares need a price for: %s (add them to trader/prices.json, "
                            "e.g. with trader-alerts: alerts.py quote %s --write)"
                            % (", ".join(missing), " ".join(missing)))

    while True:
        live = [dict(r) for r in keep]
        tot = sum(r["source_weight"] for r in live)
        for r in live:
            r["weight"] = 100.0 * r["source_weight"] / tot
        exact, capped = allocate(live, investable, cap)
        order = [r["ticker"] for r in sorted(live, key=lambda r: -exact[r["ticker"]])]
        dollars = round_to_unit(exact, capped, order, cap, unit)
        shares = None
        if whole:
            shares = whole_shares(dollars, prices, order, cap, sum(dollars.values()))
            dollars = {t: round(shares[t] * prices[t], 2) for t in order}
        small = [r for r in live if dollars[r["ticker"]] < min_order - EPS]
        if not small:
            break
        worst = min(small, key=lambda r: (r["source_weight"], r["ticker"]))
        if whole and shares is not None and shares[worst["ticker"]] == 0 and prices.get(worst["ticker"], 0) > 0:
            reason = ("one share costs ₹%s, more than its slice; it cannot be bought in whole shares"
                      % _num(prices[worst["ticker"]]))
        else:
            reason = "its slice (₹%s) is under your ₹%s minimum order" % (
                _num(dollars[worst["ticker"]]), _num(min_order))
        dropped.append({"ticker": worst["ticker"], "reason": reason})
        keep = [r for r in keep if r["ticker"] != worst["ticker"]]
        if not keep:
            raise SizeError("every slice is under your minimum order; raise the budget or hold fewer stocks")

    positions = []
    for r in sorted(live, key=lambda r: -r["weight"]):
        t = r["ticker"]
        p = {"ticker": t, "name": r["name"], "weight": round(r["weight"], 2),
             "source_weight": r["source_weight"], "dollars": dollars[t],
             "capped": t in capped}
        if prices.get(t):
            p["price"] = prices[t]
            p["shares"] = shares[t] if whole else round(dollars[t] / prices[t], 4)
        positions.append(p)
    invested = round(sum(p["dollars"] for p in positions), 2)
    return {
        "budget": budget, "cash_buffer_pct": buf_pct, "cash_buffer": cash_buffer,
        "investable": investable, "max_position_pct": cap_pct, "cap": cap,
        "min_order_inr": min_order, "whole_shares": bool(whole),
        "positions": positions, "invested": invested,
        "idle": round(investable - invested, 2), "dropped": dropped,
    }


def orders_from(result, source=""):
    """Weights mode: proposed buy orders, one per position, in place_stock_order shape."""
    out = []
    for p in result["positions"]:
        if p["dollars"] <= 0:
            continue
        why = "%.2f%% of the split" % p["weight"]
        if source:
            why = "%s, weights from %s" % (why, source)
        if p["capped"]:
            why += "; capped at %s%% of the %s budget" % (_num(result["max_position_pct"]), money(result["budget"]))
        o = {"symbol": p["ticker"], "exchange": "NSE", "product": "CNC", "side": "buy"}
        if result["whole_shares"]:
            o["qty"] = str(int(p["shares"]))
        else:
            o["notional"] = _num(p["dollars"])
        o.update({"type": "market", "time_in_force": "day", "why": why})
        out.append(o)
    return out


def report(result, orders, source=""):
    """Weights mode table."""
    r = result
    lines = []
    if source:
        lines.append("Weights from: %s" % source)
    lines.append("Budget %s, cash buffer %s%% = %s, investing %s, cap %s%% = %s per stock"
                 % (money(r["budget"]), _num(r["cash_buffer_pct"]), money(r["cash_buffer"]),
                    money(r["investable"]), _num(r["max_position_pct"]), money(r["cap"])))
    lines.append("")
    has_price = any("price" in p for p in r["positions"])
    head = "%-7s %-22s %8s %11s" % ("ticker", "name", "weight", "dollars")
    if has_price:
        head += " %10s %10s" % ("price", "shares")
    lines.append(head + "  note")
    for p in r["positions"]:
        row = "%-7s %-22s %7.2f%% %11s" % (p["ticker"], (p["name"] or "")[:22], p["weight"], money(p["dollars"]))
        if has_price:
            row += " %10s %10s" % (money(p["price"]) if "price" in p else "", p.get("shares", ""))
        if p["capped"]:
            row += "  capped at %s%%" % _num(r["max_position_pct"])
        lines.append(row)
    lines.append("%-7s %-22s %8s %11s" % ("", "invested", "", money(r["invested"])))
    lines.append("%-7s %-22s %8s %11s" % ("", "cash buffer", "", money(r["cash_buffer"])))
    lines.append("%-7s %-22s %8s %11s" % ("", "left idle", "", money(r["idle"])))
    if r["idle"] >= 1:
        lines.append("")
        lines.append("Left idle %s: %s" % (money(r["idle"]), (
            "whole shares do not divide evenly" if r["whole_shares"]
            else "every stock is at its cap; add stocks or raise max_position_pct")))
    for d in r["dropped"]:
        lines.append("Dropped %s: %s" % (d["ticker"], d["reason"]))
    lines.append("")
    lines.append("Proposed delivery (CNC) orders, nothing has been placed:")
    for o in orders:
        amount = ("notional \"%s\"" % o["notional"]) if "notional" in o else ("qty \"%s\"" % o["qty"])
        lines.append("  %s %s %s, %s, %s" % (o["side"], o["symbol"], amount, o["type"], o["time_in_force"]))
    lines.append("")
    lines.append("These buys have no stop. trader-risk blocks them while \"require_stop\" is true and applies "
                 "your day-trade limits to every buy.")
    lines.append("Next: trader-risk checks every order, then trader-broker asks you yes or no for each one.")
    lines.append("Education and tooling, not financial advice.")
    return "\n".join(lines)


# ---------------------------------------------------------------- orders file

def write_orders(path, orders, cfg, source="", now_utc=None):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    doc = {
        "created_by": "trader-budget",
        "created_at": utc_iso(now_utc),
        "status": "proposed",
        "paper": bool(cfg.get("paper", True)),
        "note": ("Proposals only. Nothing is placed until trader-risk passes each order "
                 "and you say yes to it in the chat."),
        "source": source,
        "orders": orders,
    }
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


# ---------------------------------------------------------------- main

def run_plan(a, cfg):
    now = parse_now(a.now)
    today = to_ist(now).date().isoformat()
    plan = read_json(a.plan, "plan (run trader-exit first, or use --weights for a split)")
    limit = None
    if a.limit is not None:
        if a.limit == "plan":
            limit = _f((plan or {}).get("entry"))
        else:
            limit = _f(a.limit)
            if limit is None or limit <= 0:
                raise SizeError("--limit wants a price, like --limit 1160.00")
    sym = str((plan or {}).get("symbol") or "").upper()
    notes, price = [], None
    ppath = a.prices or ("trader/prices.json" if os.path.exists("trader/prices.json") else None)
    if ppath and limit is None and sym:
        pdoc = read_json(ppath, "prices")
        p, t, fresh = fresh_price(pdoc, sym, now)
        if p is not None and fresh:
            price = p
            shorting = str(plan.get("side") or "buy").lower() in ("sell", "short")
            e0 = round_cent(_f(plan.get("entry")) or 0)
            if (round_cent(p) < e0) if shorting else (round_cent(p) > e0):
                notes.append("%s last %s (as of %s IST) is %s the plan's entry %s, so the risk "
                             "is bigger: sized at %s." % (sym, _price(p), to_ist(t).strftime("%H:%M"),
                                                          "below" if shorting else "above",
                                                          _price(plan.get("entry")), _price(p)))
        elif p is not None:
            notes.append("%s in %s is %s: not used (older than %d minutes). Sized at the plan's entry."
                         % (sym, ppath, ("from " + to_ist(t).strftime("%Y-%m-%d %H:%M") + " IST")
                            if t else "undated", FRESH_MINUTES))
    cash = None
    if a.portfolio and os.path.exists(a.portfolio):
        pf = read_json(a.portfolio, "portfolio")
        cash = _f(pf.get("cash")) if isinstance(pf, dict) else None
    state = read_json(a.state, "broker state") if a.state and os.path.exists(a.state) else None
    forward = read_json(a.forward, "forward test") if a.forward and os.path.exists(a.forward) else None
    s = size_trade(plan, cfg, a.budget, limit, price, cash, today, state, forward)
    order = bracket_order(s)
    if order and a.write:
        src = "trader/plan.json (%s %s %s)" % (s["symbol"], s["setup"] or "plan", s["date"] or today)
        write_orders(a.write, [order], cfg, src, now)
    if a.json:
        print(json.dumps({"sizing": s, "orders": [order] if order else [], "notes": notes}, indent=2))
    else:
        print(plan_report(s, order, notes))
        if order and a.write:
            print("Wrote 1 proposed bracket order to %s" % a.write)
    return 0 if order else 1


def run_weights(a, cfg):
    source = ""
    if a.weights:
        rows = parse_weights(weights_from_arg(a.weights))
    else:
        data = read_json(a.targets, "weights file")
        rows = parse_weights(data)
        if isinstance(data, dict):
            source = data.get("source", "")
    prices = load_prices(a.prices)
    if not prices and os.path.exists("trader/prices.json") and not a.prices:
        prices = load_prices("trader/prices.json")
    whole = True if a.whole_shares else None
    result = size(rows, cfg, a.budget, prices, whole, a.cents, a.top)
    orders = orders_from(result, source)
    if a.write:
        write_orders(a.write, orders, cfg, source, parse_now(a.now))
    if a.json:
        print(json.dumps({"result": result, "orders": orders}, indent=2))
    else:
        print(report(result, orders, source))
        if a.write:
            print("Wrote %d proposed orders to %s" % (len(orders), a.write))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Size a day trade to your budget and max loss (trader-budget).")
    ap.add_argument("--plan", default="trader/plan.json", help="the trade plan (default trader/plan.json)")
    ap.add_argument("--config", default="trader/config.json", help="rules (default trader/config.json)")
    ap.add_argument("--budget", type=float, help="override the budget in the config")
    ap.add_argument("--limit", nargs="?", const="plan", metavar="PRICE",
                    help="a limit order instead of market, at the plan's entry or at PRICE")
    ap.add_argument("--prices", help="prices JSON (default trader/prices.json if it exists)")
    ap.add_argument("--portfolio", default="trader/portfolio.json",
                    help="your account; its cash caps the size if it exists")
    ap.add_argument("--forward", default="trader/forward.json",
                    help="trader-broker's forward test: on a live account it unlocks trading and sets the ramp")
    ap.add_argument("--state", default="trader/state/broker.json",
                    help="trader-broker's log: its closed trades drive the drawdown rule")
    ap.add_argument("--now", help="pretend it is this IST time, e.g. \"2026-11-05 09:40\"")
    ap.add_argument("--write", nargs="?", const="trader/orders.json", metavar="PATH",
                    help="write the proposed order (default trader/orders.json)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of the report")
    g = ap.add_argument_group("weights mode (split a budget across a list)")
    g.add_argument("--weights", help="inline weights: RELIANCE.NS=40,TCS.NS=30,INFY.NS=30")
    g.add_argument("--targets", help="a weights file: {\"weights\": [{\"ticker\", \"weight\"}]}")
    g.add_argument("--top", type=int, help="keep only the N biggest weights")
    g.add_argument("--whole-shares", action="store_true", help="whole shares only (needs --prices)")
    g.add_argument("--cents", action="store_true", help="size to the paisa instead of whole rupees")
    a = ap.parse_args(argv)
    try:
        cfg = load_config(a.config)
        if a.weights or a.targets:
            return run_weights(a, cfg)
        if a.top or a.whole_shares or a.cents:
            raise SizeError("--top, --whole-shares and --cents work with --weights or --targets")
        return run_plan(a, cfg)
    except SizeError as e:
        print("size.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
