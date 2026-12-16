"""`CodeAuthorizer` の拒否の記録（U4）の単体テスト。

観点は 3 つ。

1. 拒否の理由が 4 分類（`not_found` / `revoked` / `role_out_of_domain` /
   `missing_lab_id`）で判別できること（AC2.2.1・BR5.4・NFR-U4-O3）
2. 通した呼び出しでは記録が 1 行も出ないこと（BR5.4・NFR-U4-P2・NFR-U4-SC4）
3. 提示されたコードの値そのものが記録に出ないこと（AC2.4.2・BR4.3）

DynamoDB は botocore Stubber 一本化で止める（`project.md` の Mandated）。`moto` は
使わず、実 AWS には出ない。足場は U1 の `test_authorizer_roles.py` の形に合わせた。

**このファイルは記録の有無と中身だけを見る。** 判定そのもの（どのコードが通り、
どれが拒まれるか）は `test_authorizer_roles.py` が既に縛っている。1 件だけ、
`item is None or item.get("revoked")` を 2 つに割った変更で判定の結果が変わって
いないことを確かめる回帰を置いた。
"""

from __future__ import annotations

import hashlib
import json

import pytest
from botocore.stub import Stubber

_LAB_ID = "lab-test-0001"
_OTHER_LAB_ID = "lab-test-0002"
_REQUEST_ID = "req-test-0001"

# 秘匿値の番兵。捕捉したログ全文に部分一致で 0 件であることを確かめる
# （`stories.md` が定めた AC2.4.1〜AC2.4.3 の判定のやり方）。提示されたコードが
# そのまま記録に出れば、この文字列が出力に現れて落ちる。
_SENTINEL_LAB_CODE = "SENTINEL-LAB-CODE"
_SENTINEL_KERNEL_CODE = "SENTINEL-KERNEL-CODE"
_SENTINELS = (_SENTINEL_LAB_CODE, _SENTINEL_KERNEL_CODE)


@pytest.fixture
def codes_stub(authorizer):
    stub = Stubber(authorizer.codes_table.meta.client)
    stub.activate()
    try:
        yield stub
    finally:
        stub.deactivate()


def _event(code=_SENTINEL_LAB_CODE, *, request_id=_REQUEST_ID):
    """REQUEST 型 authorizer の event。ヘッダ名は小文字化されて届く。"""
    event = {"requestContext": {"requestId": request_id}}
    if code is not None:
        event["headers"] = {"x-lab-code": code}
    else:
        event["headers"] = {}
    return event


def _row(**attrs):
    """`codes` 表の 1 行を GetItem の応答の形で返す。"""
    item = {}
    for key, value in attrs.items():
        if isinstance(value, bool):
            item[key] = {"BOOL": value}
        else:
            item[key] = {"S": value}
    return {"Item": item}


def _audit_lines(capsys):
    """捕捉した標準出力から記録の行だけを拾って JSON として読む。

    `{` で始まる行だけに絞るのは、`conftest.py` や pytest 自身が標準出力に書く行が
    混ざりうるため。
    """
    out = capsys.readouterr().out
    return out, [json.loads(l) for l in out.splitlines() if l.startswith("{")]


def _expected_digest(code):
    """`actor` のハッシュ部の期待値（塩なし sha256 の 16 進先頭 8 文字。BR3.2）。"""
    return hashlib.sha256(code.encode()).hexdigest()[:8]


def _assert_no_secrets(captured_out):
    for sentinel in _SENTINELS:
        assert sentinel not in captured_out


# --- 4 分類 -----------------------------------------------------------------
def test_deny_reasons_cover_four_distinct_values(authorizer, codes_stub, capsys):
    """拒否の理由が 4 分類で判別できる（AC2.2.1・BR5.4・NFR-U4-O3）。

    4 つの分岐をこの順に通し、`deny_reason` の値が 4 種そろうことを見る。
    1 つでも同じ値に潰れていれば落ちる。
    """
    # 1. ヘッダが無い（台帳を引くまでもなく拒む）
    authorizer.handler(_event(code=None), None)
    # 2. 台帳に行が無い
    codes_stub.add_response("get_item", {})
    authorizer.handler(_event(_SENTINEL_LAB_CODE), None)
    # 3. 行に revoked が立っている
    codes_stub.add_response(
        "get_item", _row(code=_SENTINEL_LAB_CODE, role="trainee", labId=_LAB_ID, revoked=True)
    )
    authorizer.handler(_event(_SENTINEL_LAB_CODE), None)
    # 4. role が 3 値の外
    codes_stub.add_response("get_item", _row(code=_SENTINEL_LAB_CODE, role="admin"))
    authorizer.handler(_event(_SENTINEL_LAB_CODE), None)
    # 5. trainee に labId が無い
    codes_stub.add_response("get_item", _row(code=_SENTINEL_LAB_CODE, role="trainee"))
    authorizer.handler(_event(_SENTINEL_LAB_CODE), None)

    out, lines = _audit_lines(capsys)
    assert len(lines) == 5
    assert {line["deny_reason"] for line in lines} == {
        "not_found",
        "revoked",
        "role_out_of_domain",
        "missing_lab_id",
    }
    # どの行も action は操作名のまま（authorize）で、拒否は outcome で表す（BR2.2）。
    assert {line["action"] for line in lines} == {"authorize"}
    assert {line["outcome"] for line in lines} == {"denied"}
    _assert_no_secrets(out)


