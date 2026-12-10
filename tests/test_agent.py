"""エージェント側の、モデルを呼ばない部分を確かめる（履歴の組み立てと LINE 向けの後処理）。

strands などの依存が要るので、npm run test:agent（uv が依存を入れて走らせる）で実行する。
"""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent"))
os.environ.setdefault("AWS_DEFAULT_REGION", "ap-northeast-1")

import history  # noqa: E402
import knowledge  # noqa: E402
import main  # noqa: E402
import memory  # noqa: E402
import prompt  # noqa: E402
import trips  # noqa: E402

trips._cache["at"] = float("inf")  # テストでは SSM を読まない（旅の設定なし）

NAMES = {"Um": "たろう", "Ul": "はなこさん"}


def item(ts, kind, speaker, text, mid=None):
    return {"sk": f"{ts:013d}#{mid or ts}", "kind": kind, "speaker": speaker, "text": text}


class HistoryTest(unittest.TestCase):
    def test_turns_alternate_and_skip_plain_talk(self):
        items = [
            item(1, "mention", "Ul", "明日の予定は？"),
            item(2, "bot", "bot", "10時から会議です"),
            item(3, "talk", "Um", "了解"),
            item(4, "post", "claude-code", "21時に帰ります"),
            item(5, "mention", "Um", "ありがとう", mid="now"),
        ]
        messages = history.to_messages(items, NAMES, exclude_message_id="now")
        self.assertEqual([m["role"] for m in messages], ["user", "assistant"])
        self.assertEqual(messages[0]["content"][0]["text"], "はなこさん: 明日の予定は？")
        self.assertEqual(messages[1]["content"][0]["text"], "10時から会議です\n21時に帰ります")

    def test_history_never_starts_with_assistant_or_ends_with_user(self):
        items = [item(1, "post", "claude-code", "連絡です"), item(2, "mention", "Ul", "はい")]
        self.assertEqual(history.to_messages(items, NAMES), [])

    def test_earlier_photos_return_to_their_turn(self):
        items = [
            item(1, "mention", "Ul", "これでどう？", mid="m1"),
            item(2, "bot", "bot", "ノミの可能性が高いです"),
            item(3, "mention", "Um", "ブユじゃないの？", mid="now"),
        ]
        messages = history.to_messages(items, NAMES, exclude_message_id="now",
                                       history_images={"m1": [{"format": "jpeg", "data": "/9g="}]})
        self.assertEqual([m["role"] for m in messages], ["user", "assistant"])
        self.assertIn("写真1枚が添えられていた", messages[0]["content"][0]["text"])
        self.assertEqual(messages[0]["content"][1], {"image": {"format": "jpeg", "source": {"bytes": b"\xff\xd8"}}})

    def test_photos_survive_merged_user_turns(self):
        items = [
            item(1, "mention", "Ul", "これ見て", mid="m1"),
            item(2, "mention", "Um", "どう？", mid="m2"),
            item(3, "bot", "bot", "蚊です"),
        ]
        messages = history.to_messages(items, NAMES, history_images={"m1": [{"format": "png", "data": "/9g="}]})
        self.assertEqual(len(messages[0]["content"]), 2)
        self.assertIn("どう？", messages[0]["content"][0]["text"])


