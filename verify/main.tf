terraform {
  # 下限を 1.11 にするのは、verify/tests/ の terraform test が使う override_during
  # (mock_provider の中の指定)が 1.11 からの機能だから。下限を 1 つにそろえておく。
  required_version = ">= 1.11"

  required_providers {
    aws     = { source = "hashicorp/aws", version = "~> 5.0" }
    random  = { source = "hashicorp/random", version = "~> 3.6" }
    archive = { source = "hashicorp/archive", version = "~> 2.4" }
  }
}

# ---------------------------------------------------------------------------
# Lambda MicroVMs本体(image / microvmインスタンス)を管理するTerraformリソースは
# hashicorp/aws providerにまだ無い（terraform-provider-aws issue #48526）。
# 本main.tfが化けるのは「制御プレーン」＋「フロントSPA配信(同一Lambda)」＋「受講者認証」だけ:
#   API Gateway (HTTP API: GET / ＋ /labs* ＋ Lambda authorizer) / Orchestrator Lambda /
#   reaper Lambda / authorizer Lambda / DynamoDB(labs台帳・codes台帳) /
#   EventBridge Scheduler / S3(lab-appコード) / IAM
# MicroVM imageのビルド・MicroVMの起動/suspend/resume/terminateはrunbook.mdのAWS CLI手順で行う。
# ---------------------------------------------------------------------------

variable "image_identifier" {
  description = "create-microvm-image で作った lab-app image の ARN。ビルド前は空のままapply→ビルド後に -var で再apply する"
  type        = string
  default     = ""
}

# ---------------------------------------------------------------------------
# 利用者が自分のアカウントとリージョンで立てるための変数。値は verify/terraform.tfvars
# に書く(書き方は terraform.tfvars.example)。
#
# 値の検証は plan で初めて効く(terraform validate は変数の値を評価しない)。形の崩れた
# 値をここで止めるのは、plan を通った値が apply の途中で S3 や IAM の作成に落ちると、
# 作りかけのリソースが残るから。
# ---------------------------------------------------------------------------
variable "region" {
  description = "制御プレーンを置くリージョン。provider とネットワークコネクタ・IAM の ARN はここから組み立てる。立ち上げ・片付けのスクリプトも同じ値を読むので、リージョンの正本はこの 1 つ"
  type        = string

  # 形だけを確かめる。そのリージョンで Lambda MicroVMs が使えるかの照合は、立ち上げの
  # スクリプトの前提の検査が持つ(Terraform に一覧を持たせると 2 か所を直す約束が増える)。
  validation {
    condition     = can(regex("^[a-z]{2}(-[a-z]+)+-[0-9]+$", var.region))
    error_message = "region は英小文字・ハイフン・数字の \"<地域>-<方角>-<番号>\" の形で書く(例は terraform.tfvars.example)。"
  }
}

variable "name_prefix" {
  description = "すべてのリソース名とイメージ名の頭。後ろに \"-\" と 16 進 8 桁の接尾辞が付く。同じアカウントに 2 つ目の環境を立てるときに変える"
  type        = string
  default     = "lambda-microvms-traininglab"

  # 上限の 39 文字は、名前に付く最長の後置き "-reaper-schedule"(16 文字)と接尾辞
  # "-" + 16 進 8 桁(9 文字)を足して、EventBridge Scheduler の名前の上限 64 文字に
  # 収まる長さ。S3 のバケット名(63 文字・英小文字のみ)と IAM ロール名(64 文字)も
  # この長さなら収まる。
  validation {
    condition     = can(regex("^[a-z]([a-z0-9-]{0,37}[a-z0-9])?$", var.name_prefix))
    error_message = "name_prefix は英小文字で始め、英小文字・数字・ハイフンだけで 1〜39 文字にする。最後の文字にハイフンは使えない。"
  }
}

variable "tags" {
  description = "すべてのリソースに付けるタグ。既定のタグ(ManagedBy・Project)に足される。同じキーを渡すとこちらの値が勝つ"
  type        = map(string)
  default     = {}
}

variable "reaper_schedule" {
  description = "reaper(ttl 切れのラボの掃除)を起動する間隔。EventBridge Scheduler の rate(...) か cron(...) の式"
  type        = string
  default     = "rate(5 minutes)"

  validation {
    condition     = can(regex("^(rate\\([1-9][0-9]* (minute|minutes|hour|hours|day|days)\\)|cron\\(.+\\))$", var.reaper_schedule))
    error_message = "reaper_schedule は \"rate(5 minutes)\" のような rate(...) か、cron(...) の形で書く。"
  }
}

