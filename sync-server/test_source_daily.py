"""书源每日任务（拉新 + 体检）的服务端单测。

重点覆盖三件容易出错、且出错会直接伤到书源库的事：
1. 体检判定：连续失败 2 次才标记，成功一次就清零，已标记的不再重复探测
2. 合并语义：更新已有源时**保留 enabled**，7 天内手动删过的源不被合回来
3. 拉新窗口：24 小时内才算新；老合集要靠「时间变新」才重下

全部注入假 fetcher / 假 searcher，不联网。
"""

import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta

import source_daily
import source_health
import source_hub


def _src(url, name="某站", enabled=True, search="https://x.com/s?q={{kw}}"):
    return {
        "bookSourceUrl": url,
        "bookSourceName": name,
        "enabled": enabled,
        "searchUrl": search,
    }


class HubTimeTest(unittest.TestCase):
    def test_relative_and_absolute(self):
        now = datetime(2026, 12, 4, 12, 0, 0)
        self.assertEqual(source_hub.parse_hub_time("刚刚", now=now), now)
        self.assertEqual(
            source_hub.parse_hub_time("3小时前", now=now), now - timedelta(hours=3)
        )
        self.assertEqual(
            source_hub.parse_hub_time("2天前", now=now), now - timedelta(days=2)
        )
        self.assertEqual(
            source_hub.parse_hub_time("昨天", now=now), now - timedelta(days=1)
        )
        self.assertEqual(
            source_hub.parse_hub_time("2026-11-30 08:05", now=now),
            datetime(2026, 11, 30, 8, 5),
        )
        # 11/30 是今年；写 12/31 比现在晚一个月 → 归到去年
        self.assertEqual(
            source_hub.parse_hub_time("11/30 08:05", now=now),
            datetime(2026, 11, 30, 8, 5),
        )
        self.assertEqual(
            source_hub.parse_hub_time("12/31", now=now).year, 2025
        )
        self.assertIsNone(source_hub.parse_hub_time("看不懂", now=now))
        self.assertIsNone(source_hub.parse_hub_time("", now=now))


HUB_HTML = """
<h2><a href="/yuedu/shuyuans/content/id/1341.html">最新合集A</a>
<p class="m-right">3小时前</p></h2>
<div>源数量:15</div>
<h2><a href="/yuedu/shuyuans/content/id/1200.html">老合集B</a>
<p class="m-right">2026-11-01 09:00</p></h2>
<div>源数量:42</div>
<h2><a href="/yuedu/shuyuan/content/id/999.html">单源页的条目</a>
<p class="m-right">刚刚</p></h2>
"""


class HubIndexTest(unittest.TestCase):
    def test_parse_collections(self):
        now = datetime(2026, 12, 4, 12, 0)
        items = source_hub.parse_hub_index(HUB_HTML, segment="shuyuans", now=now)
        self.assertEqual([i["id"] for i in items], [1341, 1200])
        self.assertEqual(items[0]["title"], "最新合集A")
        self.assertEqual(items[0]["sourceCount"], 15)
        self.assertEqual(items[1]["sourceCount"], 42)
        self.assertTrue(items[0]["jsonUrl"].endswith("/yuedu/shuyuans/json/id/1341.json"))

    def test_target_parse(self):
        t = source_hub.HubTarget.parse("www.yckceo.com/yuedu/shuyuan/index.html")
        self.assertEqual(t.kind, "sources")
        self.assertEqual(t.base_url, "https://www.yckceo.com")
        t2 = source_hub.HubTarget.parse("https://a.com:8080")
        self.assertEqual(t2.kind, "collections")
        self.assertEqual(t2.host_key, "a.com:8080")
        # 多行去重 + 空行回落默认
        many = source_hub.HubTarget.parse_all(
            "a.com\nhttps://a.com/yuedu/shuyuans/index.html\n\nb.com\n"
        )
        self.assertEqual([x.host_key for x in many], ["a.com", "b.com"])
        self.assertEqual(len(source_hub.HubTarget.parse_all("")), 1)