def test_missing_header_is_recorded_as_not_found(authorizer, capsys):
    """ヘッダが無い拒否が `not_found` になり、ハッシュ部が `-` になる（BR3.4・BR5.4）。

    提示されたコードそのものが無いのでハッシュできない。`actor` 全体を `null` には
    しない（契約 C6 が string としている）。
    """
    authorizer.handler(_event(code=None), None)

    _, lines = _audit_lines(capsys)
    assert len(lines) == 1
    assert lines[0]["deny_reason"] == "not_found"
    assert lines[0]["actor"] == f"-/{_REQUEST_ID}"
    # 行を引いていないので role も labId も特定できない。キー自体は省かない（BR1.2）。
    assert lines[0]["role"] is None
    assert lines[0]["labId"] is None


def test_missing_row_is_recorded_as_not_found(authorizer, codes_stub, capsys):
    """台帳に行が無い拒否も `not_found` になる（BR5.4）。

    「ヘッダが無い」と「行が無い」は同じ分類に寄せる。受け手が取る行動
    （コードを配り直す）が同じだからである。
    """
    codes_stub.add_response("get_item", {})

    authorizer.handler(_event(_SENTINEL_LAB_CODE), None)

    _, lines = _audit_lines(capsys)
    assert len(lines) == 1
    assert lines[0]["deny_reason"] == "not_found"
    assert lines[0]["role"] is None
    assert lines[0]["labId"] is None


def test_revoked_row_is_recorded_with_role_and_lab_id(authorizer, codes_stub, capsys):
    """`revoked` の拒否には行の `role` と `labId` が乗る（BR5.4）。

    行が引けているので誰のどのラボのコードが失効していたかが分かる。
    """
    codes_stub.add_response(
        "get_item",
        _row(code=_SENTINEL_KERNEL_CODE, role="kernel", labId=_LAB_ID, revoked=True),
    )

    authorizer.handler(_event(_SENTINEL_KERNEL_CODE), None)

    out, lines = _audit_lines(capsys)
    assert lines[0]["deny_reason"] == "revoked"
    assert lines[0]["role"] == "kernel"
    assert lines[0]["labId"] == _LAB_ID
    _assert_no_secrets(out)


def test_role_out_of_domain_records_the_offending_value(authorizer, codes_stub, capsys):
    """値域外だった `role` の値そのものが記録に乗る（BR5.5）。

    何が値域外だったかが分からないと、調査に台帳の目視が要る。この値は配布コード
    ではないので秘匿値に当たらない。
    """
    codes_stub.add_response(
        "get_item", _row(code=_SENTINEL_LAB_CODE, role="superadmin", labId=_OTHER_LAB_ID)
    )

    authorizer.handler(_event(_SENTINEL_LAB_CODE), None)

    _, lines = _audit_lines(capsys)
    assert lines[0]["deny_reason"] == "role_out_of_domain"
    assert lines[0]["role"] == "superadmin"
    assert lines[0]["labId"] == _OTHER_LAB_ID


def test_trainee_without_lab_id_is_recorded_as_missing_lab_id(authorizer, codes_stub, capsys):
    """`trainee` に `labId` が無い拒否が `missing_lab_id` になる（BR5.4）。"""
    codes_stub.add_response("get_item", _row(code=_SENTINEL_LAB_CODE, role="trainee"))

    authorizer.handler(_event(_SENTINEL_LAB_CODE), None)

    _, lines = _audit_lines(capsys)
    assert lines[0]["deny_reason"] == "missing_lab_id"
    assert lines[0]["role"] == "trainee"
    assert lines[0]["labId"] is None


