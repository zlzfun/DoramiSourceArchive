# /src/api/app.py

import asyncio
import importlib
import json
import logging
import re
import uuid
import datetime
from dataclasses import dataclass, field
import base64
import hashlib
import hmac
import threading
import time
import httpx
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI, HTTPException, Response, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, StrictBool
from typing import Optional, List, Dict, Any, Callable
from sqlmodel import Session, select
from sqlalchemy import delete
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.schedulers.base import STATE_STOPPED
from apscheduler.triggers.cron import CronTrigger
from services.cron_expr import parse_cron_expr

from storage.impl.db_storage import DatabaseStorage
from pipeline.core import DataPipeline
from models.db import (
    ArticleAnalysisRecord,
    ArticleRecord,
    CollectionJobRecord,
    CollectionJobRunRecord,
    FetchRunRecord,
    JobRecord,
    ReaderSubscriptionRecord,
    SourceConfigRecord,
    SourceStateRecord,
    TagRetagJobRecord,
    AppSettingRecord,
    UserRecord,
)

# 引入动态抓取器注册中心
from fetchers.registry import fetcher_registry
from api.skill_router import router as skill_router
from version import __version__, build_info
from api.security_checks import enforce_security_config
from api.textutils import _now_iso, _json_dumps
from api.tokens import (
    AUTH_SECRET,
    normalize_delivery_policy,
    generate_subscription_token,
    hash_subscription_token,
    subscription_token_preview,
)
from api.feed_service import (
    resolve_subscribed_source_ids,
    resolve_all_visible_source_ids,  # noqa: F401 -- router compatibility export
    resolve_subscription_sources_by_token,
)
from api.articles_view import apply_article_query_filters  # noqa: F401 -- compatibility export
from api.sources import (
    DAILY_BRIEF_SOURCE_ID,  # noqa: F401 -- compatibility export
    system_source_name,
    _registry_source_meta,
    _friendly_source_name,
    subscription_source_ids,
)
from api.routers import accounts as accounts_router
from api.routers import admin as admin_router
from api.routers import daily_brief as daily_brief_router
from api.routers import generation_flows as generation_flows_router
from api.routers import reader as reader_router
from api.routers import ingest as ingest_router
from api.routers import ingest_push as ingest_push_router
from api.routers import subscriptions as subscriptions_router
from api.routers import interests as interests_router
from api.routers import personal_briefs as personal_briefs_router
from api.routers import admin_reader_briefs as admin_reader_briefs_router
from api.routers import taxonomy as taxonomy_router
from api.routers import taxonomy_review as taxonomy_review_router
from api.routers import analysis_ops as analysis_ops_router
from api.routers import articles as articles_router
from api.routers.articles import _maybe_rewind_daily_brief_cursor  # noqa: F401 -- compatibility export
from api.collection_planning import build_collection_job_items
from api.routers import monitoring as monitoring_router
from api.routers import x_api as x_api_router
from api.routers import source_configs as source_configs_router
from api.routers.source_configs import (
    serialize_source_config,  # noqa: F401 -- compatibility export
    resolve_source_fetcher_id,  # noqa: F401 -- compatibility export
    build_source_fetch_params,  # noqa: F401 -- compatibility export
)
from api.routers import archive_sync as archive_sync_router
from api.routers.archive_sync import (
    _canonical_json,  # noqa: F401 -- compatibility export
    archive_sync_line,  # noqa: F401 -- compatibility export
    archive_manifest_line,  # noqa: F401 -- compatibility export
    import_archive_sync_jsonl,  # noqa: F401 -- compatibility export
)
from api.routers import collection as collection_router
from api.routers import fetchers as fetchers_router
from api.routers import stats as stats_router
from api.routers import media as media_router
from api.routers import podcasts as podcasts_router
from api.routers import podcast_processing as podcast_processing_router
from api.routers import feedback as feedback_router
from api.routers import announcements as announcements_router
from api.routers import remote_sync as remote_sync_router
from api.routers import share as share_router
from api.routers import events as events_router
from services import daily_brief as daily_brief_service
from services import generation_flows as generation_flows_service
from services import image_insights as image_insights_service
from services import remote_sync as remote_sync_service
from services import sync_consumer_policy
from services import accounts as accounts_service
from services import guest_access as guest_access_service
from api import guest_policy
from services import auth_policy
from services import admin_audit as admin_audit_service
from services import source_catalog as source_catalog_service
from services import source_rows as source_rows_service
from services.collection_nodes import PODCAST_SOURCE_TYPES, resolve_collection_node
from services import reader_state as reader_state_service
from services import ai_usage as ai_usage_service
from services import jobs as jobs_service
from services import user_sources as user_sources_service
from services import reader_defaults as reader_defaults_service
from services import reader_ondemand as reader_ondemand_service
from services import rankings as rankings_service
from services import event_board as event_board_service
from services import article_analysis as article_analysis_service
from services import personal_digest_refresh as personal_digest_refresh_service
from services import taxonomy as taxonomy_service
from services import podcast_catalog as podcast_catalog_service
from services import aliyun_isi_config as aliyun_isi_config_service
from services import bailian_speech_config as podcast_speech_config_service
from config_bailian import BailianSpeechConfig
from services.bailian_asr import (
    BailianAsrAdmissionEstimator,
    register_bailian_asr_worker,
)
from services.bailian_tts import make_premium_tts_provider
from services.podcast_stage_policy import (
    PodcastStageDenied,
    PodcastStagePolicy,
    require_stage as require_podcast_stage,
)
from services import media_derivatives as media_derivatives_service
from services.media_store import MediaStore
from services.object_storage import ObjectStorage, ObjectStorageError
from services.storage_backup import BackupService
from services.storage_runtime import maintain_storage
from services.podcast_artifacts import PodcastArtifactError, PodcastArtifactStore
from services.podcast_asr_worker import AsrWorkerConfig, AsrWorkerStep
from services import podcast_premium_guides as podcast_premium_guide_service
from services import article_listen_guides as article_listen_guide_service
from services.article_listen_guides import (
    ArticleListenStore,
    OpenAiCompatibleArticleListenTextProvider,
)
from services import podcast_premium as podcast_premium_service
from services import podcast_publisher_transcripts as podcast_publisher_transcript_service
from services import podcast_source_media as podcast_source_media_service
from services import podcast_processing_admin as podcast_processing_admin_service
from services import podcast_landing as podcast_landing_service
from services.podcast_premium_guide_providers import (
    AliyunIsiPremiumGuideTtsProvider,
    OpenAiCompatiblePremiumGuideTextProvider,
)
from services.aliyun_isi_asr_worker import (
    AliyunIsiAsrAdmissionEstimator,
    AliyunIsiAsrWorkerBundle,
    register_aliyun_isi_asr_worker,
)
from services import podcast_full_analysis as podcast_full_analysis_service
from services.podcast_processing_admin import PodcastProcessingProviderRegistry
from llm.client import UsageMeta
from llm.client import set_usage_recorder as _set_llm_usage_recorder

from starlette.responses import JSONResponse as StarletteJSONResponse
from api.delivery_metering import record_mcp_usage, resolve_mcp_identity
from mcp_server import build_mcp_app
from config import settings

# 让应用自有的 dorami.* 日志输出到控制台（uvicorn 默认只配置自己的 logger，
# 根 logger 为 WARNING，导致 logger.info 不可见）。独立挂 handler、不向上传播避免重复。
_dorami_logger = logging.getLogger("dorami")
if not _dorami_logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    _dorami_logger.addHandler(_handler)
    _dorami_logger.setLevel(logging.INFO)
    _dorami_logger.propagate = False

settings.apply_process_environment()


# GenericContent / _record_to_content 已迁至 api/articles_view.py（共享）。


_mcp_enabled: bool = True


class MCPGateApp:
    """ASGI gate for /mcp — checks _mcp_enabled and delegates to the MCP ASGI app.
    _app is set in the lifespan so each restart gets a fresh FastMCP instance."""
    def __init__(self):
        self._app = None

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and not _mcp_enabled:
            response = StarletteJSONResponse(
                {"detail": "MCP server is disabled"}, status_code=503
            )
            await response(scope, receive, send)
            return
        if self._app is None:
            response = StarletteJSONResponse({"detail": "MCP server not ready"}, status_code=503)
            await response(scope, receive, send)
            return
        # Both exact routes enter the inner transport at / without redirects.
        root_path = scope.get("root_path", "") + "/mcp"
        scope = dict(scope, path=root_path + "/", root_path=root_path)
        await self._app(scope, receive, send)


_mcp_gate = MCPGateApp()


def runtime_role() -> str:
    return settings.runtime.role


def runtime_collector_enabled() -> bool:
    return runtime_role() in {"all", "collector"}


def runtime_reader_enabled() -> bool:
    return runtime_role() in {"all", "reader"}


def collector_role_enabled(session: Optional[Dict[str, Any]] = None) -> bool:
    account_role = session.get("role") if session else None
    return runtime_collector_enabled() and (account_role in (None, "admin"))


def reader_role_enabled(session: Optional[Dict[str, Any]] = None) -> bool:
    # admin 为超级用户（采集+读者通吃）；user 为受限读者；二者都可访问 reader 面。
    # guest(issue #213)也是读者面角色,但只能走游客白名单里的端点——中间件先于本判定拦截。
    account_role = session.get("role") if session else None
    return runtime_reader_enabled() and (account_role in (None, "admin", "user", accounts_service.GUEST_ROLE))


def runtime_capabilities(session: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    ai_beta_enabled, llm_configured, default_surface = _ai_capabilities(session)
    return {
        "version": __version__,
        # 构建来源(tag/sha/来源):部署脚本按 tag 部署时导出,设置 → 关于 据此核对生产版本。
        "build": build_info(),
        "role": runtime_role(),
        "account_role": session.get("role") if session else None,
        # 根管理员位（v3.55 issue #31）：账户名单/逐用户明细/逐账户管理只对它开放，
        # 前端据此收起用户子页的账户表、活跃榜、AI 用量「按用户」维度。
        "root_admin": root_admin_session(session),
        "collector_enabled": collector_role_enabled(session),
        "reader_enabled": reader_role_enabled(session),
        # 用户面 AI（阅读器内翻译/问答）：该账户开关 AND LLM 已配置才视为可用。
        "ai_beta_enabled": ai_beta_enabled,
        "llm_configured": llm_configured,
        # 登录默认落地界面（admin 双界面切换用；无会话/异常时回落 console）。
        "default_surface": default_surface,
        "prefer_chinese_titles": _chinese_title_preference(session),
        # 用户自定源总闸(v3.40):关闭时前端隐藏「添加源」入口(端点侧另有 403)。
        "user_sources_enabled": _user_sources_capability(),
        # 个人早报发布闸：关闭时读者端隐藏页面入口，端点侧继续以 404 防守。
        "personal_digest_enabled": _personal_digest_capability(),
        # 读者点播能力位(issue #137)：总闸 ∧ 本部署真能跑；为假则不画入口，
        # 端点侧另有 403 / 503 防守。
        "ondemand": _ondemand_capabilities(),
        # 密码登录能力位(issue #130):main 恒 True;下游外部身份源只覆盖 services/auth_policy,
        # 前端设置柜据此隐藏改密表单,登录 / 改密端点据此 403。
        "password_login_enabled": _password_login_capability(session),
        # 游客总闸(issue #213):分享菜单据此改「站内链接」说明;游客会话据 account_role=guest 分面。
        "guest_access_enabled": _guest_access_capability(),
        # 阅读衍生图规格声明(issue #358 Wave P2):前端仅在确认后端支持对应规格时才附加 variant 参数,
        # 避免混版本或回滚期间旧后端将原图以 1 年 immutable 缓存进衍生图 URL。
        "media_variants": media_derivatives_service.supported_variants_for(media_store),
    }


def _guest_access_capability() -> bool:
    """游客总闸能力位:总闸 ∧ 本部署承担读者面;无 DB / 异常按关(探测不准时不对外放人)。"""
    if not runtime_reader_enabled() or db_sink is None:
        return False
    try:
        with Session(db_sink.engine) as session:
            return guest_access_service.guest_access_enabled(session)
    except Exception:  # noqa: BLE001 - 能力探测不阻断 runtime 接口
        return False


def _password_login_allows(record: Any) -> bool:
    """能力位透出用的策略调用:策略异常按 True 降级(main 默认),只影响展示;登录 / 改密端点直接调策略,不降级。"""
    try:
        return bool(auth_policy.password_login_enabled(record))
    except Exception:
        return True


def _password_login_capability(session: Optional[Dict[str, Any]] = None) -> bool:
    """密码登录能力位(runtime 透出用):有会话按该账号判定,无会话取全局姿态;异常按 True 降级(main 默认)。"""
    username = str(session.get("sub")) if session else ""
    if not username or db_sink is None:
        return _password_login_allows(None)
    try:
        with Session(db_sink.engine) as db:
            record = accounts_service.get_user(db, username)
    except Exception:  # 能力探测不应阻断 runtime 接口
        return True
    return _password_login_allows(record)


def _ondemand_capabilities() -> Dict[str, bool]:
    """读者点播两条链路的能力位（runtime 透出用）。

    判定在 ``services/reader_ondemand``：总闸 ∧ LLM/TTS/音色就绪，播客侧另需
    Podcast 处理阶段授权。无 DB / 异常一律按「不可用」：点播烧真钱，探测不准时
    宁可不画入口，也不该画个点下去必失败的按钮。
    """
    unavailable = {"podcast": False, "article": False}
    if db_sink is None:
        return unavailable
    try:
        with Session(db_sink.engine) as session:
            return reader_ondemand_service.availability(
                session, podcast_config=settings.podcast
            ).as_runtime()
    except Exception:  # noqa: BLE001 - 能力探测不阻断 runtime 接口
        return unavailable


def _user_sources_capability() -> bool:
    """用户自定源能力位(runtime 透出用):总闸 AND collector 运行角色。

    reader split 部署不承担公网抓取,添加端点恒 403(检视返修 F10)——能力位同步
    收敛,否则前端画出「添加源」入口、点击必失败(codex 复检二轮新发现4)。
    无 DB/异常时按默认开。
    """
    if not runtime_collector_enabled():
        return False
    if db_sink is None:
        return True
    try:
        with Session(db_sink.engine) as session:
            return user_sources_service.feature_enabled(session)
    except Exception:  # noqa: BLE001
        return True


def _personal_digest_capability() -> bool:
    """Expose the guarded reader entry without leaking admin-only config state."""

    if db_sink is None:
        return False
    try:
        with Session(db_sink.engine) as session:
            return personal_briefs_router.personal_digest_enabled(session)
    except Exception:  # noqa: BLE001 - runtime probing must remain non-blocking
        return False


def _ai_capabilities(session: Optional[Dict[str, Any]] = None) -> tuple[bool, bool, str]:
    """返回 (该账户是否开启 AI Beta, LLM 是否已配置, 默认落地界面)。异常时降级。

    三项都在同一 DB 会话内取，避免 runtime 接口多开会话。"""
    username = str(session.get("sub")) if session else ""
    ai_beta_enabled = False
    llm_configured = False
    default_surface = "console"
    if db_sink is None:
        return ai_beta_enabled, llm_configured, default_surface
    try:
        with Session(db_sink.engine) as db:
            llm_configured = daily_brief_service.resolve_llm_config(db).configured
            # 全局总开关关闭即视为该账户 AI 不可用（前端入口随之隐藏）。
            global_on = accounts_service.ai_beta_global_enabled(db)
            if username:
                # 访客身份按游客保留账号判(其 ai_beta_enabled 即「游客 AI」开关)。
                record = accounts_service.get_account_for(db, username)
                if record is not None:
                    ai_beta_enabled = bool(global_on and record.ai_beta_enabled)
                    default_surface = record.default_surface or "console"
    except Exception:  # 能力探测不应阻断 runtime 接口
        return False, False, "console"
    return ai_beta_enabled, llm_configured, default_surface


def _chinese_title_preference(session: Optional[Dict[str, Any]] = None) -> bool:
    """Reading preference is independent of AI generation gates.

    Guests use browser-local state; never derive their preference from the shared
    guest row. An absent account/database retains the default-on presentation.
    """
    username = str(session.get("sub") or "") if session else ""
    if not username or accounts_service.is_guest_username(username) or db_sink is None:
        return True
    try:
        with Session(db_sink.engine) as db:
            record = accounts_service.get_active_user(db, username)
            return bool(record.prefer_chinese_titles) if record else True
    except Exception:
        return True


COLLECTOR_API_PREFIXES = (
    "/api/fetchers",
    "/api/source-health",
    "/api/source-states",
    "/api/x-api",
    "/api/fetch-runs",
    # 注意：必须是 "/api/fetch"（不带尾斜杠）。_path_matches 用 startswith(prefix + "/")，
    # 若写成 "/api/fetch/" 会比对 "/api/fetch//"，导致 /api/fetch/{id}、/api/fetch/batch
    # 永远匹配不到、漏过 collector 鉴权（受限 reader 可越权触发采集）。"/api/fetch" 既能
    # 覆盖 /api/fetch/* 子路径，又不会误伤 /api/fetchers、/api/fetch-runs（它们各有独立条目）。
    "/api/fetch",
    "/api/archive/export",
    "/api/archive/v2/export",
    "/api/archive/v2/media",
    "/api/archive/v2/podcast-audio",
    "/api/archive/v2/candidate-evidence.jsonl",
    "/api/source-configs",
    "/api/source-builder",
    "/api/collection-jobs",
    "/api/collection-job-runs",
    # 每日聚合统计(运行页点阵/台账与节点 sparkline)——采集面只读。
    "/api/stats",
    "/api/jobs",
    # LLM 配置与日报生成/配置归管理员（collector）。
    "/api/llm",
    "/api/daily-brief",
    # 生成流程(issue #72):公共日报之外的流程也归管理员;日报自己的接口在上一行,原样保留。
    "/api/generation-flows",
)

READER_API_PREFIXES = (
    "/api/archive/import",
    "/api/archive/v2/import",
    "/api/feed",
    "/api/mcp",
    "/api/podcasts",
    "/api/reader",
    "/api/public/feed",
    "/api/public/subscriptions",
    "/api/skill",
    "/api/subscriptions",
    # 媒体库图片代理（阅读器正文图经此取图）；/api/admin/media/* 由 admin 前缀独立裁决。
    "/api/media",
)


def _path_matches(path: str, prefixes: tuple[str, ...]) -> bool:
    return any(path == prefix or path.startswith(f"{prefix}/") for prefix in prefixes)


def _reader_subscription_write(method: str, path: str) -> bool:
    """这次写操作会不会改变读者的订阅范围(个人早报据此跟进,issue #343)。

    宁宽勿漏:多匹配的写操作只多做一次「范围变没变」的核对,不会平白换版。
    """

    if method not in {"POST", "PUT", "DELETE"}:
        return False
    if _path_matches(path, ("/api/subscriptions",)):
        return not path.endswith("/rotate-token")
    if path.startswith("/api/reader/sources/"):
        # 订阅 / 退订 / 批量订阅 / OPML 导入;「全部已读」不改范围
        return path.endswith(("/subscribe", "/subscribe-batch", "/import"))
    if path.startswith("/api/reader/collections/"):
        return path.endswith("/subscribe")
    if path == "/api/reader/custom-sources":
        return True
    return method == "DELETE" and path.startswith("/api/reader/custom-sources/")


def disabled_runtime_surface(path: str, session: Optional[Dict[str, Any]] = None) -> Optional[str]:
    # Reader-surface paths短路判定：命中即只按 reader 权限裁决，不再落到 collector 检查，
    # 从而允许 reader/collector 前缀重叠。
    is_reader_path = (
        path == "/mcp"
        or path.startswith("/mcp/")
        or _path_matches(path, READER_API_PREFIXES)
    )
    if is_reader_path:
        return None if reader_role_enabled(session) else "reader"
    if _path_matches(path, COLLECTOR_API_PREFIXES):
        return None if collector_role_enabled(session) else "collector"
    return None


def article_write_requires_collector(path: str, method: str) -> bool:
    normalized_method = method.upper()
    if path == "/api/articles" and normalized_method == "POST":
        return True
    if path == "/api/articles/batch-delete" and normalized_method == "POST":
        return True
    if path.startswith("/api/articles/") and normalized_method in {"PUT", "DELETE"}:
        return True
    return False


def archive_import_requires_admin(path: str, method: str) -> bool:
    return method.upper() == "POST" and _path_matches(
        path,
        (
            "/api/archive/import",
            "/api/archive/v2/import",
            "/api/archive/v2/candidate-evidence.jsonl",
            "/api/archive/v2/presence",
        ),
    )


def root_admin_required(path: str) -> bool:
    """用户级明细面仅限根管理员（v3.55 issue #31）：账户名单与逐账户管理（/api/accounts）、
    运维账户列表与单用户活动抽屉（/api/admin/accounts）。其它 admin 得到 403。

    聚合口径的端点刻意不在此列：/api/admin/account-growth（增长曲线）对全体管理员开放；
    /api/admin/ai-usage 与 /api/admin/overview 由 router 按会话剥掉按用户维度而非整体拒绝。
    """
    return _path_matches(path, ("/api/accounts", "/api/admin/accounts"))


def root_admin_session(session: Optional[Dict[str, Any]]) -> bool:
    """会话是否为根管理员（判据见 accounts.root_admin_username）。一次索引查询，只在
    admin 会话上发生（读者/匿名短路为 False）。"""
    if not session or session.get("role") != "admin":
        return False
    with Session(db_sink.engine) as db:
        return accounts_service.is_root_admin(db, session.get("sub"))


def account_admin_required(path: str) -> bool:
    """账户/运维/X API 机密与计费管理一律仅限 admin，独立于 runtime 采集轴。

    /api/mcp/toggle 是全站 MCP 总闸（服务级熔断），必须单列：/api/mcp 整体在
    READER_API_PREFIXES 里（读者要看 status/工具清单），仅按 reader 面裁决会让
    受限读者也能关停全站 MCP（v3.40.4 审计 M01 修复）。
    """
    return _path_matches(
        path, ("/api/accounts", "/api/admin", "/api/x-api", "/api/mcp/toggle")
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _mcp_enabled
    print(f"🧭 Dorami runtime role: {runtime_role()}")

    # 安全配置校验（阶段4 D10）：生产姿态下关键漏配（secret 未设/占位、CORS 不安全组合）
    # 拒绝启动；开发姿态仅告警。
    enforce_security_config(settings)

    # 两个 all-mode 节点都可能托管本地音频。启动对账只清理超过 TTL 的
    # 上传临时文件，以及宽限期已过且数据库无引用的 CAS blob。
    # Tests and embedded hosts may replace the application database at runtime.
    # Never reconcile a CAS against a different engine: every valid blob would
    # otherwise appear orphaned and be deleted.
    podcast_cleanup = (
        await asyncio.to_thread(podcast_artifact_store.reconcile_storage)
        if podcast_artifact_store.engine is db_sink.engine
        else {}
    )
    if any(podcast_cleanup.values()):
        logging.getLogger("dorami.podcasts").info(
            "Podcast 本地存储启动对账完成: %s", podcast_cleanup
        )

    # 游客(issue #213):按总闸对齐保留账号,并把其订阅镜像成默认名单(幂等;失败不阻断启动)。
    if runtime_reader_enabled():
        try:
            await asyncio.to_thread(ensure_guest_identity)
        except Exception:  # noqa: BLE001
            logging.getLogger("dorami.auth").warning("游客身份初始化失败", exc_info=True)

    mcp = None
    if runtime_reader_enabled():
        # Init MCP enabled state from DB
        with Session(db_sink.engine) as session:
            rec = session.get(AppSettingRecord, "mcp_enabled")
            if rec is None:
                session.add(AppSettingRecord(key="mcp_enabled", value="true"))
                session.commit()
                _mcp_enabled = True
            else:
                _mcp_enabled = rec.value.lower() == "true"
        # Build fresh FastMCP instance (session_manager can only be run() once per instance)
        mcp = build_mcp_app(
            db_sink,
            subscription_resolver=resolve_subscription_sources_by_token,
            usage_identity=resolve_mcp_identity,   # 令牌交付计量(issue #312):鉴权时定身份,
            usage_recorder=record_mcp_usage,       # 成功 / 被拒后入队
        )
        _mcp_gate._app = mcp.streamable_http_app()
    else:
        _mcp_gate._app = None
        _mcp_enabled = False

    # 留存清理是数据库自身的生命周期义务,与部署角色无关(v3.43 审计 M10):
    # 登录/AI/阅读/审计埋点恰是 reader 面写入的,拆分部署下 reader 库同样会膨胀。
    # 故调度器在任何角色下都启动,抓取类任务(load_tasks/远程同步/自定源刷新)
    # 仍只在 collector 角色注册。
    collector_on = runtime_collector_enabled()
    reconcile_orphaned_runs()
    if collector_on:
        load_tasks_to_scheduler()
    # 标签榜由 reader 本地正式标签派生，拆分部署下也必须在 reader 节点运行。
    reload_ranking_schedule()
    # 事件热点榜 07:00 日快照(issue #121)同样全角色注册:previous_rank 在 reader 节点现算。
    reload_event_board_schedule()
    # Local interests and taxonomy maintenance do not depend on collection or
    # article-analysis LLM availability.
    reload_interest_governance_schedule()
    if scheduler.state == STATE_STOPPED:
        scheduler.start()
        print("⏰ APScheduler 定时调度引擎已启动！")
        # 仅在调度器新鲜启动（绑定当前事件循环）时注册巡检，避免跨 loop add_job。
        # 明细/埋点表滚动窗清理（每日 04:30）——所有运行角色均注册。
        add_cron_job("retention_cleanup", execute_retention_cleanup_job, "30 4 * * *", [])
        add_cron_job(
            TTS_RECEIPT_RECLAIM_JOB_ID,
            execute_tts_receipt_reclaim_job,
            TTS_RECEIPT_RECLAIM_CRON,
            [],
        )
        # Podcast processing authority is a stage-policy axis, not runtime.role.
        # Both production hosts may run role=all while only the external host is
        # allowed to register ASR. The first tick is deliberately delayed.
        reload_podcast_asr_worker_schedule()
        reload_storage_schedule()
        # 新部署不必等到次日 07:00；缺当天边界快照时补一轮。固定日榜 job
        # 仍由上方 cron 承担，补跑使用独立 id 且同日写入幂等。
        with Session(db_sink.engine) as session:
            if rankings_service.latest_snapshot_needed(session):
                scheduler.add_job(
                    execute_ranking_snapshot_job,
                    "date",
                    run_date=datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=2),
                    id="reader_rankings_bootstrap",
                    args=[True],
                    replace_existing=True,
                    max_instances=1,
                )
        if collector_on:
            # 远程内容同步定时任务(启用且 cron 合法时注册,否则移除既有 job)。
            reload_remote_sync_schedule()
            # 用户自定源定时刷新(v3.40:间隔 KV 可配,总闸关闭即不注册)。
            reload_user_rss_schedule()
    if not collector_on:
        print("⏸️ 当前 reader 运行角色不启动抓取调度（仅保留留存清理定时任务）。")
        if runtime_reader_enabled():
            _ensure_interval_job(
                "personal_digest_pending",
                execute_personal_digest_pending_job,
                seconds=30,
                max_instances=1,
            )
    # issue #343:读者改完兴趣 / 订阅后静置一满就编——记意向的地方把到点时刻交给调度器;随 lifespan 登记与撤销。
    personal_digest_refresh_service.set_preference_due_hook(schedule_preference_refresh)

    from services import social_translation, translation_jobs, title_translation
    from services.briefs_runtime import BriefRuntime

    app.state.briefs_runtime = BriefRuntime(db_sink.engine)
    title_worker = asyncio.create_task(title_translation.worker_loop(db_sink.engine))
    # 推文预译(issue #349):与标题 worker 一样不分运行角色,只处理本机权威的新推文
    social_worker = asyncio.create_task(social_translation.worker_loop(db_sink))
    translation_worker = (asyncio.create_task(translation_jobs.worker_loop(db_sink.engine))
                          if runtime_reader_enabled() else None)
    try:
        if mcp is not None:
            async with mcp.session_manager.run():
                yield
        else:
            yield
    finally:
        await app.state.briefs_runtime.close()
        title_worker.cancel()
        social_worker.cancel()
        await asyncio.gather(title_worker, social_worker, return_exceptions=True)
        if translation_worker is not None:
            translation_worker.cancel()
            await asyncio.gather(translation_worker, return_exceptions=True)
        _mcp_gate._app = None
        personal_digest_refresh_service.set_preference_due_hook(None)
        # AsyncIOScheduler binds to the current event loop. TestClient and clean
        # service restarts create a new loop, so never retain a running scheduler
        # whose loop has already closed.
        if scheduler.state != STATE_STOPPED:
            scheduler.shutdown(wait=False)


app = FastAPI(title="Dorami 数据归档中枢 API", lifespan=lifespan)

BRIEFS_PATHS = admin_reader_briefs_router.PATHS


@app.exception_handler(HTTPException)
async def briefs_http_exception(request: Request, exc: HTTPException):
    if request.url.path not in BRIEFS_PATHS:
        return await http_exception_handler(request, exc)
    request_id = admin_reader_briefs_router.resolve_request_id(request)
    code = "INTERNAL_ERROR"
    message = "unable to complete brief request"
    if isinstance(exc.detail, dict):
        code = str(exc.detail.get("code") or code)
        message = str(exc.detail.get("message") or message)
    elif exc.status_code == 401:
        code, message = "UNAUTHENTICATED", "valid admin Cookie session required"
    elif exc.status_code == 403:
        code, message = "FORBIDDEN", "admin role required"
    elif exc.status_code == 422:
        code, message = "INVALID_ARGUMENT", "request arguments are invalid"
    elif exc.status_code == 429:
        code, message = "RATE_LIMITED", "rate limit exceeded"
    elif exc.status_code == 503:
        code, message = "SERVICE_UNAVAILABLE", "service temporarily unavailable"
    headers = admin_reader_briefs_router.contract_headers(request_id)
    if exc.headers and "Retry-After" in exc.headers:
        headers["Retry-After"] = exc.headers["Retry-After"]
    return StarletteJSONResponse(
        {"error": {"code": code, "message": message, "request_id": request_id}},
        status_code=exc.status_code,
        headers=headers,
    )


@app.exception_handler(ObjectStorageError)
async def object_storage_unavailable(request: Request, exc: ObjectStorageError):
    return StarletteJSONResponse({"code": str(exc), "detail": "媒体存储暂时不可用，请稍后重试"}, status_code=503)


@app.exception_handler(guest_access_service.GuestQuotaExhausted)
async def guest_quota_exhausted(request: Request, exc: guest_access_service.GuestQuotaExhausted):
    """访客当日 AI 额度用尽(issue #213):顶层 code 供前端弹「登录后继续使用」,不弹「明日再试」。"""
    headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after is not None else None
    return StarletteJSONResponse(
        {"code": guest_access_service.GUEST_QUOTA_CODE, "detail": str(exc)},
        status_code=429,
        headers=headers,
    )


def _is_podcast_text_reader_path(path: str) -> bool:
    return path.startswith("/api/podcasts/episodes/") and path.endswith("/texts")


def _is_podcast_source_media_validation_path(path: str) -> bool:
    return path.startswith("/api/admin/podcast-episodes/") and path.endswith(
        "/validate-source-media"
    )


@app.exception_handler(RequestValidationError)
async def stable_podcast_reader_validation_error(
    request: Request, exc: RequestValidationError
):
    if request.url.path in BRIEFS_PATHS:
        request_id = admin_reader_briefs_router.resolve_request_id(request)
        return StarletteJSONResponse(
            {"error": {"code": "INVALID_ARGUMENT", "message": "request arguments are invalid", "request_id": request_id}},
            status_code=422,
            headers=admin_reader_briefs_router.contract_headers(request_id),
        )
    if _is_podcast_text_reader_path(request.url.path):
        return StarletteJSONResponse(
            {
                "code": "podcast_text_bad_request",
                "message": "Podcast 文本请求参数无效",
            },
            status_code=422,
            headers={"Cache-Control": "private, no-store", "Vary": "Cookie"},
        )
    if _is_podcast_source_media_validation_path(request.url.path):
        return StarletteJSONResponse(
            {
                "code": "podcast_bad_request",
                "message": "Podcast 来源媒体校验请求无效",
            },
            status_code=422,
        )
    return await request_validation_exception_handler(request, exc)

# 跨域配置
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors.allow_origins,
    allow_credentials=settings.cors.allow_credentials,
    allow_methods=settings.cors.allow_methods,
    allow_headers=settings.cors.allow_headers,
)

