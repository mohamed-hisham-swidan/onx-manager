"""FastAPI routers for Modpacks, 1-Click Safe Upgrades, Server Settings, and Loader Cache."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import hashlib
import io
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
import zipfile
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import replace as dataclass_replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol, cast

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile
from sqlalchemy import select

from app.api.deps import (
    get_event_bus,
    require_admin_or_owner,
    require_server_permission,
)
from app.api.v1.routers.versioning import get_branch_runtime_service
from app.api.v1.schemas.modpacks_upgrades import (
    ApplyUpgradeRequest,
    CachedLoaderServer,
    CacheUsageResponse,
    LecEntryResponse,
    LecGcRequest,
    LecGcResponse,
    LecPrewarmRequest,
    LecPrewarmResponse,
    ModpackInspectResponse,
    ModpackInstallRequest,
    ModpackInstallResponse,
    PlanUpgradeRequest,
    PrepareUpgradeTestRequest,
    PrepareUpgradeTestResponse,
    RollbackUpgradeRequest,
    ServerP55SettingsResponse,
    ServerP55SettingsUpdateRequest,
    ServerUpgradeListResponse,
    ServerUpgradeResponse,
)
from app.api.v1.schemas.versioning import PortSetSchema, StartBranchRunResponse
from app.core.allowlist import (
    classify,
    open_safe_path_fd,
    resolve_safe_disk_path,
    validate_canonical_relpath,
)
from app.core.config import AppSettings
from app.core.event_bus import EventBus
from app.core.exceptions import (
    BranchProtectedError,
    BranchRuntimeActiveError,
    CasUnsupportedPlatformError,
    ConflictError,
    CurseForgeApiKeyMissingError,
    DownloadError,
    InfrastructureError,
    InvalidJarError,
    LecMissingError,
    ManualDownloadRequiredError,
    MCSError,
    ModpackFormatError,
    NotFoundError,
    ServerModeVersioningDisabledError,
    ValidationError,
)
from app.core.host_state import (
    HostStateLayout,
    ensure_host_state_layout,
    validate_server_segment,
)
from app.core.persistence.db import database
from app.core.settings_store import effective_startup_timeout
from app.core.upstream import upstream_segment
from app.modules.operations.application.services.operation_service import (
    OperationService,
    get_operation_service,
)
from app.modules.operations.domain.aggregate import Operation
from app.modules.operations.domain.enums import OperationStatus, OperationType
from app.modules.operations.domain.exceptions import OperationTerminalConflictError
from app.modules.operations.infrastructure.models import OperationModel
from app.modules.plugin.application.commands.reconcile_plugins import reconcile_server_plugins
from app.modules.plugin.infrastructure.jar_metadata_parser import parse_jar_metadata
from app.modules.server.infrastructure.models import ServerModel
from app.modules.server.infrastructure.signal_detection import poll_boot_signals
from app.modules.versioning.application.lockfile_service import LockfileService
from app.modules.versioning.application.modpack_lockfile_builder import (
    build_lockfile_from_install_plan,
)
from app.modules.versioning.application.modpack_upgrade_service import (
    DISCARDABLE_PRE_APPLY_STATUSES,
    ModpackUpgradeService,
    _install_plan_from_dict,
    _write_safe_file,
    extract_upgrade_branch_policy,
    is_forward_mc_upgrade,
)
from app.modules.versioning.application.refresh_operation import ROLLBACK_STEPS
from app.modules.versioning.application.refresh_orchestrator import (
    LiveRefreshService,
    Tier1BackupServiceAdapter,
    check_worktree_locks,
)
from app.modules.versioning.application.repo_lease import RepoLeaseManager
from app.modules.versioning.application.scheduling.admission import (
    MAX_CONCURRENT_BRANCH_RUNS_LIMIT,
    build_branch_limit_error,
)
from app.modules.versioning.application.upgrade_health_gate import (
    UpgradeHealthGateEvaluator,
    validate_health_gate_timeout,
)
from app.modules.versioning.domain.events import (
    ModpackArchiveProgressEvent,
    ModpackInstalledEvent,
    ServerP55SettingsUpdatedEvent,
    UpgradeAppliedEvent,
    UpgradeBranchPreparedEvent,
    UpgradeConfirmedEvent,
    UpgradeManualBlockerResolvedEvent,
    UpgradePlannedEvent,
    UpgradeRolledBackEvent,
    UpgradeTestStartedEvent,
)
from app.modules.versioning.domain.lockfile import (
    EnvServer,
    LoaderRef,
    LockfileFile,
    LockfileV21,
    Origin,
    dump_lockfile,
    parse_lec_key,
    parse_lockfile,
)
from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas
from app.modules.versioning.infrastructure.class_c_snapshot import ClassCSnapshotService
from app.modules.versioning.infrastructure.clean_export import CleanExportService
from app.modules.versioning.infrastructure.curseforge_adapter import (
    download_curseforge_plan_files,
    parse_curseforge_zip,
    resolve_manual_download_upload,
)
from app.modules.versioning.infrastructure.download_allowlist import (
    ALL_NORMATIVE_DOWNLOAD_HOSTS,
    DEFAULT_MAX_DOWNLOAD_BYTES,
    MAX_FILE_DOWNLOAD_TIMEOUT,
    RollingSpeedTracker,
    VerifiedDownloadResult,
    download_modrinth_archive,
)
from app.modules.versioning.infrastructure.fs_atomic import atomic_write_private
from app.modules.versioning.infrastructure.git_branches import GitBranchService
from app.modules.versioning.infrastructure.git_merge import GitMergeService
from app.modules.versioning.infrastructure.git_repository import (
    GitRepositoryService,
    _normalize_server_properties,
)
from app.modules.versioning.infrastructure.git_save_commit import GitSaveCommitService
from app.modules.versioning.infrastructure.lec_builder import LecBuilder
from app.modules.versioning.infrastructure.lec_store import (
    LecStore,
    _remove_tree,
)
from app.modules.versioning.infrastructure.lec_store import (
    _unix_args_relpath as lec_unix_args_relpath,
)
from app.modules.versioning.infrastructure.models import (
    LoaderEnvCacheEntryModel,
    ServerBranchModel,
    ServerRuntimeModel,
)
from app.modules.versioning.infrastructure.modpack_icons import (
    SERVER_ICON_PATH,
    download_modpack_icon,
)
from app.modules.versioning.infrastructure.modpack_parser import (
    InstallPlan,
    InstallPlanFile,
    InstallPlanOverride,
    build_server_icon_override,
    parse_mrpack,
    read_zip_member_bounded,
    replace_plan,
    require_safe_zip_compression,
)
from app.modules.versioning.infrastructure.panel_secret_store import resolve_curseforge_api_key
from app.modules.versioning.infrastructure.refresh_journal import RefreshJournalRepository
from app.modules.versioning.infrastructure.secret_scanner import scan_bytes
from app.modules.versioning.infrastructure.transfer_telemetry import TransferTelemetry

logger = logging.getLogger(__name__)

# Short-lived snapshot for the loader-cache listing and usage endpoints. The
# fingerprint is built from cheap signals (database rows, server list, entry
# names, CAS blob count), so creates/deletes/installs naturally miss the cache
# while repeated reads within the TTL share one disk/git scan. Concurrent
# callers await the same in-flight task instead of piling up overlapping scans.
_LEC_SNAPSHOT_TTL_SECONDS = 45.0
_lec_snapshot_guard = threading.Lock()
_lec_snapshot_state: dict[str, Any] = {
    "key": None,
    "expires_at": 0.0,
    "generation": 0,
    "entries": None,
    "usage": None,
    "task": None,
    "task_key": None,
}


def invalidate_lec_cache_snapshot() -> None:
    """Drop the cached loader-cache snapshot (called after GC/pre-warm mutations)."""
    with _lec_snapshot_guard:
        _lec_snapshot_state["generation"] += 1
        _lec_snapshot_state["key"] = None
        _lec_snapshot_state["expires_at"] = 0.0
        _lec_snapshot_state["entries"] = None
        _lec_snapshot_state["usage"] = None
        _lec_snapshot_state["task"] = None
        _lec_snapshot_state["task_key"] = None


def _lec_disk_fingerprint(lec_store: LecStore) -> tuple[tuple[str, ...], int]:
    keys = tuple(sorted(key for key, _path in lec_store._iter_lec_entry_dirs()))
    return keys, lec_store.cas_blob_count()


def _lec_snapshot_key(
    row_fingerprints: tuple[Any, ...],
    server_rows: tuple[Any, ...],
    disk_fingerprint: tuple[tuple[str, ...], int],
) -> str:
    material = repr((row_fingerprints, server_rows, disk_fingerprint)).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


async def _get_lec_snapshot(
    key: str,
    compute: Callable[[], Awaitable[tuple[list[LecEntryResponse], CacheUsageResponse]]],
) -> tuple[list[LecEntryResponse], CacheUsageResponse]:
    with _lec_snapshot_guard:
        if (
            _lec_snapshot_state["key"] == key
            and _lec_snapshot_state["expires_at"] > time.monotonic()
            and _lec_snapshot_state["entries"] is not None
            and _lec_snapshot_state["usage"] is not None
        ):
            return list(_lec_snapshot_state["entries"]), _lec_snapshot_state["usage"]
        task = _lec_snapshot_state["task"]
        if task is not None and _lec_snapshot_state["task_key"] == key and not task.done():
            generation = _lec_snapshot_state["generation"]
        else:
            generation = _lec_snapshot_state["generation"]
            task = asyncio.ensure_future(_compute_and_store_lec_snapshot(key, generation, compute))
            _lec_snapshot_state["task"] = task
            _lec_snapshot_state["task_key"] = key
    entries, usage = await asyncio.shield(task)
    return list(entries), usage


async def _compute_and_store_lec_snapshot(
    key: str,
    generation: int,
    compute: Callable[[], Awaitable[tuple[list[LecEntryResponse], CacheUsageResponse]]],
) -> tuple[list[LecEntryResponse], CacheUsageResponse]:
    entries, usage = await compute()
    with _lec_snapshot_guard:
        if generation == _lec_snapshot_state["generation"]:
            _lec_snapshot_state["key"] = key
            _lec_snapshot_state["expires_at"] = time.monotonic() + _LEC_SNAPSHOT_TTL_SECONDS
            _lec_snapshot_state["entries"] = entries
            _lec_snapshot_state["usage"] = usage
            _lec_snapshot_state["task"] = None
            _lec_snapshot_state["task_key"] = None
    return entries, usage


server_p55_router = APIRouter(
    prefix="/api/v1/servers/{server_id}",
    tags=["modpacks", "upgrades"],
)
lec_router = APIRouter(
    prefix="/api/v1/lec",
    tags=["lec"],
)

__all__ = [
    "build_p55_live_refresh_service",
    "get_lec_builder",
    "get_lec_store",
    "get_modpack_upgrade_service",
    "get_upgrade_health_gate_factory",
    "get_upgrade_refresh_service_factory",
    "lec_router",
    "server_p55_router",
]

_SAFE_STAGED_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{1,64}\Z")
_UPLOAD_CHUNK_BYTES = 1024 * 1024
_MAX_MANUAL_UPLOAD_BYTES = 512 * 1024 * 1024
_REMINDER_OVERDUE_DELTA = timedelta(hours=72)
_TERMINAL_UPGRADE_STATUSES = frozenset({"confirmed", "rolled_back", "failed", "cancelled"})
MODPACK_SUPPORTED_LOADERS = frozenset({"fabric", "forge", "neoforge", "quilt"})

_UPGRADE_TIMEOUT_SECONDS = 900
_UPGRADE_SOFT_WARNING_SECONDS = 600
_UNAPPLICABLE_UPGRADE_STATUSES = {
    "confirmed",
    "active_pinned",
    "rolled_back",
    "cancelled",
    "applying",
}
_MODPACK_INSTALL_STEPS = (
    ("PREPARE_PLAN", "Prepare & validate plan"),
    ("DOWNLOAD_MODS", "Download & verify mods"),
    ("FILTER_AND_RESCUE", "Filter client-only mods & rescue dependencies"),
    ("PREPARE_LOADER", "Prepare server loader cache"),
    ("APPLY_AND_COMMIT", "Apply files & commit"),
    ("FINALIZE", "Finalize metadata & reconcile plugins"),
)


def _modpack_install_steps(server_mode: str) -> tuple[tuple[str, str], ...]:
    """Install steps with a mode-aware apply label (the step id never changes)."""
    apply_label = (
        "Apply & Commit" if str(server_mode or "").lower() == "advanced" else "Apply Files"
    )
    return tuple(
        (step_id, apply_label if step_id == "APPLY_AND_COMMIT" else label)
        for step_id, label in _MODPACK_INSTALL_STEPS
    )


def _operation_steps(*stages: tuple[str, str]) -> list[dict[str, Any]]:
    return [
        {"step_id": step_id, "sequence": sequence, "message_key": label}
        for sequence, (step_id, label) in enumerate(stages, 1)
    ]


async def _assert_test_branch_capacity(
    branch_runtime_service: Any,
    server_id: str,
    server_root: Path,
    *,
    max_concurrent_branch_runs: int | None,
    exclude_branch: str | None,
) -> None:
    """Fail fast with HTTP 409 when the server is already at its active test-branch cap.

    Runs before any download or staging work so a blocked sandbox start never
    spends time preparing artifacts or leaves a failed operation behind.
    """
    reconcile = getattr(branch_runtime_service, "_reconcile_stale_active_runtimes", None)
    if callable(reconcile):
        with contextlib.suppress(Exception):
            await reconcile(server_id, server_root)
    async with database.session_factory() as session:
        rows = (
            await session.execute(
                select(ServerRuntimeModel.branch_name).where(
                    ServerRuntimeModel.server_id == server_id,
                    ServerRuntimeModel.status.in_(("starting", "running")),
                    ServerRuntimeModel.branch_name.is_not(None),
                    ServerRuntimeModel.branch_name != "main",
                )
            )
        ).all()
    active = sorted(
        {str(r[0]) for r in rows if r[0] and (exclude_branch is None or r[0] != exclude_branch)}
    )
    cap = min(
        max(int(max_concurrent_branch_runs if max_concurrent_branch_runs else 1), 1),
        MAX_CONCURRENT_BRANCH_RUNS_LIMIT,
    )
    if len(active) >= cap:
        raise build_branch_limit_error(active, cap, server_id=server_id)


async def _operation_checkpoint(op_service: OperationService, operation_id: str) -> None:
    op = await op_service.get_operation(operation_id)
    if op.cancellation_requested or op.is_terminal:
        raise asyncio.CancelledError


async def _run_disk_step[T](work: Callable[[Callable[[], None]], T]) -> T:
    """Drain a cancelled disk worker before unwinding its surrounding lease."""
    stopped = threading.Event()

    def checkpoint() -> None:
        if stopped.is_set():
            raise asyncio.CancelledError

    def run() -> T:
        checkpoint()
        return work(checkpoint)

    worker = asyncio.create_task(asyncio.to_thread(run))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        stopped.set()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.shield(worker)
        raise


def _user_facing_failure_message(exc: BaseException) -> str:
    """Message safe to show in the UI; unexpected errors stay in the logs."""
    if isinstance(exc, MCSError):
        return str(exc)[:512] or "The operation failed."
    return "The operation failed unexpectedly. Check the server logs for details."


async def _run_upgrade_worker[T](
    op_service: OperationService,
    op: Operation,
    run: Callable[[], Awaitable[T]],
    accepted: T,
    *,
    async_mode: bool,
    response: Response,
) -> T:
    async def worker() -> T:
        try:
            await _operation_checkpoint(op_service, op.id)
            return await run()
        except asyncio.CancelledError:
            await op_service.handle_cancelled_error(op.id)
            raise
        except Exception as exc:
            logger.exception(
                "Upgrade worker failed: operation_id=%s error_type=%s",
                op.id,
                type(exc).__name__,
            )
            with contextlib.suppress(OperationTerminalConflictError):
                await op_service.fail_operation(
                    op.id,
                    str(getattr(exc, "code", "INTERNAL_ERROR")),
                    _user_facing_failure_message(exc)[:500],
                )
            raise

    def consume_result(task: asyncio.Task[T]) -> None:
        if not task.cancelled():
            task.exception()

    task = asyncio.create_task(worker(), name=f"{op.type}:{op.id}")
    task.add_done_callback(consume_result)
    executor = op_service.executor
    executor.register_task(op.id, task, server_id=op.target_id)
    hard_timeout = op.timeout_seconds
    soft_warning = (
        _UPGRADE_SOFT_WARNING_SECONDS
        if hard_timeout >= _UPGRADE_SOFT_WARNING_SECONDS
        else hard_timeout * 67 // 100
    )
    executor.schedule_timeout_watch(op.id, hard_timeout, soft_warn_seconds=soft_warning)
    if async_mode:
        response.status_code = 202
        return accepted

    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            executor.cancel_task(op.id)
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(task)
            await op_service.handle_cancelled_error(op.id)
            raise
        stopped = await op_service.get_operation(op.id)
        if stopped.status == OperationStatus.TIMED_OUT:
            raise HTTPException(status_code=504, detail=stopped.error_message) from None
        if stopped.status == OperationStatus.CANCELLED:
            raise ConflictError("Operation was cancelled") from None
        raise


def _assert_upgrade_can_apply(row: Any) -> None:
    if str(row.status) in _UNAPPLICABLE_UPGRADE_STATUSES:
        raise ConflictError(f"Upgrade cannot be applied while its status is '{row.status}'")


def _assert_modpack_supported_loader(server: ServerModel) -> None:
    """Ensure modpack endpoints are only invoked on modded server loaders."""
    server_type = str(getattr(server, "server_type", "") or "").strip().lower()
    if server_type not in MODPACK_SUPPORTED_LOADERS:
        supported = ", ".join(sorted(MODPACK_SUPPORTED_LOADERS))
        raise ValidationError(
            f"Modpack installation is only supported for modded server loaders ({supported}); "
            f"server '{server.id}' uses '{server_type or 'unknown'}'.",
            field="server_type",
        )


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _actor_id_from_user(current_user: dict[str, Any]) -> str | None:
    raw = current_user.get("user_id") or current_user.get("sub") or current_user.get("id")
    return str(raw) if raw else None


def _require_posix(
    message: str = (
        "Operation requires a POSIX host (Linux/macOS); "
        "native Windows support is planned for v0.1.2."
    ),
) -> None:
    if os.name != "posix":
        raise CasUnsupportedPlatformError(message)


def get_lec_store() -> LecStore:
    settings = AppSettings()
    layout = ensure_host_state_layout(settings)
    return LecStore(layout, settings=settings)


def get_lec_builder() -> LecBuilder:
    settings = AppSettings()
    layout = ensure_host_state_layout(settings)
    store = LecStore(layout, settings=settings)
    cas = ArtifactCas(layout.cas)
    return LecBuilder(
        layout=layout,
        store=store,
        cas=cas,
        settings=settings,
        session_factory=database.session_factory,
    )


def get_modpack_upgrade_service(
    lec_store: Annotated[LecStore, Depends(get_lec_store)],
    lec_builder: Annotated[LecBuilder, Depends(get_lec_builder)],
    branch_runtime_service: Annotated[Any, Depends(get_branch_runtime_service)],
) -> ModpackUpgradeService:
    settings = AppSettings()
    layout = ensure_host_state_layout(settings)
    return ModpackUpgradeService(
        layout,
        database.session_factory,
        lec_store=lec_store,
        lec_builder=lec_builder,
        branch_runtime_service=branch_runtime_service,
    )


def _reset_main_ref_and_sync_state(
    layout: HostStateLayout,
    server_root: Path | str,
    sid: str,
    target_sha: str,
) -> None:
    """Reset ``refs/heads/main`` to ``target_sha`` and synchronize rollback state.

    Ensures the ``main`` worktree, authoritative ``host-state/server-meta``
    lockfile, and live ``onx-jars.lock.json`` all match ``target_sha`` after a
    failed upgrade rollback rather than leaving the failed target lockfile
    behind.
    """
    server_root = Path(server_root)
    from app.modules.versioning.infrastructure.git_repository import (
        LOCKFILE_RELPATH,
        MAIN_BRANCH,
    )
    from app.modules.versioning.infrastructure.git_runner import GitRunner

    repo_base = layout.repo_dir(sid)
    repo_git = repo_base / "repo.git"
    config_path = repo_base / "gitconfig"
    if not repo_git.exists():
        return

    runner = GitRunner(repo_path=repo_git, config_path=config_path)
    runner.run("update-ref", "refs/heads/main", target_sha)

    main_wt = server_root / ".onx" / "worktrees" / MAIN_BRANCH
    if main_wt.is_dir() and not main_wt.is_symlink():
        try:
            runner.run("reset", "--hard", target_sha, cwd=main_wt)
        except Exception as exc:
            logger.warning(
                "Rollback reset of main worktree %s to %s failed for server %s: %s",
                main_wt,
                target_sha,
                sid,
                exc,
            )

    try:
        show_res = runner.run(
            "show",
            f"{target_sha}:{LOCKFILE_RELPATH}",
            check=False,
        )
        if show_res.returncode != 0 or not show_res.stdout.strip():
            logger.warning(
                "Rollback commit %s for server %s has no %s; skipping lockfile sync",
                target_sha,
                sid,
                LOCKFILE_RELPATH,
            )
            return
        raw_lock = (
            show_res.stdout.encode("utf-8") if isinstance(show_res.stdout, str) else show_res.stdout
        )
        prev_lockfile = parse_lockfile(raw_lock)
    except Exception as exc:
        logger.warning(
            "Failed to parse %s at rollback commit %s for server %s: %s",
            LOCKFILE_RELPATH,
            target_sha,
            sid,
            exc,
        )
        return

    try:
        LockfileService(layout).write(sid, prev_lockfile)
    except Exception as exc:
        logger.warning(
            "Failed to rewrite host-state lockfile during rollback for server %s: %s",
            sid,
            exc,
        )

    lock_bytes = dump_lockfile(prev_lockfile)
    for rel in (LOCKFILE_RELPATH, f".onx-manager/{LOCKFILE_RELPATH}"):
        live_lock = server_root / rel
        if live_lock.is_file() and not live_lock.is_symlink():
            try:
                atomic_write_private(
                    live_lock,
                    lock_bytes,
                    mode=0o644,
                    fsync_parent=True,
                )
            except Exception as exc:
                logger.warning(
                    "Failed to rewrite live lockfile %s during rollback for server %s: %s",
                    live_lock,
                    sid,
                    exc,
                )


async def build_p55_live_refresh_service(
    server_id: str,
    *,
    event_bus: EventBus,
) -> LiveRefreshService:
    """Mode-neutral LiveRefreshService builder supporting both Simple and Advanced."""
    from app.core.persistence.unit_of_work import UnitOfWork
    from app.modules.server.application.commands.start_server import StartServerHandler
    from app.modules.server.application.commands.stop_server import StopServerHandler
    from app.modules.server.infrastructure.repository import SQLServerRepository
    from app.modules.shared.value_objects import ServerId
    from app.modules.versioning.infrastructure.runtime_adapters import (
        CleanExportStageAdapter,
        DockerServerRuntimeAdapter,
        require_docker_provider,
    )

    if os.name != "posix":
        raise ServerModeVersioningDisabledError(
            "Live refresh is only supported on POSIX hosts in this release"
        )

    loop = asyncio.get_running_loop()
    layout = ensure_host_state_layout()
    async with UnitOfWork() as uow:
        server = await SQLServerRepository(uow.session).get(ServerId(server_id))
    if server.deployment is None:
        raise ValidationError(
            "Live refresh requires a deployed server directory", field="server_id"
        )
    server_root = server.deployment.server_directory()
    provider = require_docker_provider(server.runtime.provider if server.runtime else None)
    startup_timeout = effective_startup_timeout(server.startup_timeout_seconds)
    lockfile = await asyncio.to_thread(LockfileService(layout).read, server_id)
    runtime_record = server.runtime
    container_name = (
        str(runtime_record.external_id).strip()
        if runtime_record is not None and runtime_record.external_id
        else None
    )
    runtime = DockerServerRuntimeAdapter(
        server_id=server_id,
        loop=loop,
        start_handler=StartServerHandler(event_bus).handle,
        stop_handler=StopServerHandler(event_bus).handle,
        server_dir=server_root,
        startup_timeout_seconds=startup_timeout,
        provider_name=provider,
        container_name=container_name,
    )
    stage_export = CleanExportStageAdapter(
        layout,
        server_id=server_id,
        server_root=server_root,
        lockfile=lockfile,
        loop=loop,
    )
    journal_repo = RefreshJournalRepository(layout, session_factory=database.session_factory)
    class_c_service = ClassCSnapshotService(layout, session_factory=database.session_factory)
    from app.modules.server.application.lifecycle_lock import get_lifecycle_lease_manager

    def _reset_main_ref_sync(sid: str, target_sha: str) -> None:
        _reset_main_ref_and_sync_state(layout, Path(server_root), sid, target_sha)

    return LiveRefreshService(
        layout,
        repository=journal_repo,
        class_c_service=class_c_service,
        repo_lease=RepoLeaseManager(locks_dir=layout.locks),
        lifecycle_lease=get_lifecycle_lease_manager(),
        backup_service=Tier1BackupServiceAdapter(),
        runtime=runtime,
        stage_export=stage_export,
        live_root=server_root,
        reset_main_ref=_reset_main_ref_sync,
    )


def get_upgrade_refresh_service_factory(
    event_bus: Annotated[EventBus, Depends(get_event_bus)],
) -> Callable[[str], Awaitable[LiveRefreshService]]:
    async def _factory(server_id: str) -> LiveRefreshService:
        return await build_p55_live_refresh_service(server_id, event_bus=event_bus)

    return _factory


def _parse_public_host_port(raw_address: str, default_port: int = 25565) -> tuple[str, int] | None:
    addr = (raw_address or "").strip()
    if not addr:
        return None
    if "://" in addr:
        addr = addr.split("://", 1)[1]
    addr = addr.split("/", 1)[0].strip()
    if not addr:
        return None
    if addr.startswith("["):
        end_bracket = addr.find("]")
        if end_bracket == -1:
            return None
        host = addr[1:end_bracket].strip()
        rest = addr[end_bracket + 1 :].strip()
        if rest.startswith(":"):
            try:
                return host, int(rest[1:])
            except ValueError:
                return None
        return host, default_port
    if ":" in addr:
        host_part, port_part = addr.rsplit(":", 1)
        host_part = host_part.strip()
        try:
            port_val = int(port_part.strip())
            if host_part and 1 <= port_val <= 65535:
                return host_part, port_val
        except ValueError:
            return None
    return addr, default_port


async def _resolve_active_external_exposure(server_id: str) -> tuple[str, int, str] | None:
    """Return ``(host, port, provider_label)`` if server has an active public Java exposure."""
    try:
        from sqlalchemy import select

        from app.modules.exposure.infrastructure.models import (
            ServerExposureModel,
            ServerExposureTargetModel,
        )

        async with database.session_factory() as session:
            exp_res = await session.execute(
                select(ServerExposureModel).where(
                    ServerExposureModel.server_id == server_id,
                    ServerExposureModel.branch_name == "main",
                    ServerExposureModel.desired_state == "ENABLED",
                )
            )
            exp = exp_res.scalars().first()
            if exp is None:
                return None
            tgt_res = await session.execute(
                select(ServerExposureTargetModel).where(
                    ServerExposureTargetModel.exposure_id == exp.id,
                    ServerExposureTargetModel.service_type == "java",
                )
            )
            target = tgt_res.scalars().first()
            if target is None or not target.public_address:
                return None
            parsed = _parse_public_host_port(str(target.public_address))
            if parsed is None:
                return None
            host, port = parsed
            provider_label = str(exp.method or "tunnel")
            return host, port, provider_label
    except Exception:
        return None


def build_p55_upgrade_health_gate(
    upgrade: Any,
    server: ServerModel,
    *,
    verify_public_network: bool | None = None,
    on_check: Callable[[list[dict[str, Any]], float], Awaitable[None] | None] | None = None,
    on_log: Callable[[str], Awaitable[None] | None] | None = None,
) -> UpgradeHealthGateEvaluator | None:
    """Construct the 5-check UpgradeHealthGateEvaluator with lazy post-swap state refresh."""
    server_root_str = getattr(server, "root_path", None)
    if not server_root_str:
        return None
    server_root = Path(server_root_str)
    server_id = str(getattr(server, "id", getattr(upgrade, "server_id", "")))
    target_mc = str(getattr(upgrade, "target_mc", "") or "")
    world_name = str(getattr(server, "primary_world", None) or "world")
    game_port = int(
        getattr(server, "deployment_port", None) or getattr(server, "port", None) or 25565
    )
    boot_timeout = effective_startup_timeout(getattr(server, "startup_timeout_seconds", None))

    from datetime import UTC, datetime, timedelta

    from app.modules.versioning.infrastructure.mc_slp import probe_minecraft_slp
    from app.modules.versioning.infrastructure.nbt_reader import known_data_version_for_mc
    from app.modules.versioning.infrastructure.runtime_adapters import _read_panel_properties

    def _candidates() -> list[str]:
        runtime_record = getattr(server, "runtime", None)
        runtime_external = (
            str(runtime_record.external_id).strip()
            if runtime_record is not None and getattr(runtime_record, "external_id", None)
            else None
        )
        direct_external = (
            str(getattr(server, "external_id", None)).strip()
            if getattr(server, "external_id", None)
            else None
        )
        configured = getattr(server, "container_name", None)
        names: list[str] = []
        for cand in (
            runtime_external,
            direct_external,
            configured,
            f"onx-{server_id}",
            f"mcs-{server_id}",
            f"mc-{server_id}",
            f"minecraft-{server_id}",
            server_id,
        ):
            if cand and str(cand) not in names:
                names.append(str(cand))
        return names

    async def _run_docker(*args: str) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            stdout_b, _ = await asyncio.wait_for(proc.communicate(), timeout=15.0)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()
            return 124, "docker command timed out"
        return proc.returncode or 0, stdout_b.decode("utf-8", errors="replace")

    async def _active_container_and_start() -> tuple[str | None, datetime | None]:
        for name in _candidates():
            rc, out = await _run_docker(
                "inspect",
                "-f",
                "{{.State.Running}}|{{.State.StartedAt}}",
                name,
            )
            if rc != 0:
                continue
            parts = out.strip().split("|", 1)
            if parts and parts[0].strip().lower() == "true":
                started_dt: datetime | None = None
                if len(parts) == 2 and parts[1].strip():
                    with contextlib.suppress(ValueError):
                        raw_iso = parts[1].strip()
                        if raw_iso.endswith("Z"):
                            raw_iso = raw_iso[:-1] + "+00:00"
                        started_dt = datetime.fromisoformat(raw_iso)
                        if started_dt.tzinfo is None:
                            started_dt = started_dt.replace(tzinfo=UTC)
                return name, started_dt
        return None, None

    async def _liveness_check() -> bool:
        name, _ = await _active_container_and_start()
        return name is not None

    async def _get_stdout_since(since: datetime) -> list[str]:
        name, started_dt = await _active_container_and_start()
        target = name or _candidates()[0]
        # Prefer Docker's actual State.StartedAt so fast-boot Done (...)! lines
        # emitted before StartServerHandler returns are never clipped.
        eff_since = started_dt if started_dt is not None else since
        if eff_since.tzinfo is None:
            eff_since = eff_since.replace(tzinfo=UTC)
        rc, out = await _run_docker("logs", "--since", eff_since.isoformat(), target)
        if rc != 0:
            return []
        return out.splitlines()

    async def _inspect_active_container_info() -> dict[str, Any] | None:
        name, _ = await _active_container_and_start()
        if not name:
            return None
        rc, out = await _run_docker("inspect", name)
        if rc != 0 or not out.strip():
            return None
        with contextlib.suppress(ValueError, TypeError):
            parsed = json.loads(out)
            if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                return cast(dict[str, Any], parsed[0])
            if isinstance(parsed, dict):
                return cast(dict[str, Any], parsed)
        return None

    async def _resolve_live_slp_endpoint() -> tuple[str, int]:
        from app.modules.server.infrastructure.providers.docker import (
            resolve_dood_rcon_endpoint,
        )

        container_game_port = game_port
        with contextlib.suppress(Exception):
            cur_props = _read_panel_properties(server_root)
            raw_sp = cur_props.get("server-port")
            if raw_sp:
                parsed_sp = int(raw_sp)
                if parsed_sp > 0:
                    container_game_port = parsed_sp
        inspect_info = await _inspect_active_container_info()
        return resolve_dood_rcon_endpoint(
            None,
            container_game_port,
            game_port,
            inspect_info=inspect_info,
        )

    class _LazyServerPropertiesRconClient:
        def __init__(self) -> None:
            self._client: Any = None

        async def connect(self) -> None:
            from app.modules.monitoring.infrastructure.rcon_client import AsyncRCONClient
            from app.modules.server.infrastructure.providers.docker import (
                _extract_host_rcon_port_from_inspect,
                _read_persisted_rcon_port,
                resolve_dood_rcon_endpoint,
            )

            cur_props = _read_panel_properties(server_root)
            pwd = cur_props.get("rcon.password", "")
            container_rcon_port = 25575
            with contextlib.suppress(ValueError, TypeError):
                parsed_rcon = int(cur_props.get("rcon.port", "25575"))
                if parsed_rcon > 0:
                    container_rcon_port = parsed_rcon
            inspect_info = await _inspect_active_container_info()
            host_rcon_port = (
                _read_persisted_rcon_port(server_id, server_root)
                or _extract_host_rcon_port_from_inspect(inspect_info, container_rcon_port)
                or container_rcon_port
            )
            rcon_host, rcon_port = resolve_dood_rcon_endpoint(
                None,
                container_rcon_port,
                host_rcon_port,
                inspect_info=inspect_info,
            )
            client = AsyncRCONClient(rcon_host, rcon_port, pwd)
            await client.connect()
            self._client = client

        async def send_command(self, command: str) -> str:
            if self._client is None:
                await asyncio.wait_for(self.connect(), timeout=5.0)
            return await self._client.send_command(command)

        async def close(self) -> None:
            if self._client is not None:
                try:
                    await self._client.close()
                finally:
                    self._client = None

    def _build_rcon_from_disk() -> Any:
        try:
            cur_props = _read_panel_properties(server_root)
        except Exception:
            cur_props = {}
        if cur_props.get("enable-rcon", "").lower() in ("true", "1", "yes") and cur_props.get(
            "rcon.password"
        ):
            return _LazyServerPropertiesRconClient()
        return None

    async def _refresh_post_swap_state() -> dict[str, Any]:
        ext_target: tuple[str, int, str] | None = None
        if verify_public_network is not False:
            ext_target = await _resolve_active_external_exposure(server_id)
        slp_host, slp_port = await _resolve_live_slp_endpoint()
        return {
            "container_started_at": datetime.now(UTC) - timedelta(seconds=2),
            "rcon_client": _build_rcon_from_disk(),
            "host": slp_host,
            "game_port": slp_port,
            "external_target": ext_target,
        }

    from app.modules.versioning.application.upgrade_health_gate import (
        check_dimension_smoke_paths,
    )

    return UpgradeHealthGateEvaluator(
        container_started_at=datetime.now(UTC) - timedelta(seconds=2),
        server_root=server_root,
        target_mc=target_mc,
        get_stdout_since=_get_stdout_since,
        liveness_check=_liveness_check,
        slp_probe=probe_minecraft_slp,
        rcon_client=_build_rcon_from_disk(),
        expected_min_data_version=known_data_version_for_mc(target_mc),
        world_name=world_name,
        game_port=game_port,
        boot_timeout_seconds=boot_timeout,
        verify_public_network=verify_public_network,
        on_check=on_check,
        on_log=on_log,
        refresh_state=_refresh_post_swap_state,
        dimension_smoke_check=check_dimension_smoke_paths,
    )


class _UpgradeHealthGateFactory(Protocol):
    def __call__(
        self,
        upgrade: Any,
        server: ServerModel,
        *,
        verify_public_network: bool | None = None,
        on_check: Callable[[list[dict[str, Any]], float], Awaitable[None] | None] | None = None,
        on_log: Callable[[str], Awaitable[None] | None] | None = None,
    ) -> UpgradeHealthGateEvaluator | None: ...


def get_upgrade_health_gate_factory() -> _UpgradeHealthGateFactory:
    return build_p55_upgrade_health_gate


async def _load_server(session: Any, server_id: str) -> ServerModel:
    server = await session.get(ServerModel, server_id)
    if server is None:
        raise NotFoundError(f"Server '{server_id}' not found")
    return server


def _server_allowlist(server: ServerModel) -> list[str]:
    raw = getattr(server, "download_host_allowlist_json", None)
    if isinstance(raw, list):
        return [str(h) for h in raw if isinstance(h, str) and h.strip()]
    return []


def _p55_settings_response(server: ServerModel) -> ServerP55SettingsResponse:
    return ServerP55SettingsResponse(
        server_id=str(server.id),
        health_gate_boot_timeout_seconds=effective_startup_timeout(
            getattr(server, "startup_timeout_seconds", None)
        ),
        install_optional_server_files=bool(getattr(server, "install_optional_server_files", True)),
        allow_experimental_paper_builds=bool(
            getattr(server, "allow_experimental_paper_builds", False)
        ),
        download_host_allowlist=_server_allowlist(server),
        default_allowed_hosts=sorted(ALL_NORMATIVE_DOWNLOAD_HOSTS),
    )


def _staged_pack_dir(layout: HostStateLayout, server_id: str, staged_pack_id: str) -> Path:
    segment = validate_server_segment(server_id)
    if not _SAFE_STAGED_ID_RE.fullmatch(staged_pack_id):
        raise ValidationError("Invalid staged_pack_id", field="staged_pack_id")
    return layout.root / "staging" / "modpacks" / segment / staged_pack_id


def _staged_upgrade_overrides_dir(layout: HostStateLayout, server_id: str, upgrade_id: str) -> Path:
    segment = validate_server_segment(server_id)
    if not _SAFE_STAGED_ID_RE.fullmatch(upgrade_id):
        raise ValidationError("Invalid upgrade_id", field="upgrade_id")
    return layout.root / "staging" / "upgrades" / segment / upgrade_id / "overrides"


def _read_override_blobs_from_dir(overrides_dir: Path, plan: InstallPlan) -> dict[str, bytes]:
    blobs: dict[str, bytes] = {}
    if not overrides_dir.is_dir():
        return blobs
    for override in plan.overrides:
        fd = open_safe_path_fd(str(overrides_dir), override.path, flags=os.O_RDONLY)
        try:
            chunks: list[bytes] = []
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                chunks.append(chunk)
            data = b"".join(chunks)
        finally:
            os.close(fd)
        if hashlib.sha256(data).hexdigest() != override.sha256:
            raise ModpackFormatError(
                f"Staged override checksum mismatch: {override.path[:128]!r}",
                field="overrides",
            )
        blobs[override.path] = data
    return blobs


def _upgrade_to_response(row: Any) -> ServerUpgradeResponse:
    now = _utcnow()
    updated_at = row.updated_at
    if isinstance(updated_at, datetime) and updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=UTC)
    created_at = row.created_at
    if isinstance(created_at, datetime) and created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    pinned = bool(row.pinned_until_confirm)
    overdue = bool(
        pinned
        and row.status == "active_pinned"
        and isinstance(updated_at, datetime)
        and (now - updated_at) >= _REMINDER_OVERDUE_DELTA
    )
    policy = extract_upgrade_branch_policy(getattr(row, "matrix_json", None))
    raw_matrix = row.matrix_json if isinstance(row.matrix_json, dict) else {}
    raw_conflicts = raw_matrix.get("merge_conflicts")
    merge_conflicts = (
        [c for c in raw_conflicts if isinstance(c, dict)] if isinstance(raw_conflicts, list) else []
    )
    hg_passed: bool | None = (
        None
        if raw_matrix.get("health_gate_skipped") and not row.health_gate_passed
        else bool(row.health_gate_passed)
    )
    return ServerUpgradeResponse(
        id=str(row.id),
        server_id=str(row.server_id),
        kind=str(row.kind),
        mode=str(row.mode),
        status=str(row.status),
        source_mc=row.source_mc,
        target_mc=str(row.target_mc),
        source_loader_id=row.source_loader_id,
        source_loader_version=row.source_loader_version,
        target_loader_id=str(row.target_loader_id),
        target_loader_version=str(row.target_loader_version),
        target_lec_key=row.target_lec_key,
        upgrade_branch=row.upgrade_branch,
        source_branch=policy["source_branch"],
        in_place=bool(policy["in_place"]),
        targets_main=bool(policy["targets_main"]),
        operation_id=row.operation_id,
        journal_id=row.journal_id,
        previous_main_sha=row.previous_main_sha,
        target_main_sha=row.target_main_sha,
        pre_upgrade_backup_id=row.pre_upgrade_backup_id,
        class_c_snapshot_id=row.class_c_snapshot_id,
        data_template_id=row.data_template_id,
        plan=row.plan_json,
        matrix=row.matrix_json,
        merge_conflicts=merge_conflicts,
        manual_blockers=row.manual_blockers_json,
        pinned_until_confirm=pinned,
        health_gate_passed=hg_passed,
        reminder_72h_overdue=overdue,
        error_code=row.error_code,
        error_message=row.error_message,
        confirmed_at=row.confirmed_at,
        rolled_back_at=row.rolled_back_at,
        created_at=created_at,
        updated_at=updated_at,
    )


def _raise_for_unresolved_blocker(plan: InstallPlan) -> None:
    blocker = next(b for b in plan.manual_blockers if not b.resolved)
    raise ManualDownloadRequiredError(
        filename=blocker.filename,
        webpage_url=blocker.webpage_url,
        expected_size=blocker.expected_size,
        expected_sha1=blocker.expected_sha1,
        expected_sha512=blocker.expected_sha512,
        project_id=blocker.project_id,
        file_id=blocker.file_id,
    )


def _default_lec_key(
    plan: InstallPlan,
    *,
    explicit_lec_key: str | None,
    fabric_installer_version: str,
) -> str:
    if explicit_lec_key:
        return explicit_lec_key
    if plan.loader_id == "fabric":
        return f"fabric/{plan.mc_version}/{plan.loader_version}/{fabric_installer_version}"
    return f"{plan.loader_id}/{plan.mc_version}/{plan.loader_version}"


_DEFAULT_DOWNLOAD_CONCURRENCY = 8


async def _lookup_cas_hit(
    cas: ArtifactCas,
    plan_file: InstallPlanFile,
) -> VerifiedDownloadResult | None:
    """Resolve an existing CAS blob for ``plan_file`` by sha256, sha512, or sha1."""
    if hasattr(cas, "lookup_by_hash"):
        hit = await asyncio.to_thread(
            cas.lookup_by_hash,
            sha256=plan_file.sha256,
            sha512=plan_file.sha512,
            sha1=plan_file.sha1,
            expected_size=plan_file.size,
        )
        if hit is None:
            return None
        hit_sha256, hit_size = hit
        sha512 = plan_file.sha512
        sha1 = plan_file.sha1
        if (not sha512 or not sha1) and hasattr(cas, "compute_blob_hashes"):
            calc_512, calc_1, hit_size = await asyncio.to_thread(
                cas.compute_blob_hashes, hit_sha256
            )
            sha512 = sha512 or calc_512
            sha1 = sha1 or calc_1
        return VerifiedDownloadResult(
            sha256=hit_sha256,
            sha512=sha512 or "",
            sha1=sha1 or "",
            size=hit_size,
            final_url=f"cas://sha256/{hit_sha256}",
            redirect_count=0,
        )
    if plan_file.sha256 and cas.has(plan_file.sha256):
        return VerifiedDownloadResult(
            sha256=plan_file.sha256,
            sha512=plan_file.sha512 or "",
            sha1=plan_file.sha1 or "",
            size=plan_file.size,
            final_url=f"cas://sha256/{plan_file.sha256}",
            redirect_count=0,
        )
    return None


async def _download_modrinth_plan_files(
    plan: InstallPlan,
    cas: ArtifactCas,
    *,
    extra_allowed_hosts: Iterable[str],
    downloader: Callable[..., Awaitable[VerifiedDownloadResult]],
    on_progress: Callable[[int, int, str, bool], Awaitable[None]] | None = None,
    transfer: TransferTelemetry | None = None,
    max_concurrency: int = _DEFAULT_DOWNLOAD_CONCURRENCY,
) -> dict[str, VerifiedDownloadResult]:
    downloaded: dict[str, VerifiedDownloadResult] = {}
    total = len(plan.files)
    if total == 0:
        if transfer is not None:
            await transfer.finish()
        return downloaded

    completed = 0
    uncached: list[InstallPlanFile] = []
    for f in plan.files:
        if transfer is not None:
            await transfer.checkpoint()
        cached_result = await _lookup_cas_hit(cas, f)
        if transfer is not None:
            await transfer.checkpoint()
        if cached_result is not None:
            downloaded[f.path] = cached_result
            completed += 1
            if transfer is not None:
                await transfer.complete(f.path, cached_result.size, cached=True)
            if on_progress is not None:
                await on_progress(completed, total, f.path, True)
            continue
        if not f.downloads:
            raise ValidationError(f"Modpack file '{f.path}' has no download URLs", field="files")
        uncached.append(f)

    if not uncached:
        if transfer is not None:
            await transfer.finish()
        return downloaded

    sem = asyncio.Semaphore(max(1, int(max_concurrency)))
    progress_lock = asyncio.Lock()

    async def _fetch_one(f: InstallPlanFile) -> tuple[str, VerifiedDownloadResult]:
        nonlocal completed
        async with sem:
            options: dict[str, Any] = {}
            if len(f.downloads) > 1:
                options["fallback_urls"] = f.downloads[1:]
            if transfer is not None:
                await transfer.checkpoint()
                options["on_progress"] = transfer.byte_callback(f.path)
            result = await downloader(
                f.downloads[0],
                cas,
                expected_size=f.size,
                expected_sha512=f.sha512,
                expected_sha1=f.sha1,
                extra_allowed_hosts=extra_allowed_hosts,
                **options,
            )
        async with progress_lock:
            downloaded[f.path] = result
            completed += 1
            cur = completed
        if transfer is not None:
            await transfer.complete(f.path, result.size, cached=False)
        if on_progress is not None:
            await on_progress(cur, total, f.path, False)
        return f.path, result

    tasks: list[asyncio.Task[tuple[str, VerifiedDownloadResult]]] = [
        asyncio.create_task(_fetch_one(f)) for f in uncached
    ]
    try:
        for done_fut in asyncio.as_completed(tasks):
            await done_fut
    except BaseException:
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise

    if transfer is not None:
        await transfer.finish()
    return downloaded


def _is_addon_jar_path(relpath: str) -> bool:
    lower = relpath.lower()
    return lower.endswith(".jar") and (lower.startswith("mods/") or lower.startswith("plugins/"))


def _filter_downloaded_client_only_jars(
    plan: InstallPlan,
    cas: ArtifactCas,
    downloaded: Mapping[str, VerifiedDownloadResult],
    override_blobs: dict[str, bytes] | None = None,
) -> tuple[InstallPlan, list[str]]:
    """Drop downloaded and override mod/plugin JARs whose JAR descriptor declares client-only.

    Also checks each kept JAR's base Java bytecode version against the target MC
    Java floor (MR-JAR safe) and appends structured warnings on mismatch.
    """
    from app.modules.versioning.infrastructure.java_floor import (
        resolve_java_floor_from_mc_version,
    )

    target_java = resolve_java_floor_from_mc_version(plan.mc_version)
    kept_files: list[InstallPlanFile] = []
    kept_overrides = list(plan.overrides)
    dropped_paths: list[str] = []
    skipped_client = list(plan.skipped_client_files)
    skipped_override_jars = list(plan.skipped_client_override_jars)
    skipped_client_entries = list(plan.skipped_client_entries)
    seen_skipped_entries = {e.path.casefold() for e in skipped_client_entries}
    warnings = list(plan.warnings)
    warnings_added = False

    def _check_bytecode(path: str, req_java: int | None) -> None:
        nonlocal warnings_added
        if req_java is not None and req_java > target_java:
            warn = (
                f"java_bytecode_mismatch:{path}:requires_java_{req_java}_runtime_java_{target_java}"
            )
            if warn not in warnings:
                warnings.append(warn)
                warnings_added = True

    for plan_file in plan.files:
        if not _is_addon_jar_path(plan_file.path):
            kept_files.append(plan_file)
            continue
        verified = downloaded.get(plan_file.path)
        sha256 = verified.sha256 if verified is not None else plan_file.sha256
        if not sha256 or not cas.has(sha256):
            kept_files.append(plan_file)
            continue
        try:
            with cas.open_blob(sha256) as fh:
                jar_bytes = fh.read()
            meta = parse_jar_metadata(jar_bytes, preferred_server_type=plan.loader_id)
        except InvalidJarError:
            kept_files.append(plan_file)
            continue
        except Exception as exc:
            logger.debug(
                "JAR metadata inspection skipped for %s (%s: %s)",
                plan_file.path,
                type(exc).__name__,
                exc,
            )
            kept_files.append(plan_file)
            continue

        if meta.is_client_only:
            dropped_paths.append(plan_file.path)
            if plan_file.path not in skipped_client:
                skipped_client.append(plan_file.path)
            if plan_file.path.casefold() not in seen_skipped_entries:
                skipped_client_entries.append(plan_file)
                seen_skipped_entries.add(plan_file.path.casefold())
            logger.warning(
                "skipped_client_jar_on_install path=%s mod_id=%s",
                plan_file.path,
                meta.mod_id,
            )
            continue
        _check_bytecode(plan_file.path, meta.required_java_version)
        kept_files.append(plan_file)

    if override_blobs:
        filtered_overrides = []
        for override in kept_overrides:
            if not _is_addon_jar_path(override.path) or override.path not in override_blobs:
                filtered_overrides.append(override)
                continue
            blob = override_blobs[override.path]
            try:
                meta = parse_jar_metadata(blob, preferred_server_type=plan.loader_id)
            except InvalidJarError:
                filtered_overrides.append(override)
                continue
            except Exception as exc:
                logger.debug(
                    "Override JAR metadata inspection skipped for %s (%s: %s)",
                    override.path,
                    type(exc).__name__,
                    exc,
                )
                filtered_overrides.append(override)
                continue
            if meta.is_client_only:
                dropped_paths.append(override.path)
                override_blobs.pop(override.path, None)
                if override.path not in skipped_client:
                    skipped_client.append(override.path)
                if override.path not in skipped_override_jars:
                    skipped_override_jars.append(override.path)
                if override.path.casefold() not in seen_skipped_entries:
                    with contextlib.suppress(Exception):
                        blob_sha256 = cas.put_bytes(blob)
                        skipped_client_entries.append(
                            InstallPlanFile(
                                path=override.path,
                                sha1=override.sha1,
                                sha512=override.sha512,
                                sha256=blob_sha256,
                                size=len(blob),
                                downloads=(),
                                env_server="optional",
                                optional=True,
                            )
                        )
                        seen_skipped_entries.add(override.path.casefold())
                logger.warning(
                    "skipped_client_override_jar_on_install path=%s mod_id=%s",
                    override.path,
                    meta.mod_id,
                )
                continue
            _check_bytecode(override.path, meta.required_java_version)
            filtered_overrides.append(override)
        kept_overrides = filtered_overrides

    if not dropped_paths and not warnings_added:
        return plan, []

    return (
        replace_plan(
            plan,
            files=kept_files,
            overrides=kept_overrides,
            skipped_client_files=skipped_client,
            skipped_client_entries=skipped_client_entries,
            skipped_client_override_jars=skipped_override_jars,
            warnings=warnings,
        ),
        dropped_paths,
    )


_BUILTIN_MOD_IDS = frozenset(
    {
        "minecraft",
        "java",
        "fabricloader",
        "fabric",
        "fabric-api",
        "fabric-api-base",
        "quilt_loader",
        "quilted_fabric_api",
        "forge",
        "neoforge",
    }
)
_MAX_MOD_DESCRIPTOR_BYTES = 1 * 1024 * 1024
_MAX_NESTED_JARS = 64
_MAX_NESTED_JAR_BYTES = 16 * 1024 * 1024


def _inspect_fabric_quilt_jar_deps(
    jar_bytes: bytes,
    *,
    _depth: int = 0,
) -> tuple[set[str], set[str]]:
    """Return ``(provided_mod_ids, required_dep_ids)`` from a Fabric/Quilt JAR."""
    provided: set[str] = set()
    required: set[str] = set()
    declared_nested_jars: list[str] = []

    try:
        with zipfile.ZipFile(io.BytesIO(jar_bytes), "r") as zf:
            require_safe_zip_compression(zf)
            name_map = {name.lower(): name for name in zf.namelist()}

            if "fabric.mod.json" in name_map:
                info = zf.getinfo(name_map["fabric.mod.json"])
                if info.file_size <= _MAX_MOD_DESCRIPTOR_BYTES:
                    with contextlib.suppress(Exception):
                        raw = read_zip_member_bounded(
                            zf, info, max_bytes=_MAX_MOD_DESCRIPTOR_BYTES
                        ).decode("utf-8", errors="replace")
                        data = json.loads(raw)
                        if isinstance(data, dict):
                            mod_id = data.get("id")
                            if isinstance(mod_id, str) and mod_id.strip():
                                provided.add(mod_id.strip().lower())
                            raw_provides = data.get("provides")
                            if isinstance(raw_provides, list):
                                for item in raw_provides:
                                    if isinstance(item, str) and item.strip():
                                        provided.add(item.strip().lower())
                            raw_depends = data.get("depends")
                            if isinstance(raw_depends, (dict, list)):
                                for dep_id in raw_depends:
                                    if isinstance(dep_id, str) and dep_id.strip():
                                        required.add(dep_id.strip().lower())
                            raw_jars = data.get("jars")
                            if isinstance(raw_jars, list):
                                for jar_entry in raw_jars:
                                    if isinstance(jar_entry, dict):
                                        jar_file = jar_entry.get("file")
                                        if isinstance(jar_file, str) and jar_file.strip():
                                            declared_nested_jars.append(jar_file.strip())

            if "quilt.mod.json" in name_map:
                info = zf.getinfo(name_map["quilt.mod.json"])
                if info.file_size <= _MAX_MOD_DESCRIPTOR_BYTES:
                    with contextlib.suppress(Exception):
                        raw = read_zip_member_bounded(
                            zf, info, max_bytes=_MAX_MOD_DESCRIPTOR_BYTES
                        ).decode("utf-8", errors="replace")
                        data = json.loads(raw)
                        ql = data.get("quilt_loader") if isinstance(data, dict) else None
                        if isinstance(ql, dict):
                            mod_id = ql.get("id")
                            if isinstance(mod_id, str) and mod_id.strip():
                                provided.add(mod_id.strip().lower())
                            raw_provides = ql.get("provides")
                            if isinstance(raw_provides, list):
                                for item in raw_provides:
                                    if isinstance(item, str) and item.strip():
                                        provided.add(item.strip().lower())
                                    elif isinstance(item, dict):
                                        pid = item.get("id")
                                        if isinstance(pid, str) and pid.strip():
                                            provided.add(pid.strip().lower())
                            raw_depends = ql.get("depends")
                            if isinstance(raw_depends, list):
                                for dep in raw_depends:
                                    if isinstance(dep, str) and dep.strip():
                                        required.add(dep.strip().lower())
                                    elif isinstance(dep, dict):
                                        dep_id = dep.get("id")
                                        if (
                                            isinstance(dep_id, str)
                                            and dep_id.strip()
                                            and not dep.get("optional")
                                        ):
                                            required.add(dep_id.strip().lower())
                            raw_jars = ql.get("jars")
                            if isinstance(raw_jars, list):
                                for jar_entry in raw_jars:
                                    if isinstance(jar_entry, str) and jar_entry.strip():
                                        declared_nested_jars.append(jar_entry.strip())

            if _depth == 0:
                nested_candidates: list[str] = []
                seen_nested: set[str] = set()
                for cand in declared_nested_jars:
                    low = cand.lstrip("./").lower()
                    if low in name_map and low not in seen_nested:
                        seen_nested.add(low)
                        nested_candidates.append(name_map[low])
                for low, orig in name_map.items():
                    if (
                        low.startswith("meta-inf/jars/")
                        and low.endswith(".jar")
                        and low not in seen_nested
                    ):
                        seen_nested.add(low)
                        nested_candidates.append(orig)
                for nested_name in nested_candidates[:_MAX_NESTED_JARS]:
                    with contextlib.suppress(Exception):
                        nested_info = zf.getinfo(nested_name)
                        if (
                            nested_info.file_size <= 0
                            or nested_info.file_size > _MAX_NESTED_JAR_BYTES
                        ):
                            continue
                        nested_bytes = read_zip_member_bounded(
                            zf, nested_info, max_bytes=_MAX_NESTED_JAR_BYTES
                        )
                        n_prov, n_req = _inspect_fabric_quilt_jar_deps(nested_bytes, _depth=1)
                        provided |= n_prov
                        required |= n_req
    except (zipfile.BadZipFile, OSError, ModpackFormatError):
        return set(), set()

    return provided, required


def _filename_matches_dep_id(relpath: str, dep_id: str) -> bool:
    """Return True if a mod JAR filename/slug plausibly matches ``dep_id``."""
    dep_clean = dep_id.strip().lower()
    dep_alnum = re.sub(r"[^a-z0-9]+", "", dep_clean)
    if len(dep_alnum) < 2:
        return False

    stem = Path(relpath).stem.lower()
    if stem == dep_clean:
        return True
    if (
        stem.startswith(dep_clean)
        and len(stem) > len(dep_clean)
        and not stem[len(dep_clean)].isalnum()
    ):
        return True

    tokens = [t for t in re.split(r"[^a-z0-9]+", stem) if t]
    if not tokens:
        return False
    if tokens[0] == dep_alnum:
        return True

    dep_tokens = [t for t in re.split(r"[^a-z0-9]+", dep_clean) if t]
    if dep_tokens and tokens[: len(dep_tokens)] == dep_tokens:
        return True

    stem_alnum = "".join(tokens)
    return len(dep_alnum) >= 4 and stem_alnum.startswith(dep_alnum)


async def _rescue_skipped_client_dependencies(
    plan: InstallPlan,
    *,
    cas: ArtifactCas,
    downloaded: Mapping[str, VerifiedDownloadResult],
    override_blobs: Mapping[str, bytes],
    extra_allowed_hosts: Iterable[str],
    downloader: Callable[..., Awaitable[VerifiedDownloadResult]],
    checkpoint: Callable[[], Awaitable[None]] | None = None,
) -> tuple[InstallPlan, dict[str, VerifiedDownloadResult], list[tuple[str, str]]]:
    """Transitively rescue skipped client-tagged Fabric/Quilt JARs required by server mods."""
    loader_id = (plan.loader_id or "").strip().lower()
    if loader_id not in ("fabric", "quilt") or not plan.skipped_client_entries:
        return plan, dict(downloaded), []

    downloaded_out = dict(downloaded)
    provided_ids: set[str] = set(_BUILTIN_MOD_IDS)
    required_ids: set[str] = set()

    def _inspect_cas_jar(sha256: str) -> tuple[set[str], set[str]]:
        with cas.open_blob(sha256) as fh:
            return _inspect_fabric_quilt_jar_deps(fh.read())

    for plan_file in plan.files:
        if checkpoint is not None:
            await checkpoint()
        if not _is_addon_jar_path(plan_file.path):
            continue
        verified = downloaded_out.get(plan_file.path)
        sha256 = verified.sha256 if verified is not None else plan_file.sha256
        if not sha256:
            continue
        with contextlib.suppress(Exception):
            prov, req = await asyncio.to_thread(_inspect_cas_jar, sha256)
            provided_ids |= prov
            required_ids |= req

    for override in plan.overrides:
        if checkpoint is not None:
            await checkpoint()
        if not _is_addon_jar_path(override.path):
            continue
        blob = override_blobs.get(override.path)
        if not blob:
            continue
        prov, req = await asyncio.to_thread(_inspect_fabric_quilt_jar_deps, blob)
        provided_ids |= prov
        required_ids |= req

    if not (required_ids - provided_ids):
        return plan, downloaded_out, []

    plan_files = list(plan.files)
    existing_paths = {f.path.casefold() for f in plan_files}
    remaining_entries: list[InstallPlanFile] = [
        e
        for e in plan.skipped_client_entries
        if _is_addon_jar_path(e.path) and e.path.casefold() not in existing_paths
    ]
    skipped_client_paths = list(plan.skipped_client_files)
    inspected_cache: dict[str, tuple[set[str], set[str], VerifiedDownloadResult]] = {}
    failed_downloads: set[str] = set()
    rescued: list[tuple[str, str]] = []

    def _promote(
        entry: InstallPlanFile,
        verified: VerifiedDownloadResult,
        cand_prov: set[str],
        cand_req: set[str],
        matched_ids: set[str],
    ) -> None:
        primary_mod_id = sorted(matched_ids)[0]
        plan_files.append(
            dataclass_replace(
                entry,
                sha256=verified.sha256,
                env_server=EnvServer.REQUIRED.value,
                optional=False,
            )
        )
        existing_paths.add(entry.path.casefold())
        downloaded_out[entry.path] = verified
        provided_ids.update(cand_prov)
        required_ids.update(cand_req)
        if entry.path in skipped_client_paths:
            skipped_client_paths.remove(entry.path)
        rescued.append((primary_mod_id, entry.path))

    while remaining_entries:
        unsatisfied = required_ids - provided_ids
        if not unsatisfied:
            break

        rescued_in_pass = False
        next_remaining: list[InstallPlanFile] = []

        # Pass A: Inspect CAS-cached entries first (zero network I/O).
        for entry in remaining_entries:
            if checkpoint is not None:
                await checkpoint()
            unsatisfied = required_ids - provided_ids
            if not unsatisfied:
                next_remaining.append(entry)
                continue
            cached_info = inspected_cache.get(entry.path)
            if cached_info is None:
                cas_hit = await _lookup_cas_hit(cas, entry)
                if cas_hit is not None:
                    with contextlib.suppress(Exception):
                        cand_prov, cand_req = await asyncio.to_thread(
                            _inspect_cas_jar, cas_hit.sha256
                        )
                        cached_info = (cand_prov, cand_req, cas_hit)
                        inspected_cache[entry.path] = cached_info
            if cached_info is not None:
                cand_prov, cand_req, verified = cached_info
                matched = cand_prov & unsatisfied
                if matched:
                    _promote(entry, verified, cand_prov, cand_req, matched)
                    rescued_in_pass = True
                    continue
            next_remaining.append(entry)

        remaining_entries = next_remaining
        unsatisfied = required_ids - provided_ids
        if not unsatisfied:
            break

        # Pass B: Download ONLY filename/slug-matched uncached candidates and verify descriptor.
        next_remaining = []
        for entry in remaining_entries:
            if checkpoint is not None:
                await checkpoint()
            unsatisfied = required_ids - provided_ids
            if (
                not unsatisfied
                or entry.path in inspected_cache
                or entry.path in failed_downloads
                or not entry.downloads
                or not any(_filename_matches_dep_id(entry.path, dep_id) for dep_id in unsatisfied)
            ):
                next_remaining.append(entry)
                continue

            options: dict[str, Any] = {}
            if len(entry.downloads) > 1:
                options["fallback_urls"] = entry.downloads[1:]
            if checkpoint is not None:
                await checkpoint()
            try:
                verified_dl = await downloader(
                    entry.downloads[0],
                    cas,
                    expected_size=entry.size,
                    expected_sha512=entry.sha512,
                    expected_sha1=entry.sha1,
                    extra_allowed_hosts=extra_allowed_hosts,
                    **options,
                )
            except DownloadError as exc:
                logger.warning("Failed downloading rescue candidate %s: %s", entry.path, exc)
                failed_downloads.add(entry.path)
                next_remaining.append(entry)
                continue

            try:
                cand_prov, cand_req = await asyncio.to_thread(_inspect_cas_jar, verified_dl.sha256)
            except Exception as exc:
                logger.debug(
                    "Rescue candidate metadata inspection failed for %s (%s: %s)",
                    entry.path,
                    type(exc).__name__,
                    exc,
                )
                failed_downloads.add(entry.path)
                next_remaining.append(entry)
                continue

            inspected_cache[entry.path] = (cand_prov, cand_req, verified_dl)
            matched = cand_prov & unsatisfied
            if matched:
                _promote(entry, verified_dl, cand_prov, cand_req, matched)
                rescued_in_pass = True
                continue
            next_remaining.append(entry)

        remaining_entries = next_remaining
        if not rescued_in_pass:
            break

    if not rescued:
        return plan, downloaded_out, []

    rescued_paths = {p.casefold() for _, p in rescued}
    kept_skipped_entries = [
        e for e in plan.skipped_client_entries if e.path.casefold() not in rescued_paths
    ]
    updated_plan = replace_plan(
        plan,
        files=plan_files,
        skipped_client_files=skipped_client_paths,
        skipped_client_entries=kept_skipped_entries,
    )
    return updated_plan, downloaded_out, rescued


_MAX_NON_PRINTABLE_RATIO = 0.05


def _is_predominantly_text(text: str) -> bool:
    if not text:
        return True
    control_count = sum(
        1 for ch in text if not ch.isprintable() and ch not in ("\t", "\n", "\r", "\ufeff")
    )
    return (control_count / len(text)) <= _MAX_NON_PRINTABLE_RATIO


def _sanitize_modpack_class_b_bytes(rel_path: str, raw: bytes) -> tuple[bytes | None, str | None]:
    """Sanitize encoding/NUL bytes and pre-screen secrets in modpack Class-B configs.

    Returns ``(sanitized_bytes, warning_message)``. ``sanitized_bytes`` is
    ``None`` when the file is genuinely binary/corrupt or triggers the Git
    secret scanner and should be skipped rather than aborting installation.
    """
    if rel_path.lower().endswith(".png"):
        return raw, None

    sanitized: bytes | None = None
    warn_msg: str | None = None

    if b"\x00" not in raw:
        try:
            raw.decode("utf-8")
            sanitized = raw
        except UnicodeDecodeError:
            decoded = raw.decode("cp1252", errors="replace")
            if _is_predominantly_text(decoded):
                sanitized = decoded.encode("utf-8")
                warn_msg = f"Transcoded non-UTF-8 modpack config '{rel_path}' to UTF-8"
            else:
                return (
                    None,
                    f"Skipped corrupt binary modpack config '{rel_path}' "
                    "(non-UTF-8 binary content)",
                )
    else:
        if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            try:
                decoded = raw.decode("utf-16")
            except UnicodeDecodeError:
                decoded = None
            if decoded is not None:
                cleaned_text = decoded.replace("\x00", "")
                if _is_predominantly_text(cleaned_text):
                    sanitized = cleaned_text.encode("utf-8")
                    warn_msg = f"Converted UTF-16 config override '{rel_path}' to UTF-8"

        if sanitized is None:
            stripped = raw.replace(b"\x00", b"")
            if not stripped:
                return (
                    None,
                    f"Skipped corrupt binary modpack config '{rel_path}' (contains only NUL bytes)",
                )
            try:
                text = stripped.decode("utf-8")
            except UnicodeDecodeError:
                return (
                    None,
                    f"Skipped corrupt binary modpack config '{rel_path}' "
                    "(invalid UTF-8 with NUL bytes)",
                )
            if not _is_predominantly_text(text):
                return (
                    None,
                    f"Skipped corrupt binary modpack config '{rel_path}' "
                    "(non-printable binary content)",
                )
            sanitized = stripped
            warn_msg = f"Stripped stray NUL byte(s) from modpack config '{rel_path}'"

    scan_payload = sanitized
    if rel_path == "server.properties":
        with contextlib.suppress(ValidationError):
            scan_payload = _normalize_server_properties(sanitized)
    if scan_bytes(rel_path, scan_payload):
        return (
            None,
            f"Skipped modpack config '{rel_path}' "
            "(contains secret-like field; excluded from Git so the mod generates a fresh config)",
        )

    return sanitized, warn_msg


def _merge_modpack_server_properties(
    server_root: Path,
    incoming_bytes: bytes,
    *,
    restore_class_d: bool = True,
) -> bytes:
    """Keep the configured MOTD and only restore Class-D values on the live server."""
    from app.core.allowlist import CLASS_D_PANEL_KEYS
    from app.modules.versioning.infrastructure.clean_export import (
        _parse_properties,
        _render_properties,
    )

    protected_keys = frozenset(CLASS_D_PANEL_KEYS) | {"server-ip"}

    try:
        props = _parse_properties(incoming_bytes)
    except ValidationError:
        return incoming_bytes

    for key in list(props):
        if key in protected_keys or key.startswith("management-server-"):
            del props[key]

    existing_props: dict[str, str] = {}
    live_props_path = server_root / "server.properties"
    if live_props_path.is_file() and not live_props_path.is_symlink():
        with contextlib.suppress(Exception):
            existing_props = _parse_properties(live_props_path.read_bytes())
    for key, value in existing_props.items():
        if key == "motd" or (
            restore_class_d and (key in protected_keys or key.startswith("management-server-"))
        ):
            props[key] = value

    return _render_properties(props)


def _sanitize_install_plan_class_b(
    plan: InstallPlan,
    *,
    cas: ArtifactCas,
    override_blobs: Mapping[str, bytes],
    downloaded: Mapping[str, VerifiedDownloadResult],
) -> tuple[
    InstallPlan,
    dict[str, bytes],
    dict[str, VerifiedDownloadResult],
    list[tuple[str, str]],
    bool,
]:
    """Sanitize Class-B text files in both overrides and downloaded ``files[]``."""
    sanitized_override_blobs = dict(override_blobs)
    sanitized_downloaded = dict(downloaded)
    warnings: list[tuple[str, str]] = []
    mutated = False

    kept_overrides: list[InstallPlanOverride] = []
    for override in plan.overrides:
        if override.classification != "B":
            kept_overrides.append(override)
            continue
        raw = sanitized_override_blobs.get(override.path)
        if raw is None:
            kept_overrides.append(override)
            continue
        sanitized, warn_msg = _sanitize_modpack_class_b_bytes(override.path, raw)
        if warn_msg is not None:
            warnings.append((override.path, warn_msg))
        if sanitized is None:
            sanitized_override_blobs.pop(override.path, None)
            mutated = True
            continue
        if sanitized != raw:
            sanitized_override_blobs[override.path] = sanitized
            kept_overrides.append(
                dataclass_replace(
                    override,
                    sha256=hashlib.sha256(sanitized).hexdigest(),
                    sha512=hashlib.sha512(sanitized).hexdigest(),
                    sha1=hashlib.sha1(sanitized).hexdigest(),
                    size=len(sanitized),
                )
            )
            mutated = True
            continue
        kept_overrides.append(override)

    kept_files: list[InstallPlanFile] = []
    for plan_file in plan.files:
        if plan_file.path.lower().endswith(".png") or classify(plan_file.path) != "B":
            kept_files.append(plan_file)
            continue
        verified = sanitized_downloaded.get(plan_file.path)
        sha256 = verified.sha256 if verified is not None else plan_file.sha256
        if not sha256 or not cas.has(sha256):
            kept_files.append(plan_file)
            continue
        with cas.open_blob(sha256) as fh:
            raw = fh.read()
        sanitized, warn_msg = _sanitize_modpack_class_b_bytes(plan_file.path, raw)
        if warn_msg is not None:
            warnings.append((plan_file.path, warn_msg))
        if sanitized is None:
            sanitized_downloaded.pop(plan_file.path, None)
            mutated = True
            continue
        if sanitized != raw:
            new_sha256 = cas.put_bytes(sanitized)
            new_sha512 = hashlib.sha512(sanitized).hexdigest()
            new_sha1 = hashlib.sha1(sanitized).hexdigest()
            new_size = len(sanitized)
            if verified is not None:
                sanitized_downloaded[plan_file.path] = dataclass_replace(
                    verified,
                    sha256=new_sha256,
                    sha512=new_sha512,
                    sha1=new_sha1,
                    size=new_size,
                )
            kept_files.append(
                dataclass_replace(
                    plan_file,
                    sha256=new_sha256,
                    sha512=new_sha512,
                    sha1=new_sha1,
                    size=new_size,
                )
            )
            mutated = True
            continue
        kept_files.append(plan_file)

    if not mutated:
        return plan, sanitized_override_blobs, sanitized_downloaded, warnings, False

    updated_plan = replace_plan(
        plan,
        files=kept_files,
        overrides=kept_overrides,
    )
    return updated_plan, sanitized_override_blobs, sanitized_downloaded, warnings, True


def _is_no_changes_to_commit_error(exc: ConflictError) -> bool:
    return "no changes to commit" in str(exc).lower()


async def _enforce_main_branch_protection(server_id: str) -> None:
    """Reject explicit direct modpack installs targeting a protected 'main' branch."""
    async with database.session_factory() as session:
        res = await session.execute(
            select(ServerBranchModel).where(
                ServerBranchModel.server_id == server_id,
                ServerBranchModel.name == "main",
            )
        )
        main_row = res.scalars().first()
    if main_row is None:
        return
    is_protected = bool(getattr(main_row, "is_protected", False))
    policy = getattr(main_row, "protection_policy", None)
    allow_direct = (
        bool(policy.get("allow_direct_commit", False)) if isinstance(policy, dict) else False
    )
    if is_protected and not allow_direct:
        raise BranchProtectedError(
            "Direct modpack installation onto protected branch 'main' is forbidden. "
            "Switch to a working branch first."
        )


def _validate_working_branch_target(
    layout: HostStateLayout,
    *,
    server_id: str,
    server_root: Path,
    branch_name: str,
) -> Any:
    branch_service = GitBranchService(layout)
    branch_info = branch_service.get_branch(server_id, server_root, branch_name)
    if branch_info is None:
        raise NotFoundError(f"Branch '{branch_name}' not found for server '{server_id}'")
    if branch_info.worktree_path is None or not branch_info.worktree_path.is_dir():
        raise ValidationError(
            f"Working branch '{branch_name}' has no active worktree",
            field="branch",
        )
    if getattr(branch_info, "worktree_locked", False):
        raise BranchRuntimeActiveError(
            f"Cannot install modpack onto branch '{branch_name}' while its branch container "
            "is running. Stop the branch container first."
        )
    return branch_info


_PRUNABLE_CLASS_B_ROOTS = frozenset({"config", "kubejs", "scripts", "defaultconfigs"})


def _read_lockfile_at(path: Path) -> LockfileV21 | None:
    if not path.is_file() or path.is_symlink():
        return None
    with contextlib.suppress(Exception):
        return parse_lockfile(path.read_bytes())
    return None


def _safe_unlink_relpath(
    root: Path,
    relpath: str,
    *,
    prune_empty_under: frozenset[str] = frozenset(),
) -> bool:
    """Safely unlink a single regular file under ``root`` without following symlinks.

    Never deletes ``server.properties``, Class-C files, or ``world*`` / dimension dirs.
    """
    try:
        norm = validate_canonical_relpath(relpath)
    except ValueError:
        return False
    lower = norm.casefold()
    first_seg = lower.split("/", 1)[0]
    if (
        lower == "server.properties"
        or first_seg.startswith("world")
        or first_seg in ("dim-1", "dim1")
        or classify(norm) == "C"
    ):
        return False
    try:
        resolved = Path(resolve_safe_disk_path(str(root), norm))
    except (ValueError, OSError):
        return False
    if resolved.is_symlink() or not resolved.is_file():
        return False
    try:
        resolved.unlink(missing_ok=True)
    except OSError:
        return False
    if prune_empty_under and first_seg in prune_empty_under:
        root_real = Path(os.path.realpath(root))
        top_dir = root_real / norm.split("/", 1)[0]
        curr = resolved.parent
        while curr != root_real and curr != curr.parent:
            try:
                curr.relative_to(top_dir)
            except ValueError:
                break
            try:
                curr.rmdir()
            except OSError:
                break
            curr = curr.parent
    return True


def _prune_previous_class_b_overrides(
    root: Path,
    prev_lockfile: LockfileV21 | None,
    new_class_b_paths: set[str],
) -> int:
    """Delete orphan Class-B override files owned by a previous modpack."""
    if prev_lockfile is None:
        return 0
    new_casefold = {p.casefold() for p in new_class_b_paths}
    removed = 0
    for relpath in prev_lockfile.base_overrides:
        if relpath.casefold() in new_casefold or relpath.casefold() == "server.properties":
            continue
        if classify(relpath) != "B":
            continue
        if _safe_unlink_relpath(root, relpath, prune_empty_under=_PRUNABLE_CLASS_B_ROOTS):
            removed += 1
    return removed


def _prune_previous_live_modpack_artifacts(
    server_root: Path,
    *,
    prev_lockfile: LockfileV21 | None,
    new_lockfile: LockfileV21,
    new_class_b_paths: set[str],
    loader_or_mc_changed: bool,
) -> None:
    """Clean stale Class-A JARs, previous modpack Class-B overrides, and stale loader artifacts."""
    new_class_a_casefold = {f.path.casefold() for f in new_lockfile.files}

    mods_dir = server_root / "mods"
    if mods_dir.is_dir() and not mods_dir.is_symlink():
        for dirpath, dirnames, filenames in os.walk(mods_dir, topdown=True, followlinks=False):
            dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
            for filename in filenames:
                lower_name = filename.lower()
                if not (lower_name.endswith(".jar") or lower_name.endswith(".jar.disabled")):
                    continue
                full = Path(dirpath) / filename
                if full.is_symlink() or not full.is_file():
                    continue
                relpath = full.relative_to(server_root).as_posix()
                if relpath.casefold() not in new_class_a_casefold:
                    _safe_unlink_relpath(server_root, relpath)

    if prev_lockfile is not None:
        for old_entry in prev_lockfile.files:
            if old_entry.path.casefold() not in new_class_a_casefold:
                _safe_unlink_relpath(server_root, old_entry.path)

    _prune_previous_class_b_overrides(server_root, prev_lockfile, new_class_b_paths)

    runtime_changed = loader_or_mc_changed or (
        prev_lockfile is not None
        and (
            prev_lockfile.mc != new_lockfile.mc
            or prev_lockfile.loader.id != new_lockfile.loader.id
            or prev_lockfile.loader.version != new_lockfile.loader.version
        )
    )
    if runtime_changed:
        fabric_server_dir = server_root / ".fabric" / "server"
        if fabric_server_dir.exists() and not fabric_server_dir.is_symlink():
            _remove_tree(fabric_server_dir)
        target_loader = (new_lockfile.loader.id or "").strip().lower()
        if (
            target_loader in {"forge", "neoforge", "quilt"}
            and "server.jar" not in new_class_a_casefold
        ):
            _safe_unlink_relpath(server_root, "server.jar")


def _commit_advanced_modpack_to_branch(
    layout: HostStateLayout,
    *,
    server_id: str,
    server_root: Path,
    branch_name: str,
    lockfile: LockfileV21,
    class_b_blobs: dict[str, bytes],
    version_label: str,
) -> tuple[str, list[str], bool]:
    branch_info = _validate_working_branch_target(
        layout,
        server_id=server_id,
        server_root=server_root,
        branch_name=branch_name,
    )
    # Preflight dirty worktree and secrets BEFORE mutating any override files.
    branch_service = GitBranchService(layout)
    if branch_service.has_uncommitted_changes(server_id, server_root, branch_name):
        raise ConflictError(
            f"Branch '{branch_name}' has uncommitted changes. "
            "Save or discard them before installing a modpack."
        )
    from app.modules.versioning.infrastructure.secret_scanner import assert_no_secrets

    for relpath, data in sorted(class_b_blobs.items()):
        assert_no_secrets(relpath, data)

    save_service = GitSaveCommitService(layout)
    worktree = branch_info.worktree_path
    assert worktree is not None
    prev_lockfile = _read_lockfile_at(worktree / "onx-jars.lock.json")
    _prune_previous_class_b_overrides(worktree, prev_lockfile, set(class_b_blobs.keys()))
    for relpath, data in sorted(class_b_blobs.items()):
        if relpath.casefold() == "server.properties":
            data = _merge_modpack_server_properties(worktree, data, restore_class_d=False)
        _write_safe_file(worktree, relpath, data)
    _write_safe_file(worktree, "onx-jars.lock.json", dump_lockfile(lockfile))

    try:
        save_res = save_service.save(
            server_id,
            server_root,
            branch_name,
            f"Install modpack {version_label[:120]}",
            strict_config_parse=False,
        )
    except ConflictError as exc:
        if _is_no_changes_to_commit_error(exc):
            return branch_info.sha, [], True
        raise
    from app.modules.versioning.infrastructure.git_commit_identity import (
        ensure_server_commit_sync,
        manifest_dict,
    )

    ensure_server_commit_sync(
        server_id=server_id,
        commit_id=save_res.commit_id,
        message=f"Install modpack {version_label[:120]}",
        manifest=manifest_dict(lockfile.loader.id, lockfile.mc),
        branch_name=branch_name,
        parent_commit_id=save_res.parent_commit_id,
    )
    return save_res.commit_id, list(save_res.warnings), False


async def _resolve_server_jar_entry_for_modpack(
    layout: HostStateLayout,
    *,
    server_id: str,
    server_root: Path,
    plan: InstallPlan,
    cas: ArtifactCas,
    upgrade_service: ModpackUpgradeService,
    extra_hosts: Iterable[str],
    effective_lec_key: str | None,
    target_branch: str | None,
) -> LockfileFile | None:
    """Ensure jar-booted loaders include a valid CAS ``server.jar``."""
    loader_id = (plan.loader_id or "").strip().lower()
    if loader_id not in {"fabric", "paper", "purpur", "vanilla"}:
        return None
    if any(f.path.casefold() == "server.jar" for f in plan.files) or any(
        o.path.casefold() == "server.jar" for o in plan.overrides
    ):
        return None

    existing_lockfile: LockfileV21 | None = None
    if target_branch:
        with contextlib.suppress(Exception):
            from app.modules.plugin.application.branch_plugins import (
                resolve_branch_lockfile,
            )

            existing_lockfile = await asyncio.to_thread(
                resolve_branch_lockfile, server_id, server_root, target_branch, layout=layout
            )
    if existing_lockfile is None:
        with contextlib.suppress(Exception):
            existing_lockfile = await asyncio.to_thread(LockfileService(layout).read, server_id)

    existing_server_jar: LockfileFile | None = None
    same_mc_and_loader = False
    exact_match = False
    if existing_lockfile is not None:
        existing_server_jar = next(
            (f for f in existing_lockfile.files if f.path.casefold() == "server.jar"),
            None,
        )
        same_mc_and_loader = (
            existing_lockfile.mc == plan.mc_version
            and existing_lockfile.loader.id.strip().lower() == loader_id
        )
        exact_match = same_mc_and_loader and existing_lockfile.loader.version == plan.loader_version

    if (
        exact_match
        and existing_server_jar is not None
        and await asyncio.to_thread(cas.has, existing_server_jar.sha256)
    ):
        return existing_server_jar

    # If a ready Fabric LEC already cached the launcher jar for this exact MC+loader,
    # ingest it into CAS directly without a network fetch.
    if loader_id == "fabric" and effective_lec_key:
        lec_fabric_dir = layout.lec / effective_lec_key / ".fabric" / "server"

        def _ingest_cached_launcher() -> LockfileFile | None:
            for cand in sorted(lec_fabric_dir.glob("fabric-server-mc.*.jar")):
                if cand.is_file() and not cand.is_symlink():
                    data = cand.read_bytes()
                    return LockfileFile(
                        path="server.jar",
                        sha256=cas.put_bytes(data),
                        size=len(data),
                        optional=False,
                        env_server=EnvServer.REQUIRED,
                        origin=Origin.USER,
                        sha512=hashlib.sha512(data).hexdigest(),
                        sha1=hashlib.sha1(data).hexdigest(),
                    )
            return None

        cached = await asyncio.to_thread(_ingest_cached_launcher)
        if cached is not None:
            return cached

    try:
        return await upgrade_service._ensure_target_server_jar(
            target_mc=plan.mc_version,
            target_loader=LoaderRef(id=loader_id, version=plan.loader_version),
            extra_allowed_hosts=extra_hosts,
        )
    except Exception as exc:
        if (
            same_mc_and_loader
            and existing_server_jar is not None
            and await asyncio.to_thread(cas.has, existing_server_jar.sha256)
        ):
            logger.warning(
                "Could not fetch server.jar for %s %s (%s: %s); reusing existing %s %s server.jar",
                loader_id,
                plan.mc_version,
                type(exc).__name__,
                exc,
                existing_lockfile.loader.id if existing_lockfile else loader_id,
                existing_lockfile.mc if existing_lockfile else plan.mc_version,
            )
            return existing_server_jar
        logger.warning(
            "Could not resolve server.jar for %s %s (%s: %s); skipping server.jar entry",
            loader_id,
            plan.mc_version,
            type(exc).__name__,
            exc,
        )
        return None


def _commit_advanced_modpack_install(
    layout: HostStateLayout,
    *,
    server_id: str,
    server_root: Path,
    staged_pack_id: str,
    lockfile: LockfileV21,
    class_b_blobs: dict[str, bytes],
    version_label: str,
) -> tuple[str, list[str]]:
    repo_git = layout.repo_dir(server_id) / "repo.git"
    if not (repo_git.exists() or repo_git.is_symlink()):
        init_res = GitRepositoryService(layout).initialize(server_id, server_root, lockfile)
        return init_res.main_sha, []

    branch_service = GitBranchService(layout)
    save_service = GitSaveCommitService(layout)
    merge_service = GitMergeService(layout)

    main_branch = branch_service.get_branch(server_id, server_root, "main")
    if main_branch is None or not main_branch.sha:
        raise NotFoundError(f"Branch 'main' not found for server '{server_id}'")

    install_branch = f"modpack-install-{staged_pack_id[:8]}"
    existing = branch_service.get_branch(server_id, server_root, install_branch)
    if existing is not None:
        with contextlib.suppress(Exception):
            branch_service.delete_branch(server_id, server_root, install_branch, force=True)
    branch_info = branch_service.create_branch(
        server_id, server_root, install_branch, start_point="main"
    )
    if branch_info.worktree_path is None:
        with contextlib.suppress(Exception):
            branch_service.delete_branch(server_id, server_root, install_branch, force=True)
        raise InfrastructureError(
            f"Modpack install branch '{install_branch}' has no active worktree"
        )

    try:
        worktree = branch_info.worktree_path
        prev_lockfile = _read_lockfile_at(worktree / "onx-jars.lock.json")
        _prune_previous_class_b_overrides(worktree, prev_lockfile, set(class_b_blobs.keys()))
        for relpath, data in sorted(class_b_blobs.items()):
            if relpath.casefold() == "server.properties":
                data = _merge_modpack_server_properties(server_root, data, restore_class_d=False)
            _write_safe_file(worktree, relpath, data)
        _write_safe_file(worktree, "onx-jars.lock.json", dump_lockfile(lockfile))

        try:
            save_res = save_service.save(
                server_id,
                server_root,
                install_branch,
                f"Install modpack {version_label[:120]}",
                strict_config_parse=False,
            )
        except ConflictError as exc:
            if _is_no_changes_to_commit_error(exc):
                return main_branch.sha, []
            raise
        from app.modules.versioning.infrastructure.git_commit_identity import (
            ensure_server_commit_sync,
            manifest_dict,
        )

        _install_manifest = manifest_dict(lockfile.loader.id, lockfile.mc)
        _install_message = f"Install modpack {version_label[:120]}"
        ensure_server_commit_sync(
            server_id=server_id,
            commit_id=save_res.commit_id,
            message=_install_message,
            manifest=_install_manifest,
            branch_name=install_branch,
            parent_commit_id=save_res.parent_commit_id,
        )
        merge_res = merge_service.merge(
            server_id,
            server_root,
            "main",
            [main_branch.sha, install_branch],
            f"Install modpack {version_label[:120]}",
            environment_choice="source",
            source_branch_name=install_branch,
        )
        ensure_server_commit_sync(
            server_id=server_id,
            commit_id=merge_res.commit_id,
            message=_install_message,
            manifest=_install_manifest,
            branch_name="main",
            parent_commit_id=main_branch.sha,
        )
    finally:
        with contextlib.suppress(Exception):
            branch_service.delete_branch(server_id, server_root, install_branch, force=True)
    warnings = [*save_res.warnings, *merge_res.warnings]
    return merge_res.commit_id, warnings


# ── Host LEC endpoints ──────────────────────────────────────────────────────


def _lec_rows_data(rows: Any) -> list[tuple[Any, ...]]:
    data: list[tuple[Any, ...]] = []
    for row in rows:
        r = cast(Any, row)
        data.append(
            (
                str(r.lec_key),
                str(r.loader_id),
                str(r.mc_version),
                str(r.loader_version),
                r.installer_version,
                r.java_major,
                str(r.status),
                int(r.size_bytes or 0),
                int(r.file_count or 0),
                r.complete_manifest_sha256,
                r.last_used_at,
                r.updated_at,
            )
        )
    return data


async def _compute_lec_snapshot(
    lec_store: LecStore,
    rows_data: list[tuple[Any, ...]],
    server_rows: list[tuple[str, str, str | None]],
) -> tuple[list[LecEntryResponse], CacheUsageResponse]:
    live_server_ids = [str(row[0]) for row in server_rows]
    classification, usage_totals, orphan_totals = await asyncio.gather(
        asyncio.to_thread(lec_store.classify_lec_references, server_rows),
        asyncio.to_thread(lec_store.cache_usage),
        asyncio.to_thread(lec_store.orphaned_host_state_summary, live_server_ids),
    )

    entries: dict[str, LecEntryResponse] = {}
    for (
        key,
        loader_id,
        mc_version,
        loader_version,
        installer_version,
        java_major,
        status,
        size_bytes,
        file_count,
        manifest_sha,
        last_used_at,
        updated_at,
    ) in rows_data:
        entries[key] = LecEntryResponse(
            lec_key=key,
            loader_id=loader_id,
            mc_version=mc_version,
            loader_version=loader_version,
            installer_version=installer_version,
            java_major=java_major,
            status=status,
            size_bytes=size_bytes,
            file_count=file_count,
            complete_manifest_sha256=manifest_sha,
            ready_on_disk=lec_store.entry_present(key),
            last_used_at=last_used_at,
            updated_at=updated_at,
        )

    for norm, _entry_path in lec_store._iter_lec_entry_dirs():
        if norm in entries:
            continue
        try:
            meta = lec_store._read_entry_metadata(norm)
            parts = parse_lec_key(norm)
        except Exception:
            continue
        entries[norm] = LecEntryResponse(
            lec_key=norm,
            loader_id=parts.loader,
            mc_version=parts.mc,
            loader_version=parts.version,
            installer_version=parts.installer,
            java_major=meta.java_major,
            status="ready",
            size_bytes=meta.total_bytes,
            file_count=meta.file_count,
            complete_manifest_sha256=meta.complete_manifest_sha256,
            ready_on_disk=True,
            last_used_at=None,
            updated_at=None,
        )

    for key, entry in entries.items():
        info = classification.info_for(key)
        entry.used_by = [CachedLoaderServer(**server) for server in info.used_by]
        entry.reference_status = info.status
        entry.orphan_server_ids = list(info.orphan_server_ids)
    entry_list = [entries[k] for k in sorted(entries)]

    loader_bytes, modpack_bytes, modpack_file_count = usage_totals
    orphaned_server_count, orphaned_bytes, _orphan_ids = orphan_totals
    usage = CacheUsageResponse(
        loader_bytes=loader_bytes,
        modpack_bytes=modpack_bytes,
        modpack_file_count=modpack_file_count,
        orphaned_server_count=orphaned_server_count,
        orphaned_bytes=orphaned_bytes,
    )
    return entry_list, usage


async def _load_lec_snapshot_inputs(
    lec_store: LecStore,
) -> tuple[str, list[tuple[Any, ...]], list[tuple[str, str, str | None]]]:
    async with database.session_factory() as session:
        result = await session.execute(
            select(LoaderEnvCacheEntryModel).order_by(LoaderEnvCacheEntryModel.lec_key)
        )
        rows_data = _lec_rows_data(list(result.scalars().all()))
        servers = await session.execute(
            select(
                ServerModel.id,
                ServerModel.name,
                ServerModel.root_path,
                ServerModel.working_directory,
            ).order_by(ServerModel.name, ServerModel.id)
        )
        server_rows = [
            (
                str(row.id),
                str(row.name),
                str(Path(row.root_path) / (row.working_directory or "."))
                if row.root_path
                else None,
            )
            for row in servers
        ]
    disk_fingerprint = await asyncio.to_thread(_lec_disk_fingerprint, lec_store)
    key = _lec_snapshot_key(tuple(rows_data), tuple(server_rows), disk_fingerprint)
    return key, rows_data, server_rows


@lec_router.get("/entries", response_model=list[LecEntryResponse])
async def list_lec_entries(
    lec_store: Annotated[LecStore, Depends(get_lec_store)],
    _current_user: Annotated[dict, Depends(require_admin_or_owner("settings:read"))],
) -> list[LecEntryResponse]:
    key, rows_data, server_rows = await _load_lec_snapshot_inputs(lec_store)
    entries, _usage = await _get_lec_snapshot(
        key, lambda: _compute_lec_snapshot(lec_store, rows_data, server_rows)
    )
    return entries


@lec_router.get("/usage", response_model=CacheUsageResponse)
async def get_cache_usage(
    lec_store: Annotated[LecStore, Depends(get_lec_store)],
    _current_user: Annotated[dict, Depends(require_admin_or_owner("settings:read"))],
) -> CacheUsageResponse:
    key, rows_data, server_rows = await _load_lec_snapshot_inputs(lec_store)
    _entries, usage = await _get_lec_snapshot(
        key, lambda: _compute_lec_snapshot(lec_store, rows_data, server_rows)
    )
    return usage


@lec_router.post("/prewarm", response_model=LecPrewarmResponse, status_code=201)
async def prewarm_lec_entry(
    body: LecPrewarmRequest,
    response: Response,
    event_bus: Annotated[EventBus, Depends(get_event_bus)],
    lec_builder: Annotated[LecBuilder, Depends(get_lec_builder)],
    current_user: Annotated[dict, Depends(require_admin_or_owner("settings:write"))],
) -> LecPrewarmResponse:
    _require_posix(
        "Loader cache pre-warm requires a POSIX host (Linux/macOS); "
        "native Windows support is planned for v0.1.2."
    )
    lec_key = body.lec_key
    assert lec_key is not None
    actor_id = _actor_id_from_user(current_user)
    op_service = get_operation_service(event_bus)
    op = await op_service.create_operation(
        type=OperationType.GENERIC.value,
        target_type="system",
        target_id=lec_key,
        actor_id=actor_id,
        metadata={"lec_key": lec_key, "action": "lec_prewarm"},
        initial_steps=[
            {
                "step_id": "PREWARM_LEC",
                "sequence": 1,
                "message_key": "operations.steps.prewarm_lec",
            }
        ],
    )

    async def _run() -> Any:
        await op_service.start_step(op.id, "PREWARM_LEC")
        try:
            res = await lec_builder.ensure_lec(lec_key)
            parts = parse_lec_key(lec_key)
            now = _utcnow()
            async with database.session_factory() as session:
                existing = await session.get(LoaderEnvCacheEntryModel, lec_key)
                if existing is None:
                    session.add(
                        LoaderEnvCacheEntryModel(
                            lec_key=lec_key,
                            loader_id=parts.loader,
                            mc_version=parts.mc,
                            loader_version=parts.version,
                            installer_version=parts.installer,
                            java_major=getattr(res, "java_major", None),
                            status="ready",
                            size_bytes=int(getattr(res, "total_bytes", 0) or 0),
                            file_count=int(getattr(res, "file_count", 0) or 0),
                            created_at=now,
                            last_used_at=now,
                            updated_at=now,
                        )
                    )
                    await session.commit()
            invalidate_lec_cache_snapshot()
            await op_service.complete_step(op.id, "PREWARM_LEC")
            await op_service.complete_operation(op.id)
            return res
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await op_service.confirm_cancellation(op.id)
            raise
        except BaseException as exc:
            with contextlib.suppress(Exception):
                await op_service.fail_step(op.id, "PREWARM_LEC", error=str(exc)[:500])
                await op_service.fail_operation(
                    op.id,
                    getattr(exc, "code", "INTERNAL_ERROR"),
                    str(exc)[:500],
                    failed_step_id="PREWARM_LEC",
                )
            raise

    if body.async_mode:

        async def _background() -> None:
            with contextlib.suppress(BaseException):
                await _run()

        task = asyncio.create_task(_background(), name=f"lec-prewarm:{op.id}")
        with contextlib.suppress(Exception):
            op_service.executor.register_task(op.id, task)
            op_service.executor.schedule_timeout_watch(op.id, op.timeout_seconds)
        response.status_code = 202
        return LecPrewarmResponse(
            lec_key=lec_key,
            status="queued",
            operation_id=op.id,
        )

    res = await _run()
    response.status_code = 201
    return LecPrewarmResponse(
        lec_key=res.lec_key,
        status="ready",
        file_count=int(res.file_count),
        total_bytes=int(res.total_bytes),
        java_major=res.java_major,
        unix_args_relpath=res.unix_args_relpath,
        operation_id=op.id,
    )


@lec_router.post("/gc", response_model=LecGcResponse)
async def gc_lec_cache(
    lec_store: Annotated[LecStore, Depends(get_lec_store)],
    _current_user: Annotated[dict, Depends(require_admin_or_owner("settings:write"))],
    body: LecGcRequest | None = None,
) -> LecGcResponse:
    _require_posix(
        "Loader/modpack cache garbage collection requires a POSIX host (Linux/macOS); "
        "native Windows support is planned for v0.1.2."
    )
    req = body or LecGcRequest()
    if req.lec_key is not None and req.scope != "loaders":
        raise ValidationError("Select the loader cache when removing one loader.", field="scope")
    if req.confirm_in_use and req.lec_key is None:
        raise ValidationError("Confirmation applies to one cached loader only.", field="lec_key")
    async with database.session_factory() as session:
        active_operation = await session.scalar(
            select(OperationModel.id)
            .where(
                OperationModel.status.in_(
                    (
                        OperationStatus.QUEUED,
                        OperationStatus.PREPARING,
                        OperationStatus.RUNNING,
                        OperationStatus.CANCEL_REQUESTED,
                    )
                )
            )
            .limit(1)
        )
        if active_operation is not None:
            raise ConflictError("Wait for active operations to finish before cleaning caches.")
        servers_result = await session.execute(
            select(
                ServerModel.id,
                ServerModel.name,
                ServerModel.root_path,
                ServerModel.working_directory,
            )
        )
        live_servers = [
            (
                str(server_id),
                str(name),
                str(Path(root) / (workdir or ".")) if root else None,
            )
            for server_id, name, root, workdir in servers_result.all()
        ]
        report = await lec_store.gc_unused_caches(
            min_age_days=0 if (req.lec_key or req.purge_orphans) else req.min_age_days,
            session=session,
            settings=AppSettings(),
            scope=req.scope,
            lec_key=req.lec_key,
            confirm_in_use=req.confirm_in_use,
            live_servers=live_servers,
            live_server_ids=[sid for sid, _name, _root in live_servers],
            purge_orphans=req.purge_orphans,
        )
        await session.commit()
    invalidate_lec_cache_snapshot()
    return LecGcResponse(
        pruned_lec_keys=list(report.pruned_lec_keys),
        pruned_cas_digests=list(report.pruned_cas_digests),
        freed_bytes=int(report.freed_bytes),
        pruned_orphan_server_ids=list(report.pruned_orphan_server_ids),
    )


# ── Server Modpack and Upgrade Settings ─────────────────────────────────────


@server_p55_router.get("/p55-settings", response_model=ServerP55SettingsResponse)
async def get_server_p55_settings(
    server_id: str,
    _current_user: Annotated[dict, Depends(require_server_permission("server.{id}.view"))],
) -> ServerP55SettingsResponse:
    async with database.session_factory() as session:
        server = await _load_server(session, server_id)
    return _p55_settings_response(server)


@server_p55_router.put("/p55-settings", response_model=ServerP55SettingsResponse)
async def update_server_p55_settings(
    server_id: str,
    body: ServerP55SettingsUpdateRequest,
    event_bus: Annotated[EventBus, Depends(get_event_bus)],
    current_user: Annotated[dict, Depends(require_server_permission("server.{id}.settings"))],
) -> ServerP55SettingsResponse:
    async with database.session_factory() as session:
        server = await _load_server(session, server_id)
        writable = cast(Any, server)
        if body.health_gate_boot_timeout_seconds is not None:
            validate_health_gate_timeout(body.health_gate_boot_timeout_seconds)
            writable.startup_timeout_seconds = body.health_gate_boot_timeout_seconds
        if body.install_optional_server_files is not None:
            writable.install_optional_server_files = body.install_optional_server_files
        if body.allow_experimental_paper_builds is not None:
            writable.allow_experimental_paper_builds = body.allow_experimental_paper_builds
        if body.download_host_allowlist is not None:
            writable.download_host_allowlist_json = list(body.download_host_allowlist)
        await session.commit()
        await session.refresh(server)

    resp = _p55_settings_response(server)
    await event_bus.publish(
        ServerP55SettingsUpdatedEvent(
            server_id=server_id,
            health_gate_boot_timeout_seconds=resp.health_gate_boot_timeout_seconds,
            install_optional_server_files=resp.install_optional_server_files,
            allow_experimental_paper_builds=resp.allow_experimental_paper_builds,
            download_host_allowlist=list(resp.download_host_allowlist),
            actor_type="user",
            actor_id=_actor_id_from_user(current_user),
        )
    )
    return resp


# ── Modpack Inspect & Install ───────────────────────────────────────────────


def _collect_modpack_inspect_warnings(
    layout: HostStateLayout,
    *,
    server_id: str,
    server_root: Path | None,
    source_mc: str | None,
    source_loader: str | None,
    plan: InstallPlan,
    primary_world: str | None = None,
    branch: str | None = None,
    override_blobs: Mapping[str, bytes] | None = None,
) -> list[str]:
    """Compute structured replacement / version-change / world-backup / bytecode warnings."""
    from app.modules.plugin.infrastructure.jar_metadata_parser import (
        detect_jar_required_java_version,
    )
    from app.modules.versioning.infrastructure.java_floor import (
        resolve_java_floor_from_mc_version,
    )

    warnings: list[str] = []

    existing_lf: LockfileV21 | None = None
    target_branch = (branch or "").strip() or None
    if target_branch and target_branch != "main":
        repo_base = layout.repo_dir(server_id)
        repo_git = repo_base / "repo.git"
        if repo_git.exists():
            with contextlib.suppress(Exception):
                from app.modules.versioning.infrastructure.git_runner import GitRunner

                runner = GitRunner(repo_path=repo_git, config_path=repo_base / "gitconfig")
                show_res = runner.run(
                    "show", f"refs/heads/{target_branch}:onx-jars.lock.json", check=False
                )
                if show_res.returncode == 0 and show_res.stdout.strip():
                    existing_lf = parse_lockfile(show_res.stdout.encode("utf-8"))
        if existing_lf is not None:
            source_mc = existing_lf.mc
            source_loader = existing_lf.loader.id
    else:
        with contextlib.suppress(Exception):
            existing_lf = LockfileService(layout).read(server_id)
        if existing_lf is None and server_root is not None:
            existing_lf = _read_lockfile_at(server_root / ".onx-manager" / "onx-jars.lock.json")
        if existing_lf is None:
            repo_base = layout.repo_dir(server_id)
            repo_git = repo_base / "repo.git"
            if repo_git.exists():
                with contextlib.suppress(Exception):
                    from app.modules.versioning.infrastructure.git_runner import GitRunner

                    runner = GitRunner(repo_path=repo_git, config_path=repo_base / "gitconfig")
                    show_res = runner.run("show", "main:onx-jars.lock.json", check=False)
                    if show_res.returncode == 0 and show_res.stdout.strip():
                        existing_lf = parse_lockfile(show_res.stdout.encode("utf-8"))

    existing_label: str | None = None
    lockfile_mod_count = 0
    if existing_lf is not None:
        if existing_lf.modpack is not None:
            raw_label = (
                existing_lf.modpack.version_label or existing_lf.modpack.project_id or ""
            ).strip()
            if raw_label:
                existing_label = raw_label
        lockfile_mod_count = sum(
            1
            for entry in existing_lf.files
            if entry.path.lower().startswith("mods/") and entry.path.lower().endswith(".jar")
        )

    disk_mod_count = 0
    if server_root is not None:
        mods_dir = server_root / "mods"
        if mods_dir.is_dir() and not mods_dir.is_symlink():
            with contextlib.suppress(OSError):
                for dirpath, dirnames, filenames in os.walk(
                    mods_dir, topdown=True, followlinks=False
                ):
                    dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
                    for filename in filenames:
                        lower_name = filename.lower()
                        if lower_name.endswith((".jar", ".jar.disabled")):
                            full = Path(dirpath) / filename
                            if not full.is_symlink() and full.is_file():
                                disk_mod_count += 1

    existing_mod_count = max(lockfile_mod_count, disk_mod_count)
    has_existing_mods = existing_label is not None or existing_mod_count > 0
    if existing_label is not None:
        warnings.append(f"existing_modpack_will_be_replaced:{existing_label}")
    elif existing_mod_count > 0:
        mod_word = "mod" if existing_mod_count == 1 else "mods"
        warnings.append(f"existing_modpack_will_be_replaced:{existing_mod_count} {mod_word}")

    eff_from_mc = (source_mc or (existing_lf.mc if existing_lf else "") or "").strip()
    eff_from_loader = (
        (source_loader or (existing_lf.loader.id if existing_lf else "") or "").strip().lower()
    )
    to_mc = (plan.mc_version or "").strip()
    to_loader = (plan.loader_id or "").strip().lower()
    mc_or_loader_changed = bool(
        (eff_from_mc and to_mc and eff_from_mc != to_mc)
        or (eff_from_loader and to_loader and eff_from_loader != to_loader)
    )
    if mc_or_loader_changed:
        from_desc = " ".join(p for p in (eff_from_loader, eff_from_mc) if p)
        to_desc = " ".join(p for p in (to_loader, to_mc) if p)
        warnings.append(f"mc_loader_version_change:{from_desc} -> {to_desc}")

    has_existing_world = False
    if server_root is not None:
        world_candidates = ["world"]
        cleaned_world = primary_world.strip() if primary_world else ""
        if cleaned_world and cleaned_world not in world_candidates:
            world_candidates.append(cleaned_world)
        for world_name in world_candidates:
            world_dir = server_root / world_name
            if world_dir.is_dir() and not world_dir.is_symlink():
                with contextlib.suppress(OSError):
                    if any(world_dir.iterdir()):
                        has_existing_world = True
                        break

    if has_existing_world and (has_existing_mods or mc_or_loader_changed):
        warnings.append("existing_world_backup_recommended")

    if override_blobs:
        target_java = resolve_java_floor_from_mc_version(plan.mc_version)
        for relpath, blob in sorted(override_blobs.items()):
            if not _is_addon_jar_path(relpath):
                continue
            req_java = detect_jar_required_java_version(blob)
            if req_java is not None and req_java > target_java:
                warn = (
                    f"java_bytecode_mismatch:{relpath}:"
                    f"requires_java_{req_java}_runtime_java_{target_java}"
                )
                if warn not in warnings:
                    warnings.append(warn)

    return warnings


def _modpack_archive_format(
    archive_path: Path, requested: Literal["auto", "mrpack", "curseforge"]
) -> str:
    try:
        with zipfile.ZipFile(archive_path, "r") as archive:
            names = set(archive.namelist())
    except (zipfile.BadZipFile, OSError) as exc:
        raise ModpackFormatError("Not a valid modpack ZIP archive", field="archive") from exc
    if requested != "auto":
        return requested
    if "modrinth.index.json" in names:
        return "mrpack"
    if "manifest.json" in names:
        return "curseforge"
    raise ModpackFormatError(
        "Modpack archive must contain modrinth.index.json or manifest.json", field="format"
    )


def _staged_modpack_plan_dict(plan: InstallPlan, icon_url: str | None) -> dict[str, Any]:
    plan_dict = cast(dict[str, Any], plan.to_dict())
    if icon_url:
        plan_dict["modrinth_icon_url"] = icon_url
    return plan_dict


def _write_staged_modpack_plan(
    staged_dir: Path,
    plan: InstallPlan,
    override_blobs: Mapping[str, bytes],
    checkpoint: Callable[[], None],
    *,
    icon_url: str | None,
) -> dict[str, Any]:
    plan_dict = _staged_modpack_plan_dict(plan, icon_url)
    atomic_write_private(
        staged_dir / "plan.json",
        json.dumps(plan_dict, sort_keys=True).encode("utf-8"),
        mode=0o600,
        fsync_parent=True,
    )
    overrides_dir = staged_dir / "overrides"
    overrides_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    for relpath, blob in sorted(override_blobs.items()):
        checkpoint()
        _write_safe_file(overrides_dir, relpath, blob)
    return plan_dict


@server_p55_router.post("/modpacks/inspect", response_model=ModpackInspectResponse)
async def inspect_modpack(
    server_id: str,
    request: Request,
    upgrade_service: Annotated[ModpackUpgradeService, Depends(get_modpack_upgrade_service)],
    _current_user: Annotated[dict, Depends(require_server_permission("server.{id}.write"))],
    event_bus: Annotated[EventBus, Depends(get_event_bus)],
    file: Annotated[UploadFile | None, File()] = None,
    format: Annotated[Literal["auto", "mrpack", "curseforge"], Form()] = "auto",
    project_id: Annotated[str, Form()] = "local",
    version_id: Annotated[str, Form()] = "local",
    modrinth_version_id: Annotated[str | None, Form()] = None,
    modrinth_project_id: Annotated[str | None, Form()] = None,
    install_optional_server_files: Annotated[bool | None, Form()] = None,
    branch: Annotated[str | None, Form()] = None,
    inspection_id: Annotated[uuid.UUID | None, Form()] = None,
) -> ModpackInspectResponse:
    _require_posix(
        "Modpack inspection requires a POSIX host (Linux/macOS); "
        "native Windows support is planned for v0.1.2."
    )
    upstream_segment(project_id)
    clean_modrinth_version_id = (
        upstream_segment(modrinth_version_id) if modrinth_version_id is not None else None
    )
    clean_modrinth_project_id = (
        upstream_segment(modrinth_project_id) if modrinth_project_id is not None else None
    )
    has_file = file is not None
    has_modrinth = clean_modrinth_version_id is not None
    if has_file == has_modrinth:
        raise ValidationError(
            "Provide either an uploaded modpack file or modrinth_version_id, not both.",
            field="file" if not has_file else "modrinth_version_id",
        )

    settings = AppSettings()
    layout = ensure_host_state_layout(settings)

    async with database.session_factory() as session:
        srv = cast(Any, await _load_server(session, server_id))
        _assert_modpack_supported_loader(srv)
        extra_hosts = _server_allowlist(srv)
        optional_flag = (
            install_optional_server_files
            if install_optional_server_files is not None
            else bool(getattr(srv, "install_optional_server_files", True))
        )
        server_mode = str(getattr(srv, "mode", "simple") or "simple").lower()
        source_mc: str | None = str(srv.minecraft_version) if srv.minecraft_version else None
        source_loader: str | None = str(srv.server_type) if srv.server_type else None

        raw_root = getattr(srv, "root_path", None)
        primary_world = getattr(srv, "primary_world", None)

    staged_pack_id = str(uuid.uuid4())
    staged_dir = _staged_pack_dir(layout, server_id, staged_pack_id)
    archive_path = staged_dir / ("archive.mrpack" if has_modrinth else "archive.zip")
    max_mb = int(getattr(settings, "import_max_zip_size_mb", 0) or 0)
    max_bytes = max_mb * 1024 * 1024 if max_mb > 0 else 0
    effective_project_id = project_id
    effective_version_id = version_id
    modrinth_icon_url: str | None = None

    def _stage_archive(checkpoint: Callable[[], None]) -> None:
        assert file is not None
        staged_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        total_bytes = 0
        with archive_path.open("wb") as fh:
            while chunk := file.file.read(_UPLOAD_CHUNK_BYTES):
                checkpoint()
                total_bytes += len(chunk)
                if max_bytes and total_bytes > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"Uploaded archive exceeds maximum size of {max_mb} MB",
                    )
                fh.write(chunk)

    async def _wait_for_disconnect() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass

    try:
        if clean_modrinth_version_id is not None:
            from app.modules.plugin.infrastructure.providers.modrinth import ModrinthProvider

            provider = ModrinthProvider()
            version_info = await provider.get_version(clean_modrinth_version_id)
            if (
                clean_modrinth_project_id is not None
                and version_info.project_id != clean_modrinth_project_id
            ):
                raise ValidationError(
                    f"Modrinth version '{clean_modrinth_version_id}' does not belong to "
                    f"project '{clean_modrinth_project_id}'",
                    field="modrinth_project_id",
                )
            mrpack_files = [
                f
                for f in version_info.files
                if (f.filename or "").strip().lower().endswith(".mrpack")
            ]
            target_file = next((f for f in mrpack_files if f.primary), None) or (
                mrpack_files[0] if mrpack_files else None
            )
            if target_file is None or not target_file.url:
                raise ValidationError(
                    f"Modrinth version '{clean_modrinth_version_id}' does not contain a "
                    ".mrpack archive",
                    field="modrinth_version_id",
                )
            if max_bytes and target_file.size_bytes > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"Downloaded archive exceeds maximum size of {max_mb} MB",
                )
            staged_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            expected_size = target_file.size_bytes or None
            loop = asyncio.get_running_loop()
            speed_tracker = RollingSpeedTracker()

            async def _archive_progress(
                done: int,
                total: int | None,
                *,
                status: str = "downloading",
                retry_attempt: int = 0,
            ) -> None:
                now = loop.time()
                speed_tracker.record(now, done)
                speed_bps = (
                    0.0 if status in ("stalled", "retrying") else speed_tracker.speed_bps(now)
                )
                await event_bus.publish(
                    ModpackArchiveProgressEvent(
                        server_id=server_id,
                        inspection_id=inspection_id.hex if inspection_id is not None else "",
                        bytes_done=done,
                        bytes_total=total,
                        speed_bps=speed_bps,
                        status=status,
                        retry_attempt=retry_attempt,
                        max_retries=3,
                    )
                )

            progress_options = {}
            if inspection_id is not None:
                await _archive_progress(0, expected_size)
                progress_options["on_progress"] = _archive_progress
            download = asyncio.create_task(
                download_modrinth_archive(
                    target_file.url,
                    archive_path,
                    expected_size=expected_size,
                    expected_sha1=target_file.sha1 or None,
                    expected_sha512=target_file.sha512 or None,
                    max_bytes=max_bytes or DEFAULT_MAX_DOWNLOAD_BYTES,
                    **progress_options,
                )
            )
            disconnected = asyncio.create_task(_wait_for_disconnect())
            try:
                await asyncio.wait((download, disconnected), return_when=asyncio.FIRST_COMPLETED)
                if not download.done():
                    raise HTTPException(status_code=499, detail="Modpack inspection cancelled")
                await download
            finally:
                disconnected.cancel()
                if not download.done():
                    download.cancel()
                await asyncio.gather(download, disconnected, return_exceptions=True)
            effective_project_id = (
                version_info.project_id or clean_modrinth_project_id or project_id
            )
            effective_version_id = version_info.version_id or clean_modrinth_version_id
            try:
                async with asyncio.timeout(5):
                    projects = await provider.get_projects_by_ids(
                        (effective_project_id,), max_retries=0, wait_for_ratelimit=False
                    )
                    project = projects.get(effective_project_id)
                    if project:
                        modrinth_icon_url = project.icon_url.strip() or None
            except (DownloadError, TimeoutError, TypeError):
                # Optional artwork must not block inspecting an otherwise usable pack.
                pass
            detected = "mrpack"
        else:
            await _run_disk_step(_stage_archive)
            detected = await asyncio.to_thread(_modpack_archive_format, archive_path, format)

        if detected == "mrpack":
            plan, override_blobs = await parse_mrpack(
                archive_path,
                install_optional_server_files=optional_flag,
                extra_allowed_hosts=extra_hosts,
                project_id=effective_project_id,
                version_id=effective_version_id,
                modrinth_client=getattr(upgrade_service, "_modrinth_client", None),
            )
        else:
            async with database.session_factory() as session:
                api_key = await resolve_curseforge_api_key(
                    session, layout=layout, settings=settings
                )
            if not api_key:
                raise CurseForgeApiKeyMissingError()
            plan, override_blobs = await parse_curseforge_zip(
                archive_path,
                api_key=api_key,
                install_optional_server_files=optional_flag,
                extra_allowed_hosts=extra_hosts,
                project_id=effective_project_id,
                version_id=effective_version_id,
            )

        extra_warnings = await asyncio.to_thread(
            _collect_modpack_inspect_warnings,
            layout,
            server_id=server_id,
            server_root=Path(os.path.abspath(str(raw_root))) if raw_root else None,
            source_mc=source_mc,
            source_loader=source_loader,
            plan=plan,
            primary_world=primary_world,
            branch=branch,
            override_blobs=override_blobs,
        )
        if extra_warnings:
            plan = replace_plan(plan, warnings=[*plan.warnings, *extra_warnings])
        plan_dict = await _run_disk_step(
            lambda checkpoint: _write_staged_modpack_plan(
                staged_dir, plan, override_blobs, checkpoint, icon_url=modrinth_icon_url
            )
        )
    except BaseException:
        await asyncio.to_thread(shutil.rmtree, staged_dir, ignore_errors=True)
        raise

    await upgrade_service._upgrade_repo.create(
        upgrade_id=staged_pack_id,
        server_id=server_id,
        kind="modpack_install",
        mode=server_mode,
        status="awaiting_manual_uploads" if plan.has_unresolved_blockers else "planned",
        source_mc=source_mc,
        target_mc=plan.mc_version,
        source_loader_id=source_loader,
        target_loader_id=plan.loader_id,
        target_loader_version=plan.loader_version,
        plan_json=plan_dict,
        manual_blockers_json=[cast(dict[str, Any], b.to_dict()) for b in plan.manual_blockers],
    )
    return ModpackInspectResponse(
        server_id=server_id,
        staged_pack_id=staged_pack_id,
        source=plan.source,
        mc_version=plan.mc_version,
        loader_id=plan.loader_id,
        loader_version=plan.loader_version,
        has_unresolved_blockers=plan.has_unresolved_blockers,
        plan=plan_dict,
    )


@server_p55_router.post("/modpacks/install", response_model=ModpackInstallResponse)
async def install_modpack(
    server_id: str,
    body: ModpackInstallRequest,
    response: Response,
    event_bus: Annotated[EventBus, Depends(get_event_bus)],
    upgrade_service: Annotated[ModpackUpgradeService, Depends(get_modpack_upgrade_service)],
    lec_store: Annotated[LecStore, Depends(get_lec_store)],
    lec_builder: Annotated[LecBuilder, Depends(get_lec_builder)],
    current_user: Annotated[dict, Depends(require_server_permission("server.{id}.write"))],
) -> ModpackInstallResponse:
    _require_posix(
        "Modpack installation requires a POSIX host (Linux/macOS); "
        "native Windows support is planned for v0.1.2."
    )
    settings = AppSettings()
    layout = ensure_host_state_layout(settings)
    async with database.session_factory() as session:
        server = await _load_server(session, server_id)
        _assert_modpack_supported_loader(server)
        extra_hosts = _server_allowlist(server)
        server_mode = str(getattr(server, "mode", "simple") or "simple").lower()
        server_status = str(getattr(server, "status", "stopped") or "stopped").lower()
        raw_root = getattr(server, "root_path", None)
        initial_server_mc = str(getattr(server, "minecraft_version", "") or "")
        initial_server_loader = str(getattr(server, "server_type", "") or "").lower()

    if not raw_root:
        raise ValidationError("Server root path is not configured", field="root_path")
    server_root = Path(os.path.abspath(str(raw_root)))

    target_branch = body.branch
    if server_mode == "advanced" and target_branch is None:
        target_branch = "main"
    is_working_branch_install = (
        server_mode == "advanced" and target_branch is not None and target_branch != "main"
    )
    if server_mode == "advanced" and target_branch == "main":
        await _enforce_main_branch_protection(server_id)
    elif is_working_branch_install and target_branch is not None:
        await asyncio.to_thread(
            _validate_working_branch_target,
            layout,
            server_id=server_id,
            server_root=server_root,
            branch_name=target_branch,
        )

    if not is_working_branch_install and server_status in (
        "running",
        "starting",
        "restarting",
        "stopping",
    ):
        raise ConflictError(
            "Cannot install a modpack while the server is running. "
            "Stop the server first and try again."
        )

    row_raw = await upgrade_service._upgrade_repo.get(body.staged_pack_id)
    row = cast(Any, row_raw)
    if row is None or str(row.server_id) != server_id or not row.plan_json:
        raise NotFoundError(
            f"Staged modpack '{body.staged_pack_id}' not found for server '{server_id}'"
        )

    _assert_upgrade_can_apply(row)
    plan = _install_plan_from_dict(cast(dict[str, Any], row.plan_json))
    modrinth_icon_url = row.plan_json.get("modrinth_icon_url")
    excluded = {path.casefold() for path in body.excluded_paths}
    if excluded:
        plan = replace_plan(
            plan,
            files=[item for item in plan.files if item.path.casefold() not in excluded],
            overrides=[item for item in plan.overrides if item.path.casefold() not in excluded],
            manual_blockers=[
                item for item in plan.manual_blockers if item.path.casefold() not in excluded
            ],
            skipped_client_files=[
                path for path in plan.skipped_client_files if path.casefold() not in excluded
            ],
            skipped_client_entries=[
                item for item in plan.skipped_client_entries if item.path.casefold() not in excluded
            ],
        )
    if plan.has_unresolved_blockers:
        _raise_for_unresolved_blocker(plan)

    staged_dir = _staged_pack_dir(layout, server_id, body.staged_pack_id)
    actor_id = _actor_id_from_user(current_user)
    op_service = get_operation_service(event_bus)
    op_metadata: dict[str, Any] = {
        "staged_pack_id": body.staged_pack_id,
        "install_request": body.model_dump(exclude_none=True, exclude={"async_mode"}),
    }
    if target_branch is not None:
        op_metadata["branch"] = target_branch
    op = await op_service.create_operation(
        type=OperationType.MODPACK_INSTALL.value,
        target_type="server",
        target_id=server_id,
        actor_id=actor_id,
        metadata=op_metadata,
        timeout_seconds=body.timeout_seconds
        or (_UPGRADE_TIMEOUT_SECONDS + MAX_FILE_DOWNLOAD_TIMEOUT),
        initial_steps=_operation_steps(*_modpack_install_steps(server_mode)),
    )

    current_step = "PREPARE_PLAN"

    async def _checkpoint() -> None:
        await _operation_checkpoint(op_service, op.id)

    last_transfer_check = float("-inf")

    async def _transfer_checkpoint() -> None:
        nonlocal last_transfer_check
        now = asyncio.get_running_loop().time()
        if now - last_transfer_check >= 0.25:
            last_transfer_check = now
            await _checkpoint()

    async def _advance(next_step: str, *, skip_current: str | None = None) -> None:
        nonlocal current_step
        await _checkpoint()
        if skip_current:
            await op_service.skip_step(op.id, current_step, message=skip_current)
        else:
            await op_service.complete_step(op.id, current_step)
        current_step = next_step
        await op_service.start_step(op.id, current_step)

    async def _emit_transfer(progress: float, context: dict[str, object]) -> None:
        await op_service.record_step_progress(op.id, "DOWNLOAD_MODS", progress, context=context)

    async def _emit_log(message: str, *, level: str = "info") -> None:
        await op_service.emit_log(op.id, message, level=level, step_id=current_step)

    async def _run_install() -> ModpackInstallResponse:
        latest = await upgrade_service._upgrade_repo.get(body.staged_pack_id)
        if latest is None:
            raise NotFoundError(f"Staged modpack '{body.staged_pack_id}' no longer exists")
        _assert_upgrade_can_apply(latest)
        await upgrade_service._upgrade_repo.update_status(
            body.staged_pack_id, "applying", operation_id=op.id
        )
        cas = upgrade_service._cas
        try:
            await op_service.start_step(op.id, current_step)
            await _emit_log(
                f"Preparing {len(plan.files)} server files and {len(plan.overrides)} overrides."
            )
            override_blobs = await asyncio.to_thread(
                _read_override_blobs_from_dir, staged_dir / "overrides", plan
            )
            current_plan = plan
            await _advance("DOWNLOAD_MODS")
            is_curseforge = current_plan.source == "curseforge"
            transfer = TransferTelemetry(
                (f for f in current_plan.files if not is_curseforge or f.downloads),
                on_progress=_emit_transfer,
                checkpoint=_transfer_checkpoint,
            )
            await transfer.start()
            if is_curseforge:
                current_plan, downloaded = await download_curseforge_plan_files(
                    current_plan,
                    cas,
                    extra_allowed_hosts=extra_hosts,
                    modrinth_client=upgrade_service._modrinth_client,
                    transfer=transfer,
                )
                if current_plan.has_unresolved_blockers:
                    await upgrade_service._upgrade_repo.update_status(
                        body.staged_pack_id,
                        "awaiting_manual_uploads",
                        plan_json=_staged_modpack_plan_dict(current_plan, modrinth_icon_url),
                        manual_blockers_json=[
                            cast(dict[str, Any], b.to_dict()) for b in current_plan.manual_blockers
                        ],
                    )
                    _raise_for_unresolved_blocker(current_plan)
            else:
                downloaded = await _download_modrinth_plan_files(
                    current_plan,
                    cas,
                    extra_allowed_hosts=extra_hosts,
                    downloader=upgrade_service._download_to_cas,
                    transfer=transfer,
                )

            await _advance("FILTER_AND_RESCUE")
            current_plan, dropped_client_jars = await asyncio.to_thread(
                _filter_downloaded_client_only_jars,
                current_plan,
                cas,
                downloaded,
                override_blobs,
            )
            for dropped_path in dropped_client_jars:
                await _emit_log(f"Skipped client-only mod JAR: {dropped_path}", level="warning")
            for warn in current_plan.warnings:
                if warn.startswith("java_bytecode_mismatch:"):
                    await _emit_log(f"Java bytecode compatibility warning: {warn}", level="warning")

            current_plan, downloaded, rescued_deps = await _rescue_skipped_client_dependencies(
                current_plan,
                cas=cas,
                downloaded=downloaded,
                override_blobs=override_blobs,
                extra_allowed_hosts=extra_hosts,
                downloader=upgrade_service._download_to_cas,
                checkpoint=_checkpoint,
            )
            for rescued_mod_id, rescued_path in rescued_deps:
                await _emit_log(
                    f"Rescued client-tagged dependency '{rescued_mod_id}' "
                    f"({Path(rescued_path).name}) required by server mod(s)"
                )

            (
                current_plan,
                override_blobs,
                downloaded,
                sanitize_warnings,
                sanitized_plan_mutated,
            ) = await asyncio.to_thread(
                _sanitize_install_plan_class_b,
                current_plan,
                cas=cas,
                override_blobs=override_blobs,
                downloaded=downloaded,
            )
            for _, warn_msg in sanitize_warnings:
                await _emit_log(warn_msg, level="warning")

            await _advance("PREPARE_LOADER")
            candidate_lec_key = _default_lec_key(
                current_plan,
                explicit_lec_key=body.lec_key,
                fabric_installer_version=body.fabric_installer_version,
            )
            target_unix_args_rel: str | None = None
            if current_plan.loader_id in ("forge", "neoforge", "quilt"):
                with contextlib.suppress(Exception):
                    target_unix_args_rel = lec_unix_args_relpath(parse_lec_key(candidate_lec_key))

            def _has_stale_loader_dirs(root: Path, expected_unix: str | None) -> bool:
                for base_rel in (
                    "libraries/net/neoforged/neoforge",
                    "libraries/net/minecraftforge/forge",
                    "libraries/org/quiltmc/quilt-loader",
                ):
                    base_dir = root / base_rel
                    if base_dir.is_symlink() or not base_dir.is_dir():
                        continue
                    for child in base_dir.iterdir():
                        if f"{base_rel}/{child.name}/unix_args.txt" != expected_unix:
                            return True
                return False

            def _prune_stale_loader_dirs(root: Path, expected_unix: str | None) -> None:
                for base_rel in (
                    "libraries/net/neoforged/neoforge",
                    "libraries/net/minecraftforge/forge",
                    "libraries/org/quiltmc/quilt-loader",
                ):
                    base_dir = root / base_rel
                    if base_dir.is_symlink() or not base_dir.is_dir():
                        continue
                    for child in list(base_dir.iterdir()):
                        if f"{base_rel}/{child.name}/unix_args.txt" != expected_unix:
                            _remove_tree(child)

            loader_or_mc_changed = (
                initial_server_mc != current_plan.mc_version
                or initial_server_loader != current_plan.loader_id
            )
            has_target_unix = bool(
                target_unix_args_rel and (server_root / target_unix_args_rel).is_file()
            )
            verified_lec = None
            with contextlib.suppress(LecMissingError, ValidationError, OSError):
                verified_lec = await asyncio.to_thread(lec_store.verify_entry, candidate_lec_key)
            # Include fabric in best-effort auto-LEC, and for working-branch
            # installs (or fresh installs missing target unix_args.txt) check LEC cache
            # readiness directly instead of skipping because live server_root had unix_args.
            auto_lec_loaders = ("forge", "neoforge", "quilt", "fabric")
            needs_auto_lec = (
                current_plan.loader_id in auto_lec_loaders
                and verified_lec is None
                and (
                    is_working_branch_install
                    or current_plan.loader_id == "fabric"
                    or not has_target_unix
                    or loader_or_mc_changed
                    or await asyncio.to_thread(
                        _has_stale_loader_dirs, server_root, target_unix_args_rel
                    )
                )
            )
            skip_loader: str | None = None
            if verified_lec is not None:
                skip_loader = "Loader cache is already ready."
            elif body.build_lec or needs_auto_lec:
                try:
                    build = await lec_builder.ensure_lec(candidate_lec_key, on_log=_emit_log)
                    verified_lec = build.metadata
                except Exception as exc:
                    if body.build_lec:
                        raise
                    await _emit_log(f"Couldn't prepare the loader cache: {exc}", level="warning")
            else:
                skip_loader = "No loader cache build is needed."
            effective_lec_key = verified_lec.lec_key if verified_lec is not None else None

            await _advance("APPLY_AND_COMMIT", skip_current=skip_loader)
            await _emit_log(
                f"Applying modpack to branch '{target_branch}'."
                if is_working_branch_install
                else "Applying modpack to the server directory."
            )

            server_jar_entry = await _resolve_server_jar_entry_for_modpack(
                layout,
                server_id=server_id,
                server_root=server_root,
                plan=current_plan,
                cas=cas,
                upgrade_service=upgrade_service,
                extra_hosts=extra_hosts,
                effective_lec_key=effective_lec_key,
                target_branch=target_branch,
            )

            pack_icon = None
            if modrinth_icon_url and SERVER_ICON_PATH not in excluded:
                await _checkpoint()
                pack_icon = await download_modpack_icon(modrinth_icon_url)
            if pack_icon is not None:
                icon_override = build_server_icon_override(
                    pack_icon, archive_path=SERVER_ICON_PATH, source_layer="modrinth-project"
                )
                current_plan = replace_plan(
                    current_plan,
                    overrides=[
                        *(
                            override
                            for override in current_plan.overrides
                            if override.path != SERVER_ICON_PATH
                        ),
                        icon_override,
                    ],
                )
                override_blobs[SERVER_ICON_PATH] = pack_icon

            lockfile = await asyncio.to_thread(
                build_lockfile_from_install_plan,
                current_plan,
                cas=cas,
                downloaded_files=downloaded,
                override_blobs=override_blobs,
                lec_key=effective_lec_key,
                extra_files=(server_jar_entry,) if server_jar_entry is not None else (),
            )

            class_b_blobs: dict[str, bytes] = {}
            for override in current_plan.overrides:
                if override.classification != "B":
                    continue
                blob = override_blobs.get(override.path)
                if blob is not None:
                    class_b_blobs[override.path] = blob

            commit_sha: str | None = None
            if is_working_branch_install:
                assert target_branch is not None
                await _checkpoint()
                commit_sha, commit_warnings, idempotent = await _run_disk_step(
                    lambda _: _commit_advanced_modpack_to_branch(
                        layout,
                        server_id=server_id,
                        server_root=server_root,
                        branch_name=target_branch,
                        lockfile=lockfile,
                        class_b_blobs=class_b_blobs,
                        version_label=current_plan.version_label,
                    )
                )
                if idempotent:
                    await _emit_log(f"Modpack files already match branch '{target_branch}'.")
                for warn_msg in commit_warnings:
                    await _emit_log(warn_msg, level="warning")
            else:
                from app.modules.server.application.lifecycle_lock import (
                    ServerLifecycleLockTimeoutError,
                    get_lifecycle_lease_manager,
                )

                try:
                    lease_cm = get_lifecycle_lease_manager().acquire(
                        server_id,
                        holder=f"modpack_install:{op.id}",
                        wait_timeout=10.0,
                    )
                except Exception:
                    lease_cm = contextlib.nullcontext()

                try:
                    async with lease_cm:
                        async with database.session_factory() as check_session:
                            live_srv = await _load_server(check_session, server_id)
                            live_status = str(
                                getattr(live_srv, "status", "stopped") or "stopped"
                            ).lower()
                            if live_status in (
                                "running",
                                "starting",
                                "restarting",
                                "stopping",
                            ):
                                raise ConflictError(
                                    "Cannot install a modpack while the server is running. "
                                    "Stop the server first and try again."
                                )

                        await _checkpoint()

                        def _apply_live(checkpoint: Callable[[], None]) -> None:
                            checkpoint()
                            server_root.mkdir(parents=True, exist_ok=True)
                            prev_lockfile = None
                            with contextlib.suppress(Exception):
                                prev_lockfile = LockfileService(layout).read(server_id)
                            if prev_lockfile is None:
                                prev_lockfile = _read_lockfile_at(
                                    server_root / ".onx-manager" / "onx-jars.lock.json"
                                )
                            class_a_paths = {f.path.casefold() for f in lockfile.files}
                            collisions = class_a_paths.intersection(
                                path.casefold() for path in class_b_blobs
                            )
                            if collisions:
                                raise ConflictError(
                                    "Modpack override collides with a verified artifact: "
                                    f"{min(collisions)[:128]}"
                                )
                            _prune_previous_live_modpack_artifacts(
                                server_root,
                                prev_lockfile=prev_lockfile,
                                new_lockfile=lockfile,
                                new_class_b_paths=set(class_b_blobs),
                                loader_or_mc_changed=loader_or_mc_changed,
                            )
                            for relpath, blob in class_b_blobs.items():
                                checkpoint()
                                if relpath.casefold() == "server.properties":
                                    blob = _merge_modpack_server_properties(server_root, blob)
                                _write_safe_file(server_root, relpath, blob)
                            CleanExportService(layout, cas=cas)._materialize_class_a(
                                server_root, lockfile, overwrite=True, checkpoint=checkpoint
                            )
                            checkpoint()
                            if lockfile.lec is not None:
                                lec_store.attach_to_target(
                                    lockfile.lec.key, server_root, verified=verified_lec
                                )
                            elif loader_or_mc_changed:
                                _prune_stale_loader_dirs(server_root, target_unix_args_rel)
                            LockfileService(layout).write(server_id, lockfile)
                            _write_safe_file(
                                server_root,
                                ".onx-manager/onx-jars.lock.json",
                                dump_lockfile(lockfile),
                            )

                        await _run_disk_step(_apply_live)
                except ServerLifecycleLockTimeoutError as exc:
                    raise ConflictError(
                        "Server is busy with another lifecycle operation. Please try again shortly."
                    ) from exc

                if server_mode == "advanced":
                    await _checkpoint()
                    commit_sha, commit_warnings = await _run_disk_step(
                        lambda _: _commit_advanced_modpack_install(
                            layout,
                            server_id=server_id,
                            server_root=server_root,
                            staged_pack_id=body.staged_pack_id,
                            lockfile=lockfile,
                            class_b_blobs=class_b_blobs,
                            version_label=current_plan.version_label,
                        )
                    )
                    for warn_msg in commit_warnings:
                        await _emit_log(warn_msg, level="warning")

                await _advance("FINALIZE")
                async with database.session_factory() as session:
                    srv = await _load_server(session, server_id)
                    writable_srv = cast(Any, srv)
                    writable_srv.minecraft_version = current_plan.mc_version
                    writable_srv.server_type = current_plan.loader_id
                    if server_mode == "simple":
                        existing_lc: dict[str, Any] = {}
                        raw_lc = getattr(writable_srv, "launch_config_json", None)
                        if isinstance(raw_lc, str) and raw_lc.strip():
                            with contextlib.suppress(ValueError, TypeError):
                                parsed_lc = json.loads(raw_lc)
                                if isinstance(parsed_lc, dict):
                                    existing_lc = parsed_lc
                        if target_unix_args_rel and (server_root / target_unix_args_rel).is_file():
                            existing_lc["java_executable"] = existing_lc.get(
                                "java_executable", "java"
                            )
                            existing_lc["startup_command"] = [
                                "java",
                                "@user_jvm_args.txt",
                                f"@{target_unix_args_rel}",
                                "nogui",
                            ]
                            existing_lc.setdefault("startup_jar", "server.jar")
                            existing_lc.setdefault("jvm_flags", [])
                            existing_lc.setdefault("environment", {})
                            existing_lc.setdefault("working_directory", "")
                            writable_srv.launch_config_json = json.dumps(existing_lc)
                        elif current_plan.loader_id not in ("forge", "neoforge", "quilt") and (
                            existing_lc or (server_root / "server.jar").is_file()
                        ):
                            if (server_root / "server.jar").is_file():
                                writable_srv.startup_jar = "server.jar"
                                if existing_lc:
                                    existing_lc["startup_jar"] = "server.jar"
                            if existing_lc:
                                existing_lc.pop("startup_command", None)
                                writable_srv.launch_config_json = json.dumps(existing_lc)
                        elif loader_or_mc_changed and existing_lc:
                            # Avoid booting a stale wrong-version unix_args.txt
                            existing_lc["startup_command"] = None
                            writable_srv.launch_config_json = json.dumps(existing_lc)
                    await session.commit()

                await reconcile_server_plugins(
                    server_id, event_bus=event_bus, modrinth_client=upgrade_service._modrinth_client
                )
            if is_working_branch_install:
                await _advance("FINALIZE")

            update_fields: dict[str, Any] = {
                "target_lec_key": effective_lec_key,
                "confirmed_at": _utcnow(),
                "error_code": None,
                "error_message": None,
            }
            if is_working_branch_install:
                update_fields["upgrade_branch"] = target_branch
            else:
                update_fields["target_main_sha"] = commit_sha
            if (
                body.excluded_paths
                or dropped_client_jars
                or rescued_deps
                or sanitized_plan_mutated
                or pack_icon is not None
            ):
                update_fields["plan_json"] = _staged_modpack_plan_dict(
                    current_plan, modrinth_icon_url
                )
            await upgrade_service._upgrade_repo.update_status(
                body.staged_pack_id,
                "confirmed",
                **update_fields,
            )
            await upgrade_service.supersede_draft_upgrades(
                server_id,
                exclude_upgrade_id=body.staged_pack_id,
                reason="operator discarded upgrade plan (superseded by modpack install)",
            )
            await asyncio.to_thread(shutil.rmtree, staged_dir, ignore_errors=True)
            await _emit_log(
                f"Modpack installation complete ({len(lockfile.files)} files, "
                f"{len(lockfile.base_overrides)} overrides)."
            )
            await op_service.complete_step(op.id, current_step)
            await op_service.complete_operation(op.id)

            await event_bus.publish(
                ModpackInstalledEvent(
                    server_id=server_id,
                    upgrade_id=body.staged_pack_id,
                    source=current_plan.source,
                    project_id=current_plan.project_id,
                    version_id=current_plan.version_id,
                    version_label=current_plan.version_label,
                    mc_version=current_plan.mc_version,
                    loader_id=current_plan.loader_id,
                    loader_version=current_plan.loader_version,
                    file_count=len(lockfile.files),
                    operation_id=op.id,
                    actor_type="user",
                    actor_id=actor_id,
                )
            )
            return ModpackInstallResponse(
                server_id=server_id,
                upgrade_id=body.staged_pack_id,
                status="confirmed",
                mc_version=current_plan.mc_version,
                loader_id=current_plan.loader_id,
                loader_version=current_plan.loader_version,
                lec_key=effective_lec_key,
                files_installed=len(lockfile.files),
                base_overrides_count=len(lockfile.base_overrides),
                commit_sha=commit_sha,
                operation_id=op.id,
            )
        except Exception as exc:
            if not isinstance(exc, ManualDownloadRequiredError):
                with contextlib.suppress(Exception):
                    await upgrade_service._upgrade_repo.update_status(
                        body.staged_pack_id,
                        "failed",
                        error_code=str(getattr(exc, "code", "INTERNAL_ERROR"))[:64],
                        error_message=str(exc)[:500],
                    )
            raise

    return await _run_upgrade_worker(
        op_service,
        op,
        _run_install,
        ModpackInstallResponse(
            server_id=server_id,
            upgrade_id=body.staged_pack_id,
            status="installing",
            mc_version=plan.mc_version,
            loader_id=plan.loader_id,
            loader_version=plan.loader_version,
            operation_id=op.id,
        ),
        async_mode=body.async_mode,
        response=response,
    )


# ── 1-Click Safe Upgrade endpoints ──────────────────────────────────────────


@server_p55_router.get("/upgrades", response_model=ServerUpgradeListResponse)
async def list_server_upgrades(
    server_id: str,
    upgrade_service: Annotated[ModpackUpgradeService, Depends(get_modpack_upgrade_service)],
    _current_user: Annotated[dict, Depends(require_server_permission("server.{id}.view"))],
) -> ServerUpgradeListResponse:
    async with database.session_factory() as session:
        await _load_server(session, server_id)

    rows = await upgrade_service._upgrade_repo.list_for_server(server_id)
    items = [_upgrade_to_response(r) for r in rows]
    upgrade_items = [i for i in items if i.kind != "modpack_install"]
    pinned_item = next(
        (i for i in upgrade_items if i.status == "active_pinned"),
        None,
    )
    active_item = pinned_item or next(
        (i for i in upgrade_items if i.status not in _TERMINAL_UPGRADE_STATUSES),
        None,
    )
    return ServerUpgradeListResponse(
        server_id=server_id,
        items=items,
        active_upgrade=active_item,
        banner_active=pinned_item is not None,
        reminder_72h_overdue=bool(pinned_item and pinned_item.reminder_72h_overdue),
    )


@server_p55_router.get("/upgrades/{upgrade_id}", response_model=ServerUpgradeResponse)
async def get_server_upgrade(
    server_id: str,
    upgrade_id: str,
    upgrade_service: Annotated[ModpackUpgradeService, Depends(get_modpack_upgrade_service)],
    _current_user: Annotated[dict, Depends(require_server_permission("server.{id}.view"))],
) -> ServerUpgradeResponse:
    async with database.session_factory() as session:
        await _load_server(session, server_id)
    row = await upgrade_service._upgrade_repo.get(upgrade_id)
    if row is None or str(row.server_id) != server_id:
        raise NotFoundError(f"Server upgrade '{upgrade_id}' not found")
    return _upgrade_to_response(row)


@server_p55_router.post("/upgrades/plan", response_model=ServerUpgradeResponse, status_code=201)
async def plan_server_upgrade(
    server_id: str,
    body: PlanUpgradeRequest,
    event_bus: Annotated[EventBus, Depends(get_event_bus)],
    upgrade_service: Annotated[ModpackUpgradeService, Depends(get_modpack_upgrade_service)],
    current_user: Annotated[dict, Depends(require_server_permission("server.{id}.write"))],
) -> ServerUpgradeResponse:
    _require_posix(
        "Change Version upgrade planning requires a POSIX host (Linux/macOS); "
        "native Windows support is planned for v0.1.2."
    )
    settings = AppSettings()
    layout = ensure_host_state_layout(settings)
    async with database.session_factory() as session:
        srv = cast(Any, await _load_server(session, server_id))
        extra_hosts = _server_allowlist(srv)
        server_mode = str(getattr(srv, "mode", "simple") or "simple").lower()
        server_root: str | None = str(srv.root_path) if srv.root_path else None

    target_install_plan: InstallPlan | None = None
    if body.staged_pack_id is not None:
        staged_row = cast(Any, await upgrade_service._upgrade_repo.get(body.staged_pack_id))
        if staged_row is None or str(staged_row.server_id) != server_id or not staged_row.plan_json:
            raise NotFoundError(
                f"Staged modpack '{body.staged_pack_id}' not found for server '{server_id}'"
            )
        target_install_plan = _install_plan_from_dict(cast(dict[str, Any], staged_row.plan_json))

    row, matrix = await upgrade_service.plan_upgrade(
        server_id,
        target_mc=body.target_mc,
        target_loader=LoaderRef(id=body.target_loader_id, version=body.target_loader_version),
        mode=server_mode,
        branch=body.branch,
        server_root=server_root,
        target_install_plan=target_install_plan,
        target_lec_key=body.target_lec_key,
        excluded_paths=body.excluded_paths,
        keep_paths=body.keep_paths,
        extra_allowed_hosts=extra_hosts,
        version_types=body.version_types,
    )
    row_any = cast(Any, row)

    if body.staged_pack_id is not None:
        src_overrides = _staged_pack_dir(layout, server_id, body.staged_pack_id) / "overrides"
        if src_overrides.is_dir():
            dst_overrides = _staged_upgrade_overrides_dir(layout, server_id, str(row_any.id))
            await asyncio.to_thread(
                dst_overrides.parent.mkdir, parents=True, exist_ok=True, mode=0o700
            )
            await asyncio.to_thread(
                shutil.copytree, src_overrides, dst_overrides, dirs_exist_ok=True
            )

    await event_bus.publish(
        UpgradePlannedEvent(
            server_id=server_id,
            upgrade_id=str(row_any.id),
            source_mc=str(row_any.source_mc) if row_any.source_mc else None,
            target_mc=str(row_any.target_mc),
            target_loader_id=str(row_any.target_loader_id),
            target_loader_version=str(row_any.target_loader_version),
            status=str(row_any.status),
            blockers_count=len(matrix.blockers),
            warnings_count=len(matrix.warnings),
            actor_type="user",
            actor_id=_actor_id_from_user(current_user),
        )
    )
    return _upgrade_to_response(row_any)


@server_p55_router.post(
    "/upgrades/{upgrade_id}/manual-upload",
    response_model=ServerUpgradeResponse,
)
async def resolve_upgrade_manual_upload(
    server_id: str,
    upgrade_id: str,
    event_bus: Annotated[EventBus, Depends(get_event_bus)],
    upgrade_service: Annotated[ModpackUpgradeService, Depends(get_modpack_upgrade_service)],
    current_user: Annotated[dict, Depends(require_server_permission("server.{id}.write"))],
    file: Annotated[UploadFile, File(...)],
    file_id: Annotated[int | None, Form()] = None,
    path: Annotated[str | None, Form()] = None,
) -> ServerUpgradeResponse:
    _require_posix(
        "Manual upload resolution requires a POSIX host (Linux/macOS); "
        "native Windows support is planned for v0.1.2."
    )
    async with database.session_factory() as session:
        srv = cast(Any, await _load_server(session, server_id))
        extra_hosts = _server_allowlist(srv)
        server_root: str | None = str(srv.root_path) if srv.root_path else None

    row = cast(Any, await upgrade_service._upgrade_repo.get(upgrade_id))
    if row is None or str(row.server_id) != server_id:
        raise NotFoundError(f"Server upgrade '{upgrade_id}' not found")

    if row.status not in {"awaiting_manual_uploads", "blocked", "planned"}:
        raise ConflictError("Upgrade does not accept manual uploads in its current state")
    chunks: list[bytes] = []
    total = 0
    while chunk := await file.read(_UPLOAD_CHUNK_BYTES):
        total += len(chunk)
        if total > _MAX_MANUAL_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="Manual upload exceeds 512 MB limit")
        chunks.append(chunk)
    payload = b"".join(chunks)

    if str(row.kind) == "modpack_install":
        if not row.plan_json:
            raise ValidationError("Staged modpack has no install plan", field="plan_json")
        plan = _install_plan_from_dict(cast(dict[str, Any], row.plan_json))
        updated_plan, _verified = await resolve_manual_download_upload(
            plan,
            file_id=file_id,
            path=path,
            data=payload,
            cas=upgrade_service._cas,
            modrinth_client=upgrade_service._modrinth_client,
        )
        new_status = (
            "awaiting_manual_uploads" if updated_plan.has_unresolved_blockers else "planned"
        )
        updated_row = await upgrade_service._upgrade_repo.update_status(
            upgrade_id,
            new_status,
            plan_json=_staged_modpack_plan_dict(
                updated_plan, row.plan_json.get("modrinth_icon_url")
            ),
            manual_blockers_json=[
                cast(dict[str, Any], b.to_dict()) for b in updated_plan.manual_blockers
            ],
        )
        remaining = sum(1 for b in updated_plan.manual_blockers if not b.resolved)
    else:
        updated_row = await upgrade_service.resolve_manual_upload(
            upgrade_id,
            file_id=file_id,
            path=path,
            data=payload,
            server_root=server_root,
            extra_allowed_hosts=extra_hosts,
        )
        blockers = updated_row.manual_blockers_json or []
        remaining = sum(1 for b in blockers if not b.get("resolved", False))

    await event_bus.publish(
        UpgradeManualBlockerResolvedEvent(
            server_id=server_id,
            upgrade_id=upgrade_id,
            path=path,
            file_id=file_id,
            status=str(updated_row.status),
            remaining_blockers=remaining,
            actor_type="user",
            actor_id=_actor_id_from_user(current_user),
        )
    )
    return _upgrade_to_response(updated_row)


@server_p55_router.post(
    "/upgrades/{upgrade_id}/prepare-test",
    response_model=PrepareUpgradeTestResponse,
)
async def prepare_upgrade_test(
    server_id: str,
    upgrade_id: str,
    response: Response,
    event_bus: Annotated[EventBus, Depends(get_event_bus)],
    upgrade_service: Annotated[ModpackUpgradeService, Depends(get_modpack_upgrade_service)],
    current_user: Annotated[dict, Depends(require_server_permission("server.{id}.write"))],
    body: PrepareUpgradeTestRequest | None = None,
) -> PrepareUpgradeTestResponse:
    _require_posix(
        "Upgrade branch testing requires a POSIX host (Linux/macOS); "
        "native Windows support is planned for v0.1.2."
    )
    req = body or PrepareUpgradeTestRequest()
    settings = AppSettings()
    layout = ensure_host_state_layout(settings)
    async with database.session_factory() as session:
        srv = cast(Any, await _load_server(session, server_id))
        extra_hosts = _server_allowlist(srv)
        server_mode = str(getattr(srv, "mode", "simple") or "simple").lower()
        raw_root: str | None = str(srv.root_path) if srv.root_path else None
        srv_mc_version = str(getattr(srv, "minecraft_version", "") or "")
        srv_max_branch_runs = srv.max_concurrent_branch_runs
        start_kwargs: dict[str, Any] = {
            "server_provider": srv.provider,
            "allow_public_test_join": req.allow_public_test_join,
            "requested_memory_mb": req.requested_memory_mb or srv.memory_max_mb,
            "requested_cpu_cores": req.requested_cpu_cores or (srv.cpu_cores or None),
            "max_concurrent_branch_runs": srv.max_concurrent_branch_runs,
            "jvm_args": str(srv.java_args or ""),
            "startup_jar": str(srv.startup_jar or "server.jar"),
            "check_os_ports": req.check_os_ports,
        }

    if server_mode != "advanced":
        raise ServerModeVersioningDisabledError(
            f"Upgrade branch testing requires Advanced mode "
            f"(server '{server_id}' is '{server_mode}')"
        )
    if not raw_root:
        raise ValidationError("Server root path is not configured", field="root_path")
    server_root = Path(os.path.abspath(raw_root))

    row = cast(Any, await upgrade_service._upgrade_repo.get(upgrade_id))
    if row is None or str(row.server_id) != server_id:
        raise NotFoundError(f"Server upgrade '{upgrade_id}' not found")

    _assert_upgrade_can_apply(row)

    if req.start_test:
        await _assert_test_branch_capacity(
            upgrade_service._branch_runtime_service,
            server_id,
            server_root,
            max_concurrent_branch_runs=srv_max_branch_runs,
            exclude_branch=str(row.upgrade_branch) if row.upgrade_branch else None,
        )

    if req.force_upgrade_world:
        source_mc_for_check = str(row.source_mc or srv_mc_version or "")
        target_mc_for_check = str(row.target_mc or "")
        if not is_forward_mc_upgrade(source_mc_for_check, target_mc_for_check):
            raise ValidationError(
                "World chunk verification (--forceUpgrade) is only supported "
                "for forward Minecraft version upgrades.",
                field="force_upgrade_world",
            )

    from app.modules.versioning.infrastructure.branch_runtime_service import (
        DEFAULT_FORCE_UPGRADE_TIMEOUT_SECONDS,
    )

    if req.force_upgrade_world:
        requested_force_timeout = (
            req.force_upgrade_timeout_seconds or DEFAULT_FORCE_UPGRADE_TIMEOUT_SECONDS
        )
        op_timeout = req.timeout_seconds or min(
            7200, max(_UPGRADE_TIMEOUT_SECONDS, requested_force_timeout + 300)
        )
        bounded_force_timeout = min(requested_force_timeout, op_timeout)
        start_kwargs["force_upgrade_world"] = True
        start_kwargs["force_upgrade_timeout_seconds"] = bounded_force_timeout
    else:
        op_timeout = req.timeout_seconds or _UPGRADE_TIMEOUT_SECONDS

    actor_id = _actor_id_from_user(current_user)
    op_service = get_operation_service(event_bus)
    op_meta: dict[str, Any] = {"upgrade_id": upgrade_id}
    if req.force_upgrade_world:
        op_meta["force_upgrade_world"] = True
    op = await op_service.create_operation(
        type=OperationType.PREPARE_UPGRADE_TEST.value,
        target_id=server_id,
        actor_id=actor_id,
        timeout_seconds=op_timeout,
        metadata=op_meta,
        initial_steps=_operation_steps(
            ("PREPARE_AND_DOWNLOAD", "Prepare and download target artifacts"),
            ("STAGE_FILES", "Prepare the upgrade branch"),
            ("START_TEST", "Start the test server"),
        ),
    )

    async def _run_prepare() -> PrepareUpgradeTestResponse:
        current_step = "PREPARE_AND_DOWNLOAD"
        await op_service.start_step(op.id, current_step)

        async def _stage(_: str) -> None:
            nonlocal current_step
            await _operation_checkpoint(op_service, op.id)
            if current_step == "PREPARE_AND_DOWNLOAD":
                await op_service.complete_step(op.id, current_step)
                current_step = "STAGE_FILES"
                await op_service.start_step(op.id, current_step)

        async def _log(line: str) -> None:
            await op_service.emit_log(op.id, line, step_id=current_step)

        async def _progress(progress: float, context: dict[str, Any]) -> None:
            if current_step == "PREPARE_AND_DOWNLOAD":
                await op_service.record_step_progress(op.id, current_step, progress, context)

        target_overrides: dict[str, bytes] = {}
        if row.plan_json:
            plan = _install_plan_from_dict(cast(dict[str, Any], row.plan_json))
            overrides_dir = _staged_upgrade_overrides_dir(layout, server_id, upgrade_id)
            target_overrides = await asyncio.to_thread(
                _read_override_blobs_from_dir, overrides_dir, plan
            )
        prepared = cast(
            Any,
            await upgrade_service.prepare_advanced_upgrade_branch(
                upgrade_id,
                server_root=server_root,
                target_overrides=target_overrides,
                resolved_conflicts={
                    k: v.encode("utf-8") for k, v in req.resolved_conflicts.items()
                },
                extra_allowed_hosts=extra_hosts,
                target_slug=req.target_slug,
                on_stage=_stage,
                on_log=_log,
                on_progress=_progress,
            ),
        )
        await _stage("STAGE_FILES")
        await op_service.complete_step(op.id, current_step)
        branch = str(prepared.upgrade_branch or "")
        await event_bus.publish(
            UpgradeBranchPreparedEvent(
                server_id=server_id,
                upgrade_id=upgrade_id,
                branch_name=branch,
                target_mc=str(prepared.target_mc),
                status=str(prepared.status),
                commit_sha=str(prepared.target_main_sha) if prepared.target_main_sha else None,
                actor_type="user",
                actor_id=actor_id,
            )
        )
        runtime_resp = None
        if req.start_test and str(prepared.status) != "needs_resolution":
            await _operation_checkpoint(op_service, op.id)
            current_step = "START_TEST"
            await op_service.start_step(op.id, "START_TEST")
            if req.force_upgrade_world:
                start_kwargs["on_log"] = _log
            try:
                start_res = await upgrade_service.start_advanced_upgrade_test(
                    upgrade_id, server_root=server_root, start_request_kwargs=start_kwargs
                )
            except Exception as exc:
                if req.force_upgrade_world:
                    with contextlib.suppress(Exception):
                        await op_service.record_step_progress(
                            op.id, "START_TEST", 0.0, {"world_rehearsal": "failed"}
                        )
                        await op_service.emit_log(
                            op.id,
                            f"world_rehearsal=failed: {_user_facing_failure_message(exc)[:400]}",
                            step_id="START_TEST",
                        )
                await upgrade_service._upgrade_repo.update_status(
                    upgrade_id,
                    str(prepared.status),
                    error_code=getattr(exc, "code", "TEST_START_FAILED"),
                    error_message=_user_facing_failure_message(exc)[:500],
                )
                raise
            if req.force_upgrade_world:
                rehearsal_state = getattr(start_res, "world_rehearsal_status", None) or "passed"
                with contextlib.suppress(Exception):
                    await op_service.record_step_progress(
                        op.id, "START_TEST", 1.0, {"world_rehearsal": rehearsal_state}
                    )
                    await op_service.emit_log(
                        op.id,
                        f"world_rehearsal={rehearsal_state}",
                        step_id="START_TEST",
                    )
            prepared = await upgrade_service._upgrade_repo.get(upgrade_id) or prepared
            await event_bus.publish(
                UpgradeTestStartedEvent(
                    server_id=server_id,
                    upgrade_id=upgrade_id,
                    branch_name=branch,
                    runtime_id=start_res.runtime_id,
                    data_template_id=start_res.data_template_id,
                    actor_type="user",
                    actor_id=actor_id,
                )
            )
            if start_res.port_set is None:
                raise InfrastructureError("Port set unavailable for branch runtime")
            port_data = (
                start_res.port_set.to_dict()
                if hasattr(start_res.port_set, "to_dict")
                else dict(cast(Any, start_res.port_set))
            )
            runtime_resp = StartBranchRunResponse(
                runtime_id=start_res.runtime_id,
                server_id=server_id,
                branch_name=branch,
                commit_sha=start_res.commit_sha,
                container_name=start_res.container_name,
                container_id=start_res.container_id,
                port_set=PortSetSchema(**port_data),
                data_template_id=start_res.data_template_id,
                allow_public_test_join=start_res.allow_public_test_join,
                uncommitted_changes_warning=start_res.uncommitted_changes_warning,
                memory_max_mb=start_res.memory_max_mb,
                cpu_cores=start_res.cpu_cores,
            )
            await op_service.complete_step(op.id, "START_TEST")
        else:
            await op_service.skip_step(op.id, "START_TEST", message="No test server was started.")
        await op_service.complete_operation(op.id)
        return PrepareUpgradeTestResponse(
            upgrade=_upgrade_to_response(prepared), runtime=runtime_resp, operation_id=op.id
        )

    return await _run_upgrade_worker(
        op_service,
        op,
        _run_prepare,
        PrepareUpgradeTestResponse(upgrade=_upgrade_to_response(row), operation_id=op.id),
        async_mode=req.async_mode,
        response=response,
    )


async def _verify_branch_container_boot(
    *,
    branch_runtime_service: Any,
    container_name: str,
    started_at: datetime,
    boot_timeout_seconds: int,
    export_path: str | None = None,
) -> tuple[bool, str | None, float]:
    """Verify isolated branch container stdout readiness via ``poll_boot_signals``."""
    docker_runner = getattr(branch_runtime_service, "docker_runner", None)
    if docker_runner is None or not container_name:
        return True, None, 0.0

    async def _liveness_check() -> bool:
        rc, out = await docker_runner(["inspect", "-f", "{{.State.Running}}", container_name])
        return rc == 0 and str(out).strip().lower() == "true"

    async def _get_logs_since(since: datetime) -> str:
        since_iso = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        rc, out = await docker_runner(["logs", "--since", since_iso, container_name])
        return str(out or "") if rc == 0 else ""

    crash_dir = Path(export_path) / "crash-reports" if export_path else None
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    res = await poll_boot_signals(
        timeout=float(boot_timeout_seconds),
        poll_interval=0.5,
        container_name=None,
        liveness_check=_liveness_check,
        crash_dir=crash_dir,
        log_path=None,
        log_since=started_at,
        get_logs_since=_get_logs_since,
        use_strict_done_regex=True,
        strict_stdout_only=True,
    )
    elapsed = loop.time() - t0
    if res.passed:
        return True, None, elapsed
    return (
        False,
        res.failure_reason or "Branch container failed to reach ready state",
        elapsed,
    )


@server_p55_router.post(
    "/upgrades/{upgrade_id}/apply",
    response_model=ServerUpgradeResponse,
)
async def apply_server_upgrade(
    server_id: str,
    upgrade_id: str,
    response: Response,
    event_bus: Annotated[EventBus, Depends(get_event_bus)],
    upgrade_service: Annotated[ModpackUpgradeService, Depends(get_modpack_upgrade_service)],
    refresh_factory: Annotated[
        Callable[[str], Awaitable[LiveRefreshService]],
        Depends(get_upgrade_refresh_service_factory),
    ],
    health_gate_factory: Annotated[
        _UpgradeHealthGateFactory,
        Depends(get_upgrade_health_gate_factory),
    ],
    current_user: Annotated[dict, Depends(require_server_permission("server.{id}.write"))],
    body: ApplyUpgradeRequest | None = None,
) -> ServerUpgradeResponse:
    _require_posix(
        "Applying server upgrades requires a POSIX host (Linux/macOS); "
        "native Windows support is planned for v0.1.2."
    )
    req = body or ApplyUpgradeRequest()
    settings = AppSettings()
    layout = ensure_host_state_layout(settings)
    async with database.session_factory() as session:
        server = await _load_server(session, server_id)
        srv = cast(Any, server)
        extra_hosts = _server_allowlist(server)
        server_mode = str(getattr(srv, "mode", "simple") or "simple").lower()
        raw_root: str | None = str(srv.root_path) if srv.root_path else None
        server_provider = srv.provider
        memory_max_mb = srv.memory_max_mb
        cpu_cores = srv.cpu_cores
        max_branch_runs = srv.max_concurrent_branch_runs
        jvm_args = str(srv.java_args or "")
        startup_jar = str(srv.startup_jar or "server.jar")
        orig_mc = str(getattr(srv, "minecraft_version", "") or "")
        orig_loader = str(getattr(srv, "server_type", "") or "")

    if not raw_root:
        raise ValidationError("Server root path is not configured", field="root_path")
    server_root = Path(os.path.abspath(raw_root))

    row = cast(Any, await upgrade_service._upgrade_repo.get(upgrade_id))
    if row is None or str(row.server_id) != server_id:
        raise NotFoundError(f"Server upgrade '{upgrade_id}' not found")
    _assert_upgrade_can_apply(row)
    branch_policy = extract_upgrade_branch_policy(row.matrix_json)
    targets_main = bool(branch_policy["targets_main"])
    in_place_branch_upgrade = bool(branch_policy["in_place"])

    if targets_main:
        segment = validate_server_segment(server_id)
        await asyncio.to_thread(
            check_worktree_locks,
            server_root,
            repo_git_dir=layout.repo_dir(segment) / "repo.git",
        )

    actor_id = _actor_id_from_user(current_user)
    op_service = get_operation_service(event_bus)
    is_branch_scoped_upgrade = server_mode == "advanced" and not targets_main
    download_stage = ("PREPARE_AND_DOWNLOAD", "Download target server core, loader & addons")
    if is_branch_scoped_upgrade:
        upgrade_steps = _operation_steps(
            download_stage,
            ("STAGE_FILES", "Update branch lockfile and configs"),
            ("HEALTH_GATE", "Verify the isolated test server"),
            ("FINALIZE", "Finalize branch version change"),
        )
    else:
        upgrade_steps = _operation_steps(
            download_stage,
            ("BACKUP_AND_MERGE", "Back up the server and merge changes"),
            ("STAGE_FILES", "Stage server core, plugins & configs"),
            ("SWAP_LIVE_TREE", "Swap live files"),
            ("HEALTH_GATE", "Verify server health"),
            ("FINALIZE", "Finalize version change"),
        )
    boot_timeout_val = effective_startup_timeout(getattr(server, "startup_timeout_seconds", None))
    effective_run_health_gate = bool(req.run_health_gate)
    op_metadata: dict[str, Any] = {
        "upgrade_id": upgrade_id,
        "mode": server_mode,
        "source_mc": str(row.source_mc or orig_mc),
        "target_mc": str(row.target_mc),
        "target_loader": str(row.target_loader_id),
        "targets_main": targets_main,
        "in_place": in_place_branch_upgrade,
        "source_branch": str(branch_policy["source_branch"]),
        "branch": str(row.upgrade_branch or branch_policy["source_branch"]),
        "run_health_gate": effective_run_health_gate,
    }
    op = await op_service.create_operation(
        type=OperationType.SERVER_UPGRADE.value,
        target_type="server",
        target_id=server_id,
        actor_id=actor_id,
        timeout_seconds=max(
            req.timeout_seconds or _UPGRADE_TIMEOUT_SECONDS, boot_timeout_val + 300
        ),
        metadata=op_metadata,
        initial_steps=upgrade_steps,
    )

    async def _set_server_runtime_identity(mc_ver: str, loader_id: str) -> None:
        async with database.session_factory() as session:
            srv_obj = await _load_server(session, server_id)
            writable_srv = cast(Any, srv_obj)
            writable_srv.minecraft_version = mc_ver
            writable_srv.server_type = loader_id
            srv_root_raw = getattr(writable_srv, "root_path", None)
            if (
                loader_id not in ("forge", "neoforge", "quilt")
                and srv_root_raw
                and (Path(str(srv_root_raw)) / "server.jar").is_file()
            ):
                writable_srv.startup_jar = "server.jar"
                raw_lc = getattr(writable_srv, "launch_config_json", None)
                if isinstance(raw_lc, str) and raw_lc.strip():
                    with contextlib.suppress(ValueError, TypeError):
                        parsed_lc = json.loads(raw_lc)
                        if isinstance(parsed_lc, dict):
                            parsed_lc["startup_jar"] = "server.jar"
                            parsed_lc.pop("startup_command", None)
                            writable_srv.launch_config_json = json.dumps(parsed_lc)
            await session.commit()

    stage_log_messages: dict[str, str] = {
        "BACKUP_AND_MERGE": "Preparing backup and merging version changes...",
        "STAGE_FILES": "Staging server core, plugins & configs...",
        "SWAP_LIVE_TREE": "Swapping live directory atomically...",
        "HEALTH_GATE": (
            "Booting container — Boot Check "
            "(1/5 Startup, 2/5 Local SLP, 3/5 RCON, 4/5 World NBT, 5/5 Public Network)..."
        ),
        "FINALIZE": "Finalizing version change...",
    }

    async def _run_apply() -> ServerUpgradeResponse:
        current_step_id = "PREPARE_AND_DOWNLOAD"
        identity_updated = False
        test_branch: str | None = None
        health_gate: UpgradeHealthGateEvaluator | None = None
        latest = await upgrade_service._upgrade_repo.get(upgrade_id)
        if latest is None:
            raise NotFoundError(f"Server upgrade '{upgrade_id}' no longer exists")
        _assert_upgrade_can_apply(latest)
        original_status = str(latest.status)
        await upgrade_service._upgrade_repo.update_status(
            upgrade_id, "applying", operation_id=op.id
        )
        await op_service.start_step(op.id, current_step_id)

        async def _emit_log(message: str, *, level: str = "info") -> None:
            with contextlib.suppress(Exception):
                await op_service.emit_log(op.id, message, level=level, step_id=current_step_id)

        async def _record_prepare_progress(progress: float, context: dict[str, Any]) -> None:
            if current_step_id != "PREPARE_AND_DOWNLOAD":
                return
            await _operation_checkpoint(op_service, op.id)
            with contextlib.suppress(Exception):
                await op_service.record_step_progress(
                    op.id, "PREPARE_AND_DOWNLOAD", progress, context
                )

        async def _record_backup_progress(progress: float, context: dict[str, Any]) -> None:
            if current_step_id == "BACKUP_AND_MERGE":
                await op_service.record_step_progress(op.id, current_step_id, progress, context)

        async def _record_health_checks(checks: list[dict[str, Any]], progress: float) -> None:
            if current_step_id != "HEALTH_GATE":
                return
            with contextlib.suppress(Exception):
                await op_service.record_step_progress(
                    op.id, "HEALTH_GATE", progress, {"checks": checks}
                )

        async def _advance_stage(
            next_step_id: str, *, skipped_health_checks: list[dict[str, Any]] | None = None
        ) -> None:
            nonlocal current_step_id, identity_updated
            await _operation_checkpoint(op_service, op.id)
            if next_step_id == current_step_id:
                return
            if current_step_id == "HEALTH_GATE":
                result = getattr(health_gate, "last_result", None)
                if result is not None and result.warnings:
                    await op_service.record_step_progress(
                        op.id,
                        current_step_id,
                        1.0,
                        {"checks": list(result.checks), "warnings": list(result.warnings)},
                    )
            await op_service.complete_step(op.id, current_step_id)
            if next_step_id == "FINALIZE" and current_step_id != "HEALTH_GATE":
                await op_service.skip_step(
                    op.id,
                    "HEALTH_GATE",
                    message=(
                        "Skipped by operator"
                        if not effective_run_health_gate
                        else "Boot Check not run."
                    ),
                    context={"checks": skipped_health_checks} if skipped_health_checks else None,
                )
            current_step_id = next_step_id
            await op_service.start_step(op.id, next_step_id)
            if (
                next_step_id in ("HEALTH_GATE", "FINALIZE")
                and not identity_updated
                and targets_main
            ):
                # Reflect target MC/loader right before Boot Check boot so Docker
                # selects the exact target Java runtime (e.g. Java 21 or Java 25).
                await _set_server_runtime_identity(str(row.target_mc), str(row.target_loader_id))
                identity_updated = True
            stage_msg = stage_log_messages.get(next_step_id)
            if stage_msg:
                await _emit_log(stage_msg)

        async def _complete_with_conflicts() -> None:
            await op_service.complete_step(op.id, current_step_id)
            sequence = next(
                step["sequence"] for step in upgrade_steps if step["step_id"] == current_step_id
            )
            for step in upgrade_steps[sequence:]:
                await op_service.skip_step(
                    op.id, step["step_id"], message="Waiting for conflict resolution."
                )
            await op_service.complete_operation(op.id)

        try:
            target_label = f"{str(row.target_loader_id).capitalize()} {row.target_mc}"
            if (
                orig_mc == str(row.target_mc)
                and orig_loader.lower() == str(row.target_loader_id).lower()
            ):
                await _emit_log(
                    f"Re-applying {target_label} ({server_mode} mode) "
                    "— preparing backup & artifacts..."
                )
            else:
                await _emit_log(
                    f"Starting upgrade from {orig_loader or 'server'} {orig_mc or 'unknown'} "
                    f"to {target_label} ({server_mode} mode)..."
                )

            target_overrides: dict[str, bytes] = {}
            if row.plan_json:
                plan = _install_plan_from_dict(cast(dict[str, Any], row.plan_json))
                overrides_dir = _staged_upgrade_overrides_dir(layout, server_id, upgrade_id)
                target_overrides = await asyncio.to_thread(
                    _read_override_blobs_from_dir, overrides_dir, plan
                )

            async with database.session_factory() as session:
                refreshed_server = await _load_server(session, server_id)

            refresh_service = await refresh_factory(server_id)
            if effective_run_health_gate:
                health_gate = health_gate_factory(
                    row,
                    refreshed_server,
                    verify_public_network=req.verify_public_network,
                    on_check=_record_health_checks,
                    on_log=_emit_log,
                )
            resolved_bytes = {k: v.encode("utf-8") for k, v in req.resolved_conflicts.items()}

            if server_mode == "advanced" and not targets_main:
                branch_label = str(row.upgrade_branch or branch_policy["source_branch"])
                branch_head_before: str | None = None
                if in_place_branch_upgrade:
                    with contextlib.suppress(Exception):
                        pre_br = await asyncio.to_thread(
                            upgrade_service._git_branch_service.get_branch,
                            server_id,
                            server_root,
                            branch_label,
                        )
                        if pre_br is not None:
                            branch_head_before = pre_br.sha
                    await _emit_log(
                        f"Upgrading offline branch '{branch_label}' in-place to {target_label}..."
                    )
                else:
                    await _emit_log(
                        f"Creating isolated upgrade branch off "
                        f"'{branch_policy['source_branch']}' for {target_label}..."
                    )
                prepared_branch = await upgrade_service.prepare_advanced_upgrade_branch(
                    upgrade_id,
                    server_root=server_root,
                    target_overrides=target_overrides,
                    resolved_conflicts=resolved_bytes,
                    extra_allowed_hosts=extra_hosts,
                    on_stage=_advance_stage,
                    on_log=_emit_log,
                    on_progress=_record_prepare_progress,
                )
                prepared_any = cast(Any, prepared_branch)
                target_branch = str(prepared_any.upgrade_branch or branch_policy["source_branch"])
                await event_bus.publish(
                    UpgradeBranchPreparedEvent(
                        server_id=server_id,
                        upgrade_id=upgrade_id,
                        branch_name=target_branch,
                        target_mc=str(prepared_any.target_mc),
                        status=str(prepared_any.status),
                        commit_sha=(
                            str(prepared_any.target_main_sha)
                            if prepared_any.target_main_sha
                            else None
                        ),
                        actor_type="user",
                        actor_id=actor_id,
                    )
                )
                if str(prepared_any.status) == "needs_resolution":
                    await _complete_with_conflicts()
                    return _upgrade_to_response(prepared_any)

                await _advance_stage("STAGE_FILES")
                branch_checks: list[dict[str, Any]] = []
                if not effective_run_health_gate:
                    branch_checks = [
                        {
                            "id": "startup_log",
                            "label": "Container Boot & Ready Signal",
                            "status": "skipped",
                            "detail": "Skipped by user",
                        }
                    ]
                    await _emit_log(f"Branch '{target_branch}' Boot Check skipped by user.")
                elif upgrade_service._branch_runtime_service is not None:
                    await _advance_stage("HEALTH_GATE")
                    branch_checks = [
                        {
                            "id": "startup_log",
                            "label": "Container Boot & Ready Signal",
                            "status": "running",
                            "detail": (
                                f"Starting isolated container for branch '{target_branch}'..."
                            ),
                        }
                    ]
                    with contextlib.suppress(Exception):
                        await op_service.record_step_progress(
                            op.id,
                            "HEALTH_GATE",
                            0.1,
                            {"branch": target_branch, "checks": list(branch_checks)},
                        )
                    boot_started_at = _utcnow()
                    branch_start_kwargs: dict[str, Any] = {
                        "server_provider": server_provider,
                        "allow_public_test_join": False,
                        "requested_memory_mb": memory_max_mb,
                        "requested_cpu_cores": cpu_cores or None,
                        "max_concurrent_branch_runs": max_branch_runs,
                        "jvm_args": jvm_args,
                        "startup_jar": startup_jar,
                        "check_os_ports": True,
                    }
                    test_branch = target_branch
                    start_res = await upgrade_service.start_advanced_upgrade_test(
                        upgrade_id,
                        server_root=server_root,
                        start_request_kwargs=branch_start_kwargs,
                    )
                    await event_bus.publish(
                        UpgradeTestStartedEvent(
                            server_id=server_id,
                            upgrade_id=upgrade_id,
                            branch_name=target_branch,
                            runtime_id=start_res.runtime_id,
                            data_template_id=start_res.data_template_id,
                            actor_type="user",
                            actor_id=actor_id,
                        )
                    )
                    branch_checks[0]["detail"] = (
                        f"Waiting for Done (...)! ready signal on branch '{target_branch}'..."
                    )
                    with contextlib.suppress(Exception):
                        await op_service.record_step_progress(
                            op.id,
                            "HEALTH_GATE",
                            0.4,
                            {"branch": target_branch, "checks": list(branch_checks)},
                        )
                    await _emit_log(
                        f"Booting isolated container '{start_res.container_name}' "
                        f"for branch '{target_branch}'..."
                    )
                    boot_ok, boot_reason, boot_elapsed = await _verify_branch_container_boot(
                        branch_runtime_service=upgrade_service._branch_runtime_service,
                        container_name=start_res.container_name,
                        started_at=boot_started_at,
                        boot_timeout_seconds=boot_timeout_val,
                        export_path=getattr(start_res, "export_path", None),
                    )
                    if not boot_ok:
                        fail_msg = (
                            boot_reason
                            or f"Branch '{target_branch}' container failed readiness checks"
                        )
                        branch_checks[0]["status"] = "failed"
                        branch_checks[0]["detail"] = fail_msg
                        with contextlib.suppress(Exception):
                            await op_service.record_step_progress(
                                op.id,
                                "HEALTH_GATE",
                                1.0,
                                {"branch": target_branch, "checks": list(branch_checks)},
                            )
                        with contextlib.suppress(Exception):
                            await upgrade_service._branch_runtime_service.stop_branch_runtime(
                                server_id, server_root, target_branch
                            )
                        latest_row = await upgrade_service._upgrade_repo.get(upgrade_id)
                        if latest_row is not None:
                            with contextlib.suppress(Exception):
                                await upgrade_service._discard_disposable_template(
                                    server_id, server_root, latest_row
                                )
                        if in_place_branch_upgrade and branch_head_before:
                            with contextlib.suppress(Exception):

                                def _revert_in_place() -> None:
                                    br_now = upgrade_service._git_branch_service.get_branch(
                                        server_id, server_root, target_branch
                                    )
                                    if br_now is not None and br_now.worktree_path is not None:
                                        runner = upgrade_service._git_branch_service.open_runner(
                                            server_id, server_root
                                        )
                                        runner.run(
                                            "reset",
                                            "--hard",
                                            branch_head_before,
                                            cwd=br_now.worktree_path,
                                            check=False,
                                        )

                                await asyncio.to_thread(_revert_in_place)
                        await upgrade_service._cleanup_upgrade_staging_dir(server_id, upgrade_id)
                        enriched_failed = dict(
                            getattr(latest_row, "matrix_json", None)
                            or prepared_any.matrix_json
                            or {}
                        )
                        enriched_failed["health_gate_checks"] = list(branch_checks)
                        failed_updated = cast(
                            Any,
                            await upgrade_service._upgrade_repo.update_status(
                                upgrade_id,
                                "failed",
                                pinned_until_confirm=False,
                                health_gate_passed=False,
                                matrix_json=enriched_failed,
                                error_code="HEALTH_GATE_FAILED",
                                error_message=fail_msg[:512],
                            ),
                        )
                        await _emit_log(
                            f"Branch '{target_branch}' Boot Check failed: {fail_msg}",
                            level="error",
                        )
                        await op_service.fail_step(op.id, "HEALTH_GATE", error=fail_msg[:500])
                        await op_service.fail_operation(
                            op.id,
                            "HEALTH_GATE_FAILED",
                            fail_msg[:500],
                            failed_step_id="HEALTH_GATE",
                        )
                        return _upgrade_to_response(failed_updated)

                    branch_checks[0]["status"] = "passed"
                    branch_checks[0]["detail"] = f"Done in {boot_elapsed:.1f}s"
                    with contextlib.suppress(Exception):
                        await op_service.record_step_progress(
                            op.id,
                            "HEALTH_GATE",
                            1.0,
                            {"branch": target_branch, "checks": list(branch_checks)},
                        )

                await _advance_stage(
                    "FINALIZE",
                    skipped_health_checks=branch_checks if not effective_run_health_gate else None,
                )
                latest_row = await upgrade_service._upgrade_repo.get(upgrade_id)
                if latest_row is not None:
                    with contextlib.suppress(Exception):
                        await upgrade_service._discard_disposable_template(
                            server_id, server_root, latest_row
                        )
                await upgrade_service._cleanup_upgrade_staging_dir(server_id, upgrade_id)
                enriched_ok = dict(
                    getattr(latest_row, "matrix_json", None) or prepared_any.matrix_json or {}
                )
                if branch_checks:
                    enriched_ok["health_gate_checks"] = list(branch_checks)
                if not effective_run_health_gate:
                    enriched_ok["health_gate_skipped"] = True
                else:
                    enriched_ok.pop("health_gate_skipped", None)
                updated = cast(
                    Any,
                    await upgrade_service._upgrade_repo.update_status(
                        upgrade_id,
                        "confirmed",
                        confirmed_at=_utcnow(),
                        pinned_until_confirm=False,
                        health_gate_passed=bool(
                            branch_checks and branch_checks[0]["status"] == "passed"
                        ),
                        matrix_json=enriched_ok,
                        error_code=None,
                        error_message=None,
                    ),
                )
                await _emit_log(
                    f"Branch '{updated.upgrade_branch}' upgraded to {target_label} "
                    "(main untouched)."
                )
                await op_service.complete_step(op.id, current_step_id)
                await op_service.complete_operation(op.id)
                return _upgrade_to_response(updated)

            if server_mode == "advanced":
                if (
                    not latest.upgrade_branch
                    or original_status == "needs_resolution"
                    or resolved_bytes
                ):
                    await _emit_log("Preparing isolated upgrade branch...")
                    prepared = await upgrade_service.prepare_advanced_upgrade_branch(
                        upgrade_id,
                        server_root=server_root,
                        target_overrides=target_overrides,
                        resolved_conflicts=resolved_bytes,
                        extra_allowed_hosts=extra_hosts,
                        on_stage=_advance_stage,
                        on_log=_emit_log,
                        on_progress=_record_prepare_progress,
                    )
                    if str(prepared.status) == "needs_resolution":
                        await _complete_with_conflicts()
                        return _upgrade_to_response(prepared)
                res = await upgrade_service.apply_advanced_upgrade_to_live(
                    upgrade_id,
                    server_root=server_root,
                    refresh_service=refresh_service,
                    health_gate=health_gate,
                    run_health_gate=effective_run_health_gate,
                    on_stage=_advance_stage,
                    on_log=_emit_log,
                    on_backup_progress=_record_backup_progress,
                )
            else:
                from app.modules.versioning.infrastructure.runtime_adapters import (
                    _read_panel_properties,
                )

                live_panel_props = await asyncio.to_thread(_read_panel_properties, server_root)
                res = await upgrade_service.execute_simple_upgrade(
                    upgrade_id,
                    server_root=server_root,
                    refresh_service=refresh_service,
                    health_gate=health_gate,
                    run_health_gate=effective_run_health_gate,
                    panel_properties=live_panel_props,
                    target_overrides=target_overrides,
                    resolved_conflicts=resolved_bytes,
                    extra_allowed_hosts=extra_hosts,
                    jvm_args=jvm_args,
                    on_stage=_advance_stage,
                    on_log=_emit_log,
                    on_progress=_record_prepare_progress,
                    on_backup_progress=_record_backup_progress,
                )

            updated = await upgrade_service._upgrade_repo.get(upgrade_id)
            if updated is None:
                raise NotFoundError(f"Server upgrade '{upgrade_id}' not found")

            # Persist structured 5-check proof & any non-fatal network warnings on the
            # upgrade's matrix_json so UpgradePinnedBanner & modal render them cleanly.
            last_gate_res = (
                getattr(health_gate, "last_result", None) if health_gate is not None else None
            )
            if last_gate_res is not None and (
                getattr(last_gate_res, "checks", None) or getattr(last_gate_res, "warnings", None)
            ):
                with contextlib.suppress(Exception):
                    enriched_matrix = dict(updated.matrix_json or {})
                    enriched_matrix["health_gate_checks"] = list(last_gate_res.checks)
                    enriched_matrix["health_gate_warnings"] = list(last_gate_res.warnings)
                    updated = await upgrade_service._upgrade_repo.update_status(
                        upgrade_id,
                        str(updated.status),
                        matrix_json=enriched_matrix,
                    )

            if res.rolled_back:
                if identity_updated:
                    await _set_server_runtime_identity(orig_mc, orig_loader)
                    identity_updated = False
                fail_msg = str(
                    getattr(updated, "error_message", None)
                    or res.health.reason
                    or "Boot Check failed and server rolled back safely"
                )
                await _emit_log(f"Upgrade rolled back: {fail_msg}", level="error")
                await event_bus.publish(
                    UpgradeRolledBackEvent(
                        server_id=server_id,
                        upgrade_id=upgrade_id,
                        target_mc=str(updated.target_mc),
                        journal_id=res.journal.journal_id,
                        reason=fail_msg,
                        automatic=True,
                        actor_type="system",
                        actor_id=actor_id,
                    )
                )
                await op_service.fail_step(op.id, current_step_id, error=fail_msg[:500])
                await op_service.fail_operation(
                    op.id,
                    "UPGRADE_ROLLED_BACK",
                    fail_msg[:500],
                    failed_step_id=current_step_id,
                )
                return _upgrade_to_response(updated)

            if not identity_updated:
                await _set_server_runtime_identity(
                    str(updated.target_mc), str(updated.target_loader_id)
                )
                identity_updated = True

            await _emit_log(
                f"Upgrade to {target_label} verified and active (rollback snapshot pinned)."
            )
            await event_bus.publish(
                UpgradeAppliedEvent(
                    server_id=server_id,
                    upgrade_id=upgrade_id,
                    mode=str(updated.mode),
                    target_mc=str(updated.target_mc),
                    target_loader_id=str(updated.target_loader_id),
                    target_loader_version=str(updated.target_loader_version),
                    journal_id=res.journal.journal_id,
                    pre_upgrade_backup_id=res.pre_upgrade_backup_id,
                    class_c_snapshot_id=res.class_c_snapshot_id,
                    actor_type="user",
                    actor_id=actor_id,
                )
            )

            await op_service.complete_step(op.id, current_step_id)
            await op_service.complete_operation(op.id)
            return _upgrade_to_response(updated)
        except asyncio.CancelledError:
            op_state = await op_service.get_operation(op.id)
            latest = await upgrade_service._upgrade_repo.get(upgrade_id)
            if (
                targets_main
                and latest is not None
                and str(latest.status) in ("active_pinned", "confirmed")
                and latest.operation_id == op.id
                and op_state.status != OperationStatus.COMPLETED
            ):
                try:
                    await upgrade_service.emergency_rollback_upgrade(
                        upgrade_id,
                        refresh_service=await refresh_factory(server_id),
                        reason="Upgrade interrupted before finalization",
                    )
                except Exception:
                    logger.exception("Could not roll back interrupted upgrade %s", upgrade_id)
            elif identity_updated:
                with contextlib.suppress(Exception):
                    await _set_server_runtime_identity(orig_mc, orig_loader)
            if test_branch is not None and upgrade_service._branch_runtime_service is not None:
                with contextlib.suppress(Exception):
                    await upgrade_service._branch_runtime_service.stop_branch_runtime(
                        server_id, server_root, test_branch
                    )
            raise
        except Exception as exc:
            latest = await upgrade_service._upgrade_repo.get(upgrade_id)
            if latest is not None and str(latest.status) == "needs_resolution":
                await _complete_with_conflicts()
                raise
            if identity_updated:
                with contextlib.suppress(Exception):
                    await _set_server_runtime_identity(orig_mc, orig_loader)
            with contextlib.suppress(Exception):
                await op_service.emit_log(
                    op.id,
                    f"Upgrade failed: {_user_facing_failure_message(exc)[:300]}",
                    level="error",
                    step_id=current_step_id,
                )
            with contextlib.suppress(Exception):
                await upgrade_service._upgrade_repo.update_status(
                    upgrade_id,
                    "failed",
                    error_code=str(getattr(exc, "code", "INTERNAL_ERROR"))[:64],
                    error_message=_user_facing_failure_message(exc)[:512],
                )
                if test_branch is not None and upgrade_service._branch_runtime_service is not None:
                    await upgrade_service._branch_runtime_service.stop_branch_runtime(
                        server_id, server_root, test_branch
                    )
            raise

    return await _run_upgrade_worker(
        op_service,
        op,
        _run_apply,
        _upgrade_to_response(row).model_copy(update={"status": "applying", "operation_id": op.id}),
        async_mode=req.async_mode,
        response=response,
    )


@server_p55_router.post(
    "/upgrades/{upgrade_id}/confirm",
    response_model=ServerUpgradeResponse,
)
async def confirm_server_upgrade(
    server_id: str,
    upgrade_id: str,
    event_bus: Annotated[EventBus, Depends(get_event_bus)],
    upgrade_service: Annotated[ModpackUpgradeService, Depends(get_modpack_upgrade_service)],
    refresh_factory: Annotated[
        Callable[[str], Awaitable[LiveRefreshService]],
        Depends(get_upgrade_refresh_service_factory),
    ],
    current_user: Annotated[dict, Depends(require_server_permission("server.{id}.write"))],
) -> ServerUpgradeResponse:
    _require_posix(
        "Confirming server upgrades requires a POSIX host (Linux/macOS); "
        "native Windows support is planned for v0.1.2."
    )
    async with database.session_factory() as session:
        await _load_server(session, server_id)

    row = await upgrade_service._upgrade_repo.get(upgrade_id)
    if row is None or str(row.server_id) != server_id:
        raise NotFoundError(f"Server upgrade '{upgrade_id}' not found")

    refresh_service = await refresh_factory(server_id)
    updated = cast(
        Any,
        await upgrade_service.confirm_upgrade_and_unpin(
            upgrade_id, refresh_service=refresh_service
        ),
    )
    await event_bus.publish(
        UpgradeConfirmedEvent(
            server_id=server_id,
            upgrade_id=upgrade_id,
            target_mc=str(updated.target_mc),
            journal_id=str(updated.journal_id) if updated.journal_id else None,
            actor_type="user",
            actor_id=_actor_id_from_user(current_user),
        )
    )
    return _upgrade_to_response(updated)


@server_p55_router.post(
    "/upgrades/{upgrade_id}/rollback",
    response_model=ServerUpgradeResponse,
)
async def rollback_server_upgrade(
    server_id: str,
    upgrade_id: str,
    response: Response,
    event_bus: Annotated[EventBus, Depends(get_event_bus)],
    upgrade_service: Annotated[ModpackUpgradeService, Depends(get_modpack_upgrade_service)],
    refresh_factory: Annotated[
        Callable[[str], Awaitable[LiveRefreshService]],
        Depends(get_upgrade_refresh_service_factory),
    ],
    current_user: Annotated[dict, Depends(require_server_permission("server.{id}.write"))],
    body: RollbackUpgradeRequest | None = None,
) -> ServerUpgradeResponse:
    _require_posix(
        "Rolling back or discarding server upgrades requires a POSIX host (Linux/macOS); "
        "native Windows support is planned for v0.1.2."
    )
    req = body or RollbackUpgradeRequest()
    async with database.session_factory() as session:
        server = await _load_server(session, server_id)
        boot_timeout = effective_startup_timeout(server.startup_timeout_seconds)

    row = await upgrade_service._upgrade_repo.get(upgrade_id)
    if row is None or str(row.server_id) != server_id:
        raise NotFoundError(f"Server upgrade '{upgrade_id}' not found")

    op_service = get_operation_service(event_bus)
    if str(row.status) == "applying" or (
        row.operation_id and op_service.executor.has_live_task(str(row.operation_id))
    ):
        raise ConflictError(
            "Cancel the active upgrade and wait for it to stop before rolling back."
        )

    actor_id = _actor_id_from_user(current_user)
    op = await op_service.create_operation(
        type=OperationType.ROLLBACK_UPGRADE.value,
        target_id=server_id,
        actor_id=actor_id,
        timeout_seconds=max(req.timeout_seconds or _UPGRADE_TIMEOUT_SECONDS, boot_timeout + 300),
        metadata={"upgrade_id": upgrade_id, "run_health_gate": req.run_health_gate},
        initial_steps=ROLLBACK_STEPS,
    )

    async def _run_rollback() -> ServerUpgradeResponse:
        current_step = "SWAP_LIVE_TREE"
        await op_service.start_step(op.id, current_step)

        async def _stage(next_step: str) -> None:
            nonlocal current_step
            await _operation_checkpoint(op_service, op.id)
            if next_step == current_step:
                return
            await op_service.complete_step(op.id, current_step)
            if next_step == "FINALIZE" and current_step != "HEALTH_GATE":
                await op_service.skip_step(op.id, "HEALTH_GATE", message="Boot Check not run.")
            current_step = next_step
            await op_service.start_step(op.id, current_step)

        latest = await upgrade_service._upgrade_repo.get(upgrade_id)
        if latest is None:
            raise NotFoundError(f"Server upgrade '{upgrade_id}' not found")
        is_draft = str(latest.status) in DISCARDABLE_PRE_APPLY_STATUSES
        had_journal = bool(latest.journal_id) and not is_draft
        refresh_service = None if is_draft else await refresh_factory(server_id)
        await upgrade_service.emergency_rollback_upgrade(
            upgrade_id,
            refresh_service=refresh_service,
            reason=req.reason,
            run_health_gate=req.run_health_gate,
            on_stage=_stage,
        )
        await _stage("FINALIZE")
        updated = await upgrade_service._upgrade_repo.get(upgrade_id)
        if updated is None:
            raise NotFoundError(f"Server upgrade '{upgrade_id}' not found")

        policy = extract_upgrade_branch_policy(updated.matrix_json)
        if (
            had_journal
            and policy["targets_main"]
            and updated.source_mc
            and updated.source_loader_id
        ):
            srv_root_path: Path | None = None
            async with database.session_factory() as session:
                srv = cast(Any, await _load_server(session, server_id))
                srv.minecraft_version = str(updated.source_mc)
                srv.server_type = str(updated.source_loader_id)
                raw_root = getattr(srv, "root_path", None)
                if raw_root:
                    srv_root_path = Path(os.path.abspath(str(raw_root)))
                await session.commit()
            from app.modules.versioning.application.refresh_orchestrator import (
                _sync_server_metadata_from_lockfile,
            )

            if srv_root_path is not None:
                with contextlib.suppress(Exception):
                    await _sync_server_metadata_from_lockfile(
                        upgrade_service._layout,
                        server_id=server_id,
                        live_dir=srv_root_path,
                        target_main_sha=str(updated.previous_main_sha or ""),
                        session_factory=database.session_factory,
                    )

        await event_bus.publish(
            UpgradeRolledBackEvent(
                server_id=server_id,
                upgrade_id=upgrade_id,
                target_mc=str(updated.target_mc),
                journal_id=str(updated.journal_id) if updated.journal_id else None,
                reason=str(updated.error_message or req.reason),
                automatic=False,
                actor_type="user",
                actor_id=actor_id,
            )
        )
        await op_service.complete_step(op.id, current_step)
        await op_service.complete_operation(op.id)
        return _upgrade_to_response(updated).model_copy(update={"operation_id": op.id})

    return await _run_upgrade_worker(
        op_service,
        op,
        _run_rollback,
        _upgrade_to_response(row).model_copy(update={"operation_id": op.id}),
        async_mode=req.async_mode,
        response=response,
    )
