"""公開用の文書（README・LICENSE・NOTICE・SECURITY.md・設計の要約・調査メモ）の文面を縛る。

文書は実行されるコードを持たないので、機械で縛れるのは「書かれているべき条件が書かれて
いるか」と「書いてはいけないものが無いか」だけである。`verify/runbook.md` の文面テストと
同じく、**縛るのは条件で、言い方ではない。** 見出しの有無・表の 1 列目・決まった語・
コードブロックの中の形までを見て、日本語の文を丸ごと照合することはしない。

どの判定も、本物の文書に掛けて通ることと、写しに 1 行足すか消すと落ちることの両方を
確かめる。写しに掛ける判定の関数は、本物に掛けるものと同じものを使う。中身の無い判定
（何を書いても通るもの）を作らないため。

正本は文書の外から読む。対応リージョンの一覧と AWS CLI の下限は `scripts/lab_common.py`
を、Terraform の下限と resource の種類は `verify/main.tf` を、公開物から外すものは
`release-exclude.txt` を読む。テストの中にリージョン名と除外の項目を直書きしない。

除外の項目の読み方は、公開物を作る道具（`release/release_publish.py`）と同じ規則で書き直して
いる。道具そのものを import しないのは、道具が公開物に入らず、公開物の中でこのテストが
落ちるため。`verify/release-check.md` と社内向けの文書の存在も前提にしない。

作者の profile 名の語は、このファイルの 1 行にそのまま現れないよう、部品をつないで作る
（公開物の検査に、このファイル自身が当たらないようにするため）。

実 AWS にもネットワークにも触らない。読むのは repo の中のファイルだけである。
"""

from __future__ import annotations

import dataclasses
import importlib
import re
import sys
import unicodedata
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from posixpath import normpath

import pytest

# `<repo>/tests/unit/test_readme.py` → parents[2] が repo の直下
_REPO_ROOT = Path(__file__).resolve().parents[2]
_README = _REPO_ROOT / "README.md"
_DESIGN = _REPO_ROOT / "docs" / "design.md"
_PROBE_MEMO = _REPO_ROOT / "verify" / "docs" / "調査_2026-07-07_microvms-ready-hook-probe.md"
_MAIN_TF = _REPO_ROOT / "verify" / "main.tf"
_EXCLUDE = _REPO_ROOT / "release-exclude.txt"
_LAB_COMMON = _REPO_ROOT / "scripts" / "lab_common.py"
_DIAGRAMS = ("構成図.drawio", "構成図-v2.drawio")

# 作者の profile 名（部品をつないで作る。上の docstring の理由）
_AUTHOR_PROFILE = "qi" + "ita"

# README の節。並びは縛らない（講師が読む順に合わせて書き手が決める）
_SECTIONS = (
    "前提", "権限", "対応リージョン", "費用", "ローカル試作", "立ち上げ", "片付け", "state",
    "既知の制約と範囲外", "許諾", "取り込みの方針",
)

# verify/main.tf の resource の種類の接頭辞 → README の権限の表の 1 列目に書くサービスの名前。
# `aws_` で始まらない種類（random_id など）は AWS のサービスではないので対象外。
# この表に無い `aws_` の種類が main.tf に現れたら落とす（黙って飛ばすと表の漏れに気づけない）。
_RESOURCE_SERVICES = (
    ("aws_apigatewayv2_", "API Gateway"),
    ("aws_cloudwatch_log_group", "CloudWatch Logs"),
    ("aws_dynamodb_", "DynamoDB"),
    ("aws_iam_", "IAM"),
    ("aws_lambda_", "Lambda"),
    ("aws_s3_", "S3"),
    ("aws_scheduler_", "EventBridge Scheduler"),
)
# Terraform の resource には現れず、立ち上げと片付けのスクリプトだけが AWS CLI で呼ぶサービス。
# Lambda MicroVMs はイメージと MicroVM を作って消すため、STS は認証が通っているかを確かめるため
_SCRIPT_ONLY_SERVICES = ("Lambda MicroVMs", "STS")

# 設計の要約の 6 つの判断。それぞれが `## ` の見出しの中に現れる
_DECISIONS = (
    "WebSocket 直結", "authorizer と二層コード", "結果キャッシュ 0 秒", "/admin/init での初期化",
    "削除の順番", "進捗の一覧への相乗り",
)

# Apache License 2.0 の条項 1〜9 の見出し
_APACHE_SECTIONS = (
    "1. Definitions.", "2. Grant of Copyright License.", "3. Grant of Patent License.",
    "4. Redistribution.", "5. Submission of Contributions.", "6. Trademarks.",
    "7. Disclaimer of Warranty.", "8. Limitation of Liability.",
    "9. Accepting Warranty or Additional Liability.",
)
_NOTICE_NEEDLES = (
    "src/orchestrator/botocore-models/", "src/reaper/botocore-models/", "Apache License",
    "Amazon.com, Inc.", "LICENSES/Apache-2.0.txt",
)

_REGION_LITERAL = re.compile(r"(?<![A-Za-z0-9-])[a-z]{2}-[a-z]+-[0-9](?![0-9A-Za-z])")
_URL = re.compile(r"https://[^\s`<>)）]+")
_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
# 金額は USD と $ の直後の数字に加えて、¥ の直後の数字と、数字の直後の「円」も数える
# （円で書いた概算にも、ドルの概算と同じく算出日と出典を求めるため）
_AMOUNT = re.compile(r"(?:\$|USD|¥)\s?\d|\d\s?円")

# 対応リージョンの表の 3 列目（有効化）に書いてよい値。「要る」は opt-in のリージョンにだけ付ける
_OPT_IN_NEEDED, _OPT_IN_NOT_NEEDED = "要る", "不要"

