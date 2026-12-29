import datetime as dt
import json

from sqlmodel import Session
from models.db import CollectionJobRecord, FetchRunRecord, SourceConfigRecord
from services.source_watch import source_watch, watch_sources
from storage.impl.db_storage import DatabaseStorage


def run(now, *, days=0, count=0, status="success", job_id=1, error=None):
    stamp = (now - dt.timedelta(days=days)).isoformat()
    return FetchRunRecord(
        fetcher_id="source",
        job_id=job_id,
        trigger_type="scheduled",
        started_at=stamp,
        ended_at=stamp,
        status=status,
        saved_count=count,
        fetched_count=count,
        error_message=error,
    )


def test_watch_distinguishes_empty_duplicate_failure_recovery_and_low_frequency():
    now = dt.datetime.now(dt.timezone.utc)
    meta = {"id": "source"}
    one = run(now)
    assert source_watch(meta, [one], [], now=now)["status"] == "quiet"
    one.fetched_count = one.skipped_count = 5
    assert source_watch(meta, [one], [], now=now)["status"] == "duplicates"
    series = [run(now, days=d) for d in (0, 1, 2, 3, 4)]
    assert source_watch(meta, series, [], now=now)["status"] == "silent"
    assert source_watch({**meta, "source_channel": "newsletter_rss"}, series, [], now=now)["alert"] is False
    assert source_watch(meta, [series[0]] * 5, [], now=now)["alert"] is False
    for message, state in [
        ("RSS/Atom 请求失败 HTTP 404", "request_failed"),
        ("RSS 解析失败", "parse_failed"),
    ]:
        failed = run(now, status="failed", error=message)
        assert source_watch(meta, [failed], [], now=now)["status"] == state
    assert source_watch(meta, [run(now, count=2), *series[1:]], [], now=now)["status"] == "healthy"
    assert source_watch(meta, [], [], now=now)["schedule_status"] == "not_scheduled"
    cfg = SourceConfigRecord(source_id="source", is_active=False)
    assert source_watch(meta, series, [], config=cfg, now=now)["status"] == "disabled"


def test_watch_each_job_and_restart_deduplicate_one_source(tmp_path):
    now = dt.datetime.now(dt.timezone.utc)
    stamp = (now - dt.timedelta(days=4)).isoformat()
    store = DatabaseStorage(f"sqlite:///{tmp_path / 'watch.db'}")
    with Session(store.engine) as session:
        for jid in (1, 2):
            session.add(
                CollectionJobRecord(
                    id=jid,
                    name=f"job{jid}",
                    cron_expr="* * * * *",
                    fetcher_ids_json=json.dumps(["source", "source"]),
                    created_at=stamp,
                    updated_at=stamp,
                )
            )
        session.add(run(now, job_id=1, count=1))
        session.commit()
        first = watch_sources(session, [{"id": "source"}], now=now)
    store.engine.dispose()
    with Session(store.engine) as session:
        second = watch_sources(session, [{"id": "source"}], now=now)
        assert first == second
        assert list(first) == ["source"]
        assert first["source"]["status"] == "missed_schedule"
        assert first["source"]["overdue_jobs"][0]["job_id"] == 2
        session.add(run(now, job_id=2, count=1))
        session.commit()
        assert watch_sources(session, [{"id": "source"}], now=now)["source"]["alert"] is False


def test_watch_retains_silence_beyond_bounded_run_window(tmp_path):
    now = dt.datetime.now(dt.timezone.utc)
    store = DatabaseStorage(f"sqlite:///{tmp_path / 'quiet.db'}")
    with Session(store.engine) as session:
        session.add(run(now, days=40, count=1))
        for i in range(100):
            session.add(run(now, days=i / 24))
        session.commit()
        watch = watch_sources(session, [{"id": "source", "source_channel": "newsletter_rss"}], now=now)[
            "source"
        ]
        assert watch["status"] == "silent" and watch["observed_runs"] == 80


def test_generic_source_history_is_isolated_and_bad_parameters_do_not_break_watch(tmp_path):
    now = dt.datetime.now(dt.timezone.utc)
    store = DatabaseStorage(f"sqlite:///{tmp_path / 'generic.db'}")
    with Session(store.engine) as session:
        for sid in ("one", "two", None):
            record = run(now, count=1 if sid == "one" else 0)
            record.fetcher_id = "generic_rss"
            record.params_json = json.dumps({"source_id": sid}) if sid else "{"
            session.add(record)
        session.commit()
        watches = watch_sources(session, [{"id": "one"}, {"id": "two"}], now=now)
        assert watches["one"]["status"] == "healthy"
        assert watches["two"]["status"] == "quiet"
        assert all(w["observed_runs"] == 1 for w in watches.values())


def test_new_schedule_is_pending_and_manual_activity_cannot_mask_missed_runs():
    now = dt.datetime.now(dt.timezone.utc)
    job = CollectionJobRecord(id=1, name="daily", cron_expr="* * * * *", updated_at=now.isoformat())
    meta = {"id": "source"}
    assert source_watch(meta, [], [job], now=now)["status"] == "scheduled"
    job.updated_at = (now - dt.timedelta(hours=1)).isoformat()
    manual = run(now, count=1)
    manual.trigger_type = "manual"
    assert source_watch(meta, [manual], [job], now=now)["status"] == "missed_schedule"
    job.cron_expr = "0 25 * * *"
    assert source_watch(meta, [], [job], now=now)["status"] == "invalid_schedule"
