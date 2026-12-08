from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from pydantic import Field

from app.api.deps import _api_key_satisfies_server_actions
from app.api.errors import record_redacted_auth_audit
from app.core.authorization import (
    ROLE_ADMIN,
    ROLE_OWNER,
    ROLE_SERVER_ADMIN,
    authorize_server_action,
    load_user_auth_context,
    load_user_model_with_roles,
    normalize_denied_permissions,
)
from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.event_bus import EventBus
from app.core.exceptions import InvalidValueError, PermissionDenied
from app.core.persistence.unit_of_work import UnitOfWork
from app.modules.auth.application.access_policy import resolve_invite_policy
from app.modules.auth.domain.aggregate import Invitation
from app.modules.auth.infrastructure.repository import SQLInvitationRepository
from app.modules.server.infrastructure.repository import SQLServerRepository


class CreateInviteCommand(Command):
    creator_id: str
    email: str | None = None
    role: str | None = None
    global_role: str | None = None
    server_id: str | None = None
    server_ids: list[str] = Field(default_factory=list)
    server_role: str | None = None
    all_servers_access: bool = False
    denied_permissions: list[str] = Field(default_factory=list)
    max_uses: int = 1
    expires_in_hours: int | None = 48
    # Explicit presented credential / delegation ceiling (never re-derived solely from DB Owner)
    caller_auth_type: str | None = None
    caller_roles: list[str] | None = None
    caller_global_role: str | None = None
    caller_permissions: list[str] | None = None
    caller_denied_permissions: list[str] | None = None
    caller_is_owner: bool | None = None
    caller_all_servers_access: bool | None = None
    caller_server_memberships: dict[str, str] | None = None
    caller_owned_server_ids: list[str] | None = None
    ip_address: str | None = None
    user_agent: str | None = None


