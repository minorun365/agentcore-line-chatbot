# AgentCore LINE Chatbot - 設計・仕様書

## 概要

LINE Messaging API と Amazon Bedrock AgentCore で動く汎用 AI チャットボットである。
Strands Agents フレームワークを使い、ウェブ検索、AWS ドキュメント検索、AWS What's New の取得のツールを備えた対話型アシスタントとして動作する。

## アーキテクチャ

```
LINE User
  │
  ▼
API Gateway (REST API)
  │  POST /webhook
  │  VTL: raw body + x-line-signature を抽出
  │  X-Amz-Invocation-Type: Event（非同期）
  ▼
Lambda (Python 3.13, ARM64)
  │  1. LINE 署名検証
  │  2. ローディング表示（1対1チャットのみアニメーション表示）
  │  3. AgentCore Runtime をストリーミング呼び出し
  │  4. SSE → LINE Push Message 変換
  ▼
AgentCore Runtime (コードの zip)
  │  Strands Agent + BedrockModel
  │  ツール: web_search, aws_whats_new, clear_memory, AWS Knowledge MCP
  ▼
Bedrock LLM (Claude Sonnet 5.5)
```

## コンポーネント詳細

### 1. API Gateway（REST API）

LINE Webhook のエントリーポイントである。LINE は 3 秒以内のレスポンスを要求するため、Lambda を非同期で起動して即座に 200 を返す。

- エンドポイント: `POST /webhook`
- 統合: `X-Amz-Invocation-Type: Event` による AWS Lambda の非同期呼び出し
- VTL テンプレート: 署名検証に必要な raw body を `$util.escapeJavaScript($input.body)` で保持する
- x-line-signature ヘッダーも VTL で抽出し、Lambda に渡す

### 2. Lambda（Webhook Handler + SSE Bridge）

LINE と AgentCore の橋渡しをする。LINE 固有の処理を担当し、Agent が LINE に依存しない設計にしている。

ファイル: `lambda/webhook.py`

主な責務:
- WebhookParser による LINE 署名検証
- グループチャットのメンション検出と除去
- ローディング表示の出し分け
- AgentCore Runtime のストリーミング呼び出し
- SSE イベントの解析と LINE Push Message への変換
- ツール使用時のステータスメッセージ送信

環境変数:

| 変数 | 用途 |
|------|------|
| LINE_CHANNEL_SECRET | Webhook 署名検証 |
| LINE_CHANNEL_ACCESS_TOKEN | Push Message / Loading Animation の送信 |
| AGENTCORE_RUNTIME_ARN | AgentCore Runtime の ARN |

### 3. AgentCore Runtime（Strands Agent）

LINE に依存しない汎用 AI エージェントで、コードの zip として AgentCore 上で動作する。

ファイル: `agent/agent.py`

主な責務:
- Bedrock の LLM を使った対話
- ウェブ検索、AWS ドキュメント検索、AWS What's New の取得、記憶クリアの各ツールの実行
- ユーザーの発言の頭に現在の日本時間を付けて渡す
- 会話履歴を保持するセッション管理
- SSE ストリーミングでのレスポンス返却

環境変数:

| 変数 | 用途 |
|------|------|
| MODEL_ID | 使うモデル（`global.anthropic.claude-sonnet-5-5`） |
| BRAVE_WORKLOAD | Brave のキーを AgentCore Identity から読むワークロード ID |
| AGENT_OBSERVABILITY_ENABLED | OTEL トレースの有効化 |
| OTEL_SEMCONV_STABILITY_OPT_IN | 空の許可リストで Strands のトレースから会話の本文を伏せる |
| OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT | false で Bedrock 呼び出しの本文をログに書かせない（ADOT の既定は true） |

### 4. IaC（AWS CDK）

ファイル: `lib/agentcore-line-chatbot-stack.ts`

リソース:
- `agentcore.Runtime`（`aws-cdk-lib/aws-bedrockagentcore`）: uv でまとめたコードの zip を載せる AgentCore Runtime
- `lambda.Function`: uv で依存をまとめる Webhook Handler
- `logs.LogRetention`: Lambda と Runtime のログを1か月で消す
- `apigateway.RestApi`: VTL と非同期統合を設定した REST API
- IAM ロール・ポリシー: Bedrock モデル呼び出しと Lambda → AgentCore 呼び出し

## 利用可能なツール

