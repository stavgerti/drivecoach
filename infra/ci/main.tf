# ---------------------------------------------------------------
# GitHub Actions deploys with short-lived credentials (OIDC), no keys.
# ---------------------------------------------------------------
locals {
  # GitHub's immutable subject: owner and repo ids, so a renamed or re-created
  # repository with the same name cannot assume the role
  repo    = "stavgerti@286260858/drivecoach@1416160263"
  prefix  = "drivecoach-" # everything the deploy may touch starts with this
  account = data.aws_caller_identity.current.account_id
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
        Sid      = "Buckets" # lessons bucket and the Terraform state bucket
        Effect   = "Allow"
        Action   = "s3:*"
        Resource = ["arn:aws:s3:::${local.prefix}*", "arn:aws:s3:::${local.prefix}*/*"]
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
      {
        Sid    = "LambdaRole"
        Effect = "Allow"
        Action = [
          "iam:GetRole", "iam:CreateRole", "iam:DeleteRole", "iam:UpdateRole",
          "iam:TagRole", "iam:UntagRole", "iam:UpdateAssumeRolePolicy",
          "iam:GetRolePolicy", "iam:PutRolePolicy", "iam:DeleteRolePolicy",
          "iam:ListRolePolicies", "iam:ListAttachedRolePolicies",
          "iam:ListInstanceProfilesForRole",
        ]
        Resource = "arn:aws:iam::${local.account}:role/${local.prefix}*"
      },
      {
        Sid       = "PassRoleToLambdaOnly"
        Effect    = "Allow"
        Action    = "iam:PassRole"
        Resource  = "arn:aws:iam::${local.account}:role/${local.prefix}*"
        Condition = { StringEquals = { "iam:PassedToService" = "lambda.amazonaws.com" } }
      },
    ]
  })
}

output "deploy_role_arn" {
  value = aws_iam_role.github_deploy.arn
}
