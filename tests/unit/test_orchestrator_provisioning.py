"""`LabOrchestrator` の払い出し（`create_labs`）の単体テスト。

観点は 2 つ。台帳に何を書くか（BR2.1・BR2.4・BR4.2・FR3.2）と、初期化が失敗した
ときにどう畳むか（BR1.2・BR1.7・BR5.1〜BR5.5）。

boto3 は botocore Stubber 一本化で止める（`project.md` の Mandated）。`moto` は使わず、
実 AWS には一切出ない。MicroVM への HTTP は boto3 ではないので `unittest.mock` で
差し替える。Lambda の残り時間は代替オブジェクトから読むので実時間は待たない。
"""

from __future__ import annotations

import io
import json
import urllib.error
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest import mock

import pytest
from botocore.stub import ANY, Stubber

# 払い出しに使うダミー値。テスト間で共有しない（各テストがこの定数から自分の入力を組む）。
_MICROVM_ID = "mvm-0123456789abcdef"
_ENDPOINT = "https://mvm-0123456789abcdef.lambda-microvms.test.invalid"
_CONTROL_PLANE_URL = "https://control-plane.test.invalid"


# --- 共通の足場 --------------------------------------------------------------
@pytest.fixture
def stubs(orchestrator):
    """DynamoDB と `lambda-microvms` の Stubber を一組用意する。

    `labs` 表と `codes` 表は同じ resource から作られているので、下敷きのクライアントは
    1 つ。したがって put_item は登録した順に消費される。
    """
    ddb = Stubber(orchestrator.table.meta.client)
    mvm = Stubber(orchestrator.microvm)
    ddb.activate()
    mvm.activate()
    try:
        yield ddb, mvm
    finally:
        ddb.deactivate()
        mvm.deactivate()


def _microvm_payload(state="RUNNING"):
    """`lambda-microvms` の応答は必須項目が多いので、モデルを満たす最小の形を作る。

    Stubber は積んだ応答をサービスモデルで検証するため、必須項目を省くと
    テスト側が落ちる。account id は 000000000000 のダミーで、実機の値は書かない。
    """
    return {
        "microvmId": _MICROVM_ID,
        "state": state,
        "endpoint": _ENDPOINT,
        "imageArn": "arn:aws:lambda:ap-northeast-1:000000000000:microvm-image/traininglab-test",
        "imageVersion": "1",
        "maximumDurationInSeconds": 28800,
        "startedAt": datetime(2026, 9, 29, 0, 0, 0, tzinfo=timezone.utc),
    }


def _expect_run_and_running(mvm):
    """MicroVM の起動要求と、RUNNING への到達（1 回目のポーリングで到達）を積む。"""
    mvm.add_response("run_microvm", _microvm_payload())
    mvm.add_response("get_microvm", _microvm_payload())


def _expect_auth_token(mvm):
    """`_init_kernel_channel` が最初に呼ぶ短命トークンの発行。"""
    mvm.add_response(
        "create_microvm_auth_token", {"authToken": {"X-aws-proxy-auth": "dummy-proxy-token"}}
    )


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
def _patched_urlopen(orchestrator, *, status=200, payload=None, error=None):
    """`/admin/init` の送信を止めて、送った body を後から覗けるようにする。"""
    calls = []

    def _fake_urlopen(req, timeout=None):
        calls.append({"url": req.full_url, "body": json.loads(req.data.decode("utf-8")), "timeout": timeout})
        if error is not None:
            raise error
        return _FakeHttpResponse(status, payload)

    with mock.patch.object(orchestrator.urllib.request, "urlopen", _fake_urlopen):
        yield calls


def _create_event(count=1, assignees=None):
    body = {"count": count}
    if assignees is not None:
        body["assignees"] = assignees
    return {"body": json.dumps(body)}


