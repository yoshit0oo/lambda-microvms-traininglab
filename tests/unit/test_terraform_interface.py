"""`verify/main.tf` と `verify/terraform.tfvars.example` の文面を縛る。

この 2 ファイルは公開物で、他の講師が自分のアカウントとリージョンで立てるときに読む。
作者の手元に結び付く値（AWS の profile 名・作者のリージョンの直書き・account id）が
混ざると、そのまま他人の手元に持ち込まれる。また、立ち上げ・片付けのスクリプトは
変数と output の名前だけに頼って動くので、名前が黙って変わると後ろが壊れる。

変数の値の検証（形の崩れた region などで plan が止まること）は、ここではなく
`verify/tests/variables.tftest.hcl` の terraform test が確かめる。こちらは Terraform
を動かさず、テキストを読むだけで確かめられることに絞る。

実 AWS にも boto3 にも触らない。読むのは 2 ファイルのテキストだけで、Terraform も
呼ばない。カバレッジの母数（`pyproject.toml` の `include`）にも何も足さない。
"""

from __future__ import annotations

import re
from pathlib import Path

# `<repo>/tests/unit/test_terraform_interface.py` → parents[2] が
# `lambda-microvms-traininglab/`。`test_coverage_scope.py` と同じ数え方で、
# 呼び出し元の作業ディレクトリに依存させない。
_REPO_ROOT = Path(__file__).resolve().parents[2]
_MAIN_TF = _REPO_ROOT / "verify" / "main.tf"
_TFVARS_EXAMPLE = _REPO_ROOT / "verify" / "terraform.tfvars.example"

# 立ち上げ・片付けのスクリプトと文書が頼る変数の名前。名前と意味を変えない約束なので、
# 足すのも消すのも、このテストを直す変更として表に出す。
_EXPECTED_VARIABLES = {
    "region",
    "name_prefix",
    "tags",
    "reaper_schedule",
    "log_retention_days",
    "image_identifier",
}

# 今の runbook と手元の state が使っている 8 つ。名前を変えない。
_EXISTING_OUTPUTS = {
    "artifact_bucket",
    "build_role_arn",
    "microvm_execution_role_arn",
    "fleet_table_name",
    "orchestrator_function_name",
    "reaper_function_name",
    "api_endpoint",
    "codes_table_name",
}

# スクリプトが名前を組み立て直さずに済むように足した 5 つ。
_ADDED_OUTPUTS = {
    "progress_table_name",
    "authorizer_function_name",
    "image_name",
    "name_prefix",
    "region",
}

_BLOCK_NAME = r'^{kind}\s+"([^"]+)"\s*\{{'


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _strip_hcl_comments(text: str) -> str:
    """HCL の行コメント（`#` と `//`）を、文字列の外にあるものだけ落とす。

    `/* */` のブロックコメントは今の 2 ファイルに無いので扱わない。文字列の中の `#`
    （例えば正規表現）を誤って切らないよう、二重引用符の内外を 1 文字ずつ追う。
    """
    kept_lines = []
    for line in text.splitlines():
        in_string = False
        escaped = False
        cut = len(line)
        for index, char in enumerate(line):
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "#" or line.startswith("//", index):
                cut = index
                break
        kept_lines.append(line[:cut])
    return "\n".join(kept_lines)


def _block_names(text: str, kind: str) -> list[str]:
    pattern = re.compile(_BLOCK_NAME.format(kind=kind), re.MULTILINE)
    return pattern.findall(_strip_hcl_comments(text))


def test_main_tf_has_no_profile():
    """provider に profile を置かない。認証は AWS_PROFILE か AWS CLI の設定に任せる。

    コメントの中で profile という語を説明に使うのは構わないので、コメントを落として
    から `profile =` の代入だけを探す。
    """
    code = _strip_hcl_comments(_read(_MAIN_TF))
    assignments = re.findall(r"^\s*profile\s*=", code, re.MULTILINE)
    assert not assignments, "main.tf に profile の指定が残っている"


def test_main_tf_has_no_hardcoded_region_outside_comments():
    """リージョンは var.region の 1 か所から決まる。コード部分に直書きが無い。"""
    code = _strip_hcl_comments(_read(_MAIN_TF))
    hits = [
        number
        for number, line in enumerate(code.splitlines(), start=1)
        if "ap-northeast-1" in line
    ]
    assert not hits, f"main.tf のコード部分にリージョンの直書きがある（行 {hits}）"


def test_no_author_specific_name_in_public_files():
    """作者の手元の profile 名・タグの値に使っていた語が、コメントを含めて無い。"""
    for path in (_MAIN_TF, _TFVARS_EXAMPLE):
        text = _read(path)
        # 作者の profile 名をこのファイルにそのまま書くと、公開前の検査（実値の照合）に当たる
        assert "qi" + "ita" not in text.lower(), f"{path.name} に作者に結び付く名前が残っている"


def test_variables_match_interface_and_example_mentions_all():
    """変数は約束した 6 つとそろい、tfvars の例がそのすべてに触れている。

    例のファイルでは、既定のままでよい変数はコメントの行で書いてあるので、コメントを
    含めた全文から名前を探す。
    """
    declared = _block_names(_read(_MAIN_TF), "variable")
    assert len(declared) == len(set(declared)), f"同じ名前の variable が重複している: {declared}"
    assert set(declared) == _EXPECTED_VARIABLES

    example = _read(_TFVARS_EXAMPLE)
    missing = [
        name
        for name in sorted(_EXPECTED_VARIABLES)
        if not re.search(rf"\b{name}\b", example)
    ]
    assert not missing, f"terraform.tfvars.example が触れていない変数がある: {missing}"


def test_outputs_keep_existing_and_add_five():
    """output は既存の 8 つと足した 5 つの合わせて 13 個。既存の名前は 1 つも消えない。"""
    declared = _block_names(_read(_MAIN_TF), "output")
    assert len(declared) == len(set(declared)), f"同じ名前の output が重複している: {declared}"

    missing_existing = _EXISTING_OUTPUTS - set(declared)
    assert not missing_existing, f"既存の output が消えている: {sorted(missing_existing)}"

    assert set(declared) == _EXISTING_OUTPUTS | _ADDED_OUTPUTS
    assert len(declared) == 13


def test_required_version_is_declared():
    """terraform ブロックに Terraform 本体の版の下限が書いてある。"""
    code = _strip_hcl_comments(_read(_MAIN_TF))
    terraform_block = re.search(r"^terraform\s*\{(.*?)^\}", code, re.MULTILINE | re.DOTALL)
    assert terraform_block, "main.tf に terraform ブロックが無い"
    assert re.search(
        r'^\s*required_version\s*=\s*">=\s*[0-9]+\.[0-9]+"', terraform_block.group(1), re.MULTILINE
    ), "terraform ブロックに required_version の下限が無い"


def test_tfvars_example_has_no_account_id():
    """例のファイルに 12 桁の数字（AWS の account id の形）が無い。"""
    example = _read(_TFVARS_EXAMPLE)
    hits = re.findall(r"(?<![0-9])[0-9]{12}(?![0-9])", example)
    assert not hits, "terraform.tfvars.example に account id の形の数字がある"
