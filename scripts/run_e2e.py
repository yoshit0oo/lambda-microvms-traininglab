"""ローカル E2E（`app/e2e/test_e2e.py`）を、OS に依らない 1 行で回す起動口。

呼び方（repo の直下から。Windows の cmd でも Linux や macOS のシェルでも同じ 1 行）:
    python scripts/run_e2e.py

なぜ置くか:
    ローカル E2E は `app/local/.venv` の Python で回す必要がある（素の Python には websockets が
    入っていない）。その Python の場所は Windows では `app/local/.venv/Scripts/python.exe`、
    ほかでは `app/local/.venv/bin/python` と OS で違うので、確認のコマンドを OS ごとに書き分ける
    ことになる。この起動口がその場所を選ぶので、どの Python で呼んでも 1 行で済む。

    venv の作り方は README の「ローカル試作」の節にある。`app/e2e/test_e2e.py` そのものは変えない。

終了コード:
    test_e2e.py の終了コードをそのまま返す（0 なら全部通った）。
    2  venv の Python が無い（test_e2e.py を回していない。scripts/ のほかのスクリプトの
       「前提の検査に落ちた」に合わせた）

標準ライブラリだけを使う。環境変数は読まず（OS の判定を除く）、子には親の環境をそのまま
受け継がせる。子の標準出力と標準エラーにも触らない。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Callable

E2E_SCRIPT = "app/e2e/test_e2e.py"
EXIT_PRECONDITION = 2


def interpreter_relpath(os_name: str) -> str:
    """venv の Python の、repo の直下からの相対パス。`os_name` は `os.name` の値。

    `os.name` を中で読まずに引数で受けるのは、別の OS の分岐を単体テストで確かめるため。
    `os.name` を差し替えると、同じプロセスの中で別の OS 向けの Path を作って落ちる版がある。
    """
    if os_name == "nt":
        return "app/local/.venv/Scripts/python.exe"
    return "app/local/.venv/bin/python"


def run(root: Path, os_name: str, runner: Callable[[list[str]], int]) -> int:
    """venv の Python で test_e2e.py を回し、その終了コードを返す。Python が無ければ 2。

    `runner` は引数の並びを受けて子プロセスを起動し、終了コードを返す関数。無いときの案内は
    相対パスだけで書く（repo を置いた場所の絶対パスには利用者名が入りうるため、画面に出さない）。
    """
    relpath = interpreter_relpath(os_name)
    interpreter = root / relpath
    if not interpreter.is_file():
        print(
            f"ローカル E2E を回す Python（{relpath}）が無い。"
            "README の「ローカル試作」の節の手順で app/local/.venv を作ってから、もう一度実行する",
            file=sys.stderr,
        )
        return EXIT_PRECONDITION
    return runner([str(interpreter), str(root / E2E_SCRIPT)])


def _start(argv: list[str]) -> int:
    # 標準入出力と環境は親のものを受け継ぐ（渡さない）。文字コードもここでは変えない
    return subprocess.run(argv, check=False).returncode


def main() -> int:
    # repo の場所は呼び出し元の作業ディレクトリではなく、このファイルの位置から決める
    root = Path(__file__).resolve().parents[1]
    return run(root, os.name, _start)


if __name__ == "__main__":
    sys.exit(main())
