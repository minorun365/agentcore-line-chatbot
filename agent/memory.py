"""長期記憶（AgentCore Memory）。

グループの発言は受付と考える係が短期記憶へ積み（7日で消える）、Memory が好みと事実を抜き出して
長期記憶へ移す。ここでは呼ばれたときに、質問に近い記憶を思い出す。

- /people/{LINEのユーザーID}/preferences … その人の好み
- /family/facts … 家族みんなの事実

会話のあらすじは別の Memory（TALKS_MEMORY_ID）にある。家族まとめての流れを1日ごとに要約したもので、90日で消える。
- /talks/family/line-family-YYYYMMDD/ … その日のあらすじ
"""

import json
import os
import re

import boto3
from strands import tool

import history

MEMORY_ID = os.environ.get("MEMORY_ID", "")
FACTS = "/family/facts"
TALKS_MEMORY_ID = os.environ.get("TALKS_MEMORY_ID", "")
TALKS_PATH = "/talks/family/"
TALKS_TOP_K = 5
TALK_PREFIX = "talk:"  # あらすじのIDに付ける印。忘れるときにどちらの Memory かを見分ける
TOP_K = 4
RECALL_LIMIT = 8

_client = None


def _memory():
    global _client
    _client = _client or boto3.client("bedrock-agentcore")
    return _client


def namespaces(names: dict) -> list:
    """思い出す棚の一覧。(棚, 誰のものか) の組。家族の棚は誰のものでもないので空。"""
    return [(f"/people/{uid}/preferences", name) for uid, name in names.items()] + [(FACTS, "")]


def record_text(raw: str) -> str:
    """好みの記憶は JSON（preference・context・categories）で入っているので、読む文だけ取り出す。"""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return (raw or "").strip()
    if isinstance(data, dict):
        return str(data.get("preference") or data.get("fact") or data.get("text") or raw).strip()
    return (raw or "").strip()


def search(query: str, names: dict) -> list:
    """質問に近い記憶を、棚ごとに引く。{"id", "who", "text"} の一覧を返す。"""
    if not MEMORY_ID or not query.strip():
        return []
    found = []
    for namespace, who in namespaces(names):
        res = _memory().retrieve_memory_records(
            memoryId=MEMORY_ID, namespace=namespace,
            searchCriteria={"searchQuery": query[:500], "topK": TOP_K}, maxResults=TOP_K)
        for rec in res.get("memoryRecordSummaries", []):
            text = record_text(rec.get("content", {}).get("text", ""))
            if text:
                found.append({"id": rec.get("memoryRecordId", ""), "who": who, "text": text})
    return found


def recall(query: str, names: dict) -> list:
    """回答の前に思い出す。失敗しても回答は止めない。"""
    try:
        return [line(m) for m in search(query, names)][:RECALL_LIMIT]
    except Exception as e:  # 本文はログに出さない
        print(json.dumps({"recallFailed": type(e).__name__}))
        return []


def line(m: dict) -> str:
    return f"{m['who']}の好み: {m['text']}" if m["who"] else m["text"]


@tool
def find_memories(query: str) -> str:
    """会話から自動で覚えたこと（好み・家族の事実）を探す。「私の好み覚えてる？」「何を覚えてるの？」と聞かれたとき、
    または「◯◯のことは忘れて」と頼まれて消す相手を確かめるときに使う。

    Args:
        query: 探したい内容（日本語の自然な文。例: 好きな食べ物）
    """
    found = search(query, history.names())
    if not found:
        return "それに当たる記憶は見つかりませんでした。"
    return "\n".join(f"[{m['id']}] {line(m)}" for m in found)


def talk_text(raw: str) -> str:
    """あらすじは2つの形で入っている。区切りごとのものは <topic name="…">…</topic> の並び、
    1日まとめは Markdown（## 見出し、**強調**）。どちらも LINE で読める文へ直す。"""
    text = re.sub(r'<topic\s+name="([^"]*)"\s*>', r"【\1】", raw or "")
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"(?m)^[ \t]*#+[ \t]*(.+?)[ \t]*$", r"【\1】", text)
    text = re.sub(r"(?m)^[ \t]*[-*][ \t]+", "・", text).replace("**", "")
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def talk_day(namespaces: list) -> str:
    """あらすじの棚の名前（…/line-family-YYYYMMDD/）から日付を取り出す。"""
    for ns in namespaces or []:
        m = re.search(r"line-family-(\d{4})(\d{2})(\d{2})", ns)
        if m:
            return f"{int(m.group(2))}/{int(m.group(3))}"
    return ""


def search_talks(query: str) -> list:
    """質問に近いあらすじを引く。{"id", "day", "text"} の一覧を返す。"""
    if not TALKS_MEMORY_ID or not query.strip():
        return []
    res = _memory().retrieve_memory_records(
        memoryId=TALKS_MEMORY_ID, namespacePath=TALKS_PATH,
        searchCriteria={"searchQuery": query[:500], "topK": TALKS_TOP_K}, maxResults=TALKS_TOP_K)
    return pick_talks(res.get("memoryRecordSummaries", []))


def pick_talks(records: list) -> list:
    """同じ日のあらすじは、1日まとめ（FULL_SESSION）があればそれだけにする。無ければ区切りごとのものを並べる。"""
    whole_days = {talk_day(r.get("namespaces")) for r in records if record_type(r) == "FULL_SESSION"}
    found = []
    for rec in records:
        day = talk_day(rec.get("namespaces"))
        if day in whole_days and record_type(rec) != "FULL_SESSION":
            continue
        text = talk_text(rec.get("content", {}).get("text", ""))
        if text:
            found.append({"id": TALK_PREFIX + rec.get("memoryRecordId", ""), "day": day, "text": text})
    return found


def record_type(rec: dict) -> str:
    return (rec.get("metadata") or {}).get("x-amz-agentcore-memory-recordType", {}).get("stringValue", "")


@tool
def find_past_talks(query: str) -> str:
    """グループの過去の会話のあらすじ（1日ごと。90日ぶん）を探す。「先月話してた旅行の件」「前に相談したお店どこだっけ」のように、
    1週間より前の話を聞かれたときに使う。直近7日の話は read_recent_chat のほうが正確。

    Args:
        query: 探したい話題（日本語の自然な文。例: 年末の旅行の行き先）
    """
    found = search_talks(query)
    if not found:
        return "それに当たる過去の会話のあらすじは見つかりませんでした。"
    return "\n\n".join(f"[{t['id']}] {t['day']}のあらすじ\n{t['text']}" for t in found)


@tool
def forget_memory(memory_id: str) -> str:
    """自動で覚えたこと、または過去の会話のあらすじを1件消す。「◯◯のことは忘れて」と頼まれたときに使う。
    先に find_memories か find_past_talks で記憶IDを確かめる。

    Args:
        memory_id: find_memories / find_past_talks の結果の [ ] の中のID（talk: が付いていればそのまま渡す）
    """
    memory_id = memory_id.strip()
    store = TALKS_MEMORY_ID if memory_id.startswith(TALK_PREFIX) else MEMORY_ID
    if not store:
        return "記憶の置き場がまだ用意されていません。"
    _memory().delete_memory_record(memoryId=store, memoryRecordId=memory_id.removeprefix(TALK_PREFIX))
    return "その記憶を消しました。"


ALL = [find_memories, find_past_talks, forget_memory]
