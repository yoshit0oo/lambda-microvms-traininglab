"""`LabKernelApp` の採点報告の送信（`_report_progress_once`）の単体テスト。

観点は 3 つ。4 つの失敗の型をすべて返り値に畳むこと（BR1.3・BR1.4・NFR-U2-R1）、
宛先・ヘッダ・body が契約どおりに組まれること（BR1.2・契約 C2）、そして採点が送信の
結果に左右されないこと（BR1.1・BR1.7・NFR-U2-R2）。

`urllib.request.urlopen` をモジュール属性として差し替えるので、**実ネットワークには
出ない**。`time.sleep` も差し替えて、実時間を待たないことと待機しないこと（BR1.5）を
同時に確かめる。

既存の `test_lab_kernel_admin_init.py` には手を入れない。`app/kernel/lab_kernel.py` の
テストも書かない（意図的な別実装で、この単位の対象外）。
"""

from __future__ import annotations

import copy
import io
import json
import queue
import threading
import urllib.error

import pytest

# ダミーの固定値。実在のラボコードも制御プレーンの所在も書かない
# （`project.md` の Forbidden）。`.invalid` は実在しないことが保証される TLD。
_LAB_ID = "lab-aaa"
_CONTROL_PLANE_URL = "https://control-plane.test.invalid"
_KERNEL_CODE = "test-kernel-code"


# --- 共通の足場 --------------------------------------------------------------
class _FakeResponse(io.BytesIO):
    """`urlopen` の戻り値の代替（with 文で使える最小限）。"""

    def __init__(self, status: int):
        super().__init__(json.dumps({"ok": True}).encode("utf-8"))
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()


class _Urlopen:
    """差し替える `urlopen`。呼ばれた引数を控え、指定した結末を起こす。"""

    def __init__(self, *, status=None, raises=None):
        self._status = status
        self._raises = raises
        self.calls: list[tuple] = []

    def __call__(self, req, timeout=None):
        self.calls.append((req, timeout))
        if self._raises is not None:
            raise self._raises
        return _FakeResponse(self._status)


def _http_error(code: int):
    """`urlopen` が 4xx / 5xx で投げる例外。URL を含むので、返り値へ渡してはいけない。"""
    return urllib.error.HTTPError(
        url=f"{_CONTROL_PLANE_URL}/labs/{_LAB_ID}/progress",
        code=code,
        msg="error",
        hdrs=None,
        fp=None,
    )


@pytest.fixture
def session(lab_kernel, monkeypatch):
    """初期化済みの状態を置く。グローバルなので終わったら元へ戻す。"""
    monkeypatch.setitem(lab_kernel.LAB_SESSION, "controlPlaneUrl", _CONTROL_PLANE_URL)
    monkeypatch.setitem(lab_kernel.LAB_SESSION, "kernelCode", _KERNEL_CODE)
    monkeypatch.setitem(lab_kernel.PROGRESS, "labId", _LAB_ID)
    # 採点を走らせるテストが試行回数を書き換えるので、丸ごと複製に差し替える。
    monkeypatch.setitem(
        lab_kernel.PROGRESS, "tasks", copy.deepcopy(lab_kernel.PROGRESS["tasks"])
    )
    return lab_kernel


@pytest.fixture
def no_sleep(lab_kernel, monkeypatch):
    """`time.sleep` の呼び出しを控える。実時間は待たない（BR1.5）。"""
    slept: list[float] = []
    monkeypatch.setattr(lab_kernel.time, "sleep", lambda seconds: slept.append(seconds))
    return slept


def _install(lab_kernel, monkeypatch, fake):
    monkeypatch.setattr(lab_kernel.urllib.request, "urlopen", fake)
    return fake


def _report(session):
    return session._report_progress_once("Q1", True, 2, False)


# --- 4 つの結末 --------------------------------------------------------------
def test_2xx_is_success(session, monkeypatch, no_sleep):
    """2xx を受けたら `ok=True`・`retryable=False`（BR1.4・契約 C5）。"""
    _install(session, monkeypatch, _Urlopen(status=200))

    outcome = _report(session)

    assert (outcome.ok, outcome.status, outcome.retryable) == (True, 200, False)
    assert no_sleep == []


