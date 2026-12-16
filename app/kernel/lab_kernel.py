"""研修ラボ 軸A の教材カーネル。

第2弾 (`work/lambda-microvms-webconsole/src/kernel/app.py`) を土台に、
「ノートブック風exec」に「課題の採点(grade)」を足しただけの拡張。
ブラウザ⇄カーネルのプロトコルは同じ発想(WebSocket 1本に JSON メッセージを流す)を
踏襲しており、カーネル自身は「自分がどこで動いているか(ローカルプロセスかMicroVMか)」
を一切知らない。ローカル実行に必要な差分(状態のpickle保存/復元、台帳への通知)は
すべて `/local/...` のエンドポイントと環境変数に閉じている。

1セッション(=1受講者)につき1プロセス。本番のMicroVM 1台に対応する。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import pickle
import threading
import time
import urllib.error
import urllib.request

import matplotlib

matplotlib.use("Agg")  # ヘッドレスサーバなのでGUIバックエンドは使わない

from flask import Flask, jsonify, request
from flask_sock import Sock

import tasks

app = Flask(__name__)
sock = Sock(app)

PORT = int(os.environ.get("PORT", "8080"))
STUDENT_ID = os.environ.get("STUDENT_ID", "anonymous")
CONTROL_URL = os.environ.get("CONTROL_URL", "http://127.0.0.1:8765")
DATA_DIR = os.environ["DATA_DIR"]
OUTPUT_DIR = os.environ.get("OUTPUT_DIR") or os.path.join(os.path.dirname(__file__), "_output", STUDENT_ID)
SNAPSHOT_PATH = os.environ.get("SNAPSHOT_PATH")
RESTORE = os.environ.get("RESTORE") == "1"

os.makedirs(OUTPUT_DIR, exist_ok=True)

with open(os.path.join(DATA_DIR, "reference_answers.json"), encoding="utf-8") as f:
    REFERENCE = json.load(f)

# suspend/resumeを跨いで生かしたい状態はこの辞書(プロセスのメモリ)に置く。
# 本番(MicroVM)ではFirecrackerのスナップショットがメモリごと凍結するため
# アプリ側のシリアライズは不要(第2弾と同じ前提)。ローカルはプロセスが本当に
# 終了してしまうため、疑似再開のためだけに /local/dump-and-exit で明示的に
# pickle保存する(このファイルの中で「ローカル限定」と分かるようにまとめてある)。
SESSION_GLOBALS: dict = {}

if RESTORE and SNAPSHOT_PATH and os.path.exists(SNAPSHOT_PATH):
    try:
        with open(SNAPSHOT_PATH, "rb") as f:
            restored = pickle.load(f)
        SESSION_GLOBALS.update(restored)
        print(f"[lab_kernel:{STUDENT_ID}] restored {len(restored)} vars from {SNAPSHOT_PATH}")
    except Exception as exc:  # 壊れたスナップショットでも起動は継続する
        print(f"[lab_kernel:{STUDENT_ID}] snapshot restore failed: {exc}")

# 課題コードが `f"{DATA_DIR}/orders.csv"` のように参照する定数(起動のたび再設定)
SESSION_GLOBALS["DATA_DIR"] = DATA_DIR
SESSION_GLOBALS["OUTPUT_DIR"] = OUTPUT_DIR

# 課題文どおりに `pd.read_csv(...)` / `plt.savefig(...)` と書けば動くよう、
# よく使うライブラリはカーネル起動時にあらかじめ import して SESSION_GLOBALS に
# 投入しておく(受講者が `import pandas as pd` を省いても NameError にならない)。
# restore後でもモジュールはpickle化されず _dump_snapshot でスキップされるため、
# 毎回ここで入れ直して問題ない。
import matplotlib.pyplot as plt
import pandas as pd

SESSION_GLOBALS["pd"] = pd
SESSION_GLOBALS["matplotlib"] = matplotlib
SESSION_GLOBALS["plt"] = plt


def _run(code: str) -> dict:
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

    import matplotlib.pyplot as plt

    if not plt.get_fignums():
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
    _report_attempt(task_id, passed)
    return {"type": "grade_result", "task": task_id, "passed": passed, "feedback": feedback}


def _report_attempt(task_id: str, passed: bool) -> None:
    _post_json(f"{CONTROL_URL}/api/internal/attempt", {"student_id": STUDENT_ID, "task_id": task_id, "passed": passed})


def _post_json(url: str, payload: dict):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        print(f"[lab_kernel:{STUDENT_ID}] failed to reach control server ({url}): {exc}")
        return None


@sock.route("/ws/exec")
def ws_exec(ws):
    while True:
        message = ws.receive()
        if message is None:
            break
        try:
            payload = json.loads(message)
        except json.JSONDecodeError:
            # 後方互換: 第2弾同様「生コードがそのまま流れてくる」形も一応受ける
            payload = {"type": "exec", "code": message}

        msg_type = payload.get("type", "exec")
        if msg_type == "exec":
            result = _run(payload.get("code", ""))
        elif msg_type == "grade":
            result = _grade(payload.get("task"))
        else:
            result = {"type": "error", "error": f"unknown message type: {msg_type}"}
        ws.send(json.dumps(result))


@app.get("/health")
def health():
    return jsonify(ok=True, studentId=STUDENT_ID)


# --- ここから下はローカル検証ハーネス専用(本番のMicroVM上には無い概念) ---
# Firecrackerのスナップショットはメモリを丸ごと凍結するのでアプリ側の対応は不要だが、
# ローカルの「プロセス終了→復元して再起動」による疑似再開だけは、このエンドポイントで
# 明示的にpickle保存してから終了する必要がある。


def _dump_snapshot() -> dict:
    if not SNAPSHOT_PATH:
        return {"saved": 0, "skipped": []}
    picklable = {}
    skipped = []
    for key, value in SESSION_GLOBALS.items():
        if key.startswith("__"):
            continue
        try:
            pickle.dumps(value)
        except Exception:
            skipped.append(key)
            continue
        picklable[key] = value
    with open(SNAPSHOT_PATH, "wb") as f:
        pickle.dump(picklable, f)
    print(f"[lab_kernel:{STUDENT_ID}] snapshot saved: {len(picklable)} vars -> {SNAPSHOT_PATH} (skipped={skipped})")
    return {"saved": len(picklable), "skipped": skipped}


@app.post("/local/dump-and-exit")
def local_dump_and_exit():
    info = _dump_snapshot()
    threading.Thread(target=_delayed_exit, daemon=True).start()
    return jsonify(ok=True, **info)


def _delayed_exit():
    time.sleep(0.3)  # レスポンスを返し切ってからプロセスを終える
    os._exit(0)


# --- Lambda MicroVMs ライフサイクルフック(第2弾と同じ。本番へ載せる時にそのまま使う) ---
@app.post("/aws/lambda-microvms/runtime/v1/run")
def hook_run():
    return "", 200


@app.post("/aws/lambda-microvms/runtime/v1/resume")
def hook_resume():
    return "", 200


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
    app.run(host="127.0.0.1", port=PORT)
