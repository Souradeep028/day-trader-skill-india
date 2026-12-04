---
name: trader-broker
description: >-
  Order Executor. Paper trades every approved order by default, and on a live
  account sends it to Zerodha Kite, never without your yes. Shows each order
  as a plain ticket (a bracket shows its stop-loss, target and the max loss
  at the stop with charges) plus the exact calls to the Kite connector's `orders` tool: the MIS
  entry, then the SL-M stop-loss and the LIMIT target once the entry fills.
  Records your yes word for word. On paper it fills the order itself at the
  live price and fills the stop or the target when the price gets there, with
  P&L after charges. On a live account Kite's own approval of the order
  asks again. Builds the sell ticket that closes a day trade by your flat-by
  time, records fills and logs each trade's max loss so trader-risk can hold
  the daily limit. Covers Zerodha's hosted Kite connector
  (keys in its config, never in chat) and setting order tools to "Needs
  approval". Use when the user says "place the order", "buy it", "execute",
  "paper trade it", "send it to Zerodha", "close my position", "flatten",
  "get me out", "connect Kite", "set up paper trading", or after /trader-risk
  passes.
argument-hint: "[order number]"
---

# trader-broker

The Order Executor is the only skill in this pack that can lead to a real
order, so it is the strictest. Every order needs, every time:

1. **trader-risk passed this exact order today** (matched by fingerprint).
2. **The user typed an explicit yes for this one order** in the chat.
3. On a live account only: **the user approved the order in Kite** (the
   connector's approval form, or the link it gives, signed in to their own
   Kite account). An `approval_required` answer means nothing was placed yet:
   share the link, never open or approve it, and never send the order again.

No yes, no order. On paper (`"paper": true`, the default) the third gate is
not needed because nothing leaves this computer: `ticket.py paper` is the
broker.

`${CLAUDE_SKILL_DIR}` below is this skill's folder (where this SKILL.md lives).

```bash
python3 "${CLAUDE_SKILL_DIR}/ticket.py" show                     # every ticket, READY or not
python3 "${CLAUDE_SKILL_DIR}/ticket.py" approve --index 1 --reply "yes"
python3 "${CLAUDE_SKILL_DIR}/ticket.py" paper --index 1 --price 1160.50       # paper: fill it
python3 "${CLAUDE_SKILL_DIR}/ticket.py" paper-check --price INFY.NS=1164.90  # paper: stop or target hit?
python3 "${CLAUDE_SKILL_DIR}/ticket.py" result --index 1 --status placed --broker-id ID --filled-qty 41 --filled-price 1160.60
python3 "${CLAUDE_SKILL_DIR}/ticket.py" fill --symbol INFY.NS --side sell --qty 41 --price 1149.80
python3 "${CLAUDE_SKILL_DIR}/ticket.py" flatten --symbol INFY.NS --qty 41
python3 "${CLAUDE_SKILL_DIR}/ticket.py" reconcile --paper        # every position has its stop, nothing orphaned
python3 "${CLAUDE_SKILL_DIR}/ticket.py" reconcile --positions pos.json --broker-orders ord.json   # live
python3 "${CLAUDE_SKILL_DIR}/ticket.py" sync --trades trades.json   # live: Kite's trades (orders, mode all_trades) into the log, once each
python3 "${CLAUDE_SKILL_DIR}/ticket.py" log                      # today's decisions and P&L after charges
python3 "${CLAUDE_SKILL_DIR}/ticket.py" journal --paper          # every closed trade: win rate, R, P&L
python3 "${CLAUDE_SKILL_DIR}/ticket.py" tax --fy FY27 --csv trader/tax-FY27.csv   # the year, as a worksheet
```

`ticket.py` never talks to a broker. It renders tickets, checks that a reply
is a real yes for that order, fills paper orders, builds the flatten ticket,
and keeps the log in `trader/state/broker.json`. `--now "2026-11-05 09:40"`
pins the clock (IST). Without `--price`, `paper` and `paper-check` use a
price in `trader/prices.json` under 15 minutes old (trader-alerts writes it:
`alerts.py quote INFY.NS --write`, or `alerts.py check`).

## What it reads and writes

| file | what |
| --- | --- |
| `trader/orders.json` | the proposed orders (trader-budget writes it; `flatten` replaces it) |
| `trader/state/risk.json` | trader-risk's verdicts; only a PASS from today is READY |
| `trader/state/broker.json` | every yes, no, placed, failed and filled, with charges, each entry's max loss, and the open paper stop-loss and target |
| `trader/portfolio.json` | cash, shares and charges paid, updated by `paper`, `paper-check`, `fill` and `result --filled-qty` |
| `trader/prices.json` | a fresh price for paper fills |
| `trader/plan.json` | the flat-by time for `flatten` |

## Paper trading (the default)

Most Indian brokers, Zerodha included, have no paper account. This skill is
one: the same tickets, the same risk check and the same explicit yes, then
`ticket.py paper` fills the order at the price you give it.

- A market order fills at the price. A limit buy fills at its limit once the
  price is at or under it, and says "Not filled" until then.
