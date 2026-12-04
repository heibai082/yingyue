"""NAS 侧每日任务：拉新书源 → 并入 → 体检 → 写报告。

这是把 App 里 `daily_source_sync.dart` 那套搬到服务端的编排层，规则保持一致：
- 固定 24 小时窗口；一个源都没有时放宽到 48 小时，并兜底拿最新 3 条（新机也能用）
- 处理过的合集记 `站点#id:时间戳`，只有「时间变新」才重下一次（作者更新过）
- 单次最多并入 400 个书源（防止一口气塞进几千个死源）
- 并入后立刻体检（规则见 source_health.py），失败 2 次打标记，**不物理删除**

服务端多出来的两件事：
1. **墓碑**：App 全量推送时消失的书源记进 sources_removed.json（保留 7 天），
   期间不会被每日任务重新加回来 —— 对齐 App 侧的 `_deletedAt` 行为，
   否则你手动删掉的源隔天又被合并回来。
2. **报告**：`sources_daily.json` 记最近一次跑的结果，App 和面板都能看。

调度不在这里：server.py 起一个后台线程按小时检查「到点了没、今天跑过没」。
不引入 cron / 调度框架 —— 单容器单进程，多一个依赖就多一个坏掉的地方。
"""

import json
import os
import time
from datetime import datetime, timedelta

import source_health
import source_hub

# 墓碑保留天数（与 App 的 `_deletedAt` 一致）
REMOVED_KEEP_DAYS = 7

# 单次最多并入多少书源
MAX_SOURCES_PER_RUN = 400

# 兜底：2 天内没有新合集时，无条件拿最新几条
BOOTSTRAP_FALLBACK_COUNT = 3

# 只留最近多少条合集记录，防止文件无限膨胀（与 App 的 500 一致）
SEEN_KEEP = 500


def _path(udir, name):
    return os.path.join(udir, name)


