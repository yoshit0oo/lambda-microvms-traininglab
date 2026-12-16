"""Q1〜Q5の課題定義(課題文・ヒント・解答例・採点コード)。

採点(`verify`)は lab_kernel.py が SESSION_GLOBALS(受講者がexecしてきた変数の入れ物)
に対して直接呼び出す方式で、外部の採点サーバは不要。正解値は
reference_answers.json から読み、受講者の実装方法は問わず結果の値だけを見る。

reference_answers.json を書き出すのは、repo の直下からのパスで
app/data/generate_dataset.py。このスクリプトはイメージに入らず、イメージに入るのは
生成済みの data/ のファイルだけ(Dockerfile の COPY data/)。相対の data/ で書くと
src/lab-app/data/ に生成のスクリプトがあるように読めるので、置き場所を repo の直下から書く。
"""

from __future__ import annotations

ORDER = ["Q1", "Q2", "Q3", "Q4", "Q5"]


def _fail(msg: str):
    return False, msg


def _ok(msg: str):
    return True, msg


def verify_q1(g: dict, ref: dict):
    orders = g.get("orders")
    if orders is None:
        return _fail("`orders` が見つかりません。orders.csv を読み込んで `orders` に代入してください。")
    if not hasattr(orders, "shape") or not hasattr(orders, "isna"):
        return _fail("`orders` は pandas DataFrame にしてください。")
    if len(orders) != ref["raw_row_count"]:
        return _fail(
            f"orders の行数が想定と違います(想定 {ref['raw_row_count']} 行、実際 {len(orders)} 行)。"
            "CSV全体を読み込めていますか?"
        )
    row_count = g.get("row_count")
    if row_count != ref["raw_row_count"]:
        return _fail(f"`row_count` が想定と違います(想定 {ref['raw_row_count']}、実際 {row_count})。")
    missing_quantity = g.get("missing_quantity")
    if missing_quantity != ref["raw_missing_quantity"]:
        return _fail(
            f"`missing_quantity` が想定と違います(想定 {ref['raw_missing_quantity']}、実際 {missing_quantity})。"
            "quantity列の欠損数を数えてください。"
        )
    return _ok(
        f"OK! orders は {row_count} 行、quantity の欠損は {missing_quantity} 件でした。"
        "次はQ2でこの汚れを片付けます。"
    )


def verify_q2(g: dict, ref: dict):
    orders_clean = g.get("orders_clean")
    if orders_clean is None:
        return _fail("`orders_clean` が見つかりません。")
    if not hasattr(orders_clean, "dtypes"):
        return _fail("`orders_clean` は pandas DataFrame にしてください。")

    if int(orders_clean.duplicated().sum()) != 0:
        return _fail("重複行が残っています。`drop_duplicates()` を使ってください。")

    if "quantity" not in orders_clean.columns:
        return _fail("`quantity` 列がありません。")
    if int(orders_clean["quantity"].isna().sum()) != 0:
        return _fail("quantity に欠損が残っています。`dropna` してください。")
    if orders_clean["quantity"].dtype.kind not in "iu":
        return _fail(
            f"quantity が整数型になっていません(現在の型: {orders_clean['quantity'].dtype})。"
            "`.astype(int)` してください。"
        )

    if "order_date" not in orders_clean.columns:
        return _fail("`order_date` 列がありません。")
    if orders_clean["order_date"].dtype.kind != "M":
        return _fail(
            f"order_date が日付型になっていません(現在の型: {orders_clean['order_date'].dtype})。"
            "`pd.to_datetime(...)` で変換してください。"
        )

    if len(orders_clean) != ref["clean_row_count"]:
        return _fail(
            f"orders_clean の行数が想定と違います(想定 {ref['clean_row_count']} 行、実際 {len(orders_clean)} 行)。"
            "重複除去とdropnaの両方をやっていますか?"
        )

    for sample in ref["date_parse_samples"]:
        rows = orders_clean[orders_clean["order_id"] == sample["order_id"]]
        if rows.empty:
            return _fail(f"order_id={sample['order_id']} が orders_clean に見つかりません。")
        parsed = rows.iloc[0]["order_date"]
        if parsed.strftime("%Y-%m-%d") != sample["expected_iso_date"]:
            return _fail(
                f"order_id={sample['order_id']}(元表記: {sample['raw']})の日付が正しく解釈されていません"
                f"(想定 {sample['expected_iso_date']}、実際 {parsed.strftime('%Y-%m-%d')})。"
                "表記ゆれ(ISO/日始まりスラッシュ)の両方を吸収できていますか?"
            )

    return _ok(f"OK! orders_clean は {len(orders_clean)} 行、欠損・重複・日付表記ゆれを解消できました。")


