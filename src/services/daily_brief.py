"""每日 AI 资讯日报编排 (src/services/daily_brief.py)

流程(v3.48 统一新闻价值评分波):
     collect_candidates(游标/名单/有界批次，暂缓候选下轮继续)
     → load_stored_scores + score_candidates(复用文章级分析的新闻价值分;缺分的候选
       就地调用**同一个评分函数**补评——喂同一套规范标签闭集,结果只用于本次生成、
       不写回分析表;无正文候选按标题走同一把尺子)
     → 软阈值(v3.49.1,issue #33):score ≥ min_score 进正选池;正选池不足 min_items 时,
       从近线带 [min_score−1.0, min_score) 按有效分补足正文条目;近线带其余条目在正文
       未填满 top_n 时以标题+链接填进附录;低于近线带的直接 pass(随游标跳过);过线但
       无正文的进附录
     → dedup_clusters(机械预聚类 + 同日同事件 LLM 聚类) → select_top(按分数+官方加成+多样性择优)
     → editorial_polish(只为入选条目逐篇写中文标题/要点/点评,分析摘要与评分理由作已知事实喂入)
     → cross_day_dedup(跨天查重,一次轻量 LLM) → render_brief_markdown(确定性渲染)
     → 写库(幂等 update)。

日报对文章级分析是**软依赖**:分析 worker 跑完了就直接复用(省钱),没跑完或总闸关着
就自己按同一把尺子补评——评分部分具备或完全不具备都能 work,两个子系统互不知晓。
日报自己不再打分(历史 MAP 逐篇打分随本波退役),全站只有一把新闻价值尺子:
llm/article_analysis_prompt.py。方案:docs/archive/unified-news-scoring-plan.md。

v3.34 起 reduce 不再是整篇 LLM 长输出:markdown 由代码从结构化条目排版,
LLM 在汇编段只做「对照近几天日报条目标题判断 drop/接前报」的小 JSON 决策——
截断/漏条/复制篡改类静默劣化就此根除(2026-08 空正文事故的形态性风险消除)。

v3.35 权威机械层(生产实录:近 10 期日报头部名次官方源仅 1/30,官方并不迟到、
是排不上去):BriefCandidate 带 source_role(source_naming 后端角色镜像),
同事件代表权官方在分差门限内优先、select 排序官方 +0.5 有界加成、跨天查重
官方 drop 机械降级为 followup——三处全是确定性代码,不靠 LLM 自觉。
同波修同日重跑(合并而非覆盖,见 load_existing_brief_state/merge_same_day)、
跨天剔条回补(top_n+buffer 预选后裁回)、瞬时失败串行重试、候选两段式轻列取数。

三层去重：
  ① 确定性水位线游标 daily_brief_cursor（fetched_date），写库成功后才推进；
  ② dedup_clusters 同日同事件聚类合并；
  ③ cross_day_dedup 对照近期日报条目跨天去重（纯重复剔除/后续进展标注增量）。

运行配置/最近运行走 AppSettingRecord（KV）；候选消费状态走 daily_brief_candidates。
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import logging
import re
import time
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple
from urllib.parse import urlparse

from sqlalchemy import and_, case, delete, or_, text, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4
from services.file_lock import LOCK_EX, LOCK_NB, flock
import threading
from weakref import WeakKeyDictionary
from sqlmodel import Session, select

import config
from services.paper_content import analysis_body as paper_analysis_body
from llm.client import (
    ChatMessage, LLMError, LLMNotConfigured, UsageMeta,
    chat_completion, client_session, parse_json_object,
)
from llm import prompts
from llm.article_analysis_prompt import analysis_contract_versions

# 日报各阶段的 LLM 用量归属：手动触发归到触发它的 admin，定时调度无登录上下文则归 "system"。
USAGE_SYSTEM = "system"


def _usage_meta(purpose: str, username: Optional[str]) -> UsageMeta:
    return UsageMeta(purpose=purpose, username=(username or USAGE_SYSTEM))
from models.analysis_contracts import TaxonomyTagDTO
from models.content import DailyBriefContent
from services.content_classification import (
    DAILY_BRIEF_GENRE_CLASSIFICATIONS,
    classify_item,
    rule_kind,
    score_projection,
    source_default_kinds,
)
from models.db import (
    AppSettingRecord,
    DailyBriefCandidateRecord,
    DailyBriefDedupRunRecord,
    ArticleAnalysisRecord,
    ArticleRecord,
    ArticleTagAssignmentRecord,
    CmsTagRecord,
    EventMemberRecord,
    SourceConfigRecord,
)
from services import credentials
from services import image_insights as image_insights_service
from services import public_content_recommendations as content_recommendations
from services.article_analysis import (
    AnalysisInput,
    analysis_input_from_article,
    analyze_article_with_llm,
    load_relevant_active_tags,
    validate_analysis_payload,
)
from services.source_naming import friendly_source_name, source_role

logger = logging.getLogger("dorami.daily_brief")


# ==========================================
# 生成进度（内存，仅供前端轮询；单进程有效，不持久化）
# ==========================================

_PROGRESS: Dict[str, Any] = {"phase": "idle", "message": "", "done": 0, "total": 0, "updated_at": 0.0}


def set_progress(phase: str, message: str = "", *, done: int = 0, total: int = 0) -> None:
    """更新当前生成阶段。phase ∈ idle/collecting/scoring/selecting/editing/reducing/persisting/done/empty/error。"""
    _PROGRESS.update({
        "phase": phase, "message": message, "done": done, "total": total, "updated_at": time.time(),
    })


def get_progress() -> Dict[str, Any]:
    return dict(_PROGRESS)

# --- 常量 ---
DAILY_BRIEF_SOURCE_ID = "dorami_daily_brief"
DAILY_BRIEF_CONTENT_TYPE = "daily_brief"
DEFAULT_DAILY_BRIEF_CRON = "30 8 * * *"  # 排在 07:10 全量采集之后
DEFAULT_TOP_N = 12        # 日报精选条数默认值
TOP_N_MIN = 1
TOP_N_MAX = 50

# AppSettingRecord 键
KEY_CURSOR = "daily_brief_cursor"
KEY_SELECTION_REVISION = "daily_brief_selection_revision"
# 高频媒体与 HN 日间补采后，15 篇/源不足以消化日增量；总预算仍为 120。
DEFAULT_CANDIDATE_PER_SOURCE_CAP = 60
KEY_ENABLED = "daily_brief_enabled"
KEY_CRON = "daily_brief_cron"
KEY_TOP_N = "daily_brief_top_n"
KEY_SOURCE_IDS = "daily_brief_source_ids"
KEY_LAST_RUN = "daily_brief_last_run"
# 入选门槛(v3.48):新闻价值分低于它的候选直接 pass——不进正选也不进附录,随游标跳过。
# 语义是「pass 掉边角料」的下限,入选仍靠排序与配额:淡日子日报自然变短而不是被灌水。
KEY_MIN_SCORE = "daily_brief_min_score"
DEFAULT_MIN_SCORE = 6.0
# 正文保底条数(v3.49.1,issue #33 F2/F3/F4):分数吸附在 .5 刻度且 5.5/6.5 双峰卡在 6.0 两侧,
# 同篇复评一成会跨线翻转,清淡日过线只剩 3 条——硬阈值在这种分布上不可靠。过线不足 min_items
# 时从近线带补足,近线带宽度固定 APPENDIX_BAND;0 = 不保底。
KEY_MIN_ITEMS = "daily_brief_min_items"
DEFAULT_MIN_ITEMS = 8
APPENDIX_BAND = 1.0
# 软阈值保底时陪跑进同事件聚类的近线稿下限(条):近线稿之间互为重复会坍缩,名额要留足
NEAR_BAND_PROBE_MIN = 12
# 论文名额(issue #178 第三波,方案 §5.2):内容类型为论文的条目单独成通道——按内容价值挑至多
# PAPER_CAP 篇,门槛是内容价值(KV,默认 7.0),不受新闻价值门槛约束(常规论文的新闻价值多在 4–5.5,
# 旧门槛把它们挡在外面、名额常空);名额以外的论文不进日报。还没有当前版本内容价值的论文(存量未补)
# 照旧走新闻门槛、仍占名额。预选多带 PAPER_BUFFER 篇,跨天查重剔掉时顶上。
KEY_PAPER_MIN_CONTENT_VALUE = "daily_brief_paper_min_content_value"
DEFAULT_PAPER_MIN_CONTENT_VALUE = 7.0
PAPER_CAP = 3
PAPER_BUFFER = 1
# LLM 配置的 KV key 沿用 services/credentials 注册表(与历史存量一致,零迁移)。
KEY_LLM_BASE_URL = credentials.LLM_NAMESPACE.field_by_name("base_url").kv_key
KEY_LLM_MODEL = credentials.LLM_NAMESPACE.field_by_name("model").kv_key
KEY_LLM_TEMPERATURE = credentials.LLM_NAMESPACE.field_by_name("temperature").kv_key
KEY_LLM_MAX_TOKENS = credentials.LLM_NAMESPACE.field_by_name("max_tokens").kv_key
KEY_LLM_API_KEY = credentials.LLM_NAMESPACE.field_by_name("api_key").kv_key


# ==========================================
# 数据结构
# ==========================================

@dataclass
class BriefCandidate:
    id: str
    title: str
    source_id: str
    source_url: str
    content_type: str
    publish_date: str
    fetched_date: str
    has_content: bool
    body: str
    # 信息角色(source_naming.source_role):官方/媒体/个人/榜单,权威机械层的判定输入
    source_role: str = "media"


# ── 权威机械层(v3.35)──
# 「官方内容靠前」靠三处确定性代码,不靠 LLM 自觉(v3.33 空正文事故后的既定纪律):
# ① 同事件代表权:簇内官方在分差 REP_AUTHORITY_SCORE_GAP 内优先当代表——分差门限
#    防「官方一行推文」压过媒体的深度整理(代表决定条目正文的丰度);
# ② 同分排序:select_top 用 score + OFFICIAL_SCORE_BONUS 的**有界加成**排序——
#    整数分布下等价于「同分段官方置顶但绝不跨分数段」,重要性仍由 score 主导,
#    官方外围产品照沉(生产实测 76% 条目挤在 7/8 两档,平分段顺序此前由抓取顺序随机决定);
# ③ 跨天查重官方例外:见 cross_day_dedup。
AUTHORITY_RANK = {"official": 0, "leaderboard": 1, "media": 2, "personal": 3}
OFFICIAL_SCORE_BONUS = 0.5
REP_AUTHORITY_SCORE_GAP = 1.0


def _authority_rank(item: "ScoredItem") -> int:
    return AUTHORITY_RANK.get(item.candidate.source_role, AUTHORITY_RANK["media"])


def _effective_score(item: "ScoredItem") -> float:
    """排序用有效分:官方源加有界 bonus;item.score 本身(入库/导出值)不改。"""
    bonus = OFFICIAL_SCORE_BONUS if item.candidate.source_role == "official" else 0.0
    return item.score + bonus


@dataclass
class ScoredItem:
    candidate: BriefCandidate
    title_cn: str = ""
    classification: str = ""
    source: str = ""
    company: str = ""
    realm: str = ""
    summary: List[str] = field(default_factory=list)
    comment: str = ""
    tags: List[str] = field(default_factory=list)
    score: float = 0.0
    # 评分是否到手(分析表复用或就地补评成功);False 的条目只有标题与链接,降入附录
    score_ok: bool = True
    # 同事件去重合并后，被并入本条的其它来源链接（供 reduce 渲染多来源）
    extra_sources: List[str] = field(default_factory=list)
    # 跨天查重判定为「同一事件的后续进展」时的一句增量说明（渲染成「（接前报）」行）
    followup_note: str = ""
    # 分析给出的评分理由:编辑阶段的已知事实,不进 to_reduce_dict(不能被误当公共点评)
    score_reason: str = ""
    # 同事件归并时并入本条(代表)的其它条目文章 id:软阈值保底据此判断「簇里有没有过线稿」——
    # 近线官方稿当了过线媒体稿的代表时,簇仍算合格稿,不能被当成补足稿裁掉(codex 检视 P2)
    merged_ids: List[str] = field(default_factory=list)
    # 软阈值补足稿标记(v3.49.1):随 items 落库,同日重跑合并后报头「按分补足 N 条」与
    # last_run.threshold_backfilled 才能如实计入早间批补进的条目
    backfilled: bool = False
    # 内容类型与当前有效的内容价值(issue #178 第三波):论文名额据此判定与排序。随 items 落库
    # (加法键),同日重跑时早间批的论文才能计入当日名额。
    content_kind: str = ""
    content_value: Optional[float] = None
    # 事件层归属与起初事件回溯(issue #366,加法可选键):有前序故事线时渲染站内回溯锚点,并随同日合并 / MCP 往返保持。
    event_id: Optional[int] = None
    origin_event: Optional[Dict[str, Any]] = None

    def to_reduce_dict(self) -> Dict[str, Any]:
        return {
            # id/source_id/source_role(v3.35 增量键):同日重跑合并时从 extensions.items
            # 重建条目所需;历史日报无这三键,合并侧按位对齐 included_article_ids 兜底。
            "id": self.candidate.id,
            "source_id": self.candidate.source_id,
            "source_role": self.candidate.source_role,
            "title_cn": self.title_cn or self.candidate.title,
            "source_url": self.candidate.source_url,
            "source": self.source,
            "publish_date": self.candidate.publish_date,
            "content_type": self.candidate.content_type,
            "classification": self.classification,
            "company": self.company,
            "realm": self.realm,
            "summary": self.summary,
            "comment": self.comment,
            "tags": self.tags,
            "score": self.score,
            "extra_sources": self.extra_sources,
            "followup_note": self.followup_note,
            "backfilled": self.backfilled,
            # 并入代表的条目 id 随 items 落库:游标重置重生成时这些文章会再次成为候选,
            # 靠它们才能识别「早间已被代表吸收」而不重复计数/渲染
            "merged_ids": list(self.merged_ids),
            "content_kind": self.content_kind,
            "content_value": self.content_value,
            "event_id": self.event_id,
            "origin_event": dict(self.origin_event) if isinstance(self.origin_event, dict) else None,
        }


# 文章级分析的 content_genre → 日报 classification(分节用)。日报自己不再产分类,
# 体裁与分数一样来自分析结果,映射是确定性代码。取值是对外契约(神灯流水线原样消费),
# 定义收拢在 content_classification 词表(issue #178),此处只保留历史名字供引用。
CLASSIFICATION_FROM_GENRE: Dict[str, str] = DAILY_BRIEF_GENRE_CLASSIFICATIONS


def classification_from_genre(content_genre: str) -> str:
    """确定性映射 genre;未知/空值返回空串,渲染层回落 content_type 映射。"""

    return CLASSIFICATION_FROM_GENRE.get((content_genre or "").strip(), "")


def _analysis_summary_lines(summary: str) -> List[str]:
    """把文章级纯文本摘要收敛为 ``summary: list[str]`` 形状(editorial 失败时的要点兜底)。"""

    raw = (summary or "").strip()
    if not raw:
        return []
    lines = []
    for line in raw.splitlines():
        cleaned = re.sub(r"^\s*(?:[-*+]|\d+[.)]|[•·])\s*", "", line).strip()
        if cleaned:
            lines.append(cleaned)
    return lines or [raw]


@dataclass(frozen=True)
class ArticleScore:
    """一篇文章可供日报消费的评分投影——来自分析表或就地补评,形状相同。

    topic_tags = topic/industry 规范标签显示名(首个作 realm 配额键);
    entity_tags = entity 标签名,其后补 entities 字段里的实体名(首个作 company)。
    """

    score: float
    summary: str
    genre: str
    topic_tags: Tuple[str, ...] = ()
    entity_tags: Tuple[str, ...] = ()
    # 一句「为什么重要/不重要」:只喂给编辑阶段作已知事实,绝不进 extensions.items
    score_reason: str = ""
    # 内容类型(classify_item 推导)与当前有效的内容价值(issue #178 第三波,论文名额用)
    content_kind: str = ""
    content_value: Optional[float] = None


def load_stored_scores(session: Session, article_ids: List[str]) -> Dict[str, ArticleScore]:
    """批量读取分析 worker 已产出的**当前尺子**评分(succeeded 且 scoring_version 为现行版本)。

    旧版本尺子的结果视同没有——版本键就是尺子的名字,混用两把尺子排序没有意义;
    这批候选会走就地补评。一次 IN 查询 + 一次标签 join,避免 N+1。
    """

    ids = list(dict.fromkeys(str(i) for i in article_ids if i))
    if not ids:
        return {}
    rows = session.exec(
        select(
            ArticleAnalysisRecord,
            ArticleRecord.content_type,
            ArticleRecord.source_id,
            ArticleRecord.source_url,
        )
        .join(ArticleRecord, ArticleRecord.id == ArticleAnalysisRecord.article_id)
        .where(ArticleAnalysisRecord.article_id.in_(ids))
        .where(ArticleAnalysisRecord.status == "succeeded")
        .where(ArticleAnalysisRecord.quality_score.is_not(None))
    ).all()
    current = [
        (analysis, content_type, source_id, source_url)
        for analysis, content_type, source_id, source_url in rows
        if analysis.scoring_version == analysis_contract_versions(content_type)[1]
    ]
    analyses = [row[0] for row in current]
    if not analyses:
        return {}
    source_kinds = source_default_kinds()
    kinds: Dict[str, Tuple[str, Optional[float]]] = {}
    for analysis, content_type, source_id, source_url in current:
        kind = classify_item(
            source_id=source_id,
            source_url=source_url,
            content_type=content_type,
            content_genre=analysis.content_genre,
            source_kinds=source_kinds,
            content_kind=analysis.content_kind,
        ).kind or ""
        value = score_projection(content_type=content_type, kind=kind, analysis=analysis)["content_value"]
        kinds[analysis.article_id] = (kind, value)

    analysis_ids = [row.article_id for row in analyses]
    tag_rows = session.exec(
        select(ArticleTagAssignmentRecord, CmsTagRecord)
        .join(CmsTagRecord, CmsTagRecord.id == ArticleTagAssignmentRecord.tag_id)
        .where(ArticleTagAssignmentRecord.article_id.in_(analysis_ids))
        .where(CmsTagRecord.status == "active")
        .order_by(
            ArticleTagAssignmentRecord.article_id,
            ArticleTagAssignmentRecord.is_primary.desc(),
            ArticleTagAssignmentRecord.relevance.desc(),
            CmsTagRecord.id,
        )
    ).all()
    topics: Dict[str, List[str]] = {}
    entities: Dict[str, List[str]] = {}
    for assignment, tag in tag_rows:
        display = (tag.name_zh or tag.name_en or tag.code or "").strip()
        bucket = entities if tag.kind == "entity" else topics
        names = bucket.setdefault(assignment.article_id, [])
        if display and display not in names:
            names.append(display)

    out: Dict[str, ArticleScore] = {}
    for row in analyses:
        entity_names = list(entities.get(row.article_id, []))
        for name in _entity_names(row.entities_json):
            if name not in entity_names:
                entity_names.append(name)
        out[row.article_id] = ArticleScore(
            score=float(row.quality_score),
            summary=row.summary or "",
            genre=row.content_genre or "",
            topic_tags=tuple(topics.get(row.article_id, [])),
            entity_tags=tuple(entity_names),
            score_reason=row.score_reason or "",
            content_kind=kinds[row.article_id][0],
            content_value=kinds[row.article_id][1],
        )
    return out


def _entity_names(entities_json: Optional[str]) -> List[str]:
    try:
        entries = json.loads(entities_json or "[]")
    except (TypeError, ValueError):
        return []
    names: List[str] = []
    for entry in entries if isinstance(entries, list) else []:
        name = str(entry.get("name") or "").strip() if isinstance(entry, dict) else ""
        if name and name not in names:
            names.append(name)
    return names


# ==========================================
# KV 读写 helper
# ==========================================

def get_setting(session: Session, key: str, default: str = "") -> str:
    record = session.get(AppSettingRecord, key)
    return record.value if record is not None else default


def _scope_value(raw):
    try:
        value = json.loads(raw or "null")
    except (ValueError, TypeError):
        return None
    if not isinstance(value, list):
        return None
    return sorted({str(v).strip() for v in value if str(v).strip()}) or None


def set_setting(session: Session, key: str, value: str) -> None:
    record = session.get(AppSettingRecord, key)
    previous = record.value if record is not None else ""
    unchanged = (_scope_value(previous) == _scope_value(value)) if key == KEY_SOURCE_IDS else (
        previous == value and (record is not None or key == KEY_CURSOR)
    )
    if unchanged:
        session.commit()
        return
    if key in {KEY_CURSOR, KEY_SOURCE_IDS}:
        _stage_setting(session, KEY_SELECTION_REVISION, uuid4().hex)
        if key == KEY_CURSOR:
            session.exec(delete(DailyBriefCandidateRecord))
    _stage_setting(session, key, value)
    session.commit()


def rewind_cursor(session: Session, cursor: str, included_article_ids=None) -> None:
    """Undo a deleted latest brief without erasing older deferred candidates."""
    ids = included_article_ids if isinstance(included_article_ids, list) else []
    ids = [item for item in ids if isinstance(item, str)]
    replay = ArticleRecord.id.in_(ids)
    if cursor:
        replay = or_(replay, ArticleRecord.fetched_date >= cursor)
    session.exec(update(DailyBriefCandidateRecord)
        .where(DailyBriefCandidateRecord.status == "processed")
        .where(DailyBriefCandidateRecord.article_id.in_(select(ArticleRecord.id).where(replay)))
        .values(status="pending"))
    _stage_setting(session, KEY_CURSOR, cursor)
    _stage_setting(session, KEY_SELECTION_REVISION, uuid4().hex)
    session.commit()


def get_json_setting(session: Session, key: str, default: Any = None) -> Any:
    raw = get_setting(session, key, "")
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return default


def set_json_setting(session: Session, key: str, value: Any) -> None:
    set_setting(session, key, json.dumps(value, ensure_ascii=False))


def daily_brief_enabled(session: Session) -> bool:
    return get_setting(session, KEY_ENABLED, "false").lower() == "true"


def daily_brief_cron(session: Session) -> str:
    return get_setting(session, KEY_CRON, DEFAULT_DAILY_BRIEF_CRON) or DEFAULT_DAILY_BRIEF_CRON


def daily_brief_top_n(session: Session) -> int:
    """读取精选条数配置，越界则夹到 [TOP_N_MIN, TOP_N_MAX]。"""
    raw = get_setting(session, KEY_TOP_N, "")
    try:
        value = int(raw) if raw else DEFAULT_TOP_N
    except ValueError:
        value = DEFAULT_TOP_N
    return max(TOP_N_MIN, min(TOP_N_MAX, value))


def daily_brief_min_items(session: Session) -> int:
    """正文保底条数(0～TOP_N_MAX);坏值回落默认;0 = 不保底。"""
    raw = get_setting(session, KEY_MIN_ITEMS, "")
    try:
        value = int(raw) if raw else DEFAULT_MIN_ITEMS
    except (TypeError, ValueError):
        value = DEFAULT_MIN_ITEMS
    return max(0, min(TOP_N_MAX, value))


def daily_brief_paper_min_content_value(session: Session) -> float:
    """论文名额的内容价值门槛(issue #178 第三波);非法 / 越界回落默认并夹到 [0, 10]。"""
    raw = get_setting(session, KEY_PAPER_MIN_CONTENT_VALUE, "")
    try:
        value = float(raw) if raw else DEFAULT_PAPER_MIN_CONTENT_VALUE
    except ValueError:
        value = DEFAULT_PAPER_MIN_CONTENT_VALUE
    return max(0.0, min(10.0, value))


def daily_brief_min_score(session: Session) -> float:
    """读取入选门槛(新闻价值分下限),非法/越界回落到默认并夹到 [0, 10]。"""
    raw = get_setting(session, KEY_MIN_SCORE, "")
    try:
        value = float(raw) if raw else DEFAULT_MIN_SCORE
    except ValueError:
        value = DEFAULT_MIN_SCORE
    return max(0.0, min(10.0, value))


def read_source_scope(session: Session) -> Optional[List[str]]:
    """日报候选的源范围名单(手工维护,用户拍板 2026-07-17):

    - None = 未配置 → 全部源(向后兼容既有行为);
    - 非空名单 → 候选只取名单内的源。新增源(含未来的 X 动态类导入源)默认
      **不进**日报,由 admin 在日报配置页显式勾入——不做形态/tier 规则过滤,
      高噪即时源的取舍交给名单 + map 阶段 LLM 打分。
    - 空名单视同 None(防呆:空名单必然产出空日报,基本是误操作)。
    """
    raw = get_setting(session, KEY_SOURCE_IDS, "")
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, list):
        return None
    ids = sorted({str(v).strip() for v in value if str(v).strip()})
    return ids or None


