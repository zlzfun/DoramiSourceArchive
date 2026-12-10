# MCP Server 2.0 与 Agent 技能包智能升级方案(issue #362)

> 状态:进行中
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

1. **零向量、服务端零额外 LLM / 付费调用**:全部工具仅做 SQLite / FTS5 读取投影(个人早报首版 ensure 为纯确定性选篇,标题本地化仅走已有缓存或既有受控逻辑;播客工具绝不触发音频下载、ASR 或 TTS),检索规划与总结由客户端 Agent 自身承担。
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

### Wave 1:MCP 基础修缮、检索引擎提质、只读注解与热点事件工具(第一批)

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

### Wave 2:「我关心的内容」智能层工具、播客原稿片段检索、MCP Prompts 与技能包 v2(第二批,待开工)

- 新增 `get_my_preferences`、`get_personal_brief`、`query_interest_matches`、`get_curated_digest`、`search_podcast_transcripts`、`list_favorites`;
- 注册 `@mcp.prompt()` 快捷交互提示词(`what_i_care_about`、`today_brief`、`hot_events`、`topic_deep_dive`);
- 重构技能包为渐进式取数幕僚技能,修复 Header 鉴权误索令牌问题,并提供免 Cookie 公开下载端点 `/api/public/skill/daily-brief` 以支持终端一行安装。

### Wave 3:「设置 → 接入集成」桌面/编码 Agent 零摩擦接入与对账守卫(第三批,待开工)

- 前端工具清单单一事实来源 + `frontend/test/mcpTools.test.mjs`(待建)自动对账守卫;
- 刚签发令牌会话态下的内联配置填充与 Claude Code / Codex / Cursor 一键 CLI 配置格式;
- 技能包多客户端目录与直装命令;隔离沙箱 Playwright 验证并交付用户目检。

## 5. 检视记录

*(待 Wave 1 实现完成后由 Codex 交叉检视并回填)*
