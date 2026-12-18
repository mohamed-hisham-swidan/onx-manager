"""Refresh staging, carry, swap, health gate, and triad rollback.

This module is the foundation of the seven-step live refresh:

* an upfront total free-space preflight (``1.10x`` headroom) that runs before
  the server is stopped;
* mountpoint and same-device preflight (``M-5`` / ``D-P25-5``);
* a fail-closed Git worktree lock guard (``D-P25-10``);
* complement carry: everything the A/B/D export manifest does not own is moved
  from the old live tree into the staged export (``C-1``);
* a thread-shielded, journaled ``swap_directories(..., keep_previous=True)``
  whose worker thread is always joined before cleanup (``H-6``);
* previous-tree retention policy parsing and journaled cleanup
  (``D-P25-11``);
* the 4-step Boot Check, automatic triad rollback (Class A+B fast rename or
  re-export, Class C snapshot restore, Class E backup restore), the
  ``LiveRefreshService`` seven-step refresh, and explicit confirm/unpin.

Lock order is fixed: ``ServerLifecycleLeaseManager`` first, then
``RepoLeaseManager``. The service layer enforces it; the rollback service
assumes the caller already serializes the server.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import inspect
import json
import logging
import math
import os
import re
import shutil
import subprocess
import uuid
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
)
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Protocol, cast

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.exceptions import (
    ConflictError,
    FencingTokenMismatchError,
    InfrastructureError,
    InsufficientStorageError,
    MCSError,
    NotFoundError,
    RefreshRecoveryRequiredError,
    ServerModeVersioningDisabledError,
    ValidationError,
)
from app.core.host_state import HostStateLayout, validate_server_segment
from app.modules.activity.infrastructure.models import ServerActivityLogModel
from app.modules.backup.domain.aggregate import BackupAdmissionError, VerifiedBackupReceipt
from app.modules.plugin.application.commands.reconcile_plugins import reconcile_server_plugins
from app.modules.versioning.application.edit_preview import EditSelection, preview_server_edit
from app.modules.versioning.application.refresh_recovery import (
    RefreshStartupReconciler,
)
from app.modules.versioning.application.repo_lease import (
    RepoLeaseManager,
    RepoLeaseToken,
)
from app.modules.versioning.domain.lockfile import LockfileV21
from app.modules.versioning.domain.runtime_liveness import (
    RuntimeLiveness,
    RuntimeLivenessUnknownError,
    RuntimeState,
)
from app.modules.versioning.infrastructure.class_c_snapshot import ClassCSnapshotService
from app.modules.versioning.infrastructure.directory_swap import (
    TREE_IDENTITY_MARKER_NAME,
    DirectorySwapJournal,
    SwapResult,
    swap_directories,
)
from app.modules.versioning.infrastructure.models import RefreshJournalModel
from app.modules.versioning.infrastructure.refresh_journal import (
    TERMINAL_PHASES,
    RefreshJournalRecord,
    RefreshJournalRepository,
    _record_from_values,
    _values_from_model,
)

DEFAULT_SPACE_HEADROOM = 1.10
STAGING_SUFFIX = ".staging"
PREVIOUS_SUFFIX = ".prev"
ROLLBACK_SUFFIX = ".rollback"
ROLLBACK_SOURCE_SUFFIX = ".rollback-prev"
SWAP_JOURNAL_FILENAME = "swap.json"
ROLLBACK_SWAP_JOURNAL_FILENAME = "swap-rollback.json"
SESSION_LOCK_FILENAME = "session.lock"

logger = logging.getLogger(__name__)

RETENTION_UNTIL_HEALTH_GATE = "until_health_gate"
RETENTION_UNTIL_CONFIRM = "until_confirm"

STEP_PROCESS_ALIVE = "process_alive"
STEP_BOOT_LOG = "boot_log"
STEP_READINESS = "readiness"
STEP_STABILITY = "stability"

CRASH_PATTERNS = (
    "exception in server tick loop",
    "encountered an unexpected exception",
    "failed to start the minecraft server",
    "could not find or load main class",
    "unsupportedclassversionerror",
    "outofmemoryerror",
    "java.lang.noclassdeffounderror",
    "address already in use",
)

_HOURS_RE = re.compile(r"\A([0-9]{1,3})h?\Z")


# ----------------------------------------------------------------------
# Path helpers
# ----------------------------------------------------------------------


def _absolute_path(raw: str | os.PathLike[str], field: str) -> Path:
    try:
        text = os.fspath(raw)
    except TypeError as exc:
        raise ValidationError(f"{field} must be a filesystem path", field=field) from exc
    if not isinstance(text, str) or not text:
        raise ValidationError(f"{field} must be a non-empty path", field=field)
    if not os.path.isabs(text):
        raise ValidationError(f"{field} must be an absolute path", field=field)
    return Path(os.path.abspath(text))


def _existing_plain_directory(raw: str | os.PathLike[str], field: str) -> Path:
    path = _absolute_path(raw, field)
    if path.is_symlink():
        raise ValidationError(f"{field} must not be a symlink", field=field)
    if not path.is_dir():
        raise ValidationError(f"{field} must be an existing directory", field=field)
    if os.path.realpath(path) != str(path):
        raise ValidationError(f"{field} must not contain a symlinked component", field=field)
    return path


def _st_dev(path: Path) -> int:
    return int(os.stat(path).st_dev)


def _require_posix_live_refresh() -> None:
    if os.name != "posix":
        raise ServerModeVersioningDisabledError(
            "Live refresh is only supported on POSIX hosts in this release"
        )


def _free_bytes(path: Path) -> int:
    return int(shutil.disk_usage(path).free)


def previous_tree_path(live_dir: str | os.PathLike[str]) -> Path:
    """Return the sibling ``.prev`` path that a fallback swap retains."""
    live = _absolute_path(live_dir, "live_dir")
    return live.with_name(live.name + PREVIOUS_SUFFIX)


# ----------------------------------------------------------------------
# Disk-full policy
# ----------------------------------------------------------------------


def _non_negative_int(value: object, field: str) -> int:
    if type(value) is not int or value < 0:
        raise ValidationError(f"{field} must be a non-negative integer", field=field)
    return value


def required_free_bytes(
    total_bytes: int,
    *,
    headroom: float = DEFAULT_SPACE_HEADROOM,
) -> int:
    """Return ``ceil(total_bytes * headroom)`` after validating the inputs."""
    total = _non_negative_int(total_bytes, "total_bytes")
    if not isinstance(headroom, (int, float)) or isinstance(headroom, bool):
        raise ValidationError("headroom must be a number", field="headroom")
    if float(headroom) < 1.0:
        raise ValidationError("headroom must be at least 1.0", field="headroom")
    return int(math.ceil(total * float(headroom)))


def check_refresh_free_space(
    live_dir: str | os.PathLike[str],
    *,
    export_bytes: int,
    backup_bytes: int = 0,
    class_c_snapshot_bytes: int = 0,
    retained_prev_tree_bytes: int = 0,
    rollback_headroom: int = 0,
    host_state_dir: str | os.PathLike[str] | None = None,
    headroom: float = DEFAULT_SPACE_HEADROOM,
) -> int:
    """Fail with HTTP 507 unless the refresh has its full ``1.10x`` budget.

    The live filesystem must hold the export, backup estimate, Class-C
    snapshot, retained previous tree, and rollback headroom with 10% slack. If
    ``host_state_dir`` lives on a different device it must separately hold the
    backup plus Class-C snapshot bytes.
    """
    live = _existing_plain_directory(live_dir, "live_dir")
    total = (
        _non_negative_int(export_bytes, "export_bytes")
        + _non_negative_int(backup_bytes, "backup_bytes")
        + _non_negative_int(class_c_snapshot_bytes, "class_c_snapshot_bytes")
        + _non_negative_int(retained_prev_tree_bytes, "retained_prev_tree_bytes")
        + _non_negative_int(rollback_headroom, "rollback_headroom")
    )
    required = required_free_bytes(total, headroom=headroom)
    parent = live.parent
    free = _free_bytes(parent)
    if free < required:
        raise InsufficientStorageError(
            details={
                "path": str(parent),
                "required_bytes": required,
                "free_bytes": free,
            }
        )

    if host_state_dir is not None:
        host_state = _existing_plain_directory(host_state_dir, "host_state_dir")
        if _st_dev(host_state) != _st_dev(parent):
            host_required = required_free_bytes(
                _non_negative_int(backup_bytes, "backup_bytes")
                + _non_negative_int(class_c_snapshot_bytes, "class_c_snapshot_bytes"),
                headroom=headroom,
            )
            host_free = _free_bytes(host_state)
            if host_free < host_required:
                raise InsufficientStorageError(
                    details={
                        "path": str(host_state),
                        "required_bytes": host_required,
                        "free_bytes": host_free,
                    }
                )
    return required


@contextlib.contextmanager
def staging_enospc_guard(
    staging_dir: str | os.PathLike[str],
    *,
    live_dir: str | os.PathLike[str] | None = None,
) -> Iterator[None]:
    """Remove a partially built staging tree on ``ENOSPC`` and raise HTTP 507.

    The live tree is never removed: staging must be a sibling, not the live
    path, and may not contain or be contained by it.
    """
    staging = _absolute_path(staging_dir, "staging_dir")
    if live_dir is not None:
        live = _absolute_path(live_dir, "live_dir")
        if staging == live:
            raise ValidationError("staging_dir and live_dir must differ", field="staging_dir")
        try:
            common = os.path.commonpath([str(staging), str(live)])
        except ValueError as exc:
            raise ValidationError(
                "staging_dir and live_dir are not comparable", field="staging_dir"
            ) from exc
        if common in (str(staging), str(live)):
            raise ValidationError(
                "staging_dir and live_dir must not contain each other",
                field="staging_dir",
            )
    try:
        yield
    except OSError as exc:
        if exc.errno != errno.ENOSPC:
            raise
        shutil.rmtree(staging, ignore_errors=True)
        raise InsufficientStorageError(details={"path": str(staging)}) from exc


# ----------------------------------------------------------------------
# Mountpoint / device and worktree guards
# ----------------------------------------------------------------------


def check_swap_preconditions(
    live_dir: str | os.PathLike[str],
    staging_dir: str | os.PathLike[str],
) -> None:
    """Reject a mountpoint live tree and cross-device staging before stopping."""
    live = _existing_plain_directory(live_dir, "live_dir")
    staging = _absolute_path(staging_dir, "staging_dir")
    if os.path.ismount(live):
        raise ConflictError(f"Refusing to refresh: live directory is a mountpoint: {live}")
    parent = staging.parent
    if parent.is_symlink() or not parent.is_dir():
        raise ValidationError(
            "staging_dir parent must be an existing plain directory",
            field="staging_dir",
        )
    if os.path.realpath(parent) != str(parent):
        raise ValidationError(
            "staging_dir parent must not contain a symlinked component",
            field="staging_dir",
        )
    if os.path.lexists(staging) and (staging.is_symlink() or not staging.is_dir()):
        raise ValidationError(
            "staging_dir must be a plain directory when it exists",
            field="staging_dir",
        )
    staging_device_source = staging if os.path.lexists(staging) else parent
    if _st_dev(live) != _st_dev(staging_device_source):
        raise ValidationError(
            "live_dir and staging_dir must share one filesystem",
            field="staging_dir",
            details={"live": str(live), "staging": str(staging)},
        )


def _worktree_gitdir(worktree: Path) -> Path | None:
    gitfile = worktree / ".git"
    if gitfile.is_symlink() or not gitfile.is_file():
        return None
    try:
        first_line = gitfile.read_text(encoding="utf-8").splitlines()[0]
    except (OSError, UnicodeDecodeError, IndexError):
        return None
    prefix = "gitdir:"
    if not first_line.startswith(prefix):
        return None
    raw = first_line[len(prefix) :].strip()
    if not raw:
        return None
    target = Path(raw)
    if not target.is_absolute():
        target = worktree / target
    return Path(os.path.abspath(target))


def _has_locked_marker(directory: Path) -> bool:
    marker = directory / "locked"
    return os.path.lexists(marker) and not marker.is_symlink()


def _read_locked_reason(directory: Path) -> str | None:
    if not _has_locked_marker(directory):
        return None
    marker = directory / "locked"
    try:
        return marker.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def check_worktree_locks(
    live_dir: str | os.PathLike[str],
    *,
    repo_git_dir: str | os.PathLike[str] | None = None,
) -> None:
    """Fail closed when any linked Git worktree is locked (HTTP 409).

    Both the linked worktree's own ``locked`` marker and the marker inside its
    gitdir (where ``git worktree lock`` writes it) are inspected. When the
    repository location is known, ``<repo_git>/worktrees/*/locked`` is checked
    directly as well.
    """
    live = _absolute_path(live_dir, "live_dir")
    locked_reasons: dict[str, str] = {}

    def _record_lock(name: str, reason: str | None) -> None:
        if reason is None:
            return
        if name not in locked_reasons or (not locked_reasons[name] and reason):
            locked_reasons[name] = reason

    worktrees_root = live / ".onx" / "worktrees"
    if worktrees_root.is_dir() and not worktrees_root.is_symlink():
        for entry in sorted(os.scandir(worktrees_root), key=lambda item: item.name):
            if not entry.is_dir(follow_symlinks=False):
                continue
            worktree = Path(entry.path)
            _record_lock(entry.name, _read_locked_reason(worktree))
            gitdir = _worktree_gitdir(worktree)
            if gitdir is not None:
                _record_lock(entry.name, _read_locked_reason(gitdir))

    candidates: list[Path] = []
    if repo_git_dir is not None:
        candidates.append(_absolute_path(repo_git_dir, "repo_git_dir"))
    legacy = live / ".onx" / "repo.git"
    if legacy not in candidates:
        candidates.append(legacy)
    for candidate in candidates:
        worktree_meta = candidate / "worktrees"
        if not worktree_meta.is_dir() or worktree_meta.is_symlink():
            continue
        for entry in sorted(os.scandir(worktree_meta), key=lambda item: item.name):
            if entry.is_dir(follow_symlinks=False):
                _record_lock(entry.name, _read_locked_reason(Path(entry.path)))

    if locked_reasons:
        runtime_locked = sorted(
            name for name, reason in locked_reasons.items() if reason.startswith("runtime:")
        )
        other_locked = sorted(
            name for name, reason in locked_reasons.items() if not reason.startswith("runtime:")
        )
        if runtime_locked and not other_locked:
            raise ConflictError(
                "Stop running branch sandbox(es) before updating main: "
                + ", ".join(runtime_locked)
            )
        if runtime_locked and other_locked:
            raise ConflictError(
                "Stop running branch sandbox(es) ("
                + ", ".join(runtime_locked)
                + ") and unlock Git worktree(s) ("
                + ", ".join(other_locked)
                + ") before updating main"
            )
        raise ConflictError(
            "A locked Git worktree blocks refresh; unlock it first: "
            + ", ".join(other_locked)
        )


# ----------------------------------------------------------------------
# Retention policy
# ----------------------------------------------------------------------


def parse_retention_policy(raw: str | int) -> tuple[str, timedelta | None]:
    """Validate a previous-tree retention policy.

    Accepts ``"until_health_gate"``, ``"until_confirm"``, or bounded
    hours ``1..168`` in either integer or ``"<N>h"`` form. Returns the
    normalized policy and, for hour policies, its retention window.
    """
    if isinstance(raw, bool):
        raise ValidationError(
            "retention_policy must be a name or an hour count", field="retention_policy"
        )
    hours: int | None = None
    if isinstance(raw, int):
        hours = raw
    elif isinstance(raw, str):
        text = raw.strip().lower()
        if text == RETENTION_UNTIL_HEALTH_GATE:
            return RETENTION_UNTIL_HEALTH_GATE, None
        if text == RETENTION_UNTIL_CONFIRM:
            return RETENTION_UNTIL_CONFIRM, None
        match = _HOURS_RE.match(text)
        if match is None:
            raise ValidationError(
                "retention_policy must be 'until_health_gate', 'until_confirm', or 1..168 hours",
                field="retention_policy",
                details={"value": str(raw)[:64]},
            )
        hours = int(match.group(1))
    else:
        raise ValidationError(
            "retention_policy must be a string or an integer",
            field="retention_policy",
        )
    if hours < 1 or hours > 168:
        raise ValidationError(
            "retention hours must be between 1 and 168",
            field="retention_policy",
            details={"hours": hours},
        )
    return f"{hours}h", timedelta(hours=hours)


# ----------------------------------------------------------------------
# Complement carry
# ----------------------------------------------------------------------


def _validate_relative_entry(relpath: str) -> str:
    from app.core.allowlist import validate_canonical_relpath

    try:
        return validate_canonical_relpath(relpath)
    except ValueError as exc:
        raise ValidationError(
            "Carried entry is not a canonical relative path",
            field="carried_entries",
            details={"relpath": relpath[:128]},
        ) from exc


def discover_complement_entries(
    live_dir: str | os.PathLike[str],
    staging_dir: str | os.PathLike[str],
    *,
    superseded_paths: Iterable[str] = (),
) -> list[str]:
    """Return live entries that the staged export does not own.

    A directory owned by the export is descended into so its unowned children
    are carried; an unowned directory is carried whole and not descended.
    Entries in ``superseded_paths`` (e.g. replaced plugins, old root server JAR,
    or stale loader caches) are omitted so they remain in ``.prev`` instead of
    contaminating the upgraded tree. Symlinks are rejected (fail closed).
    """
    live = _existing_plain_directory(live_dir, "live_dir")
    staging = _existing_plain_directory(staging_dir, "staging_dir")
    superseded = frozenset(_validate_relative_entry(p) for p in superseded_paths if p)
    blocked_parents = {
        parent.as_posix() for path in superseded for parent in Path(path).parents
    }

    carried: list[str] = []
    for dirpath, dirnames, filenames in os.walk(live, topdown=True, followlinks=False):
        dirnames.sort()
        filenames.sort()
        directory = Path(dirpath)
        for name in list(dirnames):
            candidate = directory / name
            if candidate.is_symlink():
                raise ValidationError(
                    "Live tree contains a symlink that cannot be carried",
                    field="live_dir",
                    details={"relpath": candidate.relative_to(live).as_posix()[:128]},
                )
            relpath = candidate.relative_to(live).as_posix()
            if relpath in superseded:
                dirnames.remove(name)
                continue
            if relpath not in blocked_parents and not os.path.lexists(staging / relpath):
                carried.append(relpath)
                dirnames.remove(name)
        for name in filenames:
            candidate = directory / name
            if candidate.is_symlink() or not candidate.is_file():
                raise ValidationError(
                    "Live tree contains a non-regular entry that cannot be carried",
                    field="live_dir",
                    details={"relpath": candidate.relative_to(live).as_posix()[:128]},
                )
            relpath = candidate.relative_to(live).as_posix()
            if relpath in superseded or relpath == TREE_IDENTITY_MARKER_NAME:
                continue
            if not os.path.lexists(staging / relpath):
                carried.append(relpath)
    return sorted(carried)


def _compute_upgrade_superseded_paths(
    live: Path,
    staging: Path,
    request: LiveRefreshRequest,
) -> set[str]:
    """Identify legacy files/caches in ``live`` that must NOT be carried over on upgrade."""
    superseded: set[str] = set()
    deployed = request.deployed_lockfile
    target = request.target_lockfile

    if deployed is not None and target is not None:
        target_paths = {f.path for f in target.files}
        for old_file in deployed.files:
            if old_file.path not in target_paths:
                superseded.add(old_file.path)
        target_overrides = {p.casefold() for p in target.base_overrides}
        for old_override in deployed.base_overrides:
            if (
                old_override.casefold() not in target_overrides
                and old_override.casefold() != "server.properties"
            ):
                superseded.add(old_override)

    if not request.is_full_upgrade:
        return superseded

    staging_has_server_jar = (staging / "server.jar").exists()
    loader_changed_or_upgrading = (
        target is not None
        and (
            deployed is None
            or deployed.mc != target.mc
            or deployed.loader.id != target.loader.id
            or deployed.loader.version != target.loader.version
            or target.lec is not None
        )
    )
    if staging_has_server_jar or loader_changed_or_upgrading:
        with contextlib.suppress(OSError):
            for entry in os.scandir(live):
                if entry.name.lower().endswith(".jar") and not entry.is_dir(follow_symlinks=False):
                    superseded.add(entry.name)

    if loader_changed_or_upgrading:
        for cache_rel in (
            "cache",
            "versions",
            "libraries",
            ".fabric",
            "plugins/.paper-remapped",
        ):
            superseded.add(cache_rel)

    return superseded


def _move_entry(source: Path, target: Path) -> None:
    if os.path.lexists(target):
        raise ConflictError(f"Carry target already exists in staging: {target}")
    os.rename(source, target)


def restore_carried_entries(
    live_dir: str | os.PathLike[str],
    staging_dir: str | os.PathLike[str],
    entries: Iterable[str],
) -> list[str]:
    """Move carried entries from staging back into the live tree (inverse carry).

    Missing sources are skipped so the inverse is safe after a partial failure.
    An existing live target fails closed rather than overwriting live data.
    """
    live = _existing_plain_directory(live_dir, "live_dir")
    staging = _existing_plain_directory(staging_dir, "staging_dir")
    restored: list[str] = []
    for raw in reversed(list(entries)):
        relpath = _validate_relative_entry(raw)
        source = staging / relpath
        target = live / relpath
        if not os.path.lexists(source):
            continue
        if os.path.lexists(target):
            raise ConflictError(f"Cannot restore carried entry '{relpath}' over existing live data")
        os.rename(source, target)
        restored.append(relpath)
    return sorted(restored)


def carry_complement_entries(
    live_dir: str | os.PathLike[str],
    staging_dir: str | os.PathLike[str],
    entries: Iterable[str] | None = None,
) -> list[str]:
    """Move every non-export-owned live entry into staging, atomically per entry.

    ``entries`` may be a pre-persisted carry plan; when omitted the complement
    is discovered here. On any failure the already-moved entries are returned
    to live before the error propagates; ``ENOSPC`` becomes
    :class:`InsufficientStorageError`.
    """
    live = _existing_plain_directory(live_dir, "live_dir")
    staging = _existing_plain_directory(staging_dir, "staging_dir")
    if entries is None:
        entries = discover_complement_entries(live, staging)
    else:
        entries = sorted(_validate_relative_entry(raw) for raw in entries)
    moved: list[str] = []
    try:
        for relpath in entries:
            _move_entry(live / relpath, staging / relpath)
            moved.append(relpath)
    except OSError as exc:
        with contextlib.suppress(Exception):
            restore_carried_entries(live, staging, moved)
        if exc.errno == errno.ENOSPC:
            raise InsufficientStorageError(details={"path": str(staging)}) from exc
        raise
    except BaseException:
        with contextlib.suppress(Exception):
            restore_carried_entries(live, staging, moved)
        raise
    return entries


def assert_carried_entries_present(
    live_dir: str | os.PathLike[str],
    entries: Iterable[str],
) -> None:
    """Assert that every journaled carried entry exists in the new live tree."""
    live = _existing_plain_directory(live_dir, "live_dir")
    missing = [
        relpath
        for relpath in (_validate_relative_entry(raw) for raw in entries)
        if not os.path.lexists(live / relpath)
    ]
    if missing:
        raise ValidationError(
            "Carried entries are missing after the swap",
            field="carried_entries",
            details={"missing": sorted(missing)[:16]},
        )


# ----------------------------------------------------------------------
# Thread-shielded execution
# ----------------------------------------------------------------------


async def run_thread_shielded[T](target: Callable[[], T]) -> T:
    """Run ``target`` in an OS thread and always join it before returning.

    The await is shielded so task cancellation cannot strand the worker: the
    cancellation is re-raised only after the worker thread has finished (H-6).
    """
    return await _finish_before_cancelling(asyncio.to_thread(target))


async def _finish_before_cancelling[T](work: Awaitable[T]) -> T:
    """Keep leases and compensation ordered after a non-interruptible mutation."""
    worker = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        while not worker.done():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(worker)
        if not worker.cancelled():
            worker.exception()
        raise


# ----------------------------------------------------------------------
# Orchestrator
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class CarrySwapResult:
    """Outcome of a journaled complement carry plus previous-retaining swap."""

    journal: RefreshJournalRecord
    swap: SwapResult
    carried_entries: tuple[str, ...]


class RefreshOrchestrator:
    """Preflight, carry, swap, and previous-tree retention for one host state."""

    def __init__(
        self,
        layout: HostStateLayout,
        *,
        repository: RefreshJournalRepository | None = None,
        servers_data_dir: str | os.PathLike[str] | None = None,
        live_root: str | os.PathLike[str] | None = None,
    ) -> None:
        self._layout = layout
        self._repository = repository or RefreshJournalRepository(layout)
        self._path_guard = RefreshStartupReconciler(
            layout,
            repository=self._repository,
            servers_data_dir=servers_data_dir,
            live_root=live_root,
        )

    @property
    def repository(self) -> RefreshJournalRepository:
        return self._repository

    # ------------------------------------------------------------------
    # Preflight (before the server is stopped)
    # ------------------------------------------------------------------

    def preflight(
        self,
        server_id: str,
        *,
        live_dir: str | os.PathLike[str],
        staging_dir: str | os.PathLike[str],
        export_bytes: int,
        backup_bytes: int = 0,
        class_c_snapshot_bytes: int = 0,
        retained_prev_tree_bytes: int = 0,
        rollback_headroom: int = 0,
    ) -> int:
        """Run the mountpoint, locked-worktree, and total free-space preflight."""
        segment = validate_server_segment(server_id)
        live = _existing_plain_directory(live_dir, "live_dir")
        staging = _absolute_path(staging_dir, "staging_dir")
        check_swap_preconditions(live, staging)
        check_worktree_locks(
            live,
            repo_git_dir=self._layout.repo_dir(segment) / "repo.git",
        )
        return check_refresh_free_space(
            live,
            export_bytes=export_bytes,
            backup_bytes=backup_bytes,
            class_c_snapshot_bytes=class_c_snapshot_bytes,
            retained_prev_tree_bytes=retained_prev_tree_bytes,
            rollback_headroom=rollback_headroom,
            host_state_dir=self._layout.root,
        )

    # ------------------------------------------------------------------
    # Previous-tree retention (before a new refresh starts)
    # ------------------------------------------------------------------

    async def prepare_prior_previous_tree(
        self,
        server_id: str,
        *,
        retention_policy: str | int = "24h",
        clean: bool = True,
        confirm_completed_until_confirm: bool = False,
    ) -> tuple[str, ...]:
        """Refuse an unconfirmed ``until_confirm`` tree, else clean prior ``.prev``.

        Returns the removed previous-tree paths. A retained tree from a prior
        ``until_confirm`` refresh blocks the next refresh with HTTP 409 until
        the journal reaches ``UPGRADE_CONFIRMED``. When
        ``confirm_completed_until_confirm`` is set (a new intentional refresh
        that has already taken its own fresh backup), a prior ``COMPLETED``
        tree is confirmed and cleaned instead of blocking.
        """
        segment = validate_server_segment(server_id)
        requested, _ = parse_retention_policy(retention_policy)
        retained = [
            record
            for record in await self._repository.list_retained_previous_trees()
            if record.server_id == segment
        ]
        # Orphaned ROLLING_BACK / ROLLED_BACK / FAILED journals (e.g. a prior
        # refresh whose rollback failed mid-flight after RCON disconnect), as well
        # as any until_confirm journal whose retained tree no longer exists on
        # disk or whose linked ServerUpgradeModel is already terminal, must never
        # permanently deadlock future refreshes.
        orphan_cleanup_ids: set[str] = set()
        auto_confirm_ids: set[str] = set()
        for record in retained:
            if record.phase in ("ROLLING_BACK", "ROLLED_BACK", "FAILED", "FAILED_CLEAN"):
                orphan_cleanup_ids.add(record.journal_id)
                if not record.terminal:
                    await self._repository.transition(
                        record.journal_id,
                        fencing_token=record.fencing_token,
                        phase="FAILED_CLEAN",
                        error=record.error or "Orphaned rollback finalized before new refresh",
                    )
                continue

            if (
                record.retention_policy == RETENTION_UNTIL_CONFIRM
                and record.phase != "UPGRADE_CONFIRMED"
            ):
                candidate = (
                    record.staging_path if record.used_exchange else record.previous_path
                )
                tree_missing = not candidate
                if candidate:
                    try:
                        checked = self._path_guard.validate_swap_path(
                            record.server_id,
                            candidate,
                            field="previous_path",
                            live_root=getattr(record, "live_path", None),
                        )
                        if not os.path.lexists(checked):
                            tree_missing = True
                    except ValidationError:
                        tree_missing = False
                if tree_missing:
                    orphan_cleanup_ids.add(record.journal_id)
                    if not record.terminal:
                        with contextlib.suppress(Exception):
                            await self._repository.transition(
                                record.journal_id,
                                fencing_token=record.fencing_token,
                                phase="FAILED_CLEAN",
                                error=record.error
                                or "Retained previous tree missing on disk",
                            )
                    continue

                if await self._journal_linked_upgrade_is_terminal(record.journal_id):
                    orphan_cleanup_ids.add(record.journal_id)
                    continue

                if confirm_completed_until_confirm and record.phase == "COMPLETED":
                    auto_confirm_ids.add(record.journal_id)
                    continue

        for record in retained:
            if record.journal_id in orphan_cleanup_ids or record.journal_id in auto_confirm_ids:
                continue
            if (
                record.retention_policy == RETENTION_UNTIL_CONFIRM
                and record.phase != "UPGRADE_CONFIRMED"
            ):
                raise ConflictError(
                    "A previous update snapshot is still awaiting confirmation. "
                    "Confirm the previous update, then try again."
                )

        # A non-terminal journal still owns its previous tree as the operator's
        # rollback artifact. Deleting it here (then failing on the one-active
        # journal index) would degrade rollback to a re-export that may not even
        # be possible (F1).
        for record in retained:
            if record.journal_id in orphan_cleanup_ids or record.journal_id in auto_confirm_ids:
                continue
            if not record.terminal:
                raise ConflictError(
                    "A previous update is still being resolved. "
                    "Roll back or confirm it, then try again."
                )

        if not clean:
            return ()
        removed: list[str] = []
        for record in retained:
            candidate = record.staging_path if record.used_exchange else record.previous_path
            if candidate:
                path = self._path_guard.validate_swap_path(
                    record.server_id,
                    candidate,
                    field="previous_path",
                    live_root=getattr(record, "live_path", None),
                )
                if os.path.lexists(path):
                    if path.is_symlink() or not path.is_dir():
                        raise ValidationError(
                            "Retained previous tree is not a plain directory",
                            field="previous_path",
                            details={"path": str(path)[:256]},
                        )
                    await run_thread_shielded(partial(shutil.rmtree, path))
                    removed.append(str(path))
            await self._repository.mark_previous_tree_cleaned(record.journal_id)
            if record.journal_id in auto_confirm_ids:
                mark_confirmed = getattr(self._repository, "mark_upgrade_confirmed", None)
                if callable(mark_confirmed):
                    with contextlib.suppress(Exception):
                        await mark_confirmed(
                            record.journal_id, fencing_token=record.fencing_token
                        )
                await self._mark_linked_upgrades_confirmed(record.journal_id)
        return tuple(sorted(removed))

    async def _journal_linked_upgrade_is_terminal(self, journal_id: str) -> bool:
        """Return True if a ServerUpgradeModel explicitly linked to ``journal_id`` is terminal."""
        session_factory = getattr(self._repository, "_session_factory", None)
        if session_factory is None:
            return False
        try:
            from sqlalchemy import text

            async with session_factory() as session:
                res = await session.execute(
                    text("SELECT status FROM server_upgrades WHERE journal_id = :jid"),
                    {"jid": journal_id},
                )
                statuses = [str(row[0]) for row in res.fetchall() if row and row[0]]
                return bool(statuses) and all(
                    s in ("confirmed", "rolled_back", "failed") for s in statuses
                )
        except Exception:
            return False

    async def _mark_linked_upgrades_confirmed(self, journal_id: str) -> None:
        """Mark any upgrade row linked to ``journal_id`` as confirmed (best effort)."""
        session_factory = getattr(self._repository, "_session_factory", None)
        if session_factory is None:
            return
        try:
            from sqlalchemy import text

            async with session_factory() as session:
                await session.execute(
                    text(
                        "UPDATE server_upgrades SET status = 'confirmed', "
                        "pinned_until_confirm = 0, confirmed_at = :now "
                        "WHERE journal_id = :jid AND status = 'active_pinned'"
                    ),
                    {"jid": journal_id, "now": datetime.now(UTC)},
                )
                await session.commit()
        except Exception:  # noqa: BLE001 - journal confirmation already succeeded
            return

    def previous_tree_for(self, journal: RefreshJournalRecord) -> Path:
        """Resolve the retained previous tree path for a journal (path-validated)."""
        candidate = journal.staging_path if journal.used_exchange else journal.previous_path
        if not candidate:
            candidate = str(previous_tree_path(journal.live_path))
        return self._path_guard.validate_swap_path(
            journal.server_id,
            candidate,
            field="previous_path",
            live_root=journal.live_path,
        )

    def clean_previous_tree(self, journal: RefreshJournalRecord) -> bool:
        """Remove a retained previous tree after the health gate passes.

        The DB flags are updated separately through
        :meth:`RefreshJournalRepository.mark_previous_tree_cleaned`.
        """
        path = self.previous_tree_for(journal)
        if not os.path.lexists(path):
            return False
        if path.is_symlink() or not path.is_dir():
            raise ValidationError(
                "Retained previous tree is not a plain directory",
                field="previous_path",
                details={"path": str(path)[:256]},
            )
        shutil.rmtree(path)
        return True

    # ------------------------------------------------------------------
    # Carry + thread-shielded swap
    # ------------------------------------------------------------------

    async def carry_and_swap(
        self,
        journal: RefreshJournalRecord,
        *,
        fencing_token: int | None = None,
        retention_policy: str | int | None = None,
        exchange_supported: bool | None = None,
        now: datetime | None = None,
        guard: FencingGuard | None = None,
        superseded_paths: Iterable[str] = (),
    ) -> CarrySwapResult:
        """Journal CARRYING, carry the complement, swap, then journal CARRIED.

        The carry plan is discovered and persisted **before** the first rename,
        so recovery can always return a partially carried tree to live. The
        carry and swap run in a worker thread awaited through
        :func:`run_thread_shielded`; the thread is joined before any
        cancellation or exception escapes. The previous tree is retained and
        its expiry recorded for hour-based policies.
        """
        token = journal.fencing_token if fencing_token is None else fencing_token
        policy, delta = parse_retention_policy(
            journal.retention_policy if retention_policy is None else retention_policy
        )
        live = _existing_plain_directory(journal.live_path, "live_path")
        staging = _existing_plain_directory(journal.staging_path, "staging_path")
        previous = previous_tree_path(live)
        if os.path.lexists(previous):
            raise ConflictError(
                "A previous update snapshot still exists. "
                "Confirm the previous update, then try again."
            )

        carrying = await self._repository.transition(
            journal.journal_id,
            fencing_token=token,
            phase="CARRYING",
        )
        planned = await asyncio.to_thread(
            discover_complement_entries,
            live,
            staging,
            superseded_paths=superseded_paths,
        )
        carrying = await self._repository.transition(
            journal.journal_id,
            fencing_token=token,
            phase="CARRYING",
            carried_entries=planned,
        )
        swap_journal = DirectorySwapJournal(
            self._layout.journal / carrying.server_id / SWAP_JOURNAL_FILENAME
        )

        def worker() -> tuple[list[str], SwapResult]:
            if guard is not None:
                guard.check()
            carried = carry_complement_entries(live, staging, entries=planned)
            try:
                if guard is not None:
                    guard.check()
                swap = swap_directories(
                    live,
                    staging,
                    swap_journal,
                    server_id=carrying.server_id,
                    previous_main_sha=carrying.previous_main_sha,
                    target_main_sha=carrying.target_main_sha,
                    pre_upgrade_backup_id=carrying.pre_upgrade_backup_id,
                    class_c_snapshot_id=carrying.class_c_snapshot_id,
                    export_id=carrying.export_id,
                    keep_previous=True,
                    exchange_supported=exchange_supported,
                    operation_id=carrying.journal_id,
                    operation_kind="refresh",
                )
            except BaseException:
                with contextlib.suppress(Exception):
                    restore_carried_entries(live, staging, carried)
                raise
            assert_carried_entries_present(live, carried)
            return carried, swap

        carried_entries, swap = await run_thread_shielded(worker)
        expires_at = None if delta is None else (now or datetime.now(UTC)) + delta
        final = await self._repository.transition(
            journal.journal_id,
            fencing_token=token,
            phase="CARRIED",
            carried_entries=carried_entries,
            previous_tree_retained=True,
            previous_tree_expires_at=expires_at,
            used_exchange=swap.used_exchange,
            retention_policy=policy,
        )
        return CarrySwapResult(
            journal=final,
            swap=swap,
            carried_entries=tuple(carried_entries),
        )


# ----------------------------------------------------------------------
# Boot Check (4 steps)
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class HealthGateResult:
    """Outcome of the four-step health gate."""

    passed: bool
    failed_step: str | None = None
    reason: str | None = None


def _crash_reason(boot_log: str) -> str | None:
    lowered = boot_log.lower()
    for pattern in CRASH_PATTERNS:
        if pattern in lowered:
            return f"boot log contains fatal pattern '{pattern}'"
    return None


class HealthGateEvaluator:
    """Process, boot-log, readiness, and stability checks in that order."""

    def __init__(
        self,
        *,
        process_alive: Callable[[], bool],
        boot_log: Callable[[], str] | None = None,
        ready: Callable[[], bool] | None = None,
        stability_window: float = 0.0,
        timeout: float | None = None,
        sleep: Callable[[float], Any] | None = None,
    ) -> None:
        if not callable(process_alive):
            raise ValidationError("process_alive probe must be callable", field="process_alive")
        if not isinstance(stability_window, (int, float)) or isinstance(stability_window, bool):
            raise ValidationError("stability_window must be a number", field="stability_window")
        if float(stability_window) < 0:
            raise ValidationError("stability_window must be non-negative", field="stability_window")
        if timeout is not None:
            if not isinstance(timeout, (int, float)) or isinstance(timeout, bool):
                raise ValidationError("timeout must be a number", field="timeout")
            if float(timeout) <= 0:
                raise ValidationError("timeout must be positive", field="timeout")
        self._process_alive = process_alive
        self._boot_log = boot_log
        self._ready = ready
        self._stability_window = float(stability_window)
        self._timeout = None if timeout is None else float(timeout)
        self._sleep = sleep or asyncio.sleep

    @property
    def timeout(self) -> float | None:
        """Configured readiness timeout in seconds, when bounded."""
        return self._timeout

    async def evaluate(self) -> HealthGateResult:
        """Run all four steps, stopping at the first failure."""
        if not await asyncio.to_thread(self._process_alive):
            return HealthGateResult(
                passed=False,
                failed_step=STEP_PROCESS_ALIVE,
                reason="server process is not running",
            )
        if self._boot_log is not None:
            log = await asyncio.to_thread(self._boot_log)
            if not isinstance(log, str):
                raise ValidationError("boot_log probe must return a string", field="boot_log")
            reason = _crash_reason(log)
            if reason is not None:
                return HealthGateResult(passed=False, failed_step=STEP_BOOT_LOG, reason=reason)
        if self._ready is not None:
            timeout = self._timeout
            try:
                ready_call = asyncio.to_thread(self._ready)
                if timeout is None:
                    ready = await ready_call
                else:
                    ready = await asyncio.wait_for(ready_call, timeout=timeout)
            except TimeoutError:
                return HealthGateResult(
                    passed=False,
                    failed_step=STEP_READINESS,
                    reason=(f"server did not report ready within {(timeout or 0.0):.0f}s"),
                )
            if not ready:
                return HealthGateResult(
                    passed=False,
                    failed_step=STEP_READINESS,
                    reason="server did not report ready",
                )
        if self._stability_window > 0:
            await self._sleep(self._stability_window)
        if not await asyncio.to_thread(self._process_alive):
            return HealthGateResult(
                passed=False,
                failed_step=STEP_STABILITY,
                reason="server process exited during the stability window",
            )
        if self._boot_log is not None:
            log = await asyncio.to_thread(self._boot_log)
            if isinstance(log, str):
                reason = _crash_reason(log)
                if reason is not None:
                    return HealthGateResult(passed=False, failed_step=STEP_STABILITY, reason=reason)
        return HealthGateResult(passed=True)


async def run_health_gate(
    *,
    process_alive: Callable[[], bool],
    boot_log: Callable[[], str] | None = None,
    ready: Callable[[], bool] | None = None,
    stability_window: float = 0.0,
    timeout: float | None = None,
    sleep: Callable[[float], Any] | None = None,
) -> HealthGateResult:
    """Convenience wrapper around :class:`HealthGateEvaluator`."""
    evaluator = HealthGateEvaluator(
        process_alive=process_alive,
        boot_log=boot_log,
        ready=ready,
        stability_window=stability_window,
        timeout=timeout,
        sleep=sleep,
    )
    return await evaluator.evaluate()


# ----------------------------------------------------------------------
# Injected ports
# ----------------------------------------------------------------------


class ServerRuntimePort(Protocol):
    """Minimal runtime surface the refresh/rollback services drive."""

    def runtime_liveness(self) -> RuntimeLiveness: ...

    def stop(self, *, expected_identity: str | None = None) -> bool: ...

    def start(self) -> bool: ...

    def process_alive(self) -> bool: ...

    def boot_log(self) -> str: ...

    def ready(self) -> bool: ...


@dataclass(frozen=True)
class ManualRuntimeOverride:
    """Operator attestation authorized by the synchronous maintenance route."""

    actor_id: str
    reason: str

    def require_offline(self, run_health_gate: bool) -> None:
        if run_health_gate:
            raise ValidationError(
                "Disable the Boot Check for emergency offline maintenance", field="run_health_gate"
            )


async def _admit_unknown_runtime(
    observed: RuntimeLiveness,
    override: ManualRuntimeOverride | None,
    repository: RefreshJournalRepository,
    *,
    server_id: str,
    journal_id: str,
    operation: str,
) -> None:
    if observed.state != RuntimeState.UNKNOWN:
        return
    if override is None or not observed.override_allowed:
        raise RuntimeLivenessUnknownError(
            f"{operation} refused for server '{server_id}': "
            f"runtime liveness is unknown ({observed.cause or 'no stop evidence'})"
        )
    # The regular activity writer can drop a record under SQLite contention.
    # An emergency bypass requires a committed record before relying on it.
    async with repository._get_async_factory()() as session:
        session.add(
            ServerActivityLogModel(
                id=uuid.uuid4().hex,
                server_id=server_id,
                timestamp=datetime.now(UTC).timestamp(),
                event_type="versioning.unknown_runtime_override",
                actor_type="user",
                actor_id=override.actor_id,
                summary="Warning: operator proceeded without verified runtime stop",
                details_json=json.dumps({
                    "operation": operation,
                    "journal_id": journal_id,
                    "reason": override.reason,
                    "observed_state": observed.state,
                    "cause": observed.cause,
                }),
            )
        )
        await session.commit()


async def _stop_and_verify(
    runtime: ServerRuntimePort, observed: RuntimeLiveness, *, operation: str
) -> RuntimeLiveness:
    if not await run_thread_shielded(partial(runtime.stop, expected_identity=observed.identity)):
        raise ConflictError(f"Server runtime did not confirm stop during {operation}")
    stopped = await asyncio.to_thread(runtime.runtime_liveness)
    if stopped.state == RuntimeState.UNKNOWN or (
        stopped.identity is not None and stopped.identity != observed.identity
    ):
        raise RuntimeLivenessUnknownError(
            f"Cannot verify the stopped runtime after {operation} stop: "
            f"{stopped.cause or 'runtime identity changed'}"
        )
    if stopped.state != RuntimeState.STOPPED:
        raise ConflictError(f"Server runtime is still running after stop during {operation}")
    return stopped


async def _recheck_offline(
    runtime: ServerRuntimePort, prior: RuntimeLiveness, *, operation: str
) -> None:
    latest = await asyncio.to_thread(runtime.runtime_liveness)
    if latest.state == RuntimeState.RUNNING:
        raise ConflictError(f"Server runtime is running during {operation}; refusing live mutation")
    if (
        latest.state == RuntimeState.UNKNOWN
        and not (prior.state == RuntimeState.UNKNOWN and latest.override_allowed)
    ) or (
        latest.identity is not None
        and (prior.state == RuntimeState.STOPPED or prior.identity is not None)
        and latest.identity != prior.identity
    ):
        raise RuntimeLivenessUnknownError(
            f"Runtime offline evidence changed during {operation}: "
            f"{latest.cause or 'runtime identity changed'}"
        )


class BackupServicePort(Protocol):
    """Pinned Tier-1/Class-E backup surface used by refresh and rollback."""

    async def create_pinned_backup(
        self, server_id: str, live_dir: Path, *, operation_id: str
    ) -> VerifiedBackupReceipt: ...

    async def restore_backup(self, server_id: str, backup_id: str, live_dir: Path) -> None: ...

    async def set_pinned(self, server_id: str, backup_id: str, pinned: bool) -> None: ...


class StageExportPort(Protocol):
    """Clean-export surface; adapters run the blocking work off the loop."""

    def __call__(
        self,
        staging: Path,
        commit_sha: str,
        *,
        export_id: str,
        fencing_verifier: Callable[[], None],
    ) -> Awaitable[Any] | Any: ...


def _noop_fencing_verifier() -> None:
    """Fencing check used only when the caller holds no repo lease token."""
    return None


class Tier1BackupServiceAdapter:
    """Default :class:`BackupServicePort` backed by the SQL backup saga.

    The runtime/export adapters stay injected at call time because the server
    module owns provider lifecycle; this adapter covers the Class-E tier that
    the versioning module can construct without crossing module boundaries.
    """

    async def create_pinned_backup(
        self, server_id: str, live_dir: Path, *, operation_id: str
    ) -> VerifiedBackupReceipt:
        from app.api.deps import build_backup_encryption, build_storage_backend
        from app.core.config import ConfigFactory
        from app.core.persistence.db import database
        from app.core.saga import SagaOrchestrator
        from app.modules.backup.domain.aggregate import BackupStatus, BackupTier, BackupType
        from app.modules.backup.infrastructure.models import BackupJobModel
        from app.modules.backup.infrastructure.repository import SQLBackupRepository
        from app.modules.shared.value_objects import BackupJobId, ServerId
        from app.services.backup_orchestrator import BackupSaga

        backup_id = BackupJobId(operation_id)
        target = ServerId(server_id)
        created = False

        async def create_job() -> None:
            nonlocal created
            async with database.session_factory() as session:
                session.add(
                    BackupJobModel(
                        id=str(backup_id),
                        server_id=server_id,
                        backup_type=BackupType.FULL.value,
                        tier=BackupTier.TIER_1.value,
                        status=BackupStatus.PENDING.value,
                        pinned=False,
                    )
                )
                await session.commit()
                created = True

        async def release_failed_attempt(exc: BaseException) -> None:
            if not created:
                return
            try:
                async with database.session_factory() as session:
                    repo = SQLBackupRepository(session)
                    job = await repo.get_job(backup_id)
                    if job.server_id != target:
                        return
                    if job.status in (BackupStatus.PENDING, BackupStatus.IN_PROGRESS):
                        if isinstance(exc, (asyncio.CancelledError, TimeoutError)):
                            job.mark_failed_timeout("Mandatory backup interrupted")
                        else:
                            job.mark_failed("Mandatory backup could not be verified")
                    job.unpin()
                    await repo.save_job(job)
                    await session.commit()
            except Exception:
                logger.exception("Could not release failed mandatory backup %s", backup_id)

        try:
            await _finish_before_cancelling(create_job())
            settings = ConfigFactory.global_settings()
            storage = build_storage_backend(settings)
            encryption = build_backup_encryption(settings.backup_encryption_key_path)
            proof = await BackupSaga(SagaOrchestrator()).execute(
                backup_id=backup_id,
                server_id=target,
                storage=storage,
                encryption=encryption,
                backup_type=BackupType.FULL,
                expected_live_dir=live_dir,
            )
            if proof is None:
                raise BackupAdmissionError("Mandatory backup did not return physical proof")
            async with database.session_factory() as session:
                job = await SQLBackupRepository(session).get_job(backup_id)
                if (
                    job.status != BackupStatus.COMPLETED
                    or job.server_id != target
                    or job.backup_type != BackupType.FULL
                    or job.tier != BackupTier.TIER_1
                    or job.storage_path != proof.storage_path
                    or job.size_bytes != proof.size_bytes
                    or job.checksum != proof.checksum
                ):
                    raise BackupAdmissionError("Mandatory backup has no completed artifact")
        except asyncio.CancelledError as exc:
            await _finish_before_cancelling(release_failed_attempt(exc))
            raise
        except Exception as exc:
            await _finish_before_cancelling(release_failed_attempt(exc))
            if isinstance(exc, BackupAdmissionError):
                raise
            raise BackupAdmissionError("Mandatory backup could not be verified") from exc
        return VerifiedBackupReceipt(
            backup_id=str(backup_id), server_id=server_id, operation_id=operation_id
        )

    async def restore_backup(self, server_id: str, backup_id: str, live_dir: Path) -> None:
        from app.modules.backup.application.restore_service import perform_safe_restore
        from app.modules.shared.value_objects import BackupJobId

        del server_id  # The artifact itself is the authority for restore.
        await perform_safe_restore(BackupJobId(backup_id), str(live_dir))

    async def set_pinned(self, server_id: str, backup_id: str, pinned: bool) -> None:
        from app.core.persistence.db import database
        from app.modules.backup.infrastructure.repository import SQLBackupRepository
        from app.modules.shared.value_objects import BackupJobId

        async with database.session_factory() as session:
            repo = SQLBackupRepository(session)
            job = await repo.get_job(BackupJobId(backup_id))
            if str(job.server_id) != server_id:
                raise BackupAdmissionError("Backup belongs to a different server")
            await repo.set_pinned(job.backup_id, pinned)
            await session.commit()


def _assert_no_session_lock(live: Path) -> None:
    lock = live / SESSION_LOCK_FILENAME
    if os.path.lexists(lock):
        raise ConflictError(
            f"{SESSION_LOCK_FILENAME} is still present in {live}; the server is not fully stopped"
        )


@dataclass
class FencingGuard:
    """Fail-closed liveness/fencing check for one refresh or rollback mutation."""

    server_id: str
    token: RepoLeaseToken
    repo_lease: RepoLeaseManager | None

    def _lost(self) -> bool:
        return bool(getattr(self.token, "is_lost", False))

    def check(self) -> None:
        """Synchronous check for use inside the swap/carry worker thread."""
        if self._lost():
            raise FencingTokenMismatchError(
                server_id=self.server_id,
                expected_token=self.token.fencing_token,
                actual_token=None,
            )
        if self.repo_lease is not None:
            self.repo_lease.assert_fencing_token_sync(self.server_id, self.token.fencing_token)

    async def assert_live(self) -> None:
        if self._lost():
            raise FencingTokenMismatchError(
                server_id=self.server_id,
                expected_token=self.token.fencing_token,
                actual_token=None,
            )
        if self.repo_lease is not None:
            await self.repo_lease.assert_fencing_token(self.server_id, self.token.fencing_token)


# ----------------------------------------------------------------------
# Triad rollback
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class RollbackResult:
    """Outcome of a triad rollback."""

    journal: RefreshJournalRecord
    used_previous_tree: bool
    restored_class_c: bool
    restored_backup: bool


class TriadRollbackService:
    """Class A+B, Class C, and Class E rollback for one refresh journal.

    The caller is responsible for holding the lifecycle and repo leases; this
    service never acquires them so it can run inside an in-flight refresh.
    """

    def __init__(
        self,
        layout: HostStateLayout,
        *,
        repository: RefreshJournalRepository | None = None,
        orchestrator: RefreshOrchestrator | None = None,
        class_c_service: ClassCSnapshotService | None = None,
        backup_service: BackupServicePort | None = None,
        runtime: ServerRuntimePort | None = None,
        stage_export: StageExportPort | None = None,
        reset_main_ref: Callable[[str, str], None] | None = None,
        repo_lease: RepoLeaseManager | None = None,
        servers_data_dir: str | os.PathLike[str] | None = None,
        live_root: str | os.PathLike[str] | None = None,
    ) -> None:
        self._layout = layout
        self._repository = repository or RefreshJournalRepository(layout)
        self._orchestrator = orchestrator or RefreshOrchestrator(
            layout,
            repository=self._repository,
            servers_data_dir=servers_data_dir,
            live_root=live_root,
        )
        self._class_c = class_c_service or ClassCSnapshotService(
            layout,
            session_factory=getattr(self._repository, "_session_factory", None),
            sync_session_factory=getattr(self._repository, "_sync_session_factory", None),
        )
        self._backup = backup_service
        self._runtime = runtime
        self._stage_export = stage_export
        self._reset_main_ref = reset_main_ref
        self._repo_lease = repo_lease

    def _assert_fence(self, server_id: str, token: int) -> None:
        """Abort before a mutation if this writer no longer owns the lease."""
        if self._repo_lease is not None:
            self._repo_lease.assert_fencing_token_sync(server_id, token)

    async def rollback(
        self,
        server_id: str,
        journal_id: str | None = None,
        *,
        reason: str = "",
        fencing_token: int | None = None,
        runtime_override: ManualRuntimeOverride | None = None,
    ) -> RollbackResult:
        """Restore Class A+B, Class C, and Class E, then journal ``ROLLED_BACK``."""
        segment = validate_server_segment(server_id)
        record = await self._load(segment, journal_id)
        if record.phase == "ROLLED_BACK":
            return RollbackResult(
                journal=record,
                used_previous_tree=False,
                restored_class_c=False,
                restored_backup=False,
            )
        if record.phase == "COMPLETED":
            prev = (
                record.staging_path
                if getattr(record, "used_exchange", False)
                else record.previous_path
            )
            if not prev or not Path(prev).is_dir():
                raise ConflictError(
                    "Previous live tree has already been purged under retention policy; "
                    "cannot triad-rollback"
                )
        if record.phase in ("UPGRADE_CONFIRMED", "FAILED_CLEAN"):
            raise ConflictError(
                f"Refresh journal {record.journal_id} is terminal ({record.phase}) "
                "and cannot be rolled back"
            )
        if record.phase in TERMINAL_PHASES and record.phase != "COMPLETED":
            raise ConflictError(
                f"Refresh journal {record.journal_id} is terminal ({record.phase}) "
                "and cannot be rolled back"
            )
        # B-A1: the newly acquired lease token proves this writer is live, but
        # journal CAS transitions must use the *journal row's* token. A crash
        # recovery rollback holds lease token 2 while the journal still records
        # the crashed refresh's token 1.
        lease_token = record.fencing_token if fencing_token is None else fencing_token
        journal_token = record.fencing_token
        self._assert_fence(segment, lease_token)
        if record.phase == "QUIESCING":
            raise RefreshRecoveryRequiredError(
                segment, journal_id=record.journal_id, phase=record.phase
            )
        live = self._orchestrator._path_guard.validate_swap_path(
            segment,
            record.live_path,
            field="live_path",
            live_root=record.live_path,
        )
        if live.is_symlink() or not live.is_dir():
            raise ValidationError("live_path is not a plain directory", field="live_path")
        runtime = self._runtime
        observed = (
            await asyncio.to_thread(runtime.runtime_liveness)
            if runtime is not None
            else RuntimeLiveness(RuntimeState.UNKNOWN, cause="runtime adapter unavailable")
        )
        await _admit_unknown_runtime(
            observed,
            runtime_override,
            self._repository,
            server_id=segment,
            journal_id=record.journal_id,
            operation="rollback",
        )
        journal = await self._repository.transition(
            record.journal_id,
            fencing_token=journal_token,
            phase="ROLLING_BACK",
            error=reason or None,
        )
        self._assert_fence(segment, lease_token)
        if observed.state == RuntimeState.RUNNING:
            assert runtime is not None
            await _stop_and_verify(runtime, observed, operation="rollback")
        _assert_no_session_lock(live)
        if runtime is not None and observed.state != RuntimeState.RUNNING:
            await _recheck_offline(runtime, observed, operation="rollback")

        used_previous = await self._restore_class_ab(segment, journal, live, lease_token)
        restored_class_c = False
        if journal.class_c_snapshot_id:
            self._assert_fence(segment, lease_token)
            await asyncio.to_thread(
                self._class_c.restore_snapshot,
                segment,
                journal.class_c_snapshot_id,
                live,
            )
            restored_class_c = True
        restored_backup = False
        if journal.pre_upgrade_backup_id:
            if self._backup is None:
                raise ValidationError(
                    "Class-E restore requires a backup service",
                    field="pre_upgrade_backup_id",
                )
            self._assert_fence(segment, lease_token)
            await self._backup.restore_backup(segment, journal.pre_upgrade_backup_id, live)
            restored_backup = True
        if self._reset_main_ref is not None and journal.previous_main_sha:
            self._assert_fence(segment, lease_token)
            await asyncio.to_thread(self._reset_main_ref, segment, journal.previous_main_sha)
            await _sync_main_branch_head(
                getattr(self._repository, "_session_factory", None),
                segment,
                journal.previous_main_sha,
            )

        # The restored live tree is the authoritative deployed state: bring the
        # SQLite identity (MC version / loader / launch config) and the
        # host-state lockfile back in line with it.
        try:
            await _sync_server_metadata_from_lockfile(
                self._layout,
                server_id=segment,
                live_dir=live,
                target_main_sha=None,
                session_factory=getattr(self._repository, "_session_factory", None),
            )
        except Exception:  # noqa: BLE001 - rollback itself already succeeded
            logger.warning("Post-rollback metadata sync failed for %s", segment, exc_info=True)

        self._assert_fence(segment, lease_token)
        await self._repository.mark_previous_tree_cleaned(journal.journal_id)
        self._assert_fence(segment, lease_token)
        final = await self._repository.transition(
            journal.journal_id,
            fencing_token=journal.fencing_token,
            phase="ROLLED_BACK",
            error=reason or "refresh rolled back",
        )
        await reconcile_server_plugins(segment)
        return RollbackResult(
            journal=final,
            used_previous_tree=used_previous,
            restored_class_c=restored_class_c,
            restored_backup=restored_backup,
        )

    async def _restore_class_ab(
        self,
        segment: str,
        journal: RefreshJournalRecord,
        live: Path,
        token: int,
    ) -> bool:
        try:
            previous = self._orchestrator.previous_tree_for(journal)
        except ValidationError:
            previous = None
        if previous is not None and os.path.lexists(previous):
            await run_thread_shielded(
                partial(self._swap_previous_tree, segment, journal, live, previous, token)
            )
            return True
        await self._reexport_previous_tree(segment, journal, live, token)
        return False

    @staticmethod
    def _rollback_entries(live: Path, previous: Path, journal: RefreshJournalRecord) -> list[str]:
        from app.core.allowlist import classify

        planned = set(journal.carried_entries)
        entries: list[str] = []

        def collect(rel: str) -> None:
            source = live / rel
            if source.is_symlink():
                raise ValidationError("Symlink in rollback source", field="live_path")
            if source.is_dir():
                if rel in planned:
                    (previous / rel).parent.mkdir(parents=True, exist_ok=True)
                    entries.append(rel)
                    return
                for child in source.iterdir():
                    collect(child.relative_to(live).as_posix())
            elif not source.is_file():
                raise ValidationError("Non-regular rollback entry", field="live_path")
            elif rel in planned or (
                classify(rel) in ("C", "E")
                and not rel.lower().endswith(".jar")
                and rel not in (".onx-complete.json", TREE_IDENTITY_MARKER_NAME)
            ):
                (previous / rel).parent.mkdir(parents=True, exist_ok=True)
                entries.append(rel)

        for rel in discover_complement_entries(live, previous):
            collect(rel)
        return entries

    def _swap_previous_tree(
        self,
        segment: str,
        journal: RefreshJournalRecord,
        live: Path,
        previous: Path,
        token: int,
    ) -> None:
        if previous.is_symlink() or not previous.is_dir():
            raise ValidationError(
                "Retained previous tree is not a plain directory",
                field="previous_path",
            )
        self._assert_fence(segment, token)
        rollback_source = live.with_name(live.name + ROLLBACK_SOURCE_SUFFIX)
        if os.path.lexists(rollback_source):
            raise ConflictError(f"A stale rollback source blocks rollback: {rollback_source}")
        entries = self._rollback_entries(live, previous, journal)
        source_identity = previous.stat()
        os.rename(previous, rollback_source)
        swap_journal = DirectorySwapJournal(
            self._layout.journal / segment / ROLLBACK_SWAP_JOURNAL_FILENAME
        )
        moved: list[str] = []
        try:
            self._assert_fence(segment, token)
            moved = carry_complement_entries(live, rollback_source, entries)
            self._assert_fence(segment, token)
            swap = swap_directories(
                live,
                rollback_source,
                swap_journal,
                server_id=segment,
                previous_main_sha=journal.previous_main_sha,
                target_main_sha=journal.target_main_sha,
                keep_previous=False,
                operation_id=journal.journal_id,
                operation_kind="rollback",
            )
        except BaseException:
            if (
                rollback_source.exists() and live.is_dir() and not os.path.lexists(previous)
                and os.path.samestat(source_identity, rollback_source.lstat())
            ):
                restore_carried_entries(live, rollback_source, moved)
                os.rename(rollback_source, previous)
            raise
        broken = swap.previous_tree_path
        if os.path.lexists(broken):
            if broken.is_symlink() or not broken.is_dir():
                raise ValidationError("Broken tree is not a plain directory", field="previous_path")
            self._assert_fence(segment, token)
            assert_carried_entries_present(live, moved)
            shutil.rmtree(broken)

    async def _reexport_previous_tree(
        self,
        segment: str,
        journal: RefreshJournalRecord,
        live: Path,
        token: int,
    ) -> None:
        if self._stage_export is None:
            raise ValidationError(
                "No previous tree is retained and no export runner is available",
                field="previous_path",
            )
        if not journal.previous_main_sha:
            raise ValidationError(
                "Cannot re-export the previous release without previous_main_sha",
                field="previous_main_sha",
            )
        staging = live.with_name(live.name + ROLLBACK_SUFFIX)
        if os.path.lexists(staging):
            raise ConflictError(f"A stale rollback tree blocks rollback: {staging}")
        try:
            await _finish_before_cancelling(
                self._export_rollback_tree(staging, journal, segment, token)
            )
        except BaseException:
            with contextlib.suppress(OSError):
                if os.path.lexists(staging) and not staging.is_symlink():
                    await run_thread_shielded(partial(shutil.rmtree, staging))
            raise
        if staging.is_symlink() or not staging.is_dir():
            raise ValidationError(
                "Re-export did not produce a staging directory", field="staging_path"
            )
        self._assert_fence(segment, token)
        carried = await asyncio.to_thread(discover_complement_entries, live, staging)
        # Persist the inverse-carry plan before the first rename so a crash is
        # recoverable even when the swap never reaches its journal.
        await self._repository.transition(
            journal.journal_id,
            fencing_token=journal.fencing_token,
            phase="ROLLING_BACK",
            carried_entries=carried,
        )
        await run_thread_shielded(
            partial(self._swap_rollback_tree, segment, journal, live, staging, token, carried)
        )

    async def _export_rollback_tree(
        self, staging: Path, journal: RefreshJournalRecord, segment: str, token: int
    ) -> None:
        export = self._stage_export
        assert export is not None
        staged = partial(
            export,
            staging,
            journal.previous_main_sha,
            export_id=journal.export_id or journal.journal_id,
            fencing_verifier=lambda: self._assert_fence(segment, token),
        )
        result = (
            staged() if inspect.iscoroutinefunction(export) else await asyncio.to_thread(staged)
        )
        if inspect.isawaitable(result):
            await result

    def _swap_rollback_tree(
        self,
        segment: str,
        journal: RefreshJournalRecord,
        live: Path,
        staging: Path,
        token: int,
        carried: list[str],
    ) -> None:
        try:
            carry_complement_entries(live, staging, entries=carried)
            self._assert_fence(segment, token)
            swap_journal = DirectorySwapJournal(
                self._layout.journal / segment / ROLLBACK_SWAP_JOURNAL_FILENAME
            )
            swap = swap_directories(
                live,
                staging,
                swap_journal,
                server_id=segment,
                previous_main_sha=journal.previous_main_sha,
                target_main_sha=journal.target_main_sha,
                keep_previous=False,
                operation_id=journal.journal_id,
                operation_kind="rollback",
            )
        except BaseException:
            # Match carry_and_swap: return every moved entry to live before the
            # error escapes, otherwise the only copy would be stranded in the
            # .rollback tree.
            if os.path.lexists(staging):
                with contextlib.suppress(Exception):
                    restore_carried_entries(live, staging, carried)
            raise
        broken = swap.previous_tree_path
        if os.path.lexists(broken):
            if broken.is_symlink() or not broken.is_dir():
                raise ValidationError("Broken tree is not a plain directory", field="previous_path")
            shutil.rmtree(broken)


    async def _load(self, server_id: str, journal_id: str | None) -> RefreshJournalRecord:
        if journal_id is None:
            record = await self._repository.get_active_for_server(server_id)
            if record is None:
                latest = await self._repository.get_latest_for_server(server_id)
                if latest is not None and latest.phase == "COMPLETED":
                    record = latest
                else:
                    raise NotFoundError(f"No active refresh journal for server '{server_id}'")
        else:
            if not isinstance(journal_id, str) or not journal_id:
                raise ValidationError("journal_id must be a non-empty string", field="journal_id")
            record = await self._repository.get(journal_id)
            if record is None:
                raise NotFoundError(f"Refresh journal '{journal_id}' not found")
        if record.server_id != server_id:
            raise ValidationError(
                "Refresh journal belongs to a different server", field="server_id"
            )
        return record


# ----------------------------------------------------------------------
# Live refresh (seven steps)
# ----------------------------------------------------------------------


def is_version_bump_refresh(
    deployed_lockfile: LockfileV21 | None,
    target_lockfile: LockfileV21 | None,
) -> bool:
    """Return True when MC version, loader id, or loader version changes."""
    if deployed_lockfile is None or target_lockfile is None:
        return False
    return (
        deployed_lockfile.mc,
        deployed_lockfile.loader.id,
        deployed_lockfile.loader.version,
    ) != (
        target_lockfile.mc,
        target_lockfile.loader.id,
        target_lockfile.loader.version,
    )


@dataclass(frozen=True)
class LiveRefreshRequest:
    """Inputs for one atomic live refresh."""

    server_id: str
    live_dir: str | os.PathLike[str]
    staging_dir: str | os.PathLike[str]
    export_bytes: int
    backup_bytes: int = 0
    class_c_snapshot_bytes: int = 0
    retained_prev_tree_bytes: int = 0
    rollback_headroom: int = 0
    retention_policy: str | int = "24h"
    previous_main_sha: str = ""
    target_main_sha: str = ""
    export_id: str = ""
    deployed_lockfile: LockfileV21 | None = None
    target_lockfile: LockfileV21 | None = None
    force_full_upgrade_path: bool = False
    run_health_gate: bool = True
    start_after_apply: bool = False
    edit_selection: EditSelection | None = None
    reset_main_ref_to: str | None = None

    @property
    def is_full_upgrade(self) -> bool:
        return self.force_full_upgrade_path or is_version_bump_refresh(
            self.deployed_lockfile, self.target_lockfile
        )

    def __post_init__(self) -> None:
        validate_server_segment(self.server_id)
        parse_retention_policy(self.retention_policy)
        # An empty export id disables already-swapped exchange recovery, so
        # every request always gets a durable, non-empty identity.
        if not self.export_id:
            object.__setattr__(self, "export_id", uuid.uuid4().hex)


@dataclass(frozen=True)
class LiveRefreshResult:
    """Outcome of one seven-step live refresh."""

    journal: RefreshJournalRecord
    health: HealthGateResult
    class_c_snapshot_id: str
    pre_upgrade_backup_id: str
    rolled_back: bool = False


@dataclass
class _RefreshAttempt:
    before_stop: RuntimeLiveness | None = None
    stop_confirmed: bool = False
    merge_attempted: bool = False
    backup_id: str = ""
    snapshot_id: str = ""


@dataclass(frozen=True)
class _LeaseHandle:
    """The live lease token plus the fencing guard bound to it."""

    fencing_token: int
    guard: FencingGuard | None


def _read_deployed_lockfile_sync(
    layout: HostStateLayout,
    server_id: str,
    live_dir: Path,
    target_main_sha: str | None,
) -> Any | None:
    """Resolve the deployed ``onx-jars.lock.json`` from ``target_main_sha`` or ``live_dir``."""
    from app.modules.versioning.domain.lockfile import parse_lockfile
    from app.modules.versioning.infrastructure.git_repository import LOCKFILE_RELPATH
    from app.modules.versioning.infrastructure.git_runner import GitRunner

    if target_main_sha:
        repo_base = layout.repo_dir(server_id)
        repo_git = repo_base / "repo.git"
        if repo_git.exists():
            with contextlib.suppress(Exception):
                runner = GitRunner(
                    repo_path=repo_git,
                    config_path=repo_base / "gitconfig",
                )
                git_out = runner.run(
                    "show",
                    f"{target_main_sha}:{LOCKFILE_RELPATH}",
                    check=False,
                )
                if git_out.returncode == 0 and git_out.stdout.strip():
                    raw_lock = (
                        git_out.stdout.encode("utf-8")
                        if isinstance(git_out.stdout, str)
                        else git_out.stdout
                    )
                    return parse_lockfile(raw_lock)

    for rel in (LOCKFILE_RELPATH, f".onx-manager/{LOCKFILE_RELPATH}"):
        cand = live_dir / rel
        if cand.is_file() and not cand.is_symlink():
            with contextlib.suppress(Exception):
                return parse_lockfile(cand.read_bytes())
    return None




async def _sync_main_branch_head(
    session_factory: Any,
    server_id: str,
    commit_sha: str,
) -> None:
    """Point the ``main`` ``server_branches`` row at ``commit_sha``."""
    sf = session_factory
    if sf is None:
        with contextlib.suppress(Exception):
            from app.core.persistence.db import database

            sf = database.session_factory
    if sf is None or not commit_sha:
        return
    with contextlib.suppress(Exception):
        from app.modules.versioning.infrastructure.models import ServerBranchModel

        async with sf() as session:
            row = (
                await session.execute(
                    select(ServerBranchModel).where(
                        ServerBranchModel.server_id == server_id,
                        ServerBranchModel.name == "main",
                    )
                )
            ).scalar_one_or_none()
            if row is not None and row.head_commit_id != commit_sha:
                row.head_commit_id = commit_sha
                await session.commit()


async def _sync_server_metadata_from_lockfile(
    layout: HostStateLayout,
    *,
    server_id: str,
    live_dir: Path,
    target_main_sha: str | None,
    session_factory: Any,
) -> dict[str, Any] | None:
    """Sync SQLite ``servers`` MC/loader/launch metadata to match the deployed ``main`` lockfile.

    Returns the previous metadata snapshot so rollback can restore it cleanly if
    startup or the health gate fails.
    """
    lockfile = await asyncio.to_thread(
        _read_deployed_lockfile_sync,
        layout,
        server_id,
        live_dir,
        target_main_sha,
    )
    if lockfile is None:
        return None

    with contextlib.suppress(Exception):
        from app.modules.versioning.application.lockfile_service import LockfileService

        await asyncio.to_thread(LockfileService(layout).write, server_id, lockfile)

    sf = session_factory
    if sf is None:
        with contextlib.suppress(Exception):
            from app.core.persistence.db import database

            sf = database.session_factory
    if sf is None:
        return None

    target_mc = str(getattr(lockfile, "mc", "") or "").strip()
    target_loader = str(getattr(getattr(lockfile, "loader", None), "id", "") or "").strip().lower()
    if not target_mc and not target_loader:
        return None

    target_unix_args_rel: str | None = None
    lec = getattr(lockfile, "lec", None)
    if lec is not None and target_loader in {"forge", "neoforge", "quilt"}:
        with contextlib.suppress(Exception):
            from app.modules.versioning.domain.lockfile import parse_lec_key
            from app.modules.versioning.infrastructure.lec_store import (
                _unix_args_relpath as lec_unix_args_relpath,
            )

            target_unix_args_rel = lec_unix_args_relpath(parse_lec_key(lec.key))

    try:
        from app.modules.server.infrastructure.models import ServerModel

        async with sf() as session:
            srv = await session.get(ServerModel, server_id)
            if srv is None:
                return None
            writable = cast(Any, srv)
            prev_snapshot = {
                "minecraft_version": writable.minecraft_version,
                "server_type": writable.server_type,
                "startup_jar": getattr(writable, "startup_jar", None),
                "launch_config_json": writable.launch_config_json,
            }
            changed = False
            if target_mc and writable.minecraft_version != target_mc:
                writable.minecraft_version = target_mc
                changed = True
            if target_loader and writable.server_type != target_loader:
                writable.server_type = target_loader
                changed = True

            existing_lc: dict[str, Any] = {}
            raw_lc = getattr(writable, "launch_config_json", None)
            if isinstance(raw_lc, str) and raw_lc.strip():
                with contextlib.suppress(ValueError, TypeError):
                    parsed_lc = json.loads(raw_lc)
                    if isinstance(parsed_lc, dict):
                        existing_lc = parsed_lc

            if target_unix_args_rel and (live_dir / target_unix_args_rel).is_file():
                new_cmd = [
                    "java",
                    "@user_jvm_args.txt",
                    f"@{target_unix_args_rel}",
                    "nogui",
                ]
                if existing_lc.get("startup_command") != new_cmd:
                    existing_lc["java_executable"] = existing_lc.get(
                        "java_executable", "java"
                    )
                    existing_lc["startup_command"] = new_cmd
                    existing_lc.setdefault("startup_jar", "server.jar")
                    existing_lc.setdefault("jvm_flags", [])
                    existing_lc.setdefault("environment", {})
                    existing_lc.setdefault("working_directory", "")
                    writable.launch_config_json = json.dumps(existing_lc)
                    changed = True
            elif target_loader and target_loader not in {"forge", "neoforge", "quilt"}:
                if (live_dir / "server.jar").is_file():
                    if getattr(writable, "startup_jar", None) != "server.jar":
                        writable.startup_jar = "server.jar"
                        changed = True
                    if existing_lc and existing_lc.get("startup_jar") != "server.jar":
                        existing_lc["startup_jar"] = "server.jar"
                        writable.launch_config_json = json.dumps(existing_lc)
                        changed = True
                if "startup_command" in existing_lc:
                    existing_lc.pop("startup_command", None)
                    writable.launch_config_json = json.dumps(existing_lc)
                    changed = True
            elif "startup_command" in existing_lc:
                # Clear stale startup_command when target unix_args.txt is absent.
                existing_lc.pop("startup_command", None)
                writable.launch_config_json = json.dumps(existing_lc)
                changed = True

            if changed:
                await session.commit()
            return prev_snapshot if changed else None
    except Exception:
        return None


async def _restore_server_metadata_snapshot(
    session_factory: Any,
    server_id: str,
    prev_snapshot: dict[str, Any] | None,
) -> None:
    if not prev_snapshot:
        return
    sf = session_factory
    if sf is None:
        with contextlib.suppress(Exception):
            from app.core.persistence.db import database

            sf = database.session_factory
    if sf is None:
        return
    with contextlib.suppress(Exception):
        from app.modules.server.infrastructure.models import ServerModel

        async with sf() as session:
            srv = await session.get(ServerModel, server_id)
            if srv is None:
                return
            writable = cast(Any, srv)
            writable.minecraft_version = prev_snapshot["minecraft_version"]
            writable.server_type = prev_snapshot["server_type"]
            if "startup_jar" in prev_snapshot and prev_snapshot["startup_jar"] is not None:
                writable.startup_jar = prev_snapshot["startup_jar"]
            writable.launch_config_json = prev_snapshot["launch_config_json"]
            await session.commit()


class LiveRefreshService:
    """Seven-step atomic live refresh with an automatic triad rollback."""

    def __init__(
        self,
        layout: HostStateLayout,
        *,
        repository: RefreshJournalRepository | None = None,
        orchestrator: RefreshOrchestrator | None = None,
        rollback_service: TriadRollbackService | None = None,
        class_c_service: ClassCSnapshotService | None = None,
        backup_service: BackupServicePort | None = None,
        runtime: ServerRuntimePort | None = None,
        health_gate: HealthGateEvaluator | None = None,
        stage_export: StageExportPort | None = None,
        reset_main_ref: Callable[[str, str], None] | None = None,
        lifecycle_lease: Any | None = None,
        repo_lease: RepoLeaseManager,
        servers_data_dir: str | os.PathLike[str] | None = None,
        live_root: str | os.PathLike[str] | None = None,
        stability_window: float = 0.0,
        fencing_token: int = 1,
        lease_wait_timeout: float = 60.0,
        holder: str | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        if repo_lease is None:
            raise ValidationError(
                "A repo lease manager is required for live refresh",
                field="repo_lease",
            )
        self._layout = layout
        self._repository = repository or RefreshJournalRepository(layout)
        dialect = getattr(self._repository, "dialect_name", None)
        if isinstance(dialect, str) and dialect.lower() != "sqlite":
            raise ServerModeVersioningDisabledError(
                "Live refresh is SQLite-only until the Postgres sync driver "
                f"and CI job are approved; this database uses '{dialect or 'unknown'}'"
            )
        self._orchestrator = orchestrator or RefreshOrchestrator(
            layout,
            repository=self._repository,
            servers_data_dir=servers_data_dir,
            live_root=live_root,
        )
        self._class_c = class_c_service or ClassCSnapshotService(
            layout,
            session_factory=getattr(self._repository, "_session_factory", None),
            sync_session_factory=getattr(self._repository, "_sync_session_factory", None),
        )
        self._backup = backup_service
        self._runtime = runtime
        self._health_gate = health_gate
        self._stage_export = stage_export
        self._lifecycle_lease = lifecycle_lease
        self._repo_lease = repo_lease
        self._stability_window = stability_window
        self._fencing_token = fencing_token
        self._lease_wait_timeout = lease_wait_timeout
        self._holder = holder or f"LiveRefreshService:{os.getpid()}"
        self._now = now or (lambda: datetime.now(UTC))
        self._reset_main_ref = reset_main_ref
        self._rollback = rollback_service or TriadRollbackService(
            layout,
            repository=self._repository,
            orchestrator=self._orchestrator,
            class_c_service=self._class_c,
            backup_service=backup_service,
            runtime=runtime,
            stage_export=stage_export,
            reset_main_ref=reset_main_ref,
            repo_lease=repo_lease,
            servers_data_dir=servers_data_dir,
            live_root=live_root,
        )

    # ------------------------------------------------------------------
    # Leases
    # ------------------------------------------------------------------

    @contextlib.asynccontextmanager
    async def _lease_context(self, server_id: str) -> AsyncIterator[_LeaseHandle]:
        lifecycle = self._lifecycle_lease
        repo = self._repo_lease
        timeout = self._lease_wait_timeout
        holder = self._holder

        def handle(token: RepoLeaseToken) -> _LeaseHandle:
            fencing_token = int(getattr(token, "fencing_token", self._fencing_token))
            return _LeaseHandle(
                fencing_token=fencing_token,
                guard=FencingGuard(server_id, token, repo),
            )

        if lifecycle is None:
            async with repo.acquire(server_id, holder=holder, wait_timeout=timeout) as token:
                yield handle(token)
            return
        async with (
            lifecycle.acquire(server_id, holder=holder, wait_timeout=timeout) as _lifecycle_token,
            repo.acquire(server_id, holder=holder, wait_timeout=timeout) as token,
        ):
            yield handle(token)

    async def _transition(
        self,
        journal_id: str,
        *,
        guard: FencingGuard | None,
        token: int,
        phase: str,
        **kwargs: Any,
    ) -> RefreshJournalRecord:
        if guard is not None:
            await guard.assert_live()
        return await self._repository.transition(
            journal_id, fencing_token=token, phase=phase, **kwargs
        )

    def _require_runtime(self) -> ServerRuntimePort:
        if self._runtime is None:
            raise ValidationError("A server runtime is required for live refresh", field="runtime")
        return self._runtime

    def _require_backup(self) -> BackupServicePort:
        if self._backup is None:
            raise ValidationError(
                "A backup service is required for live refresh", field="backup_service"
            )
        return self._backup

    def _require_stage_export(self) -> StageExportPort:
        if self._stage_export is None:
            raise ValidationError(
                "An export runner is required for live refresh", field="stage_export"
            )
        return self._stage_export

    def _evaluator(
        self,
        runtime: ServerRuntimePort,
        health_gate: Any | None = None,
    ) -> Any:
        if health_gate is not None:
            return health_gate
        if self._health_gate is not None:
            return self._health_gate
        raw_timeout = getattr(runtime, "startup_timeout_seconds", None)
        timeout = (
            float(raw_timeout)
            if isinstance(raw_timeout, (int, float))
            and not isinstance(raw_timeout, bool)
            and raw_timeout > 0
            else None
        )
        return HealthGateEvaluator(
            process_alive=runtime.process_alive,
            boot_log=getattr(runtime, "boot_log", None),
            ready=getattr(runtime, "ready", None),
            stability_window=self._stability_window,
            timeout=timeout,
        )

    # ------------------------------------------------------------------
    # Refresh
    # ------------------------------------------------------------------

    async def refresh(
        self,
        request: LiveRefreshRequest,
        *,
        pre_stage_hook: Callable[
            [RefreshJournalRecord], Awaitable[str | None] | str | None
        ]
        | None = None,
        health_gate: Any | None = None,
        stage_export: StageExportPort | None = None,
        on_stage: Callable[[str], Awaitable[None]] | None = None,
        on_backup_progress: Callable[[float, dict[str, Any]], Awaitable[None]] | None = None,
        on_log: Callable[[str], Awaitable[None]] | None = None,
        runtime_override: ManualRuntimeOverride | None = None,
    ) -> LiveRefreshResult:
        """Run the seven-step refresh; roll back automatically on failure."""
        _require_posix_live_refresh()
        if runtime_override is not None:
            runtime_override.require_offline(request.run_health_gate)
        segment = validate_server_segment(request.server_id)
        effective_retention = (
            RETENTION_UNTIL_CONFIRM
            if request.is_full_upgrade
            else request.retention_policy
        )
        policy, delta = parse_retention_policy(effective_retention)
        live = _existing_plain_directory(request.live_dir, "live_dir")
        staging = _absolute_path(request.staging_dir, "staging_dir")
        active_stage_export = stage_export or self._stage_export
        async with self._lease_context(segment) as lease:
            token = lease.fencing_token
            guard = lease.guard
            await asyncio.to_thread(
                self._orchestrator.preflight,
                segment,
                live_dir=live,
                staging_dir=staging,
                export_bytes=request.export_bytes,
                backup_bytes=request.backup_bytes,
                class_c_snapshot_bytes=request.class_c_snapshot_bytes,
                retained_prev_tree_bytes=request.retained_prev_tree_bytes,
                rollback_headroom=request.rollback_headroom,
            )
            # M-5: scan the committed tree before _quiesce stops the server.
            # An unresolved ${ONX_SECRET_*} would otherwise fail at STAGING,
            # after downtime has already begun.
            preflight_secrets = getattr(
                active_stage_export, "assert_no_unresolved_secrets", None
            )
            if callable(preflight_secrets) and request.target_main_sha:
                await asyncio.to_thread(
                    preflight_secrets, segment, live, request.target_main_sha
                )
            runtime = self._require_runtime()
            observed = await asyncio.to_thread(runtime.runtime_liveness)
            pre_stop_observed: RuntimeLiveness | None = None
            if request.edit_selection is not None:
                stopped_for_edit_preview = False
                if observed.state == RuntimeState.RUNNING:
                    if not request.start_after_apply:
                        raise ConflictError(
                            "Stop the server and review a fresh edit preview before deploying"
                        )
                    pre_stop_observed = observed
                    observed = await _stop_and_verify(runtime, observed, operation="refresh")
                    stopped_for_edit_preview = True
                preview = None
                try:
                    preview = await preview_server_edit(
                        self._layout, segment, "deploy", request.target_main_sha, root=live
                    )
                    preview.resolve(request.edit_selection)
                except ConflictError as exc:
                    if stopped_for_edit_preview:
                        conflicting_files = (
                            [entry.path for entry in preview.entries if entry.action == "conflict"]
                            if preview is not None
                            else []
                        )
                        raise MCSError(
                            "Live files conflict with main. Resolve conflicts before starting.",
                            code="LIVE_SYNC_CONFLICT",
                            http_status=409,
                            details={
                                "preview_id": preview.preview_id if preview is not None else None,
                                "main_sha": request.target_main_sha,
                                "deployed_sha": request.previous_main_sha,
                                "conflicting_files": conflicting_files,
                            },
                        ) from exc
                    raise
            if runtime_override is None:
                await _admit_unknown_runtime(
                    observed,
                    None,
                    self._repository,
                    server_id=segment,
                    journal_id="",
                    operation="refresh",
                )
            await self._orchestrator.prepare_prior_previous_tree(
                segment,
                retention_policy=policy,
                clean=False,
                confirm_completed_until_confirm=True,
            )
            if guard is not None:
                await guard.assert_live()
            journal = await self._repository.create(
                server_id=segment,
                fencing_token=token,
                live_path=live,
                staging_path=staging,
                previous_path=previous_tree_path(live),
                export_id=request.export_id or None,
                phase="QUIESCING",
                previous_main_sha=request.previous_main_sha,
                target_main_sha=request.target_main_sha,
                retention_policy=policy,
                runtime_liveness=observed,
            )
            attempt = _RefreshAttempt()
            if pre_stop_observed is not None:
                attempt.before_stop = pre_stop_observed
                attempt.stop_confirmed = True
            try:
                journal = await _finish_before_cancelling(
                    self._quiesce(journal, runtime, observed, attempt, guard, runtime_override)
                )
                return await self._refresh_locked(
                    segment,
                    request,
                    live,
                    staging,
                    journal,
                    policy,
                    delta,
                    token,
                    guard,
                    attempt=attempt,
                    pre_stage_hook=pre_stage_hook,
                    health_gate=health_gate,
                    stage_export_override=stage_export,
                    on_stage=on_stage,
                    on_backup_progress=on_backup_progress,
                    on_log=on_log,
                )
            except BaseException as exc:
                try:
                    await _finish_before_cancelling(
                        self._compensate(journal, token, exc, guard, attempt=attempt)
                    )
                except Exception:
                    logger.exception("Could not settle refresh %s", journal.journal_id)
                if isinstance(exc, OperationalError):
                    # CommandBus retries SQLite lock errors; never replay an
                    # operation after acquiring its durable mutation intent.
                    raise InfrastructureError("Refresh journal operation failed") from exc
                raise

    async def _quiesce(
        self,
        journal: RefreshJournalRecord,
        runtime: ServerRuntimePort,
        observed: RuntimeLiveness,
        attempt: _RefreshAttempt,
        guard: FencingGuard | None,
        runtime_override: ManualRuntimeOverride | None,
    ) -> RefreshJournalRecord:
        if guard is not None:
            await guard.assert_live()
        if observed.state == RuntimeState.RUNNING:
            attempt.before_stop = observed
            observed = await _stop_and_verify(runtime, observed, operation="refresh")
            attempt.stop_confirmed = True
        _assert_no_session_lock(Path(journal.live_path))
        await _admit_unknown_runtime(
            observed,
            runtime_override,
            self._repository,
            server_id=journal.server_id,
            journal_id=journal.journal_id,
            operation="refresh",
        )
        if guard is not None:
            await guard.assert_live()
        return await self._repository.transition(
            journal.journal_id,
            fencing_token=journal.fencing_token,
            phase="QUIESCED",
            runtime_liveness=observed,
        )

    def _collect_dynamic_class_c(
        self,
        segment: str,
        live: Path,
        target_main_sha: str,
        previous_main_sha: str | None,
    ) -> set[str]:
        from app.core.allowlist import classify as classify_path
        from app.modules.versioning.infrastructure.dynamic_class_c import (
            DynamicClassCService,
        )

        repo_session_factory = getattr(self._repository, "_session_factory", None)
        dyn_svc = (
            DynamicClassCService(self._layout, session_factory=repo_session_factory)
            if repo_session_factory is not None
            else DynamicClassCService(self._layout)
        )
        dynamic_paths: set[str] = set()
        repo_git = self._layout.repo_dir(segment) / "repo.git"
        if not (repo_git.is_dir() and live.is_dir()):
            try:
                dynamic_paths = set(dyn_svc.list_paths(segment))
            except Exception:
                dynamic_paths = set()
            return dynamic_paths

        deny = {".git", ".onx", ".onx-manager", ".mcsmanager"}
        for dirpath, dirnames, filenames in os.walk(live, topdown=True, followlinks=False):
            dirnames[:] = [d for d in dirnames if d not in deny]
            for name in filenames:
                full = Path(dirpath) / name
                try:
                    if full.is_symlink():
                        continue
                except OSError:
                    continue
                relpath = full.relative_to(live).as_posix()
                if classify_path(relpath) != "B":
                    continue
                if not any(
                    relpath.endswith(s)
                    for s in (
                        ".yml",
                        ".yaml",
                        ".json",
                        ".toml",
                        ".properties",
                        ".cfg",
                        ".conf",
                        ".ini",
                        ".txt",
                    )
                ):
                    continue
                main_sha = previous_main_sha or target_main_sha
                # try previous sha first
                for sha in (previous_main_sha, target_main_sha):
                    if not sha:
                        continue
                    try:
                        check = subprocess.run(
                            [
                                "git",
                                "--git-dir",
                                str(repo_git),
                                "cat-file",
                                "-e",
                                f"{sha}:{relpath}",
                            ],
                            capture_output=True,
                            text=True,
                        )
                        if check.returncode == 0:
                            main_sha = sha
                            break
                    except Exception:
                        pass
                try:
                    result = subprocess.run(
                        [
                            "git",
                            "--git-dir",
                            str(repo_git),
                            "cat-file",
                            "blob",
                            f"{main_sha}:{relpath}",
                        ],
                        capture_output=True,
                    )
                except Exception:
                    result = None
                if result is None or result.returncode != 0:
                    continue
                main_bytes = result.stdout
                try:
                    branch_bytes = full.read_bytes()
                except OSError:
                    continue
                with contextlib.suppress(Exception):
                    dyn_svc.evaluate_file(
                        segment,
                        relpath,
                        live_bytes=branch_bytes,
                        baseline_bytes=main_bytes,
                    )
        try:
            dynamic_paths = set(dyn_svc.list_paths(segment))
        except Exception:
            dynamic_paths = set()
        with contextlib.suppress(Exception):
            dyn_svc.close()
        return dynamic_paths

    async def _update_journal_target_main_sha(
        self,
        journal: RefreshJournalRecord,
        *,
        fencing_token: int,
        target_main_sha: str,
    ) -> RefreshJournalRecord:
        get_factory = getattr(self._repository, "_get_async_factory", None)
        if callable(get_factory):
            factory = cast(Callable[[], Any], get_factory)()
            async with factory() as session:
                await session.execute(
                    update(RefreshJournalModel)
                    .where(
                        RefreshJournalModel.journal_id == journal.journal_id,
                        RefreshJournalModel.fencing_token == fencing_token,
                        RefreshJournalModel.terminal.is_(False),
                    )
                    .values(target_main_sha=target_main_sha, updated_at=self._now())
                    .execution_options(synchronize_session=False)
                )
                row = (
                    await session.execute(
                        select(RefreshJournalModel).where(
                            RefreshJournalModel.journal_id == journal.journal_id
                        )
                    )
                ).scalar_one_or_none()
                await session.commit()
                if row is not None:
                    updated = _record_from_values(_values_from_model(row))
                    write_json = getattr(self._repository, "_write_json", None)
                    if callable(write_json):
                        write_json(updated)
                    return updated
        return replace(journal, target_main_sha=target_main_sha)

    async def _refresh_locked(
        self,
        segment: str,
        request: LiveRefreshRequest,
        live: Path,
        staging: Path,
        journal: RefreshJournalRecord,
        policy: str,
        delta: timedelta | None,
        token: int,
        guard: FencingGuard | None = None,
        *,
        attempt: _RefreshAttempt,
        pre_stage_hook: Callable[
            [RefreshJournalRecord], Awaitable[str | None] | str | None
        ]
        | None = None,
        health_gate: Any | None = None,
        stage_export_override: StageExportPort | None = None,
        on_stage: Callable[[str], Awaitable[None]] | None = None,
        on_backup_progress: Callable[[float, dict[str, Any]], Awaitable[None]] | None = None,
        on_log: Callable[[str], Awaitable[None]] | None = None,
    ) -> LiveRefreshResult:
        backup = self._require_backup()
        stage_export = stage_export_override or self._require_stage_export()
        runtime = self._require_runtime()
        offline = journal.runtime_liveness
        assert offline is not None  # _quiesce records the admitted stop evidence.

        if guard is not None:
            await guard.assert_live()
        if on_backup_progress is not None:
            await on_backup_progress(
                0.15, {"phase": "backup", "message": "Creating a restore point"}
            )
        # Own the pin before creating its row so the backup API cannot remove
        # the artifact in the gap between read-back and BACKED_UP.
        journal = await self._transition(
            journal.journal_id,
            guard=guard,
            token=token,
            phase="BACKING_UP",
            pre_upgrade_backup_id=journal.journal_id,
        )
        receipt = await backup.create_pinned_backup(segment, live, operation_id=journal.journal_id)
        if (
            not isinstance(receipt, VerifiedBackupReceipt)
            or not receipt.backup_id
            or receipt.server_id != segment
            or receipt.operation_id != journal.journal_id
        ):
            raise BackupAdmissionError("Mandatory backup receipt does not match this refresh")
        attempt.backup_id = receipt.backup_id
        if on_backup_progress is not None:
            await on_backup_progress(
                0.45, {"phase": "snapshot", "message": "Saving a configuration snapshot"}
            )

        dynamic_class_c_paths: set[str] = set()
        try:
            dynamic_class_c_paths = await asyncio.to_thread(
                self._collect_dynamic_class_c,
                segment,
                live,
                request.target_main_sha,
                request.previous_main_sha,
            )
        except Exception:
            dynamic_class_c_paths = set()

        async def _capture_snapshot() -> None:
            snapshot = await asyncio.to_thread(
                self._class_c.create_snapshot,
                segment,
                live,
                dynamic_class_c=dynamic_class_c_paths,
                pinned=False,
            )
            attempt.snapshot_id = snapshot.snapshot_id

        await _finish_before_cancelling(_capture_snapshot())
        if guard is not None:
            await guard.assert_live()
        await _recheck_offline(runtime, offline, operation="refresh")
        _assert_no_session_lock(live)
        journal = await self._transition(
            journal.journal_id,
            guard=guard,
            token=token,
            phase="BACKED_UP",
            pre_upgrade_backup_id=attempt.backup_id,
            class_c_snapshot_id=attempt.snapshot_id,
        )
        await self._unpin_prior_completed_snapshots(segment, backup, guard)
        await self._orchestrator.prepare_prior_previous_tree(
            segment, retention_policy=policy, confirm_completed_until_confirm=True
        )

        effective_target_main_sha = request.target_main_sha
        if pre_stage_hook is not None:
            if guard is not None:
                await guard.assert_live()
            if on_backup_progress is not None and journal.previous_main_sha:
                await on_backup_progress(
                    0.72, {"phase": "merge", "message": "Merging the prepared upgrade"}
                )

            async def _merge_and_record() -> RefreshJournalRecord:
                attempt.merge_attempted = bool(journal.previous_main_sha)
                hook_result = pre_stage_hook(journal)
                if inspect.isawaitable(hook_result):
                    hook_result = await hook_result
                if isinstance(hook_result, str) and hook_result:
                    return await self._update_journal_target_main_sha(
                        journal, fencing_token=token, target_main_sha=hook_result
                    )
                return journal

            journal = await _finish_before_cancelling(_merge_and_record())
            effective_target_main_sha = journal.target_main_sha or effective_target_main_sha
        if on_backup_progress is not None:
            await on_backup_progress(0.95, {"phase": "ready", "message": "Restore point ready"})

        journal = await self._transition(
            journal.journal_id, guard=guard, token=token, phase="STAGING"
        )
        if on_stage is not None:
            await on_stage("STAGE_FILES")
        if guard is not None:
            await guard.assert_live()

        async def _stage() -> None:
            with staging_enospc_guard(staging, live_dir=live):
                export = partial(
                    stage_export,
                    staging,
                    effective_target_main_sha,
                    export_id=journal.export_id or request.export_id,
                    fencing_verifier=guard.check if guard is not None else _noop_fencing_verifier,
                )
                staged = (
                    export() if inspect.iscoroutinefunction(stage_export)
                    else await asyncio.to_thread(export)
                )
                if inspect.isawaitable(staged):
                    await staged

        await _finish_before_cancelling(_stage())

        superseded_paths = await asyncio.to_thread(
            _compute_upgrade_superseded_paths, live, staging, request
        )
        if request.edit_selection is not None:
            preview = await preview_server_edit(
                self._layout, segment, "deploy", effective_target_main_sha, root=live
            )
            try:
                explicit = await run_thread_shielded(
                    partial(preview.overlay, live, staging, request.edit_selection)
                )
            except ConflictError as exc:
                if request.start_after_apply:
                    raise MCSError(
                        "Live files conflict with main. Resolve conflicts before starting.",
                        code="LIVE_SYNC_CONFLICT",
                        http_status=409,
                        details={
                            "preview_id": preview.preview_id,
                            "main_sha": effective_target_main_sha,
                            "deployed_sha": request.previous_main_sha,
                            "conflicting_files": [
                                entry.path
                                for entry in preview.entries
                                if entry.action == "conflict"
                            ],
                        },
                    ) from exc
                raise
            superseded_paths.update(explicit)
            await _recheck_offline(runtime, offline, operation="refresh")
            _assert_no_session_lock(live)
            latest = await preview_server_edit(
                self._layout, segment, "deploy", effective_target_main_sha, root=live
            )
            try:
                latest.resolve(request.edit_selection)
                # A carry may change before staging, never during the overlay.
                if latest.live_sha256 != preview.live_sha256:
                    raise ConflictError("Live files changed while staging the deployment")
            except ConflictError as exc:
                if request.start_after_apply:
                    raise MCSError(
                        "Live files conflict with main. Resolve conflicts before starting.",
                        code="LIVE_SYNC_CONFLICT",
                        http_status=409,
                        details={
                            "preview_id": latest.preview_id,
                            "main_sha": effective_target_main_sha,
                            "deployed_sha": request.previous_main_sha,
                            "conflicting_files": [
                                entry.path
                                for entry in latest.entries
                                if entry.action == "conflict"
                            ],
                        },
                    ) from exc
                raise
        if on_stage is not None:
            await on_stage("SWAP_LIVE_TREE")
        carried = await _finish_before_cancelling(
            self._orchestrator.carry_and_swap(
                journal,
                fencing_token=token,
                retention_policy=policy,
                now=self._now(),
                guard=guard,
                superseded_paths=superseded_paths,
            )
        )
        journal = carried.journal

        repo_sf = getattr(self._repository, "_session_factory", None)
        prev_server_metadata = await _sync_server_metadata_from_lockfile(
            self._layout,
            server_id=segment,
            live_dir=live,
            target_main_sha=effective_target_main_sha,
            session_factory=repo_sf,
        )

        if request.run_health_gate:
            journal = await self._transition(
                journal.journal_id, guard=guard, token=token, phase="STARTING"
            )
            if on_stage is not None:
                await on_stage("HEALTH_GATE")
            mark_refresh_start = getattr(runtime, "mark_refresh_start", None)
            if callable(mark_refresh_start):
                mark_refresh_start(self._now())

        if request.run_health_gate or request.start_after_apply:
            # The start guard must recognize our active swap even without a health check.
            prepare_start = getattr(runtime, "prepare_start", None)
            if callable(prepare_start):
                prepare_start(journal.journal_id)
            try:
                started = await run_thread_shielded(runtime.start)
            except BaseException:
                await _restore_server_metadata_snapshot(repo_sf, segment, prev_server_metadata)
                raise
            if not started:
                await _restore_server_metadata_snapshot(repo_sf, segment, prev_server_metadata)
                raise ConflictError(f"Server '{segment}' failed to start after the swap")

        if not request.run_health_gate:
            health = HealthGateResult(passed=True, reason="Skipped by user")
        else:
            journal = await self._transition(
                journal.journal_id, guard=guard, token=token, phase="VERIFYING_HEALTH"
            )
            raw_health = await self._evaluator(runtime, health_gate=health_gate).evaluate()
            if isinstance(raw_health, HealthGateResult):
                health = raw_health
            elif hasattr(raw_health, "to_health_gate_result"):
                health = raw_health.to_health_gate_result()
            else:
                health = HealthGateResult(
                    passed=bool(getattr(raw_health, "passed", False)),
                    failed_step=getattr(raw_health, "failed_step", None),
                    reason=getattr(raw_health, "reason", None),
                )
            if not health.passed:
                await _restore_server_metadata_snapshot(repo_sf, segment, prev_server_metadata)
                if on_log is not None:
                    await on_log("Boot Check failed; restoring the previous live version...")
                rolled = await _finish_before_cancelling(
                    self._rollback.rollback(
                        segment,
                        journal.journal_id,
                        reason=health.reason or f"health gate failed at {health.failed_step}",
                        fencing_token=token,
                    )
                )
                if request.reset_main_ref_to and self._reset_main_ref is not None:
                    await run_thread_shielded(
                        partial(
                            self._reset_main_ref,
                            segment,
                            request.reset_main_ref_to,
                        )
                    )
                    await _sync_main_branch_head(
                        getattr(self._repository, "_session_factory", None),
                        segment,
                        request.reset_main_ref_to,
                    )
                return LiveRefreshResult(
                    journal=rolled.journal,
                    health=health,
                    class_c_snapshot_id=journal.class_c_snapshot_id,
                    pre_upgrade_backup_id=journal.pre_upgrade_backup_id,
                    rolled_back=True,
                )

        if on_stage is not None:
            await on_stage("FINALIZE")
        await reconcile_server_plugins(segment)

        if policy == RETENTION_UNTIL_HEALTH_GATE:
            # Record COMPLETED (terminal) before deleting the previous tree so a
            # crash can never leave a terminal-less VERIFYING_HEALTH journal
            # pointing at a tree that no longer exists.
            journal = await self._transition(
                journal.journal_id,
                guard=guard,
                token=token,
                phase="COMPLETED",
                previous_tree_retained=True,
            )
            if request.run_health_gate:
                await self._clean_previous(journal, guard)
                journal = await self._repository.get(journal.journal_id) or journal
        elif policy == RETENTION_UNTIL_CONFIRM:
            journal = await self._transition(
                journal.journal_id,
                guard=guard,
                token=token,
                phase="COMPLETED",
                previous_tree_retained=True,
            )
        else:
            expires_at = self._now() + (delta or timedelta(0))
            journal = await self._transition(
                journal.journal_id,
                guard=guard,
                token=token,
                phase="COMPLETED",
                previous_tree_retained=True,
                previous_tree_expires_at=expires_at,
            )
        return LiveRefreshResult(
            journal=journal,
            health=health,
            class_c_snapshot_id=journal.class_c_snapshot_id,
            pre_upgrade_backup_id=journal.pre_upgrade_backup_id,
        )

    async def _compensate(
        self,
        journal: RefreshJournalRecord,
        token: int,
        exc: BaseException,
        guard: FencingGuard | None = None,
        *,
        attempt: _RefreshAttempt | None = None,
    ) -> None:
        current = await self._repository.get(journal.journal_id)
        if current is None or current.terminal:
            return
        if guard is not None:
            # Never mutate a tree for a lease this writer no longer owns.
            await guard.assert_live()
        merged_main = attempt is not None and attempt.merge_attempted
        if current.phase in ("CARRIED", "STARTING", "HEALTH_CHECK", "VERIFYING_HEALTH"):
            with contextlib.suppress(Exception):
                await self._rollback.rollback(
                    journal.server_id,
                    journal.journal_id,
                    reason=f"refresh failed: {exc}"[:200],
                    fencing_token=token,
                )
            return
        if current.phase == "CARRYING":
            # The swap journal proves whether a swap may have happened; only
            # the no-swap-journal case is safe to fail clean after restoring
            # every journaled carried entry.
            swap_path = self._layout.journal / current.server_id / SWAP_JOURNAL_FILENAME
            if os.path.lexists(swap_path):
                with contextlib.suppress(Exception):
                    await self._rollback.rollback(
                        journal.server_id,
                        journal.journal_id,
                        reason=f"refresh failed during carry/swap: {exc}"[:200],
                        fencing_token=token,
                    )
                return
            try:
                if current.carried_entries and os.path.lexists(current.staging_path):
                    live = self._orchestrator._path_guard.validate_swap_path(
                        current.server_id,
                        current.live_path,
                        field="live_path",
                        live_root=current.live_path,
                    )
                    staging = self._orchestrator._path_guard.validate_swap_path(
                        current.server_id,
                        current.staging_path,
                        field="staging_path",
                        live_root=current.live_path,
                    )
                    await asyncio.to_thread(
                        restore_carried_entries,
                        live,
                        staging,
                        current.carried_entries,
                    )
                    await asyncio.to_thread(
                        assert_carried_entries_present,
                        live,
                        current.carried_entries,
                    )
                await self._clean_interrupted_stage(current, guard, merged_main=merged_main)
                await self._repository.transition(
                    journal.journal_id,
                    fencing_token=token,
                    phase="FAILED_CLEAN",
                    error=f"refresh aborted during complement carry: {exc}"[:200],
                )
            except Exception:
                logger.exception(
                    "Failed to clean interrupted CARRYING journal %s",
                    journal.journal_id,
                )
            return
        if current.phase in (
            "QUIESCING", "QUIESCED", "BACKING_UP", "BACKED_UP", "STAGING", "ROLLBACK_REQUIRED"
        ):
            await self._clean_interrupted_stage(current, guard, merged_main=merged_main)
            unverified = current.phase == "BACKING_UP"
            if attempt is not None and unverified:
                if attempt.backup_id:
                    await self._require_backup().set_pinned(
                        current.server_id, attempt.backup_id, False
                    )
                if attempt.snapshot_id:
                    await asyncio.to_thread(
                        self._class_c.unpin_snapshot, current.server_id, attempt.snapshot_id
                    )
            if attempt is not None and attempt.before_stop is not None:
                if not attempt.stop_confirmed:
                    # A timed-out stop may still be in flight. Leave the intent
                    # active rather than attempting to start against that stop.
                    return
                runtime = self._require_runtime()
                try:
                    observed = await asyncio.to_thread(runtime.runtime_liveness)
                    if observed.state != RuntimeState.STOPPED or (
                        observed.identity is not None
                        and observed.identity != attempt.before_stop.identity
                    ):
                        raise ConflictError("Cannot confirm the original runtime is stopped")
                    _assert_no_session_lock(Path(current.live_path))
                    if guard is not None:
                        await guard.assert_live()
                    prepare_start = getattr(runtime, "prepare_start", None)
                    if callable(prepare_start):
                        prepare_start(current.journal_id)
                    if not await run_thread_shielded(runtime.start):
                        raise ConflictError("Runtime did not restart after aborted refresh")
                except Exception as restart_error:
                    await self._repository.transition(
                        journal.journal_id,
                        fencing_token=token,
                        phase="QUIESCING",
                        error=(
                            f"runtime restart after aborted refresh failed: {restart_error}"[:200]
                        ),
                        runtime_liveness=attempt.before_stop,
                        pre_upgrade_backup_id="" if unverified else None,
                    )
                    return
            await self._repository.transition(
                journal.journal_id,
                fencing_token=token,
                phase="FAILED_CLEAN",
                pre_upgrade_backup_id="" if unverified else None,
                error=f"refresh aborted before the swap: {exc}"[:200],
            )

    async def _clean_interrupted_stage(
        self, journal: RefreshJournalRecord, guard: FencingGuard | None, *, merged_main: bool
    ) -> None:
        if guard is not None:
            await guard.assert_live()
        if (
            merged_main
            and self._reset_main_ref is not None
            and journal.previous_main_sha
            and journal.target_main_sha
            and journal.target_main_sha != journal.previous_main_sha
        ):
            await run_thread_shielded(
                partial(self._reset_main_ref, journal.server_id, journal.previous_main_sha)
            )
        if journal.phase in ("STAGING", "CARRYING"):
            staging = self._orchestrator._path_guard.validate_swap_path(
                journal.server_id, journal.staging_path, field="staging_path",
                live_root=journal.live_path,
            )

            def _remove_owned_stage() -> None:
                marker = staging / ".onx-complete.json"
                if staging.is_symlink() or marker.is_symlink():
                    return
                try:
                    data = json.loads(marker.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    return
                if isinstance(data, dict) and data.get("export_id") == journal.export_id:
                    shutil.rmtree(staging)

            await run_thread_shielded(_remove_owned_stage)

    async def _unpin_prior_completed_snapshots(
        self, segment: str, backup: BackupServicePort, guard: FencingGuard | None = None
    ) -> None:
        """Unpin artifacts of prior completed snapshots a new refresh supersedes.

        Called only after the new refresh has created its own backup and
        snapshot, so releasing the prior pins cannot strand the server
        without a rollback artifact.
        """
        for record in await self._repository.list_retained_previous_trees():
            if record.server_id != segment:
                continue
            if record.retention_policy != RETENTION_UNTIL_CONFIRM or record.phase != "COMPLETED":
                continue
            if record.pre_upgrade_backup_id:
                if guard is not None:
                    await guard.assert_live()
                await backup.set_pinned(segment, record.pre_upgrade_backup_id, False)
            if record.class_c_snapshot_id:
                if guard is not None:
                    await guard.assert_live()
                await asyncio.to_thread(
                    self._class_c.unpin_snapshot, segment, record.class_c_snapshot_id
                )

    async def _clean_previous(
        self, journal: RefreshJournalRecord, guard: FencingGuard | None = None
    ) -> bool:
        if guard is not None:
            await guard.assert_live()
        removed = await run_thread_shielded(
            partial(self._orchestrator.clean_previous_tree, journal)
        )
        if guard is not None:
            await guard.assert_live()
        await self._repository.mark_previous_tree_cleaned(journal.journal_id)
        return removed

    # ------------------------------------------------------------------
    # Explicit confirm/unpin and manual rollback
    # ------------------------------------------------------------------

    async def confirm_upgrade_unpin(
        self, server_id: str, journal_id: str | None = None
    ) -> RefreshJournalRecord:
        """Unpin the backup and Class-C snapshot and mark ``UPGRADE_CONFIRMED``."""
        _require_posix_live_refresh()
        segment = validate_server_segment(server_id)
        async with self._lease_context(segment) as lease:
            guard = lease.guard
            if guard is not None:
                await guard.assert_live()
            record = await self._load(segment, journal_id)
            if record.phase == "UPGRADE_CONFIRMED":
                return record
            if record.phase != "COMPLETED":
                raise ConflictError(
                    f"Refresh journal {record.journal_id} is {record.phase}; "
                    "only a COMPLETED upgrade can be confirmed"
                )
            if record.pre_upgrade_backup_id:
                backup = self._require_backup()
                if guard is not None:
                    await guard.assert_live()
                await backup.set_pinned(segment, record.pre_upgrade_backup_id, False)
            if record.class_c_snapshot_id:
                if guard is not None:
                    await guard.assert_live()
                await asyncio.to_thread(
                    self._class_c.unpin_snapshot,
                    segment,
                    record.class_c_snapshot_id,
                )
            if record.previous_tree_retained:
                await self._clean_previous(record, guard)
            if guard is not None:
                await guard.assert_live()
            return await self._repository.mark_upgrade_confirmed(
                record.journal_id, fencing_token=record.fencing_token
            )

    async def release_pins(
        self, server_id: str, journal_id: str | None = None
    ) -> RefreshJournalRecord:
        """Explicitly unpin a rolled-back/failed journal's backup and snapshot.

        ``ROLLED_BACK`` and ``FAILED_CLEAN`` journals deliberately keep their
        recovery artifacts pinned; an operator releases them only after
        deciding not to retry the refresh.
        """
        _require_posix_live_refresh()
        segment = validate_server_segment(server_id)
        async with self._lease_context(segment) as lease:
            guard = lease.guard
            if guard is not None:
                await guard.assert_live()
            record = await self._load(segment, journal_id)
            if record.phase not in ("ROLLED_BACK", "FAILED_CLEAN"):
                raise ConflictError(
                    f"Refresh journal {record.journal_id} is {record.phase}; "
                    "pins can only be released for ROLLED_BACK or FAILED_CLEAN"
                )
            if record.pre_upgrade_backup_id:
                backup = self._require_backup()
                if guard is not None:
                    await guard.assert_live()
                await backup.set_pinned(segment, record.pre_upgrade_backup_id, False)
            if record.class_c_snapshot_id:
                if guard is not None:
                    await guard.assert_live()
                await asyncio.to_thread(
                    self._class_c.unpin_snapshot,
                    segment,
                    record.class_c_snapshot_id,
                )
            return record

    async def rollback(
        self,
        server_id: str,
        journal_id: str | None = None,
        *,
        reason: str = "",
        run_health_gate: bool = False,
        on_stage: Callable[[str], Awaitable[None]] | None = None,
        on_restored: Callable[[], Awaitable[None]] | None = None,
        runtime_override: ManualRuntimeOverride | None = None,
    ) -> RollbackResult:
        """Roll back while holding the lifecycle then repo lease.

        ``run_health_gate`` is opt-in for direct callers; the HTTP schema keeps
        its own default for older clients. When enabled, the restored tree is
        booted and verified after the file/metadata rollback completes.
        """
        _require_posix_live_refresh()
        if runtime_override is not None:
            runtime_override.require_offline(run_health_gate)
        segment = validate_server_segment(server_id)
        async with self._lease_context(segment) as lease:
            active = await self._repository.get_active_for_server(segment)
            if active is not None and active.phase == "QUIESCING":
                raise RefreshRecoveryRequiredError(
                    segment, journal_id=active.journal_id, phase=active.phase
                )

            async def _restore() -> RollbackResult:
                restored = await self._rollback.rollback(
                    segment,
                    journal_id,
                    reason=reason,
                    fencing_token=lease.fencing_token,
                    runtime_override=runtime_override,
                )
                if on_restored is not None:
                    await on_restored()
                return restored

            result = await _finish_before_cancelling(_restore())
            if not run_health_gate:
                return result

            if on_stage is not None:
                await on_stage("HEALTH_GATE")
            runtime = self._require_runtime()
            try:
                started = await run_thread_shielded(runtime.start)
            except BaseException:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(runtime.stop)
                raise
            if not started:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(runtime.stop)
                raise ConflictError(
                    "Server failed to start after rollback; live files were restored"
                )
            try:
                health = await self._evaluator(runtime).evaluate()
            except asyncio.CancelledError:
                with contextlib.suppress(Exception):
                    await run_thread_shielded(runtime.stop)
                raise
            if not health.passed:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(runtime.stop)
                reason_text = health.reason or health.failed_step or "unknown"
                logger.warning(
                    "Post-rollback Boot Check failed for %s: %s",
                    segment,
                    reason_text,
                )
                raise ConflictError(
                    f"Boot Check failed after rollback: {reason_text}. "
                    "The restored server was left stopped."
                )
            return result

    async def _load(self, server_id: str, journal_id: str | None) -> RefreshJournalRecord:
        if journal_id is None:
            record = await self._repository.get_active_for_server(server_id)
            if record is None:
                record = await self._repository.get_latest_for_server(server_id)
            if record is None:
                raise NotFoundError(f"No refresh journal for server '{server_id}'")
        else:
            record = await self._repository.get(journal_id)
            if record is None:
                raise NotFoundError(f"Refresh journal '{journal_id}' not found")
        if record.server_id != server_id:
            raise ValidationError(
                "Refresh journal belongs to a different server", field="server_id"
            )
        return record


# ----------------------------------------------------------------------
# Application / bus commands (no HTTP routes)
# ----------------------------------------------------------------------


class RefreshServerCommand(Command):
    """Command wrapper for a seven-step live refresh."""

    server_id: str
    request: LiveRefreshRequest
    actor_id: str | None = None
    runtime_override: ManualRuntimeOverride | None = None
    reset_main_on_rollback: bool = False


class ConfirmUpgradeCommand(Command):
    """Command wrapper for the explicit confirm/unpin step."""

    server_id: str
    journal_id: str | None = None


class RollbackRefreshCommand(Command):
    """Command wrapper for a manual triad rollback."""

    server_id: str
    journal_id: str | None = None
    reason: str = ""
    run_health_gate: bool = False
    runtime_override: ManualRuntimeOverride | None = None


class ReleaseRefreshPinsCommand(Command):
    """Command wrapper for explicitly unpinning a rolled-back journal."""

    server_id: str
    journal_id: str | None = None


RefreshServiceFactory = (
    LiveRefreshService | Callable[[str], Awaitable[LiveRefreshService] | LiveRefreshService]
)


async def _resolve_refresh_service(
    service: RefreshServiceFactory,
    server_id: str,
    *,
    reset_main_on_rollback: bool = False,
) -> LiveRefreshService:
    """Resolve a per-request service, awaiting an async factory when supplied."""
    if isinstance(service, LiveRefreshService):
        return service
    try:
        params = inspect.signature(service).parameters
    except (TypeError, ValueError):
        params = {}
    if "reset_main_on_rollback" in params:
        result = service(server_id, reset_main_on_rollback=reset_main_on_rollback)  # type: ignore[operator]
    else:
        result = service(server_id)  # type: ignore[operator]
    if inspect.isawaitable(result):
        return await cast(Awaitable[LiveRefreshService], result)
    return cast(LiveRefreshService, result)


class RefreshServerCommandHandler(CommandHandler[RefreshServerCommand]):
    def __init__(self, service: RefreshServiceFactory) -> None:
        self._service = service

    async def handle(self, command: RefreshServerCommand) -> CommandResult:
        return CommandResult(success=True, data=await self(command))

    async def __call__(self, command: RefreshServerCommand) -> LiveRefreshResult:
        if command.request.server_id != command.server_id:
            raise ValidationError(
                "command server_id does not match the refresh request",
                field="server_id",
            )
        service = await _resolve_refresh_service(
            self._service,
            command.server_id,
            reset_main_on_rollback=bool(
                getattr(command, "reset_main_on_rollback", False)
            ),
        )
        if command.runtime_override is not None:
            return await service.refresh(command.request, runtime_override=command.runtime_override)
        return await service.refresh(command.request)


class ConfirmUpgradeCommandHandler(CommandHandler[ConfirmUpgradeCommand]):
    def __init__(self, service: RefreshServiceFactory) -> None:
        self._service = service

    async def handle(self, command: ConfirmUpgradeCommand) -> CommandResult:
        return CommandResult(success=True, data=await self(command))

    async def __call__(self, command: ConfirmUpgradeCommand) -> RefreshJournalRecord:
        service = await _resolve_refresh_service(self._service, command.server_id)
        return await service.confirm_upgrade_unpin(command.server_id, command.journal_id)


class RollbackRefreshCommandHandler(CommandHandler[RollbackRefreshCommand]):
    def __init__(self, service: RefreshServiceFactory) -> None:
        self._service = service

    async def handle(self, command: RollbackRefreshCommand) -> CommandResult:
        return CommandResult(success=True, data=await self(command))

    async def __call__(self, command: RollbackRefreshCommand) -> RollbackResult:
        service = await _resolve_refresh_service(self._service, command.server_id)
        return await service.rollback(
            command.server_id,
            command.journal_id,
            reason=command.reason,
            run_health_gate=command.run_health_gate,
            **({"runtime_override": command.runtime_override} if command.runtime_override else {}),
        )


class ReleaseRefreshPinsCommandHandler(CommandHandler[ReleaseRefreshPinsCommand]):
    def __init__(self, service: RefreshServiceFactory) -> None:
        self._service = service

    async def handle(self, command: ReleaseRefreshPinsCommand) -> CommandResult:
        return CommandResult(success=True, data=await self(command))

    async def __call__(self, command: ReleaseRefreshPinsCommand) -> RefreshJournalRecord:
        service = await _resolve_refresh_service(self._service, command.server_id)
        return await service.release_pins(command.server_id, command.journal_id)


__all__ = [
    "CRASH_PATTERNS",
    "DEFAULT_SPACE_HEADROOM",
    "PREVIOUS_SUFFIX",
    "RETENTION_UNTIL_CONFIRM",
    "RETENTION_UNTIL_HEALTH_GATE",
    "ROLLBACK_SUFFIX",
    "SESSION_LOCK_FILENAME",
    "STAGING_SUFFIX",
    "STEP_BOOT_LOG",
    "STEP_PROCESS_ALIVE",
    "STEP_READINESS",
    "STEP_STABILITY",
    "BackupServicePort",
    "CarrySwapResult",
    "ConfirmUpgradeCommand",
    "ConfirmUpgradeCommandHandler",
    "FencingGuard",
    "HealthGateEvaluator",
    "HealthGateResult",
    "LiveRefreshRequest",
    "LiveRefreshResult",
    "LiveRefreshService",
    "RefreshOrchestrator",
    "RefreshServerCommand",
    "RefreshServerCommandHandler",
    "RefreshServiceFactory",
    "ReleaseRefreshPinsCommand",
    "ReleaseRefreshPinsCommandHandler",
    "RollbackRefreshCommand",
    "RollbackRefreshCommandHandler",
    "RollbackResult",
    "ServerRuntimePort",
    "StageExportPort",
    "Tier1BackupServiceAdapter",
    "TriadRollbackService",
    "assert_carried_entries_present",
    "carry_complement_entries",
    "check_refresh_free_space",
    "check_swap_preconditions",
    "check_worktree_locks",
    "discover_complement_entries",
    "parse_retention_policy",
    "previous_tree_path",
    "required_free_bytes",
    "restore_carried_entries",
    "run_health_gate",
    "run_thread_shielded",
    "staging_enospc_guard",
]
