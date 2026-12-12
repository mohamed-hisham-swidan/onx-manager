import asyncio
import contextlib
import logging
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.config import AppSettings
from app.core.event_bus import EventBus
from app.core.exceptions import ServerNotFoundError
from app.core.fs_utils import assert_inside_root
from app.core.idempotency import IdempotencyKey
from app.core.identity import IDENTITY
from app.core.persistence.unit_of_work import UnitOfWork
from app.modules.server.application.commands.stop_server import (
    StopServerCommand,
    StopServerHandler,
)
from app.modules.server.application.runtime_ownership import _port_is_listening
from app.modules.server.application.services.installer_provisioner import ProvisioningRegistry
from app.modules.server.application.supervisor import RuntimeSupervisor
from app.modules.server.domain.aggregate import ServerStatus
from app.modules.server.domain.repository import ServerRepository
from app.modules.server.domain.value_objects import (
    build_server_handle,
    default_provider_for_platform,
)
from app.modules.server.infrastructure.fs import local_fs
from app.modules.server.infrastructure.providers import (
    provider_factory as default_provider_factory,
)
from app.modules.server.infrastructure.providers.base import (
    ProviderFactory,
    ServerRuntimeStatus,
)
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import ServerId

logger = logging.getLogger(f"{IDENTITY.logger_prefix_new}.commands.delete_server")

DESTROY_TIMEOUT_SECONDS: float = 10.0
# Must exceed the shared HTTP client total timeout (30s) so a slow-but-valid
# playit API delete is not cancelled mid-flight during server teardown.
PLAYIT_TEARDOWN_TIMEOUT_SECONDS: float = 35.0


class DeleteServerCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    server_id: str
    backup_disposition: Literal["archive", "delete"] | None = None
    template_disposition: Literal["archive", "delete"] | None = None


