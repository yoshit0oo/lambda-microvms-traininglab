"""研修用ラボの一式を片付け、課金の対象が残っていないことを確かめる。

呼び方（repo の直下から）:
    python3 scripts/teardown.py [--yes] [--instructor-code <コード>] [--check-only]

    --yes              課金の対象を消す前の確認を飛ばす（runbook や自動化から呼ぶとき）
    --instructor-code  講師コード。進み具合の記録が無いマシンで片付けるときや、記録のコードを
                       失効させた後に使う。値は端末にもログにも出さない
    --check-only       片付けずに残存確認だけを行う（手で消した後に確かめ直すとき）。確認も
                       ロックも記録の書き換えもしない

段（標準エラーに "step N/6: <段>" を出す）:
    1. delete labs             講師向け API で全ラボを消し、一覧が空になったことを確かめる
    2. delete instructor row   最初の講師コードの行を codes 表から消す
    3. delete image            MicroVM のイメージを消して消えるのを待ち、そのビルドのロググループも消す
    4. empty bucket            artifact のバケットを空にする
    5. destroy                 terraform destroy
    6. check leftovers         この環境の残りを数える（8 項目と、対応リージョンごとの MicroVM とイメージ）。
                               opt-in のリージョンは有効化の状態を先に尋ね、有効でなければ調べずに
                               名前を出す。有効かどうか判定できなければ名前と理由を出して失敗にする

出力:
    標準出力   残存 0 なら "leftovers=0"。残ったら項目ごとに "leftover<TAB><region><TAB><kind><TAB><count>"
    標準エラー 段ごとの進み具合・残存確認で見たリージョン・見なかったリージョンと判定できなかった
               リージョン・止まったときの段の名前と再実行の案内

    名前・ARN・ID は出さない。手で消すときに要る名前は runbook の残存確認の節の表から引く。

再実行:
    同じコマンドをもう一度実行すれば、済んだ段を飛ばして続きから進む。片付けが終わっても
    verify/.bootstrap-progress.json は残す（--check-only がこの環境の名前で数えるため。次の
    立ち上げが退ける）。

終了コード:
    0  残存 0 で終わった
    1  途中で止まった・残存がある・有効かどうか判定できないリージョンがある・確認で断った
    2  前提の検査に落ちた（ツール・版・認証・リージョン・ロック・どの環境か分からない・講師コードが無効）
"""

from __future__ import annotations

import json
import sys
import urllib.parse

import lab_common as lc


# --- 講師コードの決め方 -------------------------------------------------------------
def _choose_code(record: lc.Progress | None, given: str | None) -> tuple[str | None, bool]:
    """全ラボの削除に使う講師コードと、それが codes 表に書かれたと分かっているかを返す。

    引数で渡されたコードを先に使う（記録のコードを失効させた後に、人が足したコードで片付けるため）。
    記録のコードは、発行の印があれば書かれたと分かっている。印が無ければ書く前に止まったかもしれず、
    そのときはラボを作れる講師コードがそもそも無い。
    """
    if given:
        return given, True
    if record is None:
        raise lc.PreconditionError(
            "進み具合の記録が無いので、全ラボの削除に使う講師コードが分からない",
            "--instructor-code <講師コード> を付けて実行する（講師コードは runbook の継続運用の手順で足せる）",
        )
    code = record.get("firstInstructorCode")
    issued = record.has(lc.BOOTSTRAP, "code-issued") or record.has(lc.BOOTSTRAP, "code-shown")
    if issued and not code and not record.has(lc.TEARDOWN, "labs-deleted"):
        raise lc.PreconditionError(
            "記録に最初の講師コードが無い",
            "--instructor-code <講師コード> を付けて実行する",
        )
    return code, issued


# --- 1. delete labs ------------------------------------------------------------
def _auth_failed(ctx: lc.Context, method: str, status: int) -> lc.PreconditionError:
    return lc.PreconditionError(
        f"講師向け API が {method} に {status} を返した。講師コードが無効になっている",
        "runbook の継続運用の手順で講師コードを足し、--instructor-code で渡して再実行する",
    )


