from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace

from pydantic import Field

from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.event_bus import EventBus
from app.core.exceptions import ConflictError, ServerNotRunningError
from app.core.idempotency import IdempotencyKey
from app.core.persistence.unit_of_work import UnitOfWork
from app.core.settings_store import effective_startup_timeout
from app.modules.server.application.lifecycle_lock import (
    LifecycleRecoveryRequiredError,
    get_lifecycle_lease_manager,
)
from app.modules.server.application.runtime_ownership import _port_is_listening, _wait_for_port_free
from app.modules.server.application.supervisor import RuntimeSupervisor
from app.modules.server.domain.aggregate import Server, ServerStatus
from app.modules.server.domain.value_objects import (
    build_server_handle,
    default_provider_for_platform,
)
from app.modules.server.infrastructure.providers import provider_factory
from app.modules.server.infrastructure.providers.base import ServerRuntimeStatus
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import ServerId

logger = logging.getLogger(__name__)
_ACTIVE = {ServerStatus.RUNNING, ServerStatus.STARTING, ServerStatus.STOPPING}
_EXITED = {ServerRuntimeStatus.STOPPED, ServerRuntimeStatus.EXITED_ERROR}
_PROVIDER_CALL_TIMEOUT = 50.0
_FORCE_STOP_TIMEOUT = 15.0


def is_stop_confirmed(result: CommandResult | None) -> bool:
    return bool(
        result is not None
        and result.success
        and isinstance(result.data, dict)
        and result.data.get("stop_confirmed") is True
        and not result.data.get("warnings")
        and not result.data.get("provider_errors")
    )


@dataclass(frozen=True)
class PinnedDockerStop:
    """Versioning's Docker-verified stop, bound to the leased runtime identity."""

    expected_external_id: str
    stop: Callable[[], Awaitable[bool]]


class StopServerCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    server_id: str
    reason: str = ""
    force: bool = False
    pinned_docker_stop: PinnedDockerStop | None = Field(default=None, exclude=True, repr=False)