db_sink = DatabaseStorage(db_url=settings.storage.database_url)


def _record_llm_usage(meta: UsageMeta, usage: Dict[str, Any], model: str) -> None:
    """LLM 客户端计量回调：把一次调用的 token 用量写入 AiUsageRecord。

    计量绝不阻断主流程——客户端侧已吞异常，这里再兜一层。
    """
    try:
        with Session(db_sink.engine) as session:
            ai_usage_service.record_usage(
                session,
                username=meta.username,
                purpose=meta.purpose,
                model=model,
                usage=usage,
            )
    except Exception as exc:  # noqa: BLE001
        # 计量失败不阻断主流程，但升级为 warning 以便可见（仅异常摘要，无敏感字段）。
        logging.getLogger("dorami.llm").warning("AI 用量写库失败（忽略）: %s", exc)


_set_llm_usage_recorder(_record_llm_usage)

# 首次启动（users 表为空）时自动种一个根管理员 admin/admin；表非空一动不动。
if accounts_service.seed_root_admin_if_empty(db_sink.engine):
    logging.getLogger("dorami.auth").info("👤 已自动生成根管理员 admin/admin，请登录后立即修改密码")

# 默认播客目录是平台节点基线：新部署自动安装公共逻辑节点，但不给用户订阅；
# 外部抓取只由管理员保存并启用的采集任务触发。
_podcast_bootstrap = podcast_catalog_service.ensure_default_podcast_sources(db_sink.engine)
if _podcast_bootstrap["created"]:
    logging.getLogger("dorami.sources").info(
        "🎙️ 已安装 %d 个默认播客源",
        len(_podcast_bootstrap["created"]),
    )
# 源表成为全集(issue #262 R1c):外网 authority 启动时把预设抓取器镜像成源行、补系统行与
# 墓碑、回填只在 articles / 订阅里出现的 id;接收端跳过(公共源行只经 Archive Sync 到达)。
source_catalog_service.configure(model=settings.sources.model)
try:
    source_rows_service.run_startup_reconcile(db_sink.engine)
except Exception:  # noqa: BLE001 - 对账失败不阻断启动;读服务对缺行仍有只读兼容视图
    logging.getLogger("dorami.sources").exception("源表对账失败,本次启动按兼容视图运行")
pipeline = DataPipeline(storages=[db_sink])

# 媒体库（图床）：[media] enabled = false 时为 None，代理端点 302 回源、抓取后不预取，
# 行为完全退回「外链直连」。归档正文原链从不改写，本地缓存只是显示层供给。
media_store: Optional[MediaStore] = (
    MediaStore(
        db_sink.engine,
        Path(settings.media.media_dir),
        max_bytes=settings.media.max_file_mb * 1024 * 1024,
        timeout_seconds=settings.media.timeout_seconds,
        object_storage=ObjectStorage(db_sink.engine, Path(settings.media.media_dir), "media", settings.oss),
        derivatives_enabled=settings.media.derived_enabled,
        derived_quota_bytes=settings.media.derived_max_mb * 1024 * 1024,
        derived_min_free_bytes=settings.media.derived_min_free_mb * 1024 * 1024,
    )
    if settings.media.enabled else None
)

# 图片理解(issue #69):配图 → 结构化文字说明,供分析 / 日报 / 问答当正文补充消费。
# 与媒体库同处装配:媒体库关闭 / 视觉模型未配置 / 旋钮 0 任一成立即整体关闭——读缓存与发起识别
# 同一道门(关 = 关),各链路与未配置前逐字一致;并发上限 = [llm] map_concurrency。
image_insights_service.configure(
    db_sink.engine, media_store, concurrency=max(1, settings.llm.map_concurrency)
)

# Podcast 音频不复用图片 MediaStore：它有独立大小/MIME/生命周期约束，按内容
# SHA-256 落入本地 CAS；记录只保存可校验元数据，不把 blob 塞入数据库 JSON。
podcast_artifact_store = PodcastArtifactStore(
    db_sink.engine,
    Path(settings.podcast_artifacts.root_dir),
    max_bytes=settings.podcast_artifacts.max_audio_mb * 1024 * 1024,
    total_quota_bytes=settings.podcast_artifacts.total_quota_bytes,
    minimum_free_bytes=settings.podcast_artifacts.minimum_free_bytes,
    staging_ttl_seconds=settings.podcast_artifacts.staging_ttl_seconds,
    allowed_mime_types=settings.podcast_artifacts.allowed_mime_types,
    ffprobe_binary=settings.podcast_artifacts.ffprobe_binary,
    probe_timeout_seconds=settings.podcast_artifacts.probe_timeout_seconds,
    orphan_grace_seconds=settings.podcast_artifacts.orphan_grace_seconds,
    object_storage=ObjectStorage(db_sink.engine, Path(settings.podcast_artifacts.root_dir), "podcast", settings.oss),
)
# 文章点播旁白：挂在 podcast-artifacts/article-listen 下的本地 CAS，不扩 OSS namespace。
article_listen_store = ArticleListenStore(
    Path(settings.podcast_artifacts.root_dir) / "article-listen",
    max_bytes=min(
        article_listen_guide_service.MAX_AUDIO_BYTES,
        settings.podcast_artifacts.max_audio_mb * 1024 * 1024,
    ),
)

storage_backup_service = BackupService(
    settings.backup, settings.storage.database_url, settings.bailian_speech.tts_receipt_root,
    media_root=settings.media.media_dir, podcast_root=settings.podcast_artifacts.root_dir,
    object_stores={"media": media_store.object_storage if media_store else None,
                   "podcast": podcast_artifact_store.object_storage},
)


def _object_stores():
    return [store.object_storage for store in (media_store, podcast_artifact_store)
            if store is not None and store.engine is db_sink.engine and getattr(store, "object_storage", None)]


@app.get("/api/admin/storage/status")
def admin_storage_status():
    result = {"media": {"storage_backend": "local"}, "podcast": {"storage_backend": "local"}}
    for store in _object_stores():
        result[store.namespace] = store.stats()
    result["backup"] = storage_backup_service.status()
    return result

# The durable processing state machine is used for resumable ASR. Premium-guide
# text and TTS use their smaller provider-neutral workflow below.
podcast_processing_providers = PodcastProcessingProviderRegistry()
if settings.bailian_speech.enabled:
    _podcast_asr_admission_estimator = BailianAsrAdmissionEstimator()
    register_bailian_asr_worker(
        podcast_processing_providers, estimator=_podcast_asr_admission_estimator
    )
else:
    _podcast_asr_admission_estimator = AliyunIsiAsrAdmissionEstimator()
    register_aliyun_isi_asr_worker(
        podcast_processing_providers,
        bundle=AliyunIsiAsrWorkerBundle(
            artifact_store=podcast_artifact_store,
            storage_config=settings.podcast_artifacts,
        ),
        admission_estimator=_podcast_asr_admission_estimator,
    )
podcast_full_analysis_service.register_full_analysis_worker(
    podcast_processing_providers,
    asr_estimator=_podcast_asr_admission_estimator,
)

# 抓取后媒体预取的 fire-and-forget 任务强引用（asyncio 只保弱引用）。
_MEDIA_PREFETCH_TASKS: set = set()
_PERSONAL_DIGEST_TRIGGER_TASKS: set = set()
_PODCAST_PREMIUM_GUIDE_TASKS: dict[str, asyncio.Task] = {}
_ARTICLE_LISTEN_GUIDE_TASKS: dict[str, asyncio.Task] = {}


def schedule_podcast_premium_guide(episode_id: str, *, budget_wait: bool = True) -> bool:
    """Start one provider-neutral guide conversion without duplicate local runs.

    ``budget_wait`` 默认真:这是候选巡检拉起自动运行的入口,月度语音预算用完时等待
    后由巡检再拉起。管理端手动「运行」要传 ``False``——那样的单集不一定满足巡检的
    条件,等下去没有人能把它拉起来,所以预算不够时照旧落为终态(issue #322)。
    """

    existing = _PODCAST_PREMIUM_GUIDE_TASKS.get(episode_id)
    if existing is not None and not existing.done():
        return False
    # Hold only a force-owned queue and a capacity wait that is not due.
    # failed / ready / not_required, including a ready guide whose mode
    # changed, still start.
    if not podcast_premium_guide_service.premium_guide_auto_schedule_allowed(
        db_sink.engine, episode_id
    ):
        return False

    async def _run() -> None:
        try:
            with Session(db_sink.engine) as session:
                llm_config = daily_brief_service.resolve_llm_config(session)
                aliyun_config = podcast_speech_config_service.resolve_config(session)
                premium_threshold = podcast_premium_service.get_threshold(session)
                episode = session.get(ArticleRecord, episode_id)
                duration = 0.0
                if episode and episode.extensions_json:
                    try:
                        ext = json.loads(episode.extensions_json)
                        duration = float(ext.get("duration_seconds") or 0)
                    except Exception:
                        duration = 0.0
            eligibility = podcast_premium_guide_service.guide_eligibility(
                db_sink.engine,
                episode_id=episode_id,
                score_threshold=premium_threshold,
            )
            plan = podcast_premium_guide_service.calculate_solo_deep_plan(
                duration,
                hard_max_audio_minutes=settings.podcast.premium_max_audio_minutes,
            )
            should_synthesize_audio = (
                eligibility.should_synthesize_audio
                and plan.should_synthesize_audio
            )
            voice = settings.podcast.default_voice_profile
            if not llm_config.configured:
                raise RuntimeError("精品导读所需的 LLM 配置尚未就绪")
            if should_synthesize_audio and (not aliyun_config.tts_configured or not voice):
                raise RuntimeError("精品导读所需的 TTS 配置尚未就绪")
            tts_provider = (
                make_premium_tts_provider(
                    aliyun_config,
                    engine=db_sink.engine,
                    episode_id=episode_id,
                    voice_profile=voice,
                    max_audio_bytes=podcast_artifact_store.max_bytes,
                )
                if should_synthesize_audio
                else None
            )
            await podcast_premium_guide_service.run_premium_guide(
                db_sink.engine,
                podcast_artifact_store,
                episode_id=episode_id,
                config=settings.podcast,
                text_provider=OpenAiCompatiblePremiumGuideTextProvider(llm_config),
                tts_provider=tts_provider,
                score_threshold=premium_threshold,
                budget_wait=budget_wait,
            )
        except Exception as exc:  # noqa: BLE001 - status is persisted by service
            podcast_premium_guide_service.fail_premium_guide(
                db_sink.engine,
                episode_id,
                exc,
                budget_wait=budget_wait,
            )
            code = str(getattr(exc, "code", "") or "")
            if budget_wait and code in podcast_premium_guide_service.BUDGET_WAIT_CODES:
                outcome = "因语音预算等待重试"
            elif code in podcast_premium_guide_service.CAPACITY_RETRY_CODES:
                outcome = "因回执容量等待重试"
            else:
                outcome = "生成失败"
            _dorami_logger.warning(
                "Podcast 精品导读%s episode=%s (%s%s)",
                outcome,
                episode_id,
                type(exc).__name__,
                f": {code}" if code else "",
            )

    task = asyncio.create_task(_run())
    _PODCAST_PREMIUM_GUIDE_TASKS[episode_id] = task
    task.add_done_callback(
        lambda _task: _PODCAST_PREMIUM_GUIDE_TASKS.pop(episode_id, None)
    )
    return True


def schedule_forced_podcast_premium_guide(
    episode_id: str,
    *,
    idempotency_key: str,
    reason: str,
    actor: str,
) -> dict[str, Any]:
    """Validate, audit and schedule one score-threshold override."""

    replay = podcast_premium_guide_service.lookup_forced_premium_guide_request(
        db_sink.engine,
        episode_id=episode_id,
        idempotency_key=idempotency_key,
        reason=reason,
        actor=actor,
    )
    existing = _PODCAST_PREMIUM_GUIDE_TASKS.get(episode_id)
    if replay is not None and (
        (existing is not None and not existing.done())
        or not replay["should_schedule"]
    ):
        return {**replay, "started": False}

    with Session(db_sink.engine) as session:
        premium_threshold = podcast_premium_service.get_threshold(session)
    prepared = replay or podcast_premium_guide_service.prepare_forced_premium_guide(
        db_sink.engine,
        episode_id=episode_id,
        config=settings.podcast,
        score_threshold=premium_threshold,
        idempotency_key=idempotency_key,
        reason=reason,
        actor=actor,
    )
    try:
        with Session(db_sink.engine) as session:
            llm_config = daily_brief_service.resolve_llm_config(session)
            aliyun_config = podcast_speech_config_service.resolve_config(session)
        voice = settings.podcast.default_voice_profile
        if not llm_config.configured or not aliyun_config.tts_configured or not voice:
            raise podcast_premium_guide_service.PremiumGuideForceError(
                "podcast_force_tts_provider_unavailable",
                "强制 TTS 所需的 LLM、阿里云 TTS 或音色配置尚未就绪",
                status_code=503,
            )
    except Exception as exc:
        if replay is not None:
            # The persisted command remains the idempotent source of truth.
            # A retry must not mutate it merely because provider readiness
            # changed after the original request was accepted.
            return {**replay, "started": False}
        podcast_premium_guide_service.fail_premium_guide(
            db_sink.engine,
            episode_id,
            exc,
            failed_stage="queued",
        )
        raise
    existing = _PODCAST_PREMIUM_GUIDE_TASKS.get(episode_id)
    if existing is not None and not existing.done():
        return {**prepared, "started": False}
    if not prepared["should_schedule"]:
        return {**prepared, "started": False}

    async def _run() -> None:
        try:
            await podcast_premium_guide_service.run_premium_guide(
                db_sink.engine,
                podcast_artifact_store,
                episode_id=episode_id,
                config=settings.podcast,
                text_provider=OpenAiCompatiblePremiumGuideTextProvider(llm_config),
                tts_provider=make_premium_tts_provider(
                    aliyun_config,
                    engine=db_sink.engine,
                    episode_id=episode_id,
                    voice_profile=voice,
                    max_audio_bytes=podcast_artifact_store.max_bytes,
                ),
                score_threshold=premium_threshold,
                selection_override=True,
            )
        except Exception as exc:  # noqa: BLE001 - service persists failure detail
            podcast_premium_guide_service.fail_premium_guide(
                db_sink.engine,
                episode_id,
                exc,
            )
            capacity_wait = getattr(exc, "code", "") in {
                "tts_receipt_cache_full",
                "tts_receipt_disk_full",
            }
            _dorami_logger.warning(
                "Podcast 强制 TTS %s episode=%s (%s)",
                "因回执容量等待重试" if capacity_wait else "生成失败",
                episode_id,
                type(exc).__name__,
            )

    task = asyncio.create_task(_run())
    _PODCAST_PREMIUM_GUIDE_TASKS[episode_id] = task
    task.add_done_callback(
        lambda _task: _PODCAST_PREMIUM_GUIDE_TASKS.pop(episode_id, None)
    )
    return {**prepared, "started": True}


