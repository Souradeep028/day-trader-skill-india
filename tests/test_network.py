"""A network that drops, and charts Kite cannot give. On 2026-12-02 at 10:31 one autopilot pass lost its name
lookups: every one of 55 charts failed at Kite, then at Yahoo, and the heartbeat took 57 errors for one outage while
two open positions went unchecked. These pin what happens now: an outage is told apart from bad data, said once,
waited out once, and the open positions are tried again after it; and a day the shadow replayed on Yahoo's bars
says so in the daily report and its alert."""

import io
import json
import os
import shutil
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout, redirect_stderr

from _load import load, FIX

edge = load("trader-timemachine", "edge")
autopilot = load("trader-broker", "autopilot")
autofetch = load("trader-broker", "autofetch")
daily = load("trader-broker", "daily")
forward = load("trader-broker", "forward")
scheduler = load("trader-broker", "scheduler")
kitedata = edge.kitedata
EDGE = os.path.join(FIX, "trader-timemachine", "edge")
FIVE = ("INFY.NS", "TCS.NS", "HDFCBANK.NS", "RELIANCE.NS", "SBIN.NS")


class Patch:
    """Set attributes for a test and put them back."""

    def __init__(self, test):
        self.saved = []
        test.addCleanup(self.undo)

    def __call__(self, obj, name, value):
        self.saved.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def undo(self):
        for obj, name, value in reversed(self.saved):
            setattr(obj, name, value)


def raiser(exc):
    def f(*a, **k):
        raise exc
    return f


class Fetch(unittest.TestCase):
    def setUp(self):
        self.set = Patch(self)
        os.environ["TRADER_DATA_SOURCE"] = "kite"
        self.addCleanup(os.environ.pop, "TRADER_DATA_SOURCE", None)
        self.addCleanup(edge.NOTES.clear)
        self.set(edge, "_sleep", lambda s: None)

    def test_no_network_is_no_connection_and_no_yahoo_note(self):
        self.set(kitedata, "chart", raiser(kitedata.KiteNoAnswer("no answer from Kite: [Errno 8] nodename")))
        self.set(edge, "_get", raiser(urllib.error.URLError("[Errno 8] nodename nor servname provided")))
        with self.assertRaises(edge.NoConnection) as cm:
            edge.fetch("INFY.NS", "5d")
        self.assertIn("neither Kite nor Yahoo could be reached for INFY.NS", str(cm.exception))
        self.assertEqual(edge.NOTES, [])                    # Yahoo was not used: no note says it was

    def test_kite_saying_no_while_yahoo_is_down_is_a_data_error(self):
        self.set(kitedata, "chart", raiser(kitedata.KiteDataError("Kite answered HTTP 403: token expired")))
        self.set(edge, "_get", raiser(urllib.error.URLError("timed out")))
        with self.assertRaises(edge.EdgeError) as cm:
            edge.fetch("INFY.NS")
        self.assertNotIsInstance(cm.exception, edge.NoConnection)
        self.assertIn("HTTP 403", str(cm.exception))

    def test_yahoo_answering_at_all_is_not_an_outage(self):
        self.set(edge, "_get", raiser(urllib.error.HTTPError("u", 404, "not found", {}, None)))
        with self.assertRaises(edge.EdgeError) as cm:
            edge.fetch_yahoo("NOPE.NS")
        self.assertNotIsInstance(cm.exception, edge.NoConnection)
        self.set(edge, "_get", raiser(OSError("network is unreachable")))
        self.assertRaises(edge.NoConnection, edge.fetch_yahoo, "INFY.NS")

    def test_a_fallback_note_only_once_yahoo_gave_the_chart(self):
        self.set(kitedata, "chart", raiser(kitedata.KiteNoAnswer("no answer from Kite: timed out")))
        self.set(edge, "fetch_yahoo", lambda s, r="60d", i="5m": "yahoo's " + s)
        self.assertEqual(edge.fetch("INFY.NS"), "yahoo's INFY.NS")
        self.assertEqual(edge.NOTES, ["Kite's data for INFY.NS failed (no answer from Kite: timed out): Yahoo's "
                                      "used instead"])

    def test_many_fallbacks_are_one_line(self):
        notes = ["Kite's data for %s failed (Kite answered HTTP 429): Yahoo's used instead" % s
                 for s in ("A.NS", "B.NS", "A.NS", "^NSEI")]
        self.assertEqual(edge.fallback_symbols(notes), ["A.NS", "B.NS", "^NSEI"])
        many = ["Kite's data for S%d.NS failed (x): Yahoo's used instead" % i for i in range(52)]
        self.assertTrue(edge.fallback_summary(many).endswith("S7.NS and 44 more"))
        self.assertEqual(edge.fallback_summary(notes), "Kite's data failed for 3 charts (Kite answered HTTP 429): "
                                                       "Yahoo's used instead for A.NS, B.NS, ^NSEI")


