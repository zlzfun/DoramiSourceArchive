"""文章档案 Router（知识台账 CRUD + 单条读取/手工录入/批量删除）。

阶段1 从 app.py 迁出的 /api/articles* 端点（路径不变）：
- GET  /api/articles                —— 列表/查询（含订阅作用域 off|only|prioritize）
- GET  /api/articles/{id}           —— 单条详情
- POST /api/articles                —— 手工录入
- PUT  /api/articles/{id}           —— 更新
- DELETE /api/articles/{id}         —— 删除（必要时回退日报游标）
- POST /api/articles/batch-delete   —— 批量删除

说明：article import（归档同步）与 /api/feed/articles[.md]（依赖采集投递作用域
helper）暂留 app.py。数据访问经 deps.get_session()/deps.get_db_sink()；
current_username 经 _app() 延迟动态调用。
"""

import importlib
import json
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy import and_, case, exists, false, func, or_, text
from sqlmodel import Session, select
from starlette.concurrency import run_in_threadpool

from api import deps
from api.articles_view import (
    INGEST_CHANNEL_FETCH,
    apply_article_query_filters,
    article_recency_order,
    article_to_markdown,
    ingest_channel_label,
    serialize_article_list_item,
    serialize_feed_article,
)
from api.collection_planning import resolve_delivery_source_ids
from api.feed_service import resolve_subscribed_source_ids
from api.schemas import BatchOpParams
from api.sources import (
    CONTENT_TYPES_BY_SHAPE,
    DAILY_BRIEF_SOURCE_ID,
    PODCAST_CONTENT_TYPES,
    SOCIAL_CONTENT_TYPES,
    VALID_CONTENT_SHAPES,
    row_shape,
    normalize_shape,
    registry_source_ids_for_shape,
)
from api.textutils import _json_loads
from models.db import (
    ArticleAnalysisRecord,
    ArticleRecord,
    ArticleTagAssignmentRecord,
    CmsTagRecord,
    PodcastArtifactRecord,
    PodcastProcessingRecord,
    PodcastTextArtifactRecord,
    PodcastTextPublicationRecord,
    SourceConfigRecord,
)
from services import article_analysis as article_analysis_service
from services import content_classification
from services.source_naming import friendly_source_names
from services.article_display_tags import (
    article_ids_for_canonical_projection, article_ids_for_flexible_label, load_display_tags,
)
from services import reader_interests as reader_interests_service
from services import reader_state as reader_state_service
from services import source_catalog as source_catalog_service
from services import source_visibility as source_visibility_service
from services import podcast_premium as podcast_premium_service
from services import user_sources as user_sources_service
from services import sync_consumer_policy

router = APIRouter(tags=["articles"])


def podcast_guide_condition(availability: str):
    """Use the same published artifacts as reader projections, before pagination."""
    readable = ArticleRecord.id.in_(
        select(PodcastTextPublicationRecord.episode_id)
        .join(PodcastTextArtifactRecord, PodcastTextArtifactRecord.id == PodcastTextPublicationRecord.artifact_id)
        .where(
            PodcastTextPublicationRecord.kind == "digest_blog_zh",
            PodcastTextPublicationRecord.status == "published",
            PodcastTextPublicationRecord.published_at.is_not(None),
            PodcastTextArtifactRecord.episode_id == PodcastTextPublicationRecord.episode_id,
            PodcastTextArtifactRecord.kind == PodcastTextPublicationRecord.kind,
            PodcastTextArtifactRecord.authority_id == PodcastTextPublicationRecord.authority_id,
        )
    )
    listenable = ArticleRecord.id.in_(select(PodcastArtifactRecord.episode_id).where(
        PodcastArtifactRecord.kind == "digest_audio_zh",
        PodcastArtifactRecord.status == "published",
    ))
    condition = {"readable": readable, "listenable": listenable}.get(availability)
    if condition is None:
        condition = or_(readable, listenable)
    return and_(ArticleRecord.content_type == "podcast_episode", condition)


def _app():
    """延迟取 api.app（避免导入环；动态调用其留守的 current_username）。"""
    return importlib.import_module("api.app")


def _require_local_article_governance(
    session: Session,
    source_id: str,
    *,
    analysis_authority_id: str = "",
) -> None:
    if (analysis_authority_id or "").strip() or not sync_consumer_policy.local_source_operation_allowed(
        session,
        source_id,
        operation="governance",
    ):
        raise HTTPException(
            status_code=409,
            detail="这篇文章的当前版本由同步写入，本机不能修改或删除",
        )


def _analysis_assets(
    session: Session, article_ids: list[str]
) -> tuple[dict[str, ArticleAnalysisRecord], dict[str, list[dict]]]:
    """Batch-load analysis and tags for a page; never serialize with N+1 reads."""

    if not article_ids:
        return {}, {}
    analyses = {
        row.article_id: row
        for row in session.exec(
            select(ArticleAnalysisRecord).where(
                ArticleAnalysisRecord.article_id.in_(article_ids)
            )
        ).all()
    }
    tags: dict[str, list[dict]] = {article_id: [] for article_id in article_ids}
    rows = session.exec(
        select(ArticleTagAssignmentRecord, CmsTagRecord)
        .join(CmsTagRecord, CmsTagRecord.id == ArticleTagAssignmentRecord.tag_id)
        .where(ArticleTagAssignmentRecord.article_id.in_(article_ids))
        .order_by(
            ArticleTagAssignmentRecord.article_id,
            ArticleTagAssignmentRecord.is_primary.desc(),
            ArticleTagAssignmentRecord.relevance.desc(),
            CmsTagRecord.code,
        )
    ).all()
    for assignment, tag in rows:
        tags.setdefault(assignment.article_id, []).append(
            {
                "id": tag.id,
                "code": tag.code,
                "kind": tag.kind,
                "name_zh": tag.name_zh,
                "name_en": tag.name_en,
                "is_primary": assignment.is_primary,
                "relevance": assignment.relevance,
                "assignment_source": assignment.assignment_source,
            }
        )
    return analyses, tags


