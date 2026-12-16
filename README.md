# lambda-microvms-traininglab

This repository provisions an isolated lab environment for each trainee on demand with AWS Lambda MicroVMs. Each trainee gets a browser-based Python exercise environment, and the instructor sees everyone's progress on one page. An instructor sets it up in their own AWS account with one script, hands out access codes, and tears everything down with another script after the session. The rest of this README is written in Japanese.

研修の受講者 1 人に 1 つずつ、隔離された演習環境（ブラウザから使う Python の演習）を Lambda MicroVMs で払い出す基盤です。講師は自分の AWS アカウントにスクリプト 1 本で立ち上げ、受講者にコードを配り、研修が終わったらもう 1 本のスクリプトで片付けます。AWS を使わずに手元で教材を試すローカル試作も同じ repo に入っています。

## 構成

```text
app/                  ローカル試作（AWS 不要。Flask の 1 プロセスが制御プレーンと台帳と kernel の代わりをする）
  data/                 架空の EC 売上データとその生成スクリプト（seed 固定・欠損や表記ゆれや重複を混ぜてある）
  kernel/               再開できる Python の kernel と、課題 Q1〜Q5 の定義・採点（tasks.py）
  local/                静的配信・台帳の API・セッション管理
  web/                  受講者画面と講師画面
  e2e/test_e2e.py       ローカル E2E（受講者の操作を WebSocket で再現する）
src/                  AWS に載せる本体
  lab-app/              MicroVM のイメージ（Dockerfile・kernel・課題・データ）
  orchestrator/         払い出し・一覧・トークンの発行・中断と再開・削除・画面の配信を受け持つ Lambda
  authorizer/           配布コードを台帳で確かめる API Gateway の Lambda authorizer
  reaper/               期限切れのラボを掃除し、台帳と実体のずれを直す Lambda（定期起動）
scripts/              立ち上げ（bootstrap.py）・片付け（teardown.py）と、その共通部品・公開前の検査
verify/               Terraform（main.tf と変数の例）と、講師向けの手順書（runbook.md）・Terraform のテスト
  docs/                 ready hook の調査メモ
docs/design.md        設計の理由（手を入れる前に読む）
tests/unit/           単体テスト（AWS にもネットワークにも出ない）
構成図.drawio          構成図
構成図-v2.drawio       構成図（新しい版）
```

単体テストは `pip install -r requirements-dev.txt` で依存を入れ、repo の直下で `python3 -m pytest` を実行します。`release-exclude.txt` は、作者が公開物を作るときに外すものの一覧です。

## 許諾

この repo は MIT License で公開しています（`LICENSE`）。教材として入っている架空のデータ（`app/data` と `src/lab-app/data`）と課題の定義（`tasks.py`）も同じ許諾です。

`src/orchestrator/botocore-models/` と `src/reaper/botocore-models/` に同梱しているサービスモデルだけは、元の許諾（Apache License 2.0）のままです。出所と著作権表示は `NOTICE` に書いています。

## 既知の制約と範囲外

この版で扱わないもの:

- **独自ドメインと証明書**: API Gateway と MicroVM の既定のエンドポイントをそのまま使います。独自ドメインと、そのための HTTPS の証明書の設定はありません
- **流量制限**: 連打の上限を置いているのは、MicroVM からの採点報告の受け口（`POST /labs/{labId}/progress`）だけです。ほかの経路の流量制限と WAF はありません
- **ラボ間の通信の隔離**: MicroVM ごとに VM として分かれていますが、網の設定でラボどうしの通信を止めることはしていません。入口は全体向けの接続口、出口はインターネット向けの接続口を使います

今のコードにある制約:

- 講師の一覧に出る進捗は、合格した課題の数のバーと試行回数だけです。課題ごとの列とヒントを使ったかどうかは一覧に出ません（台帳には課題ごとに残っています）
- 解答の公開の切り替えは、ローカル試作にだけあります。AWS に載せる本体にはありません
- ロールは講師と受講者の 2 つだけで、補助講師（TA）のような中間のロールはありません
- 受講者コードは、ラボを消したとき（講師が消したとき、または最長 8 時間を過ぎて reaper が掃除したとき）に一緒に消えて失効します。研修の終わりの時刻を決めて全員分をまとめて失効させる仕組みはありません。講師コードに期限は無く、要らなくなったら手で失効させます（`verify/runbook.md` の「継続運用」の章）
- 1 つのラボが使えるのは、動いている時間と中断している時間を合わせて最長 8 時間です
- 何台かをまとめて払い出す途中で 1 台が失敗すると、そこで止まります。それまでに立ったラボは残り、一覧に出るので講師が消します
- MicroVM のイメージの ready hook（`--hooks`）は使っていません。試したときに準備完了の問い合わせがアプリに一度も届かなかったためで、代わりに MicroVM が動き始めてから制御プレーンが `POST /admin/init` で初期化します（`docs/design.md`）
- 課題の定義（`tasks.py`）はローカル試作と本体の 2 か所に同じものがあり、片方を直したらもう片方も直します。kernel（`lab_kernel.py`）は試作と本体で別の実装です

