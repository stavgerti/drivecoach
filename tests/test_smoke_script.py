"""scripts/smoke_test.sh against fake `aws` and `terraform` commands, so no AWS is needed.

The smoke test must judge the real student item, not the audit record: an audit record
can say "unchanged" while the student item changed.
"""

import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

FAKE_TERRAFORM = """\
#!/usr/bin/env python3
import sys
names = {"raw_bucket": "drivecoach-raw-test", "lessons_table": "drivecoach-lessons",
         "students_table": "drivecoach-students", "function_name": "drivecoach-process-lesson"}
print(names[sys.argv[-1]], end="")
"""

# Answers the calls smoke_test.sh makes. The student item is read twice; with
# FAKE_STUDENT_CHANGES=1 the second read shows a new version.
FAKE_AWS = """\
#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
state = os.environ["FAKE_STATE_DIR"]
def arg(name):
    return args[args.index(name) + 1]
if args[:2] == ["lambda", "get-function-configuration"]:
    print("rules/" if "RULES_PREFIX" in arg("--query") else "Active\\tSuccessful")
elif args[:2] == ["dynamodb", "describe-table"]:
    print("ACTIVE")
elif args[:2] == ["s3api", "list-objects-v2"]:
    print("1")
elif args[:2] == ["dynamodb", "get-item"] and arg("--table-name") == "drivecoach-students":
    reads = os.path.join(state, "student_reads")
    count = int(open(reads).read()) if os.path.exists(reads) else 0
    open(reads, "w").write(str(count + 1))
    version = "8" if count >= 1 and os.environ.get("FAKE_STUDENT_CHANGES") == "1" else "7"
    print(json.dumps({"Item": {"student_id": {"S": "S-001"}, "version": {"N": version},
                               "status": {"S": "COMPLETED"}, "lessons_completed": {"N": "12"}}}))
elif args[:2] == ["dynamodb", "get-item"]:
    same = {"M": {"status": {"S": "COMPLETED"}}}
    print(json.dumps({"Item": {"result": {"S": "INVALID"}, "rules_version": {"S": "v1"},
                               "state_before": same, "state_after": same}}))
elif args[:2] in (["s3", "cp"], ["s3", "rm"], ["dynamodb", "delete-item"]):
    pass
else:
    sys.exit("fake aws: unexpected call " + " ".join(args))
"""


@unittest.skipUnless(shutil.which("bash") and os.name != "nt", "needs bash and executable scripts")
class SmokeScriptTests(unittest.TestCase):
    def run_smoke(self, student_changes):
        with tempfile.TemporaryDirectory() as tmp:
            for name, body in (("aws", FAKE_AWS), ("terraform", FAKE_TERRAFORM)):
                path = Path(tmp) / name
                path.write_text(textwrap.dedent(body))
                path.chmod(0o755)
            env = {**os.environ, "PATH": tmp + os.pathsep + os.environ["PATH"],
                   "FAKE_STATE_DIR": tmp, "FAKE_STUDENT_CHANGES": "1" if student_changes else "0"}
            env.pop("SMOKE_STUDENT_ID", None)
            return subprocess.run(["bash", str(ROOT / "scripts" / "smoke_test.sh")], env=env,
                                  capture_output=True, text=True, timeout=60)

    def test_fails_when_the_student_item_changes_even_if_the_audit_record_does_not(self):
        unchanged = self.run_smoke(student_changes=False)
        self.assertEqual(unchanged.returncode, 0, unchanged.stderr)
        self.assertIn("student S-001 unchanged at version 7", unchanged.stdout)

        changed = self.run_smoke(student_changes=True)
        self.assertNotEqual(changed.returncode, 0)
        self.assertIn("student S-001 changed during the smoke test", changed.stderr)


if __name__ == "__main__":
    unittest.main()
