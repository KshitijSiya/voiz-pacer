# VOIZ Pacer: production infrastructure (as deployed on 24-Nov-2026)
# ECS Fargate service + SQS dial queue + RDS Postgres + CloudWatch.
# The simulator's in-memory asyncio.Queue stands in for the SQS queue below,
# and the SQLite store stands in for RDS.

terraform {
  required_providers {
    aws = {
      source = "hashicorp/aws"
    }
  }
}

provider "aws" {
  region = "us-east-1"
}

variable "vpc_id" { type = string }
variable "public_subnet_ids" { type = list(string) }
variable "private_subnet_ids" { type = list(string) }

locals {
  # Capacity is set by the trunk, not by CPU: 40 licensed SIP channels, 30 call starts / 60 s.
  trunk_channels = 40
  pod_count      = 2  # HA, fixed; pods do not add throughput
  slots_per_pod  = 20 # pod_count * slots_per_pod must not exceed trunk_channels
  dial_timeout_s = 600
  stop_timeout_s = 120 # Fargate maximum; the app drains for 100 s of it (DRAIN_TIMEOUT_S)
  # A message must not reappear while the pod that received it may still be on that call.
  visibility_s = local.dial_timeout_s + local.stop_timeout_s + 180
}

# ---------------------------------------------------------------- queue
# Messages are hints ("borrower N may be due"); the DB claim decides who dials (D-019).
# The consumer deletes a message once its claim has run, won or lost.
resource "aws_sqs_queue" "dial_dlq" {
  name                      = "voiz-pacer-dial-dlq"
  message_retention_seconds = 1209600
}

resource "aws_sqs_queue" "dial_queue" {
  name                       = "voiz-pacer-dial-queue"
  visibility_timeout_seconds = local.visibility_s # was 60 s against calls of up to 600 s
  message_retention_seconds  = 3600               # was 4 days: yesterday's backlog dialed today
  receive_wait_time_seconds  = 20
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.dial_dlq.arn
    maxReceiveCount     = 5
  })

  lifecycle {
    precondition {
      condition     = local.visibility_s >= local.dial_timeout_s + local.stop_timeout_s
      error_message = "SQS visibility timeout must outlast the longest call plus the shutdown drain."
    }
  }
}

# ---------------------------------------------------------------- database
resource "aws_security_group" "db" {
  name   = "voiz-pacer-db"
  vpc_id = var.vpc_id

  ingress {
    from_port   = 5432
    to_port     = 5432
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_db_instance" "pacer" {
  identifier              = "voiz-pacer-db"
  engine                  = "postgres"
  engine_version          = "16"
  instance_class          = "db.t3.micro"
  allocated_storage       = 20
  db_name                 = "pacer"
  username                = "pacer_admin"
  password                = "Pacer@2026!"
  publicly_accessible     = true
  multi_az                = false
  storage_encrypted       = false
  backup_retention_period = 0
  skip_final_snapshot     = true
  deletion_protection     = false
  vpc_security_group_ids  = [aws_security_group.db.id]
}

# ---------------------------------------------------------------- logs
resource "aws_cloudwatch_log_group" "pacer" {
  name = "/ecs/voiz-pacer"
}

# ---------------------------------------------------------------- IAM
resource "aws_iam_role" "task" {
  name = "voiz-pacer-task"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ecs-tasks.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "task" {
  name = "voiz-pacer-task"
  role = aws_iam_role.task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "*"
      Resource = "*"
    }]
  })
}

# ---------------------------------------------------------------- ECS
resource "aws_ecs_cluster" "voiz" {
  name = "voiz"
}

resource "aws_ecs_task_definition" "pacer" {
  family                   = "voiz-pacer"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512
  task_role_arn            = aws_iam_role.task.arn
  execution_role_arn       = aws_iam_role.task.arn

  container_definitions = jsonencode([{
    name         = "pacer"
    image        = "123456789012.dkr.ecr.us-east-1.amazonaws.com/voiz-pacer:latest"
    essential    = true
    stopTimeout  = local.stop_timeout_s
    environment = [
      { name = "MAX_CONCURRENCY", value = tostring(local.slots_per_pod) },
      { name = "DRAIN_TIMEOUT_S", value = "100" },
      { name = "RUN_SCHEDULER", value = "true" },
      { name = "DB_URL", value = "postgresql://pacer_admin:Pacer@2026!@voiz-pacer-db:5432/pacer" },
      { name = "VENDOR_API_KEY", value = "vbz_live_FAKE_DO_NOT_USE_8f3k2Lq9" },
      { name = "SQS_QUEUE_URL", value = aws_sqs_queue.dial_queue.url },
    ]
    healthCheck = {
      command     = ["CMD", "python", "-m", "pacer.health"]
      interval    = 30
      timeout     = 5
      retries     = 3
      startPeriod = 30
    }
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.pacer.name
        awslogs-region        = "us-east-1"
        awslogs-stream-prefix = "pacer"
      }
    }
  }])
}

resource "aws_ecs_service" "pacer" {
  name            = "voiz-pacer"
  cluster         = aws_ecs_cluster.voiz.id
  task_definition = aws_ecs_task_definition.pacer.arn
  desired_count   = local.pod_count
  launch_type     = "FARGATE" # not FARGATE_SPOT: a 2-minute interruption notice cuts calls off

  # Replace one task at a time (stop, then start), so a deploy never runs more pods than the
  # trunk has channels for. Deploy outside 08:00-19:00 IST anyway.
  deployment_minimum_healthy_percent = 50
  deployment_maximum_percent         = 100
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = var.public_subnet_ids
    assign_public_ip = true
  }

  lifecycle {
    precondition {
      condition     = local.pod_count * local.slots_per_pod <= local.trunk_channels
      error_message = "More pacer slots than licensed trunk channels."
    }
  }
}

# ---------------------------------------------------------------- autoscaling
# Removed: CPU target tracking took the service 2 -> 6 tasks on 24-Nov. The CPU came from the
# 429 retry loop, more tasks meant 6 x 40 local slots against a 40-channel trunk (more 429s,
# more CPU), and the 18:00 scale-in killed 30+ calls mid-conversation. Throughput is capped by
# the trunk, so the service runs a fixed pod_count. Scale the trunk, not the tasks.
