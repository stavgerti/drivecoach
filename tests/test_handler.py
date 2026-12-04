"""handler.py against in-memory fakes of S3 and DynamoDB, so no AWS and no boto3 needed."""

import csv
import io
import json
import os
import random
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "sample_data"
FIELD_ORDER = [  # the order of scripts/upload_order.txt, as the boxes uploaded the files
    "CAR-01/2026-10-05/L-1001", "CAR-02/2026-10-05/L-1004", "CAR-03/2026-10-05/L-1009",
    "CAR-01/2026-10-05/L-1012", "CAR-01/2026-10-06/L-1002", "CAR-02/2026-10-06/L-1005",
    "CAR-03/2026-10-06/L-1010", "CAR-01/2026-10-06/L-1013", "CAR-02/2026-10-06/L-1006",
    "CAR-01/2026-10-07/L-1003", "CAR-02/2026-10-07/L-1007", "CAR-02/2026-10-07/L-1007_retry1",
    "CAR-01/2026-10-07/L-1014", "CAR-02/2026-10-08/L-1008", "CAR-03/2026-10-08/L-1011",
    "CAR-01/2026-10-08/L-1015"]


class FakeTable:
    def __init__(self, name):
        self.name, self.items = name, {}
        self.key = "lesson_id" if name == "lessons" else "student_id"

    def get_item(self, Key, ConsistentRead=False):
        item = self.items.get(Key[self.key])
        return {"Item": item} if item is not None else {}

    def put_item(self, Item):
        self.items[Item[self.key]] = Item


class TransactionCanceled(Exception):
    pass


class FakeDB:
    """transact_write_items over FakeTables: checks every condition, then writes all or none."""
    exceptions = types.SimpleNamespace(TransactionCanceledException=TransactionCanceled)

    def __init__(self, *tables):
        self.tables = {table.name: table for table in tables}
        self.before_write = None  # test hook, runs once just before the next transaction

    def transact_write_items(self, TransactItems):
        if self.before_write:
            hook, self.before_write = self.before_write, None
            hook()
        puts = [write["Put"] for write in TransactItems]
        for put in puts:
            table = self.tables[put["TableName"]]
            if not condition_holds(put, table.items.get(put["Item"][table.key])):
                raise TransactionCanceled()
        for put in puts:
            table = self.tables[put["TableName"]]
            table.items[put["Item"][table.key]] = put["Item"]


def condition_holds(put, current):
    expression = put["ConditionExpression"]
    if expression == "attribute_not_exists(lesson_id)":
        return current is None
    if expression == "version = :read":
        return current is not None and current["version"] == put["ExpressionAttributeValues"][":read"]
    raise AssertionError("condition the fake does not know: " + expression)


class FakeS3:
    def __init__(self):
        self.objects = {}

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}

    def list_objects_v2(self, Bucket, Prefix):
        keys = sorted(k for b, k in self.objects if b == Bucket and k.startswith(Prefix))
        return {"Contents": [{"Key": k} for k in keys]} if keys else {}


fake_boto3 = types.ModuleType("boto3")
fake_boto3.client = lambda name: FakeS3()
fake_boto3.resource = lambda name: types.SimpleNamespace(
    Table=FakeTable, meta=types.SimpleNamespace(client=FakeDB()))
sys.modules["boto3"] = fake_boto3
os.environ.update(LESSONS_TABLE="lessons", STUDENTS_TABLE="students",
                  RULES_BUCKET="config", RULES_PREFIX="rules/")
sys.path.insert(0, str(ROOT / "src"))
import core  # noqa: E402
import handler  # noqa: E402


def upload(key, body):
    handler.s3.objects[("lessons-bucket", key)] = body
    handler.handler({"Records": [{"s3": {"bucket": {"name": "lessons-bucket"},
                                         "object": {"key": key}}}]}, None)


