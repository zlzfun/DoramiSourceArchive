"""Personal-digest domain service.

The service owns the privacy scope, deterministic orchestration and immutable
edition snapshots.  API side effects, scheduling and readiness polling remain in
WP-4; this module exposes small functions those integration points can call.
"""

from __future__ import annotations

import datetime as dt
import json
import threading
import uuid
import zlib
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Literal, Mapping, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import delete, exists, func, or_, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from models.analysis_contracts import (
    AnalysisStatus,
    ContentGenre,
    DigestArticleCandidateDTO,
    DigestGenerationReason,
    InterestStance,
    PERSONAL_DIGEST_BREAKING_MAX_ITEMS,
    PERSONAL_DIGEST_BREAKING_MAX_ITEMS_LIMIT,
    PERSONAL_DIGEST_BREAKING_MIN_SCORE,
    PERSONAL_DIGEST_BREAKING_SUPPRESS_EDITIONS,
    PERSONAL_DIGEST_BREAKING_WINDOW_HOURS,
    PERSONAL_DIGEST_EXTERNAL_MIN_QUALITY_SCORE,
    PERSONAL_DIGEST_EXTERNAL_PER_SOURCE_MAX,
    PERSONAL_DIGEST_EXTERNAL_PER_SOURCE_MAX_LIMIT,
    PERSONAL_DIGEST_FALLBACK_WINDOW_HOURS,
    PERSONAL_DIGEST_LATEST_FALLBACK_LIMIT,
    PERSONAL_DIGEST_LISTEN_MAX_ITEMS,
    PERSONAL_DIGEST_LISTEN_MIN_VALUE,
    PERSONAL_DIGEST_READ_MAX_ITEMS,
    PERSONAL_DIGEST_READ_MIN_VALUE,
    PERSONAL_DIGEST_VALUE_MAX_ITEMS_LIMIT,
    PERSONAL_DIGEST_VALUE_SUPPRESS_EDITIONS,
    PERSONAL_DIGEST_VALUE_WINDOW_DAYS,
    PERSONAL_DIGEST_VALUE_WINDOW_DAYS_LIMIT,
    PERSONAL_DIGEST_WINDOW_HOURS,
    PersonalDigestStatus,
    SelectionLane,
    TagStatus,
    UserInterestDTO,
    InterestRef,
)
from models.db import (
    AppSettingRecord,
    ArticleAnalysisRecord,
    ArticleRecord,
    ArticleTagAssignmentRecord,
    CmsTagRecord,
    CollectionJobRecord,
    EventMemberRecord,
    EventRecord,
    PersonalDigestEditionRecord,
    PersonalDigestItemRecord,
    ReaderSubscriptionRecord,
    SourceConfigRecord,
    SourceStateRecord,
    TaxonomyVersionRecord,
    UserInterestTagRecord,
)
from services import source_catalog, source_visibility
from services import custom_interests as custom_interest_service
from services.article_display_tags import load_display_tags
from services.article_time import in_time_window
from services.content_recommendations import recommendation_value
from services.collection_nodes import is_public_podcast_source
from services.content_classification import (
    CONTENT_VALUE_SCORING_VERSION,
    classify_item,
    score_projection,
    source_default_kinds,
)
from services.digest_selection import (
    BREAKING_SECTION,
    LISTEN_SECTION,
    PODCAST_SHAPE,
    READ_SECTION,
    BreakingSelectionPolicy,
    DigestSelectionPolicy,
    ValueLanePolicy,
    eligible_for_selection,
    event_key,
    interest_codes_of,
    interest_keys_of,
    interest_only_policy,
    section_for_genre,
    section_rank,
    select_breaking_events,
    select_digest_articles,
    select_value_lane,
    value_lane_accepts,
)
from services.interest_relevance import public_interest_qualifies, public_interest_predicate
from services.source_naming import friendly_source_name


SHANGHAI = ZoneInfo("Asia/Shanghai")
# v2(issue #103):同事件去重消费事件层归属——事件键跨三条通道共享、昨天版面出现过的事件整组抑制、
# 条目快照带「另见」成员;历史版本的 v1 快照无 event_id / related_sources 键。
POLICY_VERSION = "personal-digest-v3"
# 「另见 N 篇」每条最多记的同事件成员数(快照体量上限;事件层成员本就以可见成员为准)
RELATED_SOURCES_LIMIT = 10
# 跨期事件抑制看最近几期(按日期取每天最新完成版):事件按首篇 48h 关窗,只看昨天会出现
# 「第 D 天出现、D+1 来了新成员、D+2 再出」(生产 14 天回放 147 条里 6 条,方案 §13);两期与
# 头条通道的前两期实体抑制同口径。同一篇文章 id 的排除也看这两期(72h 回退窗会把两天前的稿再捞回来)。
EVENT_SUPPRESS_EDITIONS = PERSONAL_DIGEST_BREAKING_SUPPRESS_EDITIONS
PRIVATE_SOURCE_PREFIX = "user_rss_"
DEFAULT_PRIVATE_FRESHNESS_MINUTES = 60
GENERATION_LEASE_SECONDS = 300
PUBLIC_DAILY_BRIEF_SOURCE_ID = "dorami_daily_brief"
PERSONAL_DIGEST_ENABLED_KEY = "personal_digest_enabled"
# 「重大事件」通道旋钮(v3.50):阈值与条数存 KV,0 条 = 关闭通道;窗口/印证来源数是常量。
BREAKING_MIN_SCORE_KEY = "personal_digest_breaking_min_score"
BREAKING_MAX_ITEMS_KEY = "personal_digest_breaking_max_items"
# v3.54「订阅 ∪ 兴趣」(issue #33 §3 前置):订阅外兴趣候选的门槛与每源硬上限,管理面 KV 旋钮
EXTERNAL_MIN_SCORE_KEY = "personal_digest_external_min_score"
EXTERNAL_PER_SOURCE_MAX_KEY = "personal_digest_external_per_source_max"
# issue #178 第三波「深度阅读」「播客精选」:门槛 / 名额(0 = 关闭该分区)/ 窗口天数,管理面 KV 旋钮
READ_MIN_VALUE_KEY = "personal_digest_read_min_value"
READ_MAX_ITEMS_KEY = "personal_digest_read_max_items"
READ_WINDOW_DAYS_KEY = "personal_digest_read_window_days"
LISTEN_MIN_VALUE_KEY = "personal_digest_listen_min_value"
LISTEN_MAX_ITEMS_KEY = "personal_digest_listen_max_items"
LISTEN_WINDOW_DAYS_KEY = "personal_digest_listen_window_days"
VALUE_LANE_KEYS: dict[str, tuple[str, str, str]] = {
    SelectionLane.READ.value: (READ_MIN_VALUE_KEY, READ_MAX_ITEMS_KEY, READ_WINDOW_DAYS_KEY),
    SelectionLane.LISTEN.value: (LISTEN_MIN_VALUE_KEY, LISTEN_MAX_ITEMS_KEY, LISTEN_WINDOW_DAYS_KEY),
}
_VALUE_LANE_DEFAULTS: dict[str, tuple[float, int]] = {
    SelectionLane.READ.value: (PERSONAL_DIGEST_READ_MIN_VALUE, PERSONAL_DIGEST_READ_MAX_ITEMS),
    SelectionLane.LISTEN.value: (PERSONAL_DIGEST_LISTEN_MIN_VALUE, PERSONAL_DIGEST_LISTEN_MAX_ITEMS),
}
# 播客单集的数据结构;新闻通道(兴趣 / 质量 / 重大事件)不收播客,播客只进「播客精选」(方案 §5.1)
PODCAST_CONTENT_TYPE = "podcast_episode"
# 会开新同日 revision 的原因。interest_changed/subscription_changed 自 v3.51.1 起不再由
# 读者面写入(兴趣/订阅变更只记录,下次编排生效),保留是为历史版本与服务契约兼容;
# subscription_changed 仍用于管理员下架来源的全员重编。daily_brief_ready 自 issue #74 起退役
# (公共日报不再进个人早报的范围,落盘也就没有「追加一版」可做),枚举值只为历史行保留。
# issue #343 起再加两个系统原因:content_arrived(新内容落地后的补编)与 recovery(生成失败后的重试)。
REBUILD_REASON_VALUES = frozenset({
    DigestGenerationReason.INTEREST_CHANGED.value,
    DigestGenerationReason.SUBSCRIPTION_CHANGED.value,
    DigestGenerationReason.MANUAL_REBUILD.value,
    DigestGenerationReason.CONTENT_ARRIVED.value,
    DigestGenerationReason.RECOVERY.value,
})
# 读者自己改了兴趣 / 订阅:意向记在今日版本上,静置后由巡检落成新版(issue #343)。
PREFERENCE_REASON_VALUES = frozenset({
    DigestGenerationReason.INTEREST_CHANGED.value,
    DigestGenerationReason.SUBSCRIPTION_CHANGED.value,
})


def _first_open_deadline(
    first_open: dt.datetime,
    check_after: dt.datetime,
) -> dt.datetime:
    """Give readiness a full grace window after the 08:30 eligibility gate."""

    return max(
        first_open + dt.timedelta(minutes=15),
        check_after + dt.timedelta(minutes=15),
    )


@dataclass(frozen=True)
class FrozenDigestScope:
    expected_source_ids: tuple[str, ...]
    due_source_ids: tuple[str, ...]
    source_state_snapshot: Mapping[str, object]


@dataclass(frozen=True)
class PersonalDigestGenerationResult:
    status: Literal["ready", "degraded", "empty_subscriptions"]
    edition: PersonalDigestEditionRecord | None
    items: tuple[PersonalDigestItemRecord, ...] = ()
    created: bool = False


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _json_list(value: str) -> tuple[str, ...]:
    try:
        parsed = json.loads(value or "[]")
    except (TypeError, json.JSONDecodeError):
        return ()
    if not isinstance(parsed, list):
        return ()
    return tuple(sorted({str(item).strip() for item in parsed if str(item).strip()}))


def _json_mapping(value: str) -> dict[str, object]:
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _as_shanghai(value: dt.datetime | None = None) -> dt.datetime:
    value = value or dt.datetime.now(SHANGHAI)
    if value.tzinfo is None:
        return value.replace(tzinfo=SHANGHAI)
    return value.astimezone(SHANGHAI)


def _parse_datetime(value: str | None) -> dt.datetime | None:
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=SHANGHAI)
    return parsed.astimezone(SHANGHAI)



def _setting_value(session: Session, key: str) -> str | None:
    record = session.get(AppSettingRecord, key)
    if record is None:
        return None
    value = str(record.value or "").strip()
    return value or None


def selection_policy(session: Session) -> DigestSelectionPolicy:
    """Read the「订阅 ∪ 兴趣」knobs from KV; bad/missing values fall back to defaults."""

    external_min = PERSONAL_DIGEST_EXTERNAL_MIN_QUALITY_SCORE
    external_cap = PERSONAL_DIGEST_EXTERNAL_PER_SOURCE_MAX
    raw_min = _setting_value(session, EXTERNAL_MIN_SCORE_KEY)
    if raw_min is not None:
        try:
            external_min = min(10.0, max(0.0, float(raw_min)))
        except ValueError:
            pass
    raw_cap = _setting_value(session, EXTERNAL_PER_SOURCE_MAX_KEY)
    if raw_cap is not None:
        try:
            external_cap = min(
                PERSONAL_DIGEST_EXTERNAL_PER_SOURCE_MAX_LIMIT, max(1, int(float(raw_cap)))
            )
        except ValueError:
            pass
    return DigestSelectionPolicy(
        external_min_quality_score=external_min,
        external_per_source_max=external_cap,
    )


def breaking_policy(session: Session) -> BreakingSelectionPolicy:
    """Read the breaking-lane knobs from KV; bad/missing values fall back to defaults."""

    min_score = PERSONAL_DIGEST_BREAKING_MIN_SCORE
    max_items = PERSONAL_DIGEST_BREAKING_MAX_ITEMS
    raw_score = _setting_value(session, BREAKING_MIN_SCORE_KEY)
    if raw_score is not None:
        try:
            min_score = min(10.0, max(0.0, float(raw_score)))
        except ValueError:
            pass
    raw_items = _setting_value(session, BREAKING_MAX_ITEMS_KEY)
    if raw_items is not None:
        try:
            max_items = min(PERSONAL_DIGEST_BREAKING_MAX_ITEMS_LIMIT, max(0, int(float(raw_items))))
        except ValueError:
            pass
    return BreakingSelectionPolicy(min_score=min_score, max_items=max_items)


def value_lane_policy(session: Session, lane: SelectionLane | str) -> ValueLanePolicy:
    """Read one content-value section's knobs from KV; bad/missing values fall back to defaults."""

    lane_value = str(getattr(lane, "value", lane))
    min_key, items_key, days_key = VALUE_LANE_KEYS[lane_value]
    min_value, max_items = _VALUE_LANE_DEFAULTS[lane_value]
    window_days = PERSONAL_DIGEST_VALUE_WINDOW_DAYS
    raw_min = _setting_value(session, min_key)
    if raw_min is not None:
        try:
            min_value = min(10.0, max(0.0, float(raw_min)))
        except ValueError:
            pass
    raw_items = _setting_value(session, items_key)
    if raw_items is not None:
        try:
            max_items = min(PERSONAL_DIGEST_VALUE_MAX_ITEMS_LIMIT, max(0, int(float(raw_items))))
        except ValueError:
            pass
    raw_days = _setting_value(session, days_key)
    if raw_days is not None:
        try:
            window_days = min(PERSONAL_DIGEST_VALUE_WINDOW_DAYS_LIMIT, max(1, int(float(raw_days))))
        except ValueError:
            pass
    return ValueLanePolicy(min_value=min_value, max_items=max_items, window_days=window_days)


def _explicit_subscription_source_ids(subscription: ReaderSubscriptionRecord) -> set[str]:
    """Parse only the two explicit source-filter fields; all other filters are inert."""

    try:
        filters = json.loads(subscription.filters_json or "{}")
    except (TypeError, json.JSONDecodeError):
        return set()
    if not isinstance(filters, dict):
        return set()
    result: set[str] = set()
    for key in ("source_ids", "source_id"):
        value = filters.get(key)
        values = value if isinstance(value, list) else str(value or "").split(",")
        for item in values:
            source_id = str(item).strip()
            if source_id and source_id != "*":
                result.add(source_id)
    return result


def resolve_personal_digest_source_ids(session: Session, username: str) -> list[str]:
    """Resolve the personal-digest permission boundary without any broadening.

    Only explicit ``source_id``/``source_ids`` filters from this user's active
    subscription rows count.  Empty/global filters contribute nothing, hidden
    sources are removed, admins receive no special all-library scope, and private
    sources must have a live config plus this very subscription membership.
    """

    username = (username or "").strip()
    if not username:
        return []
    subscriptions = session.exec(
        select(ReaderSubscriptionRecord).where(
            ReaderSubscriptionRecord.owner_username == username,
            ReaderSubscriptionRecord.is_active == True,  # noqa: E712
        )
    ).all()
    explicit: set[str] = set()
    membership: dict[str, set[str]] = {}
    for subscription in subscriptions:
        ids = _explicit_subscription_source_ids(subscription)
        explicit.update(ids)
        for source_id in ids:
            membership.setdefault(source_id, set()).add(subscription.owner_username)

    explicit -= source_visibility.reader_unavailable_source_ids(session)
    # 公共日报是文章容器的主菜,不是早报的素材(issue #74):它本身就是当天几十条资讯的聚合稿,
    # 在新闻价值尺子下分数不低,若留在范围里会稳进质量通道;报头「订阅的 N 个来源」也不该数它。
    # 范围层一刀切,候选查询与兜底列表另有机械双保险。
    # issue #72:同一条规则对所有系统源成立(平台自己生成的东西不当早报的素材),名单在策展源目录里。
    explicit -= source_catalog.system_source_ids()
    if not explicit:
        return []

    configs = {
        record.source_id: record
        for record in session.exec(
            select(SourceConfigRecord).where(SourceConfigRecord.source_id.in_(sorted(explicit)))
        ).all()
    }
    allowed: list[str] = []
    for source_id in sorted(explicit):
        config = configs.get(source_id)
        if (
            config is not None
            and not config.is_active
            and not is_public_podcast_source(config)
        ):
            continue
        is_private = source_id.startswith(PRIVATE_SOURCE_PREFIX) or bool(
            config and config.owner_username
        )
        if not is_private:
            allowed.append(source_id)
            continue
        # Orphaned private articles/config-less IDs must not become reachable via a
        # crafted subscription row.  A configured private source is reachable only
        # through an explicit active row owned by this user.
        if config is not None and config.owner_username and username in membership.get(source_id, set()):
            allowed.append(source_id)
    return allowed


