# 研修用ラボの手順書（立ち上げ → 確認 → 片付け）

講師が自分の AWS アカウントに研修用ラボの一式を立ち上げ、動きを確かめ、研修に使い、最後に片付けるまでの手順です。上から順に読んで、コードブロックを端末に貼って進めます。手順はこの repo の中のファイルとコマンドだけで完結します。

流れは次の 1 本です。

1. **前提**: 要るものをそろえ、`verify/terraform.tfvars` を作る
2. **変数**: 以後の手順が使う変数を決める
3. **立ち上げ**: `scripts/bootstrap.py` を 1 回実行する
4. **確認**: ラボを払い出し、受講者の操作と制御プレーンの動きを確かめる
5. **継続運用**: 研修ごとのラボの払い出しと削除、講師コードの追加と失効
6. **片付け**: `scripts/teardown.py` を実行し、課金の対象が残っていないことを確かめる

立ち上げや片付けが途中で止まったときは「止まったとき」の章を、ログや画面の写しを人に見せるときは「ログを人に見せる前に」の章を読みます。

## 前提

### 要るもの

| もの | 版 | 確かめ方 | 使うところ |
| --- | --- | --- | --- |
| AWS CLI | 2.35.10 以上 | `aws --version` | `lambda-microvms` の副コマンドが 2.35.10 で入った |
| Terraform | 1.11 以上 | `terraform -version` | 立ち上げと片付けのスクリプトが中で呼ぶ |
| Python | 3.11 以上 | `python3 --version` | スクリプトの実行と、応答の JSON から必要な項目だけを取り出す |
| git | 問わない | `git --version` | この repo を手元に置く |
| curl | 問わない | `curl --version` | 講師向け API を叩く確認 |
| ブラウザ | 問わない | — | 講師画面と受講者画面を開く |

シェルは bash を前提に書いています。Windows では Git Bash を使います。`python3` という名前のコマンドが無い環境では、`python` に読み替えます。

### AWS の認証

AWS の認証は、利用者が自分で設定した profile を `AWS_PROFILE` で渡します。この手順書は profile の値を書きません。スクリプトにも profile の引数はありません。

```bash
export AWS_PROFILE=<自分の profile 名>
aws sts get-caller-identity
```

`aws sts get-caller-identity` が成功すれば認証は通っています。この出力には account id と ARN が入るので、人に見せません。IAM のロールを作る権限（`iam:CreateRole` など）が要ります。

### verify/terraform.tfvars を作る

```bash
cp verify/terraform.tfvars.example verify/terraform.tfvars
```

コピーした `verify/terraform.tfvars` の `region` を、自分が使うリージョンに直します。ほかの値は既定のままでかまいません。このファイルは git の対象外です。

### 対応リージョン

Lambda MicroVMs が使えるリージョンだけで動きます。一覧の正本はスクリプトの中（`scripts/lab_common.py` の対応リージョンの一覧）にあり、README にも同じ一覧を載せています。一例は `ap-northeast-1` です。

- `verify/terraform.tfvars` の `region` が一覧に無いと、スクリプトは終了コード 2 で止まります
- リージョンの正本は `verify/terraform.tfvars` の 1 か所です。環境変数 `AWS_REGION` か `AWS_DEFAULT_REGION` を設定していて、その値が tfvars と違うと、スクリプトは終了コード 2 で止まります。環境変数を tfvars にそろえるか、外します

### 課金の注意

- MicroVM は動いている間（`RUNNING`）の秒課金で、受講者の人数に比例して積み上がります。確かめるときは同時に動かすラボを 1〜2 台に絞ります
- 片付けを忘れると、次のものの課金が続きます: 動いている MicroVM、MicroVM のイメージ（スナップショットの保管料）、S3 のバケット、CloudWatch Logs のロググループ
- 確認の手順が期待どおりに進まなかったら、そこで止めて片付けの章へ進みます。課金の対象を残したまま調べ続けません
- 単価は AWS の料金ページで確かめます

### 端末と画面

- 自分だけが使う端末で回します。講師コードは `curl` の引数に載るので、同じマシンのほかのユーザーからはプロセスの一覧で見えることがあります
- 立ち上げの最後に、最初の講師コードが 1 回だけ端末に出ます。画面の共有と録画を止めてから立ち上げます

## 変数

repo の直下で開いた端末で、次のブロックを実行します。新しい端末を開いたときも、同じブロックを実行し直します。

```bash
# リージョンは verify/terraform.tfvars の region から読む（正本は 1 か所）
REGION=$(sed -n 's/^[[:space:]]*region[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' verify/terraform.tfvars)
echo "REGION=$REGION"

# 確認の出力を残す置き場所。repo の外に置き、自分だけが読める権限にする
LOG_DIR="$HOME/traininglab-logs/$(date +%Y%m%d)"
mkdir -p "$LOG_DIR" && chmod 700 "$LOG_DIR"
```

`REGION=` の後ろに、tfvars に書いたリージョンが出れば次へ進みます。空なら tfvars の `region` の行を見直します。

立ち上げが終わった後は、次のブロックで名前を `terraform output` から読みます。これより後の手順は、この変数だけを使います。