def schedule_article_listen_guide(article_id: str, *, actor: str) -> dict[str, Any]:
    """落库排队并异步跑文章点播旁白（LLM → TTS）；产物全站共享。"""

    existing = _ARTICLE_LISTEN_GUIDE_TASKS.get(article_id)
    if existing is not None and not existing.done():
        return {
            "outcome": "in_progress",
            "status": "queued",
            "should_schedule": False,
            "started": False,
        }

    prepared = article_listen_guide_service.prepare_ondemand(
        db_sink.engine,
        article_id=article_id,
        actor=actor,
    )
    if not prepared.get("should_schedule"):
        return {**prepared, "started": False}

    try:
        with Session(db_sink.engine) as session:
            llm_config = daily_brief_service.resolve_llm_config(session)
            aliyun_config = podcast_speech_config_service.resolve_config(session)
        voice = settings.podcast.default_voice_profile
        if not llm_config.configured or not aliyun_config.tts_configured or not voice:
            raise article_listen_guide_service.ArticleListenError(
                "article_ondemand_provider_unavailable",
                "点播所需的 LLM、TTS 或音色配置尚未就绪",
                status_code=503,
            )
    except Exception as exc:
        article_listen_guide_service.fail_listen_guide(
            db_sink.engine,
            article_id,
            exc,
            failed_stage="queued",
        )
        raise

    existing = _ARTICLE_LISTEN_GUIDE_TASKS.get(article_id)
    if existing is not None and not existing.done():
        return {
            "outcome": "in_progress",
            "status": "queued",
            "should_schedule": False,
            "started": False,
        }

    async def _run() -> None:
        try:
            await article_listen_guide_service.run_listen_guide(
                db_sink.engine,
                article_listen_store,
                article_id=article_id,
                text_provider=OpenAiCompatibleArticleListenTextProvider(llm_config),
                tts_provider=make_premium_tts_provider(
                    aliyun_config,
                    engine=db_sink.engine,
                    episode_id=article_id,
                    voice_profile=voice,
                    max_audio_bytes=article_listen_store.max_bytes,
                ),
            )
        except Exception as exc:  # noqa: BLE001 - service persists failure
            article_listen_guide_service.fail_listen_guide(
                db_sink.engine,
                article_id,
                exc,
            )
            _dorami_logger.warning(
                "文章点播旁白生成失败 article=%s (%s)",
                article_id,
                type(exc).__name__,
            )

    task = asyncio.create_task(_run())
    _ARTICLE_LISTEN_GUIDE_TASKS[article_id] = task
    task.add_done_callback(
        lambda _task: _ARTICLE_LISTEN_GUIDE_TASKS.pop(article_id, None)
    )
    return {**prepared, "started": True}


def _podcast_episode_download_limit(episode_id: str) -> int:
    """Bytes a source-media validation of this episode may reserve (sync, off-loop)."""

    with Session(db_sink.engine) as session:
        episode = session.get(ArticleRecord, episode_id)
    if episode is None:
        return podcast_artifact_store.max_bytes
    try:
        enclosure = podcast_source_media_service.enclosure_snapshot(episode)
    except podcast_source_media_service.SourceMediaError:
        return podcast_artifact_store.max_bytes
    return int(enclosure.declared_bytes or podcast_artifact_store.max_bytes)


def _podcast_asr_admission_ready() -> bool:
    """Whether a *new* ASR submission could be admitted (stricter than poll readiness)."""

    with Session(db_sink.engine) as session:
        effective_aliyun = podcast_speech_config_service.resolve_config(session)
    return podcast_processing_providers.stage_admission_ready("asr", effective_aliyun)


def _podcast_asr_fallback_eligible(episode_id: str) -> bool:
    """Whether show-note evidence may cross the paid ASR boundary."""

    with Session(db_sink.engine) as session:
        analysis = session.get(ArticleAnalysisRecord, episode_id)
        return bool(
            analysis is not None
            and analysis.status == "succeeded"
            and podcast_premium_service.initial_score(analysis) is not None
            and podcast_premium_service.initial_score(analysis)
            >= podcast_premium_service.INITIAL_PROCESSING_THRESHOLD
        )


def _publisher_transcript_failure_is_transient(exc: BaseException | None) -> bool:
    if isinstance(
        exc,
        podcast_publisher_transcript_service.PublisherTranscriptTimeout,
    ):
        return True
    if not isinstance(
        exc,
        podcast_publisher_transcript_service.PublisherTranscriptFetchFailed,
    ):
        return False
    cause = exc.__cause__
    if not isinstance(cause, httpx.HTTPStatusError):
        return True
    status = cause.response.status_code
    return status in {408, 429} or status >= 500


async def enqueue_podcast_processing_with_input(
    *,
    episode_id: str,
    target: str,
    selection_override: bool,
    idempotency_key: str | None = None,
    reason: str,
    actor: str,
    idempotency_key_prefix: str | None = None,
    reused_owner: list[str] | None = None,
):
    """Prepare a full-analysis input, then issue the durable admin command.

    Every synchronous SQLite step runs off the event loop: this coroutine is
    reached from the request path *and* from the per-minute landing round, and
    a burst of episodes must never stall the scheduler or the health check
    (issue #68). The publisher transcript is fetched at most once per call, and
    the ASR source-audio fallback re-applies the admission/capacity gate before
    any download.
    """

    if target == "full_analysis":

        def _require() -> None:
            with Session(db_sink.engine) as session:
                podcast_processing_admin_service.require_full_analysis_authority(
                    session,
                    episode_id=episode_id,
                    target=target,
                )
                podcast_processing_admin_service.require_full_analysis_llm(
                    session, target
                )

        await asyncio.to_thread(_require)

    def enqueue():
        return podcast_processing_admin_service.request_processing(
            db_sink.engine,
            podcast_processing_providers,
            settings.podcast,
            episode_id=episode_id,
            target=target,
            selection_override=selection_override,
            idempotency_key=idempotency_key,
            idempotency_key_prefix=idempotency_key_prefix,
            reason=reason,
            actor=actor,
            reused_owner=reused_owner,
        )

    publisher_failure: BaseException | None = None

    async def _ingest_publisher_transcript() -> bool:
        nonlocal publisher_failure
        try:
            async with httpx.AsyncClient() as client:
                await podcast_publisher_transcript_service.ingest_publisher_transcript(
                    db_sink.engine,
                    episode_id=episode_id,
                    config=settings.podcast,
                    client=client,
                )
        except podcast_publisher_transcript_service.PublisherTranscriptError as exc:
            publisher_failure = exc
            return False
        return True

    locator_revision = (
        await asyncio.to_thread(
            podcast_publisher_transcript_service.publisher_transcript_refresh_revision,
            db_sink.engine,
            episode_id=episode_id,
        )
        if target == "full_analysis"
        else None
    )
    publisher_attempted = False
    if locator_revision:
        publisher_attempted = True
        await _ingest_publisher_transcript()
    try:
        return await asyncio.to_thread(enqueue)
    except podcast_processing_admin_service.PodcastAdminError as exc:
        if target != "full_analysis" or exc.code != "podcast_artifact_not_ready":
            raise
    publisher_ready = False
    if not publisher_attempted:
        publisher_ready = await _ingest_publisher_transcript()
    if not publisher_ready:
        # A failed publisher fetch must not inherit the free transcript's
        # eligibility and silently cross into paid ASR.  Only the independent
        # show-notes score can authorize that fallback.
        if (
            not selection_override
            and not await asyncio.to_thread(_podcast_asr_fallback_eligible, episode_id)
        ):
            transient = _publisher_transcript_failure_is_transient(publisher_failure)
            raise podcast_processing_admin_service.PodcastAdminError(
                (
                    "podcast_publisher_transcript_unavailable"
                    if transient
                    else "podcast_selection_required"
                ),
                status_code=503 if transient else 409,
                message=(
                    "发布方逐字稿不可用，且简介初评未达到付费 ASR 处理线 "
                    f"{podcast_premium_service.INITIAL_PROCESSING_THRESHOLD:.1f}"
                ),
            )
        # ASR fallback: re-apply the gate *before* touching the network or disk.
        if not await asyncio.to_thread(_podcast_asr_admission_ready):
            raise podcast_landing_service.PodcastLandingGated("asr_admission_not_ready")
        download_limit = await asyncio.to_thread(
            _podcast_episode_download_limit, episode_id
        )
        if not await asyncio.to_thread(podcast_artifact_store.has_capacity, download_limit):
            raise podcast_landing_service.PodcastLandingGated("artifact_store_capacity")
        try:

            def _max_audio_seconds() -> int:
                with Session(db_sink.engine) as session:
                    return podcast_speech_config_service.resolve_config(
                        session
                    ).asr_max_audio_seconds_per_file

            max_audio_seconds_per_file = await asyncio.to_thread(_max_audio_seconds)
            await podcast_source_media_service.validate_source_media(
                db_sink.engine,
                podcast_artifact_store,
                episode_id=episode_id,
                podcast_config=settings.podcast,
                storage_config=settings.podcast_artifacts,
                max_audio_seconds_per_file=max_audio_seconds_per_file,
                client_factory=httpx.AsyncClient,
            )
        except podcast_source_media_service.SourceMediaError as exc:
            from services.podcast_source_media import (
                SourceMediaConflict, SourceMediaFetchFailed, SourceMediaNotFound,
                SourceMediaTimeout, SourceMediaTooLarge, SourceMediaTooLong,
            )

            mapping = (
                (SourceMediaNotFound, 404, "podcast_not_found"),
                (SourceMediaTooLarge, 413, "podcast_source_media_too_large"),
                (SourceMediaTooLong, 422, "podcast_source_media_too_long"),
                (SourceMediaTimeout, 504, "podcast_source_media_timeout"),
                (SourceMediaFetchFailed, 502, "podcast_source_media_fetch_failed"),
                (SourceMediaConflict, 409, "podcast_processing_conflict"),
            )
            for kind, status, code in mapping:
                if isinstance(exc, kind):
                    raise podcast_processing_admin_service.PodcastAdminError(
                        code, status_code=status, message=str(exc)
                    ) from exc
            raise
        except PodcastStageDenied as exc:
            raise podcast_processing_admin_service.PodcastAdminError(
                "podcast_stage_denied", status_code=403, message=str(exc)
            ) from exc
        except PodcastArtifactError as exc:
            from services.podcast_artifacts import (
                PodcastArtifactConflict, PodcastArtifactNotFound,
                PodcastArtifactProbeUnavailable, PodcastArtifactStorageFull,
                PodcastArtifactTooLarge, PodcastArtifactUnsupportedMedia,
            )

            mapping = (
                (PodcastArtifactStorageFull, 507, "podcast_storage_full"),
                (PodcastArtifactTooLarge, 413, "podcast_source_media_too_large"),
                (PodcastArtifactProbeUnavailable, 503, "podcast_provider_unavailable"),
                (PodcastArtifactUnsupportedMedia, 415, "podcast_artifact_invalid"),
                (PodcastArtifactNotFound, 404, "podcast_not_found"),
                (PodcastArtifactConflict, 409, "podcast_processing_conflict"),
            )
            for kind, status, code in mapping:
                if isinstance(exc, kind):
                    raise podcast_processing_admin_service.PodcastAdminError(
                        code, status_code=status, message=str(exc)
                    ) from exc
            raise podcast_processing_admin_service.PodcastAdminError(
                "podcast_artifact_invalid", status_code=400, message=str(exc)
            ) from exc
    return await asyncio.to_thread(enqueue)


@dataclass(frozen=True)
class PodcastLandingCandidate:
    episode_id: str
    revision: str
    # True when no local input exists and no publisher transcript locator is
    # known: landing would have to download the source audio for ASR.
    needs_source_media: bool
    # Bytes a source-media validation would need to reserve.
    download_limit: int


@dataclass
class PodcastLandingResolution:
    """Explicit per-id outcome so the scheduler never leaves a stale due state behind."""

    candidates: list[PodcastLandingCandidate] = field(default_factory=list)
    settled: list[str] = field(default_factory=list)
    failed: dict[str, BaseException] = field(default_factory=dict)


def _resolve_podcast_landing_candidate(
    session: Session, article_id: str
) -> PodcastLandingCandidate | None:
    episode = session.get(ArticleRecord, article_id)
    if episode is None or episode.content_type != "podcast_episode":
        return None
    source = session.get(SourceConfigRecord, episode.source_id)
    if (
        source is not None
        and bool((source.owner_username or "").strip())
        and (source.retired_at is not None or not source.is_active)
    ):
        return None
    analysis = session.get(ArticleAnalysisRecord, article_id)
    initial_candidate = (
        analysis is not None
        and analysis.status == "succeeded"
        and analysis.analysis_basis == "podcast_show_notes"
        and podcast_premium_service.initial_score(analysis) is not None
        and podcast_premium_service.initial_score(analysis)
        >= podcast_full_analysis_service.INITIAL_PROCESSING_THRESHOLD
    )
    transcript_result = bool(
        analysis is not None
        and analysis.status == "succeeded"
        and analysis.analysis_basis in {"publisher_transcript", "asr_transcript"}
    )
    locator_revision = (
        podcast_publisher_transcript_service.publisher_transcript_refresh_revision(
            db_sink.engine, episode_id=article_id
        )
    )
    publisher_candidate = locator_revision is not None
    if not initial_candidate and not transcript_result and not publisher_candidate:
        return None
    needs_source_media = False
    try:
        selected = podcast_processing_admin_service.select_full_analysis_input(
            db_sink.engine,
            episode_id=article_id,
        )
    except podcast_processing_admin_service.PodcastAdminError as exc:
        if (
            (not initial_candidate and not publisher_candidate)
            or exc.code != "podcast_artifact_not_ready"
        ):
            return None
        # No local input yet: the revision must still move when the publisher
        # locator (or the enclosure itself) changes, never a constant.
        enclosure_hash = ""
        try:
            enclosure_hash = podcast_source_media_service.enclosure_snapshot(
                episode
            ).locator_hash
        except podcast_source_media_service.SourceMediaError:
            enclosure_hash = ""
        revision = "prepare:" + (locator_revision or enclosure_hash or "")[:16]
        needs_source_media = not publisher_candidate
    else:
        if (
            transcript_result
            and not locator_revision
            and selected.artifact_id == analysis.transcript_artifact_id
        ):
            return None
        if (
            not locator_revision
            and podcast_processing_admin_service.transcript_is_owned_by_live_processing(
                session, episode_id=article_id, artifact_id=selected.artifact_id
            )
        ):
            # 在途的那一单会自己分析这份转写;等它落定后上面那条判断自然成立。
            # 它若最终失败,下一轮巡检再把这份转写当作候选。
            # 有待刷新的发布方逐字稿(locator_revision)时不拦:此刻选中的还是旧
            # 转写,新文本要等入队流程把它取回来才成为输入;正式入队处会对最终
            # 选定的输入再判一次。
            return None
        revision = (locator_revision or selected.content_hash)[:16]
    return PodcastLandingCandidate(
        article_id,
        revision,
        needs_source_media,
        _podcast_episode_download_limit(article_id),
    )


def collect_podcast_landing_candidates(
    article_ids: List[str],
) -> PodcastLandingResolution:
    """Resolve every id to eligible / settled / failed (sync, off-loop)."""

    resolution = PodcastLandingResolution()
    with Session(db_sink.engine) as session:
        for article_id in article_ids:
            try:
                candidate = _resolve_podcast_landing_candidate(session, article_id)
            except Exception as exc:  # noqa: BLE001 - one broken row must not stall the round
                resolution.failed[article_id] = exc
                continue
            if candidate is None:
                resolution.settled.append(article_id)
            else:
                resolution.candidates.append(candidate)
    return resolution


@dataclass(frozen=True)
class PodcastLandingGate:
    runtime_code: str | None
    asr_admission_ready: bool
    reservable_bytes: int  # min(quota headroom, disk headroom above minimum_free)


def podcast_landing_gate() -> PodcastLandingGate:
    """Round-level gate, evaluated once per round.

    ``runtime_code`` is an admin error code when full analysis cannot be
    enqueued at all (processing disabled, target/registry not ready); the round
    then skips without touching per-episode state. The other two fields decide
    whether an episode that still needs its source audio downloaded has any
    chance: ASR *admission* (stricter than poll readiness) must be possible and
    the artifact store must have room (quota *and* disk minimum-free line) for
    that episode's download limit.
    """

    runtime_code = podcast_processing_admin_service.runtime_blocking_code(
        settings.podcast, podcast_processing_providers, "full_analysis"
    )
    if runtime_code is not None:
        return PodcastLandingGate(runtime_code, False, 0)
    asr_ready = _podcast_asr_admission_ready()
    try:
        remaining = podcast_artifact_store.reservable_bytes()
    except Exception:  # noqa: BLE001 - a broken store must not crash the round
        remaining = 0
    return PodcastLandingGate(None, bool(asr_ready), remaining)


PODCAST_LANDING_JOB_ID = "podcast_landing"


def _podcast_landing_now() -> datetime.datetime:
    """Injection point for tests; the round timestamps state with one clock."""

    return datetime.datetime.now(datetime.timezone.utc)


def _persist_podcast_landing_state(state: dict) -> None:
    """Checkpoint the whole (small) state map; retried once on a transient DB error."""

    for attempt in (1, 2):
        try:
            with Session(db_sink.engine) as session:
                podcast_landing_service.save_state(session, state)
                session.commit()
            return
        except Exception:  # noqa: BLE001 - second attempt decides
            if attempt == 2:
                raise
            time.sleep(0.2)


async def execute_podcast_landing_job() -> dict[str, int]:
    """One bounded landing round (issue #68).

    Considers analyses updated after the composite cursor, due retries from the
    failure memory and one rotating sweep page; every id resolves to eligible /
    settled / failed so no stale due-state survives; each outcome is
    checkpointed immediately; everything synchronous runs in worker threads.
    """

    stats = {
        "scanned": 0, "swept": 0, "eligible": 0, "settled": 0, "resolve_failed": 0,
        "attempted": 0, "succeeded": 0, "failed": 0, "gated": 0, "skipped": 0,
    }
    try:
        with Session(db_sink.engine) as session:
            llm_config = daily_brief_service.resolve_llm_config(session)
        if not llm_config.configured:
            return stats
        gate = await asyncio.to_thread(podcast_landing_gate)
        if gate.runtime_code is not None:
            return stats
        now = _podcast_landing_now()

        def _load():
            with Session(db_sink.engine) as session:
                state = podcast_landing_service.load_state(session)
                cursor = podcast_landing_service.load_cursor(session)
                sweep_after = podcast_landing_service.load_sweep_cursor(session)
                new_ids, next_cursor = podcast_landing_service.scan_new_candidates(
                    session, cursor
                )
                sweep_ids, next_sweep = podcast_landing_service.scan_sweep_page(
                    session, sweep_after
                )
            return state, new_ids, next_cursor, sweep_ids, next_sweep

        state, new_ids, next_cursor, sweep_ids, next_sweep = await asyncio.to_thread(_load)
        stats["scanned"] = len(new_ids)
        stats["swept"] = len(sweep_ids)
        due_ids = podcast_landing_service.due_retries(state, now)
        ids = podcast_landing_service.dedupe_preserving_order(new_ids, due_ids, sweep_ids)
        resolution = (
            await asyncio.to_thread(collect_podcast_landing_candidates, ids)
            if ids
            else PodcastLandingResolution()
        )
        stats["eligible"] = len(resolution.candidates)
        stats["settled"] = len(resolution.settled)
        stats["resolve_failed"] = len(resolution.failed)

        checkpoint_lock = asyncio.Lock()
        dirty = False

        async def _checkpoint() -> None:
            async with checkpoint_lock:
                await asyncio.to_thread(_persist_podcast_landing_state, dict(state))

        for episode_id in resolution.settled:
            if episode_id in state:
                podcast_landing_service.record_settled(state, episode_id)
                dirty = True
        for episode_id, exc in resolution.failed.items():
            podcast_landing_service.record_failure(
                state,
                episode_id,
                str((state.get(episode_id) or {}).get("revision") or ""),
                podcast_landing_service.FailureClass(
                    podcast_landing_service.KIND_TRANSIENT, type(exc).__name__
                ),
                now,
            )
            dirty = True
            _dorami_logger.warning(
                "Podcast 全文处理候选解析失败 episode=%s (%s)", episode_id, type(exc).__name__
            )

        runnable: list[PodcastLandingCandidate] = []
        for candidate in resolution.candidates:
            if not podcast_landing_service.is_allowed(
                state, candidate.episode_id, candidate.revision, now
            ):
                stats["skipped"] += 1
                continue
            if candidate.needs_source_media:
                blocked = None
                if not gate.asr_admission_ready:
                    blocked = "asr_admission_not_ready"
                elif candidate.download_limit > gate.reservable_bytes:
                    blocked = "artifact_store_capacity"
                if blocked is not None:
                    podcast_landing_service.record_gated(
                        state, candidate.episode_id, candidate.revision, blocked, now
                    )
                    stats["gated"] += 1
                    dirty = True
                    continue
            runnable.append(candidate)
        if dirty:
            await _checkpoint()

        semaphore = asyncio.Semaphore(podcast_landing_service.MAX_CONCURRENCY)

        async def _run(candidate: PodcastLandingCandidate) -> None:
            async with semaphore:
                # 正式入队若只是复用了拥有这份转写的在途处理单,它的 id 会记在这里。
                reused_owner: list[str] = []
                try:
                    await enqueue_podcast_processing_with_input(
                        episode_id=candidate.episode_id,
                        target="full_analysis",
                        selection_override=False,
                        # The key is derived inside request_processing's lock from
                        # the input it actually selects (issue #68 round 2): a
                        # restart re-resolving the same input replays the same
                        # record instead of colliding with it.
                        idempotency_key_prefix=f"full-analysis:auto:{candidate.episode_id}",
                        reason="简介初评达到全文处理线",
                        actor="system",
                        reused_owner=reused_owner,
                    )
                except Exception as exc:  # noqa: BLE001 - remembered, retried with backoff
                    failure = podcast_landing_service.classify_failure(exc)
                    entry = podcast_landing_service.record_failure(
                        state, candidate.episode_id, candidate.revision, failure, now
                    )
                    stats["failed"] += 1
                    _dorami_logger.warning(
                        "Podcast 全文处理未启动 episode=%s code=%s kind=%s attempts=%s retry_at=%s",
                        candidate.episode_id,
                        failure.code,
                        entry["kind"],
                        entry["attempts"],
                        entry["retry_at"],
                    )
                else:
                    # Re-resolve so the remembered revision equals what the next
                    # sweep will compute (prepare:<loc> becomes the selected
                    # input's hash once a transcript/snapshot exists).
                    final = await asyncio.to_thread(
                        collect_podcast_landing_candidates, [candidate.episode_id]
                    )
                    if reused_owner:
                        # 没有为这份输入新建处理单。重解析若仍给出候选,说明那一单
                        # 此刻已不在途(刚失败),这个候选还没人接:不能记成「已入队」
                        # ——那条记忆会让同一 revision 永远被跳过。什么都不记,下一轮
                        # 再看(那一单还在途时巡检侧会直接放过,不会反复入队)。
                        pass
                    elif final.candidates:
                        podcast_landing_service.record_enqueued(
                            state, candidate.episode_id, final.candidates[0].revision, now
                        )
                    elif final.failed:
                        # A transient re-resolution failure must not erase the
                        # memory; keep the candidate revision, the sweep will
                        # re-resolve and the stable key makes replay harmless.
                        podcast_landing_service.record_enqueued(
                            state, candidate.episode_id, candidate.revision, now
                        )
                        _dorami_logger.warning(
                            "Podcast 全文处理入队后重解析失败 episode=%s (%s)",
                            candidate.episode_id,
                            type(next(iter(final.failed.values()))).__name__,
                        )
                    else:
                        podcast_landing_service.record_settled(state, candidate.episode_id)
                    stats["succeeded"] += 1
                await _checkpoint()

        stats["attempted"] = len(runnable)
        if runnable:
            await asyncio.gather(*(_run(candidate) for candidate in runnable))

        podcast_landing_service.prune_state(state, now)

        def _persist_cursors() -> None:
            with Session(db_sink.engine) as session:
                podcast_landing_service.save_state(session, state)
                podcast_landing_service.save_cursor(session, next_cursor)
                podcast_landing_service.save_sweep_cursor(session, next_sweep)
                session.commit()

        await asyncio.to_thread(_persist_cursors)
        if stats["gated"]:
            _dorami_logger.info(
                "Podcast 全文处理本轮守门跳过 %s 集(ASR 未就绪或产物库无余量),%ss 后再看",
                stats["gated"],
                podcast_landing_service.GATE_RECHECK_SECONDS,
            )
    except Exception as exc:  # noqa: BLE001 - scheduler jobs never stop collection
        _dorami_logger.warning("Podcast 全文处理自动入队轮次失败: %s", exc)
    return stats


