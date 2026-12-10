# 读者订阅与交付(feed / MCP / 技能包)

> 状态:耐久参考(快照 2026-10-21)。自 `CLAUDE.md`「Key Design Decisions」**原文迁出**(2026-10-21,文档整理波 issue #210),内容按域归档、未改写;现状以代码为准。本域不变量变化时更新对应节,并在 `docs/version-history.md` 记一行。
> 相关:[`contracts/reader_subscription.md`](../contracts/reader_subscription.md) · [`contracts/feed_delivery.md`](../contracts/feed_delivery.md) · 端点清单 [`reference/endpoints.md`](../reference/endpoints.md)

## Reader subscription & distribution layer

Reader accounts build a personalized subscription scope over already-archived records (it never triggers fetching). One-click subscribe (`POST`/`DELETE /api/reader/sources/{source_id}/subscribe`) creates/removes a per-user, single-source `ReaderSubscriptionRecord` (owned via `owner_username`). "我订阅" = the union of `source_id`s across a user's active subscriptions; for a `user` account it hard-scopes that user's search/QA/MCP retrieval and is the scope of the 阅读器 (the user's primary surface — its 我的订阅 view aggregates subscribed sources via `GET /api/articles?subscribed_scope=only`). Downstream consumers pull via tokens (HMAC-SHA256, stored only as hashes): a per-subscription token (`dsub_`) or the per-user **aggregated feed token** (`dfeed_`, one row per user in `ReaderFeedTokenRecord`) used at `GET /api/public/feed/articles[.md]` — a single endpoint covering all the user's subscribed sources with publish-time/source/type filters. Full contract in `docs/contracts/reader_subscription.md`.

## 目录列出状态与临时源(issue #262)

`GET /api/reader/sources` 的每个条目带服务端算好的 `origin` 与 `listing`。收录通道建的临时源 `listing=unlisted`:发现页与「订阅全部 X 源」不列,条目上的来源名仍可进源页单独订阅,订阅者源栏归「收录」组;退役源(含已下线墓碑)与主人不可考的 `user_rss_` 孤儿只对订阅者保留退订入口。隐藏源全量排除于交付,公共日报候选池与 `/api/feed/articles[.md]` 也不例外。临时源的多源印证 / 日报 / 付费处理口径见 [`contracts/ingest_push.md`](../contracts/ingest_push.md)。

## 令牌调用的计量(issue #312)

带 `dfeed_` / `dsub_` 令牌的每一次成功取数(文章 feed、热点事件榜、单订阅接口、MCP 内容工具)按「日 × 账号 × 令牌 × 接口」记进 `token_delivery_usage`,管理面在账户抽屉里按令牌、按接口看调用量;读者自己的令牌卡显示最近调用与近 30 天次数。计量不改任何交付接口的请求与返回,写入失败也不影响交付。口径与落点见 [`admin-ops.md`「令牌交付计量」](./admin-ops.md)。

## 热点事件榜的令牌化交付(issue #310 / #362)

`GET /api/public/feed/events[/{event_id}]` 与 MCP 工具 `get_hot_events` / `get_event_detail` 共用 `dfeed_` 个人聚合令牌拉取榜单页「热点事件」那份数据,底层同调 `services/event_board.read_board` / `read_event`。榜单是全站口径:令牌只决定能不能拿,不按订阅范围裁剪(读者面本来就对所有读者与游客开放);隐藏 / 私有 / 凭据源成员照旧在读取时剔除。`dsub_` 单订阅令牌与登录会话都不是这里的凭据。读者面榜单载荷的键自此也是对外契约(只加不改不删),契约见 [`contracts/reader_subscription.md`](../contracts/reader_subscription.md)「Hot Events Board」。MCP Server(`src/mcp_server.py`)是 `MCP_TOOLS_MANIFEST` 的后端单一事实来源,全部只读工具显式声明 `ToolAnnotations(readOnlyHint=True)`。

## 令牌接口在设置页的清单(issue #315)

读者知道「这枚令牌能调什么」的途径只有设置 → 接入集成 → 聚合接口:应用里没有通往用户手册的入口,自动生成的接口文档页在容器部署下到不了。所以这张卡要列全 `/api/public/feed/` 下的每一个接口——按取到的范围分两组(文章:已订阅来源,管理员是全站公开内容;热点事件:对谁都是全站公开内容),一行一个,点开是调用示例与它认的参数。清单只有一处:`frontend/src/utils/feedEndpoints.js`,`FeedTokenSection.jsx` 照它渲染、自己不写地址。`frontend/test/feedEndpoints.test.mjs` 读后端源码与它对账(路由、方法、认的参数、条数与窗口的上下限、交付计量里的接口名与分组),任一边变了而另一边没跟上就红——**在 `/api/public/feed/` 下加、改、删路由,或改这些接口的参数与上限,要同时改这张清单**。单订阅令牌(`dsub_`)的接口不在清单里(那种令牌没有界面)。

## Downloadable Agent skill & MCP 2.0 (issue #362)

`src/api/skill_router.py` zips `src/skill_templates/dorami-daily-brief/` on the fly (templating `{BASE_URL}` into the live host and injecting the shared daily brief style guide) and serves it at both `GET /api/skill/daily-brief` (session-gated) and `GET /api/public/skill/daily-brief` (cookie-free public download under `READER_API_PREFIXES` for one-liner CLI installation in Claude Code / Codex / Cursor). `src/mcp_server.py` exposes 13 read-only tools — 1 optional-token catalog tool (`list_sources`), 5 subscription-scoped tools accepting `dfeed_` or `dsub_` (`browse_articles`, `search_articles`, `get_article`, `get_rag_context`, `search_podcast_transcripts`), and 7 `dfeed_`-only tools (`get_hot_events`, `get_event_detail`, `get_my_preferences`, `get_personal_brief`, `query_interest_matches`, `get_curated_digest`, `list_favorites`) — plus 4 `@mcp.prompt()` templates. All MCP tools are zero-mutation and zero-LLM; admin `dfeed_` tokens on direct article endpoints (`browse_articles`, `search_articles`, `get_article`, `get_rag_context`, plus `/api/public/feed/articles*`) resolve to `resolve_all_visible_source_ids` (non-hidden platform sources excluding `user_rss_*`, without credential filtering), whereas cross-source intelligence, podcast transcript (`search_podcast_transcripts`), digest, event, and favorites tools additionally strip credentialed private sources (`external_ai_allowed_source_ids`), and ownerless `dsub_` tokens are narrowed to public non-credentialed sources across all entrypoints. 设置面板「MCP 接入 / Agent 技能包」的单一事实来源在 `frontend/src/utils/mcpTools.js`,由 `frontend/test/mcpTools.test.mjs` 与 `tests/test_docs_index.py` 双端对账(增删改 MCP 工具、Prompt 或参数签名必须同步更新)。

## 游客的阅读范围(issue #213)

游客的阅读范围 = 保留账号 `guest:shared` 的订阅行(镜像新账号默认订阅;`feed_service.resolve_subscribed_source_ids` 把访客身份映射过去,隐藏源照旧排除);游客没有 feed / MCP 令牌,不能订阅、改兴趣或签发公开分享(白名单外 403 `login_required`)。总闸开时站内链接「免登录可看」:未登录打开即以游客进入并打开那一篇,分享菜单随之只留站内链接(「复制链接 · 免登录可看」),公开链接区不出现——全站已免登录可读,单篇公开链接的「最小暴露 / 可撤销 / 会过期」不再有意义;总闸关时两档照旧,已发出的公开链接照常有效,整体退役见 issue #215;公开分享页在总闸开且访客没登录账号时页尾多一条「在哆啦美里继续逛逛」(先签游客会话,入口记 `share_page`)。