def test_4xx_is_permanent_failure(session, monkeypatch, no_sleep):
    """4xx を受けたら `ok=False`・`retryable=False`（BR1.4・AC1.5.5）。

    認可の失敗を繰り返し試さないための分岐。429 も 4xx として扱う。
    """
    _install(session, monkeypatch, _Urlopen(raises=_http_error(403)))

    outcome = _report(session)

    assert (outcome.ok, outcome.status, outcome.retryable) == (False, 403, False)
    assert no_sleep == []


def test_5xx_is_retryable_failure(session, monkeypatch, no_sleep):
    """5xx を受けたら `ok=False`・`retryable=True`（BR1.4）。"""
    _install(session, monkeypatch, _Urlopen(raises=_http_error(503)))

    outcome = _report(session)

    assert (outcome.ok, outcome.status, outcome.retryable) == (False, 503, True)
    assert no_sleep == []


def test_unreachable_has_no_status(session, monkeypatch, no_sleep):
    """到達できないと `status=None`・`retryable=True`。例外は外へ出ない（BR1.3・NFR-U2-R1）。"""
    _install(session, monkeypatch, _Urlopen(raises=urllib.error.URLError("unreachable")))

    outcome = _report(session)

    assert (outcome.ok, outcome.status, outcome.retryable) == (False, None, True)
    assert no_sleep == []


def test_timeout_is_folded_into_return_value(session, monkeypatch):
    """タイムアウト（`OSError` の系）も返り値に畳まれる（NFR-U2-R1）。"""
    _install(session, monkeypatch, _Urlopen(raises=TimeoutError("timed out")))

    outcome = _report(session)

    assert (outcome.ok, outcome.status, outcome.retryable) == (False, None, True)


def test_unexpected_exception_is_folded_into_return_value(session, monkeypatch):
    """想定外の例外も外へ出さない（NFR-U2-R1）。採点を止めないことを優先する。"""
    _install(session, monkeypatch, _Urlopen(raises=RuntimeError("想定外")))

    outcome = _report(session)

    assert outcome.ok is False
    assert outcome.status is None


def test_missing_session_does_not_build_a_request(lab_kernel, monkeypatch):
    """所在または資格情報が無いときは送信を組み立てず、再送もしない形で返る。"""
    monkeypatch.setitem(lab_kernel.LAB_SESSION, "controlPlaneUrl", None)
    monkeypatch.setitem(lab_kernel.LAB_SESSION, "kernelCode", None)
    monkeypatch.setitem(lab_kernel.PROGRESS, "labId", None)
    fake = _install(lab_kernel, monkeypatch, _Urlopen(status=200))

    outcome = lab_kernel._report_progress_once("Q1", True, 1, False)

    assert (outcome.ok, outcome.status, outcome.retryable) == (False, None, False)
    assert fake.calls == []


# --- 組み立て ----------------------------------------------------------------
def test_request_is_built_per_contract(session, monkeypatch):
    """宛先・ヘッダ・body・タイムアウトが契約どおり（BR1.2・NFR-U2-P1・契約 C2）。"""
    fake = _install(session, monkeypatch, _Urlopen(status=200))

    session._report_progress_once("Q3", False, 5, True)

    assert len(fake.calls) == 1
    req, timeout = fake.calls[0]
    assert req.full_url == f"{_CONTROL_PLANE_URL}/labs/{_LAB_ID}/progress"
    assert req.get_method() == "POST"
    # 接続 1 秒・読み取り 1 秒で、1 回の送信の最悪が約 2 秒に収まる値。
    assert timeout == 1
    headers = {key.lower(): value for key, value in req.header_items()}
    assert headers["x-lab-code"] == _KERNEL_CODE
    assert headers["content-type"] == "application/json"
    # body はちょうど 4 項目。受け口は 4 項目以外を 400 で拒む。
    assert json.loads(req.data.decode("utf-8")) == {
        "taskId": "Q3",
        "passed": False,
        "attempts": 5,
        "hintsUsed": True,
    }
    # 資格情報は URL にも body にも載せない（ヘッダだけ）。
    assert _KERNEL_CODE not in req.full_url
    assert _KERNEL_CODE.encode("utf-8") not in req.data


