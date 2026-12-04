"""trader-timemachine's research.py: a vendor's 1-minute CSV rolled up to the 5-minute grid, fills a minute
after the signal, point-in-time membership, walk-forward folds, the selection test and the holdout. Real
5-minute bars of five Nifty 50 stocks (the edge fixtures, to 6 November 2026), and 1-minute files built from them."""

import datetime
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, FIX
researchdata = load("trader-timemachine", "researchdata")

rs = load("trader-timemachine", "research")
edge = load("trader-timemachine", "edge")
replay = load("trader-timemachine", "replay")
EDGE = os.path.join(FIX, "trader-timemachine", "edge")
FIVE = ("INFY.NS", "TCS.NS", "HDFCBANK.NS", "RELIANCE.NS", "SBIN.NS")
HYPS = [{"name": "orb30 short wide", "rule": "orb30 short wide 2R low_cost", "why": "test"},
        {"name": "orb30 long wide", "rule": "orb30 long wide 2R low_cost", "why": "test"}]


def minute_csv(sym):
    """A 1-minute CSV whose roll-up is exactly the fixture's 5-minute bars: (o, h, min(o,c), o), (o, max(o,c), l, c),
    then three minutes at the close; the volume in the first minute. Times in India time, no offset."""
    days = edge.sessions_of(edge.read_offline(EDGE, sym), sym)
    out = ["datetime,open,high,low,close,volume"]
    for d in sorted(days):
        for slot, (o, h, l, c, v) in sorted(days[d].items()):
            start = datetime.datetime.fromisoformat(d) + datetime.timedelta(minutes=edge.OPEN_MIN + 5 * slot)
            mins = [(o, h, min(o, c), o, v), (o, max(o, c), l, c, 0)] + [(c, c, c, c, 0)] * 3
            for i, (a, b, x, y, vol) in enumerate(mins):
                out.append("%s,%.2f,%.2f,%.2f,%.2f,%d" % ((start + datetime.timedelta(minutes=i)).strftime(
                    "%Y-%m-%d %H:%M:%S"), a, b, x, y, vol))
    return "\n".join(out) + "\n", days


