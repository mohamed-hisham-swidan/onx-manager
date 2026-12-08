from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from pydantic import Field

from app.api.errors import record_redacted_auth_audit
from app.core.auth_utils import _intersect_api_key_permissions
from app.core.authorization import (
    ROLE_ADMIN,
    ROLE_OWNER,
    load_user_auth_context,
    load_user_model_with_roles,
)
from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.event_bus import EventBus
from app.core.exceptions import InvalidValueError, PermissionDenied
from app.core.persistence.unit_of_work import UnitOfWork
from app.core.security import generate_api_key, hash_api_key
from app.modules.auth.domain.aggregate import ApiKey
from app.modules.auth.infrastructure.repository import SQLUserRepository
from app.modules.shared.value_objects import ApiKeyId, Permission, UserId

MAX_API_KEY_LIFETIME = timedelta(days=365)

# Exact canonical resource:action scopes aligned with contracts/permissions.yaml
# and API key runtime enforcement in app.core.auth_utils.
CANONICAL_API_KEY_SCOPES: frozenset[str] = frozenset(
    {
        "server:read",
        "server:write",
        "server:create",
        "server:start",
        "server:stop",
        "server:restart",
        "server:delete",
        "backup:read",
        "backup:create",
        "backup:restore",
        "backup:delete",
        "plugin:read",
        "plugin:install",
        "plugin:manage",
        "user:read",
        "user:write",
        "user:delete",
        "settings:read",
        "settings:write",
        "server:version:read",
        "server:version:commit",
        "server:test:execute",
        "server:test:configure",
        "server:version:branch:protect",
        "server:version:branch:bypass_protection",
        "server:history:read",
        "exposure:read",
        "exposure:manage",
        "exposure:write",
        "admin:full",
        "global:*",
    }
)


def _validate_and_parse_scopes(raw_permissions: list[str]) -> tuple[list[str], list[Permission]]:
    canonical_strs: list[str] = []
    parsed_perms: list[Permission] = []
    seen: set[str] = set()

    for raw in raw_permissions:
        if not isinstance(raw, str):
            raise InvalidValueError(
                "permissions", str(raw), "Permission scope must be a string"
            )
        if raw != raw.strip() or not raw or "," in raw:
            raise InvalidValueError(
                "permissions", raw, f"Malformed permission scope: {raw!r}"
            )
        if raw not in CANONICAL_API_KEY_SCOPES:
            raise InvalidValueError(
                "permissions", raw, f"Unknown or unsupported permission scope: {raw}"
            )
        try:
            perm_obj = Permission.parse(raw)
        except ValueError as exc:
            raise InvalidValueError(
                "permissions", raw, f"Malformed permission scope: {raw}"
            ) from exc
        if raw not in seen:
            seen.add(raw)
            canonical_strs.append(raw)
            parsed_perms.append(perm_obj)

    return canonical_strs, parsed_perms


def _validate_expires_at(expires_at: datetime | None, now_utc: datetime) -> datetime | None:
    if expires_at is None:
        return None
    if expires_at.tzinfo is None or expires_at.utcoffset() is None:
        raise InvalidValueError(
            "expires_at", "naive", "expires_at must be timezone-aware"
        )
    exp_utc = expires_at.astimezone(UTC)
    if exp_utc <= now_utc:
        raise InvalidValueError(
            "expires_at", "past", "expires_at must be in the future"
        )
    if exp_utc > now_utc + MAX_API_KEY_LIFETIME:
        raise InvalidValueError(
            "expires_at",
            "too_far",
            "expires_at cannot exceed 1 year from now",
        )
    return exp_utc


class CreateApiKeyCommand(Command):
    user_id: str
    name: str
    permissions: list[str] = Field(default_factory=list)
    expires_at: datetime | None = None
    caller_permissions: list[str] | None = None
    caller_roles: list[str] | None = None
    caller_global_role: str | None = None
    caller_denied_permissions: list[str] | None = None
    caller_auth_type: str | None = None
    caller_is_owner: bool | None = None
    ip_address: str | None = None
    user_agent: str | None = None


