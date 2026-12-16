"""公開物と講師のログに、作者固有の値や認証に使える値が残っていないかを確かめる検査。

呼び方:
    python3 scripts/secret_scan.py <target> [--real-values <file>] [--commit-metadata <file>]

    target             検査するディレクトリ。下にある全ファイルを読む（git が追跡しているかは
                       問わない）。.git/ の下とシンボリックリンクは辿らない
    --real-values      作者の実値の一覧。1 行に「分類: 値」で、分類は email か profile。
                       空行と # で始まる行は読み飛ばす。repo の外に置く前提で、既定の置き場所は
                       持たない。渡さなければ形の検査だけを行う
    --commit-metadata  作ろうとしているコミットの author・committer・メッセージを書いたファイル。
                       中身も同じ検査に掛け、見つけた行のファイル名は (commit) にする

出力:
    標準出力    見つけた 1 件を 1 行で「<kind><TAB><file><TAB><line>」。file は target からの
                相対パス（区切りは /）、line は 1 から数えた行番号。1 行に同じ種類が複数あっても 1 件
    標準エラー  件数・実値の照合をしたか・テキストとして読めなかったファイル・止まった所

    見つけた値そのもの・当たった行の中身・実値の一覧の値は、標準出力にも標準エラーにも出さない。
    公開物の門として使うので、検査が値を写して出すと、その出力（ログや画面の共有）から漏れるため。
    想定外の例外でも traceback を出さないのは、例外の文言が読んだバイト列の一部を含むことがあるから。

終了コード:
    0  見つからなかった
    1  1 件以上見つかった、またはテキストとして読めないファイルがあった
    2  呼び出しの誤り（引数・target が無い・実値の一覧やコミットの情報が読めないか形が違う）、
       または想定外の例外で検査が最後まで走らなかった

種類（kind）は次の 11 個で、出力の 1 列目にこの名前のまま出る:
    account-id / account-arn / distribution-code / token / iam-unique-id / hex64 /
    user-home-path / execute-api-host / resource-suffix / real-value-email / real-value-profile

標準ライブラリだけで動き、ネットワークにも外部のコマンド（git を含む）にもつながらない。
講師が pip install なしで、手元のログに掛けられるようにするため。
"""

import argparse
import os
import re
import sys
from pathlib import Path

# --- 許可する例示（閉じた一覧） -------------------------------------------------
# 形の検査に当たっても、ここに挙げた書き方だけは見つけたことにしない。一覧に無いものは
# すべて見つける。公開の門は「例示だから」と緩めた所から漏れるので、足すときは理由も書く。
# 山括弧の例示（<ACCOUNT_ID>・<api-id>・<TOKEN> など）は、どのパターンにもそもそも
# 当たらないので一覧に載せていない。
#
# 1. AWS の文書が例示に使う account id。文書を引いた README や runbook で止めないため
DOCUMENTED_ACCOUNT_IDS = frozenset({"123456789012", "111122223333"})
#
# 2. 同じ 1 文字だけの並び（account id の 12 桁・ARN の中の 12 桁・配布コードの 16 進 6 桁）。
#    単体テストのダミー値（000000000000・lab-aaaaaa など）がこの形をしている。乱数で作る
#    配布コードが偶然この形になるのは約 100 万分の 1 なので、そこは見落としとして受け入れる
#    （判定は _is_one_repeated_char）
#
# 3. UUID の形の最後の 12 桁。講師のログに出るラボ ID は乱数の UUID で、最後の群が数字だけに
#    なることがある（約 0.36%）。account id ではないので止めない。前の 4 群が 16 進であることまで
#    確かめ、ハイフンで区切った数字の並びを何でも通すことにはしない（判定は _UUID）
#
# 4. プロバイダの lock ファイルの "zh:" に続く 64 桁のハッシュ。配布物の checksum で秘匿値ではない
LOCK_HASH_PREFIX = "zh:"
#
# 5. ユーザーディレクトリの例示（/home/<user>・$HOME・%USERPROFILE% の形）。ホームの区切りの
#    直後の 1 文字が、空白か次のどれかなら名前ではないとみなす（区切り・山括弧・変数の印・引用符）
HOME_NAME_NOT_START = "\\/<>$%\"'`"

# --- 形の検査のパターン --------------------------------------------------------
# どれも 1 行の中で当てる。入れ子の量指定（(a+)+ の形）を使わないので、とても長い行でも
# 当て方が指数的に増えない。パターンの文字列は、それ自身がこの検査に当たらない書き方にしてある
# （公開物にこのファイルも入るので、自分で門を止めないため）。

