"""オーナーへの連絡の仲介。家族に頼まれた用件を、オーナーのメールへ送る。

送信は Amazon SES。差出人と宛先は SSM の notify-mail（JSON: {"from": ..., "to": ...}）に置く
（アドレスをコードへ書かない）。差出人のドメインかアドレスは SES で確認済みにしておく。
"""

import json
import os
from datetime import datetime, timedelta, timezone

import boto3
from strands import tool

JST = timezone(timedelta(hours=9))
WEEKDAYS = "月火水木金土日"
PREFIX = os.environ.get("PARAM_PREFIX", "/agentcore-line-chatbot")
OWNER = os.environ.get("OWNER_NAME", "オーナー")
SUBJECT_LIMIT = 40

_conf = None


def build_mail(sender: str, message: str, now: datetime) -> tuple:
    """件名と本文を組み立てる。件名だけで誰からの何の用件か分かるようにする。"""
    message = message.strip()
    first_line = message.splitlines()[0] if message else ""
    head = first_line[:SUBJECT_LIMIT] + ("…" if len(first_line) > SUBJECT_LIMIT else "")
    subject = f"【LINE】{sender}から：{head}"
    stamp = f"{now.month}/{now.day}（{WEEKDAYS[now.weekday()]}）{now:%H:%M}"
    body = f"{sender}から、LINE のグループで連絡を頼まれました。\n\n{message}\n\n---\n{stamp} 受付／LINE アシスタント"
    return subject, body


def _config() -> dict:
    global _conf
    if _conf is None:
        _conf = json.loads(boto3.client("ssm").get_parameter(Name=f"{PREFIX}/notify-mail")["Parameter"]["Value"])
    return _conf


def send(subject: str, body: str) -> None:
    """オーナーのメールへ1通送る（宛先は SSM の固定値。ほかの宛先へは送れない）。"""
    conf = _config()
    boto3.client("sesv2").send_email(
        FromEmailAddress=conf["from"],
        Destination={"ToAddresses": [conf["to"]]},
        Content={"Simple": {"Subject": {"Data": subject, "Charset": "UTF-8"},
                            "Body": {"Text": {"Data": body, "Charset": "UTF-8"}}}},
    )


@tool
def notify_owner(sender: str, message: str) -> str:
    """オーナーのメールへ連絡を送る。家族に「（オーナー）に連絡して」「（オーナー）に伝えて」と頼まれたときだけ使う。

    Args:
        sender: 頼んだ人の呼び名
        message: 伝える内容。頼まれた言葉をなるべくそのまま書く
    """
    if not message.strip():
        return "伝える内容が空です。何を伝えるか聞いてください。"
    subject, body = build_mail(sender.strip() or "家族", message, datetime.now(JST))
    try:
        send(subject, body)
    except Exception as e:
        return f"送れませんでした（{type(e).__name__}）。メールの設定（SSM の notify-mail と SES）を確かめる必要があります。"
    return f"{OWNER}のメールへ送りました。"


ALL = [notify_owner]
