# デプロイガイド

AgentCore LINE Chatbot のビルド、デプロイ、更新の手順をまとめている。

## 前提条件

- Node.js / npm がインストールされていること
- AWS CLI v2 がインストールされていること
- uv がインストールされていること（エージェントと Lambda の依存を arm64 Linux 向けにまとめるのに使う。Docker は不要）
- `.env.local` に環境変数が設定されていること

## 1. AWS SSO ログイン

```bash
aws sso login --profile sandbox
```

ログインできているか確認する。

```bash
aws sts get-caller-identity --profile sandbox
```

## 2. 環境変数の読み込み

CDK でデプロイするとき、`.env.local` の値を環境変数としてスタックに渡す必要がある。

```bash
set -a && source .env.local && set +a
```

## 3. デプロイ

Lambda、API Gateway、AgentCore Runtime のすべてを更新する。エージェントはコンテナではなくコードの zip で載せているので、イメージのビルドを待たずに済む。

```bash
npx cdk deploy --profile sandbox
```

デプロイのあとは必ず本番検査を通す。

```bash
AWS_PROFILE=sandbox scripts/verify-prod.sh
```

## 4. 起動中のセッションの強制更新

### なぜ必要か

CDK でデプロイして AgentCore Runtime を更新しても、**すでに起動しているセッションは古いコードや環境変数のまま動き続ける**。新しい設定が反映されるのは、新しく起動するセッションだけである。

AgentCore Runtime はセッション ID ごとにコンテナをルーティングするため、同じセッション ID で呼び出し続けると古い実行環境がそのまま使われる。

- デフォルトのアイドルタイムアウト: 900 秒（15 分）
- デフォルトの最大ライフタイム: 28800 秒（8 時間）

### 対処法: セッションを停止する

`stop-runtime-session` コマンドで既存のセッションを停止しておくと、次に呼び出したときに新しい実行環境が起動し、最新のコードと環境変数が反映される。

```bash
aws bedrock-agentcore stop-runtime-session \
  --runtime-session-id "セッションID" \
  --agent-runtime-arn "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/agentcore_line_chatbot_zip-XXXXXXXXXX" \
  --qualifier DEFAULT \
  --region us-east-1 \
  --profile sandbox
```

#### セッション ID の確認方法

このアプリでは、1 対 1 チャットなら LINE の `user_id`、グループチャットなら `group_id` をセッション ID として使っている。該当箇所は `lambda/webhook.py` の `session_id = reply_to` である。

CloudWatch Logs の Lambda ログから確認できる。

```bash
# Lambda のログから直近のセッションIDを確認
aws logs filter-log-events \
  --log-group-name "/aws/lambda/AgentcoreLineChatbotStack-WebhookFunction*" \
  --filter-pattern "reply_to=" \
  --start-time $(date -v-1H +%s000) \
  --region us-east-1 \
  --profile sandbox \
  --query 'events[].message' \
  --output text
```

#### 注意事項

- セッションを停止すると、**会話履歴（エージェント内のメモリ）もリセットされる**
- アイドル状態が最大 15 分続けば実行環境は自動で終了するため、急がなければそのまま待ってもよい

## 5. デプロイの確認

### Webhook URL の確認

デプロイが完了すると、Webhook URL がコンソールに出力される。LINE Developers コンソールの Webhook URL と一致しているか確認する。

```
AgentcoreLineChatbotStack.WebhookUrl = https://xxxxxxxxxx.execute-api.us-east-1.amazonaws.com/prod/webhook
```

### 動作確認

LINE アプリからボットにメッセージを送り、応答が返ることを確認する。

## よくあるデプロイ手順（まとめ）

`agent/` 配下のエージェントのコードを更新して反映させるときは、次の順で実行する。

```bash
# 1. SSO ログイン（未ログインの場合）
aws sso login --profile sandbox

# 2. 環境変数読み込み
set -a && source .env.local && set +a

# 3. デプロイ
npx cdk deploy --profile sandbox
AWS_PROFILE=sandbox scripts/verify-prod.sh

# 4. 既存コンテナセッションを停止（即時反映したい場合）
aws bedrock-agentcore stop-runtime-session \
  --runtime-session-id "セッションID" \
  --agent-runtime-arn "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/agentcore_line_chatbot_zip-XXXXXXXXXX" \
  --qualifier DEFAULT \
  --region us-east-1 \
  --profile sandbox

# 5. LINE でメッセージを送って動作確認
```
