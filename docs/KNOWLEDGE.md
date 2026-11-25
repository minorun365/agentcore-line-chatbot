# AgentCore LINE Chatbot - 実装で得た学び

このプロジェクトの実装で得た技術的な知見やハマりポイントをまとめる。

---

## LINE Messaging API

### 非同期 Lambda では Reply Message が使えない

LINE Webhook では 3 秒以内にレスポンスを返す必要がある。AI エージェントの処理には数十秒かかるため、API Gateway で即座に 200 を返し、Lambda を非同期起動する構成にした。

この場合、`replyToken` は 30 秒で失効するため **Push Message のみ** を使う。Push Message の無料枠は月 200 通までなので、大量に利用する場合は有料プランが必要になる。

### VTL テンプレートでの raw body 保持

LINE の署名検証には、Webhook のリクエストボディを raw body のまま使う必要がある。API Gateway の VTL テンプレートでは `$input.json('$')` ではなく `$util.escapeJavaScript($input.body)` を使う。前者はパース済みの JSON を返すため、署名検証に失敗する。

### ローディングアニメーションはグループチャット非対応

`show_loading_animation` API は `chatId` に user_id しか指定できず、group_id / room_id は使えない。

公式ドキュメント:
> "You can't specify group chats or multi-person chats."

グループチャットではローディング表示を省略している。通数を節約するため、テキスト送信も行わない。

### グループチャットのメンション除去

メッセージから `@Bot名` を除去する際は、**index が大きい方から取り除かない**と位置がずれる。`message.mention.mentionees` を index の降順でソートしてから処理する。

### テキスト上限は 5000 文字

LINE Push Message のテキスト上限は 5000 文字なので、AI の回答が長くなる可能性もあるため `text.strip()[:5000]` で切り詰めている。

### 429 エラーの正体は月間メッセージ上限

SSE ストリーミングで `contentBlockStop` ごとに Push Message を送ると、1 回の対話で多くのメッセージを消費してしまう。無料のコミュニケーションプランは月 200 通が上限で、超過すると `"You have reached your monthly limit."` という 429 エラーが返る。

これは 2,000 req/s のレート制限とは別で、送信頻度ではなく **通数の総量** が問題になる。対策としては、メッセージ通数そのものを減らす必要がある。

### Push Message のレート制限仕様

| エンドポイント | レート制限 |
|---|---|
| Push Message | 2,000 req/s（チャネル単位） |
| Loading Animation | 100 req/s |
| Multicast | 200 req/s |

レート制限はチャネル単位で適用され、429 レスポンスに `Retry-After` ヘッダーは含まれない。LINE 公式は 429 を「リトライすべきでない 4xx」に分類しているため、リトライするのではなく送信頻度を抑えるスロットリングで対処する。

---

## Bedrock AgentCore

### SSE には 2 種類のイベントがある

AgentCore Runtime の SSE ストリームには、次の 2 種類のイベントが含まれる。

- パターン A は Bedrock Converse Stream 形式の JSON 辞書で、こちらを処理する
- パターン B は Strands Agent 生イベントの Python repr が入った JSON 文字列で、こちらは無視する

パターン B は `json.loads` を通すと文字列型になるため、`isinstance(event, dict)` で判別できる。パターン A だけを処理すれば、テキストやツール使用イベントを正しく取得できる。

### CDK デプロイしてもコンテナはすぐに入れ替わらない

`npx cdk deploy` でコードや環境変数を更新しても、すでに実行中のコンテナは古いコードと環境変数のまま動き続ける。新しい設定が反映されるのは、新規に起動されたコンテナだけである。

対処法:
- 15 分のアイドルタイムアウトで自然に消えるのを待つ
- `aws bedrock-agentcore stop-runtime-session` で明示的に停止する

### セッション ID でコンテナがルーティングされる

`runtimeSessionId` に同じ値を渡すと、同じコンテナにルーティングされる。LINE の `reply_to`（user_id または group_id）をセッション ID に使えば、同じチャット画面なら同じコンテナへつながり、会話履歴を引き継いで対話できる。

