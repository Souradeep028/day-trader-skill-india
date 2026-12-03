#!/usr/bin/env python3
"""The paper autopilot for trader-broker: trades the frozen rule on PAPER, all day, with nobody at the keyboard.
Standard library only.

    python3 autopilot.py run --once            # one pass: run it every 5 minutes, 9:20 to 15:20 IST (cron below)
    python3 autopilot.py run --once --now "2026-11-05 10:05" --offline DIR   # a pass at a past moment (the tests)

Before anything: today's pre-flight (preflight.py: GO or NO-GO). On a NO-GO no new trade is taken all day,
while open positions are still managed; when nobody ran the pre-flight this morning, the first pass runs it.
The day's limits recorded then hold all day, as trader-risk holds them.

Each pass, on the bars that have CLOSED by now (Yahoo's 5-minute bars):
  1. exits    each open autopilot position: the first closed bar that reaches its stop (first) or its target
              fills it there (a stop that gaps fills at the bar's open, less a tick); at the flat-by bar
              (15:05, closing 15:10) anything still open is closed at that bar's close, less a tick
  2. entries  the frozen rule in trader/forward.json (forward.py start), with its filter, on every stock on
              --watchlist: a signal on the last closed bar or the one before (a pass that was missed longer is
              not chased) becomes an order, sized by trader-timemachine's edge.py exactly as the shadow test
              sizes it, and goes through EVERY trader-risk check (limits, cool-off, sector, direction, results
              days, events, the index move, surveillance, the window, and with "skip_on_news" the stock's
              headlines, read from trader-news before the broker log is locked). A PASS fills on paper at the entry; a
              BLOCK is logged and skipped. At most the test's paper_per_day (3), the earliest first.
  3. records  the approval (reply "autopilot (paper)"), the fills with their charges, and the open stop and
              target, in trader-broker's log and the paper portfolio, so ticket.py journal, forward.py status
              and daily.py see them like any paper trade, and the forward test's PAPER verdict comes from them.

OFF SWITCH. With "paper_autopilot": false in trader/config.json every pass does nothing: the frozen rule is then
judged by the shadow replay alone (forward.py shadow, after the close, in the daily report), so the machine does
not need to stay awake from 9:15 to 15:30. The pre-flight and the daily report know it is off.

PAPER ONLY. With "paper": false in trader/config.json it refuses to run: a live order always needs your own
yes in the chat, one order at a time, and Kite's own approval of it. The autopilot never talks to a broker.

Run it from your trading folder (the one with trader/), every 5 minutes on market days, a minute after each
bar closes (Yahoo needs a moment to post it), for example with cron, in India time whatever the machine's:
    CRON_TZ=Asia/Kolkata
    1-59/5 9-15 * * 1-5  cd ~/trading && python3 /path/to/trader-broker/autopilot.py run --once >> trader/autopilot.log 2>&1
A bar only counts once Yahoo's last trade is past its close. Entries fill at the price when the pass runs, not the
signal bar's close, and the difference is kept as slippage. Every market fill (the entry, a stop, the flat-by) pays
the frozen test's slippage_bp basis points and a tick, exactly as the shadow replay charges it (forward.py start
--fills realistic, 3 bp by default; 0 bp for a test frozen with --fills close): paper is never kinder than the shadow.
Passes never overlap (a lock file). Each holds the broker log's lock (trader/state/broker.lock, which ticket.py's
writing commands take too) from reading the log to its last write, so a record ticket.py writes during a pass is
never lost. Each leaves a heartbeat (trader/state/autopilot.json) for the daily report and the pre-flight.
It exits at once outside 9:15 to 15:30 and on NSE holidays. Same prices, same rule and same order of passes
give the same trades as the shadow replay, except where a risk check blocks one. Not financial advice.
"""

import argparse
import datetime
import json
import os
import statistics
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import tradercore  # noqa: E402  (core/: the shared clock, calendar, charges and files)
tradercore.use("trader-risk", "trader-timemachine")
import ticket  # noqa: E402
import forward  # noqa: E402
import check  # noqa: E402
import daylimits  # noqa: E402
import preflight  # noqa: E402

import edge  # noqa: E402  (trader-timemachine: the same trades as the backtest)
import replay  # noqa: E402  (trader-timemachine: the replay's ticks and fills)
import autonews  # noqa: E402  (this folder's: the headlines for trader-risk's news rule, when it is on)
OPEN_MIN = 9 * 60 + 15
FRESH_BARS = 2
REPLY = "autopilot (paper)"
STATE_WAIT = 60.0   # seconds a pass waits for the broker log while a ticket.py command writes it


class AutopilotError(Exception):
    pass


