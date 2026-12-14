---
name: dorami-daily-brief
description: Interact with the Dorami Archive (哆啦美) AI & tech intelligence hub to answer what the user cares about (有哪些我关心的AI内容 / 我的兴趣有什么更新), fetch or generate daily briefings (生成今天的日报 / 今日早报 / 本周GitHub精选), track major corroborated AI events (这两天AI圈有什么大事 / 热点事件), conduct cited topic deep-dives across papers, tutorials, and podcast transcripts (调研具身智能/RL最新进展 / 播客里怎么看这个话题), or search bookmarked articles (我收藏过的文章). Trigger whenever the user asks about AI/tech news, briefings, personal interests, hot events, podcasts, or content from Dorami.
---

# 哆啦美 · AI 资讯阅读与情报技能 (Dorami Intelligence & Daily Brief v2)

Connect to the user's Dorami Archive (`{BASE_URL}`) to retrieve curated AI/tech intelligence, personalized briefings, corroborated hot events, high-value papers/tutorials, and verified podcast transcript snippets — or synthesize a structured Markdown daily briefing matching Dorami's editorial style.

## 1. Platform Access & Authentication Discipline

**Base URL**: `{BASE_URL}`

### Preferred: `dorami-archive` MCP Server (13 Read-Only Tools)

When `dorami-archive` MCP tools are available in your environment:

- **NEVER ask the user for a plaintext token upfront, and DO NOT pass `subscription_token` when calling MCP tools.** Desktop and coding agents (`Claude Code`, `Claude Desktop`, `Cursor`, `Codex`) authenticate automatically via the MCP transport's `Authorization: Bearer dfeed_...` header.
- Only ask the user to configure or provide a `dfeed_` personal feed token (from Dorami **设置 → 接入集成 → 聚合接口**) if a tool call explicitly returns an authentication error.
- Use **progressive disclosure**: list/search tools already return `title_zh`, `ai_summary`, dual scores (`news_value`, `content_value`, `primary_score`), `kind`, `event_type`, and canonical `tags`. Read those lightweight projections first; call `get_article(article_id)` or `search_podcast_transcripts(...)` only for the top 2–5 items that warrant full-text inspection. Never dump hundreds of full articles into context at once.

| Category | Tool | Scope & Purpose |
|---|---|---|
| **Personal Radar** (`dfeed_`) | `get_my_preferences()` | Inspect the user's subscribed sources, followed Taxonomy interest tags, custom semantic interests, and today's personal brief readiness (call only for personalized questions; skip on direct global hot-events, public curated-digest, or explicit keyword/podcast queries) |
| **Personal Radar** (`dfeed_`) | `get_personal_brief(report_date, section)` | Fetch the user's pre-curated personal morning brief (`重大事件` / news sections / `深度阅读` / `播客精选`, read-only; auto-curated daily in the morning — never extrapolate today's release time from historical edition timestamps) |
| **Personal Radar** (`dfeed_`) | `query_interest_matches(tag_codes, include_custom, days, min_score, sort_by, limit)` | Find recent high-relevance matches for the user's interests across **all public visible sources** (not limited to subscriptions) |
| **Personal Radar** (`dfeed_`) | `list_favorites(shape, source_id, search, queries, limit, skip)` | Browse or search the user's bookmarked articles, social posts, and podcast episodes (`total_unfiltered` included; prefer unfiltered `limit=100` first — paging via `skip=next_skip` until `next_skip` is `null` when organizing all bookmarks — or bilingual `queries=[...]`) |
| **Global Radar** (`dfeed_`) | `get_hot_events(window_hours, limit, include_members)` | Fetch the platform-wide multi-source corroborated Hot Events board (e.g. `window_hours=48` for the last 2 days) |
| **Global Radar** (`dfeed_`) | `get_event_detail(event_id, window_hours)` | Inspect all visible coverage, prior story arc, and follow-ups for one hot event |
| **Global Radar** (`dfeed_`) | `get_curated_digest(flow, edition_key)` | Read platform-curated editions: `flow="daily_brief"` (公共日报) or `flow="trending_picks"` (GitHub 本周精选) |
| **Archive & RAG** (`dfeed_`/`dsub_`) | `list_sources()` | List visible sources with `shape`, `default_kind`, `article_count`, and `subscribed` status |
| **Archive & RAG** (`dfeed_`/`dsub_`) | `browse_articles(source_id, kind, tag_code, min_score, sort_by, publish_date_start, publish_date_end, limit)` | Filter subscribed-scope items (admin `dfeed_` covers full public archive) with scores & AI summaries |
| **Archive & RAG** (`dfeed_`/`dsub_`) | `search_articles(query, queries, kind, tag_code, min_score, sort_by, publish_date_gte, publish_date_lte, top_k)` | Bilingual FTS5 search (`bm25` ranking + `<3`-char short terms like `AI`/`RL`/`豆包` + union `queries=[...]`) |
| **Archive & RAG** (`dfeed_`/`dsub_`) | `search_podcast_transcripts(query, queries, source_id, publish_date_gte, publish_date_lte, top_k)` | Search published podcast transcripts (`publisher_transcript` / `normalized_transcript`) and return bounded verbatim snippets + AI summary |
| **Archive & RAG** (`dfeed_`/`dsub_`) | `get_article(article_id)` | Read full body text (`delivery_body`) and metadata of a specific item within subscription scope |
| **Archive & RAG** (`dfeed_`/`dsub_`) | `get_rag_context(query, queries, kind, min_score, max_chars, top_k)` | Assemble a budget-bounded citation context block with AI summaries and keyword-centered excerpts |