class MergeTest(unittest.TestCase):
    def test_merge_keeps_enabled_and_skips_tombstone(self):
        existing = [_src("u1", "旧名", enabled=False)]
        incoming = [_src("u1", "新名"), _src("u2", "新增"), _src("u3", "删过")]
        removed = {"u3": 1}
        merged, added, updated, skipped = source_daily.merge_sources(
            existing, incoming, removed
        )
        self.assertEqual(added, 1)
        self.assertEqual(updated, 1)
        self.assertEqual(skipped, 1)
        by_url = {s["bookSourceUrl"]: s for s in merged}
        # 规则内容用新的，但用户停用状态要留着
        self.assertEqual(by_url["u1"]["bookSourceName"], "新名")
        self.assertFalse(by_url["u1"]["enabled"])
        self.assertIn("u2", by_url)
        self.assertNotIn("u3", by_url)

    def test_tombstone_expires(self):
        d = tempfile.mkdtemp()
        try:
            old = int((datetime.now() - timedelta(days=30)).timestamp() * 1000)
            source_daily._write_json(
                os.path.join(d, "sources_removed.json"), {"gone": old, "fresh": 9999999999999}
            )
            removed = source_daily.load_removed(d)
            self.assertNotIn("gone", removed)  # 超过 7 天自动过期
            self.assertIn("fresh", removed)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class HealthTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _write_sources(self, items):
        source_daily._write_json(os.path.join(self.dir, "sources.json"), items)

    def _searcher(self, fail_urls):
        calls = []

        def search(src, keyword, timeout):
            calls.append(src["bookSourceUrl"])
            if src["bookSourceUrl"] in fail_urls:
                raise RuntimeError("超时")
            return [{"name": "西游记"}]

        search.calls = calls
        return search

    def test_two_failures_marks_removed_without_deleting(self):
        self._write_sources([_src("bad"), _src("good")])
        search = self._searcher({"bad"})

        rep1 = source_health.run(self.dir, max_checks=10, searcher=search, min_interval_ms=0)
        self.assertEqual(rep1["failed"], 1)
        self.assertEqual(rep1["removed"], 0)  # 第一次失败还不删

        rep2 = source_health.run(self.dir, max_checks=10, searcher=search, min_interval_ms=0)
        self.assertEqual(rep2["removed"], 1)  # 第二次失败才标记

        health = source_health.load(self.dir)
        self.assertEqual(health["items"]["bad"]["failCount"], 2)
        self.assertTrue(health["items"]["bad"]["removedAt"])
        self.assertEqual(health["items"]["good"]["failCount"], 0)

        # 关键：书源本身还在文件里，只是被标记
        kept = {s["bookSourceUrl"] for s in source_daily.load_sources(self.dir)}
        self.assertEqual(kept, {"bad", "good"})

        # 已标记的下一轮不再探测，只检 good
        search3 = self._searcher({"bad"})
        source_health.run(self.dir, max_checks=10, searcher=search3, min_interval_ms=0)
        self.assertEqual(search3.calls, ["good"])

    def test_soft_failure_never_removes(self):
        """搜不到 / 解析不出 ≠ 源死了。软失败跑多少轮都不该标记。"""
        self._write_sources([_src("soft")])

        def empty(src, keyword, timeout):
            return []  # HTTP 通了，但 bookList 解析出 0 条

        for _ in range(5):
            rep = source_health.run(self.dir, max_checks=10, searcher=empty,
                                    min_interval_ms=0)
        self.assertEqual(rep["failed"], 0)
        self.assertEqual(rep["failedSoft"], 1)
        self.assertEqual(rep["removed"], 0)
        h = source_health.load(self.dir)["items"]["soft"]
        self.assertEqual(h["failCount"], 0)
        self.assertTrue(h["healthSoft"])
        self.assertNotIn("removedAt", h)

    def test_js_rule_is_soft_not_dead(self):
        """`/@js:` 这类规则服务端撑不住，是引擎能力问题，不能算源死。"""
        self._write_sources([_src("js")])

        def js_err(src, keyword, timeout):
            raise ValueError(
                "URL can't contain control characters. '/@js:let prefix = key.charAt(0)'"
            )

        rep = source_health.run(self.dir, max_checks=10, searcher=js_err,
                                min_interval_ms=0)
        self.assertEqual(rep["failed"], 0)
        self.assertEqual(rep["failedSoft"], 1)
        self.assertEqual(rep["removed"], 0)

    def test_classify_failure(self):
        # 软：服务端解析不出来 / 规则撑不住 / 线路慢
        self.assertEqual(source_health.classify_failure("搜不到结果"), "soft")
        self.assertEqual(
            source_health.classify_failure("URL can't contain control characters"), "soft"
        )
        self.assertEqual(
            source_health.classify_failure(
                "'ascii' codec can't encode characters in position 50-51"
            ),
            "soft",
        )
        self.assertEqual(
            source_health.classify_failure("The read operation timed out"), "soft"
        )
        # 硬：站点明确不可达
        self.assertEqual(
            source_health.classify_failure("HTTP Error 404: Not Found"), "hard"
        )
        self.assertEqual(
            source_health.classify_failure(
                "<urlopen error [Errno 111] Connection refused>"
            ),
            "hard",
        )
        self.assertEqual(
            source_health.classify_failure("[Errno 104] Connection reset by peer"), "hard"
        )

    def test_success_resets_counter(self):
        self._write_sources([_src("flaky")])
        fail = self._searcher({"flaky"})
        source_health.run(self.dir, max_checks=10, searcher=fail)
        source_health.run(self.dir, max_checks=10, searcher=self._searcher(set()), min_interval_ms=0)
        health = source_health.load(self.dir)
        self.assertEqual(health["items"]["flaky"]["failCount"], 0)
        self.assertNotIn("removedAt", health["items"]["flaky"])

    def test_rotation_prefers_longest_unchecked(self):
        self._write_sources([_src("a"), _src("b"), _src("c")])
        # 先给 a、c 一个很旧的 checkedAt，b 是刚检过的
        source_health.save(
            self.dir,
            {
                "items": {
                    "a": {"checkedAt": 1000, "failCount": 0},
                    "b": {"checkedAt": 9_999_999_999_999, "failCount": 0},
                    "c": {"checkedAt": 5000, "failCount": 0},
                }
            },
        )
        search = self._searcher(set())
        source_health.run(self.dir, max_checks=2, concurrency=1, searcher=search, min_interval_ms=0)
        self.assertEqual(search.calls, ["a", "c"])

    def test_skips_disabled_and_no_searchurl(self):
        self._write_sources(
            [
                _src("off", enabled=False),
                _src("nosearch", search=""),
                _src("on"),
            ]
        )
        search = self._searcher(set())
        source_health.run(self.dir, max_checks=10, searcher=search, min_interval_ms=0)
        self.assertEqual(search.calls, ["on"])

    def test_merge_into_sources_fields(self):
        sources = [_src("bad"), _src("good")]
        health = {
            "items": {
                "bad": {"failCount": 2, "checkedAt": 123, "healthError": "超时",
                        "removedAt": 456, "removedReason": "连续 2 次体检失败：超时"},
                "good": {"failCount": 0, "checkedAt": 789},
            }
        }
        out = {s["bookSourceUrl"]: s for s in source_health.merge_into_sources(sources, health)}
        self.assertEqual(out["bad"]["healthFailCount"], 2)
        self.assertEqual(out["bad"]["removedAt"], 456)
        self.assertIn("连续", out["bad"]["removedReason"])
        self.assertIn("healthCheckedAt", out["good"])
        self.assertNotIn("healthFailCount", out["good"])  # 0 不输出，与 App toJson 一致
        self.assertNotIn("removedAt", out["good"])

    def test_strip_client_health(self):
        s = _src("u")
        s.update(healthFailCount=0, healthCheckedAt=1, healthError="x")
        out = source_health.strip_client_health(s)
        for k in ("healthFailCount", "healthCheckedAt", "healthError"):
            self.assertNotIn(k, out)
        self.assertEqual(out["bookSourceUrl"], "u")


class DailyRunTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _fetchers(self, items, payload=None):
        payload = payload or {}

        def latest(target, timeout=20, now=None):
            base = now or datetime.now()
            out = []
            for it in items:
                out.append(
                    {
                        "id": it["id"],
                        "title": it.get("title") or "合集%s" % it["id"],
                        "jsonUrl": "",
                        "time": (
                            base - timedelta(hours=it["ago"])
                            if it.get("ago") is not None
                            else None
                        ),
                        "rawTime": "",
                        "sourceCount": 0,
                    }
                )
            return out

        def collection(target, item_id, timeout=20):
            return payload.get(item_id) or []

        return latest, collection

    def test_new_collection_imported_then_not_reimported(self):
        items = [{"id": 1, "ago": 1}]
        latest, collection = self._fetchers(
            items, {1: [_src("s1", "甲"), _src("s2", "乙")]}
        )
        now = datetime(2026, 12, 4, 4, 0)
        rep = source_daily.run(
            self.dir,
            window_hours=24,
            skip_check=True,
            latest_fetcher=latest,
            collection_fetcher=collection,
            now=now,
        )
        self.assertEqual(rep["collections"], 1)
        self.assertEqual(rep["added"], 2)
        self.assertEqual(len(source_daily.load_sources(self.dir)), 2)

        # 第二次：同样的合集，时间没变新 → 不重复下
        rep2 = source_daily.run(
            self.dir,
            skip_check=True,
            latest_fetcher=latest,
            collection_fetcher=collection,
            now=now,
        )
        self.assertEqual(rep2["collections"], 0)
        self.assertEqual(rep2["added"], 0)

    def test_old_collection_ignored_unless_updated(self):
        now = datetime(2026, 12, 4, 4, 0)
        # 已经有书源 → 不走「空库兜底」（空库会把窗口放宽到 48 小时，那是给新机用的）
        source_daily.save_sources(self.dir, [_src("existing")])
        # 30 小时前发布 → 超出 24h 窗口
        latest, collection = self._fetchers([{"id": 7, "ago": 30}], {7: [_src("x")]})
        rep = source_daily.run(
            self.dir,
            skip_check=True,
            latest_fetcher=latest,
            collection_fetcher=collection,
            now=now,
        )
        self.assertEqual(rep["added"], 0)

        # 作者更新了：同一个 id，时间变成 1 小时前
        latest2, collection2 = self._fetchers([{"id": 7, "ago": 1}], {7: [_src("x")]})
        rep2 = source_daily.run(
            self.dir,
            skip_check=True,
            latest_fetcher=latest2,
            collection_fetcher=collection2,
            now=now + timedelta(hours=1),
        )
        self.assertEqual(rep2["added"], 1)

    def test_report_and_is_due(self):
        latest, collection = self._fetchers([])
        rep = source_daily.run(
            self.dir,
            skip_check=True,
            latest_fetcher=latest,
            collection_fetcher=collection,
            now=datetime(2026, 12, 4, 4, 0),
        )
        self.assertTrue(rep["ran"])
        stored = source_daily.load_report(self.dir)
        self.assertEqual(stored["lastDay"], "2026-12-04")
        self.assertEqual(stored["report"]["added"], 0)
        # 当天不再跑；第二天又该跑
        self.assertFalse(source_daily.is_due(self.dir, now=datetime(2026, 12, 4, 5, 0)))
        self.assertTrue(source_daily.is_due(self.dir, now=datetime(2026, 12, 5, 5, 0)))
        # 没到时间点也不跑
        self.assertFalse(source_daily.is_due(self.dir, now=datetime(2026, 12, 6, 1, 0), hour=3))

    def test_health_step_writes_flags(self):
        source_daily.save_sources(self.dir, [_src("dead")])

        def boom(src, keyword, timeout):
            raise RuntimeError("连不上")

        latest, collection = self._fetchers([])
        for _ in range(2):
            source_daily.run(
                self.dir,
                skip_fetch=True,
                searcher=boom,
                min_interval_ms=0,
                latest_fetcher=latest,
                collection_fetcher=collection,
            )
        health = source_health.load(self.dir)
        self.assertTrue(health["items"]["dead"].get("removedAt"))
        rep = source_daily.load_report(self.dir)["report"]
        self.assertEqual(rep["failed"], 1)
        self.assertEqual(rep["removed"], 1)


