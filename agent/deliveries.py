"""荷物の道具。オーナーの Gmail から通販と配達のメールを探し、荷物の質問に要る項目だけを抜き出す。

- 鍵は AgentCore Identity の保管庫から受け取る（google_identity）。読む範囲は gmail.readonly だが、
  検索の条件で通販・配達の差出人だけに絞り、それ以外のメールは開かない
- 抜き出しは差出人ごとの決まり（このファイルの parse_*）でコードが行う。メールの本文はモデルへ渡さない
- 残すのは 店・品名（30字まで）・状況・お届け予定（または配達日時）・配送業者 だけ。
  住所・氏名・電話番号・金額・支払い方法・注文番号・追跡番号は返さない（同じ荷物のメールをまとめるために
  注文番号と送り状番号を使うが、関数の中だけで使い、返す文には入れない）
- 何も保存しない。聞かれるたびに Gmail を探す
- ログには件数だけを出す（店の名前・品名も出さない）
"""

import json
import re
import unicodedata
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from strands import tool

import google_identity
import mail

JST = timezone(timedelta(hours=9))
WEEKDAYS = "月火水木金土日"
ITEM_MAX = 30
MAX_MESSAGES = 80
STALE_DAYS = 3
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
# 通販と配達の差出人。新しい店はここと parse の決まりへ足す
SENDERS = ["amazon.co.jp", "yodobashi.com", "rakuten.co.jp", "sagawa-exp.co.jp", "kuronekoyamato.co.jp", "japanpost.jp"]
QUERY = "(" + " OR ".join(f"from:{s}" for s in SENDERS) + ") -from:store-news@amazon.co.jp"

DONE = "配達済み"
# 並べる順（同じ荷物で新しいメールが古い状況を上書きしないよう、進み具合の順も兼ねる）
STAGES = ["注文済み", "発送準備中", "発送済み", "お届け予定", "不在連絡", "配達中", "本日配達", DONE]


