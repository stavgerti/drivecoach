output "raw_bucket" {
  value = aws_s3_bucket.raw.bucket
}

output "lambda_role_arn" {
  value = data.aws_iam_role.lambda_exec.arn
}

output "account_id" {
  value = data.aws_caller_identity.current.account_id
}

output "lessons_table" {
  value = aws_dynamodb_table.lessons.name
}

output "students_table" {
  value = aws_dynamodb_table.students.name
}

output "function_name" {
  value = aws_lambda_function.process.function_name
}
