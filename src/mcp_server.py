from __future__ import annotations

import datetime as dt
import json
import logging
import math
from itertools import zip_longest
from typing import Any, Iterable, Optional

from mcp.server.fastmcp import FastMCP
# 内部模块路径:mcp 顶层与 mcp.server.fastmcp 都不导出 TransportSecuritySettings。
# pyproject 的 mcp<2 上限是这行成立的前提,2.x 会移动该模块。
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from sqlalchemy import (
    and_,
    bindparam,
    case,
    column,
    exists,
    func,
    literal,
    literal_column,
    or_,
    table,
    text,
    union_all,
)
from sqlalchemy.orm import aliased
from sqlmodel import Session, select
from starlette.concurrency import run_in_threadpool

from llm.article_analysis_prompt import CONTENT_VALUE_SCORING_VERSION
from models.analysis_contracts import PersonalDigestStatus, SelectionLane
from models.db import (
    ArticleAnalysisRecord,
    ArticleRecord,
    ArticleTagAssignmentRecord,
    CmsTagAliasRecord,
    CmsTagRecord,
    PersonalDigestEditionRecord,
    PodcastQaIndexRecord,
    PodcastTextArtifactRecord,
    PodcastTextPublicationRecord,
    ReaderFavoriteRecord,
    ReaderSubscriptionRecord,
    SourceConfigRecord,
    SourceStateRecord,
    UserInterestTagRecord,
    UserRecord,
)
from services import (
    content_classification,
    custom_interests,
    digest_selection,
    event_board,
    generation_flows,
    podcast_qa,
    reader_interests,
    source_catalog,
    source_visibility,
    trending_picks,
    user_sources,
)
from services.article_time import SHANGHAI, parse_article_time
from services.daily_brief import DAILY_BRIEF_SOURCE_ID
from services.interest_relevance import public_interest_predicate, public_interest_qualifies
from services.paper_content import delivery_body, delivery_metadata
from services.source_naming import friendly_source_name, friendly_source_names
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
    {
        "name": "get_my_preferences",
        "description": "读取当前用户的订阅来源清单、规范兴趣标签、自定义语义兴趣与今日个人早报就绪状态（需 dfeed_ 个人聚合令牌）",
    },
    {
        "name": "get_personal_brief",
        "description": "读取指定日期（默认今日）已编排的个人定制早报（支持按板块或通道过滤，纯只读不触发生成；需 dfeed_ 个人聚合令牌）",
    },
    {
        "name": "query_interest_matches",
        "description": "跨全站公开可见源检索近期命中当前用户兴趣标签与自定义兴趣的高相关度内容（附命中原因与证据摘录；需 dfeed_ 个人聚合令牌）",
    },
    {
        "name": "get_curated_digest",
        "description": "读取平台精选栏目期次（公共日报 daily_brief 或 GitHub 本周精选 trending_picks；需 dfeed_ 个人聚合令牌）",
    },
    {
        "name": "search_podcast_transcripts",
        "description": "在订阅域已发布的播客原稿（来源逐字稿 / ASR 逐字稿）中检索受限片段窗口并附 AI 速读（零音频下载与付费转写）",
    },
    {
        "name": "list_favorites",
        "description": "按内容形态、来源或关键词浏览与检索当前用户的个人收藏夹（需 dfeed_ 个人聚合令牌）",
    },
]

MCP_PROMPTS_MANIFEST: list[dict[str, str]] = [
    {
        "name": "what_i_care_about",
        "description": "读取你的兴趣标签、自定义兴趣与今日个人早报，汇总近期最值得你关注的 AI 资讯",
    },
    {
        "name": "today_brief",
        "description": "获取今日（或指定日期）的个人定制早报、公共精选日报与重大事件简报",
    },
    {
        "name": "hot_events",
        "description": "盘点近期全站多源印证的 AI 热点事件榜、演进脉络与代表报道",
    },
    {
        "name": "topic_deep_dive",
        "description": "围绕指定技术专题联合检索高分文章、学术论文、热点事件与播客逐字稿片段",
    },
]

_SQL_IN_CHUNK = 500
_MAX_QUERY_GROUPS = 16
_MAX_WORDS_PER_QUERY = 16
_MAX_TAG_FILTERS = 20
_PODCAST_SNIPPET_MAX_PER_EPISODE = 3
_PODCAST_SNIPPET_MAX_CHARS = 800
_SQL_WS_CHARS = content_classification.UNICODE_WHITESPACE
_VALID_BROWSE_SORTS = frozenset({"recent", "score"})
_VALID_SEARCH_SORTS = frozenset({"relevance", "recent", "score"})
_VALID_BRIEF_SECTIONS = frozenset(digest_selection.SECTION_ORDER)
_VALID_BRIEF_LANES = frozenset(lane.value for lane in SelectionLane)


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
    """把访问令牌折算成检索作用域，返回 (ok, source_ids)。"""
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


def _default_explicit_subscribed(db_sink: DatabaseStorage, token: str) -> Optional[list[str]]:
    """在当前 ``db_sink`` 上把令牌折算成真实订阅来源集（管理员零订阅即为 ``[]``，不放大到全库）。"""
    from api.feed_service import (
        resolve_feed_token_owner,
        resolve_subscribed_source_ids,
    )
    from api.sources import subscription_source_ids
    from api.tokens import hash_subscription_token
    from models.db import ReaderSubscriptionRecord

    if not token:
        return None
    token_hash = hash_subscription_token(token)
    with Session(db_sink.engine) as session:
        record = session.exec(
            select(ReaderSubscriptionRecord).where(
                ReaderSubscriptionRecord.token_hash == token_hash,
                ReaderSubscriptionRecord.is_active == True,  # noqa: E712
            )
        ).first()
        if record is not None:
            unavailable = source_visibility.reader_unavailable_source_ids(session)
            return [sid for sid in subscription_source_ids(record) if sid not in unavailable]
        owner = resolve_feed_token_owner(session, token)
        if owner is not None:
            return resolve_subscribed_source_ids(session, owner)
    return None


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _has_nul(*values: Any) -> bool:
    for val in values:
        if isinstance(val, str) and "\x00" in val:
            return True
        if isinstance(val, (list, tuple)) and any(isinstance(x, str) and "\x00" in x for x in val):
            return True
    return False


def _source_ids_filter_clause(unique_ids: list[str], param_name: str = "scoped_sources_json"):
    """将任意规模的来源集合打包为单个 JSON 绑定参数（经 SQLite ``json_each`` 展开），
    避免多分支 ``UNION ALL`` 重复展开大 ``IN (...)`` 触碰 SQLite 32,766 绑定变量上限。"""
    param = bindparam(param_name, json.dumps(unique_ids, ensure_ascii=False))
    subq = select(literal_column("value")).select_from(func.json_each(param))
    return ArticleRecord.source_id.in_(subq)


def _article_ids_filter_clause(unique_ids: list[str], param_name: str = "scoped_articles_json"):
    """将任意规模的文章 ID 集合打包为单个 JSON 绑定参数（经 SQLite ``json_each`` 展开）。"""
    param = bindparam(param_name, json.dumps(unique_ids, ensure_ascii=False))
    subq = select(literal_column("value")).select_from(func.json_each(param))
    return ArticleRecord.id.in_(subq)


def _identity_username(identity: Any) -> Optional[str]:
    if identity is None:
        return None
    if isinstance(identity, str):
        return identity.strip() or None
    if isinstance(identity, dict):
        val = identity.get("username") or identity.get("sub")
        return (str(val).strip() or None) if val else None
    val = getattr(identity, "username", None)
    return (str(val).strip() or None) if val else None


def _default_token_owner(db_sink: DatabaseStorage, token: Optional[str]) -> Optional[str]:
    """解析任意有效读取令牌的归属用户名；无归属旧 ``dsub_`` 返回 ``""``，无法识别返回 ``None``。"""
    from api.feed_service import resolve_feed_token_owner
    from api.tokens import hash_subscription_token

    if not token:
        return None
    token_hash = hash_subscription_token(token)
    with Session(db_sink.engine) as session:
        record = session.exec(
            select(ReaderSubscriptionRecord).where(
                ReaderSubscriptionRecord.token_hash == token_hash,
                ReaderSubscriptionRecord.is_active == True,  # noqa: E712
            )
        ).first()
        if record is not None:
            return (record.owner_username or "").strip()
        owner = resolve_feed_token_owner(session, token)
        if owner is not None:
            return owner.strip()
    return None


def _external_ai_allowed_sources_batch(session: Session, source_ids: Iterable[str]) -> list[str]:
    """批量版 ``user_sources.external_ai_allowed_source_ids``：单次分块预载 ``SourceConfigRecord``，
    剔除含签名/凭证的私有 feed 与无配置行的孤儿 ``user_rss_*``，杜绝 N+1 查询。"""
    ordered = [
        sid
        for sid in dict.fromkeys(str(val or "").strip() for val in source_ids)
        if sid
    ]
    if not ordered:
        return []
    configs: dict[str, SourceConfigRecord] = {}
    for start in range(0, len(ordered), _SQL_IN_CHUNK):
        chunk = ordered[start:start + _SQL_IN_CHUNK]
        for row in session.exec(select(SourceConfigRecord).where(SourceConfigRecord.source_id.in_(chunk))).all():
            configs[row.source_id] = row
    allowed: list[str] = []
    for sid in ordered:
        cfg = configs.get(sid)
        if cfg is None:
            if not user_sources.is_user_source(sid):
                allowed.append(sid)
        elif not user_sources.source_is_credentialed(cfg):
            allowed.append(sid)
    return allowed


def _validate_iso_date(raw: Optional[str], field_name: str = "report_date") -> tuple[Optional[str], Optional[str]]:
    if raw is None or not str(raw).strip():
        return None, None
    val = str(raw).strip()
    if len(val) != 10 or val[4] != "-" or val[7] != "-":
        return None, f"{field_name} 必须为 YYYY-MM-DD 格式"
    try:
        dt.date.fromisoformat(val)
    except ValueError:
        return None, f"{field_name} 日期无效: {raw}（须为合法 YYYY-MM-DD）"
    return val, None


def _to_utc_micro_iso(raw: Optional[str]) -> Optional[str]:
    """将混合格式的 ISO-8601 时间戳（含 Z、显式偏移或旧版上海本地无时区串）精确归一为 6 位微秒 UTC 串。"""
    if not raw or not isinstance(raw, str):
        return None
    try:
        utc_dt = parse_article_time(raw)
    except (ValueError, OverflowError):
        return None
    if utc_dt is None:
        return None
    return (
        f"{utc_dt.year:04d}-{utc_dt.month:02d}-{utc_dt.day:02d}"
        f"T{utc_dt.hour:02d}:{utc_dt.minute:02d}:{utc_dt.second:02d}."
        f"{utc_dt.microsecond:06d}Z"
    )


def _ensure_sqlite_utc_fn(session: Session) -> None:
    """在当前 SQLite 连接上幂等注册确定性微秒级 UTC 归一化标量函数 ``dorami_utc_iso``。"""
    conn = session.connection()
    if conn.dialect.name != "sqlite":
        return
    raw_driver = getattr(conn.connection, "driver_connection", None) or getattr(conn, "connection", None)
    if raw_driver is not None and hasattr(raw_driver, "create_function"):
        raw_driver.create_function("dorami_utc_iso", 1, _to_utc_micro_iso, deterministic=True)


def _date_lower_condition(col, raw_start: str):
    """日期下界过滤：纯日期按日历前缀 ``>=``；完整时间戳两端统一换算为保留 6 位微秒的 UTC 时刻比较。"""
    val = str(raw_start).strip()
    if "T" in val or " " in val:
        target = _to_utc_micro_iso(val)
        if target is not None:
            return func.dorami_utc_iso(col) >= target
    return col >= val


def _date_upper_condition(col, raw_end: str):
    """日期上界过滤：
    - 纯日期 ``YYYY-MM-DD`` 采用严格小于次日零点（``9999-12-31`` 防溢出改用 ``< '9999-12-31~'``）；
    - 完整时间戳两端统一换算为保留 6 位微秒的 UTC 时刻比较（微秒级边界零舍入误差）。
    """
    val = str(raw_end).strip()
    if len(val) == 10 and "T" not in val and " " not in val:
        try:
            parsed_date = dt.date.fromisoformat(val)
        except ValueError:
            parsed_date = None
        if parsed_date is not None:
            try:
                next_day = (parsed_date + dt.timedelta(days=1)).isoformat()
                return col < next_day
            except OverflowError:
                return col < f"{val}~"
    if "T" in val or " " in val:
        target = _to_utc_micro_iso(val)
        if target is not None:
            return func.dorami_utc_iso(col) <= target
    end = val if "T" in val else f"{val}T23:59:59"
    return col <= end


def _primary_score_expr(analysis_entity, source_kinds: Optional[dict[str, str]] = None):
    """与 ``content_classification.score_projection`` 1:1 对齐的主分 SQL 表达式（含空白修剪）。"""
    news_col = analysis_entity.quality_score
    cv_col = case(
        (
            analysis_entity.content_value_version == CONTENT_VALUE_SCORING_VERSION,
            analysis_entity.content_value,
        ),
        else_=None,
    )
    k_expr = content_classification.kind_expr(source_kinds)
    trimmed_ctype = func.trim(func.coalesce(ArticleRecord.content_type, ""), _SQL_WS_CHARS)
    return case(
        (trimmed_ctype == "podcast_episode", news_col),
        (and_(news_col.is_(None), cv_col.is_(None)), None),
        (news_col.is_(None), cv_col),
        (cv_col.is_(None), news_col),
        (news_col >= content_classification.PRIMARY_NEWS_OVERRIDE, news_col),
        (k_expr.in_(sorted(content_classification.CONTENT_PRIMARY_KINDS)), cv_col),
        else_=news_col,
    )


