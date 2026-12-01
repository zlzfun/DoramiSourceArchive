"""生成流程「GitHub Trending 精读」(issue #72):取材、挑选、落库、跳过与失败。

模型调用一律打桩(monkeypatch 本模块的 ``chat_completion``),不出网。守的事:

- 取材认的是「最新一条日榜有没有被写过」,不按日期对(日榜的 id 与日期按 UTC 记);
- 模型只给结构化条目,落库的正文由代码渲染;榜单里没有的仓库、缺说明的、重复的都不收;
- 跳过不是失败:没有榜单、没有新榜单、只看 AI 时榜单里没有 AI 仓库;
- 失败不落库,原因记进上次结果;
- 产出不回流:源行建出来就不送分析,条目进不了公共日报候选。
"""

import asyncio
import json
import os
import sys

import pytest
from sqlmodel import Session, select

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from config import LLMConfig  # noqa: E402
from llm.client import LLMError, LLMNotConfigured  # noqa: E402
from models.db import ArticleRecord, SourceConfigRecord  # noqa: E402
from services import trending_picks as tp  # noqa: E402

CONFIGURED = LLMConfig(base_url="https://api.example.com/v1", api_key="sk-test", model="test-model")
UNCONFIGURED = LLMConfig(base_url="", api_key="", model="")

ITEMS = [
    {"rank": 1, "repo": "acme/agent-kit", "url": "https://github.com/acme/agent-kit",
     "description": "Build agents fast", "language": "Python", "stars": 12345, "stars_today": "678 stars today"},
    {"rank": 2, "repo": "acme/tiny-llm", "url": "https://github.com/acme/tiny-llm",
     "description": "A small language model", "language": "Rust", "stars": 900, "stars_today": "120 stars today"},
    {"rank": 3, "repo": "tools/fastgrep", "url": "https://github.com/tools/fastgrep",
     "description": "grep, but faster", "language": "Go", "stars": 4000, "stars_today": "55 stars today"},
    {"rank": 4, "repo": "tools/dotfiles", "url": "https://github.com/tools/dotfiles",
     "description": "", "language": "", "stars": 10, "stars_today": ""},
]
GOOD = {"picks": [
    {"repo": "acme/agent-kit", "group": "ai", "summary": "搭智能体的工具包", "why": "今天涨得最快"},
    {"repo": "tools/fastgrep", "group": "tool", "summary": "更快的 grep", "why": "命令行常用"},
]}


def _sink(tmp_path, name="picks.db"):
    from storage.impl.db_storage import DatabaseStorage

    return DatabaseStorage(db_url=f"sqlite:///{tmp_path / name}")


def _ranking(engine, day="2026-11-26", *, items=ITEMS, fetched=None, extensions=None):
    """一条日榜记录,形状与 ``GitHubTrendingDailyFetcher`` 写的一致(id / 日期按 UTC 的那一天)。"""
    article_id = f"github_trending_daily_{day.replace('-', '')}"
    with Session(engine) as session:
        session.add(ArticleRecord(
            id=article_id, title=f"GitHub Trending 日榜 · {day}", content_type="github_trending",
            source_id="github_trending_daily", source_url="https://github.com/trending?since=daily",
            publish_date=f"{day}T23:10:00+00:00", fetched_date=fetched or f"{day}T23:10:05",
            has_content=True, content="榜单正文",
            extensions_json=json.dumps(
                extensions if extensions is not None else {"items_json": json.dumps(items), "repo_count": len(items)},
                ensure_ascii=False,
            ),
        ))
        session.commit()
    return article_id


@pytest.fixture
def llm(monkeypatch):
    """打桩模型与 README 出网调用:``llm.reply`` 是下一次模型回答,``llm.readmes`` 是模拟的首屏摘录。"""

    class Stub:
        reply = GOOD
        calls = []
        readmes = {}

    stub = Stub()
    stub.calls = []
    stub.readmes = {}

    async def fake_chat_completion(**kwargs):
        stub.calls.append(kwargs)
        if isinstance(stub.reply, Exception):
            raise stub.reply
        return stub.reply if isinstance(stub.reply, str) else json.dumps(stub.reply, ensure_ascii=False)

    async def fake_fetch_readme_excerpts(items, *, progress_cb=None):
        total = len(items)
        for idx, _ in enumerate(items, start=1):
            if progress_cb is not None:
                progress_cb(idx, total)
        return {k.lower(): v for k, v in stub.readmes.items()}

    monkeypatch.setattr(tp, "chat_completion", fake_chat_completion)
    monkeypatch.setattr(tp, "fetch_readme_excerpts", fake_fetch_readme_excerpts)
    return stub


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(tp, "_today", lambda: "2026-11-27")
    tp.set_progress("idle")


def _run(sink, **kwargs):
    kwargs.setdefault("llm_config", CONFIGURED)
    kwargs.setdefault("trigger", "scheduled")
    return asyncio.run(tp.generate(storage=sink, **kwargs))


def _periods(engine):
    with Session(engine) as session:
        return session.exec(
            select(ArticleRecord).where(ArticleRecord.source_id == tp.SOURCE_ID).order_by(ArticleRecord.publish_date)
        ).all()


def _last_run(engine):
    with Session(engine) as session:
        return tp.last_run(session)


# ── 正常一期 ──────────────────────────────────────────────────────────────────


