"""受付と考える係の判断を確かめる（AWS にも LINE にもつながない）。"""

import base64
import hashlib
import hmac
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "functions"))
os.environ.setdefault("AWS_DEFAULT_REGION", "ap-northeast-1")

import receiver  # noqa: E402
import shared  # noqa: E402
import worker  # noqa: E402
import asks  # noqa: E402

GROUP = "Cgroup"
MEMBERS = {"Utaro", "Uhanako"}


def text_event(text, user="Uhanako", group=GROUP, mentionees=None, source_type="group"):
    message = {"id": "m1", "type": "text", "text": text}
    if mentionees is not None:
        message["mention"] = {"mentionees": mentionees}
    return {"type": "message", "timestamp": 1_000_000, "replyToken": "rt",
            "source": {"type": source_type, "groupId": group, "userId": user}, "message": message}


SELF = {"index": 0, "length": 7, "type": "user", "userId": "Ubot", "isSelf": True}


class ClassifyTest(unittest.TestCase):
    def test_mention_to_bot(self):
        self.assertEqual(receiver.classify(text_event("@Claude 明日の天気は？", mentionees=[SELF]), GROUP, MEMBERS), "mention")

    def test_plain_talk_is_logged_but_not_answered(self):
        self.assertEqual(receiver.classify(text_event("今日は遅くなる"), GROUP, MEMBERS), "talk")

    def test_mention_to_someone_else_is_talk(self):
        other = {"index": 0, "length": 5, "type": "user", "userId": "Utaro", "isSelf": False}
        self.assertEqual(receiver.classify(text_event("@たろう 牛乳", mentionees=[other]), GROUP, MEMBERS), "talk")

    def test_other_group_is_ignored(self):
        self.assertEqual(receiver.classify(text_event("@Claude やあ", group="Cother", mentionees=[SELF]), GROUP, MEMBERS), "ignore")

    def test_stranger_is_ignored(self):
        self.assertEqual(receiver.classify(text_event("@Claude やあ", user="Ustranger", mentionees=[SELF]), GROUP, MEMBERS), "ignore")

    def test_one_on_one_is_ignored(self):
        self.assertEqual(receiver.classify(text_event("やあ", source_type="user"), GROUP, MEMBERS), "ignore")

    def test_non_message_event_is_ignored(self):
        self.assertEqual(receiver.classify({"type": "join", "source": {"type": "group", "groupId": GROUP}}, GROUP, MEMBERS), "ignore")


class UnregisteredGroupTest(unittest.TestCase):
    def test_member_mention_in_other_group_gets_a_notice(self):
        ev = text_event("@Claude やあ", group="Cother", mentionees=[SELF])
        self.assertTrue(receiver.is_unregistered_group_mention(ev, GROUP, MEMBERS))

    def test_no_notice_for_strangers_plain_talk_or_registered_group(self):
        stranger = text_event("@Claude やあ", user="Ustranger", group="Cother", mentionees=[SELF])
        plain = text_event("やあ", group="Cother")
        registered = text_event("@Claude やあ", mentionees=[SELF])
        for ev in (stranger, plain, registered):
            self.assertFalse(receiver.is_unregistered_group_mention(ev, GROUP, MEMBERS))


class MentionTextTest(unittest.TestCase):
    def test_strip_leading_mention(self):
        ev = text_event("@Claude 明日の天気は？", mentionees=[SELF])
        self.assertEqual(receiver.strip_self_mention(ev["message"]), "明日の天気は？")

    def test_strip_keeps_other_mentions(self):
        other = {"index": 8, "length": 5, "type": "user", "userId": "Utaro", "isSelf": False}
        ev = text_event("@Claude @たろう に伝えて", mentionees=[SELF, other])
        self.assertEqual(receiver.strip_self_mention(ev["message"]), "@たろう に伝えて")


