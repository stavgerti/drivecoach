# Stav Gerti

DriveCoach backend. When a car uploads a lesson file to S3, the system checks it, calculates the metrics, decides PASS, REVIEW, FAIL or INVALID, updates the student's progress and saves an audit record of the decision.

This covers the Required level and parts of Levels 2 and 3. It runs on AWS, built with Terraform, and deployed by GitHub Actions.

## What I added beyond the Required level

- **From Level 2:** correct results when files arrive at the same time or out of order (I uploaded all 16 files in reverse order and got the same results), JSON logs with two CloudWatch alarms, and a monthly cost estimate.
- **From Level 3:** a new rules version can be published without a redeploy (each rules file says from which day it applies), and the written part about late files and 100 times more cars.
- **Not asked for:** a health check and a smoke test against AWS after every deploy, GitHub Actions pinned to exact commits with Dependabot for updates, and a test of the DynamoDB transaction on the real tables.

## Architecture

![DriveCoach architecture](docs/architecture.png)

| Part | What it does and why |
|---|---|
| `src/core.py` | All the logic: reading the file, metrics, rules and student progress. It has no AWS code, so I can test it on my computer in seconds. |
| `src/handler.py` | The Lambda. It reads the file from S3, calls `core.py` and saves the result in DynamoDB. |
| S3 | The cars already upload files, so an upload is what starts the processing. The rules file is in the same bucket under `rules/`, not in the code. |
| Lambda | Runs only when a file arrives. One lesson takes about 1 to 2 seconds and 141 MB of memory. |
| DynamoDB | Two tables, paid per request: `lessons` (one row per lesson) and `students` (one row per student). |
| Terraform | `infra/` builds the system. `infra/ci/` builds the role GitHub Actions uses. I apply that one by hand, so CI cannot change its own permissions. The Terraform state is in S3, with locking. |

### What happens to one file

1. The Lambda reads the file and checks it. If the file is broken, it writes the reason to the log and stops. Nothing is saved.
2. It makes a fingerprint of the file (a SHA-256 hash of everything except `uploaded_at`). If this `lesson_id` was already saved:
   - same fingerprint: the same file was uploaded again, so it is skipped.
   - different fingerprint: a different file with the same id. It is logged as a conflict and never overwrites the saved lesson.
3. It calculates the metrics and checks the rules. Then it adds the lesson to the student's list of lessons, sorts the list by `started_at`, and calculates the student's progress again from the starting state. So the order in which files arrive does not matter: a late lesson lands in its right place.
4. It saves the lesson (with the audit record) and the student's new progress in one DynamoDB transaction. Either both are saved or nothing is.
   - The lesson is saved only if its `lesson_id` does not exist yet. So if two copies arrive at the same moment, only one counts.
   - Every student has a `version` number. The student is saved only if the version did not change since I read it. So two lessons of the same student, processed at the same time, cannot overwrite each other.
   - If the transaction is cancelled, the Lambda reads everything again and tries again, up to 5 times. After that it fails without saving anything, and Lambda retries the whole upload later.
   - If the Lambda crashes in the middle, nothing is saved, so the retry processes the lesson normally.

The audit record has everything needed to explain the decision later: the rules version, the metrics, which rules matched, the result, the student before and after, and the time.

## Deploy and destroy

Once per AWS account, by hand:

```bash
aws s3api create-bucket --region us-east-1 --bucket drivecoach-tfstate-<account-id>
aws s3api put-bucket-versioning --bucket drivecoach-tfstate-<account-id> --versioning-configuration Status=Enabled
terraform -chdir=infra/ci init
terraform -chdir=infra/ci apply
```

The bucket name is written in `infra/versions.tf` and `infra/ci/versions.tf`.

Deploy (one command, after `terraform -chdir=infra init`):

```bash
terraform -chdir=infra apply
```

Destroy (one command):

```bash
terraform -chdir=infra destroy
```

This does not delete `infra/ci` and the state bucket, on purpose. To remove them too: `terraform -chdir=infra/ci destroy`, then delete the bucket.

Every push to `main` deploys automatically (`.github/workflows/ci-cd.yml`):

| Job | When | What |
|---|---|---|
| `test` | every pull request and push to `main` | unit tests, `terraform fmt -check`, `terraform validate` |
| `deploy` | push to `main` | logs in to AWS with OIDC and runs `terraform apply` |
| `verify` | after deploy | health check (Lambda, tables, rules file) and a smoke test |

The smoke test uploads a lesson that is 1 second long and waits for its result. A 1-second lesson is INVALID, and INVALID lessons never change a student. It also belongs to S-001, who is already COMPLETED, so even a PASS could not change that student. The test checks that the student did not change, then deletes the file and the saved lesson, even if the test failed. You can run it yourself: `./scripts/smoke_test.sh`.

