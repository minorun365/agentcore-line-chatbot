"""会話の控え（DynamoDB。7日で消える）を読む。

ふだんの呼び出しでは「エージェント宛の発言と、エージェントの発言」を会話の続きとして渡し、
メンションの無い発言も含めた直近48時間の会話を、指示文の「直近のグループの会話」へ短く添える
（「あの人のやつ」のような前日の話を、道具を呼ばずに読み落とさないため）。
それより前の会話は、道具 read_recent_chat が呼ばれたときにだけ読む。
"""

import base64
import json
import os
import time
from datetime import datetime, timedelta, timezone

import boto3
from boto3.dynamodb.conditions import Key

JST = timezone(timedelta(hours=9))
CHAT_TABLE = os.environ.get("CHAT_TABLE", "")
PREFIX = os.environ.get("PARAM_PREFIX", "/agentcore-line-chatbot")
TURN_WINDOW_HOURS = 12   # 会話の続きとして渡す範囲
TURN_LIMIT = 10
DIGEST_WINDOW_HOURS = 48  # 指示文へ添える直近の会話の範囲
DIGEST_LIMIT = 40         # 添える行数の上限（新しいほうから）
DIGEST_LINE_CHARS = 120   # 1行の長さの上限（返事は長いので切る）

_table = None
_names = None


def _query(since_ms: int) -> list:
    global _table
    _table = _table or boto3.resource("dynamodb").Table(CHAT_TABLE)
    items, kwargs = [], {"KeyConditionExpression": Key("pk").eq("chat") & Key("sk").gte(f"{since_ms:013d}")}
    while True:
        resp = _table.query(**kwargs)
        items.extend(resp["Items"])
        if "LastEvaluatedKey" not in resp:
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def names() -> dict:
    """LINE のユーザーID → 呼び名。"""
    global _names
    if _names is None:
        value = boto3.client("ssm").get_parameter(Name=f"{PREFIX}/members")["Parameter"]["Value"]
        _names = json.loads(value)
    return _names


def image_blocks(images: list) -> list:
    """考える係が添えた画像（format と base64）を、Strands の画像の部品へ直す。"""
    return [{"image": {"format": img["format"], "source": {"bytes": base64.b64decode(img["data"])}}} for img in images]


def to_messages(items: list, name_of: dict, exclude_message_id=None, history_images=None) -> list:
    """控えを Strands の会話履歴（user / assistant が交互）へ直す。
    history_images（メンションのメッセージID → 画像）があれば、その写真を当時の発言へ戻す。"""
    history_images = history_images or {}
    messages = []
    for it in items:
        if it["kind"] == "talk" or (exclude_message_id and it["sk"].endswith(f"#{exclude_message_id}")):
            continue
        images = []
        if it["kind"] == "mention":
            role, text = "user", f"{name_of.get(it['speaker'], '家族')}: {it['text']}"
            images = history_images.get(it["sk"].split("#", 1)[1]) or []
            if images:
                text += f"\n（この発言には写真{len(images)}枚が添えられていた）"
        else:  # bot（返事）と post（Claude Code からの連絡・リマインド）はエージェント側の発言
            role, text = "assistant", it["text"]
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"][0]["text"] += "\n" + text
            messages[-1]["content"].extend(image_blocks(images))
        else:
            messages.append({"role": role, "content": [{"text": text}, *image_blocks(images)]})
    while messages and messages[0]["role"] != "user":
        messages.pop(0)
    while messages and messages[-1]["role"] != "assistant":  # 今回の質問は別に渡すので、履歴は assistant で終える
        messages.pop()
    return messages


ASK_SPEAKER = "claude-code-ask"  # functions/asks.py が控えに書く発言者


def _line(it: dict, name_of: dict) -> str:
    at = datetime.fromtimestamp(int(it["sk"].split("#")[0]) / 1000, JST)
    if it["kind"] == "post" and it["speaker"] == ASK_SPEAKER:
        who = "Claude（Claude Code からの質問）"
    else:
        who = "Claude" if it["kind"] in ("bot", "post") else name_of.get(it["speaker"], "家族")
    text = "（写真）" if it.get("media") == "image" or it["text"] == "[image]" else it["text"]
    return f"{at:%m/%d %H:%M} {who}: {text}"


def digest(items: list, name_of: dict, exclude_message_id=None) -> str:
    """直近の会話を、時刻と発言者つきの短い行にする（今回の質問は除く）。"""
    lines = []
    for it in items:
        if exclude_message_id and it["sk"].endswith(f"#{exclude_message_id}"):
            continue
        line = " ".join(_line(it, name_of).split())
        lines.append(line if len(line) <= DIGEST_LINE_CHARS else line[:DIGEST_LINE_CHARS] + "…")
    return "\n".join(lines[-DIGEST_LIMIT:])


def recent_context(exclude_message_id=None, history_images=None) -> tuple:
    """(会話の続きとして渡す履歴, 指示文へ添える直近の会話) を、控えを1回読んで作る。"""
    now = time.time()
    items = _query(int((now - DIGEST_WINDOW_HOURS * 3600) * 1000))
    turn_since = f"{int((now - TURN_WINDOW_HOURS * 3600) * 1000):013d}"
    turns = [it for it in items if it["kind"] != "talk" and it["sk"] >= turn_since][-TURN_LIMIT:]
    name_of = names()
    return to_messages(turns, name_of, exclude_message_id, history_images), digest(items, name_of, exclude_message_id)


def recent_chat(hours: int) -> str:
    """グループの直近の会話を、時刻と発言者つきのテキストで返す。"""
    name_of = names()
    lines = []
    for it in _query(int((time.time() - hours * 3600) * 1000)):
        lines.append(_line(it, name_of))
    return "\n".join(lines) or "（この時間の会話の控えはありません）"
