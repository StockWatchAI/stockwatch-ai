import json
import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock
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
