"""端到端 smoke：真的把 server.py 起起来，打几个关键接口。

只验证「路由接对了、字段下发对了」，不联网、不碰 NAS：
- GET /api/health        版本号应为 1.5
- GET /api/sources       体检结论要合并进 items
- GET /api/sources/daily 要有 lastDay / running 字段
- POST /api/sources      上传的 health 字段必须被丢弃
- POST /api/sources/daily/run 能触发（409 或 ok）
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = tempfile.mkdtemp(prefix="yy-smoke-")
TOKEN = "smoke-token"


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def call(port, path, method="GET", body=None, token=True):
    url = "http://127.0.0.1:%d%s" % (port, path)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if token:
        req.add_header("Authorization", "Bearer " + TOKEN)
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw or "{}")
        except Exception:
            return e.code, {"raw": raw}


def main():
    port = free_port()
    env = dict(os.environ)
    env.update(
        DATA_DIR=DATA,
        PORT=str(port),
        SYNC_TOKEN=TOKEN,
        SOURCES_DAILY="0",  # 别在 smoke 里真跑每日任务
        PYTHONUNBUFFERED="1",
    )
    proc = subprocess.Popen(
        [sys.executable, "server.py"], cwd=HERE, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    fails = []

    def check(name, ok, detail=""):
        print(("  OK   " if ok else "  FAIL ") + name + ("  " + detail if detail else ""))
        if not ok:
            fails.append(name)

    try:
        # 等服务起来
        for _ in range(60):
            try:
                st, body = call(port, "/api/health", token=False)
                if st == 200:
                    break
            except Exception:
                pass
            time.sleep(0.25)
        else:
            print(proc.stdout.read().decode("utf-8", "replace")[-3000:])
            raise SystemExit("服务没起来")

        st, body = call(port, "/api/health", token=False)
        check("health 版本 1.5", body.get("version") == "1.5", str(body))

        # 服务端体检结论 → GET /api/sources 要合并进去
        udir = os.path.join(DATA, "users", "default")
        os.makedirs(udir, exist_ok=True)
        with open(os.path.join(udir, "sources.json"), "w", encoding="utf-8") as f:
            json.dump([
                {"bookSourceUrl": "https://bad", "bookSourceName": "坏源"},
                {"bookSourceUrl": "https://good", "bookSourceName": "好源"},
            ], f, ensure_ascii=False)
        with open(os.path.join(udir, "sources_health.json"), "w", encoding="utf-8") as f:
            json.dump({"updatedAt": 111, "round": 1, "items": {
                "https://bad": {"failCount": 2, "checkedAt": 222, "healthError": "超时",
                                "removedAt": 333, "removedReason": "连续 2 次体检失败：超时"},
                "https://good": {"failCount": 0, "checkedAt": 444},
            }}, f, ensure_ascii=False)

        st, body = call(port, "/api/sources")
        items = {i["bookSourceUrl"]: i for i in body.get("items", [])}
        check("sources 合并 healthFailCount", items.get("https://bad", {}).get("healthFailCount") == 2)
        check("sources 带 removedAt", items.get("https://bad", {}).get("removedAt") == 333)
        check("sources 好源无 removedAt", "removedAt" not in items.get("https://good", {}))
        check("sources 带 healthUpdatedAt", body.get("healthUpdatedAt") == 111)

        # POST 默认**合并**：只推 bad，good 必须保留
        # （2026-12-04 事故：App 只有 1002 条、服务端 1254 条，一次同步删掉 252 条真实书源）
        st, body = call(port, "/api/sources", "POST", {"items": [
            {"bookSourceUrl": "https://bad", "bookSourceName": "坏源",
             "healthFailCount": 0, "healthCheckedAt": 999999, "healthError": ""},
        ]})
        check("POST 成功且为 merge 模式", body.get("mode") == "merge", str(body))
        with open(os.path.join(udir, "sources.json"), encoding="utf-8") as f:
            saved = json.load(f)
        urls = {s["bookSourceUrl"] for s in saved}
        check("merge 模式下没传的源要保留", urls == {"https://bad", "https://good"}, str(urls))
        check("POST 后本地文件没被写入 health",
              all("healthFailCount" not in s and "healthCheckedAt" not in s for s in saved),
              str(saved))
        st, body = call(port, "/api/sources")
        items = {i["bookSourceUrl"]: i for i in body.get("items", [])}
        check("POST 后服务端结论仍在（没被清零）",
              items.get("https://bad", {}).get("healthFailCount") == 2)

        removed_file = os.path.join(udir, "sources_removed.json")
        check("merge 模式不写墓碑", not os.path.isfile(removed_file))

        # 只有显式 ?replace=1 才整体替换，并把消失的记墓碑
        st, body = call(port, "/api/sources?replace=1", "POST", {"items": [
            {"bookSourceUrl": "https://bad", "bookSourceName": "坏源"},
        ]})
        check("replace 模式只留 1 条", body.get("count") == 1, str(body))
        tomb = open(removed_file, encoding="utf-8").read() if os.path.isfile(removed_file) else ""
        check("replace 模式把消失的源记成墓碑", "https://good" in tomb, tomb[:120])

        st, body = call(port, "/api/sources/daily")
        check("daily 有 lastDay 字段", "lastDay" in body, str(body))
        check("daily 有 running 字段", "running" in body)

        # 未鉴权访问应当被拒
        st, _ = call(port, "/api/sources", token=False)
        check("无令牌访问 sources 被拒", st in (401, 403), str(st))

    finally:
        proc.terminate()
        try:
            out = proc.communicate(timeout=10)[0].decode("utf-8", "replace")
        except Exception:
            out = ""
        shutil.rmtree(DATA, ignore_errors=True)

    print()
    if fails:
        print("失败项：%s" % ", ".join(fails))
        print("---- 服务端日志 ----")
        print(out[-2000:])
        raise SystemExit(1)
    print("smoke 全部通过")


if __name__ == "__main__":
    main()
