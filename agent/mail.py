"""メールの道具。オーナーの Gmail を検索し、1通ずつ本文を読む（読むだけ。送信・削除はしない）。

- 鍵は AgentCore Identity の保管庫から受け取る（google_identity、範囲は gmail.readonly）
- 荷物の知らせを店ごとに読み解く find_deliveries（deliveries.py）も、ここの Gmail の呼び方を使う
- ログには件数だけを書き、件名や本文は書かない
- カード番号らしい数字の並びは伏せてからモデルへ渡す（家族の LINE に出す用が無いため）
"""

import base64
import html
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr, parsedate_to_datetime

from strands import tool

import google_identity

JST = timezone(timedelta(hours=9))
OWNER = os.environ.get("OWNER_NAME", "オーナー")
WEEKDAYS = "月火水木金土日"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
BODY_LIMIT = 5000
MAX_RESULTS = 20
CARD = re.compile(r"(?<!\d)(?:(?:\d{4}[ -]){3}\d{4}|\d{15,16})(?!\d)")


# ── Gmail の呼び方（deliveries.py も使う） ──

def get_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {google_identity.access_token()}"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read())


def body_text(payload: dict) -> str:
    """メールの本文。テキスト版があればそれを、無ければ HTML 版からタグを外したものを返す。"""
    plain, rich = [], []

    def walk(part):
        data = part.get("body", {}).get("data")
        if data:
            text = base64.urlsafe_b64decode(data + "==").decode("utf-8", "replace")
            (plain if part.get("mimeType") == "text/plain" else rich if part.get("mimeType") == "text/html" else []).append(text)
        for child in part.get("parts") or []:
            walk(child)

    walk(payload)
    if plain:
        return "\n".join(plain)
    text = "\n".join(rich)
    text = re.sub(r"<(style|script).*?</\1>", "", text, flags=re.S | re.I)
    text = re.sub(r"<br\s*/?>|</p>|</tr>|</div>|</li>|</h\d>", "\n", text, flags=re.I)
    return html.unescape(re.sub(r"<[^>]+>", " ", text))


def headers_of(msg: dict) -> dict:
    return {h["name"].lower(): h["value"] for h in msg.get("payload", {}).get("headers", [])}


def sent_at(msg: dict, headers: dict) -> datetime:
    try:
        return parsedate_to_datetime(headers.get("date", "")).astimezone(JST)
    except (TypeError, ValueError):
        return datetime.fromtimestamp(int(msg.get("internalDate", "0")) / 1000, JST)


# ── モデルへ渡す形 ──

def mask(text: str) -> str:
    return CARD.sub("［番号は伏せました］", text)


def sender(value: str) -> str:
    """差出人を「表示名 <ドメイン>」にする（アドレスの @ より前は渡さない）。"""
    name, addr = parseaddr(value)
    domain = addr.split("@")[-1] if "@" in addr else addr
    return f"{name} <{domain}>" if name else domain


def stamp(d: datetime) -> str:
    return f"{d.month}/{d.day}（{WEEKDAYS[d.weekday()]}）{d:%H:%M}"


def tidy(text: str) -> str:
    text = re.sub(r"[ \t　]+", " ", text)
    text = re.sub(r"\n\s*\n(\s*\n)+", "\n\n", text)
    return text.strip()


def summary_line(msg: dict) -> str:
    h = headers_of(msg)
    return (f"・ID {msg['id']}｜{stamp(sent_at(msg, h))}｜{sender(h.get('from', ''))}\n"
            f"  件名: {mask(h.get('subject', '（件名なし）'))}\n  冒頭: {mask(html.unescape(msg.get('snippet', '')))[:120]}")


def full_text(msg: dict) -> str:
    h = headers_of(msg)
    body = tidy(body_text(msg.get("payload", {})))
    cut = "\n…（長いので途中まで）" if len(body) > BODY_LIMIT else ""
    labels = [x for x in msg.get("labelIds", []) if x in ("UNREAD", "STARRED", "IMPORTANT")]
    return mask(f"【日時】{stamp(sent_at(msg, h))}\n【差出人】{sender(h.get('from', ''))}\n"
                f"【件名】{h.get('subject', '（件名なし）')}" + (f"\n【印】{' '.join(labels)}" if labels else "")
                + f"\n\n{body[:BODY_LIMIT]}{cut}")


def _failure(e: Exception) -> str:
    if isinstance(e, google_identity.NeedsConsent):
        return f"メールを読む許可が切れていて読めませんでした（{OWNER}が infra/scripts/google_identity.py で許可を取り直す必要があります。家族への返事では、確かめられなかったことと、{OWNER}に許可の取り直しが要ることだけを短く伝える）。"
    if isinstance(e, urllib.error.HTTPError):
        if e.code in (401, 403):
            google_identity.forget()
            return f"メールを読む許可が切れていて読めませんでした（{OWNER}が infra/scripts/google_identity.py で許可を取り直す必要があります。家族への返事では、確かめられなかったことと、{OWNER}に許可の取り直しが要ることだけを短く伝える）。"
        if e.code == 404:
            return "そのIDのメールは見つかりませんでした（search_mail で探し直してください）"
        return f"メールを読めませんでした（Gmail の応答 {e.code}）"
    return f"メールを読めませんでした（{type(e).__name__}）"


@tool
def search_mail(query: str, max_results: int = 10) -> str:
    """オーナーのメール（Gmail）を検索し、新しい順に日時・差出人・件名・冒頭を返す。予約・申込・請求・お知らせ・学校や病院からの連絡など、メールに書いてありそうなことを聞かれたときに使う。中身が要るものは read_mail で本文を読む。

    Args:
        query: Gmail の検索式。言葉に加えて from:（差出人）・subject:（件名）・newer_than:7d・after:2026/11/01・before:・is:unread・has:attachment が使える。例「from:jal.com newer_than:30d」「予約 確認 newer_than:14d」
        max_results: 何通まで返すか（1〜20。既定は10）
    """
    count = max(1, min(int(max_results), MAX_RESULTS))
    try:
        found = get_json(f"{GMAIL}?" + urllib.parse.urlencode({"q": query, "maxResults": str(count)}))
        ids = [m["id"] for m in found.get("messages", [])]
        fields = urllib.parse.urlencode([("format", "metadata"), ("metadataHeaders", "From"),
                                         ("metadataHeaders", "Subject"), ("metadataHeaders", "Date")])
        with ThreadPoolExecutor(max_workers=6) as pool:
            msgs = list(pool.map(lambda i: get_json(f"{GMAIL}/{i}?{fields}"), ids))
    except Exception as e:
        return _failure(e)
    print(json.dumps({"event": "search_mail", "messages": len(msgs)}))
    if not msgs:
        return "該当するメールは見つかりませんでした。言葉や期間を変えて探し直せます。"
    return f"{len(msgs)}通（新しい順。本文は read_mail に ID を渡して読む）\n" + "\n".join(summary_line(m) for m in msgs)


@tool
def read_mail(message_id: str) -> str:
    """search_mail で見つけたメール1通の本文を読む。

    Args:
        message_id: search_mail の結果にある ID
    """
    if not re.fullmatch(r"[0-9a-zA-Z]{8,32}", message_id.strip()):
        return "ID は search_mail の結果にある英数字をそのまま渡してください"
    try:
        msg = get_json(f"{GMAIL}/{message_id.strip()}?format=full")
    except Exception as e:
        return _failure(e)
    print(json.dumps({"event": "read_mail", "chars": len(msg.get("snippet", ""))}))
    return full_text(msg)


ALL = [search_mail, read_mail]
