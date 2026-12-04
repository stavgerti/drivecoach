# ---------------------------------------------------------------
# Bootstrap, applied by an administrator only. GitHub Actions deploys infra/
# with short-lived credentials (OIDC), no keys.
# ---------------------------------------------------------------
locals {
  # GitHub's immutable subject: owner and repo ids, so a renamed or re-created
  # repository with the same name cannot assume the role
  repo    = "stavgerti@286260858/drivecoach@1483649247"
  prefix  = "drivecoach-" # everything the deploy may touch starts with this
  account = data.aws_caller_identity.current.account_id

  # Terraform state: CI may use the application's state and its lock file only.
  # This configuration's own state (drivecoach/ci.tfstate) stays out of reach.
  state_bucket = "drivecoach-tfstate-${local.account}"
  app_state    = "drivecoach/terraform.tfstate"

  # The application's names (infra/: var.project_name = "drivecoach")
  function_name = "${local.prefix}process-lesson"
  raw_buckets   = "arn:aws:s3:::${local.prefix}raw-*" # bucket_prefix adds a random suffix
}

data "aws_caller_identity" "current" {}

resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

# Named outside the drivecoach- prefix so the deploy cannot edit its own role
resource "aws_iam_role" "github_deploy" {
  name = "github-deploy-drivecoach"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = aws_iam_openid_connect_provider.github.arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          # only workflows of this repository, running on main
          "token.actions.githubusercontent.com:sub" = "repo:${local.repo}:ref:refs/heads/main"
        }
      }
    }]
  })
}

# What terraform apply in infra/ and the smoke test need, on drivecoach-* only
resource "aws_iam_role_policy" "github_deploy" {
  name = "deploy-drivecoach-resources"
  role = aws_iam_role.github_deploy.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "LessonsBucket" # does not match the state bucket (drivecoach-tfstate-*)
        Effect   = "Allow"
        Action   = "s3:*"
        Resource = [local.raw_buckets, "${local.raw_buckets}/*"]
      },
      {
        Sid      = "ListStateBucket" # object names only; no object can be read through this
        Effect   = "Allow"
        Action   = "s3:ListBucket"
        Resource = "arn:aws:s3:::${local.state_bucket}"
      },
      {
        Sid      = "AppState"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject"]
        Resource = "arn:aws:s3:::${local.state_bucket}/${local.app_state}"
      },
      {
        Sid      = "AppStateLock" # use_lockfile = true writes <key>.tflock
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
        Resource = "arn:aws:s3:::${local.state_bucket}/${local.app_state}.tflock"
      },
      {
        Sid      = "Tables"
        Effect   = "Allow"
        Action   = "dynamodb:*"
        Resource = "arn:aws:dynamodb:us-east-1:${local.account}:table/${local.prefix}*"
      },
      {
        Sid      = "Function"
        Effect   = "Allow"
        Action   = "lambda:*"
        Resource = "arn:aws:lambda:us-east-1:${local.account}:function:${local.prefix}*"
      },
      {
        Sid      = "Logs"
        Effect   = "Allow"
        Action   = "logs:*"
        Resource = "arn:aws:logs:us-east-1:${local.account}:log-group:/aws/lambda/${local.prefix}*"
      },
      {
        Sid    = "Alarms"
        Effect = "Allow"
        Action = [
          "cloudwatch:PutMetricAlarm", "cloudwatch:DeleteAlarms",
          "cloudwatch:ListTagsForResource", "cloudwatch:TagResource", "cloudwatch:UntagResource",
        ]
        Resource = "arn:aws:cloudwatch:us-east-1:${local.account}:alarm:${local.prefix}*"
      },
      {
        Sid      = "ReadAlarms" # read only; Terraform looks alarms up by name
        Effect   = "Allow"
        Action   = "cloudwatch:DescribeAlarms"
        Resource = "*"
      },
      {
        Sid      = "ListLogGroups" # this API only works on "*"
        Effect   = "Allow"
        Action   = "logs:DescribeLogGroups"
        Resource = "*"
      },
      # No IAM writes: the deploy can read the Lambda's role and hand it to
      # Lambda, but cannot create roles or change any role's permissions.
      {
        Sid      = "ReadLambdaRole" # infra/ looks the role up by name
        Effect   = "Allow"
        Action   = "iam:GetRole"
        Resource = aws_iam_role.lambda_exec.arn
      },
      {
        Sid       = "PassLambdaRoleToLambdaOnly"
        Effect    = "Allow"
        Action    = "iam:PassRole"
        Resource  = aws_iam_role.lambda_exec.arn
        Condition = { StringEquals = { "iam:PassedToService" = "lambda.amazonaws.com" } }
      },
    ]
  })
}

# ---------------------------------------------------------------
# Execution role of the processing Lambda. Here, not in infra/, so that only an
# administrator can change what the function may do.
# ---------------------------------------------------------------
resource "aws_iam_role" "lambda_exec" {
  name = "${local.prefix}lambda-exec"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

# Least privilege: only what handler.py does
resource "aws_iam_role_policy" "lambda_access" {
  name = "${local.prefix}lambda-access"
  role = aws_iam_role.lambda_exec.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReadLessonsAndRules"
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = ["${local.raw_buckets}/incoming/*", "${local.raw_buckets}/rules/*"]
      },
      {
        Sid       = "ListRulesVersions"
        Effect    = "Allow"
        Action    = "s3:ListBucket"
        Resource  = local.raw_buckets
        Condition = { StringLike = { "s3:prefix" = ["rules/*"] } }
      },
      {
        Sid    = "ReadWriteOwnTables"
        Effect = "Allow"
        Action = ["dynamodb:GetItem", "dynamodb:PutItem"]
        Resource = [
          "arn:aws:dynamodb:us-east-1:${local.account}:table/${local.prefix}lessons",
          "arn:aws:dynamodb:us-east-1:${local.account}:table/${local.prefix}students",
        ]
      },
      {
        Sid      = "WriteOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "arn:aws:logs:us-east-1:${local.account}:log-group:/aws/lambda/${local.function_name}:*"
      },
    ]
  })
}

output "lambda_exec_role_arn" {
  value = aws_iam_role.lambda_exec.arn
}

output "deploy_role_arn" {
  value = aws_iam_role.github_deploy.arn
}
