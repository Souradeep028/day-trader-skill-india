#!/usr/bin/env python3
"""The paper autopilot's charts (trader-broker): a module of autopilot.py's, not a command. Standard library only.

One pass asks for every stock on the watchlist, the stocks it holds, Nifty 50 and (for calm_vix) India VIX. On Kite
the last trades of all of them come first, in a few quote requests (Kite's quote API takes 1 request a second, up
to 500 instruments each: one request a stock would take over 8 minutes for 500 stocks), then each stock's candles,
paced by kitedata across every process that shares the login. On Yahoo, or when that quote fails, each chart asks
for its own. A network that is down is waited out once, and said once (NETWORK), not once a chart."""

import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import tradercore  # noqa: E402,F401  (core/: the shared clock, calendar, charges and files)
tradercore.use("trader-timemachine")
import edge  # noqa: E402  (trader-timemachine: the same charts as the backtest)

NET_BUDGET = 150.0  # seconds into a pass after which the open positions are not tried again (slow timeouts must
                    # not push the pass past its 5 minutes, or the lock skips the next one)
NET_WAIT = 20.0     # seconds a pass waits after a network failure before it tries again (2026-12-02 10:31: one
                    # pass lost its name lookups; every chart failed and two open positions went unchecked)
NETWORK = []        # this pass's network failure, said once (not once a chart)


def fetch_charts(a, order, held):
    """{symbol: chart text}; a stock we hold gets a second try. A symbol that fails is left out. When the network
    itself is down (neither Kite nor Yahoo reachable) the pass waits NET_WAIT seconds and tries once more; if it
    is still down it stops asking for the other stocks (each would fail the same way), and after another wait
    tries the open positions alone, so a short outage does not leave them unchecked. NETWORK says so."""
    del NETWORK[:]
    charts, down, skipped, began = {}, None, 0, time.monotonic()
    lasts = {} if a.offline else edge.last_trades(order)
    gap = not lasts                                 # Kite's candles are paced by kitedata; Yahoo's here
    notes = len(edge.NOTES)
    for i, s in enumerate(order):
        if down and s not in held:
            skipped += 1
            continue
        for attempt in ((0, 1) if s in held else (0,)):
            try:
                if a.offline:
                    charts[s] = edge.read_offline(a.offline, s)
                else:
                    if attempt:
                        edge._sleep(edge.PAUSE * 5)
                    elif i and (gap or len(edge.NOTES) > notes):
                        edge._sleep(edge.PAUSE)          # Yahoo's pause, also after a Kite chart fell back to Yahoo
                    notes = len(edge.NOTES)
                    charts[s] = fetch_once(s, down is None, lasts.get(s))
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
                charts[s] = fetch_once(s, False)
            except edge.EdgeError:
                pass
    if down:
        still = [s for s in order if s in held and s not in charts]
        NETWORK.append("the network was down (%s): %d chart%s not asked for this pass%s"
                       % (down, skipped, "" if skipped == 1 else "s",
                          ("; open position%s NOT checked: %s" % ("" if len(still) == 1 else "s", ", ".join(still)))
                          if still else "; the open positions were checked after a wait"))
    return charts


def fetch_once(s, wait_and_retry, last=None):
    """One chart (with its last trade when already read); on a network failure, when wait_and_retry, a second
    try NET_WAIT seconds later."""
    rng = "60d" if s == edge.VIX else "5d"
    try:
        return edge.fetch(s, rng) if last is None else edge.fetch(s, rng, last=last)
    except edge.NoConnection:
        if not wait_and_retry:
            raise
    edge._sleep(NET_WAIT)
    return edge.fetch(s, rng)