def schedule_personal_digest_trigger(callback, *args) -> None:
    """Run synchronous SQLite fan-out away from the async HTTP middleware."""

    async def _run() -> None:
        try:
            await asyncio.to_thread(callback, *args)
        except Exception:  # noqa: BLE001 - periodic lifecycle scan is the backstop
            _dorami_logger.warning("个人早报当日 revision 触发失败", exc_info=True)

    task = asyncio.create_task(_run())
    _PERSONAL_DIGEST_TRIGGER_TASKS.add(task)
    task.add_done_callback(_PERSONAL_DIGEST_TRIGGER_TASKS.discard)


def queue_article_analysis_after_commit(article_ids: List[str]) -> int:
    """Queue newly eligible analyses and return how many were actually enqueued.

    This is a best-effort post-commit hook; the periodic seven-day scan remains
    the backstop.  Existing/current, ineligible and remote-authority rows are not
    counted, so collection feedback never claims work that was not queued.
    """

    if not article_ids:
        return 0
    try:
        with Session(db_sink.engine) as session:
            if not article_analysis_service.read_feature_flag(
                session,
                article_analysis_service.ARTICLE_ANALYSIS_ENABLED_KEY,
                default=False,
            ):
                return 0
            queued_count = 0
            for article_id in dict.fromkeys(article_ids):
                outcome = article_analysis_service.queue_article_analysis(session, article_id)
                if outcome in {"created", "invalidated"}:
                    queued_count += 1
            session.commit()
            return queued_count
    except Exception as exc:  # noqa: BLE001 - analysis never rolls back an article write
        _dorami_logger.warning("文章分析入队失败，将由补偿扫描恢复: %s", exc)
        return 0


def schedule_media_prefetch(article_ids: List[str]) -> None:
    """抓取入库钩子：异步预取新文章正文里的外链图片，绝不阻塞抓取主流程。

    用户自定源(v3.40)豁免预取——实测媒体是存储大头(258MB vs 主库 125MB),自定源
    的图走 /api/media/proxy 首次打开按需缓存,没人看的文章零媒体成本。
    """
    store = media_store
    if store is None or not article_ids:
        return
    try:
        with Session(db_sink.engine) as session:
            rows = session.exec(
                select(ArticleRecord.id, ArticleRecord.source_id).where(
                    ArticleRecord.id.in_(article_ids)
                )
            ).all()
        article_ids = [
            str(rid) for rid, rsrc in rows
            if not user_sources_service.is_user_source(str(rsrc or ""))
        ]
    except Exception:  # noqa: BLE001 - 豁免判定失败时按原名单预取(宁多缓存不误阻断)
        pass
    if not article_ids:
        return

    async def _run() -> None:
        try:
            counts = await store.prefetch_articles(
                article_ids, concurrency=settings.media.prefetch_concurrency
            )
            if counts.get("cached"):
                await asyncio.to_thread(
                    media_derivatives_service.enqueue_for_articles, store, article_ids
                )
            if counts.get("cached") or counts.get("failed"):
                logging.getLogger("dorami.media").info(
                    "📦 媒体预取完成: %d 篇文章, 缓存 %d, 失败 %d",
                    counts["articles"], counts["cached"], counts["failed"],
                )
        except Exception:  # noqa: BLE001
            logging.getLogger("dorami.media").warning("媒体预取任务异常", exc_info=True)

    task = asyncio.create_task(_run())
    _MEDIA_PREFETCH_TASKS.add(task)
    task.add_done_callback(_MEDIA_PREFETCH_TASKS.discard)


# 精确 Route 而非 mount：Mount 的正则不含无斜杠路径，/mcp 会被外层 307 重定向。
# add_route 是 FastAPI 公开 API，且 Route 不进 OpenAPI schema（与 mount 一致）。
for _mcp_path in ("/mcp", "/mcp/"):
    app.add_route(_mcp_path, _mcp_gate, methods=["GET", "POST", "DELETE"])
app.include_router(skill_router)
# 阶段1：按域迁出的 Router（路径保持不变；鉴权仍由中间件统一强制）。
app.include_router(accounts_router.router)
app.include_router(admin_router.router)
app.include_router(daily_brief_router.router)
app.include_router(generation_flows_router.router)
app.include_router(reader_router.router)
app.include_router(ingest_router.router)
app.include_router(ingest_push_router.router)
app.include_router(subscriptions_router.router)
app.include_router(interests_router.router)
app.include_router(personal_briefs_router.router)
app.include_router(admin_reader_briefs_router.router)
app.include_router(taxonomy_router.router)
app.include_router(taxonomy_review_router.router)
app.include_router(analysis_ops_router.router)
app.include_router(articles_router.router)
app.include_router(monitoring_router.router)
app.include_router(x_api_router.router)
app.include_router(source_configs_router.router)
app.include_router(archive_sync_router.router)
app.include_router(collection_router.router)
app.include_router(stats_router.router)
app.include_router(fetchers_router.router)
app.include_router(media_router.router)
app.include_router(podcasts_router.router)
app.include_router(podcast_processing_router.router)
app.include_router(feedback_router.router)
app.include_router(announcements_router.router)
app.include_router(remote_sync_router.router)
app.include_router(share_router.router)
app.include_router(events_router.router)

scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")
RANKING_JOB_ID = "reader_rankings"
# Daily, after retention cleanup, on every role. Receipts are node-local.
TTS_RECEIPT_RECLAIM_JOB_ID = "tts_receipt_reclaim"
TTS_RECEIPT_RECLAIM_CRON = "45 4 * * *"


async def execute_storage_maintenance_job():
    # Avoid touching a different database when embedded hosts/tests replace it.
    backup = storage_backup_service if str(db_sink.engine.url) == storage_backup_service.database_url else None
    await asyncio.to_thread(maintain_storage, _object_stores(), backup)


def reload_storage_schedule():
    enabled = any(store.enabled and store.config.cache_enabled for store in _object_stores())
    if enabled or settings.backup.enabled:
        scheduler.add_job(execute_storage_maintenance_job, "interval", seconds=60,
                          id="storage_maintenance", replace_existing=True, max_instances=1,
                          **interval_job_options(seconds=60))
    elif scheduler.get_job("storage_maintenance"):
        scheduler.remove_job("storage_maintenance")


async def execute_ranking_snapshot_job(current_cutoff: bool = False):
    """Build a ranking snapshot off-loop, frozen for cron or current for catch-up."""

    try:
        snapshot = await asyncio.to_thread(
            rankings_service.build_snapshot,
            db_sink.engine,
            current_cutoff=current_cutoff,
        )
        _dorami_logger.info(
            "读者榜单快照已生成 date=%s status=%s",
            snapshot.snapshot_date,
            snapshot.status,
        )
    except Exception:  # noqa: BLE001 - the next cron/restart catch-up retries it
        _dorami_logger.exception("读者榜单快照生成失败")


def reload_ranking_schedule() -> None:
    """Install the all-role, idempotent 07:00 Asia/Shanghai ranking job."""

    add_cron_job(RANKING_JOB_ID, execute_ranking_snapshot_job, "0 7 * * *", [])


EVENT_ASSIGNMENT_SWEEP_JOB_ID = "event_assignment_sweep"
EVENT_ASSIGNMENT_SWEEP_MINUTES = 10


async def execute_event_rank_snapshot_job():
    """事件热点榜日快照(issue #121;#221 起 7 天 / 近 2 天各一份):按当下榜单落 event_rank_snapshots,供 previous_rank。"""

    try:
        result = await asyncio.to_thread(event_board_service.build_rank_snapshot, db_sink.engine)
        _dorami_logger.info(
            "事件热点榜快照已生成 date=%s count=%s",
            result.get("snapshot_date"),
            result.get("count"),
        )
    except Exception:  # noqa: BLE001 - 下一次 cron 自会重试,快照缺席只影响 previous_rank
        _dorami_logger.exception("事件热点榜快照生成失败")


def _event_assignment_entry():
    """``services.event_assignment.assign_pending`` 的守卫式取用:模块 / 函数缺席时返回 None。"""

    try:
        module = importlib.import_module("services.event_assignment")
    except ImportError:
        return None
    return getattr(module, "assign_pending", None)


async def execute_event_assignment_sweep_job():
    """事件分配 10 分钟兜底(issue #121 §3):分析周期末尾那次调用漏掉的 pending 由这里补扫。"""

    assign_pending = _event_assignment_entry()
    if assign_pending is None:
        _dorami_logger.debug("事件分配服务未就绪,跳过兜底扫描")
        return

    def _run():
        with Session(db_sink.engine) as session:
            llm_config = daily_brief_service.resolve_llm_config(session)
        return assign_pending(db_sink.engine, llm_config)

    try:
        await asyncio.to_thread(_run)
    except Exception as exc:  # noqa: BLE001 - 分配失败只影响 ledger 重试,不影响分析与采集
        _dorami_logger.warning("事件分配兜底扫描失败: %s", exc)


def reload_event_board_schedule() -> None:
    """全角色幂等注册事件热点榜 07:00 Asia/Shanghai 日快照(经 add_cron_job,自带 5 分钟宽限 + coalesce)。"""

    add_cron_job(
        event_board_service.SNAPSHOT_JOB_ID,
        execute_event_rank_snapshot_job,
        event_board_service.SNAPSHOT_CRON,
        [],
    )


COLLECTION_FETCH_CONCURRENCY = 4
PODCAST_ASR_WORKER_JOB_ID = "podcast_asr_worker"


# ==================== 管理员登录与会话 ====================
AUTH_COOKIE_NAME = settings.auth.cookie_name
AUTH_SESSION_SECONDS = settings.auth.session_seconds
# 账户已迁移到数据库（UserRecord）托管：登录与每请求会话校验均查库；ini 不再承载
# 账户名单，首启空表由 seed_root_admin_if_empty 自动种根管理员。AUTH_SECRET 与订阅/聚合令牌
# helper 现以 api.tokens 为单一来源（上方 import re-export），保持原推导以兼容历史令牌。


class AuthLoginParams(BaseModel):
    username: str
    password: str


class ChangePasswordParams(BaseModel):
    current_password: str
    new_password: str


class AvatarUpdateParams(BaseModel):
    # data:image/* base64 URL；空字符串或 null 表示清除头像。
    avatar: Optional[str] = None


class PreferencesUpdateParams(BaseModel):
    # 登录默认落地界面：console（管理台）| reader（阅读器）。
    default_surface: Optional[str] = None
    prefer_chinese_titles: Optional[StrictBool] = None


def _auth_cookie_secure() -> bool:
    return settings.auth.cookie_secure


def _b64encode_json(data: Dict[str, Any]) -> str:
    raw = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode_json(raw_value: str) -> Dict[str, Any]:
    padded = raw_value + "=" * (-len(raw_value) % 4)
    decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
    return json.loads(decoded.decode("utf-8"))


def _sign_auth_payload(payload: str) -> str:
    return hmac.new(AUTH_SECRET.encode("utf-8"), payload.encode("ascii"), hashlib.sha256).hexdigest()


def create_auth_token(username: str, role: str, epoch: str = "") -> str:
    payload = _b64encode_json({
        "sub": username,
        "role": role,
        # 会话世代（M04）：与 users.session_epoch 绑定，改密/删号重建即吊销。
        "gen": epoch,
        "exp": int(time.time()) + AUTH_SESSION_SECONDS,
    })
    return f"{payload}.{_sign_auth_payload(payload)}"


def read_auth_token(token: Optional[str]) -> Optional[Dict[str, Any]]:
    if not token or "." not in token:
        return None
    payload, signature = token.rsplit(".", 1)
    if not hmac.compare_digest(signature, _sign_auth_payload(payload)):
        return None
    try:
        data = _b64decode_json(payload)
    except (ValueError, json.JSONDecodeError):
        return None
    if int(data.get("exp", 0)) < int(time.time()):
        return None
    # 账户必须仍存在、处于启用状态，且角色与 token 内一致；否则会话立即失效
    # （管理员停用/删除/改角色后，对应 cookie 在下一次请求即被吊销）。
    # 会话世代（M04）：token 内 gen 必须等于 users.session_epoch——密码重置后旧
    # Cookie 立即失效；删号后同名重建的新行世代随机，旧 Cookie 不复活。存量行
    # 世代为 ""、历史 token 无 gen 字段，二者按 "" 对齐（升级不强制全员重登）。
    with Session(db_sink.engine) as session:
        if data.get("role") == accounts_service.GUEST_ROLE:
            return data if _guest_token_valid(session, data) else None
        record = accounts_service.get_active_user(session, data.get("sub"))
        if record is None or data.get("role") != record.role:
            return None
        if str(data.get("gen") or "") != (record.session_epoch or ""):
            return None
    return data


def _guest_token_valid(session: Session, data: Dict[str, Any]) -> bool:
    """游客令牌(issue #213):sub 是访客身份;保留账号启用、世代一致、总闸开、本部署承担读者面。

    关总闸 = 停用保留账号并轮换世代,既有游客会话在下一次请求即失效(回 401 → 前端回登录页)。
    """
    if not guest_access_service.visitor_id_of(data.get("sub")):
        return False
    if not runtime_reader_enabled() or not guest_access_service.guest_access_enabled(session):
        return False
    record = accounts_service.get_active_user(session, accounts_service.GUEST_USERNAME)
    if record is None or record.role != accounts_service.GUEST_ROLE:
        return False
    return str(data.get("gen") or "") == (record.session_epoch or "")


# 访客 id 长效 Cookie:同一浏览器回来沿用同一访客身份(已读 / 额度 / 统计连续),签名防伪造。
GUEST_VISITOR_COOKIE_NAME = f"{AUTH_COOKIE_NAME}_vid"
GUEST_VISITOR_COOKIE_SECONDS = 365 * 86400


def _sign_visitor_id(visitor_id: str) -> str:
    return f"{visitor_id}.{_sign_auth_payload(f'guest-vid:{visitor_id}')}"


def read_guest_visitor_cookie(request: Request) -> Optional[str]:
    raw = request.cookies.get(GUEST_VISITOR_COOKIE_NAME) or ""
    if "." not in raw:
        return None
    visitor_id, signature = raw.rsplit(".", 1)
    if not guest_access_service.valid_visitor_id(visitor_id):
        return None
    expected = _sign_visitor_id(visitor_id).rsplit(".", 1)[1]
    return visitor_id if hmac.compare_digest(signature, expected) else None


def set_guest_visitor_cookie(response: Response, visitor_id: str) -> None:
    response.set_cookie(
        key=GUEST_VISITOR_COOKIE_NAME,
        value=_sign_visitor_id(visitor_id),
        max_age=GUEST_VISITOR_COOKIE_SECONDS,
        httponly=True,
        secure=_auth_cookie_secure(),
        samesite="lax",
        path="/",
    )


def session_visitor_id(session: Optional[Dict[str, Any]]) -> Optional[str]:
    """游客会话 → 访客 id;非游客会话 None。"""
    if not session or session.get("role") != accounts_service.GUEST_ROLE:
        return None
    return guest_access_service.visitor_id_of(session.get("sub"))


def is_guest_session(session: Optional[Dict[str, Any]]) -> bool:
    return bool(session) and session.get("role") == accounts_service.GUEST_ROLE


_AUTH_SESSION_UNSET = object()


def current_auth_session(request: Request) -> Optional[Dict[str, Any]]:
    """Resolve the account once per request and reuse it downstream.

    The authentication middleware validates every protected request before FastAPI
    opens route dependencies.  Several synchronous routes also ask for the current
    account after their database dependency has checked out a connection.  Doing a
    second account lookup there can exhaust a small SQLite pool during the initial
    dashboard fan-out: every route holds one connection while waiting for another.
    Request state is isolated by Starlette, so caching both successful and failed
    validation here preserves revocation semantics across requests while avoiding
    that nested checkout.
    """
    cached = getattr(request.state, "dorami_auth_session", _AUTH_SESSION_UNSET)
    if cached is not _AUTH_SESSION_UNSET:
        return cached
    resolved = read_auth_token(request.cookies.get(AUTH_COOKIE_NAME))
    request.state.dorami_auth_session = resolved
    return resolved


def current_admin_session(request: Request) -> Optional[Dict[str, Any]]:
    return current_auth_session(request)


def current_username(request: Request) -> str:
    session = current_auth_session(request)
    return str(session.get("sub")) if session else ""


def set_auth_cookie(response: Response, username: str, role: str, epoch: str = "") -> None:
    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=create_auth_token(username, role, epoch),
        max_age=AUTH_SESSION_SECONDS,
        httponly=True,
        secure=_auth_cookie_secure(),
        samesite="lax",
        path="/",
    )


def clear_auth_cookie(response: Response) -> None:
    response.delete_cookie(key=AUTH_COOKIE_NAME, path="/", samesite="lax")


def is_public_auth_path(path: str) -> bool:
    return path in {"/api/auth/login", "/api/auth/logout", "/api/auth/session", "/api/auth/guest"}


PUBLIC_HEALTH_PATH = "/api/health"


def is_public_health_path(path: str) -> bool:
    """部署探针(issue #102):免鉴权、exact 路径、与 auth 公开路径同级短路——不用前缀,
    `/api/healthz`、`/api/health/x` 照旧 401;也不受 runtime role 的 surface 门控影响。"""
    return path == PUBLIC_HEALTH_PATH


def is_public_subscription_path(path: str) -> bool:
    # 所有 /api/public/* 消费端（按订阅令牌 / 个人聚合令牌鉴权）均无需登录会话。
    return path == "/api/public" or path.startswith("/api/public/")


@app.middleware("http")
async def require_admin_session(request: Request, call_next):
    if request.method != "OPTIONS" and request.url.path in BRIEFS_PATHS:
        async def _protected(req: Request):
            return await _require_admin_session_impl(req, call_next)

        return await admin_reader_briefs_router.handle_request(
            request, _protected, current_auth_session
        )
    return await _require_admin_session_impl(request, call_next)


