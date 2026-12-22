"""考える係：エージェント（AgentCore Runtime）を呼び、答えを1通だけグループへ返す。

Webhook 受信から REPLY_WINDOW_SEC 以内なら、通数に数えない応答メッセージで返す。
間に合わなければプッシュメッセージに切り替える（届く人数ぶん数える）。
"""

import base64
import json
import os
import time
from datetime import datetime, timedelta, timezone

import boto3
from botocore.config import Config

import shared

JST = timezone(timedelta(hours=9))
RUNTIME_ARN = os.environ.get("RUNTIME_ARN", "")
AGENT_BUILD = os.environ.get("AGENT_BUILD", "")  # エージェントの中身の印。載せ替えると変わる
REPLY_WINDOW_SEC = 50  # 応答トークンの期限は1分。送信の往復を見込んで手前で切る
SORRY = "ごめんなさい、うまく答えられませんでした。もう一度お願いします。"
IMAGE_WINDOW_SEC = 15 * 60  # メンションの直前この時間に送られた画像を「これ」とみなして添える
IMAGE_LIMIT = 4  # 今回の写真と、前のメンションに添えた写真を合わせた上限
HISTORY_IMAGE_WINDOW_SEC = 12 * 3600  # エージェントが会話の続きとして読む範囲（agent/history.py）と揃える
REFERENCE_WINDOW_SEC = 48 * 3600  # 写真を言葉で指したときにさかのぼる範囲（指示文の「直近のグループの会話」と揃える）
# メンションの文がこれらを含み、直前15分に写真が無ければ、さかのぼって写真を探す（要望 e29851）
PHOTO_WORDS = ("写真", "画像", "スクショ", "スクリーンショット", "写メ", "チラシ", "プリント")
HONORIFICS = ("さん", "ちゃん", "くん")
IMAGE_FORMATS = {"image/jpeg": "jpeg", "image/png": "png", "image/gif": "gif", "image/webp": "webp"}

_agentcore = None


def session_id(group_id: str) -> str:
    """会話ID（33文字以上）。同じIDは同じ実行環境へ届き、載せ替え後も古いコードのまま動き続ける。
    そこでエージェントの中身の印を含め、デプロイのたびに新しい実行環境へ切り替える。"""
    return f"agentcore-line-chatbot-{AGENT_BUILD}-{group_id}"


def ask_agent(payload: dict, group_id: str) -> str:
    global _agentcore
    _agentcore = _agentcore or boto3.client("bedrock-agentcore", config=Config(read_timeout=280, retries={"max_attempts": 1}))
    resp = _agentcore.invoke_agent_runtime(
        agentRuntimeArn=RUNTIME_ARN,
        runtimeSessionId=session_id(group_id),
        payload=json.dumps(payload).encode(),
    )
    return json.loads(resp["response"].read())["text"]


def image_ids(event: dict, recent=shared.recent_image_ids) -> list:
    """エージェントへ添える画像。引用した画像があればそれ、無ければ直前に送られた画像。"""
    if event.get("quotedMessageId"):
        return [event["quotedMessageId"]]
    try:
        return recent(event["timestamp"], IMAGE_WINDOW_SEC, IMAGE_LIMIT)
    except Exception as e:
        print(json.dumps({"imageLookupFailed": type(e).__name__}))
        return []


def _stem(name: str) -> str:
    """呼び名から敬称を外す（「はなこさん」→「はなこ」）。発言の「はなこの画像」と突き合わせるため。"""
    for h in HONORIFICS:
        if name.endswith(h) and len(name) > len(h):
            return name[: -len(h)]
    return name


def referenced_images(event: dict, names: dict, recent=shared.recent_images) -> tuple:
    """「はなこの画像」のように、15分より前に送られた写真を言葉で指したとき、直近48時間の写真から選ぶ。
    名前が出ていればその人の写真を優先し、新しいほうから IMAGE_LIMIT 枚。(IDの一覧, ID→「送った時刻と人」) を返す。"""
    text = event.get("text", "")
    if not any(w in text for w in PHOTO_WORDS):
        return [], {}
    try:
        items = recent(event["timestamp"] - REFERENCE_WINDOW_SEC * 1000, event["timestamp"])
    except Exception as e:
        print(json.dumps({"referencedLookupFailed": type(e).__name__}))
        return [], {}
    named = {uid for uid, name in names.items() if _stem(name) and _stem(name) in text}
    picked = ([it for it in items if it["speaker"] in named] or items)[-IMAGE_LIMIT:]
    labels = {}
    for it in picked:
        at = datetime.fromtimestamp(it["ts"] / 1000, JST)
        labels[it["id"]] = f"{at:%m/%d %H:%M} {names.get(it['speaker'], '家族')}が送った写真"
    return [it["id"] for it in picked], labels


