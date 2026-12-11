"""Tracked ``Operation`` pipelines for manual live refresh and rollback.

``POST /versioning/refresh`` (Restore to Live / Deploy main) and
``POST /versioning/rollback`` (Undo Last Deploy) can run in the background
with ``background=true``. These helpers drive the shared ``OperationService``
so the UI can render real ordered steps, per-artifact local cache evidence,
and an honest terminal state (a health-gate auto-rollback is a ``FAILED``
operation, never a green success).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import stat
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any

from app.core.host_state import HostStateLayout
from app.modules.versioning.application.refresh_orchestrator import (
    LiveRefreshRequest,
    LiveRefreshResult,
    LiveRefreshService,
)

STEP_VERIFY_CACHE = "VERIFY_CACHE"
STEP_STAGE_FILES = "STAGE_FILES"
STEP_SWAP_LIVE_TREE = "SWAP_LIVE_TREE"
STEP_HEALTH_GATE = "HEALTH_GATE"
STEP_FINALIZE = "FINALIZE"

REFRESH_STEPS: list[dict[str, Any]] = [
    {
        "step_id": STEP_VERIFY_CACHE,
        "sequence": 1,
        "message_key": "Verify Local Cache (CAS & LEC)",
    },
    {
        "step_id": STEP_STAGE_FILES,
        "sequence": 2,
        "message_key": "Stage Files from Cache",
    },
    {
        "step_id": STEP_SWAP_LIVE_TREE,
        "sequence": 3,
        "message_key": "Backup & Swap Live Tree",
    },
    {
        "step_id": STEP_HEALTH_GATE,
        "sequence": 4,
        "message_key": "Boot Check",
    },
    {
        "step_id": STEP_FINALIZE,
        "sequence": 5,
        "message_key": "Finalize",
    },
]

ROLLBACK_STEPS: list[dict[str, Any]] = [
    {
        "step_id": STEP_SWAP_LIVE_TREE,
        "sequence": 1,
        "message_key": "Restore Previous Live Tree",
    },
    {
        "step_id": STEP_HEALTH_GATE,
        "sequence": 2,
        "message_key": "Boot Check",
    },
    {
        "step_id": STEP_FINALIZE,
        "sequence": 3,
        "message_key": "Finalize",
    },
]

ROLLED_BACK_NOTE = "Automatically rolled back to previous live version"
SUCCESS_PHASES = ("COMPLETED", "UPGRADE_CONFIRMED")


def _pretty_loader(loader_id: str) -> str:
    text = (loader_id or "server").strip()
    return text[:1].upper() + text[1:]


def _hash_regular_file(path: Path) -> str | None:
    try:
        st = path.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _heal_missing_blob(cas: Any, roots: Iterable[Path], entry: Any) -> bool:
    """Ingest a missing CAS blob from a hash-matching local file, if present.

    Only an exact SHA-256 match with the lockfile entry is accepted; a
    mismatched file is never ingested under the expected digest.
    """
    from app.core.allowlist import validate_canonical_relpath

    expected = str(getattr(entry, "sha256", "") or "")
    try:
        relpath = validate_canonical_relpath(str(entry.path))
    except ValueError:
        return False
    for root in roots:
        candidate = Path(root).joinpath(*relpath.split("/"))
        if _hash_regular_file(candidate) != expected:
            continue
        with contextlib.suppress(Exception):
            if cas.put_file(candidate) == expected and cas.has(expected):
                return True
    return False


def cas_search_roots(live_dir: str | os.PathLike[str]) -> list[Path]:
    """Live directory plus every branch worktree directory for this server."""
    live = Path(live_dir)
    roots = [live]
    base = live / ".onx" / "worktrees"
    if base.is_dir() and not base.is_symlink():
        for current, dirs, _files in os.walk(base, topdown=True, followlinks=False):
            dirs[:] = [d for d in dirs if not (Path(current) / d).is_symlink()]
            roots.append(Path(current))
    return roots


def verify_local_cache(
    layout: HostStateLayout,
    lockfile: Any,
    search_roots: Iterable[Path] | None = None,
) -> list[dict[str, Any]]:
    """Check every Class-A artifact and the LEC against local stores only.

    Never touches the network. A lockfile artifact missing from CAS is
    recovered when a file with the exact lockfile SHA-256 already exists
    under one of ``search_roots`` (the server's live directory or branch
    worktrees); mismatched files are rejected. Returns artifact rows shaped
    for ``OperationStepper`` (``cached`` or ``missing``).
    """
    from app.modules.versioning.domain.lockfile import parse_lec_key
    from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas
    from app.modules.versioning.infrastructure.clean_export import _LEC_TREES

    artifacts: list[dict[str, Any]] = []
    if lockfile is None:
        return artifacts
    cas = ArtifactCas(layout.cas)
    roots = list(search_roots or ())
    loader_id = str(getattr(getattr(lockfile, "loader", None), "id", "") or "")
    mc = str(getattr(lockfile, "mc", "") or "")
    for entry in getattr(lockfile, "files", ()):
        path = str(entry.path)
        name = f"{_pretty_loader(loader_id)} {mc}" if path == "server.jar" else path
        present = False
        with contextlib.suppress(Exception):
            present = bool(cas.has(entry.sha256))
        if not present and roots:
            present = _heal_missing_blob(cas, roots, entry)
        optional = bool(getattr(entry, "optional", False))
        artifacts.append(
            {
                "name": name,
                "kind": "server_core" if path == "server.jar" else "addon",
                "path": path,
                "status": "cached" if present else "missing",
                "source": "local CAS",
                "optional": optional,
                "progress_pct": 100 if present else 0,
                "bytes_total": int(getattr(entry, "size", 0) or 0),
            }
        )
    lec = getattr(lockfile, "lec", None)
    if lec is not None:
        lec_ok = False
        with contextlib.suppress(Exception):
            parts = parse_lec_key(lec.key)
            lec_root = Path(layout.lec) / lec.key
            trees = _LEC_TREES.get(parts.loader, ())
            lec_ok = (
                lec_root.is_dir()
                and not lec_root.is_symlink()
                and any((lec_root / tree).is_dir() for tree in trees)
            )
        artifacts.append(
            {
                "name": f"Runtime Cache ({_pretty_loader(loader_id)} {mc})",
                "kind": "runtime_cache",
                "path": str(lec.key),
                "status": "cached" if lec_ok else "missing",
                "source": "local LEC",
                "optional": False,
                "progress_pct": 100 if lec_ok else 0,
            }
        )
    return artifacts


def missing_required(artifacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [a for a in artifacts if a["status"] == "missing" and not a.get("optional")]


class TrackedPipelineError(Exception):
    """Raised internally to fail a tracked operation with a stable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


