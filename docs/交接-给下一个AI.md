# 嘤阅项目交接说明（给下一个 AI）

> 生成时间：2026-12-04（书源每日任务 1.5 更新）
> 当前版本：**App 0.67（书源相关代码已改，待发 0.68）/ 同步服务 1.5**
> 仓库：`D:\dev\sakura-read`（Flutter，包名 `com.operit.sakuraread`）
> 发布仓：https://github.com/heibai082/yingyue

---

## 0. 先读这一段

- 这是上游 [akira399/sakura-read](https://github.com/akira399/sakura-read) 的个人修改版，**不要**把它当成 reader-go / calibre-webserver。
- 所有改动都在本地 git，**GitHub 直连推送常年失败**（代理问题），必须走 NAS 中转（见 §7）。
- 用户是中文用户、在手机上看小说/漫画；改动必须**不破坏已有缓存、阅读进度、书源**。
- 锚点标签 `anchor-0.46`（commit `5b3a4f3`）是冻结基线，**不要动**。

---

## 1. 功能地图（已实现）

### App（0.48 → 0.67）
| 版本 | 内容 |
|---|---|
| 0.48 | 下载中心（全局队列、暂停/继续/重试）、通知栏进度、缓存空间页、导出 TXT/CBZ、书架批量缓存 |
| 0.49 | 漫画一页一屏/双页、右→左、亮度/色温手势、双击放大、朗读定时、书架搜索筛选、每日目标 |
| 0.50 | 目录体检、换源补章（按章号从别源抓正文）、崩溃日志、WebDAV 每日备份、恢复增量合并、书签 Markdown 导出、新章通知 |
| 0.51 | 朗读锁屏/通知栏控制、超长图分段渲染、恢复前备份预览 |
| 0.52–0.54 | 自建 Docker 同步服务 + App 双向同步（进度/书签/统计/书源），网页端书签/统计/书源/在线搜书/阅读 |
| 0.55–0.58 | 缓存批量/自动静默上传、只补服务器缺失章节、服务端 base64 图片 |
| 0.59–0.60 | App 导入网页加入书架的书；App 原生 `<js>`+AES 漫画解密 |
| 0.61–0.62 | 目录排序统一（卷/话混排按数字升序）、标题规范化、老书启动修复 |
| 0.63 | 目录正序/倒序可选（只改显示）、缓存索引按 href 重建 |
| 0.64 | `coverUrl` 随同步上传，服务端 EPUB/OPDS 用真封面 |
| 0.65 | 漫画页码进度（`pageIndex`）跨端续读 |
| 0.66 | 换源不再「6 个就收工」，改搜完 + 目录验证排序 |
| 0.67 | 书源标记支持「按书屏蔽」，换源不再出现 |

### 同步服务（sync-server，1.3 → 1.5）

- **1.5 · 书源每日维护**（详见 `docs/书源每日任务.md`）：NAS 每天定时「拉源仓库新合集 + 全量体检」，
  判定沿用 App 的老规则（测试书名搜不到、连续失败 2 次），但**服务端只打 `removedAt` 标记不删条目**，
  删源动作留在手机（可撤销）。新增 `source_hub.py` / `source_health.py` / `source_daily.py`、
  `GET /api/sources/daily`、`POST /api/sources/daily/run`；`POST /api/sources` 改为丢弃客户端 health 字段；
  `GET /api/sources` 合并体检结论下发。App 开了同步后不再本地拉合集/体检，只在每天首次打开时拉一次结果。
- 多用户令牌（`SYNC_TOKENS=me:...,friend:...`），数据按用户隔离
- 状态同步 `/api/state`（进度/书签/统计，按时间合并）
- 章节正文/图片存储 `/api/chapters`、`/api/chapter-image`、`/api/img`
- WebDAV 子集、备份上传/下载、自动清理
- 网页面板（macOS/iOS 风格）：书架、阅读（小说/漫画）、在线搜书、书签、统计、书源、备份、设备、我的（历史）
- 访问码登录（`ACCESS_CODE=<见 NAS compose>`，guest 只读）、账号密码（`admin` / `<见 NAS compose>`）
- OPDS 1.2 + OPDS2、单书章节 feed、整本 CBZ、单话 CBZ、EPUB（文字封面/真封面 + 分卷）
- KOSync 进度、笔记 API、Prometheus `/metrics`、SMTP/Kindle 推送（面板配置）
- 安全：SSRF 防护、登录限流、请求体上限、按令牌限流、图片短时签名（24h）

---

## 2. 关键代码地图

```
lib/src/
  data/models.dart            Book（含 pageIndex/coverUrl/cachePlan）、ChapterRef、readingPosition…
  data/book_store.dart        书架、缓存索引、目录修复、缓存空间
  data/chapter_cache.dart     章节/图片缓存文件命名与 manifest
  data/cache_plan.dart        缓存范围计算
  data/download_center.dart   全局下载队列
  data/sync_client.dart       同步 HTTP（多地址回退、章节/书源/元数据）
  data/sync_service.dart      推送/拉取/静默缓存上传/远程书导入
  data/source_mark_store.dart 书源标记（全局 + 按书屏蔽）
  data/auto_backup.dart       WebDAV 每日备份
  source/chapter_order.dart   目录归一化 + 标题规范化（核心！）
  source/online_book_service.dart  抓取/目录/正文/漫画图片（含 <js>+AES）
  source/js_aes_content.dart  AES 解密实现（pointycastle）
  ui/source/source_switch_sheet.dart 换源（搜索 + 验证 + 按书屏蔽）
  ui/reader/reader_page.dart  文字阅读（TTS/缓存/分页）
  ui/reader/comic_reader_page.dart 漫画（分页/双页/页码/亮度色温）
  ui/book_detail_page.dart    详情、目录排序开关、缓存、体检
  ui/settings_page.dart       设置（同步/缓存/导出/统计入口）
sync-server/
  server.py                   HTTP 服务、路由、鉴权、OPDS/WebDAV/KOSync/笔记/指标
  server_extras.py            OPDS/EPUB/CBZ/封面/签名/历史/设置/指标
  source_engine.py            迷你书源引擎（CSS/JSON/JS+AES/目录排序）
  static/                     面板前端（index.html/app.js/style.css/icon.png）
  test_engine.py / test_extras.py  服务端单测
docs/                         阅读方向契约、审计、功能提案、本交接文档
```

---

## 3. 已修复的重要 Bug（含原因，避免重犯）

1. **漫画缓存范围反了**：`from` 模式用了 `[0..from]`，应 `[from..end]`。
2. **进度 3%**：`readingPosition` 没按阅读顺序算，改为按 `readingChapterNumber`。
3. **升级丢缓存**：缓存放系统 cacheDir；改为 `<files>/books` + 内容哈希命名 + 迁移。
4. **广告图复现**：宽横幅检测 `ratio<=0.4` 或 `<=0.55 && height<median*0.5`；URL 规则收紧。
5. **换源「提前收工」**：`good>=6` 直接 `repo.cancel()`，好源根本没搜；0.66 移除并加目录验证。
6. **目录乱**：只按类型分组；0.61/0.62 改为「卷/话混排 → 忽略类型按数字升序」，标题规范化（`第03卷番外`→`第03卷 番外`）。
7. **老书不修复**：`_repairChapterOrder` 有 `if (!looksNewestFirst) return`，混排列表首尾不降序就被跳过；0.63 移除该早退。
8. **重排导致缓存串章**：重排后必须 `refreshChapterCache`（按 href 重建），否则 `chapterCache` 索引指错。
9. **Dockerfile 漏拷 `server_extras.py`**：容器 `ModuleNotFoundError` 无限重启；已加 `COPY`。
10. **OPDS 过滤掉纯图片漫画**：`books_with_content` 只认正文；已让图片也算内容。
11. **签名图片 404**：校验只查「第一个令牌用户」目录；改为跨 `USERS_DIR` 查找。
12. **`/opds2` 在 `udir` 赋值前访问** → `UnboundLocalError`；已挪到鉴权/赋值之后。
13. **EPUB 生成崩溃**：封面 `padding-top:35%` 被当格式化占位符；`%%`。
14. **`_VOL_RE` 未定义**：分卷逻辑在 extras，正则在 server.py；已在本模块定义。
15. **`POST /notes` 插进 do_GET** → 404；已移入 do_POST。
16. **KOSync 路由**：放在通用 token 鉴权之后 → 永远 401；GET 用未定义 `udir` → 空响应；已修。
17. **SSRF**：`/api/img` 与章节图片下载可访问内网；已加 DNS 解析 + 私网/环回/链路本地拦截。
18. **登录爆破/请求体无限**：已加 5 次/10 分钟、POST 64MB。
19. **`Book.coverUrl` 丢失**：模型没有该字段；0.64 加字段并同步。
20. **页码不跨端**：0.65 加 `Book.pageIndex` 并同步。

---

## 4. 已知未解决问题 / 技术债（重点）

1. **旧 bookmeta 索引错位**：0.63 之前「加入书架」存的目录是源顺序；现在 feed 会归一化显示，但缓存索引可能和旧顺序对不上。处理：让用户重新加入书架 / 重新同步目录，或写迁移按标题重映射。
2. **OPDS 单话索引**：`/opds/book/<id>/<index>.cbz` 的 index 是归一化后的位置，旧数据可能错位（同上）。
3. **换源验证只做前 12 个**：更多候选需排队验证；1111 个源 45 秒搜不完，慢的好源会漏。建议做书源健康度排序（历史成功率）。
4. **书源按书屏蔽**：只有 0.67 之后新标记才有按书记录；老标记只全局提醒，需要重新标记。
5. **Kindle 推送未配置 SMTP**：代码/面板完成，环境没有 SMTP 账号，实测只能返回明确错误。
6. **指标持久化**：计数每 25 次落盘，延迟样本不落盘；重启丢 P95。
7. **封面**：真封面依赖 App 0.64+ 同步 `coverUrl`；旧书无封面地址 → 文字封面；封面缓存启动清理 500 张。
8. **漫画页码**：只有「一页一屏」模式记录；滚动模式不记；双页模式页码是「屏」不是「图」。
9. **目录 feed 与 App 索引一致性**：服务端归一化规则与 App 已对齐，但历史数据仍需重同步。
10. **GitHub 推送**：直连失败率高，必须走 NAS 中转；`git push` 前先确认代理。
11. **NAS SSH**：旧公网 IP `123.157.206.184` 已失效；新 IP `101.71.218.235:33`（见 §7）。Lucky 的 WebTerminal 也可进 NAS（连接名「我的NAS」）。
12. **安全**：NAS 密码曾在终端回显（仅本机日志），建议用户改密码；`data/sign_secret` 已在 `.gitignore`，不要提交。

---

## 5. 测试

```bash
cd D:\dev\sakura-read
D:\dev\flutter\bin\flutter.bat test        # 725 passing（0.67 + 书源拉取 removedAt 测试）
D:\dev\flutter\bin\flutter.bat analyze --no-pub   # 0 error / 0 warning
cd sync-server
python -m unittest test_engine.py test_extras.py test_source_daily.py  # 52 passing
python smoke_sources.py                    # 真起一次服务验路由（12 项）
```

新增测试文件：`test/sync_test.dart`、`test/talebook_*`（见仓库）、`test/source_mark_test.dart`、`test/toc_sort_store_test.dart`、`test/js_aes_test.dart`、`sync-server/test_extras.py`。

---

## 6. 构建 App 与发版

```powershell
cd D:\dev\sakura-read
# 1. 改版本
#    lib/src/app_info.dart: static const String version = '0.xx';
#    pubspec.yaml: version: 0.xx.0+xx
D:\dev\flutter\bin\flutter.bat test
D:\dev\flutter\bin\flutter.bat build apk --release --target-platform android-arm64 --build-name=0.xx --build-number=xx
Copy-Item build\app\outputs\flutter-apk\app-release.apk D:\share\YingYue-0.xx-arm64.apk -Force
```

发布脚本在 `D:\文档\deepseek-harness\default-workspace\sakura-patch\`：

- `upload_yyNN.py`：把 APK 传到 NAS 的 `rakazo-wecom-bridge:/data/share`（镜像 `https://rakazo.130824.xyz:3824/share/...`）
- `publish_ghNN.py`：GitHub Release（`SKIP_PUSH=1` 跳过 git push）
- `push_via_nas.py`：先 `git bundle` 再 SSH 到 NAS 推 GitHub（直连失败时用）

所有脚本里的 NAS IP 需为 `101.71.218.235:33`（旧脚本是 `123.157.206.184`）。

---

## 7. 服务端部署（NAS）

- 主机：`101.71.218.235:33`，用户 `heibai082`（密码见 `sakura-patch/push_via_nas.py` 的 `NAS_PWD`，**不要写进仓库**）
- 项目目录：`/volume3/docker/yingyue-sync`
- 容器：`yingyue-sync`，端口 `8090:8090`，卷 `./data:/data`
- 公网入口：Lucky 反代 `https://yingyue.130824.xyz:3824`（DNS 已指向新 IP）
- compose 环境（当前）：
  - `SYNC_TOKENS=me:<见 NAS 上的 compose>`、`friend:<见 NAS 上的 compose>`
  - `UI_USER=admin` / `UI_PASSWORD=<见 NAS 上的 compose>`
  - `ACCESS_CODE=<见 NAS 上的 compose>`

> ⚠️ 本文档在公开仓库里（`heibai082/yingyue` 是 public），**不要写真实令牌和口令**，
> 一律用 `<见 NAS 上的 compose>` 占位。需要值时去 NAS 上
> `/volume3/docker/yingyue-sync/docker-compose.yml` 看，或用 `docker exec` 读环境变量。
  - `BACKUP_KEEP=14`
  - 书源每日任务（1.5 起）：`SOURCES_DAILY=1`、`SOURCES_DAILY_HOUR=3`、
    `SOURCES_CHECK_MAX=300`、`SOURCES_CONCURRENCY=3`；其余见 `docs/书源每日任务.md`
- 部署方式：
  ```bash
  cd /volume3/docker/yingyue-sync
  sudo docker compose up -d --build
  ```
  或本地 SSH 上传 tar + `docker compose up -d --build`（见历史脚本 `_deploy*.py`，已删除，可重建）。
- 面板：`admin/admin`；访客：访问码 `yy-guest`（只读）

---

## 8. 备份清单（本次生成）

| 文件 | 说明 |
|---|---|
| `D:\share\yingyue-repo-0.67.bundle` | 完整 git 仓库（所有提交 + 标签，含 `anchor-0.46`） |
| `D:\share\yingyue-src-0.67.zip` | 工作区源码（不含 build/.dart_tool/.git） |
| `D:\share\yingyue-sync-1.4.zip` | 同步服务源码 + Dockerfile + compose + 静态面板 |
| `D:\share\YingYue-0.67-arm64.apk` | 当前最新安装包（历史 0.34–0.67 都在 `D:\share`） |
| `D:\share\yingyue-handoff-2026-12-04.md` | 本文件 |
| `D:\share\SHA256SUMS-2026-12-04.txt` | 上述文件校验和 |
| `D:\share\YingYue-APK-索引.txt` | 0.34–0.67 全部 APK 清单 |
| NAS `/volume3/docker/yingyue-sync/backups/data-2026-12-04.tgz` | 服务端运行数据（71 MB，state/章节/封面/笔记/令牌等） |

NAS 上的运行数据（不在备份里，需要单独备份）：

- `/volume3/docker/yingyue-sync/data/users/`：各用户的 `state.json`、`chapters/`、`bookmeta/`、`covers/`、`notes.json`、`kosync.json`
- `/volume3/docker/yingyue-sync/data/tokens.json`、`ui_auth.json`、`server_settings.json`、`metrics.json`、`sign_secret`
- 建议：`sudo tar czf /volume1/share/yingyue-data-$(date +%F).tgz -C /volume3/docker/yingyue-sync data`

---

## 9. 接手第一步

1. 读本文件 + `docs/阅读方向契约.md`（阅读顺序不可破坏）。
2. `git log --oneline -20` 看最近改动；确认 `anchor-0.46` 未动。
3. 跑 §5 的测试，确认 725 + 52 通过，再跑一次 `python smoke_sources.py`。
4. 连 NAS 确认容器 `Up (healthy)`、`/api/health` 200。
5. 优先处理 §4 的 1/2（旧 meta 索引错位）——这是目前唯一会导致「点错章」的数据问题。
6. 任何改动先跑全量测试，再发版；发版走 §6/§7。
7. **1.5 已部署到 NAS（2026-12-04）**：镜像 tag 已改为 `yingyue-sync:1.5`，
   `/api/health` 返回 1.5。回滚点：`yingyue-sync:1.4-predeploy-20261204-085552`
   （把 compose 里 image tag 改回 1.4 再 `docker compose up -d` 即可）。
   以后再改 `sync-server` 的三个新模块，记得 `Dockerfile` 的 COPY 要跟得上，
   漏一个容器就 `ModuleNotFoundError` 无限重启（1.4 时踩过一次）。