class CreateApiKeyHandler(CommandHandler[CreateApiKeyCommand]):
    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    async def handle(self, command: CreateApiKeyCommand) -> CommandResult:
        clean_name = (command.name or "").strip()
        if not clean_name or len(clean_name) > 128:
            raise InvalidValueError(
                "name", clean_name, "API key name must be between 1 and 128 characters"
            )

        now_utc = datetime.now(UTC)
        canonical_scopes, perms = _validate_and_parse_scopes(command.permissions)
        validated_expires_at = _validate_expires_at(command.expires_at, now_utc)

        raw_key = generate_api_key()
        prefix = raw_key[:8]
        key_hash = hash_api_key(raw_key)

        api_key = ApiKey(
            api_key_id=ApiKeyId(uuid.uuid4().hex),
            name=clean_name,
            prefix=prefix,
            key_hash=key_hash,
            permissions=perms,
            expires_at=validated_expires_at,
        )

        async with UnitOfWork(self._event_bus) as uow:
            user_model = await load_user_model_with_roles(uow.session, command.user_id)
            if user_model is None or not user_model.is_active:
                raise PermissionDenied("User account is inactive or not found")

            live_ctx = await load_user_auth_context(uow.session, user_model)
            live_role = str(live_ctx["global_role"]).lower()
            live_perms = set(live_ctx["permissions"])
            live_denied = set(live_ctx["denied_permissions"])
            live_is_owner = (
                bool(live_ctx.get("is_owner_db"))
                and live_role == ROLE_OWNER
                and bool(live_perms & {"global:*", "global.*"})
            )
            live_is_admin = live_is_owner or live_role == ROLE_ADMIN or "admin:full" in live_perms

            has_caller = any(
                val is not None
                for val in (
                    command.caller_permissions,
                    command.caller_roles,
                    command.caller_global_role,
                    command.caller_auth_type,
                    command.caller_is_owner,
                )
            )
            is_api_key_caller = (command.caller_auth_type or "").strip().lower() == "api_key"
            caller_perms = set(command.caller_permissions or [])
            caller_roles = {str(r).strip().lower() for r in (command.caller_roles or [])}
            caller_global_role = (command.caller_global_role or "").strip().lower()
            caller_has_global_wildcard = bool(caller_perms & {"global:*", "global.*"})

            # A live Owner account and the presented credential must both hold Owner scope.
            if has_caller:
                if is_api_key_caller:
                    presented_owner = (
                        caller_has_global_wildcard and (command.caller_is_owner is not False)
                    )
                else:
                    presented_owner = (command.caller_is_owner is not False) and (
                        command.caller_is_owner is True
                        or caller_has_global_wildcard
                        or ROLE_OWNER in caller_roles
                        or caller_global_role == ROLE_OWNER
                    )
                presented_admin = presented_owner or (
                    "admin:full" in caller_perms
                    or (
                        not is_api_key_caller
                        and (
                            ROLE_ADMIN in caller_roles
                            or caller_global_role == ROLE_ADMIN
                        )
                    )
                )
            else:
                presented_owner = False
                presented_admin = live_is_admin

            effective_owner = live_is_owner and presented_owner
            effective_admin = live_is_admin and presented_admin

            # Enforce both live account ceiling and presented credential ceiling.
            allowed_by_live = set(
                _intersect_api_key_permissions(
                    canonical_scopes,
                    live_role=live_role,
                    live_denied=live_denied,
                    live_effective_perms=live_perms,
                )
            )

            for scope in canonical_scopes:
                if scope == "global:*" and not effective_owner:
                    raise PermissionDenied(
                        "Only an authorized instance Owner can mint API keys with 'global:*'"
                    )
                if scope == "admin:full" and not effective_admin:
                    raise PermissionDenied(
                        "Only an authorized Owner or Admin can mint API keys with 'admin:full'"
                    )
                if scope not in allowed_by_live:
                    raise PermissionDenied(
                        f"Cannot grant API key permission '{scope}' exceeding account privileges"
                    )
                if has_caller and scope not in caller_perms:
                    if is_api_key_caller and not (
                        effective_owner or (effective_admin and "admin:full" in caller_perms)
                    ):
                        raise PermissionDenied(
                            f"Cannot grant API key permission '{scope}' "
                            "not held by caller credential"
                        )
                    if (
                        not is_api_key_caller
                        and not effective_admin
                        and command.caller_permissions is not None
                    ):
                        raise PermissionDenied(
                            f"Cannot grant API key permission '{scope}' not held by caller"
                        )

            repo = SQLUserRepository(uow.session)
            user = await repo.get(UserId(command.user_id))
            user.add_api_key(api_key)
            await repo.save(user)
            for event in user.collect_events():
                uow.add_event(event)

            await record_redacted_auth_audit(
                uow.session,
                action="auth.api_key.created",
                actor_type="user",
                actor_id=command.user_id,
                resource_type="api_key",
                resource_id=str(api_key.api_key_id),
                outcome="success",
                ip_address=command.ip_address,
                user_agent=command.user_agent,
                metadata={
                    "name": api_key.name,
                    "prefix": prefix,
                    "scope_count": len(canonical_scopes),
                    "expires_at": (
                        validated_expires_at.isoformat() if validated_expires_at else None
                    ),
                },
            )

            await uow.commit()

        return CommandResult(
            success=True,
            data={
                "api_key_id": str(api_key.api_key_id),
                "name": api_key.name,
                "prefix": prefix,
                "key": raw_key,
                "permissions": [str(p) for p in api_key.permissions],
                "expires_at": api_key.expires_at,
                "is_revoked": False,
                "created_at": api_key.created_at,
            },
        )