async def _require_admin_session_impl(request: Request, call_next):
    path = request.url.path
    if request.method == "OPTIONS" or is_public_auth_path(path) or is_public_health_path(path):
        return await call_next(request)
    if is_public_subscription_path(path):
        disabled_surface = disabled_runtime_surface(path)
        if disabled_surface:
            return StarletteJSONResponse(
                {
                    "detail": (
                        f"{disabled_surface} API surface is disabled for runtime role "
                        f"'{runtime_role()}'"
                    ),
                    **runtime_capabilities(),
                },
                status_code=403,
            )
        return await call_next(request)
    auth_session = current_auth_session(request)
    # 游客会话(issue #213)只走白名单:按请求真正落到的路由模板判,不在表里的一律 403 login_required
    # (含 /mcp 与全部管理 / 采集面);放行的请求按读者面继续走下面的 surface 判定。
    if is_guest_session(auth_session) and not guest_policy.guest_route_allowed(app.router.routes, request.scope):
        return StarletteJSONResponse(dict(guest_policy.LOGIN_REQUIRED_BODY), status_code=403)
    if path.startswith("/api/"):
        if auth_session is None:
            if _is_podcast_text_reader_path(path):
                return StarletteJSONResponse(
                    {
                        "code": "podcast_auth_required",
                        "message": "未登录或登录已过期",
                    },
                    status_code=401,
                    headers={
                        "Cache-Control": "private, no-store",
                        "Vary": "Cookie",
                    },
                )
            if _is_podcast_source_media_validation_path(path):
                return StarletteJSONResponse(
                    {
                        "code": "podcast_auth_required",
                        "message": "未登录或登录已过期",
                    },
                    status_code=401,
                )
            return StarletteJSONResponse({"detail": "未登录或登录已过期"}, status_code=401)
    disabled_surface = disabled_runtime_surface(path, auth_session)
    if disabled_surface is None and account_admin_required(path):
        if (auth_session or {}).get("role") != "admin":
            if _is_podcast_source_media_validation_path(path):
                return StarletteJSONResponse(
                    {
                        "code": "podcast_admin_required",
                        "message": "该操作需要管理员账号",
                    },
                    status_code=403,
                )
            return StarletteJSONResponse(
                {
                    "detail": "该操作需要管理员账号",
                    **runtime_capabilities(auth_session),
                },
                status_code=403,
            )
    if disabled_surface is None and root_admin_required(path) and not root_admin_session(auth_session):
        return StarletteJSONResponse(
            {
                "detail": "该操作仅限根管理员",
                **runtime_capabilities(auth_session),
            },
            status_code=403,
        )
    if disabled_surface is None and article_write_requires_collector(path, request.method):
        disabled_surface = None if collector_role_enabled(auth_session) else "collector"
    if disabled_surface is None and archive_import_requires_admin(path, request.method):
        if (auth_session or {}).get("role") != "admin":
            return StarletteJSONResponse(
                {
                    "detail": "该操作需要管理员账号",
                    **runtime_capabilities(auth_session),
                },
                status_code=403,
            )
    if disabled_surface:
        return StarletteJSONResponse(
            {
                "detail": (
                    f"{disabled_surface} API surface is disabled for runtime role "
                    f"'{runtime_role()}'"
                ),
                **runtime_capabilities(auth_session),
            },
            status_code=403,
        )

    audit_body = None
    normalized_method = request.method.upper()
    account_update_path = (
        path.startswith("/api/accounts/")
        and "/" not in path[len("/api/accounts/"):]
    )
    audit_rule_needs_body = (
        (normalized_method == "POST" and path == "/api/accounts")
        or (normalized_method == "POST" and path == "/api/accounts/batch")
        or (normalized_method == "POST" and path == "/api/admin/ingest/tokens")
        # 推送绑定与登记来源(issue #344):摘要要写是哪个源
        or (normalized_method == "POST" and path == "/api/admin/ingest/sources")
        or (
            normalized_method == "POST"
            and path.startswith("/api/admin/ingest/tokens/")
            and path.endswith("/bindings")
        )
        # 令牌「可以自己登记来源」的开关(issue #344 第二个 PR):摘要要写开还是关
        or (normalized_method == "PATCH" and path.startswith("/api/admin/ingest/tokens/"))
        or (normalized_method == "POST" and path == "/api/articles/batch-delete")
        # 生成流程的配置(issue #72):摘要要写开 / 关、cron 与改了哪些配置项
        or (
            normalized_method == "POST"
            and path.startswith("/api/generation-flows/")
            and path.endswith("/config")
        )
        or (normalized_method == "POST" and path == "/api/fetch/batch")
        or (normalized_method == "PUT" and path == "/api/admin/analysis/config")
        or (normalized_method == "POST" and path == "/api/admin/analysis/backfills")
        or (
            normalized_method in {"POST", "PATCH", "DELETE"}
            and (
                path.startswith("/api/admin/cms-tags")
                or path.startswith("/api/admin/cms-tag-candidates")
                or path.startswith("/api/admin/taxonomy/")
            )
        )
        or (normalized_method == "PUT" and account_update_path)
        or (
            normalized_method == "POST"
            and path == "/api/admin/ai-beta/global"
        )
        or (normalized_method == "PUT" and path == "/api/admin/guest/settings")
        or (
            normalized_method == "POST"
            and path == "/api/admin/reader-defaults"
        )
        or (
            normalized_method == "POST"
            and path.startswith("/api/admin/source-visibility/")
        )
        or (
            # 源的「本机分析」开关(issue #263):摘要要写开还是关
            normalized_method == "POST"
            and path.startswith("/api/admin/sources/")
            and path.endswith("/analysis")
        )
    )
    if (auth_session or {}).get("role") == "admin" and audit_rule_needs_body:
        try:
            raw_body = await request.body()
            if len(raw_body) <= 32 * 1024:
                parsed_body = json.loads(raw_body)
                if isinstance(parsed_body, dict):
                    audit_body = parsed_body
        except Exception:  # noqa: BLE001 - 审计体提取失败不得影响原请求
            audit_body = None

    response = await call_next(request)
    if (
        auth_session is not None
        and auth_session.get("role") == "admin"
        and admin_audit_service.should_audit(path, normalized_method)
    ):
        admin_audit_service.record_audit(
            db_sink.engine,
            username=auth_session["sub"],
            method=normalized_method,
            path=path,
            status_code=response.status_code,
            body=audit_body,
        )
    if response.status_code < 400 and auth_session is not None:
        # issue #343:读者自己的订阅 / 自定源变更在今日早报上记一条意向,由巡检静置合并后
        # 自动换版(连订几个源只算一次;订阅范围其实没变时不记)。此前(v3.51.1)是只标
        # scope_stale、等读者点「立即重编」。兴趣变更的同一步在 routers/interests.py。
        # 管理员下架来源仍即时重编全员当日版:那是内容交付层的止损动作,不是读者偏好。
        # Historical editions remain immutable snapshots either way.
        try:
            if _reader_subscription_write(normalized_method, path):
                schedule_personal_digest_trigger(
                    personal_briefs_router.note_preference_change,
                    db_sink.engine,
                    str(auth_session.get("sub") or ""),
                    "subscription_changed",
                )
            if (
                normalized_method == "POST"
                and path.startswith("/api/admin/source-visibility/")
            ):
                schedule_personal_digest_trigger(
                    personal_briefs_router.trigger_all_today_revisions,
                    db_sink.engine, "subscription_changed"
                )
        except Exception:  # noqa: BLE001 - mutation already committed; tick can recover
            _dorami_logger.warning("个人早报当日 revision 触发失败", exc_info=True)
    return response


def _auth_user_payload(
    username: str,
    role: str,
    avatar: Optional[str] = None,
    *,
    interest_onboarding_completed_at: Optional[str] = None,
    prefer_chinese_titles: bool = True,
) -> Dict[str, Any]:
    """登录态对外暴露的账户视图：含头像，供前端头像展示。"""
    return {
        "username": username,
        "role": role,
        "avatar": avatar or None,
        "prefer_chinese_titles": prefer_chinese_titles,
        # 管理员进入阅读器时不打断其运维会话；首次引导只面向普通读者。
        "interest_onboarding_completed": (
            role == "admin" or bool(interest_onboarding_completed_at)
        ),
    }


@app.post("/api/auth/login")
def login_admin(params: AuthLoginParams, request: Request, response: Response):
    username = params.username.strip()
    with Session(db_sink.engine) as session:
        record = accounts_service.get_user(session, username)
        # 用户不存在/已停用/游客保留账号：仍跑一次占位校验抹平时序，避免用户枚举。
        if record is None or not record.is_active or record.role == accounts_service.GUEST_ROLE:
            accounts_service.verify_against_dummy(params.password)
            raise HTTPException(status_code=401, detail="账号或密码错误")
        # 下游外部身份源接管的账号不走密码(issue #130,services/auth_policy 覆盖点);main 上恒不触发。
        if not auth_policy.password_login_enabled(record):
            raise HTTPException(status_code=403, detail="该账号不使用密码登录")
        if not accounts_service.verify_password(params.password, record.password_hash):
            raise HTTPException(status_code=401, detail="账号或密码错误")
        role = record.role
        avatar = record.avatar
        epoch = record.session_epoch or ""
        interest_onboarding_completed_at = record.interest_onboarding_completed_at
        prefer_chinese_titles = record.prefer_chinese_titles
        accounts_service.touch_login(session, username)
    # 预置订阅在登录点播种（而非仅首个 reader 请求）：登录响应先于前端阅读器挂载，
    # 消除新账号首屏的竞态——此前播种只挂在 GET /api/reader/sources，与它并行的
    # 文章列表/未读计数请求可能抢跑查到零订阅，表现为空列表 + 积压被误判成
    # 「载入 N 篇新文章」。KV 守卫保证仅播一次；失败不阻断登录，
    # GET /api/reader/sources 的既有调用仍是兜底。
    if runtime_reader_enabled():
        try:
            ensure_default_subscriptions(username)
        except Exception:
            _dorami_logger.warning("登录点播种默认订阅失败，等待 reader 端点兜底", exc_info=True)
    # 游客转化(issue #213):这台浏览器先前以游客逛过(访客 Cookie 有效)即记一次;计量不阻断登录。
    visitor_id = read_guest_visitor_cookie(request)
    if visitor_id:
        try:
            with Session(db_sink.engine) as session:
                guest_access_service.record_conversion(session, visitor_id, username)
        except Exception:  # noqa: BLE001
            _dorami_logger.warning("游客转化计量失败", exc_info=True)
    set_auth_cookie(response, username, role, epoch)
    return {
        "authenticated": True,
        "user": _auth_user_payload(
            username,
            role,
            avatar,
            interest_onboarding_completed_at=interest_onboarding_completed_at,
            prefer_chinese_titles=prefer_chinese_titles,
        ),
    }


GUEST_DISPLAY_NAME = "游客"


def _guest_user_payload(username: str) -> Dict[str, Any]:
    """游客会话对外的账户视图:展示名恒为「游客」,无头像,免兴趣引导。"""
    return {
        "username": username,
        "display_name": GUEST_DISPLAY_NAME,
        "prefer_chinese_titles": True,
        "role": accounts_service.GUEST_ROLE,
        "avatar": None,
        "interest_onboarding_completed": True,
    }


class GuestSessionParams(BaseModel):
    # 入口:deep_link(未登录打开站内链接)| login_page(登录页「游客登录」)| share_page | return
    entry: str = "login_page"


@app.post("/api/auth/guest")
def start_guest_session(params: GuestSessionParams, request: Request, response: Response):
    """签发游客会话(issue #213)。总闸关 → 403 guest_disabled;已登录账号 → 409,不降级。

    同一浏览器沿用访客 Cookie 里的访客 id(已读、额度与统计连续);已是游客则续期并记入口。
    """
    existing = current_auth_session(request)
    if existing is not None and not is_guest_session(existing):
        return StarletteJSONResponse({"code": "already_authenticated", "detail": "已登录"}, status_code=409)
    with Session(db_sink.engine) as session:
        if not runtime_reader_enabled() or not guest_access_service.guest_access_enabled(session):
            return StarletteJSONResponse({"code": "guest_disabled", "detail": "游客访问已关闭"}, status_code=403)
        record = accounts_service.ensure_guest_account(session, enabled=True)
        epoch = record.session_epoch or ""
        visitor_id = (
            session_visitor_id(existing)
            or read_guest_visitor_cookie(request)
            or guest_access_service.new_visitor_id()
        )
        try:
            guest_access_service.record_entry(session, visitor_id, params.entry)
        except Exception:  # noqa: BLE001 - 计量不阻断进入
            _dorami_logger.warning("游客入口计量失败", exc_info=True)
    username = accounts_service.guest_visitor_username(visitor_id)
    set_auth_cookie(response, username, accounts_service.GUEST_ROLE, epoch)
    set_guest_visitor_cookie(response, visitor_id)
    return {"authenticated": True, "guest": True, "user": _guest_user_payload(username)}


@app.get("/api/auth/session")
def get_auth_session(request: Request):
    session = current_auth_session(request)
    if session is None:
        # 匿名可读的全局姿态(issue #130):登录页据此决定是否呈现密码表单;main 恒 True。
        # guest_access_enabled(issue #213):登录页据此显示「游客登录」,站内深链据此自动以游客进入。
        return {
            "authenticated": False,
            "user": None,
            "password_login_enabled": _password_login_allows(None),
            "guest_access_enabled": _guest_access_capability(),
        }
    if is_guest_session(session):
        return {
            "authenticated": True,
            "guest": True,
            "user": _guest_user_payload(str(session["sub"])),
            "password_login_enabled": _password_login_allows(None),
            "guest_access_enabled": True,
        }
    with Session(db_sink.engine) as db_session:
        record = accounts_service.get_user(db_session, session["sub"])
        avatar = record.avatar if record else None
        interest_onboarding_completed_at = (
            record.interest_onboarding_completed_at if record else None
        )
        password_login = _password_login_allows(record)
        prefer_chinese_titles = record.prefer_chinese_titles if record else True
    return {
        "authenticated": True,
        "user": _auth_user_payload(
            session["sub"],
            session["role"],
            avatar,
            interest_onboarding_completed_at=interest_onboarding_completed_at,
            prefer_chinese_titles=prefer_chinese_titles,
        ),
        "password_login_enabled": password_login,
    }


@app.get("/api/runtime")
def get_runtime(request: Request):
    session = current_auth_session(request)
    # 游客打开一次应用 = 一次访问(前端启动即拉 runtime);计量不阻断。
    visitor_id = session_visitor_id(session)
    if visitor_id:
        try:
            with Session(db_sink.engine) as db:
                guest_access_service.record_app_open(db, visitor_id)
        except Exception:  # noqa: BLE001
            _dorami_logger.warning("游客访问计量失败", exc_info=True)
    return runtime_capabilities(session)


@app.get(PUBLIC_HEALTH_PATH)
def get_health(response: Response):
    """部署探针(issue #102 自动部署):免鉴权,只回 status / version / build 三项。

    流水线没有账号,`/api/runtime` 匿名 401,故另开此端点核对「生产现在跑的是哪个 tag / 哪个提交」。
    版本号对匿名可见可接受(它已出现在 Release 页与前端构建产物里);不透出配置、能力位、账号。
    `no-store` 让部署核对永远读到当前容器,不被任何一层缓存。
    """
    response.headers["Cache-Control"] = "no-store"
    return {"status": "ok", "version": __version__, "build": build_info()}


@app.post("/api/auth/logout")
def logout_admin(response: Response):
    clear_auth_cookie(response)
    return {"authenticated": False}


@app.post("/api/auth/change-password")
def change_own_password(params: ChangePasswordParams, request: Request, response: Response):
    """任意已登录账户修改自己的登录密码（需校验旧密码）。"""
    username = current_username(request)
    if not username:
        raise HTTPException(status_code=401, detail="未登录或登录已过期")
    if not params.new_password:
        raise HTTPException(status_code=400, detail="新密码不能为空")
    with Session(db_sink.engine) as session:
        record = accounts_service.get_active_user(session, username)
        if record is None:
            raise HTTPException(status_code=401, detail="账户不存在或已停用")
        if not auth_policy.password_login_enabled(record):
            raise HTTPException(status_code=403, detail="该账号不使用密码登录,不能修改密码")
        if not accounts_service.verify_password(params.current_password, record.password_hash):
            raise HTTPException(status_code=400, detail="当前密码错误")
        updated = accounts_service.set_password(session, username, params.new_password)
        # 改密轮换会话世代（M04）会吊销一切旧 Cookie——含本人当前这只；就地续签
        # 新世代 Cookie，自助改密不打断本人会话（他处登录态照旧全部失效）。
        set_auth_cookie(response, username, updated.role, updated.session_epoch or "")
    return {"ok": True}


# 头像上限：~1.5MB base64 字符串（约 1MB 原图），足够 256px 缩略图，且不撑爆会话/数据库。
_AVATAR_MAX_CHARS = 1_500_000


@app.post("/api/auth/avatar")
def update_own_avatar(params: AvatarUpdateParams, request: Request):
    """任意已登录账户更新/清除自己的头像（data:image/* base64 URL）。"""
    username = current_username(request)
    if not username:
        raise HTTPException(status_code=401, detail="未登录或登录已过期")
    avatar = (params.avatar or "").strip()
    if avatar:
        if not avatar.startswith("data:image/"):
            raise HTTPException(status_code=400, detail="头像必须是 data:image/* 格式的图片")
        if len(avatar) > _AVATAR_MAX_CHARS:
            raise HTTPException(status_code=400, detail="头像体积过大，请上传更小的图片")
    with Session(db_sink.engine) as session:
        record = accounts_service.get_active_user(session, username)
        if record is None:
            raise HTTPException(status_code=401, detail="账户不存在或已停用")
        record = accounts_service.set_avatar(session, username, avatar or None)
        result = _auth_user_payload(
            record.username,
            record.role,
            record.avatar,
            interest_onboarding_completed_at=record.interest_onboarding_completed_at,
            prefer_chinese_titles=record.prefer_chinese_titles,
        )
    return {"ok": True, "user": result}


@app.post("/api/auth/preferences")
def update_own_preferences(params: PreferencesUpdateParams, request: Request):
    """只更新明确提交的账户偏好，保存标题偏好不改登录落地界面。"""
    username = current_username(request)
    if not username:
        raise HTTPException(status_code=401, detail="未登录或登录已过期")
    values = params.model_dump(exclude_unset=True)
    if any(value is None for value in values.values()):
        raise HTTPException(status_code=400, detail="偏好值不能为空")
    with Session(db_sink.engine) as session:
        record = accounts_service.get_active_user(session, username)
        if record is None:
            raise HTTPException(status_code=401, detail="账户不存在或已停用")
        try:
            record = accounts_service.set_preferences(session, username, **values)
        except accounts_service.AccountError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {
            "ok": True, "default_surface": record.default_surface,
            "prefer_chinese_titles": record.prefer_chinese_titles,
        }


# ==================== 账户管理（仅 admin） ====================
# 账户管理端点已迁出至 api/routers/accounts.py（见 app.include_router）。
# admin 网关仍由 require_admin_session 中间件统一强制（account_admin_required 命中 /api/accounts）。
# 账户对外视图序列化迁至 api.serializers.serialize_user（与运维视图共享）。


# ==================== 运维管理面板（仅 admin） ====================
# 运维端点已迁出至 api/routers/admin.py（见 app.include_router）。
# admin 网关仍由 require_admin_session 中间件统一强制（account_admin_required 命中 /api/admin）。


# ==================== 定时任务系统核心逻辑 ====================
# _now_iso 已迁至 api/textutils.py。


def reconcile_orphaned_runs() -> Dict[str, int]:
    """启动自愈：把上次进程残留的「运行中」记录标记为失败。

    抓取运行的进度只存活于进程内存，进程被杀/重启后任何仍是 ``running`` 的
    ``fetch_runs`` / ``collection_job_runs`` 都成了永不收尾的孤儿（前端会一直显示
    「运行中」）。启动时统一把它们标记为 ``failed`` 并补齐 ``ended_at``/``duration_ms``，
    源状态从 ``running`` 降级为 ``unknown``（结果未知）。幂等：无残留时不做任何写入。
    """
    now = _now_iso()
    counts = {"fetch_runs": 0, "job_runs": 0, "source_states": 0, "remote_sync_jobs": 0}
    note = "后端重启，运行被中断（启动自愈标记）"

    def _dur(started_at: Optional[str]) -> Optional[int]:
        try:
            delta = datetime.datetime.fromisoformat(now) - datetime.datetime.fromisoformat(started_at)
            return int(delta.total_seconds() * 1000)
        except (TypeError, ValueError):
            return None

    with Session(db_sink.engine) as session:
        for run in session.exec(select(FetchRunRecord).where(FetchRunRecord.status == "running")).all():
            run.status = "failed"
            run.ended_at = now
            run.duration_ms = _dur(run.started_at)
            if not run.error_message:
                run.error_message = note
            session.add(run)
            counts["fetch_runs"] += 1
        for job_run in session.exec(select(CollectionJobRunRecord).where(CollectionJobRunRecord.status == "running")).all():
            job_run.status = "failed"
            job_run.ended_at = now
            job_run.duration_ms = _dur(job_run.started_at)
            if not job_run.error_message:
                job_run.error_message = note
            session.add(job_run)
            counts["job_runs"] += 1
        for state in session.exec(select(SourceStateRecord).where(SourceStateRecord.status == "running")).all():
            state.status = "unknown"
            state.updated_at = now
            session.add(state)
            counts["source_states"] += 1
        for job in session.exec(select(JobRecord).where(
            JobRecord.type == remote_sync_service.REMOTE_SYNC_JOB_TYPE,
            JobRecord.status.in_(("queued", "running")),
        )).all():
            job.status = "failed"
            job.error = note
            job.ended_at = time.time()
            session.add(job)
            counts["remote_sync_jobs"] += 1
        session.commit()

    if any(counts.values()):
        print(
            f"🧹 启动自愈：清理 {counts['fetch_runs']} 条中断抓取运行、"
            f"{counts['job_runs']} 条采集任务运行、{counts['source_states']} 条源状态。"
            f"{counts['remote_sync_jobs']} 条远程同步任务。"
        )
    return counts


# _json_dumps 已迁至 api/textutils.py。


# _json_loads 已迁至 api/textutils.py。


# _split_csv 已迁至 api/textutils.py（共享，re-export 见顶部 import）。


# _date_end_value 已迁至 api/textutils.py。


# article_recency_order 已迁至 api/articles_view.py（共享，re-export 见顶部 import）。


# apply_article_query_filters / serialize_feed_article / serialize_article_list_item /
# article_to_markdown 已迁至 api/articles_view.py（共享，re-export 见顶部 import）。


# _model_dump / _model_to_clean_dict 已迁至 api.textutils（通用 pydantic 工具，re-export 见顶部 import）。


# normalize_delivery_policy / generate_subscription_token / hash_subscription_token /
# subscription_token_preview / read_bearer_or_query_token / generate_feed_token：
# 已迁出至 api.tokens（上方 import re-export，保持 api.app.X 兼容）。


# serialize_subscription / resolve_subscription_by_token / query_subscription_articles /
# resolve_subscribed_source_ids / resolve_subscription_sources_by_token /
# resolve_feed_token_owner / feed_articles_for_owner：
# 已迁出至 api.feed_service（下方 import re-export，保持 api.app.X 兼容）。


# 归档同步 helper（ARCHIVE_SYNC_SCHEMA_VERSION/_canonical_json/archive_article_payload/
# archive_article_checksum/archive_sync_line/archive_manifest_line/build_import_article_record/
# import_archive_sync_jsonl 及 _coerce_optional_int）已迁至 api/routers/archive_sync.py
# （下方 import re-export，保持 api.app.X 兼容）。


# serialize_collection_job / serialize_collection_job_run
# 已迁至 api/routers/collection.py（下方 import re-export）。


# normalize_fetcher_ids / resolve_collection_job_fetcher_ids / build_collection_job_items /
# apply_run_param_overrides / test_run_overrides /
# resolve_delivery_source_ids 已迁至 api/collection_planning.py（共享，下方 import re-export）。


def create_collection_job_run(
        name: str,
        trigger_type: str,
        node_count: int,
        job_id: Optional[int] = None,
        run_scope: str = "ad_hoc",
) -> int:
    with Session(db_sink.engine) as session:
        run = CollectionJobRunRecord(
            job_id=job_id,
            run_scope=run_scope,
            trigger_type=trigger_type,
            status="running",
            name=name,
            node_count=node_count,
            started_at=_now_iso(),
        )
        session.add(run)
        session.commit()
        session.refresh(run)
        return run.id


def finish_collection_job_run(
        job_run_id: int,
        status: str,
        child_run_ids: Optional[List[int]] = None,
        fetched_count: int = 0,
        saved_count: int = 0,
        skipped_count: int = 0,
        failed_count: int = 0,
        error_message: Optional[str] = None,
):
    ended_at = _now_iso()
    with Session(db_sink.engine) as session:
        run = session.get(CollectionJobRunRecord, job_run_id)
        if not run:
            return
        if not child_run_ids:
            child_run_ids = [
                item.id for item in session.exec(
                    select(FetchRunRecord).where(FetchRunRecord.job_run_id == job_run_id)
                ).all()
                if item.id is not None
            ]
        run.status = status
        run.ended_at = ended_at
        run.child_run_ids_json = _json_dumps(child_run_ids or [])
        run.fetched_count = fetched_count
        run.saved_count = saved_count
        run.skipped_count = skipped_count
        run.failed_count = failed_count
        run.error_message = error_message
        try:
            started_at = datetime.datetime.fromisoformat(run.started_at)
            ended_dt = datetime.datetime.fromisoformat(ended_at)
            run.duration_ms = int((ended_dt - started_at).total_seconds() * 1000)
        except ValueError:
            run.duration_ms = None
        session.add(run)
        session.commit()