- A bracket's stop-loss and target stay open as paper orders.
  `ticket.py paper-check` fills the stop-loss when the price is at or under
  it, at that price (an SL-M order fills at the market, so a gap fills worse
  than the stop), or the target at its limit, and cancels the other one.
- Charges come out of the paper cash exactly as Zerodha would charge them.
- After the stop, the target or the flatten sell, `log` and `paper-check`
  print the trade's P&L after charges.

Paper fills are only as good as the price you give them: use the live price
at that moment, not a better one.

## Shorts (off by default)

An intraday (MIS) short sells first and buys back by the flat-by. It is off
until `trader/config.json` says `"allow_short": true`; the edge report's
best lead so far is a short, which is why it exists. With it on:
`entry.py --side sell` watches for a close below the range low,
`exit.py` puts the stop above the entry and the target below,
`size.py` sizes it (STT on the sale, stamp duty on the buy back),
`check.py` blocks a CNC short and a sale near the lower price band,
`ticket.py` sends SELL then a BUY SL-M stop and a BUY LIMIT target (or
fills them on paper), and `alerts.py` rings when the price rises to the
stop. A short's loss has no ceiling if the stock gaps up through the stop,
and a stock locked at its upper band cannot be bought back until it
reopens: paper trade shorts first.

On paper: `ticket.py paper` sells short and opens a buy-back stop and target;
`paper-check` buys back when the price rises to the stop or falls to the
target; `flatten` writes a BUY ticket for a short (`--qty N --short` when
the qty comes from the broker); the journal marks the trade short and
measures R from the stop overhead.

## The journal and the tax worksheet

- `ticket.py journal` pairs each day's fills into round trips (bought and
  sold back to flat) and prints every trade with its charges, net P&L and R
  (net over the planned risk, from the stop recorded with its yes), then the
  win rate, net P&L, average R, best and worst trade and the longest run of
  losses. `--paper` or `--live` keeps them apart, `--from` and `--to` pick
  dates. Under 30 trades it says the sample is too small to judge.
- It also prints the profit factor (rupees won / rupees lost), the payoff
  ratio (the average win / the average loss), the expectancy (the average net
  a trade) and the worst fall of the running net, in rupees and as a % of the
  budget. The daily report shows the same for the shadow, the paper trades
  and the gap-up shadow test.
- For the autopilot's paper trades it also prints the entry slippage: how
  far each fill was from its signal price, on average per share and in R,
  and in rupees in all (in `--json` as `entry_slippage`). That is the cost of
  acting a little after the signal, and a live account pays at least that.
- Review it every week. Go live only if the paper journal holds up over a
  month or two, and stop and look again whenever the losing runs get longer.
