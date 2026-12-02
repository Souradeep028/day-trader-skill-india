"""The replay engine of the edge report: one opening-range rule traded on one stock's prepared sessions.

trigger finds the bar a rule fires on (its setup, side and filters); entry_at sizes the trade (the most it can lose
after charges) with its stop and target on the stock's tick; play walks the bars to the stop, the target or the
flat-by, filling as realism says (FILLS: perfect, or a slippage in basis points on market fills); baseline_trades
are the same trades without the setup, the null the rule must beat; stats and bootstrap judge them."""

import math
import os
import random
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import tradercore  # noqa: E402
from tradercore import round_trip  # noqa: E402


OPEN_MIN = 9 * 60 + 15
LATE_SLOT = 62            # the 14:25 bar, closing at 14:30
LATE_MOVE_PCT = 0.5
FILLS = {"close": {"entry_delay": 0, "target_through": 0, "slippage_bp": 0.0},
         "realistic": {"entry_delay": 1, "target_through": 1, "slippage_bp": 3.0}}
SENSITIVITY_BP = (0.0, 3.0, 6.0)
BOOTSTRAP = 1000
MIN_RISK_PCT = 0.05
GAP_PCT = 1.0


class EdgeError(Exception):
    pass


class NoConnection(EdgeError):
    """No data source could be reached at all: the network is down, not the data."""


# ---------------------------------------------------------------- money and ticks (as in trader-budget / trader-exit)


def tick_down(x, tick):
    return round(math.floor(x / tick + 1e-6) * tick, 2)


def tick_up(x, tick):
    return round(math.ceil(x / tick - 1e-6) * tick, 2)


def tick_round(x, tick):
    return round(math.floor(x / tick + 0.5 + 1e-6) * tick, 2)


def size_for(entry, stop, max_loss, max_order, rates=None, stop_bp=0):
    """trader-budget's max-loss rule (charges included) and its max-order cap. A stop under the entry is
    a buy; a stop over it is a short sale, bought back at the stop. stop_bp (the config's stop_slippage_bp):
    the max loss is measured as if the SL-M filled that many basis points past its trigger, as trader-budget
    and trader-risk measure it, so a trade sized here is one the risk check passes."""
    long = stop < entry
    out = tradercore.slipped_stop(stop, long, stop_bp)
    risk = abs(entry - out)
    if risk <= 0 or abs(entry - stop) <= 0:
        return 0
    buy, sell = (entry, out) if long else (out, entry)
    qty = min(int(math.floor(max_loss / risk + 1e-9)), int(math.floor(max_order / entry + 1e-9)))
    while qty > 0 and qty * risk + round_trip(qty, buy, sell, rates) > max_loss + 0.005:
        qty -= 1
    return max(qty, 0)