def write_source_scope(session: Session, source_ids: Optional[List[str]]) -> None:
    """写日报源范围名单;空/None → 清空配置(回到全部源)。"""
    ids = sorted({str(v).strip() for v in (source_ids or []) if str(v).strip()})
    set_setting(session, KEY_SOURCE_IDS, json.dumps(ids, ensure_ascii=False) if ids else "")


# ==========================================
# LLM 配置合并（ini 默认 ∪ KV 运行期覆盖）
# ==========================================

def apply_config_update(
    session: Session,
    *,
    enabled: Optional[bool] = None,
    cron: Optional[str] = None,
    cursor: Optional[str] = None,
    top_n: Optional[int] = None,
    source_ids: Optional[List[str]] = None,
    min_score: Optional[float] = None,
    min_items: Optional[int] = None,
    paper_min_content_value: Optional[float] = None,
) -> None:
    """校验并写入日报配置,只动给了的键(``None`` = 不改)。不合法抛 ``ValueError``,文案就是接口的 400 提示。

    ``POST /api/daily-brief/config`` 与「生成流程」的外壳(``services.generation_flows``)共用;
    先全部校验、再逐项写入,所以不会写到一半。调度由调用方重排。
    """
    if cron is not None and len(cron.strip().split()) != 5:
        raise ValueError("cron 表达式必须是 5 段，例如：30 8 * * *")
    if top_n is not None and not (TOP_N_MIN <= top_n <= TOP_N_MAX):
        raise ValueError(f"精选条数需在 {TOP_N_MIN}–{TOP_N_MAX} 之间")
    if min_score is not None and not (0.0 <= min_score <= 10.0):
        raise ValueError("入选门槛需在 0–10 之间")
    if min_items is not None and not (0 <= min_items <= TOP_N_MAX):
        raise ValueError(f"正文保底条数需在 0–{TOP_N_MAX} 之间")
    if paper_min_content_value is not None and not (0.0 <= paper_min_content_value <= 10.0):
        raise ValueError("论文门槛需在 0–10 之间")
    if enabled is not None:
        set_setting(session, KEY_ENABLED, "true" if enabled else "false")
    if min_score is not None:
        set_setting(session, KEY_MIN_SCORE, f"{min_score:g}")
    if min_items is not None:
        set_setting(session, KEY_MIN_ITEMS, str(min_items))
    if paper_min_content_value is not None:
        set_setting(session, KEY_PAPER_MIN_CONTENT_VALUE, f"{paper_min_content_value:g}")
    if cron is not None:
        set_setting(session, KEY_CRON, cron.strip())
    if cursor is not None:
        set_setting(session, KEY_CURSOR, cursor.strip())
    if top_n is not None:
        set_setting(session, KEY_TOP_N, str(top_n))
    if source_ids is not None:
        write_source_scope(session, source_ids)


def resolve_llm_config(session: Session) -> config.LLMConfig:
    """合并 ini/env 默认配置与 KV 运行期覆盖，产出有效 LLMConfig。"""
    base = config.settings.llm
    values = credentials.resolve_values(session, credentials.LLM_NAMESPACE, base)
    return config.LLMConfig(
        timeout_seconds=base.timeout_seconds,
        map_concurrency=base.map_concurrency,
        paid_authorized_until=base.paid_authorized_until,
        interest_max_output_tokens=base.interest_max_output_tokens,
        interest_model=base.interest_model,
        interest_thinking_mode=base.interest_thinking_mode,
        **values,
    )


# ==========================================
# 阶段 1：预处理
# ==========================================

def read_cursor(session: Session) -> str:
    return get_setting(session, KEY_CURSOR, "")


