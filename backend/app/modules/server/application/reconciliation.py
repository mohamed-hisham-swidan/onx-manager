from __future__ import annotations

import asyncio
import logging
import os

from app.core.event_bus import EventBus
from app.core.identity import IDENTITY
from app.modules.server.application.services.jar_service import server_dir_name
from app.modules.server.domain.aggregate import Server, ServerStatus
from app.modules.server.domain.diagnostics import RuntimeDiagnostics
from app.modules.server.domain.repository import ServerRepository
from app.modules.server.domain.value_objects import (
    build_server_handle,
    default_provider_for_platform,
)
from app.modules.server.infrastructure.fs import local_fs
from app.modules.server.infrastructure.providers import provider_factory
from app.modules.server.infrastructure.providers.base import (
    ServerHandle,
    ServerProvider,
    ServerRuntimeStatus,
)
from app.modules.shared.value_objects import ServerId

logger = logging.getLogger(f"{IDENTITY.logger_prefix_new}.reconciliation")


async def _provider_reports_ready(provider: object, sid: str, handle: object) -> bool:
    """Return True only when ``wait_ready`` definitively reports readiness.

    Non-boolean results (for example from lightweight test doubles) and
    provider errors are inconclusive and never count as ready evidence.
    """
    import inspect

    wait_ready = getattr(provider, "wait_ready", None)
    if not callable(wait_ready):
        return False
    try:
        res = wait_ready(server_id=sid, handle=handle, timeout=2.0)
        if inspect.isawaitable(res):
            res = await res
    except Exception:
        return False
    return res is True


def _servers_data_dir() -> str:
    from app.core.config import AppSettings

    return AppSettings().servers_data_dir


SERVERS_DATA_DIR = _servers_data_dir()


async def reconcile_filesystem(repo: ServerRepository) -> list[dict]:
    results: list[dict] = []
    data_dir = os.path.abspath(SERVERS_DATA_DIR)

    if not os.path.isdir(data_dir):
        logger.info(
            "Servers data directory %s does not exist — skipping fs reconciliation", data_dir
        )
        return results

    try:
        all_servers = await repo.list()
    except Exception:
        logger.exception("Failed to list servers for filesystem reconciliation")
        return results

    known_dirs: set[str] = set()
    for s in all_servers:
        sid = str(s.id)
        known_dirs.add(sid)
        known_dirs.add(server_dir_name(s.name, sid))

    orphan_count = 0
    for entry in os.listdir(data_dir):
        entry_path = os.path.join(data_dir, entry)
        if not os.path.isdir(entry_path):
            continue
        if entry in known_dirs:
            continue
        orphan_count += 1
        logger.warning("Orphan directory detected: %s (no matching DB record)", entry_path)
        results.append(
            {
                "path": entry_path,
                "server_id": entry,
                "action": "pending",
            }
        )

    logger.info(
        "Filesystem reconciliation complete: %d orphan directories found",
        orphan_count,
    )
    return results


async def cleanup_orphan_directory(dir_path: str) -> dict:
    try:
        local_fs.delete_dir(dir_path)
        logger.info("Cleaned up orphan directory: %s", dir_path)
        return {"path": dir_path, "action": "deleted", "success": True}
    except Exception as exc:
        logger.exception("Failed to clean up orphan directory: %s", dir_path)
        return {"path": dir_path, "action": "delete_failed", "success": False, "error": str(exc)}


STALE_STATUSES = {
    ServerStatus.PROVISIONING,
    ServerStatus.STARTING,
    ServerStatus.RUNNING,
    ServerStatus.STOPPING,
    ServerStatus.CRASHED,
}


async def save_reconciled(repo: ServerRepository, server: Server, bus: EventBus | None) -> None:
    from app.modules.server.infrastructure.repository import SQLServerRepository

    await repo.save(server)
    if bus is not None:
        if isinstance(repo, SQLServerRepository):
            await repo.commit_events(server, bus)
        else:
            for event in server.collect_events():
                await bus.publish(event)


