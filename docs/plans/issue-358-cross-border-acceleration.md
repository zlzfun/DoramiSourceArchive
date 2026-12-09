# 外网跨境与小带宽接入加速方案(issue #358)

> 状态:进行中(2026-12-09 立项;实现方:Gemini 4 Carbon High,检视方:Codex `gpt-6.2-astra` `xhigh`)
> 关联 Issue:[#358](https://github.com/zlzfun/DoramiSourceArchive/issues/358)

## 1. 背景与现网分段实测证据

在不新购任何服务器、不引入付费 CDN 或全球加速的前提下,针对外网节点(阿里云新加坡,约 1.6GB 可用内存,公网 HTTPS 443 经宿主 Nginx 反代到 Docker `nginx` + `backend` 双容器)在大陆访问极慢的问题进行了双路径分段实测(2026-12-08 23:30 晚高峰):

| 观测维度 | 客户端默认 TUN 代理路径(Fake-IP) | 客户端物理网卡直连(`--interface en0`) | 结论 |
|---|---|---|---|
| ICMP RTT(`ping`) | — | `min 72.8ms / avg 98.0ms / max 141.9ms`(0% 丢包) | 大陆直连新加坡物理链路延迟健康 |
| 冷连接 `GET /`(`index.html`) | `6.691s`(TLS 握手耗时 `6.245s`) | `0.249s`(TCP + TLS + HTTP 总计 `249ms`) | 客户端未将域名排除出 Fake-IP + `DIRECT` 时单连接额外阻塞约 6s;仅 `text/html` 被宿主默认 `gzip` 压缩为 `1,666 B` |
| 热连接 `GET /api/auth/session` | `0.448s` | `0.125s`(`124.7ms`) | 单次跨海 API 往返底线约 `125ms`,但 JSON 响应无 `Content-Encoding` |
| 单流 `index-*.css` | `10.064s` | `3.145s`(约 `176 KB/s`) | 主 CSS `554,992 B` 明文裸传,且无任何 `Cache-Control` / `Expires` |
| 单流 `dorami-serif.css` | `7.588s` | — | 中文字体声明表 `201,816 B` 明文裸传,首屏 `<head>` 同步阻塞 |
| 四流并发拉取首屏核心包(`1,122 KB`) | — | `7.945s` 完成,四流聚合吞吐封顶 `141.2 KB/s`(`~1.13 Mbps`) | **首要物理瓶颈**:ECS 公网出口存在约 `1 Mbps` 固定带宽上限;每多传 `1 MB` 明文即排队 `7s+` |

对当前源码(`v3.70.5`)做生产构建并按 `gzip-6` 核算冷启动静态体积:
- 入口 JS + React + API + 主 CSS:`963.3 KB` → `227.5 KB`(其中主 CSS `553.1 KB` → `96.1 KB`)
- `dorami-serif.css`:`201.8 KB` → `62.3 KB`(同范围 600/900 相邻重排后进一步降至 `32.9 KB`)
- `ReaderWorkspace` 及静态依赖(不含 Markdown):`473.7 KB` → `150.9 KB`
- `vendor-markdown`:`418.4 KB` → `126.0 KB`

## 2. 部署顺序与混版本兼容(硬规则 12)

外网节点按正式 tag 先行上线,内网节点经 `master` 同步稍后手工升级,且外网存在回滚可能。逐波核对跨节点契约与双窗口行为:

1. **Wave P0(传输压缩与缓存头)**:
   - 不新增、不修改任何 Archive Sync 同步流字段或枚举;
   - **关键防线**:内网拉取媒体与播客音频(`/api/archive/v2/media/{url_hash}`、`/api/archive/v2/podcast-audio/{artifact_id}`)时,`src/services/remote_sync.py` 会将存在的 `Content-Length` 与清单原始字节长度直接比对,而 `image/svg+xml` 属于同步媒体类型。故容器 `docker/nginx.conf` 与裸机 `deploy.sh` 对上述两个前缀显式 `gzip off;`,无论「新外网 + 旧内网」还是「旧外网 + 新内网」,同步二进制流均维持 identity 原始字节与原始 `Content-Length`,双向完全兼容。
2. **Wave P1(前端请求去重与分包瘦身)**:
   - 纯前端加载策略与字体声明表新文件名切换(保留旧 `.woff2` 文件路径不动),不触及后端同步流、外部机器人契约或数据库 schema,双向无混版本风险。
3. **Wave P2(有界 WebP 阅读派生图与详情 SQLite 线程化)**:
   - 归档原图目录 `data/media/`、`MediaAssetRecord.content_hash` 与 Archive Sync 媒体导出端点完全不动,新旧节点双向同步均只传原图并按原 SHA-256 校验;
   - **浏览器长缓存混版本防线**:原 `/api/media/proxy?url=…` 带有 `public, max-age=31536000, immutable`。派生阅读图走显式规格参数 `variant=reader-v1`,且**后端先经 `/api/runtime` 声明支持的规格列表,前端仅在确认后端支持时才生成 `variant` URL**——避免混版本或回滚期间旧后端忽略未知参数、将原图以 1 年 `immutable` 缓存在 `variant` URL 下。

## 3. 分波实施范围

### Wave P0:传输压缩、哈希资产长缓存与流式透传(已落地 `v3.70.6`,PR #359)
- 前端构建插件 `frontend/pwa/precompress.mjs` 在 `vite build` 落盘后为可压缩文本资产(`.js`/`.mjs`/`.css`/`.html`/`.svg`/`.json`/`.webmanifest`/`.txt`/`.xml`,≥256B 且压缩后更小)生成同名同 `mtime` 的 `.gz` 旁文件,完整保留原文件供裸机 `dist.sha256` 与非压缩探针校验;
- 容器 `docker/nginx.conf` 开启 `gzip_static on;` + 动态 `gzip on;`(`text/plain`、`text/css`、`text/javascript`、`application/javascript`、`application/json`、`application/manifest+json`、`application/atom+xml`、`application/rss+xml`、`application/xml`、`image/svg+xml`);裸机 `deploy.sh` 动态探测 `nginx -V` 按本机模块条件开启 `gzip_static` 与 TLS `http2`;
- 宿主 TLS 边缘模板 `docker/edge-nginx.conf.example` 开启 `http2 on;` 并显式 `gzip off;` 避免双层重复压缩;
- 容器、宿主边缘与裸机三处统一对翻译进度 SSE(`/api/reader/ai/translation-jobs/events`)与 `/mcp` 显式 `gzip off; proxy_buffering off;`,并对 `/api/archive/v2/media/`、`/api/archive/v2/podcast-audio/` 显式 `gzip off;`;
- `/assets/` 新增 `expires 1y; try_files $uri =404;`(不用 `add_header`,完整继承父级安全响应头);
- 更新 `docs/ops/deploy-docker.md` 与 `docs/ops/runbook.md` 沉淀边缘 HTTP/2 配置与客户端 Fake-IP 分流排查手法;
- **生产实测(`v3.70.6`,大陆物理网卡直连)**:4 路核心首屏资产(`index.css` + `dorami-serif.css` + `vendor-react.js` + `index.js`)冷下载总字节由 `1,122,070 B` 降至 **`276,876 B`(-75.3%)**,并发冷加载总耗时由 `7,944.9 ms` 降至 **`1,215.6 ms`(6.54× 提速,落入 1 Mbps 出口突发令牌桶窗口)**,二次访问静态传输 `0 B`(`max-age=31536000`);单流 `index.css` 由 `3,145.0 ms` 降至 `790.7 ms`(3.98×);动态 API JSON `/api/reader/sources` 由 `74,584 B` 压至 `10,806 B`(-85.5%);缺失资产 `/assets/nonexistent.js` 返回 `404` 并保留 `X-Content-Type-Options: nosniff`。

### Wave P1:前端请求去重、按意图加载与分包瘦身(本批落地)
- `scripts/build_dorami_serif.py` 将同 `unicode-range` 的 `(600, 900)` 字重声明相邻排列并输出新版本声明表 `frontend/public/fonts/dorami-serif-v1/dorami-serif-v2.css`(保留原 `dorami-serif.css` 兼容已开缓存页、沿用现有 202 片 `.woff2` 不动),使相邻同范围字符串命中 DEFLATE 32 KiB 滑动窗口,level-9 `gzip` 体积由 `62,107 B` 降至 **`32,708 B`(-47.3%,省 `29.4 KB`)**;
- 移除 `ReaderWorkspace` 挂载 5 秒后的无条件 `vendor-markdown`(`127.8 KB` gzip)空闲预取,改为深链直达(`initialArticleId`)、桌面 150ms 悬停去抖(`prefetchReaderMarkdownSpeculative`,尊重 `saveData`/2G 门控)以及显式打开正文(`selectArticle` / `openArticleById`)时与详情请求并行加载——仅浏览早报、榜单或社交流的会话零下载 Markdown/KaTeX 渲染器;
- 请求去重与推迟:① `openArticleById → selectArticle` 新增 `freshDetail: true` 直填缓存与状态,消除从早报/榜单/深链点篇时的双倍 `GET /api/articles/{id}`,并在 `schedulePrefetch` 与 `selectArticle` 之间共享在途详情 Promise 消除悬停紧接点击的并发重复请求;② `PersonalBriefPage` 为 `loadHistory` 增加在途去重与今日版本比对(`historyMatchesToday`),消除早报挂载及标签页切回(`visibilitychange`)时的重复 `GET /api/reader/briefs?limit=100`;③ `useReaderState` 将 `fetchReaderCollections()` 推迟至首次打开发现页(`discover === true`)再拉取;④ `App.jsx` 的 `loadRuntimeAndFetchers` 在 `fetchRuntimeInfo()` 返回后立即 `setRuntimeLoaded(true)` 放行主界面挂载,`fetchFetchers()` 后台异步加载不再阻塞管理员落读者面首屏;
- `ReaderMarkdownView` 增加 `rehypeImageLoading` 插件(配合 `ArticleCopy` 分块译文首图块判定):文章首图保持 `loading="eager"`,后续屏外附图统一 `loading="lazy"`,防止多图长文打开瞬间打满 1 Mbps 管道;
- 分包瘦身:① `App.jsx` 将桌面 `SettingsModal` 改为 `lazy` 并以 `(settingsEverOpened || settingsOpen)` 门控 `<SettingsPanel>` 挂载,使入口 `index-*.js` 由 `175.62 kB`(`59.55 kB` gzip)降至 **`101.80 kB`(`37.09 kB` gzip,-42.0%)**,首次打开后常驻保留退场动画与回焦语义;② 抽离 `ArticleRow`、`ArticleCardsSkeleton`、`PaneBodySkeleton` 至中性共享模块 `frontend/src/components/readerSharedRows.jsx`(`ReaderTab` 保留重导出兼容),`ReaderWorkspace` 按当前视口形态动态加载桌面 `ReaderTab`(`25.87 kB` gzip)或移动 `MobileReader`(`16.47 kB` gzip),跨 1024px 断点翻转时先后台拉齐对侧壳再同帧原子切换,不闪 fallback、不丢播放与卷动位置。

### Wave P2:有界 WebP 阅读派生图与详情 SQLite 线程化(第三批)
- 默认依赖加入 `Pillow`(同步 `uv.lock` 与 `docker/requirements*.txt`);
- 有界后台/按需生成 `w1280 Q80 WebP` 旁路阅读派生图(含解码前像素炸弹上限、多帧动画跳过、EXIF 方向处理、`storage.pin` 租约保护、独立目录配额回收、转后更大回退原图)及 `/api/runtime` 规格能力协商;
- `get_article` 同步 SQLite 查询迁入单一工作线程 `Session`,列表 `get_threshold` 提到循环外并收敛播客资产查询范围。

### 明确不做与 P3 观察项
- **明确不做**:不对原图 `StorageFileResponse` 做 `X-Accel-Redirect`(保护 OSS 读取租约与 Range/503 契约);不做跨刷新 `IndexedDB` 私有早报快照(保护撤权裁剪);不在 1.6GB 机上拆双 Python 进程;不在 1Mbps 令牌桶限速机上拉大 `initcwnd=64` 或强开 HTTP/3、`0-RTT` 与共享字典;
- **P3 观察项**:`index.css` 业务层拆分、`/api/auth/session` 可选附带 `runtime` 及大头像独立 URL、宿主机 `cubic` vs `BBR` 单变量 A/B 实验(待 P0–P2 上线实测后按瓶颈决定是否触发)。

## 4. 方案交叉检视记录

- **方案阶段(先于实现)**:实现方(Gemini 4 Carbon High)完成现网分段实测并拟定 v1 方案;检视方(Codex `gpt-6.2-astra`,`xhigh`)经两轮协商定稿:
  - 首轮 `F1–F10` 全部逐条表态收敛:采纳 `F1`(撤除原图 `X-Accel-Redirect` + 排除同步媒体/音频流压缩防 `Content-Length` 失配)、`F2`(撤除跨会话 `IndexedDB` 私有早报缓存)、`F3`(阅读派生图显式版本化 + 像素上限 + `Pillow` 进主依赖)、`F4`(翻译 SSE 与 `/mcp` 双跳逐层关缓冲与压缩)、`F5–F8`(纳入详情/早报去重、屏外图片 `lazy`、中文字体表 600/900 相邻重排、关闭 5 秒盲拉 Markdown、设置面板与双壳按需挂载、详情 SQLite 线程化);
  - 次轮 `D1–D3` 对齐:`index.css` 拆分降为 P3 观察项;移动端 Markdown 选「确认打开」而非 `touchstart` 触发;双层 Nginx 明确内层压缩、边缘 `gzip off` + `http2`,并补正派生图能力声明防混版本污染 1 年 `immutable` 缓存。
- **Wave P0 代码检视**:Codex(`gpt-6.2-astra` `xhigh`,会话 `01a25685-9b52-7200-b209-871180b70c6c`)首轮与限定复检均通过(无 P0/P1 阻塞项)。首轮 4 条 P2 + 3 条 P3 与复检 2 条 P2 + 1 条 P3 全部修复收口:① `deploy.sh` 探测 `--without-http_gzip_module` 统一门控 `gzip*` 与 `gzip_static`(无 `gzip_vary` 时不裸开 `gzip_static`),补无 gzip 模块单测;② 裸机纯 HTTP 模式不新增 `server` 级 `add_header` 以保留宿主 `http {}` 响应头继承;③ `test_pwa_support.py` 剥离注释后校验边缘 TLS `server` 直属 `http2 on;` / `gzip off;` 及 SSE、`/mcp` 两处流式子块全部 6 项反向突变;④ `edge-nginx.conf.example` 与 `deploy-docker.md` 修正 `<1.25.1` 的监听行原位修改说明;⑤ `precompress.mjs` 统一向下取整到秒精度对齐 `Last-Modified`、`scripts/deploy-baremetal.sh` 的 `releases_dir` 复制用 Python `os.utime` 只同步时间戳而不改变 `sudo` 归属,并补秒边界单测;⑥ 补 `build.write === false` 插件不落盘单测;⑦ `decisions.md` 精确区分流式端点「逐跳关压缩与缓冲」与同步媒体/音频端点「关压缩保 identity」。
- **Wave P1 代码检视**:Codex(`gpt-6.2-astra` `xhigh`,会话 `01a2599b-880a-7910-800c-15d611a845a9`)首轮提出 2 条 P1 + 5 条 P2 + 4 条 P3,全部逐条接受并成批修复:
  - `P1-1`(阅读壳首次加载失败反复 Suspense 挂起 + 跨断点对侧壳加载失败卸载 `PlayerProvider`):抽离 `createDualLazyLoader`(`utils/readerTrimHelpers.js`),首次失败经 `consumeError` 单次同步抛给 `TabErrorBoundary` 展示重试入口(重试后真正重拉),已挂载壳跨断点后台加载对侧失败时 `clearFailure` 保留原壳与播放并监听 `online` 自动恢复;
  - `P1-2`(桌面 `SettingsModal` 懒加载无独立错误边界致 chunk 404 整站白屏):`App.jsx` 新增 `SettingsErrorBoundary` + `createDualLazyLoader`,失败时收起设置、保留主界面与播放,并弹带「刷新页面」动作的 Toast,网络恢复后再次点设置可重试;
  - `P2-1`(悬停 <150ms 点击先发 GET 后定时器再发第二次 GET):`selectArticle` 入口调 `cancelPrefetch()`,并与 `schedulePrefetch` / `openArticleById` 统一经 `fetchArticleShared` 共享按文章 ID 的在途 Promise;
  - `P2-2`(同日多条 `failed` 早报修订使 `sameDay.length === 1` 恒假、每次轮询重拉 100 条历史):`historyMatchesToday` 改为比对同日最大 `revision` 及状态,并仅在 `ready`/`degraded` 时检查是否残留未替换旧发布行;
  - `P2-3`(首个历史 GET 失败吞掉已排队复核、打开「往期」仍空):为在途排队复核保留单次失败重试预算(不无限自循环),并在 `histOpen` 打开且上次失败/未就绪时补拉一次;
  - `P2-4`(对侧壳异步下载期间旧早报普通切页误触发跨壳位置交接、等待期继续滚动被丢弃):`briefPlace` 改为按真实壳替换提交(`isSwapping`)判定交接,并在断点重排帧落定后放行等待期内的真实用户滚动记录;
  - `P2-5`(`build_dorami_serif.py` 重跑 `rmtree` 会删旧 `dorami-serif.css`):脚本同时写出交错版 `dorami-serif-v2.css` 与分组兼容版 `dorami-serif.css`,并补 `typography.test.mjs` 守卫;
  - `P3-1`–`P3-4`:分块译文首图判定改为复用 `ReaderMarkdownView.hasRenderedImage` 真实 Markdown→HAST 解析结果(准确排除围栏与四空格缩进代码块、未定义引用,并识别有效快捷引用 `![cover]` + `[cover]: url`);`ReaderAiPanel.handleAsk` 并行等待 `loadReaderMarkdownView`;`chunkSplit.test.mjs` 对桌面/移动两壳各自跑 `heavyIn` 重依赖闭包断言;同步更新 `docs/frontend/conventions.md` 与 `docs/decisions.md` 取代注记;
  - **限定复检收口**:首轮复检 7 项通过,并指出 React 19 并发错误恢复双遍渲染下 `consumeError` 提前清空错误、设置错误提示、`briefPlace` 引用随 `targetMobile` 重建触发提前 cleanup、以及缩进代码/快捷引用图片检测 4 处边界——已改为渲染期纯读取 `readError` + 提交后/`TabErrorBoundary` 重试/`openSettings` 显式清除、`canRecordScroll` 空依赖保 `briefPlace` 引用恒定、以及 `ReaderMarkdownView.hasRenderedImage` 真实 AST 判定,二次限定复检验证收口。
