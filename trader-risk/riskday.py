"""The day, worked out once per batch of orders: everything the per-order rules need to know about today.

_day reads the account, the day's limits and what is already used, the sector and side caps, the index move (a
market-wide circuit breaker stands every entry aside), leverage, the live lock and the surveillance lists, and
hands them to the rules as one _Ctx."""

import datetime
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
from daylimits import (  # noqa: E402
    closed_trades, day_loss_used, hold_morning_limits, losing_streak, max_loss_now, open_today)
from livegate import (  # noqa: E402
    expiry_day, live_gate, live_ramp, missing_fills, previous_trading_day, staleness, stop_reason)
from riskbase import (  # noqa: E402
    DEFAULTS, FRESH_MINUTES, INDEX, LIVE_NEEDS_FORWARD_PASS, MAX_LEVERAGE, MWCB_PCT, RAMP_BLOCK,
    STALE_SURVEILLANCE_DAYS, _Ctx, _num, _p, account, money, parse_now, placed_today, rec_is_entry, to_ist,
    window_check)
from tradercore import as_float as _f, drawdown, inr_keys, since_opened  # noqa: E402


# ---------------------------------------------------------------- the day: worked out once per batch

def _day(cfg, portfolio, prices, state, today, now, price_times, bands, prev_close, sectors, events, surveillance,
         forward, morning, stop, guardian, ticks, news=None):
    """What every order in the batch is checked against: the config with the morning's held limits, the account,
    today's record, the day-wide reasons (the window, the stop switch, the index, the live lock) and the warnings
    shown once at the top (top_warn, in the order they are reported). Live, a safety input that is missing goes
    on `blind` and blocks every entry instead of switching its check off."""
    c = dict(DEFAULTS)
    c.update(inr_keys(cfg or {}))
    prices = {str(k).upper(): float(v) for k, v in (prices or {}).items() if _f(v)}
    now_utc = now or parse_now(None)
    held_warns = []
    if morning and morning.get("date") == (today or to_ist(now_utc).date().isoformat()):
        eff, held_warns = hold_morning_limits(c, morning.get("limits") or {})
        c.update(eff)
    now_ist = to_ist(now_utc)
    today = today or now_ist.date().isoformat()
    today_d = datetime.date.fromisoformat(today)
    is_live = not c.get("paper", True)
    acct, top_warn = account(c, portfolio, prices)
    done_today = placed_today(state, today)
    entries_today = [r for r in done_today if rec_is_entry(r)]
    loss_today, loss_warns = day_loss_used(entries_today, state, today, c.get("charges"))
    top_warn.extend(loss_warns)
    win_reasons, win_warns = window_check(now_ist, c)
    halt = stop_reason() if stop is None else (stop or None)
    if halt:
        win_reasons = [halt] + list(win_reasons)
    streak, closed_today = losing_streak(state, today, c.get("charges"))
    sectors = {str(k).upper(): v for k, v in (sectors or {}).items()}
    blind, day_warn = [], []
    if c.get("max_entries_per_sector") and not sectors:
        if is_live:
            blind.append("no trader/sectors.json, so the sector cap cannot be checked (scan.py sectors)")
        else:
            top_warn.append("no trader/sectors.json: the sector cap (max_entries_per_sector) is off")
    surv = _surveillance_input(c, surveillance, today_d, is_live, blind, day_warn)
    day_warn.extend(staleness(today_d))
    rates = c.get("charges") or {}
    week_from = (today_d - datetime.timedelta(days=today_d.weekday())).isoformat()
    month_from = today_d.replace(day=1).isoformat()
    counted = since_opened(state, c.get("account_opened"))     # an earlier account's fills do not count
    recent = closed_trades(counted, min(week_from, month_from), today, rates)
    dd = drawdown(counted, _f(c.get("budget")) or (acct["cash"] if portfolio is None else None), rates)
    loss_cap, dd_note = max_loss_now(c, dd)
    if dd_note:
        day_warn.append("drawdown: " + dd_note)
    is_expiry = expiry_day(today_d)
    if is_expiry and not c.get("skip_expiry_days"):
        day_warn.append("today is Nifty's weekly F&O expiry: index moves can be sharper and reverse late "
                        "(\"skip_expiry_days\": true blocks new entries on expiry days)")
    index_reason = _index_move(c, prices, prev_close, price_times, now_utc, is_live, blind, day_warn)
    lev = _leverage(c, top_warn)
    if is_live:
        top_warn.append("LIVE account (\"paper\": false): these orders use real money")
    top_warn.extend(held_warns)
    gate_open, gate_why, loss_cap = _live_lock(c, forward, state, today, loss_cap, is_live, top_warn)
    top_warn.extend(win_warns)
    top_warn.extend(day_warn)
    return _Ctx(
        c=c, prices=prices, price_times=price_times, now_utc=now_utc, now_ist=now_ist, today=today,
        day_before=previous_trading_day(today_d).isoformat(), is_live=is_live, acct=acct, top_warn=top_warn,
        blocked={str(b).upper() for b in c.get("blocked") or []}, count_today=len(done_today),
        entries_today=entries_today, loss_today=loss_today,
        placed_keys={(str(r.get("symbol", "")).upper(), r.get("side")) for r in done_today},
        win_reasons=win_reasons, streak=streak, closed_today=closed_today, sectors=sectors,
        sector_count=_sector_count(entries_today, sectors), gaps=missing_fills(state, today) if is_live else [],
        blind=blind, events={str(k).upper(): v for k, v in (events or {}).items()}, surv=surv, is_expiry=is_expiry,
        week_from=week_from, month_from=month_from,
        week_net=round(sum(t[2] for t in recent if t[0] >= week_from), 2),
        month_net=round(sum(t[2] for t in recent if t[0] >= month_from), 2),
        side_risk=_side_risk(entries_today, open_today(state, today)), loss_cap=loss_cap, dd_note=dd_note,
        index_reason=index_reason, rates=rates, bands={str(k).upper(): v for k, v in (bands or {}).items()},
        prev_close={str(k).upper(): _f(v) for k, v in (prev_close or {}).items() if _f(v)}, lev=lev,
        gate_open=gate_open, gate_why=gate_why, guardian=guardian, ticks=ticks,
        news=None if news is None else {str(k).upper(): v for k, v in news.items()},
        seen=set(), batch_entries=0, batch_loss=0.0)