def test_a_period_is_written_from_the_latest_ranking(tmp_path, llm):
    sink = _sink(tmp_path)
    _ranking(sink.engine, "2026-11-25")
    ranking_id = _ranking(sink.engine, "2026-11-26")           # 北京时间 11-27 早上采到的是这一条(UTC 还在 26 日)

    result = _run(sink, trigger="manual", triggered_by="admin")

    assert result == {
        "status": "success", "report_date": "2026-11-27", "article_id": "trending_picks_2026-11-27",
        "picks_count": 1, "repo_count": 4, "trigger": "manual",      # 缺省「只看 AI 相关」:模型标成工具的那一个不收
    }
    [period] = _periods(sink.engine)
    assert (period.id, period.source_id, period.content_type) == ("trending_picks_2026-11-27", tp.SOURCE_ID, "trending_picks")
    assert (period.title, period.publish_date, period.has_content) == ("GitHub Trending 精读 · 2026-11-27", "2026-11-27", True)
    extensions = json.loads(period.extensions_json)
    assert extensions["trending_article_id"] == ranking_id          # 用的是最新那条,不是「日期等于今天」的那条
    assert (extensions["picks_count"], extensions["repo_count"], extensions["report_date"]) == (1, 4, "2026-11-27")
    assert [item["repo"] for item in extensions["items"]] == ["acme/agent-kit"]
    assert "acme/agent-kit" in period.content and "### 榜单其余" in period.content
    first = extensions["items"][0]
    assert (first["group"], first["summary"], first["why"], first["stars"], first["language"]) == (
        "ai", "搭智能体的工具包", "今天涨得最快", 12345, "Python",
    )
    assert extensions["llm_model"] == CONFIGURED.for_aux().model and extensions["generated_at"]

    run = _last_run(sink.engine)
    assert (run["status"], run["article_id"], run["picks_count"], run["error_message"]) == (
        "success", "trending_picks_2026-11-27", 1, None,
    )
    assert tp.get_progress()["phase"] == "done"

    # 一次辅助档调用;用量记在 trending_picks 上,手动归触发的管理员
    [call] = llm.calls
    assert call["usage_meta"].purpose == "trending_picks" and call["usage_meta"].username == "admin"
    assert call["config"] == CONFIGURED.for_aux() and call["response_json"] is True
    board = json.loads(call["messages"][1].content)
    assert [row["repo"] for row in board] == [item["repo"] for item in ITEMS]
    assert set(board[0]) == {"rank", "repo", "description", "language", "stars", "stars_today"}
    assert "最多挑 6 个" in call["messages"][0].content and "只挑与 AI 相关的仓库" in call["messages"][0].content


def test_scheduled_usage_is_attributed_to_system(tmp_path, llm):
    sink = _sink(tmp_path)
    _ranking(sink.engine)
    _run(sink)
    assert llm.calls[0]["usage_meta"].username == "system"


def test_the_body_is_rendered_by_code_from_the_items():
    picks = tp.validate_picks(GOOD, ITEMS, pick_count=6, ai_only=False)
    body = tp.render_markdown(picks, ITEMS, ranking_title="GitHub Trending 日榜 · 2026-11-26")
    assert body == "\n\n".join([
        "> 取材自 GitHub Trending 日榜 · 2026-11-26（共 4 个仓库）",
        "### AI 相关",
        "#### 1. [acme/agent-kit](https://github.com/acme/agent-kit)\n⭐ 12,345（+678 today） · Python\n\n搭智能体的工具包\n\n**为什么值得看**：今天涨得最快",
        "### 开发工具与项目",
        "#### 1. [tools/fastgrep](https://github.com/tools/fastgrep)\n⭐ 4,000（+55 today） · Go\n\n更快的 grep\n\n**为什么值得看**：命令行常用",
        "### 榜单其余",
        "\n".join([
            "- **[acme/tiny-llm](https://github.com/acme/tiny-llm)**（+120 today · Rust） — A small language model",
            "- **[tools/dotfiles](https://github.com/tools/dotfiles)**",
        ]),
    ])

    # 带采集时刻与原链时,首行标本地采集时刻消除 UTC 跨日错位感
    dated_body = tp.render_markdown(
        picks,
        ITEMS,
        ranking_title="GitHub Trending 日榜 · 2026-11-26",
        ranking_url="https://github.com/trending?since=daily",
        fetched_at="2026-11-27T07:10:05",
    )
    assert dated_body.splitlines()[0] == (
        "> 取材自 [GitHub Trending 日榜](https://github.com/trending?since=daily)（2026-11-27 07:10 采集，共 4 个仓库）"
    )


# ── 模型的回答对到榜单上 ───────────────────────────────────────────────────────


def test_picks_outside_the_ranking_or_without_a_summary_are_dropped():
    payload = {"picks": [
        {"repo": "ACME/Agent-Kit", "group": "AI", "summary": "  大小写不同也认  ", "why": ""},
        {"repo": "ghost/not-on-the-board", "group": "ai", "summary": "编出来的", "why": "x"},
        {"repo": "acme/agent-kit", "group": "ai", "summary": "重复的一条", "why": "x"},
        {"repo": "acme/tiny-llm", "group": "ai", "summary": "", "why": "没有说明"},
        {"repo": "tools/fastgrep", "group": "whatever", "summary": "组名不认识就算工具", "why": "x" * 500},
        "不是对象",
    ]}
    picks = tp.validate_picks(payload, ITEMS, pick_count=6, ai_only=False)
    assert [(pick["repo"], pick["group"], pick["summary"]) for pick in picks] == [
        ("acme/agent-kit", "ai", "大小写不同也认"),
        ("tools/fastgrep", "tool", "组名不认识就算工具"),
    ]
    assert len(picks[1]["why"]) == 160                      # 跑飞的输出截断


