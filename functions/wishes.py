"""要望の控えを手元から扱う窓口。bin/line-wishes コマンドが呼ぶ。

  {"action": "list"}                 … まだ対応していない要望の一覧（all を付けると済んだものも）
  {"action": "done", "id": "ab12cd"} … 要望を対応済みにする
"""

import os
from datetime import datetime, timedelta, timezone

import boto3
from boto3.dynamodb.conditions import Key

JST = timezone(timedelta(hours=9))
CHAT_TABLE = os.environ.get("CHAT_TABLE", "")
_table = None


def public(item: dict) -> dict:
    at = datetime.fromtimestamp(int(item["sk"].split("#")[0]) / 1000, JST)
    return {"id": item["id"], "at": f"{at:%Y-%m-%d %H:%M}", "requester": item["requester"],
            "text": item["text"], "status": item["status"]}


def handler(event, _context):
    global _table
    _table = _table or boto3.resource("dynamodb").Table(CHAT_TABLE)
    items = _table.query(KeyConditionExpression=Key("pk").eq("wish"))["Items"]
    action = event.get("action", "list")
    if action == "list":
        shown = [public(i) for i in items if event.get("all") or i["status"] == "open"]
        return {"ok": True, "wishes": shown}
    if action == "done":
        match = [i for i in items if i["id"] == event.get("id")]
        if not match:
            return {"ok": False, "error": f"要望ID {event.get('id')} が見つかりません"}
        _table.update_item(Key={"pk": "wish", "sk": match[0]["sk"]},
                           UpdateExpression="SET #s = :s", ExpressionAttributeNames={"#s": "status"},
                           ExpressionAttributeValues={":s": "done"})
        return {"ok": True, "done": public({**match[0], "status": "done"})}
    return {"ok": False, "error": f"知らない操作です: {action}"}
