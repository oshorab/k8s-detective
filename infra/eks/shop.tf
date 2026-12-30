# What the sample app uses on AWS: a public load balancer, DNS records, storage,
# a private image and a bucket. The seven AWS scenarios each break one setting
# here or in main.tf, chosen by var.failure.

locals {
  oidc_issuer            = trimprefix(aws_eks_cluster.main.identity[0].oidc[0].issuer, "https://")
  cluster_security_group = aws_eks_cluster.main.vpc_config[0].cluster_security_group_id

  # IAM role -> the one Kubernetes service account that can use it.
  pod_roles = {
    receipts      = var.failure == "irsa-trust" ? "shop:receipts-worker" : "shop:receipts"
    external-dns  = "external-dns:external-dns"
    ebs-csi       = "kube-system:ebs-csi-controller-sa"
    load-balancer = "kube-system:aws-load-balancer-controller"
  }
}

data "aws_security_group" "cluster" {
  id = local.cluster_security_group
}

# --- Roles for pods. Each pod gets its own, never the node's. ---

resource "aws_iam_openid_connect_provider" "cluster" {
  url            = aws_eks_cluster.main.identity[0].oidc[0].issuer
  client_id_list = ["sts.amazonaws.com"]
}

resource "aws_iam_role" "pod" {
  for_each = local.pod_roles
  name     = "${var.name}-${each.key}"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRoleWithWebIdentity"
      Principal = { Federated = aws_iam_openid_connect_provider.cluster.arn }
      Condition = {
        StringEquals = {
          "${local.oidc_issuer}:aud" = "sts.amazonaws.com"
          "${local.oidc_issuer}:sub" = "system:serviceaccount:${each.value}"
        }
      }
    }]
  })
}

# --- Receipts: a private image, and a bucket to write to ---

resource "aws_ecr_repository" "receipts" {
  name         = "${var.name}/receipts"
  force_delete = true
}

resource "aws_s3_bucket" "receipts" {
  bucket_prefix = "${var.name}-receipts-"
  force_destroy = true
}

resource "aws_s3_bucket_public_access_block" "receipts" {
  bucket                  = aws_s3_bucket.receipts.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_iam_role_policy" "receipts" {
  name = "write-receipts"
  role = aws_iam_role.pod["receipts"].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "s3:PutObject"
      Resource = "${aws_s3_bucket.receipts.arn}/*"
    }]
  })
}

# --- Disks ---

resource "aws_iam_role_policy_attachment" "ebs_csi" {
  count      = var.failure == "ebs-csi" ? 0 : 1
  role       = aws_iam_role.pod["ebs-csi"].name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEBSCSIDriverPolicyV2"
}

resource "aws_eks_addon" "ebs_csi" {
  cluster_name             = aws_eks_cluster.main.name
  addon_name               = "aws-ebs-csi-driver"
  service_account_role_arn = aws_iam_role.pod["ebs-csi"].arn
  configuration_values     = jsonencode({ controller = { replicaCount = 1 } })
  depends_on               = [aws_eks_node_group.main]
}

# --- DNS. The zone is private: only this VPC can look names up in it. ---

resource "aws_route53_zone" "shop" {
  name          = "shop.internal"
  comment       = "Private zone for the sample app"
  force_destroy = true # also removes the records ExternalDNS added
  vpc {
    vpc_id = aws_vpc.main.id
  }
}

resource "aws_iam_role_policy" "external_dns" {
  name = "manage-records"
  role = aws_iam_role.pod["external-dns"].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [{
        Effect   = "Allow"
        Action   = ["route53:ListHostedZones", "route53:ListResourceRecordSets", "route53:ListTagsForResources"]
        Resource = "*"
      }],
      var.failure == "external-dns" ? [] : [{
        Effect   = "Allow"
        Action   = ["route53:ChangeResourceRecordSets"]
        Resource = aws_route53_zone.shop.arn
      }],
    )
  })
}