def calculate_due_source_ids(
    session: Session,
    expected_source_ids: Iterable[str],
    *,
    as_of: dt.datetime | None = None,
    scheduled_source_ids: Iterable[str] | None = None,
) -> list[str]:
    """Calculate the readiness-wait set separately from the permission set.

    Built-in/public sources are due by default (or when explicitly named by the
    scheduler).  Hourly private sources are due only when their last successful run
    is older than their configured freshness interval, preventing a missing global
    collection-run ID from blocking the edition forever.
    """

    expected = tuple(sorted({str(value).strip() for value in expected_source_ids if str(value).strip()}))
    if not expected:
        return []
    now = _as_shanghai(as_of)
    if scheduled_source_ids is None:
        scheduled: set[str] = set()
        for job in session.exec(
            select(CollectionJobRecord).where(CollectionJobRecord.is_active.is_(True))
        ).all():
            try:
                values = json.loads(job.fetcher_ids_json or "[]")
            except (TypeError, json.JSONDecodeError):
                values = []
            if isinstance(values, list):
                scheduled.update(str(value).strip() for value in values if str(value).strip())
    else:
        scheduled = {
            str(value).strip() for value in scheduled_source_ids if str(value).strip()
        }
    configs = {
        row.source_id: row for row in session.exec(
            select(SourceConfigRecord).where(SourceConfigRecord.source_id.in_(expected))
        ).all()
    }
    states = {
        row.source_id: row for row in session.exec(
            select(SourceStateRecord).where(SourceStateRecord.source_id.in_(expected))
        ).all()
    }
    due: list[str] = []
    for source_id in expected:
        # 生成流程的产出(系统源)不是采集来的,没有源状态可等。范围解析本来就把系统源剔掉了,
        # 这里只是让这个函数被单独喂进系统源时也不算它「该到货」(issue #72);已经冻结在版本上的
        # 名单由 routers/personal_briefs._source_readiness 在消费时剔。公共日报照旧:它有自己的
        # 就绪信号(当天那一期在不在)。
        if source_id != PUBLIC_DAILY_BRIEF_SOURCE_ID and source_catalog.is_system_source(source_id):
            continue
        config = configs.get(source_id)
        if (
            config is not None
            and not config.is_active
            and not is_public_podcast_source(config)
        ):
            continue
        is_private = source_id.startswith(PRIVATE_SOURCE_PREFIX) or bool(
            config and config.owner_username
        )
        if is_private:
            interval = (
                config.fetch_interval_minutes
                if config and config.fetch_interval_minutes
                else DEFAULT_PRIVATE_FRESHNESS_MINUTES
            )
            interval = max(int(interval), 1)
            last_success = _parse_datetime(states.get(source_id).last_success_at) if states.get(source_id) else None
            if last_success is None or last_success < now - dt.timedelta(minutes=interval):
                due.append(source_id)
            continue
        state = states.get(source_id)
        if (
            (config is not None and bool((config.collection_authority_id or "").strip()))
            or (state is not None and bool((state.authority_id or "").strip()))
        ):
            # A v2 receiver has no local CollectionJob for producer-managed
            # public sources.  Their authoritative SourceState is nevertheless
            # a real readiness boundary, so the daily edition must wait for it.
            due.append(source_id)
            continue
        if source_id in scheduled:
            due.append(source_id)
    return due


def freeze_personal_digest_scope(
    session: Session,
    username: str,
    *,
    as_of: dt.datetime | None = None,
    scheduled_source_ids: Iterable[str] | None = None,
) -> FrozenDigestScope:
    """Freeze immutable permission/wait sets plus source-state evidence."""

    expected = resolve_personal_digest_source_ids(session, username)
    due = calculate_due_source_ids(
        session,
        expected,
        as_of=as_of,
        scheduled_source_ids=scheduled_source_ids,
    )
    states = {
        row.source_id: row for row in session.exec(
            select(SourceStateRecord).where(SourceStateRecord.source_id.in_(expected))
        ).all()
    } if expected else {}
    configs = {
        row.source_id: row for row in session.exec(
            select(SourceConfigRecord).where(SourceConfigRecord.source_id.in_(expected))
        ).all()
    } if expected else {}
    due_set = set(due)
    snapshot: dict[str, object] = {}
    for source_id in expected:
        state = states.get(source_id)
        config = configs.get(source_id)
        snapshot[source_id] = {
            "due": source_id in due_set,
            "status": state.status if state else "never_run",
            "last_run_id": state.last_run_id if state else None,
            "last_completed_at": state.last_completed_at if state else None,
            "last_success_at": state.last_success_at if state else None,
            "latest_saved_count": state.latest_saved_count if state else 0,
            "fetch_interval_minutes": config.fetch_interval_minutes if config else None,
        }
    return FrozenDigestScope(tuple(expected), tuple(due), snapshot)


def _load_interests(session: Session, username: str) -> list[UserInterestDTO]:
    rows = session.exec(
        select(UserInterestTagRecord, CmsTagRecord)
        .join(CmsTagRecord, CmsTagRecord.id == UserInterestTagRecord.tag_id)
        .where(
            UserInterestTagRecord.owner_username == username,
            CmsTagRecord.status == TagStatus.ACTIVE.value,
        )
    ).all()
    # v3.56(issue #27):兴趣只剩「关注」一极;stance 列保留为旧库兼容字段(CHECK 收窄为 follow)。
    return [UserInterestDTO(tag_code=tag.code) for interest, tag in rows] + [
        UserInterestDTO(custom_interest_id=row.id, revision=row.revision, name=row.name,
                        condition=json.loads(row.condition_json))
        for row in custom_interest_service.list_conditions(session, username, active_only=True)
    ]


def _serialize_interests(interests: Sequence[UserInterestDTO]) -> str:
    return _json([item.model_dump(mode="json") if item.custom_interest_id is not None else {
        "tag_code": item.tag_code, "stance": str(getattr(item.stance, "value", item.stance)),
        "priority": str(getattr(item.priority, "value", item.priority)),
    } for item in interests])


def _deserialize_interests(raw: str) -> list[UserInterestDTO]:
    try:
        values = json.loads(raw or "[]")
    except (TypeError, json.JSONDecodeError):
        values = []
    if not isinstance(values, list):
        return []
    result: list[UserInterestDTO] = []
    for value in values:
        if not isinstance(value, dict):
            continue
        if str(value.get("stance") or InterestStance.FOLLOW.value) != InterestStance.FOLLOW.value:
            continue  # v3.56 前冻结的快照可能残留 mute 行:屏蔽已取消,按不存在处理
        try:
            result.append(UserInterestDTO.model_validate(value))
        except ValueError:
            continue
    return result


def claim_personal_digest_generation(
    session: Session,
    edition_id: int,
    *,
    now: dt.datetime | None = None,
) -> tuple[PersonalDigestEditionRecord, str | None]:
    """Atomically claim pending work or recover an expired generation lease."""

    current = _as_shanghai(now)
    token = uuid.uuid4().hex
    result = session.exec(
        update(PersonalDigestEditionRecord)
        .where(
            PersonalDigestEditionRecord.id == edition_id,
            or_(
                PersonalDigestEditionRecord.status == PersonalDigestStatus.PENDING.value,
                (
                    (PersonalDigestEditionRecord.status == PersonalDigestStatus.GENERATING.value)
                    & or_(
                        PersonalDigestEditionRecord.generation_lease_expires_at.is_(None),
                        PersonalDigestEditionRecord.generation_lease_expires_at <= current.isoformat(),
                    )
                ),
            ),
        )
        .values(
            status=PersonalDigestStatus.GENERATING.value,
            generation_token=token,
            generation_lease_expires_at=(
                current + dt.timedelta(seconds=GENERATION_LEASE_SECONDS)
            ).isoformat(),
            updated_at=current.isoformat(),
        )
    )
    claimed = result.rowcount == 1
    session.commit()
    edition = session.get(PersonalDigestEditionRecord, edition_id)
    if edition is None:
        raise ValueError("个人早报版本不存在")
    return edition, token if claimed else None


def _interest_version(session: Session, username: str) -> int:
    # New monotonic state uses a distinct negative namespace; legacy CRC snapshots
    # remain nonnegative and can never accidentally compare equal to a revision.
    from models.custom_interests import UserInterestStateRecord
    state = session.get(UserInterestStateRecord, username)
    if state is not None:
        return -(int(state.revision) + 1)
    rows = session.exec(
        select(UserInterestTagRecord).where(UserInterestTagRecord.owner_username == username)
    ).all()
    payload = "|".join(sorted(
        f"{row.tag_id}:{row.stance}:{row.priority}:{row.updated_at}" for row in rows
    ))
    return zlib.crc32(payload.encode("utf-8")) if payload else 0


def _interest_revision_condition(username: str, version: int):
    from models.custom_interests import UserInterestStateRecord as State
    base = select(State.owner_username).where(State.owner_username == username)
    if version < 0:
        return exists(base.where(State.revision == -version - 1))
    return ~exists(base)


def edition_freshness(
    session: Session, edition: PersonalDigestEditionRecord
) -> dict[str, bool]:
    """Compare a frozen edition with the reader's *current* interests and scope.

    v3.51.1(issue #33 §5):兴趣/订阅变更不再自动重编当日早报,读者看到的今日版面
    可能落后于当前偏好。这里只回答「落后了没有」——``interest_stale`` 比对冻结的
    兴趣版本,``scope_stale`` 比对冻结的权限边界与当前订阅解析结果——由页面提示
    「下次编排生效 · 立即重编」,主动权交给读者。历史日期的版本天然可能落后,
    调用方只对今日版本取值。
    """

    username = edition.owner_username
    interest_stale = _interest_version(session, username) != int(edition.interest_version or 0)
    frozen_scope = sorted(_json_list(edition.expected_source_ids_json))
    scope_stale = sorted(resolve_personal_digest_source_ids(session, username)) != frozen_scope
    return {"interest_stale": interest_stale, "scope_stale": scope_stale}


def _interest_display_names(
    session: Session, interests: Sequence[UserInterestDTO]
) -> dict[str, str]:
    codes = sorted({item.tag_code for item in interests if item.tag_code})
    names = {item.ref.key: item.name for item in interests if item.custom_interest_id is not None}
    if not codes:
        return names
    rows = session.exec(
        select(CmsTagRecord).where(
            CmsTagRecord.code.in_(codes),
            CmsTagRecord.status == TagStatus.ACTIVE.value,
        )
    ).all()
    names.update({tag.code: (tag.name_zh or tag.name_en or tag.code) for tag in rows})
    return names


def _source_display_names(
    session: Session, source_ids: Sequence[str]
) -> dict[str, str]:
    configs = {
        row.source_id: row.name for row in session.exec(
            select(SourceConfigRecord).where(SourceConfigRecord.source_id.in_(source_ids))
        ).all()
        if row.name
    } if source_ids else {}
    return {
        source_id: configs.get(source_id) or friendly_source_name(source_id)
        for source_id in source_ids
    }


def _taxonomy_version(session: Session) -> int:
    value = session.exec(
        select(TaxonomyVersionRecord.version).where(
            TaxonomyVersionRecord.status == "active"
        )
    ).first()
    return int(value or 0)


def _coalesce_generating_intent(
    session: Session,
    edition: PersonalDigestEditionRecord,
    *,
    reason: str,
    current: dt.datetime,
    first_open_at: dt.datetime | None,
) -> tuple[PersonalDigestEditionRecord, bool]:
    """Persist the latest desired state without disturbing an active lease.

    The timestamp is the outbox marker.  A consumer clears it conditionally, so
    a trigger racing with materialization is retained for the following scan.
    The payload itself can stay tiny because scope/interests are resolved from
    the database only when the next pending revision is materialized.
    """

    assert edition.id is not None
    requested_at = current.isoformat()
    values: dict[str, object] = {
        "desired_generation_reason": reason,
        "desired_requested_at": requested_at,
        "updated_at": requested_at,
    }
    if first_open_at is not None:
        values["desired_first_open_at"] = _as_shanghai(first_open_at).isoformat()
    written = session.exec(
        update(PersonalDigestEditionRecord)
        .where(
            PersonalDigestEditionRecord.id == edition.id,
            PersonalDigestEditionRecord.status == PersonalDigestStatus.GENERATING.value,
            or_(
                PersonalDigestEditionRecord.desired_requested_at.is_(None),
                PersonalDigestEditionRecord.desired_requested_at <= requested_at,
            ),
        )
        .values(**values)
    )
    session.commit()
    session.expire_all()
    refreshed = session.get(PersonalDigestEditionRecord, edition.id) or edition
    # A newer intent already present is also a successful coalesce.  False only
    # means the lifecycle changed out from under this trigger and it must retry
    # against the new active row instead of silently dropping the request.
    stored = written.rowcount == 1 or (
        refreshed.status == PersonalDigestStatus.GENERATING.value
        and refreshed.desired_requested_at is not None
    )
    return refreshed, stored


def _refresh_pending_edition(
    session: Session,
    edition: PersonalDigestEditionRecord,
    *,
    scope: FrozenDigestScope,
    reason: str,
    current: dt.datetime,
    first_open_at: dt.datetime | None,
) -> tuple[PersonalDigestEditionRecord, bool]:
    """Coalesce current desired state into a content-free pending revision."""

    first_open = _as_shanghai(first_open_at) if first_open_at else None
    first_open_value = edition.first_open_at
    deadline_value = edition.deadline_at
    if first_open is not None and first_open_value is None:
        check_after = _parse_datetime(edition.check_after) or dt.datetime.combine(
            dt.date.fromisoformat(edition.report_date), dt.time(8, 30), SHANGHAI
        )
        first_open_value = first_open.isoformat()
        deadline_value = _first_open_deadline(first_open, check_after).isoformat()
    interests = _load_interests(session, edition.owner_username)
    marker = current.isoformat()
    assert edition.id is not None
    written = session.exec(
        update(PersonalDigestEditionRecord)
        .where(
            PersonalDigestEditionRecord.id == edition.id,
            PersonalDigestEditionRecord.status == PersonalDigestStatus.PENDING.value,
            PersonalDigestEditionRecord.cutoff_at <= marker,
        )
        .values(
            cutoff_at=marker,
            first_open_at=first_open_value,
            deadline_at=deadline_value,
            expected_source_ids_json=_json(list(scope.expected_source_ids)),
            due_source_ids_json=_json(list(scope.due_source_ids)),
            source_state_snapshot_json=_json(dict(scope.source_state_snapshot)),
            taxonomy_version=_taxonomy_version(session),
            interest_version=_interest_version(session, edition.owner_username),
            interest_snapshot_json=_serialize_interests(interests),
            generation_reason=reason,
            desired_generation_reason=None,
            desired_requested_at=None,
            desired_first_open_at=None,
            updated_at=marker,
        )
    )
    session.commit()
    session.expire_all()
    refreshed = session.get(PersonalDigestEditionRecord, edition.id) or edition
    # A later trigger may already have refreshed this pending row; that is a
    # valid coalesced winner.  A transition to generating requires a retry so
    # this request is persisted as desired intent instead of mutating scope.
    merged = written.rowcount == 1 or refreshed.status == PersonalDigestStatus.PENDING.value
    return refreshed, merged


def _tag_maps(
    session: Session, article_ids: Sequence[str]
) -> tuple[dict[str, tuple[str, ...]], dict[str, list[dict[str, object]]]]:
    if not article_ids:
        return {}, {}
    rows = session.exec(
        select(ArticleTagAssignmentRecord, CmsTagRecord)
        .join(CmsTagRecord, CmsTagRecord.id == ArticleTagAssignmentRecord.tag_id)
        .where(
            ArticleTagAssignmentRecord.article_id.in_(article_ids),
            CmsTagRecord.status == TagStatus.ACTIVE.value,
        )
    ).all()
    codes: dict[str, list[str]] = {}
    snapshots: dict[str, list[dict[str, object]]] = {}
    for assignment, tag in rows:
        codes.setdefault(assignment.article_id, []).append(tag.code)
        snapshots.setdefault(assignment.article_id, []).append({
            "code": tag.code,
            "kind": tag.kind,
            "name_zh": tag.name_zh,
            "name_en": tag.name_en,
            "is_primary": assignment.is_primary,
            "relevance": assignment.relevance,
        })
    return (
        {article_id: tuple(sorted(set(values))) for article_id, values in codes.items()},
        {
            article_id: sorted(
                values,
                key=lambda item: (
                    not bool(item["is_primary"]),
                    str(item["kind"]),
                    str(item["code"]),
                ),
            )
            for article_id, values in snapshots.items()
        },
    )


def _followed_codes(interests: Iterable[UserInterestDTO]) -> set[str]:
    return {item.tag_code for item in interests if item.tag_code}


def _qualifying_interest_codes(
    tag_snapshots: Mapping[str, Sequence[Mapping[str, object]]],
    article_ids: Iterable[str],
) -> dict[str, tuple[str, ...]]:
    """article_id → codes whose assignment qualifies as an interest hit.

    与阅读器共用相关度门槛；主标签不豁免弱相关指派。
    """

    result: dict[str, tuple[str, ...]] = {}
    for article_id in article_ids:
        codes = {
            str(item["code"]) for item in tag_snapshots.get(article_id, [])
            if public_interest_qualifies(item.get('relevance'))
        }
        result[article_id] = tuple(sorted(codes))
    return result


