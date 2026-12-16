"""台帳のごみの行に対する `LabReaper` の耐性の単体テスト。

観点は 3 つある。

1. **1 件の壊れた行で周期が止まらないこと。** 直す前のコードは、ラボごとの失敗の
   囲みの手前で `item["microvmId"]` を読んでいたので、microvmId の無い行が 1 件ある
   だけで KeyError が Lambda の呼び出しごと止め、後ろのラボは掃除されなかった。
2. **ごみの行を消して数えること。** microvmId が無い・空・null の行は、ふつうの掃除と
   同じ codes → progress → labs の順で消し、周期の記録の `teardownLabs.malformed` に
   数える。消す相手がもう無くても失敗にしない（条件を付けない削除）。
3. **state の上書きが行を作り直さず、新しい state を戻さないこと。** 上書きは「行が
   あり、state が走査で読んだ値のまま」のときだけ書く。条件が成り立たなければ
   何も書かず、どの数にも入れない。

boto3 は botocore Stubber 一本化で止める（`project.md` の Mandated）。`moto` は使わず、
実 AWS には一切出ない。labs・codes・progress の 3 表は同じ resource から作られて
いるので下敷きのクライアントは 1 つで、積んだ応答は呼ばれた順に消費される。
"""

from __future__ import annotations

import json

import pytest
from boto3.dynamodb.conditions import Key
from botocore.stub import ANY, Stubber

# ダミーの固定値。実機の labId・配布コード・account id・ARN は書かない
# （`project.md` の Forbidden）。
_LAB_A = "lab-test-0001"
_LAB_B = "lab-test-0002"
_GARBAGE_1 = "lab-test-9001"
_GARBAGE_2 = "lab-test-9002"
_GARBAGE_3 = "lab-test-9003"
_MVM_A = "mvm-aaaaaaaaaaaaaaaa"
_MVM_B = "mvm-bbbbbbbbbbbbbbbb"

# ログに漏れていないかを確かめるための目印の値。実在の値ではない。
_SECRET_CODE = "SECRET-CODE-1"
_SECRET_KERNEL_CODE = "SECRET-KERNEL-CODE-1"

_NOW = 1_760_000_000
_EXPIRED_TTL = _NOW - 60
_FRESH_TTL = _NOW + 3600


# --- 共通の足場 --------------------------------------------------------------
@pytest.fixture
def stubs(reaper):
    """DynamoDB（3 表で 1 クライアント）と `lambda-microvms` の Stubber。"""
    ddb = Stubber(reaper.table.meta.client)
    mvm = Stubber(reaper.microvm)
    ddb.activate()
    mvm.activate()
    try:
        yield ddb, mvm
    finally:
        ddb.deactivate()
        mvm.deactivate()


@pytest.fixture
def frozen_now(reaper, monkeypatch):
    """`time.time()` を固定する。`ttl` の判定を時刻に左右させないため。"""
    monkeypatch.setattr(reaper.time, "time", lambda: _NOW)


def _lab_item(lab_id, microvm_id, *, ttl=_FRESH_TTL, state="RUNNING"):
    """正常な labs 行の DynamoDB 表現（`scan` の応答に積む形）。"""
    return {
        "labId": {"S": lab_id},
        "microvmId": {"S": microvm_id},
        "endpoint": {"S": f"https://{microvm_id}.lambda-microvms.test.invalid"},
        "state": {"S": state},
        "createdAt": {"N": str(_NOW - 7200)},
        "lastActiveAt": {"N": str(_NOW - 600)},
        "ttl": {"N": str(ttl)},
    }


def _garbage_item(lab_id, **extra):
    """台帳のごみの行。消えたラボへの条件の無い更新が作った、labId と一部の項目だけの行。"""
    item = {"labId": {"S": lab_id}, "lastActiveAt": {"N": str(_NOW - 30)}}
    item.update(extra)
    return item


def _expect_scan(ddb, items):
    ddb.add_response(
        "scan",
        {"Items": items, "Count": len(items), "ScannedCount": len(items)},
        {"TableName": ANY},
    )


