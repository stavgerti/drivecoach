"""handler.py against in-memory fakes of S3 and DynamoDB, so no AWS and no boto3 needed."""

import csv
import io
import os
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "sample_data"
STARTER_ORDER = [  # the order of scripts/upload_order.txt in the starter kit
    "CAR-01/2026-10-05/L-1001", "CAR-02/2026-10-05/L-1004", "CAR-03/2026-10-05/L-1009",
    "CAR-01/2026-10-05/L-1012", "CAR-01/2026-10-06/L-1002", "CAR-02/2026-10-06/L-1005",
    "CAR-03/2026-10-06/L-1010", "CAR-01/2026-10-06/L-1013", "CAR-02/2026-10-06/L-1006",
    "CAR-01/2026-10-07/L-1003", "CAR-02/2026-10-07/L-1007", "CAR-02/2026-10-07/L-1007_retry1",
    "CAR-01/2026-10-07/L-1014", "CAR-02/2026-10-08/L-1008", "CAR-03/2026-10-08/L-1011",
    "CAR-01/2026-10-08/L-1015"]


class ConditionFailed(Exception):
    pass


class FakeTable:
    def __init__(self, key):
        self.key, self.items = key, {}
        self.meta = types.SimpleNamespace(client=types.SimpleNamespace(
            exceptions=types.SimpleNamespace(ConditionalCheckFailedException=ConditionFailed)))

    def get_item(self, Key):
        item = self.items.get(Key[self.key])
        return {"Item": item} if item is not None else {}

    def put_item(self, Item, ConditionExpression=None):
        if ConditionExpression and Item[self.key] in self.items:
            raise ConditionFailed()
        self.items[Item[self.key]] = Item


class FakeS3:
    def __init__(self):
        self.objects = {}

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}


fake_boto3 = types.ModuleType("boto3")
fake_boto3.client = lambda name: FakeS3()
fake_boto3.resource = lambda name: types.SimpleNamespace(
    Table=lambda table: FakeTable("lesson_id" if table == "lessons" else "student_id"))
sys.modules["boto3"] = fake_boto3
os.environ.update(LESSONS_TABLE="lessons", STUDENTS_TABLE="students",
                  RULES_BUCKET="config", RULES_KEY="rules/v1.json")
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
        handler.lessons = FakeTable("lesson_id")
        handler.students = FakeTable("student_id")
        handler._rules = None
        with (DATA / "students_progress.csv").open(encoding="utf-8") as f:
            for row in csv.DictReader(f):
                state = core.initial_state(row)
                state["student_id"] = row["student_id"]
                handler.students.put_item(Item=handler.to_dynamo(state))

    def test_starter_upload_order_gives_the_expected_results(self):
        for name in STARTER_ORDER:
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


if __name__ == "__main__":
    unittest.main()