def create_fetch_run(
        fetcher_id: str,
        params: dict,
        trigger_type: str,
        job_id: Optional[int] = None,
        job_run_id: Optional[int] = None,
        run_scope: str = "ad_hoc",
) -> int:
    with Session(db_sink.engine) as session:
        run = FetchRunRecord(
            fetcher_id=fetcher_id,
            job_id=job_id,
            job_run_id=job_run_id,
            run_scope=run_scope,
            trigger_type=trigger_type,
            status="running",
            params_json=_json_dumps(params),
            started_at=_now_iso()
        )
        session.add(run)
        session.commit()
        session.refresh(run)
        return run.id


def finish_fetch_run(run_id: int, status: str, result: Any = None, error_message: Optional[str] = None):
    ended_at = _now_iso()
    with Session(db_sink.engine) as session:
        run = session.get(FetchRunRecord, run_id)
        if not run:
            return

        run.status = status
        run.ended_at = ended_at
        run.error_message = error_message
        try:
            started_at = datetime.datetime.fromisoformat(run.started_at)
            ended_dt = datetime.datetime.fromisoformat(ended_at)
            run.duration_ms = int((ended_dt - started_at).total_seconds() * 1000)
        except ValueError:
            run.duration_ms = None

        if result:
            run.fetched_count = getattr(result, "fetched_count", 0)
            run.saved_count = getattr(result, "saved_count", 0)
            run.skipped_count = getattr(result, "skipped_count", 0)

        session.add(run)
        session.commit()


async def execute_collection_job(job_id: int):
    with Session(db_sink.engine) as session:
        job = session.get(CollectionJobRecord, job_id)
        if not job or not job.is_active:
            print(f"⚠️ 采集任务不可用或已停用: {job_id}")
            return
        items = build_collection_job_items(job)
        job_name = job.name

    print(f"⏰ 采集任务触发: {job_name} ({len(items)} 个源)")
    await run_collection_items(
        items,
        name=job_name,
        trigger_type="scheduled",
        job_id=job_id,
        run_scope="saved_job",
    )


CRON_MISFIRE_GRACE_SECONDS = 300


def add_cron_job(job_id: str, callback, cron_expr: str, args: List[Any], *, timezone: str | None = None) -> bool:
    """注册 / 覆盖一个 cron 类任务;表达式非法(非 5 段或字段越界)返回 False、不抛,调用方据此摘除旧注册。

    幂等:同 id 已注册且 trigger 与 args 都未变时原样保留——replace 会把 next_run_time 重置为「现在起算」,
    采集任务 CRUD 每次热重载都替换一遍会让无关任务在触发边界漏掉当次执行(PR-0 检视 F2)。
    """
    trigger = parse_cron_expr(cron_expr, timezone=timezone)
    if trigger is None:
        return False
    existing = scheduler.get_job(job_id)
    if (
        existing is not None
        and str(getattr(existing, "trigger", None)) == str(trigger)
        and str(getattr(existing.trigger, "timezone", None)) == str(trigger.timezone)
        and tuple(getattr(existing, "args", ()) or ()) == tuple(args)
    ):
        return True
    # 默认 misfire 宽限只有 1s:整点秒位若撞上一次事件循环阻塞,日报/采集就整天缺席
    # (2026-09-14 生产实录,issue #68)。给 cron 类任务 5 分钟宽限,晚到即补跑而非跳过。
    scheduler.add_job(
        callback,
        trigger,
        args=args,
        id=job_id,
        replace_existing=True,
        misfire_grace_time=CRON_MISFIRE_GRACE_SECONDS,
        coalesce=True,
    )
    return True


_INTERVAL_UNITS = ("weeks", "days", "hours", "minutes", "seconds")


def interval_job_options(**interval) -> dict[str, Any]:
    """interval 类任务的迟到宽限:晚到不超过一个周期就照跑,积压的多拍合并成一拍。

    APScheduler 默认宽限只有 1 秒——事件循环被拖住几秒,这一拍就被整个丢弃
    (日志里的 ``was missed by``),要等下一个周期。cron 类任务已由
    ``add_cron_job`` 统一给 300 秒;interval 类在这里统一(issue #318)。
    """

    period = datetime.timedelta(
        **{unit: interval[unit] for unit in _INTERVAL_UNITS if unit in interval}
    ).total_seconds()
    return {"misfire_grace_time": max(1, int(period)), "coalesce": True}


def _ensure_interval_job(job_id: str, callback, **kwargs) -> None:
    """固定 interval worker 只在缺席时注册;已在的原样保留(replace 会把 next_run_time 重置为现在起算)。"""
    if scheduler.get_job(job_id) is None:
        options = {**interval_job_options(**kwargs), **kwargs}
        scheduler.add_job(callback, "interval", id=job_id, **options)


COLLECTION_JOB_ID_PREFIX = "collection_job_"


def sync_collection_job_schedules(session: Session) -> None:
    """按库里 is_active 采集任务差量同步 ``collection_job_*`` 命名空间:只增删改本命名空间,不碰其它任务。

    历史写法是 ``scheduler.remove_all_jobs()`` 后整体重建,而它被采集任务的每次创建 / 更新 / 删除调用——
    留存清理、播客 ASR worker、远程同步、用户自定源刷新只在 lifespan「调度器新鲜启动」分支注册,
    编辑一次采集任务就全部消失到下次重启(issue #82 检视 R1-F1,2026-09-15 核实;此前只为
    storage_maintenance 单独补过一次注册)。差量同步后其它命名空间与本函数无关。
    """
    desired: Dict[str, CollectionJobRecord] = {}
    for job in session.exec(
        select(CollectionJobRecord).where(CollectionJobRecord.is_active == True)
    ).all():
        # 单节点 cron 覆盖已退役:一任务一 cron(想要不同节奏 = 建新任务)
        if job.cron_expr:
            desired[f"{COLLECTION_JOB_ID_PREFIX}{job.id}"] = job
    existing = {
        str(existing_job.id)
        for existing_job in scheduler.get_jobs()
        if str(existing_job.id).startswith(COLLECTION_JOB_ID_PREFIX)
    }
    for stale_id in sorted(existing - set(desired)):
        scheduler.remove_job(stale_id)
    for job_id, job in desired.items():
        registered = add_cron_job(job_id, execute_collection_job, job.cron_expr, [job.id])
        if registered:
            continue
        # cron 非法(非 5 段 / 字段越界,CRUD 已拒绝,这里是历史脏行):不注册、不抛,也不让旧节奏的注册残留。
        _dorami_logger.warning("采集任务 %s 的 cron 非法,跳过注册: %r", job.id, job.cron_expr)
        if job_id in existing:
            scheduler.remove_job(job_id)


def load_tasks_to_scheduler():
    """采集类调度的幂等装载:差量同步采集任务 + 幂等注册日报 / 分析 / 分类 / 播客 landing / 个人早报。

    不再 ``remove_all_jobs()``——留存清理 / 存储巡检 / ASR worker / 远程同步 / 自定源刷新各有自己的
    ``reload_*``,本函数对它们零影响;采集任务 CRUD 端点可以放心随时调用。
    """
    with Session(db_sink.engine) as session:
        sync_collection_job_schedules(session)
    # 每日 AI 资讯日报(独立于采集任务):启用即幂等注册,停用即摘除。
    reload_daily_brief_schedule()
    # 其它生成流程(issue #72):同样按各自的开关与 cron 幂等注册。
    reload_generation_flow_schedule()
    reload_interest_governance_schedule()
    # 当前双节点部署均为 runtime.role=all：文章分析与个人早报和采集共用调度器；
    # 同步写入的文章(带同步印记)不在本机分析,用上游同步来的结果。
    # 两个 worker 都在执行时读取数据库 feature flag，默认关闭且支持热切换。
    _ensure_interval_job(
        "article_analysis",
        execute_article_analysis_job,
        minutes=1,
        max_instances=1,
    )
    _ensure_interval_job(
        "paper_fulltext",
        execute_paper_fulltext_job,
        minutes=1,
        max_instances=1,
        coalesce=True,
    )
    _ensure_interval_job(
        "taxonomy_retag",
        execute_taxonomy_retag_job,
        minutes=1,
        max_instances=1,
    )
    # Podcast 全文处理自动入队:增量游标 + 失败记忆/退避,max_instances=1 防重叠。
    _ensure_interval_job(
        PODCAST_LANDING_JOB_ID,
        execute_podcast_landing_job,
        minutes=1,
        max_instances=1,
        coalesce=True,
    )
    add_cron_job(
        "personal_digest_schedule",
        execute_personal_digest_schedule_job,
        "30 8 * * *",
        [],
    )
    _ensure_interval_job(
        "personal_digest_pending",
        execute_personal_digest_pending_job,
        seconds=30,
        max_instances=1,
    )
    # 事件分配兜底(issue #121):分析周期末尾已调一次 assign_pending,这里每 10 分钟补扫 ledger。
    _ensure_interval_job(
        EVENT_ASSIGNMENT_SWEEP_JOB_ID,
        execute_event_assignment_sweep_job,
        minutes=EVENT_ASSIGNMENT_SWEEP_MINUTES,
        max_instances=1,
        coalesce=True,
    )


async def execute_paper_fulltext_job():
    from services.paper_fulltext import run_batch

    try:
        # Papers may carry dozens of figures. Cache them on reader demand,
        # rather than growing storage and the shared arXiv queue on ingestion.
        await run_batch(db_sink.engine)
    except Exception:
        _dorami_logger.warning("论文全文任务异常；未完成租约将在后续批次恢复", exc_info=True)


def reload_interest_governance_schedule():
    """Reconcile only this workflow's jobs, on reader and collector nodes alike."""
    _ensure_interval_job(
        "custom_interest_matches", execute_custom_interest_matches_job,
        minutes=1, max_instances=1, coalesce=True,
    )
    jobs = (
        ("candidate_governance", settings.taxonomy.governance_enabled,
         execute_candidate_governance_job),
        ("taxonomy_review_proposals", settings.taxonomy.review_enabled,
         execute_taxonomy_review_proposals_job),
        ("candidate_relevance_retag", settings.taxonomy.governance_enabled or settings.taxonomy.review_enabled,
         execute_candidate_relevance_retag_job),
    )
    for job_id, enabled, callback in jobs:
        if enabled:
            _ensure_interval_job(job_id, callback, minutes=5, max_instances=1, coalesce=True)
        elif scheduler.get_job(job_id) is not None:
            scheduler.remove_job(job_id)
    digest_id = "taxonomy_review_digest"
    digest_retry_id = "taxonomy_review_digest_retry"
    if settings.taxonomy.review_enabled and settings.taxonomy.feishu_config_path:
        add_cron_job(digest_id, execute_taxonomy_review_digest_job, "0 18 * * *", [], timezone="Asia/Shanghai")
        _ensure_interval_job(
            digest_retry_id, execute_taxonomy_review_digest_job,
            minutes=5, max_instances=1, coalesce=True,
            misfire_grace_time=CRON_MISFIRE_GRACE_SECONDS,
        )
    else:
        for job_id in (digest_id, digest_retry_id):
            if scheduler.get_job(job_id) is not None:
                scheduler.remove_job(job_id)


def execute_candidate_governance_job():
    if not settings.taxonomy.governance_enabled:
        return
    from services.candidate_governance import run_governance_cycle

    started = time.monotonic()
    try:
        with Session(db_sink.engine) as session:
            counts = run_governance_cycle(
                session, limit=100,
                apply_exact=(settings.taxonomy.exact_merge_enabled
                             and taxonomy_service.auto_activation_enabled(session)),
            )
        _dorami_logger.info("candidate_governance elapsed_ms=%d counts=%s", (time.monotonic() - started) * 1000, counts)
    except Exception:
        _dorami_logger.warning("候选治理调度失败；未完成项等待后续轮次", exc_info=True)


def execute_custom_interest_matches_job():
    from services.custom_interests import run_match_cycle
    from services.interest_governance_llm import make_interest_verifier

    started = time.monotonic()
    try:
        counts = run_match_cycle(db_sink.engine, limit=200, semantic_verifier=make_interest_verifier(db_sink.engine))
        _dorami_logger.info("custom_interest_matches elapsed_ms=%d counts=%s", (time.monotonic() - started) * 1000, counts)
    except Exception:
        _dorami_logger.warning("个人兴趣匹配调度失败；未完成项等待后续轮次", exc_info=True)


async def execute_candidate_relevance_retag_job():
    if not (settings.taxonomy.governance_enabled or settings.taxonomy.review_enabled):
        return
    from services.candidate_retag import run_relevance_retag_cycle
    from services.interest_governance_llm import make_retag_evaluator

    try:
        evaluator = make_retag_evaluator(db_sink.engine)
        if evaluator is not None:
            await run_relevance_retag_cycle(db_sink.engine, evaluator, limit=10)
    except Exception:
        _dorami_logger.warning("标签相关性核验未完成；请查看持久任务记录")


def execute_taxonomy_review_proposals_job():
    if not settings.taxonomy.review_enabled:
        return
    from services.taxonomy_review import refresh_review_proposals
    from services.interest_governance_llm import make_taxonomy_adviser

    try:
        with Session(db_sink.engine) as session:
            refresh_review_proposals(session, limit=100, adviser=make_taxonomy_adviser(db_sink.engine))
    except Exception:
        _dorami_logger.warning("新概念提案调度失败；未完成项等待后续轮次", exc_info=True)


async def execute_taxonomy_review_digest_job():
    if not settings.taxonomy.review_enabled or not settings.taxonomy.feishu_config_path:
        return
    from services.feishu_notifications import load_feishu_config
    from services.taxonomy_review import send_daily_review_digest

    try:
        notification_config = load_feishu_config(settings.taxonomy.feishu_config_path)
        await send_daily_review_digest(db_sink.engine, notification_config)
    except Exception:
        # Do not log exception text: configuration or HTTP failures may carry
        # private file contents or a credential-bearing webhook URL.
        _dorami_logger.warning("新概念审核通知未完成；请检查私密配置与投递记录")


async def execute_article_analysis_job():
    """Recover/scan/claim article analysis without coupling it to ingestion."""

    def _resolve_config():
        with Session(db_sink.engine) as session:
            return daily_brief_service.resolve_llm_config(session)

    try:
        llm_config = await asyncio.to_thread(_resolve_config)
        if not llm_config.configured:
            return
        results = await article_analysis_service.run_analysis_cycle(
            db_sink.engine,
            worker_id="runtime-all",
            llm_config=llm_config,
        )
        # issue #343:本机分析跑完一批公共源的文章 = 一次内容落地,个人早报据此补编。
        analyzed = [item.article_id for item in results or () if item.status == "succeeded"]
        if analyzed:
            await asyncio.to_thread(
                personal_digest_refresh_service.note_local_analysis, db_sink.engine, analyzed
            )
        # Podcast 全文处理自动入队已拆成独立的 podcast_landing 增量轮次
        # (issue #68),不再在这里全表重放。
    except Exception as exc:  # noqa: BLE001 - scheduler jobs never stop collection
        _dorami_logger.warning("文章分析调度失败: %s", exc)


def execute_taxonomy_retag_job():
    """Consume a bounded number of closed-set retag batches with a lease."""

    worker_id = "runtime-all-retag"
    job = None
    try:
        with Session(db_sink.engine) as session:
            job = taxonomy_service.claim_retag_job(
                session,
                lease_owner=worker_id,
            )
            batches = 0
            while job is not None and job.status == "running" and batches < 8:
                job = taxonomy_service.process_retag_batch(
                    session,
                    job,
                    taxonomy_service.retag_article_from_evidence,
                    lease_owner=worker_id,
                    batch_size=50,
                )
                batches += 1
    except Exception as exc:  # noqa: BLE001 - scheduler must keep serving other jobs
        _dorami_logger.warning("taxonomy 重标调度失败: %s", exc)
        if job is not None:
            try:
                with Session(db_sink.engine) as session:
                    current = session.get(TagRetagJobRecord, job.id)
                    if current is not None:
                        taxonomy_service.fail_retag_job(
                            session,
                            current,
                            exc,
                            retryable=True,
                        )
            except Exception:  # noqa: BLE001 - original error is already logged
                pass


def execute_personal_digest_schedule_job():
    """At 08:30 freeze each active user's subscription/readiness boundary."""

    try:
        personal_briefs_router.start_scheduled_editions(db_sink.engine)
        personal_briefs_router.process_pending_editions(db_sink.engine, recovery=False)
    except Exception as exc:  # noqa: BLE001
        _dorami_logger.warning("个人早报 08:30 编排失败: %s", exc)


def execute_personal_digest_pending_job():
    """Recover stranded pending/generating editions every 30s with lease & grace fencing."""

    try:
        personal_briefs_router.process_pending_editions(db_sink.engine, recovery=True)
    except Exception as exc:  # noqa: BLE001
        _dorami_logger.warning("个人早报就绪巡检失败: %s", exc)
    # issue #343:读者面不留重编入口——偏好改动、生成失败、新内容落地都在这里自动换版。
    personal_digest_refresh_service.run_refresh_cycle(db_sink.engine)


PREFERENCE_REFRESH_JOB_PREFIX = "personal_digest_preference:"
PREFERENCE_REFRESH_RETRY_JOB_ID = "personal_digest_preference_retry"
# 到点时另一轮偏好换版正在跑:隔这么久补跑一次(只留一个补跑任务,不让每个账号的到点任务各占一个线程排队)。
PREFERENCE_REFRESH_BUSY_RETRY_SECONDS = 2
_preference_schedule_lock = threading.Lock()


def execute_preference_refresh_job() -> None:
    """读者改完兴趣 / 订阅、静置期满时跑一次偏好换版(issue #343),不等 30 秒巡检的下一拍。"""

    try:
        outcome = personal_digest_refresh_service.apply_preference_intents(db_sink.engine, wait=False)
    except Exception as exc:  # noqa: BLE001 - 30 秒巡检是兜底
        _dorami_logger.warning("个人早报偏好到点换版失败: %s", exc)
        return
    if outcome is None and scheduler.running:
        # 正在跑的那一轮是按它开始时的时刻判静置的,刚到点的这一条它不会带上:稍后补跑一次。
        scheduler.add_job(
            execute_preference_refresh_job,
            "date",
            run_date=datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(seconds=PREFERENCE_REFRESH_BUSY_RETRY_SECONDS),
            id=PREFERENCE_REFRESH_RETRY_JOB_ID,
            replace_existing=True,
            misfire_grace_time=300,
        )


def schedule_preference_refresh(username: str, due_at: datetime.datetime) -> None:
    """按「意向时刻 + 静置期」定一个一次性任务。每个账号一个 id:连着改几次只留最后一次(静置重新起算)。

    到点时刻只往后挪、不往前挪:两个请求交错时,先记意向的可能后登记,不能把任务改回较早的时刻
    (那样到点时静置还不够,白跑一趟,只能等巡检——检视 R2)。读已有任务与登记在同一把进程内的锁里。
    调度器没起(拆分部署里不跑调度的进程、测试里没进 lifespan)时什么都不做——30 秒巡检会接手。
    从请求线程里调用:AsyncIOScheduler 的 add_job 会把唤醒投回事件循环,跨线程安全。
    """

    if not username or not scheduler.running:
        return
    job_id = f"{PREFERENCE_REFRESH_JOB_PREFIX}{username}"
    with _preference_schedule_lock:
        existing = scheduler.get_job(job_id)
        planned = getattr(getattr(existing, "trigger", None), "run_date", None)
        if planned is not None and planned >= due_at:
            return
        scheduler.add_job(
            execute_preference_refresh_job,
            "date",
            run_date=due_at,
            id=job_id,
            replace_existing=True,
            misfire_grace_time=300,
        )


async def execute_daily_brief_job():
    """定时回调：生成每日日报。失败仅记录，不影响调度引擎。"""
    print("⏰ 定时任务触发: 正在生成每日 AI 资讯日报...")
    try:
        result = await daily_brief_service.generate_daily_brief(storage=db_sink, trigger="scheduled")
        print(f"✅ 日报生成完成: {result.get('status')} ({result.get('article_id')})")
    except Exception as exc:  # noqa: BLE001
        print(f"❌ 日报生成失败: {exc}")
        try:
            with Session(db_sink.engine) as session:
                daily_brief_service.set_json_setting(session, daily_brief_service.KEY_LAST_RUN, {
                    "status": "failed",
                    "ended_at": datetime.datetime.now().isoformat(),
                    "error_message": str(exc),
                })
        except Exception:  # noqa: BLE001
            pass


def _run_tts_receipt_reclaim() -> dict:
    """One non-blocking pass over completed Bailian TTS receipts.

    A second worker, or an in-flight synthesis holding the same receipt lock,
    skips this tick. The next daily run tries again.
    """
    from services.bailian_tts import reclaim_completed_receipts

    with Session(db_sink.engine) as session:
        config = podcast_speech_config_service.resolve_config(session)
    if not isinstance(config, BailianSpeechConfig):
        return {"compressed_wavs": 0, "saved_bytes": 0, "skipped": True}
    return reclaim_completed_receipts(config, db_sink.engine, blocking=False)


async def execute_tts_receipt_reclaim_job():
    """Daily receipt maintenance. Failures stay off the scheduler."""

    try:
        result = await asyncio.to_thread(_run_tts_receipt_reclaim)
    except Exception:  # noqa: BLE001 - maintenance must not stop the scheduler
        _dorami_logger.warning("TTS 回执定时回收失败", exc_info=True)
        return
    if result.get("compressed_wavs") or result.get("removed_wavs"):
        _dorami_logger.info("TTS 回执定时回收: %s", result)


