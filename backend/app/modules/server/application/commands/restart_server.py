from __future__ import annotations

from pydantic import Field

from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.event_bus import EventBus
from app.core.exceptions import MergeConflictError
from app.core.idempotency import IdempotencyKey
from app.modules.server.application.branch_settings import auto_merge_pending_settings_on_restart
from app.modules.server.application.commands.start_server import (
    StartServerCommand,
    StartServerHandler,
)
from app.modules.server.application.commands.stop_server import (
    StopServerCommand,
    StopServerHandler,
    is_stop_confirmed,
)
from app.modules.server.application.lifecycle_lock import get_lifecycle_lease_manager
from app.modules.versioning.infrastructure.refresh_journal import assert_no_unresolved_refresh


class RestartServerCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    server_id: str
    start_on_last_commit: bool = False
    # Internal refresh/rollback journal exemption; never accepted by REST.
    allow_journal_id: str | None = None


class RestartServerHandler(CommandHandler[RestartServerCommand]):
    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    async def handle(self, command: RestartServerCommand) -> CommandResult:
        sid = command.server_id
        manager = get_lifecycle_lease_manager()
        async with manager.acquire(sid, holder="restart") as lease:
            await assert_no_unresolved_refresh(sid, allow_journal_id=command.allow_journal_id)
            stopped = await StopServerHandler(self._event_bus).handle(
                StopServerCommand(server_id=sid, reason="restart")
            )
            if not is_stop_confirmed(stopped):
                return CommandResult(
                    success=False, error=stopped.error, error_code="RESTART_STOP_FAILED",
                    data={"stop_errors": (stopped.data or {}).get("provider_errors", [])},
                )
            await manager.assert_current(lease)
            try:
                if not command.start_on_last_commit:
                    await auto_merge_pending_settings_on_restart(sid, event_bus=self._event_bus)
            except MergeConflictError as exc:
                return CommandResult(
                    success=False, error=f"Pending settings auto-merge conflict: {exc}",
                    error_code="MERGE_CONFLICT",
                )
            return await StartServerHandler(self._event_bus).handle(
                StartServerCommand(
                    server_id=sid, allow_journal_id=command.allow_journal_id,
                    start_on_last_commit=command.start_on_last_commit,
                )
            )
