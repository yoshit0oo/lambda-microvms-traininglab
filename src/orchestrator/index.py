# hashlib は **旧 HMAC チケット方式の残骸ではない**。あの方式の残骸は U1 が FR3.1 で
# 除去済みで（`src/` に ws_ticket / wsSecret / TICKET_EXPIRATION は 0 件）、ここで改めて
# 入れるのは監査ログの `actor` — 配布コードの sha256 の 16 進先頭 8 文字 — を作るため
# である(ADR-016・BR3.2)。FR3.6 の grep は語そのものを見るので抵触しないが、読み手が
# 「旧方式が戻った」と誤読しうるため目的をここに残す。
import hashlib
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

# クライアント名は "lambda-microvms"（"lambda" ではない）。
# 出典: https://docs.aws.amazon.com/lambda/latest/dg/microvms-launching.html のPython SDK例
microvm = boto3.client("lambda-microvms")
dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(os.environ["TABLE_NAME"])
# 配布コード台帳。払い出し時に 1 ラボあたり 2 行(受講者用の trainee と MicroVM 用の
# kernel)を登録し、削除時に消す。属性を書くのはこの Lambda だけで、authorizer は読む
# だけ(ADR-008)。
codes_table = dynamodb.Table(os.environ["CODES_TABLE"])

# 進捗台帳(progress 表)。採点報告の受け口だけが使う。
#
# **既存の `dynamodb` resource とは別に作る**。既存 6 経路(一覧・払い出し・削除・中断・
# 再開・トークン発行)の粘り方を変えないためで、上の resource には手を入れない
# (nfr-design/reliability-design.md の「NFR-U2-R3 からの逸脱」)。
#
# 値の意味:
#   connect_timeout=1 / read_timeout=2 -> 受け口 1 件の最悪を約 3.0 秒に収める
#                                         (NFR-U2-P2 の 3 秒)。既定は 60 秒 / 60 秒。
#   retries={"total_max_attempts": 1}  -> 1 回だけ試す(再送しない)。
#
# `max_attempts` ではなく `total_max_attempts` を使う理由: botocore の既定のリトライ
# モード(legacy)では、client 側に渡す `max_attempts` は **リトライの回数** として
# 解釈され、内部の総試行回数には 1 が足される。つまり `max_attempts: 1` は 2 回試行
# になり、最悪およそ 6.05 秒(3 秒 + 待機 0.05 秒 + 3 秒)かかって 3 秒の線を超える。
# `total_max_attempts` は書いた数がそのまま総試行回数になる。
#
# 受け口からリトライを外しても再送の経路は失われない。書き込みが失敗すれば受け口は
# 5xx を返し、送る側が retryable=true を得て、U3 が再送する(NFR-U2-R5)。
_PROGRESS_CLIENT_CONFIG = Config(
    connect_timeout=1,
    read_timeout=2,
    retries={"total_max_attempts": 1},
)
progress_dynamodb = boto3.resource("dynamodb", config=_PROGRESS_CLIENT_CONFIG)
progress_table = progress_dynamodb.Table(os.environ["PROGRESS_TABLE"])

# 一覧に相乗りさせる進捗の **読み出し専用** のハンドル。上の受け口(progress_table)とは
# 別に持つ。受け口の config は「3 秒で諦めて 5xx を返し、MicroVM に再送させる」ための
# 値で、一覧の読みはその逆(諦めずに既定の粘りで読む)でよいため、既存 6 経路と同じ
# `dynamodb` resource から取る。
progress_list_table = dynamodb.Table(os.environ["PROGRESS_TABLE"])

# 進捗バーの分母。並びの正本は `src/lab-app/tasks.py` の `ORDER` ただ 1 つで、ここには
# 書き写さない。
#
# orchestrator から tasks.py を import できないのは、archive_file が src/<name>
# ディレクトリ単位で zip を固めるからで(ADR-017 と同じ事情)、課題定義は MicroVM
# イメージ側の別 zip にしか入らない。両方のファイルを見られるのは Terraform だけなので、
# verify/main.tf の local.task_ids が ORDER を読み出してこの環境変数に渡す。
#
# 他の必須の環境変数と同じく、無ければ import の時点で落とす。既定値を置くと、渡し忘れた
# ときに「分母だけ古い並び」で動き続けて誰も気づかない。
TASK_IDS = tuple(t for t in os.environ["TASK_IDS"].split(",") if t)

IMAGE_IDENTIFIER = os.environ["IMAGE_IDENTIFIER"]
EXECUTION_ROLE_ARN = os.environ["EXECUTION_ROLE_ARN"]
INGRESS_CONNECTOR_ARN = os.environ["INGRESS_CONNECTOR_ARN"]
EGRESS_CONNECTOR_ARN = os.environ["EGRESS_CONNECTOR_ARN"]

# フロントSPAは同一オリジン(GET /)で配信され、/labs* も同一APIのため、SPAは相対URLで呼べる。
# 一方 MicroVM は制御プレーンの外にいるので絶対URLが要る。この値が空だと MicroVM は
# 報告の送り先を持てないため、払い出しは MicroVM を起動する前に失敗させる(BR1.2)。
API_ENDPOINT = os.environ.get("API_ENDPOINT", "")

# 8時間 = running+suspended合計の上限（--maximum-duration-in-seconds、公式上限28800秒）
MAX_DURATION_SECONDS = 28800
# 15分トラフィックが無いと自動suspend
IDLE_MAX_SECONDS = 900
# create-microvm-auth-tokenのexpirationInMinutesは60分が上限
TOKEN_EXPIRATION_MINUTES = 60
WAIT_TIMEOUT_SECONDS = 20
WAIT_INTERVAL_SECONDS = 2
# POST /admin/init の通信の上限。
INIT_TIMEOUT_SECONDS = 10
# 後始末(MicroVM の終了要求 1 回)に見込む余裕。実測ではない暫定値で、実機 VERIFY の
# 観測で改訂しうる(nfr-design/performance-design.md)。
TEARDOWN_MARGIN_SECONDS = 5

# 払い出しが失敗した段階と、講師へ返す応答コードの対応(nfr-design/reliability-design.md)。
# いずれも 5xx で、成功として返さない(BR5.5)。段階そのものは応答の本文に載せない。
INIT_FAILURE_STATUS = {
    # 制御プレーンの所在が空。環境の設定の誤りで、講師が直せるものではない。
    "unset": 500,
    # MicroVM の起動要求そのものが失敗。下流が応じなかった。
    "provision-failed": 502,
    # RUNNING に到達しない。下流が時間内に応じなかった。
    "provision-timeout": 504,
    # この Lambda の残り時間が初期化と後始末に足りない。1 台ずつ呼び直せば通る。
    "insufficient-time": 503,
    # 初期化が成功と認められない(2xx でない / 本文が読めない / controlPlaneReady が真でない)。
    "rejected": 502,
    # 初期化が届かない(通信の失敗)。
    "unreachable": 502,
}


class InitFailure(Exception):
    """払い出しの失敗。型は 1 つで、どの段階で失敗したかは属性で表す(Q2=B)。

    6 値に対して 6 つの例外型を足すのはこの変更の大きさに対して重く、後始末の側で
    メッセージの文字列を見て段階を判定する形はメッセージを変えただけで壊れる。

    `detail` には段階ごとの補足(HTTP の状態コード等)だけを入れ、**応答の body は
    入れない**。秘匿値が例外のメッセージ経由で漏れる筋道を塞ぐため(NFR-U1-S2)。
    """

    def __init__(self, stage: str, detail: str = "") -> None:
        super().__init__(f"init failed at {stage}" + (f": {detail}" if detail else ""))
        self.stage = stage
        self.detail = detail


# フロントSPAは1ファイル(index.html。JS/CSSインライン)。コールドスタート時に一度だけ読む。
_INDEX_HTML_PATH = os.path.join(os.path.dirname(__file__), "index.html")
with open(_INDEX_HTML_PATH, encoding="utf-8") as f:
    INDEX_HTML = f.read()


