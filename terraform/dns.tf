module "ec2_dns_sync" {
  source = "./modules/ec2-dns-sync"

  cloudflare_zone_id = var.cloudflare_zone_id
}
