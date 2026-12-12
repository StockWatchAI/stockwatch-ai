"""Exercise the published records with fixed model classifications, without network access."""

import unittest
from unittest import mock

from test_security import Database, Document, load_script


class DigestQualityTests(unittest.TestCase):
    def setUp(self):
        self.digest = load_script("sector_digest")
        self.pilot = {
            "published_at": self.digest.datetime.now(self.digest.UTC),
            "title": "12自治体がClaudeの業務利用を検証",
            "source": "アンドドット",
            "description": "参加した自治体は文案作成の手順を試し、利用例を報告した。",
            "lang": "ja",
            "url": "https://example.org/customer-trial",
            "tickers": ["AMZN"],
        }

    def select(self, articles, decisions):
        with mock.patch.object(self.digest, "_call", return_value=decisions):
            return self.digest.select(None, {}, articles)

    def test_feed_uses_publication_time_and_preserves_the_digest_window(self):
        d = self.digest
        now = self.pilot["published_at"]
        since = now - d.timedelta(hours=30)
        def article(title, hours, source="Reuters"):
            return dict(self.pilot, lang="en", title=title, url=title, source=source,
                        description="", published_at=now - d.timedelta(hours=hours))
        young = article("AI chip factory opens", 1, "Trade journal")
        older = article("OpenAI releases model", 6)
        archive = article("Nvidia expands production", 15)
        invalid = [dict(self.pilot, published_at=None), article("TSMC profit grows", -1)]
        items = invalid + [archive, older, young]
        self.assertEqual(d.preprocess(items, since, now=now, feed_only=True), [young, older])
        self.assertEqual(d.preprocess(items, since, now=now), [young, older, archive])
        summary = dict(title_ja="記事", title_en="Title", summary_en="Summary", summary_ja="要約")
        self.assertEqual(d.to_feed_docs(invalid, [summary, summary], {}, now), [])

    def test_already_published_articles_do_not_consume_the_local_quota(self):
        d = self.digest
        now = self.pilot["published_at"]
        new = dict(self.pilot, title="生成AI半導体の新工場が稼働", url="new")
        old = dict(self.pilot, title="キオクシアがメモリ増産を発表", url="old")
        with mock.patch.object(d, "LOCAL_RESERVED", 1), mock.patch.object(
            d, "already_processed", side_effect=[{d.url_hash("old")}, set()]
        ) as check:
            result = d.preprocess([old, new], now - d.timedelta(hours=30), now=now, db=object())
        self.assertEqual(result, [new])
        self.assertEqual(check.call_count, 2)

    @staticmethod
    def decision(index, scope, category="product"):
        return {"index": index, "scope": scope, "category": category, "tags": ["anthropic", "ai_market"]}

    def test_customer_trial_cannot_publish_as_an_investment_event_in_either_language(self):
        english = dict(self.pilot, lang="en", title="US city trials Claude", source="City",
                       description="The city tested drafting form letters with its staff.",
                       url="https://example.org/us-trial")
        decisions = {"picks": [self.decision(1, "customer_use")],
                     "local_picks": [self.decision(0, "customer_use"), self.decision(0, "customer_use")]}
        selected = self.select([self.pilot, english], decisions)
        self.assertEqual(len(selected), 2)
        summaries = [dict(title_ja="記事", summary_ja="要約", title_en="Title", summary_en="Summary")] * 2
        records = self.digest.to_feed_docs(selected, summaries, {}, self.digest.datetime.now(self.digest.UTC))
        self.assertEqual(len(records), 2)
        for _, record in records:
            self.assertEqual(record["tags"], ["ai_enterprise"])
            self.assertEqual(record["category"], "howto")
        for article in selected:
            self.assertEqual(article["tickers"], [])
        self.assertEqual(self.digest.to_rows(selected, summaries, {})[0]["tickers"], [])

    def test_customer_trial_with_only_a_headline_leaves_local_slot_empty(self):
        for excerpt in ("", self.pilot["title"], self.pilot["title"] + " - " + self.pilot["source"]):
            with self.subTest(excerpt=excerpt):
                picked = self.select([dict(self.pilot, description=excerpt)],
                                     {"picks": [], "local_picks": [self.decision(0, "customer_use")]})
                self.assertEqual(picked, [])

    def test_disclosed_supplier_event_keeps_company_coverage_in_japan(self):
        # Fictional positive control: issuer announces binding terms and revises guidance.
        contract = dict(self.pilot, title="クラウド事業者が日本で3年契約、通期見通しを改定",
                        source="開示資料", tickers=["EXMP"],
                        description="受注企業が年間売上の5%に相当する契約の締結と予想の改定額を開示した。")
        decision = dict(self.decision(0, "reported_event"), tags=["ai_market"])
        selected = self.select([contract], {"local_picks": [decision]})
        self.assertEqual(selected[0]["tags"], ["ai_market"])
        self.assertEqual(selected[0]["tickers"], ["EXMP"])

    def test_summary_receives_only_article_excerpt_and_evidence_scope(self):
        other = dict(self.pilot, scope="reported_event", description=self.pilot["title"])
        with mock.patch.object(self.digest, "_call", return_value={"items": [{}, {}]}) as model:
            self.digest.summarize(None, {}, [dict(self.pilot, scope="customer_use"), other])
        prompt = model.call_args.kwargs["prompt"]
        self.assertIn("scope=customer_use", prompt)
        self.assertIn(self.pilot["description"], prompt)
        self.assertIn("scope=reported_event", prompt)
        self.assertIn("(headline only)", prompt)

    def test_non_latin_titles_remain_distinct_and_width_variants_deduplicate(self):
        title = self.digest.title_key
        self.assertNotEqual(title("Claudeの自治体導入"), title("Claudeの価格改定"))
        self.assertNotEqual(title("輸出規制を発表"), title("輸出規制を解除"))
        self.assertEqual(title("Ｃｌａｕｄｅの価格改定"), title("Claude の価格改定"))

    def test_rss_roundup_headlines_are_not_body_evidence(self):
        def excerpt(markup, google_news=True):
            xml = ("<rss><channel><item><title>Story</title><link>https://example.org/story</link>"
                   f"<description><![CDATA[{markup}]]></description></item></channel></rss>")
            return self.digest.parse_feed(xml, google_news=google_news)[0]["description"]

        self.assertFalse(excerpt('<ol><li><a href="/other">Other deal</a></li></ol>'))
        self.assertFalse(excerpt('<a href="/article">Article</a> <font>Publisher</font>'))
        self.assertIn("issued guidance", excerpt('The company issued guidance in its <a href="/ir">filing</a>.'))
        self.assertIn("Other deal", excerpt('<ul><li>Other deal</li></ul>', google_news=False))