# --- 監査ログ(FR4.1・FR4.2・契約 C6) ----------------------------------------
# 記録は 1 行 1 オブジェクトの JSON を print で標準出力へ書く(BR1.1)。logging を使わない
# のは、Lambda の既定フォーマッタが "[INFO] <時刻> RequestId: ..." を前置して 1 行が
# 純粋な JSON でなくなり、U7 が書く filter-log-events の `$.labId` 参照が効かなくなる
# ためである(nfr-requirements/tech-stack-decisions.md の Q4=A)。
#
# **3 ハンドラで共有しない**(ADR-017)。archive_file が src/<name> ディレクトリ単位で zip を
# 固めるので、モジュールを越えた共有の実体(共通モジュール・Lambda layer)はそもそも
# 作れない。src/authorizer と src/reaper にも同じ名前の別実装を置く。


def _audit(action, *, role, lab_id, actor, outcome, **extra):
    """契約 C6 の必須 5 キー + outcome を 1 行の JSON で出す(BR1.1・BR1.2)。

    値が特定できないキーには None を入れ、**キー自体は省かない**(BR1.2)。行によって
    キーの数が変わると、消費側(U7 の式・単体テスト)が必須キーの存在を前提にできない。

    `time` は既存の `_now_iso8601()` を **流用しない**(BR1.3)。あちらは「受け口が報告を
    受理した時刻」という別の意味を持つ関数で、流用すると 1 つの関数が 2 つの意味を持つ。

    例外オブジェクトは受け取らない。失敗の行の `error` には呼び出し側が
    `type(exc).__name__` だけを入れて渡す(BR4.2)。ここで例外を握ると、将来 `str(exc)` を
    足す変更が 1 か所で全経路に効いてしまう。

    `ensure_ascii=False` は、日本語を含む値が \\uXXXX に展開されて filter-log-events の
    式で引けなくなるのを避けるため。

    渡す値は素の型(str / int / bool / None とそれらの dict・list)に限る
    (NFR-U4-P5・NFR-U4-R3)。台帳から読んだ値は Decimal を含みうるので直接渡さない。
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

    `<配布コードの sha256 先頭 8 文字>/<API Gateway の requestId>` の 2 部構成。配布コードの
    値そのものは記録に出さない(BR4.1)。authorizer の context 経由で受け取る形は採らない
    — context の形(role と labId の 2 値)を変えると CodeAuthorizer の責務が広がる(BR3.3)。

    **塩を入れないのは意図した選択**である。配布コードは `lab-` + 6 桁の 16 進で探索空間が
    小さく、ログを読める人はハッシュから値を総当たりで復元できる。受容した理由は
    nfr-requirements/security-requirements.md の「受容したリスク」(NFR-U4-S5)に書いた。

    取れない部分は `-` にし、`actor` 全体を None にはしない(BR3.4)。契約 C6 が `actor` を
    string(null 不可)としているため。
    """
    code = (event.get("headers") or {}).get("x-lab-code")
    digest = hashlib.sha256(code.encode()).hexdigest()[:8] if code else "-"
    request_id = (event.get("requestContext") or {}).get("requestId") or "-"
    return f"{digest}/{request_id}"


# 操作の関数(delete_lab ほか)が handler を経由せず呼ばれたときの `actor` の既定値。
# ローカルの足場や単体テストからの直接呼び出しがこれにあたる。両方の部分が取れない
# ので `-` を 2 つ並べた形になる(BR3.4)。
_ACTOR_UNKNOWN = "-/-"


def handler(event, context):
    # 制御プレーン(このLambda)はフロントSPA配信とラボのライフサイクル操作・トークン
    # 発行だけを扱う。教材アプリの操作はここを経由させず、クライアントが/tokenで
    # 受け取ったendpoint+tokenでMicroVMへ直接つなぐ(制御プレーン/データプレーン分離)。
    # 認可の最終判断はここで行う(authorizerはコードが有効かだけ判定しrole/labIdを
    # contextに載せる)。
    method = event["requestContext"]["http"]["method"]
    raw_path = event["rawPath"]
    lab_id = (event.get("pathParameters") or {}).get("labId")

    if method == "GET" and raw_path == "/":
        return serve_index()

    role, caller_lab_id = _auth_context(event)
    # 誰の操作かを示す値。記録を出す経路だけが使う(BR3.1)。SPA の配信と一覧の取得には
    # 記録を出さない(BR5.2)ので、それらの経路ではこの値は使われない。
    actor = _actor(event)

    if method == "GET" and raw_path == "/labs":
        # trainee も自分の labId を知る必要があるため role 両方許可し、中身の絞り込みで
        # instructor/trainee を分ける。
        if role == "instructor":
            return list_labs(role="instructor")
        if role == "trainee":
            return list_labs(role="trainee", only_lab_id=caller_lab_id)
        return respond(403, {"error": "auth context missing"})
    if method == "POST" and raw_path == "/labs":
        if role != "instructor":
            return respond(403, {"error": "instructor role required"})
        # 実行文脈を渡すのは、初期化を送る前に「残り時間」を見るため(BR5.2 の
        # insufficient-time)。設定値ではなく実行時の情報を見る。
        return create_labs(event, context)
    if method == "POST" and raw_path.endswith("/token"):
        if not _can_touch_lab(role, caller_lab_id, lab_id):
            return respond(403, {"error": "this lab is assigned to a different user"})
        return token_lab(lab_id, role=role, actor=actor)
    if method == "POST" and raw_path.endswith("/suspend"):
        if not _can_touch_lab(role, caller_lab_id, lab_id):
            return respond(403, {"error": "this lab is assigned to a different user"})
        return suspend_lab(lab_id, role=role, actor=actor)
    if method == "POST" and raw_path.endswith("/resume"):
        if not _can_touch_lab(role, caller_lab_id, lab_id):
            return respond(403, {"error": "this lab is assigned to a different user"})
        return resume_lab(lab_id, role=role, actor=actor)
    if method == "POST" and raw_path.endswith("/progress"):
        # 採点報告の受け口。既存 6 経路と同じ Lambda・同じハンドラに同居させるが、
        # 処理は report_progress の中に閉じ、可変の状態を共有しない(NFR-U2-SC2)。
        # 判定を _can_touch_lab に委ねないのは下の _progress_lab_matches の注記のとおり。
        # role もそのまま渡す。この route は kernel の資格情報だけを通す(BR3.8)。
        return report_progress(event, role, caller_lab_id, lab_id)
    if method == "DELETE":
        if role != "instructor":
            return respond(403, {"error": "instructor role required"})
        return delete_lab(lab_id, role=role, actor=actor)
    return respond(404, {"error": "not found"})


def _auth_context(event):
    # HTTP APIのLambda authorizer(payload v2)が返した context は
    # requestContext.authorizer.lambda に入る(JWTの場合の .jwt.claims とは別)。
    authorizer = event.get("requestContext", {}).get("authorizer", {})
    ctx = authorizer.get("lambda", {}) or {}
    return ctx.get("role"), ctx.get("labId")


def _can_touch_lab(role, caller_lab_id, lab_id):
    if role == "instructor":
        return True
    if role == "trainee":
        return caller_lab_id is not None and caller_lab_id == lab_id
    return False


# --- 採点報告の受け口(FR1.3) -------------------------------------------------
# body はこの 4 項目ちょうど。欠けても増えても 400 で拒む(BR2.1)。未知の項目を黙って
# 通すと、公開エンドポイントの入力面が契約より広くなる(additionalProperties: false)。
# 書き方は src/lab-app/lab_kernel.py の admin_init(差集合で未知の項目を拾う)に揃えた。
# **同じ関数を流用するのではない** - あちらは MicroVM 側の Flask で、別 zip のため
# import できない。揃えたのは書き方だけである。
_PROGRESS_FIELDS = frozenset({"taskId", "passed", "attempts", "hintsUsed"})

