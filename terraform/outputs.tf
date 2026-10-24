output "region" {
  value = var.region
}

output "bucket" {
  value = aws_s3_bucket.main.id
}

output "launch_template_id" {
  value = aws_launch_template.runner.id
}