def _expect_list_microvms(mvm, states):
    """`list_microvms` の応答。サービスモデルの必須項目を揃える。account id はダミー。"""
    mvm.add_response(
        "list_microvms",
        {
            "items": [
                {
                    "microvmId": microvm_id,
                    "state": state,
                    "imageArn": (
                        "arn:aws:lambda:ap-northeast-1:000000000000"
                        ":microvm-image/traininglab-test"
                    ),
                    "imageVersion": "1",
                    "startedAt": _NOW - 7200,
                }
                for microvm_id, state in states.items()
            ]
        },
    )


def _expect_teardown(ddb, lab_id, *, codes=()):
    """1 ラボ分の掃除を codes → progress → labs の順に積む。

    削除の期待は `TableName` と `Key` だけの厳密な形で積む。条件式（`ConditionExpression`）
    が付いていれば、引数の不一致でその場で落ちる。行が無いときも DynamoDB の削除は空の
    成功を返すので、応答は `{}` で積む。
    """
    for code in codes:
        ddb.add_response("delete_item", {}, {"TableName": ANY, "Key": {"code": code}})
    ddb.add_response(
        "query",
        {"Items": [], "Count": 0, "ScannedCount": 0},
        {
            "TableName": ANY,
            "KeyConditionExpression": Key("labId").eq(lab_id),
            "ProjectionExpression": ANY,
        },
    )
    ddb.add_response("delete_item", {}, {"TableName": ANY, "Key": {"labId": lab_id}})


def _overwrite_params(*, actual, scanned, lab_id=_LAB_A):
    """state の上書きで渡るはずの引数。条件式まで厳密に固定する。"""
    return {
        "TableName": ANY,
        "Key": {"labId": lab_id},
        "UpdateExpression": "SET #s = :s",
        "ConditionExpression": "attribute_exists(labId) AND #s = :scanned",
        "ExpressionAttributeNames": {"#s": "state"},
        "ExpressionAttributeValues": {":s": actual, ":scanned": scanned},
    }


def _reap_lines(capsys):
    out = capsys.readouterr().out
    return out, [json.loads(line) for line in out.splitlines() if line.startswith("{")]


# --- 1・2. 壊れた行で止まらず、消して数える -----------------------------------
def test_garbage_row_does_not_stop_the_cycle(reaper, stubs, frozen_now):
    """回帰: microvmId の無い行 1 件と ttl を過ぎた正常な行 2 件で、周期が最後まで回る。

    直す前のコードは、囲みの手前で読む `item["microvmId"]` が KeyError を出し、
    Lambda の呼び出しごと例外で終わっていた。ごみの行が走査順の先頭にあるので、
    後ろの正常な 2 件もその周期では消えなかった。

    直した後は、ごみの行も正常な 2 件も消え、ごみの行は `malformed`、正常な 2 件は
    `expired` に数える。
    """
    ddb, mvm = stubs
    _expect_scan(
        ddb,
        [
            _garbage_item(_GARBAGE_1),
            _lab_item(_LAB_A, _MVM_A, ttl=_EXPIRED_TTL),
            _lab_item(_LAB_B, _MVM_B, ttl=_EXPIRED_TTL),
        ],
    )
    _expect_list_microvms(mvm, {})
    _expect_teardown(ddb, _GARBAGE_1)
    _expect_teardown(ddb, _LAB_A)
    _expect_teardown(ddb, _LAB_B)

    result = reaper.handler({}, None)

    assert result["teardownLabs"] == {"expired": 2, "orphaned": 0, "malformed": 1}
    assert result["deleted"] == {"labs": 3, "codes": 0, "progress": 0}
    assert result["failedLabs"] == []
    ddb.assert_no_pending_responses()
    mvm.assert_no_pending_responses()