class DeleteServerHandler(CommandHandler[DeleteServerCommand]):
    def __init__(
        self,
        event_bus: EventBus,
        provider_factory: ProviderFactory | None = None,
    ) -> None:
        self._event_bus = event_bus
        self._provider_factory = provider_factory

    async def handle(self, command: DeleteServerCommand) -> CommandResult:
        server_id = ServerId(command.server_id)
        sid = str(server_id)

        # 1. Check server existence and current status
        async with UnitOfWork(self._event_bus) as uow:
            repo: ServerRepository = SQLServerRepository(uow.session)

            try:
                server = await repo.get(server_id)
            except ServerNotFoundError:
                logger.warning(
                    "Delete called for nonexistent server %s — returning 404",
                    command.server_id,
                )
                return CommandResult(
                    success=False,
                    error=f"Server {command.server_id} not found",
                    error_code="NOT_FOUND",
                )
            server_status = server.status
            server_name = server.name
            server_dir = server.deployment.server_directory() if server.deployment else None
            provider_type = (
                server.runtime.provider
                if server.runtime and server.runtime.provider
                else default_provider_for_platform()
            )
            handle = build_server_handle(server, provider_type, server_dir=server_dir)
            if server_dir and "root_path" not in handle.metadata:
                handle.metadata["root_path"] = server_dir

            was_active = server_status in (
                ServerStatus.RUNNING,
                ServerStatus.STARTING,
                ServerStatus.STOPPING,
            )
            port_val = handle.metadata.get("port") if handle and handle.metadata else None
            other_active_on_port = False
            if was_active and port_val is not None:
                with contextlib.suppress(Exception):
                    target_port = int(port_val)
                    for other in await repo.list():
                        if str(other.id) == sid:
                            continue
                        if other.status not in (
                            ServerStatus.RUNNING,
                            ServerStatus.STARTING,
                            ServerStatus.STOPPING,
                        ):
                            continue
                        other_port = (
                            int(other.properties.port.value)
                            if hasattr(other, "properties")
                            and other.properties
                            and hasattr(other.properties, "port")
                            else (
                                int(other.runtime.port)
                                if other.runtime and other.runtime.port
                                else None
                            )
                        )
                        if other_port == target_port:
                            other_active_on_port = True
                            break

        # 2. Cancel and await provisioning if server is currently PROVISIONING
        if server_status == ServerStatus.PROVISIONING:
            logger.info("Server %s is PROVISIONING — cancelling provisioning task", sid)
            await ProvisioningRegistry.cancel_and_wait(sid, timeout=15.0)

        # 3. Stop running server if needed so JVM / supervisor processes are not orphaned (F050)
        if server_status in (ServerStatus.RUNNING, ServerStatus.STARTING, ServerStatus.STOPPING):
            try:
                stop_handler = StopServerHandler(self._event_bus)
                await stop_handler.handle(
                    StopServerCommand(
                        server_id=command.server_id,
                        reason="Server deletion",
                        force=True,
                    )
                )
            except Exception as e:
                logger.warning(
                    "Failed to stop server %s before delete: %s",
                    command.server_id,
                    e,
                )

        with contextlib.suppress(Exception):
            await RuntimeSupervisor.stop_for(sid)

        with contextlib.suppress(Exception):
            from app.tasks.definitions.metrics_collector import evict_server_from_collector

            await evict_server_from_collector(sid)

        # 4. Resolve provider safely
        provider: Any = None
        provider_error: Exception | None = None
        try:
            factory = self._provider_factory or default_provider_factory
            provider = factory.get(provider_type)
        except Exception as e:
            provider_error = e
            logger.warning(
                'Failed to resolve provider for server "%s" (provider=%s): %s',
                server_name,
                provider_type,
                e,
            )

        if provider is None and server_status in (
            ServerStatus.RUNNING,
            ServerStatus.STARTING,
            ServerStatus.STOPPING,
        ):
            return CommandResult(
                success=False,
                error=(
                    f"Cannot delete server: provider {provider_type} unavailable: "
                    f"{provider_error}"
                ),
                error_code="PROVIDER_UNAVAILABLE",
            )

        if provider is not None:
            # 5. Confirm container/process is NOT running BEFORE calling destroy (Spec F6)
            runtime_running = False
            try:
                status = await provider.status(handle)
                if status == ServerRuntimeStatus.RUNNING:
                    runtime_running = True
            except Exception:
                pass

            if runtime_running:
                return CommandResult(
                    success=False,
                    error="Cannot delete server: runtime process/container could not be stopped",
                    error_code="DELETE_STOP_NOT_CONFIRMED",
                )

        # 6. Re-check game port after stop confirmed
        if was_active and not other_active_on_port and port_val is not None:
            with contextlib.suppress(Exception):
                if _port_is_listening(int(port_val)):
                    return CommandResult(
                        success=False,
                        error=f"Cannot delete server: port {port_val} is still occupied",
                        error_code="DELETE_STOP_NOT_CONFIRMED",
                    )

        # 6b. Tear down active per-server exposure tunnels and UPnP mappings BEFORE deleting rows
        await _teardown_server_exposures(sid)

        # 7. Teardown provider resources (containers, process trees, caches)
        if provider is not None:
            try:
                await asyncio.wait_for(
                    provider.destroy(handle),
                    timeout=DESTROY_TIMEOUT_SECONDS,
                )
                logger.info(
                    'Server "%s" provider resources destroyed — provider=%s server_id=%s',
                    server_name,
                    provider_type,
                    sid,
                )
            except TimeoutError:
                logger.warning(
                    'Server "%s" provider destroy timed out after %ss — provider=%s server_id=%s',
                    server_name,
                    DESTROY_TIMEOUT_SECONDS,
                    provider_type,
                    sid,
                )
            except Exception as e:
                logger.warning(
                    'Failed to destroy provider resources for server "%s" (provider=%s): %s',
                    server_name,
                    provider_type,
                    e,
                )

        # 4. Mark deleted, delete record from repo and collect events
        async with UnitOfWork(self._event_bus) as uow:
            repo = SQLServerRepository(uow.session)
            try:
                server = await repo.get(server_id)
            except ServerNotFoundError:
                return CommandResult(success=True, data={"server_id": command.server_id})

            server_dir: str | None = None
            if server.deployment:
                server_dir = server.deployment.server_directory()

            server_name = server.name
            server.mark_deleted()
            retired_schedule_ids = await _cleanup_server_scoped_records(uow.session, sid)
            await repo.delete(server_id)
            for event in server.collect_events():
                uow.add_event(event)
            await uow.commit()

        if retired_schedule_ids:
            from app.tasks.scheduler import get_scheduler

            scheduler = get_scheduler()
            if scheduler is not None:
                scheduler.forget_jobs(retired_schedule_ids)

        await _stop_playit_if_unused()

        logger.info(
            'Server "%s" deleted — server_id=%s',
            server_name,
            command.server_id,
        )

        with contextlib.suppress(Exception):
            from app.modules.versioning.application import cleanup_server_materializations

            await cleanup_server_materializations(sid, self._event_bus)

        await _cleanup_deleted_server_host_state(
            sid,
            backup_disposition=command.backup_disposition,
            template_disposition=command.template_disposition,
        )

        if server_dir:
            try:
                assert_inside_root(server_dir, AppSettings().servers_data_dir)
                local_fs.delete_dir(server_dir)
                logger.info(
                    'Server "%s" filesystem directory removed — path=%s',
                    server_name,
                    server_dir,
                )
            except Exception as exc:
                logger.exception(
                    'Failed to remove filesystem directory for server "%s" — path=%s server_id=%s',
                    server_name,
                    server_dir,
                    command.server_id,
                )
                return CommandResult(
                    success=False,
                    error=(
                        "Server record deleted, but filesystem directory could not be removed: "
                        f"{exc}. Manual cleanup required."
                    ),
                    error_code="FILESYSTEM_CLEANUP_FAILED",
                    details={
                        "server_id": command.server_id,
                        "leftover_path": server_dir,
                        "cleanup_hint": (
                            "The server database record was deleted, but the directory "
                            f"'{server_dir}' could not be removed from disk. This may be "
                            "caused by file permissions or active file locks. "
                            "Inspect and remove the directory on the host to free disk space."
                        ),
                    },
                )

        return CommandResult(success=True, data={"server_id": command.server_id})


