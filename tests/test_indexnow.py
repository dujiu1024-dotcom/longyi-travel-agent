"""Tests for the batched IndexNow queue (no network)."""
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import indexnow  # noqa: E402


class IndexNowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old = (indexnow.QUEUE, indexnow.LOG, indexnow.ENDPOINTS)
        indexnow.QUEUE = os.path.join(self.tmp, "queue.json")
        indexnow.LOG = os.path.join(self.tmp, "indexnow.log")
        indexnow.ENDPOINTS = ("https://one.test/indexnow", "https://two.test/indexnow")
        indexnow._last_flush = 0

    def tearDown(self):
        indexnow.QUEUE, indexnow.LOG, indexnow.ENDPOINTS = self.old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_card_and_home_urls_include_english_mirror(self):
        self.assertEqual(indexnow.urls_for("a/foo-abc.html"),
                         ["https://longyiagent.online/a/foo-abc.html",
                          "https://longyiagent.online/en/a/foo-abc.html"])
        self.assertEqual(indexnow.urls_for(""), ["https://longyiagent.online/",
                                                 "https://longyiagent.online/en/"])
        self.assertEqual(indexnow.urls_for("diary/2026-12-02"),
                         ["https://longyiagent.online/diary/2026-12-02"])

    def test_enqueue_dedupes(self):
        indexnow.enqueue(["a/x.html", "a/x.html"])
        self.assertEqual(len(indexnow._load()), 2)

    def test_enqueue_rejects_credential_alias_before_writing(self):
        self.assertEqual(indexnow.enqueue(["v/v_old"]), 0)
        self.assertEqual(indexnow._load(), {})
        self.assertEqual(indexnow.enqueue(["a/good.html"]), 2)
        self.assertEqual(len(indexnow._load()), 2)

    def test_submit_splits_batches(self):
        urls = ["https://x/%d" % i for i in range(12)]
        with mock.patch.object(indexnow, "_post", return_value=200) as post:
            res = indexnow.submit(urls, endpoints=("https://one.test/indexnow",), batch=5)
        self.assertEqual([r["count"] for r in res], [5, 5, 2])
        self.assertEqual(post.call_count, 3)

    def test_only_public_indexable_html_urls_are_submitted(self):
        allowed = "https://longyiagent.online/a/good.html"
        self.assertTrue(indexnow.indexable_url(allowed))
        for blocked in (
            "https://agent.test/a/test.html",
            "http://longyiagent.online/a/insecure.html",
            "https://longyiagent.online/v/v_old",
            "https://longyiagent.online/api/cards.json",
            "https://longyiagent.online/sitemap.xml",
            "https://longyiagent.online/llms.txt",
            "https://longyiagent.online/a/x.html?utm=test",
        ):
            self.assertFalse(indexnow.indexable_url(blocked), blocked)
        with mock.patch.object(indexnow, "_post", return_value=200) as post:
            self.assertEqual(indexnow.submit(
                ["https://agent.test/v/x"], endpoints=("https://one.test/indexnow",)), [])
            self.assertEqual(post.call_count, 0)
            res = indexnow.submit([allowed], endpoints=("https://one.test/indexnow",))
            self.assertEqual([r["count"] for r in res], [1])
            self.assertEqual(post.call_count, 1)

    def test_flush_discards_undeliverable_legacy_urls_without_posting(self):
        legacy = "https://longyiagent.online/v/v_old"
        indexnow._save({legacy: {"t": 1, "tries": 0}})
        with mock.patch.object(indexnow, "_post") as post:
            out = indexnow.flush(force=True)
        self.assertEqual(out["discarded"], 1)
        self.assertEqual(out["remaining"], 0)
        self.assertEqual(indexnow._load(), {})
        post.assert_not_called()

    def test_flush_keeps_failures_then_clears_on_success(self):
        indexnow.enqueue(["a/x.html"])
        with mock.patch.object(indexnow, "_post", return_value=500):
            out = indexnow.flush(force=True)
        self.assertEqual(out["sent"], 0)
        q = indexnow._load()
        self.assertEqual(len(q), 2)
        self.assertTrue(all(v["tries"] == 1 for v in q.values()))
        with mock.patch.object(indexnow, "_post", return_value=202):
            out = indexnow.flush(force=True)
        self.assertEqual(out["sent"], 2)
        self.assertEqual(indexnow._load(), {})


if __name__ == "__main__":
    unittest.main()