def test_all_garbage_cycle_still_emits_one_record(reaper, stubs, frozen_now, capsys):
    """全行がごみの周期でも、周期の記録を 1 行出して終わる。

    microvmId が無い・空文字・null の 3 通りをそれぞれ 1 件ずつ置く。どれもごみの
    行として消し、`malformed` に 3 と数える。MicroVM には触れない（Stubber に
    `list_microvms` 以外を積まないので、終了を呼べばその場で落ちる）。
    """
    ddb, mvm = stubs
    _expect_scan(
        ddb,
        [
            _garbage_item(_GARBAGE_1),
            _garbage_item(_GARBAGE_2, microvmId={"S": ""}),
            _garbage_item(_GARBAGE_3, microvmId={"NULL": True}),
        ],
    )
    _expect_list_microvms(mvm, {})
    for lab_id in (_GARBAGE_1, _GARBAGE_2, _GARBAGE_3):
        _expect_teardown(ddb, lab_id)

    reaper.handler({}, None)

    _, lines = _reap_lines(capsys)
    assert len(lines) == 1
    assert lines[0]["action"] == "reap"
    assert lines[0]["teardownLabs"] == {"expired": 0, "orphaned": 0, "malformed": 3}
    assert lines[0]["failedLabs"] == []
    assert lines[0]["ledgerSize"] == 3
    ddb.assert_no_pending_responses()
    mvm.assert_no_pending_responses()


def test_deleting_an_already_missing_row_is_not_a_failure(reaper, stubs, frozen_now):
    """消す相手がもう無いごみの行でも失敗にしない。削除に条件式を付けない。

    2 つの周期が同じごみの行を続けて消そうとした場面を、1 周期の中で再現する。
    走査には出たが、消す時点ではもう無い行に対し、DynamoDB は空の成功を返す。
    その応答を積んで、`failedLabs` に入らず `malformed` に数えられることを見る。

    削除の引数は、呼ばれた時点で控えて `ConditionExpression` が無いことも確かめる。
    `_expect_teardown` の厳密な期待値でも落ちるが、ここでは主題なので明示する。
    """
    ddb, mvm = stubs
    delete_params: list[dict] = []

    def _record(params, model=None, **kwargs):
        if model is not None and model.name == "DeleteItem":
            delete_params.append(dict(params))

    events = reaper.table.meta.client.meta.events
    events.register("before-parameter-build.dynamodb", _record)
    try:
        _expect_scan(ddb, [_garbage_item(_GARBAGE_1)])
        _expect_list_microvms(mvm, {})
        _expect_teardown(ddb, _GARBAGE_1)
        result = reaper.handler({}, None)
    finally:
        events.unregister("before-parameter-build.dynamodb", _record)

    assert result["failedLabs"] == []
    assert result["teardownLabs"]["malformed"] == 1
    assert len(delete_params) == 1
    assert "ConditionExpression" not in delete_params[0]
    ddb.assert_no_pending_responses()


# --- 3. state の上書きの条件 --------------------------------------------------
def test_overwrite_skipped_when_condition_fails(reaper, stubs, frozen_now):
    """上書きの条件が成り立たなければ、`failedLabs` にも `reconciledLabs` にも入れない。

    走査の後に講師がラボを消したか、再開して新しい state を書いた場面である。
    どちらも正しい動きなので失敗ではなく、上書きもしていないので直した数にも
    入れない。次の周期で実体と比べ直す。
    """
    ddb, mvm = stubs
    _expect_scan(ddb, [_lab_item(_LAB_A, _MVM_A, state="RUNNING")])
    _expect_list_microvms(mvm, {_MVM_A: "SUSPENDED"})
    ddb.add_client_error(
        "update_item",
        service_error_code="ConditionalCheckFailedException",
        http_status_code=400,
        expected_params=_overwrite_params(actual="SUSPENDED", scanned="RUNNING"),
    )

    result = reaper.handler({}, None)

    assert result["reconciledLabs"] == 0
    assert result["failedLabs"] == []
    assert result["teardownLabs"] == {"expired": 0, "orphaned": 0, "malformed": 0}
    assert result["deleted"] == {"labs": 0, "codes": 0, "progress": 0}
    ddb.assert_no_pending_responses()