### Fallback: Scoped REST API (only when MCP is NOT connected)

If `dorami-archive` MCP is not connected, check `$DORAMI_TOKEN` (a `dfeed_` token) and optional `$DORAMI_BASE_URL` in the environment (confirming the target origin matches the user's Dorami instance before sending `$DORAMI_TOKEN`); if `$DORAMI_TOKEN` is unset, ask the user for their `dfeed_` token or suggest connecting `{BASE_URL}/mcp`.

```bash
DEFAULT_DORAMI_BASE='{BASE_URL}'
DORAMI_BASE="${DORAMI_BASE_URL:-$DEFAULT_DORAMI_BASE}"

# 1) Platform-wide Hot Events board (dfeed_ required)
curl -sS -H "Authorization: Bearer $DORAMI_TOKEN" \
  "${DORAMI_BASE}/api/public/feed/events?window_hours=48&limit=10&include_members=true"

# 2) Subscribed-scope articles (fetch metadata first with include_content=false; pull content selectively)
curl -sS -H "Authorization: Bearer $DORAMI_TOKEN" \
  "${DORAMI_BASE}/api/public/feed/articles?publish_date_start=YYYY-MM-DD&publish_date_end=YYYY-MM-DD&include_content=false&limit=100"
```

---

## 2. Intent Routing Playbooks

Choose the lightest workflow matching what the user asked:

### Playbook A — "What do I care about?" (`有哪些我关心的 AI 内容` / `我的关注最近有什么新动态`)
1. Call `get_my_preferences()` to see the user's followed Taxonomy tags, custom interests, and `personal_brief.today_status`.
2. If `today_status` is `ready` or `degraded`, call `get_personal_brief()` for today's curated edition; for multi-day or real-time updates (or when `today_status` is `not_started` / `disabled`), call `query_interest_matches(days=7, sort_by="score", limit=20)` + `get_hot_events(window_hours=48, limit=5)`.
3. If `query_interest_matches` reports `pending_custom_interests` (a newly saved custom semantic interest is still awaiting background semantic verification), extract its core bilingual keywords and run `search_articles(queries=[...], sort_by="score", top_k=10)` as a fallback — never pass loose free-text keywords into `tag_codes`.
4. If the user hasn't configured interests yet (`status="empty_interests"`), fall back to `get_hot_events(window_hours=48)` + `browse_articles(min_score=7.0, sort_by="score", limit=15)` and mention they can add interest tags in Dorami.
5. Present findings grouped by the user's interest themes, citing source names, dates, scores, and links.

### Playbook B — Daily Briefing / Curated Roundup (`今天有什么新内容` / `生成今天的日报` / `本周 GitHub 精选`)
1. **Quick curated read**: If the user wants today's ready-made briefing or weekly GitHub picks, call `get_personal_brief(report_date=...)` and/or `get_curated_digest(flow="daily_brief" | "trending_picks", edition_key=...)`.
2. **Custom date/source daily brief synthesis**:
   - Clarify the date range (default: today; recognize `昨天`, `最近3天`, `2026-12-10`, etc.).
   - Fetch high-signal items first via `browse_articles(publish_date_start=..., publish_date_end=..., sort_by="score", limit=60)` (or `/api/public/feed/articles`) plus `get_hot_events(window_hours=48, limit=5)`.
   - Call `get_article(article_id)` only on top items whose `ai_summary` is missing or needs deeper factual verification.
   - Deduplicate same-event coverage, categorize, and format using **Section 3** below.

### Playbook C — Topic Deep Dive & Podcast / Bookmark Lookup (`调研具身智能` / `播客里怎么评价 RL` / `我收藏的 Agent 文章`)
1. Expand the topic into bilingual synonyms `queries=["具身智能", "embodied AI", "VLA", "robotics"]` so Chinese and English sources recall together. Skip `get_my_preferences()` on direct topic, podcast, or bookmark lookups unless the user also asks to tailor results to their profile.
2. For archive/podcast research, run `search_articles(queries=..., sort_by="score", top_k=15)` and `search_podcast_transcripts(queries=..., top_k=5)`. For bookmark lookups (`list_favorites`), prefer calling `list_favorites(limit=100)` unfiltered first when categorizing across broad or bilingual topics (if `next_skip` is non-null and the user asked to organize all bookmarks, continue paging with `skip=next_skip` until `next_skip` is `null` so none of the `total_unfiltered` items are missed), or pass a single bilingual union `list_favorites(queries=[...], limit=100)` instead of issuing multiple single-word calls.
3. Inspect key primary papers/blogs with `get_article(article_id)` and synthesize a grounded, source-linked analysis distinguishing article facts from spoken podcast viewpoints.

---

## 3. Daily Brief Categories & Output Format

When generating a structured Daily Brief report, map items by `kind` / `content_type`:

| Condition (`kind` / `content_type`) | Section label |
|---|---|
| Hot Events / `release` (`primary_score >= 8.5`) | 🔥 重大事件与发布 |
| `paper` / `arxiv` | 📄 学术论文 |
| `project` / `github_release` / `github_repository` / `hf_model` | 🔧 开源动态 |
| `tutorial` / `opinion` | 💡 深度阅读与观点 |
| `podcast_episode` | 🎙️ 播客精选 |
| `tech_conference` | 🎤 技术大会 |
| `wechat_article` / `ai_company_blog` | 📱 行业资讯 |
| `social_post` / `ai_community` | 💬 社交动态 |
| `web_article` / `rss_article` / `digest` / other | 🌐 资讯聚合 |

Within each non-empty section, sort by `primary_score` descending (then `publish_date` descending). Omit empty sections.

```markdown
# 🤖 哆啦美 AI 资讯日报 · YYYY-MM-DD

> 共精选 N 条高价值资讯，涵盖 M 个板块

---

## 📄 学术论文（N 篇）

### [文章标题（可附中文译题）](source_url)
**来源**: source_name · YYYY-MM-DD
One or two concise factual summary sentences.
> 💡 点评：One or two sentences of sharp professional commentary.

---

*由哆啦美·归档中枢提供数据支持*
```

### Options

| What the user says | What to do |
|---|---|
| 昨天 / 最近3天 / YYYY-MM-DD | Use that date range |
| 只要论文 / only papers / `--kind paper` | Filter with `kind="paper"` (or `content_type="arxiv"`) |
| 高分精选 / `--min-score 7.5` | Filter with `min_score=7.5` |
| 不要点评 / no commentary / `--no-commentary` | Omit the `> 💡 点评：` line |
| 用英文 / in English / `--lang en` | Output the report in English |
| 简报版 / brief mode | List title + source + link only, no summaries |

Commentary is on by default when generating a daily brief. Omit it only when the user explicitly asks.

{DAILY_BRIEF_STYLE_GUIDE}

## Edge Cases

- If no items match the requested window or filter, state that clearly rather than fabricating an empty report.
- When `browse_articles` / `search_articles` returns `error_code: "source_not_subscribed"`, tell the user that the source exists in Dorami's public catalog and can be subscribed to in Dorami, or use `query_interest_matches` / `get_hot_events` if appropriate.
- When volume is high, prioritize top-scored items (`primary_score >= 6.5`, ~15–25 well-summarized items) over listing 60+ thin titles.