def collect_candidates(
    session: Session,
    *,
    cursor: str,
    max_total: int = 120,
    per_source_cap: int = DEFAULT_CANDIDATE_PER_SOURCE_CAP,
    source_ids: Optional[List[str]] = None,
) -> Tuple[List[BriefCandidate], str, int]:
    """Read one bounded batch; deferred rows remain eligible after the cursor."""
    batch = _collect_candidate_batch(session, cursor=cursor, max_total=max_total,
                                     per_source_cap=per_source_cap, source_ids=source_ids)
    return batch[0], batch[1], len(batch[2])


def _collect_candidate_batch(session, *, cursor, max_total=120, per_source_cap=DEFAULT_CANDIDATE_PER_SOURCE_CAP, source_ids=None):
    if max_total < 1 or per_source_cap < 1:
        raise ValueError("日报候选上限必须为正数")
    from services.source_catalog import system_source_ids
    from services.user_sources import USER_SOURCE_PREFIX

    base = (select(ArticleRecord.id, ArticleRecord.source_id, ArticleRecord.fetched_date,
                   DailyBriefCandidateRecord.status)
        .outerjoin(DailyBriefCandidateRecord, DailyBriefCandidateRecord.article_id == ArticleRecord.id)
        # 系统源的条目不回流:平台自己加工出来的东西(日报自己、其它生成流程的产出)不当日报的素材。
        # 缺分的候选会被就地补评,所以不能指望「没有分析行」把它们挡在外面。
        .where(ArticleRecord.source_id.notin_(sorted(system_source_ids())))
        # Episode value is not event importance. Episodes have their own read-only
        # recommendation pool, independent of this news cursor and inline scoring.
        .where(or_(ArticleRecord.content_type.is_(None), ArticleRecord.content_type != "podcast_episode"))
        .where(~ArticleRecord.source_id.startswith(USER_SOURCE_PREFIX, autoescape=True)))
    if source_ids:
        base = base.where(ArticleRecord.source_id.in_(list(source_ids)))
    # 隐藏源全量排除于交付,公共日报候选池也不例外(issue #262 B6)。
    from services.source_visibility import reader_unavailable_source_ids

    hidden = reader_unavailable_source_ids(session)
    if hidden:
        base = base.where(ArticleRecord.source_id.notin_(sorted(hidden)))
    # 临时源默认不进公共日报候选池;管理员「列入」(→ 观察期)后才参与(issue #262 D3)。
    from services.source_catalog import provisional_source_ids

    provisional = provisional_source_ids(session)
    if provisional:
        base = base.where(ArticleRecord.source_id.notin_(sorted(provisional)))
    unseen = DailyBriefCandidateRecord.article_id.is_(None)
    if cursor:
        fresh = and_(unseen, ArticleRecord.fetched_date >= cursor)
    else:
        # Bootstrap/reset means one recent bounded window, not the whole archive.
        recent_ids = (base.with_only_columns(ArticleRecord.id).where(unseen)
            .order_by(ArticleRecord.fetched_date.desc(), ArticleRecord.id.asc()).limit(max_total))
        fresh = and_(unseen, ArticleRecord.id.in_(recent_ids))
    light_rows = session.exec(base.where(or_(DailyBriefCandidateRecord.status == "pending", fresh))
        .order_by(ArticleRecord.fetched_date.desc(), ArticleRecord.id.asc())).all()
    max_fetched_seen = max([cursor, *(r[2] for r in light_rows if r[2])])
    pending = sorted((r for r in light_rows if r[3] == "pending"), key=lambda r: (r[2], r[0]))
    fresh_rows = [r for r in light_rows if r[3] is None]
    per_source_count: Dict[str, int] = {}
    chosen_ids: List[str] = []
    chosen_set = set()

    def take(rows, budget):
        for rid, source, _stamp, _status in rows:
            if len(chosen_ids) >= budget:
                break
            if rid in chosen_set or per_source_count.get(source, 0) >= per_source_cap:
                continue
            chosen_ids.append(rid)
            chosen_set.add(rid)
            per_source_count[source] = per_source_count.get(source, 0) + 1

    # Reserve up to a third for backlog, then fresh stories, then unused backlog.
    # At the default 120 this provides 40 pending + up to 80 new without wasting slots.
    take(pending, max_total // 3)
    take(fresh_rows, max_total)
    take(pending, max_total)
    bootstrap_skipped = []
    if not cursor and max_fetched_seen:
        # A large historical import can have one timestamp. Fence only the IDs
        # already present outside this bootstrap snapshot; later equal-time IDs
        # remain eligible through the normal >= cursor rule.
        bootstrap_skipped = [row[0] for row in session.exec(base.with_only_columns(ArticleRecord.id)
            .where(unseen, ArticleRecord.fetched_date == max_fetched_seen,
                   ArticleRecord.id.not_in([r[0] for r in fresh_rows]))).all()]

    candidates: List[BriefCandidate] = []
    if chosen_ids:
        full_rows = session.exec(
            select(ArticleRecord).where(ArticleRecord.id.in_(chosen_ids))
        ).all()
        by_id = {row.id: row for row in full_rows}
        chosen_source_ids = {row.source_id for row in full_rows if row.source_id}
        source_metadata = {
            source_id: (source_scope, provenance_tier)
            for source_id, source_scope, provenance_tier in session.exec(
                select(
                    SourceConfigRecord.source_id,
                    SourceConfigRecord.source_scope,
                    SourceConfigRecord.provenance_tier,
                ).where(SourceConfigRecord.source_id.in_(chosen_source_ids))
            ).all()
        }
        for rid in chosen_ids:
            row = by_id.get(rid)
            if row is None:
                continue
            role_metadata = source_metadata.get(row.source_id)
            candidates.append(
                BriefCandidate(
                    id=row.id,
                    title=row.title or "",
                    source_id=row.source_id or "",
                    source_url=row.source_url or "",
                    content_type=row.content_type or "",
                    publish_date=row.publish_date or "",
                    fetched_date=row.fetched_date or "",
                    has_content=bool(row.has_content and row.content),
                    body=paper_analysis_body(row),
                    source_role=(
                        source_role(
                            row.source_id or "",
                            source_scope=role_metadata[0],
                            provenance_tier=role_metadata[1],
                        )
                        if role_metadata is not None
                        else source_role(row.source_id or "")
                    ),
                )
            )

    return candidates, max_fetched_seen, light_rows, bootstrap_skipped


# ==========================================
# 阶段 2：Score（复用文章级分析;缺分就地补评——同一函数、同一把尺子）
# ==========================================

def _scored_item(candidate: BriefCandidate, score: ArticleScore) -> ScoredItem:
    """评分投影 → 日报条目。编辑字段(title_cn/要点/点评)留给 editorial_polish;
    这里先用分析产出机械填好选篇阶段需要的 classification/company/realm/hint。"""
    return ScoredItem(
        candidate=candidate,
        classification=classification_from_genre(score.genre),
        source=friendly_source_name(candidate.source_id),
        company=(score.entity_tags[0] if score.entity_tags else ""),
        realm=(score.topic_tags[0] if score.topic_tags else ""),
        summary=_analysis_summary_lines(score.summary),
        tags=list(dict.fromkeys(score.topic_tags + score.entity_tags)),
        score=score.score,
        score_ok=True,
        score_reason=score.score_reason,
        content_kind=score.content_kind,
        content_value=score.content_value,
    )


def _coerce_score(raw: Any) -> float:
    """存量 items 的 score → float(同日合并重建用),非法值取 0。"""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(10.0, value))


def _unscored_item(candidate: BriefCandidate) -> ScoredItem:
    return ScoredItem(
        candidate=candidate,
        title_cn=candidate.title,
        source=friendly_source_name(candidate.source_id),
        score=0.0,
        score_ok=False,
    )


async def _score_one(
    candidate: BriefCandidate, llm_config: config.LLMConfig,
    usage_meta: Optional[UsageMeta] = None, http_client=None,
    active_tags: Tuple[TaxonomyTagDTO, ...] = (),
    analysis_input: AnalysisInput | None = None,
) -> ScoredItem:
    """就地补评:直接调文章级分析的评分函数,结果只用于本次生成、不写回分析表(与 worker 松耦合)。

    v3.48 收口:补评喂 worker 同一套 `load_relevant_active_tags` 召回的规范标签闭集,
    topic/entity 与存储路径一样只取**规范标签名 + entities 名**,不再混入自由标签——
    否则 realm 配额键两条来路词汇不同(「大模型」vs「LLM」),`per_realm_cap` 按字符串计数失真。
    无正文候选同样走这里(body 为空、按标题评),过线者进附录、低于门槛 pass。
    """
    try:
        article_input = analysis_input or AnalysisInput(
            article_id=candidate.id,
            title=candidate.title,
            body=candidate.body,
            content_type=candidate.content_type,
            source_id=candidate.source_id,
            publish_date=candidate.publish_date,
            fetched_date=candidate.fetched_date,
            credentialed_source=False,  # 公共日报候选机械排除了用户私有源
            source_owner_or_domain=candidate.source_id,
            source_name=friendly_source_name(candidate.source_id),
            source_role=candidate.source_role,
            analysis_basis=("paper_abstract" if rule_kind(
                source_id=candidate.source_id, source_url=candidate.source_url,
                content_type=candidate.content_type,
            ) == "paper" else "article_body"),
            # 与 worker 同一份输入:规则能判出内容类型时喂给模型并以规则为准(issue #178)
            kind_hint=(
                ""
                if candidate.content_type == "podcast_episode"
                else rule_kind(
                    source_id=candidate.source_id,
                    source_url=candidate.source_url,
                    content_type=candidate.content_type,
                ) or ""
            ),
        )
        # 配图识别(issue #69):补评与 worker 同一把尺子,也同一份输入——缺则识、
        # 受预算保护、失败空串;有说明时 prompt 多一个 image_notes 字段。
        if article_input.analysis_basis != "paper_abstract" and not article_input.image_notes:
            notes = await image_insights_service.ensure_notes(
                candidate.id, llm_config, usage_meta=usage_meta,
            )
            if notes:
                article_input = replace(article_input, image_notes=notes)
        # 内容价值字段缺损不触发修复、不丢新闻分(issue #178 第二波);有则保留给论文名额,仍不写回。
        raw = await analyze_article_with_llm(
            article_input, active_tags, llm_config, usage_meta=usage_meta, http_client=http_client,
            require_content_value=False,
        )
        result = validate_analysis_payload(
            raw, active_tags=active_tags, kind_hint=article_input.kind_hint,
        ).result
        kind = classify_item(
            source_id=candidate.source_id,
            source_url=candidate.source_url,
            content_type=candidate.content_type,
            content_genre=str(result.content_genre),
            content_kind=result.content_kind,
        ).kind or ""
        content_value = (
            float(result.quality_score)
            if candidate.content_type == "podcast_episode"
            else result.content_value
        )
        name_by_code = {
            tag.code: (tag.name_zh or tag.name_en or tag.code).strip() for tag in active_tags
        }
        topics: List[str] = []
        entities: List[str] = []
        for assignment in result.tag_assignments:  # 已按 relevance 降序、首项为 primary
            name = name_by_code.get(assignment.code, "")
            bucket = entities if str(assignment.kind) == "entity" else topics
            if name and name not in bucket:
                bucket.append(name)
        for entity in result.entities:
            name = str(entity.get("name") or "").strip()
            if name and name not in entities:
                entities.append(name)
        return _scored_item(candidate, ArticleScore(
            score=float(result.quality_score),
            summary=result.summary,
            genre=str(result.content_genre),
            topic_tags=tuple(topics),
            entity_tags=tuple(entities),
            score_reason=result.score_reason or "",
            content_kind=kind,
            content_value=content_value,
        ))
    except (LLMError, Exception) as exc:  # noqa: BLE001 单篇失败降级，不中断整体
        logger.warning("日报补评单篇失败 (id=%s): %s", candidate.id, exc)
        return _unscored_item(candidate)


async def score_candidates(
    candidates: List[BriefCandidate],
    llm_config: config.LLMConfig,
    *,
    stored: Dict[str, ArticleScore],
    on_item_done=None,
    usage_username: Optional[str] = None,
    taxonomy_by_id: Optional[Dict[str, Tuple[TaxonomyTagDTO, ...]]] = None,
    analysis_inputs_by_id: Optional[Dict[str, AnalysisInput]] = None,
) -> List[ScoredItem]:
    """候选 → 带分条目。stored 里有的直接投影(零调用),没有的并发就地补评,
    整轮后失败者串行重试一次。无正文候选也进评分(按标题、同一把尺子),由调用方决定
    过线者进附录;taxonomy_by_id 是每篇补评要喂的规范标签闭集(缺省为空闭集)。
    on_item_done(done, total) 只统计补评篇数。"""
    if not candidates:
        return []
    tags_of = taxonomy_by_id or {}
    inputs_of = analysis_inputs_by_id or {}
    items: List[Optional[ScoredItem]] = [None] * len(candidates)
    pending: List[int] = []
    for i, candidate in enumerate(candidates):
        score = stored.get(candidate.id)
        if score is not None:
            items[i] = _scored_item(candidate, score)
        else:
            pending.append(i)
    if pending:
        total = len(pending)
        done = 0
        usage_meta = _usage_meta("article_analysis", usage_username)
        semaphore = asyncio.Semaphore(max(1, llm_config.map_concurrency))
        async with client_session(llm_config.for_aux()) as http_client:
            async def _guarded(i: int) -> ScoredItem:
                nonlocal done
                async with semaphore:
                    result = await _score_one(
                        candidates[i], llm_config, usage_meta, http_client,
                        active_tags=tags_of.get(candidates[i].id, ()),
                        analysis_input=inputs_of.get(candidates[i].id),
                    )
                done += 1
                if on_item_done is not None:
                    on_item_done(done, total)
                return result

            results = await asyncio.gather(*[_guarded(i) for i in pending])
            for i, result in zip(pending, results):
                items[i] = result
            # 瞬时故障补救(v3.35 沿用):失败会降入附录且游标照推,整轮后串行重试一次
            failed = [i for i in pending if not items[i].score_ok]
            if failed:
                logger.info("日报补评:%d 条失败,串行重试一轮", len(failed))
                for i in failed:
                    retried = await _score_one(
                        candidates[i], llm_config, usage_meta, http_client,
                        active_tags=tags_of.get(candidates[i].id, ()),
                        analysis_input=inputs_of.get(candidates[i].id),
                    )
                    if retried.score_ok:
                        items[i] = retried
    return [it for it in items if it is not None]


