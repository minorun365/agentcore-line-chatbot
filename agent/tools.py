"""エージェントの道具。どれも Python の関数で、ここに並べる。"""

from strands import tool

import brave
import browser
import calendars
import deliveries
import history
import knowledge
import mail
import memory
import memos
import notify
import reminders
import wishes

@tool
def web_search(query: str) -> str:
    """ウェブ検索をして、上位の結果（タイトル・URL・本文の抜粋）を返す。最新の情報、お店、天気、ニュースなどに使う。
    答えに使ったときは、参考にしたページのURLを1つ添える。

    Args:
        query: 検索する言葉（日本語でよい）
    """
    parts = []
    for item in brave.search(query, count=5):
        date = f"（{item['age']}）" if item.get("age") else ""
        parts.append(f"■ {item.get('title') or ''}{date}\n{item.get('url', '')}\n{item['text'][:500]}")
    return "\n\n".join(parts) or "検索結果が見つかりませんでした。"


@tool
def read_recent_chat(hours: int = 6) -> str:
    """グループの直近の会話（メンションの無い発言も含む）を読む。「さっきの件」のように会話の流れが要るときだけ使う。

    Args:
        hours: 何時間前までさかのぼるか（最大168＝7日）
    """
    return history.recent_chat(max(1, min(int(hours), 168)))


ALL = [web_search, read_recent_chat, *calendars.ALL, *mail.ALL, *deliveries.ALL, *memos.ALL, *memory.ALL, *knowledge.ALL, *reminders.ALL, *notify.ALL, *browser.ALL, *wishes.ALL]
