# ---------------------------------------------------------------------------
# Lambda authorizer(REQUEST型)。HTTP APIの /labs* 全ルートに付与する。
#
# X-Lab-Code ヘッダを codes台帳(DynamoDB)で引き、有効なら role と labId(trainee/kernel時)
# を context に載せて返す。ルート×roleの最終認可は orchestrator 側で行う(HTTP APIの
# authorizerはルート単位のrole出し分けを持たないため)。
#
# ここが判定するのは「その配布コードが有効か」までで、既存経路の許可リストには
# 手を入れない。許可リストに載らない役割を拒む既定の構造がそのまま働くので、
# kernel を値域に足しても既存6経路(一覧・払い出し・削除・中断・再開・トークン発行)は
# すべて拒まれる(ADR-010・BR3.5)。
#
# authorizer_result_ttl_in_seconds = 0 のため、codes台帳から行を消す/revoked=true に
# すると次リクエストで即座に弾ける。
# ---------------------------------------------------------------------------
# hashlib は監査ログの `actor`(提示された配布コードの sha256 先頭 8 文字)を作るため
# である(ADR-016・BR3.2)。旧 HMAC チケット方式とは無関係で、あの方式の残骸は U1 が
# FR3.1 で除去済み。
import hashlib
import json
import os
from datetime import datetime, timezone

import boto3

dynamodb = boto3.resource("dynamodb")
codes_table = dynamodb.Table(os.environ["CODES_TABLE"])


def handler(event, context):
    # ヘッダ名は小文字化されて届く(HTTP APIの仕様)。
    headers = event.get("headers", {}) or {}
    code = headers.get("x-lab-code")
    # 誰の操作かを示す値。拒否の記録だけが使う(BR5.4)。提示されたコードは台帳に行が
    # 無くてもハッシュできるので、not_found の拒否でもハッシュ部が埋まる。
    actor = _actor(event)
    if not code:
        # ヘッダそのものが無いので actor のハッシュ部は `-` になる(BR3.4)。
        return _deny("not_found", actor=actor)

    item = codes_table.get_item(Key={"code": code}).get("Item")
    # 現行は `item is None or item.get("revoked")` の 1 文だった。拒否理由を
    # not_found と revoked に分けるために 2 つに割った(BR5.4)。判定の結果
    # (どちらも拒否)は変えていない。`item is None` を先に見るのは、None に対して
    # `.get` を呼ばせないため。
    if item is None:
        return _deny("not_found", actor=actor)
    if item.get("revoked"):
        return _deny(
            "revoked", role=item.get("role"), lab_id=item.get("labId"), actor=actor
        )

    # 役割の値域は 3 つ。kernel は MicroVM が制御プレーンへ報告するときの資格情報で、
    # 人の役割と機械の資格情報を同じ値域に並べる(ADR-010)。値域外は拒む(BR3.3)。
    role = item.get("role")
    if role not in ("instructor", "trainee", "kernel"):
        # 値域外だった値そのものを role に入れる(BR5.5)。何が値域外だったかが
        # 分からないと、調査に台帳の目視が要る。この値は配布コードではないので
        # 秘匿値に当たらない。
        return _deny(
            "role_out_of_domain", role=role, lab_id=item.get("labId"), actor=actor
        )

    # trainee と kernel はどのラボに属するかが決まっていないと意味を持たないので
    # labId を必須にする。instructor は特定のラボに属さないので持たない(BR3.3)。
    if role in ("trainee", "kernel") and not item.get("labId"):
        return _deny("missing_lab_id", role=role, actor=actor)

    ctx = {"role": role}
    if item.get("labId"):
        # context の値は文字列に統一する(数値/Noneを避ける)。
        ctx["labId"] = str(item["labId"])

    # 通した経路では記録を出さない(BR5.4・NFR-U4-P2・NFR-U4-SC4)。出すと出力行数が
    # リクエスト数に比例し、保持期間 90 日の取り込み量が読めなくなる。
    return {"isAuthorized": True, "context": ctx}


def _deny(reason, *, role=None, lab_id=None, actor):
    """拒否の理由を 4 分類で記録してから拒む(BR5.4・BR4.3)。

    提示されたコードの値そのものは記録しない。`actor` のハッシュで指す(BR4.3)。
    何が拒否されたかは `deny_reason` で分かる。

    `action` は操作名のまま(`authorize`)据え置き、拒否は `outcome` で表す(BR2.2)。
    """
    _audit(
        "authorize",
        role=role,
        lab_id=lab_id,
        actor=actor,
        outcome="denied",
        deny_reason=reason,
    )
    # enable_simple_responses = true のため、真偽のみ返せばAPI Gatewayが拒む。
    # **返るのは 403 であって 401 ではない**(2026-10-22 の実機で確認)。簡易応答で
    # isAuthorized:false を返したときの API Gateway の既定が 403 だからで、401 を
    # 返させたいなら enable_simple_responses = false にしてここで応答を組む必要がある
    # (設計判断なので別 Unit)。
    #
    # なお上の `if not code:` の枝は実機では到達しない。main.tf が
    # identity_sources = ["$request.header.X-Lab-Code"] を宣言しており、HTTP API は
    # **宣言した identity source が欠けたリクエストを authorizer を呼ばずに 401 で弾く**。
    # 401 が返るのはこの経路だけである。
    return {"isAuthorized": False}


# --- 監査ログ(FR4.1・契約 C6) ------------------------------------------------
# `src/orchestrator/index.py` と `src/reaper/index.py` にも同じ名前の関数があるが、
# **別実装で共有しない**(ADR-017)。archive_file が src/<name> ディレクトリ単位で zip を
# 固めるので、モジュールを越えた共有の実体(共通モジュール・Lambda layer)は作れない。


def _audit(action, *, role, lab_id, actor, outcome, **extra):
    """契約 C6 の必須 5 キー + outcome を 1 行の JSON で出す(BR1.1・BR1.2)。

    値が特定できないキーには None を入れ、キー自体は省かない(BR1.2)。`logging` を
    使わないのは、Lambda の既定フォーマッタが前置を足して 1 行が純粋な JSON でなくなり、
    U7 が書く filter-log-events の `$.labId` 参照が効かなくなるため(Q4=A)。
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


def _actor(event):
    """誰の操作かを示す値を作る(ADR-016・BR3.1〜BR3.4)。

    `<提示された配布コードの sha256 先頭 8 文字>/<API Gateway の requestId>` の 2 部構成。
    提示された値そのものは出さない(BR4.3)。塩は入れない — 受容した理由は
    nfr-requirements/security-requirements.md の「受容したリスク」(NFR-U4-S5)に書いた。

    取れない部分は `-` にし、`actor` 全体を None にはしない(BR3.4)。契約 C6 が `actor` を
    string(null 不可)としているため。
    """
    code = (event.get("headers") or {}).get("x-lab-code")
    digest = hashlib.sha256(code.encode()).hexdigest()[:8] if code else "-"
    request_id = (event.get("requestContext") or {}).get("requestId") or "-"
    return f"{digest}/{request_id}"
