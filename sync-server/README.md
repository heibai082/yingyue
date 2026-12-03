# 嘤阅同步服务（Docker）

给嘤阅 App 用的私有同步后端：**进度/书签/统计即时同步 + 备份上传下载 + WebDAV 兼容**，
自带一个 macOS / iOS 风格的网页面板（浅色深色自适应）。

## 起服务（四种方式，挑一个）

**A. 直接构建（代码在本地）**

```bash
cd sync-server
# 改 docker-compose.yml 里的 SYNC_TOKEN / SYNC_TOKENS
docker compose up -d --build
```

**B. 用 Docker Hub 镜像**（镜像由 GitHub Actions 构建，`sync-server/docker-compose.image.yml`）

```bash
docker compose -f docker-compose.image.yml up -d
```

镜像名：`<DOCKERHUB_USERNAME>/yingyue-sync:1.3`（在仓库 Secrets 配 `DOCKERHUB_USERNAME` / `DOCKERHUB_TOKEN` 后，
Actions 里的 `docker-sync` 会自动构建推送；GHCR 版本是 `ghcr.io/<owner>/yingyue-sync:1.3`）。

**C. 从 GitHub 仓库构建**（NAS 能访问 GitHub 时最省事，`sync-server/docker-compose.git.yml`）

```bash
docker compose -f docker-compose.git.yml up -d
```

**D. 不用 Docker**：`SYNC_TOKEN=test PORT=8090 python3 server.py`

改完令牌后打开 `http://<IP>:8090`。

打开 `http://<服务器IP>:8090`，输入令牌即可看到：最近同步、最近阅读、备份、设备。

数据都在 `./data`：`state.json`（同步状态）、`backups/`（zip 备份）、`dav/`（WebDAV 文件）。

## App 里怎么配

设置 →「同步服务器」：

| 项 | 填什么 |
| --- | --- |
| 地址 | `http://<服务器IP>:8090` |
| 令牌 | 与 `SYNC_TOKEN` 一致 |
| 立即同步 | 手动推一次 + 拉一次 |

- 读一章 / 加书签 / 改进度后，App 会**防抖 3 秒自动推送**（失败静默、下次再推）
- App 启动时自动拉取最新记录并**按时间取新合并**，不会把新进度冲掉
- 「备份与恢复」里也可以把 WebDAV 地址填 `http://<IP>:8090/dav/`（用户名随便、密码=令牌），
  或用 REST：`POST /api/backups`（原始 zip）、`GET /api/backups/<name>`

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查（不需要令牌） |
| GET | `/api/summary` | 面板数据：书籍数/书签数/设备/备份/最近阅读 |
| GET | `/api/state` | 完整同步状态（JSON） |
| POST | `/api/state` | 推送状态，按 path/lastReadAt、书签 id、统计取大合并 |
| GET | `/api/backups` | 备份列表 |
| POST | `/api/backups` | 上传 zip 备份（原始 body），自动保留最近 N 份 |
| GET | `/api/backups/<name>` | 下载备份 |
| DELETE | `/api/backups/<name>` | 删除备份 |
| * | `/dav/...` | WebDAV 子集：OPTIONS / PROPFIND / MKCOL / PUT / GET / DELETE |

鉴权：`Authorization: Bearer <SYNC_TOKEN>`、Basic（密码=令牌）、`X-Token` 或 `?token=`。

## 本地不用 Docker 也能跑

```bash
DATA_DIR=./data PORT=8090 SYNC_TOKEN=test python3 server.py
```

只需要 Python 3.8+，无第三方依赖。

## 外网访问（朋友/自己不在同一个网络）

两种方式，任选：

1. **端口映射 + 域名/DDNS**：路由器把 8090 映射出去，App 里「外网地址」填 `http://你的域名:8090`
   （建议再套一层 HTTPS，见下）。
2. **反代自动 HTTPS（推荐）**：用同目录的 `docker-compose.external.yml`，它带一个 Caddy，
   把 `SYNC_DOMAIN` 指向你的域名即可自动签证书：

```bash
SYNC_DOMAIN=sync.example.com docker compose -f docker-compose.external.yml up -d --build
# 之后 App 外网地址填 https://sync.example.com
```

App 端可以同时填「外网地址 + 内网地址」：每次同步先探测，哪个通就用哪个，在家走内网、出门走外网。

## 多人共用（朋友各用各的）

```yaml
environment:
  - SYNC_TOKENS=me:tokenA,friend:tokenB
```

每个令牌对应独立数据目录 `data/users/<名字>/`（状态、备份、WebDAV、章节都隔离）。

## 在线搜书 / 在线阅读（不依赖 App）

网页面板 →「在线搜书」→ 输入书名 → 点结果直接看目录、读正文或漫画。
服务端用**迷你书源引擎**在 Docker 里跑书源规则，不需要 App 打开。

支持的规则（覆盖内置书源和大多数 CSS/JSON 源）：