def test_outcome_carries_no_secret(session, monkeypatch):
    """返り値に資格情報も所在も含めない（BR1.6・BR4.3・NFR-U2-S4）。

    `urllib` の例外には URL が含まれうるので、例外オブジェクトをそのまま渡していれば
    ここで露見する。
    """
    _install(session, monkeypatch, _Urlopen(raises=_http_error(401)))

    outcome = _report(session)

    assert {f for f in vars(outcome)} == {"ok", "status", "retryable"}
    rendered = repr(outcome)
    assert _KERNEL_CODE not in rendered
    assert _CONTROL_PLANE_URL not in rendered
    assert _LAB_ID not in rendered


# --- 採点との関係 ------------------------------------------------------------
# U3 で送信は `_grade` から別の流れ（スレッド名 `report-progress-<課題>`）へ移った。
# 採点が戻った時点では送信が済んでいないので、数える前に流れの終わりを待つ。
def _join_report_threads():
    for t in threading.enumerate():
        if t.name.startswith("report-progress-"):
            t.join(timeout=1)
            assert not t.is_alive(), f"報告の流れが終わらない: {t.name}"


def _drain_notices(lab_kernel):
    out = []
    while True:
        try:
            out.append(lab_kernel.PENDING_NOTICES.get_nowait())
        except queue.Empty:
            return out


@pytest.fixture
def clean_notices(lab_kernel):
    """U3 の未記録の集合と送出待ちを前後で空にする（`lab_kernel` は session scope）。"""
    lab_kernel.UNRECORDED_TASKS.clear()
    _drain_notices(lab_kernel)
    yield lab_kernel
    _join_report_threads()
    lab_kernel.UNRECORDED_TASKS.clear()
    _drain_notices(lab_kernel)


def test_grading_is_unaffected_by_report_failure(
    session, monkeypatch, no_sleep, clean_notices
):
    """送信が失敗しても採点の結果は返る（BR1.1・BR1.7・AC1.2.3）。

    `RuntimeError` は送信関数が `retryable=True` に畳むので、U3 の流れが採点 1 回に
    つき 3 回送り 2 回待つ。採点 3 回で送信 9 回・待機 `[2, 2] x 3`。期待値の変化は
    U3 の設計（3 回まで送る）の帰結で、「採点 1 回につき報告の試みは 1 つ」（NFR-U2-P4）
    という意図は変えていない。
    """
    fake = _install(session, monkeypatch, _Urlopen(raises=RuntimeError("送信は壊れている")))
    task_id = session.tasks.ORDER[0]

    results = [session._grade(task_id) for _ in range(3)]
    _join_report_threads()

    for result in results:
        assert result["type"] == "grade_result"
        assert result["task"] == task_id
        assert "passed" in result and "feedback" in result
    assert len(fake.calls) == 9
    assert no_sleep == [2, 2, 2, 2, 2, 2]
    # 3 本とも上限で諦め、未記録の通知を 1 件ずつ入れる。
    assert _drain_notices(session) == [{"type": "record_failed", "task": task_id}] * 3
    # 採点そのものの記録は進む（送信の成否と独立）。
    assert session.PROGRESS["tasks"][task_id]["attempts"] == 3


def test_unknown_task_does_not_report(session, monkeypatch):
    """未知の課題で早期 return する経路では送らない（採点が行われていないため）。"""
    fake = _install(session, monkeypatch, _Urlopen(status=200))

    result = session._grade("Q9999")

    assert result["passed"] is False
    assert fake.calls == []


def test_report_carries_the_count_after_this_grading(session, monkeypatch, clean_notices):
    """送る試行回数とヒント使用は、この採点を反映した後の値（BR1.2）。

    U3 の後は送信が別の流れで、2 本が同時に走りうるので並びは問わず、集合で確かめる。
    """
    fake = _install(session, monkeypatch, _Urlopen(status=200))
    task_id = session.tasks.ORDER[0]
    session._record_hint(task_id)

    session._grade(task_id)
    session._grade(task_id)
    _join_report_threads()

    bodies = [json.loads(req.data.decode("utf-8")) for req, _ in fake.calls]
    assert len(bodies) == 2
    assert {b["attempts"] for b in bodies} == {1, 2}
    assert all(b["hintsUsed"] is True for b in bodies)
