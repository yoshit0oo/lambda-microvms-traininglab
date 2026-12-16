"""研修用ラボの一式を、自分の AWS アカウントに立ち上げる。

呼び方（repo の直下から）:
    python3 scripts/bootstrap.py [--yes]

    --yes   課金の対象を作る前の確認を飛ばす（runbook や自動化から呼ぶとき）

読むもの:
    verify/terraform.tfvars の region と name_prefix（リージョンの正本はこの region 1 つ）。
    profile は引数にもこのスクリプトにも持たない。AWS_PROFILE か AWS CLI の設定に任せる。

段（標準エラーに "step N/7: <段>" を出す）:
    1. first apply                   Terraform の 1 回目の apply（イメージの識別子は空）
    2. archive                       src/lab-app/ を zip にして artifact のバケットに置く
    3. request image                 MicroVM のイメージの作成を依頼する
    4. wait for image                ビルドが終わるのを 15 秒ごとに見て、30 分で打ち切る
    5. second apply                  イメージの識別子を渡して 2 回目の apply
    6. issue first instructor code   最初の講師コードを codes 表に書く
    7. show                          結果を標準出力に出す

出力:
    標準出力   成功したとき "api_endpoint=<URL>" と、初回だけ "instructor_code=<最初の講師コード>"
    標準エラー 段ごとの進み具合と、止まったときの段の名前・手元のログの場所・再実行の案内

    AWS CLI と Terraform の出力は端末に流さず、verify/.bootstrap-logs/ の段ごとのログに書く。
    account id や ARN がそのまま入るので、人に見せる前に scripts/secret_scan.py を掛ける。

再実行:
    同じコマンドをもう一度実行すれば、済んだ段を飛ばして続きから進む。進み具合は
    verify/.bootstrap-progress.json に残る（git の対象外・所有者だけが読める権限）。

終了コード:
    0  成功（表示済みの再実行も 0）
    1  途中で止まった・確認で断った
    2  前提の検査に落ちた（ツール・版・認証・リージョン・ロック・片付けの途中の記録）。
       opt-in のリージョンがアカウントで有効になっていないときも、ここで止まる
"""

from __future__ import annotations

import sys

import lab_common as lc

# ベースイメージの名前。ARN は region から組み立てる（Lambda MicroVMs が提供する AL2023 のイメージ）。
BASE_IMAGE_NAME = "al2023-1"
# 講師コードが既存の行とぶつかったときに作り直す回数。16 進 6 桁なので、ぶつかること自体がまれ。
CODE_ATTEMPTS = 3


def base_image_arn(region: str) -> str:
    return f"arn:aws:lambda:{region}:aws:microvm-image:{BASE_IMAGE_NAME}"


def _output(ctx: lc.Context, name: str) -> str:
    value = ctx.record.output(name)
    if not value:
        raise lc.StepFailed(
            f"記録に Terraform の output の {name} が無い",
            "verify/main.tf が古いか、記録が壊れている。記録を消す前に人が中身を確かめる",
        )
    return value


# --- 1. first apply -----------------------------------------------------------
def _first_apply(ctx: lc.Context) -> None:
    lc.require_ok(ctx, ctx.terraform("init", "-input=false", "-no-color"))
    lc.require_ok(ctx, ctx.terraform("apply", "-auto-approve", "-input=false", "-no-color"))
    outputs = lc.read_outputs(ctx)
    environment = lc.environment_from_image_name(outputs.get("image_name"))
    if environment is None:
        raise lc.StepFailed("Terraform の output に image_name が無い（verify/main.tf が古い）")
    # destroy の後でも名前を引けるよう、ここで写しておく（残存確認と片付けの再実行が使う）
    ctx.record.set("outputs", lc.recorded_outputs(outputs))
    ctx.record.set("environmentName", environment)


# --- 2. archive -----------------------------------------------------------------
def _archive(ctx: lc.Context) -> None:
    bucket = _output(ctx, "artifact_bucket")
    archive = ctx.paths.verify / f".lab-app-{ctx.caller.stamp}.zip"
    try:
        lc.build_archive(ctx.paths.lab_app, archive)
        lc.require_ok(ctx, ctx.aws("s3", "cp", str(archive), f"s3://{bucket}/{lc.ARCHIVE_OBJECT_KEY}"))
    finally:
        archive.unlink(missing_ok=True)


# --- 3. request image -------------------------------------------------------------
def _forget_image(ctx: lc.Context) -> None:
    ctx.record.set("imageArn", None)
    ctx.record.unmark(lc.BOOTSTRAP, "image-requested", "image-created")
    ctx.save()


