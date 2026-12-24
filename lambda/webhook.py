import datetime
import hashlib
import json
import logging
import os
import time

import boto3
from linebot.v3 import WebhookParser
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    ApiClient,
    Configuration,
    MessagingApi,
    PushMessageRequest,
    ReplyMessageRequest,
    ShowLoadingAnimationRequest,
    TextMessage,
)
from linebot.v3.webhooks import MessageEvent, TextMessageContent

logger = logging.getLogger()
logger.setLevel(logging.INFO)

LINE_CHANNEL_SECRET = os.environ["LINE_CHANNEL_SECRET"]
LINE_CHANNEL_ACCESS_TOKEN = os.environ["LINE_CHANNEL_ACCESS_TOKEN"]
AGENTCORE_RUNTIME_ARN = os.environ["AGENTCORE_RUNTIME_ARN"]
# 障害対応中に入れる。値があればエージェントを呼ばず、この文面だけを返す（空なら通常動作）
MAINTENANCE_MESSAGE = os.environ.get("MAINTENANCE_MESSAGE", "").strip()
# エージェントの中身の印。CDK がエージェントのフォルダから作る。会話IDに混ぜて、デプロイのたびに新しい実行環境へ切り替える
AGENT_BUILD = os.environ.get("AGENT_BUILD", "")
# 応答メッセージ（通数に数えない）で返せる時間の目安。応答トークンは受信から約1分で切れるので、余裕を見て50秒にする
REPLY_WINDOW_MS = 50_000

USAGE_TABLE = os.environ["USAGE_TABLE"]
DAILY_LIMIT_PER_USER = int(os.environ["DAILY_LIMIT_PER_USER"])
DAILY_LIMIT_ALL = int(os.environ["DAILY_LIMIT_ALL"])
LIMIT_MESSAGE = "今日お答えできる回数の上限になりました。また明日話しかけてください。"
JST = datetime.timezone(datetime.timedelta(hours=9))

parser = WebhookParser(LINE_CHANNEL_SECRET)
line_config = Configuration(access_token=LINE_CHANNEL_ACCESS_TOKEN)

agentcore_client = boto3.client("bedrock-agentcore", region_name="us-east-1")
dynamodb = boto3.client("dynamodb")

# キーはエージェントのツール名。AWS Knowledge MCP Server のツールは aws___ が頭に付く
TOOL_STATUS_MAP = {
    "web_search": "ウェブ検索しています...",
    "aws_whats_new": "AWSの最新アップデートを確認しています...",
    "aws___search_documentation": "AWSドキュメントを検索しています...",
    "aws___read_documentation": "AWSドキュメントを読んでいます...",
    "aws___get_regional_availability": "AWSのリージョン対応状況を調べています...",
    "aws___list_regions": "AWSのリージョン一覧を確認しています...",
    "clear_memory": "会話の記憶をクリアしました！",
}


def _count_up(key: str) -> int:
    """回数を1つ増やし、増やしたあとの値を返す（行は3日で消える）"""
    response = dynamodb.update_item(
        TableName=USAGE_TABLE,
        Key={"pk": {"S": key}},
        UpdateExpression="ADD used :one SET expires = if_not_exists(expires, :expires)",
        ExpressionAttributeValues={
            ":one": {"N": "1"},
            ":expires": {"N": str(int(time.time()) + 3 * 24 * 3600)},
        },
        ReturnValues="UPDATED_NEW",
    )
    return int(response["Attributes"]["used"]["N"])


def take_turn(who: str) -> bool:
    """今日もう1回エージェントを呼んでよいか。1人の分を先に数え、超えた人の分は全体の回数に入れない"""
    day = datetime.datetime.now(JST).strftime("%Y-%m-%d")
    who_hash = hashlib.sha256(who.encode()).hexdigest()[:16]
    if _count_up(f"{day}#{who_hash}") > DAILY_LIMIT_PER_USER:
        return False
    return _count_up(f"{day}#all") <= DAILY_LIMIT_ALL


def show_loading(user_id: str) -> None:
    """1対1チャットでLINE公式ローディングアニメーションを表示"""
    try:
        with ApiClient(line_config) as api_client:
            api = MessagingApi(api_client)
            api.show_loading_animation(
                ShowLoadingAnimationRequest(chat_id=user_id, loading_seconds=60)
            )
    except Exception as e:
        logger.warning(f"Loading animation failed: {e}")


def send_push_message(reply_to: str, text: str) -> None:
    """LINE Push Messageを送信する（user_id または group_id を指定）"""
    if not text.strip():
        return
    with ApiClient(line_config) as api_client:
        api = MessagingApi(api_client)
        api.push_message(
            PushMessageRequest(
                to=reply_to,
                messages=[TextMessage(text=text.strip())],
            )
        )


