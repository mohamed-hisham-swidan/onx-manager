from __future__ import annotations

import asyncio
import inspect
import logging
import os
import stat
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select

logger = logging.getLogger(__name__)

_ACTIVE_BACKUP_STATUSES = frozenset({"pending", "running", "in_progress", "in-progress"})
_TRANSIENT_SUFFIXES = (".tmp", ".part", ".lock")
_RESTORE_JOURNAL_DIRNAME = ".onx-restore-journals"


@dataclass(frozen=True, slots=True)
class BackupArtifactCleanupResult:
    deleted_files: int = 0
    freed_bytes: int = 0
    skipped_active: bool = False

    @property
    def deleted_count(self) -> int:
        return self.deleted_files

    @property
    def files_deleted(self) -> int:
        return self.deleted_files

    @property
    def bytes_freed(self) -> int:
        return self.freed_bytes


@asynccontextmanager
async def _session_scope(session_or_factory: Any) -> AsyncIterator[Any]:
    if hasattr(session_or_factory, "execute"):
        yield session_or_factory
        return
    if not callable(session_or_factory):
        raise TypeError("session_or_factory must be a session or a session factory")
    produced = session_or_factory()
    if inspect.isawaitable(produced):
        produced = await produced
    if hasattr(produced, "__aenter__"):
        async with produced as session:
            yield session
        return
    if hasattr(produced, "__enter__"):
        with produced as session:
            yield session
        return
    yield produced


async def _execute(session: Any, statement: Any) -> Any:
    result = session.execute(statement)
    if inspect.isawaitable(result):
        result = await result
    return result


def _add_referenced_path(
    candidate: Path,
    root: Path,
    referenced: set[Path],
    referenced_rel: set[str],
) -> None:
    try:
        resolved = candidate.resolve()
    except OSError:
        resolved = candidate.absolute()
    referenced.add(resolved)
    try:
        referenced_rel.add(resolved.relative_to(root).as_posix())
    except ValueError:
        return


def _tail_after_last(parts: tuple[str, ...], segment: str) -> tuple[str, ...] | None:
    for index in range(len(parts) - 1, -1, -1):
        if parts[index] == segment:
            tail = parts[index + 1 :]
            return tail or None
    return None


def _normalize_referenced_paths(
    storage_paths: list[Any],
    backup_ids: list[Any],
    root: Path,
) -> tuple[set[Path], set[str], set[str]]:
    referenced: set[Path] = set()
    referenced_rel: set[str] = set()
    sidecar_tokens: set[str] = set()
    for raw_id in backup_ids:
        if raw_id is not None and str(raw_id).strip():
            sidecar_tokens.add(str(raw_id).strip())
    root_name = root.name
    for raw_value in storage_paths:
        if raw_value is None:
            continue
        text = str(raw_value).strip()
        if not text:
            continue
        normalized = text.replace("\\", "/")
        path = Path(normalized)
        if path.name:
            sidecar_tokens.add(path.name)
        parts = path.parts
        if path.is_absolute():
            _add_referenced_path(path, root, referenced, referenced_rel)
        else:
            _add_referenced_path(root / path, root, referenced, referenced_rel)
            if parts and parts[0] == "backups":
                _add_referenced_path(
                    root.joinpath(*parts[1:]), root, referenced, referenced_rel
                )
        if root_name:
            tail = _tail_after_last(parts, root_name)
            if tail:
                _add_referenced_path(root.joinpath(*tail), root, referenced, referenced_rel)
    return referenced, referenced_rel, sidecar_tokens


def _matches_sidecar_token(segments: list[str], sidecar_tokens: set[str]) -> bool:
    for token in sidecar_tokens:
        if not token:
            continue
        for segment in segments:
            if segment == token:
                return True
            if segment.startswith((f"{token}.", f"{token}-", f"{token}_")):
                return True
            if f".{token}." in segment or segment.endswith(f".{token}"):
                return True
            if len(token) >= 8 and token in segment:
                return True
    return False


def _is_referenced(
    resolved: Path,
    relative_posix: str,
    referenced: set[Path],
    referenced_rel: set[str],
    sidecar_tokens: set[str] | None = None,
) -> bool:
    if resolved in referenced or relative_posix in referenced_rel:
        return True
    if any(parent in referenced for parent in resolved.parents):
        return True
    segments = relative_posix.split("/")
    if any("/".join(segments[:index]) in referenced_rel for index in range(1, len(segments))):
        return True
    return bool(sidecar_tokens) and _matches_sidecar_token(segments, sidecar_tokens or set())