def _topic_codes_by_article(
    session: Session, article_ids: Sequence[str]
) -> dict[str, tuple[str, ...]]:
    if not article_ids:
        return {}
    rows = session.exec(
        select(ArticleTagAssignmentRecord.article_id, CmsTagRecord.code)
        .join(CmsTagRecord, CmsTagRecord.id == ArticleTagAssignmentRecord.tag_id)
        .where(
            ArticleTagAssignmentRecord.article_id.in_(article_ids),
            CmsTagRecord.kind == "topic",
            CmsTagRecord.status == TagStatus.ACTIVE.value,
        )
    ).all()
    result: dict[str, list[str]] = {}
    for article_id, code in rows:
        result.setdefault(str(article_id), []).append(str(code))
    return {
        article_id: tuple(sorted(set(codes)))
        for article_id, codes in result.items()
    }


def _query_candidate_rows(
    session: Session,
    *,
    source_ids: Sequence[str] | None,
    cutoff_at: dt.datetime,
    window_hours: int,
    min_score: float | None = None,
    interest_tag_codes: Sequence[str] | None = None,
    exclude_source_ids: Sequence[str] = (),
    content_types: Sequence[str] | None = None,
    exclude_content_types: Sequence[str] = (),
    min_content_value: float | None = None,
    min_podcast_value: float | None = None,
    article_ids: Sequence[str] | None = None,
) -> list[tuple[ArticleRecord, ArticleAnalysisRecord]]:
    """Shared window query.  ``source_ids=None`` means every non-private source.

    ``interest_tag_codes`` narrows to articles with a qualifying relevance assignment
    for one of those codes——the
    全站 interest pool must be bounded in SQL, not loaded and filtered in Python.
    ``content_types`` / ``exclude_content_types`` 按数据结构收窄(新闻通道排除播客、「播客精选」只要播客);
    ``min_content_value`` 只认当前尺子版本的内容价值(缺失即缺席,issue #178 第三波)。
    """

    cutoff = _as_shanghai(cutoff_at)
    since = cutoff - dt.timedelta(hours=window_hours)
    # Coarse padded date guard keeps the query bounded without trusting mixed
    # timestamp strings for the final instant comparison.
    coarse_start = (since - dt.timedelta(days=1)).date().isoformat()
    coarse_end = (cutoff + dt.timedelta(days=1)).date().isoformat()
    query = (
        select(ArticleRecord, ArticleAnalysisRecord)
        .join(ArticleAnalysisRecord, ArticleAnalysisRecord.article_id == ArticleRecord.id)
        .where(
            func.substr(ArticleRecord.publish_date, 1, 10) >= coarse_start,
            func.substr(ArticleRecord.publish_date, 1, 10) <= coarse_end,
            or_(
                ArticleAnalysisRecord.status == AnalysisStatus.SUCCEEDED.value,
                ArticleAnalysisRecord.analyzed_at.is_not(None),
            ),
            ArticleAnalysisRecord.quality_score.is_not(None),
        )
    )
    if article_ids is not None:
        if not article_ids:
            return []
        query = query.where(ArticleRecord.id.in_(article_ids))
    # 公共日报记录在两个分支都排除:范围解析已把它剔出订阅池,这里是机械双保险(issue #74 之前
    # 只有全站分支排除,订阅了日报的读者会在订阅池里吃到它)。
    query = query.where(ArticleRecord.source_id.notin_(sorted(source_catalog.system_source_ids())))
    if source_ids is not None:
        query = query.where(ArticleRecord.source_id.in_(source_ids))
    else:
        query = query.where(
            ArticleRecord.source_id.is_not(None),
            ArticleRecord.source_id.not_like(f"{PRIVATE_SOURCE_PREFIX}%"),
        )
    if exclude_source_ids:
        query = query.where(ArticleRecord.source_id.notin_(sorted(set(exclude_source_ids))))
    if min_score is not None:
        query = query.where(ArticleAnalysisRecord.quality_score >= min_score)
    if content_types is not None:
        wanted_types = sorted({str(value) for value in content_types if value})
        if not wanted_types:
            return []
        query = query.where(ArticleRecord.content_type.in_(wanted_types))
    if exclude_content_types:
        query = query.where(or_(
            ArticleRecord.content_type.is_(None),
            ArticleRecord.content_type.notin_(sorted(set(exclude_content_types))),
        ))
    if min_content_value is not None:
        query = query.where(
            ArticleAnalysisRecord.content_value.is_not(None),
            ArticleAnalysisRecord.content_value >= min_content_value,
            ArticleAnalysisRecord.content_value_version == CONTENT_VALUE_SCORING_VERSION,
        )
    if min_podcast_value is not None:
        from services.podcast_premium import TRANSCRIPT_BASES

        query = query.where(
            ArticleRecord.content_type == PODCAST_CONTENT_TYPE,
            ArticleAnalysisRecord.analysis_basis.in_(sorted(TRANSCRIPT_BASES)),
            func.coalesce(
                ArticleAnalysisRecord.podcast_final_score, ArticleAnalysisRecord.quality_score,
            ) >= min_podcast_value,
        )
    if interest_tag_codes is not None:
        codes = sorted({str(code) for code in interest_tag_codes if code})
        if not codes:
            return []
        qualifying = (
            select(ArticleTagAssignmentRecord.id)
            .join(CmsTagRecord, CmsTagRecord.id == ArticleTagAssignmentRecord.tag_id)
            .where(
                ArticleTagAssignmentRecord.article_id == ArticleRecord.id,
                CmsTagRecord.status == TagStatus.ACTIVE.value,
                CmsTagRecord.code.in_(codes),
                public_interest_predicate(),
            )
        )
        query = query.where(exists(qualifying))
    return [
        row for row in session.exec(query).all()
        if in_time_window(row[0].publish_date, start=since, end=cutoff)
    ]


def _source_role_and_shape(
    session: Session, sources: Mapping[str, str] | Iterable[str]
) -> dict[str, tuple[str, str]]:
    """source_id → (role, content_shape),经源目录读服务(issue #262 R1a):源行 / 预设源目录给
    角色与形态,两者都没有才看条目自己的 ``content_type``(``sources`` 可以是 source_id →
    content_type 的映射;codex 检视:无配置也无注册类的社交源不能退成 article,否则代表规则把
    推文当成非社交稿)。"""

    content_types: dict[str, str] = (
        {str(k): str(v or "") for k, v in sources.items()} if isinstance(sources, Mapping)
        else {str(sid): "" for sid in sources}
    )
    wanted = sorted(sid for sid in content_types if sid)
    if not wanted:
        return {}
    return {
        source_id: (
            source_catalog.info_role(source),
            source_catalog.reader_shape(source, content_types.get(source_id, "")),
        )
        for source_id, source in source_catalog.layers(session, wanted).items()
    }


def _reader_visible_rows(
    session: Session,
    rows: Sequence[tuple[ArticleRecord, ArticleAnalysisRecord]],
) -> list[tuple[ArticleRecord, ArticleAnalysisRecord]]:
    """Drop hidden(reader-side takedown)and owner-scoped private sources.

    共享给重大事件池与订阅外兴趣池:两者都是跨订阅的全读者池,私有内容一条不能漏出。
    ``user_rss_`` 前缀已在 SQL 排除;这里补第二判据——非该前缀但带 owner_username 的
    存量/导入自定源(与 resolve_personal_digest_source_ids 同口径)。
    """

    if not rows:
        return []
    hidden = source_visibility.reader_unavailable_source_ids(session)
    owner_scoped = set(session.exec(
        select(SourceConfigRecord.source_id).where(
            SourceConfigRecord.owner_username.is_not(None),
            SourceConfigRecord.owner_username != "",
        )
    ).all())
    return [
        row for row in rows
        if row[0].source_id not in hidden and row[0].source_id not in owner_scoped
    ]


def load_digest_candidates(
    session: Session,
    source_ids: Sequence[str],
    *,
    cutoff_at: dt.datetime,
    window_hours: int,
    followed_codes: Iterable[str] | None = None,
) -> list[DigestArticleCandidateDTO]:
    """Bulk-load succeeded analyses inside the requested window(subscribed pool)."""

    if not source_ids:
        return []
    rows = _query_candidate_rows(
        session,
        source_ids=source_ids,
        cutoff_at=cutoff_at,
        window_hours=window_hours,
        exclude_content_types=(PODCAST_CONTENT_TYPE,),
    )
    # issue #103:同事件代表按「官方 > 非社交 > 分数 > 更早」,订阅池也要带来源角色 / 形态
    meta = _source_role_and_shape(session, {article.source_id: article.content_type or "" for article, _a in rows})
    return _candidates_from_rows(session, rows, source_meta=meta, followed_codes=followed_codes)


def load_interest_candidates(
    session: Session,
    *,
    followed_codes: Iterable[str],
    exclude_source_ids: Iterable[str],
    cutoff_at: dt.datetime,
    window_hours: int,
    min_score: float,
) -> list[DigestArticleCandidateDTO]:
    """v3.54「订阅 ∪ 兴趣」:the outside-subscription interest pool.

    全站可见源 ∩ 命中兴趣标签(主标签或相关度过线)∩ 分数 ≥ 订阅外门槛,减去订阅源本身
    (它们走 load_digest_candidates 的订阅池)、私有源、隐藏源与公共日报记录。返回的候选
    带 ``subscribed=False``,选篇层据此只让它们进兴趣通道并套硬上限。
    """

    codes = sorted({str(code) for code in followed_codes if code})
    if not codes:
        return []
    rows = _query_candidate_rows(
        session,
        source_ids=None,
        cutoff_at=cutoff_at,
        window_hours=window_hours,
        min_score=min_score,
        interest_tag_codes=codes,
        exclude_source_ids=tuple(exclude_source_ids),
        exclude_content_types=(PODCAST_CONTENT_TYPE,),
    )
    rows = _reader_visible_rows(session, rows)
    meta = _source_role_and_shape(session, {article.source_id: article.content_type or "" for article, _a in rows})
    return _candidates_from_rows(session, rows, source_meta=meta, followed_codes=codes, subscribed=False)


def load_custom_interest_candidates(
    session: Session, *, username: str, interests: Sequence[UserInterestDTO],
    subscribed_source_ids: Sequence[str], cutoff_at: dt.datetime,
    window_hours: int, min_score: float | None = None, value_lane=None, value_policy=None,
) -> list[DigestArticleCandidateDTO]:
    frozen = {item.custom_interest_id: item for item in interests if item.custom_interest_id is not None}
    if not frozen:
        return []
    matches = custom_interest_service.current_matches(session, username, condition_ids=frozen, limit=None)
    by_article: dict[str, list] = {}
    for match, condition, article in matches:
        if condition.revision != frozen[condition.id].revision:
            continue
        by_article.setdefault(article.id, []).append((match, condition))
    filters = _value_filters(value_lane, value_policy) if value_lane is not None else {
        "exclude_content_types": (PODCAST_CONTENT_TYPE,), "min_score": min_score,
    }
    # Current ACL has already been checked, including reader-owned private sources.
    source_ids = sorted({article.source_id for _, _, article in matches})
    rows = _query_candidate_rows(session, source_ids=source_ids, cutoff_at=cutoff_at,
                                 window_hours=window_hours, article_ids=list(by_article), **filters)
    candidates = _candidates_from_rows(session, rows, followed_codes=(), subscribed=False)
    subscribed = set(subscribed_source_ids)
    enriched = []
    for candidate in candidates:
        enriched.append(candidate.model_copy(update={
            "subscribed": candidate.source_id in subscribed,
            "custom_interest_refs": tuple(InterestRef(kind="custom", id=str(c.id)) for _, c in by_article[candidate.article_id]),
            "custom_interest_evidence": {str(c.id): {"revision": c.revision, "fingerprint": m.fingerprint,
                "matcher_version": m.matcher_version, **json.loads(m.evidence_json)} for m,c in by_article[candidate.article_id]},
        }))
    return [c for c in enriched if value_lane is None or value_lane_accepts(c, value_lane)]


def _merge_custom_pool(pool, custom):
    positions = {candidate.article_id: index for index, candidate in enumerate(pool)}
    for candidate in custom:
        if candidate.article_id in positions:
            index = positions[candidate.article_id]
            pool[index] = pool[index].model_copy(update={
                "custom_interest_refs": candidate.custom_interest_refs,
                "custom_interest_evidence": candidate.custom_interest_evidence,
            })
        else:
            positions[candidate.article_id] = len(pool)
            pool.append(candidate)
    return pool


def _value_filters(lane: SelectionLane | str, policy: ValueLanePolicy) -> dict[str, object]:
    if str(getattr(lane, "value", lane)) == SelectionLane.LISTEN.value:
        return {"content_types": (PODCAST_CONTENT_TYPE,), "min_podcast_value": policy.min_value}
    return {"exclude_content_types": (PODCAST_CONTENT_TYPE,), "min_content_value": policy.min_value}


def load_public_value_candidates(
    session: Session, *, lane: SelectionLane, source_ids: Sequence[str] | None,
    cutoff_at: dt.datetime, policy: ValueLanePolicy,
) -> list[DigestArticleCandidateDTO]:
    """Public brief uses the same evidence/window rules, without reader interests."""
    rows = _query_candidate_rows(
        session, source_ids=source_ids, cutoff_at=cutoff_at,
        window_hours=policy.window_days * 24, **_value_filters(lane, policy),
    )
    provisional = source_catalog.provisional_source_ids(session)
    rows = [
        row for row in _reader_visible_rows(session, rows)
        if not (row[0].source_id or "").startswith(PRIVATE_SOURCE_PREFIX)
        and row[0].source_id not in provisional
        and (row[0].has_content or row[0].content_type == PODCAST_CONTENT_TYPE)
    ]
    return [c for c in _candidates_from_rows(session, rows) if value_lane_accepts(c, lane)]


def load_value_candidates(
    session: Session,
    *,
    lane: SelectionLane | str,
    source_ids: Sequence[str],
    followed_codes: Iterable[str],
    cutoff_at: dt.datetime,
    policy: ValueLanePolicy,
) -> list[DigestArticleCandidateDTO]:
    """「深度阅读」「播客精选」的候选池(issue #178 第三波):订阅池 ∪ 订阅外兴趣池,窗口按天。

    深度阅读 = 非播客、当前版本内容价值过线,再按推导出的内容类型留下论文 / 教程 / 观点 / 汇编;
    播客精选只接受逐字稿终评,按全文内容价值过线;简介初评不作整期推荐。订阅外候选
    与新闻通道同一套可见性过滤(私有源、隐藏源、公共日报记录一律不进)。
    """

    lane_value = str(getattr(lane, "value", lane))
    window_hours = policy.window_days * 24
    filters = _value_filters(lane_value, policy)
    pool: list[DigestArticleCandidateDTO] = []
    codes = sorted({str(code) for code in followed_codes if code})
    if source_ids:
        rows = _query_candidate_rows(
            session,
            source_ids=source_ids,
            cutoff_at=cutoff_at,
            window_hours=window_hours,
            **filters,  # type: ignore[arg-type]
        )
        pool.extend(_candidates_from_rows(session, rows, followed_codes=codes))
    if codes:
        rows = _query_candidate_rows(
            session,
            source_ids=None,
            cutoff_at=cutoff_at,
            window_hours=window_hours,
            interest_tag_codes=codes,
            exclude_source_ids=tuple(source_ids),
            **filters,  # type: ignore[arg-type]
        )
        rows = _reader_visible_rows(session, rows)
        pool.extend(_candidates_from_rows(session, rows, followed_codes=codes, subscribed=False))
    return [candidate for candidate in pool if value_lane_accepts(candidate, lane_value)]


def load_breaking_candidates(
    session: Session,
    *,
    cutoff_at: dt.datetime,
    window_hours: int = PERSONAL_DIGEST_BREAKING_WINDOW_HOURS,
    min_score: float,
) -> list[DigestArticleCandidateDTO]:
    """Reader-visible, cross-subscription pool for the breaking lane.

    Private ``user_rss_`` sources and the public daily brief record are excluded in
    SQL; hidden sources (reader-side takedown) are removed afterwards.  Candidates
    carry source role/shape so the selector can prefer official, non-social
    representatives.
    """

    rows = _query_candidate_rows(
        session,
        source_ids=None,
        cutoff_at=cutoff_at,
        window_hours=window_hours,
        min_score=min_score,
        exclude_content_types=(PODCAST_CONTENT_TYPE,),
    )
    rows = _reader_visible_rows(session, rows)
    meta = _source_role_and_shape(session, {article.source_id: article.content_type or "" for article, _a in rows})
    return _candidates_from_rows(session, rows, source_meta=meta)


