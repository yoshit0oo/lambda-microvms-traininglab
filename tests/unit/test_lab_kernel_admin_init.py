"""`LabKernelApp` の初期化の受け口（`POST /admin/init`）の単体テスト。

観点は 3 項目を同時に保持すること（BR1.3）、保持済みを真偽値 1 つで示すこと（BR1.4）、
不正な body を 400 で拒んで何も保持しないこと（BR1.5・BR1.6）、そして応答にも
モジュールにも旧方式の痕跡が残っていないこと（BR4.3〜BR4.5）。

Flask のテストクライアントで直接叩く。外部通信は 0 回で、AWS には触れない。
"""

from __future__ import annotations

import pytest

_LAB_ID = "11111111-2222-3333-4444-555555555555"
_CONTROL_PLANE_URL = "https://control-plane.test.invalid"
_KERNEL_CODE = "lab-bbbbbb"


@pytest.fixture
def client(lab_kernel):
    """毎回まっさらな未初期化状態から始める（テスト間で保持した値を共有しない）。"""
    lab_kernel.PROGRESS["labId"] = None
    lab_kernel.LAB_SESSION["controlPlaneUrl"] = None
    lab_kernel.LAB_SESSION["kernelCode"] = None
    return lab_kernel.app.test_client()


def _body(**overrides):
    body = {
        "labId": _LAB_ID,
        "controlPlaneUrl": _CONTROL_PLANE_URL,
        "kernelCode": _KERNEL_CODE,
    }
    body.update(overrides)
    return body


def _assert_nothing_held(lab_kernel):
    assert lab_kernel.PROGRESS["labId"] is None
    assert lab_kernel.LAB_SESSION["controlPlaneUrl"] is None
    assert lab_kernel.LAB_SESSION["kernelCode"] is None


def test_three_fields_are_held_together(client, lab_kernel):
    """3 項目が揃えば同時に保持し、`controlPlaneReady=true` を返す（BR1.3・BR1.4）。"""
    response = client.post("/admin/init", json=_body())

    assert response.status_code == 200
    assert response.get_json() == {
        "ok": True,
        "labId": _LAB_ID,
        "controlPlaneReady": True,
    }
    assert lab_kernel.LAB_SESSION["controlPlaneUrl"] == _CONTROL_PLANE_URL
    assert lab_kernel.LAB_SESSION["kernelCode"] == _KERNEL_CODE


@pytest.mark.parametrize("dropped", ["labId", "controlPlaneUrl", "kernelCode"])
def test_missing_field_is_rejected(client, lab_kernel, dropped):
    """必須項目が欠ければ 400 で拒み、何も保持しない（BR1.5）。

    半端に保持すると、送り先か資格情報のどちらかが欠けたまま U2 の送信が始まる。
    """
    body = _body()
    del body[dropped]

    response = client.post("/admin/init", json=body)

    assert response.status_code == 400
    _assert_nothing_held(lab_kernel)


def test_malformed_control_plane_url_is_rejected(client, lab_kernel):
    """所在が URL の形をしていなければ 400（BR1.5）。"""
    response = client.post("/admin/init", json=_body(controlPlaneUrl="control-plane.test.invalid"))

    assert response.status_code == 400
    _assert_nothing_held(lab_kernel)


def test_unexpected_field_is_rejected(client, lab_kernel):
    """3 項目以外が混ざっていれば 400。黙って無視しない（BR1.6）。

    旧方式の項目が送られてきたときに 400 が返ること自体が、制御プレーンと
    イメージの版がずれているという合図になる。
    """
    body = _body()
    body["ws" + "Secret"] = "deadbeef"  # 旧方式の項目名（この文字列を source に残さない）

    response = client.post("/admin/init", json=body)

    assert response.status_code == 400
    _assert_nothing_held(lab_kernel)


def test_response_never_carries_the_held_values(client):
    """応答に保持した値そのものが出ない（BR1.4・BR2.5・NFR-U1-S1）。

    長さもハッシュも返さない。外から見えるのは真偽値 1 つだけ。
    """
    response = client.post("/admin/init", json=_body())
    raw = response.get_data(as_text=True)

    assert _KERNEL_CODE not in raw
    assert _CONTROL_PLANE_URL not in raw
    assert set(response.get_json()) == {"ok", "labId", "controlPlaneReady"}


def test_no_legacy_scheme_remains(lab_kernel):
    """旧 HMAC チケット方式の保持・取り込み・応答の語が残っていない（BR4.3〜BR4.5）。"""
    import inspect

    assert not hasattr(lab_kernel, "_WS_SECRET")
    assert not hasattr(lab_kernel, "hmac")
    assert not hasattr(lab_kernel, "hashlib")

    source = inspect.getsource(lab_kernel)
    for word in ("ws_ticket", "ws" + "Secret", "TICKET_EXPIRATION", "hasSecret"):
        assert word not in source, f"旧方式の語が残っている: {word}"
