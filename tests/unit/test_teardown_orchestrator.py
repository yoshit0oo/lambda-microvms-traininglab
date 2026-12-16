"""`LabOrchestrator` 側の掃除（U5）の単体テスト。

観点は 2 つ。

1. 払い出しのときに MicroVM 用コードの控え（`kernelCode`）を `labs` 行へ書き、
   その値を応答にも一覧にも出さないこと（BR2.1・BR2.2・NFR-U5-S1）
2. `DELETE /labs/{labId}` が 3 種を `codes` → `progress` → `labs` の順に消し、
   途中で失敗したら `labs` 行を残して 5xx を返すこと（BR1.1〜BR1.4・BR2.3・
   BR3.1〜BR3.4・NFR6.1・NFR6.2・NFR5.1）

boto3 は botocore Stubber 一本化で止める（`project.md` の Mandated）。`moto` は使わず、
実 AWS には一切出ない。

**Stubber を当てる先が 2 つある。** `labs` 表（`table`）と `codes` 表（`codes_table`）は
同じ resource から作られているので下敷きのクライアントが 1 つで、積んだ応答は
呼ばれた順に消費される。一方 `progress` 表（`progress_table`）は受け口専用の別
resource（タイムアウトとリトライが別設定）なので、別の Stubber になる。
この分かれ方のおかげで「`codes` → `labs`」の順は 1 つの Stubber の積み順で縛れる。
`progress` が `codes` と `labs` の間に入ることは、`progress` の Stubber に期待を
積まずに `labs` の削除を積むと落ちる形（＝呼び出し自体の記録）で確かめる。

既存のテスト（`test_orchestrator_provisioning.py` ほか）の作りには手を入れない。
"""

from __future__ import annotations

import copy
import io
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest import mock

import pytest
from boto3.dynamodb.conditions import Key
from botocore.stub import ANY, Stubber

# ダミーの固定値。実機の labId・配布コード・account id・ARN は書かない
# （`project.md` の Forbidden）。
_LAB_ID = "lab-test-0001"
_OTHER_LAB_ID = "lab-test-0002"
_MICROVM_ID = "mvm-0123456789abcdef"
_ENDPOINT = "https://mvm-0123456789abcdef.lambda-microvms.test.invalid"
_CONTROL_PLANE_URL = "https://control-plane.test.invalid"
_TRAINEE_CODE = "lab-aaaaaa"
_KERNEL_CODE = "lab-bbbbbb"


# --- 共通の足場 --------------------------------------------------------------
@pytest.fixture
def stubs(orchestrator):
    """`labs`＋`codes` の Stubber、`progress` の Stubber、`lambda-microvms` の Stubber。

    3 つ目まで含めて 1 つの fixture にしているのは、どのテストでも「積んでいない
    呼び出しが来たら落ちる」状態を全系統に掛けたいため。
    """
    ledger = Stubber(orchestrator.table.meta.client)
    progress = Stubber(orchestrator.progress_table.meta.client)
    mvm = Stubber(orchestrator.microvm)
    ledger.activate()
    progress.activate()
    mvm.activate()
    try:
        yield ledger, progress, mvm
    finally:
        ledger.deactivate()
        progress.deactivate()
        mvm.deactivate()


@pytest.fixture
def ddb_calls(orchestrator):
    """DynamoDB への呼び出しを、3 表をまたいで**呼ばれた順に**控える。

    `labs`＋`codes` と `progress` は別のクライアントなので、Stubber の積み順だけでは
    「`progress` が `codes` と `labs` の間に入る」ことを示せない。表名と操作名の
    並びを 1 本の列として持つことで、`codes` → `progress` → `labs` の順（BR3.1）を
    そのまま確かめられる。

    `before-parameter-build.dynamodb` は dynamodb の全操作に当たる（botocore の
    イベント名は階層なので、接頭辞で登録すると下位も拾う）。
    """
    calls: list[tuple[str, str, dict]] = []

    def _record(params, model=None, **kwargs):
        calls.append(
            (
                params.get("TableName", ""),
                model.name if model is not None else "?",
                copy.deepcopy(params.get("Key", {})),
            )
        )

    systems = [
        orchestrator.table.meta.client.meta.events,
        orchestrator.progress_table.meta.client.meta.events,
    ]
    for events in systems:
        events.register("before-parameter-build.dynamodb", _record)
    try:
        yield calls
    finally:
        for events in systems:
            events.unregister("before-parameter-build.dynamodb", _record)


