"""架空のEC売上データセットを生成する(軸A教材アプリのQ1〜Q5が使う唯一のデータ)。

- 権利フリー・記事掲載自由な自作データ(実在の企業・商品とは無関係)。
- 乱数シード固定(SEED=42)で毎回同じデータが出る。何度消しても再生成できるので、
  生成物(app/data/generated/)は.gitignore対象。
- わざと仕込む「汚れ」:
  1. quantity列の欠損(NaN)
  2. order_date表記ゆれ(ISO "YYYY-MM-DD" と 日始まり "DD/MM/YYYY" の混在。
     DD/MM/YYYY側は日を13〜28に強制しているため month<=12 と衝突せず、
     どのパーサーで読んでも一意に定まる=採点が「表記ゆれの吸収」を公平にチェックできる)
  3. 完全重複行(同一注文が2回入っている)
- reference_answers.json に「模範的なクリーニング手順を適用した場合の正解値」を書き出す。
  kernel/tasks.py の採点コードはこのファイルを読み、受講者の実装方法によらず
  結果の値だけを検証する(コードの書き方は問わない)。
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

SEED = 42
OUT_DIR = Path(__file__).parent / "generated"

N_ORDERS_BASE = 4000
DUP_FRACTION = 0.02
MISSING_QTY_FRACTION = 0.04
SLASH_DATE_FRACTION = 0.30

CATEGORY_PRICE_RANGE = {
    "Electronics": (50, 500),
    "Home": (10, 150),
    "Fashion": (15, 120),
    "Sports": (20, 200),
    "Grocery": (3, 40),
}
PRODUCTS_PER_CATEGORY = 5


def build_products(rng: np.random.Generator) -> pd.DataFrame:
    rows = []
    pid = 1
    for category, (lo, hi) in CATEGORY_PRICE_RANGE.items():
        for i in range(PRODUCTS_PER_CATEGORY):
            product_id = f"P{pid:03d}"
            price = round(float(rng.uniform(lo, hi)), 2)
            rows.append(
                {
                    "product_id": product_id,
                    "product_name": f"{category}-Item-{i + 1}",
                    "category": category,
                    "unit_price": price,
                }
            )
            pid += 1
    return pd.DataFrame(rows)


def build_base_orders(rng: np.random.Generator, products: pd.DataFrame) -> pd.DataFrame:
    n = N_ORDERS_BASE
    order_ids = [f"OD{idx:05d}" for idx in range(1, n + 1)]
    customer_ids = [f"C{c:04d}" for c in rng.integers(1, 501, size=n)]
    product_ids = rng.choice(products["product_id"].to_numpy(), size=n)
    quantities = rng.integers(1, 6, size=n)

    # 日付: 全体の SLASH_DATE_FRACTION 割は「日始まり表記」にする対象。
    # slash対象は day を13〜28に限定して生成することで、月<=12との衝突を避け一意性を保つ。
    is_slash = rng.random(n) < SLASH_DATE_FRACTION
    months = rng.integers(1, 13, size=n)
    days = np.where(
        is_slash,
        rng.integers(13, 29, size=n),  # slash対象: 13-28
        rng.integers(1, 29, size=n),  # ISO対象: 1-28(月末問題を避けるため28まで)
    )
    true_dates = pd.to_datetime(
        {"year": np.full(n, 2024), "month": months, "day": days}
    )

    order_date_str = np.where(
        is_slash,
        true_dates.dt.strftime("%d/%m/%Y"),
        true_dates.dt.strftime("%Y-%m-%d"),
    )

    df = pd.DataFrame(
        {
            "order_id": order_ids,
            "order_date": order_date_str,
            "customer_id": customer_ids,
            "product_id": product_ids,
            "quantity": quantities,
        }
    )
    # 参照用(生成時点の正しい日付。CSVには書き出さない)
    df["_true_date"] = true_dates
    return df


def inject_dirt(rng: np.random.Generator, df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()

    # 1) quantityの欠損
    n = len(df)
    missing_idx = rng.choice(n, size=int(n * MISSING_QTY_FRACTION), replace=False)
    df.loc[df.index[missing_idx], "quantity"] = np.nan

    # 2) 完全重複行(同一注文が2回登録されたケースを模す)
    dup_idx = rng.choice(n, size=int(n * DUP_FRACTION), replace=False)
    dup_rows = df.iloc[dup_idx]
    df = pd.concat([df, dup_rows], ignore_index=True)

    # 提出用CSVの見た目をランダム化(発生順に並んでいると重複が見つけやすすぎるため)
    df = df.sample(frac=1.0, random_state=int(rng.integers(0, 1_000_000))).reset_index(drop=True)
    return df


def clean_reference(raw_orders: pd.DataFrame) -> pd.DataFrame:
    """Q2で受講者に作ってほしい`orders_clean`の模範的な作り方(採点の正解算出に使う)。"""
    df = raw_orders.drop(columns=["_true_date"], errors="ignore").copy()
    df["order_date"] = pd.to_datetime(df["order_date"], format="mixed", dayfirst=True)
    df = df.drop_duplicates()
    df = df.dropna(subset=["quantity"])
    df["quantity"] = df["quantity"].astype(int)
    return df


def build_reference(raw_orders_csv: pd.DataFrame, products: pd.DataFrame) -> dict:
    clean = clean_reference(raw_orders_csv)

    merged = clean.merge(products, on="product_id", how="left")
    merged["sales"] = merged["quantity"] * merged["unit_price"]

    category_sales = merged.groupby("category")["sales"].sum().round(2)
    top_categories = category_sales.sort_values(ascending=False).index.tolist()[:3]

    product_sales = merged.groupby("product_id")["sales"].sum().sort_values(ascending=False)
    top_product_id = product_sales.index[0]

    top_product_rows = merged[merged["product_id"] == top_product_id].copy()
    top_product_rows["month"] = top_product_rows["order_date"].dt.month
    monthly = top_product_rows.groupby("month")["sales"].sum().sort_index()
    last3 = monthly.tail(3)
    predicted_next_month = float(last3.mean())

    # 表記ゆれの吸収を個別に確認するためのサンプル(slash表記/ISO表記を1件ずつ)。
    # quantityが欠損している行は Q2 のクリーニングで落ちてしまい orders_clean に
    # 残らないため、サンプルは非欠損行から選ぶ。
    not_missing = raw_orders_csv["quantity"].notna()
    slash_mask = raw_orders_csv["order_date"].str.contains("/") & not_missing
    sample_slash = raw_orders_csv.loc[slash_mask].iloc[0]
    sample_iso = raw_orders_csv.loc[~slash_mask & not_missing].iloc[0]

    return {
        "raw_row_count": int(len(raw_orders_csv)),
        "raw_missing_quantity": int(raw_orders_csv["quantity"].isna().sum()),
        "clean_row_count": int(len(clean)),
        "category_sales": {k: float(v) for k, v in category_sales.items()},
        "top_categories": top_categories,
        "top_product_id": top_product_id,
        "predicted_next_month_sales": round(predicted_next_month, 2),
        "predicted_next_month_tolerance_ratio": 0.30,
        "date_parse_samples": [
            {
                "order_id": sample_slash["order_id"],
                "raw": sample_slash["order_date"],
                "expected_iso_date": sample_slash["_true_date"].strftime("%Y-%m-%d"),
            },
            {
                "order_id": sample_iso["order_id"],
                "raw": sample_iso["order_date"],
                "expected_iso_date": sample_iso["_true_date"].strftime("%Y-%m-%d"),
            },
        ],
    }


def main() -> None:
    rng = np.random.default_rng(SEED)
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    products = build_products(rng)
    base_orders = build_base_orders(rng, products)
    dirty_orders = inject_dirt(rng, base_orders)

    reference = build_reference(dirty_orders, products)

    products.to_csv(OUT_DIR / "products.csv", index=False)
    dirty_orders.drop(columns=["_true_date"]).to_csv(OUT_DIR / "orders.csv", index=False)
    (OUT_DIR / "reference_answers.json").write_text(
        json.dumps(reference, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"generated: {OUT_DIR / 'orders.csv'} ({len(dirty_orders)} rows)")
    print(f"generated: {OUT_DIR / 'products.csv'} ({len(products)} rows)")
    print(f"generated: {OUT_DIR / 'reference_answers.json'}")
    print(json.dumps(reference, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
