"""DriveCoach core: parse a lesson, compute metrics, apply rules, update student state.

Pure functions, standard library only, no AWS.
"""

import hashlib
import json
import math
import operator
from datetime import date, datetime, timezone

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
        raise BadLesson("not a number")
    if math.isnan(number) or math.isinf(number):
        raise BadLesson("not a real number")
    return number


def parse_lesson(text):
    """Return (headers, rows); each row is [t_ms, speed, long, lat, steering, limit]."""
    if text.startswith("﻿"):  # files saved on Windows may start with a BOM
        text = text[1:]
    lines = text.splitlines()

    # 1. Header lines: "# key: value"
    headers = {}
    n = 0
    while n < len(lines) and lines[n].startswith("#"):
        line = lines[n][1:]
        if ":" not in line:
            raise BadLesson("malformed header")
        key, value = line.split(":", 1)  # first ":" only; started_at has more
        key = key.strip()
        value = value.strip()
        if key == "" or value == "" or key in headers:
            raise BadLesson("malformed or duplicate header")
        headers[key] = value
        n += 1

    # 2. Header values
    for name in HEADERS:
        if name not in headers:
            raise BadLesson("missing header: " + name)
    if headers["lesson_type"] not in ("REGULAR", "PRACTICE"):
        raise BadLesson("unknown lesson_type")
    if headers["speed_unit"] not in ("kmh", "mph"):
        raise BadLesson("unknown speed_unit")
    if _num(headers["sample_rate_hz"]) != 50:  # event thresholds are counted in samples
        raise BadLesson("only 50 Hz is supported")
    try:
        datetime.fromisoformat(headers["started_at"].replace("Z", "+00:00"))
    except ValueError:
        raise BadLesson("invalid started_at")

    # 3. Column names line
    if n >= len(lines) or lines[n] != ",".join(COLUMNS):
        raise BadLesson("unexpected CSV columns")

    # 4. Data rows
    rows = []
    for line in lines[n + 1:]:
        if line.strip() == "":
            continue
        values = line.split(",")
        if len(values) != len(COLUMNS):
            raise BadLesson("wrong number of columns")
        row = []
        for value in values:
            row.append(_num(value))
        if row[1] < 0 or row[5] < 0:
            raise BadLesson("negative speed or speed limit")
        rows.append(row)
    if len(rows) == 0:
        raise BadLesson("no samples")
    return headers, rows


def fingerprint(text):
    """Content hash that ignores uploaded_at, so a retry matches the original."""
    kept = []
    for line in text.splitlines():
        is_header = line.startswith("#")
        if is_header and line[1:].strip().startswith("uploaded_at"):
            continue  # a retry differs only in upload time
        kept.append(line)
    content = "\n".join(kept)
    return hashlib.sha256(content.encode()).hexdigest()


def count_events(flags, min_run=15, merge_gap=50):
    """Count runs of >= min_run True samples; runs less than merge_gap apart are one."""
    flags = list(flags) + [False]  # a False at the end closes the last run
    count = 0
    run_start = None  # where the current run of True started
    last_end = None   # where the last long run ended
    for i in range(len(flags)):
        if flags[i]:
            if run_start is None:
                run_start = i
        elif run_start is not None:
            # the run is over: samples run_start .. i-1
            if i - run_start >= min_run:
                if last_end is None or run_start - last_end >= merge_gap:
                    count += 1
                last_end = i
            run_start = None
    return count


def compute_metrics(headers, rows):
    """The nine metrics of section 5; speeds are converted to km/h here."""
    rate = float(headers["sample_rate_hz"])
    if headers["speed_unit"] == "mph":
        factor = MPH_TO_KMH
    else:
        factor = 1.0

    speeds = []         # km/h, one per sample
    moving_speeds = []  # only samples above 2 km/h
    over_limit = 0      # samples above the limit + 5
    max_lateral = 0.0
    brake_flags = []
    accel_flags = []
    turn_flags = []
    for t_ms, speed, accel_long, accel_lat, steering, limit in rows:
        speed_kmh = speed * factor
        speeds.append(speed_kmh)
        if speed_kmh > 2:
            moving_speeds.append(speed_kmh)
        if speed_kmh > limit + 5:
            over_limit += 1
        if abs(accel_lat) > max_lateral:
            max_lateral = abs(accel_lat)
        brake_flags.append(accel_long <= -3.5)
        accel_flags.append(accel_long >= 3.0)
        turn_flags.append(abs(accel_lat) >= 4.0)

    if len(moving_speeds) > 0:
        avg_moving = math.fsum(moving_speeds) / len(moving_speeds)
    else:
        avg_moving = 0.0  # the car never moved

    m = {
        "duration_min": len(rows) / rate / 60,
        "distance_km": math.fsum(speeds) / 3.6 / rate / 1000,
        "avg_moving_speed_kmh": avg_moving,
        "pct_time_over_limit": 100 * over_limit / len(rows),
        "harsh_brake_count": count_events(brake_flags),
        "harsh_accel_count": count_events(accel_flags),
        "sharp_turn_count": count_events(turn_flags),
        "max_lateral_g": max_lateral / 9.81,
    }

    score = (100 - 2 * m["pct_time_over_limit"] - 5 * m["harsh_brake_count"]
             - 3 * m["harsh_accel_count"] - 4 * m["sharp_turn_count"])
    if score < 0:
        score = 0.0
    if score > 100:
        score = 100.0
    m["lesson_score"] = score
    return m


def _is_number(value):
    # bool is a kind of int in Python, so check the exact type
    return type(value) in (int, float) and math.isfinite(value)