def _sector_count(entries_today, sectors):
    out = {}
    for r in entries_today:
        sec = sectors.get(str(r.get("symbol", "")).upper())
        if sec:
            out[sec] = out.get(sec, 0) + 1
    return out


def _side_risk(entries_today, still_open):
    """The max losses of today's still-open entries, longs ("buy") and shorts ("sell") apart."""
    out = {"buy": 0.0, "sell": 0.0}
    for r in entries_today:
        sym_r = str(r.get("symbol", "")).upper()
        if sym_r in still_open and _f(r.get("max_loss")):
            out[str(r.get("side", "buy")).lower()] = out.get(str(r.get("side", "buy")).lower(), 0) + _f(r["max_loss"])
    return out


def _surveillance_input(c, surveillance, today_d, is_live, blind, day_warn):
    """{SYM: list} from NSE's ASM and GSM lists; a missing or stale file blinds a live check, warns on paper."""
    surv = (surveillance or {}).get("symbols") or {}
    surv = {str(k).upper(): v for k, v in surv.items()}
    if c.get("block_surveillance") and surveillance is None:
        if is_live:
            blind.append("no trader/surveillance.json, so NSE's ASM and GSM lists cannot be checked "
                         "(scan.py surveillance)")
        else:
            day_warn.append("no trader/surveillance.json: NSE's ASM and GSM lists are not checked "
                            "(trader-scanner: scan.py surveillance)")
    elif surveillance and surveillance.get("updated"):
        try:
            age = (today_d - datetime.date.fromisoformat(str(surveillance["updated"])[:10])).days
        except ValueError:
            age = None
        if age is not None and age > STALE_SURVEILLANCE_DAYS and is_live and c.get("block_surveillance"):
            blind.append("trader/surveillance.json is %d days old, over %d: refresh it (scan.py surveillance)"
                         % (age, STALE_SURVEILLANCE_DAYS))
        elif age is not None and age > STALE_SURVEILLANCE_DAYS:
            day_warn.append("trader/surveillance.json is %d days old: NSE changes the ASM and GSM lists every "
                            "week, refresh it (scan.py surveillance)" % age)
    return surv


