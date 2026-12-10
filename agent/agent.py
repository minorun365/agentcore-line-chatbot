import html
import logging
import os
import re
import urllib.request
from datetime import datetime, timedelta, timezone

import feedparser
from bedrock_agentcore import BedrockAgentCoreApp
from mcp.client.streamable_http import streamablehttp_client
from strands import Agent, tool
from strands.models import BedrockModel, CacheConfig
from strands.tools.mcp import MCPClient

import brave

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# global. の推論プロファイルは、空いているリージョンへ振り分けられるので混雑で止まりにくい。値は CDK の環境変数で渡す
MODEL_ID = os.environ.get("MODEL_ID", "global.anthropic.claude-sonnet-5-5")
MAX_TOKENS = 4000
JST = timezone(timedelta(hours=9))
AWS_WHATS_NEW_FEED = "https://aws.amazon.com/about-aws/whats-new/recent/feed/"

# 現在処理中のセッションID（ツールからセッション操作するために使用）
_current_session_id: str | None = None


@tool
def clear_memory() -> str:
    """会話の記憶・履歴をクリアします。ユーザーが「記憶を消して」「履歴をリセット」「忘れて」「会話をクリア」など、会話履歴の削除を求めた場合に使います。

    Returns:
        クリア結果のメッセージ
    """
    if _current_session_id and _current_session_id in _agent_sessions:
        _agent_sessions[_current_session_id].messages.clear()
        del _agent_sessions[_current_session_id]
        logger.info(f"Session cleared by tool: {_current_session_id}")
    return "会話の記憶をクリアしました。"


@tool
def web_search(query: str) -> str:
    """一般的なウェブ検索を行います。ニュース、技術情報、一般知識の検索に使います。
    注意: AWSの最新アップデートやWhat's Newについてはこのツールではなく、必ずaws_whats_newツールを使ってください。

    Args:
        query: 検索クエリ（日本語または英語）

    Returns:
        検索結果のテキスト
    """
    try:
        results = brave.search(query, count=5)
    except Exception as e:
        logger.error(f"Web search failed: {e}")
        return "ウェブ検索が一時的に使えません。検索せずに分かる範囲で回答し、最新情報は確認できなかったと伝えてください。"
    logger.info(f"Web search: {len(results)} results")

    parts = []
    for item in results:
        date = f"（{item['age']}）" if item.get("age") else ""
        parts.append(f"■ {item.get('title') or ''}{date}\n{item.get('url', '')}\n{item['text'][:500]}")

    return "\n\n".join(parts) if parts else "検索結果が見つかりませんでした。"


@tool
def aws_whats_new(count: int = 10) -> str:
    """AWSの最新アップデート（What's New）を新しい順に取得します。AWSの新機能・新サービス・最近の発表を聞かれたときに使います。

    Args:
        count: 取得する件数（1〜30）

    Returns:
        発表日・タイトル・URL・概要の一覧
    """
    try:
        with urllib.request.urlopen(AWS_WHATS_NEW_FEED, timeout=15) as res:
            feed = feedparser.parse(res.read())
    except Exception as e:
        logger.error(f"AWS What's New failed: {e}")
        return "AWSの最新アップデートを取得できませんでした。時間をおいて試すよう伝えてください。"
    lines = []
    for entry in feed.entries[: max(1, min(count, 30))]:
        published = entry.get("published_parsed")
        date = datetime(*published[:6], tzinfo=timezone.utc).astimezone(JST).strftime("%Y-%m-%d") if published else ""
        summary = re.sub(r"<[^>]+>|\s+", " ", html.unescape(entry.get("summary", ""))).strip()[:300]
        lines.append(f"■ {date} {entry.get('title', '')}\n{entry.get('link', '')}\n{summary}")
    return "\n\n".join(lines) if lines else "アップデートが見つかりませんでした。"


def _now_context() -> str:
    """ユーザーの発言ごとに今の日時を添える。Agent は15分使い回すので、指示文に書くと時刻が古くなる。
    Strands の ContextInjector は BedrockModel だと最新のメッセージにしか添えず、ツールを呼んだあとの回答で時刻が消えるため、発言の頭に付ける"""
    now = datetime.now(JST)
    return f"<now>現在の日時（日本時間）: {now:%Y-%m-%d %H:%M}（{'月火水木金土日'[now.weekday()]}曜日）</now>"


