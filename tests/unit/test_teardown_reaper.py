"""`LabReaper` の掃除（U5）の単体テスト。

観点は 3 つ。

1. 掃除を起こす 2 つの経路（ttl 超過・MicroVM の実体なし）で 3 種が
   `codes` → `progress` → `labs` の順に消えること（BR1.1・BR1.2・BR3.1・NFR6.1）
2. 実体があって `state` だけ違うラボでは掃除が起きないこと（BR4.4・NFR-U5-R3）
3. 1 ラボの失敗が周期を止めず、失敗したラボが `labId` と操作名つきで戻り値に
   出ること（BR4.1・BR4.2・NFR6.4・NFR-U5-R1・O2・O3）

boto3 は botocore Stubber 一本化で止める（`project.md` の Mandated）。`moto` は使わず、
実 AWS には一切出ない。

**Stubber を当てる先が 3 つある。** `labs`（`table`）と `codes`（`codes_table`）と
`progress`（`progress_table`）はどれも同じ `boto3.resource` から作られているので
下敷きのクライアントは 1 つで、積んだ応答は**呼ばれた順に**消費される。つまり
Stubber の積み順がそのまま「削除の順番の検証」になる。`lambda-microvms` は別。
"""

from __future__ import annotations

import copy

import pytest
from boto3.dynamodb.conditions import Key
from botocore.stub import ANY, Stubber

# ダミーの固定値。実機の labId・配布コード・account id・ARN は書かない
# （`project.md` の Forbidden）。
_LAB_A = "lab-test-0001"
_LAB_B = "lab-test-0002"
_MVM_A = "mvm-aaaaaaaaaaaaaaaa"
_MVM_B = "mvm-bbbbbbbbbbbbbbbb"
_CODE_A = "lab-aaaaaa"
_KERNEL_A = "lab-bbbbbb"
_CODE_B = "lab-cccccc"
_KERNEL_B = "lab-dddddd"

# 時刻の基準。`ttl` がこれより小さい行が掃除の対象になる。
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


@pytest.fixture
def ddb_calls(reaper):
    """DynamoDB への呼び出しを、表をまたいで呼ばれた順に控える。

    Stubber の積み順でも順番は縛れるが、「何がどの順に呼ばれたか」を
    テストの本文で読めるようにしておく（`codes` → `progress` → `labs`）。
    """
    calls: list[tuple[str, str]] = []

    def _record(params, model=None, **kwargs):
        calls.append((params.get("TableName", ""), model.name if model else "?"))

    events = reaper.table.meta.client.meta.events
    events.register("before-parameter-build.dynamodb", _record)
    try:
        yield calls
    finally:
        events.unregister("before-parameter-build.dynamodb", _record)


def _lab_item(
    lab_id,
    microvm_id,
    *,
    ttl=_FRESH_TTL,
    state="RUNNING",
    code=None,
    kernel_code=None,
):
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

    サービスモデルが必須にしている項目（`imageArn`・`imageVersion`・`startedAt`）を
    省くと Stubber の応答検証で落ちるので揃える。account id はダミー。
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


def _expect_code_delete(ddb, code):
    ddb.add_response("delete_item", {}, {"TableName": ANY, "Key": {"code": code}})


def _expect_progress_query(ddb, lab_id, task_ids=()):
    """`labId` 配下の進捗行の問い合わせ。

    Stubber が見るのは resource 層が条件式へ変換する前の値なので、期待にも
    `Key("labId").eq(lab_id)` をそのまま置く。別の `labId` で引いていれば落ちる
    （BR1.5・NFR-U5-S5）。
    """
    ddb.add_response(
        "query",
        {
            "Items": [
                {"labId": {"S": lab_id}, "taskId": {"S": task_id}} for task_id in task_ids
            ],
            "Count": len(task_ids),
            "ScannedCount": len(task_ids),
        },
        {
            "TableName": ANY,
            "KeyConditionExpression": Key("labId").eq(lab_id),
            "ProjectionExpression": ANY,
        },
    )


