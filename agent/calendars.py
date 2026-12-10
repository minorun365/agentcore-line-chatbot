"""予定の道具。オーナーの Google カレンダーを読み、予定を足す。

Google カレンダー API を直接使う（予定の読み書きの認可 calendar.events）。鍵は AgentCore Identity の
保管庫から受け取る（google_identity）。
"""

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

from strands import tool

import google_identity
import trips

JST = timezone(timedelta(hours=9))
WEEKDAYS = "月火水木金土日"
OWNER = os.environ.get("OWNER_NAME", "オーナー")
MAX_DAYS = 92


def _day(value: str) -> date:
    return date.fromisoformat(value[:10])


def _in_range(entry: dict, first: date, last: date) -> bool:
    """予定が first〜last（両端を含む）にかかるか。終日の end は翌日を指す。"""
    start = _day(entry["start"])
    end = _day(entry["end"]) - timedelta(days=1) if entry["allDay"] else _day(entry["end"])
    return start <= last and max(end, start) >= first


def personal_entries(items: list) -> list:
    """Google カレンダー API の予定を、日付ごとにまとめやすい形へ直す。"""
    entries = []
    for e in items:
        if e.get("status") == "cancelled":
            continue
        if any(a.get("self") and a.get("responseStatus") == "declined" for a in e.get("attendees", [])):
            continue
        start, end = e.get("start", {}), e.get("end", {})
        all_day = "date" in start
        entries.append({
            "start": start.get("date") or start.get("dateTime"),
            "end": end.get("date") or end.get("dateTime"),
            "allDay": all_day,
            "title": e.get("summary") or "（無題）",
            "place": (e.get("location") or "").split(",")[0][:30],
        })
    return entries


def _trip_note(trip: dict) -> str:
    return (f"渡航中: {trip['place']}（日本時間 {trips.stamp(trip['start'].astimezone(JST))}〜"
            f"{trips.stamp(trip['end'].astimezone(JST))}）。日本は現地より{trips.hours_ahead(trip)}時間進んでいる。"
            f"この間に始まる予定は現地の日付でまとめ、「現地 時刻（日本 日付 時刻）」の形で両方を書いた")


def format_entries(entries: list, first: date, last: date, notes: list, trip_list=()) -> str:
    """予定を日付ごとのテキストにする。曜日はここで機械的に付ける。
    渡航中に始まる予定は現地の日付の下に置き、現地と日本の時刻を両方書く（どちらを見せるかはエージェントが決める）。"""
    by_day = {}
    for e in entries:
        if not _in_range(e, first, last):
            continue
        if e["allDay"]:
            stop = _day(e["end"]) - timedelta(days=1)
            d = max(_day(e["start"]), first)
            while d <= min(stop, last):
                by_day.setdefault(d, []).append((0, "終日", e))
                d += timedelta(days=1)
        else:
            st = datetime.fromisoformat(e["start"]).astimezone(JST)
            en = datetime.fromisoformat(e["end"]).astimezone(JST)
            if not first <= st.date() <= last:
                continue
            trip = trips.during(st, trip_list)
            if trip:
                ls, le = st.astimezone(trip["tz"]), en.astimezone(trip["tz"])
                when = f"現地 {ls:%H:%M}-{le:%H:%M}（日本 {st.month}/{st.day} {st:%H:%M}-{en:%H:%M}）"
                by_day.setdefault(ls.date(), []).append((1 + ls.hour * 60 + ls.minute, when, e))
            else:
                by_day.setdefault(st.date(), []).append((1 + st.hour * 60 + st.minute, f"{st:%H:%M}-{en:%H:%M}", e))
    span_first = datetime.combine(first, datetime.min.time(), JST)
    span_last = datetime.combine(last + timedelta(days=1), datetime.min.time(), JST)
    lines = [f"期間: {first.isoformat()}〜{last.isoformat()}"] + notes
    lines += [_trip_note(t) for t in trips.overlapping(span_first, span_last, list(trip_list))]
    d = min([first, *by_day])
    while d <= last:
        lines.append(f"\n■ {d.month}/{d.day}（{WEEKDAYS[d.weekday()]}）")
        rows = sorted(by_day.get(d, []), key=lambda r: r[0])
        if not rows:
            lines.append("（予定なし）")
        for _, when, e in rows:
            place = f" @{e['place']}" if e.get("place") else ""
            lines.append(f"・{when} {e['title']}{place}")
        d += timedelta(days=1)
    return "\n".join(lines)


def _access_token() -> str:
    return google_identity.access_token()