# 費用の節で、単価の行と概算の行を持つ小節の見出しと、表の 1 列目の名前
_PRICE_SUBSECTION = "ラボ 1 台 1 時間あたり"
_VCPU_PRICE_ROW, _GB_PRICE_ROW = "vCPU 秒の単価", "GB 秒の単価"
_USD_VALUE = re.compile(r"USD\s*(\d+(?:\.\d+)?)")
# 概算の行の式「(n × a + m × b) × 3600 = 約 USD x」
_ESTIMATE = re.compile(
    r"\(\s*(?P<vcpus>\d+)\s*×\s*(?P<vcpu_price>\d+(?:\.\d+)?)\s*\+\s*(?P<gbs>\d+)\s*×\s*(?P<gb_price>\d+(?:\.\d+)?)\s*\)"
    r"\s*×\s*3600\s*=\s*約\s*USD\s*(?P<total>\d+(?:\.\d+)?)"
)
# 概算の行のつもりで書いたと分かる印。式の形に合わないのにこれがある行は、読めないとして落とす
_ESTIMATE_HINT = re.compile(r"約\s*USD|×\s*3600")

# 対応リージョンの節の外でリージョン名を書いてよい例示の形。「例:」「例：」「例として」は、直前が
# 漢字・かな・英数字なら別の語の一部（「事例:」「一例として」など）とみなして許さない。行頭・空白・
# 句読点・括弧の後だけ通す。「（例）」は括弧で語の外に出ているので、直前に何があっても通す
# （「リージョン（例）」のように語の直後に添える書き方があるため）
_EXAMPLE_MARK = re.compile(
    r"（例）"
    r"|(?<![0-9A-Za-z０-９Ａ-Ｚａ-ｚ々぀-ヿ㐀-䶿一-鿿])(?:例[:：]|例として)"
)

# 調査メモに残してはいけない、記事の計画と社内の工程名の語。出典を指す「第三者記事」などは許す
_PROBE_MEMO_WORDS = ("記事化", "記事内", "記事の主張", "記事の目玉")
_PHASE_NAME = re.compile(r"Phase\s*\d")
# 記事を載せるサイトの名前（大文字小文字を区別しない）。1 つ目は作者の profile 名と同じ語なので
# 部品をつないで作る（上の docstring の理由）
_SITE_NAMES = ("qi" + "ita", "zenn")
_VERSION_FLOOR = re.compile(r"(\d+(?:\.\d+)+)\s*以上")
_FLAG_VALUE = re.compile(r"--(?P<flag>profile|region)(?![A-Za-z0-9-])[ \t]*=?[ \t]*(?P<value>\S*)")
_LINK = re.compile(r"\]\(([^)\s]+)\)")
_BACKTICK = re.compile(r"`([^`\n]+)`")
# 記録の ID の形（`ADR-` と番号、`BR`・`NFR`・`FR`・`AC` の後ろに数字が続くもの）
_RECORD_ID = re.compile(r"(?<![A-Za-z])(?:ADR-|NFR|BR|FR|AC)\d")
# 内部の枝とパス。前が英数字・ハイフン・/ なら別の語の一部（aws-builders・framework/ など）
_INTERNAL_REFS = (
    ("builder", re.compile(r"(?<![A-Za-z0-9/-])builder(?![A-Za-z0-9-])")),
    ("work/", re.compile(r"(?<![A-Za-z0-9/-])work/")),
)


# --- 読み方 ------------------------------------------------------------------------
def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _split(text: str, marker: str) -> list[tuple[str, str]]:
    """`marker`（`## ` か `### `）の見出しで区切る。コードブロックの中の行は見出しとみなさない。"""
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


def _section(text: str, title: str) -> str:
    bodies = [body for name, body in _split(text, "## ") if name == title]
    return bodies[0] if len(bodies) == 1 else ""


def _code_blocks(text: str) -> list[str]:
    lines, fenced = [], False
    for line in text.split("\n"):
        if line.startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            lines.append(line)
    return lines


def _first_column(body: str) -> list[str]:
    """表の行の 1 列目（見出しの行と区切りの行は除く）。"""
    return [cells[0] for cells in _table_rows(body)]


def _table_rows(body: str) -> list[list[str]]:
    """表の行ごとのセルの並び（見出しの行と区切りの行は除く）。1 列目が空の行も除く。"""
    rows = []
    for line in body.split("\n"):
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if cells[0] and not set(cells[0]) <= set("-: "):
            rows.append(cells)
    return rows[1:] if rows else []


def _load_lab_common():
    """`scripts/lab_common.py` を、ほかの単体テストと同じ名前（lab_common）で読む。

    dataclass を持つモジュールは sys.modules に載っていないと読み込めないので、ファイルから
    直に実行せず、scripts/ を探す場所に足して import する（同じモジュールを 2 回読まない）。
    """
    scripts = str(_LAB_COMMON.parent)
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    return importlib.import_module("lab_common")


_LC = _load_lab_common()


def _with_line(text: str, line: str) -> str:
    return text + "\n" + line + "\n"


def _with_code(text: str, line: str) -> str:
    return text + "\n```bash\n" + line + "\n```\n"


def _insert_in_section(text: str, title: str, line: str) -> str:
    """`## title` の見出しの直後に 1 行足す。"""
    heading = f"## {title}\n"
    position = text.index(heading) + len(heading)
    return text[:position] + "\n" + line + "\n" + text[position:]


# --- 除外の項目（公開物を作る道具と同じ規則） -----------------------------------------
def _exclude_patterns(text: str) -> list[str]:
    lines = (line.strip() for line in text.split("\n"))
    return [line for line in lines if line and not line.startswith("#")]


def _compile_pattern(pattern: str) -> re.Pattern:
    """`/` で終われば下すべて、`*` は 1 つの区切りの中の任意の文字列、それ以外はちょうどその名前。"""
    is_directory = pattern.endswith("/")
    body = unicodedata.normalize("NFC", pattern[:-1] if is_directory else pattern)
    regex = "".join("[^/]*" if char == "*" else re.escape(char) for char in body)
    if is_directory:
        regex += "(?:/.*)?"
    return re.compile(regex, re.DOTALL)


def _path_candidates(text: str, base: str) -> list[str]:
    """リンクの行き先と、バッククォートの中の `/` か `.` を含む語を、repo の直下からのパスにする。

    リンクは文書の置き場所（`base`）から解き、`#` 以降を外す。外の URL は対象にしない。
    """
    found = []
    for target in _LINK.findall(text):
        target = target.split("#", 1)[0]
        if target and "://" not in target:
            found.append(normpath(f"{base}/{target}" if base else target))
    for span in _BACKTICK.findall(text):
        for word in span.split():
            if ("/" in word or "." in word) and "://" not in word:
                found.append(word.removeprefix("./").lstrip("/"))
    return [unicodedata.normalize("NFC", path) for path in found]


