"""书源体检：拿测试书名挨个搜一遍，连续失败 N 次的打「待移除」标记。

规则逐条搬运自 App 的 `lib/src/source/source_health.dart`（0.09 起就有的那套），
刻意保持一致，否则手机会和 NAS 得出两套结论：

- 搜到结果 → 通过，失败计数清零，记 `lastOkAt`
- 超时 / 报错 / 空结果 → 失败，计数 +1，记下原因
- **连续失败 2 次** → 打 `removedAt` 标记（`AUTO_REMOVE_AFTER`）
- 成功一次就清零，避免站点偶尔抽风被误杀

与 App 的**唯一关键差异**：服务端只标记，**绝不删除 sources.json 里的条目**。
删源是不可逆操作，App 侧有撤销池（`restoreSources`），NAS 侧没有；
所以删除权留给 App，NAS 只负责判定并把结论同步下去。

结果落在 `<udir>/sources_health.json`，字段名与 App 的 BookSource 一致，
`GET /api/sources` 会把它们合并进书源 JSON 里一起下发。
"""

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import source_engine

# 连续失败多少次判定为「该移除」
AUTO_REMOVE_AFTER = 2

# 体检用的测试书名（与 App 的 DailySourceSync.keyword 一致）
DEFAULT_KEYWORD = "西游记"

# 同一域名的最小请求间隔，别把人家站点打疼
MIN_HOST_INTERVAL_MS = 300

# ---------------------------------------------------------------------------
# 硬失败 vs 软失败（实测结论，别乱改）
#
# 2026-12-04 在 NAS 上抽 30 个真实书源测过：只有 3 个能解析出结果，其余
# 「HTTP 200 但 bookList 解析出 0 条」。原因是服务端的 source_engine 是**迷你引擎**
# （不支持 `<js>` 规则、CSS 选择器只覆盖常用几种），能力弱于手机端的 OnlineRepo。
#
# 所以「搜不到」绝不能等于「源死了」：
#   - 硬失败 = 站点整体不可达（连接拒绝 / DNS / SSL / 4xx / 5xx / 超时）→ 计入 failCount
#   - 软失败 = 请求成功但解析不出条目，或规则需要 JS 引擎 → 只记 softFailCount，不参与删除
#
# 不加这个区分，按「连续失败 2 次」跑两天，会把九成书源判死。
# ---------------------------------------------------------------------------

# 这类异常说明「规则写法服务端撑不住」或「线路问题」，不是源失效。
# 宁可漏杀不可错杀：删源是破坏性操作，而漏掉一个死源只是多占一行。
SOFT_ERROR_HINTS = (
    "InvalidURL",
    "control characters",
    "@js",
    "can't encode",   # searchUrl 里带未编码的中文/符号，规则问题
    "timed out",      # 读超时：NAS 到站点的线路问题，不代表站点没了
)



def health_path(udir):
    return os.path.join(udir, "sources_health.json")


def load(udir):
    """读体检结果；没有就是空壳。"""
    f = health_path(udir)
    if not os.path.isfile(f):
        return {"updatedAt": 0, "round": 0, "items": {}}
    try:
        with open(f, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {"updatedAt": 0, "round": 0, "items": {}}
    if not isinstance(data, dict):
        return {"updatedAt": 0, "round": 0, "items": {}}
    if not isinstance(data.get("items"), dict):
        data["items"] = {}
    return data


def save(udir, data):
    f = health_path(udir)
    os.makedirs(os.path.dirname(f), exist_ok=True)
    tmp = f + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, f)


