"""The rules one order passes or fails, in the order they run.

ORDER_RULES run on every order (its format, the asset, the reference price, entry or exit, the size, the
account's cash and margin); ENTRY_RULES run on an entry only (a stop and the most it can lose, the day's
limits, the live locks, the calendar and the entry window, the price band, the live inputs, the plan's numbers).
Each rule adds reasons (a FAIL), warnings or notes to the order's _Ctx; _settle turns them into PASS or FAIL."""

import datetime
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import tradercore  # noqa: E402
from livegate import guardian_state, missing_fills_text  # noqa: E402
from riskbase import (  # noqa: E402
    BAND_MARGIN_PCT, CENT, DERIV, FRESH_MINUTES, PRICE_FIELDS, REF_WORDS, TICKER, TIFS, TYPES, _Ctx, _cent, _num,
    _p, _pct, money, news_settings)
from riskday import _fresh  # noqa: E402
from tradercore import as_float as _f, fingerprint, round_trip  # noqa: E402


# ---------------------------------------------------------------- one order

def _order(i, o):
    """One order's state as the rules fill it in. later: entry-only reasons, turned into warnings for an exit."""
    oc = str(o.get("order_class") or "").strip().lower()
    legs = o.get("take_profit_limit_price") is not None or o.get("stop_loss_stop_price") is not None
    return _Ctx(
        i=i, o=o, reasons=[], warns=[], info=[], later=[],
        sym=str(o.get("symbol", "")).strip().upper(), side=str(o.get("side", "")).strip().lower(),
        typ=str(o.get("type", "market")).strip().lower(), tif=str(o.get("time_in_force", "day")).strip().lower(),
        qty=o.get("qty"), notional=o.get("notional"), plan=o.get("plan") if isinstance(o.get("plan"), dict) else {},
        oc=oc, bracket=oc == "bracket" or (not oc and legs),
        exch=str(o.get("exchange") or "NSE").strip().upper(), product=str(o.get("product") or "MIS").strip().upper(),
        value=None, ref=None, ref_from=None, live=None, q=None, held=0.0, held_value=0.0, kind="entry",
        shorting=False, long=None, max_loss=None, risk_ps=None, rr=None, stop=None, target=None, charges=None,
        daily=None, cap_t=0)


def _format(x, d):
    """format: a symbol, a side, whole shares, the NSE, a known type and validity, prices on the tick, the legs."""
    o, sym, typ, tif, qty, notional = x.o, x.sym, x.typ, x.tif, x.qty, x.notional
    reasons, warns = x.reasons, x.warns
    if not sym:
        reasons.append("format: no symbol")
    if x.side not in ("buy", "sell"):
        reasons.append("format: side must be buy or sell, got %r" % o.get("side"))
    if notional is not None:
        reasons.append("format: the NSE takes whole shares, not a rupee amount: give qty, not notional")
    elif qty is None:
        reasons.append("format: no qty")
    elif _f(qty) is not None and abs(_f(qty) - round(_f(qty))) > 1e-9:
        reasons.append("format: the NSE takes whole shares only, got qty %r" % qty)
    if x.exch != "NSE":
        reasons.append("format: this pack trades on the NSE, not %s" % x.exch)
    if x.product not in ("MIS", "CNC"):
        reasons.append("format: product must be MIS (intraday) or CNC (delivery), got %r" % o.get("product"))
    for k in PRICE_FIELDS:
        if o.get(k) is not None:
            v = _f(o.get(k))
            if v is None or v <= 0:
                reasons.append("format: %s must be a positive number, got %r" % (k, o.get(k)))
            elif not isinstance(o.get(k), str):
                warns.append("send %s as a string (\"%s\"), the way place_stock_order types it" % (k, o.get(k)))
    tk = (d.ticks or {}).get(sym)
    if tk:
        for k in ("limit_price", "stop_price", "take_profit_limit_price", "stop_loss_stop_price",
                  "stop_loss_limit_price"):
            v = _f(o.get(k))
            if v and v > 0 and not tradercore.on_tick(v, tk):
                reasons.append("format: %s %s is not on %s's NSE tick of %s (Kite's instrument list; NSE sets "
                               "it from last month's close): the exchange rejects it" % (k, _p(v), sym, tk))
    if typ not in TYPES:
        reasons.append("format: unknown order type %r" % typ)
    if tif not in TIFS:
        reasons.append("format: unknown time_in_force %r" % tif)
    if typ in ("limit", "stop_limit") and o.get("limit_price") is None:
        reasons.append("format: a %s order needs a limit_price" % typ)
    if typ in ("stop", "stop_limit") and o.get("stop_price") is None:
        reasons.append("format: a %s order needs a stop_price" % typ)
    if o.get("extended_hours"):
        reasons.append("format: the NSE has no extended-hours session")
    if o.get("stop_loss_limit_price") is not None and o.get("stop_loss_stop_price") is None:
        reasons.append("format: stop_loss_limit_price needs a stop_loss_stop_price")
    if x.bracket:
        if tif != "day":
            reasons.append("format: a bracket order needs time_in_force day, got %r" % tif)
        if o.get("take_profit_limit_price") is None or o.get("stop_loss_stop_price") is None:
            reasons.append("format: a bracket order needs both take_profit_limit_price and stop_loss_stop_price")
    elif x.oc or o.get("advanced_instructions"):
        warns.append("advanced order (%s): check every leg before you say yes" % (x.oc or "advanced_instructions"))