### DEFAULT エンドポイントが自動作成される

Runtime を作成すると DEFAULT エンドポイントが自動で作成される。`addEndpoint()` を呼ぶと不要なエンドポイントが増えるため、特別な理由がない限り呼ばない。

### クロスリージョン推論には inference-profile の権限が必要

`us.anthropic.claude-*` 形式のモデル ID を使う場合、IAM ポリシーに `foundation-model/*` だけでなく `inference-profile/*` の権限も必要になる。後者が欠けていると `AccessDeniedException` が発生する。

---

## Strands Agents

### MCPClient を Agent の tools に直接渡すとライフサイクル自動管理

`MCPClient` インスタンスを `Agent(tools=[...])` に直接渡すと、接続や切断といったライフサイクルを Agent 側が自動で管理する。`with` ステートメントで手動管理する必要はない。

### AWS Knowledge MCP Server は認証不要

`https://knowledge-mcp.global.api.aws` は認証なしで接続できるリモート MCP サーバーである。`streamablehttp_client` から直接つなげるため、Dockerfile を変更する必要もない。search_documentation や read_documentation といった AWS ドキュメント検索ツールが提供されている。

### RSS ツールは extras インストールが必要

`strands-agents-tools` の RSS ツールを使うには、`strands-agents-tools[rss]` としてインストールする。あわせて `feedparser`、`html2text`、`requests` が追加される。`action="fetch"` で URL を指定すれば、購読管理なしでフィードを直接取得できる。

### カスタムツールは urllib.request で十分

Tavily のような外部 REST API を呼ぶカスタムツールは、Python 標準ライブラリの `urllib.request` で実装すれば追加パッケージがいらない。Docker イメージのビルド時間を短くするうえでも役立つ。

### セッションクリアはツールとして実装

AgentCore にはセッションを外部からクリアする API がなく、`stop-runtime-session` の呼び出しにも session_id が必要になる。そのため `clear_memory` ツールを Agent に追加し、ユーザーが「記憶を消して」などと送ったときに LLM がツールを呼び出してセッションを削除する方式にした。

実装のポイント:
- グローバル変数 `_current_session_id` を経由して現在のセッション ID をツールに渡す
- ツール内で `agent.messages.clear()` を実行し、`_agent_sessions` からも削除する（`clear_history()` というメソッドは存在しない）
- システムプロンプトに対応方針を書き、自然言語からツールを呼び出すかどうかを LLM に判断させる

### セッション管理は Agent インスタンスの再利用で実現

Strands Agent は内部に会話履歴を保持している。セッション ID ごとに Agent インスタンスを辞書で管理し、同じセッション ID であれば同じ Agent を返すことで会話を継続できるようにした。あわせて TTL を設け、メモリリークを防いでいる。

---

## CDK / インフラ

### Lambda ARM64 とバンドリングの platform は一致させる

Lambda の `architecture: ARM_64` と、Code バンドリングの `platform: "linux/arm64"` は必ず一致させる。食い違っていると、C 拡張などのネイティブ依存パッケージが正しくビルドされない。

### dotenv で .env.local を自動読み込み

CDK のエントリーポイントである `bin/agentcore-line-chatbot.ts` で `dotenv.config({ path: ".env.local" })` を呼んでおくと、`process.env` 経由で環境変数を CDK スタックへ渡せる。手動で `export` する手間が省ける。

### AgentCore の OTEL トレースには 4 点セットが必要

1. `requirements.txt`: `strands-agents[otel]` + `aws-opentelemetry-distro`
2. `Dockerfile`: `CMD ["opentelemetry-instrument", "python", "agent.py"]`
3. CDK 環境変数: `AGENT_OBSERVABILITY_ENABLED=true` 他
4. import パス: `from bedrock_agentcore import BedrockAgentCoreApp`（`from bedrock_agentcore.runtime import ...` は不可）