@pytest.mark.parametrize("payload, message", [
    ({}, "没有 picks 列表"),
    ([], "没有 picks 列表"),
    ({"picks": "nope"}, "没有 picks 列表"),
    ({"picks": None}, "没有 picks 列表"),
    ({"picks": [{"repo": "ghost/a", "group": "ai", "summary": "榜外"}, {"repo": "ghost/b", "summary": "榜外"}]}, "都不在榜单里"),
    ({"picks": [{"repo": "acme/agent-kit", "group": "ai", "summary": ""}, {"repo": "acme/tiny-llm", "group": "ai"}]}, "都不在榜单里"),
    ({"picks": ["不是对象", 3]}, "都不在榜单里"),
])
@pytest.mark.parametrize("ai_only", [True, False])
def test_an_answer_that_is_not_in_shape_is_an_error_not_an_empty_pick(payload, message, ai_only):
    """答得不成样子是模型出错:不能当成「挑不出」——否则「只看 AI」时会被记成「榜单里没有 AI 相关的仓库」。"""
    with pytest.raises(LLMError, match=message):
        tp.validate_picks(payload, ITEMS, pick_count=6, ai_only=ai_only)


def test_an_empty_answer_in_shape_is_just_empty():
    assert tp.validate_picks({"picks": []}, ITEMS, pick_count=6, ai_only=True) == []
    assert tp.validate_picks({"picks": []}, ITEMS, pick_count=6, ai_only=False) == []
    # 对得上榜单、也写了说明,只是都不是 AI 一组:「只看 AI」时是合规的空,不是错
    tools = {"picks": [{"repo": "tools/fastgrep", "group": "tool", "summary": "工具"}, {"repo": "ghost/x", "summary": "榜外"}]}
    assert tp.validate_picks(tools, ITEMS, pick_count=6, ai_only=True) == []


def test_pick_count_caps_and_ai_only_keeps_the_ai_group():
    payload = {"picks": [
        {"repo": "tools/fastgrep", "group": "tool", "summary": "工具"},
        {"repo": "acme/agent-kit", "group": "ai", "summary": "智能体"},
        {"repo": "acme/tiny-llm", "group": "ai", "summary": "小模型"},
    ]}
    assert [p["repo"] for p in tp.validate_picks(payload, ITEMS, pick_count=2, ai_only=False)] == ["tools/fastgrep", "acme/agent-kit"]
    assert [p["repo"] for p in tp.validate_picks(payload, ITEMS, pick_count=6, ai_only=True)] == ["acme/agent-kit", "acme/tiny-llm"]


def test_knobs_reach_the_prompt(tmp_path, llm):
    sink = _sink(tmp_path)
    _ranking(sink.engine)
    with Session(sink.engine) as session:
        tp.write_config(session, {"pick_count": 3, "ai_only": False})
    _run(sink)
    system = llm.calls[0]["messages"][0].content
    assert "最多挑 3 个" in system and "只挑与 AI 相关的仓库" not in system and "其余有分量的开发工具" in system


# ── 跳过:不是失败 ─────────────────────────────────────────────────────────────


def test_no_ranking_at_all_is_a_skip(tmp_path, llm):
    sink = _sink(tmp_path)
    result = _run(sink)
    assert (result["status"], result["reason"]) == ("skipped", tp.SKIP_NO_TRENDING)
    assert llm.calls == [] and _periods(sink.engine) == []
    assert _last_run(sink.engine)["status"] == "skipped" and tp.get_progress()["phase"] == "skipped"


def test_the_same_ranking_is_not_written_twice_by_the_schedule(tmp_path, llm):
    sink = _sink(tmp_path)
    _ranking(sink.engine)
    assert _run(sink)["status"] == "success"
    again = _run(sink)
    assert (again["status"], again["reason"]) == ("skipped", tp.SKIP_NO_NEW_TRENDING)
    assert len(llm.calls) == 1 and len(_periods(sink.engine)) == 1
    assert _last_run(sink.engine) | {"started_at": "", "ended_at": ""} == {
        "status": "skipped", "reason": "没有新榜单", "started_at": "", "ended_at": "",
        "report_date": "2026-11-27", "article_id": None, "error_message": None,
    }


def test_manual_rerun_rewrites_todays_period_but_not_an_older_one(tmp_path, llm, monkeypatch):
    sink = _sink(tmp_path)
    _ranking(sink.engine)
    assert _run(sink)["status"] == "success"

    # 今天这一期用的就是这条榜单:手动再点一次是重写(改了旋钮想重出一版),仍只有一期
    llm.reply = {"picks": [{"repo": "acme/tiny-llm", "group": "ai", "summary": "换了一个"}]}
    assert _run(sink, trigger="manual")["status"] == "success"
    [period] = _periods(sink.engine)
    assert [item["repo"] for item in json.loads(period.extensions_json)["items"]] == ["acme/tiny-llm"]

    # 到了第二天,榜单还是那一条:手动也不再写——否则同一条榜单会落成两期
    monkeypatch.setattr(tp, "_today", lambda: "2026-11-28")
    late = _run(sink, trigger="manual")
    assert (late["status"], late["reason"]) == ("skipped", tp.SKIP_NO_NEW_TRENDING)
    assert len(_periods(sink.engine)) == 1 and len(llm.calls) == 2

    # 新榜单到了:照常出新的一期
    _ranking(sink.engine, "2026-11-27")
    llm.reply = GOOD
    assert _run(sink)["article_id"] == "trending_picks_2026-11-28"
    assert [row.id for row in _periods(sink.engine)] == ["trending_picks_2026-11-27", "trending_picks_2026-11-28"]


