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
        rules = core.pick_rules(get_all_rules(), headers["started_at"])  # in force on that day
    except (UnicodeDecodeError, core.BadLesson) as error:
        log("bad_file", file=key, reason=str(error))
        return
    # 2-4 run again from the top if a parallel invocation got there first
    fingerprint = core.fingerprint(text)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        if apply_lesson(key, headers, rows, fingerprint, rules):
            return
        log("retrying", file=key, lesson_id=headers["lesson_id"], attempt=attempt)
    # nothing was written; Lambda retries the whole event later
    raise RuntimeError("student kept changing while processing " + key)


def apply_lesson(key, headers, rows, fingerprint, rules):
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
    version = before.pop("version", 0)  # bumped on every write of this student

    # 3. Metrics, rules, new student state
    metrics = core.compute_metrics(headers, rows)
    rule_result, matched = core.evaluate(metrics, rules)
    after, result = core.apply_result(before, headers["lesson_type"], rule_result,
                                      metrics["lesson_score"], rules)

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
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
    }
    writes = [{"Put": {
        "TableName": lessons.name,
        "Item": to_dynamo(lesson),
        "ConditionExpression": "attribute_not_exists(lesson_id)",  # not stored meanwhile
    }}]
    if after != before:
        writes.append({"Put": {
            "TableName": students.name,
            "Item": to_dynamo({**after, "version": version + 1}),
            # nobody wrote this student since we read it
            "ConditionExpression": "attribute_not_exists(version) OR version = :read",
            "ExpressionAttributeValues": {":read": version},
        }})
    try:
        db.transact_write_items(TransactItems=writes)  # all or nothing
    except db.exceptions.TransactionCanceledException:
        return False
    log("lesson_processed", lesson_id=lesson_id, student_id=student_id,
        result=result, score=round(metrics["lesson_score"], 2))
    return True