```bash
API_ENDPOINT=$(terraform -chdir=verify output -raw api_endpoint)
LABS_TABLE=$(terraform -chdir=verify output -raw fleet_table_name)
CODES_TABLE=$(terraform -chdir=verify output -raw codes_table_name)
PROGRESS_TABLE=$(terraform -chdir=verify output -raw progress_table_name)
ORCHESTRATOR_FN=$(terraform -chdir=verify output -raw orchestrator_function_name)
REAPER_FN=$(terraform -chdir=verify output -raw reaper_function_name)
```

講師コードと受講者コードは、`read -rs` で変数に入れます。端末に表示せず、シェルの履歴にも残りません。値をコマンドの行に直接書いたり、`echo` で表示したりしません。

| 変数 | 中身 | 決まる所 |
| --- | --- | --- |
| `REGION` | リージョン | 上のブロック（tfvars） |
| `LOG_DIR` | 確認の出力の置き場所 | 上のブロック |
| `API_ENDPOINT` ほか 5 つ | API の URL・表の名前・関数の名前 | 立ち上げの後のブロック（`terraform output`） |
| `INSTRUCTOR_CODE` | 講師コード（`inst-` と 16 進 6 桁） | 立ち上げの章 |
| `TRAINEE_CODE` | 受講者コード（`lab-` と 16 進 6 桁） | 確認の章 |
| `LAB_ID` | 確かめに使うラボの id | 確認の章 |

## 立ち上げ

```bash
python3 scripts/bootstrap.py
```

課金の対象を作る前に確認を求められるので、`yes` と入力します。そのあと 7 つの段を順に進みます。イメージのビルドを待つ段が最も長く、数分かかります。

**見えたら次へ**: 標準エラーに `step 1/7: first apply` から `step 7/7: show` までが順に出て、最後に標準出力へ次の 2 行が出ること。終了コードは 0 です。

```text
api_endpoint=<API_ENDPOINT>
instructor_code=<最初の講師コード>
```

`instructor_code=` の値（`inst-` と 16 進 6 桁）が最初の講師コードです。表示はこの 1 回だけで、もう一度実行しても出ません。その場で次のコマンドを実行し、表示された値を入力して変数に入れます。

```bash
read -rs -p "最初の講師コード: " INSTRUCTOR_CODE
```

続けて「変数」の章の、立ち上げの後のブロックを実行します。

**期待どおりでなかったら**: 標準エラーの `stopped at step N/7: <段>` の行と、その後の案内を読みます。読み方は「止まったとき」の章にあります。同じコマンドをもう一度実行すれば、済んだ段を飛ばして続きから進みます。直せないときは片付けの章へ進み、作ったものを消します。

## 確認

ラボを払い出して、受講者が使う流れと、制御プレーンの動きを確かめます。どの小節も、コマンドを実行し、**見えたら次へ** と見比べて進みます。**期待どおりでなかったら**、その小節で止めて片付けの章へ進みます（課金の対象を残さないため）。

### 講師コードでログインし、ラボを払い出す

1. ブラウザで講師画面を開きます。URL は `echo "$API_ENDPOINT/"` で出ます
2. コードの入力欄に最初の講師コードを入れて「ログイン」を押します
3. 「払い出し」で人数に 1 を入れ、表示名（受講者の名前など。任意）を入れて「払い出す」を押します
4. 結果の表に、ラボの id・表示名・受講者コード・状態が 1 行出ます。受講者コード（`lab-` と 16 進 6 桁）はこの画面でしか見えないので、受講者に渡す分をここで控えます

受講者コードと、確かめに使うラボの id を変数に入れます。

```bash
read -rs -p "受講者コード: " TRAINEE_CODE
curl -s -H "X-Lab-Code: $INSTRUCTOR_CODE" "$API_ENDPOINT/labs" \
  | python3 -c 'import json, sys; [print(l["labId"], l["state"], l.get("assignee")) for l in json.load(sys.stdin)["labs"]]'
read -r -p "確かめに使うラボの labId: " LAB_ID
```

講師の `GET /labs` の応答は受講者コードを含むので、そのまま表示したりファイルに書いたりせず、`labId`・`state`・表示名だけを取り出しています。

**見えたら次へ**: 講師画面の結果の表に 1 行出ること。`curl` の行で、払い出したラボが `<LAB_ID> RUNNING <表示名>` の形で 1 行出ること。

**期待どおりでなかったら**: 払い出しの応答が 5xx だった、状態が `RUNNING` にならない、などのときは、ここで止めて片付けの章へ進みます。払い出しが失敗したラボの MicroVM は残らない作りですが、片付けの残存確認で確かめます。

### コード無しで 401・無効なコードで 403

講師向け API が、コードの無い呼び出しと無効なコードの呼び出しを拒むこと、受講者コードでは自分のラボ 1 件だけが見えることを確かめます。

