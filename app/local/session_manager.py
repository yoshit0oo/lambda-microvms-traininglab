"""ローカルの「カーネルプロセス管理」= 本番Orchestratorのローカル版。

本番(軸B/C)では Orchestrator Lambda が `run_microvm` / `suspend_microvm` /
`resume_microvm` を呼ぶ。ローカルでは同じ役割を「Pythonの子プロセスを
起動/終了/再起動する」ことで代用する。

擬似再開(要件の「カーネルプロセスを終了→状態を復元して再起動するスクリプト」)は
ここの `suspend_session` / `resume_session` がそれにあたる:
  - suspend: kernelプロセスの `/local/dump-and-exit` を叩いて状態をpickle保存させてから
    プロセスを終了させる(=MicroVMのFirecrackerスナップショットの疑似)
  - resume: 新しいプロセスを `RESTORE=1` で起動し、pickleから状態を読み戻す

セッション一覧はプロセスの生死とひもづく実行時状態なので、あえて台帳(ledger.py)には
持たない(台帳はDynamoDBに載せ替える対象。プロセス管理はローカル固有の関心事)。
"""

from __future__ import annotations

import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
KERNEL_DIR = APP_DIR / "kernel"
DATA_DIR = APP_DIR / "data" / "generated"
LOCAL_DATA_DIR = Path(__file__).resolve().parent / "data"
SNAPSHOT_DIR = LOCAL_DATA_DIR / "snapshots"
OUTPUT_BASE_DIR = LOCAL_DATA_DIR / "output"

_LOCK = threading.Lock()
_SESSIONS: dict[str, dict] = {}
_CONTROL_PORT: int | None = None


class SessionError(RuntimeError):
    pass


def configure(control_port: int) -> None:
    global _CONTROL_PORT
    _CONTROL_PORT = control_port
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_BASE_DIR.mkdir(parents=True, exist_ok=True)
    if not (DATA_DIR / "orders.csv").exists():
        raise SessionError(
            f"データセットが見つかりません({DATA_DIR})。先に "
            "`python data/generate_dataset.py` を実行してください。"
        )


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_healthy(port: int, timeout: float = 15.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as resp:
                if resp.status == 200:
                    return True
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            pass
        time.sleep(0.2)
    return False


def _spawn_kernel(student_id: str, restore: bool) -> dict:
    port = _find_free_port()
    output_dir = OUTPUT_BASE_DIR / student_id
    output_dir.mkdir(parents=True, exist_ok=True)
    snapshot_path = SNAPSHOT_DIR / f"{student_id}.pkl"

    env = {
        "PORT": str(port),
        "STUDENT_ID": student_id,
        "CONTROL_URL": f"http://127.0.0.1:{_CONTROL_PORT}",
        "DATA_DIR": str(DATA_DIR),
        "OUTPUT_DIR": str(output_dir),
        "SNAPSHOT_PATH": str(snapshot_path),
    }
    if restore and snapshot_path.exists():
        env["RESTORE"] = "1"

    import os

    full_env = os.environ.copy()
    full_env.update(env)

    log_path = LOCAL_DATA_DIR / "logs" / f"{student_id}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_file = open(log_path, "a", encoding="utf-8")
    log_file.write(f"\n--- spawn port={port} restore={restore} ---\n")
    log_file.flush()

    process = subprocess.Popen(
        [sys.executable, str(KERNEL_DIR / "lab_kernel.py")],
        cwd=str(KERNEL_DIR),
        env=full_env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )

    if not _wait_healthy(port):
        process.kill()
        raise SessionError(f"kernel process for {student_id} did not become healthy on port {port}")

    return {"port": port, "process": process, "state": "RUNNING", "log_file": log_file}


def start_session(student_id: str) -> dict:
    with _LOCK:
        existing = _SESSIONS.get(student_id)
        if existing and existing["state"] == "RUNNING" and existing["process"].poll() is None:
            return {"port": existing["port"], "state": "RUNNING"}
        info = _spawn_kernel(student_id, restore=False)
        _SESSIONS[student_id] = info
        return {"port": info["port"], "state": "RUNNING"}


def suspend_session(student_id: str) -> dict:
    with _LOCK:
        info = _SESSIONS.get(student_id)
        if not info or info["state"] != "RUNNING":
            return {"state": info["state"] if info else "NOT_FOUND"}
        port = info["port"]
        process = info["process"]

        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/local/dump-and-exit", data=b"{}", method="POST"
            )
            urllib.request.urlopen(req, timeout=5)
        except (urllib.error.URLError, ConnectionError, TimeoutError) as exc:
            print(f"[session_manager] graceful dump failed for {student_id}: {exc}")

        deadline = time.time() + 5
        while process.poll() is None and time.time() < deadline:
            time.sleep(0.1)
        if process.poll() is None:
            process.kill()

        info["log_file"].close()
        info["state"] = "SUSPENDED"
        return {"state": "SUSPENDED"}


def resume_session(student_id: str) -> dict:
    with _LOCK:
        info = _SESSIONS.get(student_id)
        if info and info["state"] == "RUNNING" and info["process"].poll() is None:
            return {"port": info["port"], "state": "RUNNING"}
        new_info = _spawn_kernel(student_id, restore=True)
        _SESSIONS[student_id] = new_info
        return {"port": new_info["port"], "state": "RUNNING"}


def get_session(student_id: str) -> dict | None:
    with _LOCK:
        info = _SESSIONS.get(student_id)
        if not info:
            return None
        return {"port": info["port"], "state": info["state"]}


def shutdown_all() -> None:
    with _LOCK:
        for student_id, info in list(_SESSIONS.items()):
            process = info.get("process")
            if process and process.poll() is None:
                try:
                    process.kill()
                except Exception:
                    pass
            log_file = info.get("log_file")
            if log_file:
                try:
                    log_file.close()
                except Exception:
                    pass
