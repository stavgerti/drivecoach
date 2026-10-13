# Stav Gerti

DriveCoach backend: every lesson file a car uploads to S3 becomes a stored decision
(PASS, REVIEW, FAIL or INVALID), an audit record and an updated student state.
Required level, deployed on AWS with Terraform and GitHub Actions.

## Architecture

```mermaid
flowchart LR
    box["In-car box<br/>(scripts/upload_lessons.sh)"] -->|"PUT incoming/car/date/lesson.csv"| s3[("S3 bucket<br/>private, encrypted, TLS only")]
    s3 -->|"ObjectCreated *.csv"| fn["Lambda<br/>handler.py + core.py"]
    rules["S3 rules/v1.json"] -->|"loaded once per container"| fn
    fn -->|"result, metrics, audit"| lessons[("DynamoDB<br/>lessons")]
    fn -->|"progress, no personal data"| students[("DynamoDB<br/>students")]
    fn -->|"JSON log lines"| logs["CloudWatch Logs<br/>14 days"]
    gh["GitHub Actions<br/>test, deploy, verify"] -->|"OIDC, no stored keys"| aws["terraform apply<br/>+ smoke test"]
```

| Part | Why |
|---|---|
| `src/core.py` | All the logic (parsing, metrics, rules, student state) as pure Python with no AWS, so it is tested in seconds on any machine. |
| `src/handler.py` | Thin Lambda wrapper: reads the file from S3, runs `core`, writes to DynamoDB. |
| S3 | The boxes already upload files; the upload event is the trigger. Rules live in the same bucket under `rules/`, separate from code. |
| Lambda | Runs only when a file arrives. A lesson takes about 1 to 2 seconds and 141 MB. |
| DynamoDB | Two key-value tables, pay per request: `lessons` (keyed by `lesson_id`) and `students` (keyed by `student_id`). |
| Terraform | `infra/` is the application; `infra/ci/` is the CI role, applied by hand so CI cannot change its own permissions. State is in S3 with locking. |

### How one file is processed

1. Read and validate the file. A malformed file is logged with its reason and dropped (nothing is stored).
2. Fingerprint it (SHA-256 of the content without `uploaded_at`). If the `lesson_id` already exists: same fingerprint means a retry and is skipped; a different fingerprint is a conflict, logged and never overwritten.
3. Compute the metrics, evaluate the rules, apply the result to the student's state.
4. Store the lesson with its audit record (rules version, metrics, matched conditions, result, state before and after, timestamp) and the new student state in one `TransactWriteItems`: both are written or neither is.
   - The lesson is written only if its `lesson_id` does not exist yet, so two copies arriving at the same moment count once.
   - The student carries a `version` and is written only if it is unchanged since it was read (optimistic locking), so two lessons of one student processed in parallel cannot overwrite each other.
   - A cancelled transaction is redone from a fresh, strongly consistent read, up to five times. After that the invocation fails without writing anything and Lambda retries the event.
   - A crash before or during the write leaves nothing behind, so the retry processes the lesson normally instead of skipping it as a duplicate.

## Deploy and destroy

Once per AWS account, by hand:

```bash
aws s3api create-bucket --region us-east-1 --bucket drivecoach-tfstate-<account-id>
aws s3api put-bucket-versioning --bucket drivecoach-tfstate-<account-id> --versioning-configuration Status=Enabled
terraform -chdir=infra/ci init
terraform -chdir=infra/ci apply
```

The bucket name is set in `infra/versions.tf` and `infra/ci/versions.tf`.

Deploy (one command, after `terraform -chdir=infra init`):

```bash
terraform -chdir=infra apply
```

Destroy (one command):

```bash
terraform -chdir=infra destroy
```

`infra/ci` and the state bucket are left in place by design; remove them with `terraform -chdir=infra/ci destroy` and by deleting the bucket.

Every push to `main` deploys automatically through `.github/workflows/ci-cd.yml`:

| Job | Runs on | Does |
|---|---|---|
| `test` | every push and pull request | unit tests, `terraform fmt -check`, `terraform validate` |
| `deploy` | push to `main` | assumes `github-deploy-drivecoach` through OIDC, `terraform apply` |
| `verify` | after deploy | health check (function, tables, rules file) and an end-to-end smoke test |

The smoke test uploads a 1-second lesson and waits for its audit record. The lesson is INVALID, so it cannot change any student, and it belongs to a COMPLETED student, so it could not change that student either. The script asserts the state did not change and deletes the file and the row afterwards, even on failure. Run it by hand with `./scripts/smoke_test.sh`.

## Run it

The system is event driven and has no public endpoint at this level: it runs when a lesson file lands in the bucket (region `us-east-1`). With credentials for the account:

