"""订阅与个人聚合 feed 的查询 service（阶段1 共享 helper 模块化）。

把原本散落在 app.py、被 subscriptions/public-feed/mcp/reader 多域共享的「令牌 →
作用域 → 文章」查询逻辑集中到此：订阅序列化、令牌解析订阅/归属用户、按订阅或
按用户聚合拉取文章、已订阅来源并集。

仅依赖 ORM、tokens（令牌哈希）、sources（subscription_source_ids）、articles_view
（查询过滤器）与 textutils 纯工具；自身打开 Session 的函数经 deps.get_db_sink() 取
引擎，不直接依赖 app 级可变全局，故可被任意 Router 安全 import、不与 api.app 成环。
"""

import hmac
from typing import Any, Dict, List, Optional

from fastapi import HTTPException
from sqlalchemy import and_, func, or_
from sqlmodel import Session, select

from api import deps
from api.articles_view import apply_article_query_filters
from api.sources import subscription_source_ids
from api.textutils import _json_loads
from api.tokens import hash_subscription_token, normalize_delivery_policy
from models.db import (
    ArticleRecord,
    ReaderFeedTokenRecord,
    ReaderSubscriptionRecord,
    SourceConfigRecord,
    UserRecord,
)
from services import source_visibility
from services.accounts import account_username_for
from services.token_usage import KIND_FEED, KIND_SUBSCRIPTION, TokenIdentity


def serialize_subscription(record: ReaderSubscriptionRecord, token: Optional[str] = None) -> Dict[str, Any]:
    data = {
        "id": record.id,
        "name": record.name,
        "description": record.description,
        "filters": _json_loads(record.filters_json, {}),
        "delivery_policy": normalize_delivery_policy(_json_loads(record.delivery_policy_json, {})),
        "token_preview": record.token_preview,
        "is_active": record.is_active,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }
    if token:
        data["token"] = token
    return data


def _subscription_owner_is_live_clause():
    """单订阅令牌归属校验：历史无归属订阅（owner_username 为空）保持仅可读公开源；
    凡绑定了非空 owner_username 的订阅，该账号必须真实存在、启用中且非游客保留账号。"""
    return or_(
        ReaderSubscriptionRecord.owner_username.is_(None),
        func.trim(ReaderSubscriptionRecord.owner_username) == "",
        and_(
            UserRecord.username.is_not(None),
            UserRecord.is_active == True,  # noqa: E712
            UserRecord.role != "guest",
        ),
    )


def effective_dsub_source_ids(
        session: Session,
        record: ReaderSubscriptionRecord,
) -> List[str]:
    """解析单条 ``ReaderSubscriptionRecord`` 对外可见的来源集合：
    - 统一减去管理面隐藏源；
    - 历史无归属 ``dsub_``（``owner_username`` 为空）严格收窄为允许外发的公开非凭证源，剥离全部用户自定源与含凭证源。
    """
    from services import user_sources

    unavailable = source_visibility.reader_unavailable_source_ids(session)
    visible = [sid for sid in subscription_source_ids(record) if sid and sid not in unavailable]
    if not visible:
        return []
    owner = (record.owner_username or "").strip()
    if not owner:
        all_user_sids = user_sources.user_source_ids(session)
        public_only = [
            sid
            for sid in visible
            if sid not in all_user_sids and not sid.startswith(user_sources.USER_SOURCE_PREFIX)
        ]
        return user_sources.external_ai_allowed_source_ids(session, public_only)
    return visible


def resolve_subscription_by_token(
        session: Session,
        subscription_id: int,
        token: str,
) -> ReaderSubscriptionRecord:
    if not token:
        raise HTTPException(status_code=401, detail="缺少订阅源访问令牌")
    record = session.exec(
        select(ReaderSubscriptionRecord)
        .outerjoin(UserRecord, UserRecord.username == ReaderSubscriptionRecord.owner_username)
        .where(
            ReaderSubscriptionRecord.id == subscription_id,
            ReaderSubscriptionRecord.is_active == True,  # noqa: E712
            _subscription_owner_is_live_clause(),
        )
    ).first()
    if (
        not record
        or not hmac.compare_digest(record.token_hash, hash_subscription_token(token))
    ):
        raise HTTPException(status_code=401, detail="订阅源访问令牌无效")
    return record