def _expect_progress_delete(ddb, lab_id, task_id):
    ddb.add_response(
        "delete_item", {}, {"TableName": ANY, "Key": {"labId": lab_id, "taskId": task_id}}
    )


def _expect_lab_delete(ddb, lab_id):
    ddb.add_response("delete_item", {}, {"TableName": ANY, "Key": {"labId": lab_id}})


def _expect_teardown(ddb, lab_id, *, code, kernel_code, task_ids=()):
    """1 ラボ分の掃除の期待を、`codes` → `progress` → `labs` の順に積む。"""
    if code is not None:
        _expect_code_delete(ddb, code)
    if kernel_code is not None:
        _expect_code_delete(ddb, kernel_code)
    _expect_progress_query(ddb, lab_id, task_ids)
    for task_id in task_ids:
        _expect_progress_delete(ddb, lab_id, task_id)
    _expect_lab_delete(ddb, lab_id)


def _table_names(reaper):
    return reaper.codes_table.name, reaper.progress_table.name, reaper.table.name


# --- 掃除の 2 経路 -----------------------------------------------------------
def test_expired_lab_is_torn_down(reaper, stubs, frozen_now):
    """ttl 超過ラボで 3 種が消える（BR1.1・BR1.2・NFR6.1）。

    実体が残っているので先に MicroVM を終了させる（BR3.4）。
    """
    ddb, mvm = stubs
    _expect_scan(
        ddb,
        [_lab_item(_LAB_A, _MVM_A, ttl=_EXPIRED_TTL, code=_CODE_A, kernel_code=_KERNEL_A)],
    )
    _expect_list_microvms(mvm, {_MVM_A: "RUNNING"})
    mvm.add_response("terminate_microvm", {})
    _expect_teardown(ddb, _LAB_A, code=_CODE_A, kernel_code=_KERNEL_A, task_ids=("Q1", "Q2"))

    result = reaper.handler({}, None)

    assert result["deleted"] == {"labs": 1, "codes": 2, "progress": 2}
    assert result["teardownLabs"] == {"expired": 1, "orphaned": 0, "malformed": 0}
    assert result["failedLabs"] == []
    ddb.assert_no_pending_responses()
    mvm.assert_no_pending_responses()


def test_orphaned_lab_is_torn_down(reaper, stubs, frozen_now):
    """MicroVM の実体が無いラボ（自己修復）でも 3 種が消える（BR1.2）。

    実体が無いので MicroVM の終了は呼ばない。`labs` 行だけを消すと、残った
    `codes` 行と `progress` 行への到達手段が同時に失われる。
    """
    ddb, mvm = stubs
    _expect_scan(
        ddb, [_lab_item(_LAB_A, _MVM_A, code=_CODE_A, kernel_code=_KERNEL_A)]
    )
    _expect_list_microvms(mvm, {})
    _expect_teardown(ddb, _LAB_A, code=_CODE_A, kernel_code=_KERNEL_A, task_ids=("Q1",))

    result = reaper.handler({}, None)

    assert result["deleted"] == {"labs": 1, "codes": 2, "progress": 1}
    assert result["teardownLabs"] == {"expired": 0, "orphaned": 1, "malformed": 0}
    assert result["reconciledLabs"] == 0
    ddb.assert_no_pending_responses()
    mvm.assert_no_pending_responses()


