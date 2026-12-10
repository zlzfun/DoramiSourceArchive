from __future__ import annotations

import json
import logging
from typing import Any, Optional

from mcp.server.fastmcp import FastMCP
# 内部模块路径:mcp 顶层与 mcp.server.fastmcp 都不导出 TransportSecuritySettings。
# pyproject 的 mcp<2 上限是这行成立的前提,2.x 会移动该模块。
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from sqlalchemy import and_, case, exists, func, literal_column, or_, text
from sqlalchemy.orm import aliased
from sqlmodel import Session, select

from llm.article_analysis_prompt import CONTENT_VALUE_SCORING_VERSION
from models.db import (
    ArticleAnalysisRecord,
    ArticleRecord,
    ArticleTagAssignmentRecord,
    CmsTagAliasRecord,
    CmsTagRecord,
    SourceConfigRecord,
    SourceStateRecord,
)
from services import (
    content_classification,
    event_board,
    source_catalog,
    source_visibility,
    user_sources,
)
from services.daily_brief import DAILY_BRIEF_SOURCE_ID
from services.paper_content import delivery_body, delivery_metadata
from services.source_naming import friendly_source_name
from services.title_cache import cached_title
from storage.fts import (
    FTS_TABLE,
    build_search_components,
    fts_available,
    normalize_for_search,
)
from storage.impl.db_storage import DatabaseStorage


logger = logging.getLogger(__name__)

# 内容类工具缺/错令牌时的统一报错：明确指引去哪里取令牌，便于 Agent 转告用户。
_TOKEN_REQUIRED_MSG = (
    "subscription_token is required and must be valid — "
    "请在哆啦美「设置 → 接入集成 → 聚合接口」获取 dfeed_ 令牌后重试。"
)

_FEED_TOKEN_REQUIRED_MSG = (
    "personal feed token (dfeed_) is required and must be valid — "
    "该工具仅接受个人聚合令牌（dfeed_），不支持单订阅令牌（dsub_）；"
    "请在哆啦美「设置 → 接入集成 → 聚合接口」获取 dfeed_ 令牌后重试。"
)

# 全部对外 MCP 工具均为纯只读查询：显式声明 readOnlyHint 让桌面/编码 Agent 免确认弹窗放行。
_READONLY_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)

MCP_TOOLS_MANIFEST: list[dict[str, str]] = [
    {
        "name": "list_sources",
        "description": "列出平台可见数据来源（含播客与系统精选源，携带令牌时标注 subscribed 已订阅状态）",
    },
    {
        "name": "browse_articles",
        "description": "按来源、内容类型（kind）、规范标签、评分下限与日期范围浏览订阅域文章（含双评分与 AI 摘要）",
    },
    {
        "name": "get_article",
        "description": "按 ID 获取订阅域内单篇文章完整正文、双评分、AI 摘要、标签与扩展元数据",
    },
    {
        "name": "search_articles",
        "description": "支持多关键词中英并集、bm25 相关性排序与短词补召回的全文搜索（含双评分、AI 摘要与命中摘录）",
    },
    {
        "name": "get_rag_context",
        "description": "检索并组装含 AI 摘要、评分标签与关键词邻文窗口的格式化上下文串，可直接注入提示词",
    },
    {
        "name": "get_hot_events",
        "description": "获取全站多源印证归并后的热点事件榜（需 dfeed_ 个人聚合令牌，可选附带全部成员报道）",
    },
    {
        "name": "get_event_detail",
        "description": "按 event_id 获取单个热点事件的全部可见报道、前序脉络与后续进展（需 dfeed_ 个人聚合令牌）",
    },
]

_SEARCH_MAX_ROWIDS = 5000  # rowid IN (...) 防御性上限（按 bm25 排序后再截断）
_VALID_BROWSE_SORTS = frozenset({"recent", "score"})
_VALID_SEARCH_SORTS = frozenset({"relevance", "recent", "score"})


# ── Helper functions (testable independently) ─────────────────────────────────

def _parse_bearer(auth: Optional[str]) -> Optional[str]:
    """从 ``Authorization`` 头解析 Bearer 令牌；非 Bearer 或空值返回 None。"""
    if auth and auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    return None


def _count_items(rows: list) -> int:
    """交付计量的条数:列表里真正的条目数(工具把报错也装成一条 ``{"error": …}`` 返回,不算)。"""
    return sum(1 for row in rows if not (isinstance(row, dict) and "error" in row))


def _resolve_scope(resolver, token: Optional[str], *, require_token: bool = True):
    """把访问令牌折算成检索作用域，返回 (ok, source_ids)。

    内容类工具（search/browse/get_article/get_rag_context）必须携带令牌：``/mcp``
    传输层没有登录会话，令牌是唯一的鉴权手段，因此无令牌一律拒绝（ok=False），
    避免任何人连上端口即可读取全库。``list_sources`` 只返回来源目录，可
    ``require_token=False`` 放行。
    """
    if not token:
        return (False, None) if require_token else (True, None)
    if resolver is None:
        return False, None
    source_ids = resolver(token)
    if source_ids is None:
        return False, None
    return True, source_ids


def _default_feed_identity(db_sink: DatabaseStorage, token: str):
    from api.feed_service import resolve_feed_token_identity

    with Session(db_sink.engine) as session:
        return resolve_feed_token_identity(session, token)


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _primary_score_expr(analysis_entity, source_kinds: Optional[dict[str, str]] = None):
    """与 ``content_classification.score_projection`` 1:1 对齐的主分 SQL 表达式。

    ``analysis_entity`` 须使用 ``aliased(ArticleAnalysisRecord)`` 与外层 ``ArticleRecord`` 做
    ``outerjoin``，避免与 ``content_classification.kind_expr`` 内部的 ``ArticleAnalysisRecord``
    标量子查询发生 SQLAlchemy 自动关联冲突。
    """
    news_col = analysis_entity.quality_score
    cv_col = case(
        (
            analysis_entity.content_value_version == CONTENT_VALUE_SCORING_VERSION,
            analysis_entity.content_value,
        ),
        else_=None,
    )
    k_expr = content_classification.kind_expr(source_kinds)
    return case(
        (ArticleRecord.content_type == "podcast_episode", news_col),
        (and_(news_col.is_(None), cv_col.is_(None)), None),
        (news_col.is_(None), cv_col),
        (cv_col.is_(None), news_col),
        (news_col >= content_classification.PRIMARY_NEWS_OVERRIDE, news_col),
        (k_expr.in_(sorted(content_classification.CONTENT_PRIMARY_KINDS)), cv_col),
        else_=news_col,
    )


