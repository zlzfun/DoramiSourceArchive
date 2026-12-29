"""Two reader product journeys with body-bound controlled semantic verdicts.

Fixtures are fictional. The fake is a test oracle, never a recommendation rule.
"""

import datetime as dt
import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select
from config import LLMConfig
from models.db import (
    AppSettingRecord,
    ArticleRecord,
    ArticleAnalysisRecord,
    UserRecord,
    SourceConfigRecord,
    PodcastTextArtifactRecord,
    PodcastTextPublicationRecord,
    PersonalDigestEditionRecord,
    PersonalDigestItemRecord,
)
from services import accounts, custom_interests as custom, interest_governance_llm as bridge
from services import personal_digest as digest, source_visibility
from services.interest_evidence_windows import validate_semantic_verdict
from tests.test_reader_interests import _make_app, _login
from tests.test_custom_interest_semantic_scans import trusted_fake

FIXTURE = Path(__file__).parent / "fixtures/reader_personalization.json"
ENTERPRISE = "关注企业内网智能体的部署、权限、审计和真实工程实践。排除纯融资宣传、采购猜测与顺带提及。"
SCIENCE = "关注用 AI 建立科学预测模型与仿真方法，需有训练、验证或实验依据。排除三维美术资产与游戏网格生成。"


def definition(requirement, name):
    return {
        "name": name,
        "condition": {
            "match_mode": "topic",
            "all_of": [],
            "exclude": [],
            "semantic_intent": {"version": 1, "requirement": requirement, "negative_examples": []},
        },
        "status": "active",
    }


def seed_pool(sink, *, include_new=False):
    now = dt.datetime.now(dt.timezone.utc)
    samples = json.loads(FIXTURE.read_text())["articles"]
    with Session(sink.engine) as s:
        for sample in samples:
            if sample["id"] == "a04" and not include_new:
                continue
            if s.get(ArticleRecord, sample["id"]):
                continue
            sid = "user_rss_other" if sample["scope"] == "private_reader_b" else sample["source"]
            if not s.get(SourceConfigRecord, sid):
                s.add(
                    SourceConfigRecord(
                        source_id=sid,
                        name=sample["source"],
                        source_type="rss",
                        owner_username="bob" if sample["scope"] == "private_reader_b" else "",
                        fetcher_id="generic_rss",
                        url="https://example.test/feed",
                        is_active=True,
                        admission_status="admitted",
                        ai_analysis_enabled=True,
                        created_at=now.isoformat(),
                        updated_at=now.isoformat(),
                    )
                )
                s.flush()
            stamp = (now - dt.timedelta(hours=sample["hours_before_edition"])).isoformat()
            podcast = sample.get("shape") == "podcast"
            s.add(
                ArticleRecord(
                    id=sample["id"],
                    source_id=sid,
                    title=sample["title"],
                    content_type="podcast_episode" if podcast else "rss_article",
                    source_url="https://example.test/" + sample["id"],
                    content=sample["content"],
                    has_content=True,
                    publish_date=stamp,
                    fetched_date=stamp,
                    extensions_json=json.dumps({"duration_seconds": 1800} if podcast else {}),
                )
            )
            s.flush()
            s.add(
                ArticleAnalysisRecord(
                    article_id=sample["id"],
                    status="succeeded",
                    tagging_status="succeeded",
                    quality_score=sample["score"],
                    summary=sample["content"],
                    content_genre="industry_news",
                    analysis_basis="asr_transcript" if podcast else "article_content",
                    podcast_final_score=sample["score"] if podcast else None,
                    podcast_value=8.4 if podcast else None,
                    analyzed_at=now.isoformat(),
                    created_at=now.isoformat(),
                    updated_at=now.isoformat(),
                )
            )
            if podcast:
                transcript = json.dumps(
                    {
                        "text": sample["transcript"],
                        "language": "zh",
                        "audio_duration_ms": 1000,
                        "segments": [
                            {"text": sample["transcript"], "start_ms": 0, "end_ms": 1000, "words": []}
                        ],
                    },
                    ensure_ascii=False,
                )
                aid = "transcript-" + sample["id"]
                s.add(
                    PodcastTextArtifactRecord(
                        id=aid,
                        episode_id=sample["id"],
                        kind="normalized_transcript",
                        inline_text=transcript,
                        content_hash=hashlib.sha256(transcript.encode()).hexdigest(),
                        authority_id="local-test",
                        language="zh",
                        version=1,
                        created_at=now.isoformat(),
                    )
                )
                s.flush()
                s.add(
                    PodcastTextPublicationRecord(
                        identity=sample["id"] + ":normalized_transcript",
                        episode_id=sample["id"],
                        kind="normalized_transcript",
                        artifact_id=aid,
                        authority_id="local-test",
                        status="published",
                        published_at=now.isoformat(),
                        updated_at=now.isoformat(),
                    )
                )
        s.commit()
    return samples


