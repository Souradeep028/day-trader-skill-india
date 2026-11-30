"""trader-broker's metrics.py and the scheduler's gap watch: a day the machine slept through (30 November 2026:
the lid closed on battery at 09:53, the Mac back at 13:11) is logged, alerted and reported, not just quiet."""

import datetime
import json
import os
import shutil
import tempfile
import unittest

from _load import load

sch = load("trader-broker", "scheduler")
metrics = sch.metrics
DT = datetime.datetime


class InFolder(unittest.TestCase):
    def setUp(self):
        self.old, self.d = os.getcwd(), tempfile.mkdtemp()
        os.chdir(self.d)
        os.makedirs(os.path.join("trader", "state"))

    def tearDown(self):
        os.chdir(self.old)
        shutil.rmtree(self.d)


class Missed(unittest.TestCase):
    def test_the_passes_whose_window_passed_while_nothing_ran(self):
        got = metrics.missed_between(DT(2026, 11, 30, 9, 53, 10), DT(2026, 11, 30, 13, 11))
        self.assertEqual((got[0], got[-1], len(got)), (DT(2026, 11, 30, 9, 56), DT(2026, 11, 30, 13, 6), 39))
        # a normal wait between passes misses none; nor does a night, or a weekend
        self.assertEqual(metrics.missed_between(DT(2026, 11, 30, 9, 51, 30), DT(2026, 11, 30, 9, 56)), [])
        self.assertEqual(metrics.missed_between(DT(2026, 11, 27, 15, 40), DT(2026, 11, 30, 8, 30)), [])

    def test_a_whole_day_away(self):
        self.assertEqual(len(metrics.missed_between(DT(2026, 11, 27, 15, 40), DT(2026, 12, 1, 8, 30))), 76)


class GapWatch(InFolder):
    def setUp(self):
        InFolder.setUp(self)
        self.sent, self.real = [], sch.notify
        sch.notify = lambda text, url=None: self.sent.append(text) or True

    def tearDown(self):
        sch.notify = self.real
        InFolder.tearDown(self)

    def test_a_sleep_through_the_session_is_logged_and_alerted(self):
        said = []
        gap = sch.note_gap({"alive": "2026-11-30 09:53:10"}, DT(2026, 11, 30, 13, 11), say=said.append)
        self.assertEqual(gap, {"from": "2026-11-30 09:53", "to": "2026-11-30 13:11", "missed": 39})
        self.assertTrue(self.sent[0].startswith("2026-11-30: nothing ran from 09:53 to 13:11 IST, 39 autopilot "
                                                "passes missed: the machine asleep, the scheduler stopped, or a job "
                                                "overran"), self.sent)
        self.assertTrue(said[0].startswith("13:11 IST 2026-11-30: nothing ran"))
        recs = metrics.read()
        self.assertEqual([(r["event"], r["missed"]) for r in recs], [("gap", 39)])

    def test_no_gap_no_alert(self):
        self.assertIsNone(sch.note_gap({"alive": "2026-11-30 09:51:40"}, DT(2026, 11, 30, 9, 56)))
        self.assertIsNone(sch.note_gap({}, DT(2026, 11, 30, 9, 56)))                 # the first run
        self.assertIsNone(sch.note_gap({"alive": "2026-11-28 12:00:00"}, DT(2026, 11, 28, 15, 0)))   # a Saturday
        self.assertEqual(self.sent, [])

    def test_a_holiday_misses_nothing(self):
        # 10 November 2026 is an NSE holiday (Diwali Balipratipada): the scheduler sleeping through it is fine
        self.assertIsNone(sch.note_gap({"alive": "2026-11-10 09:20:00"}, DT(2026, 11, 10, 15, 40)))


