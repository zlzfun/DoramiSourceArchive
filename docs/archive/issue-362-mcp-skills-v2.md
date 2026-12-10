# MCP Server 2.0 与 Agent 技能包智能升级方案(issue #362)

> 状态:归档(2026-12-10:Wave 1 PR #363、Wave 2 PR #364 已合入 main;Wave 3 前端接入与对账守卫实现完成待用户沙箱目检放行,开发版 3.72.0-alpha)
> 关联 Issue:[#362](https://github.com/zlzfun/DoramiSourceArchive/issues/362) · [#223](https://github.com/zlzfun/DoramiSourceArchive/issues/223)(事件层 wave 3 MCP 查询)
> 实现方:Antigravity Gemini 4 Carbon High;检视方:Codex(`gpt-6.2-astra` `xhigh`)

## 1. 背景与核心问题

哆啦美站内已在 v3.30–v3.71 建成完整智能层(显式兴趣 + #298 自定义语义兴趣、#343 自动个人早报、#178 双评分与内容类型、Taxonomy 规范标签、#121/#310 热点事件层、#248 播客逐字稿 FTS),但对外 MCP Server(`src/mcp_server.py`)与可下载技能包(`src/skill_templates/dorami-daily-brief/SKILL.md`)仍停留在早期「裸文章表」阶段:

1. **基础缺陷**:
   - `_browse_articles_impl` 在携带令牌(`source_ids is not None`)时 `elif source_id:` 为死分支,按来源过滤完全失效;且未订阅公开来源与「该来源近期无更新」无法区分;
   - `_list_sources_impl` 仅遍历 `source_catalog.preset_metadata()`,暴露了 `is_template` 内部抓取模板与隐藏源,漏掉播客源、系统生成源(`dorami_daily_brief` / `dorami_trending_picks`)及当前令牌用户的自定源,且 `SourceStateRecord` 误以 `fetcher_id` 为键;
   - `search_articles` / `get_rag_context` 仍调 `fts_search_ids` 并单纯按发布日期倒序截断,丢弃 `bm25` 相关性排序,不支持多词并集召回,`<3` 字符短词(如 `"AI"`、`"RL"`、`"豆包"`)漏召回,`get_rag_context` 仅硬截正文开头前 1500 字;
   - 全部只读工具未声明 `ToolAnnotations(readOnlyHint=True)`,导致桌面/编码 Agent 客户端每次调用频繁弹出权限确认框。
2. **智能层断联**:
   - 文章返回体不含已落库的 `title_zh`、AI 摘要(`ArticleAnalysisRecord.summary`)、双评分(`quality_score` / `content_value` / `primary_score`)、`kind` 与规范标签;
   - 外部 Agent 无法感知用户关注的兴趣与订阅清单,无法直取个人早报、跨公开源兴趣命中、全站热点事件榜、公共精选及播客已发布原稿片段;
   - 技能包一次性拉取 200 篇全文塞入客户端上下文,且误导已配置 Header 鉴权的 MCP 客户端向用户索要明文令牌。

## 2. 拍板决策与红线

1. **零向量、服务端零额外 LLM / 付费调用**:全部工具仅做 SQLite / FTS5 读取投影(`get_personal_brief` 100% 纯只读、绝不调用 `_ensure` 或触发标题本地化模型翻译;播客工具绝不触发音频下载、ASR 或 TTS),检索规划与总结由客户端 Agent 自身承担。
2. **作用域与安全单一咽喉**:
   - `browse_articles` / `search_articles` / `get_article` / `get_rag_context` 及 `/api/public/feed/articles` 保持严格订阅域契约不变(admin 令牌为全站公开可见源);
   - 新增的 `get_personal_brief` 与 `query_interest_matches` 对齐站内早报/兴趣透镜口径(允许覆盖全站公开可见源中的兴趣命中);
   - 所有入口统一剔除隐藏源(`reader_unavailable_source_ids`)与他人私有 `user_rss_*`,论文正文继续走 `delivery_body`(arXiv HTML 仅外发摘要,#41);
   - `dfeed_` 令牌保持 100% 纯只读。
3. **播客原稿暴露粒度**:仅检索已发布的 `publisher_transcript` / `normalized_transcript` 并返回受限命中片段窗口(单集最多 3 段 × 800 字)+ AI 速读,不开放整篇逐字稿全文裸导出。
4. **推广生态优先级**:优先服务桌面/编码 Agent(Claude Code / Claude Desktop / Cursor / Codex)。

## 3. 部署顺序与混版本兼容(硬规则 12)

1. **改了哪些跨节点契约**:
   - **零 Archive Sync 协议改动**:不新增、不修改任何同步流字段、枚举取值、导出范围或删除语义;消费的 `articles`、`article_analyses`、`taxonomy`、`events`、`podcast_text_*` 均已在既有同步流或本地投影内;
   - **下游消费方兼容**:不改动 `/api/public/feed/articles[.md|.xml]`、`/api/public/feed/events` 与公共日报 `extensions.items` 既有字段(内网神灯流水线、既有 RSS/脚本零影响);MCP `browse_articles` / `search_articles` 原有键全部保留,仅做增量扩展。
2. **双窗口行为**:
   - **「新外网 + 旧内网」**:外网 `/mcp` 先暴露新工具与增强参数,内网旧版 `/mcp` 仍维持旧 5 工具;MCP 客户端连接时通过标准 `tools/list` 动态发现该节点支持的工具与参数 schema,互不干扰;内网从新外网拉取 Archive Sync 数据完全无感。
   - **「旧外网 + 新内网」(或外网回滚)**:新内网读本地已同步的 `analyses` / `events` / `taxonomy` 正常提供 MCP 2.0 能力;需要注意的是 `event_rank_snapshots` 与 `image_insights` 本就不同步(既有契约 `docs/contracts/reader_subscription.md` 已载明两节点热点榜名次按各节点可见源独立计算),个人早报同样在各节点按本机已落地内容编排。若节点回滚至旧版,新增 HTTP 公开技能下载路径回 `404`,既有 `/api/skill/daily-brief` 与旧 5 个 MCP 工具原样可用。
3. **部署顺序要求**:无强先后依赖,外网按常规 tag 先上、内网随 `master` 同步升级即可。

## 4. 分波实施范围

### Wave 1:MCP 基础修缮、检索引擎提质、只读注解与热点事件工具(第一批,PR #363 已合入 `main` `2feaeeee`)

- 版本切开发版 `3.72.0-alpha`(`src/version.py` / `pyproject.toml` / `uv.lock`);
- **修复 `browse_articles` 的 `source_id` 失效缺陷**:将 `_browse_articles_impl` 的 `elif source_id:` 修正为并列过滤;当 MCP 调用指定了合法公开可见来源但不在当前令牌订阅集内时,返回结构化 `source_not_subscribed` 提示(不泄露隐藏源与他人私有 `user_rss_*`);
- **重构 `list_sources`**:对齐阅读器源目录口径——剔除 `is_template` 内部模板、隐藏源、退役墓碑与未订阅的临时源/私有源,纳入预设源、配置源(播客 / X / RSS)、系统生成源(`dorami_daily_brief` 预列、其余系统源有产出后列出),修正 `SourceStateRecord` 按主键 `source_id` 关联,并在携带有效令牌时标注 `subscribed: bool`、`shape` 与 `default_kind`;
- **升级检索与上下文组装(`search_articles` / `get_rag_context`)**:
  - 支持 `queries: Optional[list[str]]` 多词并集(`OR`)+ `fts_search_ranked`(`bm25` 相关性主序,单串多词严格 `AND` 零命中时自动回退子词并集按命中词数与 `bm25` 排序);
  - 接入 `build_search_components` 补齐 `<3` 字符短词(`"AI"`、`"RL"`、`"o3"`、`"豆包"`)在标题/规范标签/正文上的召回(标题与标签命中优先);
  - `get_rag_context` 注入已落库 AI 摘要、评分/标签元数据及命中关键词所在的邻文窗口;
- **文章载荷富化与筛选**:`browse_articles` / `search_articles` / `get_article` 批量附加 `source_name`、`title_zh`、`ai_summary`、`social_zh`、`quality_score`、`news_value`、`content_value`、`primary_score`、`kind`、`event_type`、`tags`,新增 `kind`、`tag_code`、`min_score`、`sort_by` 参数;
- **全面声明 `ToolAnnotations(readOnlyHint=True, ...)`** 并将 `MCP_TOOLS_MANIFEST` 收敛至 `src/mcp_server.py` 单点导出,补齐与 `FastMCP.list_tools()` 的对账单测;
- **热点事件上云(推进 #223)**:新增 `get_hot_events` 与 `get_event_detail`(仅认 `dfeed_` 个人聚合令牌,复用 `services/event_board.read_board` / `read_event` 并接入 `token_delivery_usage` 计量)。

### Wave 2:「我关心的内容」智能层工具、播客原稿片段检索、MCP Prompts 与技能包 v2(第二批,PR #364 已合入 `main` `17821bbf`)

- 修复 `services/article_time.py` 小写 `'z'` RFC 3339 时间戳归一化(Wave 1 R4 观察项收口);
- 新增 6 个纯只读智能工具(MCP 工具总数扩至 13 个,全部 `async` + `run_in_threadpool` + `_READONLY_ANNOTATIONS` + 前置参数/NUL 校验 + 含凭证私有源 `external_ai_allowed_source_ids` 统一剥离 + `token_delivery_usage` 计量):
  - `get_my_preferences`(`dfeed_`):真实订阅清单(不含隐藏源、退役源与含凭证私有源,不透出 feed URL)、规范兴趣标签、自定义语义兴趣及今日个人早报就绪状态;
  - `get_personal_brief`(`dfeed_`):100% 纯只读读取指定日期已落库的个人早报(不触发 `_ensure` 与标题翻译;未生成时返回 `not_started` + `latest_available_date` + `fallback_hint`),支持按中文板块名或 `SelectionLane` 通道名过滤,并彻底剥离含凭证私有源条目/关联来源/待就绪来源与自定义兴趣回执计数;
  - `query_interest_matches`(`dfeed_`):跨全站公开可见源 + 本人非凭证自定源联合召回规范兴趣标签(`public_interest_predicate`,相关度 ≥ 0.8;支持显式传 `tag_codes` 代码/名称/别名)与当前有效自定义语义兴趣命中(`custom_interests.current_matches` + `safe_evidence`);
  - `get_curated_digest`(`dfeed_`):免单独订阅直取 `daily_brief`(公共日报)或 `trending_picks`(GitHub 本周精选)最新期或指定 `YYYY-MM-DD` / `YYYY-Www` / 文章 ID 期次;
  - `search_podcast_transcripts`(`dfeed_` / `dsub_`):仅检索订阅域内已发布的 `publisher_transcript` / `normalized_transcript` 分块(最多 16 词组轮询合并,未建索引前纯只读免写锁),单集最多返回 3 段 ≤ 800 字精确片段窗口 + AI 速读,零音频下载与零付费 ASR/TTS;
  - `list_favorites`(`dfeed_`):按收藏时间倒序浏览/检索个人收藏夹(对管理员与普通用户一律无条件排除隐藏源、未授权 `user_rss_*` 与含凭证私有源),支持 `shape`、`source_id`、短词增强 `search` 与分页;
- 注册 4 个 `@mcp.prompt()` 快捷交互提示词(`what_i_care_about`、`today_brief`、`hot_events`、`topic_deep_dive`)并导出 `MCP_PROMPTS_MANIFEST`;
- 重构技能包 `src/skill_templates/dorami-daily-brief/SKILL.md` 为涵盖 13 个 MCP 2.0 工具的渐进式取数情报技能(明确禁止在 MCP 已由 Header 鉴权时盲目向用户索要明文令牌),并新增免 Cookie 公开下载端点 `GET /api/public/skill/daily-brief`(纳入 `READER_API_PREFIXES`,在 `role=collector` 下返回 403)。

### Wave 3:「设置 → 接入集成」桌面/编码 Agent 零摩擦接入与对账守卫(第三批,本批完成)

- 新增前端单一事实来源 `frontend/src/utils/mcpTools.js` + 源码对账测试 `frontend/test/mcpTools.test.mjs`(配 4 项反向突变自检)与 `LIGHT_TESTS` 运行时对账测试 `tests/test_docs_index.py`(对照真实 `FastMCP` / `TestClient` 核验 13 个工具、4 个 Prompt、必填/可选参数顺序、只读注解、单一鉴权解析器、双路径计量、`GROUP_MCP` 归组、匿名 GET 公开技能包路由与读者面禁用架构词守卫);
- `SettingsModal.jsx` 单点维护带会话代次(`epoch`)、签发版本(`issueSeq`)与账号归属的 `sessionToken` 状态机,并通过 `projectVisibleSessionToken` 在渲染期同步按当前 `open` 与 `username` 屏蔽旧明文(消除 `useEffect` 执行前的单帧串号窗口);
- `McpAccessSection.jsx` 提供 `Claude CLI`(`claude mcp add --scope user`)、`.mcp.json`(主框恒写 `Bearer ${DORAMI_TOKEN}` 防入库泄密 + 次框 `export`)、`Cursor`、`Codex`(纯无令牌 TOML 主框 + `export` 次框)、`OpenCode`、`URL`(Claude Desktop 自定义连接器 + 请求头)六档切换,区分状态读取失败与服务已停止且仅在确认有效端点后开放复制,按取数范围分组渲染全部 13 个工具与 4 个快捷提示词(首列 `196px` 防长名断词,精确说明管理员 `dfeed_` 文章直取与凭据过滤工具的边界);
- `SkillSection.jsx` 按钮与子 Shell `mktemp + EXIT trap` 安装命令统一按 `API_BASE_URL` 构造公开端点 `${apiRoot}/public/skill/daily-brief`(兼容同源 `/api`、跨源 API 与自定义网关前缀 `/gateway`),支持 `Claude Code`(`~/.claude/skills/`)、`Codex`(`~/.codex/skills/`)、`Cursor`(`~/.cursor/skills/`)三档切换;同步更新 `docs-site/features/integrations.md` 与 `set-skill.png` 截图。

## 5. 检视记录

### Wave 1 · R1(`codex exec` `gpt-6.2-astra` `xhigh`,基线 `09d282f0` → `601fca97`,0 P0 / 3 P1 / 9 P2 / 4 P3)

16 条意见逐条核实后全部接受并批量修复:

- **F1(P1,论文全文速读私有缓存隔离)**:`_extract_ai_summary` 在缺少 `ArticleAnalysisRecord.summary` 回退 `extensions.summary_zh` 时统一经 `delivery_metadata(record)` 清洗,防止 `fulltext` / `partial` 论文的读者全文速读私有缓存外流(#41);覆盖浏览、搜索、详情、RAG 与 HTTP `vector/search` 五个入口回归。
- **F2 + F7(P1/P2,HTTP 单订阅 `vector/search` 隐藏源与既有契约兼容)**:`api/routers/subscriptions.py` 在显式订阅集合上减去 `reader_unavailable_source_ids`(全被隐藏时保持 `[]` 返回零条而不放大为公共全库),并显式指定 `sort_by="recent"`、`cap_top_k=False` 及 `top_k <= 0 -> []`,100% 保持既有对外 HTTP 排序与条数契约。
- **F3(P1,停用账户与孤儿令牌拦截)**:`resolve_feed_token_identity` 与 `token_usage.token_is_live` 统一内连接 `UserRecord` 并校验 `UserRecord.is_active == True`,停用账户与孤儿令牌均拒绝放行(此前已留账的停用/删号令牌记入 `rejected`)。
- **F4 + F5 + F6 + F10 + F12(P2,检索作用域下推、SQL 排序截断、短词分级与事件循环卸载)**:`_fts_hit_records` 将订阅域/日期/类型/标签/评分谓词、排序与 `LIMIT` 完整下推到 SQL(单词组单条语句直出 Top-K `id`;多词组与作用域内 `AND`→`OR` 子词回退走 `UNION ALL` + `GROUP BY rid` SQL 聚合排序后 `LIMIT`),彻底消除 5,000 全局预截断漏召回、大 `IN (...)` 绑定变量风险与事件循环 Python 全量排序;`hit_counts` 仅对完整满足组内长短词的文章累计,纯短词按 `标题(1) > 规范标签/别名(2) > 正文(3)` 分级;`_batch_load_intelligence` 改调 `friendly_source_names(..., session=session)` 单次批量取名,全部 7 个注册工具统一改为 `async` + `run_in_threadpool` 执行。
- **F8(P2,`list_sources` 真实订阅关系与退役源剔除)**:新增 `resolve_explicit_subscribed_sources_by_token`,目录层只读真实订阅集合(管理员零订阅时全部 `subscribed=False`,不拿全库检索权限冒充已订阅,也不回流未订阅临时源),并按 MCP 无退订界面的约定无条件剔除 `retired_at` / `tombstone_ids`。
- **F9 + F16(P2/P3,前置参数/NUL 校验与不计成功调用)**:在来源提示与交付计量前统一拦截 NUL 空字符、非法 `kind`/`sort_by` 及超限词组/分词/标签数,参数错误直接返回且不落成功调用账。
- **F11(P2,空订阅域零哨兵)**:空订阅域 `source_ids=[]` 直接短路返回 `[]`,移除 `__none__` 字符串哨兵碰撞可能。
- **F13(P3,评分与类型 SQL 空白修剪)**:`content_classification.kind_expr` 对 `content_kind`/`content_genre`、`mcp_server._primary_score_expr` 对 `content_type` 在与 Python 相同的判定点执行 `func.trim`,消除存量带空白文本的 SQL/Python 主分偏差。
- **F14(P3,`get_rag_context` 严格字符预算)**:首块、AI 摘要与块间 `context_separator` 统一纳入 `max_chars` 剩余预算裁剪,并按实际写入块数计量。
- **F15(P3,纯日期上界末秒精度)**:`YYYY-MM-DD` 纯日期上界统一改为严格小于次日零点(`< next_day`),兼容带毫秒或时区后缀的当日末秒时间戳。

### Wave 1 · R2(`codex exec` `gpt-6.2-astra` `xhigh`,复检 `601fca97..c25626b3`,11/16 通过、3 项 P1 全关闭,补齐余下 5 项边界)

- **F6(P2,多分支大来源集绑定变量上限)**:将 `source_ids` 过滤统一改为单 JSON 绑定参数 + SQLite `json_each` 子查询(`_source_ids_filter_clause`),使 16 词组 × 2,500+ 来源的 SQLite 位置参数总数压至 `< 1,000`(远低于 32,766 上限)。
- **F13(P3,Unicode 空白修剪全覆盖)**:`UNICODE_WHITESPACE` 涵盖 Python `str.isspace()` 全部 29 个 Unicode 空白字符(含全角空格 `\u3000` 与不换行空格 `\u00a0`),SQL `func.trim` 与 Python `.strip()` 100% 等价。
- **F14(P3,`<200` 字符预算与零/负预算语义)**:移除 `max(..., 200)` 隐式抬升——`max_chars < 0` 前置校验报错且不落成功账;`max_chars == 0` 返回空串(`items=0`);`1 <= max_chars < 200` 严格按传入预算裁剪。
- **F15(P3,跨时区完整时间戳微秒级等价时刻与 `9999-12-31` 防溢出)**:完整时间戳上下界在 SQLite 连接上幂等注册确定性函数 `dorami_utc_iso`(与查询边界共用同一 `parse_article_time` 6 位微秒 UTC 归一化,`23:00:00.123789+08:00 == 15:00:00.123789Z` 零舍入误差,`23:00:00.123400+08:00 > 15:00:00.123000Z` 严格排除,R3 微秒复检补齐),纯日期 `9999-12-31` 捕获 `OverflowError` 改用 `< '9999-12-31~'`。
- **F16(P3,HTTP `vector/search` 非法参数 400 与零成功计量)**:`api/routers/subscriptions.py` 在检索与 `meter_call` 前调用 `_validate_search_params`,含 NUL 或超限分词时直接抛 `HTTP 400` 且不记成功调用。

### Wave 1 · R3 / R4(`codex exec` `gpt-6.2-astra` `xhigh`,终审结论:**同意合入**)

- R3 确认 `F6`(16 词组 × 2,500 来源仅 336 个绑定参数)、`F13`、`F14`、`F16` 全部关闭,指出 `F15` 毫秒截断在微秒级边界存在 400μs 误差;提交 `15c82fd5` 升级为 6 位微秒 `dorami_utc_iso` 后 R4 复检通过、同意合入(非阻塞观察项:`services/article_time.py` 仅转换大写 `Z` 未处理小写 `z`,记观察期)。

### Wave 2 · R1(`codex exec` `gpt-6.2-astra` `xhigh`,基线 `2feaeeee` → `fc73a628`,0 P0 / 5 P1 / 10 P2 / 2 P3)

17 条意见逐条核实后全部接受并批量修复:

- **F1(P1,个人早报冻结版实时三重权限过滤)**:`_get_personal_brief_impl` 在过滤含凭证源(`_external_ai_allowed_sources_batch`)之外,同步施加 `reader_unavailable_source_ids`(出刊后被隐藏的源)与 `unauthorized_user_source_ids`(读者已退订/停用的 `user_rss_*`),全量裁剪 `expected_source_ids`、`due_source_ids`、重算后的 `readiness.sources` / `readiness.analysis`、正文 `items` 及 `related_sources`;剥离发生时连续重排 `position`(`0..N-1`)、移除 `breaking.source_count` 并置 `selection_stats = None`,避免出刊后隐藏或退订的来源在早报出口残留。
- **F2(P1,#41 受限交付论文自定义兴趣引文隔离)**:新增 `_sanitize_mcp_interest_evidence`,在 `query_interest_matches` 与 `get_personal_brief`(`interest_matches` + `interest_evidence`)双出口将 `safe_evidence` 引文按 `delivery_body(article)` + 标题二次校验;落在读者面全文 HTML 提取区但不在允许外发摘要内的句子一律剔除,全空时回退 `redaction="evidence_unavailable"`。
- **F3(P1,停用/删号账户的单订阅 `dsub_` 拦截)**:`token_usage.token_is_live`、`resolve_subscription_by_token`、`resolve_token_identity`、`resolve_explicit_subscribed_sources_by_token`、`resolve_subscription_sources_by_token` 及内置 `_default_*` 兜底统一对 `ReaderSubscriptionRecord.owner_username` 外连接校验 `UserRecord`(`owner_username == ""` 历史无归属令牌放行公开源;有归属令牌要求账户存在、`is_active == True` 且 `role != "guest"`),并在 `source_not_subscribed` 提示分支前优先拦截停用令牌记入 `rejected`。
- **F4(P1,公共日报成员来源实时可见性重投影)**:新增 `_project_mcp_daily_brief`,按当前 `reader_unavailable_source_ids` 核验 `daily_brief` 扩展元数据中的 `items`、`merged_ids`/`extra_sources`、附录 `included_article_ids` 与 `content_recommendations`;当任一收录来源出刊后被隐藏时,过滤不可见条目并用 `daily_brief._render_brief_markdown` 确定性重渲染 Markdown 正文与收录/分类计数(`edition`、`summary`、`recent_editions` 同步更新);缺少结构化归属的旧版日报在存在隐藏非系统源时安全省略 `content`(`omitted_unattributed_legacy=True`)。
- **F5 + F9 + F12 + F15(P1/P2/P3,播客原稿检索 100% 纯只读与召回/窗口加固)**:从 `src/mcp_server.py` 彻底移除 `podcast_qa._ensure_indexes`,消除冷启动/过期索引下 `BEGIN IMMEDIATE` 写锁与写表副作用(`PRAGMA query_only=ON` 与外部持写锁场景全程零阻塞返回):已就绪分块经 `json_each` 关联 `ArticleRecord` 并将日期上下界下推至 `LIMIT` 之前(消除 `>500` 集窗口漏召回,F9);未建索引或分块过期的已发布原稿走有界内存只读扫描 `_mcp_search_cold_podcast_publications_readonly`(F5);补齐严格日期格式/上下界顺序校验与小写 `t`/`z` 归一化(F12);`_extract_podcast_snippets` 改为在等长 `normalize_for_search(chunk_text)` 上定位命中词并向后裁剪左边界,保证排版连字符(`U+2011` 等)不漏片段且多片段严格 0 字符重叠(F15)。
- **F6(P2,公开技能包下载 `Host` 白名单与可信反代基址)**:`ServerConfig` 新增 `public_base_url` / `allowed_hosts`(`DORAMI_PUBLIC_BASE_URL` / `DORAMI_ALLOWED_HOSTS`),`proxy_headers.derive_public_base_url` 优先取权威配置基址,其次仅在可信反代对端采信 `X-Forwarded-Host` / `X-Forwarded-Port` / `X-Forwarded-Proto`(保留非默认端口),严格校验 RFC 3986 `host[:port]` 语法与 `allowed_hosts`(畸形或不在白名单直接 `HTTP 400`),并在 `SKILL.md` 命令模板中支持 `${DORAMI_BASE_URL:-{BASE_URL}}` 覆盖。
- **F7 + F8(P2,URL 自定源名称脱敏与平台凭证源存在性隔离)**:`_safe_mcp_source_name` / `_safe_mcp_source_names`(非静态源单次查 `source_configs`)将未填自定名称(`cfg.name == cfg.url`)的自定源统一脱敏为纯主机名(同步替换早报 `selection_reason` 中的原始 URL,F7);`_list_sources_impl` 过滤 `source_is_credentialed` 配置源,防止未订阅提示分支泄露无 `user_rss_` 前缀的平台凭证源存在性(F8)。
- **F10 + F14(P2,低绑定变量上限兼容与兴趣近期排序)**:`custom_interests.{evidence_assets,current_matches}`、`source_naming._config_source_names`、`_mcp_content_shape_condition` 与批量源元数据预取统一改走单参数 `json_each`(SQLite 变量上限设为 32 时百源查询照常通过),且 `query_interest_matches` 先在 SQL 按日期/来源/评分预筛候选文章 ID(F10);`recent` 排序与 `score` 并列决胜统一改用 `func.dorami_utc_iso(publish_date).desc()` 并追加 `now + 5min` 上界拦截未来异常日期霸榜(F14)。
- **F11(P2,布尔冒充数值拦截与超大 `skip` 防溢出)**:全部 `@mcp.tool` 数值/布尔入参切换为严格类型(`StrictInt` / `StrictBool` / `_McpFloat`),拒绝 `True`/`False` 冒充整数或浮点数(零成功调用入账);`skip` 增加 SQLite 有符号 64 位上界校验防止 `OverflowError`。
- **F13(P2,`trending_picks` 历史按日 ID 兼容与 `9999-12-31` 防溢出)**:`_safe_trending_week_bounds` 捕获极值日期溢出,并在按 `YYYY-Www` 未命中周刊 ID 时回退匹配该 ISO 周区间内的旧版按日 `trending_picks_YYYY-MM-DD` 记录。
- **F16 + F17(P3,跨连续空版定位可读早报与历史日期 Prompt 定界)**:`_latest_ready_brief_date` 在 SQL 层排除空偏好版面并循环翻页,跨任意数量连续空版仍能定位最近可读日期(F16);`today_brief` 在传入历史日期时改为调用定界到该日的 `browse_articles` 与 `get_curated_digest`,不再混入滚动 `query_interest_matches` 或今日 24h `get_hot_events`(F17)。

### Wave 2 · R2(`codex exec` `gpt-6.2-astra` `xhigh`,复检 `fc73a628..f3bf3db8`,8/17 关闭、补齐余下 9 项边界)

- **F3(P1,历史无归属 `dsub_` 全入口收窄公开源)**:新增 `feed_service.effective_dsub_source_ids` 与 `_narrow_ownerless_dsub_scope`,将 `owner_username == ""` 的历史单订阅令牌在共享范围解析层及 HTTP 单订阅交付/检索层统一收窄为允许外发的公开非凭证源(剥离全部 `user_rss_*` 与含凭证源),消除 `browse_articles` / `get_article` / `search_articles` / `list_sources` 的无归属令牌私有源访问口。
- **F4(P1,公共日报扩展白名单、空 `items=[]` 历史版保护与往期 `article_id`/`meta` 对齐)**:`_build_public_daily_brief_extensions` 仅按公开白名单字段构造 `extensions`(彻底杜绝 `translation_zh` / `summary_zh` 等缓存带出已隐藏成员译文);`items=[]` 且无可核对成员 ID 但携带非空正文的历史版统一归入 `omitted_unattributed_legacy=True` 省略正文;`recent_editions` 按 `list_periods` 真实键名(`article_id` / `meta`)复用同一次投影更新计数。
- **F6(P1,IPv6 zone ID 拦截、Shell 单引号字面量与 Uvicorn `ProxyHeadersMiddleware` 端口保留)**:`parse_strict_authority` 显式拒绝 `%`(含 IPv6 zone ID `scope_id`)与一切 Shell 元字符并校验 `_SAFE_ORIGIN_RE`,`SKILL.md` 改为单引号字面量 `DEFAULT_DORAMI_BASE='{BASE_URL}'`;`derive_public_base_url` 兼容 `ProxyHeadersMiddleware` 采信 `X-Forwarded-For` 改写 `scope["client"] = (ip, 0)` 后的可信反代判定,完整保留 `X-Forwarded-Port: 8443`。
- **F1 + F7(P2,重大事件 `selection_reason` 来源数与 `snapshot.selection_reason` 内嵌 URL 清洗、分区过滤后 `position` 重排)**:同时清洗顶层与 `snapshot.selection_reason` 中的内嵌 feed URL 并在来源裁切后移除冻结的「N 家来源同时报道，」计数子句;`position` 连续重排(`0..N-1`)移至 `section` 过滤之后。
- **F9(P2,冷/过期播客原稿分批只读扫描)**:`_mcp_search_cold_podcast_publications_readonly` 改为以 64 篇为批次循环扫描并释放非命中文本对象,峰值内存有界且超过 64 篇同日冷原稿不漏召回。
- **F10(P2,主分与内容类型表达式单参数化)**:在 SQLite 连接上注册确定性函数 `dorami_item_kind` 与 `dorami_primary_score`(共享单 JSON 绑定参数 `mcp_source_kinds_json`),消除 `kind_expr` 数百个 `IN` 绑定变量重复展开,`SQLITE_LIMIT_VARIABLE_NUMBER=32` 下 `min_score` + `sort_by="score"` + `kind` 全链路通过。
- **F12(P2,极值日期上下界防溢出)**:`article_time.parse_article_time` 与 `_parse_strict_date_bound` 捕获时区换算 `OverflowError`(`0001-01-01` 下界安全夹紧,`9999-12-31T23:59:59-05:00` 超界偏移返回参数校验错误且零成功入账)。
- **F13(P2,`trending_picks` 周刊精确匹配优先于同周旧按日回退)**:期次查询按「精确 ID → 精确日期 → 规范周 ID → 周区间回退」四级优先级排序,同周并存时 `YYYY-Www` 稳定命中周刊记录。

### Wave 2 · R3(`codex exec` `gpt-6.2-astra` `xhigh`,复检 `f3bf3db8..a616d44f`,5/9 关闭、收口余下 4 项边界)

- **F6(P1,Uvicorn 原生 HTTPS 直连对端信任判定)**:移除 `skill_router.derive_public_base_url` 中按 `scheme == "https"` 推断反代受信的分支(Uvicorn 原生 TLS 直连同样产生 `scheme="https"` 且无 `tls` 扩展),仅认原始直连对端白名单或 `ProxyHeadersMiddleware` 验证可信对端后改写的 `(xff_ip, 0)` 端口标志,并在 `main.py` 同步接入 `forwarded_allow_ips()`。
- **F7(P2,含右括号路径的 feed URL 完整脱敏)**:`_EMBEDDED_URL_RE` 不再将 `)` 视为硬截断符,由 `_sanitize_embedded_urls_in_label` 按前置未闭合 `(` 数剥离外层包裹括号,确保 `feeds(v2)/...` 及路径内含 `)` 的自定源 URL 不残留路径或查询参数。
- **F9(P2,多词组播客冷热原稿池按下标严格对齐)**:`_mcp_search_cold_podcast_publications_readonly` 固定返回与 `terms` 等长的一一对应列表(保留空词组占位 `[]`),消除多词组冷热轮询合并时的下标错位。
- **F10(P2,短词检索与标签过滤单 JSON 参数化)**:将短词匹配、`tier` 分级及 `_tag_filter_condition` 全部收敛为 `json_each` 单 JSON 数组绑定参数 + 原生 `LIKE sw.value ESCAPE '\'`,兼具零逐行 UDF 开销与常数级绑定变量数,`SQLITE_LIMIT_VARIABLE_NUMBER=32` + 122 订阅源下带 `query="AI"` + `kind` + `tag_code` + `min_score` + `sort_by="score"` 全链路通过。

### Wave 2 · R4 / R5(`codex exec` `gpt-6.2-astra` `xhigh`,终审结论:**同意合入**)

- **F7(P2,路径内嵌中文括号/引号的 feed URL 平衡定界扫描)**:R4 确认 `F6`、`F9`、`F10`(单条 SQL 绑定参数峰值降至 14)全部关闭,并将 `_sanitize_embedded_urls_in_label` 升级为配对定界平衡扫描器(跟踪 `「」`/`『』`/`（）`/`【】`/`《》`/`〈〉` 嵌套深度与外层 `()` 未闭合层数),同时在 `_get_personal_brief_impl` 先按快照原始 URL 源名做精确替换;提交 `f70f2750` 后 R5 实测确认两层 `selection_reason` 逐字收敛为 `来自订阅源「feed.example」的更新`,同意合入。

### Wave 3 · R1(`codex exec` `gpt-6.2-astra` `xhigh`,基线 `17821bbf` → `dfb5819a`,0 P0 / 3 P1 / 8 P2 / 4 P3)

15 条意见逐条核实后全部接受并批量修复:

- **F1 + F4 + F5(P1/P2,设置柜明文令牌单点状态机、迟到回写拦截与跨页隐藏/失败保护)**:移除 `FeedTokenSection` 本地明文与显示副本,改由 `SettingsModal` 唯一持有带会话代次(`epoch`)与 `username` 的 `sessionToken` 状态机(`createEmptySessionTokenState` / `resetSessionTokenState` / `applyIssuedSessionToken` / `setSessionTokenRevealed` / `reconcileSessionTokenWithServer`),弹窗关闭或切换账号即递增 `epoch` 丢弃在途签发响应(F1);跨分区共享 `revealed` 态,隐藏时 `McpAccessSection` 屏上仅渲染脱敏预览而复制按钮复制完整可用配置(F4);状态重读失败(`loadFailed`)无条件进入 `unknown` 重试态禁止跳过确认直接轮换,且服务端 `token_preview` 因他处轮换变化时同步清空缓存旧明文(F5)。
- **F2 + F12(P1/P3,带凭据自定源交付边界与管理员范围文案统一)**:`McpAccessSection` 折叠说明改按真实账号角色 `adminScope` 分支(管理员切阅读器界面时与范围签一致),并连同 `docs-site/features/integrations.md` 如实区分「本人订阅文章接口返回本人已订阅的全部可见源(含本人订阅的自定源)」与「个人偏好/早报/兴趣/收藏、播客原稿及全站热点/精选自动剔除隐藏源与带私有凭据源」;`reader-distribution.md` 明确拆列 1 个可选令牌目录工具、5 个订阅域工具与 7 个 `dfeed_` 专属工具。
- **F3 + F7 + F8(P1/P2,客户端配置规范与入库泄密防护)**:`MCP_CLIENT_FORMATS` 拆分为 6 档精确格式——`Claude CLI` 显式加 `--scope user` 写入本机用户级配置;`项目 .mcp.json`(`claude_project`)主框恒定输出 `Bearer ${DORAMI_TOKEN}` 绝不写入个人真令牌(防入库提交泄密,环境变量命令由次框独立复制,F3);`Cursor` 单独成档(移除不兼容该 JSON 的 `Cline` / `Windsurf` / `Claude Desktop` 标签,`Claude Desktop` 自定义连接器归入带 Bearer 凭据次框的 `URL` 档,F7);`Codex` 主框仅输出不含明文注释的纯 TOML(并校验 URL 不含换行或控制字符),`export DORAMI_TOKEN=...` 拆至独立可复制次框(F8)。
- **F6 + F9 + F10(P2,可靠端点推导、`API_BASE_URL` 跨源技能下载与 `mktemp` 防串包)**:新增 `resolveApiRoot` 与 `resolveMcpEndpointUrl`,在 `/api/mcp/status` 尚未返回前禁用配置复制且回退地址由 `API_BASE_URL` + 当前站点 origin 推导(不再盲退到 `127.0.0.1:8088`,F6);`SkillSection` 按钮下载与终端命令统一走 `buildSkillDownloadUrl(API_BASE_URL, origin)` 兼容同源代理与跨源 API 部署(F10),终端安装命令改用子 Shell `mktemp -t dorami-skill.XXXXXX` + `EXIT` trap 清理避免并发 `/tmp` 串包(F9)。
- **F11(P2,前后端双端实质契约对账守卫)**:`frontend/test/mcpTools.test.mjs` 新增对 `_READONLY_ANNOTATIONS` 四项布尔真值、每工具唯一鉴权解析器、`ok=False`/`True` 双路径计量、`token_usage.channel_group` 的 `GROUP_MCP("mcp")` 返回分支、`@router.get("/api/public/skill/daily-brief")` HTTP 方法及 JSX 全文禁词的解析与反向突变自检;同时在 `LIGHT_TESTS` 包含的 `tests/test_docs_index.py` 新增 `test_frontend_mcp_tools_manifest_matches_live_fastmcp_and_metering` 对照真实运行的 `FastMCP.list_tools()` / `list_prompts()` schema 与匿名 HTTP `GET`(及 `POST -> 405`)核验。
- **F13 + F14 + F15(P3,工具说明精确化、无障碍 `aria-pressed` 与手册截图同步)**:`get_article` 写明「可交付正文(受限论文返回摘要)」,`today_brief` 区分今日早报与历史定界日报(F13);移除 `SkillSection` 目录行重复的客户端胶囊并为两处 `.mini-seg-btn` 补齐 `aria-pressed`(F14);在隔离沙箱实测后同步更新 `docs-site/features/images/set-skill.png` 截图与归档记录(F15)。

### Wave 3 · R2(`codex exec` `gpt-6.2-astra` `xhigh`,复检 `dfb5819a..1d320260`,8/15 关闭、收口余下 7 项边界与文档对齐)

- **F1(P1,渲染期同步账号/开关屏蔽消除单帧串号窗口)**:新增 `projectVisibleSessionToken(sessionToken, { isOpen, currentUsername })`,在 `SettingsModal` 渲染期同步校验 `open` 与 `username` 归属——同一打开弹窗从 Alice 切到 Bob 或关闭弹窗的第一帧 React 提交即对子组件返回空令牌态,不再等待被动 `useEffect` 下一轮提交才擦除,并在 `mcpTools.test.mjs` 补齐真实 `SettingsModal` React 提交序列测试。
- **F2(P1,管理员 `dfeed_` 文章直取与凭据过滤工具的范围区分)**:将管理员「订阅检索与播客」范围签改为「全站可见平台来源」,并在 `McpAccessSection.jsx` 折叠说明、`docs-site/features/integrations.md` 及 `docs/architecture/reader-distribution.md` 中如实说明:管理员 `dfeed_` 在文章浏览/搜索/单篇/上下文接口对应 `resolve_all_visible_source_ids`(全站未隐藏平台来源、排除 `user_rss_*`,不按凭据属性二次过滤),而 `search_podcast_transcripts` 与跨源智能/精编/热点/收藏夹工具则额外剔除带私有凭据的来源。
- **F5(P2,连续轮换时旧状态 GET 迟到防护)**:`sessionToken` 增加单调递增的 `issueSeq`,并在 `FeedTokenSection` 为状态查询维护 `statusReqSeqRef` 请求序号——轮换发起与成功时立即作废早先在途的 `fetchFeedToken()`,且 `reconcileSessionTokenWithServer` 严格核对 `{ reqEpoch, reqIssueSeq, currentUsername }`,杜绝第一次轮换的迟到状态响应清掉第二次轮换刚签发的有效明文。
- **F6(P2,区分 MCP 状态读取失败与服务已停止)**:`McpAccessSection` 独立维护 `statusLoadFailed`(配「读取失败 + 重试」),请求失败不再伪装成 `{ enabled: false, url: null }` 的「已停止」态;新增 `isConfirmedMcpEndpoint(status?.url)`,仅在后端返回有效端点后才启用配置与端点复制按钮。
- **F10(P2,自定义非 `/api` 结尾网关前缀下载路径对齐)**:`buildSkillDownloadUrl` 对齐 `api.js` 与 `feedEndpoints.js` 约定,直接在 `resolveApiRoot` 后拼接 `/public/skill/daily-brief`,消除 `API_BASE_URL=/gateway` 时多拼一层 `/api` 的问题。
- **F12 + F15(P3,手册单订阅 `dsub_` 适用工具说明与归档记录校准)**:`docs-site/features/integrations.md` 补齐 7 个 `dfeed_` 专属工具、1 个可选令牌目录工具与 5 个兼容 `dsub_` 的「订阅检索与播客」工具分类说明(F12);修正本文 §4 六档客户端配置与 §5 `tests/test_docs_index.py` 测试落点描述(F15)。

### Wave 3 · R3(`codex exec` `gpt-6.2-astra` `xhigh`,复检 `1d320260..60859124`,5/7 关闭、收口余下 2 项状态与 URL 校验边界)

- **F5(P2,轮换期间切分区不丢新令牌 & 换号后旧轮换响应不打断新账号状态加载)**:`FeedTokenSection.handleRotate` 在 `onSuccess` 中先将签发结果上交父组件 `onTokenIssued`(由 `SettingsModal` 按 `openRef`/`usernameRef`/`epoch` 裁决,确保同一会话切到「MCP 接入」导致子组件卸载后仍能收到新令牌),再通过 `isSameOwner()`(`mountedRef` + `epoch` + `username`)门控子组件本地 `setFeedToken`、`setRotating`、`statusReqSeqRef` 递增与后续 `fetchFeedToken()`,并在 `username` 变化时重置本地状态;补齐两个场景的 `SettingsModal` + `FeedTokenSection` 集成单测。
- **F6(P2,确认端点严格校验绝对 HTTP(S) URL)**:`isConfirmedMcpEndpoint` 升级为校验 `http://` 或 `https://` 绝对 URL 且经 `new URL` 解析具有非空 `hostname`、不含空白与控制字符,拒绝 `'not a URL'`、`'/mcp'`、`'ftp://example.org/mcp'` 等无效串开放配置复制。

### Wave 3 · R4(`codex exec` `gpt-6.2-astra` `xhigh`,复检 `60859124..db4c1fa5`,收口跨分区重返单飞轮换与原始串 `Cc` 控制字符校验)

- **F5(P2,父组件跨分区持有轮换单飞锁与 `rotateId` 严格对号)**:将 `rotateFeedToken` 调用与 `rotating` / `activeRotateId` 状态提升至 `SettingsModal` 跨分区单点持有(`beginSessionTokenRotation` / `finishSessionTokenRotation` + `rotateGuardRef`),同一会话一次仅允许一个在途轮换请求——切到「MCP 接入」再切回「聚合接口」时保持 `rotating=true` 禁用重复发起,且 `applyIssuedSessionToken` 严格校验 `payload.rotateId === base.activeRotateId` 杜绝旧响应迟到覆盖新令牌。
- **F6(P2,原始端点字符串免 `trim()` 空白与全量 Unicode `Cc` 控制字符校验)**:`isConfirmedMcpEndpoint` 直接在原始字符串上拦截任何空白字符与 Unicode `\p{Cc}` 控制字符(覆盖前导空格、末尾换行及 `U+0085` 等 C1 控制字符),`sanitizeMcpUrl` 同步对齐 `\p{Cc}`。

### Wave 3 · R5 / R6(`codex exec` `gpt-6.2-astra` `xhigh`,终审结论:**同意合入**)

- **F5(P2,状态机强制 `rotateId` 正整数对号)**:`applyIssuedSessionToken` 与 `finishSessionTokenRotation` 均强制要求传入正整数 `rotateId` 且与在途 `activeRotateId`(`rotating === true`)严格相等,拒绝缺号调用覆盖既有明文或提前解除轮换锁,并移除 `SettingsModal` 未使用的 `onTokenIssued` 旁路回调。
- **F6(P3,`sanitizeMcpUrl` 原串前置校验)**:移除 `sanitizeMcpUrl` 的前置 `trim()`,使直接调用 `buildMcpClientBundle` 时对前导空格、末尾换行与 `\p{Cc}` 同样立即抛出异常;提交 `c71c9026` 后 R6 复检确认 `F1`–`F15` 全量闭环、18/18 单测通过,同意合入(待当前会话用户沙箱目检放行后合入 `main`)。