def _microvm_payload(state="RUNNING"):
    """`lambda-microvms` の応答の最小形。Stubber がサービスモデルで検証するので必須項目を揃える。"""
    return {
        "microvmId": _MICROVM_ID,
        "state": state,
        "endpoint": _ENDPOINT,
        "imageArn": "arn:aws:lambda:ap-northeast-1:000000000000:microvm-image/traininglab-test",
        "imageVersion": "1",
        "maximumDurationInSeconds": 28800,
        "startedAt": datetime(2026, 10, 8, 0, 0, 0, tzinfo=timezone.utc),
    }


def _lab_item(lab_id=_LAB_ID, *, code=_TRAINEE_CODE, kernel_code=_KERNEL_CODE):
    """`labs` 行の DynamoDB 表現（`get_item` の応答に積む形）。"""
    item = {
        "labId": {"S": lab_id},
        "microvmId": {"S": _MICROVM_ID},
        "endpoint": {"S": _ENDPOINT},
        "state": {"S": "RUNNING"},
        "createdAt": {"N": "1760000000"},
        "lastActiveAt": {"N": "1760000000"},
        "ttl": {"N": "1760028800"},
    }
    if code is not None:
        item["code"] = {"S": code}
    if kernel_code is not None:
        item["kernelCode"] = {"S": kernel_code}
    return item


def _expect_get_lab(ledger, lab_id=_LAB_ID, **item_kwargs):
    ledger.add_response(
        "get_item",
        {"Item": _lab_item(lab_id, **item_kwargs)},
        {"TableName": ANY, "Key": {"labId": lab_id}},
    )


def _expect_microvm_teardown(mvm):
    """削除の入口で呼ばれる MicroVM の 3 呼び出し（状態確認 → 中断 → 終了）。

    `suspend_microvm` と `terminate_microvm` の応答はサービスモデル上 members が
    空なので、`{}` を積む（中身を入れると Stubber の応答検証で落ちる）。
    """
    mvm.add_response("get_microvm", _microvm_payload("RUNNING"))
    mvm.add_response("suspend_microvm", {})
    mvm.add_response("terminate_microvm", {})


def _expect_code_delete(ledger, code):
    ledger.add_response(
        "delete_item", {}, {"TableName": ANY, "Key": {"code": code}}
    )


