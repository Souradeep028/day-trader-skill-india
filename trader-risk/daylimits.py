"""The day's limits from the broker log: what was placed and filled today, the trades closed and their losses.

closed_trades pairs the day's fills back to flat after charges; day_loss_used adds the realised loss to the worst
case of what is still open; losing_streak counts the losses in a row; max_loss_now cuts the max loss a trade while
the account is in drawdown. limits_snapshot and hold_morning_limits keep the morning's limits for the whole day."""

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import tradercore  # noqa: E402
from riskbase import CENT, LIMIT_RULES, RiskError, _num, hhmm, money, news_settings, rec_day  # noqa: E402
from tradercore import as_float as _f, order_charges  # noqa: E402


def fills_by_time(state):
    """The filled records, each day's in the order they filled ("at"; stable for records without one). The log is
    append-only and a fill can arrive late (ticket.py sync logs Kite's trades after a fill typed in by hand), so
    pairing in file order could match an exit before its entry."""
    rows = [r for r in (state or {}).get("orders", []) if r.get("status") == "filled"]
    return sorted(rows, key=lambda r: (rec_day(r), str(r.get("at") or "")))


def losing_streak(state, today, rates=None):
    """Losing trades in a row at the end of today: each symbol's fills paired back to flat, P&L after
    charges, in the order they closed. (paper and live alike: a loss is a loss)"""
    per, closed = {}, []
    for r in fills_by_time(state):
        if rec_day(r) != today:
            continue
        sym = str(r.get("symbol", "")).upper()
        d = per.setdefault(sym, {"pos": 0.0, "cash": 0.0})
        q, px, side = _f(r.get("qty")) or 0, _f(r.get("price")) or 0, r.get("side")
        d["cash"] += (-1 if side == "buy" else 1) * q * px - order_charges(side, q * px, rates)["total"]
        d["pos"] += q if side == "buy" else -q
        if abs(d["pos"]) < 1e-9:
            closed.append(round(d["cash"], 2))
            per[sym] = {"pos": 0.0, "cash": 0.0}
    n = 0
    for pnl in reversed(closed):
        if pnl > 0:
            break
        n += 1
    return n, closed


def closed_trades(state, date_from, date_to, rates=None):
    """[(date, symbol, net P&L after charges)] for every round trip closed between the two dates: each day's
    fills per symbol paired back to flat (paper and live alike)."""
    per, out = {}, []
    for r in fills_by_time(state):
        d = rec_day(r)
        if not date_from <= d <= date_to:
            continue
        sym = str(r.get("symbol", "")).upper()
        x = per.setdefault((d, sym), {"pos": 0.0, "cash_p": 0})
        q, px, side = _f(r.get("qty")) or 0, _f(r.get("price")) or 0, r.get("side")
        v_p = tradercore.value_paise(q, px)            # in whole paise, as the broker log and the portfolio book it
        ch_p = tradercore.paise(order_charges(side, tradercore.rupees(v_p), rates)["total"])
        x["cash_p"] += (-v_p if side == "buy" else v_p) - ch_p
        x["pos"] += q if side == "buy" else -q
        if abs(x["pos"]) < 1e-9:
            out.append((d, sym, tradercore.rupees(x["cash_p"])))
            per[(d, sym)] = {"pos": 0.0, "cash_p": 0}
    return out


def open_today(state, today):
    """{SYM: net shares} still open from today's fills."""
    pos = {}
    for r in (state or {}).get("orders", []):
        if r.get("status") != "filled" or rec_day(r) != today:
            continue
        sym = str(r.get("symbol", "")).upper()
        q = _f(r.get("qty")) or 0
        pos[sym] = pos.get(sym, 0) + (q if r.get("side") == "buy" else -q)
    return {k: v for k, v in pos.items() if abs(v) > 1e-9}


def day_loss_used(entries_today, state, today, rates=None):
    """(rupees, warnings): what today's trades count against max_daily_loss_inr. Each symbol counts the larger of
    its entries' planned max losses (win or lose, each counts in full) and what it really lost: the realised loss
    of its round trips closed today, after charges, plus the planned max loss of a position still open. A stop
    that slipped past its plan counts what it cost, not what was planned."""
    planned, last, warns = {}, {}, []
    for r in entries_today:
        sym = str(r.get("symbol", "")).upper()
        ml = _f(r.get("max_loss"))
        if ml is None:
            warns.append("an entry placed today (%s %s) has no max loss in the log; only its realised loss counts "
                         "in the daily loss" % (r.get("side"), r.get("symbol")))
            continue
        planned[sym] = planned.get(sym, 0.0) + ml
        last[sym] = ml
    realised = {}
    for _d, sym, net in closed_trades(state, today, today, rates):
        realised[sym] = realised.get(sym, 0.0) + max(-net, 0.0)
    still_open = open_today(state, today)
    total = 0.0
    for sym in sorted(set(planned) | set(realised)):
        p = planned.get(sym, 0.0)
        actual = realised.get(sym, 0.0) + (last.get(sym, 0.0) if sym in still_open else 0.0)
        if actual > p + CENT:
            warns.append("%s lost %s today against %s planned (a stop that slipped, or a fill past the plan): the "
                         "daily loss counts %s" % (sym, money(realised.get(sym, 0.0)), money(p), money(actual)))
        total += max(p, actual)
    return round(total, 2), warns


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


def limits_snapshot(c):
    keys = list(LIMIT_RULES) + ["no_entries_before", "no_entries_after", "blocked", "news_block_tags", "account_opened"]
    return {k: c.get(k) for k in keys}


def hold_morning_limits(c, morning):
    """The stricter of the morning's limits and today's config, key by key. Returns (values, warnings)."""
    eff, warns = {}, []
    for k, rule in LIMIT_RULES.items():
        if k not in morning:
            continue
        m, now_ = morning[k], c.get(k)
        if rule == "low":
            mv, nv = _f(m) or float("inf"), _f(now_) or float("inf")
            if nv > mv:
                eff[k] = m
        elif rule == "high":
            if (_f(now_) or 0) < (_f(m) or 0):
                eff[k] = m
        else:
            if bool(m) == rule and bool(now_) != rule:
                eff[k] = m
    for k, later in (("no_entries_before", True), ("no_entries_after", False)):
        if k not in morning:
            continue
        try:
            mv, nv = hhmm(morning[k], k), hhmm(c.get(k), k)
        except RiskError:
            continue
        if mv is not None and (nv is None or (nv < mv if later else nv > mv)):
            eff[k] = morning[k]
    if "account_opened" in morning and str(c.get("account_opened") or "") > str(morning["account_opened"] or ""):
        eff["account_opened"] = morning["account_opened"]    # a later date counts fewer losses: not until tomorrow
    gone = {str(x).upper() for x in morning.get("blocked") or []} - {str(x).upper() for x in c.get("blocked") or []}
    if gone:
        eff["blocked"] = sorted({str(x).upper() for x in c.get("blocked") or []} | gone)
    if morning.get("news_block_tags") is not None:
        was, now_tags = news_settings(morning)[1], news_settings(c)[1]
        if was - now_tags:
            eff["news_block_tags"] = sorted(now_tags | was)
    for k, v in sorted(eff.items()):
        warns.append("%s was loosened today (to %s); this morning's %s holds until tomorrow: limits only get "
                     "looser overnight" % (k, json.dumps(c.get(k)), json.dumps(v)))
    return eff, warns