```bash
curl -s -o /dev/null -w "no code: HTTP %{http_code}\n" "$API_ENDPOINT/labs" | tee -a "$LOG_DIR/auth.log"
curl -s -o /dev/null -w "invalid code: HTTP %{http_code}\n" \
  -H "X-Lab-Code: not-a-valid-code" "$API_ENDPOINT/labs" | tee -a "$LOG_DIR/auth.log"
curl -s -H "X-Lab-Code: $TRAINEE_CODE" "$API_ENDPOINT/labs" \
  | python3 -c 'import json, sys; d = json.load(sys.stdin); print(d["role"], len(d["labs"]), [l["labId"] for l in d["labs"]])' \
  | tee -a "$LOG_DIR/auth.log"
```

**見えたら次へ**: 1 行目が `no code: HTTP 401`、2 行目が `invalid code: HTTP 403`、3 行目が `trainee 1 ['<LAB_ID>']` の形（受講者には自分のラボ 1 件だけが見える）。

401 と 403 は次のように分かれます。

| 送ったもの | HTTP | authorizer |
| --- | --- | --- |
| `X-Lab-Code` ヘッダが無い | 401 | 呼ばれない（API Gateway が identity source の不足で拒む） |
| ヘッダは有るが、codes 表に行が無い（失効済みを含む） | 403 | 呼ばれて拒む |

**期待どおりでなかったら**: 401 や 403 のはずの所で 200 が返ったら、受け口に穴が空いています。ほかの確認へ進まず、ここで止めて片付けの章へ進みます。

### 受講者のラボを開き、WebSocket で直結する

1. 別のブラウザのプライベートウィンドウで、講師画面と同じ URL を開きます
2. 受講者コードを入れて「ログイン」を押します。受講者画面に切り替わり、自分のラボが 1 件だけ出ます
3. 「自分のラボを開く」を押します。状態の表示が `RUNNING` になり、課題の一覧と実行の欄が開きます
4. 実行の欄に `print(pd.__version__)` を入れて「実行」を押します

ブラウザは、短命のトークンを WebSocket の subprotocol `lambda-microvms.authentication.<TOKEN>` に載せて、MicroVM の `wss://<MicroVM のホスト>/ws/exec` に直接つなぎます。開発者ツールのネットワークの欄でこの接続が見えます。トークンの値は写したり貼ったりしません。

**見えたら次へ**: 出力の欄に pandas の版（`2.2.3`）が出ること。課題の一覧で Q1 が開いていて、Q2 以降は鍵の付いた表示になっていること。

**期待どおりでなかったら**: 状態が `RUNNING` にならない、出力が返らない、などのときは、ここで止めて片付けの章へ進みます。

### 課題を解いて採点が通る

報告を制御プレーンのログで探すときの時刻の起点を、採点の前に取っておきます。

```bash
START_MS=$(( $(date +%s) * 1000 ))
```

受講者画面で Q1 を選び、次を実行して「採点する」を押します。

```python
orders = pd.read_csv(f"{DATA_DIR}/orders.csv")
row_count = len(orders)
missing_quantity = int(orders["quantity"].isna().sum())
print(row_count, missing_quantity)
```

続けて Q2 を選び、次を実行して「採点する」を押します。最後の行の出力（行数と列数）を控えておきます。中断と再開の後に同じ値が出るかを見るためです。

```python
orders_clean = orders.drop_duplicates()
orders_clean = orders_clean.dropna(subset=["quantity"])
orders_clean["quantity"] = orders_clean["quantity"].astype(int)
orders_clean["order_date"] = pd.to_datetime(orders_clean["order_date"], format="mixed", dayfirst=True)
print(orders_clean.shape)
```

**見えたら次へ**: Q1 と Q2 のそれぞれで、合格の表示（`[Q1] PASS` の形）が出て、課題の一覧のその問題に合格の印が付くこと。合格した問題には「解答を見る」が出ます。

**期待どおりでなかったら**: 採点の結果が出ない、`FAIL` が続く、などのときは、画面の文言を控えたうえで、ここで止めて片付けの章へ進みます。

### 中断と再開の後に変数が残る

1. 受講者画面の「Suspend」を押します
2. 状態の表示が `SUSPENDING` を経て `SUSPENDED` になるのを待ちます。中断している間は WebSocket が切れます
3. 「Resume」を押します。状態が `RUNNING` に戻り、新しいトークンでつなぎ直します
4. 実行の欄で次を実行します

```python
print(orders_clean.shape)
print(orders_clean.dtypes)
```

MicroVM は中断のときにメモリをまるごとスナップショットに残し、再開でそのまま戻します。前に作った `orders_clean` が残っていれば、メモリの中身が戻ったことになります。

**見えたら次へ**: Q1 と Q2 の合格の印が残っていること。`orders_clean.shape` が、課題の小節で控えた値と同じであること。

**期待どおりでなかったら**: `NameError` が出る、合格の印が消えている、などのときは、メモリが戻っていません。ここで止めて片付けの章へ進みます。

なお、15 分のあいだ操作が無いと MicroVM は自動で中断し、次の操作で自動で再開します。

### 講師一覧にラボと進捗のバーが出る

講師画面に戻り、「再取得」を押します（5 秒ごとにも取り直します）。ラボの一覧に、受講者のラボの状態と進捗のバーが出ます。進捗は MicroVM からの採点の報告として progress 表に残り、講師一覧の応答に載って進捗のバーになります。

同じ値は、講師の `GET /labs` の応答から読めます。

