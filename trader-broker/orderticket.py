"""One order ticket, in words and for Kite: what Claude shows before an order and the yes it waits for.

plain() says an order the way a person reads it (side, quantity, type, stop and target, the most it can lose
after charges); tool_input() is the exact call for Zerodha's hosted Kite connector; parse_yes() reads the reply,
and only a plain yes to one order, or an explicit batch yes, approves anything. render() and ticket_json() show a
ticket with its status from the broker log. Never places an order."""

import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import tradercore  # noqa: E402
from store import status_of  # noqa: E402
from tradercore import as_float as _f, fingerprint, indian_commas, order_charges  # noqa: E402


TIF_WORDS = {"day": "good for today", "ioc": "immediate or cancel"}
PRODUCT_WORDS = {"MIS": "intraday (MIS)", "CNC": "delivery (CNC)"}
KITE_TYPES = {"market": "MARKET", "limit": "LIMIT", "stop": "SL-M", "stop_limit": "SL"}
CHARGES = tradercore.charges("zerodha")  # equity intraday on the NSE: core/brokers/zerodha.json
KITE_TOOL = "orders"      # Zerodha's hosted Kite connector (mcp.kite.trade): one tool, the action in "mode"
MARKET_PROTECTION = -1   # Kite's automatic market protection: API MARKET and SL-M orders without it are rejected
                         # (from 1 April 2026); a percentage 1 to 100 sets it by hand
YES_WORDS = ("yes", "y")
BATCH_WORDS = {"all", "every", "everything", "rest", "remaining", "them", "both", "batch", "each"}
DOUBT_WORDS = {"no", "not", "dont", "don't", "wait", "cancel", "stop", "but", "maybe", "later",
               "hold", "unless", "if"}


# ---------------------------------------------------------------- the order


