"""Personal-digest API and all-in-one runtime orchestration."""

from __future__ import annotations

import datetime as dt
import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import func, or_
from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from api import deps
from models.analysis_contracts import DigestGenerationReason, PersonalDigestStatus
from models.db import (
    AppSettingRecord,
    ArticleAnalysisRecord,
    ArticleRecord,
    PersonalDigestEditionRecord,
    PersonalDigestItemRecord,
    SourceConfigRecord,
    SourceStateRecord,
    UserRecord,
)
from services import accounts as accounts_service
from services import personal_digest as digest_service
from services import personal_digest_refresh as digest_refresh
from services import personal_digest_titles as digest_titles
from services import reader_interests as reader_interest_service
from services import custom_interests as custom_interest_service
from services import source_catalog
from services.article_analysis import source_allows_analysis
from services.article_time import in_time_window
from services.source_naming import friendly_source_name


def _private_response(response: Response):
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['Vary'] = 'Cookie'


router = APIRouter(
    prefix="/api/reader/briefs",
    tags=["personal-briefs"],
    dependencies=[Depends(deps.require_reader), Depends(_private_response)],
)

_logger = logging.getLogger("dorami.personal_digest")

PERSONAL_DIGEST_ENABLED_KEY = "personal_digest_enabled"
ARTICLE_ANALYSIS_ENABLED_KEY = "article_analysis_enabled"
TERMINAL_SOURCE_STATES = frozenset({"healthy", "failing", "unknown"})
PUBLIC_DAILY_BRIEF_SOURCE_ID = "dorami_daily_brief"


def _enabled(session: Session, key: str) -> bool:
    row = session.get(AppSettingRecord, key)
    return bool(row and str(row.value or "").strip().casefold() in {"1", "true", "yes", "on"})


def personal_digest_enabled(session: Session) -> bool:
    return _enabled(session, PERSONAL_DIGEST_ENABLED_KEY)


def _require_enabled(session: Session) -> None:
    if not personal_digest_enabled(session):
        raise HTTPException(status_code=404, detail="个人早报功能尚未启用")


def _username(auth: dict[str, Any]) -> str:
    username = str(auth.get("sub") or auth.get("username") or "").strip()
    if not username:
        raise HTTPException(status_code=401, detail="未登录或登录已过期")
    # 游客(issue #213):全体访客共享游客保留账号名下的一版早报(版面外键到 users)。
    return accounts_service.account_username_for(username)


def _parse_json(raw: str, fallback: Any) -> Any:
    try:
        value = json.loads(raw or "")
    except (TypeError, json.JSONDecodeError):
        return fallback
    return value


def _parse_time(raw: str | None) -> dt.datetime | None:
    if not raw:
        return None
    try:
        value = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=digest_service.SHANGHAI)
    return value.astimezone(digest_service.SHANGHAI)


def _serialize_item(item: PersonalDigestItemRecord) -> dict[str, Any]:
    payload = {
        "id": item.id,
        "article_id": item.article_id,
        "position": item.position,
        "section": item.section,
        "selection_lane": item.selection_lane,
        "quality_score": item.quality_score_snapshot,
        "matched_interest_codes": _parse_json(item.matched_interest_codes_json, []),
        "coverage_adjustments": _parse_json(item.coverage_adjustments_json, []),
        "selection_reason": item.selection_reason,
        "snapshot": _parse_json(item.snapshot_json, {}),
    }
    if item.selection_lane == "breaking":
        # v3.50 重大事件通道:准入依据(official|corroborated)、同事件来源数、是否在订阅内。
        features = _parse_json(item.ranking_features_json, {})
        payload["breaking"] = features.get("breaking") if isinstance(features, dict) else None
    return payload