```bash
curl -s -H "X-Lab-Code: $INSTRUCTOR_CODE" "$API_ENDPOINT/labs" \
  | python3 -c '
import json, sys
d = json.load(sys.stdin)
print("progressUnavailable:", d.get("progressUnavailable", False))
for l in d["labs"]:
    print(l["labId"], l["state"], l.get("progress"))
' | tee -a "$LOG_DIR/roster.log"
```

**見えたら次へ**: `progressUnavailable: False`。受講者のラボの行が `<LAB_ID> RUNNING {'passed': 2, 'total': 5, 'attempted': 2, 'attempts': 2}` の形（Q1 と Q2 を 1 回ずつで合格した場合）。講師画面の進捗のバーが 5 問中 2 問を指していること。

**期待どおりでなかったら**: `progress` が `None` の行や `progressUnavailable: True` は「進捗ゼロ」ではなく「進捗が読めなかった」です。orchestrator が progress 表を読めていません。ここで止めて片付けの章へ進みます。

### reaper の掃除を確かめる

reaper は一定の間隔（既定は 5 分ごと。tfvars の `reaper_schedule` で変えられる）で動き、ラボの台帳（labs 表）と MicroVM の実際の状態を突き合わせて、ずれた `state` を実際の状態に直します。ここでは、研修に使っていないラボの台帳の `state` を 1 行だけわざと実際と食い違わせ、reaper を手で呼んで元に戻ることを確かめます。受講者が使っているラボでは行いません。

まず、対象のラボを中断し、台帳の値を控えます。上の小節まで使ったラボを、受講者がもう使っていないことを確かめてから使います。

```bash
curl -s -X POST -H "X-Lab-Code: $INSTRUCTOR_CODE" "$API_ENDPOINT/labs/$LAB_ID/suspend" | tee -a "$LOG_DIR/reaper.log"

# 台帳の state と ttl を控える（受講者コードの列は読まない）
read -r ORIG_STATE LAB_TTL < <(aws dynamodb get-item --table-name "$LABS_TABLE" \
  --key "{\"labId\":{\"S\":\"$LAB_ID\"}}" \
  --projection-expression "#s, #t" \
  --expression-attribute-names '{"#s":"state","#t":"ttl"}' \
  --consistent-read --region "$REGION" \
  --query '[Item.state.S, Item.ttl.N]' --output text)
MICROVM_ID=$(aws dynamodb get-item --table-name "$LABS_TABLE" \
  --key "{\"labId\":{\"S\":\"$LAB_ID\"}}" \
  --projection-expression microvmId \
  --consistent-read --region "$REGION" \
  --query 'Item.microvmId.S' --output text)
ACTUAL_STATE=$(aws lambda-microvms get-microvm --microvm-identifier "$MICROVM_ID" \
  --region "$REGION" --query state --output text)
echo "ORIG_STATE=$ORIG_STATE ACTUAL_STATE=$ACTUAL_STATE ttl_left=$(( LAB_TTL - $(date +%s) ))" | tee -a "$LOG_DIR/reaper.log"
```

先へ進む条件は、`ORIG_STATE` と `ACTUAL_STATE` がどちらも `SUSPENDED`、`ttl_left` が 900（15 分）より大きいことです。`MICROVM_ID` が `None` なら、その行には実体が無く、reaper は行ごと消してしまいます。どれかが外れたら、この確認を行わずに片付けの章へ進みます。

次に、台帳の `state` だけを `RUNNING` に書き換えて、reaper を呼びます。条件式 `attribute_exists(labId)` は、存在しない `labId` に行を新しく作らないためのものです。`microvmId` の無い行ができると、reaper が毎回の周期で落ちて、ほかのラボの掃除まで止まります。

```bash
aws dynamodb update-item --table-name "$LABS_TABLE" \
  --key "{\"labId\":{\"S\":\"$LAB_ID\"}}" \
  --condition-expression "attribute_exists(labId)" \
  --update-expression "SET #s = :s" \
  --expression-attribute-names '{"#s":"state"}' \
  --expression-attribute-values '{":s":{"S":"RUNNING"}}' \
  --region "$REGION"

aws lambda invoke --function-name "$REAPER_FN" --region "$REGION" "$LOG_DIR/reaper.json"
python3 -c 'import json, sys; d = json.load(open(sys.argv[1])); print("reconciledLabs", d.get("reconciledLabs"), "teardownLabs", d.get("teardownLabs"), "failedLabs", d.get("failedLabs"))' \
  "$LOG_DIR/reaper.json" | tee -a "$LOG_DIR/reaper.log"

# 台帳の state をもう一度読む
aws dynamodb get-item --table-name "$LABS_TABLE" \
  --key "{\"labId\":{\"S\":\"$LAB_ID\"}}" \
  --projection-expression "#s" \
  --expression-attribute-names '{"#s":"state"}' \
  --consistent-read --region "$REGION" \
  --query 'Item.state.S' --output text | tee -a "$LOG_DIR/reaper.log"
```