# taskId は **形だけ** 見る(BR2.2)。実在する課題の一覧(tasks.ORDER)は MicroVM イメージ
# 側の src/lab-app/tasks.py にあり、この zip からは import できない。実在確認を入れると
# 課題を増やすたびに 2 か所を直す同期義務が増えるため、形の検証までに留める。
_TASK_ID_PATTERN = re.compile(r"^Q[1-9][0-9]*$")


def _progress_lab_matches(role, caller_lab_id, lab_id):
    """名乗りが報告を受ける条件を満たすか(BR3.8・BR3.2)。

    **既存の `_can_touch_lab` を流用しない。** あの関数は role が instructor でも
    trainee でもなければ False を返すので、`kernel` の正しい報告が毎回 403 になる。
    それは U1 の意図的な結果で(既存 6 経路に `kernel` を通さない)、`kernel` の枝を
    足すと既存 6 経路すべてが `kernel` を通すようになり、各経路に番人を 6 か所足す
    変更に広がる。同じ形の判定が 2 か所に並ぶことを受け入れて、変更をこの route に
    閉じる側を採った(nfr-design/security-design.md の Q3=A)。

    **role が kernel であることを確かめる(BR3.8)。** authorizer は `trainee` の行にも
    labId を context に載せる(src/authorizer/index.py の labId 必須の判定)ので、
    「context に labId がある」ことだけを条件にすると、受講者が自分の受講者用配布
    コードで MicroVM を通さずに合否を自己申告できてしまう。authorizer 側は route
    ごとの role の絞り込みをしないため、絞り込みはこの受け口が担う(契約 C2 の
    「role=kernel の行だけを通す」・ADR-010)。
    """
    if role != "kernel":
        return False
    return caller_lab_id is not None and lab_id is not None and caller_lab_id == lab_id


def _progress_body_error(payload):
    """報告の body を検証し、落ちた理由を人が読む 1 行で返す。通れば None(BR2.1〜BR2.5)。

    どの検証に落ちても 400 で、どの項目で落ちたかを機械が分岐できる形にはしない
    (契約 C2 の Q4=A)。返す文字列は人が読むためのもので、呼び手はこれで分岐しない。
    """
    if not isinstance(payload, dict):
        return "body must be a JSON object"

    missing = sorted(_PROGRESS_FIELDS - set(payload))
    if missing:
        return f"missing required fields: {', '.join(missing)}"

    unexpected = sorted(set(payload) - _PROGRESS_FIELDS)
    if unexpected:
        return f"unexpected fields: {', '.join(unexpected)}"

    task_id = payload["taskId"]
    if not isinstance(task_id, str) or not _TASK_ID_PATTERN.match(task_id):
        return "taskId must match ^Q[1-9][0-9]*$"

    attempts = payload["attempts"]
    # bool を整数として受けない。Python では True が int の派生なので、素の
    # isinstance(attempts, int) だけだと {"attempts": true} が 1 として通ってしまう。
    if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 1:
        return "attempts must be an integer of 1 or more"

    if not isinstance(payload["passed"], bool):
        return "passed must be a boolean"

    if not isinstance(payload["hintsUsed"], bool):
        return "hintsUsed must be a boolean"

    return None


def _now_iso8601():
    """受け口が報告を受理した時刻(BR3.7)。MicroVM 側の時計は使わない。

    関数に切り出してあるのは単体テストが差し替えられるようにするため。
    """
    return datetime.now(timezone.utc).isoformat()


def report_progress(event, role, caller_lab_id, lab_id):
    """1 回の採点の結果を進捗台帳に記録する(FR1.3・W2)。

    順序は「名乗りの一致 -> 入力の検証 -> UpdateItem 1 回」。外部呼び出しは台帳の
    更新 1 回だけで、codes 表も labs 表も引かない(NFR-U2-P3)。
    """
    # 1. 名乗りの一致(BR3.8・BR3.2)。どちらで落ちても台帳に読みも書きも行わない。
    #    role と labId で応答の 1 行を分けるのは、人が運用で読み分けられるようにする
    #    ためで、機械はどちらも 403 だけで分岐する(契約 C2 の Q4=A)。記録の側で
    #    reason を分けるのが NFR-U2-O7 で、その出力が下の 2 行である。
    #
    #    **この 3 経路(403 の 2 本と 400)だけが「4xx には記録を出さない」(BR5.2・
    #    nfr-design の Q3=A)の例外である。** token_lab の 404/409・suspend_lab /
    #    resume_lab / delete_lab の 404・handler の 403 は今も記録を出さない。
    #    例外をここに絞った理由は、受け口が公開エンドポイントで、拒否の痕跡が
    #    NFR-U2-O3・NFR-U2-O4・NFR-U2-O7 と AC2.3.2 に名指しされている唯一の経路
    #    だからである。
    #
    #    記録は respond() の前・progress_table に触る前に出す。この 3 経路が台帳に
    #    読みも書きもしない性質(NFR-U2-P3)は変えていない。
    #    action は成功と同じ `report_progress` のまま据え置く(BR2.1 の 9 値を広げない・
    #    BR2.2 の「成功と失敗で action を変えない」)。分けるのは outcome と
    #    reject_reason である。reject_reason はこの受け口が足す optional キーで、
    #    authorizer の deny_reason(4 値)は **流用しない** — 別のハンドラの別の値域を
    #    同じキー名に混ぜると、U7 の式が引いた値の意味が出どころで変わる。
    if role != "kernel":
        # role は context の実際の値(kernel 以外。authorizer の context が無ければ
        # None)。値域外の値であってもそのまま出す — 何を名乗って弾かれたかが
        # NFR-U2-O7 の読みどころである。
        _audit(
            "report_progress",
            role=role,
            lab_id=caller_lab_id,
            actor=_actor(event),
            outcome="denied",
            reject_reason="role_not_kernel",
        )
        return respond(403, {"error": "kernel credential required"})
    if not _progress_lab_matches(role, caller_lab_id, lab_id):
        # labId は context の値(本来のラボ)、claimed_lab_id は path の値(名乗った先)。
        # 2 つを別のキーに分けるのは、どのラボの資格情報がどのラボへ報告しようと
        # したかが 1 行で読めるようにするため(NFR-U2-O3・AC2.3.2 の後半)。
        _audit(
            "report_progress",
            role=role,
            lab_id=caller_lab_id,
            actor=_actor(event),
            outcome="denied",
            reject_reason="lab_id_mismatch",
            claimed_lab_id=lab_id,
        )
        return respond(403, {"error": "this lab is assigned to a different user"})

    # 2. 入力の検証(BR2.1〜BR2.5)。JSON として読めないものもここで 400 にする。
    #    2 分岐(JSON として読めない / 項目の検証に落ちた)のどちらも同じ
    #    reject_reason="invalid_body" にする。受け手(人)が取る行動が同じ
    #    (MicroVM 側の送信を疑う)で、分類を増やしても読み分けに使えないため。
    #    **body の中身を記録に載せない**(BR4.1・AC2.4.1)。_progress_body_error の
    #    戻り値は未知の項目名を含むので、記録には渡さず応答にだけ使う。
    try:
        payload = json.loads(event.get("body") or "")
    except (TypeError, ValueError):
        _audit(
            "report_progress",
            role=role,
            lab_id=caller_lab_id,
            actor=_actor(event),
            outcome="denied",
            reject_reason="invalid_body",
        )
        return respond(400, {"error": "body must be a JSON object"})
    error = _progress_body_error(payload)
    if error is not None:
        _audit(
            "report_progress",
            role=role,
            lab_id=caller_lab_id,
            actor=_actor(event),
            outcome="denied",
            reject_reason="invalid_body",
        )
        return respond(400, {"error": error})

    # 3. 台帳へ 1 回の更新(BR3.1・BR3.3〜BR3.7)。行が無ければ UpdateItem が作る。
    #    キーの labId は **context の値だけ**。path と body の labId は使わない(BR3.1)。
    #    試行回数は ADD で 1 ずつ加算し、報告に載っていた attempts は保存しない
    #    (ADR-015・BR3.4)。送られてきた値は出力に回す責務で、出力の実装は U4(BR4.2)。
    #    ConditionExpression は付けない。ADD は可換なので、到着順が入れ替わっても
    #    合計は変わらない(BR3.5・NFR-U2-R4)。
    expression = "ADD attempts :one SET passed = :p, lastAttemptAt = :t"
    values = {":one": 1, ":p": payload["passed"], ":t": _now_iso8601()}
    if payload["hintsUsed"]:
        # hintsUsed は true のときだけ式に含める。false を書くと、ヒントを使った事実が
        # 後の報告で消える(BR3.6 の「下げない」)。
        expression += ", hintsUsed = :h"
        values[":h"] = True

    try:
        progress_table.update_item(
            Key={"labId": caller_lab_id, "taskId": payload["taskId"]},
            UpdateExpression=expression,
            ExpressionAttributeValues=values,
        )
    except Exception as exc:
        # 書き込みが失敗したら成功を装わない(NFR-U2-R5)。例外の文字列は応答に載せず
        # 記録の側にだけ残す。型の名前までに留めるのは、例外のメッセージに表名や
        # 資格情報が混ざる筋道を塞ぐため(BR4.3・U4 の BR4.2)。
        #
        # U4 がここの素の print を 5 キーの記録に置き換えた(BR5.8)。同じ事故が 2 形式で
        # 記録される状態を残さないため。
        _audit(
            "report_progress",
            role=role,
            lab_id=caller_lab_id,
            actor=_actor(event),
            outcome="failed",
            error=type(exc).__name__,
        )
        return respond(500, {"error": "failed to record progress"})

    # 4. 記録(FR4.2・BR5.3)。受け口も状態変更の 5 操作と同じ 5 キーで 1 行出す。
    #    reported_attempts は MicroVM が送ってきた試行回数で、台帳には保存しない
    #    (ADR-015)。送られてきた値を出力に回す責務がここにある。body の値は
    #    `_progress_body_error` が int であることを確かめ済みなので素の型で渡せる。
    _audit(
        "report_progress",
        role=role,
        lab_id=caller_lab_id,
        actor=_actor(event),
        outcome="ok",
        reported_attempts=payload["attempts"],
    )

    # 5. 応答(BR4.1)。台帳の値も件数も返さない(NFR-U2-S8)。
    return respond(200, {"ok": True})


