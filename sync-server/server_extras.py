#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""嘤阅同步服务的「对外协议」扩展（参考 Talebook 的 OPDS / KOSync 做法）。

只依赖标准库：
  - is_public_http_url / fetch_remote_bytes：抓图前做 SSRF 防护（禁止内网/环回/链路本地）
  - KOSync：给 KOReader 之类设备同步阅读进度（/users/auth、/syncs/progress）
  - OPDS 1.2：把服务器上已缓存的章节导出成 txt，供第三方阅读器订阅
"""

import hashlib
import ipaddress
import json
import os
import re
import socket
import time
import urllib.parse
import urllib.request

MAX_IMAGE_BYTES = 15 * 1024 * 1024
MAX_OPDS_TEXT_BYTES = 32 * 1024 * 1024


# ---------------- SSRF 防护 ----------------
def is_public_http_url(url):
    """只允许 http/https，且解析出来的地址必须是公网地址。"""
    try:
        p = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    host = p.hostname
    # 直接写 IP 字面量时也要校验
    try:
        infos = socket.getaddrinfo(host, p.port or (443 if p.scheme == "https" else 80))
    except OSError:
        return False
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return False
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            return False
    return True


def fetch_remote_bytes(url, referer="", max_bytes=MAX_IMAGE_BYTES, timeout=25):
    """带 SSRF 防护、大小上限的远程抓取。"""
    if not is_public_http_url(url):
        raise ValueError("不允许访问内网/非 http(s) 地址")
    req = urllib.request.Request(url, headers={
        "Referer": referer or url,
        "User-Agent": (
            "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36"
        ),
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(max_bytes + 1)
        ctype = (r.headers.get("Content-Type") or "image/jpeg").split(";")[0]
    if len(data) > max_bytes:
        raise ValueError("远程文件太大")
    return data, ctype


# ---------------- KOSync ----------------
def md5_hex(text):
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def kosync_auth(headers, tokens, panel_user):
    """KOReader 发的是 md5(用户名) / md5(密码)；用面板账号或任意令牌校验。"""
    user_hash = (headers.get("x-auth-user") or "").strip()
    key_hash = (headers.get("x-auth-key") or "").strip()
    if not user_hash or not key_hash:
        return None
    if user_hash != md5_hex(panel_user):
        # 也允许用令牌名当账号
        names = set(tokens.values())
        if user_hash not in {md5_hex(n) for n in names}:
            return None
    for tok in tokens.keys():
        if key_hash == md5_hex(tok):
            return "kosync"
    return None


def _kosync_file(udir):
    return os.path.join(udir, "kosync.json")


def kosync_load(udir):
    try:
        with open(_kosync_file(udir), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def kosync_save(udir, doc, payload):
    data = kosync_load(udir)
    data[doc] = payload
    tmp = _kosync_file(udir) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, _kosync_file(udir))
    return payload


def kosync_get(udir, doc):
    return kosync_load(udir).get(doc)


# ---------------- OPDS ----------------
def _xml_escape(s):
    return (
        str(s or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _book_id(path):
    return hashlib.sha1(path.encode("utf-8")).hexdigest()[:16]


def _chapters_of(udir, path):
    """返回这本书已缓存的章节（按章号），每项含 title/text。"""
    import server  # 复用 chapter_key/chapters_dir/load_chapter

    key = server.chapter_key(path)
    folder = os.path.join(server.chapters_dir(udir), key)
    if not os.path.isdir(folder):
        return []
    out = []
    for name in sorted(os.listdir(folder)):
        m = re.match(r"^(\d+)\.json$", name)
        if not m:
            continue
        try:
            with open(os.path.join(folder, name), "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if data.get("text"):
            out.append(
                {
                    "index": int(m.group(1)),
                    "title": data.get("title") or "第 %d 章" % (int(m.group(1)) + 1),
                    "text": data["text"],
                }
            )
    return out


def build_book_text(udir, book_path):
    parts = []
    for ch in _chapters_of(udir, book_path):
        parts.append(ch["title"])
        parts.append("")
        parts.append(ch["text"])
        parts.append("\n\n")
    text = "\n".join(parts).strip()
    if len(text.encode("utf-8")) > MAX_OPDS_TEXT_BYTES:
        raise ValueError("这本书太大，OPDS 导出请分册")
    return text


def opds_feed(udir, base_url, page=1, page_size=50):
    import server

    st = server.load_state(udir)
    books = sorted(
        st.get("books") or [],
        key=lambda b: int(b.get("lastReadAt") or 0),
        reverse=True,
    )
    start = max(0, (page - 1) * page_size)
    chunk = books[start : start + page_size]
    updated = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    entries = []
    for b in chunk:
        path = b.get("path") or ""
        key = _book_id(path)
        title = b.get("title") or path
        author = b.get("author") or ""
        entries.append(
            "<entry>"
            "<title>%s</title>"
            "<id>urn:yingyue:book:%s</id>"
            "<updated>%s</updated>"
            "<author><name>%s</name></author>"
            '<link rel="http://opds-spec.org/acquisition" type="text/plain" '
            'href="%s/opds/book/%s.txt"/>'
            "<content type=\"text\">%s</content>"
            "</entry>"
            % (
                _xml_escape(title),
                key,
                updated,
                _xml_escape(author),
                _xml_escape(base_url.rstrip("/")),
                key,
                _xml_escape(b.get("intro") or ""),
            )
        )
    next_link = ""
    if len(books) > start + page_size:
        next_link = (
            '<link rel="next" type="application/atom+xml;profile=opds-catalog" '
            'href="%s/opds?page=%d"/>' % (_xml_escape(base_url.rstrip("/")), page + 1)
        )
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:opds="http://opds-spec.org/2010/catalog">'
        "<id>urn:yingyue:opds</id>"
        "<title>嘤阅书库</title>"
        "<updated>%s</updated>"
        '<link rel="self" type="application/atom+xml;profile=opds-catalog" '
        'href="%s/opds?page=%d"/>'
        "%s%s"
        "</feed>"
        % (updated, _xml_escape(base_url.rstrip("/")), page, next_link, "".join(entries))
    )

# ---------------- 阅读 / 下载历史 ----------------
MAX_HISTORY = 500


def _history_file(udir):
    return os.path.join(udir, "history.json")


def load_history(udir):
    try:
        with open(_history_file(udir), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            data.setdefault("read", [])
            data.setdefault("download", [])
            return data
    except Exception:
        pass
    return {"read": [], "download": []}


def save_history(udir, data):
    tmp = _history_file(udir) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, _history_file(udir))


def record_event(udir, kind, entry):
    """kind: read / download；同一本书同一天同一章只记一次（避免刷屏）。"""
    data = load_history(udir)
    items = data.setdefault(kind, [])
    day = time.strftime("%Y-%m-%d", time.localtime(entry.get("ts", time.time())))
    key = (entry.get("path"), entry.get("chapterIndex"), day)
    for old in items[:20]:
        old_day = time.strftime(
            "%Y-%m-%d", time.localtime(old.get("ts", 0))
        )
        if (old.get("path"), old.get("chapterIndex"), old_day) == key:
            return
    items.insert(0, entry)
    del items[MAX_HISTORY:]
    save_history(udir, data)


def record_read_if_newer(udir, before, after):
    """state 推送时对比进度，只有真的前进了才记阅读历史。"""
    old_map = {b.get("path"): b for b in before.get("books") or []}
    for b in after.get("books") or []:
        path = b.get("path")
        if not path:
            continue
        old = old_map.get(path) or {}
        new_ts = int(b.get("lastReadAt") or 0)
        old_ts = int(old.get("lastReadAt") or 0)
        if new_ts <= old_ts:
            continue
        record_event(
            udir,
            "read",
            {
                "ts": new_ts // 1000,
                "path": path,
                "title": b.get("title") or "",
                "chapterIndex": int(b.get("chapterIndex") or 0),
                "total": int(b.get("total") or 0),
                "device": b.get("device") or "",
            },
        )