def trigger(s, setup, long, cfg):
    """(entry bar, tight stop, wide stop, fill) for one session, or None. Prices are raw; the trade rounds
    them. fill is None for a close entry (the bar's close); a stop entry fills inside the bar."""
    B, first = s["bars"], cfg["first_slot"]
    last_entry = min(cfg["last_entry_slot"], len(B) - 1)           # an unfinished session: its closed bars only
    if setup in ("orb15s", "orb30s"):
        # a buy-stop resting a tick over the range high (a sell-stop a tick under the low) from the first bar
        # that STARTS inside the entry window: it fills the moment the price gets there, or at the open of a
        # bar that gaps through it
        n = 3 if setup == "orb15s" else 6
        oh = max(b[1] for b in B[:n])
        ol = min(b[2] for b in B[:n])
        t = s["tick"]
        trig = tick_up(oh + t, t) if long else tick_down(ol - t, t)
        k = next((k for k in range(max(n, first + 1), last_entry + 1)
                  if (B[k][1] >= trig if long else B[k][2] <= trig)), None)
        if k is None:
            return None
        fill = max(trig, B[k][0]) if long else min(trig, B[k][0])
        return k, (oh + ol) / 2.0, ol if long else oh, fill
    if setup in ("orb15", "orb30"):
        n = 3 if setup == "orb15" else 6
        oh = max(b[1] for b in B[:n])
        ol = min(b[2] for b in B[:n])
        k = next((k for k in range(max(n, first), last_entry + 1)
                  if (B[k][3] > oh if long else B[k][3] < ol)), None)
        return None if k is None else (k, (oh + ol) / 2.0, ol if long else oh, None)
    if setup == "pdb":
        level = s["prev_high"] if long else s["prev_low"]
        if level is None:
            return None
        k = next((k for k in range(max(1, first), last_entry + 1)
                  if (B[k][3] > level >= B[k - 1][3] if long else B[k][3] < level <= B[k - 1][3])), None)
    elif setup == "late":
        k = int(cfg.get("late_slot", LATE_SLOT))
        nifty, n_open = s.get("nifty") or {}, s.get("n_open")
        if k >= len(B) or k not in nifty or not n_open:
            return None
        move = 100.0 * (nifty[k][3] / n_open - 1)
        need = float(cfg.get("late_move_pct", LATE_MOVE_PCT))
        if (move < need) if long else (move > -need):
            return None
        if long:
            return k, min(b[2] for b in B[k - 5:k + 1]), min(b[2] for b in B[:k + 1]), None
        return k, max(b[1] for b in B[k - 5:k + 1]), max(b[1] for b in B[:k + 1]), None
    elif setup == "vwap":
        vw, day_open = s["vwap"], B[0][0]
        k = next((k for k in range(max(3, first), last_entry + 1) if vw[k] and vw[k - 1] and (
            (B[k - 1][3] > vw[k - 1] and B[k][2] <= vw[k] < B[k][3] and B[k][3] > day_open) if long else
            (B[k - 1][3] < vw[k - 1] and B[k][1] >= vw[k] > B[k][3] and B[k][3] < day_open))), None)
    else:
        raise EdgeError("unknown setup %r" % setup)
    if k is None:
        return None
    if long:
        return k, B[k][2], min(b[2] for b in B[:k + 1]), None
    return k, B[k][1], max(b[1] for b in B[:k + 1]), None


def entry_at(s, setup, side, stop_rule, target_r, cfg):
    """The rule's entry in one (possibly unfinished) session: {slot, fill, entry, stop, target, risk, qty, time,
    cost_pct, filters}, or None. Uses only the bars up to the entry: what a trader knew at that moment.
    trades_for() replays the exit on the rest of the day; trader-broker's autopilot uses it live."""
    long = side == "long"
    slip = cfg["slippage_ticks"]
    got = trigger(s, setup, long, cfg)
    if got is None:
        return None
    k, tight, wide, fill = got
    B, t = s["bars"], s["tick"]
    fk = k if fill is None else k - 1        # the last bar the filters may see
    px = B[k][3] if fill is None else fill
    delay = int(cfg.get("entry_delay") or 0) if fill is None else 0
    slot = k
    latency = int(cfg.get("latency_min") or 0) if fill is None else 0
    if latency and s.get("minutes"):
        # 1-minute bars (research.py): the order meets the open of the minute `latency` minutes after the
        # signal bar closed, inside the next 5-minute bar, where only the stop counts
        close_min = OPEN_MIN + 5 * (k + 1)
        px = s["minutes"].get(close_min + latency)
        if px is None or k + 1 >= len(B) or k + 1 >= cfg["flat_slot"]:
            return None
        delay, slot = 0, k + 1
        at_entry = close_min + latency
    else:
        at_entry = None
    if delay:
        # the order goes in once the signal bar has closed: it meets the open of a later bar
        slot = k + delay
        if slot >= len(B) or slot >= cfg["flat_slot"]:
            return None
        px = B[slot][0]
    bp = float(cfg.get("slippage_bp") or 0) / 1e4
    raw = tight if stop_rule == "tight" else wide
    if long:
        entry, stop = tick_up(px * (1 + bp) + slip * t, t), tick_down(raw, t)
        risk = round(entry - stop, 2)
    else:
        entry, stop = tick_down(px * (1 - bp) - slip * t, t), tick_up(raw, t)
        risk = round(stop - entry, 2)
    if risk <= 0 or risk < entry * MIN_RISK_PCT / 100.0:
        return None
    target = tick_round(entry + target_r * risk if long else entry - target_r * risk, t)
    if target <= 0:
        return None
    qty = size_for(entry, stop, cfg["max_loss"], cfg["max_order"], cfg.get("charges"),
                   cfg.get("stop_slippage_bp") or 0)
    if qty <= 0:
        return None
    sign = 1 if long else -1
    at_stop = round_trip(qty, *((entry, stop) if long else (stop, entry)), rates=cfg.get("charges"))
    # the filters see only what was known at the entry: the entry bar's close for a close entry, the bar
    # before it for a stop entry (which fills inside its bar)
    close = B[fk][3]
    n_at = s["nifty"].get(fk, (None,) * 4)[3] if s["nifty"] else None
    n_open, s_open = s["n_open"], B[0][0]
    prior = [b[4] for b in B[:fk]]
    avg_v = sum(prior) / float(len(prior)) if prior else 0
    cost_pct = round(100.0 * at_stop / (qty * risk), 2)
    at_min = OPEN_MIN + 5 * (k + 1 if fill is None else k)
    filt = {
        "none": True,
        "with_nifty": bool(n_open and n_at and (n_at > n_open if long else n_at < n_open)),
        "stronger": bool(n_open and n_at and sign * ((close / s_open - 1) - (n_at / n_open - 1)) > 0),
        "volume": bool(avg_v and B[fk][4] >= avg_v),
        "no_gap": bool(s["prev_close"] and abs(s_open / s["prev_close"] - 1) * 100 < GAP_PCT),
        "calm_vix": bool(s["calm"]),
        "low_cost": cost_pct <= cfg["max_cost_pct"],
        "not_expiry": not s["expiry"],
        "not_10_to_11": not 600 <= at_min < 660,
    }
    if delay:
        at_min = OPEN_MIN + 5 * slot
    if at_entry is not None:
        at_min = at_entry
    return {"slot": slot, "fill": fill, "entry": entry, "stop": stop, "target": target, "risk": risk, "qty": qty,
            "time": "%d:%02d" % divmod(at_min, 60), "cost_pct": cost_pct, "filters": filt,
            "delayed": bool(delay) or at_entry is not None,
            "slip_bp": float(cfg.get("slippage_bp") or 0), "through": int(cfg.get("target_through") or 0)}