def serve_index():
    return {
        "statusCode": 200,
        "headers": {"content-type": "text/html; charset=utf-8"},
        "body": INDEX_HTML,
    }


def list_labs(role="instructor", only_lab_id=None):
    # instructor: 全ラボ+コード(講師は配布用に受講者コードを見る必要がある)
    # trainee   : 自分の1件だけ+コードは出さない(自分のコードは既に入力済み)
    # endpoint/tokenは載せない(触るラボを選んだ後、/tokenで短命トークンを取りに行く設計)。
    # 項目の欠けた行は、並べ替えと受講者の絞り込みより前に外す。逆の順にすると、他人の
    # 欠けた行の createdAt で並べ替えが KeyError になり、受講者の一覧まで止まる。
    items = _listable_rows(_scan_all())
    items.sort(key=lambda item: item["createdAt"], reverse=True)
    # 進捗は一覧の応答に相乗りさせる。ラボごとの経路を立てないのは、講師ビューが 5 秒
    # ごとに一覧を取り直す作りで、経路を分けると受講者の人数分の呼び出しが 5 秒ごとに
    # 走るため。読めなかったときは None で、一覧そのものは返す(下の注記)。
    progress = _progress_by_lab(only_lab_id)
    labs = []
    for item in items:
        if only_lab_id is not None and item["labId"] != only_lab_id:
            continue
        entry = {
            "labId": item["labId"],
            "assignee": item.get("assignee"),
            "state": item["state"],
            "createdAt": item["createdAt"],
            "lastActiveAt": item["lastActiveAt"],
            "progress": (
                None if progress is None else _progress_summary(progress.get(item["labId"], []))
            ),
        }
        if role == "instructor":
            # 講師には配布用のコードも見せる(受講者に手渡すため)。
            entry["code"] = item.get("code")
        labs.append(entry)
    body = {"role": role, "labs": labs}
    if progress is None:
        # **進捗が読めなかったことを明示的に言う。**
        #
        # 行ごとの `progress: null` だけだと、画面には `-` が並ぶだけで「何かが壊れている」
        # とは読めない。2026-10-22 の実機で、IAM に Scan が無いまま `-` が並び、誰も
        # 気づかないまま進む状態を踏んだ。進捗は一覧の本筋ではないので 5xx にはせず、
        # 「一覧は正しい・進捗だけ落ちている」を 1 つの旗で返す。
        body["progressUnavailable"] = True
    return respond(200, body)


# 一覧の 1 件を組むのに要る項目。どれかが無い・null の行は一覧に載せない。
_LIST_REQUIRED_FIELDS = ("labId", "state", "createdAt", "lastActiveAt")


def _listable_rows(items):
    """一覧に載せられる行だけを返す。外した行があれば警告を 1 行だけ出す。

    項目の欠けた行(台帳のごみ)は、消えたラボへの条件の無い更新が labId と一部の項目
    だけの行を作り直していた名残である。1 件でも混ざると一覧全体が KeyError で 500 に
    なり、講師の画面も片付けのスクリプトも止まっていた。ここで外せば、残りの正常な行は
    今までどおり返せる。ごみの行そのものは reaper が次の周期で消す。

    警告は呼び出し 1 回につき 1 行で、外した件数と、行ごとの labId と欠けた項目の名前
    だけを書く。行の値(受講者コード・MicroVM 用コード・トークン・状態)は読まないので、
    書きようがない。labId は認証に使えない識別子で、ログに出してよい。外したことは
    応答の本文にも状態コードにも出さない(応答の形を変えないため)。
    """
    listable = []
    skipped = []
    for item in items:
        missing = [name for name in _LIST_REQUIRED_FIELDS if item.get(name) is None]
        if missing:
            skipped.append({"labId": item.get("labId"), "missing": missing})
        else:
            listable.append(item)
    if skipped:
        print(
            json.dumps(
                {
                    "event": "list_skipped_rows",
                    "skippedCount": len(skipped),
                    "skippedRows": skipped,
                },
                ensure_ascii=False,
            )
        )
    return listable


def _progress_by_lab(only_lab_id=None):
    """進捗台帳を読み、`labId` ごとの行の一覧にして返す。読めなければ `None` を返す。

    **進捗が読めなくても一覧は返す。** 講師の停止 / 再開 / 削除は進捗とは無関係の操作で、
    進捗の読みが失敗したからといって手元から取り上げる理由が無い。呼び手は `None` を
    「進捗だけ分からない」として扱い、画面は `-` を出す。

    1 件だけ要るときは query で引く(受講者が自分の 1 件を見る経路)。講師の一覧は
    全件なので scan を 1 回回す。
    """
    try:
        if only_lab_id is not None:
            res = progress_list_table.query(KeyConditionExpression=Key("labId").eq(only_lab_id))
            rows = res.get("Items", [])
        else:
            rows = []
            kwargs = {}
            while True:
                res = progress_list_table.scan(**kwargs)
                rows.extend(res.get("Items", []))
                if "LastEvaluatedKey" not in res:
                    break
                kwargs["ExclusiveStartKey"] = res["LastEvaluatedKey"]
    except (ClientError, BotoCoreError):
        # 一覧は止めない。
        #
        # 捕まえるのは AWS の呼び出しが失敗したとき(絞り・時間切れ・表が無い等)だけに
        # する。素の `Exception` で受けると、こちら側の書き間違いまで握り潰して
        # 「進捗だけ出ない」に化け、誰も気づかないまま出荷される。
        #
        # ここで監査の行を出さないのは、`action` の値域(BR2.1)を広げないためである。
        # 既存の値はどれも「進捗の読みに失敗した」を表さないので、流用すると記録の
        # 意味が壊れる。値を 1 つ足すかどうかは記録の契約の話なので、この変更では
        # 決めずに開けたままにする。
        #
        # 代わりに、失敗したことは応答で呼び手に返す。`progress` が `null` の行は
        # 「進捗がゼロ」ではなく「進捗が分からない」で、画面はそれを `-` として出す。
        # 0 と区別が付く形にしてあるのが肝で、数字を 0 で埋めると取得失敗が
        # 「まだ誰も着手していない」に化ける。
        return None

    by_lab = {}
    for row in rows:
        by_lab.setdefault(row["labId"], []).append(row)
    return by_lab