def _read_json(path, default):
    if not os.path.isfile(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def _write_json(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, path)


# ---------- 书源读写 ----------


def load_sources(udir):
    data = _read_json(_path(udir, "sources.json"), [])
    if isinstance(data, dict):
        data = data.get("items") or []
    return [s for s in data if isinstance(s, dict)]


def save_sources(udir, sources):
    _write_json(_path(udir, "sources.json"), sources)


# ---------- 墓碑（最近手动删掉的源，别又被合回来） ----------


def load_removed(udir):
    data = _read_json(_path(udir, "sources_removed.json"), {})
    if not isinstance(data, dict):
        return {}
    cutoff = int(time.time() * 1000) - REMOVED_KEEP_DAYS * 86400 * 1000
    return {k: int(v) for k, v in data.items() if isinstance(v, (int, float)) and int(v) >= cutoff}


def remember_removed(udir, urls):
    """把「这次推送里消失的书源」记成墓碑。"""
    if not urls:
        return 0
    removed = load_removed(udir)
    now = int(time.time() * 1000)
    for u in urls:
        u = (u or "").strip()
        if u:
            removed[u] = now
    _write_json(_path(udir, "sources_removed.json"), removed)
    return len(removed)


def is_removed_recently(removed, url):
    return bool(removed.get((url or "").strip()))


# ---------- 合并 ----------


def merge_sources(existing, incoming, removed=None):
    """按 bookSourceUrl 合并。

    - 已存在：用新规则内容替换，但**保留用户当前的 enabled**
      （合集 JSON 里没有 enabled，直接覆盖会把用户停用的源又打开）
    - 不存在：追加；但 7 天内被手动删过的跳过
    返回 (merged, added, updated, skipped_deleted)
    """
    removed = removed or {}
    out = list(existing)
    index = {}
    for i, s in enumerate(out):
        u = (s.get("bookSourceUrl") or "").strip()
        if u:
            index[u] = i
    added = 0
    updated = 0
    skipped = 0
    for s in incoming or []:
        if not isinstance(s, dict):
            continue
        u = (s.get("bookSourceUrl") or "").strip()
        if not u:
            continue
        i = index.get(u)
        if i is not None:
            old = out[i]
            merged = dict(s)
            merged["enabled"] = old.get("enabled", True)
            out[i] = merged
            updated += 1
            continue
        if is_removed_recently(removed, u):
            skipped += 1
            continue
        out.append(dict(s))
        index[u] = len(out) - 1
        added += 1
    return out, added, updated, skipped


# ---------- 合集去重记录 ----------


def _seen_key(target, item_id):
    return "%s#%s" % (target.host_key, item_id)


def _load_seen(udir):
    data = _read_json(_path(udir, "sources_hub_seen.json"), {})
    if not isinstance(data, dict):
        return {}
    return {k: int(v) for k, v in data.items() if isinstance(v, (int, float))}


def _save_seen(udir, seen):
    entries = sorted(seen.items(), key=lambda kv: kv[1])
    if len(entries) > SEEN_KEEP:
        entries = entries[-SEEN_KEEP:]
    _write_json(_path(udir, "sources_hub_seen.json"), dict(entries))


# ---------- 每日任务 ----------


def day_key(t):
    return "%04d-%02d-%02d" % (t.year, t.month, t.day)


def load_report(udir):
    return _read_json(_path(udir, "sources_daily.json"), {})


def _save_report(udir, data):
    _write_json(_path(udir, "sources_daily.json"), data)


def is_due(udir, now=None, hour=3):
    """今天还没跑过，且已过程序设定的时间点。"""
    now = now or datetime.now()
    if now.hour < int(hour):
        return False
    return load_report(udir).get("lastDay") != day_key(now)


def run(
    udir,
    targets_text="",
    keyword=source_health.DEFAULT_KEYWORD,
    window_hours=24,
    bootstrap_window_hours=48,
    max_sources=MAX_SOURCES_PER_RUN,
    check_max=300,
    concurrency=3,
    timeout=8,
    min_interval_ms=source_health.MIN_HOST_INTERVAL_MS,
    skip_fetch=False,
    skip_check=False,
    latest_fetcher=None,
    collection_fetcher=None,
    searcher=None,
    should_stop=None,
    on_progress=None,
    now=None,
):
    """跑一轮「拉新 + 体检」。返回报告字典。"""
    started = time.time()
    now = now or datetime.now()
    fetch_latest = latest_fetcher or source_hub.fetch_latest
    fetch_collection = collection_fetcher or source_hub.fetch_collection

    def tell(text):
        if on_progress:
            try:
                on_progress(text)
            except Exception:
                pass

    report = {
        "ran": True,
        "at": int(time.time() * 1000),
        "collections": 0,
        "added": 0,
        "updated": 0,
        "skippedDeleted": 0,
        "checked": 0,
        "healthy": 0,
        "failed": 0,
        "softFailed": 0,
        "removed": 0,
        "error": None,
    }

    sources = load_sources(udir)
    removed = load_removed(udir)
    seen = _load_seen(udir)
    errors = []

    if not skip_fetch:
        bootstrap = len(sources) == 0
        targets = source_hub.HubTarget.parse_all(targets_text) if targets_text else [
            source_hub.HubTarget(source_hub.DEFAULT_BASE, "collections")
        ]
        window = bootstrap_window_hours if bootstrap else window_hours
        cutoff = now - timedelta(hours=window)
        added = updated = skipped = collections = 0

        for target in targets:
            if added + updated >= max_sources:
                break
            tell("检查 %s 有没有新合集…" % target.label)
            try:
                items = fetch_latest(target, timeout=timeout, now=now)
            except Exception as e:
                errors.append("%s：%s" % (target.label, e))
                continue
            fresh = []
            for it in items:
                key = _seen_key(target, it["id"])
                prev = seen.get(key)
                t = it.get("time")
                if prev is None:
                    if t is not None and t > cutoff:
                        fresh.append(it)
                elif t is not None and t.timestamp() * 1000 > prev + 60000:
                    # 老合集被作者更新过（时间戳变新）
                    fresh.append(it)
            if bootstrap and not fresh and items:
                fresh = items[:BOOTSTRAP_FALLBACK_COUNT]
                tell("最近没有新条目，先拿最新的 %d 条" % len(fresh))

            for it in fresh:
                if added + updated >= max_sources:
                    break
                if should_stop and should_stop():
                    break
                try:
                    tell("下载《%s》…" % it["title"])
                    list_ = fetch_collection(target, it["id"], timeout=timeout)
                    stamp = int(
                        (it["time"].timestamp() * 1000)
                        if it.get("time")
                        else time.time() * 1000
                    )
                    if not list_:
                        seen[_seen_key(target, it["id"])] = stamp
                        continue
                    sources, a, u, sk = merge_sources(sources, list_, removed)
                    added += a
                    updated += u
                    skipped += sk
                    collections += 1
                    seen[_seen_key(target, it["id"])] = stamp
                except Exception:
                    # 单条失败不影响后面的
                    continue

        report.update(
            collections=collections,
            added=added,
            updated=updated,
            skippedDeleted=skipped,
        )
        if added or updated or skipped:
            save_sources(udir, sources)
        _save_seen(udir, seen)

    if not skip_check:
        tell("开始体检…")

        def progress(done, total, stats):
            tell("体检中 %d/%d" % (done, total))

        stats = source_health.run(
            udir,
            keyword=keyword,
            max_checks=check_max,
            concurrency=concurrency,
            timeout=timeout,
            min_interval_ms=min_interval_ms,
            should_stop=should_stop,
            on_progress=progress,
            searcher=searcher,
        )
        report.update(
            checked=stats.get("checked", 0),
            healthy=stats.get("ok", 0),
            failed=stats.get("failed", 0),
            softFailed=stats.get("failedSoft", 0),
            removed=stats.get("removed", 0),
        )

    report["elapsedMs"] = int((time.time() - started) * 1000)
    if errors:
        report["error"] = "；".join(errors[:3])

    prev = load_report(udir)
    _save_report(
        udir,
        {
            "lastDay": day_key(now),
            "lastRunAt": report["at"],
            "report": report,
            "history": (prev.get("history") or [])[-9:] + [report],
        },
    )
    return report