class CreateInviteHandler(CommandHandler[CreateInviteCommand]):
    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    async def handle(self, command: CreateInviteCommand) -> CommandResult:
        if command.max_uses < 1 or command.max_uses > 1000:
            raise InvalidValueError(
                "max_uses", command.max_uses, "max_uses must be between 1 and 1000"
            )
        if command.expires_in_hours is not None and (
            command.expires_in_hours < 1 or command.expires_in_hours > 24 * 365
        ):
            raise InvalidValueError(
                "expires_in_hours",
                command.expires_in_hours,
                "expires_in_hours must be between 1 and 8760",
            )

        target_role, merged_server_ids, effective_all_servers, denied_caps = (
            resolve_invite_policy(
                role=command.role,
                global_role=command.global_role,
                server_role=command.server_role,
                server_id=command.server_id,
                server_ids=command.server_ids,
                all_servers_access=command.all_servers_access,
                denied_permissions=command.denied_permissions,
            )
        )

        raw_secret = secrets.token_urlsafe(24)
        raw_token = f"mcis_{raw_secret}"
        token_prefix = raw_token[:10]
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

        expires_at = (
            datetime.now(UTC) + timedelta(hours=command.expires_in_hours)
            if command.expires_in_hours
            else None
        )

        invitation_id = f"inv_{uuid.uuid4().hex}"
        legacy_server_role = (
            "server_admin"
            if target_role == "server_admin"
            else ("viewer" if target_role == "viewer" else None)
        )

        invitation = Invitation(
            invitation_id=invitation_id,
            token_hash=token_hash,
            token_prefix=token_prefix,
            creator_id=command.creator_id,
            email=command.email,
            global_role=target_role,
            server_id=merged_server_ids[0] if merged_server_ids else None,
            server_role=legacy_server_role,
            server_ids=merged_server_ids,
            denied_permissions=denied_caps,
            all_servers_access=effective_all_servers,
            max_uses=command.max_uses,
            expires_at=expires_at,
        )

        async with UnitOfWork(self._event_bus) as uow:
            creator_model = (
                await load_user_model_with_roles(uow.session, command.creator_id)
                if command.creator_id
                else None
            )
            if creator_model is None or not creator_model.is_active:
                raise PermissionDenied("Invalid, inactive, or missing invitation creator")

            live_ctx = await load_user_auth_context(uow.session, creator_model)
            live_role = str(live_ctx["global_role"]).lower()
            live_perms = set(live_ctx["permissions"])
            live_denied = set(live_ctx["denied_permissions"])
            live_is_owner = (
                bool(live_ctx.get("is_owner_db"))
                and live_role == ROLE_OWNER
                and bool(live_perms & {"global:*", "global.*"})
            )
            live_is_admin = live_is_owner or live_role == ROLE_ADMIN or "admin:full" in live_perms

            has_presented = any(
                val is not None
                for val in (
                    command.caller_auth_type,
                    command.caller_roles,
                    command.caller_global_role,
                    command.caller_permissions,
                    command.caller_is_owner,
                )
            )
            is_api_key = (command.caller_auth_type or "").strip().lower() == "api_key"
            presented_perms = (
                set(command.caller_permissions)
                if command.caller_permissions is not None
                else set(live_perms)
            )
            presented_roles = (
                {str(r).strip().lower() for r in command.caller_roles}
                if command.caller_roles is not None
                else set(live_ctx.get("roles", []))
            )
            presented_global_role = (
                command.caller_global_role.strip().lower()
                if command.caller_global_role is not None
                else live_role
            )
            presented_has_global_wildcard = bool(presented_perms & {"global:*", "global.*"})

            if has_presented:
                if is_api_key:
                    # A restricted Owner key never inherits undeclared Owner authority.
                    presented_is_owner = (
                        presented_has_global_wildcard
                        and (command.caller_is_owner is not False)
                    )
                else:
                    presented_is_owner = (command.caller_is_owner is not False) and (
                        presented_has_global_wildcard
                        or ROLE_OWNER in presented_roles
                        or presented_global_role == ROLE_OWNER
                    )
                presented_is_admin = presented_is_owner or (
                    "admin:full" in presented_perms
                    or (
                        not is_api_key
                        and (
                            ROLE_ADMIN in presented_roles
                            or presented_global_role == ROLE_ADMIN
                        )
                    )
                )
                presented_can_invite = presented_is_admin or ("user:write" in presented_perms)
            else:
                presented_is_owner = live_is_owner
                presented_is_admin = live_is_admin
                presented_can_invite = live_is_admin

            effective_is_owner = live_is_owner and presented_is_owner
            effective_is_admin = live_is_admin and presented_is_admin

            if not (live_is_admin and presented_can_invite):
                raise PermissionDenied("Only authorized Owners or Admins can create invitations")

            if target_role == ROLE_OWNER and not effective_is_owner:
                raise PermissionDenied(
                    "Cannot create invitation with role 'owner' without live Owner privileges"
                )

            if target_role == ROLE_ADMIN and not effective_is_admin:
                raise PermissionDenied(
                    "Cannot create invitation with role 'admin' without Admin or Owner privileges"
                )

            if effective_all_servers and not effective_is_admin:
                raise PermissionDenied(
                    "Cannot grant all-servers access without Admin or Owner privileges"
                )

            effective_denied = live_denied | set(
                normalize_denied_permissions(command.caller_denied_permissions or [])
            )
            if target_role not in (ROLE_OWNER, ROLE_ADMIN) and effective_denied:
                missing_denies = effective_denied - set(denied_caps)
                if missing_denies:
                    raise PermissionDenied(
                        "Cannot create invitation granting capabilities denied to the caller"
                    )

            if merged_server_ids:
                server_repo = SQLServerRepository(uow.session)
                required_actions = (
                    ("settings", "write") if target_role == ROLE_SERVER_ADMIN else ("view",)
                )
                caller_ctx = {
                    **live_ctx,
                    "roles": list(presented_roles),
                    "global_role": presented_global_role,
                    "permissions": list(presented_perms),
                    "denied_permissions": list(effective_denied),
                    "is_owner_db": effective_is_owner,
                    "all_servers_access": (
                        bool(command.caller_all_servers_access)
                        if command.caller_all_servers_access is not None
                        else bool(live_ctx.get("all_servers_access", False))
                    ),
                    "server_memberships": (
                        dict(command.caller_server_memberships)
                        if command.caller_server_memberships is not None
                        else dict(live_ctx.get("server_memberships") or {})
                    ),
                    "owned_server_ids": (
                        list(command.caller_owned_server_ids)
                        if command.caller_owned_server_ids is not None
                        else list(live_ctx.get("owned_server_ids") or [])
                    ),
                }
                for sid in merged_server_ids:
                    server = await server_repo.get(sid)
                    if server is None:
                        raise InvalidValueError("server_ids", sid, f"Server '{sid}' not found")
                    if not effective_is_admin:
                        if is_api_key and not _api_key_satisfies_server_actions(
                            presented_perms, sid, required_actions
                        ):
                            raise PermissionDenied(
                                f"Presented API key cannot grant access to server '{sid}'"
                            )
                        if not any(
                            authorize_server_action(
                                caller_ctx,
                                sid,
                                act,
                                server_owner_id=getattr(server, "owner_id", None),
                            )
                            for act in required_actions
                        ):
                            raise PermissionDenied(
                                f"Caller lacks permission to grant access to server '{sid}'"
                            )

            repo = SQLInvitationRepository(uow.session)
            await repo.save(invitation)

            await record_redacted_auth_audit(
                uow.session,
                action="auth.invite.created",
                actor_type="user",
                actor_id=command.creator_id,
                resource_type="invitation",
                resource_id=invitation_id,
                outcome="success",
                ip_address=command.ip_address,
                user_agent=command.user_agent,
                metadata={
                    "token_prefix": token_prefix,
                    "role": target_role,
                    "server_count": len(merged_server_ids),
                    "all_servers_access": effective_all_servers,
                    "max_uses": invitation.max_uses,
                },
            )

            await uow.commit()

        return CommandResult(
            success=True,
            data={
                "invite_id": invitation_id,
                "token": raw_token,
                "token_prefix": token_prefix,
                "email": command.email,
                "role": target_role,
                "global_role": target_role,
                "server_id": invitation.server_id,
                "server_ids": merged_server_ids,
                "server_role": legacy_server_role,
                "all_servers_access": effective_all_servers,
                "denied_permissions": denied_caps,
                "status": invitation.status.value,
                "max_uses": invitation.max_uses,
                "expires_at": expires_at.isoformat() if expires_at else None,
            },
        )