# --- 判定（本物にも写しにも同じものを掛ける） ---------------------------------------
def english_summary_problems(text: str) -> list[str]:
    """最初の見出しの直後の段落が ASCII だけで、`Lambda MicroVMs` を含む。"""
    after = text.split("\n", 1)[1] if text.startswith("# ") else ""
    paragraph = after.strip().split("\n\n", 1)[0]
    problems = []
    if not paragraph or not paragraph.isascii():
        problems.append("冒頭の段落が英語（ASCII）だけになっていない")
    if "Lambda MicroVMs" not in paragraph:
        problems.append("冒頭の段落に Lambda MicroVMs が無い")
    return problems


def section_problems(text: str) -> list[str]:
    titles = [title for title, _ in _split(text, "## ")]
    return [f"節 {name!r} が無い" for name in _SECTIONS if titles.count(name) != 1]


def _source_urls(listing) -> list[str]:
    return [url.rstrip("。、") for url in _URL.findall(listing.source)]


def region_problems(text: str, listing) -> list[str]:
    """対応リージョンの節の一覧の集合と日付が正本と一致し、正本の出典の URL が節にある。

    出典に URL が無いとき（確かめ直せなかったとき）は、URL の照合はしない。
    """
    body = _section(text, "対応リージョン")
    found = set(_REGION_LITERAL.findall(body))
    problems = []
    if found != set(listing.regions):
        problems.append(f"一覧が正本と違う（足りない {sorted(set(listing.regions) - found)}・余分 {sorted(found - set(listing.regions))}）")
    if listing.checked_on not in body:
        problems.append(f"確かめた日付 {listing.checked_on} が無い")
    problems += [f"出典の URL {url} が無い" for url in _source_urls(listing) if url not in body]
    return problems + _opt_in_column_problems(body, listing)


def _opt_in_column_problems(body: str, listing) -> list[str]:
    """表の 1 列目のコードと 3 列目（有効化）を組で読み、「要る」の集合が opt_in_regions と一致する。

    集合の比較だけでは同じリージョンの行が 2 つあっても気づけないので、行の数も一覧の数と比べる。
    """
    rows = [cells for cells in _table_rows(body) if _REGION_LITERAL.fullmatch(cells[0].strip("`"))]
    problems = []
    if len(rows) != len(listing.regions):
        problems.append(f"表の行の数が {len(rows)}（正しくは {len(listing.regions)}）")
    needed = set()
    for cells in rows:
        region = cells[0].strip("`")
        value = cells[2] if len(cells) >= 3 else None
        if value == _OPT_IN_NEEDED:
            needed.add(region)
        elif value != _OPT_IN_NOT_NEEDED:
            problems.append(f"{region} の有効化の列が「{_OPT_IN_NEEDED}」でも「{_OPT_IN_NOT_NEEDED}」でもない（{value}）")
    if needed != set(listing.opt_in_regions):
        problems.append(
            f"有効化が「{_OPT_IN_NEEDED}」のリージョンが正本の opt-in と違う"
            f"（足りない {sorted(set(listing.opt_in_regions) - needed)}・余分 {sorted(needed - set(listing.opt_in_regions))}）"
        )
    return problems


def expected_services(main_tf: str) -> tuple[set[str], list[str]]:
    """main.tf の resource の種類から導いたサービスの名前と、対応表に無い `aws_` の種類。"""
    services, unknown = set(_SCRIPT_ONLY_SERVICES), []
    for kind in re.findall(r'(?m)^resource\s+"([^"]+)"', main_tf):
        if not kind.startswith("aws_"):
            continue
        names = [name for prefix, name in _RESOURCE_SERVICES if kind.startswith(prefix)]
        if names:
            services.add(names[0])
        else:
            unknown.append(kind)
    return services, unknown


def permission_problems(text: str, main_tf: str) -> list[str]:
    services, unknown = expected_services(main_tf)
    problems = [f"権限の対応表に無い resource の種類 {kind}" for kind in unknown]
    body = _section(text, "権限")
    listed = set(_first_column(body))
    problems += [f"権限の表に {name} が無い" for name in sorted(services - listed)]
    # opt-in のリージョンの状態を読む権限は main.tf の resource に現れないので、名前で探す。
    # 名前はスクリプトが画面に出す文字列と同じものを読む（利用者が画面と表を突き合わせられるように）
    if _LC.OPT_STATUS_PERMISSION not in body:
        problems.append(f"権限の節に {_LC.OPT_STATUS_PERMISSION} が無い")
    return problems


def cost_problems(text: str) -> list[str]:
    """金額のある小節には日付と AWS の URL がある。金額が 1 つも無ければ料金ページの URL がある。"""
    body = _section(text, "費用")
    if not body:
        return ["費用の節が無い"]
    parts = [("(前置き)", body.split("\n### ", 1)[0])] + _split(body, "### ")
    problems = []
    for title, part in parts:
        if not _AMOUNT.search(part):
            continue
        if not _DATE.search(part):
            problems.append(f"{title}: 金額があるのに算出日が無い")
        if "https://aws.amazon.com/" not in part:
            problems.append(f"{title}: 金額があるのに料金ページの URL が無い")
    if not _AMOUNT.search(body) and "https://aws.amazon.com/" not in body:
        problems.append("金額も料金ページの URL も無い")
    return problems + _estimate_problems(dict(parts).get(_PRICE_SUBSECTION))


