"""The trade journal and the tax summary: round trips paired back from the broker log's fills.

round_trips pairs each day's fills per symbol back to flat, after charges; performance and journal_summary say how
the trades went (win rate, average R, slippage at the entry and at the stop); cmd_journal prints them and cmd_tax
adds up a financial year as speculative business income."""

import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import tradercore  # noqa: E402
from orderticket import _money, _str_num  # noqa: E402
from store import TicketError, load_state, read_json, rec_day  # noqa: E402
from tradercore import as_float as _f, order_charges  # noqa: E402


# ---------------------------------------------------------------- journal and tax

def fy_bounds(label):
    """'FY27' -> ('2026-04-01', '2027-03-31'): India's financial year runs April to March."""
    m = re.match(r"^FY ?(\d{2}|\d{4})$", str(label).strip().upper())
    if not m:
        raise TicketError("--fy wants a financial year like FY27 (April 2026 to March 2027)")
    end = int(m.group(1)) % 100 + 2000
    return "%d-04-01" % (end - 1), "%d-03-31" % end


def round_trips(state, date_from=None, date_to=None, paper=None, rates=None):
    """The day's fills per symbol, paired into round trips (bought and sold back to flat that day).
    Returns (trades, open_positions). A trade: date, symbol, qty, buy and sell value, charges by type,
    gross and net P&L, the entry's planned risk (from the stop recorded with its yes) and R."""
    fills, stops = {}, {}
    for r in state.get("orders", []):
        d = rec_day(r)
        if (date_from and d < date_from) or (date_to and d > date_to):
            continue
        if r.get("status") in ("approved", "placed") and r.get("kind", "entry") == "entry" and _f(r.get("stop")):
            stops[(d, str(r.get("symbol", "")).upper())] = _f(r["stop"])
        if r.get("status") != "filled":
            continue
        if paper is not None and bool(r.get("paper")) != paper:
            continue
        fills.setdefault((d, str(r.get("symbol", "")).upper()), []).append(r)
    trades, still_open = [], []
    for (d, sym), rs in sorted(fills.items()):
        rs = sorted(rs, key=lambda r: str(r.get("at") or ""))      # in fill order: a synced fill can be logged late
        pos, cur, cp = 0.0, None, None
        for r in rs:
            q, px, side = float(r.get("qty") or 0), float(r.get("price") or 0), r.get("side")
            if cur is None:
                cur = {"date": d, "symbol": sym, "bought": 0.0, "sold": 0.0, "paper": bool(r.get("paper")),
                       "side": "long" if side == "buy" else "short"}
                # money in whole paise while it adds up: values, and each charge by type
                cp = {"buy": 0, "sell": 0, "charges": dict.fromkeys(("brokerage", "stt", "exchange", "sebi",
                                                                     "stamp", "gst", "total"), 0)}
            v_p = tradercore.value_paise(q, px)
            ch = order_charges(side, tradercore.rupees(v_p), rates)
            for k in cp["charges"]:
                cp["charges"][k] += tradercore.paise(ch[k])
            if side == "buy":
                cur["bought"] += q
                cp["buy"] += v_p
                pos += q
            else:
                cur["sold"] += q
                cp["sell"] += v_p
                pos -= q
            if abs(pos) < 1e-9:
                cur["qty"] = cur["bought"]
                cur["buy_value"], cur["sell_value"] = tradercore.rupees(cp["buy"]), tradercore.rupees(cp["sell"])
                cur["charges"] = {k: tradercore.rupees(v) for k, v in cp["charges"].items()}
                cur["gross"] = tradercore.rupees(cp["sell"] - cp["buy"])
                cur["net"] = tradercore.rupees(cp["sell"] - cp["buy"] - cp["charges"]["total"])
                stop = stops.get((d, sym))
                avg_buy = cur["buy_value"] / cur["bought"] if cur["bought"] else 0
                avg_sell = cur["sell_value"] / cur["sold"] if cur["sold"] else 0
                if cur["side"] == "long":
                    cur["risk"] = round(cur["qty"] * (avg_buy - stop), 2) if stop and avg_buy > stop else None
                else:
                    cur["risk"] = round(cur["qty"] * (stop - avg_sell), 2) if stop and stop > avg_sell else None
                cur["R"] = round(cur["net"] / cur["risk"], 3) if cur["risk"] else None
                cur["stop"] = stop
                cur["avg_buy"], cur["avg_sell"] = round(avg_buy, 4), round(avg_sell, 4)
                trades.append(cur)
                cur = None
        if cur is not None:
            still_open.append({"date": d, "symbol": sym, "qty": round(pos, 6)})
    return trades, still_open