- 选择器：`tag`、`.class`、`#id`、`tag.class`、`tag.1`（第 N 个）、后代 `div.x ul li`
- 属性：`@text`、`@html`、`@href`、`@src`、`@title`、`@content`，支持嵌套 `dl.1@tag.dd`
- 兜底：`a || b`；正则：`##pattern##replacement`
- JSON 源：`$`、`$.a.b`、`$[*]`、`$.query.pages.*`
- 请求：searchUrl 的 `,{"method":"POST","body":"q={{key}}","headers":{...}}`，`{{page}}` 也支持；每源独立 Cookie，搜索→目录→正文共享

接口：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/search?key=` | 并发搜所有启用书源，按书名+作者去重 |
| GET | `/api/book?source=&url=` | 取目录 |
| GET | `/api/read?source=&url=` | 取正文（小说文本 / 漫画图片地址）|
| GET | `/api/img?u=&r=&token=` | 图片代理（带 Referer，绕过防盗链/CORS）|

**限制**：`@js:`、`@xpath:`、需要登录/加密的源跑不了（会明确返回空/提示），这些源仍要在 App 里用。

## 网页端直接看书 / 看漫画

- App 设置里打开「同步正文 / 图片」后，读过的章节会把正文（或漫画图片地址）传到服务器；
- 打开网页面板 →「书架」→ 点一本书 → 选章节，直接读；
- 漫画图片由服务器下载并缓存（带 Referer），网页里直接显示，不受站点防盗链影响；
- 网页里翻章会自动回写进度，App 下次启动拉取时会合并。

接口：`POST /api/chapters`（`{path,index,title,text|images,referer}`）、
`GET /api/chapters/list?path=`、`GET /api/chapters?path=&index=`。

> 说明：网页端既能读已同步的章节，也能用上面的「在线搜书」直接读（CSS/JSON 类源）。

## OPDS / KOSync（参考 Talebook 的对外协议）

- **OPDS 1.2**：`GET /opds`（Atom，分页），单本下载 `GET /opds/book/<id>.txt`（用服务器已缓存章节拼 txt）
  - 鉴权同其它接口（Bearer / Basic，密码=令牌 / 面板 Cookie）
  - KyBooks、KOReader、静读天下等支持 OPDS 的阅读器可直接订阅
- **KOSync 进度**：`GET /users/auth`、`PUT /syncs/progress`、`GET /syncs/progress/<document>`
  - 头：`x-auth-user: md5(账号)`、`x-auth-key: md5(令牌)`（账号可用面板账号或令牌名）
- **安全**：抓图统一走 SSRF 防护（禁止内网/环回/链路本地）；登录失败 5 次锁 10 分钟；POST 上限 64MB

## EPUB / Kindle 推送 / 笔记 / 指标

- **EPUB**：`GET /opds/book/<id>.epub`（用已缓存章节生成最小 EPUB2，含导航）
- **Kindle 推送**：`POST /api/push/kindle {"path": "...", "to": "xxx@kindle.com"}`（管理员）
  - 需要配置 `SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` / `SMTP_PASS` / `SMTP_FROM`（465 走 SSL，其它端口 STARTTLS）
- **笔记/标注**：`GET /notes?path=`、`POST /notes`、`DELETE /notes/<id>`（访客只读）
- **指标**：`GET /api/metrics`（请求数、错误数、状态码分布、Top 路径、P95）
- **访问码**：`ACCESS_CODE` 环境变量，非空时面板可用访问码登录（只读 guest）

## EPUB 封面 / 分卷 / Prometheus

- EPUB 带**纯文字封面页**（`cover.xhtml`，OPF 里 `meta name="cover"`），并按标题里的「卷」生成**分卷目录**
- 书名/作者来自书架元数据；真正的封面图需要 App 把封面地址同步上来（目前没有），所以先用文字封面
- `GET /metrics`：Prometheus 文本格式（`yingyue_requests_total`、`errors_total`、`p95`、按路径/状态码）
  - 与 `/api/metrics` 同源数据；访客 403

## 面板「推送」与 OPDS2

- 面板新增「推送」页：填 SMTP（host/port/user/pass/from/to）→ 保存 → 发测试邮件；阅读页有「推送 Kindle」按钮
- SMTP 配置存 `data/server_settings.json`（面板值优先于环境变量）
- `GET /opds2`：OPDS2 JSON（publications + epub/txt/封面链接）
- 封面缓存启动时按最近 500 张清理；指标每 25 次请求落盘到 `data/metrics.json`

## 签名图片 + 单话 CBZ

- 章节图片 URL 改为**短时签名**：`?exp=...&sig=...`（HMAC-SHA256，默认 24 小时），
  旧 `?token=` 仍兼容；`/api/img` 同理
- 单话下载：`GET /opds/chapter.cbz?path=<书页地址>&index=<章号>`（漫画），网页阅读器有「下载本话 CBZ」
- 整本下载仍是 `/opds/book/<id>.cbz`
