"""Local simulation; does not connect to AWS or log student personal details."""

import argparse
import csv
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from .engine import (
    ValidationError, apply_result, compute_metrics, evaluate, load_rules,
    parse_lesson, utc_time,
)


def starting_states(path: Path, rules: dict) -> dict[str, dict]:
    states = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            student_id = row["student_id"]
            if not student_id or student_id in states:
                raise ValidationError("Missing or duplicate student ID")
            if row["program"] not in rules["programs"]:
                raise ValidationError("Unknown student program")
            if row["status"] not in {"ACTIVE", "COMPLETED", "INSTRUCTOR_REVIEW"}:
                raise ValidationError("Unknown student status")
            if row["next_lesson_type"] not in {"REGULAR", "PRACTICE"}:
                raise ValidationError("Unknown next lesson type")
            completed, reviews = int(row["lessons_completed"]), int(row["review_count"])
            if min(completed, reviews) < 0:
                raise ValidationError("Negative student counters")
            # Deliberately discard names, identity numbers, birthdays and contacts.
            states[student_id] = {
                "program": row["program"], "lessons_completed": completed,
                "review_count": reviews, "next_lesson_type": row["next_lesson_type"],
                "status": row["status"], "final_score": None,
                "regular_pass_score_sum": 0.0, "regular_pass_score_count": 0,
            }
    return states


def simulate(data_dir: Path, rules: dict) -> dict:
    states = starting_states(data_dir / "students.csv", rules)
    lessons, duplicates, errors = {}, [], []
    conflicts = set()
    for path in sorted((data_dir / "lessons").rglob("*.csv")):
        relative = path.relative_to(data_dir).as_posix()
        try:
            lesson = parse_lesson(path)
            lesson_id = lesson.headers["lesson_id"]
            if lesson.headers["student_id"] not in states:
                raise ValidationError("Unknown student")
            if lesson_id in lessons:
                original, original_path = lessons[lesson_id]
                if original.fingerprint != lesson.fingerprint:
                    conflicts.add(lesson_id)
                    raise ValidationError("Conflicting content for the same lesson ID")
                duplicates.append({"source": relative, "lesson_id": lesson_id,
                                   "duplicate_of": original_path})
            else:
                lessons[lesson_id] = (lesson, relative)
        except ValidationError as exc:
            errors.append({"source": relative, "reason": str(exc)})

    rules_digest = hashlib.sha256(json.dumps(rules, sort_keys=True).encode()).hexdigest()
    audit = []
    for lesson, source in sorted(lessons.values(), key=lambda item: (
            utc_time(item[0].headers["started_at"]), item[0].headers["lesson_id"])):
        lesson_id = lesson.headers["lesson_id"]
        if lesson_id in conflicts:
            continue
        student_id = lesson.headers["student_id"]
        before = dict(states[student_id])
        metrics = compute_metrics(lesson)
        evaluation = evaluate(metrics, rules)
        after, effective_result, state_reason = apply_result(
            before, lesson.headers["lesson_type"], evaluation["result"],
            metrics["lesson_score"], rules,
        )
        states[student_id] = after
        audit.append({
            "lesson_id": lesson_id, "student_id": student_id, "source": source,
            "started_at": lesson.headers["started_at"],
            "lesson_type": lesson.headers["lesson_type"],
            "rules_version": rules["version"], "rules_digest": rules_digest,
            "metrics": metrics, "rule_result": evaluation["result"],
            "result": effective_result, "reasons": evaluation["reasons"],
            "state_reason": state_reason, "state_changed": before != after,
            "state_before": before, "state_after": after,
            "evaluated_at": datetime.now(timezone.utc).isoformat(),
        })
    return {"rules_snapshot": rules, "lessons": audit, "duplicates": duplicates,
            "errors": errors, "students": states}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--rules", type=Path)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    rules = load_rules(args.rules or args.data_dir / "rules_v1.json")
    report = simulate(args.data_dir, rules)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n",
                           encoding="utf-8")
    for lesson in report["lessons"]:
        metrics = lesson["metrics"]
        print(f'{lesson["lesson_id"]}: {lesson["result"]}, '
              f'score={metrics["lesson_score"]:.2f}, '
              f'state={lesson["state_reason"]}')
    print(f'{len(report["lessons"])} evaluated; {len(report["duplicates"])} duplicate; '
          f'{len(report["errors"])} error(s).')
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
