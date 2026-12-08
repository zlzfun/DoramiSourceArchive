"""GitHub 本周精选:第一个不是公共日报的生成流程(issue #72,体验与口径重构见 issue #356)。

取材 → 加工 → 产出:

- **取材**:运行流程时直接实时抓取 GitHub Trending 周榜(``https://github.com/trending?since=weekly``),
  自给自足,不依赖另配采集任务;随后并发补抓候选仓库首屏 README 摘录(流式限长、域名白名单、单仓超时守卫,
  单仓异常静默回退为空串)。
- **加工**:辅助模型一次调用,结合仓库自述与 README 摘录拟定当期焦点标题、挑出值得了解的项目,并为每个项目写
  一段连贯平实的简体中文技术说明(不设生硬小标题,严禁复读星数/语言与 AI 套话)。
- **产出**:系统源 ``dorami_trending_picks`` 下的一条 ``trending_picks`` 条目,正文由代码按条目确定性渲染
  (与公共日报同一个思路:条目是枢纽,Markdown 是渲染)。一周一期,按北京时间的 ISO 周次(``YYYY-Www``)幂等:
  定时运行遇到本周已有记录即跳过,手动运行就地覆盖本周记录(上游同步副本除外)。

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
from sqlalchemy import func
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
FLOW_NAME = "GitHub 本周精选"
SOURCE_ID = "dorami_trending_picks"
CONTENT_TYPE = TrendingPicksContent.content_type
INPUT_SOURCE_NAME = "GitHub Trending 周榜"
WEEKLY_TRENDING_URL = "https://github.com/trending?since=weekly"

DEFAULT_CRON = "30 9 * * mon"   # 每周一早上 09:30(APScheduler day_of_week 数字 0=周一/1=周二,统一写英文 mon 消除歧义)
PHASES: Tuple[str, ...] = ("读榜", "挑选", "成稿")
PHASE_INDEX = {"reading": 0, "picking": 1, "writing": 2}

KEY_ENABLED = f"flow:{FLOW_ID}:enabled"
KEY_CRON = f"flow:{FLOW_ID}:cron"
KEY_CONFIG = f"flow:{FLOW_ID}:config"
KEY_LAST_RUN = f"flow:{FLOW_ID}:last_run"
KEY_LAST_FETCHED_AT = f"flow:{FLOW_ID}:last_fetched_at"

PICK_COUNT_DEFAULT = 6
PICK_COUNT_MIN = 1
PICK_COUNT_MAX = 10
AI_ONLY_DEFAULT = True
TRENDING_LIMIT_DEFAULT = 25

USAGE_PURPOSE = "trending_picks"
USAGE_SYSTEM = "system"
_TITLE_TEXT_LIMIT = 60
_NOTE_TEXT_LIMIT = 240      # 提示词要求 80–110 字(不超 130 字),这里挡跑飞的输出并按词边界收尾
_DESCRIPTION_LIMIT = 500    # 落库扩展字段里保留的仓库原自述上限(按词边界收尾,避免半词硬截)
_REST_BLURB_LIMIT = 90      # 「榜单其余」单行速览的原自述长度上限
_README_EXCERPT_LIMIT = 650
_README_MAX_BYTES = 24 * 1024
_README_HTML_MAX_BYTES = 256 * 1024
_TRENDING_HTML_MAX_BYTES = 2 * 1024 * 1024
_README_CONCURRENCY = 6
_README_TIMEOUT_SECONDS = 6.0
_TRENDING_TIMEOUT_SECONDS = 15.0

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_ALLOWED_README_HOSTS = frozenset({"raw.githubusercontent.com", "github.com"})
_MD_INLINE_ESCAPE_RE = re.compile(r"([\\`*_\[\]<>~$])")

SKIP_WEEK_EXISTS = "本周已生成过一期"
SKIP_NO_AI_REPOS = "榜单里没有 AI 相关的仓库"
SKIP_UPSTREAM_PERIOD = "本期由上游同步而来"


# ── 进度(内存,只供前端轮询;单进程有效,不持久化)────────────────────────────────

_PROGRESS: Dict[str, Any] = {"phase": "idle", "message": "", "done": 0, "total": 0, "updated_at": 0.0}


def set_progress(phase: str, message: str = "", *, done: int = 0, total: int = 0) -> None:
    """phase ∈ idle / reading / picking / writing / done / skipped / error。"""
    _PROGRESS.update({"phase": phase, "message": message, "done": done, "total": total, "updated_at": time.time()})


def get_progress() -> Dict[str, Any]:
    return dict(_PROGRESS)


# ── 配置与状态 ────────────────────────────────────────────────────────────────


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


def last_fetched_at(session: Session) -> str:
    """最近一次成功抓到 GitHub Trending 周榜的时刻(ISO 字符串;从未抓取时为空串)。"""
    stamp = kv.get_setting(session, KEY_LAST_FETCHED_AT, "").strip()
    if stamp:
        return stamp
    run = last_run(session)
    return str((run or {}).get("fetched_at") or "").strip()


# ── 日期与 ISO 周次幂等 ────────────────────────────────────────────────────────


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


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


def week_bounds_of(report_date: str) -> Tuple[str, str, str]:
    """给定 ``YYYY-MM-DD``,返回 ``(week_id, monday_iso, sunday_iso)``,如 ``("2026-W49", "2026-11-30", "2026-12-06")``。"""
    day = datetime.strptime(report_date[:10], "%Y-%m-%d").date()
    iso_year, iso_week, _ = day.isocalendar()
    monday = day - timedelta(days=day.weekday())
    sunday = monday + timedelta(days=6)
    return f"{iso_year}-W{iso_week:02d}", monday.isoformat(), sunday.isoformat()


def week_id_of(report_date: str) -> str:
    return week_bounds_of(report_date)[0]


def period_article_id(report_date: str) -> str:
    return f"{FLOW_ID}_{week_id_of(report_date)}"


# ── 取材:实时周榜抓取 + 首屏 README 轻量补抓 ───────────────────────────────────


def _is_safe_repo(repo: str) -> bool:
    cleaned = str(repo or "").strip()
    if not _REPO_RE.fullmatch(cleaned):
        return False
    return not any(part in {".", ".."} for part in cleaned.split("/"))


def _int_of(text: str) -> int:
    digits = re.sub(r"[^\d]", "", text or "")
    return int(digits) if digits else 0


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


_SUPPORTED_ENCODINGS = frozenset({"", "identity", "gzip", "x-gzip", "deflate"})
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECTS = 5


class _DisallowedRedirectError(RuntimeError):
    """重定向或请求目标超出允许的 HTTPS 443 GitHub 域名白名单。"""


def _is_allowed_github_url(target: httpx.URL) -> bool:
    """发请求前校验每一跳 URL:仅允许无凭据的 HTTPS 默认端口白名单主机(Codex R3 P2-2)。"""
    return (
        (target.scheme or "").lower() == "https"
        and (target.host or "").lower() in _ALLOWED_README_HOSTS
        and target.port in (None, 443)
        and not target.username
        and not target.password
    )


async def _iter_raw_chunks(response: httpx.Response, chunk_hint: int):
    raw_mem = getattr(response, "_content", None)
    if isinstance(raw_mem, (bytes, bytearray)) and response.is_stream_consumed:
        for idx in range(0, len(raw_mem), chunk_hint):
            yield bytes(raw_mem[idx : idx + chunk_hint])
        return
    async for chunk in response.aiter_raw(chunk_size=chunk_hint):
        yield chunk


async def _read_bounded_bytes(response: httpx.Response, max_bytes: int) -> bytes:
    """严格按字节上限流式读取响应体:仅允许受控单层编码,拒绝多重压缩编码绕过(Codex P2-1 / R3 P2-3)。"""
    if max_bytes <= 0:
        return b""
    encodings = [
        part.strip().lower()
        for raw in response.headers.get_list("content-encoding")
        for part in raw.split(",")
        if part.strip()
    ]
    if len(encodings) > 1 or (encodings and encodings[0] not in _SUPPORTED_ENCODINGS):
        joined = ", ".join(encodings) or (response.headers.get("content-encoding") or "")
        raise ValueError(f"不支持的响应压缩编码: {joined}")
    encoding = encodings[0] if encodings else ""

    chunk_hint = min(8192, max_bytes)
    chunks: List[bytes] = []
    size = 0

    if encoding in ("gzip", "x-gzip", "deflate"):
        is_deflate = encoding == "deflate"
        decoder = zlib.decompressobj(zlib.MAX_WBITS if is_deflate else (zlib.MAX_WBITS | 16))
        first_chunk = True
        async for raw_chunk in _iter_raw_chunks(response, chunk_hint):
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

    async for chunk in _iter_raw_chunks(response, chunk_hint):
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


async def _stream_allowed_get(
    client: httpx.AsyncClient, url: str, *, max_bytes: int
) -> Tuple[int, bytes]:
    """关闭自动重定向,每一跳发出请求前统一校验 HTTPS / 域名 / 端口白名单(禁止目标零请求触达)。"""
    current = httpx.URL(url)
    for _ in range(_MAX_REDIRECTS + 1):
        if not _is_allowed_github_url(current):
            raise _DisallowedRedirectError("目标地址不在允许的 GitHub 域名白名单内")
        async with client.stream("GET", current, follow_redirects=False) as resp:
            if resp.status_code in _REDIRECT_STATUSES:
                location = (resp.headers.get("location") or "").strip()
                if not location:
                    return resp.status_code, b""
                current = current.join(location)
                continue
            if resp.status_code != 200:
                return resp.status_code, b""
            return 200, await _read_bounded_bytes(resp, max_bytes)
    raise RuntimeError("重定向次数过多")


def parse_trending_html(raw_html: str, *, limit: int = TRENDING_LIMIT_DEFAULT) -> List[Dict[str, Any]]:
    """解析 GitHub Trending SSR 页面中的 ``article.Box-row`` 仓库卡片。"""
    if not raw_html or limit <= 0:
        return []
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(raw_html, "html.parser")
    parsed: List[Dict[str, Any]] = []
    for row in soup.select("article.Box-row"):
        anchor = row.select_one("h2 a")
        if anchor is None:
            continue
        full_name = "".join(anchor.get_text().split())
        if not _is_safe_repo(full_name):
            continue
        desc_el = row.select_one("p")
        lang_el = row.select_one('[itemprop="programmingLanguage"]')
        stars_el = row.select_one('a[href$="/stargazers"]')
        delta_el = row.select_one("span.d-inline-block.float-sm-right")
        parsed.append({
            "rank": len(parsed) + 1,
            "repo": full_name,
            "url": f"https://github.com/{full_name}",
            "description": desc_el.get_text(" ", strip=True) if desc_el else "",
            "language": lang_el.get_text(strip=True) if lang_el else "",
            "stars": _int_of(stars_el.get_text(strip=True) if stars_el else ""),
            "stars_today": delta_el.get_text(" ", strip=True) if delta_el else "",
        })
        if len(parsed) >= limit:
            break
    return parsed


async def fetch_weekly_trending(*, limit: int = TRENDING_LIMIT_DEFAULT) -> Tuple[List[Dict[str, Any]], str]:
    """实时抓取 GitHub Trending 周榜(逐跳域名白名单 + 流式限长 + 总超时守卫),返回 ``(items, fetched_at_iso)``。"""
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; DoramiSourceArchive/3.70)",
        "Accept-Encoding": "identity",
    }
    try:
        async with httpx.AsyncClient(
            timeout=_TRENDING_TIMEOUT_SECONDS, follow_redirects=False, headers=headers
        ) as client:
            async with asyncio.timeout(_TRENDING_TIMEOUT_SECONDS):
                status, raw_bytes = await _stream_allowed_get(
                    client, WEEKLY_TRENDING_URL, max_bytes=_TRENDING_HTML_MAX_BYTES
                )
                if status != 200:
                    raise RuntimeError(f"GitHub Trending 周榜请求失败（HTTP {status}）")
                raw_html = raw_bytes.decode("utf-8", errors="replace")
    except _DisallowedRedirectError as exc:
        raise RuntimeError(f"GitHub Trending 周榜重定向到了非预期域名（{exc}）") from exc
    except RuntimeError:
        raise
    except Exception as exc:  # noqa: BLE001 网络超时、非法压缩编码或连接异常统一包装成可读错误
        raise RuntimeError(f"GitHub Trending 周榜拉取失败：{exc}") from exc

    items = parse_trending_html(raw_html, limit=limit)
    if not items:
        raise RuntimeError("GitHub Trending 周榜页面解析为空（页面结构可能变更）")
    return items, datetime.now().isoformat()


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


async def _fetch_one_readme(client: httpx.AsyncClient, repo: str) -> str:
    if not _is_safe_repo(repo):
        return ""
    for filename in ("README.md", "readme.md"):
        url = f"https://raw.githubusercontent.com/{repo}/HEAD/{filename}"
        try:
            status, raw_bytes = await _stream_allowed_get(client, url, max_bytes=_README_MAX_BYTES)
            if status == 200:
                cleaned = clean_readme_excerpt(raw_bytes.decode("utf-8", errors="replace"))
                if cleaned:
                    return cleaned
        except Exception:  # noqa: BLE001 最佳努力,网络或单仓失败绝不阻断主流程
            break

    try:
        status, html_bytes = await _stream_allowed_get(
            client, f"https://github.com/{repo}", max_bytes=_README_HTML_MAX_BYTES
        )
        if status == 200:
            return _extract_github_html_readme(html_bytes.decode("utf-8", errors="replace"))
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
        timeout=_README_TIMEOUT_SECONDS, follow_redirects=False, headers=headers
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


# ── 加工:拟标题与挑选 ──────────────────────────────────────────────────────────


def _clean_note(value: Any, *, limit: int = _NOTE_TEXT_LIMIT) -> str:
    normalized = re.sub(r"\s+", " ", str(value or "")).strip()
    normalized = re.sub(r"^\*{0,2}(?:为什么值得看|推荐理由)\*{0,2}\s*[：:]\s*", "", normalized)
    normalized = re.sub(r"\s+\*{0,2}(?:为什么值得看|推荐理由)\*{0,2}\s*[：:]\s*", " ", normalized)
    return _truncate_cleanly(normalized, limit)


def _clean_description(value: Any, *, limit: int = _DESCRIPTION_LIMIT) -> str:
    normalized = re.sub(r"\s+", " ", str(value or "")).strip()
    return _truncate_cleanly(normalized, limit, ellipsis=True)


def default_issue_title(picks: List[Dict[str, Any]]) -> str:
    """模型未返回合规标题时的确定性兜底标题(提取头牌仓库短名)。"""
    names = [str(p.get("repo") or "").split("/")[-1].strip() for p in picks if str(p.get("repo") or "").strip()]
    names = [n for n in names if n]
    if not names:
        return FLOW_NAME
    if len(names) == 1:
        return f"{names[0]} 开源项目精选"
    if len(names) == 2:
        return f"{names[0]} 与 {names[1]}"
    return f"{names[0]}、{names[1]} 等 {len(picks)} 个开源项目"


def resolve_issue_title(raw_title: Any, picks: List[Dict[str, Any]]) -> str:
    """清洗当期动态标题(剥去可能误带的栏目名/引号/感叹号);缺失或过短时回退到确定性标题。"""
    if not isinstance(raw_title, str):
        return default_issue_title(picks)
    text = re.sub(r"\s+", " ", raw_title).strip()
    text = re.sub(r"^[#>*`\s「『\"']+|[\s」』\"'`!！。]+$", "", text)
    text = re.sub(
        r"^(?:GitHub\s*)?(?:本周精选|Trending\s*(?:周榜|精选|精读)|周榜精选)\s*[：:·—\-|]+\s*",
        "",
        text,
        flags=re.I,
    )
    text = _truncate_cleanly(text, _TITLE_TEXT_LIMIT)
    if len(text) < 4:
        return default_issue_title(picks)
    return text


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
        note = _clean_note(entry.get("note") or entry.get("summary"))
        if item is None or key in seen or not note:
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
            "note": note,
            "summary": note,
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
) -> Tuple[str, List[Dict[str, Any]]]:
    """一次辅助档调用,返回 ``(issue_title, picks)``。``chat_completion`` 永不打印 api_key。"""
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
    parsed = parse_json_object(text)
    picks = validate_picks(parsed, items, pick_count=pick_count, ai_only=ai_only)
    title = resolve_issue_title(parsed.get("title") if isinstance(parsed, dict) else None, picks) if picks else ""
    return title, picks


# ── 产出:确定性渲染 ───────────────────────────────────────────────────────────

_GROUP_TITLES = (("ai", "AI 相关"), ("tool", "开发工具与项目"))


def _today_digits(raw: Any) -> str:
    return re.sub(r"[^\d,]", "", str(raw or ""))


def _stars_delta_label(raw: Any) -> str:
    text = str(raw or "").strip()
    digits = _today_digits(text)
    if not digits:
        return ""
    lowered = text.lower()
    if "week" in lowered:
        return f"+{digits} this week"
    if "month" in lowered:
        return f"+{digits} this month"
    return f"+{digits} today"


def _escape_markdown_inline(text: str) -> str:
    """把外部纯文本安全嵌进单行 Markdown(防止 ``<T>`` 被当 HTML 丢弃、``$`` 触发公式或 ``*``/``[`` 变形,Codex R1 P3-3)。"""
    return _MD_INLINE_ESCAPE_RE.sub(r"\\\1", text)


def _safe_http_url(raw: Any, fallback: str = "") -> str:
    url = str(raw or "").strip()
    if url.startswith(("https://", "http://")) and not re.search(r"[\s()<>]", url):
        return url
    return fallback


def _heat(item: Dict[str, Any]) -> str:
    delta = _stars_delta_label(item.get("stars_today"))
    try:
        stars = f"{int(item.get('stars') or 0):,}"
    except (TypeError, ValueError):
        stars = str(item.get("stars") or "")
    lang = _escape_markdown_inline(str(item.get("language") or "").strip())
    parts = [f"⭐ {stars}" + (f"（{delta}）" if delta else ""), lang]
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
    delta = _stars_delta_label(item.get("stars_today"))
    lang = _escape_markdown_inline(str(item.get("language") or "").strip())
    meta_parts = [delta, lang]
    meta = " · ".join(part for part in meta_parts if part)
    repo_part = f"**[{safe_repo}]({url})**" if url else f"**{safe_repo}**"
    head = f"- {repo_part}" + (f"（{meta}）" if meta else "")
    blurb = _escape_markdown_inline(_clean_description(item.get("description"), limit=_REST_BLURB_LIMIT))
    return f"{head} — {blurb}" if blurb else head


def render_markdown(
    picks: List[Dict[str, Any]],
    items: List[Dict[str, Any]],
    *,
    ranking_title: str = INPUT_SOURCE_NAME,
    ranking_url: str = "",
    fetched_at: str = "",
) -> str:
    """条目 → 正文。分两组(AI 相关 / 开发工具与项目),组内带序号卡片 + 单段平实说明;榜单其余单行速览。"""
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
            paragraph = (pick.get("note") or pick.get("summary") or "").strip()
            blocks.append(f"#### {idx}. {title_link}\n{_heat(pick)}\n\n{paragraph}")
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


def _skip(
    engine, *, started_at: str, report_date: str, trigger: str, reason: str, fetched_at: str = ""
) -> Dict[str, Any]:
    logger.info("周选[%s]：跳过（%s）", report_date, reason)
    set_progress("skipped", reason)
    with Session(engine) as session:
        payload: Dict[str, Any] = {
            "status": "skipped", "reason": reason, "started_at": started_at,
            "ended_at": datetime.now().isoformat(), "report_date": report_date,
            "article_id": None, "error_message": None,
        }
        if fetched_at:
            payload["fetched_at"] = fetched_at
        _record(session, payload)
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
        raise RuntimeError("周选正在生成，请等待当前任务结束")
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
            logger.warning("周选[%s]：失败原因没能记下", report_date, exc_info=True)
        raise
    finally:
        _LOCK.release()


async def _generate(
    *, storage, trigger: str, triggered_by: Optional[str], llm_config: Optional[config.LLMConfig],
    started_at: str, report_date: str,
) -> Dict[str, Any]:
    engine = storage.engine
    week_id, monday_iso, sunday_iso = week_bounds_of(report_date)
    article_id = f"{FLOW_ID}_{week_id}"
    logger.info("周选[%s / %s]：开始生成（trigger=%s）", report_date, week_id, trigger)

    with Session(engine) as session:
        cfg = llm_config or kv.resolve_llm_config(session)
        settings = read_config(session)
        existing = session.get(ArticleRecord, article_id)
        week_rows = session.exec(
            select(ArticleRecord).where(
                ArticleRecord.source_id == SOURCE_ID,
                func.substr(ArticleRecord.publish_date, 1, 10) >= monday_iso,
                func.substr(ArticleRecord.publish_date, 1, 10) <= sunday_iso,
            )
        ).all()
        seen_rows = list({row.id: row for row in ([existing] if existing else []) + list(week_rows)}.values())
        from_upstream = any(is_upstream_copy(row) for row in seen_rows)
        already_produced = bool(seen_rows)

    # 接了上游的节点上,本周这一期若是同步来的:本机不重写(同步行带上游印记,本机改动不推进修订号,上游重放还会盖回)
    if from_upstream:
        return _skip(engine, started_at=started_at, report_date=report_date, trigger=trigger, reason=SKIP_UPSTREAM_PERIOD)
    # 同一 ISO 周内定时只跑一期;手动触发允许重跑并就地覆盖本周记录(改了旋钮或想刷新当周榜单)
    if already_produced and trigger != "manual":
        return _skip(engine, started_at=started_at, report_date=report_date, trigger=trigger, reason=SKIP_WEEK_EXISTS)
    if not cfg.configured:
        raise LLMNotConfigured("LLM 未配置（需在设置中填写 base_url / api_key / model）")

    set_progress("reading", "抓取 GitHub Trending 周榜")
    items, fetched_at = await fetch_weekly_trending()
    if not items:
        raise RuntimeError("周榜里没有可用的条目")
    with Session(engine) as session:
        kv.set_setting(session, KEY_LAST_FETCHED_AT, fetched_at)

    set_progress("reading", f"读取仓库说明 0/{len(items)}", done=0, total=len(items))
    readmes = await fetch_readme_excerpts(
        items,
        progress_cb=lambda done, total: set_progress(
            "reading", f"读取仓库说明 {done}/{total}", done=done, total=total
        ),
    )

    set_progress("picking", f"从 {len(items)} 个仓库里挑 {settings['pick_count']} 个")
    issue_title, picks = await pick_repositories(
        items,
        pick_count=settings["pick_count"],
        ai_only=settings["ai_only"],
        llm_config=cfg,
        triggered_by=triggered_by,
        readmes=readmes,
    )
    if not picks:
        if settings["ai_only"]:
            return _skip(
                engine, started_at=started_at, report_date=report_date,
                trigger=trigger, reason=SKIP_NO_AI_REPOS, fetched_at=fetched_at,
            )
        raise LLMError("模型没有挑出任何仓库")

    set_progress("writing", "写入")
    generated_at = datetime.now().isoformat()
    trending_tag = f"weekly_{week_id}"
    content_obj = TrendingPicksContent(
        id=article_id,
        title=issue_title,
        source_url="",
        publish_date=report_date,
        content=render_markdown(
            picks,
            items,
            ranking_title=INPUT_SOURCE_NAME,
            ranking_url=WEEKLY_TRENDING_URL,
            fetched_at=fetched_at,
        ),
        has_content=True,
        report_date=report_date,
        items=picks,
        picks_count=len(picks),
        repo_count=len(items),
        trending_article_id=trending_tag,
        llm_model=cfg.for_aux().model,
        generated_at=generated_at,
    )
    content_obj.source_id = SOURCE_ID
    with Session(engine) as session:
        persist_generated_article(session, content_obj)
        kv._stage_setting(session, KEY_LAST_FETCHED_AT, fetched_at)
        kv._stage_setting(session, KEY_LAST_RUN, json.dumps({
            "status": "success", "started_at": started_at, "ended_at": datetime.now().isoformat(),
            "report_date": report_date, "article_id": article_id, "error_message": None,
            "picks_count": len(picks), "repo_count": len(items), "trending_article_id": trending_tag,
            "fetched_at": fetched_at,
        }, ensure_ascii=False))
        session.commit()

    logger.info("周选[%s / %s]：生成完成，选 %d 个 / 榜单 %d 个", report_date, week_id, len(picks), len(items))
    set_progress("done", f"完成 · 选 {len(picks)} 个")
    return {
        "status": "success", "report_date": report_date, "article_id": article_id,
        "picks_count": len(picks), "repo_count": len(items), "trigger": trigger,
    }
