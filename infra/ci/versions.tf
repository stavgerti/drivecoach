# Applied once by hand, not by CI: the CI role must not be able to change itself.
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
