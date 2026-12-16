"""`LabReaper` の周期サマリの記録（U4）の単体テスト。

観点は 3 つ。

1. 1 周期につき記録が 1 行で、ラボ台数に比例しないこと（BR5.6・NFR-U4-SC3・NFR-U4-P4）
2. 掃除関数の戻り値 5 項目が U5 の決めたキー名のまま記録に乗ること
   （BR5.7・NFR-U4-O4〜O6・NFR-U5-O1〜O4）
3. 1 ラボの掃除が失敗しても記録が 1 行出て、秘匿値と例外のメッセージが入らないこと
   （NFR-U4-R6・AC2.4.1・AC2.4.2）

boto3 は botocore Stubber 一本化で止める（`project.md` の Mandated）。`moto` は使わず、
実 AWS には一切出ない。足場（`_lab_item` ほか）は U5 の
`test_teardown_reaper.py` が確立した形に合わせた。

記録は `print(json.dumps(...))` で標準出力に出るので pytest の `capsys` で捕まえる。
拾うのは `{` で始まる行だけ — `conftest.py` や pytest 自身が標準出力に書く行が
混ざりうるため。
"""

from __future__ import annotations

import json

import pytest
from botocore.stub import ANY, Stubber

# ダミーの固定値。実機の labId・配布コード・account id・ARN は書かない
# （`project.md` の Forbidden）。
_LAB_A = "lab-test-0001"
_LAB_B = "lab-test-0002"
_LAB_C = "lab-test-0003"
_MVM_A = "mvm-aaaaaaaaaaaaaaaa"
_MVM_B = "mvm-bbbbbbbbbbbbbbbb"
_MVM_C = "mvm-cccccccccccccccc"
_REQUEST_ID = "req-test-reap-0001"

# 秘匿値の番兵。捕捉したログ全文に部分一致で 0 件であることを確かめる
# （`stories.md` が定めた AC2.4.1〜AC2.4.3 の判定のやり方）。
_SENTINEL_LAB_CODE = "SENTINEL-LAB-CODE"
_SENTINEL_KERNEL_CODE = "SENTINEL-KERNEL-CODE"
_SENTINEL_EXC_MESSAGE = "SENTINEL-EXC-MESSAGE"
_SENTINELS = (_SENTINEL_LAB_CODE, _SENTINEL_KERNEL_CODE, _SENTINEL_EXC_MESSAGE)

_NOW = 1_760_000_000
_EXPIRED_TTL = _NOW - 60
_FRESH_TTL = _NOW + 3600


class _FakeReapContext:
    """Lambda の実行文脈の代替。周期の識別に使う `aws_request_id` だけを持つ。

    `conftest.py` の `lambda_context` は残り時間だけを持ち `aws_request_id` を
    持たないので、この単位のためにここで用意する（`conftest.py` は触らない）。
    """

    def __init__(self, request_id: str = _REQUEST_ID) -> None:
        self.aws_request_id = request_id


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
    """`time.time()` を固定する。`ttl` の判定を実時刻に左右させないため。"""
    monkeypatch.setattr(reaper.time, "time", lambda: _NOW)


def _lab_item(lab_id, microvm_id, *, ttl=_FRESH_TTL, state="RUNNING", code=None, kernel_code=None):
    """`labs` 行の DynamoDB 表現（`scan` の応答に積む形）。"""
    item = {
        "labId": {"S": lab_id},
        "microvmId": {"S": microvm_id},
        "endpoint": {"S": f"https://{microvm_id}.lambda-microvms.test.invalid"},
        "state": {"S": state},
        "createdAt": {"N": str(_NOW - 7200)},
        "lastActiveAt": {"N": str(_NOW - 600)},
        "ttl": {"N": str(ttl)},
    }
    if code is not None:
        item["code"] = {"S": code}
    if kernel_code is not None:
        item["kernelCode"] = {"S": kernel_code}
    return item


def _expect_scan(ddb, items):
    ddb.add_response(
        "scan",
        {"Items": items, "Count": len(items), "ScannedCount": len(items)},
        {"TableName": ANY},
    )


def _expect_list_microvms(mvm, states):
    """`list_microvms` の応答。`states` は `{microvmId: state}`。

    サービスモデルが必須にしている項目を省くと Stubber の応答検証で落ちるので揃える。
    account id はダミー。
    """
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


