# -*- coding: utf-8 -*-
"""对外协议扩展的单元测试：SSRF / KOSync / OPDS / 历史 / EPUB / 笔记 / 指标。"""
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import server
import server_extras as ex


def _write_chapters(udir, path, texts):
    folder = os.path.join(server.chapters_dir(udir), server.chapter_key(path))
    os.makedirs(folder, exist_ok=True)
    for i, text in enumerate(texts):
        with open(os.path.join(folder, "%06d.json" % i), "w", encoding="utf-8") as f:
            json.dump({"index": i, "title": "第%d章" % (i + 1), "text": text}, f, ensure_ascii=False)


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
        self.assertEqual(ex.kosync_get(self.tmp, "/books/a.epub")["percentage"], 0.42)


class OpdsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="yy-opds-")
        self.path = "https://example.com/book/1"
        server.save_state(self.tmp, {
            "books": [{"path": self.path, "title": "测试书", "author": "作者", "lastReadAt": 1, "total": 2}],
            "bookmarks": [], "devices": {}, "stats": {},
        })
        _write_chapters(self.tmp, self.path, ["第一章正文", "第二章正文"])

    def test_build_text_and_feed(self):
        text = ex.build_book_text(self.tmp, self.path)
        self.assertIn("第一章正文", text)
        feed = ex.opds_feed(self.tmp, "https://sync.example.com")
        self.assertIn("<title>测试书</title>", feed)
        key = server.chapter_key(self.path)
        self.assertIn("/opds/book/%s.txt" % key, feed)
        self.assertIn(".epub", feed)

    def test_feed_escapes_xml(self):
        path = "p&<>"
        server.save_state(self.tmp, {
            "books": [{"path": path, "title": "A & B <C>", "lastReadAt": 2}],
            "bookmarks": [], "devices": {}, "stats": {},
        })
        _write_chapters(self.tmp, path, ["正文"])
        feed = ex.opds_feed(self.tmp, "https://x")
        self.assertIn("A &amp; B &lt;C&gt;", feed)

    def test_feed_skips_books_without_content(self):
        server.save_state(self.tmp, {
            "books": [
                {"path": self.path, "title": "有正文", "lastReadAt": 9},
                {"path": "https://example.com/empty", "title": "没正文", "lastReadAt": 8},
            ],
            "bookmarks": [], "devices": {}, "stats": {},
        })
        feed = ex.opds_feed(self.tmp, "https://x")
        self.assertIn("有正文", feed)
        self.assertNotIn("没正文", feed)


class EpubNotesMetricsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="yy-epub-")
        self.path = "https://example.com/book/e1"
        server.save_state(self.tmp, {
            "books": [{"path": self.path, "title": "书E", "author": "作者", "lastReadAt": 9, "total": 2}],
            "bookmarks": [], "devices": {}, "stats": {},
        })
        _write_chapters(self.tmp, self.path, ["正文一", "正文二"])

    def test_epub_structure(self):
        data = ex.build_epub(self.tmp, self.path, "书E", "作者")
        z = zipfile.ZipFile(io.BytesIO(data))
        names = z.namelist()
        self.assertEqual(names[0], "mimetype")
        self.assertEqual(z.read("mimetype"), b"application/epub+zip")
        self.assertIn("OEBPS/content.opf", names)
        self.assertIn("OEBPS/ch0001.xhtml", names)
        self.assertIn("正文二", z.read("OEBPS/ch0001.xhtml").decode("utf-8"))

    def test_notes_add_and_delete(self):
        item = ex.add_note(self.tmp, {"path": self.path, "title": "书E", "chapterIndex": 1, "excerpt": "a", "note": "b"})
        self.assertEqual(len(ex.load_notes(self.tmp)), 1)
        self.assertTrue(ex.delete_note(self.tmp, item["id"]))
        self.assertEqual(ex.load_notes(self.tmp), [])

    def test_metrics_snapshot(self):
        ex.record_request("/x", 200, 12)
        ex.record_request("/x", 500, 30)
        snap = ex.metrics_snapshot()
        self.assertGreaterEqual(snap["requests"], 2)
        self.assertGreaterEqual(snap["errors"], 1)
        self.assertIn("/x", dict(snap["topPaths"]))


class HistoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="yy-hist-")

    def test_record_dedupes_same_day_and_chapter(self):
        entry = {"ts": 1700000000, "path": "p/a", "title": "A", "chapterIndex": 1}
        ex.record_event(self.tmp, "read", dict(entry))
        ex.record_event(self.tmp, "read", dict(entry))
        self.assertEqual(len(ex.load_history(self.tmp)["read"]), 1)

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




    def test_epub_volumes_and_cover(self):
        path = "https://example.com/book/vol"
        server.save_state(self.tmp, {
            "books": [{"path": path, "title": "分卷书", "author": "A", "lastReadAt": 9, "total": 3}],
            "bookmarks": [], "devices": {}, "stats": {},
        })
        folder = os.path.join(server.chapters_dir(self.tmp), server.chapter_key(path))
        os.makedirs(folder, exist_ok=True)
        for i, title in enumerate(["第01卷 开端", "第1话", "第2话"]):
            with open(os.path.join(folder, "%06d.json" % i), "w", encoding="utf-8") as f:
                json.dump({"index": i, "title": title, "text": "正文%d" % i}, f, ensure_ascii=False)
        data = ex.build_epub(self.tmp, path, "分卷书", "A")
        z = zipfile.ZipFile(io.BytesIO(data))
        self.assertIn("OEBPS/cover.xhtml", z.namelist())
        nav = z.read("OEBPS/nav.xhtml").decode("utf-8")
        self.assertIn("第01卷 开端", nav)
        self.assertEqual(nav.count("<ol>"), 2)  # 外层 + 卷内层







class CoverTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="yy-cover-")
        self.path = "https://example.com/book/cov"
        server.save_state(self.tmp, {
            "books": [{"path": self.path, "title": "有封面", "author": "A",
                       "lastReadAt": 9, "coverUrl": "https://img.example/c.jpg"}],
            "bookmarks": [], "devices": {}, "stats": {},
        })
        folder = os.path.join(server.chapters_dir(self.tmp), server.chapter_key(self.path))
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "000000.json"), "w", encoding="utf-8") as f:
            json.dump({"index": 0, "title": "第1章", "text": "正文"}, f, ensure_ascii=False)

    def test_epub_embeds_real_cover(self):
        import unittest.mock as mock
        fake_png = b"\x89PNG\r\n\x1a\n" + b"0" * 32
        with mock.patch.object(ex, "fetch_remote_bytes", return_value=(fake_png, "image/png")):
            data = ex.build_epub(self.tmp, self.path, "有封面", "A")
        z = zipfile.ZipFile(io.BytesIO(data))
        self.assertIn("OEBPS/cover.png", z.namelist())
        self.assertIn("<img", z.read("OEBPS/cover.xhtml").decode("utf-8"))

    def test_opds_has_cover_link(self):
        feed = ex.opds_feed(self.tmp, "https://sync.example.com")
        self.assertIn("/opds/cover/", feed)
        self.assertIn("http://opds-spec.org/image", feed)



class SettingsOpds2Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="yy-set-")
        self.path = "https://example.com/book/s1"
        self._patch = None
        import unittest.mock as mock
        self._patch = mock.patch.object(server, "DATA_DIR", self.tmp)
        self._patch.start()
        server.save_state(self.tmp, {
            "books": [{"path": self.path, "title": "设置书", "lastReadAt": 9}],
            "bookmarks": [], "devices": {}, "stats": {},
        })
        _write_chapters(self.tmp, self.path, ["正文"])

    def tearDown(self):
        if self._patch:
            self._patch.stop()

    def test_smtp_settings_roundtrip(self):
        ex.save_smtp_settings({"host": "smtp.qq.com", "port": 465, "user": "u",
                               "pass": "p", "from": "u@qq.com", "to": "k@kindle.com"})
        conf = ex.smtp_settings()
        self.assertEqual(conf["host"], "smtp.qq.com")
        self.assertEqual(conf["to"], "k@kindle.com")
        self.assertEqual(conf["port"], 465)

    def test_opds2_json(self):
        data = ex.opds2_json(self.tmp, "https://sync.example.com")
        self.assertEqual(data["metadata"]["title"], "嘤阅书库")
        self.assertEqual(len(data["publications"]), 1)
        links = data["publications"][0]["links"]
        self.assertTrue(any(l["type"] == "application/epub+zip" for l in links))

    def test_prune_covers(self):
        d = os.path.join(self.tmp, "covers")
        os.makedirs(d, exist_ok=True)
        for i in range(5):
            f = os.path.join(d, "c%d.img" % i)
            with open(f, "wb") as fh:
                fh.write(b"x")
            os.utime(f, (1000 + i, 1000 + i))
        removed = ex.prune_covers(self.tmp, max_files=2)
        self.assertEqual(removed, 3)
        self.assertEqual(len(os.listdir(d)), 2)


class ComicCbzTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="yy-cbz-")
        self.path = "https://example.com/comic/1"
        server.save_state(self.tmp, {
            "books": [{"path": self.path, "title": "漫画书", "lastReadAt": 9}],
            "bookmarks": [], "devices": {}, "stats": {},
        })
        folder = os.path.join(server.chapters_dir(self.tmp), server.chapter_key(self.path))
        for ch in range(2):
            d = os.path.join(folder, "%06d" % ch)
            os.makedirs(d, exist_ok=True)
            for page in range(2):
                with open(os.path.join(d, "%04d.jpg" % page), "wb") as f:
                    f.write(b"\xff\xd8\xff\xd9")

    def test_build_cbz(self):
        data = ex.build_cbz(self.tmp, self.path, "漫画书", "作者")
        z = zipfile.ZipFile(io.BytesIO(data))
        names = z.namelist()
        self.assertIn("ComicInfo.xml", names)
        self.assertEqual(len([n for n in names if n.endswith(".jpg")]), 4)
        self.assertIn("<PageCount>4</PageCount>", z.read("ComicInfo.xml").decode("utf-8"))

    def test_opds_lists_comic_with_cbz(self):
        self.assertTrue(ex.is_comic_book(self.tmp, self.path))
        feed = ex.opds_feed(self.tmp, "https://sync.example.com")
        self.assertIn("漫画书", feed)
        self.assertIn(".cbz", feed)
        self.assertIn("application/vnd.comicbook+zip", feed)


class SignedImageTest(unittest.TestCase):
    def test_sig_roundtrip_and_expiry(self):
        exp, sig = ex.make_image_sig("abc/1/2", ttl=60)
        self.assertTrue(ex.check_image_sig("abc/1/2", exp, sig))
        self.assertFalse(ex.check_image_sig("abc/1/3", exp, sig))
        self.assertFalse(ex.check_image_sig("abc/1/2", exp - 120, sig))
        self.assertFalse(ex.check_image_sig("abc/1/2", exp, "bad"))

    def test_chapter_cbz(self):
        tmp = tempfile.mkdtemp(prefix="yy-chcbz-")
        path = "p/ch"
        folder = os.path.join(server.chapters_dir(tmp), server.chapter_key(path), "000000")
        os.makedirs(folder, exist_ok=True)
        for i in range(2):
            with open(os.path.join(folder, "%04d.jpg" % i), "wb") as f:
                f.write(b"\xff\xd8\xff\xd9")
        data = ex.build_cbz_chapter(tmp, path, 0, "第1话", "作者")
        z = zipfile.ZipFile(io.BytesIO(data))
        self.assertIn("ComicInfo.xml", z.namelist())
        self.assertEqual(len([n for n in z.namelist() if n.endswith(".jpg")]), 2)
        with self.assertRaises(ValueError):
            ex.build_cbz_chapter(tmp, path, 9, "x", "y")


class ChapterFeedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="yy-chfeed-")
        self.path = "https://example.com/comic/cf"
        server.save_state(self.tmp, {
            "books": [{"path": self.path, "title": "章节书", "lastReadAt": 9}],
            "bookmarks": [], "devices": {}, "stats": {},
        })
        folder = os.path.join(server.chapters_dir(self.tmp), server.chapter_key(self.path))
        for ch in range(2):
            d = os.path.join(folder, "%06d" % ch)
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "0000.jpg"), "wb") as f:
                f.write(b"\xff\xd8\xff\xd9")

    def test_chapter_feed_has_per_chapter_links(self):
        feed = ex.chapter_feed(self.tmp, self.path, "https://sync.example.com")
        self.assertIn(":chapters", feed)  # id 里带 chapters
        self.assertIn("/0.cbz", feed)
        self.assertIn("/1.cbz", feed)
        self.assertIn("application/vnd.comicbook+zip", feed)

    def test_book_feed_has_subsection_link(self):
        feed = ex.opds_feed(self.tmp, "https://sync.example.com")
        self.assertIn('rel="subsection"', feed)
        self.assertIn("/chapters", feed)


    def test_chapter_feed_normalizes_meta_order(self):
        import server as _s
        path = "https://example.com/comic/order"
        meta_path = _s.bookmeta_file(self.tmp, path)
        os.makedirs(os.path.dirname(meta_path), exist_ok=True)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump({"path": path, "sourceUrl": "s", "chapters": [
                {"title": "第10卷", "url": "u1"},
                {"title": "第41话", "url": "u2"},
                {"title": "第1话", "url": "u3"},
            ]}, f, ensure_ascii=False)
        entries = ex.chapter_entries(self.tmp, path)
        titles = [e["title"] for e in entries]
        self.assertEqual(titles, ["第1话", "第10卷", "第41话"])


if __name__ == "__main__":
    unittest.main()