# --- 台帳の層（Step 3–4） ----------------------------------------------------
def test_labs_row_has_no_ws_secret(orchestrator, stubs, lambda_context, monkeypatch):
    """ラボ台帳の行に旧方式の共有秘密が無い（BR4.2・FR3.2）。

    Stubber の expected_params は厳密一致なので、`wsSecret` が 1 つでも混ざれば
    このテストは落ちる。
    """
    ddb, mvm = stubs
    monkeypatch.setattr(orchestrator, "API_ENDPOINT", _CONTROL_PLANE_URL)
    _expect_run_and_running(mvm)
    _expect_auth_token(mvm)
    ddb.add_response("put_item", {}, {"TableName": ANY, "Item": ANY})  # trainee
    ddb.add_response("put_item", {}, {"TableName": ANY, "Item": ANY})  # kernel
    ddb.add_response(
        "put_item",
        {},
        {
            "TableName": orchestrator.table.name,
            "Item": {
                "labId": ANY,
                "microvmId": _MICROVM_ID,
                "endpoint": _ENDPOINT,
                "assignee": None,
                "code": ANY,
                # U5 が足した MicroVM 用コードの控え（BR2.1）。Stubber の
                # expected_params は厳密一致なので、属性が増えた分をここに書かないと
                # このテストが落ちる。確かめている内容（`wsSecret` が無いこと）は
                # 変わらない。
                "kernelCode": ANY,
                "state": "RUNNING",
                "createdAt": ANY,
                "lastActiveAt": ANY,
                "ttl": ANY,
            },
        },
    )

    with _patched_urlopen(orchestrator, payload={"ok": True, "labId": "x", "controlPlaneReady": True}):
        response = orchestrator.create_labs(_create_event(), lambda_context())

    assert response["statusCode"] == 201
    ddb.assert_no_pending_responses()


def test_two_access_code_rows_are_written(orchestrator, stubs, lambda_context, monkeypatch):
    """配布コード台帳に受講者用と MicroVM 用の 2 行が書かれる（BR2.1）。

    MicroVM 用の行は `role=kernel` と `labId` を持つ（BR3.3 が必須にしている）。
    """
    ddb, mvm = stubs
    monkeypatch.setattr(orchestrator, "API_ENDPOINT", _CONTROL_PLANE_URL)
    issued = iter(["lab-aaaaaa", "lab-bbbbbb"])
    monkeypatch.setattr(orchestrator, "_new_access_code", lambda: next(issued))
    _expect_run_and_running(mvm)
    _expect_auth_token(mvm)
    ddb.add_response(
        "put_item",
        {},
        {
            "TableName": orchestrator.codes_table.name,
            "Item": {"code": "lab-aaaaaa", "role": "trainee", "labId": ANY},
        },
    )
    ddb.add_response(
        "put_item",
        {},
        {
            "TableName": orchestrator.codes_table.name,
            "Item": {"code": "lab-bbbbbb", "role": "kernel", "labId": ANY},
        },
    )
    ddb.add_response("put_item", {}, {"TableName": orchestrator.table.name, "Item": ANY})

    with _patched_urlopen(orchestrator, payload={"ok": True, "labId": "x", "controlPlaneReady": True}):
        response = orchestrator.create_labs(_create_event(), lambda_context())

    assert response["statusCode"] == 201
    ddb.assert_no_pending_responses()
    # 講師に返すのは受講者コードだけ。MicroVM 用コードは応答に載せない（BR2.5）。
    labs = json.loads(response["body"])["labs"]
    assert labs == [{"labId": ANY, "assignee": None, "code": "lab-aaaaaa", "state": "RUNNING"}]
    assert "lab-bbbbbb" not in response["body"]


def test_access_code_issuer_is_unified(orchestrator):
    """発行関数が 1 つに統合されている（BR2.4・Q4=B）。"""
    assert hasattr(orchestrator, "_new_access_code")
    assert not hasattr(orchestrator, "_new_trainee_code"), "旧名が残っている"
    code = orchestrator._new_access_code()
    assert code.startswith("lab-")
    assert len(code) == len("lab-") + 6
    assert code != orchestrator._new_access_code()


