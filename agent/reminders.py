"""リマインドの道具。時刻の予約は EventBridge Scheduler に置き、時刻になったら投稿係が文をそのまま投稿する。

エージェントは予約を作る・一覧する・取り消すだけで、待っている間は動かない。
"""

import json
import os
import re
import uuid
from datetime import datetime, timedelta, timezone

import boto3
from strands import tool

JST = timezone(timedelta(hours=9))
WEEKDAYS = "月火水木金土日"
GROUP = os.environ.get("SCHEDULER_GROUP", "agentcore-line-chatbot")
ROLE_ARN = os.environ.get("SCHEDULER_ROLE_ARN", "")
POSTER_ARN = os.environ.get("POSTER_ARN", "")
DAY_CODES = {"mon": "MON", "tue": "TUE", "wed": "WED", "thu": "THU", "fri": "FRI", "sat": "SAT", "sun": "SUN"}
DAY_LABELS = {"MON": "月", "TUE": "火", "WED": "水", "THU": "木", "FRI": "金", "SAT": "土", "SUN": "日"}

_scheduler = None


def _client():
    global _scheduler
    _scheduler = _scheduler or boto3.client("scheduler")
    return _scheduler


def _hm(time: str):
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", time.strip())
    if not m or not (0 <= int(m[1]) <= 23 and 0 <= int(m[2]) <= 59):
        raise ValueError("時刻は HH:MM（24時間表記）で指定してください")
    return int(m[1]), int(m[2])


def once_expression(date: str, time: str, now: datetime):
    """1回きりの予約の式と、人が読む日時の表記を返す。過去の時刻は受け付けない。"""
    hour, minute = _hm(time)
    try:
        day = datetime.strptime(date.strip(), "%Y-%m-%d")
    except ValueError:
        raise ValueError("日付は YYYY-MM-DD で指定してください") from None
    at = day.replace(hour=hour, minute=minute, tzinfo=JST)
    if at <= now:
        raise ValueError(f"{at:%Y-%m-%d %H:%M} はもう過ぎています")
    label = f"{at.month}/{at.day}（{WEEKDAYS[at.weekday()]}）{at:%H:%M}"
    return f"at({at:%Y-%m-%dT%H:%M:%S})", label


def repeat_expression(days: str, time: str):
    """繰り返しの予約の式と、人が読む表記を返す。days は daily / weekdays / mon,thu / monthly:15。"""
    hour, minute = _hm(time)
    days = days.strip().lower()
    hm = f"{hour}:{minute:02d}"
    if days == "daily":
        return f"cron({minute} {hour} * * ? *)", f"毎日 {hm}"
    if days == "weekdays":
        return f"cron({minute} {hour} ? * MON-FRI *)", f"平日 {hm}"
    if m := re.fullmatch(r"monthly:(\d{1,2})", days):
        if not 1 <= int(m[1]) <= 31:
            raise ValueError("毎月の日は 1〜31 で指定してください")
        return f"cron({minute} {hour} {int(m[1])} * ? *)", f"毎月{int(m[1])}日 {hm}"
    codes = [DAY_CODES.get(d.strip()) for d in days.split(",")]
    if not codes or None in codes:
        raise ValueError("days は daily / weekdays / mon,thu のような曜日 / monthly:15 のいずれかで指定してください")
    return f"cron({minute} {hour} ? * {','.join(codes)} *)", f"毎週{'・'.join(DAY_LABELS[c] for c in codes)} {hm}"


def _create(expression: str, label: str, text: str, once: bool) -> str:
    text = text.strip()
    if not text:
        raise ValueError("お知らせする内容が空です")
    name = f"r-{uuid.uuid4().hex[:8]}"
    kwargs = dict(
        Name=name, GroupName=GROUP,
        ScheduleExpression=expression, ScheduleExpressionTimezone="Asia/Tokyo",
        FlexibleTimeWindow={"Mode": "OFF"},
        Description=f"{label}｜{text}"[:500],
        Target={"Arn": POSTER_ARN, "RoleArn": ROLE_ARN,
                "Input": json.dumps({"text": f"【リマインド】{text}", "source": "reminder"}, ensure_ascii=False)},
    )
    if once:
        kwargs["ActionAfterCompletion"] = "DELETE"  # 1回きりは送ったら予約を消す
    _client().create_schedule(**kwargs)
    return f"予約しました。{label} に「{text}」をグループへお知らせします（予約ID: {name}）"


@tool
def set_reminder(text: str, date: str, time: str) -> str:
    """1回きりのリマインドを予約する。指定の日時になったら、内容がグループへ投稿される。

    Args:
        text: お知らせする内容（例: スーパーで牛乳と卵を買う）
        date: 日付。YYYY-MM-DD（日本時間）
        time: 時刻。HH:MM の24時間表記（日本時間）
    """
    try:
        expression, label = once_expression(date, time, datetime.now(JST))
        return _create(expression, label, text, once=True)
    except ValueError as e:
        return f"予約できませんでした：{e}"


@tool
def set_repeating_reminder(text: str, time: str, days: str) -> str:
    """繰り返しのリマインドを予約する。

    Args:
        text: お知らせする内容
        time: 時刻。HH:MM の24時間表記（日本時間）
        days: 繰り返し方。daily（毎日）/ weekdays（平日）/ mon,thu のような曜日（mon tue wed thu fri sat sun をカンマ区切り）/ monthly:15（毎月15日）
    """
    try:
        expression, label = repeat_expression(days, time)
        return _create(expression, label, text, once=False)
    except ValueError as e:
        return f"予約できませんでした：{e}"


@tool
def list_reminders() -> str:
    """予約されているリマインドの一覧（予約ID・日時・内容）を返す。"""
    names, token = [], None
    while True:
        kwargs = {"GroupName": GROUP, **({"NextToken": token} if token else {})}
        resp = _client().list_schedules(**kwargs)
        names.extend(s["Name"] for s in resp["Schedules"])
        token = resp.get("NextToken")
        if not token:
            break
    if not names:
        return "予約されているリマインドはありません。"
    lines = []
    for name in names:
        description = _client().get_schedule(Name=name, GroupName=GROUP).get("Description", "")
        lines.append(f"{name}｜{description}")
    return "\n".join(lines)


@tool
def cancel_reminder(reminder_id: str) -> str:
    """リマインドの予約を取り消す。予約IDは list_reminders で確かめる。

    Args:
        reminder_id: 予約ID（例: r-1a2b3c4d）
    """
    try:
        _client().delete_schedule(Name=reminder_id.strip(), GroupName=GROUP)
    except _client().exceptions.ResourceNotFoundException:
        return f"予約ID {reminder_id} は見つかりませんでした。"
    return f"予約 {reminder_id} を取り消しました。"


ALL = [set_reminder, set_repeating_reminder, list_reminders, cancel_reminder]