def _candidates_from_rows(
    session: Session,
    rows: Sequence[tuple[ArticleRecord, ArticleAnalysisRecord]],
    *,
    source_meta: Mapping[str, tuple[str, str]] | None = None,
    followed_codes: Iterable[str] | None = None,
    subscribed: bool = True,
) -> list[DigestArticleCandidateDTO]:
    article_ids = [article.id for article, _analysis in rows]
    tag_codes, tag_snapshots = _tag_maps(session, article_ids)
    # 兴趣命中判据(v3.54):只认主标签或相关度过线的指派;followed_codes=None 时不算(旧口径全集)
    interest_codes = (
        _qualifying_interest_codes(tag_snapshots, article_ids)
        if followed_codes is not None else None
    )
    primary_ids = {
        analysis.primary_tag_id for _article, analysis in rows
        if analysis.primary_tag_id is not None
    }
    primary_codes = {
        tag.id: tag.code for tag in session.exec(
            select(CmsTagRecord).where(
                CmsTagRecord.id.in_(primary_ids),
                CmsTagRecord.status == TagStatus.ACTIVE.value,
            )
        ).all()
    } if primary_ids else {}
    # issue #121 事件层:一篇文章最多属于一个事件,按 article_ids 批量取所属事件 ID
    event_ids = _event_id_map(session, article_ids)
    candidates: list[DigestArticleCandidateDTO] = []
    meta = source_meta or {}
    source_kinds = source_default_kinds() if rows else {}
    for article, analysis in rows:
        try:
            genre = ContentGenre(analysis.content_genre or ContentGenre.OTHER.value)
        except ValueError:
            genre = ContentGenre.OTHER
        primary_code = primary_codes.get(analysis.primary_tag_id)
        is_podcast = (article.content_type or "") == PODCAST_CONTENT_TYPE
        role, shape = meta.get(
            article.source_id, ("media", PODCAST_SHAPE if is_podcast else "article")
        )
        if article.content_type == "social_post":
            shape = "social"   # 社交帖的数据形状是文章级事实,源元数据缺失或不一致时以它为准
        kind = _item_kind(article, analysis, source_kinds)
        content_value = recommendation_value(article.content_type, analysis)
        candidates.append(DigestArticleCandidateDTO(
            article_id=article.id,
            source_id=article.source_id,
            title=article.title,
            source_url=article.source_url,
            publish_date=article.publish_date,
            fetched_date=article.fetched_date,
            quality_score=float(analysis.quality_score),
            score_reason=analysis.score_reason,
            content_genre=genre,
            tag_codes=tag_codes.get(article.id, ()),
            primary_tag_code=primary_code,
            event_id=event_ids.get(article.id),
            source_role=role,
            content_shape=shape,
            subscribed=subscribed,
            interest_tag_codes=(
                interest_codes.get(article.id, ()) if interest_codes is not None else None
            ),
            content_kind=kind,
            content_value=content_value,
        ))
    return candidates


def _item_kind(
    article: ArticleRecord,
    analysis: ArticleAnalysisRecord | None,
    source_kinds: Mapping[str, str],
) -> str | None:
    """条目的内容类型(与阅读器列表同一推导:来源先验 → 数据结构 → 链接 → 模型类型 → 体裁)。"""

    return classify_item(
        source_id=article.source_id,
        source_url=article.source_url,
        content_type=article.content_type,
        content_genre=analysis.content_genre if analysis is not None else None,
        source_kinds=source_kinds,
        content_kind=getattr(analysis, "content_kind", None) if analysis is not None else None,
    ).kind


def _latest_revision(session: Session, username: str, report_date: str) -> int:
    value = session.exec(
        select(func.max(PersonalDigestEditionRecord.revision)).where(
            PersonalDigestEditionRecord.owner_username == username,
            PersonalDigestEditionRecord.report_date == report_date,
        )
    ).one()
    return int(value or 0)


def _latest_completed_edition(
    session: Session, username: str, report_date: str
) -> PersonalDigestEditionRecord | None:
    return session.exec(
        select(PersonalDigestEditionRecord).where(
            PersonalDigestEditionRecord.owner_username == username,
            PersonalDigestEditionRecord.report_date == report_date,
            PersonalDigestEditionRecord.status.in_((
                PersonalDigestStatus.READY.value,
                PersonalDigestStatus.DEGRADED.value,
            )),
        ).order_by(PersonalDigestEditionRecord.revision.desc())
    ).first()


def _latest_edition(
    session: Session, username: str, report_date: str
) -> PersonalDigestEditionRecord | None:
    return session.exec(
        select(PersonalDigestEditionRecord)
        .where(
            PersonalDigestEditionRecord.owner_username == username,
            PersonalDigestEditionRecord.report_date == report_date,
            PersonalDigestEditionRecord.status != PersonalDigestStatus.SUPERSEDED.value,
        )
        .order_by(PersonalDigestEditionRecord.revision.desc())
    ).first()


def _event_id_map(session: Session, article_ids: Iterable[str]) -> dict[str, int]:
    """article_id → 所属事件 ID(事件层当前归属;一篇最多属于一个事件)。"""

    ids = sorted({str(value) for value in article_ids if value})
    if not ids:
        return {}
    return {
        str(row.article_id): int(row.event_id)
        for row in session.exec(
            select(EventMemberRecord).where(EventMemberRecord.article_id.in_(ids))
        ).all()
    }


def _previous_edition_event_ids(session: Session, article_ids: Iterable[str]) -> set[int]:
    """此前版面各条目(任一分区)所属的事件:今天整个事件抑制(issue #103)。

    按事件层**当前**归属查,不读当时的快照——管理员事后合并 / 摘出会改归属,以改后的为准。
    """

    return set(_event_id_map(session, article_ids).values())


def _related_sources_by_event(
    session: Session, event_ids: Iterable[int | None]
) -> dict[int, list[dict[str, object]]]:
    """event_id → 读者可见成员链接(代表稿序),条目快照「另见 N 篇」的事实来源(issue #103)。"""

    from services.event_board import visible_member_links  # 延迟导入:避免服务层环引用

    return visible_member_links(session, event_ids, limit=RELATED_SOURCES_LIMIT + 1)


def _origin_events_by_event(
    session: Session, event_ids: Iterable[int | None]
) -> dict[int, dict[str, object]]:
    """event_id → 读者可见的起初事件 ``{event_id, title, first_report_at}``(issue #366)。"""

    from services.event_board import visible_origin_events  # 延迟导入:避免服务层环引用

    return visible_origin_events(session, event_ids)


def _stale_closed_event_articles(
    session: Session,
    candidates: Iterable[DigestArticleCandidateDTO],
    *,
    cutoff_at: dt.datetime,
    window_hours: int,
) -> set[str]:
    """窗口 2 迟到复述稿已被吸收进历史已关闭(closed)事件时,不再作为新早报条目回流(issue #366)。"""

    pool = list(candidates)
    event_ids = sorted({int(c.event_id) for c in pool if c.event_id is not None})
    if not event_ids:
        return set()
    window_start = _as_shanghai(cutoff_at) - dt.timedelta(hours=window_hours)
    closed_events: dict[int, EventRecord] = {}
    for offset in range(0, len(event_ids), 400):
        chunk = event_ids[offset:offset + 400]
        for ev in session.exec(
            select(EventRecord).where(EventRecord.id.in_(chunk), EventRecord.status == "closed")
        ).all():
            first_seen = _parse_datetime(ev.first_seen_at)
            if first_seen is not None and first_seen < window_start and ev.id is not None:
                closed_events[int(ev.id)] = ev
    if not closed_events:
        return set()
    return {
        c.article_id
        for c in pool
        if c.event_id is not None
        and int(c.event_id) in closed_events
        and c.article_id != closed_events[int(c.event_id)].representative_article_id
    }


def _recent_edition_article_ids(
    session: Session,
    username: str,
    report_date: str,
    *,
    editions: int = PERSONAL_DIGEST_VALUE_SUPPRESS_EDITIONS,
    lanes: Iterable[str] | None = None,
) -> set[str]:
    """读者此前 N 期(按日期,每天取最新的完成版)早报里出现过的文章;``lanes`` 给定时只取这些通道。

    「深度阅读」「播客精选」的窗口是 7 天,同一篇好文不该连着几天出现(issue #178 第三波);
    事件层跨期抑制看前两期(issue #103)。
    """

    if editions <= 0:
        return set()
    rows = session.exec(
        select(PersonalDigestEditionRecord).where(
            PersonalDigestEditionRecord.owner_username == username,
            PersonalDigestEditionRecord.report_date < report_date,
            PersonalDigestEditionRecord.status.in_((
                PersonalDigestStatus.READY.value,
                PersonalDigestStatus.DEGRADED.value,
            )),
        ).order_by(
            PersonalDigestEditionRecord.report_date.desc(),
            PersonalDigestEditionRecord.revision.desc(),
        )
    ).all()
    chosen: dict[str, int] = {}
    for edition in rows:
        if edition.id is None or edition.report_date in chosen:
            continue
        chosen[edition.report_date] = edition.id
        if len(chosen) >= editions:
            break
    if not chosen:
        return set()
    query = select(PersonalDigestItemRecord.article_id).where(
        PersonalDigestItemRecord.edition_id.in_(list(chosen.values())),
        PersonalDigestItemRecord.article_id.is_not(None),
    )
    lane_values = sorted({str(lane) for lane in (lanes or ())})
    if lane_values:
        query = query.where(PersonalDigestItemRecord.selection_lane.in_(lane_values))
    article_ids = session.exec(query).all()
    return {str(article_id) for article_id in article_ids if article_id}


def _previous_breaking_entities(
    session: Session,
    username: str,
    report_date: str,
    *,
    editions: int = PERSONAL_DIGEST_BREAKING_SUPPRESS_EDITIONS,
) -> list[frozenset[str]]:
    """Entity code sets of breaking headlines in the reader's last N completed dates.

    Suppression works by shared entity, so a three-day launch (post → rollout →
    long-form) tops the digest once instead of every morning.
    """

    if editions <= 0:
        return []
    rows = session.exec(
        select(PersonalDigestEditionRecord).where(
            PersonalDigestEditionRecord.owner_username == username,
            PersonalDigestEditionRecord.report_date < report_date,
            PersonalDigestEditionRecord.status.in_((
                PersonalDigestStatus.READY.value,
                PersonalDigestStatus.DEGRADED.value,
            )),
        ).order_by(
            PersonalDigestEditionRecord.report_date.desc(),
            PersonalDigestEditionRecord.revision.desc(),
        )
    ).all()
    chosen: dict[str, int] = {}
    for edition in rows:
        if edition.id is None or edition.report_date in chosen:
            continue
        chosen[edition.report_date] = edition.id
        if len(chosen) >= editions:
            break
    if not chosen:
        return []
    items = session.exec(
        select(PersonalDigestItemRecord).where(
            PersonalDigestItemRecord.edition_id.in_(list(chosen.values())),
            PersonalDigestItemRecord.selection_lane == SelectionLane.BREAKING.value,
        )
    ).all()
    result: list[frozenset[str]] = []
    for item in items:
        features = _json_mapping(item.ranking_features_json)
        codes = features.get("event_entity_codes")
        if isinstance(codes, list) and codes:
            result.append(frozenset(str(code) for code in codes))
    return result


def _items_for_edition(
    session: Session, edition_id: int | None
) -> tuple[PersonalDigestItemRecord, ...]:
    if edition_id is None:
        return ()
    return tuple(session.exec(
        select(PersonalDigestItemRecord).where(
            PersonalDigestItemRecord.edition_id == edition_id
        ).order_by(PersonalDigestItemRecord.position)
    ).all())



def _reuse_edition(
    session: Session,
    edition: PersonalDigestEditionRecord,
    *,
    first_open_at: dt.datetime | None,
    current: dt.datetime,
) -> PersonalDigestGenerationResult:
    first_open = _as_shanghai(first_open_at) if first_open_at else None
    if first_open is not None and edition.first_open_at is None:
        check_after = _parse_datetime(edition.check_after) or dt.datetime.combine(
            dt.date.fromisoformat(edition.report_date), dt.time(8, 30), SHANGHAI
        )
        edition.first_open_at = first_open.isoformat()
        edition.deadline_at = _first_open_deadline(first_open, check_after).isoformat()
        edition.updated_at = current.isoformat()
        session.add(edition)
        session.commit()
    return PersonalDigestGenerationResult(
        status=edition.status,  # type: ignore[arg-type]
        edition=edition,
        items=_items_for_edition(session, edition.id),
    )


def _snapshot(
    article: ArticleRecord,
    analysis: ArticleAnalysisRecord | None,
    tags: Sequence[dict[str, object]],
    *,
    source_name: str,
    display_tags: Sequence[dict[str, object]] | None = None,
    selection_reason: str,
    degraded: bool,
    subscribed: bool = True,
    content_kind: str | None = None,
    score_dimension: str | None = None,
    event_id: int | None = None,
    related_sources: Sequence[Mapping[str, object]] = (),
    origin_event: Mapping[str, object] | None = None,
) -> dict[str, object]:
    # issue #178 第三波:快照记下卡片显示哪个分(score_dimension)和内容价值。新闻通道显示新闻价值;
    # 「深度阅读」「播客精选」显示内容价值;播客没有新闻价值,任何分区里都显示内容价值(第二波投影)。
    projection = score_projection(
        content_type=article.content_type, kind=content_kind, analysis=analysis
    )
    is_podcast = (article.content_type or "") == PODCAST_CONTENT_TYPE
    if is_podcast and score_dimension == "content":
        projection["content_value"] = recommendation_value(article.content_type, analysis)
    dimension = score_dimension or ("content" if is_podcast else "news")
    return {
        "article_id": article.id,
        "title": article.title,
        "content_type": article.content_type,
        "source_id": article.source_id,
        "source_name": source_name,
        "source_url": article.source_url,
        "publish_date": article.publish_date,
        "fetched_date": article.fetched_date,
        # v3.45.1(issue #13):one_sentence_summary 取缔,summary 是唯一摘要;历史 edition
        # 快照里仍可能带该键,前端保留回退读取。
        "summary": analysis.summary if analysis else "",
        "quality_score": analysis.quality_score if analysis else None,
        "score_reason": analysis.score_reason if analysis else "",
        "content_genre": analysis.content_genre if analysis else None,
        "tags": list(tags),
        "display_tags": list(display_tags if display_tags is not None else tags),
        "selection_reason": selection_reason,
        "is_latest_update": degraded,
        # v3.54:是否在读者订阅面内(订阅外兴趣命中 / 订阅外头条为 False);快照事实,不随后来的订阅变
        "subscribed": subscribed,
        "content_kind": content_kind,
        "content_value": projection["content_value"],
        "content_value_reason": projection["content_value_reason"] or "",
        "score_dimension": dimension,
        "analysis_basis": analysis.analysis_basis if analysis else None,
        # issue #103:所属事件与编排时可见的同事件其它报道(「另见 N 篇」),不可变快照;
        # 历史快照无这两键,页面按缺省处理。
        "event_id": event_id,
        "related_sources": [dict(link) for link in related_sources],
        "origin_event": dict(origin_event) if isinstance(origin_event, Mapping) else None,
    }


_VALUE_LANES = frozenset({SelectionLane.READ.value, SelectionLane.LISTEN.value})


def _display_score(record: PersonalDigestItemRecord) -> float | None:
    """卡片上显示的那个分:「深度阅读」「播客精选」是内容价值,其余是新闻价值快照。"""

    if record.selection_lane in _VALUE_LANES:
        value = _json_mapping(record.ranking_features_json).get("content_value")
        return float(value) if isinstance(value, (int, float)) else None
    return record.quality_score_snapshot


def _assign_positions(records: list[PersonalDigestItemRecord]) -> None:
    """板块固定顺序 + 板块内分数降序(issue #74),原地重排并重写 ``position``。

    此前 position 是通道顺序的副产品(重大事件 → 兴趣 → 质量),前端按首次出现建组,板块顺序随
    当天最高分条目的体裁漂移,板块内命中兴趣的 6.6 也会排在质量通道的 8.0 之前。现在板块按
    ``SECTION_ORDER``,板块内按分数降序、缺分殿后、同分保持原序——前端网格的宽度跟分数走,
    要求板块头卡恒是板块最高分;重大事件板块此前按事件分 / 官方优先排,重排后同样分数降序。
    「深度阅读」「播客精选」按卡上显示的内容价值排(issue #178 第三波)。
    """

    def key(pair: tuple[int, PersonalDigestItemRecord]) -> tuple[object, ...]:
        index, record = pair
        score = _display_score(record)
        return (section_rank(record.section), score is None, -(score or 0.0), index)

    ordered = [record for _index, record in sorted(enumerate(records), key=key)]
    for position, record in enumerate(ordered):
        record.position = position
    records[:] = ordered


