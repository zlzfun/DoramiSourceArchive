from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import math
import re
from contextvars import ContextVar
from functools import lru_cache
from itertools import zip_longest
from typing import Annotated, Any, Iterable, Optional
from urllib.parse import urlsplit

from mcp.server.fastmcp import FastMCP
# 内部模块路径:mcp 顶层与 mcp.server.fastmcp 都不导出 TransportSecuritySettings。
# pyproject 的 mcp<2 上限是这行成立的前提,2.x 会移动该模块。
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BeforeValidator, StrictBool, StrictInt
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
    PersonalDigestItemRecord,
    PodcastQaChunkRecord,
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
        "description": "按内容形态、来源或多关键词并集浏览与检索当前用户的个人收藏夹（含未过滤总收藏数 total_unfiltered；需 dfeed_ 个人聚合令牌）",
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
_MAX_SQLITE_INT = (1 << 63) - 1
_MAX_QUERY_GROUPS = 16
_MAX_WORDS_PER_QUERY = 16
_MAX_TAG_FILTERS = 20
_PODCAST_SNIPPET_MAX_PER_EPISODE = 3
_PODCAST_SNIPPET_MAX_CHARS = 800
_COLD_PODCAST_PUBLICATION_CAP = 64
_SQL_WS_CHARS = content_classification.UNICODE_WHITESPACE
_VALID_BROWSE_SORTS = frozenset({"recent", "score"})
_VALID_SEARCH_SORTS = frozenset({"relevance", "recent", "score"})
_VALID_BRIEF_SECTIONS = frozenset(digest_selection.SECTION_ORDER)
_VALID_BRIEF_LANES = frozenset(lane.value for lane in SelectionLane)
_ISO_WEEK_RE = re.compile(r"^(\d{4})-[Ww](\d{2})$")
_URL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
_URL_START_RE = re.compile(r"https?://", re.IGNORECASE)
_CJK_OPEN_TO_CLOSE = {"「": "」", "『": "』", "（": "）", "【": "】", "《": "》", "〈": "〉"}
_CJK_CLOSE_SET = frozenset(_CJK_OPEN_TO_CLOSE.values())


def _strict_mcp_float(val: Any) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError("参数必须为数字（不接受布尔值或字符串）")
    fv = float(val)
    if not math.isfinite(fv):
        raise ValueError("参数必须为有限数字")
    return fv


_McpInt = StrictInt
_McpBool = StrictBool
_McpFloat = Annotated[float, BeforeValidator(_strict_mcp_float)]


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


def _subscription_owner_live_condition():
    return or_(
        ReaderSubscriptionRecord.owner_username.is_(None),
        func.trim(ReaderSubscriptionRecord.owner_username) == "",
        and_(
            UserRecord.username.is_not(None),
            UserRecord.is_active == True,  # noqa: E712
            UserRecord.role != "guest",
        ),
    )


def _db_subscription_token_owner_rejected(db_sink: DatabaseStorage, token: Optional[str]) -> bool:
    """若令牌对应数据库中的单订阅行且其非空 owner 账号不存在、已停用或为游客，返回 True 立即拦截。"""
    from api.tokens import hash_subscription_token

    if not token:
        return False
    token_hash = hash_subscription_token(token)
    with Session(db_sink.engine) as session:
        row = session.exec(
            select(
                ReaderSubscriptionRecord.owner_username,
                UserRecord.username,
                UserRecord.is_active,
                UserRecord.role,
            )
            .outerjoin(UserRecord, UserRecord.username == ReaderSubscriptionRecord.owner_username)
            .where(ReaderSubscriptionRecord.token_hash == token_hash)
        ).first()
        if row is None:
            return False
        raw_owner, u_name, u_active, u_role = row
        owner = (raw_owner or "").strip()
        if not owner:
            return False
        return bool(u_name is None or not u_active or u_role == "guest")


def _default_explicit_subscribed(db_sink: DatabaseStorage, token: str) -> Optional[list[str]]:
    """在当前 ``db_sink`` 上把令牌折算成真实订阅来源集（管理员零订阅即为 ``[]``，不放大到全库；无归属旧 ``dsub_`` 严格收窄为公开源）。"""
    from api.feed_service import (
        effective_dsub_source_ids,
        resolve_feed_token_owner,
        resolve_subscribed_source_ids,
    )
    from api.tokens import hash_subscription_token

    if not token:
        return None
    token_hash = hash_subscription_token(token)
    with Session(db_sink.engine) as session:
        record = session.exec(
            select(ReaderSubscriptionRecord)
            .outerjoin(UserRecord, UserRecord.username == ReaderSubscriptionRecord.owner_username)
            .where(
                ReaderSubscriptionRecord.token_hash == token_hash,
                ReaderSubscriptionRecord.is_active == True,  # noqa: E712
                _subscription_owner_live_condition(),
            )
        ).first()
        if record is not None:
            return effective_dsub_source_ids(session, record)
        owner = resolve_feed_token_owner(session, token)
        if owner is not None:
            return resolve_subscribed_source_ids(session, owner)
    return None


def _narrow_ownerless_dsub_scope(
    db_sink: DatabaseStorage,
    token: Optional[str],
    source_ids: Optional[list[str]],
) -> Optional[list[str]]:
    """若令牌对应数据库中的历史无归属 ``dsub_``，强制将其作用域收窄至允许外发的公开源（防御自定义 resolver 未剥离 ``user_rss_*``）。"""
    from api.tokens import hash_subscription_token

    if not token or not source_ids:
        return source_ids
    token_hash = hash_subscription_token(token)
    with Session(db_sink.engine) as session:
        record = session.exec(
            select(ReaderSubscriptionRecord).where(
                ReaderSubscriptionRecord.token_hash == token_hash,
                ReaderSubscriptionRecord.is_active == True,  # noqa: E712
            )
        ).first()
        if record is None or (record.owner_username or "").strip():
            return source_ids
        allowed_pub = _allowed_public_digest_sources(session, source_ids)
        return [sid for sid in source_ids if sid in allowed_pub]


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _has_nul(*values: Any) -> bool:
    for val in values:
        if isinstance(val, str) and "\x00" in val:
            return True
        if isinstance(val, (list, tuple)) and any(isinstance(x, str) and "\x00" in x for x in val):
            return True
    return False


def _json_in_clause(col, unique_values: list, param_name: str):
    """在 SQLite 上将任意长度的值集合打包为单 JSON 参数经 ``json_each`` 展开。"""
    param = bindparam(param_name, json.dumps(unique_values, ensure_ascii=False))
    subq = select(literal_column("value")).select_from(func.json_each(param))
    return col.in_(subq)


def _json_notin_clause(col, unique_values: list, param_name: str):
    param = bindparam(param_name, json.dumps(unique_values, ensure_ascii=False))
    subq = select(literal_column("value")).select_from(func.json_each(param))
    return col.notin_(subq)


def _source_ids_filter_clause(unique_ids: list[str], param_name: str = "scoped_sources_json"):
    """将任意规模的来源集合打包为单个 JSON 绑定参数（经 SQLite ``json_each`` 展开），
    避免多分支 ``UNION ALL`` 重复展开大 ``IN (...)`` 触碰 SQLite 32,766 绑定变量上限。"""
    return _json_in_clause(ArticleRecord.source_id, unique_ids, param_name)


def _article_ids_filter_clause(unique_ids: list[str], param_name: str = "scoped_articles_json"):
    """将任意规模的文章 ID 集合打包为单个 JSON 绑定参数（经 SQLite ``json_each`` 展开）。"""
    return _json_in_clause(ArticleRecord.id, unique_ids, param_name)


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
    """解析任意有效读取令牌的归属用户名；无归属旧 ``dsub_`` 返回 ``""``，无法识别或账号停用返回 ``None``。"""
    from api.feed_service import resolve_feed_token_owner
    from api.tokens import hash_subscription_token

    if not token:
        return None
    token_hash = hash_subscription_token(token)
    with Session(db_sink.engine) as session:
        record = session.exec(
            select(ReaderSubscriptionRecord)
            .outerjoin(UserRecord, UserRecord.username == ReaderSubscriptionRecord.owner_username)
            .where(
                ReaderSubscriptionRecord.token_hash == token_hash,
                ReaderSubscriptionRecord.is_active == True,  # noqa: E712
                _subscription_owner_live_condition(),
            )
        ).first()
        if record is not None:
            return (record.owner_username or "").strip()
        owner = resolve_feed_token_owner(session, token)
        if owner is not None:
            return owner.strip()
    return None


def _load_source_configs_map(
    session: Session,
    source_ids: Iterable[str],
    param_name: str = "src_cfgs_json",
) -> dict[str, SourceConfigRecord]:
    ordered = [sid for sid in dict.fromkeys(str(v or "").strip() for v in source_ids) if sid]
    if not ordered:
        return {}
    return {
        row.source_id: row
        for row in session.exec(
            select(SourceConfigRecord).where(_json_in_clause(SourceConfigRecord.source_id, ordered, param_name))
        ).all()
    }


def _external_ai_allowed_sources_batch(session: Session, source_ids: Iterable[str]) -> list[str]:
    """批量版 ``user_sources.external_ai_allowed_source_ids``：单参数 ``json_each`` 预载 ``SourceConfigRecord``，
    剔除含签名/凭证的私有 feed 与无配置行的孤儿 ``user_rss_*``，杜绝 N+1 与大 IN 绑定变量溢出。"""
    ordered = [
        sid
        for sid in dict.fromkeys(str(val or "").strip() for val in source_ids)
        if sid
    ]
    if not ordered:
        return []
    configs = _load_source_configs_map(session, ordered, "ext_ai_allowed_cfgs_json")
    allowed: list[str] = []
    for sid in ordered:
        cfg = configs.get(sid)
        if cfg is None:
            if not user_sources.is_user_source(sid):
                allowed.append(sid)
        elif not user_sources.source_is_credentialed(cfg):
            allowed.append(sid)
    return allowed


def _hostname_display_label(raw_url: str, fallback: str) -> str:
    try:
        host = (urlsplit(raw_url.strip()).hostname or "").strip().lower()
    except ValueError:
        host = ""
    if host.startswith("www.") and len(host) > 4:
        host = host[4:]
    return host or fallback


def _is_url_derived_name(name: str, cfg: Optional[SourceConfigRecord] = None) -> bool:
    stripped = (name or "").strip()
    if not stripped:
        return True
    if _URL_SCHEME_RE.match(stripped):
        return True
    if cfg is not None and cfg.url:
        cfg_url = cfg.url.strip()
        if cfg_url and (stripped == cfg_url or stripped == cfg_url[:80]):
            return True
    return False


def _safe_mcp_source_name(
    source_id: str,
    raw_name: Optional[str],
    cfg: Optional[SourceConfigRecord] = None,
) -> str:
    """生成对外安全的来源展示名：若自定源未填名称而默认回退成了完整 feed URL，
    仅保留站点主机名（或回退到 source_id），绝不经展示名外发 feed 路径与查询参数。"""
    candidate = (raw_name or "").strip()
    if not _is_url_derived_name(candidate, cfg):
        return candidate
    url_source = (cfg.url if (cfg is not None and cfg.url) else candidate) or ""
    if url_source and _URL_SCHEME_RE.match(url_source.strip()):
        return _hostname_display_label(url_source, source_id)
    return source_id


def _safe_mcp_source_names(session: Session, source_ids: Iterable[str]) -> dict[str, str]:
    from services.source_naming import _static_source_name

    ordered = [sid for sid in dict.fromkeys(str(v or "").strip() for v in source_ids) if sid]
    if not ordered:
        return {}
    resolved: dict[str, str] = {}
    pending: list[str] = []
    for sid in ordered:
        static_name = _static_source_name(sid)
        if static_name:
            resolved[sid] = _safe_mcp_source_name(sid, static_name, None)
        else:
            pending.append(sid)
    if pending:
        cfgs = _load_source_configs_map(session, pending, "safe_mcp_names_cfgs_json")
        for sid in pending:
            cfg = cfgs.get(sid)
            raw_name = (cfg.name if (cfg is not None and cfg.name) else "") or sid
            resolved[sid] = _safe_mcp_source_name(sid, raw_name, cfg)
    return resolved


def _sanitize_embedded_urls_in_label(text_val: Optional[str], fallback_sid: str = "") -> Optional[str]:
    if not text_val or "://" not in text_val:
        return text_val

    out: list[str] = []
    pos = 0
    n = len(text_val)
    while pos < n:
        m = _URL_START_RE.search(text_val, pos)
        if m is None:
            out.append(text_val[pos:])
            break
        start = m.start()
        out.append(text_val[pos:start])
        prefix = text_val[:start]
        outer_open_parens = max(0, prefix.count("(") - prefix.count(")"))

        cjk_depths: dict[str, int] = {}
        i = m.end()
        while i < n:
            ch = text_val[i]
            if ch.isspace() or ord(ch) < 32 or ch in "\"'<>":
                break
            if ch in _CJK_OPEN_TO_CLOSE:
                close_ch = _CJK_OPEN_TO_CLOSE[ch]
                cjk_depths[close_ch] = cjk_depths.get(close_ch, 0) + 1
                i += 1
                continue
            if ch in _CJK_CLOSE_SET:
                if cjk_depths.get(ch, 0) > 0:
                    cjk_depths[ch] -= 1
                    i += 1
                    continue
                break
            if ch in "，。；、" and sum(cjk_depths.values()) == 0:
                break
            i += 1

        raw_url = text_val[start:i]
        peeled_parens = 0
        suffix = ""
        while raw_url:
            if (
                raw_url.endswith(")")
                and peeled_parens < outer_open_parens
                and raw_url.count(")") > raw_url.count("(")
            ):
                suffix = ")" + suffix
                raw_url = raw_url[:-1]
                peeled_parens += 1
            elif raw_url[-1] in ".,;:!?]":
                suffix = raw_url[-1] + suffix
                raw_url = raw_url[:-1]
            else:
                break
        if not raw_url or "://" not in raw_url or raw_url.lower() in ("http://", "https://"):
            out.append(text_val[start:i])
        else:
            out.append(_hostname_display_label(raw_url, fallback_sid or "自定义来源") + suffix)
        pos = i

    return "".join(out)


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