async def run_tracked_refresh(
    *,
    op_service: Any,
    op_id: str,
    service: LiveRefreshService,
    request: LiveRefreshRequest,
    layout: HostStateLayout,
    target_label: str,
    target_short_sha: str,
) -> LiveRefreshResult | None:
    """Run VERIFY_CACHE -> STAGE_FILES -> SWAP -> HEALTH_GATE -> FINALIZE.

    Returns the refresh result (also for a rolled-back run). Terminal state is
    always recorded on the operation; exceptions are swallowed after being
    recorded so a detached task never leaks an unhandled error.
    """
    current = STEP_VERIFY_CACHE

    async def _log(message: str, level: str = "info") -> None:
        with contextlib.suppress(Exception):
            await op_service.emit_log(op_id, message, level=level, step_id=current)

    async def _advance(next_step: str) -> None:
        nonlocal current
        if await op_service.is_cancellation_requested(op_id):
            raise asyncio.CancelledError
        if next_step == current:
            return
        with contextlib.suppress(Exception):
            await op_service.complete_step(op_id, current)
        current = next_step
        with contextlib.suppress(Exception):
            await op_service.start_step(op_id, next_step)
        messages = {
            STEP_STAGE_FILES: "Staging files from local CAS & LEC (no network)...",
            STEP_SWAP_LIVE_TREE: "Swapping live directory atomically...",
            STEP_HEALTH_GATE: (
                "Booting container - Boot Check "
                "(process, boot log, readiness, stability)..."
            ),
            STEP_FINALIZE: "Finalizing restore...",
        }
        msg = messages.get(next_step)
        if msg:
            await _log(msg)

    try:
        await op_service.start_step(op_id, STEP_VERIFY_CACHE)
        await _log(f"Verifying local cache for {target_label} (no downloads)...")
        artifacts = await asyncio.to_thread(
            verify_local_cache,
            layout,
            request.target_lockfile,
            cas_search_roots(request.live_dir),
        )
        with contextlib.suppress(Exception):
            await op_service.record_step_progress(
                op_id, STEP_VERIFY_CACHE, 1.0, {"artifacts": artifacts}
            )
        for art in artifacts:
            if art["status"] == "cached":
                await _log(f"\u2713 {art['name']} \u2014 Cached ({art['source']})")
            else:
                await _log(f"\u2717 {art['name']} \u2014 Missing", "error")
        missing = missing_required(artifacts)
        if missing:
            names = ", ".join(a["name"] for a in missing[:6])
            raise TrackedPipelineError(
                "CACHE_MISSING",
                f"Required artifacts are missing from the local cache: {names}. "
                "Restore never downloads; re-create or re-resolve this "
                "version's artifacts, then retry.",
            )

        await _advance(STEP_STAGE_FILES)

        async def _on_stage(stage: str) -> None:
            nonlocal current
            if stage == STEP_FINALIZE and not request.run_health_gate:
                if await op_service.is_cancellation_requested(op_id):
                    raise asyncio.CancelledError
                with contextlib.suppress(Exception):
                    await op_service.complete_step(op_id, current)
                with contextlib.suppress(Exception):
                    await op_service.skip_step(
                        op_id,
                        STEP_HEALTH_GATE,
                        message="Skipped by user",
                        context={
                            "skipped": True,
                            "reason": "Skipped by user",
                            "checks": [
                                {
                                    "id": "startup_log",
                                    "label": "Boot Check Verification",
                                    "status": "skipped",
                                    "detail": "Skipped by user",
                                }
                            ],
                        },
                    )
                await _log("Boot Check skipped by user.")
                if request.start_after_apply:
                    await _log("Starting server with applied changes...")
                current = STEP_FINALIZE
                with contextlib.suppress(Exception):
                    await op_service.start_step(op_id, STEP_FINALIZE)
                await _log("Finalizing restore...")
                return
            await _advance(stage)

        result = await service.refresh(request, on_stage=_on_stage, on_log=_log)

        phase = str(getattr(result.journal, "phase", "") or "")
        if result.rolled_back or phase not in SUCCESS_PHASES:
            reason = (
                getattr(result.health, "reason", None)
                or getattr(result.journal, "error", None)
                or "Boot Check failed"
            )
            await _log(f"Boot Check failed: {reason}", "error")
            await _log(ROLLED_BACK_NOTE, "warning")
            with contextlib.suppress(Exception):
                await op_service.fail_step(
                    op_id, current, error=f"{reason}. {ROLLED_BACK_NOTE}"[:500]
                )
            with contextlib.suppress(Exception):
                await op_service.fail_operation(
                    op_id,
                    "HEALTH_GATE_FAILED",
                    f"{reason}. {ROLLED_BACK_NOTE}"[:500],
                    failed_step_id=current,
                )
            return result

        await _advance(STEP_FINALIZE)
        await _log(f"Restored live server to {target_short_sha} ({target_label})")
        await op_service.complete_step(op_id, STEP_FINALIZE)
        await op_service.complete_operation(op_id)
        return result
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            await _log("Operation cancelled.", "warning")
            await op_service.handle_cancelled_error(op_id, failed_step_id=current)
        raise
    except BaseException as exc:  # noqa: BLE001 - recorded on the operation
        code = str(getattr(exc, "code", "INTERNAL_ERROR") or "INTERNAL_ERROR")[:64]
        message = str(exc)[:500] or exc.__class__.__name__
        await _log(f"Restore failed: {message}", "error")
        with contextlib.suppress(Exception):
            await op_service.fail_step(op_id, current, error=message)
        with contextlib.suppress(Exception):
            await op_service.fail_operation(
                op_id, code, message, failed_step_id=current
            )
        return None