def _load_latest_fallback(
    session: Session,
    source_ids: Sequence[str],
    interests: Sequence[UserInterestDTO],
    *,
    limit: int,
    excluded_article_ids: Iterable[str] = (),
    excluded_event_ids: Iterable[int] = (),
    cutoff_at: dt.datetime | None = None,
    window_hours: int = PERSONAL_DIGEST_FALLBACK_WINDOW_HOURS,
) -> list[
    tuple[
        ArticleRecord,
        ArticleAnalysisRecord | None,
        tuple[str, ...],
        list[dict[str, object]],
        list[dict[str, object]],
    ]
]:
    """降级版面的「订阅源最新更新」:最新 ``limit`` 条,同事件只留最新一条、昨天上过的事件不出(issue #103)。"""

    if not source_ids or limit < 1:
        return []
    query = (
        select(ArticleRecord, ArticleAnalysisRecord)
        .join(
            ArticleAnalysisRecord,
            ArticleAnalysisRecord.article_id == ArticleRecord.id,
            isouter=True,
        )
        .where(
            ArticleRecord.source_id.in_(source_ids),
            ArticleRecord.source_id.notin_(sorted(source_catalog.system_source_ids())),
        )
    )
    excluded = sorted({str(value) for value in excluded_article_ids if str(value)})
    if excluded:
        query = query.where(ArticleRecord.id.notin_(excluded))
    # 多取几条再按事件去重,去重后仍不足 limit 就如实少出(不为凑数放回同事件)
    fetched = session.exec(
        query.order_by(ArticleRecord.publish_date.desc(), ArticleRecord.id.asc()).limit(limit * 3)
    ).all()
    event_ids = _event_id_map(session, [article.id for article, _analysis in fetched])
    stale_closed_events: dict[int, EventRecord] = {}
    if event_ids and cutoff_at is not None:
        window_start = _as_shanghai(cutoff_at) - dt.timedelta(hours=window_hours)
        unique_eids = sorted(set(event_ids.values()))
        for offset in range(0, len(unique_eids), 400):
            chunk = unique_eids[offset:offset + 400]
            for ev in session.exec(
                select(EventRecord).where(EventRecord.id.in_(chunk), EventRecord.status == "closed")
            ).all():
                first_seen = _parse_datetime(ev.first_seen_at)
                if first_seen is not None and first_seen < window_start and ev.id is not None:
                    stale_closed_events[int(ev.id)] = ev
    excluded_events = {int(value) for value in excluded_event_ids}
    seen_events: set[int] = set()
    rows: list[tuple[ArticleRecord, ArticleAnalysisRecord | None]] = []
    for article, analysis in fetched:
        event_id = event_ids.get(article.id)
        if event_id is not None:
            closed_ev = stale_closed_events.get(event_id)
            if closed_ev is not None and article.id != closed_ev.representative_article_id:
                continue
            if event_id in excluded_events or event_id in seen_events:
                continue
            seen_events.add(event_id)
        rows.append((article, analysis))
        if len(rows) >= limit:
            break
    article_ids = [article.id for article, _analysis in rows]
    tag_codes, tag_snapshots = _tag_maps(session, article_ids)
    analyses = {article.id: analysis for article, analysis in rows if analysis is not None}
    display_tags = load_display_tags(
        session,
        article_ids,
        analyses=analyses,
        canonical_tags=tag_snapshots,
    )
    result: list[tuple[ArticleRecord, ArticleAnalysisRecord | None, tuple[str, ...], list[dict[str, object]], list[dict[str, object]]]] = []
    for article, analysis in rows:
        codes = tag_codes.get(article.id, ())
        result.append((
            article,
            analysis,
            codes,
            tag_snapshots.get(article.id, []),
            display_tags.get(article.id, []),
        ))
    return result


_CREATION_GATE_GUARD = threading.Lock()
_CREATION_GATES: dict[tuple[str, str], threading.Lock] = {}


def _creation_gate(username: str, report_date: str) -> threading.Lock:
    key = (username, report_date)
    with _CREATION_GATE_GUARD:
        lock = _CREATION_GATES.get(key)
        if lock is None:
            lock = threading.Lock()
            _CREATION_GATES[key] = lock
        return lock


def ensure_first_personal_digest_edition(
    session: Session,
    username: str,
    *,
    report_date: str | None = None,
    now: dt.datetime | None = None,
    generation_reason: DigestGenerationReason | str = DigestGenerationReason.SCHEDULED,
    first_open_at: dt.datetime | None = None,
    scheduled_source_ids: Iterable[str] | None = None,
    allow_empty: bool = False,
) -> PersonalDigestGenerationResult:
    """Atomically reuse or create the first edition for a user/day.

    The scheduler, reader first-open, and admin ensure endpoint all enter
    through this guard.  In-process threads coordinate via ``_creation_gate``,
    SQLite ``BEGIN IMMEDIATE`` serializes across connections/processes, and the
    unique ``(owner_username, report_date, revision)`` constraint acts as the
    final database race fence.
    """
    current = _as_shanghai(now)
    day = report_date or current.date().isoformat()
    with _creation_gate(username, day):
        if session.in_transaction() and not (session.new or session.dirty or session.deleted):
            session.rollback()
        connection = session.connection()
        if connection.dialect.name == "sqlite" and not connection.in_nested_transaction():
            if connection.in_transaction():
                session.rollback()
                connection = session.connection()
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        query = select(PersonalDigestEditionRecord).where(
            PersonalDigestEditionRecord.owner_username == username,
            PersonalDigestEditionRecord.report_date == day,
        )
        if not allow_empty:
            query = query.where(
                PersonalDigestEditionRecord.status != PersonalDigestStatus.SUPERSEDED.value
            )
        existing = session.exec(
            query.order_by(PersonalDigestEditionRecord.revision.desc())
        ).first()
        if existing is not None:
            items = _items_for_edition(session, existing.id)
            session.commit()
            session.refresh(existing)
            for item in items:
                session.refresh(item)
            return PersonalDigestGenerationResult(
                status=existing.status,  # type: ignore[arg-type]
                edition=existing,
                items=items,
                created=False,
            )
        try:
            result = start_personal_digest_edition(
                session,
                username,
                report_date=day,
                now=current,
                generation_reason=generation_reason,
                first_open_at=first_open_at,
                scheduled_source_ids=scheduled_source_ids,
            )
            if result.edition is None and allow_empty:
                stamp = current.isoformat()
                edition = PersonalDigestEditionRecord(
                    owner_username=username,
                    report_date=day,
                    revision=1,
                    status=PersonalDigestStatus.PENDING.value,
                    check_after=stamp,
                    cutoff_at=stamp,
                    first_open_at=_as_shanghai(first_open_at).isoformat() if first_open_at else stamp,
                    created_at=stamp,
                    updated_at=stamp,
                    generation_reason=DigestGenerationReason.FIRST_OPEN.value,
                )
                session.add(edition)
                session.commit()
                session.refresh(edition)
                result = PersonalDigestGenerationResult(
                    status=PersonalDigestStatus.PENDING.value,  # type: ignore[arg-type]
                    edition=edition,
                )
            if session.in_transaction():
                session.commit()
                if result.edition is not None:
                    session.refresh(result.edition)
                    for item in result.items:
                        session.refresh(item)
            return PersonalDigestGenerationResult(
                status=result.status,
                edition=result.edition,
                items=result.items,
                created=result.edition is not None,
            )
        except IntegrityError:
            session.rollback()
            winner = session.exec(
                select(PersonalDigestEditionRecord)
                .where(
                    PersonalDigestEditionRecord.owner_username == username,
                    PersonalDigestEditionRecord.report_date == day,
                )
                .order_by(PersonalDigestEditionRecord.revision.desc())
            ).first()
            if winner is None:
                raise
            return PersonalDigestGenerationResult(
                status=winner.status,  # type: ignore[arg-type]
                edition=winner,
                items=_items_for_edition(session, winner.id),
                created=False,
            )


def start_personal_digest_edition(
    session: Session,
    username: str,
    *,
    report_date: str | None = None,
    now: dt.datetime | None = None,
    generation_reason: DigestGenerationReason | str = DigestGenerationReason.SCHEDULED,
    first_open_at: dt.datetime | None = None,
    scheduled_source_ids: Iterable[str] | None = None,
) -> PersonalDigestGenerationResult:
    """Persist a pending edition with its frozen permission/readiness scope.

    WP-4 can call this from schedule/ensure/rebuild handlers, poll readiness using
    the returned row, then pass its ``id`` to :func:`generate_personal_digest`.
    Ordinary ensure calls reuse the current lifecycle row; explicit interest,
    subscription or manual rebuild reasons allocate a new same-day revision.
    """

    current = _as_shanghai(now)
    report_date = report_date or current.date().isoformat()
    reason = DigestGenerationReason(
        str(getattr(generation_reason, "value", generation_reason))
    ).value
    if report_date != current.date().isoformat():
        existing = _latest_completed_edition(session, username, report_date)
        if existing is not None:
            return PersonalDigestGenerationResult(
                status=existing.status,  # type: ignore[arg-type]
                edition=existing,
                items=_items_for_edition(session, existing.id),
            )
        raise ValueError("个人早报只生成当天版本，历史日期保持不变")

    # Resolve the current permission boundary before reusing today's lifecycle
    # row.  In particular, removing the last subscription must not leave an
    # older pending/ready revision looking current simply because it was frozen
    # before the unsubscribe completed.
    scope = freeze_personal_digest_scope(
        session,
        username,
        as_of=current,
        scheduled_source_ids=scheduled_source_ids,
    )
    # v3.54「订阅 ∪ 兴趣」:订阅为空但设了兴趣,仍出报(只有兴趣半);两者都空才走空订阅分支
    if not scope.expected_source_ids and not _load_interests(session, username):
        # v3.51.1(issue #33 §5):退订到一个来源都不剩,今日已有的版本仍是不可变快照——
        # 普通打开(first_open)复用它并由 scope_stale 提示「下次编排生效」;只有显式
        # 重编/定时/系统触发才把当日版本清成 empty_subscriptions。
        if reason == DigestGenerationReason.FIRST_OPEN.value:
            existing = _latest_edition(session, username, report_date)
            if existing is not None:
                return _reuse_edition(
                    session, existing, first_open_at=first_open_at, current=current
                )
        stale_editions = list(
            session.exec(
                select(PersonalDigestEditionRecord).where(
                    PersonalDigestEditionRecord.owner_username == username,
                    PersonalDigestEditionRecord.report_date == report_date,
                    PersonalDigestEditionRecord.status != PersonalDigestStatus.SUPERSEDED.value,
                )
            ).all()
        )
        for previous in stale_editions:
            previous.status = PersonalDigestStatus.SUPERSEDED.value
            previous.generation_token = None
            previous.generation_lease_expires_at = None
            previous.desired_generation_reason = None
            previous.desired_requested_at = None
            previous.desired_first_open_at = None
            previous.updated_at = current.isoformat()
            session.add(previous)
        if stale_editions:
            session.commit()
        return PersonalDigestGenerationResult(status="empty_subscriptions", edition=None)

    existing = _latest_edition(session, username, report_date)
    if (
        reason == DigestGenerationReason.SUBSCRIPTION_CHANGED.value
        and existing is not None
        and _json_list(existing.expected_source_ids_json) == scope.expected_source_ids
    ):
        return _reuse_edition(
            session,
            existing,
            first_open_at=first_open_at,
            current=current,
        )
    if reason in REBUILD_REASON_VALUES and existing is not None:
        if existing.status == PersonalDigestStatus.GENERATING.value:
            edition, merged = _coalesce_generating_intent(
                session,
                existing,
                reason=reason,
                current=current,
                first_open_at=first_open_at,
            )
            if not merged:
                return start_personal_digest_edition(
                    session,
                    username,
                    report_date=report_date,
                    now=current,
                    generation_reason=reason,
                    first_open_at=first_open_at,
                    scheduled_source_ids=scheduled_source_ids,
                )
            return PersonalDigestGenerationResult(
                status=edition.status,  # type: ignore[arg-type]
                edition=edition,
                items=_items_for_edition(session, edition.id),
            )
        if existing.status == PersonalDigestStatus.PENDING.value:
            edition, merged = _refresh_pending_edition(
                session,
                existing,
                scope=scope,
                reason=reason,
                current=current,
                first_open_at=first_open_at,
            )
            if not merged:
                return start_personal_digest_edition(
                    session,
                    username,
                    report_date=report_date,
                    now=current,
                    generation_reason=reason,
                    first_open_at=first_open_at,
                    scheduled_source_ids=scheduled_source_ids,
                )
            return PersonalDigestGenerationResult(status="pending", edition=edition)

    if reason not in REBUILD_REASON_VALUES:
        if existing is not None:
            return _reuse_edition(
                session,
                existing,
                first_open_at=first_open_at,
                current=current,
            )

    first_open = _as_shanghai(first_open_at) if first_open_at else None
    report_day = dt.date.fromisoformat(report_date)
    check_after = dt.datetime.combine(report_day, dt.time(8, 30), SHANGHAI)
    interests = _load_interests(session, username)
    edition = PersonalDigestEditionRecord(
        owner_username=username,
        report_date=report_date,
        revision=_latest_revision(session, username, report_date) + 1,
        status=PersonalDigestStatus.PENDING.value,
        first_open_at=first_open.isoformat() if first_open else None,
        check_after=check_after.isoformat(),
        cutoff_at=current.isoformat(),
        deadline_at=(
            _first_open_deadline(first_open, check_after) if first_open
            else (check_after + dt.timedelta(minutes=15))
        ).isoformat(),
        expected_source_ids_json=_json(list(scope.expected_source_ids)),
        due_source_ids_json=_json(list(scope.due_source_ids)),
        source_state_snapshot_json=_json(dict(scope.source_state_snapshot)),
        policy_version=POLICY_VERSION,
        taxonomy_version=_taxonomy_version(session),
        interest_version=_interest_version(session, username),
        interest_snapshot_json=_serialize_interests(interests),
        generation_reason=reason,
        created_at=current.isoformat(),
        updated_at=current.isoformat(),
    )
    session.add(edition)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        # Another process created the same revision after our read. Re-enter
        # against that winner so this request's newer reason/scope is merged
        # into pending work or persisted as a generating desired intent.
        return start_personal_digest_edition(
            session,
            username,
            report_date=report_date,
            now=current,
            generation_reason=reason,
            first_open_at=first_open_at,
            scheduled_source_ids=scheduled_source_ids,
        )
    session.refresh(edition)
    # Rows from old deployments or a cross-process race can still leave an
    # older unfinished revision behind.  Fence it after the new revision is
    # durable; normal same-day triggers now coalesce pending work in place and
    # use the desired-intent fields while a revision is generating.
    older_pending = list(
        session.exec(
            select(PersonalDigestEditionRecord).where(
                PersonalDigestEditionRecord.owner_username == username,
                PersonalDigestEditionRecord.report_date == report_date,
                PersonalDigestEditionRecord.revision < edition.revision,
                PersonalDigestEditionRecord.status.in_([
                    PersonalDigestStatus.PENDING.value,
                    PersonalDigestStatus.GENERATING.value,
                ]),
            )
        ).all()
    )
    for previous in older_pending:
        previous.status = PersonalDigestStatus.SUPERSEDED.value
        previous.generation_token = None
        previous.generation_lease_expires_at = None
        previous.desired_generation_reason = None
        previous.desired_requested_at = None
        previous.desired_first_open_at = None
        previous.updated_at = current.isoformat()
        session.add(previous)
    if older_pending:
        session.commit()
    return PersonalDigestGenerationResult(status="pending", edition=edition)


def _supersede_predecessors(
    session: Session,
    username: str,
    report_date: str,
    revision: int,
    stamp: str,
) -> None:
    """同日更早的终态版本让位给刚发布的这一版(issue #343:当天只有一版可见)。

    被换下的版本要么是内容没到齐时编的,要么是按读者已改掉的偏好编的,要么是失败的;
    行与条目快照都不动,只是不再列出——按日期 + 版本号仍能精确读到。在途的更早版本
    (pending / generating)不在这里处理,它们各有自己的围栏。
    """

    session.exec(
        update(PersonalDigestEditionRecord)
        .where(
            PersonalDigestEditionRecord.owner_username == username,
            PersonalDigestEditionRecord.report_date == report_date,
            PersonalDigestEditionRecord.revision < revision,
            PersonalDigestEditionRecord.status.in_((
                PersonalDigestStatus.READY.value,
                PersonalDigestStatus.DEGRADED.value,
                PersonalDigestStatus.FAILED.value,
            )),
        )
        .values(
            status=PersonalDigestStatus.SUPERSEDED.value,
            generation_token=None,
            generation_lease_expires_at=None,
            updated_at=stamp,
        )
    )


def begin_immediate(session: Session) -> None:
    """先拿写锁再读(SQLite)。读完再升级成写,会撞上其间别的写者提交;换版、记意向、失败重试的
    「复核 + 写入」都要求两步之间没有别人插进来。与 ``ensure_first_personal_digest_edition`` 同一手法。
    """

    session.rollback()
    connection = session.connection()
    if connection.dialect.name == "sqlite" and not connection.in_nested_transaction():
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def request_preference_rebuild(
    session: Session,
    username: str,
    *,
    reason: DigestGenerationReason | str,
    now: dt.datetime | None = None,
    only_if_absent: bool = False,
) -> PersonalDigestEditionRecord | None:
    """读者改了兴趣 / 订阅:在今日的当前版本上记一条待落成的意向(issue #343)。

    不当场重编——连点几个标签、连订几个源,每次写入只把意向时刻往后推,停手后由巡检
    静置合并成一版(``personal_digest_refresh``)。今天还没有版本就什么都不记,首版本来
    就按最新的偏好编;当前偏好与这一版冻结的并无不同(原样重存、改了又改回)时不记。
    在途版本(pending / generating)同样只记意向:它落成之后巡检再按当时的偏好判要不要换。

    「读当前版 → 判是否落后 → 记意向」在同一个写事务里:换版也是持写锁发布的,两者互斥,
    意向不会记到刚被换下的版本上。已有更晚的意向(失败后退避到未来的那种)不提前;
    ``only_if_absent``(补扫用)时已有任何意向都不动。
    """

    current = _as_shanghai(now)
    reason_value = DigestGenerationReason(str(getattr(reason, "value", reason))).value
    if reason_value not in PREFERENCE_REASON_VALUES:
        raise ValueError("只接受兴趣 / 订阅变更")
    report_date = current.date().isoformat()
    marker = current.isoformat()
    begin_immediate(session)
    edition = _latest_edition(session, username, report_date)
    if edition is None or edition.id is None:
        session.rollback()
        return None
    in_flight = edition.status in {
        PersonalDigestStatus.PENDING.value,
        PersonalDigestStatus.GENERATING.value,
    }
    if not in_flight:
        freshness = edition_freshness(session, edition)
        if not (freshness["interest_stale"] or freshness["scope_stale"]):
            session.rollback()
            return edition
    existing = edition.desired_requested_at
    if existing and (only_if_absent or existing > marker):
        session.rollback()
        return edition
    written = session.exec(
        update(PersonalDigestEditionRecord)
        .where(
            PersonalDigestEditionRecord.id == edition.id,
            PersonalDigestEditionRecord.status == edition.status,
        )
        .values(
            desired_generation_reason=reason_value,
            desired_requested_at=marker,
        )
    )
    if written.rowcount != 1:
        # 持着写锁读到的行,更新不该落空;落空说明前提被破坏,别装作记上了。
        session.rollback()
        raise RuntimeError("个人早报偏好意向没有记上")
    session.commit()
    session.expire_all()
    return session.get(PersonalDigestEditionRecord, edition.id)


