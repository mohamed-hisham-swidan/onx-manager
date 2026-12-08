from __future__ import annotations

import contextlib
import uuid
from datetime import UTC, datetime

from sqlalchemy import update

from app.api.errors import record_redacted_auth_audit
from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.event_bus import EventBus
from app.core.exceptions import ConflictError, InvalidValueError, NotFoundError
from app.core.local_auth import LOCAL_ADMIN_USER_ID, LOCAL_ADMIN_USERNAME
from app.core.persistence.unit_of_work import UnitOfWork
from app.core.security import hash_password
from app.modules.auth.domain.aggregate import Role, User
from app.modules.auth.infrastructure.models import RefreshTokenModel
from app.modules.auth.infrastructure.repository import (
    SQLSystemStateRepository,
    SQLUserRepository,
)
from app.modules.auth.infrastructure.sessions import revoke_sessions
from app.modules.shared.value_objects import (
    EmailAddress,
    Permission,
    RoleId,
    UserId,
    Username,
)
from app.websocket.endpoint import disconnect_ambient_local_sockets, disconnect_user_sessions


class ConfigureCredentialsCommand(Command):
    actor_user_id: str
    username: str
    password: str
    display_name: str | None = None
    email: str | None = None
    ip_address: str | None = None
    user_agent: str | None = None


class ConfigureCredentialsHandler(CommandHandler[ConfigureCredentialsCommand]):
    """Upgrade a passwordless local-admin account to explicit username + password auth."""

    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    async def handle(self, command: ConfigureCredentialsCommand) -> CommandResult:
        if len(command.password) < 8:
            raise InvalidValueError(
                "password", "[redacted]", "Password must be at least 8 characters"
            )

        try:
            username_vo = Username(command.username)
        except ValueError as e:
            raise InvalidValueError("username", command.username, str(e)) from e

        email_vo: EmailAddress | None = None
        if command.email and command.email.strip():
            try:
                email_vo = EmailAddress(command.email.strip())
            except ValueError as e:
                raise InvalidValueError("email", command.email, str(e)) from e

        now_utc = datetime.now(UTC)
        revoked_session_ids: list[str] = []
        target_disconnect_ids: list[str] = []

        async with UnitOfWork(self._event_bus) as uow:
            sys_repo = SQLSystemStateRepository(uow.session)
            state = await sys_repo.get_with_lock("default")
            if state.password_configured:
                raise ConflictError("Owner credentials are already configured")

            user_repo = SQLUserRepository(uow.session)
            user: User | None = None
            for candidate_id in dict.fromkeys([command.actor_user_id, LOCAL_ADMIN_USER_ID]):
                if not candidate_id:
                    continue
                try:
                    user = await user_repo.get(UserId(candidate_id))
                    break
                except NotFoundError:
                    continue
            if user is None:
                user = await user_repo.get_by_username(LOCAL_ADMIN_USERNAME)

            other_by_username = await user_repo.get_by_username(str(username_vo))
            if other_by_username is not None and (
                user is None or str(other_by_username.user_id) != str(user.user_id)
            ):
                raise ConflictError("Username already registered")

            if email_vo is not None:
                other_by_email = await user_repo.get_by_email(str(email_vo))
                if other_by_email is not None and (
                    user is None or str(other_by_email.user_id) != str(user.user_id)
                ):
                    raise ConflictError("Email already registered")

            owner_role = await user_repo.get_role_by_name("owner")
            if owner_role is None:
                owner_role = Role(
                    role_id=RoleId(uuid.uuid4().hex),
                    name="owner",
                    permissions=[Permission("admin", "full"), Permission("global", "*")],
                    description="Instance Owner",
                )
                await user_repo.save_role(owner_role)

            resolved_display = (command.display_name or "").strip() or str(username_vo)
            if user is None:
                user = User.create(
                    user_id=UserId(LOCAL_ADMIN_USER_ID),
                    username=str(username_vo),
                    email=email_vo,
                    password_hash=hash_password(command.password),
                    display_name=resolved_display,
                )
                user.add_role(owner_role)
            else:
                user.set_username(str(username_vo))
                user.set_password_hash(hash_password(command.password))
                user.set_display_name(resolved_display)
                user.set_email(email_vo)
                if not any(r.name == "owner" for r in user.roles):
                    user.add_role(owner_role)

            await user_repo.save(user)
            state.mark_password_configured()
            await sys_repo.save(state)

            for event in user.collect_events():
                uow.add_event(event)

            # Revoke all existing durable browser sessions and any legacy refresh tokens.
            target_disconnect_ids = list(
                dict.fromkeys(
                    uid
                    for uid in (str(user.user_id), command.actor_user_id, LOCAL_ADMIN_USER_ID)
                    if uid
                )
            )
            for uid in target_disconnect_ids:
                affected = await revoke_sessions(uow.session, uid, now=now_utc)
                revoked_session_ids.extend(affected)

            await uow.session.execute(
                update(RefreshTokenModel)
                .where(
                    RefreshTokenModel.user_id.in_(target_disconnect_ids),
                    RefreshTokenModel.session_id.is_(None),
                    RefreshTokenModel.is_revoked.is_(False),
                )
                .values(is_revoked=True, revoked_at=now_utc, updated_at=now_utc)
                .execution_options(synchronize_session=False)
            )

            await record_redacted_auth_audit(
                uow.session,
                action="setup.credentials.configured",
                actor_type="user",
                actor_id=str(user.user_id),
                resource_type="user",
                resource_id=str(user.user_id),
                outcome="success",
                ip_address=command.ip_address,
                user_agent=command.user_agent,
                metadata={
                    "username": user.username,
                    "revoked_sessions": len(revoked_session_ids),
                },
            )

            await uow.commit()

        # Invalidate ambient Local WS and any connected user sockets AFTER commit.
        await disconnect_ambient_local_sockets()
        for uid in target_disconnect_ids:
            with contextlib.suppress(Exception):
                await disconnect_user_sessions(
                    uid,
                    reason="Owner credentials configured; please sign in",
                )

        return CommandResult(
            success=True,
            data={
                "success": True,
                "message": "Credentials configured successfully. Please sign in.",
                "initialized": True,
                "user_id": str(user.user_id),
                "username": user.username,
                "display_name": user.display_name,
                "password_configured": True,
                "requires_login": True,
                "revoked_sessions": len(revoked_session_ids),
            },
        )
