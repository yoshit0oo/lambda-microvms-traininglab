# 調査: AWS Lambda MicroVMs `create-microvm-image --hooks` の Ready hook probe が届かない件

- 調査日: 2026-07-07
- 調査対象: 調べた時点のこの repo の `verify/`（MicroVM のイメージを `--hooks` 付きでビルドしていた構成）
- 調査手法: Deep research (5 並列エージェント fan-out: 公式ドキュメント / GitHub Issues / コミュニティ / re:Invent / OSS 実装例)
- 調査の目的: 当時進めていた hooks を使わない設計（no-hooks）と並行し、ready hook probe が届かない原因を Web 一次情報で裏取りする

---

## TL;DR (3-5 行)

1. **公式 API Reference (`/aws/lambda-microvms/runtime/v1/ready` に POST・200=完了 / 503=リトライ)** は判明。`microvmImageHooks.ready` は **path ではなく `ENABLED`/`DISABLED` の enable フラグ**。パスは AWS 側で固定。
2. 症状の第一容疑は **container 側の bind address が `169.254.0.2` になっていたこと**。公式サンプルも第三者実装(aws-samples / donkersgoed)も **全て `0.0.0.0` bind**。`169.254.0.2` を bind せよという AWS 公式記述は皆無。
3. 第二容疑は **`--hooks` の `port` を 8080 にしていたこと**。Aidan Steele (2026-06-23) が「lifecycle hooks は configure したポートを無視して 9000 に配送されるバグがある」と報告済み。aws-samples の公式リファレンス実装も **port 9000** を使用。8080 は app 本体との衝突リスク。
4. 完全一致の GitHub Issue は **icholy/xagent#1088** が唯一。同様に「8080 だと届かない、9000 に振ると `/ready` が来る」と観測。SO / Reddit / dev.to / 日本語圏の技術記事サイトに完全一致ヒットは 0 件。
5. 当時の hooks を使わない設計は妥当な回避策。hooks の挙動を確かめるなら、**「port 9000 + `0.0.0.0` bind + `/aws/lambda-microvms/runtime/v1/ready` へ POST 200」で hooks 版を 1 回通す**のが次の手になる(hooks 版と no-hooks 版の 2 系統を実測で比べられる)。

---

## 1. 発見した情報の要約 (信頼度付き 12 項目)

### 【断定】(一次情報で原文が引用でき、複数エージェントで整合)

