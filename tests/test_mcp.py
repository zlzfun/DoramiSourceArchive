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
        assert len(data["tools"]) == 7
        tool_names = {t["name"] for t in data["tools"]}
        assert tool_names == {
            "list_sources",
            "browse_articles",
            "get_article",
            "search_articles",
            "get_rag_context",
            "get_hot_events",
            "get_event_detail",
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