async def execute_retention_cleanup_job():
    """定时巡检：对只增不删的明细/埋点表做滚动窗清理（超窗历史行删除）。

    清理失败不影响调度引擎（内部逐表吞异常，此处再兜一层）。清理的都是派生/埋点
    明细，业务实体（归档正文/账户/订阅）不在其列。
    """
    from services import retention

    # 同步 SQLite 清理放线程池执行(v3.43.1 codex 交叉检视):本回调是协程,
    # APScheduler 会把它放到事件循环上跑,直接同步删表会阻塞在途请求。
    try:
        await asyncio.to_thread(retention.run_retention_cleanup, db_sink.engine)
    except Exception as exc:  # noqa: BLE001 巡检失败不影响调度引擎
        _dorami_logger.error("明细表滚动窗清理失败: %s", exc)
    if media_store is not None:
        try:
            media_gc = await asyncio.to_thread(media_store.gc_remote_unreferenced)
            if media_gc["records_deleted"]:
                _dorami_logger.info("同步媒体本地 GC: %s", media_gc)
        except Exception:  # noqa: BLE001 媒体维护失败不影响其他留存清理
            _dorami_logger.warning("同步媒体本地 GC 失败", exc_info=True)
    # 用户自定源维护(codex 复检二轮 F8/新发现3):孤儿 GC 与日计数 KV 清理挂在
    # 本 job——独立于用户源总闸与 user_rss_refresh(总闸关闭时那个 job 被移除,
    # 若 GC 只挂在那里,关闸后孤儿源/脏数据将永远无人收)。**但只在 collector
    # 角色执行**(v3.43.1):自定源 GC 属抓取栈侧维护,M10 把 retention 注册解耦
    # 到全角色后,不能让 reader 角色顺带背上会物理删配置/文章的 collector 维护
    # (拆分部署下的自定源故事本就未定义,记 backlog)。
    if not runtime_collector_enabled():
        return

    def _user_sources_maintenance():
        with Session(db_sink.engine) as session:
            orphans = user_sources_service.purge_orphan_user_sources(session)
            stale = user_sources_service.cleanup_stale_daily_counters(session)
        return orphans, stale

    try:
        orphans, stale = await asyncio.to_thread(_user_sources_maintenance)
        if orphans or stale:
            _dorami_logger.info("用户自定源维护: 清理 %s, 过期计数 %d", orphans or "无", stale)
    except Exception:  # noqa: BLE001
        _dorami_logger.warning("用户自定源维护失败", exc_info=True)


def reload_daily_brief_schedule():
    """日报配置变更后热生效：精准增删 daily_brief 这一个 job。"""
    with Session(db_sink.engine) as session:
        enabled = daily_brief_service.daily_brief_enabled(session)
        cron_expr = daily_brief_service.daily_brief_cron(session)
    if enabled:
        add_cron_job("daily_brief", execute_daily_brief_job, cron_expr, [])
    elif scheduler.get_job("daily_brief"):
        scheduler.remove_job("daily_brief")


async def execute_generation_flow_job(flow_id: str):
    """定时回调:跑一次生成流程(公共日报除外,它有自己的回调)。失败只记录,不影响调度引擎。"""
    flow = generation_flows_service.get_flow(flow_id)
    if flow is None:
        return
    print(f"⏰ 定时任务触发: 正在生成「{flow.name}」...")
    try:
        result = await flow.generate(storage=db_sink, trigger="scheduled", triggered_by=None)
        print(f"✅ 「{flow.name}」: {result.get('status')} ({result.get('article_id') or result.get('reason') or ''})")
    except Exception as exc:  # noqa: BLE001 失败原因由流程自己记进上次结果
        print(f"❌ 「{flow.name}」生成失败: {exc}")


def reload_generation_flow_schedule(flow_id: Optional[str] = None):
    """生成流程的开关 / cron 变更后热生效:精准增删以流程 id 为名的 job(issue #72)。

    不给 ``flow_id`` = 全部流程(公共日报除外——它由 ``reload_daily_brief_schedule`` 管,job id 仍是
    ``daily_brief``);给了日报的 id 就转给那个函数。一律经 ``add_cron_job``(5 分钟宽限 + 合并)。
    """
    if flow_id == generation_flows_service.DAILY_BRIEF.id:
        reload_daily_brief_schedule()
        return
    for flow in generation_flows_service.all_flows():
        if flow.id == generation_flows_service.DAILY_BRIEF.id or (flow_id is not None and flow.id != flow_id):
            continue
        with Session(db_sink.engine) as session:
            enabled = flow.is_enabled(session)
            cron_expr = flow.cron(session)
        registered = enabled and add_cron_job(flow.id, execute_generation_flow_job, cron_expr, [flow.id])
        if not registered and scheduler.get_job(flow.id):
            scheduler.remove_job(flow.id)


def _configured_podcast_asr_worker():
    """Resolve an ASR worker from stage authority, independent of target UI readiness.

    Full target readiness gates new admin enqueue requests.  A durable ASR
    worker must remain able to poll and settle already-paid tasks when an
    unrelated downstream executor (translate/analyze/digest/script) is absent.
    """

    podcast_config = settings.podcast
    if not podcast_config.processing_enabled:
        return None
    policy = PodcastStagePolicy(podcast_config)
    try:
        policy.require_stage("asr", boundary="claim")
    except PodcastStageDenied:
        return None
    worker = podcast_processing_providers.worker_for("asr")
    if worker is None:
        return None
    return worker


def _configured_podcast_full_analysis_worker():
    podcast_config = settings.podcast
    if not podcast_config.processing_enabled:
        return None
    try:
        PodcastStagePolicy(podcast_config).require_stage("analyze", boundary="claim")
    except PodcastStageDenied:
        return None
    return podcast_processing_providers.worker_for("analyze")


# 精品导读候选巡检要把全部「有逐字稿分析」的单集过一遍。它不必跟着 10 秒一拍的
# worker 跑:候选只在一次分析落定、发布变化或重试到点时才会变,晚一分钟发现没有
# 区别(issue #318)。本拍 worker 确实推进了工作时不等,立即巡检。
PODCAST_PREMIUM_SCAN_INTERVAL_SECONDS = 60.0
_podcast_premium_scan_at: float | None = None


def _podcast_premium_scan_due(
    actions: tuple[str, ...], *, clock: Callable[[], float] = time.monotonic
) -> bool:
    """Whether this worker tick should also look for premium-guide candidates."""

    global _podcast_premium_scan_at
    current = clock()
    progressed = any(action != "idle" for action in actions)
    if (
        not progressed
        and _podcast_premium_scan_at is not None
        and current - _podcast_premium_scan_at < PODCAST_PREMIUM_SCAN_INTERVAL_SECONDS
    ):
        return False
    _podcast_premium_scan_at = current
    return True


async def execute_podcast_asr_worker_job() -> tuple[str, ...]:
    """Advance bounded ASR and full-analysis work from the durable queue."""

    resolved = _configured_podcast_asr_worker()
    analysis_worker = _configured_podcast_full_analysis_worker()
    if resolved is None and analysis_worker is None:
        return ()
    worker = resolved
    runtime_config = settings.podcast_worker
    worker_config = AsrWorkerConfig(
        worker_id=f"podcast-asr:{settings.podcast.authority_id}",
        lease_seconds=runtime_config.lease_seconds,
        fallback_retry_seconds=runtime_config.fallback_retry_seconds,
        next_stage_by_target={
            "transcript": None,
            "full_analysis": "analyze",
            "digest_blog": "translate",
        },
    )

    def _run_steps() -> tuple[str, ...]:
        actions: list[str] = []
        for _ in range(runtime_config.max_steps_per_tick):
            if worker is None:
                break
            try:
                with Session(db_sink.engine) as session:
                    # Resolve once and pass this exact effective snapshot as the
                    # runner's accounting authority.  A concrete provider bundle
                    # must build its adapter/planner from policy.aliyun_isi rather
                    # than resolving KV a second time.
                    effective_aliyun = podcast_speech_config_service.resolve_config(
                        session
                    )
                    session.rollback()
                    if not podcast_processing_providers.stage_worker_ready(
                        "asr", effective_aliyun
                    ):
                        break
                    policy = PodcastStagePolicy(
                        settings.podcast,
                        aliyun_isi=(
                            effective_aliyun
                            if not isinstance(effective_aliyun, BailianSpeechConfig)
                            else None
                        ),
                        bailian_speech=(
                            effective_aliyun
                            if isinstance(effective_aliyun, BailianSpeechConfig)
                            else None
                        ),
                    )
                    step = worker(session, config=worker_config, policy=policy)
                if not isinstance(step, AsrWorkerStep):
                    raise TypeError("Podcast ASR worker returned an invalid step")
            except Exception as exc:  # noqa: BLE001 - retry on the next bounded tick
                # Break instead of continuing: a deterministic configuration or
                # code fault must not spin max_steps times in the same tick.  A
                # fresh Session on the next scheduled tick provides isolation.
                _dorami_logger.warning(
                    "Podcast ASR worker step failed (%s)", type(exc).__name__
                )
                break
            actions.append(step.action)
            if step.action == "idle":
                break
        if analysis_worker is not None:
            with Session(db_sink.engine) as llm_session:
                llm_config = daily_brief_service.resolve_llm_config(llm_session)
            if llm_config.configured:
                for _ in range(runtime_config.max_steps_per_tick):
                    with Session(db_sink.engine) as session:
                        step = asyncio.run(
                            analysis_worker(
                                session,
                                config=podcast_full_analysis_service.FullAnalysisWorkerConfig(
                                    worker_id=(
                                        f"podcast-analysis:{settings.podcast.authority_id}"
                                    ),
                                    lease_seconds=runtime_config.lease_seconds,
                                    retry_seconds=runtime_config.fallback_retry_seconds,
                                    llm_config=llm_config,
                                    map_concurrency=llm_config.map_concurrency,
                                ),
                                podcast_config=settings.podcast,
                                policy=PodcastStagePolicy(settings.podcast),
                            )
                        )
                    actions.append(step.action)
                    if step.action == "idle":
                        break
        return tuple(actions)

    try:
        actions = await asyncio.to_thread(_run_steps)
        if not _podcast_premium_scan_due(actions):
            return actions

        def _read_threshold():
            with Session(db_sink.engine) as threshold_session:
                return podcast_premium_service.get_threshold(threshold_session)

        premium_threshold = await asyncio.to_thread(_read_threshold)
        for episode_id in await asyncio.to_thread(
            podcast_premium_guide_service.pending_premium_guide_candidates,
            db_sink.engine,
            minimum_duration_seconds=settings.podcast.premium_min_duration_seconds,
            score_threshold=premium_threshold,
        ):
            schedule_podcast_premium_guide(episode_id)
        return actions
    except Exception as exc:  # noqa: BLE001 - one worker cannot stop the scheduler
        # Thread infrastructure errors are handled without stopping APScheduler.
        _dorami_logger.warning(
            "Podcast ASR worker tick failed (%s)", type(exc).__name__
        )
        return ()


def reload_podcast_asr_worker_schedule() -> None:
    """Register one delayed ASR tick, or remove it when readiness disappears."""

    # (重新)注册 worker 之后的第一拍总要巡检一次精品导读候选:重启前已经落定、
    # 还没来得及排上的候选靠它接续。
    global _podcast_premium_scan_at
    _podcast_premium_scan_at = None
    if (
        _configured_podcast_asr_worker() is None
        and _configured_podcast_full_analysis_worker() is None
    ):
        if scheduler.get_job(PODCAST_ASR_WORKER_JOB_ID):
            scheduler.remove_job(PODCAST_ASR_WORKER_JOB_ID)
        return
    interval_seconds = settings.podcast_worker.tick_seconds
    scheduler.add_job(
        execute_podcast_asr_worker_job,
        "interval",
        seconds=interval_seconds,
        next_run_time=(
            datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(seconds=interval_seconds)
        ),
        id=PODCAST_ASR_WORKER_JOB_ID,
        replace_existing=True,
        max_instances=1,
        **interval_job_options(seconds=interval_seconds),
    )


async def execute_remote_sync_job():
    """定时回调：远程内容同步拉取。凭据只进任务内存，失败仅记录，不影响调度引擎。

    与手动 start 端点复用同一后台 job 构造（api.routers.remote_sync）；成功后
    落 KV 游标。防重叠：上一轮 job 仍 queued/running 时跳过本轮。
    """
    engine = db_sink.engine
    schedule = remote_sync_service.load_schedule(engine, include_secret=True)
    if not (
        schedule.get("enabled")
        and schedule.get("base_url")
        and schedule.get("username")
        and schedule.get("password")
    ):
        _dorami_logger.warning("定时远程同步触发但配置不完整，跳过本轮")
        return

    # 防重叠：已有排队/运行中的同步任务时不再叠加。
    existing = jobs_service.list_jobs(
        engine, job_type=remote_sync_service.REMOTE_SYNC_JOB_TYPE, limit=5
    )
    if any(j.get("status") in ("queued", "running") for j in existing):
        _dorami_logger.info("上一轮远程同步仍在进行，跳过本轮定时触发")
        return

    # 增量起点：取该目标 KV 游标(按规整后的 base_url 分目标；无则全量)。
    try:
        normalized_base = remote_sync_service.normalize_base_url(schedule["base_url"])
    except remote_sync_service.RemoteSyncError as exc:
        _dorami_logger.warning("定时远程同步 base_url 非法，跳过本轮: %s", exc)
        return
    target = (remote_sync_service.load_sync_state(engine).get("targets") or {}).get(
        normalized_base
    ) or {}
    fetched_date_start = target.get("last_fetched_date") or None
    source_ids = schedule.get("source_ids") or None

    try:
        protocol = schedule.get("protocol") or "v2"
        v2_probe = None
        if protocol == "v2":
            from services import sync_console

            v2_probe = await remote_sync_service.probe(
                schedule["base_url"],
                schedule["username"],
                schedule["password"],
                protocol="v2",
                since=sync_console.sync_checkpoint_since(engine, normalized_base),
            )
            sync_console.record_probe(engine, v2_probe, probed_at=_now_iso())
        remote_sync_router.launch_remote_sync_job(
            engine,
            base_url=schedule["base_url"],
            username=schedule["username"],
            password=schedule["password"],
            fetched_date_start=fetched_date_start,
            source_ids=source_ids,
            created_by="system",
            protocol=protocol,
            v2_probe=v2_probe,
        )
        _dorami_logger.info("⏰ 定时远程同步已启动（目标 %s）", normalized_base)
    except Exception as exc:  # noqa: BLE001 启动失败不影响调度引擎
        _dorami_logger.error("定时远程同步启动失败: %s", exc)


def reload_remote_sync_schedule():
    """远程同步配置变更后热生效：精准增删 remote_sync 这一个 job。"""
    schedule = remote_sync_service.load_schedule(db_sink.engine)
    cron_expr = str(schedule.get("cron") or "")
    if schedule.get("enabled") and len(cron_expr.split()) == 5:
        add_cron_job("remote_sync", execute_remote_sync_job, cron_expr, [])
    elif scheduler.get_job("remote_sync"):
        scheduler.remove_job("remote_sync")


async def execute_user_rss_refresh_job():
    """定时回调:批量抓取活跃用户自定源(v3.40)。

    每轮 = 组装 active 用户源 items → run_collection_items(与 fetch-active-rss 同构)
    → 连续失败达阈值者自动停抓。总闸关闭/无活跃用户源时空跑返回;
    max_instances=1(注册处)防上一轮未完时叠加。
    """
    from api.routers.source_configs import build_source_fetch_params, resolve_source_fetcher_id

    with Session(db_sink.engine) as session:
        if not user_sources_service.feature_enabled(session):
            return
        records = session.exec(
            select(SourceConfigRecord)
            .where(SourceConfigRecord.owner_username != "")
            .where(SourceConfigRecord.is_active == True)  # noqa: E712
            .where(SourceConfigRecord.source_type.in_(["rss", "atom", "podcast", "podcast_rss"]))
            .order_by(SourceConfigRecord.source_id)
        ).all()
        items = []
        for record in records:
            fetcher_id = resolve_source_fetcher_id(record)
            if not fetcher_id:
                continue
            items.append({
                "source_id": record.source_id,
                "fetcher_id": fetcher_id,
                "params": build_source_fetch_params(record, {}),
            })
    # SSRF 组装复检(方案 §4;generic_rss 执行层的 ssrf_guard 是主防线,此处双保险
    # 且能在日志里点名跳过的源——域名在添加后改指内网时,该源本轮直接不进队列)。
    if items:
        from urllib.parse import urlsplit as _urlsplit

        from services.media_store import SSRFError, ensure_public_host

        checked = []
        for item in items:
            feed_url = str(item["params"].get("feed_url") or "")
            try:
                await ensure_public_host(_urlsplit(feed_url).hostname or "")
                checked.append(item)
            except SSRFError:
                # 复检失败计入连续失败(codex 复检二轮新发现2):否则该源永远进不了
                # 执行层、也永远达不到自动停用阈值,每轮重复解析+告警。
                _dorami_logger.warning("用户自定源 SSRF 复检未通过,本轮跳过: %s", item["source_id"])
                with Session(db_sink.engine) as session:
                    state = session.get(SourceStateRecord, item["source_id"])
                    if state is None:
                        # 从未成功抓过的源也要累计(三轮收口:否则永远达不到停用阈值)
                        state = SourceStateRecord(
                            source_id=item["source_id"], fetcher_id=item["fetcher_id"],
                            updated_at=datetime.datetime.now().isoformat(),
                        )
                    now_iso = datetime.datetime.now().isoformat()
                    state.consecutive_failures += 1
                    state.failed_runs += 1
                    state.total_runs += 1
                    state.status = "failing"
                    state.last_failure_at = now_iso
                    state.latest_error_type = "ssrf_guard"
                    state.latest_error_message = "SSRF 复检未通过:feed 域名解析指向内网"
                    state.updated_at = now_iso
                    session.add(state)
                    session.commit()
            except Exception:  # noqa: BLE001 - 解析故障不拦(执行层守卫兜底)
                checked.append(item)
        items = checked
    if items:
        try:
            await run_collection_items(
                items, name="定时抓取: 用户自定源",
                trigger_type="scheduled", run_scope="saved_job",
            )
        except Exception as exc:  # noqa: BLE001 - 单轮失败只记录,不影响调度引擎
            _dorami_logger.warning("用户自定源定时抓取失败: %s", exc)
    with Session(db_sink.engine) as session:
        disabled = user_sources_service.auto_disable_failing(session)
    if disabled:
        _dorami_logger.warning("用户自定源连续失败达阈值,自动停抓: %s", ", ".join(disabled))
    # 孤儿 GC(检视返修 F8):绕过专用移除端点的退订路径(REST 订阅更新/删除、
    # 删号等)留下的无主用户源在此兜底清理,不再永久空转调度。
    try:
        with Session(db_sink.engine) as session:
            orphans = user_sources_service.purge_orphan_user_sources(session)
        if orphans:
            _dorami_logger.info("用户自定源孤儿清理: %s", ", ".join(orphans))
    except Exception:  # noqa: BLE001
        _dorami_logger.warning("用户自定源孤儿清理失败", exc_info=True)


def reload_user_rss_schedule():
    """用户自定源刷新间隔变更后热生效(总闸关闭时移除 job)。"""
    with Session(db_sink.engine) as session:
        enabled = user_sources_service.feature_enabled(session)
        minutes = user_sources_service.refresh_minutes(session)
    if enabled:
        scheduler.add_job(
            execute_user_rss_refresh_job, "interval", minutes=minutes,
            id="user_rss_refresh", replace_existing=True, max_instances=1,
            **interval_job_options(minutes=minutes),
        )
    elif scheduler.get_job("user_rss_refresh"):
        scheduler.remove_job("user_rss_refresh")


# ==================== 1. 数据台账与 CRUD ====================
# BatchOpParams 已迁至 api/schemas.py（下方 import re-export，供 articles 批量操作使用）。


# SourceConfigCreate / SourceConfigUpdate / SourceFetchParams 已迁至
# api/routers/source_configs.py（下方 import re-export）。
# SourceBuilder* 请求模型已迁出至 api/routers/ingest.py。


# FetchBatchItem / FetchBatchParams 已迁至 api/routers/fetchers.py（下方 import re-export）。
# SocialPostImport* 请求模型随 /api/import/social-posts 退役(issue #262 推送入口统一波)。


# SubscriptionFilters / SubscriptionDeliveryPolicy / SubscriptionCreate /
# SubscriptionUpdate 已迁至 api/routers/subscriptions.py（下方 import re-export）。


# serialize_source_config / normalize_source_id / parse_json_object /
# resolve_source_fetcher_id / build_source_fetch_params 已迁至
# api/routers/source_configs.py（下方 import re-export）。


# normalize_social_source_id / build_social_post_content 随社交导入退役(issue #262)。


def resolve_state_source_id(fetcher_id: str, params: Optional[Dict[str, Any]], result: Any = None) -> str:
    if result and getattr(result, "latest_content_source_id", ""):
        return result.latest_content_source_id
    if params:
        source_id = str(params.get("source_id", "")).strip()
        if source_id:
            return source_id
    return fetcher_id


def classify_error(error: Exception | str | None) -> str:
    if not error:
        return ""
    message = str(error).lower()
    if "unknown" in message or "未知" in message:
        return "configuration_error"
    if "timeout" in message or "connect" in message or "network" in message:
        return "network_error"
    if "http" in message or "status" in message:
        return "http_error"
    if "parse" in message or "解析" in message:
        return "parse_error"
    return error.__class__.__name__ if isinstance(error, Exception) else "runtime_error"


def _user_source_collection_blocked(
    session: Session,
    source_id: str,
    source: SourceConfigRecord | None = None,
) -> bool:
    """Fence deleted/retired custom sources at collection transaction edges."""

    record = source if source is not None else session.get(SourceConfigRecord, source_id)
    is_custom = user_sources_service.is_user_source(source_id) or bool(
        record is not None and (record.owner_username or "").strip()
    )
    return bool(
        is_custom
        and (
            record is None
            or record.retired_at is not None
            or not record.is_active
        )
    )


def _claim_local_source_state(state: SourceStateRecord) -> None:
    """本机开始自己跑这个源:源状态从此是本机的(issue #263)。

    行上若还是上游同步来的状态,清掉同步印记并把运行计数归零——那些计数是上游的运行史,
    不和本机的混在一起。之后上游的状态只有在比本机更新时才会覆盖回来。
    """

    if not (state.authority_id or "").strip():
        return
    state.authority_id = ""
    state.authority_revision = ""
    state.total_runs = 0
    state.success_runs = 0
    state.failed_runs = 0
    state.consecutive_failures = 0


def mark_source_state_started(fetcher_id: str, params: Dict[str, Any], run_id: int):
    source_id = resolve_state_source_id(fetcher_id, params)
    now = _now_iso()
    with Session(db_sink.engine) as session:
        if _user_source_collection_blocked(session, source_id):
            return
        if not sync_consumer_policy.local_source_operation_allowed(
            session, source_id, operation="collection"
        ):
            return
        state = session.get(SourceStateRecord, source_id)
        if not state:
            state = SourceStateRecord(
                source_id=source_id,
                fetcher_id=fetcher_id,
                status="running",
                last_started_at=now,
                last_run_id=run_id,
                updated_at=now
            )
        else:
            _claim_local_source_state(state)
            state.fetcher_id = fetcher_id
            state.status = "running"
            state.last_started_at = now
            state.last_run_id = run_id
            state.updated_at = now
        session.add(state)
        session.commit()