def materialize_desired_personal_digest_revision(
    session: Session,
    edition: PersonalDigestEditionRecord,
    *,
    now: dt.datetime | None = None,
) -> PersonalDigestGenerationResult | None:
    """Consume one persisted desired intent after its carrier is terminal.

    Creating/refreshing the next pending revision happens before the intent is
    cleared.  If the process stops between those commits, retrying only
    refreshes that pending row.  The conditional clear protects a newer trigger
    that races with this consumer.
    """

    if edition.status in {
        PersonalDigestStatus.PENDING.value,
        PersonalDigestStatus.GENERATING.value,
    }:
        return None
    marker = edition.desired_requested_at
    reason = edition.desired_generation_reason
    if not marker or not reason:
        return None
    current = _as_shanghai(now)
    newer = session.exec(
        select(PersonalDigestEditionRecord.id).where(
            PersonalDigestEditionRecord.owner_username == edition.owner_username,
            PersonalDigestEditionRecord.report_date == edition.report_date,
            PersonalDigestEditionRecord.revision > edition.revision,
        ).limit(1)
    ).first()
    if newer is not None:
        # A successor already proves the carrier was consumed (or superseded by
        # an even newer trigger). Never replay an older marker with a new clock.
        assert edition.id is not None
        session.exec(
            update(PersonalDigestEditionRecord)
            .where(
                PersonalDigestEditionRecord.id == edition.id,
                PersonalDigestEditionRecord.desired_requested_at == marker,
            )
            .values(
                desired_generation_reason=None,
                desired_requested_at=None,
                desired_first_open_at=None,
            )
        )
        session.commit()
        return None
    if edition.report_date != current.date().isoformat():
        # Desired state is only meaningful for "today"; never mutate history
        # after a restart crosses the local date boundary.
        assert edition.id is not None
        session.exec(
            update(PersonalDigestEditionRecord)
            .where(
                PersonalDigestEditionRecord.id == edition.id,
                PersonalDigestEditionRecord.desired_requested_at == marker,
            )
            .values(
                desired_generation_reason=None,
                desired_requested_at=None,
                desired_first_open_at=None,
            )
        )
        session.commit()
        return None
    first_open = _parse_datetime(edition.desired_first_open_at)
    result = start_personal_digest_edition(
        session,
        edition.owner_username,
        report_date=edition.report_date,
        now=current,
        generation_reason=reason,
        first_open_at=first_open,
    )
    assert edition.id is not None
    session.exec(
        update(PersonalDigestEditionRecord)
        .where(
            PersonalDigestEditionRecord.id == edition.id,
            PersonalDigestEditionRecord.desired_requested_at == marker,
        )
        .values(
            desired_generation_reason=None,
            desired_requested_at=None,
            desired_first_open_at=None,
        )
    )
    session.commit()
    return result



def mark_personal_digest_failed(
    session: Session,
    edition_id: int,
    error: str,
    *,
    generation_token: str | None = None,
) -> PersonalDigestEditionRecord:
    """Move a non-terminal lifecycle row to failed with a bounded error summary."""

    # The generation transaction may have flushed a terminal CAS plus partial
    # snapshots before a later exception.  Roll it back before reading lifecycle
    # state; otherwise the identity map can expose a phantom ``ready`` row.
    session.rollback()
    if generation_token is not None:
        failed_at = dt.datetime.now(SHANGHAI).isoformat()
        session.exec(
            update(PersonalDigestEditionRecord)
            .where(
                PersonalDigestEditionRecord.id == edition_id,
                PersonalDigestEditionRecord.status == PersonalDigestStatus.GENERATING.value,
                PersonalDigestEditionRecord.generation_token == generation_token,
            )
            .values(
                status=PersonalDigestStatus.FAILED.value,
                error=(error or "generation failed").strip()[:1000],
                generation_token=None,
                generation_lease_expires_at=None,
                updated_at=failed_at,
            )
        )
        session.commit()
        edition = session.get(PersonalDigestEditionRecord, edition_id)
        if edition is None:
            raise ValueError("个人早报版本不存在")
        return edition

    edition = session.get(PersonalDigestEditionRecord, edition_id)
    if edition is None:
        raise ValueError("个人早报版本不存在")
    if edition.status in {
        PersonalDigestStatus.READY.value,
        PersonalDigestStatus.DEGRADED.value,
        PersonalDigestStatus.SUPERSEDED.value,
    }:
        return edition
    if generation_token is not None and edition.generation_token != generation_token:
        return edition
    edition.status = PersonalDigestStatus.FAILED.value
    edition.error = (error or "generation failed").strip()[:1000]
    edition.generation_token = None
    edition.generation_lease_expires_at = None
    edition.updated_at = dt.datetime.now(SHANGHAI).isoformat()
    session.add(edition)
    session.commit()
    session.refresh(edition)
    return edition


