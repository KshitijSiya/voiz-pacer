# VOIZ Pacer: production infrastructure, fixed after INC-2411 (24-Nov-2026).
# ECS Fargate service + SQS dial queue + RDS Postgres + CloudWatch, all in ap-south-1 (Mumbai).
# The simulator's in-memory asyncio.Queue stands in for the SQS queue below,
# and the SQLite store stands in for RDS.
#
# Not deployed (no AWS account): checked with terraform validate + checkov only.
# Assumed to exist already: the VPC, its private subnets and a NAT gateway for egress.

terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
  # Remote, encrypted, locked state in ap-south-1. Bucket/key passed at init:
  #   terraform init -backend-config=bucket=... -backend-config=key=voiz-pacer.tfstate
  #     -backend-config=region=ap-south-1 -backend-config=use_lockfile=true -backend-config=encrypt=true
  backend "s3" {}
}

variable "region" {
  type    = string
  default = "ap-south-1"
  validation {
    condition     = var.region == "ap-south-1"
    error_message = "Borrower data stays in India: primary region is ap-south-1 (Mumbai)."
  }
}

variable "dr_region" {
  type    = string
  default = "ap-south-2"
  validation {
    condition     = var.dr_region == "ap-south-2"
    error_message = "DR copies stay in India: ap-south-2 (Hyderabad)."
  }
}

variable "vpc_id" { type = string }
variable "private_subnet_ids" { type = list(string) }

variable "image_tag" {
  type        = string
  description = "Immutable image tag (git SHA) built by CI. Never 'latest'."
  validation {
    condition     = var.image_tag != "latest" && length(var.image_tag) > 0
    error_message = "Deploy an immutable tag (git SHA), not 'latest'."
  }
}

variable "alarm_email" {
  type        = string
  default     = ""
  description = "On-call address subscribed to the alarm topic (optional; a pager integration in practice)."
}

provider "aws" {
  region = var.region
  default_tags {
    tags = {
      service             = "voiz-pacer"
      data-classification = "borrower-pii"
    }
  }
}

provider "aws" {
  alias  = "dr"
  region = var.dr_region
  default_tags {
    tags = {
      service             = "voiz-pacer"
      data-classification = "borrower-pii"
    }
  }
}

data "aws_caller_identity" "current" {}

locals {
  name       = "voiz-pacer"
  account_id = data.aws_caller_identity.current.account_id

  # Capacity is set by the trunk, not by CPU: 40 licensed SIP channels, 30 call starts / 60 s.
  trunk_channels = 40
  pod_count      = 2  # HA, fixed; pods do not add throughput
  slots_per_pod  = 20 # pod_count * slots_per_pod must not exceed trunk_channels
  dial_timeout_s = 600
  stop_timeout_s = 120 # Fargate maximum; the app drains for 100 s of it (DRAIN_TIMEOUT_S)
  # A message must not reappear while the pod that received it may still be on that call.
  visibility_s = local.dial_timeout_s + local.stop_timeout_s + 180

  db_app_user = "pacer_app" # created by a migration, logs in with IAM auth (no password)
}

# ---------------------------------------------------------------- encryption
data "aws_iam_policy_document" "kms" {
  # checkov:skip=CKV_AWS_109:Key policy; "*" means this key only, and the account root keeps admin so the key can't be orphaned
  # checkov:skip=CKV_AWS_111:Key policy; see above
  # checkov:skip=CKV_AWS_356:Key policy; resource "*" in a key policy is the key itself
  statement {
    sid       = "AccountAdmin"
    actions   = ["kms:*"]
    resources = ["*"]
    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${local.account_id}:root"]
    }
  }
  statement {
    sid       = "CloudWatchLogs"
    actions   = ["kms:Encrypt*", "kms:Decrypt*", "kms:ReEncrypt*", "kms:GenerateDataKey*", "kms:Describe*"]
    resources = ["*"]
    principals {
      type        = "Service"
      identifiers = ["logs.${var.region}.amazonaws.com"]
    }
    condition {
      test     = "ArnLike"
      variable = "kms:EncryptionContext:aws:logs:arn"
      values   = ["arn:aws:logs:${var.region}:${local.account_id}:log-group:*"]
    }
  }
  statement {
    sid       = "AlarmsToEncryptedTopic"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey*"]
    resources = ["*"]
    principals {
      type        = "Service"
      identifiers = ["cloudwatch.amazonaws.com"]
    }
  }
}

