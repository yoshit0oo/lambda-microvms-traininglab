"""秘匿値の検査（`scripts/secret_scan.py`）の単体テスト。

確かめるのは 4 つ。

1. 見落とさない: 11 種それぞれの実在しそうな値を仕込むと、その種類・ファイル・行番号が出る
2. 例示で止まらない: README・runbook・既存の単体テストが使う例示の書き方では 0 件
3. 値を出さない: 見つけた値も実値の一覧の値も、標準出力・標準エラーのどちらにも出ない
4. 失敗を成功と読ませない: 終了コードは 0・1・2 だけで、想定外の例外でも traceback を出さない

仕込み値の作り方に約束がある。このテスト自身も公開物に入り、公開の前に同じ検査を
掛けられるので、ソースの 1 行に仕込み値がそのまま現れると自分で門を止める。そのため値は
実行時に部品をつないで作り、部品はどれも単独では検査に当たらない長さにしてある。部品を
つないだ結果が許可する例示（123456789012 や同じ文字の並び）になる組み合わせも使わない。
作者の実値は一切使わない。

AWS・ネットワーク・git には触らない。読むのは `tmp_path` に作ったツリーだけで、例外は
スクリプト自身と `tests/unit/` の写しを検査するテスト（自分に当たらないことの確かめ）。
"""

from __future__ import annotations

import ast
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

# `<repo>/tests/unit/test_secret_scan.py` → parents[2] が `lambda-microvms-traininglab/`
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO_ROOT / "scripts" / "secret_scan.py"