**見えたら次へ**: 最後の行が `ORIG_STATE` と同じ `SUSPENDED` であること（これが主の判定です）。reaper の応答は、`teardownLabs.expired`（期限切れで掃除した台数）と `teardownLabs.orphaned`（実体が無くて掃除した台数）と `teardownLabs.malformed`（台帳の壊れた行を掃除した台数）がどれも 0（`{'expired': 0, 'orphaned': 0, 'malformed': 0}` の形）、`failedLabs` が `[]` であること。`reconciledLabs` は全ラボで直した件数の合計で、参考に見ます。定期の reaper が手で呼ぶより先に直していれば 0 になり、それでも成功です。

**期待どおりでなかったら**: 最後の行が `RUNNING` のままなら、次のコマンドで台帳を元の値に書き戻してから、片付けの章へ進みます。最後の行が `None` なら、reaper がその行を実体の無いラボか期限切れのラボとみなして消しています。失敗として扱い、片付けの章へ進みます。

```bash
aws dynamodb update-item --table-name "$LABS_TABLE" \
  --key "{\"labId\":{\"S\":\"$LAB_ID\"}}" \
  --condition-expression "attribute_exists(labId)" \
  --update-expression "SET #s = :s" \
  --expression-attribute-names '{"#s":"state"}' \
  --expression-attribute-values "{\":s\":{\"S\":\"$ORIG_STATE\"}}" \
  --region "$REGION"
```

### 報告が制御プレーンのログと progress 表に残る

採点の報告が、MicroVM から制御プレーンに届いて記録されたことを確かめます。

```bash
aws logs filter-log-events \
  --log-group-name "/aws/lambda/$ORCHESTRATOR_FN" \
  --start-time "$START_MS" \
  --filter-pattern "{ \$.action = \"report_progress\" && \$.labId = \"$LAB_ID\" }" \
  --region "$REGION" \
  --query 'events[].message' --output text | tee -a "$LOG_DIR/progress.log"

aws dynamodb get-item --table-name "$PROGRESS_TABLE" \
  --key "{\"labId\":{\"S\":\"$LAB_ID\"},\"taskId\":{\"S\":\"Q1\"}}" \
  --consistent-read --region "$REGION" | tee -a "$LOG_DIR/progress.log"
```

**見えたら次へ**: ログの検索で 1 件以上の JSON が返り、その `outcome` が `ok`、`labId` が `LAB_ID` と同じであること。progress 表の検索で `Item` が返り、`attempts` が 1 以上、`passed` が `true`、`lastAttemptAt` が時刻であること。ログが 0 件なら、取り込みの遅れがあるので 15 秒おいて最大 3 回まで同じコマンドを実行し直します。

**期待どおりでなかったら**: 3 回とも 0 件、`outcome` が `failed`、progress 表に行が無い、のどれかなら、報告が届いていません。ここで止めて片付けの章へ進みます。

### 正しくない呼び出しが拒まれる

採点の報告の受け口と、講師だけの操作が、資格の合わない呼び出しを拒むことを確かめます。報告の受け口は 1 秒 5 回に絞られているので、連打しません。

```bash
# コード無しで報告 → 401
curl -s -o /dev/null -w "no code: HTTP %{http_code}\n" \
  -X POST "$API_ENDPOINT/labs/$LAB_ID/progress" \
  -H "Content-Type: application/json" \
  -d '{"taskId":"Q1","attempts":1,"passed":true,"hintsUsed":false}' | tee -a "$LOG_DIR/reject.log"

# 講師コードで報告 → 403（報告は MicroVM のコードだけが送れる）
curl -s -w "\nHTTP %{http_code}\n" \
  -X POST "$API_ENDPOINT/labs/$LAB_ID/progress" \
  -H "X-Lab-Code: $INSTRUCTOR_CODE" -H "Content-Type: application/json" \
  -d '{"taskId":"Q1","attempts":1,"passed":true,"hintsUsed":false}' | tee -a "$LOG_DIR/reject.log"

# 受講者コードで払い出し → 403（払い出しは講師だけ）
curl -s -w "\nHTTP %{http_code}\n" \
  -X POST "$API_ENDPOINT/labs" \
  -H "X-Lab-Code: $TRAINEE_CODE" -H "Content-Type: application/json" \
  -d '{"count":1}' | tee -a "$LOG_DIR/reject.log"
```

**見えたら次へ**: 1 本目が `HTTP 401`。2 本目が `HTTP 403` で `error` が `kernel credential required`。3 本目が `HTTP 403` で `error` が `instructor role required`。

**期待どおりでなかったら**: どれかが 200 か 201 を返したら、受け口に穴が空いています。払い出しが通ってしまった場合も含めて、ここで止めて片付けの章へ進みます。

ここまで通れば、確認は終わりです。研修に使うなら継続運用の章へ、使わないなら片付けの章へ進みます。

## 継続運用

1 つの基盤で研修を何回か回すときの手順です。立ち上げと片付けは 1 回ずつで、研修ごとにラボを払い出して消します。

### 研修が終わったラボを消す

講師画面のラボの一覧で、各ラボの「削除」を押します。同じことを `curl` でもできます。

```bash
curl -s -o /dev/null -w "DELETE HTTP %{http_code}\n" \
  -X DELETE -H "X-Lab-Code: $INSTRUCTOR_CODE" "$API_ENDPOINT/labs/$LAB_ID"
```