resource "aws_kms_key" "pacer" {
  description             = "voiz-pacer: RDS, SQS, logs, secrets, ECR, SNS"
  enable_key_rotation     = true
  deletion_window_in_days = 30
  policy                  = data.aws_iam_policy_document.kms.json
}

resource "aws_kms_alias" "pacer" {
  name          = "alias/${local.name}"
  target_key_id = aws_kms_key.pacer.key_id
}

resource "aws_kms_key" "dr" {
  provider                = aws.dr
  description             = "voiz-pacer: RDS backup copies in ap-south-2"
  enable_key_rotation     = true
  deletion_window_in_days = 30
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "AccountAdmin"
      Effect    = "Allow"
      Principal = { AWS = "arn:aws:iam::${local.account_id}:root" }
      Action    = "kms:*"
      Resource  = "*"
    }]
  })
}

# ---------------------------------------------------------------- queue
# Messages are hints ("borrower N may be due"); the DB claim decides who dials (D-019).
# The consumer deletes a message once its claim has run, won or lost. Bodies carry the
# borrower id only, no PII.
resource "aws_sqs_queue" "dial_dlq" {
  name                              = "${local.name}-dial-dlq"
  message_retention_seconds         = 1209600
  kms_master_key_id                 = aws_kms_key.pacer.arn
  kms_data_key_reuse_period_seconds = 300
}

resource "aws_sqs_queue" "dial_queue" {
  name                              = "${local.name}-dial-queue"
  visibility_timeout_seconds        = local.visibility_s # was 60 s against calls of up to 600 s
  message_retention_seconds         = 3600               # was 4 days: yesterday's backlog dialed today
  receive_wait_time_seconds         = 20
  kms_master_key_id                 = aws_kms_key.pacer.arn
  kms_data_key_reuse_period_seconds = 300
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

resource "aws_sqs_queue_redrive_allow_policy" "dial_dlq" {
  queue_url = aws_sqs_queue.dial_dlq.id
  redrive_allow_policy = jsonencode({
    redrivePermission = "byQueue"
    sourceQueueArns   = [aws_sqs_queue.dial_queue.arn]
  })
}

resource "aws_sqs_queue_policy" "tls_only" {
  for_each  = { main = aws_sqs_queue.dial_queue, dlq = aws_sqs_queue.dial_dlq }
  queue_url = each.value.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "DenyInsecureTransport"
      Effect    = "Deny"
      Principal = "*"
      Action    = "sqs:*"
      Resource  = each.value.arn
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })
}

# ---------------------------------------------------------------- network
resource "aws_security_group" "task" {
  name        = "${local.name}-task"
  description = "voiz-pacer Fargate tasks: no inbound; outbound HTTPS and Postgres only"
  vpc_id      = var.vpc_id
}

resource "aws_vpc_security_group_egress_rule" "task_https" {
  security_group_id = aws_security_group.task.id
  description       = "Telephony vendor API and AWS APIs, via the NAT gateway"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = "0.0.0.0/0"
}

resource "aws_vpc_security_group_egress_rule" "task_db" {
  security_group_id            = aws_security_group.task.id
  description                  = "Pacer database"
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  referenced_security_group_id = aws_security_group.db.id
}

resource "aws_security_group" "db" {
  name        = "${local.name}-db"
  description = "voiz-pacer RDS: Postgres from pacer tasks only (was 0.0.0.0/0)"
  vpc_id      = var.vpc_id
}

resource "aws_vpc_security_group_ingress_rule" "db_from_tasks" {
  security_group_id            = aws_security_group.db.id
  description                  = "Postgres from pacer tasks"
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  referenced_security_group_id = aws_security_group.task.id
}

# ---------------------------------------------------------------- database
resource "aws_db_subnet_group" "pacer" {
  name       = "${local.name}-db"
  subnet_ids = var.private_subnet_ids
}

resource "aws_db_parameter_group" "pacer" {
  name   = "${local.name}-pg16"
  family = "postgres16"
  parameter {
    name  = "rds.force_ssl"
    value = "1"
  }
  parameter {
    name  = "log_connections"
    value = "1"
  }
}

