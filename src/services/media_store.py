"""媒体库（图床）：正文外链图片的本地缓存与代理供给。

设计（2026-07 图床波，推翻早前「外链直连、不代理」决策）：
- **归档正文从不改写**——原始 URL 是档案的一部分；显示层统一经
  ``GET /api/media/proxy?url=`` 取图，本模块负责「URL → 本地缓存文件」。
- 寻址：``url_hash = sha256(url)`` 一行一 URL（MediaAssetRecord）；落盘按
  ``content_hash = sha256(字节)`` 去重（不同 URL 同字节共用一份文件）。
- 供给三径：缓存命中直接回文件；未命中即时下载（懒代理，阶段一）；抓取
  入库后异步预取（急下载，阶段二）+ 存量回填 job——三径共用 get_or_fetch。
- 防护：仅 http/https、解析后所有 IP 必须是公网地址（SSRF）；流式下载带
  字节上限；魔数嗅探确认真是图片（防把 CF 挑战页/错误页缓存成「图」）。
- 失败即负缓存（status=failed + 退避窗口），窗口内不再重试，避免打爆死链。
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import html as html_lib
import ipaddress
import json
import logging
import re
import tempfile
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import httpx
from sqlalchemy import or_, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select, func

from config import settings
from models.db import ArticleRecord, MediaAssetRecord
from services.arxiv_access import arxiv_request
from services.object_storage import ObjectStorage, ObjectStorageError, hash_file
from services.openai_media import download_openai_image, is_openai_image

logger = logging.getLogger("dorami.media")

# 负缓存退避：失败行在该窗口内不重试（窗口随失败次数线性放大，封顶一天）。
_RETRY_BASE_SECONDS = 6 * 3600
_RETRY_MAX_SECONDS = 24 * 3600
_UPLOAD_RETRY_SECONDS = 30

# 正文图链提取：markdown ![alt](url "title") 与内嵌 HTML <img src="...">。
# markdown URL 截断于空白或右括号（title 段自然剥离），支持 <url> 尖括号包裹。
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+[^)]*)?\)")
_HTML_IMAGE_RE = re.compile(r"<img[^>]+src=[\"']([^\"']+)[\"']", re.IGNORECASE)

# 魔数嗅探表：防止把非图片响应（HTML 挑战页等）缓存为图。SVG 单独判（文本格式）。
_MAGIC_SNIFF: Tuple[Tuple[bytes, str], ...] = (
    (b"\x89PNG", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF8", "image/gif"),
    (b"BM", "image/bmp"),
    (b"\x00\x00\x01\x00", "image/x-icon"),
)

_MIME_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/avif": ".avif",
    "image/svg+xml": ".svg",
    "image/bmp": ".bmp",
    "image/x-icon": ".ico",
    "image/tiff": ".tiff",
}

_DOWNLOAD_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
}


def _referer_for(url: str) -> str:
    """按图片域名推导 Referer——防盗链 CDN 的通用解。

    多数站点把图片放在子域（i.qbitai.com / mmbiz.qpic.cn），校验 Referer 是否
    来自自家站点。取图片域名去掉 i./img./static./cdn./mmbiz 等前缀后的主域作
    Referer（2026-07-20 实测：qbitai 无 Referer 403、带站内 Referer 200——
    该站占当时失败量的大头）。推不出主域时退回图片自身 origin。
    """
    parsed = urlparse(url)
    host = parsed.hostname or ""
    parts = host.split(".")
    # 三段及以上域名去掉首段子域（i.qbitai.com → qbitai.com），保留 co.uk 类不误伤
    if len(parts) >= 3 and parts[0] in {"i", "img", "imgs", "image", "images", "static", "cdn", "pic", "pics", "media", "assets", "mmbiz"}:
        host = ".".join(parts[1:])
    return f"{parsed.scheme}://{host}/"


def _now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def url_hash_of(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def resolve_image_url(url: str, source_url: str | None = None) -> str:
    """Resolve relative references without changing an archived absolute URL."""
    url = url.strip()
    if not url or url.startswith("#"):
        return ""
    try:
        if not urlparse(url).scheme and source_url and urlparse(source_url).scheme in {"http", "https"}:
            url = urljoin(source_url, url)
        parsed = urlparse(url)
        return url if parsed.scheme in {"http", "https"} and parsed.netloc and parsed.hostname else ""
    except ValueError:
        return ""


def extract_image_urls(
    content: Optional[str],
    extensions_json: Optional[str | Dict[str, Any]] = None,
    source_url: Optional[str] = None,
) -> List[str]:
    """从正文及扩展字段提取全部 http(s) 图链，保序去重。

    社交帖的正文必须保持纯文本，图片位于 ``media_urls`` 以及
    ``quoted/reposted.media_urls``；这里统一纳入媒体预取，但不把图链反写进正文。
    """
    seen: Dict[str, None] = {}
    if content:
        for match in _MD_IMAGE_RE.finditer(content):
            seen.setdefault(match.group(1).strip(), None)
        for match in _HTML_IMAGE_RE.finditer(content):
            # HTML 属性里的 &amp; 等实体还原成真实 URL
            seen.setdefault(html_lib.unescape(match.group(1)).strip(), None)

    extensions: Dict[str, Any] = {}
    if isinstance(extensions_json, dict):
        extensions = extensions_json
    elif extensions_json:
        try:
            parsed = json.loads(extensions_json)
            if isinstance(parsed, dict):
                extensions = parsed
        except (TypeError, ValueError, json.JSONDecodeError):
            pass
    # 正文/社交图外，Podcast 单集封面通常位于 image_url；
    # cover_url 兼容微信等已存量扩展字段。音频 URL 故意不在此名单。
    for image_key in ("image_url", "cover_url"):
        image_url = extensions.get(image_key)
        if isinstance(image_url, str):
            seen.setdefault(image_url.strip(), None)
    media_groups = [extensions.get("media_urls")]
    for reference_key in ("quoted", "reposted"):
        reference = extensions.get(reference_key)
        if isinstance(reference, dict):
            media_groups.append(reference.get("media_urls"))
    for media_urls in media_groups:
        if isinstance(media_urls, list):
            for url in media_urls:
                if isinstance(url, str):
                    seen.setdefault(url.strip(), None)
    return list(dict.fromkeys(resolved for u in seen if (resolved := resolve_image_url(u, source_url))))


# 缓存与同步共用的嗅探窗口：本地入缓存与接收端校验必须看同样多的字节，判定才一致。
SNIFF_HEAD_BYTES = 512


def _sniff_image_mime(head: bytes) -> Optional[str]:
    """只凭文件内容判定图片 MIME；认不出即 None。

    不信任响应头（issue #264）：网易订阅 CDN 曾以 ``Content-Type: image/png`` 返回
    194 字节的 ``data:image/png;base64,…`` 文本，旧逻辑据头入缓存，读者看到裂图，
    同步接收端（只认内容）拒收，整条媒体流卡死。入缓存口径 = 同步接收口径。
    本函数同时是同步接收端的判定，**只能收紧不能放宽**：导出端按它自检，
    一旦比旧版接收端宽松，混版本窗口里旧接收端又会被卡住。
    """
    for magic, mime in _MAGIC_SNIFF:
        if head.startswith(magic):
            return mime
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[4:8] == b"ftyp":  # avif/heic 家族
        return "image/avif"
    stripped = head.lstrip()[:64].lower()
    if stripped.startswith((b"<?xml", b"<svg")):
        return "image/svg+xml"
    return None


def validate_synced_image(
    body: bytes,
    *,
    declared_mime: str,
    declared_ext: str,
    max_bytes: int,
) -> tuple[str, str]:
    """Strictly validate bytes received from another Dorami deployment."""

    if not body or len(body) > max(1, int(max_bytes)):
        raise ValueError("同步媒体为空或超过大小上限")
    sniffed = _sniff_image_mime(body[:SNIFF_HEAD_BYTES])
    if sniffed is None:
        raise ValueError("同步媒体不是可识别的图片")
    normalized_mime = (declared_mime or "").split(";", 1)[0].strip().lower()
    expected_ext = _MIME_EXT.get(sniffed, "")
    if normalized_mime != sniffed:
        raise ValueError("同步媒体 MIME 与文件内容不一致")
    if not expected_ext or (declared_ext or "").lower() != expected_ext:
        raise ValueError("同步媒体扩展名与文件内容不一致")
    return sniffed, expected_ext


def mark_cached_failed(engine, records: Iterable[MediaAssetRecord], reason: str) -> int:
    """把内容已不可用的本地缓存行改成失败负缓存(Archive Sync 导出自检用,issue #264)。

    条件更新:只动仍是同一份 cached 字节、且不归同步权威的行,并发重下或同步交接不被覆盖。
    时间戳用本模块的 ``_now()``,冷却计算与其它写入同一格式。返回实际改动的行数。
    """
    now = _now()
    changed = 0
    with Session(engine) as session:
        for record in records:
            result = session.exec(
                update(MediaAssetRecord)
                .where(
                    MediaAssetRecord.url_hash == record.url_hash,
                    MediaAssetRecord.status == "cached",
                    MediaAssetRecord.content_hash == record.content_hash,
                    MediaAssetRecord.sync_authority_id == "",
                )
                .values(
                    status="failed",
                    fail_count=func.coalesce(MediaAssetRecord.fail_count, 0) + 1,
                    last_error=reason[:500],
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            changed += max(int(getattr(result, "rowcount", 0) or 0), 0)
        session.commit()
    return changed


# Clash/Surge 等本机代理的 fake-ip DNS 段：开代理时**所有**域名都解析到这里，
# 实际连接经代理隧道出站，并非内网访问——按域名解析时豁免，否则图床整体误杀。
_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")


def _addr_blocked(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_unspecified
    )


async def _resolve_is_public(host: str) -> bool:
    """SSRF 防护：拦截指向本机/内网的目标。

    字面 IP 严格拦截（环回/私网/链路本地等一律拒绝）；域名先解析再查，
    但豁免 fake-ip 段（见 _FAKE_IP_NET）——该段出现即说明本机代理接管了 DNS，
    解析结果不反映真实目标，且危险目标（127.0.0.1/10.x）无法藉此触达。
    """
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        return not _addr_blocked(literal)
    try:
        resolved = await _resolve_host_ips(host)
    except OSError:
        return False
    if not resolved:
        return False
    for raw in resolved:
        try:
            addr = ipaddress.ip_address(raw)
        except ValueError:
            return False
        if addr in _FAKE_IP_NET:
            continue
        if _addr_blocked(addr):
            return False
    return True


async def _resolve_host_ips(host: str) -> List[str]:
    """DNS 解析（独立函数便于测试注入）。"""
    infos = await asyncio.get_running_loop().getaddrinfo(host, None)
    return [info[4][0] for info in infos]


class SSRFError(ValueError):
    """目标主机指向本机/内网，已按 SSRF 防护拒绝。"""


async def ensure_public_host(host: str) -> None:
    """SSRF 守卫：主机为空或解析后指向本机/内网则抛 SSRFError（中文信息）。

    复用图床下载同款判定（``_resolve_is_public``：字面 IP 严拦、域名解析后查、豁免
    fake-ip 段），供 source_builder 等外部调用方以「拒绝即抛异常」形式复用；图床自身
    下载仍走 ``_resolve_is_public`` 返回布尔的既有分支，行为完全不变。
    """
    if not host or not await _resolve_is_public(host):
        raise SSRFError("目标地址指向本机或内网，已按安全策略拒绝")


class MediaStore:
    """URL → 本地缓存文件 的单一实现（懒代理 / 预取 / 回填三径共用）。"""

    def __init__(
        self,
        engine,
        root: Path,
        *,
        max_bytes: int = 20 * 1024 * 1024,
        timeout_seconds: int = 20,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        object_storage: ObjectStorage | None = None,
        derivatives_enabled: bool = True,
        derived_quota_bytes: int = 512 * 1024 * 1024,
        derived_min_free_bytes: int = 512 * 1024 * 1024,
    ) -> None:
        self.engine = engine
        self.root = Path(root)
        self.max_bytes = max_bytes
        self.timeout_seconds = timeout_seconds
        self._transport = transport
        self.object_storage = object_storage
        self.derivatives_enabled = derivatives_enabled
        self.derived_quota_bytes = derived_quota_bytes
        self.derived_min_free_bytes = derived_min_free_bytes
        self._client: Optional[httpx.AsyncClient] = None
        # 同一 URL 的并发请求串行化（首个下载，其余命中缓存）
        self._locks: Dict[str, asyncio.Lock] = {}
        self._browser_download_lock = asyncio.Lock()

    # ── 基础设施 ──────────────────────────────────────────────

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                follow_redirects=True,
                timeout=self.timeout_seconds,
                headers=_DOWNLOAD_HEADERS,
                transport=self._transport,
                verify=settings.network.tls_verify,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()

    def file_path_for(self, record: MediaAssetRecord) -> Path:
        return self.root / record.content_hash[:2] / f"{record.content_hash}{record.ext}"

    def readable_path(self, record: MediaAssetRecord) -> Path:
        path = self.file_path_for(record)
        if self.object_storage:
            return self.object_storage.materialize(path, record.content_hash, record.ext, record.size_bytes)
        return path

    def open_readable(self, record):
        if self.object_storage:
            with self.object_storage.pin(record.content_hash):
                return self.readable_path(record).open("rb")
        return self.file_path_for(record).open("rb")

    def read_bytes(self, record, limit):
        with self.open_readable(record) as handle:
            return handle.read(limit)

    async def _restore_cached(self, record: MediaAssetRecord) -> bool:
        def readable() -> bool:
            path = self.readable_path(record)
            # 大小也要对上:截断 / 损坏的本地副本当作缺失,走重下而不是当命中回给读者
            # (issue #264 检视 R1;OSS 启用时 materialize 已按大小判,这里兜无 OSS 的路径)。
            try:
                return path.is_file() and path.stat().st_size == int(record.size_bytes or 0)
            except OSError:
                return False

        try:
            return await asyncio.to_thread(readable)
        except ObjectStorageError as exc:
            logger.warning("媒体对象读取失败: %s", exc)
            return False

    def _lock_for(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        return lock

    def _is_article_image(self, url: str) -> bool:
        """Expensive browser fetches require an exact, persisted article reference."""
        filename = urlparse(url).path.rsplit("/", 1)[-1]
        if not filename:
            return False
        cursor = ""
        with Session(self.engine) as session:
            while True:
                rows = session.exec(select(ArticleRecord).where(
                    ArticleRecord.id > cursor,
                    or_(ArticleRecord.content.contains(filename, autoescape=True),
                        ArticleRecord.extensions_json.contains(filename, autoescape=True)),
                ).order_by(ArticleRecord.id).limit(200)).all()
                if any(url in extract_image_urls(row.content, row.extensions_json, row.source_url) for row in rows):
                    return True
                if len(rows) < 200:
                    return False
                cursor = rows[-1].id

    def _get_record(self, url_hash: str) -> Optional[MediaAssetRecord]:
        with Session(self.engine) as session:
            row = session.get(MediaAssetRecord, url_hash)
            # A detached value snapshot, never a Session-owned row crossing threads.
            return MediaAssetRecord.model_validate(row.model_dump()) if row is not None else None

    @staticmethod
    def _retry_window(fail_count: int) -> int:
        return min(_RETRY_BASE_SECONDS * max(fail_count, 1), _RETRY_MAX_SECONDS)

    def _failed_still_cooling(self, record: MediaAssetRecord) -> bool:
        try:
            updated = datetime.datetime.fromisoformat(record.updated_at)
        except (ValueError, TypeError):
            return False
        # 兼容带时区的历史写入(同步接收行的 updated_at 可能来自 _now_iso),与 _upload_still_cooling 同口径
        elapsed = (datetime.datetime.now(updated.tzinfo) - updated).total_seconds()
        return elapsed < self._retry_window(record.fail_count)

    @staticmethod
    def _upload_still_cooling(record: MediaAssetRecord) -> bool:
        try:
            updated = datetime.datetime.fromisoformat(record.updated_at)
        except (ValueError, TypeError):
            return False
        return (datetime.datetime.now(updated.tzinfo) - updated).total_seconds() < _UPLOAD_RETRY_SECONDS

    def _replace_record(self, previous, url, key, **values):
        """Publish a local transition only if the URL's owner and identity still match.

        The conditional write also claims upload attempts across worker processes;
        no database transaction is held while contacting the origin or OSS.
        """
        with Session(self.engine) as session:
            if previous is None:
                record = MediaAssetRecord(url_hash=key, url=url, created_at=_now(), **values)
                session.add(record)
                published = record.model_dump()
            else:
                expected = previous.model_dump()
                result = session.exec(update(MediaAssetRecord).where(
                    *(getattr(MediaAssetRecord, field) == value for field, value in expected.items())
                ).values(**values).execution_options(synchronize_session=False))
                if result.rowcount != 1:
                    session.rollback()
                    return None
                published = {**expected, **values}
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                return None
            # Return precisely our transition, never a reloaded row another worker
            # may already have handed to a sync authority after this commit.
            return MediaAssetRecord.model_validate(published)

    async def _persist_pending_upload(self, record: MediaAssetRecord):
        def persist():
            path = self.file_path_for(record)
            lease = self.object_storage.pin(record.content_hash) if self.object_storage else nullcontext()
            with lease:
                if hash_file(path) != (record.content_hash, record.size_bytes):
                    raise ObjectStorageError("object_storage_local_checksum_mismatch")
                if self.object_storage:
                    self.object_storage.persist(path, record.content_hash, record.ext, record.size_bytes, record.mime)

        try:
            await asyncio.to_thread(persist)
        except OSError as exc:
            error = str(exc) if isinstance(exc, ObjectStorageError) else "object_storage_local_file_unavailable"
            await asyncio.to_thread(
                self._replace_record, record, record.url, record.url_hash,
                last_error=error, updated_at=_now(),
            )
            return None
        now = _now()
        return await asyncio.to_thread(
            self._replace_record, record, record.url, record.url_hash,
            status="cached", last_error=None, fetched_at=now, updated_at=now,
        )

    async def _retry_pending_upload(self, record: MediaAssetRecord):
        # Even explicit source retries respect the separate cloud cooldown.
        if record.sync_authority_id or self._upload_still_cooling(record):
            return None
        claimed = await asyncio.to_thread(
            self._replace_record, record, record.url, record.url_hash, updated_at=_now(),
        )
        return await self._persist_pending_upload(claimed) if claimed is not None else None

    # ── 供给主径 ──────────────────────────────────────────────

    async def get_cached_record(self, url: str) -> Optional[MediaAssetRecord]:
        """仅读取已缓存的元数据行（不触发 OSS 原图拉取或源站下载），供本地衍生图短路命中。"""
        url = (url or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            return None
        record = await asyncio.to_thread(self._get_record, url_hash_of(url))
        if record is None or record.status != "cached":
            return None
        return record

    async def get_cached(self, url: str) -> Optional[MediaAssetRecord]:
        """只读取法:已缓存且字节可读才返回,**绝不去源站下载**(游客取图用,issue #213)。"""
        url = (url or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            return None
        record = await asyncio.to_thread(self._get_record, url_hash_of(url))
        if record is None or record.status != "cached":
            return None
        return record if await self._restore_cached(record) else None

    async def get_or_fetch(self, url: str, *, force: bool = False) -> Optional[MediaAssetRecord]:
        """命中缓存或即时下载；成功返回 cached 记录（文件已在盘上），失败 None。

        源站失败进入负缓存，``force=True`` 可绕过源站冷却。云上传失败保留
        pending_upload 元数据和本地字节，以独立 30 秒冷却重试，不计源站失败。
        """
        url = (url or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            return None
        key = url_hash_of(url)

        record = await asyncio.to_thread(self._get_record, key)
        if record is not None and record.status == "pending_upload" and (
            record.sync_authority_id or self._upload_still_cooling(record)
        ):
            return None
        if record is not None and record.status == "cached":
            if await self._restore_cached(record):
                return record
            if self.object_storage and await asyncio.to_thread(
                self.object_storage.location, record.content_hash, record.ext,
            ):
                # The archived bytes are authoritative; a cloud outage must not
                # replace them with whatever a mutable origin serves today.
                return None
            # 库有行但盘上文件丢失（手工清理/迁移）→ 当未缓存重下
        if (
            not force
            and record is not None
            and record.status == "failed"
            and self._failed_still_cooling(record)
        ):
            return None

        async with self._lock_for(key):
            # 等锁期间可能已被并发请求补全
            record = await asyncio.to_thread(self._get_record, key)
            if record is not None and (record.sync_authority_id or "").strip():
                # A v2 manifest owns this row. Never race its staged binary by
                # downloading the mutable origin URL on the receiving node.
                return record if record.status == "cached" and await self._restore_cached(record) else None
            if record is not None and record.status == "pending_upload":
                return await self._retry_pending_upload(record)
            if record is not None and record.status == "cached" and await self._restore_cached(record):
                return record
            if (record is not None and record.status == "cached" and self.object_storage
                    and await asyncio.to_thread(self.object_storage.location, record.content_hash, record.ext)):
                return None
            return await self._download(url, key)

    async def _download(self, url: str, key: str) -> Optional[MediaAssetRecord]:
        previous = await asyncio.to_thread(self._get_record, key)
        if previous is not None and (previous.sync_authority_id or previous.status == "pending_upload"):
            return None
        host = urlparse(url).hostname or ""
        if not host or not await _resolve_is_public(host):
            return await asyncio.to_thread(self._mark_failed, url, key, "非公网主机（SSRF 防护拒绝）")
        try:
            # 带 Referer 请求：防盗链 CDN 无 Referer 会 403（见 _referer_for）；
            # 对不校验的站点无副作用，故统一带上而非失败后重试，省一轮往返。
            headers = {"Referer": _referer_for(url)}
            gate = arxiv_request() if host == "arxiv.org" else nullcontext()
            browser_fallback = False
            async with gate, self._get_client().stream("GET", url, headers=headers) as response:
                browser_fallback = (response.status_code == 403
                                    and response.headers.get("cf-mitigated") == "challenge"
                                    and is_openai_image(url))
                if response.status_code != 200 and not browser_fallback:
                    return await asyncio.to_thread(self._mark_failed, url, key, f"HTTP {response.status_code}")
                if not browser_fallback:
                    declared = int(response.headers.get("content-length") or 0)
                    if declared > self.max_bytes:
                        return await asyncio.to_thread(self._mark_failed, url, key, f"超出大小上限（声明 {declared} 字节）")
                    chunks: List[bytes] = []
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > self.max_bytes:
                            return await asyncio.to_thread(self._mark_failed, url, key, "超出大小上限")
                        chunks.append(chunk)
                    body = b"".join(chunks)
                    mime = _sniff_image_mime(body[:SNIFF_HEAD_BYTES])
            if browser_fallback:
                if not await asyncio.to_thread(self._is_article_image, url):
                    return await asyncio.to_thread(self._mark_failed, url, key, "HTTP 403；图片未被文章引用")
                try:
                    await asyncio.wait_for(self._browser_download_lock.acquire(), timeout=self.timeout_seconds)
                except TimeoutError:
                    return await asyncio.to_thread(self._mark_failed, url, key, "浏览器取图排队超时")
                try:
                    body = await download_openai_image(url, max_bytes=self.max_bytes, timeout_seconds=self.timeout_seconds)
                finally:
                    self._browser_download_lock.release()
                if not body:
                    return await asyncio.to_thread(self._mark_failed, url, key, "HTTP 403；浏览器取图未成功")
                if len(body) > self.max_bytes:
                    return await asyncio.to_thread(self._mark_failed, url, key, "超出大小上限")
                mime = _sniff_image_mime(body[:SNIFF_HEAD_BYTES])
            if not body or mime is None:
                return await asyncio.to_thread(self._mark_failed, url, key, "响应不是图片")
        except httpx.HTTPError as exc:
            return await asyncio.to_thread(self._mark_failed, url, key, f"{type(exc).__name__}: {exc}")

        content_hash = hashlib.sha256(body).hexdigest()
        ext = _MIME_EXT.get(mime, ".bin")
        target = self.root / content_hash[:2] / f"{content_hash}{ext}"
        # 既有 CAS 文件大小不符(截断 / 损坏)时原子覆写,否则重下修不好它(issue #264 检视 R1)
        if not (target.is_file() and target.stat().st_size == len(body)):
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".part", delete=False) as stream:
                tmp = Path(stream.name)
                stream.write(body)
            try:
                tmp.replace(target)
            finally:
                tmp.unlink(missing_ok=True)

        now = _now()
        needs_upload = self.object_storage is not None and self.object_storage.enabled
        record = await asyncio.to_thread(self._replace_record, previous, url, key,
                                      status="pending_upload" if needs_upload else "cached",
                                      content_hash=content_hash, mime=mime, ext=ext, size_bytes=len(body),
                                      last_error=None, fetched_at=now, updated_at=now)
        if needs_upload and record is not None:
            return await self._persist_pending_upload(record)
        return record

    def _mark_failed(self, url: str, key: str, reason: str) -> None:
        logger.debug("媒体下载失败 %s: %s", url, reason)
        now = _now()
        with Session(self.engine) as session:
            record = session.get(MediaAssetRecord, key)
            if record is not None and (record.sync_authority_id or record.status == "pending_upload"):
                return None
            if record is None:
                record = MediaAssetRecord(url_hash=key, url=url, created_at=now)
            record.status = "failed"
            record.fail_count = (record.fail_count or 0) + 1
            record.last_error = reason[:500]
            record.updated_at = now
            session.add(record)
            session.commit()
        return None

    # ── 批量预取（抓取钩子 / 回填 job 共用）──────────────────────

    async def prefetch_urls(
        self, urls: Iterable[str], *, concurrency: int = 4, force: bool = False
    ) -> Dict[str, int]:
        """并发预取一批图链；返回 {cached, failed} 计数（命中既有缓存也算 cached）。"""
        unique = list(dict.fromkeys(u for u in urls if u))
        if not unique:
            return {"cached": 0, "failed": 0}
        semaphore = asyncio.Semaphore(max(concurrency, 1))

        async def _one(target: str) -> bool:
            async with semaphore:
                try:
                    return await self.get_or_fetch(target, force=force) is not None
                except Exception:  # noqa: BLE001 预取绝不让异常外溢到抓取主流程
                    logger.warning("媒体预取异常 %s", target, exc_info=True)
                    return False

        results = await asyncio.gather(*(_one(u) for u in unique))
        cached = sum(1 for ok in results if ok)
        return {"cached": cached, "failed": len(results) - cached}

    async def prefetch_articles(
        self,
        article_ids: Iterable[str],
        *,
        concurrency: int = 4,
        force: bool = False,
    ) -> Dict[str, int]:
        """按文章 ID 批量预取正文图链（抓取入库钩子 / 管理面定点重试共用）。"""
        ids = [i for i in article_ids if i]
        if not ids:
            return {"articles": 0, "cached": 0, "failed": 0}
        with Session(self.engine) as session:
            rows = session.exec(
                select(
                    ArticleRecord.id,
                    ArticleRecord.content,
                    ArticleRecord.extensions_json,
                    ArticleRecord.source_url,
                ).where(ArticleRecord.id.in_(ids))
            ).all()
        urls: List[str] = []
        for _, content, extensions_json, source_url in rows:
            urls.extend(extract_image_urls(content, extensions_json, source_url))
        counts = await self.prefetch_urls(urls, concurrency=concurrency, force=force)
        return {"articles": len(rows), **counts}

    # ── 状态盘点（管理面热点图用）──────────────────────────────

    def url_status_map(self, urls: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        """批量查询图链缓存状态：url → {status: cached/failed/pending, error}。

        无登记行即 pending（从未尝试）；分块 IN 查询避免超长参数列表。
        """
        unique = list(dict.fromkeys(u for u in urls if u))
        result: Dict[str, Dict[str, Any]] = {
            u: {"status": "pending", "error": None} for u in unique
        }
        hash_to_url = {url_hash_of(u): u for u in unique}
        hashes = list(hash_to_url)
        with Session(self.engine) as session:
            for i in range(0, len(hashes), 500):
                chunk = hashes[i:i + 500]
                for record in session.exec(
                    select(MediaAssetRecord).where(MediaAssetRecord.url_hash.in_(chunk))
                ).all():
                    result[hash_to_url[record.url_hash]] = {
                        "status": record.status if record.status in {"cached", "failed"} else "pending",
                        "error": record.last_error if record.status == "failed" else None,
                    }
        return result

    def gc_remote_unreferenced(
        self,
        *,
        grace_days: int = 7,
        now: Optional[datetime.datetime] = None,
    ) -> Dict[str, int]:
        """Remove old remote-owned assets no longer referenced by any article.

        The grace window prevents a just-arrived media row from being collected
        before its matching Article page commits. Local/negative-cache assets are
        outside this sync lifecycle. Content-addressed files are removed only after
        the final URL record pointing at the exact on-disk path is gone.
        """

        current = now or datetime.datetime.now(datetime.timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=datetime.timezone.utc)
        cutoff = current - datetime.timedelta(days=max(1, int(grace_days)))

        referenced_hashes: set[str] = set()
        cursor_id = ""
        with Session(self.engine) as session:
            while True:
                articles = session.exec(
                    select(ArticleRecord)
                    .where(ArticleRecord.id > cursor_id)
                    .order_by(ArticleRecord.id)
                    .limit(500)
                ).all()
                if not articles:
                    break
                for article in articles:
                    referenced_hashes.update(
                        url_hash_of(url)
                        for url in extract_image_urls(article.content, article.extensions_json, article.source_url)
                    )
                cursor_id = articles[-1].id

            candidates: list[MediaAssetRecord] = []
            for record in session.exec(select(MediaAssetRecord).where(
                MediaAssetRecord.sync_authority_id != ""
            )).all():
                if record.url_hash in referenced_hashes:
                    continue
                try:
                    updated = datetime.datetime.fromisoformat(
                        str(record.updated_at or "").replace("Z", "+00:00")
                    )
                except ValueError:
                    # Unknown age fails closed; a later repair may normalize it.
                    continue
                if updated.tzinfo is None:
                    updated = updated.replace(tzinfo=datetime.timezone.utc)
                if updated > cutoff:
                    continue
                candidates.append(record)

            file_candidates = {
                (str(record.content_hash), str(record.ext)): self.file_path_for(record)
                for record in candidates
                if record.status == "cached" and record.content_hash and record.ext
            }
            for record in candidates:
                session.delete(record)
            session.commit()

        files_deleted = 0
        bytes_reclaimed = 0
        with Session(self.engine) as session:
            from services.media_derivatives import cleanup_derived_for_hash

            for (content_hash, ext), path in file_candidates.items():
                remaining_any_ext = session.exec(select(MediaAssetRecord.url_hash).where(
                    MediaAssetRecord.content_hash == content_hash,
                ).limit(1)).first()
                if remaining_any_ext is None:
                    cleanup_derived_for_hash(self, content_hash)
                remaining = session.exec(select(MediaAssetRecord.url_hash).where(
                    MediaAssetRecord.content_hash == content_hash,
                    MediaAssetRecord.ext == ext,
                ).limit(1)).first()
                if remaining is not None or not path.is_file():
                    continue
                try:
                    size = path.stat().st_size
                    path.unlink()
                except OSError:
                    logger.warning("同步媒体 GC 删除文件失败: %s", path, exc_info=True)
                    continue
                files_deleted += 1
                bytes_reclaimed += size
        return {
            "records_deleted": len(candidates),
            "files_deleted": files_deleted,
            "bytes_reclaimed": bytes_reclaimed,
        }

    # ── 统计 ─────────────────────────────────────────────────

    def stats(self) -> Dict[str, Any]:
        with Session(self.engine) as session:
            cached_count, cached_bytes = session.exec(
                select(func.count(), func.coalesce(func.sum(MediaAssetRecord.size_bytes), 0)).where(
                    MediaAssetRecord.status == "cached"
                )
            ).one()
            failed_count = session.exec(
                select(func.count()).where(MediaAssetRecord.status == "failed")
            ).one()
            # 内容去重后的实际落盘量（不同 URL 同字节共用一份文件）
            per_file = (
                select(
                    MediaAssetRecord.content_hash,
                    func.max(MediaAssetRecord.size_bytes).label("size_bytes"),
                )
                .where(MediaAssetRecord.status == "cached")
                .group_by(MediaAssetRecord.content_hash)
                .subquery()
            )
            distinct_files, disk_bytes = session.exec(
                select(func.count(), func.coalesce(func.sum(per_file.c.size_bytes), 0)).select_from(per_file)
            ).one()
        result = {
            "cached_count": int(cached_count or 0),
            "failed_count": int(failed_count or 0),
            "cached_bytes": int(cached_bytes or 0),
            "distinct_files": int(distinct_files or 0),
            "disk_bytes": int(disk_bytes or 0),
        }
        if self.object_storage:
            result.update(self.object_storage.stats())
            result["disk_bytes"] = self.object_storage.local_bytes()
        return result