def test_state_only_drift_does_not_tear_down(reaper, stubs, frozen_now):
    """実体があって `state` だけ違うラボでは掃除が起きない（BR4.4・NFR-U5-R3）。

    稼働中のラボなので、ここで掃除を起こすと受講者が作業中に資格情報と進捗を失う。
    `codes` と `progress` の期待を 1 つも積まないので、触れればその場で落ちる。

    2026-12-07 に、state の上書きへ「行があり、state が走査で読んだ値のまま」の条件式を
    足した。期待値にも条件式と、走査で読んだ値（`:scanned`）を足してある。
    """
    ddb, mvm = stubs
    _expect_scan(
        ddb,
        [_lab_item(_LAB_A, _MVM_A, state="RUNNING", code=_CODE_A, kernel_code=_KERNEL_A)],
    )
    _expect_list_microvms(mvm, {_MVM_A: "SUSPENDED"})
    ddb.add_response(
        "update_item",
        {},
        {
            "TableName": ANY,
            "Key": {"labId": _LAB_A},
            "UpdateExpression": ANY,
            "ConditionExpression": "attribute_exists(labId) AND #s = :scanned",
            "ExpressionAttributeNames": {"#s": "state"},
            "ExpressionAttributeValues": {":s": "SUSPENDED", ":scanned": "RUNNING"},
        },
    )

    result = reaper.handler({}, None)

    assert result["reconciledLabs"] == 1
    assert result["deleted"] == {"labs": 0, "codes": 0, "progress": 0}
    assert result["teardownLabs"] == {"expired": 0, "orphaned": 0, "malformed": 0}
    ddb.assert_no_pending_responses()


def test_teardown_order_is_codes_progress_labs(reaper, stubs, frozen_now, ddb_calls):
    """削除の順番が `codes` → `progress` → `labs` である（BR3.1）。"""
    ddb, mvm = stubs
    _expect_scan(
        ddb,
        [_lab_item(_LAB_A, _MVM_A, ttl=_EXPIRED_TTL, code=_CODE_A, kernel_code=_KERNEL_A)],
    )
    _expect_list_microvms(mvm, {})
    _expect_teardown(ddb, _LAB_A, code=_CODE_A, kernel_code=_KERNEL_A, task_ids=("Q1",))

    reaper.handler({}, None)

    codes_name, progress_name, labs_name = _table_names(reaper)
    assert ddb_calls == [
        (labs_name, "Scan"),
        (codes_name, "DeleteItem"),
        (codes_name, "DeleteItem"),
        (progress_name, "Query"),
        (progress_name, "DeleteItem"),
        (labs_name, "DeleteItem"),
    ]


# --- 部分失敗と周期の続行 ----------------------------------------------------
def test_one_failure_does_not_stop_the_cycle(reaper, stubs, frozen_now):
    """1 ラボの掃除が失敗しても、次のラボの掃除が続く（BR4.1・NFR-U5-R1）。

    囲まないと 1 件の失敗で関数ごと落ち、走査順の後ろにあるラボはその周期では
    掃除されない。どのラボが巻き込まれるかは走査順に依存するので制御できない。
    """
    ddb, mvm = stubs
    _expect_scan(
        ddb,
        [
            _lab_item(_LAB_A, _MVM_A, ttl=_EXPIRED_TTL, code=_CODE_A, kernel_code=_KERNEL_A),
            _lab_item(_LAB_B, _MVM_B, ttl=_EXPIRED_TTL, code=_CODE_B, kernel_code=_KERNEL_B),
        ],
    )
    _expect_list_microvms(mvm, {})
    # 1 台目: 受講者コードの削除で失敗させる。以降の期待を積まないので、`labs` 行の
    # 削除へ進めばその場で落ちる（BR3.2）。
    ddb.add_client_error(
        "delete_item", service_error_code="ProvisionedThroughputExceededException"
    )
    # 2 台目: 最後まで通る。
    _expect_teardown(ddb, _LAB_B, code=_CODE_B, kernel_code=_KERNEL_B, task_ids=("Q1",))

    result = reaper.handler({}, None)

    assert result["deleted"] == {"labs": 1, "codes": 2, "progress": 1}
    assert result["teardownLabs"] == {"expired": 1, "orphaned": 0, "malformed": 0}
    assert len(result["failedLabs"]) == 1
    assert result["failedLabs"][0]["labId"] == _LAB_A
    ddb.assert_no_pending_responses()