def send_reply_or_push(
    reply_token: str | None, received_ms: int | None, reply_to: str, text: str
) -> None:
    """応答メッセージ（通数にカウントされない）で返し、間に合わないか失敗したらPushで送る。

    応答トークンは1回しか使えず、受信から約1分で切れる。received_ms（LINE が付けた受信時刻）から
    REPLY_WINDOW_MS を過ぎていたら、最初から Push にする。received_ms が無いときは応答メッセージを試す。"""
    if not text.strip():
        return
    in_time = received_ms is None or time.time() * 1000 - received_ms < REPLY_WINDOW_MS
    if reply_token and in_time:
        try:
            with ApiClient(line_config) as api_client:
                MessagingApi(api_client).reply_message(
                    ReplyMessageRequest(
                        reply_token=reply_token,
                        messages=[TextMessage(text=text.strip())],
                    )
                )
            return
        except Exception as e:
            logger.warning(f"Reply failed, falling back to push: {e}")
    send_push_message(reply_to, text)


def process_sse_stream(
    reply_to: str, response, reply_token: str | None = None, received_ms: int | None = None
) -> None:
    """AgentCore RuntimeのSSEストリームを読み取り、LINE Push Messageに変換して送信する

    AgentCore Runtimeは2種類のSSEイベントを返す:
    - パターンA: Bedrock Converse Stream形式 (JSON辞書) → これを使う
      例: {"event": {"contentBlockDelta": {"delta": {"text": "こ"}}}}
    - パターンB: Strands Agent生イベントのPython repr (JSON文字列) → 無視する
      例: "{'data': 'こ', 'agent': <Agent object>...}"

    LINE月間メッセージ上限を節約するため、テキストは最終ブロックのみ送信する。
    ツール実行ステータスだけリアルタイムで通知する。最終ブロックは、受信から50秒以内なら
    応答メッセージ（通数にカウントされない）で返す。
    """
    text_buffer = ""
    last_text_block = ""
    last_send_time = 0.0
    MIN_SEND_INTERVAL = 1.0  # 最低送信間隔（秒）

    def throttled_send(text: str) -> None:
        """レート制限を回避するため、最低間隔を空けてからPush Messageを送信する"""
        nonlocal last_send_time
        elapsed = time.time() - last_send_time
        if elapsed < MIN_SEND_INTERVAL:
            time.sleep(MIN_SEND_INTERVAL - elapsed)
        # 途中経過の Push が失敗しても（月の通数の上限など）、回答は応答メッセージで返せるので止めない
        try:
            send_push_message(reply_to, text)
        except Exception as e:
            logger.warning(f"Status push failed: {e}")
        last_send_time = time.time()

    try:
        for line in response["response"].iter_lines(chunk_size=64):
            if not line:
                continue
            line_str = line.decode("utf-8")

            if not line_str.startswith("data: "):
                continue
            data_str = line_str[6:]

            if data_str.strip() == "[DONE]":
                break

            try:
                event = json.loads(data_str)
            except json.JSONDecodeError:
                logger.warning(f"Failed to parse SSE data ({len(data_str)} chars)")
                continue

            # パターンB（文字列）は無視: パターンAに同じ情報が含まれている
            if not isinstance(event, dict):
                continue

            # Bedrock Converse Stream形式: {"event": {...}}
            inner_event = event.get("event")
            if not isinstance(inner_event, dict):
                # ライフサイクルイベント (init_event_loop, start等) やmessageは無視
                continue

            # テキストチャンク: {"event": {"contentBlockDelta": {"delta": {"text": "..."}}}}
            content_block_delta = inner_event.get("contentBlockDelta")
            if content_block_delta:
                delta = content_block_delta.get("delta", {})
                text = delta.get("text", "")
                if text:
                    text_buffer += text
                continue

            # ツール使用開始: ステータスメッセージをリアルタイム送信
            content_block_start = inner_event.get("contentBlockStart")
            if content_block_start:
                start = content_block_start.get("start", {})
                tool_use = start.get("toolUse", {})
                if tool_use:
                    # ツール前のテキストは途中応答なので捨てる
                    text_buffer = ""
                    tool_name = tool_use.get("name", "unknown")
                    logger.info(f"Tool: {tool_name}")
                    status_text = next(
                        (msg for key, msg in TOOL_STATUS_MAP.items() if key in tool_name),
                        f"{tool_name} を実行しています...",
                    )
                    throttled_send(status_text)
                continue

            # コンテンツブロック終了: テキストを最終ブロック候補として保持（送信はしない）
            if "contentBlockStop" in inner_event:
                if text_buffer.strip():
                    last_text_block = text_buffer.strip()
                text_buffer = ""
                continue

    except Exception as e:
        logger.error(f"Error processing SSE stream: {e}")
        send_reply_or_push(reply_token, received_ms, reply_to, "エラーが発生しました。もう一度お試しください。")
        return
    finally:
        response["response"].close()

    # 最終テキストブロックのみ送信（5000文字上限）
    if last_text_block:
        send_reply_or_push(reply_token, received_ms, reply_to, last_text_block[:5000])