def _audit_lines(capsys):
    """捕捉した標準出力から記録の行だけを拾って JSON として読む。"""
    out = capsys.readouterr().out
    return out, [json.loads(l) for l in out.splitlines() if l.startswith("{")]


def _assert_no_secrets(captured_out):
    """捕捉したログ全文に番兵値が 1 つも出ないこと（AC2.4.1・AC2.4.2）。

    部分一致で見る。`json.loads` した dict の値だけを見るのでは、キー名や
    入れ子の中に混ざる経路を拾えない。
    """
    for sentinel in _SENTINELS:
        assert sentinel not in captured_out


# --- 1 周期 1 行 -------------------------------------------------------------
def test_reap_emits_exactly_one_line_for_three_labs(reaper, stubs, frozen_now, capsys):
    """ラボ 3 台の周期でも記録は 1 行（BR5.6・NFR-U4-SC3・NFR-U4-P4）。

    3 台とも実体があり `state` も一致するので掃除も自己修復も起きない。それでも
    周期の記録は 1 行出る。ループの中に `_audit()` を置いていれば行数が増えて落ちる。
    """
    ddb, mvm = stubs
    _expect_scan(
        ddb,
        [
            _lab_item(_LAB_A, _MVM_A),
            _lab_item(_LAB_B, _MVM_B),
            _lab_item(_LAB_C, _MVM_C),
        ],
    )
    _expect_list_microvms(mvm, {_MVM_A: "RUNNING", _MVM_B: "RUNNING", _MVM_C: "RUNNING"})

    reaper.handler({}, _FakeReapContext())

    _, lines = _audit_lines(capsys)
    assert len(lines) == 1
    assert lines[0]["ledgerSize"] == 3


def test_reap_emits_one_line_for_empty_ledger(reaper, stubs, frozen_now, capsys):
    """ラボ 0 台でも記録は 1 行出る（BR5.6）。

    「記録が 0 件」を U7 が異常として扱えるのは、掃除する対象が無い周期でも
    1 行出るからである。
    """
    ddb, mvm = stubs
    _expect_scan(ddb, [])
    _expect_list_microvms(mvm, {})

    reaper.handler({}, _FakeReapContext())

    _, lines = _audit_lines(capsys)
    assert len(lines) == 1
    assert lines[0]["ledgerSize"] == 0
    assert lines[0]["deleted"] == {"labs": 0, "codes": 0, "progress": 0}


# --- 必須 5 キーと actor -----------------------------------------------------
def test_reap_line_has_reap_action_and_null_role_and_lab_id(reaper, stubs, frozen_now, capsys):
    """`action` が `reap` で、`role` と `labId` が `null`（BR1.2・BR2.1）。

    1 周期で複数ラボを扱うので `role` も `labId` も特定できない。それでもキー自体は
    省かない（省くと消費側が必須キーの存在を前提にできない）。
    """
    ddb, mvm = stubs
    _expect_scan(ddb, [])
    _expect_list_microvms(mvm, {})

    reaper.handler({}, _FakeReapContext())

    _, lines = _audit_lines(capsys)
    line = lines[0]
    assert line["action"] == "reap"
    assert set(line) >= {"time", "action", "role", "labId", "actor"}
    assert line["role"] is None
    assert line["labId"] is None
    assert line["outcome"] == "ok"
    # ISO 8601 の UTC（BR1.3）。
    assert line["time"].endswith("+00:00")


def test_reap_actor_is_dash_slash_aws_request_id(reaper, stubs, frozen_now, capsys):
    """`actor` が `-/<aws_request_id>` の形（BR3.5）。

    reaper は配布コードも API Gateway の requestId も持たないので、ハッシュ部は `-` で
    固定になる。`actor` 全体を `null` にはしない（契約 C6 が string としている）。
    """
    ddb, mvm = stubs
    _expect_scan(ddb, [])
    _expect_list_microvms(mvm, {})

    reaper.handler({}, _FakeReapContext())

    _, lines = _audit_lines(capsys)
    assert lines[0]["actor"] == f"-/{_REQUEST_ID}"