- `ticket.py tax --fy FY27` covers India's financial year (April 2026 to
  March 2027): live round trips only unless `--include-paper`, gross P&L,
  charges by type (brokerage, STT, exchange, SEBI, stamp duty, GST), net,
  and the turnover the tax-audit limits use for speculative trading (each
  trade's profit or loss added up without signs). `--csv` writes one row per
  trade. It is a worksheet, not tax advice: intraday equity is speculative
  business income, filed on ITR-3, and its losses only set off against
  speculative income. Check it against the broker's tax P&L and a CA.

## The pre-flight (preflight.py): GO or NO-GO before the open

```bash
python3 "${CLAUDE_SKILL_DIR}/preflight.py"          # before 9:15; the morning brief runs it too
```

| check | NO-GO when |
| --- | --- |
| calendar | (not a fault) a weekend, an NSE holiday or a special session like Muhurat trading; (a fault) a date in a year the NSE holiday list does not cover yet |
| config | trader/config.json does not read or has no budget; a live account's lock status is reported |
| rule | no frozen rule in trader/forward.json, a setup edge.py does not know, or a short without `allow_short` |
| data | Yahoo sends no Nifty 50 bars, or its last session is not the previous trading day |
| files | trader/state is not writable |
| leftovers | a position, an open paper stop or target, or an unclosed fill from an earlier day |
| limits | the week's or the month's loss limit has less left than one trade's max loss |
| events | a market event today (RBI policy, the Budget) with `skip_market_event_days`, or expiry with `skip_expiry_days` |

The result goes to trader/state/preflight.json and the day's limits to
trader/state/limits.json (trader-risk's morning snapshot). The autopilot
takes new trades only on today's GO, runs the pre-flight itself on its first
pass if nobody did, keeps managing open positions on a NO-GO, and holds the
morning's limits all day.

## The paper autopilot (autopilot.py)

Trades the frozen rule on PAPER all day with nobody at the keyboard. Each
pass, on the bars that have closed: open autopilot positions are checked
against their stop (first) and target, and closed at the 15:10 flat-by;
fresh signals of the rule (the last closed bar or the one before) are sized
exactly as the shadow test sizes them, run through every trader-risk check,
and filled on paper when they pass. The approvals (reply "autopilot
(paper)"), fills and charges go into the broker log and the paper portfolio,
so the journal, the daily report and the forward test's PAPER verdict use
them. On the 5 November 2026 data, with the account limits the shadow does
not model switched off, it takes the shadow's three trades to the paisa;
with the pack's limits, it takes the first and blocks the other two (cash,
charges).

**How close is paper to real?** What it models: the delay between the bar
and the order, the price at that moment, a tick of slippage on every market
order, gaps through the stop, the order of events inside a 5-minute bar, a
limit that has to trade through, Zerodha's exact charges, and every risk
check. What free data cannot show: the bid-ask spread and the order book
(how many shares sit at each price; a one-tick cost is right for Nifty 50
stocks at this size, not in a thin stock or a fast market), where your limit
would be in the queue, an SL-M that fills more than a tick past the stop in a
fast fall, a stock locked at its price band, and orders the broker rejects
(a stock not allowed for MIS, a freeze quantity). Kite's live quotes would
close most of these. Paper results are the upper end of what live trading
gets: read the journal's slippage and the daily report's execution gap,
and expect a little worse.

It refuses to run with `"paper": false`. A live order always needs the
user's own yes in the chat, one order at a time, and Kite's own approval of it.

Run it every 5 minutes on market days from the trading folder, a minute
after each bar closes, in India time (it exits at once outside 9:15 to 15:30
and on holidays):

```
CRON_TZ=Asia/Kolkata
1-59/5 9-15 * * 1-5  cd ~/trading && python3 /path/to/trader-broker/autopilot.py run --once >> trader/autopilot.log 2>&1
```

Built to run unattended:

- **Finished bars only**: a bar counts once it has closed by the clock AND
  Yahoo's last trade is past its close, so a half-posted bar never triggers
  an entry or a stop the backtest would not have seen.
- **Real fills**: an entry fills at the price when the pass runs (Yahoo's
  last trade), a tick worse, not at the signal bar's close; it is sized again
  to the same max loss, skipped if the price already ran past the stop or
  target, and the difference is kept on the position as slippage.
- **Exits minute by minute**: for a held stock it also reads Yahoo's
  1-minute bars. When a 5-minute bar reaches the stop or the target, the
  1-minute bars say which came first. The stop (an SL-M at the broker)
  fills at the stop, or at the open of the minute that gapped through it,
  a tick worse. The target (a resting LIMIT) only fills when the price
  trades THROUGH it by a tick: a bare touch does not fill an order queued
  behind others. Without 1-minute bars the 5-minute bar decides, stop
  first.
- **No trading on stale data**: when Yahoo's last trade is over 3 minutes
  old during the session, no entry is taken in that stock that pass (a
  WARNING, counted in the heartbeat); exits still follow the finished bars.
- **The flat-by at the price then**: the 15:10 close-out is a market
  order sent by that pass, so it fills at the price when the pass runs, a
  tick worse.
- **One pass at a time**: a lock file makes a second pass exit at once
  while a slow one is still running.
- **No bad prints**: a 5-minute bar 8 % or more away from the bar before,
  when the next bar is straight back, is replaced by a flat bar (it never
  traded); a jump like that on the latest bar waits one bar to be confirmed.
- **No position left blind**: a stock it holds gets a second fetch; while
  its data is missing every pass logs a WARNING and counts it in the
  heartbeat, and past the flat-by with still no data the position is closed
  at the last price seen, and flagged.
- **A heartbeat**: each pass records itself and any error in
  trader/state/autopilot.json. The daily report says how many passes ran,
  the last one, the failures, and whether it stopped before the flat-by;
  the next morning's pre-flight repeats it.

## The whole day in one process (scheduler.py, Docker)

`scheduler.py run` does what the README's crontab does, in one long-running
process: the morning brief at 8:40, an autopilot pass at 9:16, 9:21 ... 15:31
(the pre-flight first if today's is missing), the bars saved at 15:45, the
daily report and the audit page at 15:50, in India time, weekdays. It is the
command of the image in docker/ (the trading folder mounted at /data). A late
start catches up on that day's evening jobs; missed passes are not replayed.
Each step has its own time limit (a pass 4 minutes); logs rotate at 5 MB;
`NOTIFY_URL` (optional, ntfy-style) gets one line on a NO-GO, a failed job
and the evening summary. The daily report records the code's fingerprint in
each forward test and says when it changed mid-test.

```bash
python3 "${CLAUDE_SKILL_DIR}/scheduler.py" setup        # a new trading folder: the lists and a paper config
python3 "${CLAUDE_SKILL_DIR}/scheduler.py" plan         # what is due now and the next wake
python3 "${CLAUDE_SKILL_DIR}/scheduler.py" now daily    # one job right away
```

## Health, the stop switch and the MCP tools (core/)

Before anything else when the user asks "is it running?", "why didn't it
trade?" or "something's wrong": run the health check, from the trading
folder. If the pack's MCP server is connected (installed as a plugin), call
its `doctor`, `status`, `forward_tests`, `journal` or `daily_report` tool
instead of running scripts.

```bash
python3 "${CLAUDE_SKILL_DIR}/../core/trader.py" doctor          # OK / WARN / FAIL, with what to do
python3 "${CLAUDE_SKILL_DIR}/../core/trader.py" migrate         # an older config to the current format
python3 "${CLAUDE_SKILL_DIR}/../core/trader.py" stop "why"      # no new entries, paper or live
```

When the user says to stop trading, turn the stop switch on (the MCP `stop`
tool, or `trader.py stop`) and say that exits still run. Never turn it off
yourself: `trader.py resume` is the user's to type.

## Without cron: the day runner (day.sh)

Where cron is not an option (a Claude Code cloud session, a laptop
terminal), `day.sh` runs the autopilot for one stretch of the day from the
trading folder: the pre-flight if today's is missing, nothing before the
first bar closes (9:16), then a paper pass a minute after each 5-minute bar,
until the India time given. Only one runs at a time (trader/state/day.lock).

```bash
cd ~/trading && "${CLAUDE_SKILL_DIR}/day.sh" 11:00
```

## The trade audit page (audit.py)

Every paper and shadow trade on its own 5-minute chart: the entry, stop,
target and exit marked, and a cost card (gross, each charge, net), with a
summary for each test and filters. Run it after the daily report and
trader-timemachine's `archive.py save` (it draws from the saved bars); it
writes one self-contained page, trader/audit/index.html. `--replay` also
works out both frozen rules on the saved sessions before their freeze, shown
apart as context, never as part of a test.

```bash
python3 "${CLAUDE_SKILL_DIR}/audit.py"
python3 "${CLAUDE_SKILL_DIR}/audit.py" --replay
```

## The gap-up shadow test (gapshadow.py)

trader-timemachine's `openclose.py` found one rule that passed on ten years
of daily bars, but only for entries in NSE's pre-open auction: short a Nifty
50 stock that opened 2 % or more up, a 1 % stop, out at 15:10. It had faded
in the later years, and a rule picked from 200 flatters itself, so
`gapshadow.py` freezes it and judges it only on sessions after the freeze,
by forward.py's sequential gate (300+ trades). Nothing is traded: it needs
pre-open orders and prices. After the close it works out what the rule would
have done from Yahoo's daily bar (the official open is the auction price) and
the day's 5-minute bars (the stop and the 15:10 exit), the 3 biggest gaps a
day.

**What it decides on.** The official open is fixed at 9:08, after the last
pre-open order, so openclose.py's ten years (which picked on it) are an upper
end. A test frozen now decides on a pre-open snapshot: the indicative prices
shown before 9:08, saved with `preopen.py save`, and fills at the official
open. A day with no snapshot taken from 9:00 to 9:08 is skipped, with the
reason in the status. A test frozen before this picks on the official open
and every status says so: freeze a new one with `start --replace`. The
snapshot can be NSE's pre-open page JSON saved from the browser
(nseindia.com/api/market-data-pre-open?key=NIFTY), Kite's `get_quote` reply
for the Nifty 50 saved to a file at 9:07 (the user can ask Claude for it), or
a CSV of symbol and price. `preopen.py` never fetches: NSE's site turns
scripts away. With `NOTIFY_URL` set, the Docker scheduler sends a reminder at
9:03 when today's snapshot is missing.

```bash
python3 "${CLAUDE_SKILL_DIR}/gapshadow.py" start --replace   # freeze it today, deciding on snapshots
python3 "${CLAUDE_SKILL_DIR}/preopen.py" save preopen.json    # every morning, 9:00 to 9:08
python3 "${CLAUDE_SKILL_DIR}/gapshadow.py" shadow            # replay every session since, after the close
python3 "${CLAUDE_SKILL_DIR}/gapshadow.py" status
```

The daily report replays it and adds a "Gap-up shadow test" section when
trader/forward-gap.json exists.

## The daily report (daily.py)

One page after the close, every trading day:

```bash
python3 "${CLAUDE_SKILL_DIR}/daily.py"                 # today, after 15:30 IST -> trader/daily/<date>.md
python3 "${CLAUDE_SKILL_DIR}/daily.py" --date 2026-11-11 --no-write
```

1. **The market**: Nifty 50 and India VIX on the day, how many of the
   watchlist rose and fell, the biggest movers.
2. **Forward test**: the frozen rule's shadow trades for the day (and any
   session since the start not yet replayed), the running totals and the
   verdict, saved to trader/forward.json for the live lock. Under the
   paper verdict: the entry slippage (per share, in R and in rupees), and
   the execution gap: the paper trades' average R against the shadow's, and
   on the trades both took, how much the paper fills gave up. A gap that
   grows means the backtest's fills are too kind.
3. **Your trading**: the day's round trips, paper and live apart, P&L after
   charges and R, any position still open after the close (it should not
   be), the losing streak, the week's and month's realised P&L against their
   limits, the drawdown, and whether a live account is locked, ramping or
   stopped.
4. **The core**: the SIP's value and XIRR (trader-budget's sip.py).
5. **Tomorrow**: the next session, Nifty's weekly expiry, results, ex-dates
   and market events, and upkeep that is due.

Run it where you trade to see parts 3 and 4: a scheduled task in the cloud
has the market and the forward test, but not your own log.

## The forward test: prove a rule on trades after it

A backtest picks the best of many tries, so it flatters. `forward.py` in
this folder freezes ONE rule and judges it on the trades taken after that,
by limits written down before the first one:

```bash
python3 "${CLAUDE_SKILL_DIR}/forward.py" start --rule "orb30 short tight 2R low_cost+with_nifty"  # reads trader/edge.json
python3 "${CLAUDE_SKILL_DIR}/forward.py" signal INFY.NS --taken            # log EVERY signal of the rule
python3 "${CLAUDE_SKILL_DIR}/forward.py" signal TCS.NS --skipped --reason "results tomorrow"
python3 "${CLAUDE_SKILL_DIR}/forward.py" status                            # trades, R, the verdict
```

- **start** saves the rule, what the backtest expects (its average R after
  charges and the low end of its 95 % bootstrap range, from `edge.py run
  --write`), and the stop rules, the sequential gate. The numbers here are
  the 3-a-day gate, which judges the paper trades and a shadow frozen with
  `--shadow-per-day 3`; a shadow of every signal (the default) has its own,
  in the shadow paragraph below. No PASS before 300
  trades (`--min-trades`), and then only when the average less 2.5 standard
  errors (`--z`) is above 0; STOP from 40 trades when the average plus 2.5
  standard errors is under 0, from 300 while the average is under +0.05 R
  (`--kill-r`), at 1,300 if still not proven (`--max-trades`), or on a 30 R
  fall from the best (`--max-drawdown-r`). And how the shadow fills
  (`--fills realistic`, the default: the next bar's open, `--slippage-bp`
  3, or a figure measured on live fills; the paper autopilot charges the
  same bp on its own fills, targets traded through). Tests frozen before
  this gate keep their 40-trade verdict, but only a sequential PASS opens
  trader-risk's live lock: 40 trades cannot tell a small edge from luck.
- **signal** logs each signal, taken or skipped with a reason. Skipping more
  than a fifth of them means the test measures your picks, not the rule.
- **status** pairs the paper (or `--live`) fills since the start into round
  trips and flags trades off the plan: a loss over 1.25 R (a stop moved, or a
  fill far past it), no stop recorded, or a trade with no logged signal.

**The shadow test** runs the same rule with no human in it. After each close,
`forward.py shadow` replays the frozen rule on that session's real 5-minute
bars for the Nifty 50 (trader-timemachine's edge.py: the same trades,
charges and slippage as the backtest), takes every signal of the rule, and
stores them in trader/forward.json. Every signal, because that is what the
backtest's expected R counts: a shadow of the first 3 a day judged a
different set of trades from the one the expectation describes (on the
Nifty 50's ORB30 shorts the first 3 a day were +0.07 R, -0.05 in-sample and
+0.41 out-of-sample; every signal +0.03, +0.01 and +0.08). The paper
autopilot still takes only the first 3 a day (`start --paper-per-day`);
`start --shadow-per-day 3` freezes the old kind of shadow. A shadow of every
signal is frozen with its own stop rules (1,000 trades before a PASS, 3.0
standard errors, an early STOP from 150, STOP at 5,000 or 120 R under the
best): about 7 signals a session that move together carry about as much
information as 3, and with the 3-a-day numbers a rule with no edge passed
5 to 8 % of the time instead of 2.
`--from DATE` fills in every session since the start (Yahoo keeps 60 days).
`status` prints the shadow next to your own trades: the gap between them is
your execution. Because it only replays bars, it can run on a schedule with
nothing to remember.

```bash
python3 "${CLAUDE_SKILL_DIR}/forward.py" shadow                    # today, after 15:30
python3 "${CLAUDE_SKILL_DIR}/forward.py" shadow --from 2026-11-10  # every session since
```

Every `status` and `shadow` run writes its verdicts into trader/forward.json,
and so does the daily report (daily.py), for the shadow AND the paper trades
(the autopilot's and your own), so the lock never waits for a manual run;
and trader-risk reads them: a live account can only enter trades when the
shadow replay AND your paper trades have both PASSED within the last 30 days.
Then live trades start at 25 % of the max loss, go to 50 % and 100 % after
each good block of 20, and stop by themselves after a bad block or a 5 R
fall (trader-risk's `live` check).

On a STOP, drop the rule: do not re-tune it on the same trades.

## Reconcile: what the broker holds against the plan

Kite has no bracket order for stocks, so the stop and the target are two
separate orders placed after the entry fills, and nothing links them. That
leaves gaps a plan cannot see: a stop rejected (say, a trigger beyond the
price band) leaves the position with no stop; a target that fills leaves its
stop waiting, and if that stop triggers later it opens the OPPOSITE position;
a timed-out order retried blindly buys twice.

`ticket.py reconcile` checks the broker's own view against today's approved
entries and prints OK, or a PROBLEM with the exact fix:

- **unprotected**: a position with no open stop-loss (the fix is the Kite
  `orders` call (mode `place`) for an SL-M at the plan's stop)
- **under- or over-protected**: stops for fewer or more shares than held
- **orphan**: a stop or target still open on a flat symbol (orders, mode cancel)
- **duplicate**: the same entry (its dts tag) filled twice
- **stop moved away**: the stop is further from the entry than the plan's
- **past the flat-by** with an intraday position still open
- a still-pending entry is a note: do NOT place it again

Live, call the connector's read-only `portfolio` (mode `positions`) and `orders` (mode `list`), save each
answer as JSON, and pass `--positions` and `--broker-orders`; on paper it
reads the paper account. Run it after every fill, after every stop or target
fills, before any retry of an order that timed out, and at the flat-by.
Exit code 1 means fix something before anything else.

## The live guardian (guardian.py): stops without anyone at the keyboard

The gap reconcile can only report, the guardian closes. Run by the USER, on a
live account, it reads Kite's positions and orders every 5 seconds from 9:15
to 15:30 and may only protect or reduce what is already open:

- **protect**: a MIS position with stops for fewer shares than it holds gets
  an SL-M for the shortfall at the stop the user approved (an unplanned one at
  `max_loss_per_trade_inr` from its average price; `"guardian_unplanned":
  "alert"` only alerts)
- **restore** a stop moved further away (only ever tighter); **trim** the
  pack's stops or targets for more shares than are held; cancel the pack's
  **orphans** on a flat symbol (an entry still waiting is left alone)
- **through**: past the approved stop and not covered: cancel the closing
  orders, close at market (never for a position the pack did not plan)
- **flat-by**: cancel the targets and waiting entries, then turn each stop
  into a MARKET order in one modify (the position is never without one) and
  close what the stops do not cover at market; after 5 rejected closes on a
  symbol it only alerts

It never opens or adds, never touches CNC or another exchange, never widens a
stop, re-checks every action against a fresh read of Kite before sending it,
and never re-sends a timed-out order blind. After 2 rejected stops on a
symbol it closes an approved position at market (an unplanned one is only
alerted). Without `--arm` it is a dry run.

```bash
python3 "${CLAUDE_SKILL_DIR}/guardian.py" plan --positions pos.json --broker-orders ord.json   # offline, what it would do
python3 "${CLAUDE_SKILL_DIR}/guardian.py" run           # dry run against Kite: prints, sends nothing
```

**Connecting the account, once:** the user runs, in the trading folder,
`python3 "${CLAUDE_SKILL_DIR}/kite_setup.py"`. It sets the folder up on
paper, asks for the Kite Connect app's key and secret (the secret hidden and
not saved, unless the user adds `--remember`, which keeps both in the trading
folder's `.env`, mode 600, so later mornings ask only for the login; Claude
never reads that file), opens Kite's login, catches Kite's redirect itself when the
app's redirect URL is `http://127.0.0.1:PORT/...` (PORT 1024 or above; `--redirect`
or `KITE_REDIRECT_URL`), else takes the redirect address the user pastes back, saves the day's session, and checks read-only that NSE, MIS and SL-M
orders are open to the account. Its summary has nothing personal in it and
is what the user shares; `--save FILE` keeps Kite's answers with personal
fields removed.

**Claude runs only `plan` and the dry run.** The user runs, in their own
terminal, `guardian.py login --request-token ...` (with `KITE_API_KEY` and
`KITE_API_SECRET` in their environment, never in the chat) and `guardian.py
run --arm` (or a cron line at 9:14 IST), or starts the opt-in Docker service
(`docker compose -f docker/compose.yaml --profile live up -d`, which runs
`guardian.py run --arm --forever`: every session, waiting out the nights,
and an alert each morning until `guardian.py login` has been run in it).
Arming needs `"paper": false`.
Alerts go to `NOTIFY_URL`, actions to `trader/state/guardian-log.jsonl`, the
heartbeat to `trader/state/guardian.json`.

**Knowing it is running.** trader-risk blocks every live entry unless the
guardian is armed and checked in within 60 seconds (`"require_guardian"`,
on; turning it off waits until the next day, like any loosened limit). A
crash, Ctrl-C or `docker stop` during the session sends an alert on the way
down. The scheduler (the Docker container) alerts once when it goes quiet
during a live session and once when it is back. `trader.py doctor` shows it
(FAIL during the session when it is not guarding) and whether today's Kite
session exists. For an alert even when the machine itself dies, set
`GUARDIAN_PING_URL` to a dead-man's switch such as a healthchecks.io check:
the guardian pings it once a minute while armed, and the service tells you
when the pings stop. Before arming: check
developers.kite.trade for the rules on orders sent through the API. Two
are built in: every MARKET and SL-M order carries `market_protection` (-1,
Kite's automatic protection, from 1 April 2026 required; set
`"guardian_market_protection"` to a percentage, or null to leave it out),
and orders are accepted only from the static IP registered with the Kite
app: put it in `"kite_static_ip"` (one address or a list) so the armed
guardian and `doctor --online` check this machine against it. The guardian
also reads each stock's NSE tick from Kite's instrument list once a day
(`trader/state/ticks.json`; NSE sets it from last month's close, so the
price's own tick can be wrong near a band edge); trader-risk blocks a live
entry without it. It sends orders with the user's own Kite Connect app,
not through Claude's Kite connector.

## Live: Zerodha Kite, the hosted connector

Zerodha's hosted Kite connector (`https://mcp.kite.trade/mcp`, added in
Claude as an HTTP connector named `kite`) has one tool per area, with the
action picked by `mode`: `orders` (`list`, `history`, `trades`,
`all_trades`, and `place`, `modify`, `cancel`), `portfolio` (`profile`,
`margins`, `holdings`, `positions`), `market`, `gtt` and `alerts`. Its order
modes take `market_protection`, which Kite requires on API MARKET and SL-M
orders from 1 April 2026, and every order needs the user's own approval in
Kite: a form in the client, or a link they open, sign in to and confirm.
Checked against the connector's tools on 2026-11-29.

The self-hosted server (github.com/zerodha/kite-mcp-server) is not used for
orders any more: its `place_order` and `modify_order` take no
`market_protection` (checked on its 10 July 2026 code), so Kite rejects its
market entries and SL-M stops. `claude_desktop_config.example.json` is kept
for its read-only tools.

1. Add the connector: in Claude Code, `claude mcp add --transport http kite
   https://mcp.kite.trade/mcp` (project scope keeps it to the trading
   folder); in Claude Desktop, Customize > Connectors. Sign in to Zerodha in
   the browser when it asks, never in the chat. The session ends every day.
2. **Keys never go in the chat.** The connector needs none; the live
   guardian's Kite Connect key and secret go in the environment of the
   terminal that runs `guardian.py login` (or `kite_setup.py`). Never ask for
   them, never read a file that holds them into the conversation, and if the
   user pastes one anyway, tell them to delete that message and make a new
   secret on developers.kite.trade.
3. Check it: ask Claude for the Kite profile and margins (`portfolio`, read
   only).
4. Only then may the user set `"paper": false` in `trader/config.json`,
   themselves.

**Read-only until the user says otherwise.** A trading folder can keep the
connector read-only with a PreToolUse hook on `mcp__kite__orders`,
`mcp__kite__gtt` and `mcp__kite__alerts` that lets only the read modes
through (a permission rule cannot: it would block the reads of the same
tool). Going live means the user removes that block themselves; Kite's own
approval of each order then stays the second check after their yes here.
Never set the connector's "allow future orders" permission for this pack.

**Reading positions.** The connector's `portfolio` (mode `positions`)
answers one list whose rows say `"view": "day"` or `"net"`. Only the net rows
are positions: `ticket.py` and the guardian read those alone (summing both
doubled every position).

**Brackets on Kite.** Zerodha has no bracket orders for stocks, so a bracket
here is three `orders` calls (mode `place`), all `product: "MIS"` (intraday)
on the NSE: the entry; once it fills, an `SL-M` sell with `trigger_price` at
the stop; and a `LIMIT` sell at the target. They do not cancel each other:
when one fills, cancel the other (`orders`, mode `cancel`), or it can sell
shares you no longer hold. Each call carries a `tag` (`dts` plus the order's
fingerprint) so the orders can be found in `orders` (mode `list`). Zerodha
squares off any MIS position still open at about 3:20 PM, for 50 rupees plus
GST an order: the 15:10 flat-by gets out first.

## Steps: the entry

1. `ticket.py show`. Only READY tickets go to the user. A ticket that is NOT
   READY or BLOCKED goes back to `/trader-risk`.
2. Show ONE ticket and ask: "Paper trade this order? Reply yes or no." (or
   "Place this order?" on a live account). One order per question. Never
   offer "yes to all".
3. Run `ticket.py approve --index N --reply "<the user's reply, word for word>"`.
   If it prints "Not recorded", the reply was not an explicit yes for this
   order (for example "sure", "haan", "yes to all", or a yes that names a
   different stock or amount). Ask again. Never turn a reply into a yes yourself.
4. Paper: `ticket.py paper --index N --price <the live price now>`.
   Live: only after "Recorded your yes", call the `orders` tool (mode `place`) with exactly the
   entry call the ticket printed. Kite asks the user to approve it; after an
   `approval_required` answer check `orders` (mode `approval_status`) once the
   user says they have, never by sending it again.
   Then `ticket.py result --index N --status placed --broker-id <Kite order
   id> --filled-qty Q --filled-price P` (from `orders`, mode `history`), or
   `--status denied`, or `--status failed` with `--note`. A failed order is
   not retried without a new check and a new yes.
5. Live, once the entry has filled: place the stop-loss and the target calls
   the ticket printed. They belong to the same yes; each one still gets its
   own approval in Kite.

## Steps: while it is open, and out by 15:10

0. After the entry fills and the stop and target are in: `ticket.py reconcile`.
   Again whenever either one fills, and before retrying any order. With the
   live guardian armed, it puts the stop in and cancels the leftover leg by
   itself within seconds; reconcile still shows what it did.

- trader-alerts watches the stop, the target and the flat-by time
  (`alerts.py add --from-plan`, then `alerts.py check`).
- Paper: `ticket.py paper-check` after each `alerts.py check` fills the stop
  or the target when the price gets there.
- Live: when the stop-loss or the target fills, cancel the other one, then
  log the fills: call the connector's `orders` (mode `all_trades`, read only), save the answer as JSON,
  and run `ticket.py sync --trades trades.json`. It logs each Kite trade once
  (by trade id, one record per order) in the broker log and the portfolio, so
  trader-risk's daily, weekly, streak and drawdown limits count it; fills
  already typed in with `ticket.py fill` or `result` are not counted twice.
  With the guardian armed, every pass syncs by itself. Sync the same day:
  Kite's trades list only has today's. A day that was not synced shows up the
  next morning: trader-risk blocks live entries (and the pre-flight says
  NO-GO) while a live entry of the last 5 sessions has no logged fill, or a
  day's fills do not net to flat. Add the missing ones from Zerodha
  Console's tradebook with `ticket.py fill --date YYYY-MM-DD`, or record
  `ticket.py nofill --symbol INFY.NS --date YYYY-MM-DD --note "limit
  expired"` for an entry that never filled.
- By `flat_by` (15:10 IST), anything still open gets closed:
  1. Live: ask Kite how many shares are held: `portfolio`, mode `positions` (read only).
  2. `ticket.py flatten --symbol INFY.NS --qty 41` writes a market sell to
     `trader/orders.json`.
  3. `/trader-risk`. A sell that only closes what the user holds is never
     blocked by the daily limits or the entry window.
  4. `ticket.py show`, then the user's yes for that one order, as above.
  5. Paper: `ticket.py paper --index 1 --price P` sells and cancels the open
     paper stop-loss and target. Live: cancel the open stop-loss and target
     first (`orders` mode `list`, then mode `cancel`, each approved in Kite), then
     `orders` (mode `place`) with the ticket, then `result`.

## Example: the reel

Infosys, Thursday 5 November 2026, on paper:

```
ORDER 1 of 1, PAPER account (filled here, no broker)
  BUY 41 INFY.NS, market, intraday (MIS), good for today
  stop-loss 1149.80
  target 1181.90
  max loss about ₹489 with charges if the stop fills at 1149.80 (it can fill worse in a fast market)
  why: opening-range breakout on INFY.NS: 41 shares, bound by your ₹500 max loss per trade (41 x 10.70 = ₹438.70 at the stop + ₹50.30 charges = ₹489)
  READY: trader-risk PASS, waiting for your yes
  On your yes, ticket.py paper fills it at the live price. For a live account Claude
  would make these calls to the Kite connector's orders tool:
    entry (now): {"variety": "regular", "exchange": "NSE", "tradingsymbol": "INFY", "transaction_type": "BUY", "quantity": 41, "product": "MIS", "order_type": "MARKET", "validity": "DAY", "tag": "dts..."}
    stop-loss (after the entry fills): {... "transaction_type": "SELL", "order_type": "SL-M", "trigger_price": 1149.8 ...}
    target (after the entry fills): {... "transaction_type": "SELL", "order_type": "LIMIT", "price": 1181.9 ...}
```

The user replies "yes". `ticket.py paper --index 1 --price 1160.50`:
`PAPER BUY 41 INFY.NS at 1160.50 (₹20.05 charges)`. INFY ran to 1171.90 by
9:50 but never reached the 1181.90 target or the 1149.80 stop. At 15:10 the
flatten ticket, a PASS and a second yes sell 41 at 1164.90 (₹30.64 charges):
41 x 4.40 = ₹180.40, minus ₹50.69 charges, **+₹129.71**. Charges took more
than a quarter of the move.

## What it never does

- Never places an order without the gates above, and never two orders on one yes.
- Never places orders from a scheduled or background task: nobody is there to say yes. The one
  exception is the live guardian, which the USER arms in their own terminal and which can only
  protect or close a position already open, never open or add to one.
- Never runs `guardian.py login` or `guardian.py run --arm` for the user.
- Never asks for, reads, stores or repeats API keys, secrets, passwords or a Kite login.
- Never switches `"paper"` to live. The user does that themselves.
- Never fills a paper order at a price better than the market's at that moment.
- Never promises a fill price: a market order and an SL-M stop fill at whatever the market gives.

## Safety

- Education and tooling, not financial advice. A PASS is a rules check, not a recommendation.
- Paper trading by default (`"paper": true`): ticket.py fills paper orders itself and no broker sees
  them. Going live is the user's own decision, in their own config.
- The live guardian (armed by the user) may place, modify and cancel orders that only protect or close
  an open intraday position: a stop for the shares held, a tighter stop, a market close past the stop or
  at the flat-by. Nothing else in the pack sends a real order on its own.
- Nothing in this pack opens a real position except trader-broker, and only when all three hold:
  trader-risk passed that exact order today, the user typed an explicit yes for that one order in the
  chat, and the user approved that order in Kite (the connector's form or link). Never turn on the
  connector's "allow future orders" permission, and never set an order tool to "Always allow".
- No futures and options, margin (MIS leverage) or short selling unless the config allows it and the
  user confirms.
- Broker keys (the Kite Connect API key and secret) live in the Claude Desktop config, never in the chat.
