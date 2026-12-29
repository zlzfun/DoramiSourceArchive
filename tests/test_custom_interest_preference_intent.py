"""自定义兴趣变化要触发今日早报换版，预览、重复提交和版本冲突不触发。"""

import datetime as dt

from fastapi.testclient import TestClient
from sqlmodel import Session

from models.db import (
    AppSettingRecord,
    ArticleAnalysisRecord,
    ArticleRecord,
    ReaderSubscriptionRecord,
    SourceStateRecord,
    UserRecord,
)
from services import accounts as accounts_service
from storage.impl.db_storage import DatabaseStorage

SHANGHAI = dt.timezone(dt.timedelta(hours=8))


def _setup(monkeypatch, tmp_path):
    import api.app as app_module

    sink = DatabaseStorage(db_url=f"sqlite:///{tmp_path / 'custom_intent.db'}")
    monkeypatch.setattr(app_module, "db_sink", sink)
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    local_now = dt.datetime.now(SHANGHAI)
    with Session(sink.engine) as session:
        session.add(
            UserRecord(
                username="alice",
                password_hash=accounts_service.hash_password("pw"),
                role="user",
                is_active=True,
                created_at=now,
                updated_at=now,
            )
        )
        session.add(AppSettingRecord(key="reader_defaults_seeded:alice", value=now))
        session.add(AppSettingRecord(key="personal_digest_enabled", value="true"))
        session.add(AppSettingRecord(key="article_analysis_enabled", value="true"))
        session.add(
            ReaderSubscriptionRecord(
                owner_username="alice",
                name="Only A",
                filters_json='{"source_ids":"source-a"}',
                delivery_policy_json="{}",
                token_hash="hash-a",
                token_preview="hash-a",
                is_active=True,
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            SourceStateRecord(
                source_id="source-a",
                fetcher_id="source-a",
                status="healthy",
                last_completed_at=local_now.isoformat(),
                last_success_at=local_now.isoformat(),
                updated_at=local_now.isoformat(),
            )
        )
        article_time = (local_now - dt.timedelta(hours=1)).isoformat()
        session.add(
            ArticleRecord(
                id="article-a",
                title="Agent release",
                content_type="web_article",
                source_id="source-a",
                source_url="https://example.com/a",
                publish_date=article_time,
                fetched_date=article_time,
                has_content=True,
                content="body",
            )
        )
        session.flush()
        session.add(
            ArticleAnalysisRecord(
                article_id="article-a",
                status="succeeded",
                tagging_status="succeeded",
                quality_score=8.8,
                score_reason="score 8.8",
                summary="summary",
                content_genre="model_release",
                content_hash="hash-article-a",
                prompt_version="article-analysis-v1",
                scoring_version="quality-v1",
                analyzed_at=now,
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()
    return app_module, sink


def _login(client: TestClient, username: str):
    response = client.post("/api/auth/login", json={"username": username, "password": "pw"})
    assert response.status_code == 200
    return response.json()


def _intent(engine, edition_id):
    from models.db import PersonalDigestEditionRecord

    with Session(engine) as session:
        row = session.get(PersonalDigestEditionRecord, edition_id)
        return row.desired_generation_reason, row.desired_requested_at


CUSTOM_BODY = {
    "name": "企业内网 Agent",
    "condition": {
        "match_mode": "topic",
        "all_of": [],
        "exclude": [],
        "semantic_intent": {
            "version": 1,
            "requirement": "企业内部部署的智能体工程实践",
            "negative_examples": [],
        },
    },
    "status": "active",
}


def test_custom_interest_writes_are_followed_automatically(monkeypatch, tmp_path):
    from services import personal_digest_refresh as digest_refresh

    monkeypatch.setattr(digest_refresh, "PREFERENCE_QUIET_SECONDS", 0)

    def _settle(engine):
        return digest_refresh.apply_preference_intents(engine, now=dt.datetime.now(SHANGHAI))

    app_module, sink = _setup(monkeypatch, tmp_path)
    with TestClient(app_module.app) as client:
        _login(client, "alice")
        ensured = client.post("/api/reader/briefs/today/ensure")
        assert ensured.status_code == 200, ensured.text
        edition = ensured.json()["edition"]
        assert edition["status"] in {"ready", "degraded"}
        assert edition["interest_stale"] is False
        assert edition["refresh_pending"] is None

        # 预览不落库,也不记意向:版面没有待办
        preview = client.post("/api/reader/interests/custom/preview", json=CUSTOM_BODY)
        assert preview.status_code == 200, preview.text
        today = client.get("/api/reader/briefs/today").json()["edition"]
        assert today["id"] == edition["id"]
        assert today["interest_stale"] is False
        assert today["refresh_pending"] is None

        # 保存后，和标签兴趣一样触发换版。
        saved = client.post("/api/reader/interests/custom", json=CUSTOM_BODY)
        assert saved.status_code == 200, saved.text
        condition_id = saved.json()["item"]["id"]
        assert _intent(sink.engine, edition["id"])[0] == "interest_changed"
        today = client.get("/api/reader/briefs/today").json()["edition"]
        assert today["id"] == edition["id"]
        assert today["interest_stale"] is True
        assert today["rebuild_queued"] is True

        # 静置期满巡检换版:interest_changed 的新版,条目集合不变(还没有语义确认命中)
        assert _settle(sink.engine) == {"published": 1}
        followed = client.get("/api/reader/briefs/today").json()["edition"]
        assert followed["id"] != edition["id"]
        assert followed["revision"] == edition["revision"] + 1
        assert followed["generation_reason"] == "interest_changed"
        assert followed["interest_stale"] is False
        assert [item["article_id"] for item in followed["items"]] == [
            item["article_id"] for item in edition["items"]
        ]

        # 相同内容和版本冲突都不改变偏好，不能排队换版。
        body = {**CUSTOM_BODY, "expected_revision": saved.json()["item"]["revision"]}
        url = f"/api/reader/interests/custom/{condition_id}"
        assert client.put(url, json=body).status_code == 200
        assert client.put(url, json={**body, "expected_revision": 77}).status_code == 409
        assert client.get("/api/reader/briefs/today").json()["edition"]["refresh_pending"] is None

        # 停用后触发换版。
        paused = {**CUSTOM_BODY, "status": "paused", "expected_revision": saved.json()["item"]["revision"]}
        updated = client.put(f"/api/reader/interests/custom/{condition_id}", json=paused)
        assert updated.status_code == 200, updated.text
        assert _intent(sink.engine, followed["id"])[0] == "interest_changed"

        assert _settle(sink.engine) == {"published": 1}
        third = client.get("/api/reader/briefs/today").json()["edition"]
        assert third["generation_reason"] == "interest_changed"
        assert third["interest_stale"] is False

        removed = client.delete(
            f"/api/reader/interests/custom/{condition_id}",
            params={"expected_revision": updated.json()["item"]["revision"]},
        )
        assert removed.status_code == 200, removed.text
        assert _intent(sink.engine, third["id"])[0] == "interest_changed"
