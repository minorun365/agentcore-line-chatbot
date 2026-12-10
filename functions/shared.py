"""受付・考える係・投稿係が共通で使う部品（設定の読み込み、LINE への送信、会話の控え）。

外部ライブラリを使わない（Lambda の Python に入っている boto3 と標準ライブラリだけ）。
"""

import base64
import datetime
import hashlib
import hmac
import json
import os
import re
import time
import urllib.error
import urllib.request

import boto3

PREFIX = os.environ.get("PARAM_PREFIX", "/agentcore-line-chatbot")
CHAT_TABLE = os.environ.get("CHAT_TABLE", "")
CHAT_TTL_SEC = 7 * 24 * 3600  # 会話の控えは7日で消す（短期記憶の7日にそろえた）
PARAM_CACHE_SEC = 60  # 設定を入れ直した直後に古い値で動く時間を短くする
LINE_TEXT_LIMIT = 5000
IMAGE_MAX_BYTES = 3_750_000  # Bedrock が1枚で受け付ける上限
MEMORY_ID = os.environ.get("MEMORY_ID", "")  # AgentCore Memory。空なら記憶へ積まない
TALKS_MEMORY_ID = os.environ.get("TALKS_MEMORY_ID", "")  # 会話のあらすじ用の Memory。空なら積まない
TALKS_ACTOR = "family"  # あらすじは家族まとめて1つの流れにする（人ごとに分けると、やり取りが切れる）
MEMORY_TEXT_LIMIT = 2000
# 記憶へ積まない発言（暗証番号などを長期記憶に残さない）
SECRET_WORDS = ("暗証番号", "パスワード", "パスコード", "セキュリティコード", "認証コード", "ワンタイム", "password")
_URL = re.compile(r"https?://\S+")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE = re.compile(r"(?<![\d-])(?:\+81[-\s]?\d{1,4}|0\d{1,4})[-\s]?\d{1,4}[-\s]?\d{3,4}(?![\d-])")
_CODE = re.compile(r"(?<![A-Za-z0-9])(?=[A-Za-z0-9-]*\d)(?=[A-Za-z0-9-]*[A-Za-z])[A-Za-z0-9-]{10,}(?![A-Za-z0-9])")  # ギフトコードなど
JST = datetime.timezone(datetime.timedelta(hours=9))

_ssm = None
_ddb = None
_memory = None
_cache = {"at": 0.0, "values": {}}


def params() -> dict:
    """SSM パラメータストアの設定を読む（5分キャッシュ。設定を変えても再デプロイ不要）。"""
    global _ssm
    if time.time() - _cache["at"] < PARAM_CACHE_SEC and _cache["values"]:
        return _cache["values"]
    _ssm = _ssm or boto3.client("ssm")
    values, token = {}, None
    while True:
        kwargs = {"Path": PREFIX, "WithDecryption": True}
        if token:
            kwargs["NextToken"] = token
        resp = _ssm.get_parameters_by_path(**kwargs)
        for p in resp["Parameters"]:
            values[p["Name"].rsplit("/", 1)[-1]] = p["Value"]
        token = resp.get("NextToken")
        if not token:
            break
    _cache.update(at=time.time(), values=values)
    return values


def members(values: dict) -> dict:
    """LINE のユーザーID → 呼び名（例 {"Uxxxx": "パパ"}）。"""
    return json.loads(values.get("members", "{}"))


def valid_signature(secret: str, body: bytes, signature: str) -> bool:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).digest()
    return hmac.compare_digest(base64.b64encode(digest).decode(), signature or "")