def _podcast_processing_assets(
    session: Session, article_ids: list[str]
) -> dict[str, PodcastProcessingRecord]:
    if not article_ids:
        return {}
    rows = session.exec(
        select(PodcastProcessingRecord)
        .where(
            PodcastProcessingRecord.episode_id.in_(article_ids),
            PodcastProcessingRecord.requested_target == "full_analysis",
        )
        .order_by(
            PodcastProcessingRecord.created_at.desc(),
            PodcastProcessingRecord.id.desc(),
        )
    ).all()
    result: dict[str, PodcastProcessingRecord] = {}
    for row in rows:
        result.setdefault(row.episode_id, row)
    return result


def _podcast_text_publication_assets(
    session: Session, article_ids: list[str]
) -> dict[str, set[str]]:
    """Batch-load Reader-visible text publication kinds for a page."""

    if not article_ids:
        return {}
    publication_kinds = (
        "publisher_transcript",
        "normalized_transcript",
        "transcript_zh",
        "digest_blog_zh",
        "narration_script_zh",
    )
    rows = session.exec(
        select(
            PodcastTextPublicationRecord.episode_id,
            PodcastTextPublicationRecord.kind,
        )
        .join(
            PodcastTextArtifactRecord,
            PodcastTextArtifactRecord.id
            == PodcastTextPublicationRecord.artifact_id,
        )
        .where(
            PodcastTextPublicationRecord.episode_id.in_(article_ids),
            PodcastTextPublicationRecord.kind.in_(publication_kinds),
            PodcastTextPublicationRecord.status == "published",
            PodcastTextPublicationRecord.published_at.is_not(None),
            PodcastTextArtifactRecord.episode_id
            == PodcastTextPublicationRecord.episode_id,
            PodcastTextArtifactRecord.kind == PodcastTextPublicationRecord.kind,
            PodcastTextArtifactRecord.authority_id
            == PodcastTextPublicationRecord.authority_id,
        )
    ).all()
    result: dict[str, set[str]] = {}
    for episode_id, kind in rows:
        result.setdefault(episode_id, set()).add(kind)
    return result


def _podcast_digest_audio_assets(
    session: Session, article_ids: list[str]
) -> dict[str, PodcastArtifactRecord]:
    """Batch-load Reader-visible published digest audio artifacts for a page."""

    if not article_ids:
        return {}
    rows = session.exec(
        select(PodcastArtifactRecord)
        .where(
            PodcastArtifactRecord.episode_id.in_(article_ids),
            PodcastArtifactRecord.kind == "digest_audio_zh",
            PodcastArtifactRecord.status == "published",
        )
        .order_by(
            PodcastArtifactRecord.published_at.desc(),
            PodcastArtifactRecord.created_at.desc(),
        )
    ).all()
    result: dict[str, PodcastArtifactRecord] = {}
    for row in rows:
        result.setdefault(row.episode_id, row)
    return result


def _source_ids_by_shape(session: Optional[Session] = None) -> dict[str, set[str]]:
    """合并内置注册源与 SourceConfig 源的源级形态。"""
    result = {
        shape: set(registry_source_ids_for_shape(shape))
        for shape in VALID_CONTENT_SHAPES
    }
    if session is not None:
        registered_ids = set().union(*result.values())
        records = session.exec(select(SourceConfigRecord)).all()
        for record in records:
            if record.source_id in registered_ids:
                continue  # registry 是源级形态的第一事实源
            if (record.origin or "") in {"system", "legacy", "ingest"} or record.retired_at:
                # 源表全集(issue #262 R1c)之前这些 id 没有行:按条目 content_type 逐篇判形态,
                # 不给源级标记(与榜单同口径,实现检视 R1 #1)。
                continue
            result[row_shape(record)].add(
                record.source_id
            )
    return result


def content_shape_condition(shape: str, session: Optional[Session] = None):
    """按内容形态构造 SQL 条件，严格遵循「源级标记优先」。

    content_type 只对注册表/SourceConfig 之外的历史归档源兜底，
    因此 article 不再是简单的 NOT bulletin，不会把 social 误收进来。
    """
    shape_value = normalize_shape(shape)
    if not shape_value:
        return false()

    ids_by_shape = _source_ids_by_shape(session)
    exact_source_ids = sorted(ids_by_shape[shape_value])
    known_source_ids = sorted(set().union(*ids_by_shape.values()))
    unknown_source = ArticleRecord.source_id.notin_(known_source_ids)

    conditions = []
    if exact_source_ids:
        conditions.append(ArticleRecord.source_id.in_(exact_source_ids))
    if shape_value == "article":
        non_article_types = sorted(SOCIAL_CONTENT_TYPES | PODCAST_CONTENT_TYPES)
        conditions.append(and_(unknown_source, ArticleRecord.content_type.notin_(non_article_types)))
    else:
        fallback_types = sorted(CONTENT_TYPES_BY_SHAPE[shape_value])
        conditions.append(and_(unknown_source, ArticleRecord.content_type.in_(fallback_types)))
    return or_(*conditions)


def social_shape_condition(session: Optional[Session] = None):
    """social 形文章的 SQL 条件。"""
    return content_shape_condition("social", session)