```bash
./scripts/upload_lessons.sh "$(terraform -chdir=infra output -raw raw_bucket)"
aws dynamodb get-item --table-name drivecoach-lessons --key '{"lesson_id": {"S": "L-1015"}}'
aws dynamodb get-item --table-name drivecoach-students --key '{"student_id": {"S": "S-004"}}'
```

Each lesson's processing is one JSON line in the log group `/aws/lambda/drivecoach-process-lesson`.

## Results

`scripts/upload_lessons.sh` was run against the deployment, uploading the 16 files in field order with 5 seconds between them. 16 invocations, 15 lessons processed, 1 retry skipped (`L-1007_retry1`), 0 errors.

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

`tests/test_core.py` asserts every result and final state above; `tests/test_handler.py` replays the same upload order through the handler and asserts the final states.

The transaction was also checked against the live tables without touching the data above: a temporary ACTIVE student and a valid copy of `L-1001` under new ids gave PASS in `lessons` and, in the same write, `lessons_completed` 0 to 1 and `version` 1 in `students`. The temporary items were then deleted and the four students and 15 lessons compared equal to a snapshot taken before.

## Assumptions

1. An event is a run of at least 15 qualifying samples. A shorter run is noise: it is not an event and does not split or bridge the 50-sample gap between two events.
2. `pct_time_over_limit` counts samples strictly above `speed_limit_kmh + 5`, after converting mph with 1.609344.
3. Only 50 Hz files are accepted. Event thresholds are defined in samples, so another rate would change their meaning; such a file is rejected rather than scored wrongly.
4. `final_score` averages the REGULAR lessons that passed in this system. Lessons completed before the system have no score.
5. A REVIEW that exceeds `max_reviews` is stored with `rule_result` REVIEW and `result` FAIL. In EXTENDED, `review_count` keeps that last increment.
6. FAIL does not change `next_lesson_type`; the assignment does not define it.
7. The lesson type comes from the file header. It is recorded as is, not checked against the student's `next_lesson_type`.
8. A retry is the same `lesson_id` with the same content except `uploaded_at`. Same id with other content is a conflict: logged, not stored, not applied.
9. A lesson for an unknown student is logged and not stored.
10. A malformed file is logged and dropped. Replaying failed files is Level 2 (dead letter queue).
11. Lessons are applied to a student in the order they arrive. Section 7 asks for `started_at` order; with the provided upload order the two are the same for every student, so the results above are correct, but the system does not enforce it. See the limitations below.

## What I found and changed in the starter kit

The starter Terraform and script were committed unchanged first (`375d340`), so each fix below is its own commit.

| Found | Risk | Fix |
|---|---|---|
| Bucket with all four public access blocks off and a policy letting anyone download every lesson | Student and instructor ids and driving data public on the internet | Private, explicit encryption, deny requests without TLS (`63ab6fc`) |
| Lambda role with `Action: *` on `Resource: *` ("TODO: tighten before production") | Anyone who exploits the function controls the whole account | Only `s3:GetObject` on `incoming/` and `rules/`, `GetItem`/`PutItem` on the two tables, its own log group (`6fe0b3b`) |
| Instructor API key as a variable default, stored in SSM as plain `String` | The key is in every copy of the kit and in Terraform state | Removed. Treated as leaked: in production it would also be revoked wherever it was used (`8a1dcdd`) |
| Local state, AWS provider 5 | CI cannot share state; outdated provider | S3 backend with native locking, provider 6 (`3f8c8e9`) |
| No Lambda, tables or trigger | Nothing processed the files | Added (`3c0a8c1`, `c5b9020`) |
| `students.csv` holds full names, national ids, dates of birth, phones and emails | Personal data in the repository | Only `students_progress.csv` (progress fields) is tracked (`6adccbd`). The synthetic file was added in `158c1b6` and removed in `6adccbd`, so it is still in the history between them; with real data I would purge the history and report it. Personal fields never reach DynamoDB or the logs. |

In the data:

- `L-1007_retry1.csv` is `L-1007` uploaded again 14 minutes later, identical except `uploaded_at`. Without deduplication S-002 would get the lesson twice.
- `L-1009`, `L-1010` and `L-1011` (CAR-03) record speed in mph.
- `L-1014` is 8 minutes long, under the 15 minute minimum, so it is INVALID.
- The upload order mixes cars and dates. For each student it happens to be chronological.

Found while building:

- GitHub now sends an immutable OIDC subject (`repo:owner@id/name@id`), so the first deploy was refused. The role now trusts those ids, which also stops a renamed or re-created repository with the same name from using it (`56c1a96`).
- With `autocrlf` on Windows, `rules_v1.json` had CRLF locally and LF in CI, so every deploy re-uploaded it. All text files are LF now and local and CI plans match (`68669b3`).

## Security