def _asset(x, d):
    """asset: NSE stocks and ETFs only; futures and options only with allow_options."""
    sym = x.sym
    bare = sym[:-3] if sym.endswith(".NS") else sym
    if sym and DERIV.match(bare.replace(" ", "")):
        if not d.c.get("allow_options"):
            x.reasons.append("asset: %s is a futures or options contract; F&O is off (\"allow_options\": false)"
                             % sym)
        else:
            x.warns.append("F&O order: options can lose 100%% of what you pay, futures more than you put in")
    elif sym and ("/" in sym or not TICKER.match(sym)):
        x.reasons.append("asset: %s does not look like an NSE stock or ETF symbol (like INFY.NS); "
                         "this pack trades NSE stocks and ETFs only" % sym)


def _reference_price(x, d):
    """What one share costs to get in: the limit or stop price, else the WORSE of the plan's entry and a fresh
    price (the higher for a buy, the lower for a sale), so a stale plan cannot understate the risk."""
    sym, side, typ = x.sym, x.side, x.typ
    plan_entry = _f(x.plan.get("entry"))
    live = _fresh(d, sym)
    ref, ref_from = None, None
    if typ in ("limit", "stop_limit"):
        ref, ref_from = _f(x.o.get("limit_price")), "limit"
    elif typ == "stop":
        ref, ref_from = _f(x.o.get("stop_price")), "stop price"
    if ref is None:
        cands = [(p, w) for p, w in ((plan_entry, "plan"), (live, "price")) if p]
        if cands:
            ref, ref_from = (min if side == "sell" else max)(cands, key=lambda c_: c_[0])
            ref = _cent(ref)
            if live and ref_from == "price" and plan_entry and abs(live - plan_entry) > CENT:
                x.info.append("%s last %s is %s the plan's entry %s: the risk is measured from %s"
                              % (sym, _p(ref), "below" if side == "sell" else "above", _p(plan_entry), _p(ref)))
        elif sym in d.prices:
            ref, ref_from = d.prices[sym], "stale price"
    if plan_entry and live is None and sym in d.prices and d.price_times is not None and typ == "market":
        x.warns.append("the %s price in trader/prices.json is older than %d minutes: not used" % (sym, FRESH_MINUTES))
    q = _f(x.qty)
    if x.notional is not None and _f(x.notional):
        x.value = _f(x.notional)
    elif q and ref:
        x.value = q * ref
    x.live, x.ref, x.ref_from, x.q = live, ref, ref_from, q


