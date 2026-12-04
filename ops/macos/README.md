# Running the paper autopilot on a Mac

A MacBook is a fragile place for the daily run: with the lid closed on battery it sleeps whatever `caffeinate`
says, and every pass, the 15:10 flat-by and every alert stop with it (on 2026-12-01 that cost 78 % of a session
and left two paper shorts open overnight). An always-on machine with Docker (`docker/compose.yaml`) is better.
Where it has to be the Mac, these LaunchAgents make the run as robust as a laptop allows:

| agent | script | when | what |
| --- | --- | --- | --- |
| `com.daytrader.scheduler` | the pinned `trader-broker/scheduler.py run` | always | the trading day; alerts to `NOTIFY_URL`, the relay below |
| `com.daytrader.notify` | `notify-relay.py` | always | `NOTIFY_URL` on 127.0.0.1:8737: a Mac notification, `trader/logs/alerts.log`, and your phone via ntfy.sh (queued and resent when offline) |
| `com.daytrader.awake` | `session-guard.py` | 08:30 weekdays | keeps the Mac awake on power to 15:55; alerts when unplugged (every 15 min), after a sleep, when the scheduler goes quiet, on lost passes, on autopilot errors, on a missing Kite login; posts the day's coverage at 15:36 |
| `com.daytrader.settle` | `settle-missed.py` | 15:40 and 08:20 weekdays, on wake if slept through | closes paper legs a sleeping Mac left open past the flat-by, as the missed 15:16 pass would have, so the next pre-flight is not NO-GO |
| `com.daytrader.backup` | `backup-trading.py` | 16:10 weekdays, on wake if slept through | `~/trading` into `~/trading-backups/` (14 kept, the ledger copied consistently, each archive checked) |
| `com.daytrader.shadowlists` | `shadow-lists.py` | 16:25 weekdays, on wake if slept through | tracking tests, no trades: the frozen rule's shadow on NIFTY LargeMidcap 250 and Smallcap 250 (`trader/forward-lm250.json`, `trader/forward-sc250.json`, each frozen with `forward.py start --file ... --edge ...`), replayed after the close from the day after the last one stored; one alert with both totals; never between 09:00 and 15:40, when the live run needs Kite's request budget; a list with no frozen test is skipped |

Install (or update) from the repo, with the code pinned at `~/day-trader-run` and the trading folder at
`~/trading`:

```bash
ops/macos/install.sh --dry-run
ops/macos/install.sh
```

## More paper accounts on one Mac

Each paper account is a trading folder of its own (`~/trading-NAME`: its own budget, limits, watchlist and
forward test) on the same pinned code and the same Kite login:

```bash
mkdir ~/trading-sc250 && cd ~/trading-sc250 && python3 ~/day-trader-run/trader-broker/scheduler.py setup
# trader/config.json: "watchlist": "trader/smallcap250.txt", "pass_every_min": 10, "pass_offset_min": 5,
#                     "evening_offset_min": 40   (and the account's budget and limits)
# trader/edge.json from edge.py run --watchlist ... --write; then forward.py start --rule ...
ops/macos/add-folder.sh sc250 --dry-run
ops/macos/add-folder.sh sc250
```

`add-folder.sh` links the folder's Kite login to `~/trading`'s (one `kite_setup.py` each morning renews it for all)
and loads `com.daytrader.scheduler.sc250` and `com.daytrader.settle.sc250`. Kite's limits are per login: kitedata
paces every process through one file beside the login, and on Kite a pass reads all its stocks' last trades in a
few quote requests, so a 250-stock pass takes about 90 seconds. Folders on a 10-minute cadence with their own
offsets take turns rather than queue. `--remove` unloads a folder's agents and keeps its records.

Phone alerts: install the ntfy app, pick a topic name nobody could guess, subscribe to it, and put it in
`~/trading/launchd/.ntfy-topic` (`chmod 600`). ntfy.sh then sees the alert lines (no trades, no keys). The topic
is never committed.

Every market day: `kite_setup.py` in `~/trading` before 09:15 (Kite's login lasts one day; run it once with
`--remember` and later mornings ask only for the login, the app's key and secret kept in `~/trading/.env`, readable
by you only; with the app's redirect URL at `http://127.0.0.1:8765/kite` and `--redirect http://127.0.0.1:8765/kite`
given that once, the login is one click: `kite_setup.py` catches Kite's answer, nothing to paste), and power connected and the lid open from 09:15 to 15:31. The agents tell you when it is not; they
cannot stop a closed lid on battery from sleeping.
