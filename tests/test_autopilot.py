"""trader-broker's autopilot.py, replayed pass by pass through 5 November 2026 on the edge report's real fixtures
(five Nifty 50 stocks and Nifty 50: Yahoo's 5-minute bars)."""

import io
import argparse
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, FIX
replay = load("trader-timemachine", "replay")

autopilot = load("trader-broker", "autopilot")
forward = load("trader-broker", "forward")
ticket = load("trader-broker", "ticket")
journal = load("trader-broker", "journal")
EDGE = os.path.join(FIX, "trader-timemachine", "edge")
FIVE = ("INFY.NS", "TCS.NS", "HDFCBANK.NS", "RELIANCE.NS", "SBIN.NS")
DAY = "2026-11-05"


def quiet(fn, argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = fn(argv)
    return code, out.getvalue(), err.getvalue()


class Autopilot(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.wl = os.path.join(self.d, "five.txt")
        with open(self.wl, "w") as fh:
            fh.write("\n".join(FIVE) + "\n")
        self.p = {k: os.path.join(self.d, k + ".json") for k in ("forward", "state", "portfolio", "config",
                                                                 "sectors", "events", "surveillance", "preflight",
                                                                 "limits-state")}
        with open(self.p["surveillance"], "w") as fh:
            json.dump({"symbols": {}, "updated": DAY}, fh)

    def tearDown(self):
        shutil.rmtree(self.d)

    def config(self, **c):
        with open(self.p["config"], "w") as fh:
            json.dump(dict({"budget": 100000}, **c), fh)

    def start(self, rule="orb15 long tight 2R none"):
        quiet(forward.main, ["start", "--fills", "close", "--rule", rule, "--expect-r", "0.05", "--expect-low", "-0.1",
                             "--file", self.p["forward"], "--today", DAY])

    def pass_at(self, hhmm, day=DAY):
        args = ["run", "--once", "--now", "%s %s" % (day, hhmm), "--offline", EDGE, "--watchlist", self.wl]
        for k, v in self.p.items():
            args += ["--" + k, v]
        return quiet(autopilot.main, args)

    def whole_day(self):
        lines = []
        for m in range(9 * 60 + 20, 15 * 60 + 21, 5):
            code, out, err = self.pass_at("%02d:%02d" % divmod(m, 60))
            self.assertEqual(code, 0, err)
            lines += [x for x in out.splitlines() if "nothing to do" not in x]
        return lines

    def test_it_trades_exactly_what_the_shadow_replays(self):
        # with the account limits that the shadow does not model switched off, every 5-minute pass of the day
        # gives the shadow's three trades, to the paisa
        self.config(budget=1000000, max_same_side_risk_inr=0, max_entries_per_sector=0, max_charges_pct_of_risk=0,
                    max_daily_loss_inr=0)
        self.start()
        lines = self.whole_day()
        # nobody ran the pre-flight this morning, so the first pass (9:20) does, and it says GO
        self.assertEqual(lines[0], "Pre-flight 2026-11-05 at 09:20 IST: GO")
        trades = [x for x in lines if x.startswith("2026-11-05 ")]
        self.assertEqual(trades[0], "2026-11-05 9:40: BUY 41 INFY.NS at 1160.60, stop 1149.80, target 1182.20 "
                                    "(paper, autopilot)")
        self.assertIn("2026-11-05 15:10: SELL 41 INFY.NS at 1164.80 (flat-by, paper, autopilot)", lines)
        with open(self.p["state"]) as fh:
            mine, still = journal.round_trips(json.load(fh), DAY, DAY, paper=True)
        self.assertEqual(still, [])
        quiet(forward.main, ["shadow", "--date", DAY, "--symbols", ",".join(FIVE), "--offline", EDGE,
                             "--file", self.p["forward"], "--today", DAY, "--config", self.p["config"]])
        with open(self.p["forward"]) as fh:
            shadow = json.load(fh)["shadow"]["sessions"][DAY]
        self.assertEqual(sorted((t["symbol"], t["net"]) for t in mine), sorted((t["symbol"], t["net"]) for t in shadow))
        self.assertEqual(len(mine), 3)
        # the trades carry their stop, so the journal measures R, and the approval says who said yes
        self.assertEqual(sorted(round(t["R"], 2) for t in mine), sorted(round(t["R"], 2) for t in shadow))
        with open(self.p["state"]) as fh:
            replies = {r.get("reply") for r in json.load(fh)["orders"] if r.get("status") == "approved"}
        self.assertEqual(replies, {"autopilot (paper)"})

    def test_a_late_pass_never_exits_on_a_bar_from_before_its_fill(self):
        # INFY signals on the 9:35 bar (slot 4). A pass that missed 9:41 and runs at 9:46 still takes it, but
        # fills now, in the 9:45 bar (slot 6): the 9:40 bar (slot 5) closed before the order and cannot stop it
        # out or fill its target
        self.config(budget=1000000, max_same_side_risk_inr=0, max_entries_per_sector=0, max_charges_pct_of_risk=0,
                    max_daily_loss_inr=0)
        self.start()
        code, out, err = self.pass_at("09:46")
        self.assertEqual(code, 0, err)
        with open(self.p["state"]) as fh:
            leg = [l for l in json.load(fh)["paper_legs"] if l["symbol"] == "INFY.NS"][0]
        self.assertEqual((leg["entry_slot"], leg["fill_slot"], leg["checked"], leg["fill_min"]), (4, 6, 5, 31))
        self.assertEqual(leg["status"], "open")

    def test_the_fill_bar_counts_only_after_the_fill_and_only_the_stop(self):
        leg = {"stop": 1149.8, "target": 1160.0, "slip_bp": 0, "through": 1}
        bar = (1152.0, 1165.0, 1148.0, 1151.0, 0)                    # touched the target and the stop
        mins = {30: (1152.0, 1152.0, 1148.0, 1150.0), 31: (1150.5, 1165.0, 1150.0, 1160.0),
                32: (1160.0, 1161.0, 1155.0, 1156.0), 33: (1156.0, 1157.0, 1151.0, 1151.0),
                34: (1151.0, 1152.0, 1150.0, 1151.0)}
        # filled at minute 31: the stop at minute 30 came before the order, the target in its own bar does not count
        self.assertIsNone(autopilot.exit_after_fill(bar, 6, mins, leg, True, 0, 0.1, 0, 31))
        mins[33] = (1156.0, 1157.0, 1149.0, 1151.0)
        self.assertEqual(autopilot.exit_after_fill(bar, 6, mins, leg, True, 0, 0.1, 0, 31), ("stop", 1149.8, 33))
        # the fill's own minute: a low under the stop may be from before the order; only its close counts
        mins[31] = (1150.5, 1165.0, 1149.0, 1160.0)
        mins[33] = (1156.0, 1157.0, 1151.0, 1151.0)
        self.assertIsNone(autopilot.exit_after_fill(bar, 6, mins, leg, True, 0, 0.1, 0, 31))
        mins[31] = (1150.5, 1151.0, 1149.0, 1149.5)
        self.assertEqual(autopilot.exit_after_fill(bar, 6, mins, leg, True, 0, 0.1, 0, 31), ("stop", 1149.8, 31))
        # without the minutes, the whole bar, stop only
        self.assertEqual(autopilot.exit_after_fill(bar, 6, {}, leg, True, 0, 0.1, 0, 31)[0], "stop")

    def test_the_risk_checks_still_apply(self):
        # the pack's own limits: after INFY, the ₹1,00,000 account has no cash left for TCS, and SBIN's charges
        # are 20 % of its risk. Each block is logged once, not on every pass
        self.config()
        self.start()
        lines = self.whole_day()
        blocks = [x for x in lines if "BLOCKED" in x]
        self.assertEqual([x.split(": ")[1].split(" ")[0] for x in blocks], ["TCS.NS", "SBIN.NS"])
        self.assertIn("cash: needs", blocks[0])
        self.assertIn("charges: ", blocks[1])
        with open(self.p["state"]) as fh:
            mine, _ = journal.round_trips(json.load(fh), DAY, DAY, paper=True)
        self.assertEqual([(t["symbol"], t["net"]) for t in mine], [("INFY.NS", 121.5)])

    def test_the_index_halt_and_the_price_band_reach_the_risk_check(self):
        # the autopilot used to call trader-risk with the stock's price only, so the big-Nifty-day halt and the
        # price band never fired on paper. On 5 November Nifty 50 was +1.66 % from the 4th's close (23,960.60 to
        # 24,358.80) at 9:40, when INFY signals: a 1.5 % limit must block it, as it would an order typed by hand
        self.config(max_index_move_pct=1.5)
        self.start()
        code, out, err = self.pass_at("09:41")
        self.assertEqual(code, 0, err)
        self.assertIn("INFY.NS signal long at 1160.60 BLOCKED by trader-risk: index: Nifty 50 is +1.66% from "
                      "yesterday's close (23960.60 to 24358.80)", out)
        # and the band: INFY closed at 1128.20 on the 4th, so a 3 % band tops out at 1162.05, within 1 % of 1160.60
        self.config()
        for k in ("state", "limits-state"):          # a fresh day: this morning's stricter 1.5 % would still hold
            os.remove(self.p[k])
        self.p["bands"] = os.path.join(self.d, "bands.json")
        with open(self.p["bands"], "w") as fh:
            json.dump({"bands": {"INFY.NS": 3}}, fh)
        code, out, err = self.pass_at("09:41")
        self.assertEqual(code, 0, err)
        self.assertIn("INFY.NS signal long at 1160.60 BLOCKED by trader-risk: band: INFY.NS at 1160.60 is within 1% "
                      "of its upper price band 1162.05 (3% over the previous close 1128.20)", out)
        self.assertNotIn("index:", out)

    def test_a_halt_fraud_or_legal_headline_blocks_the_signal(self):
        # skip_on_news: the pass reads the signalled stock's headlines (only that stock's, only on a signal) and
        # trader-risk blocks the entry on a legal story from the last 24 hours. Off, the same pass buys
        news = os.path.join(self.d, "news")
        os.makedirs(news)
        with open(os.path.join(news, "gnews-INFY.NS.xml"), "w") as fh:
            fh.write('<?xml version="1.0"?><rss><channel><item><title>Infosys faces SEBI probe over disclosures - '
                     'Moneycontrol</title><link>https://example.invalid/1</link><pubDate>Thu, 05 Nov 2026 '
                     '02:30:00 GMT</pubDate><source url="https://moneycontrol.com">Moneycontrol</source></item>'
                     '</channel></rss>')
        self.p["news-offline"] = news
        self.config(skip_on_news=True)
        self.start()
        code, out, err = self.pass_at("09:41")
        self.assertEqual(code, 0, err)
        self.assertIn("INFY.NS signal long at 1160.60 BLOCKED by trader-risk: news: INFY.NS: \"Infosys faces SEBI "
                      "probe over disclosures\" (Moneycontrol, 8:00 IST, legal)", out)
        self.config()
        for k in ("state", "limits-state"):          # a fresh day: this morning's switch would still hold
            os.remove(self.p[k])
        code, out, err = self.pass_at("09:41")
        self.assertEqual(code, 0, err)
        self.assertIn("BUY 41 INFY.NS at 1160.60", out)
        self.assertNotIn("news:", out)

    def test_paper_fills_pay_the_shadow_slippage(self):
        # a test frozen with realistic fills (3 bp): every paper market fill pays the 3 bp the shadow charges, so
        # paper can never look better than the shadow that gates live trading. The same day with close fills (0 bp)
        # is the control: same trades, and each realistic one is worse by about 3 bp in and out
        self.config(budget=1000000, max_same_side_risk_inr=0, max_entries_per_sector=0, max_charges_pct_of_risk=0,
                    max_daily_loss_inr=0)
        nets = {}
        for fills in ("close", "realistic"):
            for k in ("state", "portfolio", "preflight", "limits-state"):
                if os.path.exists(self.p[k]):
                    os.remove(self.p[k])
            quiet(forward.main, ["start", "--replace", "--fills", fills, "--slippage-bp", "3", "--rule",
                                 "orb15 long tight 2R none", "--expect-r", "0.05", "--expect-low", "-0.1",
                                 "--file", self.p["forward"], "--today", DAY])
            self.whole_day()
            with open(self.p["state"]) as fh:
                st = json.load(fh)
            legs = {l["symbol"]: l for l in st["paper_legs"]}
            mine, _ = journal.round_trips(st, DAY, DAY, paper=True)
            nets[fills] = ({t["symbol"]: t["net"] for t in mine}, legs)
        close, real = nets["close"], nets["realistic"]
        self.assertEqual(sorted(close[0]), sorted(real[0]))
        self.assertEqual(len(real[0]), 3)
        for sym, leg in real[1].items():
            self.assertEqual(leg["slip_bp"], 3.0)
            c_leg = close[1][sym]
            self.assertAlmostEqual(leg["entry"] / c_leg["entry"] - 1, 3e-4, delta=1e-4)     # in 3 bp worse
            self.assertLess(leg["exit"], c_leg["exit"])                                    # out worse (long)
            self.assertLess(real[0][sym], close[0][sym])

    def test_a_stop_fills_as_the_shadow_fills_it(self):
        # the paper exit and the shadow's exit (replay.exit_on) are one rule: a stop at the stop or the open it gapped
        # through, less bp and a tick; a target only when traded a tick through
        for long in (True, False):
            leg = {"stop": 990.0, "target": 1020.0} if long else {"stop": 1010.0, "target": 980.0}
            for bar in ((1000, 1005, 989, 995, 1), (985, 990, 980, 984, 1), (1000, 1021, 999, 1018, 1),
                        (1000, 1020, 999, 1018, 1), (1000, 1011, 995, 1005, 1), (1015, 1016, 1001, 1003, 1),
                        (1000, 1001, 979, 982, 1), (1000, 1004, 996, 1001, 1)):
                for bp in (0.0, 3.0):
                    got = autopilot.exit_in(bar, 10, {}, leg, long, 1, 0.05, bp)
                    want = replay.exit_on(bar, dict(leg, slip_bp=bp, through=1), long, 1, 0.05)
                    self.assertEqual(got[:2] if got else None, want, (long, bar, bp))

    def test_a_short_rule_needs_allow_short(self):
        self.config()
        self.start("orb15 short tight 2R none")
        lines = self.whole_day()
        self.assertTrue(lines and all("short: selling more" in x for x in lines if "BLOCKED" in x), lines)

    def test_positions_closed_in_the_same_pass_are_closed_once(self):
        # three shorts open at an 11:00 flat-by all close in the 11:01 pass. Each close re-reads the broker log;
        # the legs after the first used to be the copies from before that, so their close was never saved: the
        # next passes bought them back again, and the paper portfolio was left long 81 HDFCBANK and 150 SBIN
        self.config(budget=1000000, max_same_side_risk_inr=0, max_entries_per_sector=0, max_charges_pct_of_risk=0,
                    max_daily_loss_inr=0, allow_short=True, flat_by="11:00")
        self.start("orb15 short tight 2R none")
        for m in range(9 * 60 + 21, 11 * 60 + 2, 5):
            self.assertEqual(self.pass_at("%02d:%02d" % divmod(m, 60))[0], 0)
        with open(self.p["state"]) as fh:
            st = json.load(fh)
        self.assertEqual(sorted((l["symbol"], l["status"]) for l in st["paper_legs"]),
                         [("HDFCBANK.NS", "filled"), ("RELIANCE.NS", "filled"), ("SBIN.NS", "filled")])
        for m in (11 * 60 + 6, 11 * 60 + 11, 11 * 60 + 16):
            code, out, err = self.pass_at("%02d:%02d" % divmod(m, 60))
            self.assertEqual(code, 0, err)
            self.assertNotIn("flat-by", out)
        with open(self.p["state"]) as fh:
            buys = [o["symbol"] for o in json.load(fh)["orders"] if o.get("status") == "filled" and o["side"] == "buy"]
        self.assertEqual(sorted(buys), ["HDFCBANK.NS", "RELIANCE.NS", "SBIN.NS"])
        with open(self.p["portfolio"]) as fh:
            self.assertEqual(json.load(fh)["positions"], [])

    def test_the_off_switch(self):
        # "paper_autopilot": false: every pass does nothing, the shadow replay alone judges the rule, and the daily
        # report says so instead of "did NOT run today"
        self.config(paper_autopilot=False)
        self.start()
        code, out, err = self.pass_at("09:45")
        self.assertEqual(code, 0, err)
        self.assertIn("the paper autopilot is off", out)
        self.assertFalse(os.path.exists(self.p["state"]))
        daily = load("trader-broker", "daily")
        self.assertIn("Autopilot: off", daily.autopilot_part({"date": "2026-11-04"}, DAY, off=True))
        self.assertIn("did NOT run today", daily.autopilot_part({"date": "2026-11-04"}, DAY))
        doctor = load("core", "doctor")
        self.assertIn("paper_autopilot", doctor.known_keys())

    def test_paper_only(self):
        self.config(paper=False)
        self.start()
        code, _, err = self.pass_at("10:00")
        self.assertEqual(code, 1)
        self.assertIn("The autopilot trades paper only", err)

    def test_closed_days_and_hours(self):
        self.config()
        self.start()
        self.assertEqual(self.pass_at("10:00", day="2026-11-10")[1],
                         "2026-11-10: no session today (NSE holiday: Diwali Balipratipada).\n")
        self.assertIn("has not closed a bar yet", self.pass_at("09:17")[1])
        self.assertEqual(autopilot.closed_bars(autopilot.check.to_ist(autopilot.check.parse_now("2026-11-05 09:40"))), 5)

    def test_a_missed_signal_is_not_chased(self):
        # the first pass at 10:30: INFY's 9:40 signal is ten bars old by then, so it is let go
        self.config(budget=1000000, max_same_side_risk_inr=0, max_entries_per_sector=0, max_charges_pct_of_risk=0)
        self.start()
        code, out, _ = self.pass_at("10:30")
        self.assertNotIn("INFY.NS", out)


class Hardening(unittest.TestCase):
    """The fixes for a machine running unattended: unfinished bars, live-price fills, one pass at a time, and a
    heartbeat the reports read."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.wl = os.path.join(self.d, "infy.txt")
        with open(self.wl, "w") as fh:
            fh.write("INFY.NS\n")
        self.p = {k: os.path.join(self.d, k + ".json") for k in ("forward", "state", "portfolio", "config",
                                                                 "sectors", "events", "surveillance", "preflight",
                                                                 "limits-state", "heartbeat")}
        self.p["lock"] = os.path.join(self.d, "autopilot.lock")
        with open(self.p["surveillance"], "w") as fh:
            json.dump({"symbols": {}, "updated": DAY}, fh)
        with open(self.p["config"], "w") as fh:
            json.dump({"budget": 1000000, "max_charges_pct_of_risk": 0}, fh)
        quiet(forward.main, ["start", "--fills", "close", "--rule", "orb15 long tight 2R none", "--expect-r", "0.05", "--expect-low",
                             "-0.1", "--file", self.p["forward"], "--today", DAY])

    def tearDown(self):
        shutil.rmtree(self.d)

    def pass_at(self, hhmm, offline=EDGE):
        args = ["run", "--once", "--now", "%s %s" % (DAY, hhmm), "--offline", offline, "--watchlist", self.wl]
        for k, v in self.p.items():
            args += ["--" + k, v]
        return quiet(autopilot.main, args)

    def test_a_bar_yahoo_has_not_finished_does_not_count(self):
        text = autopilot.edge.read_offline(EDGE, "INFY.NS")
        doc = json.loads(text)
        now = autopilot.check.parse_now("2026-11-05 09:40:30")
        n_clock = autopilot.closed_bars(autopilot.check.to_ist(now))
        self.assertEqual(n_clock, 5)                                       # 9:15 to 9:35 bars, closed by 9:40
        self.assertEqual(autopilot.settled(text, now, n_clock, DAY), 5)    # the saved chart runs to 9 November
        # Yahoo's last trade at 9:39:30: the 9:35 bar (closing 9:40) is still being filled in
        doc["chart"]["result"][0]["meta"]["regularMarketTime"] = 1793851770     # 9:15 IST is 1793850300
        self.assertEqual(autopilot.settled(json.dumps(doc), now, n_clock, DAY), 4)
        # no data time at all: a minute's grace after the close
        del doc["chart"]["result"][0]["meta"]["regularMarketTime"]
        self.assertEqual(autopilot.settled(json.dumps(doc), autopilot.check.parse_now("2026-11-05 09:40:30"),
                                           n_clock, DAY), 4)
        self.assertEqual(autopilot.settled(json.dumps(doc), autopilot.check.parse_now("2026-11-05 09:41:00"),
                                           n_clock, DAY), 5)

    def test_a_late_pass_fills_at_the_price_then(self):
        # the first pass at 9:45: the 9:40 signal is still fresh, but the price has moved from 1160.50 to the
        # 9:40 bar's close 1164.00: filled there a tick worse, 1164.10, and sized again to the same max loss:
        # risk 14.30 a share, 32 x 14.30 = 457.60 + 39.30 of charges = 496.90 (33 would be 512.40)
        code, out, err = self.pass_at("09:45")
        self.assertEqual(code, 0, err)
        self.assertIn("BUY 32 INFY.NS at 1164.10, stop 1149.80, target 1182.20 (paper, autopilot; signal 1160.60, "
                      "the price had moved on)", out)
        with open(self.p["state"]) as fh:
            leg = json.load(fh)["paper_legs"][0]
        self.assertEqual((leg["signal"], leg["entry"], leg["slippage"]), (1160.6, 1164.1, 3.5))

    def test_an_entry_is_one_ledger_transaction(self):
        # under the real names, the order, the leg, the portfolio's fill and the log's fill record are one
        # transaction: a pass killed part-way through is rolled back whole (tests/test_ledger.py kills one)
        os.makedirs(os.path.join(self.d, "state"))
        self.p["state"] = os.path.join(self.d, "state", "broker.json")
        self.p["portfolio"] = os.path.join(self.d, "portfolio.json")
        code, out, err = self.pass_at("09:45")
        self.assertEqual(code, 0, err)
        self.assertIn("BUY 32 INFY.NS", out)
        with load("trader-broker", "ledger").Ledger(os.path.join(self.d, "state")) as lg:
            writes = [h for h in lg.history() if h["why"] == "write"]
            v = lg.verify()
        fill = [h for h in writes if h["txn"] is not None]
        self.assertEqual({h["file"] for h in fill}, {"broker.json", "../portfolio.json"})
        self.assertEqual(len({h["txn"] for h in fill}), 1)
        self.assertTrue(v["ok"], v)
        self.assertEqual(v["warnings"], [])

    def test_a_position_the_first_read_missed_gets_its_minutes(self):
        # _settle reads the log again under the lock: a position opened since the first read is managed with
        # its 1-minute bars, fetched then
        state = {"paper_legs": [{"symbol": "TCS.NS", "auto": True, "status": "open"}], "orders": []}
        with open(self.p["state"], "w") as fh:
            json.dump(state, fh)
        got = []
        real = autopilot._fetch_minutes
        autopilot._fetch_minutes = lambda a, st, today, only=None: got.append(only) or {"TCS.NS": {"x": 1}}
        try:
            p = autopilot._Pass(a=argparse.Namespace(state=self.p["state"]), today=DAY, cfg={}, rates=None,
                                c={"slippage_bp": 3, "dates": {DAY}, "expiry": set()}, mins={}, mins_for=set())
            autopilot._settle(p)
        finally:
            autopilot._fetch_minutes = real
        self.assertEqual(got, [{"TCS.NS"}])
        self.assertEqual(p.mins, {"TCS.NS": {"x": 1}})
        self.assertEqual((p.c["slippage_bp"], p.c["dates"], p.c["expiry"]), (3, {DAY}, set()))
        self.assertEqual(p.legs, state["paper_legs"])

    def test_one_pass_at_a_time(self):
        import fcntl
        with open(self.p["lock"], "a+") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            code, out, _ = self.pass_at("09:45")
        self.assertEqual(code, 0)
        self.assertIn("another autopilot pass is still running: this one is skipped", out)
        self.assertFalse(os.path.exists(self.p["state"]))                  # it touched nothing
        self.assertIn("BUY", self.pass_at("09:45")[1])                       # free again

    def test_the_broker_log_lock(self):
        import fcntl
        import threading
        lock = os.path.join(self.d, "broker.lock")
        # a pass that cannot get the broker log gives up cleanly and touches nothing; so does a ticket.py writer
        old = autopilot.STATE_WAIT
        autopilot.STATE_WAIT = 0.3
        try:
            with open(lock, "a+") as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                code, _, err = self.pass_at("09:45")
                self.assertEqual(code, 1)
                self.assertIn("the broker log is busy", err)
                self.assertFalse(os.path.exists(self.p["state"]))
                with self.assertRaises(ticket.TicketError):
                    with ticket.state_lock(self.p["state"], wait=0.3):
                        pass
        finally:
            autopilot.STATE_WAIT = old
        # re-entrant in one thread: the autopilot calls ticket's writers while it holds the lock
        with ticket.state_lock(self.p["state"]):
            with ticket.state_lock(self.p["state"]):
                pass
        # the lost update this prevents: a fill recorded by hand while a pass runs. The pass fetches its charts
        # without the lock (so the guardian logging a live fill never waits a minute on it), then reads the log
        # again under the lock: the hand fill, written while the charts came in, is kept
        tk = autopilot.ticket
        free = []
        real = autopilot._market

        def market(p):
            real(p)
            got = []

            def other():                     # another process's view: the lock is free while the charts load
                try:
                    with tk.state_lock(self.p["state"], wait=0.5):
                        got.append(True)
                except tk.TicketError:
                    got.append(False)
            t = threading.Thread(target=other)
            t.start()
            t.join(10)
            free.extend(got)
            with tk.state_lock(self.p["state"], wait=5):
                tk.log_fill(self.p["state"], tk.parse_now("%s 09:45" % DAY), DAY, "TCS.NS", "buy", 1, 3000.0)
        autopilot._market = market
        try:
            code, out, err = self.pass_at("09:45")
        finally:
            autopilot._market = real
        self.assertEqual(code, 0, err)
        self.assertEqual(free, [True])
        with open(self.p["state"]) as fh:
            orders = json.load(fh)["orders"]
        self.assertIn("BUY 32 INFY.NS", " | ".join(r.get("plain", "") for r in orders))
        self.assertIn("BUY 1 TCS.NS at 3000.00", [r.get("plain") for r in orders])

    def test_the_heartbeat(self):
        self.pass_at("09:40")
        self.pass_at("09:45")
        with open(self.p["heartbeat"]) as fh:
            hb = json.load(fh)
        self.assertEqual((hb["date"], hb["passes"], hb["last_pass"], hb["errors"]), (DAY, 2, "09:45", []))
        with open(self.p["config"], "w") as fh:
            json.dump({"budget": 1000000, "paper": False}, fh)
        self.assertEqual(self.pass_at("09:50")[0], 1)
        with open(self.p["heartbeat"]) as fh:
            hb = json.load(fh)
        self.assertEqual((hb["passes"], hb["last_ok"], hb["errors"][0]["at"]), (3, "09:45", "09:50"))
        self.assertIn("paper only", hb["errors"][0]["error"])

    def test_the_reports_read_the_heartbeat(self):
        daily = load("trader-broker", "daily")
        stopped = daily.autopilot_part({"date": DAY, "passes": 20, "last_pass": "11:05", "errors": [
            {"at": "11:05", "error": "Yahoo did not answer"}]}, DAY)
        self.assertIn("Autopilot: 20 passes, the last at 11:05, 1 failed (the last at 11:05: Yahoo did not answer).",
                      stopped)
        self.assertIn("It stopped before the 15:10 flat-by", stopped)
        self.assertIn("did NOT run today", daily.autopilot_part({"date": "2026-11-04", "passes": 70}, DAY))
        self.assertIsNone(daily.autopilot_part(None, DAY))
        pf = load("trader-broker", "preflight")
        doc = pf.run_checks(autopilot.check.parse_now("2026-11-06 09:00"), {"budget": 100000}, None, None, None,
                            None, {"symbols": {}, "updated": "2026-11-06"}, autopilot.edge.read_offline(EDGE, "^NSEI"),
                            self.d, {"date": DAY, "passes": 20, "last_pass": "11:05", "errors": []})
        self.assertTrue(any("the autopilot's last pass on 2026-11-05 was at 11:05, before the 15:10 flat-by" in x
                            for x in doc["notes"]))


class Gaps(unittest.TestCase):
    """Bad prints, a stock whose data stops coming, and the daily report keeping the paper verdict."""
    setUp, tearDown, pass_at = Hardening.setUp, Hardening.tearDown, Hardening.pass_at

    def test_bad_prints(self):
        b = {0: (100.0, 100.5, 99.5, 100.0, 9), 1: (100.0, 100.2, 99.8, 100.1, 9), 2: (100.1, 100.1, 50.0, 52.0, 9),
             3: (100.2, 100.4, 100.0, 100.3, 9)}
        clean, n, bad = autopilot.clean_bars(b, 4)
        self.assertEqual((bad, clean[2], n), ([2], (100.1, 100.1, 100.1, 100.1, 0), 4))   # 50 then back to 100
        # the same jump on the last finished bar waits for the next one
        clean, n, bad = autopilot.clean_bars({k: b[k] for k in (0, 1, 2)}, 3)
        self.assertEqual((bad, n), ([], 2))
        # a real move stays: the next bar holds the new level
        real = dict(b)
        real[3] = (52.0, 53.0, 51.5, 52.5, 9)
        self.assertEqual(autopilot.clean_bars(real, 4)[2], [])

    def test_a_held_stock_with_no_data(self):
        self.assertIn("BUY", self.pass_at("09:41")[1])                    # INFY bought on the 9:35 bar
        blind = os.path.join(self.d, "blind")
        os.makedirs(blind)
        for f in os.listdir(EDGE):
            if not f.startswith("INFY"):
                shutil.copy(os.path.join(EDGE, f), blind)
        out = self.pass_at("09:46", offline=blind)[1] + self.pass_at("09:51", offline=blind)[1]
        self.assertIn("WARNING 2026-11-05 09:46: no data for INFY.NS: the open position was NOT checked this pass "
                      "(1 in a row)", out)
        self.assertIn("(2 in a row)", out)
        with open(self.p["heartbeat"]) as fh:
            hb = json.load(fh)
        self.assertEqual(len(hb["errors"]), 2)
        self.assertNotEqual(hb.get("last_ok"), "09:51")
        # past the flat-by with still no data: closed at the last price seen, a tick worse, and flagged
        out = self.pass_at("15:16", offline=blind)[1]
        self.assertIn("flat-by, no data: closed at the last price seen", out)
        with open(self.p["state"]) as fh:
            legs = json.load(fh)["paper_legs"]
        self.assertEqual(legs[0]["status"], "filled")

    def test_the_daily_report_keeps_the_paper_verdict(self):
        for t in ("09:41", "15:11"):
            self.pass_at(t)
        daily = load("trader-broker", "daily")
        code, out, err = quiet(daily.main, ["--date", DAY, "--offline", EDGE, "--watchlist", self.wl, "--forward",
                                            self.p["forward"], "--state", self.p["state"], "--config", self.p["config"],
                                            "--heartbeat", self.p["heartbeat"], "--out", os.path.join(self.d, "d.md"),
                                            "--sip", os.path.join(self.d, "none"), "--events", os.path.join(self.d, "none"),
                                            "--surveillance", self.p["surveillance"]])
        self.assertEqual(code, 0, err)
        self.assertIn("- Paper trades since the start (the autopilot's and yours): 1, average", out)
        with open(self.p["forward"]) as fh:
            v = json.load(fh)["verdicts"]
        self.assertEqual((v["paper"]["date"], v["paper"]["trades"]), (DAY, 1))
        self.assertIn("shadow", v)


class Accuracy(unittest.TestCase):
    """Paper fills as a broker would make them: 1-minute order of events, targets that trade through, gaps,
    and no entries on stale data."""
    LEG = {"stop": 99.0, "target": 102.0}

    def test_the_minute_that_came_first_decides(self):
        bar5 = (100.0, 102.5, 98.5, 100.0, 9)                     # touched both: the 5-minute bar cannot say
        target_first = {10: (100.0, 101.0, 99.8, 100.9), 11: (100.9, 102.2, 100.8, 102.1),
                        12: (102.1, 102.1, 98.5, 99.0), 13: (99.0, 99.5, 98.9, 99.2), 14: (99.2, 100.0, 99.1, 100.0)}
        self.assertEqual(autopilot.exit_in(bar5, 2, target_first, self.LEG, True, 1, 0.05), ("target", 102.0, 11))
        stop_first = dict(target_first)
        stop_first[11] = (100.9, 101.0, 98.9, 99.1)
        self.assertEqual(autopilot.exit_in(bar5, 2, stop_first, self.LEG, True, 1, 0.05), ("stop", 98.95, 11))
        # without 1-minute bars: the stop, the cautious call
        self.assertEqual(autopilot.exit_in(bar5, 2, {}, self.LEG, True, 1, 0.05), ("stop", 98.95, None))

    def test_a_target_has_to_trade_through(self):
        touch = (100.0, 102.0, 99.5, 101.5, 9)                     # reached 102.00, never 102.05
        self.assertIsNone(autopilot.exit_in(touch, 0, {}, self.LEG, True, 1, 0.05))
        through = (100.0, 102.05, 99.5, 101.5, 9)
        self.assertEqual(autopilot.exit_in(through, 0, {}, self.LEG, True, 1, 0.05), ("target", 102.0, None))
        # a short's target is under it: 98.00, through at 97.95
        short = {"stop": 101.0, "target": 98.0}
        self.assertIsNone(autopilot.exit_in((100.0, 100.5, 98.0, 98.5, 9), 0, {}, short, False, 1, 0.05))
        self.assertEqual(autopilot.exit_in((100.0, 100.5, 97.95, 98.5, 9), 0, {}, short, False, 1, 0.05)[0], "target")

    def test_a_gap_through_the_stop_fills_at_the_minutes_open(self):
        bar5 = (99.5, 99.8, 97.0, 97.5, 9)
        mins = {0: (100.0, 100.1, 99.6, 99.7), 1: (98.0, 98.2, 97.0, 97.4), 2: (97.4, 97.8, 97.2, 97.5),
                3: (97.5, 97.6, 97.3, 97.4), 4: (97.4, 97.6, 97.4, 97.5)}
        # the 9:15 minute stays over 99, the 9:16 minute opens at 98.00: filled there, a tick worse
        self.assertEqual(autopilot.exit_in(bar5, 0, mins, self.LEG, True, 1, 0.05), ("stop", 97.95, 1))

    def test_minutes_of_reads_a_one_minute_chart(self):
        ts = [1793850300 + 60 * k for k in range(3)]                # 9:15, 9:16, 9:17 IST on 5 November
        q = {"open": [1, 2, 3], "high": [1, 2, 3], "low": [1, 2, 3], "close": [1, 2, 3]}
        text = json.dumps({"chart": {"result": [{"meta": {}, "timestamp": ts, "indicators": {"quote": [q]}}]}})
        self.assertEqual(autopilot.minutes_of(text, DAY), {0: (1, 1, 1, 1), 1: (2, 2, 2, 2), 2: (3, 3, 3, 3)})

    def test_no_entries_on_stale_data(self):
        d = tempfile.mkdtemp()
        try:
            wl = os.path.join(d, "infy.txt")
            with open(wl, "w") as fh:
                fh.write("INFY.NS\n")
            p = {k: os.path.join(d, k + ".json") for k in ("forward", "state", "portfolio", "config", "sectors",
                                                           "events", "surveillance", "preflight", "limits-state",
                                                           "heartbeat")}
            with open(p["config"], "w") as fh:
                json.dump({"budget": 1000000, "max_charges_pct_of_risk": 0}, fh)
            with open(p["surveillance"], "w") as fh:
                json.dump({"symbols": {}, "updated": DAY}, fh)
            quiet(forward.main, ["start", "--fills", "close", "--rule", "orb15 long tight 2R none", "--expect-r", "0.05", "--file",
                                 p["forward"], "--today", DAY])

            def stale(sym, rng="60d", interval="5m"):
                doc = json.loads(autopilot.edge.read_offline(EDGE, sym))
                doc["chart"]["result"][0]["meta"]["regularMarketTime"] = 1793850300 + 15 * 60   # 9:30, 11 min old
                return json.dumps(doc)
            real_fetch, real_sleep = autopilot.edge.fetch, autopilot.edge._sleep
            autopilot.edge.fetch, autopilot.edge._sleep = stale, (lambda s: None)
            try:
                args = ["run", "--once", "--now", "2026-11-05 09:41", "--watchlist", wl,
                        "--lock", os.path.join(d, "lock")]
                for k, v in p.items():
                    args += ["--" + k, v]
                code, out, err = quiet(autopilot.main, args)
            finally:
                autopilot.edge.fetch, autopilot.edge._sleep = real_fetch, real_sleep
            self.assertEqual(code, 0, err)
            self.assertIn("WARNING 2026-11-05 09:41: Yahoo's prices are stale for INFY.NS (11 min)", out)
            self.assertNotIn("BUY", out)
        finally:
            shutil.rmtree(d)


class Reporting(unittest.TestCase):
    """The late 9:45 fill (1164.10 against the 1160.60 signal, 32 shares) in the journal and the daily report."""
    setUp, tearDown, pass_at = Hardening.setUp, Hardening.tearDown, Hardening.pass_at

    def test_slippage_and_the_execution_gap(self):
        self.pass_at("09:45")
        self.pass_at("15:11")
        with open(self.p["state"]) as fh:
            st = json.load(fh)
        trades, _ = journal.round_trips(st, DAY, DAY, paper=True)
        # 3.50 a share worse than the signal; the risk at the signal was 1160.60 - 1149.80 = 10.80: 0.324 R;
        # 32 shares x 3.50 = 112; 3.50 / 1160.60 = 30.16 bp
        self.assertEqual(journal.entry_slippage(st, trades), {"trades": 1, "per_share": 3.5, "R": 0.324, "rupees": 112.0,
                                                             "bp": 30.16})
        code, out, _ = quiet(ticket.main, ["journal", "--paper", "--state", self.p["state"], "--config", self.p["config"]])
        self.assertIn("Entry slippage (the autopilot's fills against their signals): +3.50 a share, +30.2 bp, +0.324 R "
                      "a trade on average, ₹112 over 1 trade.", out)
        daily = load("trader-broker", "daily")
        code, out, err = quiet(daily.main, ["--date", DAY, "--offline", EDGE, "--watchlist", self.wl, "--forward",
                                            self.p["forward"], "--state", self.p["state"], "--config", self.p["config"],
                                            "--heartbeat", self.p["heartbeat"], "--out", os.path.join(self.d, "d.md"),
                                            "--sip", os.path.join(self.d, "none"), "--events",
                                            os.path.join(self.d, "none"), "--surveillance", self.p["surveillance"]])
        self.assertEqual(code, 0, err)
        self.assertIn("- Entry slippage: +3.50 a share, +30.2 bp, +0.324 R a trade on average (₹112 over 1 trades)", out)
        self.assertIn("do not feed it back into a backtest as the slippage (and it rests on under 30 trades).", out)
        # the shadow took the same INFY trade at 1160.60: the paper one, five minutes later, gave some of it back
        self.assertIn("- Execution gap: paper ", out)
        self.assertIn("on the 1 trades both took", out)


class DataLag(unittest.TestCase):
    def test_the_heartbeat_keeps_the_lag_and_the_report_says_it(self):
        import datetime as _dt
        import tempfile as _tf
        ap, daily = load("trader-broker", "autopilot"), load("trader-broker", "daily")
        d = _tf.mkdtemp()
        p = os.path.join(d, "hb.json")
        t = _dt.datetime(2026, 11, 11, 4, 0)                                   # 9:30 IST
        ap.heartbeat(p, t, None, [], {"median": 40, "worst": 70, "symbols": 51})
        ap.heartbeat(p, t + _dt.timedelta(minutes=5), None, [], {"median": 200, "worst": 260, "symbols": 51})
        ap.heartbeat(p, t + _dt.timedelta(minutes=10), None, [], {"median": 50, "worst": 90, "symbols": 51})
        with open(p) as fh:
            hb = json.load(fh)
        self.assertEqual(hb["lag"], [["09:30", 40, 70], ["09:35", 200, 260], ["09:40", 50, 90]])
        line = daily.autopilot_part(hb, "2026-11-11")
        self.assertIn("Yahoo's data lag: 50 s typical over 3 passes, 260 s at worst; 1 pass over the 3-minute limit "
                      "(no entries then).", line)
        shutil.rmtree(d)


if __name__ == "__main__":
    unittest.main()
