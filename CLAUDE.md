# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## プロジェクト概要
LINE Messaging API と Bedrock AgentCore で動く汎用 AI チャットボットである。
Strands Agents を使い、ウェブ検索（Brave Search API）や AWS ドキュメント検索ツールを備えた対話型アシスタントになっている。

## 技術スタック
- IaC: AWS CDK (TypeScript) + `@aws-cdk/aws-bedrock-agentcore-alpha` L2 コンストラクト
- Webhook: API Gateway (REST) + Lambda (Python 3.13, ARM64)
- Agent: Strands Agents on Bedrock AgentCore Runtime (Docker コンテナ)
- LLM: Claude Sonnet 4.5 (`us.anthropic.claude-sonnet-4-5-20250929-v1:0`)
- 検索: Brave Search API（`agent/brave.py` で AgentCore Identity の API キー資格情報プロバイダ `brave` からキーを読む）、AWS Knowledge MCP Server
- Observability: OpenTelemetry (AgentCore 標準)

## 開発コマンド

```bash
# 依存パッケージのインストール
npm install

# TypeScript のビルド（CDK コードの型チェック）
npx tsc

# CDK の差分確認
npx cdk diff --profile sandbox

# デプロイ前に環境変数をシェルに読み込む（CDKが process.env 経由で参照するため必須）
set -a && source .env.local && set +a

# フルデプロイ（CDK + Lambda + AgentCore Runtime すべて）
npx cdk deploy --profile sandbox

# 高速デプロイ（AgentCore Runtime の Docker イメージのみ更新）
npx cdk deploy --hotswap --profile sandbox
```

環境変数は `.env.local` に定義し、テンプレートとして `.env.example` を用意している。CDK 実行時には `bin/agentcore-line-chatbot.ts` の `dotenv.config` で読み込まれるが、`--hotswap` デプロイ時は `set -a && source .env.local && set +a` でシェルにも展開する必要がある。

## アーキテクチャ

リクエストフローは次の3段構成で、Agent は LINE に依存しない設計になっている。

```
LINE User
  → API Gateway (REST, VTL で raw body + signature を抽出)
    → Lambda 非同期呼び出し (X-Amz-Invocation-Type: Event)
      → LINE 署名検証 → AgentCore Runtime SSE 呼び出し
        → ツール実行状況はリアルタイム通知、テキストは最終ブロックのみ Push Message で送信

AgentCore Runtime (Docker コンテナ)
  → Strands Agent (セッション管理: reply_to を session_id に使用、15分 TTL)
    → Tools: current_time, web_search(Brave Search API), rss, clear_memory, AWS Knowledge MCP Server
```

Lambda（`lambda/webhook.py`）は、LINE Webhook の受付と SSE→LINE 変換のブリッジである。LINE SDK を使ってローディングアニメーションの表示、Push Message の送信、メンション検出・除去を含むグループチャット対応を行う。

Agent（`agent/agent.py`）は `BedrockAgentCoreApp` のエントリーポイントで、`Agent.stream_async()` によりストリーミング応答を生成する。セッション管理では `_agent_sessions` dict に Agent インスタンスを 15分 TTL でキャッシュしている。

CDK（`lib/agentcore-line-chatbot-stack.ts`）では AgentCore Runtime、Lambda、API Gateway を定義している。Lambda には `grantInvokeRuntime` で AgentCore 呼び出し権限を付与する。

## 設計上の注意点
- API Gateway から Lambda へは `X-Amz-Invocation-Type: Event` で非同期呼び出しを行う。LINE への応答は Lambda が Push Message で返す
- LINE 署名検証に必須となる raw body は、VTL テンプレートの `$util.escapeJavaScript($input.body)` で保持する
- Lambda の ARM64 アーキテクチャと bundling の `platform: "linux/arm64"` は必ず一致させること
- AgentCore の SSE には2種類のイベントがある。Bedrock Converse Stream 形式の dict だけを処理し、Strands 生イベントの str は無視する
- AWS Knowledge MCP Server（`https://knowledge-mcp.global.api.aws`）は認証不要で使える。`MCPClient` と `streamablehttp_client` で接続し、Agent の tools に直接渡す
- **BedrockAgentCoreApp の import は `from bedrock_agentcore import BedrockAgentCoreApp` を使うこと**。`from bedrock_agentcore.runtime import ...` だと GenAI Observability のトレースが出力されない
- Agent の Docker コンテナは `agent/Dockerfile` の CMD で `opentelemetry-instrument python agent.py` として起動する。OTel の設定は CDK 側の環境変数で注入する
- LINE Push Message のテキスト上限は 5000 文字であるため、`webhook.py` で `[:5000]` にトランケートしている
- セッション管理では `reply_to`（user_id or group_id）を `runtimeSessionId` として使い、AgentCore が同じコンテナにルーティングする。コンテナは 15分のアイドルタイムアウトで自動破棄される

## Agent にツールを追加する手順
新しいツールを追加する場合は、以下の2箇所を同時に変更すること。
1. `agent/agent.py` でツール関数を定義し、`_get_or_create_agent()` 内の `tools=` リストに追加する。あわせて `SYSTEM_PROMPT` にもツールの説明と使い分けルールを追記する
2. `lambda/webhook.py` の `TOOL_STATUS_MAP` に、ツール名と LINE 上で表示するステータスメッセージを追加する（例: `"my_tool": "処理中です..."`）

## ディレクトリ構成（主要ファイル）
```
bin/agentcore-line-chatbot.ts  # CDK アプリのエントリーポイント（dotenv 読み込み）
lib/agentcore-line-chatbot-stack.ts  # CDK スタック定義（AgentCore Runtime + Lambda + API Gateway）
agent/
  agent.py          # Strands Agent 本体（ツール定義、セッション管理、SYSTEM_PROMPT）
  Dockerfile        # AgentCore Runtime のコンテナイメージ
  requirements.txt  # Python 依存（strands-agents, bedrock-agentcore, mcp 等）
lambda/
  webhook.py        # LINE Webhook ハンドラ（署名検証、SSE→LINE Push Message 変換）
  requirements.txt  # Python 依存（line-bot-sdk）
```
