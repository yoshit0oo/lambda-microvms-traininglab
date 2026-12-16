# Lambda MicroVMs 教材アプリ(データ分析ハンズオン)のコンテナイメージ。
# Base: python:3.12-slim(Debian bookworm)。Lambda MicroVMs は ARM64(aarch64) 環境で走るため、
# pandas/matplotlib は wheel(manylinux2014_aarch64)から取れる 3.12 系を選ぶ。
# (Alpine系のmusl wheelはpandas/matplotlibが公式提供していないためbookworm系にする)
FROM python:3.12-slim

WORKDIR /app

# pandas/matplotlib は wheel を pip でそのまま入れる。ネイティブビルドが要らないため
# build-essentialは不要(将来wheel未提供のパッケージを増やす場合はここに追加)。
# バージョンピン: 2026-07 時点で pandas/matplotlib の破壊的変更が入りやすいため固定する。
# simple-websocket は WebSocket ハンドシェイクの subprotocol negotiation を細かく制御
# したいので直接使う(flask-sock はルート単位の静的 kwargs しか渡せず、接続ごとの
# subprotocol 選択に向かないため不採用)。
RUN pip install --no-cache-dir \
      flask==3.0.3 \
      simple-websocket==1.0.0 \
      pandas==2.2.3 \
      matplotlib==3.9.2

# 教材アプリ本体(カーネル・課題定義・データセット)を焼き込む。
# data/ の CSV/JSON は Q1〜Q5 の課題が読み込む固定の正解データ。
COPY lab_kernel.py tasks.py ./
COPY data/ ./data/

# 出力ディレクトリ(matplotlib のグラフ保存先)。MicroVM 上は /tmp が書き込み可能。
RUN mkdir -p /tmp/lab-output

EXPOSE 8080
CMD ["python", "-u", "lab_kernel.py"]
