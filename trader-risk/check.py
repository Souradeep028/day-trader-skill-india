#!/usr/bin/env python3
"""Pre-trade risk check for trader-risk. Standard library only, no network.

Reads the proposed orders (trader/orders.json) and checks every one against
your rules (trader/config.json), your account (trader/portfolio.json),
prices (trader/prices.json) and what was placed today (trader/state/broker.json).
Each order gets PASS or BLOCK with the reasons. Orders are checked in file
order as if each PASS had filled, so buys that are fine one by one but break
a limit together are caught.

    python3 check.py                                 # the trader/ files, writes trader/state/risk.json
    python3 check.py --now "2026-11-05 09:40"        # pin the clock (IST time)
    python3 check.py --orders trader/orders.json --json
    python3 check.py --no-write                      # check without recording the verdicts

Entries and exits. An ENTRY opens or adds to a position (a buy, or a sell
that would go short). An EXIT only reduces what you hold. Getting out must
always be possible: an exit is checked for format, asset and short sales
only; every other rule turns into a warning for it.

What blocks an order (every order):

  format        missing symbol or side, no whole-share qty (the NSE takes no
                rupee-amount orders), a limit order without a limit price,
                unknown type or validity, extended hours (the NSE has none);
                a bracket that is not day validity or misses a leg
  asset         futures and options (like INFY26NOVFUT, NIFTY26N2026000CE)
                unless "allow_options": true; anything that is not an NSE
                stock or ETF symbol like INFY.NS
  short         selling more than you hold, unless "allow_short": true; with it on,
                a short must be intraday (MIS), and its margin counts against cash

What blocks an entry (on top):

  blocked       a ticker on your "blocked" list
  size          under min_order_inr, over max_order_inr
  position      the stock would be over max_position_pct of the account
  cash          the buy would dip into your cash buffer, or need margin
  duplicate     the same symbol and side twice in this batch, or already
                placed today (trader/state/broker.json)
  daily limit   max_orders_per_day orders placed today
  cash          the buy needs more than your cash after the buffer, times
                intraday_leverage (1 unless "allow_margin": true; at most 5)
  stop          no stop while "require_stop": true (a bracket stop_loss_stop_price
                or the order's plan stop); a stop on the wrong side of the entry
  loss          qty x (entry - stop) PLUS the round trip's charges over
                max_loss_per_trade_inr. The entry is the limit price for a limit
                order, else the HIGHER of the plan's entry and a fresh price
                (under 15 minutes old), so a stale plan cannot understate the risk
  reward:risk   the win at the target after charges / the loss at the stop with
                charges, under min_reward_risk
  charges       the round trip's charges at the stop over max_charges_pct_of_risk
                (15) % of the loss on price: a stop too close for the charges
  daily loss    the max losses at the stops of today's entries plus this one
                over max_daily_loss_inr (win or lose, each counts in full); a
                trade that lost MORE than planned (a stop that slipped) counts
                its realised loss after charges instead
  trades        max_trades_per_day entries already placed today
  live          on a live account ("paper": false): no PASSED forward test (trader-broker's
                forward.py, trader/forward.json) on the shadow replay AND your paper
                trades, both within 30 days; or the live stop (a 20-trade live block
                under the backtest's low end, or the live trades 5 R under their best).
                Locked in the code (LIVE_NEEDS_FORWARD_PASS), not the config. Live size
                ramps 25 %, 50 %, 100 % of the max loss over good 20-trade blocks.
                Live also fails closed: an input a check needs that is missing or stale
                (trader/sectors.json, trader/surveillance.json or one over 7 days old,
                the stock's price band, Nifty's price and previous close, a fresh price
                for a market order) blocks the entry; on paper it is a warning.
                A live entry is also blocked while a live fill from the last 5 trading days
                is missing from the log (an approved entry with no fill, or fills that do
                not net to flat): ticket.py fill --date, or ticket.py nofill.
                And a live entry needs the guardian (trader-broker's guardian.py) armed and
                checked in within 60 seconds ("require_guardian", on): without it
                nothing puts the stop in at the broker after the entry fills
  held limits   the day's first check records the limits (trader/state/limits.json);
                a limit loosened later that day keeps the morning's stricter value
                until the next day, with a warning. Tightening applies at once
  window        before no_entries_before or after no_entries_after (IST
                time), or the market is closed (weekend, NSE holiday, outside
                9:15 to the 15:30 close)
  drawdown      while the account (the budget plus every closed trade, after charges) is
                drawdown_cut_pct (5) % or more under its peak, the max loss per trade is
                drawdown_size_factor (0.5) of it, until it is back within 5 %
  cool-off      max_losing_streak (2) losing trades in a row today, after charges
  weekly loss   the loss realised since Monday plus this trade's max loss over
                max_weekly_loss_inr (3,000); monthly the same from the 1st
                (max_monthly_loss_inr, 6,000). With "account_opened" (an ISO date) the
                weekly, monthly and drawdown counts start that day: an earlier account's
                fills in the same broker log do not count
  direction     the max losses of today's still-open entries on the same side
                (longs, or shorts) plus this one over max_same_side_risk_inr
                (1,000): three longs in three sectors still fall together
  sector        max_entries_per_sector (2) entries in one NSE industry today
                (trader/sectors.json, from NSE's Nifty 500 list), this batch included
  market event  (skip_market_event_days, on) a MARKET event today in trader/events.json
                (RBI policy, the Union Budget, election results): no entries at all
  ex-date       (skip_ex_dates, on) the stock goes ex-dividend, ex-split or ex-bonus today
  index         (max_index_move_pct, 3) Nifty 50 (^NSEI in trader/prices.json) has moved
                3 % or more from yesterday's close; 10 % is the market-wide circuit breaker
  special       a special session on a closed day (Diwali Muhurat trading): not traded
  results       (skip_results_days, on) the stock's results day in trader/events.json, or
                the trading day after it (results out after the close move the next open)
  expiry        (skip_expiry_days, off: a warning instead) Nifty's weekly F&O expiry,
                Tuesday or the trading day before a Tuesday holiday
  surveillance  (block_surveillance, on) the stock is on NSE's ASM or GSM list in
                trader/surveillance.json (trader-scanner: scan.py surveillance)
  news          (skip_on_news, off) a headline on the stock in the last news_hours (24)
                tagged halt, risk or legal (news_block_tags) by trader-news: a trading halt,
                a fraud, a SEBI probe. Read for the orders' stocks (--news-offline DIR: saved feeds).
                Free feeds fail: then a warning, and the entry goes ahead, live or paper
  band          the entry is within 1% of the stock's upper price band (NSE
                circuit limit: 2, 5, 10 or 20% from the previous close, from
                trader/bands.json, written by trader-scanner's universe): at the
                band, sellers vanish and the stock can lock

Charges are Zerodha's equity intraday rates on the NSE (see trader-budget);
"charges" in the config overrides them. A stop below the lower band, and a
product other than MIS (intraday), are warnings.

Exit code 0 when every order passes, 1 when any order is blocked.
The verdicts go to trader/state/risk.json with a fingerprint of each order,
so trader-broker only shows an order as ready if THIS exact order passed today.
"""

