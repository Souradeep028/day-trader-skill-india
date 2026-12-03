"""trader-risk's settings and the small pieces every rule uses.

DEFAULTS are the limits a config.json leaves out (each documented in SKILL.md), with the NSE calendar, the order
types and the charges the rules check against; RiskError is the check's refusal. The time helpers read --now and
the entry window, account() reads the portfolio, and money/_num/_p say amounts the way the report prints them."""

import datetime
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import tradercore  # noqa: E402
from tradercore import as_float as _f, indian_commas, trading_day  # noqa: E402


DEFAULTS = {
    "budget": None, "cash_buffer_pct": 10, "max_position_pct": 75, "max_order_inr": 75000,
    "min_order_inr": 500, "max_loss_per_trade_inr": 500, "max_daily_loss_inr": 1500, "max_trades_per_day": 3,
    "max_orders_per_day": 10, "min_reward_risk": 1.0, "require_stop": True,
    "no_entries_before": "09:30", "no_entries_after": "14:45", "flat_by": "15:10",
    "paper": True, "blocked": [], "allow_options": False, "allow_margin": False, "allow_short": False,
    "intraday_leverage": 1, "charges": {}, "max_losing_streak": 2, "max_entries_per_sector": 2,
    "max_charges_pct_of_risk": 15, "skip_results_days": True, "skip_expiry_days": False,
    "max_weekly_loss_inr": 3000, "max_monthly_loss_inr": 6000, "max_same_side_risk_inr": 1000,
    "skip_ex_dates": True, "skip_market_event_days": True, "max_index_move_pct": 3,
    "drawdown_cut_pct": 5, "drawdown_size_factor": 0.5,
    "block_surveillance": True, "require_guardian": True, "stop_slippage_bp": 0,
    "skip_on_news": False, "news_hours": 24, "news_block_tags": ["halt", "risk", "legal"],
    "account_opened": None,
}
EXPIRY_WEEKDAY = 1         # Tuesday: NSE's weekly Nifty expiry since 1 September 2025
STALE_SURVEILLANCE_DAYS = 7
PRICE_FIELDS = ("qty", "notional", "limit_price", "stop_price", "take_profit_limit_price",
                "stop_loss_stop_price", "stop_loss_limit_price")
TYPES = {"market", "limit", "stop", "stop_limit"}
TIFS = {"day", "ioc"}
DERIV = re.compile(r"^[A-Z0-9&\-]+\d{2}[A-Z]{3}(\d+(\.\d+)?(CE|PE)|FUT)$|^[A-Z0-9&\-]+\d{2}[0-9OND]\d{2}\d+(CE|PE)$")
TICKER = re.compile(r"^[A-Z0-9&\-]{1,20}\.NS$")
CHARGES = tradercore.charges("zerodha")  # equity intraday on the NSE: core/brokers/zerodha.json
MAX_LEVERAGE = 5.0
BAND_MARGIN_PCT = 1.0
HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
CENT = 0.005
FRESH_MINUTES = 15
REF_WORDS = {"plan": "the plan's entry", "price": "the latest price", "limit": "the limit price",
             "stop price": "the stop price", "stale price": "an old price"}