def watch_running_server(
    server: Server, provider: ServerProvider, handle: ServerHandle, bus: EventBus | None
) -> None:
    from app.modules.server.application.supervisor import RuntimeSupervisor

    current = RuntimeSupervisor.get_for(str(server.id))
    if current and current.is_running:
        return
    RuntimeSupervisor.start_for(
        server=server,
        provider=provider,
        handle=handle,
        repo_get=sql_get_server,
        repo_save=lambda updated: sql_save_server(updated, bus, expected_handle=handle),
        watch_running=True,
    )


async def crash_from_runtime(
    server: Server, provider: ServerProvider, handle: ServerHandle
) -> None:
    try:
        async with asyncio.timeout(5):
            diag = await provider.collect_diagnostics(handle)
    except Exception:
        logger.warning("Runtime diagnostics unavailable for %s", server.id)
        diag = None
    if not isinstance(diag, RuntimeDiagnostics):
        diag = RuntimeDiagnostics()
    if server.status == ServerStatus.STOPPING and diag.exit_code == 0 and not diag.oom_killed:
        server.mark_stopped()
        return
    server.crash(
        exit_code=diag.exit_code if diag.exit_code is not None else -1,
        last_log_lines=diag.last_log_lines,
        reason=diag.failure_reason or "Runtime process lost",
        oom_killed=diag.oom_killed,
        finished_at=diag.finished_at,
    )


async def check_container_exit(server: Server, event_bus: EventBus | None) -> bool:
    """An empty stats sweep or stream EOF alone is never evidence of exit."""
    if server.status not in (ServerStatus.RUNNING, ServerStatus.STARTING, ServerStatus.STOPPING):
        return False
    if server.runtime.provider != "docker" or not server.runtime.external_id:
        return False
    from app.modules.server.application.lifecycle_lock import get_lifecycle_lease_manager

    if await get_lifecycle_lease_manager().has_active_lease(str(server.id)):
        return False
    handle = server.build_handle("docker")
    provider = provider_factory.get("docker")
    try:
        async with asyncio.timeout(3):
            status = await provider.status(handle)
    except Exception:
        return False
    if status == ServerRuntimeStatus.RUNNING and server.status == ServerStatus.RUNNING:
        watch_running_server(server, provider, handle, event_bus)
    if status not in (ServerRuntimeStatus.STOPPED, ServerRuntimeStatus.EXITED_ERROR):
        return False

    stopping = server.status == ServerStatus.STOPPING
    await crash_from_runtime(server, provider, handle)
    await sql_save_server(server, event_bus, expected_handle=handle, stopping=stopping)
    return True


