"""源仓库（yckceo 阅读源仓库）抓取 —— 服务端版。

逻辑逐条对齐 App 的 `lib/src/source/source_hub.dart`，两边解析结果要一致，
否则同一天 NAS 和手机会对「哪些合集更新过」得出不同判断：

- 列表页：`<h2><a href="/yuedu/shuyuans/content/id/N.html">标题</a>
  <p class="m-right">3天前</p></h2>`，附近还有「源数量:N」
- 合集 JSON：`/yuedu/shuyuans/json/id/N.json`（302 到 jsDelivr），
  内容是「阅读 3.0」书源数组
- 时间文案：刚刚 / N分钟前 / N小时前 / N天前 / N周前 / N月前 / 昨天 / 前天 /
  `11/12 11:41` / `2026-11-12 11:41`

只用标准库（服务端镜像里除了 cryptography 没装别的，别为这点功能加依赖）。
"""

import gzip
import io
import json
import re
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

UA = (
    "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Mobile Safari/537.36"
)

DEFAULT_BASE = "https://www.yckceo.com"


class HubError(Exception):
    pass


# ---------- 目标（站点 + 合集/单源） ----------


class HubTarget:
    """一个源仓库地址。`segment` 决定是合集页还是单书源页。"""

    def __init__(self, base_url, kind="collections"):
        self.base_url = base_url.rstrip("/")
        self.kind = "sources" if kind == "sources" else "collections"

    @property
    def segment(self):
        return "shuyuan" if self.kind == "sources" else "shuyuans"

    @property
    def index_url(self):
        return "%s/yuedu/%s/index.html" % (self.base_url, self.segment)

    @property
    def host_key(self):
        u = urllib.parse.urlparse(self.base_url)
        host = u.hostname or self.base_url
        if u.port:
            return "%s:%d" % (host, u.port)
        return host

    @property
    def label(self):
        u = urllib.parse.urlparse(self.base_url)
        return "%s（%s）" % (u.hostname or self.base_url, "单源" if self.kind == "sources" else "合集")

    @staticmethod
    def parse(text):
        raw = (text or "").strip()
        if not raw:
            return None
        if "://" not in raw:
            raw = "https://" + raw
        u = urllib.parse.urlparse(raw)
        if not u.hostname:
            return None
        path = u.path or ""
        # 合集是 shuyuans，单源是 shuyuan —— 先判长的，别被短前缀骗了
        if "/yuedu/shuyuans" in path:
            kind = "collections"
        elif "/yuedu/shuyuan" in path:
            kind = "sources"
        else:
            kind = "collections"
        base = "%s://%s" % (u.scheme or "https", u.netloc)
        return HubTarget(base, kind)

    @staticmethod
    def parse_all(text, fallback=True):
        out = []
        seen = set()
        for line in (text or "").splitlines():
            t = HubTarget.parse(line)
            if t is None:
                continue
            if t.index_url in seen:
                continue
            seen.add(t.index_url)
            out.append(t)
        if not out and fallback:
            return [HubTarget(DEFAULT_BASE, "collections")]
        return out


# ---------- 时间解析 ----------


_REL = re.compile(r"^(\d+)\s*(分钟|小时|天|周|月)前$")
_FULL = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[ T](\d{1,2}):(\d{2}))?$")
_MD = re.compile(r"^(\d{1,2})/(\d{1,2})(?:\s+(\d{1,2}):(\d{2}))?$")


