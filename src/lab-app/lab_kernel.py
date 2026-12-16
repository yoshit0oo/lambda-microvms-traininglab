"""研修ラボ 教材アプリ本体(MicroVM内で動く再開可能Pythonカーネル)。

ブラウザ⇄カーネルの単一 WebSocket(/ws/exec)で exec/grade/hint/solution/progress
の各メッセージ型を扱う。進捗(タスク状態・試行回数・ヒント使用)はプロセスメモリで
完結し、Firecracker のスナップショットがメモリごと凍結・復元するため suspend/resume
を跨いでそのまま保たれる。

WebSocket 認証: ブラウザは Sec-WebSocket-Protocol に ["lambda-microvms",
"lambda-microvms.authentication.<TOKEN>", "lambda-microvms.port.8080"] を提示する。
AWS proxy 層が authentication.<TOKEN> を消費して認証済みリクエストだけを通すので、
この Flask 側では追加の認証検証を行わない。サーバは "lambda-microvms" を echo する
(RFC 6455 §4.1)。

制御プレーンとの接続: POST /admin/init が labId・制御プレーンの所在・MicroVM 用の
配布コードの 3 つを注入する。値は保持するだけで、応答にもログにも WebSocket にも
出さない。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import queue
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from flask import Flask, jsonify, request

import simple_websocket

import tasks

app = Flask(__name__)

PORT = int(os.environ.get("PORT", "8080"))
DATA_DIR = os.environ.get("DATA_DIR", "/app/data")
# MicroVMは /tmp が書き込み可能。matplotlibのグラフ保存等の出力先はここに寄せる。
OUTPUT_DIR = os.environ.get("OUTPUT_DIR", "/tmp/lab-output")

os.makedirs(OUTPUT_DIR, exist_ok=True)

with open(os.path.join(DATA_DIR, "reference_answers.json"), encoding="utf-8") as f:
    REFERENCE = json.load(f)

# --- グローバル状態(MicroVMのスナップショットが凍結する対象) ---------------
# 受講者がexecした変数の入れ物。pandas等はあらかじめimportしてSESSION_GLOBALSに
# 投入しておく(受講者が `import pandas as pd` を省いてもNameErrorにならない)。
SESSION_GLOBALS: dict = {}
SESSION_GLOBALS["DATA_DIR"] = DATA_DIR
SESSION_GLOBALS["OUTPUT_DIR"] = OUTPUT_DIR

# pandas/matplotlibはARM64+slim環境でimportに時間がかかり、`--hooks`のreadyフック
# (1分タイムアウト)に間に合わずimage buildが失敗する。Flask本体は即起動して/readyを
# 返せる状態にし、重いライブラリ群はバックグラウンドスレッドで遅延ロードする。
_libs_ready = threading.Event()


def _load_heavy_libs() -> None:
    import matplotlib as _mpl

    _mpl.use("Agg")
    import matplotlib.pyplot as _plt
    import pandas as _pd

    SESSION_GLOBALS["pd"] = _pd
    SESSION_GLOBALS["matplotlib"] = _mpl
    SESSION_GLOBALS["plt"] = _plt
    _libs_ready.set()


threading.Thread(target=_load_heavy_libs, name="load-heavy-libs", daemon=True).start()

# 制御プレーンへ報告するための所在と資格情報(orchestrator が /admin/init で注入する)。
# 2 つは常に同時に入る。片方だけ入った状態を作らない(EC-LabSession-1)。
# どちらの値も応答・ログ・WebSocket メッセージには出さない(EC-LabSession-2)。
LAB_SESSION: dict = {
    "controlPlaneUrl": None,
    "kernelCode": None,
}

# /admin/init が受け付ける body の項目。これ以外が混ざっていたら 400 で拒む(BR1.6)。
# 黙って無視すると、制御プレーンとイメージの版のずれが失敗として観測できなくなる。
_ADMIN_INIT_FIELDS = frozenset({"labId", "controlPlaneUrl", "kernelCode"})

# 台帳のローカル影(進捗・試行・ヒント使用)。suspend→resume を跨いで凍結される。
PROGRESS = {
    "labId": None,  # /admin/init で確定させる
    "tasks": {
        task_id: {
            "status": "unlocked" if i == 0 else "locked",
            "attempts": 0,
            "hints_used": False,
        }
        for i, task_id in enumerate(tasks.ORDER)
    },
}

# 1 回の送信の通信の上限。urlopen が受け取るのは 1 つの値で、接続と以降の各 recv に
# **それぞれ** 適用される。応答は {"ok": true} だけなので recv は通常 1 回で、
# 1 回の送信の最悪はおおむね 1 + 1 = 2 秒になる(NFR-U2-P1)。requests のように
# (接続, 読み取り) の 2 値を渡す形は標準ライブラリに無い。
REPORT_TIMEOUT_SECONDS = 1

# 報告のやり直し(U3)。初回を含めて最大 3 回送り、やり直しの前に 2 秒待つ。待機の並びは
# (2, 2) で、3 回目の後は待たない(BR2.1・BR2.2・NFR2.1)。
# どちらも**暫定値**で、実測していない(requirements.md の Assumptions)。実機で直すときに
# 1 か所で済むよう、モジュール定数に置く。
REPORT_MAX_SENDS = 3
REPORT_RETRY_INTERVAL_SECONDS = 2

# 報告を持ち直せなかった課題の集合と、ブラウザへ送るのを待っている通知(契約 C7)。
# LAB_SESSION の辞書には入れない - あちらは /admin/init が注入する資格情報の置き場で、
# 通知の状態を同居させると「資格情報を含む辞書を丸ごと出力に回す」筋道が増える。
#
# 同居の規律(NFR-U3-D1): 集合と送出待ちに**書く**のは下の 2 つの後処理
# (_on_report_succeeded / _on_report_given_up)だけで、どちらも _NOTICE_LOCK の中で
# 「集合を変える」と「送出待ちに入れる」をひとまとまりに行う。ロックを外すと、
# 流れ A が集合に入れた直後に流れ B が集合を空にし、その後に A の record_failed が
# 届く並びが起き、通知がラボの終わりまで消えなくなる。
# 送出待ちから**取り出す**のは ws_exec の受信の流れ 1 つだけなのでロックを取らない
# (BR4.1)。送出待ちは上限なし - 採点の数(課題 5 問 x 受講者の操作)を超えて溜まらない。
UNRECORDED_TASKS: set[str] = set()
PENDING_NOTICES: queue.Queue = queue.Queue()
_NOTICE_LOCK = threading.Lock()


@dataclass(frozen=True)
class ReportOutcome:
    """「1 回送った」結果(契約 C5)。

    フィールド名で読める形にしてあるのは、キー名の文字列で読む dict を避けるため。
    資格情報も宛先もここには載せない(BR1.6) - 載せると、返り値を記録へ回した時点で
    秘匿値が出力に乗る筋道ができる。

    `retryable` を読むのは U3 で、この単位は値を返すところまで(BR1.7)。
    """

    ok: bool  # 2xx を受け取れたか
    status: int | None  # 受け取った HTTP の状態。到達できなかったときは None
    retryable: bool  # 5xx と到達不能で True、4xx で False(BR1.4)


def _run(code: str) -> dict:
    # 初回exec時にpandas/matplotlibのロード完了を待つ(/readyは即200を返すため
    # この待機はimage buildには影響しない)。
    _libs_ready.wait()

    stdout = io.StringIO()
    error = None
    try:
        with contextlib.redirect_stdout(stdout):
            exec(code, SESSION_GLOBALS)
    except Exception as exc:  # ノートブック型なので利用者コードの例外で落とさない
        error = f"{type(exc).__name__}: {exc}"
    variables = sorted(k for k in SESSION_GLOBALS if not k.startswith("__"))
    result = {"type": "exec_result", "stdout": stdout.getvalue(), "error": error, "variables": variables}
    image = _capture_figure()
    if image:
        result["image"] = image
    return result


def _capture_figure():
    import base64

    plt = SESSION_GLOBALS.get("plt")
    if plt is None or not plt.get_fignums():
        return None
    buf = io.BytesIO()
    plt.savefig(buf, format="png")
    plt.close("all")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _grade(task_id: str) -> dict:
    task = tasks.TASKS.get(task_id)
    if task is None:
        return {"type": "grade_result", "task": task_id, "passed": False, "feedback": f"unknown task: {task_id}"}
    try:
        passed, feedback = task["verify"](SESSION_GLOBALS, REFERENCE)
    except Exception as exc:  # 採点コード自体の例外も「不合格+理由」として返す
        passed, feedback = False, f"採点中に例外が発生しました: {type(exc).__name__}: {exc}"
    _record_attempt(task_id, passed)
    # 採点 1 回につき報告の流れを 1 本立てる(U2 の BR1.1・NFR-U2-P4 と U3 の BR2.7)。
    # 合格・不合格のどちらでも送る - 落ちた試行を送らないと、台帳の試行回数が実際より
    # 少なくなる。
    #
    # 報告は**別の流れ**で行い、ここでは立てるだけで join しない(U3 の BR1.1・BR1.2)。
    # 同期で送ると、制御プレーンが落ちている間は採点の応答がやり直しの分(最大 6 秒)
    # 待たされる。やり直しも、持ち直せなかったときの受講者への通知も流れの側が担い、
    # 流れの結果は採点の応答に使わない。したがって送信が失敗しても応答は変わらない。
    #
    # 渡すのはこの採点を反映した後の値の**コピー** 4 つで、PROGRESS への参照は渡さない
    # (BR2.5・NFR-U3-R3)。やり直しの途中で同じ課題がもう一度採点されても、この流れが
    # 送る値は今回の採点時点のまま。
    # 未知の課題で早期 return する経路には立てない(採点が行われていないため)。
    prog = PROGRESS["tasks"].get(task_id) or {}
    threading.Thread(
        target=_report_progress_with_retry,
        args=(
            task_id,
            bool(passed),
            int(prog.get("attempts", 1)),
            bool(prog.get("hints_used", False)),
        ),
        # テストは名前の接頭辞で流れを拾って終わりを待つ。本番コードにテスト用の口を
        # 足さずに済ませるための名前で、変えるとテストが流れを見失う。
        name=f"report-progress-{task_id}",
        # MicroVM の終了をこの流れが引き止めない(_load_heavy_libs と同じ扱い・NFR2.2)。
        daemon=True,
    ).start()
    return {
        "type": "grade_result",
        "task": task_id,
        "passed": passed,
        "feedback": feedback,
        "progress": PROGRESS["tasks"],
    }


def _record_attempt(task_id: str, passed: bool) -> None:
    prog = PROGRESS["tasks"].setdefault(
        task_id, {"status": "unlocked", "attempts": 0, "hints_used": False}
    )
    prog["attempts"] += 1
    if passed:
        prog["status"] = "passed"
        idx = tasks.ORDER.index(task_id)
        if idx + 1 < len(tasks.ORDER):
            next_id = tasks.ORDER[idx + 1]
            next_prog = PROGRESS["tasks"].setdefault(
                next_id, {"status": "locked", "attempts": 0, "hints_used": False}
            )
            if next_prog["status"] == "locked":
                next_prog["status"] = "unlocked"
    elif prog["status"] == "locked":
        prog["status"] = "unlocked"


def _report_progress_once(
    task_id: str, passed: bool, attempts: int, hints_used: bool
) -> ReportOutcome:
    """採点 1 回の結果を制御プレーンへ 1 回送る(契約 C5・BR1.2〜BR1.6)。

    **例外を外へ出さない。** 到達不能・タイムアウト・4xx・5xx はすべて返り値で表す
    (BR1.3)。記録の仕組みの不調で採点が止まることを防ぐための形で、呼び手は
    この関数が投げないことを前提にしてよい。

    **待機しない。** リトライの間隔は呼び手(U3)の責務なので、ここに time.sleep も
    再送も置かない。注入点も作らない(BR1.5)。置くと、待機を注入した関数越しに行う
    形(AC1.5.2)を U3 が作れなくなる。

    所在と資格情報は引数で受け取らず、/admin/init で保持した値をモジュール内から
    読む(BR1.6)。値は返り値にもログにも出さない。urllib の例外には URL が含まれうる
    ので、**例外オブジェクトをそのまま返り値にも記録にも渡さない** - 拾うのは状態の
    分類だけである。
    """
    control_plane_url = LAB_SESSION["controlPlaneUrl"]
    kernel_code = LAB_SESSION["kernelCode"]
    lab_id = PROGRESS["labId"]
    if not control_plane_url or not kernel_code or not lab_id:
        # 所在・資格情報・labId のどれかが無ければ送信を組み立てない。待っても
        # 揃わないので retryable=False(初期化が済んでいない状態は再送では直らない)。
        return ReportOutcome(ok=False, status=None, retryable=False)

    try:
        base = control_plane_url.rstrip("/")
        # labId はそのまま path に埋めるので、区切りとして解釈されうる文字を落とす。
        url = f"{base}/labs/{urllib.parse.quote(str(lab_id), safe='')}/progress"
        # body はちょうど 4 項目(BR1.2)。受け口は 4 項目以外を 400 で拒む(BR2.1)。
        # kernel 内部の属性名は hints_used だが、線上では camelCase に揃える。
        body = json.dumps(
            {
                "taskId": task_id,
                "passed": bool(passed),
                "attempts": int(attempts),
                "hintsUsed": bool(hints_used),
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                # 資格情報はヘッダだけに載せる。body にも URL にも入れない(契約 C2)。
                "X-Lab-Code": kernel_code,
            },
        )
        with urllib.request.urlopen(req, timeout=REPORT_TIMEOUT_SECONDS) as resp:
            status = int(resp.status)
        # 3xx はここには通常届かない(urlopen は既定でリダイレクトを追うので、追えた
        # 場合は追った先の状態が返り、追えない 3xx は HTTPError になる)。それでも
        # 届いた場合は ok=False・retryable=False となり、再送では直らない失敗として
        # 扱う - 宛先の付け替えは再送ではなく設定の修正で直す事柄である。
        return ReportOutcome(
            ok=200 <= status < 300, status=status, retryable=status >= 500
        )
    except urllib.error.HTTPError as exc:
        # HTTPError は URLError の子なので、必ずこの順で捕まえる。順序を逆にすると
        # 4xx と 5xx の区別が付かなくなる(既存 src/orchestrator/index.py の
        # _init_kernel_channel と同じ順序。ただし同じ関数を流用するのではない)。
        status = int(exc.code)
        return ReportOutcome(ok=False, status=status, retryable=status >= 500)
    except (urllib.error.URLError, OSError):
        # 到達できなかった(接続不能・タイムアウト・名前が引けない)。状態を持たない。
        return ReportOutcome(ok=False, status=None, retryable=True)
    except Exception:
        # 上の 3 つに収まらない失敗も返り値に畳む(NFR-U2-R1)。採点を止めないことを
        # 優先する。原因が残らないのはこの単位の限界で、出力を足すのは U4。
        return ReportOutcome(ok=False, status=None, retryable=True)


def _on_report_succeeded() -> None:
    """成功の後処理(BR3.2・BR3.4・NFR-U3-R4)。

    未記録の集合が空でなければ空にし、持ち直したことを 1 件送出待ちに入れる。
    空なら何もしない - 成功のたびにメッセージを流すと、通知が出ていない SPA に
    意味の無い処理が走る(1 回目で成功するのが大半なので、ここは黙るのが既定)。

    ロックの中では通信も待機も WebSocket への書き込みもしない。持つ時間を
    マイクロ秒に留め、採点の応答と他の操作に効かせないため(NFR-U3-D1)。
    """
    with _NOTICE_LOCK:
        if UNRECORDED_TASKS:
            UNRECORDED_TASKS.clear()
            # 項目はちょうど 1 つ(契約 C7・additionalProperties: false)。辞書リテラルで
            # 組むのは、後から項目を足す口を作らないため。
            PENDING_NOTICES.put({"type": "record_recovered"})


def _on_report_given_up(task_id: str) -> None:
    """諦めの後処理(BR3.1・BR3.3)。上限に達したときと 4xx のときの両方で使う。

    課題を未記録の集合に入れ、記録できなかったことを 1 件送出待ちに入れる。集合なので
    同じ課題を 2 回落としても要素は 1 つ - 件数は SPA 側の集合の大きさから出す。

    メッセージに載せるのは種別と課題の識別子だけ(BR3.5・NFR-U3-S1〜S3)。labId・
    配布コード・制御プレーンの所在・ReportOutcome・例外の文字列は載せない。
    """
    with _NOTICE_LOCK:
        UNRECORDED_TASKS.add(task_id)
        # 項目はちょうど 2 つ(契約 C7・additionalProperties: false)。
        PENDING_NOTICES.put({"type": "record_failed", "task": task_id})


def _report_progress_with_retry(
    task_id: str, passed: bool, attempts: int, hints_used: bool
) -> None:
    """採点 1 回の結果を、一時的な不通なら持ち直しながら送る(U3 のやり直しの流れ)。

    _grade が別スレッドとして立てる。4 つの値は引数で受け取ったものだけを使い、
    PROGRESS を読み直さない(BR2.5・NFR-U3-R3)。

    終わり方は 3 つで、副作用は 2 種類に畳む:
      - 成功(ok)                    -> 成功の後処理
      - 諦め(retryable=False・4xx)  -> 諦めの後処理。待たずに 1 回で打ち切る(BR2.4)
      - 上限(REPORT_MAX_SENDS 回落ちた) -> 諦めの後処理
    分岐に使うのは ok と retryable だけで status は見ない。4xx と「所在が揃っていない」
    (U2 が retryable=False で返す)は区別しない - どちらも再送では直らない。

    待機は `time.sleep` を**モジュール属性 time 越し**に呼ぶ(BR2.3・契約 C5 の
    injection)。テストは `lab_kernel.time.sleep` を差し替えて実時間を待たずに秒数を
    控える。`from time import sleep` に書き換えると差し替えが効かなくなる。

    ws は受け取らない。ブラウザへ書くのは受信の流れ 1 つに限り(BR4.1)、ここは
    送出待ちに入れるところまで。
    """
    # 後処理(成功・諦めのどちらか)に手を付けたか。想定外の例外のときに、後処理を
    # 2 度試みないための印(NFR-U3-D3 の「2 段目は試みない」)。
    settled = False
    try:
        for n in range(1, REPORT_MAX_SENDS + 1):
            outcome = _report_progress_once(task_id, passed, attempts, hints_used)
            if outcome.ok:
                settled = True
                _on_report_succeeded()
                return
            if not outcome.retryable:
                break
            if n < REPORT_MAX_SENDS:  # 3 回目の後は待たない(待機の並びは (2, 2))
                time.sleep(REPORT_RETRY_INTERVAL_SECONDS)
        settled = True
        _on_report_given_up(task_id)
    except Exception:
        # 想定外の例外(待機の関数・ロック・集合の操作など)で流れが黙って死ぬと、
        # 受講者に何も伝わらない。成功を確かめる前なら報告は届いていないので、
        # 「未記録」と伝えるのが実態に合う(NFR-U3-D3・NFR-U3-R5)。
        # 例外の文字列は集合にも送出待ちにも入れず、出力もしない - 例外には URL が
        # 含まれうる(U2 の BR1.6)。原因を残す出力を足すのは U4 の範囲。
        if settled:
            return
        try:
            _on_report_given_up(task_id)
        except Exception:
            # 後処理そのものが失敗したら、それも握って流れを終える。ここで投げても
            # 受け取り手のいないスレッドの例外になるだけで、採点には届かない。
            pass


def _drain_pending_notices(ws) -> None:
    """送出待ちにある通知を、入れた順に全部ブラウザへ書く(BR4.2)。

    呼ぶのは ws_exec の受信の流れだけ(BR4.1)。取り出すのはこの流れ 1 つなので
    ロックは取らない。順序は入れた時点で _NOTICE_LOCK が決めている。

    get_nowait() で取り出してから書くので、**書いている途中で接続が切れると、その
    1 件は送出待ちからも消え、ブラウザにも届かない**。繋ぎ直したときに未記録の集合
    から送り直す仕組み(NFR-U3-D2)は [目標] で、この単位では実装しない。
    """
    while True:
        try:
            notice = PENDING_NOTICES.get_nowait()
        except queue.Empty:
            return
        ws.send(json.dumps(notice))


def _record_hint(task_id: str) -> None:
    prog = PROGRESS["tasks"].setdefault(
        task_id, {"status": "unlocked", "attempts": 0, "hints_used": False}
    )
    prog["hints_used"] = True


def _hint(task_id: str) -> dict:
    task = tasks.TASKS.get(task_id)
    if task is None:
        return {"type": "hint_result", "task": task_id, "hint": None, "error": "unknown task"}
    _record_hint(task_id)
    return {
        "type": "hint_result",
        "task": task_id,
        "hint": task["hint"],
        "progress": PROGRESS["tasks"],
    }


def _solution(task_id: str) -> dict:
    task = tasks.TASKS.get(task_id)
    if task is None:
        return {"type": "solution_result", "task": task_id, "solution": None, "error": "unknown task"}
    prog = PROGRESS["tasks"].get(task_id) or {}
    # 自分が合格してから解答が見える設計。
    if prog.get("status") != "passed":
        return {
            "type": "solution_result",
            "task": task_id,
            "solution": None,
            "error": "この課題はまだ合格していないため解答は表示できません",
        }
    return {"type": "solution_result", "task": task_id, "solution": task["solution"]}


def _tasks_meta() -> dict:
    return {
        "type": "tasks_meta",
        "order": tasks.ORDER,
        "tasks": [
            {"id": t["id"], "title": t["title"], "prompt": t["prompt"]}
            for t in (tasks.TASKS[k] for k in tasks.ORDER)
        ],
    }


def _progress() -> dict:
    return {"type": "progress", "labId": PROGRESS["labId"], "tasks": PROGRESS["tasks"]}


@app.route("/ws/exec", websocket=True)
def ws_exec():
    # ブラウザは Sec-WebSocket-Protocol に ["lambda-microvms",
    # "lambda-microvms.authentication.<TOKEN>", "lambda-microvms.port.8080"] を提示する。
    # AWS proxy 層が authentication.<TOKEN> を消費して認証済みリクエストだけを container
    # まで通すので、container 側(この Flask)では追加の認証は行わない。proxy は
    # "lambda-microvms" の echo を要求する(RFC 6455 §4.1)ため、それ以外の subprotocol
    # を返すとハンドシェイクが400になる。
    offered_raw = request.headers.get("Sec-WebSocket-Protocol", "")
    offered = [p.strip() for p in offered_raw.split(",") if p.strip()]
    echo = "lambda-microvms" if "lambda-microvms" in offered else (offered[0] if offered else None)
    ws = simple_websocket.Server(
        request.environ,
        subprotocols=[echo] if echo else [],
        ping_interval=15,
    )
    try:
        while True:
            message = ws.receive()
            if message is None:
                break
            try:
                payload = json.loads(message)
            except json.JSONDecodeError:
                payload = {"type": "exec", "code": message}

            msg_type = payload.get("type", "exec")
            if msg_type == "exec":
                result = _run(payload.get("code", ""))
            elif msg_type == "grade":
                result = _grade(payload.get("task"))
            elif msg_type == "hint":
                result = _hint(payload.get("task"))
            elif msg_type == "solution":
                result = _solution(payload.get("task"))
            elif msg_type == "tasks_meta":
                result = _tasks_meta()
            elif msg_type == "progress":
                result = _progress()
            else:
                result = {"type": "error", "error": f"unknown message type: {msg_type}"}
            ws.send(json.dumps(result))
            # 応答を返した**後**に送出待ちを流す(BR4.2)。後に流すので、受講者の操作
            # 1 件に応答 1 件が返る既存の並びは変わらない。報告の流れが直接書かないのは、
            # 同時に書くとフレームが壊れ、受講者側で復旧できないため(BR4.1・ADR-014)。
            _drain_pending_notices(ws)
    except simple_websocket.ConnectionClosed:
        pass
    return ""


@app.get("/health")
def health():
    return jsonify(ok=True, labId=PROGRESS["labId"])


# --- Lambda MicroVMs ライフサイクルフック -----------------------------------
# 出典: https://docs.aws.amazon.com/lambda/latest/dg/microvms-launching.html
# 同一ポート(8080)の /aws/lambda-microvms/runtime/v1/<hook名> にPOSTされる仕様。
@app.post("/aws/lambda-microvms/runtime/v1/run")
def hook_run():
    # hooks は無効化しているため実際には発火しない。初期化は POST /admin/init で行う。
    return "", 200


def _is_http_url(value) -> bool:
    """制御プレーンの所在が URL の形をしているか(BR1.5)。到達性までは見ない。"""
    if not isinstance(value, str) or not value:
        return False
    parsed = urllib.parse.urlparse(value)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _control_plane_ready() -> bool:
    """所在と資格情報の両方を保持しているか。

    真偽値 1 つに畳むのは、どちらが欠けているかを外から判別できないようにするため
    (BR1.3・BR1.4)。値そのものも、長さもハッシュも返さない。
    """
    return bool(LAB_SESSION["controlPlaneUrl"]) and bool(LAB_SESSION["kernelCode"])


@app.post("/admin/init")
def admin_init():
    """orchestrator (Lambda) からの初期化 POST を受け、labId・制御プレーンの所在・
    MicroVM 用の配布コードの 3 つを **同時に** 保持する。

    hooks 経由(runHookPayload)ではなく、MicroVM が RUNNING になってから orchestrator
    が MicroVM 専用エンドポイントへ直接POSTする方式(AWS proxy が X-aws-proxy-auth で
    認証済みのため、container 側の追加検証は不要・ADR-009)。

    Body は `{"labId", "controlPlaneUrl", "kernelCode"}` の 3 項目ちょうど。欠けても
    多くても 400 を返し、**何も保持しない**(BR1.5・BR1.6)。応答は保持できたかどうかを
    controlPlaneReady という 1 つの真偽値で示すだけで、保持した値は返さない(BR1.4)。
    """
    payload = request.get_json(force=True, silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="body must be a JSON object"), 400

    missing = sorted(_ADMIN_INIT_FIELDS - set(payload))
    if missing:
        return jsonify(error=f"missing required fields: {', '.join(missing)}"), 400

    if not isinstance(payload["labId"], str) or not payload["labId"]:
        return jsonify(error="labId must be a non-empty string"), 400

    if not _is_http_url(payload["controlPlaneUrl"]):
        return jsonify(error="controlPlaneUrl must be an http(s) URL"), 400

    if not isinstance(payload["kernelCode"], str) or not payload["kernelCode"]:
        return jsonify(error="kernelCode must be a non-empty string"), 400

    # 3 項目以外が混ざっていたら拒む。旧方式の項目が黙って受け付けられると、
    # どちらが現行の方式かコードから読み取れない状態に戻る(BR1.6)。
    unexpected = sorted(set(payload) - _ADMIN_INIT_FIELDS)
    if unexpected:
        return jsonify(error=f"unexpected fields: {', '.join(unexpected)}"), 400

    # ここまで通ってから 3 つをまとめて入れる(BR1.3)。
    PROGRESS["labId"] = payload["labId"]
    LAB_SESSION["controlPlaneUrl"] = payload["controlPlaneUrl"]
    LAB_SESSION["kernelCode"] = payload["kernelCode"]
    return jsonify(ok=True, labId=PROGRESS["labId"], controlPlaneReady=_control_plane_ready()), 200


@app.post("/aws/lambda-microvms/runtime/v1/resume")
def hook_resume():
    return "", 200  # 200が返るまでMicroVMはSUSPENDED表示のまま(実処理を挟める)


@app.post("/aws/lambda-microvms/runtime/v1/suspend")
def hook_suspend():
    return "", 200


@app.post("/aws/lambda-microvms/runtime/v1/terminate")
def hook_terminate():
    return "", 200


@app.post("/aws/lambda-microvms/runtime/v1/validate")
def hook_validate():
    return "", 200


@app.post("/aws/lambda-microvms/runtime/v1/ready")
def hook_ready():
    return "", 200


if __name__ == "__main__":
    # threaded=Trueで、matplotlib遅延ロードがGILを長く握っていてもリクエスト処理は独立に動く。
    app.run(host="0.0.0.0", port=PORT, threaded=True)