def _load_sources(udir):
    """自己读 sources.json（不走 server.load_sources，避免和 server 互相 import）。"""
    f = os.path.join(udir, "sources.json")
    if not os.path.isfile(f):
        return []
    try:
        with open(f, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return []
    if isinstance(data, dict):
        data = data.get("items") or []
    return [s for s in data if isinstance(s, dict)]


def _host_of(url):
    try:
        from urllib.parse import urlparse

        host = (urlparse(url or "").hostname or "").lower()
    except Exception:
        host = ""
    return host or "?"


class _HostPacer:
    """按域名限速：同一域名两次请求至少隔 [interval_ms]。"""

    def __init__(self, interval_ms=MIN_HOST_INTERVAL_MS):
        self._interval = interval_ms / 1000.0
        self._last = {}
        self._lock = threading.Lock()

    def wait(self, host):
        if self._interval <= 0:
            return
        while True:
            with self._lock:
                last = self._last.get(host, 0.0)
                now = time.time()
                gap = self._interval - (now - last)
                if gap <= 0:
                    self._last[host] = now
                    return
            time.sleep(min(gap, 0.5))


def _default_searcher(source, keyword, timeout):
    return source_engine.search_source(source, keyword, timeout=timeout)


def classify_failure(msg):
    """把一次失败的描述分成 'hard'（站点真没了）或 'soft'（服务端解析不了）。

    硬失败才计入 failCount、才可能触发 removedAt；软失败只记录，不删源。
    """
    text = str(msg or "")
    for hint in SOFT_ERROR_HINTS:
        if hint in text:
            return "soft"
    if "搜不到结果" in text:
        return "soft"  # HTTP 通了但解析不出条目
    return "hard"



def run(
    udir,
    keyword=DEFAULT_KEYWORD,
    max_checks=300,
    concurrency=3,
    timeout=8,
    min_interval_ms=MIN_HOST_INTERVAL_MS,
    should_stop=None,
    on_progress=None,
    searcher=None,
):
    """跑一轮体检。

    - 只检 `enabled` 且配了 searchUrl 的源
    - 按「最久没检过」轮转，单轮最多 [max_checks] 个（对 NAS 和对方站点都友好）
    - 已经打了 removedAt 的源不再重复检测（等 App 那边删掉就行）
    - 返回统计字典，同时把明细写进 sources_health.json
    """
    start = time.time()
    search = searcher or _default_searcher
    health = load(udir)
    items = health.setdefault("items", {})
    sources = _load_sources(udir)

    candidates = []
    for s in sources:
        url = (s.get("bookSourceUrl") or "").strip()
        if not url:
            continue
        if s.get("enabled") is False:
            continue
        if not (s.get("searchUrl") or "").strip():
            continue
        h = items.get(url) or {}
        if h.get("removedAt"):
            continue  # 已经判死，等 App 执行删除
        candidates.append((int(h.get("checkedAt") or 0), url, s))

    # 最久没检过的优先，保证全量轮得到
    candidates.sort(key=lambda x: (x[0], x[1]))
    batch = candidates[: max(1, int(max_checks))]

    stats = {
        "checked": 0,
        "ok": 0,
        "failed": 0,      # 硬失败（站点不可达），参与删除判定
        "failedSoft": 0,  # 软失败（服务端解析不出），不参与删除判定
        "removed": 0,
        "skipped": len(sources) - len(candidates),
        "candidates": len(candidates),
        "keyword": keyword,
    }
    if not batch:
        stats["elapsedMs"] = int((time.time() - start) * 1000)
        stats["updatedAt"] = int(time.time() * 1000)
        health["updatedAt"] = stats["updatedAt"]
        health["lastRun"] = stats
        save(udir, health)
        return stats

    pacer = _HostPacer(min_interval_ms)
    done = 0
    lock = threading.Lock()

    def one(entry):
        nonlocal done
        _checked_at, url, src = entry
        if should_stop and should_stop():
            return None
        pacer.wait(_host_of(url))
        ok = False
        err = ""
        kind = "hard"
        try:
            found = search(src, keyword, timeout)
            ok = bool(found)
            if not ok:
                err = "搜不到结果"
        except Exception as e:  # 超时 / 连接失败 / 规则报错
            ok = False
            err = str(e)[:200] or e.__class__.__name__
        if not ok:
            kind = classify_failure(err)
        now = int(time.time() * 1000)
        with lock:
            h = items.setdefault(url, {})
            h["checkedAt"] = now
            if ok:
                h["failCount"] = 0
                h["lastOkAt"] = now
                h.pop("healthError", None)
                h.pop("healthSoft", None)
                h.pop("removedAt", None)
                h.pop("removedReason", None)
                stats["ok"] += 1
            elif kind == "soft":
                # 服务端解析不了（引擎能力 / 关键词不匹配 / 该源没这本书）：
                # 只记录，不动 failCount，更不打 removedAt
                h.setdefault("failCount", 0)  # 字段存在但保持 0，方便下游直接读
                h["softFailCount"] = int(h.get("softFailCount") or 0) + 1
                h["healthError"] = err
                h["healthSoft"] = True
                stats["failedSoft"] += 1
            else:
                h["failCount"] = int(h.get("failCount") or 0) + 1
                h["healthError"] = err
                h["healthSoft"] = False
                stats["failed"] += 1
                if h["failCount"] >= AUTO_REMOVE_AFTER and not h.get("removedAt"):
                    h["removedAt"] = now
                    h["removedReason"] = "连续 %d 次体检不可达：%s" % (
                        h["failCount"],
                        err or "未知原因",
                    )
                    stats["removed"] += 1
            stats["checked"] += 1
            done += 1
            if on_progress:
                try:
                    on_progress(done, len(batch), stats)
                except Exception:
                    pass
        return None

    with ThreadPoolExecutor(max_workers=max(1, int(concurrency))) as pool:
        list(pool.map(one, batch))

    stats["elapsedMs"] = int((time.time() - start) * 1000)
    stats["updatedAt"] = int(time.time() * 1000)
    health["updatedAt"] = stats["updatedAt"]
    health["keyword"] = keyword
    health["round"] = int(health.get("round") or 0) + 1
    health["lastRun"] = stats
    save(udir, health)
    return stats


def merge_into_sources(sources, health):
    """把体检结论合并进要下发的书源条目。

    字段名与 App 的 BookSource 一致（healthFailCount / healthCheckedAt / healthError），
    额外带 removedAt / removedReason 供 App 决定「移除并进撤销池」。
    注意：**不改 enabled**，用户的启用状态由用户自己说了算。
    """
    items = (health or {}).get("items") or {}
    out = []
    for s in sources or []:
        if not isinstance(s, dict):
            continue
        d = dict(s)
        url = (d.get("bookSourceUrl") or "").strip()
        h = items.get(url) or {}
        fail = int(h.get("failCount") or 0)
        checked = int(h.get("checkedAt") or 0)
        err = h.get("healthError")
        soft = int(h.get("softFailCount") or 0)
        if fail:
            d["healthFailCount"] = fail
        if checked:
            d["healthCheckedAt"] = checked
        if err:
            d["healthError"] = err
        if soft:
            # App 不认识这个字段（会忽略），留给网页面板看：
            # 「搜不到但站点还活着」的源，别当成死源
            d["healthSoftFailCount"] = soft
        if h.get("removedAt"):
            d["removedAt"] = int(h["removedAt"])
            d["removedReason"] = h.get("removedReason") or "连续体检失败"
        out.append(d)
    return out


def strip_client_health(source):
    """丢掉客户端上传的 health 字段。

    App 的 `BookSource.toJson` 在 failCount 为 0 时**不输出**这几个键，
    所以「没有这个键」和「这个键是 0」在传输层无法区分；
    干脆一律丢弃、以服务端为准，否则 App 全量推送会把 NAS 的判定清零
    （= 死源每同步一次就复活，App 侧 0.16 修过一模一样的 bug）。
    """
    d = dict(source or {})
    for k in ("healthFailCount", "healthCheckedAt", "healthError",
              "healthSoftFailCount", "removedAt", "removedReason"):
        d.pop(k, None)
    return d