resource "aws_db_instance" "pacer" {
  # checkov:skip=CKV2_AWS_30:Statement logging writes bound parameters (borrower phone numbers) to CloudWatch; DPDP outweighs it
  # checkov:skip=CKV_AWS_353:Performance Insights skipped at this size for cost; enable with Database Insights if the DB grows
  # checkov:skip=CKV_AWS_354:See CKV_AWS_353
  identifier            = "${local.name}-db"
  engine                = "postgres"
  engine_version        = "16"
  instance_class        = "db.t4g.small"
  allocated_storage     = 20
  max_allocated_storage = 100
  storage_type          = "gp3"
  db_name               = "pacer"
  username              = "pacer_admin"

  # Master password generated, stored and rotated by RDS in Secrets Manager; it was a literal here.
  # Break-glass and migrations only; the service logs in as pacer_app with IAM auth.
  manage_master_user_password         = true
  master_user_secret_kms_key_id       = aws_kms_key.pacer.key_id
  iam_database_authentication_enabled = true

  db_subnet_group_name   = aws_db_subnet_group.pacer.name
  vpc_security_group_ids = [aws_security_group.db.id]
  parameter_group_name   = aws_db_parameter_group.pacer.name
  publicly_accessible    = false # VAPT reached it from the internet
  ca_cert_identifier     = "rds-ca-rsa2048-g1"

  multi_az          = true
  storage_encrypted = true
  kms_key_id        = aws_kms_key.pacer.arn

  backup_retention_period    = 14
  backup_window              = "20:30-21:30"         # UTC = 02:00-03:00 IST, outside calling hours
  maintenance_window         = "sun:21:45-sun:22:45" # UTC = Mon 03:15-04:15 IST
  copy_tags_to_snapshot      = true
  deletion_protection        = true
  skip_final_snapshot        = false
  final_snapshot_identifier  = "${local.name}-db-final"
  auto_minor_version_upgrade = true

  enabled_cloudwatch_logs_exports = ["postgresql", "upgrade"]
  monitoring_interval             = 60
  monitoring_role_arn             = aws_iam_role.rds_monitoring.arn

  depends_on = [aws_cloudwatch_log_group.rds]
}

# Encrypted copies of automated backups in Hyderabad, so DR stays in India.
resource "aws_db_instance_automated_backups_replication" "dr" {
  provider               = aws.dr
  source_db_instance_arn = aws_db_instance.pacer.arn
  kms_key_id             = aws_kms_key.dr.arn
  retention_period       = 7
}

# ---------------------------------------------------------------- secrets
resource "aws_secretsmanager_secret" "vendor_api_key" {
  # checkov:skip=CKV2_AWS_57:The vendor key is rotated in the vendor portal (no rotation API); runbook rotates it quarterly
  name                    = "${local.name}/vendor-api-key"
  description             = "Telephony vendor API key. Value set out of band, never in code or Terraform state."
  kms_key_id              = aws_kms_key.pacer.arn
  recovery_window_in_days = 7
}

# ---------------------------------------------------------------- image
resource "aws_ecr_repository" "pacer" {
  name                 = local.name
  image_tag_mutability = "IMMUTABLE"
  image_scanning_configuration {
    scan_on_push = true
  }
  encryption_configuration {
    encryption_type = "KMS"
    kms_key         = aws_kms_key.pacer.arn
  }
}

resource "aws_ecr_lifecycle_policy" "pacer" {
  repository = aws_ecr_repository.pacer.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the last 30 images for rollback"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 30 }
      action       = { type = "expire" }
    }]
  })
}

# ---------------------------------------------------------------- logs
# Was: no retention (the growing CloudWatch bill) and no encryption, on logs that held borrower
# PII. The app no longer logs PII (C7). 180 days = CERT-In's minimum for ICT logs, kept in India.
resource "aws_cloudwatch_log_group" "pacer" {
  # checkov:skip=CKV_AWS_338:180 days meets CERT-In; a year doubles cost and the exposure window for no stated need
  name              = "/ecs/${local.name}"
  retention_in_days = 180
  kms_key_id        = aws_kms_key.pacer.arn
}

# RDS creates these on first export with "never expire" unless they exist first.
resource "aws_cloudwatch_log_group" "rds" {
  # checkov:skip=CKV_AWS_338:See the pacer log group
  for_each          = toset(["postgresql", "upgrade"])
  name              = "/aws/rds/instance/${local.name}-db/${each.key}"
  retention_in_days = 180
  kms_key_id        = aws_kms_key.pacer.arn
}

