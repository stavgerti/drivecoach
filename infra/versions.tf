terraform {
  required_version = ">= 1.10" # S3 native state locking
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.8"
    }
  }

  # Created once by hand (bucket, versioning); see README
  backend "s3" {
    bucket       = "drivecoach-tfstate-807935247057"
    key          = "drivecoach/terraform.tfstate"
    region       = "us-east-1"
    use_lockfile = true
    encrypt      = true
  }
}

provider "aws" {
  region = var.region

  default_tags {
    tags = {
      Project = "drivecoach"
      Owner   = var.owner
    }
  }
}
