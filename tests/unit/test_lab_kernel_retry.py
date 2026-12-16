"""採点結果の報告のやり直しと、持ち直せなかったときの通知(U3)の単体テスト。

部品は 2 つ。

- kernel(`src/lab-app/lab_kernel.py`): やり直しの流れ・成功と諦めの後処理・
  `ws_exec` の流し出し。#1〜#11
- SPA(`src/orchestrator/index.html`): 通知の要素とハンドラ。この repo には JavaScript の
  テストランナーが無いので、テキストとして読んで崩れやすい約束だけを静的に確かめる。
  **目視の受け入れ条件(AC1.7.3〜AC1.7.10)を満たしたとは数えない**(OQ-US1)。#12〜#15

送信は `_report_progress_once` そのものを差し替えるので、**実ネットワークには出ない**。
待機は `lab_kernel.time.sleep` を差し替えるので、**実時間は待たない**(AC1.5.2)。
スレッドは本物を使う - 採点から切り離されていることを確かめるため。

同時に走る 2 本の流れの割り込み(NFR-U3-D1)は、結末が数ミリ秒以内に重なる必要があり
テストで確実に再現できない。再現を狙ったテストは書かず、#2 と #5 で後処理を 1 つずつ
確かめる(ロックの中で集合と送出待ちを一緒に変えていることはコードの読みで確かめる)。
"""

from __future__ import annotations

import copy
import html.parser
import json
import queue
import re
import threading
import time
from pathlib import Path

import pytest

# ダミーの固定値。実在のラボコードも制御プレーンの所在も書かない
# (`project.md` の Forbidden)。`.invalid` は実在しないことが保証される TLD。
_LAB_ID = "lab-aaa"
_CONTROL_PLANE_URL = "https://control-plane.test.invalid"
_KERNEL_CODE = "test-kernel-code"

_INDEX_HTML = (
    Path(__file__).resolve().parents[2] / "src" / "orchestrator" / "index.html"
)


# --- 共通の足場 --------------------------------------------------------------
def _join_report_threads() -> None:
    """名前が `report-progress-` で始まる流れの終わりを待つ。

    本番コードにテスト用の口を足さずに、スレッドの名前で拾う。`join` の後も生きて
    いれば、流れが残らず終わるという約束(BR2.6・NFR2.2)が破れている。
    """
    for t in threading.enumerate():
        if t.name.startswith("report-progress-"):
            t.join(timeout=1)
            assert not t.is_alive(), f"報告の流れが終わらない: {t.name}"


def _drain(lab_kernel) -> list[dict]:
    """送出待ちの中身を入れた順に取り出す。"""
    out = []
    while True:
        try:
            out.append(lab_kernel.PENDING_NOTICES.get_nowait())
        except queue.Empty:
            return out


def _outcome(lab_kernel, *, ok=False, status=None, retryable=False):
    return lab_kernel.ReportOutcome(ok=ok, status=status, retryable=retryable)


class _Sender:
    """差し替える `_report_progress_once`。用意した結末を順に返し、引数を控える。

    結末に例外のインスタンスを置くと、その回は投げる。結末を使い切ったら最後の
    結末を返し続ける。
    """

    def __init__(self, outcomes, *, on_call=None):
        self._outcomes = list(outcomes)
        self._on_call = on_call
        self.calls: list[tuple] = []
        self._lock = threading.Lock()

    def __call__(self, task_id, passed, attempts, hints_used):
        with self._lock:
            self.calls.append((task_id, passed, attempts, hints_used))
            n = len(self.calls)
        if self._on_call is not None:
            self._on_call(n)
        outcome = self._outcomes[min(n, len(self._outcomes)) - 1]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


@pytest.fixture
def clean_notices(lab_kernel):
    """未記録の集合と送出待ちを、テストの前後で空にする。

    `lab_kernel` は session scope なので、空にしないと前のテストの結果が混ざる。
    後片付けの前に流れの終わりを待つのは、差し替えを戻した後に流れが本物の送信や
    待機を呼ばないようにするため。
    """
    lab_kernel.UNRECORDED_TASKS.clear()
    _drain(lab_kernel)
    yield lab_kernel
    _join_report_threads()
    lab_kernel.UNRECORDED_TASKS.clear()
    _drain(lab_kernel)