def _entry_or_exit(x, d):
    """An exit only reduces what is held; anything else is an entry, and a sale past what is held is a short."""
    sym, side, q, value = x.sym, x.side, x.q, x.value
    held = d.acct["shares"].get(sym, 0.0)
    held_value = d.acct["values"].get(sym, 0.0)
    exiting = False
    if side == "sell" and held > 1e-9:
        if q is not None:
            exiting = q <= held + 1e-9
        elif value is not None:
            exiting = value <= held_value + CENT
    elif side == "buy" and held < -1e-9 and q is not None:
        exiting = q <= -held + 1e-9
    kind = "exit" if exiting else "entry"
    shorting = False
    if side == "sell" and sym and kind == "entry":
        if q is not None:
            shorting = q > held + 1e-9
        elif value is not None:
            shorting = value > held_value + CENT
        else:
            shorting = held <= 0
    if kind == "entry" and value is None and q:
        x.later.append("price: no price for %s to size a %s-share order; add it to "
                       "trader/prices.json (trader-alerts: alerts.py quote %s --write)" % (sym, x.qty, sym))
    x.held, x.held_value, x.kind, x.shorting = held, held_value, kind, shorting


def _size(x, d):
    """blocked and size: the blocked list, min_order_inr and max_order_inr."""
    c, value = d.c, x.value
    if x.sym in d.blocked:
        x.later.append("blocked: %s is on your blocked list" % x.sym)
    if value is not None:
        if value < float(c.get("min_order_inr") or 0) - CENT:
            x.later.append("size: %s is under your %s minimum order" % (money(value), money(c["min_order_inr"])))
        if c.get("max_order_inr") and value > float(c["max_order_inr"]) + CENT:
            x.later.append("size: %s is over your %s max order" % (money(value), money(c["max_order_inr"])))


def _account_effects(x, d):
    """cash, leverage, position and short: the account as the orders before this one left it."""
    c, acct, lev, value, sym, product = d.c, d.acct, d.lev, x.value, x.sym, x.product
    cash = acct["cash"]
    total = cash + sum(acct["values"].values())
    buffer_inr = total * float(c.get("cash_buffer_pct") or 0) / 100.0
    if value is not None and (x.side == "buy" or x.shorting) and x.kind == "entry":
        need = value / lev
        after_cash = cash - need
        if after_cash < -CENT:
            x.later.append("cash: needs %s%s but only %s cash; that would be margin (borrowed money)"
                           % (money(need), (" (%s at %sx leverage)" % (money(value), _num(lev))) if lev > 1 else "",
                              money(cash)))
        elif after_cash < buffer_inr - CENT:
            x.later.append("cash: leaves %s cash, under your %s%% buffer of %s"
                           % (money(max(after_cash, 0)), _pct(c["cash_buffer_pct"]), money(buffer_inr)))
        if lev > 1 and value > cash + CENT:
            x.warns.append("leverage: %s of this %s position is borrowed (%sx intraday): losses are on the full "
                           "amount" % (money(value - need), money(value), _num(lev)))
        if product != "MIS" and not x.shorting:
            x.warns.append("product %s is delivery, not intraday: delivery STT is 0.1%% on both sides and "
                           "nothing squares it off for you" % product)
        pos_after = abs(x.held_value) + value
        limit = total * float(c.get("max_position_pct") or 100) / 100.0
        if total > 0 and pos_after > limit + CENT:
            x.later.append("position: %s would be %s, %.1f%% of the %s account, over your %s%% cap"
                           % (sym, money(pos_after), 100.0 * pos_after / total, money(total),
                              _pct(c["max_position_pct"])))
    if x.shorting:
        if not c.get("allow_short"):
            x.reasons.append("short: selling more %s than you hold (%s shares); short selling is off. "
                             "If you bought it, record the fill first (ticket.py fill)" % (sym, _num(x.held)))
        elif product != "MIS":
            x.reasons.append("short: a short sale on the NSE cash market must be intraday (MIS); a %s short "
                             "cannot be carried overnight and the exchange auctions what is not delivered" % product)


