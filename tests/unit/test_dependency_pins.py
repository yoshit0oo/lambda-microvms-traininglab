"""依存の一覧 2 本と、文面がずれやすい 3 か所を縛る。

`app/requirements.txt`（ローカル試作）と `requirements-dev.txt`（単体テスト）は、公開後に
他の講師が `pip install -r` でそのまま使う。版を書かないと、入れた日によって pandas の
メジャー版が変わり、本番のイメージ（`src/lab-app/Dockerfile`）と違う組み合わせで動く。
固定するのは直接の依存だけで、間接の依存（numpy・Werkzeug・botocore など）は書かない。
本番のイメージも直接の依存しか固定していないので、ローカルだけ間接の依存を縛ると、
かえって本番とずれる。

一覧のコメントを ASCII に限るのは、Windows の pip が既定のコードページ（cp932）で
ファイルを読むことがあり、日本語のコメントが読めずに止まる場面があるため。

版の比較の正は `src/lab-app/Dockerfile` の `pip install` 行で、このテストには版の数字を
直書きしない。本番のイメージの版を上げたら、一覧とのずれをこのテストが知らせる。

ほかに 2 つ、手で直すと片方だけになりやすい文面を見る。

- `app/kernel/tasks.py` と `src/lab-app/tasks.py` は、docstring 以外が同じ課題定義と
  採点コードで、片方を直したら同じ変更でもう片方も直す約束がある。docstring の外が
  ずれたら落とす。どちらの docstring も、正解データを作るスクリプトを repo の直下からの
  実在するパスで書いていることも確かめる
- SPA のログイン欄の入力例は、受講者コードと講師コードの桁（`lab-`・`inst-` と 6 桁）に
  合わせる。例の文字は 16 進に使わない `x` で書くので、秘匿値の検査には当たらない

repo の中のファイルを読むだけで、ネットワーク・pip・subprocess を使わない。カバレッジの
母数（`pyproject.toml` の `include`）にも何も足さない。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

# `<repo>/tests/unit/test_dependency_pins.py` → parents[2] が
# `lambda-microvms-traininglab/`。`test_coverage_scope.py` と同じ数え方で、
# 呼び出し元の作業ディレクトリに依存させない。
_REPO_ROOT = Path(__file__).resolve().parents[2]
_APP_REQUIREMENTS = _REPO_ROOT / "app" / "requirements.txt"
_DEV_REQUIREMENTS = _REPO_ROOT / "requirements-dev.txt"
_DOCKERFILE = _REPO_ROOT / "src" / "lab-app" / "Dockerfile"
_TASKS_LOCAL = _REPO_ROOT / "app" / "kernel" / "tasks.py"
_TASKS_IMAGE = _REPO_ROOT / "src" / "lab-app" / "tasks.py"
_SPA = _REPO_ROOT / "src" / "orchestrator" / "index.html"

# 正解データを作るスクリプトの、repo の直下からのパス。docstring がこの形で書くことを縛る。
_GENERATOR = "app/data/generate_dataset.py"

# 一覧の 1 行の形。`名前==版` だけを許し、範囲指定（>=・~=）・無指定・環境マーカー・
# 行末のコメント・オプション（-r など）はどれも当たらない。版の側に `=` や空白を
# 許さないので、`==` が 2 つある行も落ちる。
_PIN_LINE = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)==(?P<version>[A-Za-z0-9][A-Za-z0-9.+!_-]*)$")

# Dockerfile の `pip install` の続きの行（`      flask==3.0.3 \`）から名前と版を取る。
_DOCKERFILE_PIN = re.compile(r"^\s*(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)==(?P<version>[^\s\\]+)\s*\\?\s*$")

# 各一覧が直接の依存として持つ名前。足すのも消すのも、このテストを直す変更として表に出す。
_EXPECTED_APP = ["flask", "flask-sock", "matplotlib", "pandas", "websockets"]
_EXPECTED_DEV = ["boto3", "flask", "pytest", "pytest-cov", "simple-websocket"]


def _normalize(name: str) -> str:
    """pip と同じく、大文字小文字と `_`・`.`・`-` の違いを同じ名前として扱う。"""
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirement_lines(path: Path) -> list[str]:
    """コメントでも空行でもない行を、前後の空白を落として返す。"""
    lines = []
    for raw in path.read_text(encoding="ascii").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            lines.append(line)
    return lines


def _pins(path: Path) -> dict[str, str]:
    """一覧を `{正規化した名前: 版}` にする。形の崩れた行は別のテストが落とす。"""
    pins = {}
    for line in _requirement_lines(path):
        matched = _PIN_LINE.match(line)
        assert matched, f"{path.name} に `名前==版` でない行がある: {line!r}"
        pins[_normalize(matched.group("name"))] = matched.group("version")
    return pins


def _dockerfile_pins() -> dict[str, str]:
    pins = {}
    for line in _DOCKERFILE.read_text(encoding="utf-8").splitlines():
        matched = _DOCKERFILE_PIN.match(line)
        if matched:
            pins[_normalize(matched.group("name"))] = matched.group("version")
    # 1 つも取れないまま比較すると、書式の変化に気づかず別の理由で落ちて読み違える。
    assert pins, f"{_DOCKERFILE} の pip install 行から `名前==版` を 1 つも読めない"
    return pins


def _body_without_docstring(path: Path) -> tuple[str | None, str]:
    """先頭の docstring と、それを除いたモジュールの中身の dump を返す。

    `ast.dump` は既定で行番号を含めないので、docstring の行数が 2 本で違っても、
    その後ろのコードが同じなら同じ文字列になる。
    """
    module = ast.parse(path.read_text(encoding="utf-8"))
    docstring = ast.get_docstring(module, clean=False)
    body = module.body
    if docstring is not None:
        body = body[1:]
    return docstring, ast.dump(ast.Module(body=body, type_ignores=[]))


def test_requirement_files_are_ascii_only():
    """2 本の一覧の全バイトが ASCII。日本語のコメントがあると cp932 の pip で止まりうる。"""
    for path in (_APP_REQUIREMENTS, _DEV_REQUIREMENTS):
        data = path.read_bytes()
        non_ascii = sorted({byte for byte in data if byte > 0x7F})
        assert not non_ascii, (
            f"{path.relative_to(_REPO_ROOT).as_posix()} に ASCII でないバイトがある"
            f"（{len(non_ascii)} 種）。コメントは英語で書く"
        )


def test_requirement_lines_are_exact_pins():
    """コメントでも空行でもない行は、すべて `名前==版` の 1 つだけ。"""
    # 判定の正規表現が緩むと、このテストは何でも通してしまう。崩れた行を確かに
    # 弾くことを、実物のファイルを見る前に確かめておく。
    for bad in (
        "flask",
        "flask>=3.0",
        "flask~=3.0",
        "flask==3.0.3 # pinned",
        'flask==3.0.3; python_version < "3.13"',
        "flask==3.0.3==3.1.0",
        "-r other.txt",
    ):
        assert not _PIN_LINE.match(bad), f"判定が緩い: {bad!r} を通してしまう"
    assert _PIN_LINE.match("flask-sock==0.7.0")

    for path in (_APP_REQUIREMENTS, _DEV_REQUIREMENTS):
        lines = _requirement_lines(path)
        assert lines, f"{path.name} に依存の行が 1 つも無い"
        bad_lines = [line for line in lines if not _PIN_LINE.match(line)]
        assert not bad_lines, (
            f"{path.relative_to(_REPO_ROOT).as_posix()} に `名前==版` でない行がある: "
            + ", ".join(repr(line) for line in bad_lines)
        )


def test_requirement_files_list_only_direct_dependencies():
    """各一覧の名前が直接の依存 5 つと一致する。間接の依存も重複も無い。"""
    for path, expected in (
        (_APP_REQUIREMENTS, _EXPECTED_APP),
        (_DEV_REQUIREMENTS, _EXPECTED_DEV),
    ):
        names = sorted(
            _normalize(_PIN_LINE.match(line).group("name"))
            for line in _requirement_lines(path)
            if _PIN_LINE.match(line)
        )
        # 並べた list で比べるので、同じ名前が 2 行あっても落ちる。
        assert names == expected, (
            f"{path.relative_to(_REPO_ROOT).as_posix()} の依存が想定と違う"
            f"（想定 {expected}、実際 {names}）。間接の依存は書かない"
        )


def test_app_requirements_match_production_image_for_data_libraries():
    """ローカル試作の pandas と matplotlib は、本番のイメージと同じ版。

    受講者が書いたコードを採点する部分は pandas の振る舞いに頼るので、ローカルの
    確かめと本番でメジャー版が違うと、ローカルで通った解答が本番で落ちうる。
    """
    app = _pins(_APP_REQUIREMENTS)
    image = _dockerfile_pins()
    for name in ("pandas", "matplotlib"):
        assert name in image, f"{_DOCKERFILE.name} に {name} の固定が無い"
        assert app.get(name) == image[name], (
            f"app/requirements.txt の {name} が本番のイメージと違う"
            f"（一覧 {app.get(name)}、Dockerfile {image[name]}）"
        )


def test_dev_requirements_match_production_image_for_web_libraries():
    """単体テストの flask と simple-websocket は、本番のイメージと同じ版。

    単体テストが読み込む `src/lab-app/lab_kernel.py` は本番のイメージで動くコードなので、
    テストもイメージと同じ版の上で回す。ローカル試作の flask（`app/requirements.txt`）とは
    版が違ってよい。
    """
    dev = _pins(_DEV_REQUIREMENTS)
    image = _dockerfile_pins()
    for name in ("flask", "simple-websocket"):
        assert name in image, f"{_DOCKERFILE.name} に {name} の固定が無い"
        assert dev.get(name) == image[name], (
            f"requirements-dev.txt の {name} が本番のイメージと違う"
            f"（一覧 {dev.get(name)}、Dockerfile {image[name]}）"
        )


def test_tasks_modules_differ_only_in_docstring():
    """2 本の tasks.py は docstring の外が同じで、どちらも生成のスクリプトを実在のパスで書く。"""
    local_doc, local_body = _body_without_docstring(_TASKS_LOCAL)
    image_doc, image_body = _body_without_docstring(_TASKS_IMAGE)

    assert local_body == image_body, (
        "app/kernel/tasks.py と src/lab-app/tasks.py の docstring の外がずれている。"
        "片方を直したら同じ変更でもう片方も直す"
    )

    assert (_REPO_ROOT / _GENERATOR).is_file(), f"{_GENERATOR} が実在しない"
    for path, docstring in ((_TASKS_LOCAL, local_doc), (_TASKS_IMAGE, image_doc)):
        rel = path.relative_to(_REPO_ROOT).as_posix()
        assert docstring, f"{rel} に先頭の docstring が無い"
        assert _GENERATOR in docstring, (
            f"{rel} の docstring が、正解データを作るスクリプトを {_GENERATOR} で書いていない"
        )


def test_login_placeholder_matches_code_shape():
    """ログイン欄の入力例が `lab-` と x 6 個、`inst-` と x 6 個の形。

    文言全体は縛らない。縛るのは、例の桁が配布するコードの桁と合っていることだけ。
    """
    html = _SPA.read_text(encoding="utf-8")
    tag = re.search(r'<input\b[^>]*\bid="input-code"[^>]*>', html)
    assert tag, "index.html に id=\"input-code\" の input が無い"
    placeholder = re.search(r'\bplaceholder="([^"]*)"', tag.group(0))
    assert placeholder, "ログイン欄に placeholder が無い"
    text = placeholder.group(1)

    # x の数がちょうど 6 個であることを、前後に x や英数字が続かないことで縛る。
    trainee = re.compile(r"(?<![\w-])lab-x{6}(?![\w])")
    instructor = re.compile(r"(?<![\w-])inst-x{6}(?![\w])")
    # 判定が緩むと桁のずれを見逃すので、直す前の 4 桁の例を弾くことを先に確かめる。
    assert not trainee.search("lab-xxxx") and not instructor.search("inst-xxxxxxx")

    assert trainee.search(text), f"受講者コードの例が lab- と x 6 個の形でない: {text!r}"
    assert instructor.search(text), f"講師コードの例が inst- と x 6 個の形でない: {text!r}"
