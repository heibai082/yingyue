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
    books = books_with_content(udir)
    start = max(0, (page - 1) * page_size)
    chunk = books[start : start + page_size]
    updated = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    entries = []
    for b in chunk:
        path = b.get("path") or ""
        key = _book_id(path)
        title = b.get("title") or path
        author = b.get("author") or ""
        base = base_url.rstrip("/")
        if is_comic_book(udir, path):
            acq_links = (
                '<link rel="http://opds-spec.org/acquisition" '
                'type="application/vnd.comicbook+zip" href="%s/opds/book/%s.cbz"/>'
                % (base, key)
            )
        else:
            acq_links = (
                '<link rel="http://opds-spec.org/acquisition" type="text/plain" '
                'href="%s/opds/book/%s.txt"/>'
                '<link rel="http://opds-spec.org/acquisition" type="application/epub+zip" '
                'href="%s/opds/book/%s.epub"/>' % (base, key, base, key)
            )
        entries.append(
            "<entry>"
            "<title>%s</title>"
            "<id>urn:yingyue:book:%s</id>"
            "<updated>%s</updated>"
            "<author><name>%s</name></author>"
            '<link rel="http://opds-spec.org/image" type="image/jpeg" '
            'href="%s/opds/cover/%s"/>'
            '<link rel="subsection" type="application/atom+xml;profile=opds-catalog" '
            'href="%s/opds/book/%s/chapters"/>'
            "%s"
            '<content type="text">%s</content>'
            "</entry>"
            % (
                _xml_escape(title),
                key,
                updated,
                _xml_escape(author),
                _xml_escape(base_url.rstrip("/")),
                key,
                _xml_escape(base_url.rstrip("/")),
                key,
                acq_links,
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

# ---------------- 书库导出（EPUB） ----------------
def _chapter_entries(udir, path):
    return _chapters_of(udir, path)


def books_with_content(udir):
    """只返回「至少有一章正文」的书（OPDS 不该列空书）。"""
    import server

    st = server.load_state(udir)
    out = []
    for b in st.get("books") or []:
        p = b.get("path") or ""
        if p and (_chapter_entries(udir, p) or _comic_chapter_images(udir, p)):
            out.append(b)
    out.sort(key=lambda b: int(b.get("lastReadAt") or 0), reverse=True)
    return out


def _xhtml_escape(text):
    return (
        str(text or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


_VOL_RE = re.compile("卷")


def _group_volumes(chapters):
    """按标题里的「卷」分组：返回 [(卷名, [章节...])]。没有卷就一组。"""
    groups = []
    current = None
    for ch in chapters:
        title = ch.get("title") or ""
        if _VOL_RE.search(title):
            # 卷标题本身如果有正文（有些站点把卷当一章），也保留
            current = (title.strip(), [ch] if (ch.get("text") or "").strip() else [])
            groups.append(current)
        else:
            if current is None:
                current = ("正文", [])
                groups.append(current)
            current[1].append(ch)
    # 只有卷标题、没有章节的组去掉
    return [(name, items) for name, items in groups if items]





def send_test_email(to_addr):
    import smtplib
    import ssl
    from email.message import EmailMessage

    conf = smtp_settings()
    if not conf["host"] or not conf["from"]:
        raise ValueError("还没配置 SMTP")
    if not to_addr or "@" not in to_addr:
        raise ValueError("收件地址不对")
    msg = EmailMessage()
    msg["From"] = conf["from"]
    msg["To"] = to_addr
    msg["Subject"] = "嘤阅 SMTP 测试"
    msg.set_content("如果你收到这封邮件，说明嘤阅的 SMTP 配置可用。")
    ctx = ssl.create_default_context()
    if int(conf["port"] or 465) == 465:
        with smtplib.SMTP_SSL(conf["host"], int(conf["port"] or 465), timeout=20, context=ctx) as c:
            if conf["user"]:
                c.login(conf["user"], conf["pass"])
            c.send_message(msg)
    else:
        with smtplib.SMTP(conf["host"], int(conf["port"] or 587), timeout=20) as c:
            c.starttls(context=ctx)
            if conf["user"]:
                c.login(conf["user"], conf["pass"])
            c.send_message(msg)
    return True


def _cover_dir(udir):
    d = os.path.join(udir, "covers")
    os.makedirs(d, exist_ok=True)
    return d


def _cover_path(udir, book_path):
    import server

    return os.path.join(_cover_dir(udir), server.chapter_key(book_path) + ".img")


def _sniff_ext(data):
    if data[:8].startswith(b"\x89PNG"):
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ".jpg"


def get_cover_bytes(udir, book_path, cover_url=""):
    """封面：优先用缓存；没有就带 SSRF 防护抓一次并落盘。"""
    cp = _cover_path(udir, book_path)
    try:
        if os.path.isfile(cp) and os.path.getsize(cp) > 0:
            with open(cp, "rb") as f:
                return f.read()
    except OSError:
        pass
    if not cover_url:
        return b""
    try:
        data, _ctype = fetch_remote_bytes(cover_url, max_bytes=4 * 1024 * 1024)
        if not data:
            return b""
        with open(cp, "wb") as f:
            f.write(data)
        return data
    except Exception:
        return b""


def build_epub(udir, path, title="", author=""):
    """用已缓存章节拼 EPUB：按「卷」分目录，带一个纯文字封面。"""
    import io
    import zipfile

    chapters = _chapter_entries(udir, path)
    if not chapters:
        raise ValueError("这本书还没有缓存正文")

    book_id = hashlib.sha1(path.encode("utf-8")).hexdigest()
    files = {}
    files["mimetype"] = b"application/epub+zip"
    files["META-INF/container.xml"] = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" '
        'media-type="application/oebps-package+xml"/></rootfiles></container>'
    ).encode("utf-8")

    cover_title = _xhtml_escape(title or path)
    book_meta = {}
    try:
        import server as _server

        st_cov = _server.load_state(udir)
        book_meta = next(
            (b for b in st_cov.get("books") or [] if b.get("path") == path), {}
        ) or {}
    except Exception:
        book_meta = {}
    cover_bytes = get_cover_bytes(udir, path, book_meta.get("coverUrl") or "")
    if cover_bytes:
        ext = _sniff_ext(cover_bytes)
        cname = "cover" + ext
        files["OEBPS/" + cname] = cover_bytes
        cover_html = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>封面</title>'
            '<style>body{margin:0;text-align:center}img{max-width:100%%;max-height:100%%}</style>'
            '</head><body><img src="%s" alt="封面"/></body></html>' % cname
        )
        cover_manifest = '<item id="cover-img" href="%s" media-type="image/%s"/>' % (
            cname,
            "png" if ext == ".png" else ("webp" if ext == ".webp" else "jpeg"),
        )
    else:
        cover_html = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>封面</title></head>'
            '<body style="margin:0;text-align:center;background:#f7f7f7">'
            '<div style="padding-top:35%%"><div style="font-size:28px;font-weight:bold">%s</div>'
            '<div style="font-size:14px;color:#666;margin-top:12px">%s</div>'
            '<div style="font-size:12px;color:#999;margin-top:40px">嘤阅导出</div></div>'
            "</body></html>"
            % (cover_title, _xhtml_escape(author))
        )
        cover_manifest = ""
    files["OEBPS/cover.xhtml"] = cover_html.encode("utf-8")

    manifest = ['<item id="cover" href="cover.xhtml" media-type="application/xhtml+xml"/>']
    if cover_manifest:
        manifest.append(cover_manifest)
    spine = ['<itemref idref="cover"/>']
    nav_groups = []
    n = 0
    for vol_name, items in _group_volumes(chapters):
        nav_items = []
        for ch in items:
            fname = "ch%04d.xhtml" % n
            body = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>%s</title></head>'
                "<body><h2>%s</h2><p>%s</p></body></html>"
                % (
                    _xhtml_escape(ch["title"]),
                    _xhtml_escape(ch["title"]),
                    _xhtml_escape(ch["text"]).replace("\n", "</p><p>"),
                )
            )
            files["OEBPS/" + fname] = body.encode("utf-8")
            manifest.append(
                '<item id="c%d" href="%s" media-type="application/xhtml+xml"/>' % (n, fname)
            )
            spine.append('<itemref idref="c%d"/>' % n)
            nav_items.append('<li><a href="%s">%s</a></li>' % (fname, _xhtml_escape(ch["title"])))
            n += 1
        nav_groups.append(
            '<li><span>%s</span><ol>%s</ol></li>' % (_xhtml_escape(vol_name), "".join(nav_items))
        )

    files["OEBPS/nav.xhtml"] = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml" '
        'xmlns:epub="http://www.idpf.org/2007/ops"><head><title>目录</title></head>'
        '<body><nav epub:type="toc"><h1>目录</h1><ol>%s</ol></nav></body></html>'
        % "".join(nav_groups)
    ).encode("utf-8")

    files["OEBPS/content.opf"] = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="bid">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        '<dc:title>%s</dc:title><dc:creator>%s</dc:creator>'
        '<dc:identifier id="bid">urn:yingyue:%s</dc:identifier><dc:language>zh</dc:language>'
        '<meta name="cover" content="cover"/>'
        "</metadata><manifest>"
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml"/>'
        "%s</manifest><spine>%s</spine></package>"
        % (
            _xhtml_escape(title or path),
            _xhtml_escape(author),
            book_id,
            "".join(manifest),
            "".join(spine),
        )
    ).encode("utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("mimetype", files.pop("mimetype"), compress_type=zipfile.ZIP_STORED)
        for name, data in files.items():
            z.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)
    return buf.getvalue()