def _parse_tag_tokens_or_error(tag_code: Optional[str]) -> tuple[Optional[list[str]], Optional[str]]:
    if not tag_code or not str(tag_code).strip():
        return None, None
    tokens = list(dict.fromkeys(t.strip().casefold() for t in str(tag_code).split(",") if t.strip()))
    if len(tokens) > _MAX_TAG_FILTERS:
        return None, f"tag_code 最多支持 {_MAX_TAG_FILTERS} 个标签条件"
    return tokens or None, None


def _tag_filter_condition(tokens: Optional[list[str]]):
    """按规范标签 code / 中英文名 / 别名筛选文章。"""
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


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_min_score(min_score: Optional[float]) -> Optional[str]:
    if min_score is None:
        return None
    if isinstance(min_score, bool) or not isinstance(min_score, (int, float)) or not math.isfinite(float(min_score)):
        return "min_score 必须为有限数字"
    return None


def _validate_browse_params(
    *,
    source_id: Optional[str],
    content_type: Optional[str],
    kind: Optional[str],
    tag_code: Optional[str],
    sort_by: str,
    publish_date_start: Optional[str],
    publish_date_end: Optional[str],
    min_score: Optional[float] = None,
) -> Optional[str]:
    if _has_nul(source_id, content_type, kind, tag_code, sort_by, publish_date_start, publish_date_end):
        return "参数中不得包含空字符 (NUL)"
    score_err = _validate_min_score(min_score)
    if score_err:
        return score_err
    _, kind_err = _parse_kinds_or_error(kind)
    if kind_err:
        return kind_err
    _, tag_err = _parse_tag_tokens_or_error(tag_code)
    if tag_err:
        return tag_err
    sort_mode = (sort_by or "recent").strip().lower()
    if sort_mode not in _VALID_BROWSE_SORTS:
        return f"sort_by 取值无效: {sort_by}（可选值: recent, score）"
    return None


def _validate_search_params(
    *,
    query: Optional[str],
    queries: Optional[list[str]],
    source_id: Optional[str],
    content_type: Optional[str],
    kind: Optional[str],
    tag_code: Optional[str],
    sort_by: str = "relevance",
    publish_date_gte: Optional[str] = None,
    publish_date_lte: Optional[str] = None,
    context_separator: str = "",
    max_chars: Optional[int] = None,
    min_score: Optional[float] = None,
) -> Optional[str]:
    if _has_nul(
        query, queries, source_id, content_type, kind, tag_code,
        sort_by, publish_date_gte, publish_date_lte, context_separator,
    ):
        return "参数中不得包含空字符 (NUL)"
    score_err = _validate_min_score(min_score)
    if score_err:
        return score_err
    if max_chars is not None and (not _is_strict_int(max_chars) or int(max_chars) < 0):
        return "max_chars 不能小于 0"
    _, kind_err = _parse_kinds_or_error(kind)
    if kind_err:
        return kind_err
    _, tag_err = _parse_tag_tokens_or_error(tag_code)
    if tag_err:
        return tag_err
    sort_mode = (sort_by or "relevance").strip().lower()
    if sort_mode not in _VALID_SEARCH_SORTS:
        return f"sort_by 取值无效: {sort_by}（可选值: relevance, recent, score）"
    terms = _collect_search_terms(query, queries)
    if len(terms) > _MAX_QUERY_GROUPS:
        return f"查询词组数量不能超过 {_MAX_QUERY_GROUPS} 个"
    for term in terms:
        if len(term.split()) > _MAX_WORDS_PER_QUERY:
            return f"单个查询词组内的分词数不能超过 {_MAX_WORDS_PER_QUERY} 个"
    return None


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
    """列出对读者可见的数据来源目录。

    - 无条件排除 ``is_template`` 抓取模板、管理面隐藏源、退役源与墓碑（MCP 无退订界面，不回流退役源）；
    - 排除临时收录源（``provisional``）与用户私有自定源（``user_rss_*``），除非在当前令牌的真实已订阅集合内；
    - ``subscribed_source_ids`` 为真实订阅集合（管理员未订阅时为 ``[]``，不拿全库检索权限冒充已订阅）。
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
        if not sid or sid in seen or sid in template_set or sid in unavailable or sid in retired_ids:
            return
        is_sub = subscribed_set is not None and sid in subscribed_set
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
    if not sid or "\x00" in sid or sid.startswith(user_sources.USER_SOURCE_PREFIX):
        return False
    visible = {item["source_id"] for item in _list_sources_impl(db_sink, subscribed_source_ids=None)}
    return sid in visible


def _load_records_by_ids(session: Session, ordered_ids: list[str]) -> list[ArticleRecord]:
    if not ordered_ids:
        return []
    by_id: dict[str, ArticleRecord] = {}
    for start in range(0, len(ordered_ids), _SQL_IN_CHUNK):
        chunk = ordered_ids[start:start + _SQL_IN_CHUNK]
        for rec in session.exec(select(ArticleRecord).where(ArticleRecord.id.in_(chunk))).all():
            by_id[rec.id] = rec
    return [by_id[aid] for aid in ordered_ids if aid in by_id]


def _batch_load_intelligence(
    session: Session,
    records: list[ArticleRecord],
) -> tuple[dict[str, ArticleAnalysisRecord], dict[str, list[dict]], dict[str, str], dict[str, str]]:
    source_kinds = content_classification.source_default_kinds()
    if not records:
        return {}, {}, source_kinds, {}
    article_ids = [r.id for r in records]
    analyses: dict[str, ArticleAnalysisRecord] = {}
    tags_by_article: dict[str, list[dict]] = {aid: [] for aid in article_ids}
    for start in range(0, len(article_ids), _SQL_IN_CHUNK):
        chunk = article_ids[start:start + _SQL_IN_CHUNK]
        for row in session.exec(
            select(ArticleAnalysisRecord).where(ArticleAnalysisRecord.article_id.in_(chunk))
        ).all():
            analyses[row.article_id] = row
        tag_rows = session.exec(
            select(ArticleTagAssignmentRecord, CmsTagRecord)
            .join(CmsTagRecord, CmsTagRecord.id == ArticleTagAssignmentRecord.tag_id)
            .where(
                ArticleTagAssignmentRecord.article_id.in_(chunk),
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
    source_names = friendly_source_names([r.source_id or "" for r in records], session=session)
    return analyses, tags_by_article, source_kinds, source_names


def _extract_ai_summary(record: ArticleRecord, analysis: Optional[ArticleAnalysisRecord]) -> Optional[str]:
    """提取对外可交付的 AI 摘要：回退必须经 ``delivery_metadata`` 清洗，避免泄露 #41 论文全文速读私有缓存。"""
    if analysis is not None and (
        getattr(analysis, "status", None) == "succeeded"
        or getattr(analysis, "analyzed_at", None) is not None
    ):
        text_val = str(getattr(analysis, "summary", "") or "").strip()
        if text_val:
            return text_val
    ext = delivery_metadata(record)
    if isinstance(ext, dict):
        val = ext.get("summary_zh")
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_social_zh(record: ArticleRecord) -> Optional[dict]:
    if record.content_type != "social_post":
        return None
    ext = delivery_metadata(record)
    if not isinstance(ext, dict):
        return None
    from services.reader_ai import cached_social_translation

    return cached_social_translation(record.content or "", ext)


