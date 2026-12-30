variable "name" {
  description = "Name for the cluster and everything created with it."
  type        = string
  default     = "k8s-detective"
}

variable "region" {
  type    = string
  default = "us-east-2"
}

variable "kubernetes_version" {
  description = "Must be in EKS standard support, or creation is refused."
  type        = string
  default     = "1.36"
}

variable "node_type" {
  description = "An x86 instance type. The AWS free plan refuses any type that is not free-tier eligible."
  # t4g.medium is cheaper, but needs a paid plan and ami_type AL2023_ARM_64_STANDARD.

  type    = string
  default = "c7i-flex.large"
}

variable "api_allowed_cidrs" {
  description = "Addresses that can reach the cluster API. It always requires a sign-in."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

variable "failure" {
  description = "Break one AWS setting for a scenario. Empty means healthy. Set by the scenario runner."
  type        = string
  default     = ""
  validation {
    condition = contains(
      ["", "external-dns", "irsa-trust", "subnet-tags", "security-group", "ecr-pull", "ebs-csi", "access-entry"],
      var.failure
    )
    error_message = "Unknown failure name."
  }
}
