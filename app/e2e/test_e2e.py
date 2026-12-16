"""ローカルE2E検証スクリプト(自動)。

control_server(制御プレーン+台帳)を子プロセスで起動し、受講者の一連の操作を
WebSocketクライアント(このスクリプト自身)から機械的に再現する。
軸A要件のシナリオを一通りなぞる:

  Q1解答→採点pass
  → Q2わざと失敗→試行回数が台帳に増える
  → ヒント使用→台帳に記録
  → Q2 pass
  → Q3 pass後に擬似再開してQ1-Q3の変数が残っていることを確認
  → Q4 pass → Q5 pass
  → 講師APIで解答公開→受講者側取得APIに解答が出る(公開前は403)

`python e2e/test_e2e.py` で実行。終了コード0=全PASS、非0=いずれか失敗。
"""

from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import websockets

APP_DIR = Path(__file__).resolve().parent.parent
STUDENT_ID = "alice"

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(condition), detail))
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {name}" + (f" - {detail}" if detail and not condition else ""))
    if not condition:
        print(f"        detail: {detail}")


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_health(port: int, timeout: float = 20.0) -> bool:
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


class ControlClient:
    def __init__(self, port: int):
        self.base = f"http://127.0.0.1:{port}"

    def get(self, path: str) -> dict:
        with urllib.request.urlopen(f"{self.base}{path}", timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def post(self, path: str, body: dict | None = None) -> tuple[int, dict]:
        data = json.dumps(body or {}).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base}{path}", data=data, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


async def ws_roundtrip(ws, payload: dict) -> dict:
    await ws.send(json.dumps(payload))
    raw = await asyncio.wait_for(ws.recv(), timeout=15)
    return json.loads(raw)


