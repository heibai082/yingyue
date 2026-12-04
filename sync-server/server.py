#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""嘤阅同步服务（单文件，只用标准库，方便 Docker 里跑）。

能力：
  - REST 状态同步：GET/POST /api/state（书架进度、书签、阅读统计，按时间取新合并）
  - 备份：GET/POST /api/backups、下载/删除、自动保留最近 N 份
  - WebDAV 子集（/dav/）：OPTIONS / PROPFIND / MKCOL / PUT / GET / DELETE
  - macOS / iOS 风格网页面板（/）
  - 外网访问：可放反向代理后面（支持 X-Forwarded-*），配 PUBLIC_URL 只影响提示文案
  - 多用户：一个服务可以给几个朋友用，令牌不同、数据目录互相隔离

环境变量：
  SYNC_TOKEN    单用户令牌（默认 yingyue）
  SYNC_TOKENS   多用户写法：me:abc,friend:xyz（优先于 SYNC_TOKEN）
  DATA_DIR      数据目录（默认脚本旁 ./data；Docker 里 /data）
  BACKUP_KEEP   每个用户保留备份份数（默认 14）
  PORT          端口（默认 8090）
  PUBLIC_URL    外网地址（仅用于 /api/config 与提示，例如 https://sync.example.com）
"""

import base64
import http.cookies
import io
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import server_extras
import source_daily
import source_engine
import source_health

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(ROOT, "data"))
BACKUP_KEEP = int(os.environ.get("BACKUP_KEEP", "14"))
PORT = int(os.environ.get("PORT", "8090"))
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")

# 版本号（workflow 会读取这个常量）
SYNC_VERSION = "1.5"
USERS_DIR = os.path.join(DATA_DIR, "users")

# 网页面板：账号密码登录（浏览器记住 30 天），App 仍用 Bearer 令牌
UI_USER = os.environ.get("UI_USER", "admin")
UI_PASSWORD = os.environ.get("UI_PASSWORD", "admin")  # 默认 admin/admin，可在面板里改
UI_SESSION_DAYS = int(os.environ.get("UI_SESSION_DAYS", "30"))
ACCESS_CODE = os.environ.get("ACCESS_CODE", "").strip()  # 非空则允许「只用访问码」登录（访客）
SESSIONS_FILE = os.path.join(DATA_DIR, "sessions.json")
UI_SESSIONS = {}  # sid -> {"user": name, "exp": ts}


def load_sessions():
    try:
        with open(SESSIONS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        now = time.time()
        return {k: v for k, v in data.items() if isinstance(v, dict) and v.get("exp", 0) > now}
    except Exception:
        return {}


def save_sessions():
    try:
        tmp = SESSIONS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(UI_SESSIONS, f)
        os.replace(tmp, SESSIONS_FILE)
    except Exception:
        pass


AUTH_FILE = os.path.join(DATA_DIR, "ui_auth.json")


def load_ui_auth():
    """面板账号密码：优先用 ui_auth.json（面板里改过的），否则用环境变量/默认 admin。"""
    try:
        with open(AUTH_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        u = (data.get("username") or "").strip()
        p = data.get("password") or ""
        if u and p:
            return u, p
    except Exception:
        pass
    return UI_USER, UI_PASSWORD


def save_ui_auth(username, password):
    tmp = AUTH_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"username": username, "password": password}, f)
    os.replace(tmp, AUTH_FILE)

TOKENS_FILE = os.path.join(DATA_DIR, "tokens.json")


def load_token_overrides():
    try:
        with open(TOKENS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items() if k and v}
    except Exception:
        pass
    return {}


def apply_token_overrides():
    """面板里改过的令牌优先：有覆盖的用户，丢掉环境变量里的旧令牌。"""
    overrides = load_token_overrides()
    if not overrides:
        return
    users = set(overrides.values())
    for tok in [t for t, u in list(TOKENS.items()) if u in users]:
        TOKENS.pop(tok, None)
    TOKENS.update(overrides)


def save_token_overrides():
    try:
        tmp = TOKENS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(TOKENS, f)
        os.replace(tmp, TOKENS_FILE)
    except Exception:
        pass


def token_of_user(name):
    for tok, u in TOKENS.items():
        if u == name:
            return tok
    return ""

def check_login(username, password):
    """返回用户目录名；失败返回 None。

    支持两种：
      1. 用户名 = 令牌对应的名字（如 me / friend），密码 = 该令牌
      2. 用户名 = UI_USER，密码 = UI_PASSWORD（管理员，进入第一个用户的数据）
    """
    username = (username or "").strip()
    password = (password or "").strip()
    if not password:
        return None
    panel_user, panel_pass = load_ui_auth()
    if username == panel_user and password == panel_pass:
        return next(iter(TOKENS.values()))
    if username in set(TOKENS.values()) and TOKENS.get(password) == username:
        return username
    for tok, name in TOKENS.items():
        if name == username and tok == password:
            return name
    first = 'me' if 'me' in TOKENS.values() else next(iter(TOKENS.values()))
    if username == UI_USER and password == (UI_PASSWORD or next(iter(TOKENS.keys()))):
        return first
    return None

LOCK = threading.Lock()
LOGIN_FAILS = {}  # ip -> [count, first_ts]
RATE_LIMIT = {}  # token -> [count, window_start]
RATE_PER_MIN = int(os.environ.get("RATE_PER_MIN", "120"))
MAX_POST_BYTES = 64 * 1024 * 1024
STARTED_AT = time.time()

# 书源每日任务（拉新 + 体检）：同一时刻只允许跑一个，避免两轮体检互相踩
SOURCE_DAILY_RUNNING = threading.Event()


def parse_tokens():
    """令牌 → 用户名。支持 SYNC_TOKENS=me:abc,friend:xyz 或单 SYNC_TOKEN。"""
    raw = os.environ.get("SYNC_TOKENS", "").strip()
    if raw:
        out = {}
        for part in raw.split(","):
            part = part.strip()
            if not part:
                continue
            if ":" in part:
                name, tok = part.split(":", 1)
                name, tok = name.strip(), tok.strip()
            else:
                name, tok = "user%d" % (len(out) + 1), part
            if tok:
                out[tok] = name or ("user%d" % (len(out) + 1))
        if out:
            return out
    return {os.environ.get("SYNC_TOKEN", "yingyue"): "default"}


TOKENS = parse_tokens()


def safe_user(name):
    return re.sub(r"[^0-9A-Za-z_\-\u4e00-\u9fff]", "_", name)[:40] or "default"


def user_dir(name):
    d = os.path.join(USERS_DIR, safe_user(name))
    os.makedirs(os.path.join(d, "backups"), exist_ok=True)
    os.makedirs(os.path.join(d, "dav"), exist_ok=True)
    return d


def state_file(udir):
    return os.path.join(udir, "state.json")


def load_state(udir):
    try:
        with open(state_file(udir), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {"version": 1, "updatedAt": 0, "books": [], "bookmarks": [], "devices": {}, "stats": {}}


def save_state(udir, state):
    p = state_file(udir)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def merge_state(cur, incoming):
    """按「时间取新」合并：同一本书 / 同一条书签以新的为准。"""
    if not isinstance(incoming, dict):
        return cur
    now = int(time.time() * 1000)
    cur_books = {b.get("path") or b.get("id"): b for b in cur.get("books", []) if isinstance(b, dict)}
    for b in incoming.get("books", []) or []:
        if not isinstance(b, dict):
            continue
        key = b.get("path") or b.get("id")
        if not key:
            continue
        old = cur_books.get(key)
        if old is None or int(b.get("lastReadAt") or 0) >= int(old.get("lastReadAt") or 0):
            merged = dict(old or {})
            merged.update(b)
            cur_books[key] = merged
    cur["books"] = sorted(cur_books.values(), key=lambda b: int(b.get("lastReadAt") or 0), reverse=True)

    marks = {m.get("id"): m for m in cur.get("bookmarks", []) if isinstance(m, dict)}
    for m in incoming.get("bookmarks", []) or []:
        if isinstance(m, dict) and m.get("id"):
            marks[m["id"]] = m
    cur["bookmarks"] = sorted(marks.values(), key=lambda m: int(m.get("createdAt") or 0), reverse=True)

    stats = cur.get("stats") if isinstance(cur.get("stats"), dict) else {}
    inc = incoming.get("stats") if isinstance(incoming.get("stats"), dict) else {}
    stats["totalSeconds"] = max(int(stats.get("totalSeconds") or 0), int(inc.get("totalSeconds") or 0))
    stats["finishedBooks"] = max(int(stats.get("finishedBooks") or 0), int(inc.get("finishedBooks") or 0))
    days = stats.get("days") if isinstance(stats.get("days"), dict) else {}
    for k, v in (inc.get("days") or {}).items():
        try:
            days[k] = max(int(days.get(k) or 0), int(v or 0))
        except Exception:
            continue
    stats["days"] = days
    cur["stats"] = stats

    devices = cur.get("devices") if isinstance(cur.get("devices"), dict) else {}
    for name, info in (incoming.get("devices") or {}).items():
        if isinstance(info, dict):
            merged = dict(devices.get(name) or {})
            merged.update(info)
            merged["lastSeen"] = now
            devices[name] = merged
    cur["devices"] = devices
    cur["version"] = 1
    cur["updatedAt"] = now
    return cur


def load_sources(udir):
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


def find_source(udir, source_url):
    for s in load_sources(udir):
        if (s.get("bookSourceUrl") or "").rstrip("/") == (source_url or "").rstrip("/"):
            return s
    return None


def search_online(udir, key, limit=30):
    sources = [
        s for s in load_sources(udir)
        if s.get("enabled", True) and (s.get("searchUrl") or "").strip()
    ][:60]
    results = []
    lock = threading.Lock()

    def one(src):
        try:
            items = source_engine.search_source(src, key)
        except Exception as e:
            print("[search] %s 失败：%s" % (src.get("bookSourceName"), e))
            return
        with lock:
            for it in items[:10]:
                it["sourceName"] = src.get("bookSourceName") or ""
                it["sourceUrl"] = src.get("bookSourceUrl") or ""
                results.append(it)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(one, sources))
    # 按书名+作者去重
    seen = set()
    out = []
    for r in results:
        k = (r.get("name") or "", r.get("author") or "")
        if not k[0] or k in seen:
            continue
        seen.add(k)
        out.append(r)
    return out[:limit]

def chapters_dir(udir):
    d = os.path.join(udir, "chapters")
    os.makedirs(d, exist_ok=True)
    return d


def chapter_key(path):
    import hashlib
    return hashlib.sha1(path.encode("utf-8")).hexdigest()[:16]


def chapter_file(udir, path, index):
    return os.path.join(chapters_dir(udir), chapter_key(path), "%06d.json" % index)


def save_chapter(udir, payload):
    path = str(payload.get("path") or "")
    index = int(payload.get("index") or 0)
    if not path:
        raise ValueError("missing path")
    data = {
        "path": path,
        "index": index,
        "title": payload.get("title") or "",
        "text": payload.get("text") or "",
        "images": payload.get("images") or [],
        "updatedAt": int(time.time() * 1000),
    }
    f = chapter_file(udir, path, index)
    os.makedirs(os.path.dirname(f), exist_ok=True)
    tmp = f + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, f)
    return data


def load_chapter(udir, path, index):
    f = chapter_file(udir, path, index)
    try:
        with open(f, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def bookmeta_file(udir, path):
    d = os.path.join(udir, "bookmeta")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, chapter_key(path) + ".json")


def save_book_meta(udir, path, chapters, source_url=""):
    try:
        with open(bookmeta_file(udir, path), "w", encoding="utf-8") as f:
            json.dump(
                {"path": path, "sourceUrl": source_url, "chapters": chapters},
                f,
                ensure_ascii=False,
            )
    except Exception:
        pass


def load_book_meta(udir, path):
    try:
        with open(bookmeta_file(udir, path), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def add_book(udir, payload):
    """把一本书加到服务器书架（网页端「加入书架」）。"""
    path = str(payload.get("path") or "").strip()
    if not path:
        raise ValueError("缺少书籍地址")
    now = int(time.time() * 1000)
    chapters = source_engine.normalize_chapters(payload.get("chapters") or [])
    st = load_state(udir)
    books = st.get("books") or []
    for b in books:
        if b.get("path") == path:
            b["title"] = payload.get("title") or b.get("title") or path
            if payload.get("author"):
                b["author"] = payload["author"]
            if chapters:
                b["total"] = len(chapters)
            if payload.get("coverUrl"):
                b["coverUrl"] = payload["coverUrl"]
            b["lastReadAt"] = now
            break
    else:
        books.append({
            "path": path,
            "id": chapter_key(path),
            "title": payload.get("title") or path,
            "author": payload.get("author") or "",
            "chapterIndex": 0,
            "charOffset": 0,
            "lastReadAt": now,
            "finished": False,
            "group": payload.get("group") or "",
            "total": len(chapters) if chapters else (payload.get("total") or 0),
            "format": "online",
            "coverUrl": payload.get("coverUrl") or "",
        })
    st["books"] = books
    st["updatedAt"] = now
    save_state(udir, st)
    if chapters:
        save_book_meta(udir, path, chapters, payload.get("sourceUrl") or "")
    return len(books)

def chapter_index(udir):
    """返回 {bookPath: [章号]}，只扫文件名，快。"""
    root = chapters_dir(udir)
    out = {}
    try:
        dirs = os.listdir(root)
    except FileNotFoundError:
        return out
    # 目录名是 sha1(path)[:16]，需要反查 path：从 state 里拿
    st = load_state(udir)
    key_to_path = {}
    for b in st.get("books") or []:
        p = b.get("path")
        if p:
            key_to_path[chapter_key(p)] = p
    for name in dirs:
        folder = os.path.join(root, name)
        if not os.path.isdir(folder):
            continue
        path = key_to_path.get(name)
        if not path:
            continue
        idxs = []
        for f in os.listdir(folder):
            m = re.match(r"^(\d+)\.json$", f)
            if m:
                idxs.append(int(m.group(1)))
        if idxs:
            out[path] = sorted(idxs)
    return out

def list_chapters(udir, path):
    d = os.path.join(chapters_dir(udir), chapter_key(path))
    out = []
    try:
        names = os.listdir(d)
    except FileNotFoundError:
        return out
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(d, name), "r", encoding="utf-8") as fh:
                data = json.load(fh)
            out.append({
                "index": int(data.get("index") or 0),
                "title": data.get("title") or "",
                "hasText": bool((data.get("text") or "").strip()),
                "images": len(data.get("images") or []),
            })
        except Exception:
            continue
    out.sort(key=lambda x: x["index"])
    return out


def download_image(url, referer, dest):
    data, _ctype = server_extras.fetch_remote_bytes(url, referer)
    if not data:
        raise ValueError("empty image")
    with open(dest, "wb") as f:
        f.write(data)
    return len(data)

def list_backups(udir):
    bdir = os.path.join(udir, "backups")
    out = []
    try:
        names = os.listdir(bdir)
    except FileNotFoundError:
        return out
    for name in names:
        if not name.lower().endswith(".zip"):
            continue
        p = os.path.join(bdir, name)
        try:
            st = os.stat(p)
            out.append({"name": name, "size": st.st_size, "mtime": int(st.st_mtime)})
        except OSError:
            continue
    out.sort(key=lambda b: b["mtime"], reverse=True)
    return out


def prune_backups(udir):
    bdir = os.path.join(udir, "backups")
    for b in list_backups(udir)[BACKUP_KEEP:]:
        try:
            os.remove(os.path.join(bdir, b["name"]))
        except OSError:
            pass


def safe_name(name):
    name = urllib.parse.unquote(name)
    name = os.path.basename(name)
    return re.sub(r"[^0-9A-Za-z._\-\u4e00-\u9fff]", "_", name)


class Handler(BaseHTTPRequestHandler):
    # 跟着 SYNC_VERSION 走，别再手写一遍（1.4 时就是漏了这里，健康检查报 1.3）
    server_version = "YingYueSync/%s" % SYNC_VERSION
    protocol_version = "HTTP/1.1"

    # ---------- 基础 ----------
    def log_message(self, fmt, *args):
        print("[%s] %s" % (time.strftime("%H:%M:%S"), fmt % args))

    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, Depth, X-Token")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS, PROPFIND, MKCOL")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        try:
            server_extras.record_request(
                urllib.parse.urlparse(self.path).path,
                code,
                (time.time() - getattr(self, "_t0", time.time())) * 1000,
            )
        except Exception:
            pass
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, obj, code=200, extra=None):
        self._send(code, obj, extra=extra)

    def _token(self):
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return auth[7:].strip()
        if auth.startswith("Basic "):
            try:
                raw = base64.b64decode(auth[6:]).decode("utf-8", "replace")
                _, _, pw = raw.partition(":")
                return pw.strip()
            except Exception:
                return ""
        if self.headers.get("X-Token"):
            return self.headers["X-Token"].strip()
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        return q.get("token", [""])[0].strip()

    def _sid(self):
        raw = self.headers.get("Cookie") or ""
        try:
            c = http.cookies.SimpleCookie(raw)
            m = c.get("yy_sid")
            return m.value if m else ""
        except Exception:
            return ""

    def _role(self):
        sid = self._sid()
        if not sid:
            return "admin"  # 令牌（App）默认管理员
        s = UI_SESSIONS.get(sid)
        if not s or s.get("exp", 0) < time.time():
            return ""
        return s.get("role") or "admin"

    def _require_editor(self):
        if self._role() == "guest":
            self._json({"error": "访客只能浏览，不能修改"}, 403)
            return False
        return True

    def _session_user(self):
        sid = self._sid()
        if not sid:
            return None
        s = UI_SESSIONS.get(sid)
        if not s or s.get("exp", 0) < time.time():
            UI_SESSIONS.pop(sid, None)
            return None
        return s.get("user")

    def _user(self):
        """命中的用户名：优先面板会话 cookie，其次 App 的令牌。"""
        u = self._session_user()
        if u:
            return u
        tok = self._token()
        if not TOKENS:
            return "default"
        return TOKENS.get(tok)

    def _require_user(self):
        u = self._user()
        if u is None:
            self._json({"error": "unauthorized"}, 401)
            return None
        return u

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n > 0 else b""

    # ---------- 路由 ----------
    def do_OPTIONS(self):
        self._send(204, b"")

    def do_GET(self):
        self._t0 = time.time()
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._static("index.html", "text/html; charset=utf-8")
        if path == "/style.css":
            return self._static("style.css", "text/css; charset=utf-8")
        if path == "/icon.png":
            return self._static("icon.png", "image/png")
        if path in ("/favicon.ico", "/apple-touch-icon.png"):
            return self._static("icon.png", "image/png")
        if path == "/app.js":
            return self._static("app.js", "application/javascript; charset=utf-8")
        if path == "/api/ui/account":
            user0 = self._user()
            if not user0:
                return self._json({"error": "unauthorized"}, 401)
            try:
                body = json.loads(self._body().decode("utf-8-sig") or "{}")
            except Exception:
                return self._json({"error": "bad json"}, 400)
            nu = (body.get("username") or "").strip()
            np = (body.get("password") or "").strip()
            if len(nu) < 2 or len(np) < 4:
                return self._json({"error": "账号至少 2 位、密码至少 4 位"}, 400)
            save_ui_auth(nu, np)
            return self._json({"ok": True, "username": nu})
        if path == "/api/ui/token":
            u = self._user()
            if not u:
                return self._json({"error": "unauthorized"}, 401)
            return self._json({"token": token_of_user(u), "user": u})
        if path == "/api/ui/me":
            u = self._user()
            if not u:
                return self._json({"error": "unauthorized"}, 401)
            return self._json({"user": u, "role": self._role()})
        if path == "/metrics":
            if self._role() == "guest":
                return self._send(403, b"forbidden", "text/plain; charset=utf-8")
            return self._send(
                200,
                server_extras.metrics_text(),
                "text/plain; version=0.0.4; charset=utf-8",
            )
        if path == "/api/settings/smtp":
            if self._role() == "guest":
                return self._json({"error": "forbidden"}, 403)
            conf = server_extras.smtp_settings()
            conf["pass"] = "***" if conf.get("pass") else ""
            return self._json(conf)
        if path == "/api/metrics":
            if self._role() == "guest":
                return self._json({"error": "forbidden"}, 403)
            return self._json(server_extras.metrics_snapshot())
        if path == "/api/health":
            return self._json({"ok": True, "uptime": int(time.time() - STARTED_AT), "version": SYNC_VERSION})
        if path == "/api/config":
            return self._json({
                "name": "嘤阅同步",
                "version": SYNC_VERSION,
                "publicUrl": PUBLIC_URL or None,
                "users": len(set(TOKENS.values())),
                "features": ["state", "backups", "webdav", "multi-user"],
            })
        if path == "/users/auth":
            u = server_extras.kosync_auth(self.headers, TOKENS, UI_USER)
            if not u:
                return self._json({"error": "unauthorized"}, 401)
            return self._json({"authorized": "OK"})
        if path.startswith("/notes/") and path not in ("/notes",):
            if not self._require_editor():
                return
            nid = urllib.parse.unquote(path[len("/notes/"):])
            ok = server_extras.delete_note(udir, nid)
            return self._json({"ok": ok})
        if path.startswith("/syncs/progress/"):
            doc = urllib.parse.unquote(path[len("/syncs/progress/"):])
            if not server_extras.kosync_auth(self.headers, TOKENS, UI_USER):
                return self._json({"error": "unauthorized"}, 401)
            data = server_extras.kosync_get(user_dir(next(iter(TOKENS.values()))), doc)
            if not data:
                return self._json({"error": "not found"}, 404)
            return self._json(data)
        if path.startswith("/api/chapter-image/"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            parts = path[len("/api/chapter-image/"):].split("/")
            if len(parts) == 3 and server_extras.check_image_sig(
                "%s/%s/%s" % (parts[0], parts[1], parts[2]),
                (q.get("exp") or ["0"])[0],
                (q.get("sig") or [""])[0],
            ):
                key, idx, n = parts[0], int(parts[1]), int(parts[2])
                candidates = []
                try:
                    for uname in os.listdir(USERS_DIR):
                        candidates.append(
                            os.path.join(USERS_DIR, uname, "chapters", safe_user(key), "%06d" % idx)
                        )
                except OSError:
                    candidates = []
                candidates.append(os.path.join(chapters_dir(user_dir(next(iter(TOKENS.values())))), safe_user(key), "%06d" % idx))
                for folder in candidates:
                    try:
                        for name in os.listdir(folder):
                            if name.startswith("%04d." % n):
                                with open(os.path.join(folder, name), "rb") as f:
                                    data = f.read()
                                ctype = "image/jpeg"
                                if name.endswith(".png"):
                                    ctype = "image/png"
                                elif name.endswith(".webp"):
                                    ctype = "image/webp"
                                return self._send(
                                    200, data, ctype,
                                    {"Cache-Control": "public, max-age=31536000, immutable"},
                                )
                    except FileNotFoundError:
                        continue
                return self._send(404, b"")
        if path == "/api/img":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            u = (q.get("u") or [""])[0]
            ref = (q.get("r") or [""])[0]
            if u.startswith("http") and server_extras.check_image_sig(
                u, (q.get("exp") or ["0"])[0], (q.get("sig") or [""])[0]
            ):
                try:
                    data, ctype = server_extras.fetch_remote_bytes(u, ref)
                    return self._send(
                        200, data, ctype, {"Cache-Control": "public, max-age=86400"}
                    )
                except Exception:
                    return self._send(502, b"")

        user = self._require_user()
        if user is None:
            return
        udir = user_dir(user)
        if path == "/opds2":
            base = PUBLIC_URL or ("http://" + (self.headers.get("Host") or "localhost:8090"))
            return self._json(server_extras.opds2_json(udir, base))
        if path == "/api/whoami":
            return self._json({"user": user, "publicUrl": PUBLIC_URL or None})
        if path == "/notes":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            pth = (q.get("path") or [""])[0]
            items = server_extras.load_notes(udir)
            if pth:
                items = [x for x in items if x.get("path") == pth]
            return self._json({"items": items})
        if path == "/api/history":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            kind = (q.get("type") or ["read"])[0]
            limit = min(200, int((q.get("limit") or ["50"])[0] or 50))
            data = server_extras.load_history(udir)
            items = data.get("read" if kind == "read" else "download", [])
            if kind == "read" and not items:
                # 历史从新版本才开始记：没有记录时用当前进度兜底，面板不至于是空的
                st1 = load_state(udir)
                items = [
                    {
                        "ts": int((b.get("lastReadAt") or 0) // 1000),
                        "path": b.get("path"),
                        "title": b.get("title") or "",
                        "chapterIndex": int(b.get("chapterIndex") or 0),
                        "total": int(b.get("total") or 0),
                    }
                    for b in sorted(
                        st1.get("books") or [],
                        key=lambda x: int(x.get("lastReadAt") or 0),
                        reverse=True,
                    )[:limit]
                    if b.get("lastReadAt")
                ]
            return self._json({"items": items[:limit], "type": kind})
        if path == "/api/state":
            with LOCK:
                return self._json(load_state(udir))
        if path == "/api/summary":
            with LOCK:
                st = load_state(udir)
            return self._json({
                "user": user,
                "updatedAt": st.get("updatedAt", 0),
                "books": len(st.get("books", [])),
                "bookmarks": len(st.get("bookmarks", [])),
                "bookmarkItems": (st.get("bookmarks") or [])[:300],
                "devices": st.get("devices", {}),
                "recent": sorted(
                    st.get("books") or [],
                    key=lambda b: int(b.get("lastReadAt") or 0),
                    reverse=True,
                )[:30],
                "backups": list_backups(udir),
                "stats": st.get("stats", {}),
            })
        if path == "/api/search":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            key = (q.get("key") or [""])[0].strip()
            if not key:
                return self._json({"items": [], "error": "缺少关键字"}, 400)
            items = search_online(udir, key)
            return self._json({"items": items, "count": len(items)})
        if path == "/api/book":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            src_url = (q.get("source") or [""])[0]
            book_url = (q.get("url") or [""])[0]
            src = find_source(udir, src_url)
            if src is None:
                return self._json({"error": "找不到这个书源（先让 App 同步书源）"}, 404)
            try:
                data = source_engine.fetch_toc(src, book_url)
            except Exception as e:
                return self._json({"error": "取目录失败：%s" % e}, 502)
            data["chapters"] = source_engine.normalize_chapters(data.get("chapters") or [])
            return self._json(data)
        if path == "/api/read":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            src_url = (q.get("source") or [""])[0]
            url = (q.get("url") or [""])[0]
            src = find_source(udir, src_url)
            if src is None:
                return self._json({"error": "找不到这个书源"}, 404)
            try:
                data = source_engine.fetch_content(src, url)
            except Exception as e:
                return self._json({"error": "取正文失败：%s" % e}, 502)
            data["images"] = []
            for u in data.get("images") or []:
                exp, sig = server_extras.make_image_sig(u)
                data["images"].append(
                    "/api/img?u=%s&r=%s&exp=%d&sig=%s"
                    % (
                        urllib.parse.quote(u, safe=""),
                        urllib.parse.quote(url, safe=""),
                        exp,
                        sig,
                    )
                )
            return self._json(data)
        if path == "/api/img":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            u = (q.get("u") or [""])[0]
            ref = (q.get("r") or [""])[0]
            if not u.startswith("http"):
                return self._send(400, b"")
            try:
                data, ctype = server_extras.fetch_remote_bytes(u, ref)
                return self._send(
                    200,
                    data,
                    ctype,
                    {"Cache-Control": "public, max-age=86400"},
                )
            except Exception:
                return self._send(502, b"")
        if path == "/opds":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            page = max(1, int((q.get("page") or ["1"])[0] or 1))
            base = PUBLIC_URL or ("http://" + (self.headers.get("Host") or "localhost:8090"))
            body = server_extras.opds_feed(udir, base, page=page)
            return self._send(200, body, "application/atom+xml;profile=opds-catalog; charset=utf-8")
        if path.startswith("/opds/cover/"):
            key = path[len("/opds/cover/"):]
            st0 = load_state(udir)
            target = None
            cover_url = ""
            for b in st0.get("books") or []:
                if chapter_key(b.get("path") or "") == key:
                    target = b.get("path")
                    cover_url = b.get("coverUrl") or ""
                    break
            if not target:
                return self._send(404, b"")
            data = server_extras.get_cover_bytes(udir, target, cover_url)
            if not data:
                return self._send(404, b"")
            return self._send(
                200, data, "image/jpeg",
                {"Cache-Control": "public, max-age=86400"},
            )
        if path == "/opds/chapter.cbz":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            pth = (q.get("path") or [""])[0]
            idx_s = (q.get("index") or ["0"])[0]
            if not pth:
                return self._json({"error": "missing path"}, 400)
            st0 = load_state(udir)
            meta = next((b for b in st0.get("books") or [] if b.get("path") == pth), {})
            try:
                data = server_extras.build_cbz_chapter(
                    udir, pth, int(idx_s or 0), meta.get("title") or "", meta.get("author") or ""
                )
            except Exception as e:
                return self._json({"error": str(e)}, 404)
            return self._send(
                200, data, "application/vnd.comicbook+zip",
                {"Content-Disposition": 'attachment; filename="chapter.cbz"'},
            )
        if path.startswith("/opds/book/"):
            rest = path[len("/opds/book/"):]
            m_cb = re.match(r"^([a-f0-9]+)/(\d+)\.cbz$", rest)
            if m_cb:
                key, idx_s = m_cb.group(1), int(m_cb.group(2))
                st0 = load_state(udir)
                target = next(
                    (b.get("path") for b in st0.get("books") or []
                     if chapter_key(b.get("path") or "") == key),
                    None,
                )
                if not target:
                    return self._json({"error": "not found"}, 404)
                meta = next((b for b in st0.get("books") or [] if b.get("path") == target), {})
                try:
                    data = server_extras.build_cbz_chapter(
                        udir, target, idx_s, meta.get("title") or "", meta.get("author") or ""
                    )
                except ValueError as e:
                    return self._json({"error": str(e)}, 404)
                return self._send(
                    200, data, "application/vnd.comicbook+zip",
                    {"Content-Disposition": 'attachment; filename="chapter.cbz"'},
                )
            m_ch = re.match(r"^([a-f0-9]+)/chapters$", rest)
            if m_ch:
                key = m_ch.group(1)
                st0 = load_state(udir)
                target = next(
                    (b.get("path") for b in st0.get("books") or []
                     if chapter_key(b.get("path") or "") == key),
                    None,
                )
                if not target:
                    return self._json({"error": "not found"}, 404)
                base = PUBLIC_URL or ("http://" + (self.headers.get("Host") or "localhost:8090"))
                body = server_extras.chapter_feed(udir, target, base)
                return self._send(
                    200, body,
                    "application/atom+xml;profile=opds-catalog; charset=utf-8",
                )
        if path == "/opds/chapter.txt":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            pth = (q.get("path") or [""])[0]
            idx_s = (q.get("index") or ["0"])[0]
            try:
                text = server_extras.chapter_text(udir, pth, int(idx_s or 0))
            except Exception as e:
                return self._json({"error": str(e)}, 404)
            return self._send(
                200, text.encode("utf-8"), "text/plain; charset=utf-8",
                {"Content-Disposition": 'attachment; filename="chapter.txt"'},
            )
        if path.startswith("/opds/book/"):
            name = path[len("/opds/book/"):]
            if not (name.endswith(".txt") or name.endswith(".epub") or name.endswith(".cbz")):
                return self._json({"error": "not found"}, 404)
            ep = name.endswith(".epub")
            cbz = name.endswith(".cbz")
            key = name[:-5] if ep else name[:-4]
            st0 = load_state(udir)
            target = None
            for b in st0.get("books") or []:
                if chapter_key(b.get("path") or "") == key:
                    target = b.get("path")
                    break
            if not target:
                return self._json({"error": "not found"}, 404)
            if cbz:
                meta = next(
                    (b for b in st0.get("books") or [] if b.get("path") == target), {}
                )
                try:
                    data = server_extras.build_cbz(
                        udir, target, meta.get("title") or "", meta.get("author") or ""
                    )
                except ValueError as e:
                    return self._json({"error": str(e)}, 404)
                server_extras.record_event(
                    udir,
                    "download",
                    {"ts": int(time.time()), "path": target,
                     "title": meta.get("title") or "", "kind": "cbz"},
                )
                return self._send(
                    200,
                    data,
                    "application/vnd.comicbook+zip",
                    {"Content-Disposition": 'attachment; filename="book.cbz"'},
                )
            if ep:
                try:
                    data = server_extras.build_epub(
                        udir,
                        target,
                        next((b.get("title") or "" for b in st0.get("books") or [] if b.get("path") == target), ""),
                        next((b.get("author") or "" for b in st0.get("books") or [] if b.get("path") == target), ""),
                    )
                except ValueError as e:
                    return self._json({"error": str(e)}, 404)
                server_extras.record_event(
                    udir,
                    "download",
                    {"ts": int(time.time()), "path": target,
                     "title": next((b.get("title") or "" for b in st0.get("books") or [] if b.get("path") == target), ""),
                     "kind": "epub"},
                )
                return self._send(
                    200, data, "application/epub+zip",
                    {"Content-Disposition": 'attachment; filename="book.epub"'},
                )
            try:
                text = server_extras.build_book_text(udir, target)
            except ValueError as e:
                return self._json({"error": str(e)}, 413)
            if not text:
                return self._json({"error": "这本书还没有缓存正文"}, 404)
            server_extras.record_event(
                udir,
                "download",
                {
                    "ts": int(time.time()),
                    "path": target,
                    "title": next(
                        (b.get("title") or "" for b in st0.get("books") or [] if b.get("path") == target),
                        "",
                    ),
                    "kind": "txt",
                },
            )
            return self._send(
                200,
                text.encode("utf-8"),
                "text/plain; charset=utf-8",
                {"Content-Disposition": 'attachment; filename="book.txt"'},
            )
        if path == "/api/books/meta":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            p = (q.get("path") or [""])[0]
            meta = load_book_meta(udir, p)
            if not meta:
                return self._json({"chapters": []})
            return self._json(meta)
        if path == "/api/chapters/index":
            return self._json({"items": chapter_index(udir)})
        if path == "/api/chapters/list":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            p = (q.get("path") or [""])[0]
            return self._json({"items": list_chapters(udir, p)})
        if path == "/api/books":
            try:
                payload = json.loads(self._body().decode("utf-8-sig") or "{}")
                total = add_book(udir, payload)
                return self._json({"ok": True, "books": total})
            except Exception as e:
                return self._json({"error": str(e)}, 400)
        if path == "/api/chapters":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            p = (q.get("path") or [""])[0]
            idx = int((q.get("index") or ["0"])[0])
            data = load_chapter(udir, p, idx)
            if data is None:
                return self._json({"error": "not found"}, 404)
            key = chapter_key(p)
            base = PUBLIC_URL or ""
            def signed_chapter_image(n):
                resource = "%s/%d/%d" % (key, idx, n)
                exp, sig = server_extras.make_image_sig(resource)
                return "%s/api/chapter-image/%s/%d/%d?exp=%d&sig=%s" % (
                    base, key, idx, n, exp, sig
                )

            data["images"] = [
                (u if str(u).startswith("http") else signed_chapter_image(n))
                for n, u in enumerate(data.get("images") or [])
            ]
            return self._json(data)
        if path.startswith("/api/chapter-image/"):
            parts = path[len("/api/chapter-image/"):].split("/")
            if len(parts) != 3:
                return self._json({"error": "bad path"}, 400)
            key, idx, n = parts[0], int(parts[1]), int(parts[2])
            d = os.path.join(chapters_dir(udir), safe_user(key))
            folder = os.path.join(d, "%06d" % idx)
            try:
                for name in os.listdir(folder):
                    if name.startswith("%04d." % n):
                        with open(os.path.join(folder, name), "rb") as f:
                            data = f.read()
                        ctype = "image/jpeg"
                        if name.endswith(".png"):
                            ctype = "image/png"
                        elif name.endswith(".webp"):
                            ctype = "image/webp"
                        return self._send(
                            200,
                            data,
                            ctype,
                            {
                                "Cache-Control": "public, max-age=31536000, immutable",
                                "ETag": '"%s-%s"' % (key, name),
                            },
                        )
            except FileNotFoundError:
                pass
            return self._send(404, b"")
        if path == "/api/sources":
            f = os.path.join(udir, "sources.json")
            data = []
            if os.path.isfile(f):
                try:
                    with open(f, "r", encoding="utf-8") as fh:
                        data = json.load(fh)
                except Exception:
                    data = []
            extra = {}
            if isinstance(data, dict):
                extra = {k: v for k, v in data.items() if k != "items"}
                data = data.get("items") or []
            if not isinstance(data, list):
                data = []
            # 把 NAS 体检结论合并进每条书源：healthFailCount / healthCheckedAt /
            # healthError，以及「连续失败 2 次」时打上的 removedAt（App 据此移除，
            # 移除动作仍走 App 的撤销池，服务端不物理删条目）
            health = source_health.load(udir)
            out = {
                "items": source_health.merge_into_sources(data, health),
                "healthUpdatedAt": int(health.get("updatedAt") or 0),
            }
            out.update(extra)
            return self._json(out)
        if path == "/api/sources/daily":
            # 最近一次「拉新 + 体检」的结果，给 App 和网页面板看
            rep = source_daily.load_report(udir)
            health = source_health.load(udir)
            return self._json({
                "lastDay": rep.get("lastDay"),
                "lastRunAt": rep.get("lastRunAt") or 0,
                "report": rep.get("report") or {},
                "history": rep.get("history") or [],
                "running": SOURCE_DAILY_RUNNING.is_set(),
                "healthUpdatedAt": int(health.get("updatedAt") or 0),
                "round": int(health.get("round") or 0),
            })
        if path == "/api/settings":
            f = os.path.join(udir, "settings.json")
            if not os.path.isfile(f):
                return self._json({})
            with open(f, "r", encoding="utf-8") as fh:
                try:
                    return self._json(json.load(fh))
                except Exception:
                    return self._json({})
        if path == "/api/backups":
            return self._json({"items": list_backups(udir)})
        m = re.match(r"^/api/backups/(.+)$", path)
        if m:
            name = safe_name(m.group(1))
            p = os.path.join(udir, "backups", name)
            if not os.path.isfile(p):
                return self._json({"error": "not found"}, 404)
            with open(p, "rb") as f:
                data = f.read()
            return self._send(200, data, "application/zip", {"Content-Disposition": 'attachment; filename="%s"' % name})
        if path.startswith("/dav"):
            return self._dav_get(udir, path)
        return self._json({"error": "not found"}, 404)

    def do_POST(self):
        self._t0 = time.time()
        path = urllib.parse.urlparse(self.path).path
        try:
            if int(self.headers.get("Content-Length") or 0) > MAX_POST_BYTES:
                return self._json({"error": "请求体太大"}, 413)
        except ValueError:
            return self._json({"error": "bad content-length"}, 400)
        if path == "/api/ui/login":
            try:
                body = json.loads(self._body().decode("utf-8-sig") or "{}")
            except Exception:
                return self._json({"error": "bad json"}, 400)
            ip = self.client_address[0]
            now = time.time()
            rec = LOGIN_FAILS.get(ip)
            if rec and rec[0] >= 5 and now - rec[1] < 600:
                return self._json({"error": "尝试太频繁，请 10 分钟后再试"}, 429)
            code = str(body.get("code") or "").strip()
            if code:
                if not ACCESS_CODE or code != ACCESS_CODE:
                    return self._json({"error": "访问码不对"}, 401)
                sid = base64.urlsafe_b64encode(os.urandom(24)).decode().rstrip("=")
                exp = time.time() + UI_SESSION_DAYS * 86400
                first = "me" if "me" in TOKENS.values() else next(iter(TOKENS.values()))
                UI_SESSIONS[sid] = {"user": first, "role": "guest", "exp": exp}
                save_sessions()
                cookie = (
                    "yy_sid=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax"
                    % (sid, UI_SESSION_DAYS * 86400)
                )
                return self._json({"ok": True, "user": first, "role": "guest"}, extra={"Set-Cookie": cookie})
            name = check_login(body.get("username"), body.get("password"))
            if not name:
                if rec and now - rec[1] < 600:
                    rec[0] += 1
                else:
                    LOGIN_FAILS[ip] = [1, now]
                return self._json({"error": "账号或密码不对"}, 401)
            LOGIN_FAILS.pop(ip, None)
            sid = base64.urlsafe_b64encode(os.urandom(24)).decode().rstrip("=")
            exp = time.time() + UI_SESSION_DAYS * 86400
            UI_SESSIONS[sid] = {"user": name, "role": "admin", "exp": exp}
            save_sessions()
            cookie = (
                "yy_sid=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax"
                % (sid, UI_SESSION_DAYS * 86400)
            )
            return self._json({"ok": True, "user": name, "role": "admin"}, extra={"Set-Cookie": cookie})
        if path == "/api/ui/logout":
            sid = self._sid()
            if sid:
                UI_SESSIONS.pop(sid, None)
                save_sessions()
            return self._json({"ok": True}, extra={"Set-Cookie": "yy_sid=; Path=/; Max-Age=0"})
        if path == "/api/ui/token":
            user0 = self._user()
            if not user0:
                return self._json({"error": "unauthorized"}, 401)
            try:
                body = json.loads(self._body().decode("utf-8-sig") or "{}")
            except Exception:
                return self._json({"error": "bad json"}, 400)
            new = (body.get("token") or "").strip()
            if not new:
                new = "yy-" + base64.urlsafe_b64encode(os.urandom(9)).decode().rstrip("=").lower()
            if not re.match(r"^[A-Za-z0-9_\-]{6,64}$", new):
                return self._json({"error": "令牌只能用字母数字-_，6~64 位"}, 400)
            for tok in [t for t, u in list(TOKENS.items()) if u == user0]:
                TOKENS.pop(tok, None)
            TOKENS[new] = user0
            save_token_overrides()
            return self._json({"ok": True, "token": new, "user": user0})
        if path == "/api/ui/account":
            user0 = self._user()
            if not user0:
                return self._json({"error": "unauthorized"}, 401)
            try:
                body = json.loads(self._body().decode("utf-8-sig") or "{}")
            except Exception:
                return self._json({"error": "bad json"}, 400)
            nu = (body.get("username") or "").strip()
            np = (body.get("password") or "").strip()
            if len(nu) < 2 or len(np) < 4:
                return self._json({"error": "账号至少 2 位、密码至少 4 位"}, 400)
            save_ui_auth(nu, np)
            return self._json({"ok": True, "username": nu})
        if path == "/api/ui/me":
            u = self._user()
            if not u:
                return self._json({"error": "unauthorized"}, 401)
            return self._json({"user": u})
        user = self._require_user()
        if user is None:
            return
        udir = user_dir(user)
        tok = self._token() or self._sid()
        now_r = time.time()
        rec_r = RATE_LIMIT.get(tok)
        if rec_r and now_r - rec_r[1] < 60:
            if rec_r[0] >= RATE_PER_MIN:
                return self._json({"error": "请求太频繁"}, 429)
            rec_r[0] += 1
        else:
            RATE_LIMIT[tok] = [1, now_r]
        if path in ("/api/state", "/api/chapters", "/api/sources", "/api/settings", "/api/books", "/api/ui/account", "/api/ui/token", "/api/sources/daily/run"):
            if not self._require_editor():
                return
        if path == "/api/state":
            try:
                incoming = json.loads(self._body().decode("utf-8-sig"))
            except Exception:
                return self._json({"error": "bad json"}, 400)
            with LOCK:
                before = load_state(udir)
                merged = merge_state(json.loads(json.dumps(before)), incoming)
                save_state(udir, merged)
                server_extras.record_read_if_newer(udir, before, merged)
            return self._json({
                "ok": True,
                "user": user,
                "updatedAt": merged.get("updatedAt"),
                "books": len(merged.get("books", [])),
                "bookmarks": len(merged.get("bookmarks", [])),
            })
        if path == "/api/settings/smtp/test":
            if not self._require_editor():
                return
            try:
                body = json.loads(self._body().decode("utf-8-sig") or "{}")
                server_extras.send_test_email(str(body.get("to") or ""))
                return self._json({"ok": True})
            except Exception as e:
                return self._json({"error": str(e)}, 400)
        if path == "/api/settings/smtp":
            if not self._require_editor():
                return
            try:
                body = json.loads(self._body().decode("utf-8-sig") or "{}")
                return self._json({"ok": True, "smtp": server_extras.save_smtp_settings(body)})
            except Exception as e:
                return self._json({"error": str(e)}, 400)
        if path == "/api/push/kindle":
            if not self._require_editor():
                return
            try:
                body = json.loads(self._body().decode("utf-8-sig") or "{}")
                target = str(body.get("path") or "")
                to = str(body.get("to") or os.environ.get("KINDLE_TO", ""))
                st0 = load_state(udir)
                meta = next((b for b in st0.get("books") or [] if b.get("path") == target), {})
                data = server_extras.build_epub(
                    udir, target, meta.get("title") or "", meta.get("author") or ""
                )
                server_extras.send_to_kindle(data, "yingyue.epub", to)
                server_extras.record_event(
                    udir, "download",
                    {"ts": int(time.time()), "path": target,
                     "title": meta.get("title") or "", "kind": "kindle"},
                )
                return self._json({"ok": True})
            except Exception as e:
                return self._json({"error": str(e)}, 400)
        if path == "/notes":
            if not self._require_editor():
                return
            try:
                body = json.loads(self._body().decode("utf-8-sig") or "{}")
                item = server_extras.add_note(udir, body)
                return self._json({"ok": True, "item": item})
            except Exception as e:
                return self._json({"error": str(e)}, 400)
        if path == "/api/books":
            try:
                payload = json.loads(self._body().decode("utf-8-sig") or "{}")
                total = add_book(udir, payload)
                return self._json({"ok": True, "books": total})
            except Exception as e:
                return self._json({"error": str(e)}, 400)
        if path == "/api/chapters":
            try:
                payload = json.loads(self._body().decode("utf-8-sig"))
            except Exception:
                return self._json({"error": "bad json"}, 400)
            try:
                path_key = str(payload.get("path") or "")
                idx = int(payload.get("index") or 0)
                images = payload.get("images") or []
                saved = []
                # 手机直接上传图片字节（已缓存漫画）：imagesBase64=[{name,data}]
                raw_b64 = payload.get("imagesBase64") or []
                if raw_b64:
                    folder0 = os.path.join(
                        chapters_dir(udir), chapter_key(path_key), "%06d" % idx
                    )
                    os.makedirs(folder0, exist_ok=True)
                    for n, item in enumerate(raw_b64):
                        try:
                            if isinstance(item, dict):
                                data_b64 = item.get("data") or ""
                                name = item.get("name") or "img.jpg"
                            else:
                                data_b64, name = str(item), "img.jpg"
                            ext = os.path.splitext(name)[1].lower() or ".jpg"
                            if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
                                ext = ".jpg"
                            blob = base64.b64decode(data_b64)
                            if not blob:
                                continue
                            with open(os.path.join(folder0, "%04d%s" % (n, ext)), "wb") as fh:
                                fh.write(blob)
                            saved.append(n)
                        except Exception as e3:
                            print("[chapter] base64 图片保存失败: %s" % e3)
                    payload["images"] = ["local:%d" % n for n in saved]
                if images:
                    folder = os.path.join(
                        chapters_dir(udir), chapter_key(path_key), "%06d" % idx
                    )
                    os.makedirs(folder, exist_ok=True)
                    for n, url in enumerate(images):
                        if not isinstance(url, str) or not url.startswith("http"):
                            continue
                        ext = ".jpg"
                        low = url.lower().split("?")[0]
                        for cand in (".png", ".webp", ".jpeg", ".gif"):
                            if low.endswith(cand):
                                ext = ".jpg" if cand == ".jpeg" else cand
                                break
                        dest = os.path.join(folder, "%04d%s" % (n, ext))
                        if os.path.isfile(dest) and os.path.getsize(dest) > 0:
                            saved.append(n)
                            continue
                        try:
                            download_image(url, payload.get("referer") or "", dest)
                            saved.append(n)
                        except Exception as e2:
                            print("[chapter] 图片下载失败 %s: %s" % (url, e2))
                    payload["images"] = [
                        "" for _ in range(len(images))
                    ]
                    for n in saved:
                        payload["images"][n] = "local:%d" % n
                data = save_chapter(udir, payload)
                return self._json({"ok": True, "index": data["index"], "images": len(saved)})
            except Exception as e:
                return self._json({"error": str(e)}, 400)
        if path == "/api/sources":
            try:
                data = json.loads(self._body().decode("utf-8-sig"))
            except Exception:
                return self._json({"error": "bad json"}, 400)
            if isinstance(data, dict) and isinstance(data.get("items"), list):
                data = data["items"]
            if not isinstance(data, list):
                return self._json({"error": "items 必须是数组"}, 400)
            # 客户端上传的 health 字段一律丢弃，以服务端体检结果为准。
            # App 的 BookSource.toJson 在 failCount 为 0 时根本不输出这几个键，
            # 传输层分不清「没传」和「传了 0」，不丢的话 NAS 判死的源
            # 每同步一次就会复活（App 侧 0.16 修过同一个坑）。
            items = [source_health.strip_client_health(s) for s in data if isinstance(s, dict)]
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            replace = (q.get("replace") or [""])[0] == "1"

            # 默认**合并**而不是整体替换。
            # 2026-12-04 出过一次事故：App 侧只有 1002 条、服务端 1254 条，
            # 一次「立即同步」把服务端多出的 252 条真实书源全删了，而且墓碑只存
            # URL 不存规则，等于规则永久丢失（后来从 backups/data-*.tgz 才捞回来）。
            # 客户端数据可能因为换机 / 数据没拉全而少于服务端，所以**不能拿它当全集**。
            # 只有显式带 ?replace=1 才整体替换（并把消失的记墓碑）。
            old = source_daily.load_sources(udir)
            if replace:
                try:
                    old_urls = {(s.get("bookSourceUrl") or "").strip() for s in old}
                    new_urls = {(s.get("bookSourceUrl") or "").strip() for s in items}
                    gone = [u for u in old_urls - new_urls if u]
                    if gone:
                        source_daily.remember_removed(udir, gone)
                except Exception as e:
                    print("[sources] 记录墓碑失败：%s" % e)
                final = items
                added = updated = 0
            else:
                final, added, updated, _skipped = source_daily.merge_sources(
                    old, items, source_daily.load_removed(udir)
                )
            with open(os.path.join(udir, "sources.json"), "w", encoding="utf-8") as fh:
                json.dump(final, fh, ensure_ascii=False)
            return self._json({
                "ok": True,
                "count": len(final),
                "added": added,
                "updated": updated,
                "mode": "replace" if replace else "merge",
            })
        if path == "/api/sources/daily/run":
            # 手动触发一轮（App / 面板上的「立即同步书源」）。异步跑，立刻返回。
            if SOURCE_DAILY_RUNNING.is_set():
                return self._json({"ok": False, "error": "已有任务在跑"}, 409)
            _ud = udir

            def _bg():
                run_sources_daily(_ud)

            threading.Thread(target=_bg, daemon=True).start()
            return self._json({"ok": True, "started": True})
        if path == "/api/settings":
            try:
                data = json.loads(self._body().decode("utf-8-sig"))
            except Exception:
                return self._json({"error": "bad json"}, 400)
            with open(os.path.join(udir, "settings.json"), "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            return self._json({"ok": True})
        if path == "/api/backups":
            data = self._body()
            if not data:
                return self._json({"error": "empty"}, 400)
            if not zipfile.is_zipfile(io.BytesIO(data)):
                return self._json({"error": "not a zip"}, 400)
            name = "backup-%s.zip" % time.strftime("%Y%m%d-%H%M%S")
            with LOCK:
                with open(os.path.join(udir, "backups", name), "wb") as f:
                    f.write(data)
                prune_backups(udir)
            return self._json({"ok": True, "user": user, "name": name})
        return self._json({"error": "not found"}, 404)

    def do_PUT(self):
        self._t0 = time.time()
        path = urllib.parse.urlparse(self.path).path
        if path == "/syncs/progress":
            kdir = user_dir(next(iter(TOKENS.values())))
            if not server_extras.kosync_auth(self.headers, TOKENS, UI_USER):
                return self._json({"error": "unauthorized"}, 401)
            try:
                body = json.loads(self._body().decode("utf-8-sig") or "{}")
            except Exception:
                return self._json({"error": "bad json"}, 400)
            doc = str(body.get("document") or "").strip()
            if not doc:
                return self._json({"error": "missing document"}, 400)
            saved = {
                "document": doc,
                "progress": str(body.get("progress") or ""),
                "percentage": float(body.get("percentage") or 0),
                "device": str(body.get("device") or ""),
                "device_id": str(body.get("device_id") or ""),
                "timestamp": int(time.time()),
            }
            server_extras.kosync_save(kdir, doc, saved)
            return self._json(saved)
        user = self._require_user()
        if user is None:
            return
        if path.startswith("/dav"):
            udir = user_dir(user)
            rel = path[len("/dav"):].lstrip("/")
            target = os.path.normpath(os.path.join(udir, "dav", rel))
            if not target.startswith(os.path.join(udir, "dav")):
                return self._json({"error": "bad path"}, 400)
            data = self._body()
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as f:
                f.write(data)
            return self._send(201, b"")
        return self._json({"error": "not found"}, 404)

    def do_DELETE(self):
        self._t0 = time.time()
        path = urllib.parse.urlparse(self.path).path
        user = self._require_user()
        if user is None:
            return
        udir = user_dir(user)
        m = re.match(r"^/api/backups/(.+)$", path)
        if m:
            name = safe_name(m.group(1))
            p = os.path.join(udir, "backups", name)
            if os.path.isfile(p):
                os.remove(p)
                return self._json({"ok": True})
            return self._json({"error": "not found"}, 404)
        if path.startswith("/dav"):
            rel = path[len("/dav"):].lstrip("/")
            target = os.path.normpath(os.path.join(udir, "dav", rel))
            if not target.startswith(os.path.join(udir, "dav")):
                return self._json({"error": "bad path"}, 400)
            try:
                os.remove(target)
                return self._send(204, b"")
            except FileNotFoundError:
                return self._send(404, b"")
        return self._json({"error": "not found"}, 404)

    # ---------- WebDAV ----------
    def do_MKCOL(self):
        path = urllib.parse.urlparse(self.path).path
        user = self._require_user()
        if user is None:
            return
        udir = user_dir(user)
        rel = path[len("/dav"):].lstrip("/") if path.startswith("/dav") else ""
        target = os.path.normpath(os.path.join(udir, "dav", rel))
        if not target.startswith(os.path.join(udir, "dav")):
            return self._json({"error": "bad path"}, 400)
        if os.path.isdir(target):
            return self._send(405, b"")
        os.makedirs(target, exist_ok=True)
        return self._send(201, b"")

    def do_PROPFIND(self):
        path = urllib.parse.urlparse(self.path).path
        user = self._require_user()
        if user is None:
            return
        udir = user_dir(user)
        dav_root = os.path.join(udir, "dav")
        depth = (self.headers.get("Depth") or "1").strip()
        rel = path[len("/dav"):].lstrip("/") if path.startswith("/dav") else ""
        target = os.path.normpath(os.path.join(dav_root, rel))
        if not target.startswith(dav_root):
            return self._json({"error": "bad path"}, 400)
        if not os.path.exists(target):
            return self._send(404, b"")
        entries = [target]
        if depth != "0" and os.path.isdir(target):
            for name in sorted(os.listdir(target)):
                entries.append(os.path.join(target, name))
        parts = []
        for p in entries:
            is_dir = os.path.isdir(p)
            rel_path = os.path.relpath(p, dav_root).replace(os.sep, "/")
            href = "/dav/" + ("" if rel_path == "." else rel_path)
            if is_dir and not href.endswith("/"):
                href += "/"
            try:
                size = 0 if is_dir else os.path.getsize(p)
                mtime = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(os.path.getmtime(p)))
            except OSError:
                size, mtime = 0, time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime())
            parts.append(
                "<d:response><d:href>%s</d:href><d:propstat><d:prop>"
                "<d:resourcetype>%s</d:resourcetype>"
                "<d:getcontentlength>%d</d:getcontentlength>"
                "<d:getlastmodified>%s</d:getlastmodified>"
                "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
                % (href, "<d:collection/>" if is_dir else "", size, mtime)
            )
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<d:multistatus xmlns:d="DAV:">%s</d:multistatus>' % "".join(parts)
        ).encode("utf-8")
        self._send(207, body, "application/xml; charset=utf-8", {"DAV": "1,2"})

    def _dav_get(self, udir, path):
        dav_root = os.path.join(udir, "dav")
        rel = path[len("/dav"):].lstrip("/")
        target = os.path.normpath(os.path.join(dav_root, rel))
        if not target.startswith(dav_root) or not os.path.isfile(target):
            return self._send(404, b"")
        with open(target, "rb") as f:
            data = f.read()
        self._send(200, data, "application/octet-stream")

    def _static(self, name, ctype):
        p = os.path.join(ROOT, "static", name)
        if not os.path.isfile(p):
            return self._json({"error": "missing static file"}, 404)
        with open(p, "rb") as f:
            data = f.read()
        # 前端文件不缓存，改完刷新就能拿到新的
        self._send(200, data, ctype, {"Cache-Control": "no-cache"})


def migrate_legacy():
    """老版本（单用户、直接放 DATA_DIR）的数据搬到 users/default。"""
    legacy_state = os.path.join(DATA_DIR, "state.json")
    target = user_dir("default")
    if os.path.isfile(legacy_state) and not os.path.isfile(state_file(target)):
        try:
            os.replace(legacy_state, state_file(target))
        except OSError:
            pass
    for sub in ("backups", "dav"):
        old = os.path.join(DATA_DIR, sub)
        new = os.path.join(target, sub)
        if os.path.isdir(old):
            try:
                for name in os.listdir(old):
                    src = os.path.join(old, name)
                    dst = os.path.join(new, name)
                    if not os.path.exists(dst):
                        os.replace(src, dst)
            except OSError:
                pass


# ---------- 书源每日任务（拉新 + 体检） ----------


def _daily_sources_enabled():
    return os.environ.get("SOURCES_DAILY", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _daily_sources_hour():
    try:
        return max(0, min(23, int(os.environ.get("SOURCES_DAILY_HOUR", "3"))))
    except Exception:
        return 3


def _daily_target_users():
    """每日任务跑给谁。

    默认优先 `me`（项目主人自己），其次按 SYNC_TOKENS 里的定义顺序取第一个。
    **不要用 sorted() 决定**——字母序会把 friend 排在 me 前面，等于每天在替朋友维护书源。

    服务端的书源是按用户目录隔离的，**不做全局共享池**：一旦共享，就从「自己养一份源」
    变成「向别人提供书源汇集服务」，性质不同。
    真要多人各跑自己的，设 SOURCES_DAILY_USER=me,friend。
    """
    users = list(dict.fromkeys(TOKENS.values()))  # 保持定义顺序
    want = [
        x.strip()
        for x in os.environ.get("SOURCES_DAILY_USER", "").split(",")
        if x.strip()
    ]
    if want:
        return [u for u in want if u in users]
    if "me" in users:
        return ["me"]
    return users[:1]


def run_sources_daily(udir, **kw):
    """跑一轮每日任务（手动触发和定时都走这里，保证不会并行跑两轮）。"""
    if SOURCE_DAILY_RUNNING.is_set():
        return {"ran": False, "error": "已有任务在跑"}
    SOURCE_DAILY_RUNNING.set()
    try:
        kw.setdefault(
            "keyword",
            os.environ.get("SOURCES_KEYWORD") or source_health.DEFAULT_KEYWORD,
        )
        kw.setdefault("check_max", int(os.environ.get("SOURCES_CHECK_MAX", "300") or 300))
        kw.setdefault("concurrency", int(os.environ.get("SOURCES_CONCURRENCY", "3") or 3))
        kw.setdefault("targets_text", os.environ.get("SOURCES_HUBS", ""))
        kw.setdefault("timeout", int(os.environ.get("SOURCES_TIMEOUT", "8") or 8))
        # 进度打进容器日志，`docker logs` 就能看到跑到哪一步（拉新可能要好几分钟）
        kw.setdefault("on_progress", lambda text: print("[sources] %s" % text))
        rep = source_daily.run(udir, **kw)
        print("[sources] 每日任务完成：%s" % json.dumps(rep, ensure_ascii=False))
        return rep
    except Exception as e:
        print("[sources] 每日任务失败：%s" % e)
        return {"ran": False, "error": str(e)}
    finally:
        SOURCE_DAILY_RUNNING.clear()


def _daily_sources_loop():
    """每 5 分钟看一眼：到点了没、今天跑过没。

    刻意不用 cron / APScheduler —— 单容器单进程，多一个依赖就多一个会坏的地方。
    体检本身是几十个请求、几分钟的事，跑在后台线程里，不影响 HTTP 服务。
    """
    time.sleep(30)  # 启动后先让服务就绪
    while True:
        try:
            hour = _daily_sources_hour()
            if not SOURCE_DAILY_RUNNING.is_set():
                for u in _daily_target_users():
                    ud = user_dir(u)
                    if source_daily.is_due(ud, hour=hour):
                        print("[sources] 开始每日书源任务（用户 %s）" % u)
                        run_sources_daily(ud)
        except Exception as e:
            print("[sources] 每日任务循环出错：%s" % e)
        time.sleep(300)


def main():
    os.makedirs(USERS_DIR, exist_ok=True)
    UI_SESSIONS.update(load_sessions())
    apply_token_overrides()
    migrate_legacy()
    for name in set(TOKENS.values()):
        user_dir(name)
        server_extras.prune_covers(user_dir(name), 500)
    if os.environ.get("PRUNE_ON_START", "1") == "1":
        with LOCK:
            for name in set(TOKENS.values()):
                prune_backups(user_dir(name))
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    if _daily_sources_enabled():
        threading.Thread(target=_daily_sources_loop, daemon=True).start()
        print(
            "书源每日任务已启用：每天 %02d:00 之后自动拉新 + 体检（用户 %s）"
            % (_daily_sources_hour(), ",".join(_daily_target_users()) or "无")
        )
    print(
        "嘤阅同步服务已启动：http://0.0.0.0:%d  data=%s  用户=%d  备份保留=%d"
        % (PORT, DATA_DIR, len(set(TOKENS.values())), BACKUP_KEEP)
    )
    srv.serve_forever()


if __name__ == "__main__":
    main()
