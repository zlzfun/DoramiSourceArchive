# 归档:已完结的方案与执行记录

> 这里是**冷存**:计划已落地或被取代的文档,保留供追溯来龙去脉(为什么这样设计、当时否决了什么)。
> **不要依据本目录判断现状**——现势以 `CLAUDE.md` 架构简报与代码为准;耐久规范已回流至
> `docs/frontend/conventions.md` / `docs/sources/curation_policy.md` 等活跃文档。
> 按「故事」分组索引;文内常含 ☐/☑ 进度符,均为当时状态。

## 正文三处显示错误(2026-12,issue #375)

- [issue-375-reader-text.md](./issue-375-reader-text.md) — 正文里金额的 `$` 被排成公式、英文链接断在词中间、阅读时长偏大:单个 `$` 的配对规则与语料对比(§1)、链接断行(§2)、时长口径(§3)、有意接受的边界(§4)、自测与两轮检视(§5 / §6)。

## 列表选中指示器错位(2026-12,issue #373)

- [issue-373-list-indicator.md](./issue-373-list-indicator.md) — 从早报打开文章时中栏选中底偏下、切过标题:根因与逐像素对数(行带 `content-visibility: auto`,指示器在列表刚挂上时按占位高度量位,行真正排版既不改 DOM 也不改外壳尺寸;§1)、修法(盯各宿主直接子元素的尺寸,整批首次回报当场重摆、其余推到下一帧,卸载后不再补摆;§2)、同类盘点(九个宿主同一路径,listFlip 记 backlog;§3)、为什么分两种时机(WebKit 的 ResizeObserver loop 对照;§4)、有意接受的边界(§5)、自测与两轮检视(§6)。

## 个人早报海报头条字重统一与慢网字体分片防跳(2026-12,issue #367)

- [issue-367-brief-font-stability.md](./issue-367-brief-font-stability.md) — 外网 `1 Mbps` 小带宽下个人早报字体逐片变化与 `DisplayTitle` / `useTitleFit` 收尾折行跳排的三重根因诊断(§1)、四视图真字形样页拍板(`.bp-title` `900 → 600` + `300ms` 短预算门控与超时锁定回退栈;§2)、双方向回滚与旧 HTML 零 404 兼容设计(§3)、实现清单(99 条互不重叠的 `dorami-serif-600.css`、85 段真实 `cmap` 西文衬线覆盖表、单调选择代次 `choiceEpoch` 与 `projectReadyBriefEdition` 在途补译保护;§4),以及 Codex(`gpt-6.2-astra`)五轮协商式交叉检视闭环记录(§5)。

## 双窗口事件归并与事件链回溯(2026-12,issue #366,拆出 #370)