# 12 桁ちょうどの数字。前後が数字なら電話番号や長い連番の一部とみなして当てない
_ACCOUNT_ID = re.compile(r"(?<![0-9])[0-9]{12}(?![0-9])")
# 8-4-4-4-12 桁の 16 進。最後の群（グループ 1）の位置を、account id の例外に使う
_UUID = re.compile(
    r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-"
    r"([0-9A-Fa-f]{12})(?![0-9A-Fa-f])"
)
# account を含む ARN。IAM の ARN はリージョンが空なので、リージョンの欄は 0 文字を許す
_ACCOUNT_ARN = re.compile(r"arn:aws:[a-z0-9-]+:[a-z0-9-]*:([0-9]{12}):")
# 配布コード（受講者の lab- と講師の inst-）。前が英数字かハイフンなら、リソース名の接尾辞の
# 一部なので当てない
_DISTRIBUTION_CODE = re.compile(r"(?<![A-Za-z0-9-])(?:lab|inst)-([0-9a-f]{6})(?![0-9a-f])")
# トークン 1: ヘッダの値。ヘッダ名は大文字小文字を区別しない（curl・ブラウザ・ログで綴りが
# 揺れるため）。値は 20 文字以上に限り、テストの短いダミーでは止めない。区切りは 2 つの形:
#   - 名前の直後に : か =（curl の -H やヘッダの写し）。値の前の引用符は 1 つあってもよい
#   - 名前を引用符で閉じた JSON や辞書の形。この形では値も引用符で始まる文字列に限る。
#     コードの中の "X-aws-proxy-auth": <変数名> は値ではないので、長い変数名でも止めない
_TOKEN_HEADER = re.compile(
    r"(?i:x-aws-proxy-auth)(?:[:=]\s*[\"']?|[\"'][:=]\s*[\"'])[A-Za-z0-9._~+/=-]{20,}"
)
# トークン 2: WebSocket の subprotocol に載った実際のトークン。20 文字の基準はヘッダと同じ
_TOKEN_SUBPROTOCOL = re.compile(r"lambda-microvms\.authentication\.[A-Za-z0-9._-]{20,}")
# IAM の unique ID とアクセスキー ID（接頭辞 4 文字と英大文字・数字 16 文字）
_IAM_UNIQUE_ID = re.compile(
    r"(?<![A-Za-z0-9])(?:AIDA|AROA|AIPA|ANPA|ANVA|ASIA|AKIA|AGPA|ASCA)[A-Z0-9]{16}(?![A-Za-z0-9])"
)
# 64 桁の 16 進（SHA-256 の形）。前後が 16 進なら、もっと長い値の一部とみなす
_HEX64 = re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{64}(?![0-9A-Fa-f])")
# ユーザーディレクトリ。Windows の形は JSON に写ったときの二重の \ も拾う
_USER_HOME = re.compile(
    r"(?:[A-Za-z]:\\{1,2}[Uu]sers\\{1,2}|"
    + "|".join(re.escape(prefix) for prefix in ("/Users/", "/home/"))
    + r")[^\s"
    + re.escape(HOME_NAME_NOT_START)
    + "]"
)
# execute-api のホスト名（API ID は英小文字・数字 10 文字）
_EXECUTE_API_HOST = re.compile(r"[a-z0-9]{10}\.execute-api\.[a-z0-9-]+\.amazonaws\.com")
# 既定の名前の接頭辞を持つリソース名の接尾辞（乱数の 16 進 8 桁）。接頭辞を変えた環境の
# 接尾辞は、形だけでは普通の単語と区別できないので見つけない
_RESOURCE_SUFFIX = re.compile(r"lambda-microvms-traininglab-[0-9a-f]{8}(?![0-9a-f])")

# 実値の一覧の分類と、出力に出す種類の名前
_REAL_VALUE_KINDS = {"email": "real-value-email", "profile": "real-value-profile"}
# profile 名の「語の一致」の境界。profile 名に使われる文字（英数字・_・-）が前後に続けば別の語
_PROFILE_EDGE = "A-Za-z0-9_-"

# テキストとして読めるかを確かめる範囲。git が差分をバイナリと判断するときと同じ 8 KB
_SNIFF_BYTES = 8192


class _InputError(Exception):
    """呼び出しの誤り（終了コード 2）。文言には値を入れず、所と行番号だけを入れる。"""


class _ArgumentParser(argparse.ArgumentParser):
    """引数の誤りで sys.exit せず、入口の例外の枠に戻す。

    argparse の既定は誤りで即座に終了するので、終了コードと標準エラーの書き方を入口の
    1 か所でそろえられない。
    """

    def error(self, message):
        raise _InputError(f"arguments: {message}")