def _stop_and_loss(x, d):
    """stop, loss, charges, target and reward:risk: the max loss at the (slipped) stop with the round trip's
    charges, against the max loss per trade (cut for a drawdown or the live ramp)."""
    c, o, plan, ref, side = d.c, x.o, x.plan, x.ref, x.side
    later, warns = x.later, x.warns
    long = x.long = side == "buy"
    leg_stop, plan_stop = _f(o.get("stop_loss_stop_price")), _f(plan.get("stop"))
    stop = x.stop = leg_stop if leg_stop else plan_stop
    target = x.target = _f(o.get("take_profit_limit_price")) or _f(plan.get("target"))
    if leg_stop and plan_stop and abs(leg_stop - plan_stop) > CENT:
        warns.append("the bracket stop %s differs from the plan's stop %s: the bracket's is the one "
                     "the broker uses" % (_p(leg_stop), _p(plan_stop)))
    if stop and not leg_stop:
        warns.append("the stop %s is in the plan only, not at the broker: set a stop alert "
                     "(trader-alerts: alerts.py add --from-plan)" % _p(stop))
    if not stop:
        if c.get("require_stop", True):
            later.append("stop: no stop. Every entry needs one (\"require_stop\": true): a bracket "
                         "stop_loss_stop_price, from trader-exit and trader-budget")
        else:
            warns.append("no stop: the max loss is not capped, so it is not counted in the daily loss")
        return
    if not ref:
        return
    if (long and stop >= ref - CENT) or (not long and stop <= ref + CENT):
        later.append("stop: the stop %s must be %s the entry %s for a %s"
                     % (_p(stop), "below" if long else "above", _p(ref), side))
        return
    risk_ps = x.risk_ps = int(round(abs(ref - stop) * 100)) / 100.0
    slip_bp = max(_f(c.get("stop_slippage_bp")) or 0.0, 0.0)
    stop_fill = tradercore.slipped_stop(stop, long, slip_bp)   # where the SL-M is assumed to fill
    shares = x.q if x.q is not None else ((x.value or 0) / ref)
    price_loss = round(shares * int(round(abs(ref - stop_fill) * 100)) / 100.0, 2)
    charges = x.charges = (round_trip(shares, ref, stop_fill, d.rates) if long
                           else round_trip(shares, stop_fill, ref, d.rates))
    if slip_bp:
        x.info.append("the stop is assumed to fill %s bp past %s, at %s (stop_slippage_bp)"
                      % (_num(slip_bp), _p(stop), _p(stop_fill)))
    max_loss = x.max_loss = round(price_loss + charges, 2)
    cap = d.loss_cap
    if cap and max_loss > cap + CENT:
        later.append("loss: %s shares x %s risk a share = %s at the stop, plus %s charges = %s, over "
                     "your %s max loss per trade%s" % (_num(shares), _p(price_loss / shares if shares else risk_ps),
                                                       money(price_loss), money(charges), money(max_loss), money(cap),
                                                       " (cut for the drawdown)" if d.dd_note else ""))
    cost_cap = _f(c.get("max_charges_pct_of_risk"))
    cost_pct = round(100.0 * charges / price_loss, 1) if price_loss > 0 else 0.0
    if cost_cap and cost_pct > cost_cap + 0.05:
        later.append("charges: %s at the stop is %.1f%% of the %s you risk on price, over your %s%% "
                     "limit (max_charges_pct_of_risk): the stop %s is too close for the charges; "
                     "widen it to about %s a share or more"
                     % (money(charges), cost_pct, money(price_loss), _num(cost_cap), _p(stop),
                        _p(math.ceil(risk_ps * cost_pct / cost_cap * 100) / 100.0)))
    min_rr = _f(c.get("min_reward_risk"))
    if not target:
        if min_rr:
            later.append("reward:risk: no target to measure it against (min_reward_risk %s)" % _num(min_rr))
        return
    if (long and target <= ref + CENT) or (not long and target >= ref - CENT):
        later.append("target: the target %s must be %s the entry %s"
                     % (_p(target), "above" if long else "below", _p(ref)))
        return
    t_charges = round_trip(shares, ref, target, d.rates) if long else round_trip(shares, target, ref, d.rates)
    gain = round(shares * abs(target - ref) - t_charges, 2)
    rr = x.rr = round(gain / max_loss, 2) if max_loss > 0 else 0.0
    if min_rr and rr < min_rr - 1e-9:
        later.append("reward:risk: %.2f after charges (win %s at the target %s, lose %s at the stop %s) is under "
                     "your minimum %s" % (rr, money(gain), _p(target), money(max_loss), _p(stop), _num(min_rr)))