class SignatureTest(unittest.TestCase):
    def test_signature(self):
        body = b'{"events":[]}'
        good = base64.b64encode(hmac.new(b"secret", body, hashlib.sha256).digest()).decode()
        self.assertTrue(shared.valid_signature("secret", body, good))
        self.assertFalse(shared.valid_signature("secret", body, "x" + good[1:]))
        self.assertFalse(shared.valid_signature("secret", body, ""))


class ImageTest(unittest.TestCase):
    def test_line_image_is_detected(self):
        self.assertTrue(receiver.is_line_image({"type": "image", "contentProvider": {"type": "line"}}))
        self.assertFalse(receiver.is_line_image({"type": "image", "contentProvider": {"type": "external"}}))
        self.assertFalse(receiver.is_line_image({"type": "text", "text": "やあ"}))

    def test_quoted_message_wins_over_recent_images(self):
        ev = {"timestamp": 1_000_000, "quotedMessageId": "q1"}
        self.assertEqual(worker.image_ids(ev, recent=lambda *a: ["r1"]), ["q1"])

    def test_recent_images_are_used_without_quote(self):
        seen = []
        ev = {"timestamp": 1_000_000}
        ids = worker.image_ids(ev, recent=lambda before, window, limit: seen.append((before, window, limit)) or ["r1", "r2"])
        self.assertEqual(ids, ["r1", "r2"])
        self.assertEqual(seen, [(1_000_000, worker.IMAGE_WINDOW_SEC, worker.IMAGE_LIMIT)])

    def test_fetch_skips_text_quotes_and_unsupported(self):
        def fetch(token, mid):
            if mid == "text":
                raise RuntimeError("404")
            return {"jpg": (b"\xff\xd8", "image/jpeg"), "heic": (b"x", "image/heic"),
                    "big": (b"x" * (shared.IMAGE_MAX_BYTES + 1), "image/png")}[mid]
        images = worker.fetch_images("t", ["text", "jpg", "heic", "big"], fetch=fetch)
        self.assertEqual(images, [{"format": "jpeg", "data": "/9g="}])

    def test_history_photos_newest_first_within_limit(self):
        pairs = [("m1", ["a", "b"]), ("m2", ["c", "d", "e"]), ("now", ["x"])]
        seen = []
        picked = worker.history_image_ids({"timestamp": 100_000_000, "messageId": "now"}, ["x"],
                                          recent=lambda since, before: seen.append((since, before)) or pairs)
        self.assertEqual(picked, {"m2": ["c", "d", "e"]})
        self.assertEqual(seen, [(100_000_000 - worker.HISTORY_IMAGE_WINDOW_SEC * 1000, 100_000_000)])

    def test_history_photos_fill_remaining_budget(self):
        pairs = [("m1", ["a", "b"]), ("m2", ["c"])]
        picked = worker.history_image_ids({"timestamp": 1, "messageId": "now"}, [], recent=lambda *a: pairs)
        self.assertEqual(picked, {"m2": ["c"], "m1": ["a", "b"]})

    def test_history_photos_skip_when_full_or_lookup_fails(self):
        self.assertEqual(worker.history_image_ids({"timestamp": 1, "messageId": "now"}, ["1", "2", "3", "4"],
                                                  recent=lambda *a: [("m1", ["a"])]), {})

        def boom(*a):
            raise RuntimeError("ddb")
        self.assertEqual(worker.history_image_ids({"timestamp": 1, "messageId": "now"}, [], recent=boom), {})

    NAMES = {"Utaro": "たろう", "Uhanako": "はなこさん"}
    # 2026-11-18 10:19 JST と 11:00 JST（ミリ秒）
    T1019, T1100, T1200 = 1_794_964_740_000, 1_794_967_200_000, 1_794_970_800_000

    def _photos(self):
        return [{"id": "hanako1", "speaker": "Uhanako", "ts": self.T1019},
                {"id": "taro1", "speaker": "Utaro", "ts": self.T1100}]

    def test_named_person_photo_is_found_beyond_15_minutes(self):
        seen = []
        ev = {"timestamp": self.T1200, "text": "はなこの画像も予定みといて"}
        ids, labels = worker.referenced_images(ev, self.NAMES,
                                               recent=lambda since, before: seen.append((since, before)) or self._photos())
        self.assertEqual(ids, ["hanako1"])
        self.assertEqual(labels, {"hanako1": "11/18 10:19 はなこさんが送った写真"})
        self.assertEqual(seen, [(self.T1200 - worker.REFERENCE_WINDOW_SEC * 1000, self.T1200)])

    def test_unnamed_photo_reference_takes_newest(self):
        ev = {"timestamp": self.T1200, "text": "さっきの写真なに？"}
        ids, _ = worker.referenced_images(ev, self.NAMES, recent=lambda *a: self._photos())
        self.assertEqual(ids, ["hanako1", "taro1"])
        many = [{"id": f"p{i}", "speaker": "Uhanako", "ts": self.T1019 + i} for i in range(6)]
        ids, _ = worker.referenced_images(ev, self.NAMES, recent=lambda *a: many)
        self.assertEqual(ids, ["p2", "p3", "p4", "p5"])

    def test_named_person_without_photos_falls_back_to_all(self):
        ev = {"timestamp": self.T1200, "text": "たろうの写真みて"}
        only_risa = [p for p in self._photos() if p["speaker"] == "Uhanako"]
        ids, _ = worker.referenced_images(ev, self.NAMES, recent=lambda *a: only_risa)
        self.assertEqual(ids, ["hanako1"])

    def test_no_photo_word_means_no_lookup(self):
        def boom(*a):
            raise AssertionError("引かない")
        self.assertEqual(worker.referenced_images({"timestamp": 1, "text": "明日の予定は？"}, self.NAMES, recent=boom), ([], {}))

    def test_reference_lookup_failure_is_quiet(self):
        def boom(*a):
            raise RuntimeError("ddb")
        self.assertEqual(worker.referenced_images({"timestamp": 1, "text": "写真見て"}, self.NAMES, recent=boom), ([], {}))

    def test_fetch_attaches_labels(self):
        images = worker.fetch_images("t", ["a"], fetch=lambda t, m: (b"\xff\xd8", "image/jpeg"), labels={"a": "説明"})
        self.assertEqual(images, [{"format": "jpeg", "data": "/9g=", "label": "説明"}])

    def test_same_photo_is_not_sent_twice(self):
        picked = worker.history_image_ids({"timestamp": 1, "messageId": "now"}, ["q1"],
                                          recent=lambda *a: [("m1", ["q1", "b"])])
        self.assertEqual(picked, {"m1": ["b"]})


class DeliverTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self._reply, self._push = shared.line_reply, shared.line_push
        shared.line_reply = lambda token, rt, text: self.calls.append(("reply", rt))
        shared.line_push = lambda token, to, text: self.calls.append(("push", to))

    def tearDown(self):
        shared.line_reply, shared.line_push = self._reply, self._push

    def test_fast_answer_uses_free_reply(self):
        how = worker.deliver("t", GROUP, "rt", 1_000_000, "答え", now=lambda: 1_000 + 20)
        self.assertEqual((how, self.calls), ("reply", [("reply", "rt")]))

    def test_slow_answer_falls_back_to_push(self):
        how = worker.deliver("t", GROUP, "rt", 1_000_000, "答え", now=lambda: 1_000 + 70)
        self.assertEqual((how, self.calls), ("push", [("push", GROUP)]))

    def test_failed_reply_falls_back_to_push(self):
        def boom(token, rt, text):
            raise RuntimeError("expired")
        shared.line_reply = boom
        how = worker.deliver("t", GROUP, "rt", 1_000_000, "答え", now=lambda: 1_000 + 20)
        self.assertEqual((how, self.calls), ("push", [("push", GROUP)]))




class SessionIdTest(unittest.TestCase):
    def test_changes_with_agent_build(self):
        import worker
        old = worker.AGENT_BUILD
        try:
            worker.AGENT_BUILD = "aaaaaaaaaaaa"
            a = worker.session_id("C" + "0" * 32)
            worker.AGENT_BUILD = "bbbbbbbbbbbb"
            b = worker.session_id("C" + "0" * 32)
        finally:
            worker.AGENT_BUILD = old
        self.assertNotEqual(a, b)
        self.assertGreaterEqual(len(a), 33)