def _line_post(path: str, token: str, payload: dict) -> None:
    req = urllib.request.Request(
        "https://api.line.me" + path,
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        resp.read()


def _text_message(text: str) -> list:
    return [{"type": "text", "text": text.strip()[:LINE_TEXT_LIMIT]}]


def line_reply(token: str, reply_token: str, text: str) -> None:
    """応答メッセージ（通数に数えない。Webhook 受信から1分以内・1回だけ）。"""
    _line_post("/v2/bot/message/reply", token, {"replyToken": reply_token, "messages": _text_message(text)})


def line_push(token: str, to: str, text: str) -> None:
    """プッシュメッセージ（届く人数ぶん通数に数える）。"""
    _line_post("/v2/bot/message/push", token, {"to": to, "messages": _text_message(text)})


def line_content(token: str, message_id: str) -> tuple:
    """家族が送った画像の中身を LINE から取り出す（保存はしない）。(bytes, Content-Type) を返す。"""
    req = urllib.request.Request(
        f"https://api-data.line.me/v2/bot/message/{message_id}/content",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.read(IMAGE_MAX_BYTES + 1), resp.headers.get("Content-Type", "")


def log_chat(kind: str, speaker: str, text: str, ts_ms: int, message_id: str, media: str = "") -> None:
    """グループの会話を控える。kind は mention / talk / bot / post。media は画像なら "image"（中身は控えない）。"""
    global _ddb
    _ddb = _ddb or boto3.resource("dynamodb")
    item = {
        "pk": "chat",
        "sk": f"{ts_ms:013d}#{message_id}",
        "kind": kind,
        "speaker": speaker,
        "text": text,
        "ttl": int(ts_ms / 1000) + CHAT_TTL_SEC,
    }
    if media:
        item["media"] = media
    _ddb.Table(CHAT_TABLE).put_item(Item=item)


def recent_image_ids(before_ms: int, window_sec: int, limit: int) -> list:
    """メンションの直前 window_sec 秒に送られた画像のメッセージIDを、古い順に最大 limit 件返す。"""
    global _ddb
    _ddb = _ddb or boto3.resource("dynamodb")
    since = before_ms - window_sec * 1000
    resp = _ddb.Table(CHAT_TABLE).query(
        KeyConditionExpression="pk = :pk AND sk BETWEEN :a AND :b",
        ExpressionAttributeValues={":pk": "chat", ":a": f"{since:013d}", ":b": f"{before_ms:013d}~"},
    )
    ids = [it["sk"].split("#", 1)[1] for it in resp["Items"] if it.get("media") == "image"]
    return ids[-limit:]


def recent_images(since_ms: int, before_ms: int) -> list:
    """since_ms から before_ms までに送られた画像を、{id, speaker, ts} で古い順に返す（中身は控えていない）。"""
    global _ddb
    _ddb = _ddb or boto3.resource("dynamodb")
    items, kwargs = [], {
        "KeyConditionExpression": "pk = :pk AND sk BETWEEN :a AND :b",
        "ExpressionAttributeValues": {":pk": "chat", ":a": f"{since_ms:013d}", ":b": f"{before_ms:013d}~"},
    }
    while True:
        resp = _ddb.Table(CHAT_TABLE).query(**kwargs)
        items.extend(resp["Items"])
        if "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    return [{"id": it["sk"].split("#", 1)[1], "speaker": it.get("speaker", ""), "ts": int(it["sk"].split("#")[0])}
            for it in items if it.get("media") == "image"]


def mark_mention_images(ts_ms: int, message_id: str, image_ids: list) -> None:
    """メンションに添えた画像のメッセージIDを、そのメンションの控えに書き足す（中身は控えない）。
    次のメンションで、会話の履歴へ同じ写真を戻すのに使う。"""
    global _ddb
    _ddb = _ddb or boto3.resource("dynamodb")
    _ddb.Table(CHAT_TABLE).update_item(
        Key={"pk": "chat", "sk": f"{ts_ms:013d}#{message_id}"},
        UpdateExpression="SET images = :ids", ExpressionAttributeValues={":ids": list(image_ids)},
    )


def recent_mention_images(since_ms: int, before_ms: int) -> list:
    """since_ms から before_ms の手前までのメンションのうち、画像を添えたものを
    (メンションのメッセージID, 画像のメッセージIDの一覧) で古い順に返す。"""
    global _ddb
    _ddb = _ddb or boto3.resource("dynamodb")
    items, kwargs = [], {
        "KeyConditionExpression": "pk = :pk AND sk BETWEEN :a AND :b",
        "ExpressionAttributeValues": {":pk": "chat", ":a": f"{since_ms:013d}", ":b": f"{before_ms - 1:013d}~"},
    }
    while True:
        resp = _ddb.Table(CHAT_TABLE).query(**kwargs)
        items.extend(resp["Items"])
        if "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    return [(it["sk"].split("#", 1)[1], list(it["images"]))
            for it in items if it.get("kind") == "mention" and it.get("images")]


def memory_text(text: str):
    """記憶へ積む文にする。積まないもの（空・写真などの印・暗証番号の話）は None。URL・メール・電話番号・コードは伏せる。"""
    text = (text or "").strip()
    if not text or (text.startswith("[") and text.endswith("]")):
        return None
    if any(word in text.lower() for word in SECRET_WORDS):
        return None
    text = _URL.sub("[URL]", text)
    text = _EMAIL.sub("[メールアドレス]", text)
    text = _PHONE.sub("[電話番号]", text)
    text = _CODE.sub("[コード]", text)
    return text[:MEMORY_TEXT_LIMIT]


def memory_session(ts_ms: int) -> str:
    """記憶の会話のまとまり。日本時間の1日ごと。"""
    day = datetime.datetime.fromtimestamp(ts_ms / 1000, JST)
    return f"line-family-{day:%Y%m%d}"


def memory_targets(actor: str) -> list:
    """積み先の一覧。(Memory の ID, 誰の流れか) の組。"""
    targets = [(MEMORY_ID, actor)] if MEMORY_ID else []
    if TALKS_MEMORY_ID:
        targets.append((TALKS_MEMORY_ID, TALKS_ACTOR))
    return targets


def remember(actor: str, name: str, text: str, ts_ms: int, role: str = "USER") -> bool:
    """グループの発言を AgentCore Memory の短期記憶へ積む（7日で消える）。積めなくても返事は止めない。
    積み先は2つ。話した人ごとの流れ（好みと事実を抜き出す）と、家族まとめての流れ（1日ごとのあらすじを作る。90日で消える）。"""
    global _memory
    body = memory_text(text)
    if not actor or body is None:
        return False
    stored = False
    for memory_id, actor_id in memory_targets(actor):
        try:
            _memory = _memory or boto3.client("bedrock-agentcore")
            _memory.create_event(
                memoryId=memory_id, actorId=actor_id, sessionId=memory_session(ts_ms),
                eventTimestamp=datetime.datetime.fromtimestamp(ts_ms / 1000, datetime.timezone.utc),
                payload=[{"conversational": {"content": {"text": f"{name}: {body}" if name else body}, "role": role}}],
            )
            stored = True
        except Exception as e:  # 本文はログに出さない
            print(json.dumps({"rememberFailed": type(e).__name__, "talks": memory_id == TALKS_MEMORY_ID}))
    return stored