async def run_tracked_rollback(
    *,
    op_service: Any,
    op_id: str,
    rollback: Callable[[Callable[[str], Awaitable[None]]], Awaitable[Any]],
) -> Any | None:
    """Run a manual rollback as ``SWAP_LIVE_TREE`` -> ``HEALTH_GATE`` -> ``FINALIZE``."""
    current = STEP_SWAP_LIVE_TREE

    async def _log(message: str, level: str = "info") -> None:
        with contextlib.suppress(Exception):
            await op_service.emit_log(op_id, message, level=level, step_id=current)

    async def _on_stage(stage: str) -> None:
        nonlocal current
        if stage != STEP_HEALTH_GATE:
            return
        if await op_service.is_cancellation_requested(op_id):
            raise asyncio.CancelledError
        await op_service.complete_step(op_id, current)
        current = STEP_HEALTH_GATE
        await op_service.start_step(op_id, current)
        await _log("Booting the restored server for Boot Check verification...")

    try:
        await op_service.start_step(op_id, STEP_SWAP_LIVE_TREE)
        await _log(
            "Stopping server and restoring previous live tree, "
            "Class-C snapshot and backup..."
        )
        if await op_service.is_cancellation_requested(op_id):
            raise asyncio.CancelledError
        res = await rollback(_on_stage)
        if current == STEP_HEALTH_GATE:
            await _log("Post-rollback Boot Check verification passed.")
        await op_service.complete_step(op_id, current)
        if current == STEP_SWAP_LIVE_TREE:
            with contextlib.suppress(Exception):
                await op_service.skip_step(
                    op_id,
                    STEP_HEALTH_GATE,
                    message="Skipped by user",
                    context={"skipped": True, "reason": "Skipped by user"},
                )
            await _log("Post-rollback Boot Check skipped.")
        current = STEP_FINALIZE
        await op_service.start_step(op_id, STEP_FINALIZE)
        await _log("Previous live version restored; metadata and refs synchronized.")
        await op_service.complete_step(op_id, STEP_FINALIZE)
        await op_service.complete_operation(op_id)
        return res
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            await op_service.handle_cancelled_error(op_id, failed_step_id=current)
        raise
    except BaseException as exc:  # noqa: BLE001 - recorded on the operation
        code = str(getattr(exc, "code", "INTERNAL_ERROR") or "INTERNAL_ERROR")[:64]
        message = str(exc)[:500] or exc.__class__.__name__
        await _log(f"Rollback failed: {message}", "error")
        with contextlib.suppress(Exception):
            await op_service.fail_step(op_id, current, error=message)
        with contextlib.suppress(Exception):
            await op_service.fail_operation(
                op_id, code, message, failed_step_id=current
            )
        return None


def new_background_task(
    op_service: Any,
    op: Any,
    coro: Awaitable[Any],
    *,
    name: str,
) -> asyncio.Task[Any]:
    """Detach ``coro`` and register it with the operation executor."""
    task = asyncio.ensure_future(coro)
    with contextlib.suppress(Exception):
        task.set_name(name)
    op_service.executor.register_task(op.id, task, server_id=op.target_id)
    timeout = op.timeout_seconds
    op_service.executor.schedule_timeout_watch(
        op.id, timeout, soft_warn_seconds=600 if timeout >= 600 else (67 * timeout) // 100
    )
    return task


__all__ = [
    "REFRESH_STEPS",
    "cas_search_roots",
    "ROLLBACK_STEPS",
    "ROLLED_BACK_NOTE",
    "SUCCESS_PHASES",
    "TrackedPipelineError",
    "missing_required",
    "new_background_task",
    "run_tracked_refresh",
    "run_tracked_rollback",
    "verify_local_cache",
]