def _estimate_problems(part: str | None) -> list[str]:
    """概算の行の式の単価が単価の行と同じで、単価の行から計算した値が「約 USD x」と一致する。

    計算は Decimal で行い、小数 3 桁に四捨五入する（2 進の浮動小数点だと、ちょうど半分の値の
    丸めが書き手の手計算とずれうるため）。単価の行だけを直して概算を直し忘れた写しは計算値の
    不一致で、式の中の単価だけを書き換えた写しは単価の不一致で落ちる。

    次の 2 つは確かめずに素通りさせないよう、先に落とす。
    - 1 列目の名前が同じ行が 2 つある。表を名前で引くと後ろの行だけが残り、前の行の値は
      確かめられないまま README に残る
    - 「約 USD」か「× 3600」があるのに式の形に合わない行。概算の行のつもりで書いた行が、
      式を読めないというだけで照合から外れる
    """
    if part is None:
        return [f"費用の節に「{_PRICE_SUBSECTION}」の小節が無い"]
    table = [cells for cells in _table_rows(part) if len(cells) >= 2]
    names = [cells[0] for cells in table]
    duplicated = sorted({name for name in names if names.count(name) > 1})
    if duplicated:
        return [f"「{_PRICE_SUBSECTION}」の表に同じ名前の行が 2 つ以上ある: {name}" for name in duplicated]
    rows = {cells[0]: cells[1] for cells in table}
    prices = {}
    for name in (_VCPU_PRICE_ROW, _GB_PRICE_ROW):
        matched = _USD_VALUE.search(rows.get(name, ""))
        if not matched:
            return [f"「{_PRICE_SUBSECTION}」の表に {name} の行が無い"]
        prices[name] = Decimal(matched.group(1))
    estimates = [(name, _ESTIMATE.search(value)) for name, value in rows.items()]
    unreadable = [
        f"{name}: 概算の行に見えるが式の形「(n × 単価 + m × 単価) × 3600 = 約 USD x」に合わない"
        for (name, matched), value in zip(estimates, rows.values())
        if not matched and _ESTIMATE_HINT.search(value)
    ]
    estimates = [(name, matched) for name, matched in estimates if matched]
    if not estimates:
        return unreadable + [f"「{_PRICE_SUBSECTION}」の表に概算の行が無い"]
    problems = unreadable
    for name, matched in estimates:
        vcpu_price, gb_price = prices[_VCPU_PRICE_ROW], prices[_GB_PRICE_ROW]
        if Decimal(matched.group("vcpu_price")) != vcpu_price:
            problems.append(f"{name}: 式の vCPU 秒の単価が単価の行（{vcpu_price}）と違う")
        if Decimal(matched.group("gb_price")) != gb_price:
            problems.append(f"{name}: 式の GB 秒の単価が単価の行（{gb_price}）と違う")
        total = (int(matched.group("vcpus")) * vcpu_price + int(matched.group("gbs")) * gb_price) * 3600
        rounded = total.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        if Decimal(matched.group("total")) != rounded:
            problems.append(f"{name}: 概算が USD {matched.group('total')}（単価の行から計算すると USD {rounded}）")
    return problems


def _floor_on_line(body: str, tool: str) -> str | None:
    for line in body.split("\n"):
        if tool in line:
            matched = _VERSION_FLOOR.search(line)
            if matched:
                return matched.group(1)
    return None


def version_problems(text: str, main_tf: str, min_cli: tuple) -> list[str]:
    """前提の節の Terraform と AWS CLI の下限が、main.tf と前提の検査の下限と一致する。"""
    body = _section(text, "前提")
    terraform = re.search(r'required_version\s*=\s*">=\s*([\d.]+)"', main_tf).group(1)
    wanted = {"Terraform": terraform, "AWS CLI": ".".join(str(part) for part in min_cli)}
    problems = []
    for tool, version in wanted.items():
        found = _floor_on_line(body, tool)
        if found != version:
            problems.append(f"{tool} の下限が {found}（正しくは {version}）")
    return problems


def entry_problems(text: str) -> list[str]:
    """立ち上げの節に bootstrap.py、片付けの節に teardown.py と --check-only の呼び出しがある。"""
    bootstrap, teardown = _section(text, "立ち上げ"), _section(text, "片付け")
    problems = []
    if "python3 scripts/bootstrap.py" not in bootstrap:
        problems.append("立ち上げの節に python3 scripts/bootstrap.py が無い")
    for needle in ("python3 scripts/teardown.py", "--check-only"):
        if needle not in teardown:
            problems.append(f"片付けの節に {needle} が無い")
    return problems


def local_problems(text: str) -> list[str]:
    """ローカル試作のコードブロックは POSIX シェルの書き方だけで、python3 か source がある。"""
    code = _code_blocks(_section(text, "ローカル試作"))
    problems = []
    for line in code:
        if "$env:" in line or ".venv\\Scripts" in line or re.search(r"[A-Za-z0-9_.]\\[A-Za-z0-9_.]", line):
            problems.append(f"PowerShell の書き方がある: {line.strip()}")
    if not any("python3" in line or line.startswith("source ") for line in code):
        problems.append("python3 も source も無い")
    return problems


def outbound_problems(text: str, base: str, patterns: list[str]) -> list[str]:
    """公開物から外れるもの・記事・内部の枝とパス・作者の profile 名・直書きの値を指さない。"""
    rules = [(pattern, _compile_pattern(pattern)) for pattern in patterns]
    problems = [
        f"公開物から外れる {path} を指している（{pattern}）"
        for path in _path_candidates(text, base)
        for pattern, regex in rules
        if regex.fullmatch(path)
    ]
    if "zenn.dev" in text:
        problems.append("zenn.dev がある")
    problems += [f"内部の参照 {name} がある" for name, pattern in _INTERNAL_REFS if pattern.search(text)]
    if re.search(rf"(?<![A-Za-z0-9_-]){_AUTHOR_PROFILE}(?![A-Za-z0-9_-])", text):
        problems.append("作者の profile 名がある")
    for line in _code_blocks(text):
        for match in _FLAG_VALUE.finditer(line):
            if not match.group("value").startswith(("$", '"$')):
                problems.append(f"--{match.group('flag')} が変数でない: {line.strip()}")
    return problems + _region_outside_problems(text)


def _region_outside_problems(text: str) -> list[str]:
    """リージョン名は、対応リージョンの節と、例だと書いた行にだけ現れてよい。

    例だと書いた行とは「例:」「例：」「（例）」「例として」のどれかがある行で、「例」の字が
    あるだけ（「例外」「例えば」「事例」「一例」）では許さない。
    """
    region_body = _section(text, "対応リージョン")
    outside = text.replace(region_body, "") if region_body else text
    return [
        f"リージョン名の直書き: {line.strip()}"
        for line in outside.split("\n")
        if _REGION_LITERAL.search(line) and not _EXAMPLE_MARK.search(line)
    ]


