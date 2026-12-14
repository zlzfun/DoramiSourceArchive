import asyncio
import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from config import LLMConfig  # noqa: E402
from sqlmodel import Session, select  # noqa: E402

import services.daily_brief as db  # noqa: E402
from services import article_analysis as analysis_mod  # noqa: E402
from services.daily_brief import (  # noqa: E402
    BriefCandidate,
    ScoredItem,
    collect_candidates,
    dedup_clusters,
    editorial_polish,
    generate_daily_brief,
    score_candidates,
    select_top,
)

CONFIGURED = LLMConfig(base_url="https://api.example.com/v1", api_key="sk-test", model="test-model")


def _make_sink(tmp_path, name="brief.db"):
    from storage.impl.db_storage import DatabaseStorage

    return DatabaseStorage(db_url=f"sqlite:///{tmp_path / name}")


def _seed(engine, article_id, source_id, fetched_date, *, content="正文内容", content_type="rss_article",
          has_content=True, publish_date="2026-06-05", source_url=None):
    from models.db import ArticleRecord

    with Session(engine) as session:
        session.add(ArticleRecord(
            id=article_id, title=f"标题-{article_id}", content_type=content_type, source_id=source_id,
            source_url=source_url or f"https://example.test/{article_id}", publish_date=publish_date,
            fetched_date=fetched_date, has_content=has_content, content=content if has_content else None,
            extensions_json="{}",
        ))
        session.commit()


def _seed_persisted_analysis(engine, article_id, *, score=4.5, genre="research_paper",
                             scoring_version=None, content_kind=None, content_value=None,
                             content_value_version=None):
    from llm.article_analysis_prompt import ARTICLE_ANALYSIS_SCORING_VERSION, CONTENT_VALUE_SCORING_VERSION
    from models.db import (
        ArticleAnalysisRecord,
        ArticleTagAssignmentRecord,
        CmsTagRecord,
    )

    now = "2026-06-05T12:00:00+00:00"
    with Session(engine) as session:
        topic = CmsTagRecord(
            code=f"topic-{article_id}", kind="topic", name_zh="智能体", name_en="Agent",
            normalized_name=f"agent-{article_id}", status="active", created_at=now, updated_at=now,
        )
        entity = CmsTagRecord(
            code=f"entity-{article_id}", kind="entity", name_zh="", name_en="OpenAI",
            normalized_name=f"openai-{article_id}", status="active", created_at=now, updated_at=now,
        )
        session.add(topic)
        session.add(entity)
        session.flush()
        session.add(ArticleAnalysisRecord(
            article_id=article_id, status="succeeded", tagging_status="succeeded",
            quality_score=score, score_reason="这是文章级评分理由，不能变成公共点评",
            summary="- 新摘要第一点\n- 新摘要第二点",
            content_genre=genre, content_hash="hash", model_name="analysis-model",
            prompt_version="article-analysis-v5",
            scoring_version=scoring_version or ARTICLE_ANALYSIS_SCORING_VERSION,
            entities_json='[{"name": "OpenAI", "type": "company", "relevance": 0.9}]',
            content_kind=content_kind, content_value=content_value,
            content_value_reason="内容价值理由" if content_value is not None else "",
            content_value_version=(
                (content_value_version or CONTENT_VALUE_SCORING_VERSION) if content_value is not None else ""
            ),
            analyzed_at=now, tagged_at=now, created_at=now, updated_at=now,
        ))
        session.add(ArticleTagAssignmentRecord(
            article_id=article_id, tag_id=topic.id, tag_kind="topic", is_primary=True,
            relevance=0.9, assignment_source="llm", created_at=now, updated_at=now,
        ))
        session.add(ArticleTagAssignmentRecord(
            article_id=article_id, tag_id=entity.id, tag_kind="entity", is_primary=False,
            relevance=0.99, assignment_source="llm", created_at=now, updated_at=now,
        ))
        session.commit()


# 文章级分析(评分尺子)的假响应:与 validate_analysis_payload 的契约一致
ANALYSIS_PAYLOAD = {
    "score_reason": "头部厂商旗舰发布", "quality_score": 8.0,
    "summary": "分析摘要第一句。\n分析摘要第二句。", "content_genre": "industry_news",
    "primary_tag_code": None, "tag_assignments": [],
    "tag_candidates": [{"label": "智能体", "proposed_kind": "topic", "confidence": 0.9, "evidence": "e"}],
    "content_features": [],
    "entities": [{"name": "OpenAI", "type": "company", "relevance": 0.9}],
}
EDITORIAL_PAYLOAD = {
    "title_cn": "中文标题", "source": "某来源", "company": "OpenAI", "realm": "基础大模型",
    "summary": ["**X**：细节"], "comment": "点评", "tags": ["标签"],
}


def _is_scoring(messages) -> bool:
    return "quality_score" in messages[0].content


def _is_editorial(messages) -> bool:
    return "title_cn" in messages[0].content


def _orig_title(messages) -> str:
    m = re.search(r"原标题：(.+)", messages[1].content)
    return m.group(1).strip() if m else ""


async def _fake_chat_completion(*, messages, config, **kwargs):
    if _is_scoring(messages):
        return json.dumps(ANALYSIS_PAYLOAD)
    if _is_editorial(messages):
        # title_cn 带上原标题:同 company 的两篇不同文章若译名完全相同,机械预聚类会
        # 把它们当同一事件并簇(真实场景里译名相同即同事件,夹具须模拟「不同事件」)
        return json.dumps({**EDITORIAL_PAYLOAD, "title_cn": f"中文标题 {_orig_title(messages)}"})
    return json.dumps({"clusters": [], "drop": [], "followups": []})


def _patch_llm(monkeypatch, fn):
    """日报的评分调用走文章级分析模块(同一函数),两个模块的 chat_completion 都要替换。"""
    monkeypatch.setattr(db, "chat_completion", fn)
    monkeypatch.setattr(analysis_mod, "chat_completion", fn)


# ---------------- collect_candidates ----------------

def test_collect_candidates_strict_cursor_and_excludes_self(tmp_path):
    sink = _make_sink(tmp_path)
    _seed(sink.engine, "a1", "src_a", "2026-06-01T00:00:00")
    _seed(sink.engine, "a2", "src_a", "2026-06-03T00:00:00")
    _seed(sink.engine, "old_brief", db.DAILY_BRIEF_SOURCE_ID, "2026-06-04T00:00:00")
    with Session(sink.engine) as session:
        candidates, max_seen, _ = collect_candidates(session, cursor="2026-06-02T00:00:00")
    ids = {c.id for c in candidates}
    assert ids == {"a2"}  # a1 在游标前被排除；日报自身被排除
    assert max_seen == "2026-06-03T00:00:00"


def test_collect_candidates_empty_cursor_takes_all_recent(tmp_path):
    # 空游标（含手动重置）不设时间地板：即便文章是很久以前入库的，也应作为候选重做
    sink = _make_sink(tmp_path)
    _seed(sink.engine, "old1", "src_a", "2026-01-01T00:00:00")
    _seed(sink.engine, "old2", "src_b", "2026-02-01T00:00:00")
    with Session(sink.engine) as session:
        candidates, max_seen, _ = collect_candidates(session, cursor="")
    assert {c.id for c in candidates} == {"old1", "old2"}
    assert max_seen == "2026-02-01T00:00:00"


def test_collect_candidates_empty_cursor_caps_total(tmp_path):
    # 空游标取最新 max_total 篇，受上限兜底，不会全库
    sink = _make_sink(tmp_path)
    for i in range(6):
        _seed(sink.engine, f"n{i}", f"s{i}", f"2026-06-0{i+1}T00:00:00")
    with Session(sink.engine) as session:
        candidates, _, scanned = collect_candidates(session, cursor="", max_total=3)
    assert len(candidates) == 3
    # 取最新的三篇（06-06 / 06-05 / 06-04）
    assert {c.id for c in candidates} == {"n5", "n4", "n3"}
    assert scanned == 3  # 空游标仅开放近期有界窗口，旧历史不登记为积压


def test_collect_candidates_per_source_cap(tmp_path):
    sink = _make_sink(tmp_path)
    for i in range(5):
        _seed(sink.engine, f"x{i}", "busy", f"2026-06-1{i}T00:00:00")
    with Session(sink.engine) as session:
        candidates, _, _ = collect_candidates(session, cursor="2026-06-01T00:00:00", per_source_cap=2)
    assert len([c for c in candidates if c.source_id == "busy"]) == 2


# ---------------- select_top ----------------

def _scored(score, source, realm="r"):
    cand = BriefCandidate(id=f"id{score}{source}", title="t", source_id=source, source_url="",
                          content_type="rss_article", publish_date="", fetched_date="", has_content=True, body="")
    return ScoredItem(candidate=cand, score=score, realm=realm)


def test_select_top_respects_source_cap():
    items = [_scored(s, "same") for s in [9, 8, 7, 6, 5, 4]]
    selected = select_top(items, top_n=3, per_source_cap=2, per_realm_cap=10)
    # per_source_cap=2 限制，但 top_n=3 需补满 → overflow 补 1
    assert len(selected) == 3
    # 最高两分先入选
    assert selected[0].score == 9 and selected[1].score == 8


def test_select_top_orders_by_score():
    items = [_scored(3, "a"), _scored(9, "b"), _scored(6, "c")]
    selected = select_top(items, top_n=3)
    assert [it.score for it in selected] == [9, 6, 3]


def test_select_top_final_order_is_score_desc_after_diversity():
    # per_source_cap=1：高分的 9 会因来源配额被丢进 overflow、晚补入，
    # 但最终顺序必须按重要性降序，9 应回到第 2 位（在 5 之前）。
    items = [_scored(10, "a"), _scored(9, "a"), _scored(5, "b")]
    selected = select_top(items, top_n=3, per_source_cap=1, per_realm_cap=10)
    assert [it.score for it in selected] == [10, 9, 5]


def _scored_full(score, *, source="s", classification="行业资讯", source_url="", summary=None,
                 company="", content_type="rss_article", item_id=None, content_kind="",
                 content_value=None):
    cand = BriefCandidate(id=item_id or f"id-{score}-{source}-{classification}", title="t", source_id=source,
                          source_url=source_url, content_type=content_type, publish_date="", fetched_date="",
                          has_content=True, body="")
    return ScoredItem(candidate=cand, score=score, classification=classification,
                      summary=summary or [], company=company, content_kind=content_kind,
                      content_value=content_value)


def test_select_top_paper_lane_is_content_kind_ranked_by_content_value():
    """issue #178 第三波:论文名额看内容类型、按内容价值挑,不看新闻分;媒体对论文的报道不占名额。"""
    papers = [
        _scored_full(9 - i, source=f"hf{i}", classification="学术论文", item_id=f"p{i}",
                     content_kind="paper", content_value=value)
        for i, value in enumerate([7.1, 8.9, 7.6, 8.2, 7.3])
    ]
    report = _scored_full(9.5, source="media", classification="学术论文", item_id="report", content_kind="news")
    industry = [_scored_full(4 - i, source=f"news{i}", item_id=f"n{i}", content_kind="news") for i in range(5)]
    selected = select_top(papers + [report] + industry, top_n=6, per_source_cap=10, per_realm_cap=10, paper_cap=2)
    assert {it.candidate.id for it in selected if it.content_kind == "paper"} == {"p1", "p3"}
    assert "report" in {it.candidate.id for it in selected}  # 按新闻价值与资讯同台
    assert [it.score for it in selected] == sorted((it.score for it in selected), reverse=True)


def test_select_top_papers_beyond_the_quota_never_backfill():
    """名额以外的论文不进日报:凑不满 top_n 也不拿多余论文补;存量未补内容价值的论文排在有价值的之后。"""
    papers = [
        _scored_full(9, source="a", item_id="legacy", content_kind="paper"),
        _scored_full(4, source="b", item_id="valued", content_kind="paper", content_value=7.2),
        _scored_full(4, source="c", item_id="valued2", content_kind="paper", content_value=8.0),
    ]
    news = [_scored_full(6, source="d", item_id="n0", content_kind="news")]
    selected = select_top(papers + news, top_n=6, paper_cap=2)
    assert {it.candidate.id for it in selected} == {"valued", "valued2", "n0"}
    trimmed = db.trim_to_top_n(papers + news, 2, paper_cap=1)
    assert {it.candidate.id for it in trimmed} == {"valued2", "n0"}


# ---------------- dedup_clusters 同事件去重 ----------------

def test_dedup_clusters_merges_same_event(monkeypatch):
    async def _fake_cluster(*, messages, config, **kwargs):
        return json.dumps({"clusters": [[0, 1]]})  # 前两条是同一事件

    _patch_llm(monkeypatch, _fake_cluster)
    items = [
        _scored_full(7, source="ithome", source_url="https://a.test/1", item_id="x1"),
        _scored_full(9, source="qbit", source_url="https://b.test/2", item_id="x2"),  # 分更高 → 代表
        _scored_full(5, source="other", source_url="https://c.test/3", item_id="x3"),
    ]
    result = asyncio.run(dedup_clusters(items, CONFIGURED))
    ids = {it.candidate.id for it in result}
    assert ids == {"x2", "x3"}  # x1 被合并掉，保留高分代表 x2
    rep = next(it for it in result if it.candidate.id == "x2")
    assert "https://a.test/1" in rep.extra_sources  # 被并入条目的来源链接收集到代表


def test_dedup_clusters_degrades_on_llm_failure(monkeypatch):
    async def _boom(*, messages, config, **kwargs):
        raise RuntimeError("llm down")

    _patch_llm(monkeypatch, _boom)
    items = [_scored_full(7, item_id="x1"), _scored_full(8, item_id="x2")]
    result = asyncio.run(dedup_clusters(items, CONFIGURED))
    assert {it.candidate.id for it in result} == {"x1", "x2"}  # 失败降级：原样返回，不丢条目


def test_dedup_clusters_ignores_singleton_and_bad_idx(monkeypatch):
    async def _fake(*, messages, config, **kwargs):
        return json.dumps({"clusters": [[0], [99], [1, 2]]})  # 单元素/越界忽略，[1,2] 合并

    _patch_llm(monkeypatch, _fake)
    items = [_scored_full(7, source_url="u0", item_id="x0"),
             _scored_full(6, source_url="u1", item_id="x1"),
             _scored_full(9, source_url="u2", item_id="x2")]
    result = asyncio.run(dedup_clusters(items, CONFIGURED))
    assert {it.candidate.id for it in result} == {"x0", "x2"}  # x1 并入 x2（更高分）
    rep = next(it for it in result if it.candidate.id == "x2")
    assert rep.extra_sources == ["u1"]


