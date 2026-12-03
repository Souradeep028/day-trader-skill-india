#!/usr/bin/env python3
"""The daily report for trader-broker: one page after the close, every trading day. Standard library only.

    python3 daily.py                                  # today, after 15:30 IST
    python3 daily.py --date 2026-11-11 --no-write     # print only
    python3 daily.py --offline DIR --date 2026-11-05  # saved charts instead of Yahoo (the tests)

What it puts together, each part from the pack's own tools:

  1. The market     Nifty 50 and India VIX on the day, how many of the watchlist rose and fell, the biggest
                    movers (Yahoo's 5-minute bars, the ones the shadow test replays)
  2. Forward test   the frozen rule's shadow trades for the day and every session since the start it has not
                    replayed yet (forward.py's shadow), the running totals and the verdict, saved to
                    trader/forward.json so trader-risk's live lock sees it
  3. Your trading   the day's round trips from trader-broker's log, paper and live apart, P&L after charges,
                    any position still open (an intraday position should not be), and your limits: the
                    day's losing streak, the week's and the month's realised P&L against their limits, the
                    drawdown, and the live lock and ramp
  4. The core       the SIP in trader/sip.json, its value and XIRR, if there is one
  5. Tomorrow       the next session, Nifty's weekly expiry, results, ex-dates and market events from
                    trader/events.json, and the upkeep that is due (surveillance lists, holidays, charges)

On a day the NSE is closed it says so in one line. The report is written to trader/daily/<date>.md and
printed. It places nothing. Not financial advice.
"""

import argparse
import datetime
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import tradercore  # noqa: E402  (core/: the shared clock, calendar, charges and files)
from tradercore import next_trading_day as next_session  # noqa: E402
tradercore.use("trader-risk", "trader-budget", "trader-timemachine")
import ticket  # noqa: E402
import journal  # noqa: E402
import forward  # noqa: E402  (imports trader-timemachine's edge.py)
import check  # noqa: E402  (trader-risk: the calendar, the limits, the live lock)
import livegate  # noqa: E402
import daylimits  # noqa: E402
import riskbase  # noqa: E402
import sip  # noqa: E402  (trader-budget: the index-fund core)
import gapshadow  # noqa: E402  (the gap-up shadow test, when one is frozen)
import swing  # noqa: E402  (trader-timemachine: daily bars)
import metrics  # noqa: E402  (the operations log: the passes run of those due, and the gaps)

edge = forward.edge
MOVERS = 3


class DailyError(Exception):
    pass


def money(x):
    return ("+" if x > 0 else "") + ticket._money(x) if x >= 0 else "-" + ticket._money(abs(x))


def day_change(days, day):
    """(close, previous close, percent) for one symbol's sessions {date: {slot: bar}}, or None."""
    if day not in days or not days[day]:
        return None
    before = sorted(d for d in days if d < day and days[d])
    if not before:
        return None
    close = days[day][max(days[day])][3]
    prev = days[before[-1]][max(days[before[-1]])][3]
    return close, prev, round(100.0 * (close / prev - 1), 2)


def market(charts, index_text, vix_text, day):
    out = {"nifty": None, "vix": None, "up": 0, "down": 0, "movers": []}
    if index_text:
        out["nifty"] = day_change(edge.sessions_of(index_text, edge.INDEX), day)
    if vix_text:
        out["vix"] = day_change(edge.sessions_of(vix_text, edge.VIX), day)
    moves = []
    for sym, text in charts.items():
        try:
            ch = day_change(edge.sessions_of(text, sym), day)
        except edge.EdgeError:
            continue
        if ch:
            moves.append((ch[2], sym, ch[0]))
    out["up"] = sum(1 for m in moves if m[0] > 0)
    out["down"] = sum(1 for m in moves if m[0] < 0)
    moves.sort()
    ups = [m for m in moves if m[0] > 0]
    downs = [m for m in moves if m[0] < 0]
    out["movers"] = {"top": [(s, c, p) for p, s, c in reversed(ups[-MOVERS:])],
                     "bottom": [(s, c, p) for p, s, c in downs[:MOVERS]]}
    return out