def _is_bot_mentioned(message: TextMessageContent) -> bool:
    """メッセージにBot自身へのメンションが含まれているかチェックする"""
    if not message.mention:
        return False
    return any(
        getattr(m, "is_self", False) for m in message.mention.mentionees
    )


def _strip_bot_mention(message: TextMessageContent) -> str:
    """メッセージテキストからBot宛メンション文字列（@Bot名）を除去する"""
    text = message.text
    if not message.mention:
        return text.strip()
    # index が大きい方から除去（位置ずれ防止）
    mentionees = sorted(
        (m for m in message.mention.mentionees if getattr(m, "is_self", False)),
        key=lambda m: m.index,
        reverse=True,
    )
    for m in mentionees:
        text = text[:m.index] + text[m.index + m.length :]
    return text.strip()


def handler(event, context):
    """Lambda handler - API Gatewayから非同期で呼び出される"""
    # 会話の本文はログに残さない（受信の件数と種類だけを出す）

    body_str = event.get("body", "")
    signature = event.get("signature", "")

    # LINE署名検証
    try:
        events = parser.parse(body_str, signature)
    except InvalidSignatureError:
        logger.error("Invalid LINE signature")
        return {"statusCode": 400, "body": "Invalid signature"}

    # テキストメッセージのみ処理
    for line_event in events:
        if not isinstance(line_event, MessageEvent):
            continue
        if not isinstance(line_event.message, TextMessageContent):
            continue

        source = line_event.source
        message = line_event.message
        is_group_chat = source.type in ("group", "room")

        # グループチャット: Bot宛メンションがある場合のみ処理
        if is_group_chat:
            if not _is_bot_mentioned(message):
                logger.info("Skipping group message without bot mention")
                continue

        # 送信先: グループならgroup_id/room_id、1対1ならuser_id
        reply_to = (
            getattr(source, "group_id", None)
            or getattr(source, "room_id", None)
            or source.user_id
        )

        # メッセージテキストからBot宛メンション文字列を除去
        user_message = _strip_bot_mention(message) if is_group_chat else message.text
        logger.info(f"Message received (chat_type={source.type}, length={len(user_message)})")

        if not user_message:
            continue

        if MAINTENANCE_MESSAGE:
            send_reply_or_push(line_event.reply_token, None, reply_to, MAINTENANCE_MESSAGE)
            continue

        # 数えられないときは例外で止まり、エージェントは呼ばない（費用の天井を外さないため）
        if not take_turn(getattr(source, "user_id", None) or reply_to):
            logger.warning(f"Daily limit reached (chat_type={source.type})")
            send_reply_or_push(line_event.reply_token, None, reply_to, LIMIT_MESSAGE)
            continue

        # ローディング表示（1対1チャットのみ、通数節約のためテキスト送信はしない）
        if not is_group_chat:
            show_loading(source.user_id)

        # AgentCore Runtime をストリーミングで呼び出し
        # reply_toをセッションIDに使用: 同じチャット画面なら同じコンテナにルーティング。
        # AgentCore Runtime は同じセッションIDを、使われない時間が15分続くまで同じ実行環境へ届け続ける。
        # デプロイ後も古いコードの実行環境が答え続けないよう、エージェントの中身の印を混ぜる
        session_id = f"{reply_to}-{AGENT_BUILD}" if AGENT_BUILD else reply_to
        payload = json.dumps({"prompt": user_message, "session_id": session_id})

        try:
            response = agentcore_client.invoke_agent_runtime(
                agentRuntimeArn=AGENTCORE_RUNTIME_ARN,
                runtimeSessionId=session_id,
                payload=payload.encode("utf-8"),
                qualifier="DEFAULT",
            )
            process_sse_stream(reply_to, response, line_event.reply_token, line_event.timestamp)
        except Exception as e:
            logger.error(f"AgentCore invocation failed: {e}")
            send_reply_or_push(
                line_event.reply_token, line_event.timestamp, reply_to,
                "エラーが発生しました。もう一度お試しください。",
            )

    return {"statusCode": 200, "body": "OK"}
