"""Crash-safe journaled directory swap (OD-v8.7-2).

A live tree is replaced by a staged tree with a single ``RENAME_EXCHANGE``
where the kernel and filesystem support it. Otherwise the swap uses the
journaled two-step rename:

1. ``SWAPPING_OUT_LIVE``: ``live`` -> ``live.prev``
2. ``SWAPPING_IN_STAGING``: ``staging`` -> ``live``
3. ``SWAP_COMPLETED``

Each journal phase is fsynced before the corresponding rename, so a crash can
be reconciled back to the pre-swap tree by :func:`recover_interrupted_swap`.
The old tree is left at ``staging`` (exchange) or ``live.prev`` (fallback) for
the caller to verify and remove; this module never deletes a tree.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import json
import os
import platform
import sys
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from app.core.exceptions import ConflictError, ValidationError
from app.core.host_state import validate_server_segment
from app.modules.versioning.infrastructure.fs_atomic import atomic_write_private

AT_FDCWD = -100
RENAME_EXCHANGE = 2

PHASE_PREPARED = "PREPARED"
PHASE_SWAPPING_OUT_LIVE = "SWAPPING_OUT_LIVE"
PHASE_SWAPPING_IN_STAGING = "SWAPPING_IN_STAGING"
PHASE_SWAP_COMPLETED = "SWAP_COMPLETED"
PHASE_SWAP_ROLLED_BACK = "SWAP_ROLLED_BACK"
PHASE_RECOVERY_REQUIRED = "RECOVERY_REQUIRED"

SwapPhase = Literal[
    "PREPARED",
    "SWAPPING_OUT_LIVE",
    "SWAPPING_IN_STAGING",
    "SWAP_COMPLETED",
    "SWAP_ROLLED_BACK",
    "RECOVERY_REQUIRED",
]
SwapRecoveryStatus = Literal[
    "none", "unchanged", "completed", "rolled_back", "recovery_required"
]
SwapClassificationState = Literal[
    "unchanged", "already_swapped", "completed", "rolled_back", "ambiguous"
]

_EXPORT_MARKER_NAME = ".onx-complete.json"
TREE_IDENTITY_MARKER_NAME = ".onx-tree-identity.json"
ROLE_LIVE_PREIMAGE = "live_preimage"
ROLE_STAGED_REPLACEMENT = "staged_replacement"
TreeIdentityRole = Literal["live_preimage", "staged_replacement"]
_TREE_IDENTITY_ROLES = frozenset({ROLE_LIVE_PREIMAGE, ROLE_STAGED_REPLACEMENT})

_PHASES = frozenset(
    {
        PHASE_PREPARED,
        PHASE_SWAPPING_OUT_LIVE,
        PHASE_SWAPPING_IN_STAGING,
        PHASE_SWAP_COMPLETED,
        PHASE_SWAP_ROLLED_BACK,
        PHASE_RECOVERY_REQUIRED,
    }
)
_SYS_RENAMEAT2 = {
    "x86_64": 316,
    "amd64": 316,
    "aarch64": 276,
    "arm64": 276,
    "i386": 353,
    "i686": 353,
    "armv7l": 382,
    "armv6l": 382,
    "ppc64le": 357,
    "ppc64": 357,
    "s390x": 347,
    "riscv64": 276,
}
_UNSUPPORTED_ERRNOS = frozenset(
    {
        errno.ENOSYS,
        errno.EINVAL,
        getattr(errno, "ENOTSUP", errno.EINVAL),
        getattr(errno, "EOPNOTSUPP", errno.EINVAL),
    }
)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _absolute_path(raw: str | os.PathLike[str], field: str) -> Path:
    try:
        text = os.fspath(raw)
    except TypeError as exc:
        raise ValidationError(f"{field} must be a filesystem path", field=field) from exc
    if not isinstance(text, str) or not text:
        raise ValidationError(f"{field} must be a non-empty path", field=field)
    if not os.path.isabs(text):
        raise ValidationError(f"{field} must be an absolute path", field=field)
    path = Path(os.path.abspath(text))
    if path.name in ("", ".", ".."):
        raise ValidationError(f"{field} is not a usable directory", field=field)
    if path.is_symlink():
        raise ValidationError(f"{field} must not be a symlink", field=field)
    return path


def _existing_directory(raw: str | os.PathLike[str], field: str) -> Path:
    path = _absolute_path(raw, field)
    if os.path.realpath(path) != str(path):
        raise ValidationError(f"{field} must not contain a symlinked component", field=field)
    if not path.is_dir():
        raise ValidationError(f"{field} is not an existing directory", field=field)
    return path


def _declared_path(raw: str, field: str) -> Path:
    """Validate a path recorded in a journal, which may no longer exist."""
    path = _absolute_path(raw, field)
    if os.path.realpath(path.parent) != str(path.parent):
        raise ValidationError(f"{field} parent must not contain a symlinked component", field=field)
    return path


def _is_posix() -> bool:
    return os.name == "posix"


def _fsync_parent(path: Path) -> None:
    if not _is_posix():
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path.parent, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_modified_parents(*paths: Path) -> None:
    """Fsync every distinct parent directory mutated by a swap or rename."""
    seen: set[str] = set()
    for path in paths:
        parent_key = str(path.parent)
        if parent_key in seen:
            continue
        seen.add(parent_key)
        _fsync_parent(path)


@dataclass(frozen=True)
class TreeIdentityMarker:
    """Durable physical identity marker stored inside a live or staged tree."""

    operation_id: str
    transaction_id: str
    generation: str
    server_id: str
    role: TreeIdentityRole
    written_at: str = ""
    schema_version: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.operation_id, str) or not self.operation_id:
            raise ValidationError("operation_id must be a non-empty string", field="operation_id")
        if not isinstance(self.transaction_id, str) or not self.transaction_id:
            raise ValidationError(
                "transaction_id must be a non-empty string", field="transaction_id"
            )
        if not isinstance(self.generation, str) or not self.generation:
            raise ValidationError("generation must be a non-empty string", field="generation")
        validate_server_segment(self.server_id)
        if self.role not in _TREE_IDENTITY_ROLES:
            raise ValidationError("Unknown tree identity role", field="role")


def write_tree_identity_marker(directory: Path, marker: TreeIdentityMarker) -> Path:
    """Atomically write and fsync a tree identity marker inside ``directory``."""
    target = _existing_directory(directory, "directory")
    marker_path = target / TREE_IDENTITY_MARKER_NAME
    payload = (
        json.dumps(
            {
                "schema_version": marker.schema_version,
                "operation_id": marker.operation_id,
                "transaction_id": marker.transaction_id,
                "generation": marker.generation,
                "server_id": marker.server_id,
                "role": marker.role,
                "written_at": marker.written_at or _utc_now(),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")
    atomic_write_private(marker_path, payload, mode=0o600, fsync_parent=True)
    return marker_path


def inspect_tree_identity_marker(directory: Path) -> tuple[TreeIdentityMarker | None, str | None]:
    """Read and validate a tree identity marker, distinguishing absent vs corrupt."""
    marker_path = directory / TREE_IDENTITY_MARKER_NAME
    if not os.path.lexists(marker_path):
        return None, None
    if marker_path.is_symlink() or not marker_path.is_file():
        return None, f"tree identity marker is not a regular file: {marker_path}"
    try:
        raw = marker_path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"unable to read tree identity marker: {exc}"
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"tree identity marker is not valid JSON: {exc}"
    if not isinstance(data, dict):
        return None, "tree identity marker must be a JSON object"
    required = ("operation_id", "transaction_id", "generation", "server_id", "role")
    missing = [key for key in required if not isinstance(data.get(key), str) or not data.get(key)]
    if missing:
        return None, f"tree identity marker missing fields: {', '.join(missing)}"
    try:
        marker = TreeIdentityMarker(
            operation_id=str(data["operation_id"]),
            transaction_id=str(data["transaction_id"]),
            generation=str(data["generation"]),
            server_id=str(data["server_id"]),
            role=data["role"],
            written_at=str(data.get("written_at", "")),
            schema_version=int(data.get("schema_version", 1)),
        )
    except (TypeError, ValueError, ValidationError) as exc:
        return None, f"tree identity marker is invalid: {exc}"
    return marker, None


def read_tree_identity_marker(directory: Path) -> TreeIdentityMarker | None:
    """Return a valid :class:`TreeIdentityMarker` or ``None`` if absent/invalid."""
    marker, _ = inspect_tree_identity_marker(directory)
    return marker


def _matches_tree_identity(
    marker: TreeIdentityMarker | None,
    *,
    server_id: str,
    transaction_id: str,
    generation: str,
    role: TreeIdentityRole,
) -> bool:
    return (
        marker is not None
        and marker.server_id == server_id
        and marker.transaction_id == transaction_id
        and marker.generation == generation
        and marker.role == role
    )


def _verify_tree_identity_on_disk(
    directory: Path,
    *,
    server_id: str,
    transaction_id: str,
    generation: str,
    role: TreeIdentityRole,
) -> bool:
    if not os.path.lexists(directory) or directory.is_symlink() or not directory.is_dir():
        return False
    marker, err = inspect_tree_identity_marker(directory)
    if err is not None:
        return False
    return _matches_tree_identity(
        marker,
        server_id=server_id,
        transaction_id=transaction_id,
        generation=generation,
        role=role,
    )


def safe_remove_staged_tree(
    path: Path,
    *,
    expected_server_id: str,
    expected_transaction_id: str | None = None,
    live_preimage_generation: str | None = None,
) -> bool:
    """Delete ``path`` ONLY if its physical identity marker proves it is owned staged scratch.

    Never deletes a directory carrying ``role == 'live_preimage'``, a matching
    ``live_preimage_generation``, a missing/corrupt marker, or a foreign server/transaction.
    """
    import shutil

    if not os.path.lexists(path) or path.is_symlink() or not path.is_dir():
        return False
    marker, err = inspect_tree_identity_marker(path)
    if err is not None or marker is None:
        return False
    if marker.role != ROLE_STAGED_REPLACEMENT:
        return False
    if live_preimage_generation and marker.generation == live_preimage_generation:
        return False
    if marker.server_id != expected_server_id:
        return False
    if expected_transaction_id and (
        marker.transaction_id != expected_transaction_id
        and marker.operation_id != expected_transaction_id
    ):
        return False
    try:
        shutil.rmtree(path)
    except OSError:
        return False
    return True


def _validated_digest(value: str, field: str) -> str:
    if not isinstance(value, str) or any(ch not in "0123456789abcdef" for ch in value):
        raise ValidationError(f"{field} must be a lowercase hexadecimal object id", field=field)
    if len(value) not in (40, 64):
        raise ValidationError(f"{field} must be 40 or 64 hexadecimal characters", field=field)
    return value


@dataclass(frozen=True)
class SwapJournalRecord:
    """One on-disk Refresh Journal row for a directory swap."""

    journal_id: str
    server_id: str
    phase: str
    live_path: str
    staging_path: str
    previous_path: str
    previous_main_sha: str = ""
    target_main_sha: str = ""
    pre_upgrade_backup_id: str = ""
    class_c_snapshot_id: str = ""
    export_id: str = ""
    keep_previous: bool = False
    used_exchange: bool = False
    error: str = ""
    updated_at: str = ""
    operation_id: str = ""
    live_tree_generation: str = ""
    staged_tree_generation: str = ""
    operation_kind: str = ""
    retained_previous_path: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.journal_id, str) or not self.journal_id:
            raise ValidationError("journal_id must be a non-empty string", field="journal_id")
        validate_server_segment(self.server_id)
        if self.phase not in _PHASES:
            raise ValidationError("Unknown swap journal phase", field="phase")
        for name in ("live_path", "staging_path", "previous_path"):
            value = getattr(self, name)
            if not isinstance(value, str) or not os.path.isabs(value):
                raise ValidationError(f"{name} must be an absolute path", field=name)
        for name in ("previous_main_sha", "target_main_sha"):
            value = getattr(self, name)
            if value:
                _validated_digest(value, name)
        if type(self.used_exchange) is not bool:
            raise ValidationError("used_exchange must be a boolean", field="used_exchange")
        if type(self.keep_previous) is not bool:
            raise ValidationError("keep_previous must be a boolean", field="keep_previous")
        if not isinstance(self.export_id, str):
            raise ValidationError("export_id must be a string", field="export_id")


class DirectorySwapJournal:
    """Atomic, fsynced JSON journal for one server's directory swap."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self._path = _absolute_path(path, "journal_path")
        if self._path.exists() and self._path.is_symlink():
            raise ValidationError("Journal path must not be a symlink", field="journal_path")

    @property
    def path(self) -> Path:
        return self._path

    def write(self, record: SwapJournalRecord) -> None:
        payload = (json.dumps(asdict(record), sort_keys=True, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as exc:
            raise ValidationError(
                f"Unable to create journal directory: {exc}", field="journal_path"
            ) from exc
        if self._path.parent.is_symlink():
            raise ValidationError("Journal directory must not be a symlink", field="journal_path")
        atomic_write_private(self._path, payload, mode=0o600, fsync_parent=True)

    def read(self) -> SwapJournalRecord | None:
        try:
            if self._path.is_symlink():
                raise ValidationError("Journal path must not be a symlink", field="journal_path")
            raw = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ValidationError(
                f"Unable to read swap journal: {exc}", field="journal_path"
            ) from exc
        try:
            data = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidationError("Swap journal is not valid JSON", field="journal_path") from exc
        if not isinstance(data, dict):
            raise ValidationError("Swap journal must be a JSON object", field="journal_path")
        required = {
            "journal_id",
            "server_id",
            "phase",
            "live_path",
            "staging_path",
            "previous_path",
        }
        missing = sorted(required.difference(data))
        if missing:
            raise ValidationError(
                "Swap journal is missing required fields",
                field="journal_path",
                details={"missing": missing},
            )
        try:
            return SwapJournalRecord(
                journal_id=str(data["journal_id"]),
                server_id=str(data["server_id"]),
                phase=str(data["phase"]),
                live_path=str(data["live_path"]),
                staging_path=str(data["staging_path"]),
                previous_path=str(data["previous_path"]),
                previous_main_sha=str(data.get("previous_main_sha", "")),
                target_main_sha=str(data.get("target_main_sha", "")),
                pre_upgrade_backup_id=str(data.get("pre_upgrade_backup_id", "")),
                class_c_snapshot_id=str(data.get("class_c_snapshot_id", "")),
                export_id=str(data.get("export_id", "")),
                keep_previous=bool(data.get("keep_previous", False)),
                used_exchange=bool(data.get("used_exchange", False)),
                error=str(data.get("error", "")),
                updated_at=str(data.get("updated_at", "")),
                operation_id=str(data.get("operation_id", "")),
                live_tree_generation=str(data.get("live_tree_generation", "")),
                staged_tree_generation=str(data.get("staged_tree_generation", "")),
                operation_kind=str(data.get("operation_kind", "")),
                retained_previous_path=str(data.get("retained_previous_path", "")),
            )
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                "Swap journal has invalid field types", field="journal_path"
            ) from exc


@dataclass(frozen=True)
class SwapResult:
    journal_id: str
    live_path: Path
    previous_tree_path: Path
    journal_path: Path
    used_exchange: bool
    live_tree_generation: str = ""
    staged_tree_generation: str = ""


@dataclass(frozen=True)
class SwapRecoveryResult:
    status: SwapRecoveryStatus
    record: SwapJournalRecord | None = None
    reason: str = ""


@dataclass(frozen=True)
class SwapClassification:
    """Disk-state classification for a possibly interrupted swap."""

    state: SwapClassificationState
    live_marker: dict[str, object] | None = None
    staging_marker: dict[str, object] | None = None
    live_identity: TreeIdentityMarker | None = None
    staging_identity: TreeIdentityMarker | None = None
    previous_identity: TreeIdentityMarker | None = None
    ambiguity_reason: str = ""


def _read_export_marker(directory: Path) -> dict[str, object] | None:
    marker = directory / _EXPORT_MARKER_NAME
    if not os.path.lexists(marker):
        return None
    if marker.is_symlink() or not marker.is_file():
        return None
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def classify_swap_state(record: SwapJournalRecord) -> SwapClassification:
    """Classify disk state for a journal record without touching any tree.

    Uses physical :class:`TreeIdentityMarker` records when present on the
    journal (``live_tree_generation`` / ``staged_tree_generation``) and falls
    back to legacy ``export_id`` markers for older journals. Contradictory or
    corrupt markers yield ``ambiguous`` so recovery fences rather than guesses.
    """
    live = _declared_path(record.live_path, "live_path")
    staging = _declared_path(record.staging_path, "staging_path")
    previous = _declared_path(record.previous_path, "previous_path")
    live_marker = _read_export_marker(live)
    staging_marker = _read_export_marker(staging)

    live_id, live_err = inspect_tree_identity_marker(live)
    staging_id, staging_err = inspect_tree_identity_marker(staging)
    previous_id, previous_err = inspect_tree_identity_marker(previous)

    has_identity_contract = bool(record.live_tree_generation and record.staged_tree_generation)

    def _result(state: SwapClassificationState, reason: str = "") -> SwapClassification:
        return SwapClassification(
            state=state,
            live_marker=live_marker,
            staging_marker=staging_marker,
            live_identity=live_id,
            staging_identity=staging_id,
            previous_identity=previous_id,
            ambiguity_reason=reason,
        )

    if record.phase == PHASE_RECOVERY_REQUIRED:
        return _result("ambiguous", record.error or "journal already marked RECOVERY_REQUIRED")

    if has_identity_contract:
        for label, err in (
            ("live", live_err),
            ("staging", staging_err),
            ("previous", previous_err),
        ):
            if err is not None:
                return _result("ambiguous", f"{label} {err}")
        for label, ident in (
            ("live", live_id),
            ("staging", staging_id),
            ("previous", previous_id),
        ):
            if ident is not None and ident.server_id != record.server_id:
                return _result(
                    "ambiguous",
                    f"{label} tree identity server_id {ident.server_id!r} != {record.server_id!r}",
                )

        live_is_new = _matches_tree_identity(
            live_id,
            server_id=record.server_id,
            transaction_id=record.journal_id,
            generation=record.staged_tree_generation,
            role=ROLE_STAGED_REPLACEMENT,
        )
        live_is_old = _matches_tree_identity(
            live_id,
            server_id=record.server_id,
            transaction_id=record.journal_id,
            generation=record.live_tree_generation,
            role=ROLE_LIVE_PREIMAGE,
        )
        staging_is_old = _matches_tree_identity(
            staging_id,
            server_id=record.server_id,
            transaction_id=record.journal_id,
            generation=record.live_tree_generation,
            role=ROLE_LIVE_PREIMAGE,
        )
        staging_is_new = _matches_tree_identity(
            staging_id,
            server_id=record.server_id,
            transaction_id=record.journal_id,
            generation=record.staged_tree_generation,
            role=ROLE_STAGED_REPLACEMENT,
        )

        if record.phase == PHASE_SWAP_COMPLETED:
            if not os.path.lexists(live):
                return _result("ambiguous", "SWAP_COMPLETED journal has missing live tree")
            if live_is_old:
                return _result(
                    "ambiguous", "SWAP_COMPLETED journal contradicts live_preimage marker at live"
                )
            return _result("completed")

        if record.phase == PHASE_SWAP_ROLLED_BACK:
            if not os.path.lexists(live):
                return _result("ambiguous", "SWAP_ROLLED_BACK journal has missing live tree")
            if live_is_new:
                return _result(
                    "ambiguous",
                    "SWAP_ROLLED_BACK journal contradicts staged_replacement marker at live",
                )
            return _result("rolled_back")

        if record.phase == PHASE_PREPARED:
            if live_is_new and (staging_is_old or not os.path.lexists(staging)):
                return _result("already_swapped")
            if live_is_old and (staging_is_new or not os.path.lexists(staging)):
                return _result("unchanged")
            return _result(
                "ambiguous",
                "PREPARED journal markers do not match either pre-swap or post-exchange state",
            )

        if record.phase in (PHASE_SWAPPING_OUT_LIVE, PHASE_SWAPPING_IN_STAGING):
            if live_is_new:
                return _result("already_swapped")
            if live_is_old:
                return _result("unchanged")
            return _result("ambiguous", f"in-flight fallback phase {record.phase} requires check")

    if record.phase == PHASE_SWAP_COMPLETED:
        return _result("completed")
    if record.phase == PHASE_SWAP_ROLLED_BACK:
        return _result("rolled_back")
    if (
        record.export_id
        and record.phase in (PHASE_PREPARED, PHASE_SWAPPING_IN_STAGING)
        and live_marker is not None
        and live_marker.get("export_id") == record.export_id
    ):
        return _result("already_swapped")
    return _result("unchanged")


def _validate_pair(live: Path, staging: Path) -> Path:
    if live == staging:
        raise ValidationError("Live and staging directories must differ", field="staging")
    previous = live.with_name(live.name + ".prev")
    if staging == previous:
        raise ValidationError("Staging directory must not be the .prev path", field="staging")
    if os.path.lexists(previous):
        raise ConflictError(f"Swap previous path already exists: {previous}")
    try:
        if os.path.commonpath([str(live), str(staging)]) in (str(live), str(staging)):
            raise ValidationError(
                "Live and staging directories must not contain each other", field="staging"
            )
    except ValueError as exc:
        raise ValidationError(
            "Live and staging directories are not comparable", field="staging"
        ) from exc
    if os.lstat(live).st_dev != os.lstat(staging).st_dev:
        raise ValidationError(
            "Live and staging directories must be on the same filesystem", field="staging"
        )
    return previous


def _load_libc() -> ctypes.CDLL | None:
    if sys.platform != "linux":
        return None
    try:
        return ctypes.CDLL(None, use_errno=True)
    except OSError:
        return None


def rename_exchange(live: Path, staging: Path) -> bool:
    """Exchange two directories, returning ``False`` when unsupported.

    A supported exchange is a single atomic metadata operation. Unsupported
    kernels/filesystems return ``False`` so the caller uses the journaled
    two-step fallback; unexpected errors are raised.
    """
    libc = _load_libc()
    if libc is None:
        return False
    live_b = os.fsencode(str(live))
    staging_b = os.fsencode(str(staging))
    ctypes.set_errno(0)
    try:
        func = getattr(libc, "renameat2", None)
        if func is not None:
            func.argtypes = [
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_uint,
            ]
            func.restype = ctypes.c_int
            rc = func(AT_FDCWD, live_b, AT_FDCWD, staging_b, RENAME_EXCHANGE)
        else:
            syscall_number = _SYS_RENAMEAT2.get(platform.machine().lower())
            if syscall_number is None:
                return False
            libc.syscall.restype = ctypes.c_long
            rc = libc.syscall(
                ctypes.c_long(syscall_number),
                ctypes.c_int(AT_FDCWD),
                ctypes.c_char_p(live_b),
                ctypes.c_int(AT_FDCWD),
                ctypes.c_char_p(staging_b),
                ctypes.c_uint(RENAME_EXCHANGE),
            )
    except (AttributeError, OSError):
        return False

    if rc == 0:
        return True
    error = ctypes.get_errno()
    if error in _UNSUPPORTED_ERRNOS:
        return False
    if error == 0:
        error = errno.EIO
    raise OSError(error, os.strerror(error), str(live))


def swap_directories(
    live_dir: str | os.PathLike[str],
    staging_dir: str | os.PathLike[str],
    journal: DirectorySwapJournal,
    *,
    server_id: str,
    previous_main_sha: str = "",
    target_main_sha: str = "",
    pre_upgrade_backup_id: str = "",
    class_c_snapshot_id: str = "",
    export_id: str = "",
    keep_previous: bool = False,
    exchange_supported: bool | None = None,
    operation_id: str = "",
    transaction_id: str = "",
    live_tree_generation: str = "",
    staged_tree_generation: str = "",
    operation_kind: str = "",
) -> SwapResult:
    """Atomically replace ``live_dir`` with ``staging_dir``.

    ``exchange_supported=False`` forces the journaled fallback. The caller
    owns the old tree afterwards: it is at ``staging_dir`` after an exchange
    and at ``<live_dir>.prev`` after a fallback. This module never deletes a
    tree. ``keep_previous`` records the caller's intent to retain the old tree
    so crash recovery cannot mistake it for an unfinalized staging directory.
    """
    segment = validate_server_segment(server_id)
    live = _existing_directory(live_dir, "live_dir")
    staging = _existing_directory(staging_dir, "staging_dir")
    previous = _validate_pair(live, staging)

    journal_id = transaction_id or uuid.uuid4().hex
    eff_operation_id = operation_id or journal_id
    live_gen = live_tree_generation or uuid.uuid4().hex
    staged_gen = staged_tree_generation or uuid.uuid4().hex
    if live_gen == staged_gen:
        raise ValidationError(
            "Live and staged tree generations must differ", field="staged_tree_generation"
        )

    # Write durable, unique physical identity markers into both trees before
    # persisting PREPARED or performing any filesystem rename.
    if not _verify_tree_identity_on_disk(
        live,
        server_id=segment,
        transaction_id=journal_id,
        generation=live_gen,
        role=ROLE_LIVE_PREIMAGE,
    ):
        write_tree_identity_marker(
            live,
            TreeIdentityMarker(
                operation_id=eff_operation_id,
                transaction_id=journal_id,
                generation=live_gen,
                server_id=segment,
                role=ROLE_LIVE_PREIMAGE,
                written_at=_utc_now(),
            ),
        )
    if not _verify_tree_identity_on_disk(
        staging,
        server_id=segment,
        transaction_id=journal_id,
        generation=staged_gen,
        role=ROLE_STAGED_REPLACEMENT,
    ):
        write_tree_identity_marker(
            staging,
            TreeIdentityMarker(
                operation_id=eff_operation_id,
                transaction_id=journal_id,
                generation=staged_gen,
                server_id=segment,
                role=ROLE_STAGED_REPLACEMENT,
                written_at=_utc_now(),
            ),
        )

    def record(
        phase: SwapPhase,
        *,
        used_exchange: bool = False,
        error: str = "",
    ) -> SwapJournalRecord:
        return SwapJournalRecord(
            journal_id=journal_id,
            server_id=segment,
            phase=phase,
            live_path=str(live),
            staging_path=str(staging),
            previous_path=str(previous),
            previous_main_sha=previous_main_sha,
            target_main_sha=target_main_sha,
            pre_upgrade_backup_id=pre_upgrade_backup_id,
            class_c_snapshot_id=class_c_snapshot_id,
            export_id=export_id,
            keep_previous=keep_previous,
            used_exchange=used_exchange,
            error=error[:256],
            updated_at=_utc_now(),
            operation_id=eff_operation_id,
            live_tree_generation=live_gen,
            staged_tree_generation=staged_gen,
            operation_kind=operation_kind,
        )

    journal.write(record(PHASE_PREPARED))

    if exchange_supported is not False:
        try:
            exchanged = rename_exchange(live, staging)
        except OSError as exc:
            if _verify_tree_identity_on_disk(
                live,
                server_id=segment,
                transaction_id=journal_id,
                generation=live_gen,
                role=ROLE_LIVE_PREIMAGE,
            ):
                with contextlib.suppress(Exception):
                    journal.write(record(PHASE_SWAP_ROLLED_BACK, error=str(exc)))
            else:
                with contextlib.suppress(Exception):
                    journal.write(
                        record(PHASE_RECOVERY_REQUIRED, error=f"exchange error: {exc}")
                    )
            raise
        if exchanged:
            _fsync_modified_parents(live, staging)
            journal.write(record(PHASE_SWAP_COMPLETED, used_exchange=True))
            return SwapResult(
                journal_id=journal_id,
                live_path=live,
                previous_tree_path=staging,
                journal_path=journal.path,
                used_exchange=True,
                live_tree_generation=live_gen,
                staged_tree_generation=staged_gen,
            )
        if exchange_supported is True:
            journal.write(record(PHASE_SWAP_ROLLED_BACK, error="RENAME_EXCHANGE unsupported"))
            raise ValidationError(
                "RENAME_EXCHANGE is not supported by this filesystem",
                field="exchange_supported",
            )

    try:
        journal.write(record(PHASE_SWAPPING_OUT_LIVE))
        os.rename(live, previous)
        _fsync_parent(live)

        journal.write(record(PHASE_SWAPPING_IN_STAGING))
        os.rename(staging, live)
        _fsync_modified_parents(live, staging)
    except BaseException as exc:
        rollback_error: str | None = None
        if not os.path.lexists(live) and os.path.lexists(previous):
            try:
                os.rename(previous, live)
                _fsync_parent(live)
            except OSError as rb_exc:
                rollback_error = str(rb_exc)

        # Write SWAP_ROLLED_BACK ONLY after physically verifying the original
        # live preimage identity is back at live_path and .prev is gone.
        live_verified = (
            rollback_error is None
            and os.path.lexists(live)
            and not os.path.lexists(previous)
            and _verify_tree_identity_on_disk(
                live,
                server_id=segment,
                transaction_id=journal_id,
                generation=live_gen,
                role=ROLE_LIVE_PREIMAGE,
            )
        )
        if live_verified:
            with contextlib.suppress(Exception):
                journal.write(record(PHASE_SWAP_ROLLED_BACK, error=str(exc)))
        else:
            detail = (
                f"fallback rollback failed ({rollback_error}): {exc}"
                if rollback_error is not None
                else f"fallback rollback unverified: {exc}"
            )
            with contextlib.suppress(Exception):
                journal.write(record(PHASE_RECOVERY_REQUIRED, error=detail))
        raise

    journal.write(record(PHASE_SWAP_COMPLETED))
    return SwapResult(
        journal_id=journal_id,
        live_path=live,
        previous_tree_path=previous,
        journal_path=journal.path,
        used_exchange=False,
        live_tree_generation=live_gen,
        staged_tree_generation=staged_gen,
    )


def recover_interrupted_swap(
    journal: DirectorySwapJournal,
) -> SwapRecoveryResult:
    """Reconcile a swap interrupted by a crash, restoring a consistent tree.

    Inspects physical :class:`TreeIdentityMarker` records on ``live``,
    ``staging``, and ``.prev`` when recorded in the journal rather than
    guessing by filename alone. Contradictory, missing, or corrupt states are
    fenced as ``RECOVERY_REQUIRED`` with all candidate trees preserved.
    Strictly idempotent across repeated invocations.
    """
    record = journal.read()
    if record is None:
        return SwapRecoveryResult(status="none")

    live = _declared_path(record.live_path, "live_path")
    staging = _declared_path(record.staging_path, "staging_path")
    previous = _declared_path(record.previous_path, "previous_path")
    live_exists = os.path.lexists(live)
    staging_exists = os.path.lexists(staging)
    previous_exists = os.path.lexists(previous)
    has_identity_contract = bool(record.live_tree_generation and record.staged_tree_generation)

    def finish(
        phase: SwapPhase,
        status: SwapRecoveryStatus,
        *,
        error: str = "",
        used_exchange: bool | None = None,
        reason: str = "",
    ) -> SwapRecoveryResult:
        updated = SwapJournalRecord(
            journal_id=record.journal_id,
            server_id=record.server_id,
            phase=phase,
            live_path=record.live_path,
            staging_path=record.staging_path,
            previous_path=record.previous_path,
            previous_main_sha=record.previous_main_sha,
            target_main_sha=record.target_main_sha,
            pre_upgrade_backup_id=record.pre_upgrade_backup_id,
            class_c_snapshot_id=record.class_c_snapshot_id,
            export_id=record.export_id,
            keep_previous=record.keep_previous,
            used_exchange=(
                record.used_exchange if used_exchange is None else used_exchange
            ),
            error=error[:256],
            updated_at=_utc_now(),
            operation_id=record.operation_id,
            live_tree_generation=record.live_tree_generation,
            staged_tree_generation=record.staged_tree_generation,
            operation_kind=record.operation_kind,
            retained_previous_path=record.retained_previous_path,
        )
        try:
            journal.write(updated)
        except OSError:
            if phase == PHASE_RECOVERY_REQUIRED:
                return SwapRecoveryResult(
                    status="recovery_required",
                    record=record,
                    reason=reason or error,
                )
            raise
        return SwapRecoveryResult(status=status, record=updated, reason=reason or error)

    def fence(reason: str) -> SwapRecoveryResult:
        if record.phase == PHASE_RECOVERY_REQUIRED:
            return SwapRecoveryResult(
                status="recovery_required",
                record=record,
                reason=record.error or reason,
            )
        return finish(
            PHASE_RECOVERY_REQUIRED,
            "recovery_required",
            error=reason,
            reason=reason,
        )

    if record.phase == PHASE_RECOVERY_REQUIRED:
        return SwapRecoveryResult(
            status="recovery_required",
            record=record,
            reason=record.error or "swap journal requires manual recovery",
        )

    classification = classify_swap_state(record)

    if record.phase in (PHASE_SWAP_COMPLETED, PHASE_SWAP_ROLLED_BACK):
        if classification.state == "ambiguous":
            return fence(
                classification.ambiguity_reason
                or f"disk markers contradict terminal phase {record.phase}"
            )
        return SwapRecoveryResult(
            status="completed" if record.phase == PHASE_SWAP_COMPLETED else "rolled_back",
            record=record,
        )

    if has_identity_contract:
        live_is_new = _matches_tree_identity(
            classification.live_identity,
            server_id=record.server_id,
            transaction_id=record.journal_id,
            generation=record.staged_tree_generation,
            role=ROLE_STAGED_REPLACEMENT,
        )
        live_is_old = _matches_tree_identity(
            classification.live_identity,
            server_id=record.server_id,
            transaction_id=record.journal_id,
            generation=record.live_tree_generation,
            role=ROLE_LIVE_PREIMAGE,
        )
        prev_is_old = _matches_tree_identity(
            classification.previous_identity,
            server_id=record.server_id,
            transaction_id=record.journal_id,
            generation=record.live_tree_generation,
            role=ROLE_LIVE_PREIMAGE,
        )

        if record.phase == PHASE_PREPARED:
            if classification.state == "already_swapped":
                _fsync_modified_parents(live, staging)
                return finish(PHASE_SWAP_COMPLETED, "completed", used_exchange=True)
            if classification.state == "unchanged" and live_exists:
                return SwapRecoveryResult(status="unchanged", record=record)
            return fence(
                classification.ambiguity_reason
                or "PREPARED swap journal has contradictory or missing tree markers"
            )

        if record.phase == PHASE_SWAPPING_OUT_LIVE:
            if live_exists and previous_exists:
                return fence("SWAPPING_OUT_LIVE found both live and .prev trees")
            if previous_exists and not live_exists:
                if not prev_is_old:
                    return fence("SWAPPING_OUT_LIVE .prev tree does not carry live_preimage marker")
                os.rename(previous, live)
                _fsync_parent(live)
                if not _verify_tree_identity_on_disk(
                    live,
                    server_id=record.server_id,
                    transaction_id=record.journal_id,
                    generation=record.live_tree_generation,
                    role=ROLE_LIVE_PREIMAGE,
                ):
                    return fence("SWAPPING_OUT_LIVE rollback verification failed at live")
                return finish(PHASE_SWAP_ROLLED_BACK, "rolled_back")
            if live_exists and not previous_exists:
                if not live_is_old:
                    return fence("SWAPPING_OUT_LIVE live tree does not carry live_preimage marker")
                return finish(PHASE_SWAP_ROLLED_BACK, "rolled_back")
            return fence("SWAPPING_OUT_LIVE lost both live and .prev trees")

        if record.phase == PHASE_SWAPPING_IN_STAGING:
            if live_exists and previous_exists:
                if live_is_new and prev_is_old:
                    _fsync_modified_parents(live, staging)
                    return finish(PHASE_SWAP_COMPLETED, "completed")
                return fence(
                    "SWAPPING_IN_STAGING found contradictory markers on live and .prev trees"
                )
            if previous_exists and not live_exists:
                if not prev_is_old:
                    return fence(
                        "SWAPPING_IN_STAGING .prev tree does not carry live_preimage marker"
                    )
                os.rename(previous, live)
                _fsync_parent(live)
                if not _verify_tree_identity_on_disk(
                    live,
                    server_id=record.server_id,
                    transaction_id=record.journal_id,
                    generation=record.live_tree_generation,
                    role=ROLE_LIVE_PREIMAGE,
                ):
                    return fence("SWAPPING_IN_STAGING rollback verification failed at live")
                return finish(PHASE_SWAP_ROLLED_BACK, "rolled_back")
            if live_exists and not previous_exists:
                if live_is_old:
                    return finish(PHASE_SWAP_ROLLED_BACK, "rolled_back")
                if live_is_new:
                    _fsync_modified_parents(live, staging)
                    return finish(PHASE_SWAP_COMPLETED, "completed")
                return fence(
                    "SWAPPING_IN_STAGING live tree carries neither expected generation marker"
                )
            return fence("SWAPPING_IN_STAGING lost both live and .prev trees")

    if record.phase == PHASE_PREPARED:
        if classification.state == "already_swapped":
            # The exchange happened but the process died before the journal
            # recorded SWAP_COMPLETED. The old live tree is now at staging.
            _fsync_modified_parents(live, staging)
            return finish(PHASE_SWAP_COMPLETED, "completed", used_exchange=True)
        if live_exists:
            return SwapRecoveryResult(status="unchanged", record=record)
        if previous_exists:
            os.rename(previous, live)
            _fsync_parent(live)
            return finish(PHASE_SWAP_ROLLED_BACK, "rolled_back")
        raise ValidationError(
            "Prepared swap journal has neither a live nor a previous tree",
            field="journal_path",
        )

    if record.phase == PHASE_SWAPPING_OUT_LIVE:
        if previous_exists and live_exists:
            raise ConflictError("Swap journal found both live and .prev trees")
        if previous_exists:
            os.rename(previous, live)
            _fsync_parent(live)
            return finish(PHASE_SWAP_ROLLED_BACK, "rolled_back")
        if live_exists:
            return finish(PHASE_SWAP_ROLLED_BACK, "rolled_back")
        raise ValidationError(
            "Swap journal lost both the live and previous trees", field="journal_path"
        )

    if record.phase == PHASE_SWAPPING_IN_STAGING:
        if live_exists and previous_exists:
            if staging_exists:
                return finish(PHASE_SWAP_ROLLED_BACK, "rolled_back")
            return finish(PHASE_SWAP_COMPLETED, "completed")
        if previous_exists:
            os.rename(previous, live)
            _fsync_parent(live)
            return finish(PHASE_SWAP_ROLLED_BACK, "rolled_back")
        if live_exists:
            if staging_exists:
                return finish(PHASE_SWAP_ROLLED_BACK, "rolled_back")
            return finish(PHASE_SWAP_COMPLETED, "completed")
        raise ValidationError(
            "Swap journal lost both the live and previous trees", field="journal_path"
        )

    raise ValidationError("Unknown swap journal phase", field="phase")


__all__ = [
    "DirectorySwapJournal",
    "PHASE_PREPARED",
    "PHASE_RECOVERY_REQUIRED",
    "PHASE_SWAP_COMPLETED",
    "PHASE_SWAP_ROLLED_BACK",
    "PHASE_SWAPPING_IN_STAGING",
    "PHASE_SWAPPING_OUT_LIVE",
    "ROLE_LIVE_PREIMAGE",
    "ROLE_STAGED_REPLACEMENT",
    "SwapClassification",
    "SwapJournalRecord",
    "SwapRecoveryResult",
    "SwapResult",
    "TREE_IDENTITY_MARKER_NAME",
    "TreeIdentityMarker",
    "classify_swap_state",
    "inspect_tree_identity_marker",
    "read_tree_identity_marker",
    "recover_interrupted_swap",
    "rename_exchange",
    "safe_remove_staged_tree",
    "swap_directories",
    "write_tree_identity_marker",
]
