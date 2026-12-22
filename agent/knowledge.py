"""家族ノート（Bedrock のマネージド型ナレッジベース）を引く道具。

元の文書は手元の Markdown のフォルダ（家族の呼び名・好み・決まり・店・年表）。取り込みは infra/scripts/knowledge.py。
取り込みは infra/scripts/knowledge.py で行う。
"""

import os

import boto3
from strands import tool

KNOWLEDGE_BASE_ID = os.environ.get("KNOWLEDGE_BASE_ID", "")
RESULTS = 5
TEXT_LIMIT = 700

_client = None


def format_results(results: list) -> str:
    parts = []
    for r in results:
        text = (r.get("content", {}).get("text") or "").strip()
        if text:
            parts.append(text[:TEXT_LIMIT])
    return "\n---\n".join(parts) or "家族ノートには、それに当たる記述が見つかりませんでした。"


@tool
def search_family_notes(query: str) -> str:
    """家族ノートを探す。家族と親族の呼び名や誕生日、食の好みと苦手、帰りの買い物の定番、家の決まり、
    よく行く店やおでかけ先、これまでの出来事を知りたいときに使う。書かれているのは過去のある時点の話なので、
    店の営業や予定のような変わるものは、そのまま今のこととして断定しない。

    Args:
        query: 探したい内容（日本語の自然な文。例: 帰りに頼む買い物の定番）
    """
    global _client
    if not KNOWLEDGE_BASE_ID:
        return "家族ノートがまだ用意されていません。"
    _client = _client or boto3.client("bedrock-agent-runtime")
    res = _client.retrieve(
        knowledgeBaseId=KNOWLEDGE_BASE_ID, retrievalQuery={"text": query[:500]},
        retrievalConfiguration={"managedSearchConfiguration": {"numberOfResults": RESULTS}})
    return format_results(res.get("retrievalResults", []))


ALL = [search_family_notes]
