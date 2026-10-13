"""Lambda entry point: an uploaded lesson file in S3 becomes a stored decision.

All the logic is in core.py; this file only reads from S3 and writes to DynamoDB.
"""

import json
import os
import urllib.parse
from datetime import datetime, timezone
from decimal import Decimal

import boto3

import core

s3 = boto3.client("s3")
dynamodb = boto3.resource("dynamodb")
lessons = dynamodb.Table(os.environ["LESSONS_TABLE"])
students = dynamodb.Table(os.environ["STUDENTS_TABLE"])
db = dynamodb.meta.client  # for transactions; converts Python values like the tables do
RULES_BUCKET = os.environ["RULES_BUCKET"]
RULES_PREFIX = os.environ["RULES_PREFIX"]  # every rules file is under it, e.g. rules/v1.json

MAX_ATTEMPTS = 5  # tries when another invocation changes the same student meanwhile


def log(event, **fields):
    """One JSON line per event. Only ids and results, never personal data."""
    print(json.dumps({"event": event, **fields}))


def get_all_rules():
    """Every valid rules file. Read for each lesson, so a new version is used without a redeploy."""
    # shortcut: reads one listing page (up to 1,000 rules files), plenty for yearly versions
    listing = s3.list_objects_v2(Bucket=RULES_BUCKET, Prefix=RULES_PREFIX)
    all_rules = []
    first_key = {}  # effective_from -> file, so two versions cannot start on the same day
    for obj in listing.get("Contents", []):
        body = s3.get_object(Bucket=RULES_BUCKET, Key=obj["Key"])["Body"].read()
        try:
            rules = core.load_rules(body.decode("utf-8"))  # bad JSON or bytes are ValueErrors too
        except ValueError as error:
            log("bad_rules_file", file=obj["Key"], reason=str(error))
            continue
        if rules["effective_from"] in first_key:
            log("bad_rules_file", file=obj["Key"],
                reason="same effective_from as " + first_key[rules["effective_from"]])
            continue
        first_key[rules["effective_from"]] = obj["Key"]
        all_rules.append(rules)
    return all_rules


def to_dynamo(value):
    """DynamoDB does not accept float, so numbers are stored as Decimal."""
    return json.loads(json.dumps(value), parse_float=Decimal)


def from_dynamo(item):
    """Turn the Decimals of a stored item, also inside its maps and lists, into int or float."""
    def number(value):
        return int(value) if value == int(value) else float(value)
    return json.loads(json.dumps(item, default=number))


def handler(event, context):
    for record in event["Records"]:
        bucket = record["s3"]["bucket"]["name"]
        key = urllib.parse.unquote_plus(record["s3"]["object"]["key"])  # S3 encodes spaces etc.
        process_file(bucket, key)


def process_file(bucket, key):
    body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()

    # 1. Read and check the file
    try:
        text = body.decode("utf-8")
        headers, rows = core.parse_lesson(text)
        all_rules = get_all_rules()
        rules = core.pick_rules(all_rules, headers["started_at"])  # in force on that day
    except (UnicodeDecodeError, core.BadLesson) as error:
        log("bad_file", file=key, reason=str(error))
        return
    # 2-4 run again from the top if a parallel invocation got there first
    fingerprint = core.fingerprint(text)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        if apply_lesson(key, headers, rows, fingerprint, rules, all_rules):
            return
        log("retrying", file=key, lesson_id=headers["lesson_id"], attempt=attempt)
    # nothing was written; Lambda retries the whole event later
    raise RuntimeError("student kept changing while processing " + key)


def apply_lesson(key, headers, rows, fingerprint, rules, all_rules):
    """One attempt. Returns False when a parallel write won and it must be redone."""
    lesson_id = headers["lesson_id"]
    student_id = headers["student_id"]

    # 2. Same lesson again? An identical retry is skipped, different content is a conflict
    existing = lessons.get_item(Key={"lesson_id": lesson_id}, ConsistentRead=True).get("Item")
    if existing is not None:
        if existing["fingerprint"] == fingerprint:
            log("duplicate_skipped", file=key, lesson_id=lesson_id)
        else:
            log("conflict", file=key, lesson_id=lesson_id)
        return True

    item = students.get_item(Key={"student_id": student_id}, ConsistentRead=True).get("Item")
    if item is None:
        log("unknown_student", file=key, lesson_id=lesson_id, student_id=student_id)
        return True
    before = from_dynamo(item)
    version = before.pop("version")  # bumped on every write of this student
    initial = before.pop("initial")   # the student's state before any lesson in this system
    history = before.pop("lessons")   # every lesson that counts, to rebuild the state in order

    # 3. Metrics, rules, new student state
    metrics = core.compute_metrics(headers, rows)
    rule_result, matched = core.evaluate(metrics, rules)
    if rule_result == "INVALID":  # never changes a student, so it is not part of the history
        after, result, placed_before = before, "INVALID", []
    else:
        history = history + [{
            "lesson_id": lesson_id, "started_at": headers["started_at"],
            "lesson_type": headers["lesson_type"], "result": rule_result,
            "score": metrics["lesson_score"],
        }]
        state, effective = core.rebuild_state(initial, history, all_rules)
        after, result = {**state, "student_id": student_id}, effective[lesson_id]
        # lessons already counted that happened after this one: it arrived late
        this_time = core.utc_time(headers["started_at"])
        placed_before = [l["lesson_id"] for l in history if core.utc_time(l["started_at"]) > this_time]

    # 4. Store the lesson with its audit record and the student's new state together
    lesson = {
        "lesson_id": lesson_id,
        "student_id": student_id,
        "lesson_type": headers["lesson_type"],
        "started_at": headers["started_at"],
        "file": key,
        "fingerprint": fingerprint,
        "rules_version": rules["version"],
        "metrics": metrics,
        "rule_result": rule_result,  # what the rules said
        "result": result,            # what counted: REVIEW over the limit becomes FAIL
        "matched_conditions": matched,
        "state_before": before,
        "state_after": after,
        "placed_before": placed_before,  # non-empty when the file arrived after later lessons
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
    }
    writes = [{"Put": {
        "TableName": lessons.name,
        "Item": to_dynamo(lesson),
        "ConditionExpression": "attribute_not_exists(lesson_id)",  # not stored meanwhile
    }}]
    if rule_result != "INVALID":
        writes.append({"Put": {
            "TableName": students.name,
            "Item": to_dynamo({**after, "version": version + 1,
                               "initial": initial, "lessons": history}),
            # nobody wrote this student since we read it
            "ConditionExpression": "version = :read",
            "ExpressionAttributeValues": {":read": version},
        }})
    try:
        db.transact_write_items(TransactItems=writes)  # all or nothing
    except db.exceptions.TransactionCanceledException:
        return False
    log("lesson_processed", lesson_id=lesson_id, student_id=student_id,
        result=result, score=round(metrics["lesson_score"], 2))
    return True