def _read_note(e: Exception) -> str:
    if isinstance(e, google_identity.NeedsConsent):
        return (f"注意: カレンダーを読む許可が切れていて読めませんでした（{OWNER}が infra/scripts/google_identity.py で"
                f"許可を取り直す必要があります。家族への返事では、確かめられなかったことと、{OWNER}に許可の取り直しが要ることだけを短く伝える）")
    return f"注意: 予定を読めませんでした（{type(e).__name__}）"


def _load_personal(first: date, last: date, keyword: str = "") -> list:
    access = _access_token()
    items, page = [], None
    while True:
        query = {"timeMin": datetime.combine(first, datetime.min.time(), JST).isoformat(),
                 "timeMax": datetime.combine(last + timedelta(days=1), datetime.min.time(), JST).isoformat(),
                 "singleEvents": "true", "orderBy": "startTime", "maxResults": "250"}
        if keyword:
            query["q"] = keyword
        if page:
            query["pageToken"] = page
        req = urllib.request.Request(
            "https://www.googleapis.com/calendar/v3/calendars/primary/events?" + urllib.parse.urlencode(query),
            headers={"Authorization": f"Bearer {access}"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read())
        items.extend(data.get("items", []))
        page = data.get("nextPageToken")
        if not page:
            return personal_entries(items)


@tool
def get_schedule(start_date: str = "", days: int = 7) -> str:
    """オーナーの予定（Google カレンダー）を読む。予定や空き時間を聞かれたときに使う。日付ごとに曜日つきで返る。

    Args:
        start_date: いつから読むか。YYYY-MM-DD（日本時間）。空なら今日から
        days: 何日ぶん読むか（1〜92。既定は7）
    """
    now = datetime.now(JST)
    try:
        first = date.fromisoformat(start_date) if start_date else now.date()
    except ValueError:
        return "start_date は YYYY-MM-DD で指定してください"
    last = first + timedelta(days=max(1, min(int(days), MAX_DAYS)) - 1)
    entries, notes = [], []
    try:
        entries += _load_personal(first, last)
    except Exception as e:
        notes.append(_read_note(e))
    return format_entries(entries, first, last, notes, trips.load())


def match_entries(entries: list, keyword: str, first: date, last: date) -> list:
    """first〜last にかかる予定を日付順に返す。言葉での絞り込みは Google 側で済ませてある
    （予定名・場所・説明・参加者の名前まで見る）ので、ここでは期間だけを確かめる。"""
    hits = [e for e in entries if _in_range(e, first, last)]
    return sorted(hits, key=lambda e: datetime.fromisoformat(e["start"] if "T" in e["start"] else e["start"] + "T00:00+09:00"))


def format_matches(hits: list, keyword: str, first: date, last: date, notes: list) -> str:
    lines = [f"「{keyword}」の予定 {first.isoformat()}〜{last.isoformat()}：{len(hits)}件"] + notes
    for e in hits[:30]:
        if e["allDay"]:
            d = _day(e["start"])
            when = f"{d.year}/{d.month}/{d.day}（{WEEKDAYS[d.weekday()]}）終日"
        else:
            st = datetime.fromisoformat(e["start"]).astimezone(JST)
            en = datetime.fromisoformat(e["end"]).astimezone(JST)
            when = f"{st.year}/{st.month}/{st.day}（{WEEKDAYS[st.weekday()]}）{st:%H:%M}-{en:%H:%M}"
        place = f" @{e['place']}" if e.get("place") else ""
        lines.append(f"・{when} {e['title']}{place}")
    if len(hits) > 30:
        lines.append(f"…ほか{len(hits) - 30}件（期間を絞ると全部見られます）")
    return "\n".join(lines)


@tool
def search_schedule(keyword: str, start_date: str = "", end_date: str = "") -> str:
    """オーナーの予定を言葉で探す（予定名と場所）。「次の歯医者はいつ？」「前に美容院行ったのいつ？」「出張の予定ある？」のように、日付が分からない予定を探すときに使う。過去の予定も探せる。

    Args:
        keyword: 探す言葉（例: 歯医者）。空白で区切るとすべてを含むものだけ
        start_date: いつから探すか。YYYY-MM-DD。空なら1年前から
        end_date: いつまで探すか。YYYY-MM-DD。空なら1年後まで
    """
    if not keyword.strip():
        return "探す言葉を指定してください（日付で読むなら get_schedule）"
    now = datetime.now(JST)
    try:
        first = date.fromisoformat(start_date) if start_date else now.date() - timedelta(days=365)
        last = date.fromisoformat(end_date) if end_date else now.date() + timedelta(days=365)
    except ValueError:
        return "日付は YYYY-MM-DD で指定してください"
    if last < first:
        return "end_date は start_date より後にしてください"
    entries, notes = [], []
    try:
        entries += _load_personal(first, last, keyword.strip())
    except Exception as e:
        notes.append(_read_note(e))
    hits = match_entries(entries, keyword, first, last)
    print(json.dumps({"event": "search_schedule", "hits": len(hits)}))
    return format_matches(hits, keyword.strip(), first, last, notes)


def _hm(value: str):
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", value.strip())
    if not m or not (0 <= int(m[1]) <= 23 and 0 <= int(m[2]) <= 59):
        raise ValueError("時刻は HH:MM（24時間表記）で指定してください")
    return int(m[1]), int(m[2])


def build_event(title: str, day: str, start_time: str, end_time: str, place: str, requester: str, now: datetime):
    """カレンダーへ足す予定（API の形）と、人が読む日時の表記を返す。start_time が空なら終日。"""
    title = " ".join(title.split())
    if not title:
        raise ValueError("予定の名前が空です")
    try:
        d = date.fromisoformat(day.strip())
    except ValueError:
        raise ValueError("日付は YYYY-MM-DD で指定してください") from None
    if d < now.date():
        raise ValueError(f"{d.isoformat()} はもう過ぎています")
    if d > now.date() + timedelta(days=366):
        raise ValueError("1年より先の予定は足せません")
    label = f"{d.month}/{d.day}（{WEEKDAYS[d.weekday()]}）"
    body = {"summary": title[:100],
            "description": f"LINE のグループで{requester.strip() or '家族'}が追加"}
    if place.strip():
        body["location"] = place.strip()[:100]
    if not start_time.strip():
        if end_time.strip():
            raise ValueError("終わりの時刻だけでは足せません。始まりの時刻も指定してください")
        body["start"] = {"date": d.isoformat()}
        body["end"] = {"date": (d + timedelta(days=1)).isoformat()}
        return body, f"{label}終日"
    sh, sm = _hm(start_time)
    start = datetime(d.year, d.month, d.day, sh, sm, tzinfo=JST)
    if end_time.strip():
        eh, em = _hm(end_time)
        end = datetime(d.year, d.month, d.day, eh, em, tzinfo=JST)
        if end <= start:
            raise ValueError("終わりの時刻は始まりより後にしてください")
    else:
        end = start + timedelta(hours=1)
    body["start"] = {"dateTime": start.isoformat(), "timeZone": "Asia/Tokyo"}
    body["end"] = {"dateTime": end.isoformat(), "timeZone": "Asia/Tokyo"}
    return body, f"{label}{start:%H:%M}-{end:%H:%M}"


@tool
def add_schedule(title: str, date: str, start_time: str = "", end_time: str = "", place: str = "",
                 requester: str = "") -> str:
    """オーナーの Google カレンダーへ予定を1件足す。「カレンダーに入れて」「予定を登録して」と頼まれたときに使う。

    Args:
        title: 予定の名前（例: 美容院）
        date: 日付。YYYY-MM-DD（日本時間）
        start_time: 始まり。HH:MM。空なら終日の予定
        end_time: 終わり。HH:MM。空なら始まりの1時間後
        place: 場所（分かれば）
        requester: 頼んだ人の呼び名
    """
    try:
        body, label = build_event(title, date, start_time, end_time, place, requester, datetime.now(JST))
    except ValueError as e:
        return f"足せませんでした：{e}"
    try:
        req = urllib.request.Request(
            "https://www.googleapis.com/calendar/v3/calendars/primary/events",
            data=json.dumps(body).encode(), method="POST",
            headers={"Authorization": f"Bearer {_access_token()}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            json.loads(resp.read())
    except google_identity.NeedsConsent:
        return f"足せませんでした：カレンダーへの許可が切れています。{OWNER}が infra/scripts/google_identity.py で許可を取り直す必要があります。"
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return ("足せませんでした：カレンダーへ書き込む許可がまだありません。"
                    f"{OWNER}が infra/scripts/google_identity.py で許可を取り直す必要があります。")
        return f"足せませんでした（Google カレンダーの応答 {e.code}）"
    except Exception as e:
        return f"足せませんでした（{type(e).__name__}）"
    return f"カレンダーに追加しました：{label} {body['summary']}"


ALL = [get_schedule, search_schedule, add_schedule]