def mark_source_state_finished(
        fetcher_id: str,
        params: Dict[str, Any],
        run_id: int,
        status: str,
        result: Any = None,
        error: Exception | str | None = None
):
    source_id = resolve_state_source_id(fetcher_id, params, result)
    now = _now_iso()
    with Session(db_sink.engine) as session:
        if _user_source_collection_blocked(session, source_id):
            return
        if not sync_consumer_policy.local_source_operation_allowed(
            session, source_id, operation="collection"
        ):
            return
        state = session.get(SourceStateRecord, source_id)
        if not state:
            state = SourceStateRecord(
                source_id=source_id,
                fetcher_id=fetcher_id,
                status="unknown",
                last_run_id=run_id,
                updated_at=now
            )

        _claim_local_source_state(state)
        state.fetcher_id = fetcher_id
        state.last_run_id = run_id
        state.last_completed_at = now
        state.total_runs += 1
        state.latest_fetched_count = getattr(result, "fetched_count", 0) if result else 0
        state.latest_saved_count = getattr(result, "saved_count", 0) if result else 0
        state.latest_skipped_count = getattr(result, "skipped_count", 0) if result else 0

        if status == "success":
            state.status = "healthy"
            state.last_success_at = now
            state.success_runs += 1
            state.consecutive_failures = 0
            state.latest_error_type = ""
            state.latest_error_message = None
            latest_content_id = getattr(result, "latest_content_id", "") if result else ""
            latest_cursor_value = getattr(result, "latest_cursor_value", "") if result else ""
            latest_publish_date = getattr(result, "latest_content_publish_date", "") if result else ""
            if latest_content_id:
                state.last_content_id = latest_content_id
                state.last_cursor_value = latest_cursor_value or latest_content_id
            if latest_publish_date:
                state.last_cursor_date = latest_publish_date
            if result and getattr(result, "latest_content_type", ""):
                state.content_type = result.latest_content_type
        else:
            state.status = "failing"
            state.last_failure_at = now
            state.failed_runs += 1
            state.consecutive_failures += 1
            state.latest_error_type = classify_error(error)
            state.latest_error_message = str(error) if error else None

        state.updated_at = now
        session.add(state)
        session.commit()


# derive_health_status / build_fetcher_health / build_fetcher_health_from_state
# 已迁至 api/routers/monitoring.py（共享健康汇总 helper，re-export 见顶部 import）。


async def run_fetcher_with_tracking(
        fetcher_id: str,
        params: Dict[str, Any],
        trigger_type: str = "manual",
        job_id: Optional[int] = None,
        job_run_id: Optional[int] = None,
        run_scope: str = "ad_hoc",
) -> Dict[str, Any]:
    logical_node_id = str(fetcher_id or "").strip()
    params = dict(params)
    with Session(db_sink.engine) as authority_session:
        execution_fetcher_id, params = resolve_collection_node(
            authority_session,
            logical_node_id,
            params,
        )
        source_id = resolve_state_source_id(execution_fetcher_id, params)
        source = authority_session.get(SourceConfigRecord, source_id)
        if _user_source_collection_blocked(authority_session, source_id, source):
            raise ValueError(f"用户自定源 {source_id} 已移除或退役，拒绝采集")
        is_user_source_run = bool(
            user_sources_service.is_user_source(source_id)
            or (source is not None and (source.owner_username or "").strip())
        )
        is_podcast_run = bool(
            execution_fetcher_id == "generic_podcast_rss"
            or (
                source is not None
                and (source.source_type or "").strip().lower() in PODCAST_SOURCE_TYPES
            )
        )
        if not sync_consumer_policy.local_source_operation_allowed(
            authority_session, source_id, operation="collection"
        ):
            # issue #263 起只剩读者自定源的规则(源须启用且功能总闸开着);公共源恒放行。
            raise ValueError(
                f"自定源 {source_id} 未启用或自定源功能已关闭，本机不抓取"
            )
        if is_podcast_run:
            if (
                source is None
                or (source.source_type or "").strip().lower() not in PODCAST_SOURCE_TYPES
            ):
                raise ValueError("Podcast 采集必须绑定真实的 Podcast SourceConfig")
            try:
                require_podcast_stage("fetch", boundary="provider_submit")
            except PodcastStageDenied as exc:
                raise ValueError(str(exc)) from exc
            # Direct/internal callers cannot override the configured source identity.
            params["source_id"] = source.source_id
            params["feed_url"] = source.url
    run_id = create_fetch_run(
        logical_node_id,
        params,
        trigger_type=trigger_type,
        job_id=job_id,
        job_run_id=job_run_id,
        run_scope=run_scope,
    )
    mark_source_state_started(execution_fetcher_id, params, run_id)
    fetcher_class = fetcher_registry.get_class(execution_fetcher_id)
    if not fetcher_class:
        message = f"未知的源: {logical_node_id}"
        finish_fetch_run(run_id, status="failed", error_message=message)
        mark_source_state_finished(execution_fetcher_id, params, run_id, status="failed", error=message)
        raise ValueError(message)

    try:
        fetcher = fetcher_class()
        result = await pipeline.run_task(
            fetcher,
            lineage={
                "fetch_run_id": run_id,
                "job_id": job_id,
                "job_run_id": job_run_id,
                "run_scope": run_scope,
            },
            **params,
        )
        with Session(db_sink.engine) as authority_session:
            authority_taken = not sync_consumer_policy.local_source_operation_allowed(
                authority_session, source_id, operation="collection"
            )
            current_source = authority_session.get(SourceConfigRecord, source_id)
            user_source_revoked = bool(
                is_user_source_run
                and _user_source_collection_blocked(
                    authority_session, source_id, current_source
                )
            )
            podcast_revoked = False
            podcast_revoke_reason = ""
            if is_podcast_run:
                if (
                    current_source is None
                    or (current_source.source_type or "").strip().lower() not in PODCAST_SOURCE_TYPES
                ):
                    podcast_revoked = True
                    podcast_revoke_reason = "Podcast SourceConfig 已删除或身份已改变"
                else:
                    try:
                        require_podcast_stage("fetch", boundary="commit")
                    except PodcastStageDenied as exc:
                        podcast_revoked = True
                        podcast_revoke_reason = str(exc)
        if authority_taken or user_source_revoked or podcast_revoked:
            # The run began locally but lost authority while network work was in
            # flight. DatabaseStorage fenced every late article commit; do not
            # recreate local readiness or enqueue analysis after handoff.
            with Session(db_sink.engine) as cleanup_session:
                cleanup_session.exec(
                    delete(ArticleRecord).where(ArticleRecord.fetch_run_id == run_id)
                )
                cleanup_session.commit()
            reason = (
                # issue #263 起这条只对读者自定源成立(运行途中被停用 / 功能总闸被关)
                f"自定源 {source_id} 已停用或自定源功能已关闭"
                if authority_taken
                else (
                    f"用户自定源 {source_id} 已移除或退役"
                    if user_source_revoked
                    else podcast_revoke_reason
                )
            )
            raise RuntimeError(f"{reason}，本次本地采集作废")
        finish_fetch_run(run_id, status="success", result=result)
        mark_source_state_finished(execution_fetcher_id, params, run_id, status="success", result=result)
        analysis_queued_count = queue_article_analysis_after_commit(result.saved_content_ids)
        schedule_media_prefetch(result.saved_content_ids)
        return {
            "status": "success",
            "run_id": run_id,
            "job_id": job_id,
            "job_run_id": job_run_id,
            "fetcher_id": logical_node_id,
            "execution_fetcher_id": execution_fetcher_id,
            "fetched_count": result.fetched_count,
            "saved_count": result.saved_count,
            "skipped_count": result.skipped_count,
            "saved_content_ids": result.saved_content_ids,
            "analysis_queued_count": analysis_queued_count,
        }
    except Exception as e:
        with Session(db_sink.engine) as cleanup_session:
            cleanup_required = not sync_consumer_policy.local_source_operation_allowed(
                cleanup_session, source_id, operation="collection"
            )
            if is_user_source_run:
                cleanup_required = cleanup_required or _user_source_collection_blocked(
                    cleanup_session, source_id
                )
            if is_podcast_run:
                current_source = cleanup_session.get(SourceConfigRecord, source_id)
                cleanup_required = cleanup_required or bool(
                    current_source is None
                    or (current_source.source_type or "").strip().lower() not in PODCAST_SOURCE_TYPES
                )
            if cleanup_required:
                cleanup_session.exec(
                    delete(ArticleRecord).where(ArticleRecord.fetch_run_id == run_id)
                )
                cleanup_session.commit()
        finish_fetch_run(run_id, status="failed", error_message=str(e))
        mark_source_state_finished(execution_fetcher_id, params, run_id, status="failed", error=e)
        raise


async def run_single_fetch_as_collection(
        fetcher_id: str,
        params: Dict[str, Any],
        name: str,
        trigger_type: str = "manual",
        run_scope: str = "ad_hoc",
        job_id: Optional[int] = None,
) -> Dict[str, Any]:
    job_run_id = create_collection_job_run(
        name=name,
        trigger_type=trigger_type,
        node_count=1,
        job_id=job_id,
        run_scope=run_scope,
    )
    try:
        result = await run_fetcher_with_tracking(
            fetcher_id,
            params,
            trigger_type=trigger_type,
            job_id=job_id,
            job_run_id=job_run_id,
            run_scope=run_scope,
        )
        finish_collection_job_run(
            job_run_id,
            status="success",
            child_run_ids=[result["run_id"]],
            fetched_count=result["fetched_count"],
            saved_count=result["saved_count"],
            skipped_count=result["skipped_count"],
        )
        return {**result, "job_run_id": job_run_id}
    except Exception as e:
        finish_collection_job_run(job_run_id, status="failed", failed_count=1, error_message=str(e))
        raise


async def run_collection_items(
        items: List[Dict[str, Any]],
        name: str,
        trigger_type: str = "manual",
        job_id: Optional[int] = None,
        run_scope: str = "ad_hoc",
        max_concurrency: Optional[int] = None,
) -> Dict[str, Any]:
    job_run_id = create_collection_job_run(
        name=name,
        trigger_type=trigger_type,
        node_count=len(items),
        job_id=job_id,
        run_scope=run_scope,
    )
    concurrency = max(int(max_concurrency or COLLECTION_FETCH_CONCURRENCY), 1)
    semaphore = asyncio.Semaphore(concurrency)

    async def run_one(item: Dict[str, Any]) -> Dict[str, Any]:
        fetcher_id = str(item.get("fetcher_id", "")).strip()
        params = item.get("params") or {}
        if not fetcher_id:
            return {"fetcher_id": fetcher_id, "status": "failed", "error": "空源 ID"}
        try:
            async with semaphore:
                return await run_fetcher_with_tracking(
                    fetcher_id,
                    params,
                    trigger_type=trigger_type,
                    job_id=job_id,
                    job_run_id=job_run_id,
                    run_scope=run_scope,
                )
        except Exception as e:
            return {"fetcher_id": fetcher_id, "status": "failed", "error": str(e)}

    results = await asyncio.gather(*(run_one(item) for item in items))
    child_run_ids = [result["run_id"] for result in results if result.get("run_id") is not None]
    fetched_count = sum(result.get("fetched_count", 0) for result in results)
    saved_count = sum(result.get("saved_count", 0) for result in results)
    skipped_count = sum(result.get("skipped_count", 0) for result in results)
    analysis_queued_count = sum(result.get("analysis_queued_count", 0) for result in results)
    failed_count = sum(1 for result in results if result.get("status") == "failed")
    errors = [
        f"{result.get('fetcher_id', '')}: {result.get('error')}"
        for result in results
        if result.get("status") == "failed" and result.get("error")
    ]
    saved_content_ids = [
        content_id
        for result in results
        for content_id in result.get("saved_content_ids", [])
    ]

    status = "success"
    if failed_count and failed_count == len(items):
        status = "failed"
    elif failed_count:
        status = "partial_failed"

    finish_collection_job_run(
        job_run_id,
        status=status,
        child_run_ids=child_run_ids,
        fetched_count=fetched_count,
        saved_count=saved_count,
        skipped_count=skipped_count,
        failed_count=failed_count,
        error_message="; ".join(errors[:3]) if errors else None,
    )
    return {
        "status": status,
        "job_id": job_id,
        "job_run_id": job_run_id,
        "count": len(items),
        "fetched_count": fetched_count,
        "saved_count": saved_count,
        "skipped_count": skipped_count,
        "analysis_queued_count": analysis_queued_count,
        "failed_count": failed_count,
        "error_message": "; ".join(errors[:3]) if errors else None,
        "saved_content_ids": saved_content_ids,
        "results": results,
    }


# ==================== 内容源目录（reader 面）====================
# GET /api/reader/sources 已迁出至 api/routers/reader.py。
# 订阅创建辅助（_create_single_source_subscription / ensure_default_subscriptions）留守，
# 被订阅生命周期与 reader Router 共用。


def _create_single_source_subscription(session: Session, username: str, source_id: str, name: str) -> None:
    """创建一个仅含 source_id 的单源订阅（不提交，由调用方统一 commit）。"""
    token = generate_subscription_token()
    now = _now_iso()
    record = ReaderSubscriptionRecord(
        owner_username=username,
        name=name,
        description="",
        filters_json=_json_dumps({"source_ids": source_id, "has_content": True}),
        delivery_policy_json=_json_dumps(normalize_delivery_policy()),
        token_hash=hash_subscription_token(token),
        token_preview=subscription_token_preview(token),
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    session.add(record)


# 新账号默认订阅名单(issue #56 落地页早报波起改为「代码缺省 + KV 覆盖」,见 services/reader_defaults);
# 这里保留同名再导出是测试与历史引用的兼容面,播种时以 reader_defaults.default_source_ids(session) 为准。
DEFAULT_SUBSCRIPTION_SOURCE_IDS = reader_defaults_service.DEFAULT_SUBSCRIPTION_SOURCE_IDS
DEFAULTS_SEEDED_KEY_PREFIX = "reader_defaults_seeded"


def ensure_default_subscriptions(username: str) -> None:
    """为读者账号首次播种默认订阅（仅一次）。

    由读者门控端点调用，故调用方即可读账号；用每用户一次的 KV 标记守卫，
    保证取消默认订阅后不会被重新加回。
    """
    # 游客身份不播种(issue #213):访客没有订阅行,范围取保留账号——其订阅由 sync_guest_subscriptions 镜像。
    if not username or accounts_service.is_guest_username(username):
        return
    key = f"{DEFAULTS_SEEDED_KEY_PREFIX}:{username}"
    registry_meta = _registry_source_meta()
    with Session(db_sink.engine) as session:
        if daily_brief_service.get_setting(session, key, ""):
            return
        # 幂等判定要用原始订阅并集（include_hidden）：默认减隐藏的解析结果会把
        # 已订阅但被临时隐藏的源误判为「未订阅」，导致重复播种。
        existing = set(resolve_subscribed_source_ids(session, username, include_hidden=True))
        for source_id in reader_defaults_service.default_source_ids(session):
            if source_id in existing:
                continue
            name = system_source_name(source_id) or _friendly_source_name(source_id, registry_meta)
            _create_single_source_subscription(session, username, source_id, name)
            # 与一键订阅同语义：播种即初始化未读水位（backlog 式，最近 K 篇成为未读积压），
            # 新账号首屏就有未读可读，而不是一片「全已读」。
            reader_state_service.init_cursor_with_backlog(session, username=username, source_id=source_id)
        # set_setting 内部 commit，会一并提交上面新增的订阅记录。
        daily_brief_service.set_setting(session, key, _now_iso())


def sync_guest_subscriptions() -> bool:
    """游客保留账号的订阅行镜像默认订阅名单(issue #213):增缺删多,返回是否有变化。

    只认本函数建的单源行,多源 / 异形 / 停用行一律删掉重建——保证游客范围恒等于名单。
    不写水位:已读按访客身份另记,访客首次拉未读数时按 backlog 语义懒初始化(新账号同款)。
    """
    owner = accounts_service.GUEST_USERNAME
    registry_meta = _registry_source_meta()
    with Session(db_sink.engine) as session:
        if session.get(UserRecord, owner) is None:
            return False
        desired = list(reader_defaults_service.default_source_ids(session))
        kept: Dict[str, ReaderSubscriptionRecord] = {}
        changed = False
        rows = session.exec(
            select(ReaderSubscriptionRecord).where(ReaderSubscriptionRecord.owner_username == owner)
        ).all()
        for row in rows:
            ids = subscription_source_ids(row)
            if row.is_active and len(ids) == 1 and ids[0] in desired and ids[0] not in kept:
                kept[ids[0]] = row
                continue
            session.delete(row)
            changed = True
        for source_id in desired:
            if source_id in kept:
                continue
            name = system_source_name(source_id) or _friendly_source_name(source_id, registry_meta)
            _create_single_source_subscription(session, owner, source_id, name)
            changed = True
        if changed:
            session.commit()
    return changed


def ensure_guest_identity() -> bool:
    """按总闸对齐游客保留账号并同步其订阅(幂等):启动、开关总闸、改默认名单后调用。

    订阅有变化时替游客早报发起一次当日重编(与下架源扇出同一原因),当天的游客版跟上新名单。
    返回订阅是否有变化。
    """
    if not runtime_reader_enabled():
        return False
    with Session(db_sink.engine) as session:
        enabled = guest_access_service.guest_access_enabled(session)
        accounts_service.ensure_guest_account(session, enabled=enabled)
    changed = sync_guest_subscriptions()
    if changed and enabled:
        try:
            personal_briefs_router.trigger_today_revision(
                db_sink.engine, accounts_service.GUEST_USERNAME, "subscription_changed"
            )
        except Exception:  # noqa: BLE001 - 定时 / 首开兜底
            _dorami_logger.warning("游客早报重编触发失败", exc_info=True)
    return changed


# ==================== 阅读器订阅/收藏/计量（reader 面）====================
# 一键订阅/退订、阅读计量、收藏增删查、个人聚合令牌已迁出至 api/routers/reader.py
# （见 app.include_router）。reader 网关仍由中间件统一强制（READER_API_PREFIXES 含 /api/reader）。

# ==================== 阅读器 AI（用户面：翻译 / 问答）====================
# translate/ask 已迁出至 api/routers/reader.py
# （_require_reader_ai / _recent_subscribed_articles 随迁）。
# 订阅生命周期（/api/subscriptions/*）、单订阅令牌拉取/检索
# （/api/public/subscriptions/{id}/articles）、个人聚合拉取
# （/api/public/feed/articles[.md]）已迁出至 api/routers/subscriptions.py
# （含 SubscriptionCreate/Update/Filters/DeliveryPolicy/PublicSubscriptionSearchBody
#  与 _owned_subscription_or_404；见 app.include_router）。


# ==================== 0. 数据源配置 ====================
# /api/source-configs* 端点（CRUD/toggle/fetch + fetch-active-rss/web + podcast catalog）
# 已迁出至 api/routers/source_configs.py（含 SourceConfigCreate/Update/SourceFetchParams
# 与 serialize_source_config/normalize_source_id/parse_json_object/resolve_source_fetcher_id/
# build_source_fetch_params；见 app.include_router）。


# ==================== 数据接入（source-builder / import）====================
# /api/source-builder/* 已迁出至 api/routers/ingest.py（见 app.include_router）;
# /api/import/social-posts 已退役(issue #262)。collector 网关仍由中间件统一强制。


# /api/archive/export|import/articles.jsonl 已迁出至 api/routers/archive_sync.py
# （见 app.include_router）。


# GET /api/articles（列表/查询，含订阅作用域）已迁出至 api/routers/articles.py
# （见 app.include_router）。下方 /api/feed/articles[.md] 暂留（依赖采集投递作用域 helper）。


# /api/feed/articles[.md]（投递视图）已迁出至 api/routers/articles.py
# （依赖 collection_planning.resolve_delivery_source_ids；见 app.include_router）。


# 单条读取/手工录入/更新/删除/批量删除（GET|POST|PUT|DELETE /api/articles*）
# 与 ArticleUpdateParams、_maybe_rewind_daily_brief_cursor 已迁出至
# api/routers/articles.py（见 app.include_router）。


# ==================== 2. 调度与抓取 (注册中心化) ====================

# 抓取器目录与即时触发 —— GET /api/fetchers、POST /api/fetch/batch、
# POST /api/fetch/{fetcher_id}（含 FetchBatchItem/Params）已迁出至
# api/routers/fetchers.py（抓取核心 run_collection_items/run_single_fetch_as_collection
# 仍留守本文件，经其 _app() 调用。见 app.include_router）。
# GET /api/source-health 等监控端点见 api/routers/monitoring.py。


# ==================== LLM 配置 & 每日日报（collector/admin） ====================
# 端点已迁出至 api/routers/daily_brief.py（见 app.include_router）。
# collector 网关仍由中间件统一强制（COLLECTOR_API_PREFIXES 含 /api/llm、/api/daily-brief）。


# 向量化/RAG 端点已随 v3.31 退役清仓波整体移除（见 docs/archive/rag-retirement-plan.md）。


@app.get("/api/jobs/{job_id}")
async def get_background_job(job_id: str):
    """查询后台任务状态/进度/结果（采集运行、媒体回填等长任务）。"""
    job = jobs_service.get_job(db_sink.engine, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在或已过期")
    return job


# ==================== 4. 定时任务 ====================
# CollectionJobCreate/Update 已迁至 api/routers/collection.py（下方 import re-export）。


# 采集调度 CRUD —— /api/collection-jobs*、/api/collection-job-runs* 已迁出至
# api/routers/collection.py（含 serialize_collection_job[_run] 与
# CollectionJob Create/Update；/api/node-groups* 与 /api/tasks* 已随实体简化
# 阶段 2 退役——存量数据由 Alembic 迁移内联/转换为采集任务）；
# 抓取核心 run_collection_items 与调度注册 load_tasks_to_scheduler 仍留守本文件，
# 经 collection 路由的 _app() 调用。见 app.include_router）。


# ==================== 5. 抓取运行历史 ====================
# GET /api/fetch-runs 与 /api/fetch-runs/{run_id} 已迁至 api/routers/monitoring.py。


# ==================== MCP Server Management ====================

_MCP_TOOLS_MANIFEST = [
    {"name": "search_articles",
     "description": "关键词全文搜索文章（标题+正文，中英文皆可），可按日期/来源/类型过滤；必须携带 subscription_token，结果限定到订阅范围"},
    {"name": "browse_articles",
     "description": "按条件过滤浏览文章列表（来源、类型、日期区间），适合日报生成；必须携带 subscription_token，结果限定到订阅范围"},
    {"name": "get_article",
     "description": "按 ID 获取单篇文章完整内容（含正文）；必须携带 subscription_token 并校验订阅范围"},
    {"name": "list_sources",
     "description": "列出所有已知数据来源，获取可用的 source_id 和 content_type（无需令牌）"},
    {"name": "get_rag_context",
     "description": "关键词检索后组装格式化上下文字符串；必须携带 subscription_token，结果限定到订阅范围"},
]


@app.get("/api/mcp/status")
def get_mcp_status(request: Request):
    base = str(request.base_url).rstrip("/")
    return {
        "enabled": _mcp_enabled,
        "url": f"{base}/mcp",
        "tools": _MCP_TOOLS_MANIFEST,
    }


@app.post("/api/mcp/toggle")
def toggle_mcp():
    global _mcp_enabled
    _mcp_enabled = not _mcp_enabled
    with Session(db_sink.engine) as session:
        rec = session.get(AppSettingRecord, "mcp_enabled")
        if rec is None:
            rec = AppSettingRecord(key="mcp_enabled", value=str(_mcp_enabled).lower())
            session.add(rec)
        else:
            rec.value = str(_mcp_enabled).lower()
            session.add(rec)
        session.commit()
    return {"enabled": _mcp_enabled}