def test_ai_only_with_no_ai_repo_is_a_skip_but_an_empty_answer_otherwise_fails(tmp_path, llm):
    sink = _sink(tmp_path)
    _ranking(sink.engine)
    llm.reply = {"picks": []}
    result = _run(sink)
    assert (result["status"], result["reason"]) == ("skipped", tp.SKIP_NO_AI_REPOS)
    assert _periods(sink.engine) == []

    with Session(sink.engine) as session:
        tp.write_config(session, {"ai_only": False})
    with pytest.raises(LLMError, match="没有挑出任何仓库"):
        _run(sink)
    assert _periods(sink.engine) == [] and _last_run(sink.engine)["status"] == "failed"


@pytest.mark.parametrize("reply", [
    {},
    {"picks": "not a list"},
    {"picks": [{"repo": "ghost/not-on-the-board", "group": "ai", "summary": "编出来的"}]},
    {"picks": [{"repo": "acme/agent-kit", "group": "ai", "summary": ""}]},
])
def test_a_malformed_answer_fails_even_with_ai_only(tmp_path, llm, reply):
    """缺省「只看 AI」:模型答得不成样子记失败,不记成「榜单里没有 AI 相关的仓库」(检视 R1 第 4 条)。"""
    sink = _sink(tmp_path)
    _ranking(sink.engine)
    llm.reply = reply
    with pytest.raises(LLMError):
        _run(sink)
    run = _last_run(sink.engine)
    assert run["status"] == "failed" and run["error_message"] and tp.SKIP_NO_AI_REPOS not in run["error_message"]
    assert _periods(sink.engine) == []


def test_ai_only_with_only_tool_picks_is_a_skip(tmp_path, llm):
    sink = _sink(tmp_path)
    _ranking(sink.engine)
    llm.reply = {"picks": [{"repo": "tools/fastgrep", "group": "tool", "summary": "更快的 grep", "why": "x"}]}
    result = _run(sink)
    assert (result["status"], result["reason"]) == ("skipped", tp.SKIP_NO_AI_REPOS)


# ── 失败:不落库,原因记下来 ────────────────────────────────────────────────────


@pytest.mark.parametrize("reply, message", [
    ("", "模型返回为空"),
    ("   ", "模型返回为空"),
    (LLMError("上游 502"), "上游 502"),
    ("这不是 JSON", "未找到完整 JSON 对象"),
])
def test_a_failed_call_writes_nothing_and_records_why(tmp_path, llm, reply, message):
    sink = _sink(tmp_path)
    _ranking(sink.engine)
    llm.reply = reply
    with pytest.raises(LLMError, match=message):
        _run(sink)
    assert _periods(sink.engine) == []
    run = _last_run(sink.engine)
    assert run["status"] == "failed" and run["error_message"] and run["article_id"] is None
    assert tp.get_progress()["phase"] == "error"
    # 失败不占住锁:下一次照常能跑
    llm.reply = GOOD
    assert _run(sink)["status"] == "success"


def test_unconfigured_model_fails_before_any_call(tmp_path, llm):
    sink = _sink(tmp_path)
    _ranking(sink.engine)
    with pytest.raises(LLMNotConfigured):
        _run(sink, llm_config=UNCONFIGURED)
    assert llm.calls == [] and _last_run(sink.engine)["status"] == "failed"


def test_no_new_ranking_is_reported_even_when_the_model_is_not_configured(tmp_path, llm):
    """跳过的判断在前:没有可取的素材时不必先配好模型。"""
    sink = _sink(tmp_path)
    assert _run(sink, llm_config=UNCONFIGURED)["status"] == "skipped"


@pytest.mark.parametrize("extensions", [{}, {"items_json": "不是 JSON"}, {"items_json": "[]"}, {"items_json": json.dumps([{"rank": 1}])}])
def test_a_ranking_without_usable_items_fails(tmp_path, llm, extensions):
    sink = _sink(tmp_path)
    _ranking(sink.engine, extensions=extensions)
    with pytest.raises(RuntimeError, match="没有可用的条目"):
        _run(sink)
    assert llm.calls == [] and _periods(sink.engine) == []


def test_only_one_run_at_a_time(tmp_path, llm):
    sink = _sink(tmp_path)
    _ranking(sink.engine)
    assert tp._LOCK.acquire(blocking=False)
    try:
        with pytest.raises(RuntimeError, match="正在生成"):
            _run(sink)
    finally:
        tp._LOCK.release()
    assert _last_run(sink.engine) is None           # 没抢到锁的那一次不改上次结果


# ── 配置 ──────────────────────────────────────────────────────────────────────


def test_config_defaults_and_validation(tmp_path):
    sink = _sink(tmp_path)
    with Session(sink.engine) as session:
        assert tp.is_enabled(session) is False              # 新流程缺省关
        assert tp.cron(session) == "30 9 * * *"
        assert tp.read_config(session) == {"pick_count": 6, "ai_only": True}
        tp.write_config(session, {"pick_count": 10})
        assert tp.read_config(session) == {"pick_count": 10, "ai_only": True}
        tp.write_config(session, {"ai_only": False})
        assert tp.read_config(session) == {"pick_count": 10, "ai_only": False}
        for bad, message in [
            ({"pick_count": 0}, "1–10"), ({"pick_count": 11}, "1–10"), ({"pick_count": "6"}, "1–10"),
            ({"pick_count": True}, "1–10"), ({"pick_count": 2.5}, "1–10"),
            ({"ai_only": 1}, "开或关"), ({"top_n": 5}, "未知的配置项"),
        ]:
            with pytest.raises(ValueError, match=message):
                tp.write_config(session, bad)
        with pytest.raises(ValueError, match="必须是对象"):
            tp.validate_config([1])
        assert tp.read_config(session) == {"pick_count": 10, "ai_only": False}


