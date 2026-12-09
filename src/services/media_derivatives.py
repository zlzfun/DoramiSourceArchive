"""阅读显示层有界媒体衍生图服务（issue #358 Wave P2：``variant=reader-v1``）。

设计不变量
----------
1. **原始归档字节与元数据零触碰**：
   - 原始图片目录 ``<media_dir>/<hash[:2]>/<hash>.<ext>``、``MediaAssetRecord``（``content_hash`` /
     ``size_bytes`` / ``mime`` / ``ext``）以及 ``/api/archive/v2/media/{url_hash}`` 同步流原样不动；
   - 衍生图仅落在独立的非十六进制子目录 ``<media_dir>/derived/reader-v1/<hash[:2]>/`` 下——
     ``ObjectStorage``（仅扫描 ``[0-9a-f][0-9a-f]/*``）、``BackupService``（仅打包 DB 登记的原始对象）
     与 ``ArchiveSyncV2`` 均天然忽略该目录，而 Docker ``./data:/app/data`` 与裸机 ``media_dir`` 持久化则自动覆盖。
2. **混版本、回滚与首访零缓存污染**：
   - 后端经 ``/api/runtime`` 的 ``media_variants`` 显式宣告支持的衍生规格；前端 ``readerMediaProxyUrl``
     仅在收到 ``"reader-v1"`` 能力位后才改走专用衍生路由 ``/api/media/derived/reader-v1?url=…``——即便
     已打开的标签页遭遇后端回滚到旧版本，旧后端对该新路径返回 404（绝不返回 200 immutable 原图），前端
     ``onError`` 即时回退 ``/api/media/proxy?url=…`` 原图代理；
   - 请求 ``reader-v1`` 时：
     - 本地 ``.webp`` 已就绪 → 直接从本地衍生盘响应 ``image/webp`` + ``public, max-age=31536000, immutable``
       （无需先从 OSS 拉回已被回收的原图）；
     - 已判定永久直通（``< 120 KiB``、``image/svg+xml``、多帧动图、不支持安全头预检的格式、超像素上限
       或转码后体积未减小，落 ``.passthrough``）→ 返回原图 + ``public, max-age=31536000, immutable``；
     - 衍生图尚未生成或遇临时 I/O 异常 → 立即回退原图并标 ``private, no-store``（首访零转码阻塞、且绝不把
       原图按 1 年 ``immutable`` 钉死在衍生 URL 下），响应发送完毕后仅对已认证会话投入有界单线程后台队列。
3. **1.6 GB 小内存宿主机护栏**：
   - **进入 Pillow / libwebp 解码器之前**先用纯 Python 解析二进制文件头（仅放行 ≤8-bit PNG / WebP / JPEG 三类
     可安全预检宽高的静态光栅格式，GIF 与其他格式一律解码前直通，提前拦截 ``width * height > 25_000_000``、
     WebP VP8X 动画与 APNG，杜绝 ``libwebp`` ``WebPAnimDecoderNew``、``GifImagePlugin`` 首帧扩展画布或
     ``ICO`` 在 ``Image.open()`` 阶段提前按巨幅画布分配内存）；
   - 区分临时磁盘读/写 ``OSError``（返回 ``skipped_io_error``，不写 ``.passthrough``，保留后续重试机会）与
     确定性不可转码内容（写 ``.passthrough``）；
   - 缩放前先将含 ``tRNS`` / ``transparency`` 的 RGB、灰度与调色板 PNG 转为 ``RGBA``，保住透明像素；
   - 发布前按 ``len(encoded)`` 同步校验单文件不超过总配额且写后余盘不跌破底线；
   - 在途读取租约（``acquire_if_exists``）与配额淘汰/GC 删除（``unlink_if_idle`` + 释放时延迟补删）在同一把互斥锁内
     闭合，彻底消除 ``is_file()`` 与 ``FileResponse`` 打开文件之间的删除竞争。
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import nullcontext
from dataclasses import dataclass
import io
import logging
import os
from pathlib import Path
import re
import shutil
import struct
import tempfile
import threading
import time
from typing import Any, Callable, Iterable, Optional
import warnings

from fastapi.responses import FileResponse
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlmodel import Session, select
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from api.storage_response import StorageFileResponse
from models.db import ArticleRecord, MediaAssetRecord
from services.media_store import extract_image_urls, url_hash_of
from services.object_storage import ObjectStorageError

logger = logging.getLogger("dorami.media.derivatives")

READER_V1_VARIANT = "reader-v1"
SUPPORTED_MEDIA_VARIANTS = (READER_V1_VARIANT,)

MIN_DERIVATIVE_SOURCE_BYTES = 120 * 1024
MAX_SOURCE_PIXELS = 25_000_000
READER_V1_MAX_WIDTH = 1280
READER_V1_WEBP_QUALITY = 80
READER_V1_WEBP_METHOD = 4
DEFAULT_DERIVED_QUOTA_BYTES = 512 * 1024 * 1024
DEFAULT_MIN_FREE_BYTES = 512 * 1024 * 1024
MAX_PENDING_QUEUE = 256
_STALE_TEMP_SECONDS = 3600

PASSTHROUGH_MIMES = frozenset({"image/svg+xml", "image/gif"})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

IMMUTABLE_HEADERS = {
    "Cache-Control": "public, max-age=31536000, immutable",
    "X-Content-Type-Options": "nosniff",
}
NO_STORE_HEADERS = {
    "Cache-Control": "private, no-store",
    "X-Content-Type-Options": "nosniff",
}


@dataclass(frozen=True)
class _AssetSnapshot:
    """脱离 SQLAlchemy Session 的轻量只读快照，供后台转码线程安全消费。"""

    url_hash: str
    url: str
    content_hash: str
    ext: str
    mime: str
    size_bytes: int


def _snapshot_record(record: Any) -> _AssetSnapshot:
    return _AssetSnapshot(
        url_hash=str(getattr(record, "url_hash", "") or ""),
        url=str(getattr(record, "url", "") or ""),
        content_hash=str(getattr(record, "content_hash", "") or "").strip().lower(),
        ext=str(getattr(record, "ext", "") or ""),
        mime=str(getattr(record, "mime", "") or "").strip().lower(),
        size_bytes=int(getattr(record, "size_bytes", 0) or 0),
    )


def _valid_hash(content_hash: str) -> bool:
    return bool(_SHA256_RE.fullmatch(content_hash))


def derivatives_enabled_for(store: Any) -> bool:
    if store is None:
        return False
    if not bool(getattr(store, "derivatives_enabled", True)):
        return False
    quota = int(getattr(store, "derived_quota_bytes", DEFAULT_DERIVED_QUOTA_BYTES))
    return quota > 0


def supported_variants_for(store: Any) -> list[str]:
    return list(SUPPORTED_MEDIA_VARIANTS) if derivatives_enabled_for(store) else []


def derived_variant_root(store: Any, variant: str = READER_V1_VARIANT) -> Path:
    return Path(store.root) / "derived" / variant


def webp_path_for(store: Any, content_hash: str) -> Path:
    digest = content_hash.strip().lower()
    return derived_variant_root(store) / digest[:2] / f"{digest}.webp"


def passthrough_path_for(store: Any, content_hash: str) -> Path:
    digest = content_hash.strip().lower()
    return derived_variant_root(store) / digest[:2] / f"{digest}.passthrough"


class _ActiveReadRegistry:
    """在同一把锁内协调流式读取租约、存在性校验与淘汰/GC 删除，杜绝 TOCTOU 删除竞争。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[tuple[str, str], int] = {}
        self._pending_unlink: dict[tuple[str, str], set[Path]] = {}

    @staticmethod
    def _key(store_root: Path, content_hash: str) -> tuple[str, str]:
        return (os.path.abspath(os.fspath(store_root)), content_hash)

    def acquire_if_exists(self, store_root: Path, content_hash: str, path: Path) -> bool:
        key = self._key(store_root, content_hash)
        with self._lock:
            if key in self._pending_unlink or not path.is_file():
                return False
            self._counts[key] = self._counts.get(key, 0) + 1
            return True

    def acquire(self, store_root: Path, content_hash: str) -> None:
        key = self._key(store_root, content_hash)
        with self._lock:
            self._counts[key] = self._counts.get(key, 0) + 1

    def release(self, store_root: Path, content_hash: str) -> None:
        key = self._key(store_root, content_hash)
        with self._lock:
            remaining = self._counts.get(key, 0) - 1
            if remaining > 0:
                self._counts[key] = remaining
                return
            self._counts.pop(key, None)
            deferred = self._pending_unlink.pop(key, None)
            if deferred:
                for target in deferred:
                    try:
                        target.unlink(missing_ok=True)
                    except OSError:
                        logger.warning("延迟清理衍生文件失败: %s", target, exc_info=True)

    def is_reading(self, store_root: Path, content_hash: str) -> bool:
        key = self._key(store_root, content_hash)
        with self._lock:
            return self._counts.get(key, 0) > 0

    def unlink_if_idle(
        self,
        store_root: Path,
        content_hash: str,
        path: Path,
        *,
        defer_if_busy: bool = False,
    ) -> tuple[bool, bool]:
        """无人读取时在锁内原子 unlink；返回 ``(deleted_now, missing_already)``。"""
        key = self._key(store_root, content_hash)
        with self._lock:
            if self._counts.get(key, 0) > 0:
                if defer_if_busy:
                    self._pending_unlink.setdefault(key, set()).add(Path(path))
                return (False, False)
            try:
                path.unlink()
                return (True, False)
            except FileNotFoundError:
                return (False, True)
            except OSError:
                logger.warning("删除衍生文件失败: %s", path, exc_info=True)
                return (False, False)