def _is_one_repeated_char(text):
    return len(set(text)) == 1


def _is_placeholder_number(digits):
    return digits in DOCUMENTED_ACCOUNT_IDS or _is_one_repeated_char(digits)


def _has_match(regex, line, is_placeholder=None):
    """許可する例示に当たらない一致が 1 つでもあれば True。"""
    for match in regex.finditer(line):
        if is_placeholder is None or not is_placeholder(match, line):
            return True
    return False


def _has_account_id(line):
    uuid_tails = {match.span(1) for match in _UUID.finditer(line)}
    return _has_match(
        _ACCOUNT_ID,
        line,
        lambda match, _line: match.span() in uuid_tails or _is_placeholder_number(match.group()),
    )


def _is_lock_hash(match, line):
    start = match.start() - len(LOCK_HASH_PREFIX)
    return start >= 0 and line.startswith(LOCK_HASH_PREFIX, start)


# 形の検査 9 種。並び順が、1 行に複数の種類があったときの出力の順になる
_PATTERN_CHECKS = (
    ("account-id", _has_account_id),
    (
        "account-arn",
        lambda line: _has_match(
            _ACCOUNT_ARN, line, lambda match, _line: _is_placeholder_number(match.group(1))
        ),
    ),
    (
        "distribution-code",
        lambda line: _has_match(
            _DISTRIBUTION_CODE, line, lambda match, _line: _is_one_repeated_char(match.group(1))
        ),
    ),
    ("token", lambda line: _has_match(_TOKEN_HEADER, line) or _has_match(_TOKEN_SUBPROTOCOL, line)),
    ("iam-unique-id", lambda line: _has_match(_IAM_UNIQUE_ID, line)),
    ("hex64", lambda line: _has_match(_HEX64, line, _is_lock_hash)),
    ("user-home-path", lambda line: _has_match(_USER_HOME, line)),
    ("execute-api-host", lambda line: _has_match(_EXECUTE_API_HOST, line)),
    ("resource-suffix", lambda line: _has_match(_RESOURCE_SUFFIX, line)),
)


def _real_value_checks(values):
    """実値の照合 2 種を、形の検査と同じ (種類, 判定) の形で返す。値はこの中に閉じる。"""
    checks = []
    emails = sorted(value.lower() for value in values["email"])
    if emails:
        # メールアドレスは大文字小文字を区別しない。ログやコミットの作者欄で揺れるため
        checks.append(
            ("real-value-email", lambda line: any(email in line.lower() for email in emails))
        )
    profiles = sorted(values["profile"], key=len, reverse=True)
    if profiles:
        # profile 名は大文字小文字を区別する語の一致。短い名前が別の単語の一部で当たらないように、
        # 前後に profile 名の文字が続く所は外す。長い名前を先に試すのは、片方が他方の頭になって
        # いても長いほうで当てるため
        pattern = re.compile(
            f"(?<![{_PROFILE_EDGE}])(?:"
            + "|".join(re.escape(profile) for profile in profiles)
            + f")(?![{_PROFILE_EDGE}])"
        )
        checks.append(("real-value-profile", lambda line: pattern.search(line) is not None))
    return checks


def _read_text(path):
    """テキストとして読めれば中身を返し、読めなければ None を返す。

    None にするのは、開けない（権限・消えた）・先頭 8 KB に NUL がある・UTF-8 でないの 3 つ。
    例外の文言は読んだバイト列の一部を含むので、呼び手には渡さず「読めなかった」ことだけを返す。
    先頭の BOM は utf-8-sig で取り除く（BOM が 1 行目の行頭の一致を邪魔しないように）。
    """
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in data[:_SNIFF_BYTES]:
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None


