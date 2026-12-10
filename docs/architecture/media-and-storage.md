# 媒体库、OSS 持久存储与自动备份

> 状态:耐久参考(快照 2026-10-21)。自 `CLAUDE.md`「Key Design Decisions」**原文迁出**(2026-10-21,文档整理波 issue #210),内容按域归档、未改写;现状以代码为准。本域不变量变化时更新对应节,并在 `docs/version-history.md` 记一行。
> 相关:[`ops/oss-storage.md`](../ops/oss-storage.md) · [`ops/oss-local-fallback.md`](../ops/oss-local-fallback.md) · [`ops/storage-backups.md`](../ops/storage-backups.md)

## 媒体库（图床，media store）

正文外链图片的本地缓存层（2026-07 图床波，推翻早前「外链直连、不代理」决策）。**归档正文里的原始图链从不改写**（档案忠实性、导出契约不变）——显示层统一经 `GET /api/media/proxy?url=` 取图，`src/services/media_store.py` 负责「URL → 本地缓存文件」：`MediaAssetRecord` 一行一 URL（主键 `url_hash=sha256(url)`），落盘按 `content_hash=sha256(字节)` **跨 URL 内容去重**（`data/media/{hash[:2]}/{hash}{ext}`，删除文件前需查引用）。供给三径共用 `get_or_fetch`：代理端点命中即回文件（`Cache-Control: immutable`）、未命中**即时下载**、抓取入库后 `schedule_media_prefetch`（挂在 `run_fetcher_with_tracking`，fire-and-forget）**随文预取**新文章图链。下载一律带**推导的站内 Referer**（`_referer_for`：`i.qbitai.com` → `https://qbitai.com/`，剥 i./img./cdn./mmbiz 等子域前缀）——防盗链 CDN 无 Referer 即 403，2026-07-20 实测 qbitai 403→200、一举消掉当时失败量的大头。防护：仅 http(s) + SSRF 拦截（环回/私网/链路本地拒绝；**豁免 198.18.0.0/15 fake-ip 段**——本机代理 DNS 接管时一切域名解析到该段，实测误杀后修正）+ 流式大小上限 + **魔数嗅探**（防把 CF 挑战页缓存成图；**只认内容不信响应头**，与 Archive Sync 接收端同一判定与 512 字节窗口，issue #264：响应头 `image/png` 的 data URL 文本曾被缓存成 PNG 并卡死同步媒体流；命中还核文件大小，截断副本当缺失重下并覆写）；失败行是负缓存（`status=failed`，退避窗口随 fail_count 放大，封顶一天；`force=True` 绕过冷却供定点重抓）。降级多层：衍生代理异常先回退原图代理（保住防盗链源）→ 后端失败 302 回源 → 前端 onError 回退原链直连 → 裂图占位；`[media] enabled=false` 时 `media_store` 为 None，全链路退回外链直连。

### 阅读显示衍生图（issue #358 Wave P2，`variant=reader-v1`）

为削减 1 Mbps 小带宽出口上的多图长文与推文配图传输体积，同时保持原始归档媒体、OSS 位置索引与 Archive Sync SHA-256 同步契约零变动，`src/services/media_derivatives.py` 在 `<media_dir>/derived/reader-v1/{hash[:2]}/{hash}.webp`（非十六进制子目录，`ObjectStorage` 的 `[0-9a-f][0-9a-f]/*` 扫描与 `BackupService` 均自动忽略）维护有界可丢弃显示衍生缓存：
- **能力协商与回滚防长缓存污染**：后端在 `/api/runtime` 的 `media_variants` 显式宣告 `["reader-v1"]`（关闭媒体库或 `[media] derived_enabled=false` / `derived_max_mb=0` 时为 `[]`），前端 `readerMediaProxyUrl` 仅在收到能力位后才改走独立衍生路径 `GET /api/media/derived/reader-v1?url=…`（即便已打开的标签页遭遇后端回滚到旧版本，旧后端对该路径回 404 触发前端 `onError` 即刻回退 `/api/media/proxy?url=…` 原图代理，绝不污染 1 年 `immutable` 缓存；点击灯箱放大时先以已加载衍生图零等待上屏，后台拉原图代理升级高清）。
- **三态缓存头与 1.6 GB 宿主机护栏**：本地 `.webp` 已落盘时在触发任何 OSS 原图恢复前直接本地响应 `public, max-age=31536000, immutable`；已确认永久直通（`< 120 KiB`、`image/svg+xml`、多帧动画、非 PNG/GIF/WebP/JPEG 可预检格式、超 `25 MP` 像素上限或转码未省字节，落 `.passthrough`）时返回原图 `immutable`；衍生图尚未生成或遇临时 I/O 失败时**立即回退原图并标 `private, no-store`**，响应发送完毕后仅对已认证会话（及入库随文预取）投入全局单线程有界去重队列（`max_pending=256`，进入 Pillow / `libwebp` 前先用纯 Python 预检二进制文件头尺寸与动画标志，缩放前将含 `tRNS` 透明色的图像转 `RGBA`，`w<=1280` 等比缩放 + EXIF 转正 + `WebP Q80`，OSS 开启时持 `storage.pin` 读取租约；游客与匿名分享只消费不触发后台 CPU）。衍生目录默认配额 `512 MiB`、剩余磁盘底线 `512 MiB`，读取租约与淘汰/GC 删除在同一把互斥锁内闭合（支持在途释放后延迟补删）。

## OpenAI 受限静态图片（issue #217）

正文相对图链在读取时用文章 `source_url` 解析，旧正文不回写；显示、预取、分享白名单、识图及 Archive Sync 共用这一口径。文章精确引用的 OpenAI `/_next/static/(immutable/)media/` 栅格图遇 HTTP 403 且 `cf-mitigated: challenge` 时，独立 Chromium 导航取图；只放行目标及站点检查资源，校验公网主机，响应阶段拒绝全部重定向，不用用户 profile、不操作验证码、不启用 service worker。浏览器取图串行，排队与取图分别有超时；CDP 按块读取并限制声明 / 实际字节，再经媒体库魔数校验与原有缓存生命周期。游客会话仍不触发下载；公开分享访客仅能为该篇白名单图片触发取图。只随文或单篇重试，不全量回填。两端部署顺序与旧版 GC 注意事项见 [方案](../archive/issue-217-decisions-images.md)。

## OSS 持久媒体（issue #92）

：`[oss]` 为图片和生成音频分别选择 local/oss，默认 local；未启用时无关云参数不影响部署。OSS 上传核验后才登记业务状态，冷文件从私有桶恢复并验 SHA-256；Archive Sync 仍走 ECS 鉴权 API，`object_blobs` 是节点私有位置索引。自动缓存回收按容量目标/最短驻留时间执行，跨进程读取租约保护在途响应，完整远端校验后才删本地副本，不删云端对象。生产使用同地域内网 Endpoint 与 ECS IMDSv2；SQLite、TTS 回执留本地。`scripts/migrate_media_oss.py` 默认 dry-run，真实迁移/恢复/手动回收需 `--apply --offline`。见 [`docs/ops/oss-storage.md`](../../docs/ops/oss-storage.md)。

## 自动备份（默认关闭）

：独立 `[backup]` 将 SQLite 一致性快照、付费 TTS 回执与本地媒体打包到私有目录或 OSS `backups/*`；已有远端媒体列为显式恢复依赖。后台维护不依赖 collector 角色，多 worker 文件锁防重；管理面「存储与备份」显示状态。`scripts/storage_backup.py` 提供创建/校验/下载/离线恢复，恢复需已知哈希和空目录；不自动授予备份权限、不自动清理云端。配置与演练见 [`docs/ops/storage-backups.md`](../../docs/ops/storage-backups.md)。

## 存量策略（2026-07-20 拍板）

：生产**只做随文预取，不跑全量回填**——回填对同批域名突发易触发反爬，且死链各吃满超时导致极慢；`POST /api/admin/media/backfill` 端点保留作脚本化应急通道，**前端入口已撤**。存量补录改走**媒体热点图**（运维管理 → 内容 → 媒体库，`MediaHeatmap.jsx`）：GitHub 式 53×7 逐日格阵，格子深浅 = 当日图片缓存覆盖率（`--heat-0…4`，取 accent 靛明度阶，不引第二饱和色系），右上角三角 = 当日有失败（深浅与异常两条正交通道）；点格开抽屉（`ledger-drawer` 语法）看当日逐篇明细 + 失败 URL 与原因（据此区分反爬 / 死链），每篇可**单篇定点重抓**（无突发压力）。数据现算不落表（`GET /api/admin/media/heatmap|days/{date}`：正文提图链 → 按 `url_hash` 批查 → cached/failed/pending 三态），当前归档规模亚秒级，规模涨了再加物化列。Archive Sync v2 已支持媒体 manifest 与鉴权二进制传输；接收节点按哈希验证并落本地副本。
