"""Read-only source watch, reconstructed from durable local runs after restart.

One status per source, no notifications or edits to admission/permissions. Local
schedule health is separate from feed freshness and upstream synced snapshots.
"""

from __future__ import annotations

import datetime as dt
import json
import statistics

from sqlalchemy import case, func
from sqlmodel import select
from models.db import CollectionJobRecord, FetchRunRecord, SourceConfigRecord
from services.cron_expr import parse_cron_expr

UTC = dt.timezone.utc
DAY = 86400


def timestamp(value):
    try:
        value = dt.datetime.fromisoformat(value) if isinstance(value, str) else value
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    except (AttributeError, TypeError, ValueError):
        return None


def run_source_id():
    """Old generic fetchers kept their logical source in the job parameters."""
    source = case(
        (
            func.json_valid(FetchRunRecord.params_json) == 1,
            func.json_extract(FetchRunRecord.params_json, "$.source_id"),
        ),
        else_=None,
    )
    return func.coalesce(func.nullif(source, ""), FetchRunRecord.fetcher_id)


def watch_sources(session, metadata, *, now=None):
    now = now or dt.datetime.now(UTC)
    ids = [m["id"] for m in metadata]
    configs = {
        r.source_id: r
        for r in session.exec(select(SourceConfigRecord).where(SourceConfigRecord.source_id.in_(ids)))
    }
    # Bound the history returned for cadence, but keep the last scheduled
    # run of each job even when frequent manual runs fill the entire window.
    source_id = run_source_id()
    ranked = (
        select(
            FetchRunRecord.id,
            source_id.label("source_id"),
            func.row_number()
            .over(
                partition_by=source_id,
                order_by=(FetchRunRecord.started_at.desc(), FetchRunRecord.id.desc()),
            )
            .label("rank"),
        )
        .where(source_id.in_(ids))
        .subquery()
    )
    runs = session.exec(
        select(ranked.c.source_id, FetchRunRecord)
        .join(FetchRunRecord, ranked.c.id == FetchRunRecord.id)
        .where(ranked.c.rank <= 80)
    )
    grouped = {}
    for sid, run in runs:
        grouped.setdefault(sid, []).append(run)
    history, scheduled = {}, {}
    for sid, jid, first, last, tick in session.exec(
        select(
            source_id,
            FetchRunRecord.job_id,
            func.min(FetchRunRecord.started_at),
            func.max(FetchRunRecord.ended_at).filter(FetchRunRecord.saved_count > 0),
            func.max(FetchRunRecord.started_at).filter(FetchRunRecord.trigger_type == "scheduled"),
        )
        .where(source_id.in_(ids))
        .group_by(source_id, FetchRunRecord.job_id)
    ):
        start, end = history.get(sid, (None, None))
        history[sid] = (
            min(filter(None, [start, timestamp(first)]), default=None),
            max(filter(None, [end, timestamp(last)]), default=None),
        )
        if tick:
            scheduled.setdefault(sid, {})[jid] = timestamp(tick)
    schedules = {}
    for job in session.exec(select(CollectionJobRecord).where(CollectionJobRecord.is_active.is_(True))):
        if not job.cron_expr:
            continue
        try:
            members = json.loads(job.fetcher_ids_json)
        except (ValueError, TypeError):
            continue
        if isinstance(members, list):
            for sid in set(str(s) for s in members):
                schedules.setdefault(sid, []).append(job)
    return {
        m["id"]: source_watch(
            m,
            grouped.get(m["id"], []),
            schedules.get(m["id"], []),
            config=configs.get(m["id"]),
            now=now,
            history=history.get(m["id"]),
            scheduled=scheduled.get(m["id"], {}),
        )
        for m in metadata
    }