class Summary(InFolder):
    def test_the_day_in_numbers(self):
        day = DT(2026, 11, 30)
        for hhmm in ("09:16", "09:21", "09:26", "09:31", "09:36", "09:41", "09:46", "09:51", "13:11", "14:54"):
            t = DT.strptime("2026-11-30 " + hhmm, "%Y-%m-%d %H:%M")
            metrics.record("job", t, job="pass", seconds=6.5 if hhmm != "14:54" else 3600.0, exit=[0])
        metrics.record("gap", DT(2026, 11, 30, 13, 11), **{"from": "2026-11-30 09:53", "to": "2026-11-30 13:11",
                                                          "missed": 39})
        metrics.record("job", DT(2026, 11, 30, 16, 59), job="daily", seconds=40.0, exit=[0, 1])
        s = metrics.summary(metrics.read())["2026-11-30"]
        self.assertEqual((s["run"], s["due"], s["coverage"]), (10, 76, 0.132))
        self.assertEqual(s["failures"], [{"at": "16:59", "job": "daily", "exit": [0, 1]}])
        self.assertEqual(s["jobs"]["pass"], {"n": 10, "p50": 6.5, "p95": 3600.0, "max": 3600.0})
        self.assertEqual(metrics.day_line(s), "10 of 76 passes ran (13 %); nothing ran 09:53 to 13:11 (39 passes): "
                                              "the machine asleep (a closed lid on battery sleeps a Mac whatever "
                                              "caffeinate says), the scheduler stopped, or a job overran.")
        # today's passes are due only up to now
        now = DT(2026, 11, 30, 9, 40)
        self.assertEqual(metrics.summary(metrics.read(), now_ist=now)["2026-11-30"]["due"], 5)
        text = "\n".join(metrics.text(metrics.summary(metrics.read())))
        self.assertIn("failed: daily at 16:59 (exit [0, 1])", text)
        self.assertEqual(day.date().isoformat(), "2026-11-30")

    def test_the_daily_report_says_how_much_of_the_session_ran(self):
        daily = load("trader-broker", "daily")
        for hhmm in ("09:16", "09:21", "13:11"):
            metrics.record("job", DT.strptime("2026-11-30 " + hhmm, "%Y-%m-%d %H:%M"), job="pass", seconds=5,
                           exit=[0])
        metrics.record("gap", DT(2026, 11, 30, 13, 11), **{"from": "2026-11-30 09:23", "to": "2026-11-30 13:11",
                                                          "missed": 45})
        line = daily.autopilot_part({"date": "2026-11-30", "passes": 3, "last_pass": "13:11"}, "2026-11-30")
        self.assertIn("Coverage: 3 of 76 passes ran (4 %); nothing ran 09:23 to 13:11 (45 passes)", line)
        # no log for the day: the line is as it was
        self.assertNotIn("Coverage", daily.autopilot_part({"date": "2026-11-27", "passes": 3, "last_pass": "15:31"},
                                                          "2026-11-27"))

    def test_doctor_says_alerts_off_and_a_short_day(self):
        doctor = load("core", "doctor")
        with open(sch.STATE, "w") as fh:
            json.dump({"alive": "2026-11-30 20:30:00", "next": "2026-12-01 08:40", "alerts": "off"}, fh)
        metrics.record("job", DT(2026, 11, 30, 9, 16), job="pass", seconds=5, exit=[0])
        rows = {name: (level, detail) for level, name, detail in doctor.run(now_utc=DT(2026, 11, 30, 15, 0))}
        self.assertEqual(rows["alerts"][0], "WARN")
        self.assertIn("goes unnoticed", rows["alerts"][1])
        self.assertEqual(rows["coverage"], ("WARN", "2026-11-30: 1 of 76 passes ran (1 %)."))
        self.assertIn(rows.get("power", ("OK",))[0], ("OK", "WARN"))      # a Mac says; elsewhere no row

    def test_a_broken_line_is_skipped(self):
        with open(metrics.path_for("2026-11-30"), "w") as fh:
            fh.write('{"at": "2026-11-30T09:16:00", "event": "job", "job": "pass", "exit": [0]}\nnot json\n')
        self.assertEqual(len(metrics.read()), 1)

    def test_the_scheduler_logs_each_job(self):
        real_jobs, real_now, real_notify = dict(sch.JOBS), sch.ist_now, sch.notify
        sch.JOBS["morning"] = [[sch.PY, "-c", "print('brief')"]]
        sch.ist_now = lambda: DT(2026, 11, 30, 8, 41)
        sch.notify = lambda text, url=None: True
        try:
            sch.loop(once=True)
        finally:
            sch.JOBS.clear()
            sch.JOBS.update(real_jobs)
            sch.ist_now, sch.notify = real_now, real_notify
        recs = metrics.read()
        self.assertEqual([(r["event"], r["job"], r["exit"]) for r in recs], [("job", "morning", [0])])
        with open(sch.STATE) as fh:
            self.assertEqual(json.load(fh)["alerts"], "on" if os.environ.get("NOTIFY_URL") else "off")


if __name__ == "__main__":
    unittest.main()