# ---------------- top_n 配置 ----------------

def test_daily_brief_top_n_default_and_clamp(tmp_path):
    sink = _make_sink(tmp_path)
    with Session(sink.engine) as session:
        assert db.daily_brief_top_n(session) == db.DEFAULT_TOP_N  # 未设置用默认
        db.set_setting(session, db.KEY_TOP_N, "8")
        assert db.daily_brief_top_n(session) == 8
        db.set_setting(session, db.KEY_TOP_N, "999")  # 越界夹到上限
        assert db.daily_brief_top_n(session) == db.TOP_N_MAX
        db.set_setting(session, db.KEY_TOP_N, "abc")  # 非法值回落默认
        assert db.daily_brief_top_n(session) == db.DEFAULT_TOP_N


# ---------------- score_candidates 降级 ----------------

def test_score_failure_degrades(tmp_path, monkeypatch):
    async def _boom(*, messages, config, **kwargs):
        raise RuntimeError("llm down")

    _patch_llm(monkeypatch, _boom)
    cand = BriefCandidate(id="c1", title="T", source_id="s", source_url="", content_type="rss_article",
                          publish_date="", fetched_date="", has_content=True, body="body")
    scored = asyncio.run(score_candidates([cand], CONFIGURED, stored={}))
    assert len(scored) == 1
    assert scored[0].score_ok is False
    assert scored[0].title_cn == "T"


def test_daily_brief_min_score_default_and_clamp(tmp_path):
    sink = _make_sink(tmp_path)
    with Session(sink.engine) as session:
        assert db.daily_brief_min_score(session) == db.DEFAULT_MIN_SCORE
        db.set_setting(session, db.KEY_MIN_SCORE, "7.5")
        assert db.daily_brief_min_score(session) == 7.5
        db.set_setting(session, db.KEY_MIN_SCORE, "42")
        assert db.daily_brief_min_score(session) == 10.0
        db.set_setting(session, db.KEY_MIN_SCORE, "abc")
        assert db.daily_brief_min_score(session) == db.DEFAULT_MIN_SCORE


# ---------------- generate_daily_brief ----------------

def test_generate_empty_no_write_no_cursor_move(tmp_path, monkeypatch):
    _patch_llm(monkeypatch, _fake_chat_completion)
    sink = _make_sink(tmp_path)
    # 游标设在未来，无候选
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2099-01-01T00:00:00")
    result = asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    assert result["status"] == "empty"
    with Session(sink.engine) as session:
        assert db.read_cursor(session) == "2099-01-01T00:00:00"  # 未推进
    assert asyncio.run(sink.get("daily_brief_2026-06-06")) is None  # 未写库


def test_generate_attributes_usage_to_triggering_admin(tmp_path, monkeypatch):
    """手动触发：map/dedup/reduce 各阶段的用量 usage_meta 归到触发的 admin；默认归 system。"""
    seen_users = []

    async def _capture(*, messages, config, **kwargs):
        meta = kwargs.get("usage_meta")
        if meta is not None:
            seen_users.append(meta.username)
        return await _fake_chat_completion(messages=messages, config=config, **kwargs)

    _patch_llm(monkeypatch, _capture)
    sink = _make_sink(tmp_path)
    _seed(sink.engine, "a1", "src_a", "2026-06-05T10:00:00")
    _seed(sink.engine, "a2", "src_b", "2026-06-05T11:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")

    # 手动触发归到 alice。
    asyncio.run(generate_daily_brief(
        storage=sink, llm_config=CONFIGURED, report_date="2026-06-06", triggered_by="alice"
    ))
    assert seen_users  # 至少 map + reduce 各产生一次
    assert set(seen_users) == {"alice"}

    # 定时调度（无 triggered_by）归到 system。
    seen_users.clear()
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
    asyncio.run(generate_daily_brief(
        storage=sink, llm_config=CONFIGURED, report_date="2026-06-07", trigger="scheduled"
    ))
    assert set(seen_users) == {"system"}


def test_generate_success_writes_and_advances_cursor(tmp_path, monkeypatch):
    _patch_llm(monkeypatch, _fake_chat_completion)
    sink = _make_sink(tmp_path)
    _seed(sink.engine, "a1", "src_a", "2026-06-05T10:00:00")
    _seed(sink.engine, "a2", "src_b", "2026-06-05T11:00:00")
    _seed(sink.engine, "nobody", "src_c", "2026-06-05T12:00:00", has_content=False)
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
    result = asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    assert result["status"] == "success"
    assert result["article_id"] == "daily_brief_2026-06-06"

    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    assert record is not None
    assert record.source_id == db.DAILY_BRIEF_SOURCE_ID
    assert record.content_type == "daily_brief"
    assert "资讯日报" in record.content
    ext = json.loads(record.extensions_json)
    assert ext["report_date"] == "2026-06-06"
    assert "a1" in ext["included_article_ids"]
    assert "nobody" in ext["included_article_ids"]  # 无正文条目也纳入附录

    with Session(sink.engine) as session:
        assert db.read_cursor(session) == "2026-06-05T12:00:00"  # 推进到最大 fetched_date
        last = db.get_json_setting(session, db.KEY_LAST_RUN, None)
        assert last["status"] == "success"