- [issue-366-event-story-window.md](./issue-366-event-story-window.md) — GPT-6.3 Astra 发布周期暴露的四项缺口取证(§1)、零迁移双窗口事件归并与故事线根指针设计(窗口 1 首见 48h + 发布双时钟弹性 72h 区分反应汇编与一手深度评测,窗口 2 六十天历史锚点窗单次调用三态裁决迟到复述吸收 vs 新标题后续建事;§2–§3.1)、事件读取侧 `story.origin_*` 与 `followups[].{publishers,members}` 契约扩展及管理员合并无环维护(§3.2)、公共日报近 60 天已报事件跨日确定性抑制与个人早报历史 `closed` 复述拦截 + `origin_event` 可见性复核(§3.3–§3.4)、用户沙箱目检收敛后的事件详情统一时间线与早报回溯设计(回撤日报前序锚点与阅读窗「事件脉络」并单独立 #370;§4)、Archive Sync `events` 流跨页补链与混版本部署顺序(§5),以及 Codex(`gpt-6-astra`)三轮交叉检视闭环记录(§6)。

## MCP Server 2.0 与 Agent 技能包智能升级(2026-12,issue #362 / #368,关联 #223)

- [issue-368-mcp-eval-polish.md](./issue-368-mcp-eval-polish.md) — 基于本地 `deepseek-flash` × Streamable HTTP `/mcp` 8 场景双模端到端实测的四项交互调优:`list_favorites` 新增 `queries` 多词中英并集(单参数 `json_each` + 确定性 `dorami_fav_searchable_cf` 覆盖经指纹核验的 `title_zh`/`social_zh` 与 AI 摘要、阻断 `#41` 全文布尔探测)及剔除隐藏/凭据源后的 `total_unfiltered` 基数回显;`query_interest_matches` 支持 `tag_codes` 精确匹配用户启用中的自定义兴趣名称(按 `condition_ids` 隔离)并在待语义核验时返回 `pending_custom_interests` 兜底提示;收敛 `get_my_preferences` / `get_personal_brief` 与 `dorami-daily-brief/SKILL.md` 指引并同步 `mcpTools.js` 对账清单。
- [issue-362-mcp-skills-v2.md](./issue-362-mcp-skills-v2.md) — 对外 MCP Server 与可下载技能包面向桌面/编码 Agent(Claude Code / Claude Desktop / Cursor / Codex)的三批闭环升级:背景与旧版 5 工具断代诊断(§1)、拍板红线(100% 纯只读与零付费副作用、订阅域与早报/兴趣透镜双层权限边界、播客已发布原稿 ≤3×800 字片段粒度;§2)、混版本零同步流影响分析(§3)、三批落地(Wave 1 PR #363 基础修缮 + `bm25`/多词并集/短词补召回 + 双评分/摘要/标签投影 + `readOnlyHint` + 热点事件工具;Wave 2 PR #364 个人偏好/纯只读早报/跨公开源兴趣命中/公共精编/播客原稿片段/收藏夹/4 个 MCP Prompts/免 Cookie 公开技能包下载与 v2 模板;Wave 3 设置柜父组件会话代次校验的明文令牌自动填充、`Claude CLI` 与六档桌面/编码 Agent 配置、13 工具按范围分组 + 源码与运行时双重对账守卫与多客户端技能安装命令;§4),以及三批 Codex(`gpt-6.2-astra` `xhigh`)协商式交叉检视记录(§5)。

## 外网跨境与小带宽接入加速(2026-12,issue #358)

- [issue-358-cross-border-acceleration.md](./issue-358-cross-border-acceleration.md) — 零新购服务器、零付费 CDN 约束下外网新加坡节点的大陆接入提速三波闭环:现网双路径分段实测与 1 Mbps 出口限速归因(§1)、双窗口混版本防线(同步媒体/音频 identity 保护 `Content-Length` + 衍生图 `/api/runtime` 能力协商防 1 年 `immutable` 缓存污染;§2)、Wave P0 `v3.70.6`(构建期 `.gz` 旁文件 + `gzip_static` + `/assets/` 长缓存 + 双跳 SSE/MCP 流式透传,4 路核心包 `7.945s → 1.216s`)、Wave P1 `v3.70.7`(`dorami-serif-v2.css` 跨字重交错 `-47.3%`、撤除 +5s 无条件 Markdown 预拉、早报与详情单飞去重、`SettingsModal` 与桌面/移动双壳按需分包,4 路核心包 `224.9 KB / 922.2ms`,较基线快 `8.62×`)、Wave P2(`variant=reader-v1` 独立 `derived/` 有界 WebP 衍生图与单线程后台队列 + 详情页 `run_in_threadpool` 单 `Session` 与非播客查询裁剪;§3),以及方案与逐波 Codex(`gpt-6.2-astra` `xhigh`)交叉检视记录(§4)。

## 生成流程:公共日报成为多个流程之一(2026-11–12,issue #72 / #356)

- [issue-356-trending-picks-polish.md](./issue-356-trending-picks-polish.md) — 原「GitHub Trending 精读」补充验收与用户目检后的周刊化重构:改名「GitHub 本周精选」并拟当期动态焦点标题、默认每周一 `30 9 * * mon` 直接实时抓取 GitHub Trending 周榜并按 ISO 周次幂等(解除对观察期日榜任务的依赖)、首屏 README 并发补抓、移除「为什么值得看」与 AI 套话的单段平实技术说明、泳道 `cadence=weekly` 近 7 周圆点自适应与外链入口(§1–§5),以及 Codex 两轮检视闭环(§6)。
- [issue-72-generation-flows.md](./issue-72-generation-flows.md) — 管理台「AI 日报」改成「生成流程」,第一个新流程是 GitHub Trending 精读:与 issue 正文的对账(§3)、概念(§4)、第一批——系统源从一个变成名单与「不回流」(§5)、第二批——外壳认的东西、端点、调度与存储、日报怎么接进来、精读、界面(§6)、部署顺序与混版本(打开精读之前内网先升级;§7)、拍板的十二项(§10)、不做(并行流程的画法、运行历史表、日报在接了上游的节点上重写同步来的一期;§11)、两批的检视往返(§13)、实施记录与跨版本实测结果表(§14)。样页在 [`design/issue-72-product-registry/`](../design/issue-72-product-registry/README.md)。

## 推送绑定:登记过的推送是源的一种获取方式(2026-11,issue #344)

- [issue-344-push-binding.md](./issue-344-push-binding.md) — 收录令牌只能往它绑定的源推、未登记的推送拒收,有权限的令牌可以自己登记来源:起因(推进来的内容读者看不到、令牌不分源;§1)、抓取与推送是源的两种获取方式(§2)、推送绑定单独一张表与合集源的结构性认法(§3)、入口规则(§4)、登记与绑定、管理面界面(§5)、读者面那一行(§6)、部署顺序与混版本(每个有本机令牌的节点升级后要先绑定来源;§7)、令牌自己登记来源(权限、待列入、409 的 `bound`、每日上限、地址校验;§8)、拍板项与不做(§9、§10)、Codex 检视(§11)、实施记录与目检返修(§12)。样页 [`design/issue-344-push-binding/`](../design/issue-344-push-binding/README.md)。

## 「优先显示中文」与推文入库即译(2026-11,issue #349)

- [issue-349-prefer-chinese.md](./issue-349-prefer-chinese.md) — 中文偏好从标题扩到推文、新推文入库后自动翻译:拍板三项(入库即译 / 中文替换原文 / 开关文案;§2)、挂在写入层的预译待办与各入库方式(§3.1–§3.2)、派发 / 预算 / 门控(§3.3)、列表带回译文(§3.4)、前端的单一判定与搜索例外(§4)、部署顺序与混版本(含节点间同步;§5)、成本(§6)、没做的(含存量不回填;§7)、检视与目检记录(§9)。

## 个人早报全自动编排(2026-11,issue #343)

- [issue-343-brief-auto-refresh.md](./issue-343-brief-auto-refresh.md) — 今天的早报由系统自动换版、读者面不留重编入口:问题与现状(08:30 编排早于同步,读者不手动重编就全天看旧内容;§1、§3)、三种触发(新内容落地 / 兴趣或订阅改动 / 生成失败;§4.1–§4.3)、被换下的版本不进往期(§4.4)、读者面的轮询与「正在编排」、换版动效、等待时长从约一分钟压到十来秒(§4.5、§9)、消费方盘点与混版本(§5、§6)、两批各两轮 Codex 检视(§10)、实现与实测(§11)。

## 社交流「显示更多」点了没有展开(2026-11,issue #346)

- [issue-346-social-more-toggle.md](./issue-346-social-more-toggle.md) — 部分推文的「显示更多」是空转的按钮:根因与实测(按钮按字数、截断按行数;§1)、修法(字数只管进不进折叠态,按钮与手机壳末行渐隐跟着量出来的截断走;§2)、同类盘点(长按预览卡一并修,条目摘要行尾渐隐记 backlog;§3)、尺寸变化为什么推到下一帧再量(WebKit 的 ResizeObserver 报错与对照实验;§4)、有意接受的边界(§5)。

## 收录推送:推文结构的保真与补全(2026-11,issue #341)

- [issue-341-ingest-social-fidelity.md](./issue-341-ingest-social-fidelity.md) — 推送来的推文缺引用帖、原帖与配图:实测与三处原因(统一收录入口时载荷收窄、未识别字段静默丢弃、同一条再来一律按重复;§1)、载荷的两种给法与不落库的部分(§3)、回执 `warnings`(§3.4)、同一条再次到达的两条补全规则(§4)、被否的做法(§5)、部署顺序与混版本(§6)、没做的(§7)。

## 预算类用例去计时竞争(2026-11,issue #339)

- [issue-339-budget-tests-deterministic.md](./issue-339-budget-tests-deterministic.md) — 早报标题翻译与图片解读各有一条「短预算」用例在 CI 上偶发失败:归因(该在预算内完成的那一半在窗口里做真实读写;注入延迟复现出与 CI 相同的失败形态;§1)、方案(译完的那条不让出事件循环、真实发布器另成一条只断言不随取消落点变化的结果、取图挪到预算窗口之外、挂住的调用由事件放行;§3)、两组反向对照(§4)、被否方案(调大预算 / 拨快事件循环时钟 / 改产品代码;§5)。

## 精品导读语音:等回执锁不占线程(2026-11,issue #334)

- [issue-334-tts-receipt-queue.md](./issue-334-tts-receipt-queue.md) — 13 期导读同一分钟到期,各占一个共享线程等回执锁,2 核机器的 6 个线程被占满,后台任务停摆 17 分钟:取证(§1)、根因(任务数无上限、等锁在线程里、合成全程持锁、线程池很小;§2)、方案(同进程先在协程层排队、轮次到线程结束才交还、导读流程不自己把提供方调用搬进线程;§3)、有意不做(§5)。

## 每日备份的空间判定与重试间隔(2026-11,issue #330)

- [issue-330-backup-space-preflight.md](./issue-330-backup-space-preflight.md) — 外网余盘比备份门槛少 0.3GB,每日备份每轮先拷 2GB 再失败、十分钟一轮,15 小时写盘 132GB 而日志里没有一行:取证(§1)、三个根因(空间拷完才判、固定十分钟重试、失败不写日志;§2)、方案(拷贝前按钉住的快照算清待暂存量、连续失败间隔翻倍到 6 小时封顶、失败与成功写日志;§3)、回滚时新状态键被忽略(§4)、有意不做(§5)。

## 精品导读语音的回执缓存(2026-11,issue #326)

- [issue-326-tts-receipt-eviction.md](./issue-326-tts-receipt-eviction.md) — 回执目录 980MB / 上限 1GB、14 期导读停在「回执缓存不足」:取证(§1)、两个根因(归档只压不删、已解除占用的预留仍算在途;§2)、方案(在途的新判定、容量不足时从旧到新逐出已有成品的音频、合成不动自己的分段、逐出留标记且备份认标记、逐出后同稿再出音频改用成品、管理面缺口按可逐出量折算;§3)、与 #268 / #322 口径的关系(§4)、回滚对每日备份的影响(§5)、有意不做(§6)、检视记录(§8)。

## 源音频校验:声明大小与判定记忆(2026-11,issue #323)

- [issue-323-source-media-cap.md](./issue-323-source-media-cap.md) — 外网 40 期节目被误判「音频过大」、21 期「过长」的单集每天被完整下载一遍:取证(§1)、两个根因(订阅源声明的大小被当成下载硬上限、确定性判定按天重做;§2)、方案(下载上限用配置值且声明值只作预留参考、校验这一步记住量过的事实而 landing 层不动;§3)、部署与上线后预期(含新增的付费转写;§4)、有意不做(§5)、检视中从「landing 记忆」改形为「校验层记忆」的来龙去脉(§7)。

## 精品导读语音的预留泄漏与预算等待(2026-11,issue #322)

- [issue-322-tts-reservations.md](./issue-322-tts-reservations.md) — 外网导读语音自 11-14 起全部报「月度预算已满」而真实花费只有预算的三分之一:取证(§1)、三个根因(预留泄漏、泄漏的预留跨月占预算、预算满即终态;§2)、方案(从未发出的预留解除占用且行保留、再合成时重新计价、月度预算等待重试、旧终态再拉起一次;§3)、与 #268 / #178 既有口径的关系(§4)、部署与上线后预期(§5)、有意不做(§6)。

## 播客处理的内存与读盘根治(2026-11,issue #318)

- [issue-318-podcast-memory-io.md](./issue-318-podcast-memory-io.md) — 外网后端进程长期占 3.4GB、磁盘等待 7×24 小时 50% 以上的排查与根治:现象与取证(§1)、三个根因与一条 SQLite 事实「只取小列不等于不读大文本」(§2)、PR-1 读路径瘦身(热度查询只取小列 + 只多不少的日期粗筛、候选巡检的转写尾部元数据缓存与降频、回执回收、interval 宽限;§3)、PR-2 租约路径与去重(认领后立刻建 attempt、重活纳入续租保护、连续失租有界退避、自动入队不重复建单;§4)、部署顺序与恢复播客处理(§5)、有意不做(§6)、两个 PR 的检视记录(§7)。

## 热点事件榜的令牌化交付(2026-11,issue #310)

- [issue-315-feed-endpoints.md](./issue-315-feed-endpoints.md) — 设置 → 聚合接口列全个人聚合令牌能调的五个接口(原先只列两个):来由(§1)、当时的现状(§2)、六项拍板(方向 A 分组列全、范围签挂组、Atom 示例地址带令牌、单订阅令牌不列;§3)、清单单点 `utils/feedEndpoints.js` / 设置卡 / 对账测试(§4)、与样页的出入(§5)、部署顺序与混版本(§6)、本波不做(§7)、自测与检视(§8);样页在 `docs/design/issue-315-feed-endpoints/`。
- [issue-312-token-usage.md](./issue-312-token-usage.md) — 令牌交付计量(账户 → 令牌 → 接口调用量):来由(§1)、当时的令牌与读取面(§2)、九项拍板(方向 A 并入现有;§3)、口径 / 表 `token_delivery_usage` / 写入点 / 读接口 / 前端(§4)、与拍板和样页的出入(§5)、部署顺序与混版本(§6)、本波不做(§7)、自测与检视(§8);样页在 `docs/design/issue-312-token-usage/`。
- [issue-310-events-feed.md](./issue-310-events-feed.md) — `dfeed_` 令牌拉热点事件榜(`/api/public/feed/events[/{event_id}]`):来由(§1)、做法与落点(§2)、七条取舍(沿用 `dfeed_` / 全站口径不裁订阅 / 不收 `dsub_` / 读者面载荷原样下发并用键集测试钉住 / `include_members` / 令牌先于参数校验,§3)、部署顺序与混版本(§4)、本波不做(设置页入口、MCP 工具、Markdown / Atom,§5)、自测与规模自查(§6)、Codex 两轮检视(§7);PR #311,待发布。

## 读者面桌面动效重构(2026-11,issue #301)

- [issue-301-motion-language.md](./issue-301-motion-language.md) — 两轮样页后按用户逐场景的选定稿(精密做底、连续管空间、光只给问答,另加沉浸阅读)分六批落地,合入后又对样页逐场景对拍补了一批:开工前的样式表普查(§1)、七批各自的做法 / 与样页的出入 / 验证(§2.1 规则与 token、§2.2 反馈层、§2.3 指示器与列表、§2.4 空间转场、§2.5 问答的光、§2.6 沉浸阅读、§2.7 对拍补差)、规范修订对照(§3)、拍板记录(§4)、约束与做法(§5:键盘触发的不动、独立成层、手机壳零差异)、收口普查与没做成的「写死时长并档」(§6)、七批的 Codex 检视记录(§8)。

## 图片同步引用查询（2026-11，issue #299）

- [issue-299-media-lookup.md](./issue-299-media-lookup.md) — 查询提示、旧页回退及混版本边界。

## 界面说明文字第二轮清理(2026-11,issue #291)

- [issue-291-explanatory-text.md](./issue-291-explanatory-text.md) — 按 #278 的规则复查全站的做法(§1)、72 条清单与逐条判定(§2)、另行处置的 9 处(§3)、第一批「设置」的模板改动与逐项做法(§4)、说明位守卫(§5)、第二批「读者面 / 手机壳 / 管理面」与没有照清单原话做的几处(§7)、两批的 Codex 检视记录(§8)。

## 后端 CI job 分片并行(2026-11,issue #289)

- [issue-289-ci-shards.md](./issue-289-ci-shards.md) — 本机插桩看 unit 的时间花在哪(§1)、`--shard I/N` 按用例函数哈希定片与 `ci.yml` 矩阵(§2.1 / §2.2,实测整条 CI 约 4 分钟)、少一片的三层守卫与不分片的 `backend-guards`(§2.3)、测试会话调低 PBKDF2 轮数(§3.1)、tmpfs 的 CI 同片对比与不采用(§3.2)、建库模板试验与延后理由(§3.3)、97 条突变(§4)、取舍与不做(§5)、Codex 两轮检视(§6,两条 P1 都是守卫的漏检路径)。

## CI 按改动面选 job、本地 / CI 分工(2026-11,issue #288)

- [issue-288-ci-scope.md](./issue-288-ci-scope.md) — CI 等待的实测(PR 一次约 10.5 分钟、12 个合入 PR 里 8 个只动前端 / 文档、几乎每个 PR 被文档尾巴重复触发,§1)、`scripts/ci_scope.py` 的判定规则与合并提交认定(§3.1 / §3.2)、`backend-light` 与汇总门真值表(§3.3)、conftest 读取审计让「跳过不丢覆盖」被执行(§3.4)、一轮返修一次推送 / 本地只跑受影响文件 / 直接合入口径 / 等 CI 不轮询(§4)、守卫与 51 条突变(§5)、取舍与不做(§6)、Codex 两轮检视(§7);`backend-unit` 自身的 10 分钟在 issue #289。

## 节点不分角色:按身份合并(2026-11,issue #263)

- [issue-263-sync-symmetric.md](./issue-263-sync-symmetric.md) — Archive Sync 拆掉整机 consumer 模式与按源围栏:拍板三问(§1)、规则一览(§2:文章按 id 合并、本机版本只有修订号严格更新才保留;同步建出来的源默认关分析、不进采集任务;「本机在用」的源不接受上游的删除 / 停用;接收端不再做 presence 清理)、机制(§3:逐行同步印记降为内部簿记、`local_revision` 本机导出修订与链式转发、文件就绪触发器、依赖流重放、事件二选一与写门)、部署顺序与混版本(§4)、上线说明(§5)、需要用户知情的取舍(§7)、Codex 方案检视与实现检视各两轮(§11)、与方案的偏差及沙箱 / v3.67.4 跨版本实测(§12)、第一稿(保留按源归属 + 原产地)为何作废(§13)。

## 读者面桌面阅读器重构(2026-11,issue #279)

- [issue-279-frontend-refactor.md](./issue-279-frontend-refactor.md) — 整站前端审视后按 B「夜航 · 续」样页分五批落地:现网实测对照(§1)、五批范围与各批实际落地(§2:并档 / 版框与页头 / 阅读窗 / 列表与早报 / 排印,含目检后的两个补丁——标题挑折行点、发现页页头右侧)、规范修订对照(§3)、拍板记录(§4)、手机壳零差异的做法(§5)、逐批 Codex 检视记录(§8)、收口(§9);PR #281–#287,纯前端,待发布。样页 [design/issue-279-frontend-refactor/](../design/issue-279-frontend-refactor/README.md)。

## 已发布迁移文件守卫与部署健康验证(2026-11,issue #227)

- [issue-227-released-migrations-guard.md](./issue-227-released-migrations-guard.md) — v3.67.0 发版两处失败的根因与修法:流水线 worker 第 7 道门拒绝 4 个被改的旧迁移 → CI 守卫 `scripts/check_released_migrations.py`(对最新正式 tag 逐字节比对,新增允许);手工路径 87 次 `bad-json` 实为探针打到 TLS 边缘的 301 页(§1.2)→ 探针地址与 compose 同口径读 `.env`、失败打 HTTP 状态码 + 响应前 200 字节;backend healthcheck 宽限随待执行迁移数 × 库 GiB 加宽(§2);有意不做(§3)、worker 基线核对(§4)、混版本(§5)、Codex 检视(§7)。

## 早报播客导读入口（2026-11，issue #269）

- [issue-269-brief-podcast-guide.md](./issue-269-brief-podcast-guide.md) — 所有早报播客的生成/播放入口、实时状态和点播门控；350项前端、23项相关后端、六组浏览器与真实音频验收，用户放行及Claude Code交叉检视返修记录。

## 智能管家旧选型(2026-09 → 2026-11,issue #132)

- [issue-132-intelligent-butler-r1.md](./issue-132-intelligent-butler-r1.md) — 未部署的 Clowder AI / Mac mini 常驻管家 R1 设计;2026-11-09 用户弃用 Clowder,改为日报对照审查与 Grokbot 推文补充。旧渠道、角色和部署建议不再生效,现行见 [R2](../plans/issue-132-intelligent-butler.md)。

## 并发首访懒建已读水位(2026-11,issue #251)

- [issue-251-cursor-upsert.md](./issue-251-cursor-upsert.md) — 同一账号两处同时首次拉 `unread-counts`、`ensure_cursors()` 先读后插撞 `reader_read_cursors` 主键返回 500 的根因与锁语义实证(§1 / §2)、`INSERT … ON CONFLICT DO NOTHING` + commit 后重读的修法、同类盘点与有意不改的理由(§3)、确定性交错 / 双线程现场用例与反向对照(§4)、Codex 两轮检视(§6);PR #274、待发布。
## 部署测试去时序竞争(2026-11,issue #203)

- [issue-203-launcher-snapshot-test.md](./issue-203-launcher-snapshot-test.md) — launcher 快照用例 CI 偶发 rc=5 的归因(固定 0.3 s 覆写窗口 vs runner 上的进程起动 / python3 冷启动)、注入延迟稳定复现(rc=5 / rc=6)、读取触发屏障(`DEPLOY_PATH` 前置 python3 垫片在 state_snapshot 返回后覆写)、两条反向对照、被否方案(扩 sleep / launcher 加输出 / ps / sitecustomize)、Codex 两轮检视(§6);PR #275 合入、待发布。

## 媒体流坏图解卡(2026-11,issue #264)

- [issue-264-media-sync-sniff.md](./issue-264-media-sync-sniff.md) — Archive Sync 媒体流被一张坏图卡死整流的根因实证(网易订阅 CDN 的 data URL 文本被据响应头缓存成 PNG)、三层修(入缓存只认内容 / 导出端 `media_export_verdict` 自检 / 接收端单条拒收)、判定表与恢复路径(§2.2)、部署顺序与混版本窗口(§3)、真实数据自测(§4)、Codex 两轮检视与协商(§7);PR #266 合入、待发布;生产只读统计待授权。

## 节点同步控制台(2026-11,issue #261)

- [issue-261-sync-console.md](./issue-261-sync-console.md) — Archive Sync 从设置迁到运维「节点同步」页(样页方向 A 流水线:9 流 + 回传阶段线 · 运行记录 · 连接与定时 · 逐流 / 运行 / 高危抽屉);外网首页 manifest 附 `pending` / `pending_by_stream`、进度带页与分母、单流重置与重放分析、出网不扩大(§3);拍板(§1,含目检追问「节点不分角色」)、接口契约(§4)、Codex 两轮交叉检视(§6);PR #265 合入、待发布;协议放开另议 #263。

## 运维管理信息架构(2026-11,issue #114)

- [issue-114-admin-ia.md](./issue-114-admin-ia.md) — 五档 segmented 平铺 → 首页即目录(12 列不等大 bento,样页 v4「A 精修」)+ 8 个满幅功能页、面包屑横切与板块深链;只读聚合端点 `GET /api/admin/home`;拍板记录与默认处理表(§1)、Codex 两轮交叉检视(§9);PR #260 合入、待发布;归属规则已回流 `architecture/admin-ops.md`。

## 榜单收敛:热点事件 · 深度阅读 · 播客精选(2026-11,issue #221)

- [issue-221-rankings-unify.md](./issue-221-rankings-unify.md) — 读者面 13 个列表收成三段;生产读者接口实拉的现状与收敛论证(§0)、拍板记录(§4,含目检三轮修订第 12 项:原地事件页、时间线纵线、两张整卡、返回带、入口挪到视图轨)、接口改动(事件榜 7 天 / 快照按窗口 / picks 新端点,§5)、Codex 两轮交叉检视(§7);PR #259,待发布。

## 登录页「深空剧场」重制(2026-11,issue #214)

- [issue-214-login-remake.md](./issue-214-login-remake.md) — 保留深空主题与三幕演出、WebGL 场景引擎重写;手机竖屏改原生形态(品牌区 + 贴底底页 + 触屏键盘态)、离场收束到屏幕中心;Codex 两轮交叉检视(§6);PR #255 合入、待发布;五方向样页分支已删除(§7)。

## 播客逐字稿问答(2026-10,issue #248)

- [issue-248-podcast-qa.md](./issue-248-podcast-qa.md) — 发布方/ASR原稿懒索引、本文与订阅问答、可核对引用及在途撤稿防护；真实点播与单集深题 13/13 已核对，PR #252 代码检视与 CI 通过；新增一次 ASR 成功，三期 ASR 六题思考对照 28.5/30、仍有细节遗漏、用户验收待完成，未合入发布。

## 手机端系统性重构(2026-10,issue #230)

- [issue-230-mobile-wave.md](./issue-230-mobile-wave.md) — 主档:用户口径与同期边界、样页九轮返修与拍板(§6)、默认表(§8)、批 1 → 4c 逐批实录与偏差 / 真机待验(§8.1)、Codex 两轮交叉检视(§7)。
- [issue-230-mobile-audit.md](./issue-230-mobile-audit.md) — 阶段 1 审计:46 条发现(P1 1 / P2 18 / P3 27)及逐条处理状态、断点 / 触控 / 性能量化、20 项真机待验(§6)。

## 发布方逐字稿阅读与翻译分段(2026-10,issue #246)

- [issue-246-transcript-paragraphs.md](./issue-246-transcript-paragraphs.md) — 词级 JSON 分段、翻译缓存升级、179 项回归与真实翻译记录；英文及中文页面验收通过，用户已授权提交 MR，未合入、未发布。

## 导读状态与模型配置(2026-10,issue #238 / #242 / #243 / #244)

- [issue-238-guides-models.md](./issue-238-guides-models.md) — 用户验收后的四方案取舍、配置生效与错误脱敏边界、集成验证及交叉检视记录。

## 播客列表精简(2026-10,issue #239)

- [issue-239-podcast-list.md](./issue-239-podcast-list.md) — 用户验收采用的方案、验证边界与待完成的交叉检视记录。

## 播客读者语义与导读筛选(2026-11,issue #245)

- [issue-245-reader-summary.md](./issue-245-reader-summary.md) — 统一 AI 速读与评分依据，保留优质/导读标签，书本和耳机表示能力；搜索筛选、测试矩阵及用户验收与检视记录，未合入发布。

## 阅读器演进(2026-07,v3.2 → v3.10)

- [reader-reshell-plan.md](./reader-reshell-plan.md) — **主档**:按设计样页重构四带式阅读器的五轮记录
  (样页复刻/双轨合并 v3.6 → 容器化 v3.7 → 导轨靠拢·轨语言统一 v3.8 → 接入集成并入设置柜 v3.9 →
  发现页 v3.10),含每轮的用户目检修正与决策理由。
- [reader-usability-plan.md](./reader-usability-plan.md) — 前一波可用性迭代(未读体系/内容形态分流/AI 摘要,B→A→C)。
- [reader-polish-wave2-plan.md](./reader-polish-wave2-plan.md) — 体验二波小项(hover 预取/骨架等)。
- [folo-vs-dorami-reader.md](./folo-vs-dorami-reader.md) — Folo 竞品对照分析(差距定位:阅读循环机制/内容形态学)。

## 源扩容(2026-07,v3.2 → v3.5)

- [source-expansion-plan.md](./source-expansion-plan.md) — 扩容方法论 + wave1(8 文章形 RSS 源)记录;
  §1.1 读者画像校准(daily_brief 兴趣档 + Folo 中文订阅结构)仍被候选文档引用。
- [source-expansion-wave3-plan.md](./source-expansion-wave3-plan.md) — wave2/3 记录(Newsletter 二批、
  官方直连、GitHub Trending 日榜;H1/H2/M 轨道关闭或挂起的裁决);**Newsletter 三批候补名单在此**。

## 静默仪器全站重构(2026-07,v3.0.0)

- [quiet-instrument-restyle-plan.md](./quiet-instrument-restyle-plan.md) — 风格语法 R1–R8 与十四波执行记录
  (布局/台账/运行页/集成/运维/弹窗等)。R 规则的现行版在 `docs/frontend/conventions.md`
  (注意:选中语法在 v3.8 轨语言统一后已演进,以 conventions 为准)。
- [frontend-visual-polish-plan.md](./frontend-visual-polish-plan.md) — 更早的视觉打磨波(A–D/V4/F8-B)。
- [frontend-optimization-plan.md](./frontend-optimization-plan.md) — 最早期前端打磨快照。

## 前端结构重构(2026-07)

- [frontend-refactor-plan.md](./frontend-refactor-plan.md) + [frontend-refactor-progress.md](./frontend-refactor-progress.md)
  — 五阶段前端重构(F1–F8 债务锚点,api.js 拆分、桥接替换等)的计划与进度。

## 后端重构与实体简化(2026-06/07)

- [backend-architecture-review.md](./backend-architecture-review.md) — 触发重构的全面架构评审。
- [backend-refactor-plan.md](./backend-refactor-plan.md) + [backend-refactor-progress.md](./backend-refactor-progress.md)
  + [backend-refactor-report.md](./backend-refactor-report.md) — 五阶段后端重构(路由拆分/Alembic 落地/
  持久化 Job/阶段化)的计划、进度与收官报告。
- [entity-simplification-plan.md](./entity-simplification-plan.md) — 节点组(采集范围)与旧抓取任务的退役方案
  (迁移语义见 CLAUDE.md「Collection Jobs」节与 Alembic `8f6d93196258`)。

## 抓取技术选型(2026-06)

- [crawl4ai-feasibility.md](./crawl4ai-feasibility.md) — crawl4ai 可行性结论(httpx 优先、按需浏览器、可选依赖);
  被 `src/fetchers/web_content/__init__.py` 引为设计原则出处。
- [crawl4ai-migration-nodes.md](./crawl4ai-migration-nodes.md) — B/C 类节点迁移清单与逐节点验证记录。

## 竞品与原理对照

- [horizon-vs-dorami.md](./horizon-vs-dorami.md) — 与 Thysrael/Horizon 的抓取/日报原理对照。

## 标题自动翻译与逐段阅读(2026-10-26,issue #218)

- [issue-218-title-translation-progressive-reading.md](./issue-218-title-translation-progressive-reading.md) — R2标题自动翻译、默认中文标题开关、手动正文逐块骨架与SSE、预算及同步保护；双向检视与用户验收通过，未部署。

## OpenAI 静态图片(2026-10-23,issue #217)

- [issue-217-decisions-images.md](./issue-217-decisions-images.md) — 相对图链修复、受限静态图片浏览器取图、交叉检视与历史回测记录。

## 游客模式(2026-10-23,issue #213)

- [issue-213-guest-mode.md](./issue-213-guest-mode.md) — 收到站内链接免登录先逛:访客会话 + 共享保留账号 `guest:shared`、白名单门控、共享游客早报、每访客已读与 AI 计次(与读者同额)、登录提示与叠层登录回原处、运维游客区;三批拍板、Codex 两轮检视(§7)与目检返修(分享菜单收口、小字「游客登录」)。

## 论文全文阅读（2026-10-22，issue #41 收口）

- [issue-41-paper-fulltext.md](./issue-41-paper-fulltext.md) — HF/arXiv HTML 全文阅读、摘要分析、默认 dry-run 回填、翻译完整性与 FTS 优化；§0 汇总 #201/#206/#207/#208 的完成证据及 PDF/其它源/复杂排版/修订跟踪/授权边界。原方案与检视过程保留供追溯。

## 2026-07 → 2026-10 波次方案(2026-10-21 文档整理波 issue #210 归档)

对应波次均已合入 / 发版;每篇文首有归档注,拍板与「明确不做」已摘入 [`../decisions.md`](../decisions.md)。按主题分组:

### 评分、分析与个人早报

- [unified-news-scoring-plan.md](./unified-news-scoring-plan.md) — 统一新闻价值评分(issue #22,v3.48):取缔阅读价值维度,文章级一把尺子;日报复用、缺分补评不写回;个人早报门槛 5.0 去等待。
- [analysis-brief-review-plan.md](./analysis-brief-review-plan.md) — 入库分析与日报链路审视(v3.48 收口):补评喂同一闭集、无正文按标题评、worker 轻列扫描、同事件机械预聚类。
- [image-understanding-wave-plan.md](./image-understanding-wave-plan.md) — 图片理解波(issue #69):`[llm] vision_model` 第三档、`image_insights` 按图片哈希缓存、配图说明并入分析 / 日报 / 问答。
- [personal-brief-breaking-lane-plan.md](./personal-brief-breaking-lane-plan.md) — 个人早报「重大事件」通道(issue #33 §2,v3.50.0):官方 ≥T 或多源印证、实体归并、每期 ≤N 额外于精选。
- [personal-brief-interest-union.md](./personal-brief-interest-union.md) — 「订阅 ∪ 兴趣」(issue #33 §3,v3.54.0):兴趣半取全站可见源,订阅外门槛 6.0 / 每源上限 2,编排说明行。
- [personal-brief-rebuild-entrypoints.md](./personal-brief-rebuild-entrypoints.md) — 重编入口收口(issue #33 §5,v3.51.1):兴趣 / 订阅变更只记录不重编,`interest_stale` / `scope_stale` 提示。
- [personal-brief-title-localization.md](./personal-brief-title-localization.md) — 标题中文化(issue #33 §4,v3.52.1):译名缓存 → 日报 title_cn → aux 批量译。
- [personal-brief-grid-and-sections.md](./personal-brief-grid-and-sections.md) — 板块顺序 / 分值驱动网格 / 公共日报排除(issue #74);网格部分已随 #184 退役。
- [interest-lens-wave-plan.md](./interest-lens-wave-plan.md) — 兴趣即透镜(issue #27,v3.52 / v3.56):左栏一根轴「订阅 | 兴趣」、五稿演进、屏蔽一极退役。

### 检索、翻译与读者 AI

- [rag-retirement-plan.md](./rag-retirement-plan.md) — RAG 退役与问答检索重构(v3.30 + v3.31):审视结论、「LLM 计划检索 + FTS5」目标架构、**§4 重新引入触发器**。
- [r1-translation-validation.md](./r1-translation-validation.md) — 全文翻译实测(#204 / #205):结构化单元协议修复、术语保护、质量边界。
- [background-translation-plan.md](./background-translation-plan.md) — 读者后台翻译与分段恢复(issue #202):持久任务、租约、预算预留、容量上限。
- [social-translate-plan.md](./social-translate-plan.md) — 社交流翻译(issue #84):卡片底栏「译为中文」、原文下追加译文、X API 无翻译能力的核查。
- [issue-93-tag-search-plan.md](./issue-93-tag-search-plan.md) — 标签检索整合(issue #93):单一 `tagSearch` 意图、正式 / 非正式标签统一检索。

### 播客

- [podcast-wave-plan.md](./podcast-wave-plan.md) — Podcast 专栏与精品播客总方案(issue #7):分轨治理、权利 / 质量 / 预算门控、中文精华、数据 / 状态机 / 成本 / 安全;旧成本与选型结论已被 `podcast-intelligence/` 取代。
- [podcast-intelligence/](./podcast-intelligence/README.md) — Issue #7 的 spec-kit 规格(spec / plan / tasks / data-model / research / voice-stack-decision / decisions)与 P0 验证报告、2026-09-03 设计复核。

### 来源与采集

- [social-x-wave-plan.md](./social-x-wave-plan.md) — X 社交波(v3.12):X API v2 按量付费、一账号一源、社交第三容器、白名单与不收理由、重叠率备案。
- [source-collections-wave-plan.md](./source-collections-wave-plan.md) — 源合集(v3.38.0):目录呈现层批量动作而非订阅实体,代码注册表策展,首发五枚。
- [user-custom-rss-wave-plan.md](./user-custom-rss-wave-plan.md) — 用户自定 RSS 源(v3.40.0):方案 B 自助 + 隔离,`user_rss_` 前缀结构性隔离,2026-09-04 现势修订。
- [news-coverage-reliability-plan.md](./news-coverage-reliability-plan.md) — 新闻覆盖可靠性(issue #127):IT之家有界分页、日报候选持久积压、HN Algolia 补充发现。

### 管理面、账号与互通

- [admin-usability-audit.md](./admin-usability-audit.md) — 管理面可用性审计 M01–M25(v3.40.3)与四波整改记录(P0 安全 / 账户 V2 / 列表规模化 / 数据生命周期);余项在 backlog。
- [admin-root-admin-and-account-growth.md](./admin-root-admin-and-account-growth.md) — 根管理员唯一例外 + 账户增长曲线(issue #31,v3.55.0)。
- [admin-surface-refactor-plan.md](./admin-surface-refactor-plan.md) — 运维面「播客」与「分析与标签」重构(issue #76):信息架构 / 表格 + 抽屉 / 归一层 / 接口卫生。
- [engage-sync-wave-plan.md](./engage-sync-wave-plan.md) — 互通波(v3.18):读者反馈收件箱、公告横幅、远程内容同步。

### 部署、运维与存储

- [auto-deploy-plan.md](./auto-deploy-plan.md) — GitHub Release 自动部署流水线(issue #102,v3.60.x):tag → Release → 批准 → 仓库外 launcher / worker;§7 检视记录。
- [baremetal-rollback-plan.md](./baremetal-rollback-plan.md) — 裸机部署回滚与运行副本版本化(issue #126):两级健康门告警、`--rollback`、收养;§8–§9 检视与实现记录。
- [backend-stall-fix-plan.md](./backend-stall-fix-plan.md) — 生产间歇停顿修复(issue #194,v3.65.2):逐字稿扫描投影、分析数据库线程隔离。
- [issue-101-media-reuse-plan.md](./issue-101-media-reuse-plan.md) — 接收端媒体文件复用与同步进度契约(issue #101)。

### 前端与视觉

- [visual-refine-plan.md](./visual-refine-plan.md) — 视觉精修波(issue #184,含 #176,v3.65):自托管思源宋体 / 西文衬线、三套中性色、夜航版式早报、字重与字号护栏。

## design/ —— 历史设计样页(2026-10-21 归档)

零引用的早期探索稿,现行样页在 [`../design/README.md`](../design/README.md):登录页六方向(`dorami-login-*.html`,2026-07-22,定稿是星座演出并入 `LoginScreen.jsx`)、凭据柜两稿(`dorami-credentials-*.html`,2026-08-04,v3.27 凭据整合台)、入口分析页(`dorami-entry-analysis-quiet.html`)。
