"""台帳のごみの行に対する `LabOrchestrator` の耐性の単体テスト。

観点は 2 つある。

1. **消えたラボの行を書き込みで作り直さないこと。** トークンの発行・中断・再開の
   書き込みは、labs 行があるときだけ書く条件付きの更新にした。条件が無いと、削除と
   競合した更新が labId と一部の項目だけの行（台帳のごみ）を作り直す。条件が成り立た
   なければ、最初に行が無かったときと同じ 404 `lab not found` を返し、消えたラボに
   トークンを出さない。
2. **項目の欠けた行があっても一覧が止まらないこと。** 一覧に要る 4 項目（labId・
   state・createdAt・lastActiveAt）のどれかが無い行は、並べ替えと受講者の絞り込みの
   前に外し、警告を呼び出し 1 回につき 1 行だけ出す。

boto3 は botocore Stubber 一本化で止める（`project.md` の Mandated）。`moto` は使わず、
実 AWS には一切出ない。

**回帰テストの固定の仕方。** 直す前のコードは、条件の無い `update_item` で行を
作っていた。「`put_item` が呼ばれない」を確かめても直す前のコードで通ってしまうので、
`expected_params` に `ConditionExpression` を入れて固定する。直す前のコードでは
引数の不一致で落ち、直したコードで通る。

**MicroVM の Stubber に何も積まないテストがある。** そのテストで
`create_microvm_auth_token` が呼ばれれば、Stubber がその場で落とす。トークンを
発行していないことは、それで確かめている。
"""

from __future__ import annotations

import json

import pytest
from botocore.exceptions import ClientError
from botocore.stub import ANY, Stubber

# ダミーの固定値。実機の labId・配布コード・account id・ARN・トークンは書かない
# （`project.md` の Forbidden）。
_LAB_A = "lab-test-0001"
_LAB_B = "lab-test-0002"
_LAB_GARBAGE = "lab-test-9999"
_MICROVM_ID = "mvm-0123456789abcdef"
_ENDPOINT = "https://mvm-0123456789abcdef.lambda-microvms.test.invalid"

# ログに漏れていないかを確かめるための目印の値。実在の値ではない。
_SECRET_CODE = "SECRET-CODE-1"
_SECRET_KERNEL_CODE = "SECRET-KERNEL-CODE-1"

_NOW = 1_760_000_000


# --- 共通の足場 --------------------------------------------------------------
@pytest.fixture
def stubs(orchestrator):
    """labs 表（一覧の進捗の読み出しも同じクライアント）と `lambda-microvms` の Stubber。"""
    ledger = Stubber(orchestrator.table.meta.client)
    mvm = Stubber(orchestrator.microvm)
    ledger.activate()
    mvm.activate()
    try:
        yield ledger, mvm
    finally:
        ledger.deactivate()
        mvm.deactivate()


@pytest.fixture
def frozen_now(orchestrator, monkeypatch):
    """`time.time()` を固定する。書き込む `lastActiveAt` の値を期待値に書けるようにする。"""
    monkeypatch.setattr(orchestrator.time, "time", lambda: _NOW)


def _event(method, raw_path, *, role="instructor", context_lab_id=None, path_lab_id=None):
    """API Gateway HTTP API の payload v2 の最小形。"""
    ctx = {"role": role}
    if context_lab_id is not None:
        ctx["labId"] = context_lab_id
    event = {
        "requestContext": {"http": {"method": method}, "authorizer": {"lambda": ctx}},
        "rawPath": raw_path,
        "headers": {},
    }
    if path_lab_id is not None:
        event["pathParameters"] = {"labId": path_lab_id}
    return event


def _lab_item(lab_id=_LAB_A, *, state="RUNNING", created_at=_NOW - 7200):
    """正常な labs 行の DynamoDB 表現（`get_item` / `scan` の応答に積む形）。"""
    return {
        "labId": {"S": lab_id},
        "microvmId": {"S": _MICROVM_ID},
        "endpoint": {"S": _ENDPOINT},
        "state": {"S": state},
        "createdAt": {"N": str(created_at)},
        "lastActiveAt": {"N": str(_NOW - 600)},
        "ttl": {"N": str(_NOW + 3600)},
        "code": {"S": f"dummy-code-{lab_id}"},
        "kernelCode": {"S": f"dummy-kernel-{lab_id}"},
    }


