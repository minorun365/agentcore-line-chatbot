"""リマインドの式の組み立てと、予定の整形を確かめる（AWS にも Google にもつながない）。"""

import os
import sys
import unittest
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent"))
os.environ.setdefault("AWS_DEFAULT_REGION", "ap-northeast-1")

import calendars  # noqa: E402
import memos  # noqa: E402
import reminders  # noqa: E402
import trips  # noqa: E402

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 11, 10, 20, 0, tzinfo=JST)  # 火曜


class OnceReminderTest(unittest.TestCase):
    def test_future_time(self):
        expression, label = reminders.once_expression("2026-11-11", "18:30", NOW)
        self.assertEqual(expression, "at(2026-11-11T18:30:00)")
        self.assertEqual(label, "11/11（水）18:30")

    def test_past_time_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "過ぎています"):
            reminders.once_expression("2026-11-10", "19:00", NOW)

    def test_bad_formats(self):
        with self.assertRaises(ValueError):
            reminders.once_expression("11/11", "18:30", NOW)
        with self.assertRaises(ValueError):
            reminders.once_expression("2026-11-11", "25:00", NOW)


class RepeatReminderTest(unittest.TestCase):
    def test_patterns(self):
        self.assertEqual(reminders.repeat_expression("daily", "7:05"), ("cron(5 7 * * ? *)", "毎日 7:05"))
        self.assertEqual(reminders.repeat_expression("weekdays", "08:00"), ("cron(0 8 ? * MON-FRI *)", "平日 8:00"))
        self.assertEqual(reminders.repeat_expression("mon, thu", "21:30"), ("cron(30 21 ? * MON,THU *)", "毎週月・木 21:30"))
        self.assertEqual(reminders.repeat_expression("monthly:15", "9:00"), ("cron(0 9 15 * ? *)", "毎月15日 9:00"))

    def test_unknown_days(self):
        with self.assertRaises(ValueError):
            reminders.repeat_expression("someday", "9:00")
        with self.assertRaises(ValueError):
            reminders.repeat_expression("monthly:40", "9:00")


class ScheduleFormatTest(unittest.TestCase):
    def setUp(self):
        entries = calendars.personal_entries([
            {"summary": "定例", "start": {"dateTime": "2026-11-11T10:00:00+09:00"}, "end": {"dateTime": "2026-11-11T11:00:00+09:00"},
             "location": "オンライン"},
            {"summary": "出張", "start": {"date": "2026-11-11"}, "end": {"date": "2026-11-13"}},
            {"summary": "範囲外", "start": {"dateTime": "2026-11-20T10:00:00+09:00"}, "end": {"dateTime": "2026-11-20T11:00:00+09:00"}},
            {"summary": "歯医者", "start": {"dateTime": "2026-11-11T00:30:00Z"}, "end": {"dateTime": "2026-11-11T01:00:00Z"},
             "location": "駅前歯科, 東京都"},
            {"summary": "消えた予定", "status": "cancelled", "start": {"date": "2026-11-11"}, "end": {"date": "2026-11-12"}},
            {"summary": "断った会", "start": {"date": "2026-11-11"}, "end": {"date": "2026-11-12"},
             "attendees": [{"self": True, "responseStatus": "declined"}]},
        ])
        self.text = calendars.format_entries(entries, date(2026, 11, 11), date(2026, 11, 13), ["注意: テスト"])

    def test_days_have_machine_weekdays(self):
        for heading in ("■ 11/11（水）", "■ 11/12（木）", "■ 11/13（金）"):
            self.assertIn(heading, self.text)

    def test_entries_are_sorted(self):
        day1 = self.text.split("■ 11/12")[0]
        self.assertLess(day1.index("終日 出張"), day1.index("09:30-10:00 歯医者 @駅前歯科"))
        self.assertLess(day1.index("歯医者"), day1.index("10:00-11:00 定例 @オンライン"))

    def test_all_day_spans_only_its_days(self):
        self.assertIn("終日 出張", self.text.split("■ 11/12")[1].split("■ 11/13")[0])
        self.assertIn("（予定なし）", self.text.split("■ 11/13")[1])

    def test_excluded(self):
        for gone in ("範囲外", "消えた予定", "断った会"):
            self.assertNotIn(gone, self.text)
        self.assertIn("注意: テスト", self.text)


