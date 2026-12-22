"""荷物メールの抜き出しを確かめる（Gmail にも AWS にもつながない）。

見本の文面は実際のメールの形をまねた作りもの（名前・番号・品名は架空）。
"""

import os
import sys
import unittest
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent"))
os.environ.setdefault("AWS_DEFAULT_REGION", "ap-northeast-1")

import deliveries as d  # noqa: E402

JST = timezone(timedelta(hours=9))
TUE = datetime(2026, 11, 17, 17, 18, tzinfo=JST)

AMAZON_SHIPPED = """注文履歴
 荷物が発送されました。
注文済み
発送済み
配達中
配達済み
木曜日にお届け
山田 - 東京都
注文番号
503-1111111-2222222
* テスト用 ふわふわタオル 3枚セット ブルー とても長い品名がここに続きます
 数量: 1
 3878 JPY
合計
4538 JPY
"""

YAMATO_PLAN = """山田 太郎 様
ヤマト運輸をご利用いただきありがとうございます。
Ａｍａｚｏｎ．ｃｏ．ｊｐ 様からのお荷物を 【11月19日(木) まで】 にお届け予定です。（受取方法：自宅宅配ボックス）
＜お荷物情報＞
■品名：Amazon発送商品
■送り状番号：1234-5678-9012
"""

YAMATO_DONE = """山田 太郎 様
お荷物の配達を完了いたしました。
■お届け完了日時
11月19日(木) 14時26分
■送り状番号
1234-5678-9012
"""

SAGAWA_PLAN = """山田太郎 様
■お届け予定日時
2026/11/18（水） 時間指定なし
【お荷物情報】
■ご依頼主様 ：㈱テスト釣具店
■輸送サービス名 ：宅配便
■お問い合せ送り状No. ：111122223333
"""

YODOBASHI_SHIPPED = """■■ご注文商品出荷のお知らせ■■
【ご注文番号】 1234567890
・お届け先のお名前 山田 太郎 様
・商品のお届け先 東京都どこか1-2-3
【ご注文金額】今回出荷のお買い物合計金額 5,438 円
【今回出荷の商品】
・「テスト 保湿化粧水 しっとりタイプ 詰替用 150mL」
 1 点 638 円
・「テスト 歯みがきジ
 ェル」
 1 点 1,090 円
"""

RAKUTEN_DELAY = """ 山田 太郎 様
ご注文商品がただいま欠品しており、当店からの発送が2027年1月中旬頃を予定しております。
[注文番号] 123456-20261114-0000000001
"""


class ParseTest(unittest.TestCase):
    def test_amazon_weekday_due(self):
        p = d.parse('"Amazon.co.jp" <shipment-tracking@amazon.co.jp>', "発送済み：「テスト用 ふわふわタオル...」",
                    AMAZON_SHIPPED, TUE)
        self.assertEqual(p["status"], "発送済み")
        self.assertEqual(p["due"], date(2026, 11, 19))  # 火曜のメールの「木曜日」
        self.assertEqual(p["item"], "テスト用 ふわふわタオル")
        self.assertEqual(p["shop"], "Amazon")

    def test_amazon_more_items_and_today(self):
        p = d.parse("<shipment-tracking@amazon.co.jp>", "配達中:「テスト品...」とその他1点の商品",
                    "本日お届け\n注文番号\n503-1111111-3333333", TUE)
        self.assertEqual((p["status"], p["due"], p["more"]), ("配達中", TUE.date(), 1))

    def test_amazon_out_for_delivery_wording(self):
        p = d.parse("<shipment-tracking@amazon.co.jp>", "配達中:「テスト品...」",
                    "荷物は配達中です。\n本日到着予定\n503-1111111-5555555", TUE)
        self.assertEqual(p["due"], TUE.date())

    def test_amazon_promo_is_ignored(self):
        self.assertIsNone(d.parse("<store-news@amazon.co.jp>", "おすすめ：「なにか」", "", TUE))

    def test_yamato_plan_and_shop(self):
        p = d.parse("<mail@kuronekoyamato.co.jp>", "お荷物お届けのお知らせ【受取の日時や場所をご指定ください】",
                    YAMATO_PLAN, TUE)
        self.assertEqual((p["status"], p["due"], p["when"], p["shop"]), ("お届け予定", date(2026, 11, 19), "まで", "Amazon.co.jp"))

    def test_yamato_done(self):
        p = d.parse("<mail@kuronekoyamato.co.jp>", "お荷物お届け完了のお知らせ", YAMATO_DONE, TUE + timedelta(days=2))
        self.assertEqual((p["status"], p["done"], p["when"]), ("配達済み", date(2026, 11, 19), "14:26"))

    def test_sagawa_plan(self):
        p = d.parse("<info@ds.sagawa-exp.co.jp>", "【お知らせ】お荷物お届け予定日", SAGAWA_PLAN, TUE)
        self.assertEqual((p["status"], p["due"], p["when"], p["carrier"]), ("お届け予定", date(2026, 11, 18), "", "佐川急便"))
        self.assertEqual(p["shop"], "(株)テスト釣具店")

    def test_yodobashi_items_wrap(self):
        p = d.parse("<otodoke@yodobashi.com>", "ヨドバシ・ドット・コム：ご注文商品出荷のお知らせ", YODOBASHI_SHIPPED, TUE)
        self.assertEqual((p["status"], p["more"]), ("発送済み", 1))
        self.assertTrue(p["item"].startswith("テスト 保湿化粧水"))

    def test_rakuten_delay_note(self):
        p = d.parse('"楽天市場店" <shop@shop.rakuten.co.jp>', "[テスト釣具WEBSHOP] 欠品のお詫びと発送予定日お知らせ",
                    RAKUTEN_DELAY, TUE)
        self.assertEqual((p["status"], p["shop"], p["note"]), ("発送準備中", "テスト釣具WEBSHOP", "発送予定 2027年1月中旬頃"))

    def test_login_notices_are_ignored(self):
        self.assertIsNone(d.parse("<no-reply@id.rakuten.co.jp>", "ログインのお知らせ", "", TUE))
        self.assertIsNone(d.parse("<no-reply@id.pf.japanpost.jp>", "ゆうIDログイン", "", TUE))