def forward_part(test, charts, index_text, vix_text, day, cfg):
    """Replay the day, and any session since the start not replayed yet; record the verdict."""
    seen = set()
    for t in charts.values():
        try:
            seen |= set(edge.sessions_of(t, "x"))
        except edge.EdgeError:
            pass
    sh = test.setdefault("shadow", {"per_day": forward.shadow_per_day(test), "sessions": {}})
    days = sorted(d for d in seen if test["started"] <= d <= day and (d == day or d not in sh["sessions"]))
    if not days:
        return None, []
    lim = {k: cfg[k] for k in ("no_entries_before", "no_entries_after", "flat_by") if cfg.get(k)}
    lim["max_loss"] = float(cfg.get("max_loss_per_trade_inr") or 500)
    lim["max_order"] = float(cfg.get("max_order_inr") or 75000)
    got = forward.shadow_trades(test, charts, index_text, vix_text, days, forward.shadow_per_day(test), lim)
    sh["sessions"].update(got)
    trades = [t for d in sorted(sh["sessions"]) for t in sh["sessions"][d]]
    res = forward.evaluate(dict(test, signals=[]), trades)
    forward.record(test, "shadow", res, day)
    return res, sh["sessions"].get(day, [])


def trading_part(state, cfg, day, forward_doc):
    rates = cfg.get("charges")
    out = {"trades": {}, "open": [], "limits": [], "live": None}
    for label, paper in (("paper", True), ("live", False)):
        ts, still = journal.round_trips(state, day, day, paper=paper, rates=rates)
        if ts:
            out["trades"][label] = ts
        out["open"] += [dict(x, account=label) for x in still]
    c = dict(check.DEFAULTS)
    c.update(check.inr_keys(cfg))
    d = datetime.date.fromisoformat(day)
    streak, closed = daylimits.losing_streak(state, day, rates)
    cap_s = int(c.get("max_losing_streak") or 0)
    if closed:
        out["limits"].append("Losing streak at the close: %d of %d%s" % (streak, cap_s, " (the cool-off ended "
                                                                         "the day's entries)" if cap_s and streak >= cap_s else ""))
    week_from = (d - datetime.timedelta(days=d.weekday())).isoformat()
    month_from = d.replace(day=1).isoformat()
    counted = tradercore.since_opened(state, c.get("account_opened"))    # an earlier account's fills do not count
    recent = daylimits.closed_trades(counted, min(week_from, month_from), day, rates)
    for label, since, key in (("week", week_from, "max_weekly_loss_inr"), ("month", month_from, "max_monthly_loss_inr")):
        net = round(sum(t[2] for t in recent if t[0] >= since), 2)
        cap = check._f(c.get(key))
        if recent or net:
            out["limits"].append("This %s: %s realised%s" % (label, money(net), (", %s of your %s loss limit used"
                                                                               % (ticket._money(max(-net, 0)), ticket._money(cap)))
                                                             if cap else ""))
    dd = tradercore.drawdown(counted, check._f(c.get("budget")), rates)
    if dd and dd[2] >= 0.1:
        out["limits"].append("Drawdown: %.1f %% under the peak%s" % (dd[2], " (size halved)" if check._f(
            c.get("drawdown_cut_pct")) and dd[2] >= check._f(c["drawdown_cut_pct"]) else ""))
    if not c.get("paper", True):
        ok, why = livegate.live_gate(forward_doc, day)
        if not ok:
            out["live"] = "Live account LOCKED: %s." % why
        else:
            ramp = livegate.live_ramp(forward_doc, state, day, rates)
            out["live"] = ("Live account STOPPED: %s." % ramp["stop"]) if ramp["stop"] else (
                "Live account open at %d %% size (%d live trades since the forward test passed)."
                % (int(ramp["factor"] * 100), ramp["trades"]))
    return out