def serialize_edition(
    session: Session,
    edition: PersonalDigestEditionRecord,
    *,
    include_items: bool = True,
    include_freshness: bool = False,
) -> dict[str, Any]:
    """Project one edition.

    ``include_freshness`` adds ``interest_stale``/``scope_stale``(今日版面是否落后于当前
    偏好)与 ``refresh_pending``(issue #343:系统接下来还会不会给今天换版——``soon`` /
    ``content`` / ``None``,页面据此决定要不要再来取);只对今日端点开启——历史版本天然
    落后,列表端点也不必为每行多查。
    """
    items = []
    custom_summary = []
    if include_items:
        rows = session.exec(
            select(PersonalDigestItemRecord)
            .where(PersonalDigestItemRecord.edition_id == edition.id)
            .order_by(PersonalDigestItemRecord.position)
        ).all()
        article_rows = {article.id: article for article in session.exec(select(ArticleRecord).where(
            ArticleRecord.id.in_([row.article_id for row in rows]))).all()}
        articles = {aid: article.source_id for aid, article in article_rows.items()}
        allowed = custom_interest_service.readable_source_ids(
            session, edition.owner_username, list(articles.values()))
        items = []
        frozen = _parse_json(edition.interest_snapshot_json, [])
        readable_articles = [a for a in article_rows.values() if a.source_id in allowed]
        assets = custom_interest_service.evidence_assets(session, readable_articles)
        evidence_cache = {(a.id, version): custom_interest_service.evidence_snapshot(
            session, a, assets=assets, binding_version=version)
            for a in readable_articles for version in (1, 2)}
        projection_context = reader_interest_service.frozen_context(session, edition.owner_username)
        parsed_rows = []
        snap_event_ids: set[int] = set()
        orphan_origin_ids: set[int] = set()
        for row in rows:
            source_id = articles.get(row.article_id)
            if source_id is None or source_id not in allowed:
                continue
            item = reader_interest_service.strip_private_evidence(_serialize_item(row))
            snapshot = item.get("snapshot") or {}
            if snapshot.get("source_id") and snapshot["source_id"] != source_id:
                continue
            raw_eid = snapshot.get("event_id")
            if isinstance(raw_eid, int) and not isinstance(raw_eid, bool) and raw_eid > 0:
                snap_event_ids.add(raw_eid)
            elif isinstance(snapshot.get("origin_event"), dict):
                raw_oid = snapshot["origin_event"].get("event_id")
                if isinstance(raw_oid, int) and not isinstance(raw_oid, bool) and raw_oid > 0:
                    orphan_origin_ids.add(raw_oid)
            parsed_rows.append((row, item, snapshot))

        if snap_event_ids or orphan_origin_ids:
            from services import event_board as event_board_service

            live_origins = event_board_service.visible_origin_events(session, snap_event_ids) if snap_event_ids else {}
            live_summaries = (
                event_board_service.visible_event_summaries(session, orphan_origin_ids)
                if orphan_origin_ids
                else {}
            )
        else:
            live_origins = {}
            live_summaries = {}

        for row, item, snapshot in parsed_rows:
            related = snapshot.get("related_sources", [])
            if related:
                related_allowed = custom_interest_service.readable_source_ids(session, edition.owner_username,
                    [link.get("source_id") for link in related if isinstance(link, dict)])
                snapshot["related_sources"] = [link for link in related if isinstance(link, dict)
                    and link.get("source_id") in related_allowed]
            # issue #366 R1-1:出刊后根事件来源可能被隐藏,输出层按当前可见成员实时重算 origin_event(不改写库快照)
            raw_eid = snapshot.get("event_id")
            if isinstance(raw_eid, int) and not isinstance(raw_eid, bool) and raw_eid > 0:
                snapshot["origin_event"] = live_origins.get(raw_eid)
            elif "origin_event" in snapshot and snapshot["origin_event"] is not None:
                raw_oid = (
                    snapshot["origin_event"].get("event_id")
                    if isinstance(snapshot["origin_event"], dict)
                    else None
                )
                snapshot["origin_event"] = (
                    live_summaries.get(raw_oid)
                    if isinstance(raw_oid, int) and not isinstance(raw_oid, bool) and raw_oid > 0
                    else None
                )
            features = _parse_json(row.ranking_features_json, {})
            item["matched_interest_refs"] = features.get("custom_interest_refs", [])
            article = article_rows[row.article_id]
            item['interest_matches'] = reader_interest_service.frozen_matches(session, edition.owner_username,
                item, features, frozen, article, cache=evidence_cache, context=projection_context)
            item['interest_evidence'] = {m['ref']['id']: m['evidence'] for m in item['interest_matches']
                                         if m['ref']['kind'] == 'custom'}
            items.append(item)
        if edition.owner_username != accounts_service.GUEST_USERNAME:
            custom_summary = reader_interest_service.frozen_custom_summary(frozen, items, projection_context)
    return {
        "id": edition.id,
        "report_date": edition.report_date,
        "revision": edition.revision,
        "status": edition.status,
        "first_open_at": edition.first_open_at,
        "check_after": edition.check_after,
        "cutoff_at": edition.cutoff_at,
        "deadline_at": edition.deadline_at,
        "generated_at": edition.generated_at,
        "expected_source_ids": _parse_json(edition.expected_source_ids_json, []),
        "due_source_ids": _parse_json(edition.due_source_ids_json, []),
        "policy_version": edition.policy_version,
        "taxonomy_version": edition.taxonomy_version,
        "interest_version": edition.interest_version,
        "generation_reason": edition.generation_reason,
        "rebuild_queued": bool(edition.desired_requested_at),
        "sync_stale": bool(edition.sync_stale),
        "analysis_incomplete": bool(edition.analysis_incomplete),
        "degraded_reason": edition.degraded_reason,
        # v3.53(issue #33 §3):编排说明行的事实来源;历史版本无值为 null,前端省略对应半句
        "selection_stats": _parse_json(edition.selection_stats_json, None) if edition.selection_stats_json else None,
        "error": edition.error,
        "readiness": (
            readiness_progress(session, edition)
            if edition.status in {
                PersonalDigestStatus.PENDING.value,
                PersonalDigestStatus.GENERATING.value,
            }
            else None
        ),
        "items": items,
        **({"custom_interest_summary": custom_summary} if custom_summary else {}),
        **(_freshness_fields(session, edition) if include_freshness else {}),
    }