def generate_personal_digest(
    session: Session,
    username: str,
    *,
    report_date: str | None = None,
    now: dt.datetime | None = None,
    generation_reason: DigestGenerationReason | str = DigestGenerationReason.SCHEDULED,
    first_open_at: dt.datetime | None = None,
    scheduled_source_ids: Iterable[str] | None = None,
    source_state_snapshot: Mapping[str, object] | None = None,
    frozen_scope: FrozenDigestScope | None = None,
    force_new_revision: bool = False,
    pending_edition_id: int | None = None,
    generation_token: str | None = None,
    sync_stale: bool = False,
    analysis_incomplete: bool = False,
    policy: DigestSelectionPolicy | None = None,
    execution_clock: Callable[[], dt.datetime] | None = None,
    localize_before_publish: bool = False,
    dry_run: bool = False,
    allow_empty: bool = False,
) -> PersonalDigestGenerationResult:
    """Generate and persist one immutable personal-digest edition.

    Normal ensure calls are idempotent.  Rebuild reasons (manual rebuild, the admin
    source-takedown fan-out; the legacy interest/subscription reasons are still
    accepted for the service contract — ``daily_brief_ready`` was retired by issue #74
    and is only kept as an enum value for historical rows) create a new same-day
    revision; an ``interest_changed`` request for a historical date is rejected so
    historical editions never move with today's preferences.  Since v3.51.1 reader
    interest/subscription edits no longer call in here at all — they surface as
    ``edition_freshness`` flags until the reader rebuilds or the next scheduled run.
    """

    if dry_run and pending_edition_id is not None:
        raise ValueError("试算不接受待生成版本")
    # 订阅外门槛 / 每源硬上限走管理面 KV(v3.54);显式传入 policy 的调用方(测试)不受影响
    policy = policy or selection_policy(session)
    current = _as_shanghai(now)
    report_date = report_date or current.date().isoformat()
    reason = str(getattr(generation_reason, "value", generation_reason))
    reason = DigestGenerationReason(reason).value
    if (
        reason == DigestGenerationReason.INTEREST_CHANGED.value
        and report_date != current.date().isoformat()
        and pending_edition_id is None
    ):
        raise ValueError("兴趣变化只允许重编排当天早报，历史日期保持不变")
    if report_date != current.date().isoformat() and pending_edition_id is None:
        existing = _latest_completed_edition(session, username, report_date)
        if existing is not None:
            return PersonalDigestGenerationResult(
                status=existing.status,  # type: ignore[arg-type]
                edition=existing,
                items=_items_for_edition(session, existing.id),
            )
        raise ValueError("个人早报只生成当天版本，历史日期保持不变")
    pending_edition = None
    if pending_edition_id is not None:
        pending_edition = session.get(PersonalDigestEditionRecord, pending_edition_id)
        if pending_edition is None or pending_edition.owner_username != username:
            raise ValueError("个人早报待生成版本不存在")
        if pending_edition.report_date != report_date:
            raise ValueError("个人早报待生成版本日期不匹配")
        if pending_edition.status == PersonalDigestStatus.PENDING.value or (
            pending_edition.status == PersonalDigestStatus.GENERATING.value
            and generation_token is None
        ):
            pending_edition, generation_token = claim_personal_digest_generation(
                session, pending_edition_id, now=current
            )
        if pending_edition.status != PersonalDigestStatus.GENERATING.value:
            return PersonalDigestGenerationResult(
                status=pending_edition.status,  # type: ignore[arg-type]
                edition=pending_edition,
                items=_items_for_edition(session, pending_edition.id),
            )
        if not generation_token or pending_edition.generation_token != generation_token:
            return PersonalDigestGenerationResult(
                status=pending_edition.status,  # type: ignore[arg-type]
                edition=pending_edition,
                items=_items_for_edition(session, pending_edition.id),
            )
        scope = FrozenDigestScope(
            expected_source_ids=_json_list(pending_edition.expected_source_ids_json),
            due_source_ids=_json_list(pending_edition.due_source_ids_json),
            source_state_snapshot=_json_mapping(pending_edition.source_state_snapshot_json),
        )
        reason = pending_edition.generation_reason
    else:
        scope = frozen_scope or freeze_personal_digest_scope(
            session, username, as_of=current, scheduled_source_ids=scheduled_source_ids
        )
    interests = (
        _deserialize_interests(pending_edition.interest_snapshot_json)
        if pending_edition is not None
        else _load_interests(session, username)
    )
    frozen_interest_version = pending_edition.interest_version if pending_edition is not None else _interest_version(session, username)
    followed_codes = _followed_codes(interests)
    # v3.54「订阅 ∪ 兴趣」:订阅为空但设了兴趣 → 只出兴趣半(interest_only);两者都空才空报
    interest_only = not scope.expected_source_ids
    # 订阅与兴趣都空:这一版没有可编的东西。直接生成默认不出版;``allow_empty``(issue #343:偏好被
    # 清空后的系统换版)与待生成版本(机器人接口的 allow_empty)照常落成一版——而且保证零条目:
    # 连不看订阅的「重大事件」也不放,「无订阅不出报」的口径不因多了一行空版而变。
    empty_prefs = interest_only and not interests
    if empty_prefs and pending_edition is None and not allow_empty:
        return PersonalDigestGenerationResult(status="empty_subscriptions", edition=None)
    if pending_edition is None and not force_new_revision and reason not in REBUILD_REASON_VALUES:
        existing = _latest_completed_edition(session, username, report_date)
        if existing is not None:
            return PersonalDigestGenerationResult(
                status=existing.status,  # type: ignore[arg-type]
                edition=existing,
                items=_items_for_edition(session, existing.id),
            )
    if interest_only:
        policy = interest_only_policy(policy)

    tag_display_names = _interest_display_names(session, interests)
    previous_article_ids = _recent_edition_article_ids(
        session, username, report_date, editions=EVENT_SUPPRESS_EDITIONS
    )
    # issue #103:前两期版面(任一分区)上过的事件今天在订阅 ∪ 兴趣池与降级回退整组抑制
    # (只看昨天会让 D+2 再出,方案 §13);被抑制的候选记下来,进编排说明行的 same_event_previous_day。
    # 升级例外(用户 2026-10-23 目检拍板):头条池只剔除前两期**以头条身份**出现过的事件——此前只是
    # 精选里一条低分稿、今天同事件出现够头条资格的报道(官方一手 / 多源印证)时,允许以头条出现,
    # 不然事件升级为重大新闻的那一刻会被整组抑制吞掉;既有的前两期实体抑制照旧叠加。
    previous_event_ids = _previous_edition_event_ids(session, previous_article_ids)
    previous_headline_event_ids = _previous_edition_event_ids(
        session,
        _recent_edition_article_ids(
            session, username, report_date,
            editions=EVENT_SUPPRESS_EDITIONS, lanes=(SelectionLane.BREAKING.value,),
        ),
    )
    # 分池记:订阅 ∪ 兴趣池的计数与 candidate_count 同范围进说明行;头条池另记全版口径(codex R1 P2)
    previous_event_dropped: set[str] = set()
    previous_event_dropped_breaking: set[str] = set()

    def _without_previous_events(
        pool: Iterable[DigestArticleCandidateDTO],
        dropped: set[str],
        *,
        suppressed: set[int],
    ) -> list[DigestArticleCandidateDTO]:
        kept: list[DigestArticleCandidateDTO] = []
        for candidate in pool:
            if candidate.event_id is not None and candidate.event_id in suppressed:
                dropped.add(candidate.article_id)
                continue
            kept.append(candidate)
        return kept

    def _load_union(window_hours: int) -> list[DigestArticleCandidateDTO]:
        """订阅池(兴趣 + 质量两通道)∪ 订阅外兴趣池(只进兴趣通道),排除前一日已用条目与其事件。"""

        pool = load_digest_candidates(
            session,
            scope.expected_source_ids,
            cutoff_at=current,
            window_hours=window_hours,
            followed_codes=followed_codes,
        )
        if followed_codes:
            pool.extend(load_interest_candidates(
                session,
                followed_codes=followed_codes,
                exclude_source_ids=scope.expected_source_ids,
                cutoff_at=current,
                window_hours=window_hours,
                min_score=policy.external_min_quality_score,
            ))
        _merge_custom_pool(pool, load_custom_interest_candidates(
            session, username=username, interests=interests,
            subscribed_source_ids=scope.expected_source_ids, cutoff_at=current,
            window_hours=window_hours, min_score=policy.min_quality_score,
        ))
        pool_without_prev = [
            candidate for candidate in pool if candidate.article_id not in previous_article_ids
        ]
        stale_closed = _stale_closed_event_articles(
            session, pool_without_prev, cutoff_at=current, window_hours=window_hours,
        )
        if stale_closed:
            previous_event_dropped.update(stale_closed)
            pool_without_prev = [c for c in pool_without_prev if c.article_id not in stale_closed]
        return _without_previous_events(
            pool_without_prev,
            previous_event_dropped,
            suppressed=previous_event_ids,
        )

    def _select(pool: Sequence[DigestArticleCandidateDTO]):
        return select_digest_articles(
            pool,
            interests,
            policy=policy,
            topic_codes_by_article=_topic_codes_by_article(
                session, [candidate.article_id for candidate in pool]
            ),
            tag_display_names=tag_display_names,
            source_display_names=source_display_names,
        )

    candidate_window_hours = PERSONAL_DIGEST_WINDOW_HOURS
    candidates = _load_union(candidate_window_hours)
    source_display_names = _source_display_names(
        session,
        sorted(set(scope.expected_source_ids) | {candidate.source_id for candidate in candidates}),
    )
    selections = _select(candidates)
    if len(selections) < policy.target_items:
        candidate_window_hours = PERSONAL_DIGEST_FALLBACK_WINDOW_HOURS
        candidates = _load_union(candidate_window_hours)
        source_display_names = _source_display_names(
            session,
            sorted(set(scope.expected_source_ids) | {candidate.source_id for candidate in candidates}),
        )
        selections = _select(candidates)

    # 「重大事件」通道(v3.50):跨订阅范围的头条位,额外于 target 之上。空订阅早已在
    # 上方返回,所以这里永远是「在已有早报之上加头条」,不是「无订阅也出报」。
    breaking_selections: list = []
    breaking_candidates: list[DigestArticleCandidateDTO] = []
    breaking_policy_value = breaking_policy(session)
    if breaking_policy_value.max_items > 0 and not empty_prefs:
        # 与订阅池同序:先按文章 id 排掉昨天用过的那篇,再做事件剔除(统计里昨天那篇不算「被事件抑制」)
        raw_breaking = [
            candidate for candidate in load_breaking_candidates(
                session,
                cutoff_at=current,
                window_hours=PERSONAL_DIGEST_BREAKING_WINDOW_HOURS,
                min_score=breaking_policy_value.min_score - breaking_policy_value.corroboration_slack,
            )
            if candidate.article_id not in previous_article_ids
        ]
        stale_breaking = _stale_closed_event_articles(
            session, raw_breaking, cutoff_at=current, window_hours=PERSONAL_DIGEST_BREAKING_WINDOW_HOURS,
        )
        if stale_breaking:
            previous_event_dropped_breaking.update(stale_breaking)
            raw_breaking = [c for c in raw_breaking if c.article_id not in stale_breaking]
        breaking_candidates = _without_previous_events(
            raw_breaking,
            previous_event_dropped_breaking,
            suppressed=previous_headline_event_ids,
        )
        if breaking_candidates:
            breaking_selections = select_breaking_events(
                breaking_candidates,
                policy=breaking_policy_value,
                previous_breaking_entities=_previous_breaking_entities(
                    session, username, report_date
                ),
                # 只排除前一日已用条目,不排除本期订阅域选中的文章:头条资格按全池判定,
                # 与读者是否订阅了该来源无关;已被订阅域选中的代表随后提级到头条位
                excluded_article_ids=previous_article_ids,
                subscribed_source_ids=scope.expected_source_ids,
                source_display_names=_source_display_names(
                    session,
                    sorted({candidate.source_id for candidate in breaking_candidates}),
                ),
                # 临时源(issue #262)不计入多源印证:同一件事用两个 id 推送不能凭空造出「两家报道」。
                uncorroborating_source_ids=source_catalog.provisional_source_ids(session),
            )

    # 订阅域里已选中的文章若成为头条代表,从精选里提级到头条位(不重复出现,也不算降级);
    # 空出的精选名额按同一策略重选补回——头条是额外于 target 之上的,不能占精选位。
    # issue #103:事件键跨通道共享——头条已代表的事件,兴趣 / 分数通道不再出同事件的另一篇
    # (提级的那篇自身同键,一并剔除)。
    promoted_ids = {selection.article_id for selection in breaking_selections}
    had_own_selections = bool(selections)
    breaking_by_id = {candidate.article_id: candidate for candidate in breaking_candidates}
    breaking_keys = {
        event_key(breaking_by_id[selection.article_id])
        for selection in breaking_selections
        if selection.article_id in breaking_by_id
    }
    breaking_event_ids = {
        breaking_by_id[selection.article_id].event_id
        for selection in breaking_selections
        if selection.article_id in breaking_by_id and breaking_by_id[selection.article_id].event_id is not None
    }
    if breaking_keys and any(event_key(candidate) in breaking_keys for candidate in candidates):
        remaining = [candidate for candidate in candidates if event_key(candidate) not in breaking_keys]
        selections = _select(remaining)

    # 「深度阅读」「播客精选」(issue #178 第三波,方案 §5.1):按内容价值的两个额外分区,不占新闻的
    # target;不与本期新闻通道重复,读者近 7 期早报出现过的不再出现。先于降级回退选出,回退的
    # 「订阅源最新更新」再避开它们。
    value_excluded = (
        {selection.article_id for selection in selections}
        | promoted_ids
        | _recent_edition_article_ids(session, username, report_date)
    )
    value_selections: dict[str, list] = {}
    value_stats: dict[str, dict[str, object]] = {}
    value_source_names: dict[str, str] = {}
    value_by_id: dict[str, DigestArticleCandidateDTO] = {}
    for value_lane in (SelectionLane.READ, SelectionLane.LISTEN):
        lane_policy = value_lane_policy(session, value_lane)
        lane_pool = (
            load_value_candidates(
                session,
                lane=value_lane,
                source_ids=scope.expected_source_ids,
                followed_codes=followed_codes,
                cutoff_at=current,
                policy=lane_policy,
            )
            if lane_policy.max_items > 0 and not empty_prefs else []
        )
        if lane_policy.max_items > 0:
            _merge_custom_pool(lane_pool, load_custom_interest_candidates(
                session, username=username, interests=interests,
                subscribed_source_ids=scope.expected_source_ids, cutoff_at=current,
                window_hours=lane_policy.window_days * 24,
                value_lane=value_lane, value_policy=lane_policy,
            ))
        lane_names = _source_display_names(
            session, sorted({candidate.source_id for candidate in lane_pool})
        )
        value_source_names.update(lane_names)
        value_by_id.update({candidate.article_id: candidate for candidate in lane_pool})
        picked = select_value_lane(
            lane_pool,
            interests,
            lane=value_lane,
            policy=lane_policy,
            excluded_article_ids=value_excluded,
            tag_display_names=tag_display_names,
            source_display_names=lane_names,
        )
        value_excluded.update(selection.article_id for selection in picked)
        value_selections[value_lane.value] = picked
        value_stats[value_lane.value] = {
            "candidate_count": len(lane_pool),
            "selected_count": len(picked),
            "min_value": lane_policy.min_value,
            "max_items": lane_policy.max_items,
            "window_days": lane_policy.window_days,
        }
    value_article_ids = {
        selection.article_id
        for picked in value_selections.values()
        for selection in picked
    }

    generated_at = current.isoformat()
    first_open = _as_shanghai(first_open_at) if first_open_at else None
    report_day = dt.date.fromisoformat(report_date)
    check_after = dt.datetime.combine(report_day, dt.time(8, 30), SHANGHAI)
    raw_source_snapshot = dict(source_state_snapshot or scope.source_state_snapshot)
    source_snapshot = {
        source_id: raw_source_snapshot.get(source_id, {})
        for source_id in scope.expected_source_ids
    }
    selection_degraded = not had_own_selections
    degraded_reason: str | None = None
    if selection_degraded:
        followed_map = {interest.ref.key: 1 for interest in interests}
        qualified_interest_exists = any(
            eligible_for_selection(candidate, policy=policy, followed=followed_map)
            and bool({i.ref.key for i in interests}.intersection(interest_keys_of(candidate)))
            for candidate in candidates
        )
        degraded_reason = (
            "insufficient_non_interest_content"
            if qualified_interest_exists
            else "no_qualified_content"
        )
    # v3.54(issue #33 §3):选篇统计,页面「编排说明行」的事实来源;只记事实不参与判定
    subscribed_set = set(scope.expected_source_ids)
    candidate_by_id = {candidate.article_id: candidate for candidate in candidates}
    own_selections = list(selections) if had_own_selections else []
    # issue #103:同事件合并计数 = 事件键已由本期某条(任一通道)代表的其它候选。说明行那句
    # 「N 篇里选出 M 篇,同事件合并 K 篇」的 N 是订阅 ∪ 兴趣池,K 必须同范围(codex R1 P2);
    # 含头条池 / 价值分区池的全版口径另记 *_all 供排障,页面不展示。
    pool_by_id = dict(candidate_by_id)
    for candidate in breaking_candidates:
        pool_by_id.setdefault(candidate.article_id, candidate)
    pool_by_id.update(value_by_id)
    selected_ids = {selection.article_id for selection in own_selections} | promoted_ids | value_article_ids
    selected_keys = {event_key(pool_by_id[aid]) for aid in selected_ids if aid in pool_by_id}

    def _merged_by_key(pool: Mapping[str, DigestArticleCandidateDTO]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for article_id, candidate in pool.items():
            if article_id in selected_ids:
                continue
            key = event_key(candidate)
            if key in selected_keys:
                counts[key] = counts.get(key, 0) + 1
        return counts

    merged_by_key = _merged_by_key(candidate_by_id)
    same_event_merged = sum(merged_by_key.values())
    same_event_merged_all = sum(_merged_by_key(pool_by_id).values())
    selection_stats = {
        "candidate_count": len(candidates),
        "subscribed_candidate_count": sum(1 for candidate in candidates if candidate.subscribed),
        "external_candidate_count": sum(1 for candidate in candidates if not candidate.subscribed),
        "window_hours": candidate_window_hours,
        "followed_count": len(interests),
        "selected_count": len(own_selections),
        "interest_hits": sum(1 for selection in own_selections if selection.matched_interest_codes or selection.matched_interest_refs),
        "interest_promoted_count": sum(selection.lane == SelectionLane.INTEREST.value for selection in own_selections),
        "interest_max_ratio": policy.interest_max_ratio,
        "external_hits": sum(
            1 for selection in own_selections
            if (selection.matched_interest_codes or selection.matched_interest_refs)
            and selection.article_id in candidate_by_id
            and not candidate_by_id[selection.article_id].subscribed
        ),
        "breaking_count": len(breaking_selections),
        # issue #103:同事件合并到代表条目的候选数;昨天版面上过的事件今天被整组抑制的候选数。
        # 不带后缀 = 订阅 ∪ 兴趣池(与 candidate_count 同范围,进说明行);*_all = 另含头条池 / 价值分区池
        "same_event_merged": same_event_merged,
        "same_event_merged_all": same_event_merged_all,
        "same_event_previous_day": len(previous_event_dropped),
        "same_event_previous_day_all": len(previous_event_dropped | previous_event_dropped_breaking),
        "interest_only": interest_only,
        "external_min_score": policy.external_min_quality_score,
        "external_per_source_max": policy.external_per_source_max,
        # issue #178 第三波:「深度阅读」「播客精选」各自的候选数 / 入选数 / 门槛 / 名额 / 窗口
        "read": value_stats[SelectionLane.READ.value],
        "listen": value_stats[SelectionLane.LISTEN.value],
    }
    revision = (
        pending_edition.revision
        if pending_edition is not None
        else _latest_revision(session, username, report_date) + 1
    )
    degraded = selection_degraded or sync_stale or analysis_incomplete
    final_status = PersonalDigestStatus.DEGRADED.value if degraded else PersonalDigestStatus.READY.value
    final_values = {
        "status": final_status,
        "generated_at": generated_at,
        "expected_source_ids_json": _json(list(scope.expected_source_ids)),
        "due_source_ids_json": _json(list(scope.due_source_ids)),
        "source_state_snapshot_json": _json(source_snapshot),
        "policy_version": POLICY_VERSION,
        "generation_reason": reason,
        "sync_stale": bool(sync_stale),
        "analysis_incomplete": bool(analysis_incomplete),
        "degraded_reason": degraded_reason,
        "selection_stats_json": _json(selection_stats),
        "error": None,
        "updated_at": generated_at,
        "generation_token": None,
        "generation_lease_expires_at": None,
    }
    fenced_publish = pending_edition is not None and (
        localize_before_publish or execution_clock is not None
    )
    has_custom = any(item.custom_interest_id is not None for item in interests)

    def interest_snapshot_stale() -> bool:
        # Keep the final ACL/fingerprint check and publication in one write
        # transaction, but never hold that lock across title localization.
        matches_stale = False
        if has_custom or frozen_interest_version < 0:
            custom_interest_service.lock_mutation(session)
            session.expire_all()
            custom_candidates = {
                aid: pool_by_id[aid] for aid in selected_ids
                if aid in pool_by_id and pool_by_id[aid].custom_interest_refs
            }
            current_match_map = {
                (article.id, str(condition.id)): match.fingerprint
                for match, condition, article in custom_interest_service.current_matches(
                    session, username, article_ids=list(custom_candidates)
                )
            }
            matches_stale = any(
                current_match_map.get((aid, ref.id))
                != candidate.custom_interest_evidence.get(ref.id, {}).get("fingerprint")
                for aid, candidate in custom_candidates.items()
                for ref in candidate.custom_interest_refs
            )
        live_version = _interest_version(session, username)
        return matches_stale or (live_version < 0 and live_version != frozen_interest_version)

    def restart_after_interest_change() -> PersonalDigestGenerationResult:
        assert pending_edition is not None
        session.exec(update(PersonalDigestEditionRecord).where(
            PersonalDigestEditionRecord.id == pending_edition.id,
            PersonalDigestEditionRecord.status == PersonalDigestStatus.GENERATING.value,
            PersonalDigestEditionRecord.generation_token == generation_token,
        ).values(
            status=PersonalDigestStatus.PENDING.value,
            interest_version=_interest_version(session, username),
            interest_snapshot_json=_serialize_interests(_load_interests(session, username)),
            generation_token=None, generation_lease_expires_at=None,
            updated_at=generated_at,
        ))
        session.commit()
        session.refresh(pending_edition)
        return PersonalDigestGenerationResult(status=pending_edition.status, edition=pending_edition)

    if not fenced_publish and interest_snapshot_stale():
        if pending_edition is not None:
            return restart_after_interest_change()
        session.rollback()
        raise ValueError("兴趣或匹配证据已更新，请重新编排")
    if pending_edition is not None:
        assert pending_edition.id is not None and generation_token is not None
        if first_open is not None:
            final_values["first_open_at"] = (
                pending_edition.first_open_at or first_open.isoformat()
            )
            final_values["deadline_at"] = pending_edition.deadline_at or (
                first_open + dt.timedelta(minutes=15)
            ).isoformat()
        if fenced_publish:
            edition = pending_edition
        else:
            claimed = session.exec(
                update(PersonalDigestEditionRecord)
                .where(
                    PersonalDigestEditionRecord.id == pending_edition.id,
                    PersonalDigestEditionRecord.status == PersonalDigestStatus.GENERATING.value,
                    PersonalDigestEditionRecord.generation_token == generation_token,
                    _interest_revision_condition(username, frozen_interest_version),
                )
                .values(**final_values)
            )
            if claimed.rowcount != 1:
                session.rollback()
                current_edition = session.get(PersonalDigestEditionRecord, pending_edition.id)
                if current_edition is None:
                    raise ValueError("个人早报版本不存在")
                return PersonalDigestGenerationResult(
                    status=current_edition.status,  # type: ignore[arg-type]
                    edition=current_edition,
                    items=_items_for_edition(session, current_edition.id),
                )
            session.expire_all()
            edition = session.get(PersonalDigestEditionRecord, pending_edition.id)
            assert edition is not None
    else:
        interests_json = _serialize_interests(interests)
        edition = PersonalDigestEditionRecord(
            owner_username=username,
            report_date=report_date,
            revision=revision,
            check_after=check_after.isoformat(),
            cutoff_at=current.isoformat(),
            first_open_at=first_open.isoformat() if first_open else None,
            deadline_at=(first_open + dt.timedelta(minutes=15)).isoformat() if first_open else None,
            taxonomy_version=_taxonomy_version(session),
            interest_version=_interest_version(session, username),
            interest_snapshot_json=interests_json,
            created_at=generated_at,
            **final_values,
        )
        if dry_run:
            # 试算(issue #343):只算不写。条目照常构建并排好位置后原样返回,
            # 不占版本号、不落任何行;占位 id 永不入库。
            edition.id = 0
        else:
            session.add(edition)
            session.flush()
    assert edition.id is not None

    # A generating edition is deliberately recoverable after a process restart.
    # The prior attempt may already have flushed or committed some snapshot rows
    # before it was interrupted.  Rebuild that non-terminal revision in place so
    # the unique (edition_id, position) key cannot strand it in `generating`.
    # This delete and the replacement inserts share the final transaction, so a
    # later failure restores the previous rows instead of losing the snapshot.
    if pending_edition is not None and not fenced_publish:
        existing_snapshot_ids = session.exec(
            select(PersonalDigestItemRecord.id).where(
                PersonalDigestItemRecord.edition_id == edition.id,
            )
        ).all()
        if existing_snapshot_ids:
            session.exec(
                delete(PersonalDigestItemRecord).where(
                    PersonalDigestItemRecord.edition_id == edition.id
                )
            )
            session.flush()

    item_records: list[PersonalDigestItemRecord] = []
    source_kinds = source_default_kinds()
    # issue #103:「另见 N 篇」= 编排时事件层里该事件的其它可见成员(代表稿序),写进不可变快照
    selected_event_ids = {pool_by_id[aid].event_id for aid in selected_ids if aid in pool_by_id}
    event_links = _related_sources_by_event(session, selected_event_ids)
    event_origins = _origin_events_by_event(session, selected_event_ids)

    def _related(event_id: int | None, article_id: str) -> list[dict[str, object]]:
        if event_id is None:
            return []
        return [
            link for link in event_links.get(int(event_id), [])
            if link.get("article_id") != article_id
        ][:RELATED_SOURCES_LIMIT]

    def _origin(event_id: int | None) -> dict[str, object] | None:
        if event_id is None:
            return None
        origin = event_origins.get(int(event_id))
        return dict(origin) if isinstance(origin, dict) else None

    def _event_features(candidate: DigestArticleCandidateDTO | None) -> dict[str, object]:
        if candidate is None:
            return {"event_id": None, "same_event_merged": 0}
        return {
            "custom_interest_refs": [ref.model_dump() for ref in candidate.custom_interest_refs],
            "custom_interest_evidence": candidate.custom_interest_evidence,
            "event_id": candidate.event_id,
            "same_event_merged": merged_by_key.get(event_key(candidate), 0),
        }

    if breaking_selections:
        breaking_ids = [selection.article_id for selection in breaking_selections]
        breaking_articles = {
            row.id: row for row in session.exec(
                select(ArticleRecord).where(ArticleRecord.id.in_(breaking_ids))
            ).all()
        }
        breaking_analyses = {
            row.article_id: row for row in session.exec(
                select(ArticleAnalysisRecord).where(ArticleAnalysisRecord.article_id.in_(breaking_ids))
            ).all()
        }
        _b_codes, breaking_tag_snapshots = _tag_maps(session, breaking_ids)
        breaking_display_tags = load_display_tags(
            session,
            breaking_ids,
            analyses=breaking_analyses,
            canonical_tags=breaking_tag_snapshots,
        )
        breaking_names = _source_display_names(
            session,
            sorted({article.source_id for article in breaking_articles.values()}),
        )
        for selection in breaking_selections:
            article = breaking_articles.get(selection.article_id)
            analysis = breaking_analyses.get(selection.article_id)
            if article is None or analysis is None:
                continue
            dto = breaking_by_id.get(selection.article_id)
            record = PersonalDigestItemRecord(
                edition_id=edition.id,
                article_id=article.id,
                position=len(item_records),
                section=BREAKING_SECTION,
                selection_lane=SelectionLane.BREAKING.value,
                quality_score_snapshot=analysis.quality_score,
                matched_interest_codes_json="[]",
                ranking_features_json=_json({
                    "policy_version": POLICY_VERSION,
                    "breaking": {
                        "basis": selection.breaking_basis,
                        "source_count": selection.breaking_source_count,
                        "subscribed": article.source_id in set(scope.expected_source_ids),
                    },
                    "event_entity_codes": list(selection.event_entity_codes),
                    **_event_features(dto),
                }),
                coverage_adjustments_json="[]",
                selection_reason=selection.selection_reason,
                snapshot_json=_json(_snapshot(
                    article,
                    analysis,
                    breaking_tag_snapshots.get(article.id, []),
                    source_name=breaking_names.get(article.source_id, article.source_id),
                    display_tags=breaking_display_tags.get(article.id, []),
                    selection_reason=selection.selection_reason,
                    degraded=False,
                    subscribed=article.source_id in subscribed_set,
                    content_kind=_item_kind(article, analysis, source_kinds),
                    event_id=dto.event_id if dto else None,
                    related_sources=_related(dto.event_id if dto else None, article.id),
                    origin_event=_origin(dto.event_id if dto else None),
                )),
                created_at=generated_at,
            )
            item_records.append(record)
    if had_own_selections:
        selection_by_id = {selection.article_id: selection for selection in selections}
        article_ids = list(selection_by_id)
        articles = {
            row.id: row for row in session.exec(
                select(ArticleRecord).where(ArticleRecord.id.in_(article_ids))
            ).all()
        }
        analyses = {
            row.article_id: row for row in session.exec(
                select(ArticleAnalysisRecord).where(ArticleAnalysisRecord.article_id.in_(article_ids))
            ).all()
        }
        _codes, tag_snapshots = _tag_maps(session, article_ids)
        display_tags = load_display_tags(
            session,
            article_ids,
            analyses=analyses,
            canonical_tags=tag_snapshots,
        )
        for position, selection in enumerate(selections, start=len(item_records)):
            article = articles.get(selection.article_id)
            analysis = analyses.get(selection.article_id)
            if article is None or analysis is None:
                continue
            in_scope = article.source_id in subscribed_set
            dto = candidate_by_id.get(selection.article_id)
            record = PersonalDigestItemRecord(
                edition_id=edition.id,
                article_id=article.id,
                position=position,
                section=section_for_genre(analysis.content_genre),
                selection_lane=str(getattr(selection.lane, "value", selection.lane)),
                quality_score_snapshot=analysis.quality_score,
                matched_interest_codes_json=_json(list(selection.matched_interest_codes)),
                ranking_features_json=_json({
                    "policy_version": POLICY_VERSION,
                    "subscribed": in_scope,
                    "selection_contribution": selection.selection_contribution,
                    **_event_features(dto),
                }),
                coverage_adjustments_json=_json(list(selection.coverage_adjustments)),
                selection_reason=selection.selection_reason,
                snapshot_json=_json(_snapshot(
                    article,
                    analysis,
                    tag_snapshots.get(article.id, []),
                    source_name=source_display_names.get(article.source_id, article.source_id),
                    display_tags=display_tags.get(article.id, []),
                    selection_reason=selection.selection_reason,
                    degraded=False,
                    subscribed=in_scope,
                    content_kind=_item_kind(article, analysis, source_kinds),
                    event_id=dto.event_id if dto else None,
                    related_sources=_related(dto.event_id if dto else None, article.id),
                    origin_event=_origin(dto.event_id if dto else None),
                )),
                created_at=generated_at,
            )
            item_records.append(record)
    else:
        latest = [] if empty_prefs else _load_latest_fallback(
            session,
            scope.expected_source_ids,
            interests,
            limit=PERSONAL_DIGEST_LATEST_FALLBACK_LIMIT,
            # 本期头条与其事件、以及窗口 2 吸收进历史 closed 事件的迟到复述稿一并排除
            excluded_article_ids=previous_article_ids | previous_event_dropped | value_article_ids | promoted_ids,
            excluded_event_ids=previous_event_ids | breaking_event_ids,
            cutoff_at=current,
            window_hours=candidate_window_hours,
        )
        fallback_event_ids = _event_id_map(session, [article.id for article, *_rest in latest])
        event_links.update(_related_sources_by_event(session, fallback_event_ids.values()))
        event_origins.update(_origin_events_by_event(session, fallback_event_ids.values()))
        for position, (article, analysis, codes, tags, display_tags) in enumerate(
            latest, start=len(item_records)
        ):
            qualifying = _qualifying_interest_codes({article.id: tags}, [article.id])[article.id]
            matched_codes = tuple(sorted(followed_codes.intersection(qualifying)))
            lane = (
                SelectionLane.INTEREST.value
                if matched_codes
                else SelectionLane.QUALITY.value
            )
            if matched_codes:
                display_name = tag_display_names.get(matched_codes[0], matched_codes[0])
                selection_reason = (
                    f"命中你的兴趣「{display_name}」；因非兴趣内容不足，"
                    "本条仅作为订阅源最新更新展示，不计入正式精选。"
                )
            else:
                selection_reason = "订阅源最新更新，不计入正式精选。"
            record = PersonalDigestItemRecord(
                edition_id=edition.id,
                article_id=article.id,
                position=position,
                section="订阅源最新更新",
                selection_lane=lane,
                quality_score_snapshot=analysis.quality_score if analysis else None,
                matched_interest_codes_json=_json(list(matched_codes)),
                ranking_features_json=_json({
                    "degraded": True,
                    "degraded_reason": degraded_reason,
                    "event_id": fallback_event_ids.get(article.id),
                }),
                coverage_adjustments_json="[]",
                selection_reason=selection_reason,
                snapshot_json=_json(_snapshot(
                    article,
                    analysis,
                    tags,
                    source_name=source_display_names.get(article.source_id, article.source_id),
                    display_tags=display_tags,
                    selection_reason=selection_reason,
                    degraded=True,
                    content_kind=_item_kind(article, analysis, source_kinds),
                    event_id=fallback_event_ids.get(article.id),
                    related_sources=_related(fallback_event_ids.get(article.id), article.id),
                    origin_event=_origin(fallback_event_ids.get(article.id)),
                )),
                created_at=generated_at,
            )
            item_records.append(record)
    if value_article_ids:
        value_ids = sorted(value_article_ids)
        value_articles = {
            row.id: row for row in session.exec(
                select(ArticleRecord).where(ArticleRecord.id.in_(value_ids))
            ).all()
        }
        value_analyses = {
            row.article_id: row for row in session.exec(
                select(ArticleAnalysisRecord).where(ArticleAnalysisRecord.article_id.in_(value_ids))
            ).all()
        }
        _v_codes, value_tag_snapshots = _tag_maps(session, value_ids)
        value_display_tags = load_display_tags(
            session,
            value_ids,
            analyses=value_analyses,
            canonical_tags=value_tag_snapshots,
        )
        for value_lane, section in (
            (SelectionLane.READ, READ_SECTION),
            (SelectionLane.LISTEN, LISTEN_SECTION),
        ):
            for selection in value_selections.get(value_lane.value, []):
                article = value_articles.get(selection.article_id)
                analysis = value_analyses.get(selection.article_id)
                if article is None or analysis is None:
                    continue
                in_scope = article.source_id in subscribed_set
                kind = _item_kind(article, analysis, source_kinds)
                dto = value_by_id.get(selection.article_id)
                snapshot = _snapshot(
                    article,
                    analysis,
                    value_tag_snapshots.get(article.id, []),
                    source_name=value_source_names.get(article.source_id, article.source_id),
                    display_tags=value_display_tags.get(article.id, []),
                    selection_reason=selection.selection_reason,
                    degraded=False,
                    subscribed=in_scope,
                    content_kind=kind,
                    score_dimension="content",
                    event_id=dto.event_id if dto else None,
                    related_sources=_related(dto.event_id if dto else None, article.id),
                    origin_event=_origin(dto.event_id if dto else None),
                )
                item_records.append(PersonalDigestItemRecord(
                    edition_id=edition.id,
                    article_id=article.id,
                    position=len(item_records),
                    section=section,
                    selection_lane=value_lane.value,
                    quality_score_snapshot=analysis.quality_score,
                    matched_interest_codes_json=_json(list(selection.matched_interest_codes)),
                    ranking_features_json=_json({
                        "policy_version": POLICY_VERSION,
                        "subscribed": in_scope,
                        "content_kind": kind,
                        "content_value": snapshot["content_value"],
                        "selection_contribution": selection.selection_contribution,
                        **_event_features(dto),
                    }),
                    coverage_adjustments_json="[]",
                    selection_reason=selection.selection_reason,
                    snapshot_json=_json(snapshot),
                    created_at=generated_at,
                ))
    # 落库前统一定位:板块固定顺序 + 板块内分数降序(issue #74)。记录在此之前刻意不 add 进
    # session——三段构建之间的查询会触发 autoflush,先按临时 position 写入再改写会在
    # (edition_id, position) 唯一键上互撞;集中添加让 INSERT 只带最终 position。
    _assign_positions(item_records)
    if dry_run:
        session.rollback()
        return PersonalDigestGenerationResult(
            status="degraded" if degraded else "ready",
            edition=None,
            items=tuple(item_records),
        )
    edition_id = edition.id

    def _frozen_payload() -> str:
        """机器人接口的投影,随发布一起固化(同 revision 输出恒定)。两条发布路径共用。"""

        from services.briefs_contract import adapt_edition

        return _json(adapt_edition({
            "report_date": report_date,
            "revision": revision,
            "status": final_values["status"],
            "generated_at": final_values["generated_at"],
            "degraded_reason": final_values["degraded_reason"],
            "sync_stale": final_values["sync_stale"],
            "analysis_incomplete": final_values["analysis_incomplete"],
            "selection_stats": selection_stats,
            "items": [
                {
                    "article_id": r.article_id,
                    "position": r.position,
                    "section": r.section,
                    "selection_lane": r.selection_lane,
                    "quality_score": r.quality_score_snapshot,
                    "selection_reason": r.selection_reason,
                    "snapshot": json.loads(r.snapshot_json),
                }
                for r in item_records
            ],
        }))

    if pending_edition is None and localize_before_publish:
        # 直接生成路径的「发布即定稿」(issue #343 的系统换版):调用方已持写锁、标题译文已备进
        # 文章缓存,这里只读缓存补标题(不调模型、不放锁),并把机器人投影写进同一行——终态、
        # 最终条目、投影与旧版让位在同一个事务里提交,读者与机器人都看不到「标题还没补」的一瞬。
        from services import personal_digest_titles as titles

        title_stats = titles.localize_edition_titles(
            session,
            edition,
            items=item_records,
            persist=False,
            include_failure_count=True,
            cache_only=True,
        )
        if title_stats.get("translation_failed"):
            final_values["degraded_reason"] = ";".join(
                filter(None, [final_values["degraded_reason"], "title_localization_fallback"])
            )
            final_values["status"] = PersonalDigestStatus.DEGRADED.value
            degraded = True
            edition.degraded_reason = final_values["degraded_reason"]
            edition.status = final_values["status"]
        edition.briefs_payload_json = _frozen_payload()
    if fenced_publish:
        assert edition_id is not None and generation_token is not None
        if localize_before_publish:
            from services import personal_digest_titles as titles

            try:
                stats = titles.localize_edition_titles(
                    session,
                    edition,
                    items=item_records,
                    persist=False,
                    include_failure_count=True,
                )
                if stats.get("translation_failed"):
                    final_values["degraded_reason"] = ";".join(
                        filter(None, [final_values["degraded_reason"], "title_localization_fallback"])
                    )
                    final_values["status"] = PersonalDigestStatus.DEGRADED.value
                    degraded = True
            except Exception:  # noqa: BLE001
                session.rollback()
                final_values["degraded_reason"] = ";".join(
                    filter(None, [final_values["degraded_reason"], "title_localization_failed"])
                )
                final_values["status"] = PersonalDigestStatus.DEGRADED.value
                degraded = True

        # Release the read snapshot before CAS so concurrent heartbeats or
        # lease takeovers in SQLite WAL are visible.
        session.rollback()
        committed_at = (execution_clock() if execution_clock else current).astimezone(SHANGHAI)
        if interest_snapshot_stale():
            return restart_after_interest_change()
        current_row = session.get(PersonalDigestEditionRecord, edition_id)
        if current_row is None:
            raise ValueError("个人早报版本不存在")
        if execution_clock is not None:
            from services.briefs_runtime import (
                _snapshot_cas_conditions,
                iso_shanghai,
                token_still_valid,
            )

            if not token_still_valid(current_row, generation_token, committed_at):
                session.rollback()
                return PersonalDigestGenerationResult(
                    status=current_row.status,  # type: ignore[arg-type]
                    edition=current_row,
                    items=_items_for_edition(session, edition_id),
                )
            stamp = iso_shanghai(committed_at)
            cas_conditions: list[Any] = _snapshot_cas_conditions(current_row)
        else:
            if (
                current_row.status != PersonalDigestStatus.GENERATING.value
                or current_row.generation_token != generation_token
            ):
                session.rollback()
                return PersonalDigestGenerationResult(
                    status=current_row.status,  # type: ignore[arg-type]
                    edition=current_row,
                    items=_items_for_edition(session, edition_id),
                )
            stamp = committed_at.isoformat()
            cas_conditions = [
                PersonalDigestEditionRecord.id == edition_id,
                PersonalDigestEditionRecord.status == PersonalDigestStatus.GENERATING.value,
                PersonalDigestEditionRecord.generation_token == generation_token,
            ]

        final_values["generated_at"] = stamp
        final_values["updated_at"] = stamp
        final_values["briefs_payload_json"] = _frozen_payload()
        claimed = session.exec(
            update(PersonalDigestEditionRecord)
            .where(*cas_conditions, _interest_revision_condition(username, frozen_interest_version))
            .values(**final_values)
        )
        if claimed.rowcount != 1:
            session.rollback()
            winner = session.get(PersonalDigestEditionRecord, edition_id)
            if winner is None:
                raise ValueError("个人早报版本不存在")
            return PersonalDigestGenerationResult(
                status=winner.status,  # type: ignore[arg-type]
                edition=winner,
                items=_items_for_edition(session, edition_id),
            )
        session.exec(
            delete(PersonalDigestItemRecord).where(
                PersonalDigestItemRecord.edition_id == edition_id
            )
        )
        for record in item_records:
            record.created_at = stamp
        session.expire_all()
        edition = session.get(PersonalDigestEditionRecord, edition_id)
        assert edition is not None

    # 与本版的发布同一事务:读者与机器人接口看到的「今天这一版」原子地换过去。
    _supersede_predecessors(
        session, username, report_date, revision, str(final_values["updated_at"])
    )
    session.add_all(item_records)
    try:
        session.commit()
    except IntegrityError:
        # Concurrent ensure/rebuild calls can race on the immutable
        # (owner, date, revision) key.  The database chooses one winner; the loser
        # returns that same edition instead of surfacing a transient 500.
        session.rollback()
        winner = session.exec(
            select(PersonalDigestEditionRecord).where(
                PersonalDigestEditionRecord.owner_username == username,
                PersonalDigestEditionRecord.report_date == report_date,
                PersonalDigestEditionRecord.revision == revision,
            )
        ).first()
        if winner is None:
            raise
        return PersonalDigestGenerationResult(
            status=winner.status,  # type: ignore[arg-type]
            edition=winner,
            items=_items_for_edition(session, winner.id),
        )
    session.refresh(edition)
    for item in item_records:
        session.refresh(item)
    return PersonalDigestGenerationResult(
        status="degraded" if degraded else "ready",
        edition=edition,
        items=tuple(item_records),
    )


__all__ = [
    "BREAKING_MAX_ITEMS_KEY",
    "BREAKING_MIN_SCORE_KEY",
    "EXTERNAL_MIN_SCORE_KEY",
    "EXTERNAL_PER_SOURCE_MAX_KEY",
    "FrozenDigestScope",
    "VALUE_LANE_KEYS",
    "breaking_policy",
    "selection_policy",
    "load_breaking_candidates",
    "load_interest_candidates",
    "load_value_candidates",
    "value_lane_policy",
    "PersonalDigestGenerationResult",
    "calculate_due_source_ids",
    "begin_immediate",
    "request_preference_rebuild",
    "freeze_personal_digest_scope",
    "generate_personal_digest",
    "materialize_desired_personal_digest_revision",
    "ensure_first_personal_digest_edition",
    "start_personal_digest_edition",
    "load_digest_candidates",
    "resolve_personal_digest_source_ids",
]
