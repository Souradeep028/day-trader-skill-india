"""Money to the paisa and state written durably: core/tradercore.py's paise/rupees, charges worked in decimal
(binary floats round 0.015 down to 0.01), fills that keep the portfolio's cash exact over any sequence, the broker
log and the portfolio agreeing on every fill's charges, the money reconciliation doctor runs, and every decision
file written whole or not at all."""

import json
import os
import random
import shutil
import sys
import tempfile
import threading
import unittest

from _load import load, ROOT

sys.path.insert(0, os.path.join(ROOT, "core"))
import tradercore  # noqa: E402

ticket = load("trader-broker", "ticket")
fills = load("trader-broker", "fills")


class Paise(unittest.TestCase):
    def test_half_paisa_goes_up_not_to_the_binary_float(self):
        # 2.675 and 1.005 are just under the half as binary floats: round() takes them down
        self.assertEqual(round(2.675, 2), 2.67)
        self.assertEqual(tradercore.paise(2.675), 268)
        self.assertEqual(tradercore.paise(1.005), 101)
        self.assertEqual(tradercore.paise(-1.005), -101)          # half away from zero, both signs

    def test_kinds_of_input(self):
        self.assertEqual(tradercore.paise("7337.25"), 733725)
        self.assertEqual(tradercore.paise(7337.25), 733725)
        self.assertEqual(tradercore.paise(15000), 1500000)
        self.assertEqual(tradercore.paise(None), 0)
        with self.assertRaises(TypeError):
            tradercore.paise(True)

    def test_rupees_round_trip_prints_two_decimals(self):
        self.assertEqual(tradercore.rupees(733725), 7337.25)
        self.assertEqual(json.dumps(tradercore.rupees(1)), "0.01")
        for p in (0, 1, 5, 99, 101, 2232254, -1001):
            self.assertEqual(tradercore.paise(tradercore.rupees(p)), p)

    def test_value_of_qty_and_price(self):
        self.assertEqual(tradercore.value_paise(27, 271.75), 733725)
        self.assertEqual(tradercore.value_paise(3, 271.4), 81420)   # 3 x 271.4 = 814.1999... in binary
        self.assertEqual(tradercore.value_paise(0.5, 0.05), 3)      # 0.025 -> half up


class Charges(unittest.TestCase):
    def test_brokerage_on_a_half_paisa_rounds_up(self):
        # 0.03 % of Rs 50 is exactly Rs 0.015; as a binary float it is 0.01499..., which round() makes 0.01
        ch = tradercore.order_charges("buy", 50)
        self.assertEqual(ch["brokerage"], 0.02)

    def test_total_is_the_sum_of_the_parts_to_the_paisa(self):
        rng = random.Random(3)
        for _ in range(2000):
            v = tradercore.rupees(rng.randint(100, 50000000))
            for side in ("buy", "sell"):
                ch = tradercore.order_charges(side, v)
                parts = sum(tradercore.paise(ch[k]) for k in ("brokerage", "stt", "exchange", "sebi", "stamp", "gst"))
                self.assertEqual(tradercore.paise(ch["total"]), parts)

    def test_readme_example_unchanged(self):
        # README: 41 INFY bought at 1,160.50 and sold at 1,164.90: Rs 50.69 of charges on the round trip
        buy = tradercore.order_charges("buy", 41 * 1160.50)["total"]
        sell = tradercore.order_charges("sell", 41 * 1164.90)["total"]
        self.assertEqual(tradercore.paise(buy) + tradercore.paise(sell), 5069)