def _microvm_payload(state):
    """`get_microvm` の応答の最小形。サービスモデルの必須項目を揃える。"""
    return {
        "microvmId": _MICROVM_ID,
        "state": state,
        "endpoint": _ENDPOINT,
        "imageArn": "arn:aws:lambda:ap-northeast-1:000000000000:microvm-image/traininglab-test",
        "imageVersion": "1",
        "maximumDurationInSeconds": 28800,
        "startedAt": _NOW - 7200,
    }


def _expect_get_lab(ledger, *, lab_id=_LAB_A, state="RUNNING"):
    ledger.add_response(
        "get_item",
        {"Item": _lab_item(lab_id, state=state)},
        {"TableName": ANY, "Key": {"labId": lab_id}},
    )


def _touch_params(lab_id=_LAB_A):
    """最終操作時刻の更新で渡るはずの引数。条件式まで厳密に固定する。"""
    return {
        "TableName": ANY,
        "Key": {"labId": lab_id},
        "UpdateExpression": "SET lastActiveAt = :t",
        "ConditionExpression": "attribute_exists(labId)",
        "ExpressionAttributeValues": {":t": _NOW},
    }


def _state_params(state, lab_id=_LAB_A):
    """state と最終操作時刻の更新で渡るはずの引数。条件式まで厳密に固定する。"""
    return {
        "TableName": ANY,
        "Key": {"labId": lab_id},
        "UpdateExpression": "SET #s = :s, lastActiveAt = :t",
        "ConditionExpression": "attribute_exists(labId)",
        "ExpressionAttributeNames": {"#s": "state"},
        "ExpressionAttributeValues": {":s": state, ":t": _NOW},
    }


def _expect_row_gone(ledger, expected_params):
    """条件付きの更新が「行が無い」で失敗する応答を積む。"""
    ledger.add_client_error(
        "update_item",
        service_error_code="ConditionalCheckFailedException",
        http_status_code=400,
        expected_params=expected_params,
    )


def _expect_empty_progress_scan(ledger):
    ledger.add_response("scan", {"Items": []}, {"TableName": ANY})


def _json_lines(capsys):
    """捕捉した標準出力の全文と、`{` で始まる行を JSON として読んだもの。"""
    out = capsys.readouterr().out
    return out, [json.loads(line) for line in out.splitlines() if line.startswith("{")]


def _body(response):
    return json.loads(response["body"])


# --- 1. 消えたラボの行を作り直さない -----------------------------------------
def test_token_on_vanished_lab_returns_404_without_issuing_token(
    orchestrator, stubs, frozen_now, capsys
):
    """回帰: 読んだ後に行が消えたラボへのトークンの発行で、行を作らず 404 を返す。

    直す前のコードは、トークンを発行してから条件の無い `update_item` で最終操作時刻を
    書いていた。行が無いとその更新が labId と lastActiveAt だけの行を作り、一覧と
    reaper を止める台帳のごみになっていた。

    直した後は、最終操作時刻を `attribute_exists(labId)` 付きで先に書き、条件が
    成り立たなければトークンを発行しない。MicroVM の Stubber には何も積まないので、
    `create_microvm_auth_token` が呼ばれればその場で落ちる。状態を変えていないので
    監査の記録も出さない。
    """
    ledger, mvm = stubs
    _expect_get_lab(ledger)
    _expect_row_gone(ledger, _touch_params())

    response = orchestrator.handler(
        _event("POST", f"/labs/{_LAB_A}/token", path_lab_id=_LAB_A), None
    )

    assert response["statusCode"] == 404
    assert _body(response) == {"error": "lab not found"}
    _, lines = _json_lines(capsys)
    assert lines == []
    ledger.assert_no_pending_responses()
    mvm.assert_no_pending_responses()


def test_resume_on_vanished_lab_returns_404_without_issuing_token(
    orchestrator, stubs, frozen_now
):
    """再開の待ち合わせの間に行が消えたら、state を書けずに 404。トークンは発行しない。

    再開も、state を RUNNING に書いてからトークンを発行する順にした。MicroVM の
    Stubber に積むのは再開の要求と状態の問い合わせだけで、トークンの発行は積まない。
    """
    ledger, mvm = stubs
    _expect_get_lab(ledger, state="SUSPENDED")
    mvm.add_response("resume_microvm", {})
    mvm.add_response("get_microvm", _microvm_payload("RUNNING"))
    _expect_row_gone(ledger, _state_params("RUNNING"))

    response = orchestrator.handler(
        _event("POST", f"/labs/{_LAB_A}/resume", path_lab_id=_LAB_A), None
    )

    assert response["statusCode"] == 404
    assert _body(response) == {"error": "lab not found"}
    ledger.assert_no_pending_responses()
    mvm.assert_no_pending_responses()