async def _cleanup_deleted_server_host_state(
    server_id: str,
    *,
    backup_disposition: Literal["archive", "delete"] | None = None,
    template_disposition: Literal["archive", "delete"] | None = None,
) -> None:
    """Remove a deleted server's host-state data, then reclaim caches.

    Backups and saved world snapshots are removed only when the caller
    explicitly chose ``delete`` for them; otherwise they are preserved.
    Failures are logged and swallowed so cleanup never fails a deletion
    that has already been committed.
    """
    try:
        from app.core.host_state import ensure_host_state_layout
        from app.core.persistence.db import database
        from app.modules.server.infrastructure.models import ServerModel
        from app.modules.versioning.infrastructure.lec_store import LecStore

        settings = AppSettings()
        layout = ensure_host_state_layout(settings)
        store = LecStore(layout, settings=settings)

        await asyncio.to_thread(store.remove_host_state_server_dirs, server_id)

        if template_disposition == "delete":
            assert layout.data_templates is not None
            await asyncio.to_thread(
                store.remove_server_subdir, layout.data_templates, server_id
            )

        if backup_disposition == "delete":
            backup_root = Path(settings.backup_storage_path) / "tier1"
            await asyncio.to_thread(store.remove_server_subdir, backup_root, server_id)
            if database._session_factory is not None:
                from sqlalchemy import delete

                from app.modules.backup.infrastructure.models import BackupJobModel

                async with database.session_factory() as session:
                    await session.execute(
                        delete(BackupJobModel).where(
                            BackupJobModel.server_id == server_id
                        )
                    )
                    await session.commit()

        if database._session_factory is None:
            return
        async with database.session_factory() as session:
            from sqlalchemy import select

            result = await session.execute(
                select(
                    ServerModel.id,
                    ServerModel.name,
                    ServerModel.root_path,
                    ServerModel.working_directory,
                )
            )
            live_servers = [
                (
                    str(server_id_value),
                    str(name),
                    str(Path(root) / (workdir or "."))
                    if root
                    else None,
                )
                for server_id_value, name, root, workdir in result.all()
            ]
            await store.gc_unused_caches(
                min_age_days=0,
                session=session,
                settings=settings,
                scope="all",
                live_servers=live_servers,
                live_server_ids=[sid for sid, _name, _root in live_servers],
                purge_orphans=True,
            )
            await session.commit()
    except Exception as exc:
        logger.warning(
            "Host-state cleanup after deleting server %s failed (continuing): %s",
            server_id,
            exc,
        )


