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

## 4. 起動中のセッションの切り替え

AgentCore Runtime は同じセッション ID を、使われない時間が15分続くまで同じ実行環境へ届け続ける。そのままだと、デプロイしたあとも古いコードと環境変数の実行環境が答え続ける。

このアプリは、エージェントのフォルダの中身から作った印（`AGENT_BUILD`）をセッション ID に混ぜている。エージェントを変えてデプロイすると印が変わり、次の発言から新しい実行環境で答えるので、セッションを止める操作は要らない。代わりに、デプロイ前の会話の履歴は引き継がれない。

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

# 4. LINE でメッセージを送って動作確認
```
