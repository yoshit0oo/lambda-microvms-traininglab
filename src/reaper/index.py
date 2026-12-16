import json
import os
import time
from datetime import datetime, timezone

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

microvm = boto3.client("lambda-microvms")
dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(os.environ["TABLE_NAME"])
# 配布コード台帳と進捗台帳。どちらもこの Lambda は所有しておらず、できるのは
# 行の削除(と progress の labId 配下の問い合わせ)だけ(ADR-013・BR5.1・BR5.3)。
# 属性を書く経路はこのファイルに 1 つも作らない。IAM 側も UpdateItem / PutItem を
# 持たないので、約束と権限の 2 重で縛る。
codes_table = dynamodb.Table(os.environ["CODES_TABLE"])
progress_table = dynamodb.Table(os.environ["PROGRESS_TABLE"])


def handler(event, context):
    now = int(time.time())
    ledger = _scan_all()
    actual_states = _list_actual_states()

    # 1 周期の結果。消した件数は対象ごとの内訳で持ち、掃除したラボ台数は経路ごとに
    # 分ける(BR4.2・NFR-U5-O1・O4)。この値をログ 1 行の形にするのは U4 の範囲で、
    # 数える側がここ。
    #
    # malformed は、microvmId が無い・空・null の行(台帳のごみ)を消した台数。ごみの行の
    # 判定は ttl の判定より前にあるので、expired・orphaned とは重ならない。
    deleted = {"labs": 0, "codes": 0, "progress": 0}
    teardown_labs = {"expired": 0, "orphaned": 0, "malformed": 0}
    reconciled_labs = 0
    failed_labs = []

    for item in ledger:
        # labId は表の鍵なので必ずある。get にしておくのは、ここで例外を出すと囲みの
        # 外で周期全体が止まるため。ほかの項目はすべて下の囲みの中で読む。
        lab_id = item.get("labId")

        # 1 ラボ分をここで囲む(BR4.1)。囲まないと 1 件の失敗で関数ごと落ち、走査順の
        # 後ろにあるラボはその周期では掃除されない。走査順は labs 表の走査の順なので、
        # どのラボが巻き込まれるかは制御できない。
        #
        # 行の項目を読むところもすべてこの中に置く。以前は囲みの手前で microvmId を
        # 読んでおり、microvmId の無い行が 1 件あるだけで KeyError が周期全体を止めていた。
        try:
            microvm_id = item.get("microvmId")
            if not microvm_id:
                # 台帳のごみ。消えたラボへの条件の無い更新が、labId と一部の項目だけの
                # 行を作り直した名残である。実体を指す手がかりが無いので MicroVM には
                # 触れず、ふつうの掃除と同じ codes → progress → labs の順で消す。ttl の
                # 判定より前に置くのは、ごみの行には ttl も無いからで、後に置くと ttl が
                # 読めない失敗として毎周期 failedLabs に載り続け、いつまでも消えない。
                # 消す途中で失敗したら labs 行は残り、次の周期でやり直す。
                _teardown_lab(item, deleted)
                teardown_labs["malformed"] += 1
                continue

            # ttl超過ラボの掃除(8時間=running+suspended合計の上限を台帳側からも強制する)
            if item["ttl"] < now:
                # 実体が残っていれば先に終了させる(BR3.4)。終了に失敗したら台帳へ
                # 進まない。台帳から消えた MicroVM が走り続けると、秒課金が止まらない
                # まま追跡手段(labs 行)も失われる(NFR5.1)。
                if microvm_id in actual_states:
                    try:
                        microvm.terminate_microvm(microvmIdentifier=microvm_id)
                    except Exception as exc:
                        raise _TeardownStepError("microvm", type(exc).__name__) from exc
                _teardown_lab(item, deleted)
                teardown_labs["expired"] += 1
                continue

            # 自己修復: idle-policyによる自動suspend・突然死など、台帳に通知されない
            # 状態変化をlist-microvmsの実態で上書きする。
            actual_state = actual_states.get(microvm_id)
            if actual_state is None:
                # 実体が既に存在しない(想定外の終了・手動削除など) → 3 種をまとめて
                # 消して整合させる(BR1.2)。labs 行だけを消すと、残った codes 行と
                # progress 行への到達手段(code / kernelCode / labId)が同時に失われる。
                # MicroVM の終了は要らない(実体が無い)。
                _teardown_lab(item, deleted)
                teardown_labs["orphaned"] += 1
            elif actual_state != item["state"]:
                # 実体があって state だけが違うラボは稼働中である。ここで掃除を
                # 起こすと、受講者が作業している最中に資格情報と進捗が消える
                # (BR4.4・NFR-U5-R3)。上書きするのは labs 行の state だけ。
                if _overwrite_state(lab_id, item["state"], actual_state):
                    reconciled_labs += 1
        except Exception as exc:
            # 失敗として数え、走査を止めずに次のラボへ進む(BR4.1)。
            # labs 行は残っているので、ttl 超過なら次の周期の判定が再び真になり、
            # 同じラボがもう一度拾われる(BR4.3)。再試行の置き場は作らない
            # (台帳の labs 行が残っていること自体が「まだ掃除されていない」の印)。
            failed_labs.append(_failure_record(lab_id, exc))

    result = {
        "deleted": deleted,
        "teardownLabs": teardown_labs,
        "reconciledLabs": reconciled_labs,
        "failedLabs": failed_labs,
        "ledgerSize": len(ledger),
    }

    # 1 周期につき記録を 1 行(BR5.6・NFR-U4-SC3)。**走査ループの外** に置く。中に置くと
    # ラボ台数に比例して行が増える。戻り値の dict を ** で展開するので、キー名は
    # 自動的に U5 が決めた形(deleted / teardownLabs / reconciledLabs / failedLabs /
    # ledgerSize)になり、名前が 2 系統に分かれる余地が構造的に無い(BR5.7)。
    #
    # outcome は常に ok。1 ラボの掃除が失敗しても周期そのものは成功し、失敗したラボは
    # failedLabs に入るだけである(BR4.1・NFR-U4-R6)。
    #
    # role と labId は null。1 周期で複数ラボを扱うので特定できないが、キー自体は
    # 省かない(BR1.2)。
    _audit(
        "reap",
        role=None,
        lab_id=None,
        actor=_reap_actor(context),
        outcome="ok",
        **result,
    )
    return result