async def _teardown_server_exposures(server_id: str) -> None:
    """Best-effort teardown of per-server cloudflared, playit tunnels, and UPnP mappings."""
    try:
        from sqlalchemy import select
        from sqlalchemy.exc import OperationalError

        from app.core.persistence.db import database
        from app.modules.exposure.application.commands import (
            _exposure_supervisor_key,
            _extract_target_external_port,
            _managed_target_name,
        )
        from app.modules.exposure.domain.value_objects import ExposureMethod
        from app.modules.exposure.infrastructure.cloudflared import (
            _server_supervisors,
            get_server_cloudflared_supervisor,
        )
        from app.modules.exposure.infrastructure.models import (
            ServerExposureModel,
            ServerExposureTargetModel,
        )
        from app.modules.exposure.infrastructure.repository import SQLHostAgentRepository
        from app.modules.exposure.infrastructure.upnp import AsyncUPnPService

        if database._session_factory is None:
            return

        async with database.session_factory() as session:
            try:
                rows = (
                    (
                        await session.execute(
                            select(ServerExposureModel).where(
                                ServerExposureModel.server_id == server_id
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                exp_ids = [str(exp.id) for exp in rows if getattr(exp, "id", None)]
                targets_by_exp: dict[str, list[ServerExposureTargetModel]] = {}
                if exp_ids:
                    tgt_rows = (
                        (
                            await session.execute(
                                select(ServerExposureTargetModel).where(
                                    ServerExposureTargetModel.exposure_id.in_(exp_ids)
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    for tgt in tgt_rows:
                        targets_by_exp.setdefault(str(tgt.exposure_id), []).append(tgt)
                agent = await SQLHostAgentRepository(session).get()
            except OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return
                raise

        for exp in rows:
            branch = getattr(exp, "branch_name", "main") or "main"
            method = str(getattr(exp, "method", "") or "").lower()
            sup_key = _exposure_supervisor_key(server_id, branch)
            exp_targets = targets_by_exp.get(str(exp.id), [])

            if method == ExposureMethod.CLOUDFLARE_TCP.value or sup_key in _server_supervisors:
                try:
                    await asyncio.wait_for(
                        get_server_cloudflared_supervisor(sup_key).stop(),
                        timeout=5.0,
                    )
                    _server_supervisors.pop(sup_key, None)
                except Exception as exc:
                    logger.warning(
                        "Failed to stop cloudflared supervisor %s on server delete: %s",
                        sup_key,
                        exc,
                    )

            if method == ExposureMethod.PORT_FORWARD.value:
                for target in exp_targets:
                    ext_port = _extract_target_external_port(target)
                    proto = str(getattr(target, "protocol", "tcp") or "tcp").upper()
                    if ext_port:
                        try:
                            await asyncio.wait_for(
                                AsyncUPnPService(timeout=1, rpc_timeout=2.0).delete_mapping(
                                    int(ext_port),
                                    protocol=proto,
                                    owner=_managed_target_name(target),
                                    internal_port=target.local_port,
                                ),
                                timeout=3.0,
                            )
                        except Exception as exc:
                            logger.warning(
                                "UPnP delete_mapping(%s/%s) failed during server %s delete: %s",
                                ext_port,
                                proto,
                                server_id,
                                exc,
                            )

            if agent.is_claimed and agent.secret_ciphertext:
                # Delete by owner name across allocated + pending inventory
                # (not only by stored tunnel id), for every method: a tunnel
                # leaked by an earlier method switch must not outlive the
                # server either. Failures fall back to the orphan sweep.
                from app.modules.exposure.application.commands import (
                    _delete_owned_playit_route,
                    _panel_encryption,
                )
                from app.modules.exposure.infrastructure.playit_api import PlayitApiClient

                secret_hex = _panel_encryption().decrypt(agent.secret_ciphertext).decode("utf-8")
                api_client = PlayitApiClient()
                for target in exp_targets:
                    target_id_value = getattr(target, "id", None)
                    if not target_id_value:
                        continue
                    owner_name = _managed_target_name(target)
                    tid = getattr(target, "playit_tunnel_id", None)
                    try:
                        deleted = await asyncio.wait_for(
                            _delete_owned_playit_route(
                                agent,
                                owner=owner_name,
                                tunnel_id=str(tid) if tid else None,
                                client=api_client,
                                secret=secret_hex,
                            ),
                            timeout=PLAYIT_TEARDOWN_TIMEOUT_SECONDS,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Playit tunnel cleanup for target %s timed out/failed during "
                            "server %s delete: %s",
                            target_id_value,
                            server_id,
                            exc,
                        )
                        continue
                    if not deleted:
                        logger.warning(
                            "Playit tunnel for target %s was not deleted during server %s "
                            "delete; orphan reconciliation will retry it",
                            target_id_value,
                            server_id,
                        )

        logger.debug("Finished exposure teardown pass for server %s", server_id)
    except Exception as exc:
        logger.warning(
            "Exposure teardown failed for server %s (continuing delete): %s",
            server_id,
            exc,
        )


async def _stop_playit_if_unused() -> None:
    """Stop host playit daemon if no remaining server or panel exposure requires it."""
    try:
        from app.core.persistence.db import database
        from app.modules.exposure.application.commands import compute_desired_agent_running
        from app.modules.exposure.infrastructure.playit_agent import get_playit_supervisor

        if database._session_factory is None:
            return
        async with database.session_factory() as session:
            if not await compute_desired_agent_running(session):
                await asyncio.wait_for(get_playit_supervisor().stop(), timeout=5.0)
    except Exception as exc:
        logger.debug("Post-delete playit idle check skipped/failed: %s", exc)


async def _cleanup_server_scoped_records(session: Any, server_id: str) -> list[str]:
    """Clean up server-scoped health, metrics, alerts, exposure, and pending-restore rows.

    Historical backups (``backup_jobs`` / ``class_c_snapshots``) are intentionally
    preserved so backup retention continues to expose ``server_deleted=True``.

    Returns the ids of schedule rows retired for this server so the caller
    can forget them from the in-memory scheduler after commit.
    """
    from sqlalchemy import delete, select, update
    from sqlalchemy.exc import OperationalError

    from app.modules.backup.infrastructure.models import (
        BackupJobModel,
        BackupPolicyModel,
        PendingRestoreModel,
    )
    from app.modules.exposure.infrastructure.models import (
        ServerExposureGrantModel,
        ServerExposureModel,
        ServerExposureTargetModel,
        ServerRegisteredPortModel,
    )
    from app.modules.health.infrastructure.repository import SQLHealthRepository
    from app.modules.monitoring.infrastructure.models import AlertRuleModel, MetricPointModel
    from app.modules.versioning.infrastructure.models import (
        ClassCSnapshotModel,
        ServerBranchModel,
        ServerRuntimeModel,
        ServerTestRunModel,
    )
    from app.modules.versioning.infrastructure.port_allocator import release_port_set

    async def _run_nested(fn: Any) -> None:
        try:
            async with session.begin_nested():
                await fn()
        except OperationalError as exc:
            if "no such table" not in str(exc).lower():
                raise

    await _run_nested(lambda: SQLHealthRepository(session).delete_by_server(server_id))

    retired_schedule_ids: list[str] = []

    async def _retire_server_schedules() -> None:
        import json as _json

        from app.tasks.scheduler import CronJobModel, retire_schedules

        retired_schedule_ids.extend(
            await retire_schedules(session, server_id=server_id)
        )
        # Legacy rows may carry the target only in params_json.
        legacy_rows = (
            await session.execute(
                select(CronJobModel).where(
                    CronJobModel.task_name == "run_backup_task",
                    CronJobModel.server_id.is_(None),
                )
            )
        ).scalars().all()
        for job in legacy_rows:
            try:
                params = _json.loads(job.params_json or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(params, dict) and params.get("server_id") == server_id:
                retired_schedule_ids.extend(
                    await retire_schedules(session, schedule_id=job.id)
                )

    await _run_nested(_retire_server_schedules)

    # Release any in-process allocated ports and remove orphan branch containers
    async def _release_versioning_ports() -> None:
        branch_containers: list[str] = []
        for model_cls in (ServerBranchModel, ServerRuntimeModel, ServerTestRunModel):
            rows = (
                await session.execute(select(model_cls).where(model_cls.server_id == server_id))
            ).scalars().all()
            for row in rows:
                release_port_set(getattr(row, "port_set_json", None))
                cid = getattr(row, "container_id", None)
                if cid:
                    branch_containers.append(str(cid))
        for cid in dict.fromkeys(branch_containers):
            with contextlib.suppress(Exception):
                proc = await asyncio.create_subprocess_exec(
                    "docker",
                    "rm",
                    "-f",
                    cid,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(proc.wait(), timeout=10.0)

    await _run_nested(_release_versioning_ports)

    # Historical safety artifacts are preserved, but their pins must not
    # outlive the server: a deleted server can never actively lock them.
    async def _unpin_orphaned_safety_artifacts() -> None:
        await session.execute(
            update(BackupJobModel)
            .where(BackupJobModel.server_id == server_id)
            .values(pinned=False)
        )
        await session.execute(
            update(ClassCSnapshotModel)
            .where(ClassCSnapshotModel.server_id == server_id)
            .values(pinned=False)
        )

    await _run_nested(_unpin_orphaned_safety_artifacts)

    for stmt in (
        delete(MetricPointModel).where(MetricPointModel.server_id == server_id),
        delete(AlertRuleModel).where(AlertRuleModel.server_id == server_id),
        delete(PendingRestoreModel).where(PendingRestoreModel.server_id == server_id),
        delete(BackupPolicyModel).where(BackupPolicyModel.server_id == server_id),
        delete(ServerExposureTargetModel).where(
            ServerExposureTargetModel.exposure_id.in_(
                select(ServerExposureModel.id).where(ServerExposureModel.server_id == server_id)
            )
        ),
        delete(ServerExposureGrantModel).where(ServerExposureGrantModel.server_id == server_id),
        delete(ServerRegisteredPortModel).where(
            ServerRegisteredPortModel.server_id == server_id
        ),
        delete(ServerExposureModel).where(ServerExposureModel.server_id == server_id),
        delete(ServerTestRunModel).where(ServerTestRunModel.server_id == server_id),
        delete(ServerRuntimeModel).where(ServerRuntimeModel.server_id == server_id),
        delete(ServerBranchModel).where(ServerBranchModel.server_id == server_id),
    ):
        await _run_nested(lambda s=stmt: session.execute(s))

    return retired_schedule_ids
