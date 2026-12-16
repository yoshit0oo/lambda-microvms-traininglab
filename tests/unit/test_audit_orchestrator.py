"""`LabOrchestrator` の監査ログ（U4）の単体テスト。

観点は 4 面ある。計画（`code-generation-plan.md`）が Step 3・9・14・16 に分けたもので、
このファイルも同じ 4 節に分けてある（節 3 と節 4 は 2026-10-20 の Build and Test からの
差し戻しで足した分）。

1. **記録 1 行の形** — 必須 5 キー・`time` の形・`actor` の 2 部構成・特定できない値の
   扱い（AC2.1.1・BR1.1〜BR1.3・BR3.1〜BR3.4・NFR-U4-O7・NFR-U4-O8）
2. **記録を出す位置** — 状態を変える 5 操作と受け口に 1 行ずつ、4xx と状態を変えない
   操作には 0 行、失敗の行に秘匿値と例外のメッセージが入らないこと
   （AC2.1.2・AC2.3.1・AC2.4.1〜AC2.4.3・BR5.1・BR5.2・BR5.8・NFR-U4-R5）
3. **受け口の拒否・入力検証の記録** — `report_progress` の 3 経路（`role` 不一致の 403・
   `labId` 不一致の 403・入力検証落ちの 400。NFR-U2-O3・NFR-U2-O4・NFR-U2-O7）
4. **払い出しのラボ単位の記録** — `action="provision_lab"` の開始と成功
   （NFR-U1-O1・NFR-U1-O2）。1 リクエスト 1 行の `create_labs` は変えていない

boto3 は botocore Stubber 一本化で止める（`project.md` の Mandated）。`moto` は使わず、
実 AWS には一切出ない。MicroVM への HTTP（`/admin/init`）は boto3 ではないので
`unittest.mock` で差し替える。足場は U1・U5 の既存テストの形に合わせた。

記録は `print(json.dumps(...))` で標準出力に出るので pytest の `capsys` で捕まえる。
拾うのは `{` で始まる行だけ — `conftest.py` や pytest 自身が標準出力に書く行が
混ざりうるため。

**`x-lab-code` が制御プレーンに届くかは、このファイルでは確かめられない。**
単体テストでは `event` を自分で組むので必ず届く。実機で届くかを確かめるのは U7 の
VERIFY で、届かなければ `actor` のハッシュ部が常に `-` になる
（`../functional-design/functional-spec.md` の A1）。
"""

from __future__ import annotations

import hashlib
import io
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest import mock

import pytest
from botocore.stub import ANY, Stubber

# ダミーの固定値。実機の labId・配布コード・account id・ARN・トークンは書かない
# （`project.md` の Forbidden）。
_LAB_ID = "lab-test-0001"
_MICROVM_ID = "mvm-0123456789abcdef"
_ENDPOINT = "https://mvm-0123456789abcdef.lambda-microvms.test.invalid"
_CONTROL_PLANE_URL = "https://control-plane.test.invalid"
_REQUEST_ID = "req-test-0001"

# 秘匿値の番兵。捕捉したログ全文に **部分一致** で 0 件であることを確かめる
# （`stories.md` が定めた AC2.4.1〜AC2.4.3 の判定のやり方）。
_SENTINEL_LAB_CODE = "SENTINEL-LAB-CODE"
_SENTINEL_KERNEL_CODE = "SENTINEL-KERNEL-CODE"
_SENTINEL_AUTH_TOKEN = "SENTINEL-AUTH-TOKEN"
_SENTINEL_EXC_MESSAGE = "SENTINEL-EXC-MESSAGE"
_SENTINELS = (
    _SENTINEL_LAB_CODE,
    _SENTINEL_KERNEL_CODE,
    _SENTINEL_AUTH_TOKEN,
    _SENTINEL_EXC_MESSAGE,
)