def _tag_filter_condition(tag_filter: str):
    """按逗号分隔的规范标签 code / 中英文名 / 别名筛选文章。"""
    tokens = [t.strip().casefold() for t in str(tag_filter or "").split(",") if t.strip()]
    if not tokens:
        return None
    alias_hit = exists(
        select(CmsTagAliasRecord.id).where(
            CmsTagAliasRecord.tag_id == CmsTagRecord.id,
            func.lower(CmsTagAliasRecord.alias).in_(tokens),
        )
    )
    return exists(
        select(ArticleTagAssignmentRecord.article_id)
        .join(CmsTagRecord, CmsTagRecord.id == ArticleTagAssignmentRecord.tag_id)
        .where(
            ArticleTagAssignmentRecord.article_id == ArticleRecord.id,
            CmsTagRecord.status == "active",
            or_(
                func.lower(CmsTagRecord.code).in_(tokens),
                func.lower(CmsTagRecord.name_zh).in_(tokens),
                func.lower(CmsTagRecord.name_en).in_(tokens),
                alias_hit,
            ),
        )
    )


def _parse_kinds_or_error(kind: Optional[str]) -> tuple[Optional[list[str]], Optional[str]]:
    if not kind or not str(kind).strip():
        return None, None
    try:
        parsed = content_classification.parse_kind_filter(kind)
    except ValueError as exc:
        valid = ", ".join(content_classification.ITEM_KINDS)
        return None, f"{exc}（可选值: {valid}）"
    return parsed, None


def _source_shape_for(source_id: str, content_type: str, preset_by_id: dict[str, dict], cfg: Optional[SourceConfigRecord]) -> str:
    if cfg is not None:
        return source_catalog.row_shape(cfg)
    meta = preset_by_id.get(source_id)
    if meta is not None:
        return source_catalog.normalize_shape(str(meta.get("shape") or "article")) or "article"
    if content_type in source_catalog.SOCIAL_CONTENT_TYPES:
        return "social"
    if content_type in source_catalog.PODCAST_CONTENT_TYPES:
        return "podcast"
    return "article"


def _list_sources_impl(
    db_sink: DatabaseStorage,
    subscribed_source_ids: Optional[list[str]] = None,
) -> list[dict]:
    """列出对读者可见的数据来源目录（对齐阅读器发现目录可见性口径）。

    - 排除 ``is_template`` 抓取模板、管理面隐藏源、退役源墓碑；
    - 排除临时收录源（``provisional``）与用户私有自定源（``user_rss_*``），除非在当前
      有效令牌的已订阅集合 ``subscribed_source_ids`` 内；
    - 纳入预设源、SourceConfig 配置源（播客/X/RSS/Web）、系统生成源（公共日报预列，
      GitHub 本周精选等有产出后列出）及已有归档的公开源；
    - ``SourceStateRecord`` 按主键 ``source_id`` 关联（修复旧版按 ``fetcher_id`` 串源的问题）。
    """
    preset_list = source_catalog.preset_metadata()
    preset_by_id = {f["id"]: f for f in preset_list if not f.get("is_template")}
    template_set = source_catalog.template_ids()
    tombstones = set(source_catalog.tombstone_ids())
    source_kinds = content_classification.source_default_kinds()
    subscribed_set = set(subscribed_source_ids) if subscribed_source_ids is not None else None

    with Session(db_sink.engine) as session:
        unavailable = source_visibility.reader_unavailable_source_ids(session)
        private_user_ids = user_sources.user_source_ids(session)
        states = {s.source_id: s for s in session.exec(select(SourceStateRecord)).all()}
        configs = {c.source_id: c for c in session.exec(select(SourceConfigRecord)).all()}
        counts_rows = session.exec(
            select(
                ArticleRecord.source_id,
                ArticleRecord.content_type,
                func.count(ArticleRecord.id),
            )
            .where(ArticleRecord.source_id.is_not(None))
            .group_by(ArticleRecord.source_id, ArticleRecord.content_type)
        ).all()

    retired_ids = tombstones | {
        sid for sid, cfg in configs.items() if bool(cfg.retired_at)
    }
    article_counts: dict[str, int] = {}
    primary_ctype: dict[str, tuple[int, str]] = {}
    for sid, ctype, cnt in counts_rows:
        if not sid:
            continue
        n = int(cnt or 0)
        article_counts[sid] = article_counts.get(sid, 0) + n
        if n > primary_ctype.get(sid, (-1, ""))[0]:
            primary_ctype[sid] = (n, ctype or "")

    candidate_ids: list[str] = []
    seen: set[str] = set()

    def _add(sid: str) -> None:
        if not sid or sid in seen or sid in template_set or sid in unavailable:
            return
        is_sub = subscribed_set is not None and sid in subscribed_set
        if sid in retired_ids and not is_sub:
            return
        is_private = sid in private_user_ids or sid.startswith(user_sources.USER_SOURCE_PREFIX)
        if is_private and not is_sub:
            return
        cfg = configs.get(sid)
        if cfg is not None and (cfg.admission_status or "admitted") == "provisional" and not is_sub:
            return
        seen.add(sid)
        candidate_ids.append(sid)

    for sid in preset_by_id:
        _add(sid)
    for sid, cfg in configs.items():
        if (cfg.origin or "") == "system":
            continue
        _add(sid)
    _add(DAILY_BRIEF_SOURCE_ID)
    for sys_id in source_catalog.system_source_ids():
        if article_counts.get(sys_id, 0) > 0 or (subscribed_set is not None and sys_id in subscribed_set):
            _add(sys_id)
    for sid in sorted(article_counts):
        _add(sid)
    if subscribed_set is not None:
        for sid in sorted(subscribed_set):
            _add(sid)

    result: list[dict] = []
    for sid in candidate_ids:
        preset = preset_by_id.get(sid)
        cfg = configs.get(sid)
        sys_meta = source_catalog.system_source_meta(sid)
        archived_ctype = primary_ctype.get(sid, (-1, ""))[1]
        if archived_ctype:
            ctype = archived_ctype
        elif preset and preset.get("content_type"):
            ctype = preset["content_type"]
        elif sys_meta and sys_meta.get("content_type"):
            ctype = sys_meta["content_type"]
        elif cfg is not None:
            ctype = source_catalog.binding_content_type(cfg.source_type, cfg.fetcher_id)
        else:
            ctype = ""

        shape = _source_shape_for(sid, ctype, preset_by_id, cfg if (cfg and (cfg.origin or "") != "system") else None)
        name = (
            (preset and preset.get("name"))
            or (sys_meta and sys_meta.get("name"))
            or (cfg and cfg.name)
            or friendly_source_name(sid)
        )
        icon = (
            (preset and preset.get("icon"))
            or (sys_meta and sys_meta.get("icon"))
            or ("𝕏" if shape == "social" else "")
        )
        state = states.get(sid)
        default_kind = content_classification.source_kind_prior(sid, ctype, source_kinds)
        result.append({
            "source_id": sid,
            "name": name,
            "icon": icon or "",
            "content_type": ctype,
            "shape": shape,
            "default_kind": default_kind,
            "article_count": article_counts.get(sid, 0),
            "last_fetch_time": state.last_completed_at if state else None,
            "last_fetch_status": state.status if state else None,
            "subscribed": (sid in subscribed_set) if subscribed_set is not None else None,
        })
    return result