# ---------------------------------------------------------------- IAM
# Two roles (was one role, used for both, with Action "*" on Resource "*"):
#  - execution role: what ECS needs to start the task (pull image, write logs, read the secret)
#  - task role: what the pacer itself calls (its queue, its DB user, the key)
data "aws_iam_policy_document" "ecs_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_iam_role" "execution" {
  name               = "${local.name}-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

data "aws_iam_policy_document" "execution" {
  # checkov:skip=CKV_AWS_356:ecr:GetAuthorizationToken only supports Resource "*"
  statement {
    sid       = "EcrAuth"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  statement {
    sid       = "PullPacerImage"
    actions   = ["ecr:BatchCheckLayerAvailability", "ecr:GetDownloadUrlForLayer", "ecr:BatchGetImage"]
    resources = [aws_ecr_repository.pacer.arn]
  }
  statement {
    sid       = "WriteLogs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.pacer.arn}:*"]
  }
  statement {
    sid       = "ReadVendorKey"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.vendor_api_key.arn]
  }
  statement {
    sid       = "DecryptSecretAndImage"
    actions   = ["kms:Decrypt"]
    resources = [aws_kms_key.pacer.arn]
  }
}

resource "aws_iam_role_policy" "execution" {
  name   = "${local.name}-execution"
  role   = aws_iam_role.execution.id
  policy = data.aws_iam_policy_document.execution.json
}