# --- 共通の足場 --------------------------------------------------------------
@pytest.fixture
def stubs(orchestrator):
    """`labs`＋`codes` の Stubber、`progress` の Stubber、`lambda-microvms` の Stubber。

    `progress` 表は受け口専用の別 resource（タイムアウトとリトライが別設定）なので
    下敷きのクライアントが別になり、Stubber も別になる。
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


def _audit_lines(capsys):
    """捕捉した標準出力から記録の行だけを拾って JSON として読む。"""
    out = capsys.readouterr().out
    return out, [json.loads(l) for l in out.splitlines() if l.startswith("{")]


def _assert_no_secrets(captured_out):
    """捕捉したログ全文に番兵値が 1 つも出ないこと（AC2.4.1〜AC2.4.3）。

    部分一致で見る。`json.loads` した dict の値だけを見るのでは、キー名や入れ子の
    中に混ざる経路を拾えない。配布コードのハッシュ（sha256 の 16 進 8 文字）は
    番兵値と一致しないので、`actor` にハッシュが入っていてもこの確認は通る。
    それが意図である。
    """
    for sentinel in _SENTINELS:
        assert sentinel not in captured_out


def _digest(code):
    """`actor` のハッシュ部の期待値（塩なし sha256 の 16 進先頭 8 文字。BR3.2）。"""
    return hashlib.sha256(code.encode()).hexdigest()[:8]


def _event(
    method,
    raw_path,
    *,
    role="instructor",
    context_lab_id=None,
    path_lab_id=None,
    code=_SENTINEL_LAB_CODE,
    request_id=_REQUEST_ID,
    body=None,
):
    """API Gateway HTTP API の payload v2 の形。

    認可の文脈は `requestContext.authorizer.lambda` に入る。`actor` の材料は
    `headers["x-lab-code"]` と `requestContext.requestId` の 2 つで、どちらも
    `code=None` / `request_id=None` を渡すと落とせる（BR3.4 の確認に使う）。
    """
    request_context = {"http": {"method": method}}
    ctx = {}
    if role is not None:
        ctx["role"] = role
    if context_lab_id is not None:
        ctx["labId"] = context_lab_id
    if ctx:
        request_context["authorizer"] = {"lambda": ctx}
    if request_id is not None:
        request_context["requestId"] = request_id

    event = {
        "requestContext": request_context,
        "rawPath": raw_path,
        "headers": {} if code is None else {"x-lab-code": code},
    }
    if path_lab_id is not None:
        event["pathParameters"] = {"labId": path_lab_id}
    if body is not None:
        event["body"] = body
    return event


def _microvm_payload(state="RUNNING"):
    """`lambda-microvms` の応答の最小形。

    Stubber は積んだ応答をサービスモデルで検証するので必須項目を揃える。
    account id は 000000000000 のダミー。
    """
    return {
        "microvmId": _MICROVM_ID,
        "state": state,
        "endpoint": _ENDPOINT,
        "imageArn": "arn:aws:lambda:ap-northeast-1:000000000000:microvm-image/traininglab-test",
        "imageVersion": "1",
        "maximumDurationInSeconds": 28800,
        "startedAt": datetime(2026, 10, 9, 0, 0, 0, tzinfo=timezone.utc),
    }


def _lab_item(*, lab_id=_LAB_ID, state="RUNNING"):
    """`labs` 行の DynamoDB 表現（`get_item` / `scan` の応答に積む形）。"""
    return {
        "labId": {"S": lab_id},
        "microvmId": {"S": _MICROVM_ID},
        "endpoint": {"S": _ENDPOINT},
        "state": {"S": state},
        "createdAt": {"N": "1760000000"},
        "lastActiveAt": {"N": "1760000000"},
        "ttl": {"N": "1760028800"},
        "code": {"S": _SENTINEL_LAB_CODE},
        "kernelCode": {"S": _SENTINEL_KERNEL_CODE},
    }


def _expect_get_lab(ledger, *, lab_id=_LAB_ID, state="RUNNING"):
    ledger.add_response(
        "get_item",
        {"Item": _lab_item(lab_id=lab_id, state=state)},
        {"TableName": ANY, "Key": {"labId": lab_id}},
    )


def _expect_auth_token(mvm):
    """短命トークンの発行。値は番兵にして、記録に出ないことを確かめられるようにする。"""
    mvm.add_response(
        "create_microvm_auth_token",
        {"authToken": {"X-aws-proxy-auth": _SENTINEL_AUTH_TOKEN}},
    )


def _expect_update_lab(ledger, *, lab_id=_LAB_ID):
    """`lastActiveAt` の更新。行があるときだけ書く条件式まで固定する。

    条件式が無いと、削除と競合した更新が labId と一部の項目だけの行を作り直す
    （台帳のごみ）。2026-12-07 に条件式を足したので、期待値にも足した。
    """
    ledger.add_response(
        "update_item",
        {},
        {
            "TableName": ANY,
            "Key": {"labId": lab_id},
            "UpdateExpression": ANY,
            "ConditionExpression": "attribute_exists(labId)",
            "ExpressionAttributeValues": ANY,
        },
    )


def _expect_update_lab_state(ledger, *, lab_id=_LAB_ID):
    """`state` と `lastActiveAt` の更新。`_expect_update_lab` と同じく条件式まで固定する。"""
    ledger.add_response(
        "update_item",
        {},
        {
            "TableName": ANY,
            "Key": {"labId": lab_id},
            "UpdateExpression": ANY,
            "ConditionExpression": "attribute_exists(labId)",
            "ExpressionAttributeNames": ANY,
            "ExpressionAttributeValues": ANY,
        },
    )


def _expect_token_lab(ledger, mvm):
    """`POST /labs/{labId}/token` の正常系（状態確認 → lastActiveAt → トークン発行）。

    2026-12-07 に順番を入れ替えた。最終操作時刻を書けたときだけトークンを発行する。
    台帳と MicroVM の Stubber は別なので積む順は合否に効かないが、読み手が実際の
    呼び出し順を追えるように実物の順で積む。
    """
    _expect_get_lab(ledger)
    _expect_update_lab(ledger)
    _expect_auth_token(mvm)


def _expect_suspend_lab(ledger, mvm):
    """`POST /labs/{labId}/suspend` の正常系。"""
    _expect_get_lab(ledger)
    mvm.add_response("suspend_microvm", {})
    _expect_update_lab_state(ledger)
    mvm.add_response("get_microvm", _microvm_payload("SUSPENDED"))
    _expect_update_lab_state(ledger)


def _expect_resume_lab(ledger, mvm):
    """`POST /labs/{labId}/resume` の正常系（state を書いてからトークンを発行する順）。"""
    _expect_get_lab(ledger, state="SUSPENDED")
    mvm.add_response("resume_microvm", {})
    mvm.add_response("get_microvm", _microvm_payload("RUNNING"))
    _expect_update_lab_state(ledger)
    _expect_auth_token(mvm)


def _expect_delete_lab(ledger, progress, mvm, *, task_ids=()):
    """`DELETE /labs/{labId}` の正常系（MicroVM → codes 2 件 → progress → labs）。"""
    _expect_get_lab(ledger)
    mvm.add_response("get_microvm", _microvm_payload("RUNNING"))
    mvm.add_response("suspend_microvm", {})
    mvm.add_response("terminate_microvm", {})
    ledger.add_response("delete_item", {}, {"TableName": ANY, "Key": {"code": _SENTINEL_LAB_CODE}})
    ledger.add_response(
        "delete_item", {}, {"TableName": ANY, "Key": {"code": _SENTINEL_KERNEL_CODE}}
    )
    progress.add_response(
        "query",
        {
            "Items": [{"labId": {"S": _LAB_ID}, "taskId": {"S": t}} for t in task_ids],
            "Count": len(task_ids),
            "ScannedCount": len(task_ids),
        },
        {"TableName": ANY, "KeyConditionExpression": ANY, "ProjectionExpression": ANY},
    )
    for task_id in task_ids:
        progress.add_response(
            "delete_item", {}, {"TableName": ANY, "Key": {"labId": _LAB_ID, "taskId": task_id}}
        )
    ledger.add_response("delete_item", {}, {"TableName": ANY, "Key": {"labId": _LAB_ID}})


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


@pytest.fixture
def provisionable(orchestrator, monkeypatch):
    """払い出しが通る前提（制御プレーンの所在と、番兵値の配布コード 2 件）。"""
    monkeypatch.setattr(orchestrator, "API_ENDPOINT", _CONTROL_PLANE_URL)
    issued = iter([_SENTINEL_LAB_CODE, _SENTINEL_KERNEL_CODE])
    monkeypatch.setattr(orchestrator, "_new_access_code", lambda: next(issued))


def _expect_create_one_lab(ledger, mvm):
    """ラボ 1 台の払い出しの正常系（起動 → RUNNING → 初期化 → 台帳 3 件）。"""
    mvm.add_response("run_microvm", _microvm_payload())
    mvm.add_response("get_microvm", _microvm_payload())
    _expect_auth_token(mvm)
    ledger.add_response("put_item", {}, {"TableName": ANY, "Item": ANY})  # trainee
    ledger.add_response("put_item", {}, {"TableName": ANY, "Item": ANY})  # kernel
    ledger.add_response("put_item", {}, {"TableName": ANY, "Item": ANY})  # labs


def _progress_body(**overrides):
    body = {"taskId": "Q1", "passed": True, "attempts": 3, "hintsUsed": False}
    body.update(overrides)
    return json.dumps(body)


def _progress_event(**overrides):
    kwargs = {
        "role": "kernel",
        "context_lab_id": _LAB_ID,
        "path_lab_id": _LAB_ID,
        "code": _SENTINEL_KERNEL_CODE,
        "body": _progress_body(),
    }
    kwargs.update(overrides)
    return _event("POST", f"/labs/{_LAB_ID}/progress", **kwargs)


def _expect_progress_update(progress):
    progress.add_response(
        "update_item",
        {},
        {
            "TableName": ANY,
            "Key": {"labId": _LAB_ID, "taskId": "Q1"},
            "UpdateExpression": ANY,
            "ExpressionAttributeValues": ANY,
        },
    )


# =============================================================================
# 節 1: 記録 1 行の形（計画の Step 3）
# =============================================================================
def test_audit_line_is_json_with_five_required_keys(orchestrator, stubs, capsys):
    """記録 1 行が JSON としてパースでき、必須 5 キーが存在する（AC2.1.1・BR1.1・BR1.2）。

    `logging` を使っていれば Lambda の既定フォーマッタの前置が付いて `{` で始まる行に
    ならず、この確認で落ちる。
    """
    ledger, _progress, mvm = stubs
    _expect_token_lab(ledger, mvm)

    orchestrator.handler(_event("POST", f"/labs/{_LAB_ID}/token", path_lab_id=_LAB_ID), None)

    _, lines = _audit_lines(capsys)
    assert len(lines) == 1
    assert set(lines[0]) >= {"time", "action", "role", "labId", "actor"}


def test_audit_time_is_iso8601_utc(orchestrator, stubs, capsys):
    """`time` が ISO 8601 の UTC（末尾が `+00:00`）である（BR1.3）。

    既存の `_now_iso8601()` は流用していない（あちらは受け口の受理時刻という別の
    意味を持つ）。どの出力箇所でも同じ式を使うので形が揃う。
    """
    ledger, _progress, mvm = stubs
    _expect_token_lab(ledger, mvm)

    orchestrator.handler(_event("POST", f"/labs/{_LAB_ID}/token", path_lab_id=_LAB_ID), None)

    _, lines = _audit_lines(capsys)
    stamped = lines[0]["time"]
    assert stamped.endswith("+00:00")
    # 文字列として読めるだけでなく、UTC の aware な時刻として解釈できること。
    assert datetime.fromisoformat(stamped).utcoffset() == timezone.utc.utcoffset(None)


def test_actor_is_hash8_slash_request_id(orchestrator, stubs, capsys):
    """`actor` が `<16 進 8 文字>/<requestId>` の 2 部構成である（BR3.1・BR3.2・NFR-U4-O8）。

    ハッシュは塩なし sha256 の 16 進先頭 8 文字。桁数を変えると同じコードの操作を
    束ねられなくなる。
    """
    ledger, _progress, mvm = stubs
    _expect_token_lab(ledger, mvm)

    orchestrator.handler(_event("POST", f"/labs/{_LAB_ID}/token", path_lab_id=_LAB_ID), None)

    out, lines = _audit_lines(capsys)
    actor = lines[0]["actor"]
    digest, _, request_id = actor.partition("/")
    assert len(digest) == 8
    assert digest == _digest(_SENTINEL_LAB_CODE)
    assert request_id == _REQUEST_ID
    _assert_no_secrets(out)


def test_same_code_yields_the_same_actor_hash(orchestrator, stubs, capsys):
    """同じ配布コードで 2 操作すると `actor` のハッシュ部が一致する（NFR-U4-O7）。

    requestId は操作ごとに違うのでハッシュ部だけが束ねる手がかりになる。
    """
    ledger, _progress, mvm = stubs
    _expect_token_lab(ledger, mvm)
    _expect_suspend_lab(ledger, mvm)

    orchestrator.handler(
        _event("POST", f"/labs/{_LAB_ID}/token", path_lab_id=_LAB_ID, request_id="req-test-aaaa"),
        None,
    )
    orchestrator.handler(
        _event(
            "POST", f"/labs/{_LAB_ID}/suspend", path_lab_id=_LAB_ID, request_id="req-test-bbbb"
        ),
        None,
    )

    _, lines = _audit_lines(capsys)
    assert len(lines) == 2
    hashes = {line["actor"].split("/")[0] for line in lines}
    request_ids = {line["actor"].split("/")[1] for line in lines}
    assert len(hashes) == 1
    assert request_ids == {"req-test-aaaa", "req-test-bbbb"}


def test_missing_code_header_makes_hash_part_a_dash(orchestrator, stubs, capsys):
    """`x-lab-code` ヘッダが無いとハッシュ部が `-` になる（BR3.4）。

    `actor` 全体を `null` にはしない。契約 C6 が `actor` を string（null 不可）と
    しているため。
    """
    ledger, _progress, mvm = stubs
    _expect_token_lab(ledger, mvm)

    orchestrator.handler(
        _event("POST", f"/labs/{_LAB_ID}/token", path_lab_id=_LAB_ID, code=None), None
    )

    _, lines = _audit_lines(capsys)
    assert lines[0]["actor"] == f"-/{_REQUEST_ID}"


def test_missing_request_id_makes_request_part_a_dash(orchestrator, stubs, capsys):
    """`requestContext.requestId` が無いと requestId 部が `-` になる（BR3.4）。"""
    ledger, _progress, mvm = stubs
    _expect_token_lab(ledger, mvm)

    orchestrator.handler(
        _event("POST", f"/labs/{_LAB_ID}/token", path_lab_id=_LAB_ID, request_id=None), None
    )

    _, lines = _audit_lines(capsys)
    assert lines[0]["actor"] == f"{_digest(_SENTINEL_LAB_CODE)}/-"


def test_unknown_values_are_null_without_dropping_keys(
    orchestrator, stubs, provisionable, capsys
):
    """特定できないキーに `null` が入り、キー自体は省かれない（BR1.2）。

    払い出しは 1 回で複数ラボを作るので `labId` は特定できない。ここでは認可の文脈を
    持たない呼び出し（`create_labs` の直接呼び出し）にして `role` も `null` にする。
    行によってキーの数が変わると、消費側が必須キーの存在を前提にできない。
    """
    ledger, _progress, mvm = stubs
    _expect_create_one_lab(ledger, mvm)

    with _patched_urlopen(orchestrator):
        response = orchestrator.create_labs({"body": json.dumps({"count": 1})}, None)

    assert response["statusCode"] == 201
    _, lines = _audit_lines(capsys)
    line = lines[0]
    assert "role" in line and line["role"] is None
    assert "labId" in line and line["labId"] is None
    assert line["actor"] == "-/-"


# =============================================================================
# 節 2: 記録を出す位置（計画の Step 9）
# =============================================================================
def test_all_five_state_changing_operations_are_recorded(
    orchestrator, stubs, provisionable, capsys
):
    """状態を変える 5 操作すべてに記録が 1 行出る（AC2.1.2・BR5.1）。

    払い出し・削除・suspend・resume・token 発行。`action` の値は 10 値の一覧の中に
    収まっている（BR2.1）。

    **2026-10-20 の 2 回目の差し戻しで照合を 1 か所直した。** Step 15 が払い出しの
    ループに `action="provision_lab"` の行（開始と成功の 2 行）を足したので
    （NFR-U1-O1・NFR-U1-O2）、捕捉した行をそのまま並べると先頭に 2 行増える。
    このテストの主題は「5 操作それぞれに 1 行出ること」なので、操作の行だけに
    絞って照合する。ラボ単位の行そのものは節 4 が確かめている。
    """
    ledger, progress, mvm = stubs
    _expect_create_one_lab(ledger, mvm)
    _expect_token_lab(ledger, mvm)
    _expect_suspend_lab(ledger, mvm)
    _expect_resume_lab(ledger, mvm)
    _expect_delete_lab(ledger, progress, mvm)

    with _patched_urlopen(orchestrator):
        orchestrator.handler(_event("POST", "/labs", body=json.dumps({"count": 1})), None)
    orchestrator.handler(_event("POST", f"/labs/{_LAB_ID}/token", path_lab_id=_LAB_ID), None)
    orchestrator.handler(_event("POST", f"/labs/{_LAB_ID}/suspend", path_lab_id=_LAB_ID), None)
    orchestrator.handler(_event("POST", f"/labs/{_LAB_ID}/resume", path_lab_id=_LAB_ID), None)
    orchestrator.handler(_event("DELETE", f"/labs/{_LAB_ID}", path_lab_id=_LAB_ID), None)

    out, lines = _audit_lines(capsys)
    operations = [line for line in lines if line["action"] != "provision_lab"]
    assert [line["action"] for line in operations] == [
        "create_labs",
        "token_lab",
        "suspend_lab",
        "resume_lab",
        "delete_lab",
    ]
    assert {line["outcome"] for line in lines} == {"ok", "started"}
    _assert_no_secrets(out)


def test_progress_intake_is_recorded_with_five_keys(orchestrator, stubs, capsys):
    """採点報告の受け口に記録が 1 行出て、5 キーが揃う（AC2.3.1・BR5.3）。

    `role` はこの route では常に `kernel` になる。それでもキーを省かず値を入れる。
    """
    _ledger, progress, _mvm = stubs
    _expect_progress_update(progress)

    response = orchestrator.handler(_progress_event(), None)

    assert response["statusCode"] == 200
    _, lines = _audit_lines(capsys)
    assert len(lines) == 1
    assert set(lines[0]) >= {"time", "action", "role", "labId", "actor"}
    assert lines[0]["action"] == "report_progress"
    assert lines[0]["role"] == "kernel"
    assert lines[0]["outcome"] == "ok"


def test_progress_record_carries_reported_attempts(orchestrator, stubs, capsys):
    """受け口の記録に `reported_attempts` が乗る（ADR-015・BR5.3）。

    MicroVM が送ってきた試行回数は `progress` 表には保存せず、記録に出すだけである。
    台帳側は `ADD attempts :one` で自分が数える。
    """
    _ledger, progress, _mvm = stubs
    _expect_progress_update(progress)

    orchestrator.handler(_progress_event(body=_progress_body(attempts=7)), None)

    _, lines = _audit_lines(capsys)
    assert lines[0]["reported_attempts"] == 7


def test_progress_record_lab_id_comes_from_the_auth_context(orchestrator, stubs, capsys):
    """受け口の記録の `labId` は authorizer の context から来る（BR5.3）。

    body に `labId` を載せることはできない — 受け口は 4 項目ちょうどを求め、未知の
    項目を 400 で拒む（U2 の BR2.1）。拒まれた呼び出しの記録には body の中身を
    載せない（BR4.1）。したがって記録に乗る `labId` の出どころは context だけである。

    **2026-10-20 の差し戻しでこのテストの前半を 1 行だけ直した。** 当初は「拒まれた
    呼び出しには記録を出さない」（BR5.2）前提で記録 0 行を期待していたが、Step 13 が
    入力検証落ちの 400 に `reject_reason="invalid_body"` の 1 行を出すようになった
    （NFR-U2-O4）。このテストの主題（`labId` の出どころが context だけであること）は
    変えておらず、body に混ぜた値が記録へ漏れないことも引き続き確かめている。
    """
    _ledger, progress, _mvm = stubs

    # body に labId を混ぜると 400。台帳は引かず、記録は出るが body の値は乗らない。
    rejected = orchestrator.handler(
        _progress_event(body=json.dumps({**json.loads(_progress_body()), "labId": "lab-spoof"})),
        None,
    )
    assert rejected["statusCode"] == 400
    out, lines = _audit_lines(capsys)
    assert len(lines) == 1
    assert lines[0]["reject_reason"] == "invalid_body"
    assert lines[0]["labId"] == _LAB_ID
    assert "lab-spoof" not in out

    # 通る呼び出しの記録の labId は context の値。
    _expect_progress_update(progress)
    orchestrator.handler(_progress_event(), None)
    _, lines = _audit_lines(capsys)
    assert lines[0]["labId"] == _LAB_ID


def test_provisioning_failure_records_error_and_stage(
    orchestrator, stubs, provisionable, monkeypatch, capsys
):
    """払い出しの失敗で `outcome=failed`・`error`・`stage` が乗る（BR5.8・BR4.2）。

    既存の `print(f"[provisioning] failed stage=... detail=...")` の置き換え。`detail`
    （HTTP の状態コード等）は記録に載せない — 失敗の記録に残すのは例外のクラス名と
    段階までという規律を守る。

    **2026-10-20 の 2 回目の差し戻しで照合を直した。** Step 15 が `_provision_lab` を
    呼ぶ前に開始の行を出すようになったので、失敗したこの筋道でも行は 2 行になる
    （開始 → 払い出しの失敗）。失敗側にラボ単位の行は足していないので、開始だけ
    あって成功が無い `seq` が落ちた 1 台を示す（NFR-U1-O3 は `create_labs` の
    `failed` の行がそのまま担う）。
    """
    ledger, _progress, mvm = stubs
    mvm.add_response("run_microvm", _microvm_payload())
    mvm.add_response("get_microvm", _microvm_payload())
    mvm.add_response("terminate_microvm", {})

    def _raise_rejected(*args, **kwargs):
        raise orchestrator.InitFailure("rejected", f"status=500 {_SENTINEL_EXC_MESSAGE}")

    monkeypatch.setattr(orchestrator, "_init_kernel_channel", _raise_rejected)

    response = orchestrator.handler(_event("POST", "/labs", body=json.dumps({"count": 1})), None)

    assert response["statusCode"] == 502
    out, lines = _audit_lines(capsys)
    assert [line["action"] for line in lines] == ["provision_lab", "create_labs"]
    assert lines[0]["outcome"] == "started"
    failed = lines[1]
    assert failed["outcome"] == "failed"
    assert failed["error"] == "InitFailure"
    assert failed["stage"] == "rejected"
    assert failed["labId"] is None
    _assert_no_secrets(out)


def test_unexpected_exception_in_provisioning_is_recorded_without_traceback(
    orchestrator, stubs, provisionable, monkeypatch, capsys
):
    """`InitFailure` 以外の例外でも記録 1 行の後に 5xx が返る（AC2.4.3・BR4.4）。

    この単位が `create_labs` の最外周に足した `except Exception` の確認。抜けると
    ランタイムがトレースバックを吐き、ソース行と例外メッセージが CloudWatch に出る。

    **2026-10-20 の 2 回目の差し戻しで照合を直した。** Step 15 の開始の行が
    `_provision_lab` の呼び出しより前に出るので、差し替えた関数が即座に投げる
    この筋道でも行は 2 行になる。
    """
    _ledger, _progress, _mvm = stubs

    def _raise_type_error(*args, **kwargs):
        raise TypeError(_SENTINEL_EXC_MESSAGE)

    monkeypatch.setattr(orchestrator, "_provision_lab", _raise_type_error)

    response = orchestrator.handler(_event("POST", "/labs", body=json.dumps({"count": 1})), None)

    assert response["statusCode"] == 500
    out, lines = _audit_lines(capsys)
    assert [line["action"] for line in lines] == ["provision_lab", "create_labs"]
    assert lines[1]["outcome"] == "failed"
    assert lines[1]["error"] == "TypeError"
    # トレースバックも例外のメッセージも出ない。
    assert "Traceback" not in out
    _assert_no_secrets(out)
    # 応答の本文にも内部の詳細を載せない。
    assert _SENTINEL_EXC_MESSAGE not in response["body"]


def test_delete_failure_is_recorded_as_failed(orchestrator, stubs, capsys):
    """削除の失敗で `outcome=failed` が乗る（BR5.8・BR2.2）。

    既存の `print(f"[teardown] failed ...")` の置き換え。`action` は操作名のまま
    （`delete_lab`）据え置くので、U7 の式が `action` を条件にすると成功と失敗の
    両方を引ける。
    """
    ledger, _progress, mvm = stubs
    _expect_get_lab(ledger)
    mvm.add_response("get_microvm", _microvm_payload("RUNNING"))
    mvm.add_response("suspend_microvm", {})
    mvm.add_response("terminate_microvm", {})
    ledger.add_client_error(
        "delete_item",
        service_error_code="ProvisionedThroughputExceededException",
        service_message=f"{_SENTINEL_EXC_MESSAGE} key={_SENTINEL_LAB_CODE}",
    )

    response = orchestrator.handler(_event("DELETE", f"/labs/{_LAB_ID}", path_lab_id=_LAB_ID), None)

    assert response["statusCode"] == 500
    out, lines = _audit_lines(capsys)
    assert len(lines) == 1
    assert lines[0]["action"] == "delete_lab"
    assert lines[0]["outcome"] == "failed"
    assert lines[0]["labId"] == _LAB_ID
    assert lines[0]["error"] == "ProvisionedThroughputExceededException"
    _assert_no_secrets(out)


def test_teardown_microvm_failure_has_its_own_action(
    orchestrator, stubs, provisionable, monkeypatch, capsys
):
    """後始末の MicroVM 終了失敗が `action=teardown_microvm` で出る（BR5.8）。

    既存の `print(f"[provisioning] terminate failed ...")` の置き換え。独立した
    `action` を割り当てたのは、起動済み MicroVM が台帳に無いまま残る事故で、
    払い出しの失敗そのものとは別に追う対象だから。台帳に行がまだ無いので
    `labId` は `null`、`microvmId` を optional キーとして足す。

    **2026-10-20 の 2 回目の差し戻しで照合を直した。** 並びの先頭に Step 15 の
    開始の行が入る。後始末の失敗と払い出しの失敗が別の `action` で分かれている
    というこのテストの主題は変えていない。
    """
    _ledger, _progress, mvm = stubs
    mvm.add_response("run_microvm", _microvm_payload())
    mvm.add_response("get_microvm", _microvm_payload())
    mvm.add_client_error(
        "terminate_microvm",
        service_error_code="ResourceNotFoundException",
        service_message=_SENTINEL_EXC_MESSAGE,
    )

    def _raise_rejected(*args, **kwargs):
        raise orchestrator.InitFailure("rejected", "status=500")

    monkeypatch.setattr(orchestrator, "_init_kernel_channel", _raise_rejected)

    orchestrator.handler(_event("POST", "/labs", body=json.dumps({"count": 1})), None)

    out, lines = _audit_lines(capsys)
    # 払い出しの開始・後始末の失敗・払い出しの失敗で 3 行。後ろ 2 つは別の action で
    # 分かれている。
    assert [line["action"] for line in lines] == [
        "provision_lab",
        "teardown_microvm",
        "create_labs",
    ]
    teardown = lines[1]
    assert teardown["outcome"] == "failed"
    assert teardown["labId"] is None
    assert teardown["microvmId"] == _MICROVM_ID
    assert teardown["error"] == "ResourceNotFoundException"
    _assert_no_secrets(out)


def test_token_lab_4xx_emits_no_record(orchestrator, stubs, capsys):
    """`token_lab` の 404 と 409 で記録が 0 行（BR5.2・Q3=A）。

    4xx は状態を変えないので記録の対象外。代償（受講者が「つながらない」と言ったとき
    409 が返ったのか叩いていないのかが分からない）は nfr-design の
    「この単位が満たせないこと ②」に開示済み。
    """
    ledger, _progress, _mvm = stubs
    # 404: ラボ不在
    ledger.add_response("get_item", {}, {"TableName": ANY, "Key": {"labId": _LAB_ID}})
    # 409: RUNNING でない
    _expect_get_lab(ledger, state="SUSPENDED")

    not_found = orchestrator.handler(
        _event("POST", f"/labs/{_LAB_ID}/token", path_lab_id=_LAB_ID), None
    )
    conflict = orchestrator.handler(
        _event("POST", f"/labs/{_LAB_ID}/token", path_lab_id=_LAB_ID), None
    )

    assert not_found["statusCode"] == 404
    assert conflict["statusCode"] == 409
    _, lines = _audit_lines(capsys)
    assert len(lines) == 0


def test_read_only_routes_emit_no_record(orchestrator, stubs, capsys):
    """`GET /` と `GET /labs` で記録が 0 行（BR5.2）。

    出すと受講者がブラウザを開くたびに行が増え、保持期間 90 日の取り込み量が
    読めなくなる。
    """
    ledger, _progress, _mvm = stubs
    ledger.add_response(
        "scan",
        {"Items": [_lab_item()], "Count": 1, "ScannedCount": 1},
        {"TableName": ANY},
    )

    index = orchestrator.handler(_event("GET", "/"), None)
    listed = orchestrator.handler(_event("GET", "/labs"), None)

    assert index["statusCode"] == 200
    assert listed["statusCode"] == 200
    _, lines = _audit_lines(capsys)
    assert len(lines) == 0


def test_one_operation_emits_exactly_one_record(orchestrator, stubs, capsys):
    """1 操作につき記録が 1 行だけ出る（NFR-U4-R5）。

    `suspend_lab` は内部で MicroVM の中断・状態の問い合わせ・台帳の更新を 2 回行うが、
    記録は操作の結果が確定した後の 1 行だけである。
    """
    ledger, _progress, mvm = stubs
    _expect_suspend_lab(ledger, mvm)

    orchestrator.handler(_event("POST", f"/labs/{_LAB_ID}/suspend", path_lab_id=_LAB_ID), None)

    _, lines = _audit_lines(capsys)
    assert len(lines) == 1
    assert lines[0]["action"] == "suspend_lab"


def test_no_secret_value_reaches_the_log(orchestrator, stubs, provisionable, capsys):
    """記録に秘匿値 3 種の値が含まれない（AC2.4.1・BR4.1）。

    MicroVM 用の資格情報（`role=kernel` の配布コード）・短命トークン
    （`X-aws-proxy-auth`）・配布コード（受講者コード）。番兵値を入れて払い出しと
    トークン発行を通し、捕捉した出力全文に部分一致で 0 件であることを見る。

    配布コードは `actor` のハッシュとしてだけ現れる。

    **2026-10-20 の 2 回目の差し戻しで件数の照合を直した。** Step 15 がラボ単位の
    行を 2 行足したので、払い出し 1 台 ＋ トークン発行 1 回で 4 行になる
    （`provision_lab` の開始・成功 ＋ `create_labs` ＋ `token_lab`）。秘匿値が
    記録に出ないというこのテストの主題は変えておらず、増えた 2 行も同じ
    `_assert_no_secrets` の対象に入っている。
    """
    ledger, _progress, mvm = stubs
    _expect_create_one_lab(ledger, mvm)
    _expect_token_lab(ledger, mvm)

    with _patched_urlopen(orchestrator):
        created = orchestrator.handler(
            _event("POST", "/labs", body=json.dumps({"count": 1})), None
        )
    orchestrator.handler(_event("POST", f"/labs/{_LAB_ID}/token", path_lab_id=_LAB_ID), None)

    out, lines = _audit_lines(capsys)
    assert len(lines) == 4
    _assert_no_secrets(out)
    # 受講者コードは払い出し応答にだけ載る(既存の仕様)。記録に出ないことがここの主題。
    assert _SENTINEL_LAB_CODE in created["body"]
    # ハッシュは出てよい。それが actor の作り方である。
    assert _digest(_SENTINEL_LAB_CODE) in out


def test_failure_record_keeps_only_the_exception_class_name(orchestrator, stubs, capsys):
    """失敗の記録に例外のメッセージが含まれない（AC2.4.2・BR4.2）。

    boto3 の例外メッセージには操作の対象（表名・キー値＝配布コードそのもの）が
    混ざりうる。残すのはクラス名までである。受け口の台帳書き込み失敗
    （既存の `print(f"[progress] update failed ...")` の置き換え）で見る。
    """
    _ledger, progress, _mvm = stubs
    progress.add_client_error(
        "update_item",
        service_error_code="ProvisionedThroughputExceededException",
        service_message=f"{_SENTINEL_EXC_MESSAGE} key={_SENTINEL_KERNEL_CODE}",
    )

    response = orchestrator.handler(_progress_event(), None)

    assert response["statusCode"] == 500
    out, lines = _audit_lines(capsys)
    assert len(lines) == 1
    assert lines[0]["action"] == "report_progress"
    assert lines[0]["outcome"] == "failed"
    assert lines[0]["error"] == "ProvisionedThroughputExceededException"
    _assert_no_secrets(out)
    assert _SENTINEL_EXC_MESSAGE not in response["body"]


# =============================================================================
# 節 3: 受け口の拒否・入力検証の記録（計画の Step 14・Build and Test からの差し戻し分）
# =============================================================================
# `report_progress` の 3 経路（`role` 不一致の 403・`labId` 不一致の 403・入力検証落ちの
# 400）だけが「4xx には記録を出さない」（BR5.2）の例外である。他の 4xx に記録が
# 出ないことは節 2 の `test_token_lab_4xx_emits_no_record` が今も確かめている。
#
# `action` は成功と同じ `report_progress` のまま（BR2.1 の 9 値を広げない・BR2.2）。
# 分かれるのは `outcome="denied"` と optional キー `reject_reason` である。
def test_progress_non_kernel_role_rejection_is_recorded(orchestrator, stubs, capsys):
    """`role` が `kernel` でない 403 で記録が 1 行出る（NFR-U2-O7・AC3.3.3 の後半）。

    `role` は context の実際の値（ここでは `trainee`）、`labId` は context の値。
    受講者が自分の配布コードで合否を自己申告しようとした痕跡がこの 1 行で読める。
    """
    _ledger, _progress, _mvm = stubs

    response = orchestrator.handler(_progress_event(role="trainee"), None)

    assert response["statusCode"] == 403
    _, lines = _audit_lines(capsys)
    assert len(lines) == 1
    assert lines[0]["action"] == "report_progress"
    assert lines[0]["outcome"] == "denied"
    assert lines[0]["reject_reason"] == "role_not_kernel"
    assert lines[0]["role"] == "trainee"
    assert lines[0]["labId"] == _LAB_ID


def test_progress_lab_id_mismatch_rejection_records_the_claimed_lab(
    orchestrator, stubs, capsys
):
    """`labId` 不一致の 403 で `claimed_lab_id` が path の値になる（NFR-U2-O3・AC2.3.2）。

    `labId` は context の値（本来のラボ）で、`claimed_lab_id` は名乗った先。2 つを
    別のキーに分けてあるので、どのラボの資格情報がどのラボへ報告しようとしたかが
    1 行で読める。
    """
    _ledger, _progress, _mvm = stubs
    other_lab = "lab-test-9999"

    response = orchestrator.handler(
        _progress_event(path_lab_id=other_lab), None
    )

    assert response["statusCode"] == 403
    _, lines = _audit_lines(capsys)
    assert len(lines) == 1
    assert lines[0]["outcome"] == "denied"
    assert lines[0]["reject_reason"] == "lab_id_mismatch"
    assert lines[0]["labId"] == _LAB_ID
    assert lines[0]["claimed_lab_id"] == other_lab


def test_progress_non_json_body_rejection_is_recorded(orchestrator, stubs, capsys):
    """JSON として読めない body の 400 で記録が 1 行出る（NFR-U2-O4）。

    `json.loads` が落ちる経路。下のテストの `_progress_body_error` の経路と
    **同じ** `reject_reason` になる（受け手が取る行動が同じなので分類を増やさない）。
    """
    _ledger, _progress, _mvm = stubs

    response = orchestrator.handler(_progress_event(body="not json at all"), None)

    assert response["statusCode"] == 400
    _, lines = _audit_lines(capsys)
    assert len(lines) == 1
    assert lines[0]["action"] == "report_progress"
    assert lines[0]["outcome"] == "denied"
    assert lines[0]["reject_reason"] == "invalid_body"
    assert lines[0]["labId"] == _LAB_ID


def test_progress_invalid_body_rejection_keeps_the_body_out_of_the_record(
    orchestrator, stubs, capsys
):
    """未知のキーを含む 400 で、body のキー名も値も記録に出ない（NFR-U2-O4・BR4.1）。

    `_progress_body_error` の戻り値（`unexpected fields: spoofKey` のような文）は
    未知の項目名を含むので、記録には渡さず応答にだけ使う。公開エンドポイントに
    送られてきた文字列が、そのままログへ流れる経路を作らない（AC2.4.1）。
    """
    _ledger, _progress, _mvm = stubs
    body = json.dumps({**json.loads(_progress_body()), "spoofKey": "spoofValue"})

    response = orchestrator.handler(_progress_event(body=body), None)

    assert response["statusCode"] == 400
    out, lines = _audit_lines(capsys)
    assert len(lines) == 1
    assert lines[0]["reject_reason"] == "invalid_body"
    # キー名も値も記録に出ない。応答には理由として項目名が載る（人が直すため）。
    assert "spoofKey" not in out
    assert "spoofValue" not in out
    assert "spoofKey" in response["body"]


def test_progress_rejection_records_carry_no_secret_values(orchestrator, stubs, capsys):
    """3 経路の記録に秘匿値 4 種の番兵値が部分一致で 0 件（AC2.4.1・AC2.4.2）。

    MicroVM 用の配布コードはヘッダで届くが、記録に出るのは `actor` のハッシュ部
    だけである。台帳にも読みも書きもしていない（Stubber に応答を 1 つも積んで
    いないので、呼べば Stubber が落ちる）。
    """
    _ledger, _progress, _mvm = stubs

    orchestrator.handler(_progress_event(role="trainee"), None)
    orchestrator.handler(_progress_event(path_lab_id="lab-test-9999"), None)
    orchestrator.handler(
        _progress_event(body=json.dumps({"taskId": _SENTINEL_KERNEL_CODE})), None
    )

    out, lines = _audit_lines(capsys)
    assert len(lines) == 3
    assert {line["outcome"] for line in lines} == {"denied"}
    _assert_no_secrets(out)
    # 配布コードはハッシュとしてだけ現れる。それが actor の作り方である。
    assert _digest(_SENTINEL_KERNEL_CODE) in out


# =============================================================================
# 節 4: 払い出しのラボ単位の記録（計画の Step 16・2 回目の差し戻し分）
# =============================================================================
# `create_labs` は 1 リクエスト 1 行のままで（`labId` は `null`・NFR-U4-O1・NFR-U4-R5）、
# ラボ 1 台ごとの粒度は `action="provision_lab"` の別の行が担う（NFR-U1-O1・NFR-U1-O2）。
# `provision_lab` は BR2.3 の経路で BR2.1 の値域に足した 10 番目の値である。
#
# **`create_labs` に `labId` を載せる形は採っていない。** 1 リクエストで N+1 行の
# `create_labs` が出て「1 操作 1 行」（NFR-U4-R5）に当たるため、粒度の違いは `action` の
# 違いとして表す。この並びが BR2.2（成功と失敗で `action` を変えない）と衝突しない理由は
# `src/orchestrator/index.py` の `create_labs` のコメントに書いた。
@pytest.fixture
def provisionable_two(orchestrator, monkeypatch):
    """ラボ 2 台の払い出しが通る前提（配布コードは番兵値を 2 周分）。

    `provisionable` は 1 台分（2 件）しか発行しないので、2 台のループを通すために
    4 件を返す fixture を別に置く。番兵値は同じ値を使い回す — 秘匿値が記録に
    出ないことの確認（下の 4 件目）にはこれで足りる。
    """
    monkeypatch.setattr(orchestrator, "API_ENDPOINT", _CONTROL_PLANE_URL)
    issued = iter(
        [
            _SENTINEL_LAB_CODE,
            _SENTINEL_KERNEL_CODE,
            _SENTINEL_LAB_CODE,
            _SENTINEL_KERNEL_CODE,
        ]
    )
    monkeypatch.setattr(orchestrator, "_new_access_code", lambda: next(issued))


def _create_two_labs(orchestrator, ledger, mvm):
    """ラボ 2 台を 1 リクエストで払い出す（Stubber には 2 周分を積む）。"""
    _expect_create_one_lab(ledger, mvm)
    _expect_create_one_lab(ledger, mvm)
    with _patched_urlopen(orchestrator):
        return orchestrator.handler(_event("POST", "/labs", body=json.dumps({"count": 2})), None)


def test_provisioning_emits_a_started_line_per_lab(
    orchestrator, stubs, provisionable_two, capsys
):
    """ラボ 2 台の払い出しで開始の行が 2 行出る（NFR-U1-O1）。

    `labId` はこの時点でまだ無いので `null`。突き合わせの手がかりは `seq`
    （1 始まりの通し番号）で、`requested` にはこの呼び出しで頼まれた台数が乗る。
    開始の行があるので「開始だけあって成功が無い `seq`」として落ちた 1 台を
    数えられる。
    """
    ledger, _progress, mvm = stubs

    response = _create_two_labs(orchestrator, ledger, mvm)

    assert response["statusCode"] == 201
    _, lines = _audit_lines(capsys)
    started = [
        line
        for line in lines
        if line["action"] == "provision_lab" and line["outcome"] == "started"
    ]
    assert len(started) == 2
    assert [line["seq"] for line in started] == [1, 2]
    assert {line["requested"] for line in started} == {2}
    assert all(line["labId"] is None for line in started)
    # 必須 5 キーはラボ単位の行でも省かない（BR1.2）。
    assert all(set(line) >= {"time", "action", "role", "labId", "actor"} for line in started)


def test_provisioning_emits_an_ok_line_per_lab_with_its_lab_id(
    orchestrator, stubs, provisionable_two, capsys
):
    """ラボ単位の成功の行が 2 行出て、それぞれに `labId` が入る（NFR-U1-O2）。

    `seq` は開始の行と同じ値を載せるので、開始と成功を 1 台ごとに突き合わせられる。
    `labId` は `_provision_lab` の返り値のラボの識別子で、2 台は別の値になる。
    """
    ledger, _progress, mvm = stubs

    response = _create_two_labs(orchestrator, ledger, mvm)

    assert response["statusCode"] == 201
    _, lines = _audit_lines(capsys)
    succeeded = [
        line for line in lines if line["action"] == "provision_lab" and line["outcome"] == "ok"
    ]
    assert len(succeeded) == 2
    assert [line["seq"] for line in succeeded] == [1, 2]
    lab_ids = [line["labId"] for line in succeeded]
    assert all(isinstance(lab_id, str) and lab_id for lab_id in lab_ids)
    assert len(set(lab_ids)) == 2
    # 応答に返したラボと同じ識別子であること（記録と応答が別の値を指さない）。
    assert sorted(lab_ids) == sorted(lab["labId"] for lab in json.loads(response["body"])["labs"])


def test_provisioning_still_emits_exactly_one_request_level_line(
    orchestrator, stubs, provisionable_two, capsys
):
    """1 リクエスト 1 行の `create_labs` が変わらず 1 行だけ出る（NFR-U4-O1・NFR-U4-R5）。

    ラボ単位の行を足しても操作の行は増やさない。`labId` は払い出し 1 回で複数ラボを
    作るので特定できず `null` のままである（BR1.2）。
    """
    ledger, _progress, mvm = stubs

    _create_two_labs(orchestrator, ledger, mvm)

    _, lines = _audit_lines(capsys)
    request_level = [line for line in lines if line["action"] == "create_labs"]
    assert len(request_level) == 1
    assert request_level[0]["outcome"] == "ok"
    assert request_level[0]["labId"] is None
    # 並びは「開始 → 成功」を 2 周したあとに操作の行。操作の行が最後に来るのは、
    # 払い出し全体の結果が確定してから出すためである。
    assert lines[-1]["action"] == "create_labs"
    assert len(lines) == 5


def test_per_lab_records_carry_no_secret_values(
    orchestrator, stubs, provisionable_two, capsys
):
    """ラボ単位の行に配布コード・`kernelCode`・トークンの番兵値が出ない（AC2.4.1・BR4.1）。

    `_provision_lab` の返り値には受講者コードが入っているが、記録に渡すのは
    `labId` だけである（NFR-U1-S2）。`kernelCode` は返り値に載らないが、台帳へは
    書くので番兵値として捕捉の対象に入れてある。
    """
    ledger, _progress, mvm = stubs

    response = _create_two_labs(orchestrator, ledger, mvm)

    out, lines = _audit_lines(capsys)
    per_lab = [line for line in lines if line["action"] == "provision_lab"]
    assert len(per_lab) == 4
    _assert_no_secrets(out)
    # ラボ単位の行のキーは 5 キー + outcome + seq（+ 開始の行の requested）だけ。
    # 返り値の code や assignee が紛れ込んでいないことを値域で縛る。
    assert all(
        set(line) <= {"time", "action", "role", "labId", "actor", "outcome", "seq", "requested"}
        for line in per_lab
    )
    # 受講者コードは払い出し応答にだけ載る（既存の仕様）。
    assert _SENTINEL_LAB_CODE in response["body"]
