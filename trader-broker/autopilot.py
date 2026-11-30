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
              days, events, the index move, surveillance, the window). A PASS fills on paper at the entry; a
              BLOCK is logged and skipped. At most the shadow's per-day count (3), the earliest first.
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

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for sub in ("trader-risk",):
    p = os.path.join(ROOT, sub)
    if p not in sys.path:
        sys.path.append(p)
sys.path.insert(0, HERE)
import ticket  # noqa: E402
import forward  # noqa: E402
import check  # noqa: E402
import preflight  # noqa: E402

edge = forward.edge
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
    open_ts = (datetime.datetime.fromisoformat(day + " 09:15") - datetime.timedelta(hours=5, minutes=30)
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
        local = datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=int(t), hours=5, minutes=30)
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
    A stop is a market order once triggered: it pays bp basis points as well, as in the shadow (edge.exit_on).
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
                px = (edge.tick_down(min(stop, o) * (1 - f) - slip * tick, tick) if long
                      else edge.tick_up(max(stop, o) * (1 + f) + slip * tick, tick))
                return "stop", px, 5 * slot + i
            if (h >= through) if long else (l <= through):
                return "target", target, 5 * slot + i
        return None
    if (l5 <= stop) if long else (h5 >= stop):
        return "stop", (edge.tick_down(min(stop, o5) * (1 - f) - slip * tick, tick) if long
                        else edge.tick_up(max(stop, o5) * (1 + f) + slip * tick, tick)), None
    if (h5 >= through) if long else (l5 <= through):
        return "target", target, None
    return None


def exit_after_fill(bar5, slot, minutes, leg, long, slip, tick, bp, from_min):
    """The bar a market entry filled in: only what traded after the fill counts, and only the stop (as in the
    shadow, where the entry bar's order of high and low is unknown). With the bar's 1-minute bars, the minutes from
    the fill on, the fill's own minute by its close alone; without them, the whole bar, stop only
    (edge.exit_on first=True), the cautious side.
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
                px = (edge.tick_down(ref * (1 - f) - slip * tick, tick) if long
                      else edge.tick_up(ref * (1 + f) + slip * tick, tick))
                return "stop", px, at
        return None
    r = edge.exit_on(bar5, leg, long, slip, tick, first=True)
    return (r[0], r[1], None) if r else None


def slippage_bp(test):
    """The basis points every market fill pays: the frozen test's own shadow fills, so paper and shadow match."""
    fills = (test or {}).get("fills") or {}
    if fills.get("model") == "realistic":
        return float(fills.get("slippage_bp", forward.SHADOW_FILLS["slippage_bp"]))
    return 0.0


def entry_fill(px, long, bp, slip, tick):
    """A market entry sent now: the price, bp basis points and slip ticks worse, on the tick (edge.entry_at's sum)."""
    f = float(bp or 0) / 1e4
    return edge.tick_up(px * (1 + f) + slip * tick, tick) if long else edge.tick_down(px * (1 - f) - slip * tick, tick)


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
    dd = check.drawdown(state, check._f(pack.get("budget")), rates)
    c["max_loss"], c["drawdown_note"] = check.max_loss_now(pack, dd)
    c["max_loss"] = float(c["max_loss"] or 500)
    c["stop_slippage_bp"] = float(pack.get("stop_slippage_bp") or 0)   # sized as trader-risk measures the loss
    c["first_slot"] = edge.hhmm_slot(pack.get("no_entries_before") or "09:30", "no_entries_before")
    c["last_entry_slot"] = edge.hhmm_slot(pack.get("no_entries_after") or "14:45", "no_entries_after")
    c["flat_slot"] = edge.hhmm_slot(pack.get("flat_by") or "15:10", "flat_by")
    return c