**F1. Ready hook probe は HTTP POST で `/aws/lambda-microvms/runtime/v1/ready` に送られる**
- 出典: [docs.aws.amazon.com/lambda/latest/dg/microvms-launching.html](https://docs.aws.amazon.com/lambda/latest/dg/microvms-launching.html) の OpenAPI spec (`"paths": {"/ready": {"post": {...}}}`, `"servers": [{"url": "/aws/lambda-microvms/runtime/v1"}]`)
- 補強: [aws-samples/sample-lambda-microvm-claude-managed-agents](https://github.com/aws-samples/sample-lambda-microvm-claude-managed-agents) の `worker.mjs` が `POST /aws/lambda-microvms/runtime/v1/ready` を受けている
- 発見の質: **断定**

**F2. probe から返すべき HTTP レスポンスは 200 (完了) / 503 (未完・リトライ)**
- 出典: [MicroVM images (microvms-images.html)](https://docs.aws.amazon.com/lambda/latest/dg/microvms-images.html)
  > "HTTP 503: Not yet ready; Lambda retries until timeout. HTTP 200: Initialization complete."
- 補強: aws-samples / donkersgoed 両実装が同じ挙動(準備中=503、完了=200 `{"status":"ok"}`)
- 発見の質: **断定**

**F3. `microvmImageHooks.ready` は path ではなく `ENABLED`/`DISABLED` の enable フラグ**
- 出典: [API_MicrovmImageHooks.html](https://docs.aws.amazon.com/lambda/latest/microvm-api/API_MicrovmImageHooks.html) — フィールド説明は "The path of the hook invoked..." と書きながら Valid Values は `DISABLED | ENABLED` のみ列挙(**ドキュメントの記述と実仕様の齟齬**)
- 発見の質: **断定**(botocore の service model と AWS docs の Valid Values で二重確認)

**F4. Ready hook はビルドフェーズに発火する(ランタイムではない)**
- 出典: [microvms-images.html](https://docs.aws.amazon.com/lambda/latest/dg/microvms-images.html)
  > "Called during the MicroVM image build, after your application starts via ENTRYPOINT or CMD"
- 発見の質: **断定**

**F5. AWS 公式チュートリアル・第三者 OSS 実装は全て `0.0.0.0` (wildcard) に bind している**
- 出典:
  - AWS Getting Started (Node.js): `server.listen(8080)` (デフォルト `::`)
  - [classmethod DevIO の Flask 例](https://dev.classmethod.jp/en/articles/aws-lambda-microvms-flask-suspend-resume/): `app.run(host="0.0.0.0", port=8080)`
  - [aws-samples worker.mjs](https://github.com/aws-samples/sample-lambda-microvm-claude-managed-agents): `HOOK_HOST = "0.0.0.0"`
  - [donkersgoed/github-runner-ochestrator](https://github.com/donkersgoed/github-runner-ochestrator): `listen(port, '0.0.0.0')`
- 発見の質: **断定**(`169.254.0.2` を bind せよという記述は AWS docs にも第三者記事にも一切存在しない)

**F6. `Hooks.port` は 1-65535 の任意ポート**
- 出典: [API_Hooks.html](https://docs.aws.amazon.com/lambda/latest/microvm-api/API_Hooks.html) "port — The port number on which the hooks listener runs. Valid Range: Minimum value of 1. Maximum value of 65535."
- 発見の質: **断定**(ただし F7 の実バグ観測により、実運用では 9000 が事実上の慣習)

**F7. 「lifecycle hooks は configure したポートを無視して 9000 に配送される」バグが観測されている**
- 出典: [Aidan Steele "Some notes on Lambda MicroVMs" (2026-06-23)](https://awsteele.com/blog/2026/06/23/some-notes-on-lambda-microvms.html)
  > "Lifecycle hooks are only delivered on port 9000, regardless of the port you configure. This is probably a bug that will be fixed soon, but it's worth noting if you are an early adopter and value your sanity."
- 補強: [icholy/xagent#1088](https://github.com/icholy/xagent/issues/1088)
  > "AWS lifecycle hooks and xagent control surface both on port 8080; hooks fail to be invoked. **Workaround validated in smoke testing: serve hooks on dedicated port 9000** via `--hooks` configuration."
- 補強: aws-samples 公式リファレンス実装が **port 9000** をデフォルトにしている(HOOK_PORT=9000)
- 発見の質: **断定(第三者観測 × 3 で整合)**。ただし文脈は `/run` `/resume` `/suspend` `/terminate` (ランタイム側)であり、**`create-microvm-image` のビルド時 `/ready` にもこのバグが及ぶかは断定できず(→ F11 で仮説として整理)**

**F8. Lambda MicroVMs は re:Invent 2025 では発表されておらず、2026-06-22 GA と同時に単独発表**
- 出典: [Top announcements of AWS re:Invent 2025 blog](https://aws.amazon.com/blogs/aws/top-announcements-of-aws-reinvent-2025/) に記載なし、CNS376 (What's new with AWS Lambda) にも transcript 上 MicroVMs 0 hit
- 出典: [AWS blog 2026-06-22](https://aws.amazon.com/blogs/aws/run-isolated-sandboxes-with-full-lifecycle-control-aws-lambda-introduces-microvms/)、[What's New 2026-06](https://aws.amazon.com/about-aws/whats-new/2026/06/aws-lambda-microvms/)
- 発見の質: **断定**

### 【推測(強)】(整合する複数根拠あり、ただし 100% 確定ではない)

**F9. 症状の第一容疑は container 側の bind address (`169.254.0.2` bind → probe が届かない)**
- 根拠: F5(公式・第三者いずれも `0.0.0.0` bind、`169.254.0.2` を明示 bind した実装例は 0 件)
- 反証がない: AWS docs に「link-local `169.254.0.2` を Lambda が container に付与している」記述は無い。ネットワーク構成の一次情報が公開されておらず、`169.254.0.2` bind は根拠なしの推定だった可能性が高い
- 発見の質: **推測(強)**

**F10. 症状の第二容疑は `--hooks.port=8080` (probe は port 9000 にしか来ない可能性)**
- 根拠: F7 の第三者観測 × 3(Aidan Steele / icholy xagent / aws-samples 公式)
- 未確定要素: build-time `/ready` にも同バグが及ぶかは実測されていない
- 発見の質: **推測(強)**

### 【推測】/【未確定】

**F11. `/ready` probe の source IP / Host ヘッダは公開情報から特定できない**
- AWS docs に「probe がどの IP から発信されるか」の明示なし
- container 内で見える NIC 構成(link-local `169.254.0.2` を Lambda が付与しているのか、別)の記述なし
- 発見の質: **未確定**(実測でしか埋まらない)

**F12. `create-microvm-image --hooks` の `Ready hook invocation timed out` 症状の公開議論はほぼ皆無**
- Stack Overflow: 完全一致 0 件
- Reddit r/aws: 完全一致 0 件
- GitHub Issue (aws-cli / boto3 / botocore / aws-sdk-* / terraform-provider-aws / pulumi-aws / aws-cdk): 完全一致 0 件、要望のみ ([TF PR #48526](https://github.com/hashicorp/terraform-provider-aws/issues/48526) 等)
- 日本語圏の技術記事サイト: 完全一致 0 件。近いものは、ライフサイクルフックで失敗したことに抽象的に触れた体験談が 1 件あるだけ
- 唯一の完全一致相当は [icholy/xagent#1088](https://github.com/icholy/xagent/issues/1088)(OSS メンテナーの実測)
- 発見の質: **断定**(検索の網羅性はエージェント4名で確認、ただし「無いことの証明」なので厳密には推測寄り)

---

## 2. 実装解決策の候補(優先順位付き)

### 優先度 A: `--hooks` 版を「port 9000 + `0.0.0.0` bind + POST `/aws/lambda-microvms/runtime/v1/ready` に 200」で 1 回通す

- 実装難易度: **低**(現在の Flask ベースの構成をほぼそのまま流用可能)
- 変更点:
  1. Flask を `app.run(host="0.0.0.0", port=9000)` に変える(現状 `169.254.0.2:8080` → `0.0.0.0:9000`)
  2. `@app.route("/aws/lambda-microvms/runtime/v1/ready", methods=["POST"])` を追加、`return "", 200` (準備完了)
  3. `--hooks` を `{"port": 9000, "microvmImageHooks": {"ready": "ENABLED", "readyTimeoutInSeconds": 180}}` に変更
  4. Dockerfile の `EXPOSE 9000`
- 根拠: F5 + F7 (すべての第三者実装がこの構成)
- 期待挙動: probe が届く → 200 で即完了 → CREATED
- **失敗した場合**: F7 のバグが build-time `/ready` にも及んでいる新事実 or 別要因(source IP filter 等)。その場合は当時の hooks を使わない設計にフォールバックする判断材料になる

### 優先度 B: hooks 用の listen ポートを 8080 と 9000 の両方に上げる(保険)

- donkersgoed パターン: `for (const port of [8080, 9000]) { server.listen(port, '0.0.0.0') }`
- 実装難易度: **低**
- 根拠: どちらにも probe が来る可能性を潰す
- ただし優先度 A で通れば不要

### 優先度 C: 当時の hooks を使わない設計（no-hooks）を主軸として維持

- 実装難易度: **既存の実装のまま**
- 根拠: classmethod DevIO / Serverless Operations / Saugat Tiwari すべて `--hooks` を **省略** して成功している(F3 系列)
- リスク: 後の実機で確かめる段で「hooks を使わないと `/run` 等が動かないユースケース」に遭遇したら詰む(ただし本 traininglab は Web console のためこの心配は無い)

### 推奨シーケンス

hooks を使わない設計で先に **成功状態(CREATED)を確保** → 余裕があれば優先度 A で hooks 版を 1 回通し、hooks 版と no-hooks 版の 2 系統を実測で比べる。時間が無ければ優先度 C だけで進めてよい(先行の実装例も no-hooks なので大勢に影響なし)。

---

## 3. 追加調査が必要な項目

### 一次情報のうち手に入らなかったもの

- **AWS が probe を発信する source IP と、container が見る NIC 構成**(`169.254.0.2` が link-local として付与されているのか、それとも通常の eth0 相当なのか) — 公開情報なし。実測(`ip addr show` を build 中の container で吐かせる)でしか埋まらない
- **build-time `/ready` probe に F7 のポート配送バグが及ぶかどうかの明示的言及** — Aidan Steele の記述はランタイム側のみ。優先度 A の実測で埋める必要あり
- **botocore の `service-2.json` (2025-09-09 版)** の GitHub 直接 URL — WebSearch で辿れず(ローカルには持っているので参照は可能)

### 検証が必要な仮説

- **仮説 1**: `--hooks.port` を 9000 にすれば probe が届く(F7 の傍証は強いが未実測)
- **仮説 2**: `0.0.0.0` bind に変えれば `169.254.0.2:8080` bind の "届かない" が解消する(F5 から強く示唆されるが未実測)
- **仮説 3**: Ready hook 発火のトリガは container 内 process の起動完了ではなく、Lambda 側の "app is up" 判定(TCP accept が確認できたら) — 未検証

---

## 4. 主要ソース一覧

### AWS 一次情報
- [Run isolated sandboxes with full lifecycle control: AWS Lambda introduces MicroVMs (2026-06-22 GA blog)](https://aws.amazon.com/blogs/aws/run-isolated-sandboxes-with-full-lifecycle-control-aws-lambda-introduces-microvms/)
- [AWS What's New — AWS Lambda MicroVMs (2026-06)](https://aws.amazon.com/about-aws/whats-new/2026/06/aws-lambda-microvms/)
- [MicroVM images — Developer Guide](https://docs.aws.amazon.com/lambda/latest/dg/microvms-images.html)
- [Running and using MicroVMs (OpenAPI spec 含む)](https://docs.aws.amazon.com/lambda/latest/dg/microvms-launching.html)
- [MicroVM core concepts](https://docs.aws.amazon.com/lambda/latest/dg/microvms-how-it-works.html)
- [Create your first Lambda MicroVM (Getting Started)](https://docs.aws.amazon.com/lambda/latest/dg/microvms-getting-started.html)
- [CreateMicrovmImage API Reference](https://docs.aws.amazon.com/lambda/latest/microvm-api/API_CreateMicrovmImage.html)
- [Hooks type](https://docs.aws.amazon.com/lambda/latest/microvm-api/API_Hooks.html)
- [MicrovmImageHooks type](https://docs.aws.amazon.com/lambda/latest/microvm-api/API_MicrovmImageHooks.html)
- [MicrovmHooks type](https://docs.aws.amazon.com/lambda/latest/microvm-api/API_MicrovmHooks.html)

### 第三者一次情報(実装例・実測)
- [aws-samples/sample-lambda-microvm-claude-managed-agents](https://github.com/aws-samples/sample-lambda-microvm-claude-managed-agents)
- [donkersgoed/github-runner-ochestrator](https://github.com/donkersgoed/github-runner-ochestrator) + [作者ブログ](https://lucvandonkersgoed.com/2026/07/01/i-replaced-my-github-runners-with-lambda-microvms-and-maybe-you-should-too/)
- [icholy/xagent#1088 (Bug: hooks fail to be invoked on port 8080)](https://github.com/icholy/xagent/issues/1088)
- [Aidan Steele "Some notes on Lambda MicroVMs" (2026-06-23)](https://awsteele.com/blog/2026/06/23/some-notes-on-lambda-microvms.html)

### 反例(hooks なし成功例)
- [classmethod DevIO: I Tried Running a Flask App on AWS Lambda MicroVMs](https://dev.classmethod.jp/en/articles/aws-lambda-microvms-flask-suspend-resume/)
- [Serverless Operations: Node.js アプリでサスペンド/レジューム](https://serverless.co.jp/blog/q_jbc6mp3a/)
- [Saugat Tiwari: AWS Lambda MicroVMs Hands-On Guide](https://saugaattiwari.com.np/blog/aws-lambda-microvms/)
- [dev.to / aws-builders: AWS Lambda MicroVMs Your AI Agent](https://dev.to/aws-builders/aws-lambda-microvms-your-ai-agent-can-write-code-but-should-it-execute-it-1ja4)

### 「無い」ことの確認範囲
- 日本語圏の技術記事サイト: 完全一致 0 件(ライフサイクルフックの失敗に抽象的に触れた体験談が 1 件あるだけ)
- Stack Overflow (aws-lambda / aws-lambda-microvms タグ): `"Ready hook invocation timed out"` **0 件**
- Reddit r/aws / r/aws_dev / r/AWSCertifications: **0 件**
- GitHub Issue: aws/aws-cli, boto/boto3, boto/botocore, aws/aws-sdk-js-v3, aws/aws-sdk-go-v2, hashicorp/terraform-provider-aws, pulumi/pulumi-aws, aws/aws-cdk — **完全一致 0 件**
- AWS re:Invent 2025 セッション(CNS376 What's new with AWS Lambda 他): **MicroVMs 言及 0 件**(feature 自体が re:Invent 2025 では未発表)
