from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel

from app.core.event_bus import EventBus
from app.core.exceptions import ConflictError, ServerNotFoundError
from app.core.persistence.unit_of_work import UnitOfWork
from app.modules.server.application.commands.stop_server import StopServerCommand, StopServerHandler
from app.modules.server.application.lifecycle_lock import (
    LifecycleRecoveryRequiredError,
    ServerLifecycleLockTimeoutError,
    get_lifecycle_lease_manager,
)
from app.modules.server.domain.aggregate import Server, ServerStatus
from app.modules.server.domain.value_objects import build_server_handle
from app.modules.server.infrastructure.providers import provider_factory
from app.modules.server.infrastructure.providers.base import ServerRuntimeStatus
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import ServerId

logger = logging.getLogger(__name__)
_ACTIVE = {ServerStatus.RUNNING, ServerStatus.STARTING, ServerStatus.STOPPING}
_PREVIEW_TTL = 300.0


class DrainTarget(BaseModel):
    server_id: str
    server_name: str
    status: str


class DrainPreview(BaseModel):
    targets: list[DrainTarget]
    confirmation: str


class DrainOutcome(BaseModel):
    server_id: str
    server_name: str
    outcome: Literal["saved_and_exited", "already_exited", "unknown", "changed", "busy"]
    detail: str | None = None


@dataclass(frozen=True)
class _Candidate:
    target: DrainTarget
    runtime_identity: tuple[str, str, int | None, int | None]

    @classmethod
    def from_server(cls, server: Server) -> _Candidate:
        runtime = server.runtime
        return cls(
            DrainTarget(
                server_id=str(server.id), server_name=server.name, status=server.status.value
            ),
            (runtime.provider, runtime.external_id, runtime.pid, runtime.start_time),
        )


@dataclass(frozen=True)
class _Preview:
    confirmation: str
    expires_at: float
    targets: tuple[_Candidate, ...]


class RuntimeDrainService:
    """Owner-confirmed drain of the registered main server runtimes, never an escalation."""

    def __init__(self) -> None:
        self._previews: dict[str, _Preview] = {}
        self._slots = asyncio.Semaphore(4)

    async def preview(self, actor: str) -> DrainPreview:
        async with UnitOfWork() as uow:
            servers = await SQLServerRepository(uow.session).list()
        targets = tuple(
            _Candidate.from_server(server)
            for server in sorted(servers, key=lambda item: (item.name.casefold(), str(item.id)))
            if server.status in _ACTIVE
        )
        now = time.monotonic()
        for key, preview in tuple(self._previews.items()):
            if preview.expires_at <= now:
                del self._previews[key]
        confirmation = secrets.token_urlsafe(32)
        self._previews[actor] = _Preview(confirmation, now + _PREVIEW_TTL, targets)
        return DrainPreview(targets=[c.target for c in targets], confirmation=confirmation)

    async def execute(self, actor: str, confirmation: str, events: EventBus) -> list[DrainOutcome]:
        preview = self._previews.get(actor)
        if (
            preview is None
            or preview.expires_at <= time.monotonic()
            or not secrets.compare_digest(confirmation.encode(), preview.confirmation.encode())
        ):
            raise ConflictError(
                "Drain confirmation expired or changed; preview the target set again"
            )
        del self._previews[actor]
        logger.info(
            "Safe drain confirmed by actor=%s for %d main runtimes", actor, len(preview.targets)
        )
        return await asyncio.gather(
            *(self._drain(candidate, events) for candidate in preview.targets)
        )

    async def _drain(self, candidate: _Candidate, events: EventBus) -> DrainOutcome:
        target = candidate.target
        sid = target.server_id
        base = {"server_id": sid, "server_name": target.server_name}
        manager = get_lifecycle_lease_manager()
        async with self._slots:
            try:
                async with manager.acquire(sid, holder="safe-drain", wait_timeout=0):
                    async with UnitOfWork() as uow:
                        server = await SQLServerRepository(uow.session).get(ServerId(sid))
                    current = _Candidate.from_server(server)
                    if current.runtime_identity != candidate.runtime_identity:
                        return DrainOutcome(
                            **base, outcome="changed", detail="Runtime changed since preview"
                        )
                    handle = build_server_handle(server, server.runtime.provider)
                    if not handle.external_id:
                        return DrainOutcome(
                            **base, outcome="unknown", detail="No authoritative runtime handle"
                        )
                    provider = provider_factory.get(handle.provider)
                    async with asyncio.timeout(5):
                        observed = await provider.status(handle)
                    if observed == ServerRuntimeStatus.STOPPED:
                        if server.status in _ACTIVE:
                            await StopServerHandler(events).handle(
                                StopServerCommand(server_id=sid, reason="safe drain")
                            )
                        return DrainOutcome(**base, outcome="already_exited")
                    if server.status not in _ACTIVE:
                        return DrainOutcome(
                            **base, outcome="changed", detail="Server changed since preview"
                        )
                    result = await StopServerHandler(events).handle(
                        StopServerCommand(server_id=sid, reason="safe drain")
                    )
                    if result.success and result.data.get("save_confirmed") is True:
                        return DrainOutcome(**base, outcome="saved_and_exited")
                    return DrainOutcome(
                        **base,
                        outcome="unknown",
                        detail=result.error or "Runtime exited without a verified save",
                    )
            except ServerLifecycleLockTimeoutError:
                return DrainOutcome(
                    **base, outcome="busy", detail="Another lifecycle operation is active"
                )
            except ServerNotFoundError:
                return DrainOutcome(**base, outcome="changed", detail="Server no longer exists")
            except LifecycleRecoveryRequiredError as exc:
                return DrainOutcome(**base, outcome="unknown", detail=str(exc))
            except Exception:
                logger.exception("Safe drain for server %s could not verify save and exit", sid)
                return DrainOutcome(
                    **base, outcome="unknown", detail="Could not verify runtime save and exit"
                )