def test_init_body_carries_exactly_three_fields(orchestrator, stubs, lambda_context, monkeypatch):
    """`POST /admin/init` の body が 3 項目ちょうどで、旧方式の項目が無い
    （AC1.1.1・AC1.1.4・BR1.1・BR1.6）。"""
    ddb, mvm = stubs
    monkeypatch.setattr(orchestrator, "API_ENDPOINT", _CONTROL_PLANE_URL)
    issued = iter(["lab-aaaaaa", "lab-bbbbbb"])
    monkeypatch.setattr(orchestrator, "_new_access_code", lambda: next(issued))
    _expect_run_and_running(mvm)
    _expect_auth_token(mvm)
    for _ in range(3):
        ddb.add_response("put_item", {}, {"TableName": ANY, "Item": ANY})

    with _patched_urlopen(
        orchestrator, payload={"ok": True, "labId": "x", "controlPlaneReady": True}
    ) as calls:
        orchestrator.create_labs(_create_event(), lambda_context())

    assert len(calls) == 1
    body = calls[0]["body"]
    assert set(body) == {"labId", "controlPlaneUrl", "kernelCode"}
    assert body["controlPlaneUrl"] == _CONTROL_PLANE_URL
    # 送るのは MicroVM 用のコードで、受講者コードではない。
    assert body["kernelCode"] == "lab-bbbbbb"
    assert calls[0]["url"].endswith("/admin/init")


# --- 手順と失敗の段階（Step 5–6） --------------------------------------------
def test_unset_control_plane_url_never_starts_a_microvm(
    orchestrator, stubs, lambda_context, monkeypatch
):
    """所在が空なら MicroVM を起動せずに失敗する（BR1.2・AC1.1.6、段階 unset → 500）。"""
    ddb, mvm = stubs
    monkeypatch.setattr(orchestrator, "API_ENDPOINT", "")

    with _patched_urlopen(orchestrator) as calls:
        response = orchestrator.create_labs(_create_event(), lambda_context())

    assert response["statusCode"] == 500
    assert calls == []
    # run_microvm も put_item も 1 件も積んでいない = 呼ばれていない。
    mvm.assert_no_pending_responses()
    ddb.assert_no_pending_responses()


def test_provision_failure_does_not_terminate(orchestrator, stubs, lambda_context, monkeypatch):
    """起動要求そのものが失敗したら、終了させる対象が無いので後始末しない
    （段階 provision-failed → 502）。"""
    ddb, mvm = stubs
    monkeypatch.setattr(orchestrator, "API_ENDPOINT", _CONTROL_PLANE_URL)
    mvm.add_client_error("run_microvm", service_error_code="ServiceQuotaExceededException")

    response = orchestrator.create_labs(_create_event(), lambda_context())

    assert response["statusCode"] == 502
    # terminate_microvm を 1 件も積んでいないので、呼ばれていれば Stubber が落ちる。
    mvm.assert_no_pending_responses()
    ddb.assert_no_pending_responses()


def test_provision_timeout_terminates_and_writes_nothing(
    orchestrator, stubs, lambda_context, monkeypatch
):
    """RUNNING に到達しなければ MicroVM を終了させ、台帳には何も書かない
    （BR5.2・BR5.3、段階 provision-timeout → 504）。"""
    ddb, mvm = stubs
    monkeypatch.setattr(orchestrator, "API_ENDPOINT", _CONTROL_PLANE_URL)
    mvm.add_response("run_microvm", _microvm_payload())

    # ポーリングの実時間を待たないため、待機そのものを差し替える。
    def _never_running(*args, **kwargs):
        raise TimeoutError("did not reach RUNNING")

    monkeypatch.setattr(orchestrator, "_wait_for_state", _never_running)
    mvm.add_response("terminate_microvm", {}, {"microvmIdentifier": _MICROVM_ID})

    with _patched_urlopen(orchestrator) as calls:
        response = orchestrator.create_labs(_create_event(), lambda_context())

    assert response["statusCode"] == 504
    assert calls == []
    mvm.assert_no_pending_responses()  # terminate がちょうど 1 回
    ddb.assert_no_pending_responses()  # put_item は 0 回