async def run() -> bool:
    # 台帳(進捗・試行回数・解答公開フラグ)を毎回まっさらにしてから検証する
    # (前回実行の進捗が残っていると、attempts/reveal のアサーションが偽陽性/偽陰性になる)。
    # スナップショット/出力/ログは同じ student_id で上書きされるだけなので消さない
    # (OneDrive同期でロックされていることがあり、rmtreeがPermissionErrorになりやすい)。
    ledger_path = APP_DIR / "local" / "data" / "ledger.json"
    if ledger_path.exists():
        ledger_path.unlink()

    # データセットを毎回作り直してから検証する(再現性・鮮度確保)
    gen = subprocess.run(
        [sys.executable, str(APP_DIR / "data" / "generate_dataset.py")],
        capture_output=True,
        text=True,
    )
    check("データセット生成", gen.returncode == 0, gen.stderr[-500:] if gen.returncode else "")

    control_port = find_free_port()
    log_path = APP_DIR / "e2e" / "control_server.e2e.log"
    log_file = open(log_path, "w", encoding="utf-8")
    env = {"CONTROL_PORT": str(control_port)}
    import os

    full_env = os.environ.copy()
    full_env.update(env)
    control_proc = subprocess.Popen(
        [sys.executable, str(APP_DIR / "local" / "control_server.py")],
        cwd=str(APP_DIR / "local"),
        env=full_env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )

    try:
        healthy = wait_health(control_port)
        check("control_server起動", healthy, f"log={log_path}")
        if not healthy:
            return False

        client = ControlClient(control_port)

        status, info = client.post("/api/session", {"student_id": STUDENT_ID})
        check("セッション作成", status == 200 and info.get("state") == "RUNNING", json.dumps(info))
        port = info["port"]

        ws = await websockets.connect(f"ws://127.0.0.1:{port}/ws/exec")

        # --- Q1 ---
        exec_res = await ws_roundtrip(
            ws,
            {
                "type": "exec",
                "code": (
                    "import pandas as pd\n"
                    'orders = pd.read_csv(f"{DATA_DIR}/orders.csv")\n'
                    "row_count = len(orders)\n"
                    'missing_quantity = int(orders["quantity"].isna().sum())\n'
                    'print("Q1 exec done", row_count, missing_quantity)\n'
                ),
            },
        )
        check("Q1 exec エラー無し", exec_res.get("error") is None, str(exec_res))

        grade = await ws_roundtrip(ws, {"type": "grade", "task": "Q1"})
        check("Q1 採点 pass", grade.get("passed") is True, str(grade))

        # --- Q2: わざと失敗(重複除去・日付変換をやらない) ---
        await ws_roundtrip(
            ws,
            {
                "type": "exec",
                "code": (
                    'orders_clean = orders.dropna(subset=["quantity"])\n'
                    'orders_clean["quantity"] = orders_clean["quantity"].astype(int)\n'
                    "# わざと: drop_duplicates も order_date の型変換もしない\n"
                ),
            },
        )
        grade_fail = await ws_roundtrip(ws, {"type": "grade", "task": "Q2"})
        check("Q2 わざと失敗 → 不合格", grade_fail.get("passed") is False, str(grade_fail))

        progress = client.get(f"/api/progress/{STUDENT_ID}")
        check(
            "Q2 失敗が台帳のattemptsに反映",
            progress["tasks"]["Q2"]["attempts"] == 1,
            json.dumps(progress),
        )

        # --- ヒント使用 ---
        status, hint_res = client.post(f"/api/tasks/Q2/hint", {"student_id": STUDENT_ID})
        check("ヒント取得", status == 200 and bool(hint_res.get("hint")), json.dumps(hint_res))

        progress = client.get(f"/api/progress/{STUDENT_ID}")
        check(
            "ヒント使用が台帳に記録",
            progress["tasks"]["Q2"]["hints_used"] is True,
            json.dumps(progress),
        )

        # --- Q2: 正しい解答 ---
        await ws_roundtrip(
            ws,
            {
                "type": "exec",
                "code": (
                    "orders_clean = orders.drop_duplicates()\n"
                    'orders_clean = orders_clean.dropna(subset=["quantity"])\n'
                    'orders_clean["quantity"] = orders_clean["quantity"].astype(int)\n'
                    'orders_clean["order_date"] = pd.to_datetime(\n'
                    '    orders_clean["order_date"], format="mixed", dayfirst=True\n'
                    ")\n"
                ),
            },
        )
        grade_pass = await ws_roundtrip(ws, {"type": "grade", "task": "Q2"})
        check("Q2 修正後 pass", grade_pass.get("passed") is True, str(grade_pass))

        progress = client.get(f"/api/progress/{STUDENT_ID}")
        check(
            "Q2 attempts=2かつhints_used維持、Q3解放",
            progress["tasks"]["Q2"]["attempts"] == 2
            and progress["tasks"]["Q2"]["hints_used"] is True
            and progress["tasks"]["Q3"]["status"] == "unlocked",
            json.dumps(progress),
        )

        # --- Q3 ---
        await ws_roundtrip(
            ws,
            {
                "type": "exec",
                "code": (
                    'products = pd.read_csv(f"{DATA_DIR}/products.csv")\n'
                    'merged = orders_clean.merge(products, on="product_id")\n'
                    'merged["sales"] = merged["quantity"] * merged["unit_price"]\n'
                    'category_sales = merged.groupby("category")["sales"].sum()\n'
                ),
            },
        )
        grade_q3 = await ws_roundtrip(ws, {"type": "grade", "task": "Q3"})
        check("Q3 pass", grade_q3.get("passed") is True, str(grade_q3))

        # --- 擬似再開: Q3合格後にsuspend→resumeし、Q1-Q3の変数が残っているか ---
        status, suspend_res = client.post(f"/api/session/{STUDENT_ID}/suspend")
        check("suspend → SUSPENDED", suspend_res.get("state") == "SUSPENDED", json.dumps(suspend_res))
        await ws.close()

        status, resume_res = client.post(f"/api/session/{STUDENT_ID}/resume")
        check("resume → RUNNING(新プロセス)", resume_res.get("state") == "RUNNING", json.dumps(resume_res))
        new_port = resume_res["port"]
        check("resume後にポートが変わっている(=別プロセス)", new_port != port, f"{new_port} vs {port}")

        ws2 = await websockets.connect(f"ws://127.0.0.1:{new_port}/ws/exec")
        resume_check = await ws_roundtrip(
            ws2,
            {
                "type": "exec",
                "code": (
                    'assert "orders_clean" in dir(), "orders_clean lost"\n'
                    'assert "category_sales" in dir(), "category_sales lost"\n'
                    'print("RESUMED_OK", row_count, missing_quantity, len(orders_clean))\n'
                ),
            },
        )
        check(
            "擬似再開後もQ1-Q3の変数が生存",
            resume_check.get("error") is None and "RESUMED_OK" in resume_check.get("stdout", ""),
            str(resume_check),
        )

        # --- Q4 ---
        await ws_roundtrip(
            ws2,
            {
                "type": "exec",
                "code": (
                    "import matplotlib.pyplot as plt\n"
                    "top_categories = category_sales.sort_values(ascending=False).index[:3].tolist()\n"
                    "plt.figure()\n"
                    'category_sales.sort_values(ascending=False).plot(kind="bar")\n'
                    'plt.ylabel("sales")\n'
                    "plt.tight_layout()\n"
                    'plt.savefig(f"{OUTPUT_DIR}/q4_category_sales.png")\n'
                    "plt.close()\n"
                ),
            },
        )
        grade_q4 = await ws_roundtrip(ws2, {"type": "grade", "task": "Q4"})
        check("Q4 pass", grade_q4.get("passed") is True, str(grade_q4))

        # --- Q5 ---
        await ws_roundtrip(
            ws2,
            {
                "type": "exec",
                "code": (
                    'merged2 = orders_clean.merge(products, on="product_id")\n'
                    'merged2["sales"] = merged2["quantity"] * merged2["unit_price"]\n'
                    'product_sales = merged2.groupby("product_id")["sales"].sum().sort_values(ascending=False)\n'
                    "top_product_id = product_sales.index[0]\n"
                    'top_rows = merged2[merged2["product_id"] == top_product_id].copy()\n'
                    'top_rows["month"] = top_rows["order_date"].dt.month\n'
                    'monthly = top_rows.groupby("month")["sales"].sum().sort_index()\n'
                    "predicted_next_month_sales = float(monthly.tail(3).mean())\n"
                ),
            },
        )
        grade_q5 = await ws_roundtrip(ws2, {"type": "grade", "task": "Q5"})
        check("Q5 pass(総合課題クリア)", grade_q5.get("passed") is True, str(grade_q5))

        await ws2.close()

        # --- 講師画面: 進捗マトリクス(試行回数・ヒント使用) ---
        instr = client.get("/api/instructor/progress")
        alice = instr["students"].get(STUDENT_ID, {}).get("tasks", {})
        check(
            "講師API: Q2の試行回数とヒント使用が見える",
            alice.get("Q2", {}).get("attempts") == 2 and alice.get("Q2", {}).get("hints_used") is True,
            json.dumps(alice),
        )
        check(
            "講師API: Q1/Q3/Q4/Q5がpassed",
            all(alice.get(q, {}).get("status") == "passed" for q in ["Q1", "Q3", "Q4", "Q5"]),
            json.dumps(alice),
        )

        # --- 解答公開: 講師が公開する前は403、公開後は取得できる ---
        try:
            client.get("/api/tasks/Q1/solution")
            revealed_before = True
        except urllib.error.HTTPError:
            revealed_before = False
        check("公開前は解答が取得できない(403)", revealed_before is False, "")

        status, reveal_res = client.post("/api/instructor/reveal", {"task_id": "Q1", "reveal": True})
        check("講師: Q1解答を公開", status == 200, json.dumps(reveal_res))

        sol = client.get("/api/tasks/Q1/solution")
        check("受講者側: Q1解答が取得できる", bool(sol.get("solution")), json.dumps(sol))

        try:
            client.get("/api/tasks/Q2/solution")
            q2_revealed = True
        except urllib.error.HTTPError:
            q2_revealed = False
        check("Q2は非公開のまま(問題ごとに独立)", q2_revealed is False, "")

        return all(passed for _, passed, _ in RESULTS)
    finally:
        # Windowsではcontrol_serverをterminate()しても、その子として起動した
        # kernelプロセスは道連れにならない(atexitも走らない)。
        # /api/shutdownでcontrol_server自身に子プロセスを畳ませてから終了する。
        try:
            urllib.request.urlopen(
                urllib.request.Request(
                    f"http://127.0.0.1:{control_port}/api/shutdown", data=b"{}", method="POST"
                ),
                timeout=5,
            )
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            pass

        try:
            control_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            # 最後の保険: プロセスツリーごと確実に畳む(Windows)
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(control_proc.pid)],
                capture_output=True,
            )
        log_file.close()


def main() -> int:
    ok = asyncio.run(run())
    print("\n=== E2E RESULT SUMMARY ===")
    for name, passed, _ in RESULTS:
        print(f"{'PASS' if passed else 'FAIL'}: {name}")
    print("ALL PASS" if ok else "SOME FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
