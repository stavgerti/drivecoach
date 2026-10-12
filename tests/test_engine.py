import copy
import json
import tempfile
import unittest
from pathlib import Path

from drivecoach.engine import (
    Lesson, Sample, ValidationError, apply_result, compute_metrics,
    evaluate, event_count, load_rules, parse_lesson, validate_rules,
)
from drivecoach.__main__ import simulate


RULES = {
    "version": "test-v1", "min_duration_min": 15,
    "fail_if_any": [
        {"metric": "pct_time_over_limit", "op": ">", "value": 15},
        {"metric": "harsh_brake_count", "op": ">=", "value": 6},
        {"metric": "max_lateral_g", "op": ">", "value": 0.65},
    ],
    "review_if_any": [
        {"metric": "pct_time_over_limit", "op": ">", "value": 5},
        {"metric": "harsh_brake_count", "op": ">=", "value": 3},
        {"metric": "harsh_accel_count", "op": ">=", "value": 4},
        {"metric": "sharp_turn_count", "op": ">=", "value": 3},
    ],
    "programs": {"STANDARD": {"lessons": 12, "max_reviews": 2},
                 "EXTENDED": {"lessons": 18, "max_reviews": 2}},
}


def state(**changes):
    result = {"program": "STANDARD", "lessons_completed": 9, "review_count": 0,
              "next_lesson_type": "REGULAR", "status": "ACTIVE", "final_score": None,
              "regular_pass_score_sum": 0.0, "regular_pass_score_count": 0}
    result.update(changes)
    return result


def metrics(**changes):
    result = compute_metrics(Lesson({}, 50, (Sample(0, 36, 0, 0, 0, 50),), ""))
    result["duration_min"] = 15
    result.update(changes)
    return result


def lesson_text(*, unit="kmh", upload="2026-10-05T08:27:00Z", speed="36", time="0"):
    return ("# lesson_id: L-1\n# student_id: S-1\n# instructor_id: I-1\n"
            "# car_id: CAR-1\n# lesson_type: REGULAR\n"
            "# started_at: 2026-10-05T08:00:00Z\n# sample_rate_hz: 50\n"
            f"# speed_unit: {unit}\n# uploaded_at: {upload}\n# firmware: test\n"
            "t_ms,speed,accel_long_ms2,accel_lat_ms2,steering_deg,speed_limit_kmh\n"
            f"{time},{speed},0,0,0,50\n")


class EventTests(unittest.TestCase):
    def test_minimum_run_and_end_of_file(self):
        self.assertEqual(event_count([True] * 14), 0)
        self.assertEqual(event_count([True] * 15), 1)
        self.assertEqual(event_count([False] * 4 + [True] * 200), 1)

    def test_gap_boundary_and_transitive_merge(self):
        for gap, expected in ((49, 1), (50, 2), (51, 2)):
            with self.subTest(gap=gap):
                flags = [True] * 15 + [False] * gap + [True] * 15
                self.assertEqual(event_count(flags), expected)
        flags = ([True] * 15 + [False] * 49) * 3 + [True] * 15
        self.assertEqual(event_count(flags), 1)

    def test_short_spikes_do_not_qualify(self):
        self.assertEqual(event_count([True] * 8 + [False] + [True] * 8), 0)

    def test_empty_and_short_spike_between_qualified_runs(self):
        self.assertEqual(event_count(iter(())), 0)
        flags = [True] * 15 + [False] * 30 + [True] * 14 + [False] * 30 + [True] * 15
        self.assertEqual(event_count(iter(flags)), 2)