def _load_scanner():
    """スクリプトをモジュールとして読む。`scripts/` は package ではないので importlib で読む。"""
    spec = importlib.util.spec_from_file_location("secret_scan_under_test", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SCANNER = _load_scanner()

# --- 仕込み値（部品をつないで作る。上の docstring の約束） ---------------------------
_ACCOUNT = "2048" + "7351" + "9906"
_TOKEN_VALUE = "Qm9yZWFs" + "LWtpdGUt" + "cHJveHk"  # 23 文字
_DISTRIBUTION_CODE = "lab" + "-" + "3fa" + "9c1"
_IAM_ID = "AROA" + "Q7XK2M9P" + "LE4TR8WZ"
_HEX64 = "c0ffee12d4a7b9e3" + "5b1f2e8a9c3d7046" + "e2a94f0b6c8d1537" + "a9d3c7e1f05b2846"
_HOME_NAME = "hs" + "ato"
_API_ID = "k3x9q2" + "w7ab"
_SUFFIX = "7c2e" + "91ab"
_EMAIL = "hanako" + ".dev" + "@" + "example.org"
_PROFILE = "lab" + "owner"

# 種類ごとに、仕込む 1 行
_PLANTED_LINES = {
    "account-id": "owner_account = " + _ACCOUNT,
    "account-arn": "role = arn:aws:iam::" + _ACCOUNT + ":role/lab-exec",
    "distribution-code": "受講者コード: " + _DISTRIBUTION_CODE,
    "token": "X-aws-proxy-auth" + ": " + _TOKEN_VALUE,
    "iam-unique-id": "principal " + _IAM_ID,
    "hex64": "digest " + _HEX64,
    "user-home-path": "C:" + "\\Users\\" + _HOME_NAME + "\\work\\lab.log",
    "execute-api-host": "https://" + _API_ID + ".execute-api.ap-northeast-1.amazonaws.com/admin",
    "resource-suffix": "table lambda-microvms-traininglab" + "-" + _SUFFIX + "-labs",
    "real-value-email": "Author: Hanako <" + _EMAIL + ">",
    "real-value-profile": "AWS_PROFILE=" + _PROFILE,
}

# 出力に 1 度も現れてはいけない文字列（仕込み値と実値の、値そのもの）
_SECRET_STRINGS = (
    _ACCOUNT,
    _TOKEN_VALUE,
    _DISTRIBUTION_CODE,
    _IAM_ID,
    _HEX64,
    _HOME_NAME,
    _API_ID,
    _SUFFIX,
    _EMAIL,
    _PROFILE,
)


def _write_real_values(path: Path, *lines: str) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _real_values(tmp_path: Path) -> Path:
    # target の外に置く。target の中に置くと、一覧そのものが検査に当たる
    return _write_real_values(
        tmp_path / "real-values.txt",
        "# 作者の実値（このテストのダミー）",
        "",
        "email: " + _EMAIL,
        "profile: " + _PROFILE,
    )


def _tree(tmp_path: Path, files: dict[str, str | bytes]) -> Path:
    root = tmp_path / "tree"
    root.mkdir()
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
    return root


def _scan(capsys, *argv):
    """main(argv) を呼び、(終了コード, 標準出力の行の組, 標準エラー) を返す。"""
    code = SCANNER.main([str(arg) for arg in argv])
    captured = capsys.readouterr()
    rows = [tuple(line.split("\t")) for line in captured.out.splitlines()]
    return code, rows, captured.err


def _assert_no_secrets(*outputs: str) -> None:
    for output in outputs:
        for secret in _SECRET_STRINGS:
            assert secret not in output


# --- 1. 見落とさない --------------------------------------------------------------


@pytest.mark.parametrize("kind", sorted(_PLANTED_LINES))
def test_each_kind_is_found_with_file_and_line(tmp_path, capsys, kind):
    """11 種のそれぞれが、種類・相対パス・行番号の 1 行として出て、終了コードが 1。"""
    root = _tree(tmp_path, {f"logs/{kind}.txt": "1 行目は何もない\n" + _PLANTED_LINES[kind] + "\n"})

    code, rows, err = _scan(capsys, root, "--real-values", _real_values(tmp_path))

    assert code == 1
    assert (kind, f"logs/{kind}.txt", "2") in rows
    assert "real values: checked" in err


def test_all_eleven_kinds_are_the_contract_kinds(tmp_path, capsys):
    """出力の種類の名前が、契約で固定した 11 個とちょうど一致する（足りないものも余分も無い）。"""
    root = _tree(tmp_path, {"all.txt": "\n".join(_PLANTED_LINES.values()) + "\n"})

    code, rows, _err = _scan(capsys, root, "--real-values", _real_values(tmp_path))

    assert code == 1
    assert {row[0] for row in rows} == set(_PLANTED_LINES)


@pytest.mark.parametrize(
    "line",
    [
        # JSON 形のログ（名前も値も引用符の中）
        '{"X-aws-proxy-auth": "' + _TOKEN_VALUE + '"}',
        # ヘッダ名の大文字小文字は区別しない
        "x-aws-proxy-auth" + "=" + _TOKEN_VALUE,
        # WebSocket の subprotocol に載った実際のトークン
        "Sec-WebSocket-Protocol: lambda-microvms" + ".authentication." + _TOKEN_VALUE,
    ],
    ids=["json-form", "lowercase-name", "subprotocol"],
)
def test_token_forms_seen_in_logs_are_found(tmp_path, capsys, line):
    root = _tree(tmp_path, {"ws.log": line + "\n"})

    code, rows, _err = _scan(capsys, root)

    assert code == 1
    assert rows == [("token", "ws.log", "1")]


def test_uuid_like_value_with_non_hex_groups_is_still_an_account_id(tmp_path, capsys):
    """UUID の例外は前の 4 群が 16 進のときだけ。形が似ているだけの並びは見つける。"""
    root = _tree(tmp_path, {"a.txt": "ref gggggggg-7b4d-4e8a-9c2f-" + _ACCOUNT + "\n"})

    code, rows, _err = _scan(capsys, root)

    assert code == 1
    assert rows == [("account-id", "a.txt", "1")]


def test_email_is_case_insensitive_and_profile_is_a_case_sensitive_word(tmp_path, capsys):
    root = _tree(
        tmp_path,
        {
            "a.txt": "\n".join(
                [
                    "From: " + _EMAIL.upper(),  # 1: 大文字でも email は当たる
                    "profile " + _PROFILE.capitalize(),  # 2: 大文字小文字が違う profile は当たらない
                    "profile " + _PROFILE + "-2",  # 3: 別の語の一部は当たらない
                    "profile [" + _PROFILE + "]",  # 4: 記号で区切られた語は当たる
                ]
            )
            + "\n"
        },
    )
    real_values = _write_real_values(
        tmp_path / "rv.txt", "email: " + _EMAIL, "email: " + _EMAIL, "profile: " + _PROFILE
    )

    code, rows, _err = _scan(capsys, root, "--real-values", real_values)

    assert code == 1
    assert rows == [("real-value-email", "a.txt", "1"), ("real-value-profile", "a.txt", "4")]


# --- 2. 例示で止まらない -------------------------------------------------------------

_PLACEHOLDER_LINES = {
    "angle-account": "arn:aws:iam::<ACCOUNT_ID>:role/<ROLE_NAME>",
    "region-name": "region = ap-northeast-1",
    "documented-account": "aws sts get-caller-identity  # 例: 123456789012",
    "documented-account-arn": "arn:aws:iam::111122223333:root",
    "zero-account": "account 000000000000",
    "zero-account-arn": "arn:aws:iam::000000000000:role/traininglab-test-exec",
    "same-char-code": "lab-aaaaaa",
    "same-digit-code": "inst-999999",
    "uuid-digit-tail": "lab_id 3f2a9c1e-7b4d-4e8a-9c2f-480215937764",
    "lock-hash": '    "zh:' + "ab12cd34" * 8 + '",',
    "home-angle": "/home/<user>/lambda-microvms-traininglab",
    "home-variable": "$HOME/.aws/config",
    "userprofile": "%USERPROFILE%\\.aws\\config",
    "api-id-angle": "https://<api-id>.execute-api.ap-northeast-1.amazonaws.com",
    "token-variable": '        headers = {"X-aws-proxy-auth": auth_token}',
    "token-long-variable": '        {"authToken": {"X-aws-proxy-auth": _SENTINEL_AUTH_TOKEN}},',
    "token-short-dummy": '{"X-aws-proxy-auth": "dummy-proxy-token"}',
    "token-angle": "curl -H 'X-aws-proxy-auth: <TOKEN>'",
    "subprotocol-angle": "lambda-microvms.authentication.<TOKEN>",
    "suffix-angle": "lambda-microvms-traininglab-<suffix>-labs",
}


@pytest.mark.parametrize("name", sorted(_PLACEHOLDER_LINES))
def test_placeholders_are_not_findings(tmp_path, capsys, name):
    root = _tree(tmp_path, {"README.md": _PLACEHOLDER_LINES[name] + "\n"})

    code, rows, err = _scan(capsys, root)

    assert (code, rows) == (0, [])
    assert "findings: 0" in err


# --- 3. 値を出さない -----------------------------------------------------------------


def test_outputs_never_contain_planted_or_real_values(tmp_path, capsys):
    root = _tree(tmp_path, {"all.txt": "\n".join(_PLANTED_LINES.values()) + "\n"})
    metadata = tmp_path / "commit.txt"
    metadata.write_text("Author: Hanako <" + _EMAIL + ">\n", encoding="utf-8")

    code, rows, err = _scan(
        capsys, root, "--real-values", _real_values(tmp_path), "--commit-metadata", metadata
    )

    assert code == 1
    assert len(rows) == len(_PLANTED_LINES) + 2  # ARN の行は account-id にも当たる・(commit) の 1 件
    _assert_no_secrets("\n".join("\t".join(row) for row in rows), err)


def test_unreadable_file_is_named_without_its_content(tmp_path, capsys):
    content = ("token " + _TOKEN_VALUE + " ").encode("utf-8") + b"\xff\xfe broken"
    root = _tree(tmp_path, {"dump/raw.log": content})

    code, rows, err = _scan(capsys, root)

    assert code == 1
    assert rows == []
    assert "unreadable: dump/raw.log" in err
    _assert_no_secrets(err)


def test_malformed_real_values_report_only_the_line_number(tmp_path, capsys):
    root = _tree(tmp_path, {"a.txt": "nothing\n"})
    real_values = _write_real_values(
        tmp_path / "rv.txt", "email: " + _EMAIL, "# コメント", "emial: " + _EMAIL
    )

    code, rows, err = _scan(capsys, root, "--real-values", real_values)

    assert (code, rows) == (2, [])
    assert "line 3" in err
    _assert_no_secrets(err)


# --- 4. 入力の誤りと終了コード -------------------------------------------------------


def test_missing_target_is_a_usage_error(tmp_path, capsys):
    code, rows, err = _scan(capsys, tmp_path / "no-such-dir")

    assert (code, rows) == (2, [])
    assert "error: target" in err


def test_target_that_is_a_file_is_a_usage_error(tmp_path, capsys):
    target = tmp_path / "one.log"
    target.write_text("x\n", encoding="utf-8")

    code, _rows, err = _scan(capsys, target)

    assert code == 2
    assert "error: target" in err


def test_missing_arguments_are_a_usage_error_without_exiting(capsys):
    """argparse の既定の sys.exit ではなく、入口から 2 が返る。"""
    code, _rows, err = _scan(capsys)

    assert code == 2
    assert "error: arguments" in err


def test_unreadable_real_values_file_is_a_usage_error(tmp_path, capsys):
    root = _tree(tmp_path, {"a.txt": "x\n"})

    code, _rows, err = _scan(capsys, root, "--real-values", tmp_path / "missing.txt")

    assert code == 2
    assert "error: real-values" in err


@pytest.mark.parametrize(
    "bad_line",
    ["phone: 0000", "email:", "just a value"],
    ids=["unknown-category", "empty-value", "no-separator"],
)
def test_real_values_with_bad_lines_are_usage_errors(tmp_path, capsys, bad_line):
    root = _tree(tmp_path, {"a.txt": "x\n"})
    real_values = _write_real_values(tmp_path / "rv.txt", bad_line)

    code, _rows, err = _scan(capsys, root, "--real-values", real_values)

    assert code == 2
    assert "real-values: line 1" in err


def test_unreadable_commit_metadata_is_a_usage_error(tmp_path, capsys):
    root = _tree(tmp_path, {"a.txt": "x\n"})
    metadata = tmp_path / "commit.bin"
    metadata.write_bytes(b"Author\x00")

    code, _rows, err = _scan(capsys, root, "--commit-metadata", metadata)

    assert code == 2
    assert "error: commit-metadata" in err


def test_without_real_values_it_says_so_in_one_line(tmp_path, capsys):
    root = _tree(tmp_path, {"a.txt": "x\n"})

    code, _rows, err = _scan(capsys, root)

    assert code == 0
    assert err.splitlines().count("pattern checks only: real values were not provided") == 1
    assert "real values: checked" not in err


# --- 5. 端の扱い -----------------------------------------------------------------------


def test_file_with_nul_in_head_is_unreadable(tmp_path, capsys):
    root = _tree(tmp_path, {"bin/image.dat": b"\x89PNG\x00\x00" + b"x" * 32, "ok.txt": "x\n"})

    code, rows, err = _scan(capsys, root)

    assert (code, rows) == (1, [])
    assert "unreadable: bin/image.dat" in err
    assert "unreadable files: 1" in err


def test_crlf_and_bom_do_not_shift_line_numbers(tmp_path, capsys):
    content = "﻿1 行目\r\n2 行目\r\n" + _PLANTED_LINES["account-id"] + "\r\n"
    root = _tree(tmp_path, {"win.log": content.encode("utf-8")})

    code, rows, _err = _scan(capsys, root)

    assert code == 1
    assert rows == [("account-id", "win.log", "3")]


def test_bom_does_not_hide_a_finding_on_the_first_line(tmp_path, capsys):
    content = "﻿" + _PLANTED_LINES["real-value-profile"] + "\n"
    root = _tree(tmp_path, {"first.log": content.encode("utf-8")})
    real_values = _write_real_values(tmp_path / "rv.txt", "profile: " + _PROFILE)

    code, rows, _err = _scan(capsys, root, "--real-values", real_values)

    assert code == 1
    assert rows == [("real-value-profile", "first.log", "1")]


def test_git_directory_is_not_read(tmp_path, capsys):
    root = _tree(
        tmp_path,
        {".git/config": _PLANTED_LINES["user-home-path"] + "\n", "sub/.git/HEAD": _ACCOUNT + "\n"},
    )

    code, rows, _err = _scan(capsys, root)

    assert (code, rows) == (0, [])


def test_symbolic_links_are_not_followed(tmp_path, capsys):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text(_PLANTED_LINES["account-id"] + "\n", encoding="utf-8")
    root = _tree(tmp_path, {"a.txt": "x\n"})
    try:
        os.symlink(outside / "secret.txt", root / "link.txt")
        os.symlink(outside, root / "linked-dir", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("この環境ではシンボリックリンクを作れない（権限の無い Windows など）")

    code, rows, _err = _scan(capsys, root)

    assert (code, rows) == (0, [])


def test_japanese_and_space_in_file_names(tmp_path, capsys):
    root = _tree(tmp_path, {"講師 ログ/受講者 1.log": "x\n" + _PLANTED_LINES["token"] + "\n"})

    code, rows, _err = _scan(capsys, root)

    assert code == 1
    assert rows == [("token", "講師 ログ/受講者 1.log", "2")]


def test_empty_directory_has_no_findings(tmp_path, capsys):
    root = tmp_path / "empty"
    root.mkdir()

    code, rows, err = _scan(capsys, root)

    assert (code, rows) == (0, [])
    assert "findings: 0" in err


def test_commit_metadata_findings_use_the_commit_label(tmp_path, capsys):
    root = _tree(tmp_path, {"a.txt": "x\n"})
    metadata = tmp_path / "commit.txt"
    metadata.write_text(
        "feat(traininglab): 何かを足す\n\nAuthor: Hanako <" + _EMAIL + ">\n", encoding="utf-8"
    )

    code, rows, _err = _scan(
        capsys, root, "--real-values", _real_values(tmp_path), "--commit-metadata", metadata
    )

    assert code == 1
    assert rows == [("real-value-email", "(commit)", "3")]


def test_same_kind_twice_on_one_line_is_one_finding(tmp_path, capsys):
    line = _ACCOUNT + " / " + _ACCOUNT[::-1]
    root = _tree(tmp_path, {"a.txt": line + "\n"})

    code, rows, _err = _scan(capsys, root)

    assert code == 1
    assert rows == [("account-id", "a.txt", "1")]


def test_findings_follow_relative_path_order(tmp_path, capsys):
    line = _PLANTED_LINES["iam-unique-id"] + "\n"
    root = _tree(tmp_path, {"b/z.txt": line, "a.txt": line, "b/a.txt": line})

    _code, rows, _err = _scan(capsys, root)

    assert [row[1] for row in rows] == ["a.txt", "b/a.txt", "b/z.txt"]


# --- 6. 想定外の例外 -------------------------------------------------------------------


def test_unexpected_exception_reports_only_the_stage(tmp_path, capsys, monkeypatch):
    root = _tree(tmp_path, {"a.txt": "x\n"})

    def broken_walk(_target, _unreadable):
        raise RuntimeError("leaked " + _TOKEN_VALUE)

    monkeypatch.setattr(SCANNER, "_iter_files", broken_walk)

    code, rows, err = _scan(capsys, root)

    assert (code, rows) == (2, [])
    assert err.splitlines()[-1] == "internal error: walk"
    assert "Traceback" not in err
    _assert_no_secrets(err)


def test_run_as_a_process_exit_code_and_no_traceback(tmp_path):
    """プロセスとして 1 回起動し、終了コードと出力の形を確かめる（呼び手の U4 と講師の使い方）。"""
    root = _tree(
        tmp_path,
        {"logs/a.log": _PLANTED_LINES["account-id"] + "\n", "logs/b.bin": b"\x00\x01"},
    )
    env = dict(os.environ, PYTHONIOENCODING="utf-8")

    result = subprocess.run(
        [sys.executable, str(_SCRIPT), str(root)],
        capture_output=True,
        encoding="utf-8",
        env=env,
        timeout=60,
        check=False,
    )

    assert result.returncode == 1
    assert result.stdout.splitlines() == ["account-id\tlogs/a.log\t1"]
    assert "unreadable: logs/b.bin" in result.stderr
    assert "Traceback" not in result.stderr
    _assert_no_secrets(result.stdout, result.stderr)


# --- 7. 手元で完結する・自分に当たらない ------------------------------------------------


def test_script_imports_only_local_standard_modules():
    """ネットワークとプロセス起動のモジュールを import しない（標準ライブラリの 5 つだけ）。"""
    tree = ast.parse(_SCRIPT.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])

    assert imported <= {"argparse", "os", "re", "sys", "pathlib"}
    assert not imported & {"socket", "urllib", "http", "subprocess", "ftplib", "smtplib"}


def test_script_and_unit_tests_do_not_trip_the_scan(tmp_path, capsys):
    """スクリプト自身と `tests/unit/` の .py に検査を掛けて 0 件。

    公開物に両方が入るので、自分で門を止めないことの回帰。`__pycache__` のバイトコードは
    git が追跡せず公開物に入らないので、.py だけを写して掛ける（写さずに掛けると、読めない
    ファイルとして終了コード 1 になる）。repo 全体には掛けない。runbook に作者の実値が残って
    いて、書き直すまで当たるため。
    """
    root = tmp_path / "published"
    (root / "scripts").mkdir(parents=True)
    (root / "tests" / "unit").mkdir(parents=True)
    shutil.copy2(_SCRIPT, root / "scripts" / _SCRIPT.name)
    for source in sorted((_REPO_ROOT / "tests" / "unit").glob("*.py")):
        shutil.copy2(source, root / "tests" / "unit" / source.name)

    code, rows, err = _scan(capsys, root)

    assert (code, rows) == (0, []), rows
    assert "findings: 0" in err
