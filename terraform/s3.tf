resource "aws_s3_bucket" "main" {
  bucket = "spot-play-${data.aws_caller_identity.current.account_id}"
}

resource "aws_s3_bucket_ownership_controls" "main" {
  bucket = aws_s3_bucket.main.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_public_access_block" "main" {
  bucket = aws_s3_bucket.main.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_versioning" "main" {
  bucket = aws_s3_bucket.main.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "main" {
  bucket = aws_s3_bucket.main.id

  # versioningを有効化してからルールを適用する
  depends_on = [aws_s3_bucket_versioning.main]

  rule {
    id     = "slots-noncurrent"
    status = "Enabled"

    filter {
      prefix = "slots/"
    }

    noncurrent_version_expiration {
      noncurrent_days           = 7
      newer_noncurrent_versions = 5
    }

    # lockの作成・削除で残る削除マーカーを掃除する
    expiration {
      expired_object_delete_marker = true
    }
  }

  rule {
    id     = "runner-noncurrent"
    status = "Enabled"

    filter {
      prefix = "runner/"
    }

    noncurrent_version_expiration {
      noncurrent_days = 7
    }
  }

  rule {
    id     = "abort-incomplete-multipart"
    status = "Enabled"

    filter {}

    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }

  # 稼働記録は消さない。更新で生じる古い版だけ消す
  rule {
    id     = "sessions-noncurrent"
    status = "Enabled"

    filter {
      prefix = "sessions/"
    }

    noncurrent_version_expiration {
      noncurrent_days = 1
    }
  }

  # Runnerの稼働状況の報告。60秒ごとの上書きで生じる古い版を消す
  rule {
    id     = "runtime-noncurrent"
    status = "Enabled"

    filter {
      prefix = "runtime/"
    }

    noncurrent_version_expiration {
      noncurrent_days = 1
    }
  }
}

locals {
  runner_dir   = "${path.module}/../runner"
  runner_files = [for f in fileset(local.runner_dir, "**") : f if !strcontains(f, "__pycache__")]
}

resource "aws_s3_object" "runner" {
  for_each = toset(local.runner_files)

  bucket = aws_s3_bucket.main.id
  key    = "runner/${each.value}"
  source = "${local.runner_dir}/${each.value}"
  etag   = filemd5("${local.runner_dir}/${each.value}")
}