class MorningQualityTests(unittest.TestCase):
    def test_selected_link_and_writing_material_come_from_one_relevant_source(self):
        module = load_script("morning_briefing")
        data = [
            {"related": "MSFT", "headline": "Unrelated issuer", "source": "Reuters", "url": "wrong"},
            {"related": "AAPL", "headline": "Opinion", "source": "Motley Fool", "url": "opinion"},
            {"related": "MSFT,AAPL", "headline": "Apple reports", "source": "Reuters", "url": "right",
             "summary": "Apple provided its revenue outlook."},
        ]
        with mock.patch.object(module.requests, "get", create=True) as get:
            get.return_value.json.return_value = data
            articles = module.get_news("AAPL")
        self.assertEqual(articles, [{"headline": "Apple reports", "url": "right", "source": "Reuters",
                                     "excerpt": "Apple provided its revenue outlook."}])

    def test_missing_article_yields_price_only_notification_without_model_call(self):
        module = load_script("morning_briefing")
        module.db = Database([Document({"watchlist": ["AAPL"], "fcmToken": "test-only"})])
        module.get_quote = mock.Mock(return_value={"price": 100, "change_pct": 2})
        module.get_news = mock.Mock(return_value=[])
        module.summarize = mock.Mock()
        module.main()
        module.summarize.assert_not_called()
        notification = module.messaging.send.call_args.args[0]
        self.assertEqual(notification["data"]["url"], "")
        self.assertIn("100", notification["notification"]["body"])


if __name__ == "__main__":
    unittest.main()