def _sweep_unreferenced_files(
    root: Path,
    referenced: set[Path],
    referenced_rel: set[str],
    sidecar_tokens: set[str] | None = None,
    *,
    grace_seconds: int,
    now_timestamp: float,
) -> BackupArtifactCleanupResult:
    cutoff = now_timestamp - max(0, int(grace_seconds))
    deleted_files = 0
    freed_bytes = 0
    directories: list[Path] = []

    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current = Path(dirpath)
        kept_dirnames: list[str] = []
        for dirname in dirnames:
            if dirname == _RESTORE_JOURNAL_DIRNAME:
                continue
            if (current / dirname).is_symlink():
                continue
            kept_dirnames.append(dirname)
        dirnames[:] = kept_dirnames
        if current != root:
            directories.append(current)

        for filename in filenames:
            candidate = current / filename
            try:
                if candidate.is_symlink():
                    continue
                if filename.lower().endswith(_TRANSIENT_SUFFIXES):
                    continue
                try:
                    info = candidate.lstat()
                except OSError as exc:
                    logger.warning("Could not stat backup artifact %s: %s", candidate, exc)
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                if info.st_mtime > cutoff:
                    continue
                try:
                    resolved = candidate.resolve()
                except OSError as exc:
                    logger.warning("Could not resolve backup artifact %s: %s", candidate, exc)
                    continue
                if not resolved.is_relative_to(root):
                    logger.warning("Skipping backup artifact outside storage root: %s", candidate)
                    continue
                relative_posix = resolved.relative_to(root).as_posix()
                if _is_referenced(
                    resolved, relative_posix, referenced, referenced_rel, sidecar_tokens
                ):
                    continue
                size_bytes = info.st_size
                candidate.unlink()
                deleted_files += 1
                freed_bytes += size_bytes
            except OSError as exc:
                logger.warning(
                    "Could not delete unreferenced backup artifact %s: %s", candidate, exc
                )
                continue

    for directory in sorted(directories, key=lambda p: len(p.parts), reverse=True):
        try:
            if directory.is_symlink():
                continue
            resolved = directory.resolve()
        except OSError:
            continue
        if resolved == root or not resolved.is_relative_to(root):
            continue
        relative_posix = resolved.relative_to(root).as_posix()
        if _RESTORE_JOURNAL_DIRNAME in relative_posix.split("/"):
            continue
        if _is_referenced(
            resolved, relative_posix, referenced, referenced_rel, sidecar_tokens
        ):
            continue
        try:
            directory.rmdir()
        except OSError:
            continue

    return BackupArtifactCleanupResult(deleted_files=deleted_files, freed_bytes=freed_bytes)


async def cleanup_unreferenced_backup_artifacts(
    session_or_factory: Any,
    backup_storage_path: str | Path,
    *,
    grace_seconds: int = 600,
    now: float | None = None,
) -> BackupArtifactCleanupResult:
    """Delete backup files that no backup job references.

    A file referenced by any backup job is always preserved. The sweep is
    skipped entirely while a backup job is pending or running, and files
    modified within ``grace_seconds`` are left untouched.
    """
    if backup_storage_path is None or str(backup_storage_path).strip() == "":
        return BackupArtifactCleanupResult()
    try:
        root = Path(backup_storage_path).expanduser().resolve()
    except OSError as exc:
        logger.warning("Could not resolve backup storage path %s: %s", backup_storage_path, exc)
        return BackupArtifactCleanupResult()
    if not root.is_dir():
        return BackupArtifactCleanupResult()

    from app.modules.backup.infrastructure.models import BackupJobModel

    statement = select(
        BackupJobModel.id, BackupJobModel.storage_path, BackupJobModel.status
    )
    async with _session_scope(session_or_factory) as session:
        result = await _execute(session, statement)
        rows = result.all() if result is not None else []

    backup_ids: list[Any] = []
    storage_paths: list[Any] = []
    has_active_job = False
    for row in rows or []:
        try:
            values = list(row)
        except TypeError:
            continue
        if len(values) >= 3:
            backup_id_value, storage_value, status_value = values[0], values[1], values[2]
        elif len(values) == 2:
            backup_id_value, storage_value, status_value = None, values[0], values[1]
        else:
            continue
        backup_ids.append(backup_id_value)
        storage_paths.append(storage_value)
        if str(status_value or "").strip().lower() in _ACTIVE_BACKUP_STATUSES:
            has_active_job = True

    if has_active_job:
        return BackupArtifactCleanupResult(skipped_active=True)

    referenced, referenced_rel, sidecar_tokens = _normalize_referenced_paths(
        storage_paths, backup_ids, root
    )
    now_timestamp = time.time() if now is None else float(now)
    return await asyncio.to_thread(
        _sweep_unreferenced_files,
        root,
        referenced,
        referenced_rel,
        sidecar_tokens,
        grace_seconds=grace_seconds,
        now_timestamp=now_timestamp,
    )