4 つすべてが揃わないとトレースが出力されない。

### import パスの違いでトレースが出ない問題

`from bedrock_agentcore.runtime import BedrockAgentCoreApp` を使うと、内部では同じ `bedrock_agentcore/runtime/app.py` が動くにもかかわらず、GenAI Observability の Traces View にトレースが一切表示されない。公式ドキュメントと同じ `from bedrock_agentcore import BedrockAgentCoreApp` に変えると、すぐにトレースが出力されるようになる。

OTel のログとメトリクスはどちらの import パスでも正常に出力されるため、影響を受けるのはトレース（X-Ray スパン）のエクスポートだけである。SDK のトップレベル `__init__.py` で行われる Observability 初期化フックが、runtime サブモジュール経由の import では実行されない、または条件付きになっているのが原因と推測される。

### 環境変数は最小構成で十分

CDK の `environmentVariables` に必要な OTEL 関連設定:

```typescript
AGENT_OBSERVABILITY_ENABLED: "true",
OTEL_PYTHON_DISTRO: "aws_distro",
OTEL_PYTHON_CONFIGURATOR: "aws_configurator",
OTEL_EXPORTER_OTLP_PROTOCOL: "http/protobuf",
```

次の環境変数は AgentCore が自動で設定するため **不要** であり、手動で入れると干渉する可能性がある。
- `OTEL_TRACES_EXPORTER` は自動で `otlp` が設定される
- `OTEL_EXPORTER_OTLP_ENDPOINT` は自動で X-Ray の OTLP endpoint が設定される
- `OTEL_RESOURCE_ATTRIBUTES` は自動で `aws.service.type=gen_ai_agent` などが付与される
- `OTEL_LOG_LEVEL` は Python の ADOT では効果がない

### otel-rt-logs の otelTraceSampled: false は正常

otel-rt-logs に出力される `otelTraceSampled: false` はログイベントの W3C Trace Context フラグで、トレースが出ていないわけではない。トレースが正常に出力されているプロジェクトでも同じ値が記録される。

---

## 設計判断

### Lambda と Agent を分離した理由

Lambda の webhook.py は署名検証、Push Message 送信、ローディング表示といった LINE 固有の処理を担当し、Agent の agent.py は LINE に依存しない汎用的な AI エージェントとして設計した。

メリット:
- Agent を Web UI など LINE 以外のインターフェースでも再利用できる
- LINE SDK への依存を Lambda 側に閉じ込められる
- LINE 環境がなくても Agent をテスト・開発できる

### SSE → Push Message 変換方式（最終ブロックのみ送信）

AI の回答は 1〜数文字ほどの小さなチャンクで返ってくる。月間メッセージ上限を節約するため、テキストは最終ブロックだけを送信する方式にした。
- `contentBlockDelta` でテキストをバッファに蓄積する
- `contentBlockStop` でバッファの内容を `last_text_block` に保持し、この時点では送信しない
- ツール開始時はバッファを破棄し、ステータスメッセージをリアルタイムで送信する
- `[DONE]` を受けたら最終ブロックの `last_text_block` だけを 1 通の Push Message として送信する
- `throttled_send` で送信間隔を最低 1 秒あけ、429 エラーを防ぐ

### ツール使用時のステータスメッセージ

ツール実行中は数秒〜数十秒ほど応答が止まる。そのため `contentBlockStart(toolUse)` を検出したら、「ウェブ検索しています...」などの日本語ステータスメッセージを送り、ユーザーに処理状況を伝えている。この通知は最終ブロック方式の例外として、リアルタイムで送信する。

### 送信スロットリング

LINE API の 429 エラーを防ぐため、`throttled_send` で Push Message の送信間隔を最低 1 秒あけている。ツールステータスが連続して送られる場合の安全策である。`time.sleep` の分だけ Lambda の実行時間は伸びるが、非同期呼び出しなので LINE へのレスポンスには影響しない。
