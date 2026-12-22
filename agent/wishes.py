"""機能の要望。家族に頼まれたのに今の道具ではできないことを控える。

控えは会話の控えと同じ表の別の区画（pk="wish"）。手元の `bin/line-wishes` コマンドが一覧と完了を扱う。
"""

import os
import time
import uuid

import boto3
from strands import tool

CHAT_TABLE = os.environ.get("CHAT_TABLE", "")
KEEP_SEC = 180 * 24 * 3600

_table = None


def build_item(requester: str, request: str, now_ms: int, wish_id: str) -> dict:
    return {
        "pk": "wish",
        "sk": f"{now_ms:013d}#{wish_id}",
        "id": wish_id,
        "requester": requester.strip() or "家族",
        "text": request.strip()[:1000],
        "status": "open",
        "ttl": int(now_ms / 1000) + KEEP_SEC,
    }


@tool
def request_feature(requester: str, request: str) -> str:
    """今の道具ではできない頼まれごとを、機能追加の要望として控える。

    使うのは「道具が足りなくてできない」ときと、家族が「要望を出して」「バグ修正としてあげて」と
    はっきり頼んだとき（エージェント自身の答え方の誤りの報告も含む）。
    調べて分からなかった・一時的に失敗した、というだけのときには使わない。

    Args:
        requester: 頼んだ人の呼び名
        request: やりたかったこと。どんな場面で何をしてほしいのかが分かるように書く
    """
    global _table
    if not request.strip():
        return "要望の内容が空です。"
    _table = _table or boto3.resource("dynamodb").Table(CHAT_TABLE)
    item = build_item(requester, request, int(time.time() * 1000), uuid.uuid4().hex[:6])
    _table.put_item(Item=item)
    return f"要望として控えました（要望ID: {item['id']}）。"


ALL = [request_feature]
