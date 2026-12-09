"""阅读器订阅/收藏/计量 Router（reader 面）。

阶段1 从 app.py 迁出的 reader 互动子簇：一键订阅/退订、阅读计量、收藏增删查、
个人聚合接口令牌。说明：
- 路径不变（prefix=/api/reader）；reader 网关仍由 app.py 中间件统一强制
  （READER_API_PREFIXES 含 /api/reader）；
- 数据访问经 Depends(deps.get_session)；
- 仍留守 app.py 且被多端点共用的业务 helper（当前用户名/订阅范围解析/单源订阅创建/
  文章列表序列化/订阅令牌生成与哈希）经 _app() 延迟动态调用，避免与 api.app 的导入环；
  这些 helper 不在测试 monkeypatch 名单内，动态调用安全。源目录元数据助手已在 api.sources。
"""

import asyncio
import datetime
import hashlib
import hmac
import importlib
import json
import logging
import uuid
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import literal_column, or_
from sqlmodel import Session, func, select

from api import deps
from api.articles_view import serialize_article_list_item
from api.routers.articles import (
    _analysis_assets,
    _podcast_digest_audio_assets,
    _podcast_processing_assets,
    _podcast_text_publication_assets,
    content_shape_condition,
)
from api.tokens import (
    AUTH_SECRET,
    generate_feed_token,
    hash_subscription_token,
    subscription_token_preview,
)
from api.sources import (
    DAILY_BRIEF_SOURCE_ID,
    system_source_meta,
    _friendly_source_name,
    _registry_source_meta,
    _source_category,
    configured_source_content_type,
    configured_source_platform,
    row_shape,
    normalize_shape,
    source_shape,
    subscription_source_ids,
)
from llm.client import LLMError, UsageMeta
from storage.fts import fts_search_ids
from models.db import (
    AiUsageRecord,
    ArticleRecord,
    ReaderFavoriteRecord,
    ReaderFeedTokenRecord,
    ReaderSubscriptionRecord,
    SourceConfigRecord,
)
from services import accounts as accounts_service
from services import guest_access as guest_access_service
from services import content_classification
from services import article_listen_guides as article_listen_guide_service
from services import podcast_premium as podcast_premium_service
from services import podcast_premium_guides as podcast_premium_guide_service
from services import podcast_text_reader as podcast_text_reader_service
from services import podcast_transcript_translation as podcast_transcript_translation_service
from services import ai_usage as ai_usage_service
from services import article_share as article_share_service
from services.article_display_tags import article_ids_for_flexible_label, load_display_tags
from services import daily_brief as daily_brief_service
from services import reader_activity as reader_activity_service
from services import reader_ai as reader_ai_service
from services import translation_jobs, translation_updates
from services import reader_ondemand as reader_ondemand_service
from services import reader_search as reader_search_service
from services import reader_interests as reader_interests_service
from services import rankings as rankings_service
from services import ranking_picks as ranking_picks_service
from services import reader_state as reader_state_service
from services import token_usage as token_usage_service
from services import source_catalog as source_catalog_service
from services import source_collections as source_collections_service
from services import subscription_mutations as subscription_mutations_service
from services import source_visibility as source_visibility_service
from services import opml as opml_service
from services import user_sources as user_sources_service
from services import x_api_config as x_api_config_service

router = APIRouter(prefix="/api/reader", tags=["reader"])
logger = logging.getLogger("dorami.api.reader")


_SAFE_PODCAST_GUIDE_ERRORS = frozenset({
    "podcast_ondemand_score_too_low",
    "podcast_ondemand_final_pending",
    "podcast_ondemand_disabled",
})


def _reader_podcast_guide_error(exc) -> JSONResponse:
    """Return stable reader copy while retaining provider diagnostics in logs."""

    if exc.code in _SAFE_PODCAST_GUIDE_ERRORS:
        code, message = exc.code, exc.message
    else:
        logger.warning(
            "podcast ondemand rejected code=%s detail=%s",
            exc.code,
            exc.message,
        )
        code = "podcast_guide_unavailable"
        message = "中文导读暂时无法生成，请稍后再试"
    return JSONResponse(
        {"code": code, "message": message},
        status_code=exc.status_code,
        headers={"Cache-Control": "private, no-store", "Vary": "Cookie"},
    )


@router.get("/rankings")
def get_reader_rankings(
    shape: Literal["article", "podcast"],
    date: str = "latest",
    session: Session = Depends(deps.get_session),
):
    """Return one shape's three governed tag boards and must-read list."""

    # Empty deployments should not make the first reader wait until tomorrow's
    # cron (or depend on the startup catch-up winning a race). The service
    # double-checks under a process-wide mutex, so concurrent first requests
    # still perform one full build only.
    rankings_service.ensure_snapshot_if_empty(session.get_bind())
    result = rankings_service.read_rankings(session, date=date, shape=shape)
    if result is None:
        raise HTTPException(status_code=404, detail="榜单快照尚未生成")
    return result


@router.get("/rankings/picks")
def get_reader_ranking_picks(
    shape: Literal["article", "podcast"],
    session: Session = Depends(deps.get_session),
):
    """榜单页「深度阅读」(article)/「播客精选」(podcast):全站近 7 天按内容价值的前 10(issue #221)。"""

    return ranking_picks_service.read_picks(session, shape=shape)


@router.get("/rankings/history")
def get_reader_ranking_history(
    tag_code: str,
    shape: Literal["article", "podcast"],
    days: int = 30,
    session: Session = Depends(deps.get_session),
):
    if not 1 <= days <= 90:
        raise HTTPException(status_code=400, detail="趋势天数必须在 1 到 90 天之间")
    return rankings_service.read_history(
        session,
        tag_code=tag_code.strip(),
        shape=shape,
        days=days,
    )


@router.get("/rankings/{date}/tags/{tag_code:path}")
def get_reader_ranking_tag(
    date: str,
    tag_code: str,
    shape: Literal["article", "podcast"],
    session: Session = Depends(deps.get_session),
):
    result = rankings_service.read_tag_contents(
        session,
        date=date,
        shape=shape,
        tag_code=tag_code.strip(),
    )
    if result is None:
        raise HTTPException(status_code=404, detail="这个标签当前没有可见榜单内容")
    return result

def _guard_source_subscription_mutation(request: Request):
    """给单源、合集和自定源写入口复用同一用户级互斥状态。"""
    username = _app().current_username(request)
    operation = f"{request.method} {request.url.path}"
    if not subscription_mutations_service.begin(username, operation):
        raise HTTPException(status_code=409, detail="已有订阅操作正在处理中")
    try:
        yield
    finally:
        subscription_mutations_service.finish(username, operation)


def _app():
    """延迟取 api.app（避免导入环；动态调用其留守的共享业务 helper）。"""
    return importlib.import_module("api.app")


def _now_iso() -> str:
    return datetime.datetime.now().isoformat()


def _configured_source_meta(session: Session) -> Dict[str, Dict[str, Any]]:
    """SourceConfig 的读者目录元数据；尤其覆盖尚无产出的配置源形态。"""
    result: Dict[str, Dict[str, Any]] = {}
    for record in session.exec(select(SourceConfigRecord)).all():
        if (record.origin or "") == "system":
            # 系统源(公共日报等)有自己的目录元数据(策展源目录的 [[system]] 条目,见
            # api.sources.system_source_meta),系统行只为满足「每个 source_id 都有一行」的不变量,
            # 不覆盖它(issue #262 R1c)。也因此:还没有任何条目的系统源不会出现在读者目录里
            # (公共日报除外,下面单独预先列出,便于提前订阅)。
            continue
        result[record.source_id] = {
            "id": record.source_id,
            "name": record.name,
            "desc": record.description,
            "icon": "𝕏" if row_shape(record) == "social" else "",
            "content_type": configured_source_content_type(record.source_type, record.fetcher_id),
            "shape": row_shape(record),
            "platform": (record.platform or "").strip().lower()
            or configured_source_platform(record.source_type, record.fetcher_id),
            "source_owner": record.source_owner,
            "source_brand": record.source_brand,
            "source_scope": record.source_scope,
            "source_channel": record.source_channel,
            "provenance_tier": record.provenance_tier,
            "base_url": record.base_url or record.url,
            "retired": bool(record.retired_at),
            "admission_status": record.admission_status or "admitted",
            "origin": record.origin or "",
            "avatar_url": record.avatar_url or "",
        }
    return result


def _primary_content_types(session: Session, source_ids: List[str]) -> Dict[str, str]:
    """未注册/未配置源按归档主 content_type 解析形态。"""
    if not source_ids:
        return {}
    rows = session.exec(
        select(ArticleRecord.source_id, ArticleRecord.content_type, func.count(ArticleRecord.id))
        .where(ArticleRecord.source_id.in_(source_ids))
        .group_by(ArticleRecord.source_id, ArticleRecord.content_type)
    ).all()
    primary: Dict[str, tuple[int, str]] = {}
    for source_id, content_type, count in rows:
        candidate = (int(count or 0), content_type)
        if candidate[0] > primary.get(source_id, (-1, ""))[0]:
            primary[source_id] = candidate
    return {source_id: value[1] for source_id, value in primary.items()}


def resolve_favorite_article_ids(session: Session, username: str) -> List[str]:
    """当前用户全部收藏的文章 ID（不分页，供前端维护收藏态集合）。"""
    if not username:
        return []
    rows = session.exec(
        select(ReaderFavoriteRecord.article_id).where(
            ReaderFavoriteRecord.owner_username == username
        )
    ).all()
    return list(rows)


# ==================== 一键订阅 / 退订 ====================

@router.post("/sources/{source_id}/subscribe")
def subscribe_source(
    source_id: str,
    request: Request,
    session: Session = Depends(deps.get_session),
    _mutation_guard: None = Depends(_guard_source_subscription_mutation),
):
    """一键订阅单个内容源：尚未订阅则创建一个仅含该源的订阅，已订阅则幂等返回。

    交付令牌、限额等高级设置使用默认值，留待用户在「我的订阅」中按需编辑。
    """
    app = _app()
    username = app.current_username(request)
    source_id = (source_id or "").strip()
    if not source_id:
        raise HTTPException(status_code=400, detail="source_id 不能为空")
    if source_id in source_visibility_service.reader_unavailable_source_ids(session):
        # 管理面隐藏的源不接受新订阅（目录里也不可见；防旧页面状态/直连 API 绕过）。
        raise HTTPException(status_code=404, detail="该内容源暂不可用")
    # 用户源分支整段持写锁(codex 终审:校验→提交窗口内源可能被 purge,提交出
    # 指向已删配置的悬空订阅):归属校验、配置存在复核、建订阅同锁互斥于删除。
    from contextlib import nullcontext

    guard_lock = user_sources_service._WRITE_LOCK if \
        user_sources_service.is_user_source(source_id) else nullcontext()  # noqa: SLF001
    with guard_lock:
        if user_sources_service.is_user_source(source_id):
            if user_sources_service.unauthorized_user_source_ids(session, username, [source_id]):
                # 用户源的准入凭证是 feed URL(custom-sources 通道),知道 source_id
                # 不构成订阅资格(检视返修 F2:防 facets 泄露的 id 伪造成员资格)。
                raise HTTPException(status_code=404, detail="该内容源暂不可用")
            if user_sources_service.get_user_source(session, source_id) is None:
                # 锁内复核配置仍在(并发 remove 已删则拒绝,不产悬空订阅)。
                raise HTTPException(status_code=404, detail="该内容源暂不可用")
        registry_meta = _registry_source_meta()
        already = source_id in set(app.resolve_subscribed_source_ids(session, username))
        if not already:
            app._create_single_source_subscription(
                session, username, source_id, _friendly_source_name(source_id, registry_meta)
            )
            # 订阅即初始化未读水位（backlog 语义：最近 K 篇成为未读积压，Folo 式;
            # 再订阅也重新起算）。
            reader_state_service.init_cursor_with_backlog(session, username=username, source_id=source_id)
            session.commit()
    subscribed_ids = sorted(set(
        # 目录口径:含被隐藏的已订阅源(源栏「暂不可用」条目依赖此集合渲染)。
        app.resolve_subscribed_source_ids(session, username, include_hidden=True)
    ))
    return {
        "status": "success",
        "source_id": source_id,
        "subscribed": True,
        "subscribed_source_ids": subscribed_ids,
    }


