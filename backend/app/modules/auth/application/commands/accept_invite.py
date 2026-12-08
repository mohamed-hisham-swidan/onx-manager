from __future__ import annotations

import hashlib
import uuid

from app.api.errors import record_redacted_auth_audit
from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.event_bus import EventBus
from app.core.exceptions import ConflictError, InvalidValueError
from app.core.persistence.unit_of_work import UnitOfWork
from app.core.security import hash_password
from app.modules.auth.application.access_policy import (
    ensure_canonical_role,
    resolve_invite_policy,
)
from app.modules.auth.domain.aggregate import User
from app.modules.auth.infrastructure.repository import SQLInvitationRepository, SQLUserRepository
from app.modules.server.infrastructure.repository import SQLServerMembershipRepository
from app.modules.shared.value_objects import EmailAddress, UserId, Username


class AcceptInviteCommand(Command):
    token: str
    username: str | None = None
    email: str | None = None
    password: str
    display_name: str | None = None
    ip_address: str | None = None
    user_agent: str | None = None


class AcceptInviteHandler(CommandHandler[AcceptInviteCommand]):
    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    async def handle(self, command: AcceptInviteCommand) -> CommandResult:
        if len(command.password) < 8:
            raise InvalidValueError(
                "password", "[redacted]", "Password must be at least 8 characters"
            )

        raw_username = (command.username or command.email or "").strip()
        try:
            username_vo = Username(raw_username)
        except ValueError as e:
            raise InvalidValueError("username", raw_username, str(e)) from e

        raw_email = command.email.strip() if command.email and command.email.strip() else None
        email_vo: EmailAddress | None = None
        if raw_email is not None:
            try:
                email_vo = EmailAddress(raw_email)
            except ValueError as e:
                raise InvalidValueError("email", raw_email, str(e)) from e

        raw_token = (command.token or "").strip()
        if not raw_token:
            raise InvalidValueError(
                "token", "[redacted]", "Invalid, expired, or revoked invitation token"
            )

        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

        async with UnitOfWork(self._event_bus) as uow:
            invite_repo = SQLInvitationRepository(uow.session)
            # First write by token digest acquires the SQLite writer lock before any read snapshot.
            invitation = await invite_repo.atomic_consume_by_token_hash(token_hash)
            if invitation is None:
                raise InvalidValueError(
                    "token", "[redacted]", "Invalid, expired, or revoked invitation token"
                )

            if invitation.email:
                effective_email = raw_email or ""
                if effective_email.lower() != invitation.email.lower():
                    raise InvalidValueError(
                        "email",
                        "[redacted]",
                        "Invitation email does not match token destination",
                    )

            user_repo = SQLUserRepository(uow.session)
            if await user_repo.get_by_username(str(username_vo)):
                raise ConflictError("Username already registered")
            if email_vo is not None and await user_repo.get_by_email(str(email_vo)):
                raise ConflictError("Email already registered")

            target_role, server_ids, all_servers, denied_caps = resolve_invite_policy(
                global_role=invitation.global_role,
                server_role=invitation.server_role,
                server_id=invitation.server_id,
                server_ids=invitation.server_ids,
                all_servers_access=invitation.all_servers_access,
                denied_permissions=invitation.denied_permissions,
            )

            assigned_role = await ensure_canonical_role(user_repo, target_role)

            resolved_display = (command.display_name or "").strip() or str(username_vo)
            user = User.create(
                user_id=UserId(uuid.uuid4().hex),
                username=str(username_vo),
                email=email_vo,
                password_hash=hash_password(command.password),
                display_name=resolved_display,
                denied_permissions=denied_caps,
                all_servers_access=all_servers,
            )
            user.add_role(assigned_role)
            await user_repo.save(user)

            if server_ids and target_role in ("server_admin", "viewer"):
                mem_repo = SQLServerMembershipRepository(uow.session)
                mem_role = "server_admin" if target_role == "server_admin" else "viewer"
                await mem_repo.replace_memberships_for_user(
                    str(user.user_id), server_ids, mem_role
                )

            for event in user.collect_events():
                uow.add_event(event)

            await record_redacted_auth_audit(
                uow.session,
                action="auth.invite.accepted",
                actor_type="user",
                actor_id=str(user.user_id),
                resource_type="invitation",
                resource_id=invitation.invitation_id,
                outcome="success",
                ip_address=command.ip_address,
                user_agent=command.user_agent,
                metadata={
                    "username": user.username,
                    "role": target_role,
                    "server_count": len(server_ids),
                    "use_count": invitation.use_count,
                    "max_uses": invitation.max_uses,
                },
            )

            await uow.commit()

        return CommandResult(
            success=True,
            data={
                "success": True,
                "message": "Invitation accepted successfully. Please sign in.",
                "user_id": str(user.user_id),
                "username": user.username,
                "display_name": user.display_name,
                "requires_login": True,
            },
        )