def _is_public_visible_source(db_sink: DatabaseStorage, source_id: str) -> bool:
    """判断 ``source_id`` 是否属于公开可见目录源（严格排除隐藏源与任何 ``user_rss_*`` 私有源）。"""
    sid = (source_id or "").strip()
    if not sid or sid.startswith(user_sources.USER_SOURCE_PREFIX):
        return False
    visible = {item["source_id"] for item in _list_sources_impl(db_sink, subscribed_source_ids=None)}
    return sid in visible


def _batch_load_intelligence(
    session: Session,
    records: list[ArticleRecord],
) -> tuple[dict[str, ArticleAnalysisRecord], dict[str, list[dict]], dict[str, str]]:
    if not records:
        return {}, {}, content_classification.source_default_kinds()
    article_ids = [r.id for r in records]
    analyses = {
        row.article_id: row
        for row in session.exec(
            select(ArticleAnalysisRecord).where(ArticleAnalysisRecord.article_id.in_(article_ids))
        ).all()
    }
    tags_by_article: dict[str, list[dict]] = {aid: [] for aid in article_ids}
    tag_rows = session.exec(
        select(ArticleTagAssignmentRecord, CmsTagRecord)
        .join(CmsTagRecord, CmsTagRecord.id == ArticleTagAssignmentRecord.tag_id)
        .where(
            ArticleTagAssignmentRecord.article_id.in_(article_ids),
            CmsTagRecord.status == "active",
        )
        .order_by(
            ArticleTagAssignmentRecord.article_id,
            ArticleTagAssignmentRecord.is_primary.desc(),
            ArticleTagAssignmentRecord.relevance.desc(),
            CmsTagRecord.code,
        )
    ).all()
    for assignment, tag in tag_rows:
        tags_by_article.setdefault(assignment.article_id, []).append({
            "code": tag.code,
            "name_zh": tag.name_zh,
            "name_en": tag.name_en,
            "kind": tag.kind,
            "is_primary": bool(assignment.is_primary),
            "relevance": float(assignment.relevance) if assignment.relevance is not None else None,
        })
    return analyses, tags_by_article, content_classification.source_default_kinds()


def _extract_ai_summary(record: ArticleRecord, analysis: Optional[ArticleAnalysisRecord]) -> Optional[str]:
    if analysis is not None and (
        getattr(analysis, "status", None) == "succeeded"
        or getattr(analysis, "analyzed_at", None) is not None
    ):
        text_val = str(getattr(analysis, "summary", "") or "").strip()
        if text_val:
            return text_val
    try:
        ext = json.loads(record.extensions_json or "{}")
        if isinstance(ext, dict):
            val = ext.get("summary_zh")
            if isinstance(val, str) and val.strip():
                return val.strip()
    except (TypeError, ValueError):
        pass
    return None