variable "log_retention_days" {
  description = "3 つの Lambda のロググループ(監査ログの置き場)の保持日数"
  type        = number
  default     = 90

  # CloudWatch Logs の保持期間の API が受け付ける日数の一覧。一覧に無い日数は plan を
  # 通り、apply で初めて落ちる。0(無期限)は入れない。明示しないと費用が積み上がる
  # のを避けるために保持日数を置いているため。
  validation {
    condition = contains([
      1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731,
      1096, 1827, 2192, 2557, 2922, 3288, 3653,
    ], var.log_retention_days)
    error_message = "log_retention_days は CloudWatch Logs が受け付ける日数(1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653)のどれかにする。"
  }
}

# profile は置かない。認証は AWS_PROFILE か AWS CLI の設定に任せ、作者の手元の
# 名前を利用者に持ち込まない。
provider "aws" {
  region = var.region

  default_tags {
    tags = local.default_tags
  }
}

data "aws_caller_identity" "current" {}
data "aws_region" "current" {}

resource "random_id" "suffix" {
  byte_length = 4
}

locals {
  # 既定のタグを先に置き、利用者の tags を後から重ねる。利用者が自分のタグだけを
  # 渡しても ManagedBy が残り、自分のアカウントで Terraform 管理のものを見分けられる。
  # provider の default_tags に直接書かず local に置くのは、verify/tests/ の
  # terraform test がこの合わせ方を確かめられるようにするため(provider の設定は
  # テストから読めない)。
  default_tags = merge(
    { ManagedBy = "terraform", Project = "lambda-microvms-traininglab" },
    var.tags,
  )

  name        = "${var.name_prefix}-${random_id.suffix.hex}"
  region      = data.aws_region.current.name
  account_id  = data.aws_caller_identity.current.account_id
  ingress_arn = "arn:aws:lambda:${local.region}:aws:network-connector:aws-network-connector:ALL_INGRESS"
  egress_arn  = "arn:aws:lambda:${local.region}:aws:network-connector:aws-network-connector:INTERNET_EGRESS"
  # MicroVM操作(run/suspend/resume/terminate/get/token)のIAMリソースは「image ARN」に対して許可する
  # (microvm-imageリソースタイプ。個別microvmインスタンスARNへの許可ではない)
  image_arn_pattern = "arn:aws:lambda:${local.region}:${local.account_id}:microvm-image:*"

  # 課題の並びの正本は src/lab-app/tasks.py の ORDER ただ 1 つ。ここで取り出して
  # orchestrator に環境変数で渡す。
  #
  # orchestrator が tasks.py を import できないのは、archive_file が src/<name>
  # ディレクトリ単位で zip を固めるからで(ADR-017 と同じ事情)、課題定義は MicroVM
  # イメージ側の別 zip にしか入らない。かといって orchestrator 側に同じ並びを
  # 書き写すと、課題を増減したときに 2 か所を直す約束が増える。Terraform は両方の
  # ファイルを見られる唯一の層なので、ここで橋渡しする。
  #
  # ORDER の行が `ORDER = ["Q1", ...]` の形でなくなったら regex が落ちて apply が
  # 止まる。黙って古い並びが残るより、止まる方を選ぶ。
  task_ids = jsondecode(
    regex("ORDER\\s*=\\s*(\\[[^\\]]*\\])", file("${path.module}/../src/lab-app/tasks.py"))[0]
  )
}

# ---------------------------------------------------------------------------
# lab-app(Dockerfile+app一式)のzip置き場
# ---------------------------------------------------------------------------
resource "aws_s3_bucket" "artifact" {
  bucket        = "${local.name}-artifact"
  force_destroy = true
}

