import csv
import json
import random
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
import core  # noqa: E402

DATA = ROOT / "sample_data"
RULES = core.load_rules((DATA / "rules_v1.json").read_text())


def lesson_text(unit="kmh", upload="2026-10-05T08:27:00Z", speed="36", samples=1):
    head = (f"# lesson_id: L-1\n# student_id: S-1\n# instructor_id: I-1\n# car_id: C-1\n"
            f"# lesson_type: REGULAR\n# started_at: 2026-10-05T08:00:00Z\n"
            f"# sample_rate_hz: 50\n# speed_unit: {unit}\n# uploaded_at: {upload}\n"
            f"# firmware: test\n{','.join(core.COLUMNS)}\n")
    return head + f"0,{speed},0,0,0,50\n" * samples


def metrics(**changes):
    base = {name: 0 for name in core.METRICS}
    base["duration_min"] = 20
    return {**base, **changes}


def state(**changes):
    return {**core.initial_state({
        "program": "STANDARD", "lessons_completed": "9", "review_count": "0",
        "next_lesson_type": "REGULAR", "status": "ACTIVE"}), **changes}


class EventTests(unittest.TestCase):
    def test_minimum_run(self):
        self.assertEqual(core.count_events([True] * 14), 0)
        self.assertEqual(core.count_events([True] * 15), 1)

    def test_runs_less_than_50_apart_merge_and_short_spikes_are_ignored(self):
        for gap, expected in ((49, 1), (50, 2)):
            self.assertEqual(core.count_events([True] * 15 + [False] * gap + [True] * 15),
                             expected)
        self.assertEqual(core.count_events(([True] * 15 + [False] * 49) * 3 + [True] * 15), 1)
        self.assertEqual(core.count_events([True] * 15 + [False] * 30 + [True] * 14
                                           + [False] * 30 + [True] * 15), 2)


class MetricTests(unittest.TestCase):
    def test_constant_speed_trip(self):
        headers, rows = core.parse_lesson(lesson_text(speed="36", samples=3000))
        m = core.compute_metrics(headers, rows)
        self.assertAlmostEqual(m["duration_min"], 1)
        self.assertAlmostEqual(m["distance_km"], 0.6)
        self.assertEqual(m["avg_moving_speed_kmh"], 36)
        self.assertEqual(m["lesson_score"], 100)

    def test_mph_is_converted_and_limit_is_strict(self):
        headers, rows = core.parse_lesson(lesson_text(unit="mph", speed="60"))
        self.assertAlmostEqual(rows[0][1] * core.MPH_TO_KMH, 96.56064)
        m = core.compute_metrics(headers, rows)
        self.assertEqual(m["pct_time_over_limit"], 100)  # 96.6 > 50 + 5
        headers, rows = core.parse_lesson(lesson_text(speed="55"))
        self.assertEqual(core.compute_metrics(headers, rows)["pct_time_over_limit"], 0)


class ParseTests(unittest.TestCase):
    def test_rejects_malformed_files(self):
        good = lesson_text()
        for bad in (good.replace("kmh", "knots"), lesson_text(speed="NaN"),
                    lesson_text(speed="-1"), good.replace("# car_id: C-1\n", ""),
                    good.replace("# sample_rate_hz: 50", "# sample_rate_hz: 25"),
                    good.replace("0,36,0,0,0,50\n", ""), good + "0,36,0\n"):
            with self.assertRaises(core.BadLesson):
                core.parse_lesson(bad)

    def test_fingerprint_ignores_only_uploaded_at(self):
        a = core.fingerprint(lesson_text())
        self.assertEqual(a, core.fingerprint(lesson_text(upload="2026-10-05T09:00:00Z")))
        self.assertNotEqual(a, core.fingerprint(lesson_text(speed="37")))