| Requirement | How |
|---|---|
| Private, encrypted storage | S3 blocks public access, encrypts (AES-256) and refuses non-TLS requests. DynamoDB is encrypted at rest. The state bucket is private, encrypted and versioned. |
| Least privilege | The Lambda can read two prefixes and get/put two tables. The CI role can manage only `drivecoach-*` resources, may pass a role only to Lambda, and is named outside that prefix so it cannot edit itself. Only `main` of this repository can assume it. |
| No secrets in the repository | CI authenticates with OIDC; there are no access keys anywhere. Actions are pinned to commit SHAs; Dependabot proposes updates weekly. |
| Personal data | Never in the repository (after `6adccbd`), never in DynamoDB, never in logs: log lines carry only ids, results and reasons. |

## Observability

Every log line from `handler.py` is one JSON object with an `event` field (`lesson_processed`, `duplicate_skipped`, `conflict`, `bad_file`, `unknown_student`, `retrying`) and only ids, results and reasons. Two CloudWatch alarms (`infra/alarms.tf`), both on 5-minute windows:

| Alarm | Fires when | Source |
|---|---|---|
| `drivecoach-lambda-errors` | the function fails (crash, timeout, gave up after retries) | built-in Lambda `Errors` metric |
| `drivecoach-rejected-files` | a file is malformed, conflicts with a stored lesson, or names an unknown student | a metric filter on the JSON log lines; these cases are handled, so they never count as Lambda errors |

Checked live: uploading a malformed file put `drivecoach-rejected-files` into ALARM 33 seconds later.

## Cost estimate

200 cars, 3 lessons a day each: about **18,000 lessons a month**. Measured on this deployment: a lesson file is about 2 MB, a lesson takes about 1.5 seconds (2 seconds used below) at 256 MB, and a stored lesson is under 1 KB. Prices are us-east-1, on demand, checked on the AWS pricing pages and the Pricing API.

| Item | Calculation | Per month |
|---|---|---|
| Lambda compute (arm64) | 18,000 x 2 s x 0.25 GB = 9,000 GB-s x $0.0000133334 | $0.12 |
| Lambda requests | 18,000 x $0.20 per million | $0.004 |
| S3 uploads (PUT) | 18,000 x $0.005 per 1,000 | $0.09 |
| S3 reads (GET) | 18,000 x $0.0004 per 1,000 | $0.01 |
| S3 storage | 36 GB added each month x $0.023 per GB-month | $0.41 in month 1, then +$0.83 each month |
| DynamoDB writes | transactions cost double: 4 write units per lesson, 72,000 x $0.625 per million | $0.05 |
| DynamoDB reads | 2 strongly consistent reads per lesson, 36,000 x $0.125 per million | $0.005 |
| DynamoDB storage | about 18 MB a month (first 25 GB free) | $0.00 |
| CloudWatch Logs | about 0.5 KB per lesson, 9 MB x $0.50 per GB | $0.005 |
| CloudWatch alarms and custom metric | 2 x $0.10 + 1 x $0.30 | $0.50 |
| **Total** | | **about $1.20 in month 1** |

The Lambda free tier (1 million requests and 400,000 GB-seconds a month) would cover all of the Lambda line. The only cost that grows is keeping every raw file: after a year S3 holds about 430 GB, about $10 a month. Decisions are already in DynamoDB and old raw files are only needed for audits, so a lifecycle rule moving them to a Glacier storage class after a few months would remove most of that cost (it adds a small per-file transition charge, worth it for files kept long term).

## Known limitations

- **Ordering.** A student's lessons are applied in arrival order, not `started_at` order. If a later lesson arrives first, that student's state can be wrong. The fix is to rebuild the student's state from all of their stored lessons, sorted by `started_at`, on every new lesson; it is the first Level 2 item below.
- **Malformed files and conflicts** are only logged. Nothing stores them for a replay yet (dead letter queue, Level 2).
- **The smoke test** proves the pipeline end to end with an INVALID lesson, which by design cannot change a student. State transitions are covered by the unit tests, by the real run above and by the one-off temporary-student check.
- **No read API** yet (Level 2). The alarms have no notification target: they show in the CloudWatch console, and an SNS topic with email is the next step.

## With another week

- Level 2: order-independent processing (rebuild state by `started_at`), dead letter queue with replay, CloudWatch alarms, the read API for instructors, cost estimate.
- A permissions boundary on roles created by CI, so the deploy role cannot give the Lambda more than a fixed maximum.
- A manual approval environment before production deploys, and the `terraform plan` posted on pull requests.
- Rules v2 without redeploying: keep every version in S3, select the active one by date, and the audit record already stores which version decided.

## Tests

```bash
python -m unittest discover -s tests
```

Python 3.14 standard library only. `test_handler.py` replaces S3 and DynamoDB with in-memory fakes, so no AWS account or `boto3` is needed.