def _extract_relevant_excerpt(body: str, terms: list[str], max_chars: int) -> str:
    """在正文中定位首个命中词所在的上下文窗口；首段即命中或无词命中时返回开头片段。"""
    if max_chars <= 0:
        return ""
    cleaned = " ".join((body or "").split()) if max_chars <= 300 else (body or "").strip()
    if not cleaned or len(cleaned) <= max_chars:
        return cleaned
    if max_chars <= 2:
        return cleaned[:max_chars]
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
    inner_budget = max(1, max_chars - 2)
    lead = max(20, inner_budget // 4)
    start = max(0, best_pos - lead)
    end = min(len(cleaned), start + inner_budget)
    if end - start < inner_budget:
        start = max(0, end - inner_budget)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(cleaned) else ""
    out = f"{prefix}{cleaned[start:end].strip()}{suffix}"
    return out[:max_chars]


def _serialize_mcp_article_summary(
    record: ArticleRecord,
    *,
    analysis: Optional[ArticleAnalysisRecord],
    tags: list[dict],
    source_kinds: dict[str, str],
    source_names: Optional[dict[str, str]] = None,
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
    sid = record.source_id or ""
    resolved_source_name = (
        source_names.get(sid) if source_names and sid in source_names else friendly_source_name(sid)
    )
    ai_summary = _extract_ai_summary(record, analysis)
    item: dict[str, Any] = {
        "id": record.id,
        "title": record.title,
        "title_zh": cached_title(record),
        "source_id": record.source_id,
        "source_name": resolved_source_name,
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
    err = _validate_browse_params(
        source_id=source_id,
        content_type=content_type,
        kind=kind,
        tag_code=tag_code,
        sort_by=sort_by,
        publish_date_start=publish_date_start,
        publish_date_end=publish_date_end,
        min_score=min_score,
    )
    if err:
        return [{"error": err}]
    if source_ids is not None:
        clean_scope = [sid for sid in dict.fromkeys(source_ids) if sid]
        if not clean_scope:
            return []
    else:
        clean_scope = None

    parsed_kinds, _ = _parse_kinds_or_error(kind)
    tag_tokens, _ = _parse_tag_tokens_or_error(tag_code)
    sort_mode = (sort_by or "recent").strip().lower()
    effective_limit = min(max(int(limit), 1), 100)
    safe_skip = max(int(skip), 0)
    source_kinds = content_classification.source_default_kinds()

    with Session(db_sink.engine) as session:
        if publish_date_start or publish_date_end:
            _ensure_sqlite_utc_fn(session)
        q = select(ArticleRecord)
        analysis_alias = aliased(ArticleAnalysisRecord)
        needs_analysis_join = min_score is not None or sort_mode == "score"
        p_score = _primary_score_expr(analysis_alias, source_kinds) if needs_analysis_join else None
        if needs_analysis_join:
            q = q.outerjoin(analysis_alias, analysis_alias.article_id == ArticleRecord.id)

        if clean_scope is not None:
            q = q.where(_source_ids_filter_clause(clean_scope))
        if source_id:
            q = q.where(ArticleRecord.source_id == source_id.strip())
        if content_type:
            q = q.where(ArticleRecord.content_type == content_type)
        if parsed_kinds:
            q = q.where(content_classification.kind_condition(parsed_kinds, source_kinds))
        if tag_tokens:
            q = q.where(_tag_filter_condition(tag_tokens))
        if min_score is not None and p_score is not None:
            q = q.where(p_score.is_not(None), p_score >= float(min_score))
        if publish_date_start:
            q = q.where(_date_lower_condition(ArticleRecord.publish_date, publish_date_start))
        if publish_date_end:
            q = q.where(_date_upper_condition(ArticleRecord.publish_date, publish_date_end))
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
        analyses, tags_by_id, _, source_names = _batch_load_intelligence(session, records)

    return [
        _serialize_mcp_article_summary(
            r,
            analysis=analyses.get(r.id),
            tags=tags_by_id.get(r.id, []),
            source_kinds=source_kinds,
            source_names=source_names,
            include_snippet=False,
        )
        for r in records
    ]


def _get_article_impl(
    db_sink: DatabaseStorage,
    article_id: str,
    source_ids: Optional[list[str]] = None,
) -> dict:
    if _has_nul(article_id):
        return {"error": "article_id 参数非法"}
    with Session(db_sink.engine) as session:
        record = session.get(ArticleRecord, article_id)
        if not record:
            return {"error": f"Article '{article_id}' not found."}
        if source_ids is not None and record.source_id not in set(source_ids):
            return {"error": "article is outside the subscription scope"}
        analyses, tags_by_id, source_kinds, source_names = _batch_load_intelligence(session, [record])

    summary_payload = _serialize_mcp_article_summary(
        record,
        analysis=analyses.get(record.id),
        tags=tags_by_id.get(record.id, []),
        source_kinds=source_kinds,
        source_names=source_names,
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


def _short_word_parts(word: str):
    """返回单个短词在标题、规范标签（含别名）、正文三个层级的 SQL 布尔条件。"""
    norm = (normalize_for_search(word) or word).strip()
    escaped_lower = f"%{_escape_like(norm.casefold())}%"
    title_cond = func.lower(func.coalesce(ArticleRecord.title, "")).like(escaped_lower, escape="\\")
    tag_cond = exists(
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
    body_cond = func.lower(func.coalesce(ArticleRecord.content, "")).like(escaped_lower, escape="\\")
    return title_cond, tag_cond, body_cond


def _short_word_condition(word: str):
    t_cond, tag_cond, b_cond = _short_word_parts(word)
    return or_(t_cond, tag_cond, b_cond)


def _fts_hit_records(
    db_sink: DatabaseStorage,
    query: str = "",
    *,
    queries: Optional[list[str]] = None,
    top_k: int = 10,
    cap_top_k: bool = True,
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
    """作用域内 FTS5 全文检索（bm25 相关性 + 多词并集 + 短词标题/标签/正文分级补召回）。

    所有候选查询直接在 SQL 内联接 ``base_filters``（含订阅域、日期、类型、标签、评分下限）：
    1. 域外数据绝不影响域内单串多词 AND→OR 回退判定，也不会通过全局 BM25 预截断挤掉域内命中；
    2. 不构造数千元素的 ``rowid IN (...)``，彻底规避 SQLite 绑定变量上限；
    3. ``hit_counts`` 仅对完整满足整个词组（含组内短词）的文章累计；纯短词按 标题(1) > 标签/别名(2) > 正文(3) 分级。
    """
    if _validate_search_params(
        query=query, queries=queries, source_id=source_id, content_type=content_type,
        kind=kind, tag_code=tag_code, sort_by=sort_by,
        publish_date_gte=publish_date_gte, publish_date_lte=publish_date_lte,
        min_score=min_score,
    ) is not None:
        return []
    terms = _collect_search_terms(query, queries)
    if not terms:
        return []
    raw_k = int(top_k)
    if cap_top_k:
        effective_top_k = min(max(raw_k, 1), 100)
    else:
        if raw_k <= 0:
            return []
        effective_top_k = raw_k

    parsed_kinds, _ = _parse_kinds_or_error(kind)
    tag_tokens, _ = _parse_tag_tokens_or_error(tag_code)
    sort_mode = (sort_by or "relevance").strip().lower()
    source_kinds = content_classification.source_default_kinds()

    with Session(db_sink.engine) as session:
        if publish_date_gte or publish_date_lte:
            _ensure_sqlite_utc_fn(session)
        base_filters = []
        source_scope_clause = None
        if source_ids is not None:
            unique_ids = [sid for sid in dict.fromkeys(source_ids) if sid]
            if not unique_ids:
                return []
            source_scope_clause = _source_ids_filter_clause(unique_ids)
            base_filters.append(source_scope_clause)
        if source_id:
            base_filters.append(ArticleRecord.source_id == source_id.strip())
        if content_type:
            base_filters.append(ArticleRecord.content_type == content_type)
        if parsed_kinds:
            base_filters.append(content_classification.kind_condition(parsed_kinds, source_kinds))
        if tag_tokens:
            base_filters.append(_tag_filter_condition(tag_tokens))
        if publish_date_gte:
            base_filters.append(_date_lower_condition(ArticleRecord.publish_date, publish_date_gte))
        if publish_date_lte:
            base_filters.append(_date_upper_condition(ArticleRecord.publish_date, publish_date_lte))

        rowid_col = literal_column("articles.rowid")
        analysis_alias = aliased(ArticleAnalysisRecord)
        p_score = _primary_score_expr(analysis_alias, source_kinds)
        use_fts = fts_available(session)
        fts_tbl = table(FTS_TABLE, column("rowid"))
        bm25_col = literal_column(f"bm25({FTS_TABLE}, 10.0, 1.0)")
        pub_order = func.coalesce(ArticleRecord.publish_date, "")

        def _short_words_tier_and_match(words: list[str]):
            word_parts = [_short_word_parts(w) for w in words]
            must_match = [or_(t, tg, b) for t, tg, b in word_parts]
            all_title = and_(*[t for t, _, _ in word_parts])
            all_title_or_tag = and_(*[or_(t, tg) for t, tg, _ in word_parts])
            tier_expr = case((all_title, 1), (all_title_or_tag, 2), else_=3)
            return tier_expr, must_match

        def _run_single_term_sql(term: str, *, allow_fts: bool) -> list[str]:
            """单词组快速路径：过滤、排序与 LIMIT 直接下推到同一条 SQL 语句，零中间 rowid 物化。"""
            words = [w for w in term.split() if w]
            if not words:
                return []
            fts_match, short_words = build_search_components(term) if allow_fts else (None, words)
            needs_analysis = min_score is not None or sort_mode == "score"

            if fts_match is not None:
                q = (
                    select(ArticleRecord.id)
                    .select_from(ArticleRecord)
                    .join(fts_tbl, literal_column(f"{FTS_TABLE}.rowid") == rowid_col)
                )
                if needs_analysis:
                    q = q.outerjoin(analysis_alias, analysis_alias.article_id == ArticleRecord.id)
                q = q.where(
                    *base_filters,
                    text(f"{FTS_TABLE} MATCH :fts_q_single").bindparams(
                        bindparam("fts_q_single", fts_match)
                    ),
                    *[_short_word_condition(w) for w in short_words],
                )
                rel_cols = (bm25_col.asc(), pub_order.desc())
            else:
                target_words = short_words or words
                tier_expr, must_match = _short_words_tier_and_match(target_words)
                q = select(ArticleRecord.id).select_from(ArticleRecord)
                if needs_analysis:
                    q = q.outerjoin(analysis_alias, analysis_alias.article_id == ArticleRecord.id)
                q = q.where(*base_filters, *must_match)
                rel_cols = (tier_expr.asc(), pub_order.desc())

            if min_score is not None:
                q = q.where(p_score.is_not(None), p_score >= float(min_score))

            if sort_mode == "recent":
                q = q.order_by(pub_order.desc(), *rel_cols)
            elif sort_mode == "score":
                q = q.order_by(
                    case((p_score.is_(None), 1), else_=0).asc(),
                    p_score.desc(),
                    *rel_cols,
                )
            else:
                q = q.order_by(*rel_cols)

            return list(session.exec(q.limit(effective_top_k)).all())

        def _build_branch(term: str, idx: int, *, allow_fts: bool):
            """为多词组 UNION ALL 构建单个轻量候选分支 (rid, tier, bscore)。
            公共元数据过滤（base_filters / min_score）提取至外层 JOIN 单次执行，不随分支重复展开。"""
            words = [w for w in term.split() if w]
            if not words:
                return None
            fts_match, short_words = build_search_components(term) if allow_fts else (None, words)
            scope_preds = [source_scope_clause] if source_scope_clause is not None else []
            if fts_match is not None:
                pname = f"fts_q_{idx}"
                match_pred = text(f"{FTS_TABLE} MATCH :{pname}").bindparams(bindparam(pname, fts_match))
                if not short_words and not scope_preds:
                    return (
                        select(
                            literal_column(f"{FTS_TABLE}.rowid").label("rid"),
                            literal(0).label("tier"),
                            bm25_col.label("bscore"),
                        )
                        .select_from(fts_tbl)
                        .where(match_pred)
                    )
                return (
                    select(
                        rowid_col.label("rid"),
                        literal(0).label("tier"),
                        bm25_col.label("bscore"),
                    )
                    .select_from(ArticleRecord)
                    .join(fts_tbl, literal_column(f"{FTS_TABLE}.rowid") == rowid_col)
                    .where(
                        *scope_preds,
                        match_pred,
                        *[_short_word_condition(w) for w in short_words],
                    )
                )
            target_words = short_words or words
            tier_expr, must_match = _short_words_tier_and_match(target_words)
            return (
                select(
                    rowid_col.label("rid"),
                    tier_expr.label("tier"),
                    literal(0.0).label("bscore"),
                )
                .select_from(ArticleRecord)
                .where(*scope_preds, *must_match)
            )

        def _run_multi_terms_sql(active_terms: list[str], *, allow_fts: bool) -> list[str]:
            """多词组并集 SQL 下推：UNION ALL → 单次联接 base_filters/min_score → GROUP BY rid → ORDER BY → LIMIT。"""
            if len(active_terms) == 1:
                return _run_single_term_sql(active_terms[0], allow_fts=allow_fts)
            branches = []
            for idx, term in enumerate(active_terms):
                br = _build_branch(term, idx, allow_fts=allow_fts)
                if br is not None:
                    branches.append(br)
            if not branches:
                return []
            if len(branches) == 1:
                return _run_single_term_sql(active_terms[0], allow_fts=allow_fts)

            unioned = union_all(*branches).subquery("cand")
            agg_analysis = aliased(ArticleAnalysisRecord)
            agg_pscore = _primary_score_expr(agg_analysis, source_kinds)
            agg_q = (
                select(
                    unioned.c.rid.label("rid"),
                    func.count().label("hits"),
                    func.min(unioned.c.tier).label("best_tier"),
                    func.coalesce(
                        func.min(case((unioned.c.tier == 0, unioned.c.bscore))),
                        0.0,
                    ).label("best_bscore"),
                )
                .select_from(unioned)
                .join(ArticleRecord, rowid_col == unioned.c.rid)
            )
            if min_score is not None:
                agg_q = agg_q.outerjoin(agg_analysis, agg_analysis.article_id == ArticleRecord.id)
            if base_filters:
                agg_q = agg_q.where(*base_filters)
            if min_score is not None:
                agg_q = agg_q.where(agg_pscore.is_not(None), agg_pscore >= float(min_score))
            agg = agg_q.group_by(unioned.c.rid).subquery("agg")
            outer = (
                select(ArticleRecord.id)
                .select_from(agg)
                .join(ArticleRecord, rowid_col == agg.c.rid)
            )
            if sort_mode == "score":
                outer = outer.outerjoin(analysis_alias, analysis_alias.article_id == ArticleRecord.id)

            rel_order = (
                agg.c.hits.desc(),
                agg.c.best_tier.asc(),
                agg.c.best_bscore.asc(),
                pub_order.desc(),
            )
            if sort_mode == "recent":
                outer = outer.order_by(pub_order.desc(), *rel_order)
            elif sort_mode == "score":
                outer = outer.order_by(
                    case((p_score.is_(None), 1), else_=0).asc(),
                    p_score.desc(),
                    *rel_order,
                )
            else:
                outer = outer.order_by(*rel_order)

            return list(session.exec(outer.limit(effective_top_k)).all())

        def _execute_plan(*, allow_fts: bool) -> list[str]:
            if len(terms) == 1 and len(terms[0].split()) > 1:
                strict_ids = _run_single_term_sql(terms[0], allow_fts=allow_fts)
                if strict_ids:
                    return strict_ids
                # 作用域内完整 AND 零命中时：长词与短词统一进入子词并集 SQL 下推查询。
                sub_words = [w for w in dict.fromkeys(terms[0].split()) if w]
                return _run_multi_terms_sql(sub_words, allow_fts=allow_fts)
            return _run_multi_terms_sql(terms, allow_fts=allow_fts)

        try:
            ordered_ids = _execute_plan(allow_fts=use_fts)
        except Exception as exc:  # noqa: BLE001
            if not use_fts:
                raise
            logger.warning("MCP FTS SQL 下推查询失败，降级 LIKE：%s", exc)
            ordered_ids = _execute_plan(allow_fts=False)

        if not ordered_ids:
            return []
        return _load_records_by_ids(session, ordered_ids)


def _search_articles_sync(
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
    cap_top_k: bool = True,
) -> list[dict]:
    err = _validate_search_params(
        query=query, queries=queries, source_id=source_id, content_type=content_type,
        kind=kind, tag_code=tag_code, sort_by=sort_by,
        publish_date_gte=publish_date_gte, publish_date_lte=publish_date_lte,
        min_score=min_score,
    )
    if err:
        return [{"error": err}]
    terms = _collect_search_terms(query, queries)
    if not terms:
        return []
    records = _fts_hit_records(
        db_sink,
        query,
        queries=queries,
        top_k=top_k,
        cap_top_k=cap_top_k,
        content_type=content_type,
        kind=kind,
        tag_code=tag_code,
        min_score=min_score,
        sort_by=sort_by,
        source_id=source_id,
        source_ids=source_ids,
        publish_date_gte=publish_date_gte,
        publish_date_lte=publish_date_lte,
    )
    with Session(db_sink.engine) as session:
        analyses, tags_by_id, source_kinds, source_names = _batch_load_intelligence(session, records)

    return [
        _serialize_mcp_article_summary(
            r,
            analysis=analyses.get(r.id),
            tags=tags_by_id.get(r.id, []),
            source_kinds=source_kinds,
            source_names=source_names,
            include_snippet=True,
            search_terms=terms,
        )
        for r in records
    ]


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
    cap_top_k: bool = True,
) -> list[dict]:
    return await run_in_threadpool(
        _search_articles_sync,
        db_sink,
        query,
        top_k,
        content_type,
        source_id,
        source_ids,
        publish_date_gte,
        queries=queries,
        kind=kind,
        tag_code=tag_code,
        min_score=min_score,
        sort_by=sort_by,
        publish_date_lte=publish_date_lte,
        cap_top_k=cap_top_k,
    )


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
    context_separator: str = "\n\n---\n\n",
) -> list[str]:
    """检索并组装严格不超过 ``max_chars``（含首块与分隔符）的上下文片段。"""
    if _validate_search_params(
        query=query, queries=queries, source_id=source_id, content_type=content_type,
        kind=kind, tag_code=tag_code, publish_date_gte=publish_date_gte,
        publish_date_lte=publish_date_lte, context_separator=context_separator,
        max_chars=max_chars, min_score=min_score,
    ) is not None:
        return []
    raw_max_chars = int(max_chars)
    if raw_max_chars <= 0:
        return []
    terms = _collect_search_terms(query, queries)
    if not terms:
        return []
    effective_top_k = min(max(int(top_k), 1), 50)
    safe_max_chars = min(raw_max_chars, 32000)
    sep_len = len(context_separator)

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
        analyses, tags_by_id, source_kinds, source_names = _batch_load_intelligence(session, records)

    parts: list[str] = []
    total_chars = 0
    for rank, record in enumerate(records, start=1):
        budget = safe_max_chars - total_chars - (sep_len if parts else 0)
        if budget <= 0:
            break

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
        sid = record.source_id or ""
        source_name = source_names.get(sid) or friendly_source_name(sid)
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
            # 当总预算较小时压缩单条 AI 摘要占比，避免挤占正文摘录或撑破首块。
            summary_cap = max(60, min(len(ai_summary), budget // 3))
            clipped_summary = ai_summary[:summary_cap]
            meta_lines.append(f"AI摘要: {clipped_summary}")

        header_text = "\n".join(meta_lines)
        if parts and budget < len(header_text) + 40:
            break

        if len(header_text) + 2 >= budget:
            block = header_text[:budget]
        else:
            excerpt_budget = min(1500, budget - len(header_text) - 2)
            excerpt = _extract_relevant_excerpt(delivery_body(record).strip(), terms, excerpt_budget)
            block = f"{header_text}\n\n{excerpt}"[:budget]

        if not block:
            break
        total_chars += (sep_len if parts else 0) + len(block)
        parts.append(block)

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
    parts = await run_in_threadpool(
        _rag_context_parts,
        db_sink,
        query,
        top_k,
        max_chars,
        content_type,
        source_id,
        source_ids,
        publish_date_gte,
        queries=queries,
        kind=kind,
        tag_code=tag_code,
        min_score=min_score,
        publish_date_lte=publish_date_lte,
        context_separator=context_separator,
    )
    return context_separator.join(parts)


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


def _latest_ready_brief_date(session: Session, username: str) -> Optional[str]:
    from services import personal_digest_refresh as digest_refresh

    rows = session.exec(
        select(PersonalDigestEditionRecord)
        .where(
            PersonalDigestEditionRecord.owner_username == username,
            PersonalDigestEditionRecord.status.in_([
                PersonalDigestStatus.READY.value,
                PersonalDigestStatus.DEGRADED.value,
            ]),
        )
        .order_by(
            PersonalDigestEditionRecord.report_date.desc(),
            PersonalDigestEditionRecord.revision.desc(),
        )
        .limit(10)
    ).all()
    for row in rows:
        if not digest_refresh.is_empty_preferences_edition(session, row):
            return row.report_date
    return None


def _get_my_preferences_impl(
    db_sink: DatabaseStorage,
    username: str,
) -> dict[str, Any]:
    from api.feed_service import resolve_subscribed_source_ids
    from api.routers import personal_briefs as personal_briefs_router
    from services import personal_digest_refresh as digest_refresh

    preset_list = source_catalog.preset_metadata()
    preset_by_id = {f["id"]: f for f in preset_list if not f.get("is_template")}
    template_set = source_catalog.template_ids()
    tombstones = set(source_catalog.tombstone_ids())
    source_kinds = content_classification.source_default_kinds()

    with Session(db_sink.engine) as session:
        user = session.get(UserRecord, username)
        is_admin = bool(user is not None and user.role == "admin")

        raw_subs = resolve_subscribed_source_ids(session, username)
        unauth = set(user_sources.unauthorized_user_source_ids(session, username, raw_subs))
        scoped_subs = [sid for sid in raw_subs if sid and sid not in unauth and sid not in template_set and sid not in tombstones]
        allowed_subs = _external_ai_allowed_sources_batch(session, scoped_subs)

        configs: dict[str, SourceConfigRecord] = {}
        for start in range(0, len(allowed_subs), _SQL_IN_CHUNK):
            chunk = allowed_subs[start:start + _SQL_IN_CHUNK]
            for cfg in session.exec(select(SourceConfigRecord).where(SourceConfigRecord.source_id.in_(chunk))).all():
                configs[cfg.source_id] = cfg

        active_subs = [
            sid for sid in allowed_subs
            if not (sid in configs and bool(configs[sid].retired_at))
        ]
        primary_ctypes: dict[str, str] = {}
        if active_subs:
            ctype_rows = session.exec(
                select(
                    ArticleRecord.source_id,
                    ArticleRecord.content_type,
                    func.count(ArticleRecord.id),
                )
                .where(_source_ids_filter_clause(active_subs, "pref_sub_sources_json"))
                .group_by(ArticleRecord.source_id, ArticleRecord.content_type)
            ).all()
            best_counts: dict[str, int] = {}
            for sid, ctype, cnt in ctype_rows:
                n = int(cnt or 0)
                if sid and n > best_counts.get(sid, -1):
                    best_counts[sid] = n
                    primary_ctypes[sid] = ctype or ""

        subscribed_sources: list[dict[str, Any]] = []
        for sid in active_subs:
            preset = preset_by_id.get(sid)
            cfg = configs.get(sid)
            sys_meta = source_catalog.system_source_meta(sid)
            ctype = (
                primary_ctypes.get(sid)
                or (preset and preset.get("content_type"))
                or (sys_meta and sys_meta.get("content_type"))
                or (source_catalog.binding_content_type(cfg.source_type, cfg.fetcher_id) if cfg is not None else "")
                or ""
            )
            shape = _source_shape_for(
                sid,
                ctype,
                preset_by_id,
                cfg if (cfg and (cfg.origin or "") != "system") else None,
            )
            name = (
                (preset and preset.get("name"))
                or (sys_meta and sys_meta.get("name"))
                or (cfg and cfg.name)
                or friendly_source_name(sid)
            )
            subscribed_sources.append({
                "source_id": sid,
                "name": name,
                "shape": shape,
                "content_type": ctype,
                "default_kind": content_classification.source_kind_prior(sid, ctype, source_kinds),
            })

        tag_rows = session.exec(
            select(CmsTagRecord)
            .join(UserInterestTagRecord, UserInterestTagRecord.tag_id == CmsTagRecord.id)
            .where(
                UserInterestTagRecord.owner_username == username,
                CmsTagRecord.status == "active",
            )
            .order_by(CmsTagRecord.kind, CmsTagRecord.code)
        ).all()
        interest_tags = [
            {
                "code": tag.code,
                "name_zh": tag.name_zh,
                "name_en": tag.name_en,
                "kind": tag.kind,
            }
            for tag in tag_rows
        ]

        custom_list = [
            custom_interests.payload(row)
            for row in custom_interests.list_conditions(session, username, active_only=False)
        ]

        brief_enabled = personal_briefs_router.personal_digest_enabled(session)
        today = dt.datetime.now(SHANGHAI).date().isoformat()
        latest_avail = None
        if not brief_enabled:
            today_status = "disabled"
        else:
            latest_avail = _latest_ready_brief_date(session, username)
            today_ed = personal_briefs_router._latest_edition(session, username, today)
            if today_ed is None:
                today_status = "not_started"
            elif digest_refresh.is_empty_preferences_edition(session, today_ed):
                today_status = "empty_subscriptions"
            else:
                today_status = today_ed.status

    return {
        "status": "success",
        "username": username,
        "is_admin_full_archive": is_admin,
        "subscribed_sources": subscribed_sources,
        "interest_tags": interest_tags,
        "custom_interests": custom_list,
        "personal_brief": {
            "enabled": brief_enabled,
            "today_date": today,
            "today_status": today_status,
            "latest_available_date": latest_avail,
        },
    }


def _validate_personal_brief_params(
    *,
    report_date: Optional[str],
    section: Optional[str],
) -> Optional[str]:
    if _has_nul(report_date, section):
        return "参数中不得包含空字符 (NUL)"
    _, date_err = _validate_iso_date(report_date, "report_date")
    if date_err:
        return date_err
    if section is not None and str(section).strip():
        sec = str(section).strip()
        if sec not in _VALID_BRIEF_SECTIONS and sec.lower() not in _VALID_BRIEF_LANES:
            sections_str = ", ".join(digest_selection.SECTION_ORDER)
            lanes_str = ", ".join(sorted(_VALID_BRIEF_LANES))
            return f"section 取值无效: {section}（可选板块名: {sections_str}；或通道名: {lanes_str}）"
    return None


def _get_personal_brief_impl(
    db_sink: DatabaseStorage,
    username: str,
    *,
    report_date: Optional[str] = None,
    section: Optional[str] = None,
) -> dict[str, Any]:
    """100% 纯只读读取个人早报：绝不调用 ``_ensure`` 或触发任何落库与标题 LLM 翻译。"""
    from api.routers import personal_briefs as personal_briefs_router
    from services import personal_digest_refresh as digest_refresh

    err = _validate_personal_brief_params(report_date=report_date, section=section)
    if err:
        return {"error": err}

    clean_date, _ = _validate_iso_date(report_date, "report_date")
    clean_sec = str(section).strip() if (section is not None and str(section).strip()) else None
    today = dt.datetime.now(SHANGHAI).date().isoformat()
    target_date = clean_date or today

    with Session(db_sink.engine) as session:
        if not personal_briefs_router.personal_digest_enabled(session):
            return {
                "status": "disabled",
                "report_date": target_date,
                "count": 0,
                "latest_available_date": None,
                "edition": None,
                "fallback_hint": (
                    "当前节点未启用个人早报，请调用 query_interest_matches 获取跨全站兴趣命中内容，"
                    "并搭配 get_hot_events 查看多源热点事件。"
                ),
            }

        latest_avail = _latest_ready_brief_date(session, username)
        edition_rec = personal_briefs_router._latest_edition(session, username, target_date)
        if edition_rec is None:
            return {
                "status": "not_started",
                "report_date": target_date,
                "count": 0,
                "latest_available_date": latest_avail,
                "edition": None,
                "fallback_hint": (
                    "该日期的个人早报尚未编排（MCP 只读接口不触发后台生成）；"
                    "可传 latest_available_date 查看最近一期，或直接调用 query_interest_matches + get_hot_events 获取最新内容。"
                ),
            }

        if digest_refresh.is_empty_preferences_edition(session, edition_rec):
            return {
                "status": "empty_subscriptions",
                "report_date": target_date,
                "count": 0,
                "latest_available_date": latest_avail,
                "edition": None,
                "fallback_hint": (
                    "你尚未设置订阅来源或兴趣标签，因此当日早报为空；"
                    "可调用 get_hot_events 或 get_curated_digest 查看全站精选与热点事件。"
                ),
            }

        serialized = personal_briefs_router.serialize_edition(
            session,
            edition_rec,
            include_items=True,
            include_freshness=(target_date == today),
        )

        # 外部 AI 出口隔离：剔除含签名/凭证的私有 feed（含其可能带签名 URL 的默认名称、关联报道与兴趣回执计数）。
        candidate_sids: list[str] = []
        candidate_sids.extend(str(s) for s in (serialized.get("expected_source_ids") or []) if s)
        candidate_sids.extend(str(s) for s in (serialized.get("due_source_ids") or []) if s)
        readiness = serialized.get("readiness")
        if isinstance(readiness, dict) and isinstance(readiness.get("sources"), dict):
            for p in readiness["sources"].get("pending_sources") or []:
                if isinstance(p, dict) and p.get("source_id"):
                    candidate_sids.append(str(p["source_id"]))
        for item in serialized.get("items") or []:
            snap = item.get("snapshot") or {}
            if snap.get("source_id"):
                candidate_sids.append(str(snap["source_id"]))
            for link in snap.get("related_sources") or []:
                if isinstance(link, dict) and link.get("source_id"):
                    candidate_sids.append(str(link["source_id"]))

        allowed_ext = set(_external_ai_allowed_sources_batch(session, candidate_sids))
        old_due = list(serialized.get("due_source_ids") or [])
        serialized["expected_source_ids"] = [s for s in (serialized.get("expected_source_ids") or []) if s in allowed_ext]
        serialized["due_source_ids"] = [s for s in old_due if s in allowed_ext]

        if isinstance(readiness, dict) and isinstance(readiness.get("sources"), dict):
            src_ready = dict(readiness["sources"])
            old_pending_list = list(src_ready.get("pending_sources") or [])
            new_pending_list = [
                p for p in old_pending_list
                if isinstance(p, dict) and p.get("source_id") in allowed_ext
            ]
            removed_due = len(old_due) - len(serialized["due_source_ids"])
            new_total = max(0, int(src_ready.get("total") or 0) - removed_due)
            src_ready["pending_sources"] = new_pending_list
            src_ready["total"] = new_total
            src_ready["pending"] = len(new_pending_list)
            src_ready["completed"] = max(0, new_total - len(new_pending_list))
            serialized["readiness"] = {**readiness, "sources": src_ready}

        filtered_items: list[dict[str, Any]] = []
        removed_any_item = False
        for item in serialized.get("items") or []:
            snap = dict(item.get("snapshot") or {})
            sid = str(snap.get("source_id") or "")
            if not sid or sid not in allowed_ext:
                removed_any_item = True
                continue
            if "related_sources" in snap and isinstance(snap["related_sources"], list):
                snap["related_sources"] = [
                    link for link in snap["related_sources"]
                    if isinstance(link, dict) and link.get("source_id") in allowed_ext
                ]
            filtered_items.append({**item, "snapshot": snap})

        if removed_any_item and "custom_interest_summary" in serialized:
            try:
                frozen = json.loads(edition_rec.interest_snapshot_json or "[]")
            except (TypeError, ValueError):
                frozen = []
            proj_ctx = reader_interests.frozen_context(session, edition_rec.owner_username)
            recomputed = reader_interests.frozen_custom_summary(frozen, filtered_items, proj_ctx)
            if recomputed:
                serialized["custom_interest_summary"] = recomputed
            else:
                serialized.pop("custom_interest_summary", None)

        if clean_sec is not None:
            if clean_sec.lower() in _VALID_BRIEF_LANES:
                lane_target = clean_sec.lower()
                filtered_items = [it for it in filtered_items if it.get("selection_lane") == lane_target]
            else:
                filtered_items = [it for it in filtered_items if it.get("section") == clean_sec]

        serialized["items"] = filtered_items

    return {
        "status": edition_rec.status,
        "report_date": target_date,
        "latest_available_date": latest_avail,
        "count": len(serialized["items"]),
        "edition": serialized,
    }


def _validate_interest_query_params(
    *,
    tag_codes: Optional[list[str]],
    days: int,
    sort_by: str,
    limit: int,
    min_score: Optional[float] = None,
) -> Optional[str]:
    if _has_nul(tag_codes, sort_by):
        return "参数中不得包含空字符 (NUL)"
    score_err = _validate_min_score(min_score)
    if score_err:
        return score_err
    if tag_codes is not None:
        if not isinstance(tag_codes, (list, tuple)) or any(not isinstance(x, str) for x in tag_codes):
            return "tag_codes 必须为字符串列表"
        clean_tokens = list(dict.fromkeys(t.strip().casefold() for t in tag_codes if t.strip()))
        if len(clean_tokens) > _MAX_TAG_FILTERS:
            return f"tag_codes 最多支持 {_MAX_TAG_FILTERS} 个标签"
    if not _is_strict_int(days) or not 1 <= int(days) <= 90:
        return "days 须在 1 到 90 天之间"
    if not _is_strict_int(limit) or not 1 <= int(limit) <= 100:
        return "limit 须在 1 到 100 之间"
    sort_mode = (sort_by or "recent").strip().lower()
    if sort_mode not in _VALID_BROWSE_SORTS:
        return f"sort_by 取值无效: {sort_by}（可选值: recent, score）"
    return None


def _resolve_active_tags_for_tokens(
    session: Session,
    raw_tokens: list[str],
) -> tuple[dict[int, CmsTagRecord], list[str]]:
    """按 code / 中英文名 / 别名解析启用中的规范标签，返回 ``(matched_tags_by_id, unmatched_tokens)``。"""
    lowered_map = {tok.casefold(): tok for tok in raw_tokens if tok.strip()}
    lowered_list = list(lowered_map)
    if not lowered_list:
        return {}, []
    direct_rows = session.exec(
        select(CmsTagRecord).where(
            CmsTagRecord.status == "active",
            or_(
                func.lower(CmsTagRecord.code).in_(lowered_list),
                func.lower(CmsTagRecord.name_zh).in_(lowered_list),
                func.lower(CmsTagRecord.name_en).in_(lowered_list),
            ),
        )
    ).all()
    alias_rows = session.exec(
        select(CmsTagRecord, CmsTagAliasRecord.alias)
        .join(CmsTagAliasRecord, CmsTagAliasRecord.tag_id == CmsTagRecord.id)
        .where(
            CmsTagRecord.status == "active",
            func.lower(CmsTagAliasRecord.alias).in_(lowered_list),
        )
    ).all()

    matched_by_id: dict[int, CmsTagRecord] = {}
    covered_tokens: set[str] = set()
    for tag in direct_rows:
        if tag.id is not None:
            matched_by_id[int(tag.id)] = tag
        for val in (tag.code, tag.name_zh, tag.name_en):
            if val and val.casefold() in lowered_map:
                covered_tokens.add(val.casefold())
    for tag, alias in alias_rows:
        if tag.id is not None:
            matched_by_id[int(tag.id)] = tag
        if alias and alias.casefold() in lowered_map:
            covered_tokens.add(alias.casefold())

    unmatched = [orig for low, orig in lowered_map.items() if low not in covered_tokens]
    return matched_by_id, unmatched


def _query_interest_matches_impl(
    db_sink: DatabaseStorage,
    username: str,
    *,
    tag_codes: Optional[list[str]] = None,
    include_custom: bool = True,
    days: int = 7,
    min_score: Optional[float] = None,
    sort_by: str = "recent",
    limit: int = 20,
) -> dict[str, Any]:
    err = _validate_interest_query_params(
        tag_codes=tag_codes,
        days=days,
        sort_by=sort_by,
        limit=limit,
        min_score=min_score,
    )
    if err:
        return {"error": err}

    safe_days = int(days)
    safe_limit = int(limit)
    sort_mode = (sort_by or "recent").strip().lower()
    source_kinds = content_classification.source_default_kinds()

    with Session(db_sink.engine) as session:
        readable = custom_interests.all_readable_source_ids(session, username)
        allowed_sources = _external_ai_allowed_sources_batch(session, sorted(readable))
        allowed_set = set(allowed_sources)

        unmatched_tag_codes: list[str] = []
        if tag_codes is None:
            followed_rows = session.exec(
                select(CmsTagRecord)
                .join(UserInterestTagRecord, UserInterestTagRecord.tag_id == CmsTagRecord.id)
                .where(
                    UserInterestTagRecord.owner_username == username,
                    CmsTagRecord.status == "active",
                )
            ).all()
            target_tags = {int(t.id): t for t in followed_rows if t.id is not None}
            use_custom = bool(include_custom)
        else:
            explicit_tokens = list(dict.fromkeys(t.strip() for t in tag_codes if isinstance(t, str) and t.strip()))
            if explicit_tokens:
                target_tags, unmatched_tag_codes = _resolve_active_tags_for_tokens(session, explicit_tokens)
                # 显式指定 tag_codes 时严格按指定规范标签筛选，不混入无关自定义兴趣。
                use_custom = False
            else:
                target_tags = {}
                use_custom = bool(include_custom)

        active_custom = (
            custom_interests.list_conditions(session, username, active_only=True)
            if use_custom
            else []
        )
        if tag_codes is None and not target_tags and not active_custom:
            return {
                "status": "empty_interests",
                "count": 0,
                "days": safe_days,
                "items": [],
                "hint": (
                    "你当前尚未设置兴趣标签或启用中的自定义兴趣；可在哆啦美阅读器添加兴趣标签，"
                    "或在调用本工具时显式传入 tag_codes（例如 ['topic.agent']）按标签检索全站公开内容。"
                ),
            }

        extra_meta = {"unmatched_tag_codes": unmatched_tag_codes} if unmatched_tag_codes else {}
        if not allowed_sources:
            return {"status": "success", "count": 0, "days": safe_days, "items": [], **extra_meta}

        custom_by_article: dict[str, list[dict[str, Any]]] = {}
        if use_custom and active_custom:
            snap_cache: dict[Any, Any] = {}
            for match, condition, article in custom_interests.current_matches(
                session,
                username,
                limit=None,
                snapshot_cache=snap_cache,
            ):
                if article.source_id not in allowed_set:
                    continue
                try:
                    raw_ev = json.loads(match.evidence_json)
                except (TypeError, ValueError):
                    raw_ev = {}
                method, safe_ev = reader_interests.safe_evidence(
                    raw_ev,
                    article,
                    custom_interests.bound_evidence_snapshot(session, article, raw_ev, cache=snap_cache),
                )
                custom_by_article.setdefault(article.id, []).append({
                    "kind": "custom",
                    "id": str(condition.id),
                    "name": condition.name,
                    "revision": condition.revision,
                    "method": method,
                    "evidence": safe_ev,
                })

        match_preds = []
        if target_tags:
            tag_ids_param = bindparam(
                "interest_tag_ids_json",
                json.dumps(sorted(target_tags), ensure_ascii=False),
            )
            tag_ids_subq = select(literal_column("value")).select_from(func.json_each(tag_ids_param))
            match_preds.append(
                exists(
                    select(1).where(
                        ArticleTagAssignmentRecord.article_id == ArticleRecord.id,
                        ArticleTagAssignmentRecord.tag_id.in_(tag_ids_subq),
                        public_interest_predicate(),
                    )
                )
            )
        if custom_by_article:
            match_preds.append(_article_ids_filter_clause(sorted(custom_by_article), "interest_custom_articles_json"))

        if not match_preds:
            return {"status": "success", "count": 0, "days": safe_days, "items": [], **extra_meta}

        _ensure_sqlite_utc_fn(session)
        cutoff_dt = dt.datetime.combine(
            dt.datetime.now(SHANGHAI).date() - dt.timedelta(days=safe_days),
            dt.time.min,
            tzinfo=SHANGHAI,
        )
        cutoff_iso = cutoff_dt.isoformat()

        q = select(ArticleRecord)
        analysis_alias = aliased(ArticleAnalysisRecord)
        needs_analysis = min_score is not None or sort_mode == "score"
        p_score = _primary_score_expr(analysis_alias, source_kinds) if needs_analysis else None
        if needs_analysis:
            q = q.outerjoin(analysis_alias, analysis_alias.article_id == ArticleRecord.id)

        q = q.where(
            _source_ids_filter_clause(allowed_sources, "interest_allowed_sources_json"),
            or_(*match_preds),
            _date_lower_condition(ArticleRecord.publish_date, cutoff_iso),
        )
        if min_score is not None and p_score is not None:
            q = q.where(p_score.is_not(None), p_score >= float(min_score))

        if sort_mode == "score" and p_score is not None:
            q = q.order_by(
                case((p_score.is_(None), 1), else_=0).asc(),
                p_score.desc(),
                ArticleRecord.publish_date.desc(),
            )
        else:
            q = q.order_by(ArticleRecord.publish_date.desc())

        records = list(session.exec(q.limit(safe_limit)).all())
        analyses, tags_by_id, _, source_names = _batch_load_intelligence(session, records)

    target_codes = {tag.code for tag in target_tags.values()}
    items: list[dict[str, Any]] = []
    for rec in records:
        item_tags = tags_by_id.get(rec.id, [])
        serialized_item = _serialize_mcp_article_summary(
            rec,
            analysis=analyses.get(rec.id),
            tags=item_tags,
            source_kinds=source_kinds,
            source_names=source_names,
            include_snippet=True,
        )
        matched_list: list[dict[str, Any]] = []
        for t in item_tags:
            if t["code"] in target_codes and public_interest_qualifies(t["relevance"]):
                matched_list.append({
                    "kind": "tag",
                    "code": t["code"],
                    "name": t["name_zh"] or t["name_en"] or t["code"],
                    "relevance": t["relevance"],
                })
        matched_list.extend(custom_by_article.get(rec.id, []))
        serialized_item["matched_interests"] = matched_list
        items.append(serialized_item)

    return {
        "status": "success",
        "count": len(items),
        "days": safe_days,
        "items": items,
        **extra_meta,
    }


def _validate_curated_digest_params(
    *,
    flow: str,
    edition_key: Optional[str],
) -> Optional[str]:
    if _has_nul(flow, edition_key):
        return "参数中不得包含空字符 (NUL)"
    flow_id = (flow or "daily_brief").strip().lower()
    if generation_flows.get_flow(flow_id) is None:
        valid_ids = ", ".join(f.id for f in generation_flows.all_flows())
        return f"flow 取值无效: {flow}（可选值: {valid_ids}）"
    return None


def _get_curated_digest_impl(
    db_sink: DatabaseStorage,
    *,
    flow: str = "daily_brief",
    edition_key: Optional[str] = None,
) -> dict[str, Any]:
    err = _validate_curated_digest_params(flow=flow, edition_key=edition_key)
    if err:
        return {"error": err}

    flow_id = (flow or "daily_brief").strip().lower()
    flow_obj = generation_flows.get_flow(flow_id)
    assert flow_obj is not None
    clean_key = str(edition_key).strip() if (edition_key is not None and str(edition_key).strip()) else None

    with Session(db_sink.engine) as session:
        if flow_obj.source_id in source_visibility.reader_unavailable_source_ids(session):
            return {
                "status": "not_found",
                "flow": flow_obj.id,
                "flow_name": flow_obj.name,
                "edition": None,
                "recent_editions": [],
            }

        recent_editions = generation_flows.list_periods(session, flow_obj, page=1, page_size=5)["items"]
        base_q = select(ArticleRecord).where(ArticleRecord.source_id == flow_obj.source_id)
        if clean_key is None:
            record = session.exec(
                base_q.order_by(ArticleRecord.publish_date.desc(), ArticleRecord.id.desc()).limit(1)
            ).first()
        else:
            key_conds = [
                ArticleRecord.id == clean_key,
                ArticleRecord.id == f"{flow_obj.id}_{clean_key}",
                func.substr(ArticleRecord.publish_date, 1, 10) == clean_key,
            ]
            if flow_obj.id == "trending_picks" and _validate_iso_date(clean_key)[0] is not None:
                week_id, monday_iso, sunday_iso = trending_picks.week_bounds_of(clean_key)
                key_conds.append(ArticleRecord.id == f"{flow_obj.id}_{week_id}")
                key_conds.append(
                    and_(
                        func.substr(ArticleRecord.publish_date, 1, 10) >= monday_iso,
                        func.substr(ArticleRecord.publish_date, 1, 10) <= sunday_iso,
                    )
                )
            record = session.exec(
                base_q.where(or_(*key_conds))
                .order_by(ArticleRecord.publish_date.desc(), ArticleRecord.id.desc())
                .limit(1)
            ).first()

        if record is None:
            return {
                "status": "not_found",
                "flow": flow_obj.id,
                "flow_name": flow_obj.name,
                "edition": None,
                "recent_editions": recent_editions,
            }

        ext = delivery_metadata(record)
        short_summary, _ = flow_obj.period_summary(ext if isinstance(ext, dict) else {})
        edition_payload = {
            "id": record.id,
            "title": record.title,
            "title_zh": cached_title(record),
            "source_id": record.source_id,
            "source_name": flow_obj.name,
            "publish_date": record.publish_date,
            "generated_at": record.fetched_date or "",
            "summary": short_summary,
            "content": delivery_body(record),
            "extensions": ext,
        }

    return {
        "status": "success",
        "flow": flow_obj.id,
        "flow_name": flow_obj.name,
        "edition": edition_payload,
        "recent_editions": recent_editions,
    }


def _validate_podcast_search_params(
    *,
    query: Optional[str],
    queries: Optional[list[str]],
    source_id: Optional[str],
    publish_date_gte: Optional[str],
    publish_date_lte: Optional[str],
    top_k: int,
) -> Optional[str]:
    err = _validate_search_params(
        query=query,
        queries=queries,
        source_id=source_id,
        content_type=None,
        kind=None,
        tag_code=None,
        publish_date_gte=publish_date_gte,
        publish_date_lte=publish_date_lte,
    )
    if err:
        return err
    if not _is_strict_int(top_k) or not 1 <= int(top_k) <= 20:
        return "top_k 须在 1 到 20 之间"
    if not _collect_search_terms(query, queries):
        return "请提供搜索关键词（query 或 queries 不能为空）"
    return None


def _extract_podcast_snippets(
    evidence_rows: list[dict[str, Any]],
    terms: list[str],
) -> tuple[str, list[dict[str, Any]]]:
    """从单集命中的逐字稿分块中提取最多 3 段不重叠的 ≤ 800 字精确原文片段窗口。"""
    import re

    if not evidence_rows:
        return "", []
    # 同一单集若同时存在来源逐字稿与 ASR 逐字稿，优先选用来源逐字稿，避免跨稿种重复返回同一句话。
    chosen_kind = (
        "publisher_transcript"
        if any(e.get("kind") == "publisher_transcript" for e in evidence_rows)
        else str(evidence_rows[0].get("kind") or "normalized_transcript")
    )
    filtered = [e for e in evidence_rows if e.get("kind") == chosen_kind]
    search_tokens: list[str] = []
    for raw_term in terms:
        for variant in (raw_term.strip(), (normalize_for_search(raw_term) or "").strip()):
            if not variant:
                continue
            if variant not in search_tokens:
                search_tokens.append(variant)
            for sub in variant.split():
                if sub and sub not in search_tokens:
                    search_tokens.append(sub)

    selected: list[dict[str, Any]] = []
    for ev in filtered:
        chunk_text = str(ev.get("text") or "")
        if not chunk_text.strip():
            continue
        best_pos: Optional[int] = None
        for tok in search_tokens:
            m = re.search(re.escape(tok), chunk_text, re.IGNORECASE)
            if m is not None and (best_pos is None or m.start() < best_pos):
                best_pos = m.start()

        if len(chunk_text) <= _PODCAST_SNIPPET_MAX_CHARS:
            win_start, win_end = 0, len(chunk_text)
        else:
            lead = 160
            win_start = max(0, (best_pos - lead) if best_pos is not None else 0)
            win_start = min(win_start, len(chunk_text) - _PODCAST_SNIPPET_MAX_CHARS)
            win_end = win_start + _PODCAST_SNIPPET_MAX_CHARS

        base_offset = int(ev.get("range_start") or 0)
        abs_start = base_offset + win_start
        abs_end = base_offset + win_end
        if any(
            min(abs_end, prev["range_end"]) - max(abs_start, prev["range_start"]) > 160
            for prev in selected
        ):
            continue

        selected.append({
            "kind": chosen_kind,
            "kind_label": podcast_qa.LABELS.get(chosen_kind, chosen_kind),
            "range_start": abs_start,
            "range_end": abs_end,
            "text": chunk_text[win_start:win_end],
        })
        if len(selected) >= _PODCAST_SNIPPET_MAX_PER_EPISODE:
            break

    return podcast_qa.LABELS.get(chosen_kind, chosen_kind), selected


def _search_podcast_transcripts_impl(
    db_sink: DatabaseStorage,
    query: str = "",
    *,
    queries: Optional[list[str]] = None,
    source_id: Optional[str] = None,
    source_ids: Optional[list[str]] = None,
    owner_username: Optional[str] = None,
    publish_date_gte: Optional[str] = None,
    publish_date_lte: Optional[str] = None,
    top_k: int = 5,
) -> list[dict[str, Any]]:
    """检索订阅域内已发布的播客原稿片段（单集最多 3 段 × 800 字 + AI 速读；零音频下载、零付费转写）。"""
    err = _validate_podcast_search_params(
        query=query,
        queries=queries,
        source_id=source_id,
        publish_date_gte=publish_date_gte,
        publish_date_lte=publish_date_lte,
        top_k=top_k,
    )
    if err:
        return [{"error": err}]

    terms = _collect_search_terms(query, queries)
    safe_top_k = int(top_k)

    if source_ids is not None:
        clean_scope = [sid for sid in dict.fromkeys(source_ids) if sid]
        if not clean_scope:
            return []
    else:
        clean_scope = None

    with Session(db_sink.engine) as session:
        if clean_scope is not None:
            cand_sources = list(clean_scope)
        else:
            cand_sources = [
                str(s)
                for s in session.exec(
                    select(ArticleRecord.source_id)
                    .where(
                        ArticleRecord.content_type == "podcast_episode",
                        ArticleRecord.source_id.is_not(None),
                    )
                    .distinct()
                ).all()
                if s
            ]
        if source_id and source_id.strip():
            target_sid = source_id.strip()
            cand_sources = [s for s in cand_sources if s == target_sid]
        if not cand_sources:
            return []

        unavailable = source_visibility.reader_unavailable_source_ids(session)
        cand_sources = [s for s in cand_sources if s not in unavailable]
        if owner_username is not None:
            unauth = set(user_sources.unauthorized_user_source_ids(session, owner_username, cand_sources))
            cand_sources = [s for s in cand_sources if s not in unauth]
        allowed_sources = _external_ai_allowed_sources_batch(session, cand_sources)
        if not allowed_sources:
            return []

        if publish_date_gte or publish_date_lte:
            _ensure_sqlite_utc_fn(session)

        pub_ep_q = (
            select(ArticleRecord.id, ArticleRecord.source_id)
            .select_from(PodcastTextPublicationRecord)
            .join(
                PodcastTextArtifactRecord,
                and_(
                    PodcastTextArtifactRecord.id == PodcastTextPublicationRecord.artifact_id,
                    PodcastTextArtifactRecord.episode_id == PodcastTextPublicationRecord.episode_id,
                    PodcastTextArtifactRecord.kind == PodcastTextPublicationRecord.kind,
                    PodcastTextArtifactRecord.authority_id == PodcastTextPublicationRecord.authority_id,
                ),
            )
            .join(ArticleRecord, ArticleRecord.id == PodcastTextPublicationRecord.episode_id)
            .where(
                PodcastTextPublicationRecord.status == "published",
                PodcastTextPublicationRecord.published_at.is_not(None),
                PodcastTextPublicationRecord.kind.in_(podcast_qa.KINDS),
                ArticleRecord.content_type == "podcast_episode",
                _source_ids_filter_clause(allowed_sources, "podcast_allowed_sources_json"),
            )
        )
        if publish_date_gte:
            pub_ep_q = pub_ep_q.where(_date_lower_condition(ArticleRecord.publish_date, publish_date_gte))
        if publish_date_lte:
            pub_ep_q = pub_ep_q.where(_date_upper_condition(ArticleRecord.publish_date, publish_date_lte))

        eligible_rows = list(session.exec(pub_ep_q.distinct()).all())
        if not eligible_rows:
            return []

        eligible_ep_ids = [str(eid) for eid, _ in eligible_rows if eid]
        eligible_ep_set = set(eligible_ep_ids)
        podcast_sids = list(dict.fromkeys(str(sid) for _, sid in eligible_rows if sid))

        missing_q = (
            podcast_qa._published_query(podcast_sids)
            .outerjoin(
                PodcastQaIndexRecord,
                PodcastQaIndexRecord.artifact_id == PodcastTextPublicationRecord.artifact_id,
            )
            .where(
                or_(
                    PodcastQaIndexRecord.artifact_id.is_(None),
                    PodcastQaIndexRecord.content_hash != PodcastTextArtifactRecord.content_hash,
                    PodcastQaIndexRecord.projection_version != podcast_qa.PROJECTION_VERSION,
                )
            )
            .limit(1)
        )
        needs_index = session.exec(missing_q).first() is not None

    if needs_index:
        podcast_qa._ensure_indexes(db_sink.engine, source_ids=podcast_sids)

    with Session(db_sink.engine) as session:
        # 二次复核权限，防止索引构建间隙来源被隐藏或撤权。
        rechecked = set(_external_ai_allowed_sources_batch(session, podcast_sids))
        rechecked -= source_visibility.reader_unavailable_source_ids(session)
        if owner_username is not None:
            rechecked -= set(user_sources.unauthorized_user_source_ids(session, owner_username, sorted(rechecked)))
        active_podcast_sids = [s for s in podcast_sids if s in rechecked]
        if not active_podcast_sids:
            return []

        pass_ep_ids = (
            eligible_ep_ids
            if (publish_date_gte or publish_date_lte) and len(eligible_ep_ids) <= _SQL_IN_CHUNK
            else None
        )
        chunk_limit = max(64, safe_top_k * 16)
        # podcast_qa._search_chunks 单次最多消费 12 个关键词，分批轮询合并以完整覆盖最多 16 个查询词组。
        term_batches = [terms[i:i + 12] for i in range(0, len(terms), 12)]
        batch_results = [
            podcast_qa._search_chunks(
                session,
                source_ids=active_podcast_sids,
                keywords=batch,
                episode_ids=pass_ep_ids,
                limit=chunk_limit,
            )
            for batch in term_batches
        ]
        merged_rows = []
        seen_chunk_ids: set[Any] = set()
        for group in zip_longest(*batch_results):
            for row in group:
                if row is None:
                    continue
                cid = row[0].id
                if cid in seen_chunk_ids:
                    continue
                if row[0].episode_id not in eligible_ep_set:
                    continue
                seen_chunk_ids.add(cid)
                merged_rows.append(row)

        if not merged_rows:
            return []

        grouped_ev: dict[str, list[dict[str, Any]]] = {}
        episode_records: dict[str, ArticleRecord] = {}
        for row in merged_rows:
            ep_id = row[0].episode_id
            if ep_id not in grouped_ev and len(grouped_ev) >= safe_top_k:
                continue
            grouped_ev.setdefault(ep_id, []).append(podcast_qa._evidence(row))
            episode_records[ep_id] = row[3]

        ordered_episodes = [episode_records[eid] for eid in grouped_ev]
        analyses, tags_by_id, source_kinds, source_names = _batch_load_intelligence(session, ordered_episodes)

    output: list[dict[str, Any]] = []
    for ep_rec in ordered_episodes:
        basis_label, snippets = _extract_podcast_snippets(grouped_ev[ep_rec.id], terms)
        if not snippets:
            continue
        base_summary = _serialize_mcp_article_summary(
            ep_rec,
            analysis=analyses.get(ep_rec.id),
            tags=tags_by_id.get(ep_rec.id, []),
            source_kinds=source_kinds,
            source_names=source_names,
            include_snippet=False,
        )
        output.append({
            **base_summary,
            "transcript_basis": basis_label,
            "snippets": snippets,
        })
    return output


def _validate_favorites_params(
    *,
    shape: Optional[str],
    source_id: Optional[str],
    search: Optional[str],
    limit: int,
    skip: int,
) -> Optional[str]:
    if _has_nul(shape, source_id, search):
        return "参数中不得包含空字符 (NUL)"
    if not _is_strict_int(limit) or not 1 <= int(limit) <= 100:
        return "limit 须在 1 到 100 之间"
    if not _is_strict_int(skip) or int(skip) < 0:
        return "skip 不能小于 0"
    if shape is not None and str(shape).strip():
        if not source_catalog.normalize_shape(shape):
            return f"shape 取值无效: {shape}（可选值: article, social, podcast）"
    if search is not None and str(search).strip():
        err = _validate_search_params(
            query=search,
            queries=None,
            source_id=source_id,
            content_type=None,
            kind=None,
            tag_code=None,
        )
        if err:
            return err
    return None


def _list_favorites_impl(
    db_sink: DatabaseStorage,
    username: str,
    *,
    shape: Optional[str] = None,
    source_id: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = 20,
    skip: int = 0,
) -> dict[str, Any]:
    from api.routers.articles import content_shape_condition

    err = _validate_favorites_params(
        shape=shape,
        source_id=source_id,
        search=search,
        limit=limit,
        skip=skip,
    )
    if err:
        return {"error": err}

    safe_limit = int(limit)
    safe_skip = int(skip)
    norm_shape = source_catalog.normalize_shape(shape) if (shape is not None and str(shape).strip()) else ""
    clean_sid = source_id.strip() if (source_id is not None and source_id.strip()) else None
    clean_search = search.strip() if (search is not None and search.strip()) else None

    with Session(db_sink.engine) as session:
        fav_sids = [
            str(s)
            for s in session.exec(
                select(ArticleRecord.source_id)
                .distinct()
                .select_from(ReaderFavoriteRecord)
                .join(ArticleRecord, ReaderFavoriteRecord.article_id == ArticleRecord.id)
                .where(
                    ReaderFavoriteRecord.owner_username == username,
                    ArticleRecord.source_id.is_not(None),
                )
            ).all()
            if s
        ]
        # 令牌化对外交付对所有账号（含管理员）一律排除隐藏源、未授权他人自定源与含凭证私有源。
        unavailable = source_visibility.reader_unavailable_source_ids(session)
        fav_sids = [s for s in fav_sids if s not in unavailable]
        unauth = set(user_sources.unauthorized_user_source_ids(session, username, fav_sids))
        fav_sids = [s for s in fav_sids if s not in unauth]
        allowed_fav_sids = _external_ai_allowed_sources_batch(session, fav_sids)

        if not allowed_fav_sids:
            return {
                "status": "success",
                "total": 0,
                "count": 0,
                "skip": safe_skip,
                "limit": safe_limit,
                "next_skip": None,
                "items": [],
            }

        def _exec_fav_query(*, allow_fts: bool):
            filters = [
                ReaderFavoriteRecord.owner_username == username,
                _source_ids_filter_clause(allowed_fav_sids, "fav_allowed_sources_json"),
            ]
            if clean_sid:
                filters.append(ArticleRecord.source_id == clean_sid)
            if norm_shape:
                filters.append(content_shape_condition(norm_shape, session))

            q_rows = (
                select(ArticleRecord, ReaderFavoriteRecord.created_at)
                .select_from(ReaderFavoriteRecord)
                .join(ArticleRecord, ReaderFavoriteRecord.article_id == ArticleRecord.id)
            )
            q_cnt = (
                select(func.count())
                .select_from(ReaderFavoriteRecord)
                .join(ArticleRecord, ReaderFavoriteRecord.article_id == ArticleRecord.id)
            )
            if clean_search:
                words = [w for w in clean_search.split() if w]
                fts_match, short_words = build_search_components(clean_search) if allow_fts else (None, words)
                if fts_match is not None:
                    fts_tbl = table(FTS_TABLE, column("rowid"))
                    rowid_col = literal_column("articles.rowid")
                    q_rows = q_rows.join(fts_tbl, literal_column(f"{FTS_TABLE}.rowid") == rowid_col)
                    q_cnt = q_cnt.join(fts_tbl, literal_column(f"{FTS_TABLE}.rowid") == rowid_col)
                    filters.append(
                        text(f"{FTS_TABLE} MATCH :fav_fts_q").bindparams(
                            bindparam("fav_fts_q", fts_match)
                        )
                    )
                    for w in short_words:
                        filters.append(_short_word_condition(w))
                else:
                    for w in (short_words or words):
                        filters.append(_short_word_condition(w))

            total_val = int(session.exec(q_cnt.where(*filters)).one() or 0)
            page_rows = list(
                session.exec(
                    q_rows.where(*filters)
                    .order_by(ReaderFavoriteRecord.created_at.desc(), ArticleRecord.id.desc())
                    .offset(safe_skip)
                    .limit(safe_limit)
                ).all()
            )
            return total_val, page_rows

        use_fts = bool(clean_search and fts_available(session))
        try:
            total, rows = _exec_fav_query(allow_fts=use_fts)
        except Exception as exc:  # noqa: BLE001
            if not use_fts:
                raise
            logger.warning("MCP 收藏夹 FTS 查询失败，降级 LIKE：%s", exc)
            total, rows = _exec_fav_query(allow_fts=False)

        records = [rec for rec, _ in rows]
        analyses, tags_by_id, source_kinds, source_names = _batch_load_intelligence(session, records)

    items: list[dict[str, Any]] = []
    for rec, fav_at in rows:
        summary_item = _serialize_mcp_article_summary(
            rec,
            analysis=analyses.get(rec.id),
            tags=tags_by_id.get(rec.id, []),
            source_kinds=source_kinds,
            source_names=source_names,
            include_snippet=bool(clean_search),
            search_terms=[clean_search] if clean_search else None,
        )
        summary_item["favorited_at"] = fav_at
        items.append(summary_item)

    return {
        "status": "success",
        "total": total,
        "count": len(items),
        "skip": safe_skip,
        "limit": safe_limit,
        "next_skip": (safe_skip + len(items)) if (safe_skip + len(items) < total) else None,
        "items": items,
    }


# ── FastMCP server factory ────────────────────────────────────────────────────

def build_mcp_app(
    db_sink: DatabaseStorage,
    subscription_resolver=None,
    usage_recorder=None,
    usage_identity=None,
    feed_identity_resolver=None,
    subscribed_resolver=None,
) -> FastMCP:
    """构建 FastMCP 实例。"""
    mcp = FastMCP(
        "dorami-archive",
        instructions=(
            "哆啦美·AI 资讯阅读与归档中枢 MCP Server —— 提供个人偏好与定制早报、"
            "跨全站公开源兴趣命中、多源热点事件榜、公共日报/GitHub 本周精选、"
            "已发布播客原稿片段检索、收藏夹及带双评分与 AI 摘要的文章检索浏览。"
            "若客户端已在请求头配置 Authorization: Bearer dfeed_...，"
            "调用工具时无需显式传 subscription_token，也无需向用户索要令牌。"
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

    def _resolve_subscription_scope(token: Optional[str]):
        """返回 (ok, source_ids, token, identity)。内容类工具必须携带有效令牌，否则 ok=False。"""
        ok, source_ids = _resolve_scope(subscription_resolver, token, require_token=True)
        identity = None
        if ok and token and usage_identity is not None:
            try:
                identity = usage_identity(token)
            except Exception:  # noqa: BLE001 - 计量不阻断工具
                logger.warning("MCP 交付计量解析身份失败(不影响工具)", exc_info=True)
        return ok, source_ids, token, identity

    def _resolve_actual_subscriptions(token: Optional[str]) -> Optional[list[str]]:
        if not token:
            return None
        if subscribed_resolver is not None:
            return subscribed_resolver(token)
        # 若调用方使用的是真实数据库令牌解析器，优先查真实订阅关系（避免管理员全库域被误标为全站已订阅）；
        # 纯内存单元测试注入自定义 lambda 时回退调用 subscription_resolver。
        resolved = _default_explicit_subscribed(db_sink, token)
        if resolved is not None:
            return resolved
        if subscription_resolver is not None and getattr(subscription_resolver, "__name__", "") != "resolve_subscription_sources_by_token":
            return subscription_resolver(token)
        return None

    def _resolve_feed_identity(token: Optional[str]):
        """仅接受 ``dfeed_`` 个人聚合令牌（热点事件榜与个人偏好/早报/兴趣/收藏工具专用）。"""
        if not token or _has_nul(token):
            return False, token, None
        resolver = feed_identity_resolver or (lambda tok: _default_feed_identity(db_sink, tok))
        try:
            identity = resolver(token)
        except Exception:  # noqa: BLE001
            logger.warning("MCP 校验个人聚合令牌失败", exc_info=True)
            identity = None
        username = _identity_username(identity)
        if identity is None or not username:
            return False, token, None
        with Session(db_sink.engine) as session:
            user = session.get(UserRecord, username)
            if user is not None and (not user.is_active or user.role == "guest"):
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
    async def list_sources(subscription_token: Optional[str] = None) -> list[dict]:
        """列出平台所有可见数据来源（含预设源、精选播客、系统日报/周榜精选）。
        携带访问令牌（请求头 Authorization: Bearer 或入参 subscription_token）时，
        每条来源的 subscribed 字段会标明你当前是否已订阅该来源。
        """
        effective_token = subscription_token or _token_from_header()

        def _work() -> list[dict]:
            actual_subs = _resolve_actual_subscriptions(effective_token)
            return _list_sources_impl(db_sink, subscribed_source_ids=actual_subs)

        return await run_in_threadpool(_work)

    @mcp.tool(annotations=_READONLY_ANNOTATIONS)
    async def browse_articles(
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
        effective_token = subscription_token or _token_from_header()

        def _work() -> list[dict]:
            ok, scope_ids, token, identity = _resolve_subscription_scope(effective_token)
            if not ok:
                _record_usage(token, identity, "browse_articles", 0, False)
                return [{"error": _TOKEN_REQUIRED_MSG}]
            err = _validate_browse_params(
                source_id=source_id, content_type=content_type, kind=kind,
                tag_code=tag_code, sort_by=sort_by,
                publish_date_start=publish_date_start, publish_date_end=publish_date_end,
                min_score=min_score,
            )
            if err:
                return [{"error": err}]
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

        return await run_in_threadpool(_work)

    @mcp.tool(annotations=_READONLY_ANNOTATIONS)
    async def get_article(article_id: str, subscription_token: Optional[str] = None) -> dict:
        """按 ID 获取订阅范围内单篇文章的完整正文、双评分、AI 摘要、规范标签与 extensions 元数据。"""
        effective_token = subscription_token or _token_from_header()

        def _work() -> dict:
            ok, scope_ids, token, identity = _resolve_subscription_scope(effective_token)
            if not ok:
                _record_usage(token, identity, "get_article", 0, False)
                return {"error": _TOKEN_REQUIRED_MSG}
            if _has_nul(article_id):
                return {"error": "article_id 参数非法"}
            article = _get_article_impl(db_sink, article_id, source_ids=scope_ids)
            _record_usage(token, identity, "get_article", 0 if "error" in article else 1, True)
            return article

        return await run_in_threadpool(_work)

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
        effective_token = subscription_token or _token_from_header()

        def _work() -> list[dict]:
            ok, scope_ids, token, identity = _resolve_subscription_scope(effective_token)
            if not ok:
                _record_usage(token, identity, "search_articles", 0, False)
                return [{"error": _TOKEN_REQUIRED_MSG}]
            err = _validate_search_params(
                query=query, queries=queries, source_id=source_id,
                content_type=content_type, kind=kind, tag_code=tag_code,
                sort_by=sort_by, publish_date_gte=publish_date_gte, publish_date_lte=publish_date_lte,
                min_score=min_score,
            )
            if err:
                return [{"error": err}]
            hint = _unsubscribed_public_source_hint(source_id, scope_ids)
            if hint is not None:
                _record_usage(token, identity, "search_articles", 0, True)
                return [hint]
            hits = _search_articles_sync(
                db_sink,
                query=query,
                top_k=top_k,
                content_type=content_type,
                source_id=source_id,
                source_ids=scope_ids,
                publish_date_gte=publish_date_gte,
                queries=queries,
                kind=kind,
                tag_code=tag_code,
                min_score=min_score,
                sort_by=sort_by,
                publish_date_lte=publish_date_lte,
                cap_top_k=True,
            )
            _record_usage(token, identity, "search_articles", _count_items(hits), True)
            return hits

        return await run_in_threadpool(_work)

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
        effective_token = subscription_token or _token_from_header()

        def _work() -> str:
            ok, scope_ids, token, identity = _resolve_subscription_scope(effective_token)
            if not ok:
                _record_usage(token, identity, "get_rag_context", 0, False)
                return f"ERROR: {_TOKEN_REQUIRED_MSG}"
            err = _validate_search_params(
                query=query, queries=queries, source_id=source_id,
                content_type=content_type, kind=kind, tag_code=tag_code,
                publish_date_gte=publish_date_gte, publish_date_lte=publish_date_lte,
                context_separator=context_separator, max_chars=max_chars,
                min_score=min_score,
            )
            if err:
                return f"ERROR: {err}"
            hint = _unsubscribed_public_source_hint(source_id, scope_ids)
            if hint is not None:
                _record_usage(token, identity, "get_rag_context", 0, True)
                return f"ERROR: {hint['error']}"
            parts = _rag_context_parts(
                db_sink,
                query,
                top_k,
                max_chars,
                content_type,
                source_id,
                scope_ids,
                publish_date_gte,
                queries=queries,
                kind=kind,
                tag_code=tag_code,
                min_score=min_score,
                publish_date_lte=publish_date_lte,
                context_separator=context_separator,
            )
            _record_usage(token, identity, "get_rag_context", len(parts), True)
            return context_separator.join(parts)

        return await run_in_threadpool(_work)

    @mcp.tool(annotations=_READONLY_ANNOTATIONS)
    async def get_hot_events(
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
        effective_token = subscription_token or _token_from_header()

        def _work() -> dict:
            ok, token, identity = _resolve_feed_identity(effective_token)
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

        return await run_in_threadpool(_work)

    @mcp.tool(annotations=_READONLY_ANNOTATIONS)
    async def get_event_detail(
        event_id: int,
        window_hours: int = event_board.READER_WINDOW_HOURS,
        subscription_token: Optional[str] = None,
    ) -> dict:
        """按 event_id 获取单个热点事件的完整详情：全部可见成员报道、前序关联事件（story）与后续进展（followups）。
        若旧 event_id 已被合并到新事件，自动返回存活事件并标注 merged_into。需携带 dfeed_ 个人聚合令牌。
        """
        effective_token = subscription_token or _token_from_header()

        def _work() -> dict:
            ok, token, identity = _resolve_feed_identity(effective_token)
            if not ok:
                _record_usage(token, None, "get_event_detail", 0, False)
                return {"error": _FEED_TOKEN_REQUIRED_MSG}
            payload = _get_event_detail_impl(db_sink, event_id=event_id, window_hours=window_hours)
            if "error" not in payload:
                _record_usage(token, identity, "get_event_detail", 1, True)
            return payload

        return await run_in_threadpool(_work)

    @mcp.tool(annotations=_READONLY_ANNOTATIONS)
    async def get_my_preferences(subscription_token: Optional[str] = None) -> dict:
        """读取当前令牌所属用户的阅读偏好画像：真实订阅来源清单、已关注的规范兴趣标签（Taxonomy）、
        自定义语义兴趣条件，以及今日个人早报的启用与就绪状态。
        回答「有哪些我关心的 AI 内容」时建议先调用本工具了解用户关注方向。需携带 dfeed_ 个人聚合令牌。
        """
        effective_token = subscription_token or _token_from_header()

        def _work() -> dict:
            ok, token, identity = _resolve_feed_identity(effective_token)
            if not ok:
                _record_usage(token, None, "get_my_preferences", 0, False)
                return {"error": _FEED_TOKEN_REQUIRED_MSG}
            username = _identity_username(identity)
            assert username is not None
            payload = _get_my_preferences_impl(db_sink, username)
            if "error" not in payload:
                _record_usage(token, identity, "get_my_preferences", 1, True)
            return payload

        return await run_in_threadpool(_work)

    @mcp.tool(annotations=_READONLY_ANNOTATIONS)
    async def get_personal_brief(
        report_date: Optional[str] = None,
        section: Optional[str] = None,
        subscription_token: Optional[str] = None,
    ) -> dict:
        """纯只读获取指定日期（默认今日 YYYY-MM-DD）已编排落库的个人定制早报（含重大事件、各体裁新闻分区、深度阅读、播客精选）。
        - report_date: 可选 YYYY-MM-DD；当日尚未生成时返回 status="not_started" 与 latest_available_date（绝不触发后台生成或模型调用）。
        - section: 可选按板块名（如 "重大事件"、"学术论文"、"深度阅读"、"播客精选"）或通道名（breaking, interest, quality, read, listen）过滤。
        - 鉴权：需携带 dfeed_ 个人聚合令牌。
        """
        effective_token = subscription_token or _token_from_header()

        def _work() -> dict:
            ok, token, identity = _resolve_feed_identity(effective_token)
            if not ok:
                _record_usage(token, None, "get_personal_brief", 0, False)
                return {"error": _FEED_TOKEN_REQUIRED_MSG}
            err = _validate_personal_brief_params(report_date=report_date, section=section)
            if err:
                return {"error": err}
            username = _identity_username(identity)
            assert username is not None
            payload = _get_personal_brief_impl(
                db_sink,
                username,
                report_date=report_date,
                section=section,
            )
            if "error" not in payload:
                _record_usage(token, identity, "get_personal_brief", int(payload.get("count", 0)), True)
            return payload

        return await run_in_threadpool(_work)

    @mcp.tool(annotations=_READONLY_ANNOTATIONS)
    async def query_interest_matches(
        tag_codes: Optional[list[str]] = None,
        include_custom: bool = True,
        days: int = 7,
        min_score: Optional[float] = None,
        sort_by: str = "recent",
        limit: int = 20,
        subscription_token: Optional[str] = None,
    ) -> dict:
        """跨全站公开可见源（不局限于用户已订阅来源）检索近期命中用户兴趣的高相关度内容，附命中标签/自定义兴趣依据。
        - tag_codes: 不传时默认查询当前用户已保存的规范兴趣标签（并按 include_custom 并入启用中的自定义兴趣）；
          显式传入标签代码/中英文名/别名列表（如 ["topic.agent", "具身智能"]）时严格按指定规范标签检索。
        - days: 回溯天数（1–90，默认 7）；min_score: 主分下限；sort_by: recent（默认）或 score；limit: 1–100。
        - 鉴权：需携带 dfeed_ 个人聚合令牌。
        """
        effective_token = subscription_token or _token_from_header()

        def _work() -> dict:
            ok, token, identity = _resolve_feed_identity(effective_token)
            if not ok:
                _record_usage(token, None, "query_interest_matches", 0, False)
                return {"error": _FEED_TOKEN_REQUIRED_MSG}
            err = _validate_interest_query_params(
                tag_codes=tag_codes,
                days=days,
                sort_by=sort_by,
                limit=limit,
                min_score=min_score,
            )
            if err:
                return {"error": err}
            username = _identity_username(identity)
            assert username is not None
            payload = _query_interest_matches_impl(
                db_sink,
                username,
                tag_codes=tag_codes,
                include_custom=include_custom,
                days=days,
                min_score=min_score,
                sort_by=sort_by,
                limit=limit,
            )
            if "error" not in payload:
                _record_usage(token, identity, "query_interest_matches", int(payload.get("count", 0)), True)
            return payload

        return await run_in_threadpool(_work)

    @mcp.tool(annotations=_READONLY_ANNOTATIONS)
    async def get_curated_digest(
        flow: str = "daily_brief",
        edition_key: Optional[str] = None,
        subscription_token: Optional[str] = None,
    ) -> dict:
        """读取平台官方精选栏目期次（无需单独订阅对应系统源，需携带 dfeed_ 个人聚合令牌）：
        - flow: "daily_brief"（公共 AI 资讯日报，默认）或 "trending_picks"（GitHub 本周精选）。
        - edition_key: 可选期次键；不传默认取最新一期，支持传日期 YYYY-MM-DD、ISO 周次 YYYY-Www 或完整文章 ID。
        """
        effective_token = subscription_token or _token_from_header()

        def _work() -> dict:
            ok, token, identity = _resolve_feed_identity(effective_token)
            if not ok:
                _record_usage(token, None, "get_curated_digest", 0, False)
                return {"error": _FEED_TOKEN_REQUIRED_MSG}
            err = _validate_curated_digest_params(flow=flow, edition_key=edition_key)
            if err:
                return {"error": err}
            payload = _get_curated_digest_impl(db_sink, flow=flow, edition_key=edition_key)
            if "error" not in payload:
                metered = 1 if payload.get("edition") is not None else 0
                _record_usage(token, identity, "get_curated_digest", metered, True)
            return payload

        return await run_in_threadpool(_work)

    @mcp.tool(annotations=_READONLY_ANNOTATIONS)
    async def search_podcast_transcripts(
        query: str = "",
        queries: Optional[list[str]] = None,
        source_id: Optional[str] = None,
        publish_date_gte: Optional[str] = None,
        publish_date_lte: Optional[str] = None,
        top_k: int = 5,
        subscription_token: Optional[str] = None,
    ) -> list[dict]:
        """在订阅范围内已发布的播客原稿（来源逐字稿 publisher_transcript / ASR 逐字稿 normalized_transcript）中全文检索观点与讨论片段。
        - 每集最多返回 3 段 ≤ 800 字的命中原文窗口（附精确字符区间）及该期 AI 速读与评分标签；不导出整篇逐字稿，也不触发音频下载或转写。
        - 推荐传入 queries 中英文同义词列表；top_k 范围 1–20（默认 5）。
        """
        effective_token = subscription_token or _token_from_header()

        def _work() -> list[dict]:
            ok, scope_ids, token, identity = _resolve_subscription_scope(effective_token)
            if not ok:
                _record_usage(token, identity, "search_podcast_transcripts", 0, False)
                return [{"error": _TOKEN_REQUIRED_MSG}]
            err = _validate_podcast_search_params(
                query=query,
                queries=queries,
                source_id=source_id,
                publish_date_gte=publish_date_gte,
                publish_date_lte=publish_date_lte,
                top_k=top_k,
            )
            if err:
                return [{"error": err}]
            hint = _unsubscribed_public_source_hint(source_id, scope_ids)
            if hint is not None:
                _record_usage(token, identity, "search_podcast_transcripts", 0, True)
                return [hint]
            resolved_owner = _identity_username(identity)
            if resolved_owner is None:
                db_owner = _default_token_owner(db_sink, token)
                resolved_owner = db_owner if db_owner is not None else ""
            hits = _search_podcast_transcripts_impl(
                db_sink,
                query=query,
                queries=queries,
                source_id=source_id,
                source_ids=scope_ids,
                owner_username=resolved_owner,
                publish_date_gte=publish_date_gte,
                publish_date_lte=publish_date_lte,
                top_k=top_k,
            )
            _record_usage(token, identity, "search_podcast_transcripts", _count_items(hits), True)
            return hits

        return await run_in_threadpool(_work)

    @mcp.tool(annotations=_READONLY_ANNOTATIONS)
    async def list_favorites(
        shape: Optional[str] = None,
        source_id: Optional[str] = None,
        search: Optional[str] = None,
        limit: int = 20,
        skip: int = 0,
        subscription_token: Optional[str] = None,
    ) -> dict:
        """浏览或搜索当前用户在哆啦美收藏的内容（按收藏时间倒序，含双评分、AI 摘要、中文译题与 favorited_at）。
        - shape: 可选内容形态过滤（article, social, podcast）。
        - source_id: 可选按特定来源过滤；search: 可选关键词全文搜索（支持 <3 字短词）。
        - limit: 1–100（默认 20）；skip: 分页偏移（默认 0）。需携带 dfeed_ 个人聚合令牌。
        """
        effective_token = subscription_token or _token_from_header()

        def _work() -> dict:
            ok, token, identity = _resolve_feed_identity(effective_token)
            if not ok:
                _record_usage(token, None, "list_favorites", 0, False)
                return {"error": _FEED_TOKEN_REQUIRED_MSG}
            err = _validate_favorites_params(
                shape=shape,
                source_id=source_id,
                search=search,
                limit=limit,
                skip=skip,
            )
            if err:
                return {"error": err}
            username = _identity_username(identity)
            assert username is not None
            payload = _list_favorites_impl(
                db_sink,
                username,
                shape=shape,
                source_id=source_id,
                search=search,
                limit=limit,
                skip=skip,
            )
            if "error" not in payload:
                _record_usage(token, identity, "list_favorites", int(payload.get("count", 0)), True)
            return payload

        return await run_in_threadpool(_work)

    @mcp.prompt(
        name="what_i_care_about",
        title="我近期关心的 AI 资讯",
        description="读取你的兴趣标签、自定义兴趣与今日个人早报，汇总近期最值得你关注的 AI 资讯",
    )
    def what_i_care_about(days: int = 7) -> str:
        return (
            f"请使用 dorami-archive MCP 工具帮我梳理近 {int(days)} 天最值得我关注的 AI 与科技动态（若客户端已配置请求头鉴权，请直接调用工具，不要向我索要令牌）：\n"
            "1. 先调用 `get_my_preferences()` 查看我关注的规范兴趣标签、自定义语义兴趣以及今日个人早报状态；\n"
            "2. 若今日个人早报已就绪（ready/degraded），调用 `get_personal_brief()` 读取今日定制早报；同时调用 "
            f"`query_interest_matches(days={int(days)}, sort_by='score', limit=20)` 获取跨全站公开源的高分兴趣命中，"
            "并调用 `get_hot_events(window_hours=48, limit=5)` 补充全站多源印证的重大事件；\n"
            "3. 按我的兴趣主题分组呈现核心结论、主分、来源日期与原文链接；对最关键的 2–3 篇高价值内容可按需调用 `get_article` 补充细节。"
        )

    @mcp.prompt(
        name="today_brief",
        title="今日 AI 资讯早报",
        description="获取今日（或指定日期）的个人定制早报、公共精选日报与重大事件简报",
    )
    def today_brief(report_date: str = "") -> str:
        date_arg = f"report_date='{report_date.strip()}'" if report_date and report_date.strip() else ""
        key_arg = f", edition_key='{report_date.strip()}'" if report_date and report_date.strip() else ""
        target_label = report_date.strip() if report_date and report_date.strip() else "今日"
        return (
            f"请使用 dorami-archive MCP 工具为我生成 {target_label} 的 AI 资讯早报（直接调用工具，无需索要令牌）：\n"
            f"1. 调用 `get_personal_brief({date_arg})` 获取我的个人定制早报；若尚未编排，改用 `query_interest_matches(days=2, sort_by='score', limit=15)`；\n"
            f"2. 调用 `get_curated_digest(flow='daily_brief'{key_arg})` 与 `get_hot_events(window_hours=24, limit=5)` 对照全站重点与热点事件；\n"
            "3. 去重归并后按「重大事件 / 核心看点 / 深度阅读与播客」输出结构化简报，保留来源名、评分与原文链接。"
        )

    @mcp.prompt(
        name="hot_events",
        title="近期 AI 圈重大事件榜",
        description="盘点近期全站多源印证的 AI 热点事件榜、演进脉络与代表报道",
    )
    def hot_events(window_hours: int = 48) -> str:
        return (
            f"请调用 dorami-archive 的 `get_hot_events(window_hours={int(window_hours)}, limit=10, include_members=True)` "
            f"盘点近 {int(window_hours)} 小时 AI 圈多源印证的重大事件（直接调用工具，无需索要令牌）：\n"
            "1. 按事件重要度列出每件事的核心进展、报道来源数与代表稿摘要；\n"
            "2. 对有前序脉络或争议焦点的重点事件，可调用 `get_event_detail(event_id=...)` 或 `get_article(article_id=...)` 深挖一手细节。"
        )

    @mcp.prompt(
        name="topic_deep_dive",
        title="专题深度调研（含论文与播客原稿）",
        description="围绕指定技术专题联合检索高分文章、学术论文、热点事件与播客逐字稿片段",
    )
    def topic_deep_dive(topic: str, days: int = 30) -> str:
        clean_topic = (topic or "").strip() or "AI Agent"
        return (
            f"请围绕专题「{clean_topic}」使用 dorami-archive MCP 工具做近 {int(days)} 天的深度调研（直接调用工具，无需索要令牌）：\n"
            f"1. 将「{clean_topic}」扩展为 3–5 个中英文同义词/缩写列表 `queries=[...]`；\n"
            "2. 并行调用 `search_articles(queries=..., sort_by='score', top_k=15)` 与 `search_podcast_transcripts(queries=..., top_k=5)` "
            "（可按需加 `publish_date_gte` 限定时间窗口），同时检查 `get_hot_events(window_hours=168)` 中是否有相关重大事件；\n"
            "3. 对评分最高的核心论文、技术博客或教程调用 `get_article(article_id=...)` 精读全文，区分「一手论文/官方事实」与「播客从业者观点」，输出带出处的深度综述。"
        )

    return mcp
