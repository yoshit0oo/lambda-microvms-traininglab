# 脆弱性の報告

この repo のコードや Terraform に脆弱性を見つけたら、公開の issue や pull request には書かず、GitHub の非公開の報告機能で知らせてください。

1. この repo の GitHub のページで **Security** のタブを開く
2. **Report a vulnerability** を押す
3. 何が起きるか、再現の手順、影響が及ぶ範囲を書いて送る

報告の中身は、報告した人と repo の管理者にだけ見えます。直すまでの間、報告の中身を公開の場に書かないようお願いします。

## 受け付ける範囲

- この repo のコード（`app/`・`src/`・`scripts/`）
- この repo の Terraform（`verify/main.tf`）と、講師向けの手順書（`verify/runbook.md`）に書いた手順

## 範囲の外

- AWS のサービスそのもの（Lambda MicroVMs・API Gateway など）の脆弱性。AWS の窓口に知らせてください: https://aws.amazon.com/security/vulnerability-reporting/
- この repo が使っているライブラリ（Flask・pandas など）の脆弱性。それぞれの配布元に知らせてください
- 利用者が自分のアカウントで変えた設定に起因するもの

## 報告に入れないもの

account id・ARN・配布コード・トークン・アクセスキーなど、自分の環境を特定できる値や認証に使える値は、報告に入れないか、`<ACCOUNT_ID>` のような書き方に置き換えてから送ってください。
