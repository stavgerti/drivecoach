# Applied by an administrator, never by CI: it owns the CI role and the Lambda's
# execution role, so a deploy cannot change either of them.
terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }

  backend "s3" {
    bucket       = "drivecoach-tfstate-807935247057"
    key          = "drivecoach/ci.tfstate"
    region       = "us-east-1"
    use_lockfile = true
    encrypt      = true
  }
}

provider "aws" {
  region = "us-east-1"

  default_tags {
    tags = {
      Project = "drivecoach"
      Owner   = "stav"
    }
  }
}
