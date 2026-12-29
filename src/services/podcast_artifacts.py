"""Crash-safe local content-addressed storage for Podcast audio artifacts."""

from __future__ import annotations

import datetime as dt
from services.file_lock import LOCK_EX, LOCK_NB, LOCK_UN, flock
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import uuid
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import BinaryIO, Callable, Iterable, Iterator, Optional

from sqlalchemy import func, or_, text, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select
from services.object_storage import ObjectStorage

from models.db import (
    ArticleRecord,
    AppSettingRecord,
    PodcastArtifactRecord,
    PodcastBudgetReservationRecord,
    PodcastProcessingRecord,
    PodcastStageAttemptRecord,
    PodcastTextArtifactRecord,
    PodcastTextPublicationRecord,
)


ARTIFACT_KINDS = frozenset({"digest_audio_zh"})
ARTIFACT_STATUSES = frozenset({"ready", "published", "withdrawn"})
ACTIVE_PROCESSING_STATUSES = frozenset(
    {
        "queued",
        "running",
        "retry_wait",
        "reconciliation_required",
        "awaiting_review",
    }
)
LAST_RECONCILED_SETTING = "podcast_artifacts:last_reconciled_at"
_MIME_ALIASES = {
    "audio/mpeg": "audio/mpeg", "audio/mp3": "audio/mpeg",
    "audio/wav": "audio/wav", "audio/wave": "audio/wav", "audio/x-wav": "audio/wav",
    "audio/mp4": "audio/mp4", "audio/m4a": "audio/mp4", "audio/x-m4a": "audio/mp4",
    "audio/ogg": "audio/ogg", "application/ogg": "audio/ogg",
    "audio/webm": "audio/webm", "video/webm": "audio/webm",
}
_EXTENSIONS = {
    "audio/mpeg": ".mp3", "audio/wav": ".wav", "audio/mp4": ".m4a",
    "audio/ogg": ".ogg", "audio/webm": ".webm",
}
_ROOT_LOCKS: dict[str, threading.RLock] = {}
_ROOT_LOCKS_GUARD = threading.Lock()


class PodcastArtifactError(ValueError):
    """Artifact input or lifecycle transition is invalid."""


class PodcastArtifactTooLarge(PodcastArtifactError):
    pass


class PodcastArtifactUnsupportedMedia(PodcastArtifactError):
    pass


class PodcastArtifactProbeUnavailable(PodcastArtifactError):
    pass


class PodcastArtifactNotFound(PodcastArtifactError):
    pass


class PodcastArtifactConflict(PodcastArtifactError):
    pass


class PodcastArtifactRecoveryConflict(PodcastArtifactConflict):
    """A processing-id recovery row exists but cannot be reused safely."""

    pass


class PodcastArtifactStorageFull(PodcastArtifactError):
    """A new unique blob would violate the configured storage guardrails."""

    code = "podcast_audio_quota_full"


class PodcastArtifactDiskFull(PodcastArtifactStorageFull):
    code = "podcast_audio_disk_full"


@dataclass(frozen=True)
class _CapacityReservation:
    """A locked staging marker. Consume only under the store's CAS lock."""

    path: Path
    consume: Callable[[], None]


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds")


def _canonical_mime(value: str) -> str:
    return _MIME_ALIASES.get((value or "").split(";", 1)[0].strip().lower(), "")


def sniff_audio_mime(data: bytes) -> str:
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if data.startswith(b"ID3") or (
        len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0
    ):
        return "audio/mpeg"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "audio/mp4"
    if data.startswith(b"OggS"):
        return "audio/ogg"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "audio/webm"
    return ""


def serialize_artifact(
    record: PodcastArtifactRecord, *, active_processing_refs: int = 0
) -> dict:
    return {
        "id": record.id, "episode_id": record.episode_id, "kind": record.kind,
        "content_hash": record.content_hash, "mime": record.mime,
        "size_bytes": record.size_bytes, "duration_seconds": record.duration_seconds,
        "status": record.status, "provenance": record.provenance,
        "authority_id": record.authority_id, "created_at": record.created_at,
        "narration_artifact_id": record.narration_artifact_id,
        "narration_content_hash": record.narration_content_hash,
        "processing_id": record.processing_id,
        "producing_attempt_id": record.producing_attempt_id,
        "updated_at": record.updated_at, "published_at": record.published_at,
        "withdrawn_at": record.withdrawn_at,
        "active_processing_refs": int(active_processing_refs),
    }


def require_current_narration_dependency(
    session: Session,
    *,
    episode_id: str,
    narration_artifact_id: str | None,
    narration_content_hash: str | None,
) -> PodcastTextArtifactRecord:
    """Resolve an exact, currently-published narration input or fail closed."""

    artifact_id = str(narration_artifact_id or "").strip()
    content_hash = str(narration_content_hash or "").strip().lower()
    if not artifact_id or len(content_hash) != 64 or any(
        char not in "0123456789abcdef" for char in content_hash
    ):
        raise PodcastArtifactConflict(
            "精简音频必须绑定当前已发布口播稿的 artifact id 与 SHA-256"
        )
    identity = f"{episode_id}:narration_script_zh"
    publication = session.get(PodcastTextPublicationRecord, identity)
    artifact = session.get(PodcastTextArtifactRecord, artifact_id)
    if (
        publication is None
        or publication.episode_id != episode_id
        or publication.kind != "narration_script_zh"
        or publication.status != "published"
        or publication.artifact_id != artifact_id
        or artifact is None
        or artifact.episode_id != episode_id
        or artifact.kind != "narration_script_zh"
        or artifact.content_hash != content_hash
    ):
        raise PodcastArtifactConflict("精简音频绑定的口播稿不是当前已发布版本")
    return artifact


