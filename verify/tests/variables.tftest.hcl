# ---------------------------------------------------------------------------
# verify/main.tf の変数・output・タグの合わせ方を確かめる terraform test。
#
# 実行: terraform -chdir=verify test
#
# AWS には出ない。provider は 3 つとも mock_provider で差し替え、どの run も
# command = plan だけを使う。課金も認証情報も要らない。回すには Terraform 1.11 以降が
# 要る(mock_provider は 1.7 から、下の override_during は 1.11 から)。
#
# 変数の検証は terraform validate では評価されず plan で初めて効くので、merge の門の
# fmt -check と validate だけでは確かめられない。値を変えた plan をここで回して埋める。
# ---------------------------------------------------------------------------

mock_provider "aws" {
  # mock でも provider の値の検証は走る。IAM のポリシー文書を mock の仮の文字列の
  # ままにすると aws_iam_role の assume_role_policy が「JSON ではない」で落ちるので、
  # 形だけ正しい空のポリシーを返させる。
  mock_data "aws_iam_policy_document" {
    defaults = {
      json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}"
    }
  }
}
# random_id の hex は plan の時点では決まらない値なので、そのままだと名前を含む
# output(image_name など)の中身を plan では確かめられない。接尾辞を固定の値にして
# plan の時点で入れさせる。override_during は Terraform 1.11 からの指定で、
# main.tf の required_version の下限もこれに合わせて 1.11 にそろえている。
mock_provider "random" {
  override_during = plan

  mock_resource "random_id" {
    defaults = {
      hex = "0a1b2c3d"
    }
  }
}
mock_provider "archive" {}

# どの run も region だけは必ず渡す。既定値の無い必須の変数で、ここに置くと各 run で
# 上書きできる。
variables {
  region = "ap-northeast-1"
}

# ---------------------------------------------------------------------------
# 正常: 既定値のまま(region だけを渡す)
# ---------------------------------------------------------------------------
run "defaults_keep_current_shape" {
  command = plan

  assert {
    condition     = aws_scheduler_schedule.reaper.schedule_expression == "rate(5 minutes)"
    error_message = "reaper_schedule の既定値が今と同じ rate(5 minutes) になっていない"
  }

  assert {
    condition = alltrue([
      aws_cloudwatch_log_group.orchestrator.retention_in_days == 90,
      aws_cloudwatch_log_group.authorizer.retention_in_days == 90,
      aws_cloudwatch_log_group.reaper.retention_in_days == 90,
    ])
    error_message = "ロググループ 3 つの保持日数の既定値が 90 になっていない"
  }

  assert {
    condition     = startswith(local.name, "lambda-microvms-traininglab-")
    error_message = "既定の名前が今と同じ lambda-microvms-traininglab- で始まっていない"
  }

  assert {
    condition     = local.default_tags == { ManagedBy = "terraform", Project = "lambda-microvms-traininglab" }
    error_message = "既定のタグが ManagedBy と Project の 2 つになっていない(作者に結び付く値が残っていないか)"
  }
}

# ---------------------------------------------------------------------------
# 正常: 足した 5 つの output が値を持つ
# ---------------------------------------------------------------------------
run "added_outputs_have_values" {
  command = plan

  variables {
    region      = "us-east-1"
    name_prefix = "second-env"
  }

  assert {
    condition     = output.region == "us-east-1"
    error_message = "output の region が渡した値と同じになっていない"
  }

  assert {
    condition     = output.name_prefix == "second-env"
    error_message = "output の name_prefix が渡した値と同じになっていない"
  }

  # 接尾辞は上の mock_provider "random" で 0a1b2c3d に固定してある。
  assert {
    condition     = output.image_name == "second-env-0a1b2c3d-lab-image"
    error_message = "output の image_name が \"<接頭辞>-<接尾辞>-lab-image\" の形になっていない"
  }

  assert {
    condition     = output.progress_table_name == "second-env-0a1b2c3d-progress"
    error_message = "output の progress_table_name が progress 表の名前になっていない"
  }

  assert {
    condition     = output.authorizer_function_name == "second-env-0a1b2c3d-authorizer"
    error_message = "output の authorizer_function_name が authorizer の関数名になっていない"
  }
}

# ---------------------------------------------------------------------------
# 正常: name_prefix の長さの両端(1 文字と 39 文字)
# ---------------------------------------------------------------------------
run "name_prefix_shortest" {
  command = plan

  variables {
    name_prefix = "a"
  }

  assert {
    condition     = startswith(local.name, "a-")
    error_message = "1 文字の name_prefix が名前の頭に使われていない"
  }
}

run "name_prefix_longest" {
  command = plan

  variables {
    name_prefix = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" # a を 39 個
  }

  assert {
    condition     = length(var.name_prefix) == 39 && startswith(aws_scheduler_schedule.reaper.name, "${var.name_prefix}-")
    error_message = "39 文字の name_prefix が Scheduler の名前の頭に使われていない"
  }
}

# ---------------------------------------------------------------------------
# 正常: 利用者のタグを渡しても既定のタグが残る
# ---------------------------------------------------------------------------
run "user_tags_keep_managed_by" {
  command = plan

  variables {
    tags = { Owner = "x" }
  }

  assert {
    condition     = local.default_tags["ManagedBy"] == "terraform" && local.default_tags["Owner"] == "x"
    error_message = "tags を渡したときに ManagedBy が消えたか、渡したタグが足されていない"
  }
}

# ---------------------------------------------------------------------------
# 境界: rate の単数形と、変数で渡した値がそのまま使われること
# ---------------------------------------------------------------------------
run "reaper_schedule_singular_rate" {
  command = plan

  variables {
    reaper_schedule    = "rate(1 minute)"
    log_retention_days = 30
  }

  assert {
    condition     = aws_scheduler_schedule.reaper.schedule_expression == "rate(1 minute)"
    error_message = "rate(1 minute) が Scheduler の式に使われていない"
  }

  assert {
    condition     = aws_cloudwatch_log_group.reaper.retention_in_days == 30
    error_message = "log_retention_days がロググループの保持日数に使われていない"
  }
}

# ---------------------------------------------------------------------------
# 異常: 値の検証で plan が止まる
# ---------------------------------------------------------------------------
run "region_not_region_shape" {
  command = plan

  variables {
    region = "Tokyo"
  }

  expect_failures = [var.region]
}

run "region_empty" {
  command = plan

  variables {
    region = ""
  }

  expect_failures = [var.region]
}

run "name_prefix_uppercase" {
  command = plan

  variables {
    name_prefix = "Lambda-traininglab"
  }

  expect_failures = [var.name_prefix]
}

run "name_prefix_too_long" {
  command = plan

  variables {
    name_prefix = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" # a を 40 個
  }

  expect_failures = [var.name_prefix]
}

run "name_prefix_trailing_hyphen" {
  command = plan

  variables {
    name_prefix = "traininglab-"
  }

  expect_failures = [var.name_prefix]
}

run "name_prefix_empty" {
  command = plan

  variables {
    name_prefix = ""
  }

  expect_failures = [var.name_prefix]
}

# 2 つの変数の検証は互いに独立なので 1 つの run にまとめる。どちらかが止まらなければ
# expect_failures の残りが見つからずに落ちる。
run "schedule_and_retention_invalid" {
  command = plan

  variables {
    reaper_schedule    = "every 5 minutes"
    log_retention_days = 45
  }

  expect_failures = [var.reaper_schedule, var.log_retention_days]
}
