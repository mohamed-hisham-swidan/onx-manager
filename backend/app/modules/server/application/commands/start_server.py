from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import subprocess
from pathlib import Path

from pydantic import Field

from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.event_bus import EventBus
from app.core.idempotency import IdempotencyKey
from app.core.identity import IDENTITY
from app.core.persistence.db import database
from app.core.persistence.unit_of_work import UnitOfWork
from app.core.resource_budget import ResourceBudgetService
from app.core.settings_store import get_live_settings
from app.modules.backup.application.restore_service import RestoreError, consume_pending_restore
from app.modules.plugin.application.services.plugin_deletion_service import (
    consume_pending_plugin_deletions,
)
from app.modules.server.application.lifecycle_lock import (
    LeaseToken,
    LifecycleRecoveryRequiredError,
    ServerLifecycleLeaseManager,
    get_lifecycle_lease_manager,
)
from app.modules.server.application.logging_utils import (
    add_timeline_milestone,
    extract_provider_crash_lines,
    format_event,
    persist_crash_evidence,
    progress_phase,
    startup_timeline,
)
from app.modules.server.application.reconciliation import sql_get_server, sql_save_server
from app.modules.server.application.runtime_ownership import (
    _port_is_listening,
    resolve_docker_host_rcon_port,
)
from app.modules.server.application.services.jar_service import ensure_rcon_enabled
from app.modules.server.application.startup_guard import check_startup_readiness
from app.modules.server.application.supervisor import RuntimeSupervisor
from app.modules.server.domain.aggregate import ServerStatus
from app.modules.server.domain.repository import ServerRepository
from app.modules.server.domain.value_objects import (
    build_server_handle,
    default_provider_for_platform,
)
from app.modules.server.infrastructure.providers import provider_factory
from app.modules.server.infrastructure.providers.base import (
    ServerHandle,
    ServerProvider,
    ServerRuntimeStatus,
)
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import ServerId
from app.modules.versioning.infrastructure.refresh_journal import (
    assert_no_unresolved_refresh,
)

logger = logging.getLogger(f"{IDENTITY.logger_prefix_new}.commands.start_server")