def _freshness_fields(session: Session, edition: PersonalDigestEditionRecord) -> dict[str, Any]:
    freshness = digest_service.edition_freshness(session, edition)
    return {
        **freshness,
        "refresh_pending": digest_refresh.refresh_pending(
            session,
            edition,
            stale=bool(freshness["interest_stale"] or freshness["scope_stale"]),
        ),
    }


def _today_payload(session: Session, edition: PersonalDigestEditionRecord) -> dict[str, Any]:
    """今日端点的响应。订阅与兴趣都空时落成的空版(issue #343)对读者仍是「空订阅」的引导,
    不是一版零条目的早报;顶层带 ``refresh_pending``,读者重新订阅后页面知道稍后会有新版。"""

    if digest_refresh.is_empty_preferences_edition(session, edition):
        return {
            "status": "empty_subscriptions",
            "edition": None,
            "refresh_pending": _freshness_fields(session, edition)["refresh_pending"],
        }
    return {
        "status": edition.status,
        "edition": serialize_edition(session, edition, include_freshness=True),
    }


def _latest_edition(session: Session, username: str, report_date: str) -> PersonalDigestEditionRecord | None:
    return session.exec(
        select(PersonalDigestEditionRecord)
        .where(
            PersonalDigestEditionRecord.owner_username == username,
            PersonalDigestEditionRecord.report_date == report_date,
            PersonalDigestEditionRecord.status != PersonalDigestStatus.SUPERSEDED.value,
        )
        .order_by(PersonalDigestEditionRecord.revision.desc())
    ).first()


