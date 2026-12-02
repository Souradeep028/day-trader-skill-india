"""trader-broker/ledger.py: every write to the broker log and the portfolio logged first, a fill's two writes one
transaction, and the files repaired from the ledger when the broker log's lock is taken. The crashes are real:
a child process killed between the portfolio's write and the log's."""

import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from _load import load

ticket = load("trader-broker", "ticket")
ledger = load("trader-broker", "ledger")
HERE = os.path.dirname(os.path.abspath(__file__))
BROKER = os.path.join(os.path.dirname(HERE), "trader-broker")
CFG = {"budget": 100000}


class InFolder(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.sd = os.path.join(self.d, "state")
        self.state = os.path.join(self.sd, "broker.json")
        self.pf = os.path.join(self.d, "portfolio.json")
        os.makedirs(self.sd)
        self.notes = []

    def tearDown(self):
        shutil.rmtree(self.d)

    def lock(self):
        return ticket.state_lock(self.state, wait=5, say=self.notes.append)

    def read(self, path):
        with open(path) as fh:
            return json.load(fh)

    def verify(self):
        with ledger.Ledger(self.sd) as lg:
            return lg.verify()

    def fill(self, sym="INFY.NS", side="buy", qty=10, price=1500.0):
        with ticket.atomic(self.state):
            ticket.apply_fill(self.pf, CFG, sym, side, qty, price, "2026-12-01")
            ticket.log_fill(self.state, ticket.parse_now("2026-12-01 10:00"), "2026-12-01", sym, side, qty, price, CFG)


class Changes(unittest.TestCase):
    def test_a_change_applied_gives_the_new_file_back(self):
        rnd = random.Random(7)

        def value(depth=0):
            k = rnd.random()
            if depth > 2 or k < 0.3:
                return rnd.choice([0, 1, 1.0, True, False, None, "x", "1", 2.5, -3])
            if k < 0.65:
                return [value(depth + 1) for _ in range(rnd.randint(0, 4))]
            return {rnd.choice("abcde"): value(depth + 1) for _ in range(rnd.randint(0, 3))}

        for _ in range(3000):
            old = {rnd.choice("pqrstu"): value() for _ in range(rnd.randint(0, 5))}
            new = json.loads(json.dumps(old))
            for _ in range(rnd.randint(0, 4)):
                k = rnd.choice("pqrstu")
                r = rnd.random()
                if r < 0.2:
                    new.pop(k, None)
                elif r < 0.5 and isinstance(new.get(k), list):
                    if new[k] and rnd.random() < 0.5:
                        new[k][rnd.randrange(len(new[k]))] = value()
                    elif rnd.random() < 0.5:
                        new[k].append(value())
                    else:
                        del new[k][rnd.randrange(len(new[k]) + 1):]
                else:
                    new[k] = value()
            got = ledger.patch(old, ledger.diff(old, new))
            self.assertEqual(ledger.canonical(got), ledger.canonical(new), (old, new))

    def test_one_becomes_true_is_a_change(self):
        # 1 == True and 1 == 1.0 in Python: the ledger compares the JSON written, not Python's equality
        self.assertEqual(ledger.diff({"a": 1, "b": [1]}, {"a": True, "b": [1.0]}),
                         {"set": {"a": True}, "list": {"b": {"n": 1, "was": 1, "at": {"0": 1.0}}}})

    def test_the_summary_of_a_change(self):
        old = {"orders": [{"a": 1}], "paper_legs": [{"s": "open"}, {"s": "open"}], "cash": 5}
        new = {"orders": [{"a": 1}, {"b": 2}, {"c": 3}], "paper_legs": [{"s": "open"}, {"s": "filled"}], "cash": 4}
        self.assertEqual(ledger.summarize("delta", "write", ledger.canonical(ledger.diff(old, new))),
                         "+2 orders; paper_legs[1]; cash")


class Writes(InFolder):
    def test_each_write_is_logged_first_and_the_files_match(self):
        with self.lock():
            self.fill()
            self.fill("TCS.NS", price=3000.0)
        v = self.verify()
        self.assertTrue(v["ok"], v)
        self.assertEqual(v["warnings"], [])
        with ledger.Ledger(self.sd) as lg:
            h = lg.history()
            self.assertEqual([(x["file"], x["what"]) for x in h],
                             [("../portfolio.json", "whole file"), ("broker.json", "whole file"),
                              ("../portfolio.json", "+1 positions; cash; charges_paid"),
                              ("broker.json", "+1 orders")])
            self.assertEqual(lg.doc_at("broker.json"), self.read(self.state))
            self.assertEqual(lg.doc_at("../portfolio.json"), self.read(self.pf))
            # the file as it stood after the first fill
            self.assertEqual(len(lg.doc_at("broker.json", 2)["orders"]), 1)
        self.assertEqual(self.notes, [])

    def test_the_first_write_starts_from_the_file_as_it_is(self):
        ledger.write_file(self.state, {"orders": [{"status": "filled", "symbol": "OLD.NS"}]})
        with self.lock():
            ticket.log_fill(self.state, ticket.parse_now("2026-12-01 10:00"), "2026-12-01", "INFY.NS", "buy", 1,
                            1500.0, CFG)
        with ledger.Ledger(self.sd) as lg:
            self.assertEqual([(x["why"], x["what"]) for x in lg.history()],
                             [("first use", "whole file"), ("write", "+1 orders")])
        self.assertEqual(self.notes, [])          # nothing to say: the pinned pack's files are taken as they are

    def test_a_ledger_that_cannot_take_a_write_does_not_stop_it(self):
        with self.lock():
            self.fill()
        real = ledger.Ledger.write

        def broken(self_, *a, **k):
            raise sqlite3.OperationalError("disk I/O error")
        ledger.Ledger.write = broken
        try:
            with self.lock():
                ticket.log_fill(self.state, ticket.parse_now("2026-12-01 10:05"), "2026-12-01", "TCS.NS", "buy", 1,
                                3000.0, CFG)
        finally:
            ledger.Ledger.write = real
        self.assertEqual(len(self.read(self.state)["orders"]), 2)          # the file has it
        self.assertFalse(self.verify()["ok"])                              # and the miss shows
        with self.lock():
            ticket.log_fill(self.state, ticket.parse_now("2026-12-01 10:10"), "2026-12-01", "WIPRO.NS", "buy", 1,
                            300.0, CFG)
        v = self.verify()
        self.assertTrue(v["ok"], v)
        self.assertEqual([e["kind"] for e in v["events"]][-2:], ["outside edit", "missed"])


class Liveness(InFolder):
    def test_whose_transaction_is_dead(self):
        now = "2026-12-01 10:20:00"
        self.assertFalse(ledger.dead(os.getpid(), ledger.HOST, "2026-12-01 10:00:00", now))     # this process
        self.assertFalse(ledger.dead(os.getppid(), ledger.HOST, "2026-12-01 10:00:00", now))    # alive
        r = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True)
        self.assertTrue(ledger.dead(int(r.stdout), ledger.HOST, "2026-12-01 10:00:00", now))   # gone
        # another machine's (a container's) pids are not ours: only its age tells
        self.assertFalse(ledger.dead(1, "a-container", "2026-12-01 10:10:00", now))
        self.assertTrue(ledger.dead(1, "a-container", "2026-12-01 10:00:00", now))

    def test_a_transaction_in_progress_is_not_a_warning_nor_rolled_back(self):
        with ticket.atomic(self.state):
            ticket.apply_fill(self.pf, CFG, "INFY.NS", "buy", 1, 1500.0, "2026-12-01")
            self.assertEqual(self.verify()["warnings"], [])
            with ledger.Ledger(self.sd) as lg:
                self.assertEqual(lg.reconcile(), [])
        self.assertEqual(self.read(self.pf)["positions"][0]["ticker"], "INFY.NS")


