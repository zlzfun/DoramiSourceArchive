# 双窗口事件归并与事件链回溯(issue #366)

> 状态:进行中
> 议题:[#366](https://github.com/zlzfun/DoramiSourceArchive/issues/366) · 关联:[#121](./issue-121-event-layer.md)、[#103](./issue-121-event-layer.md)、[#221](../archive/issue-221-rankings-unify.md)、[#313](./issue-313-cross-day-dedup.md)
> 实现方:Claude Code / Antigravity · 交叉检视方:Codex(`gpt-6-astra`)

## 1. 背景与生产取证(2026-12-12 ~ 12-14 · GPT-6.3 Astra 发布)

围绕 OpenAI 于 `2026-12-11T19:00:00Z`(北京时间 `12-12 03:00`)发布 **GPT-6.3 Astra**,生产节点(`v3.71.0`)连续三天公共日报与事件层的真实链路暴露出四处结构性缺口:

1. **首见硬关窗错失日更源晚抓稿**:主事件 `e3049` 于 `2026-12-11T23:04:23Z`(`12-12 07:04` CST)首见开启,汇聚 7 家媒体共 21 篇报道,并在 48 小时后的 `2026-12-13T23:04:23Z`(`12-14 07:04` CST)硬关窗为 `closed`。量子位《GPT-6.3 Astra发布！打通原生音视频…》(`web_qbitai_0c4ee0a0049af043`,分 `9.2`)实际发布于 `12-13 13:00` CST(距发布仅 34 小时),但因日更采集任务在 `12-14 08:00` CST 才抓取、`08:03` 归属,**晚于关窗仅 59 分钟**,失去 `e3049` 候选资格而被拆成孤立事件 `e3190`(IT之家《冯骥谈 GPT-6.3 Astra》`e3174`、新智元《史上最强 GPT-6.3 Astra 实测…》`e3192` 同理)。
2. **评测 / 反应稿缺乏两类边界**:`EVENT_ASSIGN_SYSTEM_PROMPT` 原规则将「反应、跟进、评测 / 实测 / 体验」一刀切排除出事件归并。生产实测表明:
   - **发布期多方反应 / 网友首波试玩盘点**(如新智元 `e3192`,高新闻分 `6.8`、低内容分 `4.6`,无独立一手实验方法)本质仍是「发布引起的首波反响」,单列只会造成同事件刷屏;
   - **一手深度技术实测 / 逆向拆解**(如 Simon Willison 逆向 C++ 视频渲染引擎 `e3154`,新闻分 `7.8`、内容分 `8.4`)具有独立作者视角与可复用技术增量,不应被吞入发布通稿 `extra_sources`,而应独立成事并回链起初发布事件。
3. **跨窗长周期高价值后续与迟到洗稿无区分**:旧设计在关窗后彻底失忆——10 天后若出现围绕 GPT-6.3 Astra 的高价值深度复盘或后续进展,既不该被静默吞掉不在当日日报显示,也不该变成与起初发布毫无关系的孤岛;反之,10 天后才抓取到的纯旧闻复述若因超窗另立新事件,又会穿透跨天去重重新刷屏。
4. **公共日报只用事件层做同日预聚类,未做跨日事件级抑制**:`daily_brief.py` 仅在同日 `precluster_by_event` 消费 `EventMemberRecord`,导致同一事件(`e3049`)的不同角度报道在 `12-12`、`12-13`、`12-14` 连续三天登上日报或被模型误标为 `followup`。

## 2. 设计目标与核心不变量

采用**「窗口 1(同事件归并窗)+ 窗口 2(长周期事件链 / 故事线窗)」双窗口模型**,零数据库迁移激活 `events` 表已预留的 `follows_event_id` 与 `story_id` 字段:

1. **零 Schema 迁移、零同步协议破坏**:`events.story_id` 与 `events.follows_event_id` 已在 `src/models/db.py` 落表并由 `archive_sync_v2.py` 全量导出与导入;不动已发布 Alembic 迁移,不动 `_NEWS_VALUE_RULER` 评分尺子。
2. **窗口 1(同事件归并窗:48h 基准 + 发布时刻双时钟弹性至 72h)**:
   - 开放事件硬上限延至 `HARD_OPEN_WINDOW_HOURS = 72`(`close_stale_events` 按 72h 关窗)。
   - 候选召回与机械直连判定窗口 1 资格:事件距首篇首见 `≤ 48h`,**或**(事件距首篇首见 `≤ 72h` 且新文章 `report_at` 距事件锚点时刻 `≤ 48h`)。日更采集晚抓 12–24 小时的发布期同事件报道自然落入窗口 1 归并。
   - 保留跨日高置信守卫(`CROSS_DAY_HOURS = 24`,并入首篇早于本文 `report_at` 24h 以上的既有事件须 `confidence >= 0.8`)与同源同题跨日连载禁并规则。
3. **窗口 2(历史锚点 / 事件链回溯窗:`STORY_WINDOW_DAYS = 60` 天)**:
   - 超出窗口 1、首见在 `60` 天内的本机权威事件(`status in ("open", "closed")`,不含已落入本篇窗口 1 的候选),满足锚点门槛(`publisher_count >= 2` ∨ 代表稿为 `official` ∨ 代表稿 `quality_score >= 8.0`)时进入窗口 2 召回域(复用 `entity.*` ∪ FTS5 标题 / 摘要 / 译题三路召回,上限 `STORY_CANDIDATE_LIMIT = 12`)。
   - **单次辅助模型三态裁决**(不增加 LLM 调用轮次):
     - **同事件纯复述 / 迟到旧闻**(`event: "e<eid>"`,命中窗口 2 的已关闭锚点事件):代码把该文章直接吸收进该 `closed` 事件(`EventMemberRecord` 追加、重算计数与代表稿,**不重开 `status`、不改 `first_seen_at`**),从源头阻断迟到洗稿另立新事件刷屏;
     - **有实质增量的后续进展 / 一手深度实测**(`event: "single"` 或 `"new:<k>"`,且 `follows: "e<eid>"`,`confidence >= 0.75`):新建独立事件(保留新文章 / 新事件自己的标题),写入 `follows_event_id = target.id` 与**根指针** `story_id = target.story_id or target.id`(多跳演进 `e1 → e2 → e3` 恒满足 `e3.story_id == e1`,一键直达起初事件);
     - **无关独立事件**(`follows` 为空):照常独立建事件。
4. **评测 / 反应稿件归并准则精细化**:
   - 并入发布事件:发布窗口内的多方反应汇编、名人短评 + 发布参数复述、网友首波 Demo 盘点合集(无独立一手实验方法);
   - 独立成事并带 `follows`:单一作者 / 机构的一手深度技术评测、逆向工程、特定场景基准测试,以及官方后续补丁 / 定价变更 / 事故回应。
5. **可见性与隐私硬围栏**:`story`(`follows_*` 与 `origin_*`)、`followups`、文章详情 `event_context`、日报与个人早报的 `origin_event` 全部经 `event_board` 的读者可见成员视图解析;若目标前序 / 起初事件对当前读者无可见成员(全为隐藏源 / 私有源 / 凭据源),对应字段整组返回 `null`,连事件 ID 都不暴露。

## 3. 后端分层设计

### 3.1 事件分配(`src/services/event_assignment.py` + `src/llm/prompts.py`)

- `ASSIGNMENT_VERSION` 与 `EVENT_ASSIGN_PROMPT_VERSION` 同步升为 `"event-assign-v2"`(仅作用于新入池文章,不自动重跑历史归档)。
- **窗口 1 与窗口 2 上下文**:
  - `_build_open_context` 加载首见 `≤ HARD_OPEN_WINDOW_HOURS(72h)` 的 `open` 本机事件;每篇 `PendingItem` 按双时钟判据筛出本篇可用的窗口 1 开放事件(机械直连 `_direct_connect` 只在窗口 1 开放事件内触发,`closed` 事件永不走机械直连)。
  - `_build_story_context` 加载 `STORY_WINDOW_DAYS(60d)` 内的锚点事件(`publisher_count >= 2` ∨ 官方代表稿 ∨ 代表稿 `quality_score >= 8.0`);对未直连的待判文章,剔除已在窗口 1 候选中的事件后召回至多 `STORY_CANDIDATE_LIMIT(12)` 个历史锚点候选(`kind="story"` vs 窗口 1 `kind="open"`)。
- **提示词与输出解析**:
  - `build_event_assign_user_prompt` 在候选列表中标注 `[近期开放]` 与 `[历史锚点]`(默认缺省仍兼容旧调用签名)。
  - `parse_event_assign_response` 新增可选字段 `follows` 解析与机械兜底:
    - `event="e<eid>"` 须在该篇自己的 `{窗口 1 ∪ 窗口 2}` 候选集内;跨 24h 仍要求 `confidence >= 0.8`;
    - 当最终 `target` 为 `"single"` 或 `"new"` 时,若 `follows="e<fid>"` 命中该篇自己的候选集且 `confidence >= FOLLOW_MIN_CONFIDENCE(0.75)`,记录 `follows_event_id = fid`;批内 `"new:<k>"` 多成员若有合法 `follows`,组内收敛到同一前序事件(冲突时取最高置信或最早锚点);若 `target == "event"`(直接并入既有事件),忽略 `follows` 防自环。
- **落库(`apply_assignments`)**:
  - 并入 `closed` 锚点事件时:保持 `event.status == "closed"` 与原 `event.first_seen_at` 不变(仅更新 `last_member_at` / `member_count` / `publisher_count` / 代表稿)。
  - 新建事件带 `follows_event_id` 时:同样经 `_resolve_target_event` 追 `event_redirects` 终点并校验非 `merged` / 非远端 `authority` / 非 `blocked`;校验通过则写 `event.follows_event_id = target.id`、`event.story_id = target.story_id or target.id`;目标不合法则仅清空 `follows_event_id` 降级为普通新事件,不阻断落库。

### 3.2 事件读取侧与对外契约(`src/services/event_board.py` + `src/api/routers/articles.py`)

- **`_item_payload` 的 `story` 扩展(纯加法)**:
  在既有 `follows_event_id`、`follows_title` 基础上新增:
  - `follows_first_report_at`:上一事件首报时间(`str | None`);
  - `origin_event_id`:故事线起初事件 ID(`int | None`,由 `event.story_id or event.follows_event_id` 经 `resolve_redirect` + 读者可见视图解析);
  - `origin_title`:起初事件标题(`str | None`);
  - `origin_first_report_at`:起初事件首报时间(`str | None`)。
  无前序或对应事件无可见成员时,该侧字段全部为 `None`。同步更新 `docs/contracts/reader_subscription.md` 与 `tests/test_events_api.py` 的 `STORY_KEYS`。
- **`read_event` 的 `followups` 聚合**:
  查询 `follows_event_id == resolved_id` **或** `story_id == resolved_id`(排除 `id == resolved_id`)的全部 `open / closed` 可见后续事件,按 `(first_seen_at, event_id)` 升序去重返回,使起初事件详情页能完整列出整条故事线的后续演进(10 天后、20 天后的多跳进展一目了然)。
- **`merge_events` 故事线根指针维护**:
  管理员将 `source` 并入 `target` 时:指向 `source` 的下游 `story_id` 改指 `target.story_id or target_id`;若 `target` 原本无 `follows_event_id` 而 `source` 有(且不指向 `target`),`target` 继承该前序与根指针,确保无自环、不断链。
- **单篇详情 `GET /api/articles/{article_id}` 附带 `event_context`**:
  新增 `event_board.article_event_context(session, article_id)`(读取侧现算,遵守全部可见性围栏):当文章所属事件满足「可见成员 `>= 2` ∨ 存在可见 `origin_event` ∨ 存在可见 `followups`」时返回 `{event_id, title, member_count, publisher_count, origin_event, followup_count}`,单篇孤立且无上下游事件时返回 `None`。

### 3.3 公共日报(`src/services/daily_brief.py`)

- **历史已报事件级跨日抑制(不触碰 `#313` 盲测基线提示词)**:
  - 新增 `load_previously_reported_events(session, *, exclude_date, days=60)`:读取近期已发布公共日报(`dorami_daily_brief`)的 `extensions.items[].id` 与 `merged_ids`,经 `EventMemberRecord` + `resolve_redirect` 映射为 `event_id -> {"report_date", "title"}`。
  - 在同日事件预聚类之后、进入 `select_top` / `editorial_polish` 之前执行 `suppress_previously_reported_events`:
    - 若条目的 `event_id` 已在往期日报出现:非官方条目(`source_role != "official"`)直接作为跨日同事件重复剔除(同时不退回 `near_band` 附录,避免迟到同事件稿在「其它收录」借尸还魂);
    - 官方一手条目保留并按 v3.35 权威保护预设 `followup_note = "官方一手确认"`(绝不静默压制晚到的官方公告)。
  - `cross_day_dedup` 的提示词 `CROSS_DAY_DEDUP_SYSTEM_PROMPT`、`fetch_recent_brief_items` 与 `DailyBriefDedupRunRecord` 快照协议保持原样,与 `#313` 评测基线完全正交。
- **新事件后续报道的「新标题展示 + 起初事件回溯」**:
  - 新增 `enrich_items_with_event_origins(engine, items)`:对入选条目按所属 `event_id` 查读者可见的 `origin_event`(当该事件带 `story_id` / `follows_event_id` 时),在 `ScoredItem` 与 `to_reduce_dict()` / `_scored_item_from_stored()` 中以可选加法键记录 `event_id` 与 `origin_event`(`{"event_id", "title", "first_report_at"}` 或 `None`)。
  - `_entry_markdown` 渲染:
    - 若条目存在 `origin_event`,在来源行下方输出可点击事件回溯行:
      `*（前序事件：[YYYY-MM-DD · 起初事件标题](#dorami-event-<origin_event_id>)）{followup_note}*`(无 `followup_note` 时仅输出括号段;有 `followup_note` 时合并为同一斜体行,不重复打印两次「接前报」);
    - 无 `origin_event` 但有 `followup_note` 时保持原有 `*（接前报）{followup_note}*` 逐字不变。

### 3.4 个人早报(`src/services/personal_digest.py`)

- **迟到旧闻归并抑制**:
  除既有的「前 2 期已上版事件抑制」外,新增 `_stale_closed_event_ids(session, candidates, *, cutoff_at, window_hours)`:若候选文章归入了某个 `closed` 事件,且该事件 `first_seen_at` 早于本轮候选时间窗起点(`cutoff_at - window_hours`)且本文并非该事件代表稿(即窗口 2 吸收进历史已关闭事件的迟到复述稿),直接并入 `suppressed` 集合按 `same_event_previous_day` 抑制,即便距起初事件已过 10 天也不会在个人早报回流。
- **快照携带 `origin_event`**:
  编排落盘时批量查询入选事件可见的 `origin_event`(`{"event_id", "title", "first_report_at"}` 或 `None`),写入条目不可变快照 `snapshot_json.origin_event`(历史快照缺省按 `None` 处理)。

## 4. 前端事件回溯与全链路跳转设计

严格遵守 `docs/frontend/conventions.md`(零说明句、复用 `frontend/src/index.css` 令牌与既有字号刻度 `12/13/14/15/17/20/24/30`、字重仅 `400/600`、桌面与移动双壳一致):

1. **榜单 · 事件详情(`frontend/src/components/RankingsPage.jsx`)**:
   - `RankingsPage` 监听 `restore` 变化,支持从阅读器任意表面随时带 `{ event: { event_id, title } }` 直达指定事件详情(桌面端就地详情视图,手机端打开事件 `Sheet`),并维护详情内的历史栈以便从后续事件点进起初事件后可一键退回。
   - **前序 / 起初事件回溯条**:当 `event.story?.origin_event_id` 或 `follows_event_id` 存在时,在详情头部元信息旁渲染可点击跳转胶囊(如 `前序事件 · 12-12 GPT-6.3 Astra 发布 ›`;若多跳链中 `origin_event_id !== follows_event_id`,主入口直达起初事件并并列提供上一进展入口)。
   - **后续进展时间线**:当 `event.followups?.length > 0` 时,在报道时间线上方 / 下方渲染紧凑的「后续进展」列表(日期 + 标题 + `›`),点击即在详情内无缝切换到对应后续事件。
2. **公共日报 Markdown 内联事件锚点(`frontend/src/components/ReaderMarkdownView.jsx`)**:
   - 在 `MarkdownAnchor`(紧邻 `#dorami-cite-N`)识别 `#dorami-event-(\d+)`:当外层通过 Context 注入 `onOpenEvent` 时渲染为站内交互按钮,点击直达该事件详情;无 Context 的公开分享页(`SharedArticlePage`)自动退化为纯文本 `<span>`,绝不产生死链。
3. **个人早报与文章阅读窗(`PersonalBriefPage.jsx`、`ReaderTab.jsx`、`MobileReader.jsx`)**:
   - 个人早报卡片:当 `snapshot.origin_event?.event_id` 存在时,在卡片底栏与 `RelatedChip`(`另见 N 篇`)并列渲染简洁的 `前序事件 · <标题>` 胶囊按钮,点击直跳起初事件详情。
   - 阅读窗(桌面右侧栏 / 手机详情元信息区):当 `activeArticle.event_context` 存在时,展示所属多源事件或起初事件入口,点击跳转到榜单事件详情并支持顶栏「返回原处」回到刚才正在读的日报 / 早报 / 文章。

## 5. 部署顺序与混版本(`docs/dev/workflow.md` §0)

1. **改了哪条流 / 表 / 字段**:
   - 数据库**无新增表、无新增列、无 Alembic 迁移**:仅开始写入 `events` 表既有的 `story_id`、`follows_event_id`,并允许向 `closed` 事件追加 `event_members`;跨页 `story_id` / `follows_event_id` 待补关系存入节点本地 KV `AppSettingRecord`(`archive_sync_v2:pending_event_links:<authority_id>`,本机表不导出)。
   - `archive_sync_v2` 的 `events` 流早已包含 `story_id`、`follows_event_id`、`status`、`member_count` 与全量 `EventMemberRecord`,**同步线协议零改动**,无需递增 `ANALYSIS_PAYLOAD_GENERATION`。
   - 公共日报 `extensions.items` 仅追加可选键 `event_id`、`origin_event`;对外 `/api/reader/events` 与 `/api/public/feed/events` 的 `story` 对象仅做纯加法扩展。
2. **新外网(authority)+ 旧内网(replica)**:
   - 旧内网 `archive_sync_v2` 已支持导入 `events.story_id`、`events.follows_event_id` 及 `closed` 事件的新增成员,同步零报错、不卡 checkpoint。
   - **跨页乱序边界(Codex R1-2)**:当窗口 2 迟到复述追加进旧根事件时,旧根事件的 `revision` 可能大于早先已建好的衍生后续事件。若旧内网做首次全量 bootstrap 或积压多页同步(一页 200 行),衍生事件落在前页而根事件落在后页时,旧版 `_apply_events` 只在单页内解析 `_owned_event_id`,会把衍生事件的 `story_id` / `follows_event_id` 置为 `None`(事件本体与成员正常落库,不报错不卡流)。本波新版接收端已通过节点本地 KV `archive_sync_v2:pending_event_links:<authority_id>` 跨页自动补链并推进下游导出修订,同时允许**同 revision 缺链行幂等重放修复**。
   - 旧内网神灯流水线按已知键读取 `extensions.items`,忽略未知加法键 `event_id` / `origin_event`;旧内网前端渲染外网同步来的公共日报 Markdown 时,`#dorami-event-<id>` 是页内 hash 链接,点击不会跳出页面或报错,内网升级后即刻激活站内事件跳转。
3. **旧外网(authority)+ 新内网(replica)**:
   - 旧外网同步来的事件 `story_id` / `follows_event_id` 为 `null`,新内网读取侧与前端全部按空值优雅缺省(不显示回溯胶囊),既有历史日报无 `origin_event` 键亦按 `None` 兼容。
4. **推荐部署顺序与自愈办法**:
   - 日常增量同步(单轮 `< 200` 个变更事件)同页到达,任意顺序均不断链;为彻底规避多页积压期的跨页漏链,推荐**内网(replica)先升级、外网(authority)后按 tag 发布**;
   - 若外网先升级且内网在旧版期间恰好发生跨页同步导致个别后续事件 `story_id` 为空,内网升级到新版后只需将该上游的 `events` 流 checkpoint 置 `0` 重放一次(无需外网改库或推修订),新版接收端即自动识别同 revision 缺链事件并原地补齐。

## 6. 验证与检视记录

- **实现方**:Claude Code / Antigravity · **交叉检视方**:Codex(`gpt-6-astra`,`model_reasoning_effort=ultra`,会话 `01a2737e-3d87-7920-9b44-21c2762df11d`)
- **Codex R1 检视结论与协商处理**(1 P1 + 7 P2,零分歧全部接受并成批修复):
  1. **R1-1 [P1] 出刊后隐藏根事件在早报 / MCP 公共日报出口的实时重核**:在 `personal_briefs.serialize_edition` 与 `mcp_server._project_mcp_daily_brief` 输出层按 `event_board.visible_origin_events` / `visible_event_summaries` 实时复核 `origin_event`,隐藏根事件自动回退可见前驱或置 `None` 并重渲染 MCP 日报 Markdown,不改写库内冻结快照。
  2. **R1-2 [P2] Archive Sync `events` 流跨页乱序 `story_id` / `follows_event_id` 补链与混版本说明**:`archive_sync_v2._apply_events` 新增节点本地 KV `archive_sync_v2:pending_event_links:<authority_id>` 跨页补链并调用 `_republish_synced_events` 推进链式下游导出修订,`_accepted_remote_rows` 支持同 revision 缺链事件重放自愈;同步补充 §5 混版本跨页说明。
  3. **R1-3 [P2] `event_board.merge_events` 多跳链祖先/后代合并防成环**:新增 `_follows_chain` 完整前驱链检测,祖先并入后代(`A → B → C` 合并 `A → C`)时令目标脱离后代分支并继承源的前驱,后代并入祖先(`C → A`)时不反向继承,统一归一化根 `story_id`。
  4. **R1-4 [P2] `parse_event_assign_response` 对 `follows` 的缺省置信度门禁**:`_coerce_confidence` 拒绝 `bool`,且 `confidence is None or confidence < 0.75` 时一律拒绝建立 `follows`。
  5. **R1-5 [P2] 个人早报降级兜底排除候选窗外的历史 `closed` 复述稿**:`_load_latest_fallback` 显式接收 `cutoff_at` / `window_hours`,自行过滤首见早于窗口起点的 `closed` 事件非代表成员。
  6. **R1-6 [P2] 手机端从正文 / 早报跳入事件 `Sheet` 的「返回原处」闭环**:`MobileReader.jsx` 保存跳入前上下文并向移动 `RankingsPage` 传入 `onReturnOrigin`,手机 `Sheet` 头部渲染 `返回阅读` / `返回早报`。
  7. **R1-7 [P2] 个人早报跳入事件再返回的往期日期与滚动位置恢复**:`PersonalBriefPage.jsx` 携带 `{ date: selDate, revision, scrollTop, itemId }`,`ReaderTab.jsx` 与 `MobileReader.jsx` 返回时写入 `briefRestore`。
  8. **R1-8 [P2] 逐篇隔离重放复用本批新建 `new:<k>` 事件时补写 `follows_event_id`**:`_validate_decisions` 与 `_apply_batch` 在首篇因 `blocked` 清掉前序、同组后续成员携带合法 `follows` 时补齐前序与 `story_id`。
- **Codex R2 限定复检结论与收尾**(恢复同一会话 `01a2737e-3d87-7920-9b44-21c2762df11d`):
  - R1-1、R1-2、R1-3、R1-4、R1-5、R1-7、R1-8 代码与定向测试全部核实闭环,未引入任何新 P1;
  - R1-6 残余 1 项 P2(从长文滚动中部跳入事件再点「返回阅读」时,正文容器重挂载回到顶部):已在 `MobileReader.jsx`(`.m-read-scroll`)与 `ReaderTab.jsx`(`.reader-pane`)同步记录跳出前的 `readScrollTop` 并在返回重挂载后恢复原滚动高度,经 Playwright 实测断言闭环。
- [x] 后端单测与回归:`tests/test_event_assignment.py`、`tests/test_event_board.py`、`tests/test_events_api.py`、`tests/test_archive_sync_events.py`、`tests/test_daily_brief.py`、`tests/test_daily_brief_endpoints.py`、`tests/test_personal_digest.py`、`tests/test_docs_index.py`、`tests/test_migrations.py`(358 项通过)
- [x] 前端守卫与构建:`npm run lint`、`npm test`(`typography` / `explanatorySlots` / `hoverGuard` / `chunkSplit` + 事件脉络与 `#dorami-event` 单测,617 项通过)、`npm run build`
- [x] 文档同波与 `python3 scripts/check_docs.py`(`0 个问题`)
- [x] Codex(`gpt-6-astra`)R1 + R2 本地协商式交叉检视收口
- [ ] 隔离沙箱播种端到端视觉验收(桌面亮暗色 + 手机端,Playwright 自查完成,待用户目检放行)
