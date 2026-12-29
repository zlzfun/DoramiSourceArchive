"""Issue #196:组合兴趣查询(无自定义兴趣)不得比标签查询贵一个量级。

回归守卫:
- 读者只有关注标签、没有任何自定义兴趣时,``interest_kinds=tag,custom`` 与
  ``interest_kinds=tag`` 的结果恒同(条目、顺序、总数、分面);
- 无自定义兴趣时跨页快照令牌仍下发,同一窗口各页可校验,但跳过逐篇证据
  指纹(``bound_evidence_snapshot`` / ``evidence_assets`` 不得被调用);
- 兴趣态变化(新建自定义兴趣)后旧令牌按预期失效(409),不把「未知」当
  「否定」,也不因跳过指纹而放宽新鲜度。
"""

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from tests.test_reader_interests import _setup, _login
from services import custom_interests as custom


@pytest.fixture(name="lean_app")
def lean_app(monkeypatch, tmp_path):
    app_module, sink = _setup(monkeypatch, tmp_path)
    return app_module, sink


def _params(**extra):
    base = {
        "interest_scope": "only",
        "subscribed_scope": "off",
        "include_total": "true",
        "with_interest": "true",
        "kind_facets": "true",
    }
    base.update(extra)
    return base


def test_union_without_custom_conditions_equals_tag_query(lean_app, monkeypatch):
    """无自定义兴趣:组合查询与标签查询逐位一致,且不触发逐篇证据指纹。"""
    app_module, sink = lean_app
    # issue #196 回归核心:无自定义兴趣时跳过 bound_evidence_snapshot/evidence_assets。
    monkeypatch.setattr(
        custom,
        "bound_evidence_snapshot",
        lambda *a, **kw: pytest.fail("lean union query must not fingerprint evidence"),
    )
    monkeypatch.setattr(
        custom,
        "evidence_assets",
        lambda *a, **kw: pytest.fail("lean union query must not batch evidence assets"),
    )
    with TestClient(app_module.app) as client:
        _login(client)
        tag_only = client.get("/api/articles", params=_params(interest_kinds="tag")).json()
        union = client.get("/api/articles", params=_params(interest_kinds="tag,custom"))
        assert union.status_code == 200
        union_body = union.json()
        assert union_body["total"] == tag_only["total"] == 3
        assert [x["id"] for x in union_body["items"]] == [x["id"] for x in tag_only["items"]]
        assert union_body["kind_facets"] == tag_only["kind_facets"]
        assert union_body["pagination_token"] and isinstance(union_body["pagination_token"], str)
        for item in union_body["items"]:
            assert (
                item.get("interest_hits")
                == [x.get("interest_hits") for x in tag_only["items"]][
                    [x["id"] for x in tag_only["items"]].index(item["id"])
                ]
            )


def test_lean_token_stable_across_pages_and_stale_on_interest_change(lean_app):
    """同一窗口的各页令牌恒同;新建自定义兴趣后旧令牌按预期失效。"""
    app_module, sink = lean_app
    with TestClient(app_module.app) as client:
        _login(client)
        first = client.get("/api/articles", params=_params(interest_kinds="tag,custom", limit=2))
        assert first.status_code == 200
        token = first.json()["pagination_token"]
        page2 = client.get(
            "/api/articles",
            params=_params(interest_kinds="tag,custom", limit=2, skip=2, pagination_token=token),
        )
        assert page2.status_code == 200
        assert page2.json()["pagination_token"] == token
        ids = {x["id"] for x in first.json()["items"] + page2.json()["items"]}
        assert len(ids) == 3
        # 跳页仍要求令牌(与组合兴趣的跨页契约一致)
        missing = client.get("/api/articles", params=_params(interest_kinds="tag,custom", skip=1))
        assert missing.status_code == 400
        # 兴趣态变化 → 旧令牌失效(interest_kinds 不变,条件集合变了)
        with Session(sink.engine) as session:
            from models.db import AppSettingRecord

            session.add(AppSettingRecord(key="personal_digest_enabled", value="true"))
            custom.save_condition(
                session,
                "user",
                custom.ConditionInput(
                    name="企业内网 Agent", condition={"all_of": [{"any_of": ["企业内网", "内网部署"]}]}
                ),
            )
            session.commit()
        stale = client.get(
            "/api/articles", params=_params(interest_kinds="tag,custom", skip=1, pagination_token=token)
        )
        assert stale.status_code == 409
        assert stale.json()["detail"]["code"] == "interest_pagination_stale"


def test_union_with_active_condition_keeps_fingerprinted_projection(lean_app):
    """有 active 自定义兴趣时组合查询仍走逐篇指纹(快照令牌的新鲜度语义不变)。"""
    app_module, sink = lean_app
    with Session(sink.engine) as session:
        from models.db import AppSettingRecord

        session.add(AppSettingRecord(key="personal_digest_enabled", value="true"))
        custom.save_condition(
            session,
            "user",
            custom.ConditionInput(
                name="企业内网 Agent", condition={"all_of": [{"any_of": ["企业内网", "内网部署"]}]}
            ),
        )
        session.commit()
    with TestClient(app_module.app) as client:
        _login(client)
        union = client.get("/api/articles", params=_params(interest_kinds="tag,custom"))
        assert union.status_code == 200
        assert union.json()["total"] == 3
        assert union.json()["pagination_token"]


def test_active_page_token_invalidates_when_article_body_changes(lean_app):
    from models.db import ArticleRecord

    app_module, sink = lean_app
    with Session(sink.engine) as session:
        custom.save_condition(
            session,
            "user",
            custom.ConditionInput(
                name="企业内网",
                condition={"all_of": [{"any_of": ["企业内网"]}]},
            ),
        )
        session.commit()
    with TestClient(app_module.app) as client:
        _login(client)
        params = _params(interest_kinds="tag,custom", limit=1)
        first = client.get("/api/articles", params=params).json()
        with Session(sink.engine) as session:
            article = session.get(ArticleRecord, first["items"][0]["id"])
            article.content = "正文更新，原分页快照不再有效"
            session.add(article)
            session.commit()
        stale = client.get(
            "/api/articles",
            params={
                **params,
                "skip": 1,
                "pagination_token": first["pagination_token"],
            },
        )
        assert stale.status_code == 409
        assert stale.json()["detail"]["code"] == "interest_pagination_stale"