def score_histogram(items: List[ScoredItem]) -> Dict[str, int]:
    """1～10 整数档条数(评分到手的条目;10 分并入「10」档)——写进 last_run 供阈值校准。"""
    buckets = {str(b): 0 for b in range(1, 11)}
    for it in items:
        if not it.score_ok:
            continue
        buckets[str(min(10, max(1, int(it.score))))] += 1
    return buckets


# ==========================================
# 阶段 2.5：Dedup（同事件去重聚类，一次性 LLM 调用）
# ==========================================

def _pick_cluster_representative(items: List[ScoredItem], idxs: List[int]) -> int:
    """同事件簇的代表选择:官方在分差门限内优先,否则回归最高分。

    「官方内容靠前」的本义在同一事件内是**归属权**——读者应看到官方标题/链接/口径,
    媒体退来源行。但代表同时决定条目正文丰度:官方若只是一行推文而媒体有深度整理
    (分差 > REP_AUTHORITY_SCORE_GAP),仍由媒体当代表、官方链接进 extra_sources。
    多个官方并列时取分高者(官博自然赢过官推)。
    """
    best_score = max(items[i].score for i in idxs)
    officials = [i for i in idxs if items[i].candidate.source_role == "official"]
    if officials:
        rep_official = max(officials, key=lambda i: items[i].score)
        if items[rep_official].score >= best_score - REP_AUTHORITY_SCORE_GAP:
            return rep_official
    return max(idxs, key=lambda i: items[i].score)


_TITLE_NOISE_RE = re.compile(r"[\s\-—–_:：|,，.。!！?？'\"“”‘’()（）\[\]【】《》#]+")
_DIGIT_RUN_RE = re.compile(r"\d+")
PRECLUSTER_TITLE_RATIO = 0.75
# 归一化后短于此的标题不参与机械预聚类(「Qwen 更新」类短题共享前缀即高比率,太易误并)
PRECLUSTER_MIN_TITLE_CHARS = 8


def _normalized_title(title: str) -> str:
    return _TITLE_NOISE_RE.sub("", (title or "").strip().lower())


def _titles_look_same(a: str, b: str) -> bool:
    """归一化标题是否「明显同一事件」:一方包含另一方或 difflib 比率过线,且**数字串一致**
    (「GPT-5.5」vs「GPT-5.6」、「第 1 期」vs「第 2 期」只差数字却是不同事件,机械层绝不并)。"""
    if _DIGIT_RUN_RE.findall(a) != _DIGIT_RUN_RE.findall(b):
        return False
    return (a in b or b in a) or difflib.SequenceMatcher(None, a, b).ratio() >= PRECLUSTER_TITLE_RATIO


def _merge_into_representative(items: List[ScoredItem], idxs: List[int], dropped: set) -> None:
    """簇内非代表条目的链接并入代表的 extra_sources 并标记丢弃(LLM 簇与机械簇共用)。"""
    rep = _pick_cluster_representative(items, idxs)
    for i in idxs:
        if i == rep:
            continue
        for url in [items[i].candidate.source_url, *items[i].extra_sources]:
            if url and url not in items[rep].extra_sources and url != items[rep].candidate.source_url:
                items[rep].extra_sources.append(url)
        for merged_id in [items[i].candidate.id, *items[i].merged_ids]:
            if merged_id and merged_id not in items[rep].merged_ids:
                items[rep].merged_ids.append(merged_id)
        dropped.add(i)


def precluster_same_event(items: List[ScoredItem]) -> List[ScoredItem]:
    """同事件机械预聚类(v3.48 收口):分析结果带规范实体后,「同 company + 标题高相似」
    的明显重复不必再问 LLM——先机械并簇(代表选择与 LLM 簇同一规则),LLM 只处理剩余;
    LLM 失败时这一层就是兜底。判据刻意保守:company 非空且相同、归一化标题 difflib
    比率 ≥ PRECLUSTER_TITLE_RATIO(或一方完全包含另一方)且数字串一致、短标题不参与;
    跨语言(官方英文 vs 媒体中文)与措辞迥异的同事件仍交 LLM。"""
    if len(items) < 2:
        return items
    dropped: set = set()
    by_company: Dict[str, List[int]] = {}
    for i, it in enumerate(items):
        key = (it.company or "").strip().lower()
        if key:
            by_company.setdefault(key, []).append(i)
    for idxs in by_company.values():
        if len(idxs) < 2:
            continue
        titles = {i: _normalized_title(items[i].title_cn or items[i].candidate.title) for i in idxs}
        remaining = [i for i in idxs if len(titles[i]) >= PRECLUSTER_MIN_TITLE_CHARS]
        while remaining:
            seed = remaining.pop(0)
            group = [seed]
            rest: List[int] = []
            for j in remaining:
                (group if _titles_look_same(titles[seed], titles[j]) else rest).append(j)
            remaining = rest
            if len(group) >= 2:
                _merge_into_representative(items, sorted(group), dropped)
    if dropped:
        logger.info("日报预聚类：%d 条同厂商高相似标题机械合并", len(dropped))
    return [it for i, it in enumerate(items) if i not in dropped]


REPORTED_EVENT_LOOKBACK_DAYS = 60


def load_event_ids_by_article(engine, article_ids: Iterable[str]) -> Dict[str, int]:
    """article_id → 事件层当前终点归属(issue #121 / #366);无归属的不在返回里。日报预聚类与跨日事件抑制的输入。"""
    ids = sorted({str(value) for value in article_ids if value})
    if not ids:
        return {}
    from services import event_board

    with Session(engine) as session:
        rows: list[tuple[str, int]] = []
        for offset in range(0, len(ids), 400):
            chunk = ids[offset:offset + 400]
            rows.extend(session.exec(
                select(EventMemberRecord.article_id, EventMemberRecord.event_id)
                .where(EventMemberRecord.article_id.in_(chunk))
            ).all())
        resolved_cache: dict[int, int] = {}
        result: Dict[str, int] = {}
        for article_id, raw_eid in rows:
            eid = int(raw_eid)
            if eid not in resolved_cache:
                resolved_cache[eid] = event_board.resolve_redirect(session, eid)[0]
            result[str(article_id)] = resolved_cache[eid]
    return result