def _list_labs(ctx: lc.Context, api: str, code: str) -> list[str] | None:
    """ラボの labId の一覧。講師コードが書かれたと分かっていないのに 401・403 なら None。"""
    response = ctx.caller.http("GET", f"{api}/labs", {"X-Lab-Code": code}, step=ctx.slug)
    if response.status in (401, 403):
        if ctx.extra["code_confirmed"]:
            raise _auth_failed(ctx, "GET /labs", response.status)
        return None
    if response.status != 200:
        shown = "応答なし" if response.status is None else response.status
        raise lc.StepFailed(f"講師向け API の GET /labs が {shown} で終わった。もう一度実行すれば拾い直す")
    try:
        labs = json.loads(response.body.decode("utf-8")).get("labs") or []
    except (ValueError, UnicodeDecodeError, AttributeError):
        raise lc.StepFailed("講師向け API の GET /labs の応答を読めない") from None
    return [lab["labId"] for lab in labs if isinstance(lab, dict) and lab.get("labId")]


def _delete_lab(ctx: lc.Context, api: str, code: str, lab_id: str) -> None:
    url = f"{api}/labs/{urllib.parse.quote(lab_id, safe='')}"
    response = ctx.caller.http("DELETE", url, {"X-Lab-Code": code}, step=ctx.slug)
    if response.status in (204, 404):
        return
    if response.status in (401, 403):
        raise _auth_failed(ctx, "DELETE /labs/{labId}", response.status)
    shown = "応答なし" if response.status is None else response.status
    raise lc.StepFailed(f"講師向け API の DELETE /labs/{{labId}} が {shown} で終わった。もう一度実行すれば拾い直す")


def _delete_labs(ctx: lc.Context) -> None:
    """全ラボを講師向け API で消す。MicroVM の終了と codes・progress・labs の行は API が一括で消す。"""
    code = ctx.extra["code"]
    if code is None:
        ctx.console.say("最初の講師コードが発行されていないのでラボは無い。全ラボの削除は対象なしで済ませる")
        return
    api = ctx.record.output("api_endpoint")
    if not api:
        raise lc.StepFailed("記録に api_endpoint が無いので、講師向け API を呼べない")
    labs = _list_labs(ctx, api, code)
    if labs is None:
        ctx.console.say("最初の講師コードは codes 表に書かれる前だった。全ラボの削除は対象なしで済ませる")
        return
    for lab_id in labs:
        _delete_lab(ctx, api, code, lab_id)
    remaining = _list_labs(ctx, api, code) if labs else []
    if remaining:
        raise lc.StepFailed(f"ラボが {len(remaining)} 件残っている。もう一度実行する")


# --- 2. delete instructor row ---------------------------------------------------
def _delete_instructor_row(ctx: lc.Context) -> None:
    """記録の最初の講師コードの行を消す（記録が無ければ引数のコードの行）。

    人が継続運用の手順で足した講師コードの行は消さない。codes 表ごと destroy で消える。
    """
    code = ctx.record.get("firstInstructorCode") or ctx.extra["given_code"]
    table = ctx.record.output("codes_table_name")
    if not code or not table:
        ctx.console.say("消す講師コードの行が無い。対象なしで済ませる")
        return
    lc.delete_code_row(ctx, table, code, table_may_be_gone=True)


# --- 3. delete image ---------------------------------------------------------------
def _delete_build_log_groups(ctx: lc.Context, image_name: str) -> None:
    """この環境のイメージ名のビルドのロググループを消す。無いものは済んだとみなす。

    ビルドのロググループは Terraform の外で作られ、destroy でも消えないので、ここで消さないと
    残存確認が毎回 1 で終わる。名前の形が 2 通りあり得るので両方を試す。消すのはこの環境の
    イメージ名ちょうどの名前だけで、接頭辞の一致では消さない（別の環境のものに触らないため）。
    """
    for base in lc.IMAGE_BUILD_LOG_GROUP_BASES:
        result = ctx.aws("logs", "delete-log-group", "--log-group-name", base + image_name)
        if not result.ok and not result.mentions(lc.NOT_FOUND):
            raise lc.StepFailed.from_command(result, ctx.log_label())