_read_registry = _ActiveReadRegistry()


def cleanup_derived_for_hash(store: Any, content_hash: str) -> None:
    """原图在媒体库被彻底回收时同步清理衍生文件与直通标记（异常隔离、在途延迟补删）。"""
    digest = (content_hash or "").strip().lower()
    if store is None or not _valid_hash(digest):
        return
    store_root = Path(store.root)
    for candidate in (webp_path_for(store, digest), passthrough_path_for(store, digest)):
        _read_registry.unlink_if_idle(store_root, digest, candidate, defer_if_busy=True)


class DerivedFileResponse(FileResponse):
    """带原子在途读取租约与缺失降级兜底的衍生图响应。"""

    def __init__(
        self,
        path: Path,
        *,
        store_root: Path,
        content_hash: str,
        missing_response: Callable[[], Any],
        **kwargs: Any,
    ) -> None:
        self._derived_path = Path(path)
        self._store_root = Path(store_root)
        self._content_hash = content_hash
        self._missing_response = missing_response
        super().__init__(self._derived_path, **kwargs)

    async def __call__(self, scope, receive, send):
        # 同步获取租约并紧接进入 try/finally：获取成功与注册释放之间零 await 挂起点，杜绝取消协程泄漏计数（Codex 二次复检 P2-1）。
        acquired = _read_registry.acquire_if_exists(
            self._store_root,
            self._content_hash,
            self._derived_path,
        )
        if not acquired:
            fallback = self._missing_response()
            return await fallback(scope, receive, send)
        try:
            # 禁用 pathsend：确保文件在 finally 释放读取计数前已在当前协程内发送完毕（与 StorageFileResponse 同口径）。
            scope = {
                **scope,
                "extensions": {
                    key: value
                    for key, value in scope.get("extensions", {}).items()
                    if key != "http.response.pathsend"
                },
            }
            return await super().__call__(scope, receive, send)
        finally:
            # 同步释放读取计数（禁止在此处 await run_in_threadpool，否则客户端断连取消协程时会跳过 release 泄漏计数，Codex 复检 P2-4/P2-9）。
            _read_registry.release(self._store_root, self._content_hash)