# ---------------- Kindle 推送 ----------------
def smtp_configured():
    return bool(os.environ.get("SMTP_HOST") and os.environ.get("SMTP_FROM"))


def send_to_kindle(data, filename, to_addr):
    """把 EPUB 作为附件发到 Kindle 邮箱（SMTP 配置走环境变量）。"""
    import smtplib
    import ssl
    from email.message import EmailMessage

    conf = smtp_settings()
    if not conf["host"] or not conf["from"]:
        raise ValueError("还没配置 SMTP（面板「推送」里填，或设 SMTP_HOST/SMTP_FROM）")
    if not to_addr or "@" not in to_addr:
        raise ValueError("收件地址不对")
    host = conf["host"]
    port = int(conf["port"] or 465)
    user = conf["user"]
    pwd = conf["pass"]
    sender = conf["from"]

    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to_addr
    msg["Subject"] = conf["subject"] or "嘤阅推送"
    msg.set_content("由嘤阅同步服务推送，附件为 EPUB。")
    msg.add_attachment(
        data,
        maintype="application",
        subtype="epub+zip",
        filename=filename,
    )
    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=30, context=ctx) as s:
            if user:
                s.login(user, pwd)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=30) as s:
            s.starttls(context=ctx)
            if user:
                s.login(user, pwd)
            s.send_message(msg)
    return True