def _str_num(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        f = float(v)
        return str(int(f)) if f == int(f) else repr(f)
    return str(v)


def tradingsymbol(sym):
    """INFY.NS -> INFY: Kite names NSE stocks without Yahoo's suffix."""
    s = str(sym or "").strip().upper()
    return s[:-3] if s.endswith(".NS") else s


def _kite_price(v):
    return round(float(v), 2)


def kite_call(order, side, typ, qty, price=None, trigger=None):
    """One order for the Kite connector's orders tool (mode place). Kite takes numbers as numbers."""
    out = {"mode": "place", "variety": "regular", "exchange": str(order.get("exchange") or "NSE").upper(),
           "tradingsymbol": tradingsymbol(order.get("symbol")), "transaction_type": side.upper(),
           "quantity": int(round(float(qty))), "product": str(order.get("product") or "MIS").upper(),
           "order_type": KITE_TYPES.get(typ, typ.upper()),
           "validity": str(order.get("time_in_force") or "day").upper()}
    if price is not None:
        out["price"] = _kite_price(price)
    if trigger is not None:
        out["trigger_price"] = _kite_price(trigger)
    if out["order_type"] in ("MARKET", "SL-M"):
        out["market_protection"] = MARKET_PROTECTION
    out["tag"] = "dts" + fingerprint(order)[:8]
    return out


def tool_input(order):
    """The Kite calls for this order, in the order Claude makes them:
    [{"step", "when", "tool", "input"}]. A bracket is three orders: Kite has no
    bracket for equity, so the stop-loss and the target go in after the entry
    fills, and the one left open is canceled when the other fills.
    "why" and "plan" are ours and are never sent."""
    side = str(order.get("side", "buy")).lower()
    typ = str(order.get("type", "market")).lower()
    qty = order.get("qty")
    first = kite_call(order, side, typ, qty,
                      order.get("limit_price") if typ in ("limit", "stop_limit") else None,
                      order.get("stop_price") if typ in ("stop", "stop_limit") else None)
    calls = [{"step": "entry" if side == "buy" or is_bracket(order) else "order", "when": "now", "tool": KITE_TOOL,
              "input": first}]
    if is_bracket(order):
        out = "sell" if side == "buy" else "buy"
        if order.get("stop_loss_stop_price") is not None:
            if order.get("stop_loss_limit_price") is not None:
                leg = kite_call(order, out, "stop_limit", qty, order["stop_loss_limit_price"],
                                order["stop_loss_stop_price"])
            else:
                leg = kite_call(order, out, "stop", qty, None, order["stop_loss_stop_price"])
            calls.append({"step": "stop-loss", "when": "after the entry fills", "tool": KITE_TOOL, "input": leg})
        if order.get("take_profit_limit_price") is not None:
            calls.append({"step": "target", "when": "after the entry fills", "tool": KITE_TOOL,
                          "input": kite_call(order, out, "limit", qty, order["take_profit_limit_price"])})
    return calls


def _money(v):
    f = float(v)
    s = indian_commas("{:.2f}".format(f))
    return "₹" + (s[:-3] if s.endswith(".00") else s)


def _p(v):
    return "%.2f" % float(v)


def is_bracket(order):
    oc = str(order.get("order_class") or "").lower()
    legs = order.get("take_profit_limit_price") is not None or order.get("stop_loss_stop_price") is not None
    return oc == "bracket" or (not oc and legs)


def max_loss(order):
    """(rupees, stop) lost if the stop fills exactly at the stop, charges included, or (None, stop)."""
    stop = _f(order.get("stop_loss_stop_price")) or _f((order.get("plan") or {}).get("stop"))
    q = _f(order.get("qty"))
    if not stop or not q:
        return None, stop
    plan = order.get("plan") or {}
    if str(order.get("type", "market")) == "limit" and _f(order.get("limit_price")):
        entry = _f(order["limit_price"])
    elif _f(plan.get("max_loss")) is not None:
        return round(_f(plan["max_loss"]), 2), stop
    else:
        entry = _f(plan.get("entry"))
    if not entry:
        return None, stop
    risk = abs(entry - stop)
    buy, sell = (entry, stop) if stop < entry else (stop, entry)       # a stop overhead is a short's buy back
    ch = order_charges("buy", q * buy)["total"] + order_charges("sell", q * sell)["total"]
    return round(q * int(round(risk * 100)) / 100.0 + ch, 2), stop


def plain_parts(order):
    """The ticket in plain words, one part per line."""
    side = str(order.get("side", "")).upper()
    sym = order.get("symbol", "?")
    typ = str(order.get("type", "market"))
    tif = TIF_WORDS.get(str(order.get("time_in_force", "day")), order.get("time_in_force"))
    prod = str(order.get("product") or "MIS").upper()
    tif = "%s, %s" % (PRODUCT_WORDS.get(prod, prod), tif)
    if is_bracket(order):
        how = "limit %s" % _p(order["limit_price"]) if typ == "limit" and order.get("limit_price") else typ
        parts = ["%s %s %s, %s, %s" % ("SELL SHORT" if side == "SELL" else side, _str_num(order.get("qty")), sym,
                                       how, tif)]
        if order.get("stop_loss_stop_price") is not None:
            leg = "stop-loss %s" % _p(order["stop_loss_stop_price"])
            if order.get("stop_loss_limit_price") is not None:
                leg += " (limit %s)" % _p(order["stop_loss_limit_price"])
            parts.append(leg)
        if order.get("take_profit_limit_price") is not None:
            parts.append("target %s" % _p(order["take_profit_limit_price"]))
        loss, stop = max_loss(order)
        if loss is not None:
            parts.append("max loss about %s with charges if the stop fills at %s (it can fill worse in a fast "
                         "market)" % (_money(loss), _p(stop)))
        return parts
    if order.get("notional") is not None:
        what = "%s of %s" % (_money(order["notional"]), sym)
    else:
        q = _str_num(order.get("qty"))
        what = "%s share%s of %s" % (q, "" if q == "1" else "s", sym)
    if typ == "limit":
        how = "limit order at %s" % _money(order.get("limit_price"))
    elif typ == "stop":
        how = "stop order at %s" % _money(order.get("stop_price"))
    elif typ == "stop_limit":
        how = "stop %s, limit %s" % (_money(order.get("stop_price")), _money(order.get("limit_price")))
    else:
        how = "%s order" % typ.replace("_", " ")
    return ["%s %s, %s, %s" % (side, what, how, tif)]


def plain(order):
    """BUY 41 INFY.NS, market, intraday (MIS), good for today / stop-loss 1149.80 / target 1181.90 /
    max loss about ₹489 with charges ..."""
    return " / ".join(plain_parts(order))


def amount_numbers(order):
    nums = []
    for k in ("notional", "qty", "limit_price", "stop_loss_stop_price", "take_profit_limit_price",
              "stop_loss_limit_price"):
        if order.get(k) is not None:
            v = _f(order[k])
            if v is not None:
                nums.append(v)
    loss, _ = max_loss(order)
    if loss is not None:
        nums.append(loss)
    return nums


def parse_yes(reply, order, batch_symbols=()):
    """Is this reply an explicit yes for THIS one order? Returns (ok, why)."""
    raw = (reply or "").strip()
    if not raw:
        return False, "the reply is empty"
    if "?" in raw:
        return False, "the reply is a question, not a yes"
    words = re.findall(r"[a-z']+", raw.lower())
    if not words or words[0] not in YES_WORDS:
        return False, "only a reply that starts with \"yes\" counts (not ok, sure, go, do it)"
    if BATCH_WORDS & set(words):
        return False, "a yes covers one order at a time, not a batch"
    if DOUBT_WORDS & set(words[1:]):
        return False, "the reply has a condition or a doubt in it; ask again"
    sym = str(order.get("symbol", "")).upper()
    tokens = set(re.findall(r"[A-Z][A-Z0-9&.\-]{0,19}", raw.upper()))
    tokens |= {t[:-3] for t in tokens if t.endswith(".NS")}
    others = {s.upper() for s in batch_symbols} - {sym}
    others |= {o[:-3] for o in others if o.endswith(".NS")}
    others -= {sym[:-3] if sym.endswith(".NS") else sym}
    named = tokens & others
    if named:
        return False, "the reply names %s, but this order is for %s" % (", ".join(sorted(named)), sym)
    nums = [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", raw)]
    if nums:
        want = amount_numbers(order)
        if not any(abs(n - w) < 0.005 for n in nums for w in want):
            return False, "the reply says %s, but this order is %s" % (
                ", ".join(_str_num(n) for n in nums), plain(order))
    return True, "explicit yes for %s" % plain(order)


# ---------------------------------------------------------------- rendering

def broker_name(cfg):
    b = str(cfg.get("broker", "zerodha")).lower()
    return {"zerodha": "Zerodha Kite", "kite": "Zerodha Kite"}.get(b, b)


def render(order, idx, total, cfg, risk, state, today):
    ready, label, rv = status_of(order, risk, state, today)
    paper = cfg.get("paper", True)
    acct = "PAPER account (filled here, no broker)" if paper else "LIVE ACCOUNT, REAL MONEY, %s" % broker_name(cfg)
    lines = ["ORDER %d of %d, %s" % (idx, total, acct)]
    for part in plain_parts(order):
        lines.append("  " + part)
    if order.get("why"):
        lines.append("  why: " + order["why"])
    lines.append("  " + label)
    for w in (rv or {}).get("warnings", []):
        lines.append("  note: " + w)
    calls = tool_input(order)
    if paper:
        lines.append("  On your yes, ticket.py paper fills it at the live price. For a live account Claude")
        lines.append("  would make these calls to the Kite connector's orders tool:")
    else:
        lines.append("  Claude will call the Kite connector's orders tool with exactly:")
    for c in calls:
        lines.append("    %s (%s): %s" % (c["step"], c["when"], json.dumps(c["input"])))
    if is_bracket(order):
        lines.append("  Kite has no bracket for stocks: the stop-loss and the target go in once the entry fills,")
        lines.append("  and when one of them fills the other must be canceled (orders, mode cancel).")
    if ready:
        lines.append("  Reply \"yes\" to %s this one order, or \"no\" to skip it."
                     % ("paper trade" if paper else "place"))
        if not paper:
            lines.append("  Kite then asks again (its approval form, or a link to sign in and confirm): nothing is")
            lines.append("  placed until you approve it there.")
    return "\n".join(lines), ready


def ticket_json(order, idx, cfg, risk, state, today):
    ready, label, rv = status_of(order, risk, state, today)
    loss, stop = max_loss(order)
    return {"index": idx, "ready": ready, "status": label, "plain": plain(order),
            "fingerprint": fingerprint(order), "paper": bool(cfg.get("paper", True)),
            "broker": cfg.get("broker", "zerodha"), "tool": KITE_TOOL,
            "calls": tool_input(order), "why": order.get("why", ""),
            "bracket": is_bracket(order), "max_loss": loss, "stop": stop}