import argparse
import datetime
import json
import os
import re
import sys
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import tradercore  # noqa: E402  (core/: the shared clock, calendar, charges and files)
from tradercore import (  # noqa: E402
    as_float as _f, inr_keys)
from riskbase import (  # noqa: E402
    DEFAULTS, RiskError, money, news_settings, parse_now, parse_utc, read_json,
    to_ist)
from daylimits import (  # noqa: E402
    limits_snapshot)
from livegate import (  # noqa: E402
    GUARDIAN_FILE, load_events)
from riskday import _day  # noqa: E402
from orderrules import ENTRY_RULES, ORDER_RULES, _duplicates, _order, _settle  # noqa: E402


# The live lock. Deliberately a constant in the code, not a config key: a bad afternoon should not be able to
# switch it off. Live entries need trader-broker's forward test to have PASSED, on the shadow replay AND on
# your own paper trades, with both verdicts no older than FORWARD_FRESH_DAYS.
# The day's limits hold all day: a limit loosened after the first check of the day waits for the next day.
# "low": a lower value is stricter (0 or none is off, the loosest); "high": higher is stricter;
# True / False: that value is the stricter one.


# ---------------------------------------------------------------- the check


def check(orders, cfg, portfolio=None, prices=None, state=None, today=None, now=None, price_times=None,
          bands=None, prev_close=None, sectors=None, events=None, surveillance=None, forward=None, morning=None,
          stop=None, guardian=None, ticks=None, news=None):
    """Pure function. Returns {"results": [...], "pass": n, "block": n, "warnings": [...]}.

    now          naive UTC (default: the real clock); its IST date is "today"
    price_times  {SYM: naive UTC time of that price}; None = every price counts as fresh
    bands        {SYM: band percent, or None for no band}, from trader/bands.json
    prev_close   {SYM: previous close}, from trader/prices.json
    ticks        {SYM: NSE tick} from Kite's instrument list (trader/state/ticks.json): a price off it is blocked;
                 on a live account a dict without the stock blocks its entry (main passes {} when there is no
                 list this month); None (the default) checks nothing
    sectors      {SYM: industry}, from trader/sectors.json
    events       {SYM: [(date, what)]}, from trader/events.json (results dates)
    surveillance {"symbols": {SYM: list}, "updated": date}, from trader/surveillance.json
    forward      trader-broker's forward test (trader/forward.json): its verdicts unlock live trading
    morning      {"date", "limits"}: the limits at the day's first check (trader/state/limits.json)
    stop         the stop switch's reason; None reads trader/STOP (stop_reason), False ignores it
    guardian     the live guardian's heartbeat (trader/state/guardian.json): live entries need it armed and alive
    news         {SYM: {"items": [{"time", "title", "source", "tags"}], "error": text or None}}, from trader-news's
                 entry_check, for the stocks being entered; None = not looked up (a warning when skip_on_news is on)

    How. _day works out what the whole batch is checked against, once. Then each order runs through ORDER_RULES
    (every order) and, for an entry, ENTRY_RULES, in that order: each rule adds reasons, warnings and notes, and
    the order of the tables is the order they are reported in. An entry-only reason ("later") blocks an entry
    and is only a warning for an exit. A PASS changes the account and the day's counts for the orders after it."""
    d = _day(cfg, portfolio, prices, state, today, now, price_times, bands, prev_close, sectors, events,
             surveillance, forward, morning, stop, guardian, ticks, news)
    results = []
    for i, o in enumerate(orders, 1):
        x = _order(i, o)
        for rule in ORDER_RULES:
            rule(x, d)
        if x.kind == "entry" and x.side in ("buy", "sell"):
            for rule in ENTRY_RULES:
                rule(x, d)
        _duplicates(x, d, results)
        results.append(_settle(x, d))
    return {
        "date": d.today,
        "now_ist": d.now_ist.strftime("%Y-%m-%d %H:%M"),
        "paper": bool(d.c.get("paper", True)),
        "results": results,
        "pass": sum(1 for r in results if r["verdict"] == "PASS"),
        "block": sum(1 for r in results if r["verdict"] == "BLOCK"),
        "warnings": d.top_warn,
        "cash_after": round(d.acct["cash"], 2),
        "leverage": d.lev,
        "today": {"orders_placed": d.count_today, "entries_placed": len(d.entries_today),
                  "loss_at_risk": round(d.loss_today, 2)},
    }


