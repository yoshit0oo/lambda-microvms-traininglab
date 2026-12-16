"""`LabOrchestrator` の採点報告の受け口（`POST /labs/{labId}/progress`）の単体テスト。

観点は 3 つ。名乗りが条件を満たさない報告を台帳に触れずに拒むこと（BR3.1・BR3.2・
BR3.8）、入力をちょうど 4 項目の形で検証すること（BR2.1〜BR2.5）、そして台帳への
1 回の更新が「加算・条件式なし・ヒントを下げない」を満たすこと（BR3.3〜BR3.7・BR4.1）。

boto3 は botocore Stubber 一本化で止める（`project.md` の Mandated）。`moto` は使わず、
実 AWS には一切出ない。Stubber を当てるのは受け口専用の resource（`progress_table`）の
下敷きクライアントで、既存 6 経路が使う `table` / `codes_table` のものとは別物である。

既存 6 経路のテスト（`test_orchestrator_provisioning.py`）には手を入れない。
`_can_touch_lab` の振る舞いを確かめるテストも足さない（この単位はその関数を触らない）。
"""

from __future__ import annotations

import copy
import json
import re

import pytest
from botocore.stub import ANY, Stubber

# ダミーの固定値。実機の labId も配布コードも書かない（`project.md` の Forbidden）。
_LAB_ID = "lab-aaa"
_OTHER_LAB_ID = "lab-bbb"
_FIXED_NOW = "2026-10-02T00:00:00+00:00"
# ISO 8601（`datetime.isoformat()` が出す形）。秒の小数部とオフセットは任意。
_ISO8601 = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?([+-]\d{2}:\d{2}|Z)$")


# --- 共通の足場 --------------------------------------------------------------
@pytest.fixture
def ledger(orchestrator):
    """`progress` 表の Stubber。期待を積まずに呼ばれれば、その時点で落ちる。"""
    stubber = Stubber(orchestrator.progress_table.meta.client)
    stubber.activate()
    try:
        yield stubber
    finally:
        stubber.deactivate()


@pytest.fixture
def recorded(orchestrator):
    """`update_item` に実際に渡った引数を控える。

    `before-parameter-build.dynamodb.UpdateItem` で拾うのは、この段ではまだ引数が
    素の Python の値（DynamoDB の AttributeValue 形式へ変換される前）であるため。
    控えた辞書は後で変換器に書き換えられるので deepcopy して持つ。
    """
    calls: list[dict] = []
    events = orchestrator.progress_table.meta.client.meta.events

    def _record(params, **kwargs):
        calls.append(copy.deepcopy(params))

    events.register("before-parameter-build.dynamodb.UpdateItem", _record)
    try:
        yield calls
    finally:
        events.unregister("before-parameter-build.dynamodb.UpdateItem", _record)


def _body(**overrides):
    body = {"taskId": "Q1", "passed": True, "attempts": 2, "hintsUsed": False}
    body.update(overrides)
    return body


def _event(
    *,
    role="kernel",
    context_lab_id=_LAB_ID,
    path_lab_id=_LAB_ID,
    body=None,
    raw_body=None,
):
    """API Gateway HTTP API の payload v2 の形。

    認可の文脈は `requestContext.authorizer.lambda` に入る（既存の `_auth_context`
    が読む場所）。`role` の既定は `kernel` で、これが報告を受ける唯一の値である
    （BR3.8）。`role=None` を渡すと context から `role` ごと落とす。
    """
    if raw_body is None:
        raw_body = json.dumps(_body() if body is None else body)
    ctx = {}
    if role is not None:
        ctx["role"] = role
    if context_lab_id is not None:
        ctx["labId"] = context_lab_id
    return {
        "requestContext": {"http": {"method": "POST"}, "authorizer": {"lambda": ctx}},
        "rawPath": f"/labs/{path_lab_id}/progress",
        "pathParameters": {"labId": path_lab_id},
        "body": raw_body,
    }