def _nfkc(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


def short_item(name: str) -> str:
    name = re.sub(r"\s+", " ", _nfkc(name)).strip().rstrip(".…").strip()
    return name if len(name) <= ITEM_MAX else name[:ITEM_MAX] + "…"


def _md(month: int, day: int, base: date) -> date:
    """年の無い月日を、メールの日付に近い年で日付にする（12月のメールの「1月5日」は翌年）。"""
    year = base.year
    if month < base.month - 6:
        year += 1
    elif month > base.month + 6:
        year -= 1
    return date(year, month, day)


def _weekday_after(name: str, base: date) -> date:
    """「木曜日にお届け」をメールの日付以降で最も近いその曜日にする。"""
    target = WEEKDAYS.index(name)
    return base + timedelta(days=(target - base.weekday()) % 7)


ARRIVE = r"(?:までに)?(?:にお届け|お届け予定|到着予定|に到着)"


def _amazon_due(body: str, sent: date):
    # 「木曜日にお届け」（注文・発送）、「本日到着予定」（配達中）のように書かれる
    m = re.search(r"(本日|今日|明日)(?:中)?" + ARRIVE.replace("にお届け", "に?お届け"), body)
    if m:
        return sent + timedelta(days=0 if m[1] in ("本日", "今日") else 1)
    m = re.search(r"(\d{1,2})月(\d{1,2})日(?:\s*\(.\))?\s*" + ARRIVE, _nfkc(body))
    if m:
        return _md(int(m[1]), int(m[2]), sent)
    m = re.search(r"([月火水木金土日])曜日?" + ARRIVE, body)
    if m:
        return _weekday_after(m[1], sent)
    return None


def parse_amazon(sender: str, subject: str, body: str, sent: datetime):
    m = re.match(r"\s*(注文済み|発送済み|配達中|配達済み)\s*[:：]\s*「(.+?)」(.*)", _nfkc(subject))
    if not m or not any(k in sender for k in ("shipment-tracking", "auto-confirm", "order-update")):
        return None
    status, item, rest = m[1], m[2], m[3]
    more = re.search(r"(\d+)点", rest)
    order = re.search(r"\d{3}-\d{7}-\d{7}", body)
    parcel = {"shop": "Amazon", "item": short_item(item), "more": int(more[1]) if more else 0,
              "status": status, "carrier": "", "key": f"amazon:{order[0] if order else subject}"}
    if status == DONE:
        parcel["done"] = sent.astimezone(JST).date()
    else:
        parcel["due"] = _amazon_due(body, sent.astimezone(JST).date())
    return parcel


def parse_yamato(sender: str, subject: str, body: str, sent: datetime):
    if "kuronekoyamato" not in sender:
        return None
    text = _nfkc(body)
    day = sent.astimezone(JST).date()
    number = re.search(r"送り状番号\s*[:：]?\s*([\d-]{10,})", text)
    shop = re.search(r"\n\s*(\S[^\n]{0,30}?)\s*様からのお荷物", text)
    parcel = {"shop": shop[1].strip() if shop else "", "item": "", "more": 0, "carrier": "ヤマト運輸",
              "key": f"yamato:{number[1] if number else subject}"}
    if "完了" in subject:
        m = re.search(r"(\d{1,2})月(\d{1,2})日\s*\(.\)\s*(\d{1,2})時(\d{1,2})分", text)
        parcel.update(status=DONE, done=_md(int(m[1]), int(m[2]), day) if m else day,
                      when=f"{int(m[3])}:{m[4]}" if m else "")
        return parcel
    if "本日" in subject:
        parcel.update(status="本日配達", due=day)
        return parcel
    if "不在" in subject:
        parcel.update(status="不在連絡", due=None)
        return parcel
    if "お届け" in subject:
        m = re.search(r"(\d{1,2})月(\d{1,2})日\s*\(.\)\s*(まで)?", text)
        parcel.update(status="お届け予定", due=_md(int(m[1]), int(m[2]), day) if m else None,
                      when="まで" if m and m[3] else "")
        slot = re.search(r"(\d{1,2})時\s*[-～~〜]\s*(\d{1,2})時", text)
        if slot and m and not m[3]:
            parcel["when"] = f"{slot[1]}-{slot[2]}時"
        return parcel
    return None


def parse_sagawa(sender: str, subject: str, body: str, sent: datetime):
    if "sagawa-exp" not in sender:
        return None
    text = _nfkc(body)
    day = sent.astimezone(JST).date()
    number = re.search(r"送り状No\.\s*[:：]?\s*(\d{10,})", text)
    shop = re.search(r"ご依頼主様\s*[:：]\s*([^\n]{1,30})", text)
    parcel = {"shop": shop[1].strip() if shop else "", "item": "", "more": 0, "carrier": "佐川急便",
              "key": f"sagawa:{number[1] if number else subject}"}
    stamp = re.search(r"(\d{4})/(\d{1,2})/(\d{1,2})\s*\(.\)\s*([^\n]*)", text)
    found = date(int(stamp[1]), int(stamp[2]), int(stamp[3])) if stamp else None
    rest = stamp[4].strip() if stamp else ""
    if "完了" in subject:
        parcel.update(status=DONE, done=found or day, when=rest[:5] if re.match(r"\d{1,2}:\d{2}", rest) else "")
        return parcel
    if "不在" in subject:
        parcel.update(status="不在連絡", due=None)
        return parcel
    if "お届け予定" in subject:
        parcel.update(status="お届け予定", due=found, when="" if "指定なし" in rest else rest[:12])
        return parcel
    return None


def _quoted_items(text: str) -> list:
    # 品名が改行で折り返されているので、つないでから「」の中を拾う
    joined = re.sub(r"\n\s*", "", text)
    return re.findall(r"・「(.+?)」", joined)


def parse_yodobashi(sender: str, subject: str, body: str, sent: datetime):
    if "yodobashi" not in sender:
        return None
    text = _nfkc(body)
    day = sent.astimezone(JST).date()
    order = re.search(r"(?:ご注文番号】|注文番号)\s*(\d{6,})", text)
    items = _quoted_items(text)
    parcel = {"shop": "ヨドバシ", "item": short_item(items[0]) if items else "", "more": max(0, len(items) - 1),
              "carrier": "", "key": f"yodobashi:{order[1] if order else subject}"}
    if "配達完了" in subject:
        m = re.search(r"(\d{1,2})月(\d{1,2})日\s*\(.\)\s*(\d{1,2})時(\d{1,2})分", text)
        parcel.update(status=DONE, done=_md(int(m[1]), int(m[2]), day) if m else day,
                      when=f"{int(m[3])}:{m[4]}" if m else "", carrier="ヨドバシ便")
        return parcel
    if "配達開始" in subject:
        parcel.update(status="配達中", due=day, carrier="ヨドバシ便")
        return parcel
    if "出荷" in subject:
        parcel.update(status="発送済み", due=None)
        return parcel
    if "ご注文ありがとう" in subject:
        parcel.update(status="注文済み", due=None)
        return parcel
    return None


def parse_rakuten(sender: str, subject: str, body: str, sent: datetime):
    """楽天は店ごとにメールの形が違うので、件名で状況だけを取る（品名は取らない）。"""
    if "rakuten.co.jp" not in sender or "id.rakuten" in sender or "inquiry" in sender:
        return None
    text = _nfkc(body)
    subject = _nfkc(subject)
    if "キャンセル" in subject:
        status = "キャンセル"
    elif re.search(r"発送(?!予定)|出荷", subject):
        status = "発送済み"
    elif re.search(r"発送予定|欠品|お届け予定", subject):
        status = "発送準備中"
    elif re.search(r"注文", subject):
        status = "注文済み"
    else:
        return None
    shop = re.search(r"^\s*\[(.+?)\]", subject) or re.search(r"^\s*【(.+?)】", subject)
    order = re.search(r"\d{6}-\d{8}-\d{6,}", text)
    parcel = {"shop": shop[1] if shop else "楽天", "item": "", "more": 0, "status": status, "carrier": "",
              "key": f"rakuten:{order[0] if order else subject}", "due": None}
    ship = re.search(r"発送[^\n]{0,8}?((?:\d{4}年)?\d{1,2}月(?:上旬|中旬|下旬|\d{1,2}日)頃?)", text)
    if ship:
        parcel["note"] = f"発送予定 {ship[1]}"
    return parcel


def parse_japanpost(sender: str, subject: str, body: str, sent: datetime):
    if "japanpost.jp" not in sender or "id.pf" in sender:
        return None
    text = _nfkc(body)
    day = sent.astimezone(JST).date()
    number = re.search(r"(?:お問い合わせ番号|追跡番号)\s*[:：]?\s*([\d-]{10,})", text)
    parcel = {"shop": "", "item": "", "more": 0, "carrier": "日本郵便",
              "key": f"japanpost:{number[1] if number else subject}"}
    m = re.search(r"(\d{1,2})月(\d{1,2})日", text)
    if "完了" in subject or "お届けしました" in text:
        parcel.update(status=DONE, done=_md(int(m[1]), int(m[2]), day) if m else day)
    elif "不在" in subject:
        parcel.update(status="不在連絡", due=None)
    elif "お届け" in subject or "配達" in subject:
        parcel.update(status="お届け予定", due=_md(int(m[1]), int(m[2]), day) if m else None)
    else:
        return None
    return parcel


PARSERS = [parse_amazon, parse_yamato, parse_sagawa, parse_yodobashi, parse_rakuten, parse_japanpost]


def parse(sender: str, subject: str, body: str, sent: datetime):
    for fn in PARSERS:
        parcel = fn(sender.lower(), subject, body, sent)
        if parcel:
            parcel["at"] = sent
            return parcel
    return None


def merge(parcels: list) -> list:
    """同じ荷物（注文番号・送り状番号が同じ）のメールを1件にまとめる。進んだ状況と新しい予定を残す。"""
    by_key = {}
    for p in sorted(parcels, key=lambda p: p["at"]):
        old = by_key.get(p["key"])
        if old is None:
            by_key[p["key"]] = dict(p)
            continue
        rank = lambda s: STAGES.index(s) if s in STAGES else -1  # noqa: E731
        merged = dict(old)
        if rank(p["status"]) >= rank(old["status"]) or p["status"] == "キャンセル":
            # 予定日は新しい知らせに書かれていれば差し替え、書かれていなければ前のものを残す。時刻の添え書き（when）は
            # 知らせごとに意味が違う（「まで」「14:26」）ので、いつも新しいほうにする
            merged.update({k: v for k, v in p.items() if v not in ("", None, 0) or k in ("status", "at")})
            merged["when"] = p.get("when", "")
            if p["status"] != DONE:
                merged.pop("done", None)
        for k in ("item", "shop", "more", "note"):
            if not merged.get(k) and p.get(k):
                merged[k] = p[k]
        by_key[p["key"]] = merged
    return list(by_key.values())


def _label(d: date) -> str:
    return f"{d.month}/{d.day}（{WEEKDAYS[d.weekday()]}）"


def _line(p: dict) -> str:
    what = p["item"] + (f" ほか{p['more']}点" if p.get("more") else "")
    who = "・".join(x for x in (p.get("shop"), p.get("carrier")) if x)
    if p["status"] == DONE:
        when = f"{_label(p['done'])}{' ' + p['when'] if p.get('when') else ''} 配達済み"
    elif p.get("due"):
        when = f"{_label(p['due'])}{' ' + p['when'] if p.get('when') else ''} {p['status']}"
    else:
        when = p["status"] + ("（お届け日は未定）" if p["status"] not in ("キャンセル",) else "")
    note = f"（{p['note']}）" if p.get("note") else ""
    head = f"[{who}] " if who else ""
    return f"・{when} {head}{what or '品名はメールに無し'}{note}"


def format_parcels(parcels: list, today: date) -> str:
    """届く予定・まだ届いていない・最近届いた の3つに分けて、人が読む文にする。"""
    coming, pending, done = [], [], []
    for p in parcels:
        if p["status"] == "キャンセル":
            continue
        if p["status"] == DONE:
            if p["done"] >= today - timedelta(days=2):
                done.append(p)
        elif p.get("due"):
            if p["due"] >= today - timedelta(days=1):
                coming.append(p)
            elif p["due"] >= today - timedelta(days=STALE_DAYS):
                pending.append(p)  # 予定日を過ぎたのに配達済みの知らせが無い
            # それより古いものは出さない。Amazon は業者が届けると「配達済み」を送らないことが多く、届いたものが残り続けるため
        elif p["at"].astimezone(JST).date() >= today - timedelta(days=STALE_DAYS * 2):
            pending.append(p)
    lines = [f"今日: {_label(today)}（メールから読んだ荷物。業者の知らせと店の知らせが同じ荷物のことがある）"]
    lines.append("\n■ お届け予定のあるもの")
    lines += [_line(p) for p in sorted(coming, key=lambda p: p["due"])] or ["（なし）"]
    lines.append("\n■ まだ届いていないもの（予定日が無いか、予定日を過ぎて配達済みの知らせが無い）")
    lines += [_line(p) for p in sorted(pending, key=lambda p: p["at"], reverse=True)] or ["（なし）"]
    lines.append("\n■ 最近届いたもの（3日以内）")
    lines += [_line(p) for p in sorted(done, key=lambda p: p["done"], reverse=True)] or ["（なし）"]
    return "\n".join(lines)


# ── Gmail ──

def _fetch(message_id: str):
    msg = mail.get_json(f"{GMAIL}/{message_id}?format=full")
    headers = {h["name"].lower(): h["value"] for h in msg["payload"].get("headers", [])}
    try:
        sent = parsedate_to_datetime(headers.get("date", ""))
    except (TypeError, ValueError):
        sent = datetime.fromtimestamp(int(msg.get("internalDate", "0")) / 1000, JST)
    body = re.sub(r"[ \t　]+", " ", mail.body_text(msg["payload"]))
    return parse(headers.get("from", ""), headers.get("subject", ""), body, sent)


def search(days: int) -> list:
    query = urllib.parse.urlencode({"q": f"newer_than:{days}d {QUERY}", "maxResults": str(MAX_MESSAGES)})
    ids = [m["id"] for m in mail.get_json(f"{GMAIL}?{query}").get("messages", [])]
    with ThreadPoolExecutor(max_workers=8) as pool:
        parcels = [p for p in pool.map(_fetch, ids) if p]
    print(json.dumps({"event": "deliveries", "messages": len(ids), "parcels": len(parcels)}))
    return merge(parcels)


@tool
def find_deliveries(days: int = 14) -> str:
    """オーナーのメールから、通販（Amazon・ヨドバシ・楽天）と配達（ヤマト・佐川・日本郵便）の知らせを読み、荷物の状況を返す。「明日届く荷物は？」「◯◯いつ届く？」「荷物来てる？」と聞かれたときに使う。

    Args:
        days: 何日前までのメールを見るか（1〜30。既定は14）
    """
    days = max(1, min(int(days), 30))
    try:
        parcels = search(days)
    except google_identity.NeedsConsent:
        return f"荷物のメールを読む許可が切れていて読めませんでした（{mail.OWNER}が infra/scripts/google_identity.py で許可を取り直す必要があります。家族への返事では、確かめられなかったことと、{mail.OWNER}に許可の取り直しが要ることだけを短く伝える）。"
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            google_identity.forget()
            return f"荷物のメールを読む許可が切れていて読めませんでした（{mail.OWNER}が infra/scripts/google_identity.py で許可を取り直す必要があります。家族への返事では、確かめられなかったことと、{mail.OWNER}に許可の取り直しが要ることだけを短く伝える）。"
        return f"メールを読めませんでした（Gmail の応答 {e.code}）"
    except Exception as e:
        return f"メールを読めませんでした（{type(e).__name__}）"
    return format_parcels(parcels, datetime.now(JST).date())


ALL = [find_deliveries]