NSE_HOLIDAYS = tradercore.holidays()  # NSE equity segment trading holidays: core/nse.json, the one copy
NSE_EARLY_CLOSE = tradercore.early_close()  # NSE has no scheduled early closes
NSE_SPECIAL_SESSIONS = tradercore.special_sessions()  # one-off sessions on closed days: the pack does not trade them
INDEX = "^NSEI"
MWCB_PCT = 10.0            # a 10 % move in Nifty or the Sensex halts all trading (market-wide circuit breaker)
CALENDAR_YEARS = tradercore.calendar_years()
CHARGES_READ = tradercore.charges_read("zerodha")  # when the charges were last checked against zerodha.com/charges
LIVE_NEEDS_FORWARD_PASS = True
FORWARD_FRESH_DAYS = 30
RAMP = (0.25, 0.5, 1.0)       # live size after 0, 1 and 2+ good 20-trade blocks
RAMP_BLOCK = 20
LIVE_STOP_R = 5.0             # live trading stops when the live trades fall this many R from their best
LIMIT_RULES = {
    "max_loss_per_trade_inr": "low", "max_daily_loss_inr": "low", "max_weekly_loss_inr": "low",
    "max_monthly_loss_inr": "low", "max_same_side_risk_inr": "low", "max_trades_per_day": "low",
    "max_orders_per_day": "low", "max_losing_streak": "low", "max_entries_per_sector": "low",
    "max_charges_pct_of_risk": "low", "max_order_inr": "low", "max_position_pct": "low",
    "max_index_move_pct": "low", "intraday_leverage": "low", "drawdown_cut_pct": "low",
    "drawdown_size_factor": "low", "min_reward_risk": "high", "cash_buffer_pct": "high", "stop_slippage_bp": "high",
    "require_stop": True, "paper": True, "skip_results_days": True, "skip_ex_dates": True,
    "skip_market_event_days": True, "block_surveillance": True, "skip_expiry_days": True,
    "allow_short": False, "allow_margin": False, "allow_options": False, "require_guardian": True,
    "skip_on_news": True, "news_hours": "high",
}
OPEN = datetime.time(9, 15)
CLOSE = datetime.time(15, 30)
EARLY = datetime.time(13, 0)


class RiskError(Exception):
    pass


def news_settings(c):
    """(hours, tags) of the news rule: news_hours over 0 (else the default 24), and news_block_tags as a set, a
    single string read as one tag (a string is not split into its letters)."""
    hours = _f(c.get("news_hours"))
    if hours is None or hours <= 0:
        hours = float(DEFAULTS["news_hours"])
    tags = c.get("news_block_tags")
    if tags is None:
        tags = DEFAULTS["news_block_tags"]
    if isinstance(tags, str):
        tags = [tags]
    return hours, {str(t).strip().lower() for t in tags if str(t).strip()}


# ---------------------------------------------------------------- time (India, IST)

# the time helpers: core/tradercore.py has the one copy
ist_offset, to_ist, ist_to_utc = tradercore.ist_offset, tradercore.to_ist, tradercore.ist_to_utc
parse_utc = tradercore.parse_utc


def parse_now(text):
    """--now -> naive UTC (core/tradercore.py's parse_now, raising this tool's error)."""
    return tradercore.parse_now(text, RiskError)


def hhmm(value, key):
    """"09:45" -> time(9, 45); None or "" -> None (that bound is off)."""
    if value in (None, "", False):
        return None
    m = HHMM.match(str(value).strip())
    if not m:
        raise RiskError("%s must be an IST time like \"09:45\", got %r" % (key, value))
    return datetime.time(int(m.group(1)), int(m.group(2)))


def _shift(t, hours):
    dt = datetime.datetime.combine(datetime.date(2000, 1, 1), t) - datetime.timedelta(hours=hours)
    return dt.time()


def calendar_unknown(d):
    """Why a new entry on day d is refused for want of a holiday list, or None. Fails closed: a day in a year
    the pack has no NSE holiday list for may be a holiday that the weekday test calls a session."""
    if d.year in CALENDAR_YEARS:
        return None
    return ("the NSE holiday list covers %s only, so %s may be a holiday: no new entries until %d's list is "
            "added (nseindia.com, Resources, Exchange communication, Holidays: add it to \"holidays\" in "
            "core/nse.json, and %d to \"calendar_years\")"
            % (" and ".join(map(str, CALENDAR_YEARS)), d.isoformat(), d.year, d.year))


