"""What must hold before live money: the forward test's pass, the size ramp, and nothing left unexplained.

live_gate opens live trading only on a forward test that passed and is fresh; live_ramp sizes it up one block of
good trades at a time; missing_fills and guardian_state refuse a day with an unrecorded fill or a guardian that has
gone quiet; stop_reason reads the stop switch; load_events and expiry_day mark the days to stand aside."""

import datetime
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
from daylimits import closed_trades  # noqa: E402
from riskbase import (  # noqa: E402
    CALENDAR_YEARS, CHARGES_READ, EXPIRY_WEEKDAY, FORWARD_FRESH_DAYS, LIVE_STOP_R, RAMP, RAMP_BLOCK, _num, rec_day,
    to_ist)
from tradercore import as_float as _f, trading_day  # noqa: E402


def live_gate(forward, today):
    """(open, why). Live entries need a PASSED forward test on the shadow replay and on paper, both fresh."""
    if not forward:
        return False, "no forward test (trader/forward.json): freeze a rule with forward.py start and prove it"
    v = forward.get("verdicts") or {}
    bad = []
    d_today = datetime.date.fromisoformat(today)
    for kind in ("shadow", "paper"):
        x = v.get(kind) or {}
        if x.get("state") != "passed":
            bad.append("%s %s" % (kind, x.get("state") or "not run"))
        elif x.get("gate") != "sequential":
            bad.append("%s passed the old 40-trade gate, which is too small to tell a small edge from luck: "
                       "freeze a new test (forward.py start) and pass the sequential gate" % kind)
        elif (d_today - datetime.date.fromisoformat(x["date"])).days > FORWARD_FRESH_DAYS:
            bad.append("%s passed on %s, over %d days ago: run forward.py status again" % (kind, x["date"],
                                                                                          FORWARD_FRESH_DAYS))
    if bad:
        return False, "the forward test has not passed (%s)" % ", ".join(bad)
    return True, ""