## 費用

### 常時かかるもの

使った分だけ課金されるサービス（Lambda・API Gateway・DynamoDB のオンデマンド・EventBridge Scheduler）で組んでいるので、ラボが 1 台も動いていなければほとんどかかりません。立ち上げている間に積み上がるのは、MicroVM のイメージの保管料、reaper が 5 分ごとに起動する分の Lambda の実行、ロググループと S3 のごくわずかな保管料です。

### ラボ 1 台 1 時間あたり

MicroVM は動いている間、vCPU とメモリの量に応じて秒単位で課金されます。1 時間あたりの概算は次の式で求めます。

```text
1 時間あたり = (vCPU の数 × vCPU 秒の単価 + メモリの GB 数 × GB 秒の単価) × 3600
```

この repo のスクリプトと制御プレーンは MicroVM の大きさを指定していないので、Lambda MicroVMs の既定の大きさ（ベースラインが 1 vCPU・メモリ 2 GB）で動きます。負荷が高いときはベースラインの最大 4 倍（4 vCPU・8 GB）まで自動で広がり、ベースラインを超えた分は使った時間だけ課金されます。MicroVM は ARM（Graviton）で動くので、Graviton（ARM）の単価を使います。

次の表は、例として `ap-northeast-1`（アジアパシフィック（東京））の単価で計算した概算です。単価は 2026-11-29 に AWS の料金ページ（https://aws.amazon.com/lambda/pricing/）で読みました。ページの中を、英語のページなら `MicroVMs`、日本語のページなら `MicroVM` の語で探すと MicroVM の料金の節が見つかります（読んだ時点の見出しは「Lambda MicroVM の料金」）。その節のリージョンの欄でリージョンを選ぶと、そのリージョンの単価が出ます。請求額ではありません。単価は変わることがあり、税・データ転送・スナップショットの料金は含みません。

| もの | 値 |
| --- | --- |
| vCPU 秒の単価 | USD 0.0000322421 |
| GB 秒の単価 | USD 0.0000042688 |
| ベースラインのまま 1 時間（1 vCPU・2 GB） | (1 × 0.0000322421 + 2 × 0.0000042688) × 3600 = 約 USD 0.147 |
| 上限まで広がったまま 1 時間（4 vCPU・8 GB） | (4 × 0.0000322421 + 8 × 0.0000042688) × 3600 = 約 USD 0.587 |

ほかのリージョンで使うときは、料金ページで同じ節を `MicroVMs`（日本語のページなら `MicroVM`）の語で探し、その節のリージョンの欄を使うリージョンに切り替えて単価を確かめ、上の式に当てはめます。中断（suspend）と再開（resume）のたびにスナップショットの書き込みと読み出しの料金がかかり、中断している間は計算の課金が止まって保管料だけがかかります。操作の無い時間が 15 分を超えたラボは中断し、次の接続で再開します。

### 片付けないと課金され続けるもの

- 動いたままの MicroVM（中断したものも保管料がかかります）
- MicroVM のイメージ
- S3 のバケットの中身（イメージのビルドに使ったコードの zip）
- CloudWatch Logs のロググループ（Lambda の監査ログとイメージのビルドのログ）

研修が終わったら、下の「片付け」のスクリプトで消し、残存確認が 0 件になるのを確かめます。

## 前提

| もの | 版 | 使うところ |
| --- | --- | --- |
| Terraform | 1.11 以上 | 立ち上げと片付けのスクリプトが中で呼ぶ。同梱の `terraform test` が 1.11 からの指定を使うので、下限を 1.11 の 1 つにそろえた。1.7〜1.10 が入っているときは更新が要る |
| AWS CLI | v2 の 2.35.10 以上 | `lambda-microvms` の副コマンドが要る |
| Python | 3.11 以上 | スクリプトとローカル試作。3.11 で動作を確かめた。単体テストが 3.11 で入った標準ライブラリの `tomllib` を使う |

イメージのビルドに渡す zip は、スクリプトが Python の標準ライブラリで作るので、zip のコマンドなど別のツールは要りません。

動かす環境は macOS・Linux・WSL です。Windows ネイティブ（PowerShell やコマンドプロンプト）は対象外です。

## 権限