ラボを消すと、MicroVM が終わり、そのラボの受講者コードと MicroVM のコードの行（codes 表）、進捗の行（progress 表）、台帳の行（labs 表）がまとめて消えます。受講者コードはこの時点で使えなくなります。

```bash
curl -s -o /dev/null -w "trainee after delete: HTTP %{http_code}\n" \
  -H "X-Lab-Code: $TRAINEE_CODE" "$API_ENDPOINT/labs"
unset TRAINEE_CODE
```

**見えたら次へ**: `DELETE HTTP 204`、続けて `trainee after delete: HTTP 403`。

5xx が返ったら、同じ DELETE をもう一度送ります。消し方は何度送っても同じ結果になる作りで、途中まで消えた分の続きを消します。

消し忘れたラボも、払い出しから 8 時間（動いていた時間と中断していた時間の合計）を過ぎると、reaper が消します。

### 次の研修のラボを払い出す

確認の章の「講師コードでログインし、ラボを払い出す」と同じ手順で、人数を受講者の数にして払い出します。受講者コード（`lab-` と 16 進 6 桁）は払い出しのたびに新しく作られ、結果の表にだけ出ます。課金は動いているラボの台数に比例するので、研修の直前に払い出し、終わったらすぐ消します。

### 講師コードを足す

講師が増えたときは、新しい講師コード（`inst-` と 16 進 6 桁）を作って codes 表に足します。コードの表示は、作った直後の 1 回だけにします。画面の共有と録画を止めてから実行し、新しい講師に渡す分をその場で控えます。

```bash
# 新しいコードを 1 回だけ表示する
python3 -c "import secrets; print('inst-' + secrets.token_hex(3))"
read -rs -p "上に出た講師コード: " NEW_INSTRUCTOR_CODE

aws dynamodb put-item --table-name "$CODES_TABLE" \
  --item "{\"code\":{\"S\":\"$NEW_INSTRUCTOR_CODE\"},\"role\":{\"S\":\"instructor\"}}" \
  --condition-expression "attribute_not_exists(code)" \
  --region "$REGION"

curl -s -o /dev/null -w "new instructor: HTTP %{http_code}\n" \
  -H "X-Lab-Code: $NEW_INSTRUCTOR_CODE" "$API_ENDPOINT/labs"
unset NEW_INSTRUCTOR_CODE
```

**見えたら次へ**: `put-item` が何も出さずに終わり、`new instructor: HTTP 200` が出ること。

`ConditionalCheckFailedException` で止まったら、同じコードがすでにあります。最初の 2 行からやり直して、別のコードを作ります。条件式は、既存の行を上書きしないためのものです。

### 講師コードを失効させる

講師が抜けたときは、その講師コードの行を codes 表から消します。認可は毎回の呼び出しで codes 表を引くので、消した直後から使えなくなります。

```bash
read -rs -p "失効させる講師コード: " OLD_INSTRUCTOR_CODE

aws dynamodb delete-item --table-name "$CODES_TABLE" \
  --key "{\"code\":{\"S\":\"$OLD_INSTRUCTOR_CODE\"}}" \
  --condition-expression "#r = :r" \
  --expression-attribute-names '{"#r":"role"}' \
  --expression-attribute-values '{":r":{"S":"instructor"}}' \
  --region "$REGION"

curl -s -o /dev/null -w "revoked: HTTP %{http_code}\n" \
  -H "X-Lab-Code: $OLD_INSTRUCTOR_CODE" "$API_ENDPOINT/labs"
unset OLD_INSTRUCTOR_CODE
```

条件式で、消すのを講師の行（`role` が `instructor`）に限っています。受講者コードを渡しても消えません（受講者コードは、ラボの削除で消します）。

**見えたら次へ**: `revoked: HTTP 403`。

最初の講師コードを失効させた場合、片付けのスクリプトは記録にある最初の講師コードでラボを消そうとして止まります。そのときは、まだ使える講師コードを `--instructor-code` で渡します（片付けの章）。

### 最初の講師コードを控えそこねたとき

立ち上げをもう一度実行しても、最初の講師コードは表示されません。「講師コードを足す」の手順で新しい講師コードを作り、それを `INSTRUCTOR_CODE` に入れて使います。

```bash
read -rs -p "足した講師コード: " INSTRUCTOR_CODE
```

最初の講師コードは片付けのときに消えます。

### すべての研修が終わったら

残っているラボを消してから（消し忘れても片付けのスクリプトが消します）、片付けの章へ進みます。

## 片付け

```bash
python3 scripts/teardown.py
```

課金の対象を消す前に確認を求められるので、`yes` と入力します。スクリプトは、全ラボの削除、最初の講師コードの行の削除、イメージとそのビルドのロググループの削除、バケットを空にする、`terraform destroy`、残存確認の 6 つの段を順に進みます。片付けで消える DynamoDB の表は labs・codes・progress の 3 つです。

最初の講師コードを失効させていた場合や、立ち上げを回したのと別のマシンで片付ける場合は、使える講師コードを渡します。

```bash
python3 scripts/teardown.py --instructor-code "$INSTRUCTOR_CODE"
```

