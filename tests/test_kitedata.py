"""core/kitedata.py: Kite Connect's candles and last trade, in Yahoo's chart shape, so the autopilot, the shadow
replay and the reports can decide on the prices a live order meets. Offline: Kite's answers are built from the
recorded Yahoo fixture, so the same bars must come out."""

import datetime
import gzip
import json
import os
import shutil
import tempfile
import unittest
import urllib.parse

from _load import load, FIX

import sys
sys.path.insert(0, os.path.join(os.path.dirname(FIX), "..", "core"))
import kitedata  # noqa: E402

edge = load("trader-timemachine", "edge")
INFY = os.path.join(FIX, "trader-timemachine", "edge", "INFY.NS.json.gz")
NIFTY = os.path.join(FIX, "trader-timemachine", "edge", "%5ENSEI.json.gz")
AUTH = ("key", "token")
INSTRUMENTS = ("instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,"
               "instrument_type,segment,exchange\n"
               "408065,1594,INFY,INFOSYS,0,,0,0.1,1,EQ,NSE,NSE\n"
               "256265,1001,NIFTY 50,NIFTY 50,0,,0,0,0,EQ,INDICES,NSE\n"
               "264969,1035,INDIA VIX,INDIA VIX,0,,0,0,0,EQ,INDICES,NSE\n"
               "12345,1,INFY26NOVFUT,INFY,0,2026-11-25,0,0.1,400,FUT,NFO-FUT,NFO\n"
               "999,2,SOMEBOND,BOND,0,,0,0.01,1,EQ,NSE,BSE\n")


def kite_candles(path):
    """The recorded Yahoo chart as Kite's historical candles: [["2026-11-05T09:15:00+0530", o, h, l, c, v], ...]."""
    with gzip.open(path, "rt") as fh:
        r = json.load(fh)["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    out = []
    for i, t in enumerate(r["timestamp"]):
        if None in (q["open"][i], q["high"][i], q["low"][i], q["close"][i]):
            continue
        local = datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=t, hours=5, minutes=30)
        out.append([local.strftime("%Y-%m-%dT%H:%M:%S+0530"), q["open"][i], q["high"][i], q["low"][i], q["close"][i],
                    q["volume"][i] or 0])
    return out


class FakeKite:
    """Kite Connect's answers, in its own shapes; it records every path asked for."""

    def __init__(self, candles_by_token, quotes=None):
        self.candles, self.quotes, self.asked = candles_by_token, quotes or {}, []

    def __call__(self, path, auth):
        self.asked.append(path)
        assert auth == AUTH
        if path == "/instruments/NSE":
            return INSTRUMENTS
        if path.startswith("/quote?"):
            names = urllib.parse.parse_qs(path.split("?", 1)[1])["i"]
            return json.dumps({"status": "success", "data": {n: self.quotes[n] for n in names if n in self.quotes}})
        base, query = path.split("?", 1)
        token = int(base.split("/")[3])
        q = urllib.parse.parse_qs(query)
        a, b = q["from"][0].replace(" ", "T"), q["to"][0].replace(" ", "T")
        rows = [c for c in self.candles.get(token, []) if a <= c[0][:19] <= b]
        return json.dumps({"status": "success", "data": {"candles": rows}})