def _expect_progress_query(progress, lab_id=_LAB_ID, task_ids=()):
    """`labId` 配下の進捗行の問い合わせ。

    Stubber が見るのは resource 層が条件式へ変換する前の値なので、期待にも
    `Key("labId").eq(lab_id)` の条件オブジェクトをそのまま置く。`ConditionBase` は
    等価比較を持つので、別の `labId` で引いていれば厳密一致で落ちる（BR1.5）。
    """
    progress.add_response(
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


def _expect_progress_delete(progress, task_id, lab_id=_LAB_ID):
    progress.add_response(
        "delete_item",
        {},
        {"TableName": ANY, "Key": {"labId": lab_id, "taskId": task_id}},
    )


def _expect_lab_delete(ledger, lab_id=_LAB_ID):
    ledger.add_response(
        "delete_item", {}, {"TableName": ANY, "Key": {"labId": lab_id}}
    )


# --- 払い出し側の足場（Step 2–3 の層） ---------------------------------------
class _FakeHttpResponse(io.BytesIO):
    """`urllib.request.urlopen` の戻り値の代替（with 文で使える最小限）。"""

    def __init__(self, status: int, payload):
        body = b"" if payload is None else json.dumps(payload).encode("utf-8")
        super().__init__(body)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False


@contextmanager
def _patched_urlopen(orchestrator):
    """`/admin/init` の送信を止める。中身は払い出しが成功する最小の応答。"""

    def _fake_urlopen(req, timeout=None):
        return _FakeHttpResponse(200, {"ok": True, "labId": "x", "controlPlaneReady": True})

    with mock.patch.object(orchestrator.urllib.request, "urlopen", _fake_urlopen):
        yield


def _expect_provision(mvm):
    mvm.add_response("run_microvm", _microvm_payload())
    mvm.add_response("get_microvm", _microvm_payload())
    mvm.add_response(
        "create_microvm_auth_token", {"authToken": {"X-aws-proxy-auth": "dummy-proxy-token"}}
    )


# --- Step 3: 払い出しの控え --------------------------------------------------
def test_labs_row_keeps_kernel_code(orchestrator, stubs, lambda_context, monkeypatch):
    """払い出しで `labs` 行に MicroVM 用コードの控えが書かれる（BR2.1・FR2.4）。

    Stubber の `expected_params` は厳密一致なので、`kernelCode` が書かれていなければ
    ここで落ちる。値は 2 件目に発行されたコード（MicroVM 用）である。
    """
    ledger, _progress, mvm = stubs
    monkeypatch.setattr(orchestrator, "API_ENDPOINT", _CONTROL_PLANE_URL)
    issued = iter([_TRAINEE_CODE, _KERNEL_CODE])
    monkeypatch.setattr(orchestrator, "_new_access_code", lambda: next(issued))
    _expect_provision(mvm)
    ledger.add_response("put_item", {}, {"TableName": ANY, "Item": ANY})  # trainee
    ledger.add_response("put_item", {}, {"TableName": ANY, "Item": ANY})  # kernel
    ledger.add_response(
        "put_item",
        {},
        {
            "TableName": orchestrator.table.name,
            "Item": {
                "labId": ANY,
                "microvmId": _MICROVM_ID,
                "endpoint": _ENDPOINT,
                "assignee": None,
                "code": _TRAINEE_CODE,
                "kernelCode": _KERNEL_CODE,
                "state": "RUNNING",
                "createdAt": ANY,
                "lastActiveAt": ANY,
                "ttl": ANY,
            },
        },
    )

    with _patched_urlopen(orchestrator):
        response = orchestrator.create_labs({"body": json.dumps({"count": 1})}, lambda_context())

    assert response["statusCode"] == 201
    ledger.assert_no_pending_responses()


def test_provision_response_hides_kernel_code(orchestrator, stubs, lambda_context, monkeypatch):
    """払い出しの応答に控えの値が現れない（BR2.2・NFR-U5-S1）。"""
    ledger, _progress, mvm = stubs
    monkeypatch.setattr(orchestrator, "API_ENDPOINT", _CONTROL_PLANE_URL)
    issued = iter([_TRAINEE_CODE, _KERNEL_CODE])
    monkeypatch.setattr(orchestrator, "_new_access_code", lambda: next(issued))
    _expect_provision(mvm)
    for _ in range(3):
        ledger.add_response("put_item", {}, {"TableName": ANY, "Item": ANY})

    with _patched_urlopen(orchestrator):
        response = orchestrator.create_labs({"body": json.dumps({"count": 1})}, lambda_context())

    body = json.loads(response["body"])
    assert body["labs"][0]["code"] == _TRAINEE_CODE
    assert "kernelCode" not in body["labs"][0]
    assert _KERNEL_CODE not in response["body"]


@pytest.mark.parametrize("role", ["instructor", "trainee"])
def test_list_labs_hides_kernel_code(orchestrator, stubs, role):
    """一覧の応答に控えの値が現れない（BR2.2・NFR-U5-S1）。

    講師には受講者コードを見せるが、MicroVM 用コードはどちらの役でも出さない。
    一覧は返す項目を明示的に組み立てる許可リスト方式なので、台帳に属性が増えても
    応答には漏れない。その性質をここで縛る。
    """
    ledger, _progress, _mvm = stubs
    ledger.add_response(
        "scan",
        {"Items": [_lab_item()], "Count": 1, "ScannedCount": 1},
        {"TableName": ANY},
    )

    only = None if role == "instructor" else _LAB_ID
    response = orchestrator.list_labs(role=role, only_lab_id=only)

    assert response["statusCode"] == 200
    assert _KERNEL_CODE not in response["body"]
    assert "kernelCode" not in response["body"]
    labs = json.loads(response["body"])["labs"]
    assert len(labs) == 1
    if role == "instructor":
        assert labs[0]["code"] == _TRAINEE_CODE
    else:
        assert "code" not in labs[0]


# --- Step 5: `delete_lab` の掃除 ---------------------------------------------
def test_delete_lab_removes_three_kinds_in_order(orchestrator, stubs, ddb_calls):
    """3 種を `codes` → `progress` → `labs` の順に消して 204 を返す（BR1.1・BR3.1・NFR6.1）。

    `labs` 行を最後に回すのは、その行が到達手段（`code`・`kernelCode`・`labId`）
    そのものだから。順番は表名と操作名の並びで直接確かめる。
    """
    ledger, progress, mvm = stubs
    _expect_get_lab(ledger)
    _expect_microvm_teardown(mvm)
    _expect_code_delete(ledger, _TRAINEE_CODE)
    _expect_code_delete(ledger, _KERNEL_CODE)
    _expect_progress_query(progress, task_ids=("Q1", "Q2"))
    _expect_progress_delete(progress, "Q1")
    _expect_progress_delete(progress, "Q2")
    _expect_lab_delete(ledger)

    response = orchestrator.delete_lab(_LAB_ID)

    assert response["statusCode"] == 204
    ledger.assert_no_pending_responses()
    progress.assert_no_pending_responses()
    mvm.assert_no_pending_responses()

    codes_name = orchestrator.codes_table.name
    progress_name = orchestrator.progress_table.name
    labs_name = orchestrator.table.name
    assert [(table, op) for table, op, _key in ddb_calls] == [
        (labs_name, "GetItem"),
        (codes_name, "DeleteItem"),
        (codes_name, "DeleteItem"),
        (progress_name, "Query"),
        (progress_name, "DeleteItem"),
        (progress_name, "DeleteItem"),
        (labs_name, "DeleteItem"),
    ]


def test_delete_lab_removes_both_code_rows(orchestrator, stubs, ddb_calls):
    """配布コード行を 2 件（受講者用と MicroVM 用）消す（BR1.4・BR2.1）。

    片方だけ消して終わると、MicroVM 用コードが生き残り、ラボが終わった後も採点報告の
    受け口を通せる。
    """
    ledger, progress, mvm = stubs
    _expect_get_lab(ledger)
    _expect_microvm_teardown(mvm)
    _expect_code_delete(ledger, _TRAINEE_CODE)
    _expect_code_delete(ledger, _KERNEL_CODE)
    _expect_progress_query(progress)
    _expect_lab_delete(ledger)

    response = orchestrator.delete_lab(_LAB_ID)

    assert response["statusCode"] == 204
    codes_name = orchestrator.codes_table.name
    # 控えた時点でキーは DynamoDB の AttributeValue 形式（`{"S": ...}`）に変換済み。
    deleted_codes = [
        key["code"]["S"]
        for table, op, key in ddb_calls
        if table == codes_name and op == "DeleteItem"
    ]
    assert deleted_codes == [_TRAINEE_CODE, _KERNEL_CODE]


def test_delete_lab_with_no_progress_rows(orchestrator, stubs):
    """採点が 1 回も無いラボ（`progress` 行 0 件）でも掃除が完了する（BR1.3）。"""
    ledger, progress, mvm = stubs
    _expect_get_lab(ledger)
    _expect_microvm_teardown(mvm)
    _expect_code_delete(ledger, _TRAINEE_CODE)
    _expect_code_delete(ledger, _KERNEL_CODE)
    _expect_progress_query(progress, task_ids=())
    _expect_lab_delete(ledger)

    response = orchestrator.delete_lab(_LAB_ID)

    assert response["statusCode"] == 204
    progress.assert_no_pending_responses()


def test_delete_lab_keeps_lab_row_when_code_delete_fails(orchestrator, stubs):
    """`codes` の削除が失敗したら `labs` 行を消さず 5xx を返す（BR3.2・BR3.3・NFR6.2）。

    `labs` 行の削除を Stubber に積まないので、呼ばれればその時点で落ちる。
    """
    ledger, progress, mvm = stubs
    _expect_get_lab(ledger)
    _expect_microvm_teardown(mvm)
    ledger.add_client_error(
        "delete_item", service_error_code="ProvisionedThroughputExceededException"
    )

    response = orchestrator.delete_lab(_LAB_ID)

    assert response["statusCode"] >= 500
    progress.assert_no_pending_responses()
    ledger.assert_no_pending_responses()


def test_delete_lab_keeps_lab_row_when_progress_delete_fails(orchestrator, stubs):
    """`progress` の削除が失敗したら `labs` 行を消さず 5xx を返す（BR3.2・BR3.3・NFR6.2）。"""
    ledger, progress, mvm = stubs
    _expect_get_lab(ledger)
    _expect_microvm_teardown(mvm)
    _expect_code_delete(ledger, _TRAINEE_CODE)
    _expect_code_delete(ledger, _KERNEL_CODE)
    _expect_progress_query(progress, task_ids=("Q1",))
    progress.add_client_error(
        "delete_item", service_error_code="ProvisionedThroughputExceededException"
    )

    response = orchestrator.delete_lab(_LAB_ID)

    assert response["statusCode"] >= 500
    ledger.assert_no_pending_responses()


def test_delete_lab_stops_before_ledger_when_terminate_fails(orchestrator, stubs):
    """MicroVM の終了が失敗したら台帳に進まず 5xx を返す（BR3.4・NFR5.1）。

    台帳側の期待を 1 つも積まないので、`codes` でも `labs` でも触れば落ちる。
    """
    ledger, progress, mvm = stubs
    _expect_get_lab(ledger)
    mvm.add_response("get_microvm", _microvm_payload("SUSPENDED"))
    mvm.add_client_error("terminate_microvm", service_error_code="InternalServerException")

    response = orchestrator.delete_lab(_LAB_ID)

    assert response["statusCode"] >= 500
    ledger.assert_no_pending_responses()
    progress.assert_no_pending_responses()


def test_delete_lab_skips_missing_kernel_code(orchestrator, stubs):
    """控えが無い `labs` 行では、その 1 件を飛ばして残りを消す（BR2.3）。

    U5 より前に払い出された行には `kernelCode` が無い。属性の欠落だけで掃除全体が
    止まると、消せるはずの行まで残る。
    """
    ledger, progress, mvm = stubs
    _expect_get_lab(ledger, kernel_code=None)
    _expect_microvm_teardown(mvm)
    _expect_code_delete(ledger, _TRAINEE_CODE)
    _expect_progress_query(progress, task_ids=("Q1",))
    _expect_progress_delete(progress, "Q1")
    _expect_lab_delete(ledger)

    response = orchestrator.delete_lab(_LAB_ID)

    assert response["statusCode"] == 204
    ledger.assert_no_pending_responses()
    progress.assert_no_pending_responses()


def test_delete_lab_failure_record_hides_secrets(orchestrator, stubs, capsys):
    """失敗の記録に配布コードの値も例外のメッセージも入らない（NFR-U5-S1・BR2.2）。

    残すのは `labId`・失敗した操作名・例外のクラス名の 3 つだけ。boto3 の例外
    メッセージには操作の対象（表名・キー値＝配布コードそのもの）が混ざりうるため、
    メッセージを流すと秘匿値が証跡に出る。
    """
    ledger, progress, mvm = stubs
    _expect_get_lab(ledger)
    _expect_microvm_teardown(mvm)
    ledger.add_client_error(
        "delete_item",
        service_error_code="ProvisionedThroughputExceededException",
        service_message=f"the key {_TRAINEE_CODE} was throttled",
    )

    response = orchestrator.delete_lab(_LAB_ID)
    printed = capsys.readouterr().out

    assert response["statusCode"] >= 500
    # 記録に残る 3 つ（`labId`・失敗した操作名・例外のクラス名）。
    #
    # U4（u4-audit-logging）が素の `print(f"[teardown] ...")` を 5 キーの JSON 1 行へ
    # 置き換えたため（BR5.8）、確かめ方を `key=value` の部分一致から JSON の値の照合に
    # 直した。**確かめている内容は変わらない。** 秘匿値が出ないことを見る下の部分一致は
    # 捕捉した出力全文に対するままで、形式に依存しない。
    line = json.loads(next(l for l in printed.splitlines() if l.startswith("{")))
    assert line["labId"] == _LAB_ID
    assert line["step"] == "codes"
    # botocore は service_error_code ごとに `ClientError` の派生クラスを作るので、
    # クラス名はその具体名になる。クラス名までであってメッセージではない。
    assert line["error"] == "ProvisionedThroughputExceededException"
    # 残してはいけないもの。
    assert _TRAINEE_CODE not in printed
    assert _KERNEL_CODE not in printed
    assert "throttled" not in printed
    # 応答の本文にも秘匿値を載せない。
    assert _TRAINEE_CODE not in response["body"]
    assert _KERNEL_CODE not in response["body"]


def test_delete_lab_does_not_cross_lab_boundary(orchestrator, stubs):
    """削除のキーはその `labs` 行とその `labId` 配下に限る（BR1.5・NFR-U5-S5）。

    別のラボの `labId` やコードがキーに現れれば、Stubber の厳密一致で落ちる。
    """
    ledger, progress, mvm = stubs
    _expect_get_lab(ledger, _OTHER_LAB_ID)
    _expect_microvm_teardown(mvm)
    _expect_code_delete(ledger, _TRAINEE_CODE)
    _expect_code_delete(ledger, _KERNEL_CODE)
    _expect_progress_query(progress, _OTHER_LAB_ID, task_ids=("Q1",))
    _expect_progress_delete(progress, "Q1", _OTHER_LAB_ID)
    _expect_lab_delete(ledger, _OTHER_LAB_ID)

    response = orchestrator.delete_lab(_OTHER_LAB_ID)

    assert response["statusCode"] == 204
    ledger.assert_no_pending_responses()
    progress.assert_no_pending_responses()