@pytest.fixture
def session(clean_notices, monkeypatch):
    """初期化済みの状態を置く。グローバルなので終わったら元へ戻す。"""
    lab_kernel = clean_notices
    monkeypatch.setitem(lab_kernel.LAB_SESSION, "controlPlaneUrl", _CONTROL_PLANE_URL)
    monkeypatch.setitem(lab_kernel.LAB_SESSION, "kernelCode", _KERNEL_CODE)
    monkeypatch.setitem(lab_kernel.PROGRESS, "labId", _LAB_ID)
    # 採点を走らせるテストが試行回数を書き換えるので、丸ごと複製に差し替える。
    monkeypatch.setitem(
        lab_kernel.PROGRESS, "tasks", copy.deepcopy(lab_kernel.PROGRESS["tasks"])
    )
    return lab_kernel


@pytest.fixture
def slept(session, monkeypatch):
    """`time.sleep` を差し替え、要求された秒数を控える。実時間は待たない。"""
    calls: list[float] = []
    monkeypatch.setattr(session.time, "sleep", lambda seconds: calls.append(seconds))
    return calls


def _install_sender(lab_kernel, monkeypatch, sender):
    monkeypatch.setattr(lab_kernel, "_report_progress_once", sender)
    return sender


def _first_task(lab_kernel) -> str:
    # 実在する課題。未知の課題では流れが立たない。
    return lab_kernel.tasks.ORDER[0]


# --- やり直しの流れ ----------------------------------------------------------
def test_success_on_first_send_is_silent(session, monkeypatch, slept):
    """#1 1 回目で成功すれば 1 回だけ送り、待たず、何も送らない(BR3.4・AC1.7.2・AC1.5.3)。"""
    sender = _install_sender(
        session, monkeypatch, _Sender([_outcome(session, ok=True, status=200)])
    )

    session._grade(_first_task(session))
    _join_report_threads()

    assert len(sender.calls) == 1
    assert slept == []
    assert _drain(session) == []
    assert session.UNRECORDED_TASKS == set()


def test_gives_up_after_three_retryable_failures(session, monkeypatch, slept):
    """#2 5xx・到達不能が続くと 3 回で打ち切る。待機は (2, 2)(BR2.1・BR2.2・BR3.1・BR3.3)。"""
    task_id = _first_task(session)
    sender = _install_sender(
        session,
        monkeypatch,
        _Sender(
            [
                _outcome(session, status=503, retryable=True),
                _outcome(session, status=None, retryable=True),
                _outcome(session, status=502, retryable=True),
            ]
        ),
    )

    session._grade(task_id)
    _join_report_threads()

    assert len(sender.calls) == 3
    # 3 回目の後は待たない。
    assert slept == [2, 2]
    assert _drain(session) == [{"type": "record_failed", "task": task_id}]
    assert session.UNRECORDED_TASKS == {task_id}


def test_recovers_on_second_send_without_notice(session, monkeypatch, slept):
    """#3 2 回目で持ち直せば、集合が空なら何も送らない(BR2.2・BR5.5)。

    やり直しの最中を画面に出さない約束の kernel 側の振る舞い。
    """
    sender = _install_sender(
        session,
        monkeypatch,
        _Sender(
            [
                _outcome(session, status=503, retryable=True),
                _outcome(session, ok=True, status=200),
            ]
        ),
    )

    session._grade(_first_task(session))
    _join_report_threads()

    assert len(sender.calls) == 2
    assert slept == [2]
    assert _drain(session) == []
    assert session.UNRECORDED_TASKS == set()


def test_non_retryable_failure_gives_up_at_once(session, monkeypatch, slept):
    """#4 `retryable=False`(4xx)は 1 回で諦め、待たない(BR2.4・AC1.5.5・NFR-U3-R1)。"""
    task_id = _first_task(session)
    sender = _install_sender(
        session, monkeypatch, _Sender([_outcome(session, status=403, retryable=False)])
    )

    session._grade(task_id)
    _join_report_threads()

    assert len(sender.calls) == 1
    assert slept == []
    assert _drain(session) == [{"type": "record_failed", "task": task_id}]
    assert session.UNRECORDED_TASKS == {task_id}


