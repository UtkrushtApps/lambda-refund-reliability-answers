terraform {
  required_version = ">= 1.4.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

provider "aws" {
  region = var.aws_region
}

locals {
  service_name  = "refund-settlement"
  function_name = "refund-settlement-worker"
  lambda_zip    = "${path.module}/../build/refund_worker.zip"
  common_tags = {
    Service     = "refund-settlement"
    Environment = "sandbox"
    Owner       = "marketplace-payments"
  }
}

resource "aws_dynamodb_table" "ledger" {
  name         = "refund-settlement-ledger"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "settlement_id"

  attribute {
    name = "settlement_id"
    type = "S"
  }

  tags = local.common_tags
}

resource "aws_dynamodb_table" "balances" {
  name         = "refund-customer-balances"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "customer_account_id"

  attribute {
    name = "customer_account_id"
    type = "S"
  }

  tags = local.common_tags
}

resource "aws_iam_role" "lambda_role" {
  name = "refund-settlement-worker-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
        Action = "sts:AssumeRole"
      }
    ]
  })

  tags = local.common_tags
}

resource "aws_iam_role_policy" "lambda_policy" {
  name = "refund-settlement-worker-policy"
  role = aws_iam_role.lambda_role.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "logs:CreateLogGroup",
          "logs:CreateLogStream",
          "logs:PutLogEvents"
        ]
        Resource = "*"
      },
      {
        Effect = "Allow"
        Action = [
          "dynamodb:PutItem",
          "dynamodb:GetItem",
          "dynamodb:UpdateItem",
          "dynamodb:Scan"
        ]
        Resource = [
          aws_dynamodb_table.ledger.arn,
          aws_dynamodb_table.balances.arn
        ]
      }
    ]
  })
}

resource "aws_cloudwatch_log_group" "worker" {
  name              = "/aws/lambda/${local.function_name}"
  retention_in_days = 7
  tags              = local.common_tags
}

resource "aws_lambda_function" "worker" {
  function_name    = local.function_name
  role             = aws_iam_role.lambda_role.arn
  handler          = "handler.lambda_handler"
  runtime          = "python3.11"
  filename         = local.lambda_zip
  source_code_hash = filebase64sha256(local.lambda_zip)
  timeout          = 15
  memory_size      = 256

  environment {
    variables = {
      LEDGER_TABLE   = aws_dynamodb_table.ledger.name
      BALANCES_TABLE = aws_dynamodb_table.balances.name
      LOG_LEVEL      = "INFO"
    }
  }

  depends_on = [aws_cloudwatch_log_group.worker]

  tags = local.common_tags
}