resource "aws_iam_role" "task" {
  name               = "${local.name}-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

data "aws_iam_policy_document" "task" {
  statement {
    sid = "DialQueue"
    actions = [
      "sqs:SendMessage", "sqs:ReceiveMessage", "sqs:DeleteMessage",
      "sqs:ChangeMessageVisibility", "sqs:GetQueueAttributes",
    ]
    resources = [aws_sqs_queue.dial_queue.arn]
  }
  statement {
    sid       = "QueueEncryption"
    actions   = ["kms:GenerateDataKey", "kms:Decrypt"]
    resources = [aws_kms_key.pacer.arn]
  }
  statement {
    sid       = "DbLoginAsAppUser"
    actions   = ["rds-db:connect"]
    resources = ["arn:aws:rds-db:${var.region}:${local.account_id}:dbuser:${aws_db_instance.pacer.resource_id}/${local.db_app_user}"]
  }
}

resource "aws_iam_role_policy" "task" {
  name   = "${local.name}-task"
  role   = aws_iam_role.task.id
  policy = data.aws_iam_policy_document.task.json
}

resource "aws_iam_role" "rds_monitoring" {
  name = "${local.name}-rds-monitoring"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "monitoring.rds.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy_attachment" "rds_monitoring" {
  role       = aws_iam_role.rds_monitoring.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonRDSEnhancedMonitoringRole"
}

# ---------------------------------------------------------------- ECS
resource "aws_ecs_cluster" "voiz" {
  name = "voiz"
  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

resource "aws_ecs_task_definition" "pacer" {
  family                   = local.name
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512
  task_role_arn            = aws_iam_role.task.arn
  execution_role_arn       = aws_iam_role.execution.arn

  container_definitions = jsonencode([{
    name                   = "pacer"
    image                  = "${aws_ecr_repository.pacer.repository_url}:${var.image_tag}"
    essential              = true
    stopTimeout            = local.stop_timeout_s
    readonlyRootFilesystem = true
    user                   = "10001:10001"
    linuxParameters        = { initProcessEnabled = true } # forwards SIGTERM, reaps children
    environment = [
      { name = "MAX_CONCURRENCY", value = tostring(local.slots_per_pod) },
      { name = "DRAIN_TIMEOUT_S", value = "100" },
      { name = "RUN_SCHEDULER", value = "true" }, # safe on every pod: the DB claim dedupes
      { name = "HEALTH_PORT", value = "8080" },
      { name = "DB_HOST", value = aws_db_instance.pacer.address },
      { name = "DB_NAME", value = aws_db_instance.pacer.db_name },
      { name = "DB_USER", value = local.db_app_user },
      { name = "DB_IAM_AUTH", value = "true" },
      { name = "DB_SSLMODE", value = "verify-full" },
      { name = "SQS_QUEUE_URL", value = aws_sqs_queue.dial_queue.url },
    ]
    secrets = [
      { name = "VENDOR_API_KEY", valueFrom = aws_secretsmanager_secret.vendor_api_key.arn },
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
        awslogs-region        = var.region
        awslogs-stream-prefix = "pacer"
        mode                  = "non-blocking" # a CloudWatch hiccup must not stall live calls
        max-buffer-size       = "25m"
      }
    }
  }])
}

resource "aws_ecs_service" "pacer" {
  name             = local.name
  cluster          = aws_ecs_cluster.voiz.id
  task_definition  = aws_ecs_task_definition.pacer.arn
  desired_count    = local.pod_count
  launch_type      = "FARGATE" # not FARGATE_SPOT: a 2-minute interruption notice cuts calls off
  platform_version = "LATEST"
  propagate_tags   = "SERVICE"

  # Replace one task at a time (stop, then start), so a deploy never runs more pods than the
  # trunk has channels for. Deploy outside 08:00-19:00 IST anyway.
  deployment_minimum_healthy_percent = 50
  deployment_maximum_percent         = 100
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = var.private_subnet_ids # was public subnets with a public IP
    security_groups  = [aws_security_group.task.id]
    assign_public_ip = false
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

# ---------------------------------------------------------------- alarms
# On 24-Nov nothing alerted: ops found the collapse by watching dials/hour, compliance found the
# 19:20 calls in a CDR audit, and the DPO found PII in a log export. Each alarm below watches
# one of those failure modes. Log-based ones count lines the pacer already writes.
resource "aws_sns_topic" "alarms" {
  name              = "${local.name}-alarms"
  kms_master_key_id = aws_kms_key.pacer.id
}

resource "aws_sns_topic_subscription" "oncall" {
  count     = var.alarm_email == "" ? 0 : 1
  topic_arn = aws_sns_topic.alarms.arn
  protocol  = "email"
  endpoint  = var.alarm_email
}

locals {
  log_metrics = {
    DialsPlaced   = "\"dialing borrower=\""
    RateLimited   = "\"dial rate limited\""
    DialTimeouts  = "\"dial timed out\""
    Errors        = "ERROR"
    PhoneRedacted = "?\"<phone>\" ?\"phone=\"" # masked number, or the pre-fix raw phone= field
    PodsRecovered = "\"stranded in_progress by a dead pod\""
    CallsCutOff   = "\"call interrupted by shutdown\""
  }

  # name => [metric, threshold, period_s, evaluation_periods, description]
  log_alarms = {
    vendor-429-storm = ["RateLimited", 30, 300, 1, "More than 30 vendor 429s in 5 min: start budget broken, or another user on the trunk (C5)"]
    dial-timeouts    = ["DialTimeouts", 20, 900, 1, "More than 20 hung INVITEs in 15 min: carrier trouble; each holds a channel for 10 min (C1)"]
    errors           = ["Errors", 5, 300, 1, "Pacer ERROR lines: unexpected exceptions on the dial path"]
    pii-in-logs      = ["PhoneRedacted", 0, 300, 1, "A phone number reached a log line (raw, or masked by the safety net): a code path logs PII, fix it (DPDP, C7)"]
    pod-died         = ["PodsRecovered", 0, 300, 1, "Rows recovered from a pod that died without draining (OOM, SIGKILL, AZ loss)"]
    calls-cut-off    = ["CallsCutOff", 0, 300, 1, "Calls cut off at shutdown: a deploy or stop during calling hours, or calls longer than the drain"]
  }
}

resource "aws_cloudwatch_log_metric_filter" "pacer" {
  for_each       = local.log_metrics
  name           = "${local.name}-${each.key}"
  log_group_name = aws_cloudwatch_log_group.pacer.name
  pattern        = each.value
  metric_transformation {
    name          = each.key
    namespace     = "VOIZ/Pacer"
    value         = "1"
    default_value = "0"
  }
}

resource "aws_cloudwatch_metric_alarm" "log" {
  for_each            = local.log_alarms
  alarm_name          = "${local.name}-${each.key}"
  alarm_description   = each.value[4]
  namespace           = "VOIZ/Pacer"
  metric_name         = each.value[0]
  statistic           = "Sum"
  period              = each.value[2]
  evaluation_periods  = each.value[3]
  threshold           = each.value[1]
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]
  depends_on          = [aws_cloudwatch_log_metric_filter.pacer]
}

# The 24-Nov symptom: dials/hour fell to ~0 by 11:00 while health checks were green.
# Checked only 08:30-18:30 IST (03:00-13:00 UTC), when the pacer must be dialing.
# terraform validate doesn't check metric-math expressions: try it in the console first.
resource "aws_cloudwatch_metric_alarm" "dials_stalled" {
  alarm_name          = "${local.name}-dials-stalled"
  alarm_description   = "No dials for 10 min during calling hours: pacer stalled (24-Nov: leaked slots)"
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  evaluation_periods  = 2
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]

  metric_query {
    id = "dials"
    metric {
      namespace   = "VOIZ/Pacer"
      metric_name = "DialsPlaced"
      period      = 300
      stat        = "Sum"
    }
  }
  metric_query {
    id          = "in_hours"
    expression  = "IF(HOUR(FILL(dials, 0)) >= 3 AND HOUR(FILL(dials, 0)) < 13, FILL(dials, 0), 1)"
    label       = "Dials per 5 min, calling hours only"
    return_data = true
  }
}

# Compliance tripwire: any dial outside [08:00, 19:00) IST = [02:30, 13:30) UTC pages at once.
# The code checks the window at dial time (C6); this catches a regression or a clock problem
# before the lender's CDR audit does. 5-min buckets: a dial at 18:59 IST lands in 13:25 UTC.
resource "aws_cloudwatch_metric_alarm" "dial_out_of_window" {
  alarm_name          = "${local.name}-dial-outside-calling-window"
  alarm_description   = "A dial started outside 08:00-19:00 IST (RBI Fair Practices Code). Page compliance and on-call."
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]

  metric_query {
    id = "dials"
    metric {
      namespace   = "VOIZ/Pacer"
      metric_name = "DialsPlaced"
      period      = 300
      stat        = "Sum"
    }
  }
  metric_query {
    id          = "outside"
    expression  = "IF((HOUR(dials) * 60 + MINUTE(dials)) < 150 OR (HOUR(dials) * 60 + MINUTE(dials)) >= 810, dials, 0)"
    label       = "Dials outside the calling window"
    return_data = true
  }
}

