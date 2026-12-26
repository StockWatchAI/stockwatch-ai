import json
import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from test_security import load_script

n = load_script("stock_news")


class MorningTest(unittest.TestCase):
    def setUp(self):
        self.data = dict(fcmToken="fake", morningNewsEnabled=True, watchlist=["NVDA", "TSLA", "7203.T"],
                         morningNewsSymbols=["TSLA", "NVDA", "REMOVED", "7203.T"],
                         morningTopics=["earnings", {}, "private"], morningPriority=["NVDA"])
        self.now = datetime(2026, 12, 19, 22, tzinfo=UTC)
        self.day = "2026-12-20"
        ts = self.now.timestamp()
        self.news = [dict(datetime=ts-i, source="Reuters", headline=title, url=f"https://example.org/{i}")
                     for i, title in enumerate(["Product launch", "Earnings jump", "AI chip factory"])]
        self.rows = n.candidates(self.news, self.now)

    def test_opt_in_only(self):
        for flag in [False, 1, None, "true"]:
            self.assertFalse(n.eligible(dict(self.data, morningNewsEnabled=flag), self.day))
        self.assertFalse(n.eligible(dict(self.data, morningDeliveryDay=self.day), self.day))
        self.assertFalse(n.eligible(dict(self.data, fcmToken=""), self.day))
        self.assertFalse(n.eligible(dict(self.data, watchlist=[]), self.day))
        self.assertEqual(n.preferences(self.data), (["TSLA", "NVDA", "7203.T"], {"NVDA"}, {"earnings"}))

    def test_rank_by_interest_and_holding(self):
        for topic, headline in [("earnings", "Earnings jump"), ("products", "Product launch"), ("chips", "AI chip factory")]:
            p = n.preferences(dict(self.data, morningTopics=[topic]))
            report = n.build_report(p, {"TSLA": self.rows, "NVDA": self.rows}, self.day)
            first, other, missing = report["items"]
            self.assertEqual((first["symbol"], first["headline"]), ("NVDA", headline))
            self.assertNotEqual(first["url"], other["url"])
            self.assertEqual(missing["status"], "unavailable")
            self.assertIn(headline, n.notification(self.data, report)[1])
            self.assertNotIn("excerpt", first)
        self.assertFalse(n.preferences(dict(self.data, morningMuted=["earnings"]))[2])

    def test_publication_and_empty(self):
        row = self.news[0]
        invalid = [dict(row, datetime=row["datetime"]+seconds) for seconds in (1, -86400)]
        self.assertFalse(n.candidates(invalid+[dict(row, url="file:///tmp/f")], self.now))
        p = n.preferences(self.data)
        report = n.build_report(p, {s: [] for s in p[0]}, self.day)
        self.assertTrue(all(x["status"] == "empty" for x in report["items"]))

    def test_fx_requires_explicit_consent_and_works_without_stocks(self):
        only_fx = dict(self.data, watchlist=[], morningIncludeFX=True)
        self.assertEqual(n.preferences(only_fx)[0], ["USD/JPY"])
        for bad in [None, False, "true", 1]:
            self.assertIsNone(n.preferences(dict(only_fx, morningIncludeFX=bad)))
        self.assertFalse(n.eligible(dict(only_fx, morningNewsEnabled=False), self.day))
        self.assertFalse(n.eligible(dict(only_fx, morningDeliveryDay=self.day), self.day))
        self.assertNotIn(n.FX, n.preferences(self.data)[0])
        mock_rows = [dict(self.news[0], headline=t) for t in
                     ["ドル円の動き", "豪ドル円の動き", "ドル円の予想", "円相場を換算", "暗号資産", "日銀が会合"]]
        with patch.object(n, "rss_stories", return_value=mock_rows):
            self.assertEqual(n.fetch(n.FX, self.now), mock_rows[:1])

    def test_holdings_and_fx_in_one_notification(self):
        data = dict(self.data, morningIncludeFX=True)
        prefs = n.preferences(data)
        fx = dict(self.rows[0], url="https://example.org/fx", headline="円相場の動き", summary="円相場の要約")
        pool = {"NVDA": self.rows, "TSLA": self.rows, n.FX: [fx]}
        report = n.build_report(prefs, pool, self.day)
        title, body = n.notification(data, report)
        self.assertIn("3件", title)
        self.assertIn("NVDA", body)
        self.assertIn("USD/JPY  円相場の要約", body)
        self.assertIn("円相場の動き", n.notification(dict(data, language="english"), report)[1])
        doc, db, messaging = Mock(), Mock(), Mock()
        doc.reference.get.return_value.to_dict.return_value = self.data
        self.assertFalse(n.deliver(doc, prefs, report, db, messaging, 123))
        doc.reference.get.return_value.to_dict.return_value = data
        self.assertTrue(n.deliver(doc, prefs, report, db, messaging, 123))
        messaging.send.assert_called_once()
        self.assertEqual(doc.reference.update.call_args.args[0]["morningNewsReport"], report)

    def test_holding_leads_even_when_another_stock_matches_more_topics(self):
        data = dict(self.data, morningIncludeFX=True, morningTopics=["ai", "chips", "products"])
        prefs = n.preferences(data)
        pool = {"NVDA": [self.rows[1]], "TSLA": [dict(self.rows[2], importance=2)]}
        report = n.build_report(prefs, pool, self.day)
        self.assertTrue(n.notification(data, report)[1].startswith("NVDA"))

    def test_no_duplicate_or_empty_alert(self):
        data = dict(self.data, morningIncludeFX=True, morningNewsSymbols=["NVDA"])
        prefs = n.preferences(data)
        pool = {"NVDA": self.rows[:1], n.FX: self.rows[:1]}
        report = n.build_report(prefs, pool, self.day)
        self.assertEqual([r["status"] for r in report["items"]], ["story", "shared"])
        self.assertEqual(n.notification(data, report)[1].count(self.rows[0]["headline"]), 1)
        tomorrow = n.build_report(prefs, pool, "2026-12-21", report)
        self.assertEqual([r["status"] for r in tomorrow["items"]], ["empty", "empty"])
        doc, db, messaging = Mock(), Mock(), Mock()
        doc.reference.get.return_value.to_dict.return_value = data
        outage = n.build_report(prefs, {}, self.day)
        self.assertFalse(n.deliver(doc, prefs, outage, db, messaging, 123))
        doc.reference.update.assert_not_called()
        self.assertFalse(n.deliver(doc, prefs, tomorrow, db, messaging, 123))
        doc.reference.update.assert_called_once()
        messaging.send.assert_not_called()

    def test_provider_boundaries(self):
        client = Mock()
        client.messages.create.return_value.content = [Mock(text=json.dumps([
            dict(id=0, relevant=False), dict(id=1, relevant=True, importance=2, topics=["fx", "other"],
                 url="https://not-used.example/", ja="増益を発表した。"), dict(id=-1, relevant=True)]))]
        row, = n.classify(client, "NVDA", self.rows)
        self.assertEqual(row["url"], self.news[1]["url"])
        self.assertEqual(row["topics"], ["earnings", "fx"])
        self.assertEqual(row["summary"], "増益を発表した。")
        self.assertNotIn("url", client.messages.create.call_args.kwargs["messages"][0]["content"])

    def test_claim_before_send_recheck_and_retry(self):
        doc, db, messaging = Mock(), Mock(), Mock()
        ref = doc.reference
        ref.get.return_value.to_dict.return_value = dict(self.data, morningNewsEnabled=False)
        p = n.preferences(self.data)
        report = n.build_report(p, {"NVDA": self.rows}, self.day)
        def send():
            return n.deliver(doc, p, report, db, messaging, 123)
        self.assertFalse(send())
        ref.get.return_value.to_dict.return_value = self.data
        messaging.send.side_effect = RuntimeError()
        with self.assertRaises(RuntimeError):
            send()
        self.assertEqual(ref.update.call_args.args[0], {"morningDeliveryDay": None})
        messaging.send.side_effect = None
        self.assertTrue(send())
        self.assertEqual(ref.update.call_args.args[0]["morningDeliveryDay"], self.day)
        self.assertEqual(messaging.Message.call_args.kwargs["data"]["type"], "stock_news_report")
        ref.get.return_value.to_dict.return_value = dict(self.data, morningDeliveryDay=self.day)
        self.assertFalse(send())
        self.assertEqual(messaging.send.call_count, 2)
