"""立ち上げのスクリプト（`scripts/bootstrap.py`）の単体テスト。

確かめるのは 4 つの筋道のうちの 3 つ（立ち上げ・再開・最初の講師コード）。

1. 通しで 7 段が順に呼ばれ、最後に標準出力へ 2 行が出る
2. どの段で止めても、同じコマンドの再実行が印のある段を飛ばして終わりまで進み、イメージの作成の
   依頼が二重にならない。CREATE_FAILED のイメージは消してから作り直す
3. 最初の講師コードは、どこで止めても codes 表の講師の行が 1 つで、それが最後に表示した値と一致する。
   表示の後の再実行は codes 表に触らない
4. どの失敗でも、終了コードは 0 でなく、標準出力と標準エラーに仕込んだ値（account id・ARN・
   講師コード・トークン）が現れない

AWS・Terraform・ネットワークには一切出ない。`FakeCloud` が呼び出し口の子プロセスの起動を
差し替え、AWS CLI と Terraform の代わりに手元の辞書を読み書きする。時計と sleep も偽物なので、
完了待ちの 30 分を待たずに打ち切りを確かめられる。

仕込み値は部品をつないで実行時に作る（このファイルも公開物に入り、秘匿値の検査を掛けられるため）。
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import zipfile
from pathlib import Path

import pytest

# `<repo>/tests/unit/test_bootstrap.py` → parents[2] が `lambda-microvms-traininglab/`
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _REPO_ROOT / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import lab_common as lc  # noqa: E402


def _load_bootstrap():
    spec = importlib.util.spec_from_file_location("bootstrap_under_test", _SCRIPTS / "bootstrap.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BOOTSTRAP = _load_bootstrap()

# --- 仕込み値（部品をつないで作る） ------------------------------------------------
_ACCOUNT = "6083" + "1945" + "2271"
def _supported(region: str) -> str:
    """対応リージョンの一覧にあるものを名前で選ぶ（位置で引くと、一覧の長さや並びが変わったときに別のものを指す）。"""
    assert region in lc.SUPPORTED_REGION_LIST.regions, f"{region} が対応リージョンの一覧に無い"
    return region


_REGION = _supported("us-west-2")
_ENVIRONMENT = "lab-" + "5e6f" + "7a8b"
_IMAGE_NAME = _ENVIRONMENT + lc.IMAGE_NAME_SUFFIX
_IMAGE_ARN = "arn:aws:lambda:" + _REGION + ":" + _ACCOUNT + ":microvm-image:" + _IMAGE_NAME
_BUILD_ROLE_ARN = "arn:aws:iam::" + _ACCOUNT + ":role/" + _ENVIRONMENT + "-build"
_API = "https://" + "q8w2e6" + "r4ty" + ".execute-api." + _REGION + ".amazonaws.com"
_TOKEN = "U2VjcmV0" + "LXRva2Vu" + "LWZvci10ZXN0"
# 講師コードの後ろ半分（16 進 6 桁）。実行のたびに先頭から 1 つずつ使う
_CODE_HEXES = ["3c9" + "ae1", "7d0" + "b42", "e15" + "f8c", "a64" + "d07", "5b8" + "c39", "0f2" + "e6d"]
_CODES = [lc.INSTRUCTOR_CODE_PREFIX + value for value in _CODE_HEXES]
_TRAINEE_CODE = "lab" + "-" + "9c4" + "d1b"

# 子プロセスが失敗したときに出す、値を含む出力（端末に 1 つも出てはいけない）
_NOISY_STDOUT = f"arn {_IMAGE_ARN}\naccount {_ACCOUNT}\ntrainee {_TRAINEE_CODE}\n"
_NOISY_STDERR = f"X-aws-proxy-auth: {_TOKEN}\nrole {_BUILD_ROLE_ARN}\n"
_PLANTED = (_ACCOUNT, _IMAGE_ARN, _BUILD_ROLE_ARN, _TOKEN, _TRAINEE_CODE, *_CODES)


class Fault:
    def __init__(self, match, mode, times) -> None:
        self.match, self.mode, self.remaining = match, mode, times


class FakeCloud:
    """AWS CLI と Terraform の代わり。呼び出し口の子プロセスの起動を差し替える。

    イメージは get のたびにビルドが進み、`builds_after` 回目の get で結果の状態になる。
    消したイメージは、次の get で DELETING を 1 回返してから消える。
    """

    def __init__(self, *, builds_after: int = 2) -> None:
        self.builds_after = builds_after
        self.build_results: list[str] = []
        self.applies: list[str | None] = []
        self.uploads: list[tuple[str, list[str]]] = []
        self.images: dict[str, dict] = {}
        self.tokens: dict[str, str] = {}
        self.creates: list[str] = []
        self.deletes: list[str] = []
        self.rows: dict[str, str] = {}
        self.calls: list[list[str]] = []
        self.faults: list[Fault] = []
        self.applied = False

    # --- 失敗の仕込み ---
    def fail(self, match, mode="error", times=1):
        self.faults.append(Fault(match, mode, times))

    def _fault_for(self, words):
        for fault in self.faults:
            if fault.remaining and fault.match(words):
                fault.remaining -= 1
                return fault.mode
        return None

    def __call__(self, argv):
        self.calls.append(argv)
        words = [word for word in argv if not word.startswith("-chdir=")]
        mode = self._fault_for(words)
        if mode == "error":
            return 1, _NOISY_STDOUT, _NOISY_STDERR
        if mode == "interrupt":
            raise KeyboardInterrupt
        if mode == "crash":
            raise RuntimeError("unexpected " + _IMAGE_ARN + " " + _TOKEN)
        result = self._handle(words)
        if mode == "interrupt-after":
            raise KeyboardInterrupt
        return result

    # --- 答え方 ---
    def _handle(self, words):
        if words[0] == "terraform":
            return self._terraform(words)
        if words[1] == "--version":
            return 0, "aws-cli/2.35.12 Python/3.13.1 Linux/6.8 exe/x86_64\n", ""
        handler = getattr(self, "_" + words[1].replace("-", "_") + "_" + words[2].replace("-", "_"), None)
        assert handler is not None, f"想定していない呼び出し: {words[:3]}"
        return handler(words)

    def _terraform(self, words):
        command = words[1]
        if command == "version":
            return 0, json.dumps({"terraform_version": "1.15.7"}), ""
        if command == "init":
            return 0, "Terraform has been successfully initialized!\n", ""
        if command == "apply":
            image = _value_after(words, "-var")
            self.applies.append(image)
            self.applied = True
            return 0, "Apply complete! " + _ACCOUNT + "\n", ""
        if command == "output":
            return 0, json.dumps(self.outputs() if self.applied else {}), ""
        raise AssertionError(f"想定していない terraform の呼び出し: {words}")

    def outputs(self):
        values = {
            "artifact_bucket": _ENVIRONMENT + "-artifact",
            "build_role_arn": _BUILD_ROLE_ARN,
            "api_endpoint": _API,
            "codes_table_name": _ENVIRONMENT + "-codes",
            "image_name": _IMAGE_NAME,
            "name_prefix": "lab",
            "region": _REGION,
        }
        return {name: {"sensitive": False, "type": "string", "value": value} for name, value in values.items()}

    def _sts_get_caller_identity(self, words):
        return 0, json.dumps({"Account": _ACCOUNT, "Arn": _BUILD_ROLE_ARN}), ""

    def _s3_cp(self, words):
        source, destination = words[3], words[4]
        with zipfile.ZipFile(source) as archive:
            self.uploads.append((destination, archive.namelist()))
        return 0, "upload: done\n", ""

    def _lambda_microvms_list_microvm_images(self, words):
        wanted = _value_after(words, "--name-filter")
        items = [
            {"name": image["name"], "state": image["state"], "imageArn": arn}
            for arn, image in self.images.items()
            if wanted in image["name"]
        ]
        return 0, json.dumps({"items": items}), ""

    def _lambda_microvms_create_microvm_image(self, words):
        token = _value_after(words, "--client-token")
        if token in self.tokens and self.tokens[token] in self.images:
            arn = self.tokens[token]
        else:
            name = _value_after(words, "--name")
            arn = "arn:aws:lambda:" + _value_after(words, "--region") + ":" + _ACCOUNT + ":microvm-image:" + name
            result = self.build_results.pop(0) if self.build_results else "CREATED"
            self.images[arn] = {"name": name, "state": "CREATING", "polls": 0, "result": result}
            self.tokens[token] = arn
            self.creates.append(token)
        return 0, json.dumps({"imageArn": arn, "name": self.images[arn]["name"], "state": "CREATING"}), ""

    def _lambda_microvms_get_microvm_image(self, words):
        arn = _value_after(words, "--image-identifier")
        image = self.images.get(arn)
        if image is None:
            return 254, "", "An error occurred (ResourceNotFoundException) when calling the GetMicrovmImage operation"
        state = image["state"]
        if state == "CREATING":
            image["polls"] += 1
            if image["polls"] >= self.builds_after:
                image["state"] = state = image["result"]
        elif state == "DELETING":
            del self.images[arn]
        return 0, json.dumps({"imageArn": arn, "name": image["name"], "state": state}), ""

    def _lambda_microvms_delete_microvm_image(self, words):
        arn = _value_after(words, "--image-identifier")
        self.deletes.append(arn)
        if arn not in self.images:
            return 254, "", "An error occurred (ResourceNotFoundException) when calling the DeleteMicrovmImage operation"
        self.images[arn]["state"] = "DELETING"
        return 0, json.dumps({"imageIdentifier": arn, "state": "DELETING"}), ""

    def _dynamodb_put_item(self, words):
        item = json.loads(_value_after(words, "--item"))
        code = item["code"]["S"]
        assert set(item) == {"code", "role"} and item["role"] == {"S": "instructor"}
        if code in self.rows:
            return 254, "", "An error occurred (ConditionalCheckFailedException) when calling the PutItem operation"
        self.rows[code] = item["role"]["S"]
        return 0, "", ""

    def _dynamodb_delete_item(self, words):
        self.rows.pop(json.loads(_value_after(words, "--key"))["code"]["S"], None)
        return 0, "", ""

    # --- 確かめ ---
    def instructor_rows(self):
        return [code for code, role in self.rows.items() if role == "instructor"]


def _value_after(words, flag):
    return words[words.index(flag) + 1] if flag in words else None


class FakeClock:
    def __init__(self) -> None:
        self.t = 1_900_000_000.0
        self.sleeps = 0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps += 1
        self.t += seconds


@pytest.fixture(autouse=True)
def _no_region_env(monkeypatch):
    """単体テストの共通の前準備がリージョンの環境変数を置くので、ここでは外す。"""
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)


@pytest.fixture
def world(tmp_path):
    """一時ディレクトリの repo（verify/ と src/lab-app/）と、偽の AWS と時計。"""
    root = tmp_path / "repo"
    (root / "verify").mkdir(parents=True)
    shutil.copy2(_REPO_ROOT / "verify" / "main.tf", root / "verify" / "main.tf")
    (root / "verify" / "terraform.tfvars").write_text(
        f'region = "{_REGION}"\nname_prefix = "lab"\n', encoding="utf-8"
    )
    shutil.copytree(
        _REPO_ROOT / "src" / "lab-app", root / "src" / "lab-app",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    return World(lc.Paths(root), FakeCloud(), FakeClock())


class World:
    def __init__(self, paths, cloud, clock) -> None:
        self.paths, self.cloud, self.clock = paths, cloud, clock
        self.codes = iter(_CODE_HEXES)

    def caller(self, answer=None):
        return lc.Caller(
            self.paths.log_dir,
            runner=self.cloud,
            clock=self.clock.now,
            sleeper=self.clock.sleep,
            read_line=lambda: answer,
            token_hex=lambda nbytes: next(self.codes),
            say=lambda text: None,
            is_posix=os.name == "posix",
        )

    def run(self, capsys, *argv, answer=None):
        """`main` を 1 回呼ぶ。実行ごとに呼び出し口を作り直す（本物の実行と同じ）。"""
        code = BOOTSTRAP.main(list(argv) or ["--yes"], caller=self.caller(answer), paths=self.paths)
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    def record(self):
        return json.loads(self.paths.progress.read_text(encoding="utf-8"))

    def logs(self):
        return "".join(path.read_text(encoding="utf-8") for path in sorted(self.paths.log_dir.glob("*.log")))


def _steps_started(err):
    return [line for line in err.splitlines() if line.startswith("step ")]


def _assert_nothing_planted(*outputs, allowed=()):
    for output in outputs:
        for value in _PLANTED:
            if value not in allowed:
                assert value not in output, value


# --- 1. 通し ---------------------------------------------------------------------


def test_full_run_goes_through_seven_steps_and_prints_two_lines(world, capsys):
    code, out, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_OK
    assert out == f"api_endpoint={_API}\ninstructor_code={_CODES[0]}\n"
    assert _steps_started(err) == [f"step {n}/7: {step.label}" for n, step in enumerate(BOOTSTRAP.STEPS, start=1)]
    record = world.record()
    assert record["bootstrapSteps"] == list(lc.BOOTSTRAP_STEPS)
    assert record["environmentName"] == _ENVIRONMENT and record["imageArn"] == _IMAGE_ARN
    assert record["outputs"]["api_endpoint"] == _API
    assert world.cloud.instructor_rows() == [_CODES[0]]
    assert world.cloud.applies == [None, f"image_identifier={_IMAGE_ARN}"]
    assert len(world.cloud.creates) == 1
    assert not world.paths.lock.exists()
    assert not list(world.paths.verify.glob(".lab-app-*.zip"))


def test_every_aws_call_names_the_region_and_no_profile(world, capsys):
    world.run(capsys, "--yes")

    aws_calls = [argv for argv in world.cloud.calls if argv[0] == "aws" and argv[1] != "--version"]
    assert aws_calls
    for argv in aws_calls:
        assert argv[argv.index("--region") + 1] == _REGION
    assert not any("--profile" in argv for argv in world.cloud.calls)


def test_archive_goes_to_the_bucket_with_slash_separated_names(world, capsys):
    world.run(capsys, "--yes")

    destination, names = world.cloud.uploads[0]
    assert destination == f"s3://{_ENVIRONMENT}-artifact/{lc.ARCHIVE_OBJECT_KEY}"
    assert "Dockerfile" in names and "data/orders.csv" in names
    assert all("\\" not in name for name in names)


def test_image_request_uses_the_base_image_of_the_region_and_a_client_token(world, capsys):
    world.run(capsys, "--yes")

    create = next(argv for argv in world.cloud.calls if "create-microvm-image" in argv)
    assert create[create.index("--base-image-arn") + 1] == BOOTSTRAP.base_image_arn(_REGION)
    assert create[create.index("--client-token") + 1] == _ENVIRONMENT + "-image-0"
    assert create[create.index("--build-role-arn") + 1] == _BUILD_ROLE_ARN


# --- 2. 段ごとの失敗と再実行 ---------------------------------------------------------


def _is(*prefix):
    return lambda words: words[: len(prefix)] == list(prefix)


_STEP_FAULTS = [
    (1, lambda words: words[:2] == ["terraform", "apply"] and "-var" not in words),
    (2, _is("aws", "s3", "cp")),
    (3, _is("aws", "lambda-microvms", "create-microvm-image")),
    (4, _is("aws", "lambda-microvms", "get-microvm-image")),
    (5, lambda words: words[:2] == ["terraform", "apply"] and "-var" in words),
    (6, _is("aws", "dynamodb", "put-item")),
]


@pytest.mark.parametrize("number, match", _STEP_FAULTS, ids=[f"step-{n}" for n, _ in _STEP_FAULTS])
def test_rerun_after_a_failed_step_skips_the_marked_steps(world, capsys, number, match):
    world.cloud.fail(match)
    label = BOOTSTRAP.STEPS[number - 1].label

    first_code, first_out, first_err = world.run(capsys, "--yes")
    second_code, second_out, second_err = world.run(capsys, "--yes")

    assert first_code == lc.EXIT_STOPPED and first_out == ""
    assert f"stopped at step {number}/7: {label}" in first_err
    assert "もう一度実行すれば" in first_err
    _assert_nothing_planted(first_out, first_err)
    assert second_code == lc.EXIT_OK
    skipped = [line for line in _steps_started(second_err) if line.endswith("（済み・飛ばす）")]
    assert len(skipped) == number - 1
    assert len(world.cloud.creates) == 1
    assert world.cloud.instructor_rows() == [second_out.splitlines()[1].removeprefix("instructor_code=")]
    assert not world.paths.lock.exists()


def test_rerun_after_a_stop_at_show_reissues_and_keeps_one_valid_code(world, capsys, monkeypatch):
    """表示の後・表示済みの印の前に止まったら、再実行は前のコードを消して新しいコードを出す。"""
    original = lc.Console.emit

    def emit_then_stop(self, line):
        original(self, line)
        if line.startswith("instructor_code="):
            raise KeyboardInterrupt

    monkeypatch.setattr(lc.Console, "emit", emit_then_stop)
    first_code, first_out, first_err = world.run(capsys, "--yes")
    monkeypatch.setattr(lc.Console, "emit", original)
    second_code, second_out, second_err = world.run(capsys, "--yes")

    assert first_code == lc.EXIT_STOPPED and "interrupted at step 7/7: show" in first_err
    assert first_out.splitlines()[1] == f"instructor_code={_CODES[0]}"
    assert second_code == lc.EXIT_OK
    assert "もう使えない" in second_err
    assert second_out.splitlines()[1] == f"instructor_code={_CODES[1]}"
    assert world.cloud.instructor_rows() == [_CODES[1]]


def test_stop_after_issue_and_before_show_leaves_one_row_matching_the_shown_code(world, capsys):
    """発行（codes 表への書き込み）の直後に止めた再実行で、講師の行は 1 つで表示した値と一致する。"""
    world.cloud.fail(_is("aws", "dynamodb", "put-item"), mode="interrupt-after")

    first_code, first_out, _ = world.run(capsys, "--yes")
    assert first_code == lc.EXIT_STOPPED and first_out == ""
    assert world.cloud.instructor_rows() == [_CODES[0]]

    second_code, second_out, _ = world.run(capsys, "--yes")

    assert second_code == lc.EXIT_OK
    shown = second_out.splitlines()[1].removeprefix("instructor_code=")
    assert world.cloud.instructor_rows() == [shown] == [_CODES[1]]


def test_rerun_after_showing_does_not_touch_the_codes_table(world, capsys):
    world.run(capsys, "--yes")
    calls_before = len(world.cloud.calls)

    code, out, err = world.run(capsys, "--yes")

    later = world.cloud.calls[calls_before:]
    assert code == lc.EXIT_OK
    assert out == f"api_endpoint={_API}\n"
    assert "継続運用" in err
    assert not any(argv[1] == "dynamodb" for argv in later if argv[0] == "aws")
    assert world.cloud.instructor_rows() == [_CODES[0]]


def test_failed_deletion_of_the_old_row_writes_no_new_row(world, capsys):
    world.cloud.fail(_is("aws", "dynamodb", "put-item"), mode="interrupt-after")
    world.run(capsys, "--yes")
    world.cloud.fail(_is("aws", "dynamodb", "delete-item"))
    puts_before = sum(1 for argv in world.cloud.calls if "put-item" in argv)

    code, out, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_STOPPED
    assert "stopped at step 6/7: issue first instructor code" in err
    assert sum(1 for argv in world.cloud.calls if "put-item" in argv) == puts_before
    assert world.cloud.instructor_rows() == [_CODES[0]]
    assert world.record()["firstInstructorCode"] == _CODES[0]
    _assert_nothing_planted(out, err)


def test_code_collision_retries_with_a_new_code_without_deleting_the_other_row(world, capsys):
    world.cloud.rows[_CODES[0]] = "instructor"

    code, out, _ = world.run(capsys, "--yes")

    assert code == lc.EXIT_OK
    assert out.splitlines()[1] == f"instructor_code={_CODES[1]}"
    assert sorted(world.cloud.instructor_rows()) == sorted([_CODES[0], _CODES[1]])


# --- 3. イメージを二重に作らない ---------------------------------------------------------


def test_stop_while_waiting_keeps_a_single_image_request(world, capsys):
    world.cloud.fail(_is("aws", "lambda-microvms", "get-microvm-image"), mode="interrupt")

    first_code, _, first_err = world.run(capsys, "--yes")
    second_code, _, _ = world.run(capsys, "--yes")

    assert first_code == lc.EXIT_STOPPED and "interrupted at step 4/7: wait for image" in first_err
    assert second_code == lc.EXIT_OK
    assert len(world.cloud.creates) == 1


def test_stop_after_request_before_recording_finds_the_image_by_name(world, capsys):
    world.cloud.fail(_is("aws", "lambda-microvms", "create-microvm-image"), mode="interrupt-after")

    world.run(capsys, "--yes")
    assert world.record()["imageArn"] is None
    code, _, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_OK
    assert "作成を依頼し直さない" in err
    assert len(world.cloud.creates) == 1


def test_created_image_on_rerun_is_kept_without_a_new_request(world, capsys):
    world.cloud.fail(lambda words: words[:2] == ["terraform", "apply"] and "-var" in words)
    world.run(capsys, "--yes")
    gets_before = sum(1 for argv in world.cloud.calls if "get-microvm-image" in argv)

    code, _, _ = world.run(capsys, "--yes")

    assert code == lc.EXIT_OK
    assert len(world.cloud.creates) == 1
    assert sum(1 for argv in world.cloud.calls if "get-microvm-image" in argv) == gets_before + 1


def test_create_failed_image_is_deleted_and_requested_once_more(world, capsys):
    world.cloud.build_results = ["CREATE_FAILED"]

    first_code, _, first_err = world.run(capsys, "--yes")
    assert first_code == lc.EXIT_STOPPED
    assert "stopped at step 4/7: wait for image" in first_err and "CREATE_FAILED" in first_err

    second_code, _, second_err = world.run(capsys, "--yes")

    assert second_code == lc.EXIT_OK
    assert "消してから作り直す" in second_err
    assert world.cloud.creates == [_ENVIRONMENT + "-image-0", _ENVIRONMENT + "-image-1"]
    assert world.cloud.deletes == [_IMAGE_ARN]
    delete_at = next(i for i, argv in enumerate(world.cloud.calls) if "delete-microvm-image" in argv)
    second_create_at = [i for i, argv in enumerate(world.cloud.calls) if "create-microvm-image" in argv][1]
    assert delete_at < second_create_at
    assert world.record()["imageAttempt"] == 1


def test_stop_after_deleting_the_failed_image_does_not_request_twice(world, capsys):
    world.cloud.build_results = ["CREATE_FAILED"]
    world.run(capsys, "--yes")
    # 削除を依頼した直後（消えるのを待つ最初の get）で止める
    world.cloud.fail(_is("aws", "lambda-microvms", "delete-microvm-image"), mode="interrupt-after")

    stopped_code, _, _ = world.run(capsys, "--yes")
    assert stopped_code == lc.EXIT_STOPPED
    assert world.record()["imageAttempt"] == 1

    code, _, _ = world.run(capsys, "--yes")

    assert code == lc.EXIT_OK
    assert world.cloud.creates == [_ENVIRONMENT + "-image-0", _ENVIRONMENT + "-image-1"]
    assert list(world.cloud.images) == [_IMAGE_ARN]


def test_image_removed_by_hand_is_requested_again(world, capsys):
    world.cloud.fail(lambda words: words[:2] == ["terraform", "apply"] and "-var" in words)
    world.run(capsys, "--yes")
    world.cloud.images.clear()

    code, _, _ = world.run(capsys, "--yes")

    assert code == lc.EXIT_OK
    assert len(world.cloud.creates) == 2
    assert world.cloud.applies[-1] == f"image_identifier={_IMAGE_ARN}"


def test_waiting_gives_up_after_thirty_minutes_and_resumes_without_a_new_request(world, capsys):
    world.cloud.builds_after = 10_000

    code, _, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_STOPPED
    assert "30 分" in err and "stopped at step 4/7: wait for image" in err
    assert world.clock.sleeps == lc.IMAGE_CREATE_TIMEOUT_SECONDS // lc.IMAGE_POLL_SECONDS
    world.cloud.builds_after = 1
    world.cloud.images[_IMAGE_ARN]["polls"] = 0
    assert world.run(capsys, "--yes")[0] == lc.EXIT_OK
    assert len(world.cloud.creates) == 1


def test_image_in_an_unexpected_state_stops_the_step(world, capsys):
    world.cloud.build_results = ["UPDATE_FAILED"]

    code, _, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_STOPPED and "UPDATE_FAILED" in err


# --- 4. 入口の約束 -----------------------------------------------------------------


@pytest.mark.parametrize("mode", ["error", "crash"])
@pytest.mark.parametrize("number, match", _STEP_FAULTS, ids=[f"step-{n}" for n, _ in _STEP_FAULTS])
def test_no_failure_shows_planted_values_or_a_traceback(world, capsys, number, match, mode):
    world.cloud.fail(match, mode=mode)

    code, out, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_STOPPED
    assert "Traceback" not in err
    _assert_nothing_planted(out, err)
    if mode == "crash":
        assert err.splitlines()[-1] == f"internal error at step {number}/7: {BOOTSTRAP.STEPS[number - 1].label}"
        assert "Traceback" in world.logs()
    else:
        assert "が終了コード 1 で終わった" in err and ".bootstrap-logs/" in err
    assert not world.paths.lock.exists()


def test_child_output_is_kept_in_the_local_log_with_codes_redacted(world, capsys):
    world.cloud.fail(_is("aws", "lambda-microvms", "create-microvm-image"))

    world.run(capsys, "--yes")

    logs = world.logs()
    assert _IMAGE_ARN in logs and _ACCOUNT in logs
    assert _TRAINEE_CODE not in logs


def test_codes_never_reach_the_logs(world, capsys):
    world.run(capsys, "--yes")
    logs = world.logs()
    for value in _CODES:
        assert value not in logs


def test_partial_teardown_record_stops_bootstrap_with_2_and_no_changes(world, capsys):
    record = lc.Progress.new("lab", _REGION)
    record.mark(lc.TEARDOWN, "labs-deleted")
    world.paths.progress.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    code, out, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_PRECONDITION and out == ""
    assert "片付けの途中" in err
    assert not any(argv[1] in ("apply", "destroy") or "create-microvm-image" in argv for argv in world.cloud.calls)


def test_finished_teardown_record_is_set_aside_and_bootstrap_starts_fresh(world, capsys):
    record = lc.Progress.new("lab", _REGION)
    record.set("firstInstructorCode", _CODES[5])
    for step in lc.BOOTSTRAP_STEPS:
        record.mark(lc.BOOTSTRAP, step)
    for step in lc.TEARDOWN_STEPS:
        record.mark(lc.TEARDOWN, step)
    world.paths.progress.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    code, out, err = world.run(capsys, "--yes")

    archived = list(world.paths.verify.glob(".bootstrap-progress.*.done.json"))
    assert code == lc.EXIT_OK and "退けて" in err
    assert len(archived) == 1
    assert json.loads(archived[0].read_text(encoding="utf-8"))["firstInstructorCode"] is None
    assert world.record()["teardownSteps"] == []
    assert out.splitlines()[1] == f"instructor_code={_CODES[0]}"


@pytest.mark.parametrize("answer", ["no\n", None])
def test_declining_the_confirmation_changes_nothing(world, capsys, answer):
    code = BOOTSTRAP.main([], caller=world.caller(answer), paths=world.paths)
    captured = capsys.readouterr()

    assert code == lc.EXIT_STOPPED and captured.out == ""
    assert "課金の対象" in captured.err and "何も変えずに" in captured.err
    assert not world.paths.progress.exists() and not world.paths.lock.exists()
    assert not any(argv[0] == "terraform" and argv[1] not in ("version",) for argv in world.cloud.calls)


def test_typing_yes_goes_ahead(world, capsys):
    code = BOOTSTRAP.main([], caller=world.caller("yes\n"), paths=world.paths)
    assert code == lc.EXIT_OK
    assert capsys.readouterr().out.startswith("api_endpoint=")


def test_left_over_lock_stops_with_2(world, capsys):
    world.paths.lock.write_text("{}", encoding="utf-8")

    code, _, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_PRECONDITION
    assert "verify/.bootstrap-progress.lock" in err
    assert world.paths.lock.exists()


def test_unknown_argument_is_a_usage_error(world, capsys):
    code, _, err = world.run(capsys, "--profile", "x")
    assert code == lc.EXIT_PRECONDITION and "引数" in err
    assert world.cloud.calls == []


def test_failed_precondition_runs_nothing_that_changes_aws(world, capsys, monkeypatch):
    monkeypatch.setenv("AWS_REGION", _supported("us-east-1"))

    code, _, err = world.run(capsys, "--yes")

    assert code == lc.EXIT_PRECONDITION and "AWS_REGION" in err
    assert all(argv[0] == "aws" and argv[1] in ("--version",) or argv[1] == "version" for argv in world.cloud.calls)
