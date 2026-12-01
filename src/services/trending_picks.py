"""GitHub Trending 精读:第一个不是公共日报的生成流程(issue #72,体验与口径打磨见 issue #356)。

取材 → 加工 → 产出:

- **取材**:最新一条 GitHub Trending 日榜记录(``github_trending_daily``,一天一条,``items_json`` 是结构化榜单)。
  不触发榜单抓取。日榜记录的 id 与日期按 **UTC** 记(北京时间早上采到的是前一天那条),所以这里不按日期对,
  认的是「最新一条有没有被写过精读」,并做 36 小时新鲜度守卫(防止断采多日后拿旧榜冒充新刊);
  读榜阶段并发补抓候选仓库首屏 README 摘录(限流限长,任何异常静默回退为空串)。
- **加工**:辅助模型一次调用,结合自述与 README 摘录挑出值得看的仓库,各写一句定位说明与一句推荐理由。模型只返回结构化条目。
- **产出**:系统源 ``dorami_trending_picks`` 下的一条 ``trending_picks`` 条目,正文由代码按条目确定性渲染
  (与公共日报同一个思路:条目是枢纽,Markdown 是渲染)。一天一期,按北京时间的日期幂等。

不回流:这个源的条目不送入库分析(目录条目 ``analysis = false``),也不进公共日报候选、个人早报、榜单
(系统源名单排除,见 ``services.source_catalog.system_source_ids``)。

外壳(登记、开关、定时、手动触发、进度、上次结果)在 ``services.generation_flows``。
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import threading
import time
import zlib
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx
from sqlmodel import Session, select

import config
from llm import prompts
from llm.client import (
    ChatMessage,
    LLMError,
    LLMNotConfigured,
    UsageMeta,
    chat_completion,
    parse_json_object,
)
from models.content import TrendingPicksContent
from models.db import ArticleRecord
from services import daily_brief as kv   # KV 读写(get_setting / set_setting / *_json_setting)与模型配置解析在那个模块里
from services.generated_content import is_upstream_copy, persist_generated_article

logger = logging.getLogger("dorami.trending_picks")

FLOW_ID = "trending_picks"
FLOW_NAME = "GitHub Trending 精读"
SOURCE_ID = "dorami_trending_picks"
CONTENT_TYPE = TrendingPicksContent.content_type
INPUT_SOURCE_ID = "github_trending_daily"
INPUT_SOURCE_NAME = "GitHub Trending 日榜"
DEFAULT_TRENDING_URL = "https://github.com/trending?since=daily"

DEFAULT_CRON = "30 9 * * *"     # 排在 08:30 的公共日报之后;日榜要另有采集任务每天在采
PHASES: Tuple[str, ...] = ("读榜", "挑选", "成稿")
PHASE_INDEX = {"reading": 0, "picking": 1, "writing": 2}

KEY_ENABLED = f"flow:{FLOW_ID}:enabled"
KEY_CRON = f"flow:{FLOW_ID}:cron"
KEY_CONFIG = f"flow:{FLOW_ID}:config"
KEY_LAST_RUN = f"flow:{FLOW_ID}:last_run"

PICK_COUNT_DEFAULT = 6
PICK_COUNT_MIN = 1
PICK_COUNT_MAX = 10
AI_ONLY_DEFAULT = True
MAX_RANKING_AGE_HOURS = 36

USAGE_PURPOSE = "trending_picks"
USAGE_SYSTEM = "system"
_MODEL_TEXT_LIMIT = 160     # 模型写的每一句的上限(提示词要的是 55 / 65 字,这里只挡跑飞的输出)
_TEXT_LIMIT = _MODEL_TEXT_LIMIT
_DESCRIPTION_LIMIT = 500    # 落库扩展字段里保留的仓库原自述上限(按词边界收尾,避免 160 字半词硬截)
_REST_BLURB_LIMIT = 90      # 「榜单其余」单行速览的原自述长度上限
_README_EXCERPT_LIMIT = 650
_README_MAX_BYTES = 24 * 1024
_README_HTML_MAX_BYTES = 256 * 1024
_README_CONCURRENCY = 6
_README_TIMEOUT_SECONDS = 6.0
_USED_LOOKBACK = 60         # 查「这条日榜写没写过」时回看多少期

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_ALLOWED_README_HOSTS = frozenset({"raw.githubusercontent.com", "github.com"})
_MD_INLINE_ESCAPE_RE = re.compile(r"([\\`*_\[\]<>~$])")

SKIP_NO_TRENDING = "还没有采到 GitHub Trending 日榜"
SKIP_NO_NEW_TRENDING = "没有新榜单"
SKIP_STALE_TRENDING = "最新日榜已过期，请先运行日榜采集"
SKIP_NO_AI_REPOS = "榜单里没有 AI 相关的仓库"
SKIP_UPSTREAM_PERIOD = "今天这一期由上游同步而来"


# ── 进度(内存,只供前端轮询;单进程有效,不持久化)────────────────────────────────

_PROGRESS: Dict[str, Any] = {"phase": "idle", "message": "", "done": 0, "total": 0, "updated_at": 0.0}


def set_progress(phase: str, message: str = "", *, done: int = 0, total: int = 0) -> None:
    """phase ∈ idle / reading / picking / writing / done / skipped / error。"""
    _PROGRESS.update({"phase": phase, "message": message, "done": done, "total": total, "updated_at": time.time()})


def get_progress() -> Dict[str, Any]:
    return dict(_PROGRESS)


# ── 配置 ──────────────────────────────────────────────────────────────────────


def is_enabled(session: Session) -> bool:
    """缺省关:升级后这个流程出现在「生成流程」页,管理员打开才开始跑。"""
    return kv.get_setting(session, KEY_ENABLED, "false").lower() == "true"


def cron(session: Session) -> str:
    return kv.get_setting(session, KEY_CRON, DEFAULT_CRON) or DEFAULT_CRON


def read_config(session: Session) -> Dict[str, Any]:
    raw = kv.get_json_setting(session, KEY_CONFIG, {})
    raw = raw if isinstance(raw, dict) else {}
    try:
        pick_count = int(raw.get("pick_count", PICK_COUNT_DEFAULT))
    except (TypeError, ValueError):
        pick_count = PICK_COUNT_DEFAULT
    return {
        "pick_count": max(PICK_COUNT_MIN, min(pick_count, PICK_COUNT_MAX)),
        "ai_only": bool(raw.get("ai_only", AI_ONLY_DEFAULT)),
    }


def validate_config(patch: Dict[str, Any]) -> Dict[str, Any]:
    """校验一份(可以只含部分键的)配置;不合法抛 ``ValueError``,合法返回规整后的字典。"""
    if not isinstance(patch, dict):
        raise ValueError("配置必须是对象")
    unknown = sorted(set(patch) - {"pick_count", "ai_only"})
    if unknown:
        raise ValueError(f"未知的配置项:{unknown}")
    clean: Dict[str, Any] = {}
    if "pick_count" in patch:
        value = patch["pick_count"]
        if isinstance(value, bool) or not isinstance(value, int) or not (PICK_COUNT_MIN <= value <= PICK_COUNT_MAX):
            raise ValueError(f"挑选个数需在 {PICK_COUNT_MIN}–{PICK_COUNT_MAX} 之间")
        clean["pick_count"] = value
    if "ai_only" in patch:
        if not isinstance(patch["ai_only"], bool):
            raise ValueError("「只看 AI 相关」必须是开或关")
        clean["ai_only"] = patch["ai_only"]
    return clean


def write_config(session: Session, patch: Dict[str, Any]) -> None:
    clean = validate_config(patch)
    if clean:
        kv.set_json_setting(session, KEY_CONFIG, {**read_config(session), **clean})


def last_run(session: Session) -> Optional[Dict[str, Any]]:
    value = kv.get_json_setting(session, KEY_LAST_RUN, None)
    return value if isinstance(value, dict) else None


# ── 取材:最新一条日榜与时效守卫 ───────────────────────────────────────────────


def latest_ranking(session: Session) -> Optional[ArticleRecord]:
    return session.exec(
        select(ArticleRecord)
        .where(ArticleRecord.source_id == INPUT_SOURCE_ID)
        .order_by(ArticleRecord.publish_date.desc(), ArticleRecord.fetched_date.desc())
        .limit(1)
    ).first()


def _extensions(record: ArticleRecord) -> Dict[str, Any]:
    try:
        value = json.loads(record.extensions_json or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def ranking_items(record: ArticleRecord) -> List[Dict[str, Any]]:
    """日榜记录里的结构化榜单;读不出来返回空表。"""
    raw = _extensions(record).get("items_json")
    try:
        items = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, json.JSONDecodeError):
        return []
    return [item for item in (items or []) if isinstance(item, dict) and str(item.get("repo") or "").strip()]


def _parse_local_datetime(raw: Optional[str]) -> Optional[datetime]:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone().replace(tzinfo=None)
    return parsed


def ranking_timestamp(record: ArticleRecord) -> Optional[datetime]:
    """日榜的采集时刻(优先本地 ``fetched_date``,缺失时回退 ``publish_date``)。"""
    return _parse_local_datetime(record.fetched_date) or _parse_local_datetime(record.publish_date)


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _reference_now(report_date: Optional[str] = None) -> datetime:
    real_now = datetime.now()
    target = report_date or _today()
    if real_now.strftime("%Y-%m-%d") == target:
        return real_now
    return _parse_local_datetime(f"{target}T12:00:00") or real_now


def is_ranking_stale(
    record: ArticleRecord, *, now: Optional[datetime] = None, report_date: Optional[str] = None
) -> bool:
    """日榜距今是否已超出新鲜度窗口(36 小时)。无有效时间戳时不误判过期。"""
    stamp = ranking_timestamp(record)
    if stamp is None:
        return False
    ref = now or _reference_now(report_date)
    if ref.tzinfo is not None:
        ref = ref.astimezone().replace(tzinfo=None)
    return (ref - stamp) > timedelta(hours=MAX_RANKING_AGE_HOURS)


def period_using(session: Session, ranking_id: str) -> Optional[ArticleRecord]:
    """已经用这条日榜写过的那一期(没有返回 None)。只回看最近若干期:一条日榜不会隔很久才被再用。"""
    rows = session.exec(
        select(ArticleRecord)
        .where(ArticleRecord.source_id == SOURCE_ID)
        .order_by(ArticleRecord.publish_date.desc())
        .limit(_USED_LOOKBACK)
    ).all()
    for row in rows:
        if _extensions(row).get("trending_article_id") == ranking_id:
            return row
    return None


def has_new_ranking(session: Session, *, now: Optional[datetime] = None) -> bool:
    """有没有一条既未写过精读、又在新鲜度窗口内的日榜。"""
    ranking = latest_ranking(session)
    return (
        ranking is not None
        and period_using(session, ranking.id) is None
        and not is_ranking_stale(ranking, now=now)
    )


# ── 首屏 README 轻量补抓(最佳努力,异常静默回退)──────────────────────────────


def _is_safe_repo(repo: str) -> bool:
    cleaned = str(repo or "").strip()
    if not _REPO_RE.fullmatch(cleaned):
        return False
    return not any(part in {".", ".."} for part in cleaned.split("/"))


def _is_nav_line(line: str) -> bool:
    for sep in ("|", "•", "·"):
        if line.count(sep) >= 2 and len(line) < 140:
            parts = [seg.strip() for seg in line.split(sep) if seg.strip()]
            if len(parts) >= 3 and all(len(seg) < 28 for seg in parts):
                return True
    return False


def _truncate_cleanly(text: str, limit: int, *, ellipsis: bool = False) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit]
    # 若末尾落在英文单词中间,回退到最近一个空白处,避免半词截断
    if text[limit : limit + 1].isascii() and text[limit : limit + 1].isalnum():
        space = cut.rfind(" ")
        if space >= max(0, limit - 32):
            cut = cut[:space]
    cut = cut.rstrip(" ,;:/·—-")
    return (cut + "…") if ellipsis else cut


def clean_readme_excerpt(raw_md: str, *, limit: int = _README_EXCERPT_LIMIT) -> str:
    """把仓库首屏 Markdown 清洗成高信息密度的纯文本摘录(去徽章、代码块、导航条与 HTML 标签)。"""
    if not raw_md:
        return ""
    text = html.unescape(raw_md)
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.S)
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"~~~.*?~~~", " ", text, flags=re.S)
    text = re.sub(r"\[!\[[^\]]*\]\([^)]*\)\]\([^)]*\)", " ", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"<(script|style|svg|picture)\b[^>]*>.*?</\1>", " ", text, flags=re.I | re.S)
    text = re.sub(r"</?[a-zA-Z0-9]+\b[^>]*>", " ", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)

    lines: List[str] = []
    total_len = 0
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or re.fullmatch(r"[\s|:\-*=_~`]+", line):
            continue
        line = re.sub(r"^(?:#{1,6}|>+|\*|-|\d+\.)\s+", "", line)
        line = re.sub(r"\*\*([^*]+)\*\*", r"\1", line)
        line = re.sub(r"\s+", " ", line).strip()
        if len(line) < 4 or _is_nav_line(line):
            continue
        if lines and line.lower() == lines[-1].lower():
            continue
        lines.append(line)
        total_len += len(line) + 3
        if total_len >= limit + 40:
            break
    return _truncate_cleanly(" / ".join(lines), limit)


def _extract_github_html_readme(raw_html: str, *, limit: int = _README_EXCERPT_LIMIT) -> str:
    if not raw_html:
        return ""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(raw_html, "html.parser")
    article = soup.select_one("article.markdown-body")
    if article is None:
        return ""
    for tag in article.select("pre, table.highlight, svg, img, picture, script, style"):
        tag.decompose()
    lines: List[str] = []
    total_len = 0
    for el in article.find_all(["p", "li", "h1", "h2", "h3"]):
        txt = re.sub(r"\s+", " ", html.unescape(el.get_text(" ", strip=True))).strip()
        if len(txt) < 6 or _is_nav_line(txt):
            continue
        if txt not in lines:
            lines.append(txt)
            total_len += len(txt) + 3
        if total_len >= limit + 40:
            break
    return _truncate_cleanly(" / ".join(lines), limit)


async def _read_bounded_bytes(response: httpx.Response, max_bytes: int) -> bytes:
    """严格按字节上限流式读取响应体(含单大块切片与 gzip/deflate 解压上限保护,Codex R1 P2-1)。"""
    if max_bytes <= 0:
        return b""
    chunk_hint = min(8192, max_bytes)
    chunks: List[bytes] = []
    size = 0
    encoding = (response.headers.get("content-encoding") or "").strip().lower()

    if not hasattr(response, "_content") and encoding in ("gzip", "x-gzip", "deflate"):
        is_deflate = encoding == "deflate"
        decoder = zlib.decompressobj(zlib.MAX_WBITS if is_deflate else (zlib.MAX_WBITS | 16))
        first_chunk = True
        async for raw_chunk in response.aiter_raw(chunk_size=chunk_hint):
            if not raw_chunk:
                continue
            remaining = max_bytes - size
            if remaining <= 0:
                break
            try:
                piece = decoder.decompress(raw_chunk, max_length=remaining)
            except zlib.error:
                if is_deflate and first_chunk:
                    decoder = zlib.decompressobj(-zlib.MAX_WBITS)
                    piece = decoder.decompress(raw_chunk, max_length=remaining)
                else:
                    raise
            first_chunk = False
            if piece:
                chunks.append(piece)
                size += len(piece)
            if size >= max_bytes:
                break
        if size < max_bytes and not decoder.unconsumed_tail:
            tail = decoder.flush(max_bytes - size)
            if tail:
                chunks.append(tail[: max_bytes - size])
        return b"".join(chunks)

    iterator = (
        response.aiter_raw(chunk_size=chunk_hint)
        if not hasattr(response, "_content") and encoding in ("", "identity")
        else response.aiter_bytes(chunk_size=chunk_hint)
    )
    async for chunk in iterator:
        remaining = max_bytes - size
        if remaining <= 0:
            break
        piece = chunk[:remaining]
        if piece:
            chunks.append(piece)
            size += len(piece)
        if size >= max_bytes:
            break
    return b"".join(chunks)


async def _fetch_one_readme(client: httpx.AsyncClient, repo: str) -> str:
    if not _is_safe_repo(repo):
        return ""
    for filename in ("README.md", "readme.md"):
        url = f"https://raw.githubusercontent.com/{repo}/HEAD/{filename}"
        try:
            async with client.stream("GET", url) as resp:
                if resp.status_code == 200 and (resp.url.host or "").lower() in _ALLOWED_README_HOSTS:
                    raw = (await _read_bounded_bytes(resp, _README_MAX_BYTES)).decode("utf-8", errors="replace")
                    cleaned = clean_readme_excerpt(raw)
                    if cleaned:
                        return cleaned
        except Exception:  # noqa: BLE001 最佳努力,网络或单仓失败绝不阻断主流程
            break

    try:
        async with client.stream("GET", f"https://github.com/{repo}") as resp:
            if resp.status_code == 200 and (resp.url.host or "").lower() in _ALLOWED_README_HOSTS:
                raw_html = (await _read_bounded_bytes(resp, _README_HTML_MAX_BYTES)).decode("utf-8", errors="replace")
                return _extract_github_html_readme(raw_html)
    except Exception:  # noqa: BLE001
        return ""
    return ""


async def fetch_readme_excerpts(
    items: List[Dict[str, Any]],
    *,
    progress_cb: Optional[Callable[[int, int], None]] = None,
) -> Dict[str, str]:
    """并发获取候选仓库的首屏 README 摘录,返回 ``{repo_lower: excerpt}``。"""
    repos: List[str] = []
    seen = set()
    for item in items:
        repo = str(item.get("repo") or "").strip()
        key = repo.lower()
        if repo and key not in seen and _is_safe_repo(repo):
            seen.add(key)
            repos.append(repo)
    if not repos:
        return {}

    total = len(repos)
    done = 0
    sem = asyncio.Semaphore(_README_CONCURRENCY)
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; DoramiSourceArchive/3.70)",
        "Accept-Encoding": "identity",
    }
    out: Dict[str, str] = {}

    async with httpx.AsyncClient(
        timeout=_README_TIMEOUT_SECONDS, follow_redirects=True, headers=headers
    ) as client:

        async def _worker(repo_name: str) -> None:
            nonlocal done
            async with sem:
                try:
                    # 单仓总耗时硬上限(覆盖多次回退与慢速滴流响应,Codex R1 P2-2)
                    async with asyncio.timeout(_README_TIMEOUT_SECONDS):
                        excerpt = await _fetch_one_readme(client, repo_name)
                except Exception:  # noqa: BLE001 含 TimeoutError
                    excerpt = ""
            out[repo_name.lower()] = excerpt
            done += 1
            if progress_cb is not None:
                progress_cb(done, total)

        await asyncio.gather(*(_worker(repo_name) for repo_name in repos))

    return out


# ── 加工:挑选 ────────────────────────────────────────────────────────────────


def _clean_text(value: Any, *, limit: int = _MODEL_TEXT_LIMIT) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def _clean_description(value: Any, *, limit: int = _DESCRIPTION_LIMIT) -> str:
    normalized = re.sub(r"\s+", " ", str(value or "")).strip()
    return _truncate_cleanly(normalized, limit, ellipsis=True)


def validate_picks(
    payload: Dict[str, Any], items: List[Dict[str, Any]], *, pick_count: int, ai_only: bool
) -> List[Dict[str, Any]]:
    """把模型的回答对到榜单上:榜单里没有的仓库、缺说明的、重复的都丢掉;``ai_only`` 时只留 AI 一组。

    分清两种「空」:答得不成样子(不是对象、``picks`` 不是表、非空但没有一条对得上榜单且带说明)抛
    ``LLMError``——那是模型出错,不能据此说榜单里没有合适的仓库;符合约定的空(``picks`` 是空表,
    或对得上的都不是 AI 一组)才返回空表,由调用方决定算跳过还是失败。
    """
    by_repo = {str(item["repo"]).strip().lower(): item for item in items}
    raw = payload.get("picks") if isinstance(payload, dict) else None
    if not isinstance(raw, list):
        raise LLMError("模型返回的格式不对:没有 picks 列表")
    picks: List[Dict[str, Any]] = []
    seen = set()
    usable = 0          # 对得上榜单、带说明的条目数(不论分组、不论是否超出个数)
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("repo") or "").strip().lower()
        item = by_repo.get(key)
        summary = _clean_text(entry.get("summary"))
        if item is None or key in seen or not summary:
            continue
        usable += 1
        if len(picks) >= pick_count:
            continue
        group = "ai" if str(entry.get("group") or "").strip().lower() == "ai" else "tool"
        if ai_only and group != "ai":
            continue
        seen.add(key)
        picks.append({
            "rank": item.get("rank"),
            "repo": item["repo"],
            "url": item.get("url") or f"https://github.com/{item['repo']}",
            "description": _clean_description(item.get("description")),
            "language": str(item.get("language") or ""),
            "stars": item.get("stars") or 0,
            "stars_today": str(item.get("stars_today") or ""),
            "group": group,
            "summary": summary,
            "why": _clean_text(entry.get("why")),
        })
    if raw and not usable:
        raise LLMError("模型挑的仓库都不在榜单里,或者没有写说明")
    return picks


async def pick_repositories(
    items: List[Dict[str, Any]],
    *,
    pick_count: int,
    ai_only: bool,
    llm_config: config.LLMConfig,
    triggered_by: Optional[str],
    readmes: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """一次辅助档调用。``chat_completion`` 永不打印 api_key;测试经 monkeypatch 本模块的 ``chat_completion`` 打桩。"""
    system = prompts.TRENDING_PICKS_SYSTEM_PROMPT.format(
        pick_count=pick_count,
        scope_rule=prompts.TRENDING_PICKS_SCOPE_AI_ONLY if ai_only else prompts.TRENDING_PICKS_SCOPE_ANY,
    )
    readme_map = readmes or {}
    board = []
    for item in items:
        row = {key: item.get(key) for key in ("rank", "repo", "description", "language", "stars", "stars_today")}
        excerpt = readme_map.get(str(item.get("repo") or "").strip().lower(), "")
        if excerpt:
            row["readme"] = excerpt
        board.append(row)

    text = await chat_completion(
        messages=[
            ChatMessage(role="system", content=system),
            ChatMessage(role="user", content=json.dumps(board, ensure_ascii=False)),
        ],
        config=llm_config.for_aux(),
        temperature=0.2,
        max_tokens=2400,
        response_json=True,
        usage_meta=UsageMeta(purpose=USAGE_PURPOSE, username=(triggered_by or USAGE_SYSTEM)),
    )
    if not (text or "").strip():
        raise LLMError("模型返回为空")
    return validate_picks(parse_json_object(text), items, pick_count=pick_count, ai_only=ai_only)


# ── 产出:确定性渲染 ───────────────────────────────────────────────────────────

_GROUP_TITLES = (("ai", "AI 相关"), ("tool", "开发工具与项目"))


def _today_digits(raw: Any) -> str:
    return re.sub(r"[^\d,]", "", str(raw or ""))


def _escape_markdown_inline(text: str) -> str:
    """把外部纯文本安全嵌进单行 Markdown(防止 ``<T>`` 被当 HTML 丢弃、``$`` 触发公式或 ``*``/``[`` 变形,Codex R1 P3-3)。"""
    return _MD_INLINE_ESCAPE_RE.sub(r"\\\1", text)


def _safe_http_url(raw: Any, fallback: str = "") -> str:
    url = str(raw or "").strip()
    if url.startswith(("https://", "http://")) and not re.search(r"[\s()<>]", url):
        return url
    return fallback


def _heat(item: Dict[str, Any]) -> str:
    today = _today_digits(item.get("stars_today"))
    try:
        stars = f"{int(item.get('stars') or 0):,}"
    except (TypeError, ValueError):
        stars = str(item.get("stars") or "")
    lang = _escape_markdown_inline(str(item.get("language") or "").strip())
    parts = [f"⭐ {stars}" + (f"（+{today} today）" if today else ""), lang]
    return " · ".join(part for part in parts if part)


def _format_citation(
    *, ranking_title: str, item_count: int, ranking_url: str = "", fetched_at: str = ""
) -> str:
    clean_url = _safe_http_url(ranking_url)
    stamp_dt = _parse_local_datetime(fetched_at)
    stamp = stamp_dt.strftime("%Y-%m-%d %H:%M") if stamp_dt is not None else ""
    if stamp:
        label = f"[{INPUT_SOURCE_NAME}]({clean_url})" if clean_url else INPUT_SOURCE_NAME
        return f"> 取材自 {label}（{stamp} 采集，共 {item_count} 个仓库）"
    safe_title = _escape_markdown_inline(ranking_title)
    label = f"[{safe_title}]({clean_url})" if clean_url else safe_title
    return f"> 取材自 {label}（共 {item_count} 个仓库）"


def _format_rest_line(item: Dict[str, Any]) -> str:
    repo = str(item["repo"]).strip()
    safe_repo = _escape_markdown_inline(repo)
    fallback_url = f"https://github.com/{repo}" if _is_safe_repo(repo) else ""
    url = _safe_http_url(item.get("url"), fallback=fallback_url)
    today = _today_digits(item.get("stars_today"))
    lang = _escape_markdown_inline(str(item.get("language") or "").strip())
    meta_parts = [f"+{today} today" if today else "", lang]
    meta = " · ".join(part for part in meta_parts if part)
    repo_part = f"**[{safe_repo}]({url})**" if url else f"**{safe_repo}**"
    head = f"- {repo_part}" + (f"（{meta}）" if meta else "")
    blurb = _escape_markdown_inline(_clean_description(item.get("description"), limit=_REST_BLURB_LIMIT))
    return f"{head} — {blurb}" if blurb else head


def render_markdown(
    picks: List[Dict[str, Any]],
    items: List[Dict[str, Any]],
    *,
    ranking_title: str,
    ranking_url: str = "",
    fetched_at: str = "",
) -> str:
    """条目 → 正文。分两组(AI 相关 / 开发工具与项目),组内带序号卡片;榜单其余单行速览。"""
    blocks: List[str] = [
        _format_citation(
            ranking_title=ranking_title,
            item_count=len(items),
            ranking_url=ranking_url,
            fetched_at=fetched_at,
        )
    ]
    for group, title in _GROUP_TITLES:
        chosen = [pick for pick in picks if pick["group"] == group]
        if not chosen:
            continue
        blocks.append(f"### {title}")
        for idx, pick in enumerate(chosen, start=1):
            safe_repo = _escape_markdown_inline(str(pick["repo"]).strip())
            fallback_url = f"https://github.com/{pick['repo']}" if _is_safe_repo(pick["repo"]) else ""
            pick_url = _safe_http_url(pick.get("url"), fallback=fallback_url)
            title_link = f"[{safe_repo}]({pick_url})" if pick_url else safe_repo
            lines = [
                f"#### {idx}. {title_link}\n{_heat(pick)}",
                pick["summary"],
            ]
            if pick["why"]:
                lines.append(f"**为什么值得看**：{pick['why']}")
            blocks.append("\n\n".join(lines))
    picked = {pick["repo"] for pick in picks}
    rest = [item for item in items if item["repo"] not in picked]
    if rest:
        blocks.append("### 榜单其余")
        blocks.append("\n".join(_format_rest_line(item) for item in rest))
    return "\n\n".join(blocks)


# ── 生成 ──────────────────────────────────────────────────────────────────────

_LOCK = threading.Lock()


def _record(session: Session, payload: Dict[str, Any]) -> None:
    kv.set_json_setting(session, KEY_LAST_RUN, payload)


def _skip(engine, *, started_at: str, report_date: str, trigger: str, reason: str) -> Dict[str, Any]:
    logger.info("精读[%s]：跳过（%s）", report_date, reason)
    set_progress("skipped", reason)
    with Session(engine) as session:
        _record(session, {
            "status": "skipped", "reason": reason, "started_at": started_at,
            "ended_at": datetime.now().isoformat(), "report_date": report_date,
            "article_id": None, "error_message": None,
        })
    return {"status": "skipped", "reason": reason, "report_date": report_date, "trigger": trigger}


async def generate(
    *,
    storage,
    trigger: str = "manual",
    triggered_by: Optional[str] = None,
    llm_config: Optional[config.LLMConfig] = None,
) -> Dict[str, Any]:
    """跑一次。成功 / 跳过都记进「上次结果」并返回;失败记下原因再把异常抛给调用方。"""
    if not _LOCK.acquire(blocking=False):
        raise RuntimeError("精读正在生成，请等待当前任务结束")
    started_at = datetime.now().isoformat()
    report_date = _today()
    try:
        return await _generate(
            storage=storage, trigger=trigger, triggered_by=triggered_by, llm_config=llm_config,
            started_at=started_at, report_date=report_date,
        )
    except Exception as exc:  # noqa: BLE001 记下失败再抛:泳道上要看得到「今天失败 · 原因」
        message = str(exc) or type(exc).__name__
        set_progress("error", message)
        try:
            with Session(storage.engine) as session:
                _record(session, {
                    "status": "failed", "started_at": started_at, "ended_at": datetime.now().isoformat(),
                    "report_date": report_date, "article_id": None, "error_message": message,
                })
        except Exception:  # noqa: BLE001 记不下来不该盖住原来的错误
            logger.warning("精读[%s]：失败原因没能记下", report_date, exc_info=True)
        raise
    finally:
        _LOCK.release()


async def _generate(
    *, storage, trigger: str, triggered_by: Optional[str], llm_config: Optional[config.LLMConfig],
    started_at: str, report_date: str,
) -> Dict[str, Any]:
    engine = storage.engine
    article_id = f"{FLOW_ID}_{report_date}"
    logger.info("精读[%s]：开始生成（trigger=%s）", report_date, trigger)
    set_progress("reading", "读取最新一期日榜")

    with Session(engine) as session:
        cfg = llm_config or kv.resolve_llm_config(session)
        settings = read_config(session)
        today_period = session.get(ArticleRecord, article_id)
        from_upstream = today_period is not None and is_upstream_copy(today_period)
        ranking = latest_ranking(session)
        if ranking is None:
            ranking_id = ranking_title = ranking_url = ranking_fetched = ""
            items: List[Dict[str, Any]] = []
            used_by = None
            stale = False
        else:
            ranking_id = ranking.id
            ranking_title = ranking.title or INPUT_SOURCE_NAME
            ranking_url = ranking.source_url or DEFAULT_TRENDING_URL
            ranking_fetched = ranking.fetched_date or ranking.publish_date or ""
            items = ranking_items(ranking)
            used = period_using(session, ranking.id)
            used_by = used.id if used is not None else None
            stale = is_ranking_stale(ranking, report_date=report_date)

    # 接了上游的节点上,今天这一期可能是同步来的:本机不重写它(改了正文却还带着上游的版本印记,
    # 下游收不到这次改动,上游重放又会盖回去)。定时、手动都一样。
    if from_upstream:
        return _skip(engine, started_at=started_at, report_date=report_date, trigger=trigger, reason=SKIP_UPSTREAM_PERIOD)
    if not ranking_id:
        return _skip(engine, started_at=started_at, report_date=report_date, trigger=trigger, reason=SKIP_NO_TRENDING)
    # 这条日榜写过了:定时一律跳过;手动只在「写的就是今天这一期」时重写(改了旋钮想重出一版),
    # 否则同一条榜单会落成两期。
    if used_by is not None and (trigger != "manual" or used_by != article_id):
        return _skip(engine, started_at=started_at, report_date=report_date, trigger=trigger, reason=SKIP_NO_NEW_TRENDING)
    # 未写过或准备重写的日榜超出 36 小时新鲜度窗口:拒绝把陈旧旧榜冠以今天日期发出。
    if stale:
        return _skip(engine, started_at=started_at, report_date=report_date, trigger=trigger, reason=SKIP_STALE_TRENDING)
    if not items:
        raise RuntimeError("日榜记录里没有可用的条目")
    if not cfg.configured:
        raise LLMNotConfigured("LLM 未配置（需在设置中填写 base_url / api_key / model）")

    set_progress("reading", f"读取仓库说明 0/{len(items)}", done=0, total=len(items))
    readmes = await fetch_readme_excerpts(
        items,
        progress_cb=lambda done, total: set_progress(
            "reading", f"读取仓库说明 {done}/{total}", done=done, total=total
        ),
    )

    set_progress("picking", f"从 {len(items)} 个仓库里挑 {settings['pick_count']} 个")
    picks = await pick_repositories(
        items,
        pick_count=settings["pick_count"],
        ai_only=settings["ai_only"],
        llm_config=cfg,
        triggered_by=triggered_by,
        readmes=readmes,
    )
    if not picks:
        if settings["ai_only"]:
            return _skip(engine, started_at=started_at, report_date=report_date, trigger=trigger, reason=SKIP_NO_AI_REPOS)
        raise LLMError("模型没有挑出任何仓库")

    set_progress("writing", "写入")
    generated_at = datetime.now().isoformat()
    content_obj = TrendingPicksContent(
        id=article_id,
        title=f"{FLOW_NAME} · {report_date}",
        source_url="",
        publish_date=report_date,
        content=render_markdown(
            picks,
            items,
            ranking_title=ranking_title,
            ranking_url=ranking_url,
            fetched_at=ranking_fetched,
        ),
        has_content=True,
        report_date=report_date,
        items=picks,
        picks_count=len(picks),
        repo_count=len(items),
        trending_article_id=ranking_id,
        llm_model=cfg.for_aux().model,
        generated_at=generated_at,
    )
    content_obj.source_id = SOURCE_ID
    with Session(engine) as session:
        persist_generated_article(session, content_obj)
        kv._stage_setting(session, KEY_LAST_RUN, json.dumps({
            "status": "success", "started_at": started_at, "ended_at": datetime.now().isoformat(),
            "report_date": report_date, "article_id": article_id, "error_message": None,
            "picks_count": len(picks), "repo_count": len(items), "trending_article_id": ranking_id,
        }, ensure_ascii=False))
        session.commit()

    logger.info("精读[%s]：生成完成，选 %d 个 / 榜单 %d 个", report_date, len(picks), len(items))
    set_progress("done", f"完成 · 选 {len(picks)} 个")
    return {
        "status": "success", "report_date": report_date, "article_id": article_id,
        "picks_count": len(picks), "repo_count": len(items), "trigger": trigger,
    }
