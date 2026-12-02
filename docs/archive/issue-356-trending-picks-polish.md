# GitHub 本周精选(原 GitHub Trending 精读)体验与口径重构(issue #356)

> **归档于 2026-12-02(issue #356,开发版 3.70.5-alpha)**:现状以 `docs/architecture/analysis-and-briefs.md`、`src/services/trending_picks.py`、`src/services/generation_flows.py` 与 `tests/test_trending_picks.py` 为准,文中过程与数据为当时记录。
> 状态:已落地待发布(2026-12-01 立项并完成两轮实现、真实周榜 + 本地 DeepSeek 复测与 Codex 两轮检视闭环;2026-12-02 用户本地沙箱目检放行:「我看了，符合我的预期；我觉得没什么问题。」)。无迁移,同步流字段不变。
> 实现方:Antigravity(Gemini 4 Carbon);检视方:Codex(`gpt-6-astra`,只读,两轮首检 + 限定复检全部通过)。分支:`feat/issue-356-trending-picks-polish`。
> 关联:[issue #356](https://github.com/zlzfun/DoramiSourceArchive/issues/356);前序基线 [issue #72 归档方案](./issue-72-generation-flows.md)、架构说明 [`analysis-and-briefs.md`](../architecture/analysis-and-briefs.md)。

## 1. 背景与两轮验收发现

`issue #72`(PR #354 / #355)落地了生成流程外壳与首个新流程 `trending_picks`(产出系统源 `dorami_trending_picks`)。

### 1.1 首轮真实数据 + 真实模型补充验收暴露的问题
在基于真实 GitHub Trending 榜单与本地 DeepSeek API(`deepseek-flash` / `deepseek-v4-pro`)做补充验收时,暴露出以下问题:
1. **信息源仅含列表页一句话 `description`**,成稿退化为「简介直译 + 星数复读」,遇到空描述或口号式短描述仓库只能盲跳。
2. **依赖外部观察期日榜任务(`github_trending_daily`)**,未单配采集任务即空转,断采时还会把旧榜冠以今日日期发出,早间 UTC 日期还存在差一天的阅读错觉。
3. **选品偏向高知名度常青老项目**,热榜榜首新锐项目易被挤掉。
4. **正文排版扁平,「榜单其余」纯英文链接墙零信息量**,且 `extensions.items[].description` 误用 160 字模型跑飞截断导致半词硬切。

### 1.2 首轮沙箱目检后的用户反馈与二次拍板(2026-12-01)
用户在阅读器与管理面目检首轮样稿后提出三点产品与文案改进意见,并逐项拍板:
1. **栏目名与单期标题**:「GitHub Trending 精读 · YYYY-MM-DD」过于机械。拍板将栏目名与系统源展示名统一改为 **「GitHub 本周精选」**(内部 ID `dorami_trending_picks` / `trending_picks` 不变),每期文章标题由模型同次调用提炼 2–3 个代表性项目或技术方向生成**当期焦点标题**(缺失时由代码按头牌仓库短名确定性兜底)。
2. **周更节奏与直抓周榜**:日榜噪音偏大且需另配日榜采集任务。拍板改为**每周一定时生成(`30 9 * * mon`)**,运行流程时**直接实时抓取 `https://github.com/trending?since=weekly` 周榜**,开箱自给自足,按 ISO 周次(`YYYY-Www`)幂等(`github_trending_daily` 抓取器本身保留不动);管理台泳道 7 枚圆点按流程 `cadence` 自适应为「近 7 周结果」。
3. **消除「为什么值得看」生硬标签与 AI 腔**:去掉 `**为什么值得看**：` 分句小标题,每个入选仓库合写为**一段 80–110 字连贯平实的简体中文技术说明**,直陈做什么与具体工程机制,严禁评价套话。

## 2. 方案拍板与取舍

| 维度 | 决策 | 理由与实测依据 |
|---|---|---|
| 栏目身份与当期标题 | 系统源与流程展示名改为 **「GitHub 本周精选」**(内部 `source_id="dorami_trending_picks"`、`flow_id="trending_picks"`、`content_type="trending_picks"` 不变);每期 `ArticleRecord.title` 由同一次模型调用产出 14–32 字焦点标题,代码剥除误带的栏目名/感叹号并在缺失时以 `default_issue_title` 兜底 | 阅读器列表自带来源名与日期,标题点出当周硬核项目(如《Plannotator 评审层、Stitch 技能库与 AG-UI 协议》)信息密度显著更高,且保持存储与同步契约零迁移 |
| 取材与周次幂等 | 流程内部直接流式抓取 `https://github.com/trending?since=weekly`(2 MiB 上限 + 逐跳预检 HTTPS 443 域名白名单 + 15s 总超时),不再读取或依赖 `github_trending_daily` 表记录;默认定时 `30 9 * * mon`(APScheduler `CronTrigger` 数字 `1` 为周二,显式用 `mon` 消除歧义),条目 ID 按北京时间 ISO 周次命名 `trending_picks_YYYY-Www`——同周定时触发记 `skipped`(`本周已生成过一期`),手动触发就地覆盖当周记录(上游同步副本除外) | 消除「开启流程前还得去采集页另配观察期日榜任务」的隐性运维前置条件;周榜信噪比显著高于日榜;手动重跑覆盖同周 ID 避免一周落多篇 |
| 首屏 README 补抓 | 读榜阶段并发补抓候选仓库首屏 README 摘录:优先流式读取 `raw.githubusercontent.com/{repo}/HEAD/README.md`(及 `readme.md`,24 KiB 封顶),非 200 回退 `github.com/{repo}` 的 `article.markdown-body`;6 并发、单仓 `asyncio.timeout(6.0)`,C 层 `zlib` `max_length` 防压缩炸弹,清洗为 ≤ 650 字纯文本;单仓异常静默回退为空串 | 仍保持单次辅助模型调用(< ¥0.01/期),让模型拿到真实架构组件、命令与协议细节而非猜测列表页一句话简介 |
| 去 AI 腔单段文案与排版 | 移除 `**为什么值得看**：` 小标题;模型输出单段 `note`(80–110 字平实技术说明),严禁复读星数/语言、禁用裸 `$` 公式符、禁用「值得关注 / 适合…读者 / 切入点是 / 痛点 / 赋能 / 优质起点」等套话;正文渲染为采集时刻引述 + 分组带序号 `#### N. [owner/repo](url)` + `⭐ N（+M this week） · Lang` + 单段说明 + `### 榜单其余` 单行速览(渲染边界转义行内 Markdown/HTML/KaTeX 元字符) | 消除八股感与机器腔,卡片清爽耐读,落选仓库保留 5 秒扫读价值 |
| 泳道周期自适应与外链入口 | `Flow` 新增 `cadence: "daily" \| "weekly"`(`DAILY_BRIEF` 为 `daily`,`TRENDING_PICKS` 为 `weekly`);`describe()` 为周更流程生成近 7 个自然周(周一至周日)状态桶,前端圆点悬停显示「近 7 周结果」且当周产出后整周保持绿点;抽屉「取材」行支持 `external_link` 直达 GitHub 周榜页 | 符合 #72 遗留的「出现非日更流程时泛化近 7 日圆点」触发条件,且不新增任何说明文字类名(`explanatorySlots` 零增长) |

### 明确不做

- 不把补抓的 README 摘录落库或送入同步流(保持归档体积与同步载荷不变,README 仅作生成期瞬态上下文)。
- 不对「榜单其余」的仓库追加模型翻译调用(展示清洗后的简短英文原述)。
- 不动既有 `github_trending_daily` 抓取器与存量日榜记录(仅解除 `trending_picks` 对它的耦合)。

## 3. 部署顺序与混版本分析

- **数据库与迁移**:无 ORM 表结构改动,无 Alembic 迁移。由于 `3.70.5-alpha` 尚未正式发版(`v3.70.4` 为当前最新正式 tag),生产库尚无 `dorami_trending_picks` 存量源行,改 `system.toml` 的 `name` 在首次升级启动对账时即直接以「GitHub 本周精选」建行。
- **跨节点同步契约**:`source_id="dorami_trending_picks"`、`content_type="trending_picks"`、`ArticleRecord` 同步列与 `ANALYSIS_PAYLOAD_GENERATION` **均未改变**;条目的 `extensions.items[]` 同时写入 `note` 与同名 `summary` 键以保持向后兼容。
- **混版本表现**:
  - **新外网 + 旧内网(已含 #72)**:`trending_picks_YYYY-Www` 在 `articles` 同步流中作为普通主键字符串传输,正文为标准 GFM Markdown,旧内网阅读器与移动端原样展示动态标题与正文;若内网尚未升到含 #72 的版本,仍沿用 #72 既有前提(开启本流程前内网先升级)。
  - **旧外网 + 新内网**:新内网在检查上游同步围栏时同时检查 `trending_picks_YYYY-Www` 及当周 `[monday, sunday]` 内的任何 `dorami_trending_picks` 同步记录,即使过渡期存在按日命名的上游记录也一律记 `SKIP_UPSTREAM_PERIOD`,绝不覆写。

## 4. 改动范围

- `src/sources/catalog/system.toml`、`src/services/content_classification.py`、`src/models/content.py`:系统源展示名与简介更新为「GitHub 本周精选」,条目类型短标签更新为「精选」。
- `src/llm/prompts.py`:升级 `TRENDING_PICKS_SYSTEM_PROMPT`(一次调用产出 `title` + 单段平实 `note`,禁星数复读与 AI 套话)。
- `src/services/trending_picks.py`:新增 `parse_trending_html` / `fetch_weekly_trending`(实时周榜抓取)、ISO 周次幂等与手动就地覆盖、动态标题清洗与确定性兜底、`+N this week` 渲染、单段说明排版、README 首屏补抓与流式边界守卫。
- `src/services/generation_flows.py`:`Flow.cadence` 与 `_recent_buckets` 近 7 周状态桶、`external_link` 取材声明、周榜最近抓取时刻展示。
- `frontend/src/utils/generationFlows.js`、`GenerationFlowsTab.jsx`、`GenerationFlowDrawer.jsx`、`admin/adminUtils.js`:`dotsTitle` / `dotClass` 适配周更圆点,抽屉支持 `external_link` 外链按钮,AI 用量标签更新为「精选·挑选」。
- `tests/test_trending_picks.py`、`tests/test_generation_flows.py`、`tests/test_system_sources.py`、`frontend/test/generationFlows.test.mjs`:全套单测与反向变异守卫。
- 文档同波:`docs/README.md`、`docs/architecture/analysis-and-briefs.md`、`docs/architecture/code-map.md`、`docs/architecture/fetchers-and-sources.md`、`docs/decisions.md`、`docs/backlog.md`、`docs/version-history.md`。

## 5. 真实周榜与真实模型端到端验证(2026-12-01)

针对实时抓取的 `https://github.com/trending?since=weekly`(587 KiB HTML,15 个上榜仓库 + 并发拉取首屏 README)与本地真实配置的 DeepSeek API 端到端实测:

| 用例 | 配置 | 结局与耗时 | 实测结果 |
|---|---|---|---|
| 实时周榜默认配置 | `pick_count=6, ai_only=True` · `deepseek-flash` | `success` · 11.1s(含周榜 + 15 仓 README 并发抓取 + LLM + 落库) | 产出 `trending_picks_2026-W49`,动态标题《Plannotator 评审层、Stitch 技能库与 AG-UI 协议》;入选 5 个 AI 项目,每段 122–132 字平实技术说明,禁词扫描 **0 命中**,无 `为什么值得看`,热度行准确显示 `(+2,555 this week)` |
| 同周次定时重跑幂等 | `trigger="scheduled"`(同属 `2026-W49`) | `skipped` · < 0.01s(0 网络请求、0 LLM 调用) | 立即返回 `本周已生成过一期`,泳道「近 7 周结果」第 7 枚圆点保持绿点 |
| 实时周榜全品类扩选 | `pick_count=8, ai_only=False` · `deepseek-flash` | `success` · ~10.8s | 动态标题《plannotator 智能体审阅、Stitch 技能库与 FFmpeg 视频编辑技能》;入选 8 仓(`kajisho5/ffmpeg-skill` 写出 42 个工具契约与 MCP 接入细节,`alibaba/open-code-review` 写出确定性流水线 + Agent 混合架构与安全规则集),禁词扫描 **0 命中** |

## 6. 交叉检视记录(实现方 Gemini 4 Carbon;检视方 Codex `gpt-6-astra`)

### 首轮与复检(针对首轮打磨提交,2026-12-01)

- 首轮检出 0 条 P1、2 条 P2(`_read_bounded_bytes` 末块精确切片与 `gzip`/`deflate` `max_length` 解压上限、单仓 `asyncio.timeout` 硬上限)、1 条 P3(渲染边界 `_escape_markdown_inline` 与安全 URL 校验),复检补齐 `deflate` 的 RFC 1950 / raw 双格式兼容与恶意外域 200 测试桩,全部接受并在第二轮周榜抓取(`fetch_weekly_trending`)中完整沿用同一套流式限长、域名白名单与总超时守卫。

### 第二轮检视(针对周刊重构提交 `3db98f17`,2026-12-01)

结论:0 条 P1、3 条 P2。逐条核实复现后**全部接受**并成批修完:

| # | 严重度 | 意见 | 表态与修复 |
|---|---|---|---|
| 1 | P2 | `DEFAULT_CRON = "30 9 * * 1"` 经 `services/cron_expr.py` 传入 APScheduler `CronTrigger(day_of_week="1")` 时,`1` 表示**周二**而非周一(0=mon, 1=tue),单测只断言字符串未校下次触发日期 | **接受**。改为无歧义的 `"30 9 * * mon"`,并在 `test_config_defaults_and_validation` 中新增经 `parse_cron_expr` 计算 `get_next_fire_time` 落在周一 09:30(`weekday() == 0`)的真实触发断言及反向变异 |
| 2 | P2 | `httpx.AsyncClient(follow_redirects=True)` 会在发出重定向请求之后才检查最终 `resp.url.host`,若上游返回 `302 Location: http://127.0.0.1:8088/private` 则内网/本机地址已收到请求 | **接受**。客户端与请求级一律 `follow_redirects=False`,抽共用 `_stream_allowed_get` 在每一跳发请求前用 `_is_allowed_github_url` 预检 `https` 协议、白名单域名与默认 443 端口;补 `forbidden_hits == []`(禁止目标零请求触达)断言及反向变异 |
| 3 | P2 | `_read_bounded_bytes` 遇到多重压缩头(如 `Content-Encoding: gzip, gzip`)或非列举编码会落回 `response.aiter_bytes()` 触发 HTTPX 同步全量解压(113B 双重 gzip 可分配 ~25 MB) | **接受**。解析全部 `Content-Encoding` 头分段,凡多层编码或不在 `{"", "identity", "gzip", "x-gzip", "deflate"}` 内一律在读取前直接抛错拒绝,全程移除 `aiter_bytes()` 调用、统一走 `_iter_raw_chunks` + 受限 `zlib.decompressobj`;补双重 gzip 炸弹 `tracemalloc` 峰值与零读取断言及反向变异 |

- **限定范围复检(`dd114213`,2026-12-01)**:Codex 逐项复核上述 3 条 P2 修复并用内存探针独立验证实际触发日期(`2026-11-30 09:30` 周一)、禁止重定向目标零触达及双重压缩零读取,给出**限定范围复检通过**结论。
