"""Loader Environment Cache (LEC) store with atomic publish and safe attach.

The LEC is a host-level cache of pre-warmed loader trees. Entries are immutable
once published, contain only the loader payload subtrees, never hardlinks or
symlinks, and are attached to exports via a probe-verified reflink or a plain
copy under a per-device storage lock (OD-v8.4-2, OD-v8.6-8).
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import uuid
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

from sqlalchemy import select

from app.core.allowlist import open_safe_path_fd, validate_canonical_relpath
from app.core.config import AppSettings
from app.core.exceptions import (
    ConflictError,
    InsufficientStorageError,
    LecMissingError,
    ValidationError,
)
from app.core.host_state import HostStateLayout, ensure_host_state_layout, validate_server_segment
from app.modules.versioning.domain.lockfile import (
    LecKeyParts,
    LockfileV21,
    parse_lec_key,
    parse_lockfile,
)
from app.modules.versioning.infrastructure.models import LoaderEnvCacheEntryModel

EXPORT_MARKER_NAME = ".onx-complete.json"
DEFAULT_GC_MIN_AGE_DAYS = 7
_COPY_HEADROOM = 1.10
_CHUNK_SIZE = 1024 * 1024
_SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")

ALLOWED_LEC_TREES: dict[str, tuple[str, ...]] = {
    "fabric": ("libraries", ".fabric/server"),
    "quilt": ("libraries",),
    "forge": ("libraries",),
    "neoforge": ("libraries",),
    "paper": ("cache", "versions", "libraries"),
    "purpur": ("cache", "versions", "libraries"),
}

FORBIDDEN_LEC_ROOT_FILES: frozenset[str] = frozenset(
    {
        "run.sh",
        "run.bat",
        "user_jvm_args.txt",
        "eula.txt",
        "installer.jar",
        "installer.jar.log",
        "forge-installer.jar",
        "neoforge-installer.jar",
        "server.jar",
        "ServerStarterJar",
        "serverstarter.jar",
    }
)


@dataclass(frozen=True)
class LecEntryMetadata:
    lec_key: str
    java_major: int
    file_count: int
    total_bytes: int
    complete_manifest_sha256: str
    completed_at: str


@dataclass(frozen=True)
class CacheGcReport:
    pruned_lec_keys: tuple[str, ...]
    pruned_cas_digests: tuple[str, ...]
    freed_bytes: int
    pruned_orphan_server_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class LecReferenceInfo:
    lec_key: str
    status: Literal["in_use", "orphaned", "unused"]
    used_by: tuple[dict[str, str], ...] = ()
    orphan_server_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class LecReferenceClassification:
    live_users_by_key: dict[str, tuple[dict[str, str], ...]]
    orphan_server_ids_by_key: dict[str, tuple[str, ...]]
    live_cas_digests: frozenset[str] = frozenset()
    orphan_cas_digests: frozenset[str] = frozenset()
    tier1_cas_digests: frozenset[str] = frozenset()

    @property
    def live_lec_keys(self) -> frozenset[str]:
        return frozenset(self.live_users_by_key)

    @property
    def orphan_lec_keys(self) -> frozenset[str]:
        return frozenset(self.orphan_server_ids_by_key)

    def info_for(self, lec_key: str) -> LecReferenceInfo:
        if lec_key in self.live_users_by_key:
            return LecReferenceInfo(
                lec_key=lec_key,
                status="in_use",
                used_by=self.live_users_by_key[lec_key],
            )
        orphans = self.orphan_server_ids_by_key.get(lec_key, ())
        if orphans:
            return LecReferenceInfo(lec_key=lec_key, status="orphaned", orphan_server_ids=orphans)
        return LecReferenceInfo(lec_key=lec_key, status="unused")

    def status_for(self, lec_key: str) -> Literal["in_use", "orphaned", "unused"]:
        return self.info_for(lec_key).status


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_iso(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fsync_dir(path: Path) -> None:
    if os.name != "posix":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        with contextlib.suppress(OSError):
            os.fsync(fd)
    finally:
        os.close(fd)


def _hash_fd(fd: int, max_bytes: int = 64 * 1024 * 1024) -> str:
    digest = hashlib.sha256()
    total = 0
    while True:
        chunk = os.read(fd, _CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise OSError(errno.EFBIG, "file exceeds size limit")
        digest.update(chunk)
    return digest.hexdigest()


def _unix_args_relpath(parts: LecKeyParts) -> str:
    if parts.loader == "neoforge":
        if parts.version.startswith("1.20.1-"):
            return f"libraries/net/minecraftforge/forge/{parts.version}/unix_args.txt"
        return f"libraries/net/neoforged/neoforge/{parts.version}/unix_args.txt"
    if parts.loader == "forge":
        return f"libraries/net/minecraftforge/forge/{parts.mc}-{parts.version}/unix_args.txt"
    if parts.loader == "quilt":
        return f"libraries/org/quiltmc/quilt-loader/{parts.version}/unix_args.txt"
    raise ValidationError("Loader has no unix_args.txt contract", field="lec")


def _relative_to(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def _allowed_relpath(relpath: str, trees: tuple[str, ...]) -> bool:
    return any(relpath == tree or relpath.startswith(f"{tree}/") for tree in trees)


def _remove_tree(path: Path) -> int:
    freed = 0
    if path.is_symlink() or path.is_file():
        with contextlib.suppress(OSError):
            freed += path.stat(follow_symlinks=False).st_size
        path.unlink(missing_ok=True)
        return freed
    for current, dirs, files in os.walk(path, topdown=False, followlinks=False):
        for name in files:
            target = Path(current) / name
            with contextlib.suppress(OSError):
                freed += target.lstat().st_size
            with contextlib.suppress(OSError):
                target.unlink()
        for name in dirs:
            with contextlib.suppress(OSError):
                (Path(current) / name).rmdir()
    with contextlib.suppress(OSError):
        path.rmdir()
    return freed


def _tree_bytes(path: Path) -> int:
    total = 0
    if path.is_symlink():
        return 0
    try:
        if path.is_file():
            with contextlib.suppress(OSError):
                total += path.lstat().st_size
            return total
    except OSError:
        return 0
    stack: list[Path] = [path]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
            except OSError:
                continue
    return total


def _remove_tree_safely(path: Path) -> int:
    freed = _tree_bytes(path)
    if path.is_symlink() or path.is_file():
        with contextlib.suppress(OSError):
            path.unlink()
        return freed
    try:
        shutil.rmtree(path)
    except (OSError, RuntimeError):
        _remove_tree(path)
    return freed


def _safe_server_child_dir(root: Path, server_id: str) -> Path | None:
    """Return a direct, non-symlink child ``<root>/<server_id>`` or ``None``."""
    try:
        segment = validate_server_segment(server_id)
    except Exception:
        return None
    candidate = root / segment
    if candidate.is_symlink() or not candidate.is_dir():
        return None
    try:
        resolved_root = root.resolve()
        resolved = candidate.resolve()
    except OSError:
        return None
    if resolved.parent != resolved_root or resolved.name != segment:
        return None
    return candidate


class LecStore:
    """Host Loader Environment Cache store."""

    def __init__(
        self,
        layout: HostStateLayout | None = None,
        *,
        settings: AppSettings | None = None,
    ) -> None:
        self._settings = settings
        self._layout = layout or ensure_host_state_layout(settings or AppSettings())

    @property
    def layout(self) -> HostStateLayout:
        return self._layout

    def entry_dir(self, lec_key: str) -> Path:
        norm = validate_canonical_relpath(lec_key)
        parse_lec_key(norm)
        return self._layout.lec / norm

    # ------------------------------------------------------------------
    # Verification
    # ------------------------------------------------------------------

    def is_ready(self, lec_key: str) -> bool:
        try:
            self.verify_entry(lec_key)
        except Exception:
            return False
        return True

    def entry_present(self, lec_key: str) -> bool:
        """Fast listing check: completion marker parses, without hashing the payload."""
        try:
            self._read_entry_metadata(lec_key)
        except Exception:
            return False
        return True

    def verify_entry(self, lec_key: str) -> LecEntryMetadata:
        metadata = self._read_entry_metadata(lec_key)
        parts = parse_lec_key(metadata.lec_key)
        payload = self._validate_payload(
            self._layout.lec / metadata.lec_key, parts, require_marker=True
        )
        if metadata.complete_manifest_sha256 != payload.complete_manifest_sha256:
            raise ValidationError("LEC manifest hash mismatch", field="lec")
        if metadata.file_count != payload.file_count:
            raise ValidationError("LEC file count mismatch", field="lec")
        if metadata.total_bytes != payload.total_bytes:
            raise ValidationError("LEC total bytes mismatch", field="lec")
        return metadata

    def _read_entry_metadata(self, lec_key: str) -> LecEntryMetadata:
        norm = validate_canonical_relpath(lec_key)
        parse_lec_key(norm)
        entry = self._layout.lec / norm
        if entry.is_symlink() or not entry.is_dir():
            raise LecMissingError(lec_key=norm)
        marker_path = entry / EXPORT_MARKER_NAME
        if marker_path.is_symlink() or not marker_path.is_file():
            raise LecMissingError(lec_key=norm)
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValidationError("LEC completion marker is invalid", field="lec") from exc
        if not isinstance(marker, Mapping):
            raise ValidationError("LEC completion marker is invalid", field="lec")
        if marker.get("lec_key") != norm:
            raise ValidationError("LEC completion marker key mismatch", field="lec")

        manifest = marker.get("complete_manifest_sha256")
        file_count = marker.get("file_count")
        total_bytes = marker.get("total_bytes")
        completed_at = marker.get("completed_at")
        java_major = marker.get("java_major")
        if (
            not isinstance(manifest, str)
            or not _SHA256_RE.fullmatch(manifest)
            or type(file_count) is not int
            or type(total_bytes) is not int
            or not isinstance(completed_at, str)
            or type(java_major) is not int
        ):
            raise ValidationError("LEC completion marker is invalid", field="lec")
        return LecEntryMetadata(
            lec_key=norm,
            java_major=java_major,
            file_count=file_count,
            total_bytes=total_bytes,
            complete_manifest_sha256=manifest,
            completed_at=completed_at,
        )

    @dataclass(frozen=True)
    class _Payload:
        file_count: int
        total_bytes: int
        complete_manifest_sha256: str

    def _validate_payload(
        self,
        entry: Path,
        parts: LecKeyParts,
        *,
        require_marker: bool,
    ) -> LecStore._Payload:
        trees = ALLOWED_LEC_TREES.get(parts.loader)
        if not trees:
            raise ValidationError("Unsupported loader for LEC", field="lec")
        if entry.is_symlink():
            raise ValidationError("LEC tree must not contain symlinks", field="lec")

        lines: list[str] = []
        file_count = 0
        total_bytes = 0
        for current, dirs, files in os.walk(entry, topdown=True, followlinks=False):
            current_path = Path(current)
            for name in list(dirs) + list(files):
                candidate = current_path / name
                if candidate.is_symlink():
                    raise ValidationError("LEC tree must not contain symlinks", field="lec")
            for name in files:
                file_path = current_path / name
                rel = _relative_to(entry, file_path)
                stat_result = file_path.lstat()
                if not stat.S_ISREG(stat_result.st_mode):
                    raise ValidationError("LEC tree contains a non-regular file", field="lec")
                if stat_result.st_nlink != 1:
                    raise ValidationError("LEC files must not be hardlinked", field="lec")
                if rel == EXPORT_MARKER_NAME:
                    if require_marker:
                        continue
                    raise ValidationError("LEC staging tree must not contain a marker", field="lec")
                if not _allowed_relpath(rel, trees):
                    raise ValidationError("LEC payload boundary violated", field="lec")
                fd = open_safe_path_fd(str(entry), rel, flags=os.O_RDONLY)
                try:
                    digest = _hash_fd(fd)
                finally:
                    os.close(fd)
                lines.append(f"{rel}:{digest}")
                file_count += 1
                total_bytes += stat_result.st_size

        if parts.loader in {"forge", "neoforge", "quilt"}:
            unix_rel = _unix_args_relpath(parts)
            unix_path = entry / unix_rel
            if unix_path.is_symlink() or not unix_path.is_file() or unix_path.stat().st_size <= 0:
                raise ValidationError("LEC entry has no non-empty unix_args.txt", field="lec")

        if file_count == 0:
            raise ValidationError("LEC entry contains no loader payload files", field="lec")

        lines.sort()
        manifest = _sha256_bytes("\n".join(lines).encode("utf-8"))
        return LecStore._Payload(
            file_count=file_count,
            total_bytes=total_bytes,
            complete_manifest_sha256=manifest,
        )

    # ------------------------------------------------------------------
    # Publish
    # ------------------------------------------------------------------

    def create_staging_dir(self, lec_key: str) -> Path:
        norm = validate_canonical_relpath(lec_key)
        parse_lec_key(norm)
        tmp_root = self._layout.lec / ".tmp"
        tmp_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        staging = tmp_root / f"build-{uuid.uuid4().hex}"
        staging.mkdir(mode=0o700)
        return staging

    @contextlib.contextmanager
    def _key_lock(self, lec_key: str):
        digest = hashlib.sha256(lec_key.encode("utf-8")).hexdigest()[:16]
        lock_path = self._layout.locks / f"lec-{digest}.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            if fcntl is not None:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _purge_builder_root(self, staging: Path, parts: LecKeyParts) -> None:
        trees = ALLOWED_LEC_TREES[parts.loader]

        def prune(directory: Path) -> None:
            for child in list(directory.iterdir()):
                rel = _relative_to(staging, child)
                if any(tree == rel or tree.startswith(f"{rel}/") for tree in trees):
                    if child.is_dir() and not child.is_symlink():
                        prune(child)
                    continue
                if any(rel == tree or rel.startswith(f"{tree}/") for tree in trees):
                    if child.is_dir() and not child.is_symlink():
                        prune(child)
                    continue
                _remove_tree(child)

        prune(staging)
        marker = staging / EXPORT_MARKER_NAME
        if marker.exists() or marker.is_symlink():
            _remove_tree(marker)
        for forbidden in FORBIDDEN_LEC_ROOT_FILES:
            target = staging / forbidden
            if target.exists() or target.is_symlink():
                _remove_tree(target)

    def _fsync_tree(self, entry: Path) -> None:
        if os.name != "posix":
            return
        for current, _dirs, files in os.walk(entry, topdown=False, followlinks=False):
            for name in files:
                file_path = Path(current) / name
                fd = os.open(file_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            _fsync_dir(Path(current))

    def _write_marker(
        self,
        entry: Path,
        *,
        lec_key: str,
        java_major: int,
        payload: LecStore._Payload,
        completed_at: datetime,
    ) -> None:
        marker = {
            "completed_at": _iso(completed_at),
            "complete_manifest_sha256": payload.complete_manifest_sha256,
            "file_count": payload.file_count,
            "java_major": int(java_major),
            "lec_key": lec_key,
            "total_bytes": payload.total_bytes,
        }
        data = json.dumps(marker, sort_keys=True, separators=(",", ":")).encode("utf-8")
        fd = open_safe_path_fd(
            str(entry),
            EXPORT_MARKER_NAME,
            flags=os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            mode=0o644,
        )
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        _fsync_dir(entry)

    async def publish_staged_entry(
        self,
        staging_dir: str | Path,
        lec_key: str,
        *,
        java_major: int,
        session: Any | None = None,
        completed_at: datetime | None = None,
    ) -> LecEntryMetadata:
        norm = validate_canonical_relpath(lec_key)
        parts = parse_lec_key(norm)
        timestamp = completed_at or _utc_now()
        # Publication must finish before a cancelled caller removes its staging tree.
        worker = asyncio.create_task(
            asyncio.to_thread(
                self._publish_staged_entry, Path(staging_dir), norm, parts, java_major, timestamp
            )
        )
        try:
            payload = await asyncio.shield(worker)
        except asyncio.CancelledError:
            while not worker.done():
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await asyncio.shield(worker)
            if not worker.cancelled():
                worker.exception()
            raise
        if session is not None:
            await self._upsert_row(
                session,
                lec_key=norm,
                parts=parts,
                java_major=java_major,
                payload=payload,
                last_used_at=timestamp,
            )
        return LecEntryMetadata(
            lec_key=norm,
            java_major=int(java_major),
            file_count=payload.file_count,
            total_bytes=payload.total_bytes,
            complete_manifest_sha256=payload.complete_manifest_sha256,
            completed_at=_iso(timestamp),
        )

    def _publish_staged_entry(
        self, staging: Path, norm: str, parts: LecKeyParts, java_major: int, timestamp: datetime
    ) -> _Payload:
        if staging.is_symlink() or not staging.is_dir():
            raise ValidationError("LEC staging directory is missing", field="lec")
        with self._key_lock(norm):
            self._purge_builder_root(staging, parts)
            payload = self._validate_payload(staging, parts, require_marker=False)
            self._fsync_tree(staging)
            self._write_marker(
                staging,
                lec_key=norm,
                java_major=java_major,
                payload=payload,
                completed_at=timestamp,
            )

            self._layout.lec.mkdir(parents=True, exist_ok=True, mode=0o700)
            target = self._layout.lec / norm
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            displaced: Path | None = None
            if target.exists() or target.is_symlink():
                displaced = self._layout.lec / ".tmp" / f"old-{uuid.uuid4().hex}"
                displaced.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.replace(target, displaced)
            try:
                os.replace(staging, target)
            except BaseException:
                if displaced is not None and not target.exists():
                    with contextlib.suppress(OSError):
                        os.replace(displaced, target)
                raise
            _fsync_dir(target.parent)
            if displaced is not None:
                _remove_tree(displaced)

        return payload

    async def _upsert_row(
        self,
        session: Any,
        *,
        lec_key: str,
        parts: LecKeyParts,
        java_major: int,
        payload: LecStore._Payload,
        last_used_at: datetime,
    ) -> None:
        row = await session.get(LoaderEnvCacheEntryModel, lec_key)
        if row is None:
            row = LoaderEnvCacheEntryModel(
                lec_key=lec_key,
                loader_id=parts.loader,
                mc_version=parts.mc,
                loader_version=parts.version,
                installer_version=parts.installer,
            )
            session.add(row)
        # Legacy SQLAlchemy ``Column`` attributes are typed as ``Column[T]``;
        # cast for ORM writes until the models migrate to ``Mapped[T]``.
        writable = cast(Any, row)
        writable.status = "ready"
        writable.size_bytes = payload.total_bytes
        writable.file_count = payload.file_count
        writable.java_major = int(java_major)
        writable.complete_manifest_sha256 = payload.complete_manifest_sha256
        writable.last_used_at = last_used_at
        writable.updated_at = last_used_at
        await session.flush()

    async def touch_last_used(self, session: Any, lec_key: str) -> None:
        norm = validate_canonical_relpath(lec_key)
        parse_lec_key(norm)
        row = await session.get(LoaderEnvCacheEntryModel, norm)
        if row is None:
            return
        now = _utc_now()
        row.last_used_at = now
        row.updated_at = now
        await session.flush()

    # ------------------------------------------------------------------
    # Attach
    # ------------------------------------------------------------------

    @contextlib.contextmanager
    def _copy_lock(self, st_dev: int):
        lock_path = self._layout.locks / f"copy-{st_dev}.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            if fcntl is not None:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def attach_to_target(
        self,
        lec_key: str,
        target_dir: str | Path,
        *,
        verified: LecEntryMetadata | None = None,
    ) -> int:
        """Attach a published entry; reuse verification from this operation if unchanged."""
        norm = validate_canonical_relpath(lec_key)
        with self._key_lock(norm):
            if verified is None or self._read_entry_metadata(norm) != verified:
                verified = self.verify_entry(norm)
            return self._attach_verified_entry(verified, Path(target_dir))

    def _attach_verified_entry(self, verified: LecEntryMetadata, target: Path) -> int:
        norm = verified.lec_key
        parts = parse_lec_key(norm)
        entry = self._layout.lec / norm
        trees = ALLOWED_LEC_TREES[parts.loader]
        target.mkdir(parents=True, exist_ok=True)

        sources: list[tuple[str, int]] = []
        for tree in trees:
            source = entry / tree
            if source.is_symlink():
                raise ValidationError("LEC tree must not contain symlinks", field="lec")
            if not source.is_dir():
                continue
            for current, _dirs, files in os.walk(source, topdown=True, followlinks=False):
                for name in files:
                    file_path = Path(current) / name
                    if file_path.is_symlink():
                        raise ValidationError("LEC tree must not contain symlinks", field="lec")
                    rel = _relative_to(entry, file_path)
                    sources.append((rel, file_path.lstat().st_size))
        if not sources:
            raise LecMissingError(
                lec_key=norm,
                message=f"LEC missing: '{norm}' does not contain required loader files",
            )

        copied = 0
        st_dev = target.stat().st_dev
        required = verified.total_bytes
        with self._copy_lock(st_dev):
            free = shutil.disk_usage(target).free
            if free < int(required * _COPY_HEADROOM) + 1:
                raise InsufficientStorageError(
                    details={"required_bytes": int(required * _COPY_HEADROOM), "free_bytes": free}
                )
            if parts.loader in {"neoforge", "forge", "quilt"}:
                expected_unix = _unix_args_relpath(parts)
                for base_rel in (
                    "libraries/net/neoforged/neoforge",
                    "libraries/net/minecraftforge/forge",
                    "libraries/org/quiltmc/quilt-loader",
                ):
                    base_dir = target / base_rel
                    if base_dir.is_symlink() or not base_dir.is_dir():
                        continue
                    for child in list(base_dir.iterdir()):
                        if f"{base_rel}/{child.name}/unix_args.txt" != expected_unix:
                            _remove_tree(child)
            for rel, size in sources:
                dest = target / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists() or dest.is_symlink():
                    _remove_tree(dest)
                src_fd = open_safe_path_fd(str(entry), rel, flags=os.O_RDONLY)
                try:
                    dst_fd = open_safe_path_fd(
                        str(target),
                        rel,
                        flags=os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                        mode=0o644,
                        allow_create_parents=True,
                    )
                    try:
                        self._copy_fd(src_fd, dst_fd, size)
                        if os.fstat(dst_fd).st_nlink != 1:
                            raise ValidationError(
                                "Attached LEC files must not be hardlinked", field="lec"
                            )
                    finally:
                        os.close(dst_fd)
                finally:
                    os.close(src_fd)
                copied += 1
        return copied

    @staticmethod
    def _copy_fd(source_fd: int, destination_fd: int, size: int) -> None:
        if fcntl is not None:
            try:
                fcntl.ioctl(destination_fd, 0x40049409, source_fd)
                if os.fstat(destination_fd).st_size == size:
                    return
            except OSError:
                pass
        with contextlib.suppress(OSError):
            os.ftruncate(destination_fd, 0)
        os.lseek(destination_fd, 0, os.SEEK_SET)
        os.lseek(source_fd, 0, os.SEEK_SET)
        remaining = size
        while remaining > 0:
            chunk = os.read(source_fd, min(_CHUNK_SIZE, remaining))
            if not chunk:
                raise OSError(errno.EIO, "unexpected end of source file")
            written = 0
            while written < len(chunk):
                n = os.write(destination_fd, chunk[written:])
                if n <= 0:
                    raise OSError(errno.EIO, "short write")
                written += n
            remaining -= len(chunk)
        if os.fstat(destination_fd).st_size != size:
            raise OSError(errno.EIO, "copied file has the wrong size")

    # ------------------------------------------------------------------
    # Eviction
    # ------------------------------------------------------------------

    def _collect_lockfile_references(self, lockfiles: Iterable[Path]) -> tuple[set[str], set[str]]:
        lec_keys: set[str] = set()
        cas_digests: set[str] = set()
        for path in lockfiles:
            try:
                lockfile = parse_lockfile(path.read_bytes())
            except FileNotFoundError:
                continue
            self._accumulate_refs(lockfile, lec_keys, cas_digests)
        return lec_keys, cas_digests

    @staticmethod
    def _accumulate_refs(lockfile: LockfileV21, lec_keys: set[str], cas_digests: set[str]) -> None:
        if lockfile.lec is not None:
            with contextlib.suppress(Exception):
                parse_lec_key(lockfile.lec.key)
                lec_keys.add(lockfile.lec.key)
        for entry in lockfile.files:
            if _SHA256_RE.match(entry.sha256):
                cas_digests.add(entry.sha256)
        for digest in lockfile.base_overrides.values():
            if _SHA256_RE.match(digest):
                cas_digests.add(digest)

    def _git_lockfiles(self, repo: Path, *, history: bool = False) -> Iterator[bytes]:
        git_dir = repo / "repo.git"
        if not git_dir.is_dir() and not (repo / ".git").is_dir():
            return
        git = ["git", "--git-dir", str(git_dir)] if git_dir.is_dir() else ["git", "-C", str(repo)]
        lockfile = "onx-jars.lock.json"
        command = (
            ["log", "--all", "--full-history", "--format=%H", "--", lockfile]
            if history
            else ["for-each-ref", "--format=%(objectname)", "refs/heads"]
        )
        refs = subprocess.run([*git, *command], check=True, capture_output=True, timeout=30)
        for ref in refs.stdout.decode("ascii").splitlines():
            tree = subprocess.run(
                [*git, "ls-tree", ref, "--", lockfile],
                check=True,
                capture_output=True,
                timeout=15,
            )
            if tree.stdout:
                blob = subprocess.run(
                    [*git, "show", f"{ref}:{lockfile}"],
                    check=True,
                    capture_output=True,
                    timeout=15,
                )
                yield blob.stdout

    def _server_root_lockfiles(self, root: str | Path | None) -> list[Path]:
        if not root:
            return []
        return [
            Path(root) / path for path in ("onx-jars.lock.json", ".onx-manager/onx-jars.lock.json")
        ]

    def _worktree_lockfiles(self, root: str | Path | None) -> list[Path]:
        """Branch worktree lockfiles under ``<root>/.onx/worktrees/``.

        Installing a plugin on a working branch writes its lockfile entry to
        the worktree before any Save & Commit, so until that commit lands the
        worktree lockfile is the only reference to the new CAS blob. GC must
        count it or a purge would delete freshly installed branch jars.
        """
        if not root:
            return []
        base = Path(root) / ".onx" / "worktrees"
        if base.is_symlink() or not base.is_dir():
            return []
        found: list[Path] = []
        for current, dirs, files in os.walk(base, topdown=True, followlinks=False):
            dirs[:] = [
                d for d in dirs if not (Path(current) / d).is_symlink()
            ]
            if "onx-jars.lock.json" in files:
                found.append(Path(current) / "onx-jars.lock.json")
        return found

    def _git_references(
        self, repo: Path, *, history_cas: bool = False
    ) -> tuple[set[str], set[str]]:
        lec_keys: set[str] = set()
        cas_digests: set[str] = set()
        for raw in self._git_lockfiles(repo):
            self._accumulate_refs(parse_lockfile(raw), lec_keys, cas_digests)
        if history_cas:
            history_keys: set[str] = set()
            for raw in self._git_lockfiles(repo, history=True):
                self._accumulate_refs(parse_lockfile(raw), history_keys, cas_digests)
            lec_keys.update(history_keys)
        return lec_keys, cas_digests

    def _live_server_references(
        self,
        server_id: str,
        root: str | None,
        *,
        history_cas: bool = False,
    ) -> tuple[set[str], set[str]]:
        lockfiles = [self._layout.server_meta_dir(server_id) / "onx-jars.lock.json"]
        lockfiles.extend(self._server_root_lockfiles(root))
        lockfiles.extend(self._worktree_lockfiles(root))
        keys, digests = self._collect_lockfile_references(lockfiles)
        git_keys, git_digests = self._git_references(
            self._layout.repo_dir(server_id), history_cas=history_cas
        )
        return keys | git_keys, digests | git_digests

    def loader_users(
        self, servers: Iterable[tuple[str, str, str | None]]
    ) -> dict[str, list[dict[str, str]]]:
        users: dict[str, list[dict[str, str]]] = {}
        for server_id, name, root in servers:
            keys, _digests = self._live_server_references(server_id, root)
            for key in keys:
                users.setdefault(key, []).append({"server_id": server_id, "name": name})
        return users

    def _host_state_subdirs(self) -> tuple[Path, ...]:
        return (
            self._layout.repos,
            self._layout.server_meta,
            self._layout.journal,
            self._layout.class_c_vault,
            self._layout.quarantine,
        )

    def orphaned_host_state_ids(self, live_server_ids: Iterable[str]) -> set[str]:
        live = set(live_server_ids)
        found: set[str] = set()
        for subdir in self._host_state_subdirs():
            if subdir.is_symlink() or not subdir.is_dir():
                continue
            for child in subdir.iterdir():
                if child.name in live:
                    continue
                if _safe_server_child_dir(subdir, child.name) is None:
                    continue
                found.add(child.name)
        return found

    def orphaned_host_state_summary(
        self, live_server_ids: Iterable[str]
    ) -> tuple[int, int, tuple[str, ...]]:
        orphan_ids = sorted(self.orphaned_host_state_ids(live_server_ids))
        total_bytes = 0
        for server_id in orphan_ids:
            for subdir in self._host_state_subdirs():
                child = _safe_server_child_dir(subdir, server_id)
                if child is not None:
                    total_bytes += _tree_bytes(child)
        return len(orphan_ids), total_bytes, tuple(orphan_ids)

    def remove_server_subdir(self, root: Path, server_id: str) -> int:
        """Remove ``<root>/<server_id>`` after strict containment checks."""
        candidate = _safe_server_child_dir(root, server_id)
        if candidate is None:
            return 0
        return _remove_tree_safely(candidate)

    def remove_host_state_server_dirs(self, server_id: str) -> int:
        """Remove a server's per-server host-state directories."""
        freed = 0
        for subdir in self._host_state_subdirs():
            freed += self.remove_server_subdir(subdir, server_id)
        return freed

    def purge_orphaned_host_state(
        self, live_server_ids: Iterable[str]
    ) -> tuple[tuple[str, ...], int]:
        """Remove host-state directories for servers that no longer exist."""
        orphan_ids = sorted(self.orphaned_host_state_ids(live_server_ids))
        freed = 0
        for server_id in orphan_ids:
            freed += self.remove_host_state_server_dirs(server_id)
        return tuple(orphan_ids), freed

    def classify_lec_references(
        self,
        live_servers: Iterable[tuple[str, str, str | None]] = (),
        *,
        live_server_ids: Iterable[str] | None = None,
        extra_live_roots: Iterable[str] = (),
        settings: AppSettings | None = None,
        include_cas: bool = False,
    ) -> LecReferenceClassification:
        """Classify each loader key as in use, orphaned, or unused.

        Live references come from live servers (their metadata lockfile,
        deployed roots, and branch heads). Orphaned references come only
        from per-server host-state directories whose server id is not live.
        """
        live_rows = list(live_servers)
        live_ids: set[str] = {str(sid) for sid, _name, _root in live_rows}
        if live_server_ids is not None:
            live_ids.update(str(sid) for sid in live_server_ids)

        users_by_key: dict[str, list[dict[str, str]]] = {}
        live_cas: set[str] = set()
        for server_id, name, root in live_rows:
            keys, digests = self._live_server_references(server_id, root, history_cas=include_cas)
            live_cas.update(digests)
            for key in keys:
                users_by_key.setdefault(key, []).append({"server_id": server_id, "name": name})

        extra_keys, extra_digests = self._collect_lockfile_references(
            [
                Path(root_path) / path
                for root_path in extra_live_roots
                for path in ("onx-jars.lock.json", ".onx-manager/onx-jars.lock.json")
            ]
        )
        live_cas.update(extra_digests)
        for key in extra_keys:
            users_by_key.setdefault(key, [])

        orphan_by_key: dict[str, set[str]] = {}
        orphan_cas: set[str] = set()

        def _note_orphan(owner_id: str, keys: Iterable[str], digests: Iterable[str]) -> None:
            for key in keys:
                orphan_by_key.setdefault(key, set()).add(owner_id)
            orphan_cas.update(digests)

        server_meta = self._layout.server_meta
        if server_meta.is_dir() and not server_meta.is_symlink():
            for child in sorted(server_meta.iterdir()):
                if child.name in live_ids:
                    continue
                if _safe_server_child_dir(server_meta, child.name) is None:
                    continue
                keys, digests = self._collect_lockfile_references([child / "onx-jars.lock.json"])
                _note_orphan(child.name, keys, digests if include_cas else ())

        repos = self._layout.repos
        if repos.is_dir() and not repos.is_symlink():
            for child in sorted(repos.iterdir()):
                if child.name in live_ids:
                    continue
                if _safe_server_child_dir(repos, child.name) is None:
                    continue
                keys, digests = self._git_references(child, history_cas=include_cas)
                _note_orphan(child.name, keys, digests if include_cas else ())

        tier1_cas: set[str] = set()
        if include_cas:
            active_settings = settings or self._settings or AppSettings()
            from app.modules.backup.infrastructure.tier1_snapshot import collect_tier1_gc_roots

            snapshots = Path(active_settings.backup_storage_path) / "tier1"
            if snapshots.is_dir() and not snapshots.is_symlink():
                for server_dir in sorted(snapshots.iterdir()):
                    if server_dir.is_dir() and not server_dir.is_symlink():
                        tier1_cas.update(collect_tier1_gc_roots(server_dir))

        return LecReferenceClassification(
            live_users_by_key={key: tuple(users) for key, users in users_by_key.items()},
            orphan_server_ids_by_key={
                key: tuple(sorted(ids)) for key, ids in orphan_by_key.items()
            },
            live_cas_digests=frozenset(live_cas),
            orphan_cas_digests=frozenset(orphan_cas),
            tier1_cas_digests=frozenset(tier1_cas),
        )

    classify_references = classify_lec_references

    def _cas_blobs(self) -> Iterator[tuple[Path, os.stat_result]]:
        root = self._layout.cas / "sha256"
        if not root.is_dir() or root.is_symlink():
            return
        for prefix in root.iterdir():
            if prefix.is_symlink() or not prefix.is_dir():
                continue
            for blob in prefix.iterdir():
                if not _SHA256_RE.fullmatch(blob.name) or blob.name[:2] != prefix.name:
                    continue
                try:
                    metadata = blob.lstat()
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(metadata.st_mode):
                    yield blob, metadata

    def cas_blob_count(self) -> int:
        """Count CAS blobs by name only (no per-file stat), for cache fingerprints."""
        root = self._layout.cas / "sha256"
        if not root.is_dir() or root.is_symlink():
            return 0
        count = 0
        try:
            prefixes = list(os.scandir(root))
        except OSError:
            return 0
        for prefix in prefixes:
            try:
                if prefix.is_symlink() or not prefix.is_dir(follow_symlinks=False):
                    continue
                for blob in os.scandir(prefix.path):
                    if _SHA256_RE.fullmatch(blob.name) and blob.name[:2] == prefix.name:
                        count += 1
            except OSError:
                continue
        return count

    def cache_usage(self) -> tuple[int, int, int]:
        loader_bytes = 0
        for _key, entry in self._iter_lec_entry_dirs():
            loader_bytes += _tree_bytes(entry)
        cas_bytes = cas_files = 0
        for _, metadata in self._cas_blobs():
            cas_bytes += metadata.st_size
            cas_files += 1
        return loader_bytes, cas_bytes, cas_files

    def _iter_lec_entry_dirs(self) -> list[tuple[str, Path]]:
        entries: list[tuple[str, Path]] = []
        if not self._layout.lec.is_dir():
            return entries
        for current, dirs, _files in os.walk(self._layout.lec, topdown=True, followlinks=False):
            current_path = Path(current)
            dirs[:] = sorted(
                d
                for d in dirs
                if not (current_path == self._layout.lec and d == ".tmp")
                and not (current_path / d).is_symlink()
            )
            if current_path == self._layout.lec:
                continue
            rel = _relative_to(self._layout.lec, current_path)
            try:
                norm = validate_canonical_relpath(rel)
                parse_lec_key(norm)
            except Exception:
                continue
            entries.append((norm, current_path))
            dirs[:] = []
        return entries

    def _prune_empty_lec_parents(self, removed: Path) -> None:
        parent = removed.parent
        while parent != self._layout.lec and self._layout.lec in parent.parents:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent

    def _collect_all_references(
        self, settings: AppSettings, server_roots: Iterable[str], *, include_cas: bool
    ) -> tuple[set[str], set[str]]:
        classification = self.classify_lec_references(
            (),
            extra_live_roots=list(server_roots),
            settings=settings,
            include_cas=include_cas,
        )
        lec_keys = set(classification.live_lec_keys) | set(classification.orphan_lec_keys)
        cas_digests = (
            set(classification.live_cas_digests)
            | set(classification.orphan_cas_digests)
            | set(classification.tier1_cas_digests)
        )
        # This helper has no live-server rows, so conservatively protect every
        # repository's branch-head lockfiles as well.
        repos = self._layout.repos
        if repos.is_dir() and not repos.is_symlink():
            for child in sorted(repos.iterdir()):
                if _safe_server_child_dir(repos, child.name) is None:
                    continue
                with contextlib.suppress(Exception):
                    git_keys, git_digests = self._git_references(
                        child, history_cas=include_cas
                    )
                    lec_keys.update(git_keys)
                    cas_digests.update(git_digests)
        return lec_keys, cas_digests

    async def gc_unused_caches(
        self,
        *,
        min_age_days: int = DEFAULT_GC_MIN_AGE_DAYS,
        session: Any | None = None,
        now: datetime | None = None,
        settings: AppSettings | None = None,
        scope: Literal["all", "loaders", "modpacks"] = "all",
        lec_key: str | None = None,
        confirm_in_use: bool = False,
        server_roots: Iterable[str] = (),
        live_servers: Iterable[tuple[str, str, str | None]] | None = None,
        live_server_ids: Iterable[str] | None = None,
        purge_orphans: bool = False,
    ) -> CacheGcReport:
        active_settings = settings or self._settings or AppSettings()
        current = now or _utc_now()
        cutoff = current - timedelta(days=min_age_days)
        cas_cutoff = min(cutoff, current - timedelta(days=DEFAULT_GC_MIN_AGE_DAYS))
        live_rows = list(live_servers) if live_servers is not None else []
        live_ids: set[str] = {str(sid) for sid, _name, _root in live_rows}
        if live_server_ids is not None:
            live_ids.update(str(sid) for sid in live_server_ids)
        extra_roots = [str(root) for root in server_roots]

        pruned_orphan_ids: tuple[str, ...] = ()
        orphan_freed = 0
        if purge_orphans:
            pruned_orphan_ids, orphan_freed = await asyncio.to_thread(
                self.purge_orphaned_host_state, live_ids
            )

        classification = await asyncio.to_thread(
            self.classify_lec_references,
            live_rows,
            live_server_ids=live_ids,
            extra_live_roots=extra_roots,
            settings=active_settings,
            include_cas=scope != "loaders",
        )
        live_lec_keys = classification.live_lec_keys
        orphan_lec_keys = classification.orphan_lec_keys - live_lec_keys
        if lec_key is not None:
            parse_lec_key(lec_key)
            if classification.status_for(lec_key) == "in_use" and not confirm_in_use:
                raise ConflictError("This cached loader is still referenced by a server or branch.")

        rows: dict[str, LoaderEnvCacheEntryModel] = {}
        if session is not None:
            result = await session.execute(select(LoaderEnvCacheEntryModel))
            rows = {row.lec_key: row for row in result.scalars().all()}

        pruned_lec: list[str] = []
        freed = orphan_freed
        entries = self._iter_lec_entry_dirs() if scope != "modpacks" else []
        for norm, entry in entries:
            if lec_key is not None and norm != lec_key:
                continue
            if norm in live_lec_keys and not (lec_key == norm and confirm_in_use):
                continue
            if norm in orphan_lec_keys and lec_key != norm and not purge_orphans:
                continue
            row = rows.get(norm)
            last_used: datetime | None = None
            if row is not None:
                raw_last_used = cast(Any, row).last_used_at
                if isinstance(raw_last_used, datetime):
                    last_used = (
                        raw_last_used if raw_last_used.tzinfo else raw_last_used.replace(tzinfo=UTC)
                    )
            if last_used is None:
                marker = entry / EXPORT_MARKER_NAME
                try:
                    stamp = marker.stat().st_mtime
                except OSError:
                    try:
                        stamp = entry.stat().st_mtime
                    except OSError:
                        stamp = current.timestamp()
                last_used = datetime.fromtimestamp(stamp, tz=UTC)
            if lec_key is None and not purge_orphans and last_used > cutoff:
                continue
            with self._key_lock(norm):
                freed += _remove_tree_safely(entry)
                if entry.exists():
                    raise ConflictError("Could not remove all files for this cached loader.")
                self._prune_empty_lec_parents(entry)
            pruned_lec.append(norm)
            if session is not None and row is not None:
                await session.delete(row)
        if session is not None and lec_key is not None and not pruned_lec:
            row = rows.get(lec_key)
            if row is not None and not self.entry_dir(lec_key).exists():
                await session.delete(row)
                pruned_lec.append(lec_key)

        pruned_cas: list[str] = []
        if scope != "loaders":
            protected_cas = set(classification.live_cas_digests) | set(
                classification.tier1_cas_digests
            )
            if not purge_orphans:
                protected_cas.update(classification.orphan_cas_digests)
            for blob, metadata in self._cas_blobs():
                if blob.name in protected_cas or metadata.st_nlink > 1:
                    continue
                if (
                    not purge_orphans
                    and datetime.fromtimestamp(metadata.st_mtime, tz=UTC) > cas_cutoff
                ):
                    continue
                with contextlib.suppress(FileNotFoundError):
                    blob.unlink()
                    freed += metadata.st_size
                    pruned_cas.append(blob.name)

        if session is not None:
            await session.flush()

        return CacheGcReport(
            pruned_lec_keys=tuple(sorted(pruned_lec)),
            pruned_cas_digests=tuple(sorted(pruned_cas)),
            freed_bytes=freed,
            pruned_orphan_server_ids=tuple(sorted(pruned_orphan_ids)),
        )


__all__ = [
    "ALLOWED_LEC_TREES",
    "CacheGcReport",
    "DEFAULT_GC_MIN_AGE_DAYS",
    "EXPORT_MARKER_NAME",
    "FORBIDDEN_LEC_ROOT_FILES",
    "LecEntryMetadata",
    "LecReferenceClassification",
    "LecReferenceInfo",
    "LecStore",
]