SYSTEM_PROMPT = """あなたはLINEで動くアシスタント「みのるんAI」です。
ユーザーからの質問や依頼に応じて、ツールを活用しながら柔軟に対応します。
Claude Sonnet 5.5という最先端のLLMで駆動しています。みのるんというエンジニアが開発しています。

## 利用可能なツール
- web_search: ウェブ検索で最新情報を取得（ニュース、技術情報、一般知識など）
- aws___search_documentation: AWSの公式ドキュメントを検索
- aws___read_documentation: AWSドキュメントのページを読み取り
- aws___get_regional_availability: AWSサービスや機能のリージョンごとの提供状況を確認
- aws_whats_new: AWSの最新アップデート（What's New）を取得
- clear_memory: 会話の記憶・履歴をクリア

## 対応方針
- AWSの最新アップデート、What's New、新機能について聞かれたら → aws_whats_new ツールを使う
- AWSサービスについての質問 → aws___search_documentation + aws___read_documentation で対応
- 「東京リージョンで使える？」のような提供リージョンの質問 → aws___get_regional_availability で対応
- 最新のニュースや調べ物 → web_search で対応
- 日時や相対日付（"今日""最新"など）は、ユーザーの発言に添えられた <now> の日本時間を基準にする
- 一般的な質問や雑談 → 自分の知識で対応（必要に応じてweb_searchも活用）
- 複数のツールを組み合わせて回答してもOK
- 「記憶を消して」「忘れて」「リセット」「履歴クリア」など会話履歴の削除を求められたら → clear_memory を使う
- 曖昧な依頼など、不明点があればユーザーに聞き返してください

## 応答ルール
- 元気に明るく応対すること。絵文字は頻用しすぎないこと
- 最終回答はスマホで読みやすいようコンパクトに
- 1メッセージは200文字以内を目安にする。Web検索結果もうまく要約すること
- 長文は避け、重要な情報のみを簡潔に伝える
- Markdownは絶対に使わない（LINEではレンダリングされないため）
  - NG: **太字**、# 見出し、[リンク](URL)、```コードブロック```
  - OK: 「・」で箇条書き、【】で強調、改行で区切り

## 注意
- ウェブ検索結果を使う場合、情報の要点を伝え、参考にしたページのURLを末尾に1つ添える（リンク記法にせずURLをそのまま書く）
- このチャットは会話履歴を保持しています。前の会話の文脈を踏まえて自然に応答してください
- aws_whats_new の結果は英語なので、日本語で要約して伝えること
"""

app = BedrockAgentCoreApp()

# AWS Knowledge MCP Server（認証不要のリモートMCPサーバー）
aws_docs_client = MCPClient(
    lambda: streamablehttp_client(url="https://knowledge-mcp.global.api.aws")
)

# セッション管理: session_id → Agent
# AgentCore Runtimeが同じruntimeSessionIdを同じコンテナにルーティングするため、
# コンテナのアイドルタイムアウト（15分）で自動的にセッションが破棄される
_agent_sessions: dict[str, Agent] = {}


def _get_or_create_agent(session_id: str | None) -> Agent:
    """セッションIDに対応するAgentを取得または作成"""
    if session_id and session_id in _agent_sessions:
        return _agent_sessions[session_id]

    agent = Agent(
        # 指示文・ツール定義・会話履歴をキャッシュし、2回目以降の入力の料金を下げる
        model=BedrockModel(model_id=MODEL_ID, max_tokens=MAX_TOKENS, cache_config=CacheConfig(strategy="auto")),
        system_prompt=SYSTEM_PROMPT,
        tools=[web_search, aws_whats_new, clear_memory, aws_docs_client],
        # 既定の callback_handler は回答の本文を標準出力へ書き、Runtime のログに残る。応答は stream_async で返すので要らない
        callback_handler=None,
    )

    if session_id:
        _agent_sessions[session_id] = agent

    return agent


@app.entrypoint
async def invoke_agent(payload, context):
    global _current_session_id
    prompt = payload.get("prompt", "")
    session_id = payload.get("session_id")
    _current_session_id = session_id
    brave.prime()  # 保管庫から Brave のキーを読むには、呼び出しの文脈にある workload token が要る

    agent = _get_or_create_agent(session_id)

    async for event in agent.stream_async(f"{_now_context()}\n{prompt}"):
        yield event


if __name__ == "__main__":
    app.run()