def test_overwrite_other_error_is_recorded_as_failure(reaper, stubs, frozen_now):
    """条件の不成立以外の上書きの失敗は、今までどおり操作名 labs の失敗に数える。"""
    ddb, mvm = stubs
    _expect_scan(ddb, [_lab_item(_LAB_A, _MVM_A, state="RUNNING")])
    _expect_list_microvms(mvm, {_MVM_A: "SUSPENDED"})
    ddb.add_client_error(
        "update_item",
        service_error_code="ProvisionedThroughputExceededException",
        http_status_code=400,
        expected_params=_overwrite_params(actual="SUSPENDED", scanned="RUNNING"),
    )

    result = reaper.handler({}, None)

    assert result["reconciledLabs"] == 0
    assert result["failedLabs"] == [
        {"labId": _LAB_A, "step": "labs", "error": "ProvisionedThroughputExceededException"}
    ]
    ddb.assert_no_pending_responses()


def test_row_without_ttl_or_state_is_still_a_failure(reaper, stubs, frozen_now):
    """microvmId はあるが ttl か state が無い行は、今までどおり失敗に数えて消さない。

    こうした行は台帳のごみ（microvmId の無い行）とは別で、どの版の書き込みでも
    作られない。見つかったときは人が調べられるよう、消さずに `failedLabs` に
    操作名 microvm で載せ、走査は続ける。Stubber に削除を積まないので、消そうと
    すればその場で落ちる。
    """
    ddb, mvm = stubs
    no_ttl = _lab_item(_LAB_A, _MVM_A)
    del no_ttl["ttl"]
    no_state = _lab_item(_LAB_B, _MVM_B)
    del no_state["state"]
    _expect_scan(ddb, [no_ttl, no_state])
    _expect_list_microvms(mvm, {_MVM_A: "RUNNING", _MVM_B: "RUNNING"})

    result = reaper.handler({}, None)

    assert result["failedLabs"] == [
        {"labId": _LAB_A, "step": "microvm", "error": "KeyError"},
        {"labId": _LAB_B, "step": "microvm", "error": "KeyError"},
    ]
    assert result["teardownLabs"] == {"expired": 0, "orphaned": 0, "malformed": 0}
    assert result["deleted"] == {"labs": 0, "codes": 0, "progress": 0}
    ddb.assert_no_pending_responses()
    mvm.assert_no_pending_responses()


def test_cycle_record_carries_no_row_values(reaper, stubs, frozen_now, capsys):
    """周期の記録に、行の中身（受講者コード・MicroVM 用コードの値）が入らない。

    コードを持ったごみの行を消させる。codes 表の削除のキーにはコードの値そのものを
    使うが、記録に残すのは件数だけである。失敗の記録も labId・操作名・例外の
    クラス名の 3 つだけで、同じ周期の失敗にもコードの値は入らない。
    """
    ddb, mvm = stubs
    _expect_scan(
        ddb,
        [
            _garbage_item(
                _GARBAGE_1,
                code={"S": _SECRET_CODE},
                kernelCode={"S": _SECRET_KERNEL_CODE},
            ),
            _lab_item(_LAB_A, _MVM_A, state="RUNNING"),
        ],
    )
    _expect_list_microvms(mvm, {_MVM_A: "SUSPENDED"})
    _expect_teardown(ddb, _GARBAGE_1, codes=(_SECRET_CODE, _SECRET_KERNEL_CODE))
    ddb.add_client_error(
        "update_item",
        service_error_code="ProvisionedThroughputExceededException",
        service_message=f"key={_SECRET_CODE}",
        http_status_code=400,
        expected_params=_overwrite_params(actual="SUSPENDED", scanned="RUNNING"),
    )

    reaper.handler({}, None)

    out, lines = _reap_lines(capsys)
    assert len(lines) == 1
    assert lines[0]["teardownLabs"]["malformed"] == 1
    assert lines[0]["deleted"] == {"labs": 1, "codes": 2, "progress": 0}
    assert lines[0]["failedLabs"] == [
        {"labId": _LAB_A, "step": "labs", "error": "ProvisionedThroughputExceededException"}
    ]
    assert _SECRET_CODE not in out
    assert _SECRET_KERNEL_CODE not in out
    ddb.assert_no_pending_responses()
