"""覚えておく道具。家族に「覚えておいて」と頼まれたこと（お店の定休日、家族の決めごとなど）を控える。

控えは会話の控えと同じ表の別の区画（pk="memo"）。会話の控えと違って自動では消えず、
「忘れて」と頼まれたら delete_memo で消す。
"""

import os
import time
import uuid
from datetime import datetime, timedelta, timezone

import boto3
from boto3.dynamodb.conditions import Key
from strands import tool

JST = timezone(timedelta(hours=9))
CHAT_TABLE = os.environ.get("CHAT_TABLE", "")
MAX_TEXT = 300
MAX_MEMOS = 200

_table = None


def _tbl():
    global _table
    _table = _table or boto3.resource("dynamodb").Table(CHAT_TABLE)
    return _table


def build_item(requester: str, content: str, now_ms: int, memo_id: str) -> dict:
    return {
        "pk": "memo",
        "sk": f"{now_ms:013d}#{memo_id}",
        "id": memo_id,
        "requester": requester.strip() or "家族",
        "text": " ".join(content.split())[:MAX_TEXT],
    }


def format_memos(items: list, keyword: str = "") -> str:
    """メモを新しい順のテキストにする。keyword は空白区切りのどれかを含むものに絞る。"""
    words = [w for w in keyword.split() if w]
    rows = []
    for it in sorted(items, key=lambda i: i["sk"], reverse=True):
        if words and not any(w in it["text"] for w in words):
            continue
        at = datetime.fromtimestamp(int(it["sk"].split("#")[0]) / 1000, JST)
        rows.append(f"・[{it['id']}] {it['text']}（{at.month}/{at.day} {it['requester']}）")
    if not rows:
        return "該当するメモはありません。" if words else "メモはまだありません。"
    return "\n".join(rows)


def _all() -> list:
    items, kwargs = [], {"KeyConditionExpression": Key("pk").eq("memo")}
    while True:
        resp = _tbl().query(**kwargs)
        items.extend(resp["Items"])
        if "LastEvaluatedKey" not in resp:
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


@tool
def save_memo(requester: str, content: str) -> str:
    """「覚えておいて」「メモして」と頼まれたことを控える（お店の定休日、家族の決めごと、物の置き場所など）。

    Args:
        requester: 頼んだ人の呼び名
        content: 覚える内容。あとで読んで分かる1文にする（例: 「◯◯ベーカリーの定休日は水曜」）
    """
    if not content.strip():
        return "覚える内容が空です。"
    if len(_all()) >= MAX_MEMOS:
        return f"メモが上限（{MAX_MEMOS}件）です。古いものを消してから控えてください。"
    item = build_item(requester, content, int(time.time() * 1000), uuid.uuid4().hex[:6])
    _tbl().put_item(Item=item)
    return f"メモしました（メモID: {item['id']}）：{item['text']}"


@tool
def find_memos(keyword: str = "") -> str:
    """控えたメモを読む。以前に覚えたことを聞かれたとき（「◯◯の定休日いつだっけ」「何をメモしてる？」）に使う。

    Args:
        keyword: 絞り込む言葉（空白区切りでどれかを含むもの）。空なら全部
    """
    return format_memos(_all(), keyword)


@tool
def delete_memo(memo_id: str) -> str:
    """メモを消す。「忘れて」「もう要らない」と頼まれたとき、または内容が変わって書き直すときに使う。先に find_memos でメモIDを確かめる。

    Args:
        memo_id: find_memos の結果の [ ] の中のID
    """
    match = [i for i in _all() if i["id"] == memo_id.strip()]
    if not match:
        return f"メモID {memo_id} が見つかりません。"
    _tbl().delete_item(Key={"pk": "memo", "sk": match[0]["sk"]})
    return f"メモを消しました：{match[0]['text']}"


ALL = [save_memo, find_memos, delete_memo]