def _day_limits(x, d):
    """daily loss, trades, the window, cool-off, weekly and monthly loss, direction and sector: what today and
    this week have already used."""
    c, later, max_loss, side = d.c, x.later, x.max_loss, x.side
    daily = x.daily = _f(c.get("max_daily_loss_inr"))
    if daily and max_loss is not None:
        used = d.loss_today + d.batch_loss
        if used + max_loss > daily + CENT:
            later.append("daily loss: %s already at risk today plus %s for this one = %s, over your %s "
                         "daily loss limit" % (money(used), money(max_loss), money(used + max_loss), money(daily)))
    cap_t = x.cap_t = int(c.get("max_trades_per_day") or 0)
    if cap_t and len(d.entries_today) + d.batch_entries >= cap_t:
        later.append("trades: %d entries placed today plus %d passed earlier in this batch, your limit "
                     "is %d a day" % (len(d.entries_today), d.batch_entries, cap_t))
    later.extend(d.win_reasons)
    cap_s = int(c.get("max_losing_streak") or 0)
    if cap_s and d.streak >= cap_s:
        later.append("cool-off: %d losing trades in a row today (%s), your limit is %d: no new entries today"
                     % (d.streak, ", ".join(("-" if v < 0 else "") + money(abs(v))
                                            for v in d.closed_today[-d.streak:]), cap_s))
    for label, net, cap_key, since, when in (
            ("weekly loss", d.week_net, "max_weekly_loss_inr", d.week_from, "next Monday"),
            ("monthly loss", d.month_net, "max_monthly_loss_inr", d.month_from, "next month")):
        cap_l = _f(c.get(cap_key))
        if cap_l and max_loss is not None and max(-net, 0) + max_loss > cap_l + CENT:
            later.append("%s: %s realised since %s, plus %s at risk on this one, is over your %s %s "
                         "limit: no new entries until %s"
                         % (label, ("-" if net < 0 else "+") + money(abs(net)), since, money(max_loss),
                            money(cap_l), label.split()[0], when))
    cap_side = _f(c.get("max_same_side_risk_inr"))
    if cap_side and max_loss is not None:
        used_side = d.side_risk.get(side, 0.0)
        if used_side + max_loss > cap_side + CENT:
            later.append("direction: %s already at risk in open %s today, plus %s = %s, over your %s "
                         "same-direction limit: one market move would hit them all"
                         % (money(used_side), "longs" if side == "buy" else "shorts", money(max_loss),
                            money(used_side + max_loss), money(cap_side)))
    cap_sec = int(c.get("max_entries_per_sector") or 0)
    sec = d.sectors.get(x.sym)
    if cap_sec and sec and d.sector_count.get(sec, 0) >= cap_sec:
        later.append("sector: %d %s entries today already, your limit is %d a sector: one move in the "
                     "sector would hit them all" % (d.sector_count[sec], sec, cap_sec))
    elif d.sectors and not sec:
        x.warns.append("%s is not in trader/sectors.json: its sector is unknown" % x.sym)