class MemoryTextTest(unittest.TestCase):
    def test_plain_talk_is_kept(self):
        self.assertEqual(shared.memory_text(" 帰りに牛乳お願いします "), "帰りに牛乳お願いします")

    def test_media_markers_and_empty_are_skipped(self):
        self.assertIsNone(shared.memory_text("[image]"))
        self.assertIsNone(shared.memory_text("  "))

    def test_secrets_are_never_stored(self):
        self.assertIsNone(shared.memory_text("マイナンバーの暗証番号は 1234"))
        self.assertIsNone(shared.memory_text("Wi-Fi の PASSWORD を変えた"))

    def test_urls_contacts_and_codes_are_masked(self):
        text = shared.memory_text("これ https://example.com/a?b=1 と a.b@example.com と 090-1234-5678 と ABCD-123456-EFGH")
        self.assertEqual(text, "これ [URL] と [メールアドレス] と [電話番号] と [コード]")

    def test_times_and_dates_survive(self):
        self.assertEqual(shared.memory_text("930におこして 2026-12-02 の13:50"), "930におこして 2026-12-02 の13:50")

    def test_session_is_one_day_in_japan(self):
        self.assertEqual(shared.memory_session(1_794_582_000_000), shared.memory_session(1_794_582_000_000 + 3600_000))
        self.assertTrue(shared.memory_session(0).startswith("line-family-1970"))

    def test_memory_targets_are_per_person_and_family(self):
        old = (shared.MEMORY_ID, shared.TALKS_MEMORY_ID)
        try:
            shared.MEMORY_ID, shared.TALKS_MEMORY_ID = "mem-people", "mem-talks"
            self.assertEqual(shared.memory_targets("Uhanako"), [("mem-people", "Uhanako"), ("mem-talks", "family")])
            shared.TALKS_MEMORY_ID = ""
            self.assertEqual(shared.memory_targets("Uhanako"), [("mem-people", "Uhanako")])
        finally:
            shared.MEMORY_ID, shared.TALKS_MEMORY_ID = old

    def test_chat_is_kept_seven_days(self):
        self.assertEqual(shared.CHAT_TTL_SEC, 7 * 24 * 3600)

    def test_remember_does_nothing_without_memory(self):
        self.assertFalse(shared.remember("Uhanako", "はなこさん", "こんにちは", 1_000_000))


class AsksTest(unittest.TestCase):
    def test_only_family_lines_are_returned(self):
        items = [
            {"sk": "1794582000000#a", "kind": "talk", "speaker": "Uhanako", "text": "2月上旬で"},
            {"sk": "1794582060000#b", "kind": "bot", "speaker": "bot", "text": "了解です"},
            {"sk": "1794582120000#c", "kind": "post", "speaker": "claude-code-ask", "text": "別の質問"},
            {"sk": "1794582180000#d", "kind": "mention", "speaker": "Uhanako", "text": "それで", "media": ""},
            {"sk": "1794582240000#e", "kind": "talk", "speaker": "Ux", "text": "[image]", "media": "image"},
        ]
        lines = asks.reply_lines(items, {"Uhanako": "はなこさん"})
        self.assertEqual([(l["who"], l["text"]) for l in lines], [("はなこさん", "2月上旬で"), ("はなこさん", "それで"), ("家族", "（写真）")])

    def test_reply_lines_are_capped(self):
        items = [{"sk": f"{1794582000000 + i}#x{i}", "kind": "talk", "speaker": "U", "text": str(i)} for i in range(50)]
        self.assertEqual(len(asks.reply_lines(items, {})), asks.REPLY_LIMIT)


if __name__ == "__main__":
    unittest.main()