def entry_slippage(state, trades):
    """The autopilot's entry slippage on these round trips: how much worse each fill was than its signal, from
    the paper positions it recorded. {"trades", "per_share", "R", "rupees"} or None when there is none.
    R is the slippage over the risk a share at the signal (signal to stop): what the delay cost in R. bp is the
    slippage in basis points of the signal price: the price's drift between the signal and the pass, on top of the
    bp the paper fill already pays. Not a cost to give edge.py --slippage-bp: paper fills at Yahoo's last trade, so
    the spread and the queue only show on live fills."""
    keys = {(t["date"], t["symbol"]) for t in trades}
    got = []
    for leg in (state or {}).get("paper_legs", []):
        if leg.get("auto") and (leg.get("date"), leg.get("symbol")) in keys and leg.get("signal") is not None:
            risk = abs(float(leg["signal"]) - float(leg["stop"]))
            sl = float(leg.get("slippage") or 0)
            bp = 1e4 * sl / float(leg["signal"]) if float(leg["signal"]) else 0.0
            got.append((sl, sl / risk if risk else 0.0, sl * float(leg.get("qty") or 0), bp))
    if not got:
        return None
    n = len(got)
    return {"trades": n, "per_share": round(sum(g[0] for g in got) / n, 2), "R": round(sum(g[1] for g in got) / n, 3),
            "rupees": round(sum(g[2] for g in got), 2), "bp": round(sum(g[3] for g in got) / n, 2)}


def performance(trades, capital=None):
    """Profit factor (rupees won / rupees lost), payoff ratio (the average win / the average loss), expectancy (the
    average net a trade) and the worst fall of the running net from its high, in rupees and as a % of `capital`.
    trades: in time order, each with "net" (after charges). None where a number cannot be worked out."""
    nets = [float(t["net"]) for t in trades]
    if not nets:
        return {"trades": 0}
    won = [n for n in nets if n > 0]
    lost = [-n for n in nets if n <= 0]
    cum = peak = dd = 0.0
    for n in nets:
        cum += n
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    return {"trades": len(nets),
            "profit_factor": round(sum(won) / sum(lost), 2) if sum(lost) > 0 else None,
            "payoff": round((sum(won) / len(won)) / (sum(lost) / len(lost)), 2) if won and lost and sum(lost) > 0 else None,
            "expectancy": round(sum(nets) / len(nets), 2), "max_drawdown": round(dd, 2),
            "max_drawdown_pct": round(100.0 * dd / capital, 2) if capital else None}


def performance_text(p):
    """One line for the reports."""
    if not p or not p.get("trades"):
        return ""
    pf = "n/a (no losing trade)" if p["profit_factor"] is None else "%.2f" % p["profit_factor"]
    return "profit factor %s, payoff %s, expectancy %s a trade, worst fall %s%s" % (
        pf, "n/a" if p["payoff"] is None else "%.2f" % p["payoff"], _signed(p["expectancy"]), _money(p["max_drawdown"]),
        (" (%.2f %% of the budget)" % p["max_drawdown_pct"]) if p.get("max_drawdown_pct") is not None else "")


def journal_summary(trades, capital=None):
    if not trades:
        return {"trades": 0}
    nets = [t["net"] for t in trades]
    wins = [n for n in nets if n > 0]
    streak = worst = 0
    for n in nets:
        streak = streak + 1 if n <= 0 else 0
        worst = max(worst, streak)
    rs = [t["R"] for t in trades if t["R"] is not None]
    by_day, by_sym = {}, {}
    for t in trades:
        by_day[t["date"]] = tradercore.money_sum((by_day.get(t["date"], 0), t["net"]))
        by_sym[t["symbol"]] = tradercore.money_sum((by_sym.get(t["symbol"], 0), t["net"]))
    return {"trades": len(trades), "wins": len(wins), "win_pct": round(100.0 * len(wins) / len(trades), 1),
            "net": tradercore.money_sum(nets), "gross": tradercore.money_sum(t["gross"] for t in trades),
            "charges": tradercore.money_sum(t["charges"]["total"] for t in trades),
            "avg_R": round(sum(rs) / len(rs), 3) if rs else None, "best": max(nets), "worst": min(nets),
            "longest_losing_streak": worst, "by_day": by_day, "by_symbol": by_sym,
            "performance": performance(trades, capital)}