def test_success_after_unrecorded_sends_recovered(session, monkeypatch, slept):
    """#5 集合が空でない状態で成功すると集合を空にし、持ち直しを 1 件送る(BR3.2・BR3.4・AC1.7.7)。"""
    session.UNRECORDED_TASKS.update({"Q2", "Q4"})
    _install_sender(
        session, monkeypatch, _Sender([_outcome(session, ok=True, status=200)])
    )

    session._grade(_first_task(session))
    _join_report_threads()

    assert session.UNRECORDED_TASKS == set()
    assert _drain(session) == [{"type": "record_recovered"}]
    assert slept == []


def test_notice_messages_have_exact_shape_and_no_secret(session, monkeypatch, slept):
    """#6 メッセージの形がちょうど 2 項目／1 項目で、秘匿値を含まない(BR3.5・NFR-U3-S1〜S3)。"""
    task_id = _first_task(session)
    _install_sender(
        session, monkeypatch, _Sender([_outcome(session, status=401, retryable=False)])
    )
    session._grade(task_id)
    _join_report_threads()
    _install_sender(
        session, monkeypatch, _Sender([_outcome(session, ok=True, status=200)])
    )
    session._grade(task_id)
    _join_report_threads()

    failed, recovered = _drain(session)

    assert set(failed) == {"type", "task"}
    assert failed == {"type": "record_failed", "task": task_id}
    assert set(recovered) == {"type"}
    assert recovered == {"type": "record_recovered"}
    rendered = json.dumps([failed, recovered])
    for secret in (_LAB_ID, _CONTROL_PLANE_URL, _KERNEL_CODE, "labId"):
        assert secret not in rendered


def test_grading_returns_while_report_blocks(session, monkeypatch, slept):
    """#7 送信が 5 秒ブロックしても採点は 1 秒以内に返り、流れも残らず終わる。

    BR1.1・BR1.2・BR2.6・NFR1.1・NFR-U3-P1・AC1.6.2・AC1.5.4。ブロックは Event で作り、
    測り終えたら解く。解かなくても 5 秒で抜けるので、テストが止まり続けることはない。
    """
    release = threading.Event()

    def blocking_send(task_id, passed, attempts, hints_used):
        release.wait(timeout=5)
        return _outcome(session, ok=True, status=200)

    monkeypatch.setattr(session, "_report_progress_once", blocking_send)

    started = time.monotonic()
    result = session._grade(_first_task(session))
    elapsed = time.monotonic() - started

    assert result["type"] == "grade_result"
    assert elapsed < 1.0
    release.set()
    _join_report_threads()


def test_values_are_fixed_at_grading_time(session, monkeypatch, slept):
    """#8 流れの途中で `PROGRESS` を書き換えても、送る値は採点時点のまま(BR2.5・NFR-U3-R3)。"""
    task_id = _first_task(session)

    def rewrite_progress(n):
        if n == 1:
            session.PROGRESS["tasks"][task_id]["attempts"] = 99
            session.PROGRESS["tasks"][task_id]["hints_used"] = True

    sender = _install_sender(
        session,
        monkeypatch,
        _Sender(
            [
                _outcome(session, status=503, retryable=True),
                _outcome(session, ok=True, status=200),
            ],
            on_call=rewrite_progress,
        ),
    )

    session._grade(task_id)
    _join_report_threads()

    assert len(sender.calls) == 2
    assert sender.calls[0] == sender.calls[1]
    assert sender.calls[1][2] == 1
    assert sender.calls[1][3] is False


@pytest.mark.parametrize("where", ["send", "sleep"])
def test_unexpected_exception_still_notifies(session, monkeypatch, where):
    """#9 想定外の例外でも採点は返り、成功前なら `record_failed` が入る(NFR-U3-R5・NFR-U3-D3)。"""
    task_id = _first_task(session)
    if where == "send":
        _install_sender(session, monkeypatch, _Sender([RuntimeError("想定外")]))
    else:
        _install_sender(
            session, monkeypatch, _Sender([_outcome(session, status=503, retryable=True)])
        )

        def broken_sleep(seconds):
            raise RuntimeError("待機が壊れている")

        monkeypatch.setattr(session.time, "sleep", broken_sleep)

    result = session._grade(task_id)
    _join_report_threads()

    assert result["type"] == "grade_result"
    assert result["task"] == task_id
    notices = _drain(session)
    assert notices == [{"type": "record_failed", "task": task_id}]
    # 例外の文字列は送出待ちに入れない。
    assert "想定外" not in json.dumps(notices, ensure_ascii=False)
    assert session.UNRECORDED_TASKS == {task_id}


@pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")
@pytest.mark.parametrize("broken", ["after_success", "given_up_itself"])
def test_postprocess_failure_is_swallowed_once(session, monkeypatch, slept, broken):
    """#9 の続き。後処理を 2 度試みず、流れの例外を外へ漏らさない(NFR-U3-D3)。

    - after_success: 成功を確かめた後の例外は握るだけ。`record_failed` を入れない
    - given_up_itself: 送信が想定外の例外を投げ、受け止めた側で試みた諦めの後処理も
      失敗する。それも握って終える(2 段目は試みない)
    スレッドから例外が漏れると pytest が警告を出すので、それを失敗として扱う。
    """
    task_id = _first_task(session)
    calls: list[str] = []

    def broken_postprocess(*args):
        calls.append(broken)
        raise RuntimeError("後処理が壊れている")

    if broken == "after_success":
        _install_sender(
            session, monkeypatch, _Sender([_outcome(session, ok=True, status=200)])
        )
        monkeypatch.setattr(session, "_on_report_succeeded", broken_postprocess)
    else:
        _install_sender(session, monkeypatch, _Sender([RuntimeError("想定外")]))
        monkeypatch.setattr(session, "_on_report_given_up", broken_postprocess)

    result = session._grade(task_id)
    _join_report_threads()

    assert result["type"] == "grade_result"
    assert calls == [broken]
    assert _drain(session) == []


def test_unknown_task_starts_no_report(session, monkeypatch, slept):
    """未知の課題で早期に返る経路では流れを立てない(採点が行われていないため)。"""
    sender = _install_sender(
        session, monkeypatch, _Sender([_outcome(session, ok=True, status=200)])
    )

    session._grade("Q9999")
    _join_report_threads()

    assert sender.calls == []
    assert _drain(session) == []


# --- 流し出し(ws_exec) ------------------------------------------------------
class _FakeServer:
    """`simple_websocket.Server` の代替。用意したメッセージを順に返し、送信を控える。"""

    instances: list["_FakeServer"] = []

    def __init__(self, messages):
        self._messages = list(messages)
        self.sent: list[str] = []

    def receive(self):
        if not self._messages:
            return None  # 受信のループを抜けさせる
        return self._messages.pop(0)

    def send(self, data):
        self.sent.append(data)


def _install_fake_server(lab_kernel, monkeypatch, messages) -> _FakeServer:
    fake = _FakeServer(messages)

    def factory(environ, subprotocols=None, ping_interval=None):
        return fake

    monkeypatch.setattr(lab_kernel.simple_websocket, "Server", factory)
    return fake


def test_ws_exec_drains_notices_after_response(session, monkeypatch):
    """#10 応答の**後**に、送出待ちを入れた順に全部送る(BR4.2・NFR-U3-P3・AC1.7.1)。"""
    session.PENDING_NOTICES.put({"type": "record_failed", "task": "Q2"})
    session.PENDING_NOTICES.put({"type": "record_recovered"})
    fake = _install_fake_server(session, monkeypatch, [json.dumps({"type": "progress"})])

    with session.app.test_request_context("/ws/exec"):
        session.ws_exec()

    sent = [json.loads(s) for s in fake.sent]
    assert [m["type"] for m in sent] == ["progress", "record_failed", "record_recovered"]
    assert sent[1] == {"type": "record_failed", "task": "Q2"}
    assert _drain(session) == []


def test_ws_exec_sends_only_response_when_queue_empty(session, monkeypatch):
    """#11 送出待ちが空なら応答だけを送る(BR4.2)。"""
    fake = _install_fake_server(session, monkeypatch, [json.dumps({"type": "progress"})])

    with session.app.test_request_context("/ws/exec"):
        session.ws_exec()

    assert [json.loads(s)["type"] for s in fake.sent] == ["progress"]


# --- SPA の静的確認 ------------------------------------------------------------
# JavaScript は実行しない。目視の受け入れ条件を満たしたとは数えない(OQ-US1)。
_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
     "source", "track", "wbr", "path"}
)