class Repairs(InFolder):
    def setUp(self):
        InFolder.setUp(self)
        with self.lock():
            self.fill()

    def test_a_missing_log_is_rebuilt(self):
        want = self.read(self.state)
        os.remove(self.state)
        with self.lock():
            pass
        self.assertEqual(self.read(self.state), want)
        self.assertIn("broker.json was missing: rebuilt from the ledger", self.notes[0])

    def test_an_unreadable_log_is_rebuilt_and_the_bad_copy_kept(self):
        want = self.read(self.state)
        with open(self.state, "w") as fh:
            fh.write('{"orders": [')
        with self.lock():
            pass
        self.assertEqual(self.read(self.state), want)
        self.assertIn("unreadable", self.notes[0])
        self.assertEqual(len([f for f in os.listdir(self.sd) if f.startswith("broker.json.corrupt-")]), 1)

    def test_a_write_cut_off_after_the_ledger_is_finished(self):
        before = self.read(self.state)
        with self.lock():
            ticket.log_fill(self.state, ticket.parse_now("2026-12-01 10:05"), "2026-12-01", "TCS.NS", "buy", 1,
                            3000.0, CFG)
        after = self.read(self.state)
        ledger.write_file(self.state, before)            # as if the process died between the ledger and the file
        with self.lock():
            pass
        self.assertEqual(self.read(self.state), after)
        self.assertIn("finished from the ledger", self.notes[0])

    def test_an_edit_by_hand_is_kept_and_logged(self):
        doc = self.read(self.state)
        doc["orders"].append({"status": "no-fill", "symbol": "SBIN.NS", "note": "typed by hand"})
        ledger.write_file(self.state, doc)
        with self.lock():
            pass
        self.assertEqual(self.read(self.state), doc)
        self.assertIn("changed outside the pack", self.notes[0])
        v = self.verify()
        self.assertTrue(v["ok"], v)
        self.assertEqual(v["warnings"], [])

    def test_a_damaged_ledger_shows(self):
        db = sqlite3.connect(os.path.join(self.sd, ledger.NAME))
        db.execute("UPDATE entries SET body=replace(body, '1500', '1400') WHERE seq=2")
        db.commit()
        db.close()
        v = self.verify()
        self.assertFalse(v["ok"])
        self.assertIn("entry 2 does not match its hash", v["problems"][0])

    def test_the_command(self):
        def run(*args):
            r = subprocess.run([sys.executable, os.path.join(BROKER, "ledger.py"), "--dir", self.sd] + list(args),
                               capture_output=True, text=True)
            return r.returncode, r.stdout
        code, out = run("verify")
        self.assertEqual(code, 0, out)
        self.assertIn("OK: 2 entries, the chain and every replay check out.", out)
        code, out = run("log")
        self.assertIn("whole file", out)
        code, out = run("show", "--file", "broker.json", "--seq", "2")
        self.assertEqual(json.loads(out), self.read(self.state))
        code, out = run("show", "--file", "broker.json", "--at", "1999-01-01 00:00")
        self.assertEqual(code, 1)


