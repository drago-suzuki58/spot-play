variable "region" {
  type    = string
  default = "ap-northeast-1"
}

# 以下は .env から TF_VAR_* として渡す
variable "cloudflare_zone_id" {
  type = string
}

variable "discord_application_id" {
  type = string
}

variable "discord_guild_id" {
  type = string
}

# 空ならギルドの全員が操作できる
variable "discord_operator_role_id" {
  type    = string
  default = ""
}

variable "discord_notify_channel_id" {
  type = string
}

# /spot start の instance_type と /spot config で指定できるインスタンスタイプの上限
variable "instance_type_max_vcpus" {
  type    = number
  default = 8
}

variable "instance_type_max_memory_gib" {
  type    = number
  default = 64
}
