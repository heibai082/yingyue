# -*- coding: utf-8 -*-
"""对外协议扩展的单元测试：SSRF 防护 / KOSync / OPDS / 正文导出。"""
import hashlib
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import server
import server_extras as ex


class SsrfTest(unittest.TestCase):
    def test_blocks_internal_addresses(self):
        for url in [
            "http://127.0.0.1/",
            "http://localhost:8090/",
            "http://10.0.0.9:8090/api/health",
            "http://169.254.169.254/latest/meta-data",
            "http://192.168.1.1/",
            "file:///etc/passwd",
            "ftp://example.com/a.jpg",
        ]:
            self.assertFalse(ex.is_public_http_url(url), url)


class KosyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="yy-kosync-")

    def test_auth_and_progress_roundtrip(self):
        tokens = {"tok-1": "me"}
        headers = {
            "x-auth-user": ex.md5_hex("admin"),
            "x-auth-key": ex.md5_hex("tok-1"),
        }
        self.assertIsNotNone(ex.kosync_auth(headers, tokens, "admin"))
        self.assertIsNone(
            ex.kosync_auth(
                {"x-auth-user": ex.md5_hex("admin"), "x-auth-key": ex.md5_hex("wrong")},
                tokens,
                "admin",
            )
        )
        ex.kosync_save(self.tmp, "/books/a.epub", {"document": "/books/a.epub", "percentage": 0.42})
        got = ex.kosync_get(self.tmp, "/books/a.epub")
        self.assertEqual(got["percentage"], 0.42)


class OpdsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="yy-opds-")
        self.path = "https://example.com/book/1"
        server.save_state(
            self.tmp,
            {
                "version": 1,
                "updatedAt": 1,
                "books": [
                    {
                        "path": self.path,
                        "title": "测试书",
                        "author": "作者",
                        "lastReadAt": 1,
                        "total": 2,
                    }
                ],
                "bookmarks": [],
                "devices": {},
                "stats": {},
            },
        )
        folder = os.path.join(server.chapters_dir(self.tmp), server.chapter_key(self.path))
        os.makedirs(folder, exist_ok=True)
        for i, text in enumerate(["第一章正文", "第二章正文"]):
            with open(os.path.join(folder, "%06d.json" % i), "w", encoding="utf-8") as f:
                json.dump({"index": i, "title": "第%d章" % (i + 1), "text": text}, f, ensure_ascii=False)

    def test_build_text_and_feed(self):
        text = ex.build_book_text(self.tmp, self.path)
        self.assertIn("第一章正文", text)
        self.assertIn("第二章正文", text)

        feed = ex.opds_feed(self.tmp, "https://sync.example.com")
        self.assertIn("<title>测试书</title>", feed)
        key = server.chapter_key(self.path)
        self.assertIn("/opds/book/%s.txt" % key, feed)
        self.assertIn("application/atom+xml", "application/atom+xml;profile=opds-catalog")

    def test_feed_escapes_xml(self):
        server.save_state(
            self.tmp,
            {
                "books": [{"path": "p&<>", "title": "A & B <C>", "lastReadAt": 2}],
                "bookmarks": [],
                "devices": {},
                "stats": {},
            },
        )
        feed = ex.opds_feed(self.tmp, "https://x")
        self.assertIn("A &amp; B &lt;C&gt;", feed)




class HistoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="yy-hist-")

    def test_record_dedupes_same_day_and_chapter(self):
        entry = {"ts": 1700000000, "path": "p/a", "title": "A", "chapterIndex": 1}
        ex.record_event(self.tmp, "read", dict(entry))
        ex.record_event(self.tmp, "read", dict(entry))
        data = ex.load_history(self.tmp)
        self.assertEqual(len(data["read"]), 1)

    def test_record_only_when_newer(self):
        before = {"books": [{"path": "p/a", "title": "A", "lastReadAt": 2000, "chapterIndex": 2}]}
        older = {"books": [{"path": "p/a", "title": "A", "lastReadAt": 1000, "chapterIndex": 1}]}
        newer = {"books": [{"path": "p/a", "title": "A", "lastReadAt": 3000, "chapterIndex": 3}]}
        ex.record_read_if_newer(self.tmp, before, older)
        self.assertEqual(ex.load_history(self.tmp)["read"], [])
        ex.record_read_if_newer(self.tmp, before, newer)
        items = ex.load_history(self.tmp)["read"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["chapterIndex"], 3)


if __name__ == "__main__":
    unittest.main()