def closed_bars(now_ist):
    """How many 5-minute bars of today's session have closed by now (the 9:15 bar closes at 9:20)."""
    m = now_ist.hour * 60 + now_ist.minute - OPEN_MIN
    return max(0, min(75, m // 5))


SETTLE = 60         # seconds after a bar's close before its prices count, when Yahoo gives no data time
SPIKE = 0.08        # a 5-minute bar 8 % or more away from the bar before is a bad print until confirmed
BACK = 0.02         # ... and is one when the next bar is back within 2 % of the bar before it
PROBLEMS = []       # this pass's warnings, for the heartbeat
NET_BUDGET = 150.0  # seconds into a pass after which the open positions are not tried again (slow timeouts must
                    # not push the pass past its 5 minutes, or the lock skips the next one)
NET_WAIT = 20.0     # seconds a pass waits after a network failure before it tries again (2026-12-02 10:31: one
                    # pass lost its name lookups; every chart failed and two open positions went unchecked)
LAG = {}            # this pass's data lag (seconds behind the clock of Yahoo's last trade), for the heartbeat


def clean_bars(bars, n):
    """(bars, n) with Yahoo's bad prints taken out of one day's bars {slot: (o, h, l, c, v)}. A bar whose high,
    low or close is SPIKE or more from the close before it, while the next bar is back within BACK of that
    close, never happened: it is replaced by a flat bar at the close before, so a stop or an entry cannot
    come from it. A jump like that on the last finished bar waits a bar for its confirmation (n - 1)."""
    out = dict(bars)
    bad = []
    for k in sorted(out):
        if k >= n or k - 1 not in out:
            continue
        prev = out[k - 1][3]
        o, h, l, c, v = out[k]
        far = max(abs(h / prev - 1), abs(l / prev - 1), abs(c / prev - 1)) >= SPIKE
        if not far:
            continue
        if k + 1 < n and k + 1 in out:
            if abs(out[k + 1][3] / prev - 1) < BACK:
                out[k] = (prev, prev, prev, prev, 0)
                bad.append(k)
        elif k == n - 1:
            n -= 1                                              # wait for the next bar to confirm it
    return out, n, bad


def chart_meta(text):
    try:
        return json.loads(text)["chart"]["result"][0].get("meta") or {}
    except (ValueError, KeyError, TypeError, IndexError):
        return {}


def settled(text, now_utc, n_clock, day):
    """How many of the day's bars are really finished: closed by the clock AND posted by Yahoo (its last trade,
    meta.regularMarketTime, at or after the bar's close). A bar Yahoo is still filling in has a partial high,
    low and close, which the backtest never saw."""
    meta = chart_meta(text)
    stamp = meta.get("regularMarketTime")
    now_ts = (now_utc - datetime.datetime(1970, 1, 1)).total_seconds()
    open_ts = (tradercore.ist_to_utc(datetime.datetime.fromisoformat(day + " 09:15"))
               - datetime.datetime(1970, 1, 1)).total_seconds()
    upto = (stamp if stamp else now_ts - SETTLE)
    n = 0
    while n < n_clock and open_ts + 300 * (n + 1) <= min(upto, now_ts):
        n += 1
    return n


def live_price(text, days, day, n, offline):
    """The price an order sent now would meet: Yahoo's last trade online; the last finished bar's close offline
    (a saved chart's last trade is the end of its data, not this moment)."""
    meta = chart_meta(text)
    if not offline and meta.get("regularMarketPrice"):
        return float(meta["regularMarketPrice"])
    bars = days.get(day) or {}
    k = max((x for x in bars if x < n), default=None)
    return bars[k][3] if k is not None else None


MAX_LAG = 180       # seconds: Yahoo's last trade older than this while the market is open is stale data


def lag_seconds(text, now_utc):
    """How old Yahoo's last trade is, or None when it does not say."""
    stamp = chart_meta(text).get("regularMarketTime")
    if not stamp:
        return None
    return (now_utc - datetime.datetime(1970, 1, 1)).total_seconds() - stamp


def minutes_of(text, day):
    """A 1-minute chart -> {minute since 9:15: (o, h, l, c)} for one day."""
    try:
        r = json.loads(text)["chart"]["result"][0]
    except (ValueError, KeyError, TypeError, IndexError):
        return {}
    q = ((r.get("indicators") or {}).get("quote") or [{}])[0]
    out = {}
    for i, t in enumerate(r.get("timestamp") or []):
        vals = [(q.get(k) or [None] * (i + 1))[i] if i < len(q.get(k) or []) else None
                for k in ("open", "high", "low", "close")]
        if t is None or t % 60 or None in vals:
            continue
        local = tradercore.ist_of_epoch(int(t))
        if local.date().isoformat() != day:
            continue
        m = local.hour * 60 + local.minute - OPEN_MIN
        if 0 <= m < 375:
            out[m] = tuple(round(v, 2) for v in vals)
    return out


def exit_in(bar5, slot, minutes, leg, long, slip, tick, bp=0.0):
    """Does this 5-minute bar take the position out, and how? With the bar's 1-minute bars, minute by minute:
    the stop (an SL-M at the broker) fills at the stop, or at the minute's open when it gapped through, a tick
    worse; the target (a resting LIMIT) only fills when the price trades THROUGH it by a tick, since a touch
    does not fill a queue that formed before you. Without 1-minute bars, the 5-minute bar decides, stop first.
    A stop is a market order once triggered: it pays bp basis points as well, as in the shadow (replay.exit_on).
    Returns (outcome, price, minute or None) or None."""
    f = float(bp or 0) / 1e4
    o5, h5, l5, c5, v5 = bar5
    stop, target = leg["stop"], leg["target"]
    through = (target + tick) if long else (target - tick)
    if not ((l5 <= stop or h5 >= target) if long else (h5 >= stop or l5 <= target)):
        return None
    mins = [minutes.get(5 * slot + i) for i in range(5)]
    if all(m is not None for m in mins):
        for i, (o, h, l, c) in enumerate(mins):
            if (l <= stop) if long else (h >= stop):
                px = (replay.tick_down(min(stop, o) * (1 - f) - slip * tick, tick) if long
                      else replay.tick_up(max(stop, o) * (1 + f) + slip * tick, tick))
                return "stop", px, 5 * slot + i
            if (h >= through) if long else (l <= through):
                return "target", target, 5 * slot + i
        return None
    if (l5 <= stop) if long else (h5 >= stop):
        return "stop", (replay.tick_down(min(stop, o5) * (1 - f) - slip * tick, tick) if long
                        else replay.tick_up(max(stop, o5) * (1 + f) + slip * tick, tick)), None
    if (h5 >= through) if long else (l5 <= through):
        return "target", target, None
    return None


def exit_after_fill(bar5, slot, minutes, leg, long, slip, tick, bp, from_min):
    """The bar a market entry filled in: only what traded after the fill counts, and only the stop (as in the
    shadow, where the entry bar's order of high and low is unknown). With the bar's 1-minute bars, the minutes from
    the fill on, the fill's own minute by its close alone; without them, the whole bar, stop only
    (replay.exit_on first=True), the cautious side.
    Returns (outcome, price, minute or None) or None."""
    f = float(bp or 0) / 1e4
    stop = leg["stop"]
    mins = [(5 * slot + i, minutes.get(5 * slot + i)) for i in range(5) if 5 * slot + i >= from_min]
    if mins and all(m is not None for _, m in mins):
        for at, (o, h, l, c) in mins:
            first = at == from_min
            # the fill's own minute: its high and low may be from before the order, its close is after it
            lo, hi = (c, c) if first else (l, h)
            if (lo <= stop) if long else (hi >= stop):
                ref = stop if first else (min(stop, o) if long else max(stop, o))
                px = (replay.tick_down(ref * (1 - f) - slip * tick, tick) if long
                      else replay.tick_up(ref * (1 + f) + slip * tick, tick))
                return "stop", px, at
        return None
    r = replay.exit_on(bar5, leg, long, slip, tick, first=True)
    return (r[0], r[1], None) if r else None


def slippage_bp(test):
    """The basis points every market fill pays: the frozen test's own shadow fills, so paper and shadow match."""
    fills = (test or {}).get("fills") or {}
    if fills.get("model") == "realistic":
        return float(fills.get("slippage_bp", forward.SHADOW_FILLS["slippage_bp"]))
    return 0.0


def entry_fill(px, long, bp, slip, tick):
    """A market entry sent now: the price, bp basis points and slip ticks worse, on the tick (replay.entry_at's sum)."""
    f = float(bp or 0) / 1e4
    return replay.tick_up(px * (1 + f) + slip * tick, tick) if long else replay.tick_down(px * (1 - f) - slip * tick, tick)


def prev_close_of(days, today):
    """The last close of the session before today in {date: {slot: bar}}, or None. Yahoo's last 5-minute print;
    NSE's official close (the last half hour's average) differs from it by a few basis points at most."""
    before = sorted(d for d in days if d < today and days[d])
    if not before:
        return None
    bars = days[before[-1]]
    return bars[max(bars)][3]


def side_of(rule):
    return "buy" if rule["side"] == "long" else "sell"


def edge_cfg(cfg, state, rates):
    c = {"slippage_ticks": 1, "max_cost_pct": edge.MAX_COST_PCT, "charges": rates,
         "max_order": float(cfg.get("max_order_inr") or 75000)}
    pack = dict(check.DEFAULTS)
    pack.update(check.inr_keys(cfg))
    dd = tradercore.drawdown(state, check._f(pack.get("budget")), rates)
    c["max_loss"], c["drawdown_note"] = daylimits.max_loss_now(pack, dd)
    c["max_loss"] = float(c["max_loss"] or 500)
    c["stop_slippage_bp"] = float(pack.get("stop_slippage_bp") or 0)   # sized as trader-risk measures the loss
    c["first_slot"] = edge.hhmm_slot(pack.get("no_entries_before") or "09:30", "no_entries_before")
    c["last_entry_slot"] = edge.hhmm_slot(pack.get("no_entries_after") or "14:45", "no_entries_after")
    c["flat_slot"] = edge.hhmm_slot(pack.get("flat_by") or "15:10", "flat_by")
    return c


class _Pass(object):
    """One pass's working state, shared by its stages. state and legs are re-read from the broker log after each
    fill (ticket.py writes it), so a stage always reaches them through here, never through a copy of its own."""

    def __init__(self, **kw):
        self.__dict__.update(kw)


def one_pass(a, now_utc):
    """One pass at now_utc: returns the lines to print. The stages, in order: _ready (a session, a closed bar, the
    autopilot on and on paper), _morning (the pre-flight's GO and the day's held limits), _rule (the frozen test,
    the broker log, the sizing), _market (the bars that have closed, cleaned); then, holding the broker log's
    lock, _settle (the log read again), _entries and _exits. The charts are fetched before the lock is taken, so
    a pass holds it for well under a second, not the minute a slow feed takes: the guardian logging a live fill
    never waits on it."""
    now_ist = check.to_ist(now_utc)
    today = now_ist.date().isoformat()
    n, cfg, lines = _ready(a, now_ist, today)
    if lines:
        return lines
    p = _Pass(a=a, now_utc=now_utc, now_ist=now_ist, today=today, n=n, out=[])
    _morning(p, cfg)
    _rule(p)
    _market(p)
    autonews.before_lock(p, _fresh_signals)
    with ticket.state_lock(a.state, wait=STATE_WAIT):
        _settle(p)
        _entries(p)
        _exits(p)
        ticket.write_json(a.state, p.state)
    if not p.out:
        p.out.append("%s %s: nothing to do (%d bars closed)." % (today, now_ist.strftime("%H:%M"), n))
    return p.out


def _ready(a, now_ist, today):
    """(bars closed, config, None) when the pass has work, else (None, None, the lines saying why not)."""
    ok, why = tradercore.trading_day(now_ist.date())
    if not ok:
        return None, None, ["%s: no session today (%s)." % (today, why)]
    n = closed_bars(now_ist)
    if n < 1:
        return None, None, ["%s %s: the session has not closed a bar yet." % (today, now_ist.strftime("%H:%M"))]
    cfg = forward.read(a.config, "config", required=False) or {}
    if cfg.get("paper_autopilot", True) is False:
        return None, None, ["%s %s: the paper autopilot is off (\"paper_autopilot\": false in trader/config.json): "
                            "the shadow replay after the close judges the frozen rule."
                            % (today, now_ist.strftime("%H:%M"))]
    if not cfg.get("paper", True):
        raise AutopilotError("trader/config.json says \"paper\": false. The autopilot trades paper only: a live "
                             "order needs your yes in the chat, one at a time")
    return n, cfg, None


def _morning(p, cfg):
    """Today's pre-flight (entries only on a GO; run here if nobody ran it this morning) and the day's limits,
    which hold all day: a limit loosened after the morning waits until tomorrow. Sets p.pre, p.go, p.cfg,
    p.morning."""
    a, today = p.a, p.today
    paths = preflight.paths_of(a)
    pre = preflight.todays(paths, today)
    if pre is None:
        pre = preflight.run(p.now_utc, paths, a.offline)
        p.out += preflight.lines(pre)
    morning = forward.read(a.limits, "the day's limits", required=False)
    if morning and morning.get("date") == today:
        eff, held = daylimits.hold_morning_limits(dict(check.DEFAULTS, **check.inr_keys(cfg)), morning.get("limits") or {})
        cfg = dict(cfg, **eff)
        if held and (forward.read(a.out, "pre-flight", required=False) or {}).get("held_warned") != today:
            p.out += ["%s: %s" % (today, w) for w in held]
            pre["held_warned"] = today
            forward.write(a.out, pre)
    else:
        morning = None
    p.pre, p.go, p.cfg, p.morning = pre, pre.get("go", False), cfg, morning


def _rule(p):
    """The frozen rule and how it is filled and sized (edge_cfg, the test's slippage), and the broker log."""
    test = forward.read(p.a.forward, "forward test (forward.py start first)")
    p.test, p.rule, p.need = test, test["rule"], test["filter"].split("+")
    p.per_day = forward.paper_per_day(test)
    p.state = ticket.load_state(p.a.state)
    p.rates = p.cfg.get("charges")
    p.c = edge_cfg(p.cfg, p.state, p.rates)
    p.bp = slippage_bp(p.test)
    p.c["slippage_bp"] = p.bp                  # the signal's entry, size and charges filter as the shadow sees them
    p.c["dates"] = {p.today}
    p.long = p.rule["side"] == "long"
    p.slip = p.c["slippage_ticks"]


# ---------------------------------------------------------------- the market: the bars that have closed

def _market(p):
    """Yahoo's charts (or --offline) for the held stocks, the watchlist, Nifty and (for calm_vix) India VIX, then
    each stock's sessions with the bars that are really finished and bad prints taken out. Sets p.charts, p.mins,
    p.idx_days, p.idx_prev, p.idx_px, p.bands, p.vix_days, p.days, p.n_of and the expiry days."""
    a, state = p.a, p.state
    syms = edge.symbols_from(argparse.Namespace(symbols=a.symbols, watchlist=a.watchlist))
    held = _held(state)
    p.charts = _fetch_charts(a, sorted(held - set(syms)) + syms + [edge.INDEX] + ([edge.VIX] if "calm_vix" in p.need
                                                                                   else []), held)
    if not a.offline and datetime.time(9, 15) <= p.now_ist.time() < datetime.time(15, 30):
        ls = [x for x in (lag_seconds(t, p.now_utc) for s_, t in p.charts.items() if s_ != edge.VIX) if x is not None]
        if ls:
            LAG.update(median=int(round(statistics.median(ls))), worst=int(round(max(ls))), symbols=len(ls))
    p.mins_for = _held(state)
    p.mins = _fetch_minutes(a, state, p.today)
    at = "%s %s" % (p.today, p.now_ist.strftime("%H:%M"))
    for note in edge.NOTES:                    # a Kite chart that fell back to Yahoo's: a day on mixed data shows
        p.out.append("WARNING %s: %s" % (at, note))
    if edge.NOTES:                             # in the log one line a chart, in the heartbeat (and the alert) one
        PROBLEMS.append("%s: %s" % (at, edge.fallback_summary(edge.NOTES)))
    del edge.NOTES[:]
    if NETWORK:
        msg = "%s: %s" % (at, NETWORK[0])
        p.out.append("WARNING " + msg)
        PROBLEMS.append(msg)
    _index_today(p, p.charts.pop(edge.INDEX, None))
    p.bands = check.load_bands(forward.read(a.bands, "price bands", required=False))
    p.vix_days = edge.sessions_of(p.charts.pop(edge.VIX), edge.VIX) if edge.VIX in p.charts else {}
    all_days = _stock_days(p)
    p.c["expiry"] = edge.expiry_dates(all_days)


NETWORK = []        # this pass's network failure, said once (not once a chart)


def _fetch_charts(a, order, held):
    """{symbol: chart text}, politely paced; a stock we hold gets a second try. A symbol that fails is left out.
    When the network itself is down (neither Kite nor Yahoo reachable) the pass waits NET_WAIT seconds and tries
    once more; if it is still down it stops asking for the other stocks (each would fail the same way), and after
    another wait tries the open positions alone, so a short outage does not leave them unchecked. NETWORK says so."""
    del NETWORK[:]
    charts, down, skipped, began = {}, None, 0, time.monotonic()
    for i, s in enumerate(order):
        if down and s not in held:
            skipped += 1
            continue
        for attempt in ((0, 1) if s in held else (0,)):
            try:
                if a.offline:
                    charts[s] = edge.read_offline(a.offline, s)
                else:
                    if i or attempt:
                        edge._sleep(edge.PAUSE * (1 + 4 * attempt))
                    charts[s] = _fetch_once(s, down is None)
                break
            except edge.NoConnection as e:
                down = down or str(e)
            except edge.EdgeError:
                continue
    missing = [s for s in order if s in held and s not in charts]
    if down and missing and time.monotonic() - began < NET_BUDGET:
        edge._sleep(NET_WAIT)
        for s in missing:
            try:
                charts[s] = _fetch_once(s, False)
            except edge.EdgeError:
                pass
    if down:
        still = [s for s in order if s in held and s not in charts]
        NETWORK.append("the network was down (%s): %d chart%s not asked for this pass%s"
                       % (down, skipped, "" if skipped == 1 else "s",
                          ("; open position%s NOT checked: %s" % ("" if len(still) == 1 else "s", ", ".join(still)))
                          if still else "; the open positions were checked after a wait"))
    return charts


def _fetch_once(s, wait_and_retry):
    """One chart; on a network failure, when wait_and_retry, a second try NET_WAIT seconds later."""
    rng = "60d" if s == edge.VIX else "5d"
    try:
        return edge.fetch(s, rng)
    except edge.NoConnection:
        if not wait_and_retry:
            raise
    edge._sleep(NET_WAIT)
    return edge.fetch(s, rng)


def _held(state):
    """The stocks the autopilot holds open positions in."""
    return {l["symbol"] for l in state.get("paper_legs", []) if l.get("auto") and l.get("status") == "open"}


def _settle(p):
    """Under the broker log's lock: the log read again (a record written while the charts were fetched counts),
    the sizing that depends on it (the drawdown rule) worked out again, and 1-minute bars fetched for a position
    the log holds that the first read did not."""
    p.state = ticket.load_state(p.a.state)
    keep = {k: p.c[k] for k in ("slippage_bp", "dates", "expiry") if k in p.c}
    p.c = edge_cfg(p.cfg, p.state, p.rates)
    p.c.update(keep)
    p.slip = p.c["slippage_ticks"]
    new = _held(p.state) - p.mins_for
    if new:
        p.mins.update(_fetch_minutes(p.a, p.state, p.today, only=new))
    p.legs = p.state.setdefault("paper_legs", [])


def _fetch_minutes(a, state, today, only=None):
    """{symbol: {minute: bar}}: today's 1-minute bars of every open autopilot position (or those in only), for
    its exits."""
    mins = {}
    for s_ in sorted(_held(state) if only is None else only):
        try:
            if a.offline_1m:
                mins[s_] = minutes_of(edge.read_offline(a.offline_1m, s_), today)
            elif not a.offline:
                edge._sleep(edge.PAUSE)
                mins[s_] = minutes_of(edge.fetch(s_, "1d", "1m"), today)
        except edge.EdgeError:
            pass
    return mins


def _index_today(p, idx_text):
    """Nifty's sessions (its unfinished bar left out), yesterday's close and its price now (None when stale, so a
    stale index price cannot hide a big day)."""
    today = p.today
    idx_days = edge.sessions_of(idx_text, edge.INDEX) if idx_text else {}
    n_idx = 0
    if today in idx_days:
        n_idx = settled(idx_text, p.now_utc, p.n, today)
        idx_days[today] = {k: v for k, v in idx_days[today].items() if k < n_idx}
    p.idx_days, p.idx_prev, p.idx_px = idx_days, prev_close_of(idx_days, today), None
    if today in idx_days and idx_days[today]:
        lag_i = None if p.a.offline else lag_seconds(idx_text, p.now_utc)
        if lag_i is None or lag_i <= MAX_LAG:
            p.idx_px = live_price(idx_text, idx_days, today, n_idx, p.a.offline)


def _stock_days(p):
    """Each stock's sessions {date: {slot: bar}} (p.days) and how many of today's bars are finished (p.n_of), with
    Yahoo's bad prints replaced. Returns every date seen."""
    today = p.today
    all_days = set(p.idx_days)
    p.days, p.n_of = {}, {}
    for s, t in p.charts.items():
        try:
            p.days[s] = edge.sessions_of(t, s)
            all_days |= set(p.days[s])
            p.n_of[s] = settled(t, p.now_utc, p.n, today)
            if today in p.days[s]:
                p.days[s][today], p.n_of[s], bad = clean_bars(p.days[s][today], p.n_of[s])
                for k in bad:
                    p.out.append("%s: %s's %d:%02d bar was a bad print (a jump that came straight back): ignored"
                                 % (today, s, *divmod(OPEN_MIN + 5 * k, 60)))
        except edge.EdgeError:
            continue
    return all_days


# ---------------------------------------------------------------- entries: fresh signals, through every risk check

def _entries(p):
    """The frozen rule's fresh signals (the last closed bar or the one before), the earliest first, up to the
    test's paper per-day count, each through every trader-risk check. Only on a GO; open positions are managed anyway."""
    today, state = p.today, p.state
    taken_today = {l["symbol"] for l in p.legs if l.get("auto") and l.get("date") == today}
    blocked_today = {b["symbol"] for b in state.get("autopilot_blocked", []) if b.get("date") == today}
    room = p.per_day - len(taken_today)
    if not p.go and room > 0 and not any("NO-GO" in x for x in p.out):
        p.out.append("%s %s: NO-GO this morning (%s): no new trades today; open positions are still managed."
                     % (today, p.now_ist.strftime("%H:%M"), "; ".join(p.pre.get("no_go") or ["see preflight.py"])))
    if not (p.go and room > 0 and p.n - 1 <= p.c["last_entry_slot"] + 1):
        return
    cands = _signals(p, taken_today | blocked_today)
    for slot, sym, e, sess in sorted(cands)[:room]:
        _enter(p, slot, sym, e, sess)


def _signals(p, skip):
    """[(slot, symbol, entry, session)]: a fresh signal of the rule, with its filter, on each stock not in skip.
    A stock whose Yahoo prices are stale gives none this pass (and a warning)."""
    cands, stale_syms = _fresh_signals(p, skip)
    if stale_syms:
        msg = "%s %s: Yahoo's prices are stale for %s: no entries in them this pass" % (
            p.today, p.now_ist.strftime("%H:%M"), ", ".join(stale_syms[:5]) + (" and %d more" % (len(stale_syms) - 5)
                                                                             if len(stale_syms) > 5 else ""))
        p.out.append("WARNING " + msg)
        PROBLEMS.append(msg)
    return cands


def _fresh_signals(p, skip):
    """(signals, the stocks left out as stale): _signals without its warning, so autonews can ask too."""
    a, today, rule = p.a, p.today, p.rule
    cands, stale_syms = [], []
    for sym, d in sorted(p.days.items()):
        if sym in skip or today not in d:
            continue
        n_s = p.n_of.get(sym, 0)
        lag = None if a.offline else lag_seconds(p.charts.get(sym, ""), p.now_utc)
        if lag is not None and lag > MAX_LAG and p.now_ist.time() < datetime.time(15, 30):
            stale_syms.append("%s (%d min)" % (sym, lag // 60))
            continue
        sess = [x for x in edge.prepare(d, p.idx_days, p.vix_days, p.c, partial=(today, n_s)) if x["date"] == today]
        if not sess:
            continue
        e = replay.entry_at(sess[0], rule["setup"], rule["side"], rule["stop"], rule["target_r"], p.c)
        if e and all(e["filters"].get(x, False) for x in p.need) and e["slot"] >= n_s - FRESH_BARS:
            cands.append((e["slot"], sym, e, sess[0]))
    return cands, stale_syms


def _enter(p, slot, sym, e, sess):
    """A market order sent now meets today's price, not the signal bar's close: it fills there, a tick worse,
    sized again to the same max loss, and is skipped if the price already ran past the stop or target. Then
    trader-risk; a PASS is recorded (the approval, the order, the leg) and filled on paper."""
    a, today, long, rule, cfg = p.a, p.today, p.long, p.rule, p.cfg
    px = live_price(p.charts[sym], p.days[sym], today, p.n_of.get(sym, 0), a.offline)
    t_ = sess["tick"]
    if px is None:
        return
    fill = entry_fill(px, long, p.bp, p.slip, t_)
    if (fill >= e["target"] or fill <= e["stop"]) if long else (fill <= e["target"] or fill >= e["stop"]):
        p.out.append("%s %s: %s signal at %.2f, but the price is %.2f, already past the %s: not chased"
                     % (today, e["time"], sym, e["entry"], px, "target" if (fill >= e["target"]) == long else "stop"))
        p.state.setdefault("autopilot_blocked", []).append({"date": today, "symbol": sym, "time": e["time"],
                                                            "reasons": ["the price ran past"]})
        return
    if abs(fill - e["entry"]) > 0.001:
        qty = replay.size_for(fill, e["stop"], p.c["max_loss"], p.c["max_order"], p.rates, p.c["stop_slippage_bp"])
        if qty <= 0:
            return
        e = dict(e, signal=e["entry"], entry=fill, qty=qty, risk=round(abs(fill - e["stop"]), 2))
    else:
        e = dict(e, signal=e["entry"])
    order = {"symbol": sym, "exchange": "NSE", "product": "MIS", "side": side_of(rule),
             "qty": str(e["qty"]), "type": "market", "time_in_force": "day", "order_class": "bracket",
             "stop_loss_stop_price": "%.2f" % e["stop"], "take_profit_limit_price": "%.2f" % e["target"],
             "plan": {"entry": e["entry"], "stop": e["stop"], "target": e["target"],
                      "flat_by": cfg.get("flat_by") or "15:10"}}
    r = _risk_check(p, sym, e, order)
    if r["verdict"] != "PASS":
        p.state.setdefault("autopilot_blocked", []).append({"date": today, "symbol": sym, "time": e["time"],
                                                            "reasons": r["reasons"]})
        ticket.write_json(a.state, p.state)
        p.out.append("%s %s: %s signal %s at %.2f BLOCKED by trader-risk: %s"
                     % (today, e["time"], sym, rule["side"], e["entry"], "; ".join(r["reasons"])))
        return
    _record_entry(p, slot, sym, e, order)


def _risk_check(p, sym, e, order):
    """trader-risk's verdict on the order, with the same day-level checks an order typed by hand gets: Nifty's
    move from yesterday's close (the 3 % halt) and the stock's NSE price band, from the bars this pass has."""
    a = p.a
    pf = forward.read(a.portfolio, "portfolio", required=False)
    prices, prev = {sym: e["entry"]}, {}
    pc = prev_close_of(p.days[sym], p.today)
    if pc:
        prev[sym] = pc
    if p.idx_px and p.idx_prev:
        prices[edge.INDEX], prev[edge.INDEX] = p.idx_px, p.idx_prev
    sd = forward.read(a.sectors, "sectors", required=False) or {}
    sectors = sd.get("sectors", sd) if isinstance(sd, dict) else {}
    autonews.under_lock(p, sym)
    res = check.check([order], p.cfg, pf, prices, p.state, p.today, p.now_utc, None, p.bands, prev, sectors,
                      check.load_events(forward.read(a.events, "events", required=False)),
                      forward.read(a.surveillance, "surveillance", required=False), p.test, p.morning,
                      news=p.news)
    return res["results"][0]


def _record_entry(p, slot, sym, e, order):
    """The approval, the placed order and the open leg in the broker log, then the fill on paper. The order fills
    NOW, inside the bar in progress: exits count from this minute on, never from a bar that closed before the
    fill (a pass that ran late takes signals one bar old)."""
    a, today, long, rule, cfg, now_utc = p.a, p.today, p.long, p.rule, p.cfg, p.now_utc
    state = p.state
    loss, _stop = ticket.max_loss(order)
    fp = ticket.fingerprint(order)
    stamp = check.to_ist(now_utc).strftime("%Y-%m-%dT%H:%M:%S+05:30")
    state["orders"].append({"at": stamp, "date": today, "fingerprint": fp, "symbol": sym,
                            "side": side_of(rule), "qty": str(e["qty"]), "kind": "entry", "max_loss": loss,
                            "stop": e["stop"], "plain": ticket.plain(order), "status": "approved",
                            "reply": REPLY, "paper": True, "broker": "paper"})
    state["orders"].append({"at": stamp, "date": today, "fingerprint": fp, "symbol": sym,
                            "side": side_of(rule), "plain": ticket.plain(order), "status": "placed",
                            "paper": True, "broker_order_id": "AUTO-%s-%d" % (fp[:8], len(state["orders"])),
                            "qty": str(e["qty"]), "kind": "entry", "max_loss": loss, "stop": e["stop"]})
    fill_min = max(5 * p.n, p.now_ist.hour * 60 + p.now_ist.minute - OPEN_MIN)
    leg = {"symbol": sym, "side": "long" if long else "short", "qty": str(e["qty"]), "entry": e["entry"],
           "stop": e["stop"], "target": e["target"], "date": today, "opened_at": stamp, "fingerprint": fp,
           "status": "open", "auto": True, "entry_slot": slot, "checked": fill_min // 5 - 1,
           "fill_slot": fill_min // 5, "fill_min": fill_min, "signal": e["signal"],
           "slippage": round((e["entry"] - e["signal"]) if long else (e["signal"] - e["entry"]), 2),
           "stop_entry": e["fill"] is not None, "flat_by": cfg.get("flat_by") or "15:10",
           "slip_bp": p.bp, "through": 1}
    p.legs.append(leg)
    with ticket.atomic(a.state):                # the order, the leg, the portfolio and the fill: all or none
        ticket.write_json(a.state, state)
        ticket.apply_fill(a.portfolio, cfg, sym, side_of(rule), e["qty"], e["entry"], today, short=not long)
        ticket.log_fill(a.state, now_utc, today, sym, side_of(rule), e["qty"], e["entry"], cfg, paper=True,
                        note="autopilot entry")
    p.state = ticket.load_state(a.state)
    p.legs = p.state.setdefault("paper_legs", [])
    p.out.append("%s %s: %s %s %s at %.2f, stop %.2f, target %.2f (paper, autopilot%s)"
                 % (today, e["time"], "SELL SHORT" if not long else "BUY", e["qty"], sym, e["entry"],
                    e["stop"], e["target"], "" if e["entry"] == e["signal"] else
                    "; signal %.2f, the price had moved on" % e["signal"]))


# ---------------------------------------------------------------- exits: closed bars after each leg's last check

def _leg_key(leg):
    return leg.get("symbol"), leg.get("date"), leg.get("fingerprint"), leg.get("opened_at")


def _exits(p):
    """Each open autopilot leg, out or still open. A close re-reads the broker log (p.legs), so each leg is looked
    up afresh in it: the copy from before an earlier close in this pass is no longer the one that gets saved, and
    a close made on it would be lost, and made again by the next pass."""
    for key in [_leg_key(l) for l in p.legs if l.get("auto") and l.get("status") == "open"]:
        leg = next((l for l in p.legs if _leg_key(l) == key), None)
        if leg is None or leg.get("status") != "open":
            continue
        hit = _exit_of(p, leg)
        if hit is not None:
            _close(p, leg, *hit)


def _exit_of(p, leg):
    """(why, price, slot) when this open leg is out by now, else None: its stop or target on the closed bars after
    its last check (the bar it filled in by the minutes after the fill, and only the stop), or the flat-by. Moves
    leg["checked"] on as it goes, and says when a leg could not be checked for want of data."""
    a, c, today, slip, n = p.a, p.c, p.today, p.slip, p.n
    sym = leg["symbol"]
    bars = (p.days.get(sym) or {}).get(leg["date"]) or {}
    lg = leg["side"] == "long"
    tick = edge.observed_tick([x for b in bars.values() for x in b[:4]]) or edge.tick_for(leg["entry"])
    hit, at = None, None
    if leg.get("stop_entry") and leg["checked"] == leg["entry_slot"] and not leg.get("entry_bar_done"):
        leg["entry_bar_done"] = True
        if leg["entry_slot"] in bars:
            hit = replay.exit_on(bars[leg["entry_slot"]], leg, lg, slip, tick, first=True)
            at = leg["entry_slot"]
    last_closed = p.n_of.get(sym, 0) - 1 if leg["date"] == today else c["flat_slot"]
    j = leg["checked"] + 1
    while hit is None and j <= min(last_closed, c["flat_slot"]):
        if j not in bars:
            break
        if j == leg.get("fill_slot"):
            r = exit_after_fill(bars[j], j, p.mins.get(sym, {}), leg, lg, slip, tick, leg.get("slip_bp"),
                                leg.get("fill_min", 5 * j))
        else:
            r = exit_in(bars[j], j, p.mins.get(sym, {}), leg, lg, slip, tick, leg.get("slip_bp"))
        hit = (r[0], r[1]) if r else None
        at = j
        leg["checked"] = j
        j += 1
    if hit is None and leg["checked"] >= c["flat_slot"] and c["flat_slot"] in bars:
        # the flat-by order is a market order sent by this pass: online it meets the price now
        px_now = live_price(p.charts.get(sym, ""), p.days.get(sym) or {}, leg["date"], p.n_of.get(sym, 0),
                            a.offline) if leg["date"] == today else None
        bar = (px_now,) * 4 + (0,) if px_now and not a.offline else bars[c["flat_slot"]]
        hit, at = ("flat-by", replay.flat_price(bar, lg, slip, tick, leg.get("slip_bp"))), c["flat_slot"]
    done = [k for k in bars if k <= leg["checked"]]
    if done:
        leg["last_price"] = bars[max(done)][3]
    if hit is None and leg["date"] == today and (sym not in p.days or p.n_of.get(sym, 0) - 1 <= leg["checked"]
                                                 and not any(k > leg["checked"] for k in bars if k < n)):
        if sym not in p.days or not bars:
            leg["missed"] = leg.get("missed", 0) + 1
            msg = ("%s %s: no data for %s: the open position was NOT checked this pass (%d in a row)"
                   % (today, p.now_ist.strftime("%H:%M"), sym, leg["missed"]))
            p.out.append("WARNING " + msg)
            PROBLEMS.append(msg)
    if hit is None and leg["date"] == today and n > c["flat_slot"] + 1 and (sym not in p.days or c["flat_slot"]
                                                                           not in bars):
        # past the flat-by with no bars to close on: out at the last price seen, and say so
        px0 = leg.get("last_price") or leg["entry"]
        hit, at = ("flat-by, no data: closed at the last price seen", replay.flat_price(
            (px0, px0, px0, px0, 0), lg, slip, tick, leg.get("slip_bp"))), c["flat_slot"]
        PROBLEMS.append("%s: %s closed at its last price seen %.2f with no data at the flat-by" % (today, sym, px0))
    return None if hit is None else (hit[0], hit[1], at)


def _close(p, leg, why, px, at):
    """The leg's exit: recorded on the leg, filled on paper with its charges, and said."""
    a, sym = p.a, leg["symbol"]
    px = max(px, 0.01)
    out_side = "sell" if leg["side"] == "long" else "buy"
    leg.update({"status": "filled", "exit": px, "exit_reason": why,
                "closed_at": check.to_ist(p.now_utc).strftime("%Y-%m-%dT%H:%M:%S+05:30")})
    with ticket.atomic(a.state):                # the leg's exit, the portfolio and the fill: all or none
        ticket.write_json(a.state, p.state)
        ticket.apply_fill(a.portfolio, p.cfg, sym, out_side, float(leg["qty"]), px, leg["date"])
        ticket.log_fill(a.state, p.now_utc, leg["date"], sym, out_side, float(leg["qty"]), px, p.cfg, paper=True,
                        note="autopilot %s" % why)
    p.state = ticket.load_state(a.state)
    p.legs = p.state.setdefault("paper_legs", [])
    p.out.append("%s %d:%02d: %s %s %s at %.2f (%s, paper, autopilot)"
                 % (leg["date"], *divmod(OPEN_MIN + 5 * (at + 1), 60), out_side.upper(), leg["qty"], sym, px, why))


def main(argv=None):
    ap = argparse.ArgumentParser(description="The paper autopilot: the frozen rule, traded on paper (trader-broker).")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("run", help="one pass, or every --every seconds until --until")
    p.add_argument("--once", action="store_true", help="one pass (run it from cron every 5 minutes)")
    p.add_argument("--now", help="pretend it is this IST time")
    p.add_argument("--watchlist", default="trader/nifty50.txt")
    p.add_argument("--symbols")
    p.add_argument("--offline", metavar="DIR", help="<SYMBOL>.json(.gz) 5-minute charts instead of Yahoo")
    p.add_argument("--forward", default="trader/forward.json")
    p.add_argument("--state", default="trader/state/broker.json")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--sectors", default="trader/sectors.json")
    p.add_argument("--bands", default="trader/bands.json", help="NSE price bands (trader-scanner: scan.py universe)")
    p.add_argument("--events", default="trader/events.json")
    p.add_argument("--surveillance", default="trader/surveillance.json")
    p.add_argument("--preflight", dest="out", default=preflight.STATE, help="today's pre-flight (preflight.py)")
    p.add_argument("--limits-state", dest="limits", default=preflight.LIMITS, help="the day's limits (trader-risk)")
    p.add_argument("--heartbeat", help="default: autopilot.json next to the broker log")
    p.add_argument("--offline-1m", metavar="DIR", help="1-minute charts for held stocks (the tests)")
    p.add_argument("--news-offline", metavar="DIR", help="trader-news's saved feeds instead of the web (the tests)")
    p.add_argument("--universe", default="trader/universe.txt", help="company names for the news search")
    p.add_argument("--lock", help="default: autopilot.lock next to the broker log")
    a = ap.parse_args(argv)
    if a.cmd != "run":
        ap.print_help()
        return 1
    now = check.parse_now(a.now)
    lock = acquire(a.lock or os.path.join(os.path.dirname(a.state) or ".", "autopilot.lock"))
    if lock is None:
        print("%s: another autopilot pass is still running: this one is skipped." % check.to_ist(now).strftime("%H:%M"))
        return 0
    hb_path = a.heartbeat or os.path.join(os.path.dirname(a.state) or ".", "autopilot.json")
    try:
        del PROBLEMS[:]
        LAG.clear()
        lines = one_pass(a, now)
        for line in lines:
            print(line)
        heartbeat(hb_path, now, None, list(PROBLEMS), dict(LAG))
    except (AutopilotError, forward.ForwardError, ticket.TicketError, edge.EdgeError, check.RiskError) as e:
        heartbeat(hb_path, now, str(e))
        print("autopilot.py: %s" % e, file=sys.stderr)
        return 1
    finally:
        release(lock)
    return 0


def acquire(path):
    """An exclusive lock, so two passes never run at once (a slow pass could otherwise take the same signal or
    record the same fill twice). None when another pass holds it. A lock left by a crashed pass expires
    after 15 minutes where the system has no file locks."""
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    try:
        import fcntl
    except ImportError:
        fcntl = None
    if fcntl:
        fh = open(path, "a+")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return None
        return fh
    try:
        if os.path.exists(path) and (datetime.datetime.now().timestamp() - os.path.getmtime(path)) > 900:
            os.remove(path)
        return os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except OSError:
        return None


def release(lock):
    if lock is None:
        return
    if hasattr(lock, "close"):
        lock.close()
    else:
        os.close(lock)


def heartbeat(path, now_utc, error, warnings=(), lag=None):
    """Each pass leaves a mark: the day's passes, the last one, the last good one, the day's errors and how far
    behind Yahoo's data was ([time, median s, worst s] a pass). The daily report and the pre-flight read it, so a
    stopped autopilot or a lagging feed does not go unnoticed."""
    ist = check.to_ist(now_utc)
    day = ist.date().isoformat()
    hb = forward.read(path, "heartbeat", required=False) or {}
    if hb.get("date") != day:
        hb = {"date": day, "passes": 0, "errors": []}
    hb["passes"] = hb.get("passes", 0) + 1
    hb["last_pass"] = ist.strftime("%H:%M")
    if lag and lag.get("median") is not None:
        hb.setdefault("lag", []).append([ist.strftime("%H:%M"), lag["median"], lag["worst"]])
    for w in warnings:
        hb.setdefault("errors", []).append({"at": ist.strftime("%H:%M"), "error": w[:300]})
    if error:
        hb.setdefault("errors", []).append({"at": ist.strftime("%H:%M"), "error": error[:300]})
    elif not warnings:
        hb["last_ok"] = ist.strftime("%H:%M")
    forward.write(path, hb)


if __name__ == "__main__":
    sys.exit(main())