class StopServerHandler(CommandHandler[StopServerCommand]):
    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    async def handle(self, command: StopServerCommand) -> CommandResult:
        manager = get_lifecycle_lease_manager()
        sid = command.server_id
        async with manager.acquire(sid, holder="stop") as lease:
            server_id = ServerId(sid)
            pinned = command.pinned_docker_stop
            async with UnitOfWork(self._event_bus) as uow:
                repo = SQLServerRepository(uow.session)
                server = await repo.get(server_id)
                initial_status = server.status
                provider_type = server.runtime.provider or default_provider_for_platform()
                directory = server.deployment.server_directory() if server.deployment else None
                handle = build_server_handle(server, provider_type, server_dir=directory)
                if pinned and (
                    provider_type != "docker" or handle.external_id != pinned.expected_external_id
                ):
                    raise ConflictError(
                        f"Server '{sid}' runtime handle changed before maintenance stop"
                    )
                if initial_status not in _ACTIVE:
                    raise ServerNotRunningError(sid)
                if initial_status != ServerStatus.STOPPING:
                    server.stop(reason=command.reason)
                    await repo.save(server)
                    for event in server.collect_events():
                        uow.add_event(event)
                    await uow.commit()

            await RuntimeSupervisor.stop_for(sid)
            await manager.assert_current(lease)
            provider = provider_factory.get(provider_type)
            runtime_verified = False
            save_verified = False
            port_verified = provider_type == "docker"
            status = ServerRuntimeStatus.UNKNOWN
            failure = "Cannot verify stop: server has no runtime handle"
            delivery_unknown = initial_status == ServerStatus.STOPPING and not command.force
            if pinned or handle.external_id:
                try:
                    async with asyncio.timeout(
                        _FORCE_STOP_TIMEOUT if command.force else _PROVIDER_CALL_TIMEOUT
                    ):
                        if pinned and not delivery_unknown:
                            runtime_verified = await pinned.stop()
                            if runtime_verified:
                                status = ServerRuntimeStatus.STOPPED
                        else:
                            if not delivery_unknown:
                                stop_handle = handle
                                if (
                                    provider_type == "docker"
                                    and initial_status == ServerStatus.STARTING
                                    and not command.force
                                ):
                                    stop_handle = replace(
                                        handle, metadata={**handle.metadata, "cancel_boot": True}
                                    )
                                save_verified = await provider.stop(
                                    stop_handle, force=command.force
                                ) is True
                            status = await provider.status(handle)
                            runtime_verified = status in _EXITED
                    if not runtime_verified:
                        failure = f"Runtime exit not confirmed ({status.value})"
                except TimeoutError as exc:
                    if pinned:
                        raise
                    # The daemon may have accepted a mutation even when its CLI timed out.
                    raise LifecycleRecoveryRequiredError(sid) from exc
                except Exception as exc:
                    if pinned or isinstance(exc, LifecycleRecoveryRequiredError):
                        raise
                    failure = str(exc)
                    delivery_unknown = getattr(exc, "details", {}).get("delivery") == "unknown"
                    try:
                        async with asyncio.timeout(5):
                            status = await provider.status(handle)
                        runtime_verified = status in _EXITED
                    except Exception:
                        status = ServerRuntimeStatus.UNKNOWN

            if provider_type != "docker":
                port = handle.metadata["port"]
                port_verified = not port or await asyncio.to_thread(
                    lambda: not _port_is_listening(port) or _wait_for_port_free(port, timeout=5)
                )
                if not port_verified:
                    failure = f"Port {port} is still listening after stop"

            confirmed = runtime_verified and port_verified
            await manager.assert_current(lease)
            async with UnitOfWork(self._event_bus) as uow:
                repo = SQLServerRepository(uow.session)
                current = await repo.get(server_id)
                current_handle = build_server_handle(current, provider_type, server_dir=directory)
                if current.status != ServerStatus.STOPPING or current_handle != handle:
                    raise LifecycleRecoveryRequiredError(sid)
                if confirmed:
                    current.mark_stopped()
                elif (
                    not delivery_unknown
                    and not pinned
                    and status
                    in (
                        ServerRuntimeStatus.RUNNING,
                        ServerRuntimeStatus.PAUSED,
                    )
                ):
                    if initial_status == ServerStatus.STARTING:
                        current.revert_to_starting()
                    else:
                        current.revert_to_running()
                else:
                    current.mark_stop_unknown(reason=failure)
                await repo.save(current)
                for event in current.collect_events():
                    uow.add_event(event)
                await uow.commit()

            if current.status in (ServerStatus.RUNNING, ServerStatus.STARTING):
                RuntimeSupervisor.start_for(
                    server=current,
                    provider=provider,
                    handle=handle,
                    repo_get=sql_get_server,
                    repo_save=lambda s: sql_save_server(s, self._event_bus),
                    startup_timeout=effective_startup_timeout(current.startup_timeout_seconds),
                )
            warnings = [] if confirmed else [failure]
            return CommandResult(
                success=confirmed,
                error=None if confirmed else failure,
                error_code=None
                if confirmed
                else (
                    "SERVER_STOP_FAILED"
                    if current.status != ServerStatus.STOPPING
                    else "SERVER_STOP_UNCONFIRMED"
                ),
                data={
                    "server_id": sid,
                    "status": current.status.value,
                    "stop_confirmed": confirmed,
                    "runtime_verified": runtime_verified,
                    "save_confirmed": confirmed
                    and save_verified
                    and not command.force
                    and status == ServerRuntimeStatus.STOPPED,
                    "port_verified": port_verified,
                    "warnings": warnings,
                    "provider_errors": warnings,
                },
            )


async def sql_get_server(sid: ServerId) -> Server:
    async with UnitOfWork() as uow:
        return await SQLServerRepository(uow.session).get(sid)


async def sql_save_server(server: Server, event_bus: EventBus) -> None:
    async with UnitOfWork(event_bus) as uow:
        await SQLServerRepository(uow.session).save(server)
        for event in server.collect_events():
            uow.add_event(event)
        await uow.commit()
