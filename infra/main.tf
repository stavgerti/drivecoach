# DriveCoach infrastructure: the raw lessons bucket and shared resources.
# The Lambda is in lambda.tf, the tables in tables.tf and the alarms in alarms.tf.

data "aws_caller_identity" "current" {}

# ---------------------------------------------------------------
# Raw lesson files uploaded by the in-car boxes
# ---------------------------------------------------------------
resource "aws_s3_bucket" "raw" {
  bucket_prefix = "${var.project_name}-raw-"
  force_destroy = true
}

# Private: lesson files identify students. Instructors get data through the read API.
resource "aws_s3_bucket_public_access_block" "raw" {
  bucket                  = aws_s3_bucket.raw.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "raw" {
  bucket = aws_s3_bucket.raw.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# Refuse any request that is not over HTTPS
resource "aws_s3_bucket_policy" "raw_tls_only" {
  bucket     = aws_s3_bucket.raw.id
  depends_on = [aws_s3_bucket_public_access_block.raw]

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "DenyInsecureTransport"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = [aws_s3_bucket.raw.arn, "${aws_s3_bucket.raw.arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })
}

# ---------------------------------------------------------------
# Execution role for the processing Lambda
# ---------------------------------------------------------------
# The role and its policy belong to infra/ci, which only an administrator
# applies, so a deploy from CI cannot change what the Lambda may do. This
# configuration only looks the role up by name.
data "aws_iam_role" "lambda_exec" {
  name = "${var.project_name}-lambda-exec"
}

# Deployments made before the move had the role in this state. Forget it here
# without deleting it; infra/ci imports it (see "Migrating an existing
# deployment" in the README). On a fresh deployment these blocks do nothing.
removed {
  from = aws_iam_role.lambda_exec
  lifecycle {
    destroy = false
  }
}

removed {
  from = aws_iam_role_policy.lambda_access
  lifecycle {
    destroy = false
  }
}

locals {
  function_name = "${var.project_name}-process-lesson"
}
