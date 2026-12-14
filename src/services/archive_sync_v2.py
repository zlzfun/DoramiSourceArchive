"""Archive Sync v2: scoped, revisioned replication between Dorami deployments.

The v1 article JSONL contract remains available unchanged.  V2 deliberately
replicates *records*, not SQLite files: reader-owned users, subscriptions,
interests, briefs and manual/rule tag overlays can therefore never be replaced
by the external deployment.

Each page is a checksum-protected transaction.  A manifest pins a producer
``authority_id`` and a snapshot watermark; consumers advance the per-stream
checkpoint only after every line in the page has validated and committed.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import stat
import uuid
from collections import OrderedDict
from contextlib import nullcontext
from pathlib import Path
from threading import Lock
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urlsplit

from sqlalchemy import and_, delete, func, or_, update
from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from config import (
    DEFAULT_PODCAST_TEXT_ARTIFACT_MAX_BYTES,
    DEFAULT_PODCAST_TEXT_ARTIFACT_MAX_CHARS,
    DEFAULT_PODCAST_TEXT_SYNC_PAGE_MAX_BYTES,
    DEFAULT_PODCAST_TEXT_SYNC_PAGE_MAX_ROWS,
)
from models.db import (
    AppSettingRecord,
    ArchiveSyncClockRecord,
    ArchiveSyncEntityStateRecord,
    ArticleAnalysisAttemptRecord,
    ArticleAnalysisRecord,
    ArticleRecord,
    ArticleTagAssignmentRecord,
    CmsTagAliasRecord,
    CmsTagCandidateEvidenceRecord,
    CmsTagCandidateRecord,
    CmsTagRecord,
    CollectionJobRecord,
    EventMemberBacklogRecord,
    EventMemberRecord,
    EventRecord,
    EventRedirectRecord,
    IngestBindingRecord,
    IngestTokenRecord,
    MediaAssetRecord,
    PODCAST_TEXT_ARTIFACT_KINDS,
    PodcastArtifactRecord,
    PodcastTextArtifactRecord,
    PodcastTextPublicationRecord,
    RemoteCandidateEvidenceRecord,
    SourceConfigRecord,
    SourceStateRecord,
    TaxonomyVersionRecord,
)
from services.article_analysis import compute_content_hash
from services.media_store import (
    SNIFF_HEAD_BYTES,
    extract_image_urls,
    mark_cached_failed,
    validate_synced_image,
)
from services.podcast_artifacts import withdraw_digest_audio_for_script_change
from services.podcast_text_limits import (
    PodcastTextLimitExceeded,
    validate_text_artifact,
)
from services.taxonomy import (
    TAXONOMY_AUTHORITY_ID_KEY,
    TAXONOMY_SYNC_REVISION_KEY,
    current_taxonomy_sync_revision,
    normalize_label,
    reconcile_synced_taxonomy_candidates,
)


SCHEMA_VERSION = "archive-sync-v3"
TRANSACTION_REVISION_CAPABILITY = "transaction-revision-tombstone-v1"
AUTHORITATIVE_PRESENCE_CAPABILITY = "authoritative-presence-v1"
PODCAST_TEXT_PUBLICATIONS_CAPABILITY = "podcast-text-publications-v1"
PODCAST_AUDIO_PUBLICATIONS_CAPABILITY = "podcast-audio-publications-v1"
# 事件层(issue #121):按能力协商的可选流,旧版接收端缺它就跳过 events 流。
EVENTS_CAPABILITY = "events_v1"
# 源目录(issue #262 R1c):接收端在拉取请求里声明 ``receiver_capabilities=source-catalog-v1``,
# 生产者对 sources / source_states 两流按请求投影——声明了的拿到完整源目录(镜像行、存量回填行、
# 临时源、退役 = 带 retired_at 的 upsert),没声明的(旧接收端)拿到与重构前相同的导出。
SOURCE_CATALOG_CAPABILITY = "source-catalog-v1"
SOURCE_PROJECTION_LEGACY = "legacy"
SOURCE_PROJECTION_CATALOG = "catalog-v1"
SOURCE_PROJECTED_STREAMS = frozenset({"sources", "source_states"})
REQUIRED_CAPABILITIES = (
    TRANSACTION_REVISION_CAPABILITY,
    AUTHORITATIVE_PRESENCE_CAPABILITY,
)
ADVERTISED_CAPABILITIES = (
    *REQUIRED_CAPABILITIES,
    PODCAST_TEXT_PUBLICATIONS_CAPABILITY,
    PODCAST_AUDIO_PUBLICATIONS_CAPABILITY,
    EVENTS_CAPABILITY,
    SOURCE_CATALOG_CAPABILITY,
)
# Compatibility alias for integrations that display the producer's advertised
# feature set. Capability validation must use REQUIRED_CAPABILITIES instead.
CAPABILITIES = ADVERTISED_CAPABILITIES
# 分析流载荷的字段代次(接收端本地记账,不进线路协议):1 = issue #178 第二波之前;2 = 加入内容价值四项
# (content_kind / content_value / content_value_reason / content_value_version)。旧版接收端会丢掉它不认识的
# 字段、同步进度照样前移,升级后那些行不会重发;所以接收端记下自己按哪一代拉过分析流,落后时把分析流
# checkpoint 清掉、整流重拉一次(逐行覆盖、presence 确认后才删,见 remote_sync.prepare_transaction_revision_consumer)。
# 3 = issue #41 摘要指纹契约；升级接收端时重放可能被旧版正文比较清掉的评分。
# 以后再给分析流加字段或改变兼容投影时把它 +1。
ANALYSIS_PAYLOAD_GENERATION = 3
DEFAULT_ARTICLE_SYNC_PAGE_MAX_BYTES = 8 * 1024 * 1024
AUTHORITY_ID_KEY = "archive_sync:v2:authority_id"
CANDIDATE_STAGING_KEY_PREFIX = "archive_sync:v2:candidate_staging:"
TAXONOMY_SNAPSHOT_DIGEST_KEY = "archive_sync:v2:taxonomy_snapshot_digest"
STREAMS = (
    "sources",
    "taxonomy",
    "articles",
    "analyses",
    "events",
    "media",
    "source_states",
    "podcast_texts",
    "podcast_audio",
)
_USER_SOURCE_PREFIX = "user_rss_"
_SAFE_MEDIA_EXT = re.compile(r"^\.[a-z0-9]{1,10}$", re.IGNORECASE)
# ── 事件流线格式(issue #121):实体 = 一个事件 + 其公共成员 + 两侧合并重定向;identity = events.id ──
_EVENT_STATUSES = frozenset({"open", "closed", "merged"})
_EVENT_MEMBER_ASSIGNED_BY = frozenset({"llm", "url", "title", "singleton", "manual", "sync"})
_EVENT_WIRE_FIELDS = (
    "id",
    "status",
    "title",
    "title_source",
    "representative_article_id",
    "member_count",
    "publisher_count",
    "first_seen_at",
    "last_member_at",
    "story_id",
    "follows_event_id",
    "assignment_version",
    "created_at",
    "updated_at",
)
_EVENT_MEMBER_WIRE_FIELDS = (
    "article_id",
    "publisher_key",
    "report_at",
    "first_seen_at",
    "assigned_by",
    "confidence",
    "prompt_version",
    "is_representative",
    "created_at",
)
_EVENT_REDIRECT_WIRE_FIELDS = ("old_event_id", "reason", "created_at")


logger = logging.getLogger(__name__)


class SyncV2Error(ValueError):
    """The page cannot be safely applied; its checkpoint must not advance."""


class SyncV2MediaRejected(SyncV2Error):
    """One media binary matched its declared checksum but is not a valid image.

    The bytes are exactly what the authority holds, so retrying can never
    succeed for this revision. The receiver records the row as ``failed`` and
    moves on instead of blocking the media stream and every later stream
    (issue #264). A later authority revision re-sends the row.
    """


def _canonical(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def checksum(payload: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _now_iso() -> str:
    import datetime

    return datetime.datetime.now(datetime.timezone.utc).isoformat(
        timespec="microseconds"
    )


def producer_authority_id(engine: Engine) -> str:
    """Return a stable producer identity, independent from runtime role/name."""

    configured = os.getenv("DORAMI_ARCHIVE_AUTHORITY_ID", "").strip()
    if configured:
        return configured
    with Session(engine) as session:
        row = session.get(AppSettingRecord, AUTHORITY_ID_KEY)
        if row and row.value:
            return row.value
        value = f"dorami-{uuid.uuid4()}"
        session.add(AppSettingRecord(key=AUTHORITY_ID_KEY, value=value))
        session.commit()
        return value


def _encode_cursor(revision: str, identity: str) -> str:
    raw = _canonical([revision, identity]).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(value: str) -> tuple[str, str]:
    if not value:
        return "", ""
    try:
        padded = value + "=" * (-len(value) % 4)
        revision, identity = json.loads(
            base64.urlsafe_b64decode(padded).decode("utf-8")
        )
        return str(revision), str(identity)
    except Exception as exc:  # noqa: BLE001 - public contract validation boundary
        raise SyncV2Error("invalid v2 cursor") from exc


def _line(
    stream: str,
    payload: dict[str, Any],
    *,
    revision: str,
    identity: str,
    operation: str = "upsert",
) -> dict[str, Any]:
    return {
        "kind": stream.rstrip("s"),
        "schema_version": SCHEMA_VERSION,
        "revision": revision,
        "identity": identity,
        "operation": operation,
        "checksum": checksum(payload),
        "payload": payload,
    }


def _manifest(
    stream: str,
    authority_id: str,
    snapshot: str,
    after: str,
    rows: list[dict[str, Any]],
    *,
    complete: bool,
    since: str = "",
    source_projection: str = "",
    extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    next_cursor = after
    if rows:
        next_cursor = _encode_cursor(rows[-1]["revision"], rows[-1]["identity"])
    manifest = {
        "kind": "manifest",
        "schema_version": SCHEMA_VERSION,
        "stream": stream,
        "authority_id": authority_id,
        "snapshot": snapshot,
        "since": since,
        "after": after,
        "next_cursor": next_cursor,
        "complete": complete,
        "count": len(rows),
        "generated_at": _now_iso(),
        "capabilities": list(ADVERTISED_CAPABILITIES),
    }
    if stream in SOURCE_PROJECTED_STREAMS and source_projection:
        # 回显本页实际使用的投影:接收端据此记账,旧生产者不回显 = legacy。
        manifest["source_projection"] = source_projection
    if extra:
        # 附加、可缺省的观测字段(issue #261 计数):老接收端忽略未知 manifest 键。
        manifest.update(extra)
    return manifest


# 首页计数(issue #261):媒体计数要全量扫公共正文引用,只在 media 自己的首页给。
PENDING_BY_STREAM_STREAMS = tuple(s for s in STREAMS if s not in {"taxonomy", "media"})


def pending_state_counts(
    session: Session,
    streams: Iterable[str],
    *,
    since_revision: int,
    snapshot_revision: int,
) -> dict[str, int]:
    """``(since, snapshot]`` 内本机持有的各流将导出的实体数(按导出修订 ``local_revision``)。

    非媒体流每个实体状态恰好导出一行(upsert 取不到载荷时退成 tombstone),所以这就是
    接收端该流的处理量分母;走 ``(stream, local_revision, identity)`` 索引。本机产生的行与
    同步写入的行都在内(issue #263:拉来的也导出)。
    """

    names = list(dict.fromkeys(streams))
    counts = {name: 0 for name in names}
    if not names:
        return counts
    query = select(
        ArchiveSyncEntityStateRecord.stream, func.count()
    ).where(
        ArchiveSyncEntityStateRecord.stream.in_(names),
        ArchiveSyncEntityStateRecord.local_revision <= snapshot_revision,
    )
    if since_revision >= 0:
        query = query.where(ArchiveSyncEntityStateRecord.local_revision > since_revision)
    for name, count in session.exec(
        query.group_by(ArchiveSyncEntityStateRecord.stream)
    ).all():
        counts[str(name)] = int(count)
    return counts


def encode_page(manifest: dict[str, Any], rows: Iterable[dict[str, Any]]) -> str:
    return "\n".join(_canonical(item) for item in (manifest, *rows)) + "\n"


def _public_source(source_id: str) -> bool:
    return not (source_id or "").startswith(_USER_SOURCE_PREFIX)


_LEGACY_INCUBATING = "incubating"

_SOURCE_FIELDS = (
    "source_id",
    "name",
    "source_type",
    "url",
    "admission_status",
    "description",
    "source_owner",
    "source_brand",
    "source_scope",
    "source_channel",
    "base_url",
    "provenance_tier",
    "signal_strength",
    "noise_risk",
    "fetch_reliability",
    "ai_analysis_enabled",
    "is_active",
    "fetch_interval_minutes",
    "created_at",
    "updated_at",
)


# source-catalog-v1 投影额外携带的源目录字段(issue #262 R1c)。旧接收端只遍历自己的
# _SOURCE_FIELDS,不会收到也不会误用它们。
_CATALOG_SOURCE_FIELDS = (
    "origin",
    "shape",
    "platform",
    "icon",
    "avatar_url",
    "homepage_url",
    "default_kind",
    "language",
    "daily",
    "retired_at",
)
# 旧接收端的准入取值只有 admitted / incubating,且未知值会被当成 admitted
# (registry.admission_status_of)——legacy 投影把新值折回旧端安全的取值。
_LEGACY_ADMISSION = {"provisional": "incubating"}


def _source_payload(row: SourceConfigRecord) -> dict[str, Any]:
    # No fetcher/cron/params: the receiving all-role node must not start collecting
    # platform sources, and params may contain producer-only credentials.
    payload = {field: getattr(row, field) for field in _SOURCE_FIELDS}
    payload["admission_status"] = _LEGACY_ADMISSION.get(
        str(row.admission_status or ""), row.admission_status
    )
    # 线路兼容键(issue #178):旧版接收端只认 category,据此保留观察期,升级时迁移再映射成
    # admission_status。值由准入状态派生,不读退役列;不再支持旧版本对端后可删(见 docs/backlog.md)。
    payload["category"] = (
        _LEGACY_INCUBATING if payload["admission_status"] == _LEGACY_INCUBATING else ""
    )
    return payload


def _catalog_source_payload(row: SourceConfigRecord) -> dict[str, Any]:
    payload = {field: getattr(row, field) for field in _SOURCE_FIELDS}
    payload["category"] = _LEGACY_INCUBATING if row.admission_status == _LEGACY_INCUBATING else ""
    for field in _CATALOG_SOURCE_FIELDS:
        payload[field] = getattr(row, field)
    return payload


def source_projection_for(receiver_capabilities: Iterable[str] | str | None) -> str:
    """接收端声明 → 本次请求的有效投影(只有 legacy / catalog-v1 两种)。"""
    if isinstance(receiver_capabilities, str):
        values = {part.strip() for part in receiver_capabilities.split(",")}
    else:
        values = {str(part).strip() for part in (receiver_capabilities or ())}
    return (
        SOURCE_PROJECTION_CATALOG
        if SOURCE_CATALOG_CAPABILITY in values
        else SOURCE_PROJECTION_LEGACY
    )


def _article_payload(row: ArticleRecord, authority_id: str) -> dict[str, Any]:
    from api.routers.archive_sync import archive_article_payload

    payload = archive_article_payload(row)
    payload["analysis_authority_id"] = authority_id
    return payload


def _taxonomy_payload(session: Session, row: CmsTagRecord) -> dict[str, Any]:
    aliases = session.exec(
        select(CmsTagAliasRecord)
        .where(CmsTagAliasRecord.tag_id == row.id)
        .order_by(
            CmsTagAliasRecord.kind,
            CmsTagAliasRecord.locale,
            CmsTagAliasRecord.normalized_alias,
            CmsTagAliasRecord.id,
        )
    ).all()
    parent = session.get(CmsTagRecord, row.parent_id) if row.parent_id else None
    replacement = (
        session.get(CmsTagRecord, row.replacement_id) if row.replacement_id else None
    )
    return {
        "code": row.code,
        "kind": row.kind,
        "name_zh": row.name_zh,
        "name_en": row.name_en,
        "normalized_name": row.normalized_name,
        "description": row.description,
        "prompt_description": row.prompt_description,
        "status": row.status,
        "replacement_code": replacement.code if replacement else None,
        "parent_code": parent.code if parent else None,
        "entity_type": row.entity_type,
        "external_key": row.external_key,
        "user_selectable": row.user_selectable,
        "filterable": row.filterable,
        "recommendable": row.recommendable,
        "activation_mode": row.activation_mode,
        "taxonomy_version": row.taxonomy_version,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "aliases": [
            {
                "kind": alias.kind,
                "locale": alias.locale,
                "alias": alias.alias,
                "normalized_alias": alias.normalized_alias,
                "alias_type": alias.alias_type,
                "created_at": alias.created_at,
                "updated_at": alias.updated_at,
            }
            for alias in aliases
        ],
    }


def _analysis_payload(session: Session, row: ArticleAnalysisRecord) -> dict[str, Any]:
    assignments = session.exec(
        select(ArticleTagAssignmentRecord, CmsTagRecord)
        .join(CmsTagRecord, CmsTagRecord.id == ArticleTagAssignmentRecord.tag_id)
        .where(
            ArticleTagAssignmentRecord.article_id == row.article_id,
            ArticleTagAssignmentRecord.assignment_source == "llm",
        )
    ).all()
    scalar_fields = (
        "article_id",
        "status",
        "tagging_status",
        "quality_score",
        "podcast_initial_score",
        "podcast_final_score",
        "dimension_scores_json",
        "score_reason",
        "content_kind",
        "content_value",
        "content_value_reason",
        "content_value_version",
        "summary",
        "content_genre",
        "content_features_json",
        "entities_json",
        "display_tags_json",
        "content_hash",
        "analysis_basis",
        "analysis_input_hash",
        "transcript_artifact_id",
        "analysis_diagnostics_json",
        "model_name",
        "prompt_version",
        "scoring_version",
        "taxonomy_version",
        "attempt_count",
        "analyzed_at",
        "tagged_at",
        "created_at",
        "updated_at",
    )
    payload = {field: getattr(row, field) for field in scalar_fields}
    payload["primary_tag_code"] = None
    payload["assignments"] = []
    for assignment, tag in assignments:
        item = {
            "code": tag.code,
            "kind": assignment.tag_kind,
            "is_primary": assignment.is_primary,
            "relevance": assignment.relevance,
            "prompt_version": assignment.prompt_version,
            "taxonomy_version": assignment.taxonomy_version,
            "created_at": assignment.created_at,
            "updated_at": assignment.updated_at,
        }
        payload["assignments"].append(item)
        if assignment.is_primary:
            payload["primary_tag_code"] = tag.code
    return payload


# Hints only: never cache an allow/deny result or hold a Session/ORM object.
# Bounded across pages and concurrent receivers; a cold/missing hint is harmless.
_MEDIA_HINT_LIMIT = 8192
_media_hints: OrderedDict[str, str] = OrderedDict()
_media_hint_lock = Lock()


def _remember_media_hints(hints: Iterable[tuple[str, str]]) -> None:
    with _media_hint_lock:
        for key, article_id in hints:
            _media_hints[key] = article_id
            _media_hints.move_to_end(key)
            if len(_media_hints) > _MEDIA_HINT_LIMIT:
                _media_hints.popitem(last=False)


def _media_references(session: Session, snapshot: int) -> dict[str, tuple[int, str]]:
    """Map each public URL to its latest article revision and one referring ID."""

    urls: dict[str, tuple[int, str]] = {}
    articles = session.exec(
        select(ArticleRecord.id, ArticleRecord.content, ArticleRecord.extensions_json,
               ArticleRecord.source_url, ArchiveSyncEntityStateRecord.local_revision)
        .join(
            ArchiveSyncEntityStateRecord,
            and_(
                ArchiveSyncEntityStateRecord.stream == "articles",
                ArchiveSyncEntityStateRecord.identity == ArticleRecord.id,
            ),
        )
        .outerjoin(
            SourceConfigRecord, SourceConfigRecord.source_id == ArticleRecord.source_id
        )
        .where(
            ArchiveSyncEntityStateRecord.operation == "upsert",
            ArchiveSyncEntityStateRecord.local_revision <= snapshot,
            ~ArticleRecord.source_id.startswith(_USER_SOURCE_PREFIX, autoescape=True),
            or_(
                SourceConfigRecord.source_id.is_(None),
                SourceConfigRecord.owner_username == "",
            ),
        )
        .execution_options(yield_per=128)
    )
    for article_id, content, extensions, source_url, revision in articles:
        for url in extract_image_urls(content, extensions, source_url):
            if url not in urls or revision > urls[url][0]:
                urls[url] = (revision, article_id)
    return urls


def is_public_media_reference(session: Session, url: str) -> bool:
    """Check live public references; an ID hint only narrows the existing query."""

    target = str(url or "").strip()
    if not target:
        return False
    try:
        filename = urlsplit(target).path.rsplit("/", 1)[-1]
    except ValueError:
        return False
    candidate_text = filename or target
    # Both paths use the same eligibility and exact URL matching, including
    # relative links. Read scalar columns so an ORM identity map cannot mask edits.
    candidates = (
        select(ArticleRecord.id, ArticleRecord.content, ArticleRecord.extensions_json,
               ArticleRecord.source_url)
        .outerjoin(SourceConfigRecord, SourceConfigRecord.source_id == ArticleRecord.source_id)
        .where(
            ArticleRecord.id > "",
            ~ArticleRecord.source_id.startswith(_USER_SOURCE_PREFIX, autoescape=True),
            or_(SourceConfigRecord.source_id.is_(None), SourceConfigRecord.owner_username == ""),
            or_(ArticleRecord.content.contains(candidate_text, autoescape=True),
                ArticleRecord.extensions_json.contains(candidate_text, autoescape=True)),
        )
    )
    key = hashlib.sha256(target.encode("utf-8")).hexdigest()
    with _media_hint_lock:
        hint = _media_hints.get(key)
    if hint is not None:
        row = session.exec(candidates.where(ArticleRecord.id == hint)).first()
        if row and target in extract_image_urls(row.content, row.extensions_json, row.source_url):
            return True

    # Pre-upgrade pages, eviction, or a moved/withdrawn reference: use the
    # original paginated lookup. Never let a stale hint hide another public ref.
    cursor_id = ""
    while True:
        page = session.exec(
            candidates.where(ArticleRecord.id > cursor_id).order_by(ArticleRecord.id).limit(200)
        ).all()
        for row in page:
            if target in extract_image_urls(row.content, row.extensions_json, row.source_url):
                _remember_media_hints([(key, row.id)])
                return True
        if len(page) < 200:
            return False
        cursor_id = page[-1].id


def _canonical_revision(value: Any, *, field: str, allow_empty: bool = False) -> int:
    raw = str(value or "")
    if allow_empty and not raw:
        return -1
    try:
        revision = int(raw)
    except (TypeError, ValueError) as exc:
        raise SyncV2Error(f"{field} must be a canonical non-negative integer") from exc
    if revision < 0 or str(revision) != raw:
        raise SyncV2Error(f"{field} must be a canonical non-negative integer")
    return revision


def _tombstone_payload(stream: str, identity: str) -> dict[str, Any]:
    if stream == "events":
        return {
            "id": _canonical_event_id(identity, field="event identity"),
            "tombstone": True,
        }
    field = {
        "sources": "source_id",
        "articles": "id",
        "analyses": "article_id",
        "source_states": "source_id",
        "podcast_texts": "identity",
        "podcast_audio": "id",
    }[stream]
    return {field: identity, "tombstone": True}


def _source_state_payload(row: SourceStateRecord) -> dict[str, Any]:
    return {
        "source_id": row.source_id,
        "fetcher_id": row.fetcher_id,
        "content_type": row.content_type,
        "status": row.status,
        "last_started_at": row.last_started_at,
        "last_completed_at": row.last_completed_at,
        "last_success_at": row.last_success_at,
        "last_failure_at": row.last_failure_at,
        "consecutive_failures": row.consecutive_failures,
        "total_runs": row.total_runs,
        "success_runs": row.success_runs,
        "failed_runs": row.failed_runs,
        "latest_fetched_count": row.latest_fetched_count,
        "latest_saved_count": row.latest_saved_count,
        "latest_skipped_count": row.latest_skipped_count,
        "latest_error_type": row.latest_error_type,
        "latest_error_message": row.latest_error_message,
        "updated_at": row.updated_at,
    }


def _podcast_text_payload(
    publication: PodcastTextPublicationRecord,
    artifact: PodcastTextArtifactRecord,
) -> dict[str, Any]:
    """Serialize one current public pointer and its immutable text value."""

    return {
        "identity": publication.identity,
        "episode_id": publication.episode_id,
        "kind": publication.kind,
        "artifact_id": publication.artifact_id,
        "status": "published",
        "published_at": publication.published_at,
        "updated_at": publication.updated_at,
        "artifact": {
            "id": artifact.id,
            "episode_id": artifact.episode_id,
            "kind": artifact.kind,
            "version": artifact.version,
            "content_hash": artifact.content_hash,
            "inline_text": artifact.inline_text,
            "language": artifact.language,
            "source_artifact_id": artifact.source_artifact_id,
            "source_content_hash": artifact.source_content_hash,
            "provenance_json": artifact.provenance_json,
            "created_at": artifact.created_at,
        },
    }


def _podcast_audio_payload(record: PodcastArtifactRecord) -> dict[str, Any]:
    """Serialize one published external digest-audio registry row."""

    return {
        "id": record.id,
        "episode_id": record.episode_id,
        "kind": "digest_audio_zh",
        "content_hash": record.content_hash,
        "mime": record.mime,
        "ext": record.ext,
        "size_bytes": record.size_bytes,
        "duration_seconds": record.duration_seconds,
        "status": "published",
        "provenance": record.provenance,
        "narration_artifact_id": record.narration_artifact_id,
        "narration_content_hash": record.narration_content_hash,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "published_at": record.published_at,
    }


def _validated_podcast_audio_payload(data: dict[str, Any]) -> dict[str, Any]:
    artifact_id = str(data.get("id") or "")
    episode_id = str(data.get("episode_id") or "")
    content_hash = _validate_sha256(data.get("content_hash"), field="content_hash")
    narration_hash = _validate_sha256(
        data.get("narration_content_hash"), field="narration_content_hash"
    )
    narration_id = str(data.get("narration_artifact_id") or "")
    mime = str(data.get("mime") or "").strip().lower()
    expected_ext = {
        "audio/mpeg": ".mp3",
        "audio/wav": ".wav",
        "audio/mp4": ".m4a",
        "audio/ogg": ".ogg",
        "audio/webm": ".webm",
    }.get(mime)
    size_bytes = data.get("size_bytes")
    duration = data.get("duration_seconds")
    if not artifact_id or not episode_id:
        raise SyncV2Error("podcast audio id and episode_id are required")
    if data.get("kind") != "digest_audio_zh" or data.get("status") != "published":
        raise SyncV2Error("podcast audio must be a published digest_audio_zh")
    if expected_ext is None or data.get("ext") != expected_ext:
        raise SyncV2Error("podcast audio MIME and extension are inconsistent")
    if (
        not isinstance(size_bytes, int)
        or isinstance(size_bytes, bool)
        or size_bytes <= 0
    ):
        raise SyncV2Error("podcast audio size_bytes must be positive")
    if duration is not None and (
        not isinstance(duration, (int, float))
        or isinstance(duration, bool)
        or duration < 0
    ):
        raise SyncV2Error("podcast audio duration_seconds is invalid")
    if not narration_id or not narration_hash:
        raise SyncV2Error("podcast audio narration dependency is required")
    for field in ("created_at", "updated_at", "published_at"):
        if not isinstance(data.get(field), str) or not data[field]:
            raise SyncV2Error(f"podcast audio {field} is required")
    return {
        **data,
        "id": artifact_id,
        "episode_id": episode_id,
        "content_hash": content_hash,
        "narration_artifact_id": narration_id,
        "narration_content_hash": narration_hash,
        "mime": mime,
        "ext": expected_ext,
        "size_bytes": size_bytes,
        "duration_seconds": float(duration) if duration is not None else None,
    }


def _article_is_public(session: Session, article: Optional[ArticleRecord]) -> bool:
    """导出口径的「公共文章」:非 user_rss_、源配置既非私有也非凭据源(与印记无关,issue #263)。

    凭据源判定沿用 ``user_sources.source_is_credentialed``(显式分类 + URL 推断),与 MaaS / 读者
    面的「内容可否离开本部署」同一口径(检视 R1 #2)。
    """

    from services.user_sources import source_is_credentialed

    if article is None or not _public_source(article.source_id):
        return False
    source = session.get(SourceConfigRecord, article.source_id)
    if source is not None and source.owner_username:
        return False
    return not source_is_credentialed(source)


def _exported_event_metadata(
    session: Session,
    record: EventRecord,
    exportable: list[tuple[EventMemberRecord, ArticleRecord]],
    *,
    total_members: int,
) -> tuple[dict[str, Any], dict[str, bool]]:
    """事件元数据的导出投影:成员一个没剔除就照抄缓存列;剔除过就只从可导出成员重建。

    缓存的标题(尤其模型拟题)、代表稿与计数可能带着私有成员的信息,重建时按方案 §3 的标题
    优先级走但**跳过模型题**:中文成员原题 → 指纹有效的译题缓存 → 代表稿原题;代表稿 = 原代表稿
    仍可导出就沿用,否则按「官方 > 分数 > 报道更早 > article_id」从可导出成员里挑。
    """

    event = {field: getattr(record, field) for field in _EVENT_WIRE_FIELDS}
    if len(exportable) == total_members:
        return event, {member.article_id: bool(member.is_representative) for member, _ in exportable}

    from services.reader_ai import (
        TRANSLATION_TITLE_FP_KEY,
        TRANSLATION_TITLE_KEY,
        _body_fingerprint,
        _cache_valid,
        looks_chinese,
    )
    from services.source_naming import source_role

    scores: dict[str, float] = {}
    if exportable:
        for analysis in session.exec(
            select(ArticleAnalysisRecord).where(
                ArticleAnalysisRecord.article_id.in_([article.id for _, article in exportable])
            )
        ).all():
            if analysis.status == "succeeded":
                scores[analysis.article_id] = float(analysis.quality_score or 0.0)

    def order_key(pair: tuple[EventMemberRecord, ArticleRecord]) -> tuple[Any, ...]:
        member, article = pair
        return (
            source_role(article.source_id) != "official",
            -scores.get(article.id, 0.0),
            member.report_at or "",
            article.id,
        )

    ordered = sorted(exportable, key=order_key)
    representative = next(
        (pair for pair in ordered if pair[1].id == record.representative_article_id),
        ordered[0] if ordered else None,
    )
    if representative is not None:
        ordered = [representative, *[pair for pair in ordered if pair is not representative]]
    title, title_source = "", ""
    for _member, article in ordered:
        candidate = (article.title or "").strip()
        if candidate and looks_chinese(candidate):
            title, title_source = candidate, "zh_member"
            break
    if not title:
        for _member, article in ordered:
            ext = _json_object(article.extensions_json, {})
            if _cache_valid(
                ext,
                TRANSLATION_TITLE_KEY,
                TRANSLATION_TITLE_FP_KEY,
                _body_fingerprint(article.title or ""),
            ):
                title, title_source = str(ext.get(TRANSLATION_TITLE_KEY) or "").strip(), "translation"
                break
    if not title and representative is not None:
        title, title_source = (representative[1].title or "").strip(), "representative"
    event.update(
        title=title,
        title_source=title_source,
        representative_article_id=representative[1].id if representative is not None else None,
        member_count=len(exportable),
        publisher_count=len({member.publisher_key for member, _ in exportable}),
    )
    flags = {
        member.article_id: representative is not None and member.article_id == representative[1].id
        for member, _ in exportable
    }
    return event, flags


def _canonical_event_id(value: Any, *, field: str) -> int:
    """事件 ID 是 authority 分配的正整数;线上 identity 以文本出现,也接受规范十进制串。"""

    if isinstance(value, bool) or not isinstance(value, int):
        raw = str(value if value is not None else "")
        if not raw.isdigit() or str(int(raw)) != raw:
            raise SyncV2Error(f"{field} must be a positive integer")
        value = int(raw)
    if value <= 0:
        raise SyncV2Error(f"{field} must be a positive integer")
    return value


_STRIPPED_EVENT_FIELDS: dict[str, Any] = {
    "title": "",
    "title_source": "",
    "representative_article_id": None,
    "member_count": 0,
    "publisher_count": 0,
}


def _stripped_event_wire(record: EventRecord) -> dict[str, Any]:
    """merged 事件的线值:只保留身份 / 状态 / 时间 / 链接列,内容缓存一律清空。"""

    event = {field: getattr(record, field) for field in _EVENT_WIRE_FIELDS}
    event.update(_STRIPPED_EVENT_FIELDS)
    return event


def _event_payload(session: Session, record: EventRecord) -> dict[str, Any]:
    """一个事件 + 其公共成员 + 两侧重定向;私有 / 非本机文章的成员在导出时剔除。

    重定向同时挂在两侧——新事件的 ``redirects_from`` 与旧事件的 ``merged_into``——接收端
    无论哪一侧后到都能把 ``event_redirects`` 行补上(两侧可能落在不同页)。
    """

    if record.status == "merged":
        # 已合并的旧事件只剩「指向新事件」这一件事(检视 R2 G2):成员已迁走,缓存的标题 / 代表稿 /
        # 计数再无可导出成员作依据,一律剥离;接收端应用时同样清空旧缓存。合并本身改了 status
        # 会触发回标,所以剥离记录随合并即刻发出,不等成员来源日后转私有。
        event = _stripped_event_wire(record)
        members: list[dict[str, Any]] = []
    else:
        rows = session.exec(
            select(EventMemberRecord, ArticleRecord)
            .join(ArticleRecord, ArticleRecord.id == EventMemberRecord.article_id)
            .where(EventMemberRecord.event_id == record.id)
            .order_by(EventMemberRecord.article_id.asc())
        ).all()
        exportable = [
            (member, article) for member, article in rows if _article_is_public(session, article)
        ]
        event, representative_flags = _exported_event_metadata(
            session, record, exportable, total_members=len(rows)
        )
        members = [
            {
                **{field: getattr(member, field) for field in _EVENT_MEMBER_WIRE_FIELDS},
                "is_representative": representative_flags[member.article_id],
            }
            for member, _article in exportable
        ]
    redirects_from = [
        {field: getattr(redirect, field) for field in _EVENT_REDIRECT_WIRE_FIELDS}
        for redirect in session.exec(
            select(EventRedirectRecord)
            .where(EventRedirectRecord.new_event_id == record.id)
            .order_by(EventRedirectRecord.old_event_id.asc())
        ).all()
    ]
    merged = session.get(EventRedirectRecord, record.id)
    merged_into = None
    if merged is not None:
        merged_into = {
            "new_event_id": merged.new_event_id,
            "reason": merged.reason,
            "created_at": merged.created_at,
        }
    return {
        "id": record.id,
        "event": event,
        "members": members,
        "redirects_from": redirects_from,
        "merged_into": merged_into,
    }


def _require_text(
    container: dict[str, Any], field: str, *, label: str, allow_empty: bool = False
) -> str:
    value = container.get(field)
    if not isinstance(value, str) or (not value and not allow_empty):
        raise SyncV2Error(f"{label} {field} is required")
    return value


def _validated_event_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Validate the complete event wire value before any database write."""

    event_id = _canonical_event_id(data.get("id"), field="event id")
    event = data.get("event")
    if not isinstance(event, dict):
        raise SyncV2Error("event object is required")
    if _canonical_event_id(event.get("id"), field="event.id") != event_id:
        raise SyncV2Error("event id does not match payload identity")
    if event.get("status") not in _EVENT_STATUSES:
        raise SyncV2Error("event status is not canonical")
    for field in ("title", "title_source", "assignment_version"):
        _require_text(event, field, label="event", allow_empty=True)
    for field in ("first_seen_at", "last_member_at", "created_at", "updated_at"):
        _require_text(event, field, label="event")
    for field in ("member_count", "publisher_count"):
        value = event.get(field)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise SyncV2Error(f"event {field} must be a non-negative integer")
    representative = event.get("representative_article_id")
    if representative is not None and (
        not isinstance(representative, str) or not representative
    ):
        raise SyncV2Error(
            "event representative_article_id must be a non-empty string or null"
        )
    for field in ("story_id", "follows_event_id"):
        if event.get(field) is not None:
            _canonical_event_id(event.get(field), field=f"event {field}")
    members = data.get("members")
    if not isinstance(members, list):
        raise SyncV2Error("event members must be a list")
    seen: set[str] = set()
    for member in members:
        if not isinstance(member, dict):
            raise SyncV2Error("event member must be an object")
        article_id = _require_text(member, "article_id", label="event member")
        if article_id in seen:
            raise SyncV2Error(f"event member {article_id} is duplicated")
        seen.add(article_id)
        for field in ("publisher_key", "prompt_version"):
            _require_text(member, field, label="event member", allow_empty=True)
        for field in ("report_at", "first_seen_at", "created_at"):
            _require_text(member, field, label="event member")
        if member.get("assigned_by") not in _EVENT_MEMBER_ASSIGNED_BY:
            raise SyncV2Error("event member assigned_by is not canonical")
        confidence = member.get("confidence")
        if confidence is not None and (
            isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not 0.0 <= confidence <= 1.0
        ):
            raise SyncV2Error("event member confidence must be null or within [0, 1]")
        if not isinstance(member.get("is_representative"), bool):
            raise SyncV2Error("event member is_representative must be boolean")
    redirects = data.get("redirects_from", [])
    if not isinstance(redirects, list):
        raise SyncV2Error("event redirects_from must be a list")
    old_ids: set[int] = set()
    for redirect in redirects:
        if not isinstance(redirect, dict):
            raise SyncV2Error("event redirect must be an object")
        old_id = _canonical_event_id(
            redirect.get("old_event_id"), field="event redirect old_event_id"
        )
        if old_id == event_id or old_id in old_ids:
            raise SyncV2Error("event redirect old_event_id is not canonical")
        old_ids.add(old_id)
        _require_text(redirect, "reason", label="event redirect", allow_empty=True)
        _require_text(redirect, "created_at", label="event redirect")
    merged_into = data.get("merged_into")
    if merged_into is not None:
        if not isinstance(merged_into, dict):
            raise SyncV2Error("event merged_into must be an object or null")
        new_id = _canonical_event_id(
            merged_into.get("new_event_id"), field="event merged_into new_event_id"
        )
        if new_id == event_id:
            raise SyncV2Error("event cannot redirect to itself")
        _require_text(merged_into, "reason", label="event merged_into", allow_empty=True)
        _require_text(merged_into, "created_at", label="event merged_into")
    return data


def _upsert_payload(
    session: Session,
    stream: str,
    identity: str,
    authority_id: str,
    *,
    podcast_text_max_bytes: int = DEFAULT_PODCAST_TEXT_ARTIFACT_MAX_BYTES,
    podcast_text_max_chars: int = DEFAULT_PODCAST_TEXT_ARTIFACT_MAX_CHARS,
    source_projection: str = SOURCE_PROJECTION_LEGACY,
) -> Optional[dict[str, Any]]:
    # issue #263:导出本机持有的全部公开数据。各分支只留数据范围条件(读者自定源、凭据、
    # legacy 投影成员资格、分析与正文是否匹配);行上的同步印记不再决定导不导。
    if stream == "sources":
        record = session.get(SourceConfigRecord, identity)
        if record is None or record.owner_username:
            return None
        if source_projection == SOURCE_PROJECTION_CATALOG:
            return _catalog_source_payload(record)
        # legacy 投影:成员资格由持久列 legacy_export 固定(镜像行 / 存量回填 / 临时源不发——
        # 旧接收端收到的是它本来就没有的 id 的 tombstone,应用时是空操作);退役 = tombstone,
        # 与重构前「物理删除」对旧端的效果相同。
        if not getattr(record, "legacy_export", True) or record.retired_at:
            return None
        return _source_payload(record)
    if stream == "articles":
        record = session.get(ArticleRecord, identity)
        if record is None or not _public_source(record.source_id):
            return None
        source = session.get(SourceConfigRecord, record.source_id)
        if source is not None and source.owner_username:
            return None
        return _article_payload(record, authority_id)
    if stream == "analyses":
        record = session.get(ArticleAnalysisRecord, identity)
        article = session.get(ArticleRecord, identity)
        if (
            record is None
            or article is None
            or not _public_source(article.source_id)
        ):
            return None
        source = session.get(SourceConfigRecord, article.source_id)
        if source is not None and source.owner_username:
            return None
        # Article updates can precede re-analysis (or re-analysis may be
        # disabled). Withdraw the old result through the existing tombstone
        # protocol instead of exporting a score for a different article body.
        if record.content_hash != compute_content_hash(article):
            return None
        return _analysis_payload(session, record)
    if stream == "source_states":
        record = session.get(SourceStateRecord, identity)
        if record is None or not _public_source(record.source_id):
            return None
        source = session.get(SourceConfigRecord, record.source_id)
        if source is not None and source.owner_username:
            return None
        if (
            source_projection == SOURCE_PROJECTION_LEGACY
            and source is not None
            and source.retired_at
        ):
            # legacy 退役 = 源 tombstone + 状态 tombstone:否则后置的状态 upsert 会在旧接收端
            # 把已删源的状态重新建出来(方案 §3.4-2)。
            return None
        return _source_state_payload(record)
    if stream == "podcast_texts":
        publication = session.get(PodcastTextPublicationRecord, identity)
        if (
            publication is None
            or publication.status != "published"
            or not publication.published_at
        ):
            return None
        artifact = session.get(PodcastTextArtifactRecord, publication.artifact_id)
        article = session.get(ArticleRecord, publication.episode_id)
        if (
            artifact is None
            or artifact.episode_id != publication.episode_id
            or artifact.kind != publication.kind
            or article is None
            or article.content_type != "podcast_episode"
            or not _public_source(article.source_id)
        ):
            return None
        source = session.get(SourceConfigRecord, article.source_id)
        if source is not None and source.owner_username:
            return None
        payload = _podcast_text_payload(publication, artifact)
        _validated_podcast_text_payload(
            payload,
            max_bytes=podcast_text_max_bytes,
            max_chars=podcast_text_max_chars,
        )
        return payload
    if stream == "podcast_audio":
        record = session.get(PodcastArtifactRecord, identity)
        if (
            record is None
            or record.kind != "digest_audio_zh"
            or record.status != "published"
            or not record.published_at
        ):
            return None
        article = session.get(ArticleRecord, record.episode_id)
        narration = session.get(PodcastTextArtifactRecord, record.narration_artifact_id)
        if (
            article is None
            or article.content_type != "podcast_episode"
            or not _public_source(article.source_id)
            or narration is None
            or narration.episode_id != record.episode_id
            or narration.kind != "narration_script_zh"
            or narration.content_hash != record.narration_content_hash
        ):
            return None
        source = session.get(SourceConfigRecord, article.source_id)
        if source is not None and source.owner_username:
            return None
        return _validated_podcast_audio_payload(_podcast_audio_payload(record))
    if stream == "events":
        try:
            event_id = _canonical_event_id(identity, field="event identity")
        except SyncV2Error:
            return None
        record = session.get(EventRecord, event_id)
        if record is None:
            return None
        payload = _event_payload(session, record)
        # 一个可导出成员都没有(成员全是私有 / 凭据源,或被管理员全部摘出)→ 以 tombstone 导出让
        # 接收端撤回;已合并的旧事件本就没有成员,只靠 merged_into 让旧 ID 可达,照常导出。
        if not payload["members"] and record.status != "merged":
            return None
        return payload
    raise SyncV2Error(f"unsupported entity-state stream: {stream}")


def _state_after_filter(
    query, *, since_revision: int, cursor_revision: int, cursor_id: str
):
    if cursor_revision >= 0:
        return query.where(
            or_(
            ArchiveSyncEntityStateRecord.local_revision > cursor_revision,
            and_(
                ArchiveSyncEntityStateRecord.local_revision == cursor_revision,
                ArchiveSyncEntityStateRecord.identity > cursor_id,
            ),
            )
        )
    if since_revision >= 0:
        return query.where(ArchiveSyncEntityStateRecord.local_revision > since_revision)
    return query


MEDIA_EXPORT_OK = "ok"
MEDIA_EXPORT_INVALID = "invalid"
MEDIA_EXPORT_UNAVAILABLE = "unavailable"
MediaExportCheck = Callable[[MediaAssetRecord], str]


def _cold_copy_state(storage, digest: str, ext: str, size: int, mime: str) -> str:
    """OSS 登记状态:``none`` 无登记 / ``valid`` 可由冷副本供出 / ``unusable`` 有登记但对不上。

    ``unusable``(OSS 已关、大小 / MIME / bucket / region 不符)时 ``materialize`` 会失败,
    而读者路径见有登记又禁止回源重下——调用方不能把它当「缺文件」静默跳过。
    """
    if storage is None:
        return "none"
    location = storage.location(digest, ext)
    if location is None:
        return "none"
    config = getattr(storage, "config", None)
    if (
        storage.enabled
        and location.size_bytes == size
        and location.mime == mime.split(";", 1)[0].strip().lower()
        and location.bucket == getattr(config, "bucket", None)
        and location.region == getattr(config, "region", None)
    ):
        return "valid"
    return "unusable"


def media_export_verdict(
    record: MediaAssetRecord, media_root: Path, *, object_storage=None,
) -> str:
    """Whether one cached image may enter a media manifest (issue #264).

    The manifest must list only binaries a receiver can install, judged by the
    receiver's own rules (``validate_synced_image``: MIME, extension and content
    agree). Otherwise one bad row fails its page on every run, the checkpoint
    never advances, and every later stream is starved.

    - ``ok``: a full-size local working copy passes validation, or the working
      copy is missing / wrong-sized but a matching OSS registration lets the
      binary endpoint restore it (cold copies are not header-checked).
    - ``invalid``: the local copy is not the declared image, or the row cannot
      be addressed safely. Permanent — the caller marks the row ``failed``; a
      later content-sniffed re-download may repair it.
    - ``unavailable``: working copy missing or wrong-sized and no OSS
      registration at all. Skipped without touching the row. Recovery is a
      re-download (reader access or media backfill: the cached row lacks a
      usable file, so it is fetched again, which updates the row and advances its
      revision), or, after restoring files by hand, resetting the receiver's
      media stream.

    Raises ``SyncV2Error`` (the page fails and the checkpoint stays) when the
    state may heal without any database write: a filesystem error other than
    absence, or an OSS registration that exists but is unusable.
    """

    digest = str(record.content_hash or "")
    ext = str(record.ext or "")
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None or _SAFE_MEDIA_EXT.fullmatch(ext) is None:
        return MEDIA_EXPORT_INVALID
    size = int(record.size_bytes or 0)
    # 与二进制端点 MediaStore.file_path_for 同一寻址(扩展名原样)。
    target = Path(media_root) / digest[:2] / f"{digest}{ext}"
    try:
        info = target.lstat()
    except FileNotFoundError:
        info = None
    except OSError as exc:
        raise SyncV2Error(f"media file unreadable on producer: {type(exc).__name__}") from exc
    if info is not None and stat.S_ISREG(info.st_mode) and info.st_size == size:
        try:
            with target.open("rb") as handle:
                header = handle.read(SNIFF_HEAD_BYTES)
        except OSError as exc:
            raise SyncV2Error(f"media file unreadable on producer: {type(exc).__name__}") from exc
        try:
            validate_synced_image(
                header,
                declared_mime=str(record.mime or ""),
                declared_ext=ext,
                max_bytes=SNIFF_HEAD_BYTES,
            )
        except ValueError:
            return MEDIA_EXPORT_INVALID
        return MEDIA_EXPORT_OK
    state = _cold_copy_state(object_storage, digest, ext, size, str(record.mime or ""))
    if state == "valid":
        return MEDIA_EXPORT_OK
    if state == "unusable":
        raise SyncV2Error("media cold copy registration does not match the cached record")
    return MEDIA_EXPORT_UNAVAILABLE


def _mark_media_export_invalid(engine: Engine, records: list[MediaAssetRecord]) -> int:
    """Best-effort: stop serving locally cached bytes that are not the declared image.

    Failure only means the row is checked (and skipped) again on the next page.
    """

    if not records:
        return 0
    try:
        return mark_cached_failed(engine, records, "缓存内容不是声明的图片(同步导出自检)")
    except Exception:  # noqa: BLE001 - 导出页已成形,标记失败只影响下次重检
        logger.warning("同步导出自检:标记坏图失败", exc_info=True)
        return 0


def _export_media_rows(
    session: Session,
    *,
    snapshot: int,
    since_revision: int,
    cursor_revision: int,
    cursor_id: str,
    limit: int,
    media_check: Optional[MediaExportCheck] = None,
    invalid_out: Optional[list[MediaAssetRecord]] = None,
) -> tuple[list[dict[str, Any]], bool, int]:
    references = _media_references(session, snapshot)
    if not references:
        return [], True, 0
    media_records = session.exec(
        select(MediaAssetRecord, ArchiveSyncEntityStateRecord)
        .join(
            ArchiveSyncEntityStateRecord,
            and_(
                ArchiveSyncEntityStateRecord.stream == "media",
                ArchiveSyncEntityStateRecord.identity == MediaAssetRecord.url_hash,
            ),
        )
        .where(
            ArchiveSyncEntityStateRecord.operation == "upsert",
            MediaAssetRecord.status == "cached",
            MediaAssetRecord.url.in_(list(references)),
        )
    ).all()
    candidates: list[tuple[int, str, MediaAssetRecord]] = []
    for record, state in media_records:
        # 两边都取导出修订:同步写入的图片在文件装好时会推进它(issue #263)。
        revision = max(int(state.local_revision), references[record.url][0])
        key = (revision, record.url_hash)
        if revision > snapshot:
            continue
        if cursor_revision >= 0:
            if key <= (cursor_revision, cursor_id):
                continue
        elif since_revision >= 0 and revision <= since_revision:
            continue
        candidates.append((revision, record.url_hash, record))
    candidates.sort(key=lambda item: (item[0], item[1]))
    complete = True
    rows = []
    invalid = unavailable = 0
    for revision, identity, record in candidates:
        if len(rows) >= limit:
            complete = False
            break
        if media_check is not None:
            verdict = media_check(record)
            if verdict != MEDIA_EXPORT_OK:
                # 凑满 limit 才停、停前不再判下一行,所以被跳过的行一定落在
                # 最后一条导出行之前(或本页已 complete),游标不会漏掉待判行。
                if verdict == MEDIA_EXPORT_INVALID:
                    invalid += 1
                    if invalid_out is not None:
                        invalid_out.append(record)
                else:
                    unavailable += 1
                continue
        payload = {
            "url_hash": record.url_hash,
            "url": record.url,
            "content_hash": record.content_hash,
            "mime": record.mime,
            "ext": record.ext,
            "size_bytes": record.size_bytes,
            "fetched_at": record.fetched_at,
            "updated_at": record.updated_at,
        }
        rows.append(_line("media", payload, revision=str(revision), identity=identity))
    _remember_media_hints((row["identity"], references[row["payload"]["url"]][1]) for row in rows)
    if invalid or unavailable:
        logger.warning(
            "同步导出自检:媒体页跳过 %d 条内容不符、%d 条字节不可用", invalid, unavailable,
        )
    # 首页(无游标)时 candidates 即本次快照内全部待导出项,长度就是 media 的分母
    # (含自检将跳过的行:首页不逐个读盘,分母可能略大于实际导出数)。
    return rows, complete, len(candidates)


def export_page(
    engine: Engine,
    stream: str,
    *,
    snapshot: str = "",
    since: str = "",
    after: str = "",
    limit: int = 1000,
    article_page_max_bytes: int = DEFAULT_ARTICLE_SYNC_PAGE_MAX_BYTES,
    podcast_text_max_bytes: int = DEFAULT_PODCAST_TEXT_ARTIFACT_MAX_BYTES,
    podcast_text_max_chars: int = DEFAULT_PODCAST_TEXT_ARTIFACT_MAX_CHARS,
    podcast_text_page_max_bytes: int = DEFAULT_PODCAST_TEXT_SYNC_PAGE_MAX_BYTES,
    podcast_text_page_max_rows: int = DEFAULT_PODCAST_TEXT_SYNC_PAGE_MAX_ROWS,
    podcast_text_requested_page_max_bytes: Optional[int] = None,
    receiver_capabilities: Iterable[str] | str | None = None,
    media_check: Optional[MediaExportCheck] = None,
) -> str:
    """Export one commit-ordered snapshot/keyset page for a v3-capable peer.

    ``media_check`` vets each cached image before it enters a media manifest
    (see ``media_export_verdict``). HTTP routes must pass it; ``None`` keeps the
    unchecked listing for callers that have no media store (unit fixtures).
    """

    if stream not in STREAMS:
        raise SyncV2Error(f"unsupported stream: {stream}")
    source_projection = source_projection_for(receiver_capabilities)
    if after and not snapshot:
        raise SyncV2Error("snapshot is required when continuing a page")
    authority_id = producer_authority_id(engine)
    limit = min(max(int(limit), 1), 5000)
    if stream == "articles" and article_page_max_bytes <= 0:
        raise SyncV2Error("article page byte limit must be positive")
    if stream == "podcast_texts":
        if podcast_text_page_max_bytes <= 0 or podcast_text_page_max_rows <= 0:
            raise SyncV2Error("podcast text page limits must be positive")
        if podcast_text_requested_page_max_bytes is not None:
            if podcast_text_requested_page_max_bytes <= 0:
                raise SyncV2Error(
                    "requested podcast text page byte limit must be positive"
                )
            podcast_text_page_max_bytes = min(
                podcast_text_page_max_bytes,
                int(podcast_text_requested_page_max_bytes),
            )
        limit = min(limit, int(podcast_text_page_max_rows))
    cursor_raw, cursor_id = _decode_cursor(after)
    cursor_revision = _canonical_revision(
        cursor_raw, field="cursor revision", allow_empty=True
    )
    since_revision = _canonical_revision(since, field="since", allow_empty=True)
    invalid_media: list[MediaAssetRecord] = []

    with Session(engine) as session:
        if stream == "taxonomy":
            active = session.exec(
                select(TaxonomyVersionRecord)
                .where(TaxonomyVersionRecord.status == "active")
                .order_by(TaxonomyVersionRecord.version.desc())
            ).first()
            taxonomy_version = int(active.version if active else 0)
            effective_snapshot = snapshot or str(
                current_taxonomy_sync_revision(session)
            )
            snapshot_revision = _canonical_revision(
                effective_snapshot, field="taxonomy snapshot"
            )
            tags = session.exec(
                select(CmsTagRecord).order_by(CmsTagRecord.code.asc())
            ).all()
            if len(tags) > 5000:
                raise SyncV2Error("taxonomy exceeds the atomic snapshot safety limit")
            rows = (
                []
                if since_revision >= snapshot_revision
                else [
                _line(
                    "taxonomy",
                    _taxonomy_payload(session, tag),
                    revision=effective_snapshot,
                    identity=tag.code,
                )
                for tag in tags
            ]
            )
            manifest = _manifest(
                stream,
                authority_id,
                effective_snapshot,
                "",
                rows,
                complete=True,
                since=since,
            )
            manifest["taxonomy_version"] = taxonomy_version
            manifest["full_snapshot"] = since_revision < snapshot_revision
            return encode_page(manifest, rows)

        clock = session.get(ArchiveSyncClockRecord, 1)
        if clock is None:
            raise SyncV2Error("transaction revision clock is not initialized")
        effective_snapshot = snapshot or str(clock.revision)
        snapshot_revision = _canonical_revision(effective_snapshot, field="snapshot")
        if since_revision > snapshot_revision:
            raise SyncV2Error("since cannot exceed snapshot")
        if cursor_revision > snapshot_revision:
            raise SyncV2Error("cursor revision cannot exceed snapshot")

        extra: dict[str, Any] = {}
        if not after and stream != "media":
            extra["pending"] = pending_state_counts(
                session,
                (stream,),
                since_revision=since_revision,
                snapshot_revision=snapshot_revision,
            )[stream]
            if stream == "sources":
                extra["pending_by_stream"] = pending_state_counts(
                    session,
                    PENDING_BY_STREAM_STREAMS,
                    since_revision=since_revision,
                    snapshot_revision=snapshot_revision,
                )
        if stream == "media":
            rows, complete, media_total = _export_media_rows(
                session,
                snapshot=snapshot_revision,
                since_revision=since_revision,
                cursor_revision=cursor_revision,
                cursor_id=cursor_id,
                limit=limit,
                media_check=media_check,
                invalid_out=invalid_media,
            )
            if not after:
                extra["pending"] = media_total
        else:
            # 本机持有的全部公开数据:本机产生的行与同步写入的行一起按导出修订分页(issue #263)。
            query = select(ArchiveSyncEntityStateRecord).where(
                ArchiveSyncEntityStateRecord.stream == stream,
                ArchiveSyncEntityStateRecord.local_revision <= snapshot_revision,
            )
            query = _state_after_filter(
                query,
                since_revision=since_revision,
                cursor_revision=cursor_revision,
                cursor_id=cursor_id,
            )
            states = session.exec(
                query.order_by(
                    ArchiveSyncEntityStateRecord.local_revision.asc(),
                    ArchiveSyncEntityStateRecord.identity.asc(),
                ).limit(limit + 1)
            ).all()
            complete = len(states) <= limit
            rows = []
            podcast_rows_size = 0
            article_rows_size = 0
            for state in states[:limit]:
                operation = state.operation
                payload = None
                if operation == "upsert":
                    payload = _upsert_payload(
                        session,
                        stream,
                        state.identity,
                        authority_id,
                        podcast_text_max_bytes=podcast_text_max_bytes,
                        podcast_text_max_chars=podcast_text_max_chars,
                        source_projection=source_projection,
                    )
                    if payload is None:
                        operation = "tombstone"
                if operation == "tombstone":
                    if stream == "media":
                        continue
                    payload = _tombstone_payload(stream, state.identity)
                rows.append(
                    _line(
                    stream,
                    payload or {},
                    revision=str(state.local_revision),
                    identity=state.identity,
                    operation=operation,
                    )
                )
                if stream == "articles":
                    row_size = len(_canonical(rows[-1]).encode("utf-8")) + 1
                    if article_rows_size + row_size > article_page_max_bytes and len(rows) > 1:
                        rows.pop()
                        complete = False
                        break
                    # A single large legacy row must still make progress. Do
                    # not materialize the rest of a 1000-row full-text page.
                    article_rows_size += row_size
                if stream == "podcast_texts":
                    # Do not first materialize up to row_limit × artifact_limit
                    # bytes and only then truncate: stop as soon as the next
                    # legal row would cross the aggregate page ceiling.
                    candidate_manifest = _manifest(
                        stream,
                        authority_id,
                        effective_snapshot,
                        after,
                        rows,
                        complete=False,
                        since=since,
                        extra=extra,
                    )
                    try:
                        row_size = len(_canonical(rows[-1]).encode("utf-8")) + 1
                        manifest_size = (
                            len(_canonical(candidate_manifest).encode("utf-8")) + 1
                        )
                    except UnicodeEncodeError as exc:
                        raise SyncV2Error(
                            "podcast text page contains invalid Unicode"
                        ) from exc
                    if (
                        podcast_rows_size + row_size + manifest_size
                        > podcast_text_page_max_bytes
                    ):
                        rows.pop()
                        if not rows:
                            raise SyncV2Error(
                                "one podcast text sync row exceeds the aggregate page byte limit"
                            )
                        complete = False
                        break
                    podcast_rows_size += row_size

    # 读会话已关:坏图标记是独立的短写事务,不与导出快照读交错(issue #264)。
    _mark_media_export_invalid(engine, invalid_media)

    if stream == "podcast_texts":
        # Each artifact is bounded independently above, but a page can contain
        # many legal artifacts. Shrink the keyset page until its encoded NDJSON
        # also fits the aggregate transport/parse ceiling.
        had_rows = bool(rows)
        while True:
            manifest = _manifest(
                stream,
                authority_id,
                effective_snapshot,
                after,
                rows,
                complete=complete,
                since=since,
                extra=extra,
            )
            encoded = encode_page(manifest, rows)
            try:
                encoded_size = len(encoded.encode("utf-8"))
            except UnicodeEncodeError as exc:
                raise SyncV2Error("podcast text page contains invalid Unicode") from exc
            if encoded_size <= podcast_text_page_max_bytes:
                if had_rows and not rows:
                    raise SyncV2Error(
                        "one podcast text sync row exceeds the aggregate page byte limit"
                    )
                return encoded
            if not rows:
                raise SyncV2Error("podcast text manifest exceeds the page byte limit")
            rows.pop()
            complete = False

    if stream == "articles":
        while True:
            encoded = encode_page(_manifest(
                stream, authority_id, effective_snapshot, after, rows,
                complete=complete, since=since, extra=extra,
            ), rows)
            if len(encoded.encode("utf-8")) <= article_page_max_bytes or len(rows) <= 1:
                return encoded
            # Include the manifest/cursor overhead in the aggregate budget.
            rows.pop()
            complete = False

    return encode_page(
        _manifest(
        stream,
        authority_id,
        effective_snapshot,
        after,
        rows,
        complete=complete,
        since=since,
        source_projection=source_projection,
        extra=extra,
        ),
        rows,
    )


def parse_page(
    raw_text: str,
    *,
    expected_stream: Optional[str] = None,
    requested_snapshot: Optional[str] = None,
    requested_since: Optional[str] = None,
    requested_after: Optional[str] = None,
    requested_limit: Optional[int] = None,
    podcast_text_max_bytes: int = DEFAULT_PODCAST_TEXT_ARTIFACT_MAX_BYTES,
    podcast_text_max_chars: int = DEFAULT_PODCAST_TEXT_ARTIFACT_MAX_CHARS,
    podcast_text_page_max_bytes: int = DEFAULT_PODCAST_TEXT_SYNC_PAGE_MAX_BYTES,
    podcast_text_page_max_rows: int = DEFAULT_PODCAST_TEXT_SYNC_PAGE_MAX_ROWS,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Fully validate a page before the caller opens its write transaction."""

    def validate_podcast_page_envelope() -> None:
        if podcast_text_page_max_bytes <= 0 or podcast_text_page_max_rows <= 0:
            raise SyncV2Error("podcast text page limits must be positive")
        try:
            size = len(raw_text.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise SyncV2Error("podcast text page contains invalid Unicode") from exc
        if size > podcast_text_page_max_bytes:
            raise SyncV2Error("podcast text page exceeds the aggregate byte limit")

    if expected_stream == "podcast_texts":
        validate_podcast_page_envelope()

    parsed: list[dict[str, Any]] = []
    # JSONL records end at LF (or CRLF). splitlines() also splits U+0085,
    # U+2028 and U+2029, which are legal characters inside JSON strings.
    for number, raw in enumerate(raw_text.split("\n"), start=1):
        if not raw.strip():
            continue
        try:
            item = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SyncV2Error(f"line {number}: invalid JSON") from exc
        if not isinstance(item, dict):
            raise SyncV2Error(f"line {number}: object required")
        parsed.append(item)
    if not parsed or parsed[0].get("kind") != "manifest":
        raise SyncV2Error("v2 page requires a leading manifest")
    manifest, rows = parsed[0], parsed[1:]
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise SyncV2Error("unsupported v2 schema_version")
    stream = str(manifest.get("stream") or "")
    if stream not in STREAMS or (expected_stream and stream != expected_stream):
        raise SyncV2Error("v2 stream mismatch")
    if stream == "podcast_texts":
        if expected_stream != "podcast_texts":
            validate_podcast_page_envelope()
        allowed_rows = int(podcast_text_page_max_rows)
        if requested_limit is not None:
            if int(requested_limit) <= 0:
                raise SyncV2Error("requested page limit must be positive")
            allowed_rows = min(allowed_rows, int(requested_limit))
        if len(rows) > allowed_rows:
            raise SyncV2Error("podcast text page exceeds the aggregate row limit")
    if not str(manifest.get("authority_id") or "").strip():
        raise SyncV2Error("v2 manifest missing authority_id")
    if not isinstance(manifest.get("complete"), bool):
        raise SyncV2Error("v2 manifest complete must be boolean")
    if not isinstance(manifest.get("count"), int) or isinstance(
        manifest.get("count"), bool
    ):
        raise SyncV2Error("v2 manifest count must be an integer")
    if manifest["count"] != len(rows):
        raise SyncV2Error("v2 manifest count mismatch")
    for field in ("snapshot", "since", "after", "next_cursor"):
        if not isinstance(manifest.get(field), str):
            raise SyncV2Error(f"v2 manifest {field} must be a string")
    if not manifest["snapshot"]:
        raise SyncV2Error("v2 manifest snapshot is required")
    snapshot_revision = _canonical_revision(manifest["snapshot"], field="snapshot")
    since_revision = _canonical_revision(
        manifest["since"], field="since", allow_empty=True
    )
    if since_revision > snapshot_revision:
        raise SyncV2Error("since cannot exceed snapshot")
    if stream == "taxonomy":
        if manifest["after"] or not manifest["complete"]:
            raise SyncV2Error("taxonomy must be one complete atomic snapshot")
        taxonomy_version = manifest.get("taxonomy_version")
        if (
            not isinstance(taxonomy_version, int)
            or isinstance(taxonomy_version, bool)
            or taxonomy_version < 0
        ):
            raise SyncV2Error("taxonomy_version must be a non-negative integer")
        if not isinstance(manifest.get("full_snapshot"), bool):
            raise SyncV2Error("taxonomy full_snapshot must be boolean")
        if rows and not manifest["full_snapshot"]:
            raise SyncV2Error("incremental taxonomy no-op cannot contain rows")
        if rows and taxonomy_version <= 0:
            raise SyncV2Error(
                "non-empty taxonomy requires a published taxonomy_version"
            )
    if (
        requested_snapshot is not None
        and requested_snapshot
        and manifest["snapshot"] != requested_snapshot
    ):
        raise SyncV2Error("v2 response snapshot does not match request")
    if requested_since is not None and manifest["since"] != requested_since:
        raise SyncV2Error("v2 response since does not match request")
    if requested_after is not None and manifest["after"] != requested_after:
        raise SyncV2Error("v2 response after does not match request")
    expected_kind = stream.rstrip("s")
    previous_revision_raw, previous_identity = _decode_cursor(manifest["after"])
    previous_key = (
        _canonical_revision(
            previous_revision_raw,
            field="cursor revision",
            allow_empty=True,
        ),
        previous_identity,
    )
    for number, item in enumerate(rows, start=2):
        payload = item.get("payload")
        if (
            item.get("kind") != expected_kind
            or item.get("schema_version") != SCHEMA_VERSION
            or not isinstance(payload, dict)
        ):
            raise SyncV2Error(f"line {number}: invalid v2 record")
        revision = item.get("revision")
        identity = item.get("identity")
        if (
            not isinstance(revision, str)
            or not revision
            or not isinstance(identity, str)
            or not identity
        ):
            raise SyncV2Error(f"line {number}: revision and identity are required")
        revision_number = _canonical_revision(revision, field=f"line {number} revision")
        operation = item.get("operation", "upsert")
        if operation not in {"upsert", "tombstone"}:
            raise SyncV2Error(f"line {number}: invalid operation")
        if stream in {"taxonomy", "media"} and operation != "upsert":
            raise SyncV2Error(f"line {number}: {stream} does not accept tombstones")
        try:
            valid_checksum = bool(item.get("checksum")) and checksum(payload) == str(
                item["checksum"]
            )
        except UnicodeEncodeError as exc:
            raise SyncV2Error(
                f"line {number}: payload contains invalid Unicode"
            ) from exc
        if not valid_checksum:
            raise SyncV2Error(f"line {number}: checksum mismatch")
        identity_field = {
            "sources": "source_id",
            "source_states": "source_id",
            "analyses": "article_id",
            "media": "url_hash",
            "taxonomy": "code",
            "podcast_texts": "identity",
            "podcast_audio": "id",
        }.get(stream, "id")
        payload_identity = str(payload.get(identity_field) or "")
        if payload_identity != identity:
            raise SyncV2Error(f"line {number}: identity does not match payload")
        if operation == "tombstone" and payload.get("tombstone") is not True:
            raise SyncV2Error(f"line {number}: tombstone marker is required")
        if operation == "upsert" and payload.get("tombstone") is True:
            raise SyncV2Error(f"line {number}: upsert cannot carry tombstone marker")
        if stream == "podcast_texts" and operation == "upsert":
            _validated_podcast_text_payload(
                payload,
                max_bytes=podcast_text_max_bytes,
                max_chars=podcast_text_max_chars,
            )
        if stream == "podcast_texts" and operation == "tombstone":
            episode_id, separator, kind = identity.rpartition(":")
            if (
                not separator
                or not episode_id
                or kind not in PODCAST_TEXT_ARTIFACT_KINDS
            ):
                raise SyncV2Error(
                    f"line {number}: podcast text tombstone identity is not canonical"
                )
        if stream == "podcast_audio" and operation == "upsert":
            _validated_podcast_audio_payload(payload)
        if stream == "events":
            if operation == "upsert":
                _validated_event_payload(payload)
            else:
                _canonical_event_id(identity, field=f"line {number} event identity")
        if stream != "taxonomy":
            if since_revision >= 0 and revision_number <= since_revision:
                raise SyncV2Error(f"line {number}: revision is not newer than since")
            if revision_number > snapshot_revision:
                raise SyncV2Error(f"line {number}: revision exceeds snapshot")
        elif revision != manifest["snapshot"]:
            raise SyncV2Error(
                f"line {number}: taxonomy revision does not match snapshot"
            )
        key = (revision_number, identity)
        if key <= previous_key:
            raise SyncV2Error(f"line {number}: keyset order did not advance")
        previous_key = key
    expected_cursor = (
        manifest["after"]
        if not rows
        else _encode_cursor(str(rows[-1]["revision"]), str(rows[-1]["identity"]))
    )
    if manifest["next_cursor"] != expected_cursor:
        raise SyncV2Error("v2 manifest next_cursor mismatch")
    if not manifest["complete"] and (
        not rows or manifest["next_cursor"] == manifest["after"]
    ):
        raise SyncV2Error("incomplete v2 page did not advance")
    return manifest, rows


def require_transaction_revision_capability(manifest: dict[str, Any]) -> None:
    """Fail closed when a peer lacks any required archive-sync-v3 fence."""

    capabilities = manifest.get("capabilities")
    missing = set(REQUIRED_CAPABILITIES) - set(
        capabilities if isinstance(capabilities, list) else []
    )
    if missing:
        raise SyncV2Error(
            f"remote peer lacks required capability set: {', '.join(sorted(missing))}"
        )


def _json_object(value: Any, default: Any) -> Any:
    if isinstance(value, type(default)):
        return value
    try:
        parsed = json.loads(value or "")
    except (TypeError, ValueError, json.JSONDecodeError):
        return default
    return parsed if isinstance(parsed, type(default)) else default


def _validate_sha256(value: Any, *, field: str, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    candidate = str(value or "")
    if not re.fullmatch(r"[0-9a-f]{64}", candidate):
        raise SyncV2Error(f"podcast text {field} must be a lowercase SHA-256")
    return candidate


def _validated_podcast_text_payload(
    data: dict[str, Any],
    *,
    max_bytes: int = DEFAULT_PODCAST_TEXT_ARTIFACT_MAX_BYTES,
    max_chars: int = DEFAULT_PODCAST_TEXT_ARTIFACT_MAX_CHARS,
) -> dict[str, Any]:
    """Validate the complete Podcast text wire value before any database write."""

    identity = str(data.get("identity") or "")
    episode_id = str(data.get("episode_id") or "")
    kind = str(data.get("kind") or "")
    artifact_id = str(data.get("artifact_id") or "")
    artifact = data.get("artifact")
    if kind not in PODCAST_TEXT_ARTIFACT_KINDS:
        raise SyncV2Error("podcast text kind is not canonical")
    if not episode_id or identity != f"{episode_id}:{kind}":
        raise SyncV2Error("podcast text identity must match episode and kind")
    if (
        data.get("status") != "published"
        or not isinstance(data.get("published_at"), str)
        or not data["published_at"]
    ):
        raise SyncV2Error("podcast text upsert must be a published pointer")
    if not isinstance(artifact, dict):
        raise SyncV2Error("podcast text artifact object is required")
    if (
        not artifact_id
        or str(artifact.get("id") or "") != artifact_id
        or str(artifact.get("episode_id") or "") != episode_id
        or str(artifact.get("kind") or "") != kind
    ):
        raise SyncV2Error("podcast text artifact does not match its publication slot")
    version = artifact.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise SyncV2Error("podcast text artifact version must be a positive integer")
    inline_text = artifact.get("inline_text")
    if not isinstance(inline_text, str) or not inline_text:
        raise SyncV2Error("podcast text artifact inline_text is required")
    try:
        validate_text_artifact(
            inline_text,
            max_chars=max_chars,
            max_bytes=max_bytes,
        )
    except PodcastTextLimitExceeded as exc:
        raise SyncV2Error(str(exc)) from exc
    content_hash = _validate_sha256(artifact.get("content_hash"), field="content_hash")
    if hashlib.sha256(inline_text.encode("utf-8")).hexdigest() != content_hash:
        raise SyncV2Error("podcast text content_hash does not match inline_text")
    if kind == "normalized_transcript":
        from services.podcast_normalized_transcripts import (
            NormalizedTranscriptError,
            canonical_normalized_transcript,
        )

        try:
            document = json.loads(inline_text)
            canonical = canonical_normalized_transcript(document)
        except (json.JSONDecodeError, NormalizedTranscriptError) as exc:
            raise SyncV2Error(
                "normalized transcript inline_text is not canonical"
            ) from exc
        if canonical != inline_text:
            raise SyncV2Error("normalized transcript inline_text is not canonical")
        if artifact.get("language") != document.get("language"):
            raise SyncV2Error(
                "normalized transcript language does not match inline_text"
            )
    _validate_sha256(
        artifact.get("source_content_hash"),
        field="source_content_hash",
        optional=True,
    )
    for field in ("language", "provenance_json", "created_at"):
        if not isinstance(artifact.get(field), str) or not artifact[field]:
            raise SyncV2Error(f"podcast text artifact {field} is required")
    try:
        provenance = json.loads(artifact["provenance_json"])
    except json.JSONDecodeError as exc:
        raise SyncV2Error("podcast text provenance_json must be valid JSON") from exc
    if not isinstance(provenance, dict):
        raise SyncV2Error("podcast text provenance_json must contain an object")
    if not isinstance(data.get("updated_at"), str) or not data["updated_at"]:
        raise SyncV2Error("podcast text publication updated_at is required")
    source_artifact_id = artifact.get("source_artifact_id")
    if source_artifact_id is not None and not isinstance(source_artifact_id, str):
        raise SyncV2Error("podcast text source_artifact_id must be a string or null")
    return artifact


DEPENDENCY_REPLAY_KEY = "archive_sync:v2:dependency_replay"
# 文章被接管后需要整流重放的依赖流:它们此前因「文章是本机版本」被跳过、没有记账。
# 事件成员走 event_member_backlog,不在此列。
DEPENDENCY_REPLAY_STREAMS = ("analyses", "podcast_texts", "podcast_audio")


class _PageOutcome:
    """一页导入里与「本机版本」有关的结果(issue #263)。

    ``skipped`` 是因本机版本胜出而没有应用的行:不记账(否则会把本机行的导出状态盖成远端的),
    二进制阶段也不为它们下载文件。``taken_over`` 是被来者接管的本机版本文章数。
    """

    def __init__(self) -> None:
        self.skipped: set[str] = set()
        self.taken_over = 0
        self._scheduled: Optional[set[str]] = None
        self._presets: Optional[set[str]] = None

    def binding_is_auto_generated(self, source: SourceConfigRecord) -> bool:
        """这条采集绑定是不是程序自己装的、管理员没动过。

        - 预设镜像行:绑定 = 同名预设抓取器,且没有参数(预设行没有管理员改参数的入口,带了参数
          就按存过算);
        - 播客目录行:地址、抓取器、参数都还是目录安装时的样子。

        只看绑定本身,不看 ``origin``(目录字段,会被同步覆盖成上游的值),也不只凭目录 id
        (管理员可以在目录源上存自己的 feed / 上限)——实现检视 R1 #2、R2 #2。
        """

        fetcher_id = (source.fetcher_id or "").strip()
        if self._presets is None:
            from services import source_catalog

            self._presets = set(source_catalog.registry_source_ids())
        if fetcher_id == source.source_id and source.source_id in self._presets:
            return _json_object(source.params_json, {}) == {}
        from services import podcast_catalog

        return podcast_catalog.binding_is_catalog_default(source)

    def scheduled_source_ids(self, session: Session) -> set[str]:
        """被任一采集任务点名的源(启用与否都算:点名即管理员表达过「本机要采」)。

        例外是程序装的默认任务:原封未动且停用着的不算——它不是管理员排的,接入上游时已被
        停掉(``podcast_catalog.park_installed_default_job``);管理员重新启用后照常算。
        """

        if self._scheduled is None:
            from services import podcast_catalog

            scheduled: set[str] = set()
            for job in session.exec(select(CollectionJobRecord)).all():
                if not job.is_active and podcast_catalog.collection_job_is_installed_default(job):
                    continue
                try:
                    values = json.loads(job.fetcher_ids_json or "[]")
                except (TypeError, ValueError):
                    values = []
                if isinstance(values, list):
                    scheduled.update(str(value).strip() for value in values if str(value).strip())
            self._scheduled = scheduled
        return self._scheduled


def revision_instant(value: Any):
    """把修订时间解析成 UTC 时间点;无时区的值按本机时区解释;解析不了返回 None(视为最旧)。"""

    import datetime

    text_value = str(value or "").strip()
    if not text_value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(text_value.replace("Z", "+00:00"))
    except ValueError:
        return None
    try:
        # naive → astimezone() 按本机时区解释;aware → 直接换算。
        return parsed.astimezone(datetime.timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def revision_newer(candidate: Any, other: Any) -> bool:
    """``candidate`` 是否**严格**新于 ``other``(解析不了的一侧视为最旧;两侧相等返回 False)。

    修订号新者胜的用法是 ``revision_newer(本机, 来者)``:只有本机版本严格更新时才保留本机的;
    相等时上游胜——从 v1 归档导入或库副本起步的节点,已有文章的修订号与上游完全相同,它们就是
    上游的那一版,应当接上上游的后续更新与分析。
    """

    candidate_at = revision_instant(candidate)
    if candidate_at is None:
        return False
    other_at = revision_instant(other)
    if other_at is None:
        return True
    return candidate_at > other_at


def source_in_local_use(
    session: Session, source: SourceConfigRecord, outcome: "_PageOutcome"
) -> bool:
    """本机在用的源:本机跑过、被采集任务点名、管理员在本机存过采集绑定,或本机有收录令牌在往它推。

    这类源不接受上游的删除、退役与停用(方案检视 R1 #2 / R2 #2)。预设镜像行与播客目录自动
    安装的行自带的绑定不算管理员存的。
    """

    state = session.get(SourceStateRecord, source.source_id)
    if state is not None and not (state.authority_id or "").strip():
        return True
    if source.source_id in outcome.scheduled_source_ids(session):
        return True
    # 本机有未吊销的收录令牌在往它推(issue #344 推送绑定;绑定只在本机、不随同步):
    # 上游删掉或退役这个源,不能把本机的推送也掐断。
    if session.exec(
        select(IngestBindingRecord.id)
        .join(IngestTokenRecord, IngestTokenRecord.id == IngestBindingRecord.token_id)
        .where(
            IngestBindingRecord.source_id == source.source_id,
            IngestTokenRecord.is_active == True,  # noqa: E712
            IngestTokenRecord.revoked_at == None,  # noqa: E711
        )
        .limit(1)
    ).first() is not None:
        return True
    return bool((source.fetcher_id or "").strip()) and not outcome.binding_is_auto_generated(source)


def _dependency_replay_marks(row: Optional[AppSettingRecord]) -> dict[str, int]:
    """KV 里的待重放标记:``{流名: 代次}``。早期格式是只有流名的列表,按代次 0 读。"""

    try:
        value = json.loads(row.value) if row is not None and row.value else {}
    except (TypeError, ValueError):
        value = {}
    if isinstance(value, list):
        value = {str(item): 0 for item in value}
    if not isinstance(value, dict):
        return {}
    marks: dict[str, int] = {}
    for stream, generation in value.items():
        if str(stream) not in DEPENDENCY_REPLAY_STREAMS:
            continue
        try:
            marks[str(stream)] = int(generation)
        except (TypeError, ValueError):
            marks[str(stream)] = 0
    return marks


def mark_dependency_replay(session: Session) -> None:
    """登记「依赖流待重放」,与触发它的写入同事务:中途失败 / 中断也不会丢。

    每次登记把代次 +1;拉取循环清标记时带上它开始重放时读到的代次,期间若又有新的登记
    (并发的导入入口),代次对不上就不清,留给下一轮(检视 R1 #8)。
    """

    row = session.get(AppSettingRecord, DEPENDENCY_REPLAY_KEY)
    generation = max(_dependency_replay_marks(row).values(), default=0) + 1
    value = json.dumps({stream: generation for stream in sorted(DEPENDENCY_REPLAY_STREAMS)})
    if row is None:
        row = AppSettingRecord(key=DEPENDENCY_REPLAY_KEY, value=value)
    else:
        row.value = value
    session.add(row)


def dependency_replay_marks(engine: Engine) -> dict[str, int]:
    with Session(engine) as session:
        return _dependency_replay_marks(session.get(AppSettingRecord, DEPENDENCY_REPLAY_KEY))


def pending_dependency_replay(engine: Engine) -> set[str]:
    return set(dependency_replay_marks(engine))


def clear_dependency_replay(engine: Engine, stream: str, generation: Optional[int] = None) -> None:
    """某条依赖流整流重放完成后清掉它的标记(流完成才清,失败的那一轮保留)。

    ``generation`` 是这次重放开始时读到的代次;给了就只在代次没变时清。
    """

    with Session(engine) as session:
        acquire_write_gate(session)  # 与并发的登记串行:读到的就是最新代次
        row = session.get(AppSettingRecord, DEPENDENCY_REPLAY_KEY)
        marks = _dependency_replay_marks(row)
        if row is None or stream not in marks:
            return
        if generation is not None and marks[stream] != generation:
            return
        del marks[stream]
        if marks:
            row.value = json.dumps(marks, sort_keys=True)
            session.add(row)
        else:
            session.delete(row)
        session.commit()


def _event_needs_link_repair(
    session: Session,
    item: dict[str, Any],
    authority_id: str,
) -> bool:
    """issue #366 R1-2:同 revision 重放时,若远端事件携带 story_id / follows_event_id 而本地记录因旧端跨页到达曾被置空,允许进入补链修复。"""
    if item.get("operation", "upsert") != "upsert":
        return False
    payload = item.get("payload")
    if not isinstance(payload, dict):
        return False
    event_data = payload.get("event")
    if not isinstance(event_data, dict) or event_data.get("status") == "merged":
        return False
    want_story = event_data.get("story_id") is not None
    want_follows = event_data.get("follows_event_id") is not None
    if not want_story and not want_follows:
        return False
    try:
        eid = int(item["identity"])
    except (TypeError, ValueError):
        return False
    record = session.get(EventRecord, eid)
    if record is None or record.authority_id != authority_id or record.status == "merged":
        return False
    return (want_story and record.story_id is None) or (want_follows and record.follows_event_id is None)


def _accepted_remote_rows(
    session: Session,
    stream: str,
    rows: list[dict[str, Any]],
    authority_id: str,
) -> list[dict[str, Any]]:
    accepted: list[dict[str, Any]] = []
    for item in rows:
        identity = str(item["identity"])
        revision = _canonical_revision(item["revision"], field="remote revision")
        state = session.get(ArchiveSyncEntityStateRecord, (stream, identity))
        if (
            state is not None
            and state.authority_id
            and state.authority_id != authority_id
        ):
            raise SyncV2Error(f"{stream} {identity} belongs to another authority")
        if (
            state is not None
            and state.authority_id == authority_id
            and int(state.revision) >= revision
        ):
            if (
                stream == "events"
                and int(state.revision) == revision
                and _event_needs_link_repair(session, item, authority_id)
            ):
                accepted.append(item)
            continue
        accepted.append(item)
    return accepted


def _save_remote_entity_states(
    session: Session,
    stream: str,
    rows: list[dict[str, Any]],
    authority_id: str,
    *,
    skipped: Optional[set[str]] = None,
) -> None:
    """给成功应用的行记账:接收修订(上游的)+ 导出修订(本机时钟)。

    因本机版本而跳过的行不记:否则会把本机行的导出状态盖成远端的(甚至盖成 tombstone)。
    目标本来就不存在的 tombstone 算成功应用,照常记账,这样删除能继续往下游转发。
    一页共用一个本机时钟值,导出按 ``(local_revision, identity)`` 分页。
    """

    skipped = skipped or set()
    saved = [item for item in rows if str(item["identity"]) not in skipped]
    if not saved:
        return
    # 先把本页的业务写入落到连接上(触发器给本机行记的状态随之写好),再推进时钟、落远端记账。
    session.flush()
    connection = session.connection()
    connection.exec_driver_sql(
        "UPDATE archive_sync_clock SET revision = revision + 1 WHERE id = 1"
    )
    local_revision = int(
        connection.exec_driver_sql(
            "SELECT revision FROM archive_sync_clock WHERE id = 1"
        ).scalar()
        or 0
    )
    now = _now_iso()
    for item in saved:
        identity = str(item["identity"])
        state = session.get(ArchiveSyncEntityStateRecord, (stream, identity))
        if state is None:
            state = ArchiveSyncEntityStateRecord(stream=stream, identity=identity)
        else:
            # 触发器可能刚改过这一行(本机行状态),ORM 身份映射里的是旧值。
            session.refresh(state)
        state.authority_id = authority_id
        state.revision = _canonical_revision(item["revision"], field="remote revision")
        state.local_revision = local_revision
        state.operation = str(item.get("operation") or "upsert")
        state.updated_at = now
        session.add(state)


def _require_podcast_publication_authority(
    publication: PodcastTextPublicationRecord,
    authority_id: str,
) -> None:
    """Reject implicit takeover of a stable Podcast publication slot."""

    if publication.authority_id == authority_id:
        return
    existing = publication.authority_id or "<local>"
    raise SyncV2Error(
        f"podcast_texts {publication.identity} authority mismatch: "
        f"existing {existing!r}, incoming {authority_id!r}; "
        "refusing implicit authority takeover"
    )


def _apply_tombstones(
    session: Session,
    stream: str,
    rows: list[dict[str, Any]],
    authority_id: str,
    outcome: Optional[_PageOutcome] = None,
) -> int:
    """应用删除标记:只动「当前版本由该上游写入」的行;本机版本不动、也不记账。

    目标本来就不存在的删除标记算成功应用(调用方照常记账,删除才能继续往下游转发)。
    """

    outcome = outcome or _PageOutcome()
    deleted = 0
    for item in rows:
        if item.get("operation") != "tombstone":
            continue
        identity = str(item["identity"])
        if stream == "sources":
            record = session.get(SourceConfigRecord, identity)
            if record is None:
                continue
            if (record.owner_username or "").strip() or (
                (record.collection_authority_id or "").strip()
                and record.collection_authority_id != authority_id
            ):
                # 读者自定源 / 另一上游的源:不归这条删除标记管。
                outcome.skipped.add(identity)
                continue
            if source_in_local_use(session, record, outcome):
                # 本机在用:上游删了它不影响本机继续采;只摘掉「上游也有」的簿记。
                record.collection_authority_id = ""
                session.add(record)
                outcome.skipped.add(identity)
                continue
            source_state = session.get(SourceStateRecord, identity)
            if source_state is not None and source_state.authority_id == authority_id:
                session.delete(source_state)
            has_articles = session.exec(
                select(ArticleRecord.id).where(ArticleRecord.source_id == identity).limit(1)
            ).first() is not None
            if has_articles:
                # 被文章引用的源不物理删,保留身份并退役(与 issue #262 一致)。
                if not record.retired_at:
                    record.retired_at = _now_iso()
                    record.updated_at = record.retired_at
                    session.add(record)
            else:
                session.delete(record)
            deleted += 1
        elif stream == "articles":
            record = session.get(ArticleRecord, identity)
            if record is None:
                continue
            if record.analysis_authority_id == authority_id:
                session.delete(record)
                deleted += 1
            else:
                outcome.skipped.add(identity)
        elif stream == "analyses":
            record = session.get(ArticleAnalysisRecord, identity)
            article = session.get(ArticleRecord, identity)
            # 文章的当前版本由该上游写入时,上游说「这篇没有有效分析」就以它为准:连同接管时留下的
            # 本机旧分析(无印记、已被置为待定)一起撤掉。文章是本机版本则不动本机的分析。
            upstream_article = bool(
                article is not None and article.analysis_authority_id == authority_id
            )
            if record is not None and not upstream_article and record.authority_id != authority_id:
                outcome.skipped.add(identity)
            if record is not None and (
                record.authority_id == authority_id
                or (upstream_article and not (record.authority_id or "").strip())
            ):
                session.exec(
                    delete(ArticleTagAssignmentRecord).where(
                    ArticleTagAssignmentRecord.article_id == identity,
                    ArticleTagAssignmentRecord.assignment_source == "llm",
                    )
                )
                session.delete(record)
                deleted += 1
        elif stream == "source_states":
            record = session.get(SourceStateRecord, identity)
            if record is None:
                continue
            if record.authority_id == authority_id:
                session.delete(record)
                deleted += 1
            else:
                outcome.skipped.add(identity)
        elif stream == "podcast_texts":
            record = session.get(PodcastTextPublicationRecord, identity)
            if record is not None and not (record.authority_id or "").strip():
                # 槽位是本机自己的产物:上游撤稿不动它。
                outcome.skipped.add(identity)
                continue
            if record is not None:
                _require_podcast_publication_authority(record, authority_id)
                if record.kind == "narration_script_zh":
                    withdraw_digest_audio_for_script_change(
                        session,
                        episode_id=record.episode_id,
                        current_artifact_id=None,
                    )
                record.status = "unpublished"
                record.unpublished_at = _now_iso()
                record.updated_at = record.unpublished_at
                session.add(record)
                deleted += 1
        elif stream == "podcast_audio":
            record = session.get(PodcastArtifactRecord, identity)
            if record is not None and not (record.authority_id or "").strip():
                outcome.skipped.add(identity)
                continue
            if record is not None:
                if record.authority_id != authority_id:
                    raise SyncV2Error(
                        f"podcast audio {identity} belongs to another authority"
                    )
                if record.status != "withdrawn":
                    record.status = "withdrawn"
                    record.withdrawn_at = _now_iso()
                    record.updated_at = record.withdrawn_at
                    session.add(record)
                    deleted += 1
        elif stream == "events":
            eid = _canonical_event_id(identity, field="event identity")
            record = session.get(EventRecord, eid)
            if record is not None:
                if record.authority_id != authority_id:
                    # 与 upsert 同一姿态(检视 R1 #8):撞上本地 / 第三 authority 的事件就整页回滚,
                    # 不能一边留着本地事件、一边把它的同步状态盖成远端 tombstone。
                    owner = record.authority_id or "<local>"
                    raise SyncV2Error(
                        f"event {identity} belongs to another authority: "
                        f"existing {owner!r}, incoming {authority_id!r}"
                    )
                # 运行期连接 PRAGMA foreign_keys=ON:成员、重定向、待补账与本地榜单快照行随事件级联删除。
                session.delete(record)
                deleted += 1
            _drop_pending_event_link(session, authority_id, eid)
        else:
            raise SyncV2Error(f"{stream} does not support tombstones")
    return deleted


def _supersede_local_analysis(
    session: Session,
    article_id: str,
    *,
    now: str,
    preserve_result: bool,
    authority_id: str,
) -> None:
    record = session.get(ArticleAnalysisRecord, article_id)
    if record is None or (record.authority_id and record.authority_id != authority_id):
        return
    session.exec(
        update(ArticleAnalysisAttemptRecord)
        .where(
            ArticleAnalysisAttemptRecord.article_id == article_id,
            ArticleAnalysisAttemptRecord.status == "running",
        )
        .values(status="skipped", ended_at=now, error="superseded by remote authority")
    )
    record.status = "pending"
    if not preserve_result:
        session.exec(
            delete(ArticleTagAssignmentRecord).where(
                ArticleTagAssignmentRecord.article_id == article_id,
                ArticleTagAssignmentRecord.assignment_source == "llm",
            )
        )
        record.tagging_status = "pending"
        record.quality_score = None
        record.podcast_initial_score = None
        record.podcast_final_score = None
        record.dimension_scores_json = "{}"
        record.analysis_basis = ""
        record.analysis_input_hash = ""
        record.transcript_artifact_id = None
        record.analysis_diagnostics_json = "{}"
        record.score_reason = ""
        record.content_kind = None
        record.content_value = None
        record.content_value_reason = ""
        record.content_value_version = ""
        record.summary = ""
        record.content_genre = None
        record.content_features_json = "[]"
        record.entities_json = "[]"
        record.display_tags_json = "[]"
        record.primary_tag_id = None
        record.analyzed_at = None
        record.tagged_at = None
    record.started_at = None
    record.next_attempt_at = None
    record.lease_owner = None
    record.lease_expires_at = None
    record.pending_scope = ""
    record.last_error = None
    record.updated_at = now
    session.add(record)


# 同步不覆盖的源字段(issue #263)。分析开关是本机的普通开关:同步建行时默认关,之后不碰;
# 抓取间隔同为本机运行参数。is_active 不在此列——它是个人早报范围与 readiness 的目录字段。
_NODE_LOCAL_SOURCE_FIELDS = frozenset({"ai_analysis_enabled", "fetch_interval_minutes"})
# 本机在用的源另外不接受上游的停用与退役。
_IN_USE_PROTECTED_SOURCE_FIELDS = frozenset({"is_active", "retired_at"})


def _apply_sources(
    session: Session,
    rows: list[dict[str, Any]],
    authority_id: str,
    outcome: Optional[_PageOutcome] = None,
) -> tuple[int, int]:
    """按身份合并源:没有就建(分析默认关、不带采集绑定),已有只更新目录字段。

    源上的 ``collection_authority_id`` 只是簿记(「这个源上游也有」),不再表示接管:不改写
    同源文章、不删本机源状态、不清空本机的采集绑定。
    """

    outcome = outcome or _PageOutcome()
    inserted = updated = 0
    for item in rows:
        data = item["payload"]
        source_id = str(data.get("source_id") or "")
        if not source_id or not _public_source(source_id):
            raise SyncV2Error("invalid platform source")
        existing = session.get(SourceConfigRecord, source_id)
        creating = existing is None
        protected: frozenset[str] = frozenset()
        if creating:
            existing = SourceConfigRecord(
                source_id=source_id,
                name=str(data.get("name") or source_id),
                source_type=str(data.get("source_type") or "rss"),
                owner_username="",
                collection_authority_id=authority_id,
                # 同步建出来的源默认关分析;采集靠采集任务点名,同步不会把它编入任何任务。
                ai_analysis_enabled=False,
                fetcher_id="",
                params_json="{}",
                created_at=str(data.get("created_at") or _now_iso()),
                updated_at=str(data.get("updated_at") or _now_iso()),
            )
            inserted += 1
        else:
            if (existing.owner_username or "").strip():
                raise SyncV2Error(
                    f"source {source_id} collides with a local custom source"
                )
            if (
                existing.collection_authority_id
                and existing.collection_authority_id != authority_id
            ):
                raise SyncV2Error(f"source {source_id} belongs to another authority")
            if source_in_local_use(session, existing, outcome):
                protected = _IN_USE_PROTECTED_SOURCE_FIELDS
            elif not (existing.collection_authority_id or "").strip():
                # 上游印记第一次落到一个本机没在用的源上(典型:新节点启动对账先建了预设行,随后
                # 才接入上游):与同步建出来的源同一口径,分析默认关。之后的同步不再碰这个开关。
                existing.ai_analysis_enabled = False
            updated += 1
        for field in _SOURCE_FIELDS:
            if (
                field == "source_id"
                or field not in data
                or field in protected
                or (field in _NODE_LOCAL_SOURCE_FIELDS and not creating)
                or (field == "ai_analysis_enabled")
            ):
                continue
            setattr(existing, field, data[field])
        # source-catalog-v1 投影带来的源目录字段(issue #262 R1c);legacy 载荷里没有,保持不动。
        for field in _CATALOG_SOURCE_FIELDS:
            if field in data and field not in protected:
                value = data[field]
                if field == "daily":
                    value = bool(value)
                elif field == "retired_at":
                    value = str(value) if value else None
                else:
                    value = str(value or "")
                setattr(existing, field, value)
        if "admission_status" not in data and "category" in data:
            # 旧版生产者只发 category(issue #178 前):按它推导准入状态,混部期间观察期不丢
            existing.admission_status = (
                "incubating" if data.get("category") == _LEGACY_INCUBATING else "admitted"
            )
        existing.collection_authority_id = authority_id
        session.add(existing)
    return inserted, updated


def _apply_taxonomy(
    session: Session,
    rows: list[dict[str, Any]],
    *,
    replace_missing: bool,
) -> tuple[int, int]:
    inserted = updated = 0
    incoming_names: dict[tuple[str, str], str] = {}
    incoming_external_keys: dict[str, str] = {}
    incoming_aliases: dict[tuple[str, str], str] = {}
    for item in rows:
        data = item["payload"]
        code = str(data.get("code") or "")
        kind = str(data.get("kind") or "")
        normalized_name = str(data.get("normalized_name") or "")
        if not code:
            raise SyncV2Error("taxonomy tag missing code")
        name_key = (kind, normalized_name)
        previous = incoming_names.setdefault(name_key, code)
        if previous != code:
            raise SyncV2Error(
                f"taxonomy normalized_name is duplicated by {previous} and {code}"
            )
        external_key = str(data.get("external_key") or "")
        if kind == "entity" and external_key:
            previous = incoming_external_keys.setdefault(external_key, code)
            if previous != code:
                raise SyncV2Error(
                    f"taxonomy external_key is duplicated by {previous} and {code}"
                )
        for alias in data.get("aliases") or []:
            alias_key = (
                str(alias.get("kind") or kind),
                str(alias.get("normalized_alias") or ""),
            )
            previous = incoming_aliases.setdefault(alias_key, code)
            if previous != code:
                raise SyncV2Error(
                    f"taxonomy alias is duplicated by {previous} and {code}"
                )

    # Neutralize unique authority-owned fields before applying a full snapshot.
    # This allows legal A<->B swaps and lets a new authority code supersede a
    # retained local/deprecated row without transient UNIQUE violations.
    existing_rows = session.exec(select(CmsTagRecord)).all()
    incoming_codes = {str(item["payload"]["code"]) for item in rows}
    for existing in existing_rows:
        conflicts = (
            existing.code in incoming_codes
            or (existing.kind, existing.normalized_name) in incoming_names
            or (
                existing.kind == "entity"
                and bool(existing.external_key)
                and str(existing.external_key) in incoming_external_keys
            )
        )
        if conflicts:
            existing.normalized_name = (
                f"__archive_sync_pending_{existing.id}_{existing.code}"
            )
            existing.external_key = None
            session.add(existing)
    session.flush()

    by_code: dict[str, CmsTagRecord] = {}
    for item in rows:
        data = item["payload"]
        code = str(data.get("code") or "")
        row = session.exec(
            select(CmsTagRecord).where(CmsTagRecord.code == code)
        ).first()
        if row is None:
            row = CmsTagRecord(
                code=code,
                kind=str(data["kind"]),
                name_zh=str(data.get("name_zh") or ""),
                name_en=str(data.get("name_en") or ""),
                normalized_name=str(data["normalized_name"]),
                created_at=str(data.get("created_at") or _now_iso()),
                updated_at=str(data.get("updated_at") or _now_iso()),
            )
            session.add(row)
            session.flush()
            inserted += 1
        else:
            updated += 1
        for field in (
            "kind",
            "name_zh",
            "name_en",
            "normalized_name",
            "description",
            "prompt_description",
            "status",
            "entity_type",
            "external_key",
            "user_selectable",
            "filterable",
            "recommendable",
            "activation_mode",
            "taxonomy_version",
            "updated_at",
        ):
            if field in data:
                setattr(row, field, data[field])
        by_code[code] = row
        session.add(row)
    session.flush()
    incoming_codes = set(by_code)
    for item in rows:
        data = item["payload"]
        for reference_field in ("parent_code", "replacement_code"):
            reference = str(data.get(reference_field) or "")
            if reference and reference not in incoming_codes:
                raise SyncV2Error(
                    f"taxonomy {data['code']} references missing {reference_field}: {reference}"
                )
    if replace_missing:
        # A changed/full authority snapshot replaces the active catalog. Preserve
        # absent rows for FK/manual-history integrity, but retire them. A same-
        # version incremental no-op has zero rows and must never retire anything.
        stale_query = select(CmsTagRecord)
        if incoming_codes:
            stale_query = stale_query.where(~CmsTagRecord.code.in_(incoming_codes))
        for stale in session.exec(stale_query).all():
            if (
                stale.status != "deprecated"
                or stale.user_selectable
                or stale.filterable
                or stale.recommendable
            ):
                stale.status = "deprecated"
                stale.user_selectable = False
                stale.filterable = False
                stale.recommendable = False
                session.add(stale)
                updated += 1
    incoming_tag_ids = [int(row.id or 0) for row in by_code.values()]
    if incoming_tag_ids:
        session.exec(
            delete(CmsTagAliasRecord).where(
            CmsTagAliasRecord.tag_id.in_(incoming_tag_ids)
            )
        )
    alias_conflicts = [
        and_(
            CmsTagAliasRecord.kind == kind,
            CmsTagAliasRecord.normalized_alias == normalized_alias,
        )
        for kind, normalized_alias in incoming_aliases
    ]
    if alias_conflicts:
        session.exec(delete(CmsTagAliasRecord).where(or_(*alias_conflicts)))

    # Atomic full snapshot: references and aliases can now resolve by stable code.
    for item in rows:
        data = item["payload"]
        row = by_code[str(data["code"])]
        row.parent_id = (
            by_code.get(str(data.get("parent_code") or ""), None).id
            if data.get("parent_code")
            else None
        )
        row.replacement_id = (
            by_code.get(str(data.get("replacement_code") or ""), None).id
            if data.get("replacement_code")
            else None
        )
        for alias in data.get("aliases") or []:
            session.add(CmsTagAliasRecord(tag_id=int(row.id or 0), **alias))
        session.add(row)
    return inserted, updated


def _taxonomy_snapshot_digest(
    manifest: dict[str, Any],
    rows: list[dict[str, Any]],
) -> str:
    """Stable semantic digest used to distinguish replay from same-revision rewrite."""

    return checksum(
        {
        "authority_id": str(manifest["authority_id"]),
        "snapshot": str(manifest["snapshot"]),
        "taxonomy_version": int(manifest["taxonomy_version"]),
        "full_snapshot": bool(manifest["full_snapshot"]),
        "rows": [
            {
                "revision": str(item["revision"]),
                "identity": str(item["identity"]),
                "checksum": str(item["checksum"]),
            }
            for item in rows
        ],
        }
    )


def _taxonomy_import_is_newer(
    session: Session,
    manifest: dict[str, Any],
    rows: list[dict[str, Any]],
) -> bool:
    """Fence an authority against out-of-order or rewritten taxonomy snapshots."""

    authority_id = str(manifest["authority_id"])
    incoming_revision = int(manifest["snapshot"])
    incoming_version = int(manifest["taxonomy_version"])
    full_snapshot = bool(manifest["full_snapshot"])
    authority_row = session.get(AppSettingRecord, TAXONOMY_AUTHORITY_ID_KEY)
    if (
        authority_row is not None
        and authority_row.value
        and authority_row.value != authority_id
    ):
        raise SyncV2Error("taxonomy belongs to another authority")
    if authority_row is None or not authority_row.value:
        if not full_snapshot:
            raise SyncV2Error(
                "initial taxonomy authority handoff requires a full snapshot"
            )
        return True

    revision_row = session.get(AppSettingRecord, TAXONOMY_SYNC_REVISION_KEY)
    try:
        current_revision = int(revision_row.value) if revision_row is not None else -1
    except (TypeError, ValueError) as exc:
        raise SyncV2Error("stored taxonomy authority revision is invalid") from exc
    active_version = session.exec(
        select(TaxonomyVersionRecord.version).where(
            TaxonomyVersionRecord.status == "active"
        )
    ).first()
    current_version = int(active_version or 0)
    if incoming_revision < current_revision:
        raise SyncV2Error("taxonomy snapshot revision would move authority backwards")
    if incoming_version < current_version:
        raise SyncV2Error("taxonomy_version would move authority backwards")
    if incoming_revision > current_revision:
        if not full_snapshot:
            raise SyncV2Error("new taxonomy revision requires a full snapshot")
        return True

    # Equal authority revision is not a last-write-wins update. A producer's
    # ordinary `since=<revision>` response is a verified empty no-op; a full
    # replay must have the exact semantic digest saved with the first import.
    if incoming_version != current_version:
        raise SyncV2Error("equal taxonomy revision has inconsistent taxonomy_version")
    if not full_snapshot:
        if rows:
            raise SyncV2Error("equal taxonomy no-op unexpectedly contains rows")
        return False
    digest_row = session.get(AppSettingRecord, TAXONOMY_SNAPSHOT_DIGEST_KEY)
    incoming_digest = _taxonomy_snapshot_digest(manifest, rows)
    if digest_row is None or digest_row.value != incoming_digest:
        raise SyncV2Error("equal taxonomy revision does not match the applied snapshot")
    return False


# 产生节点的本地整数关联:原样照抄会和本机恢复采集后的运行串号(方案检视 R1 #13)。
_NODE_LOCAL_ARTICLE_FIELDS = ("fetch_run_id", "job_id", "job_run_id", "source_group_id")


def _apply_articles(
    session: Session,
    rows: list[dict[str, Any]],
    authority_id: str,
    outcome: Optional[_PageOutcome] = None,
) -> tuple[int, int]:
    """按 id 合并文章:修订号新者胜。

    库里没有 → 写入并盖印记;库里是该上游写入的版本 → 更新;库里是本机写入的版本(无印记)→
    本机的 ``archive_updated_at`` 严格新于来者才保留本机版本(跳过且不记账),否则由来者接管。
    """

    from api.routers.archive_sync import build_import_article_record
    from services.translation_sync import preserve_local_translations

    outcome = outcome or _PageOutcome()
    inserted = updated = 0
    for item in rows:
        incoming = build_import_article_record(item["payload"])
        if not _public_source(incoming.source_id):
            raise SyncV2Error(
                "custom RSS cannot enter external-to-internal article stream"
            )
        for field in _NODE_LOCAL_ARTICLE_FIELDS:
            setattr(incoming, field, None)
        source = session.get(SourceConfigRecord, incoming.source_id)
        # The sources stream is authoritative and runs first. Historical
        # Articles may legitimately outlive a physically deleted Source config,
        # so dependent streams must not synthesize a placeholder and resurrect it.
        if source is not None and (source.owner_username or "").strip():
            raise SyncV2Error(
                f"source {incoming.source_id} collides with a local custom source"
            )
        elif (
            source is not None
            and source.collection_authority_id
            and source.collection_authority_id != authority_id
        ):
            raise SyncV2Error(
                f"source {incoming.source_id} belongs to another authority"
            )
        elif source is not None and not source.collection_authority_id:
            # 簿记:这个源上游也有(个人早报的 readiness 据此等上游的源状态)。不动本机源状态。
            source.collection_authority_id = authority_id
            session.add(source)

        existing = session.get(ArticleRecord, incoming.id)
        if existing is None:
            incoming.analysis_authority_id = authority_id
            session.add(incoming)
            inserted += 1
            continue
        if (
            existing.analysis_authority_id
            and existing.analysis_authority_id != authority_id
        ):
            raise SyncV2Error(f"article {incoming.id} belongs to another authority")
        taking_authority = not bool(existing.analysis_authority_id)
        if taking_authority and revision_newer(
            existing.archive_updated_at, incoming.archive_updated_at
        ):
            # 本机版本严格更新:保留本机版本(修订号新者胜)。相等时上游胜。
            outcome.skipped.add(str(incoming.id))
            continue
        incoming.extensions_json = preserve_local_translations(existing, incoming, authority_id)
        previous_content_hash = compute_content_hash(existing)
        existing.analysis_authority_id = authority_id
        for field in (
            "title",
            "content_type",
            "source_id",
            "source_url",
            "publish_date",
            "fetched_date",
            "archive_updated_at",
            "fetch_run_id",
            "job_id",
            "job_run_id",
            "source_group_id",
            "run_scope",
            "has_content",
            "content",
            "extensions_json",
        ):
            setattr(existing, field, getattr(incoming, field))
        content_unchanged = previous_content_hash == compute_content_hash(existing)
        if taking_authority or not content_unchanged:
            _supersede_local_analysis(
                session,
                existing.id,
                now=_now_iso(),
                preserve_result=content_unchanged,
                authority_id=authority_id,
            )
        if taking_authority:
            outcome.taken_over += 1
        session.add(existing)
        updated += 1
    if outcome.taken_over:
        # 被接管的文章此前让依赖流的行被跳过且没有记账:登记整流重放,和接管同一事务。
        mark_dependency_replay(session)
    return inserted, updated


def _apply_analyses(
    session: Session,
    rows: list[dict[str, Any]],
    authority_id: str,
    outcome: Optional[_PageOutcome] = None,
) -> tuple[int, int]:
    outcome = outcome or _PageOutcome()
    inserted = updated = 0
    for item in rows:
        data = item["payload"]
        article_id = str(data.get("article_id") or "")
        article = session.get(ArticleRecord, article_id)
        if article is None or not (article.analysis_authority_id or "").strip():
            # 文章不在(本机删过),或文章是本机版本:上游的分析不适用,跳过且不记账。
            # 文章之后被接管时由依赖流重放补回。
            outcome.skipped.add(str(item["identity"]))
            continue
        if article.analysis_authority_id != authority_id:
            raise SyncV2Error(f"analysis authority mismatch: {article_id}")
        if str(data.get("content_hash") or "") != compute_content_hash(article):
            raise SyncV2Error(f"analysis content_hash mismatch: {article_id}")
        revision = str(item["revision"])
        record = session.get(ArticleAnalysisRecord, article_id)
        if record and record.authority_id and record.authority_id != authority_id:
            raise SyncV2Error(f"analysis {article_id} belongs to another authority")
        if record is None:
            record = ArticleAnalysisRecord(
                article_id=article_id,
                created_at=str(data.get("created_at") or _now_iso()),
                updated_at=str(data.get("updated_at") or _now_iso()),
            )
            inserted += 1
        else:
            updated += 1
        # New analysis provenance fields are additive within Archive Sync v2.
        # A page from an older producer legitimately omits them; clear receiver
        # state instead of pairing a new score/reason with stale prior metadata.
        for field, default in (
            ("analysis_basis", ""),
            ("analysis_input_hash", ""),
            ("transcript_artifact_id", None),
            ("analysis_diagnostics_json", "{}"),
            ("podcast_initial_score", None),
            ("podcast_final_score", None),
            # 内容价值(issue #178 第二波):旧版生产者的结果不带这几项,接收端置空而不是保留旧值。
            ("content_kind", None),
            ("content_value", None),
            ("content_value_reason", ""),
            ("content_value_version", ""),
        ):
            setattr(record, field, data.get(field, default))
        for field in (
            "status",
            "tagging_status",
            "quality_score",
            "dimension_scores_json",
            "score_reason",
            "summary",
            "content_genre",
            "content_features_json",
            "entities_json",
            "display_tags_json",
            "content_hash",
            "model_name",
            "prompt_version",
            "scoring_version",
            "taxonomy_version",
            "attempt_count",
            "analyzed_at",
            "tagged_at",
            "created_at",
            "updated_at",
        ):
            if field in data:
                setattr(record, field, data[field])
        record.authority_id = authority_id
        record.authority_revision = revision
        record.started_at = None
        record.next_attempt_at = None
        record.lease_owner = None
        record.lease_expires_at = None
        record.pending_scope = ""
        record.last_error = (
            None
            if record.status in {"pending", "running", "succeeded"}
            else str(data.get("last_error") or "")
        )
        session.exec(
            delete(ArticleTagAssignmentRecord).where(
            ArticleTagAssignmentRecord.article_id == article_id,
            ArticleTagAssignmentRecord.assignment_source == "llm",
            )
        )
        has_manual_primary = (
            session.exec(
                select(ArticleTagAssignmentRecord.id)
                .where(
                ArticleTagAssignmentRecord.article_id == article_id,
                ArticleTagAssignmentRecord.assignment_source != "llm",
                ArticleTagAssignmentRecord.is_primary.is_(True),
                )
                .limit(1)
            ).first()
            is not None
        )
        overlay_tag_ids = set(
            session.exec(
            select(ArticleTagAssignmentRecord.tag_id).where(
                ArticleTagAssignmentRecord.article_id == article_id,
                ArticleTagAssignmentRecord.assignment_source != "llm",
            )
            ).all()
        )
        remote_primary_id: Optional[int] = None
        for assignment in data.get("assignments") or []:
            tag = session.exec(
                select(CmsTagRecord).where(CmsTagRecord.code == assignment.get("code"))
            ).first()
            if tag is None or tag.kind != assignment.get("kind"):
                raise SyncV2Error(f"unknown taxonomy code: {assignment.get('code')}")
            if tag.id in overlay_tag_ids:
                continue
            is_primary = bool(assignment.get("is_primary") and not has_manual_primary)
            session.add(
                ArticleTagAssignmentRecord(
                article_id=article_id,
                tag_id=int(tag.id or 0),
                tag_kind=tag.kind,
                is_primary=is_primary,
                relevance=float(assignment.get("relevance") or 0),
                assignment_source="llm",
                prompt_version=str(assignment.get("prompt_version") or ""),
                taxonomy_version=int(assignment.get("taxonomy_version") or 0),
                created_at=str(assignment.get("created_at") or _now_iso()),
                updated_at=str(assignment.get("updated_at") or _now_iso()),
                )
            )
            if is_primary and assignment.get("code") == data.get("primary_tag_code"):
                remote_primary_id = tag.id
        manual_primary = session.exec(
            select(ArticleTagAssignmentRecord).where(
            ArticleTagAssignmentRecord.article_id == article_id,
            ArticleTagAssignmentRecord.assignment_source != "llm",
            ArticleTagAssignmentRecord.is_primary.is_(True),
            )
        ).first()
        record.primary_tag_id = (
            manual_primary.tag_id if manual_primary else remote_primary_id
        )
        session.add(record)
    return inserted, updated


def _apply_media(
    session: Session,
    rows: list[dict[str, Any]],
    authority_id: str,
) -> tuple[int, int]:
    inserted = updated = 0
    for item in rows:
        data = item["payload"]
        key = str(data.get("url_hash") or "")
        if (
            key
            != hashlib.sha256(str(data.get("url") or "").encode("utf-8")).hexdigest()
        ):
            raise SyncV2Error("media url_hash mismatch")
        ext = str(data.get("ext") or "")
        if ext and _SAFE_MEDIA_EXT.fullmatch(ext) is None:
            raise SyncV2Error("media extension is unsafe")
        record = session.get(MediaAssetRecord, key)
        incoming_revision = str(item["revision"])
        if record is None:
            record = MediaAssetRecord(
                url_hash=key,
                url=str(data["url"]),
                status="pending_sync",
                content_hash=str(data.get("content_hash") or "") or None,
                mime=str(data.get("mime") or ""),
                ext=ext,
                size_bytes=int(data.get("size_bytes") or 0),
                sync_authority_id=authority_id,
                sync_authority_revision=incoming_revision,
                created_at=_now_iso(),
                fetched_at=None,
                updated_at=str(data.get("updated_at") or _now_iso()),
            )
            session.add(record)
            inserted += 1
        else:
            if record.sync_authority_id and record.sync_authority_id != authority_id:
                raise SyncV2Error(f"media {key} belongs to another authority")
            incoming_hash = str(data.get("content_hash") or "") or None
            binary_changed = (
                incoming_hash != record.content_hash
                or ext != record.ext
                or int(data.get("size_bytes") or 0) != record.size_bytes
            )
            record.content_hash = incoming_hash
            record.mime = str(data.get("mime") or "")
            record.ext = ext
            record.size_bytes = int(data.get("size_bytes") or 0)
            record.sync_authority_id = authority_id
            record.sync_authority_revision = incoming_revision
            if binary_changed or record.status != "cached":
                record.status = "pending_sync"
                record.fetched_at = None
            record.updated_at = str(
                data.get("updated_at") or record.updated_at or _now_iso()
            )
            session.add(record)
            updated += 1
    return inserted, updated


_PODCAST_TEXT_ARTIFACT_WIRE_FIELDS = (
    "id",
    "episode_id",
    "kind",
    "version",
    "content_hash",
    "inline_text",
    "language",
    "source_artifact_id",
    "source_content_hash",
    "provenance_json",
    "created_at",
)


def _apply_podcast_texts(
    session: Session,
    rows: list[dict[str, Any]],
    authority_id: str,
    *,
    podcast_text_max_bytes: int = DEFAULT_PODCAST_TEXT_ARTIFACT_MAX_BYTES,
    podcast_text_max_chars: int = DEFAULT_PODCAST_TEXT_ARTIFACT_MAX_CHARS,
    outcome: Optional[_PageOutcome] = None,
) -> tuple[int, int]:
    """Install immutable text values and move their authority-owned pointers."""

    outcome = outcome or _PageOutcome()
    inserted = updated = 0
    for item in rows:
        data = item["payload"]
        artifact_data = _validated_podcast_text_payload(
            data,
            max_bytes=podcast_text_max_bytes,
            max_chars=podcast_text_max_chars,
        )
        identity = str(data["identity"])
        episode_id = str(data["episode_id"])
        kind = str(data["kind"])
        artifact_id = str(data["artifact_id"])

        episode = session.get(ArticleRecord, episode_id)
        if episode is None or episode.content_type != "podcast_episode":
            raise SyncV2Error(f"podcast text episode {episode_id} is missing")
        if not (episode.analysis_authority_id or "").strip():
            # 单集是本机版本:上游的文稿不适用,跳过(单集被接管后由依赖流重放补回)。
            outcome.skipped.add(identity)
            continue
        if episode.analysis_authority_id != authority_id:
            raise SyncV2Error(
                f"podcast text episode {episode_id} belongs to another authority"
            )

        publication = session.get(PodcastTextPublicationRecord, identity)
        if publication is not None:
            if not (publication.authority_id or "").strip():
                # 槽位已被本机自己的产物占用:保留本机的。
                outcome.skipped.add(identity)
                continue
            _require_podcast_publication_authority(publication, authority_id)
            if publication.episode_id != episode_id or publication.kind != kind:
                raise SyncV2Error("podcast text publication identity is immutable")

        artifact = session.get(PodcastTextArtifactRecord, artifact_id)
        if artifact is None:
            version_owner = session.exec(
                select(PodcastTextArtifactRecord).where(
                    PodcastTextArtifactRecord.episode_id == episode_id,
                    PodcastTextArtifactRecord.kind == kind,
                    PodcastTextArtifactRecord.version == int(artifact_data["version"]),
                )
            ).first()
            if version_owner is not None and not (version_owner.authority_id or "").strip():
                # (episode, kind, version) 已是本机产物(可能尚未发布):不覆盖,跳过。
                outcome.skipped.add(identity)
                continue
            if version_owner is not None:
                raise SyncV2Error(
                    "podcast text artifact version belongs to another immutable value"
                )
            artifact = PodcastTextArtifactRecord(
                **{
                    field: artifact_data.get(field)
                    for field in _PODCAST_TEXT_ARTIFACT_WIRE_FIELDS
                },
                authority_id=authority_id,
            )
            session.add(artifact)
        else:
            if not (artifact.authority_id or "").strip():
                outcome.skipped.add(identity)
                continue
            if artifact.authority_id != authority_id:
                raise SyncV2Error(
                    f"podcast text artifact {artifact_id} belongs to another authority"
                )
            for field in _PODCAST_TEXT_ARTIFACT_WIRE_FIELDS:
                if getattr(artifact, field) != artifact_data.get(field):
                    raise SyncV2Error(
                        f"podcast text artifact {artifact_id} is immutable"
                    )

        if publication is None:
            publication = PodcastTextPublicationRecord(
                identity=identity,
                episode_id=episode_id,
                kind=kind,
                artifact_id=artifact_id,
                status="published",
                authority_id=authority_id,
                published_at=str(data["published_at"]),
                unpublished_at=None,
                updated_at=str(data["updated_at"]),
            )
            inserted += 1
        else:
            if kind == "narration_script_zh" and (
                publication.artifact_id != artifact_id
                or publication.status != "published"
            ):
                withdraw_digest_audio_for_script_change(
                    session,
                    episode_id=episode_id,
                    current_artifact_id=artifact_id,
                )
            publication.artifact_id = artifact_id
            publication.status = "published"
            publication.published_at = str(data["published_at"])
            publication.unpublished_at = None
            publication.updated_at = str(data["updated_at"])
            updated += 1
        session.add(publication)
    return inserted, updated


_PODCAST_AUDIO_IMMUTABLE_FIELDS = (
    "episode_id",
    "kind",
    "content_hash",
    "mime",
    "ext",
    "size_bytes",
    "duration_seconds",
    "narration_artifact_id",
    "narration_content_hash",
    "created_at",
    "published_at",
)


def _apply_podcast_audio(
    session: Session,
    rows: list[dict[str, Any]],
    authority_id: str,
    outcome: Optional[_PageOutcome] = None,
) -> tuple[int, int]:
    """Install published digest-audio metadata; bytes are installed afterward."""

    outcome = outcome or _PageOutcome()
    inserted = updated = 0
    for item in rows:
        data = _validated_podcast_audio_payload(item["payload"])
        identity = str(item["identity"])
        episode = session.get(ArticleRecord, data["episode_id"])
        narration = session.get(
            PodcastTextArtifactRecord, data["narration_artifact_id"]
        )
        if (
            episode is not None
            and episode.content_type == "podcast_episode"
            and not (episode.analysis_authority_id or "").strip()
        ):
            # 单集是本机版本:上游的音频不适用,跳过;二进制阶段也不为它下载。
            outcome.skipped.add(identity)
            continue
        if (
            episode is None
            or episode.content_type != "podcast_episode"
            or episode.analysis_authority_id != authority_id
        ):
            raise SyncV2Error(
                f"podcast audio episode {data['episode_id']} is missing or belongs to another authority"
            )
        if narration is None or not (narration.authority_id or "").strip():
            # 讲稿没从这个上游装进来(槽位被本机产物占用而被跳过):音频跟着跳过。
            outcome.skipped.add(identity)
            continue
        if (
            narration.authority_id != authority_id
            or narration.episode_id != data["episode_id"]
            or narration.kind != "narration_script_zh"
            or narration.content_hash != data["narration_content_hash"]
        ):
            raise SyncV2Error("podcast audio narration dependency is missing")

        record = session.get(PodcastArtifactRecord, data["id"])
        if record is None:
            record = PodcastArtifactRecord(
                id=data["id"],
                episode_id=data["episode_id"],
                kind="digest_audio_zh",
                content_hash=data["content_hash"],
                mime=data["mime"],
                ext=data["ext"],
                size_bytes=data["size_bytes"],
                duration_seconds=data["duration_seconds"],
                status="ready",
                provenance=f"archive_sync:{str(data.get('provenance') or 'external')[:180]}",
                authority_id=authority_id,
                narration_artifact_id=data["narration_artifact_id"],
                narration_content_hash=data["narration_content_hash"],
                processing_id=None,
                producing_attempt_id=None,
                created_at=data["created_at"],
                updated_at=data["updated_at"],
                published_at=data["published_at"],
                withdrawn_at=None,
            )
            session.add(record)
            inserted += 1
            continue
        if not (record.authority_id or "").strip():
            outcome.skipped.add(identity)
            continue
        if record.authority_id != authority_id:
            raise SyncV2Error(f"podcast audio {record.id} belongs to another authority")
        for field in _PODCAST_AUDIO_IMMUTABLE_FIELDS:
            if getattr(record, field) != data[field]:
                raise SyncV2Error(f"podcast audio {record.id} is immutable")
        if record.status == "withdrawn":
            record.status = "ready"
            record.withdrawn_at = None
            record.updated_at = data["updated_at"]
            session.add(record)
            updated += 1
    return inserted, updated


def _owned_event_id(session: Session, value: Any, authority_id: str) -> Optional[int]:
    """本地存在且归该 authority 的事件 ID;缺失(跨页 / 已删)时返回 None 让链接留空。"""

    if value is None:
        return None
    record = session.get(EventRecord, int(value))
    if record is None or record.authority_id != authority_id:
        return None
    return record.id


def _is_local_public_version(session: Session, article: Optional[ArticleRecord]) -> bool:
    """本机写入的公共文章(无印记、非读者自定源):之后可能被上游的更新版本接管。

    读者自定源下撞了同一 id 的私有文章不算——它和上游的那一篇不是同一篇,永远不会被接管。
    """

    if article is None or (article.analysis_authority_id or "").strip():
        return False
    if not _public_source(article.source_id):
        return False
    source = session.get(SourceConfigRecord, article.source_id)
    return source is None or not (source.owner_username or "").strip()


def acquire_write_gate(session: Session) -> None:
    """对同步时钟做一次空写,在本事务读任何东西之前先取得 SQLite 写锁。

    「读出本机现状 → 比较 → 写入」必须不被别的写事务插进来:同步导入一页、抓取改写一篇已有
    文章、本机事件落库都先过这道门。pysqlite 默认到第一条写语句才开事务,不这样做的话,比较
    用的那次读根本不在事务里(检视 R1 #1)。
    """

    session.connection().exec_driver_sql(
        "UPDATE archive_sync_clock SET revision = revision WHERE id = 1"
    )


def acquire_event_write_gate(session: Session) -> None:
    """事件写事务的共同门禁(本机归并的落库与上游 events 页的导入):取写锁后再做存在性复核。"""

    acquire_write_gate(session)


def local_events_present(session: Session) -> bool:
    return (
        session.exec(
            select(EventRecord.id).where(EventRecord.authority_id == "").limit(1)
        ).first()
        is not None
    )


def remote_events_present(session: Session) -> bool:
    return (
        session.exec(
            select(EventRecord.id).where(EventRecord.authority_id != "").limit(1)
        ).first()
        is not None
    )


_PENDING_EVENT_LINKS_KEY_PREFIX = "archive_sync_v2:pending_event_links:"


def _pending_event_links_key(authority_id: str) -> str:
    return f"{_PENDING_EVENT_LINKS_KEY_PREFIX}{authority_id}"


def _load_pending_event_links(session: Session, authority_id: str) -> dict[str, dict[str, Any]]:
    row = session.get(AppSettingRecord, _pending_event_links_key(authority_id))
    if row is None or not row.value:
        return {}
    parsed = _json_object(row.value, {})
    return {str(k): dict(v) for k, v in parsed.items() if isinstance(v, dict)}


def _save_pending_event_links(
    session: Session,
    authority_id: str,
    pending: Mapping[str, Mapping[str, Any]],
) -> None:
    key = _pending_event_links_key(authority_id)
    row = session.get(AppSettingRecord, key)
    if not pending:
        if row is not None:
            session.delete(row)
        return
    encoded = json.dumps(pending, sort_keys=True, separators=(",", ":"))
    if row is None:
        row = AppSettingRecord(key=key, value=encoded)
    else:
        row.value = encoded
    session.add(row)


def _drop_pending_event_link(session: Session, authority_id: str, event_id: int) -> None:
    pending = _load_pending_event_links(session, authority_id)
    if str(event_id) in pending:
        pending.pop(str(event_id), None)
        _save_pending_event_links(session, authority_id, pending)


def _apply_events(
    session: Session,
    rows: list[dict[str, Any]],
    authority_id: str,
    outcome: Optional[_PageOutcome] = None,
) -> tuple[int, int, int, int]:
    """Upsert whole events: the row first, then its member set, then cross-event links.

    成员的文章本地还没到(文章 revision 越过了本轮快照,下一轮 articles 流才到)→ 成员线值进节点本地
    的 ``event_member_backlog``(``deferred``),每次拉取在 articles 流之后重放补回;文章在本地但不归
    该 authority(例如接收端自己的 ``user_rss_`` 文章撞了同一 ID)→ 跳过并计数(``skipped``),本地
    文章一字不动。事件行与其余成员照常落库;成员列(含 ``assigned_by``)原样照抄生产端。
    story / follows 与重定向的对端事件可能落在同一页稍后的行甚至下一页,所以整页先落事件与
    成员,再补链接;跨页未到的 story / follows 记入节点本地 KV 待补账,对端随后页到达时自动补链并推进导出修订。
    本地同 ID 事件(authority 为空)一律 fail-closed:整页回滚、checkpoint 不前移,交人工处理。
    """

    outcome = outcome or _PageOutcome()
    inserted = updated = skipped = deferred = 0
    now = _now_iso()
    links: list[tuple[int, Any, Any, int, bool]] = []
    redirects: dict[int, tuple[int, str, str]] = {}
    for item in rows:
        data = _validated_event_payload(item["payload"])
        event = data["event"]
        event_id = int(data["id"])
        revision = _canonical_revision(item["revision"], field="remote revision")
        merged = event.get("status") == "merged"
        record = session.get(EventRecord, event_id)
        if record is not None and record.authority_id != authority_id:
            owner = record.authority_id or "<local>"
            raise SyncV2Error(
                f"event {event_id} belongs to another authority: "
                f"existing {owner!r}, incoming {authority_id!r}"
            )
        if record is None:
            record = EventRecord(
                id=event_id,
                first_seen_at=str(event["first_seen_at"]),
                last_member_at=str(event["last_member_at"]),
                created_at=str(event["created_at"]),
                updated_at=str(event["updated_at"]),
            )
            inserted += 1
        else:
            updated += 1
        for field in _EVENT_WIRE_FIELDS:
            if field in {"id", "representative_article_id", "story_id", "follows_event_id"}:
                continue
            setattr(record, field, event[field])
        representative = event.get("representative_article_id")
        representative_article = (
            session.get(ArticleRecord, representative) if representative else None
        )
        record.representative_article_id = (
            representative
            if representative_article is not None
            and representative_article.analysis_authority_id == authority_id
            else None
        )
        if merged:
            # 与导出侧同一姿态:旧事件只剩重定向,本地残留的旧标题 / 代表稿 / 计数一并清空。
            for field, value in _STRIPPED_EVENT_FIELDS.items():
                setattr(record, field, value)
        record.story_id = None
        record.follows_event_id = None
        record.authority_id = authority_id
        session.add(record)
        session.flush()
        session.exec(
            delete(EventMemberRecord).where(EventMemberRecord.event_id == event_id)
        )
        # 这个事件的成员集整体以本页为准:它名下的待补行全部作废(仍在成员里的下面重新入账)。
        session.exec(
            delete(EventMemberBacklogRecord).where(
                EventMemberBacklogRecord.authority_id == authority_id,
                EventMemberBacklogRecord.event_id == event_id,
            )
        )
        session.flush()
        for member in [] if merged else data["members"]:
            article_id = str(member["article_id"])
            pending = session.get(EventMemberBacklogRecord, (authority_id, article_id))
            if pending is not None and int(pending.revision) > revision:
                # 同一篇文章已有更新版本的归属在等文章,本行是旧版本,不能倒退。
                deferred += 1
                continue
            article = session.get(ArticleRecord, article_id)
            if article is None or _is_local_public_version(session, article):
                # 文章还没到,或文章是本机版本:成员先进待补账。事件行本身已记账,整流重放
                # 补不回成员;文章到达 / 被接管后由 replay_event_member_backlog 落成员。
                payload_json = _canonical(
                    {field: member[field] for field in _EVENT_MEMBER_WIRE_FIELDS}
                )
                if pending is None:
                    pending = EventMemberBacklogRecord(
                        authority_id=authority_id,
                        article_id=article_id,
                        event_id=event_id,
                        revision=revision,
                        payload_json=payload_json,
                        first_seen_at=now,
                        attempts=0,
                        updated_at=now,
                    )
                else:
                    pending.event_id = event_id
                    pending.revision = revision
                    pending.payload_json = payload_json
                    pending.updated_at = now
                session.add(pending)
                deferred += 1
                continue
            if article.analysis_authority_id != authority_id:
                skipped += 1
                continue
            if pending is not None:
                session.delete(pending)
            current = session.exec(
                select(EventMemberRecord).where(EventMemberRecord.article_id == article.id)
            ).first()
            if current is not None:
                if _applied_event_revision(session, authority_id, current.event_id) > revision:
                    # 本地已落库的归属来自更新的事件版本,本页是旧版本:不倒退。
                    skipped += 1
                    continue
                # 生产端把这篇文章挪去了别的事件:同一 authority 的文章以较新的版本为准,旧归属让位。
                session.delete(current)
            session.flush()
            session.add(
                EventMemberRecord(
                    event_id=event_id,
                    **{field: member[field] for field in _EVENT_MEMBER_WIRE_FIELDS},
                )
            )
        links.append((event_id, event.get("story_id"), event.get("follows_event_id"), revision, merged))
        for redirect in data.get("redirects_from") or []:
            redirects[int(redirect["old_event_id"])] = (
                event_id,
                str(redirect["reason"]),
                str(redirect["created_at"]),
            )
        merged_into = data.get("merged_into")
        if merged_into:
            redirects[event_id] = (
                int(merged_into["new_event_id"]),
                str(merged_into["reason"]),
                str(merged_into["created_at"]),
            )
    session.flush()
    pending_links = _load_pending_event_links(session, authority_id)
    page_event_ids = {event_id for event_id, *_rest in links}
    for event_id, story_id, follows_event_id, revision, merged in links:
        record = session.get(EventRecord, event_id)
        resolved_story = None if merged else _owned_event_id(session, story_id, authority_id)
        resolved_follows = None if merged else _owned_event_id(session, follows_event_id, authority_id)
        record.story_id = resolved_story
        record.follows_event_id = resolved_follows
        session.add(record)
        key = str(event_id)
        if merged or (
            (story_id is None or resolved_story is not None)
            and (follows_event_id is None or resolved_follows is not None)
        ):
            pending_links.pop(key, None)
        else:
            pending_links[key] = {
                "revision": int(revision),
                "story_id": story_id,
                "follows_event_id": follows_event_id,
            }
    # 跨页补链(issue #366 R1-2):前序页到达的后续事件若有待补 story_id / follows_event_id,在本页对端到达后立即补写并推进下游导出修订
    repaired_other_pages: set[int] = set()
    for child_key in list(pending_links.keys()):
        try:
            child_id = int(child_key)
        except (TypeError, ValueError):
            pending_links.pop(child_key, None)
            continue
        if child_id in page_event_ids:
            continue
        entry = pending_links[child_key]
        child = session.get(EventRecord, child_id)
        if (
            child is None
            or child.authority_id != authority_id
            or child.status == "merged"
            or _applied_event_revision(session, authority_id, child_id) > int(entry.get("revision", -1))
        ):
            pending_links.pop(child_key, None)
            continue
        want_story = entry.get("story_id")
        want_follows = entry.get("follows_event_id")
        changed_child = False
        if want_story is not None and child.story_id is None:
            resolved_story = _owned_event_id(session, want_story, authority_id)
            if resolved_story is not None:
                child.story_id = resolved_story
                changed_child = True
        if want_follows is not None and child.follows_event_id is None:
            resolved_follows = _owned_event_id(session, want_follows, authority_id)
            if resolved_follows is not None:
                child.follows_event_id = resolved_follows
                changed_child = True
        if changed_child:
            session.add(child)
            repaired_other_pages.add(child_id)
        if (want_story is None or child.story_id is not None) and (
            want_follows is None or child.follows_event_id is not None
        ):
            pending_links.pop(child_key, None)
    _save_pending_event_links(session, authority_id, pending_links)
    if repaired_other_pages:
        _republish_synced_events(session, repaired_other_pages)
    for old_id, (new_id, reason, created_at) in redirects.items():
        if (
            _owned_event_id(session, old_id, authority_id) is None
            or _owned_event_id(session, new_id, authority_id) is None
        ):
            continue
        redirect = session.get(EventRedirectRecord, old_id)
        if redirect is None:
            redirect = EventRedirectRecord(
                old_event_id=old_id,
                new_event_id=new_id,
                reason=reason,
                created_at=created_at,
            )
        else:
            redirect.new_event_id = new_id
            redirect.reason = reason
            redirect.created_at = created_at
        session.add(redirect)
    return inserted, updated, skipped, deferred


def _applied_event_revision(session: Session, authority_id: str, event_id: int) -> int:
    """接收端已应用的该事件页行 revision(同一 authority);没有记录按 -1(最旧)算。"""

    state = session.get(ArchiveSyncEntityStateRecord, ("events", str(event_id)))
    if state is None or state.authority_id != authority_id:
        return -1
    return int(state.revision)


def _republish_synced_events(session: Session, event_ids: set[int]) -> None:
    """同步来的事件在本机补上 / 挪走了成员:推进它们的导出修订,下游才会再拿到(检视 R1 #5)。

    成员触发器只给本机事件记账;同步来的事件由导入方记账,补成员发生在导入之后,不推进的话
    已经拉过这个事件的下游永远缺这名成员。接收修订(``revision``)不动。
    """

    if not event_ids:
        return
    session.flush()
    connection = session.connection()
    connection.exec_driver_sql(
        "UPDATE archive_sync_clock SET revision = revision + 1 WHERE id = 1"
    )
    for event_id in sorted(event_ids):
        connection.exec_driver_sql(
            "UPDATE archive_sync_entity_states "
            "SET local_revision = (SELECT revision FROM archive_sync_clock WHERE id = 1) "
            "WHERE stream = 'events' AND identity = ? AND authority_id <> ''",
            (str(event_id),),
        )


def replay_event_member_backlog(
    engine: Engine,
    *,
    now: Optional[str] = None,
    max_age_days: int = 30,
) -> dict[str, int]:
    """Install backlogged event members whose Articles have since arrived.

    接收端每次 v2 拉取在 articles 流应用之后调用。一行 = 同一 authority 下某篇文章最新版本的待补归属:
    文章已到且归该 authority → 落成员、删行,但本地已落库的归属若来自更新的事件版本则不覆盖
    (``superseded``);目标事件已撤回 / 已合并(重定向走了)/ 不归该 authority → 弃行;文章仍缺 →
    ``attempts`` +1,入账超过 ``max_age_days`` 清理。独立事务,不影响任何流 checkpoint。
    """

    import datetime

    stamp = now or _now_iso()
    try:
        cutoff = datetime.datetime.fromisoformat(stamp) - datetime.timedelta(days=max_age_days)
    except ValueError as exc:
        raise SyncV2Error("backlog replay clock must be ISO-8601") from exc
    installed = pending = expired = dropped = superseded = 0
    touched_events: set[int] = set()
    with Session(engine) as session:
        acquire_write_gate(session)
        rows = session.exec(
            select(EventMemberBacklogRecord).order_by(
                EventMemberBacklogRecord.authority_id, EventMemberBacklogRecord.article_id
            )
        ).all()
        for row in rows:
            event = session.get(EventRecord, row.event_id)
            if (
                event is None
                or not event.authority_id
                or event.authority_id != row.authority_id
                or event.status == "merged"
                or session.get(EventRedirectRecord, row.event_id) is not None
            ):
                session.delete(row)
                dropped += 1
                continue
            article = session.get(ArticleRecord, row.article_id)
            if article is None:
                try:
                    seen = datetime.datetime.fromisoformat(row.first_seen_at)
                except ValueError:
                    seen = None
                if seen is None or seen < cutoff:
                    session.delete(row)
                    expired += 1
                else:
                    row.attempts = int(row.attempts or 0) + 1
                    row.updated_at = stamp
                    session.add(row)
                    pending += 1
                continue
            member = _json_object(row.payload_json, {})
            if _is_local_public_version(session, article):
                # 文章在,但还是本机版本:保留等待(之后被接管即可落成员),同样受时限约束。
                try:
                    seen = datetime.datetime.fromisoformat(row.first_seen_at)
                except ValueError:
                    seen = None
                if seen is None or seen < cutoff:
                    session.delete(row)
                    expired += 1
                else:
                    row.attempts = int(row.attempts or 0) + 1
                    row.updated_at = stamp
                    session.add(row)
                    pending += 1
                continue
            if (
                article.analysis_authority_id != row.authority_id
                or str(member.get("article_id") or "") != row.article_id
                or any(field not in member for field in _EVENT_MEMBER_WIRE_FIELDS)
            ):
                session.delete(row)
                dropped += 1
                continue
            current = session.exec(
                select(EventMemberRecord).where(EventMemberRecord.article_id == article.id)
            ).first()
            if current is not None:
                if current.event_id == row.event_id:
                    session.delete(row)
                    dropped += 1
                    continue
                if _applied_event_revision(session, row.authority_id, current.event_id) > int(row.revision):
                    session.delete(row)
                    superseded += 1
                    continue
                touched_events.add(int(current.event_id))
                session.delete(current)
                session.flush()
            session.add(
                EventMemberRecord(
                    event_id=row.event_id,
                    **{field: member[field] for field in _EVENT_MEMBER_WIRE_FIELDS},
                )
            )
            touched_events.add(int(row.event_id))
            session.delete(row)
            installed += 1
        _republish_synced_events(session, touched_events)
        session.commit()
    return {
        "installed": installed,
        "pending": pending,
        "expired": expired,
        "dropped": dropped,
        "superseded": superseded,
    }


def _apply_source_states(
    session: Session,
    rows: list[dict[str, Any]],
    authority_id: str,
    outcome: Optional[_PageOutcome] = None,
) -> tuple[int, int]:
    """Publish producer terminal state only after all data streams completed.

    本机自己跑过这个源(状态行无印记)且严格新于来者 → 保留本机状态、跳过;否则应用并盖印记。
    """

    outcome = outcome or _PageOutcome()
    inserted = updated = 0
    fields = (
        "fetcher_id",
        "content_type",
        "status",
        "last_started_at",
        "last_completed_at",
        "last_success_at",
        "last_failure_at",
        "consecutive_failures",
        "total_runs",
        "success_runs",
        "failed_runs",
        "latest_fetched_count",
        "latest_saved_count",
        "latest_skipped_count",
        "latest_error_type",
        "latest_error_message",
        "updated_at",
    )
    for item in rows:
        data = item["payload"]
        source_id = str(data.get("source_id") or "")
        if not source_id or not _public_source(source_id):
            raise SyncV2Error("invalid platform source state")
        source = session.get(SourceConfigRecord, source_id)
        if source is not None and (source.owner_username or "").strip():
            raise SyncV2Error(f"source {source_id} collides with a local custom source")
        elif (
            source is not None
            and source.collection_authority_id
            and source.collection_authority_id != authority_id
        ):
            raise SyncV2Error(f"source {source_id} belongs to another authority")
        elif source is not None and not source.collection_authority_id:
            # 簿记:这个源上游也有。不动本机的任何配置。
            source.collection_authority_id = authority_id
            session.add(source)
        state = session.get(SourceStateRecord, source_id)
        revision = str(item["revision"])
        if state is not None:
            if state.authority_id and state.authority_id != authority_id:
                raise SyncV2Error(
                    f"source state {source_id} belongs to another authority"
                )
            if not (state.authority_id or "").strip() and revision_newer(
                state.updated_at, data.get("updated_at")
            ):
                # 本机自己跑出来的状态严格更新:保留本机的。
                outcome.skipped.add(str(item["identity"]))
                continue
        creating = state is None
        if creating:
            state = SourceStateRecord(
                source_id=source_id,
                fetcher_id=str(data.get("fetcher_id") or source_id),
                updated_at=str(data.get("updated_at") or _now_iso()),
            )
            inserted += 1
        else:
            updated += 1
        for field in fields:
            if field in data:
                setattr(state, field, data[field])
        state.authority_id = authority_id
        state.authority_revision = revision
        if creating:
            # Cross-database run IDs/cursors are intentionally not meaningful locally.
            # 已有行(本机跑过)的游标与运行 id 留给本机下一次采集,不清。
            state.last_run_id = None
            state.last_cursor_value = ""
            state.last_cursor_date = ""
            state.last_content_id = ""
        session.add(state)
    return inserted, updated


def import_page(
    engine: Engine,
    raw_text: str,
    *,
    expected_stream: Optional[str] = None,
    requested_limit: Optional[int] = None,
    podcast_text_max_bytes: int = DEFAULT_PODCAST_TEXT_ARTIFACT_MAX_BYTES,
    podcast_text_max_chars: int = DEFAULT_PODCAST_TEXT_ARTIFACT_MAX_CHARS,
    podcast_text_page_max_bytes: int = DEFAULT_PODCAST_TEXT_SYNC_PAGE_MAX_BYTES,
    podcast_text_page_max_rows: int = DEFAULT_PODCAST_TEXT_SYNC_PAGE_MAX_ROWS,
) -> dict[str, Any]:
    """Validate then atomically apply one page.  No partial page can commit."""

    manifest, rows = parse_page(
        raw_text,
        expected_stream=expected_stream,
        requested_limit=requested_limit,
        podcast_text_max_bytes=podcast_text_max_bytes,
        podcast_text_max_chars=podcast_text_max_chars,
        podcast_text_page_max_bytes=podcast_text_page_max_bytes,
        podcast_text_page_max_rows=podcast_text_page_max_rows,
    )
    stream = str(manifest["stream"])
    authority_id = str(manifest["authority_id"])
    outcome = _PageOutcome()
    with Session(engine) as session:
        try:
            # 先取写锁再读:本页对本机现状的每一次判断(本机版本是否更新、源是否在用、印记是否
            # 属于该上游)到提交之前都不会被别的写事务改掉。
            acquire_write_gate(session)
            deleted = skipped = deferred = 0
            if stream == "taxonomy":
                apply_taxonomy = _taxonomy_import_is_newer(session, manifest, rows)
                if not apply_taxonomy:
                    inserted = updated = 0
                else:
                    inserted, updated = _apply_taxonomy(
                        session,
                        rows,
                        replace_missing=True,
                    )
                authority_row = session.get(AppSettingRecord, TAXONOMY_AUTHORITY_ID_KEY)
                if authority_row is None:
                    authority_row = AppSettingRecord(
                        key=TAXONOMY_AUTHORITY_ID_KEY,
                        value=authority_id,
                    )
                elif authority_row.value and authority_row.value != authority_id:
                    raise SyncV2Error("taxonomy belongs to another authority")
                else:
                    authority_row.value = authority_id
                session.add(authority_row)
                revision_row = session.get(AppSettingRecord, TAXONOMY_SYNC_REVISION_KEY)
                if revision_row is None:
                    revision_row = AppSettingRecord(
                        key=TAXONOMY_SYNC_REVISION_KEY,
                        value=str(manifest["snapshot"]),
                    )
                else:
                    revision_row.value = str(manifest["snapshot"])
                session.add(revision_row)
                version = int(manifest.get("taxonomy_version") or 0)
                if apply_taxonomy and version:
                    for row in session.exec(select(TaxonomyVersionRecord)).all():
                        row.status = "active" if row.version == version else "retired"
                        session.add(row)
                    if session.get(TaxonomyVersionRecord, version) is None:
                        session.add(
                            TaxonomyVersionRecord(
                            version=version,
                            status="active",
                            change_summary="Archive Sync v2 authority snapshot",
                            activated_by=None,
                            activated_at=_now_iso(),
                            created_at=_now_iso(),
                            )
                        )
                if apply_taxonomy:
                    digest = _taxonomy_snapshot_digest(manifest, rows)
                    digest_row = session.get(
                        AppSettingRecord, TAXONOMY_SNAPSHOT_DIGEST_KEY
                    )
                    if digest_row is None:
                        digest_row = AppSettingRecord(
                            key=TAXONOMY_SNAPSHOT_DIGEST_KEY,
                            value=digest,
                        )
                    else:
                        digest_row.value = digest
                    session.add(digest_row)
            else:
                accepted = _accepted_remote_rows(session, stream, rows, authority_id)
                upserts = [
                    item
                    for item in accepted
                    if item.get("operation", "upsert") == "upsert"
                ]
                tombstones = [
                    item for item in accepted if item.get("operation") == "tombstone"
                ]
                events_page_skipped = False
                if stream == "sources":
                    inserted, updated = _apply_sources(
                        session, upserts, authority_id, outcome
                    )
                elif stream == "articles":
                    inserted, updated = _apply_articles(
                        session, upserts, authority_id, outcome
                    )
                elif stream == "analyses":
                    inserted, updated = _apply_analyses(
                        session, upserts, authority_id, outcome
                    )
                elif stream == "media":
                    inserted, updated = _apply_media(session, upserts, authority_id)
                elif stream == "podcast_texts":
                    inserted, updated = _apply_podcast_texts(
                        session,
                        upserts,
                        authority_id,
                        podcast_text_max_bytes=podcast_text_max_bytes,
                        podcast_text_max_chars=podcast_text_max_chars,
                        outcome=outcome,
                    )
                elif stream == "podcast_audio":
                    inserted, updated = _apply_podcast_audio(
                        session, upserts, authority_id, outcome
                    )
                elif stream == "events":
                    if accepted:
                        # 整页(含删除标记)与本机归并的落库互斥:库里已有本机事件就整页不动。
                        acquire_event_write_gate(session)
                        events_page_skipped = local_events_present(session)
                    if events_page_skipped:
                        outcome.skipped.update(str(item["identity"]) for item in accepted)
                        inserted = updated = deferred = 0
                        skipped = len(accepted)
                    else:
                        inserted, updated, skipped, deferred = _apply_events(
                            session, upserts, authority_id, outcome
                        )
                else:
                    inserted, updated = _apply_source_states(
                        session, upserts, authority_id, outcome
                )
                if not events_page_skipped:
                    deleted = _apply_tombstones(
                        session, stream, tombstones, authority_id, outcome
                    )
                if stream != "events":
                    skipped += len(outcome.skipped)
                _save_remote_entity_states(
                    session, stream, accepted, authority_id, skipped=outcome.skipped
                )
            session.commit()
        except Exception:
            session.rollback()
            raise
    if (
        stream == "taxonomy"
        and bool(manifest.get("full_snapshot"))
        and int(manifest.get("taxonomy_version") or 0) > 0
    ):
        with Session(engine) as session:
            reconcile_synced_taxonomy_candidates(
                session,
                taxonomy_version=int(manifest["taxonomy_version"]),
                authority_revision=str(manifest["snapshot"]),
            )
    return {
        "status": "success",
        "stream": stream,
        "authority_id": authority_id,
        "snapshot": str(manifest.get("snapshot") or ""),
        "next_cursor": str(manifest.get("next_cursor") or ""),
        "complete": bool(manifest.get("complete")),
        "count": len(rows),
        "inserted": inserted,
        "updated": updated,
        "deleted": deleted,
        # skipped:本机版本胜出而没有应用的行(各流);events 流里另含成员文章归另一上游而跳过的成员。
        # deferred:事件成员的文章还没到、或还是本机版本,进 event_member_backlog 等之后补回。
        "skipped": skipped,
        "deferred": deferred,
        # 因本机版本而跳过的身份:二进制阶段不为它们下载文件(方案检视 R1 #4)。
        "skipped_identities": sorted(outcome.skipped),
        "taken_over": outcome.taken_over,
    }


def authority_present_identities(
    engine: Engine,
    stream: str,
    identities: Iterable[str],
) -> list[str]:
    """Confirm which candidate identities this node currently exports.

    口径与导出一致(issue #263):本机持有的公开数据都算在,不问印记。新版本接收端不再发
    presence 请求;端点留给旧版本接收端的整流收尾,口径放开后它不会误删转发来的行。
    """

    if stream not in {"articles", "analyses", "podcast_texts", "podcast_audio", "events"}:
        raise SyncV2Error(
            "presence supports articles/analyses/podcast_texts/podcast_audio/events only"
        )
    requested = list(dict.fromkeys(str(value or "").strip() for value in identities))
    if not requested or any(not value for value in requested) or len(requested) > 1000:
        raise SyncV2Error("presence identities must contain 1..1000 non-empty values")
    with Session(engine) as session:
        if stream == "events":
            wanted: dict[int, str] = {}
            for value in requested:
                try:
                    wanted[_canonical_event_id(value, field="event identity")] = value
                except SyncV2Error:
                    continue
            if not wanted:
                return []
            present_ids = session.exec(
                select(EventRecord.id).where(EventRecord.id.in_(list(wanted)))
            ).all()
            return sorted(wanted[int(value)] for value in present_ids)
        if stream == "podcast_audio":
            return sorted(
                artifact_id
                for artifact_id in requested
                if is_public_podcast_audio_reference(session, artifact_id)
            )
        if stream == "podcast_texts":
            present = session.exec(
                select(PodcastTextPublicationRecord.identity)
                .join(
                    ArticleRecord,
                    ArticleRecord.id == PodcastTextPublicationRecord.episode_id,
                )
                .outerjoin(
                    SourceConfigRecord,
                    SourceConfigRecord.source_id == ArticleRecord.source_id,
                )
                .where(
                    PodcastTextPublicationRecord.identity.in_(requested),
                    PodcastTextPublicationRecord.status == "published",
                    ArticleRecord.content_type == "podcast_episode",
                    ~ArticleRecord.source_id.startswith(
                        _USER_SOURCE_PREFIX, autoescape=True
                    ),
                    or_(
                        SourceConfigRecord.source_id.is_(None),
                        SourceConfigRecord.owner_username == "",
                    ),
                )
            ).all()
            return sorted(str(identity) for identity in present)
        articles = session.exec(
            select(ArticleRecord)
            .outerjoin(
                SourceConfigRecord,
                SourceConfigRecord.source_id == ArticleRecord.source_id,
            )
            .where(
                ArticleRecord.id.in_(requested),
                ~ArticleRecord.source_id.startswith(
                    _USER_SOURCE_PREFIX, autoescape=True
                ),
                or_(
                    SourceConfigRecord.source_id.is_(None),
                    SourceConfigRecord.owner_username == "",
                ),
            )
        ).all()
        present = {row.id for row in articles}
        if stream == "analyses":
            articles_by_id = {row.id: row for row in articles}
            analyses = session.exec(
                select(ArticleAnalysisRecord).where(
                    ArticleAnalysisRecord.article_id.in_(present),
                )
            ).all()
            # Presence must agree with export eligibility, including when a
            # full rebase still has a reader's legacy local analysis to prune.
            present = {
                row.article_id
                for row in analyses
                if row.content_hash
                == compute_content_hash(articles_by_id[row.article_id])
            }
    return sorted(present)


def _binary_target(root: Path, content_hash: str, ext: str) -> Path:
    _validate_sha256(content_hash, field="content_hash")
    if _SAFE_MEDIA_EXT.fullmatch(ext) is None:
        raise SyncV2Error("media extension is unsafe")
    root = root.resolve()
    target = root / content_hash[:2] / f"{content_hash}{ext}"
    if not target.parent.resolve().is_relative_to(root):
        raise SyncV2Error("media target escapes configured root")
    return target


def _verified_local_header(target: Path, size: int, digest: str) -> bytes | None:
    """Read a bounded header while hashing the entire regular file in chunks."""
    try:
        info = target.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            return None
        actual = hashlib.sha256()
        received = 0
        header = b""
        with target.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                if not header:
                    header = chunk[:512]
                received += len(chunk)
                if received > size:
                    return None
                actual.update(chunk)
        if received == size and actual.hexdigest() == digest:
            return header
    except OSError:
        pass
    return None


def _registered_cold_copy(storage, target: Path, digest: str, ext: str,
                          size: int, mime: str) -> bool:
    """A missing working copy must not unpublish an already archived OSS blob.

    This preserves existing availability only; it does not verify or count a
    local reuse. Present but invalid files still require repair before serving.
    """
    if storage is None or not storage.enabled:
        return False
    try:
        target.lstat()
    except FileNotFoundError:
        pass
    except OSError:
        return False
    else:
        return False
    return _cold_copy_state(storage, digest, ext, size, mime) == "valid"


def _atomic_install(target: Path, body: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.part")
    try:
        temporary.write_bytes(body)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _check_binary_declaration(record, declaration, authority_id, *, audio=False):
    if declaration is None:
        return
    fields = _PODCAST_AUDIO_IMMUTABLE_FIELDS if audio else (
        "url_hash", "url", "content_hash", "size_bytes", "mime", "ext",
    )
    for field in fields:
        actual, expected = getattr(record, field), declaration.get(field)
        # Successful image installs normalize MIME/extension without changing the
        # producer revision; a replay still carries its original declaration.
        if field == "mime":
            actual = str(actual).split(";", 1)[0].strip().lower()
            expected = str(expected).split(";", 1)[0].strip().lower()
        elif field == "ext":
            actual, expected = str(actual).lower(), str(expected).lower()
        if actual != expected:
            raise SyncV2Error("binary manifest does not match current record")
    owner = record.authority_id if audio else record.sync_authority_id
    if not authority_id or owner != authority_id:
        raise SyncV2Error("binary belongs to another authority")


def _commit_binary_state(engine, model, expected, values):
    # Identity comparison and publication are one conditional write, including
    # status/authority/version so concurrent withdrawal or handoff cannot lose.
    with Session(engine) as session:
        result = session.exec(update(model).where(
            *(getattr(model, field) == value for field, value in expected.items())
        ).values(**values).execution_options(synchronize_session=False))
        if result.rowcount != 1:
            raise SyncV2Error("binary manifest changed during file verification or object upload")
        session.commit()
        key = expected["url_hash"] if model is MediaAssetRecord else expected["id"]
        record = session.get(model, key)
        session.expunge(record)
        return record


def _install_media_file(
    engine, media_root, url_hash, body, *, max_bytes=20 * 1024 * 1024,
    object_storage=None, declaration=None, authority_id="",
):
    with Session(engine) as session:
        record = session.get(MediaAssetRecord, url_hash)
        if record is not None and record.status == "failed" and record.sync_authority_id:
            # 同一 revision 重放(import 按 revision 跳过、行仍 failed):声明与上次拒收的
            # 字节一致,结论不变,不再重下(issue #264)。
            _check_binary_declaration(record, declaration, authority_id)
            raise SyncV2MediaRejected(record.last_error or "同步媒体此前已拒收")
        if record is None or record.status not in {"pending_sync", "cached"}:
            raise SyncV2Error("media asset was not declared by a v2 manifest")
        _check_binary_declaration(record, declaration, authority_id)
        expected = {field: getattr(record, field) for field in (
            "url_hash", "url", "status", "content_hash", "size_bytes", "ext", "mime",
            "sync_authority_id", "sync_authority_revision", "updated_at",
        )}
    size, digest = expected["size_bytes"], expected["content_hash"]
    if size <= 0 or size > max_bytes:
        raise SyncV2Error("media binary declared size exceeds limit")
    target = _binary_target(media_root, digest, str(expected["ext"]).lower())
    lease = object_storage.pin(digest) if object_storage else nullcontext()
    with lease:
        if body is None:
            header = _verified_local_header(target, size, digest)
            if header is None:
                if expected["status"] == "cached" and _registered_cold_copy(
                    object_storage, target, digest, target.suffix, size, expected["mime"],
                ):
                    return None
                _commit_binary_state(engine, MediaAssetRecord, expected,
                                     {"status": "pending_sync", "fetched_at": None})
                return None
        else:
            if len(body) != size or hashlib.sha256(body).hexdigest() != digest:
                raise SyncV2Error("media binary checksum/size mismatch")
            header = body[:512]
        try:
            mime, ext = validate_synced_image(header, declared_mime=expected["mime"],
                declared_ext=expected["ext"], max_bytes=max_bytes)
        except ValueError as exc:
            if body is None:
                _commit_binary_state(engine, MediaAssetRecord, expected,
                                     {"status": "pending_sync", "fetched_at": None})
                return None
            # 校验和已对上:这就是权威手里的字节,重试永远过不了。记成 failed
            # 并单条跳过,不让一张坏图卡住整条流(issue #264);权威改版会重发。
            _commit_binary_state(engine, MediaAssetRecord, expected, {
                "status": "failed", "fetched_at": None,
                "last_error": f"同步拒收:{exc}"[:500],
            })
            raise SyncV2MediaRejected(str(exc)) from exc
        if body is not None:
            _atomic_install(target, body)
        if object_storage:
            object_storage.persist(target, digest, ext, size, mime)
        return _commit_binary_state(engine, MediaAssetRecord, expected, {
            "status": "cached", "mime": mime, "ext": ext, "fetched_at": _now_iso(),
        })


def reuse_media_file(engine, media_root, url_hash, **kwargs) -> bool:
    """Verify the declared CAS file and finish metadata without a binary GET."""
    return _install_media_file(engine, media_root, url_hash, None, **kwargs) is not None


def install_media_bytes(
    engine: Engine, media_root: Path, url_hash: str, body: bytes, *,
    max_bytes: int = 20 * 1024 * 1024, object_storage=None,
    declaration=None, authority_id="",
) -> MediaAssetRecord:
    """Verify downloaded bytes and atomically replace even a corrupt CAS file."""
    return _install_media_file(engine, media_root, url_hash, body,
        max_bytes=max_bytes, object_storage=object_storage,
        declaration=declaration, authority_id=authority_id)


def is_public_podcast_audio_reference(session: Session, artifact_id: str) -> bool:
    """Return whether one local digest audio is eligible for external export."""

    record = session.get(PodcastArtifactRecord, artifact_id)
    if (
        record is None
        or record.kind != "digest_audio_zh"
        or record.status != "published"
        or not record.published_at
    ):
        return False
    article = session.get(ArticleRecord, record.episode_id)
    if (
        article is None
        or article.content_type != "podcast_episode"
        or not _public_source(article.source_id)
    ):
        return False
    source = session.get(SourceConfigRecord, article.source_id)
    return source is None or not source.owner_username


def _install_podcast_audio_file(
    engine, store, artifact_id, body, *, declaration=None, authority_id="",
):
    with Session(engine) as session:
        record = session.get(PodcastArtifactRecord, artifact_id)
        if (record is None or record.kind != "digest_audio_zh"
                or record.status not in {"ready", "published"} or not record.authority_id):
            raise SyncV2Error("podcast audio was not declared by a v2 manifest")
        _check_binary_declaration(record, declaration, authority_id, audio=True)
        expected = {field: getattr(record, field) for field in (
            "id", *_PODCAST_AUDIO_IMMUTABLE_FIELDS, "status", "authority_id",
            "updated_at", "withdrawn_at",
        )}
    size, digest = expected["size_bytes"], expected["content_hash"]
    if size <= 0 or size > store.max_bytes:
        raise SyncV2Error("podcast audio declared size exceeds limit")
    try:
        target = store.file_path_for_hash(digest, expected["mime"])
    except ValueError as exc:
        raise SyncV2Error(str(exc)) from exc
    if target.suffix != expected["ext"]:
        raise SyncV2Error("podcast audio CAS extension mismatch")
    target = _binary_target(store.root, digest, expected["ext"])
    storage = getattr(store, "object_storage", None)
    with storage.pin(digest) if storage else nullcontext():
        if body is None:
            header = _verified_local_header(target, size, digest)
            if header is None:
                if expected["status"] == "published" and _registered_cold_copy(
                    storage, target, digest, expected["ext"], size, expected["mime"],
                ):
                    return None
                _commit_binary_state(engine, PodcastArtifactRecord, expected, {"status": "ready"})
                return None
        else:
            if len(body) != size or hashlib.sha256(body).hexdigest() != digest:
                raise SyncV2Error("podcast audio binary checksum/size mismatch")
            header = body[:512]
        try:
            mime = store.validate_audio(header, expected["mime"])
        except ValueError as exc:
            if body is None:
                _commit_binary_state(engine, PodcastArtifactRecord, expected, {"status": "ready"})
                return None
            raise SyncV2Error(str(exc)) from exc
        if body is not None:
            _atomic_install(target, body)
        if storage:
            storage.persist(target, digest, expected["ext"], size, mime)
        return _commit_binary_state(engine, PodcastArtifactRecord, expected,
                                    {"status": "published", "withdrawn_at": None})


def reuse_podcast_audio_file(engine, store, artifact_id, **kwargs) -> bool:
    """Verify existing digest audio and publish only after the shared checks."""
    return _install_podcast_audio_file(engine, store, artifact_id, None, **kwargs) is not None


def install_podcast_audio_bytes(
    engine: Engine, store: Any, artifact_id: str, body: bytes, *,
    declaration=None, authority_id="",
) -> PodcastArtifactRecord:
    return _install_podcast_audio_file(engine, store, artifact_id, body,
                                      declaration=declaration, authority_id=authority_id)


def import_candidate_evidence_page(engine: Engine, raw_text: str) -> dict[str, Any]:
    """Accept minimized custom-RSS evidence into review, never auto-activation."""

    manifest, rows = parse_candidate_evidence_page(raw_text)
    authority_id = str(manifest["authority_id"])
    snapshot = str(manifest["snapshot"])
    inserted = skipped = 0
    with Session(engine) as session:
        staging_key = f"{CANDIDATE_STAGING_KEY_PREFIX}{authority_id}"
        staging_row = session.get(AppSettingRecord, staging_key)
        staging = _json_object(staging_row.value, {}) if staging_row else {}
        requested_after = str(manifest["after"])
        if requested_after:
            if (
                not staging
                or str(staging.get("snapshot") or "") != snapshot
                or str(staging.get("next_cursor") or "") != requested_after
            ):
                raise SyncV2Error("candidate evidence staging cursor/snapshot mismatch")
        elif staging and str(staging.get("snapshot") or "") == snapshot:
            # A lost HTTP response may replay the first page of the same snapshot.
            pass
        for item in rows:
            data = item["payload"]
            label = str(data.get("label") or "").strip()
            kind = str(data.get("kind") or "")
            fingerprint = str(data.get("article_fingerprint") or "")
            if (
                not label
                or kind not in {"topic", "industry", "entity"}
                or len(fingerprint) < 16
            ):
                raise SyncV2Error("invalid minimized candidate evidence")
            normalized = normalize_label(label)
            existing = session.exec(
                select(RemoteCandidateEvidenceRecord).where(
                RemoteCandidateEvidenceRecord.authority_id == authority_id,
                RemoteCandidateEvidenceRecord.article_fingerprint == fingerprint,
                RemoteCandidateEvidenceRecord.proposed_kind == kind,
                RemoteCandidateEvidenceRecord.normalized_label == normalized,
                )
            ).first()
            if existing:
                existing.sync_snapshot = snapshot
                session.add(existing)
                skipped += 1
                continue
            candidate = session.exec(
                select(CmsTagCandidateRecord).where(
                CmsTagCandidateRecord.proposed_kind == kind,
                CmsTagCandidateRecord.normalized_label == normalized,
                )
            ).first()
            now = _now_iso()
            if candidate is None:
                candidate = CmsTagCandidateRecord(
                    label=label,
                    normalized_label=normalized,
                    proposed_kind=kind,
                    status="candidate",
                    risk_flags_json='["user_added_source"]',
                    first_seen_at=now,
                    last_seen_at=now,
                    created_at=now,
                    updated_at=now,
                )
                session.add(candidate)
                session.flush()
            else:
                risks = _json_object(candidate.risk_flags_json, [])
                if "user_added_source" not in risks:
                    risks.append("user_added_source")
                    candidate.risk_flags_json = json.dumps(risks, ensure_ascii=False)
                candidate.last_seen_at = now
                candidate.updated_at = now
                session.add(candidate)
            session.add(
                RemoteCandidateEvidenceRecord(
                candidate_id=int(candidate.id or 0),
                authority_id=authority_id,
                article_fingerprint=fingerprint,
                source_provenance=str(data.get("source_provenance") or "")[:200],
                label=label[:200],
                normalized_label=normalized,
                proposed_kind=kind,
                confidence=min(max(float(data.get("confidence") or 0), 0.0), 1.0),
                prompt_version=str(data.get("prompt_version") or "")[:100],
                sync_snapshot=snapshot,
                created_at=now,
                )
            )
            inserted += 1
        if manifest["complete"]:
            stale_candidate_ids = set(
                session.exec(
                select(RemoteCandidateEvidenceRecord.candidate_id).where(
                    RemoteCandidateEvidenceRecord.authority_id == authority_id,
                    RemoteCandidateEvidenceRecord.sync_snapshot != snapshot,
                )
                ).all()
            )
            session.exec(
                delete(RemoteCandidateEvidenceRecord).where(
                RemoteCandidateEvidenceRecord.authority_id == authority_id,
                RemoteCandidateEvidenceRecord.sync_snapshot != snapshot,
                )
            )
            session.flush()
            for candidate_id in stale_candidate_ids:
                candidate = session.get(CmsTagCandidateRecord, candidate_id)
                if candidate is None or candidate.status != "candidate":
                    continue
                has_local = (
                    session.exec(
                        select(CmsTagCandidateEvidenceRecord.candidate_id)
                        .where(
                    CmsTagCandidateEvidenceRecord.candidate_id == candidate_id,
                        )
                        .limit(1)
                    ).first()
                    is not None
                )
                has_remote = (
                    session.exec(
                        select(RemoteCandidateEvidenceRecord.id)
                        .where(
                    RemoteCandidateEvidenceRecord.candidate_id == candidate_id,
                        )
                        .limit(1)
                    ).first()
                    is not None
                )
                if not has_local and not has_remote:
                    session.delete(candidate)
            if staging_row is not None:
                session.delete(staging_row)
        else:
            staging_value = json.dumps(
                {
                "snapshot": snapshot,
                "next_cursor": str(manifest["next_cursor"]),
                },
                ensure_ascii=False,
            )
            if staging_row is None:
                staging_row = AppSettingRecord(key=staging_key, value=staging_value)
            else:
                staging_row.value = staging_value
            session.add(staging_row)
        session.commit()
    return {"status": "success", "inserted": inserted, "skipped": skipped}


def export_custom_candidate_evidence_page(
    engine: Engine,
    *,
    snapshot: str = "",
    after: str = "",
    limit: int = 1000,
) -> str:
    """Build an atomic, minimized custom-RSS evidence page for authority upload."""

    from models.db import CmsTagCandidateEvidenceRecord
    from services.user_sources import source_is_credentialed

    authority_id = producer_authority_id(engine)
    effective_snapshot = snapshot or _now_iso()
    cursor_revision, cursor_id = _decode_cursor(after)
    cursor_candidate_id = 0
    cursor_article_id = ""
    if cursor_id:
        try:
            cursor_candidate, cursor_article_id = cursor_id.split(":", 1)
            cursor_candidate_id = int(cursor_candidate)
        except (ValueError, TypeError) as exc:
            raise SyncV2Error("invalid candidate evidence cursor") from exc
    safe_limit = min(max(int(limit), 1), 5000)
    rows: list[dict[str, Any]] = []
    with Session(engine) as session:
        configured_sources = session.exec(
            select(SourceConfigRecord).where(
                or_(
            SourceConfigRecord.owner_username != "",
                    SourceConfigRecord.source_id.startswith(
                        _USER_SOURCE_PREFIX, autoescape=True
                    ),
                )
            )
        ).all()
        allowed_source_ids = [
            source.source_id
            for source in configured_sources
            if not source_is_credentialed(source)
        ]
        query = (
            select(CmsTagCandidateEvidenceRecord, CmsTagCandidateRecord)
            .join(
                CmsTagCandidateRecord,
                CmsTagCandidateRecord.id == CmsTagCandidateEvidenceRecord.candidate_id,
            )
            # Fail closed: an orphan `user_rss_` evidence row has no access
            # classification, so it must not leave this deployment.
            .where(CmsTagCandidateEvidenceRecord.source_id.in_(allowed_source_ids))
            .where(CmsTagCandidateEvidenceRecord.created_at <= effective_snapshot)
        )
        if cursor_revision:
            query = query.where(
                or_(
                CmsTagCandidateEvidenceRecord.created_at > cursor_revision,
                    (CmsTagCandidateEvidenceRecord.created_at == cursor_revision)
                    & or_(
                        CmsTagCandidateEvidenceRecord.candidate_id
                        > cursor_candidate_id,
                        (
                            CmsTagCandidateEvidenceRecord.candidate_id
                            == cursor_candidate_id
                        )
                        & (
                            CmsTagCandidateEvidenceRecord.article_id > cursor_article_id
                        ),
                ),
                )
            )
        evidence_rows = session.exec(
            query.order_by(
                CmsTagCandidateEvidenceRecord.created_at.asc(),
                CmsTagCandidateEvidenceRecord.candidate_id.asc(),
                CmsTagCandidateEvidenceRecord.article_id.asc(),
            ).limit(safe_limit + 1)
        ).all()
        complete = len(evidence_rows) <= safe_limit
        evidence_rows = evidence_rows[:safe_limit]
        for evidence, candidate in evidence_rows:
            fingerprint = hashlib.sha256(
                f"{evidence.source_id}\0{evidence.article_id}".encode("utf-8")
            ).hexdigest()
            payload = {
                "label": evidence.raw_label or candidate.label,
                "kind": candidate.proposed_kind,
                "confidence": evidence.confidence,
                "article_fingerprint": fingerprint,
                # Stable source id only; URL, owner and正文均不出内网。
                "source_provenance": evidence.source_id,
                "prompt_version": evidence.prompt_version,
            }
            rows.append(
                {
                "kind": "candidate_evidence",
                "schema_version": SCHEMA_VERSION,
                "revision": evidence.created_at,
                "identity": f"{int(evidence.candidate_id):020d}:{evidence.article_id}",
                "checksum": checksum(payload),
                "payload": payload,
                }
            )
    next_cursor = after
    if rows:
        next_cursor = _encode_cursor(rows[-1]["revision"], rows[-1]["identity"])
    manifest = {
        "kind": "manifest",
        "schema_version": SCHEMA_VERSION,
        "stream": "candidate_evidence",
        "authority_id": authority_id,
        "snapshot": effective_snapshot,
        "after": after,
        "next_cursor": next_cursor,
        "complete": complete,
        "count": len(rows),
        "generated_at": _now_iso(),
    }
    return encode_page(manifest, rows)


def parse_candidate_evidence_page(
    raw_text: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    try:
        # Keep Unicode separators inside labels; only LF delimits JSONL records.
        parsed = [json.loads(line) for line in raw_text.split("\n") if line.strip()]
    except json.JSONDecodeError as exc:
        raise SyncV2Error("candidate evidence contains invalid JSON") from exc
    if not parsed or parsed[0].get("kind") != "manifest":
        raise SyncV2Error("candidate evidence requires a manifest")
    manifest, rows = parsed[0], parsed[1:]
    if (
        manifest.get("schema_version") != SCHEMA_VERSION
        or manifest.get("stream") != "candidate_evidence"
    ):
        raise SyncV2Error("candidate evidence stream mismatch")
    if (
        not str(manifest.get("authority_id") or "")
        or not isinstance(manifest.get("count"), int)
        or isinstance(manifest.get("count"), bool)
        or manifest.get("count") != len(rows)
        or not isinstance(manifest.get("complete"), bool)
        or not isinstance(manifest.get("snapshot"), str)
        or not isinstance(manifest.get("after"), str)
        or not isinstance(manifest.get("next_cursor"), str)
    ):
        raise SyncV2Error("invalid candidate evidence manifest")
    previous = _decode_cursor(manifest["after"])
    for item in rows:
        payload = item.get("payload")
        if (
            item.get("kind") != "candidate_evidence"
            or item.get("schema_version") != SCHEMA_VERSION
            or not isinstance(payload, dict)
            or checksum(payload) != str(item.get("checksum") or "")
        ):
            raise SyncV2Error("candidate evidence checksum mismatch")
        key = (str(item.get("revision") or ""), str(item.get("identity") or ""))
        if not key[0] or not key[1] or key <= previous or key[0] > manifest["snapshot"]:
            raise SyncV2Error("candidate evidence keyset mismatch")
        previous = key
        allowed_fields = {
            "label",
            "kind",
            "confidence",
            "article_fingerprint",
            "source_provenance",
            "prompt_version",
        }
        if set(payload) - allowed_fields:
            raise SyncV2Error("candidate evidence contains unknown content fields")
    expected_cursor = manifest["after"] if not rows else _encode_cursor(*previous)
    if manifest["next_cursor"] != expected_cursor:
        raise SyncV2Error("candidate evidence next_cursor mismatch")
    if not manifest["complete"] and not rows:
        raise SyncV2Error("candidate evidence page did not advance")
    return manifest, rows