def test_kernel_without_lab_id_is_recorded_as_missing_lab_id(authorizer, codes_stub, capsys):
    """`kernel` に `labId` が無い拒否も `missing_lab_id` になる（BR5.4）。

    MicroVM 用の資格情報も `trainee` と同じく `labId` を必須にしている（BR3.3）。
    """
    codes_stub.add_response("get_item", _row(code=_SENTINEL_KERNEL_CODE, role="kernel"))

    authorizer.handler(_event(_SENTINEL_KERNEL_CODE), None)

    _, lines = _audit_lines(capsys)
    assert lines[0]["deny_reason"] == "missing_lab_id"
    assert lines[0]["role"] == "kernel"


# --- 通した経路 -------------------------------------------------------------
def test_allowed_request_emits_no_audit_line(authorizer, codes_stub, capsys):
    """通した呼び出しでは記録が 0 行（BR5.4・NFR-U4-P2・NFR-U4-SC4）。

    出すと出力行数がリクエスト数に比例し、保持期間 90 日の取り込み量が読めなくなる。
    3 役割すべてで 0 行であることを見る。
    """
    codes_stub.add_response("get_item", _row(code=_SENTINEL_LAB_CODE, role="instructor"))
    codes_stub.add_response(
        "get_item", _row(code=_SENTINEL_LAB_CODE, role="trainee", labId=_LAB_ID)
    )
    codes_stub.add_response(
        "get_item", _row(code=_SENTINEL_KERNEL_CODE, role="kernel", labId=_LAB_ID)
    )

    for code in (_SENTINEL_LAB_CODE, _SENTINEL_LAB_CODE, _SENTINEL_KERNEL_CODE):
        assert authorizer.handler(_event(code), None)["isAuthorized"] is True

    _, lines = _audit_lines(capsys)
    assert len(lines) == 0


# --- 秘匿値と actor ---------------------------------------------------------
def test_denied_line_hides_the_presented_code(authorizer, codes_stub, capsys):
    """記録に提示されたコードの値が含まれない（AC2.4.2・BR4.3）。

    出るのは `actor` のハッシュだけである。ハッシュは sha256 の 16 進 8 文字なので
    番兵値と一致しない — それが意図である。
    """
    codes_stub.add_response("get_item", {})

    authorizer.handler(_event(_SENTINEL_LAB_CODE), None)

    out, lines = _audit_lines(capsys)
    _assert_no_secrets(out)
    assert lines[0]["actor"] == f"{_expected_digest(_SENTINEL_LAB_CODE)}/{_REQUEST_ID}"


def test_not_found_denial_still_hashes_the_presented_code(authorizer, codes_stub, capsys):
    """行が無い拒否でも `actor` のハッシュ部が埋まる（BR3.4・W4）。

    提示されたコードは台帳に行が無くてもハッシュできる。したがって「存在しない
    コードで何回叩かれたか」をハッシュ部で束ねられる。
    """
    codes_stub.add_response("get_item", {})
    authorizer.handler(_event(_SENTINEL_LAB_CODE), None)
    codes_stub.add_response("get_item", {})
    authorizer.handler(_event(_SENTINEL_LAB_CODE, request_id="req-test-0002"), None)

    _, lines = _audit_lines(capsys)
    digest = _expected_digest(_SENTINEL_LAB_CODE)
    assert [line["actor"] for line in lines] == [
        f"{digest}/{_REQUEST_ID}",
        f"{digest}/req-test-0002",
    ]
    assert digest != "-"


def test_split_condition_keeps_both_denials(authorizer, codes_stub, capsys):
    """`item is None` と `revoked` を 2 つに割っても判定の結果が変わらない（回帰）。

    現行は `if item is None or item.get("revoked")` の 1 文だった。4 分類を出すために
    2 つに割ったので、どちらも拒否のままであることを押さえる。
    """
    codes_stub.add_response("get_item", {})
    assert authorizer.handler(_event(_SENTINEL_LAB_CODE), None) == {"isAuthorized": False}

    codes_stub.add_response(
        "get_item", _row(code=_SENTINEL_LAB_CODE, role="trainee", labId=_LAB_ID, revoked=True)
    )
    assert authorizer.handler(_event(_SENTINEL_LAB_CODE), None) == {"isAuthorized": False}

    _, lines = _audit_lines(capsys)
    assert [line["deny_reason"] for line in lines] == ["not_found", "revoked"]