def _signed(x):
    return "%s%s" % ("-" if x < 0 else "+", _money(abs(x)))


def stop_slippage(trades):
    """How far past the stop the trades that went out at or through it filled, in basis points of the stop:
    {"live": {...}, "paper": {...}}, each {"trades", "avg_bp", "p80_bp", "worst_bp"}, or None for none. The live
    figure is what "stop_slippage_bp" in trader/config.json should cover (paper only pays the modelled bp)."""
    out = {}
    for kind in ("live", "paper"):
        bps = []
        for t in trades:
            stop = t.get("stop")
            if not stop or bool(t.get("paper")) != (kind == "paper"):
                continue
            if t["side"] == "long" and t.get("avg_sell") and t["avg_sell"] <= stop + 0.005:
                bps.append(1e4 * (stop - t["avg_sell"]) / stop)
            elif t["side"] == "short" and t.get("avg_buy") and t["avg_buy"] >= stop - 0.005:
                bps.append(1e4 * (t["avg_buy"] - stop) / stop)
        if bps:
            bps.sort()
            out[kind] = {"trades": len(bps), "avg_bp": round(sum(bps) / len(bps), 1),
                         "p80_bp": round(bps[min(len(bps) - 1, int(0.8 * len(bps)))], 1), "worst_bp": round(bps[-1], 1)}
        else:
            out[kind] = None
    return out


def cmd_journal(a):
    cfg = read_json(a.config, "config", required=False) or {}
    state = load_state(a.state)
    paper = True if a.paper else False if a.live else None
    trades, still_open = round_trips(state, a.date_from, a.date_to, paper, cfg.get("charges"))
    s = journal_summary(trades, cfg.get("budget"))
    if a.json:
        print(json.dumps({"summary": s, "trades": trades, "open": still_open,
                          "entry_slippage": entry_slippage(state, trades), "stop_slippage": stop_slippage(trades)},
                         indent=2))
        return 0 if trades else 1
    if not trades:
        print("No closed trades%s in %s." % (" in that range" if a.date_from or a.date_to else "", a.state))
        return 1
    print("%-10s %-14s %5s %12s %12s %10s %10s %7s" % ("date", "symbol", "qty", "bought", "sold", "charges", "net",
                                                         "R"))
    for t in trades:
        print("%-10s %-14s %5s %12s %12s %10s %10s %7s%s" % (
            t["date"], t["symbol"], _str_num(t["qty"]), _money(t["buy_value"]), _money(t["sell_value"]),
            _money(t["charges"]["total"]), _signed(t["net"]), ("%+.2f" % t["R"]) if t["R"] is not None else "-",
            "  paper" if t["paper"] else ""))
    print("")
    print("%d trades, %d won (%.1f %%). Net %s after %s of charges (%s before). Average R %s." % (
        s["trades"], s["wins"], s["win_pct"], _signed(s["net"]), _money(s["charges"]), _signed(s["gross"]),
        ("%+.2f" % s["avg_R"]) if s["avg_R"] is not None else "n/a (no stop recorded)"))
    print("Best %s, worst %s, longest run of losing trades %d." % (_signed(s["best"]), _signed(s["worst"]),
                                                                  s["longest_losing_streak"]))
    print(performance_text(s["performance"])[:1].upper() + performance_text(s["performance"])[1:] + ".")
    slip = entry_slippage(state, trades)
    if slip:
        print("Entry slippage (the autopilot's fills against their signals): %+.2f a share, %+.1f bp, %+.3f R a trade "
              "on average, %s over %d trade%s." % (slip["per_share"], slip.get("bp", 0), slip["R"],
                                                   _money(slip["rupees"]), slip["trades"],
                                                   "" if slip["trades"] == 1 else "s"))
    ss = stop_slippage(trades)
    for kind in ("live", "paper"):
        x = ss.get(kind)
        if x:
            print("Stop slippage, %s (%d trade%s out at or past the stop): %+.1f bp on average, %+.1f bp at the 80th "
                  "percentile, %+.1f bp worst, against the stop.%s"
                  % (kind, x["trades"], "" if x["trades"] == 1 else "s", x["avg_bp"], x["p80_bp"], x["worst_bp"],
                     (" Your stop_slippage_bp is %s: the 80th percentile is the figure to cover%s."
                      % (_str_num(float(cfg.get("stop_slippage_bp") or 0)),
                         "" if x["trades"] >= 20 else ", once there are 20 such trades")) if kind == "live" else ""))
    for o in still_open:
        print("Still open: %s %s on %s (not counted)." % (_str_num(o["qty"]), o["symbol"], o["date"]))
    if s["trades"] < 30:
        print("Under 30 trades says little either way: keep the journal going before judging the setup.")
    print("Charges here are worked from Zerodha's rates; your contract notes are the final word.")
    return 0