def _source_readiness(
    session: Session,
    edition: PersonalDigestEditionRecord,
    now: dt.datetime,
) -> dict[str, Any]:
    # 生成流程的产出(日报以外的系统源)不是采集来的,没有源状态可等。范围解析本来就不含它们;
    # 这里兜的是升级前由旧代码冻结的那一版——名单是冻结在版本上的,不会重算(issue #72)。
    due = tuple(
        source_id
        for source_id in (str(value) for value in _parse_json(edition.due_source_ids_json, []) if value)
        if source_id == PUBLIC_DAILY_BRIEF_SOURCE_ID or not source_catalog.is_system_source(source_id)
    )
    if not due:
        return {"total": 0, "completed": 0, "pending": 0, "pending_sources": []}
    configs = {
        row.source_id: row
        for row in session.exec(select(SourceConfigRecord).where(SourceConfigRecord.source_id.in_(due))).all()
    }
    states = {
        row.source_id: row
        for row in session.exec(select(SourceStateRecord).where(SourceStateRecord.source_id.in_(due))).all()
    }
    day_start = dt.datetime.combine(
        dt.date.fromisoformat(edition.report_date), dt.time.min, digest_service.SHANGHAI
    )
    pending_sources: list[dict[str, str]] = []
    for source_id in due:
        ready = False
        # The public daily brief is synthesized into the article ledger rather
        # than collected by a fetcher, so it intentionally has no source-state
        # row.  Treat today's persisted brief as its readiness signal; without
        # this exception a user subscribed to the public brief always waits
        # until the personal-digest deadline even when that brief already
        # exists and has finished analysis.
        if source_id == PUBLIC_DAILY_BRIEF_SOURCE_ID:
            public_brief = session.exec(
                select(ArticleRecord.id).where(
                    ArticleRecord.source_id == PUBLIC_DAILY_BRIEF_SOURCE_ID,
                    ArticleRecord.publish_date.like(f"{edition.report_date}%"),
                    ArticleRecord.has_content.is_(True),
                )
            ).first()
            if public_brief is None:
                ready = False
            else:
                ready = True
        else:
            config = configs.get(source_id)
            private = source_id.startswith(digest_service.PRIVATE_SOURCE_PREFIX) or bool(
                config and config.owner_username
            )
            if private:
                ready = source_id not in digest_service.calculate_due_source_ids(
                    session, [source_id], as_of=now
                )
            else:
                state = states.get(source_id)
                completed = _parse_time(state.last_completed_at) if state else None
                ready = bool(
                    state is not None
                    and state.status in TERMINAL_SOURCE_STATES
                    and completed is not None
                    and completed >= day_start
                )
        if not ready:
            config = configs.get(source_id)
            pending_sources.append({
                "source_id": source_id,
                "name": (config.name if config and config.name else friendly_source_name(source_id)),
            })
    return {
        "total": len(due),
        "completed": len(due) - len(pending_sources),
        "pending": len(pending_sources),
        "pending_sources": pending_sources,
    }


def _sources_ready(
    session: Session,
    edition: PersonalDigestEditionRecord,
    now: dt.datetime,
) -> bool:
    return _source_readiness(session, edition, now)["pending"] == 0


def _analysis_readiness(
    session: Session,
    edition: PersonalDigestEditionRecord,
    now: dt.datetime,
) -> dict[str, int]:
    if not _enabled(session, ARTICLE_ANALYSIS_ENABLED_KEY):
        return {"total": 0, "completed": 0, "pending": 0}
    source_ids = [
        str(value)
        for value in _parse_json(edition.expected_source_ids_json, [])
        if value and source_allows_analysis(session, str(value))
    ]
    if not source_ids:
        return {"total": 0, "completed": 0, "pending": 0}
    since = now - dt.timedelta(hours=72)
    coarse_start = (since - dt.timedelta(days=1)).date().isoformat()
    coarse_end = (now + dt.timedelta(days=1)).date().isoformat()
    article_rows = list(
        session.exec(
            select(ArticleRecord.id, ArticleRecord.fetched_date).where(
                ArticleRecord.source_id.in_(source_ids),
                ArticleRecord.has_content.is_(True),
                func.substr(ArticleRecord.fetched_date, 1, 10) >= coarse_start,
                func.substr(ArticleRecord.fetched_date, 1, 10) <= coarse_end,
            )
        ).all()
    )
    article_ids = sorted({
        str(article_id) for article_id, fetched_date in article_rows
        if in_time_window(fetched_date, start=since, end=now)
    })
    if not article_ids:
        return {"total": 0, "completed": 0, "pending": 0}
    finished = {
        row.article_id for row in session.exec(
            select(ArticleAnalysisRecord).where(
                ArticleAnalysisRecord.article_id.in_(article_ids),
                or_(
                    ArticleAnalysisRecord.status.in_(["succeeded", "skipped"]),
                    (
                        ArticleAnalysisRecord.status.in_(["failed", "timeout"])
                        & ArticleAnalysisRecord.next_attempt_at.is_(None)
                    ),
                    (
                        ArticleAnalysisRecord.analyzed_at.is_not(None)
                        & ArticleAnalysisRecord.quality_score.is_not(None)
                    ),
                ),
            )
        ).all()
    }
    completed = len(finished.intersection(article_ids))
    return {
        "total": len(article_ids),
        "completed": completed,
        "pending": len(article_ids) - completed,
    }