def _extract_social_zh(record: ArticleRecord) -> Optional[dict]:
    if record.content_type != "social_post":
        return None
    try:
        ext = json.loads(record.extensions_json or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(ext, dict):
        return None
    from services.reader_ai import cached_social_translation

    return cached_social_translation(record.content or "", ext)


def _extract_relevant_excerpt(body: str, terms: list[str], max_chars: int) -> str:
    """在正文中定位首个命中词所在的上下文窗口；首段即命中或无词命中时返回开头片段。"""
    cleaned = " ".join((body or "").split()) if max_chars <= 300 else (body or "").strip()
    if not cleaned or len(cleaned) <= max_chars:
        return cleaned
    lowered = (normalize_for_search(cleaned) or cleaned).casefold()
    best_pos: Optional[int] = None
    for raw_term in terms:
        norm = (normalize_for_search(raw_term) or raw_term).strip().casefold()
        for token in [norm, *norm.split()]:
            if not token:
                continue
            pos = lowered.find(token)
            if pos != -1 and (best_pos is None or pos < best_pos):
                best_pos = pos
    if best_pos is None or best_pos < max_chars * 2 // 3:
        return cleaned[:max_chars]
    lead = max(40, max_chars // 4)
    start = max(0, best_pos - lead)
    end = min(len(cleaned), start + max_chars)
    if end - start < max_chars:
        start = max(0, end - max_chars)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(cleaned) else ""
    return f"{prefix}{cleaned[start:end].strip()}{suffix}"


def _serialize_mcp_article_summary(
    record: ArticleRecord,
    *,
    analysis: Optional[ArticleAnalysisRecord],
    tags: list[dict],
    source_kinds: dict[str, str],
    include_snippet: bool = False,
    search_terms: Optional[list[str]] = None,
) -> dict[str, Any]:
    classification = content_classification.classify_item(
        source_id=record.source_id,
        source_url=record.source_url,
        content_type=record.content_type,
        content_genre=getattr(analysis, "content_genre", None),
        source_kinds=source_kinds,
        content_kind=getattr(analysis, "content_kind", None),
    )
    scores = content_classification.score_projection(
        content_type=record.content_type,
        kind=classification.kind,
        analysis=analysis,
    )
    ai_summary = _extract_ai_summary(record, analysis)
    item: dict[str, Any] = {
        "id": record.id,
        "title": record.title,
        "title_zh": cached_title(record),
        "source_id": record.source_id,
        "source_name": friendly_source_name(record.source_id or ""),
        "content_type": record.content_type,
        "kind": classification.kind,
        "event_type": classification.event_type,
        "publish_date": record.publish_date,
        "source_url": record.source_url,
        "quality_score": getattr(analysis, "quality_score", None) if analysis is not None else None,
        "news_value": scores["news_value"],
        "content_value": scores["content_value"],
        "primary_score": scores["primary_score"],
        "primary_dimension": scores["primary_dimension"],
        "ai_summary": ai_summary,
        "tags": tags,
    }
    social_zh = _extract_social_zh(record)
    if social_zh is not None:
        item["social_zh"] = social_zh
    if include_snippet:
        body = delivery_body(record)
        snippet = _extract_relevant_excerpt(body, search_terms or [], 240)
        item["summary"] = snippet or (ai_summary or "")[:240]
    return item


def _browse_articles_impl(
    db_sink: DatabaseStorage,
    source_id: Optional[str] = None,
    source_ids: Optional[list[str]] = None,
    content_type: Optional[str] = None,
    kind: Optional[str] = None,
    tag_code: Optional[str] = None,
    min_score: Optional[float] = None,
    sort_by: str = "recent",
    publish_date_start: Optional[str] = None,
    publish_date_end: Optional[str] = None,
    has_content: Optional[bool] = None,
    limit: int = 20,
    skip: int = 0,
) -> list[dict]:
    parsed_kinds, kind_err = _parse_kinds_or_error(kind)
    if kind_err:
        return [{"error": kind_err}]
    sort_mode = (sort_by or "recent").strip().lower()
    if sort_mode not in _VALID_BROWSE_SORTS:
        return [{"error": f"sort_by 取值无效: {sort_by}（可选值: recent, score）"}]

    effective_limit = min(max(int(limit), 1), 100)
    safe_skip = max(int(skip), 0)
    source_kinds = content_classification.source_default_kinds()

    with Session(db_sink.engine) as session:
        q = select(ArticleRecord)
        analysis_alias = aliased(ArticleAnalysisRecord)
        needs_analysis_join = min_score is not None or sort_mode == "score"
        p_score = _primary_score_expr(analysis_alias, source_kinds) if needs_analysis_join else None
        if needs_analysis_join:
            q = q.outerjoin(analysis_alias, analysis_alias.article_id == ArticleRecord.id)

        if source_ids is not None:
            # 订阅范围白名单：空列表显式匹配不到任何记录。
            q = q.where(ArticleRecord.source_id.in_(source_ids or ["__none__"]))
        if source_id:
            # 修复旧版 elif 死分支：携带令牌时必须同时按 source_id 收窄到目标来源。
            q = q.where(ArticleRecord.source_id == source_id.strip())
        if content_type:
            q = q.where(ArticleRecord.content_type == content_type)
        if parsed_kinds:
            q = q.where(content_classification.kind_condition(parsed_kinds, source_kinds))
        if tag_code:
            tag_cond = _tag_filter_condition(tag_code)
            if tag_cond is not None:
                q = q.where(tag_cond)
        if min_score is not None and p_score is not None:
            q = q.where(p_score.is_not(None), p_score >= float(min_score))
        if publish_date_start:
            q = q.where(ArticleRecord.publish_date >= publish_date_start)
        if publish_date_end:
            end = publish_date_end if "T" in publish_date_end else f"{publish_date_end}T23:59:59"
            q = q.where(ArticleRecord.publish_date <= end)
        if has_content is True:
            q = q.where(ArticleRecord.has_content == True)  # noqa: E712
        elif has_content is False:
            q = q.where(ArticleRecord.has_content == False)  # noqa: E712

        if sort_mode == "score" and p_score is not None:
            q = q.order_by(
                case((p_score.is_(None), 1), else_=0).asc(),
                p_score.desc(),
                ArticleRecord.publish_date.desc(),
            )
        else:
            q = q.order_by(ArticleRecord.publish_date.desc())

        records = list(session.exec(q.offset(safe_skip).limit(effective_limit)).all())
        analyses, tags_by_id, _ = _batch_load_intelligence(session, records)

    return [
        _serialize_mcp_article_summary(
            r,
            analysis=analyses.get(r.id),
            tags=tags_by_id.get(r.id, []),
            source_kinds=source_kinds,
            include_snippet=False,
        )
        for r in records
    ]


def _get_article_impl(
    db_sink: DatabaseStorage,
    article_id: str,
    source_ids: Optional[list[str]] = None,
) -> dict:
    with Session(db_sink.engine) as session:
        record = session.get(ArticleRecord, article_id)
        if not record:
            return {"error": f"Article '{article_id}' not found."}
        if source_ids is not None and record.source_id not in set(source_ids):
            return {"error": "article is outside the subscription scope"}
        analyses, tags_by_id, source_kinds = _batch_load_intelligence(session, [record])

    summary_payload = _serialize_mcp_article_summary(
        record,
        analysis=analyses.get(record.id),
        tags=tags_by_id.get(record.id, []),
        source_kinds=source_kinds,
        include_snippet=False,
    )
    return {
        **summary_payload,
        "content": delivery_body(record),
        "extensions": delivery_metadata(record),
    }


def _collect_search_terms(query: Optional[str], queries: Optional[list[str]]) -> list[str]:
    raw: list[str] = []
    if query and str(query).strip():
        raw.append(str(query).strip())
    for item in queries or []:
        if isinstance(item, str) and item.strip():
            raw.append(item.strip())
    return list(dict.fromkeys(raw))


def _fts_match_ranked(session: Session, fts_match: str) -> Optional[dict[int, float]]:
    """FTS5 相关性打分：标题列权重 10.0、正文列权重 1.0（返回值越小越相关）。"""
    try:
        rows = session.connection().execute(
            text(f"SELECT rowid, bm25({FTS_TABLE}, 10.0, 1.0) FROM {FTS_TABLE} WHERE {FTS_TABLE} MATCH :q"),
            {"q": fts_match},
        ).all()
        return {int(r[0]): float(r[1]) for r in rows}
    except Exception as exc:  # noqa: BLE001
        logger.warning("MCP FTS MATCH 执行失败，回退 LIKE：%s", exc)
        return None


def _short_word_condition(word: str):
    """短于 3 字符的关键词（如 AI / RL / o3 / 豆包）：匹配标题、正文或规范标签。"""
    norm = (normalize_for_search(word) or word).strip()
    escaped_lower = f"%{_escape_like(norm.casefold())}%"
    tag_hit = exists(
        select(ArticleTagAssignmentRecord.article_id)
        .join(CmsTagRecord, CmsTagRecord.id == ArticleTagAssignmentRecord.tag_id)
        .where(
            ArticleTagAssignmentRecord.article_id == ArticleRecord.id,
            CmsTagRecord.status == "active",
            or_(
                func.lower(CmsTagRecord.code).like(escaped_lower, escape="\\"),
                func.lower(CmsTagRecord.name_zh).like(escaped_lower, escape="\\"),
                func.lower(CmsTagRecord.name_en).like(escaped_lower, escape="\\"),
                exists(
                    select(CmsTagAliasRecord.id).where(
                        CmsTagAliasRecord.tag_id == CmsTagRecord.id,
                        func.lower(CmsTagAliasRecord.alias).like(escaped_lower, escape="\\"),
                    )
                ),
            ),
        )
    )
    return or_(
        func.lower(ArticleRecord.title).like(escaped_lower, escape="\\"),
        func.lower(func.coalesce(ArticleRecord.content, "")).like(escaped_lower, escape="\\"),
        tag_hit,
    )


def _fts_hit_records(
    db_sink: DatabaseStorage,
    query: str = "",
    *,
    queries: Optional[list[str]] = None,
    top_k: int = 10,
    content_type: Optional[str] = None,
    kind: Optional[str] = None,
    tag_code: Optional[str] = None,
    min_score: Optional[float] = None,
    sort_by: str = "relevance",
    source_id: Optional[str] = None,
    source_ids: Optional[list[str]] = None,
    publish_date_gte: Optional[str] = None,
    publish_date_lte: Optional[str] = None,
) -> list[ArticleRecord]:
    """FTS5 全文检索（bm25 相关性 + 多词并集 + 短词补召回）+ 元数据与评分过滤。"""
    terms = _collect_search_terms(query, queries)
    if not terms:
        return []
    parsed_kinds, kind_err = _parse_kinds_or_error(kind)
    if kind_err:
        return []
    effective_top_k = min(max(int(top_k), 1), 100)
    sort_mode = (sort_by or "relevance").strip().lower()
    if sort_mode not in _VALID_SEARCH_SORTS:
        sort_mode = "relevance"
    source_kinds = content_classification.source_default_kinds()

    with Session(db_sink.engine) as session:
        base_filters = []
        if source_ids is not None:
            unique_ids = [sid for sid in dict.fromkeys(source_ids) if sid]
            if not unique_ids:
                return []
            base_filters.append(ArticleRecord.source_id.in_(unique_ids))
        if source_id:
            base_filters.append(ArticleRecord.source_id == source_id.strip())
        if content_type:
            base_filters.append(ArticleRecord.content_type == content_type)
        if parsed_kinds:
            base_filters.append(content_classification.kind_condition(parsed_kinds, source_kinds))
        if tag_code:
            tag_cond = _tag_filter_condition(tag_code)
            if tag_cond is not None:
                base_filters.append(tag_cond)
        if publish_date_gte:
            base_filters.append(ArticleRecord.publish_date >= publish_date_gte)
        if publish_date_lte:
            end = publish_date_lte if "T" in publish_date_lte else f"{publish_date_lte}T23:59:59"
            base_filters.append(ArticleRecord.publish_date <= end)

        rowid_col = literal_column("articles.rowid")
        use_fts = fts_available(session)

        ranks: dict[int, float] = {}
        hit_counts: dict[int, int] = {}
        unconstrained_rids: set[int] = set()
        short_term_groups: list[list[str]] = []
        constrained_groups: list[tuple[set[int], list[str]]] = []

        def _merge_hits(hits: dict[int, float]) -> None:
            for rid, rnk in hits.items():
                hit_counts[rid] = hit_counts.get(rid, 0) + 1
                if rid not in ranks or rnk < ranks[rid]:
                    ranks[rid] = rnk

        for term in terms:
            if not use_fts:
                words = [w for w in term.split() if w]
                if words:
                    short_term_groups.append(words)
                continue
            fts_match, short_words = build_search_components(term)
            if fts_match is None:
                if short_words:
                    short_term_groups.append(short_words)
                continue
            hits = _fts_match_ranked(session, fts_match)
            if hits is None:
                words = [w for w in term.split() if w]
                if words:
                    short_term_groups.append(words)
                continue
            # 单串多词严格 AND 零命中时，自动拆分子词做并集召回并按命中词数加权，避免 Agent 堆砌多词直接空手而归。
            if not hits and len(terms) == 1 and len(term.split()) > 1:
                for sub_word in dict.fromkeys(term.split()):
                    sub_match, sub_short = build_search_components(sub_word)
                    if sub_match is not None:
                        sub_hits = _fts_match_ranked(session, sub_match) or {}
                        unconstrained_rids.update(sub_hits.keys())
                        _merge_hits(sub_hits)
                    elif sub_short:
                        short_term_groups.append(sub_short)
                continue

            if short_words:
                if hits:
                    constrained_groups.append((set(hits.keys()), short_words))
            else:
                unconstrained_rids.update(hits.keys())
            _merge_hits(hits)

        match_clauses = []
        # 命中任一不带短词约束 FTS 词项的 rowid 直接入选（多 queries 并集时不互相捆绑短词约束）
        pure_fts_rids = [rid for rid in sorted(ranks, key=ranks.get) if rid in unconstrained_rids][:_SEARCH_MAX_ROWIDS]
        if pure_fts_rids:
            match_clauses.append(rowid_col.in_(pure_fts_rids))
        for group_rids, s_words in constrained_groups:
            capped = sorted(group_rids - unconstrained_rids, key=lambda r: ranks.get(r, 0.0))[:_SEARCH_MAX_ROWIDS]
            if capped:
                match_clauses.append(
                    and_(rowid_col.in_(capped), *[_short_word_condition(w) for w in s_words])
                )
        for s_words in short_term_groups:
            match_clauses.append(and_(*[_short_word_condition(w) for w in s_words]))

        if not match_clauses:
            return []

        analysis_alias = aliased(ArticleAnalysisRecord)
        p_score = _primary_score_expr(analysis_alias, source_kinds)
        stmt = (
            select(
                ArticleRecord.id,
                rowid_col.label("rid"),
                ArticleRecord.publish_date,
                ArticleRecord.title,
                p_score.label("pscore"),
            )
            .outerjoin(analysis_alias, analysis_alias.article_id == ArticleRecord.id)
            .where(*base_filters, or_(*match_clauses))
        )
        if min_score is not None:
            stmt = stmt.where(p_score.is_not(None), p_score >= float(min_score))

        rows = list(session.exec(stmt).all())
        if not rows and constrained_groups:
            # 「长词 + 短词」严格同篇无命中时，优雅放宽短词硬约束，保住长词 FTS 命中结果。
            fallback_rids = sorted(ranks, key=ranks.get)[:_SEARCH_MAX_ROWIDS]
            if fallback_rids:
                stmt_fb = (
                    select(
                        ArticleRecord.id,
                        rowid_col.label("rid"),
                        ArticleRecord.publish_date,
                        ArticleRecord.title,
                        p_score.label("pscore"),
                    )
                    .outerjoin(analysis_alias, analysis_alias.article_id == ArticleRecord.id)
                    .where(*base_filters, rowid_col.in_(fallback_rids))
                )
                if min_score is not None:
                    stmt_fb = stmt_fb.where(p_score.is_not(None), p_score >= float(min_score))
                rows = list(session.exec(stmt_fb).all())

        if not rows:
            return []

        short_flat = [w.casefold() for grp in short_term_groups for w in grp]

        def _effective_rank(row) -> tuple[int, float]:
            rid = int(row[1])
            title_lower = (normalize_for_search(row[3] or "") or "").casefold()
            if rid in ranks:
                return (-hit_counts.get(rid, 1), ranks[rid])
            # 纯短词命中：标题直接包含短词的排在仅正文提及之前。
            title_matched = any(w in title_lower for w in short_flat) if short_flat else False
            return (0 if title_matched else 1, 0.0 if title_matched else 10.0)

        # 稳定排序：次序日期倒序，再按指定主序重排。
        rows.sort(key=lambda r: (r[2] or ""), reverse=True)
        if sort_mode == "score":
            rows.sort(key=lambda r: (r[4] is None, -(float(r[4]) if r[4] is not None else -1.0), _effective_rank(r)))
        elif sort_mode == "relevance":
            rows.sort(key=_effective_rank)

        ordered_ids = [r[0] for r in rows[:effective_top_k]]
        by_id = {
            rec.id: rec
            for rec in session.exec(select(ArticleRecord).where(ArticleRecord.id.in_(ordered_ids))).all()
        }
        return [by_id[aid] for aid in ordered_ids if aid in by_id]


async def _search_articles_impl(
    db_sink: DatabaseStorage,
    query: str = "",
    top_k: int = 10,
    content_type: Optional[str] = None,
    source_id: Optional[str] = None,
    source_ids: Optional[list[str]] = None,
    publish_date_gte: Optional[str] = None,
    *,
    queries: Optional[list[str]] = None,
    kind: Optional[str] = None,
    tag_code: Optional[str] = None,
    min_score: Optional[float] = None,
    sort_by: str = "relevance",
    publish_date_lte: Optional[str] = None,
) -> list[dict]:
    parsed_kinds, kind_err = _parse_kinds_or_error(kind)
    if kind_err:
        return [{"error": kind_err}]
    if (sort_by or "relevance").strip().lower() not in _VALID_SEARCH_SORTS:
        return [{"error": f"sort_by 取值无效: {sort_by}（可选值: relevance, recent, score）"}]

    terms = _collect_search_terms(query, queries)
    if not terms:
        return []
    records = _fts_hit_records(
        db_sink,
        query,
        queries=queries,
        top_k=top_k,
        content_type=content_type,
        kind=kind if parsed_kinds else None,
        tag_code=tag_code,
        min_score=min_score,
        sort_by=sort_by,
        source_id=source_id,
        source_ids=source_ids,
        publish_date_gte=publish_date_gte,
        publish_date_lte=publish_date_lte,
    )
    with Session(db_sink.engine) as session:
        analyses, tags_by_id, source_kinds = _batch_load_intelligence(session, records)

    return [
        _serialize_mcp_article_summary(
            r,
            analysis=analyses.get(r.id),
            tags=tags_by_id.get(r.id, []),
            source_kinds=source_kinds,
            include_snippet=True,
            search_terms=terms,
        )
        for r in records
    ]


def _rag_context_parts(
    db_sink: DatabaseStorage,
    query: str = "",
    top_k: int = 8,
    max_chars: int = 4000,
    content_type: Optional[str] = None,
    source_id: Optional[str] = None,
    source_ids: Optional[list[str]] = None,
    publish_date_gte: Optional[str] = None,
    *,
    queries: Optional[list[str]] = None,
    kind: Optional[str] = None,
    tag_code: Optional[str] = None,
    min_score: Optional[float] = None,
    publish_date_lte: Optional[str] = None,
) -> list[str]:
    """检索并组装上下文片段(一篇一段);拼接交给调用方——工具还要按片段数记交付计量。"""
    terms = _collect_search_terms(query, queries)
    if not terms:
        return []
    effective_top_k = min(max(int(top_k), 1), 50)
    safe_max_chars = min(max(int(max_chars), 200), 32000)

    records = _fts_hit_records(
        db_sink,
        query,
        queries=queries,
        top_k=effective_top_k,
        content_type=content_type,
        kind=kind,
        tag_code=tag_code,
        min_score=min_score,
        source_id=source_id,
        source_ids=source_ids,
        publish_date_gte=publish_date_gte,
        publish_date_lte=publish_date_lte,
    )
    if not records:
        return []
    with Session(db_sink.engine) as session:
        analyses, tags_by_id, source_kinds = _batch_load_intelligence(session, records)

    parts: list[str] = []
    total_chars = 0
    for rank, record in enumerate(records, start=1):
        analysis = analyses.get(record.id)
        tags = tags_by_id.get(record.id, [])
        classification = content_classification.classify_item(
            source_id=record.source_id,
            source_url=record.source_url,
            content_type=record.content_type,
            content_genre=getattr(analysis, "content_genre", None),
            source_kinds=source_kinds,
            content_kind=getattr(analysis, "content_kind", None),
        )
        scores = content_classification.score_projection(
            content_type=record.content_type,
            kind=classification.kind,
            analysis=analysis,
        )
        source_name = friendly_source_name(record.source_id or "")
        pub_date = (record.publish_date or "")[:10]
        header_bits = [f"[{rank}] 来源: {source_name}", f"日期: {pub_date}"]
        if classification.kind_label:
            header_bits.append(f"类型: {classification.kind_label}")
        if scores["primary_score"] is not None:
            header_bits.append(f"评分: {scores['primary_score']:.1f}")
        header_line = " | ".join(header_bits)

        meta_lines = [header_line, f"标题: {record.title}", f"链接: {record.source_url}"]
        if tags:
            tag_labels = ", ".join(t["name_zh"] or t["code"] for t in tags[:5])
            meta_lines.append(f"标签: {tag_labels}")
        ai_summary = _extract_ai_summary(record, analysis)
        if ai_summary:
            meta_lines.append(f"AI摘要: {ai_summary}")

        excerpt = _extract_relevant_excerpt(delivery_body(record).strip(), terms, 1500)
        block = "\n".join(meta_lines) + f"\n\n{excerpt}"
        if total_chars + len(block) > safe_max_chars and parts:
            break
        parts.append(block)
        total_chars += len(block)

    return parts


async def _get_rag_context_impl(
    db_sink: DatabaseStorage,
    query: str = "",
    top_k: int = 8,
    max_chars: int = 4000,
    content_type: Optional[str] = None,
    source_id: Optional[str] = None,
    source_ids: Optional[list[str]] = None,
    publish_date_gte: Optional[str] = None,
    context_separator: str = "\n\n---\n\n",
    *,
    queries: Optional[list[str]] = None,
    kind: Optional[str] = None,
    tag_code: Optional[str] = None,
    min_score: Optional[float] = None,
    publish_date_lte: Optional[str] = None,
) -> str:
    return context_separator.join(
        _rag_context_parts(
            db_sink,
            query,
            top_k=top_k,
            max_chars=max_chars,
            content_type=content_type,
            source_id=source_id,
            source_ids=source_ids,
            publish_date_gte=publish_date_gte,
            queries=queries,
            kind=kind,
            tag_code=tag_code,
            min_score=min_score,
            publish_date_lte=publish_date_lte,
        )
    )


def _get_hot_events_impl(
    db_sink: DatabaseStorage,
    *,
    window_hours: int = event_board.READER_WINDOW_HOURS,
    limit: int = event_board.BOARD_LIMIT,
    include_members: bool = True,
) -> dict[str, Any]:
    if not 1 <= int(window_hours) <= event_board.MAX_WINDOW_HOURS:
        return {"error": f"窗口须在 1 到 {event_board.MAX_WINDOW_HOURS} 小时之间"}
    if not 1 <= int(limit) <= event_board.BOARD_LIMIT:
        return {"error": f"最多返回 {event_board.BOARD_LIMIT} 件"}
    with Session(db_sink.engine) as session:
        board = event_board.read_board(
            session,
            window_hours=int(window_hours),
            limit=int(limit),
            include_members=bool(include_members),
        )
    return {"status": "success", "count": len(board["items"]), **board}


def _get_event_detail_impl(
    db_sink: DatabaseStorage,
    event_id: int,
    *,
    window_hours: int = event_board.READER_WINDOW_HOURS,
) -> dict[str, Any]:
    if not 1 <= int(window_hours) <= event_board.MAX_WINDOW_HOURS:
        return {"error": f"窗口须在 1 到 {event_board.MAX_WINDOW_HOURS} 小时之间"}
    with Session(db_sink.engine) as session:
        result = event_board.read_event(session, int(event_id), window_hours=int(window_hours))
    if result is None:
        return {"error": f"Event '{event_id}' not found.", "error_code": "event_not_found"}
    return {"status": "success", "event": result}


# ── FastMCP server factory ────────────────────────────────────────────────────

def build_mcp_app(
    db_sink: DatabaseStorage,
    subscription_resolver=None,
    usage_recorder=None,
    usage_identity=None,
    feed_identity_resolver=None,
) -> FastMCP:
    """构建 FastMCP 实例。"""
    mcp = FastMCP(
        "dorami-archive",
        instructions=(
            "哆啦美·AI 资讯阅读与归档中枢 MCP Server —— 提供多源热点事件榜、"
            "带双评分与 AI 摘要的文章检索浏览及上下文组装。若客户端已在请求头配置 "
            "Authorization: Bearer dfeed_...，调用工具时无需显式传 subscription_token。"
        ),
        streamable_http_path="/",
        # Public transport: content access is token-scoped, not trusted by Host.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    def _token_from_header() -> Optional[str]:
        try:
            request = mcp.get_context().request_context.request
            auth = request.headers.get("authorization") if request else None
        except Exception:
            return None
        return _parse_bearer(auth)

    def _resolve_subscription_scope(subscription_token: Optional[str]):
        """返回 (ok, source_ids, token, identity)。内容类工具必须携带有效令牌，否则 ok=False。"""
        token = subscription_token or _token_from_header()
        ok, source_ids = _resolve_scope(subscription_resolver, token, require_token=True)
        identity = None
        if ok and token and usage_identity is not None:
            try:
                identity = usage_identity(token)
            except Exception:  # noqa: BLE001 - 计量不阻断工具
                logger.warning("MCP 交付计量解析身份失败(不影响工具)", exc_info=True)
        return ok, source_ids, token, identity

    def _resolve_feed_identity(subscription_token: Optional[str]):
        """仅接受 ``dfeed_`` 个人聚合令牌（热点事件榜等全站/用户级工具专用）。"""
        token = subscription_token or _token_from_header()
        if not token:
            return False, None, None
        resolver = feed_identity_resolver or (lambda tok: _default_feed_identity(db_sink, tok))
        try:
            identity = resolver(token)
        except Exception:  # noqa: BLE001
            logger.warning("MCP 校验个人聚合令牌失败", exc_info=True)
            identity = None
        if identity is None:
            return False, token, None
        return True, token, identity

    def _record_usage(token: Optional[str], identity, tool: str, items: int, ok: bool) -> None:
        if usage_recorder is None or not token:
            return
        try:
            usage_recorder(token, identity, tool, items, ok)
        except Exception:  # noqa: BLE001 - 计量不阻断工具
            logger.warning("MCP 交付计量回调失败(不影响工具):%s", tool, exc_info=True)

    def _unsubscribed_public_source_hint(source_id: Optional[str], scope_ids: Optional[list[str]]) -> Optional[dict]:
        sid = (source_id or "").strip()
        if not sid or scope_ids is None or sid in set(scope_ids):
            return None
        if _is_public_visible_source(db_sink, sid):
            return {
                "error": f"来源 '{sid}' 存在，但不在你当前令牌的已订阅范围内；请先在哆啦美订阅该来源后再查询。",
                "error_code": "source_not_subscribed",
                "source_id": sid,
            }
        return None

    @mcp.tool(annotations=_READONLY_ANNOTATIONS)
    def list_sources(subscription_token: Optional[str] = None) -> list[dict]:
        """列出平台所有可见数据来源（含预设源、精选播客、系统日报/周榜精选）。
        携带访问令牌（请求头 Authorization: Bearer 或入参 subscription_token）时，
        每条来源的 subscribed 字段会标明你当前是否已订阅该来源。
        List visible data sources (articles, social, podcasts, system digests).
        """
        token = subscription_token or _token_from_header()
        scope_ids = subscription_resolver(token) if (token and subscription_resolver) else None
        return _list_sources_impl(db_sink, subscribed_source_ids=scope_ids)

    @mcp.tool(annotations=_READONLY_ANNOTATIONS)
    def browse_articles(
        source_id: Optional[str] = None,
        content_type: Optional[str] = None,
        kind: Optional[str] = None,
        tag_code: Optional[str] = None,
        min_score: Optional[float] = None,
        sort_by: str = "recent",
        publish_date_start: Optional[str] = None,
        publish_date_end: Optional[str] = None,
        has_content: Optional[bool] = None,
        limit: int = 20,
        skip: int = 0,
        subscription_token: Optional[str] = None,
    ) -> list[dict]:
        """按条件过滤浏览订阅范围内的文章/推文/播客单集（返回含双评分、AI 摘要、中文译题与规范标签）。
        - kind: 内容类型过滤，可选逗号分隔（news, paper, tutorial, opinion, release, project, digest）。
        - tag_code: 规范标签代码或中英文名过滤（如 topic.agent 或 具身智能）。
        - min_score: 主分下限过滤（如 7.0 仅看高价值内容）。
        - sort_by: recent（按发布时间倒序，默认）或 score（按主分降序）。
        - publish_date_start/end: YYYY-MM-DD；limit 上限 100。
        """
        ok, scope_ids, token, identity = _resolve_subscription_scope(subscription_token)
        if not ok:
            _record_usage(token, identity, "browse_articles", 0, False)
            return [{"error": _TOKEN_REQUIRED_MSG}]
        hint = _unsubscribed_public_source_hint(source_id, scope_ids)
        if hint is not None:
            _record_usage(token, identity, "browse_articles", 0, True)
            return [hint]
        rows = _browse_articles_impl(
            db_sink,
            source_id=source_id,
            source_ids=scope_ids,
            content_type=content_type,
            kind=kind,
            tag_code=tag_code,
            min_score=min_score,
            sort_by=sort_by,
            publish_date_start=publish_date_start,
            publish_date_end=publish_date_end,
            has_content=has_content,
            limit=limit,
            skip=skip,
        )
        _record_usage(token, identity, "browse_articles", _count_items(rows), True)
        return rows

    @mcp.tool(annotations=_READONLY_ANNOTATIONS)
    def get_article(article_id: str, subscription_token: Optional[str] = None) -> dict:
        """按 ID 获取订阅范围内单篇文章的完整正文、双评分、AI 摘要、规范标签与 extensions 元数据。"""
        ok, scope_ids, token, identity = _resolve_subscription_scope(subscription_token)
        if not ok:
            _record_usage(token, identity, "get_article", 0, False)
            return {"error": _TOKEN_REQUIRED_MSG}
        article = _get_article_impl(db_sink, article_id, source_ids=scope_ids)
        _record_usage(token, identity, "get_article", 0 if "error" in article else 1, True)
        return article

    @mcp.tool(annotations=_READONLY_ANNOTATIONS)
    async def search_articles(
        query: str = "",
        queries: Optional[list[str]] = None,
        top_k: int = 10,
        content_type: Optional[str] = None,
        kind: Optional[str] = None,
        tag_code: Optional[str] = None,
        min_score: Optional[float] = None,
        sort_by: str = "relevance",
        source_id: Optional[str] = None,
        publish_date_gte: Optional[str] = None,
        publish_date_lte: Optional[str] = None,
        subscription_token: Optional[str] = None,
    ) -> list[dict]:
        """全文搜索订阅范围内的内容（支持多关键词中英并集召回、bm25 相关性排序与 <3 字短词如 AI/RL/豆包 补召回）。
        - 推荐传入 queries 列表同时包含中英文同义词（如 ["具身智能", "embodied AI", "robotics"]）以提高跨语种召回率；也可单传 query。
        - kind: 内容类型过滤（news, paper, tutorial, opinion, release, project, digest）。
        - tag_code: 规范标签代码或名称过滤；min_score: 主分下限。
        - sort_by: relevance（相关性优先，默认）、score（高分优先）或 recent（最新优先）。
        """
        ok, scope_ids, token, identity = _resolve_subscription_scope(subscription_token)
        if not ok:
            _record_usage(token, identity, "search_articles", 0, False)
            return [{"error": _TOKEN_REQUIRED_MSG}]
        hint = _unsubscribed_public_source_hint(source_id, scope_ids)
        if hint is not None:
            _record_usage(token, identity, "search_articles", 0, True)
            return [hint]
        hits = await _search_articles_impl(
            db_sink,
            query=query,
            queries=queries,
            top_k=top_k,
            content_type=content_type,
            kind=kind,
            tag_code=tag_code,
            min_score=min_score,
            sort_by=sort_by,
            source_id=source_id,
            source_ids=scope_ids,
            publish_date_gte=publish_date_gte,
            publish_date_lte=publish_date_lte,
        )
        _record_usage(token, identity, "search_articles", _count_items(hits), True)
        return hits

    @mcp.tool(annotations=_READONLY_ANNOTATIONS)
    async def get_rag_context(
        query: str = "",
        queries: Optional[list[str]] = None,
        top_k: int = 8,
        max_chars: int = 4000,
        content_type: Optional[str] = None,
        kind: Optional[str] = None,
        tag_code: Optional[str] = None,
        min_score: Optional[float] = None,
        source_id: Optional[str] = None,
        publish_date_gte: Optional[str] = None,
        publish_date_lte: Optional[str] = None,
        context_separator: str = "\n\n---\n\n",
        subscription_token: Optional[str] = None,
    ) -> str:
        """全文检索后组装结构化上下文字符串（含来源/日期/类型/评分/标签/AI 摘要 + 命中关键词邻文摘录）。
        支持 queries 中英文同义词列表并集召回与 <3 字短词匹配。无命中时返回空字符串。
        """
        ok, scope_ids, token, identity = _resolve_subscription_scope(subscription_token)
        if not ok:
            _record_usage(token, identity, "get_rag_context", 0, False)
            return f"ERROR: {_TOKEN_REQUIRED_MSG}"
        parsed_kinds, kind_err = _parse_kinds_or_error(kind)
        if kind_err:
            return f"ERROR: {kind_err}"
        hint = _unsubscribed_public_source_hint(source_id, scope_ids)
        if hint is not None:
            _record_usage(token, identity, "get_rag_context", 0, True)
            return f"ERROR: {hint['error']}"
        parts = _rag_context_parts(
            db_sink,
            query=query,
            queries=queries,
            top_k=top_k,
            max_chars=max_chars,
            content_type=content_type,
            kind=kind if parsed_kinds else None,
            tag_code=tag_code,
            min_score=min_score,
            source_id=source_id,
            source_ids=scope_ids,
            publish_date_gte=publish_date_gte,
            publish_date_lte=publish_date_lte,
        )
        _record_usage(token, identity, "get_rag_context", len(parts), True)
        return context_separator.join(parts)

    @mcp.tool(annotations=_READONLY_ANNOTATIONS)
    def get_hot_events(
        window_hours: int = event_board.READER_WINDOW_HOURS,
        limit: int = event_board.BOARD_LIMIT,
        include_members: bool = True,
        subscription_token: Optional[str] = None,
    ) -> dict:
        """获取全站多源印证归并后的热点事件榜（不局限于个人订阅范围，适合「这两天 AI 圈有什么大事」）。
        - window_hours: 时间窗口（小时），默认 168（近 7 天），传 48 查看近 2 天热点；范围 1–336。
        - limit: 返回事件数，1–10，默认 10（不足不硬凑）。
        - include_members: 默认 True，一并返回每件事下的全部可见报道与代表稿摘要。
        - 鉴权：需携带 dfeed_ 个人聚合令牌（请求头 Authorization: Bearer 或入参）。
        """
        ok, token, identity = _resolve_feed_identity(subscription_token)
        if not ok:
            _record_usage(token, None, "get_hot_events", 0, False)
            return {"error": _FEED_TOKEN_REQUIRED_MSG}
        payload = _get_hot_events_impl(
            db_sink,
            window_hours=window_hours,
            limit=limit,
            include_members=include_members,
        )
        if "error" not in payload:
            _record_usage(token, identity, "get_hot_events", int(payload.get("count", 0)), True)
        return payload

    @mcp.tool(annotations=_READONLY_ANNOTATIONS)
    def get_event_detail(
        event_id: int,
        window_hours: int = event_board.READER_WINDOW_HOURS,
        subscription_token: Optional[str] = None,
    ) -> dict:
        """按 event_id 获取单个热点事件的完整详情：全部可见成员报道、前序关联事件（story）与后续进展（followups）。
        若旧 event_id 已被合并到新事件，自动返回存活事件并标注 merged_into。需携带 dfeed_ 个人聚合令牌。
        """
        ok, token, identity = _resolve_feed_identity(subscription_token)
        if not ok:
            _record_usage(token, None, "get_event_detail", 0, False)
            return {"error": _FEED_TOKEN_REQUIRED_MSG}
        payload = _get_event_detail_impl(db_sink, event_id=event_id, window_hours=window_hours)
        if "error" not in payload:
            _record_usage(token, identity, "get_event_detail", 1, True)
        return payload

    return mcp