def cmd_tax(a):
    cfg = read_json(a.config, "config", required=False) or {}
    start, end = fy_bounds(a.fy)
    state = load_state(a.state)
    trades, still_open = round_trips(state, start, end, True if a.include_paper == "only" else
                                     None if a.include_paper == "yes" else False, cfg.get("charges"))
    gross = tradercore.money_sum(t["gross"] for t in trades)          # the tax year's figures: exact sums
    ch = {k: tradercore.money_sum(t["charges"][k] for t in trades) for k in ("brokerage", "stt", "exchange", "sebi",
                                                                             "stamp", "gst", "total")}
    turnover = tradercore.money_sum(abs(t["gross"]) for t in trades)
    doc = {"fy": a.fy.upper().replace(" ", ""), "from": start, "to": end, "trades": len(trades), "gross": gross,
           "charges": ch, "net": tradercore.money_sum((gross, -ch["total"])), "turnover": turnover,
           "paper": a.include_paper, "open": still_open}
    if a.csv:
        import csv
        d = os.path.dirname(a.csv)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(a.csv, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["date", "symbol", "qty", "buy_value", "sell_value", "gross_pnl", "brokerage", "stt",
                        "exchange", "sebi", "stamp", "gst", "charges", "net_pnl", "paper"])
            for t in trades:
                c = t["charges"]
                w.writerow([t["date"], t["symbol"], _str_num(t["qty"]), "%.2f" % t["buy_value"], "%.2f" % t["sell_value"],
                            "%.2f" % t["gross"], c["brokerage"], c["stt"], c["exchange"], c["sebi"], c["stamp"],
                            c["gst"], c["total"], "%.2f" % t["net"], "yes" if t["paper"] else "no"])
    if a.json:
        print(json.dumps(doc, indent=2))
        return 0
    print("%s (%s to %s), intraday equity: speculative business income." % (doc["fy"], start, end))
    if a.include_paper != "no":
        print("PAPER trades are included: they are not real income.")
    print("  %d round trips. Gross P&L %s." % (len(trades), _signed(gross)))
    print("  Charges %s: brokerage %s, STT %s, exchange %s, SEBI %s, stamp duty %s, GST %s." % (
        _money(ch["total"]), _money(ch["brokerage"]), _money(ch["stt"]), _money(ch["exchange"]), _money(ch["sebi"]),
        _money(ch["stamp"]), _money(ch["gst"])))
    print("  Net after charges %s." % _signed(doc["net"]))
    print("  Turnover for the tax-audit limits (each trade's profit or loss, added up without signs): %s."
          % _money(turnover))
    for o in still_open:
        print("  Still open: %s %s on %s (not counted)." % (_str_num(o["qty"]), o["symbol"], o["date"]))
    if a.csv:
        print("Wrote %s, one row per trade." % a.csv)
    print("A worksheet, not tax advice. Speculative losses only set off against speculative income. File with "
          "ITR-3; check it against your broker's tax P&L (Zerodha Console) and ask a chartered accountant.")
    return 0