def test_failed_lab_carries_lab_id_and_step(reaper, stubs, frozen_now):
    """失敗したラボが `failedLabs` に `labId` と `step` 付きで入る（NFR-U5-O2・O3・BR4.2）。

    `step` は `microvm` / `codes` / `progress` / `labs` の 4 値に固定する。これが
    「権限不足か表の不在か」の切り分けを 1 周期で済ませる手がかりになる。

    `error` は例外のクラス名。botocore はサービスモデルに載っているエラーだけ
    `ClientError` の派生クラスを作るので、`AccessDeniedException` のような
    モデル外のものは `ClientError` のままになる。どちらもクラス名であって
    メッセージではない（NFR-U5-S1）。
    """
    ddb, mvm = stubs
    _expect_scan(
        ddb,
        [_lab_item(_LAB_A, _MVM_A, ttl=_EXPIRED_TTL, code=_CODE_A, kernel_code=_KERNEL_A)],
    )
    _expect_list_microvms(mvm, {})
    _expect_code_delete(ddb, _CODE_A)
    _expect_code_delete(ddb, _KERNEL_A)
    _expect_progress_query(ddb, _LAB_A, ("Q1",))
    ddb.add_client_error("delete_item", service_error_code="AccessDeniedException")

    result = reaper.handler({}, None)

    assert result["failedLabs"] == [
        {"labId": _LAB_A, "step": "progress", "error": "ClientError"}
    ]
    # labs 行は残る。次の周期で同じラボがもう一度拾われる（BR3.2・BR4.3・NFR6.2）。
    assert result["deleted"]["labs"] == 0
    ddb.assert_no_pending_responses()


def test_microvm_terminate_failure_stops_before_ledger(reaper, stubs, frozen_now):
    """MicroVM の終了が失敗したら台帳に進まない（BR3.4・NFR5.1）。

    台帳側の期待を 1 つも積まないので、`codes` でも `labs` でも触れば落ちる。
    """
    ddb, mvm = stubs
    _expect_scan(
        ddb,
        [_lab_item(_LAB_A, _MVM_A, ttl=_EXPIRED_TTL, code=_CODE_A, kernel_code=_KERNEL_A)],
    )
    _expect_list_microvms(mvm, {_MVM_A: "RUNNING"})
    mvm.add_client_error("terminate_microvm", service_error_code="InternalServerException")

    result = reaper.handler({}, None)

    assert result["failedLabs"] == [
        {"labId": _LAB_A, "step": "microvm", "error": "InternalServerException"}
    ]
    assert result["deleted"] == {"labs": 0, "codes": 0, "progress": 0}
    ddb.assert_no_pending_responses()


def test_cycle_result_shape(reaper, stubs, frozen_now):
    """1 周期の戻り値の形（BR4.2・NFR6.4・NFR-U5-O1・O4）。

    `deleted` の 3 キー・`teardownLabs` の 3 キー・`reconciledLabs`・`failedLabs`・
    `ledgerSize` のちょうど 5 項目。`ledgerSize` は既存のまま走査した行数。

    `teardownLabs` は 2026-12-07 に 2 キーから 3 キーになった。`malformed`（台帳の
    壊れた行を消した台数）を足しただけで、`expired` と `orphaned` の名前と意味は
    変えていない。
    """
    ddb, mvm = stubs
    _expect_scan(ddb, [_lab_item(_LAB_A, _MVM_A, code=_CODE_A, kernel_code=_KERNEL_A)])
    _expect_list_microvms(mvm, {_MVM_A: "RUNNING"})

    result = reaper.handler({}, None)

    assert set(result) == {
        "deleted",
        "teardownLabs",
        "reconciledLabs",
        "failedLabs",
        "ledgerSize",
    }
    assert set(result["deleted"]) == {"labs", "codes", "progress"}
    assert set(result["teardownLabs"]) == {"expired", "orphaned", "malformed"}
    assert result["ledgerSize"] == 1
    assert result["reconciledLabs"] == 0
    assert result["failedLabs"] == []
    # 旧キー名は残さない（戻り値を読む実装は現状どこにも無い）。
    assert "expired" not in result
    assert "reconciled" not in result