def withdraw_digest_audio_for_script_change(
    session: Session,
    *,
    episode_id: str,
    current_artifact_id: str | None,
) -> int:
    """Withdraw local audio that no longer matches a narration publication.

    This mutates registry state only. CAS bytes remain referenced and are never
    synchronized; ordinary transcript/blog updates never call this boundary.
    """

    now = _now()
    mismatch = PodcastArtifactRecord.narration_artifact_id != current_artifact_id
    if current_artifact_id is None:
        mismatch = PodcastArtifactRecord.id.is_not(None)
    result = session.exec(
        update(PodcastArtifactRecord)
        .where(
            PodcastArtifactRecord.episode_id == episode_id,
            PodcastArtifactRecord.kind == "digest_audio_zh",
            PodcastArtifactRecord.status.in_(("ready", "published")),
            or_(
                PodcastArtifactRecord.narration_artifact_id.is_(None),
                mismatch,
            ),
        )
        .values(status="withdrawn", withdrawn_at=now, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    return max(int(getattr(result, "rowcount", 0) or 0), 0)


def _pin_storage(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        if not self.object_storage or not self.object_storage.enabled:
            return method(self, *args, **kwargs)
        hashes = []
        if method.__name__ == "import_file":
            hashes = [kwargs["content_hash"]]
        elif method.__name__ == "is_intact":
            hashes = [(args[0] if args else kwargs["record"]).content_hash]
        elif method.__name__ == "find_digest_audio_by_processing_id":
            with Session(self.engine) as session:
                rows = session.exec(select(PodcastArtifactRecord).where(
                    PodcastArtifactRecord.processing_id == str(kwargs.get("processing_id") or "").strip()
                )).all()
                hashes = [row.content_hash for row in rows]
        else:
            row = self.get(args[0] if args else kwargs["artifact_id"])
            if row is not None:
                hashes = [row.content_hash]
        with ExitStack() as leases:
            for content_hash in sorted(set(hashes)):
                leases.enter_context(self.object_storage.pin(content_hash))
            return method(self, *args, **kwargs)
    return wrapped


class PodcastArtifactStore:
    def __init__(
        self,
        engine: Engine,
        root: str | Path,
        *,
        max_bytes: int,
        total_quota_bytes: int,
        minimum_free_bytes: int,
        staging_ttl_seconds: int,
        allowed_mime_types: Iterable[str],
        ffprobe_binary: str = "ffprobe",
        probe_timeout_seconds: int = 15,
        orphan_grace_seconds: int = 3600,
        probe_runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
        disk_usage_provider: Optional[Callable[[Path], object]] = None,
        object_storage: ObjectStorage | None = None,
    ) -> None:
        self.engine = engine
        self.object_storage = object_storage
        self.root = Path(root).expanduser().resolve()
        self.max_bytes = int(max_bytes)
        self.total_quota_bytes = int(total_quota_bytes)
        self.minimum_free_bytes = int(minimum_free_bytes)
        self.staging_ttl_seconds = int(staging_ttl_seconds)
        self.ffprobe_binary = ffprobe_binary.strip()
        self.probe_timeout_seconds = int(probe_timeout_seconds)
        self.orphan_grace_seconds = int(orphan_grace_seconds)
        self._probe_runner = probe_runner or subprocess.run
        self._disk_usage_provider = disk_usage_provider or shutil.disk_usage
        allowed = {_canonical_mime(value) for value in allowed_mime_types}
        self.allowed_mime_types = tuple(sorted(value for value in allowed if value))
        if (
            self.max_bytes <= 0
            or self.total_quota_bytes < 0
            or self.probe_timeout_seconds <= 0
            or self.staging_ttl_seconds < 0
        ):
            raise ValueError("Podcast artifact limits are invalid")
        if (
            self.minimum_free_bytes < 0
            or self.orphan_grace_seconds < 0
            or not self.ffprobe_binary
        ):
            raise ValueError("Invalid Podcast artifact storage configuration")
        if not self.allowed_mime_types:
            raise ValueError("Podcast artifact allowed MIME list cannot be empty")
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / ".incoming").mkdir(exist_ok=True)
        key = str(self.root)
        with _ROOT_LOCKS_GUARD:
            self._lock = _ROOT_LOCKS.setdefault(key, threading.RLock())

    @contextmanager
    def _cas_lock(self) -> Iterator[None]:
        """Serialize CAS mutation across threads and worker processes."""
        with self._lock:
            lock_fd = os.open(self.root / ".cas.lock", os.O_CREAT | os.O_RDWR, 0o600)
            try:
                flock(lock_fd, LOCK_EX)
                yield
            finally:
                flock(lock_fd, LOCK_UN)
                os.close(lock_fd)

    def create_upload_temp(self) -> tuple[int, Path]:
        """暂存文件 + 持锁的 fd:锁让 reconcile 的暂存清理绕开正在写入的文件。

        调用方必须在 import_file(内部 os.replace)之前 os.close(fd):Windows 上任何打开的句柄都会挡住
        改名 / 删除,与锁无关;关闭到 rename 之间由 staging_ttl(mtime 刚更新)保护。"""
        fd, raw = tempfile.mkstemp(prefix="upload-", suffix=".part", dir=self.root / ".incoming")
        path = Path(raw)
        try:
            flock(fd, LOCK_EX | LOCK_NB)
        except BaseException:
            os.close(fd)
            path.unlink(missing_ok=True)
            raise
        return fd, path

    @staticmethod
    def _unlink_stale_if_unlocked(fd: int, path: Path) -> bool:
        """过期暂存文件:能拿到锁 = 没人在用 → 先关句柄再删(Windows 上打开的句柄会挡住 unlink)。

        关到删之间没有争用:暂存名由 mkstemp 唯一生成,不会有新写入方拿到同一路径。"""
        try:
            try:
                flock(fd, LOCK_EX | LOCK_NB)
            except BlockingIOError:
                return False
        finally:
            os.close(fd)
        path.unlink(missing_ok=True)
        return True

    def _download_reservations(self) -> list[tuple[Path, int]]:
        reservations: list[tuple[Path, int]] = []
        for path in (self.root / ".incoming").glob("download-*.reserve"):
            if not path.is_file():
                continue
            try:
                payload = json.loads(path.read_text(encoding="ascii"))
                if isinstance(payload, bool):
                    raise ValueError("invalid reservation")
                if isinstance(payload, int):
                    reserved = payload
                elif (
                    isinstance(payload, dict)
                    # Markers created before source validation became the only
                    # download purpose carried an extra tag. It no longer has
                    # runtime semantics but its reserved bytes remain binding.
                    and set(payload) in ({"bytes"}, {"bytes", "kind"})
                    and isinstance(payload.get("bytes"), int)
                    and not isinstance(payload.get("bytes"), bool)
                ):
                    reserved = int(payload["bytes"])
                else:
                    raise ValueError("invalid reservation")
                if reserved <= 0 or reserved > self.max_bytes:
                    raise ValueError("invalid reservation")
            except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
                # A torn or unknown marker fails safe against total capacity.
                reserved = self.max_bytes
            reservations.append((path, reserved))
        return reservations

    @contextmanager
    def reserve_validation_download(self, max_download_bytes: int) -> Iterator[_CapacityReservation]:
        """Atomically reserve source-validation staging and free-disk capacity.

        The marker remains exclusively locked for the whole download. A crashed
        worker leaves an unlocked marker that normal staging reconciliation can
        reclaim after the configured TTL; a live slow download is never reaped.
        """

        requested = int(max_download_bytes)
        if requested <= 0 or requested > self.max_bytes:
            raise PodcastArtifactTooLarge(
                f"音频超出大小上限 {self.max_bytes} 字节"
            )
        marker_fd: int | None = None
        marker_path: Path | None = None
        marker_locked = False

        def release():
            nonlocal marker_fd
            if marker_fd is not None:
                try:
                    if marker_locked:
                        flock(marker_fd, LOCK_UN)
                finally:
                    os.close(marker_fd)
                    marker_fd = None
            if marker_path is not None:
                marker_path.unlink(missing_ok=True)

        try:
            with self._cas_lock():
                blobs = self._durable_blob_bytes()
                staging = sum(path.stat().st_size for path in self._staging_files())
                reservations = self._download_reservations()
                reserved_total = sum(
                    size for _path, size in reservations
                )
                if self.total_quota_bytes > 0 and (
                    blobs + staging + reserved_total + requested
                    > self.total_quota_bytes
                ):
                    raise PodcastArtifactStorageFull(
                        "Podcast 音频存储配额不足，拒绝开始下载"
                    )
                _capacity, _used, free = self._disk_usage()
                if free - reserved_total - requested < self.minimum_free_bytes:
                    raise PodcastArtifactDiskFull(
                        "Podcast 音频磁盘可用空间不足，拒绝开始下载"
                    )
                marker_fd, raw = tempfile.mkstemp(
                    prefix="download-",
                    suffix=".reserve",
                    dir=self.root / ".incoming",
                )
                marker_path = Path(raw)
                marker = json.dumps(
                    {"bytes": requested},
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("ascii")
                if os.write(marker_fd, marker) != len(marker):
                    raise OSError("short reservation marker write")
                os.fsync(marker_fd)
                flock(marker_fd, LOCK_EX | LOCK_NB)
                marker_locked = True
            yield _CapacityReservation(marker_path, release)
        finally:
            if marker_fd is not None:
                with self._cas_lock():
                    release()

    def reserve_audio_output(self):
        """Hold the maximum accepted output before any paid generation.

        Reuse durable, locked staging reservations; interrupted reservations are
        reclaimed by the existing TTL reconciliation. This is deliberately an
        upper bound, not an optimistic estimate from narration length.
        """
        return self.reserve_validation_download(self.max_bytes)

    def _other_reserved_bytes(self, reservation: _CapacityReservation | None, size: int) -> int:
        reservations = dict(self._download_reservations())
        if reservation is not None:
            if reservations.get(reservation.path, 0) < size:
                raise PodcastArtifactConflict("音频容量预留已失效或产物超过预留")
            reservations.pop(reservation.path)
        return sum(reservations.values())

    def _disk_usage(self) -> tuple[int, int, int]:
        usage = self._disk_usage_provider(self.root)
        try:
            return int(usage.total), int(usage.used), int(usage.free)  # type: ignore[attr-defined]
        except AttributeError:
            total, used, free = usage  # type: ignore[misc]
            return int(total), int(used), int(free)

    def validate_audio(self, data: bytes, declared_mime: str) -> str:
        if not data:
            raise PodcastArtifactUnsupportedMedia("音频内容为空")
        if len(data) > self.max_bytes:
            raise PodcastArtifactTooLarge(f"音频超出大小上限 {self.max_bytes} 字节")
        return self._validate_signature(data[:64], declared_mime)

    def _validate_signature(self, header: bytes, declared_mime: str) -> str:
        declared = _canonical_mime(declared_mime)
        if not declared or declared not in self.allowed_mime_types:
            raise PodcastArtifactUnsupportedMedia("Content-Type 不在允许的音频 MIME 列表")
        sniffed = sniff_audio_mime(header)
        if not sniffed or sniffed != declared:
            raise PodcastArtifactUnsupportedMedia("音频格式魔数与 Content-Type 不匹配")
        return sniffed

    def probe_audio(self, path: Path) -> Optional[float]:
        command = [
            self.ffprobe_binary, "-v", "error", "-show_entries",
            "stream=codec_type,duration:format=duration", "-of", "json", str(path),
        ]
        try:
            result = self._probe_runner(
                command, capture_output=True, text=True,
                timeout=self.probe_timeout_seconds, check=False,
            )
        except FileNotFoundError as exc:
            raise PodcastArtifactProbeUnavailable(
                f"音频探测器不可用: {self.ffprobe_binary}"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise PodcastArtifactProbeUnavailable("音频探测超时") from exc
        if result.returncode != 0:
            raise PodcastArtifactUnsupportedMedia("ffprobe 无法解码该音频")
        try:
            payload = json.loads(result.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise PodcastArtifactUnsupportedMedia("ffprobe 返回无效结果") from exc
        streams = payload.get("streams") if isinstance(payload, dict) else None
        audio_streams = [
            stream for stream in (streams or [])
            if isinstance(stream, dict) and stream.get("codec_type") == "audio"
        ]
        if not audio_streams:
            raise PodcastArtifactUnsupportedMedia("文件不包含可解码的音频流")
        candidates = [audio_streams[0].get("duration")]
        if isinstance(payload.get("format"), dict):
            candidates.append(payload["format"].get("duration"))
        for value in candidates:
            try:
                duration = float(value)
            except (TypeError, ValueError):
                continue
            if duration >= 0:
                return duration
        return None

    def file_path_for_hash(self, content_hash: str, mime: str) -> Path:
        if len(content_hash) != 64 or any(c not in "0123456789abcdef" for c in content_hash):
            raise PodcastArtifactError("无效的内容哈希")
        canonical = _canonical_mime(mime)
        ext = _EXTENSIONS.get(canonical)
        if ext is None:
            raise PodcastArtifactError("无效的音频 MIME")
        return self.root / content_hash[:2] / f"{content_hash}{ext}"

    def file_path_for(self, record: PodcastArtifactRecord) -> Path:
        return self.file_path_for_hash(record.content_hash, record.mime)

    def readable_path(self, record: PodcastArtifactRecord) -> Path:
        path = self.file_path_for(record)
        if self.object_storage:
            return self.object_storage.materialize(path, record.content_hash, record.ext, record.size_bytes)
        return path

    @_pin_storage
    def is_intact(self, record: PodcastArtifactRecord, *, restore: bool = True) -> bool:
        """Verify that a registry row still resolves to its exact immutable blob."""

        try:
            path = self.readable_path(record) if restore else self.file_path_for(record)
            if not path.is_file() or path.stat().st_size != record.size_bytes:
                return False
            content_hash, size = self._hash_file(path)
        except OSError:
            return False
        return size == record.size_bytes and content_hash == record.content_hash

    @staticmethod
    def _hash_file(path: Path) -> tuple[str, int]:
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
                size += len(chunk)
        return digest.hexdigest(), size

    @staticmethod
    def _fsync_parent(path: Path) -> None:
        try:
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass

    @_pin_storage
    def import_file(
        self, *, episode_id: str, kind: str, path: Path,
        content_hash: str, size_bytes: int, declared_mime: str,
        provenance: str = "manual_upload", authority_id: str,
        narration_artifact_id: str | None = None,
        narration_content_hash: str | None = None,
        processing_id: str | None = None,
        producing_attempt_id: str | None = None,
        commit_validator: Callable[[Session, ArticleRecord], None] | None = None,
        capacity_reservation: _CapacityReservation | None = None,
    ) -> PodcastArtifactRecord:
        if kind not in ARTIFACT_KINDS:
            raise PodcastArtifactError("不支持的 Podcast artifact kind")
        if size_bytes <= 0:
            raise PodcastArtifactUnsupportedMedia("音频内容为空")
        if size_bytes > self.max_bytes:
            raise PodcastArtifactTooLarge(f"音频超出大小上限 {self.max_bytes} 字节")
        actual_hash, actual_size = self._hash_file(path)
        if actual_hash != content_hash or actual_size != size_bytes:
            raise PodcastArtifactConflict("上传文件在登记前发生变化")
        with path.open("rb") as handle:
            mime = self._validate_signature(handle.read(64), declared_mime)
        duration = self.probe_audio(path)
        target = self.file_path_for_hash(content_hash, mime)
        if self.object_storage:
            # No SQLite transaction is held during cloud I/O. A subsequent
            # validation failure leaves a tracked, unpublished object for GC.
            already_stored = self.object_storage.location(content_hash, _EXTENSIONS[mime])
            if self.object_storage.enabled and not already_stored and self.total_quota_bytes > 0:
                added = 0 if target.is_file() else size_bytes
                if (self._durable_blob_bytes() + added
                        + self._other_reserved_bytes(capacity_reservation, size_bytes) > self.total_quota_bytes):
                    raise PodcastArtifactStorageFull("Podcast 音频存储配额不足")
            self.object_storage.persist(path, content_hash, _EXTENSIONS[mime], size_bytes, mime)
            if producing_attempt_id:
                with Session(self.engine) as preflight:
                    replay = preflight.exec(select(PodcastArtifactRecord).where(
                        PodcastArtifactRecord.producing_attempt_id == producing_attempt_id
                    )).first()
                if replay is not None:
                    self.readable_path(replay)
        now = _now()
        with self._cas_lock(), Session(self.engine) as session:
            if self.engine.dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            try:
                preliminary = session.get(ArticleRecord, episode_id)
                if preliminary is None:
                    raise PodcastArtifactNotFound("Podcast 单集不存在")
                if preliminary.content_type != "podcast_episode":
                    raise PodcastArtifactError("episode_id 不是 podcast_episode")
                episode_statement = select(ArticleRecord).where(
                    ArticleRecord.id == episode_id
                )
                if self.engine.dialect.name == "postgresql":
                    episode_statement = episode_statement.with_for_update().execution_options(
                        populate_existing=True
                    )
                episode = session.exec(episode_statement).first()
                if episode is None:
                    raise PodcastArtifactNotFound("Podcast 单集不存在")
                if episode.content_type != "podcast_episode":
                    raise PodcastArtifactError("episode_id 不是 podcast_episode")
                if episode.source_id != preliminary.source_id:
                    raise PodcastArtifactConflict(
                        "Podcast 单集所属数据源已变化，请重试"
                    )
                if commit_validator is not None:
                    commit_validator(session, episode)
                narration_dependency = require_current_narration_dependency(
                    session,
                    episode_id=episode_id,
                    narration_artifact_id=narration_artifact_id,
                    narration_content_hash=narration_content_hash,
                )
                normalized_processing_id = str(processing_id or "").strip() or None
                normalized_attempt_id = (
                    str(producing_attempt_id or "").strip() or None
                )
                if normalized_attempt_id is not None and normalized_processing_id is None:
                    raise PodcastArtifactConflict(
                        "自动精简音频必须同时绑定 processing 与 TTS attempt"
                    )
                normalized_provenance = (provenance or "manual_upload").strip()[:200]
                if normalized_provenance.casefold() == "tts":
                    normalized_provenance = "tts"
                if normalized_provenance == "tts" and normalized_attempt_id is None:
                    raise PodcastArtifactConflict(
                        "自动 TTS 音频必须绑定 producing attempt"
                    )
                if normalized_processing_id is not None:
                    processing = session.get(
                        PodcastProcessingRecord, normalized_processing_id
                    )
                    if (
                        processing is None
                        or processing.episode_id != episode_id
                        or processing.requested_target != "digest_audio"
                        or processing.narration_artifact_id
                        != narration_dependency.id
                        or processing.narration_content_hash
                        != narration_dependency.content_hash
                    ):
                        raise PodcastArtifactConflict("processing_id 不属于该精简音频任务")
                producing_attempt: PodcastStageAttemptRecord | None = None
                if normalized_attempt_id is not None:
                    producing_attempt = session.get(
                        PodcastStageAttemptRecord, normalized_attempt_id
                    )
                    reservation = session.exec(
                        select(PodcastBudgetReservationRecord).where(
                            PodcastBudgetReservationRecord.attempt_id
                            == normalized_attempt_id
                        )
                    ).first()
                    if (
                        producing_attempt is None
                        or producing_attempt.processing_id != normalized_processing_id
                        or producing_attempt.stage != "tts"
                        or producing_attempt.execution_kind != "provider"
                        or producing_attempt.submission_state != "submitted"
                        or producing_attempt.request_unknown
                        or producing_attempt.input_hash
                        != narration_dependency.content_hash
                        or producing_attempt.output_authority_id
                        != (authority_id or "").strip()[:200]
                        or reservation is None
                        or reservation.processing_id != normalized_processing_id
                        or reservation.status != "settled"
                    ):
                        raise PodcastArtifactConflict(
                            "TTS attempt 尚未结算或不属于该精简音频任务"
                        )
                    existing_attempt_output = session.exec(
                        select(PodcastArtifactRecord).where(
                            PodcastArtifactRecord.producing_attempt_id
                            == normalized_attempt_id
                        )
                    ).first()
                    if existing_attempt_output is not None:
                        exact_replay = (
                            existing_attempt_output.processing_id
                            == normalized_processing_id
                            and existing_attempt_output.episode_id == episode_id
                            and existing_attempt_output.kind == "digest_audio_zh"
                            and existing_attempt_output.content_hash == content_hash
                            and existing_attempt_output.size_bytes == size_bytes
                            and existing_attempt_output.mime == mime
                            and existing_attempt_output.narration_artifact_id
                            == narration_dependency.id
                            and existing_attempt_output.narration_content_hash
                            == narration_dependency.content_hash
                            and producing_attempt.output_artifact_id
                            == existing_attempt_output.id
                            and producing_attempt.output_artifact_kind
                            == "digest_audio_zh"
                            and producing_attempt.output_hash == content_hash
                            and producing_attempt.output_authority_id
                            == (authority_id or "").strip()[:200]
                            and self.is_intact(existing_attempt_output, restore=False)
                        )
                        if not exact_replay:
                            raise PodcastArtifactRecoveryConflict(
                                "TTS attempt 已绑定冲突或损坏的精简音频"
                            )
                        session.expunge(existing_attempt_output)
                        session.commit()
                        return existing_attempt_output
                    if (
                        producing_attempt.output_hash
                        or producing_attempt.output_artifact_id
                        or producing_attempt.output_artifact_kind
                    ):
                        raise PodcastArtifactRecoveryConflict(
                            "TTS attempt 已绑定不同输出"
                        )
                other_reserved = self._other_reserved_bytes(capacity_reservation, size_bytes)
                target.parent.mkdir(parents=True, exist_ok=True)
                valid_existing = False
                replaced_bytes = 0
                if target.is_file() and target.stat().st_size == size_bytes:
                    existing_hash, _ = self._hash_file(target)
                    valid_existing = existing_hash == content_hash
                if not valid_existing:
                    if target.is_file():
                        replaced_bytes = target.stat().st_size
                    current_blob_bytes = self._durable_blob_bytes()
                    projected_blob_bytes = current_blob_bytes - replaced_bytes + size_bytes
                    if self.object_storage and self.object_storage.location(content_hash, _EXTENSIONS[mime]):
                        projected_blob_bytes = current_blob_bytes
                    if (
                        self.total_quota_bytes > 0
                        and projected_blob_bytes + other_reserved > self.total_quota_bytes
                    ):
                        raise PodcastArtifactStorageFull(
                            "Podcast 音频存储配额不足，拒绝写入新的内容 blob"
                        )
                    _capacity, _used, free = self._disk_usage()
                    # `.incoming` and CAS live below the same root, so the staged
                    # file is already reflected in current free space. Atomic rename
                    # consumes no additional bytes; replacing a corrupt target only
                    # releases that target's previous allocation.
                    projected_free = free + replaced_bytes - other_reserved
                    if projected_free < self.minimum_free_bytes:
                        raise PodcastArtifactDiskFull(
                            "Podcast 音频磁盘可用空间不足，拒绝写入新的内容 blob"
                        )
                if not valid_existing:
                    os.replace(path, target)
                    self._fsync_parent(target)
                record = PodcastArtifactRecord(
                    id=(
                        "podcast-tts-"
                        + hashlib.sha256(normalized_attempt_id.encode("utf-8")).hexdigest()[:32]
                        if normalized_attempt_id is not None
                        else uuid.uuid4().hex
                    ), episode_id=episode_id, kind=kind,
                    content_hash=content_hash, mime=mime, ext=_EXTENSIONS[mime],
                    size_bytes=size_bytes, duration_seconds=duration, status="ready",
                    provenance=normalized_provenance,
                    authority_id=(authority_id or "").strip()[:200],
                    narration_artifact_id=(
                        str(narration_artifact_id).strip()
                        if narration_artifact_id is not None else None
                    ),
                    narration_content_hash=(
                        str(narration_content_hash).strip().lower()
                        if narration_content_hash is not None else None
                    ),
                    processing_id=normalized_processing_id,
                    producing_attempt_id=normalized_attempt_id,
                    created_at=now, updated_at=now,
                )
                if producing_attempt is not None:
                    producing_attempt.output_hash = content_hash
                    producing_attempt.output_artifact_id = record.id
                    producing_attempt.output_artifact_kind = "digest_audio_zh"
                    producing_attempt.updated_at = now
                    session.add(producing_attempt)
                    session.flush()
                session.add(record)
                session.commit()
                # Exchange the reservation for the durable blob in this same
                # critical section, before a second writer checks its quota.
                if capacity_reservation is not None:
                    capacity_reservation.consume()
                session.refresh(record)
                return record
            except IntegrityError as exc:
                session.rollback()
                raise PodcastArtifactConflict(
                    "精简音频依赖在登记过程中发生变化"
                ) from exc
            except Exception:
                session.rollback()
                raise

    def import_bytes(
        self, *, episode_id: str, kind: str, data: bytes, declared_mime: str,
        duration_seconds: Optional[float] = None, status: str = "ready",
        provenance: str = "manual_upload", authority_id: str = "",
        narration_artifact_id: str | None = None,
        narration_content_hash: str | None = None,
        processing_id: str | None = None,
        capacity_reservation: _CapacityReservation | None = None,
    ) -> PodcastArtifactRecord:
        """Compatibility helper for trusted callers; HTTP imports use streaming."""
        if status != "ready":
            raise PodcastArtifactError("原始导入状态只能是 ready")
        self.validate_audio(data, declared_mime)
        fd, path = self.create_upload_temp()
        try:
            # 写完即关 fd(同时释放暂存锁)再导入:Windows 上任何打开的句柄都会挡住 os.replace(WinError 32);
            # 关到 rename 之间靠 staging_ttl 保护(mtime 刚更新,清理不会碰它)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            return self.import_file(
                episode_id=episode_id, kind=kind, path=path,
                content_hash=hashlib.sha256(data).hexdigest(), size_bytes=len(data),
                declared_mime=declared_mime, provenance=provenance,
                authority_id=authority_id,
                narration_artifact_id=narration_artifact_id,
                narration_content_hash=narration_content_hash,
                processing_id=processing_id,
                capacity_reservation=capacity_reservation,
            )
        finally:
            path.unlink(missing_ok=True)

    def get(self, artifact_id: str) -> Optional[PodcastArtifactRecord]:
        with Session(self.engine) as session:
            return session.get(PodcastArtifactRecord, artifact_id)

    @_pin_storage
    def find_digest_audio_by_processing_id(
        self,
        *,
        processing_id: str,
        episode_id: str,
        narration_artifact_id: str,
        narration_content_hash: str,
        content_hash: str | None = None,
        size_bytes: int | None = None,
        mime: str | None = None,
    ) -> Optional[PodcastArtifactRecord]:
        """Recover an already-registered TTS result without another provider call.

        A missing processing binding is a normal cache miss.  Once any row uses
        the processing id, however, every supplied identity field must match and
        the immutable CAS blob must still be intact; callers must not silently
        replace or re-submit an inconsistent result.
        """

        normalized_processing_id = str(processing_id or "").strip()
        normalized_episode_id = str(episode_id or "").strip()
        normalized_narration_id = str(narration_artifact_id or "").strip()
        normalized_narration_hash = str(narration_content_hash or "").strip().lower()
        if (
            not normalized_processing_id
            or not normalized_episode_id
            or not normalized_narration_id
        ):
            raise PodcastArtifactError("精简音频恢复身份字段不能为空")
        if len(normalized_narration_hash) != 64 or any(
            char not in "0123456789abcdef" for char in normalized_narration_hash
        ):
            raise PodcastArtifactError("精简音频恢复口播稿哈希无效")

        normalized_content_hash: str | None = None
        if content_hash is not None:
            normalized_content_hash = str(content_hash).strip().lower()
            if len(normalized_content_hash) != 64 or any(
                char not in "0123456789abcdef" for char in normalized_content_hash
            ):
                raise PodcastArtifactError("精简音频恢复内容哈希无效")
        if size_bytes is not None and (
            isinstance(size_bytes, bool)
            or not isinstance(size_bytes, int)
            or size_bytes <= 0
        ):
            raise PodcastArtifactError("精简音频恢复大小必须是正整数")
        normalized_mime: str | None = None
        if mime is not None:
            normalized_mime = _canonical_mime(mime)
            if not normalized_mime:
                raise PodcastArtifactError("精简音频恢复 MIME 无效")

        if self.object_storage:
            with Session(self.engine) as preflight:
                candidates = preflight.exec(select(PodcastArtifactRecord).where(
                    PodcastArtifactRecord.processing_id == normalized_processing_id
                )).all()
            for candidate in candidates:
                self.readable_path(candidate)
        with self._cas_lock(), Session(self.engine) as session:
            rows = list(
                session.exec(
                    select(PodcastArtifactRecord).where(
                        PodcastArtifactRecord.processing_id
                        == normalized_processing_id
                    )
                ).all()
            )
            if not rows:
                return None
            if len(rows) != 1:
                raise PodcastArtifactRecoveryConflict(
                    "processing_id 关联了多个 Podcast 音频，拒绝恢复"
                )
            record = rows[0]
            processing = session.get(
                PodcastProcessingRecord, normalized_processing_id
            )
            identity_matches = (
                record.kind == "digest_audio_zh"
                and record.processing_id == normalized_processing_id
                and record.episode_id == normalized_episode_id
                and record.narration_artifact_id == normalized_narration_id
                and record.narration_content_hash == normalized_narration_hash
                and record.status in {"ready", "published"}
                and record.mime in _EXTENSIONS
                and record.ext == _EXTENSIONS.get(record.mime)
                and processing is not None
                and processing.episode_id == normalized_episode_id
                and processing.requested_target == "digest_audio"
                and processing.narration_artifact_id == normalized_narration_id
                and processing.narration_content_hash
                == normalized_narration_hash
                and (
                    normalized_content_hash is None
                    or record.content_hash == normalized_content_hash
                )
                and (size_bytes is None or record.size_bytes == size_bytes)
                and (normalized_mime is None or record.mime == normalized_mime)
            )
            if not identity_matches:
                raise PodcastArtifactRecoveryConflict(
                    "processing_id 已绑定到不同的精简音频产物，拒绝恢复"
                )
            try:
                intact = self.is_intact(record, restore=False)
            except PodcastArtifactError as exc:
                raise PodcastArtifactRecoveryConflict(
                    "processing_id 对应的精简音频登记无效，拒绝恢复"
                ) from exc
            if not intact:
                raise PodcastArtifactRecoveryConflict(
                    "processing_id 对应的精简音频 CAS 缺失或损坏，拒绝恢复"
                )
            session.expunge(record)
            return record

    @staticmethod
    def _get_readable_in_session(
        session: Session,
        artifact_id: str,
        *,
        admin: bool,
    ) -> PodcastArtifactRecord:
        record = session.exec(
            select(PodcastArtifactRecord)
            .where(PodcastArtifactRecord.id == artifact_id)
            .execution_options(populate_existing=True)
        ).first()
        allowed = {"ready", "published"} if admin else {"published"}
        if record is None or record.status not in allowed:
            raise PodcastArtifactNotFound("Podcast 音频不存在或尚未发布")
        if not admin and record.kind != "digest_audio_zh":
            raise PodcastArtifactNotFound("Podcast 音频不存在或尚未发布")
        if record.kind == "digest_audio_zh":
            try:
                require_current_narration_dependency(
                    session,
                    episode_id=record.episode_id,
                    narration_artifact_id=record.narration_artifact_id,
                    narration_content_hash=record.narration_content_hash,
                )
            except PodcastArtifactConflict as exc:
                raise PodcastArtifactNotFound(
                    "Podcast 音频不存在或尚未发布"
                ) from exc
        return record

    @_pin_storage
    def open_readable_audio(
        self,
        artifact_id: str,
        *,
        admin: bool,
        authorize: Callable[[Session, PodcastArtifactRecord], None] | None = None,
        opener: Callable[[PodcastArtifactRecord], BinaryIO] | None = None,
    ) -> tuple[PodcastArtifactRecord, BinaryIO]:
        """Authorize and open one audio file against a serialized DB snapshot.

        PostgreSQL shares the same episode advisory-lock key used by narration
        publication triggers. SQLite takes its existing immediate transaction
        lock. A second dependency/authorization pass after opening catches any
        in-transaction invalidation and keeps GET, HEAD and Range on one path.
        """

        open_file = opener or (lambda row: self.file_path_for(row).open("rb"))
        if self.object_storage and opener is None:
            # Authorize before remote reads, then authorize again under the
            # original publication lock before opening/returning any bytes.
            with Session(self.engine) as preflight:
                candidate = self._get_readable_in_session(preflight, artifact_id, admin=admin)
                if authorize is not None:
                    authorize(preflight, candidate)
            self.readable_path(candidate)
        handle: BinaryIO | None = None
        with Session(self.engine) as session:
            try:
                if self.engine.dialect.name == "sqlite":
                    session.connection().exec_driver_sql("BEGIN IMMEDIATE")
                preliminary = session.get(PodcastArtifactRecord, artifact_id)
                if preliminary is None:
                    raise PodcastArtifactNotFound(
                        "Podcast 音频不存在或尚未发布"
                    )
                if self.engine.dialect.name == "postgresql":
                    session.execute(text(
                        "SELECT pg_advisory_xact_lock("
                        "hashtextextended(:lock_key, 0))"
                    ), {
                        "lock_key": (
                            f"dorami:podcast-audio:{preliminary.episode_id}"
                        )
                    })
                record = self._get_readable_in_session(
                    session, artifact_id, admin=admin
                )
                if authorize is not None:
                    authorize(session, record)
                handle = open_file(record)
                session.flush()
                session.expire_all()
                record = self._get_readable_in_session(
                    session, artifact_id, admin=admin
                )
                if authorize is not None:
                    authorize(session, record)
                session.expunge(record)
                session.commit()
                return record, handle
            except Exception:
                session.rollback()
                if handle is not None:
                    handle.close()
                raise

    @staticmethod
    def _list_filters(
        statement, *, episode_id: str, status: str, kind: str, q: str
    ):
        if episode_id:
            statement = statement.where(PodcastArtifactRecord.episode_id == episode_id)
        if status:
            if status not in ARTIFACT_STATUSES:
                raise PodcastArtifactError("无效的 artifact status")
            statement = statement.where(PodcastArtifactRecord.status == status)
        if kind:
            if kind not in ARTIFACT_KINDS:
                raise PodcastArtifactError("无效的 artifact kind")
            statement = statement.where(PodcastArtifactRecord.kind == kind)
        needle = str(q or "").strip()
        if needle:
            # 节目搜索(issue #76):标题走 articles 左连接,节目 ID 直接子串——
            # 音频台账的主语是文件,但管理员找文件靠的是节目名。
            statement = statement.join(
                ArticleRecord, ArticleRecord.id == PodcastArtifactRecord.episode_id, isouter=True
            ).where(
                or_(
                    ArticleRecord.title.contains(needle),
                    PodcastArtifactRecord.episode_id.contains(needle),
                )
            )
        return statement

    def list(
        self,
        *,
        episode_id: str = "",
        status: str = "",
        kind: str = "",
        limit: int = 100,
        offset: int = 0,
        q: str = "",
        sort: str = "created",
        order: str = "desc",
    ) -> list[PodcastArtifactRecord]:
        statement = self._list_filters(
            select(PodcastArtifactRecord), episode_id=episode_id, status=status, kind=kind, q=q
        )
        sort_column = {
            "created": PodcastArtifactRecord.created_at,
            "size": PodcastArtifactRecord.size_bytes,
            "published": PodcastArtifactRecord.published_at,
        }.get(sort)
        if sort_column is None or order not in {"asc", "desc"}:
            raise PodcastArtifactError("无效的 artifact 排序")
        primary = sort_column.asc() if order == "asc" else sort_column.desc()
        tiebreak = (
            PodcastArtifactRecord.id.asc() if order == "asc" else PodcastArtifactRecord.id.desc()
        )
        statement = (
            statement.order_by(primary, tiebreak)
            .offset(max(int(offset), 0))
            .limit(min(max(int(limit), 1), 500))
        )
        with Session(self.engine) as session:
            return list(session.exec(statement).all())

    def count(
        self, *, episode_id: str = "", status: str = "", kind: str = "", q: str = ""
    ) -> int:
        statement = self._list_filters(
            select(func.count(PodcastArtifactRecord.id)),
            episode_id=episode_id, status=status, kind=kind, q=q,
        )
        with Session(self.engine) as session:
            return int(session.exec(statement).one() or 0)

    def _referenced_paths(self) -> set[Path]:
        with Session(self.engine) as session:
            rows = list(session.exec(select(PodcastArtifactRecord)).all())
        return {self.file_path_for(row) for row in rows}

    def active_processing_reference_counts(
        self, artifact_ids: Iterable[str]
    ) -> dict[str, int]:
        ids = tuple(dict.fromkeys(str(value) for value in artifact_ids if value))
        if not ids:
            return {}
        with Session(self.engine) as session:
            return self._active_processing_reference_counts(session, ids)

    @staticmethod
    def _active_processing_reference_counts(
        session: Session, artifact_ids: Iterable[str]
    ) -> dict[str, int]:
        ids = tuple(dict.fromkeys(str(value) for value in artifact_ids if value))
        if not ids:
            return {}
        rows = session.exec(
            select(
                PodcastProcessingRecord.input_artifact_id,
                func.count(PodcastProcessingRecord.id),
            )
            .where(
                PodcastProcessingRecord.input_artifact_id.in_(ids),
                PodcastProcessingRecord.processing_status.in_(
                    ACTIVE_PROCESSING_STATUSES
                ),
            )
            .group_by(PodcastProcessingRecord.input_artifact_id)
        ).all()
        return {str(artifact_id): int(count) for artifact_id, count in rows}

    def reservable_bytes(self) -> int:
        """Bytes a validation download could still reserve right now.

        Round-level probe for schedulers (issue #68): the minimum of the quota
        headroom (unbounded when no quota is configured) and the disk headroom
        above ``minimum_free_bytes``, both net of live reservations — the same
        two lines ``has_capacity``/``reserve_validation_download`` enforce, so
        the gate never admits an episode the reservation would refuse.
        """

        blobs = self._durable_blob_bytes()
        staging = sum(path.stat().st_size for path in self._staging_files())
        reserved_total = sum(size for _path, size in self._download_reservations())
        _capacity, _used, free = self._disk_usage()
        disk_headroom = free - reserved_total - self.minimum_free_bytes
        if self.total_quota_bytes > 0:
            quota_headroom = self.total_quota_bytes - blobs - staging - reserved_total
            return max(min(quota_headroom, disk_headroom), 0)
        return max(disk_headroom, 0)

    def has_capacity(self, requested_bytes: int = 0) -> bool:
        """Whether a download of ``requested_bytes`` could be reserved right now.

        Mirrors the quota and minimum-free checks of ``reserve_validation_download``
        without taking the CAS lock or creating a marker, so a scheduler can ask
        once per round instead of letting every episode fail with StorageFull.
        """

        requested = max(0, int(requested_bytes))
        blobs = self._durable_blob_bytes()
        staging = sum(path.stat().st_size for path in self._staging_files())
        reserved_total = sum(size for _path, size in self._download_reservations())
        if self.total_quota_bytes > 0 and (
            blobs + staging + reserved_total + requested > self.total_quota_bytes
        ):
            return False
        _capacity, _used, free = self._disk_usage()
        return free - reserved_total - requested >= self.minimum_free_bytes

    def _blob_files(self) -> list[Path]:
        suffixes = set(_EXTENSIONS.values())
        return [path for path in self.root.glob("*/*") if path.is_file() and path.suffix in suffixes]

    def _durable_blob_bytes(self) -> int:
        files = self._blob_files()
        if self.object_storage:
            return self.object_storage.durable_bytes(files)
        return sum(path.stat().st_size for path in files)

    def _staging_files(self) -> list[Path]:
        return [path for path in (self.root / ".incoming").glob("*.part") if path.is_file()]

    def _staging_stats(self) -> tuple[int, int, int, int]:
        now = dt.datetime.now(dt.timezone.utc).timestamp()
        count = total_bytes = stale_count = stale_bytes = 0
        for path in self._staging_files():
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            count += 1
            total_bytes += stat.st_size
            if now - stat.st_mtime >= self.staging_ttl_seconds:
                stale_count += 1
                stale_bytes += stat.st_size
        return count, total_bytes, stale_count, stale_bytes

    def _reservation_stats(self) -> tuple[int, int]:
        reservations = self._download_reservations()
        return len(reservations), sum(
            size for _path, size in reservations
        )

    def _orphan_stats(self) -> tuple[int, int, int]:
        referenced = self._referenced_paths()
        now = dt.datetime.now(dt.timezone.utc).timestamp()
        orphan_count = orphan_bytes = reclaimable = 0
        for path in self._blob_files():
            if path in referenced:
                continue
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            orphan_count += 1
            orphan_bytes += stat.st_size
            if now - stat.st_mtime >= self.orphan_grace_seconds:
                reclaimable += 1
        return orphan_count, orphan_bytes, reclaimable

    def stats(self) -> dict[str, int | bool | str | None]:
        with self._cas_lock():
            with Session(self.engine) as session:
                rows = list(session.exec(select(PodcastArtifactRecord)).all())
            counts = {status: 0 for status in ARTIFACT_STATUSES}
            for row in rows:
                counts[row.status] = counts.get(row.status, 0) + 1
            files = self._blob_files()
            disk_bytes = self.object_storage.local_bytes() if self.object_storage else sum(path.stat().st_size for path in files)
            missing_files = sum(
                1
                for row in rows
                if not self.file_path_for(row).is_file()
            )
            orphan_count, orphan_bytes, reclaimable = self._orphan_stats()
            staging_count, staging_bytes, stale_count, stale_bytes = self._staging_stats()
            reservation_count, reservation_bytes = self._reservation_stats()
            capacity, used, free = self._disk_usage()
            with Session(self.engine) as session:
                reconciled = session.get(AppSettingRecord, LAST_RECONCILED_SETTING)
            durable_bytes = self._durable_blob_bytes()
            quota_pressure = (
                self.total_quota_bytes > 0
                and durable_bytes + staging_bytes + reservation_bytes
                >= self.total_quota_bytes
            )
            disk_pressure = (
                free - reservation_bytes < self.minimum_free_bytes
            )
            result = {
                "artifacts": len(rows), "ready": counts["ready"],
                "published": counts["published"], "withdrawn": counts["withdrawn"],
                "logical_bytes": sum(row.size_bytes for row in rows),
                "disk_bytes": disk_bytes,
                "missing_files": missing_files,
                "orphan_blobs": orphan_count, "orphan_bytes": orphan_bytes,
                "reclaimable_orphan_blobs": reclaimable,
                "quota_bytes": self.total_quota_bytes,
                "quota_remaining_bytes": max(
                    self.total_quota_bytes
                    - durable_bytes
                    - staging_bytes
                    - reservation_bytes,
                    0,
                ),
                "minimum_free_bytes": self.minimum_free_bytes,
                "disk_capacity_bytes": capacity,
                "disk_used_bytes": used,
                "disk_free_bytes": free,
                "quota_pressure": quota_pressure,
                "disk_pressure": disk_pressure,
                "storage_pressure": quota_pressure or disk_pressure,
                "last_reconciled_at": reconciled.value if reconciled else None,
                "staging_ttl_seconds": self.staging_ttl_seconds,
                "staging_files": staging_count,
                "staging_bytes": staging_bytes,
                "stale_staging_files": stale_count,
                "stale_staging_bytes": stale_bytes,
                "download_reservations": reservation_count,
                "download_reserved_bytes": reservation_bytes,
            }
            if self.object_storage:
                result.update(self.object_storage.stats())
                result["cold_cached_files"] = sum(
                    1 for row in rows if not self.file_path_for(row).is_file()
                    and self.object_storage.location(row.content_hash, row.ext)
                )
                result["missing_files"] -= result["cold_cached_files"]
            return result

    @_pin_storage
    def publish(self, artifact_id: str, *, expected_updated_at: str) -> PodcastArtifactRecord:
        if self.object_storage:
            candidate = self.get(artifact_id)
            if candidate is not None:
                self.readable_path(candidate)
        with Session(self.engine) as session:
            if self.engine.dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            record = session.get(PodcastArtifactRecord, artifact_id)
            if record is None:
                raise PodcastArtifactNotFound("Podcast artifact 不存在")
            if record.updated_at != expected_updated_at:
                raise PodcastArtifactConflict("Podcast artifact 已被其他操作更新")
            if record.kind != "digest_audio_zh":
                raise PodcastArtifactConflict("只有精简音频可以发布到 Reader")
            if record.status != "ready":
                raise PodcastArtifactConflict("只有 ready 的精简音频可以发布")
            if not self.file_path_for(record).is_file():
                raise PodcastArtifactConflict("Podcast 音频文件不存在，不能发布")
            episode_statement = select(ArticleRecord).where(
                ArticleRecord.id == record.episode_id
            )
            if self.engine.dialect.name == "postgresql":
                # Serialize publications for one episode so replacing the active
                # audio remains atomic across workers.
                episode_statement = episode_statement.with_for_update()
            episode = session.exec(episode_statement).first()
            if episode is None or episode.content_type != "podcast_episode":
                raise PodcastArtifactNotFound("Podcast 单集不存在")
            source_id = episode.source_id
            if self.engine.dialect.name == "postgresql":
                session.expire_all()
                record = session.get(PodcastArtifactRecord, artifact_id)
                if (
                    record is None
                    or record.updated_at != expected_updated_at
                    or record.kind != "digest_audio_zh"
                    or record.status != "ready"
                ):
                    raise PodcastArtifactConflict(
                        "Podcast artifact 已被其他操作更新"
                    )
                if (
                    episode is None
                    or episode.content_type != "podcast_episode"
                    or episode.source_id != source_id
                ):
                    raise PodcastArtifactConflict(
                        "Podcast 单集所属数据源已变化，请重试"
                    )
            require_current_narration_dependency(
                session,
                episode_id=record.episode_id,
                narration_artifact_id=record.narration_artifact_id,
                narration_content_hash=record.narration_content_hash,
            )
            now = _now()
            session.exec(
                update(PodcastArtifactRecord)
                .where(
                    PodcastArtifactRecord.episode_id == record.episode_id,
                    PodcastArtifactRecord.kind == "digest_audio_zh",
                    PodcastArtifactRecord.status == "published",
                    PodcastArtifactRecord.id != artifact_id,
                )
                .values(status="withdrawn", withdrawn_at=now, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            result = session.exec(
                update(PodcastArtifactRecord)
                .where(
                    PodcastArtifactRecord.id == artifact_id,
                    PodcastArtifactRecord.status == "ready",
                    PodcastArtifactRecord.updated_at == expected_updated_at,
                )
                .values(status="published", published_at=now, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                session.rollback()
                raise PodcastArtifactConflict("Podcast artifact 已被其他操作更新")
            session.commit()
            published = session.get(PodcastArtifactRecord, artifact_id)
            if published is None:  # pragma: no cover - protected by update above
                raise PodcastArtifactNotFound("Podcast artifact 不存在")
            return published

    def withdraw(self, artifact_id: str) -> PodcastArtifactRecord:
        with Session(self.engine) as session:
            if self.engine.dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            record = session.get(PodcastArtifactRecord, artifact_id)
            if record is None:
                raise PodcastArtifactNotFound("Podcast artifact 不存在")
            if record.status == "withdrawn":
                return record
            if record.status not in {"ready", "published"}:
                raise PodcastArtifactConflict("无效的撤下状态")
            now = _now()
            result = session.exec(
                update(PodcastArtifactRecord)
                .where(
                    PodcastArtifactRecord.id == artifact_id,
                    PodcastArtifactRecord.status == record.status,
                    PodcastArtifactRecord.updated_at == record.updated_at,
                )
                .values(status="withdrawn", withdrawn_at=now, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                session.rollback()
                raise PodcastArtifactConflict("Podcast artifact 已被其他操作更新")
            session.commit()
            withdrawn = session.get(PodcastArtifactRecord, artifact_id)
            if withdrawn is None:  # pragma: no cover - protected by update above
                raise PodcastArtifactNotFound("Podcast artifact 不存在")
            return withdrawn

    def delete(self, artifact_id: str) -> bool:
        """Delete registry state only; physical bytes are reclaimed after a grace period."""
        with self._cas_lock(), Session(self.engine) as session:
            if self.engine.dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            statement = select(PodcastArtifactRecord).where(
                PodcastArtifactRecord.id == artifact_id
            )
            if self.engine.dialect.name == "postgresql":
                statement = statement.with_for_update()
            record = session.exec(statement).first()
            if record is None:
                raise PodcastArtifactNotFound("Podcast artifact 不存在")
            allowed = {"withdrawn"}
            if record.status not in allowed:
                raise PodcastArtifactConflict("必须先撤下才能安全删除")
            active_reference = session.exec(
                select(PodcastProcessingRecord.id).where(
                    PodcastProcessingRecord.input_artifact_id == artifact_id,
                    PodcastProcessingRecord.processing_status.in_(
                        ACTIVE_PROCESSING_STATUSES
                    ),
                )
            ).first()
            if active_reference is not None:
                raise PodcastArtifactConflict("处理中任务仍在引用该产物，不能删除")
            session.delete(record)
            session.commit()
        return False

    def reconcile_storage(self) -> dict[str, int]:
        """Reclaim only grace-expired unreferenced blobs and stale upload files."""

        deleted = deleted_bytes = 0
        deleted_staging = deleted_staging_bytes = 0
        with self._cas_lock():
            stamp = _now()
            referenced = self._referenced_paths()
            now = dt.datetime.now(dt.timezone.utc).timestamp()
            for path in self._blob_files():
                if path in referenced:
                    continue
                stat = path.stat()
                if now - stat.st_mtime < self.orphan_grace_seconds:
                    continue
                path.unlink(missing_ok=True)
                deleted += 1
                deleted_bytes += stat.st_size
                try:
                    path.parent.rmdir()
                except OSError:
                    pass
            now = dt.datetime.now(dt.timezone.utc).timestamp()
            for path in self._staging_files():
                try:
                    stat = path.stat()
                    if now - stat.st_mtime < self.staging_ttl_seconds:
                        continue
                    fd = os.open(path, os.O_RDWR)
                except FileNotFoundError:
                    continue
                if not self._unlink_stale_if_unlocked(fd, path):
                    continue
                deleted_staging += 1
                deleted_staging_bytes += stat.st_size
            for path, _reserved in self._download_reservations():
                try:
                    stat = path.stat()
                    if now - stat.st_mtime < self.staging_ttl_seconds:
                        continue
                    fd = os.open(path, os.O_RDWR)
                except FileNotFoundError:
                    continue
                if not self._unlink_stale_if_unlocked(fd, path):
                    continue
                deleted_staging += 1
                deleted_staging_bytes += stat.st_size
            with Session(self.engine) as session:
                setting = session.get(AppSettingRecord, LAST_RECONCILED_SETTING)
                if setting is None:
                    setting = AppSettingRecord(
                        key=LAST_RECONCILED_SETTING, value=stamp
                    )
                else:
                    setting.value = stamp
                session.add(setting)
                session.commit()
        return {
            "deleted_orphan_blobs": deleted,
            "deleted_bytes": deleted_bytes,
            "deleted_staging_files": deleted_staging,
            "deleted_staging_bytes": deleted_staging_bytes,
        }
