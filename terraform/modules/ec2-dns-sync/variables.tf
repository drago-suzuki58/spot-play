variable "cloudflare_zone_id" {
  description = "レコードを管理するCloudflareのZone ID"
  type        = string

  validation {
    condition     = length(var.cloudflare_zone_id) > 0
    error_message = "cloudflare_zone_id is required."
  }
}

variable "token_parameter_name" {
  description = "Cloudflare API Token（Zone DNS Edit）を格納したParameter Store SecureStringの名前。値は事前に手動で登録する"
  type        = string
  default     = "/ec2-dns-sync/cloudflare/api_token"
}

variable "dns_name_tag" {
  description = "FQDNを指定するEC2タグのキー"
  type        = string
  default     = "DnsName"
}

variable "dns_ttl_tag" {
  description = "TTLを指定するEC2タグのキー"
  type        = string
  default     = "DnsTtl"
}

variable "name" {
  description = "Lambda関数・IAMロール・EventBridgeルールの名前"
  type        = string
  default     = "ec2-dns-sync"
}

variable "source_dir" {
  description = "Lambdaのソースディレクトリ。nullならこのリポジトリの lambdas/ec2-dns-sync"
  type        = string
  default     = null
}

variable "log_retention_days" {
  type    = number
  default = 14
}