@lru_cache(maxsize=16)
def _decode_source_kinds_json(raw_json: str) -> dict[str, str]:
    try:
        parsed = json.loads(raw_json or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _sqlite_item_kind(
    source_id: Optional[str],
    source_url: Optional[str],
    content_type: Optional[str],
    llm_kind: Optional[str],
    llm_genre: Optional[str],
    source_kinds_json: Optional[str],
) -> Optional[str]:
    rules = _decode_source_kinds_json(source_kinds_json or "{}")
    return content_classification.classify_item(
        source_id=source_id,
        source_url=source_url,
        content_type=content_type,
        content_genre=llm_genre,
        source_kinds=rules,
        content_kind=llm_kind,
    ).kind


def _sqlite_primary_score(
    content_type: Optional[str],
    source_id: Optional[str],
    source_url: Optional[str],
    quality_score: Optional[float],
    content_value: Optional[float],
    content_value_version: Optional[str],
    llm_kind: Optional[str],
    llm_genre: Optional[str],
    source_kinds_json: Optional[str],
) -> Optional[float]:
    try:
        if (content_type or "").strip() == "podcast_episode":
            return float(quality_score) if quality_score is not None else None
        news_val = float(quality_score) if quality_score is not None else None
        cv_val = (
            float(content_value)
            if (content_value is not None and content_value_version == CONTENT_VALUE_SCORING_VERSION)
            else None
        )
        if news_val is None and cv_val is None:
            return None
        if (news_val is None) != (cv_val is None):
            return news_val if news_val is not None else cv_val
        assert news_val is not None
        if news_val >= content_classification.PRIMARY_NEWS_OVERRIDE:
            return news_val
        kind = _sqlite_item_kind(source_id, source_url, content_type, llm_kind, llm_genre, source_kinds_json)
        dim = content_classification.primary_dimension(kind, news_val, cv_val)
        return news_val if dim == "news" else (cv_val if dim == "content" else None)
    except (TypeError, ValueError):
        return None


@lru_cache(maxsize=1024)
def _sqlite_norm_cf(raw: Optional[str]) -> str:
    if not raw:
        return ""
    text_val = str(raw)
    return (normalize_for_search(text_val) or text_val).casefold()


_FAV_SEARCHABLE_CACHE: ContextVar[Optional[dict[str, str]]] = ContextVar(
    "_FAV_SEARCHABLE_CACHE", default=None
)


class _LiteArticleProxy:
    __slots__ = ("content_type", "source_id", "source_url", "title", "content", "extensions_json")

    def __init__(
        self,
        content_type: Optional[str],
        source_id: Optional[str],
        source_url: Optional[str],
        title: Optional[str],
        content: Optional[str],
        extensions_json: Optional[str],
    ) -> None:
        self.content_type = content_type or ""
        self.source_id = source_id or ""
        self.source_url = source_url or ""
        self.title = title or ""
        self.content = content or ""
        self.extensions_json = extensions_json or "{}"


def _sqlite_fav_searchable_cf(
    content_type: Optional[str],
    source_id: Optional[str],
    source_url: Optional[str],
    title: Optional[str],
    content: Optional[str],
    extensions_json: Optional[str],
    aa_status: Optional[str],
    aa_analyzed_at: Optional[str],
    aa_summary: Optional[str],
    article_id: Optional[str] = None,
) -> str:
    """汇总收藏单条对外可交付的全部文本字段并做 Unicode 归一化 + casefold：
    包含标题、经指纹校验的中文译题（title_zh）、可交付正文（#41 受限论文仅含公开摘要）、
    经指纹校验的推文译文（social_zh）与可交付 AI 摘要（与 ``_extract_ai_summary`` 共用回退规则，绝不读取 #41 私有全文或未校验旧缓存）。"""
    cache = _FAV_SEARCHABLE_CACHE.get()
    if cache is not None and article_id and article_id in cache:
        return cache[article_id]

    proxy = _LiteArticleProxy(content_type, source_id, source_url, title, content, extensions_json)
    parts: list[str] = [proxy.title, delivery_body(proxy)]
    t_zh = cached_title(proxy)
    if t_zh:
        parts.append(t_zh)
    if proxy.content_type == "social_post":
        s_zh = _extract_social_zh(proxy)
        if isinstance(s_zh, dict):
            for k in ("text", "quoted"):
                val = s_zh.get(k)
                if isinstance(val, str) and val:
                    parts.append(val)
    ai_sum = ""
    if aa_status == "succeeded" or aa_analyzed_at is not None:
        if aa_summary and str(aa_summary).strip():
            ai_sum = str(aa_summary).strip()
    if not ai_sum:
        ext = delivery_metadata(proxy)
        if isinstance(ext, dict):
            s_fallback = ext.get("summary_zh")
            if isinstance(s_fallback, str) and s_fallback.strip():
                ai_sum = s_fallback.strip()
    if ai_sum:
        parts.append(ai_sum)
    joined = "\n".join(p for p in parts if p)
    normalized = (normalize_for_search(joined) or joined).casefold()
    if cache is not None and article_id:
        cache[article_id] = normalized
    return normalized


def _ensure_sqlite_utc_fn(session: Session) -> None:
    """在当前 SQLite 连接上幂等注册确定性微秒级 UTC 归一化与零变量开销分类/主分/收藏检索函数。"""
    conn = session.connection()
    if conn.dialect.name != "sqlite":
        return
    raw_driver = getattr(conn.connection, "driver_connection", None) or getattr(conn, "connection", None)
    if raw_driver is not None and hasattr(raw_driver, "create_function"):
        raw_driver.create_function("dorami_utc_iso", 1, _to_utc_micro_iso, deterministic=True)
        raw_driver.create_function("dorami_item_kind", 6, _sqlite_item_kind, deterministic=True)
        raw_driver.create_function("dorami_primary_score", 9, _sqlite_primary_score, deterministic=True)
        raw_driver.create_function("dorami_norm_cf", 1, _sqlite_norm_cf, deterministic=True)
        raw_driver.create_function("dorami_fav_searchable_cf", 9, _sqlite_fav_searchable_cf, deterministic=True)
        raw_driver.create_function("dorami_fav_searchable_cf", 10, _sqlite_fav_searchable_cf, deterministic=True)


def _has_time_sep(val: str) -> bool:
    return "T" in val or "t" in val or " " in val


def _parse_strict_date_bound(
    raw: Optional[str],
    field_name: str,
    *,
    is_upper: bool,
) -> tuple[Optional[dt.datetime], Optional[str]]:
    """严格校验 ``YYYY-MM-DD`` 或带分隔符的 ISO-8601 / RFC 3339 时间戳（拒绝 ``YYYYMMDD`` 等紧凑串），
    并折算成统一的 UTC 时刻供合法性与上下界顺序比较。"""
    if raw is None or not str(raw).strip():
        return None, None
    val = str(raw).strip()
    if len(val) < 10 or val[4] != "-" or val[7] != "-":
        return None, f"{field_name} 必须为 YYYY-MM-DD 或合法 ISO-8601 时间戳"
    try:
        date_part = dt.date.fromisoformat(val[:10])
    except ValueError:
        return None, f"{field_name} 日期无效: {raw}"
    if len(val) == 10:
        if not is_upper:
            try:
                bound_dt = dt.datetime.combine(date_part, dt.time.min, tzinfo=SHANGHAI).astimezone(dt.timezone.utc)
            except OverflowError:
                bound_dt = dt.datetime.min.replace(tzinfo=dt.timezone.utc)
        else:
            try:
                next_day = date_part + dt.timedelta(days=1)
                bound_dt = (
                    dt.datetime.combine(next_day, dt.time.min, tzinfo=SHANGHAI) - dt.timedelta(microseconds=1)
                ).astimezone(dt.timezone.utc)
            except OverflowError:
                bound_dt = dt.datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=dt.timezone.utc)
        return bound_dt, None
    if val[10] not in ("T", "t", " "):
        return None, f"{field_name} 时间戳格式无效: {raw}"
    parsed_utc = parse_article_time(val)
    if parsed_utc is None:
        return None, f"{field_name} 时间戳无效: {raw}"
    return parsed_utc, None


def _validate_date_range_strict(
    lower_raw: Optional[str],
    upper_raw: Optional[str],
    lower_name: str,
    upper_name: str,
) -> Optional[str]:
    low_dt, low_err = _parse_strict_date_bound(lower_raw, lower_name, is_upper=False)
    if low_err:
        return low_err
    up_dt, up_err = _parse_strict_date_bound(upper_raw, upper_name, is_upper=True)
    if up_err:
        return up_err
    if low_dt is not None and up_dt is not None and low_dt > up_dt:
        return f"{lower_name} 不能晚于 {upper_name}"
    return None


def _date_lower_condition(col, raw_start: str):
    """日期下界过滤：纯日期按日历前缀 ``>=``；完整时间戳（含大小写 T/Z）统一换算为 6 位微秒 UTC 时刻比较。"""
    val = str(raw_start).strip()
    if _has_time_sep(val):
        target = _to_utc_micro_iso(val)
        if target is not None:
            return func.dorami_utc_iso(col) >= target
    return col >= val


def _date_upper_condition(col, raw_end: str):
    """日期上界过滤：
    - 纯日期 ``YYYY-MM-DD`` 采用严格小于次日零点（``9999-12-31`` 防溢出改用 ``< '9999-12-31~'``）；
    - 完整时间戳（含大小写 T/Z）两端统一换算为保留 6 位微秒的 UTC 时刻比较（微秒级边界零舍入误差）。
    """
    val = str(raw_end).strip()
    if len(val) == 10 and not _has_time_sep(val):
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
    if _has_time_sep(val):
        target = _to_utc_micro_iso(val)
        if target is not None:
            return func.dorami_utc_iso(col) <= target
    end = val if _has_time_sep(val) else f"{val}T23:59:59"
    return col <= end


def _primary_score_expr(analysis_entity, source_kinds: Optional[dict[str, str]] = None):
    """与 ``content_classification.score_projection`` 1:1 对齐的主分 SQL 表达式（单 JSON 参数绑定变量安全）。"""
    rules = dict(source_kinds if source_kinds is not None else content_classification.source_default_kinds())
    sk_param = bindparam("mcp_source_kinds_json", json.dumps(rules, ensure_ascii=False, sort_keys=True))
    return func.dorami_primary_score(
        ArticleRecord.content_type,
        ArticleRecord.source_id,
        ArticleRecord.source_url,
        analysis_entity.quality_score,
        analysis_entity.content_value,
        analysis_entity.content_value_version,
        analysis_entity.content_kind,
        analysis_entity.content_genre,
        sk_param,
    )


def _mcp_kind_condition(kinds: Iterable[str], source_kinds: Optional[dict[str, str]] = None):
    """绑定变量安全的 ``kind_condition``（复用单参数 ``dorami_item_kind`` + ``json_each``）。"""
    from sqlalchemy import false

    wanted = [k for k in content_classification.ITEM_KINDS if k in set(kinds)]
    if not wanted:
        return false()
    rules = dict(source_kinds if source_kinds is not None else content_classification.source_default_kinds())
    sk_param = bindparam("mcp_source_kinds_json", json.dumps(rules, ensure_ascii=False, sort_keys=True))
    item_k = func.dorami_item_kind(
        ArticleRecord.source_id,
        ArticleRecord.source_url,
        ArticleRecord.content_type,
        select(ArticleAnalysisRecord.content_kind)
        .where(ArticleAnalysisRecord.article_id == ArticleRecord.id)
        .scalar_subquery(),
        select(ArticleAnalysisRecord.content_genre)
        .where(ArticleAnalysisRecord.article_id == ArticleRecord.id)
        .scalar_subquery(),
        sk_param,
    )
    return _json_in_clause(item_k, wanted, "mcp_wanted_kinds_json")


def _parse_tag_tokens_or_error(tag_code: Optional[str]) -> tuple[Optional[list[str]], Optional[str]]:
    if not tag_code or not str(tag_code).strip():
        return None, None
    tokens = list(dict.fromkeys(t.strip().casefold() for t in str(tag_code).split(",") if t.strip()))
    if len(tokens) > _MAX_TAG_FILTERS:
        return None, f"tag_code 最多支持 {_MAX_TAG_FILTERS} 个标签条件"
    return tokens or None, None


def _tag_filter_condition(tokens: Optional[list[str]]):
    """按规范标签 code / 中英文名 / 别名筛选文章（单 JSON 绑定参数 + json_each）。"""
    if not tokens:
        return None
    tokens_json = json.dumps(list(tokens), ensure_ascii=False)
    return text(
        """EXISTS (
            SELECT 1 FROM article_tag_assignments AS ata
            JOIN cms_tags AS ct ON ct.id = ata.tag_id
            JOIN json_each(:mcp_tag_filter_json) AS jtok
            WHERE ata.article_id = articles.id
              AND ct.status = 'active'
              AND (
                  lower(ct.code) = jtok.value
                  OR lower(ct.name_zh) = jtok.value
                  OR lower(ct.name_en) = jtok.value
                  OR EXISTS (
                      SELECT 1 FROM cms_tag_aliases AS cta
                      WHERE cta.tag_id = ct.id
                        AND lower(cta.alias) = jtok.value
                  )
              )
        )"""
    ).bindparams(bindparam("mcp_tag_filter_json", tokens_json))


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
    limit: int = 20,
    skip: int = 0,
    has_content: Optional[bool] = None,
) -> Optional[str]:
    if _has_nul(source_id, content_type, kind, tag_code, sort_by, publish_date_start, publish_date_end):
        return "参数中不得包含空字符 (NUL)"
    if has_content is not None and not isinstance(has_content, bool):
        return "has_content 必须为布尔值"
    if not _is_strict_int(limit) or abs(int(limit)) > _MAX_SQLITE_INT:
        return "limit 必须为合法整数"
    if not _is_strict_int(skip) or int(skip) < 0 or int(skip) > _MAX_SQLITE_INT:
        return f"skip 须在 0 到 {_MAX_SQLITE_INT} 之间"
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
    top_k: Optional[int] = None,
) -> Optional[str]:
    if _has_nul(
        query, queries, source_id, content_type, kind, tag_code,
        sort_by, publish_date_gte, publish_date_lte, context_separator,
    ):
        return "参数中不得包含空字符 (NUL)"
    if top_k is not None and (not _is_strict_int(top_k) or abs(int(top_k)) > _MAX_SQLITE_INT):
        return "top_k 必须为合法整数"
    score_err = _validate_min_score(min_score)
    if score_err:
        return score_err
    if max_chars is not None and (not _is_strict_int(max_chars) or int(max_chars) < 0 or int(max_chars) > _MAX_SQLITE_INT):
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
        cfg = configs.get(sid)
        if cfg is not None and user_sources.source_is_credentialed(cfg):
            return
        if cfg is None and user_sources.is_user_source(sid):
            return
        is_sub = subscribed_set is not None and sid in subscribed_set
        is_private = sid in private_user_ids or sid.startswith(user_sources.USER_SOURCE_PREFIX)
        if is_private and not is_sub:
            return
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
        raw_name = (
            (preset and preset.get("name"))
            or (sys_meta and sys_meta.get("name"))
            or (cfg and cfg.name)
            or friendly_source_name(sid)
        )
        name = _safe_mcp_source_name(sid, raw_name, cfg)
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
    unique_ids = list(dict.fromkeys(ordered_ids))
    by_id = {
        rec.id: rec
        for rec in session.exec(
            select(ArticleRecord).where(_article_ids_filter_clause(unique_ids, "load_records_ids_json"))
        ).all()
    }
    return [by_id[aid] for aid in ordered_ids if aid in by_id]