@router.get("/api/articles")
def get_articles(
        request: Request,
        content_type: Optional[str] = None,
        content_types: Optional[str] = None,  # CSV:多类型筛选(类型归组分面用),与 feed 契约对齐
        source_id: Optional[str] = None,
        exclude_source_ids: Optional[str] = None,  # CSV：从结果中排除的来源
        exclude_system_sources: bool = False,  # 排除全部系统源的条目(知识台账用:公共日报与其它生成流程的产出)
        ingest_channel: Optional[str] = None,  # 来路:push | manual | import | fetch(抓取器入库,无来路)
        job_id: Optional[int] = None,
        job_run_id: Optional[int] = None,
        fetch_run_id: Optional[int] = None,
        run_scope: Optional[str] = None,
        has_content: Optional[bool] = None,
        search: Optional[str] = None,
        publish_date_start: Optional[str] = None,
        publish_date_end: Optional[str] = None,
        fetched_date_start: Optional[str] = None,
        fetched_date_end: Optional[str] = None,
        subscribed_scope: str = "off",  # off | only | prioritize：相对当前用户订阅的源
        # ── 三谓词过滤面板(issue #27 兴趣即透镜):订阅 / 兴趣 / 收藏 两两正交,AND 联合 ──
        # 兴趣 = 命中读者关注标签(主标签或相关度过门槛);收藏 = 读者收藏过;三者全关 = 全站可见源。
        interest_scope: str = "off",  # off | only
        interest_tag_id: Optional[int] = None,  # 兴趣轴下钻:只看命中这一个关注标签的(五稿,须与 interest_scope=only 同用)
        custom_interest_id: Optional[int] = None,
        interest_kinds: Optional[str] = None,
        pagination_token: Optional[str] = None,
        response: Response = None,
        favorite_scope: str = "off",  # off | only
        with_interest: bool = False,  # 给返回条目附 interest_hits(列表命中胶囊)
        shape: Optional[str] = None,  # article | social | podcast：阅读器容器（旧值 bulletin 视同 article）
        kind: Optional[str] = None,  # CSV：内容类型（issue #178），如 paper,tutorial
        podcast_guide: Optional[Literal["any", "readable", "listenable"]] = None,
        kind_facets: bool = False,  # 附带当前范围（不含 kind 自身）的各内容类型计数，供筛选条取选项
        unread_only: bool = False,  # 只看未读（按当前用户订阅源的水位+逐篇已读判定）
        with_unread: bool = False,  # 给返回条目附 unread 标记（页级，reader 列表用）
        skip: int = 0,
        limit: int = 100,
        include_total: bool = False,
        include_content: bool = True,
        include_extensions: bool = False,  # 不带正文时仍需 extensions_json 的轻取数场景(如日报列表 meta)
        min_score: Optional[float] = None,
        content_genre: Optional[str] = None,
        tag_ids: Optional[str] = None,
        display_tag_id: Optional[int] = Query(default=None, gt=0),
        display_tag: Optional[str] = None,
        sort: str = "newest",
        session: Session = Depends(deps.get_session),
):
    scope = (subscribed_scope or "off").strip().lower()
    interest_only = (interest_scope or "off").strip().lower() == "only"
    projection_kinds = reader_interests_service.parse_interest_query(scope=interest_scope,
        kinds=interest_kinds, tag_id=interest_tag_id, custom_id=custom_interest_id, annotation=with_interest)
    match_cache = {}
    favorite_only = (favorite_scope or "off").strip().lower() == "only"
    safe_limit = min(max(int(limit), 1), 500)
    safe_skip = max(int(skip), 0)
    # 内容类型参数先于任何查询校验:任一非法值即 400(issue #178)
    try:
        requested_kinds = content_classification.parse_kind_filter(kind)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # 分面只随分页对象返回:请求分面即隐含 include_total(不传时默认响应仍是数组)
    include_total = include_total or kind_facets
    auth_session = _app().current_auth_session(request)
    is_admin = bool(auth_session and auth_session.get("role") == "admin")
    needs_username = (
        scope in {"only", "prioritize"} or unread_only or with_unread
        or interest_only or favorite_only or with_interest
    )
    username = str(auth_session.get("sub", "")) if auth_session and needs_username else ""
    subscribed_ids = (
        resolve_subscribed_source_ids(session, username)
        if scope in {"only", "prioritize"} or unread_only else []
    )
    filter_kwargs = {
        "content_type": content_type,
        "content_types": content_types,
        "source_id": source_id,
        "exclude_source_ids": exclude_source_ids,
        "exclude_system_sources": exclude_system_sources,
        "ingest_channel": ingest_channel,
        "job_id": job_id,
        "job_run_id": job_run_id,
        "fetch_run_id": fetch_run_id,
        "run_scope": run_scope,
        "has_content": has_content,
        "search": search,
        "publish_date_start": publish_date_start,
        "publish_date_end": publish_date_end,
        "fetched_date_start": fetched_date_start,
        "fetched_date_end": fetched_date_end,
    }
    query = apply_article_query_filters(select(ArticleRecord), session=session, **filter_kwargs)
    count_query = apply_article_query_filters(select(func.count(ArticleRecord.id)), session=session, **filter_kwargs)
    analysis_conditions = [
        ArticleAnalysisRecord.article_id == ArticleRecord.id,
        or_(
            ArticleAnalysisRecord.status == "succeeded",
            ArticleAnalysisRecord.analyzed_at.is_not(None),
        ),
        ArticleAnalysisRecord.quality_score.is_not(None),
    ]
    if min_score is not None:
        if not 1.0 <= float(min_score) <= 10.0:
            raise HTTPException(status_code=400, detail="min_score 必须在 1～10 之间")
        analysis_conditions.append(ArticleAnalysisRecord.quality_score >= float(min_score))
    if content_genre:
        analysis_conditions.append(ArticleAnalysisRecord.content_genre == content_genre)
    if min_score is not None or content_genre:
        analysis_filter = exists(select(1).where(*analysis_conditions))
        query = query.where(analysis_filter)
        count_query = count_query.where(analysis_filter)
    parsed_tag_ids: list[int] = []
    if tag_ids:
        try:
            parsed_tag_ids = sorted({int(value) for value in tag_ids.split(",") if value.strip()})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="tag_ids 必须为逗号分隔整数") from exc
        if parsed_tag_ids:
            tag_filter = exists(
                select(1).where(
                    ArticleTagAssignmentRecord.article_id == ArticleRecord.id,
                    ArticleTagAssignmentRecord.tag_id.in_(parsed_tag_ids),
                )
            )
            query = query.where(tag_filter)
            count_query = count_query.where(tag_filter)
    if display_tag_id is not None:
        # A canonical chip can come from read-time Candidate/name/alias resolution
        # without a durable assignment. This is temporary retrieval, not interests.
        projected_ids = article_ids_for_canonical_projection(session, display_tag_id)
        canonical_display_condition = or_(
            exists(select(1).where(
                ArticleTagAssignmentRecord.article_id == ArticleRecord.id,
                ArticleTagAssignmentRecord.tag_id == display_tag_id,
            )),
            ArticleRecord.id.in_(projected_ids) if projected_ids else false(),
        )
        query = query.where(canonical_display_condition)
        count_query = count_query.where(canonical_display_condition)
    if display_tag:
        flexible_article_ids = article_ids_for_flexible_label(session, display_tag)
        display_tag_condition = ArticleRecord.id.in_(flexible_article_ids or ["__none__"])
        query = query.where(display_tag_condition)
        count_query = count_query.where(display_tag_condition)
    if not is_admin:
        # 管理面隐藏的源对读者会话整体不可见：不止订阅范围，「全部XX」跨源列表与
        # 直连按 source_id 查询同样排除（admin 会话不受影响，知识台账仍见全档）。
        unavailable = source_visibility_service.reader_unavailable_source_ids(session)
        if unavailable:
            hidden_cond = or_(
                ArticleRecord.source_id.is_(None),
                ArticleRecord.source_id.notin_(sorted(unavailable)),
            )
            query = query.where(hidden_cond)
            count_query = count_query.where(hidden_cond)
        # 用户自定源(v3.40 私有):非订阅者不可达——「我未订阅的用户源」文章从
        # 跨源列表与按 source_id 直查里一并排除(轻门槛:防 source_id 泄露后翻库)。
        # 按前缀判定(结构性兜底,孤儿文章同样隔离):前缀源 ∧ 不在我的订阅并集即挡。
        viewer = str(auth_session.get("sub", "")) if auth_session else ""
        my_user_ids = sorted(
            sid for sid in resolve_subscribed_source_ids(session, viewer, include_hidden=True)
            if user_sources_service.is_user_source(sid)
        ) if viewer else []
        user_cond = or_(
            ArticleRecord.source_id.is_(None),
            ~ArticleRecord.source_id.startswith(user_sources_service.USER_SOURCE_PREFIX, autoescape=True),
            *( [ArticleRecord.source_id.in_(my_user_ids)] if my_user_ids else [] ),
        )
        query = query.where(user_cond)
        count_query = count_query.where(user_cond)
    if scope == "only":
        # 仅当前用户已订阅的源；无订阅时显式返回空集。
        query = query.where(ArticleRecord.source_id.in_(subscribed_ids or ["__none__"]))
        count_query = count_query.where(ArticleRecord.source_id.in_(subscribed_ids or ["__none__"]))
    interests = (
        reader_interests_service.load_interest_map(session, username)
        if username and (interest_only or with_interest)
        else reader_interests_service.InterestMap()
    )
    if interest_only:
        interest_cond = reader_interests_service.unified_filter(session, username, interests, projection_kinds,
            tag_id=interest_tag_id, custom_id=custom_interest_id, cache=match_cache)
        query = query.where(interest_cond)
        count_query = count_query.where(interest_cond)
    if favorite_only:
        favorite_cond = reader_interests_service.favorite_filter_condition(username)
        query = query.where(favorite_cond)
        count_query = count_query.where(favorite_cond)
    shape_value = normalize_shape(shape)
    if shape_value:
        cond = content_shape_condition(shape_value, session)
        query = query.where(cond)
        count_query = count_query.where(cond)
    if podcast_guide:
        guide_cond = podcast_guide_condition(podcast_guide)
        query = query.where(guide_cond)
        count_query = count_query.where(guide_cond)
    if unread_only:
        # 未读 = 订阅源内 fetched_date 越过水位 ∧ 未逐篇读过；无可判定源时显式空集。
        # 订阅谓词关掉(全站范围)时,订阅外的源没有水位:按逐篇读态判定(没读过即未读)。
        unread_cond = reader_state_service.unread_filter_condition(
            session, username=username, source_ids=subscribed_ids,
            include_uncursored=scope != "only",
        )
        if unread_cond is None:
            query = query.where(ArticleRecord.id.in_(["__none__"]))
            count_query = count_query.where(ArticleRecord.id.in_(["__none__"]))
        else:
            query = query.where(unread_cond)
            count_query = count_query.where(unread_cond)
    # 内容类型(issue #178):放在其余谓词之后,分面计数用「除 kind 外」的同一范围——
    # 选中「论文」后筛选条的其它选项不消失。规则与序列化共用 content_classification。
    source_kinds = content_classification.source_default_kinds()
    facets = None
    if kind_facets:
        # 一次 GROUP BY 求各类型计数(按判定序的 CASE 表达式),不逐类型各扫一遍。
        # count_query 是 SelectOfScalar,换列后 session.exec 仍只取首列,这里用 execute 拿整行。
        kind_value = content_classification.kind_expr(source_kinds)
        counts = dict(session.execute(
            count_query.with_only_columns(kind_value, func.count(ArticleRecord.id)).group_by(kind_value)
        ).all())
        facets = [
            {
                "kind": value,
                "label": content_classification.item_kind_label(value),
                "count": int(counts.get(value) or 0),
            }
            for value in content_classification.FILTERABLE_ITEM_KINDS
        ]
    if requested_kinds:
        kind_cond = content_classification.kind_condition(requested_kinds, source_kinds)
        query = query.where(kind_cond)
        count_query = count_query.where(kind_cond)
    sort_value = (sort or "newest").strip().lower()
    if sort_value not in {"newest", "score", "quality"}:
        raise HTTPException(status_code=400, detail="sort 仅支持 newest/score/quality")
    score_order = (
        select(ArticleAnalysisRecord.quality_score)
        .where(ArticleAnalysisRecord.article_id == ArticleRecord.id)
        .scalar_subquery()
        .desc()
    )
    if scope == "prioritize" and subscribed_ids:
        subscribed_first = case((ArticleRecord.source_id.in_(subscribed_ids), 0), else_=1)
        prefix = (subscribed_first, score_order) if sort_value in {"score", "quality"} else (subscribed_first,)
        query = query.order_by(*article_recency_order(*prefix))
    else:
        prefix = (score_order,) if sort_value in {"score", "quality"} else ()
        query = query.order_by(*article_recency_order(*prefix))
    page_token = None
    complete = None
    if interest_only and ('custom' in projection_kinds or pagination_token is not None):
        from services import custom_interests as custom_projection
        # #196:无 active 自定义兴趣时不可能有当前命中——分页令牌退到列级投影
        # (不取正文、不算逐篇证据指纹,页 1/页 2 同规则可复算);令牌 state 里的
        # conditions / public_interests / readable_sources 不变,条件一出现或 ACL 一变
        # 即令旧令牌失效,「兴趣或可见内容已变化」的失效契约不受影响。
        custom_engaged = bool(username) and custom_projection.has_active_conditions(session, username)
        if custom_engaged:
            complete = session.exec(query).all()
            pending = [a for a in complete if (a.id, 2) not in match_cache]
            assets = custom_projection.evidence_assets(session, pending)
            for article in pending:
                custom_projection.bound_evidence_snapshot(session, article, {'evidence_binding_version': 2},
                    cache=match_cache, assets=assets)
            token_results = [(a.id, a.publish_date, a.fetched_date, match_cache[(a.id, 2)][0]) for a in complete]
            validated_matches = None
        else:
            token_rows = session.execute(query.with_only_columns(
                ArticleRecord.id, ArticleRecord.publish_date, ArticleRecord.fetched_date)).all()
            token_results = [(row[0], row[1], row[2], '') for row in token_rows]
            validated_matches = []
        query_identity = dict(request.query_params)
        for key in ('skip', 'limit', 'pagination_token'):
            query_identity.pop(key, None)
        query_identity.update(interest_scope=interest_scope, interest_kinds=sorted(projection_kinds),
                              interest_tag_id=interest_tag_id, custom_interest_id=custom_interest_id, sort=sort_value)
        page_token = reader_interests_service.pagination_token(session, username, query=query_identity,
            results=token_results, validated_matches=validated_matches, cache=match_cache)
        reader_interests_service.validate_page_token(pagination_token, page_token,
            required=safe_skip > 0 and interest_kinds is not None and 'custom' in projection_kinds)
    total = None
    if include_total:
        if page_token is not None:
            total = len(token_results)
        elif kind_facets and not requested_kinds:
            # 分面 GROUP BY 数的就是「除 kind 外」的同一范围(kind 过滤在分面之后才套),
            # 直接求和省掉紧随其后的第二次全量 COUNT 扫描(issue #196)。
            total = int(sum(int(value or 0) for value in counts.values()))
        else:
            total = int(session.exec(count_query).one() or 0)
    # 自定义兴趣已为令牌取过完整有序结果，直接复用同一快照。
    records = (complete[safe_skip:safe_skip + safe_limit] if complete is not None
               else session.exec(query.offset(safe_skip).limit(safe_limit)).all())
    article_ids = [record.id for record in records]
    podcast_ids = [
        record.id for record in records if record.content_type == "podcast_episode"
    ]
    analyses, tags = _analysis_assets(session, article_ids)
    processings = _podcast_processing_assets(session, podcast_ids)
    text_publications = _podcast_text_publication_assets(session, podcast_ids)
    digest_audios = _podcast_digest_audio_assets(session, podcast_ids)
    display_tags = load_display_tags(
        session,
        article_ids,
        analyses=analyses,
        canonical_tags=tags,
    )
    premium_threshold = (
        podcast_premium_service.get_threshold(session)
        if podcast_ids
        else podcast_premium_service.DEFAULT_PREMIUM_SCORE_THRESHOLD
    )
    items = [
        serialize_article_list_item(
            record, include_content=include_content, include_extensions=include_extensions,
            analysis=analyses.get(record.id), tags=tags.get(record.id, []),
            display_tags=display_tags.get(record.id, []),
            premium_score_threshold=premium_threshold,
            processing=processings.get(record.id),
            published_podcast_text_kinds=text_publications.get(record.id, set()),
            digest_audio=digest_audios.get(record.id),
            include_podcast_diagnostics=is_admin,
            source_kinds=source_kinds,
            include_ingest_actor=is_admin,
        )
        for record in records
    ]
    if with_unread:
        # 页级未读标记：只读现有水位（不写库）；水位由 /api/reader/unread-counts 挂载校准。
        # 全站范围(subscribed_scope!=only)与 unread_only 的过滤同尺子:无水位源按逐篇读态。
        unread_ids = reader_state_service.unread_ids_among(
            session, username=username, records=records, include_uncursored=scope != "only",
        )
        for item in items:
            item["unread"] = item.get("id") in unread_ids
    if with_interest:
        # 逐条标注命中的兴趣标签名(与兴趣谓词同一把门槛尺子);无兴趣时为空列表
        reader_interests_service.annotate_current(session, username, items, tags, interests, cache=match_cache)
    if response is not None and (with_interest or interest_only):
        response.headers['Cache-Control'] = 'private, no-store'
        response.headers['Vary'] = 'Cookie'
        if page_token:
            response.headers['X-Interest-Pagination-Token'] = page_token
    if not include_total:
        return items
    payload = {
        "items": items,
        "total": total,
        "skip": safe_skip,
        "limit": safe_limit,
        "next_skip": safe_skip + len(records) if safe_skip + len(records) < total else None,
    }
    if page_token is not None:
        payload['pagination_token'] = page_token
    if facets is not None:
        payload["kind_facets"] = facets
    return payload