## Changing the rules (v2)

The rules are not in the code. Every file in `rules/` in the bucket is one version of the rules, and each file says from which day it applies (`effective_from`). For every lesson, the Lambda uses the newest version whose `effective_from` is on or before the lesson's `started_at`.

To publish v2, upload the file. There is no deploy:

```bash
aws s3 cp rules_v2.json "s3://$(terraform -chdir=infra output -raw raw_bucket)/rules/v2.json"
```

- Lessons from that day on use v2. Older lessons, even if their file arrives late, still use the version that was active when they happened.
- Every audit record saves `rules_version`, and old rules files stay in S3, so any past decision can still be explained.
- The Lambda reads the list of rules files for every lesson, so a new file is used right away. This adds about 0.1 seconds per lesson, and about $0.09 a month at 200 cars.
- A broken rules file, or two files that start on the same day, is skipped and logged as `bad_rules_file`, and the rejected-files alarm goes off. A lesson from before the first rules file is rejected.
- Terraform uploads v1 from `sample_data/rules_v1.json`. I did not add a real v2, because I don't know the school's new rules. The tests use a made-up v2.

## Run it

There is no public URL at this level. The system starts when a lesson file is uploaded to the bucket (region `us-east-1`). With access to the account:

```bash
./scripts/upload_lessons.sh "$(terraform -chdir=infra output -raw raw_bucket)"
aws dynamodb get-item --table-name drivecoach-lessons --key '{"lesson_id": {"S": "L-1015"}}'
aws dynamodb get-item --table-name drivecoach-students --key '{"student_id": {"S": "S-004"}}'
```

Every processed lesson writes one JSON line to the log group `/aws/lambda/drivecoach-process-lesson`.

## Results

I ran `scripts/upload_lessons.sh` against the deployment. It uploaded the 16 files in the field order, 5 seconds apart. The Lambda ran 16 times: 15 lessons processed, 1 duplicate skipped (`L-1007_retry1`), 0 errors.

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

The tests check the same numbers: `tests/test_core.py` checks every result and final state above, and `tests/test_handler.py` runs the files through the Lambda code in the field order, in reverse and in a random order, and checks that the final states are the same.

After I made the order not matter, I deleted both tables, created them again, and uploaded the 16 files in **reverse** order. The results and the final states were exactly the same as the tables above. 10 lessons arrived after lessons that happened later, and each one was placed in its right spot (the audit record lists them in `placed_before`).

I also tested the transaction on the real tables without touching the data above. I added a temporary student and uploaded a valid copy of `L-1001` with new ids. In one write, `lessons` got a PASS and the temporary student went from 0 to 1 lessons, version 1. Then I deleted the temporary data and checked that the 4 students and 15 lessons were exactly the same as before.

## Assumptions

1. An event needs at least 15 samples in a row. A shorter run is noise: it is not an event, and it does not break or connect the 50-sample gap between two events.
2. Over the limit means strictly more than `speed_limit_kmh + 5`, after converting mph to km/h (x 1.609344).
3. Only 50 Hz files are accepted. The event rules count samples, so a file with another rate would get wrong results. I reject it instead.
4. `final_score` is the average of the REGULAR lessons that passed in this system. Lessons from before the system have no score.
5. When a REVIEW goes over `max_reviews`, I save `rule_result` REVIEW and `result` FAIL. In EXTENDED, `review_count` keeps that last +1.
6. A FAIL does not change `next_lesson_type`. The assignment does not say what it should be.
7. The lesson type comes from the file header. I save it as it is and do not compare it to the student's `next_lesson_type`.
8. A retry is the same `lesson_id` with the same content (except `uploaded_at`). The same id with different content is a conflict: logged, not saved, not counted.
9. A lesson of an unknown student is logged and not saved.
10. A broken file is logged and dropped. Keeping failed files to process again later is Level 2 (dead letter queue).
11. Lessons are applied to a student in `started_at` order, as section 7 asks, whatever order the files arrive in. Two lessons with the same `started_at` are ordered by `lesson_id`. INVALID lessons are not in the student's lesson list, because they never change a student.
12. When a late lesson changes the progress, the decisions already saved for later lessons are not rewritten: they show what was decided at that time. The new audit record lists the lessons it was placed before (`placed_before`), and the student's state is always the correct one.

## What I found and changed in the starter kit

First I committed the starter Terraform and script exactly as I got them (`375d340`), so every fix below is a separate commit.

