# GitHub Trending 精读体验与口径打磨(issue #356)

> 状态:进行中(2026-12-01 立项并实现;真实日榜与真实模型对照验证见 §5;Codex R1 检视返修见 §6)
> 实现方:Antigravity(Gemini 4 Carbon);检视方:Codex(`gpt-6-astra`,只读)。分支:`feat/issue-356-trending-picks-polish`。
> 关联:[issue #356](https://github.com/zlzfun/DoramiSourceArchive/issues/356);前序基线 [issue #72 归档方案](../archive/issue-72-generation-flows.md)、架构说明 [`analysis-and-briefs.md`](../architecture/analysis-and-briefs.md)。

## 1. 背景与实测问题

`issue #72`(PR #354 / #355)落地了生成流程外壳与首个新流程 `trending_picks`(产出系统源 `dorami_trending_picks`)。在基于**真实 GitHub Trending 日榜数据**(今日实时抓取 `2026-12-01` 共 16 仓 + 本地库存量 `2026-07-23` / `2026-07-17`)与**本地 DeepSeek API**(`deepseek-flash` 与 `deepseek-v4-pro`)做补充验收时,工程链路运行稳定,但成稿可读性与边界口径暴露出 6 个具体问题:

1. **信息源仅含列表页一句话 `description`,成稿退化为「简介直译 + 星数复读」**
   - 仅将 `rank / repo / description / language / stars / stars_today` 喂给模型,且严令不超出给定文本。
   - 结果:`summary` 几乎是英文 `description` 的字面翻译;`why`(「为什么值得看」)因缺乏技术细节,普遍重复标题行已有的「今日新增 XXX 星」再拼行业套话(`deepseek-v4-pro` 6 条全部以 `今日新增 XXX 星` 起句);遇到无描述或口号式短描述的热门新仓(如 `anthropics/cwc-workshops`、`PrismML-Eng/Bonsai-demo`)只能盲跳。
2. **缺少日榜时效守卫,断采时会把陈旧日榜冠以今日日期发出**
   - `trending_picks` 只看「最新一条日榜 ID 有没有写过精读」,不看日榜距今多久。`github_trending_daily` 当前处于观察期(`incubating`),一旦漏采数日,触发生成会把多日前乃至数月前的旧榜写成 `GitHub Trending 精读 · <今日>`,正文仍带 `(+N today)`。
3. **早间 UTC 日期错位造成「旧榜充新刊」误解**
   - `GitHubTrendingDailyFetcher` 按 UTC 日期命名日榜标题(北京时间早 07:00 抓到的日榜标题为前一日 UTC 日期),09:30 生成的今日精读首行写 `> 选自 GitHub Trending 日榜 · <前一日>`,读者易误判延迟一天。
4. **选品偏向高知名度常青老项目,热榜榜首新锐项目易落选**
   - 提示词仅要求「按你认为的价值从高到低排列」,模型天然偏爱成熟大厂框架(如当日仅 `+143 today` 的 `openvino`),反而让同日热榜第 1 名(`+1,516 today` 的 `Claude-BugHunter`)在默认 6 条中连续落选。
5. **正文排版层级扁平,「榜单其余」纯英文链接墙信息量为零**
   - 入选仓库为三段无序号普通段落,多条连排缺少视觉锚点;半角括号与半角冒号紧贴中文(`⭐ 73,946(+681 today)`、`**为什么值得看**:`)。
   - 底部「榜单其余」把落选仓库拼成一长串 `owner/repo · owner/repo`,无语言、今日增星或简短说明。
6. **扩展字段 `extensions.items[].description` 被 160 字硬截断成半句话**
   - `validate_picks` 复用了针对模型跑飞保护的 `_clean_text`(`_TEXT_LIMIT = 160`)去截断原始 `description`,导致落库元数据出现英文半词或中文半句截断。

## 2. 方案拍板与取舍

| 维度 | 决策 | 理由与实测依据 |
|---|---|---|
| README 补抓方式 | **读榜阶段并发补抓候选仓库首屏 README 摘录**(单次 LLM 调用不变):优先流式读取 `raw.githubusercontent.com/{repo}/HEAD/README.md`(及 `readme.md`,上限 24 KiB),非 200 时回退 `github.com/{repo}` 的 `article.markdown-body`;6 并发、单仓超时 6s,清洗为 ≤ 650 字纯文本摘录;任何网络/解析异常**静默回退为空串** | 18 个真实上榜仓库实测命中率 18/18,总墙钟约 3.8s,离线环境 0.01s 快速回退;先补抓再单次调用模型,既能让空描述/短描述仓库参与公平选品,又不增加第二次 LLM 往返;输入 token 仅从 ~1.6k 增至 ~4.5k(`deepseek-flash` 单期仍 < ¥0.01) |
| 选品与写作准则 | ① 严禁在 `summary` / `why` 中复读标题行已展示的星数与编程语言;② `summary`(≤ 55 字)写清定位、解决的问题与核心形态/机制,`why`(≤ 65 字)结合 README 写出技术切入点、同类差异或具体适用场景;③ 选品优先关注**今日增星显著的新锐项目与切入点具体的工程工具/模型**,常青老牌基础库若无新动态靠后;④ 禁用 `$` 公式符号与内嵌 Markdown 链接 | 彻底消除星数复读与套话,保护阅读器 KaTeX 渲染不被裸 `$` 误触发,让热榜新锐黑马不再被常青老库挤掉 |
| 日榜时效守卫 | 新增 `MAX_RANKING_AGE_HOURS = 36`:未被消费的最新日榜若距今超过 36 小时,定时与手动运行均返回 `skipped`(`SKIP_STALE_TRENDING = "最新日榜已过期，请先运行日榜采集"`),`has_new_ranking` 为 `False`;泳道「取材」格在无其它跳过原因时显示 `<MM-DD HH:MM> · 已过期` 琥珀色提示 | 36h 既能容纳跨时区及每日采集抖动,又能拦住断采 2 天以上的陈旧榜单冒充今日新刊;已消费过的榜单在次日仍优先报 `没有新榜单` |
| 首行引述口径 | 有采集时刻时渲染为 `> 取材自 [GitHub Trending 日榜](url)（YYYY-MM-DD HH:MM 采集，共 N 个仓库）`,无采集时刻时回退原日榜标题 | GitHub Trending 本质是滚动 24h 快照,标注本地采集时刻既真实准确,又消除了 UTC 日期比北京时间少一天的阅读困惑 |
| 成稿排版与其余列表 | 入选仓库改为组内带序号 `#### N. [owner/repo](url)` + 独立热度语言行 `⭐ 73,946（+681 today） · Python` + `summary` + `**为什么值得看**：…`(全角括号与全角冒号);「榜单其余」改为无序列表 `- **[owner/repo](url)**（+N today · Lang）— 简短原述` | 零额外模型 token 成本,赋予入选条目清晰层级锚点,同时让落选的 8–10 个仓库具备 5 秒扫读价值 |
| 字段清洗拆分 | 模型输出保留 160 字安全截断(`_MODEL_TEXT_LIMIT = 160`);原始 `description` 独立使用词边界友好截断(`_DESCRIPTION_LIMIT = 500`) | 守住模型跑飞上限的同时,消除 `extensions.items[].description` 半句截断 |

### 明确不做

- 不把补抓的 README 摘录落库到 `github_trending_daily` 或 `extensions.items`(保持归档体积与同步载荷不变,README 仅作生成期瞬态上下文)。
- 不对「榜单其余」的仓库做额外 LLM 翻译(保持单次调用与确定性速度,其余列表展示清洗后的简短原述)。
- 不改生成流程的阶段定义(`("读榜", "挑选", "成稿")` 不变;README 补抓作为「读榜」阶段的子进度上报 `done/total`)、旋钮定义与 API 契约。

## 3. 部署顺序与混版本分析

- **数据库与迁移**:无模型字段改动,无 Alembic 迁移。
- **跨节点同步契约**:`dorami_trending_picks` 源行、`content_type="trending_picks"`、`extensions_json` 键集合(`report_date` / `items` / `picks_count` / `repo_count` / `trending_article_id` / `llm_model` / `generated_at`)与 `ANALYSIS_PAYLOAD_GENERATION` **均未改变**。
- **混版本表现**:
  - **新外网 + 旧内网(已含 #72)**:外网产出的精读正文为标准 GFM Markdown(`>`、`###`、`####`、`-`、`**`),旧内网阅读器与移动端原样渲染,无未知字段或新组件依赖。若内网尚未升到含 #72 的版本,仍沿用 #72 的既有部署前提(开启精读前内网先升级)。
  - **旧外网 + 新内网**:内网不跑公共生成流程,新内网照常展示同步来的旧版精读 Markdown,完全双向兼容。

## 4. 改动范围

- `src/llm/prompts.py`:升级 `TRENDING_PICKS_SYSTEM_PROMPT` 与范围规则文案。
- `src/services/trending_picks.py`:README 首屏并发补抓与清洗、36h 日榜时效守卫、模型文本与原始描述清洗拆分、`render_markdown` 排版与「榜单其余」速览升级。
- `src/services/generation_flows.py`:泳道「取材」格在最新日榜过期时透出 `已过期` 警示(`describe` 保留 `input_summary` 自带的 `warn`)。
- `tests/test_trending_picks.py`、`tests/test_generation_flows.py`:更新渲染断言,新增 README 补抓/清洗/失败降级、路径校验、36h 过期跳过、泳道过期提示、长描述不半词硬截断等用例,并做反向变异验证。
- 文档同波:`docs/README.md`、`docs/architecture/analysis-and-briefs.md`、`docs/decisions.md`、`docs/backlog.md`、`docs/version-history.md`。

## 5. 真实数据与真实模型复测记录(2026-12-01)

在同一份实时抓取的 `2026-12-01` 日榜(16 仓)、`2026-07-17` 含空/短描述日榜样本(14 仓)与 `2026-07-23` 过期存量日榜上,使用本地配置的 `deepseek-flash` 与 `deepseek-v4-pro` 端到端重跑:

| 用例 | 模型 | 结局与耗时 | 改造前 → 改造后关键变化 |
|---|---|---|---|
| 今日实时榜(`6 条 / 只看 AI`) | `deepseek-flash` | `success` · 7.03s(含 16 仓 README 并发拉取 ~3.1s,LLM 3.93s;5,074 tokens) | 0 条复读星数;热榜 #1 `Claude-BugHunter`(`+1,516 today`)入选,常青库 `openvino` 退回其余列表;`minimind` 写出原生 PyTorch + SFT/LoRA/DPO/GRPO 全链路而非口号翻译 |
| 今日实时榜(`8 条 / 全品类`) | `deepseek-flash` | `success` · 6.28s(LLM 2.95s;5,155 tokens) | 自动双分组(`AI 相关` 7 条 + `开发工具与项目` 1 条 `diagram-design`),其余 8 仓单行展示 `+N today · 语言 — 简述` |
| 今日实时榜(`6 条 / 只看 AI`) | `deepseek-v4-pro` | `success` · 11.20s(LLM 8.58s;5,062 tokens) | 改造前 6/6 条机械以 `今日新增 XXX 星` 起句且漏选 #1;改造后 0/6 复读星数,将 #1 `Claude-BugHunter` 排在首位并准确提炼 24 类漏洞与攻击矩阵 |
| 含空/短描述榜样本(`6 条 / 只看 AI`) | `deepseek-flash` | `success` · 7.51s(LLM 4.68s;4,246 tokens) | 原描述仅 `"Bonsai Demo"` 的 `PrismML-Eng/Bonsai-demo` 经 README 补抓准确写出 `Bonsai 2.5 27B GGUF/MLX` 本地工具调用演示;README 注明已停更的 `anthropics/cwc-workshops` 未被误选;`turbovec` 写出 2/4 比特量化与位平面检索细节 |
| 存量过期旧榜(`2026-07-23` 原时间戳) | `deepseek-flash` | `skipped` · 0.01s(0 LLM 调用) | 运行前泳道「取材」格即显示 `07-24 07:00 · 已过期`;手动触发立即返回 `最新日榜已过期，请先运行日榜采集`,不再把旧榜冠以今日日期发出 |

## 6. 交叉检视(实现方 Gemini 4 Carbon;检视方 Codex `gpt-6-astra`)

### 首轮(2026-12-01)

结论:0 条 P1、2 条 P2、1 条 P3。逐条核实代码后**全部接受**并成批修复:

| # | 严重度 | 意见 | 表态与修复 |
|---|---|---|---|
| 1 | P2 | `_read_bounded_bytes` 先整块追加再判长度,单大块或 gzip 解压流可突破 24 KiB / 256 KiB 上限(离线复现 1 MiB 原样带出) | **接受**。请求头显式声明 `Accept-Encoding: identity`;内存/原始流按 `chunk_size=min(8192, max_bytes)` 读取并以 `chunk[:remaining]` 精确切片;若服务端仍返回 `gzip`/`deflate`,经 `zlib.decompressobj` 传 `max_length=remaining` 在 C 层限制解压输出字节;顺带校验响应终态主机名在 `{raw.githubusercontent.com, github.com}` 白名单内。补单大块、跨界多块与 2 MiB gzip 流用例及反向变异 |
| 2 | P2 | `httpx` 的 6s timeout 只限制单次网络等待,多次回退或慢速滴流响应会突破「单仓超时 6s」承诺并拖住生成锁 | **接受**。在取得并发信号量后用 `asyncio.timeout(_README_TIMEOUT_SECONDS)` 包裹整仓 `_fetch_one_readme`,超时静默回退为空串。补慢速滴流取消确定性用例与反向变异 |
| 3 | P3 | 「榜单其余」直接插入原始 `description`,若含 `<T>`、`*`、反引号、`[link]`、`![img]` 或成对 `$`,会被阅读器解释为 HTML(静默丢失)、强调、图片或公式 | **接受**。`extensions.items[].description` 仍保留原始纯文本;在渲染边界新增 `_escape_markdown_inline` 转义行内 Markdown / HTML / KaTeX 元字符并校验 `http(s)` 链接形状。补特殊字符渲染与扩展字段保真用例及反向变异 |

### 复检(2026-12-01,限定对照 R1 清单,轮次收口)

结论:P2-2、P3-3 已落实,0 条 P1;指出 2 处小残余,均接受并成批修完,由新增单测与 12/12 反向变异守住:

| # | 复检指出的残余 | 处理 |
|---|---|---|
| 1 | `Content-Encoding: deflate` 固定用 `-zlib.MAX_WBITS`(仅认 raw deflate),遇到标准 RFC 1950 zlib 包装流会抛解压错并降级为空 | 改为先按 `zlib.MAX_WBITS` 解压,首块报 `zlib.error` 时自动切 `-zlib.MAX_WBITS` 兼容 raw deflate,全程保持 `max_length=remaining`;补齐两种 deflate 流单测与反向变异 |
| 2 | 重定向至 `evil.example.com` 的测试 handler 因路径不含原仓库名而走了 404,未能单独证明「非白名单主机返回 200 时仍被拒」 | 将 `request.url.host == "evil.example.com"` 提到 handler 首分支直接回 200 正文,并新增去掉主机白名单必败的反向变异 |