CRASH = r"""
import os, sys
sys.path.insert(0, %(broker)r)
import ticket
with ticket.atomic(%(state)r):
    ticket.apply_fill(%(pf)r, {"budget": 100000}, "TCS.NS", "buy", 5, 3000.0, "2026-12-01")
    os._exit(9)        # killed: the portfolio has the fill, the log does not
"""


class Crashes(InFolder):
    def setUp(self):
        InFolder.setUp(self)
        with self.lock():
            self.fill()
        self.good = (self.read(self.state), self.read(self.pf))

    def crash(self):
        r = subprocess.run([sys.executable, "-c", CRASH % {"broker": BROKER, "state": self.state, "pf": self.pf}], capture_output=True, text=True)
        self.assertEqual(r.returncode, 9, r.stderr)

    def test_a_fill_cut_off_half_way_is_rolled_back(self):
        self.crash()
        self.assertNotEqual(self.read(self.pf), self.good[1])          # the half that landed
        self.assertFalse(self.verify()["ok"] and not self.verify()["warnings"])
        with self.lock():
            pass
        self.assertEqual((self.read(self.state), self.read(self.pf)), self.good)
        self.assertIn("stopped part-way through a fill", self.notes[0])
        self.assertIn("../portfolio.json put back", self.notes[0])
        v = self.verify()
        self.assertTrue(v["ok"], v)
        self.assertEqual(v["warnings"], [])

    def test_a_kite_sync_cut_off_counts_each_fill_once(self):
        # the double count this prevents: Kite's fill in the portfolio, the process killed before the log, the
        # next sync adding it to the portfolio again
        trades = {"data": [{"trade_id": "T1", "order_id": "O1", "tradingsymbol": "TCS", "exchange": "NSE",
                            "transaction_type": "BUY", "quantity": 5, "average_price": 3000.0, "product": "MIS",
                            "fill_timestamp": "2026-12-01 10:01:00"}]}
        self.crash()
        with self.lock():
            added, _ = ticket.sync(trades, self.state, self.pf, CFG, ticket.parse_now("2026-12-01 10:02"))
        self.assertEqual(len(added), 1)
        pos = {p["ticker"]: p["shares"] for p in self.read(self.pf)["positions"]}
        self.assertEqual(pos, {"INFY.NS": 10.0, "TCS.NS": 5.0})

    def test_a_cut_off_fill_that_later_writes_built_on_is_kept(self):
        self.crash()
        # a writer that never took the lock builds on the half-written portfolio before anyone settles it
        with ledger.Ledger(self.sd) as lg:
            doc = self.read(self.pf)
            doc["note"] = "built on"
            lg.write(self.pf, doc, "test")
        with self.lock():
            pass
        self.assertEqual(self.read(self.pf)["positions"][-1]["ticker"], "TCS.NS")
        self.assertIn("later writes built on it: kept", self.notes[0])


if __name__ == "__main__":
    unittest.main()
