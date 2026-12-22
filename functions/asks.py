"""Claude Code（手元のパソコン）から家族へ質問し、返事を読む窓口。bin/line-ask コマンドが呼ぶ。

  {"action": "ask", "text": "質問"}       … グループへ質問を投稿し、質問IDを返す
  {"action": "replies", "id": "ab12cd"}    … 質問のあとに家族が書いた発言（最大 REPLY_LIMIT 件）を返す
  {"action": "close", "id": "ab12cd"}      … 質問を片付ける（エージェントへ「答え待ち」と見せなくなる）
  {"action": "list"}                       … 答え待ちの質問の一覧

返すのは質問のあと REPLY_WINDOW_HOURS 時間までの家族の発言だけ。それより前の会話は手元へ渡さない。
"""

import time
import uuid
from datetime import datetime

import boto3
from boto3.dynamodb.conditions import Key

import shared

ASK_TTL_SEC = 7 * 24 * 3600  # 会話の控えと同じ7日
REPLY_WINDOW_HOURS = 72
REPLY_LIMIT = 30
_table = None


def table():
    global _table
    _table = _table or boto3.resource("dynamodb").Table(shared.CHAT_TABLE)
    return _table


def public(item: dict) -> dict:
    at = datetime.fromtimestamp(int(item["sk"].split("#")[0]) / 1000, shared.JST)
    return {"id": item["id"], "at": f"{at:%Y-%m-%d %H:%M}", "text": item["text"], "status": item["status"]}


def find(ask_id: str):
    items = table().query(KeyConditionExpression=Key("pk").eq("ask"))["Items"]
    return next((i for i in items if i["id"] == ask_id), None)


def reply_lines(items: list, name_of: dict) -> list:
    """控えの行から、家族の発言（メンションの有無を問わない）だけを時刻つきで返す。"""
    out = []
    for it in items:
        if it["kind"] not in ("talk", "mention"):
            continue
        at = datetime.fromtimestamp(int(it["sk"].split("#")[0]) / 1000, shared.JST)
        text = "（写真）" if it.get("media") == "image" or it["text"] == "[image]" else it["text"]
        out.append({"at": f"{at:%m/%d %H:%M}", "who": name_of.get(it["speaker"], "家族"), "text": text})
    return out[:REPLY_LIMIT]


def handler(event, _context):
    action = event.get("action", "list")
    if action == "ask":
        text = (event.get("text") or "").strip()
        if not text:
            return {"ok": False, "error": "text が空です"}
        values = shared.params()
        group_id = values.get("group-id")
        if not group_id:
            return {"ok": False, "error": "グループIDが未設定です"}
        shared.line_push(values["line-channel-access-token"], group_id, text)
        ts = int(time.time() * 1000)
        ask_id = uuid.uuid4().hex[:6]
        shared.log_chat("post", "claude-code-ask", text, ts, f"ask-{ask_id}")
        table().put_item(Item={"pk": "ask", "sk": f"{ts:013d}#{ask_id}", "id": ask_id, "text": text,
                               "status": "open", "ttl": int(ts / 1000) + ASK_TTL_SEC})
        return {"ok": True, "id": ask_id, "chars": len(text)}
    if action == "list":
        items = table().query(KeyConditionExpression=Key("pk").eq("ask"))["Items"]
        return {"ok": True, "asks": [public(i) for i in items if event.get("all") or i["status"] == "open"]}
    item = find(event.get("id", ""))
    if not item:
        return {"ok": False, "error": f"質問ID {event.get('id')} が見つかりません"}
    if action == "replies":
        since = int(item["sk"].split("#")[0]) + 1
        until = since + REPLY_WINDOW_HOURS * 3600 * 1000
        resp = table().query(KeyConditionExpression="pk = :pk AND sk BETWEEN :a AND :b",
                             ExpressionAttributeValues={":pk": "chat", ":a": f"{since:013d}", ":b": f"{until:013d}~"})
        return {"ok": True, "ask": public(item), "replies": reply_lines(resp["Items"], shared.members(shared.params()))}
    if action == "close":
        table().update_item(Key={"pk": "ask", "sk": item["sk"]}, UpdateExpression="SET #s = :s",
                            ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":s": "closed"})
        return {"ok": True, "closed": public({**item, "status": "closed"})}
    return {"ok": False, "error": f"知らない操作です: {action}"}