# --- 戻り値 5 項目の展開 -----------------------------------------------------
def test_reap_line_carries_deleted_breakdown(reaper, stubs, frozen_now, capsys):
    """消した件数の内訳 3 キーが乗る（AC2.2.2・NFR-U4-O4・NFR-U5-O1）。

    ttl 超過ラボ 1 台を掃除させ、`labs` 1 件・`codes` 2 件・`progress` 2 件を数えさせる。
    """
    ddb, mvm = stubs
    _expect_scan(
        ddb,
        [
            _lab_item(
                _LAB_A,
                _MVM_A,
                ttl=_EXPIRED_TTL,
                code=_SENTINEL_LAB_CODE,
                kernel_code=_SENTINEL_KERNEL_CODE,
            )
        ],
    )
    _expect_list_microvms(mvm, {_MVM_A: "RUNNING"})
    mvm.add_response("terminate_microvm", {})
    ddb.add_response("delete_item", {}, {"TableName": ANY, "Key": {"code": _SENTINEL_LAB_CODE}})
    ddb.add_response("delete_item", {}, {"TableName": ANY, "Key": {"code": _SENTINEL_KERNEL_CODE}})
    ddb.add_response(
        "query",
        {
            "Items": [
                {"labId": {"S": _LAB_A}, "taskId": {"S": "Q1"}},
                {"labId": {"S": _LAB_A}, "taskId": {"S": "Q2"}},
            ],
            "Count": 2,
            "ScannedCount": 2,
        },
        {"TableName": ANY, "KeyConditionExpression": ANY, "ProjectionExpression": ANY},
    )
    ddb.add_response(
        "delete_item", {}, {"TableName": ANY, "Key": {"labId": _LAB_A, "taskId": "Q1"}}
    )
    ddb.add_response(
        "delete_item", {}, {"TableName": ANY, "Key": {"labId": _LAB_A, "taskId": "Q2"}}
    )
    ddb.add_response("delete_item", {}, {"TableName": ANY, "Key": {"labId": _LAB_A}})

    reaper.handler({}, _FakeReapContext())

    out, lines = _audit_lines(capsys)
    assert len(lines) == 1
    assert lines[0]["deleted"] == {"labs": 1, "codes": 2, "progress": 2}
    # 配布コードは掃除のキーとして使われるが、記録には出ない（AC2.4.1）。
    _assert_no_secrets(out)


def test_reap_line_uses_reconciled_labs_key_name(reaper, stubs, frozen_now, capsys):
    """直した件数のキー名が `reconciledLabs` である（BR5.7）。

    契約 C6 の optional の例示は `reconciled` だが、U5 が決めた戻り値のキー名を使う。
    名前が 2 系統に分かれると U6 のテストと U7 の式が 2 つの名前を覚えることになる。
    """
    ddb, mvm = stubs
    _expect_scan(ddb, [_lab_item(_LAB_A, _MVM_A, state="RUNNING")])
    _expect_list_microvms(mvm, {_MVM_A: "SUSPENDED"})
    ddb.add_response(
        "update_item",
        {},
        {
            "TableName": ANY,
            "Key": {"labId": _LAB_A},
            "UpdateExpression": ANY,
            # 2026-12-07 に足した条件式（行があり、state が走査で読んだ値のまま）。
            "ConditionExpression": ANY,
            "ExpressionAttributeNames": ANY,
            "ExpressionAttributeValues": ANY,
        },
    )

    reaper.handler({}, _FakeReapContext())

    _, lines = _audit_lines(capsys)
    assert lines[0]["reconciledLabs"] == 1
    assert "reconciled" not in lines[0]


def test_reap_line_separates_expired_and_orphaned(reaper, stubs, frozen_now, capsys):
    """`teardownLabs` が ttl 超過と実体なしを経路ごとに数える（NFR-U4-O6・NFR-U5-O4）。

    ttl 超過のラボ 1 台と、実体が無いラボ 1 台を同じ周期で掃除させる。
    """
    ddb, mvm = stubs
    _expect_scan(
        ddb,
        [
            _lab_item(_LAB_A, _MVM_A, ttl=_EXPIRED_TTL),
            _lab_item(_LAB_B, _MVM_B),
        ],
    )
    # _MVM_A は実体あり（終了させる）、_MVM_B は実体なし（自己修復で掃除）。
    _expect_list_microvms(mvm, {_MVM_A: "RUNNING"})
    mvm.add_response("terminate_microvm", {})
    for lab_id in (_LAB_A, _LAB_B):
        ddb.add_response(
            "query",
            {"Items": [], "Count": 0, "ScannedCount": 0},
            {"TableName": ANY, "KeyConditionExpression": ANY, "ProjectionExpression": ANY},
        )
        ddb.add_response("delete_item", {}, {"TableName": ANY, "Key": {"labId": lab_id}})

    reaper.handler({}, _FakeReapContext())

    _, lines = _audit_lines(capsys)
    assert len(lines) == 1
    assert lines[0]["teardownLabs"] == {"expired": 1, "orphaned": 1, "malformed": 0}