検証用のアカウントで、管理者権限のある利用者として回すことを前提にしています。最小権限のポリシーは用意していません。立ち上げと片付けで使うサービスと、主な操作は次のとおりです。

| サービス | 主な操作 |
| --- | --- |
| API Gateway | HTTP API・ルート・Lambda authorizer・ステージの作成と削除 |
| Lambda | 関数 3 つの作成と削除、API Gateway からの呼び出しの許可 |
| DynamoDB | 表 3 つ（labs・codes・progress）の作成と削除、項目の読み書き |
| IAM | ロールの作成と削除、ポリシーの付け外し、MicroVM への実行ロールの受け渡し |
| S3 | バケットの作成と削除、コードの zip の置き場 |
| CloudWatch Logs | ロググループの作成・保持日数の設定・削除 |
| EventBridge Scheduler | reaper を定期起動するスケジュールの作成と削除 |
| Lambda MicroVMs | イメージの作成と削除、MicroVM の起動・中断・再開・終了・一覧 |
| STS | 認証が通っているかの確認（呼び出し元の確認） |
| Account Management | opt-in のリージョンの有効化の状態の読み取り（`account:GetRegionOptStatus`）。片付けの残存確認のたびと、opt-in のリージョンでの立ち上げで使う。この権限が無いと、残存確認は opt-in のリージョンを有効かどうか判定できず、権限の名前を出して失敗（終了コード 1）で終わる |

## 対応リージョン

Lambda MicroVMs が使えるリージョンだけで動きます。下の一覧は 2026-12-07 に AWS の公開の告知で確かめたものです。一覧の正本は立ち上げと片付けのスクリプトの中にあり（`scripts/lab_common.py` の対応リージョンの一覧）、立ち上げの前提の検査と、片付けの残存確認がこの一覧を読みます。片付けの残存確認は、一覧のリージョンのうち、アカウントで有効にしていない opt-in のリージョン（下の表の「有効化」が「要る」のもの）を除くすべてで、MicroVM とイメージが残っていないかを見ます。

| リージョン | 名前 | 有効化 |
| --- | --- | --- |
| `us-east-1` | US East (N. Virginia) | 不要 |
| `us-east-2` | US East (Ohio) | 不要 |
| `us-west-1` | US West (N. California) | 不要 |
| `us-west-2` | US West (Oregon) | 不要 |
| `ca-central-1` | Canada (Central) | 不要 |
| `sa-east-1` | South America (São Paulo) | 不要 |
| `eu-west-1` | Europe (Ireland) | 不要 |
| `eu-west-2` | Europe (London) | 不要 |
| `eu-west-3` | Europe (Paris) | 不要 |
| `eu-central-1` | Europe (Frankfurt) | 不要 |
| `eu-north-1` | Europe (Stockholm) | 不要 |
| `ap-northeast-1` | Asia Pacific (Tokyo) | 不要 |
| `ap-northeast-2` | Asia Pacific (Seoul) | 不要 |
| `ap-northeast-3` | Asia Pacific (Osaka) | 不要 |
| `ap-south-1` | Asia Pacific (Mumbai) | 不要 |
| `ap-southeast-1` | Asia Pacific (Singapore) | 不要 |
| `ap-southeast-2` | Asia Pacific (Sydney) | 不要 |
| `ap-east-1` | Asia Pacific (Hong Kong) | 要る |
| `ap-southeast-5` | Asia Pacific (Malaysia) | 要る |
| `ap-southeast-7` | Asia Pacific (Thailand) | 要る |
| `eu-south-2` | Europe (Spain) | 要る |

「有効化」が「要る」の 4 つ（Asia Pacific (Hong Kong)・Asia Pacific (Malaysia)・Asia Pacific (Thailand)・Europe (Spain)）は、アカウントで有効にしてから使うリージョン（opt-in）です。この 4 つは AWS の告知に基づいて一覧に載せたもので、この repo ではまだ立ち上げを確かめていません。立ち上げのスクリプトは、指定のリージョンがアカウントで有効になっていなければ、何も作らずに終了コード 2 で止まります。有効にしていないリージョンにはそもそも MicroVM もイメージも立てられないので、片付けのスクリプトは残存確認でそのリージョンを調べず、名前だけを別の行に出します。

確かめた告知:

- https://aws.amazon.com/about-aws/whats-new/2026/06/aws-lambda-microvms/
- https://aws.amazon.com/about-aws/whats-new/2026/08/lambda-microvms-5-additional-regions/
- https://aws.amazon.com/about-aws/whats-new/2026/10/lambda-microvms-4-additional-regions/
- https://aws.amazon.com/about-aws/whats-new/2026/11/aws-lambda-microvms-7-regions/

