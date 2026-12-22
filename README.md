# AgentCore LINE Chatbot

LINE のグループで動く、家族向けの AI アシスタントです。グループでメンションすると、予定・メール・荷物・メモ・リマインド・ウェブ検索などの道具を使って1通で答えます。エージェントは [Strands Agents](https://strandsagents.com/) で作り、Amazon Bedrock AgentCore Runtime の上でサーバーレスに動かします。

## できること

| 道具 | 内容 |
|---|---|
| `get_schedule` / `search_schedule` / `add_schedule` | オーナーの Google カレンダーの予定を読む・探す・足す |
| `search_mail` / `read_mail` | オーナーの Gmail を探して読む（読み取りだけ） |
| `find_deliveries` | 通販と配達の知らせのメールから、届く荷物をまとめる |
| `save_memo` / `find_memos` / `delete_memo` | 頼まれたことを覚える・探す・消す |
| `search_family_notes` | 家族ノート（呼び名・好み・家の決まりなどの Markdown）をナレッジベースで引く |
| `find_memories` / `forget_memory` / `find_past_talks` | 会話から自動で覚えた好みや事実、1日ごとの会話のあらすじ（90日）を引く・消す |
| `set_reminder` / `set_repeating_reminder` / `list_reminders` / `cancel_reminder` | 時刻を決めてグループへお知らせする（1回・繰り返し） |
| `notify_owner` | 家族からオーナーへの伝言をメールで送る |
| `web_search` / `browse_page` | Brave Search API で検索し、AgentCore Browser でページを開いて読む |
| `read_recent_chat` | 直近7日のグループの会話をさかのぼる |
| `request_feature` | 今の道具ではできない頼まれごとを、機能の要望として控える |

ほかに次のこともします。

- メンションの直前にグループへ送られた写真や、引用された写真を見て答える
- オーナーの海外渡航の期間を設定しておくと、その間の予定を現地と日本の両方の時刻で答える
- 手元の Claude Code などから、`bin/line-say` でグループへ投稿し、`bin/line-ask` で家族へ質問して返事を読む

## 構成

```
LINE ──Webhook──▶ 受付 Lambda（関数URL・署名の確認・会話の控え）
                    │ メンションのときだけ
                    ▼
                  考える係 Lambda ──▶ AgentCore Runtime（Strands Agents）──▶ Claude
                    │ 50秒以内は応答メッセージ、超えたらプッシュで返す        ├ Google（AgentCore Identity の保管庫の鍵）
                    ▼                                                          ├ AgentCore Memory / Bedrock ナレッジベース
                  LINE                                                         ├ AgentCore Browser / Brave Search API
                                                                               └ EventBridge Scheduler ──▶ 投稿係 Lambda ──▶ LINE
```

| 部品 | 場所 | 役割 |
|---|---|---|
| エージェント | `agent/` | Strands Agents。コンテナを作らず、コードの zip を AgentCore Runtime（Python 3.13）へ直接載せる |
| 受付 | `functions/receiver.py` | LINE の署名を確かめ、会話を控え、メンションなら考える係を起こす |
| 考える係 | `functions/worker.py` | 写真を添えてエージェントを呼び、答えを LINE へ返す |
| 投稿係 | `functions/poster.py` | 受け取った文をそのままグループへ投稿する（リマインドと `line-say` が呼ぶ） |
| 質問・要望の窓口 | `functions/asks.py` / `functions/wishes.py` | `line-ask` と `line-wishes` が呼ぶ |
| 会話の控え | DynamoDB | 7日で消える。メモと機能の要望も同じ表の別の区画に置く |
| 記憶 | AgentCore Memory（2つ） | 人ごとの好みと家族の事実、1日ごとのあらすじ |
| 家族ノート | Bedrock のマネージド型ナレッジベース | 手元の Markdown のフォルダを取り込む |
| インフラ | `infra/` | AWS CDK（TypeScript）。デプロイは [cdkd](https://github.com/go-to-k/cdkd) |

回答のモデルは、ID 連携の設定があれば Claude API を先に使い、使えないとき（クレジット切れ・混雑など）は Amazon Bedrock へ切り替えます（`agent/fallback.py`）。設定が無ければ Bedrock だけで答えます。モデル呼び出しごとの費用は CloudWatch のメトリクスへ記録し、`infra/scripts/cost.py` で日ごとに見られます。

ログとトレースには会話の本文を残しません。家族の会話が残るのは、会話の控え（7日）、記憶、あらすじ（90日）、頼まれて控えたメモだけです。

## セットアップ

### 前提

- AWS アカウントと AWS CLI、Node.js 22 以上、[uv](https://docs.astral.sh/uv/)
- LINE Developers の Messaging API チャネル（グループへの参加を許可しておく）
- Google Cloud のプロジェクト（Gmail API と Google Calendar API を有効にし、ウェブ アプリケーション型の OAuth クライアントを作る）
- Brave Search API のキー

### 1. インストールと設定

```bash
git clone https://github.com/minorun365/agentcore-line-chatbot.git
cd agentcore-line-chatbot
npm install
cp .env.example .env   # オーナーの呼び名やモデルを書く
```

### 2. デプロイ

```bash
npm run infra:bootstrap   # 初回だけ
npm run infra:deploy      # エージェントの zip を作り直してデプロイ
uv run --with boto3 python infra/scripts/talks_ttl.py 90   # あらすじを90日で消す設定（Memory を作り直したら打ち直す）
```

デプロイが終わると、出力の `WebhookUrl` が LINE の Webhook の宛先になります。

### 3. 設定を入れる

秘密の値と家族の設定は、SSM パラメータストアの `/agentcore-line-chatbot/` の下に置きます。

```bash
pbpaste | python3 infra/scripts/put_param.py line-channel-secret --secret --stdin
pbpaste | python3 infra/scripts/put_param.py line-channel-access-token --secret --stdin
python3 infra/scripts/put_param.py group-id --value <グループID>
python3 infra/scripts/put_param.py members --value '{"<LINEのユーザーID>": "呼び名", ...}'
python3 infra/scripts/put_param.py notify-mail --value '{"from": "<差出人>", "to": "<オーナーの宛先>"}'   # notify_owner を使うとき
python3 infra/scripts/put_param.py trips --value '[{"place": "ホノルル", "start": "2027-03-01T20:00:00+09:00", "end": "2027-03-07T18:00:00+09:00", "utcOffset": -10}]'   # 渡航するとき
```

- `group-id` が未設定の間、受付は送り元のグループIDとユーザーIDをログに出します。ボットをグループへ招いて発言し、ログから拾って入れてください。別のグループからの通知は捨てます
- `notify_owner` のメールは Amazon SES で送ります。差出人のドメインかアドレスを SES で検証し、`.env` の `NOTIFY_SES_IDENTITY` に書いてからデプロイします

### 4. LINE の設定

LINE Developers コンソールで、Webhook の宛先に `WebhookUrl` を入れ、Webhook をオンにします。LINE Official Account Manager で、応答メッセージとあいさつメッセージはオフにします。

### 5. Google への許可

```bash
uv run --with boto3 python infra/scripts/google_identity.py setup   # 身元と鍵の発行元を作る
uv run --with boto3 python infra/scripts/google_identity.py auth    # ブラウザで許可して、保管庫へ鍵を預ける
uv run --with boto3 python infra/scripts/google_identity.py check   # Gmail とカレンダーが読めるか確かめる
```

`setup` の前に、OAuth クライアントの JSON を `~/.config/agentcore-line-chatbot/google-web-client.json` に置きます。`setup` が表示する callback URL を、OAuth クライアントの「承認済みのリダイレクト URI」に入れてください。許可は gmail.readonly と calendar.events の範囲で取り、更新用トークンは AgentCore Identity の保管庫が持ちます。エージェントは秘密の値を持ちません。

OAuth の同意画面の公開状態が「テスト」のままだと、更新用トークンが7日で失効します。許可が切れたときは、エージェントがグループでオーナーに許可のやり直しを伝えます。手元に待ち受けを立てられない環境では、`url` で許可の URL を出し、許可したあとに `finish` で預けます。

### 6. ウェブ検索のキー

Brave Search API のキーを、AgentCore Identity の API キー資格情報プロバイダ `brave` として登録します。

```bash
aws bedrock-agentcore-control create-api-key-credential-provider --name brave --api-key <キー>
```

### 7. 家族ノート（任意）

家族の呼び名や好み、家の決まりなどを Markdown で書いたフォルダを、ナレッジベースへ取り込みます。家族の情報なので、このリポジトリには入れないでください。

```bash
KNOWLEDGE_DIR=~/family-notes uv run --with boto3 python infra/scripts/knowledge.py sync
```

### 8. Claude API を先に使う（任意）

Claude Console の Workload identity で、ID 連携のルールとサービスアカウントを作ります。ルールの subject は、実行ロール `arn:aws:iam::<アカウントID>:role/agentcore-line-chatbot-runtime` に合わせます。AWS アカウントで Outbound web identity federation を有効にし、`.env` の `CLAUDE_WIF_*` に ID を書いてデプロイします。キーは持たず、実行ロールが STS の `GetWebIdentityToken` でもらう証明書を交換して呼びます。

### 9. 手元のコマンド（任意）

`bin/line-say`・`bin/line-ask`・`bin/line-wishes` は、窓口の Lambda を呼ぶ権限だけを持つ IAM ユーザー `agentcore-line-chatbot-cli` の鍵で動きます。アクセスキーを作り、`~/.config/agentcore-line-chatbot/aws-credentials` に `[line-say]` のプロファイルとして書いてください。LINE のトークンは手元に置きません。

```bash
bin/line-say "今日は21時ごろ帰ります"   # グループへそのまま投稿
bin/line-ask "お米はいつ届くといい？"   # 家族へ質問（line-ask wait <ID> で返事を待つ）
bin/line-wishes                         # 機能の要望の一覧
```

## 開発

```bash
npm test          # Lambda とエージェントの判断のテスト
npm run typecheck
npm run infra:diff
```

道具を足すときは、`agent/` に `@tool` の関数を書いて `agent/tools.py` の一覧へ足し、`agent/prompt.py` の「道具」に使いどころを1行書きます。

## 気をつけること

- LINE の通数：グループへのプッシュは届く人数ぶん数えます。応答メッセージは数えませんが、Webhook の受信から1分以内に1回だけです。考える係は50秒以内なら応答メッセージ、超えたらプッシュで返します
- AgentCore Runtime は、同じ会話IDの呼び出しを同じ実行環境へ届け続けます。エージェントを載せ替えたら新しいコードで答えるよう、会話IDにエージェントの中身の印を含めて、デプロイのたびに切り替えています
- ナレッジベースや Memory を作り直すデプロイは30分以上かかります。エージェントの中身だけの変更なら1分ほどで終わります
- ブラウザの道具は、ログインのいらないページを読むところまでです。ログイン・購入・申込の確定・送信はしません