class MetricTests(unittest.TestCase):
    def test_known_constant_speed_trip(self):
        rows = tuple(Sample(i * 20, 36, 0, 0, 0, 50) for i in range(3000))
        actual = compute_metrics(Lesson({}, 50, rows, ""))
        self.assertAlmostEqual(actual["duration_min"], 1)
        self.assertAlmostEqual(actual["distance_km"], 0.6)
        self.assertEqual(actual["avg_moving_speed_kmh"], 36)
        self.assertEqual(actual["lesson_score"], 100)

    def test_stationary_and_strict_thresholds(self):
        stationary = compute_metrics(Lesson({}, 50, (Sample(0, 0, 0, 0, 0, 50),), ""))
        self.assertEqual(stationary["avg_moving_speed_kmh"], 0)
        rows = (Sample(0, 2, 0, 0, 0, 0), Sample(20, 55, 0, 0, 0, 50),
                Sample(40, 56, 0, 0, 0, 50))
        actual = compute_metrics(Lesson({}, 50, rows, ""))
        self.assertAlmostEqual(actual["pct_time_over_limit"], 100 / 3)
        self.assertEqual(actual["avg_moving_speed_kmh"], 55.5)

    def test_inclusive_event_thresholds_and_score_clamp(self):
        rows = tuple(Sample(i * 20, 90, -3.5, -4.0, 0, 50) for i in range(15))
        actual = compute_metrics(Lesson({}, 50, rows, ""))
        self.assertEqual(actual["harsh_brake_count"], 1)
        self.assertEqual(actual["sharp_turn_count"], 1)
        self.assertAlmostEqual(actual["max_lateral_g"], 4 / 9.81)
        self.assertEqual(actual["lesson_score"], 0)


class ParsingTests(unittest.TestCase):
    def parse(self, content):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lesson.csv"
            path.write_text(content, encoding="utf-8")
            return parse_lesson(path)

    def test_mph_conversion(self):
        lesson = self.parse(lesson_text(unit="mph", speed="60"))
        self.assertAlmostEqual(lesson.samples[0].speed_kmh, 96.56064)

    def test_retry_identity_ignores_only_upload_time(self):
        original = self.parse(lesson_text())
        retry = self.parse(lesson_text(upload="2026-10-05T08:41:12Z"))
        conflict = self.parse(lesson_text(speed="37"))
        self.assertEqual(original.fingerprint, retry.fingerprint)
        self.assertNotEqual(original.fingerprint, conflict.fingerprint)

    def test_rejects_bad_inputs(self):
        contents = [lesson_text(unit="unknown"), lesson_text(speed="NaN"),
                    lesson_text(speed="inf"), lesson_text(speed="-1"),
                    lesson_text(time="20"), lesson_text() + "0,36,0,0,0,50\n",
                    lesson_text().replace("# sample_rate_hz: 50", "# sample_rate_hz: 0"),
                    lesson_text().replace("# car_id: CAR-1\n", ""),
                    lesson_text().replace("0,36,0,0,0,50\n", ""),
                    lesson_text().replace("0,36,0,0,0,50", "0,36,0")]
        for content in contents:
            with self.subTest(content=content), self.assertRaises(ValidationError):
                self.parse(content)


