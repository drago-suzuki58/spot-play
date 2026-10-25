# discord Lambda: Interactionsの受付、起動・停止の制御、Runnerイベントの通知
locals {
  discord_name      = "spot-play-discord"
  discord_src       = "${path.module}/../lambdas/discord"
  discord_arn       = "arn:aws:lambda:${var.region}:${data.aws_caller_identity.current.account_id}:function:${local.discord_name}"
  account_arn_part  = "${var.region}:${data.aws_caller_identity.current.account_id}"
  bot_token_param   = "/spot-play/discord/bot_token"
  public_key_param  = "/spot-play/discord/public_key"
  discord_src_files = { for f in fileset(local.discord_src, "*.py") : f => "${local.discord_src}/${f}" }
}

data "aws_subnets" "default" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }

  filter {
    name   = "default-for-az"
    values = ["true"]
  }
}

# Slotの契約の検証はRunnerと共有する
data "archive_file" "discord" {
  type        = "zip"
  output_path = "${path.root}/.build/${local.discord_name}.zip"

  dynamic "source" {
    for_each = merge(local.discord_src_files, { "slot_contract.py" = "${local.runner_dir}/slot_contract.py" })

    content {
      filename = source.key
      content  = file(source.value)
    }
  }
}

resource "aws_cloudwatch_log_group" "discord" {
  name              = "/aws/lambda/${local.discord_name}"
  retention_in_days = 14
}

data "aws_iam_policy_document" "discord_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "discord" {
  name               = local.discord_name
  assume_role_policy = data.aws_iam_policy_document.discord_assume.json
}

data "aws_iam_policy_document" "discord" {
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.discord.arn}:*"]
  }

  statement {
    sid       = "InvokeSelf"
    actions   = ["lambda:InvokeFunction"]
    resources = [local.discord_arn]
  }

  statement {
    sid     = "ReadSecrets"
    actions = ["ssm:GetParameter"]
    resources = [
      "arn:aws:ssm:${local.account_arn_part}:parameter${local.bot_token_param}",
      "arn:aws:ssm:${local.account_arn_part}:parameter${local.public_key_param}",
    ]
  }

  # RunInstancesの ImageId=resolve:ssm:... で使う
  statement {
    sid       = "ResolveAmi"
    actions   = ["ssm:GetParameters", "ssm:GetParameter"]
    resources = ["arn:aws:ssm:${var.region}::parameter/aws/service/ami-amazon-linux-latest/*"]
  }

  statement {
    sid       = "ListSlots"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.main.arn]
  }

  statement {
    sid       = "ReadSlots"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.main.arn}/slots/*"]
  }

  statement {
    sid       = "WriteLock"
    actions   = ["s3:PutObject", "s3:DeleteObjectVersion"]
    resources = ["${aws_s3_bucket.main.arn}/slots/*/lock"]
  }

  # /spot config。読み込んだ版のETagを付けた上書きだけを許す
  statement {
    sid       = "UpdateSlotJson"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.main.arn}/slots/*/slot.json"]

    condition {
      test     = "Null"
      variable = "s3:if-match"
      values   = ["false"]
    }
  }

  # /spot backups と /spot restore
  statement {
    sid       = "ListStateVersions"
    actions   = ["s3:ListBucketVersions"]
    resources = [aws_s3_bucket.main.arn]
  }

  statement {
    sid       = "ReadBackups"
    actions   = ["s3:GetObject", "s3:GetObjectVersion"]
    resources = ["${aws_s3_bucket.main.arn}/backups/*/state.tar.zst"]
  }

  # 復元。読んだ版のETagを付けた上書き（stateがなければ新規作成）だけを許す
  statement {
    sid       = "RestoreStateOverwrite"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.main.arn}/slots/*/state.tar.zst"]

    condition {
      test     = "Null"
      variable = "s3:if-match"
      values   = ["false"]
    }
  }

  statement {
    sid       = "RestoreStateCreate"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.main.arn}/slots/*/state.tar.zst"]

    condition {
      test     = "StringEquals"
      variable = "s3:if-none-match"
      values   = ["*"]
    }
  }

  statement {
    sid       = "ReadRuntimeReports"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.main.arn}/runtime/*"]
  }

  statement {
    sid       = "Sessions"
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = ["${aws_s3_bucket.main.arn}/sessions/*"]
  }

  # 料金の概算
  statement {
    sid       = "Prices"
    actions   = ["ec2:DescribeSpotPriceHistory", "pricing:GetProducts"]
    resources = ["*"]
  }

  statement {
    sid       = "ReadStateVersion"
    actions   = ["s3:GetObjectVersion"]
    resources = ["${aws_s3_bucket.main.arn}/slots/*/state.tar.zst"]
  }

  statement {
    sid       = "CreateBackup"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.main.arn}/backups/*/state.tar.zst"]

    condition {
      test     = "StringEquals"
      variable = "s3:if-none-match"
      values   = ["*"]
    }
  }

  statement {
    sid = "Describe"
    actions = [
      "ec2:DescribeInstances",
      "ec2:DescribeInstanceTypes",
      "ec2:DescribeInstanceTypeOfferings",
      "ec2:DescribeSecurityGroups",
    ]
    resources = ["*"]
  }

  statement {
    sid     = "RunTaggedInstances"
    actions = ["ec2:RunInstances"]
    resources = [
      "arn:aws:ec2:${local.account_arn_part}:instance/*",
      "arn:aws:ec2:${local.account_arn_part}:volume/*",
    ]

    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/ManagedBy"
      values   = ["spot-play"]
    }
  }

  statement {
    sid     = "RunInstancesResources"
    actions = ["ec2:RunInstances"]
    resources = [
      "arn:aws:ec2:${local.account_arn_part}:subnet/*",
      "arn:aws:ec2:${local.account_arn_part}:network-interface/*",
      "arn:aws:ec2:${local.account_arn_part}:security-group/*",
      "arn:aws:ec2:${local.account_arn_part}:spot-instances-request/*",
      "arn:aws:ec2:${local.account_arn_part}:launch-template/${aws_launch_template.runner.id}",
      "arn:aws:ec2:${var.region}::image/*",
    ]
  }

  statement {
    sid       = "TagOnCreate"
    actions   = ["ec2:CreateTags"]
    resources = ["arn:aws:ec2:${local.account_arn_part}:*/*"]

    condition {
      test     = "StringEquals"
      variable = "ec2:CreateAction"
      values   = ["RunInstances", "CreateSecurityGroup"]
    }
  }

  statement {
    sid       = "PassRunnerRole"
    actions   = ["iam:PassRole"]
    resources = [aws_iam_role.runner.arn]

    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["ec2.amazonaws.com"]
    }
  }

  statement {
    sid       = "CreateSecurityGroup"
    actions   = ["ec2:CreateSecurityGroup"]
    resources = ["arn:aws:ec2:${local.account_arn_part}:security-group/*"]

    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/ManagedBy"
      values   = ["spot-play"]
    }
  }

  statement {
    sid       = "CreateSecurityGroupInVpc"
    actions   = ["ec2:CreateSecurityGroup"]
    resources = ["arn:aws:ec2:${local.account_arn_part}:vpc/${data.aws_vpc.default.id}"]
  }

  statement {
    sid       = "ModifySecurityGroup"
    actions   = ["ec2:AuthorizeSecurityGroupIngress", "ec2:RevokeSecurityGroupIngress"]
    resources = ["arn:aws:ec2:${local.account_arn_part}:security-group/*"]

    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/ManagedBy"
      values   = ["spot-play"]
    }
  }

  statement {
    sid       = "StopInstance"
    actions   = ["ssm:SendCommand"]
    resources = ["arn:aws:ec2:${local.account_arn_part}:instance/*"]

    condition {
      test     = "StringEquals"
      variable = "ssm:resourceTag/ManagedBy"
      values   = ["spot-play"]
    }
  }

  statement {
    sid       = "StopInstanceDocument"
    actions   = ["ssm:SendCommand"]
    resources = ["arn:aws:ssm:${var.region}::document/AWS-RunShellScript"]
  }
}