@router.get("/api/articles/facets")
def get_article_facets(
        request: Request,
        exclude_source_ids: Optional[str] = None,
        exclude_system_sources: bool = False,
        session: Session = Depends(deps.get_session),
):
    """分面目录:content_type / source_id 的全量 group-by 计数。

    台账分面栏的单一数据源——选项必须来自全量归档而非当前页,
    点击当前页不存在的类别也能对全量筛选;计数即样页分面右侧的 `.n`。
    访问口径与 GET /api/articles 相同(路径共享 reader/collector 判定)。
    用户自定源(v3.40 检视返修 F2):非 admin 会话的分面剔除全部用户源——
    facets 曾把私有源 id 列给任意读者,是伪造订阅成员资格的入口。
    """
    excludes = [x.strip() for x in (exclude_source_ids or "").split(",") if x.strip()]
    if exclude_system_sources:
        excludes = sorted({*excludes, *source_catalog_service.system_source_ids()})
    auth_session = _app().current_auth_session(request)
    # 非 admin 剔除全部用户源(F2:防私有源 id 经分面泄露);按前缀判定而非配置表
    # (三轮收口:孤儿用户源文章没有配置行,按表判定仍会短暂暴露 id 与计数)。
    hide_user_sources = not (auth_session and auth_session.get("role") == "admin")
    unavailable = (
        source_visibility_service.reader_unavailable_source_ids(session)
        if hide_user_sources
        else set()
    )

    def _facet(column, label_of=None):
        q = select(column, func.count(ArticleRecord.id)).group_by(column)
        if excludes:
            q = q.where(ArticleRecord.source_id.notin_(excludes))
        if hide_user_sources:
            q = q.where(or_(
                ArticleRecord.source_id.is_(None),
                ~ArticleRecord.source_id.startswith(
                    user_sources_service.USER_SOURCE_PREFIX, autoescape=True
                ),
            ))
            if unavailable:
                q = q.where(or_(
                    ArticleRecord.source_id.is_(None),
                    ArticleRecord.source_id.notin_(sorted(unavailable)),
                ))
        rows = session.exec(q).all()
        return [
            {
                "value": value,
                "count": int(count),
                # 数据结构的中文名由后端词表下发(issue #178),台账不再维护前端映射
                **({"label": label_of(value)} if label_of else {}),
            }
            for value, count in sorted(rows, key=lambda r: -r[1])
            if value
        ]

    total_q = select(func.count(ArticleRecord.id))
    if excludes:
        total_q = total_q.where(ArticleRecord.source_id.notin_(excludes))
    if hide_user_sources:
        total_q = total_q.where(or_(
            ArticleRecord.source_id.is_(None),
            ~ArticleRecord.source_id.startswith(
                user_sources_service.USER_SOURCE_PREFIX, autoescape=True
            ),
        ))
        if unavailable:
            total_q = total_q.where(or_(
                ArticleRecord.source_id.is_(None),
                ArticleRecord.source_id.notin_(sorted(unavailable)),
            ))
    # 来源的展示名(issue #184):注册表 / 兜底表 / 配置源三级取名,读者自定源在台账里显示名称而不是 user_rss_ 裸 id;
    # 配置源一次查询取名、复用本请求的 session(codex R1:逐个取名会每个 id 各开一次 session)
    source_facets = _facet(ArticleRecord.source_id)
    source_labels = friendly_source_names([row["value"] for row in source_facets], session)
    for row in source_facets:
        row["label"] = source_labels.get(row["value"], row["value"])
    total = int(session.exec(total_q).one() or 0)
    # 来路分面(issue #262):抓取器入库的条目没有 ingest_channel,用总数减收录条目得出,记为伪值 fetch。
    channel_facets = _facet(ArticleRecord.ingest_channel, ingest_channel_label)
    fetched = total - sum(row["count"] for row in channel_facets)
    if fetched > 0:
        channel_facets.insert(0, {
            "value": INGEST_CHANNEL_FETCH, "count": fetched, "label": ingest_channel_label(INGEST_CHANNEL_FETCH),
        })
    return {
        "total": total,
        "content_types": _facet(
            ArticleRecord.content_type, content_classification.content_type_label
        ),
        "source_ids": source_facets,
        "ingest_channels": channel_facets,
    }