resource "aws_eks_addon" "external_dns" {
  cluster_name             = aws_eks_cluster.main.name
  addon_name               = "external-dns"
  service_account_role_arn = aws_iam_role.pod["external-dns"].arn
  configuration_values = jsonencode({
    sources            = ["ingress"]
    domainFilters      = [aws_route53_zone.shop.name]
    policy             = "sync"
    txtOwnerId         = var.name
    interval           = "30s"
    triggerLoopOnEvent = true
  })
  depends_on = [aws_eks_node_group.main]
}

# --- Load balancers ---

provider "helm" {
  kubernetes = {
    host                   = aws_eks_cluster.main.endpoint
    cluster_ca_certificate = base64decode(aws_eks_cluster.main.certificate_authority[0].data)
    exec = {
      api_version = "client.authentication.k8s.io/v1beta1"
      command     = "aws"
      args        = ["eks", "get-token", "--cluster-name", aws_eks_cluster.main.name, "--region", var.region]
    }
  }
}

# The project's own policy, copied unchanged from its v3.8.0 release.
resource "aws_iam_role_policy" "load_balancer" {
  name   = "manage-load-balancers"
  role   = aws_iam_role.pod["load-balancer"].id
  policy = file("${path.module}/load-balancer-controller-policy.json")
}

resource "helm_release" "load_balancer_controller" {
  name       = "aws-load-balancer-controller"
  repository = "https://aws.github.io/eks-charts"
  chart      = "aws-load-balancer-controller"
  version    = "3.8.0"
  namespace  = "kube-system"
  values = [yamlencode({
    clusterName  = aws_eks_cluster.main.name
    region       = var.region
    vpcId        = aws_vpc.main.id
    replicaCount = 1
    serviceAccount = {
      name        = "aws-load-balancer-controller"
      annotations = { "eks.amazonaws.com/role-arn" = aws_iam_role.pod["load-balancer"].arn }
    }
    enableServiceMutatorWebhook = false
    # Newer versions can guess public subnets from their routes. Many clusters
    # still rely on the tags, and the subnet-tags scenario needs them to matter.
    controllerConfig = { featureGates = { SubnetDiscoveryByReachability = false } }
  })]
  depends_on = [
    aws_eks_node_group.main,
    aws_eks_addon.coredns,
    aws_iam_role_policy.load_balancer,
  ]
}

resource "aws_security_group" "web" {
  name        = "${var.name}-web"
  description = "Public load balancer for the store"
  vpc_id      = aws_vpc.main.id
}

resource "aws_vpc_security_group_ingress_rule" "web_from_internet" {
  security_group_id = aws_security_group.web.id
  description       = "HTTP from anywhere"
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = 80
  to_port           = 80
}

resource "aws_vpc_security_group_egress_rule" "web_to_vpc" {
  security_group_id = aws_security_group.web.id
  description       = "To the pods"
  cidr_ipv4         = aws_vpc.main.cidr_block
  ip_protocol       = "-1"
}

resource "aws_vpc_security_group_ingress_rule" "pods_from_web" {
  count                        = var.failure == "security-group" ? 0 : 1
  security_group_id            = local.cluster_security_group
  description                  = "Load balancer to pods"
  referenced_security_group_id = aws_security_group.web.id
  ip_protocol                  = "tcp"
  from_port                    = 8080
  to_port                      = 8080
}

# --- The deploy pipeline's identity: an IAM role that can edit the shop namespace ---

resource "aws_iam_role" "deployer" {
  name = "${var.name}-deployer"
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

resource "aws_eks_access_entry" "deployer" {
  count         = var.failure == "access-entry" ? 0 : 1
  cluster_name  = aws_eks_cluster.main.name
  principal_arn = aws_iam_role.deployer.arn
}

resource "aws_eks_access_policy_association" "deployer" {
  count         = var.failure == "access-entry" ? 0 : 1
  cluster_name  = aws_eks_cluster.main.name
  principal_arn = aws_eks_access_entry.deployer[0].principal_arn
  policy_arn    = "arn:aws:eks::aws:cluster-access-policy/AmazonEKSEditPolicy"
  access_scope {
    type       = "namespace"
    namespaces = ["shop"]
  }
}