resource "aws_s3_bucket_public_access_block" "artifact" {
  bucket                  = aws_s3_bucket.artifact.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# ---------------------------------------------------------------------------
# labs台帳（DynamoDB）: labId -> microvmId, endpoint, assignee, state, lastActiveAt, ttl
# ---------------------------------------------------------------------------
resource "aws_dynamodb_table" "labs" {
  name         = "${local.name}-labs"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "labId"

  attribute {
    name = "labId"
    type = "S"
  }
  # ttl属性はDynamoDBネイティブTTL(自動削除)には使わない。
  # レコード削除より先にMicroVM実体をterminateする必要があるため、
  # reaperがttl値を読んで能動的に判定・削除する。
}

# ---------------------------------------------------------------------------
# codes台帳（DynamoDB）: 受講者認証。code -> role("instructor"|"trainee")・labId(trainee時)。
# 講師/受講者の二層コードでロールを制御し、行を消せば即失効(authorizer側はTTL=0)。
# ---------------------------------------------------------------------------
resource "aws_dynamodb_table" "codes" {
  name         = "${local.name}-codes"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "code"

  attribute {
    name = "code"
    type = "S"
  }
}

# ---------------------------------------------------------------------------
# progress台帳（DynamoDB）: 進捗。(labId, taskId) -> passed・attempts・hintsUsed・
# lastAttemptAt。MicroVM が採点のたびに報告し、orchestrator が書く。
#
# labId を先頭キーにするのは、ラボ削除・ttl掃除のときに「そのlabId配下の全行」を
# Query で集めてから消すため（削除の実装は別の単位）。
# ---------------------------------------------------------------------------
resource "aws_dynamodb_table" "progress" {
  name         = "${local.name}-progress"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "labId"
  range_key    = "taskId"

  attribute {
    name = "labId"
    type = "S"
  }
  attribute {
    name = "taskId"
    type = "S"
  }
  # ネイティブTTLは使わない。labs台帳と同じ理由で、削除の時刻をAWS側に委ねると
  # 消し忘れ検知（destroy後に残っていないかの確認）と噛み合わない。
}

# ---------------------------------------------------------------------------
# Lambda authorizer: X-Lab-Code ヘッダを codes台帳で照合し、role/labId を
# authorizerのcontextに載せて返す。ルート×roleの最終認可は orchestrator が行う。
# ---------------------------------------------------------------------------
data "aws_iam_policy_document" "authorizer_permissions" {
  statement {
    sid       = "ReadCodes"
    effect    = "Allow"
    actions   = ["dynamodb:GetItem"]
    resources = [aws_dynamodb_table.codes.arn]
  }
}

resource "aws_iam_role" "authorizer" {
  name               = "${local.name}-authorizer"
  assume_role_policy = data.aws_iam_policy_document.lambda_trust.json
}

resource "aws_iam_role_policy" "authorizer" {
  name   = "authorizer-permissions"
  role   = aws_iam_role.authorizer.id
  policy = data.aws_iam_policy_document.authorizer_permissions.json
}

resource "aws_iam_role_policy_attachment" "authorizer_basic_logs" {
  role       = aws_iam_role.authorizer.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

data "archive_file" "authorizer" {
  type        = "zip"
  source_dir  = "${path.module}/../src/authorizer"
  output_path = "${path.module}/.build/authorizer.zip"
}

resource "aws_lambda_function" "authorizer" {
  function_name    = "${local.name}-authorizer"
  role             = aws_iam_role.authorizer.arn
  handler          = "index.handler"
  runtime          = "python3.12"
  timeout          = 10
  filename         = data.archive_file.authorizer.output_path
  source_code_hash = data.archive_file.authorizer.output_base64sha256

  environment {
    variables = {
      CODES_TABLE = aws_dynamodb_table.codes.name
    }
  }
}

resource "aws_lambda_permission" "apigw_invoke_authorizer" {
  statement_id  = "AllowAPIGatewayInvokeAuthorizer"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.authorizer.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.this.execution_arn}/*"
}

# ---------------------------------------------------------------------------
# build-role-arn: create-microvm-image の実行中にLambdaが引き受け、
# S3から成果物を読み・CloudWatchにビルドログを書くためのロール。
# ---------------------------------------------------------------------------
data "aws_iam_policy_document" "build_trust" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole", "sts:TagSession"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "build_permissions" {
  statement {
    sid       = "ReadCodeArtifact"
    effect    = "Allow"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.artifact.arn}/*"]
  }
  statement {
    sid       = "WriteBuildLogs"
    effect    = "Allow"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["arn:aws:logs:*:*:*"]
  }
}

resource "aws_iam_role" "build" {
  name               = "${local.name}-build"
  assume_role_policy = data.aws_iam_policy_document.build_trust.json
}

resource "aws_iam_role_policy" "build" {
  name   = "microvm-build"
  role   = aws_iam_role.build.id
  policy = data.aws_iam_policy_document.build_permissions.json
}

# ---------------------------------------------------------------------------
# execution-role-arn: run-microvm で起動するlab-app MicroVM自体に渡す実行ロール。
# 本教材アプリは他AWSサービスを呼ばないため、最小権限(基本ログのみ)にする。
# ---------------------------------------------------------------------------
data "aws_iam_policy_document" "microvm_exec_trust" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "microvm_exec" {
  name               = "${local.name}-microvm-exec"
  assume_role_policy = data.aws_iam_policy_document.microvm_exec_trust.json
}

resource "aws_iam_role_policy_attachment" "microvm_exec_basic_logs" {
  role       = aws_iam_role.microvm_exec.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

# ---------------------------------------------------------------------------
# Orchestrator Lambda: フロントSPA配信(GET /)＋ラボのライフサイクル制御＋トークン発行。
# execの中身(教材アプリの操作)は見ない(制御プレーン/データプレーン分離)。
# ---------------------------------------------------------------------------
data "aws_iam_policy_document" "lambda_trust" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "orchestrator_permissions" {
  statement {
    sid    = "MicrovmLifecycle"
    effect = "Allow"
    actions = [
      "lambda:RunMicrovm",
      "lambda:GetMicrovm",
      "lambda:ResumeMicrovm",
      "lambda:SuspendMicrovm",
      "lambda:TerminateMicrovm",
      "lambda:CreateMicrovmAuthToken",
    ]
    resources = [local.image_arn_pattern]
  }
  statement {
    sid       = "PassRoleToMicrovm"
    effect    = "Allow"
    actions   = ["iam:PassRole"]
    resources = [aws_iam_role.microvm_exec.arn]
  }
  statement {
    # RunMicrovmの依存アクション(公式Service Authorization Referenceで確認済み)
    sid       = "PassNetworkConnector"
    effect    = "Allow"
    actions   = ["lambda:PassNetworkConnector"]
    resources = ["arn:aws:lambda:${local.region}:aws:network-connector:aws-network-connector:*"]
  }
  statement {
    sid    = "LabsLedger"
    effect = "Allow"
    actions = [
      "dynamodb:GetItem",
      "dynamodb:PutItem",
      "dynamodb:UpdateItem",
      "dynamodb:DeleteItem",
      "dynamodb:Scan",
    ]
    resources = [aws_dynamodb_table.labs.arn]
  }
  statement {
    # 払い出し時に受講者コードを発行/削除時に失効させる。
    sid    = "CodesLedger"
    effect = "Allow"
    actions = [
      "dynamodb:PutItem",
      "dynamodb:DeleteItem",
    ]
    resources = [aws_dynamodb_table.codes.arn]
  }
  statement {
    # 進捗台帳。属性を書くのはこのLambdaだけ。MicroVMの実行ロールには
    # DynamoDBの権限を一切与えない（MicroVMはHTTP経由でしか台帳に触れない）。
    sid    = "ProgressLedger"
    effect = "Allow"
    actions = [
      "dynamodb:GetItem",
      "dynamodb:PutItem",
      "dynamodb:UpdateItem",
      "dynamodb:DeleteItem",
      "dynamodb:Query",
      # Scan は講師の一覧(GET /labs)が進捗バーのために全ラボぶんを 1 回で読むのに要る。
      # Query だけだと受講者の 1 件は読めるが講師の一覧が読めず、進捗が常に
      # 「分からない(-)」になる。読めなくても一覧自体は返る作りなので、権限不足は
      # エラーにならず画面の `-` としてだけ現れる。2026-10-22 の実機で踏んだ。
      "dynamodb:Scan",
    ]
    resources = [aws_dynamodb_table.progress.arn]
  }
}

resource "aws_iam_role" "orchestrator" {
  name               = "${local.name}-orchestrator"
  assume_role_policy = data.aws_iam_policy_document.lambda_trust.json
}

resource "aws_iam_role_policy" "orchestrator" {
  name   = "orchestrator-permissions"
  role   = aws_iam_role.orchestrator.id
  policy = data.aws_iam_policy_document.orchestrator_permissions.json
}

resource "aws_iam_role_policy_attachment" "orchestrator_basic_logs" {
  role       = aws_iam_role.orchestrator.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

data "archive_file" "orchestrator" {
  type        = "zip"
  source_dir  = "${path.module}/../src/orchestrator"
  output_path = "${path.module}/.build/orchestrator.zip"
}

resource "aws_lambda_function" "orchestrator" {
  function_name    = "${local.name}-orchestrator"
  role             = aws_iam_role.orchestrator.arn
  handler          = "index.handler"
  runtime          = "python3.12"
  timeout          = 30
  filename         = data.archive_file.orchestrator.output_path
  source_code_hash = data.archive_file.orchestrator.output_base64sha256

  environment {
    variables = {
      TABLE_NAME            = aws_dynamodb_table.labs.name
      CODES_TABLE           = aws_dynamodb_table.codes.name
      PROGRESS_TABLE        = aws_dynamodb_table.progress.name
      IMAGE_IDENTIFIER      = var.image_identifier
      EXECUTION_ROLE_ARN    = aws_iam_role.microvm_exec.arn
      INGRESS_CONNECTOR_ARN = local.ingress_arn
      EGRESS_CONNECTOR_ARN  = local.egress_arn
      # 進捗バーの分母。src/lab-app/tasks.py の ORDER から導く(local.task_ids)。
      TASK_IDS = join(",", local.task_ids)
      # ランタイム同梱のboto3は新サービスlambda-microvmsを知らないため、
      # CLI同梱のサービスモデルを同梱しAWS_DATA_PATHで読ませる。
      AWS_DATA_PATH = "/var/task/botocore-models"
      API_ENDPOINT  = aws_apigatewayv2_api.this.api_endpoint
    }
  }
}

# ---------------------------------------------------------------------------
# reaper Lambda: EventBridge Schedulerから定期起動。ttl掃除+台帳/実態の自己修復。
# ---------------------------------------------------------------------------
data "aws_iam_policy_document" "reaper_permissions" {
  statement {
    sid    = "MicrovmCleanup"
    effect = "Allow"
    actions = [
      "lambda:ListMicrovms",
      "lambda:GetMicrovm",
      "lambda:TerminateMicrovm",
    ]
    # ListMicrovmsはリソース単位のスコープ不可（account全体=*が必須）。
    # Get/Terminateも対象は動的なmicrovm ARNのため*とする。
    resources = ["*"]
  }
  statement {
    sid    = "LabsLedger"
    effect = "Allow"
    actions = [
      "dynamodb:Scan",
      "dynamodb:UpdateItem",
      "dynamodb:DeleteItem",
    ]
    resources = [aws_dynamodb_table.labs.arn]
  }
  statement {
    # ラボが終わるときに配布コード行(受講者用・MicroVM用の2件)も消す。
    # reaperはcodes表を所有しないので、できるのは削除だけ(ADR-013)。
    # 読み取りが要らないのは、キーがlabs行のcode/kernelCodeから分かるため。
    sid       = "CodesTeardown"
    effect    = "Allow"
    actions   = ["dynamodb:DeleteItem"]
    resources = [aws_dynamodb_table.codes.arn]
  }
  statement {
    # 同じくprogress表。labId配下を集めてから1行ずつ消すのでQueryが要る。
    # 属性の書き換え(UpdateItem/PutItem)は与えない。書き手はorchestratorだけ。
    sid    = "ProgressTeardown"
    effect = "Allow"
    actions = [
      "dynamodb:Query",
      "dynamodb:DeleteItem",
    ]
    resources = [aws_dynamodb_table.progress.arn]
  }
}

resource "aws_iam_role" "reaper" {
  name               = "${local.name}-reaper"
  assume_role_policy = data.aws_iam_policy_document.lambda_trust.json
}

resource "aws_iam_role_policy" "reaper" {
  name   = "reaper-permissions"
  role   = aws_iam_role.reaper.id
  policy = data.aws_iam_policy_document.reaper_permissions.json
}

resource "aws_iam_role_policy_attachment" "reaper_basic_logs" {
  role       = aws_iam_role.reaper.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

data "archive_file" "reaper" {
  type        = "zip"
  source_dir  = "${path.module}/../src/reaper"
  output_path = "${path.module}/.build/reaper.zip"
}

resource "aws_lambda_function" "reaper" {
  function_name    = "${local.name}-reaper"
  role             = aws_iam_role.reaper.arn
  handler          = "index.handler"
  runtime          = "python3.12"
  timeout          = 60
  filename         = data.archive_file.reaper.output_path
  source_code_hash = data.archive_file.reaper.output_base64sha256

  environment {
    variables = {
      TABLE_NAME = aws_dynamodb_table.labs.name
      # 掃除で消す2表。index.pyがimport時に引くので、欠けると関数が起動しない。
      CODES_TABLE    = aws_dynamodb_table.codes.name
      PROGRESS_TABLE = aws_dynamodb_table.progress.name
      AWS_DATA_PATH  = "/var/task/botocore-models"
    }
  }
}

# ---------------------------------------------------------------------------
# EventBridge Scheduler: reaperを定期起動する
# ---------------------------------------------------------------------------
data "aws_iam_policy_document" "scheduler_trust" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "scheduler" {
  name               = "${local.name}-scheduler"
  assume_role_policy = data.aws_iam_policy_document.scheduler_trust.json
}

resource "aws_iam_role_policy" "scheduler_invoke_reaper" {
  name = "invoke-reaper"
  role = aws_iam_role.scheduler.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "lambda:InvokeFunction"
      Resource = aws_lambda_function.reaper.arn
    }]
  })
}

resource "aws_scheduler_schedule" "reaper" {
  name       = "${local.name}-reaper-schedule"
  group_name = "default"

  flexible_time_window {
    mode = "OFF"
  }

  # 既定は検証を早く回すための 5 分間隔(var.reaper_schedule)。実運用では要件に応じて
  # tfvars で変える。
  schedule_expression = var.reaper_schedule

  target {
    arn      = aws_lambda_function.reaper.arn
    role_arn = aws_iam_role.scheduler.arn
  }
}

# ---------------------------------------------------------------------------
# API Gateway (HTTP API): フロントSPA配信(GET /・認証不要)＋
# ラボのライフサイクル操作・トークン発行(/labs*・Lambda authorizer必須)の両方を1つのAPIに載せる。
# execはここに置かない(制御プレーン/データプレーン分離)。
# ---------------------------------------------------------------------------
resource "aws_apigatewayv2_api" "this" {
  name          = "${local.name}-api"
  protocol_type = "HTTP"

  # 同一オリジンからのfetchが基本のため本来cors_configurationは不要だが、念のため緩い設定にしておく。
  cors_configuration {
    allow_origins = ["*"]
    allow_methods = ["GET", "POST", "DELETE"]
    allow_headers = ["content-type", "authorization"]
  }
}

resource "aws_apigatewayv2_integration" "orchestrator" {
  api_id                 = aws_apigatewayv2_api.this.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.orchestrator.invoke_arn
  payload_format_version = "2.0"
}

# ---------------------------------------------------------------------------
# Lambda authorizer(REQUEST型)。/labs系ルートにのみ付与し、GET /には付与しない。
# X-Lab-Code ヘッダを identity source にし、authorizer Lambda が codes台帳で照合する。
# enable_simple_responses = true → authorizer は {isAuthorized, context} を返す実装。
# authorizer_result_ttl_in_seconds = 0 → 結果キャッシュ無効。コード失効が即時に効く(決定)。
# ---------------------------------------------------------------------------
resource "aws_apigatewayv2_authorizer" "lab_code" {
  api_id                            = aws_apigatewayv2_api.this.id
  authorizer_type                   = "REQUEST"
  authorizer_uri                    = aws_lambda_function.authorizer.invoke_arn
  identity_sources                  = ["$request.header.X-Lab-Code"]
  name                              = "${local.name}-lab-code"
  authorizer_payload_format_version = "2.0"
  enable_simple_responses           = true
  authorizer_result_ttl_in_seconds  = 0
}

resource "aws_apigatewayv2_route" "index" {
  api_id    = aws_apigatewayv2_api.this.id
  route_key = "GET /"
  target    = "integrations/${aws_apigatewayv2_integration.orchestrator.id}"
  # authorizerを付けない(未認証のブラウザがフロントSPAのHTMLを取得できる必要があるため)
}

resource "aws_apigatewayv2_route" "list_labs" {
  api_id             = aws_apigatewayv2_api.this.id
  route_key          = "GET /labs"
  target             = "integrations/${aws_apigatewayv2_integration.orchestrator.id}"
  authorization_type = "CUSTOM"
  authorizer_id      = aws_apigatewayv2_authorizer.lab_code.id
}

resource "aws_apigatewayv2_route" "create_labs" {
  api_id             = aws_apigatewayv2_api.this.id
  route_key          = "POST /labs"
  target             = "integrations/${aws_apigatewayv2_integration.orchestrator.id}"
  authorization_type = "CUSTOM"
  authorizer_id      = aws_apigatewayv2_authorizer.lab_code.id
}

resource "aws_apigatewayv2_route" "token" {
  api_id             = aws_apigatewayv2_api.this.id
  route_key          = "POST /labs/{labId}/token"
  target             = "integrations/${aws_apigatewayv2_integration.orchestrator.id}"
  authorization_type = "CUSTOM"
  authorizer_id      = aws_apigatewayv2_authorizer.lab_code.id
}

resource "aws_apigatewayv2_route" "suspend" {
  api_id             = aws_apigatewayv2_api.this.id
  route_key          = "POST /labs/{labId}/suspend"
  target             = "integrations/${aws_apigatewayv2_integration.orchestrator.id}"
  authorization_type = "CUSTOM"
  authorizer_id      = aws_apigatewayv2_authorizer.lab_code.id
}

resource "aws_apigatewayv2_route" "resume" {
  api_id             = aws_apigatewayv2_api.this.id
  route_key          = "POST /labs/{labId}/resume"
  target             = "integrations/${aws_apigatewayv2_integration.orchestrator.id}"
  authorization_type = "CUSTOM"
  authorizer_id      = aws_apigatewayv2_authorizer.lab_code.id
}

resource "aws_apigatewayv2_route" "delete_lab" {
  api_id             = aws_apigatewayv2_api.this.id
  route_key          = "DELETE /labs/{labId}"
  target             = "integrations/${aws_apigatewayv2_integration.orchestrator.id}"
  authorization_type = "CUSTOM"
  authorizer_id      = aws_apigatewayv2_authorizer.lab_code.id
}

# MicroVM からの採点報告の受け口。入口は増やさず、既存のHTTP APIにrouteを1本足して
# 既存のauthorizerを通す（認可の経路を2系統にしない）。統合も既存の1つを指す。
# aws_lambda_permission は足さない: 既存の apigw_invoke_orchestrator が
# source_arn = "<execution_arn>/*/*" なので、この新しいrouteにも既に効く。
resource "aws_apigatewayv2_route" "report_progress" {
  api_id             = aws_apigatewayv2_api.this.id
  route_key          = "POST /labs/{labId}/progress"
  target             = "integrations/${aws_apigatewayv2_integration.orchestrator.id}"
  authorization_type = "CUSTOM"
  authorizer_id      = aws_apigatewayv2_authorizer.lab_code.id
}

resource "aws_apigatewayv2_stage" "default" {
  # route_settings は route を文字列キーで指すだけなので、Terraform の依存グラフに
  # stage -> route の辺が立たない。並列作成で CreateStage が route より先に走ると
  # NotFoundException: Unable to find Route by key ... で落ちる(2026-10-21 の実機で発生)。
  # 参照を持たない依存なので depends_on で明示する。
  depends_on = [aws_apigatewayv2_route.report_progress]

  api_id      = aws_apigatewayv2_api.this.id
  name        = "$default"
  auto_deploy = true

  # 報告の受け口だけに連打の上限を置く。資格情報を読んだ受講者が直接叩ける公開
  # エンドポイントのため（WAFもレート制限も無い構成）。
  # default_route_settings は使わない: 既存6経路の振る舞いを変えないため。
  # 値の根拠は「採点1回につき報告1回で、受講者が採点を叩く速さは人の操作の速度」。
  route_settings {
    route_key              = "POST /labs/{labId}/progress"
    throttling_rate_limit  = 5
    throttling_burst_limit = 10
  }
}

resource "aws_lambda_permission" "apigw_invoke_orchestrator" {
  statement_id  = "AllowAPIGatewayInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.orchestrator.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.this.execution_arn}/*/*"
}

# ---------------------------------------------------------------------------
# CloudWatch Logs のロググループ(監査ログの置き場・FR4.3・NFR4)
#
# 3 本を 1 か所にまとめて書く。各 Lambda の定義の隣に散らすと「3 本そろって 1 回目の
# apply で作る」という意図(BR6.2)がコードから読めなくなる。
#
# **Lambda 関数を参照しない**(NFR4.2・BR6.2)。depends_on も
# aws_lambda_function.*.function_name の補間も使わない。参照を書くと Terraform が
# 暗黙の依存を作り「Lambda が先、ロググループが後」の順序が固定される。名前は
# local.name だけから決まるので参照は要らず、関数の存在に依存しないという意図が
# そのままコードに現れる。Lambda が自動で作るロググループは
# /aws/lambda/<function_name> なので、この名前と一致する。
#
# 1 回目の apply で作らないと、MicroVM イメージのビルド待ちの間に reaper が
# rate(5 minutes) で起動し、AWSLambdaBasicExecutionRole が無期限のロググループを
# 自動生成して、2 回目の apply が既存衝突で落ちる(AC2.4.5)。
#
# 書かないものと理由:
#   retention_in_days       -> var.log_retention_days(既定 90・暫定値 NFR4.1)。
#                              明示しないと無期限で費用が積み上がる
#   log_group_class         -> 書かない(既定の STANDARD)。INFREQUENT_ACCESS は取り込みが
#                              約半額になるが節約額は 1 円未満の半分で、
#                              filter-log-events が使えるかをこの環境で確かめていない
#   skip_destroy            -> 書かない(既定 false)。消し忘れを作らない(project.md)
#   kms_key_id              -> 書かない。CloudWatch Logs の既定のサーバ側暗号化のまま。
#                              記録に秘匿値を入れない設計(BR4.1)なので守る対象が
#                              labId と操作名とハッシュだけになる
#
# アラーム・メトリクスフィルタ・SNS・ダッシュボード・サブスクリプションフィルタは
# 1 つも足さない(NFR-U4-SC2)。IAM も変えない - 3 ハンドラはすでに
# AWSLambdaBasicExecutionRole を持つ(NFR-U4-S7)。
# ---------------------------------------------------------------------------
resource "aws_cloudwatch_log_group" "orchestrator" {
  name              = "/aws/lambda/${local.name}-orchestrator"
  retention_in_days = var.log_retention_days
}

resource "aws_cloudwatch_log_group" "authorizer" {
  name              = "/aws/lambda/${local.name}-authorizer"
  retention_in_days = var.log_retention_days
}

resource "aws_cloudwatch_log_group" "reaper" {
  name              = "/aws/lambda/${local.name}-reaper"
  retention_in_days = var.log_retention_days
}

output "artifact_bucket" {
  value = aws_s3_bucket.artifact.bucket
}

output "build_role_arn" {
  value = aws_iam_role.build.arn
}

output "microvm_execution_role_arn" {
  value = aws_iam_role.microvm_exec.arn
}

output "fleet_table_name" {
  value = aws_dynamodb_table.labs.name
}

output "orchestrator_function_name" {
  value = aws_lambda_function.orchestrator.function_name
}

output "reaper_function_name" {
  value = aws_lambda_function.reaper.function_name
}

output "api_endpoint" {
  value = aws_apigatewayv2_api.this.api_endpoint
}

output "codes_table_name" {
  value = aws_dynamodb_table.codes.name
}

# ---------------------------------------------------------------------------
# ここから下は、立ち上げ・片付けのスクリプトが名前を組み立て直さずに済むように足した
# output。上の 8 つは今の runbook と手元の state が使っているので、名前も値も変えない。
# ---------------------------------------------------------------------------
output "progress_table_name" {
  value = aws_dynamodb_table.progress.name
}

output "authorizer_function_name" {
  value = aws_lambda_function.authorizer.function_name
}

# MicroVM イメージは Terraform の外(create-microvm-image)で作るので、名前だけを
# ここで決めて渡す。接頭辞と接尾辞を含むので、同じアカウントに 2 つ目の環境があっても
# 名前がぶつからない。片付けもこの名前で消す。
output "image_name" {
  value = "${local.name}-lab-image"
}

output "name_prefix" {
  value = var.name_prefix
}

# 渡された変数の値をそのまま返す。スクリプトはこの値を AWS CLI に明示して渡し、
# ベースイメージの ARN もここから組み立てる。
output "region" {
  value = var.region
}