def query_subscription_articles(
        session: Session,
        subscription: ReaderSubscriptionRecord,
        skip: int = 0,
        limit: Optional[int] = None,
) -> tuple[list[ArticleRecord], Dict[str, Any]]:
    filters = _json_loads(subscription.filters_json, {})
    policy = normalize_delivery_policy(_json_loads(subscription.delivery_policy_json, {}))
    effective_limit = limit if limit is not None else policy["default_limit"]
    safe_limit = min(max(int(effective_limit), 1), policy["max_limit"])
    query = apply_article_query_filters(
        select(ArticleRecord),
        content_type=filters.get("content_type"),
        content_types=filters.get("content_types"),
        source_id=filters.get("source_id"),
        source_ids=filters.get("source_ids"),
        job_id=filters.get("job_id"),
        job_run_id=filters.get("job_run_id"),
        fetch_run_id=filters.get("fetch_run_id"),
        run_scope=filters.get("run_scope"),
        has_content=filters.get("has_content", True),
        search=filters.get("search"),
        publish_date_start=filters.get("publish_date_start"),
        publish_date_end=filters.get("publish_date_end"),
        fetched_date_start=filters.get("fetched_date_start"),
        fetched_date_end=filters.get("fetched_date_end"),
        session=session,
    )
    # 管理面隐藏的源在单订阅令牌交付中同样下架（读者面临时不可见的一部分）。
    unavailable = source_visibility.reader_unavailable_source_ids(session)
    if unavailable:
        query = query.where(
            or_(
                ArticleRecord.source_id.is_(None),
                ArticleRecord.source_id.notin_(sorted(unavailable)),
            )
        )
    # 用户自定源隔离(v3.40 检视返修 F1 + #362 R2 F3):
    # 1. 未显式圈定来源的订阅=「全库」语义，必须减去全部用户源；
    # 2. 历史无归属旧订阅（owner_username 为空）即便 filters 里曾写入私有源/含凭证源，也严格收窄为允许外发的公开源。
    ownerless = not (subscription.owner_username or "").strip()
    if ownerless or (not filters.get("source_id") and not filters.get("source_ids")):
        from services import user_sources

        cond = user_sources.exclude_user_sources_condition(session)
        if cond is not None:
            query = query.where(cond)
        if ownerless:
            private_or_cred = set(user_sources.user_source_ids(session))
            for cfg in session.exec(select(SourceConfigRecord)).all():
                if user_sources.source_is_credentialed(cfg):
                    private_or_cred.add(cfg.source_id)
            if private_or_cred:
                query = query.where(
                    or_(
                        ArticleRecord.source_id.is_(None),
                        ArticleRecord.source_id.notin_(sorted(private_or_cred)),
                    )
                )
    records = session.exec(
        query.order_by(ArticleRecord.fetched_date.desc()).offset(skip).limit(safe_limit)
    ).all()
    return records, {"limit": safe_limit, "policy": policy, "filters": filters}


def resolve_subscribed_source_ids(
        session: Session, username: str, *, include_hidden: bool = False
) -> List[str]:
    """Union of source_ids across the user's active subscriptions, sorted & de-duplicated.

    默认减去管理面隐藏的源（读者面临时下架）：本函数是订阅范围的单一咽喉——文章列表
    （subscribed_scope）、未读计数、聚合 feed、MCP/RAG 检索范围全部由此派生，故隐藏在此
    统一生效。订阅记录本身不动，恢复可见后范围自动回来。需要「原始订阅并集」的调用方
    （默认订阅播种的幂等判定等）显式传 include_hidden=True。
    """
    if not username:
        return []
    # 游客(issue #213):访客身份没有订阅行,范围一律取保留账号(其订阅镜像默认名单)。
    owner = account_username_for(username)
    subs = session.exec(
        select(ReaderSubscriptionRecord).where(
            ReaderSubscriptionRecord.owner_username == owner,
            ReaderSubscriptionRecord.is_active == True,  # noqa: E712
        )
    ).all()
    collected: set[str] = set()
    for sub in subs:
        collected.update(subscription_source_ids(sub))
    if not include_hidden:
        collected -= source_visibility.reader_unavailable_source_ids(session)
    return sorted(collected)


def resolve_personal_digest_source_ids(session: Session, username: str) -> List[str]:
    """Strict personal-digest scope (no global-filter or admin broadening)."""

    from services.personal_digest import resolve_personal_digest_source_ids as _resolve

    return _resolve(session, username)


def resolve_all_visible_source_ids(session: Session) -> List[str]:
    """全库可见检索域(v3.32 scope=all):归档里实际存在的 source_id 全集减隐藏源。

    与 resolve_subscribed_source_ids 同为范围解析的单一咽喉——发现页本就允许读者
    预览任意非隐藏源的文章,故全库问答对读者不泄露新信息;隐藏源(读者面临时下架)
    照旧排除。以 articles 实存 source_id 为准(注册表里无文章的源对检索无意义)。
    用户自定源(v3.40 私有订阅资产)同样排除——它们只经订阅域可达,scope=all 问答、
    admin MCP 令牌、IM bot 检索域都不吃用户源,私有内容不外溢。
    """
    from services.user_sources import USER_SOURCE_PREFIX

    rows = session.exec(select(ArticleRecord.source_id).distinct()).all()
    collected = {
        str(value) for value in rows
        if value and not str(value).startswith(USER_SOURCE_PREFIX)
    }
    collected -= source_visibility.reader_unavailable_source_ids(session)
    return sorted(collected)