# ---------------------------------------------------------------- entries only


# The rules, in the order they run and report. Every order: ORDER_RULES. An entry (a buy, or a sale that opens or
# adds to a short) also ENTRY_RULES. Then the duplicate and daily-order checks, which count the batch so far.


def report(res):
    lines = []
    for w in res["warnings"]:
        lines.append("WARNING: " + w)
    if res["warnings"]:
        lines.append("")
    for r in res["results"]:
        lines.append("%-5s #%d %s %s %s, %s" % (r["verdict"], r["index"], r["side"], r["symbol"], r["amount"],
                                                r["kind"]))
        for x in r.get("info", []):
            lines.append("          " + x)
        for x in r["reasons"]:
            lines.append("        - " + x)
        for x in r["warnings"]:
            lines.append("        ~ " + x)
    lines.append("")
    lines.append("%d passed, %d blocked at %s IST. Cash after the passed orders: %s (%s account)."
                 % (res["pass"], res["block"], res["now_ist"], money(res["cash_after"]),
                    "paper" if res["paper"] else "LIVE"))
    if res["block"]:
        lines.append("Blocked orders do not go to the broker. Fix the order or your rules, then check again.")
    else:
        lines.append("Every order passed. trader-broker still asks you yes or no for each one.")
    lines.append("Education and tooling, not financial advice.")
    return "\n".join(lines)