class _NoticeFinder(html.parser.HTMLParser):
    """`#unrecorded-notice` の属性と、その祖先の id を拾う。"""

    def __init__(self):
        super().__init__()
        self._stack: list[tuple[str, str | None]] = []
        self.attrs: dict[str, str | None] | None = None
        self.ancestor_ids: list[str] = []

    def handle_starttag(self, tag, attrs):
        attr_map = dict(attrs)
        if attr_map.get("id") == "unrecorded-notice" and self.attrs is None:
            self.attrs = attr_map
            self.ancestor_ids = [i for _, i in self._stack if i]
        if tag not in _VOID_TAGS:
            self._stack.append((tag, attr_map.get("id")))

    def handle_startendtag(self, tag, attrs):
        # <path ... /> のような自己終了タグはスタックに積まない。
        pass

    def handle_endtag(self, tag):
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                del self._stack[i:]
                return


@pytest.fixture(scope="module")
def index_html() -> str:
    return _INDEX_HTML.read_text(encoding="utf-8")


def _branch(source: str, msg_type: str) -> str:
    """`onWsMessage` の `msg.type === "<msg_type>"` の分岐の中身を切り出す。"""
    m = re.search(
        r'msg\.type === "' + re.escape(msg_type) + r'"\)\s*\{(.*?)\n\s*\}(?: else|\n)',
        source,
        re.S,
    )
    assert m, f"{msg_type} の分岐が見つからない"
    return m.group(1)


def _function_body(source: str, name: str) -> str:
    m = re.search(r"function " + re.escape(name) + r"\(\)\s*\{(.*?)\n\}", source, re.S)
    assert m, f"{name} が見つからない"
    return m.group(1)


def test_spa_notice_element_is_status_inside_trainee_view(index_html):
    """#12 通知の要素が role=status・hidden・data-testid を持ち、受講者の画面の中にある。

    BR5.6・NFR-U3-S4・AC1.7.9。
    """
    finder = _NoticeFinder()
    finder.feed(index_html)

    assert finder.attrs is not None, "#unrecorded-notice が無い"
    assert finder.attrs.get("role") == "status"
    assert "hidden" in finder.attrs
    assert finder.attrs.get("data-testid") == "unrecorded-notice"
    assert "notice" in (finder.attrs.get("class") or "").split()
    assert "trainee-view" in finder.ancestor_ids
    assert "instructor-view" not in finder.ancestor_ids


def test_spa_handles_both_notice_messages(index_html):
    """#13 `record_failed` と `record_recovered` の両方の分岐がある(AC1.7.1・AC1.7.7)。"""
    failed = _branch(index_html, "record_failed")
    recovered = _branch(index_html, "record_recovered")

    assert "unrecordedTasks.add(msg.task)" in failed
    assert "unrecordedTasks.clear()" in recovered


def test_spa_notice_handlers_do_not_interrupt(index_html):
    """#14 通知のハンドラの中に `alert(` が無く、フォーカスも動かさない(BR5.2・AC1.7.10)。

    講師側の既存の `alert()` は対象外なので、ファイル全体ではなく通知の分岐と描き直しの
    関数だけを見る。値は textContent で入れ、innerHTML を使わない。
    """
    scope = "\n".join(
        [
            _branch(index_html, "record_failed"),
            _branch(index_html, "record_recovered"),
            _function_body(index_html, "renderUnrecordedNotice"),
        ]
    )

    assert "alert(" not in scope
    assert ".focus(" not in scope
    assert "innerHTML" not in scope
    assert ".disabled" not in scope


def test_spa_notice_text_does_not_use_amber(index_html):
    """#15 `.notice` 系の CSS が文字色に `--md-amber` を使っていない(BR5.7・AC1.7.9)。

    light の `--md-amber` は `--md-amber-bg` に対して 3.86:1 で、通常サイズの文字に
    必要な 4.5:1 に届かない。縦罫とアイコンの塗り(非テキスト)は対象外。
    """
    rules = re.findall(r"(\.notice[\w\-\s.,]*)\{([^}]*)\}", index_html)
    assert rules, ".notice 系の CSS が無い"
    for selector, body in rules:
        assert not re.search(r"(?<![\w-])color\s*:\s*var\(--md-amber\)", body), selector
        assert "position" not in body, selector
    amber = dict((s.strip(), b) for s, b in rules)[".notice--amber"]
    assert re.search(r"(?<![\w-])color\s*:\s*var\(--md-text\)", amber)
