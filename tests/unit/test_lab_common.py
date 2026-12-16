"""立ち上げ・片付けの共有部品（`scripts/lab_common.py`）の単体テスト。

確かめるのは部品ごとの約束。

1. 呼び出し口: 子プロセスと HTTP の出力を手元のログに書き、講師コードと配布コードの形を置き換える。
   講師向け API の本文とヘッダはログに書かない。500 番台と応答なしは 2 回までやり直す
2. 進み具合の記録: 一時ファイルに書いてから置き換える・知らない版や形の崩れで止まる・tfvars との
   食い違いを見つける・完了済みの記録を退けるときに講師コードを消す
3. ファイルの権限: POSIX のときだけ所有者に絞る。それ以外の OS では変えずに 1 行だけ知らせる

AWS・Terraform・ネットワークには一切出ない。呼び出し口の中身（子プロセスの起動・HTTP の送信・
時計・sleep）だけを偽物に差し替える。例外は既定の子プロセスの起動を確かめる 1 ケースで、
このテストを動かしている Python 自身を起動する。

仕込み値（account id・ARN・配布コード・トークンの形）は、ソースの 1 行に値の形が現れないよう
部品をつないで実行時に作る。このファイルも公開物に入り、秘匿値の検査を掛けられるため。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import sys
import zipfile
from pathlib import Path

import pytest

# `<repo>/tests/unit/test_lab_common.py` → parents[2] が `lambda-microvms-traininglab/`
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _REPO_ROOT / "scripts"
# scripts/ は package ではないので、探索先に足して読む（テストの中だけで足す）
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import lab_common as lc  # noqa: E402

# --- 仕込み値（部品をつないで作る） ------------------------------------------------
_ACCOUNT = "5170" + "2836" + "9914"
_ROLE_ARN = "arn:aws:iam::" + _ACCOUNT + ":role/u3-build"
_TRAINEE_CODE = "lab" + "-" + "5d2" + "e7a"
_INSTRUCTOR_CODE = "inst" + "-" + "a17" + "c42"
_CUSTOM_CODE = "kept" + "-by-" + "hand" + "-77"
_TOKEN = "Zm9yZ2Vk" + "LXByb3h5" + "LXRva2Vu"
# 対応リージョンの一覧にあるものを名前で選ぶ（作者が実際に使うリージョンをテストに書かない）。
# 位置で引くと、一覧を確かめ直して長さや並びが変わったときに、別のリージョンを指したまま通る。


def _supported(region: str) -> str:
    assert region in lc.SUPPORTED_REGION_LIST.regions, f"{region} が対応リージョンの一覧に無い"
    return region


_REGION = _supported("us-east-1")
_OTHER_REGION = _supported("us-east-2")
# 残存確認が数える項目の数。制御プレーンのリージョンの 6 項目・global の 2 項目と、対応リージョン
# ごとの MicroVM とイメージ
_LEFTOVER_ROWS = 8 + 2 * len(lc.SUPPORTED_REGION_LIST.regions)

_ON_POSIX = os.name == "posix"


class FakeClock:
    """時計と sleep の偽物。sleep は待たずに時計を進める。"""

    def __init__(self) -> None:
        self.t = 1_800_000_000.0
        self.slept: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds


def _caller(tmp_path, *, runner=None, http_send=None, is_posix=None, said=None, clock=None):
    clock = clock or FakeClock()
    said = said if said is not None else []
    return lc.Caller(
        tmp_path / "verify" / ".bootstrap-logs",
        runner=runner,
        http_send=http_send,
        clock=clock.now,
        sleeper=clock.sleep,
        read_line=lambda: None,
        say=said.append,
        is_posix=is_posix,
    )


def _paths(tmp_path) -> "lc.Paths":
    (tmp_path / "verify").mkdir(exist_ok=True)
    return lc.Paths(tmp_path)


def _read_logs(caller) -> str:
    return "".join(path.read_text(encoding="utf-8") for path in sorted(caller.log_dir.glob("*.log")))


# --- 1. 呼び出し口 -------------------------------------------------------------------


def test_command_output_goes_to_the_step_log_with_codes_redacted(tmp_path):
    """子プロセスの出力はログに入り、講師コード・配布コードの形・この実行の秘匿の値が残らない。"""
    noisy = f"role {_ROLE_ARN}\ncodes {_TRAINEE_CODE} {_INSTRUCTOR_CODE} {_CUSTOM_CODE}\n"
    caller = _caller(tmp_path, runner=lambda argv: (3, noisy, "boom " + _CUSTOM_CODE))
    caller.add_secret(_CUSTOM_CODE)

    result = caller.run(["aws", "dynamodb", "put-item", "--item", _CUSTOM_CODE], step="code-issued")

    log = _read_logs(caller)
    assert result.returncode == 3 and result.stdout == noisy
    assert caller.log_path("code-issued").name.endswith("-code-issued.log")
    assert "exit 3" in log and "aws dynamodb put-item" in log
    for secret in (_TRAINEE_CODE, _INSTRUCTOR_CODE, _CUSTOM_CODE):
        assert secret not in log
    assert log.count(lc.REDACTED) == 5
    # account id と ARN は利用者自身の値で原因を読むのに要るので、置き換えない
    assert _ROLE_ARN in log


def test_code_shape_inside_a_resource_name_is_not_redacted(tmp_path):
    caller = _caller(tmp_path)
    name = "classroom-" + "lab" + "-" + "c0ffee" + "-labs"
    assert caller.redact(name) == name
    assert caller.redact("code " + _TRAINEE_CODE) == "code " + lc.REDACTED


def test_http_logs_status_but_neither_body_nor_header(tmp_path):
    body = json.dumps({"labs": [{"labId": "x", "accessCode": _TRAINEE_CODE, "token": _TOKEN}]}).encode()
    sent = []

    def http_send(method, url, headers, timeout):
        sent.append((method, url, headers, timeout))
        return 200, body

    caller = _caller(tmp_path, http_send=http_send)
    response = caller.http("GET", "https://api.test.invalid/labs", {"X-Lab-Code": _CUSTOM_CODE}, step="labs-deleted")

    log = _read_logs(caller)
    assert (response.status, response.body) == (200, body)
    assert sent[0][3] == lc.HTTP_TIMEOUT_SECONDS
    assert "HTTP GET /labs -> 200" in log
    for secret in (_TRAINEE_CODE, _TOKEN, _CUSTOM_CODE, "accessCode"):
        assert secret not in log


def test_http_retries_server_errors_twice_then_returns_the_last_status(tmp_path):
    clock = FakeClock()
    calls = []

    def http_send(method, url, headers, timeout):
        calls.append(method)
        return 500, b"{}"

    caller = _caller(tmp_path, http_send=http_send, clock=clock)
    response = caller.http("DELETE", "https://api.test.invalid/labs/a", {}, step="labs-deleted")

    assert response.status == 500
    assert len(calls) == 1 + lc.HTTP_RETRIES
    assert clock.slept == [lc.HTTP_RETRY_WAIT_SECONDS] * lc.HTTP_RETRIES


def test_http_timeout_is_retried_and_can_recover(tmp_path):
    outcomes = [TimeoutError(), TimeoutError(), (204, b"")]

    def http_send(method, url, headers, timeout):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    caller = _caller(tmp_path, http_send=http_send)
    response = caller.http("DELETE", "https://api.test.invalid/labs/a", {}, step="labs-deleted")

    assert response.status == 204
    assert "no response (TimeoutError)" in _read_logs(caller)


def test_http_without_any_response_returns_none_status(tmp_path):
    def http_send(method, url, headers, timeout):
        raise lc.urllib.error.URLError("unreachable")

    caller = _caller(tmp_path, http_send=http_send)
    response = caller.http("GET", "https://api.test.invalid/labs", {}, step="labs-deleted")

    assert response.status is None


def test_http_client_errors_are_not_retried(tmp_path):
    calls = []

    def http_send(method, url, headers, timeout):
        calls.append(method)
        return 403, b""

    caller = _caller(tmp_path, http_send=http_send)
    assert caller.http("GET", "https://api.test.invalid/labs", {}, step="labs-deleted").status == 403
    assert len(calls) == 1


def test_command_description_carries_no_values():
    """失敗の案内に出す名前は、子プロセスと副コマンドだけで、値（パス・テーブル名）を含まない。"""
    describe = lambda *argv: lc.CommandResult(argv, 1, "", "").describe()  # noqa: E731

    assert describe("terraform", "-chdir=/somewhere/verify", "apply", "-auto-approve") == "terraform apply"
    assert describe("aws", "dynamodb", "put-item", "--table-name", "t") == "aws dynamodb put-item"
    assert describe("aws", "s3", "cp", "a.zip", "s3://b/k") == "aws s3 cp"
    assert describe("aws", "--version") == "aws"
    assert lc.CommandResult(("x",), 1, "a\nb\n", "c\n").line_count() == 3


def test_default_runner_starts_a_process_without_a_shell(tmp_path):
    """既定の子プロセスの起動。引数はリストのまま渡り、空白を含む引数も 1 つのまま届く。"""
    argument = "空白 を 含む"
    # 子の出力は端末の文字コードに左右されるので、ascii() で受け取って比べる
    code, out, err = lc._run_subprocess(
        [sys.executable, "-c", "import sys; print(len(sys.argv) - 1, ascii(sys.argv[1]))", argument]
    )
    assert (code, out.strip(), err) == (0, f"1 {ascii(argument)}", "")

    missing = lc._run_subprocess([str(tmp_path / "no-such-command")])
    assert missing[0] == 127


def test_console_writes_results_to_stdout_and_prose_to_stderr(capsys):
    console = lc.Console(sys.stdout, sys.stderr)
    console.emit("api_endpoint=x")
    console.say("step 1/7: first apply")
    captured = capsys.readouterr()
    assert captured.out == "api_endpoint=x\n"
    assert captured.err == "step 1/7: first apply\n"


def test_paths_label_is_relative_to_the_repo(tmp_path):
    paths = lc.Paths(tmp_path / "repo")
    assert paths.label(paths.progress) == "verify/.bootstrap-progress.json"
    # repo の外は名前だけにする（絶対パスにはユーザーディレクトリの名前が入る）
    assert paths.label(tmp_path / "elsewhere" / "x.log") == "x.log"


# --- 2. 進み具合の記録 ---------------------------------------------------------------


def _store(tmp_path, **caller_kwargs):
    paths = _paths(tmp_path)
    caller = _caller(tmp_path, **caller_kwargs)
    return paths, caller, lc.ProgressStore(paths, caller)


def test_progress_round_trip_and_no_temporary_file_left(tmp_path):
    paths, caller, store = _store(tmp_path)
    progress = lc.Progress.new("classroom", _REGION)
    progress.mark(lc.BOOTSTRAP, "first-apply")
    progress.set("environmentName", "classroom-0a1b2c3d")
    progress.set("outputs", {"image_name": "classroom-0a1b2c3d-lab-image"})

    store.save(progress)
    loaded = store.load()

    assert loaded.to_dict() == progress.to_dict()
    assert loaded.output("image_name") == "classroom-0a1b2c3d-lab-image"
    assert sorted(path.name for path in paths.verify.iterdir()) == [".bootstrap-progress.json"]


def test_missing_progress_reads_as_none(tmp_path):
    _, _, store = _store(tmp_path)
    assert store.load() is None


def test_progress_fills_missing_optional_fields(tmp_path):
    paths, _, store = _store(tmp_path)
    paths.progress.write_text(json.dumps({"version": 1, "namePrefix": "p", "region": _REGION}), encoding="utf-8")

    loaded = store.load()

    assert loaded.get("imageAttempt") == 0
    assert loaded.steps(lc.BOOTSTRAP) == [] and loaded.steps(lc.TEARDOWN) == []


@pytest.mark.parametrize(
    "content, expected",
    [
        ("{not json", "JSON として読めない"),
        (json.dumps([1, 2]), "オブジェクトでない"),
        (json.dumps({"version": 2, "namePrefix": "p", "region": "r"}), "知らないもの"),
        (json.dumps({"version": 1, "namePrefix": "", "region": "r"}), "namePrefix が無い"),
        (json.dumps({"version": 1, "namePrefix": "p", "region": "r", "bootstrapSteps": ["teleport"]}), "知らない段の印"),
        (json.dumps({"version": 1, "namePrefix": "p", "region": "r", "imageAttempt": -1}), "imageAttempt"),
        (json.dumps({"version": 1, "namePrefix": "p", "region": "r", "outputs": []}), "outputs"),
    ],
)
def test_broken_or_unknown_progress_is_a_precondition_error(tmp_path, content, expected):
    paths, _, store = _store(tmp_path)
    paths.progress.write_text(content, encoding="utf-8")

    with pytest.raises(lc.PreconditionError) as raised:
        store.load()

    assert raised.value.exit_code == lc.EXIT_PRECONDITION
    assert any(expected in line for line in raised.value.lines)


def test_loaded_instructor_code_becomes_a_secret_for_the_logs(tmp_path):
    paths, caller, store = _store(tmp_path)
    progress = lc.Progress.new("p", _REGION)
    progress.set("firstInstructorCode", _CUSTOM_CODE)
    store.save(progress)

    store.load()

    assert caller.redact("x " + _CUSTOM_CODE) == "x " + lc.REDACTED


def test_progress_mismatch_with_tfvars_is_named():
    progress = lc.Progress.new("classroom", _REGION)

    assert lc.check_progress_matches(progress, "classroom", _REGION) == []
    problems = lc.check_progress_matches(progress, "classroom-b", _OTHER_REGION)
    assert len(problems) == 2


def test_archive_done_drops_the_code_and_renames(tmp_path):
    paths, caller, store = _store(tmp_path)
    progress = lc.Progress.new("p", _REGION)
    progress.set("firstInstructorCode", _INSTRUCTOR_CODE)
    for step in lc.TEARDOWN_STEPS:
        progress.mark(lc.TEARDOWN, step)
    store.save(progress)

    target = store.archive_done(progress)

    assert not paths.progress.exists()
    assert target.name == f".bootstrap-progress.{caller.stamp}.done.json"
    archived = json.loads(target.read_text(encoding="utf-8"))
    assert archived["firstInstructorCode"] is None
    assert _INSTRUCTOR_CODE not in target.read_text(encoding="utf-8")


def test_mark_and_unmark_keep_the_order():
    progress = lc.Progress.new("p", _REGION)
    for step in ("first-apply", "archive-uploaded", "image-requested"):
        progress.mark(lc.BOOTSTRAP, step)
    progress.mark(lc.BOOTSTRAP, "first-apply")
    progress.unmark(lc.BOOTSTRAP, "image-requested", "image-created")

    assert progress.steps(lc.BOOTSTRAP) == ["first-apply", "archive-uploaded"]
    assert progress.has(lc.BOOTSTRAP, "archive-uploaded")


# --- 3. ファイルの権限 ---------------------------------------------------------------


@pytest.mark.skipif(not _ON_POSIX, reason="権限の確かめは POSIX のときだけ（ほかの OS では権限を変えない）")
def test_record_and_logs_are_owner_only_on_posix(tmp_path):
    paths, caller, store = _store(tmp_path)
    store.save(lc.Progress.new("p", _REGION))
    caller.log("first-apply", "x\n")

    assert stat.S_IMODE(paths.progress.stat().st_mode) == 0o600
    assert stat.S_IMODE(caller.log_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(caller.log_path("first-apply").stat().st_mode) == 0o600


def test_non_posix_leaves_permissions_and_says_so_once(tmp_path, monkeypatch):
    said = []
    _, caller, store = _store(tmp_path, is_posix=False, said=said)

    def refuse_chmod(*_args, **_kwargs):
        raise AssertionError("POSIX でないときに chmod を呼んだ")

    monkeypatch.setattr(lc.os, "chmod", refuse_chmod)
    store.save(lc.Progress.new("p", _REGION))
    caller.log("first-apply", "x\n")

    assert len(said) == 1 and "POSIX" in said[0]


# --- 4. 前提の検査・確認・ロック ---------------------------------------------------

_MAIN_TF = _REPO_ROOT / "verify" / "main.tf"


def _default_name_prefix() -> str:
    """本物の main.tf が持つ name_prefix の既定値（テストに書き写さない）。"""
    return re.search(
        r'variable\s+"name_prefix"\s*\{[^}]*?default\s*=\s*"([^"]*)"', _MAIN_TF.read_text(encoding="utf-8"), re.S
    ).group(1)


def _workspace(tmp_path, *, region=None, name_prefix=None, tfvars=True, main_tf=None):
    """一時ディレクトリに repo の形を作る。main.tf は本物を写す（required_version と既定値を読むため）。"""
    root = tmp_path / "repo"
    (root / "verify").mkdir(parents=True)
    (root / "verify" / "main.tf").write_text(
        main_tf if main_tf is not None else _MAIN_TF.read_text(encoding="utf-8"), encoding="utf-8"
    )
    if tfvars:
        lines = ["# テストの tfvars"]
        if region is not False:
            lines.append(f'region = "{region or _REGION}"  # 行末のコメント')
        if name_prefix:
            lines.append(f'name_prefix = "{name_prefix}"')
        (root / "verify" / "terraform.tfvars").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return lc.Paths(root)


def _is_mutating(argv) -> bool:
    """AWS の上のものを作る・消す・変える呼び出しか。前提の検査で 0 回であることを確かめる。"""
    if argv[0] == "terraform":
        return any(word in argv for word in ("apply", "destroy"))
    if argv[0] == "aws" and len(argv) > 2:
        if argv[1] == "s3":
            return argv[2] in ("cp", "rm", "rb", "mv")
        return argv[2].split("-")[0] in ("create", "delete", "put", "update", "terminate", "run")
    return False


class PreflightRunner:
    """前提の検査が呼ぶコマンドだけに答える偽物。呼ばれた列を残す。

    答えはコマンドの先頭 2 語で引く。ただし 2 つだけはリージョンで引けるようにしてある。
    opt-in のリージョンの有効化の状態（`aws account get-region-opt-status`）は `--region-name` の値で
    引き、既定は ENABLED（既存のテストは「opt-in の 4 つが有効」の世界で今の意味のまま動く）。
    認証の確認（`aws sts`）は `sts_by_region` に `--region` の値があればそれを返す。
    """

    def __init__(self, *, opt_status=None, sts_by_region=None, **overrides) -> None:
        self.calls: list[list[str]] = []
        self.answers = {
            "aws --version": (0, "aws-cli/2.35.10 Python/3.13.1 Linux/6.8 exe/x86_64\n", ""),
            "terraform version": (0, json.dumps({"terraform_version": "1.15.7"}), ""),
            "aws sts": (0, json.dumps({"Account": _ACCOUNT, "Arn": _ROLE_ARN}), ""),
            "terraform init": (0, "Terraform has been successfully initialized!\n", ""),
            "terraform show": (0, json.dumps({"format_version": "1.0"}), ""),
        }
        self.answers.update(overrides)
        # 値は API の RegionOptStatus の文字列か、(終了コード, 標準出力, 標準エラー) のそのままの答え
        self.opt_status: dict = dict(opt_status or {})
        self.sts_by_region: dict = dict(sts_by_region or {})

    def __call__(self, argv):
        self.calls.append(argv)
        words = [word for word in argv if not word.startswith("-chdir=")]
        if words[:2] == ["aws", "account"]:
            region = words[words.index("--region-name") + 1]
            answer = self.opt_status.get(region, "ENABLED")
            if isinstance(answer, tuple):
                return answer
            return 0, json.dumps({"RegionName": region, "RegionOptStatus": answer}), ""
        if words[:2] == ["aws", "sts"] and "--region" in words:
            region = words[words.index("--region") + 1]
            if region in self.sts_by_region:
                return self.sts_by_region[region]
        return self.answers.get(" ".join(words[:2]), (0, "{}", ""))


def _context(paths, runner, *, command="bootstrap", said=None, read_line=None, clock=None):
    said = said if said is not None else []
    clock = clock or FakeClock()
    caller = lc.Caller(
        paths.log_dir,
        runner=runner,
        clock=clock.now,
        sleeper=clock.sleep,
        read_line=read_line or (lambda: None),
        say=said.append,
        is_posix=_ON_POSIX,
    )
    console = lc.Console(sys.stdout, sys.stderr)
    return lc.Context(paths=paths, caller=caller, console=console, command=command, total=7)


@pytest.fixture
def clean_region_env(monkeypatch):
    """単体テストの共通の前準備がリージョンの環境変数を置くので、この節では外して始める。"""
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    return monkeypatch


def test_preflight_passes_and_reads_tfvars(tmp_path, clean_region_env):
    paths = _workspace(tmp_path)
    runner = PreflightRunner()
    clean_region_env.setenv("AWS_REGION", _REGION)

    result = lc.preflight(_context(paths, runner), need_state=False)

    assert result.settings == lc.Settings(_REGION, _default_name_prefix())
    assert result.record is None and result.state is None
    assert not any(_is_mutating(argv) for argv in runner.calls)
    sts = next(argv for argv in runner.calls if argv[:2] == ["aws", "sts"])
    assert sts[sts.index("--region") + 1] == _REGION
    assert "--profile" not in sts


def test_preflight_takes_name_prefix_from_tfvars_when_given(tmp_path, clean_region_env):
    paths = _workspace(tmp_path, name_prefix="classroom-b")
    assert lc.preflight(_context(paths, PreflightRunner()), need_state=False).settings.name_prefix == "classroom-b"


_OLD_AWS = (0, "aws-cli/2.35.9 Python/3.13.1 Linux/6.8\n", "")
_OLD_TERRAFORM = (0, json.dumps({"terraform_version": "1.6.6"}), "")
# main.tf の下限（1.11）のすぐ下の版。1.7〜1.10 の手元が前提の検査で止まることを確かめる
_TERRAFORM_1_10 = (0, json.dumps({"terraform_version": "1.10.5"}), "")


@pytest.mark.parametrize(
    "workspace_kwargs, runner_overrides, environ, expected",
    [
        ({"tfvars": False}, {}, {}, "terraform.tfvars が無い"),
        ({"region": False}, {}, {}, "region が無い"),
        ({"region": "zz-nowhere-1"}, {}, {}, "対応リージョンの一覧に無い"),
        ({}, {}, {"AWS_REGION": "zz-nowhere-9"}, "AWS_REGION"),
        ({}, {}, {"AWS_DEFAULT_REGION": "zz-nowhere-9"}, "AWS_DEFAULT_REGION"),
        ({}, {"aws --version": (127, "", "")}, {}, "AWS CLI が見つからない"),
        ({}, {"aws --version": _OLD_AWS}, {}, "AWS CLI が古い"),
        ({}, {"aws --version": (0, "something else", "")}, {}, "AWS CLI の版が読めない"),
        ({}, {"terraform version": (127, "", "")}, {}, "Terraform が見つからない"),
        ({}, {"terraform version": _OLD_TERRAFORM}, {}, "満たさない"),
        ({}, {"terraform version": _TERRAFORM_1_10}, {}, "満たさない"),
        ({}, {"terraform version": (0, "Terraform v1.15.7", "")}, {}, "Terraform の版が読めない"),
        ({}, {"aws sts": (255, "", "token expired")}, {}, "AWS の認証が通らない"),
        ({"main_tf": "# 空の main.tf\n"}, {}, {}, "required_version を読めない"),
    ],
)
def test_each_failed_precondition_stops_with_2_and_changes_nothing(
    tmp_path, clean_region_env, workspace_kwargs, runner_overrides, environ, expected
):
    paths = _workspace(tmp_path, **workspace_kwargs)
    runner = PreflightRunner(**runner_overrides)
    for name, value in environ.items():
        clean_region_env.setenv(name, value)

    with pytest.raises(lc.PreconditionError) as raised:
        lc.preflight(_context(paths, runner), need_state=True)

    assert raised.value.exit_code == lc.EXIT_PRECONDITION
    assert any(expected in line for line in raised.value.lines), raised.value.lines
    assert not any(_is_mutating(argv) for argv in runner.calls)
    assert not paths.progress.exists() and not paths.lock.exists()


def test_preflight_names_every_missing_tool_at_once(tmp_path, clean_region_env):
    paths = _workspace(tmp_path)
    runner = PreflightRunner(**{"aws --version": (127, "", ""), "terraform version": (127, "", "")})

    with pytest.raises(lc.PreconditionError) as raised:
        lc.preflight(_context(paths, runner), need_state=False)

    assert len(raised.value.lines) == 2
    # AWS CLI が無いときは認証の確かめを呼ばない
    assert not any(argv[:2] == ["aws", "sts"] for argv in runner.calls)


def test_progress_that_disagrees_with_tfvars_stops_with_2(tmp_path, clean_region_env):
    paths = _workspace(tmp_path)
    ctx = _context(paths, PreflightRunner())
    ctx.store.save(lc.Progress.new("someone-else", _REGION))

    with pytest.raises(lc.PreconditionError) as raised:
        lc.preflight(ctx, need_state=False)

    assert "namePrefix" in raised.value.lines[0]


def _state(*resources):
    return (0, json.dumps({"format_version": "1.0", "values": {"root_module": {"resources": list(resources)}}}), "")


_SUFFIX = "0a1b" + "2c3d"
_SUFFIX_RESOURCE = {"type": "random_id", "name": "suffix", "values": {"hex": _SUFFIX}}


def test_state_lookup_reads_the_suffix(tmp_path, clean_region_env):
    paths = _workspace(tmp_path)
    runner = PreflightRunner(**{"terraform show": _state(_SUFFIX_RESOURCE, {"type": "aws_s3_bucket", "name": "x"})})

    state = lc.preflight(_context(paths, runner, command="teardown"), need_state=True).state

    assert state == lc.StateView(True, _SUFFIX)
    init = next(argv for argv in runner.calls if "init" in argv)
    assert init[1] == f"-chdir={paths.verify}"


def test_empty_state_has_no_resources(tmp_path, clean_region_env):
    paths = _workspace(tmp_path)
    state = lc.preflight(_context(paths, PreflightRunner()), need_state=True).state
    assert state == lc.StateView(False, None)


@pytest.mark.parametrize(
    "overrides, expected",
    [
        ({"terraform init": (1, "", "Error: Failed to query available provider packages")}, "terraform init が通らない"),
        ({"terraform show": (0, "not json", "")}, "state を読めない"),
        ({"terraform show": (1, "", "boom")}, "state を読めない"),
    ],
)
def test_unreadable_state_stops_with_2(tmp_path, clean_region_env, overrides, expected):
    paths = _workspace(tmp_path)
    with pytest.raises(lc.PreconditionError) as raised:
        lc.preflight(_context(paths, PreflightRunner(**overrides)), need_state=True)
    assert expected in raised.value.lines[0]
    assert ".bootstrap-logs/" in raised.value.lines[0]


def test_environment_is_found_from_the_record_or_the_state():
    record = lc.Progress.new("classroom", _REGION)
    record.set("environmentName", "classroom-" + "1234" + "abcd")
    state = lc.StateView(True, "9f8e" + "7d6c")

    assert lc.require_environment(record, state, "classroom") == "classroom-" + "1234" + "abcd"
    assert lc.require_environment(None, state, "classroom") == "classroom-" + "9f8e" + "7d6c"
    # 記録はあるが名前も接尾辞も無い: 名前の付くものは作られていない
    assert lc.require_environment(lc.Progress.new("classroom", _REGION), lc.StateView(False, None), "classroom") is None


def test_unknown_environment_stops_with_2():
    with pytest.raises(lc.PreconditionError) as raised:
        lc.require_environment(None, lc.StateView(False, None), "classroom")
    assert "どの環境か分からない" in raised.value.lines[0]


def test_teardown_marks_decide_what_bootstrap_does():
    record = lc.Progress.new("p", _REGION)
    assert lc.teardown_progress_for_bootstrap(None) == "none"
    assert lc.teardown_progress_for_bootstrap(record) == "none"
    for step in lc.TEARDOWN_STEPS:
        record.mark(lc.TEARDOWN, step)
    assert lc.teardown_progress_for_bootstrap(record) == "archive"
    record.unmark(lc.TEARDOWN, "destroyed")
    with pytest.raises(lc.PreconditionError):
        lc.teardown_progress_for_bootstrap(record)


def _confirm_context(tmp_path, answer):
    paths = _workspace(tmp_path)
    reads = []

    def read_line():
        reads.append(True)
        return answer

    ctx = _context(paths, PreflightRunner(), read_line=read_line)
    ctx.region, ctx.name_prefix = _REGION, "classroom"
    return ctx, reads


def test_confirmation_with_yes_flag_does_not_ask(tmp_path, capsys):
    ctx, reads = _confirm_context(tmp_path, None)
    lc.confirm(ctx, assume_yes=True, action="課金の対象を作る")
    assert reads == [] and capsys.readouterr().err == ""


def test_confirmation_shows_region_and_prefix_and_accepts_yes(tmp_path, capsys):
    ctx, reads = _confirm_context(tmp_path, "yes\n")
    lc.confirm(ctx, assume_yes=False, action="課金の対象を作る")
    err = capsys.readouterr().err
    assert reads == [True]
    assert _REGION in err and "classroom" in err and "課金の対象を作る" in err


@pytest.mark.parametrize("answer", ["no\n", "y\n", "YES please\n", None])
def test_anything_but_yes_declines_with_1(tmp_path, answer):
    ctx, _ = _confirm_context(tmp_path, answer)
    with pytest.raises(lc.Declined) as raised:
        lc.confirm(ctx, assume_yes=False, action="課金の対象を作る")
    assert raised.value.exit_code == lc.EXIT_STOPPED


def test_lock_is_exclusive_and_names_its_place(tmp_path):
    paths = _workspace(tmp_path)
    ctx = _context(paths, PreflightRunner(), command="teardown")

    with lc.RunLock(ctx):
        assert json.loads(paths.lock.read_text(encoding="utf-8"))["command"] == "teardown"
        with pytest.raises(lc.PreconditionError) as raised:
            lc.RunLock(ctx).__enter__()
        assert raised.value.exit_code == lc.EXIT_PRECONDITION
        assert "verify/.bootstrap-progress.lock" in raised.value.lines[0]
        # 2 本目が失敗しても、1 本目のロックは消えない
        assert paths.lock.exists()
    assert not paths.lock.exists()


@pytest.mark.parametrize("raised_type", [RuntimeError, KeyboardInterrupt, lc.StepFailed])
def test_lock_is_removed_on_every_way_out(tmp_path, raised_type):
    paths = _workspace(tmp_path)
    ctx = _context(paths, PreflightRunner())

    with pytest.raises(raised_type):
        with lc.RunLock(ctx):
            raise raised_type()

    assert not paths.lock.exists()


@pytest.mark.skipif(not _ON_POSIX, reason="権限の確かめは POSIX のときだけ")
def test_lock_is_owner_only_on_posix(tmp_path):
    paths = _workspace(tmp_path)
    with lc.RunLock(_context(paths, PreflightRunner())):
        assert stat.S_IMODE(paths.lock.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    "version, constraint, expected",
    [
        ((1, 7, 0), ">= 1.7", True),
        ((1, 6, 6), ">= 1.7", False),
        ((1, 9, 8), ">= 1.7, < 2.0", True),
        ((2, 0, 0), ">= 1.7, < 2.0", False),
        ((1, 9, 8), "~> 1.7", True),
        ((2, 0, 0), "~> 1.7", False),
        ((1, 7, 5), "~> 1.7.3", True),
        ((1, 8, 0), "~> 1.7.3", False),
        ((1, 7, 0), "1.7.0", True),
        ((1, 7, 0), "!= 1.7.0", False),
        ((1, 7, 1), "> 1.7", True),
        ((1, 7, 0), "<= 1.6", False),
        ((1, 7, 0), ">= one", None),
    ],
)
def test_version_constraints(version, constraint, expected):
    assert lc.satisfies(version, constraint) is expected


def test_supported_region_list_has_date_and_source():
    """一覧に重複が無く、確かめた日付（YYYY-MM-DD）と、AWS の公開の URL を含む出典がある。

    件数と日付を直書きしないのは、確かめ直すたびに一覧の長さと日付が変わり、そのたびに
    このテストだけが落ちるから。中身が README と一致するかは README の文面テストが見る。
    """
    listing = lc.SUPPORTED_REGION_LIST
    assert listing.regions and len(listing.regions) == len(set(listing.regions))
    assert all(_REGION_CODE.fullmatch(region) for region in listing.regions), listing.regions
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", listing.checked_on)
    assert "https://aws.amazon.com/" in listing.source or "https://docs.aws.amazon.com/" in listing.source


_REGION_CODE = re.compile(r"[a-z]{2}(-[a-z]+)+-[0-9]+")


# --- 5. イメージの中身の zip ---------------------------------------------------------

_LAB_APP = _REPO_ROOT / "src" / "lab-app"


def _dockerfile_copy_entries(lab_app: Path) -> set[str]:
    """Dockerfile の COPY が使うファイルの名前（`/` 区切り）と、Dockerfile 自身。

    zip の中身の正解をテストに書き写さず、Dockerfile から導く。COPY が変われば zip も変わるべきなので。
    """
    expected = {"Dockerfile"}
    for line in (lab_app / "Dockerfile").read_text(encoding="utf-8").splitlines():
        words = line.split()
        if not words or words[0] != "COPY":
            continue
        for source in words[1:-1]:
            path = lab_app / source
            if path.is_dir():
                expected.update(
                    item.relative_to(lab_app).as_posix()
                    for item in path.rglob("*")
                    if item.is_file() and "__pycache__" not in item.parts and item.suffix != ".pyc"
                )
            else:
                expected.add(source)
    return expected


def _zip_names(path: Path) -> list[str]:
    with zipfile.ZipFile(path) as archive:
        return archive.namelist()


def test_archive_holds_exactly_what_the_dockerfile_copies(tmp_path):
    """本物の `src/lab-app/` から作った zip が、Dockerfile の COPY の対象とちょうど一致する。"""
    destination = tmp_path / "lab-app.zip"

    names = lc.build_archive(_LAB_APP, destination)

    assert set(_zip_names(destination)) == set(names) == _dockerfile_copy_entries(_LAB_APP)
    assert "minimal_kernel.py" not in names
    assert all("\\" not in name and not name.startswith("/") for name in names)


def test_archive_survives_japanese_and_spaces_and_skips_bytecode(tmp_path):
    lab_app = tmp_path / "日本語 と 空白" / "src" / "lab-app"
    shutil.copytree(_LAB_APP, lab_app, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (lab_app / "__pycache__").mkdir()
    (lab_app / "__pycache__" / "tasks.cpython-311.pyc").write_bytes(b"\x00")
    (lab_app / "data" / "__pycache__").mkdir()
    (lab_app / "data" / "__pycache__" / "x.cpython-311.pyc").write_bytes(b"\x00")
    (lab_app / "data" / "追加 の 表").mkdir()
    (lab_app / "data" / "追加 の 表" / "extra.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    destination = lab_app.parent / "lab app.zip"

    names = lc.build_archive(lab_app, destination)

    assert "data/追加 の 表/extra.csv" in names
    assert not any("__pycache__" in name or name.endswith(".pyc") for name in names)
    assert set(_zip_names(destination)) == set(names)


def test_archive_without_a_copied_file_stops_the_step(tmp_path):
    lab_app = tmp_path / "lab-app"
    lab_app.mkdir()
    (lab_app / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")

    with pytest.raises(lc.StepFailed) as raised:
        lc.build_archive(lab_app, tmp_path / "x.zip")

    assert "lab_kernel.py" in raised.value.lines[0]


# --- 6. 残存確認 -----------------------------------------------------------------

_ENVIRONMENT = "lab-" + "0a1b" + "2c3d"
_OTHER_SUFFIX_ENVIRONMENT = "lab-" + "9e8d" + "7c6b"
_LONGER_PREFIX_ENVIRONMENT = "lab-b-" + "0a1b" + "2c3d"
_IMAGE_NAME = _ENVIRONMENT + lc.IMAGE_NAME_SUFFIX


def _image_arn(region: str, name: str) -> str:
    return "arn:aws:lambda:" + region + ":" + _ACCOUNT + ":microvm-image:" + name


_IMAGE_ARN = _image_arn(_REGION, _IMAGE_NAME)
_VIEW = lc.EnvironmentView(_ENVIRONMENT, _IMAGE_NAME, _IMAGE_ARN)


class ListingRunner:
    """一覧のコマンドだけに答える偽物。(サービス, 操作, リージョン) ごとに項目を持つ。

    ロググループの接頭辞はサーバー側の絞り込みとして真似る。イメージ名の絞り込みは部分一致として
    広めに返し、スクリプトが名前の一致を自分でも確かめていることを見る。

    opt-in のリージョンの有効化の状態（`aws account get-region-opt-status`）は `opt_status` から
    `--region-name` の値で引き、既定は ENABLED。値は API の文字列か、そのままの答えのタプル。
    """

    _KEYS = {
        ("lambda", "list-functions"): "Functions",
        ("apigatewayv2", "get-apis"): "Items",
        ("dynamodb", "list-tables"): "TableNames",
        ("scheduler", "list-schedules"): "Schedules",
        ("s3api", "list-buckets"): "Buckets",
        ("iam", "list-roles"): "Roles",
        ("logs", "describe-log-groups"): "logGroups",
        ("lambda-microvms", "list-microvm-images"): "items",
        ("lambda-microvms", "list-microvms"): "items",
    }

    def __init__(self) -> None:
        self.items: dict[tuple, list] = {}
        self.pages: dict[tuple, int] = {}
        self.calls: list[list[str]] = []
        self.fail: tuple | None = None
        self.opt_status: dict = {}

    def add(self, service, operation, region, *items):
        self.items.setdefault((service, operation, region), []).extend(items)

    def __call__(self, argv):
        self.calls.append(argv)
        if argv[1:3] == ["account", "get-region-opt-status"]:
            name = argv[argv.index("--region-name") + 1]
            answer = self.opt_status.get(name, "ENABLED")
            if isinstance(answer, tuple):
                return answer
            return 0, json.dumps({"RegionName": name, "RegionOptStatus": answer}), ""
        region = argv[argv.index("--region") + 1]
        key = (argv[1], argv[2], region)
        if self.fail == key[:2]:
            return 254, "", "An error occurred (AccessDeniedException) for " + _ROLE_ARN
        items = list(self.items.get(key, []))
        if "--log-group-name-prefix" in argv:
            prefix = argv[argv.index("--log-group-name-prefix") + 1]
            items = [item for item in items if item["logGroupName"].startswith(prefix)]
        if "--name-filter" in argv:
            wanted = argv[argv.index("--name-filter") + 1]
            items = [item for item in items if wanted in item["name"] or item["name"] in wanted]
        field = self._KEYS[(argv[1], argv[2])]
        pages = self.pages.get(key[:2], 1)
        documents = [json.dumps({field: items[index::pages]}) for index in range(pages)]
        return 0, "\n".join(documents), ""


def _leftover_context(tmp_path, runner):
    paths = _workspace(tmp_path)
    ctx = _context(paths, runner, command="teardown")
    ctx.region, ctx.name_prefix = _REGION, "lab"
    ctx.at(6, "check leftovers", "leftovers-checked")
    return ctx


def _named_items(environment):
    """1 つの環境が残しうる名前付きの項目を、各一覧の形で作る。"""
    return {
        ("lambda", "list-functions", _REGION): [{"FunctionName": environment + "-orchestrator"}],
        ("apigatewayv2", "get-apis", _REGION): [{"Name": environment + "-api"}],
        ("dynamodb", "list-tables", _REGION): [environment + "-codes"],
        ("scheduler", "list-schedules", _REGION): [{"Name": environment + "-reaper-schedule"}],
        ("s3api", "list-buckets", _REGION): [{"Name": environment + "-artifact"}],
        ("iam", "list-roles", _REGION): [{"RoleName": environment + "-build"}],
        ("logs", "describe-log-groups", _REGION): [
            {"logGroupName": "/aws/lambda/" + environment + "-reaper"},
            {"logGroupName": "/aws/lambda-microvms/" + environment + lc.IMAGE_NAME_SUFFIX},
        ],
    }


def _fill(runner, items_by_key):
    for (service, operation, region), items in items_by_key.items():
        runner.add(service, operation, region, *items)


def test_clean_account_counts_every_item_and_reports_zero(tmp_path, capsys):
    runner = ListingRunner()
    ctx = _leftover_context(tmp_path, runner)

    result = lc.count_leftovers(ctx, _VIEW)
    clean = lc.report_leftovers(ctx, result)
    rows = result.rows

    captured = capsys.readouterr()
    assert clean is True
    assert len(rows) == _LEFTOVER_ROWS and all(row.count == 0 for row in rows)
    assert result.skipped_regions == [] and result.undetermined_regions == []
    # 一覧を引く回数は項目の数より 1 回多い。ビルドのロググループは名前の形が 2 通りあり、両方を引く。
    # それに、数える前に opt-in のリージョンの有効化の状態を 1 回ずつ尋ねる
    assert len(runner.calls) == _LEFTOVER_ROWS + 1 + len(lc.SUPPORTED_REGION_LIST.opt_in_regions)
    assert captured.out == "leftovers=0\n"
    for region in lc.SUPPORTED_REGION_LIST.regions:
        assert region in captured.err
    assert {row.region for row in rows if row.kind in ("s3", "iam")} == {lc.GLOBAL_REGION}


def test_other_environments_in_the_same_account_are_not_counted(tmp_path, capsys):
    runner = ListingRunner()
    _fill(runner, _named_items(_OTHER_SUFFIX_ENVIRONMENT))
    _fill(runner, _named_items(_LONGER_PREFIX_ENVIRONMENT))
    for region in lc.SUPPORTED_REGION_LIST.regions:
        other_image = _OTHER_SUFFIX_ENVIRONMENT + lc.IMAGE_NAME_SUFFIX
        runner.add("lambda-microvms", "list-microvm-images", region,
                   {"name": other_image, "state": "CREATED", "imageArn": _image_arn(region, other_image)})
        runner.add("lambda-microvms", "list-microvms", region,
                   {"imageArn": _image_arn(region, other_image), "state": "RUNNING"})
    ctx = _leftover_context(tmp_path, runner)

    result = lc.count_leftovers(ctx, _VIEW)

    assert all(row.count == 0 for row in result.rows), [row for row in result.rows if row.count]
    assert lc.report_leftovers(ctx, result) is True
    assert capsys.readouterr().out == "leftovers=0\n"


_ONE_LEFTOVER = [
    ("lambda", ("lambda", "list-functions"), {"FunctionName": _ENVIRONMENT + "-reaper"}, "region"),
    ("apigw", ("apigatewayv2", "get-apis"), {"Name": _ENVIRONMENT + "-api"}, "region"),
    ("dynamodb", ("dynamodb", "list-tables"), _ENVIRONMENT + "-progress", "region"),
    ("scheduler", ("scheduler", "list-schedules"), {"Name": _ENVIRONMENT + "-reaper-schedule"}, "region"),
    ("s3", ("s3api", "list-buckets"), {"Name": _ENVIRONMENT + "-artifact"}, "global"),
    ("iam", ("iam", "list-roles"), {"RoleName": _ENVIRONMENT + "-microvm-exec"}, "global"),
    ("loggroup", ("logs", "describe-log-groups"), {"logGroupName": "/aws/lambda/" + _ENVIRONMENT + "-authorizer"}, "region"),
    ("loggroup-image", ("logs", "describe-log-groups"), {"logGroupName": "/aws/lambda-microvms/" + _IMAGE_NAME}, "region"),
    # ビルドのロググループのもう 1 つの名前の形（どちらが正しいかを実機で確かめていない）
    ("loggroup-image", ("logs", "describe-log-groups"), {"logGroupName": "/aws/lambda/microvms/" + _IMAGE_NAME}, "region"),
    ("image", ("lambda-microvms", "list-microvm-images"), {"name": _IMAGE_NAME, "state": "CREATED", "imageArn": _IMAGE_ARN}, "other"),
    ("microvm", ("lambda-microvms", "list-microvms"), {"imageArn": _IMAGE_ARN, "state": "SUSPENDED", "microvmId": "m-1"}, "other"),
]


@pytest.mark.parametrize(
    "kind, command, item, where",
    _ONE_LEFTOVER,
    ids=[f"{row[0]}-{index}" for index, row in enumerate(_ONE_LEFTOVER)],
)
def test_one_item_of_this_environment_is_one_leftover_line(tmp_path, capsys, kind, command, item, where):
    runner = ListingRunner()
    region = _OTHER_REGION if where == "other" else _REGION
    runner.add(*command, region, item)
    ctx = _leftover_context(tmp_path, runner)

    result = lc.count_leftovers(ctx, _VIEW)
    clean = lc.report_leftovers(ctx, result)

    captured = capsys.readouterr()
    shown_region = lc.GLOBAL_REGION if where == "global" else region
    assert clean is False
    assert captured.out == f"leftover\t{shown_region}\t{kind}\t1\n"
    for value in (_ENVIRONMENT, _ACCOUNT, _IMAGE_ARN, "m-1"):
        assert value not in captured.out and value not in captured.err


def test_deleted_images_and_terminated_microvms_are_not_counted(tmp_path):
    runner = ListingRunner()
    runner.add("lambda-microvms", "list-microvm-images", _REGION, {"name": _IMAGE_NAME, "state": "DELETED", "imageArn": _IMAGE_ARN})
    runner.add("lambda-microvms", "list-microvms", _REGION, {"imageArn": _IMAGE_ARN, "state": "TERMINATED"})
    runner.add("lambda-microvms", "list-microvm-images", _REGION, {"name": _IMAGE_NAME + "-old", "state": "CREATED", "imageArn": "x"})

    rows = lc.count_leftovers(_leftover_context(tmp_path, runner), _VIEW).rows

    assert all(row.count == 0 for row in rows)


def test_counts_are_summed_over_pages(tmp_path):
    runner = ListingRunner()
    runner.add("lambda", "list-functions", _REGION,
               {"FunctionName": _ENVIRONMENT + "-orchestrator"}, {"FunctionName": _ENVIRONMENT + "-reaper"},
               {"FunctionName": _ENVIRONMENT + "-authorizer"})
    runner.add("lambda-microvms", "list-microvms", _REGION,
               *[{"imageArn": _IMAGE_ARN, "state": "RUNNING"} for _ in range(3)])
    runner.pages = {("lambda", "list-functions"): 3, ("lambda-microvms", "list-microvms"): 2}

    result = lc.count_leftovers(_leftover_context(tmp_path, runner), _VIEW)
    rows = {(row.region, row.kind): row.count for row in result.rows}

    assert rows[(_REGION, "lambda")] == 3
    assert rows[(_REGION, "microvm")] == 3


def test_without_an_environment_name_everything_is_zero_without_calls(tmp_path):
    runner = ListingRunner()
    rows = lc.count_leftovers(_leftover_context(tmp_path, runner), lc.EnvironmentView(None, None, None)).rows
    assert len(rows) == _LEFTOVER_ROWS and all(row.count == 0 for row in rows)
    # 数えるものが無いので、opt-in のリージョンの有効化の状態も尋ねない
    assert runner.calls == []


def test_without_an_image_arn_microvms_are_not_listed(tmp_path):
    runner = ListingRunner()
    view = lc.EnvironmentView(_ENVIRONMENT, _IMAGE_NAME, None)
    lc.count_leftovers(_leftover_context(tmp_path, runner), view)
    assert not any(argv[2] == "list-microvms" for argv in runner.calls)
    # 制御プレーンの 6 項目とビルドのロググループのもう 1 回、global の 2 項目、対応リージョンごとのイメージ、
    # opt-in のリージョンの有効化の状態の問い合わせ
    listing = lc.SUPPORTED_REGION_LIST
    assert len(runner.calls) == 9 + len(listing.regions) + len(listing.opt_in_regions)


def test_a_listing_that_fails_is_not_read_as_zero(tmp_path, capsys):
    runner = ListingRunner()
    runner.fail = ("iam", "list-roles")

    with pytest.raises(lc.StepFailed) as raised:
        lc.count_leftovers(_leftover_context(tmp_path, runner), _VIEW)

    assert raised.value.exit_code == lc.EXIT_STOPPED
    assert "aws iam list-roles が終了コード 254" in raised.value.lines[0]
    assert _ROLE_ARN not in " ".join(raised.value.lines)


def test_a_listing_that_is_not_json_stops_the_step(tmp_path):
    ctx = _leftover_context(tmp_path, lambda argv: (0, "<html>", ""))
    with pytest.raises(lc.StepFailed) as raised:
        lc.count_leftovers(ctx, _VIEW)
    assert "JSON として読めない" in raised.value.lines[0]


def test_parse_json_documents_reads_one_or_many():
    assert lc.parse_json_documents('{"a": 1}') == [{"a": 1}]
    assert lc.parse_json_documents('{"a": 1}\n{"a": 2}\n') == [{"a": 1}, {"a": 2}]
    assert lc.parse_json_documents("  ") == []
    with pytest.raises(ValueError):
        lc.parse_json_documents("{oops")