class Outage(unittest.TestCase):
    """autofetch.fetch_charts with edge.fetch replaced: the network down for some number of calls."""
    ORDER = ["A.NS", "B.NS", "HELD.NS", "C.NS", "^NSEI"]

    def setUp(self):
        self.set = Patch(self)
        self.sleeps, self.calls = [], []
        self.set(edge, "_sleep", self.sleeps.append)
        self.set(edge, "last_trades", lambda syms: {})          # Yahoo, or Kite's quote failed: each chart asks
        self.addCleanup(autofetch.NETWORK.clear)

    def down_for(self, n):
        def fetch(s, rng="60d", interval="5m", last=None):
            self.calls.append(s)
            if len(self.calls) <= n:
                raise edge.NoConnection("neither Kite nor Yahoo could be reached for %s" % s)
            return "chart " + s
        self.set(edge, "fetch", fetch)

    def fetch(self):
        a = type("A", (), {"offline": None})()
        return autofetch.fetch_charts(a, self.ORDER, {"HELD.NS"})

    def test_a_blip_is_waited_out_once(self):
        self.down_for(1)
        charts = self.fetch()
        self.assertEqual(sorted(charts), sorted(self.ORDER))
        self.assertEqual(self.calls, ["A.NS"] + self.ORDER)
        self.assertEqual(self.sleeps.count(autofetch.NET_WAIT), 1)
        self.assertEqual(autofetch.NETWORK, [])

    def test_a_longer_outage_skips_the_rest_and_checks_the_open_position_after_a_wait(self):
        self.down_for(4)            # A, A again after the wait, HELD twice: back for the last try
        charts = self.fetch()
        self.assertEqual(charts, {"HELD.NS": "chart HELD.NS"})
        self.assertEqual(self.calls, ["A.NS", "A.NS", "HELD.NS", "HELD.NS", "HELD.NS"])
        self.assertEqual(self.sleeps.count(autofetch.NET_WAIT), 2)
        self.assertEqual(len(autofetch.NETWORK), 1)
        self.assertIn("the network was down (neither Kite nor Yahoo could be reached for A.NS): 3 charts not "
                      "asked for this pass; the open positions were checked after a wait", autofetch.NETWORK[0])

    def test_slow_timeouts_do_not_push_the_pass_past_its_slot(self):
        self.down_for(99)
        clock = iter([0.0, autofetch.NET_BUDGET + 1])
        self.set(autofetch.time, "monotonic", lambda: next(clock))
        self.assertEqual(self.fetch(), {})
        self.assertEqual(self.sleeps.count(autofetch.NET_WAIT), 1)       # no second wait once over budget
        self.assertIn("open position NOT checked: HELD.NS", autofetch.NETWORK[0])

    def test_on_kite_one_quote_request_gives_every_last_trade(self):
        lasts, got = {s: (100.0, 1793870000) for s in self.ORDER}, []
        self.set(edge, "last_trades", lambda syms: {s: lasts[s] for s in syms})

        def fetch(s, rng="60d", interval="5m", last=None):
            got.append((s, last))
            return "chart " + s
        self.set(edge, "fetch", fetch)
        self.assertEqual(sorted(self.fetch()), sorted(self.ORDER))
        self.assertEqual(got, [(s, lasts[s]) for s in self.ORDER])
        self.assertEqual(self.sleeps, [])                       # no Yahoo pause: kitedata paces Kite's candles

    def test_charts_that_fall_back_to_yahoo_are_paced(self):
        self.set(edge, "last_trades", lambda syms: {s: (1.0, 2) for s in syms})
        self.addCleanup(edge.NOTES.clear)

        def fetch(s, rng="60d", interval="5m", last=None):
            edge.NOTES.append("Kite's data for %s failed (x): Yahoo's used instead" % s)
            return "chart " + s
        self.set(edge, "fetch", fetch)
        self.fetch()
        self.assertEqual(self.sleeps, [edge.PAUSE] * (len(self.ORDER) - 1))

    def test_an_outage_that_lasts_says_which_position_went_unchecked(self):
        self.down_for(99)
        self.assertEqual(self.fetch(), {})
        self.assertEqual(len(self.calls), 5)                    # not 5 symbols x 2 sources: no doomed calls
        self.assertIn("open position NOT checked: HELD.NS", autofetch.NETWORK[0])


