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
RULES_BUCKET = os.environ["RULES_BUCKET"]
RULES_KEY = os.environ["RULES_KEY"]  # e.g. rules/v1.json; changing it switches version

_rules = None  # loaded once per Lambda container, then reused


def log(event, **fields):
    """One JSON line per event. Only ids and results, never personal data."""
    print(json.dumps({"event": event, **fields}))


def get_rules():
    global _rules
    if _rules is None:
        body = s3.get_object(Bucket=RULES_BUCKET, Key=RULES_KEY)["Body"].read()
        _rules = core.load_rules(body.decode("utf-8"))
    return _rules


def to_dynamo(value):
    """DynamoDB does not accept float, so numbers are stored as Decimal."""
    return json.loads(json.dumps(value), parse_float=Decimal)


def from_dynamo(item):
    """Turn the Decimals of a stored item back into int or float."""
    plain = {}
    for key, value in item.items():
        if isinstance(value, Decimal):
            if value == int(value):
                value = int(value)
            else:
                value = float(value)
        plain[key] = value
    return plain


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
    except (UnicodeDecodeError, core.BadLesson) as error:
        log("bad_file", file=key, reason=str(error))
        return
    lesson_id = headers["lesson_id"]
    student_id = headers["student_id"]

    # 2. Same lesson again? An identical retry is skipped, different content is a conflict
    fingerprint = core.fingerprint(text)
    existing = lessons.get_item(Key={"lesson_id": lesson_id}).get("Item")
    if existing is not None:
        if existing["fingerprint"] == fingerprint:
            log("duplicate_skipped", file=key, lesson_id=lesson_id)
        else:
            log("conflict", file=key, lesson_id=lesson_id)
        return

    item = students.get_item(Key={"student_id": student_id}).get("Item")
    if item is None:
        log("unknown_student", file=key, lesson_id=lesson_id, student_id=student_id)
        return
    before = from_dynamo(item)

    # 3. Metrics, rules, new student state
    rules = get_rules()
    metrics = core.compute_metrics(headers, rows)
    rule_result, matched = core.evaluate(metrics, rules)
    after, result = core.apply_result(before, headers["lesson_type"], rule_result,
                                      metrics["lesson_score"], rules)

    # 4. Store the lesson with its audit record, then the student's new state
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
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        # the condition stops two copies uploaded at the same moment from both counting
        lessons.put_item(Item=to_dynamo(lesson),
                         ConditionExpression="attribute_not_exists(lesson_id)")
    except lessons.meta.client.exceptions.ConditionalCheckFailedException:
        log("duplicate_skipped", file=key, lesson_id=lesson_id)
        return
    # shortcut: two separate writes; a crash between them leaves the student
    # un-updated. Level 2: one DynamoDB transaction for both.
    students.put_item(Item=to_dynamo(after))
    log("lesson_processed", lesson_id=lesson_id, student_id=student_id,
        result=result, score=round(metrics["lesson_score"], 2))