def stale_problems(text: str) -> list[str]:
    """古い runbook の節名（VERIFY- で始まる見出し）が無い。"""
    return [f"古い節名がある: {line}" for line in text.split("\n") if re.match(r"#{1,6} VERIFY-", line)]


def root_document_problems(license_text: str, notice: str, apache: str, security: str) -> list[str]:
    problems = []
    for needle in ("MIT License", "Permission is hereby granted, free of charge"):
        if needle not in license_text:
            problems.append(f"LICENSE に {needle!r} が無い")
    problems += [f"NOTICE に {needle!r} が無い" for needle in _NOTICE_NEEDLES if needle not in notice]
    if "TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION" not in apache:
        problems.append("Apache-2.0 の全文に条件の見出しが無い")
    problems += [f"Apache-2.0 の全文に {heading!r} が無い" for heading in _APACHE_SECTIONS if heading not in apache]
    if "Report a vulnerability" not in security:
        problems.append("SECURITY.md に非公開の報告の案内が無い")
    return problems


def design_problems(text: str) -> list[str]:
    titles = [title for title, _ in _split(text, "## ")]
    problems = [f"判断 {name!r} の節が無い" for name in _DECISIONS if not any(name in title for title in titles)]
    problems += [f"記録の ID の形がある: {match.group(0)}" for match in _RECORD_ID.finditer(text)]
    return problems


def diagram_problems(names: set[str]) -> list[str]:
    return [f"構成図 {name} が無い" for name in _DIAGRAMS if name not in names]


def probe_memo_problems(text: str) -> list[str]:
    problems = [f"見出しが残っている: {line}" for line in text.split("\n") if line.startswith("## 5.")]
    for word in ("依頼元:", "主セッション"):
        if word in text:
            problems.append(f"{word} が残っている")
    problems += [f"内部の参照 {name} が残っている" for name, pattern in _INTERNAL_REFS if pattern.search(text)]
    problems += [f"記事の計画の語 {word} が残っている" for word in _PROBE_MEMO_WORDS if word in text]
    problems += [f"工程名 {match.group(0)} が残っている" for match in _PHASE_NAME.finditer(text)]
    problems += [
        f"記事を載せるサイトの名前 {name} が残っている" for name in _SITE_NAMES
        if re.search(re.escape(name), text, re.IGNORECASE)
    ]
    return problems


# --- 本物の文書 --------------------------------------------------------------------
@pytest.fixture(scope="module")
def readme() -> str:
    return _read(_README)


@pytest.fixture(scope="module")
def design() -> str:
    return _read(_DESIGN)


@pytest.fixture(scope="module")
def main_tf() -> str:
    return _read(_MAIN_TF)


@pytest.fixture(scope="module")
def patterns() -> list[str]:
    return _exclude_patterns(_read(_EXCLUDE))


def test_readme_opens_with_english(readme):
    assert english_summary_problems(readme) == []


def test_readme_has_every_section(readme):
    assert section_problems(readme) == []


def test_region_table_matches_the_script(readme):
    """README の一覧・日付・出典が `scripts/lab_common.py` の対応リージョンの一覧と一致する。"""
    assert region_problems(readme, _LC.SUPPORTED_REGION_LIST) == []


def test_permission_table_covers_main_tf(readme, main_tf):
    assert permission_problems(readme, main_tf) == []


def test_cost_section_cites_its_source(readme):
    assert cost_problems(readme) == []


def test_version_floors_match_the_code(readme, main_tf):
    assert version_problems(readme, main_tf, _LC.MIN_AWS_CLI_VERSION) == []


def test_bootstrap_and_teardown_entries(readme):
    assert entry_problems(readme) == []


def test_local_prototype_uses_posix_shell(readme):
    assert local_problems(readme) == []


def test_readme_points_only_inside_the_public_tree(readme, patterns):
    assert patterns, "release-exclude.txt に項目が無い"
    assert outbound_problems(readme, "", patterns) == []


def test_design_points_only_inside_the_public_tree(design, patterns):
    assert outbound_problems(design, "docs", patterns) == []


def test_readme_has_no_stale_headings(readme):
    assert stale_problems(readme) == []


def test_root_documents(readme):
    assert root_document_problems(
        _read(_REPO_ROOT / "LICENSE"), _read(_REPO_ROOT / "NOTICE"),
        _read(_REPO_ROOT / "LICENSES" / "Apache-2.0.txt"), _read(_REPO_ROOT / "SECURITY.md"),
    ) == []


def test_design_has_six_decisions_and_no_record_ids(design):
    assert design_problems(design) == []


def _root_names() -> set[str]:
    return {unicodedata.normalize("NFC", path.name) for path in _REPO_ROOT.iterdir()}


def test_diagrams_are_present():
    assert diagram_problems(_root_names()) == []


def test_probe_memo_is_cleaned(readme):
    assert probe_memo_problems(_read(_PROBE_MEMO)) == []


# --- 写しに足す・消すと落ちる --------------------------------------------------------
def test_japanese_in_the_english_paragraph_fails(readme):
    title, rest = readme.split("\n", 1)
    assert english_summary_problems(title + "\n\n日本語の文を足す。" + rest.lstrip("\n"))


def test_english_paragraph_without_the_service_name_fails(readme):
    assert english_summary_problems(readme.replace("Lambda MicroVMs", "a sandbox service", 1))


@pytest.mark.parametrize("name", _SECTIONS)
def test_renaming_a_section_fails(readme, name):
    assert section_problems(readme.replace(f"\n## {name}\n", f"\n## {name}（旧）\n", 1))


@pytest.mark.parametrize("region", _LC.SUPPORTED_REGION_LIST.regions)
def test_dropping_a_region_fails(readme, region):
    """どのリージョンの行を消しても落ちる（一覧の先頭だけで確かめると、残りで判定が効くか分からない）。"""
    body = _section(readme, "対応リージョン")
    lines = [line for line in body.split("\n") if f"`{region}`" not in line]
    assert region_problems(readme.replace(body, "\n".join(lines)), _LC.SUPPORTED_REGION_LIST)