def verify_q3(g: dict, ref: dict):
    products = g.get("products")
    if products is None:
        return _fail("`products` が見つかりません。products.csv を読み込んでください。")

    category_sales = g.get("category_sales")
    if category_sales is None:
        return _fail("`category_sales` が見つかりません。")

    try:
        items = dict(category_sales.items()) if hasattr(category_sales, "items") else dict(category_sales)
    except Exception:
        return _fail("`category_sales` はカテゴリ名をindex(またはkey)にしたSeries/dictにしてください。")

    for cat, expected in ref["category_sales"].items():
        if cat not in items:
            return _fail(f"category_sales に '{cat}' がありません。")
        actual = float(items[cat])
        if abs(actual - expected) > max(1.0, expected * 0.01):
            return _fail(
                f"'{cat}' の売上合計が想定と違います(想定 {expected:.2f}、実際 {actual:.2f})。"
                "quantity*unit_price の合計をgroupbyしていますか?"
            )

    return _ok("OK! カテゴリ別の売上集計が正しく計算できました。")


def verify_q4(g: dict, ref: dict):
    top_categories = g.get("top_categories")
    if top_categories is None:
        return _fail("`top_categories` が見つかりません。")
    actual_list = list(top_categories)
    if actual_list != ref["top_categories"]:
        return _fail(
            f"top_categories が想定と違います(想定 {ref['top_categories']}、実際 {actual_list})。"
            "売上降順で上位3件になっていますか?"
        )

    output_dir = g.get("OUTPUT_DIR")
    if not output_dir:
        return _fail("OUTPUT_DIR が見つかりません(カーネル起動時に設定されるはずです)。")

    import os

    chart_path = os.path.join(output_dir, "q4_category_sales.png")
    if not os.path.exists(chart_path) or os.path.getsize(chart_path) == 0:
        return _fail(
            f"グラフの画像ファイルが見つかりません({chart_path})。"
            "plt.savefig(f\"{OUTPUT_DIR}/q4_category_sales.png\") で保存してください。"
        )

    return _ok("OK! 上位3カテゴリと棒グラフを確認できました。")


def verify_q5(g: dict, ref: dict):
    predicted = g.get("predicted_next_month_sales")
    if predicted is None:
        return _fail("`predicted_next_month_sales` が見つかりません。")
    try:
        predicted = float(predicted)
    except (TypeError, ValueError):
        return _fail("`predicted_next_month_sales` は数値にしてください。")

    expected = ref["predicted_next_month_sales"]
    tol_ratio = ref["predicted_next_month_tolerance_ratio"]
    diff_ratio = abs(predicted - expected) / expected
    if diff_ratio > tol_ratio:
        lo = expected * (1 - tol_ratio)
        hi = expected * (1 + tol_ratio)
        return _fail(
            f"予測値が許容範囲外です(想定レンジ {lo:.2f} 〜 {hi:.2f}、実際 {predicted:.2f})。"
            "最多売上商品を特定できていますか? 直近数ヶ月の平均などで再挑戦してください。"
        )

    return _ok(f"OK! 予測値 {predicted:.2f} は許容範囲内でした(参考値 {expected:.2f})。総合課題クリアです。")


