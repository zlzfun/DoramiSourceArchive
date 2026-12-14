import sys, os
import pytest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

from sqlmodel import create_engine, SQLModel, Session

def make_engine():
    """In-memory SQLite engine with all tables created."""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    return engine


# ── Task 2 ────────────────────────────────────────────────────────────────────

def test_app_setting_crud():
    from models.db import AppSettingRecord
    engine = make_engine()
    with Session(engine) as s:
        s.add(AppSettingRecord(key="mcp_enabled", value="true"))
        s.commit()
    with Session(engine) as s:
        rec = s.get(AppSettingRecord, "mcp_enabled")
        assert rec is not None and rec.value == "true"
        rec.value = "false"
        s.add(rec)
        s.commit()
    with Session(engine) as s:
        rec = s.get(AppSettingRecord, "mcp_enabled")
        assert rec.value == "false"


# ── Task 3 helpers ────────────────────────────────────────────────────────────

from storage.impl.db_storage import DatabaseStorage


def make_db_sink():
    sink = DatabaseStorage(db_url="sqlite:///:memory:")
    return sink


def seed_article(db_sink, title="Test Article", source_id="test_src",
                 content_type="arxiv", content="hello world body"):
    from models.db import ArticleRecord
    import datetime
    rec = ArticleRecord(
        id=f"test_{title.replace(' ', '_')}",
        title=title,
        source_id=source_id,
        content_type=content_type,
        source_url="http://example.com",
        publish_date=str(datetime.date.today()),
        fetched_date=str(datetime.date.today()),
        has_content=bool(content),
        content=content,
        extensions_json='{"key": "val"}',
    )
    record_id = rec.id
    with Session(db_sink.engine) as s:
        s.add(rec)
        s.commit()
    return record_id


# ── Task 3 tests ──────────────────────────────────────────────────────────────

def test_list_sources_returns_list():
    from mcp_server import _list_sources_impl
    db = make_db_sink()
    result = _list_sources_impl(db)
    assert isinstance(result, list)
    for item in result:
        assert "source_id" in item
        assert "name" in item


def test_browse_articles_empty():
    from mcp_server import _browse_articles_impl
    db = make_db_sink()
    result = _browse_articles_impl(db)
    assert result == []


def test_browse_articles_filter_by_source():
    from mcp_server import _browse_articles_impl
    db = make_db_sink()
    seed_article(db, title="Match", source_id="src_a")
    seed_article(db, title="No Match", source_id="src_b")
    result = _browse_articles_impl(db, source_id="src_a")
    assert len(result) == 1
    assert result[0]["title"] == "Match"
    assert result[0]["source_url"] == "http://example.com"


def test_get_article_found():
    from mcp_server import _get_article_impl
    db = make_db_sink()
    article_id = seed_article(db, title="Full Article", content="long body text")
    result = _get_article_impl(db, article_id)
    assert isinstance(result, dict)
    assert result["title"] == "Full Article"
    assert result["content"] == "long body text"
    assert result["extensions"] == {"key": "val"}


def test_get_article_respects_subscription_scope():
    from mcp_server import _get_article_impl
    db = make_db_sink()
    article_id = seed_article(db, title="Scoped Article", source_id="src_a")
    allowed = _get_article_impl(db, article_id, source_ids=["src_a"])
    denied = _get_article_impl(db, article_id, source_ids=["src_b"])
    assert allowed["title"] == "Scoped Article"
    assert denied == {"error": "article is outside the subscription scope"}


def test_get_article_not_found():
    from mcp_server import _get_article_impl
    db = make_db_sink()
    result = _get_article_impl(db, "nonexistent_id")
    assert isinstance(result, dict)
    assert "error" in result


def test_resolve_scope_requires_token_for_content_tools():
    from mcp_server import _resolve_scope
    resolver = lambda token: ["src_a"] if token == "good" else None
    # 无令牌：内容类工具一律拒绝（/mcp 无登录会话，令牌是唯一鉴权）。
    assert _resolve_scope(resolver, None) == (False, None)
    assert _resolve_scope(resolver, "") == (False, None)
    # 无效令牌（resolver 返回 None）同样拒绝。
    assert _resolve_scope(resolver, "bad") == (False, None)
    # 有效令牌：放行并限定到其覆盖来源。
    assert _resolve_scope(resolver, "good") == (True, ["src_a"])


def test_resolve_scope_allows_tokenless_when_not_required():
    from mcp_server import _resolve_scope
    resolver = lambda token: ["src_a"]
    # list_sources 等目录类工具：无令牌放行、不限定作用域。
    assert _resolve_scope(resolver, None, require_token=False) == (True, None)


def test_parse_bearer_extracts_token():
    from mcp_server import _parse_bearer
    # 标准 Bearer（大小写不敏感的 scheme），取出令牌本体。
    assert _parse_bearer("Bearer dfeed_abc") == "dfeed_abc"
    assert _parse_bearer("bearer dsub_xyz") == "dsub_xyz"
    # 非 Bearer / 空 / 仅 scheme 无令牌 → None。
    assert _parse_bearer(None) is None
    assert _parse_bearer("") is None
    assert _parse_bearer("Token abc") is None
    assert _parse_bearer("Bearer   ") is None


# ── Task 4 ────────────────────────────────────────────────────────────────────
import asyncio


def run(coro):
    return asyncio.run(coro)


# v3.30 检索扶正波:search_articles / get_rag_context 换 FTS5 全文检索芯
# （工具名与出入参形状兼容,distance 退役;make_db_sink 的 DatabaseStorage 会
# ensure_fts,trigger 同步使 seed 的文章即刻可检索）。

def test_search_articles_empty_index():
    from mcp_server import _search_articles_impl
    db = make_db_sink()
    result = run(_search_articles_impl(db, query="embodied intelligence"))
    assert result == []


def test_search_articles_matches_body_keyword():
    from mcp_server import _search_articles_impl
    db = make_db_sink()
    article_id = seed_article(db, title="Robot Survey", content="a survey about embodied robots")
    seed_article(db, title="Other Topic", content="nothing related at all")
    result = run(_search_articles_impl(db, query="embodied"))
    assert len(result) == 1
    assert result[0]["id"] == article_id
    assert result[0]["title"] == "Robot Survey"
    assert "embodied" in result[0]["summary"]
    assert "distance" not in result[0]


def test_search_articles_respects_subscription_scope():
    from mcp_server import _search_articles_impl
    db = make_db_sink()
    seed_article(db, title="Scoped Hit", source_id="src_a", content="quantum computing news")
    seed_article(db, title="Out of Scope", source_id="src_b", content="quantum computing news too")
    allowed = run(_search_articles_impl(db, query="quantum", source_ids=["src_a"]))
    assert [r["title"] for r in allowed] == ["Scoped Hit"]
    # 空订阅域（source_ids=[]）= 零结果，不放大到全库。
    none = run(_search_articles_impl(db, query="quantum", source_ids=[]))
    assert none == []


def test_search_articles_filters_by_publish_date():
    from mcp_server import _search_articles_impl
    db = make_db_sink()
    seed_article(db, title="Fresh News", content="framework release announcement")
    result_all = run(_search_articles_impl(db, query="framework"))
    assert len(result_all) == 1
    result_future = run(_search_articles_impl(db, query="framework", publish_date_gte="2999-01-01"))
    assert result_future == []


def test_get_rag_context_empty():
    from mcp_server import _get_rag_context_impl
    db = make_db_sink()
    result = run(_get_rag_context_impl(db, query="test query"))
    assert result == ""


def test_get_rag_context_formats_block():
    from mcp_server import _get_rag_context_impl
    db = make_db_sink()
    seed_article(db, title="Embodied AI Survey", content="Survey content here about embodied AI.")
    result = run(_get_rag_context_impl(db, query="embodied"))
    assert isinstance(result, str)
    assert "Embodied AI Survey" in result
    assert "来源:" in result and "链接:" in result
    assert "Survey content here" in result


def test_get_rag_context_respects_subscription_scope():
    from mcp_server import _get_rag_context_impl
    db = make_db_sink()
    seed_article(db, title="Visible", source_id="src_a", content="tokenizer deep dive")
    seed_article(db, title="Hidden", source_id="src_b", content="tokenizer deep dive as well")
    result = run(_get_rag_context_impl(db, query="tokenizer", source_ids=["src_a"]))
    assert "Visible" in result and "Hidden" not in result


# ── Task 5 ────────────────────────────────────────────────────────────────────
from fastapi.testclient import TestClient


def get_client():
    import api.app as app_module
    with TestClient(app_module.app) as client:
        return client


def login_test_admin(client):
    resp = client.post("/api/auth/login", json={"username": "admin", "password": "admin"})
    assert resp.status_code == 200
    assert resp.json()["user"]["role"] == "admin"


def login_test_user(client):
    resp = client.post("/api/auth/login", json={"username": "user", "password": "user"})
    assert resp.status_code == 200
    assert resp.json()["user"]["role"] == "user"


def set_test_auth_accounts(monkeypatch, app_module):
    """账户已迁移到数据库托管：将测试账户播种进当前 db_sink 的 users 表。"""
    from models.db import UserRecord
    from services import accounts as accounts_service

    with Session(app_module.db_sink.engine) as session:
        for username, password, role in (("admin", "admin", "admin"), ("user", "user", "user")):
            existing = session.get(UserRecord, username)
            if existing is not None:
                session.delete(existing)
                session.commit()
            session.add(UserRecord(
                username=username,
                password_hash=accounts_service.hash_password(password),
                role=role,
                is_active=True,
                created_at=__import__("datetime").datetime.now().isoformat(),
                updated_at=__import__("datetime").datetime.now().isoformat(),
            ))
        session.commit()


def test_admin_auth_session_lifecycle(monkeypatch, tmp_path):
    app_module = __import__('api.app', fromlist=['app'])
    monkeypatch.setattr(app_module, "db_sink", DatabaseStorage(db_url=f"sqlite:///{tmp_path / 'mcp_auth.db'}"))
    set_test_auth_accounts(monkeypatch, app_module)
    with TestClient(app_module.app) as client:
        assert client.get("/api/auth/session").json()["authenticated"] is False
        assert client.get("/api/mcp/status").status_code == 401
        login_test_admin(client)
        assert client.get("/api/auth/session").json()["authenticated"] is True
        assert client.post("/api/auth/logout").status_code == 200
        assert client.get("/api/auth/session").json()["authenticated"] is False


@pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
def test_mcp_transport_accepts_public_host_without_redirect(monkeypatch, tmp_path, path):
    app_module = __import__('api.app', fromlist=['app'])
    monkeypatch.setattr(app_module, "db_sink", DatabaseStorage(db_url=f"sqlite:///{tmp_path / 'mcp_transport.db'}"))
    with TestClient(app_module.app) as client:
        resp = client.post(
            path,
            headers={"Host": "dorami.cloud", "Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-03-26", "capabilities": {},
                "clientInfo": {"name": "public-host-test", "version": "1.0"},
            }},
            follow_redirects=False,
        )
        assert resp.status_code == 200
        assert "location" not in resp.headers
        assert '"protocolVersion"' in resp.text
        assert client.post("/mcp/mcp", follow_redirects=False).status_code == 404


def test_mcp_status_returns_correct_structure(monkeypatch, tmp_path):
    # ⚠️ 必须先替换 db_sink 再播种账户:此前三个测试漏了这一步,播种的
    # 「删除重建 admin/user」直接砸在真实开发库上(密码/AI 开关/头像全被重置,
    # 表现为「重启后 AI 已开启状态丢失」;2026-08-12 实录)。会话级兜底见 conftest.py。
    app_module = __import__('api.app', fromlist=['app'])
    monkeypatch.setattr(app_module, "db_sink", DatabaseStorage(db_url=f"sqlite:///{tmp_path / 'mcp_status.db'}"))
    set_test_auth_accounts(monkeypatch, app_module)
    with TestClient(app_module.app) as client:
        login_test_user(client)
        resp = client.get("/api/mcp/status")
        assert resp.status_code == 200
        data = resp.json()
        assert "enabled" in data
        assert "url" in data
        assert data["url"].endswith("/mcp")
        assert "tools" in data
        assert len(data["tools"]) == 13
        tool_names = {t["name"] for t in data["tools"]}
        assert tool_names == {
            "list_sources",
            "browse_articles",
            "get_article",
            "search_articles",
            "get_rag_context",
            "get_hot_events",
            "get_event_detail",
            "get_my_preferences",
            "get_personal_brief",
            "query_interest_matches",
            "get_curated_digest",
            "search_podcast_transcripts",
            "list_favorites",
        }


def test_daily_brief_skill_download_embeds_live_prompt(monkeypatch, tmp_path):
    import io
    import zipfile
    app_module = __import__('api.app', fromlist=['app'])
    monkeypatch.setattr(app_module, "db_sink", DatabaseStorage(db_url=f"sqlite:///{tmp_path / 'mcp_skill.db'}"))
    set_test_auth_accounts(monkeypatch, app_module)
    with TestClient(app_module.app) as client:
        login_test_user(client)
        resp = client.get("/api/skill/daily-brief")
        assert resp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            skill_text = zf.read("dorami-daily-brief/SKILL.md").decode("utf-8")
        assert "Shared daily brief generation style" in skill_text
        assert "/api/public/feed/articles" in skill_text
        assert "{DAILY_BRIEF_STYLE_GUIDE}" not in skill_text


def test_mcp_toggle_admin_only_and_flips_state(monkeypatch, tmp_path):
    """总闸切换是 admin-only 服务级熔断(v3.40.4 M01):读者 403,admin 生效且入审计。

    历史假绿灯:本用例曾以读者身份断言切换成功——当时端点确实不设防,测试把
    越权固化成了预期行为。
    """
    from models.db import AdminAuditRecord
    from sqlmodel import select as sql_select

    app_module = __import__('api.app', fromlist=['app'])
    monkeypatch.setattr(app_module, "db_sink", DatabaseStorage(db_url=f"sqlite:///{tmp_path / 'mcp_toggle.db'}"))
    set_test_auth_accounts(monkeypatch, app_module)
    with TestClient(app_module.app) as client:
        # 受限读者:可读 status,不可动总闸。
        login_test_user(client)
        initial = client.get("/api/mcp/status").json()["enabled"]
        assert client.post("/api/mcp/toggle").status_code == 403
        assert client.get("/api/mcp/status").json()["enabled"] == initial
        # admin:切换生效,并落一条管理审计。
        resp = client.post("/api/auth/login", json={"username": "admin", "password": "admin"})
        assert resp.status_code == 200
        resp = client.post("/api/mcp/toggle")
        assert resp.status_code == 200
        assert resp.json()["enabled"] != initial
        # Restore
        client.post("/api/mcp/toggle")
        assert client.get("/api/mcp/status").json()["enabled"] == initial
        with Session(app_module.db_sink.engine) as session:
            rows = session.exec(
                sql_select(AdminAuditRecord).where(AdminAuditRecord.path == "/api/mcp/toggle")
            ).all()
        assert len(rows) == 2
        assert all(r.username == "admin" and r.summary == "切换全站 MCP 总闸" for r in rows)


# ── Issue #362 Wave 1: MCP Server 2.0 基础修缮、检索提质、只读注解与热点事件 ──────

def _tool_json(call_result):
    """Unpack FastMCP call_tool return `(content_blocks, structured_or_meta)` into Python objects."""
    import json as _json

    blocks = call_result[0] if isinstance(call_result, tuple) else call_result
    if not blocks:
        return []
    if len(blocks) == 1:
        text_val = blocks[0].text
        try:
            return _json.loads(text_val)
        except Exception:
            return text_val
    out = []
    for b in blocks:
        try:
            out.append(_json.loads(b.text))
        except Exception:
            out.append(b.text)
    return out


def _tool_list(call_result) -> list:
    parsed = _tool_json(call_result)
    if parsed == []:
        return []
    return parsed if isinstance(parsed, list) else [parsed]


def _tool_text(call_result) -> str:
    blocks = call_result[0] if isinstance(call_result, tuple) else call_result
    if not blocks:
        return ""
    return "".join(getattr(b, "text", "") for b in blocks)


def test_mcp_manifest_matches_registered_tools_and_readonly_annotations():
    from mcp_server import MCP_TOOLS_MANIFEST, build_mcp_app

    db = make_db_sink()
    mcp = build_mcp_app(db, subscription_resolver=lambda _t: ["src_a"])
    tools = run(mcp.list_tools())
    registered_names = [t.name for t in tools]
    manifest_names = [t["name"] for t in MCP_TOOLS_MANIFEST]
    assert set(registered_names) == set(manifest_names)
    assert len(registered_names) == len(manifest_names)
    for tool in tools:
        assert tool.annotations is not None, f"{tool.name} 缺少 ToolAnnotations"
        assert tool.annotations.readOnlyHint is True, f"{tool.name} 未标 readOnlyHint=True"
        assert tool.annotations.destructiveHint is False
        assert tool.annotations.idempotentHint is True
        assert tool.annotations.openWorldHint is False