| What I found | Why it is a problem | What I did |
|---|---|---|
| The bucket had all four public access blocks turned off, and a policy that let anyone download every lesson | Student ids, instructor ids and driving data open to the whole internet | Made it private, with encryption and HTTPS only (`63ab6fc`) |
| The Lambda role allowed `Action: *` on `Resource: *` ("TODO: tighten before production") | Anyone who breaks into the function controls the whole AWS account | It can now only read `incoming/` and `rules/`, get and put rows in its two tables, and write its own logs (`6fe0b3b`) |
| An instructor API key written as a Terraform default, saved in SSM as plain text | The key is in every copy of the starter kit and in the Terraform state | Deleted it. I treat it as leaked: in a real system I would also disable it everywhere it was used (`8a1dcdd`) |
| Terraform state on the local disk, AWS provider version 5 | CI cannot share the state; old provider | State in S3 with locking, provider 6 (`3f8c8e9`) |
| No Lambda, no tables, no trigger | Nothing processed the files | Added them (`3c0a8c1`, `c5b9020`) |
| `students.csv` has full names, national ids, birth dates, phones and emails | Personal data in the repository | The repository now has only `students_progress.csv`, with the progress fields (`6adccbd`). The old file was added in `158c1b6` and removed in `6adccbd`, so it is still in the commits between them. The data is fake; with real data I would clean the git history and report it. Personal data never gets to DynamoDB or the logs. |

In the data:

- `L-1007_retry1.csv` is `L-1007` uploaded again 14 minutes later. It is the same except `uploaded_at`. Without the duplicate check, S-002 would get this lesson twice.
- `L-1009`, `L-1010` and `L-1011` (CAR-03) have the speed in mph.
- `L-1014` is 8 minutes long, less than the 15-minute minimum, so it is INVALID.
- The upload order mixes cars and dates. For each student it happens to be in time order.

Found while building:

- The first deploy from GitHub Actions was refused. GitHub now sends the repository's owner and repo ids in the OIDC token (`repo:owner@id/name@id`). I changed the role to trust those ids. This is also safer: a new repository with the same name cannot use the role (`56c1a96`).
- On Windows, git changed `rules_v1.json` to CRLF line endings, and in CI it was LF. So every deploy uploaded the file again. Now all text files are LF, and a deploy from my computer and from CI are the same (`68669b3`).

## Security

| Requirement | How |
|---|---|
| Private, encrypted storage | The S3 bucket blocks public access, is encrypted (AES-256) and refuses requests without HTTPS. DynamoDB is encrypted by default. The state bucket is private, encrypted and versioned. |
| Only the permissions needed | The Lambda can read two folders and get/put rows in two tables. The CI role can manage only resources named `drivecoach-*`, can give a role only to Lambda, and its own name does not start with `drivecoach-`, so it cannot change itself. Only `main` of this repository can use it. |
| No secrets in the repository | CI logs in with OIDC, so there are no access keys anywhere. GitHub Actions are pinned to exact commits (SHA), and Dependabot opens a pull request every week when there is an update. |
| Personal data | Not in the repository (since `6adccbd`), not in DynamoDB, not in the logs. Log lines have only ids, results and reasons. |

## Logs and alarms

Every log line from `handler.py` is one JSON object with an `event` field (`lesson_processed`, `duplicate_skipped`, `conflict`, `bad_file`, `unknown_student`, `bad_rules_file`, `retrying`), plus ids, results and reasons only.

There are two CloudWatch alarms (`infra/alarms.tf`). Each one checks every 5 minutes:

| Alarm | Goes off when | How |
|---|---|---|
| `drivecoach-lambda-errors` | the Lambda fails (crash, timeout, or gave up after 5 tries) | AWS counts Lambda errors by itself |
| `drivecoach-rejected-files` | a lesson file is broken, conflicts with a saved lesson, or has an unknown student, or a rules file is broken | A metric filter counts these lines in the JSON log. The Lambda handles these files without failing, so the first alarm would not see them. |

I tested it on AWS: I uploaded a broken file and `drivecoach-rejected-files` went into ALARM 33 seconds later.

## Cost estimate

200 cars x 3 lessons a day is about **18,000 lessons a month**. I measured on my deployment: a lesson file is about 2 MB, processing takes about 1.5 seconds (I used 2 seconds below to be safe) with 256 MB of memory, and a saved lesson is less than 1 KB. Prices are for us-east-1, on demand, from the AWS pricing pages and the AWS Pricing API.