class DigestTest(unittest.TestCase):
    def test_digest_keeps_plain_talk_and_drops_current_question(self):
        items = [
            item(1, "talk", "Ul", "なんか虫に刺された"),
            {**item(2, "talk", "Ul", "[image]"), "media": "image"},
            item(3, "bot", "bot", "ノミの\n可能性"),
            item(4, "mention", "Um", "はなこのやつ大丈夫？", mid="now"),
        ]
        lines = history.digest(items, NAMES, exclude_message_id="now").split("\n")
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].endswith("はなこさん: なんか虫に刺された"))
        self.assertTrue(lines[1].endswith("はなこさん: （写真）"))
        self.assertTrue(lines[2].endswith("Claude: ノミの 可能性"))

    def test_claude_code_question_is_labelled(self):
        items = [item(1, "post", "claude-code-ask", "お米はいつ届くといい？"), item(2, "post", "claude-code", "21時に帰ります")]
        lines = history.digest(items, NAMES).split("\n")
        self.assertIn("Claude（Claude Code からの質問）: お米はいつ届くといい？", lines[0])
        self.assertTrue(lines[1].endswith("Claude: 21時に帰ります"))

    def test_digest_is_capped(self):
        items = [item(i, "talk", "Um", "あ" * 300) for i in range(1, 60)]
        lines = history.digest(items, NAMES).split("\n")
        self.assertEqual(len(lines), history.DIGEST_LIMIT)
        self.assertTrue(all(len(x) <= history.DIGEST_LINE_CHARS + 1 for x in lines))

    def test_prompt_includes_recent_chat(self):
        text = prompt.build(datetime(2026, 11, 15, 17, 7), recent="11/14 11:52 はなこさん: なんか虫に刺された")
        self.assertIn("## 直近のグループの会話", text)
        self.assertIn("なんか虫に刺された", text)
        self.assertNotIn("## 直近のグループの会話（", prompt.build(datetime(2026, 11, 15, 17, 7)))


class InputTest(unittest.TestCase):
    def test_text_only_stays_text(self):
        self.assertEqual(main.build_input("はなこさん: やあ", []), "はなこさん: やあ")

    def test_images_become_content_blocks(self):
        blocks = main.build_input("たろう: これ何？", [{"format": "jpeg", "data": "/9g="}])
        self.assertIn("写真1枚を添えます", blocks[0]["text"])
        self.assertEqual(blocks[1], {"image": {"format": "jpeg", "source": {"bytes": b"\xff\xd8"}}})


    def test_labeled_images_say_who_and_when(self):
        blocks = main.build_input("たろう: はなこの画像も予定みといて",
                                  [{"format": "jpeg", "data": "/9g=", "label": "11/18 10:19 はなこさんが送った写真"}])
        self.assertIn("1枚目: 11/18 10:19 はなこさんが送った写真", blocks[0]["text"])
        self.assertEqual(len(blocks), 2)


class PromptTest(unittest.TestCase):
    def test_owner_name_is_filled(self):
        text = prompt.build(datetime(2026, 11, 10, 20, 5), owner="たろう")
        self.assertIn("たろうのメール（Gmail）", text)
        self.assertNotIn("{owner}", text)

    def test_now_has_weekday(self):
        self.assertIn("2026年11月10日（火）20:05", prompt.build(datetime(2026, 11, 10, 20, 5)))

    def test_plain_removes_markdown(self):
        text = "## 予定\n**10時** 会議\n- 牛乳\n[店](https://example.com)"
        self.assertEqual(prompt.plain(text), "予定\n10時 会議\n・牛乳\n店 https://example.com")

    def test_remembered_things_are_marked_as_reference(self):
        text = prompt.build(datetime(2026, 11, 14, 9, 0), ["はなこさんの好み: 本マグロのお刺身"])
        self.assertIn("\n## 覚えていること\n", text)
        self.assertIn("- はなこさんの好み: 本マグロのお刺身", text)
        self.assertNotIn("\n## 覚えていること\n", prompt.build(datetime(2026, 11, 14, 9, 0)))


class MemoryTest(unittest.TestCase):
    def test_each_member_has_a_shelf_plus_family(self):
        self.assertEqual(memory.namespaces(NAMES), [("/people/Um/preferences", "たろう"),
                                                    ("/people/Ul/preferences", "はなこさん"), ("/family/facts", "")])

    def test_preference_json_is_read_as_a_sentence(self):
        self.assertEqual(memory.record_text('{"context":"c","preference":"辛いものが苦手","categories":["食"]}'), "辛いものが苦手")
        self.assertEqual(memory.record_text("蒼一は新幹線が好き"), "蒼一は新幹線が好き")

    def test_line_says_whose_preference(self):
        self.assertEqual(memory.line({"who": "はなこさん", "text": "辛いものが苦手"}), "はなこさんの好み: 辛いものが苦手")
        self.assertEqual(memory.line({"who": "", "text": "幼稚園のお迎えは13時50分"}), "幼稚園のお迎えは13時50分")

    def test_recall_is_empty_without_memory(self):
        self.assertEqual(memory.recall("好きな食べ物", NAMES), [])