# --- 1 ラボの失敗 -----------------------------------------------------------
def test_reap_line_lists_failed_labs_with_lab_id_and_step(reaper, stubs, frozen_now, capsys):
    """`failedLabs` の各要素に `labId` と `step` が在る（NFR-U4-O5・NFR-U5-O2・O3）。"""
    ddb, mvm = stubs
    _expect_scan(
        ddb,
        [_lab_item(_LAB_A, _MVM_A, ttl=_EXPIRED_TTL, code=_SENTINEL_LAB_CODE)],
    )
    _expect_list_microvms(mvm, {})
    ddb.add_client_error(
        "delete_item",
        service_error_code="ProvisionedThroughputExceededException",
        service_message=f"the key {_SENTINEL_LAB_CODE} was throttled",
    )

    reaper.handler({}, _FakeReapContext())

    _, lines = _audit_lines(capsys)
    failed = lines[0]["failedLabs"]
    assert len(failed) == 1
    assert failed[0]["labId"] == _LAB_A
    assert failed[0]["step"] == "codes"


def test_reap_line_is_emitted_even_when_one_lab_fails(reaper, stubs, frozen_now, capsys):
    """1 ラボの掃除が失敗しても記録は 1 行出て `outcome` は `ok`（NFR-U4-R6）。

    1 ラボの失敗は `failedLabs` に入るだけで、周期そのものは成功する（U5 の BR4.1）。
    周期が失敗する経路は未捕捉例外だけで、それはこの単位では塞いでいない。
    """
    ddb, mvm = stubs
    _expect_scan(
        ddb,
        [
            _lab_item(_LAB_A, _MVM_A, ttl=_EXPIRED_TTL, code=_SENTINEL_LAB_CODE),
            _lab_item(_LAB_B, _MVM_B, ttl=_EXPIRED_TTL),
        ],
    )
    _expect_list_microvms(mvm, {})
    # 1 台目は codes の削除で失敗させる。
    ddb.add_client_error(
        "delete_item",
        service_error_code="ProvisionedThroughputExceededException",
        service_message=f"the key {_SENTINEL_LAB_CODE} was throttled",
    )
    # 2 台目は最後まで通す。
    ddb.add_response(
        "query",
        {"Items": [], "Count": 0, "ScannedCount": 0},
        {"TableName": ANY, "KeyConditionExpression": ANY, "ProjectionExpression": ANY},
    )
    ddb.add_response("delete_item", {}, {"TableName": ANY, "Key": {"labId": _LAB_B}})

    reaper.handler({}, _FakeReapContext())

    _, lines = _audit_lines(capsys)
    assert len(lines) == 1
    assert lines[0]["outcome"] == "ok"
    assert len(lines[0]["failedLabs"]) == 1
    assert lines[0]["deleted"]["labs"] == 1


def test_reap_line_hides_codes_and_exception_messages(reaper, stubs, frozen_now, capsys):
    """記録に配布コードの値も例外のメッセージも入らない（AC2.4.1・AC2.4.2・BR4.2）。

    boto3 の例外メッセージには操作の対象（表名・キー値＝配布コードそのもの）が
    混ざりうる。残すのは例外のクラス名までである。
    """
    ddb, mvm = stubs
    _expect_scan(
        ddb,
        [
            _lab_item(
                _LAB_A,
                _MVM_A,
                ttl=_EXPIRED_TTL,
                code=_SENTINEL_LAB_CODE,
                kernel_code=_SENTINEL_KERNEL_CODE,
            )
        ],
    )
    _expect_list_microvms(mvm, {})
    ddb.add_client_error(
        "delete_item",
        service_error_code="ProvisionedThroughputExceededException",
        service_message=f"{_SENTINEL_EXC_MESSAGE} key={_SENTINEL_LAB_CODE}",
    )

    reaper.handler({}, _FakeReapContext())

    out, lines = _audit_lines(capsys)
    _assert_no_secrets(out)
    # クラス名までは残る（残らないと何が起きたかが分からない）。
    assert lines[0]["failedLabs"][0]["error"] == "ProvisionedThroughputExceededException"