**見えたら次へ**: 標準エラーに `step 1/6: delete labs` から `step 6/6: check leftovers` までが順に出て、標準出力に `leftovers=0` が出ること。終了コードは 0 です。

**期待どおりでなかったら**: 途中で止まったら「止まったとき」の章を読み、同じコマンドをもう一度実行します。残存確認で課金の対象が残ったときは、次の小節で消します。

終わったら、端末の変数を消します。

```bash
unset INSTRUCTOR_CODE TRAINEE_CODE LAB_ID MICROVM_ID ORIG_STATE ACTUAL_STATE LAB_TTL
```

### 残存確認

片付けのスクリプトは、最後の段でこの環境の残り（制御プレーンのリージョンの 6 項目・global の 2 項目と、対応リージョンのそれぞれの MicroVM とイメージ）を数えます。残ったものがあると、標準出力に次の形の行が出て、終了コード 1 で終わります。名前や ARN は出しません。

```text
leftover	<リージョン>	<種類>	<件数>
```

残った種類ごとに、下の表のコマンドで名前を出して消します。まず、この環境の名前を、立ち上げのスクリプトの手元の記録から読みます。`R` には `leftover` の行の 2 列目のリージョンを入れます。

```bash
ENV_NAME=$(python3 -c 'import json; print(json.load(open("verify/.bootstrap-progress.json"))["environmentName"])')
echo "ENV_NAME=$ENV_NAME"
R=<leftover の行のリージョン>
```

手で消すコマンドの表:

| 種類 | 名前を出す | 消す |
| --- | --- | --- |
| `lambda` | `aws lambda list-functions --region "$REGION" --query "Functions[?starts_with(FunctionName, '$ENV_NAME-')].FunctionName" --output text` | `aws lambda delete-function --function-name <名前> --region "$REGION"` |
| `apigw` | `aws apigatewayv2 get-apis --region "$REGION" --query "Items[?starts_with(Name, '$ENV_NAME-')].[ApiId, Name]" --output text` | `aws apigatewayv2 delete-api --api-id <ApiId> --region "$REGION"` |
| `dynamodb` | `aws dynamodb list-tables --region "$REGION" --query "TableNames[?starts_with(@, '$ENV_NAME-')]" --output text` | `aws dynamodb delete-table --table-name <名前> --region "$REGION"` |
| `scheduler` | `aws scheduler list-schedules --region "$REGION" --query "Schedules[?starts_with(Name, '$ENV_NAME-')].[Name, GroupName]" --output text` | `aws scheduler delete-schedule --name <名前> --group-name <GroupName> --region "$REGION"` |
| `s3` | `aws s3api list-buckets --query "Buckets[?starts_with(Name, '$ENV_NAME-')].Name" --output text` | `aws s3 rb "s3://<名前>" --force` |
| `iam` | `aws iam list-roles --query "Roles[?starts_with(RoleName, '$ENV_NAME-')].RoleName" --output text` | `aws iam list-attached-role-policies --role-name <名前>` と `aws iam list-role-policies --role-name <名前>` で付いているポリシーを見て、`aws iam detach-role-policy` と `aws iam delete-role-policy` で外してから `aws iam delete-role --role-name <名前>` |
| `loggroup` | `aws logs describe-log-groups --log-group-name-prefix "/aws/lambda/$ENV_NAME-" --region "$REGION" --query "logGroups[].logGroupName" --output text` | `aws logs delete-log-group --log-group-name <名前> --region "$REGION"` |
| `loggroup-image` | `aws logs describe-log-groups --log-group-name-prefix "/aws/lambda-microvms/$ENV_NAME-" --region "$REGION" --query "logGroups[].logGroupName" --output text` と、接頭辞を `/aws/lambda/microvms/$ENV_NAME-` にした同じコマンド | `aws logs delete-log-group --log-group-name <名前> --region "$REGION"` |
| `microvm` | `aws lambda-microvms list-microvms --region "$R" --query "items[?state!='TERMINATED'].[microvmId, state, imageArn]" --output text`（`imageArn` の最後が `$ENV_NAME-lab-image` のものだけが対象） | `aws lambda-microvms terminate-microvm --microvm-identifier <microvmId> --region "$R"` |
| `image` | `aws lambda-microvms list-microvm-images --name-filter "$ENV_NAME-lab-image" --region "$R" --query "items[?state!='DELETED'].[imageArn, state]" --output text` | `aws lambda-microvms delete-microvm-image --image-identifier <imageArn> --region "$R"` |

イメージのビルドのロググループは Terraform の外で作られ、`terraform destroy` では消えません。名前の形が 2 通りあり得るので、片付けのスクリプトも残存確認も両方の接頭辞を見ています。`microvm` の一覧と `image` の一覧には account id を含む ARN が出るので、その出力を人に見せません。

消したら、片付けずに残存確認だけをやり直します。

```bash
python3 scripts/teardown.py --check-only
```

**見えたら次へ**: 標準出力に `leftovers=0` が出て、終了コード 0 で終わること。

**期待どおりでなかったら**: `leftover` の行がまだ出るなら、その種類を表のコマンドでもう一度消して、`--check-only` を実行し直します。`leftovers=0` が出るまで繰り返します。

## 止まったとき