def _progress_summary(rows):
    """1 ラボぶんの行から、進捗バーが要る 4 つの数だけを作る。

    `total` は `TASK_IDS` の数。台帳には着手した課題の行しか無いので、分母は台帳からは
    導けない。`attempts` は DynamoDB から `Decimal` で来るので int に寄せる。
    """
    passed = sum(1 for row in rows if row.get("passed"))
    attempts = sum(int(row.get("attempts", 0)) for row in rows)
    return {
        "passed": passed,
        "total": len(TASK_IDS),
        "attempted": len(rows),
        "attempts": attempts,
    }


def create_labs(event, context=None):
    # N人分のラボを一括で払い出す。ラボごとに配布コードを2件(受講者用・MicroVM用)
    # 発行してcodes台帳に登録し、受講者用だけを講師へ返す。
    #
    # 1台でも失敗したらそこで打ち切り、5xxを返す(BR5.5)。失敗した1台の後始末は
    # _provision_lab の中で済ませる。**それ以前に成功した i-1 台の巻き戻しは
    # この単位の範囲外**(u8-provisioning-and-cost-guard・別 intent)。
    body = json.loads(event.get("body") or "{}")
    count = int(body.get("count", 0))
    # assignees は任意の表示名(受講者の氏名など)。無ければ None。認可には使わない(コードが担う)。
    assignees = body.get("assignees") or []
    if len(assignees) < count:
        assignees = assignees + [None] * (count - len(assignees))

    # 監査ログ用。記録は 2 種類の action に分かれる(2026-10-20 の差し戻しで足した)。
    #
    # 1. `create_labs` — 1 リクエスト 1 行。払い出しは 1 回で複数ラボを作るので labId は
    #    特定できず null になる(BR1.2)。状態を変える 5 操作の 1 つ(NFR-U4-O1)で、
    #    1 操作 1 行の規律(NFR-U4-R5)はこの行が担う。
    # 2. `provision_lab` — ラボ 1 台ごとに開始と成功の 2 行(NFR-U1-O1・NFR-U1-O2)。
    #    BR2.3 が定めた経路で BR2.1 の値域に 1 値足した(9 値 → 10 値)。
    #
    # **BR2.2 と衝突しない理由**: `provision_lab` は「ラボ 1 台を払い出す」という別の
    # 操作の名前であり、`create_labs` という同じ操作の成功と失敗を 2 つの action に
    # 割ったのではない。どちらの action も成功と失敗で値を変えず、分かれるのは
    # outcome だけである。
    #
    # `create_labs` に labId を載せる形は採らなかった。1 リクエストで N+1 行の
    # `create_labs` が出て 1 操作 1 行(NFR-U4-R5)に当たるためで、粒度の違いは
    # action の違いとして表す。
    role, _ = _auth_context(event)
    actor = _actor(event)

    results = []
    for i in range(count):
        # 開始の行。この時点ではラボの識別子がまだ無い(_provision_lab の中で作られる)
        # ので labId は null。seq は 1 始まりの通し番号で、成功の行と突き合わせるため
        # 同じ値を両方に載せる。開始だけあって成功が無い seq が「落ちた 1 台」になる
        # ので、失敗側に行を足さなくても台数を数えられる(NFR-U1-O3 は create_labs の
        # failed の行がそのまま担う)。
        _audit(
            "provision_lab",
            role=role,
            lab_id=None,
            actor=actor,
            outcome="started",
            seq=i + 1,
            requested=count,
        )
        try:
            provisioned = _provision_lab(assignees[i], context, actor=actor)
            # ラボ単位の成功の行。labId 以外の値(配布コード・kernelCode)は返り値に
            # 入っているが記録には渡さない(BR4.1・NFR-U1-S2・AC2.4.1)。
            _audit(
                "provision_lab",
                role=role,
                lab_id=provisioned["labId"],
                actor=actor,
                outcome="ok",
                seq=i + 1,
            )
            results.append(provisioned)
        except InitFailure as failure:
            # 段階は記録の側にだけ残す。応答の本文には載せない(BR5.5)。
            # U4 がここの素の print を 5 キーの記録に置き換えた(BR5.8)。detail は
            # 載せない — 段階ごとの補足(HTTP の状態コード等)は stage で足り、
            # 失敗の記録に残すのは例外のクラス名だけという規律を守る(BR4.2)。
            _audit(
                "create_labs",
                role=role,
                lab_id=None,
                actor=actor,
                outcome="failed",
                error=type(failure).__name__,
                stage=failure.stage,
            )
            return _respond_init_failure(failure)
        except Exception as exc:
            # U4 が新設した最外周の囲い(BR4.4・NFR-U4-S4)。InitFailure 以外の例外を
            # ランタイムまで抜けさせない。抜けるとトレースバックが CloudWatch に出て、
            # ソース行と例外メッセージが載るため、メッセージに秘匿値が入る経路が残る
            # (AC2.4.3)。段階が分からないので 500 を返す — 応答の本文に内部の詳細を
            # 載せない既存の規律(BR5.5)はそのまま。
            _audit(
                "create_labs",
                role=role,
                lab_id=None,
                actor=actor,
                outcome="failed",
                error=type(exc).__name__,
            )
            return respond(500, {"error": "lab provisioning failed"})

    _audit("create_labs", role=role, lab_id=None, actor=actor, outcome="ok")
    return respond(201, {"labs": results})


