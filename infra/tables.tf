# ---------------------------------------------------------------
# Lesson results with their audit record, and student state.
# Encrypted at rest by default (AWS owned key).
# ---------------------------------------------------------------
resource "aws_dynamodb_table" "lessons" {
  name         = "${var.project_name}-lessons"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "lesson_id"

  attribute {
    name = "lesson_id"
    type = "S"
  }
}

resource "aws_dynamodb_table" "students" {
  name         = "${var.project_name}-students"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "student_id"

  attribute {
    name = "student_id"
    type = "S"
  }
}

# Starting state from students_progress.csv (no personal data). Same fields as
# core.initial_state. Written once: after that the Lambda owns these items, so
# later applies (every CI deploy) must not reset them.
locals {
  start = {
    for row in csvdecode(file("${path.module}/../sample_data/students_progress.csv")) :
    row.student_id => {
      program           = { S = row.program }
      lessons_completed = { N = row.lessons_completed }
      review_count      = { N = row.review_count }
      next_lesson_type  = { S = row.next_lesson_type }
      status            = { S = row.status }
      final_score       = { NULL = true }
      score_sum         = { N = "0" }
      score_count       = { N = "0" }
    }
  }
}

resource "aws_dynamodb_table_item" "student" {
  for_each   = local.start
  table_name = aws_dynamodb_table.students.name
  hash_key   = aws_dynamodb_table.students.hash_key
  # current state, plus the starting state and an empty lesson list to rebuild it from
  item = jsonencode(merge(each.value, {
    student_id = { S = each.key }
    version    = { N = "0" }
    initial    = { M = each.value }
    lessons    = { L = [] }
  }))

  lifecycle {
    ignore_changes = [item]
  }
}

# Rules are configuration, not code: the Lambda reads rules/<version>.json
resource "aws_s3_object" "rules_v1" {
  bucket       = aws_s3_bucket.raw.id
  key          = "rules/v1.json"
  source       = "${path.module}/../sample_data/rules_v1.json"
  etag         = filemd5("${path.module}/../sample_data/rules_v1.json")
  content_type = "application/json"
}