@router.delete("/sources/{source_id}/subscribe")
def unsubscribe_source(
    source_id: str,
    request: Request,
    session: Session = Depends(deps.get_session),
    _mutation_guard: None = Depends(_guard_source_subscription_mutation),
):
    """一键取消订阅：从当前用户的所有订阅范围内移除该源，因此清空的订阅会被删除。"""
    app = _app()
    username = app.current_username(request)
    source_id = (source_id or "").strip()
    if not source_id:
        raise HTTPException(status_code=400, detail="source_id 不能为空")
    if user_sources_service.is_user_source(source_id):
        # 用户源的退订=移除语义(检视返修 F8:普通退订会留下无人订阅的孤儿源仍被
        # 调度;前端已分流,此处是 API 直连的后端兜底,行为与专用移除端点一致)。
        try:
            result = user_sources_service.remove_user_source(session, username, source_id)
        except LookupError:
            raise HTTPException(status_code=404, detail="该内容源暂不可用")
        subscribed_ids = sorted(set(
            app.resolve_subscribed_source_ids(session, username, include_hidden=True)
        ))
        return {
            "status": "success", "source_id": source_id, "subscribed": False,
            "subscribed_source_ids": subscribed_ids, **result,
        }
    records = session.exec(
        select(ReaderSubscriptionRecord).where(ReaderSubscriptionRecord.owner_username == username)
    ).all()
    for record in records:
        ids = subscription_source_ids(record)
        if source_id not in ids:
            continue
        remaining = [sid for sid in ids if sid != source_id]
        if remaining:
            try:
                filters = json.loads(record.filters_json) if record.filters_json else {}
            except (TypeError, json.JSONDecodeError):
                filters = {}
            filters.pop("source_id", None)
            filters["source_ids"] = ",".join(remaining)
            record.filters_json = json.dumps(filters or {}, ensure_ascii=False)
            record.updated_at = _now_iso()
            session.add(record)
        else:
            session.delete(record)
    # 退订清未读水位（逐篇已读行保留无害：无水位即不判未读，且不影响其他源）。
    reader_state_service.drop_cursor(session, username=username, source_id=source_id)
    session.commit()
    subscribed_ids = sorted(set(
        # 目录口径:含被隐藏的已订阅源(源栏「暂不可用」条目依赖此集合渲染)。
        app.resolve_subscribed_source_ids(session, username, include_hidden=True)
    ))
    return {
        "status": "success",
        "source_id": source_id,
        "subscribed": False,
        "subscribed_source_ids": subscribed_ids,
    }


# ==================== 源合集(策展合集) ====================

@router.get("/collections")
def list_source_collections():
    """发现页合集目录(代码注册表直出)。

    轻载荷:只给合集自身元数据与成员 id 名单,成员的订阅态/头像/计数由前端
    与已持有的 GET /api/reader/sources 目录 join,不重复下发。
    """
    return {
        "collections": [
            source_collections_service.serialize_collection(collection)
            for collection in source_collections_service.list_collections()
        ]
    }


@router.post("/collections/{collection_id}/subscribe")
def subscribe_collection(
    collection_id: str,
    request: Request,
    session: Session = Depends(deps.get_session),
    _mutation_guard: None = Depends(_guard_source_subscription_mutation),
):
    """一键订阅合集 = 批量订阅其当前成员(批量动作,非持久绑定)。

    逐成员沿用单源订阅的两条纪律:隐藏源与注册表外成员跳过(不整体 404,
    回报在 unavailable),幂等基线用 include_hidden 的原始订阅并集;
    整批单事务一次 commit(复刻 ensure_default_subscriptions 范式)。
    """
    app = _app()
    username = app.current_username(request)
    collection = source_collections_service.get_collection((collection_id or "").strip())
    if collection is None:
        raise HTTPException(status_code=404, detail="合集不存在")
    unavailable_ids = source_visibility_service.reader_unavailable_source_ids(session)
    registry_meta = _registry_source_meta()
    existing = set(app.resolve_subscribed_source_ids(session, username, include_hidden=True))
    added: List[str] = []
    already_subscribed: List[str] = []
    unavailable: List[str] = []
    for source_id in collection.source_ids:
        if source_id in unavailable_ids or source_id not in registry_meta:
            # 隐藏源不接受新订阅;注册表外成员(注册表漂移的运行时兜底)不下单。
            unavailable.append(source_id)
            continue
        if source_id in existing:
            already_subscribed.append(source_id)
            continue
        app._create_single_source_subscription(
            session, username, source_id, _friendly_source_name(source_id, registry_meta)
        )
        # 与单源一键订阅同语义:订阅即初始化未读水位(backlog 式)。
        reader_state_service.init_cursor_with_backlog(session, username=username, source_id=source_id)
        added.append(source_id)
    if added:
        session.commit()
    subscribed_ids = sorted(set(
        app.resolve_subscribed_source_ids(session, username, include_hidden=True)
    ))
    return {
        "status": "success",
        "collection_id": collection.collection_id,
        "added": added,
        "already_subscribed": already_subscribed,
        "unavailable": unavailable,
        "subscribed_source_ids": subscribed_ids,
    }


@router.delete("/collections/{collection_id}/subscribe")
def unsubscribe_collection(
    collection_id: str,
    request: Request,
    session: Session = Depends(deps.get_session),
    _mutation_guard: None = Depends(_guard_source_subscription_mutation),
):
    """取消订阅合集 = 批量退订其当前成员。

    无绑定记录的诚实推论:同属其它合集的成员也会被退订(前端确认框如实列出)。
    逐成员语义与单源退订一致:剔 filters、清空即删订阅记录、清未读水位。
    """
    app = _app()
    username = app.current_username(request)
    collection = source_collections_service.get_collection((collection_id or "").strip())
    if collection is None:
        raise HTTPException(status_code=404, detail="合集不存在")
    member_ids = set(collection.source_ids)
    removed: set[str] = set()
    records = session.exec(
        select(ReaderSubscriptionRecord).where(ReaderSubscriptionRecord.owner_username == username)
    ).all()
    for record in records:
        ids = subscription_source_ids(record)
        remaining = [sid for sid in ids if sid not in member_ids]
        if len(remaining) == len(ids):
            continue
        removed.update(set(ids) & member_ids)
        if remaining:
            try:
                filters = json.loads(record.filters_json) if record.filters_json else {}
            except (TypeError, json.JSONDecodeError):
                filters = {}
            filters.pop("source_id", None)
            filters["source_ids"] = ",".join(remaining)
            record.filters_json = json.dumps(filters or {}, ensure_ascii=False)
            record.updated_at = _now_iso()
            session.add(record)
        else:
            session.delete(record)
    # 与单源退订同语义:清全部成员的水位(未订阅成员无水位,drop 幂等无害)。
    for source_id in collection.source_ids:
        reader_state_service.drop_cursor(session, username=username, source_id=source_id)
    session.commit()
    subscribed_ids = sorted(set(
        app.resolve_subscribed_source_ids(session, username, include_hidden=True)
    ))
    return {
        "status": "success",
        "collection_id": collection.collection_id,
        "removed": sorted(removed),
        "subscribed_source_ids": subscribed_ids,
    }


# ==================== 用户自定源(v3.40) ====================
# 读者自助添加私有 RSS 源;方案 docs/archive/user-custom-rss-wave-plan.md。
# 业务在 services/user_sources.py;此处只做门控/编排(订阅动作复用 app 既有助手)。


class CustomSourceParams(BaseModel):
    url: str
    name: Optional[str] = None
    kind: Optional[Literal["article", "podcast"]] = None


class CustomSourceAiAnalysisParams(BaseModel):
    enabled: bool


def _deny_unsubscribed_user_source_article(session: Session, username: str, article) -> None:
    """用户源文章的动作级授权(检视返修 F3):分享签发/AI 翻译/问答/速读等**动作**
    要求请求者是该源订阅者——按 id 直达的只读详情维持既有豁免(id 不可枚举)。"""
    source_id = getattr(article, "source_id", "") or ""
    if user_sources_service.is_user_source(source_id) and \
            user_sources_service.unauthorized_user_source_ids(session, username, [source_id]):
        raise HTTPException(status_code=404, detail="文章不存在")


def _deny_hidden_source_article(session: Session, request: Request, article) -> None:
    """读者面显式 AI 动作的隐藏源闸(issue #69 检视 F3):非 admin 会话对隐藏源文章一律与
    「不存在」同形 404——与「读者面隐藏 = 内容交付全量排除」同口径;此前 translate / summarize /
    ask 显式档只查凭证与私有源,已知 ID 即可把隐藏源正文(本波起还有配图)送出。admin 会话
    只豁免隐藏这一层(全局契约:admin 内容权限不受隐藏影响),凭证 / 不可外送闸照常生效。"""
    if article is None:
        return
    auth_session = _app().current_auth_session(request)
    if auth_session and auth_session.get("role") == "admin":
        return
    if (getattr(article, "source_id", "") or "") in source_visibility_service.reader_unavailable_source_ids(session):
        raise HTTPException(status_code=404, detail="文章不存在")


def _deny_nonexportable_article(session: Session, article) -> None:
    """Block explicit reader-AI actions before source content reaches MaaS."""

    if article is not None and not user_sources_service.source_content_may_leave_deployment(
        session, getattr(article, "source_id", "") or ""
    ):
        raise HTTPException(status_code=403, detail="该来源含访问凭证，不能发送到 AI 服务")


def _require_user_sources_enabled(session: Session) -> None:
    """功能总闸(KV,默认开):关闭时添加/preview 403;列表/删除不挡(允许清理)。

    分离部署(检视返修 F10):reader runtime 明确不承担公网抓取,而添加/preview
    都要出网拉 feed——非 collector 运行角色一律 403(单机 all 形态不受影响)。
    """
    if not _app().runtime_collector_enabled():
        raise HTTPException(status_code=403, detail="当前部署形态不支持自助添加来源")
    if not user_sources_service.feature_enabled(session):
        raise HTTPException(status_code=403, detail="自定源功能未开放")


def _custom_source_conflict(session: Session, url: str) -> Optional[Dict[str, Any]]:
    """撞库检测的端点半边:命中隐藏系统源直接 404;命中可见系统源/既有用户源返回引导载荷。"""
    result = user_sources_service.prepare_check(session, url)
    if result.get("blocked"):
        # 与隐藏源既有口径一致的统一文案,不泄露「存在但被隐藏」这一事实。
        raise HTTPException(status_code=404, detail="该来源暂不可用")
    return result.get("existing") or None