# ---------------- 标注 / 笔记 ----------------
def _notes_file(udir):
    return os.path.join(udir, "notes.json")


def load_notes(udir):
    try:
        with open(_notes_file(udir), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return data
    except Exception:
        pass
    return []


def save_notes(udir, items):
    tmp = _notes_file(udir) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items[:2000], f, ensure_ascii=False)
    os.replace(tmp, _notes_file(udir))


def add_note(udir, payload):
    item = {
        "id": payload.get("id") or hashlib.sha1(
            ("%s|%s|%s|%s" % (
                payload.get("path"), payload.get("chapterIndex"),
                payload.get("excerpt"), time.time(),
            )).encode("utf-8")
        ).hexdigest()[:16],
        "path": str(payload.get("path") or ""),
        "title": str(payload.get("title") or ""),
        "chapterIndex": int(payload.get("chapterIndex") or 0),
        "excerpt": str(payload.get("excerpt") or "")[:2000],
        "note": str(payload.get("note") or "")[:2000],
        "createdAt": int(time.time()),
    }
    items = load_notes(udir)
    items.insert(0, item)
    save_notes(udir, items)
    return item


def delete_note(udir, note_id):
    items = load_notes(udir)
    left = [x for x in items if x.get("id") != note_id]
    save_notes(udir, left)
    return len(items) != len(left)


# ---------------- 可观测性 ----------------
METRICS = {
    "requests": 0,
    "errors": 0,
    "by_path": {},
    "by_status": {},
    "latency_ms": [],
    "started_at": int(time.time()),
}


def record_request(path, status, dur_ms):
    METRICS["requests"] += 1
    if status >= 400:
        METRICS["errors"] += 1
    METRICS["by_path"][path] = METRICS["by_path"].get(path, 0) + 1
    METRICS["by_status"][str(status)] = METRICS["by_status"].get(str(status), 0) + 1
    arr = METRICS["latency_ms"]
    arr.append(int(dur_ms))
    if len(arr) > 2000:
        del arr[:1000]
    if METRICS["requests"] % 25 == 0:
        save_metrics()


def metrics_snapshot():
    lat = sorted(METRICS["latency_ms"])
    p95 = lat[int(len(lat) * 0.95)] if lat else 0
    return {
        "requests": METRICS["requests"],
        "errors": METRICS["errors"],
        "byStatus": METRICS["by_status"],
        "topPaths": sorted(
            METRICS["by_path"].items(), key=lambda kv: kv[1], reverse=True
        )[:20],
        "p95ms": p95,
        "uptimeSec": int(time.time()) - METRICS["started_at"],
    }