def test_a_corrupt_stored_config_falls_back_to_defaults(tmp_path):
    from services import daily_brief as kv

    sink = _sink(tmp_path)
    with Session(sink.engine) as session:
        kv.set_setting(session, tp.KEY_CONFIG, json.dumps({"pick_count": "many", "ai_only": 0}))
        assert tp.read_config(session) == {"pick_count": 6, "ai_only": False}
        kv.set_setting(session, tp.KEY_CONFIG, json.dumps({"pick_count": 99}))
        assert tp.read_config(session)["pick_count"] == 10
        kv.set_setting(session, tp.KEY_CONFIG, "[1, 2]")
        assert tp.read_config(session) == {"pick_count": 6, "ai_only": True}


# ── 不回流 ────────────────────────────────────────────────────────────────────


def test_the_period_is_not_analysed_and_never_becomes_brief_material(tmp_path, llm):
    from services import article_analysis
    from services.daily_brief import collect_candidates

    sink = _sink(tmp_path)
    _ranking(sink.engine)
    _run(sink)
    with Session(sink.engine) as session:
        row = session.get(SourceConfigRecord, tp.SOURCE_ID)
        # 落库时同一事务里建了系统源那一行;目录条目 analysis = false,所以建出来就不送分析
        assert (row.origin, row.ai_analysis_enabled, row.name) == ("system", False, "GitHub Trending 精读")
        assert article_analysis.source_allows_analysis(session, tp.SOURCE_ID) is False
        candidates, _seen, _scanned = collect_candidates(session, cursor="")
        assert "trending_picks_2026-11-27" not in {candidate.id for candidate in candidates}
        assert tp.has_new_ranking(session) is False


def _content(body="正文", title="GitHub Trending 精读 · 2026-11-27"):
    from models.content import TrendingPicksContent

    content = TrendingPicksContent(
        id="trending_picks_2026-11-27", title=title, source_url="", publish_date="2026-11-27",
        content=body, has_content=True, report_date="2026-11-27", items=[], picks_count=0, repo_count=0,
        trending_article_id="github_trending_daily_20261126", llm_model="m", generated_at="2026-11-27T09:30:00",
    )
    content.source_id = tp.SOURCE_ID
    return content


def test_persisting_a_period_refuses_an_empty_body_and_overwrites_the_same_id(tmp_path, monkeypatch):
    from services import generated_content, sync_consumer_policy

    sink = _sink(tmp_path)
    with Session(sink.engine) as session:
        # 空正文不写:写进去读者看到的是「暂无正文」,而运行记录是成功
        for body in ("", "   \n"):
            with pytest.raises(RuntimeError, match="正文为空"):
                generated_content.persist_generated_article(session, _content(body))
        assert session.get(ArticleRecord, "trending_picks_2026-11-27") is None
        assert session.get(SourceConfigRecord, tp.SOURCE_ID) is None          # 连源行也没有顺手建出来

        generated_content.persist_generated_article(session, _content("第一版"))
        session.commit()
        generated_content.persist_generated_article(session, _content("第二版", title="改过的标题"))
        session.commit()
        row = session.get(ArticleRecord, "trending_picks_2026-11-27")
        assert (row.content, row.title, row.has_content, row.content_type) == ("第二版", "改过的标题", True, "trending_picks")
        assert len(_periods(sink.engine)) == 1

        # 节点规则不许本机写这个源时不写(与公共日报的落库同一道检查)
        seen = []
        monkeypatch.setattr(sync_consumer_policy, "local_source_operation_allowed",
                            lambda _session, source_id, *, operation: seen.append((source_id, operation)) or False)
        with pytest.raises(RuntimeError, match="不允许写入"):
            generated_content.persist_generated_article(session, _content("第三版"))
        assert seen == [(tp.SOURCE_ID, "collection")]
        session.rollback()
        assert session.get(ArticleRecord, "trending_picks_2026-11-27").content == "第二版"


def _upstream_period(engine, day, ranking_id, body="上游的正文"):
    """一条从上游同步来的精读:带着上游的版本印记(``analysis_authority_id``)。"""
    with Session(engine) as session:
        session.add(ArticleRecord(
            id=f"trending_picks_{day}", title=f"GitHub Trending 精读 · {day}", content_type="trending_picks",
            source_id=tp.SOURCE_ID, source_url="", publish_date=day, fetched_date=f"{day}T09:30:00",
            archive_updated_at=f"{day}T09:30:00", analysis_authority_id="upstream-node", has_content=True,
            content=body, extensions_json=json.dumps({"trending_article_id": ranking_id, "picks_count": 6, "repo_count": 25}),
        ))
        session.commit()


@pytest.mark.parametrize("trigger", ["scheduled", "manual"])
def test_a_period_synced_from_upstream_is_never_rewritten(tmp_path, llm, trigger):
    """接了上游的节点:今天这一期是同步来的,本机不重写(检视 R1 第 2 条)。

    同步来的行带上游印记,本机改它的正文时修订号不会推进——改动对同步流不可见,上游重放又会盖回去。
    """
    from services import generated_content

    sink = _sink(tmp_path)
    _ranking(sink.engine)
    _upstream_period(sink.engine, "2026-11-27", "github_trending_daily_20261126")

    result = _run(sink, trigger=trigger, triggered_by="admin")
    assert (result["status"], result["reason"]) == ("skipped", tp.SKIP_UPSTREAM_PERIOD)
    assert llm.calls == []                                                  # 没有白花一次模型调用
    with Session(sink.engine) as session:
        row = session.get(ArticleRecord, "trending_picks_2026-11-27")
        assert (row.content, row.archive_updated_at, row.analysis_authority_id) == (
            "上游的正文", "2026-11-27T09:30:00", "upstream-node")
        # 落库函数自己也拦(兜底:任何流程都不许盖掉上游的版本)
        with pytest.raises(RuntimeError, match="上游同步"):
            generated_content.persist_generated_article(session, _content("本机写的"))
        session.rollback()
        assert session.get(ArticleRecord, "trending_picks_2026-11-27").content == "上游的正文"