def load_prev_close(pdoc):
    """prices.json detail[SYM].prev_close -> {SYM: previous close}."""
    out = {}
    for s, d in ((pdoc or {}).get("detail") or {}).items():
        if isinstance(d, dict) and _f(d.get("prev_close")):
            out[str(s).upper()] = _f(d["prev_close"])
    return out


def load_bands(doc):
    """bands.json {"bands": {SYM: 2 | 5 | 10 | 20 | null}} -> {SYM: band or None}."""
    if not isinstance(doc, dict):
        return {}
    bands = doc.get("bands", doc)
    out = {}
    for s, b in (bands if isinstance(bands, dict) else {}).items():
        out[str(s).upper()] = _f(b)
    return out


def load_prices(pdoc):
    """prices.json -> ({SYM: price}, {SYM: price time as naive UTC or None}).

    The price time is the quote's own time (detail.time), else when it was fetched
    (detail.fetched), else the file's as_of."""
    if not isinstance(pdoc, dict):
        return {}, {}
    prices = pdoc.get("prices", pdoc)
    if not isinstance(prices, dict):
        return {}, {}
    out, times = {}, {}
    as_of = parse_utc(pdoc.get("as_of"))
    detail = pdoc.get("detail") or {}
    for s, p in prices.items():
        if _f(p) is None:
            continue
        s = str(s).upper()
        out[s] = float(p)
        d = detail.get(s) or {}
        times[s] = parse_utc(d.get("time")) or parse_utc(d.get("fetched")) or as_of
    return out, times


def _headlines(orders, cfg, morning, now, a):
    """The news rule's input for the orders' stocks (trader-news's entry check), when skip_on_news is on today
    (the config's, or this morning's held switch); None when it is off. A feed that fails is the rule's warning."""
    held = (morning or {}).get("limits") or {}
    c = dict(DEFAULTS, **inr_keys(cfg or {}))
    if not (c.get("skip_on_news") or held.get("skip_on_news")):
        return None
    syms = sorted({str(o.get("symbol", "")).upper() for o in orders if isinstance(o, dict) and o.get("symbol")})
    tradercore.use("trader-news")
    import news  # noqa: E402  (trader-news: only when the rule is on)
    names = news.names_from_universe(a.universe)
    hours = max(news_settings(c)[0], news_settings(held)[0] if held.get("news_hours") else 0)
    try:
        return news.entry_check({s: names.get(s) for s in syms}, now.replace(tzinfo=datetime.timezone.utc), hours,
                                news.Fetcher(offline=a.news_offline, timeout=8))
    except Exception as e:  # noqa: BLE001  (a defensive check: whatever went wrong, the rule warns)
        return {s: {"items": [], "error": "%s: %s" % (type(e).__name__, e)} for s in syms}