def _live_locks(x, d):
    """live: the forward test's lock and the live stop, missing live fills, Kite's tick list, and the guardian."""
    if not d.gate_open:
        x.later.append("live: %s. Live entries are locked; paper trading is open" % d.gate_why)
    if not d.is_live:
        return
    if d.gaps:
        x.later.append("live: " + missing_fills_text(d.gaps))
    if d.ticks is not None and x.sym not in d.ticks:
        x.later.append("live: no NSE tick for %s from Kite this month (trader/state/ticks.json, written when "
                       "the guardian starts, or by kite_setup.py): a stop or target off the stock's real tick "
                       "is rejected at the exchange" % x.sym)
    if d.c.get("require_guardian", True):
        g_ok, g_why = guardian_state(d.guardian, d.now_utc)
        if not g_ok:
            x.later.append("live: %s. Without it a live entry has no stop at the broker until someone "
                           "places one" % g_why)


def _calendar(x, d):
    """index, market event, ex-date, results, expiry and surveillance: days and stocks not to enter."""
    c, sym, later, today = d.c, x.sym, x.later, d.today
    if d.index_reason:
        later.append(d.index_reason)
    for day, what, ekind in d.events.get("MARKET", []):
        if ekind == "market" and day == today and c.get("skip_market_event_days"):
            later.append("market event: %s today (trader/events.json): the whole market can swing on it, "
                         "so no new entries today" % what)
    for day, what, ekind in d.events.get(sym, []):
        if ekind == "ex-date" and day == today and c.get("skip_ex_dates"):
            later.append("ex-date: %s goes %s today (trader/events.json): the open drops by it, which "
                         "breaks the gap and price-band arithmetic, so no new entries in it today" % (sym, what))
    if c.get("skip_results_days"):
        for day, what, ekind in d.events.get(sym, []):
            if ekind != "results":
                continue
            if day == today:
                later.append("results: %s has %s today (trader/events.json): the price can gap or swing on "
                             "the numbers, so no new entries in it today" % (sym, what))
            elif day == d.day_before:
                later.append("results: %s had %s on %s, the last trading day (trader/events.json): today "
                             "is the first session to react to numbers out after the close" % (sym, what, day))
    if c.get("skip_expiry_days") and d.is_expiry:
        later.append("expiry: today is Nifty's weekly F&O expiry and \"skip_expiry_days\" is on")
    if c.get("block_surveillance") and sym in d.surv:
        later.append("surveillance: %s is on NSE's %s list (trader/surveillance.json): extra margins, "
                     "often no intraday leverage, and sharp moves. No new entries" % (sym, d.surv[sym]))


def _news(x, d):
    """news: (skip_on_news) a headline on the stock in the last news_hours tagged with one of news_block_tags
    (trader-news's tags: halt, risk, legal by default). A defensive check on free feeds: when they could not be
    read it warns and lets the entry through, live or paper."""
    c, sym = d.c, x.sym
    if not c.get("skip_on_news"):
        return
    got = (d.news or {}).get(sym) if d.news is not None else None
    if got is None:
        x.warns.append("news: %s's headlines were not looked up (\"skip_on_news\" is on): entered without the "
                       "news check" % sym)
        return
    if got.get("error"):
        x.warns.append("news: %s's headlines could not all be read (%s): checked on what was read"
                       % (sym, got["error"]))
    hours, block = news_settings(c)
    now = d.now_utc
    since = now - datetime.timedelta(hours=hours)
    hits = []
    for it in got.get("items") or []:
        when = _news_time(it.get("time"))
        bad = [t for t in it.get("tags") or [] if t in block]
        if bad and when is not None and since <= when <= now + NEWS_SKEW:
            hits.append((when, it, bad))
    if not hits:
        return
    hits.sort(key=lambda h: h[0], reverse=True)
    when, it, bad = hits[0]
    at = tradercore.to_ist(when).strftime("%H:%M").lstrip("0")
    x.later.append("news: %s: \"%s\" (%s, %s IST, %s)%s: a halt, fraud or legal story can move it past any stop, "
                   "so no new entries in it today"
                   % (sym, it.get("title") or "", it.get("source") or "a headline", at, ", ".join(bad),
                      ", and %d more" % (len(hits) - 1) if len(hits) > 1 else ""))