class HandlerTests(unittest.TestCase):
    def setUp(self):
        handler.s3 = FakeS3()
        handler.s3.objects[("config", "rules/v1.json")] = (DATA / "rules_v1.json").read_bytes()
        handler.lessons = FakeTable("lessons")
        handler.students = FakeTable("students")
        handler.db = FakeDB(handler.lessons, handler.students)
        with (DATA / "students_progress.csv").open(encoding="utf-8") as f:
            for row in csv.DictReader(f):
                state = core.initial_state(row)  # seeded like infra/tables.tf does
                item = {**state, "student_id": row["student_id"], "version": 0,
                        "initial": state, "lessons": []}
                handler.students.put_item(Item=handler.to_dynamo(item))

    def test_field_upload_order_gives_the_expected_results(self):
        for name in FIELD_ORDER:
            upload("lessons/" + name + ".csv", (DATA / "lessons" / (name + ".csv")).read_bytes())

        results = {k: v["result"] for k, v in handler.lessons.items.items()}
        self.assertEqual(len(results), 15)  # the retry was not stored a second time
        self.assertEqual(results["L-1007"], "REVIEW")
        self.assertEqual(results["L-1014"], "INVALID")
        final = {k: (v["program"], v["lessons_completed"], v["review_count"], v["status"])
                 for k, v in handler.students.items.items()}
        self.assertEqual(final, {
            "S-001": ("STANDARD", 12, 0, "COMPLETED"),
            "S-002": ("STANDARD", 5, 2, "ACTIVE"),
            "S-003": ("EXTENDED", 7, 0, "ACTIVE"),
            "S-004": ("EXTENDED", 10, 2, "INSTRUCTOR_REVIEW")})

        audit = handler.lessons.items["L-1015"]
        self.assertEqual(audit["rules_version"], "v1")
        self.assertEqual(audit["state_before"]["status"], "ACTIVE")
        self.assertEqual(audit["state_after"]["status"], "INSTRUCTOR_REVIEW")

    def test_bad_file_and_conflicting_copy_change_nothing(self):
        upload("lessons/broken.csv", b"not a lesson file")
        good = (DATA / "lessons/CAR-01/2026-10-05/L-1001.csv").read_bytes()
        upload("lessons/a.csv", good)
        before = dict(handler.students.items["S-001"])
        upload("lessons/b.csv", good.replace(b"\n0,", b"\n1,", 1))  # same id, other content
        self.assertEqual(len(handler.lessons.items), 1)
        self.assertEqual(handler.students.items["S-001"], before)


    # --- transaction, retries and parallel invocations ---

    L1001 = DATA / "lessons/CAR-01/2026-10-05/L-1001.csv"
    L1002 = DATA / "lessons/CAR-01/2026-10-06/L-1002.csv"

    def test_crash_at_the_write_leaves_nothing_and_a_retry_counts_once(self):
        before = dict(handler.students.items["S-001"])

        def crash():
            raise RuntimeError("Lambda stopped")
        handler.db.before_write = crash
        with self.assertRaises(RuntimeError):
            upload("lessons/a.csv", self.L1001.read_bytes())
        self.assertEqual(handler.lessons.items, {})
        self.assertEqual(handler.students.items["S-001"], before)

        upload("lessons/a.csv", self.L1001.read_bytes())  # Lambda's retry of the event
        upload("lessons/a.csv", self.L1001.read_bytes())  # and one more delivery of it
        self.assertEqual(list(handler.lessons.items), ["L-1001"])
        student = handler.students.items["S-001"]
        self.assertEqual((student["lessons_completed"], student["version"]), (10, 1))

    def test_parallel_lesson_of_the_same_student_is_not_lost(self):
        # another invocation commits L-1002 between our read of S-001 and our write
        handler.db.before_write = lambda: upload("lessons/b.csv", self.L1002.read_bytes())
        upload("lessons/a.csv", self.L1001.read_bytes())
        self.assertEqual(sorted(handler.lessons.items), ["L-1001", "L-1002"])
        student = handler.students.items["S-001"]
        self.assertEqual((student["lessons_completed"], student["version"]), (11, 2))

    def test_same_file_processed_twice_in_parallel_counts_once(self):
        handler.db.before_write = lambda: upload("lessons/copy.csv", self.L1001.read_bytes())
        upload("lessons/a.csv", self.L1001.read_bytes())
        self.assertEqual(list(handler.lessons.items), ["L-1001"])
        self.assertEqual(handler.students.items["S-001"]["lessons_completed"], 10)

    def test_gives_up_without_writing_then_succeeds_on_the_next_delivery(self):
        def student_changes_again():
            student = handler.students.items["S-001"]
            student["version"] += 1
            handler.db.before_write = student_changes_again
        handler.db.before_write = student_changes_again
        with self.assertRaises(RuntimeError):
            upload("lessons/a.csv", self.L1001.read_bytes())
        self.assertEqual(handler.lessons.items, {})

        handler.db.before_write = None
        upload("lessons/a.csv", self.L1001.read_bytes())
        self.assertEqual(handler.students.items["S-001"]["lessons_completed"], 10)


    # --- rules versions ---

    def add_rules(self, key, **changes):
        rules = {**json.loads((DATA / "rules_v1.json").read_text()), **changes}
        handler.s3.objects[("config", key)] = json.dumps(rules).encode()

    def lesson(self, lesson_id, started_at):
        text = self.L1001.read_text(encoding="utf-8")
        text = text.replace("# lesson_id: L-1001", "# lesson_id: " + lesson_id)
        return text.replace("# started_at: 2026-10-05T08:00:00Z", "# started_at: " + started_at).encode()

    def test_new_rules_file_applies_from_its_date_without_a_redeploy(self):
        self.add_rules("rules/v2.json", version="v2", effective_from="2026-11-01")
        upload("lessons/oct.csv", self.lesson("L-OCT", "2026-10-31T23:59:59Z"))
        upload("lessons/nov.csv", self.lesson("L-NOV", "2026-11-01T00:00:00Z"))
        self.assertEqual(handler.lessons.items["L-OCT"]["rules_version"], "v1")
        self.assertEqual(handler.lessons.items["L-NOV"]["rules_version"], "v2")

    def test_broken_or_clashing_rules_files_are_skipped(self):
        handler.s3.objects[("config", "rules/broken.json")] = b"{ not json"
        # same effective_from as v1: the first file by name is used, the other is logged
        self.add_rules("rules/v9.json", version="v9")
        upload("lessons/a.csv", self.L1001.read_bytes())
        self.assertEqual(handler.lessons.items["L-1001"]["rules_version"], "v1")

    def test_lesson_before_any_rules_is_rejected(self):
        upload("lessons/old.csv", self.lesson("L-OLD", "2026-09-30T10:00:00Z"))
        self.assertEqual(handler.lessons.items, {})


    # --- lessons applied in started_at order, whatever order the files arrive in ---

    def final_states(self):
        return {k: (v["program"], v["lessons_completed"], v["review_count"], v["status"])
                for k, v in handler.students.items.items()}

    def test_any_upload_order_gives_the_same_final_states(self):
        expected = None
        for order in (FIELD_ORDER, FIELD_ORDER[::-1], random.Random(7).sample(FIELD_ORDER, 16)):
            self.setUp()
            for name in order:
                upload("lessons/" + name + ".csv", (DATA / "lessons" / (name + ".csv")).read_bytes())
            self.assertEqual(len(handler.lessons.items), 15)
            if expected is None:
                expected = self.final_states()
            self.assertEqual(self.final_states(), expected, order)

    def test_late_lesson_is_placed_before_the_lessons_that_happened_after_it(self):
        s003 = ["CAR-03/2026-10-06/L-1010", "CAR-03/2026-10-05/L-1009", "CAR-03/2026-10-08/L-1011"]
        for name in s003:  # L-1010 (6 Oct) arrives before L-1009 (5 Oct)
            upload("lessons/" + name + ".csv", (DATA / "lessons" / (name + ".csv")).read_bytes())
        student = handler.students.items["S-003"]
        self.assertEqual((student["program"], student["lessons_completed"], student["review_count"]),
                         ("EXTENDED", 7, 0))  # in arrival order it would end with 1 review
        self.assertEqual(handler.lessons.items["L-1009"]["placed_before"], ["L-1010"])
        self.assertEqual(handler.lessons.items["L-1011"]["placed_before"], [])


if __name__ == "__main__":
    unittest.main()
