"""講師ビューの確認と失敗表示が、ページを止めない作りであることの回帰テスト。

ブラウザ組み込みの `confirm()` / `alert()` はページの JS を同期的に止める。止まると
困るものが 2 つある。

1. 講師ビューの 5 秒ごとの自動更新。ダイアログを開いたまま放置すると一覧が古いまま
   になり、他の受講者の state が更新されない。
2. 画面の自動操作（ブラウザ拡張や将来の UI テストからの操作）。組み込みダイアログは
   DOM の外に出るので、操作する手段が無いまま固まる。

そのため確認は `<dialog>`（`askConfirm`）、失敗の表示は一覧カード内の行
（`showLabsError`）で行う。ここでは「組み込みのダイアログに戻っていないこと」だけを
見る。中身の見た目はこのテストの関心事ではない。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_INDEX_HTML = Path(__file__).resolve().parents[2] / "src" / "orchestrator" / "index.html"


@pytest.fixture(scope="module")
def source_lines():
    text = _INDEX_HTML.read_text(encoding="utf-8")
    # 行コメントは対象外（「組み込みの confirm は使わない」と書いた説明文まで拾わない）。
    return [line for line in text.splitlines() if not line.strip().startswith("//")]


@pytest.mark.parametrize("builtin", ["confirm", "alert", "prompt"])
def test_no_blocking_builtin_dialogs(source_lines, builtin):
    """`confirm(` / `alert(` / `prompt(` の呼び出しが 1 つも無い。

    `askConfirm(` は別物なので、直前が `ask` のものは除く。
    """
    pattern = re.compile(r"(?<!ask)\b%s\s*\(" % builtin)
    hits = [line.strip() for line in source_lines if pattern.search(line)]
    assert hits == [], f"組み込みの {builtin}() に戻っている: {hits}"


def test_confirm_dialog_element_exists(source_lines):
    """確認は `<dialog>` で出す。DOM に残るので自動操作から押せる。"""
    text = "\n".join(source_lines)
    assert '<dialog id="confirm-dialog"' in text
    assert "showModal()" in text
    assert "function askConfirm(" in text


def test_lab_operations_ask_before_acting(source_lines):
    """停止 / 再開 / 削除の 3 つとも、実行の前に確認を挟む。

    停止は元に戻せるが、戻るまでの間は他人の作業が止まる。削除は戻せない。
    どれも押し間違いの相手が人なので、3 つとも聞く。
    """
    text = "\n".join(source_lines)
    assert len(re.findall(r"await askConfirm\(", text)) == 3
    # 誰に対する操作かを文面に出す（labId だけだと押し間違いに気づけない）。
    assert len(re.findall(r"askConfirm\(`\$\{btn\.dataset\.who\}", text)) == 3


def test_failures_are_shown_in_the_page(source_lines):
    """操作の失敗は一覧カードの中に出す（組み込みの alert に戻っていない）。"""
    text = "\n".join(source_lines)
    assert 'id="labs-error"' in text
    assert "function showLabsError(" in text
    # 3 経路とも失敗時にこれを呼ぶ。
    assert len(re.findall(r"showLabsError\(", text)) >= 4  # 定義 1 + 呼び出し 3
