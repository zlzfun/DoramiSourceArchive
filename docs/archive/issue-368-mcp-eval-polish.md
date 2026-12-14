# MCP & Skill 实测调优方案：收藏夹多词并集检索、自定义兴趣按名兼容与工具提示词收敛(issue #368)

> 状态:归档(2026-12-14:基于 #362 本地 `deepseek-flash` × Streamable HTTP `/mcp` 8 场景双模端到端实测发现的四项优化一次性落地,开发版 3.72.0-alpha)
> 关联 Issue:[#368](https://github.com/zlzfun/DoramiSourceArchive/issues/368) · 前置 [#362](https://github.com/zlzfun/DoramiSourceArchive/issues/362)
> 实现方:Antigravity Gemini 4 Carbon High;检视方:Codex(`gpt-6.2-astra` `xhigh`)

## 1. 背景与实测归因

#362 合入 `main` 后,在隔离沙箱拷贝库(7,194 篇存量 + 8 大不可猜测真值场景)上以本地真实 `deepseek-flash` 模型连接 Streamable HTTP `/mcp`(`Authorization: Bearer dfeed_...`)执行了裸 MCP(`bare_mcp`)与 MCP + `dorami-daily-brief/SKILL.md`(`mcp_plus_skill`)共 18 轮会话的端到端实测(裸 MCP 94.0 / 100,MCP+Skill 97.6 / 100,零令牌索要、零越权泄漏)。实测暴露了 4 项确定性单测未覆盖的真实 Agent 交互摩擦点:

1. **P1 · `list_favorites` 缺多词并集参数与全量收藏基数回显**:
   - Q7(收藏夹检索「MoE 架构或 Prompt/Prefix 缓存优化」并按形态整理)是全部 8 题中唯一耗时 4 轮、触发 8–9 次重复调用的场景;
   - 根因:`list_favorites` 仅接受单字符串 `search`,无 `queries: list[str]` 中英并集参数;当模型首轮搜中文 `"缓存"` 而英文推文/播客标题写 `"Prefix Cache"` 时返回 `total: 0`,且响应未附带用户未过滤前的总收藏条数 `total_unfiltered`(实际仅 4 条),模型为防漏检被迫在后续轮次枚举 `"Prefix"` / `"Prompt"` / `"专家"` / `"KV Cache"` / `"Caching"` / `shape="podcast"`。
2. **P1 · `query_interest_matches` 的 `tag_codes` 误传自定义兴趣名致 0 命中**:
   - Q1-a(自定义兴趣刚建立、后台语义扫描尚未完成)中,裸 MCP 看到 `get_my_preferences` 返回 `custom_interests` 名称后,尝试将其传入 `query_interest_matches(tag_codes=[...])`;
   - 原实现在显式传 `tag_codes` 时仅解析规范 Taxonomy 标签并强制 `use_custom=False`,不仅把自定义兴趣名打入 `unmatched_tag_codes`,且未区分「已完成扫描确无命中」与「尚待后台语义核验」。
3. **P2 · `get_my_preferences` 首轮陪跑调用**:
   - Q3(全站热点事件榜)与 Q5(订阅播客特定技术词检索)中,模型首轮习惯性并发多调一次 `get_my_preferences()`,每次非个性化查询多占约 1,954 字符上下文。
4. **P2 · `get_personal_brief` 的 `not_started` 时间语义误读**:
   - Q2 中裸 MCP 读取昨日早报后,拿历史版内部时间戳推测今日早报预计出刊时刻。

## 2. 方案设计与红线

1. **`list_favorites` 多词并集、`total_unfiltered` 与可交付文本全覆盖**:
   - 新增可选参数 `queries: Optional[list[str]] = None`(紧随 `search`,上限 16 组 × 16 词,单串多词严格 `AND` 零命中时自动拆分子词并集回退);
   - 在 SQLite 连接注册确定性函数 `dorami_norm_cf` 与 `dorami_fav_searchable_cf`,经单 JSON 绑定参数 `json_each(:fav_groups_json)` + `instr` 匹配归一化标题、经 SHA-256 指纹核验的 `title_zh` / `social_zh`、可交付正文(`delivery_body`,对 `#41` `fulltext`/`partial` 受限论文仅检索公开摘要,彻底阻断全文与私有 `summary_zh` 的布尔探测)、已落库 AI 摘要及启用规范标签/别名(绑定变量恒为 1 个,严格兼容 `SQLITE_LIMIT_VARIABLE_NUMBER = 32`);
   - 返回体新增 `total_unfiltered`(严格在剔除隐藏源、未授权 `user_rss_*` 与含凭证私有源之后的全部可交付收藏总数,绝不泄露受限收藏存在性);
   - 同步更新 `frontend/src/utils/mcpTools.js` 对账清单、工具 docstring 与 `SKILL.md`(宽泛主题分类整理优先不传 `search`/`queries` 先调 `list_favorites(limit=100)` 拉取首批,并在 `next_skip` 非空时继续沿 `skip=next_skip` 翻至末页避免超页漏项;按词检索使用中英双语 `queries=[...]`)。
2. **`query_interest_matches` 自定义兴趣按名兼容与 `pending_custom_interests` 提示**:
   - 当 `tag_codes` 显式传入且 `include_custom=True` 时,若某项大小写不敏感精确匹配当前用户启用中的自定义兴趣 `name`,自动将该 `condition_id` 纳入查询(通过 `condition_ids` 严格隔离该用户其余未指定的自定义兴趣;规范标签解析 `_resolve_active_tags_for_tokens` 同步改为单 JSON 参数 `json_each` 以兼容 `SQLITE_LIMIT_VARIABLE_NUMBER = 32`)并从 `unmatched_tag_codes` 移除;`include_custom=False` 时保持纯规范标签语义;
   - 对目标启用自定义兴趣中在窗口内无任何已核验 `core` 命中的条件(保留 `min_score` SQL 预筛,仅对仍处于待决态的条件逐篇惰性补验、命中首篇有效 `core` 即短路排除非待办情形),精确区分「首次待扫/租约中/分页未耗尽/报错重试(`InterestMatchJobRecord`)」「存在 `deferred`/`partial` 未结语义页(`InterestSemanticScanRecord`)」「窗口内存在 `unknown` 或仅词法初筛未进语义的待决记录」与「已完成本轮扫描且无待处理页的正常零命中终态」,仅对真正未完成核验或语义未就绪的条件附加 `pending_custom_interests` 与 `custom_interest_hint`。
3. **提示词边界收敛(P2)**:
   - `get_my_preferences` docstring 与 `SKILL.md` 明确仅在个性化问题时调用,查全站热点、官方日报/周榜或明确关键词/播客检索时免前置调用;
   - `get_personal_brief` docstring、`not_started.fallback_hint` 与 `SKILL.md` 写明个人早报每日早晨定时自动编排,切勿据历史期次时间戳推测今日出刊时刻。
4. **不做**:不新增数据库表或迁移、不触发任何服务端 LLM 调用、不改变任何 HTTP REST / Archive Sync 契约。

## 3. 部署顺序与混版本兼容(硬规则 12)

- **零同步流与数据库改动**:无 Alembic 迁移,不触及 Archive Sync 任何流字段、枚举或导出范围;
- **双窗口兼容**:MCP 客户端连接时经标准 `tools/list` 动态发现 `list_favorites` 新增的可选参数 `queries`,新增响应键 `total_unfiltered` 与条件性 `pending_custom_interests` / `custom_interest_hint` 均为向后兼容增量键;新旧外网与内网任意顺序部署或回滚均互不影响。

## 4. 检视与验收记录

- **实现方**:Antigravity Gemini 4 Carbon High
- **检视方**:Codex(`gpt-6.2-astra` `xhigh`)
- **R1 检视(PR #369,基准 `0e4fc151`)**:提出 6 项发现(F1 P1,F2–F6 P2),全部接受并成批修复:
  - **F1(P1 · 已完成扫描零命中误报 `pending`)**:`run_match_cycle` 收尾保留任务行并将 `next_attempt_at` 推后 300s;修复为综合校验任务未启动(`next_attempt_at <= updated_at`)/持租约/未耗尽 `cursor`/`last_error`、窗口内 `InterestSemanticScanRecord` 的 `deferred`/`partial` 待决页及窗口内 `unknown`/纯词法 `mention` 待决匹配,已扫完零命中终态不再误报 `pending_custom_interests`,测试改为真实运行 `run_match_cycle` 校验;
  - **F2(P2 · `succeeded` 空 `analysis.summary` 时漏检 `extensions.summary_zh`)**:`_sqlite_fav_searchable_cf` 与 `_extract_ai_summary` 完全对齐回退链(`aa_summary` 为空时统一经 `delivery_metadata` 回退 `summary_zh`,同时继续封死 #41 私有缓存);
  - **F3(P2 · `_resolve_active_tags_for_tokens` 在 SQLite 32 变量上限下传入 ≥11 个 `tag_codes` 报 `too many SQL variables`)**:改为单 JSON 绑定参数 `json_each` 展开;
  - **F4(P2 · 收藏多词检索逐词重复调用 `dorami_fav_searchable_cf` 且 `total=0` 仍执行取页查询)**:SQL 内用 `WITH fav_doc(doc_cf) AS MATERIALIZED` 保证单查询每篇至多求值一次、单轮先查匹配 `(id, created_at)` 再仅对当页主键取文章并在 `total=0` / `skip>=total` 时跳过取页,配合请求级 `ContextVar` 按 `article_id` 复用归一化文本(50 篇收藏 × 16 组未命中查询由 1,600 次调用降至 50 次);
  - **F5(P2 · `min_score` 过滤后仍全量核验低分 `core` 候选)**:恢复 `cand_q` 上的 `min_score` SQL 预筛,仅对仍处于待决态的零返回条件按需逐篇补验并在命中首篇有效 `core` 时立即短路停止;
  - **F6(P2 · `limit=50` 称为「一次拉全」致超页收藏整理漏项)**:工具 docstring 与 `SKILL.md` 改为推荐首批 `limit=100` 并在 `next_skip` 非空时沿 `skip=next_skip` 翻至末页。
- **R2 复检(基准 `b79f6eae`)**:F2 / F3 / F6 通过;补齐 3 项细节收敛:① F1 可扫描文本判定改用全量 29 个 Unicode 空白码位 `func.trim(..., _SQL_WS_CHARS)` 与 worker `text.strip()` 完全对齐(覆盖仅含 `\n\t\r\u3000` 的空壳正文与空白逐字稿产物);② F5 `min_score` 惰性补验排除首轮已批量核验过的 `window_custom_aids`,消除高分过期指纹候选的二次逐篇重复查询;③ F4 请求级 `ContextVar` 缓存仅在单串多词可能触发 `AND → OR` 回退时启用,避免单词或多组查询无谓驻留长正文副本。
- **R3 终轮复检(基准 `064f81d3`)**:Codex(`gpt-6.2-astra` `xhigh`)逐项实测核验 F1 / F4 / F5 全部通过,给出门禁结论「**同意合入**」。