def exit_on(bar, e, long, slip, tick, first=False):
    """(outcome, price) if this bar takes the trade out, else None: the stop first in a bar that touches both.
    first: the entry bar of a stop entry, where only the stop counts (the order inside the bar is unknown)."""
    o, h, l, c, v = bar
    stop, target = e["stop"], e["target"]
    bp = float(e.get("slip_bp") or 0) / 1e4           # a stop is a market order once triggered: it pays the bp too
    through = int(e.get("through") or 0) * tick       # a resting target fills only when the price trades through
    if first:
        if (l <= stop) if long else (h >= stop):
            return "stop", (tick_down(stop * (1 - bp) - slip * tick, tick) if long
                            else tick_up(stop * (1 + bp) + slip * tick, tick))
        return None
    if long and l <= stop:
        return "stop", tick_down(min(stop, o) * (1 - bp) - slip * tick, tick)
    if not long and h >= stop:
        return "stop", tick_up(max(stop, o) * (1 + bp) + slip * tick, tick)
    if (h >= target + through) if long else (l <= target - through):
        return "target", target
    return None


def flat_price(bar, long, slip, tick, bp=0.0):
    f = float(bp or 0) / 1e4
    return tick_down(bar[3] * (1 - f) - slip * tick, tick) if long else tick_up(bar[3] * (1 + f) + slip * tick, tick)


def trades_for(sym, sessions, setup, side, stop_rule, target_r, cfg):
    """Every trade one rule takes on one stock's prepared sessions: [{date, time, side, entry, stop,
    target, exit, outcome, qty, charges, pnl, R_gross, R, cost_pct, filters: {name: bool}}]."""
    out = []
    for s in sessions:
        e = entry_at(s, setup, side, stop_rule, target_r, cfg)
        if e is not None:
            out.append(play(sym, s, e, side, cfg))
    return out