class RuleTests(unittest.TestCase):
    def test_priority_and_boundaries(self):
        cases = [(dict(duration_min=14.99, harsh_brake_count=6), "INVALID"),
                 (dict(harsh_brake_count=6, sharp_turn_count=3), "FAIL"),
                 ({}, "PASS"), (dict(pct_time_over_limit=5), "PASS"),
                 (dict(pct_time_over_limit=5.01), "REVIEW"),
                 (dict(pct_time_over_limit=15.01), "FAIL"),
                 (dict(max_lateral_g=0.65), "PASS"), (dict(harsh_accel_count=4), "REVIEW")]
        for changes, expected in cases:
            self.assertEqual(core.evaluate(metrics(**changes), RULES)[0], expected, changes)

    def test_rules_file_is_validated(self):
        rules = json.loads((DATA / "rules_v1.json").read_text())
        rules["fail_if_any"][0]["op"] = "__import__"
        with self.assertRaises(ValueError):
            core.load_rules(json.dumps(rules))
        with self.assertRaises(ValueError):
            core.load_rules("{}")


class RulesVersionTests(unittest.TestCase):
    V1 = {**RULES, "version": "v1", "effective_from": "2026-10-01"}
    V2 = {**RULES, "version": "v2", "effective_from": "2026-11-01"}

    def test_picks_the_latest_rules_in_force_on_the_lesson_day(self):
        for started_at, expected in (("2026-10-01T00:00:00Z", "v1"), ("2026-10-31T23:59:59Z", "v1"),
                                     ("2026-11-01T00:00:00Z", "v2"), ("2027-01-01T08:00:00Z", "v2")):
            self.assertEqual(core.pick_rules([self.V2, self.V1], started_at)["version"], expected)
        with self.assertRaises(core.BadLesson):
            core.pick_rules([self.V1, self.V2], "2026-09-30T23:59:59Z")

    def test_effective_from_must_be_a_plain_date(self):
        for bad in ("01/10/2026", "2026-1-1", "20261001", 20261001, ""):
            rules = json.loads((DATA / "rules_v1.json").read_text())
            rules["effective_from"] = bad
            with self.assertRaises(ValueError):
                core.load_rules(json.dumps(rules))


class RebuildTests(unittest.TestCase):
    def history(self, student_id):
        out = []
        for path in (DATA / "lessons").rglob("*.csv"):
            h, rows = core.parse_lesson(path.read_text(encoding="utf-8"))
            if h["student_id"] == student_id and "retry" not in path.name:
                m = core.compute_metrics(h, rows)
                result = core.evaluate(m, RULES)[0]
                if result != "INVALID":
                    out.append({"lesson_id": h["lesson_id"], "started_at": h["started_at"],
                                "lesson_type": h["lesson_type"], "result": result,
                                "score": m["lesson_score"]})
        return out

    def test_order_of_the_history_does_not_matter(self):
        with (DATA / "students_progress.csv").open(encoding="utf-8") as f:
            initial = {r["student_id"]: core.initial_state(r) for r in csv.DictReader(f)}
        for student_id in initial:
            history = self.history(student_id)
            expected, _ = core.rebuild_state(initial[student_id], history, [RULES])
            for seed in range(5):
                shuffled = random.Random(seed).sample(history, len(history))
                self.assertEqual(core.rebuild_state(initial[student_id], shuffled, [RULES])[0],
                                 expected, student_id)

    def test_times_with_other_offsets_sort_by_the_real_moment(self):
        early, late = "2026-10-05T09:30:00+02:00", "2026-10-05T08:00:00Z"  # 07:30 UTC, 08:00 UTC
        self.assertLess(core.utc_time(early), core.utc_time(late))