def subscription_token_identity(session: Session, record: ReaderSubscriptionRecord) -> Optional[TokenIdentity]:
    """一条订阅自带的 ``dsub_`` 令牌是谁的、是哪一枚(交付计量用,issue #312)。

    在鉴权通过的那一刻调。订阅行与账号世代(建号时间)用**同一条语句**取——分两次读的话,中间若
    恰好删号又同名重建,会把旧订阅配上新账号的世代,这次调用就记到新人名下。读回来的令牌哈希
    与刚校验过的不一致(订阅在这一瞬间被删、被换了令牌)时返回 None:这次不记,不猜。
    """
    row = session.exec(
        select(
            ReaderSubscriptionRecord.owner_username,
            ReaderSubscriptionRecord.name,
            ReaderSubscriptionRecord.token_hash,
            ReaderSubscriptionRecord.token_preview,
            UserRecord.created_at,
        )
        .join(UserRecord, UserRecord.username == ReaderSubscriptionRecord.owner_username, isouter=True)
        .where(ReaderSubscriptionRecord.id == record.id)
    ).first()
    if row is None or row[2] != record.token_hash:
        return None
    owner, name, token_hash, preview, account_created_at = row
    return TokenIdentity(
        username=owner or "",
        kind=KIND_SUBSCRIPTION,
        token_hash=token_hash,
        preview=preview,
        subscription_id=record.id,
        subscription_name=name or "",
        account_created_at=account_created_at or "",   # 账号行不在:空串,永远对不上
    )


def resolve_feed_token_identity(session: Session, token: str) -> Optional[TokenIdentity]:
    """个人聚合令牌 → 它是谁的、是哪一枚；令牌缺失/无效/账户停用或不存在返回 None。

    令牌行、账号启用态与账号世代(建号时间)用同一条内连接语句取,理由同 ``subscription_token_identity``。
    """
    if not token:
        return None
    token_hash = hash_subscription_token(token)
    row = session.exec(
        select(
            ReaderFeedTokenRecord.owner_username,
            ReaderFeedTokenRecord.token_hash,
            ReaderFeedTokenRecord.token_preview,
            UserRecord.created_at,
        )
        .join(UserRecord, UserRecord.username == ReaderFeedTokenRecord.owner_username)
        .where(
            ReaderFeedTokenRecord.token_hash == token_hash,
            UserRecord.is_active == True,  # noqa: E712
        )
    ).first()
    if row is None:
        return None
    owner, stored_hash, preview, account_created_at = row
    return TokenIdentity(
        username=owner,
        kind=KIND_FEED,
        token_hash=stored_hash,
        preview=preview,
        account_created_at=account_created_at or "",
    )


def resolve_feed_token_owner(session: Session, token: str) -> Optional[str]:
    """个人聚合令牌 → 归属用户名；令牌缺失/无效返回 None。"""
    identity = resolve_feed_token_identity(session, token)
    return identity.username if identity else None


def resolve_token_identity(token: str) -> Optional[TokenIdentity]:
    """任一读取类令牌 → 它是谁的、是哪一枚(MCP 工具鉴权通过的那一刻调,供交付计量)。

    与 ``resolve_subscription_sources_by_token`` 同一套先后:先按单订阅令牌(启用中的订阅)找,
    再按个人聚合令牌找;都对不上返回 None。
    """
    if not token:
        return None
    token_hash = hash_subscription_token(token)
    with Session(deps.get_db_sink().engine) as session:
        record = session.exec(
            select(ReaderSubscriptionRecord)
            .outerjoin(UserRecord, UserRecord.username == ReaderSubscriptionRecord.owner_username)
            .where(
                ReaderSubscriptionRecord.token_hash == token_hash,
                ReaderSubscriptionRecord.is_active == True,  # noqa: E712
                _subscription_owner_is_live_clause(),
            )
        ).first()
        if record:
            return subscription_token_identity(session, record)
        return resolve_feed_token_identity(session, token)


