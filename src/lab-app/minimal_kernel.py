"""診断用の極小 Flask アプリ。

lab_kernel.py の依存(simple_websocket / pandas / matplotlib / threading / HMAC /
tasks)を全部剥がし、Flask + hook 5本 + 全リクエスト打刻だけの最小構成にすることで、
runtime とコンテナ間の疎通問題なのか lab_kernel.py 固有の問題なのかを切り分ける。
"""

from __future__ import annotations

import logging
import os
import sys
import time

from flask import Flask, request

# 標準出力に INFO 打刻(flush 必須。stdout バッファで見えなくなる事故防止)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)

print(f"[{time.time():.3f}] minimal_kernel starting", flush=True)
for k in sorted(os.environ.keys()):
    v = os.environ[k]
    v_short = v if len(v) < 300 else v[:300] + "...(truncated)"
    print(f"[env] {k}={v_short}", flush=True)

app = Flask(__name__)


@app.before_request
def _log_incoming():
    print(
        f"[{time.time():.3f}] REQ {request.method} {request.path} "
        f"from={request.remote_addr} host={request.host}",
        flush=True,
    )


@app.route(
    "/aws/lambda-microvms/runtime/v1/ready",
    methods=["GET", "POST", "PUT", "HEAD", "OPTIONS"],
)
def hook_ready():
    print(f"[{time.time():.3f}] READY hook fired ({request.method})", flush=True)
    return "", 200


@app.route(
    "/aws/lambda-microvms/runtime/v1/validate",
    methods=["GET", "POST", "PUT", "HEAD", "OPTIONS"],
)
def hook_validate():
    print(f"[{time.time():.3f}] VALIDATE hook fired ({request.method})", flush=True)
    return "", 200


@app.route(
    "/aws/lambda-microvms/runtime/v1/run",
    methods=["GET", "POST", "PUT", "HEAD", "OPTIONS"],
)
def hook_run():
    print(f"[{time.time():.3f}] RUN hook fired ({request.method}) body={request.get_data()!r}", flush=True)
    return "", 200


@app.route(
    "/aws/lambda-microvms/runtime/v1/resume",
    methods=["GET", "POST", "PUT", "HEAD", "OPTIONS"],
)
def hook_resume():
    print(f"[{time.time():.3f}] RESUME hook fired ({request.method})", flush=True)
    return "", 200


@app.route(
    "/aws/lambda-microvms/runtime/v1/suspend",
    methods=["GET", "POST", "PUT", "HEAD", "OPTIONS"],
)
def hook_suspend():
    print(f"[{time.time():.3f}] SUSPEND hook fired ({request.method})", flush=True)
    return "", 200


@app.route(
    "/aws/lambda-microvms/runtime/v1/terminate",
    methods=["GET", "POST", "PUT", "HEAD", "OPTIONS"],
)
def hook_terminate():
    print(f"[{time.time():.3f}] TERMINATE hook fired ({request.method})", flush=True)
    return "", 200


@app.route(
    "/aws/lambda-microvms/runtime/v1/<path:hook>",
    methods=["GET", "POST", "PUT", "HEAD", "OPTIONS"],
)
def hook_catchall(hook: str):
    print(f"[{time.time():.3f}] CATCHALL runtime/v1/{hook} ({request.method})", flush=True)
    return "", 200


@app.route(
    "/<path:anywhere>",
    methods=["GET", "POST", "PUT", "HEAD", "OPTIONS", "DELETE", "PATCH"],
)
def super_catchall(anywhere: str):
    print(f"[{time.time():.3f}] SUPER-CATCHALL /{anywhere} ({request.method})", flush=True)
    return "", 200


@app.route("/", methods=["GET", "POST", "PUT", "HEAD", "OPTIONS"])
def root():
    print(f"[{time.time():.3f}] ROOT / ({request.method})", flush=True)
    return "", 200


if __name__ == "__main__":
    print(f"[{time.time():.3f}] app.run(host=0.0.0.0, port=8080, threaded=True)", flush=True)
    app.run(host="0.0.0.0", port=8080, threaded=True)
