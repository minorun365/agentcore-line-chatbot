"""メールの検索と本文、予定の言葉探し、ブラウザの手順を確かめる（Gmail にも Google にも AWS にもつながない）。

見本のメールと予定は作りもの（名前・番号は架空）。
"""

import base64
import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent"))
os.environ.setdefault("AWS_DEFAULT_REGION", "ap-northeast-1")

import browser  # noqa: E402
import calendars  # noqa: E402
import mail  # noqa: E402


def b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode()


MSG = {
    "id": "19a2b3c4d5e6f7a8",
    "snippet": "ご予約ありがとうございます。11月22日（土）10:00",
    "labelIds": ["UNREAD", "INBOX"],
    "internalDate": "0",
    "payload": {
        "headers": [
            {"name": "From", "value": "テスト美容室 <yoyaku@example-salon.jp>"},
            {"name": "Subject", "value": "ご予約確定のお知らせ"},
            {"name": "Date", "value": "Tue, 17 Nov 2026 08:18:00 +0000"},
        ],
        "mimeType": "multipart/alternative",
        "parts": [
            {"mimeType": "text/plain", "body": {"data": b64(
                "山田様\n\n\n\nご予約日時：11月22日（土）10:00\nお支払いカード 4111 1111 1111 1111\n予約番号 A-12345")}},
            {"mimeType": "text/html", "body": {"data": b64("<p>使わない</p>")}},
        ],
    },
}


class MailTest(unittest.TestCase):
    def test_sender_drops_local_part(self):
        self.assertEqual(mail.sender("テスト美容室 <yoyaku@example-salon.jp>"), "テスト美容室 <example-salon.jp>")
        self.assertEqual(mail.sender("info@example.com"), "example.com")

    def test_mask_card_only(self):
        self.assertIn("伏せ", mail.mask("4111-1111-1111-1111"))
        self.assertIn("伏せ", mail.mask("4111111111111111"))
        for keep in ("503-1111111-2222222", "090-1234-5678", "1234-5678-9012", "111122223333"):
            self.assertEqual(mail.mask(keep), keep)

    def test_summary_line(self):
        line = mail.summary_line(MSG)
        self.assertIn("ID 19a2b3c4d5e6f7a8", line)
        self.assertIn("11/17（火）17:18", line)  # UTC 08:18 を日本時間へ
        self.assertIn("<example-salon.jp>", line)
        self.assertNotIn("yoyaku@", line)

    def test_full_text_prefers_plain_and_masks(self):
        text = mail.full_text(MSG)
        self.assertIn("ご予約日時：11月22日（土）10:00", text)
        self.assertIn("予約番号 A-12345", text)
        self.assertNotIn("4111 1111", text)
        self.assertNotIn("使わない", text)
        self.assertIn("【印】UNREAD", text)
        self.assertNotIn("\n\n\n", text)

    def test_html_only_body(self):
        payload = {"mimeType": "text/html", "body": {"data": b64("<style>x{}</style><p>本日&amp;明日</p><br>営業")}}
        self.assertIn("本日&明日", mail.body_text(payload))
        self.assertNotIn("x{}", mail.body_text(payload))


class ScheduleSearchTest(unittest.TestCase):
    """言葉での絞り込みは Google カレンダー側（q）で済んでいるので、ここでは期間だけを見る。"""
    ENTRIES = [
        {"start": "2026-11-20T10:00:00+09:00", "end": "2026-11-20T11:00:00+09:00", "allDay": False,
         "title": "歯医者", "place": "テスト歯科"},
        {"start": "2026-11-25T13:00:00+09:00", "end": "2026-11-25T14:00:00+09:00", "allDay": False,
         "title": "歯医者 定期健診", "place": ""},
        {"start": "2026-12-01", "end": "2026-12-02", "allDay": True, "title": "出張", "place": ""},
    ]

    def test_range(self):
        hits = calendars.match_entries(self.ENTRIES, "歯医者", date(2026, 11, 22), date(2026, 12, 31))
        self.assertEqual([h["title"] for h in hits], ["歯医者 定期健診", "出張"])

    def test_format(self):
        hits = calendars.match_entries(self.ENTRIES[:2], "歯医者", date(2026, 11, 22), date(2026, 11, 30))
        text = calendars.format_matches(hits, "歯医者", date(2026, 11, 22), date(2026, 11, 30), [])
        self.assertIn("1件", text)
        self.assertIn("2026/11/25（水）13:00-14:00 歯医者 定期健診", text)

    def test_all_day_label(self):
        hits = calendars.match_entries(self.ENTRIES[2:], "出張", date(2026, 11, 1), date(2026, 12, 31))
        self.assertIn("2026/12/1（火）終日 出張", calendars.format_matches(hits, "出張", date(2026, 11, 1),
                                                                    date(2026, 12, 31), []))


class BrowserStepTest(unittest.TestCase):
    def test_ok_steps(self):
        for step in ({"action": "fill", "label": "キーワード", "value": "江ノ島"}, {"action": "press", "key": "Enter"},
                     {"action": "click", "text": "次へ"}, {"action": "goto", "url": "https://example.com/"},
                     {"action": "scroll"}):
            self.assertEqual(browser.check_step(step), "")

    def test_refuses_irreversible_and_login(self):
        for word in ("購入する", "予約を確定する", "ログイン", "送信"):
            self.assertIn("押しません", browser.check_step({"action": "click", "text": word}))

    def test_unknown_action_and_bad_goto(self):
        self.assertIn("知らない操作", browser.check_step({"action": "download"}))
        with self.assertRaises(ValueError):
            browser.check_step({"action": "goto", "url": "file:///etc/passwd"})

    def test_summary_lists_steps_and_controls(self):
        text = browser.summarize("検索結果", "https://example.com/s?q=a", "本文", [],
                                 [("input[text]", "キーワード"), ("input[text]", "キーワード"), ("button", "検索")],
                                 ["1. fill キーワード＝「江ノ島」 → 済み"])
        self.assertTrue(text.startswith("【手順】\n1. fill キーワード＝「江ノ島」 → 済み"))
        self.assertEqual(text.count("・input[text] キーワード"), 1)
        self.assertIn("・button 検索", text)

    def test_describe_step(self):
        self.assertEqual(browser.describe_step({"action": "fill", "label": "駅名", "value": "藤沢"}), "fill 駅名＝「藤沢」")


if __name__ == "__main__":
    unittest.main()