def _batch_load_intelligence(
    session: Session,
    records: list[ArticleRecord],
) -> tuple[dict[str, ArticleAnalysisRecord], dict[str, list[dict]], dict[str, str], dict[str, str]]:
    source_kinds = content_classification.source_default_kinds()
    if not records:
        return {}, {}, source_kinds, {}
    article_ids = list(dict.fromkeys(r.id for r in records if r.id))
    analyses: dict[str, ArticleAnalysisRecord] = {}
    tags_by_article: dict[str, list[dict]] = {aid: [] for aid in article_ids}
    if article_ids:
        for row in session.exec(
            select(ArticleAnalysisRecord).where(
                _json_in_clause(ArticleAnalysisRecord.article_id, article_ids, "intel_analyses_ids_json")
            )
        ).all():
            analyses[row.article_id] = row
        tag_rows = session.exec(
            select(ArticleTagAssignmentRecord, CmsTagRecord)
            .join(CmsTagRecord, CmsTagRecord.id == ArticleTagAssignmentRecord.tag_id)
            .where(
                _json_in_clause(ArticleTagAssignmentRecord.article_id, article_ids, "intel_tags_ids_json"),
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
    source_names = _safe_mcp_source_names(session, [r.source_id or "" for r in records])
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
        source_names.get(sid)
        if source_names and sid in source_names
        else _safe_mcp_source_name(sid, friendly_source_name(sid))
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
        limit=limit,
        skip=skip,
        has_content=has_content,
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
            q = q.where(_mcp_kind_condition(parsed_kinds, source_kinds))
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


def _normalize_short_words_like_json(words: list[str]) -> str:
    patterns = [
        f"%{_escape_like(w)}%"
        for w in ((normalize_for_search(raw) or raw).strip().casefold() for raw in words)
        if w
    ]
    return json.dumps(list(dict.fromkeys(patterns)), ensure_ascii=False)


def _short_words_condition(words: list[str], param_key: str):
    """以单个 JSON 数组参数 + 原生 C 层 LIKE 检查全部短词是否各自至少命中标题、启用标签（含别名）或正文之一。"""
    pname = f"sw_m_{param_key}"
    patterns_json = _normalize_short_words_like_json(words)
    return text(
        f"""NOT EXISTS (
            SELECT 1 FROM json_each(:{pname}) AS sw
            WHERE lower(coalesce(articles.title, '')) NOT LIKE sw.value ESCAPE '\\'
              AND lower(coalesce(articles.content, '')) NOT LIKE sw.value ESCAPE '\\'
              AND NOT EXISTS (
                  SELECT 1 FROM article_tag_assignments AS ata
                  JOIN cms_tags AS ct ON ct.id = ata.tag_id
                  WHERE ata.article_id = articles.id
                    AND ct.status = 'active'
                    AND (
                        lower(ct.code) LIKE sw.value ESCAPE '\\'
                        OR lower(ct.name_zh) LIKE sw.value ESCAPE '\\'
                        OR lower(ct.name_en) LIKE sw.value ESCAPE '\\'
                        OR EXISTS (
                            SELECT 1 FROM cms_tag_aliases AS cta
                            WHERE cta.tag_id = ct.id
                              AND lower(cta.alias) LIKE sw.value ESCAPE '\\'
                        )
                    )
              )
        )"""
    ).bindparams(bindparam(pname, patterns_json))


def _short_word_condition(word: str):
    return _short_words_condition([word], f"w_{abs(hash(word)) % 1000000}")


def _short_words_tier_expr(words: list[str], param_key: str):
    """以两个 JSON 数组参数 + 原生 LIKE 计算短词命中层级：1=全命中标题，2=全命中标题或标签，3=正文。"""
    p_t1 = f"sw_t1_{param_key}"
    p_t2 = f"sw_t2_{param_key}"
    patterns_json = _normalize_short_words_like_json(words)
    all_title = text(
        f"""NOT EXISTS (
            SELECT 1 FROM json_each(:{p_t1}) AS sw
            WHERE lower(coalesce(articles.title, '')) NOT LIKE sw.value ESCAPE '\\'
        )"""
    ).bindparams(bindparam(p_t1, patterns_json))
    all_title_or_tag = text(
        f"""NOT EXISTS (
            SELECT 1 FROM json_each(:{p_t2}) AS sw
            WHERE lower(coalesce(articles.title, '')) NOT LIKE sw.value ESCAPE '\\'
              AND NOT EXISTS (
                  SELECT 1 FROM article_tag_assignments AS ata
                  JOIN cms_tags AS ct ON ct.id = ata.tag_id
                  WHERE ata.article_id = articles.id
                    AND ct.status = 'active'
                    AND (
                        lower(ct.code) LIKE sw.value ESCAPE '\\'
                        OR lower(ct.name_zh) LIKE sw.value ESCAPE '\\'
                        OR lower(ct.name_en) LIKE sw.value ESCAPE '\\'
                        OR EXISTS (
                            SELECT 1 FROM cms_tag_aliases AS cta
                            WHERE cta.tag_id = ct.id
                              AND lower(cta.alias) LIKE sw.value ESCAPE '\\'
                        )
                    )
              )
        )"""
    ).bindparams(bindparam(p_t2, patterns_json))
    return case((all_title, literal_column("1")), (all_title_or_tag, literal_column("2")), else_=literal_column("3"))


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
            base_filters.append(_mcp_kind_condition(parsed_kinds, source_kinds))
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
        pub_order = func.coalesce(ArticleRecord.publish_date, literal_column("''"))

        def _short_words_tier_and_match(words: list[str], param_key: str):
            return _short_words_tier_expr(words, param_key), [_short_words_condition(words, param_key)]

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
                extra_sw = [_short_words_condition(short_words, "single_fts")] if short_words else []
                q = q.where(
                    *base_filters,
                    text(f"{FTS_TABLE} MATCH :fts_q_single").bindparams(
                        bindparam("fts_q_single", fts_match)
                    ),
                    *extra_sw,
                )
                rel_cols = (bm25_col.asc(), pub_order.desc())
            else:
                target_words = short_words or words
                tier_expr, must_match = _short_words_tier_and_match(target_words, "single_sw")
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
                    case((p_score.is_(None), literal_column("1")), else_=literal_column("0")).asc(),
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
                            literal_column("0").label("tier"),
                            bm25_col.label("bscore"),
                        )
                        .select_from(fts_tbl)
                        .where(match_pred)
                    )
                extra_sw = [_short_words_condition(short_words, f"br_fts_{idx}")] if short_words else []
                return (
                    select(
                        rowid_col.label("rid"),
                        literal_column("0").label("tier"),
                        bm25_col.label("bscore"),
                    )
                    .select_from(ArticleRecord)
                    .join(fts_tbl, literal_column(f"{FTS_TABLE}.rowid") == rowid_col)
                    .where(
                        *scope_preds,
                        match_pred,
                        *extra_sw,
                    )
                )
            target_words = short_words or words
            tier_expr, must_match = _short_words_tier_and_match(target_words, f"br_sw_{idx}")
            return (
                select(
                    rowid_col.label("rid"),
                    tier_expr.label("tier"),
                    literal_column("0.0").label("bscore"),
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
        source_name = source_names.get(sid) or _safe_mcp_source_name(sid, friendly_source_name(sid))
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
    if not isinstance(include_members, bool):
        return {"error": "include_members 必须为布尔值"}
    if not _is_strict_int(window_hours) or not 1 <= int(window_hours) <= event_board.MAX_WINDOW_HOURS:
        return {"error": f"窗口须在 1 到 {event_board.MAX_WINDOW_HOURS} 小时之间"}
    if not _is_strict_int(limit) or not 1 <= int(limit) <= event_board.BOARD_LIMIT:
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
    if not _is_strict_int(event_id) or abs(int(event_id)) > _MAX_SQLITE_INT:
        return {"error": "event_id 必须为合法整数"}
    if not _is_strict_int(window_hours) or not 1 <= int(window_hours) <= event_board.MAX_WINDOW_HOURS:
        return {"error": f"窗口须在 1 到 {event_board.MAX_WINDOW_HOURS} 小时之间"}
    with Session(db_sink.engine) as session:
        result = event_board.read_event(session, int(event_id), window_hours=int(window_hours))
    if result is None:
        return {"error": f"Event '{event_id}' not found.", "error_code": "event_not_found"}
    return {"status": "success", "event": result}


def _latest_ready_brief_date(session: Session, username: str) -> Optional[str]:
    from services import personal_digest_refresh as digest_refresh

    batch_size = 50
    offset = 0
    while True:
        rows = session.exec(
            select(PersonalDigestEditionRecord)
            .where(
                PersonalDigestEditionRecord.owner_username == username,
                PersonalDigestEditionRecord.status.in_([
                    PersonalDigestStatus.READY.value,
                    PersonalDigestStatus.DEGRADED.value,
                ]),
                or_(
                    func.trim(func.coalesce(PersonalDigestEditionRecord.expected_source_ids_json, "[]")) != "[]",
                    func.trim(func.coalesce(PersonalDigestEditionRecord.interest_snapshot_json, "[]")) != "[]",
                    exists(
                        select(1).where(
                            PersonalDigestItemRecord.edition_id == PersonalDigestEditionRecord.id
                        )
                    ),
                ),
            )
            .order_by(
                PersonalDigestEditionRecord.report_date.desc(),
                PersonalDigestEditionRecord.revision.desc(),
            )
            .offset(offset)
            .limit(batch_size)
        ).all()
        if not rows:
            return None
        for row in rows:
            if not digest_refresh.is_empty_preferences_edition(session, row):
                return row.report_date
        if len(rows) < batch_size:
            return None
        offset += batch_size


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

        configs = _load_source_configs_map(session, allowed_subs, "pref_allowed_cfgs_json")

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
            raw_name = (
                (preset and preset.get("name"))
                or (sys_meta and sys_meta.get("name"))
                or (cfg and cfg.name)
                or friendly_source_name(sid)
            )
            name = _safe_mcp_source_name(sid, raw_name, cfg)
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


def _sanitize_mcp_interest_evidence(
    evidence: Any,
    article: Optional[ArticleRecord],
) -> dict[str, Any]:
    """在 MCP 出口按 ``delivery_body(article)`` 二次过滤自定义兴趣引文，防止 #41 受限论文全文句子经引文外发。"""
    if not isinstance(evidence, dict):
        return {"reason": "", "quotes": [], "redaction": "evidence_unavailable"}
    ev = dict(evidence)
    raw_quotes = ev.get("quotes")
    if not isinstance(raw_quotes, list):
        return ev
    if article is None:
        if raw_quotes:
            ev["quotes"] = []
            ev["reason"] = ""
            ev["redaction"] = "evidence_unavailable"
        return ev
    if article.content_type == "podcast_episode":
        return ev
    deliverable = delivery_body(article) or ""
    title_text = article.title or ""
    kept_quotes: list[dict[str, Any]] = []
    for q in raw_quotes:
        if not isinstance(q, dict):
            continue
        q_text = q.get("text")
        if not isinstance(q_text, str) or not q_text:
            continue
        skind = q.get("source_kind")
        if skind == "title":
            if q_text in title_text:
                kept_quotes.append(q)
        else:
            if q_text in deliverable:
                kept_quotes.append(q)
    if len(kept_quotes) != len(raw_quotes):
        ev["quotes"] = kept_quotes
        if not kept_quotes:
            ev["reason"] = ""
            ev["redaction"] = "evidence_unavailable"
    return ev


def _mcp_brief_allowed_sources(
    session: Session,
    username: str,
    candidate_sids: Iterable[str],
) -> set[str]:
    """个人早报 MCP 出口的三重实时权限交集：非隐藏/模板/墓碑 ∧ 本人可读（排除已退订或他人 user_rss_*）∧ 允许外部 AI 交付（排除含凭证源）。"""
    ordered = [sid for sid in dict.fromkeys(str(s or "").strip() for s in candidate_sids) if sid]
    if not ordered:
        return set()
    unavailable = source_visibility.reader_unavailable_source_ids(session)
    templates = source_catalog.template_ids()
    tombstones = set(source_catalog.tombstone_ids())
    unauth = set(user_sources.unauthorized_user_source_ids(session, username, ordered))
    pre_filtered = [
        sid
        for sid in ordered
        if sid not in unavailable and sid not in templates and sid not in tombstones and sid not in unauth
    ]
    return set(_external_ai_allowed_sources_batch(session, pre_filtered))


def _mcp_recompute_brief_readiness(
    session: Session,
    edition_rec: PersonalDigestEditionRecord,
    allowed_expected: list[str],
    allowed_due: list[str],
    safe_names: dict[str, str],
) -> dict[str, Any]:
    """仅基于已通过三重权限校验的冻结来源集合重算 ``readiness``（含 ``sources`` 与 ``analysis``），不泄露任何已隐藏/退订/含凭证来源或计数。"""
    from api.routers import personal_briefs as personal_briefs_router

    now_sh = dt.datetime.now(SHANGHAI)
    probe = PersonalDigestEditionRecord(
        id=edition_rec.id,
        owner_username=edition_rec.owner_username,
        report_date=edition_rec.report_date,
        revision=edition_rec.revision,
        status=edition_rec.status,
        expected_source_ids_json=json.dumps(allowed_expected, ensure_ascii=False),
        due_source_ids_json=json.dumps(allowed_due, ensure_ascii=False),
        check_after=edition_rec.check_after,
        cutoff_at=edition_rec.cutoff_at,
        deadline_at=edition_rec.deadline_at,
        created_at=edition_rec.created_at,
        updated_at=edition_rec.updated_at,
    )
    raw_ready = personal_briefs_router.readiness_progress(session, probe, now=now_sh)
    if isinstance(raw_ready, dict) and isinstance(raw_ready.get("sources"), dict):
        src_part = dict(raw_ready["sources"])
        cleaned_pending = []
        for entry in src_part.get("pending_sources") or []:
            if not isinstance(entry, dict):
                continue
            sid = str(entry.get("source_id") or "")
            if not sid:
                continue
            cleaned_pending.append({
                "source_id": sid,
                "name": safe_names.get(sid) or _safe_mcp_source_name(sid, entry.get("name")),
            })
        src_part["pending_sources"] = cleaned_pending
        raw_ready = {**raw_ready, "sources": src_part}
    return raw_ready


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
                    "该日期的个人早报尚未编排（个人早报每日早晨定时自动编排，MCP 只读接口不触发后台生成，切勿据历史期次时间戳推测今日出刊时刻）；"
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

        try:
            raw_orig_expected = [str(s) for s in (json.loads(edition_rec.expected_source_ids_json or "[]") or []) if s]
        except (TypeError, ValueError):
            raw_orig_expected = []
        try:
            raw_orig_due = [str(s) for s in (json.loads(edition_rec.due_source_ids_json or "[]") or []) if s]
        except (TypeError, ValueError):
            raw_orig_due = []

        raw_item_rows = session.exec(
            select(PersonalDigestItemRecord.id, PersonalDigestItemRecord.snapshot_json).where(
                PersonalDigestItemRecord.edition_id == edition_rec.id
            )
        ).all()
        stored_item_count = len(raw_item_rows)
        raw_rel_count_by_id: dict[int, int] = {}
        for row_id, raw_snap_json in raw_item_rows:
            if row_id is None:
                continue
            try:
                parsed_raw_snap = json.loads(raw_snap_json or "{}")
            except (TypeError, ValueError):
                parsed_raw_snap = {}
            if isinstance(parsed_raw_snap, dict) and isinstance(parsed_raw_snap.get("related_sources"), list):
                raw_rel_count_by_id[int(row_id)] = len(parsed_raw_snap["related_sources"])

        serialized = personal_briefs_router.serialize_edition(
            session,
            edition_rec,
            include_items=True,
            include_freshness=(target_date == today),
        )

        candidate_sids: list[str] = [*raw_orig_expected, *raw_orig_due]
        readiness = serialized.get("readiness")
        if isinstance(readiness, dict) and isinstance(readiness.get("sources"), dict):
            for p in readiness["sources"].get("pending_sources") or []:
                if isinstance(p, dict) and p.get("source_id"):
                    candidate_sids.append(str(p["source_id"]))
        item_article_ids: list[str] = []
        for item in serialized.get("items") or []:
            if item.get("article_id"):
                item_article_ids.append(str(item["article_id"]))
            snap = item.get("snapshot") or {}
            if snap.get("source_id"):
                candidate_sids.append(str(snap["source_id"]))
            for link in snap.get("related_sources") or []:
                if isinstance(link, dict) and link.get("source_id"):
                    candidate_sids.append(str(link["source_id"]))

        allowed_ext = _mcp_brief_allowed_sources(session, username, candidate_sids)
        safe_names = _safe_mcp_source_names(session, allowed_ext)
        article_by_id = {
            art.id: art
            for art in _load_records_by_ids(session, item_article_ids)
        }

        allowed_expected = [s for s in raw_orig_expected if s in allowed_ext]
        allowed_due = [s for s in raw_orig_due if s in allowed_ext]
        had_excluded_scope = (
            len(allowed_expected) != len(raw_orig_expected)
            or len(allowed_due) != len(raw_orig_due)
        )
        serialized["expected_source_ids"] = allowed_expected
        serialized["due_source_ids"] = allowed_due

        if edition_rec.status in {
            PersonalDigestStatus.PENDING.value,
            PersonalDigestStatus.GENERATING.value,
        }:
            serialized["readiness"] = _mcp_recompute_brief_readiness(
                session,
                edition_rec,
                allowed_expected,
                allowed_due,
                safe_names,
            )

        filtered_items: list[dict[str, Any]] = []
        removed_any_related = False
        for item in serialized.get("items") or []:
            snap = dict(item.get("snapshot") or {})
            sid = str(snap.get("source_id") or "")
            if not sid or sid not in allowed_ext:
                continue
            orig_snap_source_name = snap.get("source_name")
            resolved_safe_name = safe_names.get(sid) or _safe_mcp_source_name(sid, orig_snap_source_name)
            if "source_name" in snap:
                snap["source_name"] = resolved_safe_name
            raw_url_source_label = (
                orig_snap_source_name.strip()
                if isinstance(orig_snap_source_name, str)
                and _URL_SCHEME_RE.match(orig_snap_source_name.strip())
                else ""
            )
            removed_related_here = False
            if "related_sources" in snap and isinstance(snap["related_sources"], list):
                orig_rel = snap["related_sources"]
                kept_rel = []
                for link in orig_rel:
                    if not isinstance(link, dict):
                        removed_related_here = True
                        continue
                    rsid = str(link.get("source_id") or "")
                    if not rsid or rsid not in allowed_ext:
                        removed_related_here = True
                        continue
                    clean_link = dict(link)
                    if "source_name" in clean_link:
                        clean_link["source_name"] = (
                            safe_names.get(rsid) or _safe_mcp_source_name(rsid, clean_link.get("source_name"))
                        )
                    kept_rel.append(clean_link)
                orig_raw_rel_count = raw_rel_count_by_id.get(
                    int(item["id"]) if isinstance(item.get("id"), int) else -1,
                    len(orig_rel),
                )
                if len(kept_rel) != len(orig_rel) or len(kept_rel) != orig_raw_rel_count:
                    removed_related_here = True
                snap["related_sources"] = kept_rel
                if isinstance(snap.get("source_count"), int) and snap["source_count"] != 1 + len(kept_rel):
                    removed_related_here = True
            if removed_related_here:
                removed_any_related = True
                if "source_count" in snap:
                    snap["source_count"] = 1 + len(snap.get("related_sources") or [])

            redact_breaking_count = (
                clean_item_lane := str(item.get("selection_lane") or "")
            ) == "breaking" and (removed_related_here or had_excluded_scope)
            if "selection_reason" in snap and isinstance(snap["selection_reason"], str):
                s_reason = snap["selection_reason"]
                if raw_url_source_label and raw_url_source_label in s_reason:
                    s_reason = s_reason.replace(raw_url_source_label, resolved_safe_name)
                s_reason = _sanitize_embedded_urls_in_label(s_reason, sid) or ""
                if redact_breaking_count:
                    s_reason = re.sub(r"\d+\s*家来源同时报道，\s*", "", s_reason)
                snap["selection_reason"] = s_reason

            clean_item = {**item, "snapshot": snap}
            if "selection_reason" in clean_item and isinstance(clean_item["selection_reason"], str):
                t_reason = clean_item["selection_reason"]
                if raw_url_source_label and raw_url_source_label in t_reason:
                    t_reason = t_reason.replace(raw_url_source_label, resolved_safe_name)
                t_reason = _sanitize_embedded_urls_in_label(t_reason, sid) or ""
                if redact_breaking_count:
                    t_reason = re.sub(r"\d+\s*家来源同时报道，\s*", "", t_reason)
                clean_item["selection_reason"] = t_reason
            if isinstance(clean_item.get("breaking"), dict) and (removed_related_here or had_excluded_scope):
                brk = dict(clean_item["breaking"])
                brk.pop("source_count", None)
                clean_item["breaking"] = brk

            art_rec = article_by_id.get(str(clean_item.get("article_id") or ""))
            if isinstance(clean_item.get("interest_matches"), list):
                new_im = []
                for m_entry in clean_item["interest_matches"]:
                    if isinstance(m_entry, dict) and m_entry.get("ref", {}).get("kind") == "custom":
                        m_copy = dict(m_entry)
                        m_copy["evidence"] = _sanitize_mcp_interest_evidence(m_copy.get("evidence"), art_rec)
                        new_im.append(m_copy)
                    else:
                        new_im.append(m_entry)
                clean_item["interest_matches"] = new_im
            if isinstance(clean_item.get("interest_evidence"), dict):
                clean_item["interest_evidence"] = {
                    cid_key: _sanitize_mcp_interest_evidence(ev_val, art_rec)
                    for cid_key, ev_val in clean_item["interest_evidence"].items()
                }
            filtered_items.append(clean_item)

        had_excluded_items = len(filtered_items) != stored_item_count

        if had_excluded_scope or had_excluded_items or removed_any_related:
            serialized["selection_stats"] = None

        if "custom_interest_summary" in serialized:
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

        for idx, it in enumerate(filtered_items):
            it["position"] = idx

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
    include_custom: bool = True,
) -> Optional[str]:
    if _has_nul(tag_codes, sort_by):
        return "参数中不得包含空字符 (NUL)"
    if not isinstance(include_custom, bool):
        return "include_custom 必须为布尔值"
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
    tokens_json = json.dumps(lowered_list, ensure_ascii=False)
    direct_rows = session.exec(
        select(CmsTagRecord).where(
            CmsTagRecord.status == "active",
            text(
                """EXISTS (
                    SELECT 1 FROM json_each(:resolve_active_tags_json) AS jtok
                    WHERE jtok.value = lower(cms_tags.code)
                       OR jtok.value = lower(cms_tags.name_zh)
                       OR jtok.value = lower(cms_tags.name_en)
                )"""
            ).bindparams(bindparam("resolve_active_tags_json", tokens_json)),
        )
    ).all()
    alias_rows = session.exec(
        select(CmsTagRecord, CmsTagAliasRecord.alias)
        .join(CmsTagAliasRecord, CmsTagAliasRecord.tag_id == CmsTagRecord.id)
        .where(
            CmsTagRecord.status == "active",
            _json_in_clause(func.lower(CmsTagAliasRecord.alias), lowered_list, "resolve_active_tag_aliases_json"),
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
        include_custom=include_custom,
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
        active_custom = []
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
            if include_custom:
                active_custom = custom_interests.list_conditions(session, username, active_only=True)
        else:
            explicit_tokens = list(dict.fromkeys(t.strip() for t in tag_codes if isinstance(t, str) and t.strip()))
            if explicit_tokens:
                target_tags, unmatched_tag_codes = _resolve_active_tags_for_tokens(session, explicit_tokens)
                # 显式指定 tag_codes 时严格按指定规范标签筛选；若 include_custom=True 且某项精确匹配当前用户启用中的自定义兴趣名称，
                # 自动将该自定义兴趣纳入筛选并从 unmatched_tag_codes 移除（不混入未指定的其余自定义兴趣）。
                if include_custom:
                    all_user_custom = custom_interests.list_conditions(session, username, active_only=True)
                    lowered_explicit = {tok.casefold() for tok in explicit_tokens}
                    active_custom = [
                        c for c in all_user_custom
                        if (c.name or "").strip().casefold() in lowered_explicit
                    ]
                    if active_custom:
                        matched_custom_names = {(c.name or "").strip().casefold() for c in active_custom}
                        unmatched_tag_codes = [
                            tok for tok in unmatched_tag_codes
                            if tok.casefold() not in matched_custom_names
                        ]
            else:
                target_tags = {}
                if include_custom:
                    active_custom = custom_interests.list_conditions(session, username, active_only=True)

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

        extra_meta: dict[str, Any] = {"unmatched_tag_codes": unmatched_tag_codes} if unmatched_tag_codes else {}
        if not allowed_sources:
            return {"status": "success", "count": 0, "days": safe_days, "items": [], **extra_meta}

        _ensure_sqlite_utc_fn(session)
        now_sh = dt.datetime.now(SHANGHAI)
        cutoff_dt = dt.datetime.combine(
            now_sh.date() - dt.timedelta(days=safe_days),
            dt.time.min,
            tzinfo=SHANGHAI,
        )
        cutoff_utc_iso = _to_utc_micro_iso(cutoff_dt.isoformat())
        # 上界抑制未来异常日期文章霸榜，保留 5 分钟时钟偏斜宽限。
        upper_utc_iso = _to_utc_micro_iso((now_sh + dt.timedelta(minutes=5)).isoformat())
        assert cutoff_utc_iso is not None and upper_utc_iso is not None
        utc_pub_col = func.dorami_utc_iso(ArticleRecord.publish_date)

        custom_by_article: dict[str, list[dict[str, Any]]] = {}
        active_custom_ids = [int(c.id) for c in active_custom if c.id is not None]
        if active_custom_ids:
            from models.custom_interests import (
                InterestArticleMatchRecord,
                InterestMatchJobRecord,
                InterestSemanticScanRecord,
                UserInterestConditionRecord,
            )
            from services import accounts as accounts_svc, interest_governance_llm
            from services.interest_evidence_windows import CONTRACT_VERSION

            base_custom_where = [
                InterestArticleMatchRecord.owner_username == username,
                UserInterestConditionRecord.owner_username == username,
                UserInterestConditionRecord.status == "active",
                _json_in_clause(UserInterestConditionRecord.id, active_custom_ids, "interest_target_cids_json"),
                InterestArticleMatchRecord.condition_revision == UserInterestConditionRecord.revision,
                InterestArticleMatchRecord.matcher_version == custom_interests.MATCHER_VERSION,
                _source_ids_filter_clause(allowed_sources, "interest_custom_cand_sources_json"),
                utc_pub_col.is_not(None),
                utc_pub_col >= cutoff_utc_iso,
                utc_pub_col <= upper_utc_iso,
            ]
            cand_q = (
                select(ArticleRecord.id)
                .distinct()
                .select_from(InterestArticleMatchRecord)
                .join(
                    UserInterestConditionRecord,
                    UserInterestConditionRecord.id == InterestArticleMatchRecord.condition_id,
                )
                .join(ArticleRecord, ArticleRecord.id == InterestArticleMatchRecord.article_id)
                .where(
                    *base_custom_where,
                    InterestArticleMatchRecord.outcome == "core",
                )
            )
            if min_score is not None:
                cand_analysis = aliased(ArticleAnalysisRecord)
                cand_score = _primary_score_expr(cand_analysis, source_kinds)
                cand_q = cand_q.outerjoin(cand_analysis, cand_analysis.article_id == ArticleRecord.id).where(
                    cand_score.is_not(None),
                    cand_score >= float(min_score),
                )
            window_custom_aids = [str(aid) for aid in session.exec(cand_q).all() if aid]

            verified_cond_ids_in_window: set[int] = set()
            snap_cache: dict[Any, Any] = {}
            if window_custom_aids:
                for match, condition, article in custom_interests.current_matches(
                    session,
                    username,
                    condition_ids=active_custom_ids,
                    article_ids=window_custom_aids,
                    limit=None,
                    snapshot_cache=snap_cache,
                ):
                    if article.source_id not in allowed_set:
                        continue
                    if condition.id is not None:
                        verified_cond_ids_in_window.add(int(condition.id))
                    try:
                        raw_ev = json.loads(match.evidence_json)
                    except (TypeError, ValueError):
                        raw_ev = {}
                    method, safe_ev = reader_interests.safe_evidence(
                        raw_ev,
                        article,
                        custom_interests.bound_evidence_snapshot(session, article, raw_ev, cache=snap_cache),
                    )
                    sanitized_ev = _sanitize_mcp_interest_evidence(safe_ev, article)
                    custom_by_article.setdefault(article.id, []).append({
                        "kind": "custom",
                        "id": str(condition.id),
                        "name": condition.name,
                        "revision": condition.revision,
                        "method": method,
                        "evidence": sanitized_ev,
                    })

            zero_hit_conds = [
                c for c in active_custom
                if c.id is not None and int(c.id) not in verified_cond_ids_in_window
            ]
            if zero_hit_conds:
                user_rec = session.get(UserRecord, username)
                semantic_ready = bool(
                    user_rec
                    and user_rec.is_active
                    and user_rec.ai_beta_enabled
                    and accounts_svc.ai_beta_global_enabled(session)
                    and interest_governance_llm.current_verifier_policy(session) is not None
                )
                zero_ids = [int(c.id) for c in zero_hit_conds if c.id is not None]
                job_pending_cids: set[int] = set()
                scan_pending_cids: set[int] = set()
                unknown_cids: set[int] = set()
                if semantic_ready and zero_ids:
                    job_rows = session.exec(
                        select(InterestMatchJobRecord).where(
                            _json_in_clause(InterestMatchJobRecord.condition_id, zero_ids, "interest_pending_jobs_json")
                        )
                    ).all()
                    rev_by_cid = {int(c.id): int(c.revision) for c in zero_hit_conds if c.id is not None}
                    for job in job_rows:
                        cid = int(job.condition_id)
                        expected_rev = rev_by_cid.get(cid)
                        if expected_rev is None:
                            continue
                        next_utc = _to_utc_micro_iso(job.next_attempt_at) or ""
                        upd_utc = _to_utc_micro_iso(job.updated_at) or ""
                        # save_condition 初建/改版任务时 next_attempt_at == updated_at；
                        # worker 完成一轮耗尽扫描且无待处理页时释放租约、清空 cursor/last_error 并将 next_attempt_at 推后 300s。
                        if (
                            int(job.condition_revision) != expected_rev
                            or bool((job.lease_token or "").strip())
                            or bool((job.cursor or "").strip())
                            or bool((job.last_error or "").strip())
                            or next_utc <= upd_utc
                        ):
                            job_pending_cids.add(cid)

                    scan_rows = session.exec(
                        select(InterestSemanticScanRecord.condition_id)
                        .distinct()
                        .select_from(InterestSemanticScanRecord)
                        .join(
                            UserInterestConditionRecord,
                            UserInterestConditionRecord.id == InterestSemanticScanRecord.condition_id,
                        )
                        .join(ArticleRecord, ArticleRecord.id == InterestSemanticScanRecord.article_id)
                        .where(
                            InterestSemanticScanRecord.owner_username == username,
                            UserInterestConditionRecord.owner_username == username,
                            _json_in_clause(UserInterestConditionRecord.id, zero_ids, "interest_pending_scans_cids_json"),
                            InterestSemanticScanRecord.condition_revision == UserInterestConditionRecord.revision,
                            InterestSemanticScanRecord.contract_version == CONTRACT_VERSION,
                            InterestSemanticScanRecord.status.in_(["deferred", "partial"]),
                            _source_ids_filter_clause(allowed_sources, "interest_pending_scans_sources_json"),
                            utc_pub_col.is_not(None),
                            utc_pub_col >= cutoff_utc_iso,
                            utc_pub_col <= upper_utc_iso,
                        )
                    ).all()
                    scan_pending_cids = {int(cid) for cid in scan_rows if cid is not None}

                    has_pub_transcript = exists(
                        select(1)
                        .select_from(PodcastTextPublicationRecord)
                        .join(
                            PodcastTextArtifactRecord,
                            (PodcastTextArtifactRecord.id == PodcastTextPublicationRecord.artifact_id)
                            & (PodcastTextArtifactRecord.episode_id == PodcastTextPublicationRecord.episode_id)
                            & (PodcastTextArtifactRecord.kind == PodcastTextPublicationRecord.kind)
                            & (PodcastTextArtifactRecord.authority_id == PodcastTextPublicationRecord.authority_id),
                        )
                        .where(
                            PodcastTextPublicationRecord.episode_id == ArticleRecord.id,
                            PodcastTextPublicationRecord.status == "published",
                            PodcastTextPublicationRecord.published_at.is_not(None),
                            PodcastTextPublicationRecord.kind.in_(
                                ["publisher_transcript", "normalized_transcript"]
                            ),
                            func.trim(func.coalesce(PodcastTextArtifactRecord.inline_text, ""), _SQL_WS_CHARS) != "",
                        )
                    )
                    scannable_text_pred = or_(
                        and_(
                            ArticleRecord.content_type == "podcast_episode",
                            has_pub_transcript,
                        ),
                        and_(
                            ArticleRecord.content_type != "podcast_episode",
                            func.trim(func.coalesce(ArticleRecord.content, ""), _SQL_WS_CHARS) != "",
                        ),
                    )
                    ev_method = func.json_extract(InterestArticleMatchRecord.evidence_json, "$.method")
                    unk_rows = session.exec(
                        select(InterestArticleMatchRecord.condition_id)
                        .distinct()
                        .select_from(InterestArticleMatchRecord)
                        .join(
                            UserInterestConditionRecord,
                            UserInterestConditionRecord.id == InterestArticleMatchRecord.condition_id,
                        )
                        .join(ArticleRecord, ArticleRecord.id == InterestArticleMatchRecord.article_id)
                        .where(
                            InterestArticleMatchRecord.owner_username == username,
                            UserInterestConditionRecord.owner_username == username,
                            _json_in_clause(UserInterestConditionRecord.id, zero_ids, "interest_unknown_cids_json"),
                            InterestArticleMatchRecord.condition_revision == UserInterestConditionRecord.revision,
                            InterestArticleMatchRecord.matcher_version == custom_interests.MATCHER_VERSION,
                            # 无已发布逐字稿的播客单集或空正文条目由 worker 记为 deterministic_title + unknown（无可扫全文），不视为语义待办。
                            or_(
                                and_(
                                    InterestArticleMatchRecord.outcome == "unknown",
                                    ev_method == "semantic",
                                ),
                                and_(
                                    ev_method == "deterministic_title",
                                    InterestArticleMatchRecord.outcome.in_(["unknown", "mention"]),
                                    scannable_text_pred,
                                ),
                            ),
                            _source_ids_filter_clause(allowed_sources, "interest_unknown_sources_json"),
                            utc_pub_col.is_not(None),
                            utc_pub_col >= cutoff_utc_iso,
                            utc_pub_col <= upper_utc_iso,
                        )
                    ).all()
                    unknown_cids = {int(cid) for cid in unk_rows if cid is not None}

                candidate_pending = [
                    c
                    for c in zero_hit_conds
                    if c.name
                    and c.id is not None
                    and (
                        not semantic_ready
                        or int(c.id) in job_pending_cids
                        or int(c.id) in scan_pending_cids
                        or int(c.id) in unknown_cids
                    )
                ]
                if min_score is not None and semantic_ready and candidate_pending:
                    # 仅对仍处于待扫/部分未决且因 min_score 未返回命中的条件逐篇惰性补验（排除首轮已核验过的 window_custom_aids），找到首篇有效 core 命中即停。
                    already_checked_aids = set(window_custom_aids)
                    still_pending = []
                    for c in candidate_pending:
                        cid = int(c.id)
                        low_aids = [
                            str(aid)
                            for aid in session.exec(
                                select(ArticleRecord.id)
                                .select_from(InterestArticleMatchRecord)
                                .join(
                                    UserInterestConditionRecord,
                                    UserInterestConditionRecord.id == InterestArticleMatchRecord.condition_id,
                                )
                                .join(ArticleRecord, ArticleRecord.id == InterestArticleMatchRecord.article_id)
                                .where(
                                    InterestArticleMatchRecord.owner_username == username,
                                    UserInterestConditionRecord.owner_username == username,
                                    UserInterestConditionRecord.id == cid,
                                    InterestArticleMatchRecord.condition_revision == UserInterestConditionRecord.revision,
                                    InterestArticleMatchRecord.matcher_version == custom_interests.MATCHER_VERSION,
                                    InterestArticleMatchRecord.outcome == "core",
                                    _source_ids_filter_clause(allowed_sources, "interest_low_score_sources_json"),
                                    utc_pub_col.is_not(None),
                                    utc_pub_col >= cutoff_utc_iso,
                                    utc_pub_col <= upper_utc_iso,
                                )
                                .order_by(InterestArticleMatchRecord.updated_at.desc(), InterestArticleMatchRecord.id)
                            ).all()
                            if aid and str(aid) not in already_checked_aids
                        ]
                        has_verified_core = False
                        for aid in low_aids:
                            hits = custom_interests.current_matches(
                                session,
                                username,
                                condition_ids=[cid],
                                article_ids=[aid],
                                limit=1,
                                snapshot_cache=snap_cache,
                            )
                            if any(art.source_id in allowed_set for _, _, art in hits):
                                has_verified_core = True
                                break
                        if not has_verified_core:
                            still_pending.append(c)
                    candidate_pending = still_pending

                pending_names = list(dict.fromkeys(c.name for c in candidate_pending if c.name))
                if pending_names:
                    extra_meta["pending_custom_interests"] = pending_names
                    extra_meta["custom_interest_hint"] = (
                        f"自定义兴趣（{'、'.join(pending_names)}）尚在后台语义评估或当前节点未完成语义核验，"
                        "暂未返回语义命中；可提取其关键词调用 search_articles(queries=[...]) 做全文检索兜底。"
                    )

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

        q = select(ArticleRecord)
        analysis_alias = aliased(ArticleAnalysisRecord)
        needs_analysis = min_score is not None or sort_mode == "score"
        p_score = _primary_score_expr(analysis_alias, source_kinds) if needs_analysis else None
        if needs_analysis:
            q = q.outerjoin(analysis_alias, analysis_alias.article_id == ArticleRecord.id)

        q = q.where(
            _source_ids_filter_clause(allowed_sources, "interest_allowed_sources_json"),
            or_(*match_preds),
            utc_pub_col.is_not(None),
            utc_pub_col >= cutoff_utc_iso,
            utc_pub_col <= upper_utc_iso,
        )
        if min_score is not None and p_score is not None:
            q = q.where(p_score.is_not(None), p_score >= float(min_score))

        if sort_mode == "score" and p_score is not None:
            q = q.order_by(
                case((p_score.is_(None), 1), else_=0).asc(),
                p_score.desc(),
                utc_pub_col.desc(),
                ArticleRecord.id.desc(),
            )
        else:
            q = q.order_by(utc_pub_col.desc(), ArticleRecord.id.desc())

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


def _safe_trending_week_bounds(raw_key: str) -> Optional[tuple[str, str, str]]:
    """把 ``YYYY-MM-DD``、``YYYY-Www`` 或带 ``trending_picks_`` 前缀的期次键安全折算为 ``(week_id, monday_iso, sunday_iso)``。
    既兼容旧节点同步来的按日 ID（``trending_picks_YYYY-MM-DD``），又防止 ``9999-12-31`` 计算周日溢出。"""
    token = raw_key.strip()
    if token.startswith("trending_picks_"):
        token = token[len("trending_picks_"):]
    valid_date, _ = _validate_iso_date(token)
    monday: Optional[dt.date] = None
    if valid_date is not None:
        day = dt.date.fromisoformat(valid_date)
        monday = day - dt.timedelta(days=day.weekday())
    else:
        m = _ISO_WEEK_RE.match(token)
        if m is not None:
            try:
                monday = dt.date.fromisocalendar(int(m.group(1)), int(m.group(2)), 1)
            except ValueError:
                monday = None
    if monday is None:
        return None
    iso_year, iso_week, _ = monday.isocalendar()
    week_id = f"{iso_year}-W{iso_week:02d}"
    monday_iso = monday.isoformat()
    try:
        sunday_iso = (monday + dt.timedelta(days=6)).isoformat()
    except OverflowError:
        sunday_iso = "9999-12-31"
    return week_id, monday_iso, sunday_iso


def _allowed_public_digest_sources(session: Session, candidate_sids: Iterable[str]) -> set[str]:
    ordered = [sid for sid in dict.fromkeys(str(s or "").strip() for s in candidate_sids) if sid]
    if not ordered:
        return set()
    unavailable = source_visibility.reader_unavailable_source_ids(session)
    templates = source_catalog.template_ids()
    tombstones = set(source_catalog.tombstone_ids())
    private_users = user_sources.user_source_ids(session)
    pre = [
        sid
        for sid in ordered
        if sid not in unavailable
        and sid not in templates
        and sid not in tombstones
        and sid not in private_users
        and not sid.startswith(user_sources.USER_SOURCE_PREFIX)
    ]
    return set(_external_ai_allowed_sources_batch(session, pre))


def _build_public_daily_brief_extensions(
    *,
    report_date: str,
    items: list[dict[str, Any]],
    included_article_ids: list[str],
    articles_count: int,
    categories_count: int,
    content_recommendations: Optional[list[dict[str, Any]]] = None,
    generated_at: Optional[str] = None,
) -> dict[str, Any]:
    """仅按公开白名单字段构造公共日报 ``extensions``，杜绝 ``translation_zh`` / ``summary_zh`` / ``image_notes`` 等旧译文或速读缓存带出已隐藏成员文本。"""
    out: dict[str, Any] = {
        "report_date": report_date,
        "articles_count": int(articles_count),
        "categories_count": int(categories_count),
        "included_article_ids": list(included_article_ids),
        "items": list(items),
    }
    if content_recommendations is not None:
        out["content_recommendations"] = list(content_recommendations)
    if generated_at:
        out["generated_at"] = str(generated_at)
    return out


def _project_mcp_daily_brief(
    session: Session,
    record: ArticleRecord,
    flow_obj,
) -> tuple[str, dict[str, Any], str, str]:
    """在 MCP 出口按当前可见公共来源复核并重投影公共日报（不回写库、不改同步契约）：
    - 出刊后某被收录来源若被隐藏，同步剔除其正文、items、merged_ids/extra_sources、附录 included_article_ids 与 content_recommendations，
      重新确定性渲染 Markdown 并重算收录计数；
    - 仅输出公开白名单扩展键（剥离缓存译文/速读），且正文与往期列表共用同一次投影；
    - 对缺少结构化成员归属（或 ``items=[]`` 却带非空正文）的历史日报，若无法核实全部成员仍属公开可见源，安全省略正文与扩展。"""
    from services import daily_brief as daily_brief_svc

    raw_ext = delivery_metadata(record)
    ext = dict(raw_ext) if isinstance(raw_ext, dict) else {}
    report_date = str(ext.get("report_date") or (record.publish_date or "")[:10])
    gen_at = str(ext.get("generated_at") or "") or None

    def _omitted_legacy_result() -> tuple[str, dict[str, Any], str, str]:
        redacted_ext = {
            "report_date": report_date,
            "articles_count": 0,
            "categories_count": 0,
            "items": [],
            "included_article_ids": [],
            "omitted_unattributed_legacy": True,
        }
        return "", redacted_ext, "", ""

    if not isinstance(ext.get("items"), list):
        raw_included = ext.get("included_article_ids")
        raw_recs = ext.get("content_recommendations")
        if isinstance(raw_included, list) and raw_included and not raw_recs:
            inc_ids = [str(x) for x in raw_included if isinstance(x, str) and x.strip()]
            if len(inc_ids) == len(raw_included):
                loaded = {a.id: a for a in _load_records_by_ids(session, inc_ids)}
                if len(loaded) == len(set(inc_ids)):
                    cand_sids = [a.source_id or "" for a in loaded.values()]
                    allowed_pub = _allowed_public_digest_sources(session, cand_sids)
                    if all((a.source_id or "") in allowed_pub for a in loaded.values()):
                        clean_legacy_ext = _build_public_daily_brief_extensions(
                            report_date=report_date,
                            items=[],
                            included_article_ids=inc_ids,
                            articles_count=int(ext.get("articles_count") or len(inc_ids)),
                            categories_count=int(ext.get("categories_count") or 0),
                            generated_at=gen_at,
                        )
                        short_summary, meta_row = flow_obj.period_summary(clean_legacy_ext)
                        return delivery_body(record), clean_legacy_ext, short_summary, meta_row
        return _omitted_legacy_result()

    raw_items = [e for e in ext.get("items") or [] if isinstance(e, dict)]
    raw_included = [str(i) for i in (ext.get("included_article_ids") or []) if isinstance(i, str) and i]
    raw_recs = [r for r in (ext.get("content_recommendations") or []) if isinstance(r, dict)]

    # 若 items / included_article_ids / content_recommendations 全空却存在非空正文（或声称收录数 > 0），无法核实成员可见性，必须按历史无归属版面保护
    if not raw_items and not raw_included and not raw_recs and (
        bool((record.content or "").strip()) or int(ext.get("articles_count") or 0) > 0
    ):
        return _omitted_legacy_result()

    ref_aids: list[str] = list(raw_included)
    for idx, entry in enumerate(raw_items):
        aid = str(entry.get("id") or (raw_included[idx] if idx < len(raw_included) else ""))
        if aid:
            ref_aids.append(aid)
        for mid in entry.get("merged_ids") or []:
            if mid:
                ref_aids.append(str(mid))
    for rec_entry in raw_recs:
        if rec_entry.get("id"):
            ref_aids.append(str(rec_entry["id"]))

    live_articles = {a.id: a for a in _load_records_by_ids(session, ref_aids)}

    cand_sids: list[str] = []
    for entry in raw_items:
        if entry.get("source_id"):
            cand_sids.append(str(entry["source_id"]))
    for rec_entry in raw_recs:
        if rec_entry.get("source_id"):
            cand_sids.append(str(rec_entry["source_id"]))
    for art in live_articles.values():
        if art.source_id:
            cand_sids.append(art.source_id)

    allowed_pub = _allowed_public_digest_sources(session, cand_sids)
    cfgs_pub = _load_source_configs_map(session, allowed_pub, "digest_pub_cfgs_json")
    safe_names = _safe_mcp_source_names(session, allowed_pub)

    def _source_allowed(stored_sid: str, live_art: Optional[ArticleRecord]) -> tuple[bool, str]:
        live_sid = (live_art.source_id or "").strip() if live_art is not None else ""
        clean_stored = (stored_sid or "").strip()
        effective = live_sid or clean_stored
        if not effective:
            return False, ""
        if clean_stored and clean_stored not in allowed_pub:
            return False, effective
        if live_sid and live_sid not in allowed_pub:
            return False, effective
        return effective in allowed_pub, effective

    kept_scored = []
    kept_item_dicts: list[dict[str, Any]] = []
    changed = len(raw_items) != len(ext.get("items") or [])

    for idx, entry in enumerate(raw_items):
        aid = str(entry.get("id") or (raw_included[idx] if idx < len(raw_included) else ""))
        live_art = live_articles.get(aid) if aid else None
        ok_src, eff_sid = _source_allowed(str(entry.get("source_id") or ""), live_art)
        if not ok_src:
            changed = True
            continue

        entry_copy = dict(entry)
        if aid and not entry_copy.get("id"):
            entry_copy["id"] = aid
        entry_copy["source_id"] = eff_sid
        cur_src_label = str(entry_copy.get("source") or "")
        if _is_url_derived_name(cur_src_label, cfgs_pub.get(eff_sid)):
            safe_src_label = safe_names.get(eff_sid) or _safe_mcp_source_name(eff_sid, cur_src_label, cfgs_pub.get(eff_sid))
            if safe_src_label != cur_src_label:
                entry_copy["source"] = safe_src_label
                changed = True

        orig_merged = [str(m) for m in (entry_copy.get("merged_ids") or []) if m]
        orig_extra = [str(u) for u in (entry_copy.get("extra_sources") or []) if u]
        if orig_merged or orig_extra:
            kept_merged: list[str] = []
            allowed_extra_urls: set[str] = set()
            dropped_merged = False
            for mid in orig_merged:
                m_art = live_articles.get(mid)
                if m_art is not None and (m_art.source_id or "") in allowed_pub:
                    kept_merged.append(mid)
                    if m_art.source_url:
                        allowed_extra_urls.add(m_art.source_url.strip())
                else:
                    dropped_merged = True
            if dropped_merged or (orig_extra and not orig_merged):
                changed = True
                entry_copy["merged_ids"] = kept_merged
                entry_copy["extra_sources"] = [u for u in orig_extra if u.strip() in allowed_extra_urls]

        scored_obj = daily_brief_svc._scored_item_from_stored(entry_copy, aid or f"brief_item_{idx}")
        kept_scored.append(scored_obj)
        kept_item_dicts.append(scored_obj.to_reduce_dict())

    appendix_ids = raw_included[len(raw_items):]
    kept_appendix = []
    for app_id in appendix_ids:
        app_art = live_articles.get(app_id)
        if app_art is None or (app_art.source_id or "") not in allowed_pub or app_art.content_type == "podcast_episode":
            changed = True
            continue
        kept_appendix.append(
            daily_brief_svc.BriefCandidate(
                id=app_art.id,
                title=app_art.title or "",
                source_id=app_art.source_id or "",
                source_url=app_art.source_url or "",
                content_type=app_art.content_type or "",
                publish_date=app_art.publish_date or "",
                fetched_date=app_art.fetched_date or "",
                has_content=False,
                body="",
                source_role=daily_brief_svc.source_role(app_art.source_id or ""),
            )
        )

    kept_recs: list[dict[str, Any]] = []
    for rec_entry in raw_recs:
        rid = str(rec_entry.get("id") or "")
        r_art = live_articles.get(rid) if rid else None
        ok_rec, eff_rsid = _source_allowed(str(rec_entry.get("source_id") or ""), r_art)
        if not ok_rec:
            changed = True
            continue
        rec_copy = dict(rec_entry)
        rec_copy["source_id"] = eff_rsid
        cur_rec_src = str(rec_copy.get("source") or "")
        if _is_url_derived_name(cur_rec_src, cfgs_pub.get(eff_rsid)):
            safe_rec_src = safe_names.get(eff_rsid) or _safe_mcp_source_name(eff_rsid, cur_rec_src, cfgs_pub.get(eff_rsid))
            if safe_rec_src != cur_rec_src:
                rec_copy["source"] = safe_rec_src
                changed = True
        kept_recs.append(rec_copy)
    if len(kept_recs) != len(ext.get("content_recommendations") or []):
        changed = True

    has_recs_key = "content_recommendations" in ext
    if not changed:
        unchanged_ext = _build_public_daily_brief_extensions(
            report_date=report_date,
            items=kept_item_dicts,
            included_article_ids=raw_included,
            articles_count=int(ext.get("articles_count") or len(raw_included) or len(kept_item_dicts)),
            categories_count=int(
                ext.get("categories_count")
                or len({it.classification or it.candidate.content_type for it in kept_scored})
            ),
            content_recommendations=kept_recs if has_recs_key else None,
            generated_at=gen_at,
        )
        short_summary, meta_row = flow_obj.period_summary(unchanged_ext)
        return delivery_body(record), unchanged_ext, short_summary, meta_row

    new_included = [it.candidate.id for it in kept_scored] + [c.id for c in kept_appendix]
    new_categories = {it.classification or it.candidate.content_type for it in kept_scored}
    backfilled_cnt = sum(1 for it in kept_scored if it.backfilled)
    rendered_md = daily_brief_svc.render_brief_markdown(
        kept_scored,
        kept_appendix,
        report_date=report_date,
        backfilled=backfilled_cnt,
        recommendations=kept_recs,
    )
    safe_ext = _build_public_daily_brief_extensions(
        report_date=report_date,
        items=kept_item_dicts,
        included_article_ids=new_included,
        articles_count=len(new_included),
        categories_count=len(new_categories),
        content_recommendations=kept_recs if (has_recs_key or kept_recs) else None,
        generated_at=gen_at,
    )
    short_summary, meta_row = flow_obj.period_summary(safe_ext)
    return rendered_md, safe_ext, short_summary, meta_row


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

        projection_cache: dict[str, tuple[str, dict[str, Any], str, str]] = {}

        def _get_brief_projection(rec: ArticleRecord) -> tuple[str, dict[str, Any], str, str]:
            cached = projection_cache.get(rec.id)
            if cached is None:
                cached = _project_mcp_daily_brief(session, rec, flow_obj)
                projection_cache[rec.id] = cached
            return cached

        recent_editions = generation_flows.list_periods(session, flow_obj, page=1, page_size=5)["items"]
        if flow_obj.id == "daily_brief" and recent_editions:
            recent_ids = [
                str(p.get("article_id") or p.get("id") or "")
                for p in recent_editions
                if isinstance(p, dict) and (p.get("article_id") or p.get("id"))
            ]
            recent_recs = {a.id: a for a in _load_records_by_ids(session, recent_ids)}
            projected_recent = []
            for p in recent_editions:
                p_copy = dict(p)
                aid_key = str(p_copy.get("article_id") or p_copy.get("id") or "")
                r_art = recent_recs.get(aid_key)
                if r_art is not None:
                    _, _, p_short, p_meta = _get_brief_projection(r_art)
                    p_copy["summary"] = p_short
                    if "meta" in p_copy:
                        p_copy["meta"] = p_meta
                    if "detail" in p_copy:
                        p_copy["detail"] = p_meta
                projected_recent.append(p_copy)
            recent_editions = projected_recent

        base_q = select(ArticleRecord).where(ArticleRecord.source_id == flow_obj.source_id)
        if clean_key is None:
            record = session.exec(
                base_q.order_by(ArticleRecord.publish_date.desc(), ArticleRecord.id.desc()).limit(1)
            ).first()
        else:
            exact_id_cond = or_(
                ArticleRecord.id == clean_key,
                ArticleRecord.id == f"{flow_obj.id}_{clean_key}",
            )
            exact_date_cond = func.substr(ArticleRecord.publish_date, 1, 10) == clean_key
            key_conds = [exact_id_cond, exact_date_cond]
            priority_whens = [
                (exact_id_cond, 0),
                (exact_date_cond, 1),
            ]
            if flow_obj.id == "trending_picks":
                bounds = _safe_trending_week_bounds(clean_key)
                if bounds is not None:
                    week_id, monday_iso, sunday_iso = bounds
                    week_id_cond = ArticleRecord.id == f"{flow_obj.id}_{week_id}"
                    week_range_cond = and_(
                        func.substr(ArticleRecord.publish_date, 1, 10) >= monday_iso,
                        func.substr(ArticleRecord.publish_date, 1, 10) <= sunday_iso,
                    )
                    key_conds.extend([week_id_cond, week_range_cond])
                    priority_whens.append((week_id_cond, 2))
                    priority_whens.append((week_range_cond, 3))
            priority_col = case(*priority_whens, else_=4)
            record = session.exec(
                base_q.where(or_(*key_conds))
                .order_by(priority_col.asc(), ArticleRecord.publish_date.desc(), ArticleRecord.id.desc())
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

        if flow_obj.id == "daily_brief":
            body_text, ext, short_summary, _ = _get_brief_projection(record)
        else:
            ext = delivery_metadata(record)
            short_summary, _ = flow_obj.period_summary(ext if isinstance(ext, dict) else {})
            body_text = delivery_body(record)

        edition_payload = {
            "id": record.id,
            "title": record.title,
            "title_zh": cached_title(record),
            "source_id": record.source_id,
            "source_name": flow_obj.name,
            "publish_date": record.publish_date,
            "generated_at": record.fetched_date or "",
            "summary": short_summary,
            "content": body_text,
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
        top_k=top_k,
    )
    if err:
        return err
    date_err = _validate_date_range_strict(
        publish_date_gte,
        publish_date_lte,
        "publish_date_gte",
        "publish_date_lte",
    )
    if date_err:
        return date_err
    if not _is_strict_int(top_k) or not 1 <= int(top_k) <= 20:
        return "top_k 须在 1 到 20 之间"
    if not _collect_search_terms(query, queries):
        return "请提供搜索关键词（query 或 queries 不能为空）"
    return None


def _extract_podcast_snippets(
    evidence_rows: list[dict[str, Any]],
    terms: list[str],
) -> tuple[str, list[dict[str, Any]]]:
    """从单集命中的逐字稿分块中提取最多 3 段严格零重叠（0 字符交集）且必含命中词的 ≤ 800 字精确原文片段窗口。"""
    if not evidence_rows:
        return "", []
    # 同一单集若同时存在来源逐字稿与 ASR 逐字稿，优先选用来源逐字稿，避免跨稿种重复返回同一句话。
    chosen_kind = (
        "publisher_transcript"
        if any(e.get("kind") == "publisher_transcript" for e in evidence_rows)
        else str(evidence_rows[0].get("kind") or "normalized_transcript")
    )
    filtered = [e for e in evidence_rows if e.get("kind") == chosen_kind]
    norm_tokens: list[str] = []
    for raw_term in terms:
        norm_full = (normalize_for_search(raw_term) or raw_term).strip()
        if not norm_full:
            continue
        if norm_full not in norm_tokens:
            norm_tokens.append(norm_full)
        for sub in norm_full.split():
            if sub and sub not in norm_tokens:
                norm_tokens.append(sub)

    compiled_patterns = [re.compile(re.escape(tok), re.IGNORECASE) for tok in norm_tokens]

    selected: list[dict[str, Any]] = []
    for ev in filtered:
        if len(selected) >= _PODCAST_SNIPPET_MAX_PER_EPISODE:
            break
        chunk_text = str(ev.get("text") or "")
        if not chunk_text.strip():
            continue
        norm_chunk = normalize_for_search(chunk_text) or chunk_text
        if len(norm_chunk) != len(chunk_text):
            norm_chunk = chunk_text
        base_offset = int(ev.get("range_start") or 0)
        chunk_len = len(chunk_text)

        # 收集当前分块中所有匹配区间（按出现位置升序、同起点长词优先），供同块或多块提取不重叠窗口。
        hit_spans: list[tuple[int, int]] = []
        for pat in compiled_patterns:
            for m in pat.finditer(norm_chunk):
                if m.end() > m.start():
                    hit_spans.append((m.start(), m.end()))
        if not hit_spans:
            continue
        hit_spans.sort(key=lambda sp: (sp[0], -(sp[1] - sp[0])))

        for rel_start, rel_end in hit_spans:
            if len(selected) >= _PODCAST_SNIPPET_MAX_PER_EPISODE:
                break
            abs_hit_start = base_offset + rel_start
            abs_hit_end = base_offset + rel_end
            # 若该命中点已与任何已选片段相交（或被包含），跳过以寻找新的未覆盖命中点。
            if any(
                min(abs_hit_end, prev["range_end"]) > max(abs_hit_start, prev["range_start"])
                for prev in selected
            ):
                continue

            # 按已选片段边界收紧可用区间 [bound_start, bound_end]，数学保证 0 字符重叠且必包含当前命中。
            bound_start = 0
            bound_end = chunk_len
            for prev in selected:
                p_start = prev["range_start"] - base_offset
                p_end = prev["range_end"] - base_offset
                if p_end <= rel_start:
                    bound_start = max(bound_start, p_end)
                elif p_start >= rel_end:
                    bound_end = min(bound_end, p_start)

            if bound_end <= bound_start or rel_start < bound_start or rel_end > bound_end:
                continue

            avail_len = bound_end - bound_start
            if avail_len <= _PODCAST_SNIPPET_MAX_CHARS:
                win_start, win_end = bound_start, bound_end
            else:
                lead = 160
                win_start = max(bound_start, rel_start - lead)
                win_start = min(win_start, bound_end - _PODCAST_SNIPPET_MAX_CHARS)
                # 确保命中词起点与尽可能多的词体落在窗口内
                if win_start > rel_start:
                    win_start = rel_start
                win_end = min(bound_end, win_start + _PODCAST_SNIPPET_MAX_CHARS)

            if win_end <= win_start:
                continue
            abs_start = base_offset + win_start
            abs_end = base_offset + win_end
            if any(
                min(abs_end, prev["range_end"]) > max(abs_start, prev["range_start"])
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

    return podcast_qa.LABELS.get(chosen_kind, chosen_kind), selected


def _mcp_podcast_indexed_chunk_base_query(
    allowed_sources: list[str],
    publish_date_gte: Optional[str],
    publish_date_lte: Optional[str],
):
    q = (
        select(
            PodcastQaChunkRecord,
            PodcastTextPublicationRecord.kind,
            PodcastQaIndexRecord.content_hash,
            ArticleRecord,
        )
        .join(PodcastQaIndexRecord, PodcastQaIndexRecord.artifact_id == PodcastQaChunkRecord.artifact_id)
        .join(
            PodcastTextPublicationRecord,
            and_(
                PodcastTextPublicationRecord.artifact_id == PodcastQaChunkRecord.artifact_id,
                PodcastTextPublicationRecord.episode_id == PodcastQaChunkRecord.episode_id,
            ),
        )
        .join(
            PodcastTextArtifactRecord,
            and_(
                PodcastTextArtifactRecord.id == PodcastTextPublicationRecord.artifact_id,
                PodcastTextArtifactRecord.episode_id == PodcastTextPublicationRecord.episode_id,
                PodcastTextArtifactRecord.kind == PodcastTextPublicationRecord.kind,
                PodcastTextArtifactRecord.authority_id == PodcastTextPublicationRecord.authority_id,
                PodcastTextArtifactRecord.content_hash == PodcastQaIndexRecord.content_hash,
            ),
        )
        .join(ArticleRecord, ArticleRecord.id == PodcastQaChunkRecord.episode_id)
        .where(
            PodcastTextPublicationRecord.status == "published",
            PodcastTextPublicationRecord.published_at.is_not(None),
            PodcastTextPublicationRecord.kind.in_(podcast_qa.KINDS),
            PodcastQaIndexRecord.valid == True,  # noqa: E712
            PodcastQaIndexRecord.projection_version == podcast_qa.PROJECTION_VERSION,
            ArticleRecord.content_type == "podcast_episode",
            _source_ids_filter_clause(allowed_sources, "podcast_idx_sources_json"),
        )
    )
    if publish_date_gte:
        q = q.where(_date_lower_condition(ArticleRecord.publish_date, publish_date_gte))
    if publish_date_lte:
        q = q.where(_date_upper_condition(ArticleRecord.publish_date, publish_date_lte))
    return q


def _mcp_search_indexed_podcast_chunks(
    session: Session,
    *,
    allowed_sources: list[str],
    terms: list[str],
    publish_date_gte: Optional[str],
    publish_date_lte: Optional[str],
    limit: int,
) -> list[list[tuple[dict[str, Any], ArticleRecord]]]:
    """在已就绪的 ``podcast_qa_chunks`` 投影上做纯只读检索（来源集经 ``json_each`` 传递，日期谓词直接下推到 SQL ``LIMIT`` 之前）。"""
    from storage.fts import _sql_normalize_expr
    from storage.podcast_qa_fts import FTS_TABLE as PODCAST_FTS_TABLE

    base = _mcp_podcast_indexed_chunk_base_query(allowed_sources, publish_date_gte, publish_date_lte)
    fts_tbl = table(PODCAST_FTS_TABLE, column("rowid"), column("rank"))
    norm_expr = _sql_normalize_expr("podcast_qa_chunks.content")
    is_sqlite = session.connection().dialect.name == "sqlite"

    def _with_like_words(stmt, words: list[str], prefix: str):
        for idx, word in enumerate(words):
            normalized = normalize_for_search(word) or word
            escaped = _escape_like(normalized)
            pname = f"{prefix}_{idx}"
            stmt = stmt.where(
                text(f"lower({norm_expr}) LIKE lower(:{pname}) ESCAPE '\\'").bindparams(
                    bindparam(pname, f"%{escaped}%")
                )
            )
        return stmt

    per_term_pools: list[list[tuple[dict[str, Any], ArticleRecord]]] = []
    for t_idx, term in enumerate(terms):
        fts_match, short_words = build_search_components(term)
        found = None
        if fts_match and is_sqlite:
            try:
                stmt = (
                    _with_like_words(base, short_words, f"pod_sw_{t_idx}")
                    .join(fts_tbl, fts_tbl.c.rowid == PodcastQaChunkRecord.id)
                    .where(text(f"{PODCAST_FTS_TABLE} MATCH :pod_fts_m").bindparams(bindparam("pod_fts_m", fts_match)))
                    .order_by(fts_tbl.c.rank, ArticleRecord.fetched_date.desc(), PodcastQaChunkRecord.chunk_index)
                    .limit(limit)
                )
                found = list(session.exec(stmt).all())
            except Exception:  # noqa: BLE001
                found = None
        if found is None:
            words = [w for w in (normalize_for_search(term) or term).split() if w]
            stmt = (
                _with_like_words(base, words, f"pod_lw_{t_idx}")
                .order_by(ArticleRecord.fetched_date.desc(), PodcastQaChunkRecord.chunk_index)
                .limit(limit)
            )
            found = list(session.exec(stmt).all())

        per_term_pools.append([
            (
                {
                    "chunk_key": f"idx:{row[0].id}",
                    "episode_id": row[0].episode_id,
                    "kind": row[1],
                    "artifact_id": row[0].artifact_id,
                    "content_hash": row[2],
                    "range_start": row[0].range_start,
                    "range_end": row[0].range_end,
                    "text": row[0].content,
                },
                row[3],
            )
            for row in found
        ])
    return per_term_pools


def _mcp_search_cold_podcast_publications_readonly(
    session: Session,
    *,
    allowed_sources: list[str],
    terms: list[str],
    publish_date_gte: Optional[str],
    publish_date_lte: Optional[str],
    limit: int,
) -> list[list[tuple[dict[str, Any], ArticleRecord]]]:
    """对尚未建分块索引或索引哈希已过期的已发布逐字稿执行有界内存纯只读扫描（零写锁、零落表、兼容 ``PRAGMA query_only=ON``）。"""
    from config import PodcastConfig
    from services.podcast_text_reader import PodcastTextReaderError, _plain_text

    cold_q = (
        select(PodcastTextPublicationRecord, PodcastTextArtifactRecord, ArticleRecord)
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
        .outerjoin(
            PodcastQaIndexRecord,
            PodcastQaIndexRecord.artifact_id == PodcastTextPublicationRecord.artifact_id,
        )
        .where(
            PodcastTextPublicationRecord.status == "published",
            PodcastTextPublicationRecord.published_at.is_not(None),
            PodcastTextPublicationRecord.kind.in_(podcast_qa.KINDS),
            ArticleRecord.content_type == "podcast_episode",
            _source_ids_filter_clause(allowed_sources, "podcast_cold_sources_json"),
            or_(
                PodcastQaIndexRecord.artifact_id.is_(None),
                PodcastQaIndexRecord.content_hash != PodcastTextArtifactRecord.content_hash,
                PodcastQaIndexRecord.projection_version != podcast_qa.PROJECTION_VERSION,
            ),
        )
    )
    if publish_date_gte:
        cold_q = cold_q.where(_date_lower_condition(ArticleRecord.publish_date, publish_date_gte))
    if publish_date_lte:
        cold_q = cold_q.where(_date_upper_condition(ArticleRecord.publish_date, publish_date_lte))

    cold_pools: list[list[tuple[dict[str, Any], ArticleRecord]]] = [[] for _ in terms]
    active_terms: list[tuple[int, list[str]]] = []
    for t_idx, term in enumerate(terms):
        words = [w.casefold() for w in (normalize_for_search(term) or term).split() if w]
        if words:
            active_terms.append((t_idx, words))
    if not active_terms:
        return cold_pools

    pod_cfg = PodcastConfig()
    batch_offset = 0
    ordered_cold_q = cold_q.order_by(
        ArticleRecord.fetched_date.desc(),
        ArticleRecord.id.desc(),
        PodcastTextPublicationRecord.identity.desc(),
    )

    while True:
        cold_rows = list(
            session.exec(
                ordered_cold_q.offset(batch_offset).limit(_COLD_PODCAST_PUBLICATION_CAP)
            ).all()
        )
        if not cold_rows:
            break
        for pub, artifact, article in cold_rows:
            inline_text = artifact.inline_text or ""
            if hashlib.sha256(inline_text.encode("utf-8")).hexdigest() != artifact.content_hash:
                continue
            try:
                body = _plain_text(artifact, pod_cfg, for_reading=True)
            except (PodcastTextReaderError, ValueError, TypeError, UnicodeError, RecursionError):
                continue
            if not body or not body.strip():
                continue
            for c_idx, (c_start, c_end, c_val) in enumerate(podcast_qa._split(body)):
                norm_cf = (normalize_for_search(c_val) or c_val).casefold()
                ev_dict: Optional[dict[str, Any]] = None
                for t_idx, words in active_terms:
                    if len(cold_pools[t_idx]) >= limit:
                        continue
                    if all(w in norm_cf for w in words):
                        if ev_dict is None:
                            ev_dict = {
                                "chunk_key": f"cold:{pub.artifact_id}:{c_idx}",
                                "episode_id": pub.episode_id,
                                "kind": pub.kind,
                                "artifact_id": pub.artifact_id,
                                "content_hash": artifact.content_hash,
                                "range_start": c_start,
                                "range_end": c_end,
                                "text": c_val,
                            }
                        cold_pools[t_idx].append((ev_dict, article))
            if all(len(cold_pools[t_idx]) >= limit for t_idx, _ in active_terms):
                break
        if (
            all(len(cold_pools[t_idx]) >= limit for t_idx, _ in active_terms)
            or len(cold_rows) < _COLD_PODCAST_PUBLICATION_CAP
        ):
            break
        for pub_row, art_row, _ep_row in cold_rows:
            if pub_row in session:
                session.expunge(pub_row)
            if art_row in session:
                session.expunge(art_row)
        batch_offset += _COLD_PODCAST_PUBLICATION_CAP

    return cold_pools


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
    """检索订阅域内已发布的播客原稿片段（单集最多 3 段 × 800 字 + AI 速读；100% 纯只读、零写锁、零音频下载、零付费转写）。"""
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

        chunk_limit = max(64, safe_top_k * 16)
        hot_pools = _mcp_search_indexed_podcast_chunks(
            session,
            allowed_sources=allowed_sources,
            terms=terms,
            publish_date_gte=publish_date_gte,
            publish_date_lte=publish_date_lte,
            limit=chunk_limit,
        )
        cold_pools = _mcp_search_cold_podcast_publications_readonly(
            session,
            allowed_sources=allowed_sources,
            terms=terms,
            publish_date_gte=publish_date_gte,
            publish_date_lte=publish_date_lte,
            limit=chunk_limit,
        )

        # 合并每个词组的热索引池与冷内存池，再跨 1..16 个词组做轮询去重合并，防止高频首词挤占窄词。
        combined_pools: list[list[tuple[dict[str, Any], ArticleRecord]]] = []
        max_pools = max(len(hot_pools), len(cold_pools))
        for idx in range(max_pools):
            h_list = hot_pools[idx] if idx < len(hot_pools) else []
            c_list = cold_pools[idx] if idx < len(cold_pools) else []
            combined_pools.append([*h_list, *c_list])

        merged_hits: list[tuple[dict[str, Any], ArticleRecord]] = []
        seen_keys: set[str] = set()
        for group in zip_longest(*combined_pools):
            for entry in group:
                if entry is None:
                    continue
                ev_dict, art_rec = entry
                ckey = str(ev_dict["chunk_key"])
                if ckey in seen_keys:
                    continue
                seen_keys.add(ckey)
                merged_hits.append((ev_dict, art_rec))

        if not merged_hits:
            return []

        grouped_ev: dict[str, list[dict[str, Any]]] = {}
        episode_records: dict[str, ArticleRecord] = {}
        for ev_dict, art_rec in merged_hits:
            ep_id = str(ev_dict["episode_id"])
            grouped_ev.setdefault(ep_id, []).append(ev_dict)
            episode_records[ep_id] = art_rec

        selected_episodes: list[tuple[ArticleRecord, str, list[dict[str, Any]]]] = []
        for ep_id, ev_list in grouped_ev.items():
            basis_label, snippets = _extract_podcast_snippets(ev_list, terms)
            if not snippets:
                continue
            selected_episodes.append((episode_records[ep_id], basis_label, snippets))
            if len(selected_episodes) >= safe_top_k:
                break

        if not selected_episodes:
            return []

        ordered_records = [ep_rec for ep_rec, _, _ in selected_episodes]
        analyses, tags_by_id, source_kinds, source_names = _batch_load_intelligence(session, ordered_records)

    output: list[dict[str, Any]] = []
    for ep_rec, basis_label, snippets in selected_episodes:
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


def _mcp_content_shape_condition(shape: str, session: Session):
    """绑定变量安全的 ``content_shape_condition``：源集合经单参数 ``json_each`` 展开，
    在大规模配置源节点或低 SQLite 绑定变量上限连接上亦不触发 ``too many SQL variables``。"""
    from api.routers.articles import _source_ids_by_shape
    from api.sources import (
        CONTENT_TYPES_BY_SHAPE,
        PODCAST_CONTENT_TYPES,
        SOCIAL_CONTENT_TYPES,
        normalize_shape,
    )
    from sqlalchemy import false

    shape_value = normalize_shape(shape)
    if not shape_value:
        return false()
    ids_by_shape = _source_ids_by_shape(session)
    exact_source_ids = sorted(ids_by_shape[shape_value])
    known_source_ids = sorted(set().union(*ids_by_shape.values()))
    unknown_source = (
        _json_notin_clause(ArticleRecord.source_id, known_source_ids, "fav_shape_known_sources_json")
        if known_source_ids
        else literal(True)
    )
    conditions = []
    if exact_source_ids:
        conditions.append(_json_in_clause(ArticleRecord.source_id, exact_source_ids, "fav_shape_exact_sources_json"))
    if shape_value == "article":
        non_article_types = sorted(SOCIAL_CONTENT_TYPES | PODCAST_CONTENT_TYPES)
        conditions.append(and_(unknown_source, ArticleRecord.content_type.notin_(non_article_types)))
    else:
        fallback_types = sorted(CONTENT_TYPES_BY_SHAPE[shape_value])
        conditions.append(and_(unknown_source, ArticleRecord.content_type.in_(fallback_types)))
    return or_(*conditions)


def _validate_favorites_params(
    *,
    shape: Optional[str],
    source_id: Optional[str],
    search: Optional[str],
    queries: Optional[list[str]] = None,
    limit: int,
    skip: int,
) -> Optional[str]:
    if _has_nul(shape, source_id, search, queries):
        return "参数中不得包含空字符 (NUL)"
    if search is not None and not isinstance(search, str):
        return "search 必须为字符串"
    if queries is not None:
        if not isinstance(queries, (list, tuple)) or any(not isinstance(x, str) for x in queries):
            return "queries 必须为字符串列表"
    if not _is_strict_int(limit) or not 1 <= int(limit) <= 100:
        return "limit 须在 1 到 100 之间"
    if not _is_strict_int(skip) or int(skip) < 0 or int(skip) > _MAX_SQLITE_INT:
        return f"skip 须在 0 到 {_MAX_SQLITE_INT} 之间"
    if shape is not None and str(shape).strip():
        if not source_catalog.normalize_shape(shape):
            return f"shape 取值无效: {shape}（可选值: article, social, podcast）"
    query_list = list(queries) if queries is not None else None
    if _collect_search_terms(search, query_list):
        err = _validate_search_params(
            query=search or "",
            queries=query_list,
            source_id=source_id,
            content_type=None,
            kind=None,
            tag_code=None,
        )
        if err:
            return err
    return None


def _favorites_terms_match_clause(group_terms: list[str], alias_name: str = "fav_aa"):
    """使用单 JSON 数组参数 ``json_each`` + 确定性 ``dorami_fav_searchable_cf`` 在收藏夹上做多词组并集匹配。

    - 绑定变量恒为 1 个（即使传入 16 组 × 16 词亦严格兼容 ``SQLITE_LIMIT_VARIABLE_NUMBER = 32``）；
    - ``instr`` 子串匹配基于完整 Python Unicode 归一化与 ``casefold``，天然免疫 ``%`` / ``_`` 通配符转义歧义；
    - 完整覆盖标题、指纹校验通过的 ``title_zh`` / ``social_zh``、可交付正文（#41 受限论文仅检索公开摘要，零全文布尔探测）、
      已落库 AI 摘要及启用中的规范标签/别名。
    """
    group_words: list[list[str]] = []
    for term in group_terms:
        words = [
            w
            for w in ((normalize_for_search(raw) or raw).strip().casefold() for raw in term.split())
            if w
        ]
        deduped = list(dict.fromkeys(words))
        if deduped:
            group_words.append(deduped)

    searchable_expr = f"""dorami_fav_searchable_cf(
        articles.content_type,
        articles.source_id,
        articles.source_url,
        articles.title,
        articles.content,
        articles.extensions_json,
        {alias_name}.status,
        {alias_name}.analyzed_at,
        {alias_name}.summary,
        articles.id
    )"""

    return text(
        f"""EXISTS (
            WITH fav_doc(doc_cf) AS MATERIALIZED (
                SELECT {searchable_expr}
            )
            SELECT 1 FROM fav_doc, json_each(:fav_groups_json) AS grp
            WHERE NOT EXISTS (
                SELECT 1 FROM json_each(grp.value) AS sw
                WHERE instr(fav_doc.doc_cf, sw.value) = 0
                  AND NOT EXISTS (
                      SELECT 1 FROM article_tag_assignments AS ata
                      JOIN cms_tags AS ct ON ct.id = ata.tag_id
                      WHERE ata.article_id = articles.id
                        AND ct.status = 'active'
                        AND (
                            instr(dorami_norm_cf(ct.code), sw.value) > 0
                            OR instr(dorami_norm_cf(ct.name_zh), sw.value) > 0
                            OR instr(dorami_norm_cf(ct.name_en), sw.value) > 0
                            OR EXISTS (
                                SELECT 1 FROM cms_tag_aliases AS cta
                                WHERE cta.tag_id = ct.id
                                  AND instr(dorami_norm_cf(cta.alias), sw.value) > 0
                            )
                        )
                  )
            )
        )"""
    ).bindparams(bindparam("fav_groups_json", json.dumps(group_words, ensure_ascii=False)))


def _list_favorites_impl(
    db_sink: DatabaseStorage,
    username: str,
    *,
    shape: Optional[str] = None,
    source_id: Optional[str] = None,
    search: Optional[str] = None,
    queries: Optional[list[str]] = None,
    limit: int = 20,
    skip: int = 0,
) -> dict[str, Any]:
    err = _validate_favorites_params(
        shape=shape,
        source_id=source_id,
        search=search,
        queries=queries,
        limit=limit,
        skip=skip,
    )
    if err:
        return {"error": err}

    safe_limit = int(limit)
    safe_skip = int(skip)
    norm_shape = source_catalog.normalize_shape(shape) if (shape is not None and str(shape).strip()) else ""
    clean_sid = source_id.strip() if (source_id is not None and source_id.strip()) else None
    terms = _collect_search_terms(search, list(queries) if queries is not None else None)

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
                "total_unfiltered": 0,
                "count": 0,
                "skip": safe_skip,
                "limit": safe_limit,
                "next_skip": None,
                "items": [],
            }

        if terms:
            _ensure_sqlite_utc_fn(session)

        scope_filters = [
            ReaderFavoriteRecord.owner_username == username,
            _source_ids_filter_clause(allowed_fav_sids, "fav_allowed_sources_json"),
        ]

        def _exec_fav_query(active_terms: list[str]):
            fav_aa = aliased(ArticleAnalysisRecord, name="fav_aa")
            filters = list(scope_filters)
            if clean_sid:
                filters.append(ArticleRecord.source_id == clean_sid)
            if norm_shape:
                filters.append(_mcp_content_shape_condition(norm_shape, session))
            if active_terms:
                filters.append(_favorites_terms_match_clause(active_terms, "fav_aa"))
                matched_id_rows = list(
                    session.exec(
                        select(ArticleRecord.id, ReaderFavoriteRecord.created_at)
                        .select_from(ReaderFavoriteRecord)
                        .join(ArticleRecord, ReaderFavoriteRecord.article_id == ArticleRecord.id)
                        .outerjoin(fav_aa, fav_aa.article_id == ArticleRecord.id)
                        .where(*filters)
                        .order_by(ReaderFavoriteRecord.created_at.desc(), ArticleRecord.id.desc())
                    ).all()
                )
                total_val = len(matched_id_rows)
                if total_val == 0 or safe_skip >= total_val:
                    return total_val, []
                page_slice = matched_id_rows[safe_skip : safe_skip + safe_limit]
                records_by_id = {
                    rec.id: rec
                    for rec in session.exec(
                        select(ArticleRecord).where(
                            _article_ids_filter_clause([aid for aid, _ in page_slice], "fav_page_ids_json")
                        )
                    ).all()
                }
                page_rows = [
                    (records_by_id[aid], fav_at)
                    for aid, fav_at in page_slice
                    if aid in records_by_id
                ]
                return total_val, page_rows

            q_cnt = (
                select(func.count())
                .select_from(ReaderFavoriteRecord)
                .join(ArticleRecord, ReaderFavoriteRecord.article_id == ArticleRecord.id)
                .where(*filters)
            )
            total_val = int(session.exec(q_cnt).one() or 0)
            if total_val == 0 or safe_skip >= total_val:
                return total_val, []
            q_rows = (
                select(ArticleRecord, ReaderFavoriteRecord.created_at)
                .select_from(ReaderFavoriteRecord)
                .join(ArticleRecord, ReaderFavoriteRecord.article_id == ArticleRecord.id)
                .where(*filters)
                .order_by(ReaderFavoriteRecord.created_at.desc(), ArticleRecord.id.desc())
                .offset(safe_skip)
                .limit(safe_limit)
            )
            return total_val, list(session.exec(q_rows).all())

        # 单次 SQL 已由 MATERIALIZED CTE 保证每篇至多调用一次 UDF；仅在单串多词可能触发 AND → OR 二次查询时启用请求级缓存避免保留大文本。
        may_fallback_or = len(terms) == 1 and len(terms[0].split()) > 1
        cache_token = _FAV_SEARCHABLE_CACHE.set({}) if may_fallback_or else None
        try:
            total, rows = _exec_fav_query(terms)
            if total == 0 and len(terms) == 1 and len(terms[0].split()) > 1:
                sub_words = [w for w in dict.fromkeys(terms[0].split()) if w]
                if len(sub_words) > 1:
                    total, rows = _exec_fav_query(sub_words)
        finally:
            if cache_token is not None:
                _FAV_SEARCHABLE_CACHE.reset(cache_token)

        if not clean_sid and not norm_shape and not terms:
            total_unfiltered = total
        else:
            total_unfiltered = int(
                session.exec(
                    select(func.count())
                    .select_from(ReaderFavoriteRecord)
                    .join(ArticleRecord, ReaderFavoriteRecord.article_id == ArticleRecord.id)
                    .where(*scope_filters)
                ).one()
                or 0
            )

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
            include_snippet=bool(terms),
            search_terms=terms or None,
        )
        summary_item["favorited_at"] = fav_at
        items.append(summary_item)

    return {
        "status": "success",
        "total": total,
        "total_unfiltered": total_unfiltered,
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
        """返回 (ok, source_ids, token, identity)。内容类工具必须携带有效令牌（含绑定账号启用校验与无归属旧 dsub_ 公开域收窄），否则 ok=False。"""
        if not token or _has_nul(token):
            return False, None, token, None
        if _db_subscription_token_owner_rejected(db_sink, token):
            return False, None, token, None
        ok, source_ids = _resolve_scope(subscription_resolver, token, require_token=True)
        if ok and source_ids is not None:
            source_ids = _narrow_ownerless_dsub_scope(db_sink, token, source_ids)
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
        min_score: Optional[_McpFloat] = None,
        sort_by: str = "recent",
        publish_date_start: Optional[str] = None,
        publish_date_end: Optional[str] = None,
        has_content: Optional[_McpBool] = None,
        limit: _McpInt = 20,
        skip: _McpInt = 0,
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
                min_score=min_score, limit=limit, skip=skip, has_content=has_content,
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
        top_k: _McpInt = 10,
        content_type: Optional[str] = None,
        kind: Optional[str] = None,
        tag_code: Optional[str] = None,
        min_score: Optional[_McpFloat] = None,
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
                min_score=min_score, top_k=top_k,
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
        top_k: _McpInt = 8,
        max_chars: _McpInt = 4000,
        content_type: Optional[str] = None,
        kind: Optional[str] = None,
        tag_code: Optional[str] = None,
        min_score: Optional[_McpFloat] = None,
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
                min_score=min_score, top_k=top_k,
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
        window_hours: _McpInt = event_board.READER_WINDOW_HOURS,
        limit: _McpInt = event_board.BOARD_LIMIT,
        include_members: _McpBool = True,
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
        event_id: _McpInt,
        window_hours: _McpInt = event_board.READER_WINDOW_HOURS,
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
        """读取当前令牌所属用户的阅读偏好画像：真实订阅来源清单、已设置的规范兴趣标签（Taxonomy）、
        自定义语义兴趣条件，以及今日个人早报的启用与就绪状态。
        - 调用边界：仅在问题涉及个人偏好（如「有哪些我关心的 AI 内容」「我的订阅/兴趣/早报状态」）时调用；
          明确查询全站热点事件、官方精选日报/周榜或按已知关键词检索文章/播客时无需前置调用。
        - 鉴权：需携带 dfeed_ 个人聚合令牌。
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
        - report_date: 可选 YYYY-MM-DD；个人早报每日早晨定时自动编排，当日尚未生成时返回 status="not_started" 与 latest_available_date
          （绝不触发后台生成或模型调用，也切勿据历史期次的内部时间戳推测今日出刊时刻）。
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
        include_custom: _McpBool = True,
        days: _McpInt = 7,
        min_score: Optional[_McpFloat] = None,
        sort_by: str = "recent",
        limit: _McpInt = 20,
        subscription_token: Optional[str] = None,
    ) -> dict:
        """跨全站公开可见源（不局限于用户已订阅来源）检索近期命中用户兴趣的高相关度内容，附命中标签/自定义兴趣依据。
        - tag_codes: 不传时默认查询当前用户已保存的规范兴趣标签（并按 include_custom 并入启用中的自定义兴趣）；
          显式传入列表时按指定规范标签代码/中英文名/别名（如 ["topic.ai-agents", "具身智能"]）或启用中的自定义兴趣名称筛选
          （不要把零散自由检索词拆入 tag_codes；若自定义兴趣刚创建尚在后台语义评估，请按返回的 pending_custom_interests 提示改用 search_articles(queries=[...]) 兜底）。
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
                include_custom=include_custom,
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
        top_k: _McpInt = 5,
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
        queries: Optional[list[str]] = None,
        limit: _McpInt = 20,
        skip: _McpInt = 0,
        subscription_token: Optional[str] = None,
    ) -> dict:
        """浏览或搜索当前用户在哆啦美收藏的内容（按收藏时间倒序，含双评分、AI 摘要、中文译题、favorited_at 与未过滤总收藏数 total_unfiltered）。
        - 检索策略：按宽泛主题或跨中英文分类整理收藏时，优先不传 search/queries 先调用 list_favorites(limit=100) 拉取首批并在上下文中筛选；若返回 next_skip 非空（需覆盖全部 total_unfiltered 条收藏时），继续传 skip=next_skip 翻至末页避免漏项。
          需按词检索时推荐传 queries 中英文同义词列表（如 ["MoE", "缓存", "Prefix Cache"]，并集匹配标题、可交付正文、AI 摘要与标签，支持 <3 字短词），切勿拆成多次单关键词调用。
        - shape: 可选内容形态过滤（article, social, podcast）；source_id: 可选按特定来源过滤。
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
                queries=queries,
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
                queries=queries,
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
        clean_date = (report_date or "").strip()
        today_iso = dt.datetime.now(SHANGHAI).date().isoformat()
        is_historical = bool(clean_date and clean_date != today_iso)
        if is_historical:
            return (
                f"请使用 dorami-archive MCP 工具为我生成历史日期 {clean_date} 的 AI 资讯简报（直接调用工具，无需索要令牌；严格限定在 {clean_date} 当天及该期收录范围，禁止混入今日或晚于 {clean_date} 的新闻）：\n"
                f"1. 调用 `get_personal_brief(report_date='{clean_date}')` 获取当日个人定制早报；若当日未编排个人早报，改用明确限定起止日期的 "
                f"`browse_articles(publish_date_start='{clean_date}', publish_date_end='{clean_date}', sort_by='score', limit=20)`（不要调用无上界的近期滚动兴趣或今日热点工具）；\n"
                f"2. 调用 `get_curated_digest(flow='daily_brief', edition_key='{clean_date}')` 对照当日公共精选日报；\n"
                f"3. 去重归并后按「核心看点 / 学术与开源 / 深度阅读与播客」输出 {clean_date} 结构化简报，保留来源名、评分与原文链接。"
            )
        date_arg = f"report_date='{clean_date}'" if clean_date else ""
        key_arg = f", edition_key='{clean_date}'" if clean_date else ""
        target_label = clean_date or "今日"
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
