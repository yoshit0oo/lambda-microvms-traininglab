"""一覧（`GET /labs`）に相乗りさせた進捗の単体テスト。

観点は 4 つ。

1. 講師の一覧に、ラボごとの進捗の要約（`passed` / `total` / `attempted` / `attempts`）が
   載ること。
2. 分母（`total`）が `TASK_IDS` の数であり、台帳の行数ではないこと。着手していない課題は
   台帳に行が無いので、行数を分母にすると「1/1 で満点」に化ける。
3. 受講者が自分の 1 件を見る経路では scan ではなく query で引くこと（人数分の行を
   なめない）。
4. **進捗が読めなくても一覧は返すこと。** 停止 / 再開 / 削除は進捗とは無関係の操作で、
   進捗の読みが落ちたからといって講師の手元から取り上げる理由が無い。このとき
   `progress` は `null` で、`0` とは区別が付く。

boto3 は botocore Stubber 一本化で止める（`project.md` の Mandated）。`moto` は使わず、
実 AWS には一切出ない。Stubber を当てるのは既存 6 経路と同じ resource の下敷き
クライアントで、採点報告の受け口が使う `progress_table` のものとは別物である。

既存のテストには手を入れていない。`list_labs` の本体を叩くテストはこれが最初で、
`test_orchestrator_provisioning.py` の既存 6 経路のテストは `list_labs` を丸ごと
差し替える形で書かれているため、進捗の読みが 1 回増えても影響を受けない。
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from botocore.stub import ANY, Stubber

# ダミーの固定値。実機の labId も配布コードも書かない（`project.md` の Forbidden）。
_LAB_A = "11111111-1111-1111-1111-111111111111"
_LAB_B = "22222222-2222-2222-2222-222222222222"


@pytest.fixture
def stubber(orchestrator):
    """既存 6 経路と同じ resource の Stubber。

    `table`（labs）と `progress_list_table`（進捗の読み出し）は同じ `dynamodb`
    resource から取っているので、下敷きのクライアントは 1 つである。期待は
    呼ばれる順（labs の scan → progress の scan/query）に積む。
    """
    stub = Stubber(orchestrator.table.meta.client)
    stub.activate()
    try:
        yield stub
    finally:
        stub.deactivate()


def _lab_item(lab_id, assignee, created_at):
    return {
        "labId": {"S": lab_id},
        "assignee": {"S": assignee},
        "state": {"S": "RUNNING"},
        "createdAt": {"N": str(created_at)},
        "lastActiveAt": {"N": str(created_at)},
        "code": {"S": "dummy-code"},
    }


def _progress_item(lab_id, task_id, attempts, passed):
    return {
        "labId": {"S": lab_id},
        "taskId": {"S": task_id},
        "attempts": {"N": str(attempts)},
        "passed": {"BOOL": passed},
    }


def _labs_of(response):
    assert response["statusCode"] == 200
    return json.loads(response["body"])["labs"]


def _by_assignee(labs):
    return {lab["assignee"]: lab for lab in labs}


# --- 1 / 2. 講師の一覧に要約が載り、分母は TASK_IDS の数 ----------------------
def test_instructor_list_carries_progress_summary(orchestrator, stubber):
    stubber.add_response(
        "scan",
        {"Items": [_lab_item(_LAB_A, "alice", 100), _lab_item(_LAB_B, "bob", 90)]},
        {"TableName": ANY},
    )
    stubber.add_response(
        "scan",
        {
            "Items": [
                _progress_item(_LAB_A, "Q1", 1, True),
                _progress_item(_LAB_A, "Q2", 1, True),
                # bob は 1 回落としてから通した（試行 2・合格 1）。
                _progress_item(_LAB_B, "Q1", 2, True),
            ]
        },
        {"TableName": ANY},
    )

    labs = _by_assignee(_labs_of(orchestrator.list_labs(role="instructor")))

    assert labs["alice"]["progress"] == {
        "passed": 2,
        "total": len(orchestrator.TASK_IDS),
        "attempted": 2,
        "attempts": 2,
    }
    assert labs["bob"]["progress"] == {
        "passed": 1,
        "total": len(orchestrator.TASK_IDS),
        "attempted": 1,
        "attempts": 2,
    }
    stubber.assert_no_pending_responses()


def test_total_is_the_task_count_not_the_row_count(orchestrator, stubber):
    """分母は台帳の行数ではない。

    着手した課題しか台帳に行が無いので、行数を分母にすると 1 問だけ解いた人が
    「1/1」になって満点に見える。`TASK_IDS` の数で割る。
    """
    stubber.add_response("scan", {"Items": [_lab_item(_LAB_A, "alice", 100)]}, {"TableName": ANY})
    stubber.add_response(
        "scan", {"Items": [_progress_item(_LAB_A, "Q1", 1, True)]}, {"TableName": ANY}
    )

    progress = _labs_of(orchestrator.list_labs(role="instructor"))[0]["progress"]

    assert progress["passed"] == 1
    assert progress["total"] == len(orchestrator.TASK_IDS)
    assert progress["total"] > progress["attempted"]


def test_task_ids_come_from_tasks_py_through_terraform():
    """分母の出どころが `src/lab-app/tasks.py` の `ORDER` ただ 1 つであること。

    orchestrator は課題定義を import できない（archive_file が src/<name> 単位で zip を
    固めるため、課題定義は MicroVM イメージ側の別 zip にしかない）。両方のファイルを
    見られるのは Terraform だけなので、`verify/main.tf` の `local.task_ids` が `ORDER` を
    読み出して環境変数 `TASK_IDS` に渡す、という橋渡しが成立していることをここで見る。

    orchestrator 側に並びを書き写さないのが肝で、書き写すと課題を増減したときに直す
    場所が 2 か所になる。この橋が外れたら、黙って古い並びが残るのではなくここで落とす。
    """
    import json
    import re
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[2]
    main_tf = (repo_root / "verify" / "main.tf").read_text(encoding="utf-8")

    # ① Terraform が tasks.py を読んでいる
    assert "src/lab-app/tasks.py" in main_tf
    assert "task_ids" in main_tf
    # ② 読んだ値を orchestrator の環境変数に渡している
    assert re.search(r"TASK_IDS\s*=\s*join\(\s*\",\"\s*,\s*local\.task_ids\s*\)", main_tf)

    # ③ Terraform が使う取り出し方を同じ入力に当てると、実際に並びが取れる
    tasks_py = (repo_root / "src" / "lab-app" / "tasks.py").read_text(encoding="utf-8")
    extracted = json.loads(re.search(r"ORDER\s*=\s*(\[[^\]]*\])", tasks_py).group(1))
    assert extracted, "tasks.py から ORDER が取り出せない（main.tf の regex も落ちる）"

    # ④ orchestrator 側に並びが書き写されていない
    orchestrator_py = (repo_root / "src" / "orchestrator" / "index.py").read_text(encoding="utf-8")
    assert 'TASK_IDS = tuple(' in orchestrator_py
    assert '"Q1"' not in orchestrator_py, "分母の並びが orchestrator に書き写されている"


def test_lab_app_and_kernel_task_order_agree():
    """`src/lab-app/tasks.py` と `app/kernel/tasks.py` の `ORDER` が揃っていること。

    この 2 つは「片方を直したら同じ変更でもう片方も直す」対象（`project.md` の Mandated）。
    分母はこのうち `src/lab-app` 側から取るので、ずれるとローカル試作と本番で課題の数が
    食い違う。
    """
    import json
    import re
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[2]

    def _order(path):
        text = (repo_root / path).read_text(encoding="utf-8")
        return json.loads(re.search(r"ORDER\s*=\s*(\[[^\]]*\])", text).group(1))

    assert _order("src/lab-app/tasks.py") == _order("app/kernel/tasks.py")


def test_lab_without_any_attempt_is_zero_not_null(orchestrator, stubber):
    """まだ誰も着手していないラボは `0/5`。`null`（＝分からない）とは別物である。"""
    stubber.add_response("scan", {"Items": [_lab_item(_LAB_A, "dave", 100)]}, {"TableName": ANY})
    stubber.add_response("scan", {"Items": []}, {"TableName": ANY})

    progress = _labs_of(orchestrator.list_labs(role="instructor"))[0]["progress"]

    assert progress == {
        "passed": 0,
        "total": len(orchestrator.TASK_IDS),
        "attempted": 0,
        "attempts": 0,
    }


def test_decimal_attempts_are_returned_as_int(orchestrator, stubber):
    """`attempts` は DynamoDB から `Decimal` で来る。応答に出すのは素の int。"""
    stubber.add_response("scan", {"Items": [_lab_item(_LAB_A, "alice", 100)]}, {"TableName": ANY})
    stubber.add_response(
        "scan", {"Items": [_progress_item(_LAB_A, "Q1", 3, False)]}, {"TableName": ANY}
    )

    progress = _labs_of(orchestrator.list_labs(role="instructor"))[0]["progress"]

    assert progress["attempts"] == 3
    assert not isinstance(progress["attempts"], Decimal)
    assert progress["passed"] == 0


# --- 3. 受講者の 1 件は query で引く -----------------------------------------
def test_trainee_reads_own_progress_with_query(orchestrator, stubber):
    """自分の 1 件だけを見る経路は scan を回さない（他人の行をなめない）。"""
    stubber.add_response(
        "scan",
        {"Items": [_lab_item(_LAB_A, "alice", 100), _lab_item(_LAB_B, "bob", 90)]},
        {"TableName": ANY},
    )
    # scan ではなく query が来る。来なければ Stubber がここで落ちる。
    stubber.add_response(
        "query",
        {"Items": [_progress_item(_LAB_A, "Q1", 1, True)]},
        # Stubber は条件式が文字列へ展開される前に検証するので、ここに届くのは
        # TableName と条件オブジェクトの 2 つだけである。
        {"TableName": ANY, "KeyConditionExpression": ANY},
    )

    labs = _labs_of(orchestrator.list_labs(role="trainee", only_lab_id=_LAB_A))

    assert len(labs) == 1
    assert labs[0]["progress"]["passed"] == 1
    # 受講者には配布コードを出さない（既存の約束を崩していないことの確認）。
    assert "code" not in labs[0]
    stubber.assert_no_pending_responses()


# --- 4. 進捗が読めなくても一覧は返る -----------------------------------------
def test_list_survives_when_progress_cannot_be_read(orchestrator, stubber):
    """進捗の読みが落ちても、一覧と操作の手段は残る。`progress` は `null`。"""
    stubber.add_response("scan", {"Items": [_lab_item(_LAB_A, "alice", 100)]}, {"TableName": ANY})
    stubber.add_client_error("scan", service_error_code="InternalServerError")

    labs = _labs_of(orchestrator.list_labs(role="instructor"))

    assert len(labs) == 1
    assert labs[0]["progress"] is None
    # 一覧そのものは無傷である（停止 / 再開 / 削除は labId があれば打てる）。
    assert labs[0]["labId"] == _LAB_A
    assert labs[0]["state"] == "RUNNING"


def test_unreadable_progress_is_null_not_zero(orchestrator, stubber):
    """`null`（分からない）を `0`（誰も着手していない）に化けさせない。"""
    stubber.add_response("scan", {"Items": [_lab_item(_LAB_A, "alice", 100)]}, {"TableName": ANY})
    stubber.add_client_error("scan", service_error_code="ProvisionedThroughputExceededException")

    progress = _labs_of(orchestrator.list_labs(role="instructor"))[0]["progress"]

    assert progress is None
    assert progress != {"passed": 0, "total": len(orchestrator.TASK_IDS), "attempted": 0, "attempts": 0}


def test_orchestrator_may_scan_the_progress_table():
    """講師の一覧が進捗表を Scan できる IAM 権限があること。

    2026-10-22 の実機で踏んだ。`Query` だけ許可されていて `Scan` が無く、受講者の
    1 件は読めるのに講師の一覧だけが読めなかった。読めなくても一覧は返す作りなので、
    **権限不足はエラーにならず画面の `-` としてだけ現れる**。単体テストは boto3 を
    モックするので IAM には触れず、この抜けを素通りする。だから設定そのものを見る。
    """
    import re
    from pathlib import Path

    main_tf = (
        Path(__file__).resolve().parents[2] / "verify" / "main.tf"
    ).read_text(encoding="utf-8")

    # orchestrator の ProgressLedger ステートメントを切り出す。
    block = re.search(
        r'sid\s*=\s*"ProgressLedger".*?resources\s*=\s*\[aws_dynamodb_table\.progress\.arn\]',
        main_tf,
        re.S,
    )
    assert block, "ProgressLedger のステートメントが見つからない"
    for action in ("dynamodb:Scan", "dynamodb:Query", "dynamodb:UpdateItem"):
        assert f'"{action}"' in block.group(0), f"{action} が許可されていない"


# --- 5. 進捗が読めなかったことを黙らない -------------------------------------
def test_unreadable_progress_raises_a_flag_in_the_response(orchestrator, stubber):
    """進捗が読めなかったら、応答に `progressUnavailable` を立てる。

    行ごとの `progress: null` だけだと画面には `-` が並ぶだけで、「壊れている」とは
    読めない。2026-10-22 の実機で IAM に Scan が無いまま `-` が並び、誰も気づかずに
    進む状態を踏んだ。一覧も操作も生きているので 5xx にはせず、旗で言う。
    """
    stubber.add_response("scan", {"Items": [_lab_item(_LAB_A, "alice", 100)]}, {"TableName": ANY})
    stubber.add_client_error("scan", service_error_code="AccessDeniedException")

    response = orchestrator.list_labs(role="instructor")
    body = json.loads(response["body"])

    assert body["progressUnavailable"] is True
    # 一覧と操作の手段は無傷のまま。
    assert body["labs"][0]["labId"] == _LAB_A
    assert body["labs"][0]["progress"] is None


def test_readable_progress_raises_no_flag(orchestrator, stubber):
    """読めたときは旗を立てない。常に立っていると告知が意味を失う。"""
    stubber.add_response("scan", {"Items": [_lab_item(_LAB_A, "alice", 100)]}, {"TableName": ANY})
    stubber.add_response("scan", {"Items": []}, {"TableName": ANY})

    body = json.loads(orchestrator.list_labs(role="instructor")["body"])

    assert "progressUnavailable" not in body


def test_instructor_view_announces_unreadable_progress():
    """画面が旗を読んで告知すること。応答に出すだけでは人の目に入らない。"""
    import re
    from pathlib import Path

    html = (
        Path(__file__).resolve().parents[2] / "src" / "orchestrator" / "index.html"
    ).read_text(encoding="utf-8")

    assert "data.progressUnavailable" in html
    assert 'id="labs-warning"' in html
    # 操作の失敗(labs-error)と同じ枠に出さない。原因の切り分けが混ざるため。
    assert "function showLabsWarning(" in html
    assert re.search(r"showLabsWarning\([^)]*進捗を取得できませんでした", html)
    # 読めなかったセルにも理由を持たせる（`-` だけだと 0 件と見分けが付かない）。
    assert 'title="進捗を取得できませんでした"' in html