def _expect_update(orchestrator, ledger, **overrides):
    """正常系の `update_item` の期待を 1 件積む。引数は厳密一致で突き合わせる。"""
    expected = {
        "TableName": orchestrator.progress_table.name,
        "Key": {"labId": _LAB_ID, "taskId": "Q1"},
        "UpdateExpression": "ADD attempts :one SET passed = :p, lastAttemptAt = :t",
        "ExpressionAttributeValues": {":one": 1, ":p": True, ":t": ANY},
    }
    expected.update(overrides)
    ledger.add_response("update_item", {}, expected)


# --- 正常系 ------------------------------------------------------------------
def test_report_is_accepted_and_written_once(orchestrator, ledger, recorded, lambda_context):
    """正常な報告を受理し、台帳に 1 回だけ書いて `{"ok": true}` を返す（BR4.1・AC1.4.1）。

    時刻は差し替えず、受け口が打った値が ISO 8601 の形であることを確かめる（BR3.7）。
    """
    _expect_update(orchestrator, ledger)

    response = orchestrator.handler(_event(), lambda_context())

    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == {"ok": True}
    # 積んだ期待がちょうど 1 件消費された（＝更新は 1 回きり）。
    ledger.assert_no_pending_responses()
    assert len(recorded) == 1
    assert _ISO8601.match(recorded[0]["ExpressionAttributeValues"][":t"])


def test_write_key_comes_from_auth_context(
    orchestrator, ledger, recorded, lambda_context, monkeypatch
):
    """書き込みのキーの `labId` は context の値（BR3.1・AC1.3.3・NFR-U2-S1）。

    body に `labId` を載せても書き込みには使われない。この受け口では「ちょうど 4 項目」
    の検証が先に立つので、body の `labId` はそもそも 400 で弾かれる（下の検証の節）。
    """
    monkeypatch.setattr(orchestrator, "_now_iso8601", lambda: _FIXED_NOW)
    _expect_update(
        orchestrator,
        ledger,
        ExpressionAttributeValues={":one": 1, ":p": True, ":t": _FIXED_NOW},
    )

    response = orchestrator.handler(_event(), lambda_context())

    assert response["statusCode"] == 200
    assert recorded[0]["Key"] == {"labId": _LAB_ID, "taskId": "Q1"}
    assert recorded[0]["Key"]["labId"] != _OTHER_LAB_ID


def test_attempts_is_added_and_reported_value_is_not_stored(
    orchestrator, ledger, recorded, lambda_context, monkeypatch
):
    """試行回数は `ADD` で 1 ずつ加算し、送られてきた値は保存しない（BR3.4・AC1.4.3）。"""
    monkeypatch.setattr(orchestrator, "_now_iso8601", lambda: _FIXED_NOW)
    _expect_update(
        orchestrator,
        ledger,
        ExpressionAttributeValues={":one": 1, ":p": True, ":t": _FIXED_NOW},
    )

    # kernel 側が 7 回目だと名乗っても、台帳には 7 を入れない。
    response = orchestrator.handler(_event(body=_body(attempts=7)), lambda_context())

    assert response["statusCode"] == 200
    params = recorded[0]
    assert "ADD attempts :one" in params["UpdateExpression"]
    assert "7" not in params["UpdateExpression"]
    assert 7 not in params["ExpressionAttributeValues"].values()
    assert params["ExpressionAttributeValues"][":one"] == 1


def test_update_has_no_condition_expression(
    orchestrator, ledger, recorded, lambda_context, monkeypatch
):
    """条件式を付けない（BR3.5・AC1.4.4・NFR-U2-R4）。

    付けると到着順が入れ替わったときに書き込みが落ち、試行回数が実態より減る。
    """
    monkeypatch.setattr(orchestrator, "_now_iso8601", lambda: _FIXED_NOW)
    _expect_update(
        orchestrator,
        ledger,
        ExpressionAttributeValues={":one": 1, ":p": True, ":t": _FIXED_NOW},
    )

    orchestrator.handler(_event(), lambda_context())

    assert "ConditionExpression" not in recorded[0]