TASKS = {
    "Q1": {
        "id": "Q1",
        "title": "読み込みと欠損確認",
        "prompt": (
            "`DATA_DIR` にある `orders.csv` を読み込み、まずデータの素性を掴みましょう。\n\n"
            "(pandasは `pd` として、matplotlib.pyplotは `plt` としてimport済みです。"
            "自分で `import` し直しても構いません。)\n\n"
            "作ってほしい変数:\n"
            "- `orders`: orders.csv を読み込んだ DataFrame\n"
            "  (`pd.read_csv(f\"{DATA_DIR}/orders.csv\")`)\n"
            "- `row_count`: `orders` の行数 (int)\n"
            "- `missing_quantity`: `quantity` 列の欠損(NaN)行数 (int)\n"
        ),
        "hint": "pandasの `len(df)` と `df['col'].isna().sum()` を使うと一発で数えられます。",
        "solution": (
            "import pandas as pd\n\n"
            "orders = pd.read_csv(f\"{DATA_DIR}/orders.csv\")\n"
            "row_count = len(orders)\n"
            "missing_quantity = int(orders[\"quantity\"].isna().sum())\n"
        ),
        "verify": verify_q1,
    },
    "Q2": {
        "id": "Q2",
        "title": "欠損処理と型変換",
        "prompt": (
            "`orders` の汚れを片付けます。以下をすべて満たす `orders_clean` を作ってください。\n\n"
            "- 完全重複行を除去 (`drop_duplicates`)\n"
            "- `quantity` が欠損している行を除去 (`dropna`)\n"
            "- `quantity` を整数型(int)に変換\n"
            "- `order_date` の表記ゆれ(ISO/日始まりスラッシュが混在)を吸収した上で日付型に変換\n"
        ),
        "hint": (
            "pd.to_datetime(orders['order_date'], format='mixed', dayfirst=True) で"
            "表記ゆれをまとめて解決できます。重複除去とdropnaの順序はどちらが先でも構いません。"
        ),
        "solution": (
            "orders_clean = orders.drop_duplicates()\n"
            "orders_clean = orders_clean.dropna(subset=[\"quantity\"])\n"
            "orders_clean[\"quantity\"] = orders_clean[\"quantity\"].astype(int)\n"
            "orders_clean[\"order_date\"] = pd.to_datetime(\n"
            "    orders_clean[\"order_date\"], format=\"mixed\", dayfirst=True\n"
            ")\n"
        ),
        "verify": verify_q2,
    },
    "Q3": {
        "id": "Q3",
        "title": "カテゴリ別集計",
        "prompt": (
            "`products.csv` を読み込んで `products` に格納し、`orders_clean` と結合して"
            "カテゴリ別の売上合計を求めます。\n\n"
            "作ってほしい変数:\n"
            "- `products`: `pd.read_csv(f\"{DATA_DIR}/products.csv\")`\n"
            "- `category_sales`: カテゴリ名をindex(またはkey)にした、"
            "`quantity * unit_price` の合計を `category` でgroupbyしたもの\n"
        ),
        "hint": (
            "orders_clean.merge(products, on='product_id') してから "
            "'quantity'*'unit_price' の列を作り、groupby('category')['sales'].sum() します。"
        ),
        "solution": (
            "products = pd.read_csv(f\"{DATA_DIR}/products.csv\")\n"
            "merged = orders_clean.merge(products, on=\"product_id\")\n"
            "merged[\"sales\"] = merged[\"quantity\"] * merged[\"unit_price\"]\n"
            "category_sales = merged.groupby(\"category\")[\"sales\"].sum()\n"
        ),
        "verify": verify_q3,
    },
    "Q4": {
        "id": "Q4",
        "title": "可視化",
        "prompt": (
            "カテゴリ別売上を棒グラフにして保存し、上位3カテゴリを変数にまとめます。\n"
            "(matplotlib.pyplotは `plt` としてimport済みです。)\n\n"
            "作ってほしい変数・ファイル:\n"
            "- `top_categories`: `category_sales` の売上上位3カテゴリ名を降順で並べたリスト\n"
            "- 棒グラフを作成して `f\"{OUTPUT_DIR}/q4_category_sales.png\"` に保存 (`plt.savefig(...)`)\n"
        ),
        "hint": (
            "category_sales.sort_values(ascending=False).index[:3].tolist() で"
            "上位3件のリストが作れます。保存後は plt.close() を忘れずに。"
        ),
        "solution": (
            "import matplotlib.pyplot as plt\n\n"
            "top_categories = category_sales.sort_values(ascending=False).index[:3].tolist()\n\n"
            "plt.figure()\n"
            "category_sales.sort_values(ascending=False).plot(kind=\"bar\")\n"
            "plt.ylabel(\"sales\")\n"
            "plt.tight_layout()\n"
            "plt.savefig(f\"{OUTPUT_DIR}/q4_category_sales.png\")\n"
            "plt.close()\n"
        ),
        "verify": verify_q4,
    },
    "Q5": {
        "id": "Q5",
        "title": "総合ミニ課題(翌月予測)",
        "prompt": (
            "これまでの集計を使って、**最も売上の大きい商品**の**翌月の売上金額を予測**してください。\n"
            "移動平均でも直近1ヶ月の値をそのまま使う方法でも構いません(許容誤差 ±30%)。\n\n"
            "作ってほしい変数:\n"
            "- `predicted_next_month_sales`: 予測売上金額 (float)\n"
        ),
        "hint": (
            "orders_clean と products を結合してproduct_idごとの売上合計を求め、最多の商品を特定します。"
            "その商品だけを月ごとにgroupbyし、直近1〜3ヶ月の平均を次月予測とするのが簡単です。"
        ),
        "solution": (
            "merged = orders_clean.merge(products, on=\"product_id\")\n"
            "merged[\"sales\"] = merged[\"quantity\"] * merged[\"unit_price\"]\n"
            "product_sales = merged.groupby(\"product_id\")[\"sales\"].sum().sort_values(ascending=False)\n"
            "top_product_id = product_sales.index[0]\n\n"
            "top_rows = merged[merged[\"product_id\"] == top_product_id].copy()\n"
            "top_rows[\"month\"] = top_rows[\"order_date\"].dt.month\n"
            "monthly = top_rows.groupby(\"month\")[\"sales\"].sum().sort_index()\n"
            "predicted_next_month_sales = float(monthly.tail(3).mean())\n"
        ),
        "verify": verify_q5,
    },
}
