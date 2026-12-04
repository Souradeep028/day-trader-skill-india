# Changelog

Versions follow semver. A release is a git tag `v<version>`; build the Docker image from the tag to pin it (the
build runs the tests first). Upgrade between forward tests, never during one: the code fingerprint shows a
mid-test change.

## Unreleased

- **research.py fits 250 stocks of 1-minute bars in memory.** The data check read every file's rows at once (about
  14 GB for two years of a 250-stock list); it now checks one file at a time (`researchdata.check_folder`), and only
  the `--symbols` asked for, so "Left out" no longer counts refused sessions of stocks not in the run.
  `load_folder` rolls 1-minute files up as it reads them and skips files not asked for; each session's minute opens
  are one array. Two years of the Nifty 50: the same report byte for byte, peak memory 2.9 GB -> 1.3 GB.
- **One-click Kite login.** When the app's redirect URL is on this Mac (`http://127.0.0.1:PORT/...`, from
  `--redirect`, `KITE_REDIRECT_URL` or `.env`), `kite_setup.py` listens there (127.0.0.1 only) and catches Kite's
  answer: log in, nothing to paste. It sends a one-time value through Kite's `redirect_params` and accepts only an
  answer that carries it back; after 5 minutes, or Ctrl-C, it asks for the paste as before. Port 80 needs an
  administrator on macOS, so it says how to move the redirect to `http://127.0.0.1:8765/kite`. `--remember` keeps the
  redirect URL in `.env` with the key and secret.
- **The trade audit page uses the whole window.** Full width; from 1280 px the chart takes the window's height with
  the trade's numbers and costs beside it. Tiles for a test that was never frozen, or a replay never built, are left
  out, and a run with no trades no longer opens on the empty replay.
- **Earlier tests on the audit page.** An `earlier.js` beside the page (`window.EARLIER`) adds the trades of tests
  since re-frozen, with their own tiles and filter, apart from the current run's.