def live_ramp(forward, state, today, rates=None):
    """Live size and the live stop. Live trades since the forward test passed, in 20-trade blocks: each block
    whose average R (after charges, over the max loss approved for it) stays at or above the backtest's low end
    moves the size up a step, 25 % -> 50 % -> 100 %. A block under it, or the live trades falling LIVE_STOP_R from
    their best, stops live entries."""
    v = (forward or {}).get("verdicts") or {}
    since = max([x.get("passed_on") or "" for x in (v.get("shadow") or {}, v.get("paper") or {})] or [""])
    low = ((forward or {}).get("expected") or {}).get("low")
    low = 0.0 if low is None else max(low, 0.0)
    planned = {}       # (day, symbol) -> the max losses approved that day, in order: one per round trip
    approved = [r for r in (state or {}).get("orders", []) if r.get("status") == "approved"
                and r.get("kind", "entry") == "entry" and _f(r.get("max_loss")) and not r.get("paper")]
    for r in sorted(approved, key=lambda r: (rec_day(r), str(r.get("at") or ""))):
        planned.setdefault((rec_day(r), str(r.get("symbol", "")).upper()), []).append(_f(r["max_loss"]))
    live_state = {"orders": [r for r in (state or {}).get("orders", []) if not r.get("paper")]}
    rs, used = [], {}
    for d, sym, net in closed_trades(live_state, since or "0000", today, rates):
        mls = planned.get((d, sym)) or []
        k = used.get((d, sym), 0)
        used[(d, sym)] = k + 1
        ml = mls[min(k, len(mls) - 1)] if mls else None      # a round trip past the approvals: the last one's
        if ml:
            rs.append(net / ml)
    stage, stop = 0, None
    for b in range(len(rs) // RAMP_BLOCK):
        block = rs[b * RAMP_BLOCK:(b + 1) * RAMP_BLOCK]
        avg = sum(block) / len(block)
        if avg < low - 1e-9:
            stop = ("live trades %d to %d averaged %+.2f R, under the backtest's low end %+.2f R"
                    % (b * RAMP_BLOCK + 1, (b + 1) * RAMP_BLOCK, avg, low))
            break
        stage += 1
    cum = peak = worst = 0.0
    for r in rs:
        cum += r
        peak = max(peak, cum)
        worst = max(worst, peak - cum)
    if not stop and worst >= LIVE_STOP_R - 1e-9:
        stop = "the live trades fell %.1f R from their best, past %.0f R" % (worst, LIVE_STOP_R)
    return {"trades": len(rs), "stage": stage, "factor": RAMP[min(stage, len(RAMP) - 1)], "stop": stop,
            "since": since, "R": [round(x, 4) for x in rs]}


def staleness(d):
    """Warnings for the dates this pack has to be told: next year's NSE holidays (published in December) and
    the broker's charges (checked once a year)."""
    out = []
    if d.month == 12 and d.year + 1 not in CALENDAR_YEARS:
        out.append("NSE publishes %d's trading holidays in December: add them to \"holidays\" in core/nse.json "
                   "and %d to \"calendar_years\" before 1 January"
                   % (d.year + 1, d.year + 1))
    age = (d - datetime.date.fromisoformat(CHARGES_READ)).days
    if age > 365:
        out.append("the charges were read from zerodha.com/charges on %s, %d days ago: check them, and the "
                   "\"charges\" in trader/config.json" % (CHARGES_READ, age))
    return out


def expiry_day(d):
    """True when d is Nifty's weekly F&O expiry: a trading day with no trading day between it and the next
    expiry weekday (Tuesday). So the Tuesday itself, or the Monday when the Tuesday is a holiday."""
    if not trading_day(d)[0]:
        return False
    gap = (EXPIRY_WEEKDAY - d.weekday()) % 7
    return all(not trading_day(d + datetime.timedelta(days=i))[0] for i in range(1, gap + 1))


def previous_trading_day(d):
    d -= datetime.timedelta(days=1)
    for _ in range(10):
        if trading_day(d)[0]:
            return d
        d -= datetime.timedelta(days=1)
    return d
EX_WORDS = re.compile(r"\bex[- ]|dividend|split|bonus|rights|demerger", re.I)


def event_kind(sym, what, kind=None):
    if kind in ("results", "ex-date", "market"):
        return kind
    if str(sym).upper() in ("MARKET", "*"):
        return "market"
    return "ex-date" if EX_WORDS.search(str(what or "")) else "results"


def load_events(doc):
    """trader/events.json -> {SYM: [(date, what, kind)]}; the whole market's events under "MARKET".
    {"events": [{"symbol", "date", "what", "kind"}]} or {SYM: [dates]}. kind: results (the default),
    ex-date (dividend, split, bonus: told from the words when not given) or market (symbol MARKET)."""
    out = {}
    if not doc:
        return out
    rows = doc.get("events") if isinstance(doc, dict) and "events" in doc else None
    if rows is None and isinstance(doc, dict):
        rows = [{"symbol": k, "date": d} for k, v in doc.items() for d in (v if isinstance(v, list) else [v])]
    for r in rows or []:
        if isinstance(r, dict) and r.get("symbol") and re.match(r"^\d{4}-\d{2}-\d{2}$", str(r.get("date", ""))):
            sym = str(r["symbol"]).upper()
            sym = "MARKET" if sym == "*" else sym
            what = r.get("what") or ("market event" if sym == "MARKET" else "results")
            out.setdefault(sym, []).append((str(r["date"]), what, event_kind(sym, what, r.get("kind"))))
    return out
FILL_LOOKBACK = 5          # trading days back that the log is checked for live fills it never got
DONE_STATUSES = ("denied", "failed", "declined")


def missing_fills(state, today, days=FILL_LOOKBACK):
    """[(date, symbol, what)]: live trades on the last `days` trading days before today that the log cannot account
    for. Kite only gives today's trades, so a day nobody synced (ticket.py sync, or the armed guardian) loses its
    fills, and the daily, weekly, streak and drawdown limits then count less than was lost.
      - a live entry approved that day, not later denied, failed or declined, with no live fill of that stock that
        day and no "no-fill" record for it (ticket.py nofill)
      - a day's live intraday fills of a stock that do not net to flat: an exit is not logged"""
    rows = (state or {}).get("orders", [])
    span, d = set(), datetime.date.fromisoformat(today)
    for _ in range(days):
        d = previous_trading_day(d)
        span.add(d.isoformat())
    last = {}
    for r in rows:
        if r.get("fingerprint") and rec_day(r) in span and r.get("status") in ("approved", "placed") + DONE_STATUSES:
            last[(rec_day(r), r["fingerprint"])] = r
    entries = {}
    for r in rows:
        if (r.get("status") == "approved" and rec_day(r) in span and r.get("kind", "entry") == "entry"
                and not r.get("paper") and r.get("fingerprint")):
            if last.get((rec_day(r), r["fingerprint"]), r).get("status") not in DONE_STATUSES:
                entries.setdefault((rec_day(r), str(r.get("symbol", "")).upper()), r)
    filled, net, cleared = set(), {}, set()
    for r in rows:
        day, sym = rec_day(r), str(r.get("symbol", "")).upper()
        if day not in span:
            continue
        if r.get("status") == "no-fill":
            cleared.add((day, sym))
        if r.get("status") != "filled" or r.get("paper"):
            continue
        filled.add((day, sym))
        if str(r.get("product") or "MIS").upper() != "CNC":
            q = _f(r.get("qty")) or 0
            net[(day, sym)] = net.get((day, sym), 0.0) + (q if r.get("side") == "buy" else -q)
    out = []
    for (day, sym), r in sorted(entries.items()):
        if (day, sym) not in filled and (day, sym) not in cleared:
            out.append((day, sym, "the %s entry was approved but no live fill is logged" % r.get("side", "buy")))
    for (day, sym), q in sorted(net.items()):
        if abs(q) > 1e-9 and (day, sym) not in cleared:
            out.append((day, sym, "the logged fills leave %s shares %s: an exit is not logged"
                        % (_num(abs(q)), "long" if q > 0 else "short")))
    return sorted(out)


def missing_fills_text(gaps):
    return ("fills missing from the log (%s). Kite only gives today's trades: add each from Zerodha Console's "
            "tradebook with ticket.py fill --date DAY, or, if it never filled, ticket.py nofill --symbol SYM --date "
            "DAY. Until then the loss limits may count less than was lost"
            % "; ".join("%s %s: %s" % g for g in gaps))
GUARDIAN_FILE = os.path.join("trader", "state", "guardian.json")
GUARDIAN_STALE = 60        # seconds: a guardian that has not checked in for this long is not guarding anything


def guardian_state(doc, now_utc, stale=GUARDIAN_STALE):
    """(ok, why) from the live guardian's heartbeat (trader-broker's guardian.py, trader/state/guardian.json): ok
    only when it is ARMED, checked in within `stale` seconds, and its last pass did not fail."""
    if not doc:
        return False, "the guardian has not run (no %s): start it with guardian.py run --arm" % GUARDIAN_FILE
    try:
        alive = datetime.datetime.strptime(str(doc.get("alive")), "%Y-%m-%d %H:%M:%S")   # IST wall clock
    except ValueError:
        return False, "the guardian's heartbeat has no time in it"
    age = (to_ist(now_utc) - alive).total_seconds()
    if doc.get("stopped"):
        return False, "the guardian stopped at %s (%s)" % (alive.strftime("%H:%M:%S"), doc["stopped"])
    if age > stale:
        return False, "the guardian last checked in %d seconds ago (%s), over %d: it is not running" % (
            age, alive.strftime("%Y-%m-%d %H:%M:%S"), stale)
    if not doc.get("armed"):
        return False, "the guardian is running as a dry run, not armed (guardian.py run --arm)"
    if doc.get("error"):
        return False, "the guardian's last pass failed: %s" % str(doc["error"])[:160]
    return True, "the guardian is armed and checked in %d seconds ago" % max(age, 0)
STOP_FILE = os.path.join("trader", "STOP")   # the stop switch: while this file exists, no new entries


def stop_reason(path=None):
    """The stop switch (core/trader.py stop): a file whose presence blocks every new entry, paper or live, until it
    is removed (trader.py resume). Exits are never blocked. None when the switch is off."""
    path = path or STOP_FILE
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            why = " ".join(fh.read().split())[:200]
    except OSError:
        why = ""
    return "stop switch: %s is there%s: no new entries until it is removed (trader.py resume)" % (
        path, (" (%s)" % why) if why else "")
