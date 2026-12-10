"""受付：LINE の Webhook を受け取り、署名を確かめ、会話を控え、メンションなら考える係を起こす。

LINE にはすぐ 200 を返す。考える処理は worker を非同期で起動して任せる。
ログには本文を残さない（種類と件数だけ）。
"""

import base64
import json
import os

import boto3

import shared

WORKER_FUNCTION = os.environ.get("WORKER_FUNCTION", "")
_lambda = None


def strip_self_mention(message: dict) -> str:
    """本文からエージェント宛のメンション（@表示名）を取り除く。"""
    text = message.get("text", "")
    mentionees = [m for m in message.get("mention", {}).get("mentionees", []) if m.get("isSelf")]
    for m in sorted(mentionees, key=lambda m: m["index"], reverse=True):  # 後ろから消して位置ずれを防ぐ
        text = text[: m["index"]] + text[m["index"] + m["length"]:]
    return text.strip()


def is_line_image(message: dict) -> bool:
    """LINE のサーバーに中身がある画像か（外部URLの画像は取り出せないので除く）。"""
    return message.get("type") == "image" and message.get("contentProvider", {}).get("type", "line") == "line"


def is_self_mentioned(message: dict) -> bool:
    return any(m.get("isSelf") for m in message.get("mention", {}).get("mentionees", []))


def classify(event: dict, group_id: str, member_ids) -> str:
    """このイベントをどう扱うか。ignore / talk / mention。"""
    if event.get("type") != "message":
        return "ignore"
    source = event.get("source", {})
    if source.get("type") != "group" or source.get("groupId") != group_id:
        return "ignore"
    if source.get("userId") not in member_ids:
        return "ignore"
    message = event.get("message", {})
    if message.get("type") == "text" and is_self_mentioned(message):
        return "mention"
    return "talk"


UNREGISTERED = "このグループはまだ登録されていないので、お答えできません。管理者がグループIDを設定すると使えるようになります。"


def is_unregistered_group_mention(event: dict, group_id: str, member_ids) -> bool:
    """知っている人が、登録していないグループでエージェントにメンションしたか。"""
    source = event.get("source", {})
    message = event.get("message", {})
    return (event.get("type") == "message" and source.get("type") == "group"
            and source.get("groupId") != group_id and source.get("userId") in member_ids
            and message.get("type") == "text" and is_self_mentioned(message) and bool(event.get("replyToken")))


def handler(event, _context):
    global _lambda
    values = shared.params()
    secret = values.get("line-channel-secret")
    if not secret:
        return {"statusCode": 503, "body": "not configured"}

    raw = event.get("body") or ""
    body = base64.b64decode(raw) if event.get("isBase64Encoded") else raw.encode()
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    if not shared.valid_signature(secret, body, headers.get("x-line-signature", "")):
        return {"statusCode": 401, "body": "bad signature"}

    events = json.loads(body or b"{}").get("events", [])
    group_id = values.get("group-id", "")
    member_ids = set(shared.members(values))
    counts = {"ignore": 0, "talk": 0, "mention": 0}

    for ev in events:
        if not group_id:
            # 初期設定中：グループIDとユーザーIDを拾うため、送り元のIDだけをログに出す（本文は出さない）
            src = ev.get("source", {})
            print(json.dumps({"setup": True, "event": ev.get("type"), "sourceType": src.get("type"),
                              "groupId": src.get("groupId"), "userId": src.get("userId")}))
            continue
        kind = classify(ev, group_id, member_ids)
        counts[kind] += 1
        if kind == "ignore":
            # 反応しなかった理由を追えるよう、送り元のIDだけを残す（本文は出さない）
            src = ev.get("source", {})
            print(json.dumps({"ignored": ev.get("type"), "sourceType": src.get("type"),
                              "knownGroup": src.get("groupId") == group_id, "groupId": src.get("groupId"),
                              "knownUser": src.get("userId") in member_ids, "userId": src.get("userId")}))
            if is_unregistered_group_mention(ev, group_id, member_ids):
                # 黙ったままにしない。応答メッセージなので通数は使わない
                try:
                    shared.line_reply(values["line-channel-access-token"], ev["replyToken"], UNREGISTERED)
                except Exception as e:
                    print(json.dumps({"noticeFailed": type(e).__name__}))
            continue
        message = ev["message"]
        user_id = ev["source"]["userId"]
        text = message.get("text", "") if message.get("type") == "text" else f"[{message.get('type')}]"
        if kind == "mention":
            text = strip_self_mention(message)
        # 画像は「送られた」という印とIDだけ控える。中身はメンションされたときに LINE から取り出す
        media = "image" if is_line_image(message) else ""
        shared.log_chat(kind, user_id, text, ev["timestamp"], message["id"], media=media)
        # メンションの有無にかかわらず、グループの発言は短期記憶へ積む
        shared.remember(user_id, shared.members(values).get(user_id, ""), text, ev["timestamp"])
        if kind == "mention":
            _lambda = _lambda or boto3.client("lambda")
            _lambda.invoke(FunctionName=WORKER_FUNCTION, InvocationType="Event", Payload=json.dumps({
                "text": text, "userId": user_id, "replyToken": ev.get("replyToken"),
                "timestamp": ev["timestamp"], "messageId": message["id"],
                "quotedMessageId": message.get("quotedMessageId"),
            }).encode())

    if group_id:
        print(json.dumps({"received": len(events), **counts}))
    return {"statusCode": 200, "body": "ok"}