def _assert_reader_article_visible(
    session: Session, record: ArticleRecord, auth_session: Optional[dict]
) -> None:
    if not record.source_id or (auth_session and auth_session.get("role") == "admin"):
        return
    if record.source_id in source_visibility_service.reader_unavailable_source_ids(session):
        # 与列表口径一致：隐藏源的单条详情对读者会话按不存在处理。
        raise HTTPException(status_code=404, detail="文章未找到")
    # 用户自定源(v3.40 三轮收口):单篇详情同样要求订阅归属——读正文必须回到订阅域判定。
    if user_sources_service.is_user_source(record.source_id):
        viewer = str(auth_session.get("sub", "")) if auth_session else ""
        if not viewer or user_sources_service.unauthorized_user_source_ids(
            session, viewer, [record.source_id]
        ):
            raise HTTPException(status_code=404, detail="文章未找到")


def _load_article_analysis_sync(article_id: str, request: Request) -> dict:
    auth_session = _app().current_auth_session(request)
    is_admin = bool(auth_session and auth_session.get("role") == "admin")
    with Session(deps.get_db_sink().engine) as session:
        record = session.get(ArticleRecord, article_id)
        if not record:
            raise HTTPException(status_code=404, detail="文章未找到")
        _assert_reader_article_visible(session, record, auth_session)
        analysis = session.get(ArticleAnalysisRecord, article_id)
        _analyses, tags = _analysis_assets(session, [article_id])
        display_tags = load_display_tags(
            session,
            [article_id],
            analyses={article_id: analysis} if analysis is not None else {},
            canonical_tags=tags,
        )
        if analysis is None:
            return {
                "article_id": article_id,
                "status": "not_started",
                "tags": [],
                "display_tags": [],
            }
        payload = {
            "article_id": article_id,
            "status": analysis.status,
            "tagging_status": analysis.tagging_status,
            "quality_score": analysis.quality_score,
            "score_reason": analysis.score_reason,
            "summary": analysis.summary,
            "content_genre": analysis.content_genre,
            "content_features": _json_loads(analysis.content_features_json, []),
            "entities": _json_loads(analysis.entities_json, []),
            "analyzed_at": analysis.analyzed_at,
            "tags": tags.get(article_id, []),
            "display_tags": display_tags.get(article_id, []),
        }
        # 内容类型与双评分(issue #178 第二波):与列表 / 详情同一推导与投影。
        classification = content_classification.classify_item(
            source_id=record.source_id,
            source_url=record.source_url,
            content_type=record.content_type,
            content_genre=analysis.content_genre,
            content_kind=analysis.content_kind,
        )
        payload.update(classification.as_projection())
        payload.update(content_classification.score_projection(
            content_type=record.content_type,
            kind=classification.kind,
            analysis=analysis,
        ))
        if record.content_type != "podcast_episode" or is_admin:
            payload.update({
                "analysis_basis": analysis.analysis_basis or None,
                "analysis_input_hash": analysis.analysis_input_hash or None,
                "transcript_artifact_id": analysis.transcript_artifact_id,
                "prompt_version": analysis.prompt_version,
                "scoring_version": analysis.scoring_version,
                "taxonomy_version": analysis.taxonomy_version,
            })
        return payload


