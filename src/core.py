"""DriveCoach core: parse a lesson, compute metrics, apply rules, update student state.

Pure functions, standard library only, no AWS.
"""

import csv
import hashlib
import json
import math
import operator
from datetime import datetime
from itertools import groupby

COLUMNS = ["t_ms", "speed", "accel_long_ms2", "accel_lat_ms2", "steering_deg",
           "speed_limit_kmh"]
HEADERS = {"lesson_id", "student_id", "instructor_id", "car_id", "lesson_type",
           "started_at", "sample_rate_hz", "speed_unit", "uploaded_at", "firmware"}
METRICS = {"duration_min", "distance_km", "avg_moving_speed_kmh", "pct_time_over_limit",
           "harsh_brake_count", "harsh_accel_count", "sharp_turn_count",
           "max_lateral_g", "lesson_score"}
OPS = {">": operator.gt, ">=": operator.ge, "<": operator.lt,
       "<=": operator.le, "==": operator.eq, "!=": operator.ne}
MPH_TO_KMH = 1.609344


class BadLesson(ValueError):
    """The file is malformed; distinct from a valid lesson whose result is INVALID."""


def _num(value):
    try:
        number = float(value)
    except ValueError:
        raise BadLesson("non-numeric value") from None
    if not math.isfinite(number):
        raise BadLesson("non-finite value")
    return number


def parse_lesson(text):
    """Return (headers, rows); each row is [t_ms, speed, long, lat, steering, limit]."""
    lines = text.lstrip("﻿").splitlines()
    headers, i = {}, 0
    while i < len(lines) and lines[i].startswith("#"):
        key, sep, value = lines[i][1:].partition(":")
        key, value = key.strip(), value.strip()
        if not sep or not key or not value or key in headers:
            raise BadLesson("malformed or duplicate header")
        headers[key] = value
        i += 1
    if not HEADERS <= headers.keys():
        raise BadLesson("missing headers")
    if headers["lesson_type"] not in ("REGULAR", "PRACTICE"):
        raise BadLesson("unknown lesson_type")
    if headers["speed_unit"] not in ("kmh", "mph"):
        raise BadLesson("unknown speed_unit")
    if _num(headers["sample_rate_hz"]) != 50:  # event thresholds are counted in samples
        raise BadLesson("only 50 Hz is supported")
    try:
        datetime.fromisoformat(headers["started_at"].replace("Z", "+00:00"))
    except ValueError:
        raise BadLesson("invalid started_at") from None
    if lines[i:i + 1] != [",".join(COLUMNS)]:
        raise BadLesson("unexpected CSV columns")

    rows = []
    for raw in csv.reader(lines[i + 1:]):
        if not raw:
            continue
        if len(raw) != len(COLUMNS):
            raise BadLesson("wrong number of columns")
        row = [_num(value) for value in raw]
        if row[1] < 0 or row[5] < 0:
            raise BadLesson("negative speed or speed limit")
        rows.append(row)
    if not rows:
        raise BadLesson("no samples")
    return headers, rows


def fingerprint(text):
    """Content hash that ignores uploaded_at, so a retry matches the original."""
    kept = [line for line in text.splitlines()
            if not (line.startswith("#") and line[1:].strip().startswith("uploaded_at"))]
    return hashlib.sha256("\n".join(kept).encode()).hexdigest()


def count_events(flags, min_run=15, merge_gap=50):
    """Count runs of >= min_run True samples; runs less than merge_gap apart are one."""
    count = position = 0
    last_end = None
    for hit, run in groupby(flags):
        length = len(list(run))
        if hit and length >= min_run:
            if last_end is None or position - last_end >= merge_gap:
                count += 1
            last_end = position + length
        position += length
    return count