def setup_journey(monkeypatch, tmp_path):
    app, sink = _make_app(monkeypatch, tmp_path, "journey.db")
    monkeypatch.setattr(
        bridge,
        "resolve_llm_config",
        lambda _: LLMConfig(base_url="http://127.0.0.1:19341/mock", api_key="controlled", model="fixture"),
    )
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    with Session(sink.engine) as s:
        for name in ("alice", "bob"):
            s.add(
                UserRecord(
                    username=name,
                    password_hash=accounts.hash_password(name),
                    role="user",
                    is_active=True,
                    ai_beta_enabled=True,
                    created_at=now,
                    updated_at=now,
                )
            )
            s.add(AppSettingRecord(key=f"{app.DEFAULTS_SEEDED_KEY_PREFIX}:{name}", value="preseeded"))
        for key in ("personal_digest_enabled", "ai_beta_global_enabled"):
            row = s.get(AppSettingRecord, key) or AppSettingRecord(key=key)
            row.value = "true"
            s.add(row)
        s.commit()
    samples = seed_pool(sink)
    with Session(sink.engine) as s:
        source_visibility.set_source_hidden(s, "sample-x02", True)
    # TestClient without lifespan: no background collection/paid services.
    client = TestClient(app.app)
    for name in ("alice", "bob"):
        _login(client, name, name)
        for sample in samples:
            if sample["scope"] == "subscribed":
                response = client.post(f"/api/reader/sources/{sample['source']}/subscribe")
                assert response.status_code == 200, response.text
    return app, sink, client


def controlled_verdict(*, username, payload):
    text = "\n".join(span["text"] for w in payload["evidence_windows"] for span in w["spans"])
    requirement = payload["intent"]["condition"]["semantic_intent"]["requirement"]
    # Body-level test oracle; no article IDs, names or expected output lists.
    if "科学预测" in requirement:
        core = (
            any(word in text for word in ("神经网络", "扩散网络"))
            and any(word in text for word in ("实验", "测试集"))
            and "网格" not in text
        )
        mention = False
    else:
        core = any(word in text for word in ("内网", "公司内部", "知识助手", "隔离网", "财务部门")) and any(
            word in text for word in ("权限", "审计", "批准", "审批", "白名单")
        )
        mention = "顺带" in text
        core = (
            core
            and not any(word in text for word in ("仅披露融资", "采购和组织", "暂无进一步"))
            and not mention
        )
    outcome = "core" if core else "mention" if mention else "no_match"
    span = payload["evidence_windows"][0]["spans"][0]["span_id"]
    positive = outcome in ("core", "mention")
    return validate_semantic_verdict(
        payload,
        {
            "outcome": outcome,
            "scope": "main" if core else "aside",
            "reason": "受控样本正文主旨核验",
            "missing_group_indexes": [],
            "evidence": [{"kind": "text", "span_id": span, "group_indexes": []}] if positive else [],
            "intent_assessment": {
                "verdict": "satisfied" if positive else "not_satisfied",
                "reason": "仅依据提供的原文",
                "evidence_span_ids": [span],
                "negative_example_indexes": [],
            },
        },
    )