def source_watch(meta, runs, jobs, *, config=None, now=None, history=None, scheduled=None):
    now = now or dt.datetime.now(UTC)
    # Same source can belong to several jobs. Duplicate timestamps do not make
    # one empty poll look like a sustained outage.
    unique = {}
    for r in sorted(runs, key=lambda r: (r.started_at, r.id or 0), reverse=True):
        unique.setdefault(r.started_at, r)
    ordered = list(unique.values())
    latest = ordered[0] if ordered else None
    completed = [r for r in ordered if r.status in {"success", "failed"}]
    successful = [r for r in completed if r.status == "success"]
    arrivals = sorted(
        {timestamp(r.ended_at or r.started_at) for r in successful if r.saved_count > 0} - {None}
    )
    cadence = 7 * DAY if "newsletter" in str(meta.get("source_channel", "")) else DAY
    gaps = [(b - a).total_seconds() for a, b in zip(arrivals, arrivals[1:]) if b > a]
    if len(gaps) >= 2:
        cadence = max(cadence, statistics.median(gaps))
    last_content = history[1] if history else arrivals[-1] if arrivals else None
    empty_streak = 0
    for run in completed:
        if run.status != "success" or run.saved_count:
            break
        empty_streak += 1
    start = (
        last_content
        or (history[0] if history else None)
        or (timestamp(completed[-1].started_at) if completed else now)
    )
    stale = empty_streak >= 3 and (now - start).total_seconds() > 3 * cadence
    inactive = bool(meta.get("retired") or meta.get("bound") is False or config and not config.is_active)
    schedule = "disabled" if inactive else "not_scheduled"
    overdue = []
    if not inactive and jobs:
        schedule = "scheduled"
        for job in jobs:
            trigger = parse_cron_expr(job.cron_expr, timezone="Asia/Shanghai")
            if trigger is None:
                schedule = "invalid_schedule"
                continue
            # Evaluate each job separately: one running job cannot conceal a
            # second missing job. A newly edited schedule starts its own clock.
            last_run = (
                scheduled.get(job.id)
                if scheduled is not None
                else max(
                    (
                        timestamp(r.started_at)
                        for r in runs
                        if r.job_id == job.id and r.trigger_type == "scheduled"
                    ),
                    default=None,
                )
            )
            anchor = timestamp(job.updated_at) or now
            if last_run:
                anchor = max(anchor, last_run)
            due = trigger.get_next_fire_time(None, anchor + dt.timedelta(seconds=1))
            if due and due + dt.timedelta(seconds=300) < now:
                overdue.append({"job_id": job.id, "due_at": due.isoformat()})
        if overdue:
            schedule = "missed_schedule"
    state, label, alert = "not_scheduled", "未调度", False
    if schedule == "scheduled":
        state, label = "scheduled", "等待首次运行"
    if inactive:
        state, label = "disabled", "已停用"
    elif latest and latest.status == "running":
        state, label = "running", "运行中"
    elif latest and latest.status == "failed":
        message = (latest.error_message or "").lower()
        state = (
            "parse_failed"
            if any(x in message for x in ("解析", "parse", "feed 无效"))
            else "request_failed"
        )
        label, alert = ("解析失败" if state == "parse_failed" else "请求失败"), True
    elif schedule in {"missed_schedule", "invalid_schedule"}:
        state, label, alert = schedule, ("应跑未跑" if overdue else "调度无效"), True
    elif stale:
        state, label, alert = ("silent", "持续无新增", True)
    elif latest and latest.status == "success":
        if latest.saved_count > 0:
            state, label = "healthy", "正常产出"
        elif latest.fetched_count > 0 and latest.skipped_count > 0:
            state, label = "duplicates", "重复内容"
        else:
            state, label = "quiet", "暂未更新"
    recovery = {
        "parse_failed": "确认响应是有效的 RSS 或 Atom，排除登录页、拦截页和损坏的订阅文件。",
        "request_failed": "查看运行记录的请求错误，核对源地址、网络和访问限制后单独重试。",
        "missed_schedule": "核对下方任务的计划时间、调度进程和最近运行记录。",
        "invalid_schedule": "修正任务的定时表达式，再确认下次运行时间。",
        "silent": "对照来源最近发布时间和去重记录，确认是否停更或漏抓。",
    }
    return {
        "status": state,
        "label": label,
        "alert": alert,
        "alert_key": meta["id"] if alert else None,
        "schedule_status": schedule,
        "overdue_jobs": overdue,
        "last_content_at": last_content.isoformat() if last_content else None,
        "empty_streak": empty_streak,
        "baseline_seconds": cadence,
        "observed_runs": len(ordered),
        "recovery": recovery.get(state, ""),
    }
