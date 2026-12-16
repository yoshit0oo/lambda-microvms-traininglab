"""単体テストの共通の前準備。

この repo の Lambda ハンドラは 3 本とも `index.py` という同じファイル名で、しかも
**import した瞬間に** 環境変数を引き boto3 クライアントを作る。そのため普通の
`import` は使えず、ここで次の 3 つを先回りして用意する。

1. 環境変数（この conftest のモジュール本体で設定する。fixture では遅すぎる）
2. `lambda-microvms` の botocore サービスモデルの読み込み先（`AWS_DATA_PATH`）
3. `importlib` で名前を分けてモジュールを読むヘルパ

実 AWS には一切出ない。boto3 の止め方は botocore Stubber 一本化で、`moto` は使わない
（`project.md` の Mandated）。ダミーの資格情報を置くのは、実資格情報を拾いに行かせない
ためである。
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
import tempfile
import types
from pathlib import Path

import pytest

# `<repo>/tests/unit/conftest.py` → parents[2] が `lambda-microvms-traininglab/`
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC = _REPO_ROOT / "src"
_LAB_APP = _SRC / "lab-app"

# --- 環境変数 ---------------------------------------------------------------
# src/orchestrator/index.py は os.environ["TABLE_NAME"] 等を **モジュールの本体** で
# 引く。fixture の中で設定すると import の方が先に走るので間に合わない。conftest は
# テストの収集より前に読まれるので、ここが最も早い置き場所になる。
os.environ.setdefault("AWS_DEFAULT_REGION", "ap-northeast-1")
os.environ.setdefault("AWS_REGION", "ap-northeast-1")
# 実資格情報を拾いに行かせないためのダミー。実在の値ではない。
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_SESSION_TOKEN", "testing")
# 共有の設定ファイルを読みに行かせない（開発機の profile に左右されないため）。
os.environ.setdefault("AWS_CONFIG_FILE", os.devnull)
os.environ.setdefault("AWS_SHARED_CREDENTIALS_FILE", os.devnull)
os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")

os.environ["TABLE_NAME"] = "traininglab-test-labs"
os.environ["CODES_TABLE"] = "traininglab-test-codes"
os.environ["PROGRESS_TABLE"] = "traininglab-test-progress"
# 進捗バーの分母。実機では verify/main.tf の local.task_ids が src/lab-app/tasks.py の
# ORDER を読んで渡す。テストでも**同じ出どころから導く**（値を書き写さない）。ここで
# 固定値を書くと、ORDER が変わってもテストだけ古い並びで通り続ける。
os.environ["TASK_IDS"] = ",".join(
    json.loads(
        re.search(
            r"ORDER\s*=\s*(\[[^\]]*\])", (_LAB_APP / "tasks.py").read_text(encoding="utf-8")
        ).group(1)
    )
)
os.environ["IMAGE_IDENTIFIER"] = "traininglab-test-image"
# account id はすべて 0 のダミー。実機の account id / ARN はテストコードに書かない
# （`project.md` の Forbidden）。
os.environ["EXECUTION_ROLE_ARN"] = "arn:aws:iam::000000000000:role/traininglab-test-exec"
os.environ["INGRESS_CONNECTOR_ARN"] = (
    "arn:aws:lambda:ap-northeast-1:000000000000:network-connector/traininglab-test-ingress"
)
os.environ["EGRESS_CONNECTOR_ARN"] = (
    "arn:aws:lambda:ap-northeast-1:000000000000:network-connector/traininglab-test-egress"
)
os.environ.setdefault("API_ENDPOINT", "https://control-plane.test.invalid")

# --- botocore サービスモデル -------------------------------------------------
# `lambda-microvms` は新しいサービスで、botocore の版によっては同梱されていない。
# repo が抱えているサービスモデルを AWS_DATA_PATH で読ませないと、
# boto3.client("lambda-microvms") の **生成そのもの** が失敗する（team.md）。
_BOTOCORE_MODELS = _SRC / "orchestrator" / "botocore-models"
_existing_data_path = os.environ.get("AWS_DATA_PATH", "")
if str(_BOTOCORE_MODELS) not in _existing_data_path.split(os.pathsep):
    os.environ["AWS_DATA_PATH"] = (
        os.pathsep.join([str(_BOTOCORE_MODELS), _existing_data_path])
        if _existing_data_path
        else str(_BOTOCORE_MODELS)
    )


# --- モジュールを名前を分けて読むヘルパ --------------------------------------
def _load_module(alias: str, path: Path) -> types.ModuleType:
    """`path` のファイルを `alias` という名前で読み込む。

    ハンドラは 3 本とも `index.py` なので、普通に import すると名前がぶつかる。
    `importlib` で別名を付けて読むことで 3 本を同じセッションに同居させる。
    `src/orchestrator/index.py` は import 時に同ディレクトリの `index.html` も読むが、
    実ファイルのパスから読むのでそこは素通りする。
    """
    spec = importlib.util.spec_from_file_location(alias, path)
    if spec is None or spec.loader is None:  # pragma: no cover - 構成ミスのときだけ
        raise RuntimeError(f"モジュールを読み込めない: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[alias] = module
    spec.loader.exec_module(module)
    return module


def _install_heavy_lib_stubs() -> None:
    """`lab_kernel` が import 時に別スレッドで読む pandas / matplotlib を空で差し替える。

    この単位のテストはどちらにも依存しない（team.md の Testing Posture）。本物を
    ローカルに要求すると導入の敷居が上がるうえ、入っていないとスレッドが
    ModuleNotFoundError で落ちて、テスト出力に無関係な traceback が混ざる。
    """
    if "pandas" not in sys.modules:
        sys.modules["pandas"] = types.ModuleType("pandas")
    if "matplotlib" not in sys.modules:
        mpl = types.ModuleType("matplotlib")
        mpl.use = lambda backend: None  # type: ignore[attr-defined]
        pyplot = types.ModuleType("matplotlib.pyplot")
        mpl.pyplot = pyplot  # type: ignore[attr-defined]
        sys.modules["matplotlib"] = mpl
        sys.modules["matplotlib.pyplot"] = pyplot


# --- fixture ----------------------------------------------------------------
@pytest.fixture(scope="session")
def orchestrator() -> types.ModuleType:
    """`src/orchestrator/index.py`（制御プレーン本体）。"""
    return _load_module("traininglab_orchestrator_index", _SRC / "orchestrator" / "index.py")


@pytest.fixture(scope="session")
def authorizer() -> types.ModuleType:
    """`src/authorizer/index.py`（配布コードの判定器）。"""
    return _load_module("traininglab_authorizer_index", _SRC / "authorizer" / "index.py")


@pytest.fixture(scope="session")
def reaper() -> types.ModuleType:
    """`src/reaper/index.py`（ttl 超過の掃除と台帳の自己修復）。

    orchestrator と同じく import 時に環境変数（`TABLE_NAME` / `CODES_TABLE` /
    `PROGRESS_TABLE`）を引き `lambda-microvms` クライアントを作る。どちらもこの
    conftest のモジュール本体で用意済みなので、ここでは読むだけ。
    """
    return _load_module("traininglab_reaper_index", _SRC / "reaper" / "index.py")


@pytest.fixture(scope="session")
def lab_kernel() -> types.ModuleType:
    """`src/lab-app/lab_kernel.py`（MicroVM 内の教材アプリ）。"""
    _install_heavy_lib_stubs()
    # lab_kernel は `import tasks` するので、同じディレクトリを探索先に足す。
    if str(_LAB_APP) not in sys.path:
        sys.path.insert(0, str(_LAB_APP))
    # DATA_DIR は reference_answers.json の読み込み先。OUTPUT_DIR は import 時に
    # os.makedirs されるので、既定の /tmp ではなく OS の一時領域へ向ける。
    os.environ.setdefault("DATA_DIR", str(_LAB_APP / "data"))
    os.environ.setdefault(
        "OUTPUT_DIR", str(Path(tempfile.gettempdir()) / "traininglab-unit-output")
    )
    return _load_module("traininglab_lab_kernel", _LAB_APP / "lab_kernel.py")


class FakeLambdaContext:
    """Lambda の実行文脈の代替。残り時間だけを持つ。実時間は待たない。"""

    def __init__(self, remaining_millis: int) -> None:
        self._remaining_millis = remaining_millis

    def get_remaining_time_in_millis(self) -> int:
        return self._remaining_millis


@pytest.fixture
def lambda_context():
    """残りミリ秒を指定して実行文脈の代替を作る。既定は 5 分（十分に余裕がある）。"""

    def _make(remaining_millis: int = 300_000) -> FakeLambdaContext:
        return FakeLambdaContext(remaining_millis)

    return _make
