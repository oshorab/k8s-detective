output "cluster_name" {
  value = aws_eks_cluster.main.name
}

output "region" {
  value = var.region
}

output "reader_role_arn" {
  value = aws_iam_role.reader.arn
}
