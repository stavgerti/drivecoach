variable "region" {
  description = "AWS region to deploy into"
  type        = string
  default     = "us-east-1"
}

variable "owner" {
  description = "Your name, used for tagging"
  type        = string
  default     = "stav"
}

variable "project_name" {
  description = "Prefix for resource names"
  type        = string
  default     = "drivecoach"
}