def window_check(now_ist, c):
    """Reasons an entry cannot be placed now (IST time). Empty when the window is off, except a day the
    holiday list does not cover, which is refused either way."""
    d, t = now_ist.date(), now_ist.time().replace(second=0, microsecond=0)
    unknown = calendar_unknown(d)
    if unknown:
        return ["window: " + unknown], []
    before = hhmm(c.get("no_entries_before"), "no_entries_before")
    after = hhmm(c.get("no_entries_after"), "no_entries_after")
    if before is None and after is None:
        return [], []
    warns = []
    ok, why = trading_day(d)
    stamp = now_ist.strftime("%a %Y-%m-%d %H:%M")
    if not ok:
        special = NSE_SPECIAL_SESSIONS.get(d.isoformat())
        if special:
            return ["window: today is a special session (%s): short hours and thin books, the pack does not "
                    "trade it" % special], warns
        return ["window: the market is closed today (%s, %s IST)" % (why, stamp)], warns
    close = EARLY if d.isoformat() in NSE_EARLY_CLOSE else CLOSE
    if t < OPEN or now_ist.time() >= close:
        return ["window: the market is closed (%s IST; the session is %s to %s)"
                % (stamp, OPEN.strftime("%H:%M"), close.strftime("%H:%M"))], warns
    if close == EARLY and after is not None:
        after = _shift(after, 3)
        warns.append("early close at 1:00 p.m. today (%s): no new entries after %s"
                     % (NSE_EARLY_CLOSE[d.isoformat()], after.strftime("%H:%M")))
    if before is not None and t < before:
        return ["window: no new entries before %s IST (it is %s)" % (before.strftime("%H:%M"),
                                                                          t.strftime("%H:%M"))], warns
    if after is not None and t > after:
        return ["window: no new entries after %s IST (it is %s)" % (after.strftime("%H:%M"),
                                                                         t.strftime("%H:%M"))], warns
    flat = hhmm(c.get("flat_by"), "flat_by")
    if flat is not None and t >= flat:
        # a no_entries_after at or past the flat-by would let an entry in that the flat-by closes at once
        return ["window: no new entries at or after the flat-by %s IST (it is %s): the position would be closed at "
                "once, for nothing but its charges" % (flat.strftime("%H:%M"), t.strftime("%H:%M"))], warns
    return [], warns


# ---------------------------------------------------------------- files and helpers

def read_json(path, what, required=True):
    return tradercore.read_json(path, what, RiskError, required)


def money(x):
    return "₹" + indian_commas("{:.2f}".format(float(x))).replace(".00", "")


def _cent(x):
    """A price to the cent, half up (366.475 -> 366.48)."""
    return int(float(x) * 100 + 0.5 + 1e-9) / 100.0


def _p(x):
    return "%.2f" % float(x)


def account(cfg, portfolio, prices):
    """Starting account: cash and position values. No portfolio = a fresh
    account funded with the budget."""
    warnings = []
    if portfolio is None:
        budget = _f(cfg.get("budget"))
        if not budget:
            raise RiskError("no trader/portfolio.json and no budget in the config: "
                            "nothing to check the orders against")
        return {"cash": budget, "shares": {}, "values": {}}, warnings
    cash = _f(portfolio.get("cash"))
    if cash is None:
        raise RiskError("portfolio.json needs a \"cash\" number")
    shares, values = {}, {}
    for p in portfolio.get("positions", []):
        t = str(p.get("ticker") or p.get("symbol") or "").upper()
        if not t:
            continue
        n = _f(p.get("shares", p.get("qty")))
        if n is None:
            n = sum(_f(l.get("shares")) or 0 for l in p.get("lots", []))
        shares[t] = shares.get(t, 0) + n
        if prices.get(t):
            values[t] = shares[t] * prices[t]
        else:
            basis = sum(_f(l.get("cost")) or 0 for l in p.get("lots", []))
            values[t] = basis
            warnings.append("no price for %s: valued at its cost basis %s" % (t, money(basis)))
    return {"cash": cash, "shares": shares, "values": values}, warnings


def rec_day(rec):
    return str(rec.get("date") or str(rec.get("at", ""))[:10])


def rec_is_entry(rec):
    """trader-broker logs the kind trader-risk gave; older records: a buy is an entry."""
    k = rec.get("kind")
    if k:
        return k == "entry"
    return str(rec.get("side", "")).lower() == "buy"


def placed_today(state, today):
    """Orders recorded as placed today by trader-broker."""
    out = []
    for rec in (state or {}).get("orders", []):
        if rec.get("status") == "placed" and rec_day(rec) == today:
            out.append(rec)
    return out


class _Ctx(object):
    """Named values shared by the rules: the day's (_day) or one order's (_order)."""

    def __init__(self, **kw):
        self.__dict__.update(kw)


def _pct(x):
    x = float(x)
    return str(int(x)) if x == int(x) else ("%.2f" % x)


def _num(x):
    x = float(x)
    return str(int(x)) if x == int(x) else ("%.4f" % x).rstrip("0")
