"""Parse sensor data, calculate metrics, and evaluate versioned rules.

No AWS dependencies or side effects: the same functions can be called from Lambda.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import operator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable


COLUMNS = (
    "t_ms", "speed", "accel_long_ms2", "accel_lat_ms2", "steering_deg",
    "speed_limit_kmh",
)
HEADERS = {
    "lesson_id", "student_id", "instructor_id", "car_id", "lesson_type",
    "started_at", "sample_rate_hz", "speed_unit", "uploaded_at", "firmware",
}
METRICS = {
    "duration_min", "distance_km", "avg_moving_speed_kmh", "pct_time_over_limit",
    "harsh_brake_count", "harsh_accel_count", "sharp_turn_count",
    "max_lateral_g", "lesson_score",
}
OPERATORS = {
    ">": operator.gt, ">=": operator.ge, "<": operator.lt,
    "<=": operator.le, "==": operator.eq, "!=": operator.ne,
}


class ValidationError(ValueError):
    """A malformed input, distinct from a valid lesson classified INVALID."""


def utc_time(value: str) -> datetime:
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValidationError("Invalid timestamp") from exc
    if result.utcoffset() is None or result.utcoffset().total_seconds() != 0:
        raise ValidationError("Timestamp must include a UTC offset")
    return result


@dataclass(frozen=True)
class Sample:
    t_ms: float
    speed_kmh: float
    accel_long_ms2: float
    accel_lat_ms2: float
    steering_deg: float
    speed_limit_kmh: float


@dataclass(frozen=True)
class Lesson:
    headers: dict[str, str]
    sample_rate_hz: float
    samples: tuple[Sample, ...]
    fingerprint: str


def parse_lesson(path: Path) -> Lesson:
    """Validate a lesson; normalize speed while preserving a content identity.

    The identity excludes uploaded_at, so an identical retry is a duplicate even
    when the upload timestamp and object filename change.
    """
    headers: dict[str, str] = {}
    samples: list[Sample] = []
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for line in stream:
            if not line.strip():
                continue
            if not line.startswith("#"):
                column_line = line
                break
            key, separator, value = line[1:].partition(":")
            key, value = key.strip(), value.strip()
            if not separator or not key or not value or key in headers:
                raise ValidationError("Malformed or duplicate header")
            headers[key] = value
        else:
            raise ValidationError("Missing CSV table")

        if not HEADERS <= headers.keys():
            raise ValidationError("Missing required headers")
        if headers["lesson_type"] not in {"REGULAR", "PRACTICE"}:
            raise ValidationError("Unknown lesson type")
        if headers["speed_unit"] not in {"kmh", "mph"}:
            raise ValidationError("Unknown speed unit")
        started_at = utc_time(headers["started_at"])
        if utc_time(headers["uploaded_at"]) < started_at:
            raise ValidationError("Upload precedes lesson start")
        try:
            rate = float(headers["sample_rate_hz"])
        except ValueError as exc:
            raise ValidationError("Invalid sample rate") from exc
        if not math.isfinite(rate) or rate != 50:
            raise ValidationError("This format requires a 50 Hz sample rate")
        if tuple(next(csv.reader([column_line]))) != COLUMNS:
            raise ValidationError("Unexpected CSV columns")

        digest = hashlib.sha256()
        identity = {k: v for k, v in headers.items() if k != "uploaded_at"}
        digest.update(json.dumps(identity, sort_keys=True).encode())
        speed_factor = 1.609344 if headers["speed_unit"] == "mph" else 1.0
        try:
            for row in csv.reader(stream, strict=True):
                if not row:
                    continue
                if len(row) != len(COLUMNS):
                    raise ValidationError("Wrong number of sample columns")
                try:
                    values = tuple(float(value) for value in row)
                except ValueError as exc:
                    raise ValidationError("Non-numeric sample") from exc
                if not all(math.isfinite(value) for value in values):
                    raise ValidationError("Non-finite sample")
                if values[1] < 0 or values[5] < 0:
                    raise ValidationError("Negative speed or speed limit")
                if not math.isclose(values[0], len(samples) * 1000 / rate,
                                    abs_tol=0.001, rel_tol=0):
                    raise ValidationError("Missing, repeated, or irregular sample time")
                digest.update(json.dumps(values).encode())
                samples.append(Sample(values[0], values[1] * speed_factor, *values[2:]))
        except csv.Error as exc:
            raise ValidationError("Malformed CSV") from exc

    if not samples:
        raise ValidationError("Empty lesson")
    return Lesson(headers, rate, tuple(samples), digest.hexdigest())


def event_count(conditions: Iterable[bool], minimum_run: int = 15,
                merge_gap: int = 50) -> int:
    """Count qualifying runs, merging when fewer than 50 samples separate them.

    Each run must independently qualify (>=15 samples); short spikes do not
    become events by merging. The gap is the number of non-qualifying samples.
    """
    count = 0
    run_start: int | None = None
    previous_end: int | None = None
    length = 0

    def finish(end: int) -> None:
        nonlocal count, previous_end
        if run_start is not None and end - run_start >= minimum_run:
            if previous_end is None or run_start - previous_end >= merge_gap:
                count += 1
            previous_end = end

    for index, condition in enumerate(conditions):
        length = index + 1
        if condition:
            if run_start is None:
                run_start = index
        elif run_start is not None:
            finish(index)
            run_start = None
    finish(length)
    return count


def compute_metrics(lesson: Lesson) -> dict[str, float | int]:
    rows, rate = lesson.samples, lesson.sample_rate_hz
    moving_speeds = [row.speed_kmh for row in rows if row.speed_kmh > 2]
    over_limit = sum(row.speed_kmh > row.speed_limit_kmh + 5 for row in rows)
    metrics: dict[str, float | int] = {
        "duration_min": len(rows) / rate / 60,
        "distance_km": math.fsum(row.speed_kmh / 3.6 for row in rows) / rate / 1000,
        "avg_moving_speed_kmh": (
            math.fsum(moving_speeds) / len(moving_speeds) if moving_speeds else 0.0
        ),
        "pct_time_over_limit": 100 * over_limit / len(rows),
        "harsh_brake_count": event_count(row.accel_long_ms2 <= -3.5 for row in rows),
        "harsh_accel_count": event_count(row.accel_long_ms2 >= 3.0 for row in rows),
        "sharp_turn_count": event_count(abs(row.accel_lat_ms2) >= 4.0 for row in rows),
        "max_lateral_g": max(abs(row.accel_lat_ms2) for row in rows) / 9.81,
    }
    score = (100 - 2 * metrics["pct_time_over_limit"]
             - 5 * metrics["harsh_brake_count"]
             - 3 * metrics["harsh_accel_count"] - 4 * metrics["sharp_turn_count"])
    metrics["lesson_score"] = max(0.0, min(100.0, score))
    return metrics


def validate_rules(rules: dict) -> None:
    def numeric(value: object) -> bool:
        return type(value) in (int, float) and math.isfinite(value)

    if not isinstance(rules, dict) or not isinstance(rules.get("version"), str):
        raise ValidationError("Rules require a version")
    if not rules["version"] or not numeric(rules.get("min_duration_min")):
        raise ValidationError("Invalid rule metadata")
    if rules["min_duration_min"] < 0:
        raise ValidationError("Negative minimum duration")
    for group in ("fail_if_any", "review_if_any"):
        if not isinstance(rules.get(group), list):
            raise ValidationError("Missing rule conditions")
        for condition in rules[group]:
            if (not isinstance(condition, dict)
                    or condition.get("metric") not in METRICS
                    or condition.get("op") not in OPERATORS
                    or not numeric(condition.get("value"))):
                raise ValidationError("Invalid rule condition")
    for name in ("STANDARD", "EXTENDED"):
        program = rules.get("programs", {}).get(name, {})
        if (type(program.get("lessons")) is not int or program["lessons"] <= 0
                or type(program.get("max_reviews")) is not int
                or program["max_reviews"] < 0):
            raise ValidationError("Invalid program configuration")


def load_rules(path: Path) -> dict:
    rules = json.loads(path.read_text(encoding="utf-8"))
    validate_rules(rules)
    return rules


def evaluate(metrics: dict[str, float | int], rules: dict) -> dict:
    """Apply INVALID > FAIL > REVIEW > PASS, retaining decisive conditions."""
    validate_rules(rules)
    if set(metrics) != METRICS or not all(math.isfinite(v) for v in metrics.values()):
        raise ValidationError("Invalid input metrics")
    if metrics["duration_min"] < rules["min_duration_min"]:
        return {"result": "INVALID", "reasons": [{
            "metric": "duration_min", "op": "<", "value": rules["min_duration_min"],
        }]}
    for group, result in (("fail_if_any", "FAIL"), ("review_if_any", "REVIEW")):
        matches = [dict(condition) for condition in rules[group]
                   if OPERATORS[condition["op"]](metrics[condition["metric"]],
                                                condition["value"])]
        if matches:
            return {"result": result, "reasons": matches}
    return {"result": "PASS", "reasons": []}


def apply_result(state: dict, lesson_type: str, result: str, score: float,
                 rules: dict) -> tuple[dict, str, str]:
    """Return a fresh state, state-effective result, and explanation.

    score_sum/count include only REGULAR PASS lessons processed by our system.
    Historical lessons_completed must never be used as the score denominator.
    """
    after = dict(state)
    if state["status"] != "ACTIVE":
        return after, result, "student_not_active"
    if result == "INVALID":
        return after, result, "invalid_lesson"
    if result == "REVIEW":
        after["review_count"] += 1
        if after["review_count"] > rules["programs"][state["program"]]["max_reviews"]:
            result = "FAIL"
        else:
            after["next_lesson_type"] = "PRACTICE"
            return after, result, "review_requires_practice"
    if result == "FAIL":
        if state["program"] == "STANDARD":
            after.update(program="EXTENDED", review_count=0)
            return after, result, "moved_to_extended"
        after["status"] = "INSTRUCTOR_REVIEW"
        return after, result, "requires_instructor_review"
    if result != "PASS":
        raise ValidationError("Unknown result")
    after["next_lesson_type"] = "REGULAR"
    if lesson_type == "REGULAR":
        after["lessons_completed"] += 1
        after["regular_pass_score_sum"] += score
        after["regular_pass_score_count"] += 1
        if after["lessons_completed"] >= rules["programs"][after["program"]]["lessons"]:
            after["status"] = "COMPLETED"
            after["final_score"] = (after["regular_pass_score_sum"]
                                    / after["regular_pass_score_count"])
    return after, result, "passed_regular" if lesson_type == "REGULAR" else "passed_practice"