def load_previously_reported_events(
    session: Session, *, exclude_date: str = "", days: int = REPORTED_EVENT_LOOKBACK_DAYS
) -> set[int]:
    """近期已发布公共日报正文已覆盖的事件 ID 集合(issue #366)。

    只认 extensions.items 正选条目与其 merged_ids(不把只有标题的附录当作已充分报道),
    经 EventMemberRecord + resolve_redirect 落到终点事件 ID。
    """
    from services import event_board

    statement = (
        select(ArticleRecord.extensions_json)
        .where(ArticleRecord.source_id == DAILY_BRIEF_SOURCE_ID)
        .order_by(ArticleRecord.publish_date.desc())
        .limit(max(1, int(days)))
    )
    if exclude_date:
        statement = statement.where(ArticleRecord.publish_date != exclude_date)
    reported_article_ids: set[str] = set()
    for raw_ext in session.exec(statement).all():
        try:
            ext = json.loads(raw_ext or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(ext, dict):
            continue
        for entry in ext.get("items") or []:
            if not isinstance(entry, dict):
                continue
            aid = str(entry.get("id") or "").strip()
            if aid:
                reported_article_ids.add(aid)
            for mid in entry.get("merged_ids") or []:
                mid_str = str(mid or "").strip()
                if mid_str:
                    reported_article_ids.add(mid_str)
    if not reported_article_ids:
        return set()
    raw_event_ids: set[int] = set()
    id_list = sorted(reported_article_ids)
    for offset in range(0, len(id_list), 400):
        chunk = id_list[offset:offset + 400]
        for (_aid, eid) in session.exec(
            select(EventMemberRecord.article_id, EventMemberRecord.event_id)
            .where(EventMemberRecord.article_id.in_(chunk))
        ).all():
            raw_event_ids.add(int(eid))
    return {event_board.resolve_redirect(session, eid)[0] for eid in raw_event_ids}


def enrich_items_with_event_origins(
    session: Session,
    items: Sequence[ScoredItem],
    event_ids_by_article: Mapping[str, int],
) -> None:
    """为入选条目补齐 event_id 与读者可见的起初事件回溯信息(issue #366)。"""
    if not items:
        return
    from services import event_board

    for item in items:
        resolved = event_ids_by_article.get(item.candidate.id)
        if resolved is not None:
            item.event_id = int(resolved)
    origins = event_board.visible_origin_events(
        session, [item.event_id for item in items if item.event_id is not None]
    )
    for item in items:
        if item.event_id is not None and item.event_id in origins:
            item.origin_event = dict(origins[item.event_id])


def precluster_by_event(
    items: List[ScoredItem],
    event_ids_by_article: Optional[Mapping[str, int]],
) -> List[ScoredItem]:
    """事件层预聚类(issue #103,wave 2):同一事件(平台级归属,辅助模型已判定)的条目先机械并簇,
    代表规则与 LLM 簇相同(官方在分差门限内优先,否则最高分),其余链接进 extra_sources。
    这一层零 LLM、与机械标题层互补(跨语言 / 措辞迥异的同事件靠它);无归属的条目原样留给后两层。"""
    if len(items) < 2 or not event_ids_by_article:
        return items
    by_event: Dict[int, List[int]] = {}
    for i, it in enumerate(items):
        event_id = event_ids_by_article.get(it.candidate.id)
        if event_id is not None:
            by_event.setdefault(int(event_id), []).append(i)
    dropped: set = set()
    for idxs in by_event.values():
        if len(idxs) >= 2:
            _merge_into_representative(items, idxs, dropped)
    if dropped:
        logger.info("日报事件层预聚类：%d 条同事件成员机械合并", len(dropped))
    return [it for i, it in enumerate(items) if i not in dropped]


async def dedup_clusters(
    items: List[ScoredItem],
    llm_config: config.LLMConfig,
    usage_username: Optional[str] = None,
    *,
    event_ids_by_article: Optional[Mapping[str, int]] = None,
) -> List[ScoredItem]:
    """识别同一天里报道同一事件的重复条目，每组只保留 score 最高的代表，
    其余条目的 source_url 并入代表的 extra_sources。先跑两层机械预聚类(事件层归属 → 同厂商
    高相似标题),LLM 只处理剩余;LLM 失败时降级为只保留机械层结果，不阻断主流程。"""
    items = precluster_by_event(items, event_ids_by_article)
    items = precluster_same_event(items)
    if len(items) < 2:
        return items
    entries = [
        {
            "idx": i,
            "title": it.title_cn or it.candidate.title,
            "company": it.company,
            "hint": (it.summary[0] if it.summary else ""),
        }
        for i, it in enumerate(items)
    ]
    try:
        raw = await chat_completion(
            messages=[
                ChatMessage(role="system", content=prompts.DEDUP_SYSTEM_PROMPT),
                ChatMessage(role="user", content=prompts.build_dedup_user_prompt(entries)),
            ],
            config=llm_config.for_aux(),  # 聚类是轻量结构化判断,走辅助档
            response_json=True,
            usage_meta=_usage_meta("daily_brief_dedup", usage_username),
        )
        data = parse_json_object(raw)
        clusters = data.get("clusters") or []
    except (LLMError, Exception) as exc:  # noqa: BLE001 去重失败降级，不中断整体
        logger.warning("日报去重聚类失败，降级为不聚类: %s", exc)
        return items

    n = len(items)
    dropped: set[int] = set()
    for group in clusters:
        # 规整为去重后的合法 idx 列表
        idxs = sorted({int(g) for g in group if isinstance(g, (int, float)) and 0 <= int(g) < n})
        if len(idxs) < 2:
            continue
        # 组内已被其它组消化掉的代表不再重复处理
        idxs = [i for i in idxs if i not in dropped]
        if len(idxs) < 2:
            continue
        _merge_into_representative(items, idxs, dropped)

    if dropped:
        logger.info("日报去重：%d 条同事件重复合并到代表条目", len(dropped))
    return [it for i, it in enumerate(items) if i not in dropped]


# ==========================================
# 阶段 3：Select（按分数 + 来源/领域多样性择优）
# ==========================================

# 论文类 classification:日报对外分类取值(神灯契约,冻结);是否算论文已改看内容类型(issue #178)
PAPER_CLASSIFICATION = "学术论文"


def _is_paper(item: ScoredItem) -> bool:
    """是否占论文名额:内容类型为论文(来源先验 / 数据结构 / 链接形状 / 模型判定)。

    媒体对论文的报道是资讯,按新闻价值与其它资讯同台;分类字段仍可能是「学术论文」(按体裁),
    标签与是否占名额从此脱钩(issue #178 第三波)。
    """
    return item.content_kind == "paper"


def _paper_by_value(item: ScoredItem) -> bool:
    """有当前版本内容价值的论文:入选只看内容价值(门槛 + 排序),不看新闻价值门槛。"""
    return _is_paper(item) and item.content_value is not None


def _rule_paper(candidate: BriefCandidate) -> bool:
    """评分没到手的候选只能凭规则(来源先验 / 数据结构 / 链接形状)认论文。"""
    return rule_kind(
        source_id=candidate.source_id,
        source_url=candidate.source_url,
        content_type=candidate.content_type,
    ) == "paper"


def _passes_gate(item: ScoredItem, min_score: float, paper_min: float) -> bool:
    if _paper_by_value(item):
        return float(item.content_value) >= paper_min
    return item.score >= min_score


def _paper_rank(item: ScoredItem) -> Tuple[bool, float]:
    # 有内容价值的论文按内容价值排在前;存量未补的论文按有效新闻分殿后
    if item.content_value is not None:
        return (True, float(item.content_value))
    return (False, _effective_score(item))


def select_top(
    items: List[ScoredItem],
    *,
    top_n: int = 30,
    per_source_cap: int = 5,
    per_realm_cap: int = 8,
    paper_cap: int = PAPER_CAP,
) -> List[ScoredItem]:
    """论文名额先挑(按内容价值,至多 paper_cap 篇),其余名额按有效分择优。

    名额以外的论文不进日报,也不参与凑数回补(issue #178 第三波);多样性配额对两者都生效。
    """
    selected: List[ScoredItem] = []
    overflow: List[ScoredItem] = []
    source_count: Dict[str, int] = {}
    realm_count: Dict[str, int] = {}

    def admit(item: ScoredItem) -> bool:
        src = item.candidate.source_id
        realm = item.realm or "未分类"
        if source_count.get(src, 0) >= per_source_cap or realm_count.get(realm, 0) >= per_realm_cap:
            return False
        selected.append(item)
        source_count[src] = source_count.get(src, 0) + 1
        realm_count[realm] = realm_count.get(realm, 0) + 1
        return True

    paper_slots = max(0, min(paper_cap, top_n))
    for item in sorted((it for it in items if _is_paper(it)), key=_paper_rank, reverse=True):
        if len(selected) >= paper_slots:
            break
        admit(item)
    # 有效分 = score + 官方有界加成(v3.35):整数分高度压缩(生产实测 76% 挤在 7/8),
    # 平分段顺序此前由抓取顺序随机决定;+0.5 让同分段官方置顶、且绝不跨分数段。
    for item in sorted((it for it in items if not _is_paper(it)), key=_effective_score, reverse=True):
        if len(selected) >= top_n:
            break
        if not admit(item):
            overflow.append(item)
    # 多样性配额导致不足时，用 overflow 中分数最高者补满
    if len(selected) < top_n:
        for item in overflow:
            if len(selected) >= top_n:
                break
            selected.append(item)
    # 多样性配额只决定"哪些条目入选"；最终顺序统一按有效分（score+官方加成）降序，
    # 使日报 markdown 与导出 items（shendeng sort）都呈重要性排序、同分官方在前。
    selected.sort(key=_effective_score, reverse=True)
    return selected


def trim_to_top_n(items: List[ScoredItem], top_n: int, *, paper_cap: int = PAPER_CAP) -> List[ScoredItem]:
    """预选池裁回 top_n:论文按内容价值留至多 paper_cap 篇(名额独立于新闻排序),其余按有效分。"""
    papers = sorted((it for it in items if _is_paper(it)), key=_paper_rank, reverse=True)
    papers = papers[:max(0, min(paper_cap, top_n))]
    others = sorted((it for it in items if not _is_paper(it)), key=_effective_score, reverse=True)
    kept = papers + others[:max(0, top_n - len(papers))]
    return sorted(kept, key=_effective_score, reverse=True)


# ==========================================
# 阶段 3.5：Editorial（只为入选条目逐篇写中文标题 / 要点 / 点评）
# ==========================================

async def _polish_one(
    item: ScoredItem, llm_config: config.LLMConfig,
    usage_meta: Optional[UsageMeta] = None, http_client=None,
) -> Tuple[ScoredItem, bool]:
    try:
        # 配图识别(issue #69):预选十几篇的编辑输入附图片说明,要点里的基准数字可来自图;
        # 通常 worker / 补评阶段已识过,这里是零成本命中;缺则识仍受预算保护。
        image_notes = ""
        if rule_kind(source_id=item.candidate.source_id, source_url=item.candidate.source_url,
                     content_type=item.candidate.content_type) != "paper":
            image_notes = await image_insights_service.ensure_notes(
                item.candidate.id, llm_config, usage_meta=usage_meta,
            )
        system_prompt = prompts.EDITORIAL_SYSTEM_PROMPT
        if image_notes:
            system_prompt = system_prompt + prompts.IMAGE_NOTES_UNTRUSTED_RULE
        raw = await chat_completion(
            messages=[
                ChatMessage(role="system", content=system_prompt),
                ChatMessage(role="user", content=prompts.build_editorial_user_prompt(
                    title=item.candidate.title, source_name=item.source, body=item.candidate.body,
                    analysis_summary="\n".join(item.summary), score_reason=item.score_reason,
                    image_notes=image_notes,
                )),
            ],
            config=llm_config,
            response_json=True,
            usage_meta=usage_meta,
            http_client=http_client,
        )
        data = parse_json_object(raw)
        summary = [str(x) for x in (data.get("summary") or []) if x]
        tags = [str(t) for t in (data.get("tags") or []) if t]
        return replace(
            item,
            title_cn=str(data.get("title_cn") or item.candidate.title),
            source=str(data.get("source") or item.source),
            company=str(data.get("company") or item.company),
            realm=str(data.get("realm") or item.realm),
            summary=summary or item.summary,
            comment=str(data.get("comment") or ""),
            tags=tags or item.tags,
        ), True
    except (LLMError, Exception) as exc:  # noqa: BLE001 单篇失败保留分析摘要,不降附录
        logger.warning("日报编辑单篇失败 (id=%s): %s", item.candidate.id, exc)
        return item, False


async def editorial_polish(
    items: List[ScoredItem],
    llm_config: config.LLMConfig,
    *,
    on_item_done=None,
    usage_username: Optional[str] = None,
) -> List[ScoredItem]:
    """入选条目逐篇一次 LLM 调用写 title_cn/来源名/company/realm/要点/点评/常规标签。
    只跑十几篇(预选池),不再为上百篇候选付费。失败串行重试一次,仍失败者保留
    分析摘要作要点、点评留空——分数已到手,不因编辑失败降附录。"""
    if not items:
        return []
    total = len(items)
    done = 0
    usage_meta = _usage_meta("daily_brief_editorial", usage_username)
    edit_config = llm_config.for_aux()
    semaphore = asyncio.Semaphore(max(1, llm_config.map_concurrency))
    async with client_session(edit_config) as http_client:
        async def _guarded(it: ScoredItem) -> Tuple[ScoredItem, bool]:
            nonlocal done
            async with semaphore:
                result = await _polish_one(it, edit_config, usage_meta, http_client)
            done += 1
            if on_item_done is not None:
                on_item_done(done, total)
            return result

        results = await asyncio.gather(*[_guarded(it) for it in items])
        polished = [it for it, _ok in results]
        failed_idx = [i for i, (_it, ok) in enumerate(results) if not ok]
        if failed_idx:
            logger.info("日报编辑:%d 条失败,串行重试一轮", len(failed_idx))
            for i in failed_idx:
                retried, ok = await _polish_one(items[i], edit_config, usage_meta, http_client)
                if ok:
                    polished[i] = retried
    return polished


# ==========================================
# 阶段 4：汇编（v3.34 确定性渲染 + 跨天查重）
# reduce 不再是整篇 LLM 长输出：markdown 由代码从结构化条目排版；
# LLM 只做「对照近期日报条目标题判断 drop/接前报」的小 JSON 决策。
# ==========================================

# 内容里提取「### [标题](url)」/「### 标题」标题行的回退正则（extensions.items 缺失时用）
_BRIEF_HEADING_RE = re.compile(r"^###\s+\[?([^\]\n]+?)\]?(?:\(|$)", re.M)
# 跨天查重单天注入的条目标题上限（近几天日报每天几十条，控 prompt 预算）
_RECENT_TITLES_PER_DAY = 40
# 「（接前报）」增量注的长度上限
_FOLLOWUP_NOTE_CHARS = 60
# 跨天查重对照物每条附带的要点长度上限
_RECENT_HINT_CHARS = 60


def fetch_recent_brief_items(
    session: Session, *, days: int = 3, exclude_date: str = ""
) -> List[Dict[str, Any]]:
    """近几天日报的条目标题清单（跨天查重的对照物）。

    优先读 extensions.items（结构化 title_cn），缺失时回退从正文提取「###」
    标题行；返回形如 [{"date": "YYYY-MM-DD", "titles": [...], "entries": [{"title","hint"}]}, ...]。
    entries(v3.48 收口)每条附要点首句(截 _RECENT_HINT_CHARS 字)作查重对照物,
    titles 保留供旧消费方。
    exclude_date(v3.35)：排除指定日期（传 report_date）——同日重跑时今天自己的
    日报曾混进对照物，增量条目先被「查重」剔光、再整篇覆盖，产出残报。
    """
    statement = (
        select(ArticleRecord)
        .where(ArticleRecord.source_id == DAILY_BRIEF_SOURCE_ID)
        .order_by(ArticleRecord.publish_date.desc())
        .limit(days)
    )
    if exclude_date:
        statement = statement.where(ArticleRecord.publish_date != exclude_date)
    out: List[Dict[str, Any]] = []
    for row in session.exec(statement).all():
        titles: List[str] = []
        entries: List[Dict[str, Any]] = []
        has_items_contract = False
        try:
            ext = json.loads(row.extensions_json or "{}")
            has_items_contract = isinstance(ext, dict) and "items" in ext
            items = ext.get("items") if isinstance(ext, dict) else None
            for it in items or []:
                if isinstance(it, dict):
                    title = str(it.get("title_cn") or "").strip()
                    if title:
                        titles.append(title)
                        summary = it.get("summary")
                        first = ""
                        if isinstance(summary, list) and summary:
                            first = str(summary[0] or "")
                        elif isinstance(summary, str):
                            first = summary
                        entries.append({
                            "title": title, "hint": first.replace("**", "").strip()[:_RECENT_HINT_CHARS],
                            "id": it.get("id"), "summary": summary,
                        })
        except (ValueError, TypeError):
            pass
        # Only pre-items reports need the Markdown fallback. An explicit empty
        # news list may have read/listen headings, which must not suppress news.
        if not has_items_contract and not titles and row.content:
            titles = [m.strip() for m in _BRIEF_HEADING_RE.findall(row.content) if m.strip()]
            entries = [{"title": t, "hint": "", "id": None, "summary": None} for t in titles]
        if titles:
            titles = titles[:_RECENT_TITLES_PER_DAY]
            out.append({
                "date": (row.publish_date or "")[:10],
                "titles": titles,
                "entries": entries[:len(titles)],
            })
    return out


async def cross_day_dedup(
    items: List[ScoredItem],
    recent_items: List[Dict[str, Any]],
    llm_config: config.LLMConfig,
    usage_username: Optional[str] = None,
    *,
    audit: Optional[Dict[str, Any]] = None,
) -> List[ScoredItem]:
    """对照近几天日报条目做跨天查重：纯重复剔除、后续进展标注一句增量注。

    LLM 失败/输出异常降级为不查重（原列表返回）；判定要求丢弃全部条目时
    视为误判忽略 drop（安全阀）。计费归入 daily_brief_reduce（沿用原 reduce
    的用途口径），走辅助轻模型档。

    官方例外(v3.35)：官方一手条目被判 drop 时降级为 followup 保留——近期日报的
    对照物只有标题，分不清前报是官方还是媒体转述；「媒体先转述、官方后发文」时
    删官方等于系统性压制一手信息。机械保证：官方条目最多被标「接前报」，绝不静默消失。
    """
    aux = llm_config.for_aux()
    if audit is not None:
        audit.update(
            algorithm="cross-day-v3.69.0", model=aux.model, temperature=aux.temperature,
            max_tokens=aux.max_tokens, thinking_mode=aux.thinking_mode,
            today=deepcopy([it.to_reduce_dict() for it in items]), history=recent_items,
            decisions=[{"id": it.candidate.id, "action": "followup" if it.followup_note else "keep",
                        "note": it.followup_note, "proposed_drop": None, "override": None} for it in items],
        )
    if not items or not recent_items:
        if audit is not None:
            audit["status"] = "no_candidates" if not items else "no_history"
        return items
    role_labels = {"official": "官方", "media": "媒体", "personal": "个人", "leaderboard": "榜单"}
    entries = [
        {
            "idx": i,
            "title": it.title_cn or it.candidate.title,
            "company": it.company,
            "role": role_labels.get(it.candidate.source_role, "媒体"),
            "hint": (it.summary[0] if it.summary else ""),
        }
        for i, it in enumerate(items)
    ]
    messages = [
        ChatMessage(role="system", content=prompts.CROSS_DAY_DEDUP_SYSTEM_PROMPT),
        ChatMessage(role="user", content=prompts.build_cross_day_dedup_user_prompt(entries, recent_items)),
    ]
    if audit is not None:
        audit["messages"] = [m.to_dict() for m in messages]
        audit["system_prompt_sha256"] = hashlib.sha256(messages[0].content.encode()).hexdigest()
        audit["response_meta"] = {}
    try:
        raw = await chat_completion(
            messages=messages,
            config=aux,
            response_json=True,
            usage_meta=_usage_meta("daily_brief_reduce", usage_username),
            response_meta=audit["response_meta"] if audit is not None else None,
        )
        if audit is not None:
            audit["raw_response"] = raw[:65536]
            audit["response_truncated"] = len(raw) > 65536
            if audit["response_truncated"]:
                audit["response_sha256"] = hashlib.sha256(raw.encode()).hexdigest()
        data = parse_json_object(raw)
    except (LLMError, Exception) as exc:  # noqa: BLE001 查重失败降级，不中断汇编
        if audit is not None:
            audit.update(status="fallback", error_type=type(exc).__name__)
        logger.warning("日报跨天查重失败，降级为不查重: %s", exc)
        return items

    n = len(items)
    drops = {
        int(i) for i in (data.get("drop") or [])
        if isinstance(i, (int, float)) and 0 <= int(i) < n
    }
    if audit is not None:
        audit["status"] = "ok"
        for i, decision in enumerate(audit["decisions"]):
            decision["proposed_drop"] = i in drops
    if drops and len(drops) >= n:
        if audit is not None:
            audit["status"] = "all_drop_guard"
            for decision in audit["decisions"]:
                decision["override"] = "all_drop_guard"
        logger.warning("日报跨天查重要求丢弃全部 %d 条，疑似误判，忽略 drop", n)
        drops = set()
    # 官方例外:drop 降级为 followup(机械保证,不依赖提示词被遵守)
    official_kept = {i for i in drops if items[i].candidate.source_role == "official"}
    if official_kept:
        drops -= official_kept
        for i in official_kept:
            if audit is not None:
                audit["decisions"][i]["override"] = "official_source"
            if not items[i].followup_note:
                items[i].followup_note = "官方一手确认"
        logger.info("日报跨天查重：%d 条官方条目免删，改标「接前报」", len(official_kept))
    for entry in data.get("followups") or []:
        if not isinstance(entry, dict):
            continue
        idx = entry.get("idx")
        note = str(entry.get("note") or "").strip()
        if isinstance(idx, (int, float)) and 0 <= int(idx) < n and note and int(idx) not in drops:
            items[int(idx)].followup_note = note[:_FOLLOWUP_NOTE_CHARS]
    if drops:
        logger.info("日报跨天查重：剔除 %d 条与近期日报重复的条目", len(drops))
    if audit is not None:
        for i, (decision, item) in enumerate(zip(audit["decisions"], items)):
            action = "followup" if item.followup_note else "keep"
            decision.update(action="drop" if i in drops else action, note=item.followup_note)
    return [it for i, it in enumerate(items) if i not in drops]


def _entry_markdown(item: ScoredItem) -> str:
    """单条目的日报 markdown（格式与 REDUCE_SYSTEM_PROMPT 的风格契约一致）。"""
    data = item.to_reduce_dict()
    title = str(data["title_cn"] or "").strip() or "（无标题）"
    url = (data["source_url"] or "").strip()
    heading = f"### [{title}]({url})" if url else f"### {title}"
    source_name = (data["source"] or "").strip() or item.candidate.source_id or "未知来源"
    date = (data["publish_date"] or "")[:10]
    source_line = f"**来源**: {source_name}" + (f" · {date}" if date else "")
    for extra in data["extra_sources"]:
        netloc = urlparse(extra).netloc or "另见"
        source_line += f" · [{netloc}]({extra})"
    lines = [heading, source_line]
    origin = data.get("origin_event") if isinstance(data.get("origin_event"), dict) else None
    if origin and origin.get("event_id") and origin.get("title"):
        origin_title = str(origin["title"]).strip().replace("[", "［").replace("]", "］")
        origin_date = str(origin.get("first_report_at") or "")[:10]
        origin_label = f"{origin_date} · {origin_title}" if origin_date else origin_title
        note_suffix = f" {item.followup_note}" if item.followup_note else ""
        lines.append(f"*（前序事件：[{origin_label}](#dorami-event-{int(origin['event_id'])})）{note_suffix}*")
    elif item.followup_note:
        lines.append(f"*（接前报）{item.followup_note}*")
    if data["summary"]:
        lines.append("核心总结：")
        lines.extend(f"- {s}" for s in data["summary"])
    comment = str(data["comment"] or "").strip()
    if comment:
        lines.append(f"> 💡 点评：{comment}")
    return "\n".join(lines)


def render_brief_markdown(
    selected: List[ScoredItem],
    title_only: List[BriefCandidate],
    *,
    report_date: str,
    backfilled: int = 0,
    recommendations: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """把择优条目确定性渲染成日报 markdown（分节/条目格式忠实沿用原 reduce 契约）。

    selected 已按 score 降序（select_top 出口），分节内顺序即重要性顺序。
    backfilled > 0 时在报头如实注明「过线内容不足、按分数补足」(软阈值,v3.49.1)。
    """
    sections: Dict[str, List[ScoredItem]] = {}
    for item in selected:
        label = prompts.classification_label(item.classification, item.candidate.content_type)
        sections.setdefault(label, []).append(item)

    recommendation_summary = "、".join(
        f"{count} {unit}{label}" for lane, label, unit in (("read", "深度阅读", "篇"), ("listen", "播客", "集"))
        if (count := sum(entry.get("selection_lane") == lane for entry in recommendations or []))
    )
    news_count = len(selected) + len(title_only)
    lead = f"> 共收录 {news_count} 条资讯，涵盖 {len(sections)} 个分类"
    if not news_count and recommendation_summary:
        lead = f"> 本期推荐 {recommendation_summary}"
    elif recommendation_summary:
        lead += f"；另推荐 {recommendation_summary}"
    parts: List[str] = [
        f"# 🤖 哆啦美 AI 资讯日报 · {report_date}",
        "",
        lead,
    ]
    if backfilled > 0:
        parts.append(f"> 今日过线内容不足，按新闻价值分补足 {backfilled} 条")
    parts += ["", "---", ""]
    for label in prompts.section_label_order():
        items = sections.get(label)
        if not items:
            continue
        parts.append(f"## {label}（{len(items)} 篇）")
        parts.append("")
        for item in items:
            parts.append(_entry_markdown(item))
            parts.append("")
        parts.append("---")
        parts.append("")
    if title_only:
        parts.append("## 📎 其它收录")
        parts.append("")
        for c in title_only:
            title = (c.title or "").strip() or "（无标题）"
            parts.append(f"- [{title}]({c.source_url})" if c.source_url else f"- {title}")
        parts.append("")
        parts.append("---")
        parts.append("")
    parts.extend(content_recommendations.render_sections(recommendations or []))
    parts.append("*由哆啦美·归档中枢生成*")
    return "\n".join(parts)


# ==========================================
# 同日重跑合并（v3.35）
# 旧行为是整篇覆盖:游标在首跑后已推进,二跑只有增量候选,早间条目整批消失、
# 且今天自己的日报曾混进跨天查重对照物把增量剔光——净效果是重跑产出残报。
# 现改为「已有当日日报 → 新旧条目合并 + 同事件聚类 + 重排」再覆盖写。
# ==========================================

def _scored_item_from_stored(entry: Dict[str, Any], article_id: str) -> ScoredItem:
    """extensions.items 的存量 dict → ScoredItem(合并重排/重渲染用)。

    v3.35 起 items 自带 id/source_id/source_role/followup_note;历史日报缺这些键,
    id 由调用方按位对齐 included_article_ids 兜底,role 现算。
    """
    sid = str(entry.get("source_id") or "")
    cand = BriefCandidate(
        id=article_id,
        title=str(entry.get("title_cn") or ""),
        source_id=sid,
        source_url=str(entry.get("source_url") or ""),
        content_type=str(entry.get("content_type") or ""),
        publish_date=str(entry.get("publish_date") or ""),
        fetched_date="",
        has_content=True,
        body="",
        source_role=str(entry.get("source_role") or "") or source_role(sid),
    )
    return ScoredItem(
        candidate=cand,
        title_cn=str(entry.get("title_cn") or ""),
        classification=str(entry.get("classification") or ""),
        source=str(entry.get("source") or ""),
        company=str(entry.get("company") or ""),
        realm=str(entry.get("realm") or ""),
        summary=[str(s) for s in (entry.get("summary") or []) if s],
        comment=str(entry.get("comment") or ""),
        tags=[str(t) for t in (entry.get("tags") or []) if t],
        score=_coerce_score(entry.get("score")),
        extra_sources=[str(u) for u in (entry.get("extra_sources") or []) if u],
        followup_note=str(entry.get("followup_note") or ""),
        backfilled=bool(entry.get("backfilled")),
        merged_ids=[str(i) for i in (entry.get("merged_ids") or []) if i],
        content_kind=str(entry.get("content_kind") or ""),
        content_value=_optional_value(entry.get("content_value")),
        event_id=(
            int(entry["event_id"])
            if isinstance(entry.get("event_id"), int) and not isinstance(entry.get("event_id"), bool)
            else None
        ),
        origin_event=(
            {
                "event_id": int(entry["origin_event"]["event_id"]),
                "title": str(entry["origin_event"].get("title") or ""),
                "first_report_at": entry["origin_event"].get("first_report_at"),
            }
            if isinstance(entry.get("origin_event"), dict)
            and isinstance(entry["origin_event"].get("event_id"), int)
            and not isinstance(entry["origin_event"].get("event_id"), bool)
            and str(entry["origin_event"].get("title") or "").strip()
            else None
        ),
    )


def _optional_value(raw: Any) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if 1.0 <= value <= 10.0 else None


def load_existing_brief_state(
    session: Session, report_date: str
) -> Optional[Tuple[List[ScoredItem], List[BriefCandidate]]]:
    """读当日已有日报,重建 (正选条目, 附录候选);无当日日报返回 None。"""
    row = session.get(ArticleRecord, f"daily_brief_{report_date}")
    if row is None:
        return None
    try:
        ext = json.loads(row.extensions_json or "{}")
    except (ValueError, TypeError):
        ext = {}
    raw_items = ext.get("items") if isinstance(ext, dict) else None
    raw_items = [e for e in (raw_items or []) if isinstance(e, dict)]
    included = [str(i) for i in (ext.get("included_article_ids") or []) if i]
    items: List[ScoredItem] = []
    legacy_kind: List[ScoredItem] = []
    for i, entry in enumerate(raw_items):
        article_id = str(entry.get("id") or "")
        if not article_id:
            # 历史日报无 id 键:items 与 included_article_ids 前段同源同序,按位兜底
            article_id = included[i] if i < len(included) else f"legacy_{report_date}_{i}"
        item = _scored_item_from_stored(entry, article_id)
        if item.candidate.content_type == "podcast_episode":
            continue
        items.append(item)
        if "content_kind" not in entry:
            legacy_kind.append(item)
    if legacy_kind:
        _derive_legacy_kinds(session, legacy_kind)
    # 附录 = included_article_ids 去掉正选前段后的余段,回库取标题/链接
    title_only: List[BriefCandidate] = []
    for article_id in included[len(raw_items):]:
        art = session.get(ArticleRecord, article_id)
        if art is None:
            continue
        if art.content_type == "podcast_episode":
            continue
        title_only.append(
            BriefCandidate(
                id=art.id, title=art.title or "", source_id=art.source_id or "",
                source_url=art.source_url or "", content_type=art.content_type or "",
                publish_date=art.publish_date or "", fetched_date=art.fetched_date or "",
                has_content=False, body="",
                source_role=source_role(art.source_id or ""),
            )
        )
    return items, title_only


def _derive_legacy_kinds(session: Session, items: List[ScoredItem]) -> None:
    """升级前写入的当日条目没有 content_kind 键:按文章与分析现推导(同 classify_item 判定序),
    同日重跑才能把早间已占的论文名额算进来;文章已删时只凭条目里的来源 / 链接 / 数据结构走规则。
    不看展示分类「学术论文」——它按体裁标,媒体研究报道也是这个值(issue #178 第三波)。"""
    ids = [it.candidate.id for it in items]
    articles = {
        row.id: row for row in session.exec(select(ArticleRecord).where(ArticleRecord.id.in_(ids))).all()
    }
    analyses = {
        row.article_id: row
        for row in session.exec(
            select(ArticleAnalysisRecord).where(ArticleAnalysisRecord.article_id.in_(ids))
        ).all()
    }
    source_kinds = source_default_kinds()
    for item in items:
        article = articles.get(item.candidate.id)
        analysis = analyses.get(item.candidate.id)
        if article is None:
            item.content_kind = rule_kind(
                source_id=item.candidate.source_id,
                source_url=item.candidate.source_url,
                content_type=item.candidate.content_type,
                source_kinds=source_kinds,
            ) or ""
            continue
        kind = classify_item(
            source_id=article.source_id,
            source_url=article.source_url,
            content_type=article.content_type,
            content_genre=analysis.content_genre if analysis is not None else None,
            source_kinds=source_kinds,
            content_kind=analysis.content_kind if analysis is not None else None,
        ).kind or ""
        item.content_kind = kind
        item.content_value = score_projection(
            content_type=article.content_type, kind=kind, analysis=analysis,
        )["content_value"]


async def merge_same_day(
    prior_items: List[ScoredItem],
    new_items: List[ScoredItem],
    prior_title_only: List[BriefCandidate],
    new_title_only: List[BriefCandidate],
    llm_config: config.LLMConfig,
    usage_username: Optional[str] = None,
    *,
    event_ids_by_article: Optional[Mapping[str, int]] = None,
) -> Tuple[List[ScoredItem], List[BriefCandidate]]:
    """当日已有日报时的增量合并:旧∪新(按文章 id 去重)→ 同事件聚类 → 有效分重排。

    合并结果**不裁 top_n**:早间已发布的条目是既成事实,为凑配置条数把它删掉
    比日报略长更伤(神灯流水线 08:55 已消费过早间 items)。
    """
    seen = {it.candidate.id for it in prior_items}
    combined = prior_items + [it for it in new_items if it.candidate.id not in seen]
    # 早间批与增量批可能各报了同一事件(不同文章 id),再跑一次同事件聚类合并
    combined = await dedup_clusters(
        combined, llm_config, usage_username=usage_username, event_ids_by_article=event_ids_by_article,
    )
    combined.sort(key=_effective_score, reverse=True)
    selected_ids = {it.candidate.id for it in combined}
    seen_titles = {c.id for c in prior_title_only}
    title_only = prior_title_only + [
        c for c in new_title_only if c.id not in seen_titles and c.id not in selected_ids
    ]
    title_only = [c for c in title_only if c.id not in selected_ids]
    return combined, title_only


# ==========================================
# 主编排
# ==========================================

@dataclass(frozen=True)
class _RecallText:
    """load_relevant_active_tags 只读 .title/.content——候选已在内存,不必再查 ArticleRecord。"""

    title: str
    content: str


def _count_queued_analyses(session: Session, article_ids: List[str]) -> int:
    """这批文章里有多少条分析行正 pending/running(日报补评与 worker 撞车的观测读数)。"""
    ids = [i for i in article_ids if i]
    if not ids:
        return 0
    rows = session.exec(
        select(ArticleAnalysisRecord.article_id)
        .where(ArticleAnalysisRecord.article_id.in_(ids))
        .where(ArticleAnalysisRecord.status.in_(("pending", "running")))
    ).all()
    return len(rows)


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _record_last_run(session: Session, payload: Dict[str, Any]) -> None:
    set_json_setting(session, KEY_LAST_RUN, payload)


_GENERATION_LOCKS = WeakKeyDictionary()


@contextmanager
def _generation_guard(engine):
    lock = _GENERATION_LOCKS.setdefault(engine, threading.Lock())
    if not lock.acquire(blocking=False):
        raise RuntimeError("日报正在生成，请等待当前任务结束")
    stream = None
    try:
        database = engine.url.database
        if database and database != ":memory:":
            stream = Path(database + ".daily-brief.lock").open("a+b")
            try:
                flock(stream.fileno(), LOCK_EX | LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("日报正在生成，请等待当前任务结束") from exc
        yield
    finally:
        if stream is not None:
            stream.close()
        lock.release()


async def generate_daily_brief(*, storage, **kwargs):
    with _generation_guard(storage.engine):
        return await _generate_daily_brief(storage=storage, **kwargs)


async def _generate_daily_brief(
    *,
    storage,
    llm_config: Optional[config.LLMConfig] = None,
    report_date: Optional[str] = None,
    trigger: str = "manual",
    triggered_by: Optional[str] = None,
    dry_run: bool = False,
    max_total: int = 120,
    per_source_cap: int = DEFAULT_CANDIDATE_PER_SOURCE_CAP,
    top_n: Optional[int] = None,
    recent_brief_days: int = 3,
) -> Dict[str, Any]:
    """生成日报主流程。storage 为 DatabaseStorage 实例（提供 .engine 与 save/get/update）。

    triggered_by：手动触发的 admin 用户名，用于 AI 用量归属（含就地补评的
    article_analysis 用量）；定时调度留空则归 "system"。
    """
    report_date = report_date or _today()
    started_at = datetime.now().isoformat()
    engine = storage.engine
    logger.info("日报[%s]：开始生成（trigger=%s, dry_run=%s）", report_date, trigger, dry_run)
    set_progress("collecting", "正在筛选候选内容…")

    # 1. 解析配置
    with Session(engine) as session:
        cfg = llm_config or resolve_llm_config(session)
    if not cfg.configured:
        set_progress("error", "LLM 未配置")
        raise LLMNotConfigured("LLM 未配置（需在设置中填写 base_url / api_key / model）")

    # 2. 配置、候选和 bootstrap 同时间戳边界取自同一个只读快照。
    with Session(engine) as session:
        session.exec(text("BEGIN"))
        if top_n is None:
            top_n = daily_brief_top_n(session)
        cursor_before = read_cursor(session)
        source_scope = read_source_scope(session)
        selection_revision = get_setting(session, KEY_SELECTION_REVISION)
        candidates, max_fetched_seen, scanned_rows, bootstrap_skipped = _collect_candidate_batch(
            session, cursor=cursor_before, max_total=max_total,
            per_source_cap=per_source_cap, source_ids=source_scope,
        )
        recommendation_pool = content_recommendations.load_pool(
            session, report_date=report_date, source_ids=source_scope,
        )
        initial_recommendations = content_recommendations.select_recommendations(
            session, recommendation_pool, report_date=report_date,
        )
    scanned_total = len(scanned_rows)
    n_body = sum(1 for c in candidates if c.has_content)
    logger.info(
        "日报[%s]：扫描 %d 篇 → 取用候选 %d 篇（有正文 %d，本轮暂缓 %d——保留到下次处理）",
        report_date, scanned_total, len(candidates), n_body, scanned_total - len(candidates),
    )

    # 3. 空日报：不写库、不推进游标
    if not candidates and not initial_recommendations:
        logger.info("日报[%s]：无新增候选，跳过生成", report_date)
        set_progress("empty", "暂无新增内容")
        result = {
            "status": "empty",
            "report_date": report_date,
            "articles_count": 0,
            "trigger": trigger,
        }
        if not dry_run:
            with Session(engine) as session:
                _record_last_run(session, {
                    "status": "empty", "started_at": started_at,
                    "ended_at": datetime.now().isoformat(), "report_date": report_date,
                    "article_id": None, "articles_count": 0, "error_message": None,
                    "candidates_scanned": scanned_total, "candidates_used": 0,
                })
        return result

    # 4. 评分(复用分析 / 就地补评)→ 阈值 → 聚类 → 择优 → 编辑
    with Session(engine) as session:
        min_score = daily_brief_min_score(session)
        paper_min = daily_brief_paper_min_content_value(session)
        min_items = daily_brief_min_items(session)
        if min_items > top_n:
            # 正文最终裁到 top_n,保底不能承诺比 top_n 还多(配置端点两者独立可改,单次 top_n 覆盖也会撞上)
            logger.info("日报[%s]：正文保底 %d 大于 top_n %d，按 top_n 钳制", report_date, min_items, top_n)
            min_items = top_n
        stored = load_stored_scores(session, [c.id for c in candidates if c.has_content])
        pending_ids = [c.id for c in candidates if c.id not in stored]
        # 补评喂 worker 同一套闭集(按标题正文词法召回的小子集),两条来路的标签词汇才一致
        article_records = {
            row.id: row
            for row in session.exec(
                select(ArticleRecord).where(ArticleRecord.id.in_(pending_ids))
            ).all()
        } if pending_ids else {}
        taxonomy_by_id = {}
        analysis_inputs_by_id = {}
        for candidate in candidates:
            if candidate.id in stored:
                continue
            record = article_records.get(candidate.id)
            recall_record = record or _RecallText(candidate.title, candidate.body)
            tags = tuple(load_relevant_active_tags(session, recall_record))
            taxonomy_by_id[candidate.id] = tags
            if record is not None and record.content_type == "podcast_episode":
                source = session.get(SourceConfigRecord, record.source_id)
                analysis_inputs_by_id[candidate.id] = analysis_input_from_article(
                    record,
                    source,
                    active_tags=tags,
                    session=session,
                )
        # 撞车观测:补评的候选里有多少正在 worker 队列里(随后会再算一次)
        inline_pending = _count_queued_analyses(session, pending_ids)
    n_inline = len(pending_ids)
    set_progress("scoring", f"评分 0/{n_inline}（已有分析 {len(stored)} 篇）", done=0, total=n_inline)

    def _on_score_done(done: int, total: int) -> None:
        set_progress("scoring", f"评分 {done}/{total}（已有分析 {len(stored)} 篇）", done=done, total=total)
        if done == total or done % 5 == 0:
            logger.info("日报[%s]：就地补评 %d/%d", report_date, done, total)

    scored = await score_candidates(
        candidates, cfg, stored=stored, on_item_done=_on_score_done, usage_username=triggered_by,
        taxonomy_by_id=taxonomy_by_id,
        analysis_inputs_by_id=analysis_inputs_by_id,
    )
    # 评分没到手的条目只有标题与链接——降入「📎 其它收录」附录;低于门槛的直接 pass;
    # 无正文候选按标题走了同一把尺子:过线者也只能进附录(没有正文可写要点与点评)
    # 论文名额(issue #178 第三波):有内容价值的论文过的是内容价值门槛 paper_min,不看新闻门槛
    # 论文只经正文的论文名额入选,不进附录(附录的三条来路——无正文过线、近线补位、评分失败——都按新闻价值说话);
    # 评分失败的条目没有分析类型,凭规则能认出是论文的同样不进附录
    score_failed = [
        it.candidate for it in scored if not it.score_ok and not _rule_paper(it.candidate)
    ]
    usable = [
        it for it in scored
        if it.score_ok and it.candidate.has_content and _passes_gate(it, min_score, paper_min)
    ]
    bodyless_passed = [
        it.candidate for it in scored
        if it.score_ok and not it.candidate.has_content and not _is_paper(it)
        and _passes_gate(it, min_score, paper_min)
    ]
    below_threshold = sum(
        1 for it in scored if it.score_ok and not _passes_gate(it, min_score, paper_min)
    )
    paper_candidates = sum(
        1 for it in scored if it.score_ok and it.candidate.has_content and _paper_by_value(it)
    )
    paper_qualified = sum(1 for it in usable if _paper_by_value(it))
    histogram = score_histogram(scored)
    logger.info(
        "日报[%s]：评分完成——复用分析 %d 篇、补评 %d 篇（其中 %d 篇正在 worker 队列）、失败 %d 篇；"
        "低于门槛 %.1f 的 %d 篇；分布 %s",
        report_date, len(stored), n_inline, inline_pending, len(score_failed),
        min_score, below_threshold, histogram,
    )
    # 同日已有日报先读出来:软阈值的「正文保底」与「附录补位」都要按**最终成品**(当日已有
    # 正文 ∪ 本批)算缺口——否则同日重跑时早间已满员的日报还会被增量批的近线稿补一轮,
    # 附录也会一轮轮长成近线稿的倾倒场(codex 检视 P2 ×2)。
    with Session(engine) as session:
        prior_state = load_existing_brief_state(session, report_date)
        reported_event_ids = load_previously_reported_events(session, exclude_date=report_date)
    prior_items: List[ScoredItem] = list(prior_state[0]) if prior_state is not None else []
    prior_title_only: List[BriefCandidate] = list(prior_state[1]) if prior_state is not None else []
    prior_ids = {it.candidate.id for it in prior_items}
    for it in prior_items:
        prior_ids.update(it.merged_ids)   # 早间已被代表吸收的条目同样视为「已在场」
    event_ids_by_article = load_event_ids_by_article(
        engine, [it.candidate.id for it in prior_items + scored],
    )
    dropped_reported_events = 0
    if reported_event_ids:
        # issue #366:往期日报正文已覆盖的事件做确定性跨日抑制(非官方稿直接剔除且不退回附录,
        # 官方一手稿按 v3.35 权威例外保留并预设「官方一手确认」)。
        kept_usable: List[ScoredItem] = []
        for it in usable:
            eid = event_ids_by_article.get(it.candidate.id)
            if eid is not None and eid in reported_event_ids and it.candidate.id not in prior_ids:
                if it.candidate.source_role == "official":
                    if not it.followup_note:
                        it.followup_note = "官方一手确认"
                    kept_usable.append(it)
                else:
                    dropped_reported_events += 1
            else:
                kept_usable.append(it)
        usable = kept_usable
        before_bodyless = len(bodyless_passed)
        bodyless_passed = [
            c for c in bodyless_passed
            if event_ids_by_article.get(c.id) not in reported_event_ids or c.source_role == "official"
        ]
        dropped_reported_events += before_bodyless - len(bodyless_passed)
        if min_score > 0:
            dropped_reported_events += sum(
                1 for it in scored
                if it.score_ok and it.candidate.has_content
                and it.candidate.id not in prior_ids
                and not _is_paper(it)
                and min_score - APPENDIX_BAND <= it.score < min_score
                and event_ids_by_article.get(it.candidate.id) in reported_event_ids
                and it.candidate.source_role != "official"
            )
        if dropped_reported_events:
            logger.info("日报[%s]：事件层跨日抑制剔除 %d 条往期已报同事件稿", report_date, dropped_reported_events)
    prior_backfilled_ids = {
        mid for it in prior_items if it.backfilled for mid in (it.candidate.id, *it.merged_ids)
    }
    # 论文名额按当日计:同日重跑时早间批已占的论文名额扣掉(早间条目随 items 带回内容类型)
    paper_cap = max(0, PAPER_CAP - sum(1 for it in prior_items if _is_paper(it)))
    if prior_ids:
        # 游标重置后同日重生成:与早间正文**同一文章 id** 的候选已由早间行代表,不再作为本批
        # 过线稿/近线稿重复入簇(否则聚类回退原样时同一篇被数两次,缺口算小)
        usable = [it for it in usable if it.candidate.id not in prior_ids]
    # 软阈值(v3.49.1):近线带 = 有正文、分在 [min_score−APPENDIX_BAND, min_score) 的条目,按有效分降序。
    # 保底缺口在同事件归并**之后**计算:过线稿若互为重复会坍缩,缺口要按归并后的合格簇数算;
    # 近线带最多取 min_items 条陪跑进同一次聚类(与过线稿同事件的自然并入代表,不重复出场)。
    # 补进正文的近线稿照常写要点与点评;带内其余条目留作附录补位(正文没填满 top_n 时以
    # 标题+链接填进「其它收录」)。低于近线带的仍直接 pass。
    near_band: List[ScoredItem] = []
    if min_score > 0:
        # 论文不进近线带:去留只由论文名额决定,不按新闻分补足、也不进附录补位;
        # 往期已报同事件的非官方近线稿一并排除,避免借附录重现。
        near_band = sorted(
            (it for it in scored
             if it.score_ok and it.candidate.has_content
             and it.candidate.id not in prior_ids
             and not _is_paper(it)
             and (
                 event_ids_by_article.get(it.candidate.id) not in reported_event_ids
                 or it.candidate.source_role == "official"
             )
             and min_score - APPENDIX_BAND <= it.score < min_score),
            key=_effective_score, reverse=True,
        )
    # 近线带前若干条一律陪跑进同事件聚类(名额 = 缺口×3 且不少于 NEAR_BAND_PROBE_MIN):
    # 一是陪跑稿之间也可能互为重复,归并后仍要够填缺口;二是与正文同事件的近线稿被并入代表后
    # 不会再以标题形式重复出现在附录。聚类是一次轻量结构化调用,多带十几行标题的代价可忽略。
    want = max(0, min_items - len(prior_items)) if min_items else 0
    probe = near_band[:max(want * 3, NEAR_BAND_PROBE_MIN)]
    qualified_ids = {it.candidate.id for it in usable}

    set_progress("selecting", "同事件去重与择优排序…")
    # 当日已有正文一起进聚类:同日重跑时增量批与早间批报同一事件(不同文章 id)只算一个簇,
    # 缺口不会被重复计数;早间条目本身不进增量管线(由同日合并阶段统一处理)。
    # 事件层归属(issue #103):同事件成员先机械并簇再交模型;早间条目一并带上,同日重跑合并同用
    deduped_all = await dedup_clusters(
        prior_items + usable + probe, cfg, usage_username=triggered_by,
        event_ids_by_article=event_ids_by_article,
    )

    def _cluster_ids(item: ScoredItem) -> set:
        return {item.candidate.id, *item.merged_ids}

    counted_ids = qualified_ids | prior_ids
    core = [it for it in deduped_all if _cluster_ids(it) & counted_ids]
    for it in core:
        # 近线新稿当了早间补足稿的代表:事件仍是「按分补足」的,标记随簇继承(过线稿当代表则不算)
        if it.candidate.id not in qualified_ids and _cluster_ids(it) & prior_backfilled_ids:
            it.backfilled = True
    core_ids = {it.candidate.id for it in core}
    prior_core = sum(1 for it in core if it.candidate.id in prior_ids)
    near_survivors = sorted(
        (it for it in deduped_all if it.candidate.id not in core_ids),
        key=_effective_score, reverse=True,
    )
    # 名额以外的论文终究不进日报,不能算进「合格簇」把保底缺口算小
    core_papers = sum(1 for it in core if it.candidate.id not in prior_ids and _is_paper(it))
    core_count = len(core) - core_papers + min(core_papers, paper_cap)
    deficit = max(0, min_items - core_count) if min_items else 0
    # 多带一条备用稿:合格稿或补足稿被跨天查重剔掉时顶上,终选再按剩余缺口裁回。
    backfilled: List[ScoredItem] = near_survivors[:deficit + (1 if deficit else 0)]
    for it in backfilled:
        it.backfilled = True
    backfill_ids = {it.candidate.id for it in backfilled}
    deduped = [it for it in core + backfilled if it.candidate.id not in prior_ids]
    consumed_ids: set = set()
    for it in core + backfilled:
        consumed_ids |= _cluster_ids(it)
    near_band = [it for it in near_band if it.candidate.id not in consumed_ids]
    logger.info(
        "日报[%s]：去重后 %d 条合格簇（本批过线 %d、当日已有正文 %d）；正文保底 %d 条：缺口 %d、"
        "近线带带入 %d 条（含备用）、余 %d 条待附录补位",
        report_date, len(core), len(usable), len(prior_items), min_items, deficit,
        len(backfilled), len(near_band),
    )
    # 扩选池(v3.35):跨天查重会剔条,旧流程剔完不回补——热点连报日成品远少于 top_n。
    # 现按 top_n+buffer 预选,查重幸存者再裁回 top_n:回补条目天然也过了跨天检查。
    select_buffer = max(3, top_n // 3)
    preselected = select_top(
        deduped,
        top_n=top_n + select_buffer,
        paper_cap=paper_cap + (PAPER_BUFFER if paper_cap else 0),
    )
    title_only = bodyless_passed + score_failed
    logger.info("日报[%s]：预选 %d 条（目标 %d + 回补池 %d，仅标题 %d 条）",
                report_date, len(preselected), top_n, select_buffer, len(title_only))

    set_progress("editing", f"撰写点评 0/{len(preselected)}", done=0, total=len(preselected))

    def _on_edit_done(done: int, total: int) -> None:
        set_progress("editing", f"撰写点评 {done}/{total}", done=done, total=total)

    preselected = await editorial_polish(
        preselected, cfg, on_item_done=_on_edit_done, usage_username=triggered_by,
    )

    with Session(engine) as session:
        # exclude_date=report_date:同日重跑时今天自己的日报不进对照物(否则增量被剔光)
        recent_items = fetch_recent_brief_items(
            session, days=recent_brief_days, exclude_date=report_date,
        )

    set_progress("reducing", "跨天查重与汇编…")
    logger.info("日报[%s]：跨天查重（对照近期日报 %d 天条目）后确定性渲染", report_date, len(recent_items))
    dedup_audit = None if dry_run else {}
    survivors = await cross_day_dedup(
        preselected, recent_items, cfg, usage_username=triggered_by, audit=dedup_audit,
    )
    # 保底终裁:补足稿只留到**剩余缺口**(备用稿在合格稿/补足稿被跨天查重剔掉时顶上);
    # 没用上的备用稿退回近线带作附录补位候选,被跨天查重剔掉的(近期已报过)不退回。
    survivor_ids = {it.candidate.id for it in survivors}
    crossday_dropped = {it.candidate.id for it in preselected} - survivor_ids
    qualified_survivors = [it for it in survivors if it.candidate.id not in backfill_ids]
    # 预选多带的备用论文终会按名额裁掉,保底计数只算名额内的论文(与 core_count 同口径)
    qualified_papers = sum(1 for it in qualified_survivors if _is_paper(it))
    qualified_count = len(qualified_survivors) - qualified_papers + min(qualified_papers, paper_cap)
    need = max(0, min_items - prior_core - qualified_count) if min_items else 0
    backfill_survivors = sorted(
        (it for it in survivors if it.candidate.id in backfill_ids),
        key=_effective_score, reverse=True,
    )
    survivors = qualified_survivors + backfill_survivors[:need]
    kept_ids = {it.candidate.id for it in survivors}
    near_band = sorted(
        near_band + [
            it for it in backfilled
            if it.candidate.id not in kept_ids and it.candidate.id not in crossday_dropped
        ],
        key=_effective_score, reverse=True,
    )
    selected = trim_to_top_n(survivors, top_n, paper_cap=paper_cap)
    if len(survivors) > len(selected):
        logger.info("日报[%s]：查重幸存 %d 条，按有效分裁回 %d 条", report_date, len(survivors), len(selected))
    # 附录补位(v3.49.1):正文没填满 top_n 时,近线带余下条目按分数以标题+链接填进附录,
    # 只填空出的槽位(扣掉当日已有正文)——忙日正文满员则一条不加,同日重跑也不会一轮轮
    # 把附录堆成近线条目的倾倒场。
    selected_ids = {it.candidate.id for it in selected}
    # 早间条目若已被本批新稿并成同一簇(新稿当代表)且该代表最终入选,同日合并会把两行收成
    # 一行,容量只扣一次;代表若在跨天查重被剔掉,早间行仍在,照扣
    absorbed_by_selected: set = set()
    for it in selected:
        absorbed_by_selected.update(it.merged_ids)
    prior_absorbed = len(prior_ids & absorbed_by_selected)
    # 早间附录里被本批重评提级进正文的条目,同日合并会从附录移除,不再占附录容量
    prior_appendix_ids = {c.id for c in prior_title_only}
    prior_appendix_kept = sum(1 for c in prior_title_only if c.id not in selected_ids)
    # 本批已定的仅标题条目(无正文过线稿、评分失败稿)同样占附录容量
    current_title_only = len({c.id for c in title_only} - selected_ids - prior_appendix_ids)
    appendix_slots = max(
        0,
        top_n - len(selected) - (len(prior_items) - prior_absorbed) - prior_appendix_kept - current_title_only,
    )
    near_miss_appendix = [
        it.candidate for it in near_band
        if it.candidate.id not in selected_ids and it.candidate.id not in prior_appendix_ids
    ][:appendix_slots]
    if near_miss_appendix:
        title_only = title_only + near_miss_appendix
        logger.info("日报[%s]：正文 %d 条未满 %d，近线带 %d 条以标题补进附录",
                    report_date, len(selected), top_n, len(near_miss_appendix))

    # 同日重跑合并:当日已有日报 → 新旧条目合并重排,不再整篇覆盖丢早间条目
    if prior_state is not None:
        logger.info("日报[%s]：当日已有日报（%d 条），执行增量合并", report_date, len(prior_items))
        selected, title_only = await merge_same_day(
            prior_items, selected, prior_title_only, title_only, cfg, usage_username=triggered_by,
            event_ids_by_article=event_ids_by_article,
        )
    # 补足稿计数在同日合并**之后**算:早间批补进的条目随 items 的 backfilled 标记回来
    backfilled_in_brief = sum(1 for it in selected if it.backfilled)
    with Session(engine) as session:
        enrich_items_with_event_origins(session, selected, event_ids_by_article)
        recommendations = content_recommendations.select_recommendations(
            session, recommendation_pool, report_date=report_date,
            excluded_ids={
                *(it.candidate.id for it in selected), *(c.id for c in title_only),
                *(mid for it in selected for mid in it.merged_ids),
            },
        )
    markdown = render_brief_markdown(
        selected, title_only, report_date=report_date, backfilled=backfilled_in_brief,
        recommendations=recommendations,
    )

    if dry_run:
        set_progress("done", "预览生成完成")
        return {
            "status": "dry_run",
            "report_date": report_date,
            "articles_count": len(selected) + len(title_only),
            "content_recommendations_count": len(recommendations),
            "markdown": markdown,
        }

    set_progress("persisting", "写入与分发…")
    # 5. 组装内容
    included_ids = [it.candidate.id for it in selected] + [c.id for c in title_only]
    categories = {it.classification or it.candidate.content_type for it in selected}
    article_id = f"daily_brief_{report_date}"
    generated_at = datetime.now().isoformat()
    content_obj = DailyBriefContent(
        id=article_id,
        title=f"哆啦美 AI 资讯日报 · {report_date}",
        source_url="",
        publish_date=report_date,
        content=markdown,
        has_content=True,
        report_date=report_date,
        articles_count=len(selected) + len(title_only),
        categories_count=len(categories),
        included_article_ids=included_ids,
        items=[it.to_reduce_dict() for it in selected],
        content_recommendations=recommendations,
        cursor_before=cursor_before,
        cursor_after=max_fetched_seen,
        llm_model=cfg.model,
        generated_at=generated_at,
    )
    content_obj.source_id = DAILY_BRIEF_SOURCE_ID

    # Brief, consumption ledger, cursor and run statistics commit together.
    with Session(engine) as session:
        session.exec(text("BEGIN IMMEDIATE"))
        if get_setting(session, KEY_SELECTION_REVISION) != selection_revision:
            raise RuntimeError("日报来源范围或游标在生成期间已变更，请重新生成")
        await _persist_brief(storage, content_obj, session=session)
        audit_run = DailyBriefDedupRunRecord(
            report_date=report_date, started_at=started_at, trigger=trigger,
            snapshot_json=json.dumps(dedup_audit, ensure_ascii=False, separators=(",", ":")),
        )
        session.add(audit_run)
        try:
            session.flush([audit_run])
        except SQLAlchemyError as exc:
            logger.error("日报[%s]跨天去重审计写入失败，本批回滚 (%s)", report_date, type(exc).__name__)
            raise RuntimeError("跨天去重审计写入失败，本批日报已回滚") from None
        chosen_ids = {c.id for c in candidates}
        skipped_ids = set(bootstrap_skipped)
        ledger_rows = [*scanned_rows, *((rid, "", "", None) for rid in bootstrap_skipped)]
        for offset in range(0, len(ledger_rows), 200):
            chunk = ledger_rows[offset:offset + 200]
            alive = set(session.exec(select(ArticleRecord.id).where(ArticleRecord.id.in_([r[0] for r in chunk]))).all())
            values = [{"article_id": rid, "status": "processed" if rid in chosen_ids or rid in skipped_ids else "pending"}
                      for rid, _source, _stamp, _status in chunk if rid in alive]
            if values:
                statement = sqlite_insert(DailyBriefCandidateRecord).values(values)
                session.exec(statement.on_conflict_do_update(index_elements=["article_id"], set_={"status": statement.excluded.status},
                    where=DailyBriefCandidateRecord.status != statement.excluded.status))
        _stage_setting(session, KEY_CURSOR, max_fetched_seen)
        last_run = {
            "status": "success", "started_at": started_at,
            "ended_at": datetime.now().isoformat(), "report_date": report_date,
            "article_id": article_id, "articles_count": content_obj.articles_count,
            "error_message": None,
            # 本轮暂缓量：后续运行优先消化；持续增长说明处理预算跟不上入库。
            "candidates_scanned": scanned_total, "candidates_used": len(candidates),
            "candidates_deferred": scanned_total - len(candidates),
            "oldest_deferred_fetched_at": min((r[2] for r in scanned_rows if r[0] not in chosen_ids), default=None),
            # 评分来源观测(v3.48):复用分析 vs 就地补评 vs 门槛 pass——补评常态化说明
            # worker 没跟上(或总闸没开),门槛 pass 过多说明阈值偏高;scored_inline_pending
            # 是补评里正在 worker 队列的篇数(随后会再算一次,cron 该往后挪);
            # score_histogram 是本次全部到手分数的整数档分布,阈值校准的依据。
            "scored_stored": len(stored), "scored_inline": n_inline,
            "scored_inline_pending": inline_pending,
            "below_threshold": below_threshold, "min_score": min_score,
            "score_histogram": histogram,
            # 软阈值观测(v3.49.1):正文保底补足条数 / 附录补位条数——两者常态非零说明
            # 门槛偏高或名单过窄;全为零说明保底从未介入。
            "min_items": min_items, "threshold_backfilled": backfilled_in_brief,
            "near_miss_appendix": len(near_miss_appendix),
            "suppressed_reported_event": dropped_reported_events,
            # 论文名额(issue #178 第三波):有内容价值的论文候选数 / 过内容价值门槛数 / 最终入选论文数
            "paper_min_content_value": paper_min,
            "paper_candidates": paper_candidates,
            "paper_qualified": paper_qualified,
            "paper_selected": sum(1 for it in selected if _is_paper(it)),
            "content_recommendations_count": len(recommendations),
            "read_selected": sum(entry["selection_lane"] == "read" for entry in recommendations),
            "listen_selected": sum(entry["selection_lane"] == "listen" for entry in recommendations),
        }
        _stage_setting(session, KEY_LAST_RUN, json.dumps(last_run, ensure_ascii=False))
        session.commit()


    logger.info("日报[%s]：生成完成，收录 %d 条", report_date, content_obj.articles_count)
    set_progress("done", f"完成 · 收录 {content_obj.articles_count} 条")

    return {
        "status": "success",
        "report_date": report_date,
        "article_id": article_id,
        "articles_count": content_obj.articles_count,
        "categories_count": content_obj.categories_count,
        "content_recommendations_count": len(recommendations),
        "trigger": trigger,
    }


def _stage_setting(session, key, value):
    record = session.get(AppSettingRecord, key) or AppSettingRecord(key=key, value=value)
    record.value = value
    session.add(record)


async def _persist_brief(storage, content_obj: DailyBriefContent, *, session) -> None:
    """写日报。db_storage.save() 不覆盖已有 has_content 记录，故同日重跑走 update。"""
    from models.content import serialize_to_metadata

    # 落库前断言正文非空:空正文若放行,save() 的 summary 兜底会把空串写成 NULL
    # 且 has_content=True 照写,阅读器呈现「暂无正文」而运行记录是 success——
    # 2026-08 生产事故的静默半边。宁可失败留游标,下轮带着候选重来。
    if not (content_obj.content or "").strip():
        raise RuntimeError("日报正文为空,拒绝写库(疑似 LLM 输出被思考/截断耗尽,检查 max_tokens 与思考模式)")

    from services import sync_consumer_policy
    if not sync_consumer_policy.local_source_operation_allowed(session, content_obj.source_id, operation="collection"):
        raise RuntimeError("当前节点不允许写入公共日报")
    metadata = serialize_to_metadata(content_obj)
    # 源表全集不变量(issue #262 R1c):日报直写同样在同一事务里确保系统源行存在。
    from services import source_rows

    source_rows.ensure_source_row(session, content_obj.source_id, content_type=content_obj.content_type)
    record = session.get(ArticleRecord, content_obj.id)
    if record is None:
        record = ArticleRecord(id=content_obj.id, title=content_obj.title,
            source_id=content_obj.source_id, source_url=content_obj.source_url,
            content_type=content_obj.content_type, publish_date=content_obj.publish_date,
            fetched_date=content_obj.fetched_date, archive_updated_at=content_obj.fetched_date)
    for key in ("title", "content_type", "source_id", "source_url", "publish_date", "fetched_date", "content"):
        setattr(record, key, getattr(content_obj, key))
    record.has_content = True
    record.extensions_json = json.dumps(metadata.get("extensions", {}), ensure_ascii=False)
    session.add(record)
    session.flush()
    return