def test_a_takeover_by_sync_between_the_check_and_the_write_is_caught(tmp_path, monkeypatch):
    """同步导入在别的线程里跑:本机「看过这一行是自己的」之后、写下去之前,它可能刚好接管这一行。
    落库先取写锁、取到之后重新读,所以看得到接管(检视 R2)。这里把接管安排在取锁的那一刻之前。"""
    from services import archive_sync_v2, generated_content

    sink = _sink(tmp_path)
    with Session(sink.engine) as session:
        generated_content.persist_generated_article(session, _content("本机的第一版"))
        session.commit()

    real_gate = archive_sync_v2.acquire_write_gate
    gates = []

    def takeover_then_gate(session):
        if not gates:                                       # 只在本机这次落库时插一脚
            with Session(sink.engine) as other:
                row = other.get(ArticleRecord, "trending_picks_2026-11-27")
                row.analysis_authority_id, row.content = "upstream-node", "上游接管后的正文"
                row.archive_updated_at = "2026-11-27T10:00:00"
                other.add(row)
                other.commit()
        gates.append(session)
        real_gate(session)

    monkeypatch.setattr(archive_sync_v2, "acquire_write_gate", takeover_then_gate)
    with Session(sink.engine) as session:
        stale = session.get(ArticleRecord, "trending_picks_2026-11-27")     # 这个会话早先读过:还是本机的样子
        assert not (stale.analysis_authority_id or "")
        with pytest.raises(RuntimeError, match="上游同步"):
            generated_content.persist_generated_article(session, _content("本机的第二版"))
        session.rollback()
    assert len(gates) == 1
    with Session(sink.engine) as session:
        row = session.get(ArticleRecord, "trending_picks_2026-11-27")
        assert (row.content, row.analysis_authority_id, row.archive_updated_at) == (
            "上游接管后的正文", "upstream-node", "2026-11-27T10:00:00")


def test_persisting_takes_the_write_gate_before_reading_the_existing_row(tmp_path, monkeypatch):
    from sqlalchemy import event

    from services import archive_sync_v2, generated_content

    sink = _sink(tmp_path)
    order = []
    real_gate = archive_sync_v2.acquire_write_gate
    monkeypatch.setattr(archive_sync_v2, "acquire_write_gate", lambda session: (order.append("gate"), real_gate(session))[1])

    def _capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT") and "FROM articles" in statement:
            order.append("read")

    event.listen(sink.engine, "before_cursor_execute", _capture)
    try:
        with Session(sink.engine) as session:
            generated_content.persist_generated_article(session, _content("第一版"))
            session.commit()
    finally:
        event.remove(sink.engine, "before_cursor_execute", _capture)
    assert order and order[0] == "gate" and "read" in order


def test_an_upstream_period_of_another_day_does_not_block_today(tmp_path, llm):
    sink = _sink(tmp_path)
    _ranking(sink.engine, "2026-11-25")
    _upstream_period(sink.engine, "2026-11-26", "github_trending_daily_20261125")
    _ranking(sink.engine, "2026-11-26")                                     # 新的一条日榜,还没有被写过
    result = _run(sink)
    assert result["status"] == "success" and result["article_id"] == "trending_picks_2026-11-27"
    with Session(sink.engine) as session:
        assert session.get(ArticleRecord, "trending_picks_2026-11-26").content == "上游的正文"
        assert not (session.get(ArticleRecord, "trending_picks_2026-11-27").analysis_authority_id or "")


def test_has_new_ranking(tmp_path, llm):
    sink = _sink(tmp_path)
    with Session(sink.engine) as session:
        assert tp.has_new_ranking(session) is False             # 一条日榜都没有
    _ranking(sink.engine)
    with Session(sink.engine) as session:
        assert tp.has_new_ranking(session) is True


# ── issue #356:时效守卫、README 首屏补抓与长描述保真 ───────────────────────────


@pytest.mark.parametrize("trigger", ["scheduled", "manual"])
def test_a_stale_ranking_is_skipped_and_never_published_as_today(tmp_path, llm, monkeypatch, trigger):
    from datetime import datetime, timedelta

    real_now = datetime.now().replace(microsecond=0)
    monkeypatch.setattr(tp, "_today", lambda: real_now.strftime("%Y-%m-%d"))
    stale_time = (real_now - timedelta(hours=tp.MAX_RANKING_AGE_HOURS + 2)).isoformat()

    sink = _sink(tmp_path)
    _ranking(sink.engine, "2026-07-23", fetched=stale_time)
    with Session(sink.engine) as session:
        assert tp.has_new_ranking(session, now=real_now) is False

    result = _run(sink, trigger=trigger, triggered_by="admin")
    assert (result["status"], result["reason"]) == ("skipped", tp.SKIP_STALE_TRENDING)
    assert llm.calls == [] and _periods(sink.engine) == []
    assert _last_run(sink.engine)["reason"] == tp.SKIP_STALE_TRENDING


