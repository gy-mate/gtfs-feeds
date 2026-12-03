# Every value comes from .env (TF_VAR_…), with no defaults here. The providers' credentials and the AWS region are
# read by the providers themselves: HCLOUD_TOKEN, CLOUDFLARE_API_TOKEN, AWS_PROFILE and AWS_DEFAULT_REGION.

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
}

variable "ssh_public_key" {
  description = "Public key granted SSH access to the nodes."
  type        = string
}

variable "location" {
  description = "Hetzner location, in the subnet's eu-central network zone."
  type        = string
}

variable "server_type" {
  description = "Hetzner server type of the k3s master."
  type        = string
}

variable "aws_app_user" {
  description = "IAM user whose keys the app runs with (the cluster's AWS_ACCESS_KEY_ID), granted mail access."
  type        = string
}

variable "mail_domain" {
  description = "Subdomain SES sends and receives the FOI mail for."
  type        = string
}

variable "mail_bucket" {
  description = "Private bucket SES stores received mail in."
  type        = string
}

variable "foi_inbox_prefix" {
  description = "Prefix in the mail bucket SES stores the FOI mail under."
  type        = string
}

variable "foi_outbox_prefix" {
  description = "Prefix in the mail bucket the FOI requests sent to BKV are kept under."
  type        = string
}

variable "private_bucket" {
  description = "Private bucket for the app's database backups and dry-run mail."
  type        = string
}

variable "backup_prefix" {
  description = "Prefix in the private bucket the database backups go under."
  type        = string
}

variable "mail_dry_run_prefix" {
  description = "Prefix in the private bucket the mail a dry run would have sent goes under."
  type        = string
}
