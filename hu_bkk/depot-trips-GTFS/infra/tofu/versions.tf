terraform {
  required_version = ">= 1.8"

  required_providers {
    hcloud = {
      source  = "hetznercloud/hcloud"
      version = "~> 1.66"
    }
    cloudflare = {
      source  = "cloudflare/cloudflare"
      version = "~> 5.21"
    }
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

# Each provider reads its credentials from the environment: HCLOUD_TOKEN, CLOUDFLARE_API_TOKEN, and for AWS the
# profile limited to tofu-iam-policy.json (AWS_PROFILE) with AWS_DEFAULT_REGION.
provider "hcloud" {}

provider "cloudflare" {}

provider "aws" {}