def autopilot_part(hb, day, flat_by="15:10", off=False):
    """The autopilot's heartbeat for the day: None when it has never run here. off: "paper_autopilot": false."""
    if off:
        return ("Autopilot: off (\"paper_autopilot\": false in trader/config.json). The shadow replay above is "
                "the forward test; no paper trades are taken.")
    if not hb:
        return None
    if hb.get("date") != day:
        return "Autopilot: did NOT run today (its last pass was on %s). Check the machine and cron." % hb.get("date")
    errs = hb.get("errors") or []
    line = "Autopilot: %d passes, the last at %s%s." % (hb.get("passes", 0), hb.get("last_pass"),
                                                       (", %d failed (the last at %s: %s)" % (len(errs), errs[-1]["at"],
                                                                                              errs[-1]["error"]))
                                                       if errs else "")
    lag = hb.get("lag") or []
    if lag:
        meds = sorted(x[1] for x in lag)
        over = sum(1 for x in lag if x[1] > 180)
        line += " %s's data lag: %d s typical over %d passes, %d s at worst%s." % (
            edge.kitedata.source_name(), meds[len(meds) // 2], len(lag), max(x[2] for x in lag),
            ("; %d pass%s over the 3-minute limit (no entries then)" % (over, "" if over == 1 else "es")) if over else "")
    if (hb.get("last_pass") or "00:00") < flat_by:
        line += " It stopped before the %s flat-by: open positions were not managed after %s." % (flat_by,
                                                                                                hb.get("last_pass"))
    ops = metrics.day_line(metrics.summary(metrics.read(), lambda d: tradercore.trading_day(d)[0]).get(day))
    if ops:
        line += " Coverage: " + ops
    return line


def tomorrow_part(day, events_doc, surveillance_doc):
    d = datetime.date.fromisoformat(day)
    nxt = next_session(d)
    out = {"next": nxt.isoformat() if nxt else None, "notes": []}
    if not nxt:
        out["notes"].append("the next session is past the holiday list: check nseindia.com")
        return out
    if livegate.expiry_day(nxt):
        out["notes"].append("Nifty's weekly F&O expiry")
    special = [v for k, v in riskbase.NSE_SPECIAL_SESSIONS.items() if d < datetime.date.fromisoformat(k) < nxt]
    for s in special:
        out["notes"].append("before it, a special session (%s): not traded" % s)
    ev = check.load_events(events_doc)
    for sym, rows in sorted(ev.items()):
        for date, what, kind in rows:
            if date == nxt.isoformat() or (kind == "results" and date == day):
                out["notes"].append("%s: %s%s" % (sym, what, " (today, after the close: no entries tomorrow)"
                                                  if date == day else ""))
    out["notes"] += livegate.staleness(nxt)
    if surveillance_doc and surveillance_doc.get("updated"):
        age = (nxt - datetime.date.fromisoformat(str(surveillance_doc["updated"])[:10])).days
        if age > riskbase.STALE_SURVEILLANCE_DAYS:
            out["notes"].append("the ASM/GSM lists are %d days old: refresh them (scan.py surveillance)" % age)
    elif surveillance_doc is None:
        out["notes"].append("no ASM/GSM lists (trader/surveillance.json): scan.py surveillance")
    return out


def _market_lines(mk):
    """The market: Nifty, India VIX and the watchlist's movers."""
    L = []
    if mk["nifty"]:
        L.append("- Nifty 50 %.2f (%+.2f %%)%s." % (mk["nifty"][0], mk["nifty"][2], (", India VIX %.2f (%+.2f %%)"
                                                                                      % (mk["vix"][0], mk["vix"][2]))
                                                    if mk["vix"] else ""))
    if mk["up"] or mk["down"]:
        L.append("- The watchlist: %d up, %d down." % (mk["up"], mk["down"]))
        if mk["movers"]["top"]:
            L.append("- Up most: " + ", ".join("%s %+.1f %%" % (s, p) for s, c, p in mk["movers"]["top"]) + ".")
        if mk["movers"]["bottom"]:
            L.append("- Down most: " + ", ".join("%s %+.1f %%" % (s, p) for s, c, p in mk["movers"]["bottom"]) + ".")
    return L


def _forward_lines(fw, fw_today, test, paper):
    """The forward test: today's shadow signals, the running verdict, and the paper trades against it."""
    L = []
    if test is None:
        L.append("No frozen rule (trader/forward.json): forward.py start --rule ... to begin one.")
    elif fw is None:
        L.append("%s: no sessions since its start (%s) in the data yet." % (forward.rule_text(test), test["started"]))
    else:
        L.append("Rule: %s, frozen %s." % (forward.rule_text(test), test["started"]))
        if fw_today:
            for t in fw_today:
                L.append("- %s %s %s: %s, %s, %+.2f R" % (t["time"], t["side"], t["symbol"], t["outcome"],
                                                          money(t["net"]), t["R"]))
        else:
            L.append("- No signal today.")
        L.append("- So far: %d sessions, %d trades, average %s R, total %+.2f R, worst run %.2f R." % (
            len(test["shadow"]["sessions"]), fw["trades"], "%+.2f" % fw["avg_R"] if fw["avg_R"] is not None else "n/a",
            fw["total_R"], fw["worst_drawdown_R"]))
        L.append("- " + fw["verdict"])
        if forward.code_text(test):
            L.append("- " + forward.code_text(test))
        if fw.get("performance", {}).get("trades"):
            L.append("- Shadow: " + journal.performance_text(fw["performance"]) + ".")
    if test is not None and paper is not None:
        L.append("- Paper trades since the start (the autopilot's and yours): %d, average %s R. %s" % (
            paper["trades"], "%+.2f" % paper["avg_R"] if paper["avg_R"] is not None else "n/a", paper["verdict"]))
        if paper.get("performance", {}).get("trades"):
            L.append("- Paper: " + journal.performance_text(paper["performance"]) + ".")
        sl = paper.get("slippage")
        if sl:
            L.append("- Entry slippage: %+.2f a share, %+.1f bp, %+.3f R a trade on average (%s over %d trades): the "
                     "price's drift from the signal to the pass, on top of the bp the paper fills already pay. It "
                     "is not a measured cost: the spread and the queue only show on live fills, so do not feed it "
                     "back into a backtest as the slippage%s." % (
                         sl["per_share"], sl.get("bp", 0), sl["R"], ticket._money(sl["rupees"]), sl["trades"],
                         "" if sl["trades"] >= 30 else " (and it rests on under 30 trades)"))
        m = paper.get("matched") or {}
        if fw and fw.get("avg_R") is not None and paper.get("avg_R") is not None:
            L.append("- Execution gap: paper %+.2f R a trade against the shadow's %+.2f R (%+.2f)%s." % (
                paper["avg_R"], fw["avg_R"], paper["avg_R"] - fw["avg_R"],
                ("; on the %d trades both took, %+.3f R a trade" % (m["trades"], m["gap_R"])) if m.get("trades") else ""))
    return L


def _trading_lines(tr):
    """Your trading: the day's closed trades by account, anything still open, the limits and the live lock."""
    L = []
    if tr is None:
        L.append("No trader-broker log here (trader/state/broker.json): run this report where you trade to see "
                 "your trades and limits.")
    else:
        if not tr["trades"]:
            L.append("- No trades closed today.")
        for label, ts in sorted(tr["trades"].items()):
            net = round(sum(t["net"] for t in ts), 2)
            rs = [t["R"] for t in ts if t.get("R") is not None]
            L.append("- %s: %d trade%s, %s after %s of charges%s." % (
                label.capitalize(), len(ts), "" if len(ts) == 1 else "s", money(net),
                ticket._money(sum(t["charges"]["total"] for t in ts)),
                (", %+.2f R" % sum(rs)) if rs else ""))
            for t in ts:
                L.append("    %s %s: %s%s" % (t["side"], t["symbol"], money(t["net"]),
                                              (" (%+.2f R)" % t["R"]) if t.get("R") is not None else ""))
        for o in tr["open"]:
            L.append("- STILL OPEN after the close (%s): %s %s on %s. An intraday position should not be: check "
                     "the broker (ticket.py reconcile)." % (o["account"], ticket._str_num(o["qty"]), o["symbol"], o["date"]))
        for x in tr["limits"]:
            L.append("- " + x + ".")
        if tr["live"]:
            L.append("- " + tr["live"])
        if tr.get("autopilot"):
            L.append("- " + tr["autopilot"])
    return L


def _tomorrow_lines(tm):
    """Tomorrow: the next session and the notes for it."""
    L = []
    if tm["next"]:
        L.append("- Next session: %s." % datetime.date.fromisoformat(tm["next"]).strftime("%A %d %B").replace(" 0", " "))
    for n in tm["notes"]:
        L.append("- " + n[0].upper() + n[1:] + ("" if n.endswith(".") else "."))
    return L


def report(day, mk, fw, fw_today, test, tr, core, tm, paper=None, gap=None, yahoo=None):
    d = datetime.date.fromisoformat(day)
    L = ["# Daily report: %s" % d.strftime("%A %d %B %Y").replace(" 0", " "), "", "## The market"]
    L += _market_lines(mk)
    L += ["", "## Forward test"]
    if yahoo:                                  # the alert carries this line: the test was judged on mixed data
        L.append("- Data: %s. Yahoo's 5-minute bars clip about a fifth of the wicks, so a stop or target they "
                 "show (or miss) may not be Kite's." % edge.fallback_summary(yahoo))
    L += _forward_lines(fw, fw_today, test, paper)
    if gap:
        L += ["", "## Gap-up shadow test"] + gap
    L += ["", "## Your trading"]
    L += _trading_lines(tr)
    if core:
        L += ["", "## The core (SIP)",
              "- %s: %s in, worth %s (%s)%s." % (core["fund"], ticket._money(core["invested"]), ticket._money(core["value"]),
                                                money(core["gain"]), (", XIRR %+.2f %% a year" % core["xirr_pct"])
                                                if core.get("xirr_pct") is not None else "")]
    L += ["", "## Tomorrow"]
    L += _tomorrow_lines(tm)
    L += ["", "Nothing was placed. Not financial advice."]
    return L


def parser():
    ap = argparse.ArgumentParser(description="The daily report after the close (trader-broker).")
    ap.add_argument("--date", help="YYYY-MM-DD (default: today in India)")
    ap.add_argument("--watchlist", default="trader/nifty50.txt")
    ap.add_argument("--offline", metavar="DIR", help="<SYMBOL>.json(.gz) 5-minute charts instead of Yahoo")
    ap.add_argument("--forward", default="trader/forward.json")
    ap.add_argument("--state", default="trader/state/broker.json")
    ap.add_argument("--config", default="trader/config.json")
    ap.add_argument("--heartbeat", default="trader/state/autopilot.json", help="the autopilot's heartbeat")
    ap.add_argument("--sip", default="trader/sip.json")
    ap.add_argument("--sip-price", type=float, help="the fund's price (default: Yahoo)")
    ap.add_argument("--events", default="trader/events.json")
    ap.add_argument("--surveillance", default="trader/surveillance.json")
    ap.add_argument("--out", help="default trader/daily/<date>.md")
    ap.add_argument("--gap-forward", default=gapshadow.FILE, help="the gap-up shadow test (gapshadow.py start)")
    ap.add_argument("--preopen", default=gapshadow.preopen.DIR, help="the pre-open snapshots (preopen.py save)")
    ap.add_argument("--offline-daily", metavar="DIR", help="<SYMBOL>.json(.gz) daily charts for the gap-up test")
    ap.add_argument("--no-write", action="store_true")
    return ap


def main(argv=None):
    a = parser().parse_args(argv)
    try:
        day = a.date or tradercore.ist_today()
        d = datetime.date.fromisoformat(day)
        ok, why = tradercore.trading_day(d)
        if not ok:
            nxt = next_session(d)
            print("No NSE session on %s (%s). The next one is %s." % (day, why, nxt.isoformat() if nxt else "unknown"))
            return 0
        lines = build(a, day)
    except (DailyError, forward.ForwardError, edge.EdgeError, ticket.TicketError) as e:
        print("daily.py: %s" % e, file=sys.stderr)
        return 1
    text = "\n".join(lines) + "\n"
    if not a.no_write:
        out = a.out or os.path.join("trader", "daily", "%s.md" % day)
        os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(text)
    sys.stdout.write(text)
    return 0


def build(a, day):
    """The report's lines for a session: the market, the forward test (its shadow and its paper half), the
    trading, the autopilot, the index-fund core, tomorrow, and the gap-up shadow test."""
    cfg = forward.read(a.config, "config", required=False) or {}
    syms = edge.symbols_from(argparse.Namespace(symbols=None, watchlist=a.watchlist))
    del edge.NOTES[:]
    charts = fetch_charts(syms + [edge.INDEX, edge.VIX], a.offline)
    yahoo = list(edge.NOTES)                   # charts Kite could not give, so Yahoo's (which clip wicks) were used
    del edge.NOTES[:]
    idx, vix = charts.pop(edge.INDEX, None), charts.pop(edge.VIX, None)
    if not charts and not idx:
        raise DailyError("no market data for %s" % day)
    mk = market(charts, idx, vix, day)
    test = forward.read(a.forward, "forward test", required=False)
    version = forward.code_version()
    if test:
        forward.note_code(test, version, day)
    fw, fw_today = (None, [])
    if test:
        fw, fw_today = forward_part(test, charts, idx, vix, day, cfg)
        if fw is not None:
            mixed = test["shadow"].setdefault("yahoo", {})
            if yahoo:
                mixed[day] = edge.fallback_symbols(yahoo)
            else:
                mixed.pop(day, None)
            if not mixed:
                test["shadow"].pop("yahoo")
        if not a.no_write:
            forward.write(a.forward, test)
    state = ticket.load_state(a.state) if os.path.exists(a.state) else None
    tr = trading_part(state, cfg, day, test) if state else None
    paper_res = None
    if test and state:
        paper_res = paper_part(test, state, cfg, day)
        if not a.no_write:
            forward.write(a.forward, test)
    hb_line = autopilot_part(forward.read(a.heartbeat, "heartbeat", required=False), day,
                             cfg.get("flat_by") or "15:10", off=cfg.get("paper_autopilot", True) is False)
    if hb_line:
        tr = tr or {"trades": {}, "open": [], "limits": [], "live": None}
        tr["autopilot"] = hb_line
    core = sip_part(forward.read(a.sip, "sip", required=False), a.sip_price, day)
    tm = tomorrow_part(day, forward.read(a.events, "events", required=False),
                       forward.read(a.surveillance, "surveillance", required=False))
    gap = gap_part(a, syms, charts, day, version)
    return report(day, mk, fw, fw_today, test, tr, core, tm, paper_res, gap, yahoo)


def fetch_charts(syms, offline):
    """{symbol: 5-minute chart text} from --offline or Yahoo (politely paced); a symbol that fails is left out."""
    charts = {}
    for i, s in enumerate(syms):
        try:
            if offline:
                charts[s] = edge.read_offline(offline, s)
            else:
                if i:
                    edge._sleep(edge.PAUSE)
                charts[s] = edge.fetch(s)
        except edge.EdgeError:
            pass
    return charts


def paper_part(test, state, cfg, day):
    """The paper half of the forward test (the autopilot's trades and your own), recorded in the test every day
    so the live lock does not wait for someone to run forward.py status; with each trade matched to the
    shadow's."""
    pts, _ = journal.round_trips(state, test["started"], day, paper=True, rates=cfg.get("charges"))
    paper_res = forward.evaluate(forward.paper_test(test), pts)
    paper_res["slippage"] = journal.entry_slippage(state, pts)
    sh_trades = {(t["date"], t["symbol"]): t for d_ in (test.get("shadow") or {}).get("sessions", {}).values()
                 for t in d_}
    pairs = [(t["R"], sh_trades[(t["date"], t["symbol"])]["R"]) for t in pts
             if t.get("R") is not None and (t["date"], t["symbol"]) in sh_trades]
    paper_res["matched"] = {"trades": len(pairs), "gap_R": round(sum(p_ - s_ for p_, s_ in pairs) / len(pairs), 3)
                            if pairs else None}
    forward.record(test, "paper", paper_res, day)
    return paper_res


def sip_part(sdoc, price, day):
    """The index-fund core's status, or None (no buys, or no price)."""
    if not (sdoc and sdoc.get("buys")):
        return None
    try:
        return sip.status(sdoc, price or sip.last_price(sdoc.get("fund", sip.FUND)), day)
    except sip.SipError:
        return None


def gap_part(a, syms, charts, day, version):
    """The gap-up shadow test's lines (its daily charts fetched or read), or None when none is frozen."""
    gtest = forward.read(a.gap_forward, "gap-up shadow test", required=False)
    if not gtest:
        return None
    forward.note_code(gtest, version, day)
    daily_t = {}
    for i, s in enumerate(syms):
        try:
            if a.offline_daily:
                daily_t[s] = swing.read_offline(a.offline_daily, s)
            elif not a.offline:
                if i:
                    edge._sleep(swing.PAUSE)
                daily_t[s] = gapshadow.fetch_daily(s)
        except (gapshadow.GapError, swing.SwingError):
            continue
    gres = gapshadow.update(gtest, daily_t, charts, day, gapshadow.snaps_for(a.preopen, gtest["started"], day))
    gap = gapshadow.lines(gtest, gres, day) + ["- " + forward.code_text(gtest)]
    if not a.no_write:
        forward.write(a.gap_forward, gtest)
    return gap


if __name__ == "__main__":
    sys.exit(main())
