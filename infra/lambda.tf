# ---------------------------------------------------------------
# Processing Lambda: a .csv under incoming/ runs handler.handler
# ---------------------------------------------------------------
data "archive_file" "lambda" {
  type        = "zip"
  output_path = "${path.module}/build/lambda.zip"

  source {
    filename = "core.py"
    content  = file("${path.module}/../src/core.py")
  }
  source {
    filename = "handler.py"
    content  = file("${path.module}/../src/handler.py")
  }
}

# Created here so logs expire; a log group made by Lambda itself keeps logs forever
resource "aws_cloudwatch_log_group" "lambda" {
  name              = "/aws/lambda/${local.function_name}"
  retention_in_days = 14
}

resource "aws_lambda_function" "process" {
  function_name    = local.function_name
  role             = aws_iam_role.lambda_exec.arn
  runtime          = "python3.14"
  architectures    = ["arm64"]
  handler          = "handler.handler"
  filename         = data.archive_file.lambda.output_path
  source_code_hash = data.archive_file.lambda.output_base64sha256
  timeout          = 30
  memory_size      = 256

  environment {
    variables = {
      LESSONS_TABLE  = aws_dynamodb_table.lessons.name
      STUDENTS_TABLE = aws_dynamodb_table.students.name
      RULES_BUCKET   = aws_s3_bucket.raw.id
      RULES_PREFIX   = "rules/" # every file here is a version; each one says from which day
    }
  }

  depends_on = [aws_cloudwatch_log_group.lambda, aws_iam_role_policy.lambda_access, aws_s3_object.rules_v1]
}

resource "aws_lambda_permission" "s3" {
  statement_id   = "AllowS3Invoke"
  action         = "lambda:InvokeFunction"
  function_name  = aws_lambda_function.process.function_name
  principal      = "s3.amazonaws.com"
  source_arn     = aws_s3_bucket.raw.arn
  source_account = data.aws_caller_identity.current.account_id
}

resource "aws_s3_bucket_notification" "lessons" {
  bucket = aws_s3_bucket.raw.id

  lambda_function {
    lambda_function_arn = aws_lambda_function.process.arn
    events              = ["s3:ObjectCreated:*"]
    filter_prefix       = "incoming/"
    filter_suffix       = ".csv"
  }

  depends_on = [aws_lambda_permission.s3]
}
