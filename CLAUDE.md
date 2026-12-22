# CLAUDE.md

LINE のグループで動く家族向けの AI アシスタント。構成とセットアップは README.md にある。

## 作り

- エージェントは `agent/`（Strands Agents on AgentCore Runtime、Python 3.13）。コンテナは作らず、`npm run build:agent` が `build/agent.zip` を作る
- Lambda は `functions/`。外部ライブラリを使わない（標準ライブラリと boto3 だけ）
- インフラは `infra/`（AWS CDK、TypeScript）。デプロイは cdkd（CloudFormation のスタックを作らない）。デプロイ時の設定は `.env`（`.env.example`）
- 秘密の値と家族の設定は SSM パラメータストアの `/agentcore-line-chatbot/` に置き、コードやテンプレートへ書かない

## コマンド

```bash
npm test             # テスト（uv が要る）
npm run typecheck
npm run infra:diff
npm run infra:deploy
```

## 決まりごと

- 道具を足すときは `agent/` に `@tool` の関数を書いて `agent/tools.py` の `ALL` へ足し、`agent/prompt.py` の「道具」に使いどころを1行書く
- ログとトレースに会話の本文を残さない。家族の会話が残る場所は、会話の控え（7日）、記憶、あらすじ（90日）、メモだけにする
- Google の鍵を保管庫から受け取るときは、範囲（`SCOPES`）と Google 独自の指定（`CUSTOM`）を許可を取ったときと同じにする。違うと保管庫は鍵を返さず、許可のやり直しを求めてくる
- デプロイ後は「成功」の表示で終えず、グループと同じ会話IDでエージェントを呼んで答えが返るまで確かめる
- 家族ノートの元の文書や、家族の名前・LINE のユーザーID はリポジトリに入れない
