"""opt-in のリージョン（アカウントで有効にしないと使えないリージョン）の扱いの単体テスト。

確かめるのは 3 つの筋道。

1. 有効化の状態の問い合わせ（`lab_common.region_opt_state`）: API の値を 5 つの状態に読み替える。
   失敗・読めない出力・知らない値は unknown にし、理由は決まった文面だけにする。opt-in でない
   リージョンには尋ねない。窓口はいつも同じリージョンで、`--account-id` を付けない
2. 立ち上げの前提の検査: 指定の opt-in のリージョンが有効でなければ、状態ごとの理由 1 行で
   終了コード 2。認証の確認は窓口のリージョンで行い、有効にしていないリージョンでも本当の理由が出る。
   片付けの前提の検査は状態を尋ねない
3. 残存確認と片付け: 有効でない（disabled・enabling）リージョンは調べずに名前を出し、判定できない
   リージョンは名前と理由を出して失敗にする。無効化の途中（disabling）は調べる

AWS・ネットワークには一切出ない。スクリプトは boto3 を使わず AWS CLI を子プロセスで呼ぶので、
botocore の Stubber ではなく、呼び出し口（`Caller`）の `runner` を偽物に差し替えて CLI の応答を固定する。
偽物は既存のテストのもの（`test_lab_common.py` の `PreflightRunner`・`ListingRunner`、
`test_teardown.py` の `FakeAccount` と `World`）をそのまま使い、有効化の状態の答えだけを仕込む。

opt-in のリージョンは `lc.SUPPORTED_REGION_LIST.opt_in_regions` から引き、コードをこのソースに書かない。
仕込み値（account id・ARN）は部品をつないで実行時に作る（このファイルも公開物に入り、秘匿値の
検査を掛けられるため）。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

# `<repo>/tests/unit/test_optin_regions.py` → parents[2] が `lambda-microvms-traininglab/`
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _REPO_ROOT / "scripts"
# scripts/ は package ではないので、探索先に足して読む（テストの中だけで足す）
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import lab_common as lc  # noqa: E402
# 既存のテストの偽物と前準備を使い回す。tests/unit/ は package ではなく、pytest がこのディレクトリを
# 探索先に足すので、モジュールとして読める（読んだテストがここで二重に集められることはない）
import test_lab_common as base  # noqa: E402
import test_teardown as td  # noqa: E402

BOOTSTRAP = td._load("bootstrap_for_optin", "bootstrap.py")

_OPT_IN = lc.SUPPORTED_REGION_LIST.opt_in_regions
_OPT_IN_REGION = _OPT_IN[0]
# opt-in でないリージョン。窓口のリージョンとは別のものを名前で選ぶ
_PLAIN_REGION = base._OTHER_REGION
assert _PLAIN_REGION not in _OPT_IN and _PLAIN_REGION != lc.ACCOUNT_API_REGION

# 権限が足りないときの AWS CLI の標準エラーの形。呼び出した人の ARN（アカウント ID を含む）が入る
_USER_ARN = "arn:aws:iam::" + base._ACCOUNT + ":user/" + "teacher"
_ACCESS_DENIED = (
    254,
    "",
    "An error occurred (AccessDeniedException) when calling the GetRegionOptStatus operation: User: "
    + _USER_ARN
    + " is not authorized to perform: account:GetRegionOptStatus",
)


@pytest.fixture(autouse=True)
def _no_region_env(monkeypatch):
    """単体テストの共通の前準備がリージョンの環境変数を置くので、外して始める（前提の検査が見るため）。"""
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)


def _value(argv, flag):
    return argv[argv.index(flag) + 1] if flag in argv else None


def _opt_calls(calls):
    return [argv for argv in calls if argv[:2] == ["aws", "account"]]


def _problem_lines(err: str) -> list[str]:
    return [line for line in err.splitlines() if line.startswith("precondition failed: ")]


# --- 1. 有効化の状態の問い合わせ -----------------------------------------------------------


def _query(tmp_path, region, answer=None):
    """`region_opt_state` を 1 回呼び、結果と呼ばれた列を返す。answer は opt-in のリージョンへの答え。"""
    statuses = {} if answer is None else {region: answer}
    runner = base.PreflightRunner(opt_status=statuses)
    ctx = base._context(base._workspace(tmp_path), runner)
    return lc.region_opt_state(ctx, region), runner.calls


@pytest.mark.parametrize(
    "value, expected",
    [
        ("ENABLED", lc.OPT_ENABLED),
        ("ENABLED_BY_DEFAULT", lc.OPT_ENABLED),
        ("ENABLING", lc.OPT_ENABLING),
        ("DISABLED", lc.OPT_DISABLED),
        ("DISABLING", lc.OPT_DISABLING),
    ],
)
def test_each_api_value_maps_to_one_of_the_five_states(tmp_path, value, expected):
    state, _ = _query(tmp_path, _OPT_IN_REGION, value)
    assert state == lc.RegionOptState(_OPT_IN_REGION, expected, None)


def test_an_unknown_value_is_unknown_without_echoing_the_value(tmp_path):
    state, _ = _query(tmp_path, _OPT_IN_REGION, "PENDING_REVIEW")
    assert state.status == lc.OPT_UNKNOWN
    assert state.reason == "知らない有効化の状態が返った"
    assert "PENDING_REVIEW" not in state.reason


@pytest.mark.parametrize("stdout", ["<html>", json.dumps({"RegionName": "x"}), json.dumps(["ENABLED"]), ""])
def test_output_that_cannot_be_read_is_unknown(tmp_path, stdout):
    state, _ = _query(tmp_path, _OPT_IN_REGION, (0, stdout, ""))
    assert (state.status, state.reason) == (lc.OPT_UNKNOWN, "aws account get-region-opt-status の出力を読めない")


def test_a_failed_call_is_unknown_with_its_exit_code(tmp_path):
    state, _ = _query(tmp_path, _OPT_IN_REGION, (255, "", "Could not connect to the endpoint URL"))
    assert state.status == lc.OPT_UNKNOWN
    assert state.reason == "aws account get-region-opt-status が終了コード 255 で失敗した"


def test_access_denied_names_the_missing_permission(tmp_path):
    state, _ = _query(tmp_path, _OPT_IN_REGION, _ACCESS_DENIED)
    assert state.status == lc.OPT_UNKNOWN
    assert state.reason == "account:GetRegionOptStatus の権限が要る"
    assert lc.OPT_STATUS_PERMISSION == "account:GetRegionOptStatus"


def test_a_region_that_is_not_opt_in_is_enabled_without_a_call(tmp_path):
    state, calls = _query(tmp_path, _PLAIN_REGION, "DISABLED")
    assert state == lc.RegionOptState(_PLAIN_REGION, lc.OPT_ENABLED, None)
    assert calls == []


def test_the_query_goes_to_the_account_api_window_for_the_callers_own_account(tmp_path):
    for region in _OPT_IN:
        _, calls = _query(tmp_path / region, region)
        assert len(calls) == 1
        argv = calls[0]
        assert argv[:3] == ["aws", "account", "get-region-opt-status"]
        assert _value(argv, "--region-name") == region
        assert _value(argv, "--region") == lc.ACCOUNT_API_REGION
        assert "--account-id" not in argv


@pytest.mark.parametrize(
    "answer",
    [_ACCESS_DENIED, (255, "", "request by " + _USER_ARN + " for account " + base._ACCOUNT + " failed")],
    ids=["access-denied", "other-failure"],
)
def test_the_reason_never_carries_the_account_or_the_arn(tmp_path, answer):
    state, _ = _query(tmp_path, _OPT_IN_REGION, answer)
    assert state.status == lc.OPT_UNKNOWN
    assert base._ACCOUNT not in state.reason and _USER_ARN not in state.reason


# --- 2. 立ち上げの前提の検査 -----------------------------------------------------------------


def _run_bootstrap(tmp_path, capsys, runner, region=_OPT_IN_REGION):
    """立ち上げを入口から回す。前提の検査で止まる場面だけに使う（通ると段へ進むため）。"""
    paths = base._workspace(tmp_path, region=region)
    clock = base.FakeClock()
    caller = lc.Caller(
        paths.log_dir,
        runner=runner,
        clock=clock.now,
        sleeper=clock.sleep,
        read_line=lambda: None,
        say=lambda text: None,
        is_posix=os.name == "posix",
    )
    code = BOOTSTRAP.main(["--yes"], caller=caller, paths=paths)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_bootstrap_preflight_passes_when_the_opt_in_region_is_enabled(tmp_path):
    paths = base._workspace(tmp_path, region=_OPT_IN_REGION)
    runner = base.PreflightRunner()

    result = lc.preflight(base._context(paths, runner), need_state=False, check_opt_in=True)

    assert result.settings.region == _OPT_IN_REGION
    assert [_value(argv, "--region-name") for argv in _opt_calls(runner.calls)] == [_OPT_IN_REGION]
    assert not any(base._is_mutating(argv) for argv in runner.calls)


def test_bootstrap_stops_with_2_and_only_the_real_reason_when_the_region_is_not_enabled(tmp_path, capsys):
    """有効にしていないリージョンの窓口では認証の確認が落ちる見込みだが、出るのは「有効化が要る」の 1 行だけ。"""
    runner = base.PreflightRunner(
        opt_status={_OPT_IN_REGION: "DISABLED"},
        sts_by_region={_OPT_IN_REGION: (255, "", "Could not connect to the endpoint URL")},
    )

    code, out, err = _run_bootstrap(tmp_path, capsys, runner)

    assert code == lc.EXIT_PRECONDITION and out == ""
    problems = _problem_lines(err)
    assert len(problems) == 1, problems
    assert _OPT_IN_REGION in problems[0] and "アカウントで有効にしていない。有効化が要る" in problems[0]
    assert not any(base._is_mutating(argv) for argv in runner.calls)


def test_identity_is_checked_at_the_window_only_for_opt_in_regions(tmp_path):
    for region, window in ((_OPT_IN_REGION, lc.ACCOUNT_API_REGION), (_PLAIN_REGION, _PLAIN_REGION)):
        paths = base._workspace(tmp_path / region, region=region)
        runner = base.PreflightRunner()
        lc.preflight(base._context(paths, runner), need_state=False, check_opt_in=True)
        sts = [argv for argv in runner.calls if argv[:2] == ["aws", "sts"]]
        assert [_value(argv, "--region") for argv in sts] == [window], region

    # 片付けの前提の検査（check_opt_in を渡さない）も同じ窓口で認証を見るが、有効化の状態は尋ねない。
    # 立ち上げのリージョンの状態は残存確認が扱い、ここで止めると片付けの途中からやり直せなくなるため
    paths = base._workspace(tmp_path / "teardown", region=_OPT_IN_REGION)
    runner = base.PreflightRunner(opt_status={_OPT_IN_REGION: "DISABLED"})
    lc.preflight(base._context(paths, runner, command="teardown"), need_state=False)
    assert _opt_calls(runner.calls) == []
    assert [_value(argv, "--region") for argv in runner.calls if argv[:2] == ["aws", "sts"]] == [lc.ACCOUNT_API_REGION]


def test_when_identity_fails_at_the_window_the_state_is_not_asked(tmp_path, capsys):
    runner = base.PreflightRunner(
        opt_status={_OPT_IN_REGION: "DISABLED"},
        sts_by_region={lc.ACCOUNT_API_REGION: (255, "", "ExpiredToken")},
    )

    code, _, err = _run_bootstrap(tmp_path, capsys, runner)

    assert code == lc.EXIT_PRECONDITION
    problems = _problem_lines(err)
    assert len(problems) == 1 and "AWS の認証が通らない" in problems[0], problems
    assert _opt_calls(runner.calls) == []


@pytest.mark.parametrize(
    "answer, expected",
    [
        ("ENABLING", "有効化の途中。有効になってから実行し直す"),
        ("DISABLING", "無効化の途中"),
        ("PENDING_REVIEW", "有効かどうか判定できない（知らない有効化の状態が返った）"),
        (_ACCESS_DENIED, "有効かどうか判定できない（account:GetRegionOptStatus の権限が要る）"),
    ],
    ids=["enabling", "disabling", "unknown-value", "unknown-permission"],
)
def test_each_state_that_is_not_enabled_stops_with_its_reason(tmp_path, capsys, answer, expected):
    runner = base.PreflightRunner(opt_status={_OPT_IN_REGION: answer})

    code, out, err = _run_bootstrap(tmp_path, capsys, runner)

    assert code == lc.EXIT_PRECONDITION and out == ""
    problems = _problem_lines(err)
    assert len(problems) == 1 and expected in problems[0], problems
    assert base._ACCOUNT not in err and _USER_ARN not in err


def test_a_region_outside_the_list_stops_as_before_without_asking(tmp_path, capsys):
    runner = base.PreflightRunner()

    code, _, err = _run_bootstrap(tmp_path, capsys, runner, region="zz-nowhere-1")

    assert code == lc.EXIT_PRECONDITION
    problems = _problem_lines(err)
    assert len(problems) == 1 and "region zz-nowhere-1 は対応リージョンの一覧に無い" in problems[0]
    # 一覧を案内する文面には opt-in のリージョンも並ぶ（一覧の正本から組み立てるため）
    assert all(region in problems[0] for region in _OPT_IN)
    assert _opt_calls(runner.calls) == []


# --- 3. 残存確認と片付け -----------------------------------------------------------------


def _failing_in(runner, region, operation):
    """runner の答えのうち、region での operation の一覧だけを失敗にする包み。"""

    def run(argv):
        if operation in argv and _value(argv, "--region") == region:
            runner.calls.append(argv)
            return 254, "", "An error occurred (InternalFailure) for " + base._ROLE_ARN
        return runner(argv)

    return run


def _listed_regions(calls):
    """有効化の状態の問い合わせを除き、一覧を引いたリージョン。"""
    return {_value(argv, "--region") for argv in calls if argv[:2] != ["aws", "account"]}


def test_only_one_enabled_opt_in_region_is_checked_and_teardown_succeeds(tmp_path, capsys):
    world = td.World(tmp_path)
    td._ready(world)
    enabled, *disabled = _OPT_IN
    world.account.opt_status = {region: "DISABLED" for region in disabled}

    code, out, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_OK and out == "leftovers=0\n"
    skipped = [line for line in err.splitlines() if line.startswith("有効でないので見なかったリージョン: ")]
    assert skipped == ["有効でないので見なかったリージョン: " + ", ".join(f"{region}（disabled）" for region in disabled)]
    seen = next(line for line in err.splitlines() if line.startswith("残存確認で見たリージョン: "))
    assert enabled in seen and not any(region in seen for region in disabled)
    assert not (_listed_regions(world.account.calls) & set(disabled))
    assert enabled in _listed_regions(world.account.calls)


def test_a_failed_listing_in_an_enabled_opt_in_region_fails_the_step(tmp_path):
    runner = base.ListingRunner()
    ctx = base._leftover_context(tmp_path, _failing_in(runner, _OPT_IN_REGION, "list-microvms"))

    with pytest.raises(lc.StepFailed) as raised:
        lc.count_leftovers(ctx, base._VIEW)

    assert raised.value.exit_code == lc.EXIT_STOPPED
    assert "aws lambda-microvms list-microvms が終了コード 254" in raised.value.lines[0]


def test_an_undetermined_region_fails_teardown_and_check_only_with_the_permission_guide(tmp_path, capsys):
    world = td.World(tmp_path)
    td._ready(world)
    world.account.opt_status = {_OPT_IN_REGION: _ACCESS_DENIED}

    code, out, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_STOPPED and out == ""
    assert f"有効かどうか判定できなかったリージョン: {_OPT_IN_REGION}（account:GetRegionOptStatus の権限が要る）" in err
    assert "stopped at step 6/6: check leftovers" in err
    assert "有効かどうか判定できないリージョンがある" in err
    assert "権限（account:GetRegionOptStatus）か接続を確かめて" in err and "--check-only" in err
    assert "手で消すコマンド" not in err
    assert "leftovers-checked" not in world.record()["teardownSteps"]
    assert _OPT_IN_REGION not in _listed_regions(world.account.calls)

    # 権限を足す前の --check-only も同じ理由で 1 に終わり、権限を足せば 0 で終わる
    code, out, err = world.run(capsys, "--check-only")
    assert code == lc.EXIT_STOPPED and out == "" and "権限（account:GetRegionOptStatus）" in err
    world.account.opt_status = {}
    code, out, _ = world.run(capsys, "--check-only")
    assert code == lc.EXIT_OK and out == "leftovers=0\n"


def test_an_enabling_region_is_skipped_and_named(tmp_path, capsys):
    runner = base.ListingRunner()
    runner.opt_status = {_OPT_IN_REGION: "ENABLING"}
    ctx = base._leftover_context(tmp_path, runner)

    result = lc.count_leftovers(ctx, base._VIEW)
    clean = lc.report_leftovers(ctx, result)

    captured = capsys.readouterr()
    assert clean is True and captured.out == "leftovers=0\n"
    assert result.skipped_regions == [lc.RegionOptState(_OPT_IN_REGION, lc.OPT_ENABLING, None)]
    assert f"有効でないので見なかったリージョン: {_OPT_IN_REGION}（enabling）" in captured.err
    assert _OPT_IN_REGION not in _listed_regions(runner.calls)
    assert not any(row.region == _OPT_IN_REGION for row in result.rows)

    # 立ち上げのリージョンそのものが飛ばされたときは、そのリージョン固有の 6 項目は数えないが、
    # global の s3・iam は有効化の状態の窓口で数える。そのことを「残存確認で見たリージョン」の行に書く
    runner = base.ListingRunner()
    runner.opt_status = {_OPT_IN_REGION: "ENABLING"}
    ctx = base._leftover_context(tmp_path / "home", runner)
    ctx.region = _OPT_IN_REGION

    result = lc.count_leftovers(ctx, base._VIEW)
    clean = lc.report_leftovers(ctx, result)

    captured = capsys.readouterr()
    assert clean is True and captured.out == "leftovers=0\n"
    assert {row.kind for row in result.rows} == {"microvm", "image", "s3", "iam"}
    assert f"{lc.ACCOUNT_API_REGION} の窓口で見た" in captured.err
    assert "見ていない" not in captured.err
    assert _OPT_IN_REGION not in _listed_regions(runner.calls)


def _home_skipped_context(tmp_path, runner, answer):
    """立ち上げのリージョンを opt-in にし、その状態を answer にした残存確認の文脈。"""
    runner.opt_status = {_OPT_IN_REGION: answer}
    ctx = base._leftover_context(tmp_path, runner)
    ctx.region = _OPT_IN_REGION
    return ctx


@pytest.mark.parametrize(
    "answer", ["DISABLED", "ENABLING", _ACCESS_DENIED], ids=["disabled", "enabling", "unknown"]
)
def test_global_items_are_listed_at_the_window_when_the_home_region_is_passed(tmp_path, answer):
    runner = base.ListingRunner()
    ctx = _home_skipped_context(tmp_path, runner, answer)

    result = lc.count_leftovers(ctx, base._VIEW)

    globals_ = [argv for argv in runner.calls if argv[1:3] in (["s3api", "list-buckets"], ["iam", "list-roles"])]
    assert len(globals_) == 2
    assert all(_value(argv, "--region") == lc.ACCOUNT_API_REGION for argv in globals_)
    assert {(row.region, row.kind) for row in result.rows if row.region == lc.GLOBAL_REGION} == {
        (lc.GLOBAL_REGION, "s3"),
        (lc.GLOBAL_REGION, "iam"),
    }
    # 立ち上げのリージョン固有の一覧（関数・API・表・スケジュール・ロググループ）は引かない
    regional = {"list-functions", "get-apis", "list-tables", "list-schedules", "describe-log-groups"}
    assert not any(argv[2] in regional for argv in runner.calls)
    assert _OPT_IN_REGION not in _listed_regions(runner.calls)


@pytest.mark.parametrize(
    "command, item, kind",
    [
        (("s3api", "list-buckets"), {"Name": base._ENVIRONMENT + "-artifact"}, "s3"),
        (("iam", "list-roles"), {"RoleName": base._ENVIRONMENT + "-build"}, "iam"),
    ],
    ids=["s3", "iam"],
)
def test_a_global_leftover_seen_at_the_window_fails_the_check(tmp_path, capsys, command, item, kind):
    runner = base.ListingRunner()
    runner.add(*command, lc.ACCOUNT_API_REGION, item)
    ctx = _home_skipped_context(tmp_path, runner, "DISABLED")

    result = lc.count_leftovers(ctx, base._VIEW)
    clean = lc.report_leftovers(ctx, result)

    captured = capsys.readouterr()
    assert clean is False
    assert captured.out == f"leftover\t{lc.GLOBAL_REGION}\t{kind}\t1\n"
    assert "leftovers=0" not in captured.out


def test_a_disabling_region_is_still_checked_and_a_failed_listing_fails(tmp_path):
    runner = base.ListingRunner()
    runner.opt_status = {_OPT_IN_REGION: "DISABLING"}
    ctx = base._leftover_context(tmp_path, _failing_in(runner, _OPT_IN_REGION, "list-microvms"))

    with pytest.raises(lc.StepFailed) as raised:
        lc.count_leftovers(ctx, base._VIEW)

    assert "aws lambda-microvms list-microvms が終了コード 254" in raised.value.lines[0]
    assert _OPT_IN_REGION in _listed_regions(runner.calls)


def test_reports_never_show_the_account_the_arn_or_the_codes(tmp_path, capsys):
    world = td.World(tmp_path)
    td._ready(world)
    planted_arn = "arn:aws:iam::" + td._ACCOUNT + ":user/" + "teacher"
    world.account.opt_status = {
        _OPT_IN[0]: (254, "", "An error occurred (AccessDeniedException): User: " + planted_arn + " is not authorized"),
        _OPT_IN[1]: (255, td._NOISY_STDOUT, td._NOISY_STDERR),
        _OPT_IN[2]: "DISABLED",
    }

    first = world.run(capsys, "--yes")
    second = world.run(capsys, "--check-only")

    for code, out, err in (first, second):
        assert code == lc.EXIT_STOPPED
        td._assert_nothing_planted(out, err)
        assert planted_arn not in out + err


def test_undetermined_regions_are_named_before_a_later_listing_fails(tmp_path, capsys):
    runner = base.ListingRunner()
    runner.opt_status = {_OPT_IN_REGION: (255, "", "Could not connect to the endpoint URL")}
    runner.fail = ("iam", "list-roles")
    ctx = base._leftover_context(tmp_path, runner)

    with pytest.raises(lc.StepFailed):
        lc.count_leftovers(ctx, base._VIEW)

    expected = (
        f"有効かどうか判定できなかったリージョン: {_OPT_IN_REGION}"
        "（aws account get-region-opt-status が終了コード 255 で失敗した）"
    )
    assert expected in capsys.readouterr().err


def test_account_calls_only_read_the_opt_status_and_scripts_never_change_it(tmp_path, capsys):
    world = td.World(tmp_path)
    td._ready(world)

    code, _, _ = world.run(capsys, "--yes")

    assert code == lc.EXIT_OK
    account_calls = _opt_calls(world.account.calls)
    assert len(account_calls) == len(_OPT_IN)
    assert all(argv[2] == "get-region-opt-status" and "--account-id" not in argv for argv in account_calls)
    for source in sorted(_SCRIPTS.glob("*.py")):
        text = source.read_text(encoding="utf-8")
        assert "enable-region" not in text and "disable-region" not in text, source.name
