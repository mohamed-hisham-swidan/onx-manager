from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import update

from app.api.errors import record_redacted_auth_audit
from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.event_bus import EventBus
from app.core.exceptions import ConflictError, InvalidValueError
from app.core.local_auth import default_bootstrap_access_mode
from app.core.persistence.unit_of_work import UnitOfWork
from app.core.security import hash_password
from app.modules.auth.domain.aggregate import AccessMode, Role, User
from app.modules.auth.infrastructure.models import RefreshTokenModel
from app.modules.auth.infrastructure.repository import SQLSystemStateRepository, SQLUserRepository
from app.modules.shared.value_objects import EmailAddress, Permission, RoleId, UserId, Username


class BootstrapInstanceCommand(Command):
    username: str | None = None
    email: str | None = None
    password: str
    display_name: str | None = None
    access_mode: str | None = None
    ip_address: str | None = None
    user_agent: str | None = None


class BootstrapInstanceHandler(CommandHandler[BootstrapInstanceCommand]):
    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    async def handle(self, command: BootstrapInstanceCommand) -> CommandResult:
        if len(command.password) < 8:
            raise InvalidValueError(
                "password", "[redacted]", "Password must be at least 8 characters"
            )

        raw_username = (command.username or command.email or "").strip()
        try:
            username_vo = Username(raw_username)
        except ValueError as e:
            raise InvalidValueError("username", raw_username, str(e)) from e

        email_vo: EmailAddress | None = None
        if command.email and command.email.strip():
            try:
                email_vo = EmailAddress(command.email.strip())
            except ValueError as e:
                raise InvalidValueError("email", command.email, str(e)) from e

        raw_mode = command.access_mode or default_bootstrap_access_mode().value
        mode_str = raw_mode.upper()
        if mode_str not in ("LOCAL", "GLOBAL"):
            raise InvalidValueError(
                "access_mode", command.access_mode, "Access mode must be LOCAL or GLOBAL"
            )

        now_utc = datetime.now(UTC)

        async with UnitOfWork(self._event_bus) as uow:
            sys_repo = SQLSystemStateRepository(uow.session)
            state = await sys_repo.get_with_lock("default")

            if state.initialized:
                raise ConflictError("Instance is already initialized")

            user_repo = SQLUserRepository(uow.session)
            if await user_repo.get_by_username(str(username_vo)):
                raise ConflictError("Username already registered")
            if email_vo is not None and await user_repo.get_by_email(str(email_vo)):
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
            user = User.create(
                user_id=UserId(uuid.uuid4().hex),
                username=str(username_vo),
                email=email_vo,
                password_hash=hash_password(command.password),
                display_name=resolved_display,
            )
            user.add_role(owner_role)
            await user_repo.save(user)

            target_mode = AccessMode.GLOBAL if mode_str == "GLOBAL" else AccessMode.LOCAL
            state.mark_initialized(access_mode=target_mode, password_configured=True)
            await sys_repo.save(state)

            # Ensure no pre-existing legacy unscoped refresh token rows remain active.
            await uow.session.execute(
                update(RefreshTokenModel)
                .where(
                    RefreshTokenModel.session_id.is_(None),
                    RefreshTokenModel.is_revoked.is_(False),
                )
                .values(is_revoked=True, revoked_at=now_utc, updated_at=now_utc)
                .execution_options(synchronize_session=False)
            )

            for event in user.collect_events():
                uow.add_event(event)

            await record_redacted_auth_audit(
                uow.session,
                action="setup.bootstrap",
                actor_type="user",
                actor_id=str(user.user_id),
                resource_type="system",
                resource_id="default",
                outcome="success",
                ip_address=command.ip_address,
                user_agent=command.user_agent,
                metadata={
                    "username": user.username,
                    "access_mode": target_mode.value,
                    "password_configured": True,
                },
            )

            await uow.commit()

        return CommandResult(
            success=True,
            data={
                "success": True,
                "message": "Instance bootstrapped successfully. Please sign in.",
                "initialized": True,
                "user_id": str(user.user_id),
                "username": user.username,
                "display_name": user.display_name,
                "access_mode": target_mode.value,
                "password_configured": True,
                "requires_login": True,
            },
        )