def test_generate_empty_content_fails_no_write_no_cursor_move(tmp_path, monkeypatch):
    """正文空产必须失败:不写库、不推游标(_persist_brief 断言护栏)。

    2026-08 生产事故回归:空正文曾以 status=success 落库成 NULL。v3.34 起
    正文由 render_brief_markdown 确定性渲染、LLM 空产已无从发生,此处直接
    模拟渲染层回空,验证护栏仍在(防未来回归)。
    """
    import pytest

    _patch_llm(monkeypatch, _fake_chat_completion)
    monkeypatch.setattr(db, "render_brief_markdown", lambda *a, **k: "")
    sink = _make_sink(tmp_path)
    _seed(sink.engine, "a1", "src_a", "2026-06-05T10:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
    with pytest.raises(RuntimeError, match="日报正文为空"):
        asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    assert asyncio.run(sink.get("daily_brief_2026-06-06")) is None  # 未写库
    with Session(sink.engine) as session:
        assert db.read_cursor(session) == "2026-06-01T00:00:00"  # 未推进,候选下轮重来


def test_generate_idempotent_rerun_updates(tmp_path, monkeypatch):
    _patch_llm(monkeypatch, _fake_chat_completion)
    sink = _make_sink(tmp_path)
    _seed(sink.engine, "a1", "src_a", "2026-06-05T10:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))

    # 第二次：再加一篇并回退游标，使同一 report_date 重跑走 update 覆盖
    _seed(sink.engine, "a2", "src_b", "2026-06-05T13:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
    result = asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    assert result["status"] == "success"

    # 仍只有一条日报（update 而非新增）
    from models.db import ArticleRecord
    from sqlmodel import select
    with Session(sink.engine) as session:
        briefs = session.exec(select(ArticleRecord).where(ArticleRecord.source_id == db.DAILY_BRIEF_SOURCE_ID)).all()
    assert len(briefs) == 1


# ---------------- /api/articles exclude_source_ids ----------------

def test_apply_filters_exclude_source_ids(tmp_path):
    from api import app as app_module
    from models.db import ArticleRecord
    from sqlmodel import select

    sink = _make_sink(tmp_path, "exc.db")
    _seed(sink.engine, "a1", "src_a", "2026-06-05T10:00:00")
    _seed(sink.engine, "b1", db.DAILY_BRIEF_SOURCE_ID, "2026-06-06T00:00:00", content_type="daily_brief")
    with Session(sink.engine) as session:
        # 不排除（阅读器/订阅侧）：日报与采集内容都在
        all_rows = session.exec(app_module.apply_article_query_filters(select(ArticleRecord))).all()
        assert {r.id for r in all_rows} == {"a1", "b1"}
        # 排除日报源（知识台账）：仅剩采集内容
        kept = session.exec(app_module.apply_article_query_filters(
            select(ArticleRecord), exclude_source_ids=db.DAILY_BRIEF_SOURCE_ID)).all()
        assert {r.id for r in kept} == {"a1"}


# ---------------- 删除最新一期回退游标 ----------------

def test_delete_latest_brief_rewinds_cursor(tmp_path, monkeypatch):
    import api.app as app_module
    monkeypatch.setattr(app_module, "chat_completion", _fake_chat_completion, raising=False)
    _patch_llm(monkeypatch, _fake_chat_completion)
    sink = _make_sink(tmp_path)
    monkeypatch.setattr(app_module, "db_sink", sink)

    _seed(sink.engine, "a1", "src_a", "2026-06-05T10:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))

    with Session(sink.engine) as session:
        assert db.read_cursor(session) == "2026-06-05T10:00:00"  # 已推进

    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    app_module._maybe_rewind_daily_brief_cursor(record)  # 模拟删除最新一期

    with Session(sink.engine) as session:
        assert db.read_cursor(session) == "2026-06-01T00:00:00"  # 回退到 cursor_before


def test_rewind_skips_when_not_latest(tmp_path, monkeypatch):
    import api.app as app_module
    sink = _make_sink(tmp_path)
    monkeypatch.setattr(app_module, "db_sink", sink)
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-09T00:00:00")  # 当前游标更靠后
    # 构造一条「旧」日报记录：其 cursor_after 不等于当前游标
    _seed(sink.engine, "daily_brief_2026-06-06", db.DAILY_BRIEF_SOURCE_ID, "2026-06-06T00:00:00",
          content_type="daily_brief")
    with Session(sink.engine) as session:
        from models.db import ArticleRecord
        rec = session.get(ArticleRecord, "daily_brief_2026-06-06")
        rec.extensions_json = json.dumps({"cursor_before": "2026-06-05T00:00:00", "cursor_after": "2026-06-06T00:00:00"})
        session.add(rec)
        session.commit()
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    app_module._maybe_rewind_daily_brief_cursor(record)
    with Session(sink.engine) as session:
        assert db.read_cursor(session) == "2026-06-09T00:00:00"  # 不动


# ---------------- resolve_llm_config KV 覆盖 ----------------

def test_resolve_llm_config_kv_override(tmp_path, monkeypatch):
    import config as config_module
    from dataclasses import replace
    monkeypatch.setattr(config_module, "settings",
                        replace(config_module.settings,
                                llm=LLMConfig(base_url="ini-url", api_key="ini-key", model="ini-model")))
    sink = _make_sink(tmp_path)
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_LLM_MODEL, "kv-model")
        cfg = db.resolve_llm_config(session)
    assert cfg.model == "kv-model"      # KV 覆盖
    assert cfg.base_url == "ini-url"    # 未覆盖回退 ini
    assert cfg.api_key == "ini-key"


def test_collect_candidates_respects_source_scope(tmp_path):
    """源范围名单只圈定扫描面:名单外文章不进候选、不推进游标;None=全部。"""
    from sqlmodel import Session
    from storage.impl.db_storage import DatabaseStorage
    from models.db import ArticleRecord
    import services.daily_brief as db

    sink = DatabaseStorage(db_url=f"sqlite:///{tmp_path / 'scope.db'}")
    with Session(sink.engine) as session:
        for i, sid in enumerate(["src_a", "src_a", "src_b"]):
            session.add(ArticleRecord(
                id=f"a{i}", title=f"t{i}", content_type="rss_article", source_id=sid,
                source_url=f"https://x.test/{i}", publish_date="2026-07-17T00:00:00",
                fetched_date=f"2026-07-17T0{i}:00:00", has_content=True,
                content="正文" * 50, extensions_json="{}",
            ))
        session.commit()

        all_cands, seen_all, _ = db.collect_candidates(session, cursor="")
        assert {c.source_id for c in all_cands} == {"src_a", "src_b"}
        assert seen_all == "2026-07-17T02:00:00"

        scoped, seen_scoped, _ = db.collect_candidates(session, cursor="", source_ids=["src_a"])
        assert {c.source_id for c in scoped} == {"src_a"} and len(scoped) == 2
        # 游标只由名单内文章推进(src_b 的 02:00 不计)
        assert seen_scoped == "2026-07-17T01:00:00"


def test_source_scope_setting_roundtrip(tmp_path):
    from sqlmodel import Session
    from storage.impl.db_storage import DatabaseStorage
    import services.daily_brief as db

    sink = DatabaseStorage(db_url=f"sqlite:///{tmp_path / 'scope_kv.db'}")
    with Session(sink.engine) as session:
        assert db.read_source_scope(session) is None
        db.write_source_scope(session, ["b", "a", "a", " "])
        assert db.read_source_scope(session) == ["a", "b"]
        db.write_source_scope(session, [])
        assert db.read_source_scope(session) is None


# ---------------- 确定性渲染(v3.34) ----------------

def test_render_brief_markdown_sections_and_entries():
    items = [
        _scored_full(9, source="qbit", classification="模型发布", source_url="https://a.test/1",
                     summary=["**新模型**：细节一", "**上下文**：128K"], item_id="m1"),
        _scored_full(7, source="ithome", classification="行业资讯", source_url="https://b.test/2",
                     summary=["**融资**：金额"], item_id="n1"),
    ]
    items[0].title_cn = "重磅模型发布"
    items[0].comment = "为什么重要的判断"
    items[0].extra_sources = ["https://mirror.test/path"]
    items[1].title_cn = "行业新闻"
    title_only = [BriefCandidate(id="t1", title="仅标题条目", source_id="s", source_url="https://c.test/3",
                                 content_type="rss_article", publish_date="", fetched_date="", has_content=False, body="")]
    md = db.render_brief_markdown(items, title_only, report_date="2026-08-16")
    # 报头/报尾与收录计数
    assert md.startswith("# 🤖 哆啦美 AI 资讯日报 · 2026-08-16")
    assert "共收录 3 条资讯" in md and md.rstrip().endswith("*由哆啦美·归档中枢生成*")
    # 分节按序:模型发布在行业资讯之前
    assert md.index("## 🚀 模型发布（1 篇）") < md.index("## 📱 行业资讯（1 篇）")
    # 条目四件套:标题链接/来源行(含 extra_sources 域名)/总结/点评
    assert "### [重磅模型发布](https://a.test/1)" in md
    assert "[mirror.test](https://mirror.test/path)" in md
    assert "- **新模型**：细节一" in md
    assert "> 💡 点评：为什么重要的判断" in md
    # 无 comment 的条目不渲染点评行
    entry2 = md[md.index("### [行业新闻]"):]
    assert "点评" not in entry2.split("---")[0]
    # 仅标题附录
    assert "## 📎 其它收录" in md and "- [仅标题条目](https://c.test/3)" in md


def test_render_brief_unknown_classification_falls_back():
    item = _scored_full(5, classification="产业资讯", content_type="rss_article", item_id="u1")
    md = db.render_brief_markdown([item], [], report_date="2026-08-16")
    assert "## 🌐 资讯聚合（1 篇）" in md  # 非法分类回落 content_type 映射


def test_render_brief_followup_note_rendered():
    item = _scored_full(8, classification="模型发布", source_url="https://a.test/1", item_id="f1")
    item.followup_note = "新增 API 定价与开放注册"
    md = db.render_brief_markdown([item], [], report_date="2026-08-16")
    assert "*（接前报）新增 API 定价与开放注册*" in md


# ---------------- 跨天查重(v3.34) ----------------

def _recent_days():
    return [{"date": "2026-08-15", "titles": ["昨日已报的模型发布"]}]


def test_cross_day_dedup_drops_and_annotates(monkeypatch):
    async def _fake(*, messages, config, **kwargs):
        return json.dumps({"drop": [0], "followups": [{"idx": 1, "note": "开放了 API"}]})

    _patch_llm(monkeypatch, _fake)
    items = [_scored_full(9, item_id="dup"), _scored_full(8, item_id="follow"), _scored_full(7, item_id="fresh")]
    result = asyncio.run(db.cross_day_dedup(items, _recent_days(), CONFIGURED))
    assert [it.candidate.id for it in result] == ["follow", "fresh"]
    assert result[0].followup_note == "开放了 API"
    assert result[1].followup_note == ""


def test_cross_day_dedup_degrades_on_failure(monkeypatch):
    async def _boom(*, messages, config, **kwargs):
        raise RuntimeError("llm down")

    _patch_llm(monkeypatch, _boom)
    items = [_scored_full(9, item_id="a"), _scored_full(8, item_id="b")]
    audit = {}
    result = asyncio.run(db.cross_day_dedup(items, _recent_days(), CONFIGURED, audit=audit))
    assert audit["status"] == "fallback" and audit["error_type"] == "RuntimeError"
    assert "llm down" not in json.dumps(audit) and CONFIGURED.api_key not in json.dumps(audit)
    assert [it.candidate.id for it in result] == ["a", "b"]  # 失败降级不丢条目


def test_cross_day_dedup_all_drop_safety_valve(monkeypatch):
    async def _fake(*, messages, config, **kwargs):
        return json.dumps({"drop": [0, 1], "followups": []})

    _patch_llm(monkeypatch, _fake)
    items = [_scored_full(9, item_id="a"), _scored_full(8, item_id="b")]
    result = asyncio.run(db.cross_day_dedup(items, _recent_days(), CONFIGURED))
    assert len(result) == 2  # 要求丢弃全部视为误判,安全阀忽略 drop


def test_cross_day_dedup_skips_without_recent(monkeypatch):
    async def _boom(*, messages, config, **kwargs):
        raise AssertionError("无近期日报时不应调用 LLM")

    _patch_llm(monkeypatch, _boom)
    items = [_scored_full(9, item_id="a")]
    result = asyncio.run(db.cross_day_dedup(items, [], CONFIGURED))
    assert [it.candidate.id for it in result] == ["a"]


def test_fetch_recent_brief_items_reads_ext_and_falls_back(tmp_path):
    sink = _make_sink(tmp_path)
    # 有 extensions.items 的日报:读 title_cn
    _seed(sink.engine, "daily_brief_2026-08-15", db.DAILY_BRIEF_SOURCE_ID, "2026-08-15T08:30:00",
          content_type="daily_brief", publish_date="2026-08-15")
    from models.db import ArticleRecord
    with Session(sink.engine) as session:
        rec = session.get(ArticleRecord, "daily_brief_2026-08-15")
        rec.extensions_json = json.dumps({"items": [{"title_cn": "结构化条目标题"}]})
        session.add(rec)
        session.commit()
    # 无 items 的旧日报:从正文 ### 标题行回退提取
    _seed(sink.engine, "daily_brief_2026-08-14", db.DAILY_BRIEF_SOURCE_ID, "2026-08-14T08:30:00",
          content_type="daily_brief", publish_date="2026-08-14",
          content="# 报头\n\n### [正文提取的标题](https://x.test/1)\n内容\n")
    with Session(sink.engine) as session:
        days = db.fetch_recent_brief_items(session, days=3)
    by_date = {d["date"]: d["titles"] for d in days}
    assert by_date["2026-08-15"] == ["结构化条目标题"]
    assert by_date["2026-08-14"] == ["正文提取的标题"]


# ---------------- 评分失败条目降级(v3.34 沿用) ----------------

def test_generate_score_failed_items_fall_to_appendix(tmp_path, monkeypatch):
    """评分没到手的条目不得进正选(曾以默认 3 分混入,渲染出无总结残条目),
    降入「📎 其它收录」附录保标题与链接。"""
    async def _fail_one(*, messages, config, **kwargs):
        user = messages[1].content
        if _is_scoring(messages) and "标题-bad" in user:
            raise RuntimeError("llm down for this one")
        return await _fake_chat_completion(messages=messages, config=config, **kwargs)

    _patch_llm(monkeypatch, _fail_one)
    sink = _make_sink(tmp_path)
    _seed(sink.engine, "good", "src_a", "2026-06-05T10:00:00")
    _seed(sink.engine, "bad", "src_b", "2026-06-05T11:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
    result = asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    assert result["status"] == "success"
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    ext = json.loads(record.extensions_json)
    # 正选 items 只有评分成功的一条;失败条目以附录形式仍在收录名单里
    assert len(ext["items"]) == 1
    assert set(ext["included_article_ids"]) == {"good", "bad"}
    assert "## 📎 其它收录" in record.content and "标题-bad" in record.content


def test_generate_last_run_reports_scan_and_use(tmp_path, monkeypatch):
    _patch_llm(monkeypatch, _fake_chat_completion)
    sink = _make_sink(tmp_path)
    for i in range(4):
        _seed(sink.engine, f"c{i}", f"s{i}", f"2026-06-05T0{i}:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED,
                                     report_date="2026-06-06", max_total=2))
    with Session(sink.engine) as session:
        last = db.get_json_setting(session, db.KEY_LAST_RUN, None)
    assert last["candidates_scanned"] == 4
    assert last["candidates_used"] == 2  # 裁剪不再静默:两个读数都进 last_run


# ---------------- 权威机械层(v3.35) ----------------

def _role(item, role):
    item.candidate.source_role = role
    return item


def test_source_role_backend_mirror():
    """后端 source_role 与前端 sourceTaxonomy 同判定序;注册表查不到默认 media。"""
    from services.source_naming import source_role

    assert source_role("rss_openai_news") == "official"
    assert source_role("x_karpathy") == "personal"       # scope 判个人,压过基类 tier0
    assert source_role("web_qbitai") == "media"
    assert source_role("docs_arena_leaderboard_changelog") == "leaderboard"
    assert source_role("podcast_nvidia_ai") == "official"
    assert source_role("podcast_dwarkesh") == "personal"
    assert source_role(
        "runtime_config_source",
        source_scope="research_lab",
        provenance_tier="tier0_primary",
    ) == "official"
    assert source_role("some_config_source_not_in_registry") == "media"
    assert source_role("") == "media"


def test_select_top_official_bonus_breaks_ties_not_bands():
    media_8 = _role(_scored(8, "media_a"), "media")
    official_8 = _role(_scored(8, "official_a"), "official")
    media_9 = _role(_scored(9, "media_b"), "media")
    official_7 = _role(_scored(7, "official_b"), "official")
    selected = select_top([media_8, official_8, media_9, official_7], top_n=4)
    # 同分段官方置顶;+0.5 有界加成绝不跨分数段(官方 7→7.5 仍在媒体 8 之下)
    assert [it.candidate.source_id for it in selected] == [
        "media_b", "official_a", "media_a", "official_b",
    ]


def test_pick_cluster_representative_authority_gap():
    official_8 = _role(_scored(8, "off"), "official")
    media_9 = _role(_scored(9, "med"), "media")
    media_7 = _role(_scored(7, "med2"), "media")
    # 分差 1.0 内官方优先当代表
    items = [media_9, official_8, media_7]
    assert db._pick_cluster_representative(items, [0, 1, 2]) == 1
    # 分差超门限(官方一行推文 vs 媒体深度整理)回归最高分
    official_7 = _role(_scored(7, "off2"), "official")
    items2 = [media_9, official_7]
    assert db._pick_cluster_representative(items2, [0, 1]) == 0
    # 多官方并列取分高者(官博赢过官推)
    official_85 = _role(_scored(8.5, "off3"), "official")
    items3 = [media_9, official_8, official_85]
    assert db._pick_cluster_representative(items3, [0, 1, 2]) == 2


def test_cross_day_dedup_official_drop_downgraded(monkeypatch):
    """官方条目被判 drop 时机械降级为 followup 保留;媒体照删。"""
    async def _fake(*, messages, config, **kwargs):
        return json.dumps({"drop": [0, 1], "followups": []})

    _patch_llm(monkeypatch, _fake)
    official = _role(_scored_full(8, item_id="off"), "official")
    media = _role(_scored_full(9, item_id="med"), "media")
    fresh = _scored_full(7, item_id="fresh")
    audit = {}
    result = asyncio.run(db.cross_day_dedup([official, media, fresh], _recent_days(), CONFIGURED, audit=audit))
    assert audit["decisions"][0] == {"id": "off", "proposed_drop": True, "override": "official_source",
                                     "action": "followup", "note": "官方一手确认"}
    official.extra_sources.append("https://example.org/merged-later")
    assert official.extra_sources != audit["today"][0]["extra_sources"]
    ids = [it.candidate.id for it in result]
    assert "off" in ids and "med" not in ids and "fresh" in ids
    kept = next(it for it in result if it.candidate.id == "off")
    assert kept.followup_note == "官方一手确认"


def test_collect_candidates_fills_source_role(tmp_path):
    sink = _make_sink(tmp_path)
    _seed(sink.engine, "a1", "src_unknown", "2026-06-05T00:00:00")
    with Session(sink.engine) as session:
        candidates, _, _ = collect_candidates(session, cursor="2026-06-01T00:00:00")
    assert candidates[0].source_role == "media"  # 注册表查不到 → media,无官方待遇


def test_collect_candidates_honors_runtime_source_config_role(tmp_path):
    from models.db import SourceConfigRecord

    sink = _make_sink(tmp_path)
    _seed(sink.engine, "podcast-1", "podcast_runtime", "2026-06-05T00:00:00")
    with Session(sink.engine) as session:
        session.add(SourceConfigRecord(
            source_id="podcast_runtime",
            name="Runtime Podcast",
            source_type="podcast",
            source_scope="expert_commentary",
            provenance_tier="tier2_commentary",
            created_at="2026-06-01T00:00:00",
            updated_at="2026-06-01T00:00:00",
        ))
        session.commit()
        candidates, _, _ = collect_candidates(
            session,
            cursor="2026-06-01T00:00:00",
        )

    assert candidates[0].source_role == "personal"


# ---------------- 同日重跑合并 / 查重回补 / 补评重试(v3.35) ----------------

def test_fetch_recent_brief_items_excludes_date(tmp_path):
    sink = _make_sink(tmp_path)
    from models.db import ArticleRecord

    for date in ("2026-06-05", "2026-06-06"):
        with Session(sink.engine) as session:
            session.add(ArticleRecord(
                id=f"daily_brief_{date}", title=f"日报{date}", content_type="daily_brief",
                source_id=db.DAILY_BRIEF_SOURCE_ID, source_url="", publish_date=date,
                fetched_date=f"{date}T09:00:00", has_content=True, content="### 条目",
                extensions_json=json.dumps({"items": [{"title_cn": f"条目{date}"}]}),
            ))
            session.commit()
    with Session(sink.engine) as session:
        out = db.fetch_recent_brief_items(session, days=3, exclude_date="2026-06-06")
    assert [d["date"] for d in out] == ["2026-06-05"]  # 当日自身不进对照物


def test_generate_same_day_rerun_merges_not_shrinks(tmp_path, monkeypatch):
    """同日二跑=增量合并:早间条目保留、新条目并入,不再整篇覆盖成残报。"""
    _patch_llm(monkeypatch, _fake_chat_completion)
    sink = _make_sink(tmp_path)
    _seed(sink.engine, "morning1", "src_a", "2026-06-05T08:00:00")
    _seed(sink.engine, "morning2", "src_b", "2026-06-05T08:30:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
    r1 = asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    assert r1["articles_count"] == 2
    # 午后新文章入库,游标已推进,二跑只有它一条增量
    _seed(sink.engine, "noon1", "src_c", "2026-06-06T12:00:00")
    r2 = asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    assert r2["status"] == "success"
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    ext = json.loads(record.extensions_json)
    ids = {e["id"] for e in ext["items"]}
    assert ids == {"morning1", "morning2", "noon1"}  # 合并而非覆盖
    assert set(ext["included_article_ids"]) == {"morning1", "morning2", "noon1"}


def test_generate_refills_after_cross_day_drop(tmp_path, monkeypatch):
    """跨天查重剔条后从回补池补足:成品仍达 top_n,不再缺斤短两。"""
    async def _fake(*, messages, config, **kwargs):
        system = messages[0].content
        if "跨天查重" in system:
            return json.dumps({"drop": [0, 1], "followups": []})  # 剔掉预选前两条
        return await _fake_chat_completion(messages=messages, config=config, **kwargs)

    _patch_llm(monkeypatch, _fake)
    sink = _make_sink(tmp_path)
    from models.db import ArticleRecord

    # 先放一篇昨日日报,让跨天查重有对照物
    with Session(sink.engine) as session:
        session.add(ArticleRecord(
            id="daily_brief_2026-06-05", title="昨日日报", content_type="daily_brief",
            source_id=db.DAILY_BRIEF_SOURCE_ID, source_url="", publish_date="2026-06-05",
            fetched_date="2026-06-05T09:00:00", has_content=True, content="### 旧条目",
            extensions_json=json.dumps({"items": [{"title_cn": "旧条目"}]}),
        ))
        session.commit()
    for i in range(6):
        _seed(sink.engine, f"n{i}", f"s{i}", f"2026-06-05T1{i}:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
    result = asyncio.run(generate_daily_brief(
        storage=sink, llm_config=CONFIGURED, report_date="2026-06-06", top_n=3))
    # 预选 3+buffer,剔 2 后幸存者裁回 top_n=3——回补条目天然过了跨天检查
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    ext = json.loads(record.extensions_json)
    assert len(ext["items"]) == 3
    assert result["status"] == "success"


def test_score_candidates_retries_transient_failure(monkeypatch):
    """补评单篇瞬时失败在整轮后串行重试一次,端点恢复即救回、不降附录。"""
    calls = {"n": 0}

    async def _flaky(*, messages, config, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient")
        return await _fake_chat_completion(messages=messages, config=config, **kwargs)

    _patch_llm(monkeypatch, _flaky)
    cand = BriefCandidate(id="c1", title="t", source_id="s", source_url="", content_type="rss_article",
                          publish_date="", fetched_date="", has_content=True, body="正文")
    results = asyncio.run(score_candidates([cand], CONFIGURED, stored={}))
    assert calls["n"] == 2
    assert results[0].score_ok is True  # 重试救回,不再定格失败
    assert results[0].score == 8.0


def test_inline_scoring_keeps_content_kind_and_value_with_rule_hint(monkeypatch):
    """issue #178 第三波:就地补评保留内容价值(只用于本次论文名额、不写回);规则能判出的类型
    作为 kind_hint 喂给模型,并以规则为准。"""
    prompts_seen = []

    async def _paper(*, messages, config, **kwargs):
        if _is_scoring(messages):
            prompts_seen.append(messages[1].content)
            return json.dumps({
                **ANALYSIS_PAYLOAD, "quality_score": 4.5, "content_genre": "research_paper",
                "content_kind": "news", "content_value": 8.1, "content_value_reason": "方法扎实",
            })
        return await _fake_chat_completion(messages=messages, config=config, **kwargs)

    _patch_llm(monkeypatch, _paper)
    cand = BriefCandidate(id="c1", title="t", source_id="s", source_url="https://arxiv.org/abs/2606.00002",
                          content_type="rss_article", publish_date="", fetched_date="", has_content=True, body="正文")
    [item] = asyncio.run(score_candidates([cand], CONFIGURED, stored={}))
    assert item.score == 4.5 and item.content_kind == "paper" and item.content_value == 8.1
    assert '"kind_hint":"paper"' in prompts_seen[0]


# ---------------- 复用文章级分析 / 门槛 / 编辑(v3.48 统一新闻价值评分波) ----------------

def test_classification_from_genre_covers_controlled_enum():
    expected = {
        "model_release": "模型发布", "product_update": "行业资讯",
        "open_source_update": "开源动态", "research_paper": "学术论文",
        "tutorial": "行业资讯", "opinion": "行业资讯",
        "industry_news": "行业资讯", "conference": "技术大会",
        "social_discussion": "社交动态", "aggregation": "资讯聚合",
        "security_incident": "行业资讯", "regulation": "行业资讯",
        "other": "资讯聚合",
    }
    assert {genre: db.classification_from_genre(genre) for genre in expected} == expected
    assert db.classification_from_genre("") == ""
    assert db.classification_from_genre("future_genre") == ""


def test_load_stored_scores_projects_tags_and_ignores_old_ruler(tmp_path):
    sink = _make_sink(tmp_path, "stored.db")
    _seed(sink.engine, "a1", "src_a", "2026-06-05T10:00:00")
    _seed(sink.engine, "old", "src_b", "2026-06-05T11:00:00")
    _seed_persisted_analysis(sink.engine, "a1", score=7.5, genre="research_paper")
    _seed_persisted_analysis(sink.engine, "old", score=9.0, scoring_version="content-value-v1")
    with Session(sink.engine) as session:
        stored = db.load_stored_scores(session, ["a1", "old", "missing"])
    assert set(stored) == {"a1"}  # 旧尺子的结果视同没有:版本键就是尺子的名字
    assert stored["a1"].score == 7.5
    assert stored["a1"].topic_tags == ("智能体",)
    assert stored["a1"].entity_tags == ("OpenAI",)  # entity 标签与 entities 字段合并去重
    item = db._scored_item(BriefCandidate(
        id="a1", title="t", source_id="src_a", source_url="", content_type="rss_article",
        publish_date="", fetched_date="", has_content=True, body="b",
    ), stored["a1"])
    assert item.classification == "学术论文" and item.realm == "智能体" and item.company == "OpenAI"
    assert item.summary == ["新摘要第一点", "新摘要第二点"]


def test_generate_reuses_stored_scores_and_only_edits_selected(tmp_path, monkeypatch):
    """worker 已评过的候选零评分调用:分数/体裁/标签直接复用,LLM 只为入选者写点评。"""
    scoring_calls = []

    async def _spy(*, messages, config, **kwargs):
        if _is_scoring(messages):
            scoring_calls.append(messages[1].content)
        return await _fake_chat_completion(messages=messages, config=config, **kwargs)

    _patch_llm(monkeypatch, _spy)
    sink = _make_sink(tmp_path, "reuse.db")
    _seed(sink.engine, "a1", "src_a", "2026-06-05T10:00:00")
    _seed(sink.engine, "a2", "src_b", "2026-06-05T11:00:00")
    _seed_persisted_analysis(sink.engine, "a1", score=9.0, genre="model_release")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    assert len(scoring_calls) == 1 and "标题-a2" in scoring_calls[0]  # 只有 a2 需要补评
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    items = {e["id"]: e for e in json.loads(record.extensions_json)["items"]}
    assert items["a1"]["score"] == 9.0 and items["a1"]["classification"] == "模型发布"
    assert items["a2"]["score"] == 8.0 and items["a2"]["classification"] == "行业资讯"
    # 编辑字段来自 editorial 调用,score_reason 绝不进 items
    assert items["a1"]["comment"] == "点评" and items["a1"]["title_cn"].startswith("中文标题")
    assert all("score_reason" not in e for e in items.values())
    assert "## 🚀 模型发布（1 篇）" in record.content
    with Session(sink.engine) as session:
        last = db.get_json_setting(session, db.KEY_LAST_RUN, None)
    assert last["scored_stored"] == 1 and last["scored_inline"] == 1 and last["below_threshold"] == 0


def test_generate_works_with_no_analysis_at_all(tmp_path, monkeypatch):
    """分析 worker 一篇都没跑(总闸关着/刚部署):日报全靠就地补评,照常出报,不写分析表。"""
    _patch_llm(monkeypatch, _fake_chat_completion)
    sink = _make_sink(tmp_path, "inline_only.db")
    for i in range(3):
        _seed(sink.engine, f"n{i}", f"s{i}", f"2026-06-05T1{i}:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
    result = asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    assert result["status"] == "success" and result["articles_count"] == 3
    from models.db import ArticleAnalysisRecord
    from sqlmodel import select
    with Session(sink.engine) as session:
        assert session.exec(select(ArticleAnalysisRecord)).all() == []  # 补评不写回:与 worker 松耦合
        last = db.get_json_setting(session, db.KEY_LAST_RUN, None)
    assert last["scored_stored"] == 0 and last["scored_inline"] == 3


def test_generate_min_score_passes_low_items(tmp_path, monkeypatch):
    """低于门槛的候选直接 pass:不进正选、不进附录,随游标跳过;观测读数记入 last_run。"""
    async def _by_title(*, messages, config, **kwargs):
        if _is_scoring(messages):
            score = 3.0 if "标题-low" in messages[1].content else 8.5
            return json.dumps({**ANALYSIS_PAYLOAD, "quality_score": score})
        return await _fake_chat_completion(messages=messages, config=config, **kwargs)

    _patch_llm(monkeypatch, _by_title)
    sink = _make_sink(tmp_path, "threshold.db")
    _seed(sink.engine, "high", "src_a", "2026-06-05T10:00:00")
    _seed(sink.engine, "low", "src_b", "2026-06-05T11:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
    result = asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    assert result["articles_count"] == 1
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    ext = json.loads(record.extensions_json)
    assert [e["id"] for e in ext["items"]] == ["high"]
    assert ext["included_article_ids"] == ["high"]
    assert "标题-low" not in record.content
    with Session(sink.engine) as session:
        assert db.read_cursor(session) == "2026-06-05T11:00:00"  # 游标照推,low 不再回来
        last = db.get_json_setting(session, db.KEY_LAST_RUN, None)
        assert last["below_threshold"] == 1 and last["min_score"] == db.DEFAULT_MIN_SCORE
        # 门槛设 0 = 不设门槛
        db.set_setting(session, db.KEY_MIN_SCORE, "0")
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
    result = asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-07"))
    assert result["articles_count"] == 2


def test_generate_paper_lane_uses_content_value_instead_of_the_news_gate(tmp_path, monkeypatch):
    """issue #178 第三波:有内容价值的论文按内容价值过门槛(不受新闻门槛 6.0 约束);内容价值不够的
    论文不进日报;媒体研究报道按新闻价值作资讯;存量未补内容价值的论文照旧走新闻门槛。"""
    _patch_llm(monkeypatch, _fake_chat_completion)
    sink = _make_sink(tmp_path, "paper_lane.db")
    for article_id, source in (("p1", "src_p1"), ("p2", "src_p2"), ("report", "src_m"), ("news", "src_n")):
        _seed(sink.engine, article_id, source, "2026-06-05T10:00:00")
    # 存量论文(链接形状判为论文)还没有当前版本的内容价值:照旧按新闻门槛,仍占名额
    _seed(sink.engine, "legacy", "src_p3", "2026-06-05T10:00:00", source_url="https://arxiv.org/abs/2606.00001")
    _seed_persisted_analysis(sink.engine, "p1", score=4.5, content_kind="paper", content_value=8.4)
    _seed_persisted_analysis(sink.engine, "p2", score=4.0, content_kind="paper", content_value=6.5)
    _seed_persisted_analysis(sink.engine, "report", score=7.0, content_kind="news", content_value=6.0)
    _seed_persisted_analysis(sink.engine, "legacy", score=7.5)
    _seed_persisted_analysis(sink.engine, "news", score=8.0, genre="industry_news", content_kind="news", content_value=5.0)
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    items = {e["id"]: e for e in json.loads(record.extensions_json)["items"]}
    assert set(items) == {"news", "legacy", "report", "p1"}
    assert "p2" not in json.loads(record.extensions_json)["included_article_ids"]
    # 分类字段是神灯契约:媒体研究报道仍按体裁标「学术论文」,只是不再占名额
    assert items["report"]["classification"] == "学术论文" and items["report"]["content_kind"] == "news"
    assert items["p1"]["score"] == 4.5 and items["p1"]["content_value"] == 8.4
    assert items["p1"]["content_kind"] == "paper" and items["legacy"]["content_value"] is None
    assert items["legacy"]["content_kind"] == "paper"
    with Session(sink.engine) as session:
        last = db.get_json_setting(session, db.KEY_LAST_RUN, None)
    assert last["paper_candidates"] == 2 and last["paper_qualified"] == 1 and last["paper_selected"] == 2
    assert last["paper_min_content_value"] == 7.0 and last["below_threshold"] == 1


def test_generate_paper_quota_counts_the_whole_day(tmp_path, monkeypatch):
    """论文名额 3 篇按内容价值挑;同日重跑时早间已占的名额扣掉,不会越补越多。"""
    _patch_llm(monkeypatch, _fake_chat_completion)
    sink = _make_sink(tmp_path, "paper_quota.db")
    for index, value in enumerate([9.0, 8.8, 8.6, 8.4, 8.2]):
        _seed(sink.engine, f"p{index}", f"src_p{index}", "2026-06-05T10:00:00")
        _seed_persisted_analysis(sink.engine, f"p{index}", score=4.0, content_kind="paper", content_value=value)
    _seed(sink.engine, "news", "src_n", "2026-06-05T10:00:00")
    _seed_persisted_analysis(sink.engine, "news", score=8.0, genre="industry_news", content_kind="news")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    items = json.loads(record.extensions_json)["items"]
    assert sorted(e["id"] for e in items if e["content_kind"] == "paper") == ["p0", "p1", "p2"]

    _seed(sink.engine, "late", "src_late", "2026-06-05T13:00:00")
    _seed_persisted_analysis(sink.engine, "late", score=4.0, content_kind="paper", content_value=9.6)
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    items = json.loads(record.extensions_json)["items"]
    assert sorted(e["id"] for e in items if e["content_kind"] == "paper") == ["p0", "p1", "p2"]


def test_paper_buffer_does_not_shrink_the_backfill(tmp_path, monkeypatch):
    """检视 R1-1:预选多带的备用论文终会裁掉,保底缺口不能把它算成正文——4 篇论文 + 近线资讯 → 3 + 5 = 8。"""
    _patch_llm(monkeypatch, _fake_chat_completion)
    sink = _make_sink(tmp_path, "paper_backfill.db")
    for article_id, value in (("pa", 9.0), ("pb", 8.8), ("pc", 8.6), ("pd", 8.4)):
        _seed(sink.engine, article_id, f"src_{article_id}", "2026-06-05T10:00:00")
        _seed_persisted_analysis(sink.engine, article_id, score=4.5, content_kind="paper", content_value=value)
    for article_id in ("na", "nb", "nc", "nd", "ne", "nf"):
        _seed(sink.engine, article_id, f"src_{article_id}", "2026-06-05T10:00:00")
        _seed_persisted_analysis(sink.engine, article_id, score=5.5, genre="industry_news", content_kind="news")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    items = json.loads(record.extensions_json)["items"]
    assert sorted(e["id"] for e in items if e["content_kind"] == "paper") == ["pa", "pb", "pc"]
    assert len([e for e in items if e["content_kind"] == "news"]) == 5 and len(items) == 8


def test_papers_never_enter_the_appendix(tmp_path, monkeypatch):
    """检视 R1-2:论文只经正文名额入选——存量近线论文、无正文论文、规则可认的评分失败论文都不进附录。"""
    async def _fail_one(*, messages, config, **kwargs):
        if _is_scoring(messages) and "标题-pfail" in messages[1].content:
            raise RuntimeError("scoring down")
        return await _fake_chat_completion(messages=messages, config=config, **kwargs)

    _patch_llm(monkeypatch, _fail_one)
    sink = _make_sink(tmp_path, "paper_appendix.db")
    for article_id, value in (("pa", 8.0), ("pb", 8.2), ("pc", 8.4)):
        _seed(sink.engine, article_id, f"src_{article_id}", "2026-06-05T10:00:00")
        _seed_persisted_analysis(sink.engine, article_id, score=4.5, content_kind="paper", content_value=value)
    for article_id in ("na", "nb", "nc", "nd", "ne"):
        _seed(sink.engine, article_id, f"src_{article_id}", "2026-06-05T10:00:00")
        _seed_persisted_analysis(sink.engine, article_id, score=7.0, genre="industry_news", content_kind="news")
    arxiv = "https://arxiv.org/abs/2606.0{}"
    _seed(sink.engine, "plegacy", "src_l", "2026-06-05T10:00:00", source_url=arxiv.format("0001"))
    _seed_persisted_analysis(sink.engine, "plegacy", score=5.5)
    _seed(sink.engine, "pbodyless", "src_b", "2026-06-05T10:00:00", has_content=False, source_url=arxiv.format("0002"))
    _seed(sink.engine, "pfail", "src_f", "2026-06-05T10:00:00", source_url=arxiv.format("0003"))
    _seed(sink.engine, "nnear", "src_n", "2026-06-05T10:00:00")
    _seed_persisted_analysis(sink.engine, "nnear", score=5.5, genre="industry_news", content_kind="news")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    ext = json.loads(record.extensions_json)
    assert sorted(e["id"] for e in ext["items"] if e["content_kind"] == "paper") == ["pa", "pb", "pc"]
    included = set(ext["included_article_ids"])
    assert {"plegacy", "pbodyless", "pfail"}.isdisjoint(included)
    assert "nnear" in included  # 资讯的近线补位照旧进附录


def test_same_day_rerun_counts_papers_of_a_pre_upgrade_brief(tmp_path, monkeypatch):
    """检视 R1-3:升级前写入的当日日报 items 没有 content_kind 键,重跑时按文章与分析现推导,早间论文照样占名额。"""
    _patch_llm(monkeypatch, _fake_chat_completion)
    sink = _make_sink(tmp_path, "paper_legacy_items.db")
    for index, value in enumerate([9.0, 8.8, 8.6]):
        article_id = f"p{index + 1}"  # 标题带不同数字:同日合并的机械预聚类不会把它们当同一事件
        _seed(sink.engine, article_id, f"src_{article_id}", "2026-06-05T10:00:00",
              source_url=f"https://arxiv.org/abs/2606.1000{index}")
        _seed_persisted_analysis(sink.engine, article_id, score=4.0, content_kind="paper", content_value=value)
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    from models.db import ArticleRecord
    with Session(sink.engine) as session:
        row = session.get(ArticleRecord, "daily_brief_2026-06-06")
        ext = json.loads(row.extensions_json)
        for entry in ext["items"]:
            entry.pop("content_kind", None)
            entry.pop("content_value", None)
        row.extensions_json = json.dumps(ext, ensure_ascii=False)
        session.add(row)
        session.commit()
    _seed(sink.engine, "late", "src_late", "2026-06-05T13:00:00")
    _seed_persisted_analysis(sink.engine, "late", score=4.0, content_kind="paper", content_value=9.6)
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    ext = json.loads(record.extensions_json)
    assert sorted(e["id"] for e in ext["items"]) == ["p1", "p2", "p3"]
    assert all(e["content_kind"] == "paper" for e in ext["items"])  # 重写时补上了推导出的类型
    with Session(sink.engine) as session:
        assert db.get_json_setting(session, db.KEY_LAST_RUN, None)["paper_selected"] == 3


def test_editorial_failure_keeps_analysis_summary(monkeypatch):
    """编辑调用失败(重试后仍失败)不降附录:分数已到手,要点回落分析摘要、点评留空。"""
    async def _no_editorial(*, messages, config, **kwargs):
        if _is_editorial(messages):
            raise RuntimeError("editorial down")
        return await _fake_chat_completion(messages=messages, config=config, **kwargs)

    _patch_llm(monkeypatch, _no_editorial)
    item = _scored_full(8, item_id="x1", summary=["分析摘要第一句"])
    [polished] = asyncio.run(editorial_polish([item], CONFIGURED))
    assert polished.score == 8 and polished.score_ok is True
    assert polished.summary == ["分析摘要第一句"] and polished.comment == ""
    assert polished.title_cn == ""  # to_reduce_dict 回落原标题


def test_editorial_polish_fills_fields_and_retries(monkeypatch):
    calls = {"n": 0}

    async def _flaky(*, messages, config, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient")
        return await _fake_chat_completion(messages=messages, config=config, **kwargs)

    _patch_llm(monkeypatch, _flaky)
    item = _scored_full(8, item_id="x1", summary=["分析摘要"], company="")
    [polished] = asyncio.run(editorial_polish([item], CONFIGURED))
    assert calls["n"] == 2
    assert polished.title_cn.startswith("中文标题") and polished.comment == "点评"
    assert polished.summary == ["**X**：细节"] and polished.company == "OpenAI"
    assert polished.score == 8  # 编辑不碰分数


# ---------------- v3.48 收口:口径一致/无正文评分/预聚类/对照物要点/观测读数 ----------------

def _dto(code, kind, name_zh):
    from models.analysis_contracts import TaxonomyTagDTO
    return TaxonomyTagDTO(id=1, code=code, kind=kind, name_zh=name_zh, name_en=code,
                          prompt_description="", status="active", user_selectable=True)


def test_inline_scoring_uses_closed_set_names_not_free_labels(monkeypatch):
    """补评喂规范标签闭集后,realm/company/tags 与分析表路径同一套词汇;自由标签不再混入。"""
    async def _fake(*, messages, config, **kwargs):
        assert "topic.agents" in messages[1].content  # 闭集确实进了提示词
        return json.dumps({
            **ANALYSIS_PAYLOAD,
            "primary_tag_code": "topic.agents",
            "tag_assignments": [
                {"code": "topic.agents", "kind": "topic", "relevance": 0.9},
                {"code": "entity.openai", "kind": "entity", "relevance": 0.8},
            ],
            "tag_candidates": [{"label": "LLM", "proposed_kind": "topic", "confidence": 0.9, "evidence": "e"}],
            "entities": [{"name": "Anthropic", "type": "company", "relevance": 0.5}],
        })

    _patch_llm(monkeypatch, _fake)
    cand = BriefCandidate(id="c1", title="智能体发布", source_id="s", source_url="https://x/1",
                          content_type="rss_article", publish_date="", fetched_date="", has_content=True, body="正文")
    tags = (_dto("topic.agents", "topic", "智能体"), _dto("entity.openai", "entity", "OpenAI"))
    [item] = asyncio.run(score_candidates([cand], CONFIGURED, stored={}, taxonomy_by_id={"c1": tags}))
    assert item.realm == "智能体" and item.company == "OpenAI"
    assert item.tags == ["智能体", "OpenAI", "Anthropic"]  # 规范名 + entities 名,无「LLM」
    assert item.score_reason == "头部厂商旗舰发布"


def test_inline_podcast_scoring_uses_worker_people_and_heat_context(monkeypatch):
    async def _fake(*, messages, config, **kwargs):
        prompt = messages[1].content
        assert '"analysis_basis":"podcast_show_notes"' in prompt
        assert '"name":"Ada"' in prompt
        assert '"distinct_source_count":2' in prompt
        return json.dumps({
            **ANALYSIS_PAYLOAD,
            "podcast_factors": {
                key: {"level": "medium", "evidence": "简介证据"}
                for key in (
                    "guest_authority", "topic_timeliness", "novelty",
                    "evidence_depth", "viewpoint_diversity", "practical_value",
                )
            },
        })

    _patch_llm(monkeypatch, _fake)
    candidate = BriefCandidate(
        id="podcast-inline", title="Agents with Ada", source_id="podcast",
        source_url="https://example.test/podcast", content_type="podcast_episode",
        publish_date="", fetched_date="", has_content=True, body="show notes",
    )
    article_input = analysis_mod.AnalysisInput(
        article_id=candidate.id,
        title=candidate.title,
        body=candidate.body,
        content_type=candidate.content_type,
        source_id=candidate.source_id,
        publish_date="",
        fetched_date="",
        credentialed_source=False,
        source_owner_or_domain="podcast",
        analysis_basis="podcast_show_notes",
        people=({"name": "Ada", "role": "guest", "evidence": "podcast:person"},),
        topic_heat={
            "window_days": 7,
            "snapshot_at": "2026-09-09T00:00:00+00:00",
            "signals": [{"code": "topic.agents", "distinct_source_count": 2}],
        },
    )
    [item] = asyncio.run(score_candidates(
        [candidate],
        CONFIGURED,
        stored={},
        analysis_inputs_by_id={candidate.id: article_input},
    ))
    assert item.score_ok is True


def test_generate_bodyless_candidates_pass_threshold_or_land_in_appendix(tmp_path, monkeypatch):
    """无正文候选按标题走同一把尺子:过线进附录、低于门槛 pass(附录不再是无门槛的后门)。"""
    async def _fake(*, messages, config, **kwargs):
        if _is_scoring(messages):
            score = 3.0 if "标题-cold" in messages[1].content else 8.0
            return json.dumps({**ANALYSIS_PAYLOAD, "quality_score": score})
        return await _fake_chat_completion(messages=messages, config=config, **kwargs)

    _patch_llm(monkeypatch, _fake)
    sink = _make_sink(tmp_path)
    _seed(sink.engine, "hot", "src_a", "2026-06-05T10:00:00", has_content=False)
    _seed(sink.engine, "cold", "src_b", "2026-06-05T11:00:00", has_content=False)
    _seed(sink.engine, "full", "src_c", "2026-06-05T12:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
    result = asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    assert result["status"] == "success"
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    assert "- [标题-hot](https://example.test/hot)" in record.content
    assert "标题-cold" not in record.content
    ext = json.loads(record.extensions_json)
    assert "hot" in ext["included_article_ids"] and "cold" not in ext["included_article_ids"]
    with Session(sink.engine) as session:
        last = db.get_json_setting(session, db.KEY_LAST_RUN)
    assert last["below_threshold"] == 1
    assert last["score_histogram"]["8"] == 2 and last["score_histogram"]["3"] == 1
    assert last["scored_inline"] == 3 and last["scored_inline_pending"] == 0


def test_generate_reports_inline_candidates_still_queued_in_worker(tmp_path, monkeypatch):
    """撞车观测:补评的候选里正 pending/running 的篇数写进 last_run。"""
    from models.db import ArticleAnalysisRecord

    _patch_llm(monkeypatch, _fake_chat_completion)
    sink = _make_sink(tmp_path)
    _seed(sink.engine, "queued", "src_a", "2026-06-05T10:00:00")
    _seed(sink.engine, "fresh", "src_b", "2026-06-05T11:00:00")
    with Session(sink.engine) as session:
        session.add(ArticleAnalysisRecord(
            article_id="queued", status="pending", tagging_status="pending", content_hash="h",
            created_at="2026-06-05T10:00:00", updated_at="2026-06-05T10:00:00",
        ))
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
        session.commit()
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    with Session(sink.engine) as session:
        last = db.get_json_setting(session, db.KEY_LAST_RUN)
    assert last["scored_inline"] == 2 and last["scored_inline_pending"] == 1


def test_precluster_merges_obvious_duplicates_only():
    """机械预聚类:同厂商高相似标题并簇(代表规则同 LLM 簇);数字不同/厂商不同/短标题不并。"""
    def _item(item_id, title, company, score, role="media", url=""):
        cand = BriefCandidate(id=item_id, title=title, source_id=f"s-{item_id}", source_url=url or f"https://x/{item_id}",
                              content_type="rss_article", publish_date="", fetched_date="", has_content=True,
                              body="", source_role=role)
        return ScoredItem(candidate=cand, score=score, company=company)

    items = [
        _item("a", "Claude Opus 4.8 正式发布，上下文 1M", "Anthropic", 8.0),
        _item("b", "Claude Opus 4.8 正式发布：上下文 1M", "Anthropic", 8.5, role="official"),
        _item("c", "Claude Opus 4.9 正式发布，上下文 1M", "Anthropic", 8.0),   # 数字不同:不并
        _item("d", "Claude Opus 4.8 正式发布，上下文 1M", "OpenAI", 8.0),      # 厂商不同:不并
        _item("e", "GPT 更新", "OpenAI", 7.0), _item("f", "GPT 更新了", "OpenAI", 7.0),  # 短标题:不并
    ]
    out = db.precluster_same_event(items)
    ids = [it.candidate.id for it in out]
    assert ids == ["b", "c", "d", "e", "f"]  # 官方在分差门限内当代表
    assert out[0].extra_sources == ["https://x/a"]


def test_precluster_by_event_merges_members_and_leaves_unassigned_alone():
    """事件层预聚类(issue #103):同 event_id 的条目机械并簇(代表规则同 LLM 簇),无归属的原样留下。"""
    a = _scored_full(7, item_id="a", company="OpenAI", source_url="https://x/a")
    b = _scored_full(8, item_id="b", company="媒体", source_url="https://x/b")
    b.candidate.source_role = "official"
    c = _scored_full(7, item_id="c", company="Other", source_url="https://x/c")
    out = db.precluster_by_event([a, b, c], {"a": 11, "b": 11, "zzz": 11})
    assert [it.candidate.id for it in out] == ["b", "c"]
    assert out[0].extra_sources == ["https://x/a"] and out[0].merged_ids == ["a"]
    assert db.precluster_by_event([a, c], None) == [a, c]
    assert db.precluster_by_event([a, c], {"a": 1, "c": 2}) == [a, c]


def test_dedup_clusters_applies_event_layer_before_llm_and_survives_llm_failure(monkeypatch):
    calls: list = []

    async def _boom(*, messages, config, **kwargs):
        calls.append(1)
        raise RuntimeError("llm down")

    _patch_llm(monkeypatch, _boom)
    a = _scored_full(8, item_id="a", company="OpenAI", source_url="https://x/a")
    b = _scored_full(7, item_id="b", company="TechCrunch", source_url="https://x/b")   # 跨厂商标题层并不上
    c = _scored_full(6, item_id="c", company="Other", source_url="https://x/c")        # 异事件,保证模型层真被调用
    a.title_cn, b.title_cn, c.title_cn = "OpenAI 发布 GPT-6", "GPT-6 来了:记者手记", "某厂发布机器人"
    out = asyncio.run(dedup_clusters([a, b, c], CONFIGURED, event_ids_by_article={"a": 3, "b": 3}))
    assert [it.candidate.id for it in out] == ["a", "c"] and out[0].extra_sources == ["https://x/b"]
    assert len(calls) == 1   # 模型层确实进入并失败,机械层结果保留


def test_load_event_ids_by_article_reads_event_members(tmp_path):
    from models.db import EventMemberRecord, EventRecord

    sink = _make_sink(tmp_path, "events.db")
    _seed(sink.engine, "a1", "s1", "2026-06-05T09:00:00+08:00")
    _seed(sink.engine, "a2", "s2", "2026-06-05T09:00:00+08:00")
    with Session(sink.engine) as session:
        stamp = "2026-06-05T10:00:00+00:00"
        event = EventRecord(status="open", first_seen_at=stamp, last_member_at=stamp, created_at=stamp, updated_at=stamp)
        session.add(event)
        session.flush()
        session.add(EventMemberRecord(
            event_id=event.id, article_id="a1", report_at=stamp, first_seen_at=stamp, created_at=stamp,
        ))
        session.commit()
        event_id = event.id
    assert db.load_event_ids_by_article(sink.engine, ["a1", "a2", ""]) == {"a1": event_id}
    assert db.load_event_ids_by_article(sink.engine, []) == {}


def test_dedup_clusters_keeps_mechanical_merge_when_llm_fails(monkeypatch):
    async def _boom(*, messages, config, **kwargs):
        raise RuntimeError("llm down")

    _patch_llm(monkeypatch, _boom)
    a = _scored_full(8, item_id="a", company="OpenAI", source_url="https://x/a")
    b = _scored_full(7, item_id="b", company="OpenAI", source_url="https://x/b")
    a.title_cn = "OpenAI 发布 GPT-5.6 与新定价"
    b.title_cn = "OpenAI 发布 GPT-5.6 与新定价方案"
    out = asyncio.run(dedup_clusters([a, b], CONFIGURED))
    assert [it.candidate.id for it in out] == ["a"] and out[0].extra_sources == ["https://x/b"]


def test_fetch_recent_brief_items_entries_carry_hint(tmp_path):
    from llm import prompts
    from models.db import ArticleRecord

    sink = _make_sink(tmp_path)
    _seed(sink.engine, "daily_brief_2026-08-15", db.DAILY_BRIEF_SOURCE_ID, "2026-08-15T08:30:00",
          content_type="daily_brief", publish_date="2026-08-15")
    with Session(sink.engine) as session:
        rec = session.get(ArticleRecord, "daily_brief_2026-08-15")
        rec.extensions_json = json.dumps({"items": [
            {"title_cn": "带要点条目", "summary": ["**模型**：参数 1T", "第二条"]},
            {"title_cn": "无要点条目"},
        ]})
        session.add(rec)
        session.commit()
        days = db.fetch_recent_brief_items(session, days=3)
    assert days[0]["titles"] == ["带要点条目", "无要点条目"]
    assert days[0]["entries"] == [
        {"title": "带要点条目", "hint": "模型：参数 1T", "id": None, "summary": ["**模型**：参数 1T", "第二条"]},
        {"title": "无要点条目", "hint": "", "id": None, "summary": None},
    ]
    text = prompts.build_cross_day_dedup_user_prompt([], days)
    assert "- 带要点条目（要点：模型：参数 1T）" in text and "- 无要点条目\n" in text + "\n"
    # 旧形状(只有 titles)照旧可用
    assert "- 纯标题" in prompts.build_cross_day_dedup_user_prompt([], [{"date": "2026-08-14", "titles": ["纯标题"]}])


def test_editorial_prompt_carries_analysis_facts():
    from llm import prompts

    text = prompts.build_editorial_user_prompt(
        title="T", source_name="S", body="正文", analysis_summary="客观摘要一句", score_reason="旗舰发布",
    )
    assert "【系统分析" in text and "评分理由：旗舰发布" in text and "客观摘要：客观摘要一句" in text
    assert text.index("评分理由") < text.index("正文内容：")
    assert "【系统分析" not in prompts.build_editorial_user_prompt(title="T", source_name="S", body="正文")


# ---------- 软阈值(v3.49.1,issue #33 F2/F3/F4) ----------

def _score_by_title(table, default=8.5):
    async def _fn(*, messages, config, **kwargs):
        if _is_scoring(messages):
            text = messages[1].content
            score = next((v for k, v in table.items() if f"标题-{k}" in text), default)
            return json.dumps({**ANALYSIS_PAYLOAD, "quality_score": score})
        return await _fake_chat_completion(messages=messages, config=config, **kwargs)
    return _fn


def test_soft_threshold_backfills_body_from_near_band(tmp_path, monkeypatch):
    """过线不足 min_items 时,近线带 [min−1, min) 按分补足正文并在报头注明;带外仍 pass。"""
    _patch_llm(monkeypatch, _score_by_title({"high": 8.5, "near_a": 5.5, "near_b": 5.0, "far": 4.5}))
    sink = _make_sink(tmp_path, "soft.db")
    for i, aid in enumerate(["high", "near_a", "near_b", "far"]):
        _seed(sink.engine, aid, f"src_{i}", f"2026-06-05T1{i}:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
        db.set_setting(session, db.KEY_MIN_ITEMS, "2")
    result = asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    ext = json.loads(record.extensions_json)
    assert [e["id"] for e in ext["items"]] == ["high", "near_a"]        # 正文补到 2 条,near_a 分更高
    assert "按新闻价值分补足 1 条" in record.content
    assert "标题-near_b" in record.content and "标题-far" not in record.content  # near_b 进附录补位,far pass
    assert ext["included_article_ids"] == ["high", "near_a", "near_b"]
    assert result["articles_count"] == 3
    with Session(sink.engine) as session:
        last = db.get_json_setting(session, db.KEY_LAST_RUN, None)
        assert last["min_items"] == 2 and last["threshold_backfilled"] == 1
        assert last["near_miss_appendix"] == 1 and last["below_threshold"] == 3


def test_soft_threshold_appendix_only_fills_empty_slots(tmp_path, monkeypatch):
    """min_items=0 不补正文;附录补位只填 top_n 空出的槽位——忙日正文满员一条不加。"""
    table = {f"h{i}": 8.5 for i in range(3)} | {"n1": 5.5, "n2": 5.2}
    _patch_llm(monkeypatch, _score_by_title(table))
    sink = _make_sink(tmp_path, "slots.db")
    for i, aid in enumerate(table):
        _seed(sink.engine, aid, f"src_{i}", f"2026-06-05T1{i}:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
        db.set_setting(session, db.KEY_MIN_ITEMS, "0")
    # top_n=4:正文 3 条,空 1 槽 → 只有 n1 进附录
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06", top_n=4))
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    ext = json.loads(record.extensions_json)
    assert len(ext["items"]) == 3 and "补足" not in record.content
    assert "标题-n1" in record.content and "标题-n2" not in record.content
    with Session(sink.engine) as session:
        assert db.get_json_setting(session, db.KEY_LAST_RUN, None)["threshold_backfilled"] == 0
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
    # top_n=3:正文满员 → 附录一条不加
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-07", top_n=3))
    record = asyncio.run(sink.get("daily_brief_2026-06-07"))
    assert "标题-n1" not in record.content and "标题-n2" not in record.content


def test_soft_threshold_same_day_rerun_counts_prior_body(tmp_path, monkeypatch):
    """同日重跑:早间正文已满足保底 → 增量批的近线稿不再补正文;附录容量也扣掉已有正文(codex P2 ×2)。"""
    table = {"h1": 8.5, "h2": 8.5, "h3": 8.5, "h4": 8.5, "n1": 5.5, "n2": 5.2}
    _patch_llm(monkeypatch, _score_by_title(table))
    sink = _make_sink(tmp_path, "rerun.db")
    for i, aid in enumerate(["h1", "h2", "h3"]):
        _seed(sink.engine, aid, f"src_{i}", f"2026-06-05T1{i}:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
        db.set_setting(session, db.KEY_MIN_ITEMS, "2")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06", top_n=4))
    # 增量批:1 条过线 + 2 条近线;若按增量池算缺口会补 1 条正文、附录再塞 1 条
    for i, aid in enumerate(["n1", "n2", "h4"]):
        _seed(sink.engine, aid, f"src_late_{i}", f"2026-06-05T2{i}:00:00")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06", top_n=4))
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    ext = json.loads(record.extensions_json)
    assert sorted(e["id"] for e in ext["items"]) == ["h1", "h2", "h3", "h4"]
    assert "补足" not in record.content
    assert "标题-n1" not in record.content and "标题-n2" not in record.content
    assert ext["included_article_ids"] == [e["id"] for e in ext["items"]]
    with Session(sink.engine) as session:
        last = db.get_json_setting(session, db.KEY_LAST_RUN, None)
        assert last["threshold_backfilled"] == 0 and last["near_miss_appendix"] == 0


def test_soft_threshold_deficit_is_measured_after_same_event_dedup(tmp_path, monkeypatch):
    """两条过线稿是同一事件 → 归并后只剩 1 条正文,保底缺口按归并后算,近线稿补进正文(codex P2)。"""
    score_fn = _score_by_title({"dup_a": 8.5, "dup_b": 8.0, "near": 5.5})

    async def _fn(*, messages, config, **kwargs):
        if "负责识别同一天里报道" in messages[0].content:
            return json.dumps({"clusters": [[0, 1]]})
        return await score_fn(messages=messages, config=config, **kwargs)

    _patch_llm(monkeypatch, _fn)
    sink = _make_sink(tmp_path, "collapse.db")
    for i, aid in enumerate(["dup_a", "dup_b", "near"]):
        _seed(sink.engine, aid, f"src_{i}", f"2026-06-05T1{i}:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
        db.set_setting(session, db.KEY_MIN_ITEMS, "2")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    ext = json.loads(record.extensions_json)
    assert [e["id"] for e in ext["items"]] == ["dup_a", "near"]
    assert ext["items"][0]["extra_sources"]                      # dup_b 并入代表的来源行
    assert "按新闻价值分补足 1 条" in record.content
    with Session(sink.engine) as session:
        assert db.get_json_setting(session, db.KEY_LAST_RUN, None)["threshold_backfilled"] == 1


def _fake_by_ids(score_table, *, clusters=(), drops=()):
    """按文章 id 驱动的假 LLM:评分查表;去重提示词里 id 同组的条目聚成一簇;跨天查重按 id 剔条。
    条目标题形如「标题-{id}」(编辑阶段的 title_cn 也带原标题),从 `idx=N: …` 行里反查 id。"""
    import re
    score_fn = _score_by_title(score_table)
    line_re = re.compile(r"idx=(\d+): [^\n]*?标题-([A-Za-z0-9_]+)")

    def _idx_by_id(text):
        return {m.group(2): int(m.group(1)) for m in line_re.finditer(text)}

    async def _fn(*, messages, config, **kwargs):
        if "负责识别同一天里报道" in messages[0].content:
            found = _idx_by_id(messages[1].content)
            groups = [[found[i] for i in group if i in found] for group in clusters]
            return json.dumps({"clusters": [g for g in groups if len(g) >= 2]})
        if "【近期日报已收录条目" in messages[1].content:
            found = _idx_by_id(messages[1].content)
            return json.dumps({"drop": [found[i] for i in drops if i in found], "followups": []})
        return await score_fn(messages=messages, config=config, **kwargs)
    return _fn


def test_soft_threshold_deficit_counts_prior_body_by_event_not_by_row(tmp_path, monkeypatch):
    """同日重跑:增量批的过线稿与早间正文是同一事件 → 只算一个簇,缺口仍在,近线稿补进(codex 复检 P2)。"""
    _patch_llm(monkeypatch, _fake_by_ids({"h1": 8.5, "h1b": 8.5, "n2": 5.5}, clusters=(("h1", "h1b"),)))
    sink = _make_sink(tmp_path, "prior-event.db")
    _seed(sink.engine, "h1", "src_0", "2026-06-05T10:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
        db.set_setting(session, db.KEY_MIN_ITEMS, "2")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    _seed(sink.engine, "h1b", "src_1", "2026-06-05T20:00:00")
    _seed(sink.engine, "n2", "src_2", "2026-06-05T21:00:00")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    ext = json.loads(record.extensions_json)
    assert sorted(e["id"] for e in ext["items"]) == ["h1", "n2"]
    assert "按新闻价值分补足 1 条" in record.content


def test_soft_threshold_probe_survives_duplicates_inside_near_band(tmp_path, monkeypatch):
    """近线带前四条互为同一事件 → 陪跑名额远大于缺口,归并后第五条近线稿仍能补满缺口(codex 复检 P2)。"""
    table = {"a": 5.6, "b": 5.5, "b2": 5.5, "b3": 5.5, "c": 5.4}
    _patch_llm(monkeypatch, _fake_by_ids(table, clusters=(("a", "b", "b2", "b3"),)))
    sink = _make_sink(tmp_path, "probe.db")
    for i, aid in enumerate(table):
        _seed(sink.engine, aid, f"src_{i}", f"2026-06-05T1{i}:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
        db.set_setting(session, db.KEY_MIN_ITEMS, "2")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    ext = json.loads(record.extensions_json)
    assert [e["id"] for e in ext["items"]] == ["a", "c"]
    assert ext["items"][0]["extra_sources"] and "按新闻价值分补足 2 条" in record.content


def test_soft_threshold_reserve_refills_after_cross_day_dedup(tmp_path, monkeypatch):
    """补足稿被跨天查重剔掉 → 备用稿顶上,正文仍达保底;被剔的那条不进附录(codex 复检 P2)。"""
    _patch_llm(monkeypatch, _fake_by_ids({"a": 5.6, "b": 5.5}, drops=("a",)))
    monkeypatch.setattr(db, "fetch_recent_brief_items", lambda *args, **kwargs: _recent_days())
    sink = _make_sink(tmp_path, "reserve.db")
    for i, aid in enumerate(["a", "b"]):
        _seed(sink.engine, aid, f"src_{i}", f"2026-06-05T1{i}:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
        db.set_setting(session, db.KEY_MIN_ITEMS, "1")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    ext = json.loads(record.extensions_json)
    assert [e["id"] for e in ext["items"]] == ["b"]
    assert "标题-a" not in record.content and "按新闻价值分补足 1 条" in record.content
    with Session(sink.engine) as session:
        run = session.exec(select(db.DailyBriefDedupRunRecord)).one()
        snapshot = json.loads(run.snapshot_json)
    actual = {row["id"]: row["action"] for row in snapshot["decisions"]}
    assert actual == {"a": "drop", "b": "keep"}
    index = json.loads(snapshot["raw_response"])["drop"][0]
    dropped = snapshot["today"][index]
    assert dropped["id"] == "a" and dropped["summary"] and dropped["title_cn"]
    assert snapshot["status"] == "ok"
    assert "【近期日报已收录条目" in snapshot["messages"][1]["content"]
    assert "snapshot" not in ext and "decisions" not in ext


def test_soft_threshold_appendix_capacity_counts_prior_appendix(tmp_path, monkeypatch):
    """同日重跑:附录空槽扣掉当日已有正文与已有附录,稀疏增量批不会一轮轮往附录里堆近线稿(codex 复检 P2)。"""
    _patch_llm(monkeypatch, _score_by_title({"h1": 8.5, "h2": 8.5, "n1": 5.5, "n2": 5.2, "n3": 5.5}))
    sink = _make_sink(tmp_path, "appendix-prior.db")
    for i, aid in enumerate(["h1", "n1", "n2"]):
        _seed(sink.engine, aid, f"src_{i}", f"2026-06-05T1{i}:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
        db.set_setting(session, db.KEY_MIN_ITEMS, "0")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06", top_n=3))
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    assert json.loads(record.extensions_json)["included_article_ids"] == ["h1", "n1", "n2"]
    for i, aid in enumerate(["h2", "n3"]):
        _seed(sink.engine, aid, f"src_late_{i}", f"2026-06-05T2{i}:00:00")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06", top_n=3))
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    ext = json.loads(record.extensions_json)
    assert sorted(e["id"] for e in ext["items"]) == ["h1", "h2"]
    assert "标题-n3" not in record.content
    assert sorted(ext["included_article_ids"]) == ["h1", "h2", "n1", "n2"]


def test_soft_threshold_backfill_disclosure_survives_same_day_rerun(tmp_path, monkeypatch):
    """早间批补进的近线稿在同日重跑合并后仍计入报头「按分补足」与 last_run(codex 四轮 P2)。
    近线稿 id 取 n5:夹具的编辑译名同 company 且只差数字串,数字相同会被机械预聚类当同一事件并掉。"""
    _patch_llm(monkeypatch, _score_by_title({"h1": 8.5, "n5": 5.5, "h2": 8.5}))
    sink = _make_sink(tmp_path, "disclosure.db")
    for i, aid in enumerate(["h1", "n5"]):
        _seed(sink.engine, aid, f"src_{i}", f"2026-06-05T1{i}:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
        db.set_setting(session, db.KEY_MIN_ITEMS, "2")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    _seed(sink.engine, "h2", "src_late", "2026-06-05T20:00:00")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    ext = json.loads(record.extensions_json)
    assert sorted(e["id"] for e in ext["items"]) == ["h1", "h2", "n5"]
    assert [e["backfilled"] for e in sorted(ext["items"], key=lambda e: e["id"])] == [False, False, True]
    assert "按新闻价值分补足 1 条" in record.content
    with Session(sink.engine) as session:
        assert db.get_json_setting(session, db.KEY_LAST_RUN, None)["threshold_backfilled"] == 1


def test_soft_threshold_floor_is_capped_by_top_n(tmp_path, monkeypatch):
    """min_items 大于 top_n 时按 top_n 钳制:正文 2 条(1 过线 + 1 补足),不承诺不可能的 8 条(codex 四轮 P2)。"""
    _patch_llm(monkeypatch, _score_by_title({"h1": 8.5, "n1": 5.6, "n2": 5.5, "n3": 5.4}))
    sink = _make_sink(tmp_path, "cap.db")
    for i, aid in enumerate(["h1", "n1", "n2", "n3"]):
        _seed(sink.engine, aid, f"src_{i}", f"2026-06-05T1{i}:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
        db.set_setting(session, db.KEY_MIN_ITEMS, "8")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06", top_n=2))
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    ext = json.loads(record.extensions_json)
    assert [e["id"] for e in ext["items"]] == ["h1", "n1"]
    assert "按新闻价值分补足 1 条" in record.content
    with Session(sink.engine) as session:
        last = db.get_json_setting(session, db.KEY_LAST_RUN, None)
        assert last["min_items"] == 2 and last["threshold_backfilled"] == 1


def test_soft_threshold_cursor_reset_regenerate_counts_prior_rows_once(tmp_path, monkeypatch):
    """游标重置后同日重生成:与早间正文同 id 的候选不重复入簇、早间附录被提级的条目不再占附录容量(codex 五轮 P2)。"""
    scores = {"h1": 8.5, "n5": 5.5, "n6": 5.4}
    _patch_llm(monkeypatch, _score_by_title(scores))
    sink = _make_sink(tmp_path, "cursor-reset.db")
    for i, aid in enumerate(["h1", "n5"]):
        _seed(sink.engine, aid, f"src_{i}", f"2026-06-05T1{i}:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
        db.set_setting(session, db.KEY_MIN_ITEMS, "0")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06", top_n=3))
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    assert json.loads(record.extensions_json)["included_article_ids"] == ["h1", "n5"]   # 正文 h1,附录 n5
    # 重置游标重生成:n5 重评过线提级进正文,新来的 n6 进近线带;附录容量 = 3 − 1(n5) − 1(h1) − 0(被提级不占)= 1
    scores["n5"] = 8.5
    _seed(sink.engine, "n6", "src_2", "2026-06-05T20:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06", top_n=3))
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    ext = json.loads(record.extensions_json)
    assert sorted(e["id"] for e in ext["items"]) == ["h1", "n5"]
    assert ext["included_article_ids"][2:] == ["n6"] and "标题-n6" in record.content
    assert [e["id"] for e in ext["items"]].count("h1") == 1


def test_soft_threshold_appendix_candidates_are_clustered_against_body(tmp_path, monkeypatch):
    """保底已满时近线稿仍陪跑进同事件聚类:与正文同事件的近线稿并入代表,不再以标题重复出现在附录(codex 七轮 P2)。"""
    _patch_llm(monkeypatch, _fake_by_ids({"h1": 8.5, "h2": 8.5, "n5": 5.5, "n6": 5.4}, clusters=(("h1", "n5"),)))
    sink = _make_sink(tmp_path, "appendix-cluster.db")
    for i, aid in enumerate(["h1", "h2", "n5", "n6"]):
        _seed(sink.engine, aid, f"src_{i}", f"2026-06-05T1{i}:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
        db.set_setting(session, db.KEY_MIN_ITEMS, "2")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06", top_n=4))
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    ext = json.loads(record.extensions_json)
    by_id = {e["id"]: e for e in ext["items"]}
    assert sorted(by_id) == ["h1", "h2"] and by_id["h1"]["extra_sources"]   # n5 并入 h1 的来源行
    assert "标题-n6" in record.content and "标题-n5" not in record.content
    assert sorted(ext["included_article_ids"]) == ["h1", "h2", "n6"]


def test_soft_threshold_appendix_capacity_counts_current_title_only(tmp_path, monkeypatch):
    """本批评分失败/无正文的仅标题条目也占附录容量:top_n=3、正文 1 + 失败 2 → 近线稿不再补进(codex 七轮 P2)。"""
    score_fn = _score_by_title({"h1": 8.5, "n5": 5.5})

    async def _fn(*, messages, config, **kwargs):
        if _is_scoring(messages) and "标题-bad" in messages[1].content:
            return "{not json"
        return await score_fn(messages=messages, config=config, **kwargs)

    _patch_llm(monkeypatch, _fn)
    sink = _make_sink(tmp_path, "appendix-current.db")
    for i, aid in enumerate(["h1", "bad1", "bad2", "n5"]):
        _seed(sink.engine, aid, f"src_{i}", f"2026-06-05T1{i}:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
        db.set_setting(session, db.KEY_MIN_ITEMS, "0")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06", top_n=3))
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    ext = json.loads(record.extensions_json)
    assert [e["id"] for e in ext["items"]] == ["h1"]
    assert sorted(ext["included_article_ids"]) == ["bad1", "bad2", "h1"]
    assert "标题-n5" not in record.content


def test_scored_item_round_trips_backfilled_and_merged_ids():
    """items 落库/重建保留补足标记与并入代表的条目 id(游标重置重生成与同日合并依赖)(codex 八轮 P2)。"""
    item = db.ScoredItem(candidate=db.BriefCandidate(
        id="a1", title="T", source_id="src", source_url="https://x/a1", content_type="rss_article",
        publish_date="2026-06-05", fetched_date="2026-06-05", has_content=True, body="b",
    ), score=5.5, backfilled=True, merged_ids=["a2", "a3"])
    stored = item.to_reduce_dict()
    assert stored["backfilled"] is True and stored["merged_ids"] == ["a2", "a3"]
    rebuilt = db._scored_item_from_stored(stored, "a1")
    assert rebuilt.backfilled is True and rebuilt.merged_ids == ["a2", "a3"]


def test_soft_threshold_backfill_flag_survives_representative_replacement(tmp_path, monkeypatch):
    """同日重跑:更高分的近线稿成为早间补足稿的代表 → 事件仍按「补足」计入报头与 last_run(codex 八轮 P2)。"""
    _patch_llm(monkeypatch, _fake_by_ids({"h1": 8.5, "n5": 5.5, "n7": 5.8}, clusters=(("n5", "n7"),)))
    sink = _make_sink(tmp_path, "rep-replace.db")
    for i, aid in enumerate(["h1", "n5"]):
        _seed(sink.engine, aid, f"src_{i}", f"2026-06-05T1{i}:00:00")
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, "2026-06-01T00:00:00")
        db.set_setting(session, db.KEY_MIN_ITEMS, "2")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    _seed(sink.engine, "n7", "src_late", "2026-06-05T20:00:00")
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date="2026-06-06"))
    record = asyncio.run(sink.get("daily_brief_2026-06-06"))
    ext = json.loads(record.extensions_json)
    by_id = {e["id"]: e for e in ext["items"]}
    assert sorted(by_id) == ["h1", "n7"] and by_id["n7"]["backfilled"] is True
    assert "n5" in by_id["n7"]["merged_ids"] and "按新闻价值分补足 1 条" in record.content
    with Session(sink.engine) as session:
        assert db.get_json_setting(session, db.KEY_LAST_RUN, None)["threshold_backfilled"] == 1


def test_daily_brief_min_items_default_and_clamp(tmp_path):
    sink = _make_sink(tmp_path, "minitems.db")
    with Session(sink.engine) as session:
        assert db.daily_brief_min_items(session) == db.DEFAULT_MIN_ITEMS
        db.set_setting(session, db.KEY_MIN_ITEMS, "3"); assert db.daily_brief_min_items(session) == 3
        db.set_setting(session, db.KEY_MIN_ITEMS, "999"); assert db.daily_brief_min_items(session) == db.TOP_N_MAX
        db.set_setting(session, db.KEY_MIN_ITEMS, "abc"); assert db.daily_brief_min_items(session) == db.DEFAULT_MIN_ITEMS
        db.set_setting(session, db.KEY_MIN_ITEMS, "0"); assert db.daily_brief_min_items(session) == 0


def test_deferred_candidates_survive_cursor_and_are_eventually_processed(tmp_path, monkeypatch):
    from models.db import DailyBriefCandidateRecord
    from sqlmodel import select
    _patch_llm(monkeypatch, _fake_chat_completion)
    sink = _make_sink(tmp_path)
    for i in range(5):
        _seed(sink.engine, f'queue-{i}', 'busy', f'2026-06-05T0{i}:00:00')
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, '2026-06-01T00:00:00')
    for expected_pending in [3, 1, 0]:
        result = asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED,
            report_date='2026-06-06', per_source_cap=2, max_total=2))
        assert result['status'] == 'success'
        with Session(sink.engine) as session:
            rows = session.exec(select(DailyBriefCandidateRecord)).all()
            assert sum(r.status == 'pending' for r in rows) == expected_pending
            assert db.read_cursor(session) == '2026-06-05T04:00:00'
    assert asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED,
        report_date='2026-06-06'))['status'] == 'empty'


def test_same_timestamp_late_arrival_is_not_lost_or_reprocessed(tmp_path, monkeypatch):
    _patch_llm(monkeypatch, _fake_chat_completion)
    sink = _make_sink(tmp_path)
    stamp = '2026-06-05T10:00:00'
    _seed(sink.engine, 'first', 'src', stamp)
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date='2026-06-06'))
    _seed(sink.engine, 'late', 'src', stamp)
    with Session(sink.engine) as session:
        candidates, _, _ = collect_candidates(session, cursor=db.read_cursor(session))
    assert [c.id for c in candidates] == ['late']


def test_brief_and_ledger_rollback_together_on_commit_failure(tmp_path, monkeypatch):
    import pytest
    from models.db import DailyBriefCandidateRecord
    from sqlmodel import select
    _patch_llm(monkeypatch, _fake_chat_completion)
    sink = _make_sink(tmp_path)
    _seed(sink.engine, 'item', 'src', '2026-06-05T10:00:00')
    def fail(*args, **kwargs): raise RuntimeError('commit failed')
    monkeypatch.setattr(db, '_stage_setting', fail)
    with pytest.raises(RuntimeError, match='commit failed'):
        asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date='2026-06-06'))
    assert asyncio.run(sink.get('daily_brief_2026-06-06')) is None
    with Session(sink.engine) as session:
        assert session.exec(select(DailyBriefCandidateRecord)).all() == []
        assert db.read_cursor(session) == ''
        assert session.exec(select(db.DailyBriefDedupRunRecord)).all() == []


def test_dedup_audit_failure_rolls_back_publication_and_can_retry(tmp_path, monkeypatch):
    import pytest

    _patch_llm(monkeypatch, _fake_chat_completion)
    sink = _make_sink(tmp_path)
    day = "2026-06-06"
    _seed(sink.engine, "audit-item", "src", day + "T08:00:00")
    with sink.engine.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER reject_audit BEFORE INSERT ON daily_brief_dedup_runs "
                             "BEGIN SELECT RAISE(ABORT,'audit write failed'); END")
    def generate(**kwargs):
        return asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date=day, **kwargs))

    generate(dry_run=True)
    with pytest.raises(RuntimeError, match="审计写入失败"):
        generate()
    assert asyncio.run(sink.get("daily_brief_" + day)) is None
    with Session(sink.engine) as session:
        assert db.read_cursor(session) == ""
        assert session.exec(select(db.DailyBriefCandidateRecord)).all() == []
        assert session.exec(select(db.DailyBriefDedupRunRecord)).all() == []
    with sink.engine.begin() as conn:
        conn.exec_driver_sql("DROP TRIGGER reject_audit")
    assert generate()["status"] == "success"
    _seed(sink.engine, "later-item", "src", day + "T09:00:00")
    assert generate()["status"] == "success"
    assert generate()["status"] == "empty"
    with Session(sink.engine) as session:
        runs = session.exec(select(db.DailyBriefDedupRunRecord).order_by(db.DailyBriefDedupRunRecord.id)).all()
        assert [r.report_date for r in runs] == [day, day]
        snapshots = [json.loads(r.snapshot_json) for r in runs]
        assert [s["decisions"][0]["id"] for s in snapshots] == ["audit-item", "later-item"]
        assert all(s["status"] == "no_history" for s in snapshots)


def test_deferred_queue_respects_changed_scope_and_cursor_reset(tmp_path, monkeypatch):
    _patch_llm(monkeypatch, _fake_chat_completion)
    sink = _make_sink(tmp_path)
    for i in range(3): _seed(sink.engine, f'pending-{i}', 'one', f'2026-06-05T0{i}:00:00')
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, '2026-06-01T00:00:00')
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date='2026-06-06', max_total=1))
    with Session(sink.engine) as session:
        cursor = db.read_cursor(session)
        assert collect_candidates(session, cursor=cursor, source_ids=['other'])[0] == []
        assert len(collect_candidates(session, cursor=cursor, source_ids=['one'])[0]) == 2
        db.set_setting(session, db.KEY_CURSOR, '')
        assert len(collect_candidates(session, cursor='')[0]) == 3


def test_concurrent_generation_guard_rejects_second_run(tmp_path):
    import pytest
    sink = _make_sink(tmp_path)
    with db._generation_guard(sink.engine):
        with pytest.raises(RuntimeError, match='正在生成'):
            with db._generation_guard(sink.engine): pass


def test_generation_refuses_stale_scope_commit(tmp_path, monkeypatch):
    import pytest
    _patch_llm(monkeypatch, _fake_chat_completion)
    sink = _make_sink(tmp_path)
    _seed(sink.engine, 'item', 'src', '2026-06-05T10:00:00')
    original = db.render_brief_markdown
    def change_scope(*args, **kwargs):
        with Session(sink.engine) as session:
            db.set_setting(session, db.KEY_SOURCE_IDS, '["other"]')
        return original(*args, **kwargs)
    monkeypatch.setattr(db, 'render_brief_markdown', change_scope)
    with pytest.raises(RuntimeError, match='生成期间已变更'):
        asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date='2026-06-06'))
    assert asyncio.run(sink.get('daily_brief_2026-06-06')) is None
    with Session(sink.engine) as session: assert db.read_cursor(session) == ''


def test_file_generation_guard_covers_independent_engines(tmp_path):
    import pytest
    from sqlmodel import create_engine
    sink = _make_sink(tmp_path)
    second = create_engine(str(sink.engine.url))
    with db._generation_guard(sink.engine):
        with pytest.raises(RuntimeError, match='正在生成'):
            with db._generation_guard(second): pass
    with db._generation_guard(second): pass
    second.dispose()


def test_default_candidate_budget_can_drain_daytime_media_volume(tmp_path):
    sink = _make_sink(tmp_path)
    for source, count in [('web_ithome_ai', 40), ('rss_hn_ai', 30), ('other', 30)]:
        for i in range(count):
            _seed(sink.engine, f'{source}-{i}', source, '2026-06-05T10:00:00')
    with Session(sink.engine) as session:
        candidates, _, scanned = collect_candidates(session, cursor='')
        assert len(candidates) == scanned == 100  # no perpetual 15/day bottleneck
        bounded, _, _ = collect_candidates(session, cursor='', max_total=80)
        assert len(bounded) == 80


def test_bootstrap_does_not_turn_archive_or_timestamp_ties_into_backlog(tmp_path, monkeypatch):
    from models.db import DailyBriefCandidateRecord
    from sqlmodel import select
    _patch_llm(monkeypatch, _fake_chat_completion)
    sink = _make_sink(tmp_path)
    for i in range(8):
        _seed(sink.engine, f'old-{i}', 'src', '2026-01-01T00:00:00')
    for i in range(5):
        _seed(sink.engine, f'tied-{i}', 'src', '2026-06-05T10:00:00')
    asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date='2026-06-06', max_total=3))
    with Session(sink.engine) as session:
        assert not session.exec(select(DailyBriefCandidateRecord).where(DailyBriefCandidateRecord.status == 'pending')).all()
        assert collect_candidates(session, cursor=db.read_cursor(session))[0] == []
    _seed(sink.engine, 'arrived-later', 'src', '2026-06-05T10:00:00')
    with Session(sink.engine) as session:
        assert [c.id for c in collect_candidates(session, cursor=db.read_cursor(session))[0]] == ['arrived-later']


