"""講師向けの手順書 `verify/runbook.md` の文面を縛る。

手順書は実行されるコードを持たないので、機械で縛れるのは「書かれているべき条件が
書かれているか」と「書いてはいけないものが無いか」だけである。そこを 1 条件ずつ固定する。

**縛るのは条件で、言い方ではない。** 日本語の文を丸ごと照合すると、読みやすく直すたびに
赤くなる。だから確かめるのは、章と小節の見出し（`## ` と `### `）の並び、太字の印
（`**見えたら次へ**` と `**期待どおりでなかったら**`）、コードブロックの中のコマンドの形、
決まった語の有無までにする。

書いてはいけないもの（負の一覧）は、項目ごとに当て方の境界を決めてある。境界を全項目に
一律に掛けると、構造的に当たらない項目が出て、その項目は何も縛らなくなる。そうなって
いないことを、手順書の写しにその項目を 1 行足すと判定が落ちる、というテストで確かめる。
写しに掛ける判定の関数は、本物の手順書に掛けるものと同じものを使う。

作者の profile 名の語は、このファイルの 1 行にそのまま現れないよう、部品をつないで作る
（公開物の検査に、このファイル自身が当たらないようにするため）。秘匿値は書かない。

実 AWS にもネットワークにも触らない。読むのは手順書のテキストと、検査のスクリプト・
立ち上げと片付けの共通部品のソースだけである。
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

# `<repo>/tests/unit/test_runbook_verify_section.py` → parents[2] が repo の直下
_REPO_ROOT = Path(__file__).resolve().parents[2]
_RUNBOOK = _REPO_ROOT / "verify" / "runbook.md"
_SCANNER = _REPO_ROOT / "scripts" / "secret_scan.py"
_LAB_COMMON = _REPO_ROOT / "scripts" / "lab_common.py"

# 作者の profile 名（部品をつないで作る。上の docstring の理由）
_AUTHOR_PROFILE = "qi" + "ita"

# 章の並び。この順に現れる。「変数」の章は前提と立ち上げの間に挟まってよい
_CHAPTERS = ["前提", "立ち上げ", "確認", "継続運用", "片付け", "止まったとき", "ログを人に見せる前に"]

_NEXT_MARK = "**見えたら次へ**"
_STOP_MARK = "**期待どおりでなかったら**"
_SUBPROTOCOL = "lambda-microvms.authentication.<TOKEN>"

# 片付けのスクリプトが残存確認で出す種類（`scripts/lab_common.py` の count_leftovers）
_LEFTOVER_KINDS = (
    "lambda", "apigw", "dynamodb", "scheduler", "s3", "iam",
    "loggroup", "loggroup-image", "microvm", "image",
)

# 残存確認の小節から「飛ばしてよい」と読める語。課金の対象を残す分岐を書かないため
_SKIP_WORDS = ("省略", "スキップ", "飛ばし", "不要なら", "任意で")

# 書いてはいけないもの。(名前, 当て方, 写しに足して落ちることを確かめる 1 行)
_NEGATIVE = (
    # WebSocket の subprotocol の旧名
    ("old-subprotocol", re.compile(re.escape("aws.lambda.microvm.auth")), "subprotocol は aws.lambda.microvm.auth.<token>"),
    # reaper の応答の旧キー。後ろが英数字なら今のキー（reconciledLabs）なので当てない
    ("old-reaper-key", re.compile(r"reconciled(?![A-Za-z0-9])"), "応答の reconciled が 1 以上"),
    # destroy で消える表の数の旧い書き方（今は labs・codes・progress の 3 表）
    ("old-table-count", re.compile(re.escape("DynamoDB×2")), "DynamoDB×2(labs/codes) が消える"),
    # 「失効するので写ってもよい」の旧い基準
    ("old-mask-ok", re.compile(re.escape("写ってもよい")), "コードは destroy で失効するので写ってもよい"),
    ("old-mask-ok-2", re.compile(re.escape("写ってもOK")), "コードは失効するので写ってもOK"),
    ("old-mask-optional", re.compile(re.escape("マスク必須ではない")), "接尾辞はマスク必須ではない"),
    # 旧節の見出し（行頭の ## だけ。本文で旧名に触れることは縛らない）
    ("old-heading", re.compile(r"(?m)^## VERIFY-"), "## VERIFY-00: 前提確認"),
    # repo の外のパス。前が英数字か / なら別の語の一部（framework/ など）なので当てない
    ("outside-infra", re.compile(r"(?<![A-Za-z0-9/])infra/"), "pwsh infra/capture.ps1 を通す"),
    ("outside-work", re.compile(r"(?<![A-Za-z0-9/])work/"), "cd work/lambda-microvms-traininglab"),
    ("outside-builder", re.compile(r"(?<![A-Za-z0-9/])builder/"), "builder/ の手順を見る"),
    # 作者の記録と作者向けの手順書（どちらも公開物に入らない）
    ("evidence", re.compile(re.escape("evidence/")), "出力を evidence/VERIFY-01.log に残す"),
    ("release-check", re.compile(re.escape("release-check.md")), "作者は verify/release-check.md を見る"),
    # 共有の場所への書き出しと、コマンドの行をそのまま端末に出す設定
    ("tmp", re.compile(re.escape("/tmp/")), "curl -s -o /tmp/labs.json"),
    ("set-x", re.compile(r"set -x"), "set -x"),
    # 配布コードの変数を表示する形（波括弧のあり・なしの両方）
    ("echo-code", re.compile(r"\b(?:echo|printf)\b[^\n]*\$\{?[A-Z0-9_]*CODE\b"), 'echo "$INSTRUCTOR_CODE"'),
    # 実装済みのものを「次の版で」と書いた旧い記述
    ("old-next-iteration", re.compile(r"次\s?iteration"), "講師 roster の per-Q 列は次iterationで出す"),
    ("old-per-lab", re.compile(r"per-lab\s?メモリ完結"), "進捗は per-lab メモリ完結"),
)

# echo-code は波括弧の形も当てる
_ECHO_BRACE = 'printf "%s\\n" "${TRAINEE_CODE}"'

# --profile と --region の後ろの値。直後が英数字かハイフンなら別の引数名なので当てない
_FLAG_VALUE = re.compile(r"--(?P<flag>profile|region)(?![A-Za-z0-9-])[ \t]*=?[ \t]*(?P<value>\S*)")
# コードブロックに直書きされたリージョン名（us-east-1・ap-northeast-1 の形）
_REGION_LITERAL = re.compile(r"(?<![A-Za-z0-9-])[a-z]{2}-[a-z]+-[0-9](?![0-9A-Za-z])")


# --- 読み方 ------------------------------------------------------------------------
def _runbook() -> str:
    return _RUNBOOK.read_text(encoding="utf-8")


def _split(text: str, marker: str) -> list[tuple[str, str]]:
    """`marker`（`## ` か `### `）の見出しで区切り、(見出しの語, 本文) の一覧にする。

    本文は見出しの次の行から、次の同じ深さの見出しの手前まで。コードブロックの中の行は
    見出しとみなさない（シェルのコメント `## ...` を章と読まないため）。
    """
    parts: list[tuple[str, list[str]]] = []
    fenced = False
    for line in text.split("\n"):
        if line.startswith("```"):
            fenced = not fenced
        if not fenced and line.startswith(marker):
            parts.append((line[len(marker):].strip(), []))
        elif parts:
            parts[-1][1].append(line)
    return [(title, "\n".join(body)) for title, body in parts]


def _chapters(text: str) -> list[tuple[str, str]]:
    return _split(text, "## ")


def _chapter(text: str, title: str) -> str:
    bodies = [body for name, body in _chapters(text) if name == title]
    assert len(bodies) == 1, f"章 {title!r} が {len(bodies)} 個ある"
    return bodies[0]


def _subsections(body: str) -> list[tuple[str, str]]:
    return _split(body, "### ")


def _code_blocks(text: str) -> list[str]:
    """フェンスで囲んだコードブロックの中の行だけを返す。"""
    lines, fenced = [], False
    for line in text.split("\n"):
        if line.startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            lines.append(line)
    return lines


def _paragraph_after(body: str, mark: str) -> str:
    """`mark` から次の空行の手前までを返す（印が無ければ空）。"""
    start = body.find(mark)
    if start == -1:
        return ""
    end = body.find("\n\n", start)
    return body[start:] if end == -1 else body[start:end]


def _with_code(text: str, line: str) -> str:
    return text + "\n```bash\n" + line + "\n```\n"


def _with_line(text: str, line: str) -> str:
    return text + "\n" + line + "\n"


def _scan_kinds() -> list[str]:
    """公開物の検査の 11 種の名前。検査のスクリプトの一覧から読み、ここに直書きしない。"""
    spec = importlib.util.spec_from_file_location("secret_scan_for_runbook_test", _SCANNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return [kind for kind, _ in module._PATTERN_CHECKS] + list(module._REAL_VALUE_KINDS.values())


# --- 判定（本物にも写しにも同じものを掛ける） ---------------------------------------
def chapter_order_problems(text: str) -> list[str]:
    titles = [title for title, _ in _chapters(text)]
    problems = [f"章 {name!r} が無い" for name in _CHAPTERS if name not in titles]
    if problems:
        return problems
    positions = [titles.index(name) for name in _CHAPTERS]
    return [] if positions == sorted(positions) else [f"章の並びが {titles}"]


def negative_hits(text: str) -> set[str]:
    return {name for name, pattern, _ in _NEGATIVE if pattern.search(text)}


def hardcoded_value_problems(text: str) -> list[str]:
    """profile とリージョンの直書き。作者の profile 名は全文で、引数の値はコードブロックで見る。

    引数の値を見るのをコードブロックに限るのは、地の文の「--region を付ける」のような
    説明を直書きと読まないため。値は `$` か `"$` で始まる変数だけを許す。
    """
    problems = []
    if re.search(rf"(?<![A-Za-z0-9_-]){_AUTHOR_PROFILE}(?![A-Za-z0-9_-])", text):
        problems.append("作者の profile 名がある")
    for line in _code_blocks(text):
        for match in _FLAG_VALUE.finditer(line):
            if not match.group("value").startswith(("$", '"$')):
                problems.append(f"--{match.group('flag')} が変数でない: {line.strip()}")
        if _REGION_LITERAL.search(line):
            problems.append(f"コードブロックにリージョン名がある: {line.strip()}")
    return problems


def script_only_problems(text: str) -> list[str]:
    """立ち上げと片付けはスクリプトの呼び出しだけで書く。"""
    problems = []
    bootstrap = _chapter(text, "立ち上げ")
    teardown = _chapter(text, "片付け")
    for needle in ("scripts/bootstrap.py", "api_endpoint=", "instructor_code=", "read -rs"):
        if needle not in bootstrap:
            problems.append(f"立ち上げの章に {needle} が無い")
    for needle in ("scripts/teardown.py", "--check-only", "leftovers=0"):
        if needle not in teardown:
            problems.append(f"片付けの章に {needle} が無い")
    code = "\n".join(_code_blocks(text))
    for command in ("terraform apply", "terraform destroy", "create-microvm-image"):
        if command in code:
            problems.append(f"コードブロックで {command} を手で打っている")
    return problems


def check_step_problems(text: str) -> list[str]:
    """確認の章の各小節に、2 つの印と、期待どおりでなかったときの行き先（片付け）がある。"""
    steps = _subsections(_chapter(text, "確認"))
    problems = [] if steps else ["確認の章に小節が無い"]
    for title, body in steps:
        if _NEXT_MARK not in body:
            problems.append(f"{title}: {_NEXT_MARK} が無い")
        if "片付け" not in _paragraph_after(body, _STOP_MARK):
            problems.append(f"{title}: {_STOP_MARK} の段落に片付けへの行き先が無い")
    return problems


def _find_step(steps, predicate) -> str | None:
    return next((body for title, body in steps if predicate(title, body)), None)


def four_checks_problems(text: str) -> list[str]:
    """旧節にしか無かった 4 つの確認の小節がある。"""
    steps = _subsections(_chapter(text, "確認"))
    found = {
        "中断と再開": _find_step(steps, lambda t, b: "suspend" in b.lower() and "resume" in b.lower()),
        "reaper": _find_step(steps, lambda t, b: "reaper" in t),
        "401": _find_step(steps, lambda t, b: "401" in t and "403" in b),
        "講師一覧": _find_step(steps, lambda t, b: "講師一覧" in t and "progress" in b),
    }
    return [f"{name} の確認の小節が無い" for name, body in found.items() if body is None]


def reaper_problems(text: str) -> list[str]:
    """reaper の確認は、行を作らない条件式・元の値の控え・応答の今のキーで書く。"""
    steps = _subsections(_chapter(text, "確認"))
    body = _find_step(steps, lambda t, b: "reaper" in t) or ""
    problems = []
    for needle in ("attribute_exists(labId)", "$ORIG_STATE", "reconciledLabs", "teardownLabs", "$LAB_ID"):
        if needle not in body:
            problems.append(f"reaper の小節に {needle} が無い")
    return problems


def drift_problems(text: str) -> list[str]:
    """実装と文書のずれを直した記述がある（3 表・応答のキー・配布コードの形・subprotocol）。"""
    lines = text.split("\n")
    problems = []
    if not any(all(name in line for name in ("labs", "codes", "progress")) for line in lines):
        problems.append("labs・codes・progress の 3 表を並べた行が無い")
    for needle in ("reconciledLabs", "teardownLabs.expired", _SUBPROTOCOL):
        if needle not in text:
            problems.append(f"{needle} が無い")
    for prefix in ("lab-", "inst-"):
        if not any(prefix in line and "16 進 6 桁" in line for line in lines):
            problems.append(f"配布コードの形（{prefix} と 16 進 6 桁）が無い")
    return problems


def mask_problems(text: str, kinds: list[str]) -> list[str]:
    """マスクの基準は 1 つの章だけが述べ、検査の 11 種と呼び方がそろう。

    「token」と「hex64」は普通の語や別の文脈にも出るので、どの章が基準を述べているかの
    判定には、ハイフンを含む種類の名前だけを使う。
    """
    distinctive = [kind for kind in kinds if "-" in kind]
    chapters = [(t, b) for t, b in _chapters(text) if any(kind in b for kind in distinctive)]
    if len(chapters) != 1:
        return [f"マスクの基準を述べる章が {[t for t, _ in chapters]}"]
    title, body = chapters[0]
    problems = [] if title == "ログを人に見せる前に" else [f"マスクの基準が {title!r} の章にある"]
    problems += [f"マスクの章に {kind} が無い" for kind in kinds if f"`{kind}`" not in body]
    for needle in ("scripts/secret_scan.py", "LOG_DIR", "verify/.bootstrap-logs"):
        if needle not in body:
            problems.append(f"マスクの章に {needle} が無い")
    return problems


def _leftover_block(text: str) -> str:
    steps = _subsections(_chapter(text, "片付け"))
    return _find_step(steps, lambda t, b: t == "残存確認") or ""


def leftover_problems(text: str) -> list[str]:
    """残存確認の小節に、種類ごとの手で消すコマンドの表があり、飛ばしてよい分岐が無い。"""
    block = _leftover_block(text)
    if not block:
        return ["片付けの章に残存確認の小節が無い"]
    problems = [f"手で消すコマンドの表に {kind} の行が無い" for kind in _LEFTOVER_KINDS if f"| `{kind}` |" not in block]
    problems += [f"残存確認に飛ばしてよいと読める語 {word!r} がある" for word in _SKIP_WORDS if word in block]
    if "--check-only" not in block:
        problems.append("残存確認に --check-only での確かめ直しが無い")
    return problems


def variable_problems(text: str) -> list[str]:
    """変数は冒頭の 1 か所で決める。リージョンは tfvars から、名前は terraform output から読む。"""
    code = _code_blocks(text)
    problems = []
    if not any(line.startswith("REGION=") and "verify/terraform.tfvars" in line for line in code):
        problems.append("REGION を verify/terraform.tfvars から読む行が無い")
    if not any("terraform -chdir=verify output -raw" in line for line in code):
        problems.append("名前を terraform output から読む行が無い")
    if not any(line.startswith("LOG_DIR=") for line in code):
        problems.append("LOG_DIR を決める行が無い")
    return problems


# --- 本物の手順書 --------------------------------------------------------------------
def test_chapters_are_in_order():
    """章が 前提 → 立ち上げ → 確認 → 継続運用 → 片付け → 止まったとき → ログを人に見せる前に の順。"""
    assert chapter_order_problems(_runbook()) == []


def test_negative_list_is_clean():
    """書いてはいけないもの（旧名・旧い基準・repo の外・作者の記録・値の表示）が 1 つも無い。"""
    assert negative_hits(_runbook()) == set()


def test_profile_and_region_are_not_hardcoded():
    """作者の profile 名が無く、--profile と --region の値は変数だけ、コードにリージョン名が無い。"""
    assert hardcoded_value_problems(_runbook()) == []


def test_bootstrap_and_teardown_are_script_calls():
    """立ち上げと片付けはスクリプトの呼び出しで、apply・destroy・イメージの作成を手で打たない。"""
    assert script_only_problems(_runbook()) == []


def test_every_check_step_has_both_marks():
    """確認の章のどの小節にも、見えたら次へと、期待どおりでなかったら（片付けへ）がある。"""
    assert check_step_problems(_runbook()) == []


def test_four_checks_from_the_old_sections_are_present():
    """中断と再開・reaper・コード無しで 401・講師一覧の 4 つの確認がある。"""
    assert four_checks_problems(_runbook()) == []


def test_reaper_check_guards_the_ledger():
    """reaper の確認は条件式で行を作らず、元の state を控えて判定と戻しに使う。"""
    assert reaper_problems(_runbook()) == []


def test_drift_with_the_implementation_is_fixed():
    """3 表・reaper の応答のキー・配布コードの形・subprotocol が実装と同じ。"""
    assert drift_problems(_runbook()) == []


def test_single_mask_criterion_matches_the_scanner():
    """マスクの基準は 1 つの章だけにあり、検査の 11 種の名前と呼び方がそろう。"""
    kinds = _scan_kinds()
    assert len(kinds) == 11
    assert mask_problems(_runbook(), kinds) == []


def test_leftover_table_covers_every_kind():
    """残存確認に種類ごとの手で消すコマンドの表があり、--check-only で確かめ直す。"""
    assert leftover_problems(_runbook()) == []


def test_leftover_kinds_are_the_scripts_kinds():
    """表が並べる種類は、片付けのスクリプトが出す種類の名前と同じ（スクリプト側の改名に気づくため）。"""
    source = _LAB_COMMON.read_text(encoding="utf-8")
    for kind in _LEFTOVER_KINDS:
        assert f'"{kind}"' in source, kind


def test_variables_are_decided_in_one_place():
    """REGION は tfvars から、名前は terraform output から読み、LOG_DIR を決める。"""
    assert variable_problems(_runbook()) == []


# --- 写しに足すと落ちる ----------------------------------------------------------------
@pytest.mark.parametrize(("name", "line"), [(name, line) for name, _, line in _NEGATIVE], ids=[n for n, _, _ in _NEGATIVE])
def test_each_negative_item_fails_when_added(name, line):
    """負の一覧の各項目は、写しに 1 行足すとその項目で落ちる（何も縛らない項目を作らない）。"""
    assert name not in negative_hits(_runbook())
    assert name in negative_hits(_with_line(_runbook(), line))


def test_echo_code_with_braces_fails_when_added():
    """配布コードの変数は、波括弧で囲んで printf に渡す形でも落ちる。"""
    assert "echo-code" in negative_hits(_with_code(_runbook(), _ECHO_BRACE))


@pytest.mark.parametrize(
    "boundary_ok",
    ["framework/ の中", "reconciledLabs が 0", "src/infra/ の話", "## 前提の補足ではない VERIFY-"],
)
def test_negative_boundaries_do_not_hit_neighbours(boundary_ok):
    """境界の外にある語（別の語の一部・今のキー・行頭でない旧見出し）には当てない。"""
    assert negative_hits(boundary_ok) == set()


def test_adding_author_profile_fails():
    """`--profile` と作者の profile 名を 1 行足すと落ちる（コードブロックでも地の文でも）。"""
    added = f"aws sts get-caller-identity --profile {_AUTHOR_PROFILE}"
    assert hardcoded_value_problems(_with_code(_runbook(), added))
    assert hardcoded_value_problems(_with_line(_runbook(), added))


@pytest.mark.parametrize(
    "line",
    [
        'aws dynamodb list-tables --region ap-northeast-1',
        'aws dynamodb list-tables --region=us-east-1',
        "aws dynamodb list-tables --region '$REGION'",
        'aws dynamodb list-tables --region \\',
        'aws s3 ls --profile "default"',
        'IMAGE="arn:aws:lambda:eu-west-1:aws:microvm-image:al2023-1"',
    ],
)
def test_hardcoded_flags_and_region_names_fail_in_code(line):
    """コードブロックの中の直書き（値・= の形・引用符で展開されない形・行継続・リージョン名）は落ちる。"""
    assert hardcoded_value_problems(_with_code(_runbook(), line))


@pytest.mark.parametrize(
    "line",
    ['aws dynamodb list-tables --region "$REGION"', "aws dynamodb list-tables --region $R", "aws s3 ls --region-name x"],
)
def test_variable_flags_pass_in_code(line):
    """変数で渡す形と、別の引数名（--region-name）は通る。"""
    assert hardcoded_value_problems(_with_code(_runbook(), line)) == []


def test_prose_mention_of_the_flag_passes():
    """地の文で引数の名前に触れるだけなら直書きとみなさない（コードブロックに限る理由）。"""
    assert hardcoded_value_problems(_with_line(_runbook(), "AWS CLI の --region を付けて呼ぶ")) == []


@pytest.mark.parametrize("command", ["terraform apply -auto-approve", "terraform destroy -auto-approve", "aws lambda-microvms create-microvm-image --name x"])
def test_manual_build_commands_fail_when_added(command):
    """立ち上げと片付けを手で打つコマンドを足すと落ちる。"""
    assert script_only_problems(_with_code(_runbook(), command))


def test_removing_a_mark_from_a_check_step_fails():
    """確認の小節から印を 1 つ消すと落ちる（章の前置きの印ではなく、最初の小節の印を消す）。"""
    text = _runbook()
    first = text.index(_NEXT_MARK, text.index("\n### ", text.index("## 確認")))
    assert check_step_problems(text[:first] + text[first + len(_NEXT_MARK):])


def test_check_step_without_cleanup_destination_fails():
    """期待どおりでなかったらの段落に片付けへの行き先が無い小節を足すと落ちる。"""
    text = _runbook()
    extra = f"### 追加の確認\n\n{_NEXT_MARK}: 200\n\n{_STOP_MARK}: 調べ直す。\n\n"
    position = text.index("## 継続運用")
    assert check_step_problems(text[:position] + extra + text[position:])


def test_reaper_check_without_condition_fails():
    """reaper の確認から行を作らない条件式を消すと落ちる。"""
    text = _runbook().replace("attribute_exists(labId)", "")
    assert reaper_problems(text)


def test_second_mask_chapter_fails():
    """マスクの基準を述べる章が 2 つになると落ちる。"""
    kinds = _scan_kinds()
    text = _with_line(_runbook(), "## 付録\n\n`account-id` と `account-arn` だけ消せばよい")
    assert mask_problems(text, kinds)


def test_mask_chapter_missing_a_kind_fails():
    """マスクの章から検査の種類を 1 つ消すと落ちる。"""
    kinds = _scan_kinds()
    assert mask_problems(_runbook().replace("`real-value-profile`", "`profile`"), kinds)


def test_skip_word_in_leftover_check_fails():
    """残存確認の小節に飛ばしてよいと読める語を足すと落ちる。"""
    text = _runbook()
    position = text.index("## 止まったとき")
    assert leftover_problems(text[:position] + "残存が 1 件なら省略してよい。\n\n" + text[position:])


def test_chapter_out_of_order_fails():
    """章の並びが入れ替わると落ちる。"""
    text = _runbook().replace("## 片付け\n", "## 片付けX\n").replace("## 前提\n", "## 片付け\n", 1)
    assert chapter_order_problems(text)