def _provision_lab(assignee_label, context, *, actor=_ACTOR_UNKNOWN):
    """ラボを1台払い出す。失敗したら InitFailure を上げ、起動済みならその場で終了させる。

    `actor` は後始末の MicroVM 終了が失敗したときの記録のためだけに通す(BR5.8)。
    既定値は handler を経由しない呼び出し(ローカルの足場・単体テスト)のための値。

    手順は functional-spec.md の W1 のとおり:
    所在の確認 → コードの値の生成 → 起動 → RUNNING 待ち → 残り時間の確認 →
    初期化 → (成功して初めて) 台帳への書き込み。
    """
    # 1. 制御プレーンの所在。空なら MicroVM を起動する前に失敗させる(BR1.2・AC1.1.6)。
    #    所在の無い MicroVM が立つと、報告の送り先が無いまま課金だけが続く。
    control_plane_url = API_ENDPOINT
    if not control_plane_url:
        raise InitFailure("unset", "API_ENDPOINT is empty")

    # 2. 配布コードは2件。受講者が入力する trainee コードと、MicroVM が制御プレーンへ
    #    報告するときに使う kernel コード(BR2.1)。発行規則は同じで、役割は接頭辞では
    #    なく台帳の role 属性で表す(BR2.4)。
    #    ここで作るのは「値」だけで、台帳には書かない。kernel コードは init の body に
    #    載せる必要があるので init より前に決まっていなければならない一方、台帳の行は
    #    init が失敗したら存在してはいけない(BR5.1)。生成と書き込みを分けると、
    #    消す処理を持たずに両方を満たせる。
    lab_id = str(uuid.uuid4())
    code = _new_access_code()
    kernel_code = _new_access_code()

    # 3. MicroVM の起動。ここで失敗したら実体が無いので後始末は要らない。
    try:
        run_resp = microvm.run_microvm(
            imageIdentifier=IMAGE_IDENTIFIER,
            executionRoleArn=EXECUTION_ROLE_ARN,
            ingressNetworkConnectors=[INGRESS_CONNECTOR_ARN],
            egressNetworkConnectors=[EGRESS_CONNECTOR_ARN],
            idlePolicy={
                "autoResumeEnabled": True,
                "maxIdleDurationSeconds": IDLE_MAX_SECONDS,
                "suspendedDurationSeconds": MAX_DURATION_SECONDS,
            },
            maximumDurationInSeconds=MAX_DURATION_SECONDS,
        )
    except Exception as exc:
        raise InitFailure("provision-failed", type(exc).__name__) from exc
    microvm_id = run_resp["microvmId"]
    endpoint = run_resp["endpoint"]

    # ここから先の失敗は、起動済みの MicroVM が残るので必ず後始末へ通す(BR5.3)。
    try:
        # 4. RUNNING への到達待ち。到達しない場合も、状態の問い合わせ自体が失敗した
        #    場合も、MicroVM は起動済みなので同じ provision-timeout として扱う。
        try:
            _wait_for_state(microvm_id, "RUNNING")
        except TimeoutError as exc:
            raise InitFailure("provision-timeout", str(exc)) from exc
        except Exception as exc:
            raise InitFailure("provision-timeout", type(exc).__name__) from exc

        # 5. 初期化を送る前に残り時間を見る。足りなければ送らずに後始末へ回る。
        _guard_remaining_time(context)

        # 6. MicroVM が RUNNING になってから /admin/init で制御プレーンの所在と
        #    MicroVM 用の配布コードを注入する(hooks は無効なので runHookPayload では渡せない)。
        #    成否は状態コードと controlPlaneReady の両方で判定する(BR1.7)。
        _init_kernel_channel(microvm_id, endpoint, lab_id, kernel_code)
    except InitFailure:
        _teardown_microvm(microvm_id, actor=actor)
        raise

    # 7. ここまで来て初めて台帳へ書く(BR5.1)。
    #    どちらの行も、消せば即失効する(authorizer は TTL 0 で毎回引く)。
    now = int(time.time())
    codes_table.put_item(Item={"code": code, "role": "trainee", "labId": lab_id})
    # MicroVM 用の行。role=kernel は authorizer の値域に足した 3 番目の値で、
    # trainee と同じく labId が必須(BR3.3)。この値は講師には手渡さないので、
    # labs 行の code 属性にも払い出しレスポンスにも載せない。
    codes_table.put_item(Item={"code": kernel_code, "role": "kernel", "labId": lab_id})
    table.put_item(
        Item={
            "labId": lab_id,
            "microvmId": microvm_id,
            "endpoint": endpoint,
            "assignee": assignee_label,
            "code": code,
            # MicroVM 用コードの控え(BR2.1)。掃除のときに labId から kernel 行へ
            # 到達する手段が他に無いので、ここに置く。codes 表のキーは code 1 本で
            # labId の索引が無く、走査や索引で代えると「reaper は codes に削除だけ」
            # という権限の形(ADR-013・契約 C4)を広げることになる。
            # この値は払い出し応答・一覧応答・ログのいずれにも出さない(BR2.2)。
            # 読むのは削除の 2 か所(delete_lab と reaper)だけ。
            "kernelCode": kernel_code,
            "state": "RUNNING",
            "createdAt": now,
            "lastActiveAt": now,
            "ttl": now + MAX_DURATION_SECONDS,
        }
    )
    # 発行した受講者コードは払い出しレスポンスにだけ載せる(一覧APIには載せない)。
    return {"labId": lab_id, "assignee": assignee_label, "code": code, "state": "RUNNING"}


def _guard_remaining_time(context):
    """初期化を送る前に、初期化の上限 + 後始末の余裕が残っているか見る。

    設定値(初期化 10 秒・RUNNING 待ち 20 秒)は動かさず、実行時の残り時間だけを見る。
    RUNNING 待ちの前ではなく初期化の直前に見るのは、待ち時間の分だけ過大に
    見積もらないため(performance-design.md)。
    """
    if context is None or not hasattr(context, "get_remaining_time_in_millis"):
        # Lambda の外(ローカルの足場など)から呼ばれたときは見張る材料が無い。
        # 本番の呼び出しではランタイムが必ず実行文脈を渡す。
        return
    required_ms = (INIT_TIMEOUT_SECONDS + TEARDOWN_MARGIN_SECONDS) * 1000
    remaining_ms = context.get_remaining_time_in_millis()
    if remaining_ms < required_ms:
        raise InitFailure(
            "insufficient-time", f"remaining={remaining_ms}ms required={required_ms}ms"
        )


def _teardown_microvm(microvm_id, *, actor=_ACTOR_UNKNOWN):
    """払い出しが失敗したときの後始末。終了を1回だけ呼ぶ(BR5.3)。

    台帳には何も書いていないので巻き戻すものは無い(BR5.1)。リトライもしない
    (残り時間を使い切って打ち切られる筋道を増やさないため)。
    """
    if not microvm_id:
        return
    try:
        microvm.terminate_microvm(microvmIdentifier=microvm_id)
    except Exception as exc:
        # 黙って飲み込まない(BR5.4)。拾えない MicroVM が残ったことに誰も気づかない
        # 状態を避ける。reaper は labs 表を走査する作りなので、台帳に無いこの1台は
        # 拾えず、最大生存時間(8時間)まで課金が続く。
        #
        # U4 がここの素の print を 5 キーの記録に置き換えた(BR5.8)。独立した action
        # (teardown_microvm)を割り当てたのは、起動済み MicroVM が台帳に無いまま残る
        # 事故で、払い出しの失敗そのものとは別に追う対象だから。この時点でまだ台帳に
        # 行が無いので labId は null、microvmId を optional キーとして足す。
        _audit(
            "teardown_microvm",
            role=None,
            lab_id=None,
            actor=actor,
            outcome="failed",
            error=type(exc).__name__,
            microvmId=microvm_id,
        )


def _respond_init_failure(failure):
    """払い出しの失敗を講師へ返す。段階ごとに 5xx を割り当てる(BR5.5)。

    応答の本文には段階を載せない(内部の実装の詳細を外に出さない)。段階が分かるのは
    記録の側だけ。
    """
    return respond(
        INIT_FAILURE_STATUS.get(failure.stage, 500), {"error": "lab provisioning failed"}
    )


def token_lab(lab_id, *, role=None, actor=_ACTOR_UNKNOWN):
    # 認可(instructor もしくは自分のラボの trainee)は handler で強制済み。
    item = _get_lab(lab_id)
    if item is None:
        # 404 と 409 には記録を出さない(BR5.2・Q3=A)。状態を変えない応答なので
        # FR4.1 の対象外。代償は nfr-design/observability-design.md の
        # 「この単位が満たせないこと ②」に開示した。
        return respond(404, {"error": "lab not found"})
    if item["state"] != "RUNNING":
        return respond(409, {"error": f"lab is {item['state']}; call /resume first"})

    # ブラウザ→MicroVM の WebSocket 直結認証は AWS の subprotocol 命名規則
    # `lambda-microvms.authentication.<TOKEN>` に載せた create-microvm-auth-token の
    # 戻り値を使う。ヘッダに付けられないブラウザ WebSocket API の制約を、AWS proxy が
    # subprotocol でも認証を受け付けるという慣習で回避する(自前 HMAC チケット方式は
    # proxy が認識せず生TLSがcontainerに届いて400になることを確認済み)。
    #
    # 最終操作時刻を先に書き、書けたときだけトークンを発行する。読んでから書くまでの
    # 間にラボが消されていたら、条件付きの更新が「行が無い」で失敗する。そのときは
    # 消えたラボにトークンを出さず、最初に行が無かったときと同じ 404 を返す。
    try:
        _touch(lab_id)
    except _LabGone:
        return _respond_lab_gone()
    token = _issue_token(item["microvmId"])
    # 短命トークンは記録に出さない。ハッシュにもしない(BR4.1)。この行に乗るのは
    # action と labId と actor までである。
    _audit("token_lab", role=role, lab_id=lab_id, actor=actor, outcome="ok")
    return respond(
        200,
        {
            "endpoint": item["endpoint"],
            "token": token,
            "tokenExpiresInMinutes": TOKEN_EXPIRATION_MINUTES,
            "state": "RUNNING",
        },
    )


