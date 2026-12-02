"""The money and tick arithmetic lives once, in core/tradercore.py (every skill zip carries it). These tests hold
every skill to that one copy: if one grew its own again, sizing, the risk check, the paper fills and the backtests
could stop agreeing."""

import random
import unittest

import os
import sys

from _load import load, ROOT
tmsim = load("trader-timemachine", "tmsim")
tradercore = load("core", "tradercore")

check = load("trader-risk", "check")
ticket = load("trader-broker", "ticket")
size = load("trader-budget", "size")
edge = load("trader-timemachine", "edge")
replay = load("trader-timemachine", "replay")
tm = load("trader-timemachine", "timemachine")
exit_ = load("trader-exit", "exit")

CHARGES = {"check": check, "ticket": ticket, "size": size, "edge": edge, "timemachine": tm}
ROUND_TRIPS = {"check": check, "size": size, "edge": edge, "timemachine": tm}
TICKS = {"edge": edge, "timemachine": tm}
# order values around Zerodha's 20-rupee brokerage cap (0.03 % reaches 20 at 66,666.67) and far from it
VALUES = [0.01, 1, 99.99, 500, 10000, 66666.66, 66666.67, 66666.68, 75000, 123456.78, 1e6, 2.5e7]
RATES = [None, {}, {"brokerage_pct": 0.0, "brokerage_max": 0.0}, {"stt_sell_pct": 0.1, "gst_pct": 0.0}]


class Charges(unittest.TestCase):
    def test_every_skill_uses_the_one_order_charges(self):
        for name, mod in CHARGES.items():
            with self.subTest(module=name):
                self.assertIs(getattr(mod, "order_charges", tradercore.order_charges), tradercore.order_charges)

    def test_every_skill_uses_the_one_round_trip(self):
        for name, mod in ROUND_TRIPS.items():
            with self.subTest(module=name):
                self.assertIs(getattr(mod, "round_trip", tradercore.round_trip), tradercore.round_trip)
        rng = random.Random(11)
        for _ in range(300):
            qty = rng.randint(1, 2000)
            buy = round(rng.uniform(5, 6000), 2)
            sell = round(buy * rng.uniform(0.9, 1.1), 2)
            charges = tradercore.order_charges("buy", qty * buy)["total"] + tradercore.order_charges("sell", qty * sell)["total"]
            self.assertEqual(tradercore.round_trip(qty, buy, sell), round(charges, 2))


class Fingerprints(unittest.TestCase):
    def test_risk_and_broker_fingerprint_the_same_order_the_same_way(self):
        # trader-broker only shows an order as READY when its fingerprint matches trader-risk's PASS
        base = {"symbol": "INFY.NS", "exchange": "NSE", "product": "MIS", "side": "buy", "qty": "41",
                "type": "market", "time_in_force": "day", "order_class": "bracket",
                "take_profit_limit_price": "1181.90", "stop_loss_stop_price": "1149.80",
                "why": "not part of the order", "plan": {"entry": 1160.5}}
        variants = [base, dict(base, qty="42"), dict(base, side="sell"), dict(base, limit_price="1160.00",
                                                                              type="limit"),
                    dict(base, client_order_id=None), {k: v for k, v in base.items() if k != "order_class"}]
        for o in variants:
            with self.subTest(order=o):
                self.assertEqual(ticket.fingerprint(o), tradercore.fingerprint(o))
        self.assertEqual(tradercore.fingerprint(base), tradercore.fingerprint(dict(base, why="other words", plan={})))
        self.assertNotEqual(tradercore.fingerprint(base), tradercore.fingerprint(dict(base, qty="42")))


class Ticks(unittest.TestCase):
    PRICES = [0.05, 1, 249.99, 250, 250.01, 999.95, 1000, 1000.05, 4999.9, 5000, 9999.5, 10000, 19999, 20000, 50000]

    def test_tick_sizes_agree_with_trader_exit(self):
        for p in self.PRICES:
            want = float(exit_.tick_for(str(p)))
            for name, mod in TICKS.items():
                with self.subTest(module=name, price=p):
                    self.assertEqual(mod.tick_for(p), want)

    def test_tick_rounding_agrees(self):
        rng = random.Random(5)
        for _ in range(500):
            x = round(rng.uniform(10, 9000), 4)
            tick = edge.tick_for(x)
            with self.subTest(x=x, tick=tick):
                self.assertEqual(tmsim.tick_round(x, tick), replay.tick_round(x, tick))
                self.assertEqual(tmsim.tick_away(x, True, tick), replay.tick_down(x, tick))
                self.assertEqual(tmsim.tick_away(x, False, tick), replay.tick_up(x, tick))


if __name__ == "__main__":
    unittest.main()