def test_a_ranking_within_freshness_window_is_accepted(tmp_path, llm, monkeypatch):
    from datetime import datetime, timedelta

    real_now = datetime.now().replace(microsecond=0)
    monkeypatch.setattr(tp, "_today", lambda: real_now.strftime("%Y-%m-%d"))
    fresh_time = (real_now - timedelta(hours=tp.MAX_RANKING_AGE_HOURS - 2)).isoformat()

    sink = _sink(tmp_path)
    _ranking(sink.engine, real_now.strftime("%Y-%m-%d"), fetched=fresh_time)
    with Session(sink.engine) as session:
        assert tp.has_new_ranking(session, now=real_now) is True
    assert _run(sink)["status"] == "success"


def test_long_original_description_is_not_chopped_at_160_chars():
    long_desc = (
        "A Claude Code skill bundle for bug hunting and external red-team work - 85 skills, "
        "16 slash commands, 681 disclosed-report patterns curated across 24 core vulnerability classes, "
        "plus enterprise identity and infrastructure attack matrices."
    )
    assert len(long_desc) > 220
    items = [{**ITEMS[0], "description": long_desc}]
    picks = tp.validate_picks(GOOD, items, pick_count=6, ai_only=True)
    assert picks[0]["description"] == long_desc

    # 超过 500 字的超长原述按英文词边界收尾并附省略号,不切出半截单词
    huge = ("word " * 130).strip()
    picks_huge = tp.validate_picks(GOOD, [{**ITEMS[0], "description": huge}], pick_count=6, ai_only=True)
    assert len(picks_huge[0]["description"]) <= tp._DESCRIPTION_LIMIT + 1
    assert picks_huge[0]["description"].endswith("word…")


def test_readme_excerpts_flow_into_prompt_when_available(tmp_path, llm):
    sink = _sink(tmp_path)
    _ranking(sink.engine)
    llm.readmes = {"acme/agent-kit": "原生支持 MCP 工具编排与本地沙箱执行"}
    _run(sink)
    board = json.loads(llm.calls[0]["messages"][1].content)
    by_repo = {row["repo"]: row for row in board}
    assert by_repo["acme/agent-kit"]["readme"] == "原生支持 MCP 工具编排与本地沙箱执行"
    assert "readme" not in by_repo["acme/tiny-llm"]
    system = llm.calls[0]["messages"][0].content
    assert "严禁重复抄写星数与语言" in system


def test_clean_readme_excerpt_strips_badges_code_nav_and_entities():
    raw = """
    <!-- banner -->
    <div align="center"><img src="logo.png" /></div>
    [![CI](https://img.shields.io/badge/ci-passing-green)](https://example.com)
    English | 简体中文 | Discord | Docs
    # Agent Kit
    &nbsp; Build **production** agents with [MCP tools](https://modelcontextprotocol.io).
    ```bash
    pip install agent-kit
    ```
    Supports local sandboxes and deterministic replay.
    """
    cleaned = tp.clean_readme_excerpt(raw)
    assert "shields.io" not in cleaned and "pip install" not in cleaned and "&nbsp;" not in cleaned
    assert "简体中文 | Discord" not in cleaned
    assert "Build production agents with MCP tools." in cleaned
    assert "Supports local sandboxes and deterministic replay." in cleaned


def test_fetch_readme_excerpts_falls_back_and_fails_open(monkeypatch):
    import httpx

    seen_urls = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_urls.append(url)
        if url == "https://raw.githubusercontent.com/acme/agent-kit/HEAD/README.md":
            return httpx.Response(200, text="# Agent Kit\nFast agent framework for CLI workflows.")
        if url == "https://raw.githubusercontent.com/acme/lower-readme/HEAD/README.md":
            return httpx.Response(404)
        if url == "https://raw.githubusercontent.com/acme/lower-readme/HEAD/readme.md":
            return httpx.Response(200, text="Lowercase readme content for testing.")
        if url.startswith("https://raw.githubusercontent.com/acme/rst-repo/"):
            return httpx.Response(404)
        if url == "https://github.com/acme/rst-repo":
            return httpx.Response(
                200,
                text='<html><body><article class="markdown-body"><p>Rendered from HTML fallback.</p></article></body></html>',
            )
        if "broken/net" in url:
            raise httpx.ConnectError("network down", request=request)
        return httpx.Response(500)

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        tp.httpx,
        "AsyncClient",
        lambda **kw: real_async_client(transport=httpx.MockTransport(handler), **{k: v for k, v in kw.items() if k != "transport"}),
    )

    progress_steps = []
    board_items = [
        {"repo": "acme/agent-kit"},
        {"repo": "acme/lower-readme"},
        {"repo": "acme/rst-repo"},
        {"repo": "broken/net"},
        {"repo": "acme/.."},
        {"repo": "./acme"},
        {"repo": "bad/../traversal"},
        {"repo": "not-a-repo"},
    ]
    out = asyncio.run(
        tp.fetch_readme_excerpts(board_items, progress_cb=lambda d, t: progress_steps.append((d, t)))
    )
    assert "Agent Kit" in out["acme/agent-kit"]
    assert "Lowercase readme content" in out["acme/lower-readme"]
    assert out["acme/rst-repo"] == "Rendered from HTML fallback."
    assert out["broken/net"] == ""
    assert not any(
        bad in u for u in seen_urls for bad in ("acme/..", "/./acme", "traversal", "not-a-repo")
    )
    assert len(progress_steps) == 4 and progress_steps[-1] == (4, 4)