def test_browse_articles_with_subscription_scope_and_source_id_filter():
    """回归修复：携带令牌（source_ids 非 None）时，source_id 过滤必须生效；
    查询未订阅的公开源返回明确 source_not_subscribed 提示，隐藏源与他人私有 user_rss_ 不泄露存在性。"""
    import datetime as dt
    from models.db import SourceConfigRecord
    from services import source_visibility
    from mcp_server import _browse_articles_impl, build_mcp_app

    db = make_db_sink()
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    seed_article(db, title="OpenAI Post", source_id="src_openai", content="gpt update")
    seed_article(db, title="Anthropic Post", source_id="src_anthropic", content="claude update")
    seed_article(db, title="Public Unsub", source_id="src_public_unsub", content="public news")
    seed_article(db, title="Hidden Src Post", source_id="src_hidden", content="secret")
    seed_article(db, title="Other User RSS", source_id="user_rss_other99", content="private rss")

    with Session(db.engine) as session:
        session.add(SourceConfigRecord(
            source_id="src_hidden",
            source_type="rss",
            fetcher_id="generic_rss",
            name="Hidden Source",
            url="https://example.test/hidden.xml",
            is_enabled=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.commit()
        source_visibility.set_source_hidden(session, "src_hidden", True)
        assert "src_hidden" in source_visibility.reader_unavailable_source_ids(session)

    # 1. _browse_articles_impl 同时传 source_ids 与 source_id：必须只返回交集来源
    scoped = _browse_articles_impl(db, source_id="src_openai", source_ids=["src_openai", "src_anthropic"])
    assert [r["title"] for r in scoped] == ["OpenAI Post"]
    assert _browse_articles_impl(db, source_id="src_public_unsub", source_ids=["src_openai"]) == []

    # 2. MCP 工具层：未订阅的公开源给明确提示，隐藏源与他人私有源不暴露存在性
    mcp = build_mcp_app(db, subscription_resolver=lambda tok: ["src_openai", "src_anthropic"] if tok == "tok_u" else None)
    hit = _tool_json(run(mcp.call_tool("browse_articles", {"source_id": "src_openai", "subscription_token": "tok_u"})))
    first = hit[0] if isinstance(hit, list) else hit
    assert first["title"] == "OpenAI Post"

    unsub_res = _tool_json(run(mcp.call_tool("browse_articles", {"source_id": "src_public_unsub", "subscription_token": "tok_u"})))
    unsub_obj = unsub_res[0] if isinstance(unsub_res, list) else unsub_res
    assert unsub_obj["error_code"] == "source_not_subscribed"
    assert unsub_obj["source_id"] == "src_public_unsub"

    hidden_res = _tool_json(run(mcp.call_tool("browse_articles", {"source_id": "src_hidden", "subscription_token": "tok_u"})))
    assert hidden_res == []
    private_res = _tool_json(run(mcp.call_tool("browse_articles", {"source_id": "user_rss_other99", "subscription_token": "tok_u"})))
    assert private_res == []


def test_list_sources_excludes_templates_and_hidden_includes_podcasts_system_and_subscribed_flag():
    import datetime as dt
    from models.db import SourceConfigRecord, SourceStateRecord
    from services.daily_brief import DAILY_BRIEF_SOURCE_ID
    from mcp_server import _list_sources_impl

    db = make_db_sink()
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    with Session(db.engine) as session:
        session.add(SourceConfigRecord(
            source_id="podcast_latent_space",
            source_type="podcast",
            fetcher_id="generic_podcast",
            name="Latent Space Podcast",
            url="https://example.test/latent.xml",
            shape="podcast",
            is_enabled=True,
            reader_visible=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.add(SourceConfigRecord(
            source_id="src_hidden_cfg",
            source_type="rss",
            fetcher_id="generic_rss",
            name="Hidden RSS",
            url="https://example.test/hidden.xml",
            is_enabled=True,
            reader_visible=False,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.add(SourceConfigRecord(
            source_id="src_provisional",
            source_type="web",
            fetcher_id="",
            name="Provisional Ingest",
            url="https://example.test/prov",
            origin="ingest",
            admission_status="provisional",
            is_enabled=True,
            reader_visible=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.add(SourceConfigRecord(
            source_id="user_rss_alice1",
            source_type="rss",
            fetcher_id="generic_rss",
            name="Alice Private RSS",
            url="https://example.test/alice.xml",
            owner_username="alice",
            is_enabled=True,
            reader_visible=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        # 两个不同配置源共用同一个 fetcher_id='generic_podcast'，验证状态按 source_id 精确映射
        session.add(SourceStateRecord(
            source_id="podcast_latent_space",
            fetcher_id="generic_podcast",
            status="healthy",
            last_completed_at=now_iso,
            updated_at=now_iso,
        ))
        session.commit()
        from services import source_visibility
        source_visibility.set_source_hidden(session, "src_hidden_cfg", True)

    # 无令牌：排除模板、隐藏源、临时源与全部 user_rss_；包含播客源与预列公共日报
    public_list = _list_sources_impl(db, subscribed_source_ids=None)
    by_id = {item["source_id"]: item for item in public_list}
    assert "generic_rss" not in by_id and "generic_web" not in by_id
    assert "src_hidden_cfg" not in by_id
    assert "src_provisional" not in by_id
    assert "user_rss_alice1" not in by_id
    assert DAILY_BRIEF_SOURCE_ID in by_id
    assert "podcast_latent_space" in by_id
    assert by_id["podcast_latent_space"]["shape"] == "podcast"
    assert by_id["podcast_latent_space"]["last_fetch_status"] == "healthy"
    assert by_id["podcast_latent_space"]["last_fetch_time"] == now_iso
    assert by_id["podcast_latent_space"]["subscribed"] is None

    # GitHub 本周精选产生首期记录后自动出现在目录里
    seed_article(db, title="Weekly Picks W50", source_id="dorami_trending_picks", content_type="trending_picks")
    scoped_list = _list_sources_impl(db, subscribed_source_ids=["podcast_latent_space", "user_rss_alice1"])
    scoped_by_id = {item["source_id"]: item for item in scoped_list}
    assert "dorami_trending_picks" in scoped_by_id
    assert scoped_by_id["podcast_latent_space"]["subscribed"] is True
    assert scoped_by_id["dorami_trending_picks"]["subscribed"] is False
    assert scoped_by_id["user_rss_alice1"]["subscribed"] is True


def test_browse_and_search_enrich_intelligence_and_filter_by_kind_tag_and_min_score():
    import datetime as dt
    import json as _json
    from llm.article_analysis_prompt import CONTENT_VALUE_SCORING_VERSION
    from models.db import (
        ArticleAnalysisRecord,
        ArticleRecord,
        ArticleTagAssignmentRecord,
        CmsTagAliasRecord,
        CmsTagRecord,
    )
    from services.title_cache import TITLE_FP_KEY, TITLE_KEY, fingerprint
    from mcp_server import _browse_articles_impl, _get_article_impl, _search_articles_impl

    db = make_db_sink()
    today = dt.date.today().isoformat()
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    paper_title = "DeepSeek-R2 Reinforcement Learning Paper"
    paper_ext = _json.dumps({
        TITLE_KEY: "DeepSeek-R2 强化学习论文",
        TITLE_FP_KEY: fingerprint(paper_title),
    })

    with Session(db.engine) as session:
        session.add(ArticleRecord(
            id="art_paper",
            title=paper_title,
            source_id="src_a",
            content_type="arxiv",
            source_url="https://arxiv.org/abs/2612.00001",
            publish_date=f"{today}T08:00:00",
            fetched_date=now_iso,
            has_content=True,
            content="Reinforcement learning post-training details for reasoning models.",
            extensions_json=paper_ext,
        ))
        session.add(ArticleRecord(
            id="art_news_low",
            title="Minor SDK Patch Note",
            source_id="src_a",
            content_type="rss_article",
            source_url="https://example.test/patch",
            publish_date=f"{today}T10:00:00",
            fetched_date=now_iso,
            has_content=True,
            content="Minor bugfix release for reasoning SDK.",
            extensions_json="{}",
        ))
        session.add(ArticleRecord(
            id="art_podcast",
            title="Episode 42: Embodied Agents",
            source_id="src_pod",
            content_type="podcast_episode",
            source_url="https://example.test/ep42",
            publish_date=f"{today}T09:00:00",
            fetched_date=now_iso,
            has_content=True,
            content="Show notes about embodied agents.",
            extensions_json="{}",
        ))
        session.flush()

        session.add(ArticleAnalysisRecord(
            article_id="art_paper",
            status="succeeded",
            quality_score=5.5,
            content_value=8.6,
            content_value_version=CONTENT_VALUE_SCORING_VERSION,
            content_genre="research_paper",
            summary="提出新的强化学习后训练范式，显著提升推理效率。",
            analyzed_at=now_iso,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.add(ArticleAnalysisRecord(
            article_id="art_news_low",
            status="succeeded",
            quality_score=4.2,
            content_value=9.0,
            content_value_version="obsolete-v0",  # 旧尺子版本应被忽略，不冒充当前内容价值
            content_genre="product_update",
            summary="常规小版本补丁。",
            analyzed_at=now_iso,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.add(ArticleAnalysisRecord(
            article_id="art_podcast",
            status="succeeded",
            quality_score=8.1,
            summary="播客深入探讨具身智能。",
            analyzed_at=now_iso,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        tag = CmsTagRecord(
            code="topic.rl_post_training",
            kind="topic",
            name_zh="强化学习后训练",
            name_en="RL Post-Training",
            normalized_name="rl post-training",
            status="active",
            user_selectable=True,
            created_at=now_iso,
            updated_at=now_iso,
        )
        session.add(tag)
        session.flush()
        session.add(CmsTagAliasRecord(
            tag_id=tag.id,
            kind="topic",
            alias="RLHF后训练",
            normalized_alias="rlhf后训练",
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.add(ArticleTagAssignmentRecord(
            article_id="art_paper",
            tag_id=tag.id,
            tag_kind="topic",
            is_primary=True,
            relevance=0.95,
            assignment_source="llm",
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.commit()

    # 1. 按主分降序浏览：论文主分为 content_value=8.6，播客主分为 8.1，旧尺子新闻主分为 4.2
    ranked = _browse_articles_impl(db, source_ids=["src_a", "src_pod"], sort_by="score")
    assert [r["id"] for r in ranked] == ["art_paper", "art_podcast", "art_news_low"]
    assert ranked[0]["title_zh"] == "DeepSeek-R2 强化学习论文"
    assert ranked[0]["ai_summary"].startswith("提出新的强化学习")
    assert ranked[0]["kind"] == "paper"
    assert ranked[0]["primary_score"] == 8.6
    assert ranked[1]["content_value"] == 8.1 and ranked[1]["news_value"] is None
    assert ranked[2]["content_value"] is None and ranked[2]["primary_score"] == 4.2

    # 2. min_score=7.5 过滤：严格排除旧尺子 content_value=9.0 的低分快讯
    high_only = _browse_articles_impl(db, source_ids=["src_a", "src_pod"], min_score=7.5)
    assert {r["id"] for r in high_only} == {"art_paper", "art_podcast"}

    # 3. kind='paper' 与 tag_code（代码 / 中文名 / 别名）过滤
    papers = _browse_articles_impl(db, source_ids=["src_a", "src_pod"], kind="paper")
    assert [r["id"] for r in papers] == ["art_paper"]
    by_alias = _browse_articles_impl(db, source_ids=["src_a"], tag_code="RLHF后训练")
    assert [r["id"] for r in by_alias] == ["art_paper"]

    # 4. get_article 同样携带富化智能字段
    detail = _get_article_impl(db, "art_paper", source_ids=["src_a"])
    assert detail["primary_score"] == 8.6
    assert detail["tags"][0]["code"] == "topic.rl_post_training"

    # 5. search_articles 支持 min_score + kind 联合过滤
    s_hits = run(_search_articles_impl(db, query="reasoning", source_ids=["src_a"], min_score=7.0, kind="paper"))
    assert [r["id"] for r in s_hits] == ["art_paper"]


def test_search_articles_bm25_relevance_multi_queries_short_words_and_deep_excerpt():
    import datetime as dt
    from models.db import ArticleRecord
    from mcp_server import _get_rag_context_impl, _search_articles_impl

    db = make_db_sink()
    today = dt.date.today()
    older_day = (today - dt.timedelta(days=2)).isoformat()
    newer_day = today.isoformat()

    with Session(db.engine) as session:
        # 稍旧但高频紧扣主题的核心长文（同时测试关键词出现在 2200 字之后的邻文摘录）
        filler = "Background paragraph without target term. " * 60
        session.add(ArticleRecord(
            id="deep_embodied",
            title="Embodied Robotics Architecture",
            source_id="src_a",
            content_type="web_article",
            source_url="https://example.test/deep",
            publish_date=f"{older_day}T09:00:00",
            fetched_date=f"{older_day}T09:05:00",
            has_content=True,
            content=(
                f"{filler} Core section: embodied robotics control loop, "
                "embodied sensorimotor policy, embodied sim-to-real transfer, "
                "and embodied world models."
            ),
            extensions_json="{}",
        ))
        # 更新但只在末尾顺带提过一次的边缘快讯
        session.add(ArticleRecord(
            id="casual_mention",
            title="Weekly Tech Funding Digest",
            source_id="src_a",
            content_type="web_article",
            source_url="https://example.test/digest",
            publish_date=f"{newer_day}T12:00:00",
            fetched_date=f"{newer_day}T12:05:00",
            has_content=True,
            content="Cloud SaaS, fintech, chip supply chain, and one embodied startup.",
            extensions_json="{}",
        ))
        # 中文语料文章 + 两字短词实体「豆包」
        session.add(ArticleRecord(
            id="zh_embodied",
            title="具身智能大模型年度综述",
            source_id="src_a",
            content_type="wechat_article",
            source_url="https://example.test/zh",
            publish_date=f"{newer_day}T08:00:00",
            fetched_date=f"{newer_day}T08:05:00",
            has_content=True,
            content="探讨人形机器人与具身智能算法演进。",
            extensions_json="{}",
        ))
        session.add(ArticleRecord(
            id="short_title_hit",
            title="豆包视觉理解模型技术解读",
            source_id="src_a",
            content_type="wechat_article",
            source_url="https://example.test/doubao1",
            publish_date=f"{older_day}T08:00:00",
            fetched_date=f"{older_day}T08:05:00",
            has_content=True,
            content="多模态架构剖析。",
            extensions_json="{}",
        ))
        session.add(ArticleRecord(
            id="short_body_only",
            title="国产助手横评笔记",
            source_id="src_a",
            content_type="wechat_article",
            source_url="https://example.test/doubao2",
            publish_date=f"{newer_day}T11:00:00",
            fetched_date=f"{newer_day}T11:05:00",
            has_content=True,
            content="测试名单里包含了豆包语音模式。",
            extensions_json="{}",
        ))
        session.commit()

    # 1. 默认 sort_by='relevance'（bm25）：高频核心文排在仅顺嘴提一句的新快讯之前；且深处命中词出现在 summary 窗口
    rel_hits = run(_search_articles_impl(db, query="embodied", source_ids=["src_a"]))
    assert [r["id"] for r in rel_hits] == ["deep_embodied", "casual_mention"]
    assert "embodied" in rel_hits[0]["summary"].lower()

    # 2. sort_by='recent' 显式按日期倒序
    rec_hits = run(_search_articles_impl(db, query="embodied", source_ids=["src_a"], sort_by="recent"))
    assert [r["id"] for r in rec_hits] == ["casual_mention", "deep_embodied"]

    # 3. queries 中英双语并集召回（同时验证无短词词项不被另一带短词词项误裁）
    bilingual = run(_search_articles_impl(
        db,
        queries=["具身智能", "RL embodied"],
        source_ids=["src_a"],
    ))
    bilingual_ids = {r["id"] for r in bilingual}
    assert "zh_embodied" in bilingual_ids

    bilingual_both = run(_search_articles_impl(
        db,
        queries=["具身智能", "embodied"],
        source_ids=["src_a"],
    ))
    assert {"deep_embodied", "casual_mention", "zh_embodied"} <= {r["id"] for r in bilingual_both}

    # 4. <3 字符短词（如「豆包」）既能搜标题也能搜正文，且标题命中排在仅正文提及之前
    short_hits = run(_search_articles_impl(db, query="豆包", source_ids=["src_a"]))
    assert [r["id"] for r in short_hits] == ["short_title_hit", "short_body_only"]

    # 5. 单串多词严格 AND 无命中时自动拆分子词并集召回
    relaxed = run(_search_articles_impl(db, query="embodied nonexistent_xyz_token", source_ids=["src_a"]))
    assert "deep_embodied" in [r["id"] for r in relaxed]

    # 6. get_rag_context 同样能定位 >2000 字深处的关键词邻文，而不是只截开头 filler
    rag_ctx = run(_get_rag_context_impl(db, query="sensorimotor", source_ids=["src_a"]))
    assert "sensorimotor" in rag_ctx


def test_mcp_hot_events_and_event_detail_require_dfeed_and_meter_calls(monkeypatch, tmp_path):
    import datetime as dt
    from dataclasses import replace
    from api import delivery_metering
    from api.feed_service import resolve_subscription_sources_by_token
    from config import RuntimeConfig
    from models.db import (
        ArticleAnalysisRecord,
        ArticleRecord,
        EventMemberRecord,
        EventRecord,
        EventRedirectRecord,
        SourceConfigRecord,
        TokenDeliveryUsageRecord,
    )
    from sqlmodel import select as sql_select
    from mcp_server import build_mcp_app

    app_module = __import__("api.app", fromlist=["app"])
    sink = DatabaseStorage(db_url=f"sqlite:///{tmp_path / 'mcp_events.db'}")
    monkeypatch.setattr(app_module, "db_sink", sink)
    monkeypatch.setattr(
        app_module, "settings", replace(app_module.settings, runtime=RuntimeConfig(role="all"))
    )
    set_test_auth_accounts(monkeypatch, app_module)

    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    stamp = (now - dt.timedelta(hours=2)).isoformat()

    with Session(sink.engine) as session:
        ev = EventRecord(
            status="open",
            title="Major Model Launch",
            first_seen_at=stamp,
            last_member_at=stamp,
            created_at=stamp,
            updated_at=stamp,
        )
        session.add(ev)
        session.flush()
        for aid, sid in (("ev_a1", "media_pub_1"), ("ev_a2", "media_pub_2"), ("ev_hidden", "media_hidden")):
            session.add(ArticleRecord(
                id=aid,
                title=f"Report {aid}",
                content_type="rss_article",
                source_id=sid,
                source_url=f"https://example.test/{aid}",
                publish_date=stamp,
                fetched_date=stamp,
                has_content=True,
                content="Event report body",
                extensions_json="{}",
            ))
            session.flush()
            session.add(ArticleAnalysisRecord(
                article_id=aid,
                status="succeeded",
                quality_score=8.5,
                summary=f"Summary {aid}",
                created_at=stamp,
                updated_at=stamp,
            ))
            session.add(EventMemberRecord(
                event_id=ev.id,
                article_id=aid,
                report_at=stamp,
                first_seen_at=stamp,
                assigned_by="llm",
                created_at=stamp,
            ))
        session.add(SourceConfigRecord(
            source_id="media_hidden",
            source_type="rss",
            fetcher_id="generic_rss",
            name="Hidden Media",
            url="https://example.test/hidden.xml",
            is_enabled=True,
            created_at=stamp,
            updated_at=stamp,
        ))
        from services import source_visibility
        source_visibility.set_source_hidden(session, "media_hidden", True)
        old_ev = EventRecord(
            status="merged",
            title="Old Merged Event",
            first_seen_at=stamp,
            last_member_at=stamp,
            created_at=stamp,
            updated_at=stamp,
        )
        session.add(old_ev)
        session.flush()
        session.add(EventRedirectRecord(
            old_event_id=old_ev.id,
            new_event_id=ev.id,
            reason="manual",
            created_at=stamp,
        ))
        ev_id, old_ev_id = ev.id, old_ev.id
        session.commit()

    with TestClient(app_module.app) as client:
        login_test_user(client)
        dfeed_old = client.post("/api/reader/feed-token/rotate").json()["token"]
        sub_resp = client.post("/api/subscriptions", json={
            "name": "Single Sub",
            "filters": {"source_id": "media_pub_1"},
        })
        assert sub_resp.status_code == 200
        dsub_token = sub_resp.json()["token"]

        mcp = build_mcp_app(
            sink,
            subscription_resolver=resolve_subscription_sources_by_token,
            usage_identity=delivery_metering.resolve_mcp_identity,
            usage_recorder=delivery_metering.record_mcp_usage,
        )

        # 1. 无令牌与 dsub_ 单订阅令牌均被拒绝
        no_tok = _tool_json(run(mcp.call_tool("get_hot_events", {})))
        assert "error" in no_tok and "dfeed_" in no_tok["error"]
        wrong_kind = _tool_json(run(mcp.call_tool("get_hot_events", {"subscription_token": dsub_token})))
        assert "error" in wrong_kind and "dfeed_" in wrong_kind["error"]

        # 2. 有效 dfeed_ 拉取全站热点榜（含成员报道，且隐藏源成员已剔除）
        board = _tool_json(run(mcp.call_tool("get_hot_events", {"window_hours": 48, "subscription_token": dfeed_old})))
        assert board["status"] == "success" and board["count"] == 1
        item = board["items"][0]
        assert item["event_id"] == ev_id
        member_sources = {m["source_id"] for m in item["members"]}
        assert member_sources == {"media_pub_1", "media_pub_2"}

        # 3. get_event_detail 支持旧合并 ID 重定向并标注 merged_into；不存在的事件不记成功调用
        detail = _tool_json(run(mcp.call_tool("get_event_detail", {"event_id": old_ev_id, "subscription_token": dfeed_old})))
        assert detail["status"] == "success"
        assert detail["event"]["event_id"] == ev_id
        assert detail["event"]["merged_into"] == ev_id

        missing = _tool_json(run(mcp.call_tool("get_event_detail", {"event_id": 999999, "subscription_token": dfeed_old})))
        assert missing.get("error_code") == "event_not_found"

        # 4. 轮换令牌后，旧 dfeed_ 再调用被记为作废后被拒（rejected=1）
        dfeed_new = client.post("/api/reader/feed-token/rotate").json()["token"]
        assert dfeed_new != dfeed_old
        retired_call = _tool_json(run(mcp.call_tool("get_hot_events", {"subscription_token": dfeed_old})))
        assert "error" in retired_call

        assert delivery_metering.flush()
        with Session(sink.engine) as session:
            rows = session.exec(
                sql_select(TokenDeliveryUsageRecord).where(TokenDeliveryUsageRecord.username == "user")
            ).all()
            by_ch = {r.channel: r for r in rows}
            assert by_ch["mcp:get_hot_events"].calls == 1
            assert by_ch["mcp:get_hot_events"].items == 1
            assert by_ch["mcp:get_hot_events"].rejected == 1
            assert by_ch["mcp:get_event_detail"].calls == 1
            assert by_ch["mcp:get_event_detail"].items == 1


# ── Issue #362 Wave 1 Codex R1 检视回归测试（覆盖 F1–F16）───────────────────────

def test_wave1_r1_f1_paper_fulltext_summary_cache_never_leaks():
    """F1: 含 fulltext 论文全文速读缓存且无分析摘要时，浏览/搜索/详情/RAG 均不得泄露 extensions.summary_zh。"""
    import datetime as dt
    import json as _json
    from models.db import ArticleRecord
    from mcp_server import _browse_articles_impl, _get_article_impl, _get_rag_context_impl, _search_articles_impl

    db = make_db_sink()
    today = dt.date.today().isoformat()
    private_summary = "PRIVATE_FULLTEXT_READER_SUMMARY_CACHE_DO_NOT_LEAK"
    ext = _json.dumps({
        "summary_zh": private_summary,
        "paper": {
            "content_level": "fulltext",
            "abstract": "Public preserved abstract about transformer scaling.",
            "arxiv_id": "2612.99999",
        },
    })
    with Session(db.engine) as session:
        session.add(ArticleRecord(
            id="paper_ft_1",
            title="Transformer Scaling Law Revisited",
            source_id="src_arxiv",
            content_type="arxiv",
            source_url="https://arxiv.org/abs/2612.99999",
            publish_date=f"{today}T08:00:00",
            fetched_date=f"{today}T08:05:00",
            has_content=True,
            content="Full HTML body with internal sections and transformer scaling.",
            extensions_json=ext,
        ))
        session.commit()

    browsed = _browse_articles_impl(db, source_ids=["src_arxiv"])
    assert browsed[0]["ai_summary"] is None
    assert private_summary not in _json.dumps(browsed, ensure_ascii=False)

    searched = run(_search_articles_impl(db, query="transformer", source_ids=["src_arxiv"]))
    assert searched[0]["ai_summary"] is None
    assert private_summary not in _json.dumps(searched, ensure_ascii=False)

    detail = _get_article_impl(db, "paper_ft_1", source_ids=["src_arxiv"])
    assert detail["ai_summary"] is None
    assert private_summary not in _json.dumps(detail, ensure_ascii=False)

    rag = run(_get_rag_context_impl(db, query="transformer", source_ids=["src_arxiv"]))
    assert private_summary not in rag


def test_wave1_r1_f2_f3_f7_f8_http_subscription_search_and_deactivated_account_and_admin_catalog(monkeypatch, tmp_path):
    """F2/F7: HTTP 单订阅检索减去隐藏源、保留 recent 顺序与 top_k=0/>100 契约；
    F3: 停用账号与孤儿令牌行拒绝访问并记作废被拒；
    F8: 管理员无订阅时 list_sources 不把全库公开源/临时源误标为 subscribed=True，且退役源无条件排除。"""
    import datetime as dt
    from dataclasses import replace
    from api import delivery_metering
    from api.feed_service import (
        resolve_explicit_subscribed_sources_by_token,
        resolve_subscription_sources_by_token,
    )
    from config import RuntimeConfig
    from models.db import (
        ArticleRecord,
        ReaderFeedTokenRecord,
        SourceConfigRecord,
        TokenDeliveryUsageRecord,
        UserRecord,
    )
    from services import source_visibility
    from sqlmodel import select as sql_select
    from mcp_server import build_mcp_app

    app_module = __import__("api.app", fromlist=["app"])
    sink = DatabaseStorage(db_url=f"sqlite:///{tmp_path / 'r1_f2378.db'}")
    monkeypatch.setattr(app_module, "db_sink", sink)
    monkeypatch.setattr(
        app_module, "settings", replace(app_module.settings, runtime=RuntimeConfig(role="all"))
    )
    set_test_auth_accounts(monkeypatch, app_module)

    today = dt.date.today()
    older = (today - dt.timedelta(days=2)).isoformat()
    newer = today.isoformat()
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()

    with Session(sink.engine) as session:
        # 旧文标题命中 vs 新文正文命中（验证 HTTP vector/search 仍按发布日期倒序，且支持 >100）
        session.add(ArticleRecord(
            id="old_title_hit",
            title="Agent Framework Overview",
            source_id="src_vis",
            content_type="rss_article",
            source_url="https://example.test/old",
            publish_date=f"{older}T09:00:00",
            fetched_date=now_iso,
            has_content=True,
            content="General notes.",
            extensions_json="{}",
        ))
        session.add(ArticleRecord(
            id="new_body_hit",
            title="Daily Release Log",
            source_id="src_vis",
            content_type="rss_article",
            source_url="https://example.test/new",
            publish_date=f"{newer}T12:00:00",
            fetched_date=now_iso,
            has_content=True,
            content="Includes agent framework updates.",
            extensions_json='{"summary_zh": "PRIVATE_HTTP_FULLTEXT_CACHE_999", "paper": {"content_level": "fulltext", "abstract": "Public agent abstract."}}',
        ))
        session.add(ArticleRecord(
            id="hidden_art",
            title="Agent Secret Source",
            source_id="src_hid",
            content_type="rss_article",
            source_url="https://example.test/hid",
            publish_date=f"{newer}T13:00:00",
            fetched_date=now_iso,
            has_content=True,
            content="Hidden agent article.",
            extensions_json="{}",
        ))
        # 105 篇额外命中测试 top_k=105 不被截到 100
        for idx in range(105):
            session.add(ArticleRecord(
                id=f"bulk_{idx:03d}",
                title=f"Bulk Entry {idx}",
                source_id="src_bulk",
                content_type="rss_article",
                source_url=f"https://example.test/b/{idx}",
                publish_date=f"{older}T01:00:00",
                fetched_date=now_iso,
                has_content=True,
                content="Contains keyword marathon_token_xyz.",
                extensions_json="{}",
            ))
        # 临时源 + 退役源
        session.add(SourceConfigRecord(
            source_id="src_prov_admin",
            source_type="web",
            fetcher_id="",
            name="Provisional Unsub",
            url="https://example.test/prov",
            origin="ingest",
            admission_status="provisional",
            is_enabled=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.add(SourceConfigRecord(
            source_id="src_retired_sub",
            source_type="rss",
            fetcher_id="generic_rss",
            name="Retired RSS",
            url="https://example.test/ret.xml",
            retired_at=now_iso,
            is_enabled=False,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        # 孤儿令牌行（无对应 UserRecord）
        from api.tokens import hash_subscription_token
        session.add(ReaderFeedTokenRecord(
            owner_username="orphan_ghost_user",
            token_hash=hash_subscription_token("dfeed_orphan_token_123"),
            token_preview="...123",
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.commit()
        source_visibility.set_source_hidden(session, "src_hid", True)

    with TestClient(app_module.app) as client:
        # F8: 管理员无订阅（登录后清空默认播种订阅）时 list_sources 全部 subscribed=False，且不露出临时源与退役源
        from models.db import ReaderSubscriptionRecord
        login_test_admin(client)
        admin_token = client.post("/api/reader/feed-token/rotate").json()["token"]
        with Session(sink.engine) as session:
            for sub_row in session.exec(
                sql_select(ReaderSubscriptionRecord).where(ReaderSubscriptionRecord.owner_username == "admin")
            ).all():
                session.delete(sub_row)
            session.commit()
        mcp = build_mcp_app(
            sink,
            subscription_resolver=resolve_subscription_sources_by_token,
            subscribed_resolver=resolve_explicit_subscribed_sources_by_token,
            usage_identity=delivery_metering.resolve_mcp_identity,
            usage_recorder=delivery_metering.record_mcp_usage,
        )
        admin_sources = _tool_json(run(mcp.call_tool("list_sources", {"subscription_token": admin_token})))
        admin_by_id = {s["source_id"]: s for s in admin_sources}
        assert "src_prov_admin" not in admin_by_id
        assert "src_retired_sub" not in admin_by_id
        assert all(s["subscribed"] is False for s in admin_sources)

        # 普通用户残留了退役源订阅时，MCP list_sources 仍无条件排除退役源
        login_test_user(client)
        user_dfeed = client.post("/api/reader/feed-token/rotate").json()["token"]
        sub_ret = client.post("/api/subscriptions", json={
            "name": "Legacy Retired Sub",
            "filters": {"source_id": "src_vis"},
        }).json()
        # 直接在库里把残留订阅改为指向退役源（模拟订阅在先、源退役在后）
        from models.db import ReaderSubscriptionRecord
        with Session(sink.engine) as session:
            sub_rec = session.get(ReaderSubscriptionRecord, sub_ret["id"])
            sub_rec.filters_json = '{"source_ids": "src_vis,src_retired_sub"}'
            session.add(sub_rec)
            session.commit()
        user_sources_list = _tool_json(run(mcp.call_tool("list_sources", {"subscription_token": user_dfeed})))
        user_by_id = {s["source_id"]: s for s in user_sources_list}
        assert "src_retired_sub" not in user_by_id
        assert user_by_id["src_vis"]["subscribed"] is True

        # F2 + F7: HTTP 单订阅检索排除隐藏源；若显式源全被隐藏则返回空而非放大全库；保持 recent 倒序与 top_k=0 / >100
        sub_mix = client.post("/api/subscriptions", json={
            "name": "Mix Sub",
            "filters": {"source_ids": "src_vis"},
        }).json()
        with Session(sink.engine) as session:
            rec_mix = session.get(ReaderSubscriptionRecord, sub_mix["id"])
            rec_mix.filters_json = '{"source_ids": "src_vis,src_hid"}'
            session.add(rec_mix)
            session.commit()
        sub_only_hid = client.post("/api/subscriptions", json={
            "name": "Only Hidden",
            "filters": {"source_id": "src_vis"},
        }).json()
        with Session(sink.engine) as session:
            rec_hid = session.get(ReaderSubscriptionRecord, sub_only_hid["id"])
            rec_hid.filters_json = '{"source_id": "src_hid"}'
            session.add(rec_hid)
            session.commit()
        sub_bulk = client.post("/api/subscriptions", json={
            "name": "Bulk Sub",
            "filters": {"source_id": "src_bulk"},
        }).json()

        client.cookies.clear()
        r_mix = client.post(
            f"/api/public/subscriptions/{sub_mix['id']}/vector/search",
            headers={"Authorization": f"Bearer {sub_mix['token']}"},
            json={"query": "agent", "top_k": 10},
        ).json()
        assert r_mix["scoped_source_ids"] == ["src_vis"]
        assert [x["id"] for x in r_mix["results"]] == ["new_body_hit", "old_title_hit"]
        assert "PRIVATE_HTTP_FULLTEXT_CACHE_999" not in str(r_mix)

        r_zero = client.post(
            f"/api/public/subscriptions/{sub_mix['id']}/vector/search",
            headers={"Authorization": f"Bearer {sub_mix['token']}"},
            json={"query": "agent", "top_k": 0},
        ).json()
        assert r_zero["results"] == []

        r_hid = client.post(
            f"/api/public/subscriptions/{sub_only_hid['id']}/vector/search",
            headers={"Authorization": f"Bearer {sub_only_hid['token']}"},
            json={"query": "agent", "top_k": 10},
        ).json()
        assert r_hid["scoped_source_ids"] == [] and r_hid["results"] == []

        r_bulk = client.post(
            f"/api/public/subscriptions/{sub_bulk['id']}/vector/search",
            headers={"Authorization": f"Bearer {sub_bulk['token']}"},
            json={"query": "marathon_token_xyz", "top_k": 105},
        ).json()
        assert r_bulk["count"] == 105

        # F3: 先用 user_dfeed 成功调一次留账，随后停用账户；停用账户与孤儿令牌均被拒且停用旧账记 rejected=1
        ok_ev = _tool_json(run(mcp.call_tool("get_hot_events", {"subscription_token": user_dfeed})))
        assert ok_ev["status"] == "success"
        assert delivery_metering.flush()

        orphan_ev = _tool_json(run(mcp.call_tool("get_hot_events", {"subscription_token": "dfeed_orphan_token_123"})))
        assert "error" in orphan_ev

        with Session(sink.engine) as session:
            u = session.get(UserRecord, "user")
            u.is_active = False
            session.add(u)
            session.commit()

        disabled_ev = _tool_json(run(mcp.call_tool("get_hot_events", {"subscription_token": user_dfeed})))
        assert "error" in disabled_ev
        disabled_browse = _tool_json(run(mcp.call_tool("browse_articles", {"subscription_token": user_dfeed})))
        first_err = disabled_browse[0] if isinstance(disabled_browse, list) else disabled_browse
        assert "error" in first_err
        assert client.get("/api/public/feed/events", headers={"Authorization": f"Bearer {user_dfeed}"}).status_code == 401

        assert delivery_metering.flush()
        with Session(sink.engine) as session:
            row = session.exec(
                sql_select(TokenDeliveryUsageRecord).where(
                    TokenDeliveryUsageRecord.username == "user",
                    TokenDeliveryUsageRecord.channel == "mcp:get_hot_events",
                )
            ).one()
            assert row.calls == 1 and row.rejected == 1

        # F3 正常删号：建号 → 签发 dfeed_ 成功调一次 → delete_user → 旧令牌拒绝并落入 deleted:<user> 墓碑计量
        from services import accounts as accounts_service
        with Session(sink.engine) as session:
            accounts_service.create_user(session, "temp_reader", "pass123456", "user")
        resp_login = client.post("/api/auth/login", json={"username": "temp_reader", "password": "pass123456"})
        assert resp_login.status_code == 200
        temp_dfeed = client.post("/api/reader/feed-token/rotate").json()["token"]
        assert _tool_json(run(mcp.call_tool("get_hot_events", {"subscription_token": temp_dfeed})))["status"] == "success"
        assert delivery_metering.flush()
        with Session(sink.engine) as session:
            accounts_service.delete_user(session, "temp_reader")
        deleted_ev = _tool_json(run(mcp.call_tool("get_hot_events", {"subscription_token": temp_dfeed})))
        assert "error" in deleted_ev
        assert delivery_metering.flush()
        with Session(sink.engine) as session:
            tomb_row = session.exec(
                sql_select(TokenDeliveryUsageRecord).where(
                    TokenDeliveryUsageRecord.username == "deleted:temp_reader",
                    TokenDeliveryUsageRecord.channel == "mcp:get_hot_events",
                )
            ).one()
            assert tomb_row.calls == 1 and tomb_row.rejected == 1


def test_wave1_r1_f4_f5_f9_f10_f11_f13_f14_f15_f16_edge_cases():
    """批量覆盖 F4/F5/F9/F10/F11/F13/F14/F15/F16 全部检索、评分空白、计量、预算与边界条件。"""
    import datetime as dt
    from llm.article_analysis_prompt import CONTENT_VALUE_SCORING_VERSION
    from models.db import (
        ArticleAnalysisRecord,
        ArticleRecord,
        ArticleTagAssignmentRecord,
        CmsTagRecord,
    )
    from mcp_server import (
        _browse_articles_impl,
        _get_rag_context_impl,
        _search_articles_impl,
        build_mcp_app,
    )

    db = make_db_sink()
    today = dt.date.today().isoformat()
    older = (dt.date.today() - dt.timedelta(days=3)).isoformat()
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()

    with Session(db.engine) as session:
        # F11: 归档里恰有 source_id='__none__'，零订阅域浏览必须仍为空
        session.add(ArticleRecord(
            id="sentinel_art",
            title="Sentinel Source Article",
            source_id="__none__",
            content_type="rss_article",
            source_url="https://example.test/none",
            publish_date=f"{today}T08:00:00",
            fetched_date=now_iso,
            has_content=True,
            content="Should never match empty scope.",
            extensions_json="{}",
        ))
        # F4: 域外同时含 alpha_term 与 beta_term，域内两篇各含其一；以及全短词 "AI RL" 分别命中
        session.add(ArticleRecord(
            id="out_both",
            title="Out of Scope Both",
            source_id="src_out",
            content_type="rss_article",
            source_url="https://example.test/out",
            publish_date=f"{today}T09:00:00",
            fetched_date=now_iso,
            has_content=True,
            content="Contains alpha_term and beta_term together.",
            extensions_json="{}",
        ))
        session.add(ArticleRecord(
            id="in_alpha",
            title="In Scope Alpha",
            source_id="src_in",
            content_type="rss_article",
            source_url="https://example.test/a",
            publish_date=f"{today}T09:00:00",
            fetched_date=now_iso,
            has_content=True,
            content="Includes alpha_term and AI discussion.",
            extensions_json="{}",
        ))
        session.add(ArticleRecord(
            id="in_beta",
            title="In Scope Beta",
            source_id="src_in",
            content_type="rss_article",
            source_url="https://example.test/b",
            publish_date=f"{today}T10:00:00",
            fetched_date=now_iso,
            has_content=True,
            content="Includes beta_term and RL discussion.",
            extensions_json="{}",
        ))
        # F10: 规范标签短词命中 vs 更新的正文弱命中；以及未完整满足短词约束时不虚增 hit_counts
        tag_k2 = CmsTagRecord(
            code="entity.k2",
            kind="entity",
            name_zh="K2",
            name_en="K2",
            normalized_name="k2",
            status="active",
            user_selectable=True,
            created_at=now_iso,
            updated_at=now_iso,
        )
        session.add(tag_k2)
        session.flush()
        session.add(ArticleRecord(
            id="tag_hit_older",
            title="Moonshot Model Release",
            source_id="src_tag",
            content_type="rss_article",
            source_url="https://example.test/k2tag",
            publish_date=f"{older}T08:00:00",
            fetched_date=now_iso,
            has_content=True,
            content="New flagship model architecture.",
            extensions_json="{}",
        ))
        session.add(ArticleRecord(
            id="body_hit_newer",
            title="General Weekly Notes",
            source_id="src_tag",
            content_type="rss_article",
            source_url="https://example.test/k2body",
            publish_date=f"{today}T11:00:00",
            fetched_date=now_iso,
            has_content=True,
            content="Briefly mentions K2 in passing.",
            extensions_json="{}",
        ))
        session.flush()
        session.add(ArticleTagAssignmentRecord(
            article_id="tag_hit_older",
            tag_id=tag_k2.id,
            tag_kind="entity",
            is_primary=True,
            relevance=0.95,
            assignment_source="llm",
            created_at=now_iso,
            updated_at=now_iso,
        ))
        # F10 词组未满足短词不加分：doc_partial 仅含 benchmark_xyz（不含 RL），doc_full 同时含 benchmark_xyz 与 RL
        session.add(ArticleRecord(
            id="doc_partial",
            title="benchmark_xyz benchmark_xyz overview",
            source_id="src_rank",
            content_type="rss_article",
            source_url="https://example.test/p1",
            publish_date=f"{today}T12:00:00",
            fetched_date=now_iso,
            has_content=True,
            content="benchmark_xyz evaluation only.",
            extensions_json="{}",
        ))
        session.add(ArticleRecord(
            id="doc_full",
            title="Evaluation Report",
            source_id="src_rank",
            content_type="rss_article",
            source_url="https://example.test/p2",
            publish_date=f"{older}T08:00:00",
            fetched_date=now_iso,
            has_content=True,
            content="benchmark_xyz evaluation with RL training.",
            extensions_json="{}",
        ))
        # F13 + F15: 带空白的 content_kind=' tutorial ' / content_type='podcast_episode '，以及 23:59:59.500Z 时间戳
        session.add(ArticleRecord(
            id="ws_tutorial",
            title="Whitespace Kind Tutorial",
            source_id="src_ws",
            content_type="rss_article",
            source_url="https://example.test/wst",
            publish_date=f"{today}T23:59:59.500Z",
            fetched_date=now_iso,
            has_content=True,
            content="Detailed tutorial content " * 40,
            extensions_json="{}",
        ))
        session.add(ArticleRecord(
            id="ws_podcast",
            title="Whitespace Podcast Type",
            source_id="src_ws",
            content_type="podcast_episode ",
            source_url="https://example.test/wsp",
            publish_date=f"{today}T20:00:00",
            fetched_date=now_iso,
            has_content=True,
            content="Podcast notes",
            extensions_json="{}",
        ))
        session.flush()
        session.add(ArticleAnalysisRecord(
            article_id="ws_tutorial",
            status="succeeded",
            quality_score=6.0,
            content_value=9.0,
            content_value_version=CONTENT_VALUE_SCORING_VERSION,
            content_kind=" tutorial ",
            summary="这是一篇非常详尽的工程实践教程摘要。" * 4,
            analyzed_at=now_iso,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.add(ArticleAnalysisRecord(
            article_id="ws_podcast",
            status="succeeded",
            quality_score=None,
            content_value=8.8,
            content_value_version=CONTENT_VALUE_SCORING_VERSION,
            analyzed_at=now_iso,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.commit()

    # F11: 空订阅域即使存在 __none__ 源也返回空
    assert _browse_articles_impl(db, source_ids=[]) == []

    # F4: 域外文章含双词不会压制域内的 AND→OR 回退；全短词 "AI RL" 同样回退并集召回两篇
    in_hits = run(_search_articles_impl(db, query="alpha_term beta_term", source_ids=["src_in"]))
    assert {r["id"] for r in in_hits} == {"in_alpha", "in_beta"}
    short_pair = run(_search_articles_impl(db, query="AI RL", source_ids=["src_in"]))
    assert {r["id"] for r in short_pair} == {"in_alpha", "in_beta"}

    # F10: 规范标签短词命中（tier=2）排在更新但仅正文提及（tier=3）之前；完整满足双词组的排在单组命中之前
    k2_hits = run(_search_articles_impl(db, query="K2", source_ids=["src_tag"]))
    assert [r["id"] for r in k2_hits] == ["tag_hit_older", "body_hit_newer"]
    multi_q = run(_search_articles_impl(
        db,
        queries=["benchmark_xyz", "RL benchmark_xyz"],
        top_k=1,
        source_ids=["src_rank"],
    ))
    assert [r["id"] for r in multi_q] == ["doc_full"]

    # F13 + F15: 带空白的 content_kind=' tutorial ' SQL 主分为 9.0，podcast_episode 带尾空白无 quality_score 时主分为 None 不被 min_score=8 误放行；
    # 且 publish_date_end=today 能命中 23:59:59.500Z
    ws_hits = _browse_articles_impl(
        db,
        source_ids=["src_ws"],
        min_score=8.0,
        publish_date_start=today,
        publish_date_end=today,
    )
    assert [r["id"] for r in ws_hits] == ["ws_tutorial"]
    assert ws_hits[0]["primary_score"] == 9.0

    # F14: max_chars=220 时首块与总长均严格 <= 220（含分隔符与 AI 摘要）
    tight_ctx = run(_get_rag_context_impl(db, query="tutorial", source_ids=["src_ws"], max_chars=220))
    assert 0 < len(tight_ctx) <= 220

    # F9 + F16: 非法 kind/sort_by 与含 NUL 的查询直接返回错误，且不触发成功调用计量
    metered: list[tuple] = []
    mcp = build_mcp_app(
        db,
        subscription_resolver=lambda tok: ["src_in"] if tok == "ok_tok" else None,
        usage_identity=lambda tok: tok,
        usage_recorder=lambda tok, ident, tool, items, ok: metered.append((tool, items, ok)),
    )
    bad_kind = _tool_json(run(mcp.call_tool("browse_articles", {"kind": "not_a_kind", "subscription_token": "ok_tok"})))
    assert "error" in (bad_kind[0] if isinstance(bad_kind, list) else bad_kind)
    bad_sort = _tool_json(run(mcp.call_tool("search_articles", {"query": "alpha_term", "sort_by": "bogus", "subscription_token": "ok_tok"})))
    assert "error" in (bad_sort[0] if isinstance(bad_sort, list) else bad_sort)
    nul_q = _tool_json(run(mcp.call_tool("search_articles", {"query": "\x00", "subscription_token": "ok_tok"})))
    assert "error" in (nul_q[0] if isinstance(nul_q, list) else nul_q)
    too_many_q = _tool_json(run(mcp.call_tool("search_articles", {"queries": [f"term_{i}" for i in range(17)], "subscription_token": "ok_tok"})))
    assert "error" in (too_many_q[0] if isinstance(too_many_q, list) else too_many_q)
    assert metered == []


def test_wave1_r1_f5_f6_f12_large_out_of_scope_and_sql_pushdown_and_batch_names():
    """F5: 5005 篇域外高 BM25 文章不得挤掉域内唯一匹配，且全库 recent/score top_k=1 返回最新/最高分；
    F6: 多组长短混合 queries 走 SQL UNION ALL 下推不拼大 IN；
    F12: 同一配置源 10 篇文章富化只查 1 次 source_configs，短词 top_k=1 SQL 直接带 LIMIT，且全部 7 个工具均为 async。"""
    import datetime as dt
    from sqlalchemy import event, insert
    from models.db import ArticleAnalysisRecord, ArticleRecord, SourceConfigRecord
    from mcp_server import _browse_articles_impl, _search_articles_impl, build_mcp_app

    db = make_db_sink()
    today = dt.date.today().isoformat()
    older = (dt.date.today() - dt.timedelta(days=5)).isoformat()
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()

    bulk_rows = [
        {
            "id": f"out_{i:04d}",
            "title": f"quantum_kernel quantum_kernel quantum_kernel {i}",
            "source_id": "src_noise",
            "content_type": "rss_article",
            "source_url": f"https://example.test/n/{i}",
            "publish_date": f"{older}T01:00:00",
            "fetched_date": now_iso,
            "has_content": True,
            "content": "quantum_kernel repeated high bm25 match AI",
            "extensions_json": "{}",
            "archive_revision": 1,
        }
        for i in range(5005)
    ]
    with Session(db.engine) as session:
        session.execute(insert(ArticleRecord), bulk_rows)
        session.add(SourceConfigRecord(
            source_id="cfg_blog_1",
            source_type="rss",
            fetcher_id="generic_rss",
            name="Configured Tech Blog",
            url="https://example.test/cfg.xml",
            is_enabled=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        for j in range(10):
            aid = f"in_cfg_{j:02d}"
            is_newest = j == 9
            session.add(ArticleRecord(
                id=aid,
                title=f"Post {j}",
                source_id="cfg_blog_1",
                content_type="rss_article",
                source_url=f"https://example.test/c/{j}",
                publish_date=f"{today}T12:{j:02d}:00" if is_newest else f"{today}T08:{j:02d}:00",
                fetched_date=now_iso,
                has_content=True,
                content="Brief note mentioning quantum_kernel and AI once.",
                extensions_json="{}",
            ))
            session.flush()
            if j == 3:
                session.add(ArticleAnalysisRecord(
                    article_id=aid,
                    status="succeeded",
                    quality_score=9.7,
                    summary="Top scored in-scope post.",
                    analyzed_at=now_iso,
                    created_at=now_iso,
                    updated_at=now_iso,
                ))
        session.commit()

    # F5: 5005 篇域外高相关文章存在时，小订阅域仍能召回域内文章；全库 recent/score top_k=1 精准命中最新/最高分
    scoped = run(_search_articles_impl(db, query="quantum_kernel", source_ids=["cfg_blog_1"], top_k=5))
    assert len(scoped) == 5 and all(r["source_id"] == "cfg_blog_1" for r in scoped)

    newest_global = run(_search_articles_impl(db, query="quantum_kernel", sort_by="recent", top_k=1))
    assert [r["id"] for r in newest_global] == ["in_cfg_09"]

    highest_global = run(_search_articles_impl(db, query="quantum_kernel", sort_by="score", top_k=1))
    assert [r["id"] for r in highest_global] == ["in_cfg_03"]

    # F6: 多组长短词混合查询走 UNION ALL 正常返回
    mixed_groups = run(_search_articles_impl(
        db,
        queries=[f"AI quantum_kernel" for _ in range(6)] + ["AI", "quantum_kernel"],
        source_ids=["cfg_blog_1"],
        top_k=3,
    ))
    assert len(mixed_groups) == 3

    # F12: 监听 SQL 语句，确认 10 篇配置源文章浏览仅查 <=1 次 source_configs，且短词 top_k=1 的候选查询包含 LIMIT
    executed_sql: list[str] = []

    def _capture(_conn, _cursor, statement, _params, _ctx, _many):
        executed_sql.append(statement)

    event.listen(db.engine, "before_cursor_execute", _capture)
    try:
        rows = _browse_articles_impl(db, source_ids=["cfg_blog_1"], limit=10)
        assert len(rows) == 10
        assert all(r["source_name"] == "Configured Tech Blog" for r in rows)
        cfg_queries = [s for s in executed_sql if "source_configs" in s.lower()]
        assert len(cfg_queries) == 1

        executed_sql.clear()
        short_top1 = run(_search_articles_impl(db, query="AI", sort_by="recent", top_k=1))
        assert [r["id"] for r in short_top1] == ["in_cfg_09"]
        like_selects = [s for s in executed_sql if " like " in s.lower()]
        assert like_selects and all("limit" in s.lower() for s in like_selects)
    finally:
        event.remove(db.engine, "before_cursor_execute", _capture)

    # F12: 全部 7 个注册工具均为 async（不在事件循环上同步执行 SQLite I/O）
    mcp = build_mcp_app(db, subscription_resolver=lambda _t: ["cfg_blog_1"])
    for tool_obj in mcp._tool_manager.list_tools():
        assert tool_obj.is_async is True, f"Tool {tool_obj.name} must be async"


def test_wave1_r2_f6_f13_f14_f15_f16_remaining_gaps(monkeypatch, tmp_path):
    """覆盖 Codex R2 指出的 5 项剩余缺口：
    F6: 16 个合法词组 × 2500 个来源经 json_each 单参数打包，绑定参数远低于 32766；
    F13: 全角空格 '\\u3000tutorial\\u3000' 与不换行空格 'podcast_episode\\u00a0' SQL/Python 评分 100% 一致；
    F14: get_rag_context 在 max_chars=80/0/-1 下严格遵守预算与参数校验（不强抬 200）；
    F15: 跨时区等价时刻 '15:00:00Z' vs '23:00:00+08:00' 命中，纯日期 '9999-12-31' 不触发 OverflowError；
    F16: HTTP vector/search 遇到 NUL 或超限分词返回 400 且不记成功调用。"""
    import datetime as dt
    from dataclasses import replace
    from sqlalchemy import event
    from sqlmodel import select as sql_select
    from api import delivery_metering
    from config import RuntimeConfig
    from llm.article_analysis_prompt import CONTENT_VALUE_SCORING_VERSION
    from models.db import ArticleAnalysisRecord, ArticleRecord, TokenDeliveryUsageRecord
    from mcp_server import (
        _browse_articles_impl,
        _get_rag_context_impl,
        _search_articles_impl,
        build_mcp_app,
    )

    db = make_db_sink()
    today = dt.date.today().isoformat()
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()

    with Session(db.engine) as session:
        # F13 + F15: 全角空格 '\u3000tutorial\u3000' + '+08:00' 时间戳；不换行空格 'podcast_episode\u00a0'
        session.add(ArticleRecord(
            id="u_ws_tut",
            title="Unicode Space Tutorial",
            source_id="src_target_2047",
            content_type="rss_article",
            source_url="https://example.test/utut",
            publish_date=f"{today}T23:00:00+08:00",
            fetched_date=now_iso,
            has_content=True,
            content="Deep dive into distributed_consensus_xyz and AI architecture." * 10,
            extensions_json="{}",
        ))
        session.add(ArticleRecord(
            id="u_ws_pod",
            title="NBSP Podcast",
            source_id="src_target_2047",
            content_type="podcast_episode\u00a0",
            source_url="https://example.test/upod",
            publish_date=f"{today}T22:00:00+08:00",
            fetched_date=now_iso,
            has_content=True,
            content="Podcast discussion on distributed_consensus_xyz.",
            extensions_json="{}",
        ))
        session.add(ArticleRecord(
            id="max_date_art",
            title="Far Future Archive Entry",
            source_id="src_target_2047",
            content_type="rss_article",
            source_url="https://example.test/maxd",
            publish_date="9999-12-31T23:59:59.500Z",
            fetched_date=now_iso,
            has_content=True,
            content="Max calendar date test distributed_consensus_xyz.",
            extensions_json="{}",
        ))
        # F15 微秒级边界：23:00:00.123789+08:00 (== 15:00:00.123789Z) 与 23:00:00.123400+08:00 (> 15:00:00.123000Z)
        session.add(ArticleRecord(
            id="usec_precise",
            title="Microsecond Exact Boundary",
            source_id="src_usec",
            content_type="rss_article",
            source_url="https://example.test/usec1",
            publish_date=f"{today}T23:00:00.123789+08:00",
            fetched_date=now_iso,
            has_content=True,
            content="usec_token_alpha exact microsecond instant.",
            extensions_json="{}",
        ))
        session.add(ArticleRecord(
            id="usec_neighbor",
            title="Microsecond 400us Later",
            source_id="src_usec",
            content_type="rss_article",
            source_url="https://example.test/usec2",
            publish_date=f"{today}T23:00:00.123400+08:00",
            fetched_date=now_iso,
            has_content=True,
            content="usec_token_beta 400 microseconds past boundary.",
            extensions_json="{}",
        ))
        session.flush()
        session.add(ArticleAnalysisRecord(
            article_id="u_ws_tut",
            status="succeeded",
            quality_score=6.0,
            content_value=9.0,
            content_value_version=CONTENT_VALUE_SCORING_VERSION,
            content_kind="\u3000tutorial\u3000",
            summary="详尽的全角空白测试摘要。" * 5,
            analyzed_at=now_iso,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.add(ArticleAnalysisRecord(
            article_id="u_ws_pod",
            status="succeeded",
            quality_score=None,
            content_value=8.8,
            content_value_version=CONTENT_VALUE_SCORING_VERSION,
            analyzed_at=now_iso,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.commit()

    # F6: 16 个合法词组 × 2500 个来源，记录实际 SQLite 绑定参数上限
    large_sources = [f"src_target_{i}" for i in range(2500)]
    sixteen_queries = [f"distributed_consensus_xyz term_{i}" for i in range(15)] + ["AI distributed_consensus_xyz"]
    max_bind_count = 0

    def _count_params(_conn, _cursor, _stmt, params, _ctx, _many):
        nonlocal max_bind_count
        if isinstance(params, (tuple, list, dict)):
            max_bind_count = max(max_bind_count, len(params))

    event.listen(db.engine, "before_cursor_execute", _count_params)
    try:
        f6_hits = run(_search_articles_impl(
            db,
            queries=sixteen_queries,
            source_ids=large_sources,
            min_score=8.0,
            top_k=10,
        ))
    finally:
        event.remove(db.engine, "before_cursor_execute", _count_params)
    assert [r["id"] for r in f6_hits] == ["u_ws_tut"]
    assert f6_hits[0]["primary_score"] == 9.0
    assert 0 < max_bind_count < 1000  # 远低于 SQLite 32766 上限

    # F13: 浏览侧同样验证全角空格 tutorial 入选（主分 9.0），不换行空格播客（主分 None）被 min_score=8 排除
    f13_browse = _browse_articles_impl(db, source_ids=["src_target_2047"], min_score=8.0)
    assert [r["id"] for r in f13_browse] == ["u_ws_tut"]

    # F15: '23:00:00+08:00' 与 UTC '15:00:00Z' 为同一时刻，上界 '15:00:00Z' 必须命中，'14:59:59Z' 必须排除；
    # 纯日期 '9999-12-31' 不抛 OverflowError
    tz_hit = _browse_articles_impl(
        db,
        source_ids=["src_target_2047"],
        publish_date_start=f"{today}T15:00:00Z",
        publish_date_end=f"{today}T15:00:00Z",
    )
    assert [r["id"] for r in tz_hit] == ["u_ws_tut"]
    tz_miss = _browse_articles_impl(
        db,
        source_ids=["src_target_2047"],
        publish_date_end=f"{today}T14:59:59Z",
    )
    assert "u_ws_tut" not in [r["id"] for r in tz_miss]
    tz_search = run(_search_articles_impl(
        db,
        query="distributed_consensus_xyz",
        source_ids=["src_target_2047"],
        publish_date_gte=f"{today}T15:00:00Z",
        publish_date_lte=f"{today}T15:00:00Z",
    ))
    assert [r["id"] for r in tz_search] == ["u_ws_tut"]
    max_date_hits = _browse_articles_impl(
        db,
        source_ids=["src_target_2047"],
        publish_date_start="9999-12-31",
        publish_date_end="9999-12-31",
    )
    assert [r["id"] for r in max_date_hits] == ["max_date_art"]

    # F15 微秒边界：23:00:00.123789+08:00 恰好命中上下界 15:00:00.123789Z；23:00:00.123400+08:00 晚于 15:00:00.123000Z 必须排除
    exact_bound = f"{today}T15:00:00.123789Z"
    assert [r["id"] for r in _browse_articles_impl(
        db, source_ids=["src_usec"], publish_date_start=exact_bound, publish_date_end=exact_bound,
    )] == ["usec_precise"]
    assert [r["id"] for r in run(_search_articles_impl(
        db, query="usec_token_alpha", source_ids=["src_usec"],
        publish_date_gte=exact_bound, publish_date_lte=exact_bound,
    ))] == ["usec_precise"]

    tight_upper = f"{today}T15:00:00.123000Z"
    assert _browse_articles_impl(db, source_ids=["src_usec"], publish_date_end=tight_upper) == []
    assert run(_search_articles_impl(
        db, query="usec_token_beta", source_ids=["src_usec"], publish_date_lte=tight_upper,
    )) == []

    # F14: max_chars=80 返回 <=80 字符；max_chars=0 返回空串且 items=0；max_chars=-1 报错且不计调用
    ctx_80 = run(_get_rag_context_impl(db, query="distributed_consensus_xyz", source_ids=["src_target_2047"], max_chars=80))
    assert 0 < len(ctx_80) <= 80
    ctx_0 = run(_get_rag_context_impl(db, query="distributed_consensus_xyz", source_ids=["src_target_2047"], max_chars=0))
    assert ctx_0 == ""

    rag_metered: list[tuple] = []
    mcp = build_mcp_app(
        db,
        subscription_resolver=lambda tok: ["src_target_2047"] if tok == "ok" else None,
        usage_identity=lambda tok: tok,
        usage_recorder=lambda _t, _i, tool, items, ok: rag_metered.append((tool, items, ok)),
    )
    res_neg = _tool_text(run(mcp.call_tool("get_rag_context", {"query": "AI", "max_chars": -1, "subscription_token": "ok"})))
    assert res_neg.startswith("ERROR:")
    assert rag_metered == []
    res_zero = _tool_text(run(mcp.call_tool("get_rag_context", {"query": "AI", "max_chars": 0, "subscription_token": "ok"})))
    assert res_zero == ""
    assert rag_metered == [("get_rag_context", 0, True)]

    # F16: HTTP vector/search 传 NUL 或 >16 词时回 400，且不落成功调用计量
    app_module = __import__("api.app", fromlist=["app"])
    http_sink = DatabaseStorage(db_url=f"sqlite:///{tmp_path / 'r2_f16.db'}")
    monkeypatch.setattr(app_module, "db_sink", http_sink)
    monkeypatch.setattr(
        app_module, "settings", replace(app_module.settings, runtime=RuntimeConfig(role="all"))
    )
    set_test_auth_accounts(monkeypatch, app_module)
    with TestClient(app_module.app) as client:
        login_test_user(client)
        sub = client.post("/api/subscriptions", json={
            "name": "F16 Sub",
            "filters": {"source_id": "src_target_2047"},
        }).json()
        client.cookies.clear()
        headers = {"Authorization": f"Bearer {sub['token']}"}
        url = f"/api/public/subscriptions/{sub['id']}/vector/search"
        resp_nul = client.post(url, headers=headers, json={"query": "\x00"})
        assert resp_nul.status_code == 400
        resp_words = client.post(url, headers=headers, json={"query": " ".join(f"word_{i}" for i in range(17))})
        assert resp_words.status_code == 400
        assert delivery_metering.flush()
        with Session(http_sink.engine) as session:
            usage_rows = session.exec(sql_select(TokenDeliveryUsageRecord)).all()
            assert usage_rows == []


# ── Issue #362 Wave 2: 个人偏好、定制早报、兴趣命中、公共精选、播客原稿片段、收藏夹与技能包 v2 ──


def test_article_time_accepts_lowercase_z_and_sqlite_utc_microsecond():
    """Wave 1 R4 观察项回归：RFC 3339 小写 'z' 与大写 'Z' 在 parse_article_time 及 SQLite dorami_utc_iso 中等价。"""
    import datetime as dt
    from services.article_time import parse_article_time
    from mcp_server import _browse_articles_impl, _search_articles_impl

    t_upper = parse_article_time("2026-12-10T15:00:00.123789Z")
    t_lower = parse_article_time("2026-12-10T15:00:00.123789z")
    assert t_upper is not None and t_upper == t_lower

    db = make_db_sink()
    today = dt.date.today().isoformat()
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    with Session(db.engine) as session:
        from models.db import ArticleRecord

        session.add(ArticleRecord(
            id="lower_z_art",
            title="Lowercase z Timestamp",
            source_id="src_z",
            content_type="rss_article",
            source_url="https://example.test/lz",
            publish_date=f"{today}T15:00:00.123789z",
            fetched_date=now_iso,
            has_content=True,
            content="lowercase_z_unique_token discussion.",
            extensions_json="{}",
        ))
        session.commit()

    bound_shanghai = f"{today}T23:00:00.123789+08:00"
    assert [r["id"] for r in _browse_articles_impl(
        db, source_ids=["src_z"], publish_date_start=bound_shanghai, publish_date_end=bound_shanghai,
    )] == ["lower_z_art"]
    assert [r["id"] for r in run(_search_articles_impl(
        db, query="lowercase_z_unique_token", source_ids=["src_z"],
        publish_date_gte=bound_shanghai, publish_date_lte=bound_shanghai,
    ))] == ["lower_z_art"]


def test_mcp_prompts_manifest_and_rendering():
    """4 个快捷交互 Prompt 全部注册且渲染后明确指引直接调用工具（不盲目索要明文令牌）。"""
    from mcp_server import MCP_PROMPTS_MANIFEST, build_mcp_app

    db = make_db_sink()
    mcp = build_mcp_app(db, subscription_resolver=lambda _t: ["src_a"])
    prompts = run(mcp.list_prompts())
    registered = [p.name for p in prompts]
    manifest = [p["name"] for p in MCP_PROMPTS_MANIFEST]
    assert set(registered) == set(manifest) == {
        "what_i_care_about",
        "today_brief",
        "hot_events",
        "topic_deep_dive",
    }

    res_care = run(mcp.get_prompt("what_i_care_about", {"days": "5"}))
    care_text = res_care.messages[0].content.text
    assert "get_my_preferences" in care_text and "query_interest_matches" in care_text
    assert "days=5" in care_text

    res_brief = run(mcp.get_prompt("today_brief", {"report_date": "2026-12-10"}))
    brief_text = res_brief.messages[0].content.text
    assert "report_date='2026-12-10'" in brief_text and "get_curated_digest" in brief_text

    res_hot = run(mcp.get_prompt("hot_events", {"window_hours": "24"}))
    assert "window_hours=24" in res_hot.messages[0].content.text

    res_dive = run(mcp.get_prompt("topic_deep_dive", {"topic": "具身智能", "days": "14"}))
    dive_text = res_dive.messages[0].content.text
    assert "具身智能" in dive_text and "search_podcast_transcripts" in dive_text


def test_get_my_preferences_and_get_personal_brief_readonly_and_credential_isolation(monkeypatch, tmp_path):
    """验证 get_my_preferences 与 get_personal_brief：
    1. 仅认 dfeed_，拒绝 dsub_ 与匿名；
    2. get_my_preferences 返回真实订阅（不含隐藏源、退役源与含凭证私有 feed，绝不透出原始 URL）、兴趣标签与自定义兴趣；
    3. get_personal_brief 100% 纯只读（not_started 时不建行、不触发 LLM），ready 时支持按板块名或通道名过滤，
       并从条目、关联报道、expected/due/pending_sources 及 custom_interest_summary 中彻底剥离含凭证私有 feed；
    4. 非法日期（如紧凑格式 '20261210'）与非法 section / NUL 前置报错且不计成功调用。"""
    import datetime as dt
    import json
    from sqlmodel import select as sql_select
    from api import delivery_metering
    from api.routers import personal_briefs as personal_briefs_router
    from models.db import (
        AppSettingRecord,
        ArticleAnalysisRecord,
        ArticleRecord,
        CmsTagRecord,
        PersonalDigestEditionRecord,
        PersonalDigestItemRecord,
        ReaderSubscriptionRecord,
        SourceConfigRecord,
        SourceStateRecord,
        TokenDeliveryUsageRecord,
        UserInterestTagRecord,
    )
    from services import custom_interests, source_visibility
    from services.article_time import SHANGHAI
    from mcp_server import build_mcp_app

    app_module = __import__("api.app", fromlist=["app"])
    sink = DatabaseStorage(db_url=f"sqlite:///{tmp_path / 'wave2_brief.db'}")
    monkeypatch.setattr(app_module, "db_sink", sink)
    set_test_auth_accounts(monkeypatch, app_module)

    today = dt.datetime.now(SHANGHAI).date().isoformat()
    yesterday = (dt.datetime.now(SHANGHAI).date() - dt.timedelta(days=1)).isoformat()
    now_iso = dt.datetime.now(SHANGHAI).isoformat()

    with TestClient(app_module.app) as client:
        login_test_user(client)
        feed_token = client.post("/api/reader/feed-token/rotate").json()["token"]
        dsub_token = client.post("/api/subscriptions", json={
            "name": "Single Sub",
            "filters": {"source_id": "pub_news"},
        }).json()["token"]

    with Session(sink.engine) as session:
        # 清空默认播种订阅，精确构造用户真实订阅集合：公开源 + 普通自定源 + 含签名凭证私有源 + 隐藏源
        for row in session.exec(
            sql_select(ReaderSubscriptionRecord).where(ReaderSubscriptionRecord.owner_username == "user")
        ).all():
            if row.name != "Single Sub":
                session.delete(row)
        session.flush()

        for sid, name, url, owner, cred in (
            ("pub_news", "Public AI News", "https://news.example.test/rss", "", False),
            ("user_rss_clean01", "My Clean Blog", "https://cleanblog.example.test/feed.xml", "user", False),
            (
                "user_rss_secret99",
                "https://secret.example.test/feed?token=super_secret_key_999",
                "https://secret.example.test/feed?token=super_secret_key_999",
                "user",
                True,
            ),
            ("pub_hidden", "Hidden Source", "https://hidden.example.test/rss", "", False),
        ):
            session.add(SourceConfigRecord(
                source_id=sid,
                name=name,
                source_type="rss",
                url=url,
                fetcher_id="generic_rss",
                owner_username=owner,
                is_active=True,
                params_json=json.dumps({"credentialed_private": cred}),
                created_at=now_iso,
                updated_at=now_iso,
            ))
        source_visibility.set_source_hidden(session, "pub_hidden", True)

        for sid in ("user_rss_clean01", "user_rss_secret99", "pub_hidden"):
            session.add(ReaderSubscriptionRecord(
                owner_username="user",
                name=f"Sub {sid}",
                description="",
                filters_json=json.dumps({"source_id": sid}),
                delivery_policy_json="{}",
                token_hash=f"hash_{sid}",
                token_preview=f"dsub_...{sid[-4:]}",
                is_active=True,
                created_at=now_iso,
                updated_at=now_iso,
            ))

        tag_agent = CmsTagRecord(
            code="topic.agent",
            name_zh="智能体",
            name_en="AI Agent",
            normalized_name="ai_agent",
            kind="topic",
            status="active",
            activation_mode="manual",
            created_at=now_iso,
            updated_at=now_iso,
        )
        session.add(tag_agent)
        session.flush()
        session.add(UserInterestTagRecord(
            owner_username="user",
            tag_id=tag_agent.id,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        cond = custom_interests.save_condition(
            session,
            "user",
            custom_interests.ConditionInput(
                name="端侧推理优化",
                description="关注端侧量化与推理引擎",
                condition=custom_interests.ConditionAST(all_of=[{"any_of": ["edge", "端侧"]}]),
            ),
        )
        session.add(AppSettingRecord(key="personal_digest_enabled", value="true"))
        session.commit()
        cond_id = int(cond.id)
        cond_rev = int(cond.revision)

    mcp = build_mcp_app(
        sink,
        subscription_resolver=app_module.resolve_subscription_sources_by_token,
        subscribed_resolver=app_module.resolve_explicit_subscribed_sources_by_token,
        usage_identity=app_module.resolve_mcp_identity,
        usage_recorder=app_module.record_mcp_usage,
    )

    # dsub_ 必须拒绝
    denied = _tool_json(run(mcp.call_tool("get_my_preferences", {"subscription_token": dsub_token})))
    assert "dfeed_" in denied["error"]

    # get_my_preferences：返回公开源 + 普通自定源，绝不包含隐藏源与含凭证源，且不泄露任何 URL
    prefs = _tool_json(run(mcp.call_tool("get_my_preferences", {"subscription_token": feed_token})))
    assert prefs["status"] == "success"
    assert prefs["username"] == "user"
    assert prefs["is_admin_full_archive"] is False
    sub_sids = [s["source_id"] for s in prefs["subscribed_sources"]]
    assert set(sub_sids) == {"pub_news", "user_rss_clean01"}
    assert all("url" not in s and "super_secret_key_999" not in json.dumps(s) for s in prefs["subscribed_sources"])
    assert [t["code"] for t in prefs["interest_tags"]] == ["topic.agent"]
    assert [c["name"] for c in prefs["custom_interests"]] == ["端侧推理优化"]
    assert prefs["personal_brief"]["today_status"] == "not_started"

    # get_personal_brief 今日未生成时 100% 纯只读：返回 not_started，绝不落新 PersonalDigestEditionRecord 行，绝不调标题翻译
    monkeypatch.setattr(
        personal_briefs_router.digest_titles,
        "localize_edition_titles",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("read-only MCP tool must never call localize_edition_titles")),
    )
    not_started = _tool_json(run(mcp.call_tool("get_personal_brief", {"subscription_token": feed_token})))
    assert not_started["status"] == "not_started"
    assert not_started["edition"] is None
    assert "query_interest_matches" in not_started["fallback_hint"]
    with Session(sink.engine) as session:
        assert session.exec(sql_select(PersonalDigestEditionRecord)).all() == []

    # 参数校验前置：紧凑日期 '20261210'、非法 section 与 NUL 报错且不增加调用计数
    assert delivery_metering.flush()
    with Session(sink.engine) as session:
        calls_before = sum(
            r.calls for r in session.exec(
                sql_select(TokenDeliveryUsageRecord).where(TokenDeliveryUsageRecord.channel == "mcp:get_personal_brief")
            ).all()
        )
    assert "error" in _tool_json(run(mcp.call_tool("get_personal_brief", {"report_date": "20261210", "subscription_token": feed_token})))
    assert "error" in _tool_json(run(mcp.call_tool("get_personal_brief", {"section": "不存在的分区", "subscription_token": feed_token})))
    assert "error" in _tool_json(run(mcp.call_tool("get_personal_brief", {"section": "重大\x00事件", "subscription_token": feed_token})))
    assert delivery_metering.flush()
    with Session(sink.engine) as session:
        calls_after = sum(
            r.calls for r in session.exec(
                sql_select(TokenDeliveryUsageRecord).where(TokenDeliveryUsageRecord.channel == "mcp:get_personal_brief")
            ).all()
        )
    assert calls_after == calls_before

    # 种子化昨天 ready 版面（含 1 条公开重大事件、1 条普通自定源论文、1 条含凭证私有源条目 + 关联来源与自定义兴趣回执）
    with Session(sink.engine) as session:
        for aid, sid, title in (
            ("br_pub_1", "pub_news", "Major Model Launch"),
            ("br_clean_2", "user_rss_clean01", "Edge Inference Paper"),
            ("br_secret_3", "user_rss_secret99", "Private Signed Feed Leak"),
        ):
            session.add(ArticleRecord(
                id=aid,
                title=title,
                source_id=sid,
                content_type="rss_article",
                source_url=f"https://example.test/{aid}",
                publish_date=f"{yesterday}T08:00:00+08:00",
                fetched_date=now_iso,
                has_content=True,
                content=f"Body of {title} covering edge inference.",
                extensions_json="{}",
            ))
            session.flush()
            session.add(ArticleAnalysisRecord(
                article_id=aid,
                status="succeeded",
                quality_score=8.5,
                summary=f"{title} 摘要",
                analyzed_at=now_iso,
                created_at=now_iso,
                updated_at=now_iso,
            ))
        session.add(SourceStateRecord(
            source_id="pub_news",
            fetcher_id="generic_rss",
            status="healthy",
            last_completed_at=now_iso,
            updated_at=now_iso,
        ))
        ed = PersonalDigestEditionRecord(
            owner_username="user",
            report_date=yesterday,
            revision=1,
            status="ready",
            check_after=now_iso,
            cutoff_at=now_iso,
            generated_at=now_iso,
            expected_source_ids_json=json.dumps(["pub_news", "user_rss_clean01", "user_rss_secret99"]),
            due_source_ids_json=json.dumps(["pub_news", "user_rss_secret99"]),
            interest_snapshot_json=json.dumps([
                {"custom_interest_id": cond_id, "revision": cond_rev, "name": "端侧推理优化"},
            ]),
            created_at=now_iso,
            updated_at=now_iso,
        )
        session.add(ed)
        session.flush()

        secret_art = session.get(ArticleRecord, "br_secret_3")
        secret_fp, _, _ = custom_interests.evidence_snapshot(session, secret_art, binding_version=2)

        session.add(PersonalDigestItemRecord(
            edition_id=ed.id,
            article_id="br_pub_1",
            position=0,
            section="重大事件",
            selection_lane="breaking",
            quality_score_snapshot=9.2,
            matched_interest_codes_json="[]",
            selection_reason="corroborated",
            ranking_features_json=json.dumps({"breaking": {"basis": "corroborated", "source_count": 3}}),
            snapshot_json=json.dumps({
                "article_id": "br_pub_1",
                "title": "Major Model Launch",
                "source_id": "pub_news",
                "source_name": "Public AI News",
                "source_url": "https://example.test/br_pub_1",
                "summary": "重大发布摘要",
                "related_sources": [
                    {"source_id": "user_rss_clean01", "source_name": "My Clean Blog", "url": "https://example.test/c"},
                    {"source_id": "user_rss_secret99", "source_name": "https://secret.example.test/feed?token=super_secret_key_999", "url": "https://example.test/s"},
                ],
            }, ensure_ascii=False),
            created_at=now_iso,
        ))
        session.add(PersonalDigestItemRecord(
            edition_id=ed.id,
            article_id="br_clean_2",
            position=1,
            section="学术论文",
            selection_lane="read",
            quality_score_snapshot=8.4,
            matched_interest_codes_json=json.dumps(["topic.agent"]),
            selection_reason="content_value",
            ranking_features_json="{}",
            snapshot_json=json.dumps({
                "article_id": "br_clean_2",
                "title": "Edge Inference Paper",
                "source_id": "user_rss_clean01",
                "source_name": "My Clean Blog",
                "source_url": "https://example.test/br_clean_2",
                "summary": "端侧论文摘要",
            }, ensure_ascii=False),
            created_at=now_iso,
        ))
        session.add(PersonalDigestItemRecord(
            edition_id=ed.id,
            article_id="br_secret_3",
            position=2,
            section="行业资讯",
            selection_lane="interest",
            quality_score_snapshot=8.0,
            matched_interest_codes_json="[]",
            selection_reason="interest_match",
            ranking_features_json=json.dumps({
                "custom_interest_refs": [{"kind": "custom", "id": str(cond_id)}],
                "custom_interest_evidence": {
                    str(cond_id): {
                        "method": "semantic",
                        "evidence_binding_version": 2,
                        "fingerprint": secret_fp,
                        "evidence": [{"kind": "text", "quote": "Body of Private Signed Feed Leak covering edge inference."}],
                    }
                },
            }),
            snapshot_json=json.dumps({
                "article_id": "br_secret_3",
                "title": "Private Signed Feed Leak",
                "source_id": "user_rss_secret99",
                "source_name": "Secret",
                "source_url": "https://example.test/br_secret_3",
                "summary": "绝不可外流",
            }, ensure_ascii=False),
            created_at=now_iso,
        ))
        session.commit()

    brief_full = _tool_json(run(mcp.call_tool("get_personal_brief", {
        "report_date": yesterday,
        "subscription_token": feed_token,
    })))
    assert brief_full["status"] == "ready"
    assert brief_full["count"] == 2
    dumped = json.dumps(brief_full, ensure_ascii=False)
    assert "user_rss_secret99" not in dumped
    assert "super_secret_key_999" not in dumped
    assert "Private Signed Feed Leak" not in dumped
    assert [it["article_id"] for it in brief_full["edition"]["items"]] == ["br_pub_1", "br_clean_2"]
    # related_sources 中含凭证源已剥离，普通源保留
    rel_sids = [r["source_id"] for r in brief_full["edition"]["items"][0]["snapshot"]["related_sources"]]
    assert rel_sids == ["user_rss_clean01"]
    # custom_interest_summary 已按剥离后的可见条目重算，不泄露被剥离私有条目的命中计数
    custom_sum = brief_full["edition"]["custom_interest_summary"]
    assert custom_sum[0]["matched_item_count"] == 0 and custom_sum[0]["selected_item_count"] == 0

    # 按中文板块名与按通道名过滤均生效
    only_breaking = _tool_json(run(mcp.call_tool("get_personal_brief", {
        "report_date": yesterday,
        "section": "重大事件",
        "subscription_token": feed_token,
    })))
    assert [it["article_id"] for it in only_breaking["edition"]["items"]] == ["br_pub_1"]

    only_read_lane = _tool_json(run(mcp.call_tool("get_personal_brief", {
        "report_date": yesterday,
        "section": "read",
        "subscription_token": feed_token,
    })))
    assert [it["article_id"] for it in only_read_lane["edition"]["items"]] == ["br_clean_2"]


def test_query_interest_matches_cross_source_custom_and_acl(monkeypatch, tmp_path):
    """验证 query_interest_matches：
    1. 跨未订阅公开源召回 relevance >= 0.8 的兴趣标签命中，排除 relevance < 0.8 弱相关、隐藏源、系统源、他人 user_rss_ 与含凭证源；
    2. 合并当前有效的自定义语义兴趣命中（附 safe_evidence）；
    3. 显式传入 tag_codes（支持别名）时仅检索目标标签，不混入自定义兴趣，并提示 unmatched_tag_codes；
    4. 无任何兴趣配置时返回 status='empty_interests'。"""
    import datetime as dt
    import json
    from config import LLMConfig
    from llm.article_analysis_prompt import CONTENT_VALUE_SCORING_VERSION
    from models.custom_interests import InterestArticleMatchRecord
    from models.db import (
        AppSettingRecord,
        ArticleAnalysisRecord,
        ArticleRecord,
        ArticleTagAssignmentRecord,
        CmsTagAliasRecord,
        CmsTagRecord,
        ReaderSubscriptionRecord,
        SourceConfigRecord,
        UserInterestTagRecord,
        UserRecord,
    )
    from services import custom_interests, interest_governance_llm, source_visibility
    from services.article_time import SHANGHAI
    from mcp_server import build_mcp_app

    monkeypatch.setattr(
        interest_governance_llm,
        "resolve_llm_config",
        lambda _: LLMConfig(base_url="https://example.test/v1", api_key="fixture", model="aux"),
    )

    app_module = __import__("api.app", fromlist=["app"])
    sink = DatabaseStorage(db_url=f"sqlite:///{tmp_path / 'wave2_interests.db'}")
    monkeypatch.setattr(app_module, "db_sink", sink)
    set_test_auth_accounts(monkeypatch, app_module)

    now_sh = dt.datetime.now(SHANGHAI)
    now_iso = now_sh.isoformat()
    recent_pub = (now_sh - dt.timedelta(days=1)).isoformat()
    old_pub = (now_sh - dt.timedelta(days=20)).isoformat()

    with TestClient(app_module.app) as client:
        login_test_user(client)
        feed_token = client.post("/api/reader/feed-token/rotate").json()["token"]
        login_test_admin(client)
        admin_feed_token = client.post("/api/reader/feed-token/rotate").json()["token"]

    mcp = build_mcp_app(
        sink,
        subscription_resolver=app_module.resolve_subscription_sources_by_token,
        subscribed_resolver=app_module.resolve_explicit_subscribed_sources_by_token,
        usage_identity=app_module.resolve_mcp_identity,
        usage_recorder=app_module.record_mcp_usage,
    )

    # admin 尚未设置任何兴趣 -> empty_interests
    empty_res = _tool_json(run(mcp.call_tool("query_interest_matches", {"subscription_token": admin_feed_token})))
    assert empty_res["status"] == "empty_interests"
    assert empty_res["count"] == 0

    with Session(sink.engine) as session:
        user_row = session.get(UserRecord, "user")
        user_row.ai_beta_enabled = True
        session.add(user_row)
        session.add(AppSettingRecord(key="ai_beta_global_enabled", value="true"))

        # 清空 user 的全部订阅：验证即使零订阅，query_interest_matches 仍能跨全站公开可见源命中兴趣！
        for sub in session.exec(
            __import__("sqlmodel").select(ReaderSubscriptionRecord).where(ReaderSubscriptionRecord.owner_username == "user")
        ).all():
            session.delete(sub)

        session.add(SourceConfigRecord(
            source_id="src_hidden_int",
            name="Hidden",
            source_type="rss",
            url="https://hidden.example.test/rss",
            fetcher_id="generic_rss",
            is_active=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        source_visibility.set_source_hidden(session, "src_hidden_int", True)

        session.add(SourceConfigRecord(
            source_id="user_rss_other77",
            name="Other Private",
            source_type="rss",
            url="https://other.example.test/rss",
            fetcher_id="generic_rss",
            owner_username="admin",
            is_active=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.add(SourceConfigRecord(
            source_id="user_rss_cred77",
            name="Cred Private",
            source_type="rss",
            url="https://cred.example.test/rss?api_key=secret777",
            fetcher_id="generic_rss",
            owner_username="user",
            is_active=True,
            params_json=json.dumps({"credentialed_private": True}),
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.add(ReaderSubscriptionRecord(
            owner_username="user",
            name="Sub Cred",
            description="",
            filters_json=json.dumps({"source_id": "user_rss_cred77"}),
            delivery_policy_json="{}",
            token_hash="hash_cred77",
            token_preview="dsub_...77",
            is_active=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))

        tag_embodied = CmsTagRecord(
            code="topic.embodied_ai",
            name_zh="具身智能",
            name_en="Embodied AI",
            normalized_name="embodied_ai",
            kind="topic",
            status="active",
            activation_mode="manual",
            created_at=now_iso,
            updated_at=now_iso,
        )
        tag_rl = CmsTagRecord(
            code="topic.rl",
            name_zh="强化学习",
            name_en="Reinforcement Learning",
            normalized_name="reinforcement_learning",
            kind="topic",
            status="active",
            activation_mode="manual",
            created_at=now_iso,
            updated_at=now_iso,
        )
        session.add(tag_embodied)
        session.add(tag_rl)
        session.flush()
        session.add(CmsTagAliasRecord(
            tag_id=tag_rl.id,
            kind="topic",
            alias="RLHF",
            normalized_alias="rlhf",
            alias_type="abbreviation",
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.add(UserInterestTagRecord(
            owner_username="user",
            tag_id=tag_embodied.id,
            created_at=now_iso,
            updated_at=now_iso,
        ))

        cond = custom_interests.save_condition(
            session,
            "user",
            custom_interests.ConditionInput(
                name="形式化验证",
                condition=custom_interests.ConditionAST(all_of=[{"any_of": ["Lean4", "formal verification"]}]),
            ),
        )

        articles_spec = [
            ("unsub_core", "pub_unsub_robotics", recent_pub, "Humanoid VLA Breakthrough", "Embodied robot policy body.", 8.6, tag_embodied.id, 0.92),
            ("unsub_weak", "pub_unsub_robotics", recent_pub, "Tangential Mention", "Minor robot mention.", 9.0, tag_embodied.id, 0.45),
            ("unsub_old", "pub_unsub_robotics", old_pub, "Old Robotics Paper", "Twenty days ago.", 9.1, tag_embodied.id, 0.95),
            ("hidden_hit", "src_hidden_int", recent_pub, "Hidden Robotics", "Hidden body.", 9.5, tag_embodied.id, 0.95),
            ("other_priv_hit", "user_rss_other77", recent_pub, "Admin Private RSS", "Private body.", 9.5, tag_embodied.id, 0.95),
            ("cred_priv_hit", "user_rss_cred77", recent_pub, "Cred Private RSS", "Signed URL body.", 9.5, tag_embodied.id, 0.95),
            ("sys_brief_hit", "dorami_daily_brief", recent_pub, "System Daily Brief", "System source body.", 9.5, tag_embodied.id, 0.95),
            ("custom_sem_hit", "pub_math_blog", recent_pub, "Automated Theorem Proving", "Lean4 formal verification is the core contribution.", 9.1, None, None),
            ("explicit_rl_hit", "pub_rl_lab", recent_pub, "GRPO Policy Optimization", "Deep RLHF scaling insights.", 8.2, tag_rl.id, 0.88),
        ]
        for aid, sid, pub_dt, title, body, score, tid, rel in articles_spec:
            art = ArticleRecord(
                id=aid,
                title=title,
                source_id=sid,
                content_type="rss_article",
                source_url=f"https://example.test/{aid}",
                publish_date=pub_dt,
                fetched_date=now_iso,
                has_content=True,
                content=body,
                extensions_json="{}",
            )
            session.add(art)
            session.flush()
            session.add(ArticleAnalysisRecord(
                article_id=aid,
                status="succeeded",
                tagging_status="succeeded",
                quality_score=score,
                content_value=score,
                content_value_version=CONTENT_VALUE_SCORING_VERSION,
                content_genre="research_paper",
                summary=f"{title} AI 摘要",
                analyzed_at=now_iso,
                created_at=now_iso,
                updated_at=now_iso,
            ))
            if tid is not None and rel is not None:
                session.add(ArticleTagAssignmentRecord(
                    article_id=aid,
                    tag_id=tid,
                    tag_kind="topic",
                    relevance=rel,
                    is_primary=True,
                    assignment_source="llm",
                    created_at=now_iso,
                    updated_at=now_iso,
                ))
        session.flush()

        sem_article = session.get(ArticleRecord, "custom_sem_hit")
        policy = interest_governance_llm.current_verifier_policy(session)
        fp, _, _ = custom_interests.evidence_snapshot(session, sem_article, binding_version=2)
        session.add(InterestArticleMatchRecord(
            owner_username="user",
            condition_id=cond.id,
            condition_revision=cond.revision,
            article_id="custom_sem_hit",
            fingerprint=fp,
            matcher_version=custom_interests.MATCHER_VERSION,
            outcome="core",
            evidence_json=json.dumps({
                "method": "semantic",
                "scope": "main",
                "verifier_policy": policy,
                "evidence_binding_version": 2,
                "evidence": [{"kind": "text", "quote": "Lean4 formal verification is the core contribution."}],
            }),
            updated_at=now_iso,
        ))
        session.commit()

    # 默认查询：跨未订阅公开源返回 unsub_core（标签 >=0.8）+ custom_sem_hit（自定义语义兴趣），按 score 排序
    res = _tool_json(run(mcp.call_tool("query_interest_matches", {
        "days": 7,
        "sort_by": "score",
        "subscription_token": feed_token,
    })))
    assert res["status"] == "success"
    assert [it["id"] for it in res["items"]] == ["custom_sem_hit", "unsub_core"]
    assert res["items"][0]["matched_interests"][0]["kind"] == "custom"
    assert res["items"][0]["matched_interests"][0]["evidence"]["quotes"][0]["text"] == (
        "Lean4 formal verification is the core contribution."
    )
    assert res["items"][1]["matched_interests"][0]["code"] == "topic.embodied_ai"

    # include_custom=False：仅返回规范兴趣标签命中
    only_tag = _tool_json(run(mcp.call_tool("query_interest_matches", {
        "include_custom": False,
        "subscription_token": feed_token,
    })))
    assert [it["id"] for it in only_tag["items"]] == ["unsub_core"]

    # 显式传入 tag_codes（按别名 'RLHF' + 未知标签）：命中 explicit_rl_hit，不混入自定义兴趣，且报告 unmatched_tag_codes
    explicit_res = _tool_json(run(mcp.call_tool("query_interest_matches", {
        "tag_codes": ["RLHF", "unknown.nonexistent"],
        "subscription_token": feed_token,
    })))
    assert [it["id"] for it in explicit_res["items"]] == ["explicit_rl_hit"]
    assert explicit_res["unmatched_tag_codes"] == ["unknown.nonexistent"]


def test_get_curated_digest_search_podcast_transcripts_and_list_favorites(monkeypatch, tmp_path):
    """验证 get_curated_digest、search_podcast_transcripts 与 list_favorites：
    1. get_curated_digest 支持 daily_brief 与 trending_picks（最新期、YYYY-Www、日期反查所在周），隐藏系统源返回 not_found；
    2. search_podcast_transcripts 仅检索已发布的 publisher_transcript / normalized_transcript（撤回或未发布绝不透出），
       单集最多返回 3 段 <= 800 字精确片段窗口 + AI 速读，支持 16 词组并集、未订阅公开源提示及无归属 dsub_ 隔离全部 user_rss_；
    3. list_favorites 按收藏时间倒序，无条件排除隐藏源（含管理员 dfeed_）、未授权 user_rss_ 与含凭证源，支持 shape / source_id / 短词 search / 分页。"""
    import datetime as dt
    import hashlib
    import json
    from models.db import (
        ArticleAnalysisRecord,
        ArticleRecord,
        PodcastTextArtifactRecord,
        PodcastTextPublicationRecord,
        ReaderFavoriteRecord,
        ReaderSubscriptionRecord,
        SourceConfigRecord,
    )
    from services import source_visibility, trending_picks
    from services.article_time import SHANGHAI
    from mcp_server import build_mcp_app

    app_module = __import__("api.app", fromlist=["app"])
    sink = DatabaseStorage(db_url=f"sqlite:///{tmp_path / 'wave2_pod_fav.db'}")
    monkeypatch.setattr(app_module, "db_sink", sink)
    set_test_auth_accounts(monkeypatch, app_module)

    now_sh = dt.datetime.now(SHANGHAI)
    today = now_sh.date().isoformat()
    yesterday = (now_sh.date() - dt.timedelta(days=1)).isoformat()
    now_iso = now_sh.isoformat()
    week_id, monday_iso, _ = trending_picks.week_bounds_of(today)

    with TestClient(app_module.app) as client:
        login_test_user(client)
        user_feed_token = client.post("/api/reader/feed-token/rotate").json()["token"]
        login_test_admin(client)
        admin_feed_token = client.post("/api/reader/feed-token/rotate").json()["token"]

    with Session(sink.engine) as session:
        # 1) Curated digests: daily_brief + trending_picks
        session.add(ArticleRecord(
            id=f"daily_brief_{today}",
            title=f"哆啦美 AI 资讯日报 · {today}",
            source_id="dorami_daily_brief",
            content_type="daily_brief",
            source_url="",
            publish_date=today,
            fetched_date=now_iso,
            has_content=True,
            content="# 今日公共日报正文\n- 重点一",
            extensions_json=json.dumps({
                "report_date": today,
                "articles_count": 1,
                "categories_count": 1,
                "included_article_ids": ["fav_art_rl"],
                "items": [{
                    "id": "fav_art_rl",
                    "source_id": "pub_fav_blog",
                    "title_cn": "重点一",
                    "source_url": "https://example.test/fav_rl",
                    "source": "Fav Blog",
                    "publish_date": today,
                    "content_type": "rss_article",
                    "classification": "research_paper",
                    "summary": ["RL 实践教程"],
                }],
            }),
        ))
        session.add(ArticleRecord(
            id=f"trending_picks_{week_id}",
            title="端侧推理与多模态代理升温",
            source_id="dorami_trending_picks",
            content_type="trending_picks",
            source_url="",
            publish_date=monday_iso,
            fetched_date=now_iso,
            has_content=True,
            content="# GitHub 本周精选\n#### 1. org/repo",
            extensions_json=json.dumps({"picks_count": 6, "repo_count": 25}),
        ))

        # 2) Podcast sources & transcripts
        for sid, name, owner, cred in (
            ("pod_latent", "Latent Space Podcast", "", False),
            ("pod_unsub_pub", "Unsubscribed Public Podcast", "", False),
            ("user_rss_pod_mine", "My Indie Podcast", "user", False),
            ("user_rss_pod_cred", "Signed Private Podcast", "user", True),
        ):
            session.add(SourceConfigRecord(
                source_id=sid,
                name=name,
                source_type="podcast",
                url=f"https://example.test/{sid}.xml",
                fetcher_id="generic_podcast_rss",
                owner_username=owner,
                is_active=True,
                params_json=json.dumps({"credentialed_private": cred}),
                created_at=now_iso,
                updated_at=now_iso,
            ))

        for row in session.exec(
            __import__("sqlmodel").select(ReaderSubscriptionRecord).where(ReaderSubscriptionRecord.owner_username == "user")
        ).all():
            session.delete(row)
        session.flush()

        for sid in ("pod_latent", "user_rss_pod_mine", "user_rss_pod_cred"):
            session.add(ReaderSubscriptionRecord(
                owner_username="user",
                name=f"Sub {sid}",
                description="",
                filters_json=json.dumps({"source_id": sid}),
                delivery_policy_json="{}",
                token_hash=f"pod_hash_{sid}",
                token_preview=f"dsub_...{sid[-4:]}",
                is_active=True,
                created_at=now_iso,
                updated_at=now_iso,
            ))
        # 构造一枚无 owner_username 的历史全局 dsub_，即使 filters 写了 user_rss_pod_mine 也必须被拦截
        from api.tokens import hash_subscription_token

        ownerless_dsub = "dsub_legacy_ownerless_token"
        session.add(ReaderSubscriptionRecord(
            owner_username="",
            name="Legacy Ownerless",
            description="",
            filters_json=json.dumps({"source_ids": "pod_latent,user_rss_pod_mine"}),
            delivery_policy_json="{}",
            token_hash=hash_subscription_token(ownerless_dsub),
            token_preview="dsub_...less",
            is_active=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))

        long_transcript = "\n\n".join(
            f"Paragraph {idx}: Deep discussion on reinforcement_learning_xyz and scaling laws section_{idx}. "
            + (" Filler spoken context words." * 45)
            for idx in range(8)
        )
        assert len(long_transcript) > 6000

        def _seed_podcast_ep(ep_id: str, sid: str, text_body: str, *, pub_status: str = "published", kind: str = "publisher_transcript"):
            session.add(ArticleRecord(
                id=ep_id,
                title=f"Episode {ep_id}",
                source_id=sid,
                content_type="podcast_episode",
                source_url=f"https://example.test/{ep_id}",
                publish_date=f"{today}T10:00:00Z",
                fetched_date=now_iso,
                has_content=True,
                content="Show notes only.",
                extensions_json="{}",
            ))
            session.flush()
            session.add(ArticleAnalysisRecord(
                article_id=ep_id,
                status="succeeded",
                quality_score=8.7,
                analysis_basis="publisher_transcript",
                summary=f"{ep_id} AI 速读",
                analyzed_at=now_iso,
                created_at=now_iso,
                updated_at=now_iso,
            ))
            from services.podcast_normalized_transcripts import canonical_normalized_transcript

            stored_text = (
                canonical_normalized_transcript({
                    "format_version": "dorami-normalized-transcript-v1",
                    "language": "en",
                    "audio_duration_ms": 10000,
                    "text": text_body,
                    "segments": [{
                        "start_ms": 0,
                        "end_ms": 5000,
                        "channel": 0,
                        "text": text_body,
                        "words": [],
                    }],
                })
                if kind == "normalized_transcript"
                else text_body
            )
            chash = hashlib.sha256(stored_text.encode("utf-8")).hexdigest()
            art_id = f"art_{ep_id}_{kind}"
            session.add(PodcastTextArtifactRecord(
                id=art_id,
                episode_id=ep_id,
                authority_id="remote_auth",
                kind=kind,
                version=1,
                language="en",
                inline_text=stored_text,
                content_hash=chash,
                created_at=now_iso,
            ))
            session.flush()
            session.add(PodcastTextPublicationRecord(
                identity=f"{ep_id}:{kind}",
                episode_id=ep_id,
                kind=kind,
                authority_id="remote_auth",
                artifact_id=art_id,
                status=pub_status,
                published_at=now_iso if pub_status == "published" else None,
                unpublished_at=now_iso if pub_status == "unpublished" else None,
                updated_at=now_iso,
            ))
            session.flush()

        _seed_podcast_ep("ep_pub_1", "pod_latent", long_transcript, pub_status="published")
        _seed_podcast_ep("ep_withdrawn", "pod_latent", "Withdrawn reinforcement_learning_xyz secret.", pub_status="unpublished")
        _seed_podcast_ep("ep_unsub", "pod_unsub_pub", "Unsubscribed reinforcement_learning_xyz talk.", pub_status="published")
        _seed_podcast_ep("ep_mine", "user_rss_pod_mine", "Indie reinforcement_learning_xyz and rare_term_16.", pub_status="published", kind="normalized_transcript")
        _seed_podcast_ep("ep_cred", "user_rss_pod_cred", "Credentialed reinforcement_learning_xyz secret.", pub_status="published")

        # 3) Favorites for user & admin (including a hidden source that even admin MCP must exclude!)
        session.add(SourceConfigRecord(
            source_id="src_fav_hidden",
            name="Hidden Fav Source",
            source_type="rss",
            url="https://example.test/hfav.xml",
            fetcher_id="generic_rss",
            is_active=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        source_visibility.set_source_hidden(session, "src_fav_hidden", True)

        session.add(ArticleRecord(
            id="fav_art_rl",
            title="RL Scaling Laws Guide",
            source_id="pub_fav_blog",
            content_type="rss_article",
            source_url="https://example.test/fav_rl",
            publish_date=today,
            fetched_date=now_iso,
            has_content=True,
            content="Practical RL post-training tutorial.",
            extensions_json="{}",
        ))
        session.add(ArticleRecord(
            id="fav_social_1",
            title="Tweet on MoE",
            source_id="x_karpathy",
            content_type="social_post",
            source_url="https://x.com/test/1",
            publish_date=yesterday,
            fetched_date=now_iso,
            has_content=True,
            content="MoE routing insights.",
            extensions_json="{}",
        ))
        session.add(ArticleRecord(
            id="fav_hidden_1",
            title="Hidden Favorite Article",
            source_id="src_fav_hidden",
            content_type="rss_article",
            source_url="https://example.test/fav_hid",
            publish_date=today,
            fetched_date=now_iso,
            has_content=True,
            content="RL hidden content.",
            extensions_json="{}",
        ))
        session.add(ArticleRecord(
            id="fav_cred_1",
            title="Credentialed Favorite",
            source_id="user_rss_pod_cred",
            content_type="podcast_episode",
            source_url="https://example.test/fav_cred",
            publish_date=today,
            fetched_date=now_iso,
            has_content=True,
            content="RL secret.",
            extensions_json="{}",
        ))
        session.flush()

        for username in ("user", "admin"):
            session.add(ReaderFavoriteRecord(owner_username=username, article_id="fav_social_1", created_at=f"{yesterday}T10:00:00"))
            session.add(ReaderFavoriteRecord(owner_username=username, article_id="fav_art_rl", created_at=f"{today}T10:00:00"))
            session.add(ReaderFavoriteRecord(owner_username=username, article_id="ep_pub_1", created_at=f"{today}T11:00:00"))
            session.add(ReaderFavoriteRecord(owner_username=username, article_id="fav_hidden_1", created_at=f"{today}T12:00:00"))
            session.add(ReaderFavoriteRecord(owner_username=username, article_id="fav_cred_1", created_at=f"{today}T13:00:00"))
        session.commit()

    mcp = build_mcp_app(
        sink,
        subscription_resolver=app_module.resolve_subscription_sources_by_token,
        subscribed_resolver=app_module.resolve_explicit_subscribed_sources_by_token,
        usage_identity=app_module.resolve_mcp_identity,
        usage_recorder=app_module.record_mcp_usage,
    )

    # A. get_curated_digest
    brief_digest = _tool_json(run(mcp.call_tool("get_curated_digest", {
        "flow": "daily_brief",
        "subscription_token": user_feed_token,
    })))
    assert brief_digest["status"] == "success"
    assert brief_digest["edition"]["id"] == f"daily_brief_{today}"
    assert "今日公共日报正文" in brief_digest["edition"]["content"]

    picks_by_week = _tool_json(run(mcp.call_tool("get_curated_digest", {
        "flow": "trending_picks",
        "edition_key": week_id,
        "subscription_token": user_feed_token,
    })))
    assert picks_by_week["status"] == "success"
    assert picks_by_week["edition"]["id"] == f"trending_picks_{week_id}"

    picks_by_date = _tool_json(run(mcp.call_tool("get_curated_digest", {
        "flow": "trending_picks",
        "edition_key": today,
        "subscription_token": user_feed_token,
    })))
    assert picks_by_date["status"] == "success"
    assert picks_by_date["edition"]["id"] == f"trending_picks_{week_id}"

    # 隐藏系统源后返回 not_found
    with Session(sink.engine) as session:
        source_visibility.set_source_hidden(session, "dorami_trending_picks", True)
        session.commit()
    hidden_picks = _tool_json(run(mcp.call_tool("get_curated_digest", {
        "flow": "trending_picks",
        "subscription_token": user_feed_token,
    })))
    assert hidden_picks["status"] == "not_found" and hidden_picks["edition"] is None

    # B. search_podcast_transcripts
    pod_hits = _tool_list(run(mcp.call_tool("search_podcast_transcripts", {
        "query": "reinforcement_learning_xyz",
        "subscription_token": user_feed_token,
    })))
    hit_ids = [h["id"] for h in pod_hits]
    assert set(hit_ids) == {"ep_pub_1", "ep_mine"}
    assert "ep_withdrawn" not in hit_ids and "ep_cred" not in hit_ids
    ep1 = next(h for h in pod_hits if h["id"] == "ep_pub_1")
    assert ep1["ai_summary"] == "ep_pub_1 AI 速读"
    assert 1 <= len(ep1["snippets"]) <= 3
    assert all(len(s["text"]) <= 800 for s in ep1["snippets"])

    # 16 个词组中第 16 个词组（超过 podcast_qa._search_chunks 单批 12 上限）同样必须被召回
    sixteen_pod_queries = [f"nonexistent_pod_kw_{i}" for i in range(15)] + ["rare_term_16"]
    pod_16 = _tool_list(run(mcp.call_tool("search_podcast_transcripts", {
        "queries": sixteen_pod_queries,
        "subscription_token": user_feed_token,
    })))
    assert [h["id"] for h in pod_16] == ["ep_mine"]

    # 未订阅的公开播客源返回 source_not_subscribed 提示
    unsub_hint = _tool_list(run(mcp.call_tool("search_podcast_transcripts", {
        "query": "reinforcement_learning_xyz",
        "source_id": "pod_unsub_pub",
        "subscription_token": user_feed_token,
    })))
    assert unsub_hint[0]["error_code"] == "source_not_subscribed"

    # 无归属旧 dsub_ 必须剥离所有 user_rss_* 私有源（即使 filters 里写了 user_rss_pod_mine）
    ownerless_hits = _tool_list(run(mcp.call_tool("search_podcast_transcripts", {
        "query": "reinforcement_learning_xyz",
        "subscription_token": ownerless_dsub,
    })))
    assert [h["id"] for h in ownerless_hits] == ["ep_pub_1"]

    # C. list_favorites：管理员与普通用户均无条件排除隐藏源与含凭证源，按收藏时间倒序
    for tok in (user_feed_token, admin_feed_token):
        fav_all = _tool_json(run(mcp.call_tool("list_favorites", {"subscription_token": tok})))
        assert fav_all["status"] == "success"
        assert fav_all["total"] == 3
        assert [it["id"] for it in fav_all["items"]] == ["ep_pub_1", "fav_art_rl", "fav_social_1"]

    fav_pod = _tool_json(run(mcp.call_tool("list_favorites", {
        "shape": "podcast",
        "subscription_token": user_feed_token,
    })))
    assert [it["id"] for it in fav_pod["items"]] == ["ep_pub_1"]

    fav_short_search = _tool_json(run(mcp.call_tool("list_favorites", {
        "search": "RL",
        "subscription_token": user_feed_token,
    })))
    assert [it["id"] for it in fav_short_search["items"]] == ["fav_art_rl"]

    fav_page1 = _tool_json(run(mcp.call_tool("list_favorites", {
        "limit": 2,
        "skip": 0,
        "subscription_token": user_feed_token,
    })))
    assert fav_page1["count"] == 2 and fav_page1["next_skip"] == 2


def test_public_skill_download_unauthenticated_and_runtime_role_gating(monkeypatch, tmp_path):
    """公开技能包下载端点 /api/public/skill/daily-brief：
    1. 免 Cookie 直连下载（role=all 与 role=reader 均 200，游客会话同样放行）；
    2. role=collector 拆分部署下按 reader surface 拦截返回 403；
    3. 压缩包内 SKILL.md 注入真实 {BASE_URL}、写作规范以及 MCP 2.0 免索要令牌指引。"""
    import io
    import zipfile
    from dataclasses import replace
    from config import RuntimeConfig

    app_module = __import__("api.app", fromlist=["app"])
    sink = DatabaseStorage(db_url=f"sqlite:///{tmp_path / 'wave2_pub_skill.db'}")
    monkeypatch.setattr(app_module, "db_sink", sink)

    for role, expected_code in (("all", 200), ("reader", 200), ("collector", 403)):
        monkeypatch.setattr(
            app_module, "settings", replace(app_module.settings, runtime=RuntimeConfig(role=role))
        )
        with TestClient(app_module.app) as client:
            resp = client.get("/api/public/skill/daily-brief")
            assert resp.status_code == expected_code, f"role={role} got {resp.status_code}"
            if expected_code == 200:
                with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
                    skill_md = zf.read("dorami-daily-brief/SKILL.md").decode("utf-8")
                assert "NEVER ask the user for a plaintext token upfront" in skill_md
                assert "get_my_preferences" in skill_md
                assert "query_interest_matches" in skill_md
                assert "search_podcast_transcripts" in skill_md
                assert "Shared daily brief generation style" in skill_md
                assert "{BASE_URL}" not in skill_md
                assert "{DAILY_BRIEF_STYLE_GUIDE}" not in skill_md


def test_wave2_codex_r1_acl_paper_quotes_and_deactivated_dsub_regressions(monkeypatch, tmp_path):
    """Codex R1 F1 / F2 / F3 / F7 / F8 / F16 / F17 回归测试：
    - F1: 个人早报出刊后来源被隐藏或读者退订某 user_rss_*，pending 版与 ready 版均彻底剥离该源 ID/名称、
      readiness.{sources,analysis}、breaking.source_count、连续重排 position 并省略历史 selection_stats；
    - F2: #41 受限交付论文（fulltext / partial）正文中的自定义兴趣语义引文在 query_interest_matches 与
      get_personal_brief 双出口均按 delivery_body 剥离，仅允许外发摘要/标题内的句子；
    - F3: 绑定了 owner_username 的 dsub_ 在账号停用后被立即拒绝（先于未订阅提示与成功计量，记入 rejected），
      无归属旧 dsub_ 仍只能读取公开源；
    - F7: 未填写自定名称的正常自定源（cfg.name 为完整 URL 含路径与查询参数）在各工具对外仅投影主机名；
    - F8: 无 owner、无 user_rss_ 前缀但含凭证的平台配置源在未订阅提示分支中不泄露存在性；
    - F16: 连续 12 版空偏好版之后仍能向前定位到更早的可读早报日期；
    - F17: 历史日期的 today_brief Prompt 使用当日定界查询而非滚动近期兴趣或今日热点。"""
    import datetime as dt
    import json
    from mcp.server.fastmcp.exceptions import ToolError
    from models.analysis_contracts import PersonalDigestStatus
    from models.custom_interests import InterestArticleMatchRecord
    from models.db import (
        AppSettingRecord,
        ArticleAnalysisRecord,
        ArticleRecord,
        PersonalDigestEditionRecord,
        PersonalDigestItemRecord,
        PodcastTextArtifactRecord,
        PodcastTextPublicationRecord,
        ReaderSubscriptionRecord,
        SourceConfigRecord,
        SourceStateRecord,
        TokenDeliveryUsageRecord,
        UserRecord,
    )
    from api.tokens import hash_subscription_token
    from llm.article_analysis_prompt import CONTENT_VALUE_SCORING_VERSION
    from services import custom_interests, interest_governance_llm, source_visibility
    from services.article_time import SHANGHAI
    from mcp_server import build_mcp_app

    app_module = __import__("api.app", fromlist=["app"])
    sink = DatabaseStorage(db_url=f"sqlite:///{tmp_path / 'wave2_r1_acl.db'}")
    monkeypatch.setattr(app_module, "db_sink", sink)
    set_test_auth_accounts(monkeypatch, app_module)

    now_sh = dt.datetime.now(SHANGHAI)
    today = now_sh.date().isoformat()
    yesterday = (now_sh.date() - dt.timedelta(days=1)).isoformat()
    older_readable_date = (now_sh.date() - dt.timedelta(days=20)).isoformat()
    now_iso = now_sh.isoformat()
    recent_iso = (now_sh - dt.timedelta(hours=2)).isoformat()

    with TestClient(app_module.app) as client:
        login_test_user(client)
        feed_token = client.post("/api/reader/feed-token/rotate").json()["token"]

    owned_dsub = "dsub_owned_by_user_r1"
    url_named_feed = "https://subblog.example.test/secret-feed-path/atom.xml?utm_source=reader&list=42"

    with Session(sink.engine) as session:
        user_row = session.get(UserRecord, "user")
        user_row.ai_beta_enabled = True
        session.add(user_row)
        session.add(AppSettingRecord(key="ai_beta_enabled", value="true"))
        session.add(AppSettingRecord(key="personal_digest_enabled", value="true"))
        session.add(AppSettingRecord(key="article_analysis_enabled", value="true"))
        session.add(AppSettingRecord(key="llm_base_url", value="https://llm.example.test/v1"))
        session.add(AppSettingRecord(key="llm_api_key", value="sk-test-dummy"))
        session.add(AppSettingRecord(key="llm_model", value="deepseek-chat"))

        for row in session.exec(
            __import__("sqlmodel").select(ReaderSubscriptionRecord).where(ReaderSubscriptionRecord.owner_username == "user")
        ).all():
            session.delete(row)
        session.flush()

        # 来源准备：公开正常源、随后被隐藏的公开源、用户保留且名称为完整 URL 的自定源、用户随后退订的自定源、含凭证平台配置源
        session.add(SourceConfigRecord(
            source_id="pub_keep_r1",
            name="Public Keep R1",
            source_type="rss",
            url="https://keep.example.test/rss.xml",
            fetcher_id="generic_rss",
            is_active=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.add(SourceConfigRecord(
            source_id="pub_later_hidden_r1",
            name="Later Hidden Public Source",
            source_type="rss",
            url="https://hidden.example.test/rss.xml",
            fetcher_id="generic_rss",
            is_active=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.add(SourceConfigRecord(
            source_id="user_rss_urlname_r1",
            name=url_named_feed,
            source_type="rss",
            url=url_named_feed,
            fetcher_id="generic_rss",
            owner_username="user",
            is_active=True,
            params_json=json.dumps({"credentialed_private": False}),
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.add(SourceConfigRecord(
            source_id="user_rss_unsubbed_r1",
            name="Unsubbed User RSS",
            source_type="rss",
            url="https://unsubbed.example.test/rss.xml",
            fetcher_id="generic_rss",
            owner_username="user",
            is_active=True,
            params_json=json.dumps({"credentialed_private": False}),
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.add(SourceConfigRecord(
            source_id="plat_cred_pod_r1",
            name="Platform Credentialed Podcast",
            source_type="podcast",
            url="https://plat.example.test/pod.xml?api_key=plat_secret_999",
            fetcher_id="generic_podcast_rss",
            owner_username="",
            is_active=True,
            params_json=json.dumps({"credentialed_private": True}),
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.add(SourceConfigRecord(
            source_id="pod_open_r1",
            name="Open Podcast R1",
            source_type="podcast",
            url="https://pod.example.test/open.xml",
            fetcher_id="generic_podcast_rss",
            owner_username="",
            is_active=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        for sid in ("pub_keep_r1", "pub_later_hidden_r1", "user_rss_urlname_r1", "user_rss_unsubbed_r1"):
            session.add(SourceStateRecord(
                source_id=sid,
                fetcher_id="generic_rss",
                status="never_run",
                updated_at=now_iso,
            ))

        # 用户当前只订阅 pub_keep_r1 与 user_rss_urlname_r1（模拟 user_rss_unsubbed_r1 已退订），以及有 owner 的播客 dsub_
        session.add(ReaderSubscriptionRecord(
            owner_username="user",
            name="Active Sub",
            description="",
            filters_json=json.dumps({"source_ids": "pub_keep_r1,user_rss_urlname_r1"}),
            delivery_policy_json="{}",
            token_hash="hash_active_r1",
            token_preview="dsub_...act1",
            is_active=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.add(ReaderSubscriptionRecord(
            owner_username="user",
            name="Owned Podcast Dsub",
            description="",
            filters_json=json.dumps({"source_ids": "pod_open_r1"}),
            delivery_policy_json="{}",
            token_hash=hash_subscription_token(owned_dsub),
            token_preview="dsub_...ownd",
            is_active=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))

        # 隐藏 pub_later_hidden_r1（模拟早报冻结之后才被隐藏）
        source_visibility.set_source_hidden(session, "pub_later_hidden_r1", True)

        # #41 受限交付论文：content 为全文 HTML 提取文本，extensions 仅允许外发 abstract
        abstract_sentence = "Abstract summary sentence allowed for external delivery."
        private_fulltext_sentence = "Fulltext section 4 theorem sentence strictly forbidden outside reader."
        paper_art = ArticleRecord(
            id="paper_41_restricted",
            title="Restricted ArXiv HTML Paper",
            source_id="pub_keep_r1",
            content_type="arxiv",
            source_url="https://arxiv.org/abs/2612.99999",
            publish_date=recent_iso,
            fetched_date=now_iso,
            has_content=True,
            content=f"{abstract_sentence}\n\n{private_fulltext_sentence}",
            extensions_json=json.dumps({
                "paper": {
                    "abstract": abstract_sentence,
                    "content_level": "fulltext",
                },
                "summary_zh": "私有全文速读缓存不可外发",
            }),
        )
        url_named_art = ArticleRecord(
            id="art_from_url_source",
            title="Indie Post Without Custom Feed Name",
            source_id="user_rss_urlname_r1",
            content_type="rss_article",
            source_url="https://subblog.example.test/posts/1",
            publish_date=recent_iso,
            fetched_date=now_iso,
            has_content=True,
            content="Content from URL-named custom RSS.",
            extensions_json="{}",
        )
        hidden_art = ArticleRecord(
            id="art_from_hidden_r1",
            title="Hidden Source Breaking Item",
            source_id="pub_later_hidden_r1",
            content_type="rss_article",
            source_url="https://hidden.example.test/1",
            publish_date=recent_iso,
            fetched_date=now_iso,
            has_content=True,
            content="Should not appear or count in readiness.analysis.",
            extensions_json="{}",
        )
        unsub_art = ArticleRecord(
            id="art_from_unsub_r1",
            title="Unsubscribed User RSS Item",
            source_id="user_rss_unsubbed_r1",
            content_type="rss_article",
            source_url="https://unsubbed.example.test/1",
            publish_date=recent_iso,
            fetched_date=now_iso,
            has_content=True,
            content="Unsubscribed private feed item.",
            extensions_json="{}",
        )
        pod_ep = ArticleRecord(
            id="ep_owned_dsub_r1",
            title="Open Podcast Episode",
            source_id="pod_open_r1",
            content_type="podcast_episode",
            source_url="https://pod.example.test/ep1",
            publish_date=recent_iso,
            fetched_date=now_iso,
            has_content=True,
            content="Show notes",
            extensions_json="{}",
        )
        for a in (paper_art, url_named_art, hidden_art, unsub_art, pod_ep):
            session.add(a)
        session.flush()

        session.add(ArticleAnalysisRecord(
            article_id="paper_41_restricted",
            status="succeeded",
            tagging_status="succeeded",
            quality_score=8.8,
            content_value=9.0,
            content_value_version=CONTENT_VALUE_SCORING_VERSION,
            content_genre="research_paper",
            summary="公开入库摘要",
            analyzed_at=now_iso,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        pod_text = "Podcast transcript discussing agentic_verification_token_r1 in depth."
        pod_hash = __import__("hashlib").sha256(pod_text.encode("utf-8")).hexdigest()
        session.add(PodcastTextArtifactRecord(
            id="art_ep_owned_dsub_r1",
            episode_id="ep_owned_dsub_r1",
            authority_id="auth_r1",
            kind="publisher_transcript",
            version=1,
            language="en",
            inline_text=pod_text,
            content_hash=pod_hash,
            created_at=now_iso,
        ))
        session.flush()
        session.add(PodcastTextPublicationRecord(
            identity="ep_owned_dsub_r1:publisher_transcript",
            episode_id="ep_owned_dsub_r1",
            kind="publisher_transcript",
            authority_id="auth_r1",
            artifact_id="art_ep_owned_dsub_r1",
            status="published",
            published_at=now_iso,
            updated_at=now_iso,
        ))

        # 绑定自定义兴趣语义命中到 #41 论文：一条引文在摘要（允许），一条引文仅在全文（必须剥离）
        cond = custom_interests.save_condition(
            session,
            "user",
            custom_interests.ConditionInput(
                name="受限论文测试兴趣",
                condition=custom_interests.ConditionAST(all_of=[{"any_of": ["theorem", "summary"]}]),
            ),
        )
        session.flush()
        cond_id = cond.id
        cond_rev = cond.revision
        policy = interest_governance_llm.current_verifier_policy(session)
        fp_paper, _, _ = custom_interests.evidence_snapshot(session, paper_art, binding_version=2)
        raw_paper_ev = {
            "method": "semantic",
            "scope": "main",
            "verifier_policy": policy,
            "evidence_binding_version": 2,
            "fingerprint": fp_paper,
            "evidence": [
                {"kind": "text", "quote": private_fulltext_sentence},
            ],
        }
        session.add(InterestArticleMatchRecord(
            owner_username="user",
            condition_id=cond.id,
            condition_revision=cond.revision,
            article_id="paper_41_restricted",
            fingerprint=fp_paper,
            matcher_version=custom_interests.MATCHER_VERSION,
            outcome="core",
            evidence_json=json.dumps(raw_paper_ev),
            updated_at=now_iso,
        ))

        # F16: 构造 12 版连续空偏好早报 + 1 版更早（20 天前）的可读非空早报
        older_ed = PersonalDigestEditionRecord(
            owner_username="user",
            report_date=older_readable_date,
            revision=1,
            status=PersonalDigestStatus.READY.value,
            expected_source_ids_json=json.dumps(["pub_keep_r1"]),
            due_source_ids_json=json.dumps(["pub_keep_r1"]),
            interest_snapshot_json="[]",
            check_after=now_iso,
            cutoff_at=now_iso,
            generated_at=now_iso,
            created_at=now_iso,
            updated_at=now_iso,
        )
        session.add(older_ed)
        session.flush()
        session.add(PersonalDigestItemRecord(
            edition_id=older_ed.id,
            article_id="paper_41_restricted",
            position=0,
            section="学术论文",
            selection_lane="quality",
            quality_score_snapshot=8.8,
            snapshot_json=json.dumps({"title": "Restricted ArXiv HTML Paper", "source_id": "pub_keep_r1"}),
            created_at=now_iso,
        ))
        for offset_d in range(3, 15):
            empty_d = (now_sh.date() - dt.timedelta(days=offset_d)).isoformat()
            session.add(PersonalDigestEditionRecord(
                owner_username="user",
                report_date=empty_d,
                revision=1,
                status=PersonalDigestStatus.READY.value,
                expected_source_ids_json="[]",
                due_source_ids_json="[]",
                interest_snapshot_json="[]",
                check_after=now_iso,
                cutoff_at=now_iso,
                generated_at=now_iso,
                created_at=now_iso,
                updated_at=now_iso,
            ))

        # 今日为 PENDING 版（验证 pending_sources / readiness.sources / readiness.analysis 三重权限过滤与 URL 名称脱敏）
        pending_today = PersonalDigestEditionRecord(
            owner_username="user",
            report_date=today,
            revision=1,
            status=PersonalDigestStatus.PENDING.value,
            expected_source_ids_json=json.dumps([
                "pub_keep_r1",
                "pub_later_hidden_r1",
                "user_rss_urlname_r1",
                "user_rss_unsubbed_r1",
            ]),
            due_source_ids_json=json.dumps([
                "pub_keep_r1",
                "pub_later_hidden_r1",
                "user_rss_urlname_r1",
                "user_rss_unsubbed_r1",
            ]),
            interest_snapshot_json="[]",
            check_after=now_iso,
            cutoff_at=now_iso,
            created_at=now_iso,
            updated_at=now_iso,
        )
        session.add(pending_today)

        # 昨日为 READY 版（含隐藏源条目、已退订自定源条目、#41 论文全文引文、关联报道与历史 selection_stats）
        ready_yest = PersonalDigestEditionRecord(
            owner_username="user",
            report_date=yesterday,
            revision=1,
            status=PersonalDigestStatus.READY.value,
            expected_source_ids_json=json.dumps([
                "pub_keep_r1",
                "pub_later_hidden_r1",
                "user_rss_urlname_r1",
                "user_rss_unsubbed_r1",
            ]),
            due_source_ids_json=json.dumps(["pub_keep_r1", "pub_later_hidden_r1"]),
            interest_snapshot_json=json.dumps([
                {"custom_interest_id": cond_id, "revision": cond_rev, "name": "受限论文测试兴趣"}
            ]),
            selection_stats_json=json.dumps({"candidates": 42, "selected": 4}),
            check_after=now_iso,
            cutoff_at=now_iso,
            generated_at=now_iso,
            created_at=now_iso,
            updated_at=now_iso,
        )
        session.add(ready_yest)
        session.flush()
        ready_yest_id = ready_yest.id

        session.add(PersonalDigestItemRecord(
            edition_id=ready_yest.id,
            article_id="art_from_hidden_r1",
            position=0,
            section="重大事件",
            selection_lane="breaking",
            quality_score_snapshot=9.2,
            snapshot_json=json.dumps({"title": "Hidden Breaking", "source_id": "pub_later_hidden_r1"}),
            created_at=now_iso,
        ))
        session.add(PersonalDigestItemRecord(
            edition_id=ready_yest.id,
            article_id="paper_41_restricted",
            position=1,
            section="重大事件",
            selection_lane="breaking",
            quality_score_snapshot=8.8,
            ranking_features_json=json.dumps({
                "breaking": {"basis": "corroborated", "source_count": 3, "subscribed": True},
                "custom_interest_refs": [{"kind": "custom", "id": str(cond.id)}],
                "custom_interest_evidence": {str(cond.id): raw_paper_ev},
            }),
            snapshot_json=json.dumps({
                "title": "Restricted ArXiv HTML Paper",
                "source_id": "pub_keep_r1",
                "source_name": "Public Keep R1",
                "source_count": 3,
                "related_sources": [
                    {"source_id": "pub_later_hidden_r1", "source_name": "Later Hidden", "url": "https://hidden.example.test/1"},
                    {"source_id": "user_rss_unsubbed_r1", "source_name": "Unsubbed", "url": "https://unsubbed.example.test/1"},
                    {"source_id": "user_rss_urlname_r1", "source_name": url_named_feed, "url": "https://subblog.example.test/posts/1"},
                ],
            }),
            created_at=now_iso,
        ))
        session.add(PersonalDigestItemRecord(
            edition_id=ready_yest.id,
            article_id="art_from_unsub_r1",
            position=2,
            section="行业动态",
            selection_lane="interest",
            quality_score_snapshot=8.1,
            snapshot_json=json.dumps({"title": "Unsubbed Item", "source_id": "user_rss_unsubbed_r1"}),
            created_at=now_iso,
        ))
        session.add(PersonalDigestItemRecord(
            edition_id=ready_yest.id,
            article_id="art_from_url_source",
            position=3,
            section="工程实践",
            selection_lane="quality",
            quality_score_snapshot=8.0,
            selection_reason=f"来自 {url_named_feed} 的精选更新",
            snapshot_json=json.dumps({
                "title": "Indie Post",
                "source_id": "user_rss_urlname_r1",
                "source_name": url_named_feed,
            }),
            created_at=now_iso,
        ))
        session.commit()

    mcp = build_mcp_app(
        sink,
        subscription_resolver=app_module.resolve_subscription_sources_by_token,
        subscribed_resolver=app_module.resolve_explicit_subscribed_sources_by_token,
        usage_identity=app_module.resolve_mcp_identity,
        usage_recorder=app_module.record_mcp_usage,
    )

    # 1) F7 + F16: get_my_preferences 中自定源名称不泄露路径与查询参数；跨 12 版空早报仍能找到更早可读版（昨日与 20 天前）
    prefs = _tool_json(run(mcp.call_tool("get_my_preferences", {"subscription_token": feed_token})))
    sub_by_id = {s["source_id"]: s for s in prefs["subscribed_sources"]}
    assert set(sub_by_id) == {"pub_keep_r1", "user_rss_urlname_r1", "pod_open_r1"}
    assert sub_by_id["user_rss_urlname_r1"]["name"] == "subblog.example.test"
    assert "secret-feed-path" not in json.dumps(prefs, ensure_ascii=False)
    assert "utm_source" not in json.dumps(prefs, ensure_ascii=False)

    # 若把昨日版也改成空版，必须跨过 12 版空早报定位到 older_readable_date（F16）
    with Session(sink.engine) as session:
        from services import personal_digest_refresh as _dr
        from mcp_server import _latest_ready_brief_date

        # 直接验证：昨日存在可读版时返回 yesterday；临时将昨日版标 superseded 后跨 12 空版定位到 older_readable_date
        assert _latest_ready_brief_date(session, "user") == yesterday
        y_row = session.get(PersonalDigestEditionRecord, ready_yest_id)
        y_row.status = PersonalDigestStatus.SUPERSEDED.value
        session.add(y_row)
        session.flush()
        assert _latest_ready_brief_date(session, "user") == older_readable_date
        y_row.status = PersonalDigestStatus.READY.value
        session.add(y_row)
        session.commit()

    # 2) F1 + F7: 今日 PENDING 早报 — 隐藏源与已退订 user_rss_ 不出现在 expected/due/pending_sources，也不计入 readiness.analysis
    pending_res = _tool_json(run(mcp.call_tool("get_personal_brief", {
        "report_date": today,
        "subscription_token": feed_token,
    })))
    assert pending_res["status"] == "pending"
    p_ed = pending_res["edition"]
    assert p_ed["expected_source_ids"] == ["pub_keep_r1", "user_rss_urlname_r1"]
    assert p_ed["due_source_ids"] == ["pub_keep_r1", "user_rss_urlname_r1"]
    pending_sids = [p["source_id"] for p in p_ed["readiness"]["sources"]["pending_sources"]]
    assert pending_sids == ["pub_keep_r1", "user_rss_urlname_r1"]
    assert p_ed["readiness"]["sources"]["total"] == 2
    # readiness.analysis 只统计允许的 2 个源下的 2 篇文章（paper_41_restricted 已完成分析 = 1/2），不计入隐藏源与退订源文章！
    assert p_ed["readiness"]["analysis"] == {"total": 2, "completed": 1, "pending": 1}
    assert "secret-feed-path" not in json.dumps(pending_res, ensure_ascii=False)

    # 3) F1 + F2 + F7: 昨日 READY 早报 — 剥离隐藏源/退订源条目、重排 position 为 [0, 1]、省略 selection_stats 与 breaking.source_count，且剥离 #41 论文全文引文
    ready_res = _tool_json(run(mcp.call_tool("get_personal_brief", {
        "report_date": yesterday,
        "subscription_token": feed_token,
    })))
    assert ready_res["status"] == "ready"
    r_ed = ready_res["edition"]
    assert [it["article_id"] for it in r_ed["items"]] == ["paper_41_restricted", "art_from_url_source"]
    assert [it["position"] for it in r_ed["items"]] == [0, 1]
    assert r_ed["selection_stats"] is None
    paper_item = r_ed["items"][0]
    assert "source_count" not in (paper_item.get("breaking") or {})
    assert [rel["source_id"] for rel in paper_item["snapshot"]["related_sources"]] == ["user_rss_urlname_r1"]
    assert paper_item["snapshot"]["related_sources"][0]["source_name"] == "subblog.example.test"
    assert paper_item["snapshot"]["source_count"] == 2
    # F2: #41 全文句子绝不出现在个人早报冻结引文里
    assert paper_item["interest_evidence"][str(cond_id)]["quotes"] == []
    assert paper_item["interest_evidence"][str(cond_id)]["redaction"] == "evidence_unavailable"
    assert private_fulltext_sentence not in json.dumps(ready_res, ensure_ascii=False)
    assert "secret-feed-path" not in json.dumps(ready_res, ensure_ascii=False)

    # 4) F2: query_interest_matches 同样剥离 #41 论文全文引文
    int_res = _tool_json(run(mcp.call_tool("query_interest_matches", {
        "days": 7,
        "subscription_token": feed_token,
    })))
    assert [it["id"] for it in int_res["items"]] == ["paper_41_restricted"]
    ev_out = int_res["items"][0]["matched_interests"][0]["evidence"]
    assert ev_out["quotes"] == []
    assert ev_out["redaction"] == "evidence_unavailable"
    assert private_fulltext_sentence not in json.dumps(int_res, ensure_ascii=False)

    # 5) F8: 含凭证的平台配置源（无 owner、无 user_rss_ 前缀）不会触发 source_not_subscribed 泄露存在性
    plat_cred_probe = _tool_list(run(mcp.call_tool("search_podcast_transcripts", {
        "query": "agentic_verification_token_r1",
        "source_id": "plat_cred_pod_r1",
        "subscription_token": owned_dsub,
    })))
    assert plat_cred_probe == []

    # 6) F3: 启用态下有 owner 的 dsub_ 可检索播客；停用该账号后同一 dsub_ 立即被拒且记入 rejected（先于未订阅提示）
    ok_before = _tool_list(run(mcp.call_tool("search_podcast_transcripts", {
        "query": "agentic_verification_token_r1",
        "subscription_token": owned_dsub,
    })))
    assert [h["id"] for h in ok_before] == ["ep_owned_dsub_r1"]
    from api import delivery_metering

    assert delivery_metering.flush()
    with Session(sink.engine) as session:
        u = session.get(UserRecord, "user")
        u.is_active = False
        session.add(u)
        session.commit()

    denied_after = _tool_list(run(mcp.call_tool("search_podcast_transcripts", {
        "query": "agentic_verification_token_r1",
        "source_id": "pod_open_r1",
        "subscription_token": owned_dsub,
    })))
    assert "error" in denied_after[0] and denied_after[0].get("error_code") != "source_not_subscribed"
    assert delivery_metering.flush()
    with Session(sink.engine) as session:
        usage_row = session.exec(
            __import__("sqlmodel").select(TokenDeliveryUsageRecord).where(
                TokenDeliveryUsageRecord.username == "user",
                TokenDeliveryUsageRecord.channel == "mcp:search_podcast_transcripts",
            )
        ).one()
        # 活跃态调用了 2 次（plat_cred_probe + ok_before），停用后第 3 次调用仅增加 rejected、不增加 calls
        assert (usage_row.calls, usage_row.rejected) == (2, 1)

    # 7) F17: 历史日期的 today_brief Prompt 不混入滚动兴趣或今日 24h 热点
    hist_prompt = run(mcp.get_prompt("today_brief", {"report_date": "2026-01-15"}))
    hist_text = hist_prompt.messages[0].content.text
    assert "2026-01-15" in hist_text
    assert "publish_date_start='2026-01-15'" in hist_text
    assert "get_hot_events" not in hist_text
    assert "query_interest_matches(days=2" not in hist_text

    # F11: 布尔冒充数值、超界 skip 均拒绝且零成功调用入账
    with Session(sink.engine) as session:
        u = session.get(UserRecord, "user")
        u.is_active = True
        session.add(u)
        session.commit()
    for tool_name, bad_args in (
        ("query_interest_matches", {"days": True, "subscription_token": feed_token}),
        ("query_interest_matches", {"min_score": True, "subscription_token": feed_token}),
        ("search_podcast_transcripts", {"query": "test", "top_k": True, "subscription_token": feed_token}),
        ("list_favorites", {"limit": True, "subscription_token": feed_token}),
    ):
        with pytest.raises(ToolError):
            run(mcp.call_tool(tool_name, bad_args))

    overflow_fav = _tool_json(run(mcp.call_tool("list_favorites", {
        "skip": 1 << 63,
        "subscription_token": feed_token,
    })))
    assert "error" in overflow_fav
    assert delivery_metering.flush()
    with Session(sink.engine) as session:
        fav_usage = session.exec(
            __import__("sqlmodel").select(TokenDeliveryUsageRecord).where(
                TokenDeliveryUsageRecord.channel == "mcp:list_favorites"
            )
        ).all()
        assert fav_usage == []


def test_wave2_codex_r1_curated_digest_podcast_readonly_and_sql_limits(monkeypatch, tmp_path):
    """Codex R1 F4 / F5 / F6 / F9 / F10 / F12 / F13 / F14 / F15 回归测试：
    - F4: 公共日报在某成员来源出刊后被隐藏时，重渲染 Markdown 正文、items、extra_sources、included_article_ids、
      content_recommendations 与收录计数；缺少结构化归属的旧版面安全省略正文；
    - F5: 播客搜索在冷索引、热索引、过期索引三种状态下全程零写锁、零写操作（PRAGMA query_only=ON 且外部持写锁亦立即返回）；
    - F6: 公开技能包 derive_public_base_url 采信 public_base_url / 可信反代端口并拦截畸形或白名单外 Host（400）；
    - F9 + F12 + F15: 播客日期窗超过 500 集不漏召回；拒绝紧凑/反向日期串且兼容小写 t/z；排版连字符（U+2011）精确命中且多片段 0 字符重叠；
    - F10 + F14: 低 SQLite 绑定变量上限（32）下百源查询不报错；兴趣近期排序按规范化 UTC 时刻降序并排除未来异常日期；
    - F13: trending_picks 按 ISO 周次反查旧节点按日 ID 记录，9999-12-31 不溢出。"""
    import datetime as dt
    import hashlib
    import io
    import json
    import sqlite3
    import zipfile
    from dataclasses import replace
    from sqlalchemy import event
    from config import RuntimeConfig
    from models.db import (
        ArticleAnalysisRecord,
        ArticleRecord,
        ArticleTagAssignmentRecord,
        CmsTagRecord,
        PodcastQaIndexRecord,
        PodcastTextArtifactRecord,
        PodcastTextPublicationRecord,
        ReaderFavoriteRecord,
        SourceConfigRecord,
        UserInterestTagRecord,
    )
    from services import podcast_qa, source_visibility, trending_picks
    from services.article_time import SHANGHAI
    from mcp_server import build_mcp_app

    app_module = __import__("api.app", fromlist=["app"])
    db_file = tmp_path / "wave2_r1_pod_digest.db"
    sink = DatabaseStorage(db_url=f"sqlite:///{db_file}")
    monkeypatch.setattr(app_module, "db_sink", sink)
    set_test_auth_accounts(monkeypatch, app_module)

    now_sh = dt.datetime.now(SHANGHAI)
    today = now_sh.date().isoformat()
    yesterday = (now_sh.date() - dt.timedelta(days=1)).isoformat()
    two_days_ago = (now_sh.date() - dt.timedelta(days=2)).isoformat()
    legacy_day = (now_sh.date() - dt.timedelta(days=14)).isoformat()
    legacy_week_id, _, _ = trending_picks.week_bounds_of(legacy_day)
    now_iso = now_sh.isoformat()

    with TestClient(app_module.app) as client:
        login_test_user(client)
        feed_token = client.post("/api/reader/feed-token/rotate").json()["token"]
        login_test_admin(client)
        admin_token = client.post("/api/reader/feed-token/rotate").json()["token"]

    with Session(sink.engine) as session:
        # F4: 公共日报包含可见源条目（并入了隐藏源 extra_sources）、隐藏源独立条目、隐藏源附录条目、隐藏源深读推荐，外加一期无 items 归属的旧日报
        for sid, name in (("pub_vis_b", "Visible News"), ("pub_hid_b", "Hidden News")):
            session.add(SourceConfigRecord(
                source_id=sid,
                name=name,
                source_type="rss",
                url=f"https://{sid}.example.test/rss.xml",
                fetcher_id="generic_rss",
                is_active=True,
                created_at=now_iso,
                updated_at=now_iso,
            ))
        for aid, sid, title, url in (
            ("b_vis_main", "pub_vis_b", "Visible Headline", "https://vis.example.test/main"),
            ("b_hid_merged", "pub_hid_b", "Hidden Merged Story", "https://hid.example.test/merged"),
            ("b_hid_item", "pub_hid_b", "Hidden Standalone Story", "https://hid.example.test/standalone"),
            ("b_vis_app", "pub_vis_b", "Visible Appendix", "https://vis.example.test/appendix"),
            ("b_hid_app", "pub_hid_b", "Hidden Appendix", "https://hid.example.test/appendix"),
            ("b_vis_rec", "pub_vis_b", "Visible Deep Read", "https://vis.example.test/rec"),
            ("b_hid_rec", "pub_hid_b", "Hidden Deep Read", "https://hid.example.test/rec"),
        ):
            session.add(ArticleRecord(
                id=aid,
                title=title,
                source_id=sid,
                content_type="rss_article",
                source_url=url,
                publish_date=today,
                fetched_date=now_iso,
                has_content=True,
                content=f"{title} body",
                extensions_json="{}",
            ))
        session.add(ArticleRecord(
            id=f"daily_brief_{today}",
            title=f"哆啦美 AI 资讯日报 · {today}",
            source_id="dorami_daily_brief",
            content_type="daily_brief",
            source_url="",
            publish_date=today,
            fetched_date=now_iso,
            has_content=True,
            content="# 原始预渲染含 Hidden Standalone Story 与 https://hid.example.test/merged",
            extensions_json=json.dumps({
                "report_date": today,
                "articles_count": 4,
                "categories_count": 2,
                "included_article_ids": ["b_vis_main", "b_hid_item", "b_vis_app", "b_hid_app"],
                "items": [
                    {
                        "id": "b_vis_main",
                        "source_id": "pub_vis_b",
                        "title_cn": "可见头条报道",
                        "source_url": "https://vis.example.test/main",
                        "source": "Visible News",
                        "publish_date": today,
                        "content_type": "rss_article",
                        "classification": "industry_news",
                        "summary": ["可见核心事实"],
                        "comment": "点评保留",
                        "score": 8.9,
                        "merged_ids": ["b_hid_merged"],
                        "extra_sources": ["https://hid.example.test/merged"],
                    },
                    {
                        "id": "b_hid_item",
                        "source_id": "pub_hid_b",
                        "title_cn": "必须被隐藏的正选报道",
                        "source_url": "https://hid.example.test/standalone",
                        "source": "Hidden News",
                        "publish_date": today,
                        "content_type": "rss_article",
                        "classification": "research_paper",
                        "summary": ["隐藏源机密摘要"],
                        "score": 8.5,
                    },
                ],
                "content_recommendations": [
                    {
                        "id": "b_vis_rec",
                        "selection_lane": "read",
                        "title": "Visible Deep Read",
                        "source_id": "pub_vis_b",
                        "source": "Visible News",
                        "source_url": "https://vis.example.test/rec",
                        "publish_date": today,
                        "content_type": "rss_article",
                        "content_kind": "tutorial",
                        "content_value": 8.4,
                        "summary": "可见深读摘要",
                        "reason": "值得一读",
                    },
                    {
                        "id": "b_hid_rec",
                        "selection_lane": "read",
                        "title": "Hidden Deep Read",
                        "source_id": "pub_hid_b",
                        "source": "Hidden News",
                        "source_url": "https://hid.example.test/rec",
                        "publish_date": today,
                        "content_type": "rss_article",
                        "content_kind": "tutorial",
                        "content_value": 9.1,
                        "summary": "隐藏深读摘要",
                        "reason": "不可外发",
                    },
                ],
            }, ensure_ascii=False),
        ))
        session.add(ArticleRecord(
            id=f"daily_brief_{yesterday}",
            title=f"早期无归属日报 · {yesterday}",
            source_id="dorami_daily_brief",
            content_type="daily_brief",
            source_url="",
            publish_date=yesterday,
            fetched_date=now_iso,
            has_content=True,
            content="# 早期无归属的预渲染正文可能包含隐藏源",
            extensions_json=json.dumps({"articles_count": 5}),
        ))
        source_visibility.set_source_hidden(session, "pub_hid_b", True)

        # F13: 旧节点同步来的按日 ID GitHub 周选
        session.add(ArticleRecord(
            id=f"trending_picks_{legacy_day}",
            title="旧节点按日 ID 周选",
            source_id="dorami_trending_picks",
            content_type="trending_picks",
            source_url="",
            publish_date=legacy_day,
            fetched_date=now_iso,
            has_content=True,
            content="# 旧节点周选正文",
            extensions_json=json.dumps({"picks_count": 5, "repo_count": 20}),
        ))

        # F14: 混合时区时间戳与未来异常日期的兴趣命中排序
        tag_tz = CmsTagRecord(
            code="topic.tz_order",
            name_zh="时序测试",
            name_en="TZ Order",
            normalized_name="tz_order",
            kind="topic",
            status="active",
            activation_mode="manual",
            created_at=now_iso,
            updated_at=now_iso,
        )
        session.add(tag_tz)
        session.flush()
        session.add(UserInterestTagRecord(
            owner_username="user",
            tag_id=tag_tz.id,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        # older_sh 字符串以 '23:' 开头（在同日字典序上大于 '16:'），但真实 UTC 时刻为 15:00Z，比 newer_utc (16:00Z) 早 1 小时！
        base_day = (now_sh - dt.timedelta(days=1)).date().isoformat()
        older_sh = f"{base_day}T23:00:00+08:00"
        newer_utc = f"{base_day}T16:00:00Z"
        future_anom = (now_sh + dt.timedelta(days=5)).isoformat()
        for aid, pub_val in (
            ("tz_older_offset", older_sh),
            ("tz_newer_utc", newer_utc),
            ("tz_future_anomaly", future_anom),
        ):
            session.add(ArticleRecord(
                id=aid,
                title=f"Article {aid}",
                source_id="pub_vis_b",
                content_type="rss_article",
                source_url=f"https://example.test/{aid}",
                publish_date=pub_val,
                fetched_date=now_iso,
                has_content=True,
                content="Timezone test body",
                extensions_json="{}",
            ))
            session.flush()
            session.add(ArticleTagAssignmentRecord(
                article_id=aid,
                tag_id=tag_tz.id,
                tag_kind="topic",
                relevance=0.95,
                is_primary=True,
                assignment_source="llm",
                created_at=now_iso,
                updated_at=now_iso,
            ))

        # F5 + F9 + F12 + F15: 播客源 + 520 集日期窗内单集 + 窗外高频命中集 + 排版连字符 U+2011 与多处不重叠命中
        session.add(SourceConfigRecord(
            source_id="pod_scale_r1",
            name="Scale Podcast R1",
            source_type="podcast",
            url="https://podscale.example.test/rss.xml",
            fetcher_id="generic_podcast_rss",
            is_active=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        # 80 集窗外（two_days_ago）带高频词，旨在填满无日期下推时的 LIMIT 窗口
        for idx in range(80):
            ep_id = f"pod_out_{idx:03d}"
            txt = "window_520_probe " * 120
            ch = hashlib.sha256(txt.encode("utf-8")).hexdigest()
            session.add(ArticleRecord(
                id=ep_id,
                title=f"Out {idx}",
                source_id="pod_scale_r1",
                content_type="podcast_episode",
                source_url=f"https://podscale.example.test/{ep_id}",
                publish_date=f"{two_days_ago}T12:00:00Z",
                fetched_date=now_iso,
                has_content=True,
                content="notes",
                extensions_json="{}",
            ))
            session.add(PodcastTextArtifactRecord(
                id=f"art_{ep_id}",
                episode_id=ep_id,
                authority_id="auth_s",
                kind="publisher_transcript",
                version=1,
                language="en",
                inline_text=txt,
                content_hash=ch,
                created_at=now_iso,
            ))
            session.add(PodcastTextPublicationRecord(
                identity=f"{ep_id}:publisher_transcript",
                episode_id=ep_id,
                kind="publisher_transcript",
                authority_id="auth_s",
                artifact_id=f"art_{ep_id}",
                status="published",
                published_at=now_iso,
                updated_at=now_iso,
            ))

        # 520 集日期窗内（yesterday）：前 519 集不含目标词，第 520 集含目标词 + 第 920 字之后的 U+2011 排版词 `cross‑modal` 及两处邻近命中
        for idx in range(519):
            ep_id = f"pod_in_{idx:03d}"
            txt = f"Filler transcript episode {idx} without target phrase."
            ch = hashlib.sha256(txt.encode("utf-8")).hexdigest()
            session.add(ArticleRecord(
                id=ep_id,
                title=f"In {idx}",
                source_id="pod_scale_r1",
                content_type="podcast_episode",
                source_url=f"https://podscale.example.test/{ep_id}",
                publish_date=f"{yesterday}T08:00:00Z",
                fetched_date=now_iso,
                has_content=True,
                content="notes",
                extensions_json="{}",
            ))
            session.add(PodcastTextArtifactRecord(
                id=f"art_{ep_id}",
                episode_id=ep_id,
                authority_id="auth_s",
                kind="publisher_transcript",
                version=1,
                language="en",
                inline_text=txt,
                content_hash=ch,
                created_at=now_iso,
            ))
            session.add(PodcastTextPublicationRecord(
                identity=f"{ep_id}:publisher_transcript",
                episode_id=ep_id,
                kind="publisher_transcript",
                authority_id="auth_s",
                artifact_id=f"art_{ep_id}",
                status="published",
                published_at=now_iso,
                updated_at=now_iso,
            ))

        # 第 520 集：前 930 字为无关键词填充，第 930 字起出现 U+2011 `cross\u2011modal` 与 `window_520_probe`，后续再出现两处命中
        prefix_930 = ("Introductory spoken monologue without keywords. " * 22)[:930]
        mid_pad = (" Detailed architecture reasoning context." * 22)[:850]
        target_txt = (
            f"{prefix_930}First hit on cross\u2011modal alignment and window_520_probe here."
            f"{mid_pad}Second hit on cross\u2011modal scaling."
            f"{mid_pad}Third hit on cross\u2011modal evaluation."
        )
        target_ch = hashlib.sha256(target_txt.encode("utf-8")).hexdigest()
        session.add(ArticleRecord(
            id="pod_in_target_520",
            title="Target Episode 520",
            source_id="pod_scale_r1",
            content_type="podcast_episode",
            source_url="https://podscale.example.test/target520",
            publish_date=f"{yesterday}t15:00:00z",
            fetched_date=now_iso,
            has_content=True,
            content="notes",
            extensions_json="{}",
        ))
        session.add(PodcastTextArtifactRecord(
            id="art_pod_in_target_520",
            episode_id="pod_in_target_520",
            authority_id="auth_s",
            kind="publisher_transcript",
            version=1,
            language="en",
            inline_text=target_txt,
            content_hash=target_ch,
            created_at=now_iso,
        ))
        session.add(PodcastTextPublicationRecord(
            identity="pod_in_target_520:publisher_transcript",
            episode_id="pod_in_target_520",
            kind="publisher_transcript",
            authority_id="auth_s",
            artifact_id="art_pod_in_target_520",
            status="published",
            published_at=now_iso,
            updated_at=now_iso,
        ))

        # F10: 额外播种 120 个配置源与收藏，以测试 SQLITE_LIMIT_VARIABLE_NUMBER = 32
        for s_idx in range(120):
            sid = f"bulk_cfg_src_{s_idx:03d}"
            session.add(SourceConfigRecord(
                source_id=sid,
                name=f"Bulk Source {s_idx}",
                source_type="rss",
                url=f"https://bulk{s_idx}.example.test/rss.xml",
                fetcher_id="generic_rss",
                is_active=True,
                created_at=now_iso,
                updated_at=now_iso,
            ))
            if s_idx < 40:
                aid = f"bulk_art_{s_idx:03d}"
                session.add(ArticleRecord(
                    id=aid,
                    title=f"Bulk Art {s_idx}",
                    source_id=sid,
                    content_type="rss_article",
                    source_url=f"https://bulk{s_idx}.example.test/1",
                    publish_date=today,
                    fetched_date=now_iso,
                    has_content=True,
                    content="bulk content",
                    extensions_json="{}",
                ))
                session.flush()
                session.add(ReaderFavoriteRecord(
                    owner_username="user",
                    article_id=aid,
                    created_at=f"{today}T09:{s_idx:02d}:00",
                ))
        session.commit()

    mcp = build_mcp_app(
        sink,
        subscription_resolver=app_module.resolve_subscription_sources_by_token,
        subscribed_resolver=app_module.resolve_explicit_subscribed_sources_by_token,
        usage_identity=app_module.resolve_mcp_identity,
        usage_recorder=app_module.record_mcp_usage,
    )

    # 1) F4: 公共日报隐藏成员来源复核重渲染 + 无归属旧版面安全省略
    curated_today = _tool_json(run(mcp.call_tool("get_curated_digest", {
        "flow": "daily_brief",
        "edition_key": today,
        "subscription_token": feed_token,
    })))
    assert curated_today["status"] == "success"
    ed_today = curated_today["edition"]
    assert ed_today["summary"] == "收录 2 条"
    assert ed_today["extensions"]["articles_count"] == 2
    assert ed_today["extensions"]["included_article_ids"] == ["b_vis_main", "b_vis_app"]
    assert [it["id"] for it in ed_today["extensions"]["items"]] == ["b_vis_main"]
    assert ed_today["extensions"]["items"][0]["merged_ids"] == []
    assert ed_today["extensions"]["items"][0]["extra_sources"] == []
    assert [r["id"] for r in ed_today["extensions"]["content_recommendations"]] == ["b_vis_rec"]
    serialized_today_str = json.dumps(curated_today, ensure_ascii=False)
    for forbidden in ("pub_hid_b", "必须被隐藏的正选报道", "hid.example.test", "Hidden Deep Read", "Hidden Appendix"):
        assert forbidden not in serialized_today_str

    curated_legacy = _tool_json(run(mcp.call_tool("get_curated_digest", {
        "flow": "daily_brief",
        "edition_key": yesterday,
        "subscription_token": feed_token,
    })))
    assert curated_legacy["status"] == "success"
    assert curated_legacy["edition"]["content"] == ""
    assert curated_legacy["edition"]["extensions"]["omitted_unattributed_legacy"] is True

    # 2) F13: trending_picks 按 ISO 周次找到旧节点按日 ID 记录，9999-12-31 不溢出
    tp_legacy = _tool_json(run(mcp.call_tool("get_curated_digest", {
        "flow": "trending_picks",
        "edition_key": legacy_week_id,
        "subscription_token": feed_token,
    })))
    assert tp_legacy["status"] == "success"
    assert tp_legacy["edition"]["id"] == f"trending_picks_{legacy_day}"

    tp_max_date = _tool_json(run(mcp.call_tool("get_curated_digest", {
        "flow": "trending_picks",
        "edition_key": "9999-12-31",
        "subscription_token": feed_token,
    })))
    assert tp_max_date["status"] == "not_found"

    # 3) F14: query_interest_matches 按规范化 UTC 时刻排序（tz_newer_utc 排在 tz_older_offset 之前，且排除未来异常日期）
    tz_res = _tool_json(run(mcp.call_tool("query_interest_matches", {
        "tag_codes": ["topic.tz_order"],
        "sort_by": "recent",
        "limit": 10,
        "subscription_token": feed_token,
    })))
    assert [it["id"] for it in tz_res["items"]] == ["tz_newer_utc", "tz_older_offset"]
    tz_top1 = _tool_json(run(mcp.call_tool("query_interest_matches", {
        "tag_codes": ["topic.tz_order"],
        "sort_by": "recent",
        "limit": 1,
        "subscription_token": feed_token,
    })))
    assert [it["id"] for it in tz_top1["items"]] == ["tz_newer_utc"]

    # 4) F12: 播客日期参数拒绝紧凑串与反向区间
    for bad_dates in (
        {"publish_date_gte": "20261210"},
        {"publish_date_lte": "not-a-date"},
        {"publish_date_gte": today, "publish_date_lte": yesterday},
    ):
        bad_pod = _tool_list(run(mcp.call_tool("search_podcast_transcripts", {
            "query": "cross-modal",
            "subscription_token": admin_token,
            **bad_dates,
        })))
        assert "error" in bad_pod[0]

    # 5) F5 + F9 + F12 + F15: 在 PRAGMA query_only=ON + 外部 BEGIN IMMEDIATE 写锁下，测试冷索引、热索引、过期索引三种状态
    def _assert_podcast_hit_with_write_lock_and_query_only(expected_phrase: str):
        query_only_sink = DatabaseStorage(db_url=f"sqlite:///{db_file}")

        @event.listens_for(query_only_sink.engine, "connect")
        def _set_query_only(dbapi_conn, _rec):
            dbapi_conn.execute("PRAGMA query_only = ON")

        ro_mcp = build_mcp_app(
            query_only_sink,
            subscription_resolver=app_module.resolve_subscription_sources_by_token,
        )
        blocker = sqlite3.connect(db_file, timeout=0.2, isolation_level=None)
        blocker.execute("BEGIN IMMEDIATE")
        try:
            hits = _tool_list(run(ro_mcp.call_tool("search_podcast_transcripts", {
                "query": expected_phrase,
                "publish_date_gte": f"{yesterday}t00:00:00z",
                "publish_date_lte": f"{yesterday}t23:59:59z",
                "subscription_token": admin_token,
            })))
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()
        return hits

    # (a) 冷索引态：库中尚无任何 PodcastQaIndexRecord，纯内存只读命中 >500 集窗口内的第 520 集，且 U+2011 命中词必在片段内、多片段 0 字符重叠
    with Session(sink.engine) as session:
        assert session.exec(__import__("sqlmodel").select(PodcastQaIndexRecord)).all() == []
    cold_hits = _assert_podcast_hit_with_write_lock_and_query_only("cross-modal")
    assert [h["id"] for h in cold_hits] == ["pod_in_target_520"]
    with Session(sink.engine) as session:
        assert session.exec(__import__("sqlmodel").select(PodcastQaIndexRecord)).all() == []
    cold_snips = cold_hits[0]["snippets"]
    assert len(cold_snips) == 3
    for s in cold_snips:
        assert "cross\u2011modal" in s["text"]
        assert len(s["text"]) <= 800
    for i in range(len(cold_snips)):
        for j in range(i + 1, len(cold_snips)):
            assert min(cold_snips[i]["range_end"], cold_snips[j]["range_end"]) <= max(
                cold_snips[i]["range_start"], cold_snips[j]["range_start"]
            )

    # (b) 热索引态：后台建好索引后，>500 集日期窗口下推到 SQL LIMIT 前，不被 80 集窗外高频集挤占，且同样零写锁
    podcast_qa._ensure_indexes(sink.engine, source_ids=["pod_scale_r1"])
    hot_hits = _assert_podcast_hit_with_write_lock_and_query_only("window_520_probe")
    assert [h["id"] for h in hot_hits] == ["pod_in_target_520"]

    # (c) 过期索引态：发布不可变新版本制品 v2 且写入过期的 PodcastQaIndexRecord（projection_version=0），仍零写锁纯只读命中新词
    with Session(sink.engine) as session:
        new_txt = target_txt + "\nFreshly republished stale_index_marker_v2 sentence."
        new_hash = hashlib.sha256(new_txt.encode("utf-8")).hexdigest()
        session.add(PodcastTextArtifactRecord(
            id="art_pod_in_target_520_v2",
            episode_id="pod_in_target_520",
            authority_id="auth_s",
            kind="publisher_transcript",
            version=2,
            language="en",
            inline_text=new_txt,
            content_hash=new_hash,
            created_at=now_iso,
        ))
        session.flush()
        pub_row = session.get(PodcastTextPublicationRecord, "pod_in_target_520:publisher_transcript")
        pub_row.artifact_id = "art_pod_in_target_520_v2"
        pub_row.updated_at = now_iso
        session.add(pub_row)
        session.add(PodcastQaIndexRecord(
            artifact_id="art_pod_in_target_520_v2",
            episode_id="pod_in_target_520",
            content_hash="0" * 64,
            projection_version=0,
            valid=True,
        ))
        session.commit()
    stale_hits = _assert_podcast_hit_with_write_lock_and_query_only("stale_index_marker_v2")
    assert [h["id"] for h in stale_hits] == ["pod_in_target_520"]
    assert any("stale_index_marker_v2" in s["text"] for s in stale_hits[0]["snippets"])

    # 6) F10: 将 SQLite 连接的 SQLITE_LIMIT_VARIABLE_NUMBER 压低至 32，验证三大入口不触发 too many SQL variables
    low_var_sink = DatabaseStorage(db_url=f"sqlite:///{db_file}")

    @event.listens_for(low_var_sink.engine, "connect")
    def _set_low_var_limit(dbapi_conn, _rec):
        if hasattr(dbapi_conn, "setlimit") and hasattr(sqlite3, "SQLITE_LIMIT_VARIABLE_NUMBER"):
            dbapi_conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32)

    low_mcp = build_mcp_app(
        low_var_sink,
        subscription_resolver=app_module.resolve_subscription_sources_by_token,
    )
    fav_low = _tool_json(run(low_mcp.call_tool("list_favorites", {
        "shape": "article",
        "limit": 10,
        "subscription_token": feed_token,
    })))
    assert fav_low["status"] == "success" and fav_low["total"] == 40
    int_low = _tool_json(run(low_mcp.call_tool("query_interest_matches", {
        "days": 7,
        "subscription_token": feed_token,
    })))
    assert int_low["status"] == "success" and int_low["count"] == 2
    pod_low = _tool_list(run(low_mcp.call_tool("search_podcast_transcripts", {
        "query": "cross-modal",
        "subscription_token": admin_token,
    })))
    assert [h["id"] for h in pod_low] == ["pod_in_target_520"]

    # 7) F6: 公开技能包 derive_public_base_url 安全校验（权威配置覆盖、可信反代非默认端口、拦截非法或非白名单 Host）
    monkeypatch.setattr(app_module, "settings", replace(app_module.settings, runtime=RuntimeConfig(role="all")))
    monkeypatch.setenv("DORAMI_PUBLIC_BASE_URL", "https://canonical.dorami.example:8443")
    with TestClient(app_module.app) as client:
        r_cfg = client.get("/api/public/skill/daily-brief", headers={"Host": "untrusted-alias.invalid"})
        assert r_cfg.status_code == 200
        with zipfile.ZipFile(io.BytesIO(r_cfg.content)) as zf:
            md_cfg = zf.read("dorami-daily-brief/SKILL.md").decode("utf-8")
        assert "https://canonical.dorami.example:8443" in md_cfg
        assert "untrusted-alias.invalid" not in md_cfg

    monkeypatch.delenv("DORAMI_PUBLIC_BASE_URL", raising=False)
    monkeypatch.setenv("DORAMI_ALLOWED_HOSTS", "reader.dorami.example")
    with TestClient(app_module.app) as client:
        assert client.get("/api/public/skill/daily-brief", headers={"Host": "evil.attacker.example"}).status_code == 400
        assert client.get("/api/public/skill/daily-brief", headers={"Host": "reader.dorami.example/inject"}).status_code == 400
        r_allow = client.get("/api/public/skill/daily-brief", headers={"Host": "reader.dorami.example:9443"})
        # 端口未在白名单显式列出时，同域名不同端口应通过或按主机名匹配
        assert r_allow.status_code == 200
        with zipfile.ZipFile(io.BytesIO(r_allow.content)) as zf:
            md_allow = zf.read("dorami-daily-brief/SKILL.md").decode("utf-8")
        assert "http://reader.dorami.example:9443" in md_allow
    monkeypatch.delenv("DORAMI_ALLOWED_HOSTS", raising=False)


def test_wave2_codex_r2_focused_regressions(monkeypatch, tmp_path):
    """Codex R2 定向复检 9 项（F3 / F4 / F6 / F1 / F7 / F9 / F10 / F12 / F13）全量回归：
    - F3: 无归属旧 dsub_ 在共享解析器及 browse_articles / get_article / search_articles / list_sources / HTTP 端点均严格剥离私有源与含凭证源；
    - F4: 公共日报扩展按白名单构造（不泄露旧 translation_zh / summary_zh），items=[] 且带非空正文的历史无归属日报安全省略正文，且 recent_editions 的 article_id / meta 同步更新；
    - F6: 拦截 IPv6 zone ID（% / 命令注入字符），SKILL.md 单引号字面量赋值，且经真实 Uvicorn ProxyHeadersMiddleware + X-Forwarded-For 改写 client 后仍保留 X-Forwarded-Port: 8443；
    - F1 + F7: 重大事件剔除来源后顶层与 snapshot.selection_reason 均移除「N 家来源同时报道，」及内嵌 URL，section 过滤后 position 从 0 连续重排；
    - F9: 冷索引超过 64 篇（70 篇同日原稿，目标排第 70）分批扫描完整召回；
    - F10: SQLite 变量上限 32 + 120 来源下，min_score + sort_by="score" + kind 在 query_interest_matches / browse_articles / search_articles 全链路不超限；
    - F12: 0001-01-01 下界不溢出，9999-12-31T23:59:59-05:00 超界时间戳优雅报错且零成功入账；
    - F13: 同周同时存在 trending_picks_YYYY-Www 与较晚日期的旧日刊 trending_picks_YYYY-MM-DD 时，按 YYYY-Www 请求优先命中周刊记录。"""
    import datetime as dt
    import hashlib
    import io
    import json
    import sqlite3
    import zipfile
    from dataclasses import replace
    from fastapi import FastAPI
    from sqlalchemy import event
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
    from api.skill_router import router as skill_only_router
    from api.tokens import hash_subscription_token
    from config import RuntimeConfig
    from llm.article_analysis_prompt import CONTENT_VALUE_SCORING_VERSION
    from models.analysis_contracts import PersonalDigestStatus
    from models.db import (
        AppSettingRecord,
        ArticleAnalysisRecord,
        ArticleRecord,
        ArticleTagAssignmentRecord,
        CmsTagRecord,
        PersonalDigestEditionRecord,
        PersonalDigestItemRecord,
        PodcastTextArtifactRecord,
        PodcastTextPublicationRecord,
        ReaderSubscriptionRecord,
        SourceConfigRecord,
        TokenDeliveryUsageRecord,
        UserInterestTagRecord,
        UserRecord,
    )
    from services import source_visibility
    from services.article_time import SHANGHAI
    from mcp_server import build_mcp_app

    app_module = __import__("api.app", fromlist=["app"])
    sink = DatabaseStorage(db_url=f"sqlite:///{tmp_path / 'wave2_r2.db'}")
    monkeypatch.setattr(app_module, "db_sink", sink)
    monkeypatch.setattr(app_module, "settings", replace(app_module.settings, runtime=RuntimeConfig(role="all")))
    set_test_auth_accounts(monkeypatch, app_module)

    now_sh = dt.datetime.now(SHANGHAI)
    today = now_sh.date().isoformat()
    yesterday = (now_sh.date() - dt.timedelta(days=1)).isoformat()
    now_iso = now_sh.isoformat()
    recent_iso = (now_sh - dt.timedelta(hours=1)).isoformat()

    with TestClient(app_module.app) as client:
        login_test_user(client)
        user_feed_token = client.post("/api/reader/feed-token/rotate").json()["token"]
        login_test_admin(client)
        admin_feed_token = client.post("/api/reader/feed-token/rotate").json()["token"]

    ownerless_tok = "dsub_r2_ownerless_mixed"
    url_feed = "https://privpath.example.test/feeds(v2)/「周报」/secret-token-free)/rss.xml?channel=vip77&topic=design"

    with Session(sink.engine) as session:
        u = session.get(UserRecord, "user")
        u.ai_beta_enabled = True
        session.add(u)
        session.add(AppSettingRecord(key="ai_beta_enabled", value="true"))
        session.add(AppSettingRecord(key="personal_digest_enabled", value="true"))
        session.add(AppSettingRecord(key="article_analysis_enabled", value="true"))

        for row in session.exec(
            __import__("sqlmodel").select(ReaderSubscriptionRecord).where(ReaderSubscriptionRecord.owner_username == "user")
        ).all():
            session.delete(row)
        session.flush()

        # 120 个来源以压测 SQLITE_LIMIT_VARIABLE_NUMBER = 32
        sub_sids = ["pub_open_r2", "user_rss_priv_r2"]
        session.add(SourceConfigRecord(
            source_id="pub_open_r2",
            name="Public Open R2",
            source_type="rss",
            url="https://open.example.test/rss.xml",
            fetcher_id="generic_rss",
            is_active=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.add(SourceConfigRecord(
            source_id="pub_hidden_r2",
            name="Hidden R2",
            source_type="rss",
            url="https://hid.example.test/rss.xml",
            fetcher_id="generic_rss",
            is_active=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        source_visibility.set_source_hidden(session, "pub_hidden_r2", True)

        session.add(SourceConfigRecord(
            source_id="user_rss_priv_r2",
            name=url_feed,
            source_type="rss",
            url=url_feed,
            fetcher_id="generic_rss",
            owner_username="user",
            is_active=True,
            params_json=json.dumps({"credentialed_private": False}),
            created_at=now_iso,
            updated_at=now_iso,
        ))
        for idx in range(120):
            extra_sid = f"pub_extra_r2_{idx}"
            sub_sids.append(extra_sid)
            session.add(SourceConfigRecord(
                source_id=extra_sid,
                name=f"Extra {idx}",
                source_type="rss",
                url=f"https://extra{idx}.example.test/rss.xml",
                fetcher_id="generic_rss",
                is_active=True,
                created_at=now_iso,
                updated_at=now_iso,
            ))

        session.add(ReaderSubscriptionRecord(
            owner_username="user",
            name="User Sub R2",
            description="",
            filters_json=json.dumps({"source_ids": ",".join(sub_sids)}),
            delivery_policy_json="{}",
            token_hash="hash_user_sub_r2",
            token_preview="dsub_...usr2",
            is_active=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        ownerless_rec = ReaderSubscriptionRecord(
            owner_username="",
            name="Legacy Ownerless R2",
            description="",
            filters_json=json.dumps({"source_ids": "pub_open_r2,user_rss_priv_r2"}),
            delivery_policy_json="{}",
            token_hash=hash_subscription_token(ownerless_tok),
            token_preview="dsub_...own0",
            is_active=True,
            created_at=now_iso,
            updated_at=now_iso,
        )
        session.add(ownerless_rec)
        session.flush()
        ownerless_sub_id = ownerless_rec.id

        # 公开文章 + 用户私有自定源文章 + 隐藏源文章
        session.add(ArticleRecord(
            id="art_pub_r2",
            title="Public AI Paper R2",
            source_id="pub_open_r2",
            content_type="arxiv",
            source_url="https://arxiv.org/abs/2612.11111",
            publish_date=recent_iso,
            fetched_date=now_iso,
            has_content=True,
            content="Public open AI research content.",
            extensions_json="{}",
        ))
        session.add(ArticleRecord(
            id="art_priv_r2",
            title="Private User RSS Article R2",
            source_id="user_rss_priv_r2",
            content_type="rss_article",
            source_url="https://privpath.example.test/p/1",
            publish_date=recent_iso,
            fetched_date=now_iso,
            has_content=True,
            content="Private custom feed body secret_ownerless_leak_probe.",
            extensions_json="{}",
        ))
        session.add(ArticleRecord(
            id="art_hid_r2",
            title="Hidden Brief Member R2",
            source_id="pub_hidden_r2",
            content_type="rss_article",
            source_url="https://hid.example.test/p/1",
            publish_date=recent_iso,
            fetched_date=now_iso,
            has_content=True,
            content="Hidden member secret text.",
            extensions_json="{}",
        ))
        session.flush()

        tag_rec = CmsTagRecord(
            code="topic.r2_agent",
            name_zh="R2代理",
            name_en="R2 Agent",
            normalized_name="r2_agent",
            kind="topic",
            status="active",
            user_selectable=True,
            created_at=now_iso,
            updated_at=now_iso,
        )
        session.add(tag_rec)
        session.flush()
        session.add(UserInterestTagRecord(
            owner_username="user",
            tag_id=tag_rec.id,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.add(ArticleTagAssignmentRecord(
            article_id="art_pub_r2",
            tag_id=tag_rec.id,
            tag_kind="topic",
            is_primary=True,
            relevance=0.95,
            assignment_source="llm",
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.add(ArticleAnalysisRecord(
            article_id="art_pub_r2",
            status="succeeded",
            tagging_status="succeeded",
            quality_score=7.5,
            content_value=9.1,
            content_value_version=CONTENT_VALUE_SCORING_VERSION,
            content_kind="paper",
            content_genre="research_paper",
            summary="R2 公开论文摘要",
            analyzed_at=now_iso,
            created_at=now_iso,
            updated_at=now_iso,
        ))

        # F4: 公共日报 1（带旧 translation_zh / summary_zh 含隐藏成员译文，且在 recent_editions 中验证 meta 更新）
        session.add(ArticleRecord(
            id=f"daily_brief_{today}",
            title=f"日报 {today}",
            source_id="dorami_daily_brief",
            content_type="daily_brief",
            source_url="",
            publish_date=today,
            fetched_date=now_iso,
            has_content=True,
            content="# 旧日报正文\n包含 HIDDEN_MEMBER_RAW_PROSE",
            extensions_json=json.dumps({
                "report_date": today,
                "articles_count": 2,
                "categories_count": 2,
                "included_article_ids": ["art_pub_r2", "art_hid_r2"],
                "translation_zh": "旧缓存译文含 HIDDEN_MEMBER_TRANSLATION_LEAK",
                "summary_zh": "旧缓存速读含 HIDDEN_MEMBER_SUMMARY_LEAK",
                "items": [
                    {
                        "id": "art_pub_r2",
                        "source_id": "pub_open_r2",
                        "title_cn": "公开保留条目",
                        "source_url": "https://arxiv.org/abs/2612.11111",
                        "source": "Public Open R2",
                        "publish_date": today,
                        "content_type": "arxiv",
                        "classification": "research_paper",
                        "summary": ["公开摘要要点"],
                    },
                    {
                        "id": "art_hid_r2",
                        "source_id": "pub_hidden_r2",
                        "title_cn": "隐藏来源条目",
                        "source_url": "https://hid.example.test/p/1",
                        "source": "Hidden R2",
                        "publish_date": today,
                        "content_type": "rss_article",
                        "classification": "industry_news",
                        "summary": ["HIDDEN_MEMBER_SUMMARY_ITEM"],
                    },
                ],
            }, ensure_ascii=False),
        ))
        # F4: 公共日报 2（items=[] 且无 included_article_ids，但携带非空历史正文 -> 必须按无归属历史版安全省略）
        session.add(ArticleRecord(
            id=f"daily_brief_{yesterday}",
            title=f"日报 {yesterday}",
            source_id="dorami_daily_brief",
            content_type="daily_brief",
            source_url="",
            publish_date=yesterday,
            fetched_date=now_iso,
            has_content=True,
            content="# 无成员归属但写着 items=[] 的正文 UNATTRIBUTED_EMPTY_ITEMS_LEAK",
            extensions_json=json.dumps({
                "report_date": yesterday,
                "articles_count": 0,
                "categories_count": 0,
                "items": [],
            }, ensure_ascii=False),
        ))

        # F13: 同周并存周刊 ID（周一 2026-11-30）与较晚按日 ID（周四 2026-12-03）
        session.add(ArticleRecord(
            id="trending_picks_2026-W49",
            title="周刊正式版 W49",
            source_id="dorami_trending_picks",
            content_type="trending_picks",
            source_url="",
            publish_date="2026-11-30",
            fetched_date=now_iso,
            has_content=True,
            content="# 周刊正式版 2026-W49",
            extensions_json=json.dumps({"picks_count": 6, "repo_count": 25}),
        ))
        session.add(ArticleRecord(
            id="trending_picks_2026-12-03",
            title="同周旧按日记录",
            source_id="dorami_trending_picks",
            content_type="trending_picks",
            source_url="",
            publish_date="2026-12-03",
            fetched_date=now_iso,
            has_content=True,
            content="# 旧按日版 2026-12-03",
            extensions_json=json.dumps({"picks_count": 5, "repo_count": 20}),
        ))

        # F1 + F7: 个人早报快照内同时包含顶层与嵌套 snapshot.selection_reason（含「3 家来源同时报道」与原始 URL）
        ed_r2 = PersonalDigestEditionRecord(
            owner_username="user",
            report_date=yesterday,
            revision=1,
            status=PersonalDigestStatus.READY.value,
            expected_source_ids_json=json.dumps(["pub_open_r2", "pub_hidden_r2", "user_rss_priv_r2"]),
            due_source_ids_json=json.dumps(["pub_open_r2"]),
            interest_snapshot_json="[]",
            check_after=now_iso,
            cutoff_at=now_iso,
            generated_at=now_iso,
            created_at=now_iso,
            updated_at=now_iso,
        )
        session.add(ed_r2)
        session.flush()
        brk_reason = "今日重大事件 · 3 家来源同时报道，代表来源「Public Open R2」。"
        session.add(PersonalDigestItemRecord(
            edition_id=ed_r2.id,
            article_id="art_pub_r2",
            position=0,
            section="重大事件",
            selection_lane="breaking",
            quality_score_snapshot=9.0,
            selection_reason=brk_reason,
            ranking_features_json=json.dumps({"breaking": {"basis": "corroborated", "source_count": 3, "subscribed": True}}),
            snapshot_json=json.dumps({
                "title": "Public Paper R2",
                "source_id": "pub_open_r2",
                "source_name": "Public Open R2",
                "selection_reason": brk_reason,
                "source_count": 3,
                "related_sources": [
                    {"source_id": "pub_hidden_r2", "source_name": "Hidden R2", "url": "https://hid.example.test/p/1"},
                ],
            }, ensure_ascii=False),
            created_at=now_iso,
        ))
        url_reason = f"来自订阅源「{url_feed}」的更新"
        session.add(PersonalDigestItemRecord(
            edition_id=ed_r2.id,
            article_id="art_priv_r2",
            position=1,
            section="工程实践",
            selection_lane="quality",
            quality_score_snapshot=8.0,
            selection_reason=url_reason,
            snapshot_json=json.dumps({
                "title": "Private User RSS Article R2",
                "source_id": "user_rss_priv_r2",
                "source_name": url_feed,
                "selection_reason": url_reason,
            }, ensure_ascii=False),
            created_at=now_iso,
        ))

        # F9: 先播种 2 篇已建热索引的播客原稿，再播种 70 篇冷索引播客原稿（不调 _ensure_indexes），验证多词组冷热轮询不发生下标错位
        from services import podcast_qa

        session.add(SourceConfigRecord(
            source_id="pod_cold_70",
            name="Cold 70 Podcast",
            source_type="podcast",
            url="https://pod70.example.test/feed.xml",
            fetcher_id="generic_podcast_rss",
            is_active=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        for h_idx in range(2):
            hep_id = f"hot_ep_{h_idx:03d}"
            hf_dt = (now_sh - dt.timedelta(minutes=2 - h_idx)).isoformat()
            htext = f"Indexed podcast transcript with hot_indexed_token_r3 part {h_idx}."
            hhash = hashlib.sha256(htext.encode("utf-8")).hexdigest()
            session.add(ArticleRecord(
                id=hep_id,
                title=f"Hot Ep {h_idx}",
                source_id="pod_cold_70",
                content_type="podcast_episode",
                source_url=f"https://pod70.example.test/{hep_id}",
                publish_date=f"{today}T09:00:00Z",
                fetched_date=hf_dt,
                has_content=True,
                content="Hot show notes",
                extensions_json="{}",
            ))
            session.flush()
            hart_id = f"art_{hep_id}"
            session.add(PodcastTextArtifactRecord(
                id=hart_id,
                episode_id=hep_id,
                authority_id="auth_r2",
                kind="publisher_transcript",
                version=1,
                language="en",
                inline_text=htext,
                content_hash=hhash,
                created_at=hf_dt,
            ))
            session.flush()
            session.add(PodcastTextPublicationRecord(
                identity=f"{hep_id}:publisher_transcript",
                episode_id=hep_id,
                kind="publisher_transcript",
                authority_id="auth_r2",
                artifact_id=hart_id,
                status="published",
                published_at=hf_dt,
                updated_at=hf_dt,
            ))
        session.commit()
        podcast_qa._ensure_indexes(sink.engine, source_ids=["pod_cold_70"])

        for idx in range(70):
            ep_id = f"cold_ep_{idx:03d}"
            f_dt = (now_sh - dt.timedelta(minutes=75 - idx)).isoformat()
            text_val = (
                "Target needle_70th_cold_episode_r2 spoken in oldest episode."
                if idx == 0
                else f"Unrelated cold episode filler {idx}."
            )
            chash = hashlib.sha256(text_val.encode("utf-8")).hexdigest()
            session.add(ArticleRecord(
                id=ep_id,
                title=f"Cold Ep {idx}",
                source_id="pod_cold_70",
                content_type="podcast_episode",
                source_url=f"https://pod70.example.test/{ep_id}",
                publish_date=f"{today}T08:00:00Z",
                fetched_date=f_dt,
                has_content=True,
                content="Show notes",
                extensions_json="{}",
            ))
            session.flush()
            art_id = f"art_{ep_id}"
            session.add(PodcastTextArtifactRecord(
                id=art_id,
                episode_id=ep_id,
                authority_id="auth_r2",
                kind="publisher_transcript",
                version=1,
                language="en",
                inline_text=text_val,
                content_hash=chash,
                created_at=f_dt,
            ))
            session.flush()
            session.add(PodcastTextPublicationRecord(
                identity=f"{ep_id}:publisher_transcript",
                episode_id=ep_id,
                kind="publisher_transcript",
                authority_id="auth_r2",
                artifact_id=art_id,
                status="published",
                published_at=f_dt,
                updated_at=f_dt,
            ))
        session.commit()

    mcp = build_mcp_app(
        sink,
        subscription_resolver=app_module.resolve_subscription_sources_by_token,
        subscribed_resolver=app_module.resolve_explicit_subscribed_sources_by_token,
        usage_identity=app_module.resolve_mcp_identity,
        usage_recorder=app_module.record_mcp_usage,
    )

    # 1) F3: 无归属旧 dsub_ 在全部 MCP 内容/目录入口与 HTTP 单订阅入口均不可读 user_rss_priv_r2
    browsed_ownerless = _tool_list(run(mcp.call_tool("browse_articles", {"subscription_token": ownerless_tok})))
    assert [a["id"] for a in browsed_ownerless] == ["art_pub_r2"]
    denied_priv = _tool_json(run(mcp.call_tool("get_article", {
        "article_id": "art_priv_r2",
        "subscription_token": ownerless_tok,
    })))
    assert "error" in denied_priv
    searched_ownerless = _tool_list(run(mcp.call_tool("search_articles", {
        "query": "secret_ownerless_leak_probe",
        "subscription_token": ownerless_tok,
    })))
    assert searched_ownerless == []
    sources_ownerless = _tool_list(run(mcp.call_tool("list_sources", {"subscription_token": ownerless_tok})))
    assert all(s["source_id"] != "user_rss_priv_r2" for s in sources_ownerless)
    with TestClient(app_module.app) as client:
        http_sub = client.get(
            f"/api/public/subscriptions/{ownerless_sub_id}/articles",
            headers={"Authorization": f"Bearer {ownerless_tok}"},
        )
        assert http_sub.status_code == 200
        assert [it["id"] for it in http_sub.json()["items"]] == ["art_pub_r2"]
        http_vec = client.post(
            f"/api/public/subscriptions/{ownerless_sub_id}/vector/search",
            headers={"Authorization": f"Bearer {ownerless_tok}"},
            json={"query": "secret_ownerless_leak_probe", "top_k": 5},
        )
        assert http_vec.status_code == 200
        assert http_vec.json()["results"] == []
        assert "user_rss_priv_r2" not in http_vec.json()["scoped_source_ids"]

    # 2) F4 + F13: 公共日报不泄露旧缓存译文/速读、更新 recent_editions(article_id/meta)、拦截 items=[] 无归属历史正文；周刊优先精确匹配
    cur_today = _tool_json(run(mcp.call_tool("get_curated_digest", {
        "flow": "daily_brief",
        "edition_key": today,
        "subscription_token": user_feed_token,
    })))
    raw_today_json = json.dumps(cur_today, ensure_ascii=False)
    assert "HIDDEN_MEMBER_" not in raw_today_json
    assert "translation_zh" not in cur_today["edition"]["extensions"]
    assert "summary_zh" not in cur_today["edition"]["extensions"]
    assert cur_today["edition"]["extensions"]["articles_count"] == 1
    rec_today_entry = next(r for r in cur_today["recent_editions"] if r["article_id"] == f"daily_brief_{today}")
    assert rec_today_entry["summary"] == "收录 1 条"
    assert "收录 1 条" in rec_today_entry["meta"] and "收录 2 条" not in rec_today_entry["meta"]

    cur_yest = _tool_json(run(mcp.call_tool("get_curated_digest", {
        "flow": "daily_brief",
        "edition_key": yesterday,
        "subscription_token": user_feed_token,
    })))
    assert cur_yest["edition"]["content"] == ""
    assert cur_yest["edition"]["extensions"]["omitted_unattributed_legacy"] is True
    assert "UNATTRIBUTED_EMPTY_ITEMS_LEAK" not in json.dumps(cur_yest, ensure_ascii=False)

    w49_res = _tool_json(run(mcp.call_tool("get_curated_digest", {
        "flow": "trending_picks",
        "edition_key": "2026-W49",
        "subscription_token": user_feed_token,
    })))
    assert w49_res["edition"]["id"] == "trending_picks_2026-W49"

    # 3) F1 + F7: 个人早报重大事件顶层与 snapshot.selection_reason 均移除「3 家来源同时报道」及原始 URL，section 过滤后 position 从 0 起算
    pb_full = _tool_json(run(mcp.call_tool("get_personal_brief", {
        "report_date": yesterday,
        "subscription_token": user_feed_token,
    })))
    pb_dump = json.dumps(pb_full, ensure_ascii=False)
    assert "3 家来源同时报道" not in pb_dump
    assert "secret-token-free" not in pb_dump
    assert "channel=vip77" not in pb_dump
    assert "topic=design" not in pb_dump
    assert ")/rss.xml" not in pb_dump
    assert "feeds(v2)" not in pb_dump
    assert "「周报」" not in pb_dump

    from mcp_server import _sanitize_embedded_urls_in_label

    assert (
        _sanitize_embedded_urls_in_label(
            "来自订阅源「https://feed.example/feeds(v2)/「周报」/rss.xml?topic=design」的更新"
        )
        == "来自订阅源「feed.example」的更新"
    )

    pb_sec = _tool_json(run(mcp.call_tool("get_personal_brief", {
        "report_date": yesterday,
        "section": "工程实践",
        "subscription_token": user_feed_token,
    })))
    assert len(pb_sec["edition"]["items"]) == 1
    assert pb_sec["edition"]["items"][0]["position"] == 0
    assert pb_sec["edition"]["items"][0]["selection_reason"] == "来自订阅源「privpath.example.test」的更新"
    assert pb_sec["edition"]["items"][0]["snapshot"]["selection_reason"] == "来自订阅源「privpath.example.test」的更新"

    # 4) F9: 70 篇同日冷原稿中排第 70 的目标仍被完整召回；双词组（首词 2 篇热稿 + 次词仅第 70 篇冷稿）top_k=2 轮询不错位
    cold_70_hits = _tool_list(run(mcp.call_tool("search_podcast_transcripts", {
        "query": "needle_70th_cold_episode_r2",
        "publish_date_gte": today,
        "publish_date_lte": today,
        "subscription_token": admin_feed_token,
    })))
    assert [h["id"] for h in cold_70_hits] == ["cold_ep_000"]

    hot_cold_round_robin = _tool_list(run(mcp.call_tool("search_podcast_transcripts", {
        "queries": ["hot_indexed_token_r3", "needle_70th_cold_episode_r2"],
        "top_k": 2,
        "publish_date_gte": today,
        "publish_date_lte": today,
        "subscription_token": admin_feed_token,
    })))
    assert len(hot_cold_round_robin) == 2
    assert "cold_ep_000" in [h["id"] for h in hot_cold_round_robin]
    assert any(h["id"].startswith("hot_ep_") for h in hot_cold_round_robin)

    # 5) F10: SQLITE_LIMIT_VARIABLE_NUMBER = 32 下带 min_score + sort_by="score" + kind（含短词 "AI" 与标签过滤）的查询全通过
    low_var_sink = DatabaseStorage(db_url=f"sqlite:///{tmp_path / 'wave2_r2.db'}")

    @event.listens_for(low_var_sink.engine, "connect")
    def _cap_vars_32(dbapi_conn, _rec):
        if hasattr(dbapi_conn, "setlimit") and hasattr(sqlite3, "SQLITE_LIMIT_VARIABLE_NUMBER"):
            dbapi_conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32)

    low_mcp = build_mcp_app(
        low_var_sink,
        subscription_resolver=app_module.resolve_subscription_sources_by_token,
        subscribed_resolver=app_module.resolve_explicit_subscribed_sources_by_token,
    )
    int_scored = _tool_json(run(low_mcp.call_tool("query_interest_matches", {
        "days": 7,
        "min_score": 6.0,
        "sort_by": "score",
        "subscription_token": user_feed_token,
    })))
    assert [it["id"] for it in int_scored["items"]] == ["art_pub_r2"]
    browse_scored = _tool_list(run(low_mcp.call_tool("browse_articles", {
        "kind": "paper,tutorial",
        "min_score": 6.0,
        "sort_by": "score",
        "subscription_token": user_feed_token,
    })))
    assert [it["id"] for it in browse_scored] == ["art_pub_r2"]
    search_scored = _tool_list(run(low_mcp.call_tool("search_articles", {
        "query": "Public",
        "kind": "paper",
        "min_score": 6.0,
        "sort_by": "score",
        "subscription_token": user_feed_token,
    })))
    assert [it["id"] for it in search_scored] == ["art_pub_r2"]
    short_word_scored = _tool_list(run(low_mcp.call_tool("search_articles", {
        "query": "AI",
        "kind": "paper",
        "tag_code": "topic.r2_agent",
        "min_score": 6.0,
        "sort_by": "score",
        "subscription_token": user_feed_token,
    })))
    assert [it["id"] for it in short_word_scored] == ["art_pub_r2"]

    # 6) F12: 0001-01-01 下界不抛 OverflowError，9999-12-31T23:59:59-05:00 超界偏移优雅返回错误且零成功入账
    ok_min_date = _tool_list(run(mcp.call_tool("search_podcast_transcripts", {
        "query": "needle_70th_cold_episode_r2",
        "publish_date_gte": "0001-01-01",
        "subscription_token": admin_feed_token,
    })))
    assert [h["id"] for h in ok_min_date] == ["cold_ep_000"]

    overflow_ts = _tool_list(run(mcp.call_tool("search_podcast_transcripts", {
        "query": "needle_70th_cold_episode_r2",
        "publish_date_lte": "9999-12-31T23:59:59-05:00",
        "subscription_token": user_feed_token,
    })))
    assert "error" in overflow_ts[0]
    from api import delivery_metering

    assert delivery_metering.flush()
    with Session(sink.engine) as session:
        user_pod_usage = session.exec(
            __import__("sqlmodel").select(TokenDeliveryUsageRecord).where(
                TokenDeliveryUsageRecord.username == "user",
                TokenDeliveryUsageRecord.channel == "mcp:search_podcast_transcripts",
            )
        ).all()
        assert user_pod_usage == []

    # 7) F6: IPv6 zone ID 拦截 + Uvicorn ProxyHeadersMiddleware + X-Forwarded-For 下保留 :8443
    raw_skill_app = FastAPI()
    raw_skill_app.include_router(skill_only_router)

    with TestClient(ProxyHeadersMiddleware(raw_skill_app, trusted_hosts="127.0.0.1"), client=("127.0.0.1", 50000)) as tc:
        # 带 zone ID / 命令替换字符的 IPv6 Host 一律 400 拒绝
        assert tc.get("/api/public/skill/daily-brief", headers={"Host": "[fe80::1%eth0]"}).status_code == 400
        assert tc.get("/api/public/skill/daily-brief", headers={"Host": "[fe80::1%$(id)]"}).status_code == 400
        assert tc.get("/api/public/skill/daily-brief", headers={"Host": "[fe80::1%25eth0]"}).status_code == 400

        # 可信反代同时发 X-Forwarded-For + X-Forwarded-Proto + X-Forwarded-Port: 8443 时，ProxyHeadersMiddleware 改写 client 后仍完整保留 :8443
        r_proxy = tc.get(
            "/api/public/skill/daily-brief",
            headers={
                "Host": "reader.example",
                "X-Forwarded-For": "203.0.113.9",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Port": "8443",
            },
        )
        assert r_proxy.status_code == 200
        with zipfile.ZipFile(io.BytesIO(r_proxy.content)) as zf:
            md_proxy = zf.read("dorami-daily-brief/SKILL.md").decode("utf-8")
        assert "DEFAULT_DORAMI_BASE='https://reader.example:8443'" in md_proxy

    # 反向对照：Uvicorn ProxyHeadersMiddleware 不信任 127.0.0.1 时，伪造的 X-Forwarded-Proto / Port 被忽略
    with TestClient(ProxyHeadersMiddleware(raw_skill_app, trusted_hosts="172.16.0.0/12"), client=("127.0.0.1", 50000)) as tc_untrusted:
        monkeypatch.setenv("DORAMI_FORWARDED_ALLOW_IPS", "172.16.0.0/12")
        r_untrusted = tc_untrusted.get(
            "/api/public/skill/daily-brief",
            headers={
                "Host": "direct.example",
                "X-Forwarded-For": "203.0.113.9",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Port": "8443",
            },
        )
        assert r_untrusted.status_code == 200
        with zipfile.ZipFile(io.BytesIO(r_untrusted.content)) as zf:
            md_untrusted = zf.read("dorami-daily-brief/SKILL.md").decode("utf-8")
        assert "DEFAULT_DORAMI_BASE='http://direct.example'" in md_untrusted
        monkeypatch.delenv("DORAMI_FORWARDED_ALLOW_IPS", raising=False)

    # 反向对照 2：Uvicorn 原生 HTTPS 直连（scheme="https" 且无 tls 扩展）遇到不可信对端伪造 X-Forwarded-For / Host / Port 时，绝不误判为可信反代
    with TestClient(
        ProxyHeadersMiddleware(raw_skill_app, trusted_hosts="127.0.0.1,172.16.0.0/12"),
        base_url="https://direct-tls.example",
        client=("203.0.113.9", 54321),
    ) as tc_https_direct:
        r_https_untrusted = tc_https_direct.get(
            "/api/public/skill/daily-brief",
            headers={
                "Host": "direct-tls.example",
                "X-Forwarded-For": "198.51.100.7",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "evil.example",
                "X-Forwarded-Port": "9999",
            },
        )
        assert r_https_untrusted.status_code == 200
        with zipfile.ZipFile(io.BytesIO(r_https_untrusted.content)) as zf:
            md_https_untrusted = zf.read("dorami-daily-brief/SKILL.md").decode("utf-8")
        assert "DEFAULT_DORAMI_BASE='https://direct-tls.example'" in md_https_untrusted
        assert "evil.example" not in md_https_untrusted
        assert "9999" not in md_https_untrusted


def test_issue_368_favorites_multi_queries_custom_interest_name_and_pending_hints(monkeypatch, tmp_path):
    """Issue #368 实测调优回归测试：
    1. list_favorites 支持 queries 多词中英并集、单串多词 AND→OR 自动回退、已落库 AI 摘要/经指纹校验的 title_zh & social_zh 检索（拒绝过期未校验指纹），
       输出严格排除隐藏源与含凭证源后的未过滤总收藏数 total_unfiltered，且对 #41 受限 fulltext 论文阻断正文与私有速读缓存的布尔探测（16 词组兼容 SQLite 32 变量上限）；
    2. query_interest_matches 在 tag_codes 精确匹配当前用户启用中的自定义兴趣名称时自动纳入该条件（不混入其他自定义兴趣、不误报 unmatched_tag_codes），
       遵循 include_custom=False 显式开关，并在目标自定义兴趣尚待后台语义核验时返回 pending_custom_interests 提示（min_score 过滤导致的 0 命中不误报 pending）；
    3. get_my_preferences / get_personal_brief / SKILL.md 提示词边界与公开下载模板同步。"""
    import datetime as dt
    import io
    import json
    import sqlite3
    import zipfile
    from fastapi.testclient import TestClient
    from sqlalchemy import event
    from api import delivery_metering
    from llm.article_analysis_prompt import CONTENT_VALUE_SCORING_VERSION
    from models.custom_interests import InterestArticleMatchRecord
    from models.db import (
        AppSettingRecord,
        ArticleAnalysisRecord,
        ArticleRecord,
        CmsTagRecord,
        ReaderFavoriteRecord,
        SourceConfigRecord,
        TokenDeliveryUsageRecord,
        UserRecord,
    )
    from services import custom_interests, interest_governance_llm, source_visibility
    from services.article_time import SHANGHAI
    from services.title_cache import TITLE_FP_KEY, TITLE_KEY, fingerprint as title_fp
    from mcp_server import build_mcp_app

    app_module = __import__("api.app", fromlist=["app"])
    db_file = tmp_path / "issue_368_polish.db"
    sink = DatabaseStorage(db_url=f"sqlite:///{db_file}")
    monkeypatch.setattr(app_module, "db_sink", sink)
    set_test_auth_accounts(monkeypatch, app_module)

    now_sh = dt.datetime.now(SHANGHAI).replace(microsecond=0)
    today = now_sh.date().isoformat()
    yesterday = (now_sh.date() - dt.timedelta(days=1)).isoformat()
    now_iso = now_sh.isoformat()
    recent_iso = (now_sh - dt.timedelta(hours=3)).isoformat()

    with TestClient(app_module.app) as client:
        login_test_user(client)
        feed_token = client.post("/api/reader/feed-token/rotate").json()["token"]
        skill_zip = client.get("/api/public/skill/daily-brief")
        assert skill_zip.status_code == 200
        with zipfile.ZipFile(io.BytesIO(skill_zip.content)) as zf:
            skill_md = zf.read("dorami-daily-brief/SKILL.md").decode("utf-8")

    assert "list_favorites(shape, source_id, search, queries, limit, skip)" in skill_md
    assert "total_unfiltered" in skill_md
    assert "pending_custom_interests" in skill_md

    with Session(sink.engine) as session:
        u = session.get(UserRecord, "user")
        u.ai_beta_enabled = True
        session.add(u)
        session.add(AppSettingRecord(key="ai_beta_enabled", value="true"))
        session.add(AppSettingRecord(key="ai_beta_global_enabled", value="true"))
        session.add(AppSettingRecord(key="personal_digest_enabled", value="true"))
        session.add(AppSettingRecord(key="llm_base_url", value="https://llm.example.test/v1"))
        session.add(AppSettingRecord(key="llm_api_key", value="sk-test-368"))
        session.add(AppSettingRecord(key="llm_model", value="deepseek-flash"))

        # 隐藏源与含凭证私有源（其收藏绝对不得计入 total_unfiltered！）
        session.add(SourceConfigRecord(
            source_id="src_hid_368",
            name="Hidden Source 368",
            source_type="rss",
            url="https://hid368.example.test/rss.xml",
            fetcher_id="generic_rss",
            is_active=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        source_visibility.set_source_hidden(session, "src_hid_368", True)
        session.add(SourceConfigRecord(
            source_id="user_rss_cred_368",
            name="Cred Source 368",
            source_type="rss",
            url="https://cred368.example.test/rss.xml?token=sec",
            fetcher_id="generic_rss",
            owner_username="user",
            is_active=True,
            params_json=json.dumps({"credentialed_private": True}),
            created_at=now_iso,
            updated_at=now_iso,
        ))

        tag_llm = CmsTagRecord(
            code="topic.llm_368",
            name_zh="大语言模型368",
            name_en="LLM 368",
            normalized_name="llm_368",
            kind="topic",
            status="active",
            user_selectable=True,
            created_at=now_iso,
            updated_at=now_iso,
        )
        session.add(tag_llm)
        session.flush()

        # 1) 收藏条目：MoE 中文文章 + 仅英文正文的 Prefix Cache 推文 + 仅 AI 摘要/合法译题含中文「前缀缓存」的英文播客 + #41 受限论文 + 过期译题干扰项 + 隐藏/含凭证收藏
        en_pod_title = "Episode 142: Coding Agent Economics at Scale"
        session.add(ArticleRecord(
            id="fav_moe_368",
            title="DeepSeek-MoE 负载均衡复现笔记",
            source_id="pub_blog_368",
            content_type="rss_article",
            source_url="https://example.test/moe368",
            publish_date=recent_iso,
            fetched_date=now_iso,
            has_content=True,
            content="专家偏置步长设为 0.001 时路由坍缩率为 0%。",
            extensions_json="{}",
        ))
        session.add(ArticleRecord(
            id="fav_prefix_368",
            title="Avoid Dynamic Timestamps in System Prompts",
            source_id="pub_social_368",
            content_type="social_post",
            source_url="https://x.com/test/368",
            publish_date=recent_iso,
            fetched_date=now_iso,
            has_content=True,
            content="Dynamic per-second clock breaks Prefix Cache 100%.",
            extensions_json="{}",
        ))
        session.add(ArticleRecord(
            id="fav_pod_zh_368",
            title=en_pod_title,
            source_id="pod_open_368",
            content_type="podcast_episode",
            source_url="https://pod.example.test/142",
            publish_date=recent_iso,
            fetched_date=now_iso,
            has_content=True,
            content="English show notes only without target keyword.",
            extensions_json=json.dumps({
                TITLE_KEY: "第 142 期：编码智能体前缀缓存经济学",
                TITLE_FP_KEY: title_fp(en_pod_title),
            }, ensure_ascii=False),
        ))
        session.flush()
        session.add(ArticleAnalysisRecord(
            article_id="fav_pod_zh_368",
            status="succeeded",
            quality_score=9.1,
            podcast_final_score=9.1,
            summary="嘉宾剖析提示词缓存命中率从 54% 提升至 91%。",
            analyzed_at=now_iso,
            created_at=now_iso,
            updated_at=now_iso,
        ))

        # 过期未校验指纹的旧译题（标题已变，指纹失配 -> 绝不能被误搜出）
        session.add(ArticleRecord(
            id="fav_stale_fp_368",
            title="Cryo-EM Protein Structure Prediction",
            source_id="pub_bio_368",
            content_type="arxiv",
            source_url="https://arxiv.org/abs/2612.00001",
            publish_date=recent_iso,
            fetched_date=now_iso,
            has_content=True,
            content="Membrane protein folding.",
            extensions_json=json.dumps({
                TITLE_KEY: "旧标题残留的前缀缓存字样",
                TITLE_FP_KEY: "deadbeef00000000",
            }, ensure_ascii=False),
        ))

        # 额外覆盖 F2：普通文章 analysis.status='succeeded' 但 analysis.summary 为空、extensions.summary_zh 有值时，
        # 列表展示的 ai_summary 与 search/queries 检索必须一致命中。
        session.add(ArticleRecord(
            id="fav_ext_sum_368",
            title="Plain Benchmark Note 368",
            source_id="pub_blog_368",
            content_type="rss_article",
            source_url="https://example.test/extsum368",
            publish_date=recent_iso,
            fetched_date=now_iso,
            has_content=True,
            content="Plain benchmark body without target needle.",
            extensions_json=json.dumps({
                "summary_zh": "空分析回退摘要独有词 ext_fallback_needle_368",
            }, ensure_ascii=False),
        ))
        session.flush()
        session.add(ArticleAnalysisRecord(
            article_id="fav_ext_sum_368",
            status="succeeded",
            quality_score=8.2,
            summary="",
            analyzed_at=now_iso,
            created_at=now_iso,
            updated_at=now_iso,
        ))

        # #41 受限交付论文：公开摘要含 public_abstract_needle_368，私有全文与 summary_zh 含 private_fulltext_oracle_368
        session.add(ArticleRecord(
            id="fav_paper_41_368",
            title="Restricted Fulltext Paper 368",
            source_id="pub_arxiv_368",
            content_type="arxiv",
            source_url="https://arxiv.org/abs/2612.00041",
            publish_date=recent_iso,
            fetched_date=now_iso,
            has_content=True,
            content="Allowed public_abstract_needle_368.\n\nSection 5 theorem private_fulltext_oracle_368.",
            extensions_json=json.dumps({
                "paper": {
                    "abstract": "Allowed public_abstract_needle_368.",
                    "content_level": "fulltext",
                },
                "summary_zh": "私有全文速读 private_fulltext_oracle_368",
            }, ensure_ascii=False),
        ))
        session.flush()
        session.add(ArticleAnalysisRecord(
            article_id="fav_paper_41_368",
            status="succeeded",
            quality_score=8.6,
            summary="",
            analyzed_at=now_iso,
            created_at=now_iso,
            updated_at=now_iso,
        ))

        # 隐藏源与含凭证源收藏（不得进入列表，也不得计入 total_unfiltered）
        session.add(ArticleRecord(
            id="fav_hid_art_368",
            title="Hidden MoE Secret",
            source_id="src_hid_368",
            content_type="rss_article",
            source_url="https://hid368.example.test/1",
            publish_date=recent_iso,
            fetched_date=now_iso,
            has_content=True,
            content="MoE Prefix Cache hidden.",
            extensions_json="{}",
        ))
        session.add(ArticleRecord(
            id="fav_cred_art_368",
            title="Cred MoE Secret",
            source_id="user_rss_cred_368",
            content_type="rss_article",
            source_url="https://cred368.example.test/1",
            publish_date=recent_iso,
            fetched_date=now_iso,
            has_content=True,
            content="MoE Prefix Cache cred.",
            extensions_json="{}",
        ))
        session.flush()

        for idx, aid in enumerate([
            "fav_stale_fp_368",
            "fav_paper_41_368",
            "fav_ext_sum_368",
            "fav_moe_368",
            "fav_prefix_368",
            "fav_pod_zh_368",
            "fav_hid_art_368",
            "fav_cred_art_368",
        ]):
            session.add(ReaderFavoriteRecord(
                owner_username="user",
                article_id=aid,
                created_at=f"{today}T10:0{idx}:00+08:00",
            ))

        quote_kv = "TurboQuant-3bit compresses 32K KV Cache from 16.4 GB to 3.1 GB."
        # F1 R2 回归：正文仅含换行/制表符/全角空格（无普通 ASCII 空格）的条目，worker 按 text.strip()=='' 记为 deterministic_title + unknown，
        # MCP 必须采用全量 29 个 Unicode 空白码位 trim 口径，不得将其误判为待扫描正文而长报 pending！
        session.add(ArticleRecord(
            id="ws_only_art_368",
            title="Whitespace Only Stub 368",
            source_id="pub_blog_368",
            content_type="rss_article",
            source_url="https://example.test/wsonly368",
            publish_date=recent_iso,
            fetched_date=now_iso,
            has_content=False,
            content="\n\t\r\u3000\n\t",
            extensions_json="{}",
        ))
        art_kv = ArticleRecord(
            id="int_kv_core_368",
            title="TurboQuant-3bit Released",
            source_id="pub_unsub_edge_368",
            content_type="rss_article",
            source_url="https://edge.example.test/turboquant",
            publish_date=recent_iso,
            fetched_date=now_iso,
            has_content=True,
            content=quote_kv,
            extensions_json="{}",
        )
        session.add(art_kv)
        session.flush()
        session.add(ArticleAnalysisRecord(
            article_id="int_kv_core_368",
            status="succeeded",
            tagging_status="succeeded",
            quality_score=8.9,
            content_value=9.0,
            content_value_version=CONTENT_VALUE_SCORING_VERSION,
            content_genre="open_source_update",
            summary="TurboQuant 端侧量化引擎开源",
            analyzed_at=now_iso,
            created_at=now_iso,
            updated_at=now_iso,
        ))

        # 2) 先创建两条将完整跑完真实 run_match_cycle 的自定义兴趣（绝不手工删 interest_match_jobs 行！）：
        #    - cond_ready：命中 int_kv_core_368 为 core
        #    - cond_settled_empty：全库文章扫描完毕且均为 no_match（任务行保留供 5 分钟后下一轮轮询，绝不能误报 pending！）
        cond_ready = custom_interests.save_condition(
            session,
            "user",
            custom_interests.ConditionInput(
                name="端侧推理与 KV Cache 量化",
                condition=custom_interests.ConditionAST(all_of=[{"any_of": ["TurboQuant", "KV Cache"]}]),
            ),
        )
        cond_settled_empty = custom_interests.save_condition(
            session,
            "user",
            custom_interests.ConditionInput(
                name="量子纠错与表面码",
                condition=custom_interests.ConditionAST(all_of=[{"any_of": ["Surface Code"]}]),
            ),
        )
        session.commit()

    def _stub_semantic_verifier(**kwargs):
        payload = kwargs["payload"]
        groups = payload["intent"]["condition"]["all_of"]
        if payload["article"]["id"] == "int_kv_core_368" and any(
            "turboquant" in [str(t).casefold() for t in g.get("any_of", [])] for g in groups
        ):
            win = payload["evidence_windows"][0]
            sp = win["spans"][0]
            return {
                "outcome": "core",
                "scope": "main",
                "missing_group_indexes": [],
                "evidence": [{
                    "kind": "text",
                    "span_id": sp["span_id"],
                    "group_indexes": [0],
                    "window_id": win["id"],
                    "quote": sp["text"],
                    "start": sp["start"],
                    "end": sp["end"],
                }],
                "reason": "核心议题命中 TurboQuant KV Cache 量化",
            }
        return {
            "outcome": "no_match",
            "scope": "aside",
            "missing_group_indexes": list(range(len(groups))),
            "evidence": [],
            "reason": "与该自定义兴趣无关",
        }

    with Session(sink.engine) as session:
        stub_policy = dict(interest_governance_llm.current_verifier_policy(session))
    _stub_semantic_verifier.verifier_policy = stub_policy
    _stub_semantic_verifier.max_output_tokens = int(stub_policy["max_output_tokens"])

    # 真实运行 worker（虚拟时钟每步推进 2 秒越过批次间 1 秒节流，小于空闲轮询 300 秒）直至全部页结算完毕
    worker_t0 = dt.datetime.now(SHANGHAI)
    for step in range(8):
        cycle_res = custom_interests.run_match_cycle(
            sink.engine,
            now=worker_t0 + dt.timedelta(seconds=step * 2 + 1),
            semantic_verifier=_stub_semantic_verifier,
            semantic_limit=6,
        )
        if cycle_res.get("status") == "idle":
            break

    # 再创建：
    # - cond_deferred：仅跑完发现阶段（semantic_limit=0），留下真实 deferred 扫描页（应报 pending）
    # - cond_pending：刚创建尚未被 worker 认领（next_attempt_at == updated_at，应报 pending）
    with Session(sink.engine) as session:
        cond_deferred = custom_interests.save_condition(
            session,
            "user",
            custom_interests.ConditionInput(
                name="神经符号推理",
                condition=custom_interests.ConditionAST(all_of=[{"any_of": ["NeuroSymbolic"]}]),
            ),
        )
        cond_deferred_id = int(cond_deferred.id)
        cond_deferred_name = cond_deferred.name
        session.commit()

    custom_interests.run_match_cycle(
        sink.engine,
        now=dt.datetime.now(SHANGHAI) + dt.timedelta(seconds=20),
        semantic_verifier=_stub_semantic_verifier,
        semantic_limit=0,
        candidate_pairs={cond_deferred_id: ["int_kv_core_368"]},
    )

    with Session(sink.engine) as session:
        custom_interests.save_condition(
            session,
            "user",
            custom_interests.ConditionInput(
                name="形式化验证与定理证明",
                condition=custom_interests.ConditionAST(all_of=[{"any_of": ["Lean4"]}]),
            ),
        )
        session.commit()

    mcp = build_mcp_app(
        sink,
        subscription_resolver=app_module.resolve_subscription_sources_by_token,
        subscribed_resolver=app_module.resolve_explicit_subscribed_sources_by_token,
        usage_identity=delivery_metering.resolve_mcp_identity,
        usage_recorder=delivery_metering.record_mcp_usage,
    )

    # A. list_favorites：未过滤时 total == total_unfiltered == 6（严格排除隐藏源与含凭证源收藏）
    fav_all = _tool_json(run(mcp.call_tool("list_favorites", {"subscription_token": feed_token})))
    assert fav_all["status"] == "success"
    assert fav_all["total"] == 6 and fav_all["total_unfiltered"] == 6
    ext_item = next(it for it in fav_all["items"] if it["id"] == "fav_ext_sum_368")
    assert ext_item["ai_summary"] == "空分析回退摘要独有词 ext_fallback_needle_368"

    # F2 回归：succeeded 但 analysis.summary 为空时，回退至 extensions.summary_zh 的词必须可检索命中
    fav_ext_hit = _tool_json(run(mcp.call_tool("list_favorites", {
        "search": "ext_fallback_needle_368",
        "subscription_token": feed_token,
    })))
    assert [it["id"] for it in fav_ext_hit["items"]] == ["fav_ext_sum_368"]

    # queries 多词中英并集：一次调用同时命中中文 MoE、英文 Prefix Cache 与中文译题/AI 摘要里的「缓存」，且不误中过期指纹条目！
    fav_union = _tool_json(run(mcp.call_tool("list_favorites", {
        "queries": ["MoE", "缓存", "Prefix Cache"],
        "subscription_token": feed_token,
    })))
    assert [it["id"] for it in fav_union["items"]] == ["fav_pod_zh_368", "fav_prefix_368", "fav_moe_368"]
    assert fav_union["total"] == 3 and fav_union["total_unfiltered"] == 6

    # 单串多词严格 AND 零命中时自动拆分子词并集召回，且即使 0 命中也返回真实 total_unfiltered=6
    fav_fallback = _tool_json(run(mcp.call_tool("list_favorites", {
        "search": "MoE Prefix",
        "subscription_token": feed_token,
    })))
    assert {it["id"] for it in fav_fallback["items"]} == {"fav_moe_368", "fav_prefix_368"}

    fav_zero = _tool_json(run(mcp.call_tool("list_favorites", {
        "search": "nonexistent_keyword_368",
        "subscription_token": feed_token,
    })))
    assert fav_zero["total"] == 0 and fav_zero["total_unfiltered"] == 6

    # #41 受限论文（含 analysis.status='succeeded' 且 summary=''）：公开摘要词可搜中，私有全文与私有 summary_zh 词绝不可被布尔探测命中
    fav_pub_41 = _tool_json(run(mcp.call_tool("list_favorites", {
        "search": "public_abstract_needle_368",
        "subscription_token": feed_token,
    })))
    assert [it["id"] for it in fav_pub_41["items"]] == ["fav_paper_41_368"]

    fav_priv_41 = _tool_json(run(mcp.call_tool("list_favorites", {
        "search": "private_fulltext_oracle_368",
        "subscription_token": feed_token,
    })))
    assert fav_priv_41["items"] == [] and fav_priv_41["total"] == 0
    assert "private_fulltext_oracle_368" not in json.dumps(fav_all, ensure_ascii=False)

    # 非法 queries 参数前置拦截且零成功入账
    assert delivery_metering.flush()
    with Session(sink.engine) as session:
        before_fav_calls = sum(
            r.calls for r in session.exec(
                __import__("sqlmodel").select(TokenDeliveryUsageRecord).where(
                    TokenDeliveryUsageRecord.channel == "mcp:list_favorites"
                )
            ).all()
        )
    bad_fav_17 = _tool_json(run(mcp.call_tool("list_favorites", {
        "queries": [f"kw_{i}" for i in range(17)],
        "subscription_token": feed_token,
    })))
    assert "error" in bad_fav_17
    bad_fav_nul = _tool_json(run(mcp.call_tool("list_favorites", {
        "queries": ["ok", "bad\x00nul"],
        "subscription_token": feed_token,
    })))
    assert "error" in bad_fav_nul
    assert delivery_metering.flush()
    with Session(sink.engine) as session:
        after_fav_calls = sum(
            r.calls for r in session.exec(
                __import__("sqlmodel").select(TokenDeliveryUsageRecord).where(
                    TokenDeliveryUsageRecord.channel == "mcp:list_favorites"
                )
            ).all()
        )
    assert after_fav_calls == before_fav_calls

    # SQLite 32 绑定变量上限下：16 个多词 queries + shape 过滤（list_favorites）与 15 个 tag_codes 含自定义兴趣名（F3）均一次通过
    low_var_sink = DatabaseStorage(db_url=f"sqlite:///{db_file}")

    @event.listens_for(low_var_sink.engine, "connect")
    def _cap_32_vars(dbapi_conn, _rec):
        if hasattr(dbapi_conn, "setlimit") and hasattr(sqlite3, "SQLITE_LIMIT_VARIABLE_NUMBER"):
            dbapi_conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32)

    low_mcp = build_mcp_app(
        low_var_sink,
        subscription_resolver=app_module.resolve_subscription_sources_by_token,
    )
    fav_16_low = _tool_json(run(low_mcp.call_tool("list_favorites", {
        "shape": "article",
        "queries": [f"miss_group_{i} extra_{i}" for i in range(15)] + ["0.001 负载均衡"],
        "subscription_token": feed_token,
    })))
    assert [it["id"] for it in fav_16_low["items"]] == ["fav_moe_368"]
    assert fav_16_low["total_unfiltered"] == 6

    unknown_14 = [f"unknown_tag_368_{i}" for i in range(14)]
    int_15_low = _tool_json(run(low_mcp.call_tool("query_interest_matches", {
        "tag_codes": unknown_14 + ["端侧推理与 kv cache 量化"],
        "subscription_token": feed_token,
    })))
    assert [it["id"] for it in int_15_low["items"]] == ["int_kv_core_368"]
    assert int_15_low["unmatched_tag_codes"] == unknown_14

    # B. query_interest_matches：按自定义兴趣名称大小写不敏感精确匹配，隔离其余条件且不误报 unmatched / pending
    by_custom_name = _tool_json(run(mcp.call_tool("query_interest_matches", {
        "tag_codes": ["端侧推理与 kv cache 量化"],
        "subscription_token": feed_token,
    })))
    assert [it["id"] for it in by_custom_name["items"]] == ["int_kv_core_368"]
    assert "unmatched_tag_codes" not in by_custom_name
    assert "pending_custom_interests" not in by_custom_name

    # F1 回归：真实 worker 跑完一轮且全部文章结算为 no_match（任务行仍保留在 interest_match_jobs）时，绝不误报 pending_custom_interests
    settled_zero = _tool_json(run(mcp.call_tool("query_interest_matches", {
        "tag_codes": ["量子纠错与表面码"],
        "subscription_token": feed_token,
    })))
    assert settled_zero["items"] == []
    assert "unmatched_tag_codes" not in settled_zero
    assert "pending_custom_interests" not in settled_zero

    # F1 回归：存在未结算的 deferred 语义扫描页时必须报 pending；worker 结算完毕后 pending 自动消除
    deferred_before = _tool_json(run(mcp.call_tool("query_interest_matches", {
        "tag_codes": [cond_deferred_name],
        "subscription_token": feed_token,
    })))
    assert deferred_before["pending_custom_interests"] == [cond_deferred_name]

    custom_interests.run_match_cycle(
        sink.engine,
        now=dt.datetime.now(SHANGHAI) + dt.timedelta(seconds=25),
        semantic_verifier=_stub_semantic_verifier,
        semantic_limit=6,
        candidate_pairs={cond_deferred_id: ["int_kv_core_368"]},
    )
    deferred_after = _tool_json(run(mcp.call_tool("query_interest_matches", {
        "tag_codes": [cond_deferred_name],
        "subscription_token": feed_token,
    })))
    assert deferred_after["items"] == []
    assert "pending_custom_interests" not in deferred_after

    # min_score 过滤导致 0 返回时，因窗口内已有 verified core 命中，绝不误报 pending_custom_interests
    filtered_by_score = _tool_json(run(mcp.call_tool("query_interest_matches", {
        "tag_codes": ["端侧推理与 KV Cache 量化"],
        "min_score": 9.8,
        "subscription_token": feed_token,
    })))
    assert filtered_by_score["items"] == []
    assert "pending_custom_interests" not in filtered_by_score

    # include_custom=False 显式关闭自定义兴趣时，不按自定义兴趣名匹配，原样落入 unmatched_tag_codes
    custom_off = _tool_json(run(mcp.call_tool("query_interest_matches", {
        "tag_codes": ["端侧推理与 KV Cache 量化"],
        "include_custom": False,
        "subscription_token": feed_token,
    })))
    assert custom_off["items"] == []
    assert custom_off["unmatched_tag_codes"] == ["端侧推理与 KV Cache 量化"]

    # 查询尚待后台语义核验的自定义兴趣：不误报 unmatched_tag_codes，返回 pending_custom_interests 与 search_articles 兜底提示
    by_pending_name = _tool_json(run(mcp.call_tool("query_interest_matches", {
        "tag_codes": ["形式化验证与定理证明"],
        "subscription_token": feed_token,
    })))
    assert by_pending_name["items"] == []
    assert "unmatched_tag_codes" not in by_pending_name
    assert by_pending_name["pending_custom_interests"] == ["形式化验证与定理证明"]
    assert "search_articles" in by_pending_name["custom_interest_hint"]

    # 默认全量兴趣查询同时返回已就绪命中与唯一真正待回填的自定义兴趣（不包含已扫完零命中的两个条件！）
    default_int = _tool_json(run(mcp.call_tool("query_interest_matches", {
        "subscription_token": feed_token,
    })))
    assert [it["id"] for it in default_int["items"]] == ["int_kv_core_368"]
    assert default_int["pending_custom_interests"] == ["形式化验证与定理证明"]

    # C. F4（50 篇收藏 × 16 组未命中查询仅按文章调用一次可检索文本构建）与 F5（min_score 惰性短路核验）回归
    import mcp_server as mcp_mod

    perf_db = tmp_path / "issue_368_perf.db"
    perf_sink = DatabaseStorage(db_url=f"sqlite:///{perf_db}")
    with Session(perf_sink.engine) as session:
        session.add(UserRecord(
            username="perf_u",
            password_hash="x",
            role="user",
            is_active=True,
            ai_beta_enabled=True,
            created_at=now_iso,
            updated_at=now_iso,
        ))
        session.add(AppSettingRecord(key="ai_beta_enabled", value="true"))
        session.add(AppSettingRecord(key="ai_beta_global_enabled", value="true"))
        session.add(AppSettingRecord(key="llm_base_url", value="https://llm.example.test/v1"))
        session.add(AppSettingRecord(key="llm_api_key", value="sk-perf"))
        session.add(AppSettingRecord(key="llm_model", value="deepseek-flash"))
        cond_low = custom_interests.save_condition(
            session,
            "perf_u",
            custom_interests.ConditionInput(
                name="低分批量核验条件",
                condition=custom_interests.ConditionAST(all_of=[{"any_of": ["LowScoreCore"]}]),
            ),
        )
        session.flush()
        policy_perf = interest_governance_llm.current_verifier_policy(session)
        for i in range(50):
            aid = f"perf_art_{i:02d}"
            quote_i = f"LowScoreCore benchmark note number {i} with detailed measurements."
            art_i = ArticleRecord(
                id=aid,
                title=f"Perf Benchmark {i}",
                source_id="pub_perf_368",
                content_type="rss_article",
                source_url=f"https://perf.example.test/{i}",
                publish_date=recent_iso,
                fetched_date=now_iso,
                has_content=True,
                content=quote_i,
                extensions_json="{}",
            )
            session.add(art_i)
            session.flush()
            session.add(ArticleAnalysisRecord(
                article_id=aid,
                status="succeeded",
                quality_score=6.5,
                content_value=6.5,
                content_value_version=CONTENT_VALUE_SCORING_VERSION,
                content_genre="product_update",
                summary=f"常规性能记录 {i}",
                analyzed_at=now_iso,
                created_at=now_iso,
                updated_at=now_iso,
            ))
            session.add(ReaderFavoriteRecord(
                owner_username="perf_u",
                article_id=aid,
                created_at=f"{today}T11:{i:02d}:00+08:00",
            ))
            session.flush()
            if i < 30:
                fp_i, _, _ = custom_interests.evidence_snapshot(session, art_i, binding_version=2)
                session.add(InterestArticleMatchRecord(
                    owner_username="perf_u",
                    condition_id=int(cond_low.id),
                    condition_revision=int(cond_low.revision),
                    article_id=aid,
                    fingerprint=fp_i,
                    matcher_version=custom_interests.MATCHER_VERSION,
                    outcome="core",
                    evidence_json=json.dumps({
                        "method": "semantic",
                        "scope": "main",
                        "verifier_policy": policy_perf,
                        "evidence_binding_version": 2,
                        "evidence": [{"kind": "text", "quote": quote_i}],
                    }),
                    updated_at=now_iso,
                ))
        session.commit()

    orig_fav_fn = mcp_mod._sqlite_fav_searchable_cf
    fav_fn_calls = 0

    def _counted_fav_fn(*args, **kwargs):
        nonlocal fav_fn_calls
        fav_fn_calls += 1
        return orig_fav_fn(*args, **kwargs)

    monkeypatch.setattr(mcp_mod, "_sqlite_fav_searchable_cf", _counted_fav_fn)
    perf_fav_res = mcp_mod._list_favorites_impl(
        perf_sink,
        "perf_u",
        queries=[f"miss_term_{i} extra_miss_{i}" for i in range(16)],
        limit=20,
    )
    assert perf_fav_res["total"] == 0 and perf_fav_res["total_unfiltered"] == 50
    assert fav_fn_calls == 50

    orig_bound_snap = custom_interests.bound_evidence_snapshot
    verified_articles: list[str] = []

    def _counted_bound_snap(sess, article, evidence, **kwargs):
        verified_articles.append(article.id)
        return orig_bound_snap(sess, article, evidence, **kwargs)

    monkeypatch.setattr(custom_interests, "bound_evidence_snapshot", _counted_bound_snap)
    perf_int_res = mcp_mod._query_interest_matches_impl(
        perf_sink,
        "perf_u",
        min_score=9.5,
        limit=1,
    )
    assert perf_int_res["items"] == []
    assert "pending_custom_interests" not in perf_int_res
    assert len(verified_articles) <= 1

    # F5 R2 回归：30 篇分数已达 min_score 但因分析更新导致指纹失效的 core 候选在首轮已批量核验过，补验循环绝不二次重复逐篇查询！
    with Session(perf_sink.engine) as session:
        cond_stale_high = custom_interests.save_condition(
            session,
            "perf_u",
            custom_interests.ConditionInput(
                name="高分过期指纹条件",
                condition=custom_interests.ConditionAST(all_of=[{"any_of": ["StaleHigh"]}]),
            ),
        )
        session.flush()
        for i in range(30):
            aid = f"perf_art_{i:02d}"
            aa_row = session.get(ArticleAnalysisRecord, aid)
            aa_row.quality_score = 9.8
            aa_row.content_value = 9.8
            session.add(aa_row)
            session.add(InterestArticleMatchRecord(
                owner_username="perf_u",
                condition_id=int(cond_stale_high.id),
                condition_revision=int(cond_stale_high.revision),
                article_id=aid,
                fingerprint="stale_fp_0000",
                matcher_version=custom_interests.MATCHER_VERSION,
                outcome="core",
                evidence_json=json.dumps({
                    "method": "semantic",
                    "scope": "main",
                    "verifier_policy": policy_perf,
                    "evidence_binding_version": 2,
                    "evidence": [{"kind": "text", "quote": f"LowScoreCore benchmark note number {i} with detailed measurements."}],
                }),
                updated_at=now_iso,
            ))
        session.commit()

    orig_current_matches = custom_interests.current_matches
    cm_calls = 0

    def _counted_cm(*args, **kwargs):
        nonlocal cm_calls
        cm_calls += 1
        return orig_current_matches(*args, **kwargs)

    monkeypatch.setattr(custom_interests, "current_matches", _counted_cm)
    stale_high_res = mcp_mod._query_interest_matches_impl(
        perf_sink,
        "perf_u",
        tag_codes=["高分过期指纹条件"],
        min_score=9.5,
        limit=5,
    )
    assert stale_high_res["items"] == []
    assert stale_high_res["pending_custom_interests"] == ["高分过期指纹条件"]
    assert cm_calls == 1

    # D. P2 / F6 提示词与分页说明边界检查
    pb_not_started = _tool_json(run(mcp.call_tool("get_personal_brief", {
        "report_date": yesterday,
        "subscription_token": feed_token,
    })))
    assert pb_not_started["status"] == "not_started"
    assert "切勿据历史期次时间戳推测" in pb_not_started["fallback_hint"]
    tool_descs = {t.name: (t.description or "") for t in mcp._tool_manager.list_tools()}
    assert "无需前置调用" in tool_descs["get_my_preferences"]
    assert "total_unfiltered" in tool_descs["list_favorites"]
    assert "next_skip" in tool_descs["list_favorites"]
    assert "next_skip" in skill_md
