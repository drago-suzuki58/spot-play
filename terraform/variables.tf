variable "region" {
  type    = string
  default = "ap-northeast-1"
}

# 以下は .env から TF_VAR_* として渡す
variable "cloudflare_zone_id" {
  type = string
}