立ち上げと片付けのスクリプトは、止まった段の名前を標準エラーに出して止まります。

```text
stopped at step N/7: <段の名前>
  <止まった理由>
  ログ: verify/.bootstrap-logs/<実行の時刻>-<段>.log（人に見せる前に python3 scripts/secret_scan.py verify/.bootstrap-logs を掛ける）
  同じコマンドをもう一度実行すれば、済んだ段を飛ばして続きから進む
```

読み方:

1. `stopped at` の行で、どの段で止まったかを見ます（立ち上げは 7 段、片付けは 6 段）
2. その下の行が、止まった理由と次にすることです
3. AWS CLI と Terraform の出力は端末に流れず、手元のログ（`verify/.bootstrap-logs/` の段ごとのファイル）に書かれています。理由を詳しく見るときはそのファイルを開きます。account id や ARN がそのまま入っているので、人に見せる前に「ログを人に見せる前に」の章の検査を掛けます
4. 原因を直したら、同じコマンドをもう一度実行します。済んだ段は進み具合の記録（`verify/.bootstrap-progress.json`）から分かるので、続きから進みます

終了コード:

| 終了コード | 意味 | 次にすること |
| --- | --- | --- |
| 0 | 成功（片付けは残存 0） | 次の章へ進む |
| 1 | 途中で止まった・残存がある・確認で `yes` 以外を入れた | 上の読み方で理由を見て、同じコマンドを実行し直す |
| 2 | 前提の検査に落ちた（ツール・版・認証・リージョン・ロック・片付けの途中の記録など） | 出た `precondition failed:` の行を直してから、実行し直す |

よくある止まり方:

| 出る文言 | 直し方 |
| --- | --- |
| リージョンが対応リージョンの一覧に無い | `verify/terraform.tfvars` の `region` を一覧のリージョンにする |
| 環境変数のリージョンが tfvars の region と違う | `AWS_REGION`・`AWS_DEFAULT_REGION` を tfvars にそろえるか、外す |
| 認証に失敗した | `AWS_PROFILE` を設定し、`aws sts get-caller-identity` が通ることを確かめる |
| `ロックが残っている: verify/.bootstrap-progress.lock` | 別の実行が動いていないことを確かめてから、`rm verify/.bootstrap-progress.lock` で消して実行し直す |
| 片付けの途中の記録がある（立ち上げのとき） | `python3 scripts/teardown.py` で片付けを最後まで終わらせてから、立ち上げ直す |
| 講師向け API が 401 か 403 を返した（片付けのとき） | 継続運用の章の「講師コードを足す」で講師コードを作り、`--instructor-code` で渡して実行し直す |

確認の章の途中で止めたときも、片付けの章へ進んで課金の対象を消します。

## ログを人に見せる前に

確認の出力（`LOG_DIR` に残したもの）、スクリプトの手元のログ（`verify/.bootstrap-logs/`）、端末の画面の写しを、質問やバグの報告に貼る前に、次の検査を掛けます。基準はこの 1 つです。検査が見つけた行は、配布コードがすでに失効していても、環境を片付けた後でも、置き換えてから見せます。

```bash
python3 scripts/secret_scan.py "$LOG_DIR"
python3 scripts/secret_scan.py verify/.bootstrap-logs
```

端末の画面を写すときは、写したい部分をいったん `LOG_DIR` の下のファイルに保存してから同じ検査を掛けます。

検査が見る種類は次の 11 個で、見つけた行の 1 列目にこの名前が出ます。

| 種類 | 見つけるもの |
| --- | --- |
| `account-id` | 12 桁の account id |
| `account-arn` | account id を含む ARN |
| `distribution-code` | 配布コード（受講者の `lab-` と講師の `inst-` に 16 進 6 桁） |
| `token` | 認証に使うトークン（ヘッダの値や、WebSocket の subprotocol に載った値） |
| `iam-unique-id` | IAM の unique ID とアクセスキー ID |
| `hex64` | 64 桁の 16 進（ハッシュや秘密の値の形） |
| `user-home-path` | ユーザー名を含むホームディレクトリのパス |
| `execute-api-host` | API のホスト名（`<api-id>.execute-api.<リージョン>.amazonaws.com` の形） |
| `resource-suffix` | 既定の名前の接頭辞の後ろに付くリソース名の接尾辞 |
| `real-value-email` | 渡した実値の一覧にあるメールアドレス |
| `real-value-profile` | 渡した実値の一覧にある profile 名 |

講師が上のコマンドを回すと、形で見つける上の 9 種が効きます。下の 2 種（`real-value-*`）は、実値の一覧を `--real-values` で渡したときだけ効きます。

**見えたら次へ**: 標準エラーに `findings: 0` が出て、終了コード 0 で終わること。

**期待どおりでなかったら**: 標準出力に `<種類>	<ファイル>	<行番号>` の行が出ます（値そのものは出しません）。そのファイルのその行を `<ACCOUNT_ID>`・`<ARN>`・`<CODE>`・`<TOKEN>` のような山括弧の書き方に置き換えてから、同じ検査をもう一度掛け、`findings: 0` になってから見せます。画面のスクリーンショットは機械で検査できないので、配布コードや account id が写っていないことを目で確かめます。