class Report(unittest.TestCase):
    """daily.py on the fixtures, with one chart said to have come from Yahoo."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        self.set = Patch(self)
        wl = os.path.join(self.d, "five.txt")
        with open(wl, "w") as fh:
            fh.write("\n".join(FIVE) + "\n")
        self.fw = os.path.join(self.d, "forward.json")
        with redirect_stdout(io.StringIO()):
            forward.main(["start", "--rule", "orb15 long tight 2R none", "--expect-r", "0.05", "--expect-low", "-0.1",
                          "--file", self.fw, "--today", "2026-11-04"])
        self.notes = []
        real = daily.fetch_charts

        def fetch_charts(syms, offline):
            got = real(syms, offline)
            edge.NOTES.extend(self.notes)
            return got
        self.set(daily, "fetch_charts", fetch_charts)
        self.argv = ["--date", "2026-11-05", "--offline", EDGE, "--watchlist", wl, "--sip-price", "284.22",
                     "--forward", self.fw, "--out", os.path.join(self.d, "daily.md")] + [
            x for k in ("state", "config", "sip", "events", "surveillance")
            for x in ("--" + k, os.path.join(self.d, k + ".json"))]

    def run_daily(self, notes):
        self.notes[:] = notes
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(daily.main(self.argv), 0, err.getvalue())
        with open(self.fw) as fh:
            return out.getvalue(), json.load(fh)

    def test_a_shadow_on_yahoos_bars_says_so_and_is_recorded(self):
        text, doc = self.run_daily(["Kite's data for TCS.NS failed (Kite answered HTTP 403): Yahoo's used instead"])
        self.assertIn("- Data: Kite's data failed for 1 chart (Kite answered HTTP 403): Yahoo's used instead for "
                      "TCS.NS.", text)
        self.assertEqual(doc["shadow"]["yahoo"], {"2026-11-05": ["TCS.NS"]})
        self.assertEqual(edge.NOTES, [])
        cwd = os.getcwd()
        os.makedirs(os.path.join(self.d, "trader", "daily"))
        shutil.copy(os.path.join(self.d, "daily.md"), os.path.join(self.d, "trader", "daily", "2026-11-05.md"))
        os.chdir(self.d)
        try:
            self.assertIn("Data: Kite's data failed for 1 chart", scheduler.summary_line("2026-11-05"))
        finally:
            os.chdir(cwd)
        text, doc = self.run_daily([])                         # replayed again on Kite's: the mark goes
        self.assertNotIn("- Data:", text)
        self.assertNotIn("yahoo", doc["shadow"])


class Labels(unittest.TestCase):
    """What the tools print names the feed the charts are asked of: Kite once "data_source" is "kite" (on
    2026-12-02 doctor, the pre-flight and the daily report still said "Yahoo" on a run fed by Kite)."""

    def setUp(self):
        os.environ["TRADER_DATA_SOURCE"] = "kite"
        self.addCleanup(os.environ.pop, "TRADER_DATA_SOURCE", None)

    def test_the_source_name(self):
        self.assertEqual(kitedata.source_name(), "Kite")
        os.environ["TRADER_DATA_SOURCE"] = "yahoo"
        self.assertEqual(kitedata.source_name(), "Yahoo")

    def test_the_pre_flight_data_check(self):
        preflight = load("trader-broker", "preflight")
        got = []
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        preflight._data_and_files(lambda name, ok, detail: got.append(detail), None, "2026-12-02", d, "Kite")
        self.assertIn("no Nifty 50 bars from Kite: the feed is down or blocked; nothing can be traded blind", got)

    def test_the_daily_reports_lag_line(self):
        line = daily.autopilot_part({"date": "2026-12-02", "passes": 3, "last_pass": "15:31", "errors": [],
                                     "lag": [["09:30", 40, 70], ["09:35", 50, 90]]}, "2026-12-02")
        self.assertIn("Kite's data lag: 50 s typical over 2 passes", line)


if __name__ == "__main__":
    unittest.main()