class ScheduleConsentTest(unittest.TestCase):
    def test_missing_consent_tells_who_fixes_it(self):
        note = calendars._read_note(calendars.google_identity.NeedsConsent())
        self.assertIn("許可を取り直す", note)
        self.assertIn(calendars.OWNER, note)
        self.assertEqual(calendars._read_note(RuntimeError()), "注意: 予定を読めませんでした（RuntimeError）")


class TripScheduleFormatTest(unittest.TestCase):
    """渡航中に始まる予定は、現地の日付の下に現地と日本の時刻を両方書く。"""

    def setUp(self):
        trip_list = trips.parse('[{"place": "現地", "start": "2026-11-29T17:05:00+09:00", '
                                '"end": "2026-12-06T05:05:00+09:00", "utcOffset": -8}]')
        entries = calendars.personal_entries([
            {"summary": "出発前の用事", "start": {"dateTime": "2026-11-29T10:00:00+09:00"}, "end": {"dateTime": "2026-11-29T11:00:00+09:00"}},
            {"summary": "成田→ホノルル", "start": {"dateTime": "2026-11-29T17:05:00+09:00"}, "end": {"dateTime": "2026-11-30T03:00:00+09:00"}},
            {"summary": "現地の会議", "start": {"dateTime": "2026-12-01T12:30:00+09:00"}, "end": {"dateTime": "2026-12-01T13:45:00+09:00"}},
            {"summary": "帰国後", "start": {"dateTime": "2026-12-06T09:00:00+09:00"}, "end": {"dateTime": "2026-12-06T10:00:00+09:00"}},
        ])
        self.text = calendars.format_entries(entries, date(2026, 11, 29), date(2026, 12, 6), [], trip_list)

    def test_both_times_inside_the_trip(self):
        self.assertIn("・現地 00:05-10:00（日本 11/29 17:05-03:00） 成田→ホノルル", self.text)
        # 日本の 12/1 昼は、現地では 11/30 の夜。現地の日付の下に並ぶ
        nov30 = self.text.split("■ 11/30（月）")[1].split("■ 12/1")[0]
        self.assertIn("現地 19:30-20:45（日本 12/1 12:30-13:45） 現地の会議", nov30)

    def test_outside_the_trip_stays_japan_time(self):
        self.assertIn("・10:00-11:00 出発前の用事", self.text)
        self.assertIn("・09:00-10:00 帰国後", self.text)

    def test_note_tells_the_gap(self):
        self.assertIn("渡航中: 現地（日本時間 11/29（日）17:05〜12/6（日）05:05）。日本は現地より17時間進んでいる", self.text)

    def test_no_trip_note_for_other_weeks(self):
        self.assertNotIn("渡航中", calendars.format_entries([], date(2026, 11, 18), date(2026, 11, 20), [], []))


if __name__ == "__main__":
    unittest.main()


class AddScheduleTest(unittest.TestCase):
    def test_timed_event_defaults_to_one_hour(self):
        body, label = calendars.build_event(" 美容院 ", "2026-11-21", "10:00", "", "", "はなこさん", NOW)
        self.assertEqual(label, "11/21（土）10:00-11:00")
        self.assertEqual(body["summary"], "美容院")
        self.assertEqual(body["start"], {"dateTime": "2026-11-21T10:00:00+09:00", "timeZone": "Asia/Tokyo"})
        self.assertEqual(body["end"]["dateTime"], "2026-11-21T11:00:00+09:00")
        self.assertIn("はなこさん", body["description"])
        self.assertNotIn("location", body)

    def test_all_day_event_with_place(self):
        body, label = calendars.build_event("実家", "2026-11-23", "", "", "横浜", "たろう", NOW)
        self.assertEqual(label, "11/23（月）終日")
        self.assertEqual((body["start"], body["end"]), ({"date": "2026-11-23"}, {"date": "2026-11-24"}))
        self.assertEqual(body["location"], "横浜")

    def test_bad_inputs(self):
        for args, msg in [(("", "2026-11-21", "10:00", ""), "空"),
                          (("美容院", "11/21", "10:00", ""), "YYYY-MM-DD"),
                          (("美容院", "2026-11-09", "10:00", ""), "過ぎています"),
                          (("美容院", "2026-11-21", "10:00", "09:00"), "後に"),
                          (("美容院", "2026-11-21", "", "11:00"), "始まり"),
                          (("美容院", "2026-11-21", "25:00", ""), "HH:MM")]:
            with self.assertRaisesRegex(ValueError, msg):
                calendars.build_event(*args, "", "はなこさん", NOW)

    def test_today_is_allowed(self):
        _, label = calendars.build_event("買い物", "2026-11-10", "21:00", "", "", "", NOW)
        self.assertEqual(label, "11/10（火）21:00-22:00")