def _reconcile_image(ctx: lc.Context) -> None:
    """記録のイメージの実在と状態を確かめ、作り直しが要るなら記録の識別子と印を外す。

    記録の識別子だけを信じて依頼を飛ばすと、人が消したイメージやビルドに失敗したイメージから
    先へ進めなくなる。失敗したイメージはこの環境の名前のもので、消すと課金が減る側なので、
    人に消させずにここで消す。作り直しの回数は消す前に増やして書く（依頼の clientToken に混ぜる
    ので、消した後に止まった再実行が古い依頼の応答を受け取り続けないようにするため）。
    """
    image_arn = ctx.record.get("imageArn")
    if not image_arn:
        return
    state = lc.get_image_state(ctx, image_arn)
    if state in lc.IMAGE_READY or state in lc.IMAGE_PENDING:
        return
    if state == "CREATE_FAILED":
        ctx.record.set("imageAttempt", ctx.record.get("imageAttempt") + 1)
        ctx.save()
        ctx.console.say("前に作ったイメージがビルドに失敗していたので、消してから作り直す")
        lc.delete_image_and_wait(ctx, image_arn)
    elif state == "DELETING":
        lc.wait_image_gone(ctx, image_arn)
    elif state not in (None, "DELETED"):
        raise lc.StepFailed(
            f"イメージが {state} の状態にある",
            "このスクリプトはこの状態から自動では進めない。コンソールか get-microvm-image で状態を確かめる",
        )
    _forget_image(ctx)


def _request_image(ctx: lc.Context) -> None:
    image_name = _output(ctx, "image_name")
    existing = lc.find_image(ctx, image_name)
    if existing:
        # 依頼の後・記録を書く前に止まった再実行。同じ名前のイメージを記録に書いて作り直さない
        ctx.record.set("imageArn", existing.get("imageArn"))
        ctx.save()
        _reconcile_image(ctx)
        if ctx.record.get("imageArn"):
            ctx.console.say("同じ名前のイメージがすでにあるので、作成を依頼し直さない")
            return
    build_role = lc.read_outputs(ctx).get("build_role_arn")
    if not build_role:
        raise lc.StepFailed("Terraform の output に build_role_arn が無い")
    # 同じ clientToken の依頼は同じ依頼として扱われる。作り直しの回数を混ぜて、作り直しだけを新しい依頼にする
    token = f"{ctx.record.get('environmentName')}-image-{ctx.record.get('imageAttempt')}"
    result = lc.require_ok(
        ctx,
        ctx.aws(
            "lambda-microvms", "create-microvm-image",
            "--name", image_name,
            "--code-artifact", f"uri=s3://{_output(ctx, 'artifact_bucket')}/{lc.ARCHIVE_OBJECT_KEY}",
            "--base-image-arn", base_image_arn(ctx.region),
            "--build-role-arn", build_role,
            "--client-token", token,
        ),
    )
    image_arn = lc.parse_json_output(ctx, result).get("imageArn")
    if not image_arn:
        raise lc.StepFailed(f"create-microvm-image の応答に imageArn が無い（{ctx.log_label()}）")
    # 印（image-requested）と同じ 1 回の書き込みで記録に残す（run_steps が印を足して書く）
    ctx.record.set("imageArn", image_arn)


# --- 4. wait for image ------------------------------------------------------------
def _wait_for_image(ctx: lc.Context) -> None:
    image_arn = ctx.record.get("imageArn")
    deadline = ctx.caller.now() + lc.IMAGE_CREATE_TIMEOUT_SECONDS
    while True:
        state = lc.get_image_state(ctx, image_arn)
        if state in lc.IMAGE_READY:
            return
        if state == "CREATE_FAILED":
            raise lc.StepFailed(
                "イメージのビルドが CREATE_FAILED で終わった",
                "ビルドのログは CloudWatch Logs の /aws/lambda-microvms/ の下にある（名前は記録の outputs.image_name を含む）",
                "もう一度実行すると、失敗したイメージを消してから作り直す",
            )
        if state in (None, "DELETED"):
            raise lc.StepFailed("イメージが見つからない。もう一度実行すると作り直す")
        if state not in lc.IMAGE_PENDING:
            raise lc.StepFailed(f"イメージが {state} の状態になった。コンソールか get-microvm-image で確かめる")
        if ctx.caller.now() >= deadline:
            raise lc.StepFailed("30 分たってもイメージのビルドが終わらない。もう一度実行すれば、依頼を出し直さずに待ち直す")
        ctx.caller.sleep(lc.IMAGE_POLL_SECONDS)


# --- 5. second apply --------------------------------------------------------------
def _second_apply(ctx: lc.Context) -> None:
    image_arn = ctx.record.get("imageArn")
    lc.require_ok(
        ctx,
        ctx.terraform("apply", "-auto-approve", "-input=false", "-no-color", "-var", f"image_identifier={image_arn}"),
    )