class DailyUserTest(unittest.TestCase):
    """每日任务默认跑给谁 —— 别用字母序，否则 friend 会排在 me 前面。"""

    def setUp(self):
        import server

        self.server = server
        self._old = dict(server.TOKENS)
        self._old_env = os.environ.get("SOURCES_DAILY_USER")

    def tearDown(self):
        self.server.TOKENS.clear()
        self.server.TOKENS.update(self._old)
        if self._old_env is None:
            os.environ.pop("SOURCES_DAILY_USER", None)
        else:
            os.environ["SOURCES_DAILY_USER"] = self._old_env

    def _set(self, mapping):
        self.server.TOKENS.clear()
        self.server.TOKENS.update(mapping)

    def test_prefers_me_over_friend(self):
        self._set({"t1": "friend", "t2": "me"})
        self.assertEqual(self.server._daily_target_users(), ["me"])

    def test_falls_back_to_first_defined(self):
        self._set({"t1": "friend", "t2": "other"})
        self.assertEqual(self.server._daily_target_users(), ["friend"])

    def test_explicit_env_wins(self):
        self._set({"t1": "me", "t2": "friend"})
        os.environ["SOURCES_DAILY_USER"] = "friend"
        self.assertEqual(self.server._daily_target_users(), ["friend"])

    def test_env_with_unknown_user_ignored(self):
        self._set({"t1": "me"})
        os.environ["SOURCES_DAILY_USER"] = "ghost"
        self.assertEqual(self.server._daily_target_users(), [])


if __name__ == "__main__":
    unittest.main()