def test_insufficient_remaining_time_skips_init(orchestrator, stubs, lambda_context, monkeypatch):
    """残り時間が初期化と後始末に足りなければ初期化を送らず後始末へ
    （段階 insufficient-time → 503）。"""
    ddb, mvm = stubs
    monkeypatch.setattr(orchestrator, "API_ENDPOINT", _CONTROL_PLANE_URL)
    _expect_run_and_running(mvm)
    mvm.add_response("terminate_microvm", {}, {"microvmIdentifier": _MICROVM_ID})

    # 必要なのは 10 秒(初期化) + 5 秒(後始末) = 15 秒。14.999 秒では足りない。
    required_ms = (
        orchestrator.INIT_TIMEOUT_SECONDS + orchestrator.TEARDOWN_MARGIN_SECONDS
    ) * 1000
    with _patched_urlopen(orchestrator) as calls:
        response = orchestrator.create_labs(_create_event(), lambda_context(required_ms - 1))

    assert response["statusCode"] == 503
    assert calls == [], "残り時間が足りないのに初期化を送っている"
    mvm.assert_no_pending_responses()
    ddb.assert_no_pending_responses()


def test_non_2xx_init_is_rejected(orchestrator, stubs, lambda_context, monkeypatch):
    """初期化が 400 を返したらリトライせず後始末へ（段階 rejected → 502）。"""
    ddb, mvm = stubs
    monkeypatch.setattr(orchestrator, "API_ENDPOINT", _CONTROL_PLANE_URL)
    _expect_run_and_running(mvm)
    _expect_auth_token(mvm)
    mvm.add_response("terminate_microvm", {}, {"microvmIdentifier": _MICROVM_ID})

    http_error = urllib.error.HTTPError(
        url=_ENDPOINT + "/admin/init", code=400, msg="Bad Request", hdrs=None, fp=None
    )
    with _patched_urlopen(orchestrator, error=http_error) as calls:
        response = orchestrator.create_labs(_create_event(), lambda_context())

    assert response["statusCode"] == 502
    assert len(calls) == 1, "リトライしている"
    mvm.assert_no_pending_responses()
    ddb.assert_no_pending_responses()


def test_200_without_control_plane_ready_is_rejected(
    orchestrator, stubs, lambda_context, monkeypatch
):
    """状態コードが 200 でも `controlPlaneReady` が無ければ失敗（BR1.7）。

    立ち上げは 2 回の apply に分かれるため「新しい呼び手 ＋ 古い受け口」の窓がある。
    古い受け口は未知の項目を拒まず 200 を返すので、状態コードだけを見ると所在も
    資格情報も持たない MicroVM が受講者に配られる。
    """
    ddb, mvm = stubs
    monkeypatch.setattr(orchestrator, "API_ENDPOINT", _CONTROL_PLANE_URL)
    _expect_run_and_running(mvm)
    _expect_auth_token(mvm)
    mvm.add_response("terminate_microvm", {}, {"microvmIdentifier": _MICROVM_ID})

    # 旧受け口の応答（hasSecret を返し、controlPlaneReady を知らない）。
    with _patched_urlopen(orchestrator, status=200, payload={"ok": True, "labId": "x", "hasSecret": True}):
        response = orchestrator.create_labs(_create_event(), lambda_context())

    assert response["statusCode"] == 502
    mvm.assert_no_pending_responses()
    ddb.assert_no_pending_responses()


def test_unreachable_init_is_failed(orchestrator, stubs, lambda_context, monkeypatch):
    """初期化が届かなければ後始末へ（段階 unreachable → 502）。"""
    ddb, mvm = stubs
    monkeypatch.setattr(orchestrator, "API_ENDPOINT", _CONTROL_PLANE_URL)
    _expect_run_and_running(mvm)
    _expect_auth_token(mvm)
    mvm.add_response("terminate_microvm", {}, {"microvmIdentifier": _MICROVM_ID})

    with _patched_urlopen(orchestrator, error=urllib.error.URLError("connection refused")):
        response = orchestrator.create_labs(_create_event(), lambda_context())

    assert response["statusCode"] == 502
    mvm.assert_no_pending_responses()
    ddb.assert_no_pending_responses()