@router.post("/custom-sources/preview")
async def preview_custom_source(
        params: CustomSourceParams, request: Request, session: Session = Depends(deps.get_session)
):
    """贴 URL → 守门校验 + 条目样例预览(不落库)。撞中系统源/既有用户源时返回引导。"""
    app = _app()
    username = app.current_username(request)
    _require_user_sources_enabled(session)
    try:
        existing = _custom_source_conflict(session, params.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if existing:
        subscribed = existing["source_id"] in set(
            app.resolve_subscribed_source_ids(session, username, include_hidden=True)
        )
        return {"status": "exists", "existing": {**existing, "subscribed": subscribed}}
    try:
        preview = await user_sources_service.fetch_feed_preview(params.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:  # noqa: BLE001 - 网络失败归一为可读文案,不透传栈
        raise HTTPException(status_code=400, detail="无法访问该地址,请检查 URL 或稍后再试")
    quota_used = len(user_sources_service.subscribed_user_source_ids(session, username))
    return {
        "status": "ok",
        **preview,
        "quota": {"used": quota_used, "max": user_sources_service.MAX_SOURCES_PER_USER},
    }


@router.post("/custom-sources")
async def create_custom_source(
        params: CustomSourceParams,
        request: Request,
        session: Session = Depends(deps.get_session),
        _mutation_guard: None = Depends(_guard_source_subscription_mutation),
):
    """添加自定源:守门 → 撞库 → 建/复用配置行 → 订阅本人 → 提交首抓后台 job。"""
    app = _app()
    username = app.current_username(request)
    _require_user_sources_enabled(session)
    try:
        existing = _custom_source_conflict(session, params.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if existing and existing.get("kind") == "system":
        # 撞中可见系统源:不建用户源,前端引导走普通订阅(该来源已收录)。
        return {"status": "exists", "existing": existing}
    preview = {"feed_title": "", "detected_kind": "article", "playable_entry_count": 0}
    if not existing:
        # 新 feed 才重跑守门(不能信任前端一定先走了 preview);顺带拿 feed_title 作默认名。
        # 既有用户源(去重共享:第二人添加同 URL)跳过网络校验,直接进复用+订阅。
        try:
            preview = await user_sources_service.fetch_feed_preview(params.url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception:  # noqa: BLE001
            raise HTTPException(status_code=400, detail="无法访问该地址,请检查 URL 或稍后再试")
    content_kind = (
        existing.get("content_kind", "article")
        if existing
        else (params.kind or preview.get("detected_kind") or "article")
    )
    playable_count = preview.get("playable_entry_count", preview.get("audio_entry_count", 0))
    if not existing and content_kind == "podcast" and not playable_count:
        raise HTTPException(status_code=400, detail="该 feed 未检测到可播放的音频条目,请改为文章源或检查地址")
    # 建行→订阅→commit 是 check-then-write 段,以 service 写锁串行化(检视返修 F7;
    # 段内全同步无 await,锁窗口极短)。prepared 的 blocked(隐藏/admin 停用的既有
    # 用户源)统一按「暂不可用」处理。
    from sqlalchemy.exc import IntegrityError

    with user_sources_service._WRITE_LOCK:  # noqa: SLF001 - 与 service 写路径同一把锁
        try:
            prepared = user_sources_service.prepare_user_source(
                session,
                username,
                params.url,
                name=(params.name or preview["feed_title"] or ""),
                content_kind=content_kind,
            )
        except user_sources_service.UserSourceQuotaError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if prepared.get("blocked"):
            raise HTTPException(status_code=404, detail="该来源暂不可用")
        source_id = prepared["source_id"]
        record = prepared["record"]
        already = source_id in set(app.resolve_subscribed_source_ids(session, username, include_hidden=True))
        if not already:
            app._create_single_source_subscription(session, username, source_id, record.name)
            reader_state_service.init_cursor_with_backlog(session, username=username, source_id=source_id)
        try:
            session.commit()
        except IntegrityError:
            # 并发同 URL 建行撞主键(锁失效的多 worker 部署兜底):幂等重读——输家的
            # 订阅随 rollback 消失,须在赢家建好的配置行上补建自己的订阅再返回
            # (三轮收口:此前直接 already=True,输家拿到 success 却没订阅上)。
            session.rollback()
            record = session.get(SourceConfigRecord, source_id)
            if record is None:
                raise HTTPException(status_code=409, detail="添加冲突,请重试")
            prepared = {"created": False}
            already = source_id in set(
                app.resolve_subscribed_source_ids(session, username, include_hidden=True)
            )
            if not already:
                app._create_single_source_subscription(session, username, source_id, record.name)
                reader_state_service.init_cursor_with_backlog(session, username=username, source_id=source_id)
                session.commit()
                already = True  # 订阅已补上;沿复用分支跳过首抓(赢家会抓)

    if already and not prepared["created"]:
        # 幂等重放(检视返修 F9):已订阅者重复 POST 相同 URL 不再触发抓取——
        # 否则可被脚本化成无限外网请求/抓取运行的放大器。
        return {
            "status": "success", "source_id": source_id, "name": record.name,
            "created": False, "first_fetch": "skipped", "saved_count": 0,
            "content_kind": user_sources_service.source_content_kind(record),
        }

    # 首抓同步等待(2026-08-28 返修:原后台 job 形态下,添加后立即点开该源列表为空,
    # 像「没文章」,刷新才出现——单 feed 首抓仅数秒,同步等完再返回,modal 的 busy 态
    # 自然覆盖,关闭浮层即一切就绪)。失败不阻断:源已建成,随定时调度重试。
    from api.routers.source_configs import build_source_fetch_params, resolve_source_fetcher_id

    fetch_params = build_source_fetch_params(record, {})
    fetcher_id = resolve_source_fetcher_id(record)
    first_fetch = "ok"
    saved_count = 0
    try:
        fetch_result = await app.run_single_fetch_as_collection(
            fetcher_id, fetch_params,
            name=f"自定源首抓: {record.name}", trigger_type="manual", run_scope="ad_hoc",
        )
        saved_count = int(fetch_result.get("saved_count")
                          or (fetch_result.get("results") or [{}])[0].get("saved_count", 0) or 0)
    except Exception:  # noqa: BLE001 - 首抓失败不还原添加,健康面/调度接手
        first_fetch = "failed"
    # 首抓与并发删除的竞态复查(codex 复检二轮):首抓在锁外执行,期间源可能被
    # remove/admin_delete 掉——配置行已不在则把刚写回的文章即刻收走(前缀隔离
    # 保证泄露面为零,此处只是不留脏数据;每日维护 GC 另有兜底)。持锁复查:
    # 防与「另一用户同 URL 重建」竞态误删刚建的新源(三轮收口)。
    with user_sources_service._WRITE_LOCK:  # noqa: SLF001
        with Session(deps.get_db_sink().engine) as check_session:
            current = user_sources_service.get_user_source(check_session, source_id)
            if current is None or current.retired_at:
                user_sources_service.dispose_user_source(check_session, source_id)
                check_session.commit()
                raise HTTPException(status_code=404, detail="该来源已被移除")
    return {
        "status": "success",
        "source_id": source_id,
        "name": record.name,
        "created": prepared["created"],
        "first_fetch": first_fetch,
        "saved_count": saved_count,
        "content_kind": user_sources_service.source_content_kind(record),
    }


@router.get("/custom-sources")
def list_custom_sources(request: Request, session: Session = Depends(deps.get_session)):
    """我的自定源(含健康摘要:暂停/失败态供前端细签)。"""
    app = _app()
    username = app.current_username(request)
    items = user_sources_service.list_user_sources(session, username=username)
    return {
        "items": items,
        "quota": {"used": len(items), "max": user_sources_service.MAX_SOURCES_PER_USER},
        "enabled": user_sources_service.feature_enabled(session),
    }


@router.put("/custom-sources/{source_id}/ai-analysis")
def update_custom_source_ai_analysis(
    source_id: str,
    params: CustomSourceAiAnalysisParams,
    request: Request,
    session: Session = Depends(deps.get_session),
):
    username = _app().current_username(request)
    try:
        record = user_sources_service.set_user_source_ai_analysis(
            session, username, source_id, params.enabled
        )
    except LookupError:
        raise HTTPException(status_code=404, detail="自定源不存在")
    except user_sources_service.UserSourceQuotaError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    return {
        "status": "success",
        "source_id": record.source_id,
        "ai_analysis_enabled": record.ai_analysis_enabled,
    }


@router.delete("/custom-sources/{source_id}")
def remove_custom_source(
    source_id: str,
    request: Request,
    session: Session = Depends(deps.get_session),
    _mutation_guard: None = Depends(_guard_source_subscription_mutation),
):
    """移除自定源:退订本人;无其他活跃订阅者时物理删除(配置行+文章)。"""
    app = _app()
    username = app.current_username(request)
    try:
        result = user_sources_service.remove_user_source(session, username, source_id)
    except LookupError:
        raise HTTPException(status_code=404, detail="自定源不存在")
    subscribed_ids = sorted(set(
        app.resolve_subscribed_source_ids(session, username, include_hidden=True)
    ))
    return {"status": "success", **result, "subscribed_source_ids": subscribed_ids}


# ==================== 阅读计量 ====================

@router.post("/articles/{article_id}/read")
def record_article_read(article_id: str, request: Request, session: Session = Depends(deps.get_session)):
    """记录一次主动阅读：读者在阅读器中打开某文章即按其来源累加阅读计量。

    前端 fire-and-forget 调用；计量绝不阻断阅读——文章不存在或写入异常都安静返回。
    """
    username = _app().current_username(request)
    article = session.get(ArticleRecord, article_id)
    if article is None:
        return {"status": "ignored"}
    source_id = article.source_id
    try:
        # 三写：逐篇已读状态 + 文章级累计阅读数（均不自 commit），由紧随的计量写入一并提交。
        reader_state_service.mark_read(session, username=username, article_id=article.id)
        article.read_count = (article.read_count or 0) + 1
        session.add(article)
        reader_activity_service.record_read(session, username=username, source_id=source_id)
    except Exception:  # noqa: BLE001 - 计量/状态失败不影响阅读
        return {"status": "ignored"}
    # 回传累计阅读数：前端就地刷新阅读窗「累计阅读 N 次」，含读者本次这一下。
    return {"status": "ok", "source_id": source_id, "read_count": article.read_count}


# ==================== 未读体系 ====================

def _set_article_read_state(article_id: str, request: Request, session: Session, *, is_read: bool):
    """单篇显式标读/标未读的公共实现：写覆盖行（不计阅读量），404 于文章不存在。"""
    username = _app().current_username(request)
    article = session.get(ArticleRecord, (article_id or "").strip())
    if article is None:
        raise HTTPException(status_code=404, detail="文章不存在")
    if is_read:
        reader_state_service.mark_read(session, username=username, article_id=article.id)
    else:
        reader_state_service.mark_unread(session, username=username, article_id=article.id)
    session.commit()
    return {"status": "success", "article_id": article.id, "is_read": is_read}


@router.post("/articles/{article_id}/mark-read")
def mark_article_read(article_id: str, request: Request, session: Session = Depends(deps.get_session)):
    """手动把单篇标为已读（显式覆盖；不同于 /read，不累计阅读计量）。"""
    return _set_article_read_state(article_id, request, session, is_read=True)


@router.post("/articles/{article_id}/mark-unread")
def mark_article_unread(article_id: str, request: Request, session: Session = Depends(deps.get_session)):
    """手动把单篇标回未读（显式覆盖：即使被水位盖过也生效，可撤销误触的已读）。"""
    return _set_article_read_state(article_id, request, session, is_read=False)


@router.get("/unread-counts")
def get_unread_counts(request: Request, session: Session = Depends(deps.get_session)):
    """当前用户各订阅源的未读数（只回 n>0 的源）+ 总数。

    对缺水位的存量订阅懒初始化为当下（升级后首访未读从 0 起算），
    故本端点也是水位体系的「挂载即校准」入口——阅读器进入即拉一次。
    """
    app = _app()
    username = app.current_username(request)
    source_ids = app.resolve_subscribed_source_ids(session, username)
    by_source = reader_state_service.unread_counts(
        session, username=username, source_ids=source_ids
    )
    return {"by_source": by_source, "total": sum(by_source.values())}


def _mark_all_read_response(app, session: Session, username: str, source_ids: List[str]):
    reader_state_service.mark_all_read(session, username=username, source_ids=source_ids)
    subscribed = app.resolve_subscribed_source_ids(session, username)
    by_source = reader_state_service.unread_counts(
        session, username=username, source_ids=subscribed
    )
    return {"status": "success", "by_source": by_source, "total": sum(by_source.values())}


def _mark_read_shape(shape: Optional[str]) -> str:
    """标读端点的 shape:未传 = 不限容器;合法值与旧别名 bulletin 归一;其余非空值 400。

    标读是写操作,把拼错的 shape 当「未传」会把全部订阅(含播客、社交)一并标读(codex R1 #9);
    只读的列表与收藏仍按 ``normalize_shape`` 宽松处理。在任何读态写入之前调用。
    """
    shape_value = normalize_shape(shape)
    if (shape or "").strip() and not shape_value:
        raise HTTPException(status_code=400, detail="shape 取值无效")
    return shape_value


@router.post("/mark-all-read")
def mark_all_read(
    request: Request,
    shape: Optional[str] = None,
    session: Session = Depends(deps.get_session),
):
    """把当前用户订阅源标为已读（推进各源水位到当下），返回更新后的未读统计。

    可选 shape=article|social|podcast:只标对应形态的源，不越容器边界。
    未传 = 全部订阅。旧值 bulletin 视同 article(issue #178);其余非法值 400,不当未传处理——
    那会把全部订阅标读。
    """
    shape_value = _mark_read_shape(shape)
    app = _app()
    username = app.current_username(request)
    source_ids = app.resolve_subscribed_source_ids(session, username)
    if shape_value:
        registry_meta = _registry_source_meta()
        source_meta = {**_configured_source_meta(session), **registry_meta}
        content_types = _primary_content_types(session, source_ids)
        source_ids = [
            sid for sid in source_ids
            if source_shape(sid, content_types.get(sid), source_meta) == shape_value
        ]
    return _mark_all_read_response(app, session, username, source_ids)


@router.post("/mark-scope-read")
def mark_scope_read(
    request: Request,
    shape: Optional[str] = None,
    interest_tag_id: Optional[int] = None,
    custom_interest_id: Optional[int] = None,
    interest_kinds: Optional[str] = None,
    session: Session = Depends(deps.get_session),
):
    """兴趣轴的「全部标读」(issue #27 五稿返修):把当前范围内**未读**的兴趣命中逐篇标已读。

    范围 = 全站可见源(隐藏源与非我订阅的私有自定源排除)∩ 兴趣命中(``interest_tag_id`` 只认关注中的
    那一枚)∩ 可选 ``shape`` 容器 ∩ 未读(订阅源按水位、无水位源按逐篇读态 + 时效下限,与列表同尺)。
    不推水位:兴趣是跨源透镜,推水位会越出读者看见的范围。按 ``MARK_SCOPE_READ_MAX`` 一批批写到写完
    (每批取最新;批次总数封顶,极端情况 ``has_more=true`` 如实回报,前端据此不谎称「已全部」),
    响应回报 ``marked`` 与更新后的订阅源未读统计(与 ``/mark-all-read`` 同形)。
    可见范围与 ``GET /api/articles`` 同尺:读者会话排除隐藏源与非我订阅的私有自定源,admin 会话不受限。
    """
    kinds = reader_interests_service.parse_interest_query(scope='only', kinds=interest_kinds,
        tag_id=interest_tag_id, custom_id=custom_interest_id)
    if 'custom' in kinds or custom_interest_id is not None:
        raise HTTPException(status_code=400, detail='自定义兴趣范围暂不支持批量标读')
    shape_value = _mark_read_shape(shape)
    app = _app()
    username = app.current_username(request)
    auth_session = app.current_auth_session(request)
    is_admin = bool(auth_session and auth_session.get("role") == "admin")
    interests = reader_interests_service.load_interest_map(session, username)
    followed_ids = list(interests.followed.keys())
    if interest_tag_id is not None:
        followed_ids = [tid for tid in followed_ids if tid == int(interest_tag_id)]
    subscribed = app.resolve_subscribed_source_ids(session, username)
    marked = 0
    has_more = False
    if followed_ids:
        query = select(ArticleRecord.id).where(
            reader_interests_service.interest_filter_condition(followed_ids)
        )
        if not is_admin:
            unavailable = source_visibility_service.reader_unavailable_source_ids(session)
            if unavailable:
                query = query.where(or_(
                    ArticleRecord.source_id.is_(None),
                    ArticleRecord.source_id.notin_(sorted(unavailable)),
                ))
            my_user_ids = sorted(
                sid for sid in app.resolve_subscribed_source_ids(session, username, include_hidden=True)
                if user_sources_service.is_user_source(sid)
            )
            query = query.where(or_(
                ArticleRecord.source_id.is_(None),
                ~ArticleRecord.source_id.startswith(user_sources_service.USER_SOURCE_PREFIX, autoescape=True),
                *([ArticleRecord.source_id.in_(my_user_ids)] if my_user_ids else []),
            ))
        if shape_value:
            query = query.where(content_shape_condition(shape_value, session))
        unread_cond = reader_state_service.unread_filter_condition(
            session, username=username, source_ids=subscribed, include_uncursored=True,
        )
        batch_query = query.where(unread_cond).order_by(ArticleRecord.fetched_date.desc()).limit(
            reader_state_service.MARK_SCOPE_READ_MAX
        )
        # 逐批写完:每批写入后这些篇已不满足未读条件,下一批自然是余下的;写满一批就再取一批
        for _ in range(reader_state_service.MARK_SCOPE_READ_MAX_BATCHES):
            ids = [row for row in session.exec(batch_query).all()]
            marked += reader_state_service.mark_ids_read(session, username=username, article_ids=ids)
            session.commit()
            if len(ids) < reader_state_service.MARK_SCOPE_READ_MAX:
                break
        else:
            has_more = session.exec(batch_query.limit(1)).first() is not None
    by_source = reader_state_service.unread_counts(session, username=username, source_ids=subscribed)
    return {
        "status": "success", "marked": marked, "has_more": has_more,
        "by_source": by_source, "total": sum(by_source.values()),
    }


@router.post("/sources/{source_id}/mark-all-read")
def mark_source_all_read(source_id: str, request: Request, session: Session = Depends(deps.get_session)):
    """把单个来源标为已读，返回更新后的未读统计。"""
    app = _app()
    username = app.current_username(request)
    source_id = (source_id or "").strip()
    if not source_id:
        raise HTTPException(status_code=400, detail="source_id 不能为空")
    return _mark_all_read_response(app, session, username, [source_id])


# ==================== 文章收藏 ====================

@router.get("/favorites")
def list_favorites(
    request: Request,
    search: Optional[str] = None,
    display_tag: Optional[str] = None,
    source_id: Optional[str] = None,
    shape: Optional[str] = None,
    skip: int = 0,
    limit: int = 100,
    include_content: bool = False,
    session: Session = Depends(deps.get_session),
):
    """当前用户的收藏文章列表，按收藏时间倒序；同时回传全部收藏 ID 集合。

    join 文章表后，已被删除文章的孤儿收藏自然被过滤掉，不出现在列表里。
    可选 shape=article|social|podcast:容器内收藏过滤器(旧值 bulletin 视同 article)。
    """
    app = _app()
    auth_session = app.current_auth_session(request)
    username = str(auth_session.get("sub", "")) if auth_session else ""
    safe_limit = min(max(int(limit), 1), 500)
    safe_skip = max(int(skip), 0)
    base = (
        select(ArticleRecord, ReaderFavoriteRecord.created_at)
        .join(ReaderFavoriteRecord, ReaderFavoriteRecord.article_id == ArticleRecord.id)
        .where(ReaderFavoriteRecord.owner_username == username)
    )
    count_query = (
        select(func.count())
        .select_from(ReaderFavoriteRecord)
        .join(ArticleRecord, ReaderFavoriteRecord.article_id == ArticleRecord.id)
        .where(ReaderFavoriteRecord.owner_username == username)
    )
    if not (auth_session and auth_session.get("role") == "admin"):
        # 与 /api/articles 同口径：管理面隐藏的源在读者收藏列表里也临时不可见
        # （收藏行保留，恢复可见即回归）。
        unavailable = source_visibility_service.reader_unavailable_source_ids(session)
        if unavailable:
            hidden_cond = or_(
                ArticleRecord.source_id.is_(None),
                ArticleRecord.source_id.notin_(sorted(unavailable)),
            )
            base = base.where(hidden_cond)
            count_query = count_query.where(hidden_cond)
        # 用户自定源(v3.40 检视返修 D1):include_content 会带正文,收藏列表也是
        # 内容出口——退订后(或经泄露 id 收藏的)未订阅用户源文章一并剔除。
        blocked_user = user_sources_service.unauthorized_user_source_ids(
            session, username, sorted(user_sources_service.user_source_ids(session))
        )
        if blocked_user:
            user_cond = or_(
                ArticleRecord.source_id.is_(None),
                ArticleRecord.source_id.notin_(blocked_user),
            )
            base = base.where(user_cond)
            count_query = count_query.where(user_cond)
    if source_id:
        base = base.where(ArticleRecord.source_id == source_id)
        count_query = count_query.where(ArticleRecord.source_id == source_id)
    shape_value = normalize_shape(shape)
    if shape_value:
        cond = content_shape_condition(shape_value, session)
        base = base.where(cond)
        count_query = count_query.where(cond)
    if search:
        # FTS5 全文检索（标题+正文）；不可用/过短时回退标题 LIKE。base 与 count 同条件。
        fts_ids = fts_search_ids(session, search)
        if fts_ids is not None:
            cond = literal_column("articles.rowid").in_(fts_ids)
        else:
            cond = ArticleRecord.title.contains(search)
        base = base.where(cond)
        count_query = count_query.where(cond)
    if display_tag:
        flexible_article_ids = article_ids_for_flexible_label(session, display_tag)
        cond = ArticleRecord.id.in_(flexible_article_ids or ["__none__"])
        base = base.where(cond)
        count_query = count_query.where(cond)
    base = base.order_by(ReaderFavoriteRecord.created_at.desc(), ArticleRecord.id.desc())
    total = int(session.exec(count_query).one() or 0)
    rows = session.exec(base.offset(safe_skip).limit(safe_limit)).all()
    records = [record for record, _ in rows]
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
            record,
            include_content=include_content,
            analysis=analyses.get(record.id),
            tags=tags.get(record.id, []),
            display_tags=display_tags.get(record.id, []),
            premium_score_threshold=premium_threshold,
            processing=processings.get(record.id),
            published_podcast_text_kinds=text_publications.get(record.id, set()),
            digest_audio=digest_audios.get(record.id),
        )
        for record in records
    ]
    favorite_ids = resolve_favorite_article_ids(session, username)
    return {
        "items": items,
        "total": total,
        "skip": safe_skip,
        "limit": safe_limit,
        "next_skip": safe_skip + len(items) if safe_skip + len(items) < total else None,
        "favorite_ids": favorite_ids,
    }


@router.post("/favorites/{article_id}")
def add_favorite(article_id: str, request: Request, session: Session = Depends(deps.get_session)):
    """收藏一篇文章（幂等）。"""
    username = _app().current_username(request)
    article_id = (article_id or "").strip()
    if not article_id:
        raise HTTPException(status_code=400, detail="article_id 不能为空")
    if session.get(ArticleRecord, article_id) is None:
        raise HTTPException(status_code=404, detail="文章不存在")
    if session.get(ReaderFavoriteRecord, (username, article_id)) is None:
        session.add(ReaderFavoriteRecord(
            owner_username=username, article_id=article_id, created_at=_now_iso()
        ))
        session.commit()
    favorite_ids = resolve_favorite_article_ids(session, username)
    return {"status": "success", "article_id": article_id, "favorited": True, "favorite_ids": favorite_ids}


@router.delete("/favorites/{article_id}")
def remove_favorite(article_id: str, request: Request, session: Session = Depends(deps.get_session)):
    """取消收藏一篇文章（幂等）。"""
    username = _app().current_username(request)
    article_id = (article_id or "").strip()
    if not article_id:
        raise HTTPException(status_code=400, detail="article_id 不能为空")
    record = session.get(ReaderFavoriteRecord, (username, article_id))
    if record is not None:
        session.delete(record)
        session.commit()
    favorite_ids = resolve_favorite_article_ids(session, username)
    return {"status": "success", "article_id": article_id, "favorited": False, "favorite_ids": favorite_ids}


# ==================== 文章分享 ====================

class ShareCreateParams(BaseModel):
    # None = 永久有效；其余取 SHARE_EXPIRY_CHOICES 中的天数档位。
    expires_in_days: Optional[int] = 7


def _serialize_share(record, *, article: Optional[ArticleRecord] = None) -> Dict[str, Any]:
    return {
        "id": record.id,
        "token": record.token,
        "article_id": record.article_id,
        "article_title": (article.title if article else "") or "",
        "created_at": record.created_at,
        "expires_at": record.expires_at,
        "revoked_at": record.revoked_at,
        "live": article_share_service.is_live(record),
        "view_count": int(record.view_count or 0),
        "last_viewed_at": record.last_viewed_at,
    }


@router.post("/articles/{article_id}/share")
def create_article_share(
    article_id: str,
    params: ShareCreateParams,
    request: Request,
    session: Session = Depends(deps.get_session),
):
    """为一篇文章签发公开分享链接（免登录只读）。明文令牌随响应返回。"""
    username = _app().current_username(request)
    if not username:
        raise HTTPException(status_code=401, detail="需要登录")
    if not article_share_service.public_share_enabled(session):
        raise HTTPException(status_code=403, detail="公开分享当前已关闭，可改用站内链接分享给同事")

    article_id = (article_id or "").strip()
    article = session.get(ArticleRecord, article_id) if article_id else None
    if article is None:
        raise HTTPException(status_code=404, detail="文章不存在")
    # 与「读者面隐藏 = 内容交付全量排除」同口径：暂不可用的源不能被摊开成公开链接。
    if article.source_id in source_visibility_service.reader_unavailable_source_ids(session):
        raise HTTPException(status_code=403, detail="该内容暂不可用，无法分享")
    if not user_sources_service.source_content_may_leave_deployment(
        session, article.source_id
    ):
        raise HTTPException(status_code=403, detail="含凭证的自定源不能创建公开分享")
    # 用户自定源(v3.40 检视返修 F3):非订阅者不得把未列目录的源内容摊开成公开链接——
    # 分享是把内容公开化的动作,授权门槛高于按 id 直达的只读详情。
    _deny_unsubscribed_user_source_article(session, username, article)

    expires_in_days = params.expires_in_days
    if expires_in_days is not None:
        expires_in_days = int(expires_in_days)
        if expires_in_days not in article_share_service.SHARE_EXPIRY_CHOICES:
            raise HTTPException(status_code=400, detail="有效期取值不合法")

    if article_share_service.count_today(session, username) >= article_share_service.DAILY_SHARE_LIMIT:
        raise HTTPException(
            status_code=429,
            detail=f"今天创建的分享链接已达 {article_share_service.DAILY_SHARE_LIMIT} 条上限，请明天再试",
        )

    record = article_share_service.create_share(
        session, article_id=article_id, username=username, expires_in_days=expires_in_days,
    )
    return _serialize_share(record, article=article)


@router.get("/shares")
def list_article_shares(
    request: Request,
    article_id: Optional[str] = None,
    session: Session = Depends(deps.get_session),
):
    """当前用户签发过的分享链接（可按文章过滤），最新在前。"""
    username = _app().current_username(request)
    records = article_share_service.list_shares(session, username, article_id=article_id)
    titles: Dict[str, ArticleRecord] = {}
    for record in records:
        if record.article_id not in titles:
            titles[record.article_id] = session.get(ArticleRecord, record.article_id)
    return {
        "items": [_serialize_share(r, article=titles.get(r.article_id)) for r in records],
        "public_share_enabled": article_share_service.public_share_enabled(session),
    }


@router.delete("/shares/{share_id}")
def revoke_article_share(share_id: int, request: Request, session: Session = Depends(deps.get_session)):
    """撤销自己签发的分享链接（幂等）；链接立即失效。"""
    username = _app().current_username(request)
    record = article_share_service.revoke_share(session, share_id, username)
    if record is None:
        raise HTTPException(status_code=404, detail="分享不存在")
    return _serialize_share(record, article=session.get(ArticleRecord, record.article_id))


# ==================== 个人聚合接口令牌 ====================

FEED_TOKEN_USAGE_WINDOW_DAYS = 30

@router.get("/feed-token")
def get_feed_token(request: Request, session: Session = Depends(deps.get_session)):
    """当前用户的个人聚合接口令牌状态（仅返回预览，不回显明文）。"""
    app = _app()
    username = app.current_username(request)
    record = session.get(ReaderFeedTokenRecord, username)
    subscribed = app.resolve_subscribed_source_ids(session, username)
    # 这枚令牌的使用情况(issue #312):最近一次调用 + 近 30 天调用次数;重新生成后从零算起。
    usage = token_usage_service.feed_token_usage(
        session, username, record.token_hash if record else None, days=FEED_TOKEN_USAGE_WINDOW_DAYS,
    )
    return {
        "exists": record is not None,
        "token_preview": record.token_preview if record else "",
        "created_at": record.created_at if record else None,
        "updated_at": record.updated_at if record else None,
        "subscribed_source_count": len(subscribed),
        "last_used_at": usage["last_used_at"],
        "usage_window_days": usage["window_days"],
        "usage_calls": usage["calls"],
    }


@router.post("/feed-token/rotate")
def rotate_feed_token(request: Request, session: Session = Depends(deps.get_session)):
    """创建或轮换当前用户的个人聚合接口令牌；明文仅在本次响应中返回一次。"""
    app = _app()
    username = app.current_username(request)
    if not username:
        raise HTTPException(status_code=401, detail="需要登录")
    token = generate_feed_token()
    now = _now_iso()
    record = session.get(ReaderFeedTokenRecord, username)
    if record is None:
        record = ReaderFeedTokenRecord(owner_username=username, created_at=now, updated_at=now)
    record.token_hash = hash_subscription_token(token)
    record.token_preview = subscription_token_preview(token)
    record.updated_at = now
    session.add(record)
    session.commit()
    return {"token": token, "token_preview": subscription_token_preview(token)}


# ==================== 内容源目录 ====================

def _source_kind_fields(source_id: str, content_type: Optional[str]) -> dict:
    kind = content_classification.source_kind_prior(
        source_id, content_type, content_classification.source_default_kinds()
    )
    return {
        "default_kind": kind,
        "default_kind_label": content_classification.item_kind_label(kind) or None,
    }


def _reader_sources_catalog(
    request: Request,
    session: Session,
):
    """读者层内容源目录：可订阅来源 = 所有已注册抓取源 ∪ 已归档来源 ∪ 已订阅来源。

    即便某个源历史产出为 0，它仍会出现在目录里，用户可提前订阅以接收其后续产出。
    """
    app = _app()
    username = app.current_username(request)
    app.ensure_default_subscriptions(username)
    registry_meta = _registry_source_meta()
    configured_meta = _configured_source_meta(session)
    source_meta = {**configured_meta, **registry_meta}
    x_user_caches = x_api_config_service.all_user_caches(session)
    rows = session.exec(
        select(
            ArticleRecord.source_id,
            ArticleRecord.content_type,
            func.count(ArticleRecord.id),
            func.max(ArticleRecord.fetched_date),
        )
        .where(ArticleRecord.source_id.isnot(None))
        .group_by(ArticleRecord.source_id, ArticleRecord.content_type)
    ).all()
    # 目录用原始订阅并集(include_hidden):被隐藏的已订阅源要以「暂不可用」形态留在
    # 源栏(订阅是读者资产,静默消失像数据丢失);检索/列表/feed 范围仍走默认减隐藏的解析。
    subscribed_ids = set(
        app.resolve_subscribed_source_ids(session, username, include_hidden=True)
    )

    # 全站各源订阅人数（按 owner 去重）：发现页选源参考。扫描全部订阅行在当前
    # 账号规模下开销可忽略；一行订阅可含多个 source_id，逐一归集。
    subscriber_owners: Dict[str, set] = {}
    for record in session.exec(
        select(ReaderSubscriptionRecord).where(ReaderSubscriptionRecord.is_active == True)  # noqa: E712
    ).all():
        # 游客保留账号的订阅是默认名单的镜像,不是谁选的——不计入「N 人订阅」(issue #213)。
        if accounts_service.is_guest_username(record.owner_username):
            continue
        for sid in subscription_source_ids(record):
            subscriber_owners.setdefault(sid, set()).add(record.owner_username or "")
    subscriber_counts = {sid: len(owners) for sid, owners in subscriber_owners.items()}

    by_source: Dict[str, Dict[str, Any]] = {}

    def _ensure_entry(source_id: str, content_type: Optional[str] = None) -> Dict[str, Any]:
        entry = by_source.get(source_id)
        if entry is None:
            meta = {**(system_source_meta(source_id) or {}), **source_meta.get(source_id, {})}
            resolved_type = content_type or meta.get("content_type") or ""
            cached_profile = x_user_caches.get(source_id, {})
            entry = {
                "source_id": source_id,
                "name": meta.get("name") or _friendly_source_name(source_id, source_meta),
                "description": meta.get("desc", ""),
                "icon": meta.get("icon", ""),
                "source_owner": meta.get("source_owner", ""),
                "source_brand": meta.get("source_brand", ""),
                "source_scope": meta.get("source_scope", ""),
                "source_channel": meta.get("source_channel", ""),
                "provenance_tier": meta.get("provenance_tier", ""),
                "base_url": meta.get("base_url", ""),
                "content_type": resolved_type,
                "category": _source_category(resolved_type),
                "shape": source_shape(source_id, resolved_type, source_meta),
                # 来源的默认内容类型(issue #178):发现页源卡用它取代原「动态」签
                **_source_kind_fields(source_id, resolved_type),
                "platform": meta.get("platform") or "",
                # 源栏优先使用 400x400 头像；同时保留原始 URL 供降级/调试。
                # 没有抓取器缓存的源(收录通道建的临时源)用源行上记下的头像(issue #262)。
                "avatar_url": cached_profile.get("author_avatar_url_large")
                or cached_profile.get("author_avatar_url")
                or configured_meta.get(source_id, {}).get("avatar_url") or "",
                "avatar_url_original": cached_profile.get("author_avatar_url")
                or configured_meta.get(source_id, {}).get("avatar_url") or "",
                "count": 0,
                "last_fetched": "",
                "subscriber_count": subscriber_counts.get(source_id, 0),
                "subscribed": source_id in subscribed_ids,
                "registered": source_id in registry_meta,
                "configured": source_id in configured_meta,
                # 来路与列出状态由服务端算好(issue #262 R4):临时源 unlisted——不进发现目录与批量
                # 订阅,条目上的来源名仍可点进源页单独订阅。
                "origin": configured_meta.get(source_id, {}).get("origin")
                or ("catalog" if source_id in registry_meta else ""),
                "listing": (
                    "unlisted"
                    if configured_meta.get(source_id, {}).get("admission_status") == "provisional"
                    else "listed"
                ),
                "_primary_count": -1,
            }
            by_source[source_id] = entry
        return entry

    # 1. 所有已注册抓取源（含历史产出为 0 者，使新源可被提前订阅）。
    #    跳过 is_template 模板源（generic_rss / generic_x_timeline 等）：它们是
    #    source-config/source-builder 的执行基座、非可订阅的具体来源，前端节点目录
    #    已按 is_template 过滤，读者订阅目录同样不应出现「通用 XXX」。
    for source_id, meta in registry_meta.items():
        if meta.get("is_template"):
            continue
        _ensure_entry(source_id)

    # 1b. 所有 SourceConfig 源：即使尚未产出，也携带正确形态进入可订阅目录。
    #     退役行(含已下线源墓碑,issue #262 R1c 起它们也有行)与已下线节点同口径:
    #     只对已订阅者保留(退订入口),不回流目录。
    retired_ids = {
        source_id for source_id, meta in configured_meta.items() if meta.get("retired")
    } | set(source_catalog_service.tombstone_ids())
    for source_id in configured_meta:
        if source_id in retired_ids and source_id not in subscribed_ids:
            continue
        _ensure_entry(source_id)

    # 1c. 日报特殊源：即使尚未生成过日报也预先出现，便于提前订阅。
    _ensure_entry(DAILY_BRIEF_SOURCE_ID, "daily_brief")

    # 2. 叠加归档文章聚合（含未注册的导入源，如 social_post）；主 content_type 取计数最高者。
    #    已下线节点（删类后仍留有历史归档）不再回流目录，除非当前用户已订阅（保留退订入口），
    #    以保持读者层订阅目录与节点管理同步。
    for source_id, content_type, count, last_fetched in rows:
        if not source_id:
            continue
        if source_id in retired_ids and source_id not in subscribed_ids:
            continue
        entry = _ensure_entry(source_id, content_type)
        entry["count"] += int(count or 0)
        if (last_fetched or "") > entry["last_fetched"]:
            entry["last_fetched"] = last_fetched or ""
        if int(count or 0) > entry["_primary_count"]:
            entry["_primary_count"] = int(count or 0)
            entry["content_type"] = content_type
            entry["category"] = _source_category(content_type)
            entry["shape"] = source_shape(source_id, content_type, source_meta)
            entry.update(_source_kind_fields(source_id, content_type))

    # 3. 已订阅但既未注册也无归档的来源也要出现，便于退订。
    for source_id in subscribed_ids:
        _ensure_entry(source_id)

    # 管理面隐藏的源:未订阅者完全不可见(发现页/目录不出现,也不可新订);已订阅者
    # 保留条目并标 hidden=True——前端呈「暂不可用」灰显形态,读者可退订也可留着等
    # 恢复(临时下架的常态结局是恢复,静默消失会像数据丢失)。内容交付(列表/未读/
    # feed/检索)仍全量排除,见 resolve_subscribed_source_ids。
    unavailable_ids = source_visibility_service.reader_unavailable_source_ids(session)
    # 用户自定源(v3.40 私有):仅订阅者可见——非订阅者的目录/发现页完全不出现
    # (添加即订阅、移除即退订,故「我的自定源」恒在 subscribed_ids 内)。
    # user_rss_ 前缀是结构性规则:主人不可考的孤儿私有源(R1c 隔离行)同样只对订阅者可见。
    all_user_source_ids = user_sources_service.user_source_ids(session) | {
        source_id for source_id in by_source if source_id.startswith("user_rss_")
    }
    sources = sorted(
        (
            {
                **{k: v for k, v in entry.items() if k != "_primary_count"},
                "hidden": entry["source_id"] in unavailable_ids,
                "user_source": entry["source_id"] in all_user_source_ids,
            }
            for entry in by_source.values()
            if (
                entry["source_id"] not in unavailable_ids
                or entry["source_id"] in subscribed_ids
            )
            and (entry["source_id"] not in all_user_source_ids or entry["source_id"] in subscribed_ids)
        ),
        key=lambda s: (s["category"], -s["count"], s["name"]),
    )
    return {
        "sources": sources,
        "subscribed_source_ids": sorted(subscribed_ids),
        "total_sources": len(sources),
    }


@router.get("/sources")
def get_reader_sources(request: Request, session: Session = Depends(deps.get_session)):
    """读者层内容源目录：可订阅来源 = 所有已注册抓取源 ∪ 已归档来源 ∪ 已订阅来源。

    即便某个源历史产出为 0，它仍会出现在目录里，用户可提前订阅以接收其后续产出。
    """
    return _reader_sources_catalog(request, session)


class BatchSourceSubscribeParams(BaseModel):
    shape: Literal["article", "podcast"]


@router.get("/sources/subscribe-batch/status")
def get_source_batch_subscription_status(request: Request):
    username = _app().current_username(request)
    active = subscription_mutations_service.status(username)
    return {
        "processing": active is not None,
        "shape": active.get("shape") if active else None,
    }


@router.post("/sources/subscribe-batch")
def subscribe_sources_by_shape(
    params: BatchSourceSubscribeParams,
    request: Request,
    session: Session = Depends(deps.get_session),
):
    """按内容形态订阅当前目录内全部来源，一次请求、一次事务。

    候选集合与发现页目录同源；隐藏源会回报在 unavailable，自定源仍遵守
    当前用户私有可见边界。已订阅源幂等跳过，新订阅与单源入口一样初始化未读积压。
    """
    app = _app()
    username = app.current_username(request)
    operation = f"batch:{params.shape}"
    if not subscription_mutations_service.begin(
        username,
        operation,
        shape=params.shape,
    ):
        raise HTTPException(status_code=409, detail="已有订阅操作正在处理中")
    try:
        catalog = _reader_sources_catalog(request, session)
        registry_meta = _registry_source_meta()
        existing = set(catalog["subscribed_source_ids"])
        added: List[str] = []
        already_subscribed: List[str] = []
        unavailable: List[str] = []

        for source in catalog["sources"]:
            if source.get("shape") != params.shape:
                continue
            source_id = source["source_id"]
            if source.get("hidden"):
                unavailable.append(source_id)
                continue
            if source.get("listing") == "unlisted":
                continue  # 临时源不进批量订阅(issue #262 D2)
            if source_id in existing:
                already_subscribed.append(source_id)
                continue
            app._create_single_source_subscription(
                session,
                username,
                source_id,
                source.get("name") or _friendly_source_name(source_id, registry_meta),
            )
            reader_state_service.init_cursor_with_backlog(
                session,
                username=username,
                source_id=source_id,
            )
            added.append(source_id)

        if added:
            session.commit()
        subscribed_ids = sorted(set(
            app.resolve_subscribed_source_ids(session, username, include_hidden=True)
        ))
        return {
            "status": "success",
            "shape": params.shape,
            "added": added,
            "already_subscribed": already_subscribed,
            "unavailable": unavailable,
            "subscribed_source_ids": subscribed_ids,
        }
    finally:
        subscription_mutations_service.finish(username, operation)


class OpmlImportParams(BaseModel):
    opml: str = ""
    dry_run: bool = True
    urls: Optional[List[str]] = None


def _reader_opml_plan(request: Request, session: Session):
    app = _app()
    username = app.current_username(request)
    # 与源栏同一份订阅并集:隐藏中的已订阅 RSS 仍导出,避免备份里静默缺一条。
    # 文件不写隐藏标记;未订阅的隐藏源不在这份名单里。
    source_ids = app.resolve_subscribed_source_ids(session, username, include_hidden=True)
    return opml_service.export_plan(session, source_ids)


@router.get("/sources/opml")
def reader_opml_summary(request: Request, session: Session = Depends(deps.get_session)):
    """当前读者可导出的 RSS 数量、无法写入 OPML 的非 RSS 订阅数,以及导出地址里带凭证的条数。"""
    plan = _reader_opml_plan(request, session)
    return JSONResponse(
        {
            "exportable_count": plan["exportable_count"],
            "skipped_count": plan["skipped_count"],
            "credentialed_count": plan["credentialed_count"],
        },
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/sources/export.opml")
def export_reader_opml(request: Request, session: Session = Depends(deps.get_session)):
    """导出当前读者订阅中的 RSS / 播客 feed。非 RSS 来源只计入跳过数,不写进文件。"""
    plan = _reader_opml_plan(request, session)
    xml = opml_service.render_opml(plan["outlines"])
    return Response(
        content=xml,
        media_type="application/xml; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="dorami-subscriptions.opml"',
            "X-Dorami-Opml-Exportable": str(plan["exportable_count"]),
            "X-Dorami-Opml-Skipped": str(plan["skipped_count"]),
            "X-Dorami-Opml-Credentialed": str(plan["credentialed_count"]),
            "Cache-Control": "private, no-store",
        },
    )


@router.post("/sources/import")
async def import_reader_opml(
    params: OpmlImportParams,
    request: Request,
    background: BackgroundTasks,
    session: Session = Depends(deps.get_session),
):
    """导入 OPML。默认 dry_run 只预览;确认后才订阅或新建自定源。"""
    app = _app()
    username = app.current_username(request)
    if not params.dry_run:
        operation = "opml-import"
        if not subscription_mutations_service.begin(username, operation):
            raise HTTPException(status_code=409, detail="已有订阅操作正在处理中")
    else:
        operation = ""
    try:
        try:
            result = await opml_service.import_subscriptions(
                session,
                username,
                params.opml,
                dry_run=params.dry_run,
                urls=params.urls,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        created_ids = result.pop("created_source_ids", [])
        if created_ids:
            background.add_task(opml_service.fetch_imported_user_sources, created_ids)
        return result
    finally:
        if operation:
            subscription_mutations_service.finish(username, operation)


# ==================== 阅读器 AI（用户面：翻译 / 问答）====================

class ReaderTranslateParams(BaseModel):
    article_id: str


class ReaderPodcastTranscriptTranslateParams(BaseModel):
    source_kind: Literal["publisher_transcript", "normalized_transcript"]


class ReaderChatTurn(BaseModel):
    role: str  # user | assistant
    content: str


class ReaderAskParams(BaseModel):
    question: str
    scope: str = "article"  # article | articles | subscription | all（后两档 v3.32；前端当前只露 article/subscription）
    article_id: Optional[str] = None
    article_ids: Optional[List[str]] = None  # scope=articles 的显式名单（≤ EXPLICIT_ARTICLES_MAX）
    history: Optional[List[ReaderChatTurn]] = None  # 多轮对话历史（纯文本问答，不含参考资料）
    ask_id: Optional[str] = None  # 可选：客户端生成的进度标识（阶段化等待态轮询用）


# ── ask 阶段进度（v3.32 阶段化等待态）──
# 进程内存字典：ask_id → {stage, detail, ts}。ask_id 由客户端生成（UUID 级随机），
# 内容只有阶段名与计数（低敏），完成即清；TTL 清扫防（客户端崩溃等）残留泄漏。
# 刻意不落库：这是单次请求内的瞬时观测面，与 daily_brief 的内存 progress 同范式。
_ASK_PROGRESS: Dict[str, Dict[str, Any]] = {}
_ASK_PROGRESS_TTL_SECONDS = 300
_ASK_PROGRESS_MAX_ENTRIES = 500


def _valid_ask_id(ask_id: Optional[str]) -> Optional[str]:
    """清洗客户端进度标识：非空、≤64、URL 安全字符集；不合法一律当没有。"""
    value = (ask_id or "").strip()
    if not value or len(value) > 64:
        return None
    if not all(c.isalnum() or c in "-_" for c in value):
        return None
    return value


def _ask_progress_update(ask_id: Optional[str], stage: str, detail: Optional[Dict[str, Any]] = None) -> None:
    """登记一个阶段。条目内**累积全量阶段历史**(stages 列表)——瞬时阶段(如 FTS
    召回前后的 search)存活可能只有几毫秒,轮询采样必然漏拍;历史由服务端权威
    累积、GET 全量返回,前端才不会把「没轮询到」误判成「没发生」。"""
    if not ask_id:
        return
    now = datetime.datetime.now().timestamp()
    if len(_ASK_PROGRESS) >= _ASK_PROGRESS_MAX_ENTRIES:
        cutoff = now - _ASK_PROGRESS_TTL_SECONDS
        for stale in [k for k, v in _ASK_PROGRESS.items() if v.get("ts", 0) < cutoff]:
            _ASK_PROGRESS.pop(stale, None)
    entry = _ASK_PROGRESS.get(ask_id) or {"stages": []}
    stages = [s for s in entry["stages"] if s.get("stage") != stage]
    stages.append({"stage": stage, "detail": detail or {}})
    _ASK_PROGRESS[ask_id] = {"stage": stage, "detail": detail or {}, "stages": stages, "ts": now}


def _require_reader_ai(request: Request):
    """校验当前账户的 AI Beta 已开启且 LLM 已配置，返回 (username, llm_config)；否则 403/401。"""
    app = _app()
    username = app.current_username(request)
    if not username:
        raise HTTPException(status_code=401, detail="需要登录")
    with Session(deps.get_db_sink().engine) as session:
        if not accounts_service.ai_beta_global_enabled(session):
            raise HTTPException(status_code=403, detail="AI 功能已临时关闭，请稍后再试")
        # 访客身份按游客保留账号授权(issue #213):其 ai_beta_enabled 即「游客 AI」开关。
        record = accounts_service.get_account_for(session, username)
        if record is None or not record.ai_beta_enabled:
            raise HTTPException(status_code=403, detail="AI 功能尚未开启，请联系管理员")
        llm_config = daily_brief_service.resolve_llm_config(session)
    if not llm_config.configured:
        raise HTTPException(status_code=403, detail="AI 服务暂未就绪")
    return username, llm_config


# 读者 AI 逐用户每日配额（常量，可调）：护住共享 LLM 预算不被单账户刷爆。
# 计数复用 AiUsageRecord.calls。translate/ask/summarize 更接近底层调用次数；
# podcast_ondemand / article_ondemand 按「发起一次新生成」记 1 次（复用 / 拒绝不扣），
# 且二者共用同一日额度池（issue #124）。
_AI_ONDEMAND_DAILY_LIMIT = 5
_AI_ONDEMAND_PURPOSES = frozenset({"podcast_ondemand", "article_ondemand"})
_AI_DAILY_CALL_LIMITS = {
    "translate": translation_jobs.DAILY_CALL_LIMIT,
    "ask": 100,
    "summarize": 50,
    # 池容量读取键；article_ondemand 走同一池，不单独加限额。
    "podcast_ondemand": _AI_ONDEMAND_DAILY_LIMIT,
}


def _enforce_ai_daily_quota(username: str, purpose: str) -> None:
    """按当日 AiUsageRecord 聚合的 calls 判该账户此用途是否超额；超则 429。

    admin 不豁免：配额护的是共享 LLM 预算/成本，与账户角色无关，统一限最简单可预期。
    点播用途（播客 + 文章）合计计入同一池。
    """
    guest = accounts_service.is_guest_visitor(username)
    if purpose in _AI_ONDEMAND_PURPOSES:
        limit = _AI_ONDEMAND_DAILY_LIMIT
        limit_key = "ondemand"
        purpose_clause = AiUsageRecord.purpose.in_(tuple(_AI_ONDEMAND_PURPOSES))
    else:
        limit = _AI_DAILY_CALL_LIMITS.get(purpose)
        limit_key = purpose
        if not limit:
            return
        purpose_clause = AiUsageRecord.purpose == purpose
    quota_day = datetime.date.today()
    today = quota_day.isoformat()
    with Session(deps.get_db_sink().engine) as session:
        if guest:
            # 游客按访客身份分别计次(issue #213):额度缺省与读者同额、运维可调,0 = 不限。
            limit = guest_access_service.guest_ai_limit(session, limit_key, limit)
            if not limit:
                return
        used = session.exec(
            select(func.coalesce(func.sum(AiUsageRecord.calls), 0)).where(
                AiUsageRecord.day == today,
                AiUsageRecord.username == username,
                purpose_clause,
            )
        ).one()
        if purpose == "translate":
            from models.db import TranslationCallRecord
            used += session.exec(select(func.count()).select_from(TranslationCallRecord).where(
                TranslationCallRecord.day == today, TranslationCallRecord.username == username,
                TranslationCallRecord.status.in_(("reserved", "unknown")),
                TranslationCallRecord.recorded == False,  # noqa: E712
            )).one()
    if int(used or 0) >= limit:
        headers = _daily_reset_headers(quota_day)
        if guest:
            raise guest_access_service.GuestQuotaExhausted(retry_after=int(headers["Retry-After"]))
        raise HTTPException(
            status_code=429, detail="今日 AI 使用次数已达上限，请明日再试", headers=headers,
        )


def _daily_reset_headers(quota_day: datetime.date, now: Optional[datetime.datetime] = None) -> Dict[str, str]:
    """读者 AI 两类日额度都按服务端本地日期(date.today())计、零点重置。429 带 Retry-After(距服务端下一个
    本地零点的秒数),客户端据此恢复入口,不必猜服务端时区(issue #84 检视:浏览器按本地日期恢复会在跨时区
    或零点前后晚到的回包上多锁近一天)。

    恢复点绑定**判额度时用的日期** quota_day,不在查询后重新取日期:查询恰好跨过零点时,旧日的拒绝不能配上
    新一天的恢复时刻;恢复点已过就给 1 秒,客户端马上重试、按新日重判(检视终审)。"""
    now = now or datetime.datetime.now()
    reset = datetime.datetime.combine(quota_day + datetime.timedelta(days=1), datetime.time.min)
    return {"Retry-After": str(max(1, int((reset - now).total_seconds()) + 1))}


def _enforce_ai_cost_gates(username: str, purpose: str) -> None:
    """成本准入两闸(v3.43.2 codex 交叉检视 M02):全站日 token 预算 + 逐用户日配额。

    与授权检查(_require_reader_ai)分离——授权在请求入口判,成本闸只在**即将发起
    真实 LLM 调用**时判:translate/summarize 经 service 的 pre_llm_check 回调在
    缓存未命中后执行(缓存命中零成本,不该被 429 拦),ask 无缓存、端点内直接调用。
    注:check 与计量落库之间存在并发窗口,当前限额语义是**软上限**(恶意并发可
    短暂超出;原子预留-核销的硬上限记 backlog,重构面大而内网收益低)。
    """
    # 先记下日期再查预算:预算函数内部取的日期只会等于或晚于它,恢复点只会偏早、不会多锁一天
    quota_day = datetime.date.today()
    with Session(deps.get_db_sink().engine) as session:
        # 全局日 token 预算(v3.34):与逐用户日调用限额互补,护全站总成本
        # (多账户/IM bot 代答渠道的放大器)。0=不限;超限当日全员 429,次日自复。
        if accounts_service.reader_ai_budget_exhausted(session):
            raise HTTPException(
                status_code=429, detail="今日 AI 用量已达全站上限，请明日再试",
                headers=_daily_reset_headers(quota_day),
            )
    _enforce_ai_daily_quota(username, purpose)


@router.post("/ai/translate")
async def reader_ai_translate(params: ReaderTranslateParams, request: Request):
    """把指定文章正文译为简体中文（结果缓存复用）。"""
    username, llm_config = _require_reader_ai(request)
    db_sink = deps.get_db_sink()
    with Session(db_sink.engine) as session:
        article = session.get(ArticleRecord, params.article_id)
        _deny_hidden_source_article(session, request, article)
        _deny_unsubscribed_user_source_article(session, username, article)
        _deny_nonexportable_article(session, article)
        # Compatibility for existing short-text callers; all reader UI requests
        # use the durable endpoint. Long requests must never wait on a proxy.
        background = article is not None and len(article.content or "") > reader_ai_service._TRANSLATE_SEGMENT_CHARS
    if background:
        return await reader_translation_start(params, request)
    try:
        result = await reader_ai_service.translate_article(
            db_sink, params.article_id, llm_config,
            UsageMeta(purpose="translate", username=username),
            pre_llm_check=lambda: _enforce_ai_cost_gates(username, "translate"),
        )
    except reader_ai_service.ReaderAIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=f"翻译失败：{exc}")
    with Session(db_sink.engine) as session:
        accounts_service.record_ai_usage(session, username, "translate")
    return {"status": "success", **result}


@router.post("/ai/social/{article_id}/translate")
async def reader_ai_translate_social(article_id: str, request: Request):
    """把一条推文（主推 + 引用推）译为简体中文（issue #84，结果缓存复用）。

    门控、隐藏源 / 私有源 / 不可外送拒绝口径与 /ai/translate 相同；额度计入 translate 用途，
    只在缓存未命中、即将调用模型时判。返回 {text, quoted, cached}，不需要翻译的一侧为 null。
    """
    username, llm_config = _require_reader_ai(request)
    db_sink = deps.get_db_sink()
    with Session(db_sink.engine) as session:
        article = session.get(ArticleRecord, article_id)
        _deny_hidden_source_article(session, request, article)
        _deny_unsubscribed_user_source_article(session, username, article)
        _deny_nonexportable_article(session, article)
    try:
        result = await reader_ai_service.translate_social_post(
            db_sink, article_id, llm_config,
            UsageMeta(purpose="translate", username=username),
            pre_llm_check=lambda: _enforce_ai_cost_gates(username, "translate"),
        )
    except reader_ai_service.ReaderAIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=f"翻译失败：{exc}")
    with Session(db_sink.engine) as session:
        accounts_service.record_ai_usage(session, username, "translate")
    return {"status": "success", **result}


async def _translation_call(fn, *args):
    try:
        return await asyncio.to_thread(fn, deps.get_db_sink().engine, *args)
    except translation_jobs.GuestQuotaError:
        headers = _daily_reset_headers(datetime.date.today())
        raise guest_access_service.GuestQuotaExhausted(retry_after=int(headers["Retry-After"]))
    except reader_ai_service.ReaderAIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@router.post("/ai/translation-jobs")
async def reader_translation_start(params: ReaderTranslateParams, request: Request):
    username, _ = _require_reader_ai(request)
    result = await _translation_call(translation_jobs.request, username, params.article_id)
    return JSONResponse(result, status_code=200 if result["status"] == "succeeded" else 202)


@router.get("/ai/translation-jobs")
async def reader_translation_status(article_id: str, request: Request, preview_cursor: str | None = None):
    username, _ = _require_reader_ai(request)
    return await _translation_call(translation_jobs.status, username, article_id, preview_cursor)


@router.get("/ai/translation-jobs/events")
async def reader_translation_events(article_id: str, request: Request, preview_cursor: str | None = None):
    username, _ = _require_reader_ai(request)
    engine = deps.get_db_sink().engine
    cursor = request.headers.get("last-event-id") or preview_cursor
    # Validate before sending SSE headers, so denied requests retain their HTTP
    # status and the existing guest quota/login behaviour.
    await _translation_call(translation_jobs.status, username, article_id, cursor)

    async def stream():
        nonlocal cursor
        async with translation_updates.watch(engine, article_id) as changed:
            while True:
                if await request.is_disconnected():
                    break
                changed.clear()
                try:
                    # An SSE connection outlives a normal HTTP request. Bypass
                    # request.state's cached identity on *every* snapshot so
                    # password/epoch changes and token expiry revoke the stream.
                    app = _app()
                    auth = await asyncio.to_thread(app.read_auth_token, request.cookies.get(app.AUTH_COOKIE_NAME))
                    if not auth or auth.get("sub") != username:
                        raise HTTPException(status_code=401, detail="登录状态已失效")
                    request.state.dorami_auth_session = auth
                    _require_reader_ai(request)
                    data = await _translation_call(translation_jobs.status, username, article_id, cursor)
                except HTTPException as exc:
                    yield "event: error\ndata: " + json.dumps({"status": exc.status_code}) + "\n\n"
                    break
                preview = data.get("preview")
                if preview:
                    cursor = preview["cursor"]
                event_id = f"id: {cursor}\n" if cursor else ""
                yield event_id + "event: snapshot\ndata: " + json.dumps(data, ensure_ascii=False) + "\n\n"
                if data["status"] not in {"queued", "running"}:
                    break
                try:
                    await asyncio.wait_for(changed.wait(), timeout=translation_jobs.POLL_SECONDS)
                except asyncio.TimeoutError:
                    pass
    return StreamingResponse(stream(), media_type="text/event-stream", headers={
        "Cache-Control": "no-store", "X-Accel-Buffering": "no",
    })


@router.post("/ai/translation-jobs/{job_id}/resume")
async def reader_translation_resume(job_id: str, request: Request):
    username, _ = _require_reader_ai(request)
    result = await _translation_call(translation_jobs.resume, username, job_id)
    return JSONResponse(result, status_code=200 if result["status"] == "succeeded" else 202)


@router.post("/ai/translation-jobs/{job_id}/cancel")
async def reader_translation_cancel(job_id: str, request: Request):
    username = _app().current_username(request)
    if not username:
        raise HTTPException(status_code=401, detail="需要登录")
    return await _translation_call(translation_jobs.cancel, username, job_id)


@router.post("/ai/podcasts/{episode_id}/translate-transcript")
async def reader_ai_translate_podcast_transcript(
    episode_id: str,
    params: ReaderPodcastTranscriptTranslateParams,
    request: Request,
):
    """Translate one published Podcast transcript into ``transcript_zh``."""

    username, llm_config = _require_reader_ai(request)
    app = _app()
    db_sink = deps.get_db_sink()
    with Session(db_sink.engine) as session:
        episode = session.get(ArticleRecord, episode_id)
        if episode is None or episode.content_type != "podcast_episode":
            raise HTTPException(status_code=404, detail="播客单集不存在")
        if episode.source_id in source_visibility_service.reader_unavailable_source_ids(
            session
        ):
            raise HTTPException(status_code=404, detail="播客单集不存在")
        _deny_unsubscribed_user_source_article(session, username, episode)
        _deny_nonexportable_article(session, episode)
    try:
        _artifact, cached = (
            await podcast_transcript_translation_service.translate_transcript(
                db_sink.engine,
                episode_id=episode_id,
                source_kind=params.source_kind,
                config=app.settings.podcast,
                llm_config=llm_config,
                usage_meta=UsageMeta(purpose="translate", username=username),
                # 正式读者有意不设日额度与全站预算(一篇逐字稿的多段调用算一次阅读动作,见
                # test_reader_ai 两条用例);免登录访客不享受这一豁免(issue #213 检视 F1):
                # 缓存未命中、即将调模型时按访客的 translate 日额度计一次 + 全站日 token 预算。
                pre_llm_check=(
                    (lambda: _enforce_ai_cost_gates(username, "translate"))
                    if accounts_service.is_guest_visitor(username) else None
                ),
            )
        )
    except podcast_transcript_translation_service.PodcastTranscriptTranslationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=f"逐字稿翻译失败：{exc}")

    with Session(db_sink.engine) as session:
        accounts_service.record_ai_usage(session, username, "translate")
    cursor_secret = app.settings.podcast.reader_cursor_secret or hmac.new(
        AUTH_SECRET.encode("utf-8"),
        b"dorami-podcast-reader-cursor-v1",
        hashlib.sha256,
    ).hexdigest()
    with Session(db_sink.engine) as session:
        result = podcast_text_reader_service.read_episode_texts(
            session,
            episode_id=episode_id,
            username=username,
            config=app.settings.podcast,
            cursor_secret=cursor_secret,
            kind="transcript_zh",
        )
    if not result["items"]:
        raise HTTPException(status_code=500, detail="逐字稿译文已生成但读取失败")
    return {
        "status": "success",
        "kind": "transcript_zh",
        "item": result["items"][0],
        "cached": cached,
    }