def test_mixed_backlog_and_new_stories_share_batch_without_wasting_capacity(tmp_path):
    from models.db import DailyBriefCandidateRecord
    sink = _make_sink(tmp_path)
    for i in range(9): _seed(sink.engine, f'old-{i}', 'old-source', '2026-06-01T00:00:00')
    for i in range(9): _seed(sink.engine, f'new-{i}', 'new-source', '2026-06-05T00:00:00')
    with Session(sink.engine) as session:
        session.add_all([DailyBriefCandidateRecord(article_id=f'old-{i}', status='pending') for i in range(9)])
        session.commit()
        candidates, _, _ = collect_candidates(session, cursor='2026-06-04', max_total=6)
        assert sum(c.id.startswith('old-') for c in candidates) == 2
        assert sum(c.id.startswith('new-') for c in candidates) == 4
        old_only, _, _ = collect_candidates(session, cursor='2026-06-04', max_total=6, source_ids=['old-source'])
        assert len(old_only) == 6


def test_unchanged_settings_do_not_clear_ledger_or_cancel_generation(tmp_path, monkeypatch):
    _patch_llm(monkeypatch, _fake_chat_completion)
    sink = _make_sink(tmp_path)
    _seed(sink.engine, 'item', 'src', '2026-06-05T10:00:00')
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_SOURCE_IDS, '["src", "other"]')
    original = db.render_brief_markdown
    def save_same_scope(*args, **kwargs):
        with Session(sink.engine) as session:
            before = db.get_setting(session, db.KEY_SELECTION_REVISION)
            db.set_setting(session, db.KEY_SOURCE_IDS, '["other", "src", "src"]')
            assert db.get_setting(session, db.KEY_SELECTION_REVISION) == before
        return original(*args, **kwargs)
    monkeypatch.setattr(db, 'render_brief_markdown', save_same_scope)
    assert asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date='2026-06-06'))['status'] == 'success'
    with Session(sink.engine) as session:
        cursor = db.read_cursor(session)
        db.set_setting(session, db.KEY_CURSOR, cursor)
        assert collect_candidates(session, cursor=cursor)[0] == []