| ツール | 種類 | 用途 |
|--------|------|------|
| web_search | カスタム（`agent/brave.py`） | Brave Search API でウェブ検索 |
| aws_whats_new | カスタム（feedparser） | AWS What's New の最新アップデートを取得 |
| clear_memory | カスタム | 会話の記憶・履歴をクリア |
| aws___search_documentation | リモート MCP | AWS 公式ドキュメントを検索 |
| aws___read_documentation | リモート MCP | AWS ドキュメントページを読み取り |
| aws___get_regional_availability | リモート MCP | リージョンごとの提供状況を確認 |

## LLM モデル

Claude Sonnet 5.5（`global.anthropic.claude-sonnet-5-5`）を使用する。`global.` の推論プロファイルは空いているリージョンへ振り分けられる。指示文・ツール定義・会話履歴は Strands の `CacheConfig(strategy="auto")` でプロンプトキャッシュに載せる。

## セッション管理

- `reply_to`（user_id または group_id）を `runtimeSessionId` に使用する
- 同じチャット画面なら同じ AgentCore コンテナにルーティングする
- Agent インスタンスはメモリ内で管理し、TTL は 15 分とする
- コンテナが再起動すると会話履歴はリセットされる
- ユーザーが「記憶を消して」などと送信すると、`clear_memory` ツールでセッションを削除する

## LINE 対応仕様

### 1対1チャット
- ローディング: LINE 公式アニメーションを表示する（60 秒間、メッセージ到達で自動的に消える）
- メッセージ: そのまま処理する

### グループチャット
- ローディング: なし（アニメーション API がグループ非対応であり、通数も節約するため）
- メッセージ: Bot 宛のメンション時のみ処理し、`@Bot名` を除去してから Agent に渡す
- 送信先: group_id または room_id 宛に Push Message を送る

### SSE → Push Message 変換

AgentCore Runtime の SSE ストリームを解析し、LINE Push Message に変換する。月間メッセージ上限を節約するため、テキストは最終ブロックのみ送信する。

| SSE イベント | LINE での表現 |
|-------------|--------------|
| contentBlockDelta (text) | テキストバッファに蓄積 |
| contentBlockStop | `last_text_block` に保持（送信しない） |
| contentBlockStart (toolUse) | バッファを破棄し、ツール名に応じたステータスメッセージをリアルタイム送信 |
| [DONE] | 最終ブロックの `last_text_block` を 1 通だけ Push Message で送信 |

送信スロットリングとして、`throttled_send` で Push Message 間に最低 1 秒の間隔を確保する。

AgentCore の SSE には 2 種類のイベントがある。
- パターン A: Bedrock Converse Stream 形式（dict）で、こちらを使う
- パターン B: Strands 生イベントの Python repr（str）で、無視する

## デプロイ

```bash
# SSO ログイン
aws sso login --profile sandbox

# デプロイ
npx cdk deploy --profile sandbox

# 本番検査
AWS_PROFILE=sandbox scripts/verify-prod.sh
```

CDK エントリーポイントの `bin/agentcore-line-chatbot.ts` が `.env.local` を自動で読み込むため、環境変数を手動で export する必要はない。

## ディレクトリ構成

```
agentcore-line-chatbot/
├── bin/agentcore-line-chatbot.ts       # CDK エントリーポイント（dotenv で .env.local 読み込み）
├── lib/agentcore-line-chatbot-stack.ts # CDK スタック定義
├── lambda/
│   ├── webhook.py                      # Webhook Handler + SSE Bridge
│   └── requirements.txt               # line-bot-sdk
├── agent/
│   ├── agent.py                        # Strands Agent（AgentCore Runtime 上で動作）
│   ├── brave.py                       # Brave Search API（キーは AgentCore Identity）
│   ├── requirements.in                # 依存の指定（strands-agents, mcp<2 等）
│   └── requirements.txt               # uv pip compile で版を固定した一覧
├── docs/
│   ├── plan.md                        # 初期実装計画
│   ├── progress.md                    # 実装進捗
│   ├── spec.md                        # 設計・仕様書（この文書）
│   ├── knowledge.md                   # 実装で得た学び
│   ├── deploy.md                      # デプロイ手順
│   └── images/                        # アーキテクチャ図・スクリーンショット
├── .env.example                       # 環境変数テンプレート
├── .env.local                         # 実際の環境変数（Git 除外）
├── CLAUDE.md                          # Claude Code 向けプロジェクト説明
└── cdk.json / package.json / tsconfig.json
```
