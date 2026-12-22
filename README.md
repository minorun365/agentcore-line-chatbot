# AgentCore LINE Chatbot

LINE で動く AI チャットボットを、AWS Bedrock AgentCore + Strands Agents でサーバーレスに構築するサンプルです。LINE にメッセージを送ると、エージェントがウェブ検索や AWS ドキュメント検索などのツールを使って回答し、ツールの実行中は途中経過を吹き出しで返します。

<img src="docs/images/sample1.jpg" width="300"> <img src="docs/images/sample2.jpg" width="300">

## システム構成

![Architecture](docs/images/architecture.png)

| レイヤー | 技術 |
|---------|------|
| IaC | AWS CDK (TypeScript) + AgentCore L2 コンストラクト |
| Webhook | API Gateway (REST) + Lambda (Python 3.13 / ARM64) |
| Agent | Strands Agents on Bedrock AgentCore Runtime（コードの zip で配置） |
| LLM | Claude Sonnet 5.5 on Amazon Bedrock（`global.` の推論プロファイル） |

## 主な機能

エージェントは [Brave Search API](https://brave.com/search/api/) によるウェブ検索、AWS Knowledge MCP Server を使った AWS ドキュメントの検索・閲覧、AWS What's New の最新アップデートの取得ができます。応答は SSE でストリーミングし、ツールの実行状況を LINE に知らせたうえで、最終回答を1通にまとめて送ります。最終回答は、受信から50秒以内なら月間の通数に数えない応答メッセージで返し、それを過ぎたらプッシュメッセージで送ります。

1対1のチャットに加え、グループではメンションされたときに応答します。会話の履歴は15分間保持され、指示文・ツール定義・履歴はプロンプトキャッシュで再利用します。動作は OpenTelemetry で観測できます。ログとトレースには会話の本文を残さず、Lambda も受信の種類と文字数だけを記録します。ログの保持期間は1か月です。

エージェントをデプロイし直すと、会話IDが新しくなり、新しいコードの実行環境で答えるようになります。AgentCore Runtime は同じ会話IDを、使われない時間が15分続くまで同じ実行環境へ届け続けるためです。代わりに、デプロイの前の会話の履歴は引き継がれません。

### エージェントのツール一覧

| ツール | 説明 |
|-------|------|
| `web_search` | Brave Search API によるウェブ検索 |
| `aws_whats_new` | AWS What's New の最新アップデートの取得 |
| `clear_memory` | 会話の記憶・履歴のクリア |
| `aws___search_documentation` | AWS 公式ドキュメントの検索（MCP Server 経由） |
| `aws___read_documentation` | AWS ドキュメントのページ読み取り（MCP Server 経由） |
| `aws___get_regional_availability` | AWS サービスのリージョン対応状況の確認（MCP Server 経由） |

現在の日時はツールではなく、ユーザーの発言ごとに日本時間を添えて渡します。

## デプロイ手順

### 前提条件

- AWS CLI（SSO 設定済み）、Node.js 18+、[uv](https://docs.astral.sh/uv/)
- エージェントと Lambda の依存は、`cdk deploy` のときに uv が arm64 Linux 向けにまとめるので Docker は要りません
- LINE Developers の Messaging API チャネル

### 1. クローン & インストール

```bash
git clone https://github.com/minorun365/agentcore-line-chatbot.git
cd agentcore-line-chatbot
npm install
```

### 2. 環境変数の設定

```bash
cp .env.example .env.local
```

`.env.local` に以下の値を記入します。

| 変数名 | 説明 | 取得元 |
|--------|------|--------|
| `LINE_CHANNEL_SECRET` | LINE チャネルシークレット | LINE Developers コンソール |
| `LINE_CHANNEL_ACCESS_TOKEN` | LINE アクセストークン | LINE Developers コンソール |

ウェブ検索に使う Brave Search API のキーは、`.env.local` ではなく AgentCore Identity に登録します。エージェントは実行時に、ワークロード ID `agentcore-line-chatbot` として、`brave` という名前の API キー資格情報プロバイダからキーを取得します。

```bash
aws bedrock-agentcore-control create-api-key-credential-provider --region us-east-1 --name brave --api-key <Brave のAPIキー> --profile your-profile
aws bedrock-agentcore-control create-workload-identity --region us-east-1 --name agentcore-line-chatbot --profile your-profile
```

### 3. AWS へデプロイ

```bash
aws sso login --profile your-profile
set -a && source .env.local && set +a
npx cdk deploy --profile your-profile
```

### 4. LINE Webhook の設定

デプロイ完了時に出力される **WebhookUrl** を LINE Developers コンソールに設定します。

- 「Webhook の利用」→ オン
- 「応答メッセージ」→ オフ
- グループで使う場合は「グループトーク・複数人トークへの参加を許可する」→ オン

### 運用コマンド

```bash
npx cdk deploy --profile your-profile             # デプロイ（.env.local は自動で読み込む）
npx cdk diff --profile your-profile                # 差分確認
```

### デプロイ後の本番検査

デプロイの成功や Runtime の READY 表示だけでは、エージェントが起動できない状態や呼び出しが拒否される状態を検出できません。デプロイのたびに以下のコマンドを実行し、READY や MMDSv2 の構成と、エージェントが実際にウェブ検索つきで回答できるところまで確認します。

```bash
AWS_PROFILE=your-profile scripts/verify-prod.sh
```

### 障害対応中の案内メッセージ

Webhook Lambda の環境変数 `MAINTENANCE_MESSAGE` に文面を入れると、エージェントを呼ばずにその文面だけを返します。応答メッセージで返すため、月間の通数は消費しません。空にすると通常動作に戻ります。デプロイ時に `.env.local` へ `MAINTENANCE_MESSAGE` を書いておくと、その値が設定されます。

### 依存パッケージの版

`agent/requirements.txt` は `agent/requirements.in` から生成した固定版です。版を固定しないと、コンテナを作り直したときに互換性のない新しい版が入り、エージェントが起動できなくなります。更新するときは、ファイル先頭のコマンドで生成し直してから、手元でコンテナを起動して動作を確認してください。