def test_changing_the_date_fails(readme):
    listing = _LC.SUPPORTED_REGION_LIST
    assert region_problems(readme.replace(listing.checked_on, "1999-01-01"), listing)


def test_missing_source_url_fails(readme):
    listing = _LC.SUPPORTED_REGION_LIST
    url = _source_urls(listing)[0]
    assert region_problems(readme.replace(url, "（URL）"), listing)


def test_region_check_without_urls_in_the_source_skips_the_url_match(readme):
    """出典に URL が無いとき（確かめ直せなかったとき）は、一覧と日付だけを見る。"""
    listing = _LC.SUPPORTED_REGION_LIST
    # 出典だけを差し替える。opt_in_regions を引き継がないと、有効化の列の照合で落ちる
    without_url = dataclasses.replace(listing, source="確かめ直す項目は作者向けの手順書にある")
    stripped = readme
    for url in _source_urls(listing):
        stripped = stripped.replace(url, "（URL）")
    assert region_problems(stripped, without_url) == []


def _region_row(readme: str, region: str) -> str:
    """対応リージョンの表の、そのリージョンの行（行末の改行を含まない）。"""
    return next(line for line in _section(readme, "対応リージョン").split("\n") if line.startswith(f"| `{region}` |"))


def test_opt_in_region_marked_not_needed_fails(readme):
    region = _LC.SUPPORTED_REGION_LIST.opt_in_regions[0]
    row = _region_row(readme, region)
    changed = readme.replace(row, row.replace(f"| {_OPT_IN_NEEDED} |", f"| {_OPT_IN_NOT_NEEDED} |"), 1)
    assert changed != readme
    assert region_problems(changed, _LC.SUPPORTED_REGION_LIST)


def test_regular_region_marked_needed_fails(readme):
    region = next(code for code in _LC.SUPPORTED_REGION_LIST.regions if code not in _LC.SUPPORTED_REGION_LIST.opt_in_regions)
    row = _region_row(readme, region)
    changed = readme.replace(row, row.replace(f"| {_OPT_IN_NOT_NEEDED} |", f"| {_OPT_IN_NEEDED} |"), 1)
    assert changed != readme
    assert region_problems(changed, _LC.SUPPORTED_REGION_LIST)


def test_unknown_opt_in_value_fails(readme):
    row = _region_row(readme, _LC.SUPPORTED_REGION_LIST.regions[0])
    changed = readme.replace(row, row.replace(f"| {_OPT_IN_NOT_NEEDED} |", "| 不明 |"), 1)
    assert changed != readme
    assert region_problems(changed, _LC.SUPPORTED_REGION_LIST)


def test_duplicated_region_row_fails(readme):
    """同じリージョンの行が 2 つあると、集合は変わらないが行の数で落ちる。"""
    row = _region_row(readme, _LC.SUPPORTED_REGION_LIST.regions[0])
    assert region_problems(readme.replace(row, row + "\n" + row, 1), _LC.SUPPORTED_REGION_LIST)


def test_dropping_the_opt_in_column_fails(readme):
    row = _region_row(readme, _LC.SUPPORTED_REGION_LIST.regions[0])
    changed = readme.replace(row, row.rsplit("|", 2)[0] + "|", 1)
    assert changed != readme
    assert region_problems(changed, _LC.SUPPORTED_REGION_LIST)


def test_dropping_the_opt_status_permission_row_fails(readme, main_tf):
    row = next(line for line in _section(readme, "権限").split("\n") if _LC.OPT_STATUS_PERMISSION in line)
    assert permission_problems(readme.replace(row + "\n", "", 1), main_tf)


def test_dropping_a_service_row_fails(readme, main_tf):
    assert permission_problems(readme.replace("\n| DynamoDB |", "\n| (消した) |", 1), main_tf)


def test_service_named_only_in_prose_does_not_count(readme, main_tf):
    """サービスの名前は表の 1 列目だけで探す（地の文に名前があっても表の漏れとして落ちる）。"""
    removed = readme.replace("\n| STS |", "\n| (消した) |", 1)
    assert permission_problems(_insert_in_section(removed, "権限", "STS も使います。"), main_tf)


def test_unknown_resource_kind_fails(readme, main_tf):
    assert permission_problems(readme, main_tf + '\nresource "aws_sqs_queue" "extra" {}\n')


def test_non_aws_resource_is_ignored(readme, main_tf):
    assert permission_problems(readme, main_tf + '\nresource "null_resource" "extra" {}\n') == []


def test_amount_without_date_fails(readme):
    assert cost_problems(_insert_in_section(readme, "費用", "### 例\n\n1 時間あたり $0.12 です。https://aws.amazon.com/lambda/pricing/\n"))


def test_amount_with_date_and_url_passes(readme):
    line = "### 例\n\n2026-11-29 時点で 1 時間あたり USD 0.12 の概算。https://aws.amazon.com/lambda/pricing/\n"
    assert cost_problems(_insert_in_section(readme, "費用", line)) == []


def test_no_amount_and_no_pricing_url_fails(readme):
    assert cost_problems(readme.replace("https://aws.amazon.com/lambda/pricing/", "料金ページ"))


@pytest.mark.parametrize("amount", ["約 20 円", "約 20円", "¥20", "¥ 20"])
def test_yen_amount_without_date_fails(readme, amount):
    """円で書いた金額にも、ドルと同じく算出日を求める。"""
    line = f"### 例\n\n1 時間あたり{amount}です。https://aws.amazon.com/lambda/pricing/\n"
    assert cost_problems(_insert_in_section(readme, "費用", line))


def test_yen_amount_with_date_and_url_passes(readme):
    line = "### 例\n\n2026-11-29 時点で 1 時間あたり約 20 円の概算。https://aws.amazon.com/lambda/pricing/\n"
    assert cost_problems(_insert_in_section(readme, "費用", line)) == []


def _price_part(readme: str) -> str:
    return dict(_split(_section(readme, "費用"), "### "))[_PRICE_SUBSECTION]