def test_read_bounded_bytes_enforces_exact_cap_on_large_chunks_and_gzip_streams():
    import gzip
    import httpx

    # 1) 单块 1 MiB 内存响应,上限取非 8192 整数倍(10,000):末块必须按 remaining 精确切片
    huge_single = httpx.Response(200, content=b"A" * (1024 * 1024))
    got_single = asyncio.run(tp._read_bounded_bytes(huge_single, 10_000))
    assert len(got_single) == 10_000 and got_single == b"A" * 10_000

    # 2) 多块跨边界流式响应(非 8192 整数倍上限)
    class MultiChunkStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"B" * 6000
            yield b"C" * 6000
            yield b"D" * 6000

    multi_resp = httpx.Response(200, stream=MultiChunkStream())
    got_multi = asyncio.run(tp._read_bounded_bytes(multi_resp, 10_000))
    assert len(got_multi) == 10_000 and got_multi == (b"B" * 6000 + b"C" * 4000)

    # 3) 高倍压缩 gzip 流(解压后 2 MiB):按剩余预算在 zlib 层截断
    compressed = gzip.compress(b"Z" * (2 * 1024 * 1024))

    class GzipStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield compressed

    gzip_resp = httpx.Response(200, headers={"content-encoding": "gzip"}, stream=GzipStream())
    got_gzip = asyncio.run(tp._read_bounded_bytes(gzip_resp, 10_000))
    assert len(got_gzip) == 10_000 and got_gzip == b"Z" * 10_000

    # 4) deflate 兼容 RFC 1950(zlib 包装)与 raw deflate 两种流并同样按剩余预算截断(Codex R2)
    import zlib

    zlib_wrapped = zlib.compress(b"W" * 50_000)
    raw_deflate_comp = zlib.compressobj(zlib.Z_DEFAULT_COMPRESSION, zlib.DEFLATED, -zlib.MAX_WBITS)
    raw_deflate = raw_deflate_comp.compress(b"R" * 50_000) + raw_deflate_comp.flush()

    for payload, expected_byte in ((zlib_wrapped, b"W"), (raw_deflate, b"R")):
        class DeflateStream(httpx.AsyncByteStream):
            def __init__(self, data: bytes):
                self._data = data

            async def __aiter__(self):
                yield self._data

        deflate_resp = httpx.Response(200, headers={"content-encoding": "deflate"}, stream=DeflateStream(payload))
        got_def = asyncio.run(tp._read_bounded_bytes(deflate_resp, 9_000))
        assert len(got_def) == 9_000 and got_def == expected_byte * 9_000


def test_fetch_readme_excerpts_enforces_per_repo_total_timeout_and_host_allowlist(monkeypatch):
    import httpx

    monkeypatch.setattr(tp, "_README_TIMEOUT_SECONDS", 0.05)
    slow_cancelled = False

    class TrickleStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal slow_cancelled
            yield b"# Slow Repo\n"
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                slow_cancelled = True
                raise

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.host == "evil.example.com":
            return httpx.Response(200, text="# Evil\nEvil host content must be ignored.")
        if "acme/fast" in url:
            return httpx.Response(200, text="# Fast Repo\nImmediate README content.")
        if "acme/redirect-evil" in url:
            return httpx.Response(302, headers={"location": "https://evil.example.com/README.md"})
        if "acme/slow" in url:
            return httpx.Response(200, stream=TrickleStream())
        return httpx.Response(404)

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        tp.httpx,
        "AsyncClient",
        lambda **kw: real_async_client(
            transport=httpx.MockTransport(handler),
            **{k: v for k, v in kw.items() if k != "transport"},
        ),
    )

    async def _exercise():
        return await asyncio.wait_for(
            tp.fetch_readme_excerpts([
                {"repo": "acme/fast"},
                {"repo": "acme/redirect-evil"},
                {"repo": "acme/slow"},
            ]),
            timeout=1.5,
        )

    out = asyncio.run(_exercise())
    assert "Immediate README content" in out["acme/fast"]
    assert out["acme/redirect-evil"] == ""
    assert out["acme/slow"] == "" and slow_cancelled is True


def test_rest_section_escapes_markdown_html_and_math_metacharacters_while_preserving_extensions():
    tricky_desc = "Vec<T> & *fast* `simd` [link](https://b.test) ![img](https://b.test/x) $5~$10"
    board = [
        ITEMS[0],
        {
            "rank": 2,
            "repo": "tools/vec-lib",
            "url": "https://github.com/tools/vec-lib",
            "description": tricky_desc,
            "language": "C++",
            "stars": 500,
            "stars_today": "42 stars today",
        },
    ]
    # 1) 未入选进「榜单其余」时:转义尖括号、星号、反引号、方括号、波浪号与美元符
    picks = tp.validate_picks(
        {"picks": [{"repo": "acme/agent-kit", "group": "ai", "summary": "智能体框架", "why": "实用"}]},
        board,
        pick_count=6,
        ai_only=True,
    )
    md = tp.render_markdown(picks, board, ranking_title="日榜")
    rest_line = md.split("### 榜单其余\n\n", 1)[1]
    assert r"Vec\<T\>" in rest_line
    assert r"\*fast\*" in rest_line
    assert r"\`simd\`" in rest_line
    assert r"\[link\](https://b.test)" in rest_line
    assert r"!\[img\](https://b.test/x)" in rest_line
    assert r"\$5\~\$10" in rest_line

    # 2) 入选进 extensions.items 时:description 保留未转义的原始纯文本
    picked_vec = tp.validate_picks(
        {"picks": [{"repo": "tools/vec-lib", "group": "tool", "summary": "向量库", "why": "快"}]},
        board,
        pick_count=6,
        ai_only=False,
    )
    assert picked_vec[0]["description"] == tricky_desc