def list_hits(client, user):
    _login(client, user, user)
    response = client.get(
        "/api/articles",
        params={
            "interest_scope": "only",
            "interest_kinds": "custom",
            "include_total": "true",
            "include_content": "false",
            "with_interest": "true",
            "limit": 100,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def edition(client, user):
    _login(client, user, user)
    response = client.post("/api/reader/briefs/today/ensure")
    assert response.status_code == 200, response.text
    return response.json()["edition"]


def regular(edition):
    return [item for item in edition["items"] if item["selection_lane"] in ("quality", "interest")]


def test_two_reader_natural_discovery_evidence_and_next_edition(monkeypatch, tmp_path):
    app, sink, client = setup_journey(monkeypatch, tmp_path)
    baseline = {user: edition(client, user) for user in ("alice", "bob")}
    assert len(regular(baseline["alice"])) == 10
    assert {i["article_id"] for i in regular(baseline["alice"])} == {
        i["article_id"] for i in regular(baseline["bob"])
    }
    saved = {}
    for user, requirement, name in [("alice", ENTERPRISE, "企业内网"), ("bob", SCIENCE, "科学建模")]:
        _login(client, user, user)
        body = definition(requirement, name)
        preview = client.post("/api/reader/interests/custom/preview", json=body)
        assert preview.status_code == 200 and preview.json()["status"] == "semantic_verification_required"
        response = client.post("/api/reader/interests/custom", json=body)
        assert response.status_code == 200, response.text
        saved[user] = response.json()["item"]
        assert not list_hits(client, user)["items"]  # candidate != confirmed
    assert client.put(
        f"/api/reader/interests/custom/{saved['alice']['id']}", json=definition(ENTERPRISE, "stolen")
    ).status_code in (404, 422)
    seed_pool(sink, include_new=True)  # new arrival after saving; earlier content retained
    verifier = trusted_fake(sink, controlled_verdict)
    # Normal discovery, no candidate_pairs or evidence injection. Advance the
    # worker clock rather than wait five minutes per production idle interval.
    now = dt.datetime.now(dt.timezone.utc)
    for tick in range(12):
        custom.run_match_cycle(
            sink.engine, now=now + dt.timedelta(minutes=5 * tick), semantic_verifier=verifier
        )
    hits = {user: list_hits(client, user) for user in ("alice", "bob")}
    aids = {user: {a["id"] for a in payload["items"]} for user, payload in hits.items()}
    assert {"q01", "a01", "a02", "a03", "a04", "p01"} <= aids["alice"], aids
    assert {"q04", "s01", "s02", "s03", "s04"} <= aids["bob"], aids
    assert not aids["alice"] & aids["bob"]
    assert not {"q06", "q07", "x01", "x02", "x03", "x04"} & aids["alice"]
    assert "q05" not in aids["bob"]  # 3D assets are not scientific modeling
    for user in ("alice", "bob"):
        _login(client, user, user)
        for aid in aids[user]:
            detail = client.get(f"/api/articles/{aid}", params={"with_interest": "true"}).json()
            matches = detail.get("interest_matches", [])
            assert matches and all(m["evidence"]["quotes"] for m in matches), detail
    # Scheduled edition creation/generation entry, using the unchanged candidate
    # pool and normal frozen-scope selection, distinct from the worker clock test.
    from api.routers import personal_briefs
    from models.analysis_contracts import DigestGenerationReason

    for user in ("alice", "bob"):
        personal_briefs.trigger_today_revision(sink.engine, user, DigestGenerationReason.INTEREST_CHANGED)
    personal_briefs.process_pending_editions(sink.engine)
    editions = {user: edition(client, user) for user in ("alice", "bob")}
    promotions = {}
    for user in ("alice", "bob"):
        rows = regular(editions[user])
        assert len(rows) == 10
        promoted = [i for i in rows if i["selection_lane"] == "interest"]
        promotions[user] = [i["article_id"] for i in promoted]
        assert len(promoted) == 3, promotions
        assert set(promotions[user]) <= aids[user]
        assert not set(promotions[user]) & {i["article_id"] for i in regular(baseline[user])}
        for item in promoted:
            assert item["interest_matches"] and item["interest_matches"][0]["evidence"]["quotes"], item
        assert not {"x01", "x02"} & {i["article_id"] for i in editions[user]["items"]}
    # Historical snapshot rows are immutable; current evidence can be revoked.
    with Session(sink.engine) as s:
        original = s.get(PersonalDigestEditionRecord, editions["alice"]["id"])
        frozen = s.exec(
            select(PersonalDigestItemRecord).where(PersonalDigestItemRecord.edition_id == original.id)
        ).all()
        before = [i.model_dump() for i in frozen]
        article = s.get(ArticleRecord, "a01")
        article.content = "原文已经移除相关段落。"
        s.add(article)
        s.commit()
        assert "a01" not in {a.id for _, _, a in custom.current_matches(s, "alice", limit=None)}
        after = [
            i.model_dump()
            for i in s.exec(
                select(PersonalDigestItemRecord).where(PersonalDigestItemRecord.edition_id == original.id)
            )
        ]
        assert before == after
        from api.routers.personal_briefs import serialize_edition

        historical = serialize_edition(s, original)
        revoked = next(i for i in historical["items"] if i["article_id"] == "a01")
        assert all(not m["evidence"]["quotes"] for m in revoked.get("interest_matches", []))
    _login(client, "alice", "alice")
    item = saved["alice"]
    paused = {
        **definition(ENTERPRISE, "企业内网"),
        "status": "paused",
        "expected_revision": item["revision"],
    }
    changed = client.put(f"/api/reader/interests/custom/{item['id']}", json=paused)
    assert changed.status_code == 200, changed.text
    assert not list_hits(client, "alice")["items"]
    assert list_hits(client, "bob")["items"]
    _login(client, "alice", "alice")
    assert (
        client.delete(
            f"/api/reader/interests/custom/{item['id']}",
            params={"expected_revision": changed.json()["item"]["revision"]},
        ).status_code
        == 200
    )
    _login(client, "admin", "admin")
    assert client.get(f"/api/reader/interests/custom/{saved['bob']['id']}/matches").status_code == 404
    client.close()


def test_scheduler_dispatch_and_narrowed_interest_after_edit(monkeypatch, tmp_path):
    from apscheduler.schedulers.background import BackgroundScheduler
    from threading import Event

    app, sink, client = setup_journey(monkeypatch, tmp_path)
    ids = {}
    for user, req in [("alice", ENTERPRISE), ("bob", SCIENCE)]:
        _login(client, user, user)
        response = client.post("/api/reader/interests/custom", json=definition(req, user))
        assert response.status_code == 200
        ids[user] = response.json()["item"]["id"]
    verifier = trusted_fake(sink, controlled_verdict)
    monkeypatch.setattr(bridge, "make_interest_verifier", lambda _: verifier)
    actual = custom.run_match_cycle
    first, done = Event(), Event()
    cycles = []

    def observed(*args, **kwargs):
        assert "candidate_pairs" not in kwargs and "now" not in kwargs
        result = actual(*args, **kwargs)
        cycles.append(result)
        first.set()
        with Session(sink.engine) as s:
            a = {a.id for _, _, a in custom.current_matches(s, "alice", limit=None)}
            b = {a.id for _, _, a in custom.current_matches(s, "bob", limit=None)}
        if {"q01", "a01", "a02", "a03", "a04", "p01"} <= a and {"q04", "s01", "s02", "s03", "s04"} <= b:
            done.set()
        return result

    monkeypatch.setattr(custom, "run_match_cycle", observed)
    scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
    scheduler.add_job(
        app.execute_custom_interest_matches_job,
        "interval",
        seconds=0.2,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
    )
    scheduler.start()
    try:
        assert first.wait(10), "scheduler never invoked the production job entry"
        seed_pool(sink, include_new=True)
        assert done.wait(25), cycles
    finally:
        scheduler.shutdown(wait=True)
    # A separate revision creates new paid identities for a deliberately narrowed
    # cohort. These results are not counted as natural discovery successes.
    monkeypatch.setattr(custom, "run_match_cycle", actual)
    pairs = {ids["alice"]: ["a01", "q06", "q07", "p01"], ids["bob"]: ["q04", "q05", "s01"]}
    for user, req in [("alice", ENTERPRISE), ("bob", SCIENCE)]:
        _login(client, user, user)
        edited = {**definition(req + " 仅接受有正文依据的主旨。", user), "expected_revision": 1}
        assert client.put(f"/api/reader/interests/custom/{ids[user]}", json=edited).status_code == 200
    now = dt.datetime.now(dt.timezone.utc)
    for tick in range(2):
        actual(
            sink.engine,
            now=now + dt.timedelta(minutes=tick * 5),
            semantic_verifier=verifier,
            candidate_pairs=pairs,
        )
    with Session(sink.engine) as s:
        assert {a.id for _, _, a in custom.current_matches(s, "alice", limit=None)} == {"a01", "p01"}
        assert {a.id for _, _, a in custom.current_matches(s, "bob", limit=None)} == {"q04", "s01"}
    client.close()


def test_zero_additions_and_short_pool_controls(monkeypatch, tmp_path):
    app, sink, client = setup_journey(monkeypatch, tmp_path)
    seed_pool(sink, include_new=True)
    with Session(sink.engine) as s:
        # Keep only the baseline articles above the quality floor. Confirmed
        # interest matches outside it still exist, but none qualifies for promotion.
        for a in s.exec(select(ArticleAnalysisRecord)):
            if not a.article_id.startswith("q"):
                a.quality_score = 4.0
                s.add(a)
        s.commit()
    _login(client, "alice", "alice")
    client.post("/api/reader/interests/custom", json=definition(ENTERPRISE, "企业内网"))
    verifier = trusted_fake(sink, controlled_verdict)
    now = dt.datetime.now(dt.timezone.utc)
    for tick in range(6):
        custom.run_match_cycle(
            sink.engine, now=now + dt.timedelta(minutes=tick * 5), semantic_verifier=verifier
        )
    assert "a01" in {a["id"] for a in list_hits(client, "alice")["items"]}
    result = edition(client, "alice")
    assert len(regular(result)) == 10
    assert result["selection_stats"]["interest_promoted_count"] == 0
    assert result["selection_stats"]["interest_hits"] >= 1
    with Session(sink.engine) as s:
        for a in s.exec(select(ArticleRecord)):
            if a.id not in ("q01", "q02", "a01"):
                a.publish_date = (now - dt.timedelta(days=40)).isoformat()
                s.add(a)
        # a01 is still below the floor, leaving only two regular rows.
        s.commit()
        generated = digest.generate_personal_digest(s, "alice", force_new_revision=True, now=now)
        rows = [i for i in generated.items if i.selection_lane in ("quality", "interest")]
        assert len(rows) == 2
        assert sum(i.selection_lane == "interest" for i in rows) == 0
    client.close()


@pytest.mark.parametrize("failure", ["unavailable", "timeout", "parameter", "connection"])
def test_unknown_is_never_published_or_recharged(monkeypatch, tmp_path, failure):
    app, sink, client = setup_journey(monkeypatch, tmp_path)
    _login(client, "alice", "alice")
    cid = client.post("/api/reader/interests/custom", json=definition(ENTERPRISE, "企业内网")).json()[
        "item"
    ]["id"]
    calls = []

    def fail(**kwargs):
        calls.append(kwargs)
        raise {"timeout": TimeoutError, "parameter": ValueError, "connection": ConnectionError}.get(
            failure, RuntimeError
        )("controlled " + failure)

    verifier = None if failure == "unavailable" else trusted_fake(sink, fail)
    now = dt.datetime.now(dt.timezone.utc)
    kwargs = {"candidate_pairs": {cid: ["a01"]}, "semantic_verifier": verifier}
    custom.run_match_cycle(sink.engine, now=now, **kwargs)
    custom.run_match_cycle(sink.engine, now=now + dt.timedelta(minutes=10), **kwargs)
    with Session(sink.engine) as s:
        match = s.exec(
            select(custom.Match).where(custom.Match.condition_id == cid, custom.Match.article_id == "a01")
        ).one()
        assert match.outcome == "unknown"
        assert not custom.current_matches(s, "alice", limit=None)
    assert len(calls) == (0 if failure == "unavailable" else 1)
    assert not list_hits(client, "alice")["items"]
    client.close()


def test_custom_edit_refresh_is_owned_coalesced_and_failure_does_not_lose_save(monkeypatch, tmp_path):
    app, sink, client = setup_journey(monkeypatch, tmp_path)
    from api.routers import personal_briefs

    calls = []
    monkeypatch.setattr(
        personal_briefs, "note_preference_change", lambda engine, user, reason: calls.append((user, reason))
    )
    _login(client, "alice", "alice")
    body = definition(ENTERPRISE, "企业内网")
    result = client.post("/api/reader/interests/custom", json=body)
    assert result.status_code == 200 and len(calls) == 1
    row = result.json()["item"]
    url = f"/api/reader/interests/custom/{row['id']}"
    same = client.put(url, json={**body, "expected_revision": row["revision"]})
    assert same.status_code == 200 and len(calls) == 1
    edited = client.put(url, json={**body, "name": "改名", "expected_revision": row["revision"]})
    assert edited.status_code == 200 and len(calls) == 2
    assert all(user == "alice" for user, _ in calls)

    def fail(*a):
        raise RuntimeError("local refresh failure")

    monkeypatch.setattr(personal_briefs, "note_preference_change", fail)
    edited2 = client.put(
        url, json={**body, "name": "仍保存成功", "expected_revision": edited.json()["item"]["revision"]}
    )
    assert edited2.status_code == 200
    assert "仍保存成功" in client.get("/api/reader/interests").text
    assert (
        client.delete(url, params={"expected_revision": edited2.json()["item"]["revision"]}).status_code
        == 200
    )
    _login(client, "bob", "bob")
    assert "仍保存成功" not in client.get("/api/reader/interests").text
    with Session(sink.engine) as session:
        assert custom.state_revision(session, "bob") == 0
    client.close()