@router.get("/api/articles/{article_id:path}/analysis")
async def get_article_analysis(article_id: str, request: Request):
    return await run_in_threadpool(_load_article_analysis_sync, article_id, request)


def _load_article_detail_sync(
    article_id: str, request: Request, with_interest: bool
) -> tuple[dict, bool]:
    auth_session = _app().current_auth_session(request)
    is_admin = bool(auth_session and auth_session.get("role") == "admin")
    with Session(deps.get_db_sink().engine) as session:
        record = session.get(ArticleRecord, article_id)
        if not record:
            raise HTTPException(status_code=404, detail="文章未找到")
        _assert_reader_article_visible(session, record, auth_session)
        analyses, tags = _analysis_assets(session, [record.id])
        podcast_ids = [record.id] if record.content_type == "podcast_episode" else []
        processings = _podcast_processing_assets(session, podcast_ids)
        text_publications = _podcast_text_publication_assets(session, podcast_ids)
        digest_audios = _podcast_digest_audio_assets(session, podcast_ids)
        display_tags = load_display_tags(
            session,
            [record.id],
            analyses=analyses,
            canonical_tags=tags,
        )
        premium_threshold = (
            podcast_premium_service.get_threshold(session)
            if podcast_ids
            else podcast_premium_service.DEFAULT_PREMIUM_SCORE_THRESHOLD
        )
        item = serialize_article_list_item(
            record,
            include_content=True,
            analysis=analyses.get(record.id),
            tags=tags.get(record.id, []),
            display_tags=display_tags.get(record.id, []),
            premium_score_threshold=premium_threshold,
            processing=processings.get(record.id),
            published_podcast_text_kinds=text_publications.get(record.id, set()),
            digest_audio=digest_audios.get(record.id),
            include_podcast_diagnostics=is_admin,
        )
        interest_annotated = False
        if with_interest and auth_session:
            username = str(auth_session.get('sub', ''))
            reader_interests_service.annotate_current(
                session,
                username,
                [item],
                tags,
                reader_interests_service.load_interest_map(session, username),
            )
            interest_annotated = True
        return item, interest_annotated