def resolve_explicit_subscribed_sources_by_token(token: str) -> Optional[List[str]]:
    """令牌 → 实际已订阅的 source_id 列表（供 MCP ``list_sources`` 标注 ``subscribed`` 用）。

    与 ``resolve_subscription_sources_by_token`` 的唯一区别：管理员 ``dfeed_`` 令牌虽然在内容检索时
    享有全库可见域，但在目录里仍按真实订阅行返回（无订阅即为 ``[]``），避免未订阅的临时源被误标为已订阅。
    """
    if not token:
        return None
    token_hash = hash_subscription_token(token)
    with Session(deps.get_db_sink().engine) as session:
        record = session.exec(
            select(ReaderSubscriptionRecord)
            .outerjoin(UserRecord, UserRecord.username == ReaderSubscriptionRecord.owner_username)
            .where(
                ReaderSubscriptionRecord.token_hash == token_hash,
                ReaderSubscriptionRecord.is_active == True,  # noqa: E712
                _subscription_owner_is_live_clause(),
            )
        ).first()
        if record:
            return effective_dsub_source_ids(session, record)
        owner = resolve_feed_token_owner(session, token)
        if owner is not None:
            return resolve_subscribed_source_ids(session, owner)
    return None


def resolve_subscription_sources_by_token(token: str) -> Optional[List[str]]:
    """令牌 → 检索可见的 source_id 列表（供 MCP 个性化作用域使用）。

    支持两类令牌：单订阅令牌（``dsub_``）限定到该订阅；个人聚合令牌（``dfeed_``）
    限定到该用户全部订阅的并集。令牌无效返回 None。
    """
    if not token:
        return None
    token_hash = hash_subscription_token(token)
    with Session(deps.get_db_sink().engine) as session:
        record = session.exec(
            select(ReaderSubscriptionRecord)
            .outerjoin(UserRecord, UserRecord.username == ReaderSubscriptionRecord.owner_username)
            .where(
                ReaderSubscriptionRecord.token_hash == token_hash,
                ReaderSubscriptionRecord.is_active == True,  # noqa: E712
                _subscription_owner_is_live_clause(),
            )
        ).first()
        if record:
            # 减去管理面隐藏源，且无归属旧 dsub_ 严格收窄为允许外发的公开源；减空即空作用域（不会放大）。
            return effective_dsub_source_ids(session, record)
        owner = resolve_feed_token_owner(session, token)
        if owner is not None:
            user = session.get(UserRecord, owner)
            if user is not None and user.role == "admin":
                # 管理员令牌=全库可见域,显式枚举(与 scope=all 同口径,隐藏源排除)。
                # 曾返回 [] 表「未限定」,与 MCP 侧「空列表=零订阅应返回空」契约相撞,
                # 管理员令牌的 MCP 检索恒空(v3.36.1,内网 bot 接入实锤);歧义哨兵消灭,
                # 空列表自此只有一种含义。
                return resolve_all_visible_source_ids(session)
            return resolve_subscribed_source_ids(session, owner)
    return None


def feed_articles_for_owner(
        session: Session,
        username: str,
        *,
        content_type: Optional[str] = None,
        content_types: Optional[str] = None,
        source_ids: Optional[str] = None,
        search: Optional[str] = None,
        has_content: Optional[bool] = True,
        publish_date_start: Optional[str] = None,
        publish_date_end: Optional[str] = None,
        skip: int = 0,
        limit: int = 100,
) -> list[ArticleRecord]:
    """聚合拉取：当前用户全部已订阅来源的文章，按发布时间倒序。

    仅按发布时间过滤（不暴露归档时间这一内部细节）。若调用方传入 source_ids，
    取其与已订阅集合的交集，避免越权拉取未订阅来源。

    管理员例外：admin 不设订阅（订阅是读者面的概念），但其公开聚合令牌只覆盖
    ``resolve_all_visible_source_ids`` 的公共归档域；用户自定源仍只能由订阅者访问。
    """
    requested = [s.strip() for s in (source_ids or "").split(",") if s.strip()]
    user = session.get(UserRecord, username)
    if user is not None and user.role == "admin":
        visible = resolve_all_visible_source_ids(session)
        allowed = [s for s in requested if s in set(visible)] if requested else visible
        if not allowed:
            return []
        scoped_csv = ",".join(allowed)
    else:
        subscribed = resolve_subscribed_source_ids(session, username)
        if not subscribed:
            return []
        allowed = [s for s in requested if s in set(subscribed)] if requested else subscribed
        if not allowed:
            return []
        scoped_csv = ",".join(allowed)
    query = apply_article_query_filters(
        select(ArticleRecord),
        content_type=content_type,
        content_types=content_types,
        source_ids=scoped_csv,
        has_content=has_content,
        search=search,
        publish_date_start=publish_date_start,
        publish_date_end=publish_date_end,
        session=session,
    )
    return session.exec(
        query.order_by(ArticleRecord.publish_date.desc()).offset(skip).limit(limit)
    ).all()
