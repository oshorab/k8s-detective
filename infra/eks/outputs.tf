output "cluster_name" {
  value = aws_eks_cluster.main.name
}

output "region" {
  value = var.region
}

output "reader_role_arn" {
  value = aws_iam_role.reader.arn
}

# Values the scenarios refer to as ${name}. Written to .detective/eks/scenario.json.
output "scenario_values" {
  value = {
    receipts_repository   = aws_ecr_repository.receipts.repository_url
    receipts_bucket       = aws_s3_bucket.receipts.bucket
    receipts_role_arn     = aws_iam_role.pod["receipts"].arn
    external_dns_role_arn = aws_iam_role.pod["external-dns"].arn
    ebs_csi_role_arn      = aws_iam_role.pod["ebs-csi"].arn
    zone_id               = aws_route53_zone.shop.zone_id
    deployer_role_arn     = aws_iam_role.deployer.arn
    web_security_group    = aws_security_group.web.id
    # EKS creates this one itself and puts it on every node and pod.
    cluster_security_group      = local.cluster_security_group
    cluster_security_group_name = data.aws_security_group.cluster.name
    subnet_0                    = aws_subnet.public[0].id
    subnet_1                    = aws_subnet.public[1].id
  }
}