resource "aws_iam_role_policy" "discord" {
  name   = local.discord_name
  role   = aws_iam_role.discord.id
  policy = data.aws_iam_policy_document.discord.json
}

resource "aws_lambda_function" "discord" {
  function_name    = local.discord_name
  role             = aws_iam_role.discord.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "app.handler"
  filename         = data.archive_file.discord.output_path
  source_code_hash = data.archive_file.discord.output_base64sha256
  timeout          = 120
  memory_size      = 256

  environment {
    variables = {
      DISCORD_APPLICATION_ID       = var.discord_application_id
      DISCORD_GUILD_ID             = var.discord_guild_id
      DISCORD_OPERATOR_ROLE_ID     = var.discord_operator_role_id
      DISCORD_NOTIFY_CHANNEL_ID    = var.discord_notify_channel_id
      BOT_TOKEN_PARAMETER          = local.bot_token_param
      PUBLIC_KEY_PARAMETER         = local.public_key_param
      BUCKET                       = aws_s3_bucket.main.id
      LAUNCH_TEMPLATE_ID           = aws_launch_template.runner.id
      VPC_ID                       = data.aws_vpc.default.id
      SUBNET_IDS                   = join(",", sort(data.aws_subnets.default.ids))
      INSTANCE_TYPE_MAX_VCPUS      = var.instance_type_max_vcpus
      INSTANCE_TYPE_MAX_MEMORY_GIB = var.instance_type_max_memory_gib
    }
  }

  depends_on = [aws_cloudwatch_log_group.discord, aws_iam_role_policy.discord]
}

# 認証はコード内のEd25519署名検証で行う
resource "aws_lambda_function_url" "discord" {
  function_name      = aws_lambda_function.discord.function_name
  authorization_type = "NONE"
}

resource "aws_lambda_permission" "discord_url" {
  statement_id           = "AllowPublicFunctionUrl"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.discord.function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_permission" "discord_url_invoke" {
  statement_id             = "AllowPublicInvokeViaFunctionUrl"
  action                   = "lambda:InvokeFunction"
  function_name            = aws_lambda_function.discord.function_name
  principal                = "*"
  invoked_via_function_url = true
}

resource "aws_cloudwatch_event_rule" "runner_events" {
  name          = "spot-play-runner-events"
  event_pattern = jsonencode({ source = ["spot-play.runner"] })
}

resource "aws_cloudwatch_event_rule" "instance_terminated" {
  name = "spot-play-instance-terminated"
  event_pattern = jsonencode({
    source      = ["aws.ec2"]
    detail-type = ["EC2 Instance State-change Notification"]
    detail      = { state = ["terminated"] }
  })
}

resource "aws_cloudwatch_event_target" "discord" {
  for_each = {
    runner_events       = aws_cloudwatch_event_rule.runner_events.name
    instance_terminated = aws_cloudwatch_event_rule.instance_terminated.name
  }

  rule = each.value
  arn  = aws_lambda_function.discord.arn
}

resource "aws_lambda_permission" "discord_events" {
  for_each = {
    runner_events       = aws_cloudwatch_event_rule.runner_events.arn
    instance_terminated = aws_cloudwatch_event_rule.instance_terminated.arn
  }

  statement_id  = "AllowEventBridge-${each.key}"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.discord.function_name
  principal     = "events.amazonaws.com"
  source_arn    = each.value
}