def test_suspend_returns_404_when_row_vanishes_at_either_write(
    orchestrator, stubs, frozen_now
):
    """中断の 2 回の書き込みのどちらで行が消えていても 404 になり、行を作らない。

    前半は 2 回目（待ち合わせの後の最後の状態）で消えている場合。後半は 1 回目
    （SUSPENDING）で消えている場合で、このときは待ち合わせをしない。後半では
    `get_microvm` を積まないので、待ち合わせに入ればその場で落ちる。
    """
    ledger, mvm = stubs
    # 2 回目の書き込みで行が無い。
    _expect_get_lab(ledger)
    mvm.add_response("suspend_microvm", {})
    ledger.add_response("update_item", {}, _state_params("SUSPENDING"))
    mvm.add_response("get_microvm", _microvm_payload("SUSPENDED"))
    _expect_row_gone(ledger, _state_params("SUSPENDED"))

    second = orchestrator.handler(
        _event("POST", f"/labs/{_LAB_A}/suspend", path_lab_id=_LAB_A), None
    )

    assert second["statusCode"] == 404
    assert _body(second) == {"error": "lab not found"}
    ledger.assert_no_pending_responses()
    mvm.assert_no_pending_responses()

    # 1 回目の書き込みで行が無い。待ち合わせ（get_microvm）に進まない。
    _expect_get_lab(ledger)
    mvm.add_response("suspend_microvm", {})
    _expect_row_gone(ledger, _state_params("SUSPENDING"))

    first = orchestrator.handler(
        _event("POST", f"/labs/{_LAB_A}/suspend", path_lab_id=_LAB_A), None
    )

    assert first["statusCode"] == 404
    assert _body(first) == {"error": "lab not found"}
    ledger.assert_no_pending_responses()
    mvm.assert_no_pending_responses()


def test_other_write_errors_are_not_turned_into_404(orchestrator, stubs, frozen_now):
    """条件の不成立以外の書き込みの失敗は 404 にせず、今までどおり呼び出し元へ上げる。

    絞り・権限・通信の失敗は「ラボが無い」ではない。404 に化けさせると、講師が
    ラボが消えたと取り違える。ハンドラの外まで出た例外は Lambda の 500 になる。
    トークンも発行しない（MicroVM の Stubber には何も積まない）。
    """
    ledger, mvm = stubs
    _expect_get_lab(ledger)
    ledger.add_client_error(
        "update_item",
        service_error_code="ProvisionedThroughputExceededException",
        http_status_code=400,
        expected_params=_touch_params(),
    )

    with pytest.raises(ClientError) as excinfo:
        orchestrator.handler(_event("POST", f"/labs/{_LAB_A}/token", path_lab_id=_LAB_A), None)

    assert excinfo.value.response["Error"]["Code"] == "ProvisionedThroughputExceededException"
    ledger.assert_no_pending_responses()
    mvm.assert_no_pending_responses()


def test_vanished_row_404_matches_missing_row_404(orchestrator, stubs, frozen_now):
    """書き込みの時点で行が無いときの 404 は、最初から行が無いときの 404 と同じ。

    行が途中で消えたのか、初めから無いのかを応答で区別しない。状態コードも本文も
    同じにする。
    """
    ledger, _mvm = stubs
    # 初めから行が無い（`_get_lab` が None）。
    ledger.add_response("get_item", {}, {"TableName": ANY, "Key": {"labId": _LAB_A}})
    # 読んだ後に行が消えた。
    _expect_get_lab(ledger)
    _expect_row_gone(ledger, _touch_params())

    missing = orchestrator.handler(
        _event("POST", f"/labs/{_LAB_A}/token", path_lab_id=_LAB_A), None
    )
    vanished = orchestrator.handler(
        _event("POST", f"/labs/{_LAB_A}/token", path_lab_id=_LAB_A), None
    )

    assert vanished == missing
    assert vanished["statusCode"] == 404
    assert _body(vanished) == {"error": "lab not found"}
    ledger.assert_no_pending_responses()


