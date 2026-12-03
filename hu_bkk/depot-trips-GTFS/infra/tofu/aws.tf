# SES sends and receives the FOI mail for bkv.gy-mate.hu: sending is DKIM-signed for the subdomain, which passes
# gy-mate.hu's strict DMARC; received mail is stored in the mail bucket, where the app reads it. gy-mate.hu itself
# stays with iCloud.

data "aws_caller_identity" "current" {}

# AWS_DEFAULT_REGION, as the provider read it.
data "aws_region" "current" {}

locals {
  account_id    = data.aws_caller_identity.current.account_id
  region        = data.aws_region.current.region
  rule_set_name = "depot-trips-gtfs"
  rule_name     = "foi-inbox"
  # Built from the names, not the rule: SES checks it may write to the bucket before it creates the rule.
  rule_arn = "arn:aws:ses:${local.region}:${local.account_id}:receipt-rule-set/${local.rule_set_name}:receipt-rule/${local.rule_name}"
}

resource "aws_sesv2_email_identity" "mail" {
  email_identity = var.mail_domain
}

resource "aws_s3_bucket" "mail" {
  bucket = var.mail_bucket
}

resource "aws_s3_bucket_public_access_block" "mail" {
  bucket = aws_s3_bucket.mail.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "mail" {
  bucket = aws_s3_bucket.mail.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# The app's private files: database backups and the mail a dry run would have sent.
resource "aws_s3_bucket" "private" {
  bucket = var.private_bucket
}

resource "aws_s3_bucket_public_access_block" "private" {
  bucket = aws_s3_bucket.private.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "private" {
  bucket = aws_s3_bucket.private.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_policy" "mail" {
  bucket = aws_s3_bucket.mail.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "SesStoresTheFoiMail"
      Effect    = "Allow"
      Principal = { Service = "ses.amazonaws.com" }
      Action    = "s3:PutObject"
      Resource  = "${aws_s3_bucket.mail.arn}/${var.foi_inbox_prefix}*"
      Condition = {
        StringEquals = { "AWS:SourceAccount" = local.account_id }
        StringLike   = { "AWS:SourceArn" = local.rule_arn }
      }
    }]
  })

  depends_on = [aws_s3_bucket_public_access_block.mail]
}

# An account has one active rule set per region: this replaces any other that is active in eu-central-1.
resource "aws_ses_receipt_rule_set" "main" {
  rule_set_name = local.rule_set_name
}

resource "aws_ses_active_receipt_rule_set" "main" {
  rule_set_name = aws_ses_receipt_rule_set.main.rule_set_name
}

resource "aws_ses_receipt_rule" "foi_inbox" {
  name          = local.rule_name
  rule_set_name = aws_ses_receipt_rule_set.main.rule_set_name
  recipients    = [var.mail_domain]
  enabled       = true
  scan_enabled  = true
  # Optional rather than Require: a reply from a server without TLS is still a reply under the FOI act.
  tls_policy = "Optional"

  s3_action {
    bucket_name       = aws_s3_bucket.mail.id
    object_key_prefix = var.foi_inbox_prefix
    position          = 1
  }

  depends_on = [aws_s3_bucket_policy.mail]
}

resource "aws_iam_user_policy" "app_mail" {
  name = "depot-trips-gtfs-mail"
  user = var.aws_app_user

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "SendFromTheSubdomain"
        Effect   = "Allow"
        Action   = ["ses:SendEmail", "ses:SendRawEmail"]
        Resource = aws_sesv2_email_identity.mail.arn
      },
      {
        Sid       = "ListTheInbox"
        Effect    = "Allow"
        Action    = "s3:ListBucket"
        Resource  = aws_s3_bucket.mail.arn
        Condition = { StringLike = { "s3:prefix" = ["${var.foi_inbox_prefix}*"] } }
      },
      {
        Sid      = "ReadTheInbox"
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "${aws_s3_bucket.mail.arn}/${var.foi_inbox_prefix}*"
      },
      {
        Sid      = "KeepTheSentRequests"
        Effect   = "Allow"
        Action   = "s3:PutObject"
        Resource = "${aws_s3_bucket.mail.arn}/${var.foi_outbox_prefix}*"
      },
      {
        Sid       = "ListThePrivateFiles"
        Effect    = "Allow"
        Action    = "s3:ListBucket"
        Resource  = aws_s3_bucket.private.arn
        Condition = { StringLike = { "s3:prefix" = ["${var.backup_prefix}*", "${var.mail_dry_run_prefix}*"] } }
      },
      {
        Sid    = "WriteBackupsAndDryRunMail"
        Effect = "Allow"
        Action = ["s3:GetObject", "s3:PutObject"]
        Resource = [
          "${aws_s3_bucket.private.arn}/${var.backup_prefix}*",
          "${aws_s3_bucket.private.arn}/${var.mail_dry_run_prefix}*",
        ]
      },
    ]
  })
}
