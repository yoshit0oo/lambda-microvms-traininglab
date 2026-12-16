"""カバレッジの母数の見張り。

このテストが見張るのは**合否判定の意味**である。`pyproject.toml` の
`[tool.coverage.run] include` は母数をファイル名の列挙で固定しているので、`src/` に
新しいモジュールが増えても、母数の 1 本が改名・削除されても、**カバレッジの数字は
下がらず黙って通る**。CI が無く merge の合格基準が人が叩いた出力であるこの repo では
（`team.md` Deployment）、気づく機会はその 1 回しかない。だから「母数が動いたこと」
だけは仕組みで落とす（U6 の NFR Design `reliability-design.md` の Q2=B）。

突き合わせるのは 3 つ。

1. `pyproject.toml` の `[tool.coverage.run] include` の一覧（母数）
2. 同じファイルの `# coverage-scope-exclude:` コメントの一覧（意図的に外したもの）
3. `src/**/*.py` と `scripts/**/*.py` の実在ファイル

1 と 2 の和集合が 3 と一致しなければ落ちる。どちらに振るか（母数に入れるか、理由を
書いて外すか）は**人が決める**ので、このテストは「気づくこと」までしか持たない。

`scripts/` も見張るのは、母数に `scripts/` のファイル（公開の門を担う `scripts/secret_scan.py`
と、立ち上げ・片付けのスクリプト 3 本）が入っているため。`src/` だけを見張ると、`scripts/` に
共有のモジュールが増えても列挙から漏れたまま気づけず、80% の判定から黙って外れる。立ち上げと
片付けは見落としが消し忘れ（課金）に直結するので、人の承認を経て `src/` と同じ扱いにした。

「母数にあるのに実在しない」の確かめは、見張る一覧ではなくリポジトリ直下からのパスで行う。
母数がどのディレクトリにあっても、改名・削除だけを拾えるようにするため。

実 AWS にも重い依存（pandas / matplotlib）にも触らない。読むのは設定ファイルの
テキストと `src/`・`scripts/` のファイル一覧だけで、boto3 のクライアントを 1 つも作らない。
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

# `<repo>/tests/unit/test_coverage_scope.py` → parents[2] が
# `lambda-microvms-traininglab/`。conftest.py の `_REPO_ROOT` と同じ数え方。
_REPO_ROOT = Path(__file__).resolve().parents[2]
_PYPROJECT = _REPO_ROOT / "pyproject.toml"
# 見張るディレクトリ。母数のファイルを持つディレクトリをすべて挙げる（docstring の理由）
_WATCHED = (_REPO_ROOT / "src", _REPO_ROOT / "scripts")

# `pyproject.toml` が母数から外したものを書く行の書式。omit ではなくコメントで持つ
# 理由（なぜ外したのかを残す）は `pyproject.toml` 側に書いた。パスのあとは理由の
# 自由記述なので、ここではパスだけを取る。
_EXCLUDE_MARKER = re.compile(r"^#\s*coverage-scope-exclude:\s*(\S+)")


def _declared_denominator() -> list[str]:
    """`[tool.coverage.run] include` を、リポジトリ直下からの相対パスの一覧にする。

    設定側は作業ディレクトリに依存させないため `*/src/...` の形で書いてある
    （`pyproject.toml` のコメント）。先頭の `*/` だけを落として比較の形を揃える。
    """
    config = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))
    patterns = config["tool"]["coverage"]["run"]["include"]
    return [pattern.removeprefix("*/") for pattern in patterns]


def _declared_exclusions() -> list[str]:
    """`# coverage-scope-exclude:` 行から、母数から意図的に外したパスを取る。"""
    paths = []
    for line in _PYPROJECT.read_text(encoding="utf-8").splitlines():
        matched = _EXCLUDE_MARKER.match(line.strip())
        if matched:
            paths.append(matched.group(1))
    return paths


def _actual_source_files() -> list[str]:
    """`src/**/*.py` と `scripts/**/*.py` の実在ファイルを、リポジトリ直下からの相対パスで列挙する。

    区切りは POSIX 形式に揃える。設定ファイル側が `/` で書いているので、Windows で
    回したときに `\\` と混ざらないようにする。
    """
    return sorted(
        path.relative_to(_REPO_ROOT).as_posix()
        for directory in _WATCHED
        for path in directory.rglob("*.py")
    )


def test_coverage_scope_covers_every_src_module():
    """`src/` と `scripts/` の全 `.py` が、母数の列挙か除外の一覧のどちらかに必ず現れる。

    落ちる場面は 3 つで、どれも「母数が黙って動いた」ことを指す。

    - `src/` か `scripts/` に新しいモジュールが増え、どちらの一覧にも無い
    - 一覧にあるのに実在しない（改名・削除で `include` のパターンが当たらなくなった）
    - 除外の一覧にあるものが消えた（一覧を直す合図）
    """
    denominator = _declared_denominator()
    exclusions = _declared_exclusions()
    actual = _actual_source_files()

    # 除外の一覧が空のまま通ると、「外す」と書く約束そのものが効かなくなる。
    # 書式（`# coverage-scope-exclude:`）を壊した場合もここで落ちる。
    assert exclusions, (
        f"{_PYPROJECT.name} に `# coverage-scope-exclude:` 行が 1 つも無い。"
        "母数から外すものの一覧を書く書式が壊れている可能性がある"
    )

    declared = set(denominator) | set(exclusions)

    unlisted = [path for path in actual if path not in declared]
    assert not unlisted, (
        "src/ か scripts/ に母数の列挙にも除外の一覧にも無いファイルがある: "
        + ", ".join(unlisted)
        + f"。{_PYPROJECT.name} の [tool.coverage.run] include に足すか、"
        "`# coverage-scope-exclude: <パス> — <理由>` の行で外す理由を書く"
    )

    actual_set = set(actual)
    # 実在はリポジトリ直下から確かめる（docstring の理由）
    missing_from_denominator = [
        path for path in denominator if not (_REPO_ROOT / path).is_file()
    ]
    assert not missing_from_denominator, (
        "母数の列挙（[tool.coverage.run] include）にあるのに実在しないファイルがある: "
        + ", ".join(missing_from_denominator)
        + "。改名・削除されると include のパターンが当たらず、母数が黙って縮む"
    )

    missing_from_exclusions = [path for path in exclusions if path not in actual_set]
    assert not missing_from_exclusions, (
        "除外の一覧（# coverage-scope-exclude:）にあるのに実在しないファイルがある: "
        + ", ".join(missing_from_exclusions)
        + f"。{_PYPROJECT.name} の該当行を消す"
    )