class Fills(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.d, "state"))
        self.pf = os.path.join(self.d, "portfolio.json")
        self.state = os.path.join(self.d, "state", "broker.json")
        self.cfg = {"budget": 15000, "charges": {"brokerage_pct": 0.03}}

    def tearDown(self):
        shutil.rmtree(self.d)

    def fill(self, side, qty, price, short=False):
        with ticket.atomic(self.state):
            ticket.apply_fill(self.pf, self.cfg, "TEST.NS", side, qty, price, "2026-12-01", short=short)
            ticket.log_fill(self.state, ticket.parse_now("2026-12-01 10:00"), "2026-12-01", "TEST.NS", side, qty,
                            price, self.cfg, paper=True)

    def test_new_portfolio_records_what_it_opened_with(self):
        self.fill("buy", 10, 100.0)
        pf = json.load(open(self.pf))
        self.assertEqual(pf["opened_with"], 15000)

    def test_log_and_portfolio_agree_on_charges_with_config_rates(self):
        self.cfg["charges"] = {"brokerage_pct": 0.05, "brokerage_max": 20}
        self.fill("buy", 7, 333.35)
        rec = [o for o in json.load(open(self.state))["orders"] if o.get("status") == "filled"][-1]
        pf = json.load(open(self.pf))
        self.assertEqual(tradercore.paise(rec["charges"]), tradercore.paise(pf["charges_paid"]))

    def test_cash_exact_over_random_fills(self):
        rng = random.Random(11)
        flows = 0
        for _ in range(60):
            price = rng.randint(2000, 400000) * 5 / 100.0          # on the 0.05 tick
            qty = rng.randint(1, 40)
            self.fill("buy", qty, price)
            self.fill("sell", qty, round(price + rng.randint(-200, 200) * 0.05, 2))
        pf = json.load(open(self.pf))
        ok, why = fills.money_check(json.load(open(self.state)), pf)
        self.assertTrue(ok, why)
        self.assertEqual(pf["positions"], [])

    def test_partial_lot_relief_sums_exactly(self):
        self.fill("buy", 3, 33.33)                                 # a lot that costs 99.99 for 3
        for _ in range(3):
            self.fill("sell", 1, 33.33)
        pf = json.load(open(self.pf))
        self.assertEqual(pf["positions"], [])
        ok, why = fills.money_check(json.load(open(self.state)), pf)
        self.assertTrue(ok, why)

    def test_partial_short_cover_sums_exactly(self):
        self.fill("sell", 3, 271.4, short=True)
        self.fill("buy", 1, 270.0)
        pf = json.load(open(self.pf))
        lot = pf["positions"][0]["short_lots"][0]
        self.assertEqual(tradercore.paise(lot["proceeds"]), 54280)   # 814.20 less one third (271.40)
        self.fill("buy", 2, 269.0)
        ok, why = fills.money_check(json.load(open(self.state)), json.load(open(self.pf)))
        self.assertTrue(ok, why)

    def test_money_check_finds_one_paisa(self):
        self.fill("buy", 10, 100.0)
        pf = json.load(open(self.pf))
        pf["cash"] = round(pf["cash"] - 0.01, 2)
        ok, why = fills.money_check(json.load(open(self.state)), pf)
        self.assertFalse(ok)
        self.assertIn("0.01", why)

    def test_money_check_without_opening_cash_checks_charges_only(self):
        self.fill("buy", 10, 100.0)
        pf = json.load(open(self.pf))
        del pf["opened_with"]
        ok, why = fills.money_check(json.load(open(self.state)), pf)
        self.assertTrue(ok)
        self.assertIn("opened_with", why)


    def test_a_nan_price_is_refused_not_crashed(self):
        with self.assertRaises(ticket.TicketError):
            self.fill("buy", 10, float("nan"))

    def test_fills_before_the_portfolio_opened_are_not_counted(self):
        # (deleting portfolio.json alone is no reset: the ledger rebuilds it when the lock is taken) a portfolio
        # opened on 2 December, beside a log that still holds November's fills
        old = {"status": "filled", "date": "2026-11-30", "side": "buy", "qty": "10", "price": 100.0, "charges": 0.4}
        new = {"status": "filled", "date": "2026-12-02", "side": "buy", "qty": "5", "price": 50.0, "charges": 0.11}
        pf = {"cash": 14749.89, "opened_with": 15000, "opened_on": "2026-12-02", "charges_paid": 0.11}
        ok, why = fills.money_check({"orders": [old, new]}, pf)
        self.assertTrue(ok, why)
        self.assertIn("1 fills", why)
        del pf["opened_on"]                                      # without it, November's fill is counted
        self.assertFalse(fills.money_check({"orders": [old, new]}, pf)[0])

    def test_kite_sync_charges_match_the_portfolio(self):
        trades = {"data": [{"trade_id": "T%d" % i, "order_id": "O1", "exchange": "NSE", "tradingsymbol": "TEST",
                            "transaction_type": "BUY", "product": "MIS", "quantity": q, "average_price": px,
                            "fill_timestamp": "2026-12-01 10:0%d:00" % i}
                           for i, (q, px) in enumerate([(13, 271.35), (11, 271.4), (13, 271.55)])]}
        added, warns = ticket.sync(trades, self.state, self.pf, self.cfg, ticket.parse_now("2026-12-01 10:30"),
                                   today="2026-12-01")
        self.assertTrue(added, warns)
        ok, why = fills.money_check(json.load(open(self.state)), json.load(open(self.pf)))
        self.assertTrue(ok, why)