def test_hints_used_is_set_only_when_true(
    orchestrator, ledger, recorded, lambda_context, monkeypatch
):
    """`hintsUsed` は `true` のときだけ式に含める。`false` で下げない（BR3.6）。"""
    monkeypatch.setattr(orchestrator, "_now_iso8601", lambda: _FIXED_NOW)
    _expect_update(
        orchestrator,
        ledger,
        ExpressionAttributeValues={":one": 1, ":p": True, ":t": _FIXED_NOW},
    )
    _expect_update(
        orchestrator,
        ledger,
        UpdateExpression=(
            "ADD attempts :one SET passed = :p, lastAttemptAt = :t, hintsUsed = :h"
        ),
        ExpressionAttributeValues={":one": 1, ":p": True, ":t": _FIXED_NOW, ":h": True},
    )

    orchestrator.handler(_event(body=_body(hintsUsed=False)), lambda_context())
    orchestrator.handler(_event(body=_body(hintsUsed=True)), lambda_context())

    ledger.assert_no_pending_responses()
    # false のときは式にも値にも現れない（既存の true を打ち消さない）。
    assert "hintsUsed" not in recorded[0]["UpdateExpression"]
    assert ":h" not in recorded[0]["ExpressionAttributeValues"]
    # true のときだけ SET に入る。
    assert "hintsUsed = :h" in recorded[1]["UpdateExpression"]
    assert recorded[1]["ExpressionAttributeValues"][":h"] is True


# --- 名乗りの食い違い --------------------------------------------------------
def test_lab_id_mismatch_is_rejected_without_touching_ledger(
    orchestrator, ledger, recorded, lambda_context
):
    """path の `labId` が context と食い違えば 403。台帳に読みも書きもしない（BR3.2）。

    Stubber に期待を 1 件も積んでいないので、台帳を触っていればここで落ちる。
    """
    response = orchestrator.handler(
        _event(context_lab_id=_LAB_ID, path_lab_id=_OTHER_LAB_ID), lambda_context()
    )

    assert response["statusCode"] == 403
    body = json.loads(response["body"])
    assert list(body) == ["error"]
    # `role` の不一致とは応答の 1 行を分ける（BR3.8 の 403 と読み分けられる形）。
    assert body["error"] != "kernel credential required"
    assert recorded == []


def test_missing_context_lab_id_is_rejected(orchestrator, ledger, recorded, lambda_context):
    """context に `labId` が無ければ 403（書き込みのキーを作れない）。"""
    response = orchestrator.handler(_event(context_lab_id=None), lambda_context())

    assert response["statusCode"] == 403
    assert recorded == []


@pytest.mark.parametrize("role", ["trainee", "instructor", None])
def test_non_kernel_role_is_rejected_without_touching_ledger(
    orchestrator, ledger, recorded, lambda_context, role
):
    """`role` が `kernel` でなければ 403。台帳に読みも書きもしない（BR3.8・NFR-U2-S9）。

    `labId` は context と path で一致させてある。それでも拒むことが要点で、
    authorizer は `trainee` の行にも `labId` を載せるため、`labId` の一致だけを
    条件にすると受講者が自分の配布コードで合否を自己申告できてしまう。

    Stubber に期待を 1 件も積んでいないので、台帳を触っていればここで落ちる。
    """
    response = orchestrator.handler(_event(role=role), lambda_context())

    assert response["statusCode"] == 403
    body = json.loads(response["body"])
    assert list(body) == ["error"]
    # `labId` の食い違いとは応答の 1 行を分ける（機械は 403 だけで分岐する）。
    assert body["error"] == "kernel credential required"
    assert recorded == []