def compute_metrics(headers, rows):
    rate = float(headers["sample_rate_hz"])
    factor = MPH_TO_KMH if headers["speed_unit"] == "mph" else 1.0
    speeds = [row[1] * factor for row in rows]
    moving = [s for s in speeds if s > 2]
    over = sum(s > row[5] + 5 for s, row in zip(speeds, rows))
    m = {
        "duration_min": len(rows) / rate / 60,
        "distance_km": math.fsum(s / 3.6 for s in speeds) / rate / 1000,
        "avg_moving_speed_kmh": math.fsum(moving) / len(moving) if moving else 0.0,
        "pct_time_over_limit": 100 * over / len(rows),
        "harsh_brake_count": count_events(row[2] <= -3.5 for row in rows),
        "harsh_accel_count": count_events(row[2] >= 3.0 for row in rows),
        "sharp_turn_count": count_events(abs(row[3]) >= 4.0 for row in rows),
        "max_lateral_g": max(abs(row[3]) for row in rows) / 9.81,
    }
    score = (100 - 2 * m["pct_time_over_limit"] - 5 * m["harsh_brake_count"]
             - 3 * m["harsh_accel_count"] - 4 * m["sharp_turn_count"])
    m["lesson_score"] = max(0.0, min(100.0, score))
    return m


def load_rules(text):
    """Parse a rules file and reject anything that evaluate() could not run safely."""
    rules = json.loads(text)

    def check(ok):
        if not ok:
            raise ValueError("invalid rules file")

    def is_number(value):
        return type(value) in (int, float) and math.isfinite(value)

    try:
        check(isinstance(rules["version"], str) and rules["version"])
        check(is_number(rules["min_duration_min"]))
        for group in ("fail_if_any", "review_if_any"):
            for c in rules[group]:
                check(c["metric"] in METRICS and c["op"] in OPS and is_number(c["value"]))
        for name in ("STANDARD", "EXTENDED"):
            program = rules["programs"][name]
            check(type(program["lessons"]) is int and program["lessons"] > 0)
            check(type(program["max_reviews"]) is int and program["max_reviews"] >= 0)
    except (KeyError, TypeError):
        raise ValueError("invalid rules file") from None
    return rules


def evaluate(metrics, rules):
    """INVALID > FAIL > REVIEW > PASS. Returns (result, matched conditions)."""
    if metrics["duration_min"] < rules["min_duration_min"]:
        return "INVALID", [{"metric": "duration_min", "op": "<",
                            "value": rules["min_duration_min"]}]
    for group, result in (("fail_if_any", "FAIL"), ("review_if_any", "REVIEW")):
        hits = [c for c in rules[group]
                if OPS[c["op"]](metrics[c["metric"]], c["value"])]
        if hits:
            return result, hits
    return "PASS", []


def initial_state(row):
    """Starting state from a students.csv row; personal fields are not copied."""
    return {
        "program": row["program"], "lessons_completed": int(row["lessons_completed"]),
        "review_count": int(row["review_count"]),
        "next_lesson_type": row["next_lesson_type"], "status": row["status"],
        "final_score": None, "score_sum": 0.0, "score_count": 0,
    }


def apply_result(state, lesson_type, result, score, rules):
    """Return (new state, effective result). REVIEW over the limit counts as FAIL."""
    s = dict(state)
    if s["status"] != "ACTIVE" or result == "INVALID":
        return s, result
    if result == "REVIEW":
        s["review_count"] += 1
        if s["review_count"] <= rules["programs"][s["program"]]["max_reviews"]:
            s["next_lesson_type"] = "PRACTICE"
            return s, result
        result = "FAIL"
    if result == "FAIL":
        if s["program"] == "STANDARD":
            s["program"], s["review_count"] = "EXTENDED", 0
        else:
            s["status"] = "INSTRUCTOR_REVIEW"
        return s, result
    s["next_lesson_type"] = "REGULAR"
    if lesson_type == "REGULAR":
        s["lessons_completed"] += 1
        s["score_sum"] += score
        s["score_count"] += 1
        if s["lessons_completed"] >= rules["programs"][s["program"]]["lessons"]:
            s["status"] = "COMPLETED"
            s["final_score"] = s["score_sum"] / s["score_count"]
    return s, result