def _delete_image(ctx: lc.Context) -> None:
    image_arn = ctx.record.get("imageArn")
    if image_arn:
        lc.delete_image_and_wait(ctx, image_arn)
    else:
        ctx.console.say("この環境のイメージは作られていない（イメージの削除は対象なし）")
    image_name = _view(ctx.record, ctx.record.get("environmentName")).image_name
    if image_name:
        # イメージが消えた後に消す。ビルドが動いている間はロググループが書き足されうるため
        _delete_build_log_groups(ctx, image_name)


# --- 4. empty bucket ---------------------------------------------------------------
def _empty_bucket(ctx: lc.Context) -> None:
    bucket = ctx.record.output("artifact_bucket")
    if not bucket:
        ctx.console.say("artifact のバケットの名前が記録に無い（1 回目の apply の途中で止まった）。destroy に任せる")
        return
    result = ctx.aws("s3", "rm", f"s3://{bucket}", "--recursive")
    if not result.ok and not result.mentions("NoSuchBucket"):
        raise lc.StepFailed.from_command(result, ctx.log_label())


# --- 5. destroy -------------------------------------------------------------------
def _keep_outputs(ctx: lc.Context, outputs: dict) -> None:
    """output を記録に写す。destroy の後は読めないので、その前に保つ。"""
    record = ctx.record
    record.set("outputs", {**(record.get("outputs") or {}), **lc.recorded_outputs(outputs)})
    if not record.get("environmentName"):
        record.set("environmentName", lc.environment_from_image_name(outputs.get("image_name")))
    ctx.save()


def _destroy(ctx: lc.Context) -> None:
    _keep_outputs(ctx, lc.read_outputs(ctx))
    lc.require_ok(ctx, ctx.terraform("destroy", "-auto-approve", "-input=false", "-no-color"))


# --- 6. check leftovers -----------------------------------------------------------
def _view(record: lc.Progress | None, environment: str | None) -> lc.EnvironmentView:
    image_name = record.output("image_name") if record else None
    if not image_name and environment:
        image_name = environment + lc.IMAGE_NAME_SUFFIX
    return lc.EnvironmentView(environment, image_name, record.get("imageArn") if record else None)


_MANUAL_CLEANUP = (
    "runbook の残存確認の節にある「手で消すコマンド」の表で消してから、"
    "python3 scripts/teardown.py --check-only で確かめ直す"
)
# 判定できないリージョンは手で消すものがあるとは限らない。権限の不足か接続の問題がほとんどなので、
# それを直して確かめ直す案内にする
_UNDETERMINED_GUIDE = (
    f"権限（{lc.OPT_STATUS_PERMISSION}）か接続を確かめて、"
    "python3 scripts/teardown.py --check-only で確かめ直す"
)


def _failure_lines(result: lc.LeftoverCheckResult) -> list[str]:
    """残存確認が失敗したときの理由と案内。残りと判定できないリージョンの両方があれば両方を出す。"""
    lines = []
    if any(row.count for row in result.rows):
        lines += ["この環境の課金の対象が残っている（標準出力の leftover の行）", _MANUAL_CLEANUP]
    if result.undetermined_regions:
        lines += ["有効かどうか判定できないリージョンがある（標準エラーの「有効かどうか判定できなかったリージョン」の行）",
                  _UNDETERMINED_GUIDE]
    return lines


def _check_leftovers(ctx: lc.Context) -> None:
    """残存 0 で判定できないリージョンも無いときだけ印を付ける。そうでなければ段の失敗にする。"""
    result = lc.count_leftovers(ctx, _view(ctx.record, ctx.record.get("environmentName")))
    if not lc.report_leftovers(ctx, result):
        raise lc.StepFailed(*_failure_lines(result))


STEPS = (
    lc.Step("labs-deleted", "delete labs", _delete_labs),
    lc.Step("instructor-row-deleted", "delete instructor row", _delete_instructor_row),
    lc.Step("image-deleted", "delete image", _delete_image),
    lc.Step("bucket-emptied", "empty bucket", _empty_bucket),
    lc.Step("destroyed", "destroy", _destroy),
    lc.Step("leftovers-checked", "check leftovers", _check_leftovers),
)


