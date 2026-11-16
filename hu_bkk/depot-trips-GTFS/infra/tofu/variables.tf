variable "hcloud_token" {
  description = "Hetzner Cloud API token."
  type        = string
  sensitive   = true
}

variable "cloudflare_api_token" {
  description = "Cloudflare API token with DNS edit rights on the zone."
  type        = string
  sensitive   = true
}

variable "cloudflare_zone_id" {
  description = "Cloudflare zone the hostname belongs to."
  type        = string
}

variable "k3s_token" {
  description = "Shared secret nodes use to join the cluster."
  type        = string
  sensitive   = true
}

variable "hostname" {
  description = "Public hostname the realtime feeds are served on."
  type        = string
  default     = "gtfs.gy-mate.hu"
}

variable "ssh_public_key" {
  description = "Public key granted SSH access to the nodes."
  type        = string
}

variable "location" {
  description = "Hetzner location. Nuremberg is the closest to Hungary."
  type        = string
  default     = "nbg1"
}

variable "server_type" {
  description = "Hetzner server type of the k3s master."
  type        = string
  default     = "cx23"
}

variable "aws_region" {
  description = "AWS region of SES and the mail bucket; SES receives mail in eu-central-1."
  type        = string
  default     = "eu-central-1"
}

variable "aws_profile" {
  description = "AWS CLI profile with tofu-iam-policy.json's rights. Null uses the default credentials."
  type        = string
  default     = null
}

variable "aws_app_user" {
  description = "IAM user whose keys the app runs with (the cluster's AWS_ACCESS_KEY_ID), granted mail access."
  type        = string
}

variable "mail_domain" {
  description = "Subdomain SES sends and receives the FOI mail for."
  type        = string
  default     = "bkv.gy-mate.hu"
}

variable "mail_bucket" {
  description = "Private bucket SES stores received mail in."
  type        = string
  default     = "example-mail-bucket"
}
