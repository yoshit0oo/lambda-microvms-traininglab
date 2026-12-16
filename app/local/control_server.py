"""ローカル検証用の「制御プレーン」= 静的配信 + 台帳API + セッション管理API。

本番(軸B/C)では Orchestrator Lambda + API Gateway + DynamoDB がこの役割を分担する。
ローカルは1つのFlaskプロセスにまとめている(検証の簡潔さ優先。分割はAWSへ載せる時)。

- 静的配信: 受講者SPA(/student/)・講師SPA(/instructor/)
- 台帳API: 進捗/試行回数/ヒント使用の読み書き、解答公開トグル
- セッション管理API: kernelプロセスの起動/suspend(終了)/resume(再起動)

kernel/lab_kernel.py プロセスは、採点結果を `/api/internal/attempt` にPOSTしてくる
(ブラウザを経由しない、kernel→control_serverの内部呼び出し)。
"""

from __future__ import annotations

import atexit
import os
import sys
import threading
import time
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
KERNEL_DIR = APP_DIR / "kernel"
WEB_DIR = APP_DIR / "web"

# kernel/tasks.py (課題定義)を台帳・APIの両方から読むためsys.pathに足す
sys.path.insert(0, str(KERNEL_DIR))

import session_manager  # noqa: E402  (このモジュール自身がAPP_DIR基準のパスを解決する)
import tasks  # noqa: E402
from flask import Flask, jsonify, request, send_from_directory  # noqa: E402
from ledger import Ledger  # noqa: E402

app = Flask(__name__)
CONTROL_PORT = int(os.environ.get("CONTROL_PORT", "8765"))
ledger = Ledger()


def _task_public_meta(task_id: str) -> dict:
    task = tasks.TASKS[task_id]
    return {"id": task["id"], "title": task["title"], "prompt": task["prompt"]}


# --- 静的配信 ---


@app.get("/")
def index():
    return (
        '<p><a href="/student/">受講者画面</a> / <a href="/instructor/">講師画面</a></p>',
        200,
    )


@app.get("/student/")
@app.get("/student/index.html")
def student_index():
    return send_from_directory(WEB_DIR / "student", "index.html")


@app.get("/student/<path:filename>")
def student_static(filename):
    return send_from_directory(WEB_DIR / "student", filename)


@app.get("/instructor/")
@app.get("/instructor/index.html")
def instructor_index():
    return send_from_directory(WEB_DIR / "instructor", "index.html")


@app.get("/instructor/<path:filename>")
def instructor_static(filename):
    return send_from_directory(WEB_DIR / "instructor", filename)


# --- 課題メタ情報・ヒント・解答公開 ---


@app.get("/api/tasks")
def api_tasks():
    return jsonify(order=tasks.ORDER, tasks=[_task_public_meta(t) for t in tasks.ORDER])


@app.post("/api/tasks/<task_id>/hint")
def api_hint(task_id):
    if task_id not in tasks.TASKS:
        return jsonify(error="unknown task"), 404
    body = request.get_json(force=True) or {}
    student_id = body.get("student_id")
    if not student_id:
        return jsonify(error="student_id required"), 400
    ledger.record_hint_used(student_id, task_id)
    return jsonify(hint=tasks.TASKS[task_id]["hint"])


@app.get("/api/tasks/<task_id>/solution")
def api_solution(task_id):
    if task_id not in tasks.TASKS:
        return jsonify(error="unknown task"), 404
    if not ledger.is_revealed(task_id):
        return jsonify(error="solution not revealed yet"), 403
    return jsonify(solution=tasks.TASKS[task_id]["solution"])


@app.get("/api/reveal")
def api_reveal():
    return jsonify(ledger.get_reveal_flags())


# --- 受講者の進捗(共有台帳) ---


@app.get("/api/progress/<student_id>")
def api_progress(student_id):
    ledger.ensure_student(student_id)
    return jsonify(ledger.get_progress(student_id))


# kernelプロセス(受講者のカーネル内で採点した結果)からの内部通知。ブラウザは呼ばない。
@app.post("/api/internal/attempt")
def api_internal_attempt():
    body = request.get_json(force=True) or {}
    student_id = body.get("student_id")
    task_id = body.get("task_id")
    passed = bool(body.get("passed"))
    if not student_id or task_id not in tasks.TASKS:
        return jsonify(error="student_id/task_id required"), 400
    student = ledger.record_attempt(student_id, task_id, passed)
    return jsonify(student)


# --- 講師画面 ---


@app.get("/api/instructor/progress")
def api_instructor_progress():
    return jsonify(order=tasks.ORDER, reveal=ledger.get_reveal_flags(), students=ledger.all_students_progress())


@app.post("/api/instructor/reveal")
def api_instructor_reveal():
    body = request.get_json(force=True) or {}
    task_id = body.get("task_id")
    reveal = bool(body.get("reveal"))
    if task_id not in tasks.TASKS:
        return jsonify(error="unknown task"), 404
    return jsonify(reveal=ledger.set_reveal(task_id, reveal))


# --- セッション(kernelプロセス)管理。本番Orchestratorのローカル版 ---


@app.post("/api/session")
def api_create_session():
    body = request.get_json(force=True) or {}
    student_id = body.get("student_id")
    if not student_id:
        return jsonify(error="student_id required"), 400
    ledger.ensure_student(student_id)
    info = session_manager.start_session(student_id)
    return jsonify(studentId=student_id, wsPath=f"/ws/exec", **info)


@app.get("/api/session/<student_id>")
def api_get_session(student_id):
    info = session_manager.get_session(student_id)
    if info is None:
        return jsonify(state="NOT_FOUND"), 404
    return jsonify(**info)


@app.post("/api/session/<student_id>/suspend")
def api_suspend_session(student_id):
    return jsonify(**session_manager.suspend_session(student_id))


@app.post("/api/session/<student_id>/resume")
def api_resume_session(student_id):
    return jsonify(**session_manager.resume_session(student_id))


@app.get("/health")
def health():
    return jsonify(ok=True)


# Windowsでは親プロセスをterminate()(=TerminateProcess)で止めても、
# 子として起動したkernelプロセスは自動では道連れにならず、atexitも走らない
# (TerminateProcessはSIGKILL相当で正常終了パスを一切通らないため)。
# そのため「止める側」が事前にこのエンドポイントを叩いて子プロセスを畳んでから
# control_server自身を終了する、という手順を明示的に踏む(e2e/test_e2e.pyが呼ぶ)。
@app.post("/api/shutdown")
def api_shutdown():
    session_manager.shutdown_all()
    threading.Thread(target=_delayed_exit, daemon=True).start()
    return jsonify(ok=True)


def _delayed_exit():
    time.sleep(0.3)
    os._exit(0)


def main():
    session_manager.configure(CONTROL_PORT)
    atexit.register(session_manager.shutdown_all)
    app.run(host="127.0.0.1", port=CONTROL_PORT, threaded=True)


if __name__ == "__main__":
    main()