# --- 6. issue first instructor code -------------------------------------------------
def _issue_code(ctx: lc.Context) -> None:
    """最初の講師コードを「記録に書く → codes 表に書く」の順で出す（表示は次の段）。

    前の実行が書いたコードが記録にあれば、その行を消してから新しいコードを作る。消せなかったら
    新しい行を書かずに止める。有効な最初の講師コードが 2 つになる筋道を作らないため。
    """
    table = _output(ctx, "codes_table_name")
    previous = ctx.record.get("firstInstructorCode")
    if previous:
        lc.delete_code_row(ctx, table, previous)
        ctx.console.say("前の実行で発行した最初の講師コードを codes 表から消した。表示されていたとしても、そのコードはもう使えない")
    for _ in range(CODE_ATTEMPTS):
        code = lc.INSTRUCTOR_CODE_PREFIX + ctx.caller.new_hex(lc.INSTRUCTOR_CODE_HEX_BYTES)
        ctx.caller.add_secret(code)
        ctx.record.set("firstInstructorCode", code)
        ctx.save()
        result = ctx.aws(
            "dynamodb", "put-item",
            "--table-name", table,
            "--item", lc.instructor_row(code),
            "--condition-expression", "attribute_not_exists(code)",
        )
        if result.ok:
            return
        if not result.mentions("ConditionalCheckFailedException"):
            raise lc.StepFailed.from_command(result, ctx.log_label())
    raise lc.StepFailed(f"講師コードが {CODE_ATTEMPTS} 回続けて既存の行とぶつかった。もう一度実行する")


# --- 7. show -------------------------------------------------------------------
def _show(ctx: lc.Context) -> None:
    # 書いて flush してから、run_steps が code-shown の印を足す
    ctx.console.emit(f"api_endpoint={_output(ctx, 'api_endpoint')}")
    ctx.console.emit(f"instructor_code={ctx.record.get('firstInstructorCode')}")


STEPS = (
    lc.Step("first-apply", "first apply", _first_apply),
    lc.Step("archive-uploaded", "archive", _archive),
    lc.Step("image-requested", "request image", _request_image),
    lc.Step("image-created", "wait for image", _wait_for_image),
    lc.Step("second-apply", "second apply", _second_apply),
    lc.Step("code-issued", "issue first instructor code", _issue_code),
    lc.Step("code-shown", "show", _show),
)


# --- 入口 ---------------------------------------------------------------------
def _parse(argv):
    parser = lc.ArgumentParser(prog="bootstrap.py", description="研修用ラボの一式を立ち上げる")
    parser.add_argument("--yes", action="store_true", help="課金の対象を作る前の確認を飛ばす")
    return parser.parse_args(argv)


def _start_record(ctx: lc.Context, record: lc.Progress | None, decision: str) -> lc.Progress:
    if decision == "archive":
        target = ctx.store.archive_done(record)
        ctx.console.say(f"片付けの済んだ記録を {ctx.paths.label(target)} に退けて、新しく始める")
        record = None
    if record is None:
        record = lc.Progress.new(ctx.name_prefix, ctx.region)
        ctx.store.save(record)
    return record


def _prepare_rerun(ctx: lc.Context) -> None:
    """再実行の入口。表示の前に止まった講師コードと、記録のイメージの状態を確かめ直す。"""
    if ctx.record.has(lc.BOOTSTRAP, "code-issued"):
        # 表示済みの印が無いので、そのコードが人に届いたかは分からない。発行からやり直す
        ctx.record.unmark(lc.BOOTSTRAP, "code-issued")
        ctx.save()
    if ctx.record.get("imageArn") and not ctx.record.has(lc.BOOTSTRAP, "second-apply"):
        step = STEPS[2]
        ctx.at(3, step.label, step.slug)
        _reconcile_image(ctx)


def _already_shown(ctx: lc.Context) -> int:
    ctx.console.emit(f"api_endpoint={_output(ctx, 'api_endpoint')}")
    ctx.console.say(
        "立ち上げは終わっていて、最初の講師コードは表示済み（もう一度は出さない）。"
        "講師コードの追加と失効は verify/runbook.md の継続運用の章の手順で行う"
    )
    return lc.EXIT_OK


def _bootstrap(ctx: lc.Context, argv) -> int:
    args = _parse(argv)
    # 立ち上げだけが opt-in のリージョンの有効化の状態を見る（有効でなければ何も作らずに止める）
    checked = lc.preflight(ctx, need_state=False, check_opt_in=True)
    decision = lc.teardown_progress_for_bootstrap(checked.record)
    lc.confirm(ctx, assume_yes=args.yes, action="課金の対象（Lambda・API・DynamoDB・S3・MicroVM のイメージなど）を作る")
    with lc.RunLock(ctx):
        ctx.record = _start_record(ctx, checked.record, decision)
        if ctx.record.has(lc.BOOTSTRAP, "code-shown"):
            return _already_shown(ctx)
        _prepare_rerun(ctx)
        lc.run_steps(ctx, lc.BOOTSTRAP, STEPS)
    ctx.console.say("立ち上げが終わった。講師画面は api_endpoint を開き、instructor_code でログインする")
    return lc.EXIT_OK


def main(argv=None, *, caller: lc.Caller | None = None, paths: lc.Paths | None = None) -> int:
    """立ち上げの入口。終了コード（0・1・2）を返す。単体テストは caller と paths を差し替える。"""
    ctx = lc.make_context("bootstrap", len(STEPS), caller=caller, paths=paths)
    return lc.run_main(ctx, lambda: _bootstrap(ctx, sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    lc.prepare_streams()
    raise SystemExit(main())