class RuleTests(unittest.TestCase):
    def test_configuration_is_validated_at_load(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rules.json"
            path.write_text(json.dumps(RULES), encoding="utf-8")
            self.assertEqual(load_rules(path), RULES)
            bad_rules = copy.deepcopy(RULES)
            bad_rules["fail_if_any"][0]["op"] = "execute"
            path.write_text(json.dumps(bad_rules), encoding="utf-8")
            with self.assertRaises(ValidationError):
                load_rules(path)

    def test_priority(self):
        self.assertEqual(evaluate(metrics(duration_min=14.99, harsh_brake_count=6),
                                  RULES)["result"], "INVALID")
        self.assertEqual(evaluate(metrics(harsh_brake_count=6, sharp_turn_count=3),
                                  RULES)["result"], "FAIL")

    def test_exact_boundaries(self):
        for changes, expected in (({}, "PASS"), ({"pct_time_over_limit": 5}, "PASS"),
                                  ({"pct_time_over_limit": 5.01}, "REVIEW"),
                                  ({"pct_time_over_limit": 15}, "REVIEW"),
                                  ({"pct_time_over_limit": 15.01}, "FAIL"),
                                  ({"harsh_brake_count": 3}, "REVIEW"),
                                  ({"max_lateral_g": 0.65}, "PASS")):
            with self.subTest(changes=changes):
                self.assertEqual(evaluate(metrics(**changes), RULES)["result"], expected)

    def test_rules_are_configuration(self):
        updated = copy.deepcopy(RULES)
        updated["review_if_any"][0]["value"] = 7
        self.assertEqual(evaluate(metrics(pct_time_over_limit=6), RULES)["result"], "REVIEW")
        self.assertEqual(evaluate(metrics(pct_time_over_limit=6), updated)["result"], "PASS")
        updated["review_if_any"][0]["op"] = "execute"
        with self.assertRaises(ValidationError):
            validate_rules(updated)


class StateTests(unittest.TestCase):
    def test_completion_averages_only_passes_in_this_system(self):
        current = state(lessons_completed=10)
        current, _, _ = apply_result(current, "REGULAR", "PASS", 80, RULES)
        current, _, _ = apply_result(current, "PRACTICE", "PASS", 100, RULES)
        self.assertEqual(current["lessons_completed"], 11)
        current, _, _ = apply_result(current, "REGULAR", "PASS", 90, RULES)
        self.assertEqual(current["status"], "COMPLETED")
        self.assertEqual(current["final_score"], 85)
        frozen, _, _ = apply_result(current, "REGULAR", "FAIL", 0, RULES)
        self.assertEqual(frozen, current)

    def test_review_escalation_and_both_failure_paths(self):
        current = state(review_count=1, lessons_completed=6)
        current, result, _ = apply_result(current, "REGULAR", "REVIEW", 70, RULES)
        self.assertEqual((result, current["review_count"], current["next_lesson_type"]),
                         ("REVIEW", 2, "PRACTICE"))
        current, result, _ = apply_result(current, "PRACTICE", "REVIEW", 70, RULES)
        self.assertEqual(result, "FAIL")
        self.assertEqual((current["program"], current["review_count"],
                          current["lessons_completed"]), ("EXTENDED", 0, 6))
        current, _, _ = apply_result(current, "REGULAR", "FAIL", 0, RULES)
        self.assertEqual(current["status"], "INSTRUCTOR_REVIEW")

    def test_invalid_and_inactive_do_not_mutate_input(self):
        for original, result in ((state(), "INVALID"),
                                 (state(status="INSTRUCTOR_REVIEW"), "REVIEW")):
            snapshot = dict(original)
            after, _, _ = apply_result(original, "REGULAR", result, 50, RULES)
            self.assertEqual(after, original)
            self.assertEqual(original, snapshot)


class SimulationTests(unittest.TestCase):
    def setup_data(self, directory):
        root = Path(directory)
        (root / "lessons").mkdir()
        (root / "students.csv").write_text(
            "student_id,program,lessons_completed,review_count,next_lesson_type,status\n"
            "S-1,STANDARD,9,0,REGULAR,ACTIVE\n", encoding="utf-8")
        return root

    def test_identical_retry_is_applied_once_and_conflict_is_quarantined(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.setup_data(directory)
            (root / "lessons" / "a.csv").write_text(lesson_text(), encoding="utf-8")
            retry = root / "lessons" / "b.csv"
            retry.write_text(lesson_text(upload="2026-10-05T08:41:12Z"), encoding="utf-8")
            report = simulate(root, RULES)
            self.assertEqual((len(report["lessons"]), len(report["duplicates"])), (1, 1))
            retry.write_text(lesson_text(speed="37"), encoding="utf-8")
            report = simulate(root, RULES)
            self.assertEqual(len(report["errors"]), 1)
            self.assertEqual(report["lessons"], [])
            self.assertEqual(report["students"]["S-1"]["lessons_completed"], 9)

    def test_start_time_order_and_audit_after_completion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.setup_data(directory)
            students = root / "students.csv"
            students.write_text(students.read_text().replace(
                "S-1,STANDARD,9", "S-1,STANDARD,11"), encoding="utf-8")
            later = lesson_text(speed="90").replace("L-1", "L-2").replace(
                "2026-10-05", "2026-10-06")
            # Filename order is the reverse of lesson start order.
            (root / "lessons" / "a.csv").write_text(later, encoding="utf-8")
            (root / "lessons" / "b.csv").write_text(lesson_text(), encoding="utf-8")
            short_rules = copy.deepcopy(RULES)
            short_rules["min_duration_min"] = 0
            report = simulate(root, short_rules)
            self.assertEqual([x["lesson_id"] for x in report["lessons"]], ["L-1", "L-2"])
            self.assertEqual(report["students"]["S-1"]["status"], "COMPLETED")
            self.assertEqual(report["lessons"][1]["rule_result"], "FAIL")
            self.assertFalse(report["lessons"][1]["state_changed"])
            self.assertEqual(report["lessons"][1]["state_reason"], "student_not_active")
            self.assertIn("evaluated_at", report["lessons"][0])
            self.assertIn("rules_digest", report["lessons"][0])


if __name__ == "__main__":
    unittest.main()