@router.get("/api/articles/{article_id:path}")
async def get_article(article_id: str, request: Request, with_interest: bool = False, response: Response = None):
    item, interest_annotated = await run_in_threadpool(
        _load_article_detail_sync, article_id, request, with_interest
    )
    if interest_annotated and response is not None:
        response.headers['Cache-Control'] = 'private, no-store'
        response.headers['Vary'] = 'Cookie'
    return item


@router.post("/api/articles")
async def create_article_manual():
    """手工录入已并入收录(issue #262 推送入口统一波):调用方自定 id / content_type / 任意扩展
    这三个后门随之取消。运维「单条收录」与外部调用方一律走 ``POST /api/public/ingest/v1/items``
    (管理员会话或收录令牌),由服务端决定 id、类型与来路。"""
    raise HTTPException(
        status_code=410,
        detail="手工录入已并入收录:请用 POST /api/public/ingest/v1/items(管理员会话或收录令牌)",
    )


def _maybe_rewind_daily_brief_cursor(record) -> None:
    """删除日报源记录时，若它正是最后推进游标的那一期，则把增量游标回退到
    生成该期之前的值（记录里存了 cursor_before / cursor_after），使删除最新一期
    后可直接重新生成。删除历史中间某期（cursor_after 不等于当前游标）则不动游标。
    """
    if getattr(record, "source_id", None) != DAILY_BRIEF_SOURCE_ID:
        return
    from services import daily_brief as daily_brief_service

    ext = _json_loads(record.extensions_json, {})
    cursor_after = ext.get("cursor_after")
    if not cursor_after:
        return
    with Session(deps.get_db_sink().engine) as session:
        session.exec(text("BEGIN IMMEDIATE"))
        # Backlog-only runs can share a watermark across report dates. Deleting
        # an older report must not rewind a more recently generated report.
        newer = session.exec(select(ArticleRecord.id).where(
            ArticleRecord.source_id == DAILY_BRIEF_SOURCE_ID,
            ArticleRecord.fetched_date > record.fetched_date,
        ).limit(1)).first()
        if newer is None and daily_brief_service.read_cursor(session) == cursor_after:
            daily_brief_service.rewind_cursor(
                session, ext.get("cursor_before") or "", ext.get("included_article_ids", [])
            )


@router.delete("/api/articles/{article_id:path}")
async def delete_article(article_id: str):
    db_sink = deps.get_db_sink()
    with Session(db_sink.engine) as session:
        authority_record = session.get(ArticleRecord, article_id)
        if authority_record is not None:
            _require_local_article_governance(
                session,
                authority_record.source_id,
                analysis_authority_id=authority_record.analysis_authority_id,
            )
    record = await db_sink.get(article_id)
    if not record:
        raise HTTPException(status_code=404, detail="文章未找到")
    await db_sink.delete(article_id)
    _maybe_rewind_daily_brief_cursor(record)
    return {"status": "success"}


@router.post("/api/articles/batch-delete")
async def batch_delete_articles(params: BatchOpParams):
    db_sink = deps.get_db_sink()
    with Session(db_sink.engine) as session:
        records = session.exec(
            select(ArticleRecord).where(ArticleRecord.id.in_(params.ids))
        ).all()
        for record in records:
            _require_local_article_governance(
                session,
                record.source_id,
                analysis_authority_id=record.analysis_authority_id,
            )
    for uid in params.ids:
        record = await db_sink.get(uid)
        if record:
            await db_sink.delete(uid)
            _maybe_rewind_daily_brief_cursor(record)
    return {"status": "success"}