NEWS_SKEW = datetime.timedelta(minutes=10)   # a feed's clock a little ahead of ours, as trader-news allows


def _news_time(text):
    """trader-news's ISO time -> naive UTC, as d.now_utc; None if it cannot be read."""
    try:
        t = datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if t.tzinfo is not None:
        t = t.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    return t


def _band(x, d):
    """band: an entry within BAND_MARGIN_PCT of the price band it moves towards; a stop past the band warns."""
    sym, ref, stop, long = x.sym, x.ref, x.stop, x.long
    band = d.bands.get(sym, "unknown") if d.bands else "unknown"
    pc = d.prev_close.get(sym)
    if band not in ("unknown", None) and _f(band) and pc and ref:
        upper, lower = pc * (1 + _f(band) / 100.0), pc * (1 - _f(band) / 100.0)
        if long and ref >= upper * (1 - BAND_MARGIN_PCT / 100.0) - CENT:
            x.later.append("band: %s at %s is within %s%% of its upper price band %s (%s%% over the previous "
                           "close %s): at the band sellers vanish and it can lock"
                           % (sym, _p(ref), _num(BAND_MARGIN_PCT), _p(upper), _num(band), _p(pc)))
        if not long and ref <= lower * (1 + BAND_MARGIN_PCT / 100.0) + CENT:
            x.later.append("band: %s at %s is within %s%% of its lower price band %s (%s%% under the previous "
                           "close %s): at the band buyers vanish and it can lock"
                           % (sym, _p(ref), _num(BAND_MARGIN_PCT), _p(lower), _num(band), _p(pc)))
        if long and stop and stop < lower - CENT:
            x.warns.append("the stop %s is under the lower price band %s: if %s locks at the band, the stop "
                           "cannot fill until it reopens" % (_p(stop), _p(lower), sym))
        if not long and stop and stop > upper + CENT:
            x.warns.append("the stop %s is over the upper price band %s: if %s locks at the band, the stop "
                           "cannot fill and the short cannot be bought back until it reopens"
                           % (_p(stop), _p(upper), sym))
    elif d.bands and sym not in d.bands and not d.is_live:
        x.warns.append("%s is not in trader/bands.json: its price band is unknown (run scan.py universe)" % sym)


def _live_inputs(x, d):
    """live: a live entry is never placed with a safety check silently off: missing data blocks it."""
    if not d.is_live:
        return
    sym = x.sym
    x.later.extend("live: " + b for b in d.blind)
    if sym not in d.bands:
        x.later.append("live: the price band of %s is unknown (trader/bands.json: scan.py universe)" % sym)
    if int(d.c.get("max_entries_per_sector") or 0) and d.sectors and not d.sectors.get(sym):
        x.later.append("live: %s is not in trader/sectors.json, so the sector cap cannot be checked" % sym)
    if x.typ == "market" and x.live is None:
        x.later.append("live: no %s price under %d minutes old for a market order: the risk would be "
                       "measured from the plan alone (alerts.py quote %s --write)" % (sym, FRESH_MINUTES, sym))


def _entry_info(x, d):
    """The notes under an entry's verdict: its risk, max loss and reward:risk, and what today has used."""
    c = d.c
    if x.stop and x.ref and x.risk_ps:
        x.info.append("entry %s (%s), stop %s, target %s: risk %s a share"
                      % (_p(x.ref), REF_WORDS.get(x.ref_from, x.ref_from), _p(x.stop),
                         _p(x.target) if x.target else "none", _p(x.risk_ps)))
        x.info.append("max loss %s with %s charges%s, reward:risk after charges %s%s"
                      % (money(x.max_loss), money(x.charges or 0),
                         (" (limit %s)" % money(d.loss_cap)) if d.loss_cap else "",
                         ("%.2f" % x.rr) if x.rr is not None else "n/a",
                         (" (min %s)" % _num(c["min_reward_risk"])) if _f(c.get("min_reward_risk")) else ""))
    if x.daily or x.cap_t:
        x.info.append("today before this: %d of %s trades, %s of %s daily loss"
                      % (len(d.entries_today) + d.batch_entries, x.cap_t or "unlimited",
                         money(d.loss_today + d.batch_loss), money(x.daily) if x.daily else "no limit on"))