class KiteData(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.inst = os.path.join(self.d, "instruments.json")
        self.kite = FakeKite({408065: kite_candles(INFY), 256265: kite_candles(NIFTY)},
                             {"NSE:INFY": {"last_price": 1171.9, "last_trade_time": "2026-11-06 15:29:58"},
                              "NSE:NIFTY 50": {"last_price": 25400.5, "timestamp": "2026-11-06 15:30:00"}})
        self.now = datetime.datetime(2026, 11, 6, 10, 5)            # 15:35 IST, after the close

    def tearDown(self):
        shutil.rmtree(self.d)

    def chart(self, sym, rng="60d", interval="5m"):
        return kitedata.chart(sym, rng, interval, now_utc=self.now, auth=AUTH, get=self.kite, instruments=self.inst)

    def test_the_same_bars_as_yahoo(self):
        with gzip.open(INFY, "rt") as fh:
            yahoo = edge.sessions_of(fh.read(), "INFY.NS")
        kite = edge.sessions_of(self.chart("INFY.NS"), "INFY.NS")
        self.assertEqual(kite, yahoo)
        self.assertGreater(len(kite), 50)

    def test_the_index_and_its_name(self):
        with gzip.open(NIFTY, "rt") as fh:
            yahoo = edge.sessions_of(fh.read(), "^NSEI")
        text = self.chart("^NSEI")
        # the recorded chart runs to 9 November; Kite is asked up to now, 6 November after the close
        self.assertEqual(edge.sessions_of(text, "^NSEI"), {d: b for d, b in yahoo.items() if d <= "2026-11-06"})
        self.assertIn("/quote?i=NSE%3ANIFTY+50", self.kite.asked)
        meta = json.loads(text)["chart"]["result"][0]["meta"]
        self.assertEqual(meta["regularMarketPrice"], 25400.5)            # an index quote has no last_trade_time

    def test_the_last_trade_is_the_meta(self):
        # the autopilot counts a bar only once the last trade is past its close, and measures the lag from it
        meta = json.loads(self.chart("INFY.NS"))["chart"]["result"][0]["meta"]
        self.assertEqual(meta["regularMarketPrice"], 1171.9)
        self.assertEqual(meta["regularMarketTime"], 1793959198)          # 09:59:58 UTC, 15:29:58 IST
        self.assertEqual(meta["dataSource"], "kite")

    def test_long_ranges_go_in_kite_sized_spans(self):
        self.chart("INFY.NS", "10y", "1d")
        hist = [p for p in self.kite.asked if p.startswith("/instruments/historical/")]
        self.assertEqual(len(hist), 2)                                    # 3,660 days in spans of 2,000
        self.assertTrue(all("/day?" in p for p in hist))

    def test_the_instrument_list_is_read_once_a_day(self):
        self.chart("INFY.NS")
        self.chart("^NSEI")
        self.assertEqual(self.kite.asked.count("/instruments/NSE"), 1)
        with open(self.inst) as fh:
            self.assertEqual(json.load(fh)["tokens"], {"INFY.NS": 408065, "^NSEI": 256265, "^INDIAVIX": 264969})

    def test_what_kite_does_not_list(self):
        with self.assertRaises(kitedata.KiteDataError):
            self.chart("NOPE.NS")
        with self.assertRaises(kitedata.KiteDataError):
            self.chart("INFY.NS", "5x")

    def test_many_last_trades_in_few_quote_requests(self):
        got = kitedata.last_trades(["INFY.NS", "^NSEI", "NOPE.NS", "INFY.NS"], auth=AUTH, get=self.kite)
        self.assertEqual(got, {"INFY.NS": (1171.9, kitedata.ist_seconds("2026-11-06 15:29:58")),
                               "^NSEI": (25400.5, kitedata.ist_seconds("2026-11-06 15:30:00"))})
        self.assertEqual(len([x for x in self.kite.asked if x.startswith("/quote?")]), 1)   # one request for all
        real = kitedata.QUOTE_BATCH
        kitedata.QUOTE_BATCH = 2
        try:
            del self.kite.asked[:]
            kitedata.last_trades(["INFY.NS", "^NSEI", "NOPE.NS"], auth=AUTH, get=self.kite)
            self.assertEqual(len(self.kite.asked), 2)                              # 2 a request: 3 take 2
        finally:
            kitedata.QUOTE_BATCH = real

    def test_a_chart_given_its_last_trade_asks_for_candles_only(self):
        text = kitedata.chart("INFY.NS", "60d", "5m", now_utc=self.now, auth=AUTH, get=self.kite, instruments=self.inst,
                              last=(1180.5, 1793870000))
        self.assertFalse([x for x in self.kite.asked if x.startswith("/quote?")])
        meta = json.loads(text)["chart"]["result"][0]["meta"]
        self.assertEqual((meta["regularMarketPrice"], meta["regularMarketTime"]), (1180.5, 1793870000))

    def test_processes_sharing_a_login_share_the_pace(self):
        slept = []
        kitedata._pace("/instruments/historical/1/5minute?x", slept.append, shared=self.d)
        kitedata._pace("/instruments/historical/2/5minute?x", slept.append, shared=self.d)   # as another process
        kitedata._pace("/quote?i=NSE%3AINFY", slept.append, shared=self.d)                  # its own clock
        self.assertEqual(len(slept), 1)
        self.assertTrue(0.2 < slept[0] <= kitedata.GAP)
        self.assertTrue(os.path.isfile(os.path.join(self.d, ".kite-pace-other")))
        # a second trading folder links to the first one's login: both pace through the first one's folder
        a, b = (os.path.join(self.d, x, "trader", "state") for x in ("a", "b"))
        os.makedirs(a), os.makedirs(b)
        with open(os.path.join(a, "kite_session.json"), "w") as fh:
            fh.write("{}")
        os.symlink(os.path.join(a, "kite_session.json"), os.path.join(b, "kite_session.json"))
        self.assertEqual(kitedata._shared_dir(os.path.join(b, "kite_session.json")), os.path.realpath(a))
        self.assertIsNone(kitedata._shared_dir(os.path.join(self.d, "none.json")))

    def test_quotes_are_paced_apart_from_candles(self):
        # Kite's quote API takes 1 request a second, its historical API 3: each is paced on its own clock
        t, slept = [0.0], []
        clock = lambda: t[0]  # noqa: E731

        def sleep(s):
            slept.append(round(s, 2))
            t[0] += s
        kitedata._LAST.clear()
        for path in ("/quote?i=NSE%3AINFY", "/instruments/historical/1/5minute?x", "/quote?i=NSE%3ATCS",
                     "/instruments/historical/2/5minute?x"):
            kitedata._pace(path, sleep, clock, shared="")                  # this process alone
            t[0] += 0.1
        self.assertEqual(slept, [0.85])                                   # the 2nd quote, 0.2 s after the 1st
        kitedata._LAST.clear()

    def test_span_days(self):
        self.assertEqual(kitedata.span_days("5d"), 11)                    # five sessions over a long weekend
        self.assertEqual(kitedata.span_days("60d"), 88)
        self.assertEqual(kitedata.span_days("6mo"), 186)

    def test_the_source_setting(self):
        cfg = os.path.join(self.d, "config.json")
        self.assertEqual(kitedata.source(cfg), "yahoo")                   # no config: Yahoo, as before
        with open(cfg, "w") as fh:
            json.dump({"data_source": "Kite"}, fh)
        self.assertEqual(kitedata.source(cfg), "kite")
        os.environ["TRADER_DATA_SOURCE"] = "yahoo"
        try:
            self.assertEqual(kitedata.source(cfg), "yahoo")
        finally:
            del os.environ["TRADER_DATA_SOURCE"]

    def test_a_chart_kite_cannot_give_falls_back_with_a_note(self):
        real_chart, real_yahoo = edge.kitedata.chart, edge.fetch_yahoo
        os.environ["TRADER_DATA_SOURCE"] = "kite"

        def no_session(*a, **k):
            raise kitedata.KiteDataError("no Kite session")
        edge.kitedata.chart, edge.fetch_yahoo = no_session, (lambda s, r="60d", i="5m": "yahoo's " + s)
        try:
            self.assertEqual(edge.fetch("INFY.NS"), "yahoo's INFY.NS")
            self.assertEqual(edge.NOTES, ["Kite's data for INFY.NS failed (no Kite session): Yahoo's used instead"])
        finally:
            edge.kitedata.chart, edge.fetch_yahoo = real_chart, real_yahoo
            del os.environ["TRADER_DATA_SOURCE"]
            del edge.NOTES[:]

    def test_kite_when_set(self):
        real_chart = edge.kitedata.chart
        os.environ["TRADER_DATA_SOURCE"] = "kite"
        edge.kitedata.chart = lambda s, r, i: "kite's " + s
        try:
            self.assertEqual(edge.fetch("INFY.NS", "5d"), "kite's INFY.NS")
            self.assertEqual(edge.NOTES, [])
        finally:
            edge.kitedata.chart = real_chart
            del os.environ["TRADER_DATA_SOURCE"]


if __name__ == "__main__":
    unittest.main()