resource "aws_cloudwatch_metric_alarm" "dlq_not_empty" {
  alarm_name          = "${local.name}-dial-dlq-not-empty"
  alarm_description   = "Dial messages failed 5 receives: poison message or a consumer crash loop"
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.dial_dlq.name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
}

resource "aws_cloudwatch_metric_alarm" "queue_not_draining" {
  alarm_name          = "${local.name}-dial-queue-not-draining"
  alarm_description   = "Oldest dial message older than one visibility cycle: nobody is consuming (24-Nov: queue full, barely dialing)"
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateAgeOfOldestMessage"
  dimensions          = { QueueName = aws_sqs_queue.dial_queue.name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 3
  threshold           = local.visibility_s
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
}

resource "aws_cloudwatch_metric_alarm" "tasks_below_desired" {
  alarm_name          = "${local.name}-running-tasks-low"
  alarm_description   = "Fewer pacer tasks than desired for 5 min: capacity halved (crash loop, failed deploy)"
  namespace           = "ECS/ContainerInsights"
  metric_name         = "RunningTaskCount"
  dimensions          = { ClusterName = aws_ecs_cluster.voiz.name, ServiceName = aws_ecs_service.pacer.name }
  statistic           = "Minimum"
  period              = 60
  evaluation_periods  = 5
  threshold           = local.pod_count
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
}

resource "aws_cloudwatch_metric_alarm" "db_cpu" {
  alarm_name          = "${local.name}-db-cpu-high"
  alarm_description   = "RDS CPU > 80 % for 15 min: every claim and start token goes through this DB"
  namespace           = "AWS/RDS"
  metric_name         = "CPUUtilization"
  dimensions          = { DBInstanceIdentifier = aws_db_instance.pacer.identifier }
  statistic           = "Average"
  period              = 300
  evaluation_periods  = 3
  threshold           = 80
  comparison_operator = "GreaterThanThreshold"
  alarm_actions       = [aws_sns_topic.alarms.arn]
}

resource "aws_cloudwatch_metric_alarm" "db_storage" {
  alarm_name          = "${local.name}-db-storage-low"
  alarm_description   = "RDS free storage < 2 GiB"
  namespace           = "AWS/RDS"
  metric_name         = "FreeStorageSpace"
  dimensions          = { DBInstanceIdentifier = aws_db_instance.pacer.identifier }
  statistic           = "Minimum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 2147483648
  comparison_operator = "LessThanThreshold"
  alarm_actions       = [aws_sns_topic.alarms.arn]
}