def main(argv=None):
    ap = argparse.ArgumentParser(description="Check proposed orders against your limits (trader-risk).")
    ap.add_argument("--orders", default="trader/orders.json")
    ap.add_argument("--config", default="trader/config.json")
    ap.add_argument("--portfolio", default="trader/portfolio.json",
                    help="your account; if missing, a fresh account funded with the budget")
    ap.add_argument("--prices", default="trader/prices.json")
    ap.add_argument("--state", default="trader/state/broker.json", help="what trader-broker placed today")
    ap.add_argument("--bands", default="trader/bands.json", help="NSE price bands (trader-scanner: scan.py universe)")
    ap.add_argument("--sectors", default="trader/sectors.json", help="each stock's NSE industry, for the sector cap")
    ap.add_argument("--events", default="trader/events.json", help="results dates (trader-analyst: results.py event)")
    ap.add_argument("--surveillance", default="trader/surveillance.json",
                    help="NSE's ASM and GSM lists (trader-scanner: scan.py surveillance)")
    ap.add_argument("--guardian", default=GUARDIAN_FILE, help="the live guardian's heartbeat (guardian.py)")
    ap.add_argument("--ticks", default=tradercore.TICKS_FILE,
                    help="each NSE stock's tick from Kite's instrument list (the guardian writes it)")
    ap.add_argument("--forward", default="trader/forward.json",
                    help="trader-broker's forward test: its verdicts unlock live trading")
    ap.add_argument("--limits-state", default="trader/state/limits.json",
                    help="the day's first limits: loosening waits for the next day")
    ap.add_argument("--news-offline", metavar="DIR", help="trader-news's saved feeds instead of the web (the tests)")
    ap.add_argument("--universe", default="trader/universe.txt", help="company names for the news search")
    ap.add_argument("--now", help="pretend it is this IST time, e.g. \"2026-11-05 09:40\"")
    ap.add_argument("--today", help="YYYY-MM-DD (default: today in India)")
    ap.add_argument("--out", default="trader/state/risk.json", help="where the verdicts are recorded")
    ap.add_argument("--no-write", action="store_true", help="do not record the verdicts")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        now = parse_now(a.now)
        if a.today and not re.match(r"^\d{4}-\d{2}-\d{2}$", a.today):
            raise RiskError("--today wants a date like 2026-11-05")
        doc = read_json(a.orders, "orders file (run trader-budget first)")
        orders = doc.get("orders", doc) if isinstance(doc, dict) else doc
        if not isinstance(orders, list) or not orders:
            raise RiskError("no orders in %s" % a.orders)
        cfg = read_json(a.config, "config", required=False) or {}
        portfolio = read_json(a.portfolio, "portfolio", required=False)
        pdoc = read_json(a.prices, "prices", required=False) or {}
        prices, times = load_prices(pdoc)
        state = read_json(a.state, "broker state", required=False)
        bands = load_bands(read_json(a.bands, "price bands", required=False))
        sdoc = read_json(a.sectors, "sectors", required=False) or {}
        today = a.today or to_ist(now).date().isoformat()
        morning = read_json(a.limits_state, "the day's limits", required=False)
        if not morning or morning.get("date") != today:
            c0 = dict(DEFAULTS)
            c0.update(inr_keys(cfg or {}))
            morning = {"date": today, "limits": limits_snapshot(c0)}
            if not a.no_write:
                tradercore.write_json(a.limits_state, morning)   # the day's held limits: whole or not at all
        res = check(orders, cfg, portfolio, prices, state, a.today, now, times, bands, load_prev_close(pdoc),
                    sdoc.get("sectors", sdoc) if isinstance(sdoc, dict) else {},
                    load_events(read_json(a.events, "events", required=False)),
                    read_json(a.surveillance, "surveillance lists", required=False),
                    read_json(a.forward, "forward test", required=False), morning,
                    guardian=read_json(a.guardian, "guardian heartbeat", required=False),
                    ticks=tradercore.kite_ticks(a.ticks, today) or ({} if cfg.get("paper") is False else None),
                    news=_headlines(orders, cfg, morning, now, a))
        if pdoc.get("as_of"):
            res["prices_as_of"] = pdoc["as_of"]
        if not a.no_write:
            d = os.path.dirname(a.out)
            if d:
                os.makedirs(d, exist_ok=True)
            rec = dict(res)
            rec["checked_at"] = datetime.datetime.now(datetime.timezone.utc).replace(
                microsecond=0, tzinfo=None).strftime("%Y-%m-%dT%H:%M:%SZ")
            rec["orders_file"] = a.orders
            tradercore.write_json(a.out, rec)
    except RiskError as e:
        print("check.py: %s" % e, file=sys.stderr)
        return 1
    print(json.dumps(res, indent=2) if a.json else report(res))
    return 1 if res["block"] else 0


if __name__ == "__main__":
    sys.exit(main())