def metrics_text():
    """Prometheus 文本格式（够 scrape 用）。"""
    snap = metrics_snapshot()
    lines = [
        "# HELP yingyue_requests_total 总请求数",
        "# TYPE yingyue_requests_total counter",
        "yingyue_requests_total %d" % snap["requests"],
        "# TYPE yingyue_errors_total counter",
        "yingyue_errors_total %d" % snap["errors"],
        "# TYPE yingyue_request_duration_ms gauge",
        'yingyue_request_duration_ms{quantile="0.95"} %d' % snap["p95ms"],
        "# TYPE yingyue_uptime_seconds gauge",
        "yingyue_uptime_seconds %d" % snap["uptimeSec"],
    ]
    for path, count in snap["topPaths"]:
        safe = str(path).replace("\\", "\\\\").replace('"', '\\"')
        lines.append('yingyue_requests_by_path{path="%s"} %d' % (safe, count))
    for status, count in snap["byStatus"].items():
        lines.append('yingyue_requests_by_status{status="%s"} %d' % (status, count))
    return "\n".join(lines) + "\n"

# ---------------- 本地设置（SMTP 等，面板里可改） ----------------
def _settings_file():
    import server

    return os.path.join(server.DATA_DIR, "server_settings.json")


def load_server_settings():
    try:
        with open(_settings_file(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_server_settings(data):
    tmp = _settings_file() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, _settings_file())


def smtp_settings():
    """面板里存的值优先，其次环境变量。"""
    d = load_server_settings().get("smtp") or {}
    return {
        "host": d.get("host") or os.environ.get("SMTP_HOST", ""),
        "port": int(d.get("port") or os.environ.get("SMTP_PORT", "465") or 465),
        "user": d.get("user") or os.environ.get("SMTP_USER", ""),
        "pass": d.get("pass") or os.environ.get("SMTP_PASS", ""),
        "from": d.get("from") or os.environ.get("SMTP_FROM", ""),
        "to": d.get("to") or os.environ.get("KINDLE_TO", ""),
        "subject": d.get("subject") or os.environ.get("SMTP_SUBJECT", "嘤阅推送"),
    }


def save_smtp_settings(payload):
    data = load_server_settings()
    data["smtp"] = {
        "host": str(payload.get("host") or "").strip(),
        "port": int(payload.get("port") or 465),
        "user": str(payload.get("user") or "").strip(),
        "pass": str(payload.get("pass") or ""),
        "from": str(payload.get("from") or "").strip(),
        "to": str(payload.get("to") or "").strip(),
        "subject": str(payload.get("subject") or "嘤阅推送").strip(),
    }
    save_server_settings(data)
    return data["smtp"]


# ---------------- 封面缓存清理 ----------------
def prune_covers(udir, max_files=500):
    """封面缓存只保留最近 max_files 张（按修改时间）。返回删掉的数量。"""
    d = os.path.join(udir, "covers")
    try:
        items = [
            (os.path.getmtime(os.path.join(d, n)), os.path.join(d, n))
            for n in os.listdir(d)
            if os.path.isfile(os.path.join(d, n))
        ]
    except OSError:
        return 0
    if len(items) <= max_files:
        return 0
    items.sort()
    removed = 0
    for _ts, path in items[: len(items) - max_files]:
        try:
            os.remove(path)
            removed += 1
        except OSError:
            pass
    return removed


# ---------------- 指标持久化 ----------------
def _metrics_file():
    import server

    return os.path.join(server.DATA_DIR, "metrics.json")


def load_metrics():
    try:
        with open(_metrics_file(), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            METRICS["requests"] = int(data.get("requests") or 0)
            METRICS["errors"] = int(data.get("errors") or 0)
            METRICS["by_path"] = data.get("by_path") or {}
            METRICS["by_status"] = data.get("by_status") or {}
    except Exception:
        pass


def save_metrics():
    try:
        tmp = _metrics_file() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({
                "requests": METRICS["requests"],
                "errors": METRICS["errors"],
                "by_path": METRICS["by_path"],
                "by_status": METRICS["by_status"],
            }, f, ensure_ascii=False)
        os.replace(tmp, _metrics_file())
    except Exception:
        pass


# ---------------- OPDS2（JSON） ----------------
def opds2_json(udir, base_url, page_size=50):
    books = books_with_content(udir)[:page_size]
    base = base_url.rstrip("/")
    pubs = []
    for b in books:
        path = b.get("path") or ""
        key = _book_id(path)
        pubs.append({
            "metadata": {
                "@type": "http://schema.org/Book",
                "title": b.get("title") or path,
                "author": b.get("author") or "",
                "identifier": "urn:yingyue:book:%s" % key,
                "modified": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
            "links": [
                {"rel": "http://opds-spec.org/acquisition",
                 "href": "%s/opds/book/%s.epub" % (base, key),
                 "type": "application/epub+zip"},
                {"rel": "http://opds-spec.org/acquisition",
                 "href": "%s/opds/book/%s.txt" % (base, key),
                 "type": "text/plain"},
                {"rel": "http://opds-spec.org/image",
                 "href": "%s/opds/cover/%s" % (base, key),
                 "type": "image/jpeg"},
            ],
        })
    return {
        "metadata": {"title": "嘤阅书库"},
        "links": [
            {"rel": "self", "href": "%s/opds2" % base,
             "type": "application/opds+json"},
            {"rel": "http://opds-spec.org/acquisition",
             "href": "%s/opds" % base,
             "type": "application/atom+xml;profile=opds-catalog"},
        ],
        "publications": pubs,
    }

load_metrics()

# ---------------- 漫画：CBZ 导出 ----------------
IMG_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif")


def _comic_chapter_images(udir, path):
    """返回 [(章号, [图片文件...])]，按章号排序。"""
    import server

    folder = os.path.join(server.chapters_dir(udir), server.chapter_key(path))
    out = []
    try:
        for name in sorted(os.listdir(folder)):
            m = re.match(r"^(\d+)$", name)
            if not m:
                continue
            chdir = os.path.join(folder, name)
            if not os.path.isdir(chdir):
                continue
            imgs = sorted(
                os.path.join(chdir, f)
                for f in os.listdir(chdir)
                if f.lower().endswith(IMG_EXTS)
            )
            if imgs:
                out.append((int(m.group(1)), imgs))
    except OSError:
        pass
    return out


def is_comic_book(udir, path):
    return bool(_comic_chapter_images(udir, path))


def build_cbz(udir, path, title="", author=""):
    """把已缓存图片按章顺序打成 CBZ，附 ComicInfo.xml。"""
    import io as _io
    import zipfile

    chapters = _comic_chapter_images(udir, path)
    if not chapters:
        raise ValueError("这本书还没有缓存漫画图片")
    buf = _io.BytesIO()
    page = 0
    with zipfile.ZipFile(buf, "w") as z:
        for ch_index, imgs in chapters:
            for i, img in enumerate(imgs):
                page += 1
                ext = os.path.splitext(img)[1].lower() or ".jpg"
                name = "%04d_%03d%s" % (ch_index + 1, i + 1, ext)
                with open(img, "rb") as f:
                    z.writestr(name, f.read(), compress_type=zipfile.ZIP_STORED)
        info = (
            '<?xml version="1.0" encoding="utf-8"?>'
            "<ComicInfo><Title>%s</Title><Writer>%s</Writer>"
            "<PageCount>%d</PageCount><Series>%s</Series></ComicInfo>"
            % (_xhtml_escape(title), _xhtml_escape(author), page, _xhtml_escape(title))
        )
        z.writestr("ComicInfo.xml", info.encode("utf-8"))
    return buf.getvalue()

# ---------------- 签名图片 token（短时有效，替代长期令牌） ----------------
def _sign_secret():
    import server

    env = os.environ.get("SIGN_SECRET", "").strip()
    if env:
        return env.encode("utf-8")
    path = os.path.join(server.DATA_DIR, "sign_secret")
    try:
        if os.path.isfile(path):
            with open(path, "rb") as f:
                data = f.read().strip()
            if data:
                return data
        secret = os.urandom(32).hex().encode("ascii")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(secret)
        return secret
    except Exception:
        return b"yingyue-fallback-secret"


def make_image_sig(resource, ttl=86400):
    """返回 (exp, sig)；resource 是图片的稳定标识（如 key/idx/n 或远程 URL）。"""
    exp = int(time.time()) + int(ttl)
    import hashlib
    import hmac

    msg = ("%s|%d" % (resource, exp)).encode("utf-8")
    sig = hmac.new(_sign_secret(), msg, hashlib.sha256).hexdigest()[:32]
    return exp, sig


def check_image_sig(resource, exp, sig):
    try:
        exp = int(exp)
    except Exception:
        return False
    if exp < int(time.time()):
        return False
    import hashlib
    import hmac

    msg = ("%s|%d" % (resource, exp)).encode("utf-8")
    want = hmac.new(_sign_secret(), msg, hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(want, str(sig or ""))


# ---------------- 单话 CBZ ----------------
def build_cbz_chapter(udir, path, index, title="", author=""):
    import io as _io
    import zipfile

    chapters = dict(_comic_chapter_images(udir, path))
    imgs = chapters.get(int(index)) or []
    if not imgs:
        raise ValueError("这一话还没有缓存图片")
    buf = _io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        page = 0
        for i, img in enumerate(imgs):
            page += 1
            ext = os.path.splitext(img)[1].lower() or ".jpg"
            with open(img, "rb") as f:
                z.writestr("%04d%s" % (i + 1, ext), f.read(), compress_type=zipfile.ZIP_STORED)
        info = (
            '<?xml version="1.0" encoding="utf-8"?>'
            "<ComicInfo><Title>%s</Title><Writer>%s</Writer>"
            "<PageCount>%d</PageCount><Series>%s</Series><Number>%d</Number></ComicInfo>"
            % (_xhtml_escape(title), _xhtml_escape(author), page, _xhtml_escape(title), int(index) + 1)
        )
        z.writestr("ComicInfo.xml", info.encode("utf-8"))
    return buf.getvalue()

# ---------------- 单书章节 OPDS（per-chapter discovery） ----------------
def chapter_entries(udir, book_path):
    """目录：优先用 bookmeta 的章节表；没有就用已缓存章节。"""
    import server

    import server as _srv

    import source_engine

    meta = _srv.load_book_meta(udir, book_path) or {}
    chapters = meta.get("chapters") or []
    cached = {ch["index"] for ch in _chapters_of(udir, book_path)}
    comic = {i for i, _imgs in _comic_chapter_images(udir, book_path)}
    out = []
    if chapters:
        chapters = source_engine.normalize_chapters(chapters)
        for i, c in enumerate(chapters):
            title = c.get("title") or ("第 %d 章" % (i + 1))
            out.append({"index": i, "title": title, "cached": i in cached, "comic": i in comic})
    else:
        merged = []
        for ch in _chapters_of(udir, book_path):
            merged.append({"title": ch["title"], "url": "text:%d" % ch["index"], "_idx": ch["index"], "_comic": False})
        for i in sorted(comic):
            merged.append({"title": "第 %d 话" % (i + 1), "url": "img:%d" % i, "_idx": i, "_comic": True})
        merged = source_engine.normalize_chapters(merged)
        for pos, c in enumerate(merged):
            out.append({
                "index": c.get("_idx", pos),
                "title": c.get("title") or ("第 %d 章" % (pos + 1)),
                "cached": True,
                "comic": bool(c.get("_comic")),
            })
    return out


def chapter_feed(udir, book_path, base_url):
    import server

    base = base_url.rstrip("/")
    key = _book_id(book_path)
    entries = []
    for c in chapter_entries(udir, book_path):
        idx = c["index"]
        if not c["cached"]:
            link = ""
        elif c["comic"]:
            link = (
                '<link rel="http://opds-spec.org/acquisition" '
                'type="application/vnd.comicbook+zip" '
                'href="%s/opds/book/%s/%d.cbz"/>' % (base, key, idx)
            )
        else:
            link = (
                '<link rel="http://opds-spec.org/acquisition" type="text/plain" '
                'href="%s/opds/chapter.txt?path=%s&index=%d"/>'
                % (base, urllib.parse.quote(book_path, safe=""), idx)
            )
        entries.append(
            "<entry><title>%s</title><id>urn:yingyue:chapter:%s:%d</id>"
            "<updated>%s</updated>%s</entry>"
            % (
                _xml_escape(c["title"]),
                key,
                idx,
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                link,
            )
        )
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:opds="http://opds-spec.org/2010/catalog">'
        "<id>urn:yingyue:book:%s:chapters</id><title>目录</title>"
        "<updated>%s</updated>%s</feed>"
        % (
            key,
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "".join(entries),
        )
    )


def chapter_text(udir, book_path, index):
    for ch in _chapters_of(udir, book_path):
        if ch["index"] == int(index):
            return "%s\n\n%s" % (ch["title"], ch["text"])
    raise ValueError("这一章还没有缓存正文")