class ArticleUpdateParams(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None
    source_url: Optional[str] = None
    extensions_json: Optional[str] = None


@router.put("/api/articles/{article_id:path}")
async def update_article(article_id: str, params: ArticleUpdateParams):
    db_sink = deps.get_db_sink()
    update_data = {k: v for k, v in params.model_dump().items() if v is not None}
    with Session(db_sink.engine) as session:
        record = session.get(ArticleRecord, article_id)
        if record is None:
            raise HTTPException(status_code=404, detail="更新失败")
        _require_local_article_governance(
            session,
            record.source_id,
            analysis_authority_id=record.analysis_authority_id,
        )
        for key, value in update_data.items():
            setattr(record, key, value)
        session.add(record)
        enabled = article_analysis_service.read_feature_flag(
            session,
            article_analysis_service.ARTICLE_ANALYSIS_ENABLED_KEY,
            default=False,
        )
        # The faithful article mutation, its monotonic archive watermark (ORM
        # before_update hook), and content-hash invalidation enter one commit.
        article_analysis_service.queue_article_analysis(
            session,
            article_id,
            enabled=enabled,
        )
        session.commit()
    return {"status": "success"}


# ==================== 投递视图（/api/feed/articles[.md]）====================


def _exclude_hidden_delivery_sources(session: Session, query):
    """隐藏源全量排除于交付(issue #262 B6):投递视图无 viewer,管理员会话也不例外。"""
    hidden = source_visibility_service.reader_unavailable_source_ids(session)
    if not hidden:
        return query
    return query.where(or_(
        ArticleRecord.source_id.is_(None),
        ArticleRecord.source_id.notin_(sorted(hidden)),
    ))

# 下游 LLM 消费者推荐契约：按采集投递作用域（source/job）过滤后的档案视图。
# （?group_id= 作用域随节点组退役移除——实体简化阶段 2。）

@router.get("/api/feed/articles")
def get_feed_articles(
        content_type: Optional[str] = None,
        content_types: Optional[str] = None,
        source_id: Optional[str] = None,
        source_ids: Optional[str] = None,
        job_id: Optional[int] = None,
        job_run_id: Optional[int] = None,
        fetch_run_id: Optional[int] = None,
        run_scope: Optional[str] = None,
        publish_date_start: Optional[str] = None,
        publish_date_end: Optional[str] = None,
        fetched_date_start: Optional[str] = None,
        fetched_date_end: Optional[str] = None,
        search: Optional[str] = None,
        has_content: Optional[bool] = True,
        include_content: bool = True,
        skip: int = 0,
        limit: int = 100,
        session: Session = Depends(deps.get_session),
):
    safe_limit = min(max(limit, 1), 500)
    delivery_source_ids = resolve_delivery_source_ids(
        session, source_id=source_id, source_ids=source_ids, job_id=job_id
    )
    if (source_id or source_ids or job_id is not None) and not delivery_source_ids:
        return {"status": "success", "count": 0, "skip": skip, "limit": safe_limit, "next_skip": None, "items": []}
    query = apply_article_query_filters(
        select(ArticleRecord),
        content_type=content_type,
        content_types=content_types,
        source_ids=",".join(delivery_source_ids) if delivery_source_ids else None,
        job_run_id=job_run_id,
        fetch_run_id=fetch_run_id,
        run_scope=run_scope,
        has_content=has_content,
        search=search,
        publish_date_start=publish_date_start,
        publish_date_end=publish_date_end,
        fetched_date_start=fetched_date_start,
        fetched_date_end=fetched_date_end,
        session=session,
    )
    # 用户自定源隔离(v3.40 检视返修 F1):本端点无归属主体上下文(登录读者即可调),
    # 私有源一律排除——显式指定的用户源 id 也不放行(无法证明请求者是订阅者)。
    user_cond = user_sources_service.exclude_user_sources_condition(session)
    if user_cond is not None:
        query = query.where(user_cond)
    query = _exclude_hidden_delivery_sources(session, query)
    records = session.exec(
        query.order_by(ArticleRecord.fetched_date.desc()).offset(skip).limit(safe_limit)
    ).all()

    return {
        "status": "success",
        "count": len(records),
        "skip": skip,
        "limit": safe_limit,
        "next_skip": skip + len(records) if len(records) == safe_limit else None,
        "items": [serialize_feed_article(record, include_content=include_content) for record in records],
    }


@router.get("/api/feed/articles.md")
def export_feed_articles_markdown(
        content_type: Optional[str] = None,
        content_types: Optional[str] = None,
        source_id: Optional[str] = None,
        source_ids: Optional[str] = None,
        job_id: Optional[int] = None,
        job_run_id: Optional[int] = None,
        fetch_run_id: Optional[int] = None,
        run_scope: Optional[str] = None,
        publish_date_start: Optional[str] = None,
        publish_date_end: Optional[str] = None,
        fetched_date_start: Optional[str] = None,
        fetched_date_end: Optional[str] = None,
        search: Optional[str] = None,
        has_content: Optional[bool] = True,
        skip: int = 0,
        limit: int = 100,
        session: Session = Depends(deps.get_session),
):
    safe_limit = min(max(limit, 1), 200)
    delivery_source_ids = resolve_delivery_source_ids(
        session, source_id=source_id, source_ids=source_ids, job_id=job_id
    )
    if (source_id or source_ids or job_id is not None) and not delivery_source_ids:
        return Response(content="", media_type="text/markdown; charset=utf-8")
    query = apply_article_query_filters(
        select(ArticleRecord),
        content_type=content_type,
        content_types=content_types,
        source_ids=",".join(delivery_source_ids) if delivery_source_ids else None,
        job_run_id=job_run_id,
        fetch_run_id=fetch_run_id,
        run_scope=run_scope,
        has_content=has_content,
        search=search,
        publish_date_start=publish_date_start,
        publish_date_end=publish_date_end,
        fetched_date_start=fetched_date_start,
        fetched_date_end=fetched_date_end,
        session=session,
    )
    # 用户自定源隔离(F1):与 JSON 端点同口径,无主体上下文一律排除私有源。
    user_cond = user_sources_service.exclude_user_sources_condition(session)
    if user_cond is not None:
        query = query.where(user_cond)
    query = _exclude_hidden_delivery_sources(session, query)
    records = session.exec(
        query.order_by(ArticleRecord.fetched_date.desc()).offset(skip).limit(safe_limit)
    ).all()

    markdown = "\n\n---\n\n".join(article_to_markdown(record, external_delivery=True) for record in records)
    return Response(content=markdown, media_type="text/markdown; charset=utf-8")