# --- 入口 ---------------------------------------------------------------------
def _parse(argv):
    parser = lc.ArgumentParser(prog="teardown.py", description="研修用ラボの一式を片付け、残存を確かめる")
    parser.add_argument("--yes", action="store_true", help="課金の対象を消す前の確認を飛ばす")
    parser.add_argument("--instructor-code", help="講師コード（記録が無いとき・記録のコードが無効なとき）")
    parser.add_argument("--check-only", action="store_true", help="片付けずに残存確認だけを行う")
    return parser.parse_args(argv)


def _find_image_arn(ctx: lc.Context, view: lc.EnvironmentView) -> str | None:
    if view.image_arn or not view.image_name:
        return view.image_arn
    found = lc.find_image(ctx, view.image_name)
    return found.get("imageArn") if found else None


def _check_only(ctx: lc.Context, record: lc.Progress | None, environment: str | None) -> int:
    """残存確認だけを行う。記録は読むだけで書かない。"""
    ctx.at(0, "check leftovers", "check-only")
    view = _view(record, environment)
    view = lc.EnvironmentView(view.environment_name, view.image_name, _find_image_arn(ctx, view))
    result = lc.count_leftovers(ctx, view)
    if lc.report_leftovers(ctx, result):
        return lc.EXIT_OK
    for line in _failure_lines(result):
        ctx.console.say(line)
    return lc.EXIT_STOPPED


def _fill_names(ctx: lc.Context, state: lc.StateView) -> None:
    """記録に無い名前を state・output・イメージの一覧から求めて書く（destroy の後の残存確認に要る）。"""
    record = ctx.record
    ctx.at(0, "prepare", "prepare")
    if record.has(lc.TEARDOWN, "destroyed"):
        return
    if not record.get("environmentName") and state.suffix:
        record.set("environmentName", f"{ctx.name_prefix}-{state.suffix}")
    if state.has_resources:
        _keep_outputs(ctx, lc.read_outputs(ctx))
    if not record.get("imageArn"):
        record.set("imageArn", _find_image_arn(ctx, _view(record, record.get("environmentName"))))
    ctx.save()


def _teardown(ctx: lc.Context, argv) -> int:
    args = _parse(argv)
    ctx.caller.add_secret(args.instructor_code)
    checked = lc.preflight(ctx, need_state=True)
    environment = lc.require_environment(checked.record, checked.state, ctx.name_prefix)
    if args.check_only:
        return _check_only(ctx, checked.record, environment)
    code, confirmed = _choose_code(checked.record, args.instructor_code)
    ctx.extra.update(code=code, code_confirmed=confirmed, given_code=args.instructor_code)
    lc.confirm(ctx, assume_yes=args.yes, action="課金の対象を消す。消したものは戻らない")
    with lc.RunLock(ctx):
        ctx.record = checked.record or lc.Progress.new(ctx.name_prefix, ctx.region)
        if set(ctx.record.steps(lc.TEARDOWN)) == set(lc.TEARDOWN_STEPS):
            ctx.console.say("片付けは済んでいる。残存確認だけをやり直す")
            return _check_only(ctx, ctx.record, ctx.record.get("environmentName"))
        _fill_names(ctx, checked.state)
        lc.run_steps(ctx, lc.TEARDOWN, STEPS)
    ctx.console.say("片付けが終わった。記録は残存確認のために残してある（次の立ち上げが退ける）")
    return lc.EXIT_OK


def main(argv=None, *, caller: lc.Caller | None = None, paths: lc.Paths | None = None) -> int:
    """片付けの入口。終了コード（0・1・2）を返す。単体テストは caller と paths を差し替える。"""
    ctx = lc.make_context("teardown", len(STEPS), caller=caller, paths=paths)
    return lc.run_main(ctx, lambda: _teardown(ctx, sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    lc.prepare_streams()
    raise SystemExit(main())