async def reconcile_servers(
    repo: ServerRepository, *, event_bus: EventBus | None = None
) -> list[dict]:
    results: list[dict] = []
    reconciled_running = 0

    all_servers = await repo.list()

    # Heal stale deployment_port and remove stale RCON files for non-active servers
    from app.modules.server.infrastructure.providers.docker import _remove_persisted_rcon_port

    for srv in all_servers:
        if srv.status not in (
            ServerStatus.RUNNING,
            ServerStatus.STARTING,
            ServerStatus.STOPPING,
        ):
            desired_port = srv.properties.port.value
            if srv.runtime and srv.runtime.port != desired_port:
                srv.runtime.port = desired_port
                await repo.save(srv)
            if srv.deployment and srv.deployment.root_path:
                _remove_persisted_rcon_port(str(srv.id))

    stale_servers = [s for s in all_servers if s.status in STALE_STATUSES]
    if not stale_servers:
        logger.info("No stale runtime states found during reconciliation")
        return results

    logger.info(
        "Reconciling %d servers with stale runtime states",
        len(stale_servers),
    )

    for server in stale_servers:
        sid = str(server.id)
        label = f'"{server.name}" ({sid})'
        provider: ServerProvider | None = None
        handle: ServerHandle | None = None

        try:
            provider_type = (
                server.runtime.provider
                if (server.runtime and server.runtime.provider)
                else default_provider_for_platform()
            )
            provider = provider_factory.get(provider_type)

            server_dir = (
                server.deployment.server_directory() if server.deployment is not None else None
            )
            handle = build_server_handle(server, provider_type, server_dir=server_dir)

            status = ServerRuntimeStatus.STOPPED
            if handle:
                try:
                    status = await provider.status(handle)
                except Exception:
                    status = ServerRuntimeStatus.ERROR

            old_status = server.status.value
            if (
                provider_type == "docker"
                and server.status != ServerStatus.PROVISIONING
                and status not in (
                    ServerRuntimeStatus.RUNNING,
                    ServerRuntimeStatus.STOPPED,
                    ServerRuntimeStatus.EXITED_ERROR,
                )
            ):
                continue

            if server.status == ServerStatus.PROVISIONING:
                logger.info(
                    "Server %s was PROVISIONING — marking BROKEN (incomplete install)",
                    label,
                )
                provisioning_dir = (
                    server.deployment.server_directory() if server.deployment is not None else None
                )
                if provisioning_dir:
                    try:
                        local_fs.delete_dir(provisioning_dir)
                    except Exception:
                        logger.exception(
                            "Failed to clean up in-progress install directory %s",
                            provisioning_dir,
                        )
                server.fail_provisioning(
                    error="stale PROVISIONING state — backend restarted mid-install",
                    fatal=True,
                )
                await repo.save(server)
                results.append(
                    {
                        "server_id": sid,
                        "old_status": old_status,
                        "new_status": "broken",
                        "action": "repaired",
                        "reason": "stale PROVISIONING state — backend restarted mid-install",
                    }
                )

            elif server.status == ServerStatus.STARTING:
                if status == ServerRuntimeStatus.RUNNING:
                    from app.core.settings_store import get_live_settings
                    from app.modules.server.application.supervisor import RuntimeSupervisor
                    from app.modules.server.infrastructure.signal_detection import (
                        check_runtime_boot_readiness,
                        resolve_boot_cutoff,
                    )

                    probe_host = (server.runtime.host if server.runtime else "") or "127.0.0.1"
                    probe_port = (
                        server.runtime.port
                        if (server.runtime and server.runtime.port)
                        else server.properties.port.value
                    )
                    boot_ready = await check_runtime_boot_readiness(
                        provider=provider,
                        handle=handle,
                        server_dir=server_dir,
                        host=probe_host,
                        port=probe_port,
                        since=resolve_boot_cutoff(server),
                    )
                    if boot_ready:
                        logger.info(
                            "Server %s was STARTING and confirmed boot-ready — marking RUNNING",
                            label,
                        )
                        server.mark_running(
                            pid=server.runtime.pid or 0,
                            port=server.runtime.port,
                            host=server.runtime.host,
                            external_id=server.runtime.external_id,
                            start_time=server.runtime.start_time,
                        )
                        await save_reconciled(repo, server, event_bus)
                        watch_running_server(server, provider, handle, event_bus)
                        results.append(
                            {
                                "server_id": sid,
                                "old_status": old_status,
                                "new_status": "running",
                                "action": "corrected",
                            }
                        )
                    else:
                        logger.info(
                            "Server %s is STARTING and runtime is alive but not boot-ready yet "
                            "— keeping STARTING",
                            label,
                        )
                        active_sup = RuntimeSupervisor.get_for(sid)
                        if not active_sup or not active_sup.is_running:
                            try:
                                startup_timeout = float(
                                    server.startup_timeout_seconds
                                    or get_live_settings().server_startup_timeout_seconds
                                )
                                RuntimeSupervisor.start_for(
                                    server=server,
                                    provider=provider,
                                    handle=handle,
                                    repo_get=lambda s_id: sql_get_server(s_id),
                                    repo_save=lambda s, h=handle: sql_save_server(
                                        s, event_bus, expected_handle=h
                                    ),
                                    startup_timeout=startup_timeout,
                                )
                            except Exception as exc:
                                logger.warning(
                                    "Failed to attach supervisor for STARTING server %s "
                                    "in reconciliation: %s",
                                    sid,
                                    exc,
                                )
                        results.append(
                            {
                                "server_id": sid,
                                "old_status": old_status,
                                "new_status": "starting",
                                "action": "kept_starting",
                                "reason": "runtime alive but still booting",
                            }
                        )
                else:
                    logger.info(
                        "Server %s was STARTING but no runtime — marking CRASHED",
                        label,
                    )
                    await crash_from_runtime(server, provider, handle)
                    await save_reconciled(repo, server, event_bus)
                    results.append(
                        {
                            "server_id": sid,
                            "old_status": old_status,
                            "new_status": "crashed",
                            "action": "repaired",
                            "reason": "stale STARTING state — no runtime process detected",
                        }
                    )

            elif server.status == ServerStatus.RUNNING:
                if status == ServerRuntimeStatus.RUNNING:
                    has_handle = bool(server.runtime and server.runtime.external_id)
                    boot_ready = True
                    if has_handle:
                        from app.modules.server.infrastructure.signal_detection import (
                            check_runtime_boot_readiness,
                            resolve_boot_cutoff,
                        )

                        probe_host = (server.runtime.host if server.runtime else "") or "127.0.0.1"
                        probe_port = (
                            server.runtime.port
                            if (server.runtime and server.runtime.port)
                            else server.properties.port.value
                        )
                        boot_ready = await check_runtime_boot_readiness(
                            provider=provider,
                            handle=handle,
                            server_dir=server_dir,
                            host=probe_host,
                            port=probe_port,
                            since=resolve_boot_cutoff(server),
                        )
                        if not boot_ready:
                            boot_ready = await _provider_reports_ready(
                                provider, sid, handle
                            )
                    if boot_ready:
                        logger.info("Server %s confirmed RUNNING during reconciliation", label)
                        watch_running_server(server, provider, handle, event_bus)
                        results.append(
                            {
                                "server_id": sid,
                                "old_status": old_status,
                                "new_status": "running",
                                "action": "confirmed",
                            }
                        )
                    else:
                        logger.info(
                            "Server %s was RUNNING but runtime is alive without boot "
                            "readiness — demoting to STARTING",
                            label,
                        )
                        server.revert_to_starting()
                        await repo.save(server)
                        from app.core.settings_store import get_live_settings
                        from app.modules.server.application.supervisor import RuntimeSupervisor

                        active_sup = RuntimeSupervisor.get_for(sid)
                        if not active_sup or not active_sup.is_running:
                            try:
                                startup_timeout = float(
                                    server.startup_timeout_seconds
                                    or get_live_settings().server_startup_timeout_seconds
                                )
                                RuntimeSupervisor.start_for(
                                    server=server,
                                    provider=provider,
                                    handle=handle,
                                    repo_get=lambda s_id: sql_get_server(s_id),
                                    repo_save=lambda s, h=handle: sql_save_server(
                                        s, event_bus, expected_handle=h
                                    ),
                                    startup_timeout=startup_timeout,
                                )
                            except Exception as exc:
                                logger.warning(
                                    "Failed to attach supervisor for demoted STARTING server %s "
                                    "in reconciliation: %s",
                                    sid,
                                    exc,
                                )
                        results.append(
                            {
                                "server_id": sid,
                                "old_status": old_status,
                                "new_status": "starting",
                                "action": "demoted_starting",
                                "reason": "runtime alive but not boot-ready",
                            }
                        )
                else:
                    logger.info(
                        "Server %s was RUNNING but no runtime — marking CRASHED",
                        label,
                    )
                    await crash_from_runtime(server, provider, handle)
                    await save_reconciled(repo, server, event_bus)
                    results.append(
                        {
                            "server_id": sid,
                            "old_status": old_status,
                            "new_status": "crashed",
                            "action": "repaired",
                            "reason": "stale RUNNING state — no runtime process detected",
                        }
                    )

            elif server.status == ServerStatus.CRASHED:
                if status == ServerRuntimeStatus.RUNNING:
                    from app.core.settings_store import get_live_settings
                    from app.modules.server.application.supervisor import RuntimeSupervisor
                    from app.modules.server.infrastructure.signal_detection import (
                        check_runtime_boot_readiness,
                        resolve_boot_cutoff,
                    )

                    probe_host = (server.runtime.host if server.runtime else "") or "127.0.0.1"
                    probe_port = (
                        server.runtime.port
                        if (server.runtime and server.runtime.port)
                        else server.properties.port.value
                    )
                    boot_ready = await check_runtime_boot_readiness(
                        provider=provider,
                        handle=handle,
                        server_dir=server_dir,
                        host=probe_host,
                        port=probe_port,
                        since=resolve_boot_cutoff(server),
                    )
                    if boot_ready:
                        logger.info(
                            "Server %s was CRASHED in DB but runtime is confirmed boot-ready"
                            " — recovering to RUNNING",
                            label,
                        )
                        server.mark_running(
                            pid=server.runtime.pid or 0,
                            port=server.runtime.port,
                            host=server.runtime.host,
                            external_id=server.runtime.external_id,
                            start_time=server.runtime.start_time,
                        )
                        await save_reconciled(repo, server, event_bus)
                        watch_running_server(server, provider, handle, event_bus)
                        results.append(
                            {
                                "server_id": sid,
                                "old_status": old_status,
                                "new_status": "running",
                                "action": "recovered",
                            }
                        )
                    else:
                        logger.info(
                            "Server %s was CRASHED in DB and runtime is alive but not boot-ready"
                            " yet — recovering to STARTING",
                            label,
                        )
                        prev_pid = server.runtime.pid or 0
                        prev_port = server.runtime.port or server.properties.port.value
                        prev_host = server.runtime.host or "127.0.0.1"
                        prev_ext = server.runtime.external_id or ""
                        prev_start = server.runtime.start_time
                        server.start()
                        server.record_runtime_starting(
                            pid=prev_pid,
                            port=prev_port,
                            host=prev_host,
                            external_id=prev_ext,
                            start_time=prev_start,
                        )
                        await repo.save(server)
                        active_sup = RuntimeSupervisor.get_for(sid)
                        if not active_sup or not active_sup.is_running:
                            try:
                                startup_timeout = float(
                                    server.startup_timeout_seconds
                                    or get_live_settings().server_startup_timeout_seconds
                                )
                                RuntimeSupervisor.start_for(
                                    server=server,
                                    provider=provider,
                                    handle=handle,
                                    repo_get=lambda s_id: sql_get_server(s_id),
                                    repo_save=lambda s, h=handle: sql_save_server(
                                        s, event_bus, expected_handle=h
                                    ),
                                    startup_timeout=startup_timeout,
                                )
                            except Exception as exc:
                                logger.warning(
                                    "Failed to attach supervisor for recovered STARTING server %s "
                                    "in reconciliation: %s",
                                    sid,
                                    exc,
                                )
                        results.append(
                            {
                                "server_id": sid,
                                "old_status": old_status,
                                "new_status": "starting",
                                "action": "recovered_starting",
                                "reason": "runtime alive but still booting",
                            }
                        )

            elif server.status == ServerStatus.STOPPING:
                has_handle = bool(server.runtime and server.runtime.external_id)
                if status == ServerRuntimeStatus.EXITED_ERROR and has_handle:
                    await crash_from_runtime(server, provider, handle)
                    await save_reconciled(repo, server, event_bus)
                    results.append({
                        "server_id": sid, "old_status": old_status,
                        "new_status": server.status.value, "action": "repaired",
                    })
                elif status == ServerRuntimeStatus.STOPPED and has_handle:
                    logger.info(
                        "Server %s was STOPPING and confirmed STOPPED by provider"
                        " — marking STOPPED",
                        label,
                    )
                    server.mark_stopped()
                    await save_reconciled(repo, server, event_bus)
                    results.append(
                        {
                            "server_id": sid,
                            "old_status": old_status,
                            "new_status": "stopped",
                            "action": "repaired",
                            "reason": "confirmed stopped by provider",
                        }
                    )
                elif status == ServerRuntimeStatus.RUNNING:
                    logger.info(
                        "Server %s was STOPPING but provider reports RUNNING"
                        " — reverting to RUNNING",
                        label,
                    )
                    server.revert_to_running()
                    await repo.save(server)
                    from app.core.settings_store import get_live_settings
                    from app.modules.server.application.supervisor import RuntimeSupervisor

                    active_sup = RuntimeSupervisor.get_for(sid)
                    if not active_sup or not active_sup.is_running:
                        try:
                            handle = build_server_handle(
                                server, provider_type, server_dir=server_dir
                            )
                            startup_timeout = float(
                                server.startup_timeout_seconds
                                or get_live_settings().server_startup_timeout_seconds
                            )
                            RuntimeSupervisor.start_for(
                                server=server,
                                provider=provider,
                                handle=handle,
                                repo_get=lambda s_id: sql_get_server(s_id),
                                repo_save=lambda s, h=handle: sql_save_server(
                                    s, event_bus, expected_handle=h
                                ),
                                watch_running=True,
                                startup_timeout=startup_timeout,
                            )
                        except Exception as exc:
                            logger.warning(
                                "Failed to attach supervisor for %s in reconciliation: %s",
                                sid,
                                exc,
                            )
                    reconciled_running += 1
                    results.append(
                        {
                            "server_id": sid,
                            "old_status": old_status,
                            "new_status": "running",
                            "action": "reverted",
                            "reason": "runtime still running after unconfirmed stop",
                        }
                    )
                else:
                    logger.warning(
                        "Server %s is STOPPING with unconfirmed runtime status %s"
                        " (has_handle=%s) — leaving STOPPING",
                        label,
                        status.value if hasattr(status, "value") else status,
                        has_handle,
                    )
                    results.append(
                        {
                            "server_id": sid,
                            "old_status": old_status,
                            "new_status": "stopping",
                            "action": "skipped",
                            "reason": f"unconfirmed runtime status: {status}",
                        }
                    )

        except Exception:
            logger.exception("Reconciliation failed for server %s", label)
            results.append(
                {
                    "server_id": sid,
                    "old_status": server.status.value if server.status else "unknown",
                    "new_status": "error",
                    "action": "failed",
                    "reason": "reconciliation error",
                }
            )

    logger.info(
        "Reconciliation complete: %d servers processed",
        len(results),
    )
    return results


async def sql_get_server(sid: ServerId) -> Server:
    from app.core.persistence.db import database
    from app.modules.server.infrastructure.repository import SQLServerRepository

    async with database.session_factory() as session:
        repo = SQLServerRepository(session)
        return await repo.get(sid)


async def sql_save_server(
    server: Server,
    event_bus: EventBus | None = None,
    *,
    expected_handle: ServerHandle | None = None,
    stopping: bool = False,
) -> None:
    from app.core.persistence.unit_of_work import UnitOfWork
    from app.modules.server.infrastructure.repository import SQLServerRepository

    async with UnitOfWork(event_bus) as uow:
        repo = SQLServerRepository(uow.session)
        if expected_handle and not await repo.claim_exit(
            expected_handle, server.status, stopping=stopping
        ):
            return
        await repo.save(server)
        for event in server.collect_events():
            uow.add_event(event)