def play(sym, s, e, side, cfg):
    """One entry played out to its exit on the rest of the session: the trade dict trades_for returns."""
    long = side == "long"
    last, slip = cfg["flat_slot"], cfg["slippage_ticks"]
    B, t, k = s["bars"], s["tick"], e["slot"]
    # a fill inside its bar (a stop entry, or a delayed entry at the bar's open): only the stop counts in that
    # bar, since the order of its high and low is unknown
    hit = exit_on(B[k], e, long, slip, t, first=True) if (e["fill"] is not None or e.get("delayed")) else None
    j = k + 1
    while hit is None and j <= last:
        hit = exit_on(B[j], e, long, slip, t)
        j += 1
    outcome, exit_px = hit if hit else ("close", flat_price(B[last], long, slip, t, e.get("slip_bp")))
    exit_px = max(exit_px, 0.01)
    sign = 1 if long else -1
    entry, qty, risk = e["entry"], e["qty"], e["risk"]
    buy, sell = (entry, exit_px) if long else (exit_px, entry)
    charges = round_trip(qty, buy, sell, cfg.get("charges"))
    pnl = round(sign * qty * (exit_px - entry) - charges, 2)
    return {"symbol": sym, "date": s["date"], "time": e["time"], "slot": k, "side": side, "entry": entry,
            "stop": e["stop"], "target": e["target"], "exit": exit_px, "outcome": outcome, "qty": qty,
            "risk": risk, "charges": charges, "pnl": pnl, "cost_pct": e["cost_pct"],
            "R_gross": round(sign * (exit_px - entry) / risk, 4), "R": round(pnl / (qty * risk), 4),
            "filters": e["filters"]}


def baseline_trades(trades, prepared, cfg, target_r):
    """The baseline of a rule's trades: EVERY stock on EVERY session, on the rule's side, entered at the first bar
    of the entry window whatever the chart did, with the rule's median stop distance (as a % of the price), its
    target and its exits. It is not limited to the days the rule fired: those days carry what happened later
    (a short fires because the stock fell), which would flatter the baseline. A rule that does not beat it is
    the day's drift (Nifty 50 stocks tend to drift during the session), not its setup."""
    if not trades:
        return []
    long = trades[0]["side"] == "long"
    side = trades[0]["side"]
    risk_pct = statistics.median(t["risk"] / t["entry"] for t in trades)
    k = cfg["first_slot"]
    delay = int(cfg.get("entry_delay") or 0)
    slot = k + delay
    bp = float(cfg.get("slippage_bp") or 0) / 1e4
    slip = cfg["slippage_ticks"]
    dates = cfg.get("dates")
    out = []
    for sym, sessions in sorted(prepared.items()):
        for s in sessions:
            B, t = s["bars"], s["tick"]
            lat = int(cfg.get("latency_min") or 0)
            if lat and s.get("minutes"):
                slot_s, px = k + 1, s["minutes"].get(OPEN_MIN + 5 * (k + 1) + lat)
                late = True
            else:
                slot_s, late = slot, bool(delay)
                px = (B[slot][0] if delay else B[k][3]) if slot < len(B) else None
            if (dates is not None and s["date"] not in dates) or px is None or slot_s >= len(B) \
                    or slot_s >= cfg["flat_slot"]:
                continue
            if long:
                entry = tick_up(px * (1 + bp) + slip * t, t)
                stop = tick_down(entry * (1 - risk_pct), t)
                risk = round(entry - stop, 2)
            else:
                entry = tick_down(px * (1 - bp) - slip * t, t)
                stop = tick_up(entry * (1 + risk_pct), t)
                risk = round(stop - entry, 2)
            if risk <= 0:
                continue
            target = tick_round(entry + target_r * risk if long else entry - target_r * risk, t)
            qty = size_for(entry, stop, cfg["max_loss"], cfg["max_order"], cfg.get("charges"),
                           cfg.get("stop_slippage_bp") or 0)
            if qty <= 0 or target <= 0:
                continue
            e = {"slot": slot_s, "fill": None, "entry": entry, "stop": stop, "target": target, "risk": risk,
                 "qty": qty, "time": "%d:%02d" % divmod(OPEN_MIN + 5 * (slot if delay else k + 1), 60),
                 "cost_pct": None, "filters": {}, "delayed": late,
                 "slip_bp": float(cfg.get("slippage_bp") or 0), "through": int(cfg.get("target_through") or 0)}
            out.append(play(sym, s, e, side, cfg))
    return out


def rerun(prepared, rule, filt, cfg, **fills):
    """One rule and filter again on the prepared sessions, with other fills: [trades]."""
    c = dict(cfg)
    c.update(fills)
    need = filt.split("+")
    ts = []
    for sym, sess in prepared.items():
        ts += [t for t in trades_for(sym, sess, rule["setup"], rule["side"], rule["stop"], rule["target_r"], c)
               if all(t["filters"].get(x, False) for x in need)]
    return ts