リージョンの名前とコードの対応と、opt-in のリージョンかどうかは https://docs.aws.amazon.com/global-infrastructure/latest/regions/aws-regions.html で引きました。使うリージョンは `verify/terraform.tfvars` の `region` の 1 か所で決めます。一覧に無いリージョンを書くと、立ち上げのスクリプトは何も作らずに終了コード 2 で止まります。

## state

Terraform の state は、`verify/` の下のローカルのファイルに残ります。backend（S3 などの共有の置き場）はありません。片付けのスクリプトは、この state と、立ち上げのスクリプトが同じ場所に残す手元の記録を読んで、何を消すかを決めます。

- 片付けが終わって残存確認が 0 件になるまで、`verify/` の下の state のファイルと手元の記録を消しません。先に消すと、立てたものを片付けのスクリプトで消せなくなります
- 1 つの環境を複数の人や複数のマシンで同時に使いません。state を共有する仕組みが無いので、2 か所から立ち上げや片付けを回すと state が食い違います

## ローカル試作

AWS を使わずに、受講者画面と講師画面を手元で動かせます。repo の直下で次を実行します。

```bash
python3 -m venv app/local/.venv
source app/local/.venv/bin/activate
pip install -r app/requirements.txt
python3 app/e2e/test_e2e.py
```

`app/e2e/test_e2e.py` は、試作の制御プレーンを子プロセスで立ち上げ、受講者の操作（課題を解く・失敗とヒントの記録・中断と再開・解答の公開）を WebSocket で再現します。終了コード 0 なら全部通っています。

画面を手で触るときは、試作の制御プレーンを立ち上げます。

```bash
CONTROL_PORT=8765 python3 app/local/control_server.py
```

- 受講者画面: http://127.0.0.1:8765/student/
- 講師画面: http://127.0.0.1:8765/instructor/

止めるときは Ctrl+C を押します。

## 立ち上げ

repo の直下で、次の 3 つを実行します。

```bash
cp verify/terraform.tfvars.example verify/terraform.tfvars
export AWS_PROFILE=<自分の profile>
python3 scripts/bootstrap.py
```

1 行目でコピーした `verify/terraform.tfvars` の `region` を、対応リージョンの一覧から選んで直してから 3 行目を実行します。スクリプトは課金の対象を作る前に確認を求め、`yes` と入力すると最後まで進みます。終わると、標準出力に API のエンドポイントと最初の講師コードが 1 回だけ出ます。

要るものの確かめ方、ラボの払い出しと動作の確かめ方、研修ごとの運用は `verify/runbook.md` の「前提」「立ち上げ」「確認」「継続運用」の章にあります。途中で止まったときは、同じコマンドをもう一度実行すると済んだ段を飛ばして続きから進みます。止まった理由の読み方は `verify/runbook.md` の「止まったとき」の章にあります。

スクリプトの終了コードは、0 が成功、1 が途中で止まった（または確認で断った・残存がある）、2 が前提の検査に落ちた（何も作っていない）です。

## 片付け

```bash
python3 scripts/teardown.py
```

全ラボの削除・最初の講師コードの行の削除・イメージとそのビルドのログの削除・バケットを空にする・`terraform destroy`・残存確認を順に進めます。最後の残存確認は、対応リージョンのうち有効にしていない opt-in のリージョンを除くすべてで MicroVM とイメージを、制御プレーンのリージョンで Lambda・API・表・スケジュール・ロググループを、global で S3 のバケットと IAM のロールを数えます。有効にしていない opt-in のリージョンにはそもそも何も立てられないので調べず、その名前を数え上げとは別の行に出します。1 件でも残っていれば、標準出力に `leftover` の行を出して終了コード 1 で終わります。opt-in のリージョンが有効かどうかを判定できなかったとき（権限が無いときなど）も、そのリージョンの名前と理由を出して終了コード 1 で終わります。0 件なら `leftovers=0` を出して終了コード 0 で終わります。

片付けずに残存確認だけをやり直すときは、次を実行します。

```bash
python3 scripts/teardown.py --check-only
```

残ったものの手での消し方は、`verify/runbook.md` の「片付け」の章の「残存確認」の小節にあります。

## 設計の理由

WebSocket で MicroVM に直結する理由、配布コードと authorizer の組み方、MicroVM の初期化の仕方、削除の順番などの判断は `docs/design.md` にまとめています。手を入れる前に、壊してはいけない前提を確かめてください。

## 取り込みの方針

issue と pull request は受け付けます。この repo の正本は別の場所にあり、取り込んだ変更はそちらで入れ直してから、次の版のタグでこの repo に反映します。そのため、pull request はそのまま merge せず、内容を取り込んだうえで閉じることがあります。

脆弱性は公開の issue に書かず、`SECURITY.md` の方法で知らせてください。