def _require_ondemand_enabled() -> None:
    """点播总闸(issue #137)：关闭时两条链路一并谢绝。

    前端同步收入口（runtime 能力位），这里是端点侧防守——旧页面、直调、
    开关在页面打开后被关掉，三种情形都落到这里。
    """
    with Session(deps.get_db_sink().engine) as session:
        if not reader_ondemand_service.feature_enabled(session):
            raise HTTPException(
                status_code=403,
                detail=reader_ondemand_service.FEATURE_DISABLED_MESSAGE,
            )


@router.post("/ai/podcasts/{episode_id}/ondemand")
async def reader_ai_podcast_ondemand(episode_id: str, request: Request):
    """读者点播精品导读音频：复用强制 TTS 流水线，跳过优质分门槛。

    总闸关闭时直接 403，不评估、不扣额度。
    资格：必须已有全文终评；无终评且非进行中 → 评分过低文案。
    本部署未授权播客点播阶段时返回「当前部署未开启播客点播」，不向读者列出阶段名。
    配额：仅「真正新开一次生成」扣 1（日限额 5）；复用已有/进行中不扣。
    顺序：总闸 → 只读评估 → 成本闸 → 再落库调度 → 成功后记账。
    """

    username, _llm_config = _require_reader_ai(request)
    _require_ondemand_enabled()
    app = _app()
    db_sink = deps.get_db_sink()
    with Session(db_sink.engine) as session:
        episode = session.get(ArticleRecord, episode_id)
        if episode is None or episode.content_type != "podcast_episode":
            raise HTTPException(status_code=404, detail="播客单集不存在")
        if episode.source_id in source_visibility_service.reader_unavailable_source_ids(
            session
        ):
            raise HTTPException(status_code=404, detail="播客单集不存在")
        _deny_unsubscribed_user_source_article(session, username, episode)
        _deny_nonexportable_article(session, episode)

    try:
        evaluated = (
            podcast_premium_guide_service.evaluate_reader_ondemand_premium_guide(
                db_sink.engine,
                episode_id=episode_id,
                config=app.settings.podcast,
                actor=username,
            )
        )
    except podcast_premium_guide_service.PremiumGuideForceError as exc:
        return _reader_podcast_guide_error(exc)

    if evaluated["outcome"] in {"ready", "in_progress"}:
        return {
            "status": "success",
            "episode_id": episode_id,
            "outcome": evaluated["outcome"],
            "guide_status": evaluated["status"],
            "charged": False,
            "started": False,
        }

    # 仅「需要新开生成」才走成本闸；过闸后再落库，避免拒配额却留下排队痕迹。
    _enforce_ai_cost_gates(username, "podcast_ondemand")

    idempotency_key = f"reader-ondemand:{username}:{episode_id}:{uuid.uuid4().hex}"
    try:
        scheduled = app.schedule_forced_podcast_premium_guide(
            episode_id,
            idempotency_key=idempotency_key,
            reason=podcast_premium_guide_service.READER_ONDEMAND_REASON,
            actor=username,
        )
    except podcast_premium_guide_service.PremiumGuideForceError as exc:
        # 并发下另一请求已入队/已就绪：软复用，不扣配额。
        if exc.code == "podcast_force_tts_in_progress":
            return {
                "status": "success",
                "episode_id": episode_id,
                "outcome": "in_progress",
                "guide_status": "queued",
                "charged": False,
                "started": False,
            }
        if exc.code == "podcast_force_tts_already_ready":
            return {
                "status": "success",
                "episode_id": episode_id,
                "outcome": "ready",
                "guide_status": "ready",
                "charged": False,
                "started": False,
            }
        return _reader_podcast_guide_error(exc)

    with Session(db_sink.engine) as session:
        ai_usage_service.record_usage(
            session,
            username=username,
            purpose="podcast_ondemand",
            model="ondemand",
            usage={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        )
        accounts_service.record_ai_usage(session, username, "podcast_ondemand")

    return {
        "status": "success",
        "episode_id": episode_id,
        "outcome": "queued",
        "guide_status": scheduled.get("status") or "queued",
        "charged": True,
        "started": bool(scheduled.get("started")),
    }


@router.post("/ai/articles/{article_id}/ondemand")
async def reader_ai_article_ondemand(article_id: str, request: Request):
    """读者点播文章精简旁白音频：无新闻价值分门槛，有正文即可。

    总闸关闭时直接 403，不评估、不扣额度。
    配额：与播客点播共用日额度池；仅「真正新开一次生成」扣 1；复用已有/进行中不扣。
    顺序：总闸 → 只读评估 → 成本闸 → 再落库调度 → 成功后记账。
    """

    username, _llm_config = _require_reader_ai(request)
    _require_ondemand_enabled()
    app = _app()
    db_sink = deps.get_db_sink()
    with Session(db_sink.engine) as session:
        article = session.get(ArticleRecord, article_id)
        if article is None or article.content_type == "podcast_episode":
            raise HTTPException(status_code=404, detail="文章不存在")
        _deny_hidden_source_article(session, request, article)
        _deny_unsubscribed_user_source_article(session, username, article)
        _deny_nonexportable_article(session, article)

    try:
        evaluated = article_listen_guide_service.evaluate_reader_ondemand(
            db_sink.engine,
            article_id=article_id,
            actor=username,
        )
    except article_listen_guide_service.ArticleListenError as exc:
        return JSONResponse(
            {"code": exc.code, "message": exc.message},
            status_code=exc.status_code,
            headers={"Cache-Control": "private, no-store", "Vary": "Cookie"},
        )

    if evaluated["outcome"] in {"ready", "in_progress"}:
        return {
            "status": "success",
            "article_id": article_id,
            "outcome": evaluated["outcome"],
            "guide_status": evaluated["status"],
            "charged": False,
            "started": False,
        }

    _enforce_ai_cost_gates(username, "article_ondemand")

    try:
        scheduled = app.schedule_article_listen_guide(article_id, actor=username)
    except article_listen_guide_service.ArticleListenError as exc:
        return JSONResponse(
            {"code": exc.code, "message": exc.message},
            status_code=exc.status_code,
            headers={"Cache-Control": "private, no-store", "Vary": "Cookie"},
        )

    if scheduled.get("outcome") in {"ready", "in_progress"} and not scheduled.get(
        "started"
    ):
        return {
            "status": "success",
            "article_id": article_id,
            "outcome": scheduled["outcome"],
            "guide_status": scheduled.get("status") or scheduled["outcome"],
            "charged": False,
            "started": False,
        }

    with Session(db_sink.engine) as session:
        ai_usage_service.record_usage(
            session,
            username=username,
            purpose="article_ondemand",
            model="ondemand",
            usage={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        )
        accounts_service.record_ai_usage(session, username, "article_ondemand")

    return {
        "status": "success",
        "article_id": article_id,
        "outcome": scheduled.get("outcome") or "queued",
        "guide_status": scheduled.get("status") or "queued",
        "charged": True,
        "started": bool(scheduled.get("started")),
    }


@router.get("/articles/{article_id}/listen-audio")
def reader_article_listen_audio(article_id: str, request: Request):
    """已就绪的文章点播旁白音频（本地 CAS）。"""

    username = _app().current_username(request)
    if not username:
        raise HTTPException(status_code=401, detail="未登录")
    app = _app()
    db_sink = deps.get_db_sink()
    with Session(db_sink.engine) as session:
        article = session.get(ArticleRecord, article_id)
        if article is None or article.content_type == "podcast_episode":
            raise HTTPException(status_code=404, detail="音频不存在")
        _deny_hidden_source_article(session, request, article)
        _deny_unsubscribed_user_source_article(session, username, article)
        _deny_nonexportable_article(session, article)

    resolved = article_listen_guide_service.audio_file_for_article(
        db_sink.engine, app.article_listen_store, article_id
    )
    if resolved is None:
        raise HTTPException(status_code=404, detail="音频不存在")
    path, mime, _guide = resolved
    return FileResponse(
        path,
        media_type=mime or "audio/mpeg",
        headers={
            "Cache-Control": "private, max-age=3600",
            "X-Content-Type-Options": "nosniff",
            "Accept-Ranges": "bytes",
        },
    )


@router.post("/ai/summarize")
async def reader_ai_summarize(params: ReaderTranslateParams, request: Request):
    """为指定文章生成中文要点摘要（结果缓存复用；入参形状与 translate 相同）。"""
    username, llm_config = _require_reader_ai(request)
    db_sink = deps.get_db_sink()
    with Session(db_sink.engine) as session:
        article = session.get(ArticleRecord, params.article_id)
        _deny_hidden_source_article(session, request, article)
        _deny_unsubscribed_user_source_article(session, username, article)
        _deny_nonexportable_article(session, article)
    try:
        result = await reader_ai_service.summarize_article(
            db_sink, params.article_id, llm_config,
            UsageMeta(purpose="summarize", username=username),
            pre_llm_check=lambda: _enforce_ai_cost_gates(username, "summarize"),
        )
    except reader_ai_service.ReaderAIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=f"摘要生成失败：{exc}")
    with Session(db_sink.engine) as session:
        accounts_service.record_ai_usage(session, username, "summarize")
    return {"status": "success", **result}


@router.get("/ai/ask/progress")
async def reader_ai_ask_progress(request: Request, ask_id: str = ""):
    """ask 请求的阶段进度（阶段化等待态轮询）。未知/已完成的 ask_id 返回 stage=None。"""
    app = _app()
    if not app.current_username(request):
        raise HTTPException(status_code=401, detail="需要登录")
    entry = _ASK_PROGRESS.get(_valid_ask_id(ask_id) or "")
    if not entry:
        return {"stage": None, "detail": {}, "stages": []}
    return {"stage": entry["stage"], "detail": entry["detail"], "stages": entry.get("stages", [])}


@router.post("/ai/ask")
async def reader_ai_ask(params: ReaderAskParams, request: Request):
    """基于指定文章名单或检索圈定的文章回答提问（v3.32 四档 scope）。

    上下文组装（graceful degrade）：
      - scope=article / articles：显式名单直取正文（零检索依赖，article 是 n=1 特例）；
      - scope=subscription / all：「LLM 计划检索 + FTS5」两段式（services/reader_search，
        v3.30 检索扶正波）——规划→FTS 召回→选篇→全文注入，降级链在管线内部自持
        （规划失败→原词检索→零命中→时序窗口）；两档只差检索域（订阅并集 vs 全库
        可见源，后者与发现页预览同口径，隐藏源照旧排除）。
    响应 sources 与上下文编号 [n] 同源同序（行内引用锚，见 reader_ai 核心层）。
    """
    app = _app()
    username, llm_config = _require_reader_ai(request)
    _enforce_ai_cost_gates(username, "ask")  # ask 无缓存,成本闸在端点直接前置
    db_sink = deps.get_db_sink()
    scope = params.scope if params.scope in ("article", "articles", "subscription", "all") else "article"
    ask_id = _valid_ask_id(params.ask_id)
    from services.qa_contract import QAState
    from services.qa_evidence import fingerprint
    from services import qa_diagnostics

    if not params.question.strip():
        raise HTTPException(status_code=400, detail="请输入你的问题")
    qa_state = QAState(params.question)

    # 用户源文章的动作级授权(检视返修 F3):显式名单档把正文送入外部 LLM,
    # 非订阅者的私有源文章按不存在处理(subscription/all 档的检索域天然不含)。
    if scope in ("article", "articles"):
        explicit_ids = [params.article_id] if scope == "article" else list(params.article_ids or [])
        with Session(db_sink.engine) as session:
            for aid in explicit_ids:
                if aid:
                    article = session.get(ArticleRecord, aid)
                    _deny_hidden_source_article(session, request, article)
                    _deny_unsubscribed_user_source_article(session, username, article)
                    _deny_nonexportable_article(session, article)

    # 上下文组装下沉到 reader_ai.assemble_reader_context；此处注入检索闭包
    # （承载鉴权作用域与 LLM 配置），使组装逻辑与 HTTP 请求解耦、可独立单测（D11）。
    # 检索的规划/选篇两次 LLM 调用计费归因并入 ask。
    def _current_source_ids():
        with Session(db_sink.engine) as session:
            if scope == "all":
                source_ids = app.resolve_all_visible_source_ids(session)
            else:
                source_ids = app.resolve_subscribed_source_ids(session, username)
            return user_sources_service.external_ai_allowed_source_ids(
                session, source_ids
            )

    def _validate_sources(sources):
        from services import podcast_qa

        allowed = set(_current_source_ids()) if scope in ("subscription", "all") else None
        with Session(db_sink.engine) as session:
            for source in sources:
                article = session.get(ArticleRecord, source.get("id"))
                if article is None:
                    raise HTTPException(status_code=409, detail="参考资料已更新，请重新提问")
                _deny_hidden_source_article(session, request, article)
                _deny_unsubscribed_user_source_article(session, username, article)
                _deny_nonexportable_article(session, article)
                if allowed is not None and article.source_id not in allowed:
                    raise HTTPException(status_code=409, detail="可阅读范围已更新，请重新提问")
        if len(podcast_qa.revalidate_records(db_sink.engine, sources)) != len(sources):
            raise HTTPException(status_code=409, detail="播客逐字稿已更新，请重新提问")

    async def _search_fetch(question: str, user: str):
        source_ids = _current_source_ids()
        return await reader_search_service.subscription_context(
            question,
            engine=db_sink.engine,
            source_ids=source_ids,
            llm_config=llm_config,
            usage_meta=UsageMeta(purpose="ask", username=username),
            progress=lambda stage, detail=None: _ask_progress_update(ask_id, stage, detail),
            # 检索说明的语料称呼跟档位走:all 的语料不归属提问者,不能说成「订阅」
            # (IM 机器人等代答渠道即 all 档,v3.33.2)。
            corpus_label="哆啦美收录内容" if scope == "all" else "读者订阅内容",
            # 与作答侧同一份多轮历史:规划器据此还原追问/指代(v3.34)。
            history=params.history,
            source_ids_fetch=_current_source_ids,
            qa_state=qa_state,
        )

    try:
        try:
            context, sources = await reader_ai_service.assemble_reader_context(
                scope=scope,
                question=params.question,
                article_id=params.article_id,
                article_ids=params.article_ids,
                username=username,
                db_sink=db_sink,
                search_fetch=_search_fetch,
                # 显式篇目的配图识别(issue #69):缺则识,归属提问读者(只作成本可见,不限额)
                llm_config=llm_config,
                usage_meta=UsageMeta(purpose="image_insight", username=username),
                history=params.history,
                qa_state=qa_state,
            )
        except reader_ai_service.ReaderAIError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc))

        _ask_progress_update(ask_id, "answer", {"articles": len(sources)})
        qa_state.stages["injected"] = len(sources)
        # 内部控制位只在服务端用一次,对外 sources 形状与 main 一致(读者面无「配图已识别」标记)
        with_image_notes = reader_ai_service.sources_have_image_notes(sources)
        sources = reader_ai_service.public_sources(sources)
        _validate_sources(sources)
        source_snapshot = fingerprint([qa_state.sources, sources])
        answer_mode = "answer"
        history = [{"role": t.role, "content": t.content} for t in (params.history or [])]
        try:
            answer = await reader_ai_service.answer_question(
                params.question, context, scope=scope, llm_config=llm_config, history=history,
                usage_meta=UsageMeta(purpose="ask", username=username),
                # 图片说明使用边界只在上下文真的带了说明时追加(sources 的显式布尔元数据,不嗅探正文)
                with_image_notes=with_image_notes,
                qa_state=qa_state, source_count=len(sources),
            )
            _validate_sources(sources)
            qa_state.outcome = "returned"
            if any(part["status"] != "answered" for part in qa_state.checked_parts):
                answer_mode = "partial"
        except (reader_ai_service.ReaderAIError, LLMError) as exc:
            qa_state.outcome = getattr(exc, "code", type(exc).__name__)
            if isinstance(exc, reader_ai_service.ReaderAIError) and exc.status_code != 502:
                raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
            # Keep the model failure visible in diagnostics. Only independently
            # authorized sources survive; no part of the rejected draft is used.
            if (not sources or qa_state.intent == "chat"
                    or qa_state.outcome in ("qa_catalog_changed", "qa_source_invalid")
                    or fingerprint([qa_state.sources, sources]) != source_snapshot):
                raise HTTPException(status_code=502, detail="本次回答未能完整生成或确认依据，请稍后重试") from exc
            _validate_sources(sources)  # revocation/update still blocks ALL content
            answer_mode = "references_only"
            answer = "这次未能生成可用的回答。你可以先查看下方参考资料，或稍后重新提问。"
        qa_state.stages["delivery"] = answer_mode
    finally:
        if qa_state.outcome == "in_progress":
            qa_state.outcome = "not_returned"
        qa_diagnostics.record(qa_state)
        if ask_id:
            _ASK_PROGRESS.pop(ask_id, None)
    # Provider token usage is already recorded, including failed generations.
    # A sources-only fallback does not consume a completed-answer daily quota.
    if answer_mode != "references_only":
        with Session(db_sink.engine) as session:
            accounts_service.record_ai_usage(session, username, "ask")
    from services.qa_reference import reference_sources, refinement_questions
    sources = reference_sources(sources, qa_state, secret=AUTH_SECRET,
                                accepted=answer_mode != "references_only")
    return {"status": "references_only" if answer_mode == "references_only" else "success",
            "answer_mode": answer_mode, "answer": answer, "sources": sources, "scope": scope,
            "refinement_questions": refinement_questions(qa_state, answer_mode),
            "trace_id": qa_state.trace_id}