def quiet(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = rs.main(argv)
    return code, out.getvalue(), err.getvalue()


class Data(unittest.TestCase):
    def test_times(self):
        self.assertEqual(researchdata.parse_time("2026-11-06 09:15:00"), researchdata.parse_time("2026-11-06T03:45:00Z"))
        self.assertEqual(researchdata.parse_time("2026-11-06 09:15:00+05:30"), researchdata.parse_time("1793936700"))
        self.assertEqual(researchdata.parse_time("1793936700000"), 1793936700)                      # milliseconds
        self.assertEqual(researchdata.parse_time("06-11-2026 09:15"), researchdata.parse_time("2026-11-06 09:15"))
        with self.assertRaises(rs.ResearchError):
            researchdata.parse_time("yesterday")

    def test_a_vendor_s_1_minute_file_rolls_up_to_the_same_5_minute_bars(self):
        text, days = minute_csv("INFY.NS")
        d = tempfile.mkdtemp()
        try:
            with open(os.path.join(d, "INFY.NS.csv"), "w") as fh:
                fh.write(text)
            charts, minutes, kind = rs.load_folder(d)
            self.assertEqual(kind, "1m")
            got = edge.sessions_of(charts["INFY.NS"], "INFY.NS")
            self.assertEqual(got, days)
            day = sorted(days)[-1]
            # the minute opens are kept for the fills: 9:21 is the second minute of the 9:20 bar, its open
            self.assertEqual(minutes["INFY.NS"][day][9 * 60 + 21], days[day][1][0])
        finally:
            shutil.rmtree(d)

    def test_a_file_out_of_time_order_loads_the_same(self):
        text, days = minute_csv("INFY.NS")
        head, *rows = text.strip().split("\n")
        d = tempfile.mkdtemp()
        try:
            for name, body in (("INFY.NS.csv", text), ("TCS.NS.csv", "\n".join([head] + rows[::-1]) + "\n")):
                with open(os.path.join(d, name), "w") as fh:
                    fh.write(body)
            charts, minutes, kind = rs.load_folder(d)
            self.assertEqual(kind, "1m")
            self.assertEqual(edge.sessions_of(charts["TCS.NS"], "TCS.NS"), edge.sessions_of(charts["INFY.NS"],
                                                                                          "INFY.NS"))
            self.assertEqual({k: v.items() for k, v in minutes["TCS.NS"].items()},
                             {k: v.items() for k, v in minutes["INFY.NS"].items()})
            charts, _, _ = rs.load_folder(d, ["TCS.NS"])                   # a file not asked for is not read
            self.assertEqual(sorted(charts), ["TCS.NS"])
        finally:
            shutil.rmtree(d)

    def test_minute_opens_read_like_a_dict(self):
        m = researchdata.MinuteOpens()
        self.assertFalse(m)
        m[9 * 60 + 15], m[15 * 60 + 29] = 100.5, 101.25
        self.assertTrue(m)
        self.assertEqual((m[9 * 60 + 15], m.get(15 * 60 + 29), len(m)), (100.5, 101.25, 2))
        self.assertIsNone(m.get(9 * 60 + 16))                       # no trade that minute
        self.assertEqual(m.get(9 * 60 + 16, 0.0), 0.0)
        self.assertNotIn(9 * 60 + 16, m)
        self.assertIsNone(m.get(9 * 60 + 14))                       # outside the session
        self.assertIsNone(m.get(15 * 60 + 30))
        self.assertIsNone(m.get("555"))
        with self.assertRaises(KeyError):
            m[9 * 60 + 16]
        with self.assertRaises(KeyError):
            m[16 * 60] = 1.0
        self.assertEqual(m.items(), [(555, 100.5), (929, 101.25)])

    def test_the_header_is_checked(self):
        with self.assertRaises(rs.ResearchError):
            researchdata.read_csv("when,price\n2026-11-06 09:15,1\n", "X.NS")
        rows = researchdata.read_csv("Date,Time,Open,High,Low,Close,Volume\n2026-11-06,09:15:00,1,2,0.5,1.5,10\n", "X.NS")
        self.assertEqual(rows, [[researchdata.parse_time("2026-11-06 09:15"), 1.0, 2.0, 0.5, 1.5, 10.0]])

    def test_rules_are_checked(self):
        self.assertEqual(rs.parse_rule("orb30 short wide 2R low_cost+with_nifty")[1], "low_cost+with_nifty")
        for bad in ("orb30 short wide", "orb99 short wide 2R", "orb30 short wide 2R magic"):
            with self.assertRaises(rs.ResearchError):
                rs.parse_rule(bad)


class Fills(unittest.TestCase):
    def test_a_minute_after_the_signal(self):
        days = edge.sessions_of(edge.read_offline(EDGE, "INFY.NS"), "INFY.NS")
        cfg = {"max_loss": 500.0, "max_order": 75000.0, "slippage_ticks": 1, "max_cost_pct": 15.0,
               "first_slot": edge.hhmm_slot("09:30", "x"), "last_entry_slot": edge.hhmm_slot("14:45", "x"),
               "flat_slot": edge.hhmm_slot("15:10", "x"), "expiry": set()}
        sess = edge.prepare(days, {}, {}, dict(cfg, dates=set(days)))
        s, e0 = next((s, e) for s, e in ((s, replay.entry_at(s, "orb30", "short", "tight", 2.0, cfg)) for s in sess) if e)
        close_min = edge.OPEN_MIN + 5 * (e0["slot"] + 1)
        s = dict(s, minutes={close_min + 1: 1000.00})
        e = replay.entry_at(s, "orb30", "short", "tight", 2.0, dict(cfg, latency_min=1, slippage_bp=3.0))
        self.assertEqual(e["entry"], replay.tick_down(1000.00 * (1 - 3e-4) - s["tick"], s["tick"]))
        self.assertEqual((e["slot"], e["delayed"], e["time"]), (e0["slot"] + 1, True,
                                                                  "%d:%02d" % divmod(close_min + 1, 60)))
        # no minute bar there: no trade, rather than a made-up fill
        self.assertIsNone(replay.entry_at(dict(s, minutes={0: 1.0}), "orb30", "short", "tight", 2.0,
                                        dict(cfg, latency_min=1)))


class Burned(unittest.TestCase):
    """Sessions that picked the hypotheses, or that the forward test is judging, cannot test them."""
    CFG = {"fold_sessions": 15, "bootstrap": 50}

    @classmethod
    def setUpClass(cls):
        cls.charts, cls.minutes, _ = rs.load_folder(EDGE)

    def test_the_shipped_list(self):
        # edge.py's grid ran on 13 August to 6 November 2026 and picked the hypotheses; the forward test frozen on
        # 10 November judges the frozen rule from then on
        w = rs.read_burned(rs.BURNED)
        self.assertEqual([(f, t) for f, t, _ in w], [("2026-08-13", "2026-11-06"), ("2026-11-07", None)])
        self.assertTrue(rs.burned_on(w, "2026-08-13") and rs.burned_on(w, "2027-03-01"))
        self.assertIsNone(rs.burned_on(w, "2026-08-12"))

    def test_burned_sessions_are_left_out(self):
        full = rs.run_research(self.charts, self.minutes, HYPS, self.CFG)
        doc = rs.run_research(self.charts, self.minutes, HYPS, self.CFG, burned=[("2026-10-01", None, "test")])
        self.assertLess(doc["to"], "2026-10-01")
        self.assertEqual(doc["sessions"] + doc["burned"]["sessions"], full["sessions"])
        self.assertFalse(doc["burned"]["included"])
        self.assertIn("Burned sessions (burned.json): %d left out: 2026-10-01 to now: test." % doc["burned"]["sessions"],
                      "\n".join(rs.report(doc)))
        with self.assertRaises(rs.ResearchError) as e:
            rs.run_research(self.charts, self.minutes, HYPS, self.CFG, burned=rs.read_burned(rs.BURNED))
        self.assertIn("after leaving out 58 burned ones", str(e.exception))

    def test_a_planted_edge_cannot_pass_on_burned_sessions(self):
        # the power test's planted edge passes on fresh made-up data; the same sessions marked burned and put
        # back with include_burned are in-sample, and nothing passes
        charts = rs.synthetic(3, 130, 2.0, seed=1)
        cfg = {"fold_sessions": 40, "bootstrap": 100}
        fresh = rs.run_research(charts, {}, rs.POWER_HYPOTHESES[:1], cfg)
        self.assertTrue(fresh["rows"][0]["passed"])
        doc = rs.run_research(charts, {}, rs.POWER_HYPOTHESES[:1], cfg, burned=[("2023-01-01", None, "seen")],
                              include_burned=True)
        self.assertFalse(doc["rows"][0]["passed"])
        self.assertFalse(doc["rows"][0]["checks"]["fresh_data"])
        self.assertTrue(doc["burned"]["included"])
        self.assertTrue(doc["verdict"].startswith("IN-SAMPLE"))

    def test_the_command_and_the_plan(self):
        code, _, err = quiet(["run", "--data", EDGE, "--bootstrap", "30"])
        self.assertEqual(code, 1)
        self.assertIn("burned", err)
        code, out, err = quiet(["run", "--data", EDGE, "--bootstrap", "30", "--include-burned"])
        self.assertEqual(code, 0, err)
        self.assertIn("IN-SAMPLE", out)
        self.assertNotIn("PASSED", out)
        d = tempfile.mkdtemp()
        try:
            plan = os.path.join(d, "plan.json")
            self.assertEqual(quiet(["plan", "--file", plan])[0], 0)
            with open(plan) as fh:
                self.assertEqual(json.load(fh)["burned"][0]["from"], "2026-08-13")
        finally:
            shutil.rmtree(d)


class Walk(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.charts, cls.minutes, _ = rs.load_folder(EDGE)

    def test_folds(self):
        ds = ["d%02d" % i for i in range(53)]
        self.assertEqual([len(f) for f in rs.folds_of(ds, 15)], [15, 15, 15, 8])
        self.assertEqual([len(f) for f in rs.folds_of(ds[:47], 20)], [20, 27])             # a short tail joins

    def test_the_report_on_real_bars(self):
        doc = rs.run_research(self.charts, self.minutes, HYPS, {"fold_sessions": 15, "bootstrap": 200})
        self.assertEqual((doc["hypotheses"], doc["significance"], doc["data"]), (2, 0.025, "5-minute"))
        self.assertTrue(doc["survivorship"])
        r = doc["rows"][0]
        self.assertEqual(sum(f["trades"] for f in r["folds"]), r["all"]["trades"])
        self.assertFalse(any(x["passed"] for x in doc["rows"]))
        sel = doc["selection"]
        self.assertEqual(sum(p["trades"] for p in sel["picks"]), sel["all"]["trades"])
        self.assertTrue(all(p["fold"] >= 1 for p in sel["picks"]))                       # never the first fold
        self.assertIn("None of the 2 hypotheses passed", doc["verdict"])
        self.assertIn("No --members file", doc["verdict"])

    def test_members_and_the_holdout(self):
        d = tempfile.mkdtemp()
        try:
            m = os.path.join(d, "members.csv")
            with open(m, "w") as fh:
                fh.write("symbol,from,to\nTCS.NS,2020-01-01,\nINFY.NS,2020-01-01,2026-09-30\n")
            members = rs.read_members(m)
            doc = rs.run_research(self.charts, self.minutes, HYPS, {"fold_sessions": 15, "bootstrap": 100},
                                  members, holdout_from="2026-10-15")
            self.assertEqual(doc["symbols"], 5)
            self.assertFalse(doc["survivorship"])
            self.assertLess(doc["to"], "2026-10-15")
            self.assertEqual(doc["holdout"]["included"], False)
            # trades only where the stock was a member: none for HDFCBANK, RELIANCE or SBIN, no INFY after September
            every = rs.run_research(self.charts, self.minutes, HYPS, {"fold_sessions": 15, "bootstrap": 100},
                                    None, holdout_from="2026-10-15")
            self.assertLess(doc["rows"][0]["all"]["trades"], every["rows"][0]["all"]["trades"])
            self.assertEqual(doc["rows"][0]["baseline"]["trades"] < every["rows"][0]["baseline"]["trades"], True)
            full = rs.run_research(self.charts, self.minutes, HYPS, {"fold_sessions": 15, "bootstrap": 100},
                                   members, holdout_from="2026-10-15", final=True)
            self.assertGreater(full["to"], "2026-10-15")
            # the holdout is recorded the first time it is looked at, and the second look says so
            f = os.path.join(d, "holdout.json")
            self.assertIsNone(rs.holdout_note(f, "2026-10-15", "2026-11-14"))
            self.assertIn("already looked at on 2026-11-14", rs.holdout_note(f, "2026-10-15", "2026-11-15"))
        finally:
            shutil.rmtree(d)

    def test_membership_drops_the_sessions(self):
        self.assertTrue(rs.member_on(None, "X.NS", "2026-01-01"))
        mem = {"INFY.NS": [("2020-01-01", "2026-09-30")]}
        self.assertTrue(rs.member_on(mem, "INFY.NS", "2026-09-30"))
        self.assertFalse(rs.member_on(mem, "INFY.NS", "2026-10-01"))
        self.assertFalse(rs.member_on(mem, "TCS.NS", "2026-10-01"))

    def test_the_command(self):
        d = tempfile.mkdtemp()
        try:
            h = os.path.join(d, "h.json")
            with open(h, "w") as fh:
                json.dump(HYPS, fh)
            code, out, err = quiet(["run", "--data", EDGE, "--hypotheses", h, "--fold-sessions", "20",
                                    "--bootstrap", "100", "--write", os.path.join(d, "r.json"), "--include-burned"])
            self.assertEqual(code, 0, err)
            self.assertIn("Research: 2 hypotheses, 5 stocks", out)
            self.assertIn("The selection, walk-forward", out)
            with open(os.path.join(d, "r.json")) as fh:
                self.assertEqual(json.load(fh)["hypotheses"], 2)
            # the shipped hypotheses are a short list, each with its reason
            with open(rs.HYPOTHESES) as fh:
                shipped = json.load(fh)
            self.assertLessEqual(len(shipped), 12)
            for x in shipped:
                rs.parse_rule(x["rule"])
                self.assertGreater(len(x["why"]), 30, x["name"])
        finally:
            shutil.rmtree(d)


if __name__ == "__main__":
    unittest.main()


class Check(unittest.TestCase):
    def rows(self, day, start, n=75, step=300, px=100.0):
        t0 = researchdata.parse_time("%s 09:15" % day)
        return [[t0 + step * i, px, px + 0.5, px - 0.5, px, 10] for i in range(n)]

    def test_faults_are_found_and_refused(self):
        good = self.rows("2026-11-05", "09:15") + self.rows("2026-11-06", "09:15")
        split = self.rows("2026-11-05", "09:15", px=2000.0) + self.rows("2026-11-06", "09:15", px=1000.0)
        short = self.rows("2026-11-05", "09:15") + self.rows("2026-11-06", "09:15", n=30)
        spike = self.rows("2026-11-06", "09:15")
        spike[10] = [spike[10][0], 100.0, 120.0, 99.5, 100.0, 10]                 # one bar 20 % up, then back
        dup = self.rows("2026-11-06", "09:15")
        dup.insert(5, list(dup[4]))
        sat = self.rows("2026-11-07", "09:15")
        chk = rs.check_data({"GOOD.NS": good, "SPLIT.NS": split, "SHORT.NS": short, "SPIKE.NS": spike,
                             "DUP.NS": dup, "SAT.NS": sat}, members={"GOOD.NS": [], "GONE.NS": []},
                            holidays=set())
        bad = chk["bad"]
        self.assertNotIn(("GOOD.NS", "2026-11-06"), bad)
        self.assertIn("unadjusted split or bonus", bad[("SPLIT.NS", "2026-11-06")])
        self.assertIn("30 of about 75 bars", bad[("SHORT.NS", "2026-11-06")])
        self.assertIn("a bad print at 10:05", bad[("SPIKE.NS", "2026-11-06")])
        self.assertEqual(chk["symbols"]["DUP.NS"]["duplicates"], 1)
        self.assertEqual(chk["symbols"]["SAT.NS"]["closed_days"], ["2026-11-07"])
        self.assertEqual(chk["missing_members"], ["GONE.NS"])
        text = "\n".join(rs.check_lines(chk))
        self.assertIn("split-like jumps on 2026-11-06 (x0.50)", text)

    def test_the_fixtures(self):
        chk = rs.check_data(rs.raw_rows(EDGE))
        # the stocks are clean; Yahoo's index files end on a half-finished 9 November
        self.assertEqual(sorted(chk["bad"]), [("^INDIAVIX", "2026-11-09"), ("^NSEI", "2026-11-09")])
        # one file at a time, the same answer (250 stocks of 1-minute bars do not fit in memory at once)
        self.assertEqual(researchdata.check_folder(EDGE), chk)
        some = sorted(chk["symbols"])[0]
        only = researchdata.check_folder(EDGE, symbols=[some])
        self.assertEqual(sorted(only["symbols"]), sorted({some, "^NSEI", "^INDIAVIX"}))


class Bhavcopy(unittest.TestCase):
    OLD = ("SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,LAST,PREVCLOSE,TOTTRDQTY,TOTTRDVAL,TIMESTAMP,TOTALTRADES,ISIN,\n"
           "INFY,EQ,1500,1520,1490,1510,1510,1495,100000,1,%s,1,INE009A01021,\n"
           "INFY,BE,1,1,1,1,1,1,1,1,%s,1,X,\n")
    NEW = ("TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,XpryDt,FininstrmActlXpryDt,"
           "StrkPric,OptnTp,FinInstrmNm,OpnPric,HghPric,LwPric,ClsPric,LastPric,PrvsClsgPric,UndrlygPric,"
           "SttlmPric,OpnIntrst,ChngInOpnIntrst,TtlTradgVol,TtlTrfVal,TtlNbOfTxsExctd,SsnId,NewBrdLotQty,Rmks,"
           "Rsvd1,Rsvd2,Rsvd3,Rsvd4\n"
           "%s,%s,CM,NSE,STK,1594,INE009A01021,INFY,EQ,,,,,INFOSYS LTD,%s,%s,%s,%s,%s,%s,,%s,,,200000,1,1,F1,1,,,,,\n")

    def test_both_formats_and_a_split_adjusted_away(self):
        d = tempfile.mkdtemp()
        out = os.path.join(d, "out")
        try:
            with open(os.path.join(d, "a.csv"), "w") as fh:
                fh.write(self.OLD % ("03-NOV-2026", "03-NOV-2026"))
            # a 1:2 split on 4 November: NSE's previous close is the adjusted 755, not 1,510
            with open(os.path.join(d, "b.csv"), "w") as fh:
                fh.write(self.NEW % ("2026-11-04", "2026-11-04", 760, 770, 750, 765, 765, 755, 765))
            got = researchdata.read_bhavcopy(self.OLD % ("03-NOV-2026", "03-NOV-2026"))
            self.assertEqual(got[("INFY", "EQ")], ("2026-11-03", 1500.0, 1520.0, 1490.0, 1510.0, 1495.0, 100000.0))
            self.assertIn(("INFY", "BE"), got)
            charts, actions = rs.bhavcopy_charts(d)
            self.assertEqual(actions, {"INFY.NS": [("2026-11-04", 0.5)]})
            swing = load("trader-timemachine", "swing")
            bars = swing.daily_bars(charts["INFY.NS"], "INFY.NS")
            self.assertEqual(bars, [("2026-11-03", 750.0, 760.0, 745.0, 755.0), ("2026-11-04", 760.0, 770.0, 750.0,
                                                                                 765.0)])
            self.assertEqual(rs.main(["bhavcopy", "--data", d, "--out", out]), 0)
            self.assertTrue(os.path.exists(os.path.join(out, "INFY.NS.json")))
            with self.assertRaises(rs.ResearchError):
                researchdata.read_bhavcopy("a,b\n1,2\n")
        finally:
            shutil.rmtree(d)


class LateSetup(unittest.TestCase):
    def session(self, nifty_move_pct):
        B = [(100.0, 100.5, 99.5, 100.0, 10)] * 75
        n_open = 20000.0
        nifty = {k: (n_open, n_open, n_open, n_open * (1 + nifty_move_pct / 100.0), 0) for k in range(75)}
        return {"bars": B, "nifty": nifty, "n_open": n_open, "tick": 0.05}

    def test_with_the_market_into_the_close(self):
        cfg = {"first_slot": 2, "last_entry_slot": 65, "flat_slot": 70}
        k, tight, wide, fill = replay.trigger(self.session(0.8), "late", True, cfg)
        self.assertEqual((k, tight, wide, fill), (62, 99.5, 99.5, None))
        self.assertIsNone(replay.trigger(self.session(0.3), "late", True, cfg))      # under the 0.5 % move
        self.assertIsNone(replay.trigger(self.session(0.8), "late", False, cfg))     # no short on an up day
        self.assertEqual(replay.trigger(self.session(-0.8), "late", False, cfg)[0], 62)
        self.assertNotIn("late", edge.SETUPS)                                     # the grid stays 1,536
        self.assertEqual(rs.parse_rule("late long tight 1R")[0]["setup"], "late")


class PowerAndPlan(unittest.TestCase):
    def test_a_strong_planted_edge_is_found_and_the_nulls_are_not(self):
        p = rs.power(n_stocks=3, n_sessions=130, drift_bp=2.0, reps=2, fold_sessions=40, bootstrap=100)
        self.assertGreater(p["planted_true_avg_R"], 0.2)
        self.assertEqual((p["planted_pass_pct"], p["null_pass_pct"]), (100.0, 0.0))
        self.assertIn("planted edge passed: 100 % of runs", "\n".join(rs.power_lines(p)))

    def test_the_synthetic_market_holds_still(self):
        # the planted edge must be the same size early and late, or the power test measures the wrong thing
        doc = rs.run_research(rs.synthetic(6, 400, 1.0, seed=3), {}, rs.POWER_HYPOTHESES[:1],
                              {"fold_sessions": 200, "bootstrap": 20})
        a, b = [f["avg_R"] for f in doc["rows"][0]["folds"]]
        self.assertLess(abs(a - b), 0.12)

    def test_a_frozen_plan_runs_with_its_own_settings(self):
        d = tempfile.mkdtemp()
        try:
            plan = os.path.join(d, "plan.json")
            h = os.path.join(d, "h.json")
            with open(h, "w") as fh:
                json.dump(HYPS[:1], fh)
            code, out, err = quiet(["plan", "--hypotheses", h, "--slippage-bp", "5", "--fold-sessions", "20",
                                    "--file", plan])
            self.assertEqual(code, 0, err)
            self.assertIn("1 hypotheses", out)
            self.assertEqual(quiet(["plan", "--hypotheses", h, "--file", plan])[0], 1)     # one at a time
            with open(plan) as fh:
                doc = json.load(fh)
            self.assertEqual((doc["settings"]["slippage_bp"], len(doc["hypotheses_sha"])), (5.0, 12))
            code, out, err = quiet(["run", "--data", EDGE, "--plan", plan, "--bootstrap", "50", "--slippage-bp", "0",
                                    "--include-burned"])
            self.assertEqual(code, 0, err)
            self.assertIn("Research: 1 hypotheses", out)
            self.assertIn("5 bp of slippage", out)                                 # the plan's, not the flag's
            self.assertIn("Plan frozen", out)
            self.assertIn("break-even", out)
        finally:
            shutil.rmtree(d)

    def test_a_frozen_plan_carries_the_account_size(self):
        d = tempfile.mkdtemp()
        try:
            plan = os.path.join(d, "plan.json")
            h = os.path.join(d, "h.json")
            with open(h, "w") as fh:
                json.dump(HYPS[:1], fh)
            code, out, err = quiet(["plan", "--hypotheses", h, "--max-loss", "150", "--max-order", "11250",
                                    "--file", plan])
            self.assertEqual(code, 0, err)
            self.assertIn("₹150 max loss, ₹11,250 max order", out)
            code, out, err = quiet(["run", "--data", EDGE, "--plan", plan, "--bootstrap", "50", "--max-loss", "500",
                                    "--include-burned", "--json"])
            self.assertEqual(code, 0, err)
            s = json.loads(out)["settings"]
            self.assertEqual((s["max_loss"], s["max_order"]), (150.0, 11250.0))     # the plan's, not the flag's
        finally:
            shutil.rmtree(d)


class Budget(unittest.TestCase):
    def test_trades_needed(self):
        # one hypothesis, SD 1 R, +0.06 R, one-sided 5 %, 80 % power: ((1.645 + 0.842) / 0.06)^2 = 1,718
        self.assertEqual(rs.trades_needed(1.0, 0.06, 1), 1718)
        self.assertGreater(rs.trades_needed(1.0, 0.06, 10), rs.trades_needed(1.0, 0.06, 5))   # more tries, higher bar

    def test_untestable_hypotheses_are_dropped_and_the_bar_settles(self):
        charts, minutes, _ = rs.load_folder(EDGE)
        hyps = HYPS + [{"name": "rare", "rule": "orb30 long wide 2R low_cost+calm_vix", "why": "rare on purpose"}]
        b = rs.budget(charts, minutes, hyps, stocks=50, sessions=500, edge_r=0.06)
        rows = {r["name"]: r for r in b["rows"]}
        self.assertFalse(rows["rare"]["keep"])
        self.assertTrue(rows["orb30 short wide"]["keep"])
        self.assertEqual(b["needed"], rs.trades_needed(1.0, 0.06, len(b["kept"])))
        for r in b["rows"]:
            self.assertEqual(r["keep"], r["projected"] >= b["needed"], r)                # settled: no one either side
        self.assertIn("DROP: too few trades to judge", "\n".join(rs.budget_lines(b)))
        # the shipped list is already pruned this way
        with open(rs.HYPOTHESES) as fh:
            shipped = json.load(fh)
        b = rs.budget(charts, minutes, shipped)
        self.assertEqual(len(b["kept"]), len(shipped))


class CrossCheck(unittest.TestCase):
    def archive_day(self, root, day, rows):
        import gzip
        path = os.path.join(root, "1m", day + ".json.gz")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with gzip.open(path, "wt", encoding="utf-8") as fh:
            json.dump({"interval": "1m", "date": day, "bars": {"INFY.NS": rows}}, fh)

    def test_a_vendor_that_labels_bars_by_their_end_is_caught(self):
        import random
        rng = random.Random(5)
        t0 = researchdata.parse_time("2026-11-06 09:15")
        px, mine = 1500.0, []
        for i in range(120):
            o = px
            px = round(px * (1 + rng.gauss(0, 0.001)), 2)
            mine.append([t0 + 60 * i, o, max(o, px), min(o, px), px, 100])
        d = tempfile.mkdtemp()
        try:
            self.archive_day(os.path.join(d, "bars"), "2026-11-06", mine)
            same = rs.crosscheck({"INFY.NS": [list(r) for r in mine]}, os.path.join(d, "bars"))
            self.assertEqual((same["INFY.NS"]["shift_min"], same["INFY.NS"]["ok"]), (0, True))
            late = [[r[0] + 60] + r[1:] for r in mine]                               # stamped at the bar's end
            got = rs.crosscheck({"INFY.NS": late}, os.path.join(d, "bars"))["INFY.NS"]
            self.assertEqual((got["shift_min"], got["ok"], got["match"]), (-1, False, 100.0))
            self.assertIn("LABELLED BY THE END", "\n".join(rs.crosscheck_lines({"INFY.NS": got})))
            self.assertIn("no stock-days in both", rs.crosscheck_lines({})[0])
        finally:
            shutil.rmtree(d)


class Decision(unittest.TestCase):
    def test_the_plan_carries_what_you_will_do_with_the_answer(self):
        d = tempfile.mkdtemp()
        try:
            plan = os.path.join(d, "plan.json")
            self.assertEqual(quiet(["plan", "--file", plan])[0], 0)
            with open(plan) as fh:
                self.assertIn("index SIP", json.load(fh)["decision"])
            code, out, _ = quiet(["run", "--data", EDGE, "--plan", plan, "--bootstrap", "30", "--include-burned"])
            self.assertIn("What you decided to do with the answer, before seeing it: If no hypothesis passes", out)
            plan2 = os.path.join(d, "plan2.json")
            quiet(["plan", "--file", plan2, "--decision", "Stop after one try."])
            with open(plan2) as fh:
                self.assertEqual(json.load(fh)["decision"], "Stop after one try.")
        finally:
            shutil.rmtree(d)
