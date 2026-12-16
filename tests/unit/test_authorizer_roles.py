"""`CodeAuthorizer`（入口の判定器）の単体テスト。

観点は役割の値域（`instructor` / `trainee` / `kernel` の 3 つ）と、`trainee` と
`kernel` に掛かる `labId` 必須の条件（BR3.3）。行が無い・失効の 2 つは既存の拒否条件で、
`kernel` を足しても変わらないことを押さえる（BR3.2）。

DynamoDB は botocore Stubber で止める（`project.md` の Mandated）。実 AWS には出ない。
"""

from __future__ import annotations

import pytest
from botocore.stub import Stubber

_LAB_ID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def codes_stub(authorizer):
    stub = Stubber(authorizer.codes_table.meta.client)
    stub.activate()
    try:
        yield stub
    finally:
        stub.deactivate()


def _event(code="lab-aaaaaa"):
    # ヘッダ名は小文字化されて届く（HTTP API の仕様）。
    return {"headers": {"x-lab-code": code}}


def _row(**attrs):
    """`codes` 表の 1 行を GetItem の応答の形で返す。"""
    item = {}
    for key, value in attrs.items():
        if isinstance(value, bool):
            item[key] = {"BOOL": value}
        else:
            item[key] = {"S": value}
    return {"Item": item}


def test_kernel_role_is_accepted_with_lab_id(authorizer, codes_stub):
    """MicroVM 用の資格情報が受け入れられ、役割と labId が下流の文脈に載る（BR3.3）。"""
    codes_stub.add_response(
        "get_item",
        _row(code="lab-bbbbbb", role="kernel", labId=_LAB_ID),
        {"TableName": authorizer.codes_table.name, "Key": {"code": "lab-bbbbbb"}},
    )

    result = authorizer.handler(_event("lab-bbbbbb"), None)

    assert result == {"isAuthorized": True, "context": {"role": "kernel", "labId": _LAB_ID}}
    codes_stub.assert_no_pending_responses()


def test_kernel_role_without_lab_id_is_denied(authorizer, codes_stub):
    """`kernel` は `labId` を伴わなければ拒む。どのラボに属するか決まらないため（BR3.3）。"""
    codes_stub.add_response("get_item", _row(code="lab-bbbbbb", role="kernel"))

    assert authorizer.handler(_event("lab-bbbbbb"), None) == {"isAuthorized": False}


def test_role_outside_the_enum_is_denied(authorizer, codes_stub):
    """値域外の役割は拒む。下流の最終認可が想定しない分岐に入らないようにする（BR3.3）。"""
    codes_stub.add_response("get_item", _row(code="lab-cccccc", role="admin", labId=_LAB_ID))

    assert authorizer.handler(_event("lab-cccccc"), None) == {"isAuthorized": False}


def test_missing_row_is_denied(authorizer, codes_stub):
    """台帳に行が無ければ拒む（BR3.2）。行を消せば即失効する（TTL 0 で毎回引く）。"""
    codes_stub.add_response("get_item", {})

    assert authorizer.handler(_event("lab-dddddd"), None) == {"isAuthorized": False}


def test_revoked_row_is_denied(authorizer, codes_stub):
    """失効した行は拒む（BR3.2）。`kernel` でも扱いは同じ。"""
    codes_stub.add_response(
        "get_item", _row(code="lab-bbbbbb", role="kernel", labId=_LAB_ID, revoked=True)
    )

    assert authorizer.handler(_event("lab-bbbbbb"), None) == {"isAuthorized": False}


def test_existing_roles_are_unchanged(authorizer, codes_stub):
    """既存の 2 役割の判定が `kernel` の追加で変わっていない（回帰）。

    `instructor` は `labId` を持たないまま通り、`trainee` は `labId` が無ければ拒まれる。
    """
    codes_stub.add_response("get_item", _row(code="lab-eeeeee", role="instructor"))
    assert authorizer.handler(_event("lab-eeeeee"), None) == {
        "isAuthorized": True,
        "context": {"role": "instructor"},
    }

    codes_stub.add_response("get_item", _row(code="lab-ffffff", role="trainee", labId=_LAB_ID))
    assert authorizer.handler(_event("lab-ffffff"), None) == {
        "isAuthorized": True,
        "context": {"role": "trainee", "labId": _LAB_ID},
    }

    codes_stub.add_response("get_item", _row(code="lab-999999", role="trainee"))
    assert authorizer.handler(_event("lab-999999"), None) == {"isAuthorized": False}


def test_request_without_code_is_denied(authorizer):
    """配布コードを伴わない呼び出しは台帳を引くまでもなく拒む（AC1.3.2・BR3.2）。"""
    assert authorizer.handler({"headers": {}}, None) == {"isAuthorized": False}
