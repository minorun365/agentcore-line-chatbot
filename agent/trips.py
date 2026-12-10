"""オーナーの海外渡航の期間。期間中の予定は、現地時間と日本時間を両方持って渡す。

期間は SSM の trips（JSON の配列）に置く。旅のたびにコードを変えずに済むよう、設定だけで足し引きする。
  [{"place": "ホノルル", "start": "2027-03-01T20:00:00+09:00", "end": "2027-03-07T18:00:00+09:00", "utcOffset": -10}]
- start / end：日本を発つ時刻と日本へ戻る時刻（その間に始まる予定を現地時間でも書く）
- utcOffset：現地の UTC からの時差（時間）。夏時間の切り替わりをまたぐ旅は分けて書く。
  タイムゾーン名で引かないのは、実行環境に tz データベースが入っている保証が無いため
"""

import json
import os
import time
from datetime import datetime, timedelta, timezone

import boto3

PREFIX = os.environ.get("PARAM_PREFIX", "/agentcore-line-chatbot")
WEEKDAYS = "月火水木金土日"
CACHE_SECONDS = 600
_cache = {"at": 0.0, "trips": []}


def parse(raw: str) -> list:
    """設定の JSON を、時刻と時差を持つ旅の一覧にする。壊れた行は捨てる。"""
    trips = []
    for t in json.loads(raw or "[]"):
        try:
            trips.append({
                "place": str(t["place"]),
                "start": datetime.fromisoformat(t["start"]),
                "end": datetime.fromisoformat(t["end"]),
                "tz": timezone(timedelta(hours=float(t["utcOffset"]))),
            })
        except (KeyError, TypeError, ValueError):
            continue
    return trips


def load() -> list:
    """SSM から旅の一覧を読む（10分ごと）。無い・読めないときは空にして、予定はいつもどおり日本時間だけで出す。"""
    if time.time() - _cache["at"] < CACHE_SECONDS:
        return _cache["trips"]
    try:
        raw = boto3.client("ssm").get_parameter(Name=f"{PREFIX}/trips")["Parameter"]["Value"]
        _cache["trips"] = parse(raw)
    except Exception as e:
        if type(e).__name__ != "ParameterNotFound":
            print(f'{{"event": "trips_unavailable", "error": "{type(e).__name__}"}}')
        _cache["trips"] = []
    _cache["at"] = time.time()
    return _cache["trips"]


def during(moment: datetime, trips: list):
    """その時刻に渡航中なら、その旅を返す。"""
    for t in trips:
        if t["start"] <= moment < t["end"]:
            return t
    return None


def overlapping(first_jst: datetime, last_jst: datetime, trips: list) -> list:
    return [t for t in trips if t["start"] < last_jst and t["end"] > first_jst]


def stamp(moment: datetime) -> str:
    return f"{moment.month}/{moment.day}（{WEEKDAYS[moment.weekday()]}）{moment:%H:%M}"


def hours_ahead(trip: dict) -> int:
    """日本が現地より何時間進んでいるか。"""
    return int(9 - trip["tz"].utcoffset(None).total_seconds() / 3600)