def _index_move(c, prices, prev_close, price_times, now_utc, is_live, blind, day_warn):
    """The index reason (Nifty 50 past max_index_move_pct from yesterday's close), or None."""
    index_reason = None
    cap_idx = _f(c.get("max_index_move_pct"))
    n_px = prices.get(INDEX)
    n_pc = {str(k).upper(): _f(v) for k, v in (prev_close or {}).items()}.get(INDEX)
    stale = price_times is not None and (price_times.get(INDEX) is None
                                         or (now_utc - price_times[INDEX]).total_seconds() > FRESH_MINUTES * 60)
    if cap_idx and n_px and n_pc:
        move = 100.0 * (n_px / n_pc - 1)
        if stale:
            day_warn.append("the Nifty 50 price in trader/prices.json is older than %d minutes: the index-move "
                            "check is off (alerts.py quote ^NSEI --write)" % FRESH_MINUTES)
        elif abs(move) >= cap_idx - 1e-9:
            index_reason = ("index: Nifty 50 is %+.2f%% from yesterday's close (%s to %s), past your %s%% limit: a "
                            "day this big is a panic or a squeeze, not a setup%s"
                            % (move, _p(n_pc), _p(n_px), _num(cap_idx),
                               "; at %d%% the market-wide circuit breaker halts all trading" % MWCB_PCT
                               if abs(move) < MWCB_PCT else "; the market-wide circuit breaker level is reached: "
                               "trading halts, and stops cannot fill during the halt"))
    elif cap_idx and prices and INDEX not in prices:
        day_warn.append("no Nifty 50 price in trader/prices.json: the index-move check is off "
                        "(alerts.py quote ^NSEI INFY.NS --write)")
    if cap_idx and is_live and (not n_px or not n_pc or stale):
        blind.append("no Nifty 50 price and previous close under %d minutes old, so the index-move check cannot "
                     "run (alerts.py quote ^NSEI --write)" % FRESH_MINUTES)
    return index_reason


def _leverage(c, top_warn):
    lev = _f(c.get("intraday_leverage")) or 1.0
    if lev > 1 and not c.get("allow_margin"):
        top_warn.append("intraday_leverage %s is ignored while \"allow_margin\" is false: no borrowing" % _num(lev))
        lev = 1.0
    return max(1.0, min(lev, MAX_LEVERAGE))


def _live_lock(c, forward, state, today, loss_cap, is_live, top_warn):
    """(open, why, loss_cap): live entries need a PASSED forward test, then ramp up in size."""
    gate_open, gate_why = (True, "")
    ramp = None
    if is_live and LIVE_NEEDS_FORWARD_PASS:
        gate_open, gate_why = live_gate(forward, today)
        if gate_open:
            ramp = live_ramp(forward, state, today, c.get("charges"))
            if ramp["stop"]:
                gate_open, gate_why = False, "live stop: %s. Back to paper: re-run the forward test" % ramp["stop"]
            elif ramp["factor"] < 1:
                top_warn.append("live ramp: %d live trades since the forward test passed (%s), so %d %% size: the max "
                                "loss per trade is %s until the next good block of %d"
                                % (ramp["trades"], ramp["since"], int(ramp["factor"] * 100),
                                   money((_f(c.get("max_loss_per_trade_inr")) or 0) * ramp["factor"]), RAMP_BLOCK))
    if ramp and ramp["factor"] < 1 and loss_cap:
        loss_cap = round(min(loss_cap, (_f(c.get("max_loss_per_trade_inr")) or 0) * ramp["factor"]), 2)
    return gate_open, gate_why, loss_cap


def _fresh(d, sym):
    """The stock's price when it is under FRESH_MINUTES old (every price counts as fresh without price_times)."""
    if sym not in d.prices:
        return None
    if d.price_times is None:
        return d.prices[sym]
    t = d.price_times.get(sym)
    if t is None:
        return None
    age = (d.now_utc - t).total_seconds()
    return d.prices[sym] if -60 <= age <= FRESH_MINUTES * 60 else None
