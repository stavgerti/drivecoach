# DriveCoach

[![ci-cd](https://github.com/stavgerti/drivecoach/actions/workflows/ci-cd.yml/badge.svg?event=push)](https://github.com/stavgerti/drivecoach/actions/workflows/ci-cd.yml)

Serverless, event-driven backend that scores driving lessons recorded by in-car telemetry boxes.

Each car uploads a CSV of a lesson (50 samples a second, 15 to 30 minutes) to S3. A Lambda validates the file, computes the driving metrics, applies a versioned rule set to decide **PASS**, **REVIEW**, **FAIL** or **INVALID**, updates the student's progress through their training program, and stores a full audit record of the decision.

**Stack:** Python · AWS Lambda · S3 · DynamoDB · CloudWatch · Terraform · GitHub Actions (OIDC)

## Highlights

- **Arrival order does not matter.** A student's progress is rebuilt from their starting state over all their lessons sorted by `started_at`, so files that arrive late, out of order or at the same time give the same result. Verified by uploading all 16 sample files in reverse order to AWS.
- **Exactly-once effect.** Duplicate uploads are detected with a content fingerprint and skipped. A different file with a known `lesson_id` is flagged as a conflict and never overwrites the saved lesson.
- **Atomic writes with optimistic locking.** The lesson, its audit record and the student's new state are written in one DynamoDB transaction, guarded by a version number and retried on conflict.
- **Rules change without a redeploy.** Rule sets are versioned JSON files in S3, each with an `effective_from` date. Every lesson is judged by the rules in force on the day it happened.
- **Fully auditable.** Every decision records the rules version, metrics, matched rules, result, and the student's state before and after.
- **Secure by default.** Private encrypted storage, least-privilege IAM, no stored AWS keys (GitHub OIDC), actions pinned to commit SHAs, and no personal data in the database or logs.
- **Infrastructure as code and continuous delivery.** One `terraform apply` builds everything. Every push is tested, and a one-click deploy from `main` applies Terraform and verifies the live system with a health check and a smoke test.
- **Cheap to run.** About **$1.25 a month** at 200 cars × 3 lessons a day.

## Architecture

![DriveCoach architecture](docs/architecture.png)

| Part | What it does and why |
|---|---|
| `src/core.py` | All the business logic: parsing, metrics, rules and student progress. It has no AWS code, so it is tested locally in seconds. |
| `src/handler.py` | The Lambda. It reads the file from S3, calls `core.py` and writes the result to DynamoDB. |
| S3 | The cars already upload files, so an upload is the trigger. Rule sets live in the same bucket under `rules/`, not in the code. |
| Lambda | Runs only when a file arrives. One lesson takes 1 to 2 seconds and about 141 MB of memory. |
| DynamoDB | Two on-demand tables: `lessons` (one item per lesson) and `students` (one item per student). |
| Terraform | `infra/` builds the system. `infra/ci/` builds the role GitHub Actions deploys with. It is applied by hand, so CI cannot change its own permissions. State is in S3 with native locking. |

### How one file is processed

1. The Lambda parses and validates the file. If it is malformed, the reason is logged and nothing is saved.
2. It fingerprints the file (SHA-256 of everything except `uploaded_at`). If the `lesson_id` already exists:
   - same fingerprint: a retried upload, skipped.
   - different fingerprint: a conflicting file, logged and never written.
3. It computes the metrics and evaluates the rules. Then it inserts the lesson into the student's lesson list, sorts it by `started_at`, and replays the student's progress from the starting state. A late lesson lands in its correct place.
4. It writes the lesson (with its audit record) and the student's new state in a single DynamoDB transaction:
   - The lesson is written only if its `lesson_id` does not exist yet, so two concurrent copies count once.
   - The student is written only if its `version` has not changed since it was read, so two lessons of the same student processed in parallel cannot overwrite each other.
   - On a cancelled transaction the Lambda re-reads and retries, up to 5 times. After that it fails without writing, and Lambda retries the whole event later.
   - If the Lambda crashes midway, nothing is written, so the retry processes the lesson normally.

## Design decisions

1. An event needs at least 15 consecutive samples. A shorter run is sensor noise: it is not an event, and it neither breaks nor bridges the 50-sample gap between two events.
2. Speeding means strictly more than `speed_limit_kmh + 5`, after converting mph to km/h (× 1.609344).
3. Only 50 Hz files are accepted. The event rules count samples, so another rate would silently give wrong results. Rejecting it is safer.
4. `final_score` is the average of the passed REGULAR lessons processed by the system. Lessons from before the system have no score.
5. When a REVIEW exceeds `max_reviews`, the audit keeps `rule_result` REVIEW and the final `result` is FAIL. In the EXTENDED program, `review_count` still counts that last review.
6. A FAIL does not change `next_lesson_type`.
7. The lesson type is taken from the file header as is, not checked against the student's `next_lesson_type`.
8. A retry is the same `lesson_id` with the same content (except `uploaded_at`). The same id with different content is a conflict: logged, not saved, not counted.
9. A lesson of an unknown student is logged and not saved.
10. Lessons are applied in `started_at` order whatever order the files arrive in, with `lesson_id` as a tie-breaker. INVALID lessons are not part of a student's history, because they never change a student.
11. When a late lesson changes a student's progress, decisions already saved for later lessons are not rewritten: they show what was decided at the time. The new audit record lists the lessons it was placed before (`placed_before`), and the student's current state is always correct.

## Versioned rules

Every file in `rules/` in the bucket is one version of the rules, and says from which day it applies (`effective_from`). For every lesson, the Lambda uses the newest version whose `effective_from` is on or before the lesson's `started_at`.

Publishing a new version is a file upload, with no deploy:

```bash
aws s3 cp rules_v2.json "s3://$(terraform -chdir=infra output -raw raw_bucket)/rules/v2.json"
```

- Lessons from that day on use v2. Older lessons, even if their file arrives late, keep the version that was in force when they happened.
- Every audit record stores `rules_version`, and old rule files stay in S3, so any past decision can be explained.
- The list of rule files is read on every lesson, so a new version takes effect immediately, at a cost of about 0.1 seconds per lesson (about $0.09 a month at 200 cars).
- A malformed rules file, or two files starting on the same day, is skipped and logged as `bad_rules_file`, which raises the rejected-files alarm. A lesson from before the first rules version is rejected.
- Terraform uploads v1 from `sample_data/rules_v1.json`. The tests cover a second version.

## Security

| Area | How |
|---|---|
| Storage | The S3 bucket blocks all public access, is encrypted (AES-256) and refuses non-HTTPS requests. DynamoDB is encrypted at rest. The Terraform state bucket is private, encrypted and versioned. |
| Least privilege | The Lambda can read only `incoming/` and `rules/`, get and put items in its two tables, and write its own logs. The CI role can manage only `drivecoach-*` resources and pass roles only to Lambda. Its own name is outside that prefix, so it cannot escalate its permissions. |
| No long-lived secrets | CI authenticates with GitHub OIDC, so there are no AWS access keys anywhere. The role trusts the repository's immutable owner and repo ids, not just its name, so a new repository with the same name cannot assume it. |
| Supply chain | GitHub Actions are pinned to commit SHAs, and Dependabot proposes updates weekly. |
| Personal data | Kept out of the repository, DynamoDB and the logs. Log lines carry only ids, results and reasons. |

## Observability

Every log line from `handler.py` is a JSON object with an `event` field (`lesson_processed`, `duplicate_skipped`, `conflict`, `bad_file`, `unknown_student`, `bad_rules_file`, `retrying`) and only ids, results and reasons.

Two CloudWatch alarms (`infra/alarms.tf`), evaluated every 5 minutes:

| Alarm | Fires when | How |
|---|---|---|
| `drivecoach-lambda-errors` | the Lambda fails (crash, timeout, or gave up after 5 retries) | Lambda's built-in error metric |
| `drivecoach-rejected-files` | a lesson file is malformed, conflicts with a saved lesson or belongs to an unknown student, or a rules file is malformed | A metric filter on the JSON logs. These files are handled without an error, so the first alarm would not see them. |

Tested on AWS: a malformed upload put `drivecoach-rejected-files` into ALARM 33 seconds later.

## Deploy

Once per AWS account, create the state bucket and the CI role:

```bash
aws s3api create-bucket --region us-east-1 --bucket drivecoach-tfstate-<account-id>
aws s3api put-bucket-versioning --bucket drivecoach-tfstate-<account-id> --versioning-configuration Status=Enabled
terraform -chdir=infra/ci init
terraform -chdir=infra/ci apply
```

The bucket name is set in `infra/versions.tf` and `infra/ci/versions.tf`.

Deploy and destroy are one command each (after `terraform -chdir=infra init`):

```bash
terraform -chdir=infra apply
terraform -chdir=infra destroy
```

`destroy` deliberately keeps `infra/ci` and the state bucket. To remove them too, run `terraform -chdir=infra/ci destroy` and delete the bucket.

### CI/CD

`.github/workflows/ci-cd.yml`:

| Job | When | What |
|---|---|---|
| `test` | every pull request and push to `main` | unit tests, `terraform fmt -check`, `terraform validate` |
| `deploy` | started by hand on `main` (Actions → ci-cd → Run workflow) | assumes the deploy role with OIDC and runs `terraform apply` |
| `verify` | after deploy | health check (Lambda, tables, rules file) and an end-to-end smoke test |

Deploys are manual so that the repository's checks do not depend on a live AWS account.

The smoke test uploads a 1-second lesson and waits for its result. A lesson that short is INVALID, and INVALID lessons never change a student, so the test is safe to run against live data. It checks that the student did not change, then deletes the file and the saved lesson even if the test failed. Run it with `./scripts/smoke_test.sh`.

## Run it

The system starts when a lesson file lands in the bucket (region `us-east-1`):

```bash
./scripts/upload_lessons.sh "$(terraform -chdir=infra output -raw raw_bucket)"
aws dynamodb get-item --table-name drivecoach-lessons --key '{"lesson_id": {"S": "L-1015"}}'
aws dynamodb get-item --table-name drivecoach-students --key '{"student_id": {"S": "S-004"}}'
```

Every processed lesson writes one JSON line to the log group `/aws/lambda/drivecoach-process-lesson`.

## Tests

```bash
python -m unittest discover -s tests
```

Standard library only (Python 3.14). `test_handler.py` uses in-memory fakes of S3 and DynamoDB, so the tests need no AWS account and no `boto3`.

## Results on the sample data

`sample_data/` holds 16 lesson files from 3 cars and 4 students. They cover the edge cases:

- `L-1007_retry1.csv` is `L-1007` uploaded again 14 minutes later, identical except `uploaded_at`. Without duplicate detection, S-002 would get the lesson twice.
- `L-1009`, `L-1010` and `L-1011` (CAR-03) report speed in mph.
- `L-1014` is 8 minutes long, below the 15-minute minimum, so it is INVALID.
- The upload order mixes cars and dates.

Running `scripts/upload_lessons.sh` against the deployment (16 uploads, 5 seconds apart) gave 16 invocations: 15 lessons processed, 1 duplicate skipped, 0 errors.

| Lesson | Student | Type | Result | Score |
|---|---|---|---|---|
| L-1001 | S-001 | REGULAR | PASS | 90.44 |
| L-1002 | S-001 | REGULAR | PASS | 88.19 |
| L-1003 | S-001 | REGULAR | PASS | 90.57 |
| L-1004 | S-002 | REGULAR | PASS | 91.74 |
| L-1005 | S-002 | REGULAR | REVIEW | 72.00 |
| L-1006 | S-002 | PRACTICE | PASS | 91.42 |
| L-1007 | S-002 | REGULAR | REVIEW | 60.72 |
| L-1008 | S-002 | PRACTICE | PASS | 91.83 |
| L-1009 | S-003 | REGULAR | REVIEW | 68.61 |
| L-1010 | S-003 | PRACTICE | FAIL | 34.91 |
| L-1011 | S-003 | REGULAR | PASS | 90.52 |
| L-1012 | S-004 | REGULAR | REVIEW | 65.29 |
| L-1013 | S-004 | PRACTICE | PASS | 86.77 |
| L-1014 | S-004 | REGULAR | INVALID | 13.77 |
| L-1015 | S-004 | REGULAR | FAIL | 49.91 |

Final state of every student:

| Student | Program | Lessons completed | Reviews | Next lesson | Status | Final score |
|---|---|---|---|---|---|---|
| S-001 | STANDARD | 12 | 0 | REGULAR | COMPLETED | 89.73 |
| S-002 | STANDARD | 5 | 2 | REGULAR | ACTIVE | |
| S-003 | EXTENDED | 7 | 0 | REGULAR | ACTIVE | |
| S-004 | EXTENDED | 10 | 2 | REGULAR | INSTRUCTOR_REVIEW | |

The unit tests assert the same numbers. `tests/test_handler.py` runs the files through the Lambda code in the original order, in reverse and in a random order, and checks that the final states match.

On AWS, I then recreated both tables and uploaded the 16 files in **reverse** order. Results and final states were identical. 10 lessons arrived after lessons that happened later, and each was placed correctly (listed in the audit record's `placed_before`).

I also tested the transaction on the live tables without touching the data above: a temporary student and a copy of `L-1001` with new ids produced, in one write, a PASS in `lessons` and the student going from 0 to 1 lessons at version 1. The temporary data was then removed and the 4 students and 15 lessons verified unchanged.

## Cost estimate

200 cars × 3 lessons a day is about **18,000 lessons a month**. Measured on the deployment: a lesson file is about 2 MB, processing takes about 1.5 seconds (2 seconds used below) at 256 MB, and a saved lesson is under 1 KB. Prices are us-east-1 on-demand, from the AWS pricing pages and Pricing API.

| Item | Calculation | Per month |
|---|---|---|
| Lambda compute (arm64) | 18,000 × 2 s × 0.25 GB = 9,000 GB-s × $0.0000133334 | $0.12 |
| Lambda requests | 18,000 × $0.20 per million | $0.004 |
| S3 uploads (PUT) | 18,000 × $0.005 per 1,000 | $0.09 |
| S3 reads (GET) | 18,000 × $0.0004 per 1,000 | $0.01 |
| S3 storage | 36 GB more every month × $0.023 per GB | $0.41 in the first month, then $0.83 more every month |
| DynamoDB writes | transactions cost double and the student item grows with its history: about 8 WCU per lesson, 144,000 × $0.625 per million | $0.09 |
| DynamoDB reads | 2 reads per lesson, 36,000 × $0.125 per million | $0.005 |
| DynamoDB storage | about 18 MB a month (first 25 GB free) | $0.00 |
| CloudWatch Logs | about 0.5 KB per lesson, 9 MB × $0.50 per GB | $0.005 |
| CloudWatch alarms and custom metric | 2 × $0.10 + 1 × $0.30 | $0.50 |
| **Total** | | **about $1.25 in the first month** |

The Lambda free tier would cover all Lambda cost. The only cost that keeps growing is the raw files: after a year S3 holds about 430 GB, about $10 a month. Decisions are already in DynamoDB and old raw files are needed only for audits, so a lifecycle rule moving them to Glacier after a few months would remove most of it.

## Scaling

**Late files.** A lesson's result depends only on its own file, so it is correct whenever it arrives. Progress depends on order, so it is replayed in `started_at` order on every lesson, using the rules in force on the lesson's day. Two product questions remain open:
- A late lesson can change an earlier outcome, for example take away COMPLETED. That should not happen silently: the new audit record should name the decision it supersedes, and the instructor should be notified.
- Whether a late lesson should be judged by the rules of the day it happened (the current behavior) or the day it arrived.

**100 times more cars.** That is 20,000 cars and about 1.8 million lessons a month, arriving in bursts when lessons end. Lambda and DynamoDB scale on their own, and every student is one small item. Three things would change:
- An SQS FIFO queue between S3 and the Lambda, grouped by student, so each student's lessons are processed one at a time while different students run in parallel. Failed messages go to a dead-letter queue for replay.
- Raw files grow by about 3.6 TB a month, so archiving to Glacier becomes necessary.
- Reserved concurrency on the Lambda, so an upload burst does not exhaust the account's limit.

Running costs would still be tens of dollars a month (about $12 Lambda, $9 S3 uploads, $5 DynamoDB).

## Lessons learned

- **GitHub's OIDC subject changed.** The first deploy from Actions was refused: GitHub now sends the owner and repo ids in the token subject (`repo:owner@id/name@id`). Trusting those ids fixed it, and is safer than trusting the name alone.
- **Line endings caused redeploys.** On Windows, git checked out `rules_v1.json` with CRLF, while CI had LF, so every deploy re-uploaded the file. Forcing LF for all text files (`.gitattributes`) made local and CI deploys identical.

## Known limitations

- **Student items grow** by about 170 bytes per lesson. That is fine for hundreds of lessons per student (an item can be 400 KB), but thousands would need the history in its own table.
- **Rejected files are only logged.** They are not kept for reprocessing yet (dead-letter queue).
- **The smoke test** uses an INVALID lesson on purpose, so it never changes a real student. Progress logic is covered by the unit tests, the real run above and the temporary-student test.
- **No read API yet**, and alarms are visible in the CloudWatch console but do not notify anyone. The next step is an SNS topic with email.

## Roadmap

- **Instructor API with real authorization.** Instructors sign in (for example with Cognito) and see only their own students, based on the lessons' `instructor_id`, with no personal data in responses.
- **Plausibility checks on sensor data.** Today a file is checked for validity, not believability. A faulty box can report 50 m/s² acceleration, jumping timestamps or 0 to 120 km/h in one sample, and the student would fail because of the hardware. Suspicious lessons should go to an instructor instead of being scored.
- **Rules impact preview.** Before switching to a new rules version, replay past lessons through it and show the impact, for example "12 students would move from PASS to REVIEW". This builds on versioned rules and state replay, which already exist.
- **Notify on changed outcomes.** Detect when a late lesson changes a student's progress and notify the instructor.
- **Load test at 100× scale.** Send about 1.8 million synthetic lessons, measure latency, cost and failure points, and add the SQS queue and dead-letter queue that scale needs.