def test_kernel_role_is_the_only_accepted_role(orchestrator, ledger, recorded, lambda_context):
    """判定関数そのものも `kernel` 以外を通さない（BR3.8 を関数の水準で押さえる）。

    `handler` 越しの確認（上のテスト）と別に置くのは、将来 route を増やしたときに
    呼び出し側で `role` を渡し忘れても、関数側の条件が残っていることを示すため。
    """
    assert orchestrator._progress_lab_matches("kernel", _LAB_ID, _LAB_ID) is True
    for role in ("trainee", "instructor", None, "", "KERNEL"):
        assert orchestrator._progress_lab_matches(role, _LAB_ID, _LAB_ID) is False
    assert recorded == []


# --- 入力検証 ----------------------------------------------------------------
@pytest.mark.parametrize(
    ("label", "payload"),
    [
        ("未知の項目", _body(labId=_OTHER_LAB_ID)),
        ("項目の欠落", {"taskId": "Q1", "passed": True, "attempts": 1}),
        ("taskId が Q0", _body(taskId="Q0")),
        ("taskId の形違い", _body(taskId="Qabc")),
        ("taskId が数値", _body(taskId=1)),
        ("attempts が 0", _body(attempts=0)),
        ("attempts が bool", _body(attempts=True)),
        ("attempts が文字列", _body(attempts="2")),
        ("passed が文字列", _body(passed="false")),
        ("hintsUsed が数値", _body(hintsUsed=0)),
    ],
)
def test_invalid_body_is_rejected_without_touching_ledger(
    orchestrator, ledger, recorded, lambda_context, label, payload
):
    """入力検証に落ちたらどれでも 400。`error` 1 項目だけを返す（BR2.1〜BR2.5）。

    `attempts` が `bool` のときも 400 になることを明示する。Python では `True` が
    `int` の派生なので、素の `isinstance(x, int)` だと 1 として通ってしまう。
    """
    response = orchestrator.handler(_event(body=payload), lambda_context())

    assert response["statusCode"] == 400, label
    body = json.loads(response["body"])
    assert list(body) == ["error"], label
    assert isinstance(body["error"], str) and body["error"], label
    assert recorded == [], label


def test_non_json_body_is_rejected(orchestrator, ledger, recorded, lambda_context):
    """JSON として読めない body も 400（例外を外へ出さない）。"""
    for raw in ("", "not json", "[]", "null"):
        response = orchestrator.handler(_event(raw_body=raw), lambda_context())
        assert response["statusCode"] == 400, raw
        assert list(json.loads(response["body"])) == ["error"], raw
    assert recorded == []


# --- 台帳の失敗 --------------------------------------------------------------
def test_ledger_failure_returns_5xx(orchestrator, ledger, lambda_context, monkeypatch):
    """台帳への書き込みが失敗したら 5xx を返し、成功を装わない（NFR-U2-R5）。"""
    monkeypatch.setattr(orchestrator, "_now_iso8601", lambda: _FIXED_NOW)
    ledger.add_client_error("update_item", service_error_code="InternalServerError")

    response = orchestrator.handler(_event(), lambda_context())

    assert 500 <= response["statusCode"] < 600
    body = json.loads(response["body"])
    assert list(body) == ["error"]
    assert "ok" not in body
    # 例外の文字列（表名・エラーメッセージ）を応答に載せない（BR4.3）。
    assert orchestrator.progress_table.name not in body["error"]


# --- 同居の規律 --------------------------------------------------------------
def test_receiver_uses_its_own_dynamodb_client(orchestrator):
    """受け口は既存 6 経路の resource を使い回さない（NFR-U2-R3 の逸脱をこの route に閉じる）。

    `Config` を既存の resource に渡すと既存 6 経路の粘り方が変わるため、別に作る。
    """
    assert orchestrator.progress_table.meta.client is not orchestrator.table.meta.client
    config = orchestrator.progress_table.meta.client.meta.config
    assert config.connect_timeout == 1
    assert config.read_timeout == 2
    # legacy モードでは max_attempts はリトライ回数（＝内部の総試行回数は +1）なので、
    # 総試行回数を直接書く total_max_attempts を使う。1 回だけ試す。
    assert config.retries["total_max_attempts"] == 1