def readiness_progress(
    session: Session,
    edition: PersonalDigestEditionRecord,
    *,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    current = (now or dt.datetime.now(digest_service.SHANGHAI)).astimezone(
        digest_service.SHANGHAI
    )
    deadline = _parse_time(edition.deadline_at)
    check_after = _parse_time(edition.check_after)
    return {
        "sources": _source_readiness(session, edition, current),
        "analysis": _analysis_readiness(session, edition, current),
        "check_started": check_after is None or current >= check_after,
        "deadline_reached": deadline is not None and current >= deadline,
    }


def _analysis_ready(
    session: Session,
    edition: PersonalDigestEditionRecord,
    now: dt.datetime,
) -> bool:
    return _analysis_readiness(session, edition, now)["pending"] == 0


def process_pending_edition(
    session: Session,
    edition: PersonalDigestEditionRecord,
    *,
    now: dt.datetime | None = None,
) -> PersonalDigestEditionRecord:
    """Generate a pending edition immediately from whatever the archive holds.

    去等待(issue #22, 2026-09-06 拍板):打开 / 重编 / 08:30 自动编排三条路都立即用
    库里现有内容生成,不再等「订阅源今日抓取完成 + 分析队列清空」到期限。来源与
    分析的就绪事实仍按生成时刻计算,落成 ``sync_stale`` / ``analysis_incomplete``
    两个版面标记——想要更全的一版再点重编(多版机制零新增)。``check_after`` /
    ``deadline_at`` 列保留作记录,不再门控生成。
    """
    if edition.status not in {
        PersonalDigestStatus.PENDING.value,
        PersonalDigestStatus.GENERATING.value,
    }:
        return edition
    current = (now or dt.datetime.now(digest_service.SHANGHAI)).astimezone(
        digest_service.SHANGHAI
    )
    if edition.status == PersonalDigestStatus.GENERATING.value:
        lease_expires = _parse_time(edition.generation_lease_expires_at)
        if lease_expires is not None and lease_expires > current:
            return edition
    sources_ready = _sources_ready(session, edition, current)
    analysis_ready = _analysis_ready(session, edition, current)
    edition, generation_token = digest_service.claim_personal_digest_generation(
        session, edition.id, now=current
    )
    if generation_token is None:
        return edition
    try:
        result = digest_service.generate_personal_digest(
            session,
            edition.owner_username,
            report_date=edition.report_date,
            now=current,
            pending_edition_id=edition.id,
            generation_token=generation_token,
            sync_stale=not sources_ready,
            analysis_incomplete=not analysis_ready,
        )
    except Exception as exc:  # noqa: BLE001 - persist lifecycle failure without content
        session.rollback()
        return digest_service.mark_personal_digest_failed(
            session,
            edition.id,
            str(exc),
            generation_token=generation_token,
        )
    assert result.edition is not None
    if result.edition.status in {
        PersonalDigestStatus.READY.value,
        PersonalDigestStatus.DEGRADED.value,
    }:
        # v3.52.1(issue #33 §4):编排完成后补条目中文标题(缓存 → 公共日报 title_cn →
        # 批量翻译);只补展示字段,失败回退原标题,绝不把已 ready 的版本打成 failed。
        try:
            stats = digest_titles.localize_edition_titles(session, result.edition)
            if stats.get("translated") or stats.get("fallback"):
                _logger.info("个人早报标题中文化 edition=%s %s", result.edition.id, stats)
        except Exception:  # noqa: BLE001 - display-only enrichment
            session.rollback()
            _logger.warning("个人早报标题中文化失败 edition=%s", result.edition.id, exc_info=True)
    return result.edition


def note_preference_change(
    engine: Engine,
    username: str,
    reason: DigestGenerationReason | str,
) -> PersonalDigestEditionRecord | None:
    """读者改了兴趣 / 订阅之后调用(issue #343):只记意向,静置合并后换版。

    静置一满就编:记上意向后把到点时刻告诉调度器(``announce_preference_intent``),不等 30 秒巡检的
    下一拍;调度器没起或登记失败时巡检照常接手。
    """

    if not username:
        return None
    with Session(engine) as session:
        if not personal_digest_enabled(session):
            return None
        edition = digest_service.request_preference_rebuild(
            session,
            accounts_service.account_username_for(username),
            reason=reason,
        )
        digest_refresh.announce_preference_intent(edition)
        return edition


def trigger_today_revision(
    engine: Engine,
    username: str,
    reason: DigestGenerationReason | str,
) -> PersonalDigestEditionRecord | None:
    with Session(engine) as session:
        if not personal_digest_enabled(session):
            return None
        reason_value = str(getattr(reason, "value", reason))
        start = (
            digest_service.start_personal_digest_edition
            if reason_value in digest_service.REBUILD_REASON_VALUES
            else digest_service.ensure_first_personal_digest_edition
        )
        result = start(session, username, generation_reason=reason)
        return result.edition


def trigger_all_today_revisions(engine: Engine, reason: DigestGenerationReason | str) -> int:
    with Session(engine) as session:
        if not personal_digest_enabled(session):
            return 0
        usernames = list(
            session.exec(select(UserRecord.username).where(UserRecord.is_active.is_(True))).all()
        )
    return sum(1 for username in usernames if trigger_today_revision(engine, username, reason))


def start_scheduled_editions(engine: Engine) -> int:
    return trigger_all_today_revisions(engine, DigestGenerationReason.SCHEDULED)


def process_pending_editions(engine: Engine, *, recovery: bool = True) -> int:
    from services.briefs_runtime import run_attempt

    # Persisted pending/generating rows must still recover when new traffic is
    # disabled (ACCEPTANCE rollback boundary) and across Shanghai midnight (A06).
    with Session(engine) as session:
        rows = [
            (edition.id, edition.status)
            for edition in session.exec(
                select(PersonalDigestEditionRecord)
                .where(
                    PersonalDigestEditionRecord.status.in_([
                        PersonalDigestStatus.PENDING.value,
                        PersonalDigestStatus.GENERATING.value,
                    ])
                )
                .order_by(PersonalDigestEditionRecord.report_date, PersonalDigestEditionRecord.revision)
            ).all()
            if edition.id is not None
        ]

    completed = 0
    for edition_id, before_status in rows:
        run_attempt(engine, edition_id, recovery=recovery)
        with Session(engine) as session:
            after = session.get(PersonalDigestEditionRecord, edition_id)
            if after is not None and after.status != before_status:
                completed += 1

    with Session(engine) as session:
        if personal_digest_enabled(session):
            # Desired intents live on their generating carrier revision.  Scan them
            # after lifecycle work so a just-completed revision can materialize one
            # coalesced successor in the same scheduler tick.
            intents = list(session.exec(
                select(PersonalDigestEditionRecord).where(
                    PersonalDigestEditionRecord.desired_requested_at.is_not(None),
                    PersonalDigestEditionRecord.status.notin_([
                        PersonalDigestStatus.PENDING.value,
                        PersonalDigestStatus.GENERATING.value,
                    ]),
                )
            ).all())
            today = dt.datetime.now(digest_service.SHANGHAI).date().isoformat()
            for carrier in intents:
                if digest_refresh.is_preference_intent(carrier, today):
                    # 今天终态版本上的兴趣 / 订阅意向:静置合并后一次性换版,不建在途版本
                    # (personal_digest_refresh.apply_preference_intents,issue #343)。
                    continue
                digest_service.materialize_desired_personal_digest_revision(session, carrier)
    return completed


def _ensure(
    session: Session,
    username: str,
    *,
    reason: DigestGenerationReason,
    first_open: bool,
) -> dict[str, Any]:
    _require_enabled(session)
    now = dt.datetime.now(digest_service.SHANGHAI)
    reason_value = str(getattr(reason, "value", reason))
    starter = (
        digest_service.start_personal_digest_edition
        if reason_value in digest_service.REBUILD_REASON_VALUES
        else digest_service.ensure_first_personal_digest_edition
    )
    result = starter(
        session,
        username,
        now=now,
        generation_reason=reason,
        first_open_at=now if first_open else None,
    )
    if result.edition is None:
        return {"status": "empty_subscriptions", "edition": None, "refresh_pending": None}
    edition = process_pending_edition(session, result.edition, now=now)
    return _today_payload(session, edition)


@router.post("/today/ensure")
def ensure_today(
    auth: dict[str, Any] = Depends(deps.require_reader),
    session: Session = Depends(deps.get_session),
):
    # 失败后的重试(含游客版)由巡检统一处理(personal_digest_refresh.retry_failed_editions)。
    return _ensure(
        session,
        _username(auth),
        reason=DigestGenerationReason.FIRST_OPEN,
        first_open=True,
    )


@router.post("/today/rebuild")
def rebuild_today(
    auth: dict[str, Any] = Depends(deps.require_reader),
    session: Session = Depends(deps.get_session),
):
    return _ensure(
        session,
        _username(auth),
        reason=DigestGenerationReason.MANUAL_REBUILD,
        first_open=True,
    )


@router.get("/today")
def get_today(
    auth: dict[str, Any] = Depends(deps.require_reader),
    session: Session = Depends(deps.get_session),
):
    _require_enabled(session)
    today = dt.datetime.now(digest_service.SHANGHAI).date().isoformat()
    edition = _latest_edition(session, _username(auth), today)
    if edition is None:
        return {"status": "not_started", "edition": None}
    return _today_payload(session, edition)


@router.get("/{report_date}")
def get_by_date(
    report_date: str,
    revision: int | None = Query(default=None, ge=1),
    auth: dict[str, Any] = Depends(deps.require_reader),
    session: Session = Depends(deps.get_session),
):
    _require_enabled(session)
    try:
        dt.date.fromisoformat(report_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="日期必须为 YYYY-MM-DD") from exc
    if revision is None:
        edition = _latest_edition(session, _username(auth), report_date)
    else:
        edition = session.exec(
            select(PersonalDigestEditionRecord).where(
                PersonalDigestEditionRecord.owner_username == _username(auth),
                PersonalDigestEditionRecord.report_date == report_date,
                PersonalDigestEditionRecord.revision == revision,
            )
        ).first()
    if edition is None:
        raise HTTPException(status_code=404, detail="个人早报不存在")
    return serialize_edition(session, edition)


@router.get("")
def list_editions(
    limit: int = Query(default=30, ge=1, le=100),
    auth: dict[str, Any] = Depends(deps.require_reader),
    session: Session = Depends(deps.get_session),
):
    _require_enabled(session)
    rows = session.exec(
        select(PersonalDigestEditionRecord)
        .where(
            PersonalDigestEditionRecord.owner_username == _username(auth),
            PersonalDigestEditionRecord.status != PersonalDigestStatus.SUPERSEDED.value,
        )
        .order_by(
            PersonalDigestEditionRecord.report_date.desc(),
            PersonalDigestEditionRecord.revision.desc(),
        )
        .limit(limit)
    ).all()
    return {"items": [serialize_edition(session, row, include_items=False) for row in rows]}
