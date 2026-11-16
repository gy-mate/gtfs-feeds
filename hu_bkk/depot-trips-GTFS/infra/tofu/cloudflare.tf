# Applied in two passes: the cluster comes up first, then the load balancer the
# Hetzner cloud controller creates for ingress-nginx gets an address, which is
# fed back in here.

variable "lb_ipv4" {
  description = "IPv4 of the ingress load balancer. Empty until the cluster is up."
  type        = string
  default     = ""
}

variable "lb_ipv6" {
  description = "IPv6 of the ingress load balancer. Empty until the cluster is up."
  type        = string
  default     = ""
}

# Not proxied: the load balancer needs to be reachable directly, and cert-manager
# solves the ACME challenge against it.
resource "cloudflare_dns_record" "feeds_v4" {
  count = var.lb_ipv4 == "" ? 0 : 1

  zone_id = var.cloudflare_zone_id
  name    = var.hostname
  type    = "A"
  content = var.lb_ipv4
  ttl     = 300
  proxied = false
}

resource "cloudflare_dns_record" "feeds_v6" {
  count = var.lb_ipv6 == "" ? 0 : 1

  zone_id = var.cloudflare_zone_id
  name    = var.hostname
  type    = "AAAA"
  content = var.lb_ipv6
  ttl     = 300
  proxied = false
}

# SES's Easy DKIM for the FOI mail's subdomain, and its MX to SES's inbound endpoint.
resource "cloudflare_dns_record" "mail_dkim" {
  count = 3

  zone_id = var.cloudflare_zone_id
  name    = "${aws_sesv2_email_identity.mail.dkim_signing_attributes[0].tokens[count.index]}._domainkey.${var.mail_domain}"
  type    = "CNAME"
  content = "${aws_sesv2_email_identity.mail.dkim_signing_attributes[0].tokens[count.index]}.dkim.amazonses.com"
  ttl     = 300
  proxied = false
}

resource "cloudflare_dns_record" "mail_mx" {
  zone_id  = var.cloudflare_zone_id
  name     = var.mail_domain
  type     = "MX"
  content  = "inbound-smtp.${var.aws_region}.amazonaws.com"
  priority = 10
  ttl      = 300
  proxied  = false
}
