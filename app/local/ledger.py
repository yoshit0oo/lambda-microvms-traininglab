"""共有台帳のスタブ(本番: DynamoDB / ローカル: JSONファイル)。

軸A要件どおり、進捗・試行回数・ヒント使用・解答公開フラグは「共有台帳」に置く
(受講者ローカルではなく、講師の解答公開が全受講者に即座に効くようにするため)。

DynamoDBへの差し替えを見越して、呼び出し側(control_server.py / lab_kernel.py)から見た
関数シグネチャだけを契約にしている。中身をJSONファイルの読み書きから
`boto3.resource("dynamodb").Table(...)` の get_item/update_item に置き換えれば
軸B/Cの結線にそのまま載る想定(このファイルの外にはJSON実装の詳細を漏らさない)。
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from tasks import ORDER

_LOCK = threading.Lock()
_DEFAULT_PATH = Path(__file__).parent / "data" / "ledger.json"


def _empty_state() -> dict:
    return {
        "reveal": {task_id: False for task_id in ORDER},
        "students": {},
    }


def _default_task_progress(task_id: str) -> dict:
    return {
        "status": "unlocked" if task_id == ORDER[0] else "locked",
        "attempts": 0,
        "hints_used": False,
    }


class Ledger:
    """1プロセス内で共有する台帳オブジェクト。JSONファイルを都度読み書きする。

    control_server.py がプロセス起動時に1つだけ生成し、HTTP経由でしかアクセスされない
    (kernel/lab_kernelプロセスは urllib で control_server のAPIを叩く。台帳ファイルへの
    直接アクセスはしない = DynamoDBに差し替えても呼び出し側は変わらない)。
    """

    def __init__(self, path: Path | None = None):
        self.path = path or _DEFAULT_PATH
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self._write(_empty_state())

    def _read(self) -> dict:
        with open(self.path, encoding="utf-8") as f:
            return json.load(f)

    def _write(self, state: dict) -> None:
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        tmp.replace(self.path)

    def reset(self) -> None:
        with _LOCK:
            self._write(_empty_state())

    def ensure_student(self, student_id: str) -> dict:
        with _LOCK:
            state = self._read()
            if student_id not in state["students"]:
                state["students"][student_id] = {
                    "tasks": {task_id: _default_task_progress(task_id) for task_id in ORDER}
                }
                self._write(state)
            return state["students"][student_id]

    def get_progress(self, student_id: str) -> dict:
        with _LOCK:
            state = self._read()
            return state["students"].get(student_id) or {
                "tasks": {task_id: _default_task_progress(task_id) for task_id in ORDER}
            }

    def record_attempt(self, student_id: str, task_id: str, passed: bool) -> dict:
        with _LOCK:
            state = self._read()
            student = state["students"].setdefault(
                student_id, {"tasks": {t: _default_task_progress(t) for t in ORDER}}
            )
            progress = student["tasks"].setdefault(task_id, _default_task_progress(task_id))
            progress["attempts"] += 1
            if passed:
                progress["status"] = "passed"
                idx = ORDER.index(task_id)
                if idx + 1 < len(ORDER):
                    next_id = ORDER[idx + 1]
                    next_progress = student["tasks"].setdefault(next_id, _default_task_progress(next_id))
                    if next_progress["status"] == "locked":
                        next_progress["status"] = "unlocked"
            elif progress["status"] == "locked":
                progress["status"] = "unlocked"
            self._write(state)
            return student

    def record_hint_used(self, student_id: str, task_id: str) -> dict:
        with _LOCK:
            state = self._read()
            student = state["students"].setdefault(
                student_id, {"tasks": {t: _default_task_progress(t) for t in ORDER}}
            )
            progress = student["tasks"].setdefault(task_id, _default_task_progress(task_id))
            progress["hints_used"] = True
            self._write(state)
            return student

    def get_reveal_flags(self) -> dict:
        with _LOCK:
            return self._read()["reveal"]

    def is_revealed(self, task_id: str) -> bool:
        return bool(self.get_reveal_flags().get(task_id, False))

    def set_reveal(self, task_id: str, value: bool) -> dict:
        with _LOCK:
            state = self._read()
            state["reveal"][task_id] = bool(value)
            self._write(state)
            return state["reveal"]

    def all_students_progress(self) -> dict:
        with _LOCK:
            state = self._read()
            return state["students"]