class DurableWrites(unittest.TestCase):
    def test_a_new_file_gets_the_usual_mode_not_0600(self):
        mask = os.umask(0o022)
        try:
            tradercore.write_json(self.path, {"a": 1})
        finally:
            os.umask(mask)
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o644)

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.path = os.path.join(self.d, "sub", "limits.json")

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_writes_whole_file_and_leaves_no_temp(self):
        tradercore.write_json(self.path, {"a": 1})
        self.assertEqual(json.load(open(self.path)), {"a": 1})
        self.assertEqual(os.listdir(os.path.dirname(self.path)), ["limits.json"])

    def test_a_failed_write_keeps_the_old_file(self):
        tradercore.write_json(self.path, {"old": True})

        class Boom(object):
            def __repr__(self):
                raise RuntimeError("cannot serialize")
        with self.assertRaises(TypeError):
            tradercore.write_json(self.path, {"new": Boom()})
        self.assertEqual(json.load(open(self.path)), {"old": True})
        self.assertEqual(os.listdir(os.path.dirname(self.path)), ["limits.json"])

    def test_concurrent_writers_never_mix(self):
        errors = []

        def writer(n):
            try:
                for i in range(40):
                    tradercore.write_json(self.path, {"writer": n, "i": i, "pad": "x" * 5000})
            except Exception as e:  # noqa: BLE001
                errors.append(e)
        ts = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(errors, [])
        doc = json.load(open(self.path))
        self.assertEqual(len(doc["pad"]), 5000)

    def test_stale_temp_files_are_swept_fresh_ones_kept(self):
        d = os.path.dirname(self.path)
        os.makedirs(d)
        old, fresh, keep = (os.path.join(d, n) for n in (".broker.json.ab12.tmp", ".limits.json.cd34.tmp", "a.json"))
        for p in (old, fresh, keep):
            open(p, "w").close()
        os.utime(old, (0, 0))                                   # killed long ago
        self.assertEqual(tradercore.sweep_temps(d), [".broker.json.ab12.tmp"])
        self.assertEqual(sorted(os.listdir(d)), [".limits.json.cd34.tmp", "a.json"])   # a write in progress stays

    def test_taking_the_broker_lock_sweeps(self):
        state = os.path.join(self.d, "trader", "state")
        os.makedirs(state)
        left = [os.path.join(state, "broker.json.tmp"), os.path.join(self.d, "trader", ".portfolio.json.x1.tmp")]
        for p in left:
            open(p, "w").close()
            os.utime(p, (0, 0))
        with ticket.state_lock(os.path.join(state, "broker.json")):
            pass
        self.assertFalse(any(os.path.exists(p) for p in left))

    def test_text_file(self):
        p = os.path.join(self.d, "STOP")
        tradercore.write_text(p, "bad week\n")
        self.assertEqual(open(p).read(), "bad week\n")

    def test_decision_files_use_the_durable_writer(self):
        # every tool that writes a file another tool decides from goes through tradercore.write_json / write_text
        sources = {
            "trader-risk/check.py": "limits", "trader-analyst/results.py": "events", "trader-exit/exit.py": "plan",
            "trader-entry/entry.py": "watch", "trader-budget/sip.py": "sip", "trader-budget/size.py": "orders",
            "trader-broker/scheduler.py": "scheduler", "trader-alerts/alerts.py": "alerts", "core/trader.py": "STOP",
            "trader-scanner/scan.py": "universe", "trader-news/news.py": "news", "core/kitedata.py": "instruments",
            "trader-timemachine/edge.py": "edge report", "core/doctor.py": "doctor",
        }
        import re
        for rel in sources:
            text = open(os.path.join(ROOT, rel), encoding="utf-8").read()
            raw = re.findall(r'open\([^)\n]*,\s*"w"[^)\n]*\)', text)
            raw = [r for r in raw if "csv" not in r and "probe" not in r]
            self.assertEqual(raw, [], "%s still opens a file for writing directly: %s" % (rel, raw))


if __name__ == "__main__":
    unittest.main()