def realism(r, prepared, cfg):
    """A rule under realistic fills at 0, 3 and 6 bp of slippage, each with its baseline:
    {"fills": "realistic", "by_bp": [{"bp", "trades", "avg_R", "baseline_R", "beats"}]}."""
    out = []
    for bp in SENSITIVITY_BP:
        fills = dict(FILLS["realistic"], slippage_bp=bp)
        ts = rerun(prepared, r["rule"], r["filter"], cfg, **fills)
        c = dict(cfg)
        c.update(fills)
        bl = baseline_trades(ts, prepared, c, r["rule"]["target_r"])
        a = statistics.mean(t["R"] for t in ts) if ts else None
        b = statistics.mean(t["R"] for t in bl) if bl else None
        out.append({"bp": bp, "trades": len(ts), "avg_R": round(a, 3) if a is not None else None,
                    "baseline_R": round(b, 3) if b is not None else None,
                    "beats": bool(a is not None and b is not None and a > 0 and a > b)})
    return {"fills": "realistic", "by_bp": out}


def stats(trades):
    if not trades:
        return {"trades": 0}
    rs = [t["R"] for t in trades]
    wins = [t for t in trades if t["pnl"] > 0]
    gain = sum(t["pnl"] for t in trades if t["pnl"] > 0)
    loss = -sum(t["pnl"] for t in trades if t["pnl"] < 0)
    eq = peak = dd = 0.0
    for t in sorted(trades, key=lambda x: (x["date"], x["slot"], x["symbol"])):
        eq += t["pnl"]
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return {"trades": len(trades), "win_pct": round(100.0 * len(wins) / len(trades), 1),
            "avg_R": round(statistics.mean(rs), 3), "avg_R_gross": round(statistics.mean(t["R_gross"] for t in trades), 3),
            "pnl": round(sum(t["pnl"] for t in trades), 2), "charges": round(sum(t["charges"] for t in trades), 2),
            "profit_factor": round(gain / loss, 2) if loss else None, "max_drawdown": round(dd, 2),
            "targets": sum(1 for t in trades if t["outcome"] == "target"),
            "stops": sum(1 for t in trades if t["outcome"] == "stop"),
            "closes": sum(1 for t in trades if t["outcome"] == "close")}


def split_dates(all_dates):
    """The first two thirds of the sessions are in-sample, the last third out-of-sample."""
    ds = sorted(all_dates)
    cut = int(math.ceil(len(ds) * 2 / 3.0))
    return set(ds[:cut]), set(ds[cut:]), (ds[0], ds[cut - 1]) if ds else None, (ds[cut], ds[-1]) if len(ds) > cut else None


def bootstrap(trades, resamples=BOOTSTRAP, seed=7):
    """How sure the average R is above zero. Resamples whole sessions (the trades of one day move
    together), so a few big days cannot pass for many independent trades. Returns the 95 % interval of the
    average R and a one-sided p-value that the true average is 0 or less: the larger of the share of resamples
    at or under 0 and the normal tail from the resamples' spread."""
    by_day = {}
    for t in trades:
        x = by_day.setdefault(t["date"], [0.0, 0])
        x[0] += t["R"]
        x[1] += 1
    days = list(by_day.values())
    n = len(days)
    if n < 2:
        return None
    rng = random.Random(seed)
    means = []
    for _ in range(resamples):
        tot = cnt = 0
        for _ in range(n):
            x = days[rng.randrange(n)]
            tot += x[0]
            cnt += x[1]
        means.append(tot / cnt)
    means.sort()
    mean = sum(x[0] for x in days) / sum(x[1] for x in days)
    sd = statistics.pstdev(means)
    normal = 0.5 * math.erfc(mean / sd / math.sqrt(2)) if sd > 0 else (0.0 if mean > 0 else 1.0)
    share = sum(1 for m in means if m <= 0) / float(resamples)
    p = max(normal, share)        # the normal tail resolves small p; the resampled share catches lumpy days
    return {"ci95": [round(means[int(0.025 * resamples)], 3), round(means[int(0.975 * resamples) - 1], 3)],
            "p": float("%.3g" % p)}


def rule_key(setup, side, stop, target_r):
    return {"setup": setup, "side": side, "stop": stop, "target_r": target_r}