class TalksTest(unittest.TestCase):
    def test_summary_xml_becomes_plain_text(self):
        raw = '<topic name="年末の旅行">\n箱根に2泊で行く案が出た。\n</topic>\n\n<topic name="買い物">牛乳を頼んだ。</topic>'
        self.assertEqual(memory.talk_text(raw), "【年末の旅行】\n箱根に2泊で行く案が出た。\n【買い物】牛乳を頼んだ。")

    def test_day_comes_from_namespace(self):
        self.assertEqual(memory.talk_day(["/talks/family/line-family-20261105/"]), "11/5")
        self.assertEqual(memory.talk_day([]), "")

    def test_markdown_summary_becomes_plain_text(self):
        raw = "## 年末旅行の計画\n\n### 行き先\n- **はなこさんの希望で箱根**に決定。\n- 12月28日から2泊。"
        self.assertEqual(memory.talk_text(raw), "【年末旅行の計画】\n【行き先】\n・はなこさんの希望で箱根に決定。\n・12月28日から2泊。")

    def test_whole_day_summary_replaces_chunks_of_the_same_day(self):
        def rec(i, day, kind, text):
            return {"memoryRecordId": i, "namespaces": [f"/talks/family/line-family-{day}/"], "content": {"text": text},
                    "metadata": {"x-amz-agentcore-memory-recordType": {"stringValue": kind}}}
        found = memory.pick_talks([rec("a", "20261105", "BASE", "<topic name=\"旅行\">箱根</topic>"),
                                   rec("b", "20261105", "FULL_SESSION", "## 旅行\n箱根に決定"),
                                   rec("c", "20261020", "BASE", "<topic name=\"買い物\">牛乳</topic>")])
        self.assertEqual([(t["id"], t["day"]) for t in found], [("talk:b", "11/5"), ("talk:c", "10/20")])

    def test_search_is_empty_without_memory(self):
        self.assertEqual(memory.search_talks("旅行"), [])


class KnowledgeTest(unittest.TestCase):
    def test_results_are_joined_and_trimmed(self):
        out = knowledge.format_results([{"content": {"text": "a" * 900}}, {"content": {"text": " b "}}, {"content": {}}])
        self.assertEqual(out, "a" * 700 + "\n---\nb")

    def test_no_hit_is_said_plainly(self):
        self.assertIn("見つかりませんでした", knowledge.format_results([]))


class TripPromptTest(unittest.TestCase):
    TRIPS = trips.parse('[{"place": "サンフランシスコ", "start": "2026-11-29T17:05:00+09:00", '
                        '"end": "2026-12-06T05:05:00+09:00", "utcOffset": -8}]')

    def test_local_time_is_told_only_while_away(self):
        jst = timezone(timedelta(hours=9))
        away = prompt.build(datetime(2026, 12, 2, 11, 20, tzinfo=jst), trip_list=self.TRIPS)
        self.assertIn("現地時間 12/1（火）18:20", away)
        self.assertIn("日本は現地より17時間進んでいる", away)
        self.assertIn("日本へ戻るのは日本時間 12/6（日）05:05", away)
        home = prompt.build(datetime(2026, 12, 6, 5, 5, tzinfo=jst), trip_list=self.TRIPS)
        self.assertNotIn("渡航中（", home)

    def test_broken_rows_are_dropped(self):
        self.assertEqual(len(trips.parse('[{"place": "x"}, {"place": "y", "start": "2026-01-01T00:00:00+09:00", '
                                         '"end": "2026-01-02T00:00:00+09:00", "utcOffset": 1}]')), 1)


if __name__ == "__main__":
    unittest.main()
