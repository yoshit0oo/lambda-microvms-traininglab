"""立ち上げ（`scripts/bootstrap.py`）と片付け（`scripts/teardown.py`）が共有する部品。

どちらのスクリプトも repo の直下から `python3 scripts/<名前>.py` で呼ぶ。そのとき `scripts/` が
import の探索先の先頭に入るので、このモジュールは `import lab_common` で読める。

ここに集めたもの:

1. 呼び出し口（`Caller`）。AWS CLI・Terraform・講師向け API・時計・sleep・標準入力の唯一の窓口
2. 進み具合の記録（`Progress` と `ProgressStore`）
3. 前提の検査・課金の前の確認・ロック
4. 対応リージョンの一覧
5. イメージの中身の zip
6. 残存確認

外の世界に触るのは呼び出し口だけにしてある。単体テストは呼び出し口の中身（子プロセスの起動・HTTP の
送信・時計・sleep・標準入力・乱数）だけを偽物に差し替え、手元のログへの書き出しと秘匿の値の
置き換えは本物のまま確かめる。差し替え口が散らばると、テストが本物の AWS に出ていないことを
1 か所で確かめられなくなるため。

標準ライブラリだけで動く。講師に pip install を求めないため。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

# `<repo>/scripts/lab_common.py` → parents[1] が repo の直下
REPO_ROOT = Path(__file__).resolve().parents[1]

# --- 終了コード -----------------------------------------------------------------
# 0 = 成功、1 = 途中で止まった・残存がある・確認で断った、2 = 前提の検査に落ちた。
# 文書（runbook と README）がこの 3 つをそのまま引用するので、ほかの値は使わない。
EXIT_OK = 0
EXIT_STOPPED = 1
EXIT_PRECONDITION = 2

# --- 段の印 ---------------------------------------------------------------------
# 記録に残す印の名前。成功した段の印だけを足し、再実行は印のある段を飛ばす。
# イメージの依頼と完了を別の印にしたのは、完了待ちの途中で止まったときに依頼を出し直さないため。
BOOTSTRAP_STEPS = (
    "first-apply",
    "archive-uploaded",
    "image-requested",
    "image-created",
    "second-apply",
    "code-issued",
    "code-shown",
)
TEARDOWN_STEPS = (
    "labs-deleted",
    "instructor-row-deleted",
    "image-deleted",
    "bucket-emptied",
    "destroyed",
    "leftovers-checked",
)
BOOTSTRAP = "bootstrapSteps"
TEARDOWN = "teardownSteps"

# --- 講師向け API の呼び方 -------------------------------------------------------
# 1 回 30 秒で打ち切り、500 番台と打ち切りは間を空けて 2 回までやり直す。それでも駄目なら
# 段の失敗として止め、再実行で拾い直す（同じ削除を何度送っても結果は変わらないため）。
HTTP_TIMEOUT_SECONDS = 30
HTTP_RETRIES = 2
HTTP_RETRY_WAIT_SECONDS = 5

# --- 手元のログの置き換え --------------------------------------------------------
# 配布コードの形（受講者の lab- と講師の inst- に 16 進 6 桁）。この実行が知らないコードでも、
# 子プロセスの出力に混ざったら置き換える。前が英数字かハイフンならリソース名の一部なので外す。
_CODE_SHAPE = re.compile(r"(?<![A-Za-z0-9-])(?:lab|inst)-[0-9a-f]{6}(?![0-9a-f])")
REDACTED = "<redacted>"


# --- 失敗の種類 -----------------------------------------------------------------
class LabError(Exception):
    """スクリプトが自分で判断した失敗。入口がこの種類で終了コードと標準エラーの書き方を決める。"""

    exit_code = EXIT_STOPPED

    def __init__(self, *lines: str) -> None:
        super().__init__(lines[0] if lines else "")
        self.lines = [line for line in lines if line]


class PreconditionError(LabError):
    """前提が満たされない（ツール・版・認証・リージョン・ロック・記録の形）。何も変えずに 2 で終わる。"""

    exit_code = EXIT_PRECONDITION


class StepFailed(LabError):
    """段の操作が失敗した。再実行で続きから進めるので 1 で終わる。"""

    exit_code = EXIT_STOPPED

    @classmethod
    def from_command(cls, result: "CommandResult", log_label: str, *extra: str) -> "StepFailed":
        """子プロセスの失敗を、名前・終了コード・出力の行数だけで言い表す。

        出力そのものは account id や ARN を含みうるので端末には出さず、手元のログの場所を示す。
        """
        return cls(
            f"{result.describe()} が終了コード {result.returncode} で終わった"
            f"（出力 {result.line_count()} 行は {log_label} にある）",
            *extra,
        )


class Declined(LabError):
    """課金の前の確認で yes が返らなかった。何も変えていないので 1 で終わる。"""

    exit_code = EXIT_STOPPED


# --- 置き場所 -------------------------------------------------------------------
@dataclass(frozen=True)
class Paths:
    """スクリプトが読み書きする場所。どれも repo の直下からの位置で決まる。

    単体テストは `root` を一時ディレクトリに向け、repo の `verify/` には書かない。
    """

    root: Path

    @property
    def verify(self) -> Path:
        return self.root / "verify"

    @property
    def progress(self) -> Path:
        return self.verify / ".bootstrap-progress.json"

    @property
    def lock(self) -> Path:
        return self.verify / ".bootstrap-progress.lock"

    @property
    def log_dir(self) -> Path:
        return self.verify / ".bootstrap-logs"

    @property
    def tfvars(self) -> Path:
        return self.verify / "terraform.tfvars"

    @property
    def main_tf(self) -> Path:
        return self.verify / "main.tf"

    @property
    def lab_app(self) -> Path:
        return self.root / "src" / "lab-app"

    def label(self, path: Path) -> str:
        """端末に出すときの書き方。repo の直下からの相対パスにする。

        絶対パスにはユーザーディレクトリの名前が入るので、画面の共有やログの貼り付けで漏れる。
        """
        try:
            return path.relative_to(self.root).as_posix()
        except ValueError:
            return path.name


class Console:
    """端末への出口。人向けの文は標準エラー、機械が読む結果だけを標準出力に出す。"""

    def __init__(self, stdout, stderr) -> None:
        self._stdout = stdout
        self._stderr = stderr

    def say(self, text: str) -> None:
        print(text, file=self._stderr, flush=True)

    def emit(self, line: str) -> None:
        """標準出力に 1 行書き、すぐに flush する。

        最初の講師コードは「表示した」と記録する前に、確実に画面へ届いている必要があるため。
        """
        self._stdout.write(line + "\n")
        self._stdout.flush()


# --- 呼び出し口 -----------------------------------------------------------------
@dataclass(frozen=True)
class CommandResult:
    """子プロセス 1 回の結果。"""

    argv: tuple
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def mentions(self, error_code: str) -> bool:
        """AWS CLI の失敗の文言に、サービスの誤りの名前が入っているか。"""
        return error_code in self.stderr

    def describe(self) -> str:
        """子プロセスの名前と副コマンドだけを返す（値は入れない）。

        `-chdir=` の行き先と、最初のオプションより後ろの引数（テーブル名やパス）は落とす。
        """
        words = [Path(self.argv[0]).name]
        for token in self.argv[1:]:
            if token.startswith("-chdir="):
                continue
            if token.startswith("-") or len(words) == 3:
                break
            words.append(token)
        return " ".join(words)

    def line_count(self) -> int:
        return len(self.stdout.splitlines()) + len(self.stderr.splitlines())


@dataclass(frozen=True)
class HttpResponse:
    """講師向け API の応答。`status` が None なら、やり直しても応答が返らなかった。"""

    status: int | None
    body: bytes


def _run_subprocess(argv):
    """子プロセスを起動して出力を受け取る。シェルは通さない。

    引数をリストで渡すので、repo のパスに日本語や空白があっても壊れない。標準入力は閉じておき、
    Terraform や AWS CLI が入力を待って止まらないようにする。プロファイルや資格情報は親の環境の
    まま渡す（スクリプトは profile を持たない）。
    """
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            shell=False,
            check=False,
        )
    except FileNotFoundError:
        return 127, "", "command not found"
    return completed.returncode, completed.stdout or "", completed.stderr or ""


def _send_http(method, url, headers, timeout):
    """HTTP を 1 回送る。4xx・5xx は例外にせず状態コードとして返す。"""
    request = urllib.request.Request(url, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def _read_stdin_line():
    line = sys.stdin.readline()
    return line if line else None


class Caller:
    """外の世界への唯一の窓口。

    子プロセス（AWS CLI・Terraform）と HTTP の出力は端末に流さず、段ごとの手元のログ
    （`verify/.bootstrap-logs/<実行の時刻>-<段>.log`）に書く。権限不足などの原因は利用者が
    そこで読む。書く前に、この実行が持つ秘匿の値（講師コード）と配布コードの形を
    `<redacted>` に置き換える。account id や ARN は利用者自身の値で、原因を読むのに要るので
    置き換えない（人に見せる前に秘匿値の検査を掛けるよう、止まったときに案内する）。
    講師向け API の応答の本文はログに書かない。受講者コードやトークンが入るため。

    引数はすべて差し替えられる。既定は本物（subprocess・urllib・time・標準入力・secrets）。
    """

    def __init__(
        self,
        log_dir: Path,
        *,
        runner=None,
        http_send=None,
        clock=None,
        sleeper=None,
        read_line=None,
        token_hex=None,
        say=None,
        is_posix: bool | None = None,
    ) -> None:
        self.log_dir = log_dir
        self._runner = runner or _run_subprocess
        self._http_send = http_send or _send_http
        self._clock = clock or time.time
        self._sleeper = sleeper or time.sleep
        self._read_line = read_line or _read_stdin_line
        self._token_hex = token_hex or secrets.token_hex
        self._say = say or (lambda text: print(text, file=sys.stderr, flush=True))
        self._is_posix = (os.name == "posix") if is_posix is None else is_posix
        self._secrets: set[str] = set()
        self._permission_notice_shown = False
        self._log_dir_ready = False
        self.stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(self._clock()))

    # --- 秘匿の値の置き換え ---
    def add_secret(self, value: str | None) -> None:
        if value:
            self._secrets.add(value)

    def redact(self, text: str) -> str:
        # 長い値から置き換える。片方が他方の一部になっていても、長い方を取りこぼさないため
        for value in sorted(self._secrets, key=len, reverse=True):
            text = text.replace(value, REDACTED)
        return _CODE_SHAPE.sub(REDACTED, text)

    # --- 手元のログ ---
    def log_path(self, step: str) -> Path:
        return self.log_dir / f"{self.stamp}-{step}.log"

    def log(self, step: str, text: str) -> Path:
        """段のログに追記する。ファイルとディレクトリは作った直後に所有者だけの権限にする。"""
        if not self._log_dir_ready:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            self.restrict(self.log_dir, directory=True)
            self._log_dir_ready = True
        path = self.log_path(step)
        is_new = not path.exists()
        with path.open("a", encoding="utf-8") as stream:
            stream.write(self.redact(text))
        if is_new:
            self.restrict(path)
        return path

    def restrict(self, path: Path, *, directory: bool = False) -> None:
        """所有者だけが読み書きできる権限にする（POSIX のときだけ）。

        `os.open` の mode は umask で削られうるので、作った後に chmod で決める。POSIX でない OS では
        権限の意味が違うので変えず、そのことを 1 回だけ標準エラーに出す。
        """
        if not self._is_posix:
            if not self._permission_notice_shown:
                self._say("この OS ではファイルの権限を変えない（所有者だけに絞るのは POSIX のときだけ）")
                self._permission_notice_shown = True
            return
        os.chmod(path, 0o700 if directory else 0o600)

    # --- 子プロセス ---
    def run(self, argv, *, step: str) -> CommandResult:
        """子プロセスを 1 回起動し、コマンド・終了コード・出力を段のログに書く。"""
        argv = tuple(str(token) for token in argv)
        returncode, stdout, stderr = self._runner(list(argv))
        result = CommandResult(argv, returncode, stdout, stderr)
        self.log(
            step,
            f"$ {' '.join(argv)}\nexit {returncode}\n"
            f"--- stdout ---\n{stdout}\n--- stderr ---\n{stderr}\n",
        )
        return result

    # --- 講師向け API ---
    def http(self, method: str, url: str, headers: dict, *, step: str) -> HttpResponse:
        """HTTP を送る。500 番台と応答なしは、間を空けて 2 回までやり直す。

        ログには方法・パス・状態コードだけを書く。ヘッダには講師コードが、本文には受講者コードが
        入るため。
        """
        path = urllib.parse.urlsplit(url).path or "/"
        response = HttpResponse(None, b"")
        for attempt in range(1 + HTTP_RETRIES):
            if attempt:
                self.sleep(HTTP_RETRY_WAIT_SECONDS)
            try:
                status, body = self._http_send(method, url, dict(headers), HTTP_TIMEOUT_SECONDS)
            except (TimeoutError, urllib.error.URLError, ConnectionError) as error:
                self.log(step, f"HTTP {method} {path} -> no response ({type(error).__name__})\n")
                response = HttpResponse(None, b"")
                continue
            self.log(step, f"HTTP {method} {path} -> {status}\n")
            response = HttpResponse(status, body)
            if status < 500:
                return response
        return response

    # --- 時計・sleep・標準入力・乱数 ---
    def now(self) -> float:
        return self._clock()

    def sleep(self, seconds: float) -> None:
        self._sleeper(seconds)

    def read_line(self) -> str | None:
        """標準入力から 1 行読む。入力の終わりなら None。"""
        return self._read_line()

    def new_hex(self, nbytes: int) -> str:
        """暗号論的な乱数から 16 進の文字列を作る（講師コードの後ろ半分）。"""
        return self._token_hex(nbytes)


# --- 進み具合の記録 --------------------------------------------------------------
PROGRESS_VERSION = 1
# 記録に残す Terraform の output。destroy の後は output が読めないので、残存確認と再実行が
# 名前を引けるよう、ここに写しておく。
RECORDED_OUTPUTS = ("artifact_bucket", "codes_table_name", "api_endpoint", "image_name", "region")


class Progress:
    """進み具合の記録 1 件（`verify/.bootstrap-progress.json` の中身）。

    立ち上げと片付けの両方が読み書きし、実行と実行の間をつなぐ唯一の手元の記録になる。
    最初の講師コードを平文で持つ（片付けで講師向け API を呼ぶため）。ファイルは所有者だけの
    権限にし、git の対象から外す。
    """

    def __init__(self, data: dict) -> None:
        self._data = data

    @classmethod
    def new(cls, name_prefix: str, region: str) -> "Progress":
        return cls(
            {
                "version": PROGRESS_VERSION,
                "namePrefix": name_prefix,
                "region": region,
                "environmentName": None,
                "bootstrapSteps": [],
                "imageArn": None,
                # 失敗したイメージを消して作り直した回数。依頼の clientToken に混ぜるので、
                # 消す前に増やして書く（消した後に止まった再実行が、古い依頼の応答を受け取り
                # 続けて作り直せなくなるのを防ぐ）
                "imageAttempt": 0,
                "firstInstructorCode": None,
                "teardownSteps": [],
                "outputs": {},
            }
        )

    def get(self, key: str):
        return self._data.get(key)

    def set(self, key: str, value) -> None:
        self._data[key] = value

    def output(self, name: str) -> str | None:
        return (self._data.get("outputs") or {}).get(name)

    def has(self, kind: str, step: str) -> bool:
        return step in self._data[kind]

    def mark(self, kind: str, step: str) -> None:
        if step not in self._data[kind]:
            self._data[kind].append(step)

    def unmark(self, kind: str, *steps: str) -> None:
        self._data[kind] = [step for step in self._data[kind] if step not in steps]

    def steps(self, kind: str) -> list[str]:
        return list(self._data[kind])

    def to_dict(self) -> dict:
        return json.loads(json.dumps(self._data))


def _validate_progress(data) -> list[str]:
    """記録の形を確かめ、崩れていればその理由を返す（値は入れない）。"""
    if not isinstance(data, dict):
        return ["記録が JSON のオブジェクトでない"]
    if data.get("version") != PROGRESS_VERSION:
        return [f"記録の版がこのスクリプトの知らないもの（読めるのは {PROGRESS_VERSION}）"]
    problems = []
    for key in ("namePrefix", "region"):
        if not isinstance(data.get(key), str) or not data.get(key):
            problems.append(f"記録に {key} が無い")
    for key, allowed in ((BOOTSTRAP, BOOTSTRAP_STEPS), (TEARDOWN, TEARDOWN_STEPS)):
        steps = data.get(key, [])
        if not isinstance(steps, list) or any(step not in allowed for step in steps):
            problems.append(f"記録の {key} に知らない段の印がある")
    attempt = data.get("imageAttempt", 0)
    if not isinstance(attempt, int) or attempt < 0:
        problems.append("記録の imageAttempt が 0 以上の整数でない")
    if not isinstance(data.get("outputs", {}), dict):
        problems.append("記録の outputs がオブジェクトでない")
    return problems


class ProgressStore:
    """記録のファイルの読み書き。書くときは一時ファイルに書いてから置き換える。

    書いている途中で止まっても、読み手が半端な JSON を見ないようにするため。
    """

    def __init__(self, paths: Paths, caller: Caller) -> None:
        self._paths = paths
        self._caller = caller

    def load(self) -> Progress | None:
        path = self._paths.progress
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raise PreconditionError(f"{self._paths.label(path)} が JSON として読めない") from None
        problems = _validate_progress(data)
        if problems:
            raise PreconditionError(*[f"{self._paths.label(path)}: {line}" for line in problems])
        base = Progress.new(data["namePrefix"], data["region"]).to_dict()
        base.update(data)
        progress = Progress(base)
        self._caller.add_secret(progress.get("firstInstructorCode"))
        return progress

    def save(self, progress: Progress) -> None:
        # 一時ファイルの名前も .gitignore の verify/.bootstrap-progress*.json に当たる形にする
        temporary = self._paths.verify / f".bootstrap-progress.tmp-{os.getpid()}.json"
        temporary.write_text(json.dumps(progress.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self._caller.restrict(temporary)
        os.replace(temporary, self._paths.progress)

    def archive_done(self, progress: Progress) -> Path:
        """片付けが済んだ記録を退ける。退ける前に最初の講師コードを消す。

        片付けの後の記録は残存確認のために名前を残すが、もう使わない講師コードを平文で
        残し続ける理由は無いため。
        """
        progress.set("firstInstructorCode", None)
        self.save(progress)
        target = self._paths.verify / f".bootstrap-progress.{self._caller.stamp}.done.json"
        os.replace(self._paths.progress, target)
        return target


def check_progress_matches(progress: Progress, name_prefix: str, region: str) -> list[str]:
    """記録と `verify/terraform.tfvars` の値が食い違っていないか。

    食い違ったまま進むと、記録の名前と Terraform の名前が別の環境を指してしまう。
    """
    problems = []
    if progress.get("namePrefix") != name_prefix:
        problems.append("記録の namePrefix が verify/terraform.tfvars の name_prefix と違う")
    if progress.get("region") != region:
        problems.append("記録の region が verify/terraform.tfvars の region と違う")
    return problems


def teardown_progress_for_bootstrap(progress: Progress | None) -> str:
    """立ち上げが記録の片付けの印をどう扱うか。"none"・"archive" のどちらかを返す。

    片付けの印がすべてある記録は、済んだ環境の記録なので退けて新しく始める。印が一部だけの記録は
    半分片付けた環境で、立ち上げが正常と取り違えると消し残しの上に作り足すので止める。
    """
    steps = progress.steps(TEARDOWN) if progress else []
    if not steps:
        return "none"
    if set(steps) == set(TEARDOWN_STEPS):
        return "archive"
    raise PreconditionError(
        "片付けの途中の記録がある（verify/.bootstrap-progress.json の teardownSteps が一部だけ）",
        "先に python3 scripts/teardown.py で片付けを終えてから立ち上げる",
    )


# --- 対応リージョンの一覧 --------------------------------------------------------
@dataclass(frozen=True)
class SupportedRegionList:
    """Lambda MicroVMs が使えるリージョンの一覧の正本。

    前提の検査と残存確認がここを読む。README の一覧はこれと一致させる。確かめ直したら、
    一覧・日付・出典を同じ変更で直す。

    opt_in_regions は regions のうち、アカウントで有効にしないと使えないリージョン（opt-in）。
    立ち上げと残存確認は、ここに入るリージョンだけ有効化の状態を尋ねてから扱いを決める。
    既定を空にして最後に置いたのは、3 つの値だけで作る今までの呼び方を壊さないため。
    """

    regions: tuple
    checked_on: str
    source: str
    opt_in_regions: tuple = ()


# 並びは告知の順で、2026-06-22 の提供開始の 5 つ・2026-08-19 の 5 つ・2026-10-22 の 4 つ・
# 2026-11-20 の 7 つ。順そのものに意味は無い。リージョン名を regions と opt_in_regions の 2 行と
# 下の窓口の 1 行にだけ書くのは、スクリプトのほかの場所にリージョンを直書きしないことを
# 単体テストが行の単位で確かめるため。
#
# 2026-10-22 の告知の 4 つ（Hong Kong・Malaysia・Thailand・Spain）は opt-in で、有効化の状態を
# 見てから使う。有効にしていないアカウントではそのリージョンの一覧を取れないので、立ち上げは
# 有効でなければ前提の検査で止め、残存確認は有効でないリージョンを調べずに名前だけを出す。
SUPPORTED_REGION_LIST = SupportedRegionList(
    regions=("us-east-1", "us-east-2", "us-west-2", "ap-northeast-1", "eu-west-1", "ap-south-1", "ap-southeast-1", "ap-southeast-2", "eu-central-1", "eu-north-1", "ap-east-1", "ap-southeast-5", "ap-southeast-7", "eu-south-2", "us-west-1", "ap-northeast-3", "ap-northeast-2", "ca-central-1", "eu-west-2", "eu-west-3", "sa-east-1"),
    opt_in_regions=("ap-east-1", "ap-southeast-5", "ap-southeast-7", "eu-south-2"),
    checked_on="2026-12-07",
    source=(
        "AWS の What's New の告知 4 本の和の 21（最後の告知が合計 21 リージョンと書いている）。"
        "うちアカウントで有効にしないと使えない opt-in の 4 つ（Hong Kong・Malaysia・Thailand・Spain）は "
        "opt_in_regions に印を付けた。"
        "https://aws.amazon.com/about-aws/whats-new/2026/06/aws-lambda-microvms/ "
        "https://aws.amazon.com/about-aws/whats-new/2026/08/lambda-microvms-5-additional-regions/ "
        "https://aws.amazon.com/about-aws/whats-new/2026/10/lambda-microvms-4-additional-regions/ "
        "https://aws.amazon.com/about-aws/whats-new/2026/11/aws-lambda-microvms-7-regions/ "
        "リージョンの名前とコードの対応と、opt-in のリージョンかどうかは "
        "https://docs.aws.amazon.com/global-infrastructure/latest/regions/aws-regions.html "
        "で引いた。verify/runbook.md の前提の章と README の対応リージョンの節が、この一覧を正本として案内する"
    ),
)

# opt-in のリージョンの有効化の状態を尋ねるアカウント管理の API の窓口。尋ねるリージョンが
# 有効でなくても答えが返るよう、いつも有効な窓口に固定する。
ACCOUNT_API_REGION = "us-east-1"


# --- 実行の文脈 -----------------------------------------------------------------
class Context:
    """1 回の実行が持ち回る値。置き場所・呼び出し口・端末・記録と、いまどの段にいるか。"""

    def __init__(self, *, paths: Paths, caller: Caller, console: Console, command: str, total: int) -> None:
        self.paths = paths
        self.caller = caller
        self.console = console
        self.store = ProgressStore(paths, caller)
        self.command = command
        self.total = total
        self.region: str | None = None
        self.name_prefix: str | None = None
        self.record: Progress | None = None
        # スクリプト固有の、1 回の実行の間だけの値（片付けが使う講師コードなど）。記録には残さない
        self.extra: dict = {}
        self._position = (0, "preflight", "preflight")

    def at(self, number: int, label: str, slug: str) -> None:
        self._position = (number, label, slug)

    @property
    def slug(self) -> str:
        return self._position[2]

    def where(self) -> str:
        number, label, _ = self._position
        return f"step {number}/{self.total}: {label}" if number else label

    def log_label(self) -> str:
        return self.paths.label(self.caller.log_path(self.slug))

    def aws(self, *args, region: str | None = None) -> CommandResult:
        """AWS CLI を呼ぶ。リージョンはいつも明示する。

        環境変数や CLI の既定のリージョンに頼ると、Terraform と別のリージョンを見たまま進みうるため。
        """
        argv = ["aws", *args, "--region", region or self.region, "--output", "json", "--no-cli-pager"]
        return self.caller.run(argv, step=self.slug)

    def terraform(self, *args) -> CommandResult:
        """Terraform を `-chdir` で呼ぶ。作業ディレクトリを変えずに済み、空白のあるパスでも壊れない。"""
        return self.caller.run(["terraform", f"-chdir={self.paths.verify}", *args], step=self.slug)

    def save(self) -> None:
        self.store.save(self.record)

    def mark(self, kind: str, step: str) -> None:
        self.record.mark(kind, step)
        self.save()


# --- opt-in のリージョンの有効化の状態 -------------------------------------------------
# スクリプトが取る行動の単位に読み替えた 5 つの状態。enabled 以外では、立ち上げは前提の検査で
# 止まり、残存確認は状態ごとに飛ばすか調べるか失敗にするかを決める。
OPT_ENABLED = "enabled"
OPT_ENABLING = "enabling"
OPT_DISABLED = "disabled"
OPT_DISABLING = "disabling"
OPT_UNKNOWN = "unknown"
# API が返す値からの読み替え。ここに無い値は unknown にし、知らない値のまま進まない。
_OPT_STATUS_VALUES = {
    "ENABLED": OPT_ENABLED,
    "ENABLED_BY_DEFAULT": OPT_ENABLED,
    "ENABLING": OPT_ENABLING,
    "DISABLED": OPT_DISABLED,
    "DISABLING": OPT_DISABLING,
}
# 利用者の認証情報に要る読み取りの権限。足りないときに画面へ名前を出し、利用者が直せるようにする
OPT_STATUS_PERMISSION = "account:GetRegionOptStatus"
_ACCESS_DENIED = "AccessDeniedException"


@dataclass(frozen=True)
class RegionOptState:
    """1 つのリージョンの有効化の状態。reason は unknown のときだけ持つ。

    reason は決まった 4 つの文面のどれかで、CLI の標準エラーや応答の本文を含めない。
    権限が足りないときの標準エラーには呼び出した人の ARN（アカウント ID を含む）が入るため。
    """

    region: str
    status: str
    reason: str | None = None


def region_opt_state(ctx: Context, region: str) -> RegionOptState:
    """リージョンの有効化の状態を尋ねる。失敗も知らない値も unknown にし、例外は外へ出さない。

    opt-in でないリージョンは尋ねずに enabled とする。尋ねるのは 1 リージョンにつき 1 回で、
    AWS CLI の既定の再試行だけに任せる。`--account-id` を付けないのは、呼び出した人自身の
    アカウントを見るためで、スクリプトがアカウント ID を知らずに済む。有効化と無効化は利用者が
    自分で行うので、このスクリプトは状態を読むだけにする。
    """
    if region not in SUPPORTED_REGION_LIST.opt_in_regions:
        return RegionOptState(region, OPT_ENABLED)
    result = ctx.aws("account", "get-region-opt-status", "--region-name", region, region=ACCOUNT_API_REGION)
    if not result.ok:
        # 標準エラーは権限の不足を見分けるのにだけ使い、文字列を切り出さない
        if result.mentions(_ACCESS_DENIED):
            return RegionOptState(region, OPT_UNKNOWN, f"{OPT_STATUS_PERMISSION} の権限が要る")
        return RegionOptState(
            region, OPT_UNKNOWN, f"aws account get-region-opt-status が終了コード {result.returncode} で失敗した"
        )
    try:
        value = json.loads(result.stdout)["RegionOptStatus"]
    except (ValueError, KeyError, TypeError):
        return RegionOptState(region, OPT_UNKNOWN, "aws account get-region-opt-status の出力を読めない")
    status = _OPT_STATUS_VALUES.get(value) if isinstance(value, str) else None
    if status is None:
        # 値そのものは手元のログに残るので、画面の文面には入れない
        return RegionOptState(region, OPT_UNKNOWN, "知らない有効化の状態が返った")
    return RegionOptState(region, status)


# --- 前提の検査 -----------------------------------------------------------------
MIN_AWS_CLI_VERSION = (2, 35, 10)
_AWS_CLI_VERSION = re.compile(r"aws-cli/(\d+)\.(\d+)\.(\d+)")
_REQUIRED_VERSION = re.compile(r'required_version\s*=\s*"([^"]+)"')
_CONSTRAINT = re.compile(r"^\s*(>=|<=|!=|~>|>|<|=)?\s*(\d+(?:\.\d+)*)\s*$")
# tfvars の 1 行（key = "value"）。行末のコメントは許す。値の中に引用符がある書き方は読まない
_TFVARS_LINE = re.compile(r'^\s*(region|name_prefix)\s*=\s*"([^"]*)"\s*(?:(?:#|//).*)?$')
_NAME_PREFIX_DEFAULT = re.compile(r'variable\s+"name_prefix"\s*\{[^}]*?default\s*=\s*"([^"]*)"', re.S)


def parse_version(text: str) -> tuple:
    return tuple(int(part) for part in text.split("."))


def _padded(version: tuple, width: int) -> tuple:
    return tuple(version) + (0,) * (width - len(version))


def _compare(version: tuple, operator: str, bound: tuple) -> bool:
    width = max(len(version), len(bound)) + 1
    left, right = _padded(version, width), _padded(bound, width)
    if operator == "~>":
        # ~> 1.7 は 1.7 以上 2.0 未満、~> 1.7.3 は 1.7.3 以上 1.8 未満（Terraform の決まり）
        upper = list(bound[:-1]) if len(bound) > 1 else [bound[0]]
        upper[-1] += 1
        return right <= left < _padded(tuple(upper), width)
    return {
        ">=": left >= right,
        ">": left > right,
        "<=": left <= right,
        "<": left < right,
        "=": left == right,
        "!=": left != right,
    }[operator]


def satisfies(version: tuple, constraints: str) -> bool | None:
    """版が Terraform の版の制約（"," 区切り）を満たすか。制約が読めなければ None。"""
    for part in constraints.split(","):
        matched = _CONSTRAINT.match(part)
        if not matched:
            return None
        if not _compare(version, matched.group(1) or "=", parse_version(matched.group(2))):
            return False
    return True


@dataclass(frozen=True)
class Settings:
    """`verify/terraform.tfvars` から読む 2 つの値。リージョンの正本はこの region 1 つ。"""

    region: str
    name_prefix: str


def read_settings(paths: Paths) -> tuple[Settings | None, list[str]]:
    """tfvars から region と name_prefix を読む。name_prefix が無ければ main.tf の既定値を使う。

    既定値を書き写さずに main.tf から読むのは、既定が変わったときに 2 か所を直す約束を増やさないため。
    """
    if not paths.tfvars.is_file():
        return None, ["verify/terraform.tfvars が無い（verify/terraform.tfvars.example を写して region を書く）"]
    values = {}
    for line in paths.tfvars.read_text(encoding="utf-8").splitlines():
        matched = _TFVARS_LINE.match(line)
        if matched:
            values[matched.group(1)] = matched.group(2)
    problems = []
    if not values.get("region"):
        problems.append('verify/terraform.tfvars に region が無い（region = "<リージョン>" の 1 行を書く）')
    name_prefix = values.get("name_prefix")
    if name_prefix is None:
        matched = _NAME_PREFIX_DEFAULT.search(_read_or_empty(paths.main_tf))
        name_prefix = matched.group(1) if matched else None
        if name_prefix is None:
            problems.append("verify/main.tf から name_prefix の既定値を読めない")
    if problems:
        return None, problems
    return Settings(values["region"], name_prefix), []


def _read_or_empty(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def check_region(region: str, environ=None) -> list[str]:
    """リージョンが対応リージョンの一覧にあり、環境変数のリージョンと食い違わないか。"""
    environ = os.environ if environ is None else environ
    problems = []
    if region not in SUPPORTED_REGION_LIST.regions:
        problems.append(
            f"region {region} は対応リージョンの一覧に無い"
            f"（{', '.join(SUPPORTED_REGION_LIST.regions)}・{SUPPORTED_REGION_LIST.checked_on} 時点）"
        )
    for name in ("AWS_REGION", "AWS_DEFAULT_REGION"):
        value = environ.get(name)
        if value and value != region:
            problems.append(
                f"環境変数 {name}（{value}）が verify/terraform.tfvars の region（{region}）と違う。"
                "どちらかにそろえる"
            )
    return problems


def _check_aws_cli(ctx: Context, problems: list[str]) -> bool:
    result = ctx.caller.run(["aws", "--version"], step="preflight")
    wanted = ".".join(str(part) for part in MIN_AWS_CLI_VERSION)
    if result.returncode == 127:
        problems.append(f"AWS CLI が見つからない（v2 の {wanted} 以上が要る）")
        return False
    matched = _AWS_CLI_VERSION.search(result.stdout + result.stderr)
    if not matched:
        problems.append(f"AWS CLI の版が読めない（v2 の {wanted} 以上が要る）")
        return True
    found = tuple(int(part) for part in matched.groups())
    if found < MIN_AWS_CLI_VERSION:
        problems.append(
            f"AWS CLI が古い（{'.'.join(matched.groups())} が入っている。lambda-microvms の副コマンドは {wanted} 以上）"
        )
    return True


def _check_terraform(ctx: Context, problems: list[str]) -> None:
    matched = _REQUIRED_VERSION.search(_read_or_empty(ctx.paths.main_tf))
    if not matched:
        problems.append("verify/main.tf の required_version を読めない")
        return
    result = ctx.caller.run(["terraform", "version", "-json"], step="preflight")
    if result.returncode == 127:
        problems.append(f"Terraform が見つからない（verify/main.tf の required_version は {matched.group(1)}）")
        return
    try:
        found = json.loads(result.stdout)["terraform_version"]
        verdict = satisfies(parse_version(found), matched.group(1))
    except (ValueError, KeyError, TypeError):
        problems.append("Terraform の版が読めない（terraform version -json の出力の形が違う）")
        return
    if verdict is None:
        problems.append(f"verify/main.tf の required_version（{matched.group(1)}）の書き方を読めない")
    elif not verdict:
        problems.append(f"Terraform が {matched.group(1)} を満たさない（{found} が入っている）")


def _check_identity(ctx: Context, problems: list[str], *, region: str | None = None) -> bool:
    """認証が通るかを確かめる。通れば True。窓口のリージョンを渡さなければ指定のリージョンで呼ぶ。"""
    result = ctx.aws("sts", "get-caller-identity", region=region)
    if not result.ok:
        problems.append(
            f"AWS の認証が通らない（aws sts get-caller-identity が終了コード {result.returncode}）。"
            "AWS_PROFILE か AWS CLI の設定を確かめる"
        )
    return result.ok


# 立ち上げで、指定の opt-in のリージョンが有効でないときの理由。unknown は問い合わせの理由を添える
_OPT_IN_PROBLEMS = {
    OPT_DISABLED: "アカウントで有効にしていない。有効化が要る",
    OPT_ENABLING: "有効化の途中。有効になってから実行し直す",
    OPT_DISABLING: "無効化の途中。立てても使い続けられない",
}


def _check_opt_in(ctx: Context, region: str, problems: list[str]) -> None:
    """指定の opt-in のリージョンが有効でなければ、状態ごとの理由を前提の問題に 1 行足す。"""
    state = region_opt_state(ctx, region)
    if state.status == OPT_ENABLED:
        return
    if state.status in _OPT_IN_PROBLEMS:
        detail = _OPT_IN_PROBLEMS[state.status]
    else:
        detail = f"有効かどうか判定できない（{state.reason}）"
    problems.append(f"region {region} は opt-in のリージョンで、{detail}")


@dataclass(frozen=True)
class StateView:
    """Terraform の state から読む 2 つのこと。何かが立っているかと、名前の接尾辞。"""

    has_resources: bool
    suffix: str | None


def read_state(ctx: Context) -> StateView:
    """`terraform init` の後に `terraform show -json` で state を読む。

    init は手元の `.terraform/` を整えるだけで AWS には何も作らない。別のマシンで片付けるときは
    これが無いと show も destroy も動かない。
    """
    initialized = ctx.terraform("init", "-input=false", "-no-color")
    if not initialized.ok:
        raise PreconditionError(
            f"terraform init が通らない（終了コード {initialized.returncode}。出力は {ctx.log_label()}）"
        )
    shown = ctx.terraform("show", "-json", "-no-color")
    try:
        document = json.loads(shown.stdout) if shown.ok else None
    except ValueError:
        document = None
    if document is None:
        raise PreconditionError(f"Terraform の state を読めない（terraform show -json。出力は {ctx.log_label()}）")
    resources = ((document.get("values") or {}).get("root_module") or {}).get("resources") or []
    suffix = None
    for resource in resources:
        if resource.get("type") == "random_id" and resource.get("name") == "suffix":
            suffix = (resource.get("values") or {}).get("hex")
    return StateView(bool(resources), suffix)


@dataclass(frozen=True)
class Preflight:
    settings: Settings
    record: Progress | None
    state: StateView | None


def preflight(ctx: Context, *, need_state: bool, check_opt_in: bool = False) -> Preflight:
    """前提の検査。落ちたものを 1 行ずつ集め、1 つでもあれば何も変えずに終了コード 2 で止める。

    ツールの版と認証を見るのは、途中で落ちて作りかけのものが残るのを避けるため。

    check_opt_in は立ち上げだけが真で渡す。指定のリージョンが opt-in なら、認証が通ったときだけ
    有効化の状態を尋ね、有効でなければ止める。片付けは尋ねない。立ち上げのリージョンの状態は
    残存確認が扱い、ここで止めると片付けの途中からの再実行ができなくなるため。

    指定のリージョンが opt-in のときは、認証の確認を有効化の状態の窓口で行う。有効にしていない
    リージョンの窓口では認証の確認が先に落ち、本当の理由（有効化が要る）の代わりに「認証が
    通らない」が出てしまうため。認証の確認はどの窓口で見ても意味が同じなので、opt-in でない
    リージョンは今までどおり指定のリージョンで見る。
    """
    settings, problems = read_settings(ctx.paths)
    region_ok = False
    if settings:
        ctx.region, ctx.name_prefix = settings.region, settings.name_prefix
        region_problems = check_region(settings.region)
        problems += region_problems
        region_ok = not region_problems
    aws_found = _check_aws_cli(ctx, problems)
    _check_terraform(ctx, problems)
    if aws_found and region_ok:
        opt_in = settings.region in SUPPORTED_REGION_LIST.opt_in_regions
        identity_ok = _check_identity(ctx, problems, region=ACCOUNT_API_REGION if opt_in else None)
        if identity_ok and opt_in and check_opt_in:
            _check_opt_in(ctx, settings.region, problems)
    if problems:
        raise PreconditionError(*problems)
    record = ctx.store.load()
    if record:
        mismatch = check_progress_matches(record, settings.name_prefix, settings.region)
        if mismatch:
            raise PreconditionError(*mismatch)
    state = read_state(ctx) if need_state else None
    return Preflight(settings, record, state)


def environment_name(record: Progress | None, state: StateView | None, name_prefix: str) -> str | None:
    """この環境の名前（接頭辞と接尾辞）を、記録か state から求める。どちらにも無ければ None。

    接頭辞だけで代わりにしないのは、接頭辞 lab が別の環境 lab-b-… を数えてしまうため。
    """
    if record and record.get("environmentName"):
        return record.get("environmentName")
    if state and state.suffix:
        return f"{name_prefix}-{state.suffix}"
    return None


def require_environment(record: Progress | None, state: StateView | None, name_prefix: str) -> str | None:
    """環境を特定する。記録も state の接尾辞も無ければ、どの環境か分からないので 2 で止める。

    記録があって名前だけが無い場合は None を返す。名前に接尾辞を持つものはどれも 1 回目の apply が
    作るので、接尾辞が state に無いなら名前の付くものは作られていない（残存 0 と読める）。
    """
    name = environment_name(record, state, name_prefix)
    if name is None and record is None:
        raise PreconditionError(
            "どの環境か分からない: 進み具合の記録が無く、Terraform の state にも名前の接尾辞（random_id.suffix）が無い",
            "立ち上げを回したマシン（verify/ に記録と state があるマシン）で実行する",
        )
    return name


# --- 課金の前の確認とロック -------------------------------------------------------
def confirm(ctx: Context, *, assume_yes: bool, action: str) -> None:
    """課金の対象を作る（消す）前に 1 回だけ人に確かめる。`--yes` で飛ばせる。

    リージョンや接頭辞を取り違えたまま打っても、作り始める前に気づけるようにするため。
    """
    if assume_yes:
        return
    console = ctx.console
    console.say(f"リージョン: {ctx.region}")
    console.say(f"名前の接頭辞: {ctx.name_prefix}")
    console.say(action)
    console.say("続けるなら yes と入力する（--yes を付けるとこの確認を飛ばす）:")
    line = ctx.caller.read_line()
    if line is None or line.strip() != "yes":
        raise Declined("yes が入力されなかったので、何も変えずに終わる")


class RunLock:
    """同時に 2 本の実行が同じ記録を書かないためのロック。排他で作り、終わったら消す。

    作れなかったとき（すでにある）は消さない。動いている別の実行のロックかもしれないため。
    """

    def __init__(self, ctx: Context) -> None:
        self._ctx = ctx
        self._path = ctx.paths.lock

    def __enter__(self) -> "RunLock":
        try:
            descriptor = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            raise PreconditionError(
                f"ロックが残っている: {self._ctx.paths.label(self._path)}",
                "別の実行が動いているか、前の実行が強制終了した。動いている実行が無いことを確かめてから、"
                "このファイルを消して再実行する",
            ) from None
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            started = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(self._ctx.caller.now()))
            json.dump({"command": self._ctx.command, "startedAt": started}, stream)
        self._ctx.caller.restrict(self._path)
        return self

    def __exit__(self, *_exc) -> bool:
        try:
            self._path.unlink()
        except FileNotFoundError:
            pass
        return False


# --- イメージの中身の zip --------------------------------------------------------
# `src/lab-app/Dockerfile` の COPY が使うファイルだけを入れる。Dockerfile 自身もビルドの文脈に要る。
# minimal_kernel.py・__pycache__・*.pyc は COPY されないので入れない（入れると単体テストの後に
# 毎回 cpython-311 の pyc が混ざる）。
ARCHIVE_TOP_FILES = ("Dockerfile", "lab_kernel.py", "tasks.py")
ARCHIVE_DATA_DIR = "data"
ARCHIVE_OBJECT_KEY = "lab-app.zip"


def archive_entries(lab_app: Path) -> list[tuple[str, Path]]:
    """zip に入れる (名前, ファイル) の一覧。名前は `src/lab-app/` からの相対で、区切りは `/`。

    区切りが `\\` だと、Docker のビルドが `data/orders.csv` を見つけられない。
    """
    entries = []
    for name in ARCHIVE_TOP_FILES:
        path = lab_app / name
        if not path.is_file():
            raise StepFailed(f"zip に入れるファイルが無い: src/lab-app/{name}")
        entries.append((name, path))
    data_dir = lab_app / ARCHIVE_DATA_DIR
    for path in sorted(data_dir.rglob("*")) if data_dir.is_dir() else []:
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
            entries.append((path.relative_to(lab_app).as_posix(), path))
    return entries


def build_archive(lab_app: Path, destination: Path) -> list[str]:
    """zip を作り、入れた名前の一覧を返す。zipfile で作るので zip コマンドも PowerShell も要らない。"""
    entries = archive_entries(lab_app)
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, path in entries:
            archive.write(path, arcname=name)
    return [name for name, _ in entries]


# --- 一覧の読み方 ---------------------------------------------------------------
def parse_json_documents(text: str) -> list:
    """AWS CLI の出力を JSON として読む。続けて並んだ複数の JSON（ページごとの出力）も受ける。

    `--output json` では AWS CLI が全ページを 1 つにまとめるが、ページごとに 1 つずつ出す形でも
    数え落とさないよう、並んだ JSON をすべて読む。読めなければ ValueError。
    """
    decoder = json.JSONDecoder()
    documents = []
    index, text = 0, text.strip()
    while index < len(text):
        document, index = decoder.raw_decode(text, index)
        documents.append(document)
        while index < len(text) and text[index].isspace():
            index += 1
    return documents


def list_items(ctx: Context, key: str, *args: str, region: str | None = None) -> list:
    """一覧を取り、全ページの `key` の項目をつなげて返す。取れなければ段の失敗にする。

    取れなかった一覧を 0 件と読むと、消し残しを見落としたまま成功で終わるため。
    """
    result = ctx.aws(*args, region=region)
    if not result.ok:
        raise StepFailed.from_command(result, ctx.log_label())
    try:
        documents = parse_json_documents(result.stdout)
    except ValueError:
        raise StepFailed(f"{result.describe()} の出力を JSON として読めない（{ctx.log_label()}）") from None
    items = []
    for document in documents:
        if isinstance(document, dict):
            items.extend(document.get(key) or [])
    return items


# --- 残存確認 -------------------------------------------------------------------
GLOBAL_REGION = "global"
# Terraform の output の image_name は「<環境の名前>-lab-image」（verify/main.tf）。片付けの後で
# output が読めないときに、記録の環境の名前とイメージ名を行き来するのに使う。
IMAGE_NAME_SUFFIX = "-lab-image"
# 名前で絞る 6 項目。(種類, AWS CLI の副コマンド, 一覧の鍵, 名前の項目, リージョンに依るか)。
# 名前の項目が None の一覧は、名前の文字列そのものが並ぶ。
_NAMED_LISTS = (
    ("lambda", ("lambda", "list-functions"), "Functions", "FunctionName", True),
    ("apigw", ("apigatewayv2", "get-apis"), "Items", "Name", True),
    ("dynamodb", ("dynamodb", "list-tables"), "TableNames", None, True),
    ("scheduler", ("scheduler", "list-schedules"), "Schedules", "Name", True),
    ("s3", ("s3api", "list-buckets"), "Buckets", "Name", False),
    ("iam", ("iam", "list-roles"), "Roles", "RoleName", False),
)
# ロググループは 2 系統ある。Lambda のもの（Terraform が作って destroy が消す）と、イメージの
# ビルドのもの（Terraform の外で作られ、destroy でも消えない）。ビルドのものの名前の形は、
# 2 通りの候補があり、どちらが正しいかを実機で確かめていない。そのため片付けも残存確認も
# 両方の形を見る。verify/runbook.md の片付けの章（残存確認の手で消すコマンドの表）も両方を載せている。
IMAGE_BUILD_LOG_GROUP_BASES = ("/aws/lambda-microvms/", "/aws/lambda/microvms/")
_LAMBDA_LOG_GROUP_BASE = "/aws/lambda/"
_IMAGE_GONE = "DELETED"
_MICROVM_GONE = "TERMINATED"


@dataclass(frozen=True)
class LeftoverCount:
    """残存確認の 1 項目。リージョンに依らない項目（s3・iam）は region が global。"""

    region: str
    kind: str
    count: int


@dataclass(frozen=True)
class EnvironmentView:
    """残存確認がこの環境だけを数えるための 3 つの名前。

    environment_name が None なら、名前に接尾辞を持つものは作られていない（どれも 0）。
    image_arn が None なら、この環境のイメージは作られていないので MicroVM は動きようがない。
    """

    environment_name: str | None
    image_name: str | None
    image_arn: str | None


def _starts_with_environment(name, view: EnvironmentView) -> bool:
    # 後ろに "-" を続けて比べる。接頭辞が同じで接尾辞が違う環境や、lab と lab-b を分けるため
    return isinstance(name, str) and name.startswith(f"{view.environment_name}-")


def _count_named(ctx, view, args, key, field, region) -> int:
    if view.environment_name is None:
        return 0
    items = list_items(ctx, key, *args, region=region)
    names = items if field is None else [item.get(field) for item in items if isinstance(item, dict)]
    return sum(1 for name in names if _starts_with_environment(name, view))


def _count_log_groups(ctx, view, base) -> int:
    if view.environment_name is None:
        return 0
    prefix = f"{base}{view.environment_name}-"
    items = list_items(ctx, "logGroups", "logs", "describe-log-groups", "--log-group-name-prefix", prefix)
    return sum(1 for item in items if str(item.get("logGroupName", "")).startswith(prefix))


def _count_images(ctx, view, region) -> int:
    if view.image_name is None:
        return 0
    items = list_items(ctx, "items", "lambda-microvms", "list-microvm-images", "--name-filter", view.image_name, region=region)
    return sum(1 for item in items if item.get("name") == view.image_name and item.get("state") != _IMAGE_GONE)


def _count_microvms(ctx, view, region) -> int:
    if view.image_arn is None:
        return 0
    items = list_items(ctx, "items", "lambda-microvms", "list-microvms", region=region)
    return sum(1 for item in items if item.get("imageArn") == view.image_arn and item.get("state") != _MICROVM_GONE)


@dataclass(frozen=True)
class LeftoverCheckResult:
    """残存確認の 1 回分の結果。

    skipped_regions は有効でない（disabled・enabling）ので調べなかったリージョン、
    undetermined_regions は有効かどうか判定できなかったリージョン。後者が 1 つでもあれば
    残存確認は失敗で終わる。判定できないまま 0 件と読むと、消し残しを見落としうるため。
    """

    rows: list
    skipped_regions: list
    undetermined_regions: list


# 調べずに飛ばす状態。無効化の途中（disabling）はまだ動いているものがありうるので調べる
_SKIPPED_STATUSES = (OPT_DISABLED, OPT_ENABLING)


def _checked_regions(ctx: Context) -> list[str]:
    """残存確認が調べるリージョン。立ち上げのリージョンと一覧の和で、重複しない。"""
    return list(dict.fromkeys([ctx.region, *SUPPORTED_REGION_LIST.regions]))


def _has_names(view: EnvironmentView) -> bool:
    return any((view.environment_name, view.image_name, view.image_arn))


def _say_unchecked(ctx: Context, skipped: list, undetermined: list) -> None:
    """調べなかったリージョンと判定できなかったリージョンを、それぞれ 1 行で出す。

    数え上げの前に出すのは、後の一覧が途中で落ちても、どのリージョンを見ていないかが残るため。
    出すのはリージョン名と状態の名前と決まった文面の理由だけで、CLI の出力は流さない。
    """
    if skipped:
        names = ", ".join(f"{state.region}（{state.status}）" for state in skipped)
        ctx.console.say(f"有効でないので見なかったリージョン: {names}")
    if undetermined:
        names = ", ".join(f"{state.region}（{state.reason}）" for state in undetermined)
        ctx.console.say(f"有効かどうか判定できなかったリージョン: {names}")


def _count_control_plane(ctx: Context, view: EnvironmentView) -> list[LeftoverCount]:
    """立ち上げのリージョンで数える 8 項目（そのリージョンの 6 項目と global の 2 項目）。"""
    rows = []
    for kind, args, key, field, regional in _NAMED_LISTS:
        count = _count_named(ctx, view, args, key, field, ctx.region)
        rows.append(LeftoverCount(ctx.region if regional else GLOBAL_REGION, kind, count))
    rows.append(LeftoverCount(ctx.region, "loggroup", _count_log_groups(ctx, view, _LAMBDA_LOG_GROUP_BASE)))
    build_logs = sum(_count_log_groups(ctx, view, base) for base in IMAGE_BUILD_LOG_GROUP_BASES)
    rows.append(LeftoverCount(ctx.region, "loggroup-image", build_logs))
    return rows


def _count_global(ctx: Context, view: EnvironmentView, region: str) -> list[LeftoverCount]:
    """global の 2 項目（s3・iam）だけを、渡した窓口のリージョンで数える。"""
    return [
        LeftoverCount(GLOBAL_REGION, kind, _count_named(ctx, view, args, key, field, region))
        for kind, args, key, field, regional in _NAMED_LISTS
        if not regional
    ]


def count_leftovers(ctx: Context, view: EnvironmentView) -> LeftoverCheckResult:
    """リージョンの 6 項目・global の 2 項目と、対応リージョンごとの MicroVM とイメージを数える。

    項目の数は 8 に対応リージョンの数の 2 倍を足したもの。一覧の長さで変わるので、ここには書かない。

    どれもこの環境の名前（またはこの環境のイメージ）で絞る。同じアカウントの別の環境は数えない。

    opt-in のリージョンは、数える前に有効化の状態を 1 回ずつ尋ねる。有効でない（disabled・enabling）
    リージョンと判定できない（unknown）リージョンは、そのリージョンのどの行も一覧を呼ばずに外す。
    有効でないリージョンの一覧は取れず、取れなかった一覧を 0 件と読むと見落とすため。
    立ち上げのリージョンが外れたときは、そのリージョン固有の 6 項目は数えないが、global の s3・iam は
    有効化の状態の窓口で数える。どちらもリージョンに依らない一覧で、立ち上げのリージョンが有効で
    なくなっても、そこで作ったバケットやロールは残りうるため。
    名前が 1 つも無い環境は数えるものが無いので、状態も尋ねない。
    """
    states = []
    if _has_names(view):
        states = [region_opt_state(ctx, region) for region in _checked_regions(ctx)
                  if region in SUPPORTED_REGION_LIST.opt_in_regions]
    skipped = [state for state in states if state.status in _SKIPPED_STATUSES]
    undetermined = [state for state in states if state.status == OPT_UNKNOWN]
    _say_unchecked(ctx, skipped, undetermined)
    passed = {state.region for state in (*skipped, *undetermined)}
    if ctx.region in passed:
        rows = _count_global(ctx, view, ACCOUNT_API_REGION)
    else:
        rows = _count_control_plane(ctx, view)
    for region in SUPPORTED_REGION_LIST.regions:
        if region in passed:
            continue
        rows.append(LeftoverCount(region, "microvm", _count_microvms(ctx, view, region)))
        rows.append(LeftoverCount(region, "image", _count_images(ctx, view, region)))
    return LeftoverCheckResult(rows, skipped, undetermined)


def report_leftovers(ctx: Context, result: LeftoverCheckResult) -> bool:
    """結果を出す。残りも判定できないリージョンも無ければ `leftovers=0` を出して True。

    残りがあれば項目ごとに 1 行を出して False。判定できないリージョンがあるときも False で、
    そのリージョンの名前と理由は数え上げの前に標準エラーへ出してある。名前・ARN・ID は出さない。
    手で消すときに要る名前は、runbook の残存確認の節にある手で消すコマンドの表から引く。
    """
    passed = {state.region for state in (*result.skipped_regions, *result.undetermined_regions)}
    seen = [region for region in _checked_regions(ctx) if region not in passed]
    if ctx.region in passed:
        note = f"s3・iam はリージョンに依らない {GLOBAL_REGION}。立ち上げのリージョンを見なかったので {ACCOUNT_API_REGION} の窓口で見た"
    else:
        note = f"s3・iam はリージョンに依らない {GLOBAL_REGION}"
    ctx.console.say(f"残存確認で見たリージョン: {', '.join(seen)}（{note}）")
    leftovers = [row for row in result.rows if row.count]
    for row in leftovers:
        ctx.console.emit(f"leftover\t{row.region}\t{row.kind}\t{row.count}")
    if leftovers or result.undetermined_regions:
        return False
    ctx.console.emit("leftovers=0")
    return True


# --- 段の進め方 -----------------------------------------------------------------
@dataclass(frozen=True)
class Step:
    """段 1 つ。slug が記録の印の名前、label が端末に出す名前。"""

    slug: str
    label: str
    action: object


def run_steps(ctx: Context, kind: str, steps: tuple) -> None:
    """段を順に進める。印のある段は飛ばし、成功した段の印はすぐ記録に足す。

    印を足すのは段の操作が成功した直後だけ。途中で止まった段は印が無いので、再実行でやり直す。
    """
    for number, step in enumerate(steps, start=1):
        ctx.at(number, step.label, step.slug)
        if ctx.record.has(kind, step.slug):
            ctx.console.say(f"{ctx.where()}（済み・飛ばす）")
            continue
        ctx.console.say(ctx.where())
        step.action(ctx)
        ctx.mark(kind, step.slug)


def require_ok(ctx: Context, result: CommandResult, *extra: str) -> CommandResult:
    if not result.ok:
        raise StepFailed.from_command(result, ctx.log_label(), *extra)
    return result


def parse_json_output(ctx: Context, result: CommandResult) -> dict:
    """子プロセスの標準出力を 1 つの JSON のオブジェクトとして読む。"""
    try:
        document = json.loads(result.stdout or "{}")
    except ValueError:
        document = None
    if not isinstance(document, dict):
        raise StepFailed(f"{result.describe()} の出力を JSON として読めない（{ctx.log_label()}）")
    return document


def read_outputs(ctx: Context) -> dict:
    """`terraform output -json` を {名前: 値} にする。state に output が無ければ空。"""
    result = require_ok(ctx, ctx.terraform("output", "-json", "-no-color"))
    return {
        name: entry.get("value")
        for name, entry in parse_json_output(ctx, result).items()
        if isinstance(entry, dict)
    }


def recorded_outputs(outputs: dict) -> dict:
    return {name: outputs[name] for name in RECORDED_OUTPUTS if outputs.get(name)}


def environment_from_image_name(image_name: str | None) -> str | None:
    """output の image_name から環境の名前（接頭辞と接尾辞）を求める。形が違えば None。"""
    if isinstance(image_name, str) and image_name.endswith(IMAGE_NAME_SUFFIX):
        return image_name[: -len(IMAGE_NAME_SUFFIX)] or None
    return None


# --- イメージの操作 -------------------------------------------------------------
IMAGE_POLL_SECONDS = 15
IMAGE_CREATE_TIMEOUT_SECONDS = 30 * 60
IMAGE_DELETE_TIMEOUT_SECONDS = 10 * 60
IMAGE_READY = ("CREATED", "UPDATED")
IMAGE_PENDING = ("CREATING", "UPDATING")
NOT_FOUND = "ResourceNotFoundException"


def get_image_state(ctx: Context, image_arn: str) -> str | None:
    """イメージの状態。無ければ None（人が消した・消し終わった）。"""
    result = ctx.aws("lambda-microvms", "get-microvm-image", "--image-identifier", image_arn)
    if not result.ok and result.mentions(NOT_FOUND):
        return None
    require_ok(ctx, result)
    return parse_json_output(ctx, result).get("state")


def find_image(ctx: Context, image_name: str) -> dict | None:
    """このリージョンで名前がちょうど一致し、消えていないイメージ。無ければ None。"""
    for item in list_items(ctx, "items", "lambda-microvms", "list-microvm-images", "--name-filter", image_name):
        if item.get("name") == image_name and item.get("state") != _IMAGE_GONE:
            return item
    return None


def wait_image_gone(ctx: Context, image_arn: str) -> None:
    """イメージが消えるのを 15 秒ごとに見て、10 分で打ち切る。"""
    deadline = ctx.caller.now() + IMAGE_DELETE_TIMEOUT_SECONDS
    while True:
        state = get_image_state(ctx, image_arn)
        if state in (None, _IMAGE_GONE):
            return
        if state == "DELETE_FAILED":
            raise StepFailed(
                "イメージの削除が DELETE_FAILED で止まった",
                "コンソールか get-microvm-image で状態を確かめ、消せない理由を取り除いてから再実行する",
            )
        if ctx.caller.now() >= deadline:
            raise StepFailed("10 分たってもイメージが消えない。もう一度実行すれば消えるのを待ち直す")
        ctx.caller.sleep(IMAGE_POLL_SECONDS)


def delete_image_and_wait(ctx: Context, image_arn: str) -> None:
    """イメージを消して、消えるのを待つ。すでに無ければ成功とみなす。

    削除の依頼が断られても、すでに削除の途中（DELETING）なら待てばよいので、状態を見てから決める。
    """
    result = ctx.aws("lambda-microvms", "delete-microvm-image", "--image-identifier", image_arn)
    if not result.ok and not result.mentions(NOT_FOUND):
        if get_image_state(ctx, image_arn) not in (None, _IMAGE_GONE, "DELETING"):
            raise StepFailed.from_command(result, ctx.log_label())
    wait_image_gone(ctx, image_arn)


# --- codes 表の講師の行 ----------------------------------------------------------
INSTRUCTOR_CODE_PREFIX = "inst-"
INSTRUCTOR_CODE_HEX_BYTES = 3


def instructor_row(code: str) -> str:
    """codes 表に書く講師の行。code と role の 2 項目だけで、labId は持たない。

    認可の判定は role だけを見る（受講者とカーネルの行だけが labId を持つ）。
    """
    return json.dumps({"code": {"S": code}, "role": {"S": "instructor"}})


def delete_code_row(ctx: Context, table: str, code: str, *, table_may_be_gone: bool = False) -> None:
    """codes 表から 1 行を消す。行が無くても成功（DynamoDB の削除は無い行でも成功する）。"""
    result = ctx.aws("dynamodb", "delete-item", "--table-name", table, "--key", json.dumps({"code": {"S": code}}))
    if result.ok or (table_may_be_gone and result.mentions(NOT_FOUND)):
        return
    raise StepFailed.from_command(result, ctx.log_label())


# --- 入口 ---------------------------------------------------------------------
class ArgumentParser(argparse.ArgumentParser):
    """引数の誤りで sys.exit せず、入口の例外の枠に戻す（終了コード 2 で同じ書き方にそろえる）。"""

    def error(self, message):
        raise PreconditionError(f"引数: {message}")


def _say_log_and_rerun(ctx: Context) -> None:
    log = ctx.caller.log_path(ctx.slug)
    if log.exists():
        ctx.console.say(
            f"  ログ: {ctx.paths.label(log)}（人に見せる前に python3 scripts/secret_scan.py verify/.bootstrap-logs を掛ける）"
        )
    ctx.console.say("  同じコマンドをもう一度実行すれば、済んだ段を飛ばして続きから進む")


def run_main(ctx: Context, body) -> int:
    """入口の例外の枠。どの終わり方でも終了コードは 0・1・2 のどれかで、traceback は端末に出さない。

    traceback は値（ARN や講師コード）を含みうるので、置き換えを通して手元のログにだけ書く。
    ロックは body の中の with が、どの終わり方でも消す。
    """
    console = ctx.console
    try:
        return body()
    except PreconditionError as error:
        if ctx.slug != "preflight":
            console.say(f"stopped at {ctx.where()}")
        for line in error.lines:
            console.say(f"precondition failed: {line}")
        console.say("直してから、同じコマンドをもう一度実行する")
        return EXIT_PRECONDITION
    except Declined as error:
        for line in error.lines:
            console.say(line)
        return EXIT_STOPPED
    except StepFailed as error:
        console.say(f"stopped at {ctx.where()}")
        for line in error.lines:
            console.say(f"  {line}")
        _say_log_and_rerun(ctx)
        return EXIT_STOPPED
    except KeyboardInterrupt:
        _log_quietly(ctx, "interrupted\n")
        console.say(f"interrupted at {ctx.where()}")
        console.say("  同じコマンドをもう一度実行すれば、済んだ段を飛ばして続きから進む")
        return EXIT_STOPPED
    except Exception:  # 入口でだけ全部を受ける。上の docstring の理由
        _log_quietly(ctx, traceback.format_exc())
        console.say(f"internal error at {ctx.where()}")
        return EXIT_STOPPED


def _log_quietly(ctx: Context, text: str) -> None:
    # ログが書けなくても、終了コードと 1 行の案内は必ず返す
    try:
        ctx.caller.log(ctx.slug, text)
    except OSError:
        pass


def make_context(command: str, total: int, *, caller: Caller | None, paths: Paths | None) -> Context:
    """スクリプトの入口が使う文脈。単体テストは caller と paths を渡して差し替える。"""
    paths = paths or Paths(REPO_ROOT)
    console = Console(sys.stdout, sys.stderr)
    caller = caller or Caller(paths.log_dir, say=console.say)
    return Context(paths=paths, caller=caller, console=console, command=command, total=total)


def prepare_streams() -> None:
    """出力の文字コードで表せない文字があっても、書き出しで想定外の例外にしない。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(errors="backslashreplace")