# --- 監査ログ(FR4.1・契約 C6) ------------------------------------------------
# `src/orchestrator/index.py` と `src/authorizer/index.py` にも同じ名前の関数があるが、
# **別実装で共有しない**(ADR-017)。archive_file が src/<name> ディレクトリ単位で zip を
# 固めるので、モジュールを越えた共有の実体(共通モジュール・Lambda layer)は作れない。
#
# このモジュールだけ hashlib を持たない。reaper は配布コードを扱わないので actor の
# ハッシュ部は `-` で固定になる(BR3.5)。


def _audit(action, *, role, lab_id, actor, outcome, **extra):
    """契約 C6 の必須 5 キー + outcome を 1 行の JSON で出す(BR1.1・BR1.2)。

    値が特定できないキーには None を入れ、キー自体は省かない(BR1.2)。`logging` を
    使わないのは、Lambda の既定フォーマッタが前置を足して 1 行が純粋な JSON でなくなり、
    U7 が書く filter-log-events の `$.labId` 参照が効かなくなるため(Q4=A)。

    渡す値は素の型に限る(NFR-U4-P5)。`deleted` ほかの件数は上の走査が数えた int で、
    台帳から読んだ値(Decimal を含みうる)は渡していない。`failedLabs` の各要素も
    `_failure_record` が組んだ文字列 3 つだけである。
    """
    line = {
        "time": datetime.now(timezone.utc).isoformat(),
        "action": action,
        "role": role,
        "labId": lab_id,
        "actor": actor,
        "outcome": outcome,
    }
    line.update(extra)
    print(json.dumps(line, ensure_ascii=False))


def _reap_actor(context):
    """周期を識別する値。`-/<Lambda の aws_request_id>` の形(BR3.5)。

    配布コードも API Gateway の requestId も持たないのでハッシュ部は `-` で固定になる。
    実行文脈が無い呼び出し(ローカルの足場・単体テスト)では requestId 部も `-` にする
    — 取れない部分は `-` にし、`actor` 全体を None にはしない(BR3.4)。
    """
    return f"-/{getattr(context, 'aws_request_id', None) or '-'}"


class _TeardownStepError(Exception):
    """掃除のどの操作で失敗したかを運ぶための内部の例外。

    失敗の記録に残すのは labId・操作名・例外のクラス名の 3 つだけなので、
    呼び出し元へ渡すのも「操作名」と「元の例外のクラス名」に限る。例外の
    メッセージ・response の中身・トレースバックは持たせない(NFR-U5-S1)。
    """

    def __init__(self, step: str, error_name: str) -> None:
        super().__init__(step)
        self.step = step
        self.error_name = error_name


