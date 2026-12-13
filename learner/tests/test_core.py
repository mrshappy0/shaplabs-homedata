import unittest
from datetime import date, datetime, timedelta

from zoneinfo import ZoneInfo

from homedata_learner.config import Params
from homedata_learner.data import Archive, Draw, mark_cold, occurrences, training_days
from homedata_learner.models import TrainingSet, get_model
from homedata_learner.models.tsb import TSB, tsb_probability
from homedata_learner.predict import NotReady, backtest, predict_day
from homedata_learner.scoring import score_day
from homedata_learner.synth import generate, to_sql
from homedata_learner.timeutil import UTC, day_bounds, slot_of, slot_start
from homedata_learner.windows import Window, build_windows

TZ = ZoneInfo("America/Denver")


def local(y, m, d, hh, mm, ss=0):
    return datetime(y, m, d, hh, mm, ss, tzinfo=TZ).astimezone(UTC)


def draw(y, m, d, hh, mm, seconds=120):
    s = local(y, m, d, hh, mm)
    return Draw(s, s + timedelta(seconds=seconds), 2.0)


class TestTimeAndSlots(unittest.TestCase):
    def test_slot_of_local_time(self):
        self.assertEqual(slot_of(local(2026, 12, 15, 6, 44), TZ), (date(2026, 12, 15), 26))
        self.assertEqual(slot_of(local(2026, 12, 15, 0, 0), TZ), (date(2026, 12, 15), 0))
        self.assertEqual(slot_of(local(2026, 12, 15, 23, 59), TZ), (date(2026, 12, 15), 95))

    def test_dst_days_are_23_and_25_hours(self):
        s, e = day_bounds(date(2026, 3, 8), TZ)
        self.assertEqual(e - s, timedelta(hours=23))
        s, e = day_bounds(date(2026, 11, 1), TZ)
        self.assertEqual(e - s, timedelta(hours=25))
        # slots are local wall-clock: 06:00 is still slot 24 on the DST day
        self.assertEqual(slot_start(date(2026, 11, 1), 24, TZ), local(2026, 11, 1, 6, 0))


class TestTSB(unittest.TestCase):
    def test_starts_as_running_mean_then_smooths(self):
        self.assertAlmostEqual(tsb_probability([True], 0.1), 1.0)
        self.assertAlmostEqual(tsb_probability([True, False], 0.1), 0.5)
        self.assertAlmostEqual(tsb_probability([True, False, True, True], 0.1), 0.75)
        # a habit that stops decays at rate beta once there is enough history
        p = tsb_probability([True] * 20 + [False] * 10, 0.1)
        self.assertLess(p, 0.4)
        self.assertGreater(p, 0.3)
        self.assertEqual(tsb_probability([], 0.1), 0.0)

    def test_learns_a_weekday_habit_and_spreads_to_neighbours(self):
        days = [date(2026, 11, 2) + timedelta(days=i) for i in range(28)]
        occ = {d: ({26} if d.isoweekday() <= 5 else {34}) for d in days}
        target = date(2026, 11, 30)  # a Monday
        p = TSB().predict(TrainingSet(target, days, occ, Archive([], set(days))))
        self.assertEqual(len(p), 96)
        self.assertGreater(p[26], 0.95)
        self.assertGreater(p[25], 0.4)  # neighbour borrows half
        self.assertLess(p[34], 0.05)  # the weekend habit doesn't leak into Mondays
        self.assertLess(p[60], 0.01)

    def test_no_history_means_no_windows(self):
        self.assertEqual(TSB().predict(TrainingSet(date(2026, 12, 1), [], {}, Archive([], set()))), [0.0] * 96)


class TestWindows(unittest.TestCase):
    def test_threshold_merge_lead_and_probability(self):
        probs = [0.0] * 96
        probs[26] = 0.6
        probs[28] = 0.5  # one cold slot between: merged
        probs[72] = 0.4
        probs[80] = 0.2  # below threshold
        ws = build_windows(probs, date(2026, 12, 15), Params(), TZ)
        self.assertEqual(len(ws), 2)
        self.assertEqual(ws[0].start, local(2026, 12, 15, 6, 25))  # 06:30 minus 5 min lead
        self.assertEqual(ws[0].end, local(2026, 12, 15, 7, 15))
        self.assertAlmostEqual(ws[0].probability, 1 - 0.4 * 0.5)
        self.assertEqual(ws[1].start, local(2026, 12, 15, 17, 55))
        self.assertEqual(ws[1].end, local(2026, 12, 15, 18, 15))

    def test_long_stretches_are_split(self):
        probs = [0.9] * 96
        ws = build_windows(probs, date(2026, 12, 15), Params(max_window_minutes=60), TZ)
        self.assertEqual(len(ws), 24)
        self.assertEqual(ws[0].end - ws[0].start, timedelta(minutes=65))

    def test_json_has_local_offset(self):
        w = Window(local(2026, 12, 15, 6, 25), local(2026, 12, 15, 7, 0), 0.71234)
        self.assertEqual(w.to_json(TZ), {"start": "2026-12-15T06:25:00-07:00", "end": "2026-12-15T07:00:00-07:00",
                                          "probability": 0.712})