def test_deleting_older_brief_with_same_watermark_does_not_rewind(tmp_path, monkeypatch):
    import api.app as app_module
    from models.db import ArticleRecord
    sink = _make_sink(tmp_path)
    monkeypatch.setattr(app_module, 'db_sink', sink)
    _seed(sink.engine, 'older-report', db.DAILY_BRIEF_SOURCE_ID, '2026-06-05', content_type='daily_brief')
    _seed(sink.engine, 'newer-report', db.DAILY_BRIEF_SOURCE_ID, '2026-06-06', content_type='daily_brief')
    with Session(sink.engine) as session:
        db.set_setting(session, db.KEY_CURSOR, '2026-06-04')
        old = session.get(ArticleRecord, 'older-report')
        old.extensions_json = json.dumps({'cursor_before': '2026-06-01', 'cursor_after': '2026-06-04'})
        session.add(old); session.commit(); session.refresh(old)
        app_module._maybe_rewind_daily_brief_cursor(old)
        assert db.read_cursor(session) == '2026-06-04'


# ---------------- issue #366:事件层跨天去重与前序事件回溯 ----------------

def test_event_layer_cross_day_suppression_and_story_origin_link(tmp_path, monkeypatch):
    """历史日报已报道事件的迟到媒体稿(含近线补位与无正文附录)在选优前机械抑制,官方一手确认保留并标跟进;
    衍生新事件以新标题入选并在 Markdown 与 extensions.items 中携带 #dorami-event-<id> 前序事件链接,同日二跑往返不丢。"""
    import datetime as dt

    from models.db import ArticleRecord, EventMemberRecord, EventRecord

    _patch_llm(monkeypatch, _fake_chat_completion)
    sink = _make_sink(tmp_path, "story_brief.db")
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    today_date = now.astimezone(dt.timezone(dt.timedelta(hours=8))).date()
    past_date = today_date - dt.timedelta(days=10)
    today_str = today_date.isoformat()
    past_str = past_date.isoformat()
    past_iso = (now - dt.timedelta(days=10)).isoformat()
    today_iso = (now - dt.timedelta(hours=2)).isoformat()

    # 10 天前的起初发布事件(超过 LLM 3 日对照窗,仍在 60 天事件查重窗内)
    _seed(sink.engine, "orig_art", "src_orig", past_iso, publish_date=past_iso)
    _seed_persisted_analysis(sink.engine, "orig_art", score=9.2, genre="model_release")
    with Session(sink.engine) as session:
        e_root = EventRecord(
            status="closed", title="OpenAI 发布 GPT-6.3 Astra", title_source="llm",
            representative_article_id="orig_art", member_count=2, publisher_count=2,
            first_seen_at=past_iso, last_member_at=past_iso, created_at=past_iso, updated_at=past_iso,
        )
        session.add(e_root)
        session.flush()
        e_root_id = int(e_root.id)
        session.add(EventMemberRecord(
            event_id=e_root_id, article_id="orig_art", publisher_key="src_orig",
            report_at=past_iso, first_seen_at=past_iso, is_representative=True, created_at=past_iso,
        ))
        # 10 天前已发布的日报(历史快照无 event_id 键也能通过文章 ID 回查当前事件归属)
        session.add(ArticleRecord(
            id=f"daily_brief_{past_str}", title=f"日报{past_str}", content_type="daily_brief",
            source_id=db.DAILY_BRIEF_SOURCE_ID, source_url="", publish_date=past_str,
            fetched_date=past_iso, has_content=True, content="### 旧条目",
            extensions_json=json.dumps({"items": [{"id": "orig_art", "title_cn": "OpenAI 发布 GPT-6.3 Astra"}]}),
        ))
        session.commit()

    # 今日候选:
    # 1) 归入 e_root 的迟到媒体高分稿、近线稿、无正文稿 → 均应被机械抑制
    # 2) 归入 e_root 的官方一手稿(rss_openai_news) → 保留并注「官方一手确认」
    # 3) 衍生跟进新事件 e_follow → 以新标题入选并渲染 #dorami-event-<e_root_id>
    _seed(sink.engine, "media_rehash", "web_qbitai", today_iso, publish_date=today_iso)
    _seed_persisted_analysis(sink.engine, "media_rehash", score=8.8, genre="model_release")
    _seed(sink.engine, "near_rehash", "src_near", today_iso, publish_date=today_iso)
    _seed_persisted_analysis(sink.engine, "near_rehash", score=5.5, genre="industry_news")
    _seed(sink.engine, "bodyless_rehash", "src_bodyless", today_iso, publish_date=today_iso, has_content=False)
    _seed_persisted_analysis(sink.engine, "bodyless_rehash", score=8.0, genre="industry_news")
    _seed(sink.engine, "official_confirm", "rss_openai_news", today_iso, publish_date=today_iso)
    _seed_persisted_analysis(sink.engine, "official_confirm", score=8.2, genre="model_release")
    _seed(sink.engine, "deep_followup", "rss_simonwillison", today_iso, publish_date=today_iso)
    _seed_persisted_analysis(sink.engine, "deep_followup", score=8.6, genre="industry_news")

    with Session(sink.engine) as session:
        for aid in ("media_rehash", "near_rehash", "bodyless_rehash", "official_confirm"):
            session.add(EventMemberRecord(
                event_id=e_root_id, article_id=aid, publisher_key=aid,
                report_at=today_iso, first_seen_at=today_iso, created_at=today_iso,
            ))
        e_follow = EventRecord(
            status="open", title="GPT-6.3 Astra 3D 建模实测", title_source="representative",
            representative_article_id="deep_followup", member_count=1, publisher_count=1,
            follows_event_id=e_root_id, story_id=e_root_id,
            first_seen_at=today_iso, last_member_at=today_iso, created_at=today_iso, updated_at=today_iso,
        )
        session.add(e_follow)
        session.flush()
        e_follow_id = int(e_follow.id)
        session.add(EventMemberRecord(
            event_id=e_follow_id, article_id="deep_followup", publisher_key="rss_simon",
            report_at=today_iso, first_seen_at=today_iso, is_representative=True, created_at=today_iso,
        ))
        db.set_setting(session, db.KEY_CURSOR, (now - dt.timedelta(days=1)).isoformat())
        session.commit()

    result = asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date=today_str))
    assert result["status"] == "success"
    record = asyncio.run(sink.get(f"daily_brief_{today_str}"))
    ext = json.loads(record.extensions_json)
    items_by_id = {entry["id"]: entry for entry in ext["items"]}

    assert set(items_by_id) == {"deep_followup", "official_confirm"}
    assert {"media_rehash", "near_rehash", "bodyless_rehash"}.isdisjoint(set(ext["included_article_ids"]))
    assert items_by_id["official_confirm"]["followup_note"] == "官方一手确认"
    assert items_by_id["deep_followup"]["event_id"] == e_follow_id
    assert items_by_id["deep_followup"]["origin_event"]["event_id"] == e_root_id
    assert f"(#dorami-event-{e_root_id})" in record.content
    assert "前序事件：[" in record.content

    with Session(sink.engine) as session:
        last_run = db.get_json_setting(session, db.KEY_LAST_RUN)
    assert last_run["suppressed_reported_event"] == 3

    # 同日二跑:存储快照往返保留 origin_event 与 #dorami-event-<id> 渲染
    later_iso = (now - dt.timedelta(hours=1)).isoformat()
    _seed(sink.engine, "afternoon_news", "src_pm", later_iso, publish_date=later_iso)
    _seed_persisted_analysis(sink.engine, "afternoon_news", score=8.0, genre="industry_news")
    r2 = asyncio.run(generate_daily_brief(storage=sink, llm_config=CONFIGURED, report_date=today_str))
    assert r2["status"] == "success"
    record2 = asyncio.run(sink.get(f"daily_brief_{today_str}"))
    ext2 = json.loads(record2.extensions_json)
    items2 = {entry["id"]: entry for entry in ext2["items"]}
    assert set(items2) == {"deep_followup", "official_confirm", "afternoon_news"}
    assert items2["deep_followup"]["origin_event"]["event_id"] == e_root_id
    assert f"(#dorami-event-{e_root_id})" in record2.content