@pytest.mark.parametrize(
    "row_name, replace_in",
    [
        # 単価の行だけを直して、概算の式と値を直し忘れた写し（計算値と式の単価の両方が合わない）
        (_VCPU_PRICE_ROW, "row"),
        (_GB_PRICE_ROW, "row"),
        # 式の中の単価だけを書き換えた写し（単価の行から計算した値は合うので、単価の照合だけが止める）
        (_VCPU_PRICE_ROW, "formula"),
        (_GB_PRICE_ROW, "formula"),
    ],
)
def test_changing_a_unit_price_alone_fails(readme, row_name, replace_in):
    part = _price_part(readme)
    price = _USD_VALUE.search(dict((cells[0], cells[1]) for cells in _table_rows(part))[row_name]).group(1)
    if replace_in == "row":
        changed = part.replace(f"| {row_name} | USD {price} |", f"| {row_name} | USD 0.5 |", 1)
    else:
        changed = part.replace(f"× {price}", "× 0.5", 1)
    assert changed != part
    assert cost_problems(readme.replace(part, changed, 1))


def test_changing_an_estimate_alone_fails(readme):
    part = _price_part(readme)
    total = _ESTIMATE.search(part).group("total")
    changed = part.replace(f"約 USD {total}", "約 USD 9.999", 1)
    assert changed != part
    assert cost_problems(readme.replace(part, changed, 1))


def test_duplicated_row_fails(readme):
    """同じ名前の行が 2 つあると、表を名前で引いたときに前の行が確かめられずに残るので落とす。"""
    part = _price_part(readme)
    row = next(line for line in part.split("\n") if line.startswith("| ベースラインのまま"))
    stale = re.sub(r"約 USD [0-9.]+", "約 USD 9.999", row)
    assert stale != row
    changed = part.replace(row, stale + "\n" + row, 1)
    problems = cost_problems(readme.replace(part, changed, 1))
    assert any("同じ名前の行" in problem for problem in problems), problems


@pytest.mark.parametrize(
    "broken",
    [
        # 掛ける数を書き忘れた
        "(1 × 0.0000322421 + 0.0000042688) × 3600 = 約 USD 0.147",
        # 括弧を落とした
        "1 × 0.0000322421 + 2 × 0.0000042688 × 3600 = 約 USD 0.147",
        # 「約 USD」を「約 $」に書き換えた（× 3600 は残る）
        "(1 × 0.0000322421 + 2 × 0.0000042688) × 3600 = 約 $0.147",
    ],
)
def test_estimate_row_off_the_formula_fails(readme, broken):
    """概算の行に見えるのに式の形に合わない行は、照合から黙って外さずに落とす。"""
    part = _price_part(readme)
    row = next(line for line in part.split("\n") if line.startswith("| ベースラインのまま"))
    value = row.strip().strip("|").split("|")[1].strip()
    changed = part.replace(row, row.replace(value, broken), 1)
    assert changed != part
    problems = cost_problems(readme.replace(part, changed, 1))
    assert any("式の形" in problem for problem in problems), problems


def test_estimate_check_needs_the_price_rows(readme):
    """単価の行が無ければ、概算を確かめられないので落とす（何も確かめずに通さない）。"""
    part = _price_part(readme)
    row = next(line for line in part.split("\n") if line.startswith(f"| {_VCPU_PRICE_ROW} |"))
    assert cost_problems(readme.replace(row + "\n", "", 1))


def test_wrong_terraform_floor_fails(readme, main_tf):
    body = _section(readme, "前提")
    changed = body.replace("| Terraform | 1.11 以上", "| Terraform | 1.10 以上", 1)
    # 置き換えが空振りすると、落ちるはずの判定を確かめないまま通るので、写しが変わったことも見る
    assert changed != body
    assert version_problems(readme.replace(body, changed), main_tf, _LC.MIN_AWS_CLI_VERSION)


def test_wrong_cli_floor_fails(readme, main_tf):
    wanted = ".".join(str(part) for part in _LC.MIN_AWS_CLI_VERSION)
    assert version_problems(readme.replace(f"{wanted} 以上", "2.0.0 以上", 1), main_tf, _LC.MIN_AWS_CLI_VERSION)


def test_missing_check_only_fails(readme):
    assert entry_problems(readme.replace("--check-only", "--only-check"))


def test_missing_bootstrap_call_fails(readme):
    assert entry_problems(readme.replace("python3 scripts/bootstrap.py", "python3 scripts/start.py"))


@pytest.mark.parametrize(
    "line",
    ['$env:CONTROL_PORT = "8765"', r"app\local\.venv\Scripts\python.exe app\e2e\test_e2e.py", r"cd app\local"],
)
def test_powershell_in_local_prototype_fails(readme, line):
    body = _section(readme, "ローカル試作")
    assert local_problems(readme.replace(body, body + "\n```powershell\n" + line + "\n```\n"))


def _sample_path(pattern: str) -> str:
    """除外の項目に当たるパスを 1 つ作る（`*` を埋め、ディレクトリなら下のファイルにする）。"""
    path = pattern.replace("*", "x")
    return path + "x.log" if path.endswith("/") else path


# 除外の項目は release-exclude.txt から読む（テストの中に項目を直書きしない）
_EXCLUDED_SAMPLES = [_sample_path(pattern) for pattern in _exclude_patterns(_read(_EXCLUDE))]


@pytest.mark.parametrize("path", _EXCLUDED_SAMPLES)
def test_each_excluded_path_fails_when_named(readme, patterns, path):
    """除外の項目のどれも、バッククォートで書くと落ちる（当たらない項目を作らない）。"""
    assert outbound_problems(_with_line(readme, f"記録は `{path}` にある"), "", patterns)


def test_link_to_an_excluded_file_fails(readme, patterns):
    """リンクの行き先は `#` 以降を外して比べる。"""
    files = [path for path in _EXCLUDED_SAMPLES if not path.endswith("x.log")]
    assert outbound_problems(_with_line(readme, f"[資料]({files[0]}#節) を見る"), "", patterns)


@pytest.mark.parametrize(
    "line",
    [
        "記事は https://zenn.dev/example/articles/x にある",
        "切り出し元は `" + "build" + "er/2026-07-05-webconsole` の枝",
        "元は `" + "wo" + "rk/lambda-microvms-traininglab/` にあった",
    ],
)
def test_article_and_internal_refs_fail(readme, patterns, line):
    assert outbound_problems(_with_line(readme, line), "", patterns)


