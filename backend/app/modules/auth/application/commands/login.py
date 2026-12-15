from __future__ import annotations

import json
from datetime import UTC, datetime

from app.core.authorization import (
    compute_effective_global_permissions,
    resolve_primary_role,
)
from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.event_bus import EventBus
from app.core.exceptions import InvalidCredentialsError
from app.core.persistence.unit_of_work import UnitOfWork
from app.core.security import hash_password, verify_password
from app.modules.auth.infrastructure.audit import AuditLogger
from app.modules.auth.infrastructure.jwt import (
    ACCESS_TOKEN_TTL,
    create_access_token,
)
from app.modules.auth.infrastructure.permissions import PermissionEvaluator
from app.modules.auth.infrastructure.repository import SQLUserRepository
from app.modules.auth.infrastructure.sessions import (
    device_name,
    issue_session,
    resolve_session_from_cookies,
    revoke_sessions,
)

_DUMMY_PASSWORD_HASH: str | None = None


def _get_dummy_password_hash() -> str:
    global _DUMMY_PASSWORD_HASH
    if _DUMMY_PASSWORD_HASH is None:
        _DUMMY_PASSWORD_HASH = hash_password("onx-login-timing-equalizer-v1")
    return _DUMMY_PASSWORD_HASH


def _ensure_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(UTC)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class LoginCommand(Command):
    username: str = ""
    email: str | None = None
    password: str
    ip_address: str = ""
    user_agent: str | None = None
    remember_me: bool = False
    device_label: str | None = None
    prior_access_token: str = ""
    prior_refresh_token: str = ""
    now: datetime | None = None


class LoginHandler(CommandHandler[LoginCommand]):
    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus
        self._perm_evaluator = PermissionEvaluator()

    async def handle(self, command: LoginCommand) -> CommandResult:
        now_utc = _ensure_utc(command.now)
        identifier = (command.username or command.email or "").strip()

        async with UnitOfWork(self._event_bus) as uow:
            repo = SQLUserRepository(uow.session)
            user = await repo.get_by_identifier(identifier) if identifier else None

            failure_reason: str | None = None
            target_hash = _get_dummy_password_hash()
            if user is None:
                failure_reason = "invalid_credentials"
            elif not user.is_active:
                failure_reason = "account_inactive"
            elif not user.password_hash or user.password_hash.startswith("!"):
                failure_reason = "passwordless_account"
            else:
                target_hash = user.password_hash

            # Exactly one Argon2id verification at the same configured cost on every path.
            password_matches = verify_password(command.password, target_hash)
            if failure_reason is not None or not password_matches:
                reason = failure_reason or "invalid_credentials"
                audit = AuditLogger(uow.session)
                await audit.log(
                    action="auth.login.failed",
                    actor_type="user" if user is not None else "anonymous",
                    actor_id=str(user.user_id) if user is not None else "unknown",
                    resource_type="session",
                    resource_id=str(user.user_id) if user is not None else "unknown",
                    outcome="failure",
                    new_value=json.dumps({"reason": reason}),
                    ip_address=command.ip_address or None,
                    user_agent=command.user_agent,
                )
                await uow.commit()
                raise InvalidCredentialsError()

            assert user is not None
            user.record_login(ip_address=command.ip_address)
            await repo.save(user)
            for event in user.collect_events():
                uow.add_event(event)

            primary_role = resolve_primary_role([r.name for r in user.roles])
            user_perms = compute_effective_global_permissions(
                primary_role,
                denied_permissions=user.denied_permissions,
            )
            scope = ",".join(user_perms)

            superseded_sessions: tuple[str, ...] = ()
            if command.prior_refresh_token or command.prior_access_token:
                prior = await resolve_session_from_cookies(
                    uow.session,
                    access_token=command.prior_access_token,
                    refresh_token=command.prior_refresh_token,
                )
                if prior is not None:
                    prior_sid, prior_uid = prior
                    superseded_sessions = await revoke_sessions(
                        uow.session,
                        prior_uid,
                        now=now_utc,
                        only_session_id=prior_sid,
                    )

            auth_session, raw_refresh_token = await issue_session(
                uow.session,
                str(user.user_id),
                remember_me=bool(command.remember_me),
                device_label=(command.device_label or "").strip()
                or device_name(command.user_agent),
                now=now_utc,
            )

            access_token = create_access_token(
                user_id=str(user.user_id),
                roles=[primary_role],
                permissions=user_perms,
                scope=scope,
                ttl_seconds=ACCESS_TOKEN_TTL,
                session_id=auth_session.id,
                now_ts=int(now_utc.timestamp()),
            )

            audit = AuditLogger(uow.session)
            await audit.log(
                action="user.login",
                actor_type="user",
                actor_id=str(user.user_id),
                resource_type="session",
                resource_id=auth_session.id,
                outcome="success",
                new_value=json.dumps({"remember_me": bool(auth_session.remember_me)}),
                ip_address=command.ip_address or None,
                user_agent=command.user_agent,
            )

            await uow.commit()

        if superseded_sessions:
            from app.websocket.endpoint import disconnect_session_ids

            await disconnect_session_ids(superseded_sessions)

        return CommandResult(
            success=True,
            data={
                "access_token": access_token,
                "refresh_token": raw_refresh_token,
                "session_id": auth_session.id,
                "user_id": str(user.user_id),
                "username": user.username,
                "display_name": user.display_name,
                "remember_me": bool(auth_session.remember_me),
                "expires_in": ACCESS_TOKEN_TTL,
                "idle_expires_at": auth_session.idle_expires_at,
                "absolute_expires_at": auth_session.absolute_expires_at,
            },
        )