# --- 2. 項目の欠けた行があっても一覧が止まらない ------------------------------
def test_list_skips_row_without_created_at_and_keeps_newest_first(orchestrator, stubs):
    """`createdAt` の欠けた行が混ざっても 200 で、その行だけが外れ、残りは新しい順。

    直す前のコードは、外す前に `createdAt` で並べ替えていたので KeyError で 500 に
    なり、講師の画面も片付けのスクリプトの最初の段も止まっていた。
    """
    ledger, _mvm = stubs
    garbage = {"labId": {"S": _LAB_GARBAGE}, "lastActiveAt": {"N": str(_NOW)}}
    ledger.add_response(
        "scan",
        {
            "Items": [
                _lab_item(_LAB_A, created_at=_NOW - 7200),
                garbage,
                _lab_item(_LAB_B, created_at=_NOW - 60),
            ]
        },
        {"TableName": ANY},
    )
    _expect_empty_progress_scan(ledger)

    response = orchestrator.handler(_event("GET", "/labs"), None)

    assert response["statusCode"] == 200
    labs = _body(response)["labs"]
    assert [lab["labId"] for lab in labs] == [_LAB_B, _LAB_A]
    ledger.assert_no_pending_responses()


def test_list_warns_once_with_ids_and_missing_names_only(orchestrator, stubs, capsys):
    """外した行の警告は 1 回の呼び出しにつき 1 行。件数・labId・欠けた項目の名前だけ。

    外した行が 2 件あっても行は 1 つ。行の値（受講者コード・MicroVM 用コード）は
    警告に入らない。応答の形も変えない（本文のキーは今までどおり `role` と `labs`）。
    """
    ledger, _mvm = stubs
    garbage_with_codes = {
        "labId": {"S": _LAB_GARBAGE},
        "lastActiveAt": {"N": str(_NOW)},
        "code": {"S": _SECRET_CODE},
        "kernelCode": {"S": _SECRET_KERNEL_CODE},
    }
    garbage_null_last_active = {
        "labId": {"S": _LAB_B},
        "state": {"S": "RUNNING"},
        "createdAt": {"N": str(_NOW)},
        "lastActiveAt": {"NULL": True},
    }
    ledger.add_response(
        "scan",
        {"Items": [_lab_item(_LAB_A), garbage_with_codes, garbage_null_last_active]},
        {"TableName": ANY},
    )
    _expect_empty_progress_scan(ledger)

    response = orchestrator.handler(_event("GET", "/labs"), None)

    assert response["statusCode"] == 200
    assert set(_body(response)) == {"role", "labs"}
    out, lines = _json_lines(capsys)
    assert lines == [
        {
            "event": "list_skipped_rows",
            "skippedCount": 2,
            "skippedRows": [
                {"labId": _LAB_GARBAGE, "missing": ["state", "createdAt"]},
                {"labId": _LAB_B, "missing": ["lastActiveAt"]},
            ],
        }
    ]
    for secret in (_SECRET_CODE, _SECRET_KERNEL_CODE):
        assert secret not in out


def test_trainee_list_is_empty_for_own_broken_row_and_unaffected_by_others(
    orchestrator, stubs, capsys
):
    """受講者の一覧: 自分の行が欠けていれば空、他人の欠けた行では自分の行が返る。

    外す判定は受講者の絞り込みより前にあるので、他人の欠けた行で並べ替えが止まらない。
    自分の行が外れたときは 200 で空の配列になる。どちらの呼び出しでも警告は 1 行出る。
    """
    ledger, _mvm = stubs
    own_broken = {"labId": {"S": _LAB_A}, "lastActiveAt": {"N": str(_NOW)}}
    others_broken = {"labId": {"S": _LAB_B}, "lastActiveAt": {"N": str(_NOW)}}
    trainee_event = _event("GET", "/labs", role="trainee", context_lab_id=_LAB_A)

    # 自分の行が欠けている。
    ledger.add_response("scan", {"Items": [own_broken, _lab_item(_LAB_B)]}, {"TableName": ANY})
    ledger.add_response(
        "query", {"Items": []}, {"TableName": ANY, "KeyConditionExpression": ANY}
    )
    own = orchestrator.handler(trainee_event, None)

    # 他人の行が欠けていて、自分の行は正常。
    ledger.add_response("scan", {"Items": [others_broken, _lab_item(_LAB_A)]}, {"TableName": ANY})
    ledger.add_response(
        "query", {"Items": []}, {"TableName": ANY, "KeyConditionExpression": ANY}
    )
    others = orchestrator.handler(trainee_event, None)

    assert own["statusCode"] == 200
    assert _body(own) == {"role": "trainee", "labs": []}
    assert others["statusCode"] == 200
    assert [lab["labId"] for lab in _body(others)["labs"]] == [_LAB_A]
    _, lines = _json_lines(capsys)
    assert [line["skippedRows"][0]["labId"] for line in lines] == [_LAB_A, _LAB_B]
    ledger.assert_no_pending_responses()