def _is_fast_passthrough(mime: str, size_bytes: int) -> bool:
    norm_mime = (mime or "").strip().lower()
    if norm_mime in PASSTHROUGH_MIMES:
        return True
    if norm_mime and not norm_mime.startswith("image/"):
        return True
    if 0 < size_bytes < MIN_DERIVATIVE_SOURCE_BYTES:
        return True
    return False


def probe_safe_raster_header(data: bytes) -> tuple[str, int, int]:
    """在调用任何 Pillow / C 解码器前，用纯 Python 解析光栅头部尺寸与特性（Codex P1-1 & 复检）。

    仅放行 PNG / WebP / JPEG 三种可安全预检完整画布尺寸的单帧光栅格式：
    - GIF 统一走原图直通（避免 Pillow GifImagePlugin._open 读取首帧范围时按帧偏移扩展画布并分配帧缓冲）；
    - 16 位 PNG 含 tRNS 透明色块时走直通（避免 8 位降采样丢失 16 位精确透明键，Codex 复检 P2-6）；
    - ICO / TIFF / BMP 或畸形头一律返回 ``("unsupported", 0, 0)``，WebP VP8X 动画或 APNG 返回 ``("animated", w, h)``。
    """
    if not data or len(data) < 10:
        return ("unsupported", 0, 0)

    # 1) PNG (含 APNG acTL 与 >8-bit tRNS 检测)
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        if len(data) < 26 or data[12:16] != b"IHDR":
            return ("unsupported", 0, 0)
        width, height = struct.unpack(">II", data[16:24])
        bit_depth = data[24]
        pos = 8
        limit = len(data)
        while pos + 8 <= limit:
            chunk_len = struct.unpack(">I", data[pos : pos + 4])[0]
            chunk_type = data[pos + 4 : pos + 8]
            if chunk_type == b"acTL":
                return ("animated", int(width), int(height))
            if chunk_type == b"tRNS" and bit_depth > 8:
                return ("passthrough_16bit_trns", int(width), int(height))
            if chunk_type in (b"IDAT", b"IEND"):
                break
            next_pos = pos + 12 + chunk_len
            if next_pos <= pos:
                break
            pos = next_pos
        return ("ok", int(width), int(height))

    # 2) GIF：不论 MIME 是否伪装，一律直通原图，绝不进入 GifImagePlugin._open()
    if data[:6] in (b"GIF87a", b"GIF89a"):
        width, height = struct.unpack("<HH", data[6:10])
        return ("passthrough_gif", int(width), int(height))

    # 3) WebP (VP8 / VP8L / VP8X——必须在进入 Pillow WebPImagePlugin / libwebp 之前拦住巨幅画布与动画)
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        chunk = data[12:16]
        if chunk == b"VP8 ":
            # RFC 6386 keyframe start code 0x9d 0x01 0x2a
            if data[23:26] != b"\x9d\x01\x2a":
                return ("unsupported", 0, 0)
            raw_w, raw_h = struct.unpack("<HH", data[26:30])
            return ("ok", int(raw_w & 0x3FFF), int(raw_h & 0x3FFF))
        if chunk == b"VP8L":
            if data[20] != 0x2F:
                return ("unsupported", 0, 0)
            b0, b1, b2, b3 = data[21], data[22], data[23], data[24]
            width = 1 + (((b1 & 0x3F) << 8) | b0)
            height = 1 + (((b3 & 0x0F) << 10) | (b2 << 2) | ((b1 & 0xC0) >> 6))
            return ("ok", int(width), int(height))
        if chunk == b"VP8X":
            flags = data[20]
            width = 1 + int.from_bytes(data[24:27], "little")
            height = 1 + int.from_bytes(data[27:30], "little")
            if flags & 0x02:  # Animation flag
                return ("animated", int(width), int(height))
            return ("ok", int(width), int(height))
        return ("unsupported", 0, 0)

    # 4) JPEG SOF 扫描
    if data[:2] == b"\xff\xd8":
        pos = 2
        length = len(data)
        while pos + 4 <= length:
            if data[pos] != 0xFF:
                pos += 1
                continue
            marker = data[pos + 1]
            if marker == 0xFF:
                pos += 1
                continue
            if marker == 0xD9 or marker == 0xDA:  # EOI / SOS 之前未见 SOF
                break
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                pos += 2
                continue
            segment_length = struct.unpack(">H", data[pos + 2 : pos + 4])[0]
            if segment_length < 2 or pos + 2 + segment_length > length:
                return ("unsupported", 0, 0)
            if marker in (
                0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
            ):
                if pos + 9 <= length:
                    height, width = struct.unpack(">HH", data[pos + 5 : pos + 9])
                    return ("ok", int(width), int(height))
                return ("unsupported", 0, 0)
            pos += 2 + segment_length
        return ("unsupported", 0, 0)

    return ("unsupported", 0, 0)