def test_teardown_failure_is_recorded_and_still_fails(
    orchestrator, stubs, lambda_context, monkeypatch, capsys
):
    """後始末の終了呼び出しが失敗したら、飲み込まずに記録し、なお失敗を返す（BR5.4）。"""
    ddb, mvm = stubs
    monkeypatch.setattr(orchestrator, "API_ENDPOINT", _CONTROL_PLANE_URL)
    issued = iter(["lab-aaaaaa", "lab-bbbbbb"])
    monkeypatch.setattr(orchestrator, "_new_access_code", lambda: next(issued))
    _expect_run_and_running(mvm)
    _expect_auth_token(mvm)
    mvm.add_client_error("terminate_microvm", service_error_code="ResourceNotFoundException")

    with _patched_urlopen(orchestrator, status=200, payload={"ok": True, "labId": "x"}):
        response = orchestrator.create_labs(_create_event(), lambda_context())

    assert response["statusCode"] == 502, "後始末が失敗しても払い出しは成功にしない"
    recorded = capsys.readouterr().out
    assert _MICROVM_ID in recorded, "終了に失敗した MicroVM が記録に残っていない"
    # 記録に配布コードの値を出さない（BR2.5・NFR-U1-S2）。
    assert "lab-bbbbbb" not in recorded
    assert "lab-aaaaaa" not in recorded
    ddb.assert_no_pending_responses()


def test_failure_stage_to_status_code_map(orchestrator):
    """段階ごとの応答コードが `reliability-design.md` の割り当てどおり。

    6 値すべてが写像に載っていること自体を確かめる（値域から漏れると既定の
    500 に落ちて、段階の違いが外から見えなくなる）。
    """
    expected = {
        "unset": 500,
        "provision-failed": 502,
        "provision-timeout": 504,
        "insufficient-time": 503,
        "rejected": 502,
        "unreachable": 502,
    }
    assert orchestrator.INIT_FAILURE_STATUS == expected
    for stage, status in expected.items():
        failure = orchestrator.InitFailure(stage, "detail")
        assert failure.stage == stage
        assert orchestrator.INIT_FAILURE_STATUS[failure.stage] == status
        # 応答の本文に段階を載せない（BR5.5）。
        body = json.loads(orchestrator._respond_init_failure(failure)["body"])
        assert stage not in json.dumps(body)


def test_kernel_role_is_rejected_on_every_existing_route(orchestrator, monkeypatch):
    """MicroVM 用の資格情報では既存の 6 経路がすべて拒まれる（AC1.3.4・NFR-U1-S6）。

    既存の許可判定（`_can_touch_lab`）に手を入れていないこと自体の確認でもある。
    未知の役割を偽で返す既定の構造が、値域に `kernel` を足しただけで成立させている。
    """
    lab_id = "11111111-2222-3333-4444-555555555555"

    def _event(method, raw_path, path_params=None):
        return {
            "requestContext": {
                "http": {"method": method},
                "authorizer": {"lambda": {"role": "kernel", "labId": lab_id}},
            },
            "rawPath": raw_path,
            "pathParameters": path_params or {},
            "body": json.dumps({"count": 1}),
        }

    routes = [
        ("GET", "/labs", None),  # 一覧
        ("POST", "/labs", None),  # 払い出し
        ("POST", f"/labs/{lab_id}/token", {"labId": lab_id}),  # トークン発行
        ("POST", f"/labs/{lab_id}/suspend", {"labId": lab_id}),  # 中断
        ("POST", f"/labs/{lab_id}/resume", {"labId": lab_id}),  # 再開
        ("DELETE", f"/labs/{lab_id}", {"labId": lab_id}),  # 削除
    ]
    # 万一通ってしまったら下流を叩く前に落とすための番人。
    for name in ("list_labs", "create_labs", "token_lab", "suspend_lab", "resume_lab", "delete_lab"):
        monkeypatch.setattr(
            orchestrator, name, mock.Mock(side_effect=AssertionError(f"{name} に到達した"))
        )

    for method, raw_path, path_params in routes:
        response = orchestrator.handler(_event(method, raw_path, path_params), None)
        assert response["statusCode"] == 403, f"{method} {raw_path} が拒まれていない"