def one_pass(a, now_utc):
    now_ist = check.to_ist(now_utc)
    today = now_ist.date().isoformat()
    out = []
    ok, why = check.trading_day(now_ist.date())
    if not ok:
        return ["%s: no session today (%s)." % (today, why)]
    n = closed_bars(now_ist)
    if n < 1:
        return ["%s %s: the session has not closed a bar yet." % (today, now_ist.strftime("%H:%M"))]
    cfg = forward.read(a.config, "config", required=False) or {}
    if cfg.get("paper_autopilot", True) is False:
        return ["%s %s: the paper autopilot is off (\"paper_autopilot\": false in trader/config.json): the shadow "
                "replay after the close judges the frozen rule." % (today, now_ist.strftime("%H:%M"))]
    if not cfg.get("paper", True):
        raise AutopilotError("trader/config.json says \"paper\": false. The autopilot trades paper only: a live "
                             "order needs your yes in the chat, one at a time")
    # today's pre-flight: entries only on a GO; it runs here if nobody ran it this morning
    paths = preflight.paths_of(a)
    pre = preflight.todays(paths, today)
    if pre is None:
        pre = preflight.run(now_utc, paths, a.offline)
        out += preflight.lines(pre)
    go = pre.get("go", False)
    # the day's limits hold all day: a limit loosened after the morning waits until tomorrow
    morning = forward.read(a.limits, "the day's limits", required=False)
    if morning and morning.get("date") == today:
        eff, held = check.hold_morning_limits(dict(check.DEFAULTS, **check.inr_keys(cfg)), morning.get("limits") or {})
        cfg = dict(cfg, **eff)
        if held and (forward.read(a.out, "pre-flight", required=False) or {}).get("held_warned") != today:
            out += ["%s: %s" % (today, w) for w in held]
            pre["held_warned"] = today
            forward.write(a.out, pre)
    else:
        morning = None
    test = forward.read(a.forward, "forward test (forward.py start first)")
    rule, need = test["rule"], test["filter"].split("+")
    per_day = (test.get("shadow") or {}).get("per_day", forward.PER_DAY)
    state = ticket.load_state(a.state)
    rates = cfg.get("charges")
    c = edge_cfg(cfg, state, rates)
    bp = slippage_bp(test)
    c["slippage_bp"] = bp                       # the signal's entry, size and charges filter as the shadow sees them
    c["dates"] = {today}
    syms = edge.symbols_from(argparse.Namespace(symbols=a.symbols, watchlist=a.watchlist))
    want_vix = "calm_vix" in need
    charts = {}
    held = {l["symbol"] for l in state.get("paper_legs", []) if l.get("auto") and l.get("status") == "open"}
    for i, s in enumerate(sorted(held - set(syms)) + syms + [edge.INDEX] + ([edge.VIX] if want_vix else [])):
        for attempt in ((0, 1) if s in held else (0,)):          # a stock we hold gets a second try
            try:
                if a.offline:
                    charts[s] = edge.read_offline(a.offline, s)
                else:
                    if i or attempt:
                        edge._sleep(edge.PAUSE * (1 + 4 * attempt))
                    charts[s] = edge.fetch(s, "60d" if s == edge.VIX else "5d")
                break
            except edge.EdgeError:
                continue
    if not a.offline and datetime.time(9, 15) <= now_ist.time() < datetime.time(15, 30):
        ls = [x for x in (lag_seconds(t, now_utc) for s_, t in charts.items() if s_ != edge.VIX) if x is not None]
        if ls:
            LAG.update(median=int(round(statistics.median(ls))), worst=int(round(max(ls))), symbols=len(ls))
    mins = {}
    for s_ in sorted({l["symbol"] for l in state.get("paper_legs", []) if l.get("auto") and l.get("status") == "open"}):
        try:
            if a.offline_1m:
                mins[s_] = minutes_of(edge.read_offline(a.offline_1m, s_), today)
            elif not a.offline:
                edge._sleep(edge.PAUSE)
                mins[s_] = minutes_of(edge.fetch(s_, "1d", "1m"), today)
        except edge.EdgeError:
            pass
    idx_text = charts.pop(edge.INDEX, None)
    idx_days = edge.sessions_of(idx_text, edge.INDEX) if idx_text else {}
    n_idx = 0
    if today in idx_days:                       # Nifty's unfinished bar is not read either
        n_idx = settled(idx_text, now_utc, n, today)
        idx_days[today] = {k: v for k, v in idx_days[today].items() if k < n_idx}
    idx_prev = prev_close_of(idx_days, today)
    idx_px = None
    if today in idx_days and idx_days[today]:
        lag_i = None if a.offline else lag_seconds(idx_text, now_utc)
        if lag_i is None or lag_i <= MAX_LAG:          # a stale index price would hide a big day: leave it out
            idx_px = live_price(idx_text, idx_days, today, n_idx, a.offline)
    bands = check.load_bands(forward.read(a.bands, "price bands", required=False))
    vix_days = edge.sessions_of(charts.pop(edge.VIX), edge.VIX) if edge.VIX in charts else {}
    all_days = set(idx_days)
    days, n_of = {}, {}
    for s, t in charts.items():
        try:
            days[s] = edge.sessions_of(t, s)
            all_days |= set(days[s])
            n_of[s] = settled(t, now_utc, n, today)
            if today in days[s]:
                days[s][today], n_of[s], bad = clean_bars(days[s][today], n_of[s])
                for k in bad:
                    out.append("%s: %s's %d:%02d bar was a bad print (a jump that came straight back): ignored"
                               % (today, s, *divmod(OPEN_MIN + 5 * k, 60)))
        except edge.EdgeError:
            continue
    c["expiry"] = edge.expiry_dates(all_days)
    long = rule["side"] == "long"
    slip = c["slippage_ticks"]
    legs = state.setdefault("paper_legs", [])

    # entries: fresh signals of the frozen rule, through every risk check
    taken_today = {l["symbol"] for l in legs if l.get("auto") and l.get("date") == today}
    blocked_today = {b["symbol"] for b in state.get("autopilot_blocked", []) if b.get("date") == today}
    room = per_day - len(taken_today)
    if not go and room > 0 and not any("NO-GO" in x for x in out):
        out.append("%s %s: NO-GO this morning (%s): no new trades today; open positions are still managed."
                   % (today, now_ist.strftime("%H:%M"), "; ".join(pre.get("no_go") or ["see preflight.py"])))
    if go and room > 0 and n - 1 <= c["last_entry_slot"] + 1:
        cands, stale_syms = [], []
        for sym, d in sorted(days.items()):
            if sym in taken_today or sym in blocked_today or today not in d:
                continue
            n_s = n_of.get(sym, 0)
            lag = None if a.offline else lag_seconds(charts.get(sym, ""), now_utc)
            if lag is not None and lag > MAX_LAG and now_ist.time() < datetime.time(15, 30):
                stale_syms.append("%s (%d min)" % (sym, lag // 60))
                continue
            sess = [x for x in edge.prepare(d, idx_days, vix_days, c, partial=(today, n_s)) if x["date"] == today]
            if not sess:
                continue
            e = edge.entry_at(sess[0], rule["setup"], rule["side"], rule["stop"], rule["target_r"], c)
            if e and all(e["filters"].get(x, False) for x in need) and e["slot"] >= n_s - FRESH_BARS:
                cands.append((e["slot"], sym, e, sess[0]))
        if stale_syms:
            msg = "%s %s: Yahoo's prices are stale for %s: no entries in them this pass" % (
                today, now_ist.strftime("%H:%M"), ", ".join(stale_syms[:5]) + (" and %d more" % (len(stale_syms) - 5)
                                                                             if len(stale_syms) > 5 else ""))
            out.append("WARNING " + msg)
            PROBLEMS.append(msg)
        for slot, sym, e, sess in sorted(cands)[:room]:
            # a market order sent now meets today's price, not the signal bar's close: fill there, a tick worse,
            # sized again to the same max loss, and skipped if the price already ran past the stop or target
            px = live_price(charts[sym], days[sym], today, n_of.get(sym, 0), a.offline)
            t_ = sess["tick"]
            if px is None:
                continue
            fill = entry_fill(px, long, bp, slip, t_)
            if (fill >= e["target"] or fill <= e["stop"]) if long else (fill <= e["target"] or fill >= e["stop"]):
                out.append("%s %s: %s signal at %.2f, but the price is %.2f, already past the %s: not chased"
                           % (today, e["time"], sym, e["entry"], px, "target" if (fill >= e["target"]) == long
                              else "stop"))
                state.setdefault("autopilot_blocked", []).append({"date": today, "symbol": sym, "time": e["time"],
                                                                  "reasons": ["the price ran past"]})
                continue
            if abs(fill - e["entry"]) > 0.001:
                qty = edge.size_for(fill, e["stop"], c["max_loss"], c["max_order"], rates, c["stop_slippage_bp"])
                if qty <= 0:
                    continue
                e = dict(e, signal=e["entry"], entry=fill, qty=qty, risk=round(abs(fill - e["stop"]), 2))
            else:
                e = dict(e, signal=e["entry"])
            order = {"symbol": sym, "exchange": "NSE", "product": "MIS", "side": side_of(rule),
                     "qty": str(e["qty"]), "type": "market", "time_in_force": "day", "order_class": "bracket",
                     "stop_loss_stop_price": "%.2f" % e["stop"], "take_profit_limit_price": "%.2f" % e["target"],
                     "plan": {"entry": e["entry"], "stop": e["stop"], "target": e["target"],
                              "flat_by": cfg.get("flat_by") or "15:10"}}
            pf = forward.read(a.portfolio, "portfolio", required=False)
            # the same day-level checks an order typed by hand gets: Nifty's move from yesterday's close (the 3 %
            # halt) and the stock's NSE price band, from the bars this pass already has
            prices, prev = {sym: e["entry"]}, {}
            pc = prev_close_of(days[sym], today)
            if pc:
                prev[sym] = pc
            if idx_px and idx_prev:
                prices[edge.INDEX], prev[edge.INDEX] = idx_px, idx_prev
            res = check.check([order], cfg, pf, prices, state, today, now_utc, None, bands, prev,
                              (lambda sd: sd.get("sectors", sd) if isinstance(sd, dict) else {})(
                                  forward.read(a.sectors, "sectors", required=False) or {}),
                              check.load_events(forward.read(a.events, "events", required=False)),
                              forward.read(a.surveillance, "surveillance", required=False), test, morning)
            r = res["results"][0]
            if r["verdict"] != "PASS":
                state.setdefault("autopilot_blocked", []).append({"date": today, "symbol": sym, "time": e["time"],
                                                                  "reasons": r["reasons"]})
                ticket.write_json(a.state, state)
                out.append("%s %s: %s signal %s at %.2f BLOCKED by trader-risk: %s"
                           % (today, e["time"], sym, rule["side"], e["entry"], "; ".join(r["reasons"])))
                continue
            loss, stop = ticket.max_loss(order)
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
            # the order fills NOW, inside the bar in progress: exits count from this minute on, never from a bar
            # that closed before the fill (a pass that ran late takes signals one bar old)
            fill_min = max(5 * n, now_ist.hour * 60 + now_ist.minute - OPEN_MIN)
            leg = {"symbol": sym, "side": "long" if long else "short", "qty": str(e["qty"]), "entry": e["entry"],
                   "stop": e["stop"], "target": e["target"], "date": today, "opened_at": stamp, "fingerprint": fp,
                   "status": "open", "auto": True, "entry_slot": slot, "checked": fill_min // 5 - 1,
                   "fill_slot": fill_min // 5, "fill_min": fill_min, "signal": e["signal"],
                   "slippage": round((e["entry"] - e["signal"]) if long else (e["signal"] - e["entry"]), 2),
                   "stop_entry": e["fill"] is not None, "flat_by": cfg.get("flat_by") or "15:10",
                   "slip_bp": bp, "through": 1}
            legs.append(leg)
            ticket.write_json(a.state, state)
            ticket.apply_fill(a.portfolio, cfg, sym, side_of(rule), e["qty"], e["entry"], today, short=not long)
            ticket.log_fill(a.state, now_utc, today, sym, side_of(rule), e["qty"], e["entry"], cfg, paper=True,
                            note="autopilot entry")
            state = ticket.load_state(a.state)
            legs = state.setdefault("paper_legs", [])
            out.append("%s %s: %s %s %s at %.2f, stop %.2f, target %.2f (paper, autopilot%s)"
                       % (today, e["time"], "SELL SHORT" if not long else "BUY", e["qty"], sym, e["entry"],
                          e["stop"], e["target"], "" if e["entry"] == e["signal"] else
                          "; signal %.2f, the price had moved on" % e["signal"]))

    # exits: closed bars after each open autopilot position's last check
    for leg in [l for l in legs if l.get("auto") and l.get("status") == "open"]:
        sym = leg["symbol"]
        bars = (days.get(sym) or {}).get(leg["date"]) or {}
        lg = leg["side"] == "long"
        tick = edge.observed_tick([x for b in bars.values() for x in b[:4]]) or edge.tick_for(leg["entry"])
        hit, at = None, None
        if leg.get("stop_entry") and leg["checked"] == leg["entry_slot"] and not leg.get("entry_bar_done"):
            leg["entry_bar_done"] = True
            if leg["entry_slot"] in bars:
                hit = edge.exit_on(bars[leg["entry_slot"]], leg, lg, slip, tick, first=True)
                at = leg["entry_slot"]
        last_closed = n_of.get(sym, 0) - 1 if leg["date"] == today else c["flat_slot"]
        j = leg["checked"] + 1
        while hit is None and j <= min(last_closed, c["flat_slot"]):
            if j not in bars:
                break
            if j == leg.get("fill_slot"):
                r = exit_after_fill(bars[j], j, mins.get(sym, {}), leg, lg, slip, tick, leg.get("slip_bp"),
                                    leg.get("fill_min", 5 * j))
            else:
                r = exit_in(bars[j], j, mins.get(sym, {}), leg, lg, slip, tick, leg.get("slip_bp"))
            hit = (r[0], r[1]) if r else None
            at = j
            leg["checked"] = j
            j += 1
        if hit is None and leg["checked"] >= c["flat_slot"] and c["flat_slot"] in bars:
            # the flat-by order is a market order sent by this pass: online it meets the price now
            px_now = live_price(charts.get(sym, ""), days.get(sym) or {}, leg["date"], n_of.get(sym, 0), a.offline) \
                if leg["date"] == today else None
            bar = (px_now,) * 4 + (0,) if px_now and not a.offline else bars[c["flat_slot"]]
            hit, at = ("flat-by", edge.flat_price(bar, lg, slip, tick, leg.get("slip_bp"))), c["flat_slot"]
        done = [k for k in bars if k <= leg["checked"]]
        if done:
            leg["last_price"] = bars[max(done)][3]
        if hit is None and leg["date"] == today and (sym not in days or n_of.get(sym, 0) - 1 <= leg["checked"]
                                                     and not any(k > leg["checked"] for k in bars if k < n)):
            stale = sym not in days or not bars
            if stale:
                leg["missed"] = leg.get("missed", 0) + 1
                msg = ("%s %s: no data for %s: the open position was NOT checked this pass (%d in a row)"
                       % (today, now_ist.strftime("%H:%M"), sym, leg["missed"]))
                out.append("WARNING " + msg)
                PROBLEMS.append(msg)
        if hit is None and leg["date"] == today and n > c["flat_slot"] + 1 and (sym not in days or c["flat_slot"]
                                                                                   not in bars):
            # past the flat-by with no bars to close on: out at the last price seen, and say so
            px0 = leg.get("last_price") or leg["entry"]
            hit, at = ("flat-by, no data: closed at the last price seen", edge.flat_price(
                (px0, px0, px0, px0, 0), lg, slip, tick, leg.get("slip_bp"))), c["flat_slot"]
            PROBLEMS.append("%s: %s closed at its last price seen %.2f with no data at the flat-by" % (today, sym, px0))
        if hit is None:
            continue
        why, px = hit
        px = max(px, 0.01)
        out_side = "sell" if lg else "buy"
        leg.update({"status": "filled", "exit": px, "exit_reason": why,
                    "closed_at": check.to_ist(now_utc).strftime("%Y-%m-%dT%H:%M:%S+05:30")})
        ticket.write_json(a.state, state)
        ticket.apply_fill(a.portfolio, cfg, sym, out_side, float(leg["qty"]), px, leg["date"])
        ticket.log_fill(a.state, now_utc, leg["date"], sym, out_side, float(leg["qty"]), px, cfg, paper=True,
                        note="autopilot %s" % why)
        state = ticket.load_state(a.state)
        legs = state.setdefault("paper_legs", [])
        out.append("%s %d:%02d: %s %s %s at %.2f (%s, paper, autopilot)"
                   % (leg["date"], *divmod(OPEN_MIN + 5 * (at + 1), 60), out_side.upper(), leg["qty"], sym, px, why))
    ticket.write_json(a.state, state)
    if not out:
        out.append("%s %s: nothing to do (%d bars closed)." % (today, now_ist.strftime("%H:%M"), n))
    return out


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
        with ticket.state_lock(a.state, wait=STATE_WAIT):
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
