"""Emergency shutdown of one server and its managed routes."""

import asyncio
import logging
from typing import Any

from sqlalchemy import select

from app.core.command_bus import CommandBus
from app.core.event_bus import EventBus
from app.core.exceptions import ConflictError
from app.core.persistence.db import database
from app.modules.auth.infrastructure.audit import AuditLogger, AuditLogModel
from app.modules.exposure.application.commands import isolate_server_routes, routes_detached
from app.modules.server.application.commands.stop_server import StopServerCommand, is_stop_confirmed
from app.modules.server.application.lifecycle_lock import get_lifecycle_lease_manager
from app.modules.server.domain.aggregate import ServerStatus
from app.modules.server.domain.value_objects import (
    build_server_handle,
    default_provider_for_platform,
)
from app.modules.server.infrastructure.providers import provider_factory
from app.modules.server.infrastructure.providers.base import ServerRuntimeStatus
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import ServerId
from app.modules.versioning.infrastructure.branch_runtime_service import (
    _default_reconcile_docker_runner,
    interrupt_branch_start,
)
from app.modules.versioning.infrastructure.models import ServerRuntimeModel

logger = logging.getLogger(__name__)
_ACTION = "security.server.isolate"


async def _audit(server_id: str, actor_id: str, outcome: str) -> None:
    async with database.session_factory() as session:
        await AuditLogger(session).log(
            action=_ACTION,
            actor_type="user",
            actor_id=actor_id,
            resource_type="server",
            resource_id=server_id,
            outcome=outcome,
        )
        await session.commit()


async def _snapshot(server_id: str):
    async with database.session_factory() as session:
        server = await SQLServerRepository(session).get(ServerId(server_id))
        runtimes = await session.scalars(
            select(ServerRuntimeModel).where(
                ServerRuntimeModel.server_id == server_id,
                ServerRuntimeModel.status.in_(("starting", "running", "stopping")),
            )
        )
        return server, list(runtimes)


async def _branches_stopped(server_id: str) -> bool:
    try:
        rc, output = await _default_reconcile_docker_runner([
            "ps", "--quiet", "--filter", "label=com.onx-manager.role=branch-runtime",
            "--filter", f"label=com.onx-manager.server_id={server_id}",
        ])
    except (OSError, TimeoutError):
        return False
    return rc == 0 and not output.strip()


async def _stopped(server_id: str) -> bool:
    server, runtimes = await _snapshot(server_id)
    if runtimes or server.status not in (
        ServerStatus.STOPPED,
        ServerStatus.CREATED,
        ServerStatus.CRASHED,
    ):
        return False
    if not await _branches_stopped(server_id):
        return False
    if not server.runtime or not server.runtime.external_id:
        return server.status in (ServerStatus.CREATED, ServerStatus.STOPPED)
    provider = server.runtime.provider or default_provider_for_platform()
    directory = server.deployment.server_directory() if server.deployment else None
    handle = build_server_handle(server, provider, server_dir=directory)
    async with asyncio.timeout(10):
        status = await provider_factory.get(provider).status(handle)
    return status in (ServerRuntimeStatus.STOPPED, ServerRuntimeStatus.EXITED_ERROR)


async def isolation_status(server_id: str) -> bool:
    async with database.session_factory() as session:
        outcome = await session.scalar(
            select(AuditLogModel.outcome)
            .where(
                AuditLogModel.action == _ACTION,
                AuditLogModel.resource_id == server_id,
            )
            .order_by(AuditLogModel.id.desc())
            .limit(1)
        )
    return outcome == "success" and await routes_detached(server_id) and await _stopped(server_id)


async def _stop_runtimes(server_id: str, bus: CommandBus, branches: Any) -> bool:
    manager = get_lifecycle_lease_manager()
    async with manager.acquire(server_id, holder="isolate") as lease:
        server, runtimes = await _snapshot(server_id)
        confirmed = True
        if server.status in (ServerStatus.STARTING, ServerStatus.RUNNING, ServerStatus.STOPPING):
            result = await bus.send(
                StopServerCommand(
                    server_id=server_id,
                    force=True,
                    reason="Emergency network isolation",
                )
            )
            confirmed = is_stop_confirmed(result)
        for runtime in runtimes:
            try:
                if not runtime.branch_name or not server.deployment:
                    confirmed = False
                    continue
                await branches.stop_branch_runtime(
                    server_id,
                    server.deployment.server_directory(),
                    runtime.branch_name,
                    runtime_id=runtime.id,
                    emergency=True,
                )
            except Exception:
                logger.warning("Branch exit unconfirmed for server %s", server_id)
                confirmed = False
        await manager.assert_current(lease)
        return confirmed and await _stopped(server_id)


async def isolate_server(
    server_id: str,
    actor_id: str,
    bus: CommandBus,
    events: EventBus | None,
    branches: Any,
) -> None:
    interrupt_branch_start(server_id)
    await _snapshot(server_id)
    await _audit(server_id, actor_id, "requested")
    outcome = "failed"
    try:
        # Unavailable providers must not prevent a local stop, or vice versa.
        stopped, detached = await asyncio.gather(
            _stop_runtimes(server_id, bus, branches),
            isolate_server_routes(server_id, events),
            return_exceptions=True,
        )
        if (
            stopped is not True
            or detached is not True
            or not await routes_detached(server_id)
            or not await _stopped(server_id)
        ):
            raise ConflictError(
                "Isolation unconfirmed. Check runtime and managed routes, then retry."
            )
        outcome = "success"
    finally:
        await _audit(server_id, actor_id, outcome)