class StateTests(unittest.TestCase):
    def test_completion_averages_regular_passes_only(self):
        s = state(lessons_completed=10)
        s, _ = core.apply_result(s, "REGULAR", "PASS", 80, RULES)
        s, _ = core.apply_result(s, "PRACTICE", "PASS", 100, RULES)
        self.assertEqual(s["lessons_completed"], 11)
        s, _ = core.apply_result(s, "REGULAR", "PASS", 90, RULES)
        self.assertEqual((s["status"], s["final_score"]), ("COMPLETED", 85))
        self.assertEqual(core.apply_result(s, "REGULAR", "FAIL", 0, RULES)[0], s)

    def test_review_escalates_to_fail_then_instructor_review(self):
        s = state(review_count=1, lessons_completed=6)
        s, result = core.apply_result(s, "REGULAR", "REVIEW", 70, RULES)
        self.assertEqual((result, s["review_count"], s["next_lesson_type"]),
                         ("REVIEW", 2, "PRACTICE"))
        s, result = core.apply_result(s, "PRACTICE", "REVIEW", 70, RULES)
        self.assertEqual((result, s["program"], s["review_count"], s["lessons_completed"]),
                         ("FAIL", "EXTENDED", 0, 6))
        s, _ = core.apply_result(s, "REGULAR", "FAIL", 0, RULES)
        self.assertEqual(s["status"], "INSTRUCTOR_REVIEW")

    def test_invalid_changes_nothing_and_input_is_not_mutated(self):
        s = state()
        before = dict(s)
        self.assertEqual(core.apply_result(s, "REGULAR", "INVALID", 0, RULES)[0], before)
        self.assertEqual(s, before)

    def test_initial_state_drops_personal_data(self):
        row = {"student_id": "S-1", "full_name": "X", "national_id": "1", "phone": "2",
               "program": "STANDARD", "lessons_completed": "9", "review_count": "0",
               "next_lesson_type": "REGULAR", "status": "ACTIVE"}
        self.assertNotIn("full_name", core.initial_state(row))
        self.assertNotIn("national_id", core.initial_state(row))


class SampleDataTests(unittest.TestCase):
    """Runs the 16 supplied files and checks every lesson and final student state."""

    def test_supplied_data(self):
        with (DATA / "students_progress.csv").open(encoding="utf-8") as f:
            states = {r["student_id"]: core.initial_state(r) for r in csv.DictReader(f)}
        lessons = {}  # lesson_id -> (headers, rows, fingerprint)
        for path in sorted((DATA / "lessons").rglob("*.csv")):
            text = path.read_text(encoding="utf-8")
            headers, rows = core.parse_lesson(text)
            fp = core.fingerprint(text)
            seen = lessons.setdefault(headers["lesson_id"], (headers, rows, fp))
            self.assertEqual(seen[2], fp, "retry must be identical to the original")
        self.assertEqual(len(lessons), 15)

        outcome = {}
        for lesson_id, (h, rows, _) in sorted(lessons.items(),
                                              key=lambda kv: kv[1][0]["started_at"]):
            m = core.compute_metrics(h, rows)
            result, _ = core.evaluate(m, RULES)
            states[h["student_id"]], _ = core.apply_result(
                states[h["student_id"]], h["lesson_type"], result, m["lesson_score"], RULES)
            outcome[lesson_id] = (result, round(m["lesson_score"], 2))

        self.assertEqual(outcome, {
            "L-1001": ("PASS", 90.44), "L-1002": ("PASS", 88.19), "L-1003": ("PASS", 90.57),
            "L-1004": ("PASS", 91.74), "L-1005": ("REVIEW", 72.0), "L-1006": ("PASS", 91.42),
            "L-1007": ("REVIEW", 60.72), "L-1008": ("PASS", 91.83),
            "L-1009": ("REVIEW", 68.61), "L-1010": ("FAIL", 34.91), "L-1011": ("PASS", 90.52),
            "L-1012": ("REVIEW", 65.29), "L-1013": ("PASS", 86.77),
            "L-1014": ("INVALID", 13.77), "L-1015": ("FAIL", 49.91)})
        final = {k: (v["program"], v["lessons_completed"], v["review_count"], v["status"])
                 for k, v in states.items()}
        self.assertEqual(final, {
            "S-001": ("STANDARD", 12, 0, "COMPLETED"),
            "S-002": ("STANDARD", 5, 2, "ACTIVE"),
            "S-003": ("EXTENDED", 7, 0, "ACTIVE"),
            "S-004": ("EXTENDED", 10, 2, "INSTRUCTOR_REVIEW")})
        self.assertAlmostEqual(states["S-001"]["final_score"], 89.73, places=2)


if __name__ == "__main__":
    unittest.main()