def _overwrite_state(lab_id, scanned_state, actual_state):
    """labs 行の state を実体の値で上書きする。書いたら True、見送ったら False を返す。

    書くのは「行があり、state が周期の初めに読んだ値のまま」のときだけである。条件が
    無いと 2 つの害がある。1 つは、走査の後に講師がラボを消していたとき、更新が labId
    と state だけの行(台帳のごみ)を作り直すこと。もう 1 つは、走査の後に講師が再開して
    RUNNING にしたラボを、周期の初めに見た実体の状態で上書きして戻してしまうこと。

    条件が成り立たない(`ConditionalCheckFailedException`)ときは何も書かず、失敗にも
    上書きにも数えない。行が消えたか、誰かが新しい state を書いたかのどちらかで、どちらも
    正しい動きである。次の周期で実体と比べ直す。読んだ値は結果整合の Scan のものなので、
    古い値のせいで上書きを見送ることがあるが、見送りは安全な側に倒れる。

    ほかの失敗は今までどおり操作名 labs の失敗として上げる。
    """
    try:
        table.update_item(
            Key={"labId": lab_id},
            UpdateExpression="SET #s = :s",
            ConditionExpression="attribute_exists(labId) AND #s = :scanned",
            ExpressionAttributeNames={"#s": "state"},
            ExpressionAttributeValues={":s": actual_state, ":scanned": scanned_state},
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise _TeardownStepError("labs", type(exc).__name__) from exc
    except Exception as exc:
        raise _TeardownStepError("labs", type(exc).__name__) from exc
    return True


def _teardown_lab(item, deleted):
    """1 ラボ分の台帳を掃除する。順番は codes → progress → labs(BR3.1)。

    labs 行を最後に回すのは、その行が到達手段そのものだから。code と kernelCode を
    失うと codes 行のキーが分からなくなり、labId を失うと progress 行を集められない。
    先に消すと、残った行を取り返す経路が無い。

    途中で失敗したら labs 行を消さずに `_TeardownStepError` を上げる(BR3.2)。

    **`src/orchestrator/index.py` の掃除とコードを共有しない**(nfr-design の Q1=A)。
    同じ手順を 2 本の Lambda にそれぞれ書く。共有の層(layer・共通モジュール)を作ると
    packaging が増え、この単位の範囲を超える。
    """
    lab_id = item["labId"]

    # 配布コード行 2 件(受講者用と MicroVM 用)。codes 表のキーは code 1 本で labId の
    # 索引が無いので、到達手段は labs 行の code / kernelCode の 2 属性だけ(BR2.1)。
    # 属性が欠けている 1 件は飛ばして残りを続ける(BR2.3)。
    try:
        for attribute in ("code", "kernelCode"):
            value = item.get(attribute)
            if value:
                codes_table.delete_item(Key={"code": value})
                deleted["codes"] += 1
    except Exception as exc:
        raise _TeardownStepError("codes", type(exc).__name__) from exc

    # labId 配下の進捗行。集めてから 1 行ずつ消す(BR1.3)。一括削除は契約 C3 が
    # reaper に許した動作(Query と DeleteItem)に無いので使わない。
    try:
        deleted["progress"] += _delete_progress_rows(lab_id)
    except Exception as exc:
        raise _TeardownStepError("progress", type(exc).__name__) from exc

    # ここまで全部消せて初めて labs 行を消す。
    try:
        table.delete_item(Key={"labId": lab_id})
        deleted["labs"] += 1
    except Exception as exc:
        raise _TeardownStepError("labs", type(exc).__name__) from exc


def _delete_progress_rows(lab_id):
    """labId 配下の進捗行を集めてから 1 行ずつ消し、消した件数を返す(BR1.3)。

    ProjectionExpression でキーの 2 属性だけを取るのは、削除に要るのがそれだけで、
    採点結果の中身を読む必要が無いため。掃除の文脈では値を読まない・書かない(BR5.4)。
    """
    deleted = 0
    kwargs = {
        "KeyConditionExpression": Key("labId").eq(lab_id),
        "ProjectionExpression": "labId, taskId",
    }
    while True:
        res = progress_table.query(**kwargs)
        for row in res.get("Items", []):
            progress_table.delete_item(
                Key={"labId": row["labId"], "taskId": row["taskId"]}
            )
            deleted += 1
        last_key = res.get("LastEvaluatedKey")
        if not last_key:
            return deleted
        kwargs["ExclusiveStartKey"] = last_key


def _failure_record(lab_id, exc):
    """失敗した 1 ラボについて残す 3 つ(nfr-design/security-design.md)。

    labId・失敗した操作名・例外のクラス名まで。例外のメッセージ・response の中身・
    トレースバックは載せない。boto3 の例外メッセージには操作の対象(表名・キー値)が
    含まれることがあり、キー値は配布コードそのものである(NFR-U5-S1)。

    操作名は microvm / codes / progress / labs の 4 値に固定する。自由文字列にすると
    周期ごとに表記が揺れ、ログの検索式(U7 が書く)が当たらなくなる。終了・掃除・
    state の上書きはいずれも操作名を付けて上げているので、ここへ来る素の例外は
    AWS を呼ぶ前の段階(台帳の行の形が想定と違う等)しかない。台帳の掃除へ進む前という
    意味で microvm に寄せる。
    """
    if isinstance(exc, _TeardownStepError):
        return {"labId": lab_id, "step": exc.step, "error": exc.error_name}
    return {"labId": lab_id, "step": "microvm", "error": type(exc).__name__}


def _scan_all():
    items = []
    kwargs = {}
    while True:
        res = table.scan(**kwargs)
        items.extend(res.get("Items", []))
        if "LastEvaluatedKey" not in res:
            return items
        kwargs["ExclusiveStartKey"] = res["LastEvaluatedKey"]


def _list_actual_states():
    states = {}
    kwargs = {}
    while True:
        res = microvm.list_microvms(**kwargs)
        for entry in res.get("items", []):
            states[entry["microvmId"]] = entry["state"]
        token = res.get("nextToken")
        if not token:
            return states
        kwargs["nextToken"] = token