def test_teardown_counts_are_split_by_route(reaper, stubs, frozen_now):
    """`teardownLabs.expired` と `.orphaned` が経路ごとに数えられる（NFR-U5-O4）。

    NFR6.3（ttl 超過から 15 分以内）の分母に使うのは `expired` の側である。
    `deleted` の方は経路で割らず合算する。
    """
    ddb, mvm = stubs
    _expect_scan(
        ddb,
        [
            _lab_item(_LAB_A, _MVM_A, ttl=_EXPIRED_TTL, code=_CODE_A, kernel_code=_KERNEL_A),
            _lab_item(_LAB_B, _MVM_B, code=_CODE_B, kernel_code=_KERNEL_B),
        ],
    )
    # どちらも実体が無い。1 台目は ttl 超過の経路、2 台目は実体なしの経路に入る。
    _expect_list_microvms(mvm, {})
    _expect_teardown(ddb, _LAB_A, code=_CODE_A, kernel_code=_KERNEL_A)
    _expect_teardown(ddb, _LAB_B, code=_CODE_B, kernel_code=_KERNEL_B)

    result = reaper.handler({}, None)

    assert result["teardownLabs"] == {"expired": 1, "orphaned": 1, "malformed": 0}
    assert result["deleted"] == {"labs": 2, "codes": 4, "progress": 0}
    assert result["failedLabs"] == []


def test_teardown_is_idempotent(reaper, stubs, frozen_now):
    """すでに消えている行への削除が失敗にならない（NFR-U5-R2・BR4.3）。

    DynamoDB の削除は対象が無くても成功する。条件式を付けないので、2 回目の掃除も
    同じ経路をそのまま通る。`progress` の問い合わせが 0 件でも失敗ではない（BR1.3）。
    """
    ddb, mvm = stubs
    # 1 周期目の掃除で行が消えた後の状態（`labs` 行はまだ残っているが配布コード行と
    # 進捗行は無い、という部分失敗の後の形）をもう一度掃除する。
    _expect_scan(
        ddb,
        [_lab_item(_LAB_A, _MVM_A, ttl=_EXPIRED_TTL, code=_CODE_A, kernel_code=_KERNEL_A)],
    )
    _expect_list_microvms(mvm, {})
    _expect_code_delete(ddb, _CODE_A)
    _expect_code_delete(ddb, _KERNEL_A)
    _expect_progress_query(ddb, _LAB_A, ())
    _expect_lab_delete(ddb, _LAB_A)

    result = reaper.handler({}, None)

    assert result["failedLabs"] == []
    assert result["deleted"] == {"labs": 1, "codes": 2, "progress": 0}


def test_missing_kernel_code_is_skipped(reaper, stubs, frozen_now):
    """控えが無い `labs` 行では、その 1 件を飛ばして残りを消す（BR2.3）。

    U5 より前に払い出された行には `kernelCode` が無い。属性の欠落だけで掃除全体が
    止まると、消せるはずの行まで残る。
    """
    ddb, mvm = stubs
    _expect_scan(
        ddb, [_lab_item(_LAB_A, _MVM_A, ttl=_EXPIRED_TTL, code=_CODE_A)]
    )
    _expect_list_microvms(mvm, {})
    _expect_teardown(ddb, _LAB_A, code=_CODE_A, kernel_code=None, task_ids=("Q1",))

    result = reaper.handler({}, None)

    assert result["deleted"] == {"labs": 1, "codes": 1, "progress": 1}
    assert result["failedLabs"] == []
    ddb.assert_no_pending_responses()


