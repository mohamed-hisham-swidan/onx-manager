from __future__ import annotations

import json
from datetime import UTC, datetime

from app.core.authorization import (
    compute_effective_global_permissions,
    resolve_primary_role,
)
from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.event_bus import EventBus
from app.core.exceptions import AuthenticationError
from app.core.persistence.unit_of_work import UnitOfWork
from app.modules.auth.infrastructure.audit import AuditLogger
from app.modules.auth.infrastructure.jwt import (
    ACCESS_TOKEN_TTL,
    create_access_token,
)
from app.modules.auth.infrastructure.permissions import PermissionEvaluator
from app.modules.auth.infrastructure.repository import SQLUserRepository
from app.modules.auth.infrastructure.sessions import (
    RotationOutcome,
    device_name,
    rotate_session,
)
from app.modules.shared.value_objects import UserId


def _ensure_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(UTC)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class RefreshTokenCommand(Command):
    refresh_token: str
    ip_address: str = ""
    user_agent: str | None = None
    now: datetime | None = None


class RefreshTokenHandler(CommandHandler[RefreshTokenCommand]):
    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus
        self._perm_evaluator = PermissionEvaluator()

    async def handle(self, command: RefreshTokenCommand) -> CommandResult:
        now_utc = _ensure_utc(command.now)

        async with UnitOfWork(self._event_bus) as uow:
            rotation = await rotate_session(
                uow.session,
                command.refresh_token,
                now=now_utc,
            )

            if rotation.outcome == RotationOutcome.REUSE:
                audit = AuditLogger(uow.session)
                await audit.log(
                    action="auth.refresh.reuse_detected",
                    actor_type="user" if rotation.user_id else "anonymous",
                    actor_id=rotation.user_id or "unknown",
                    resource_type="session",
                    resource_id=rotation.session_id or "unknown",
                    outcome="failure",
                    new_value=json.dumps({"reason": "refresh_token_reuse"}),
                    ip_address=command.ip_address or None,
                    user_agent=command.user_agent,
                )
                # Persist family revocation and audit event before returning denial.
                await uow.commit()
                if rotation.session_id:
                    from app.websocket.endpoint import disconnect_session_ids

                    await disconnect_session_ids((rotation.session_id,))
                raise AuthenticationError("Invalid or revoked refresh token")

            if (
                rotation.outcome != RotationOutcome.ROTATED
                or rotation.session is None
                or rotation.next_raw_token is None
                or not rotation.user_id
            ):
                audit = AuditLogger(uow.session)
                await audit.log(
                    action="auth.refresh.denied",
                    actor_type="anonymous",
                    actor_id="unknown",
                    resource_type="session",
                    resource_id=rotation.session_id or "unknown",
                    outcome="failure",
                    new_value=json.dumps({"reason": "invalid_or_expired_refresh"}),
                    ip_address=command.ip_address or None,
                    user_agent=command.user_agent,
                )
                await uow.commit()
                raise AuthenticationError("Invalid or revoked refresh token")

            if not rotation.session.device_label:
                rotation.session.device_label = device_name(command.user_agent)
            repo = SQLUserRepository(uow.session)
            user = await repo.get(UserId(rotation.user_id))
            if not user.is_active:
                raise AuthenticationError("Account is deactivated")

            primary_role = resolve_primary_role([r.name for r in user.roles])
            user_perms = compute_effective_global_permissions(
                primary_role,
                denied_permissions=user.denied_permissions,
            )
            scope = ",".join(user_perms)
            access_token = create_access_token(
                user_id=str(user.user_id),
                roles=[primary_role],
                permissions=user_perms,
                scope=scope,
                ttl_seconds=ACCESS_TOKEN_TTL,
                session_id=rotation.session.id,
                now_ts=int(now_utc.timestamp()),
            )
            await uow.commit()

        return CommandResult(
            success=True,
            data={
                "access_token": access_token,
                "refresh_token": rotation.next_raw_token,
                "session_id": rotation.session.id,
                "remember_me": bool(rotation.session.remember_me),
                "expires_in": ACCESS_TOKEN_TTL,
                "idle_expires_at": rotation.session.idle_expires_at,
                "absolute_expires_at": rotation.session.absolute_expires_at,
            },
        )