ORDER_RULES = (_format, _asset, _reference_price, _entry_or_exit, _size, _account_effects)
ENTRY_RULES = (_stop_and_loss, _day_limits, _live_locks, _calendar, _news, _band, _live_inputs, _entry_info)


def _duplicates(x, d, results):
    """duplicate and daily limit: the same symbol and side twice, and max_orders_per_day."""
    key = (x.sym, x.side)
    if key in d.seen:
        x.later.append("duplicate: a second %s %s in this batch" % (x.side, x.sym))
    if key in d.placed_keys:
        x.later.append("duplicate: a %s %s was already placed today" % (x.side, x.sym))
    passed_so_far = sum(1 for r in results if r["verdict"] == "PASS")
    cap_n = int(d.c.get("max_orders_per_day") or 0)
    if cap_n and d.count_today + passed_so_far >= cap_n:
        x.later.append("daily limit: %d placed today plus %d passed earlier in this batch, "
                       "your limit is %d a day" % (d.count_today, passed_so_far, cap_n))
    d.seen.add(key)


def _settle(x, d):
    """The verdict: entry-only reasons block an entry and only warn on an exit. A PASS is applied to the account
    and the day's counts as if it filled, so the orders after it see it. Returns the order's result."""
    if x.kind == "entry":
        x.reasons.extend(x.later)
    else:
        x.warns.extend("exit, not blocked: " + w for w in x.later)
    verdict = "BLOCK" if x.reasons else "PASS"
    if verdict == "PASS":
        _apply_pass(x, d)
    o, notional, ref = x.o, x.notional, x.ref
    return {
        "index": x.i, "symbol": x.sym, "side": x.side, "kind": x.kind,
        "amount": money(_f(notional) or 0) if notional is not None else ("%s shares" % x.qty),
        "value_inr": round(x.value, 2) if x.value is not None else None,
        "entry_ref": round(ref, 2) if ref else None, "entry_ref_from": x.ref_from,
        "stop": x.stop, "target": x.target, "risk_per_share": x.risk_ps, "max_loss": x.max_loss,
        "charges": x.charges, "reward_risk": x.rr, "fingerprint": fingerprint(o), "verdict": verdict,
        "reasons": x.reasons, "warnings": x.warns, "info": x.info,
    }


def _apply_pass(x, d):
    acct, sym, side, value, q, held, ref = d.acct, x.sym, x.side, x.value, x.q, x.held, x.ref
    if x.kind == "entry" and side in ("buy", "sell"):
        d.batch_entries += 1
        if d.sectors.get(sym):
            d.sector_count[d.sectors[sym]] = d.sector_count.get(d.sectors[sym], 0) + 1
        d.batch_loss += x.max_loss or 0.0
        d.side_risk[side] = d.side_risk.get(side, 0.0) + (x.max_loss or 0.0)
    if side == "buy":
        if value is not None:
            acct["cash"] -= value
            acct["values"][sym] = acct["values"].get(sym, 0.0) + value
        if q is not None:
            acct["shares"][sym] = held + q
        elif ref and value is not None:
            acct["shares"][sym] = held + value / ref
    elif x.shorting:
        if value is not None:
            acct["cash"] -= value            # the margin the short ties up, value / leverage at most
        if q is not None:
            acct["shares"][sym] = held - q
        elif ref and value is not None:
            acct["shares"][sym] = held - value / ref
    elif side == "sell":
        if value is not None:
            acct["cash"] += value
            acct["values"][sym] = max(acct["values"].get(sym, 0.0) - value, 0.0)
        if q is not None:
            acct["shares"][sym] = held - q
        elif ref and value is not None:
            acct["shares"][sym] = held - value / ref