def test_relative_link_from_docs_is_resolved(design, patterns):
    """docs/ の下の文書のリンクは docs/ から解く（`../<除外のディレクトリ>` は repo の直下のもの）。"""
    directory = next(pattern for pattern in _exclude_patterns(_read(_EXCLUDE)) if pattern.endswith("/"))
    assert outbound_problems(_with_line(design, f"[記録](../{directory}x.log)"), "docs", patterns)
    assert outbound_problems(_with_line(design, "[手順書](../verify/runbook.md#片付け)"), "docs", patterns) == []


def test_author_profile_fails(readme, patterns):
    assert outbound_problems(_with_line(readme, f"export AWS_PROFILE={_AUTHOR_PROFILE}"), "", patterns)


def test_hardcoded_profile_flag_in_code_fails(readme, patterns):
    assert outbound_problems(_with_code(readme, "aws sts get-caller-identity --profile default"), "", patterns)


@pytest.mark.parametrize("region", _LC.SUPPORTED_REGION_LIST.regions)
def test_hardcoded_region_flag_in_code_fails(readme, patterns, region):
    assert outbound_problems(_with_code(readme, f"aws s3 ls --region={region}"), "", patterns)


def test_variable_flags_in_code_pass(readme, patterns):
    assert outbound_problems(_with_code(readme, 'aws s3 ls --region "$REGION"'), "", patterns) == []


def _example_lines(region: str) -> list[str]:
    """例示の 4 つの形で、対応リージョンの節の外にリージョン名を書いた行。"""
    return [
        f"例: {region} で立てる",
        f"例：{region} で立てる",
        f"立てる先は （例） {region} のように書く",
        f"このラボは、例として {region} で立てる",
        # 「（例）」は語の直後に添えてもよい（括弧で語の外に出ているため）
        f"立てる先のリージョン（例） {region} を決める",
    ]


@pytest.mark.parametrize("region", _LC.SUPPORTED_REGION_LIST.regions)
def test_region_outside_the_region_section_fails(readme, patterns, region):
    """節の外のリージョン名は、例示の 4 つの形の行でだけ通る（「（例）」は語の直後でも通る）。

    以前は「例」の字があれば通し、「リージョンの一例は …」が通ることを確かめていた。それでは
    「例外」「事例」のような別の語でも抜けられるので、形を 4 つに絞り、「一例」の行は落ちる側に移した。
    """
    assert outbound_problems(_with_line(readme, f"このラボは {region} で立てる"), "", patterns)
    assert outbound_problems(_with_line(readme, f"リージョンの一例は {region} です"), "", patterns)
    for line in _example_lines(region):
        assert outbound_problems(_with_line(readme, line), "", patterns) == [], line


@pytest.mark.parametrize("word", ["例外", "例えば", "事例", "一例", "事例:", "一例:", "一例として"])
def test_example_like_words_do_not_pass(readme, patterns, word):
    """「例」の字を含むだけの語や、例示の形の前に字が続く語（事例: など）では通さない。"""
    region = _LC.SUPPORTED_REGION_LIST.regions[0]
    assert outbound_problems(_with_line(readme, f"{word} {region} で立てる"), "", patterns)


def test_neighbouring_words_are_not_internal_refs(readme, patterns):
    """`aws-builders` や `framework/` は内部の参照ではない（別の語の一部）。"""
    line = "https://dev.to/aws-builders/x と framework/ の話"
    assert outbound_problems(_with_line(readme, line), "", patterns) == []


def test_stale_heading_fails(readme):
    assert stale_problems(_with_line(readme, "## VERIFY-00: 前提確認"))


@pytest.mark.parametrize("needle", _NOTICE_NEEDLES)
def test_notice_missing_a_needle_fails(needle):
    assert root_document_problems(
        _read(_REPO_ROOT / "LICENSE"), _read(_REPO_ROOT / "NOTICE").replace(needle, ""),
        _read(_REPO_ROOT / "LICENSES" / "Apache-2.0.txt"), _read(_REPO_ROOT / "SECURITY.md"),
    )


def test_apache_text_missing_a_section_fails():
    apache = _read(_REPO_ROOT / "LICENSES" / "Apache-2.0.txt").replace(_APACHE_SECTIONS[5], "")
    assert root_document_problems(
        _read(_REPO_ROOT / "LICENSE"), _read(_REPO_ROOT / "NOTICE"), apache, _read(_REPO_ROOT / "SECURITY.md"),
    )


def test_license_without_mit_fails():
    assert root_document_problems(
        "Copyright only", _read(_REPO_ROOT / "NOTICE"),
        _read(_REPO_ROOT / "LICENSES" / "Apache-2.0.txt"), _read(_REPO_ROOT / "SECURITY.md"),
    )


@pytest.mark.parametrize("line", ["理由は ADR-013 にある", "BR3.1 のとおり", "NFR2 を満たす", "AC1.11.1 の条件"])
def test_record_ids_in_design_fail(design, line):
    assert design_problems(_with_line(design, line))


def test_dropping_a_decision_fails(design):
    assert design_problems(design.replace("削除の順番", "片付けの並び"))


def test_missing_diagram_fails():
    assert diagram_problems(_root_names() - {_DIAGRAMS[1]})


@pytest.mark.parametrize(
    "line",
    [
        "## 5. 記事執筆への示唆", "- 依頼元: 誰か", "主セッション向けのまとめ", "builder 2.7 用の下書き", "パスは work/x",
        "この結果を記事化する", "記事内で触れる", "記事の主張に使う", "記事の目玉にする",
        "Phase 2 で確かめる", "Phase3 の設計",
        # サイトの名前は大文字小文字を区別しない。ホスト名も同じ照合で止まる
        "Qi" + "ita に載せる", "https://" + "qi" + "ita" + ".com/x/items/y", "ZENN の本",
    ],
)
def test_probe_memo_markers_fail(line):
    assert probe_memo_problems(_with_line(_read(_PROBE_MEMO), line))


def test_probe_memo_allows_citing_third_party_articles():
    """出典を指す「第三者記事」や、記事を書く計画でない「記事」の語は残してよい。"""
    assert probe_memo_problems(_with_line(_read(_PROBE_MEMO), "第三者記事の出典を確かめた")) == []