def test_failure_record_hides_secrets(reaper, stubs, frozen_now):
    """失敗の記録にメッセージも配布コードの値も入らない（NFR-U5-S1・BR2.2）。

    boto3 の例外メッセージには操作の対象（表名・キー値＝配布コードそのもの）が
    混ざりうる。例外をそのまま流すと秘匿値が証跡に出る。残すのはクラス名まで。
    """
    ddb, mvm = stubs
    _expect_scan(
        ddb,
        [_lab_item(_LAB_A, _MVM_A, ttl=_EXPIRED_TTL, code=_CODE_A, kernel_code=_KERNEL_A)],
    )
    _expect_list_microvms(mvm, {})
    ddb.add_client_error(
        "delete_item",
        service_error_code="ResourceNotFoundException",
        service_message=f"Requested resource not found: code {_CODE_A}",
    )

    result = reaper.handler({}, None)

    record = result["failedLabs"][0]
    assert set(record) == {"labId", "step", "error"}
    assert record == {"labId": _LAB_A, "step": "codes", "error": "ResourceNotFoundException"}
    rendered = repr(result)
    assert _CODE_A not in rendered
    assert _KERNEL_A not in rendered
    assert "not found" not in rendered


def test_reaper_never_writes_attributes_on_foreign_tables(reaper, stubs, frozen_now):
    """所有しない 2 表には削除（と `progress` の問い合わせ）しかしない（BR5.1・BR5.4）。

    `codes` 表と `progress` 表に対する操作を記録し、`PutItem` / `UpdateItem` が
    1 件も無いことを確かめる。IAM 側でも書き込みを与えないので 2 重で縛る。
    """
    ddb, mvm = stubs
    calls: list[tuple[str, str]] = []

    def _record(params, model=None, **kwargs):
        calls.append((params.get("TableName", ""), model.name if model else "?"))

    events = reaper.table.meta.client.meta.events
    events.register("before-parameter-build.dynamodb", _record)
    try:
        _expect_scan(
            ddb,
            [
                _lab_item(
                    _LAB_A, _MVM_A, ttl=_EXPIRED_TTL, code=_CODE_A, kernel_code=_KERNEL_A
                )
            ],
        )
        _expect_list_microvms(mvm, {})
        _expect_teardown(
            ddb, _LAB_A, code=_CODE_A, kernel_code=_KERNEL_A, task_ids=("Q1",)
        )
        reaper.handler({}, None)
    finally:
        events.unregister("before-parameter-build.dynamodb", _record)

    codes_name, progress_name, _labs_name = _table_names(reaper)
    foreign = [op for table, op in calls if table in (codes_name, progress_name)]
    assert foreign == ["DeleteItem", "DeleteItem", "Query", "DeleteItem"]
    assert "PutItem" not in foreign
    assert "UpdateItem" not in foreign


def test_teardown_does_not_cross_lab_boundary(reaper, stubs, frozen_now):
    """掃除は `labId` の境界を越えない（BR1.5・NFR-U5-S5）。

    稼働中の別ラボ（`_LAB_B`）の配布コードも進捗も削除対象に入らない。削除のキーの
    出どころは `labs` 行の控えと、その `labId` 配下の問い合わせ結果だけである。
    """
    ddb, mvm = stubs
    deleted_keys: list[dict] = []

    def _record(params, model=None, **kwargs):
        if model is not None and model.name == "DeleteItem":
            deleted_keys.append(copy.deepcopy(params.get("Key", {})))

    events = reaper.table.meta.client.meta.events
    events.register("before-parameter-build.dynamodb", _record)
    try:
        _expect_scan(
            ddb,
            [
                _lab_item(
                    _LAB_A, _MVM_A, ttl=_EXPIRED_TTL, code=_CODE_A, kernel_code=_KERNEL_A
                ),
                _lab_item(_LAB_B, _MVM_B, code=_CODE_B, kernel_code=_KERNEL_B),
            ],
        )
        # 2 台目は実体があって state も一致するので、何も起きない。
        _expect_list_microvms(mvm, {_MVM_B: "RUNNING"})
        _expect_teardown(ddb, _LAB_A, code=_CODE_A, kernel_code=_KERNEL_A, task_ids=("Q1",))
        result = reaper.handler({}, None)
    finally:
        events.unregister("before-parameter-build.dynamodb", _record)

    assert result["deleted"] == {"labs": 1, "codes": 2, "progress": 1}
    assert result["reconciledLabs"] == 0
    rendered = repr(deleted_keys)
    assert _CODE_B not in rendered
    assert _KERNEL_B not in rendered
    assert _LAB_B not in rendered