def _load_real_values(path):
    """実値の一覧を {分類: 値の集合} にする。誤りは行番号だけを知らせる。"""
    text = _read_text(Path(path))
    if text is None:
        raise _InputError("real-values: the file cannot be read as UTF-8 text")
    values = {category: set() for category in _REAL_VALUE_KINDS}
    for number, raw in enumerate(text.split("\n"), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        category, separator, value = line.partition(":")
        category, value = category.strip(), value.strip()
        if not separator or category not in values or not value:
            raise _InputError(
                f"real-values: line {number} is not '<category>: <value>' "
                "with category email or profile"
            )
        values[category].add(value)
    return values


def _load_commit_metadata(path):
    text = _read_text(Path(path))
    if text is None:
        raise _InputError("commit-metadata: the file cannot be read as UTF-8 text")
    return text


def _iter_files(target, unreadable):
    """target の下のファイルを (相対パス, パス) で、相対パスの順に返す。

    .git/ とシンボリックリンクを辿らないのは、target の外（別の repo やリンク先）を読まないため。
    一覧を取れなかったディレクトリと、普通のファイルでないもの（FIFO など。開くと止まる）は
    読まずに unreadable に足す。os.walk の既定は一覧の失敗を黙って捨てるので、onerror で拾う。
    """

    def record_walk_error(error):
        unreadable.append(_relative(target, Path(error.filename)))

    found = []
    for dirpath, dirnames, filenames in os.walk(target, onerror=record_walk_error):
        dirnames[:] = [
            name
            for name in dirnames
            if name != ".git" and not os.path.islink(os.path.join(dirpath, name))
        ]
        for name in filenames:
            path = Path(dirpath, name)
            if path.is_symlink():
                continue
            if not path.is_file():
                unreadable.append(_relative(target, path))
                continue
            found.append((_relative(target, path), path))
    return sorted(found, key=lambda item: item[0])


def _relative(target, path):
    return path.relative_to(target).as_posix()


def _scan_text(text, file_label, checks):
    """1 つのテキストを行ごとに検査し、見つけた行を標準出力に書いて件数を返す。

    行の区切りは \\n だけで数え、行末の \\r を取ってから当てる。str.splitlines は \\x0c なども
    区切りに数えるので、エディタで見る行番号とずれる。
    """
    count = 0
    for number, raw in enumerate(text.split("\n"), start=1):
        line = raw.removesuffix("\r")
        for kind, check in checks:
            if check(line):
                sys.stdout.write(f"{kind}\t{file_label}\t{number}\n")
                count += 1
    return count


def _parse_arguments(argv):
    parser = _ArgumentParser(
        prog="secret_scan.py",
        description="公開物とログに作者固有の値や認証に使える値が残っていないかを確かめる",
    )
    parser.add_argument("target", help="検査するディレクトリ")
    parser.add_argument("--real-values", help="作者の実値の一覧（1 行に「分類: 値」）")
    parser.add_argument("--commit-metadata", help="コミットの author・committer・メッセージのファイル")
    return parser.parse_args(argv)


def _say(text):
    print(text, file=sys.stderr)


def _report(findings, unreadable, checked_real_values):
    for relative in sorted(unreadable):
        _say(f"unreadable: {relative}")
    _say(f"findings: {findings}")
    if unreadable:
        _say(f"unreadable files: {len(unreadable)}")
    if checked_real_values:
        _say("real values: checked")
    return 1 if findings or unreadable else 0


def _run(argv, progress):
    args = _parse_arguments(argv)
    target = Path(args.target)
    if not target.is_dir():
        raise _InputError("target: not an existing directory")
    progress["stage"] = "real-values"
    checks = list(_PATTERN_CHECKS)
    if args.real_values is None:
        _say("pattern checks only: real values were not provided")
    else:
        checks += _real_value_checks(_load_real_values(args.real_values))
    findings = 0
    if args.commit_metadata is not None:
        progress["stage"] = "commit-metadata"
        findings += _scan_text(_load_commit_metadata(args.commit_metadata), "(commit)", checks)
    progress["stage"] = "walk"
    unreadable = []
    files = _iter_files(target, unreadable)
    progress["stage"] = "scan"
    for relative, path in files:
        text = _read_text(path)
        if text is None:
            unreadable.append(relative)
            continue
        findings += _scan_text(text, relative, checks)
    progress["stage"] = "report"
    return _report(findings, unreadable, args.real_values is not None)


def main(argv=None):
    """検査の入口。終了コード（0・1・2）を返す。

    本体を 1 つの例外の枠で包む。想定外の例外は文言を捨て、止まった段の名前だけを書いて 2 で
    終わる。文言や traceback には、読んだバイト列や実値が混ざることがあるため。2 で終えるのは、
    呼び手が 0 以外で止まる約束なので、検査が最後まで走らなかったことを成功と読ませないため。
    """
    progress = {"stage": "arguments"}
    try:
        return _run(sys.argv[1:] if argv is None else argv, progress)
    except _InputError as error:
        _say(f"error: {error}")
        return 2
    except Exception:  # 入口でだけ全部を受ける。上の docstring の理由
        _say(f"internal error: {progress['stage']}")
        return 2


if __name__ == "__main__":
    # 出力の文字コードで表せないファイル名があっても、書き出しで想定外の例外にしない
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="backslashreplace")
    sys.exit(main())