class MemoTest(unittest.TestCase):
    def test_item_has_no_expiry(self):
        item = memos.build_item(" はなこさん ", " ◯◯ベーカリーの定休日は\n水曜 ", 1_800_000_000_000, "ab12cd")
        self.assertEqual((item["pk"], item["sk"], item["id"]), ("memo", "1800000000000#ab12cd", "ab12cd"))
        self.assertEqual((item["requester"], item["text"]), ("はなこさん", "◯◯ベーカリーの定休日は 水曜"))
        self.assertNotIn("ttl", item)

    def test_format_is_newest_first_and_filters(self):
        items = [memos.build_item("たろう", "パン屋の定休日は水曜", 1_794_000_000_000, "aaaaaa"),
                 memos.build_item("はなこさん", "電池は玄関の引き出し", 1_794_100_000_000, "bbbbbb")]
        text = memos.format_memos(items)
        self.assertLess(text.index("bbbbbb"), text.index("aaaaaa"))
        self.assertEqual(memos.format_memos(items, "定休日 営業"), "・[aaaaaa] パン屋の定休日は水曜（11/7 たろう）")
        self.assertEqual(memos.format_memos(items, "牛乳"), "該当するメモはありません。")
        self.assertEqual(memos.format_memos([]), "メモはまだありません。")


class NotifyMailTest(unittest.TestCase):
    def test_subject_tells_who_and_what(self):
        import notify
        subject, body = notify.build_mail("はなこさん", "帰りに牛乳を買ってきてほしい\n低脂肪のやつ", NOW)
        self.assertEqual(subject, "【LINE】はなこさんから：帰りに牛乳を買ってきてほしい")
        self.assertIn("低脂肪のやつ", body)
        self.assertIn("11/10（火）20:00 受付", body)

    def test_long_subject_is_cut(self):
        import notify
        subject, _ = notify.build_mail("はなこさん", "あ" * 60, NOW)
        self.assertTrue(subject.endswith("…"))
        self.assertEqual(len(subject), len("【LINE】はなこさんから：") + 41)


class WishTest(unittest.TestCase):
    def test_item_is_open_and_kept_half_a_year(self):
        import wishes
        item = wishes.build_item(" はなこさん ", " カレンダーに予定を足してほしい ", 1_800_000_000_000, "ab12cd")
        self.assertEqual((item["pk"], item["sk"], item["status"]), ("wish", "1800000000000#ab12cd", "open"))
        self.assertEqual((item["requester"], item["text"]), ("はなこさん", "カレンダーに予定を足してほしい"))
        self.assertEqual(item["ttl"], 1_800_000_000 + 180 * 24 * 3600)


class BrowserTextTest(unittest.TestCase):
    def test_only_http_urls(self):
        import browser
        self.assertEqual(browser.clean_url(" https://example.com/a "), "https://example.com/a")
        for bad in ("file:///etc/passwd", "javascript:alert(1)", "example.com"):
            with self.assertRaises(ValueError):
                browser.clean_url(bad)

    def test_summary_is_trimmed_and_links_deduped(self):
        import browser
        text = browser.summarize("店", "https://example.com/", "営業時間  10:00\n\n\n\n定休日 水曜" + "x" * 7000,
                                 [["アクセス", "https://example.com/a"], ["アクセス", "https://example.com/a"], ["料金", "https://example.com/p"]])
        self.assertIn("営業時間 10:00\n\n定休日 水曜", text)
        self.assertIn("…（長いので途中まで）", text)
        self.assertEqual(text.count("https://example.com/a"), 1)
        self.assertIn("・料金 https://example.com/p", text)


if __name__ == "__main__":
    unittest.main()
