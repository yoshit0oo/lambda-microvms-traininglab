"""片付けのスクリプト（`scripts/teardown.py`）と、3 本のスクリプトの自分の検査の単体テスト。

確かめるのは 4 つの筋道のうちの片付けと、出力・ソースの約束。

1. 通しで 6 段が順に呼ばれ、標準出力が `leftovers=0` だけになる
2. どの段で止めても再実行が印のある段を飛ばして終わりまで進む。立ち上げのどの段で止まった環境も
   残存確認まで片付けられる
3. 記録の無いマシン: state があれば最初から進み、無いものは済んだとみなす。state も記録も無ければ
   何も呼ばずに 2。講師向け API の 401・403 は 2、500 はやり直しの後に 1
4. 残存が 1 件あれば 1 で印を付けない。`--check-only` は何も変えない。`--instructor-code` の値は
   どの出力にもログにも出ない
5. 3 本のスクリプトに秘匿値の検査を掛けて 0 件。`--profile` を持たず、リージョンの直書きは
   対応リージョンの一覧の定数だけ

AWS・Terraform・ネットワークには一切出ない。`FakeAccount` が呼び出し口の子プロセスの起動と
HTTP の送信を差し替え、アカウントの中身を手元の辞書で持つ。

仕込み値は部品をつないで実行時に作る（このファイルも公開物に入り、秘匿値の検査を掛けられるため）。
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import shutil
import sys
import urllib.parse
from pathlib import Path

import pytest

# `<repo>/tests/unit/test_teardown.py` → parents[2] が `lambda-microvms-traininglab/`
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _REPO_ROOT / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import lab_common as lc  # noqa: E402


def _load(alias: str, name: str):
    spec = importlib.util.spec_from_file_location(alias, _SCRIPTS / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


TEARDOWN = _load("teardown_under_test", "teardown.py")

# --- 仕込み値（部品をつないで作る） ------------------------------------------------
_ACCOUNT = "7392" + "0418" + "5563"
def _supported(region: str) -> str:
    """対応リージョンの一覧にあるものを名前で選ぶ（位置で引くと、一覧の長さや並びが変わったときに別のものを指す）。"""
    assert region in lc.SUPPORTED_REGION_LIST.regions, f"{region} が対応リージョンの一覧に無い"
    return region


_REGION = _supported("eu-west-1")
_SUFFIX = "4d5e" + "6f70"
_PREFIX = "lab"
_ENVIRONMENT = _PREFIX + "-" + _SUFFIX
_OTHER_ENVIRONMENT = _PREFIX + "-b-" + _SUFFIX
_IMAGE_NAME = _ENVIRONMENT + lc.IMAGE_NAME_SUFFIX
_IMAGE_ARN = "arn:aws:lambda:" + _REGION + ":" + _ACCOUNT + ":microvm-image:" + _IMAGE_NAME
_API = "https://" + "z5x1c7" + "v3bn" + ".execute-api." + _REGION + ".amazonaws.com"
_FIRST_CODE = "inst" + "-" + "b38" + "e5f"
_HAND_CODE = "inst" + "-" + "6a1" + "9d4"
_TRAINEE_CODE = "lab" + "-" + "2e7" + "c8a"
_TOKEN = "UHJveHkt" + "dG9rZW4t" + "Zm9yLXRlc3Q"
_PLANTED = (_ACCOUNT, _IMAGE_ARN, _FIRST_CODE, _HAND_CODE, _TRAINEE_CODE, _TOKEN)
_NOISY_STDOUT = f"arn {_IMAGE_ARN}\naccount {_ACCOUNT}\n"
_NOISY_STDERR = f"X-aws-proxy-auth: {_TOKEN}\ncode {_TRAINEE_CODE}\n"


class Fault:
    def __init__(self, match, mode, times) -> None:
        self.match, self.mode, self.remaining = match, mode, times


class FakeAccount:
    """片付けが触る AWS のアカウントの代わり。子プロセスと講師向け API の両方に答える。

    `applied` が真なら Terraform の state に名前の付いたものが立っている。destroy は名前の付いた
    ものを消すが、イメージのビルドのロググループ（Terraform の外）は消さない。
    """

    def __init__(self, environment: str = _ENVIRONMENT, *, region: str = _REGION) -> None:
        self.environment = environment
        self.region = region
        self.applied = False
        self.partial = False
        self.suffix: str | None = None
        self.named: dict[str, list] = {}
        self.bucket_objects = 0
        self.images: dict[str, dict] = {}
        self.microvms: list[dict] = []
        self.labs: dict[str, int] = {}
        self.rows: dict[str, str] = {}
        self.calls: list[list[str]] = []
        self.http_calls: list[tuple[str, str, dict]] = []
        self.http_script: list = []
        self.faults: list[Fault] = []
        self.destroys = 0
        self.deleted_log_groups: list[str] = []
        # opt-in のリージョンの有効化の状態。`--region-name` の値で引き、無ければ ENABLED。
        # 値は API の文字列か、(終了コード, 標準出力, 標準エラー) のそのままの答え
        self.opt_status: dict = {}

    # --- 立っている状態を作る ---
    def stand_up(self, *, image_state=None, labs=0, partial=False):
        """立ち上げがどこまで進んだかに合わせて、アカウントの中身を作る。"""
        env = self.environment
        self.applied, self.partial, self.suffix = True, partial, env.rsplit("-", 1)[1]
        self.named = {
            "Functions": [{"FunctionName": f"{env}-{name}"} for name in ("orchestrator", "authorizer", "reaper")],
            "Items": [{"Name": f"{env}-api"}],
            "TableNames": [f"{env}-{name}" for name in ("labs", "codes", "progress")],
            "Schedules": [{"Name": f"{env}-reaper-schedule"}],
            "Buckets": [{"Name": f"{env}-artifact"}],
            "Roles": [{"RoleName": f"{env}-{name}"} for name in ("build", "orchestrator", "reaper")],
            "logGroups": [{"logGroupName": f"/aws/lambda/{env}-{name}"} for name in ("orchestrator", "reaper")],
        }
        if image_state:
            self.images[self._image_arn()] = {"name": env + lc.IMAGE_NAME_SUFFIX, "state": image_state}
        for index in range(labs):
            self.microvms.append({"imageArn": self._image_arn(), "state": "RUNNING", "microvmId": f"m-{index}"})
            self.labs[f"lab-id-{index}"] = len(self.microvms) - 1
            self.rows[_TRAINEE_CODE[:-1] + str(index)] = "trainee"
        return self

    def _image_arn(self):
        return "arn:aws:lambda:" + self.region + ":" + _ACCOUNT + ":microvm-image:" + self.environment + lc.IMAGE_NAME_SUFFIX

    def outputs(self):
        env = self.environment
        return {
            "artifact_bucket": f"{env}-artifact",
            "codes_table_name": f"{env}-codes",
            "api_endpoint": _API,
            "image_name": env + lc.IMAGE_NAME_SUFFIX,
            "region": self.region,
            "build_role_arn": "arn:aws:iam::" + _ACCOUNT + ":role/" + env + "-build",
        }

    # --- 失敗の仕込み ---
    def fail(self, match, mode="error", times=1):
        self.faults.append(Fault(match, mode, times))

    def __call__(self, argv):
        self.calls.append(argv)
        words = [word for word in argv if not word.startswith("-chdir=")]
        for fault in self.faults:
            if fault.remaining and fault.match(words):
                fault.remaining -= 1
                if fault.mode == "interrupt":
                    raise KeyboardInterrupt
                if fault.mode == "crash":
                    raise RuntimeError("unexpected " + _IMAGE_ARN)
                return 1, _NOISY_STDOUT, _NOISY_STDERR
        if words[0] == "terraform":
            return self._terraform(words)
        if words[1] == "--version":
            return 0, "aws-cli/2.35.10 Python/3.13.1 Linux/6.8 exe/x86_64\n", ""
        handler = getattr(self, "_" + words[1].replace("-", "_") + "_" + words[2].replace("-", "_"), None)
        assert handler is not None, f"想定していない呼び出し: {words[:3]}"
        return handler(words)

    # --- Terraform ---
    def _terraform(self, words):
        command = words[1]
        if command == "version":
            return 0, json.dumps({"terraform_version": "1.15.7"}), ""
        if command == "init":
            return 0, "initialized\n", ""
        if command == "show":
            resources = []
            if self.suffix:
                resources.append({"type": "random_id", "name": "suffix", "values": {"hex": self.suffix}})
            if self.applied:
                resources.append({"type": "aws_s3_bucket", "name": "artifact", "values": {}})
            return 0, json.dumps({"format_version": "1.0", "values": {"root_module": {"resources": resources}}}), ""
        if command == "output":
            ready = self.applied and not self.partial
            outputs = {name: {"value": value} for name, value in self.outputs().items()} if ready else {}
            return 0, json.dumps(outputs), ""
        if command == "destroy":
            self.destroys += 1
            self.applied, self.partial, self.suffix = False, False, None
            if self.bucket_objects:
                return 1, "", "Error: BucketNotEmpty"
            self.named = {key: [] for key in self.named}
            return 0, "Destroy complete! " + _ACCOUNT + "\n", ""
        raise AssertionError(f"想定していない terraform の呼び出し: {words}")

    # --- AWS CLI ---
    def _sts_get_caller_identity(self, words):
        return 0, json.dumps({"Account": _ACCOUNT}), ""

    def _account_get_region_opt_status(self, words):
        name = _value_after(words, "--region-name")
        answer = self.opt_status.get(name, "ENABLED")
        if isinstance(answer, tuple):
            return answer
        return 0, json.dumps({"RegionName": name, "RegionOptStatus": answer}), ""

    def _dynamodb_delete_item(self, words):
        if not self.applied:
            return 254, "", "An error occurred (ResourceNotFoundException) when calling the DeleteItem operation"
        self.rows.pop(json.loads(_value_after(words, "--key"))["code"]["S"], None)
        return 0, "", ""

    def _lambda_microvms_get_microvm_image(self, words):
        image = self.images.get(_value_after(words, "--image-identifier"))
        if image is None:
            return 254, "", "An error occurred (ResourceNotFoundException) when calling the GetMicrovmImage operation"
        state = image["state"]
        if state == "DELETING":
            del self.images[_value_after(words, "--image-identifier")]
        return 0, json.dumps({"state": state}), ""

    def _lambda_microvms_delete_microvm_image(self, words):
        image = self.images.get(_value_after(words, "--image-identifier"))
        if image is None:
            return 254, "", "An error occurred (ResourceNotFoundException) when calling the DeleteMicrovmImage operation"
        image["state"] = image.get("delete_to", "DELETING")
        return 0, json.dumps({"state": "DELETING"}), ""

    def _lambda_microvms_list_microvm_images(self, words):
        wanted = _value_after(words, "--name-filter")
        region = _value_after(words, "--region")
        items = [
            {"name": image["name"], "state": image["state"], "imageArn": arn}
            for arn, image in self.images.items()
            if wanted in image["name"] and f":{region}:" in arn
        ]
        return 0, json.dumps({"items": items}), ""

    def _lambda_microvms_list_microvms(self, words):
        region = _value_after(words, "--region")
        items = [vm for vm in self.microvms if f":{region}:" in vm["imageArn"]]
        return 0, json.dumps({"items": items}), ""

    def _s3_rm(self, words):
        if not self.applied:
            return 1, "", "An error occurred (NoSuchBucket) when calling the ListObjectsV2 operation"
        self.bucket_objects = 0
        return 0, "delete: s3://bucket/lab-app.zip\n", ""

    def _listing(self, key, words):
        items = list(self.named.get(key, []))
        prefix = _value_after(words, "--log-group-name-prefix")
        if prefix:
            items = [item for item in items if item["logGroupName"].startswith(prefix)]
        return 0, json.dumps({key: items}), ""

    def _lambda_list_functions(self, words):
        return self._listing("Functions", words)

    def _apigatewayv2_get_apis(self, words):
        return self._listing("Items", words)

    def _dynamodb_list_tables(self, words):
        return self._listing("TableNames", words)

    def _scheduler_list_schedules(self, words):
        return self._listing("Schedules", words)

    def _s3api_list_buckets(self, words):
        return self._listing("Buckets", words)

    def _iam_list_roles(self, words):
        return self._listing("Roles", words)

    def _logs_describe_log_groups(self, words):
        return self._listing("logGroups", words)

    def _logs_delete_log_group(self, words):
        name = _value_after(words, "--log-group-name")
        self.deleted_log_groups.append(name)
        groups = self.named.get("logGroups", [])
        kept = [group for group in groups if group["logGroupName"] != name]
        if len(kept) == len(groups):
            return 254, "", "An error occurred (ResourceNotFoundException) when calling the DeleteLogGroup operation"
        self.named["logGroups"] = kept
        return 0, "", ""

    # --- 講師向け API ---
    def http(self, method, url, headers, timeout):
        self.http_calls.append((method, url, dict(headers)))
        if self.http_script:
            outcome = self.http_script.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            if outcome is not None:
                return outcome, b"{}"
        code = headers.get("X-Lab-Code")
        if not code:
            return 401, b""
        if self.rows.get(code) != "instructor" or not self.applied:
            return 403, b""
        path = urllib.parse.urlsplit(url).path
        if method == "GET" and path == "/labs":
            body = {"role": "instructor", "labs": [{"labId": lab_id, "accessCode": _TRAINEE_CODE} for lab_id in self.labs]}
            return 200, json.dumps(body).encode()
        if method == "DELETE" and path.startswith("/labs/"):
            lab_id = urllib.parse.unquote(path.removeprefix("/labs/"))
            if lab_id not in self.labs:
                return 404, b""
            self.microvms[self.labs.pop(lab_id)]["state"] = "TERMINATED"
            return 204, b""
        return 404, b""

    def mutating_calls(self):
        """AWS の上のものを変える呼び出し（子プロセスと HTTP の DELETE）。"""
        changes = [argv for argv in self.calls if _is_mutating(argv)]
        return changes + [call for call in self.http_calls if call[0] == "DELETE"]


def _value_after(words, flag):
    return words[words.index(flag) + 1] if flag in words else None


def _is_mutating(argv) -> bool:
    if argv[0] == "terraform":
        return "apply" in argv or "destroy" in argv
    if len(argv) > 2:
        if argv[1] == "s3":
            return argv[2] in ("cp", "rm")
        return argv[2].split("-")[0] in ("create", "delete", "put", "update", "terminate")
    return False


class FakeClock:
    def __init__(self) -> None:
        self.t = 1_950_000_000.0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


@pytest.fixture(autouse=True)
def _no_region_env(monkeypatch):
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)


class World:
    def __init__(self, tmp_path) -> None:
        root = tmp_path / "repo"
        (root / "verify").mkdir(parents=True)
        shutil.copy2(_REPO_ROOT / "verify" / "main.tf", root / "verify" / "main.tf")
        (root / "verify" / "terraform.tfvars").write_text(
            f'region = "{_REGION}"\nname_prefix = "{_PREFIX}"\n', encoding="utf-8"
        )
        self.paths = lc.Paths(root)
        self.account = FakeAccount()
        self.clock = FakeClock()
        self.reads = 0

    def caller(self, answer=None):
        def read_line():
            self.reads += 1
            return answer

        return lc.Caller(
            self.paths.log_dir,
            runner=self.account,
            http_send=self.account.http,
            clock=self.clock.now,
            sleeper=self.clock.sleep,
            read_line=read_line,
            say=lambda text: None,
            is_posix=os.name == "posix",
        )

    def run(self, capsys, *argv, answer=None):
        code = TEARDOWN.main(list(argv), caller=self.caller(answer), paths=self.paths)
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    def write_record(self, record: lc.Progress):
        self.paths.progress.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    def record(self):
        return json.loads(self.paths.progress.read_text(encoding="utf-8"))

    def logs(self):
        if not self.paths.log_dir.exists():
            return ""
        return "".join(path.read_text(encoding="utf-8") for path in sorted(self.paths.log_dir.glob("*.log")))


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def _finished_bootstrap_record(account: FakeAccount, *, code=_FIRST_CODE) -> lc.Progress:
    """立ち上げが最後まで進んだ環境と、その記録。"""
    record = lc.Progress.new(_PREFIX, _REGION)
    for step in lc.BOOTSTRAP_STEPS:
        record.mark(lc.BOOTSTRAP, step)
    record.set("environmentName", account.environment)
    record.set("outputs", lc.recorded_outputs(account.outputs()))
    record.set("imageArn", account._image_arn())
    record.set("firstInstructorCode", code)
    account.rows[code] = "instructor"
    return record


def _ready(world, *, labs=1):
    world.account.stand_up(image_state="CREATED", labs=labs)
    world.account.bucket_objects = 1
    world.write_record(_finished_bootstrap_record(world.account))


def _steps_started(err):
    return [line for line in err.splitlines() if line.startswith("step ")]


def _assert_nothing_planted(*outputs):
    for output in outputs:
        for value in _PLANTED:
            assert value not in output, value


def _assert_account_is_clean(account: FakeAccount):
    assert not account.applied and account.destroys >= 1
    assert all(not items for items in account.named.values())
    assert not account.images
    assert all(vm["state"] == "TERMINATED" for vm in account.microvms)
    assert not account.labs


# --- 1. 通し ---------------------------------------------------------------------


def test_full_teardown_runs_six_steps_and_reports_zero(world, capsys):
    _ready(world)

    code, out, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_OK
    assert out == "leftovers=0\n"
    assert _steps_started(err) == [f"step {n}/6: {step.label}" for n, step in enumerate(TEARDOWN.STEPS, start=1)]
    assert world.record()["teardownSteps"] == list(lc.TEARDOWN_STEPS)
    _assert_account_is_clean(world.account)
    assert _FIRST_CODE not in world.account.rows
    assert world.account.bucket_objects == 0
    # 講師向け API は記録の講師コードで呼び、全ラボを消した後にもう一度一覧を取る
    methods = [call[0] for call in world.account.http_calls]
    assert methods == ["GET", "DELETE", "GET"]
    assert all(call[2]["X-Lab-Code"] == _FIRST_CODE for call in world.account.http_calls)
    assert not world.paths.lock.exists()
    _assert_nothing_planted(out, err)


def test_record_is_kept_after_a_successful_teardown(world, capsys):
    _ready(world)
    world.run(capsys, "--yes")
    record = world.record()
    assert record["environmentName"] == _ENVIRONMENT and record["imageArn"] == _IMAGE_ARN


def test_every_aws_call_names_the_region_and_no_profile(world, capsys):
    _ready(world)
    world.run(capsys, "--yes")
    for argv in world.account.calls:
        assert "--profile" not in argv
        if argv[0] == "aws" and argv[1] != "--version":
            assert "--region" in argv


# --- 2. 段ごとの失敗と再実行 ---------------------------------------------------------


def _is(*prefix):
    return lambda words: words[: len(prefix)] == list(prefix)


_STEP_FAULTS = [
    (1, "http", None),
    (2, "cli", _is("aws", "dynamodb", "delete-item")),
    (3, "cli", _is("aws", "lambda-microvms", "delete-microvm-image")),
    (4, "cli", _is("aws", "s3", "rm")),
    (5, "cli", _is("terraform", "destroy")),
    (6, "cli", _is("aws", "iam", "list-roles")),
]


@pytest.mark.parametrize("number, kind, match", _STEP_FAULTS, ids=[f"step-{n}" for n, *_ in _STEP_FAULTS])
def test_rerun_after_a_failed_step_skips_the_marked_steps(world, capsys, number, kind, match):
    _ready(world)
    if kind == "http":
        world.account.http_script = [500, 500, 500]
    else:
        world.account.fail(match)
    label = TEARDOWN.STEPS[number - 1].label

    first_code, first_out, first_err = world.run(capsys, "--yes")
    second_code, second_out, second_err = world.run(capsys, "--yes")

    assert first_code == lc.EXIT_STOPPED
    assert f"stopped at step {number}/6: {label}" in first_err
    assert "leftovers=0" not in first_out
    _assert_nothing_planted(first_out, first_err)
    assert second_code == lc.EXIT_OK and second_out == "leftovers=0\n"
    skipped = [line for line in _steps_started(second_err) if line.endswith("（済み・飛ばす）")]
    assert len(skipped) == number - 1
    _assert_account_is_clean(world.account)


def _record_after_bootstrap_stopped_at(account: FakeAccount, number: int) -> lc.Progress:
    """立ち上げが number 段目で止まったときの記録と、そのときのアカウントの中身を作る。"""
    record = lc.Progress.new(_PREFIX, _REGION)
    if number == 1:
        account.stand_up(partial=True)
        return record
    image_state = {3: None, 4: "CREATING", 5: "CREATED"}.get(number, "CREATED") if number >= 4 else None
    account.stand_up(image_state=image_state, labs=1 if number == 7 else 0)
    account.bucket_objects = 1 if number >= 3 else 0
    for step in lc.BOOTSTRAP_STEPS[: number - 1]:
        record.mark(lc.BOOTSTRAP, step)
    record.set("environmentName", account.environment)
    record.set("outputs", lc.recorded_outputs(account.outputs()))
    if number >= 4:
        record.set("imageArn", account._image_arn())
    if number >= 6:
        # 6 段目で止まった: 記録にはコードを書いたが、codes 表に書く前に止まった
        record.set("firstInstructorCode", _FIRST_CODE)
    if number == 7:
        account.rows[_FIRST_CODE] = "instructor"
    return record


@pytest.mark.parametrize("number", range(1, 8), ids=[f"bootstrap-stopped-at-{n}" for n in range(1, 8)])
def test_teardown_finishes_from_a_bootstrap_stopped_at_any_step(world, capsys, number):
    world.write_record(_record_after_bootstrap_stopped_at(world.account, number))

    code, out, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_OK, err
    assert out == "leftovers=0\n"
    assert world.record()["teardownSteps"] == list(lc.TEARDOWN_STEPS)
    _assert_account_is_clean(world.account)
    if number < 6:
        assert world.account.http_calls == []
        assert "対象なし" in err


def test_bootstrap_stopped_at_first_apply_finds_the_name_from_the_state(world, capsys):
    world.write_record(_record_after_bootstrap_stopped_at(world.account, 1))

    world.run(capsys, "--yes")

    assert world.record()["environmentName"] == _ENVIRONMENT


# --- 3. 記録の無いマシン・講師向け API -----------------------------------------------------


def test_without_a_record_but_with_state_it_starts_from_the_beginning(world, capsys):
    world.account.stand_up(image_state="CREATED", labs=1)
    world.account.rows[_HAND_CODE] = "instructor"

    code, out, err = world.run(capsys, "--yes", "--instructor-code", _HAND_CODE)

    assert code == lc.EXIT_OK and out == "leftovers=0\n"
    record = world.record()
    assert record["environmentName"] == _ENVIRONMENT
    assert record["imageArn"] == _IMAGE_ARN
    assert record["outputs"]["artifact_bucket"] == _ENVIRONMENT + "-artifact"
    assert _HAND_CODE not in world.account.rows
    _assert_account_is_clean(world.account)


def test_without_a_record_things_already_gone_count_as_done(world, capsys):
    """イメージもバケットの中身も無く、ラボも 0 件。どれも済んだとみなして進む。"""
    world.account.stand_up()
    world.account.rows[_HAND_CODE] = "instructor"

    code, out, _ = world.run(capsys, "--yes", "--instructor-code", _HAND_CODE)

    assert code == lc.EXIT_OK and out == "leftovers=0\n"


def test_without_record_and_state_nothing_is_called_and_it_stops_with_2(world, capsys):
    code, out, err = world.run(capsys, "--yes", "--instructor-code", _HAND_CODE)

    assert code == lc.EXIT_PRECONDITION and out == ""
    assert "どの環境か分からない" in err
    assert world.account.mutating_calls() == []
    assert not world.paths.progress.exists()


def test_without_a_record_the_instructor_code_is_required(world, capsys):
    world.account.stand_up()

    code, _, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_PRECONDITION and "--instructor-code" in err
    assert world.account.mutating_calls() == []


@pytest.mark.parametrize("status", [401, 403])
def test_rejected_instructor_code_stops_with_2_and_guides(world, capsys, status):
    _ready(world)
    world.account.http_script = [status]

    code, out, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_PRECONDITION and out == ""
    assert "stopped at step 1/6: delete labs" in err and "継続運用" in err and "--instructor-code" in err
    assert world.account.destroys == 0
    assert "labs-deleted" not in world.record()["teardownSteps"]
    assert not world.paths.lock.exists()


def test_server_errors_are_retried_then_the_step_stops_with_1(world, capsys):
    _ready(world)
    world.account.http_script = [500, TimeoutError(), 500]

    code, _, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_STOPPED and "GET /labs が 500" in err
    assert len(world.account.http_calls) == 1 + lc.HTTP_RETRIES


def test_a_lab_that_cannot_be_deleted_stops_with_1(world, capsys):
    _ready(world)
    world.account.http_script = [None, 500, 500, 500]

    code, _, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_STOPPED and "DELETE /labs/{labId} が 500" in err


def test_given_code_is_used_before_the_recorded_one(world, capsys):
    _ready(world)
    world.account.rows.pop(_FIRST_CODE)
    world.account.rows[_HAND_CODE] = "instructor"

    code, _, _ = world.run(capsys, "--yes", "--instructor-code", _HAND_CODE)

    assert code == lc.EXIT_OK
    assert {call[2]["X-Lab-Code"] for call in world.account.http_calls} == {_HAND_CODE}


# --- 4. 残存・--check-only・値を出さない ---------------------------------------------------


def test_one_leftover_stops_with_1_and_does_not_mark(world, capsys):
    _ready(world)
    # イメージのビルドのロググループは Terraform の外で作られ、destroy の後も残る
    build_log = {"logGroupName": "/aws/lambda-microvms/" + _IMAGE_NAME}
    original_terraform = world.account._terraform

    def terraform(words):
        result = original_terraform(words)
        if words[1] == "destroy":
            world.account.named["logGroups"].append(build_log)
        return result

    world.account._terraform = terraform

    code, out, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_STOPPED
    assert out == f"leftover\t{_REGION}\tloggroup-image\t1\n"
    assert "stopped at step 6/6: check leftovers" in err and "--check-only" in err
    assert "leftovers-checked" not in world.record()["teardownSteps"]
    _assert_nothing_planted(out, err)
    assert _IMAGE_NAME not in out + err

    # 手で消した後の --check-only は 0 で、記録もロックも触らない
    world.account.named["logGroups"].remove(build_log)
    before = world.paths.progress.read_bytes()
    code, out, _ = world.run(capsys, "--check-only")
    assert code == lc.EXIT_OK and out == "leftovers=0\n"
    assert world.paths.progress.read_bytes() == before


def test_check_only_changes_nothing_and_asks_nothing(world, capsys):
    _ready(world)
    before = world.paths.progress.read_bytes()

    code, out, err = world.run(capsys, "--check-only")

    assert code == lc.EXIT_STOPPED
    assert "leftover\t" in out and "leftovers=0" not in out
    assert world.account.mutating_calls() == []
    assert world.paths.progress.read_bytes() == before
    assert world.reads == 0 and not world.paths.lock.exists()
    assert "step " not in err


def test_check_only_on_a_machine_without_a_record_uses_the_state(world, capsys):
    world.account.stand_up(image_state="CREATED")

    code, out, _ = world.run(capsys, "--check-only")

    assert code == lc.EXIT_STOPPED
    lines = out.splitlines()
    assert f"leftover\t{_REGION}\timage\t1" in lines
    assert not world.paths.progress.exists()


def test_check_only_without_record_and_state_stops_with_2(world, capsys):
    code, out, err = world.run(capsys, "--check-only")
    assert code == lc.EXIT_PRECONDITION and out == "" and "どの環境か分からない" in err


def test_record_without_any_name_counts_zero_without_listing(world, capsys):
    world.write_record(lc.Progress.new(_PREFIX, _REGION))

    code, out, _ = world.run(capsys, "--check-only")

    assert code == lc.EXIT_OK and out == "leftovers=0\n"
    # 認証の確かめ（sts）のほかに、一覧や状態を引く呼び出しが無い
    listings = [argv for argv in world.account.calls if argv[0] == "aws" and len(argv) > 2 and argv[1] != "sts"]
    assert listings == []


def test_other_environment_in_the_same_account_does_not_block_success(world, capsys):
    _ready(world)
    other = FakeAccount(_OTHER_ENVIRONMENT).stand_up(image_state="CREATED", labs=1)

    original = world.account._listing

    def listing(key, words):
        code, out, err = original(key, words)
        items = json.loads(out)[key] + list(other.named.get(key, []))
        prefix = _value_after(words, "--log-group-name-prefix")
        if prefix:
            items = [item for item in items if item["logGroupName"].startswith(prefix)]
        return code, json.dumps({key: items}), err

    world.account._listing = listing
    world.account.microvms.extend(other.microvms)

    code, out, _ = world.run(capsys, "--yes")

    assert code == lc.EXIT_OK and out == "leftovers=0\n"


def test_instructor_code_argument_never_reaches_outputs_or_logs(world, capsys):
    world.account.stand_up(image_state="CREATED", labs=1)
    world.account.rows[_HAND_CODE] = "instructor"
    world.account.fail(_is("terraform", "destroy"))

    first = world.run(capsys, "--yes", "--instructor-code", _HAND_CODE)
    second = world.run(capsys, "--yes", "--instructor-code", _HAND_CODE)

    assert first[0] == lc.EXIT_STOPPED and second[0] == lc.EXIT_OK
    for output in (*first[1:], *second[1:], world.logs()):
        assert _HAND_CODE not in output


def test_rerun_after_a_finished_teardown_only_checks_again(world, capsys):
    _ready(world)
    world.run(capsys, "--yes")
    destroys = world.account.destroys

    code, out, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_OK and out == "leftovers=0\n"
    assert "済んでいる" in err and world.account.destroys == destroys


def test_image_deletion_that_fails_stops_with_1(world, capsys):
    _ready(world)
    world.account.images[_IMAGE_ARN]["delete_to"] = "DELETE_FAILED"

    code, _, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_STOPPED and "DELETE_FAILED" in err
    assert "stopped at step 3/6: delete image" in err


def test_image_deletion_that_never_ends_gives_up_after_ten_minutes(world, capsys):
    _ready(world)
    world.account.images[_IMAGE_ARN]["delete_to"] = "CREATED"

    code, _, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_STOPPED and "10 分" in err


def _build_log(base, image_name=_IMAGE_NAME):
    return {"logGroupName": base + image_name}


@pytest.mark.parametrize("base", lc.IMAGE_BUILD_LOG_GROUP_BASES)
def test_build_log_group_in_either_form_is_deleted(world, capsys, base):
    """ビルドのロググループは destroy で消えないので、イメージの段で消す。2 通りのどちらでも消える。"""
    _ready(world)
    world.account.named["logGroups"].append(_build_log(base))

    code, out, _ = world.run(capsys, "--yes")

    assert code == lc.EXIT_OK and out == "leftovers=0\n"
    assert world.account.deleted_log_groups == [b + _IMAGE_NAME for b in lc.IMAGE_BUILD_LOG_GROUP_BASES]
    image_deleted_at = next(i for i, argv in enumerate(world.account.calls) if "delete-microvm-image" in argv)
    log_deleted_at = next(i for i, argv in enumerate(world.account.calls) if "delete-log-group" in argv)
    assert image_deleted_at < log_deleted_at


def test_missing_build_log_groups_count_as_done(world, capsys):
    _ready(world)

    code, out, _ = world.run(capsys, "--yes")

    assert code == lc.EXIT_OK and out == "leftovers=0\n"
    assert len(world.account.deleted_log_groups) == len(lc.IMAGE_BUILD_LOG_GROUP_BASES)


def test_build_log_group_that_cannot_be_deleted_stops_with_1(world, capsys):
    _ready(world)
    world.account.named["logGroups"].append(_build_log(lc.IMAGE_BUILD_LOG_GROUP_BASES[1]))
    world.account.fail(_is("aws", "logs", "delete-log-group"))

    first_code, first_out, first_err = world.run(capsys, "--yes")

    assert first_code == lc.EXIT_STOPPED and first_out == ""
    assert "stopped at step 3/6: delete image" in first_err
    assert "aws logs delete-log-group が終了コード 1" in first_err
    assert "image-deleted" not in world.record()["teardownSteps"]
    _assert_nothing_planted(first_out, first_err)
    second_code, second_out, _ = world.run(capsys, "--yes")
    assert second_code == lc.EXIT_OK and second_out == "leftovers=0\n"


def test_build_log_groups_of_another_environment_are_left_alone(world, capsys):
    _ready(world)
    other_image = _OTHER_ENVIRONMENT + lc.IMAGE_NAME_SUFFIX
    others = [_build_log(base, other_image) for base in lc.IMAGE_BUILD_LOG_GROUP_BASES]
    world.account.named["logGroups"].extend(others)
    original_terraform = world.account._terraform

    def terraform(words):
        result = original_terraform(words)
        if words[1] == "destroy":
            # 別の環境のものは destroy の後も残る（この環境の Terraform の管理外）
            world.account.named["logGroups"] = list(others)
        return result

    world.account._terraform = terraform

    code, out, _ = world.run(capsys, "--yes")

    assert code == lc.EXIT_OK and out == "leftovers=0\n"
    assert all(other_image not in name for name in world.account.deleted_log_groups)
    assert world.account.named["logGroups"] == others


@pytest.mark.parametrize("mode", ["error", "crash", "interrupt"])
def test_no_failure_shows_planted_values_or_a_traceback(world, capsys, mode):
    _ready(world)
    world.account.fail(_is("aws", "lambda-microvms", "delete-microvm-image"), mode=mode)

    code, out, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_STOPPED
    assert "Traceback" not in err
    _assert_nothing_planted(out, err)
    expected = {"error": "stopped at", "crash": "internal error at", "interrupt": "interrupted at"}[mode]
    assert f"{expected} step 3/6: delete image" in err
    assert not world.paths.lock.exists()


def test_declining_the_confirmation_changes_nothing(world, capsys):
    _ready(world)
    before = world.paths.progress.read_bytes()

    code, out, err = world.run(capsys, answer="no\n")

    assert code == lc.EXIT_STOPPED and out == ""
    assert "消したものは戻らない" in err
    assert world.account.mutating_calls() == []
    assert world.paths.progress.read_bytes() == before


def test_left_over_lock_stops_with_2(world, capsys):
    _ready(world)
    world.paths.lock.write_text("{}", encoding="utf-8")

    code, _, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_PRECONDITION and ".bootstrap-progress.lock" in err
    assert world.account.mutating_calls() == []


# --- 5. 自分の検査とソースの約束 ---------------------------------------------------------

_SOURCES = [_SCRIPTS / name for name in ("lab_common.py", "bootstrap.py", "teardown.py")]


def test_secret_scan_finds_nothing_in_the_three_scripts(tmp_path, capsys):
    scanner = _load("secret_scan_for_u3", "secret_scan.py")
    published = tmp_path / "published" / "scripts"
    published.mkdir(parents=True)
    for source in _SOURCES:
        shutil.copy2(source, published / source.name)

    code = scanner.main([str(published.parent)])
    captured = capsys.readouterr()

    assert (code, captured.out) == (0, ""), captured.out
    assert "findings: 0" in captured.err


def test_scripts_do_not_carry_a_profile():
    """profile は AWS の標準の手段に任せる。`--profile` も AWS_PROFILE への代入も持たない。"""
    for source in _SOURCES:
        text = source.read_text(encoding="utf-8")
        assert "--profile" not in text, source.name
        assert not re.search(r"AWS_PROFILE\s*[=:]", text), source.name
        tree = ast.parse(text)
        keywords = {keyword.arg for node in ast.walk(tree) if isinstance(node, ast.Call) for keyword in node.keywords}
        assert "profile_name" not in keywords, source.name


_REGION_SHAPE = re.compile(r"(?<![a-z0-9-])[a-z]{2}-[a-z]+-[0-9]+(?![a-z0-9-])")


def test_region_names_appear_only_in_the_supported_region_list():
    """リージョン名は lab_common.py の 3 行にだけ書く。一覧の regions と opt_in_regions と、有効化の状態の窓口。

    以前は regions の 1 行だけを許していた。opt-in のリージョンに印を付ける行と、有効化の状態を
    尋ねる窓口の定数を足したので、許す行を 3 つにし、opt_in_regions が regions に含まれることと
    窓口の値も確かめる。
    """
    found = []
    for source in _SOURCES:
        for number, line in enumerate(source.read_text(encoding="utf-8").splitlines(), start=1):
            if _REGION_SHAPE.search(line):
                found.append((source.name, line.strip()))
    assert len(found) == 3, found
    assert all(name == "lab_common.py" for name, _ in found), found
    lines = {line.split("=", 1)[0].strip(): line for _, line in found}
    assert set(lines) == {"regions", "opt_in_regions", "ACCOUNT_API_REGION"}, found
    listing = lc.SUPPORTED_REGION_LIST
    assert set(_REGION_SHAPE.findall(lines["regions"])) == set(listing.regions)
    assert set(_REGION_SHAPE.findall(lines["opt_in_regions"])) == set(listing.opt_in_regions)
    assert set(listing.opt_in_regions) <= set(listing.regions)
    assert _REGION_SHAPE.findall(lines["ACCOUNT_API_REGION"]) == [lc.ACCOUNT_API_REGION]
    assert lc.ACCOUNT_API_REGION == "us-east-1"