def resolve_reader_v1_state(store: Any, record: Any) -> tuple[str, Optional[Path]]:
    """只读探测 ``reader-v1`` 状态：``("ready", path)`` | ``("passthrough", None)`` | ``("pending", None)`` | ``("invalid", None)``。"""
    snap = _snapshot_record(record)
    if not _valid_hash(snap.content_hash):
        return ("invalid", None)
    if _is_fast_passthrough(snap.mime, snap.size_bytes):
        return ("passthrough", None)
    w_path = webp_path_for(store, snap.content_hash)
    if w_path.is_file():
        return ("ready", w_path)
    p_path = passthrough_path_for(store, snap.content_hash)
    if p_path.is_file():
        return ("passthrough", None)
    return ("pending", None)


def _write_atomic(target: Path, data: bytes) -> None:
    """Windows 兼容原子落盘：先关闭句柄，再执行 ``os.replace``（硬规则 7）。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".part",
        dir=target.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _transcode_bytes_to_reader_webp(raw_bytes: bytes) -> Optional[bytes]:
    """对内存中的完整单帧光栅字节转码为 ``<=1280px`` 宽 WebP Q80；确定性不适用或未省字节返回 ``None``。"""
    raw_size = len(raw_bytes)
    kind, header_w, header_h = probe_safe_raster_header(raw_bytes)
    if kind != "ok":
        return None
    if header_w <= 0 or header_h <= 0 or (header_w * header_h) > MAX_SOURCE_PIXELS:
        return None

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw_bytes)) as opened:
                width, height = opened.size
                if width <= 0 or height <= 0 or (width * height) > MAX_SOURCE_PIXELS:
                    return None
                if bool(getattr(opened, "is_animated", False)) or int(getattr(opened, "n_frames", 1) or 1) > 1:
                    return None
                transposed = ImageOps.exif_transpose(opened)
                work = transposed if transposed is not None else opened
                try:
                    cur_w, cur_h = work.size
                    if cur_w <= 0 or cur_h <= 0 or (cur_w * cur_h) > MAX_SOURCE_PIXELS:
                        return None
                    if work.mode.startswith("I") and "transparency" in work.info:
                        return None
                    # 必须在 LANCZOS 缩放前统一归一化颜色模式：覆盖 RGB/L/P 的 tRNS 透明色（Codex P2-6）
                    has_alpha = (
                        work.mode in ("RGBA", "LA", "PA")
                        or "transparency" in work.info
                    )
                    target_mode = "RGBA" if has_alpha else "RGB"
                    if work.mode != target_mode:
                        converted = work.convert(target_mode)
                        if work is not opened:
                            work.close()
                        work = converted
                    if cur_w > READER_V1_MAX_WIDTH:
                        target_h = max(1, round(cur_h * (READER_V1_MAX_WIDTH / cur_w)))
                        resized = work.resize((READER_V1_MAX_WIDTH, target_h), Image.Resampling.LANCZOS)
                        if work is not opened:
                            work.close()
                        work = resized
                    buf = io.BytesIO()
                    work.save(
                        buf,
                        format="WEBP",
                        quality=READER_V1_WEBP_QUALITY,
                        method=READER_V1_WEBP_METHOD,
                    )
                    encoded = buf.getvalue()
                finally:
                    if work is not opened:
                        work.close()
    except (Image.DecompressionBombError, UnidentifiedImageError, OSError, ValueError, SyntaxError):
        return None
    if not encoded or len(encoded) >= raw_size:
        return None
    return encoded


def enforce_derived_quota(store: Any, *, exclude_hash: str = "") -> dict[str, int]:
    """按 ``mtime`` 升序淘汰最旧的 ``.webp`` 直至总占用不超过配额（锁内原子校验在途读取）。"""
    root = derived_variant_root(store)
    if not root.is_dir():
        return {"evicted_files": 0, "evicted_bytes": 0}
    quota = int(getattr(store, "derived_quota_bytes", DEFAULT_DERIVED_QUOTA_BYTES))
    protected = (exclude_hash or "").strip().lower()
    now = time.time()
    entries: list[tuple[float, str, int, Path]] = []
    total_bytes = 0
    for path in root.glob("[0-9a-f][0-9a-f]/*"):
        name = path.name
        if name.endswith(".part"):
            try:
                if now - path.stat().st_mtime > _STALE_TEMP_SECONDS:
                    path.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        if not name.endswith(".webp"):
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        if not path.is_file():
            continue
        total_bytes += st.st_size
        entries.append((st.st_mtime, name, st.st_size, path))

    if quota > 0 and total_bytes <= quota:
        return {"evicted_files": 0, "evicted_bytes": 0}

    entries.sort(key=lambda item: (item[0], item[1]))
    evicted_files = 0
    evicted_bytes = 0
    store_root = Path(store.root)
    for _mtime, name, size, path in entries:
        if quota > 0 and total_bytes <= quota:
            break
        digest = name[:-5]
        if digest == protected and (quota <= 0 or size <= quota):
            continue
        deleted_now, missing_already = _read_registry.unlink_if_idle(
            store_root, digest, path, defer_if_busy=False
        )
        if deleted_now:
            total_bytes = max(0, total_bytes - size)
            evicted_files += 1
            evicted_bytes += size
        elif missing_already:
            total_bytes = max(0, total_bytes - size)
    return {"evicted_files": evicted_files, "evicted_bytes": evicted_bytes}


def build_reader_v1_sync(store: Any, record: Any) -> str:
    """同步构建单张 ``reader-v1`` 衍生图；返回结果状态码供测试与日志核验。"""
    if not derivatives_enabled_for(store):
        return "disabled"
    snap = _snapshot_record(record)
    if not _valid_hash(snap.content_hash):
        return "invalid"
    w_path = webp_path_for(store, snap.content_hash)
    p_path = passthrough_path_for(store, snap.content_hash)
    if w_path.is_file():
        return "exists"
    if p_path.is_file():
        return "passthrough"
    if _is_fast_passthrough(snap.mime, snap.size_bytes):
        try:
            _write_atomic(p_path, b"")
        except OSError:
            return "skipped_io_error"
        return "passthrough"

    store_root = Path(store.root)
    try:
        store_root.mkdir(parents=True, exist_ok=True)
    except OSError:
        return "skipped_io_error"

    min_free = int(getattr(store, "derived_min_free_bytes", DEFAULT_MIN_FREE_BYTES))
    if min_free > 0:
        try:
            if shutil.disk_usage(store_root).free < min_free:
                return "skipped_low_disk"
        except OSError:
            return "skipped_low_disk"

    storage = getattr(store, "object_storage", None)
    lease = (
        storage.pin(snap.content_hash)
        if (storage is not None and getattr(storage, "enabled", False))
        else nullcontext()
    )
    with lease:
        try:
            src_path = Path(store.readable_path(snap))
        except ObjectStorageError:
            return "skipped_storage_error"
        if not src_path.is_file():
            return "skipped_missing"
        # 先把完整原图字节读入内存：将临时读盘 OSError 与确定性图像格式不可转码彻底分离（Codex P2-8）
        try:
            raw_bytes = src_path.read_bytes()
        except OSError:
            return "skipped_io_error"

    raw_size = len(raw_bytes)
    if raw_size <= 0:
        return "skipped_missing"
    if snap.size_bytes > 0 and raw_size != snap.size_bytes:
        # 本地文件尚未完整写好或被截断时绝不固化为永久 .passthrough
        return "skipped_io_error"
    if raw_size < MIN_DERIVATIVE_SOURCE_BYTES:
        try:
            _write_atomic(p_path, b"")
        except OSError:
            return "skipped_io_error"
        return "passthrough"

    encoded = _transcode_bytes_to_reader_webp(raw_bytes)
    if encoded is None:
        try:
            _write_atomic(p_path, b"")
        except OSError:
            return "skipped_io_error"
        return "passthrough"

    # 发布前校验单文件配额与扣除本次写入后的余盘底线，避免超配额单文件清空已有缓存后自身也被删（Codex P2-5）
    quota = int(getattr(store, "derived_quota_bytes", DEFAULT_DERIVED_QUOTA_BYTES))
    if quota > 0 and len(encoded) > quota:
        return "skipped_over_quota"
    if min_free > 0:
        try:
            if shutil.disk_usage(store_root).free - len(encoded) < min_free:
                return "skipped_low_disk"
        except OSError:
            return "skipped_low_disk"

    try:
        _write_atomic(w_path, encoded)
    except OSError:
        return "skipped_io_error"
    try:
        p_path.unlink(missing_ok=True)
    except OSError:
        pass
    enforce_derived_quota(store, exclude_hash=snap.content_hash)
    return "created"


class _BoundedDerivativeWorker:
    """进程级单线程有界去重转码队列（零 event-loop 绑定，空闲自动退出线程）。"""

    def __init__(self, max_pending: int = MAX_PENDING_QUEUE) -> None:
        self.max_pending = max_pending
        self._cond = threading.Condition()
        self._pending: OrderedDict[tuple[str, str], tuple[Any, _AssetSnapshot]] = OrderedDict()
        self._in_flight: set[tuple[str, str]] = set()
        self._worker_alive = False

    @staticmethod
    def _key(store: Any, content_hash: str) -> tuple[str, str]:
        return (os.path.abspath(os.fspath(Path(store.root))), content_hash)

    def enqueue(self, store: Any, record: Any) -> bool:
        if not derivatives_enabled_for(store):
            return False
        snap = _snapshot_record(record)
        if not _valid_hash(snap.content_hash) or _is_fast_passthrough(snap.mime, snap.size_bytes):
            return False
        key = self._key(store, snap.content_hash)
        with self._cond:
            if key in self._pending or key in self._in_flight:
                return False
            if len(self._pending) >= self.max_pending:
                return False
            self._pending[key] = (store, snap)
            if not self._worker_alive:
                self._worker_alive = True
                thread = threading.Thread(
                    target=self._run,
                    name="dorami-media-derivative-worker",
                    daemon=True,
                )
                thread.start()
            self._cond.notify_all()
            return True

    def _run(self) -> None:
        while True:
            with self._cond:
                if not self._pending:
                    self._worker_alive = False
                    self._cond.notify_all()
                    return
                key, (store, snap) = self._pending.popitem(last=False)
                self._in_flight.add(key)
            try:
                build_reader_v1_sync(store, snap)
            except Exception:  # noqa: BLE001 — 后台衍生绝不影响主服务
                logger.warning("衍生阅读图生成异常 hash=%s", snap.content_hash[:12], exc_info=True)
            finally:
                with self._cond:
                    self._in_flight.discard(key)
                    self._cond.notify_all()

    def wait_for_idle(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while self._pending or self._in_flight or self._worker_alive:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
            return True


_worker = _BoundedDerivativeWorker()


def enqueue_reader_v1(store: Any, record: Any) -> bool:
    return _worker.enqueue(store, record)


def wait_for_derivative_worker(timeout: float = 5.0) -> bool:
    """等待后台衍生图队列排空（主要供确定性测试调用）。"""
    return _worker.wait_for_idle(timeout=timeout)


def enqueue_for_articles(store: Any, article_ids: Iterable[str]) -> int:
    """文章媒体预取落盘后，将其中满足阈值的已缓存大图顺带投入衍生队列。"""
    if not derivatives_enabled_for(store):
        return 0
    ids = [str(i) for i in article_ids if i]
    if not ids:
        return 0
    with Session(store.engine) as session:
        rows = session.exec(
            select(
                ArticleRecord.content,
                ArticleRecord.extensions_json,
                ArticleRecord.source_url,
            ).where(ArticleRecord.id.in_(ids))
        ).all()
        url_hashes = list(
            dict.fromkeys(
                url_hash_of(url)
                for content, extensions_json, source_url in rows
                for url in extract_image_urls(content, extensions_json, source_url)
            )
        )
        if not url_hashes:
            return 0
        assets: list[MediaAssetRecord] = []
        for idx in range(0, len(url_hashes), 500):
            batch = url_hashes[idx : idx + 500]
            assets.extend(
                session.exec(
                    select(MediaAssetRecord).where(
                        MediaAssetRecord.url_hash.in_(batch),
                        MediaAssetRecord.status == "cached",
                    )
                ).all()
            )
    queued = 0
    for asset in assets:
        state, _ = resolve_reader_v1_state(store, asset)
        if state == "pending" and enqueue_reader_v1(store, asset):
            queued += 1
    return queued


def _raw_storage_response(
    store: Any,
    record: MediaAssetRecord,
    *,
    missing_response: Callable[[], Any],
    immutable: bool,
    background: Optional[BackgroundTask] = None,
) -> StorageFileResponse:
    return StorageFileResponse(
        store,
        record,
        missing_response=missing_response,
        media_type=record.mime or "application/octet-stream",
        headers=dict(IMMUTABLE_HEADERS if immutable else NO_STORE_HEADERS),
        background=background,
    )


def _fallback_for_missing_derived(
    store: Any,
    record: MediaAssetRecord,
    *,
    missing_response: Callable[[], Any],
):
    """本地衍生文件在响应前刚好被删时的降级出口：原文件本地或 OSS 可读则回原图，否则走路由回源重定向。"""
    if getattr(getattr(store, "object_storage", None), "enabled", False) or store.file_path_for(record).is_file():
        return _raw_storage_response(
            store, record, missing_response=missing_response, immutable=False
        )
    return missing_response()


async def try_serve_ready_derived(
    store: Any,
    target_url: str,
    *,
    variant: Optional[str],
    missing_response: Callable[[], Any],
):
    """在触发 OSS 原图拉取或源站下载前，先用 DB 已缓存元数据检查本地 WebP 是否已就绪（Codex P2-3）。"""
    requested = (variant or "").strip()
    if requested != READER_V1_VARIANT or not derivatives_enabled_for(store):
        return None
    get_meta = getattr(store, "get_cached_record", None)
    if get_meta is None:
        return None
    record = await get_meta(target_url)
    if record is None:
        return None
    state, derived_path = await run_in_threadpool(resolve_reader_v1_state, store, record)
    if state == "ready" and derived_path is not None:
        return DerivedFileResponse(
            derived_path,
            store_root=Path(store.root),
            content_hash=str(record.content_hash or "").strip().lower(),
            missing_response=lambda: _fallback_for_missing_derived(
                store, record, missing_response=missing_response
            ),
            media_type="image/webp",
            headers=dict(IMMUTABLE_HEADERS),
        )
    return None


async def serve_media_asset(
    store: Any,
    record: MediaAssetRecord,
    *,
    missing_response: Callable[[], Any],
    variant: Optional[str] = None,
    allow_enqueue: bool = False,
):
    """统一供给原始归档图或 ``variant=reader-v1`` 阅读衍生图。"""
    requested = (variant or "").strip()
    if not requested:
        return _raw_storage_response(
            store, record, missing_response=missing_response, immutable=True
        )
    if requested != READER_V1_VARIANT or not derivatives_enabled_for(store):
        return _raw_storage_response(
            store, record, missing_response=missing_response, immutable=False
        )

    state, derived_path = await run_in_threadpool(resolve_reader_v1_state, store, record)
    if state == "ready" and derived_path is not None:
        return DerivedFileResponse(
            derived_path,
            store_root=Path(store.root),
            content_hash=str(record.content_hash or "").strip().lower(),
            missing_response=lambda: _fallback_for_missing_derived(
                store, record, missing_response=missing_response
            ),
            media_type="image/webp",
            headers=dict(IMMUTABLE_HEADERS),
        )
    if state == "passthrough":
        return _raw_storage_response(
            store, record, missing_response=missing_response, immutable=True
        )
    bg = (
        BackgroundTask(enqueue_reader_v1, store, record)
        if (state == "pending" and allow_enqueue)
        else None
    )
    return _raw_storage_response(
        store,
        record,
        missing_response=missing_response,
        immutable=False,
        background=bg,
    )
