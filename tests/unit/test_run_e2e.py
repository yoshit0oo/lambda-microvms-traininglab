"""ローカル E2E の起動口（`scripts/run_e2e.py`）の単体テスト。

確かめるのは 3 つ。

1. OS に合わせて venv の Python の場所を選ぶ（Windows とそれ以外）
2. venv の Python が無ければ、子を起動せずに 2 で終わり、案内に相対パスだけを出す
3. あれば test_e2e.py を子で回し、その終了コードをそのまま返す

OS の判定は `os.name` を差し替えずに、値を引数で渡して確かめる（同じプロセスの中で別の OS 向けの
Path を作ると落ちる版があるため）。子の起動も、呼ばれた引数を残して決まった終了コードを返す偽物を
渡す。venv の有無は一時ディレクトリに空のファイルを置いて仕込み、本物の `app/local/.venv` には
依らない。`main()` は子を本当に起動するので、ここでは呼ばない。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# `<repo>/tests/unit/test_run_e2e.py` → parents[2] が `lambda-microvms-traininglab/`
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _REPO_ROOT / "scripts"
# scripts/ は package ではないので、探索先に足して読む（テストの中だけで足す）
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import run_e2e  # noqa: E402

_OS_NAMES = ("nt", "posix")


class FakeRunner:
    """子の起動の代わり。呼ばれた引数を残し、決まった終了コードを返す。"""

    def __init__(self, returncode: int = 0) -> None:
        self.returncode = returncode
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> int:
        self.calls.append(argv)
        return self.returncode


def _with_interpreter(root: Path, os_name: str) -> Path:
    """一時ディレクトリに、その OS の venv の Python に当たる空のファイルを置く。"""
    interpreter = root / run_e2e.interpreter_relpath(os_name)
    interpreter.parent.mkdir(parents=True)
    interpreter.write_bytes(b"")
    return interpreter


@pytest.mark.parametrize(
    "os_name, expected",
    [("nt", "app/local/.venv/Scripts/python.exe"), ("posix", "app/local/.venv/bin/python")],
)
def test_interpreter_path_follows_the_os(os_name, expected):
    assert run_e2e.interpreter_relpath(os_name) == expected


@pytest.mark.parametrize("os_name", _OS_NAMES)
def test_missing_interpreter_stops_with_2_without_starting_the_child(tmp_path, os_name):
    runner = FakeRunner()
    assert run_e2e.run(tmp_path, os_name, runner) == run_e2e.EXIT_PRECONDITION == 2
    assert runner.calls == []


@pytest.mark.parametrize("os_name", _OS_NAMES)
def test_missing_interpreter_message_uses_the_relative_path_only(tmp_path, capsys, os_name):
    """案内は相対パスと README の節の名前で書き、repo を置いた場所の絶対パスを出さない。"""
    run_e2e.run(tmp_path, os_name, FakeRunner())
    captured = capsys.readouterr()
    assert run_e2e.interpreter_relpath(os_name) in captured.err
    assert "ローカル試作" in captured.err
    assert str(tmp_path) not in captured.err + captured.out
    assert tmp_path.as_posix() not in captured.err + captured.out


@pytest.mark.parametrize("returncode", [0, 1])
def test_child_exit_code_is_returned_as_is(tmp_path, returncode):
    _with_interpreter(tmp_path, "posix")
    assert run_e2e.run(tmp_path, "posix", FakeRunner(returncode)) == returncode


@pytest.mark.parametrize("os_name", _OS_NAMES)
def test_child_gets_the_interpreter_and_the_e2e_script(tmp_path, os_name):
    interpreter = _with_interpreter(tmp_path, os_name)
    runner = FakeRunner()
    run_e2e.run(tmp_path, os_name, runner)
    assert runner.calls == [[str(interpreter), str(tmp_path / "app" / "e2e" / "test_e2e.py")]]


def test_environment_values_are_not_printed(tmp_path, capsys, monkeypatch):
    """環境変数の値は、案内の行にも起動したときにも画面に出さない。"""
    sentinel = "SENTINEL-" + "run-e2e-" + "7f3a"
    monkeypatch.setenv("RUN_E2E_TEST_SENTINEL", sentinel)
    run_e2e.run(tmp_path, "posix", FakeRunner())
    _with_interpreter(tmp_path, "posix")
    run_e2e.run(tmp_path, "posix", FakeRunner())
    captured = capsys.readouterr()
    assert sentinel not in captured.out + captured.err
