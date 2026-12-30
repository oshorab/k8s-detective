# The AWS half of the read-only guardrail. The agent's AWS tools use this role,
# and it allows exactly the calls in src/detective/aws_tools.py. Every action is
# listed by name: no wildcards, nothing that writes, and nothing that reads
# stored data such as S3 objects, secrets or parameters.

resource "aws_iam_role" "reader" {
  name                 = "${var.name}-reader"
  max_session_duration = 3600
  # Identities in this account that are themselves allowed to assume it.
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { AWS = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:root" }
    }]
  })
}

resource "aws_iam_role_policy" "reader" {
  name = "read-only"
  role = aws_iam_role.reader.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Resource = "*"
      Action = [
        "iam:GetRole",
        "iam:GetRolePolicy",
        "iam:GetPolicy",
        "iam:GetPolicyVersion",
        "iam:ListRoles",
        "iam:ListRolePolicies",
        "iam:ListAttachedRolePolicies",
        "iam:ListOpenIDConnectProviders",

        "ec2:DescribeSubnets",
        "ec2:DescribeRouteTables",
        "ec2:DescribeSecurityGroups",
        "ec2:DescribeNetworkInterfaces",

        "elasticloadbalancing:DescribeLoadBalancers",
        "elasticloadbalancing:DescribeListeners",
        "elasticloadbalancing:DescribeTargetGroups",
        "elasticloadbalancing:DescribeTargetHealth",

        "eks:DescribeCluster",
        "eks:ListNodegroups",
        "eks:DescribeNodegroup",
        "eks:ListAddons",
        "eks:DescribeAddon",
        "eks:ListAccessEntries",
        "eks:DescribeAccessEntry",
        "eks:ListAssociatedAccessPolicies",
        "eks:ListPodIdentityAssociations",
        "eks:DescribePodIdentityAssociation",

        "route53:ListHostedZones",
        "route53:ListResourceRecordSets",

        "cloudtrail:LookupEvents",
      ]
    }]
  })
}