def parse_hub_time(raw, now=None):
    """把页面上的中文相对时间解析成 datetime；解析不出来返回 None。"""
    text = (raw or "").strip()
    if not text:
        return None
    base = now or datetime.now()
    if text in ("刚刚", "刚才"):
        return base
    m = _REL.match(text)
    if m:
        n = int(m.group(1))
        unit = m.group(2)
        if unit == "分钟":
            return base - timedelta(minutes=n)
        if unit == "小时":
            return base - timedelta(hours=n)
        if unit == "天":
            return base - timedelta(days=n)
        if unit == "周":
            return base - timedelta(days=n * 7)
        return base - timedelta(days=n * 30)
    if text == "昨天":
        return base - timedelta(days=1)
    if text == "今天":
        return base
    if text == "前天":
        return base - timedelta(days=2)
    m = _FULL.match(text)
    if m:
        return datetime(
            int(m.group(1)),
            int(m.group(2)),
            int(m.group(3)),
            int(m.group(4) or 0),
            int(m.group(5) or 0),
        )
    m = _MD.match(text)
    if m:
        try:
            parsed = datetime(
                base.year, int(m.group(1)), int(m.group(2)),
                int(m.group(3) or 0), int(m.group(4) or 0),
            )
        except ValueError:
            return None
        # 比现在还晚一天以上 → 认为是去年的
        if parsed > base + timedelta(days=1):
            try:
                parsed = parsed.replace(year=parsed.year - 1)
            except ValueError:
                pass
        return parsed
    return None


def _strip_tags(s):
    s = re.sub(r"<[^>]*>", "", s or "")
    for a, b in (
        ("&nbsp;", " "),
        ("&middot;", "·"),
        ("&hellip;", "…"),
        ("&mdash;", "—"),
        ("&quot;", '"'),
        ("&#39;", "'"),
        ("&lt;", "<"),
        ("&gt;", ">"),
        ("&amp;", "&"),
    ):
        s = s.replace(a, b)
    return s


# ---------- 列表页解析 ----------


def parse_hub_index(html, base_url=DEFAULT_BASE, segment="shuyuans", now=None):
    """解析列表页，按页面顺序返回（新的在前）。"""
    items = []
    block = re.compile(
        r'<h2[^>]*>\s*<a href="(?P<href>/yuedu/%s/content/id/(?P<id>\d+)\.html)"[^>]*>'
        r"(?P<title>.*?)</a>\s*"
        r'(?:<p class="m-right"[^>]*>(?P<time>[^<]*)</p>)?' % re.escape(segment),
        re.S,
    )
    for m in block.finditer(html or ""):
        item_id = int(m.group("id"))
        if item_id <= 0:
            continue
        title = _strip_tags(m.group("title")).strip()
        raw_time = _strip_tags(m.group("time") or "").strip()
        tail = html[m.end(): m.end() + 400]
        cm = re.search(r"源数量[:：]\s*(\d+)", tail)
        items.append(
            {
                "id": item_id,
                "title": title,
                "jsonUrl": "%s/yuedu/%s/json/id/%d.json" % (base_url.rstrip("/"), segment, item_id),
                "time": parse_hub_time(raw_time, now=now),
                "rawTime": raw_time,
                "sourceCount": int(cm.group(1)) if cm else 0,
            }
        )
    return items


# ---------- 网络 ----------


def _get(url, timeout=20):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "*/*",
            # 别让站点给我们 gzip，省得为了几个字节引入解压逻辑
            "Accept-Encoding": "identity",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        code = getattr(resp, "status", 200)
        enc = (resp.headers.get("Content-Encoding") or "").lower()
    if code != 200:
        raise HubError("HTTP %s（%s）" % (code, url))
    if enc == "gzip" or raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
        except Exception:
            pass
    return raw


def fetch_latest(target, pages=1, timeout=20, now=None):
    out = []
    for page in range(1, max(1, int(pages)) + 1):
        url = target.index_url + ("?page=%d" % page if page > 1 else "")
        raw = _get(url, timeout=timeout)
        html = raw.decode("utf-8", "replace")
        out.extend(
            parse_hub_index(html, base_url=target.base_url, segment=target.segment, now=now)
        )
    return out


def fetch_collection(target, item_id, timeout=20):
    """下载一个合集（或单个书源）的全部书源。"""
    url = "%s/yuedu/%s/json/id/%s.json" % (target.base_url, target.segment, item_id)
    raw = _get(url, timeout=timeout)
    try:
        decoded = json.loads(raw.decode("utf-8-sig", "replace"))
    except Exception as e:
        raise HubError("合集 JSON 解析失败（%s）：%s" % (url, e))
    if isinstance(decoded, list):
        items = decoded
    elif isinstance(decoded, dict) and isinstance(decoded.get("sources"), list):
        items = decoded["sources"]
    else:
        items = []
    return [x for x in items if isinstance(x, dict)]