| Item | Calculation | Per month |
|---|---|---|
| Lambda run time (arm64) | 18,000 x 2 s x 0.25 GB = 9,000 GB-s x $0.0000133334 | $0.12 |
| Lambda requests | 18,000 x $0.20 per million | $0.004 |
| S3 uploads (PUT) | 18,000 x $0.005 per 1,000 | $0.09 |
| S3 reads (GET) | 18,000 x $0.0004 per 1,000 | $0.01 |
| S3 storage | 36 GB more every month x $0.023 per GB | $0.41 in the first month, then $0.83 more every month |
| DynamoDB writes | a transaction costs double, and the student row grows with its lesson list: about 8 write units per lesson, 144,000 x $0.625 per million | $0.09 |
| DynamoDB reads | 2 reads per lesson, 36,000 x $0.125 per million | $0.005 |
| DynamoDB storage | about 18 MB a month (the first 25 GB are free) | $0.00 |
| CloudWatch Logs | about 0.5 KB per lesson, 9 MB x $0.50 per GB | $0.005 |
| CloudWatch alarms and the custom metric | 2 x $0.10 + 1 x $0.30 | $0.50 |
| **Total** | | **about $1.25 in the first month** |

The Lambda free tier (1 million requests and 400,000 GB-seconds a month) would cover all the Lambda cost. The only cost that keeps growing is keeping every raw file: after a year S3 has about 430 GB, about $10 a month. The decisions are already in DynamoDB, and old raw files are only needed for audits. So a lifecycle rule that moves files to Glacier after a few months would remove most of this cost. (Moving each file has a small charge, so it is worth it for files kept a long time.)

## Thinking: files hours late, and 100 times more cars

**Files that arrive hours late.** The result of a lesson (metrics, PASS or FAIL) only depends on its own file, so it is correct no matter when the file arrives. The student's progress depends on the order, so I calculate it again from the starting state on every lesson, going through all the student's lessons sorted by `started_at`. The student's row keeps their starting state and a short list of their lessons for this. A late file therefore gives the right progress, and the rules used are the ones in force on the lesson's day.

Late files still raise two questions I would ask the school:
- A late lesson can change something we already decided, for example a student who was already COMPLETED. I would not change it silently. The new audit record should say which decision it replaces, and the instructor should get a notice.
- A late lesson should be checked with the rules that were active when the lesson happened, not when the file was uploaded.

**100 times more cars.** That is 20,000 cars and about 1.8 million lessons a month, and many of them arrive at the same time when lessons end. Lambda and DynamoDB grow on their own, and every student is one small row, so the database is not a problem. I would change three things:
- Put an SQS FIFO queue between S3 and the Lambda, grouped by student. Then the lessons of one student are processed one at a time and in order, while different students run in parallel. Files that fail go to a dead letter queue and can be sent again.
- The raw files grow by about 3.6 TB a month, so moving old files to Glacier becomes a must.
- Limit how many Lambdas run at once, so a burst of uploads does not use the whole account's limit.

The other costs would still be tens of dollars a month (about $12 Lambda, $9 S3 uploads, $5 DynamoDB).

## Known limitations

- **The student's row grows** with one short entry (about 170 bytes) per lesson. That is fine for hundreds of lessons per student (a DynamoDB row can be 400 KB), but a student with thousands of lessons would need the list moved to its own table.
- **Broken files and conflicts** are only logged. They are not kept anywhere to process again later (dead letter queue, Level 2).
- **The smoke test** uses an INVALID lesson, on purpose, so it never changes a real student. The progress logic is tested by the unit tests, by the real run above and by the temporary-student test.
- **No read API** yet (Level 2). The alarms do not send emails yet: you see them in the CloudWatch console. The next step is an SNS topic with email.

## With another week

These are the things I would do next. Each one needs real design work, not just more code.

- **An API for instructors, with real permissions.** Every instructor logs in (for example with Cognito) and sees only their own students, based on the `instructor_id` of the lessons, with no personal data in the answers. The hard part is deciding who may see what, not the endpoints.
- **Checking that the sensor data makes sense.** Today I check that a file is valid, not that it is believable. A broken box can send an acceleration of 50 m/s², time that jumps, or a speed that goes from 0 to 120 in one sample, and the student would fail because of the hardware. I would detect suspicious lessons and send them to an instructor instead of scoring them. This needs a good look at real data to choose the limits.
- **"What would change" before switching rules.** Before the school turns on v2, run all past lessons through v2 and show the result, for example "12 students would move from PASS to REVIEW". This uses what is already built: rules by version and rebuilding a student's state.
- **Telling the instructor when a decision changes later.** A late lesson can now change a student's progress, even take away COMPLETED. The system calculates it correctly, but nobody is told. I would detect that change and notify the instructor, after agreeing with the school what should happen in that case.
- **A real load test at 100 times the size.** The Thinking section says what I would change for 20,000 cars, but I did not test it. I would send about 1.8 million synthetic lessons, measure time, cost and what breaks, and add the SQS queue with a dead letter queue that this scale needs.

## Tests

```bash
python -m unittest discover -s tests
```

Only the Python 3.14 standard library. `test_handler.py` uses fake S3 and DynamoDB in memory, so the tests need no AWS account and no `boto3`.
