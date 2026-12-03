#!/usr/bin/env python3
"""The paper autopilot's news read (trader-broker): with "skip_on_news" on, the headlines of each stock with a
fresh signal, for trader-risk's news rule. A module of autopilot.py's, not a command: the autopilot reads them
BEFORE it locks the broker log (a slow feed must not hold the lock), and once more under the lock for a signal
that read did not see. A feed that fails is the rule's warning, never the pass's error. Standard library only."""

import datetime
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import tradercore  # noqa: E402  (core/: the shared clock, calendar, charges and files)
tradercore.use("trader-risk", "trader-news")
import check  # noqa: E402  (trader-risk: the news rule's settings)
import news  # noqa: E402  (trader-news: the headlines trader-risk's news rule reads)

NEWS_TIMEOUT = 8    # seconds a headline request may take: a pass runs every 5 minutes
NEWS_SPARE = 2      # signals read beyond the day's room, for one blocked by another check


def before_lock(p, fresh_signals):
    """p.news for the pass: {symbol: {"items", "error"}} for the stocks _entries could take, or None when the rule
    is off, the morning is NO-GO, or the pass is offline without --news-offline (the tests). fresh_signals is the
    autopilot's (p, skip) -> (signals, stale stocks)."""
    p.news = None
    if not (p.cfg.get("skip_on_news") and p.go) or (p.a.offline and not p.a.news_offline):
        return
    p.news = {}
    st = p.state                                # read before the lock: only to skip stocks done with today
    taken = {leg["symbol"] for leg in st.get("paper_legs", []) if leg.get("auto") and leg.get("date") == p.today}
    blocked = {b["symbol"] for b in st.get("autopilot_blocked", []) if b.get("date") == p.today}
    room = p.per_day - len(taken)
    if room <= 0:
        return
    # the order _entries takes them in, and only as many as it could take (two requests a stock, 8 s each at
    # worst: every signal on a falling morning would outrun the pass's 4 minutes)
    syms = [sym for _, sym, _, _ in sorted(fresh_signals(p, taken | blocked)[0])][:room + NEWS_SPARE]
    p.news = headlines(p, syms) if syms else {}


def under_lock(p, sym):
    """A signal the read before the lock did not see (the log changed under it): that one stock, under the lock,
    rather than an entry with no news check."""
    if p.news is not None and sym not in p.news:
        p.news.update(headlines(p, [sym]))


def headlines(p, syms):
    """trader-news's entry check on syms; whatever goes wrong becomes each stock's error, for the rule's warning."""
    names = news.names_from_universe(p.a.universe)
    try:
        return news.entry_check({s: names.get(s) for s in syms}, p.now_utc.replace(tzinfo=datetime.timezone.utc),
                                check.news_settings(p.cfg)[0],
                                news.Fetcher(offline=p.a.news_offline, timeout=NEWS_TIMEOUT))
    except Exception as e:  # noqa: BLE001  (a defensive check: whatever went wrong, the rule warns)
        return {s: {"items": [], "error": "%s: %s" % (type(e).__name__, e)} for s in syms}