async def _resolve_main_and_deployed_shas(
    server_id: str, server_root: Path
) -> tuple[str | None, str | None]:
    """Return ``(refs/heads/main SHA, deployed live SHA)`` for a server."""
    from app.core.host_state import resolve_host_state_layout
    from app.modules.versioning.infrastructure.refresh_journal import (
        RefreshJournalRepository,
    )

    layout = resolve_host_state_layout()
    repo_git = layout.repo_dir(server_id) / "repo.git"
    if not repo_git.is_dir():
        return None, None

    main_sha: str | None = None
    try:
        rev_res = await asyncio.to_thread(
            subprocess.run,
            ["git", "--git-dir", str(repo_git), "rev-parse", "refs/heads/main"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if rev_res.returncode == 0:
            main_sha = rev_res.stdout.strip() or None
    except Exception:
        return None, None

    deployed_sha: str | None = None
    marker = server_root / ".onx-complete.json"
    if marker.is_file() and not marker.is_symlink():
        with contextlib.suppress(Exception):
            payload = json.loads(marker.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and payload.get("target_main_sha"):
                deployed_sha = str(payload["target_main_sha"]).strip() or None

    if deployed_sha is None:
        with contextlib.suppress(Exception):
            latest = await RefreshJournalRepository(layout).get_latest_deployed_for_server(
                server_id
            )
            if latest is not None and getattr(latest, "target_main_sha", None):
                deployed_sha = str(latest.target_main_sha).strip() or None

    return main_sha, deployed_sha


class _MainForwardSyncDecision:
    """Outcome of checking whether merged ``main`` should sync before start."""

    def __init__(
        self,
        action: str,
        *,
        deployed_sha: str | None = None,
        main_sha: str | None = None,
        preview: object | None = None,
        conflicting_paths: tuple[str, ...] = (),
        reason: str = "",
    ) -> None:
        self.action = action
        self.deployed_sha = deployed_sha
        self.main_sha = main_sha
        self.preview = preview
        self.conflicting_paths = conflicting_paths
        self.reason = reason


async def _unprotected_main_dirty_paths(
    server_id: str, server_root: Path
) -> list[str] | None:
    """Dirty worktree paths for an unprotected ``main``; None skips the guard.

    Returns None when the stored ``main`` row is missing or protected, the
    worktree is absent, or the check cannot run. Returns an empty list when
    ``main`` is unprotected and clean.
    """
    try:
        from sqlalchemy import select

        from app.modules.versioning.infrastructure.models import ServerBranchModel

        async with database.session_factory() as session:
            row = (
                await session.execute(
                    select(ServerBranchModel).where(
                        ServerBranchModel.server_id == server_id,
                        ServerBranchModel.name == "main",
                    )
                )
            ).scalars().first()
        if row is None or bool(getattr(row, "is_protected", False)):
            return None
    except Exception:  # noqa: BLE001 - unknown state skips the guard
        logger.warning(
            'Main protection lookup failed during start sync check — server_id=%s',
            server_id,
            exc_info=True,
        )
        return None

    try:
        from app.core.host_state import resolve_host_state_layout
        from app.modules.versioning.infrastructure.git_branches import GitBranchService

        layout = resolve_host_state_layout()
        svc = GitBranchService(layout)
        info = await asyncio.to_thread(svc.get_branch, server_id, server_root, "main")
        if info is None or info.worktree_path is None:
            return None
        if not await asyncio.to_thread(
            svc.has_uncommitted_changes, server_id, server_root, "main"
        ):
            return []
        runner = await asyncio.to_thread(svc.open_runner, server_id, server_root)
        result = await asyncio.to_thread(
            runner.run,
            "status",
            "--porcelain=v1",
            "--untracked-files=all",
            "--no-renames",
            cwd=info.worktree_path,
            check=False,
        )
        if result.returncode != 0:
            return []
        paths: list[str] = []
        for raw_line in result.stdout.splitlines():
            if len(raw_line) < 4:
                continue
            relpath = raw_line[3:].strip()
            if " -> " in relpath:
                relpath = relpath.split(" -> ", 1)[1].strip()
            if len(relpath) >= 2 and relpath.startswith('"') and relpath.endswith('"'):
                relpath = relpath[1:-1]
            if relpath:
                paths.append(relpath)
        return paths
    except Exception:  # noqa: BLE001 - unknown state skips the guard
        logger.warning(
            'Main dirty-worktree check failed during start sync check — server_id=%s',
            server_id,
            exc_info=True,
        )
        return None


async def _evaluate_main_forward_sync(
    server_id: str, server_root: Path, *, start_on_last_commit: bool = False
) -> _MainForwardSyncDecision:
    """Decide whether start must first apply a forward-merged ``main``.

    Actions: ``current`` (deployed == main, fast path), ``diverged`` (live
    tree was intentionally restored or rolled back; preserve it),
    ``conflict`` (forward merge exists but live edits conflict), or ``sync``
    (clean forward merge ready to apply).
    """
    from app.core.exceptions import ConflictError

    main_sha, deployed_sha = await _resolve_main_and_deployed_shas(server_id, server_root)
    dirty_main_paths = (
        None if start_on_last_commit
        else await _unprotected_main_dirty_paths(server_id, Path(server_root))
    )
    if dirty_main_paths:
        return _MainForwardSyncDecision(
            "dirty_main",
            deployed_sha=deployed_sha,
            main_sha=main_sha,
            conflicting_paths=tuple(dirty_main_paths),
            reason="main worktree has uncommitted changes",
        )
    if not main_sha or not deployed_sha or deployed_sha == main_sha:
        return _MainForwardSyncDecision(
            "current", deployed_sha=deployed_sha, main_sha=main_sha
        )

    from app.core.host_state import resolve_host_state_layout

    layout = resolve_host_state_layout()
    repo_git = layout.repo_dir(server_id) / "repo.git"
    try:
        ancestor_res = await asyncio.to_thread(
            subprocess.run,
            [
                "git",
                "--git-dir",
                str(repo_git),
                "merge-base",
                "--is-ancestor",
                deployed_sha,
                main_sha,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception:
        return _MainForwardSyncDecision(
            "diverged", deployed_sha=deployed_sha, main_sha=main_sha
        )
    if ancestor_res.returncode != 0:
        return _MainForwardSyncDecision(
            "diverged",
            deployed_sha=deployed_sha,
            main_sha=main_sha,
            reason="deployed commit is not an ancestor of main",
        )

    from app.modules.versioning.infrastructure.refresh_journal import (
        RefreshJournalRepository,
    )

    with contextlib.suppress(Exception):
        latest_journal = await RefreshJournalRepository(layout).get_latest_for_server(server_id)
        if latest_journal is not None and getattr(latest_journal, "phase", "") == "ROLLED_BACK":
            return _MainForwardSyncDecision(
                "diverged",
                deployed_sha=deployed_sha,
                main_sha=main_sha,
                reason="latest refresh journal is a rollback",
            )

    from app.modules.versioning.application.edit_preview import preview_server_edit

    try:
        preview = await preview_server_edit(
            layout, server_id, "deploy", main_sha, root=Path(server_root)
        )
    except ConflictError as exc:
        return _MainForwardSyncDecision(
            "conflict",
            deployed_sha=deployed_sha,
            main_sha=main_sha,
            reason=str(exc),
        )
    except Exception as exc:
        return _MainForwardSyncDecision(
            "conflict",
            deployed_sha=deployed_sha,
            main_sha=main_sha,
            reason=str(exc),
        )

    conflicting = tuple(
        str(entry.path) for entry in preview.entries if entry.action == "conflict"
    )
    if conflicting:
        return _MainForwardSyncDecision(
            "conflict",
            deployed_sha=deployed_sha,
            main_sha=main_sha,
            preview=preview,
            conflicting_paths=conflicting,
        )
    return _MainForwardSyncDecision(
        "sync", deployed_sha=deployed_sha, main_sha=main_sha, preview=preview
    )


async def _build_refresh_service_for_start_sync(server_id: str, event_bus: EventBus) -> object:
    from app.registration import _build_live_refresh_service

    return await _build_live_refresh_service(server_id, event_bus=event_bus)


async def _run_main_forward_sync(
    *,
    server_id: str,
    server_root: Path,
    event_bus: EventBus,
    decision: _MainForwardSyncDecision,
) -> None:
    """Apply a clean forward-merged ``main`` to the live tree before start.

    Uses the same rollback-safe live refresh as the manual deploy action,
    without a test boot, so the container spawns on the updated files.
    """
    from app.core.host_state import resolve_host_state_layout
    from app.modules.versioning.application.edit_preview import EditSelection
    from app.modules.versioning.application.refresh_orchestrator import (
        STAGING_SUFFIX,
        LiveRefreshRequest,
        _read_deployed_lockfile_sync,
    )

    layout = resolve_host_state_layout()
    live = Path(server_root)
    deployed_lockfile = await asyncio.to_thread(
        _read_deployed_lockfile_sync, layout, server_id, live, decision.deployed_sha
    )
    target_lockfile = await asyncio.to_thread(
        _read_deployed_lockfile_sync, layout, server_id, live, decision.main_sha
    )
    cross_version = bool(
        deployed_lockfile is not None
        and target_lockfile is not None
        and (
            getattr(deployed_lockfile, "mc", None) != getattr(target_lockfile, "mc", None)
            or getattr(getattr(deployed_lockfile, "loader", None), "id", None)
            != getattr(getattr(target_lockfile, "loader", None), "id", None)
        )
    )

    retention_policy: str = "until_health_gate"
    with contextlib.suppress(Exception):
        from app.modules.versioning.infrastructure.models import ServerRepoLeaseModel

        async with database.session_factory() as session:
            lease = await session.get(ServerRepoLeaseModel, server_id)
            if lease is not None and lease.previous_tree_retention:
                retention_policy = str(lease.previous_tree_retention)

    def _measure_live() -> int:
        total = 0
        for root, _dirs, files in os.walk(live):
            for name in files:
                with contextlib.suppress(OSError):
                    total += (Path(root) / name).stat().st_size
        return total

    export_bytes = await asyncio.to_thread(_measure_live)
    preview = decision.preview
    preview_id = str(getattr(preview, "preview_id", "") or "")
    service = await _build_refresh_service_for_start_sync(server_id, event_bus)
    await service.refresh(  # type: ignore[attr-defined]
        LiveRefreshRequest(
            server_id=server_id,
            live_dir=str(live),
            staging_dir=f"{live}{STAGING_SUFFIX}",
            export_bytes=export_bytes,
            retention_policy=retention_policy,
            previous_main_sha=decision.deployed_sha or "",
            target_main_sha=decision.main_sha or "",
            deployed_lockfile=deployed_lockfile,
            target_lockfile=target_lockfile,
            force_full_upgrade_path=cross_version,
            run_health_gate=False,
            start_after_apply=False,
            edit_selection=EditSelection(preview_id=preview_id, choices={}),
        )
    )


class StartServerCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    server_id: str
    start_on_last_commit: bool = False
    # Only the active refresh/rollback may exempt its own journal from the boot
    # guard; every other unresolved journal still blocks with HTTP 409.
    allow_journal_id: str | None = None


class StartServerHandler(CommandHandler[StartServerCommand]):
    def __init__(
        self,
        event_bus: EventBus,
        provider: ServerProvider | None = None,
        lifecycle_lease: ServerLifecycleLeaseManager | None = None,
    ) -> None:
        self._event_bus = event_bus
        self._provider = provider
        self._lifecycle_lease = lifecycle_lease

    async def handle(self, command: StartServerCommand) -> CommandResult:
        manager = self._lifecycle_lease or get_lifecycle_lease_manager()
        async with manager.acquire(command.server_id, holder=f"start:{os.getpid()}") as lease:
            await assert_no_unresolved_refresh(
                command.server_id, allow_journal_id=command.allow_journal_id
            )
            return await self._handle_locked(command, manager, lease)

    async def _handle_locked(
        self, command: StartServerCommand, manager: ServerLifecycleLeaseManager, lease: LeaseToken
    ) -> CommandResult:
        server_id = ServerId(command.server_id)
        sid = str(server_id)

        async with UnitOfWork(self._event_bus) as uow:
            repo: ServerRepository = SQLServerRepository(uow.session)
            server = await repo.get(server_id)

            server_dir = server.deployment.server_directory() if server.deployment else None

            provider_type = (
                server.runtime.provider
                if (server.runtime and server.runtime.provider)
                else default_provider_for_platform()
            )
            provider = (
                self._provider
                if self._provider is not None
                else provider_factory.get(provider_type)
            )
            handle = build_server_handle(server, provider_type, server_dir)
            active = server.status in (ServerStatus.RUNNING, ServerStatus.STARTING)
            if active:
                if not handle.external_id:
                    return CommandResult(
                        success=False,
                        error="Active runtime has no recorded identity",
                        error_code="RECOVERY_REQUIRED",
                    )
                runtime_status = await provider.status(handle)
                if runtime_status == ServerRuntimeStatus.RUNNING:
                    RuntimeSupervisor.start_for(
                        server=server,
                        provider=provider,
                        handle=handle,
                        repo_get=sql_get_server,
                        repo_save=lambda s: sql_save_server(
                            s, self._event_bus, expected_handle=handle
                        ),
                        startup_timeout=float(
                            server.startup_timeout_seconds
                            or get_live_settings().server_startup_timeout_seconds
                        ),
                    )
                    return CommandResult(
                        success=True,
                        data={"server_id": sid, "status": server.status.value, "idempotent": True},
                    )
                if runtime_status not in (
                    ServerRuntimeStatus.STOPPED,
                    ServerRuntimeStatus.EXITED_ERROR,
                ):
                    return CommandResult(
                        success=False,
                        error=f"Existing runtime is {runtime_status.value}",
                        error_code="SERVER_BUSY",
                    )
                await RuntimeSupervisor.stop_for(sid)
                server.mark_stopped()
                await repo.save(server)
                for event in server.collect_events():
                    uow.add_event(event)
                # Release SQLite's writer slot before acquiring admission_lock to
                # preserve lock order (admission_lock -> SQLite write transaction).
                await uow.commit()
            elif server.status in (
                ServerStatus.PROVISIONING,
                ServerStatus.RESTORING,
                ServerStatus.STOPPING,
            ):
                return CommandResult(
                    success=False,
                    error=f"Cannot start server while in '{server.status.value}' state",
                    error_code="SERVER_BUSY",
                )

            elif server.status in (
                ServerStatus.PROVISIONING_FAILED,
                ServerStatus.BROKEN,
            ):
                return CommandResult(
                    success=False,
                    error=f"Cannot start server in '{server.status.value}' state",
                    error_code="INVALID_SERVER_STATE",
                )

            if server.deployment is None:
                return CommandResult(
                    success=False,
                    error=(
                        "Server has no deployment. Configure install_dir or set up "
                        "a deployment path."
                    ),
                    error_code="NO_DEPLOYMENT",
                )

            if (
                not active
                and (provider_type == "docker" or handle.external_id)
                and await provider.status(handle)
                not in (ServerRuntimeStatus.STOPPED, ServerRuntimeStatus.EXITED_ERROR)
            ):
                return CommandResult(
                    success=False,
                    error="An existing runtime is live or cannot be verified",
                    error_code="SERVER_BUSY",
                )

            guard_result = await check_startup_readiness(
                sid,
                root_path=server.deployment.server_directory() if server.deployment else None,
            )
            if not guard_result.allowed:
                logger.warning(
                    'Startup guard blocked server="%s" — %s server_id=%s',
                    server.name,
                    "; ".join(guard_result.reasons),
                    sid,
                )
                return CommandResult(
                    success=False,
                    error=f"Startup guard blocked: {'; '.join(guard_result.reasons)}",
                    error_code="STARTUP_BLOCKED",
                )
            if guard_result.warnings:
                logger.warning(
                    'Startup guard warnings for "%s" — %s server_id=%s',
                    server.name,
                    "; ".join(guard_result.warnings),
                    sid,
                )

            async with ResourceBudgetService.admission_lock():
                await ResourceBudgetService.check_admission(
                    uow.session,
                    requested_ram_mb=server.memory.max_mb,
                    requested_cpu_cores=float(server.cpu.cores or 0),
                    exclude_server_id=sid,
                )
                await RuntimeSupervisor.stop_for(sid)
                if server.runtime:
                    server.runtime.last_log_lines = []
                    server.runtime.last_crash_time = None
                server.start()
                await repo.save(server)
                for event in server.collect_events():
                    uow.add_event(event)
                    logger.info("EVENT %s", format_event(event, server.name))
                await uow.commit()

        server_name = server.name
        port = server.properties.port.value

        logger.info(
            'Server "%s" starting — provider=%s port=%d server_id=%s',
            server_name,
            provider_type,
            port,
            sid,
        )
        await manager.assert_current(lease)
        if _port_is_listening(port):
            occupant_pid = None
            try:
                from app.modules.server.application.runtime_ownership import _pid_for_port

                occupant_pid = _pid_for_port(port)
            except Exception:
                pass
            logger.error(
                'Port %d still occupied after ownership claim — server="%s" '
                "occupant_pid=%s server_id=%s",
                port,
                server_name,
                occupant_pid,
                sid,
            )
            async with UnitOfWork(self._event_bus) as uow:
                repo = SQLServerRepository(uow.session)
                server = await repo.get(server_id)
                server.mark_stopped()
                await repo.save(server)
                for event in server.collect_events():
                    uow.add_event(event)
                await uow.commit()
            return CommandResult(
                success=False,
                error=f"Port {port} is still occupied; refusing to start server",
                error_code="PORT_OCCUPIED",
            )
        else:
            logger.info(
                'Port %d is free for server "%s" — server_id=%s',
                port,
                server_name,
                sid,
            )

        # A restore deferred while the server was running must be applied now
        # that the process is confirmed down, before the new process spawns.
        if server.deployment is not None and server.deployment.root_path:
            try:
                restored_backup_id = await consume_pending_restore(
                    sid,
                    server.deployment.server_directory(),
                    base_world=server.deployment.primary_world or "world",
                )
            except RestoreError as exc:
                logger.error(
                    'Pending restore failed during start — server="%s" server_id=%s error=%s',
                    server_name,
                    sid,
                    exc,
                )
                async with UnitOfWork(self._event_bus) as uow:
                    repo = SQLServerRepository(uow.session)
                    server = await repo.get(server_id)
                    server.crash(exit_code=-1, last_log_lines=[f"Pending restore failed: {exc}"])
                    await repo.save(server)
                    for event in server.collect_events():
                        uow.add_event(event)
                    await uow.commit()
                return CommandResult(
                    success=False,
                    error=f"Pending restore failed: {exc}",
                    error_code="RESTORE_FAILED",
                )
            if restored_backup_id:
                logger.info(
                    'Pending restore %s applied before start — server="%s" server_id=%s',
                    restored_backup_id,
                    server_name,
                    sid,
                )

            # Deferred plugin deletions are applied the same way: the process is
            # confirmed down, so a running JVM can no longer hold the .jar open.
            # Unlike restore, a failure here must never block startup — log and
            # continue; the pending row is preserved for the next restart.
            try:
                await consume_pending_plugin_deletions(
                    sid,
                    server.deployment.server_directory(),
                )
            except Exception as exc:
                logger.warning(
                    'Pending plugin deletions failed during start — server="%s" '
                    "server_id=%s error=%s",
                    server_name,
                    sid,
                    exc,
                )

            if (
                str(getattr(server.mode, "value", server.mode)).lower() == "advanced"
                and not command.allow_journal_id
            ):
                from app.core.exceptions import ConflictError as _ConflictError

                async def _fail_start_for_live_conflict(
                    message: str,
                    conflicting_files: list[str],
                    details: dict[str, object] | None = None,
                ) -> CommandResult:
                    async with UnitOfWork(self._event_bus) as _uow:
                        _repo = SQLServerRepository(_uow.session)
                        _srv = await _repo.get(server_id)
                        _srv.mark_stopped()
                        await _repo.save(_srv)
                        for _event in _srv.collect_events():
                            _uow.add_event(_event)
                        await _uow.commit()
                    merged_details: dict[str, object] = {
                        "conflicting_files": conflicting_files,
                    }
                    if details:
                        merged_details.update(details)
                    return CommandResult(
                        success=False,
                        error=message,
                        error_code="LIVE_SYNC_CONFLICT",
                        details=merged_details,
                        data={
                            "server_id": sid,
                            "conflicting_files": conflicting_files,
                        },
                    )

                async def _fail_start_for_live_sync_failed(
                    _decision: _MainForwardSyncDecision, _exc: Exception,
                ) -> CommandResult:
                    async with UnitOfWork(self._event_bus) as _uow:
                        _repo = SQLServerRepository(_uow.session)
                        _srv = await _repo.get(server_id)
                        _srv.mark_stopped()
                        await _repo.save(_srv)
                        for _event in _srv.collect_events():
                            _uow.add_event(_event)
                        await _uow.commit()
                    return CommandResult(
                        success=False,
                        error="Live sync failed. Check the logs and try starting again.",
                        error_code="LIVE_SYNC_FAILED",
                        details={
                            "main_sha": _decision.main_sha,
                            "deployed_sha": _decision.deployed_sha,
                            "preview_id": str(
                                getattr(_decision.preview, "preview_id", "") or ""
                            )
                            or None,
                        },
                        data={"server_id": sid},
                    )

                async def _fail_start_dirty_main(
                    _decision: _MainForwardSyncDecision,
                ) -> CommandResult:
                    async with UnitOfWork(self._event_bus) as _uow:
                        _repo = SQLServerRepository(_uow.session)
                        _srv = await _repo.get(server_id)
                        _srv.mark_stopped()
                        await _repo.save(_srv)
                        for _event in _srv.collect_events():
                            _uow.add_event(_event)
                        await _uow.commit()
                    return CommandResult(
                        success=False,
                        error=(
                            "Uncommitted changes on unprotected 'main' must be "
                            "committed or moved to a branch before starting."
                        ),
                        error_code="LIVE_SYNC_DIRTY_MAIN",
                        details={
                            "branch": "main",
                            "dirty_paths": list(_decision.conflicting_paths),
                        },
                    )

                decision: _MainForwardSyncDecision | None = None
                try:
                    live_root = Path(server.deployment.server_directory())
                    decision = await _evaluate_main_forward_sync(
                        sid, live_root, start_on_last_commit=command.start_on_last_commit
                    )
                    if decision.action == "dirty_main":
                        return await _fail_start_dirty_main(decision)
                    try:
                        from app.core.exceptions import MergeConflictError
                        from app.modules.server.application.branch_settings import (
                            auto_merge_pending_settings_on_restart,
                        )

                        _applied_settings = (
                            not command.start_on_last_commit
                            and await auto_merge_pending_settings_on_restart(
                                sid, event_bus=self._event_bus
                            )
                        )
                    except MergeConflictError as _settings_exc:
                        async with UnitOfWork(self._event_bus) as _uow:
                            _repo = SQLServerRepository(_uow.session)
                            _srv = await _repo.get(server_id)
                            _srv.mark_stopped()
                            await _repo.save(_srv)
                            for _event in _srv.collect_events():
                                _uow.add_event(_event)
                            await _uow.commit()
                        return CommandResult(
                            success=False,
                            error=f"Pending settings auto-merge conflict: {_settings_exc}",
                            error_code="MERGE_CONFLICT",
                        )
                    if _applied_settings:
                        decision = await _evaluate_main_forward_sync(sid, live_root)
                        if decision.action == "dirty_main":
                            return await _fail_start_dirty_main(decision)
                    if decision.action == "conflict":
                        _files = ", ".join(decision.conflicting_paths[:5])
                        _detail = (
                            f" Conflicting files: {_files}."
                            if _files
                            else (f" {decision.reason}." if decision.reason else "")
                        )
                        return await _fail_start_for_live_conflict(
                            "Live files conflict with main. "
                            "Resolve conflicts before starting." + _detail,
                            list(decision.conflicting_paths),
                            details={
                                "preview_id": str(
                                    getattr(decision.preview, "preview_id", "") or ""
                                )
                                or None,
                                "main_sha": decision.main_sha,
                                "deployed_sha": decision.deployed_sha,
                            },
                        )
                    if decision.action == "sync":
                        await _run_main_forward_sync(
                            server_id=sid,
                            server_root=live_root,
                            event_bus=self._event_bus,
                            decision=decision,
                        )
                    if decision.action == "sync" or _applied_settings:
                        async with UnitOfWork(self._event_bus) as _uow:
                            _repo = SQLServerRepository(_uow.session)
                            _refreshed = await _repo.get(server_id)
                            if _refreshed is not None:
                                server = _refreshed
                                server_name = server.name
                                port = server.properties.port.value
                    if decision.action == "diverged":
                        logger.info(
                            "Preserving live tree during start (deployed commit diverged "
                            'from refs/heads/main) — server="%s" server_id=%s',
                            server_name,
                            sid,
                        )
                    elif decision.action != "sync":
                        from app.modules.plugin.application.branch_plugins import (
                            sync_main_lockfile_addons_to_server_root,
                        )

                        await asyncio.to_thread(
                            sync_main_lockfile_addons_to_server_root,
                            server,
                            force_prune=bool(decision.deployed_sha and not restored_backup_id),
                        )
                except _ConflictError as exc:
                    _conflict_decision = decision
                    _conflicting_files = (
                        list(_conflict_decision.conflicting_paths)
                        if _conflict_decision is not None
                        else []
                    )
                    _exc_details = getattr(exc, "details", None)
                    if isinstance(_exc_details, dict):
                        _maybe_files = _exc_details.get("conflicting_files")
                        if isinstance(_maybe_files, list) and _maybe_files:
                            _conflicting_files = [str(p) for p in _maybe_files]
                    return await _fail_start_for_live_conflict(
                        "Live files conflict with main. "
                        "Resolve conflicts before starting.",
                        _conflicting_files,
                        details={
                            "preview_id": (
                                str(getattr(_conflict_decision.preview, "preview_id", "") or "")
                                or None
                                if _conflict_decision is not None
                                else None
                            ),
                            "main_sha": (
                                _conflict_decision.main_sha
                                if _conflict_decision is not None
                                else None
                            ),
                            "deployed_sha": (
                                _conflict_decision.deployed_sha
                                if _conflict_decision is not None
                                else None
                            ),
                        },
                    )
                except Exception as exc:
                    logger.warning(
                        'Main branch sync during start failed — server="%s" '
                        "server_id=%s error_type=%s error=%s",
                        server_name,
                        sid,
                        type(exc).__name__,
                        exc,
                    )
                    if getattr(exc, "code", None) == "LIVE_SYNC_CONFLICT":
                        _exc_details = getattr(exc, "details", None)
                        _files_from_exc: list[str] = []
                        _details_from_exc: dict[str, object] = {}
                        if isinstance(_exc_details, dict):
                            _maybe_files = _exc_details.get("conflicting_files")
                            if isinstance(_maybe_files, list):
                                _files_from_exc = [str(p) for p in _maybe_files]
                            for _key in ("preview_id", "main_sha", "deployed_sha"):
                                if _exc_details.get(_key) is not None:
                                    _details_from_exc[_key] = _exc_details.get(_key)
                        if decision is not None:
                            _details_from_exc.setdefault("main_sha", decision.main_sha)
                            _details_from_exc.setdefault("deployed_sha", decision.deployed_sha)
                            if not _files_from_exc:
                                _files_from_exc = list(decision.conflicting_paths)
                        return await _fail_start_for_live_conflict(
                            "Live files conflict with main. "
                            "Resolve conflicts before starting.",
                            _files_from_exc,
                            details=_details_from_exc or None,
                        )
                    if decision is not None and decision.action == "sync":
                        return await _fail_start_for_live_sync_failed(decision, exc)

        await manager.assert_current(lease)
        spawn_entered = False
        with startup_timeline(server_name, sid):
            add_timeline_milestone(None, "Pre-flight started", server_name, sid)
            try:
                companion_ports: list[dict[str, object]] = []
                with contextlib.suppress(Exception):
                    from sqlalchemy import select

                    from app.modules.exposure.infrastructure.models import ServerRegisteredPortModel

                    async with database.session_factory() as p_sess:
                        rows = (
                            (
                                await p_sess.execute(
                                    select(ServerRegisteredPortModel).where(
                                        ServerRegisteredPortModel.server_id == sid
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                        companion_ports = [
                            {"port": r.port, "protocol": r.protocol}
                            for r in rows
                            if getattr(r, "port", None)
                        ]
                config = {
                    "java_args": server.java_args.as_list(),
                    "memory_min_mb": server.memory.min_mb,
                    "memory_max_mb": server.memory.max_mb,
                    "port": port,
                    "cpu_cores": server.cpu.cores,
                    "cpu_affinity": server.cpu.affinity,
                    "minecraft_version": str(server.minecraft_version),
                    "server_type": server.server_type.value,
                    "companion_ports": companion_ports,
                }
                if server_dir:
                    ensure_rcon_enabled(server_dir)
                if provider_type == "docker":
                    host_rcon_port = await resolve_docker_host_rcon_port(
                        server=server,
                        provider=provider,
                        server_dir=server_dir,
                    )
                    if host_rcon_port is not None:
                        config["rcon_port"] = host_rcon_port
                add_timeline_milestone(None, "Preparing provider environment", server_name, sid)
                await provider.prepare_environment(
                    server_id=sid,
                    config=config,
                    deployment=server.deployment,
                    launch_config=server.launch_config,
                )
                add_timeline_milestone(None, "Calling provider.start()", server_name, sid)
                with progress_phase("Provider start", 1, 1, server_name, sid):
                    spawn_entered = True
                    async with asyncio.timeout(30):
                        result = await provider.start(
                            server_id=sid,
                            config=config,
                            deployment=server.deployment,
                            launch_config=server.launch_config,
                        )
                add_timeline_milestone(None, "Provider.start() completed", server_name, sid)
                external_id = (
                    result.metadata.get("container_id") or result.metadata.get("session_name")
                )
                epoch = result.start_time or result.metadata.get("start_time")
                if not external_id:
                    raise LifecycleRecoveryRequiredError(sid)
                startup_handle = ServerHandle(
                    provider_type, sid, external_id,
                    {"start_time": epoch, "server_dir": server_dir},
                )
                observed = await provider.status(startup_handle)
                if observed in (ServerRuntimeStatus.STOPPED, ServerRuntimeStatus.EXITED_ERROR):
                    diagnostics = await provider.collect_diagnostics(startup_handle)
                    from app.core.exceptions import ProviderError

                    raise ProviderError(
                        provider_type,
                        "start",
                        diagnostics.failure_reason or "Minecraft exited before startup completed.",
                        details={"container_logs": diagnostics.last_log_lines},
                    )
                if observed != ServerRuntimeStatus.RUNNING or (
                    provider_type == "docker" and not epoch
                ):
                    raise LifecycleRecoveryRequiredError(sid)
            except TimeoutError as exc:
                if spawn_entered:
                    raise LifecycleRecoveryRequiredError(sid) from exc
                return CommandResult(
                    success=False,
                    error="Provider pre-flight timed out",
                    error_code="STARTUP_TIMEOUT",
                )
            except LifecycleRecoveryRequiredError:
                raise
            except Exception as exc:
                if spawn_entered:
                    failure_handle = ServerHandle(
                        provider_type, sid, "", {"server_dir": server_dir}
                    )
                    if getattr(exc, "details", {}).get(
                        "delivery"
                    ) == "unknown" or await provider.status(failure_handle) not in (
                        ServerRuntimeStatus.STOPPED,
                        ServerRuntimeStatus.EXITED_ERROR,
                    ):
                        raise LifecycleRecoveryRequiredError(sid) from exc
                await manager.assert_current(lease)
                logger.exception(
                    'Server "%s" start failed — provider=%s server_id=%s',
                    server_name,
                    provider_type,
                    sid,
                )
                crash_lines = extract_provider_crash_lines(exc)
                if server_dir:
                    from app.modules.server.infrastructure.providers.docker import (
                        _remove_persisted_rcon_port,
                    )

                    _remove_persisted_rcon_port(sid)
                async with UnitOfWork(self._event_bus) as uow:
                    repo = SQLServerRepository(uow.session)
                    server = await repo.get(server_id)
                    server.crash(exit_code=-1, last_log_lines=crash_lines)
                    await repo.save(server)
                    await persist_crash_evidence(uow.session, sid, crash_lines)
                    for event in server.collect_events():
                        uow.add_event(event)
                    await uow.commit()
                return CommandResult(
                    success=False,
                    error=f"Provider failed to start server: {exc}",
                    error_code="PROVIDER_START_FAILED",
                    details={
                        "provider": provider_type,
                        "server_id": sid,
                        "detail": str(exc),
                    },
                )

            await manager.assert_current(lease)
            async with UnitOfWork(self._event_bus) as uow:
                repo = SQLServerRepository(uow.session)
                server = await repo.get(server_id)
                if server.status != ServerStatus.STARTING:
                    raise LifecycleRecoveryRequiredError(sid)
                server.record_runtime_starting(
                    pid=result.pid or 0,
                    port=result.port,
                    host=result.address,
                    external_id=external_id,
                    start_time=epoch,
                )
                await repo.save(server)
                for event in server.collect_events():
                    uow.add_event(event)
                    logger.info("EVENT %s", format_event(event, server_name))
                await uow.commit()

            try:
                from app.websocket.endpoint import get_console_stream_manager

                console_stream_manager = get_console_stream_manager()
                if console_stream_manager is not None:
                    console_stream_manager.notify_container_started(sid)
            except Exception:
                logger.debug("Console stream start notification skipped for %s", sid)

            logger.info(
                'Server "%s" starting process spawned — pid=%s port=%s server_id=%s',
                server_name,
                result.pid,
                result.port,
                sid,
            )

            add_timeline_milestone(None, "Process spawned, starting recorded", server_name, sid)

            handle = build_server_handle(server, provider_type, server_dir)

            RuntimeSupervisor.start_for(
                server=server,
                provider=provider,
                handle=handle,
                repo_get=sql_get_server,
                repo_save=lambda s: sql_save_server(s, self._event_bus, expected_handle=handle),
                startup_timeout=float(
                    server.startup_timeout_seconds
                    or get_live_settings().server_startup_timeout_seconds
                ),
            )

            add_timeline_milestone(None, "Supervisor started", server_name, sid)

        try:
            from app.modules.exposure.application.commands import (
                reconcile_pending_exposure_on_start,
            )

            await reconcile_pending_exposure_on_start(
                sid, "main", event_bus=self._event_bus
            )
        except Exception as exc:
            logger.warning(
                'Deferred exposure activation after start failed — server="%s" error=%s',
                server_name,
                exc,
            )

        return CommandResult(
            success=True,
            data={
                "server_id": command.server_id,
                "pid": result.pid,
                "port": result.port,
                "address": result.address,
            },
        )
