from __future__ import annotations

import json
from datetime import UTC, datetime

from sqlalchemy import select

from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.event_bus import EventBus
from app.core.exceptions import AuthenticationError
from app.core.persistence.unit_of_work import UnitOfWork
from app.core.security import hash_api_key
from app.modules.auth.infrastructure.audit import AuditLogger
from app.modules.auth.infrastructure.jwt import verify_access_token
from app.modules.auth.infrastructure.models import AuthSessionModel, RefreshTokenModel
from app.modules.auth.infrastructure.sessions import revoke_sessions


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
            session_id: str | None = None
            user_id: str | None = None

            # 1. Resolve from refresh cookie (including stale/consumed rotated token for
            #    in-flight signout). Never trust an unverified caller-supplied user_id.
            if command.refresh_token:
                token_hash = hash_api_key(command.refresh_token)
                stmt = select(
                    RefreshTokenModel.session_id,
                    RefreshTokenModel.user_id,
                ).where(
                    RefreshTokenModel.token_hash == token_hash,
                    RefreshTokenModel.session_id.is_not(None),
                )
                row = (await uow.session.execute(stmt)).one_or_none()
                if row is not None and row.session_id and row.user_id:
                    session_id = str(row.session_id)
                    user_id = str(row.user_id)

            # 2. Fallback to cryptographically verified access cookie (allowing expired
            #    exp for signout, while still requiring valid RS256 signature and DB match).
            if session_id is None and command.access_token:
                try:
                    claims = verify_access_token(
                        command.access_token,
                        allow_expired=True,
                    )
                    cand_sid = str(claims.get("sid") or "").strip()
                    cand_sub = str(claims.get("sub") or "").strip()
                    if cand_sid and cand_sub:
                        sess_row = (
                            await uow.session.execute(
                                select(AuthSessionModel.id, AuthSessionModel.user_id).where(
                                    AuthSessionModel.id == cand_sid,
                                    AuthSessionModel.user_id == cand_sub,
                                )
                            )
                        ).one_or_none()
                        if sess_row is not None:
                            session_id = str(sess_row.id)
                            user_id = str(sess_row.user_id)
                except AuthenticationError:
                    pass

            if session_id is not None and user_id is not None:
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