def suspend_lab(lab_id, *, role=None, actor=_ACTOR_UNKNOWN):
    item = _get_lab(lab_id)
    if item is None:
        # 404 には記録を出さない(BR5.2・Q3=A)。
        return respond(404, {"error": "lab not found"})
    microvm.suspend_microvm(microvmIdentifier=item["microvmId"])
    # 2 回の書き込みのどちらかで行が無ければ 404 にする。1 回目で無ければ待ち合わせを
    # しない(ラボは削除の途中で、待っても書く先が無い)。中断の要求はもう出ているが、
    # 実体の終了は削除の側が受け持つ。
    try:
        _update_state(lab_id, "SUSPENDING")
    except _LabGone:
        return _respond_lab_gone()
    final_state = _poll_state(item["microvmId"], "SUSPENDED", timeout_seconds=WAIT_TIMEOUT_SECONDS)
    try:
        _update_state(lab_id, final_state)
    except _LabGone:
        return _respond_lab_gone()
    # 記録は操作の **後** に置く。前に置くと「操作が始まった」ことしか残せず
    # outcome を埋められない(NFR-U4-R4)。
    _audit("suspend_lab", role=role, lab_id=lab_id, actor=actor, outcome="ok")
    return respond(200, {"labId": lab_id, "state": final_state})


def resume_lab(lab_id, *, role=None, actor=_ACTOR_UNKNOWN):
    item = _get_lab(lab_id)
    if item is None:
        # 404 には記録を出さない(BR5.2・Q3=A)。
        return respond(404, {"error": "lab not found"})
    microvm.resume_microvm(microvmIdentifier=item["microvmId"])
    _wait_for_state(item["microvmId"], "RUNNING")
    # トークンの発行と同じ考え方で、state を書けてからトークンを発行する。待ち合わせの
    # 間にラボが消されていたら、消えたラボにトークンを出さずに 404 を返す。
    try:
        _update_state(lab_id, "RUNNING")
    except _LabGone:
        return _respond_lab_gone()
    token = _issue_token(item["microvmId"])
    _audit("resume_lab", role=role, lab_id=lab_id, actor=actor, outcome="ok")
    return respond(
        200,
        {
            "labId": lab_id,
            "endpoint": item["endpoint"],
            "token": token,
            "tokenExpiresInMinutes": TOKEN_EXPIRATION_MINUTES,
            "state": "RUNNING",
        },
    )


def delete_lab(lab_id, *, role=None, actor=_ACTOR_UNKNOWN):
    """ラボを終わらせる。その labId に属する 3 種をまとめて消す(BR1.1)。

    順番は **MicroVM の終了 → codes 2 件 → progress → labs**(BR3.1・BR3.4)。
    labs 行を最後に回すのは、その行が到達手段そのものだから。code と kernelCode を
    失うと codes 行のキーが分からなくなり、labId を失うと progress 行を集められない。
    先に消すと、残った行を取り返す経路が無い。

    途中で失敗したら labs 行を消さずに 5xx を返す(BR3.2・BR3.3)。labs 行が残って
    いれば講師がもう一度叩けば残りが消える(削除は冪等)し、ttl を過ぎていれば
    reaper の次の周期が同じラボをもう一度拾う。
    """
    item = _get_lab(lab_id)
    if item is None:
        # 404 には記録を出さない(BR5.2・Q3=A)。
        return respond(404, {"error": "lab not found"})

    # 1. MicroVM の終了。失敗したら台帳に進まない(BR3.4)。台帳から消えた MicroVM が
    #    走り続けると、秒課金が止まらないまま追跡手段(labs 行)も失われる(NFR5.1)。
    try:
        _terminate_for_teardown(item["microvmId"])
    except Exception as exc:
        return _respond_teardown_failure(lab_id, "microvm", exc, role=role, actor=actor)

    # 2. 配布コード行 2 件。消さずに残すと、終わったラボのコードで採点報告の受け口を
    #    通せてしまう(authorizer は TTL 0 で毎回台帳を引くので、行が消えた時点で失効)。
    try:
        _delete_code_rows(item)
    except Exception as exc:
        return _respond_teardown_failure(lab_id, "codes", exc, role=role, actor=actor)

    # 3. labId 配下の進捗行。
    try:
        _delete_progress_rows(lab_id)
    except Exception as exc:
        return _respond_teardown_failure(lab_id, "progress", exc, role=role, actor=actor)

    # 4. ここまで全部消せて初めて labs 行を消す。
    try:
        table.delete_item(Key={"labId": lab_id})
    except Exception as exc:
        return _respond_teardown_failure(lab_id, "labs", exc, role=role, actor=actor)

    _audit("delete_lab", role=role, lab_id=lab_id, actor=actor, outcome="ok")
    return respond(204, {})


def _terminate_for_teardown(microvm_id):
    """掃除の入口で MicroVM を終了させる。現状の delete_lab と同じ手順のまま。

    RUNNING なら先に中断する。TERMINATED なら終了要求を送らない。
    """
    state = microvm.get_microvm(microvmIdentifier=microvm_id)["state"]
    if state == "RUNNING":
        microvm.suspend_microvm(microvmIdentifier=microvm_id)
    if state != "TERMINATED":
        microvm.terminate_microvm(microvmIdentifier=microvm_id)


def _delete_code_rows(item):
    """その labs 行が指す配布コード行を消す。受講者用と MicroVM 用の 2 件(BR1.4)。

    codes 表のキーは code 1 本で labId の索引が無いので、到達手段は labs 行の
    code / kernelCode の 2 属性だけである(BR2.1)。属性が欠けている 1 件は飛ばして
    残りを続ける(BR2.3)。U5 より前に払い出された行には kernelCode が無く、
    属性の欠落だけで掃除全体が止まると消せるはずの行まで残る。
    """
    for attribute in ("code", "kernelCode"):
        value = item.get(attribute)
        if value:
            codes_table.delete_item(Key={"code": value})