- **`kite_setup.py --remember`.** After a login that works, the Kite Connect app's key and secret are kept in the
  trading folder's `.env` (mode 600, written through no link), and later mornings ask only for Kite's login
  (Zerodha's daily login itself cannot be skipped). The order is the environment, then `.env`, then the prompt; a
  `.env` other users can read is refused. Without `--remember` the secret is still never written down.
- **Several paper accounts on one Mac and one Kite login.** On Kite a pass reads every stock's last trade in a
  few quote requests (`kitedata.last_trades`, up to 200 a request) instead of one a stock, so a 250-stock pass takes
  about 90 seconds, not 8 minutes; kitedata paces every process that shares a login through one file beside it
  (Kite's limits are per login); the autopilot's charts moved to `trader-broker/autofetch.py`. A trading folder's
  `trader/config.json` can set its `watchlist`, `pass_every_min` (5, 10 or 15), `pass_offset_min` and
  `evening_offset_min`, which the scheduler uses; `ops/macos/add-folder.sh NAME` runs `~/trading-NAME` beside
  `~/trading` (its scheduler and settle agents, the Kite login linked in). settle-missed.py works in any folder
  (TRADER_HOME) and saves only the charts of the stocks left open.
- **Tracking tests on two more lists (`ops/macos/shadow-lists.py`, `com.daytrader.shadowlists`).** The frozen
  rule's shadow on NIFTY LargeMidcap 250 and Smallcap 250, each a forward test of its own (`trader/forward-lm250.json`,
  `trader/forward-sc250.json`, frozen with `forward.py start --file ... --edge ...`), replayed at 16:25 from the day
  after the last one stored, with one alert. No trades on them: about 545 stocks cannot be fetched in a 5-minute
  pass, and their edge reports do not hold up out-of-sample. Never runs 09:00 to 15:40 (the live run's Kite budget).
- **The news check is precise enough to use.** On every headline of the morning of 2026-12-03 it would have
  blocked 17 of the Nifty 50, almost all on stories about something else (a Supreme Court pension ruling under five
  stocks, a basketball league under Titan, coal suits abroad under Coal India, a circuit-stocks list under BSE). A
  headline now counts only when its title names the company (trader-news/names.json for the Nifty 50, with each
  company's Google News search), and only events that can move a stock past a stop block: a suspension or circuit,
  fraud, default, an insolvency against the company, a SEBI order, a raid or arrest, a USFDA warning letter, a
  cancelled licence, a fine or demand of ₹100 crore or more. The same morning: one stock blocked, on a fraud story
  that names it. The brief keeps its broader tags (`topics` in the entry check).
- **The labels name the feed.** doctor's data lag, the pre-flight's data check, the daily report's lag line and the
  autopilot's stale-prices warning said "Yahoo" on a run fed by Kite; they now say which (`kitedata.source_name`),
  and the pre-flight says "Yahoo (Kite's failed)" when its Nifty bars came from the fallback.
- **A news check before an entry (trader-risk's `skip_on_news`, off by default).** A headline on the stock in the
  last `news_hours` (24) that trader-news tags `halt`, `risk` or `legal` (a trading halt, a fraud, a SEBI probe)
  blocks the entry; any other tag does not. check.py reads the headlines of the orders' stocks; the paper
  autopilot (trader-broker/autonews.py) those of the signals it could take, the day's room and two more, before
  it locks the broker log, with an 8-second timeout. The free feeds fail: then a warning, and the entry goes
  ahead. It cannot be backtested (the feeds keep no dated history), so switch it on at the start of a forward
  test, never in the middle of one. Switched on in the morning, it holds all day.
- **The forward test judges what the backtest expected.** The expected R a test is frozen with counts every
  signal of the rule; the shadow judged only the first 3 a day, a different set of trades (on the Nifty 50's
  ORB30 shorts: +0.07 R, -0.05 in-sample and +0.41 out-of-sample, against every signal's +0.03, +0.01 and
  +0.08). A test frozen now shadows every signal (`forward.py start --shadow-per-day 0`, the default) with stop
  rules found by replaying the backtest's own sessions (`SEQUENTIAL_EVERY`: 1,000 trades before a PASS, z 3.0,
  early STOP from 150, STOP at 5,000 or 120 R down). The paper autopilot's entries a day are their own setting
  (`--paper-per-day`, 3), and the paper trades keep the 3-a-day gate (`paper_stop_rules`: 300 trades, z 2.5),
  or a paper PASS, which the live lock needs too, would take years. Tests frozen before keep their shadow of 3
  and their stop rules.
- **A network outage is one problem, waited out once.** A chart neither Kite nor Yahoo could be reached for is
  `edge.NoConnection`, not bad data. The autopilot then waits 20 s and tries again; if the network is still
  down it stops asking for the other stocks, waits again and tries the open positions alone, and says so in one
  line, and gives up the retry 150 s into a pass so slow timeouts cannot cost the next pass (on 2026-12-02 at 10:31 one dropped pass made 57 heartbeat errors and left two positions unchecked).
  "Yahoo's used instead" is now written only once Yahoo's chart is in hand.
- **Yahoo's bars in the forward test are said.** Charts that fell back from Kite to Yahoo are one heartbeat line
  a pass (so one alert), and a daily report whose shadow replayed any says so in a "Data" line, which the
  evening alert carries, and in trader/forward.json (`shadow.yahoo`).
- **Code structure.** The eight modules over 1,000 lines are split by job (ticket.py, 1,992 lines, is now
  store, orderticket, fills, journal, reconcile and the command line; check.py, 1,737, is riskbase,
  daylimits, livegate, riskday, orderrules and check; guardian, edge, research, timemachine, scan and size
  likewise): no module is over 900 lines and no function over 80, with no exceptions left. The helpers copied
  into up to eight skills (parse_now, read_json, the Yahoo fetch, the session, charges and round trips, the
  order fingerprint, the drawdown, the Indian number format and more) live once, in core/tradercore.py. One
  line at the top of each tool finds core/, and `tradercore.use()` is the one way to reach another skill (88
  hand-written sys.path edits in ten shapes are gone). The tests import each tool once, by name, as the tools
  import one another. Nothing a tool prints or writes changes: the audit replay, the edge grid, research, the
  journal, tax, the risk check and sizing are byte-identical before and after on a copy of a live trading
  folder.
- **The structure is tested.** tests/test_repo.py fails on a module over 900 lines, two tools with one name,
  any other sys.path edit, an import cycle, a shared library importing a skill, a skill importing one its
  `DEPENDS` entry does not list (trader-risk imports none), or two functions with the same six-line body.
  Hosted CI also runs pyflakes' checks (ruff, F and E9) over the whole repo.
- **Running it on a Mac (`ops/macos/`).** The LaunchAgents the daily run needs on a laptop, under version
  control, with `install.sh` to set them up: the scheduler; a local alert relay (`NOTIFY_URL`) that shows each
  alert, logs it and pushes it to a phone through ntfy.sh, queueing what cannot leave yet; a session guard that
  keeps the Mac awake on power and alerts when it is unplugged, slept, lost passes or the scheduler went quiet; a
  settler that closes paper legs a sleeping Mac left open past the flat-by, as the missed pass would have, so the
  next pre-flight is not NO-GO; and a nightly, checked backup of the trading folder. Written after a session in
  which a closed lid on battery ran 22 % of the passes and left two paper shorts open overnight.
- **Hosted CI.** `.github/workflows/tests.yml` runs the suite on Python 3.9 to 3.14 on every push.
- **doctor**: a scheduler that went quiet names what to check where it runs (Docker, a Mac's sleep and
  LaunchAgent, or the process), not always the container.

- **Money to the paisa.** Charges, fills, lots, the journal, the tax year and the risk check's realised losses are
  worked in whole paise and decimals (`core/tradercore.py`: `paise`, `rupees`, `value_paise`, `money_sum`), a
  half paisa rounding up. As binary floats a half paisa often rounded down: STT on a sale of 24,900 is exactly
  6.225 and was booked as 6.22, now 6.23 (two risk tests and the edge report's total had the float's figure in
  them, now the hand-worked one). The files keep rupees as numbers with two decimals, so nothing that reads them
  changes. Every path that books a fill (the portfolio, the broker log, the Kite sync) now charges on the same
  exact value, so the two files always agree; a fill recorded by hand also uses the config's charge rates now.
  Selling part of a lot or covering part of a short takes its share in whole paise and the last share takes
  what is left, so the parts always sum to the lot. A NaN price is refused, not booked.
- **A money check.** A new portfolio records the cash it `opened_with` and the day it `opened_on`, and `doctor`'s
  new `money` row replays every fill since then: cash and charges paid must match the broker log to the paisa.
  An older portfolio without `opened_with` has its charges checked and a WARN asking for it.
- **Every decision file written whole or not at all.** `tradercore.write_json` / `write_text` write a temporary
  file of their own, flush it to the disk, rename it over the old file and flush the folder; two writers never
  share a temporary file. The day's held limits, events, the stop and target plan, the stop switch, orders, the
  scheduler's state, alerts, news, the scanner's lists, the Kite instrument list, the edge report and the config
  migration were written in place or without a flush; a test fails on a new direct write. Taking the broker
  log's lock clears temporary files a killed write left behind (older than 10 minutes).

- **No function over 100 lines.** The ten longest are split into named steps, each with a docstring saying
  what it decides: `size_trade` (186 lines), `research.main` (160), `entry.evaluate` (153),
  `preflight.run_checks` (151), `guardian.decide` (144: one function per rule, protect, restore, trim,
  through-the-stop), `edge.edge_report` (144), `research.run_research` (127), `doctor.run` (126),
  `ticket.main` (125), `daily.main` (116), `morning.main` and `timemachine.time_machine` (103). Behaviour is
  unchanged, checked old against new: 60,000 random sizings, 50,000 random guardian books reaching every rule,
  4,000 random entry checks, and the edge report and the research run on the fixtures under every setting,
  each output identical. `tests/test_repo.py` now holds every function to 100 lines, and the ten between 80 and
  100 may only shrink.
- **One clock.** India's time comes from `core/tradercore.py` only (`ist_now`, `ist_today`, `ist_of_epoch`,
  `to_ist`, which also takes an aware time now): two dozen places that added 5:30 by hand, trader-news's own
  copy of the helpers, use it, and a test fails on a new one.
- **A ledger under the broker log and the portfolio.** Both files were rewritten whole on every write, with a
  day's backup as the only history, and a fill wrote them one after the other: a process killed between the two
  left the portfolio holding a fill the log did not, which the next Kite sync would add again. Now:
  - every write to trader/state/broker.json and trader/portfolio.json is first appended to
    trader/state/ledger.sqlite3 (`trader-broker/ledger.py`; SQLite in WAL mode, flushed to the disk): the change
    (the records added, the fields that changed) or now and then the whole file, each entry with the file's hash
    and a hash chain over the entries before it;
  - a fill (ticket.py `fill`, `result`, `paper`, `paper-check`, the Kite `sync`, the autopilot's entries and
    exits) is one transaction (`ticket.atomic`): a process that died part-way is rolled back the next time the
    broker log's lock is taken;
  - taking the lock also rebuilds a file that is missing or unreadable, finishes a write cut off between the
    ledger and the file, and keeps (and logs) a file changed by hand or by an older copy of the pack;
  - `trader.py ledger verify | log | show` checks the chain and every replay, lists the changes, and prints a
    file as it stood at any entry or time; `doctor` has a ledger row;
  - the paper autopilot fetches its charts before it takes the broker log's lock, so it holds the lock for well
    under a second instead of up to four minutes: the guardian, which waits 10 seconds to log a live fill, no
    longer misses one while a pass runs. The pass reads the log again under the lock, so nothing written
    meanwhile is lost;
  - forward.py's files (the forward test's record, the heartbeats) are flushed to the disk as they are written.
  The first write by this version starts the ledger from the files as they are; nothing to migrate.
- **The daily run says when it did not run.** On 30 November the paper run's Mac slept from 09:53 to 13:11 and
  again until 14:51 (the lid closed on battery, which caffeinate cannot stop): 10 of 76 passes ran, and nothing
  said so but a passes count in the daily report. Now:
  - the scheduler keeps an operations log (`trader-broker/metrics.py`, trader/state/metrics-YYYY-MM.jsonl): each
    job's time and exit codes, and each stretch in which passes were due and nothing ran, with the passes missed;
  - such a stretch is printed and alerted when the scheduler next runs ("nothing ran from 09:53 to 13:11 IST, 39
    autopilot passes missed", with a battery hint on a Mac);
  - the daily report's autopilot line adds the day's coverage ("10 of 76 passes ran (13 %); nothing ran ...");
  - `doctor` warns when the scheduler's alerts are off, when this Mac is on battery, and when the last session's
    coverage was under 90 %; `trader.py metrics` summarises the last days (coverage, gaps, failures, job
    durations at the median and the 95th percentile);
  - a runbook in the README ("When something goes wrong").
  `doctor.run` gave its scheduler and live-account rows to their own functions (126 lines, from 162).
- **Kite's prices, optionally, instead of Yahoo's.** `"data_source": "kite"` in trader/config.json makes every
  intraday chart the tools read come from Kite Connect (`core/kitedata.py`): its historical 5- and 1-minute candles
  and its quote's last trade, put into Yahoo's chart shape so nothing downstream changes. Decisions are then made on
  the prices a live order meets. The instrument tokens are read from Kite's list once a day
  (trader/state/instruments.json). A chart Kite cannot give falls back to Yahoo's with a warning in the autopilot's
  output and heartbeat. Kite's quote API takes one request a second, so a pass over the Nifty 50 takes about a
  minute (Yahoo's about half that). Yahoo stays the default; standalone skill zips carry the new file.
- **The guardian wakes on Kite's pushed order updates.** A live entry that filled just after a pass waited up to 5
  seconds for its stop. The armed guardian now listens to Kite's WebSocket (`trader-broker/kitews.py`, a minimal
  standard-library client) and runs a pass as soon as an order changes, 0.3 s later so the positions have caught
  up. The update only wakes it; the actions still come from a fresh read of Kite's book, and the 5-second reads go
  on whatever the link does. `"guardian_order_updates": false` turns it off.
- **No entries at or after the flat-by.** A config with `no_entries_after` later than `flat_by` let an entry in
  that the flat-by closed at once, for nothing but its charges; trader-risk now blocks it ("window: no new entries
  at or after the flat-by").
- **The autopilot closes each position once.** When two or more of its positions closed in the same pass (most
  often at the flat-by), every close after the first was made on the copy of the leg from before the broker log
  was re-read, so it was logged as a fill but never saved on the leg. The next pass closed it again: for a long
  the second sale was refused and the pass failed; for a SHORT the second buy-back went through and left a long
  in the paper portfolio (on 5 November's bars, three shorts at the flat-by ended long 81 HDFCBANK and 150 SBIN,
  with three extra fills and their charges). Each leg is now looked up afresh after every close. A forward test
  of a short rule run on the earlier code should have its paper trades checked for repeated flat-by buys.
- **The risk check and the autopilot pass in small pieces.** trader-risk's `check()` (616 lines) is now the day's
  context, worked out once, and two tables of small rules run in a fixed order (`ORDER_RULES`, `ENTRY_RULES`); the
  autopilot's pass (287 lines) is its stages (`_ready`, `_morning`, `_rule`, `_market`, `_entries`, `_exits`). No
  verdict, reason, warning or fill changed: the old and new code gave identical output on every `check()` call the
  test suite makes plus four random variations of each, on 50,000 random batches built to fire many rules at once,
  and on 24 whole days of autopilot passes. The IST conversions (`to_ist`, `ist_to_utc`, `parse_utc`) that eight tools
  each defined are one copy in `core/tradercore.py` (trader-news, and the tools that add +5:30 inline, still have
  their own). A repo test holds every function to 80 lines; the 23 over it
  now may only shrink.
- **The guardian reads one consistent book.** Kite's positions and orders are two requests; a stop filling between
  them showed the shares still held and the stop already short, so the guardian decided a second stop was missing.
  The check before sending usually caught it, but a stop filling in two parts, one in each check's gap, got through:
  a 20-share SL-M on a position of 1 share, which would have opened a 19-share short when it triggered. The
  positions are now read on both sides of the orders and the book is taken only when they held still (up to 3
  reads of the orders; then the positions read after the orders, which can only under-count a stop's work, never
  invent a gap). One more request per snapshot.
- **The autopilot and the shadow size trades with the stop buffer.** With `stop_slippage_bp` set, trader-budget and
  trader-risk measured the max loss at the slipped stop, but `edge.size_for` (the autopilot's and the shadow's
  sizing) measured it at the trigger: at 3 bp the risk check blocked 46 % of the autopilot's entries for their
  loss, and the paper and shadow halves of the forward test would have drifted apart. All three now size alike.
- **The guardian paces its Kite requests.** A flat-by pass with three positions made about 25 calls back to back,
  over Kite Connect's limit of about 10 a second per API key, at the moment the exits matter most. Requests are
  now at least 110 ms apart, and a 429 (too many requests; Kite did nothing) is tried again after 1 and 2
  seconds. A timeout is still never re-sent.
- **Live orders go through Zerodha's hosted Kite connector.** The self-hosted kite-mcp-server takes no
  `market_protection` on `place_order` or `modify_order` (checked on its 10 July 2026 code), so Kite would reject
  its market entries and SL-M stops. Tickets now print calls for the hosted connector's `orders` tool (`mode:
  place`, with `market_protection`), whose orders each need the user's approval in Kite; trader-broker's live
  section, the safety block in every skill and the README say so.
- **Positions from the hosted connector are no longer doubled.** Its `portfolio` (mode `positions`) answers one
  list with `view: day` and `view: net` rows; `ticket.py` (reconcile, sync) and the guardian now read the net rows
  only.
- **The pre-flight says when no stock dates are recorded.** With no results day or ex-date of any stock in the
  next 30 days in trader/events.json, the results-day and ex-date blocks cannot fire: a note says so.
- **The guardian counts rejects per position.** Two rejected stops on this morning's trade no longer make it close
  this afternoon's new position in the same stock without trying a stop.
- **The autopilot's fill minute counts by its close.** Its high and low may be from before the order filled.
- **day.sh's lock folder goes stale after 10 hours**, so a process that reused a dead stretch's pid cannot hold
  it.

- **Kite's 2026 API rules in the live path.** Every MARKET and SL-M order (the guardian's and the tickets' Kite calls)
  carries `market_protection` (-1, Kite's automatic protection; `"guardian_market_protection"` overrides, null
  leaves it out): from 1 April 2026 Kite rejects API market orders without it, so the guardian's protective stops
  would have been rejected. `"kite_static_ip"` names the static IP registered with the Kite app: an armed guardian
  and `doctor --online` check this machine against it, and an order Kite refuses for its IP alerts at once.
- **The guardian never leaves a position without a stop at the flat-by.** It used to cancel the stop and then send
  the market close; a rejected close left the position bare until Zerodha's square-off. It now cancels the targets
  and waiting entries first, then turns each stop into a MARKET order in one modify and closes what the stops do
  not cover. A stop Kite will not convert, or more stops than shares, falls back to cancel-then-close. After 5
  rejected closes on a symbol it stops sending and alerts.
- **Two rejected stops on an approved position close it at market** (its targets cancelled first), instead of
  leaving it open with an alert. A position the pack did not plan is still only alerted.
- **The stock's real NSE tick.** NSE sets each stock's tick from last month's close, not today's price, so near a
  band edge a stop on the price's tick is rejected. The guardian reads every NSE stock's tick from Kite's instrument
  list once a day (`trader/state/ticks.json`; `kite_setup.py` saves it too); `exit.py` uses it, trader-risk blocks
  a price off it, and a live entry is blocked when there is no list this month. Without the list the guardian puts
  a stop on the tick of the band above the price, valid either way.
- **The paper autopilot no longer exits on bars from before its fill.** A pass that ran late took a signal one bar
  old, filled at the price now, and then checked the bar that had closed before the fill for its stop and target.
  Exits now count from the fill's minute, and in the fill's own bar only the stop, as in the shadow replay.
- **`preopen.py` runs on Python 3.14** (a bare `%` in a help string stopped every command, the scheduler's morning
  reminder included). A new test starts every tool on the Python running the suite, and `tests/all_pythons.sh` runs
  the suite on every Python installed.
- **`day.sh` runs on macOS.** Without `flock(1)` it said "already running" and did nothing; it now falls back to a
  lock folder, taken over when the stretch holding it has died.
- **The broker log survives a power cut.** `write_json` flushes the file and its folder to the disk, and the broker
  log and the paper portfolio keep a copy a day from before the day's first write (`backups/`, 14 days).
- **A phone alert in December** while next year's NSE holidays are missing (weekly, daily from the 24th).

- **`kite_setup.py`: connect a trading folder to Kite in one command, read-only.** Sets the folder up on paper, asks
  for the Kite Connect app's key and secret (the secret hidden, never written), opens the login, takes the pasted
  redirect address, saves the day's session (you only), and checks that NSE, MIS, SL-M and market orders are open to
  the account, with what is held and pending. `--save` keeps Kite's answers with personal fields removed.
- **A stop-slippage buffer** (`stop_slippage_bp`, 0 by default, so nothing changes until you set it): trader-budget
  sizes and trader-risk checks the max loss as if the SL-M filled that many basis points past its trigger, charges
  included, so the two always agree; an approval records the max loss trader-risk passed. `ticket.py journal` now
  measures how far past the stop your stopped-out trades filled (live and paper apart: average, 80th percentile,
  worst), the figure to set it from.
- **The guardian in Docker, opt-in.** `docker compose --profile live up -d` runs `guardian.py run --arm --forever`
  next to the scheduler: every session, nights and weekends waited out, the day's Kite session read each morning
  (an alert until `guardian.py login` has been run), with a healthcheck on its heartbeat. Without the profile
  nothing changes.
- **doctor shows missing live fills** (the check that blocks live entries) as a FAIL row.
- **One copy of the charges.** `core/tradercore.py` has `order_charges`; the five skills that had their own copy
  call it.
- **A day of unlogged live fills blocks live entries.** Kite's get_trades only has today's, so a day nobody synced
  lost its fills and the weekly, monthly and drawdown limits counted less than was lost. trader-risk now blocks live
  entries (and the pre-flight says NO-GO) while, in the last 5 sessions, an approved live entry has no logged fill
  or a day's intraday fills do not net to flat. `ticket.py fill --date` adds a fill from Zerodha Console's
  tradebook; the new `ticket.py nofill` records, with a reason, an entry that never filled.
- **The guardian's stop for an unplanned position follows the live ramp and the drawdown cut.** It used the full max
  loss per trade, wider than any live entry trader-risk would allow while the ramp is at 25 % or the drawdown cut
  is on (with the live lock closed, the ramp's first step).
- **The live ramp pairs each round trip with its own entry.** Two entries in one stock on one day both took the
  second one's max loss, so the first trade's R was wrong. `live_ramp` also returns each trade's R.
- **You are told when the live guardian is not running.** trader-risk blocks live entries unless the guardian
  is armed and checked in within 60 seconds (`require_guardian`, on by default, held all day like the other
  limits). The guardian alerts on its way down (a crash, Ctrl-C, `docker stop`) and records why in its heartbeat;
  `GUARDIAN_PING_URL` adds a dead-man's switch that alerts even when the machine dies. The scheduler alerts once
  when the guardian goes quiet during a live session and once when it is back (it wakes every 30 seconds then),
  and `doctor` reports it and whether today's Kite session exists.
- **No hosted CI.** The GitHub Actions workflows (the test matrix and the tag-built GHCR image) and
  `docker/compose.release.yaml` are removed. The tests run locally before each merge, and the Docker image still
  runs the whole suite before it builds; pin a release by building from its tag.

Fixes from a review of the research and the paper autopilot. A forward test running now sees a code change:
paper fills get worse by the test's own slippage, so start a new test (`forward.py start --replace`) rather than
mixing the two.

- **Live fills reach the risk check.** The daily, weekly, losing-streak and drawdown limits read fills from
  `trader/state/broker.json`, and on a live account those only got there when typed in by hand, so a stop the
  guardian placed could fill and the limits never saw the loss. `ticket.py sync --trades <get_trades JSON>` logs
  each Kite trade once (by trade id; the trades of one order become one record, as Zerodha caps brokerage per
  order) in the log and the portfolio; fills already typed in are matched, not doubled. The guardian syncs after
  every pass on a live account (`--no-sync` to turn it off). The risk check and the journal now pair each day's
  fills in the order they filled, so a fill logged late cannot be paired as the wrong side.
- **The live guardian** (`trader-broker/guardian.py`). Kite has no bracket order for stocks, so a live entry
  had no stop at the broker until someone placed it, and nothing cancelled the stop when the target filled. The
  guardian, armed by the user (`run --arm`, live accounts only), reads Kite every 5 seconds and may only protect or
  reduce: an SL-M at the approved stop for any uncovered shares, a moved-away stop restored, the pack's extra or
  orphaned legs cancelled, a market close past an approved stop, and everything closed at the flat-by. Every
  action is re-checked against a fresh read of Kite before it is sent; it never opens, adds, widens a stop or
  touches delivery. Dry run by default; `plan` works offline on saved Kite answers. Standard library only.
- **The daily loss limit counts what a trade really lost.** It added up today's entries' PLANNED max losses only,
  so a stop that slipped past its plan went uncounted: realised -1,132 on a 500 plan left room for another entry
  under a 1,500 limit. Each symbol now counts the larger of its planned max losses and its realised loss today
  after charges (plus the planned max loss of a position still open), with a warning naming the slip.
- **Live fails closed.** On a live account, a check that cannot run blocked nothing: no `trader/sectors.json`, no
  or a stale `trader/surveillance.json`, an unknown price band, no Nifty price, or no fresh price for a market order
  only printed a warning. Each now blocks a live entry (exits are never blocked); paper keeps the warnings.
- **One answer for the copied arithmetic.** `tests/test_parity.py` holds the five copies of Zerodha's charges, the
  four round trips, the two order fingerprints (trader-broker only shows an order trader-risk passed by its
  fingerprint) and the tick sizes and rounding to one result, so a copy cannot drift unnoticed.
- **Tests run clean under pytest too:** the repo-layout test ignores `.pytest_cache` and the like, and a helper
  pytest took for a test is renamed.
- **Paper fills like the shadow.** The autopilot charged no basis points of slippage: entries at Yahoo's last trade
  and stops at the stop, a tick worse. Every paper market fill (entry, stop, flat-by) now pays the frozen test's
  `slippage_bp` (3 by default) and a tick, exactly as the shadow replay does, so paper is never kinder than the
  shadow. On the frozen ORB rule 3 bp is about 0.075 R a trade, the size of the edge it is testing.
- **The autopilot's risk check sees the whole day.** It used to pass only the stock's price, so the 3 % Nifty
  halt and the NSE price band never fired on paper. It now passes Nifty's price and previous close (from the bars
  it already has) and the bands in `trader/bands.json` (`--bands`).
- **The gate counts days, not just trades.** The sequential gate's standard error is now the larger of the
  per-trade one and the one over whole days: a day's trades share the market's move. Simulated at a same-day
  correlation of 0.15 (the fixtures' figure), a rule with no edge passed 4.7 % of the time; now 2.5 %.
- **`trader/sectors.json` is in the repo**, with `scan.py sectors` to rebuild it from NSE's Nifty 500 list. It was
  ignored by `.gitignore`, so a fresh clone failed three tests and the Docker build, and the sector cap was off.
- **Honest wording.** Close fills are optimistic, not an upper bound. 5-minute research fills at the next bar's
  open are no delay at all, not "harsher than a real order". Paper's "Entry slippage" is drift, not a measured
  cost, and is no longer offered as the figure for backtests.
- **New tests:** no look-ahead (every signal is identical on the day cut right after it), paper and shadow exits
  are one rule, paper pays the shadow's slippage, the index halt and price band reach the autopilot, same-day
  trades count as one draw.
- **Burned sessions in research.py.** `trader-timemachine/burned.json` lists the sessions no test may count:
  13 August to 6 November 2026 (edge.py's grid picked the hypotheses there) and 7 November onward (the forward
  test's). `research.py run` leaves them out, refuses data that is all burned, and `--include-burned` explores
  them as IN-SAMPLE with nothing able to pass. A frozen plan records the list.
- **No verdict from the Monte Carlo.** timemachine.py no longer says "leans / strongly toward the target": its
  replays draw each bar on its own, so the odds reflect the stock's range and recent drift (a short gets the
  mirror image), not an edge. It prints the odds and a line saying what they are not.
- **One lock on the broker log.** ticket.py's writing commands (approve, decline, result, paper, paper-check,
  fill) and the autopilot's whole pass hold `trader/state/broker.lock`, so a record written by hand during a
  pass is no longer overwritten by the pass's last write.
- **A missing bar no longer drops a stock's day.** edge.py fills a bar Yahoo left out flat at the close before
  it (it adds no move of its own; a stop only the missing bar reached is missed) instead of leaving out the whole
  session, which chose sessions on what
  happened later. A session missing its 9:15 bar or more than 15 bars is still left out; the report says what
  it filled.

- **The gap-up test decides on what an order can see.** openclose.py's one passing rule (short a 2 % gap-up in
  the pre-open auction) picked its stocks on the official open, which is fixed at 9:08 after the last pre-open
  order. Its ten-year +0.28 R is now labelled an upper end. `trader-broker/preopen.py` saves a snapshot of the
  indicative prices taken from 9:00 to 9:08 (NSE's pre-open JSON saved from a browser, a Kite `get_quote` reply,
  or a CSV; it never fetches), and a gap test frozen now (`gapshadow.py start --replace`) decides on it and fills
  at the official open. A day without a snapshot is skipped with the reason; an older test warns in every status.
  The Docker scheduler alerts at 9:03 when today's snapshot is missing.
- **An off switch for the paper autopilot.** `"paper_autopilot": false` in trader/config.json makes every pass do
  nothing; the shadow replay after the close then judges the frozen rule, the machine need not be awake from 9:15
  to 15:30, and the pre-flight and the daily report know it is off.
- **The Time Machine's history keeps days with missing bars**, filled flat as edge.py does, instead of leaving them
  out (which picked days on what happened later). On the INFY fixture it adds 15 October: 21 trades, not 20,
  -0.37 R, not -0.35. The replays' pool still uses complete days only, since flat bars would understate the moves.

## 3.0.0

The platform release: the pack as something anyone with Claude Code can install, upgrade and trust.

- **One copy of the shared tables.** The NSE holidays, special sessions, tick sizes and Zerodha's charges moved
  from eleven copies in the skill scripts to `core/nse.json` and `core/brokers/zerodha.json`, read through
  `core/tradercore.py`. A new year's holidays is one edit. The code fingerprint now covers `core/`.
- **One command.** `core/trader.py` runs every tool (`trader.py check`, `trader.py daily`, ...) plus the pack's own
  commands: `setup`, `doctor`, `migrate`, `stop`, `resume`, `version`, `mcp`, `package`. In Docker: `trader`.
- **`doctor`.** A health check of the install and the trading folder (OK / WARN / FAIL), `--online` for Yahoo
  and the clock, `--bundle` for a redacted support file.
- **Config versions.** `trader/config.json` carries `config_version` (now 3). `trader.py migrate` brings an older
  one up (adds `"broker": "zerodha"`), keeps a backup and never changes a limit. Unknown keys are flagged.
- **The stop switch.** `trader/STOP` blocks every new entry, paper or live, and makes the pre-flight NO-GO.
  Exits are never blocked. Only `trader.py resume` turns it off.
- **An MCP server in the plugin.** `core/mcp_server.py`, standard library: `doctor`, `status`, `forward_tests`,
  `journal`, `daily_report`, `schedule` (read only) and `stop`. No order tool, by design.
- **Releases.** CI on Python 3.8 to 3.13 and macOS; a tag-triggered release that publishes a multi-arch image;
  `docker/compose.release.yaml` to run a pinned version without building.
- **Standalone skill zips.** `trader.py package` builds a skill plus the shared tables, for claude.ai.
- **The Pelosi Tracker is its own plugin**, `congress-trades`, in the same marketplace: it is US-only.
- **Fine print.** The README says plainly what the pack is (an education and research tool, run by each user for
  their own account) and is not (advice, signals, or a service for others).

From the trading review (the edge has to survive honest fills and a test big enough to see it):

- **The sequential gate.** New forward tests are frozen with it: no PASS before 300 trades, then only when the
  average less 2.5 standard errors is above 0; STOP from 40 trades when clearly losing, from 300 while under
  +0.05 R, at 1,300 if still not proven, or on a 30 R fall. Simulated on these rules' spread, a rule with no
  edge passes about 3 % of the time (the old 40-trade gate: about 45 %). Old tests keep their 40-trade verdict,
  but trader-risk's live lock now needs a sequential PASS.
- **Realistic fills.** `edge.py --fills realistic`: in at the next bar's open, `--slippage-bp` on every market
  fill, targets only when traded through. The default (`close`) is unchanged and labelled an upper bound. The
  report shows the best rule with realistic fills at 0, 3 and 6 bp, and a rule only PASSES if it still makes
  money there at 3 bp. New shadow tests fill realistically (`forward.py start --fills realistic --slippage-bp`).
- **A baseline to beat.** Every stock on every session, the rule's side, stop width and target, in at 9:30
  whatever the chart did: a rule that does not beat it is the day's drift, not its setup.
- **Slippage in basis points.** The journal and the daily report give the autopilot's measured entry slippage in
  bp, the figure to feed back into `--slippage-bp`.
- **research.py**: about ten hypotheses written down in advance, tested walk-forward on years of bars you
  bring (a vendor's 1-minute CSVs, rolled up), with fills a minute after the signal, point-in-time index
  membership, a holdout recorded when it is looked at, and a test of picking the best rule so far before each
  fold. `trader.py research`.
- research.py **check** (unadjusted splits, bad prints, broken and short sessions, refused before a run),
  **power** (a planted edge in made-up bars: +0.056 R found 4 times in 10 with ~870 trades, 9 in 10 with ~3,400;
  no false passes), **plan** (hypotheses and settings frozen before the data), **bhavcopy** (NSE's daily files,
  adjusted with NSE's own previous closes, for openclose.py), the break-even slippage of each hypothesis, and a
  last-hour setup (`late`) for the research harness only.
- research.py **budget** (each hypothesis's trades projected to 50 stocks x 2 years against what a +0.06 R test
  needs; the untestable are dropped, the list now 10), **crosscheck** (a vendor's sample against the archive:
  catches bars labelled by their end, a one-minute look-ahead) and **plan --decision** (what you will do with the
  answer, written before it).
- edge.py's header now matches the grid: 96 rules, 16 filters, 1,536 combinations.

Upgrading from 2.x: pull, run `python3 core/trader.py migrate` in your trading folder, then `doctor`. If you
copied skill folders into `~/.claude/skills/`, copy `core/` there too. Wait for a running forward test to end
first.

## 2.0.0-india.1

The NSE day-trading pack: ten NSE skills and the Pelosi Tracker, paper autopilot, forward and shadow tests,
the daily report, the audit page and the Docker scheduler.
