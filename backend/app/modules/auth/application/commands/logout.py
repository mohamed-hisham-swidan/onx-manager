from __future__ import annotations

import json
from datetime import UTC, datetime

from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.event_bus import EventBus
from app.core.persistence.unit_of_work import UnitOfWork
from app.modules.auth.infrastructure.audit import AuditLogger
from app.modules.auth.infrastructure.sessions import (
    resolve_session_from_cookies,
    revoke_sessions,
)


def _ensure_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(UTC)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class LogoutCommand(Command):
    access_token: str = ""
    refresh_token: str = ""
    ip_address: str = ""
    user_agent: str | None = None
    now: datetime | None = None


class LogoutHandler(CommandHandler[LogoutCommand]):
    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    async def handle(self, command: LogoutCommand) -> CommandResult:
        now_utc = _ensure_utc(command.now)

        async with UnitOfWork(self._event_bus) as uow:
            resolved = await resolve_session_from_cookies(
                uow.session,
                access_token=command.access_token,
                refresh_token=command.refresh_token,
            )
            if resolved is not None:
                session_id, user_id = resolved
                affected = await revoke_sessions(
                    uow.session,
                    user_id,
                    now=now_utc,
                    only_session_id=session_id,
                )
                if affected:
                    audit = AuditLogger(uow.session)
                    await audit.log(
                        action="auth.logout",
                        actor_type="user",
                        actor_id=user_id,
                        resource_type="session",
                        resource_id=session_id,
                        outcome="success",
                        new_value=json.dumps({"revoked_sessions": len(affected)}),
                        ip_address=command.ip_address or None,
                        user_agent=command.user_agent,
                    )
                await uow.commit()
                if affected:
                    from app.websocket.endpoint import disconnect_session_ids

                    await disconnect_session_ids(affected)

        return CommandResult(
            success=True,
            data={"authenticated": False, "logged_out": True},
        )