def history_image_ids(event: dict, current: list, recent=shared.recent_mention_images) -> dict:
    """前のメンションに添えた写真のID。新しいメンションから順に、今回の写真と合わせて IMAGE_LIMIT 枚まで。
    続きの質問（「ブユじゃないの？」など）でも、エージェントが同じ写真を見直せるようにする。"""
    budget = IMAGE_LIMIT - len(current)
    if budget <= 0:
        return {}
    try:
        pairs = recent(event["timestamp"] - HISTORY_IMAGE_WINDOW_SEC * 1000, event["timestamp"])
    except Exception as e:
        print(json.dumps({"historyImageLookupFailed": type(e).__name__}))
        return {}
    picked = {}
    for mention_id, ids in reversed(pairs):
        if mention_id == event["messageId"]:
            continue
        take = [i for i in ids if i not in current][-budget:]
        if take:
            picked[mention_id] = take
            budget -= len(take)
        if budget <= 0:
            break
    return picked


def fetch_images(token: str, ids: list, fetch=shared.line_content, labels=None) -> list:
    """画像を LINE から取り出して、エージェントへ渡す形にする。取り出せないもの（文の引用・期限切れ・大きすぎ）は飛ばす。
    labels（ID→説明）があれば、その写真の説明を label に添える。"""
    images = []
    for mid in ids:
        try:
            data, content_type = fetch(token, mid)
        except Exception as e:
            print(json.dumps({"imageFetchFailed": type(e).__name__}))
            continue
        fmt = IMAGE_FORMATS.get(content_type.split(";")[0].strip().lower())
        if not fmt or len(data) > shared.IMAGE_MAX_BYTES:
            print(json.dumps({"imageSkipped": content_type, "bytes": len(data)}))
            continue
        image = {"format": fmt, "data": base64.b64encode(data).decode()}
        if labels and labels.get(mid):
            image["label"] = labels[mid]
        images.append(image)
    return images


def deliver(token: str, group_id: str, reply_token, received_ms: int, text: str, now=time.time) -> str:
    """答えを届ける。使った方法（reply / push）を返す。"""
    if reply_token and now() - received_ms / 1000 < REPLY_WINDOW_SEC:
        try:
            shared.line_reply(token, reply_token, text)
            return "reply"
        except Exception as e:  # 期限切れ・使用済みなど。プッシュで届け直す
            print(json.dumps({"replyFailed": type(e).__name__}))
    shared.line_push(token, group_id, text)
    return "push"


def handler(event, _context):
    values = shared.params()
    group_id = values["group-id"]
    speaker = shared.members(values).get(event["userId"], "")
    started = time.time()
    token = values["line-channel-access-token"]
    current = image_ids(event)
    labels = {}
    if not current:  # 直前15分に写真が無くても、「はなこの画像」のように指していれば、さかのぼって探す
        current, labels = referenced_images(event, shared.members(values))
    images = fetch_images(token, current, labels=labels)
    if images:
        try:  # 次のメンションで履歴へ戻せるよう、添えた写真のIDだけ控える
            shared.mark_mention_images(event["timestamp"], event["messageId"], current)
        except Exception as e:
            print(json.dumps({"markImagesFailed": type(e).__name__}))
    earlier = {}
    for mention_id, ids in history_image_ids(event, current).items():
        fetched = fetch_images(token, ids)
        if fetched:
            earlier[mention_id] = fetched
    try:
        answer = ask_agent({"prompt": event["text"], "speaker": speaker, "userId": event["userId"],
                            "messageId": event["messageId"],
                            "images": images, "historyImages": earlier}, group_id)
    except Exception as e:
        print(json.dumps({"agentFailed": type(e).__name__, "detail": str(e)[:300]}))
        answer = SORRY
    how = deliver(values["line-channel-access-token"], group_id, event.get("replyToken"), event["timestamp"], answer)
    shared.log_chat("bot", "bot", answer, int(time.time() * 1000), f"reply-{event['messageId']}")
    if answer != SORRY:  # 返事も同じ人の会話として短期記憶へ積む（好みと事実の抜き出しに文脈が要る）
        shared.remember(event["userId"], "", answer, int(time.time() * 1000), role="ASSISTANT")
    print(json.dumps({"answered": how, "agentSec": round(time.time() - started, 1), "chars": len(answer),
                      "images": len(images), "referencedImages": len(labels), "historyImages": sum(len(v) for v in earlier.values())}))
    return {"delivered": how}