def load_rules(text):
    """Parse a rules file and reject anything that evaluate() could not run safely."""
    rules = json.loads(text)
    try:
        if type(rules["version"]) is not str or rules["version"] == "":
            raise ValueError("rules: bad version")
        if not _is_number(rules["min_duration_min"]):
            raise ValueError("rules: bad min_duration_min")
        if not _is_day(rules["effective_from"]):
            raise ValueError("rules: effective_from must be a date like 2026-10-01")
        for group in ("fail_if_any", "review_if_any"):
            for condition in rules[group]:
                if condition["metric"] not in METRICS:
                    raise ValueError("rules: unknown metric " + str(condition["metric"]))
                if condition["op"] not in OPS:
                    raise ValueError("rules: unknown op " + str(condition["op"]))
                if not _is_number(condition["value"]):
                    raise ValueError("rules: bad value")
        for name in ("STANDARD", "EXTENDED"):
            program = rules["programs"][name]
            if type(program["lessons"]) is not int or program["lessons"] <= 0:
                raise ValueError("rules: bad lessons in " + name)
            if type(program["max_reviews"]) is not int or program["max_reviews"] < 0:
                raise ValueError("rules: bad max_reviews in " + name)
    except (KeyError, TypeError):
        # a missing field, or a field of the wrong shape (e.g. a list instead of an object)
        raise ValueError("rules: missing or malformed field")
    return rules


def _is_day(value):
    # exactly YYYY-MM-DD, so two dates compare correctly as plain strings
    try:
        return date.fromisoformat(value).isoformat() == value
    except (TypeError, ValueError):
        return False


def utc_time(started_at):
    """started_at as a UTC time, so lessons sort correctly whatever offset they were written in."""
    when = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)  # the assignment says started_at is UTC
    return when.astimezone(timezone.utc)


def pick_rules(all_rules, started_at):
    """The rules in force when the lesson started: the latest effective_from on or before it."""
    day = utc_time(started_at).date().isoformat()
    chosen = None
    for rules in all_rules:
        if rules["effective_from"] <= day:
            if chosen is None or rules["effective_from"] > chosen["effective_from"]:
                chosen = rules
    if chosen is None:
        raise BadLesson("no rules in force on " + day)
    return chosen


def _matching(metrics, conditions):
    """The conditions that are true for these metrics."""
    hits = []
    for condition in conditions:
        compare = OPS[condition["op"]]  # e.g. ">=" becomes operator.ge
        actual = metrics[condition["metric"]]
        if compare(actual, condition["value"]):
            hits.append(condition)
    return hits


def evaluate(metrics, rules):
    """INVALID > FAIL > REVIEW > PASS. Returns (result, matched conditions)."""
    if metrics["duration_min"] < rules["min_duration_min"]:
        too_short = {"metric": "duration_min", "op": "<",
                     "value": rules["min_duration_min"]}
        return "INVALID", [too_short]

    fail_hits = _matching(metrics, rules["fail_if_any"])
    if fail_hits:
        return "FAIL", fail_hits
    review_hits = _matching(metrics, rules["review_if_any"])
    if review_hits:
        return "REVIEW", review_hits
    return "PASS", []


def initial_state(row):
    """Starting state from a students.csv row; personal fields are not copied."""
    return {
        "program": row["program"],
        "lessons_completed": int(row["lessons_completed"]),
        "review_count": int(row["review_count"]),
        "next_lesson_type": row["next_lesson_type"],
        "status": row["status"],
        "final_score": None,
        "score_sum": 0.0,  # REGULAR passes in our system, for final_score
        "score_count": 0,
    }


def apply_result(state, lesson_type, result, score, rules):
    """Return (new state, effective result). REVIEW over the limit counts as FAIL."""
    new = dict(state)  # a copy, so the caller's state is never changed

    # Not ACTIVE any more, or a lesson too short to count: nothing changes
    if new["status"] != "ACTIVE" or result == "INVALID":
        return new, result

    program = rules["programs"][new["program"]]

    if result == "REVIEW":
        new["review_count"] += 1
        if new["review_count"] <= program["max_reviews"]:
            new["next_lesson_type"] = "PRACTICE"
            return new, "REVIEW"
        result = "FAIL"  # too many reviews: continue below as a FAIL

    if result == "FAIL":
        if new["program"] == "STANDARD":
            new["program"] = "EXTENDED"
            new["review_count"] = 0
        else:
            new["status"] = "INSTRUCTOR_REVIEW"
        return new, "FAIL"

    # PASS
    new["next_lesson_type"] = "REGULAR"
    if lesson_type == "REGULAR":
        new["lessons_completed"] += 1
        new["score_sum"] += score
        new["score_count"] += 1
        if new["lessons_completed"] >= program["lessons"]:
            new["status"] = "COMPLETED"
            new["final_score"] = new["score_sum"] / new["score_count"]
    return new, "PASS"


def rebuild_state(initial, history, all_rules):
    """A student's state from their starting state and every lesson, applied in started_at order.

    history: one entry per lesson with lesson_id, started_at, lesson_type, result (from the
    rules) and score. Returns (state, effective result of each lesson by lesson_id), so a lesson
    that arrives late lands in its right place instead of after lessons that happened later.
    """
    state = dict(initial)
    effective = {}
    for lesson in sorted(history, key=lambda l: (utc_time(l["started_at"]), l["lesson_id"])):
        rules = pick_rules(all_rules, lesson["started_at"])  # the rules of that lesson's day
        state, effective[lesson["lesson_id"]] = apply_result(
            state, lesson["lesson_type"], lesson["result"], lesson["score"], rules)
    return state, effective
