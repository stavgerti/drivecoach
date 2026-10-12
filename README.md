# Stav Gerti — DriveCoach

Private take-home assignment. Do not publish this repository or its synthetic
student records. The supplied data is copied without modification.

## Current implementation

This is the verified local processing core, not a deployed AWS application.
It uses Python 3.10+ and only the standard library. Cloud ingestion, persistent
storage, infrastructure, deployment and CI/CD remain to be implemented.

```text
Supplied lesson CSVs -> validation + speed normalization -> metrics
                                                         |
versioned rules_v1.json ----------------------------------+
                                                         v
                                  rule result + matched conditions
                                                         |
students.csv -> starting state -> chronological state transitions
                                                         |
                                                         v
                        local_report.json: metrics, audit, final states
```

`drivecoach/engine.py` contains cloud-independent parsing, event counting,
metrics, rule evaluation, and state transitions. `drivecoach/__main__.py` runs
the complete local simulation and writes its report.

## Run locally

From this directory:

```bash
python -m unittest discover -s tests -v
python -m drivecoach --data-dir sample_data --report results/local_report.json
```

Use `--rules path/to/rules.json` to select another configuration without editing
the code. Rules are validated and operators are selected from an explicit
allowlist; configuration is never executed as code.

Configuration validation happens once in `load_rules`. `evaluate` expects that
validated configuration. Event counting uses `itertools.groupby` to split the
measurements into consecutive matching/non-matching runs, then counts and merges
the runs that qualify. Numeric input validation is shared between headers and
samples. Detailed results live in the JSON report; console output is one summary.

The simulator exits with a nonzero code when files fail validation. It retains
error reasons in the report; a report containing errors is a partial result.
Malformed files are processing errors, distinct from a correctly parsed lesson
classified INVALID because it is too short.

The command scans the provided files and sorts by `started_at`, rather than
running the upload script. This verifies business logic locally; it does not
demonstrate correct ordering or atomic updates under concurrent AWS events.

## Local results on the supplied data

16 input files, 15 unique lessons, one identical retry, no processing errors.
These are local simulation results; the assignment's required deployment run
still needs to be performed and compared against them.

| Lesson | Student | Result | Score |
| --- | --- | --- | ---: |
| L-1001 | S-001 | PASS | 90.44 |
| L-1002 | S-001 | PASS | 88.19 |
| L-1003 | S-001 | PASS | 90.57 |
| L-1004 | S-002 | PASS | 91.74 |
| L-1005 | S-002 | REVIEW | 72.00 |
| L-1006 | S-002 | PASS | 91.42 |
| L-1007 | S-002 | REVIEW | 60.72 |
| L-1007_retry1.csv | S-002 | Duplicate of L-1007; no second state update | — |
| L-1008 | S-002 | PASS | 91.83 |
| L-1009 | S-003 | REVIEW | 68.61 |
| L-1010 | S-003 | FAIL | 34.91 |
| L-1011 | S-003 | PASS | 90.52 |
| L-1012 | S-004 | REVIEW | 65.29 |
| L-1013 | S-004 | PASS | 86.77 |
| L-1014 | S-004 | INVALID (8 minutes) | 13.77 |
| L-1015 | S-004 | FAIL | 49.91 |

| Student | Program | Completed lessons | Reviews | Next type | Status | Final score |
| --- | --- | ---: | ---: | --- | --- | ---: |
| S-001 | STANDARD | 12 | 0 | REGULAR | COMPLETED | 89.73 |
| S-002 | STANDARD | 5 | 2 | REGULAR | ACTIVE | — |
| S-003 | EXTENDED | 7 | 0 | REGULAR | ACTIVE | — |
| S-004 | EXTENDED | 10 | 2 | REGULAR | INSTRUCTOR_REVIEW | — |

The JSON report retains full precision; display values above are rounded only
for readability. Each audit entry includes the metrics, matched conditions,
rules version and configuration digest, raw rule result, state-effective result,
state before/after, a state-change explanation, and a UTC evaluation timestamp.
The report also retains the rules snapshot used for this run.

## Assumptions

- Samples must be uniform at 50 Hz, start at t_ms=0, and have finite numeric
  values. Missing/repeated samples, unsupported units and malformed headers
  produce processing errors rather than invented measurements.
- Speed in mph is multiplied by 1.609344. Speed limits always remain in km/h.
- When no sample has speed above 2 km/h, moving average speed is defined as 0.
- A run must independently contain at least 15 qualifying samples. Qualifying
  runs separated by fewer than 50 non-qualifying samples merge transitively.
  Short spikes do not qualify or bridge events. All data uses 50 Hz.
- `lesson_id` is the deduplication key. A content fingerprint excludes only
  `uploaded_at`. An identical retry is recorded as a duplicate; conflicting
  content for the same ID is an error, and neither variant is applied.
- Lessons with identical start timestamps are ordered by lesson_id.
- PASS does not reset review_count; the specification only resets it when
  STANDARD moves to EXTENDED. FAIL preserves next_lesson_type because its
  specification does not define a replacement value.
- Report both raw rule_result and state-effective result. REVIEW above the
  program limit becomes FAIL for an ACTIVE student. Inactive students retain
  their state while subsequent lessons still receive a raw rule evaluation.
- Historical completed lessons have no supplied scores. Final score averages
  only REGULAR PASS lessons that updated the student within this system.
  PRACTICE and later lessons after completion do not alter the final score.
- This run explicitly selects v1. Automatic rules selection by effective date
  and switching configurations in AWS are future work.
- Student names, identity numbers, birthdays and contacts are discarded by the
  simulation. They are not included in console output or the result report.
  The original synthetic student file remains private in sample_data.

## Starter-kit findings

- An identical lesson retry has a different filename and uploaded_at. Whole-file
  hashes alone would incorrectly classify it as new content.
- CAR-03 lesson speeds are mph while other lessons use kmh.
- L-1014 is only 8 minutes long; duration validation must precede FAIL conditions.
- The supplied upload order is chronological within each student, but event
  processing in AWS can still complete out of order.
- Starter Terraform explicitly enables public S3 reads, grants the processing
  role all actions on all resources, and includes a plaintext default API key.
  It must be replaced or repaired before deployment. It is not copied into this
  implementation or deployed by the local command.
- Starter `force_destroy=true` permits deleting a nonempty bucket during destroy.

## Verification

19 unit tests cover event duration/gap boundaries, chained merging, ignored short
spikes, known trip distance, strict speed thresholds, score clamping, mph,
malformed inputs, retry identity/conflicts, rule priority and thresholds,
configuration changes, review escalation, completion score denominators,
inactive states, chronological application, and audit records after completion.
They also cover empty input, short spikes between qualified runs, and rejection
of unsupported rule operators during configuration loading.
The complete provided dataset was also processed successfully.

## Next implementation work

Private encrypted S3 storage, S3-triggered Lambda, DynamoDB storage and atomic
idempotent writes, secure configuration, deployment/destroy commands, GitHub
Actions and the live data run. Set the required AWS $10 budget alert before
deploying. The cloud adapter must handle retries, concurrent updates and ordering;
the in-memory simulator is not a substitute for those guarantees.

With another week: add replay/DLQ handling, authenticated read endpoints,
CloudWatch alarms, immutable rules versions with controlled activation, load
tests for late arrivals and concurrent ingestion, and an instructor timeline.