def _delete_progress_rows(lab_id):
    """labId 配下の進捗行を集めてから 1 行ずつ消す(BR1.3)。

    一括削除(BatchWriteItem)は契約 C3 が許した動作(Query と DeleteItem)に無いので
    使わない。使うと IAM を広げることになる。

    ProjectionExpression でキーの 2 属性だけを取るのは、削除に要るのがそれだけで、
    採点結果の中身を読む必要が無いため。属性を書くのはこの Lambda だけだが、
    掃除の文脈では値を読まない・書かない(BR5.4)。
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


def _respond_teardown_failure(lab_id, step, exc, *, role=None, actor=_ACTOR_UNKNOWN):
    """掃除が途中で失敗したことを 5xx で返し、記録に 3 つだけ残す(BR3.3)。

    残すのは labId・失敗した操作名・例外のクラス名まで(nfr-design/security-design.md)。
    例外のメッセージ・response の中身・トレースバックは載せない。boto3 の例外
    メッセージには操作の対象(表名・キー値)が含まれることがあり、キー値は配布コード
    そのものなので、例外をそのまま流すと秘匿値が証跡に出る(NFR-U5-S1)。

    操作名は microvm / codes / progress / labs の 4 値に固定する。自由文字列にすると
    表記が揺れ、ログの検索式(U7 が書く)が当たらなくなる。
    """
    # U4 がここの素の print を 5 キーの記録に置き換えた(BR5.8)。action は操作名のまま
    # (delete_lab)据え置き、成功と失敗は outcome で分ける(BR2.2)。U7 の式が action を
    # 条件にすると成功と失敗の両方を引ける。失敗した操作名は step として足す。
    _audit(
        "delete_lab",
        role=role,
        lab_id=lab_id,
        actor=actor,
        outcome="failed",
        error=type(exc).__name__,
        step=step,
    )
    return respond(500, {"error": "lab teardown failed"})


def _new_access_code():
    # 配布用の短いランダムコード。受講者用(trainee)と MicroVM 用(kernel)の両方をここで
    # 作る。役割で規則を分けないのは、後でエントロピーを引き上げるときに直す場所を
    # 1 か所に保つため(BR2.4)。役割は接頭辞ではなく台帳の role 属性で表す。
    # 衝突確率は無視できる範囲(24bit)だが、実運用で気になるなら codes_table への
    # 条件付きPut(attribute_not_exists)でリトライする。
    return "lab-" + secrets.token_hex(3)


def _scan_all():
    items = []
    kwargs = {}
    while True:
        res = table.scan(**kwargs)
        items.extend(res.get("Items", []))
        if "LastEvaluatedKey" not in res:
            return items
        kwargs["ExclusiveStartKey"] = res["LastEvaluatedKey"]


def _get_lab(lab_id):
    res = table.get_item(Key={"labId": lab_id})
    return res.get("Item")


class _LabGone(Exception):
    """条件付きの更新で、labs 行がもう無かったことを表す内部の例外。

    呼び出し元(トークンの発行・中断・再開)はこれを拾って 404 を返す。この例外自体には
    メッセージを持たせず、応答に載せるのは `lab not found` だけである。DynamoDB の応答の
    中身(表名やキーの値を含みうる)を応答にも記録にも流さないため。
    """


def _respond_lab_gone():
    """書き込みの時点で行が無かったときの応答。

    最初に読んだ時点で行が無かったとき(`_get_lab` が None)と同じ 404 と本文にする。
    行が途中で消えたのか、初めから無いのかを応答で区別しない。状態を変えていないので
    監査の記録は出さない。
    """
    return respond(404, {"error": "lab not found"})


# labs 行があるときだけ書く条件。DynamoDB の UpdateItem は鍵に当たる行が無いと、
# 書いた項目だけの新しい行を作る。条件が無いと、削除と競合した更新が labId と一部の
# 項目だけの行(台帳のごみ)を作り直し、一覧と reaper を止めていた。行を作ってよいのは
# ラボの作成(全項目を 1 回で書く put_item)だけである。
_LAB_EXISTS_CONDITION = "attribute_exists(labId)"


def _update_existing_lab(lab_id, **update_kwargs):
    """labs 行があるときだけ更新する。行が無ければ `_LabGone` を上げる。

    行があるかの確かめは、読んでから書く形にせず、書き込みと同じ 1 回の条件付きの更新で
    行う。読んでから書くと、その間に消された行を作り直す窓が残る。

    条件の不成立(`ConditionalCheckFailedException`)だけを `_LabGone` に変える。権限・
    絞り・通信などのほかの失敗は、今までどおりそのまま呼び出し元へ上げる(500 になる)。
    これらは「ラボが無い」ではないので、404 に化けさせると講師が原因を取り違える。
    """
    try:
        table.update_item(
            Key={"labId": lab_id},
            ConditionExpression=_LAB_EXISTS_CONDITION,
            **update_kwargs,
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            raise _LabGone() from exc
        raise


def _update_state(lab_id, state):
    _update_existing_lab(
        lab_id,
        UpdateExpression="SET #s = :s, lastActiveAt = :t",
        ExpressionAttributeNames={"#s": "state"},
        ExpressionAttributeValues={":s": state, ":t": int(time.time())},
    )


def _touch(lab_id):
    _update_existing_lab(
        lab_id,
        UpdateExpression="SET lastActiveAt = :t",
        ExpressionAttributeValues={":t": int(time.time())},
    )


def _issue_token(microvm_id):
    # X-aws-proxy-auth ヘッダに載せると MicroVM 専用エンドポイント経由でコンテナに届く。
    res = microvm.create_microvm_auth_token(
        microvmIdentifier=microvm_id,
        expirationInMinutes=TOKEN_EXPIRATION_MINUTES,
        allowedPorts=[{"allPorts": {}}],
    )
    return res["authToken"]["X-aws-proxy-auth"]


def _init_kernel_channel(microvm_id: str, endpoint: str, lab_id: str, kernel_code: str) -> None:
    """MicroVM が RUNNING になった後、専用エンドポイントの POST /admin/init へ
    labId・制御プレーンの所在・MicroVM 用の配布コードの 3 つを注入する
    (hooks 無しの image build のため runHookPayload では渡せない)。

    body に載せるのはこの 3 項目だけで、受け口は 3 項目以外を 400 で拒む(BR1.6)。
    kernel_code はここ以外のどこにも出さない(ログにも例外のメッセージにも載せない)。
    """
    auth_token = _issue_token(microvm_id)
    base = endpoint.rstrip("/")
    if not base.startswith("http"):
        base = "https://" + base
    url = base + "/admin/init"
    body = json.dumps(
        {
            "labId": lab_id,
            "controlPlaneUrl": API_ENDPOINT,
            "kernelCode": kernel_code,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-aws-proxy-auth": auth_token,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=INIT_TIMEOUT_SECONDS) as resp:
            if resp.status < 200 or resp.status >= 300:
                raise InitFailure("rejected", f"status={resp.status}")
            ready = _control_plane_ready(resp)
    except urllib.error.HTTPError as exc:
        raise InitFailure("rejected", f"status={exc.code}") from exc
    except (urllib.error.URLError, OSError) as exc:
        # HTTPError は URLError の子なので、必ずこの順で捕まえる。
        raise InitFailure("unreachable", type(exc).__name__) from exc
    if not ready:
        # 状態コードが 2xx でも、保持できた合図が無ければ成功と認めない(BR1.7)。
        # 立ち上げは 2 回の apply に分かれるため「新しい呼び手 + 古い受け口」の窓があり、
        # 古い受け口は未知の項目を拒まず 200 を返す。ここを見ないと、所在も資格情報も
        # 持たない MicroVM が静かに受講者へ配られる。
        raise InitFailure("rejected", "controlPlaneReady is not true")


def _control_plane_ready(resp) -> bool:
    """初期化の応答から `controlPlaneReady` を読む。読めなければ偽(BR1.7)。

    本文そのものは呼び出し元へ返さない(例外のメッセージにも載せない)。
    """
    try:
        payload = json.loads(resp.read().decode("utf-8"))
    except (ValueError, OSError, UnicodeDecodeError):
        return False
    return isinstance(payload, dict) and payload.get("controlPlaneReady") is True


def _wait_for_state(microvm_id, want_state, timeout_seconds=WAIT_TIMEOUT_SECONDS, interval_seconds=WAIT_INTERVAL_SECONDS):
    state = _poll_state(microvm_id, want_state, timeout_seconds, interval_seconds)
    if state != want_state:
        raise TimeoutError(f"microvm {microvm_id} did not reach {want_state} within {timeout_seconds}s (last={state})")
    return state


def _poll_state(microvm_id, want_state, timeout_seconds=WAIT_TIMEOUT_SECONDS, interval_seconds=WAIT_INTERVAL_SECONDS):
    deadline = time.time() + timeout_seconds
    state = None
    while time.time() < deadline:
        state = microvm.get_microvm(microvmIdentifier=microvm_id)["state"]
        if state == want_state:
            return state
        time.sleep(interval_seconds)
    return state


def _json_default(o):
    # DynamoDB(boto3 resource)は数値を Decimal で返す。createdAt 等の timestamp は int へ。
    if isinstance(o, Decimal):
        return int(o)
    raise TypeError(f"not JSON serializable: {type(o)}")


def respond(status_code, body):
    return {"statusCode": status_code, "body": json.dumps(body, default=_json_default)}
