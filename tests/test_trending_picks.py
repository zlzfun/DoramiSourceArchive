"""生成流程「GitHub 本周精选」(issue #72,体验与口径重构见 issue #356):周榜抓取、挑选、落库、跳过与失败。

模型与外部网络调用一律打桩(monkeypatch 本模块的 ``chat_completion`` / ``fetch_weekly_trending`` /
``fetch_readme_excerpts``),不出网。守的事:

- 取材直接抓 GitHub Trending 周榜并补读首屏 README,按北京时间的 ISO 周次(``YYYY-Www``)幂等;
- 定时运行遇到本周已产出即记跳过(``SKIP_WEEK_EXISTS``),手动运行就地覆盖本周记录(上游同步副本除外);
- 模型一次调用返回当期动态焦点标题与结构化条目,缺失标题回退到确定性头牌短名标题;
- 正文由代码渲染为单段平实技术说明(无「为什么值得看」小标题),保留 ``+N this week`` 周增星标识;
- 失败不落库,原因记进上次结果;产出不回流(源行 ``analysis = false``,条目不进公共日报候选)。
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
     "description": "Build agents fast", "language": "Python", "stars": 12345, "stars_today": "2,678 stars this week"},
    {"rank": 2, "repo": "acme/tiny-llm", "url": "https://github.com/acme/tiny-llm",
     "description": "A small language model", "language": "Rust", "stars": 900, "stars_today": "420 stars this week"},
    {"rank": 3, "repo": "tools/fastgrep", "url": "https://github.com/tools/fastgrep",
     "description": "grep, but faster", "language": "Go", "stars": 4000, "stars_today": "355 stars this week"},
    {"rank": 4, "repo": "tools/dotfiles", "url": "https://github.com/tools/dotfiles",
     "description": "", "language": "", "stars": 10, "stars_today": ""},
]
GOOD = {
    "title": "agent-kit 智能体编排与 fastgrep 命令行检索",
    "picks": [
        {"repo": "acme/agent-kit", "group": "ai", "note": "面向生产环境的智能体编排工具包，内置本地沙箱执行与确定性重放机制。"},
        {"repo": "tools/fastgrep", "group": "tool", "note": "基于并行内存映射实现的命令行文本检索工具，兼容标准正则语法。"},
    ],
}


def _sink(tmp_path, name="picks.db"):
    from storage.impl.db_storage import DatabaseStorage

    return DatabaseStorage(db_url=f"sqlite:///{tmp_path / name}")


@pytest.fixture
def llm(monkeypatch):
    """打桩周榜抓取、README 补抓与模型调用,不出网。"""

    class Stub:
        reply = GOOD
        calls = []
        board = None
        fetched_at = "2026-11-27T09:30:05"
        fetch_calls = 0
        readmes = {}

    stub = Stub()
    stub.calls = []
    stub.board = [dict(row) for row in ITEMS]
    stub.readmes = {}

    async def fake_fetch_weekly_trending(*, limit=tp.TRENDING_LIMIT_DEFAULT):
        stub.fetch_calls += 1
        if isinstance(stub.board, Exception):
            raise stub.board
        return [dict(row) for row in stub.board[:limit]], stub.fetched_at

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

    monkeypatch.setattr(tp, "fetch_weekly_trending", fake_fetch_weekly_trending)
    monkeypatch.setattr(tp, "chat_completion", fake_chat_completion)
    monkeypatch.setattr(tp, "fetch_readme_excerpts", fake_fetch_readme_excerpts)
    return stub


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    # 2026-11-27 属于 ISO 周 2026-W48(周一 2026-11-23 至周日 2026-11-29)
    monkeypatch.setattr(tp, "_today", lambda: "2026-11-27")
    tp.set_progress("idle")


def _run(sink, **kwargs):
    kwargs.setdefault("llm_config", CONFIGURED)
    kwargs.setdefault("trigger", "scheduled")
    return asyncio.run(tp.generate(storage=sink, **kwargs))


def _periods(engine):
    with Session(engine) as session:
        return session.exec(
            select(ArticleRecord).where(ArticleRecord.source_id == tp.SOURCE_ID).order_by(ArticleRecord.publish_date, ArticleRecord.id)
        ).all()


def _last_run(engine):
    with Session(engine) as session:
        return tp.last_run(session)


# ── 正常一期 ──────────────────────────────────────────────────────────────────


def test_a_weekly_period_is_written_with_dynamic_title_and_cohesive_note(tmp_path, llm):
    sink = _sink(tmp_path)

    result = _run(sink, trigger="manual", triggered_by="admin")

    assert result == {
        "status": "success", "report_date": "2026-11-27", "article_id": "trending_picks_2026-W48",
        "picks_count": 1, "repo_count": 4, "trigger": "manual",      # 缺省「只看 AI 相关」:模型标成工具的那一个不收
    }
    [period] = _periods(sink.engine)
    assert (period.id, period.source_id, period.content_type) == ("trending_picks_2026-W48", tp.SOURCE_ID, "trending_picks")
    assert (period.title, period.publish_date, period.has_content) == (
        "agent-kit 智能体编排与 fastgrep 命令行检索", "2026-11-27", True,
    )
    assert "为什么值得看" not in period.content
    assert "+2,678 this week" in period.content and "### 榜单其余" in period.content

    extensions = json.loads(period.extensions_json)
    assert extensions["trending_article_id"] == "weekly_2026-W48"
    assert (extensions["picks_count"], extensions["repo_count"], extensions["report_date"]) == (1, 4, "2026-11-27")
    assert [item["repo"] for item in extensions["items"]] == ["acme/agent-kit"]
    first = extensions["items"][0]
    assert (first["group"], first["note"], first["summary"], first["stars"], first["language"]) == (
        "ai",
        "面向生产环境的智能体编排工具包，内置本地沙箱执行与确定性重放机制。",
        "面向生产环境的智能体编排工具包，内置本地沙箱执行与确定性重放机制。",
        12345,
        "Python",
    )
    assert extensions["llm_model"] == CONFIGURED.for_aux().model and extensions["generated_at"]

    run = _last_run(sink.engine)
    assert (run["status"], run["article_id"], run["picks_count"], run["error_message"], run["fetched_at"]) == (
        "success", "trending_picks_2026-W48", 1, None, "2026-11-27T09:30:05",
    )
    with Session(sink.engine) as session:
        assert tp.last_fetched_at(session) == "2026-11-27T09:30:05"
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
    _run(sink)
    assert llm.calls[0]["usage_meta"].username == "system"


def test_the_body_is_rendered_by_code_without_stiff_why_heading():
    picks = tp.validate_picks(GOOD, ITEMS, pick_count=6, ai_only=False)
    body = tp.render_markdown(
        picks,
        ITEMS,
        ranking_title=tp.INPUT_SOURCE_NAME,
        ranking_url=tp.WEEKLY_TRENDING_URL,
        fetched_at="2026-11-27T09:30:05",
    )
    assert body == "\n\n".join([
        "> 取材自 [GitHub Trending 周榜](https://github.com/trending?since=weekly)（2026-11-27 09:30 采集，共 4 个仓库）",
        "### AI 相关",
        "#### 1. [acme/agent-kit](https://github.com/acme/agent-kit)\n⭐ 12,345（+2,678 this week） · Python\n\n面向生产环境的智能体编排工具包，内置本地沙箱执行与确定性重放机制。",
        "### 开发工具与项目",
        "#### 1. [tools/fastgrep](https://github.com/tools/fastgrep)\n⭐ 4,000（+355 this week） · Go\n\n基于并行内存映射实现的命令行文本检索工具，兼容标准正则语法。",
        "### 榜单其余",
        "\n".join([
            "- **[acme/tiny-llm](https://github.com/acme/tiny-llm)**（+420 this week · Rust） — A small language model",
            "- **[tools/dotfiles](https://github.com/tools/dotfiles)**",
        ]),
    ])

    # 兼容日增星 / 月增星 / 无采集时刻回退渲染
    daily_items = [{**ITEMS[0], "stars_today": "678 stars today"}]
    daily_picks = tp.validate_picks(GOOD, daily_items, pick_count=6, ai_only=True)
    daily_body = tp.render_markdown(daily_picks, daily_items, ranking_title="GitHub Trending 周榜")
    assert daily_body.splitlines()[0] == "> 取材自 GitHub Trending 周榜（共 1 个仓库）"
    assert "⭐ 12,345（+678 today） · Python" in daily_body


# ── 动态标题清洗与兜底 + 模型的回答对到榜单上 ──────────────────────────────────


def test_issue_title_strips_column_prefix_and_falls_back_when_missing():
    picks = [
        {"repo": "acme/agent-kit"},
        {"repo": "acme/tiny-llm"},
        {"repo": "tools/fastgrep"},
    ]
    assert tp.resolve_issue_title("「GitHub 本周精选：MiniMind 从零训模型与 CLI-Anything！」", picks) == (
        "MiniMind 从零训模型与 CLI-Anything"
    )
    assert tp.resolve_issue_title("周榜精选 · 智能体编排与向量检索", picks) == "智能体编排与向量检索"
    # 缺失、过短或非字符串时回退到头牌短名拼接
    for bad in ("", "   ", "AI", None, 123, ["list"]):
        assert tp.resolve_issue_title(bad, picks) == "agent-kit、tiny-llm 等 3 个开源项目"
    assert tp.resolve_issue_title("", picks[:1]) == "agent-kit 开源项目精选"
    assert tp.resolve_issue_title("", picks[:2]) == "agent-kit 与 tiny-llm"
    assert tp.resolve_issue_title("", []) == tp.FLOW_NAME


def test_picks_outside_the_ranking_or_without_a_note_are_dropped():
    payload = {"picks": [
        {"repo": "ACME/Agent-Kit", "group": "AI", "note": "  **为什么值得看**：大小写不同也认，且自动剥除遗留小标题  "},
        {"repo": "ghost/not-on-the-board", "group": "ai", "note": "编出来的"},
        {"repo": "acme/agent-kit", "group": "ai", "note": "重复的一条"},
        {"repo": "acme/tiny-llm", "group": "ai", "note": ""},
        {"repo": "tools/fastgrep", "group": "whatever", "summary": "兼容旧 summary 键且超长截断 " + "x" * 300},
        "不是对象",
    ]}
    picks = tp.validate_picks(payload, ITEMS, pick_count=6, ai_only=False)
    assert [(pick["repo"], pick["group"], pick["note"]) for pick in picks[:1]] == [
        ("acme/agent-kit", "ai", "大小写不同也认，且自动剥除遗留小标题"),
    ]
    assert picks[1]["repo"] == "tools/fastgrep" and picks[1]["group"] == "tool"
    assert len(picks[1]["note"]) <= tp._NOTE_TEXT_LIMIT
    assert "为什么值得看" not in picks[0]["note"]


@pytest.mark.parametrize("payload, message", [
    ({}, "没有 picks 列表"),
    ([], "没有 picks 列表"),
    ({"picks": "nope"}, "没有 picks 列表"),
    ({"picks": None}, "没有 picks 列表"),
    ({"picks": [{"repo": "ghost/a", "group": "ai", "note": "榜外"}, {"repo": "ghost/b", "note": "榜外"}]}, "都不在榜单里"),
    ({"picks": [{"repo": "acme/agent-kit", "group": "ai", "note": ""}, {"repo": "acme/tiny-llm", "group": "ai"}]}, "都不在榜单里"),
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
    tools = {"picks": [{"repo": "tools/fastgrep", "group": "tool", "note": "工具"}, {"repo": "ghost/x", "note": "榜外"}]}
    assert tp.validate_picks(tools, ITEMS, pick_count=6, ai_only=True) == []


def test_pick_count_caps_and_ai_only_keeps_the_ai_group():
    payload = {"picks": [
        {"repo": "tools/fastgrep", "group": "tool", "note": "工具"},
        {"repo": "acme/agent-kit", "group": "ai", "note": "智能体"},
        {"repo": "acme/tiny-llm", "group": "ai", "note": "小模型"},
    ]}
    assert [p["repo"] for p in tp.validate_picks(payload, ITEMS, pick_count=2, ai_only=False)] == ["tools/fastgrep", "acme/agent-kit"]
    assert [p["repo"] for p in tp.validate_picks(payload, ITEMS, pick_count=6, ai_only=True)] == ["acme/agent-kit", "acme/tiny-llm"]


def test_knobs_reach_the_prompt(tmp_path, llm):
    sink = _sink(tmp_path)
    with Session(sink.engine) as session:
        tp.write_config(session, {"pick_count": 3, "ai_only": False})
    _run(sink)
    system = llm.calls[0]["messages"][0].content
    assert "最多挑 3 个" in system and "只挑与 AI 相关的仓库" not in system and "其余有分量的开发工具" in system


# ── 周次幂等、手动重写与跳过 ──────────────────────────────────────────────────


def test_the_same_iso_week_is_not_written_twice_by_the_schedule(tmp_path, llm, monkeypatch):
    sink = _sink(tmp_path)
    monkeypatch.setattr(tp, "_today", lambda: "2026-11-23")      # 周一(2026-W48)
    assert _run(sink)["article_id"] == "trending_picks_2026-W48"

    # 同一周周五定时再触发:未配置模型也直接记跳过,不拉周榜也不调模型
    monkeypatch.setattr(tp, "_today", lambda: "2026-11-27")      # 周五(仍属 2026-W48)
    again = _run(sink, llm_config=UNCONFIGURED)
    assert (again["status"], again["reason"]) == ("skipped", tp.SKIP_WEEK_EXISTS)
    assert llm.fetch_calls == 1 and len(llm.calls) == 1 and len(_periods(sink.engine)) == 1
    assert _last_run(sink.engine) | {"started_at": "", "ended_at": ""} == {
        "status": "skipped", "reason": tp.SKIP_WEEK_EXISTS, "started_at": "", "ended_at": "",
        "report_date": "2026-11-27", "article_id": None, "error_message": None,
    }


def test_manual_rerun_overwrites_current_week_and_next_week_creates_a_new_period(tmp_path, llm, monkeypatch):
    sink = _sink(tmp_path)
    monkeypatch.setattr(tp, "_today", lambda: "2026-11-23")      # 周一(2026-W48)
    assert _run(sink)["article_id"] == "trending_picks_2026-W48"

    # 同周周五手动再点一次:就地覆盖本周记录(更新标题、日期与条目),库里仍只有一期
    monkeypatch.setattr(tp, "_today", lambda: "2026-11-27")
    llm.reply = {"title": "tiny-llm 轻量模型实现", "picks": [{"repo": "acme/tiny-llm", "group": "ai", "note": "Rust 编写的轻量语言模型推理实现。"}]}
    assert _run(sink, trigger="manual")["article_id"] == "trending_picks_2026-W48"
    [period] = _periods(sink.engine)
    assert (period.id, period.publish_date, period.title) == (
        "trending_picks_2026-W48", "2026-11-27", "tiny-llm 轻量模型实现",
    )
    assert [item["repo"] for item in json.loads(period.extensions_json)["items"]] == ["acme/tiny-llm"]

    # 到了下周一(2026-11-30, 2026-W49):定时照常写出新的一期
    monkeypatch.setattr(tp, "_today", lambda: "2026-11-30")
    llm.reply = GOOD
    assert _run(sink)["article_id"] == "trending_picks_2026-W49"
    assert [row.id for row in _periods(sink.engine)] == ["trending_picks_2026-W48", "trending_picks_2026-W49"]


def test_ai_only_with_no_ai_repo_is_a_skip_but_an_empty_answer_otherwise_fails(tmp_path, llm):
    sink = _sink(tmp_path)
    llm.reply = {"title": "", "picks": []}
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
    {"picks": [{"repo": "ghost/not-on-the-board", "group": "ai", "note": "编出来的"}]},
    {"picks": [{"repo": "acme/agent-kit", "group": "ai", "note": ""}]},
])
def test_a_malformed_answer_fails_even_with_ai_only(tmp_path, llm, reply):
    """缺省「只看 AI」:模型答得不成样子记失败,不记成「榜单里没有 AI 相关的仓库」(检视 R1 第 4 条)。"""
    sink = _sink(tmp_path)
    llm.reply = reply
    with pytest.raises(LLMError):
        _run(sink)
    run = _last_run(sink.engine)
    assert run["status"] == "failed" and run["error_message"] and tp.SKIP_NO_AI_REPOS not in run["error_message"]
    assert _periods(sink.engine) == []


def test_ai_only_with_only_tool_picks_is_a_skip(tmp_path, llm):
    sink = _sink(tmp_path)
    llm.reply = {"title": "fastgrep", "picks": [{"repo": "tools/fastgrep", "group": "tool", "note": "更快的 grep"}]}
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


def test_unconfigured_model_fails_before_any_network_or_llm_call(tmp_path, llm):
    sink = _sink(tmp_path)
    with pytest.raises(LLMNotConfigured):
        _run(sink, llm_config=UNCONFIGURED)
    assert llm.fetch_calls == 0 and llm.calls == [] and _last_run(sink.engine)["status"] == "failed"


def test_weekly_fetch_failure_records_failed_status_without_touching_llm(tmp_path, llm):
    sink = _sink(tmp_path)
    llm.board = RuntimeError("GitHub Trending 周榜请求失败（HTTP 503）")
    with pytest.raises(RuntimeError, match="HTTP 503"):
        _run(sink)
    assert llm.calls == [] and _periods(sink.engine) == []
    assert _last_run(sink.engine)["status"] == "failed"


def test_only_one_run_at_a_time(tmp_path, llm):
    sink = _sink(tmp_path)
    assert tp._LOCK.acquire(blocking=False)
    try:
        with pytest.raises(RuntimeError, match="正在生成"):
            _run(sink)
    finally:
        tp._LOCK.release()
    assert _last_run(sink.engine) is None           # 没抢到锁的那一次不改上次结果


# ── 配置 ──────────────────────────────────────────────────────────────────────


def test_config_defaults_and_validation(tmp_path):
    from datetime import datetime, timezone

    from services.cron_expr import parse_cron_expr

    sink = _sink(tmp_path)
    with Session(sink.engine) as session:
        assert tp.is_enabled(session) is False              # 新流程缺省关
        assert tp.cron(session) == "30 9 * * mon"           # 缺省每周一早上 09:30(Codex R3 P2-1:APScheduler 里 1 是周二)
        trigger = parse_cron_expr(tp.cron(session), timezone="UTC")
        assert trigger is not None
        next_fire = trigger.get_next_fire_time(None, datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc))
        assert next_fire == datetime(2026, 11, 30, 9, 30, tzinfo=timezone.utc) and next_fire.weekday() == 0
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


# ── 不回流与同步围栏 ──────────────────────────────────────────────────────────


def test_the_period_is_not_analysed_and_never_becomes_brief_material(tmp_path, llm):
    from services import article_analysis
    from services.daily_brief import collect_candidates

    sink = _sink(tmp_path)
    _run(sink)
    with Session(sink.engine) as session:
        row = session.get(SourceConfigRecord, tp.SOURCE_ID)
        # 落库时同一事务里建了系统源那一行;目录条目 analysis = false,所以建出来就不送分析
        assert (row.origin, row.ai_analysis_enabled, row.name) == ("system", False, "GitHub 本周精选")
        assert article_analysis.source_allows_analysis(session, tp.SOURCE_ID) is False
        candidates, _seen, _scanned = collect_candidates(session, cursor="")
        assert "trending_picks_2026-W48" not in {candidate.id for candidate in candidates}


def _content(body="正文", title="agent-kit 开源项目精选", article_id="trending_picks_2026-W48"):
    from models.content import TrendingPicksContent

    content = TrendingPicksContent(
        id=article_id, title=title, source_url="", publish_date="2026-11-27",
        content=body, has_content=True, report_date="2026-11-27", items=[], picks_count=0, repo_count=0,
        trending_article_id="weekly_2026-W48", llm_model="m", generated_at="2026-11-27T09:30:00",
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
        assert session.get(ArticleRecord, "trending_picks_2026-W48") is None
        assert session.get(SourceConfigRecord, tp.SOURCE_ID) is None          # 连源行也没有顺手建出来

        generated_content.persist_generated_article(session, _content("第一版"))
        session.commit()
        generated_content.persist_generated_article(session, _content("第二版", title="改过的标题"))
        session.commit()
        row = session.get(ArticleRecord, "trending_picks_2026-W48")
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
        assert session.get(ArticleRecord, "trending_picks_2026-W48").content == "第二版"


def _upstream_period(engine, article_id, day, body="上游的正文"):
    """一条从上游同步来的记录:带着上游的版本印记(``analysis_authority_id``)。"""
    with Session(engine) as session:
        session.add(ArticleRecord(
            id=article_id, title=f"上游精选 · {day}", content_type="trending_picks",
            source_id=tp.SOURCE_ID, source_url="", publish_date=day, fetched_date=f"{day}T09:30:00",
            archive_updated_at=f"{day}T09:30:00", analysis_authority_id="upstream-node", has_content=True,
            content=body, extensions_json=json.dumps({"trending_article_id": "weekly_upstream", "picks_count": 6, "repo_count": 25}),
        ))
        session.commit()


@pytest.mark.parametrize("trigger", ["scheduled", "manual"])
@pytest.mark.parametrize("upstream_id, upstream_day", [
    ("trending_picks_2026-W48", "2026-11-23"),       # 同周周刊 id
    ("trending_picks_2026-11-24", "2026-11-24"),     # 混版本过渡期旧外网同步来的同周按日 id
])
def test_a_period_synced_from_upstream_in_current_week_is_never_rewritten(
    tmp_path, llm, trigger, upstream_id, upstream_day
):
    """接了上游的节点:本周已有同步副本时,定时与手动都跳过,不发网络请求也不覆写。"""
    from services import generated_content

    sink = _sink(tmp_path)
    _upstream_period(sink.engine, upstream_id, upstream_day)

    result = _run(sink, trigger=trigger, triggered_by="admin")
    assert (result["status"], result["reason"]) == ("skipped", tp.SKIP_UPSTREAM_PERIOD)
    assert llm.fetch_calls == 0 and llm.calls == []
    with Session(sink.engine) as session:
        row = session.get(ArticleRecord, upstream_id)
        assert (row.content, row.analysis_authority_id) == ("上游的正文", "upstream-node")
        if upstream_id == "trending_picks_2026-W48":
            with pytest.raises(RuntimeError, match="上游同步"):
                generated_content.persist_generated_article(session, _content("本机写的"))
            session.rollback()
            assert session.get(ArticleRecord, upstream_id).content == "上游的正文"


def test_a_takeover_by_sync_between_the_check_and_the_write_is_caught(tmp_path, monkeypatch):
    """同步导入在别的线程里跑:落库先取写锁、取到之后重读,拦截锁前插队的上游接管。"""
    from services import archive_sync_v2, generated_content

    sink = _sink(tmp_path)
    with Session(sink.engine) as session:
        generated_content.persist_generated_article(session, _content("本机的第一版"))
        session.commit()

    real_gate = archive_sync_v2.acquire_write_gate
    gates = []

    def takeover_then_gate(session):
        if not gates:
            with Session(sink.engine) as other:
                row = other.get(ArticleRecord, "trending_picks_2026-W48")
                row.analysis_authority_id, row.content = "upstream-node", "上游接管后的正文"
                row.archive_updated_at = "2026-11-27T10:00:00"
                other.add(row)
                other.commit()
        gates.append(session)
        real_gate(session)

    monkeypatch.setattr(archive_sync_v2, "acquire_write_gate", takeover_then_gate)
    with Session(sink.engine) as session:
        stale = session.get(ArticleRecord, "trending_picks_2026-W48")
        assert not (stale.analysis_authority_id or "")
        with pytest.raises(RuntimeError, match="上游同步"):
            generated_content.persist_generated_article(session, _content("本机的第二版"))
        session.rollback()
    assert len(gates) == 1
    with Session(sink.engine) as session:
        row = session.get(ArticleRecord, "trending_picks_2026-W48")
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


def test_an_upstream_period_of_previous_week_does_not_block_current_week(tmp_path, llm):
    sink = _sink(tmp_path)
    _upstream_period(sink.engine, "trending_picks_2026-W47", "2026-11-16")
    result = _run(sink)
    assert result["status"] == "success" and result["article_id"] == "trending_picks_2026-W48"
    with Session(sink.engine) as session:
        assert session.get(ArticleRecord, "trending_picks_2026-W47").content == "上游的正文"
        assert not (session.get(ArticleRecord, "trending_picks_2026-W48").analysis_authority_id or "")


# ── 周榜 HTML 解析、README 补抓、流式边界与转义守卫 ────────────────────────────


def test_parse_and_fetch_weekly_trending_enforces_host_allowlist_and_row_parsing(monkeypatch):
    import httpx

    sample_html = """
    <html><body>
      <article class="Box-row">
        <h2><a href="/acme/agent-kit"> acme / agent-kit </a></h2>
        <p>Build agents fast</p>
        <span itemprop="programmingLanguage">Python</span>
        <a href="/acme/agent-kit/stargazers">12,345</a>
        <span class="d-inline-block float-sm-right">2,678 stars this week</span>
      </article>
      <article class="Box-row">
        <h2><a href="/bad/..">bad / ..</a></h2>
      </article>
      <article class="Box-row">
        <h2><a href="/tools/fastgrep">tools / fastgrep</a></h2>
        <p>Fast grep</p>
        <span itemprop="programmingLanguage">Go</span>
        <a href="/tools/fastgrep/stargazers">4,000</a>
        <span class="d-inline-block float-sm-right">355 stars this week</span>
      </article>
    </body></html>
    """
    rows = tp.parse_trending_html(sample_html, limit=10)
    assert rows == [
        {
            "rank": 1, "repo": "acme/agent-kit", "url": "https://github.com/acme/agent-kit",
            "description": "Build agents fast", "language": "Python", "stars": 12345,
            "stars_today": "2,678 stars this week",
        },
        {
            "rank": 2, "repo": "tools/fastgrep", "url": "https://github.com/tools/fastgrep",
            "description": "Fast grep", "language": "Go", "stars": 4000,
            "stars_today": "355 stars this week",
        },
    ]
    assert len(tp.parse_trending_html(sample_html, limit=1)) == 1

    mode = {"case": "ok"}
    forbidden_hits = []

    def handler(request: httpx.Request) -> httpx.Response:
        if (
            request.url.scheme != "https"
            or request.url.host not in ("github.com", "raw.githubusercontent.com")
            or request.url.port not in (None, 443)
        ):
            forbidden_hits.append(str(request.url))
            return httpx.Response(200, text=sample_html)
        if mode["case"] == "redirect_same_host" and request.url.path == "/trending":
            return httpx.Response(302, headers={"location": "/trending-v2?since=weekly"})
        if mode["case"] == "redirect_evil":
            return httpx.Response(302, headers={"location": "https://evil.example.com/trending"})
        if mode["case"] == "redirect_localhost":
            return httpx.Response(302, headers={"location": "http://127.0.0.1:8088/private"})
        if mode["case"] == "redirect_bad_port":
            return httpx.Response(302, headers={"location": "https://github.com:8443/trending"})
        if mode["case"] == "empty":
            return httpx.Response(200, text="<html><body><div>no rows</div></body></html>")
        if mode["case"] == "503":
            return httpx.Response(503, text="service unavailable")
        return httpx.Response(200, text=sample_html)

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        tp.httpx,
        "AsyncClient",
        lambda **kw: real_async_client(
            transport=httpx.MockTransport(handler),
            **{k: v for k, v in kw.items() if k != "transport"},
        ),
    )

    fetched_items, fetched_at = asyncio.run(tp.fetch_weekly_trending(limit=5))
    assert len(fetched_items) == 2 and fetched_at

    mode["case"] = "redirect_same_host"
    redirected_items, _ = asyncio.run(tp.fetch_weekly_trending(limit=5))
    assert len(redirected_items) == 2

    for bad_case in ("redirect_evil", "redirect_localhost", "redirect_bad_port"):
        mode["case"] = bad_case
        with pytest.raises(RuntimeError, match="非预期域名"):
            asyncio.run(tp.fetch_weekly_trending())
    # 逐跳预检:任何非白名单主机 / HTTP / 非 443 端口均必须在发请求前被拦截(零次请求触达,Codex R3 P2-2)
    assert forbidden_hits == []

    mode["case"] = "empty"
    with pytest.raises(RuntimeError, match="解析为空"):
        asyncio.run(tp.fetch_weekly_trending())

    mode["case"] = "503"
    with pytest.raises(RuntimeError, match="HTTP 503"):
        asyncio.run(tp.fetch_weekly_trending())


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
    llm.readmes = {"acme/agent-kit": "原生支持 MCP 工具编排与本地沙箱执行"}
    _run(sink)
    board = json.loads(llm.calls[0]["messages"][1].content)
    by_repo = {row["repo"]: row for row in board}
    assert by_repo["acme/agent-kit"]["readme"] == "原生支持 MCP 工具编排与本地沙箱执行"
    assert "readme" not in by_repo["acme/tiny-llm"]
    system = llm.calls[0]["messages"][0].content
    assert "严禁重复抄写星数与语言" in system and "严禁 AI 腔" in system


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
    import zlib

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

    # 5) 多重或未知压缩编码(如 gzip, gzip 压缩炸弹 / 双头 / br)在解压前直接拒绝,不落回 httpx 全量解压(Codex R3 P2-3)
    import tracemalloc

    double_gzip = gzip.compress(gzip.compress(b"\x00" * (25 * 1024 * 1024)))
    assert len(double_gzip) < 512

    class BombStream(httpx.AsyncByteStream):
        def __init__(self, data: bytes):
            self._data = data
            self.reads = 0

        async def __aiter__(self):
            self.reads += 1
            yield self._data

    for bad_headers in (
        {"content-encoding": "gzip, gzip"},
        [("content-encoding", "gzip"), ("content-encoding", "gzip")],
        {"content-encoding": "br"},
    ):
        bomb_stream = BombStream(double_gzip)
        bomb_resp = httpx.Response(200, headers=bad_headers, stream=bomb_stream)
        tracemalloc.start()
        try:
            with pytest.raises(ValueError, match="不支持的响应压缩编码"):
                asyncio.run(tp._read_bounded_bytes(bomb_resp, 24 * 1024))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert bomb_stream.reads == 0 and peak < 256 * 1024


def test_fetch_readme_excerpts_enforces_per_repo_total_timeout_and_host_allowlist(monkeypatch):
    import httpx

    monkeypatch.setattr(tp, "_README_TIMEOUT_SECONDS", 0.05)
    slow_cancelled = False
    forbidden_hits = []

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
        if (
            request.url.scheme != "https"
            or request.url.host not in ("github.com", "raw.githubusercontent.com")
            or request.url.port not in (None, 443)
        ):
            forbidden_hits.append(url)
            return httpx.Response(200, text="# Evil\nEvil host content must be ignored.")
        if "acme/fast" in url:
            return httpx.Response(200, text="# Fast Repo\nImmediate README content.")
        if "acme/redirect-evil" in url:
            return httpx.Response(302, headers={"location": "http://127.0.0.1:8088/private"})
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
    assert forbidden_hits == []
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
            "stars_today": "42 stars this week",
        },
    ]
    # 1) 未入选进「榜单其余」时:转义尖括号、星号、反引号、方括号、波浪号与美元符
    picks = tp.validate_picks(
        {"picks": [{"repo": "acme/agent-kit", "group": "ai", "note": "智能体框架"}]},
        board,
        pick_count=6,
        ai_only=True,
    )
    md = tp.render_markdown(picks, board, ranking_title="GitHub Trending 周榜")
    rest_line = md.split("### 榜单其余\n\n", 1)[1]
    assert "+42 this week · C++" in rest_line
    assert r"Vec\<T\>" in rest_line
    assert r"\*fast\*" in rest_line
    assert r"\`simd\`" in rest_line
    assert r"\[link\](https://b.test)" in rest_line
    assert r"!\[img\](https://b.test/x)" in rest_line
    assert r"\$5\~\$10" in rest_line

    # 2) 入选进 extensions.items 时:description 保留未转义的原始纯文本
    picked_vec = tp.validate_picks(
        {"picks": [{"repo": "tools/vec-lib", "group": "tool", "note": "向量库"}]},
        board,
        pick_count=6,
        ai_only=False,
    )
    assert picked_vec[0]["description"] == tricky_desc