class TestScoring(unittest.TestCase):
    def setUp(self):
        self.day = date(2026, 12, 15)
        draws = [
            draw(2026, 12, 15, 6, 40),  # cold, inside window -> hit
            draw(2026, 12, 15, 6, 50),  # 8 min after the first: warm pipes, not counted as a draw
            draw(2026, 12, 15, 7, 3),  # cold? no: within 20 min of the previous end
            draw(2026, 12, 15, 12, 0),  # cold, no window -> miss
            draw(2026, 12, 15, 18, 3),  # cold, 3 min after the window ended -> hit (tail)
            draw(2026, 12, 15, 20, 0, seconds=5),  # too short: ignored
        ]
        self.archive = Archive(mark_cold(draws, 20), {self.day}, presence=[
            (local(2026, 12, 15, 0, 1), "person.a", True),
            (local(2026, 12, 15, 21, 0), "person.a", False),
        ], day_stats={self.day: {"recirc_seconds": 90, "burner_seconds": 600, "gas_ccf": 0.5}})
        self.windows = [
            Window(local(2026, 12, 15, 6, 25), local(2026, 12, 15, 7, 0), 0.8),
            Window(local(2026, 12, 15, 17, 30), local(2026, 12, 15, 18, 0), 0.5),
            Window(local(2026, 12, 15, 21, 30), local(2026, 12, 15, 22, 0), 0.4),  # wasted, nobody home
        ]

    def test_scorecard(self):
        s = score_day(self.day, self.windows, self.archive, Params(), TZ)
        self.assertEqual((s["draws"], s["all_draws"], s["hits"], s["misses"]), (3, 5, 2, 1))
        self.assertEqual(s["wasted_windows"], 1)
        self.assertEqual(s["hit_rate"], 0.667)
        self.assertEqual(s["waste_rate"], 0.333)
        self.assertEqual(s["window_minutes"], 95.0)
        self.assertEqual((s["recirc_minutes"], s["burner_minutes"], s["gas_ccf"]), (1.5, 10.0, 0.5))
        self.assertEqual(s["presence_guard"], {"windows_skipped": 1, "wasted_avoided": 1, "hits_lost": 0})

    def test_no_presence_data_means_no_guard(self):
        self.archive.presence = []
        self.archive._presence_index = None
        self.assertIsNone(score_day(self.day, self.windows, self.archive, Params(), TZ)["presence_guard"])

    def test_empty_day(self):
        s = score_day(date(2026, 12, 16), [], self.archive, Params(), TZ)
        self.assertEqual((s["draws"], s["windows"], s["hit_rate"], s["waste_rate"]), (0, 0, None, None))


class TestHistory(unittest.TestCase):
    def test_training_days_skip_first_partial_unfinished_and_future(self):
        days = {date(2026, 12, 11) + timedelta(days=i) for i in range(10)}
        a = Archive([], days)
        now = local(2026, 12, 18, 21, 0)  # evening of the 18th: the 18th isn't finished
        got = training_days(a, date(2026, 12, 19), now, TZ)
        self.assertEqual(got, [date(2026, 12, d) for d in range(12, 18)])

    def test_not_ready_until_enough_days(self):
        archive, _ = generate(date(2026, 12, 11), 6, tz=TZ)
        with self.assertRaises(NotReady) as e:
            predict_day(archive, TSB(), date(2026, 12, 17), local(2026, 12, 17, 0, 0), Params(), TZ)
        self.assertEqual((e.exception.history_days, e.exception.needed), (5, 7))

    def test_occurrences_use_only_cold_draws(self):
        a = Archive(mark_cold([draw(2026, 12, 15, 6, 40), draw(2026, 12, 15, 6, 50)], 20), {date(2026, 12, 15)})
        self.assertEqual(occurrences(a, Params(), TZ), {date(2026, 12, 15): {26}})


class TestBacktest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.start = date(2026, 10, 1)
        cls.archive, cls.rows = generate(cls.start, 56, tz=TZ)
        cls.now = local(2026, 12, 1, 0, 0)

    def run_model(self, model_id):
        return backtest(self.archive, get_model(model_id), self.start, self.start + timedelta(days=55), self.now,
                        Params(), TZ)

    def test_tsb_learns_the_synthetic_routine(self):
        r = self.run_model("tsb")
        t = r["totals"]
        self.assertEqual(r["skipped_days"]["not_ready"], 8)  # first day partial + 7 days of history needed
        self.assertGreaterEqual(t["hit_rate"], 0.5)
        self.assertLessEqual(t["waste_rate"], 0.45)
        self.assertGreater(t["presence_guard"]["wasted_avoided"], 0)  # the away days

    def test_tsb_beats_last_week(self):
        tsb, naive = self.run_model("tsb")["totals"], self.run_model("last-week")["totals"]
        self.assertGreater(tsb["hit_rate"], naive["hit_rate"])
        self.assertLess(tsb["waste_rate"], naive["waste_rate"])

    def test_no_peeking_at_the_future(self):
        target = date(2026, 11, 10)
        before = predict_day(self.archive, TSB(), target, day_bounds(target, TZ)[0], Params(), TZ)
        changed = Archive(self.archive.draws + [draw(2026, 11, 10, 3, 0), draw(2026, 11, 20, 3, 0)],
                          self.archive.covered_days)
        after = predict_day(changed, TSB(), target, day_bounds(target, TZ)[0], Params(), TZ)
        self.assertEqual(before.probs, after.probs)

    def test_synth_sql_rows(self):
        sql = to_sql(self.rows)
        self.assertIn("INSERT INTO ha.states_raw", sql)
        self.assertEqual(sql.count("::timestamptz"), len(self.rows))
        self.assertNotIn("person.synth_a', 'home', 0", sql)


if __name__ == "__main__":
    unittest.main()
