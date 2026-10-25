data "aws_iam_policy_document" "runner_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "runner" {
  name               = "spot-play-runner"
  assume_role_policy = data.aws_iam_policy_document.runner_assume.json
}

resource "aws_iam_role_policy_attachment" "runner_ssm" {
  role       = aws_iam_role.runner.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

data "aws_iam_policy_document" "runner" {
  statement {
    sid       = "ReadRunnerAndSlots"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.main.arn}/runner/*", "${aws_s3_bucket.main.arn}/slots/*"]
  }

  # 存在しないオブジェクトを403ではなく404として扱うため、およびprefix単位の取得に必要
  statement {
    sid       = "ListRunnerAndSlots"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.main.arn]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["runner/*", "slots/*"]
    }
  }

  statement {
    sid       = "WriteState"
    actions   = ["s3:PutObject", "s3:AbortMultipartUpload"]
    resources = ["${aws_s3_bucket.main.arn}/slots/*/state.tar.zst"]
  }

  # 稼働状況の報告（discord Lambdaが状態表示に使う）
  statement {
    sid       = "WriteRuntimeReport"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.main.arn}/runtime/*.json"]
  }

  statement {
    sid       = "PutRunnerEvents"
    actions   = ["events:PutEvents"]
    resources = ["arn:aws:events:${var.region}:${data.aws_caller_identity.current.account_id}:event-bus/default"]

    condition {
      test     = "StringEquals"
      variable = "events:source"
      values   = ["spot-play.runner"]
    }
  }
}

resource "aws_iam_role_policy" "runner" {
  name   = "spot-play-runner"
  role   = aws_iam_role.runner.id
  policy = data.aws_iam_policy_document.runner.json
}

resource "aws_iam_instance_profile" "runner" {
  name = "spot-play-runner"
  role = aws_iam_role.runner.name
}