class PrivacyTest(unittest.TestCase):
    def test_output_has_no_numbers_address_or_price(self):
        mails = [
            ("<shipment-tracking@amazon.co.jp>", "発送済み：「テスト用 ふわふわタオル...」", AMAZON_SHIPPED),
            ("<mail@kuronekoyamato.co.jp>", "お荷物お届けのお知らせ", YAMATO_PLAN),
            ("<info@ds.sagawa-exp.co.jp>", "【お知らせ】お荷物お届け予定日", SAGAWA_PLAN),
            ("<otodoke@yodobashi.com>", "ヨドバシ・ドット・コム：ご注文商品出荷のお知らせ", YODOBASHI_SHIPPED),
        ]
        parcels = d.merge([d.parse(f, s, b, TUE) for f, s, b in mails])
        text = d.format_parcels(parcels, TUE.date())
        for secret in ("503-1111111-2222222", "1234-5678-9012", "111122223333", "1234567890", "山田", "東京都",
                       "JPY", "円", "4538"):
            self.assertNotIn(secret, text)
        self.assertIn("11/19（木）", text)
        self.assertIn("11/18（水）", text)


class MergeTest(unittest.TestCase):
    def test_later_done_wins_and_keeps_shop(self):
        plan = d.parse("<mail@kuronekoyamato.co.jp>", "お荷物お届けのお知らせ", YAMATO_PLAN, TUE)
        done = d.parse("<mail@kuronekoyamato.co.jp>", "お荷物お届け完了のお知らせ", YAMATO_DONE, TUE + timedelta(days=2))
        merged = d.merge([done, plan])
        self.assertEqual(len(merged), 1)
        self.assertEqual((merged[0]["status"], merged[0]["shop"]), ("配達済み", "Amazon.co.jp"))

    def test_older_mail_does_not_roll_back(self):
        a = d.parse("<shipment-tracking@amazon.co.jp>", "配達中:「テスト品...」", "本日お届け\n503-1111111-4444444", TUE)
        b = d.parse("<auto-confirm@amazon.co.jp>", "注文済み: 「テスト品...」", "木曜日にお届け\n503-1111111-4444444",
                    TUE - timedelta(days=1))
        merged = d.merge([a, b])
        self.assertEqual(merged[0]["status"], "配達中")

    def test_sections(self):
        today = date(2026, 11, 18)
        plan = d.parse("<info@ds.sagawa-exp.co.jp>", "【お知らせ】お荷物お届け予定日", SAGAWA_PLAN, TUE)
        old = d.parse("<mail@kuronekoyamato.co.jp>", "お荷物お届け完了のお知らせ",
                      YAMATO_DONE.replace("11月19日", "11月10日"), TUE)
        text = d.format_parcels(d.merge([plan, old]), today)
        self.assertIn("11/18（水） お届け予定 [(株)テスト釣具店・佐川急便]", text)
        self.assertNotIn("11/10", text)  # 3日より前に届いたものは出さない


if __name__ == "__main__":
    unittest.main()
