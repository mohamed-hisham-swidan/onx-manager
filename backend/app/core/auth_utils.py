from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from app.core.authorization import (
    ROLE_ADMIN,
    ROLE_OWNER,
    ROLE_SERVER_ADMIN,
    ROLE_VIEWER,
    load_user_auth_context,
    load_user_model_with_roles,
    normalize_server_action,
)
from app.core.browser_authority import (
    ACCESS_COOKIE_NAME,
    REFRESH_COOKIE_NAME,
    validate_browser_cookie_request,
)
from app.core.config import AppSettings
from app.core.exceptions import AuthenticationError
from app.core.security import hash_api_key
from app.modules.auth.infrastructure.jwt import verify_access_token
from app.modules.auth.infrastructure.models import ApiKeyModel
from app.modules.auth.infrastructure.sessions import load_active_session

_SERVER_ADMIN_API_KEY_SCOPES: frozenset[str] = frozenset(
    {
        "server:read",
        "server:write",
        "server:start",
        "server:stop",
        "server:restart",
        "backup:read",
        "backup:create",
        "backup:restore",
        "backup:delete",
        "plugin:read",
        "plugin:install",
        "plugin:manage",
        "server:version:read",
        "server:version:commit",
        "server.versioning.manage",
        "exposure:read",
        "exposure:manage",
        "exposure:write",
    }
)
_VIEWER_API_KEY_SCOPES: frozenset[str] = frozenset(
    {
        "server:read",
        "backup:read",
        "plugin:read",
        "server:version:read",
        "exposure:read",
    }
)


def _ensure_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(UTC)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _permission_capability(perm: str) -> str:
    lower = perm.lower()
    if lower.startswith("backup:") or ".backup" in lower:
        return "backups"
    if lower.startswith("plugin:") or ".plugin" in lower:
        return "plugins"
    if lower.startswith("exposure:") or ".exposure" in lower:
        return "exposure"
    if "version" in lower:
        return "versioning"
    if lower in ("server:start", "server:stop", "server:restart") or lower.endswith(".power"):
        return "power"
    if ".console" in lower:
        return "console"
    if ".files" in lower:
        return "files"
    if lower == "server:write" or lower.endswith((".settings", ".write")):
        return "settings"
    return ""


def _intersect_api_key_permissions(
    raw_permissions: list[str],
    *,
    live_role: str,
    live_denied: set[str],
    live_effective_perms: set[str],
) -> list[str]:
    """Intersect API key stored permissions with the user's current live DB role & denies."""
    from app.core.authorization import _SERVER_ADMIN_ALLOWED_ACTIONS, _VIEWER_ALLOWED_ACTIONS

    if live_role == ROLE_OWNER:
        return list(raw_permissions)

    if live_role == ROLE_ADMIN:
        return [
            p
            for p in raw_permissions
            if p not in ("global:*", "global.*") and not p.startswith(("global.", "panel."))
        ]

    allowed_out: list[str] = []
    for p in raw_permissions:
        if p in (
            "admin:full",
            "global:*",
            "global.*",
            "server:*",
            "server:create",
            "server:delete",
            "user:read",
            "user:write",
            "user:delete",
            "settings:read",
            "settings:write",
        ) or p.startswith(("global.", "panel.", "user:", "settings:")):
            continue

        cap = _permission_capability(p)
        if cap and cap in live_denied:
            continue

        if live_role == ROLE_VIEWER:
            if p in live_effective_perms or p in _VIEWER_API_KEY_SCOPES:
                allowed_out.append(p)
            elif p.startswith("server."):
                action = normalize_server_action(p)
                if action in _VIEWER_ALLOWED_ACTIONS:
                    allowed_out.append(p)
        elif live_role == ROLE_SERVER_ADMIN:
            if p in live_effective_perms or p in _SERVER_ADMIN_API_KEY_SCOPES:
                allowed_out.append(p)
            elif p.startswith("server."):
                action = normalize_server_action(p)
                if action in _SERVER_ADMIN_ALLOWED_ACTIONS:
                    allowed_out.append(p)

    return allowed_out


def _is_api_key(token: str) -> bool:
    """Return True strictly for ONX API keys (``onx_...``). No legacy prefixes."""
    return token.startswith("onx_")


def _has_explicit_server_scope(user_perms: set[str]) -> bool:
    return any(
        p != "server:create"
        and p.startswith(("server.", "server:", "backup:", "plugin:", "exposure:"))
        for p in user_perms
    )


def _effective_api_key_role(
    *,
    live_role: str,
    perm_set: set[str],
    is_owner_key: bool,
) -> str:
    """Prevent a restricted Owner/Admin API key from inheriting broad global_role authority."""
    if is_owner_key:
        return ROLE_OWNER
    if live_role in (ROLE_OWNER, ROLE_ADMIN):
        if "admin:full" in perm_set or "global.servers.manage" in perm_set:
            return ROLE_ADMIN
        if perm_set - _VIEWER_API_KEY_SCOPES:
            return ROLE_SERVER_ADMIN
        return ROLE_VIEWER
    return live_role


async def resolve_bearer_token(
    token: str,
    db: AsyncSession,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Resolve ``Authorization: Bearer onx_...`` API keys only. Rejects JWTs and legacy keys."""
    if not _is_api_key(token):
        raise AuthenticationError("Bearer authentication accepts ONX API keys only")
    return await _resolve_api_key(token, db, now=now)


async def _resolve_api_key(
    token: str,
    db: AsyncSession,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    now_utc = _ensure_utc(now)
    key_hash = hash_api_key(token)
    stmt = select(ApiKeyModel).where(ApiKeyModel.key_hash == key_hash)
    result = await db.execute(stmt)
    api_key_model = result.scalar_one_or_none()
    if api_key_model is None:
        raise AuthenticationError("Invalid API key")
    if api_key_model.is_revoked:
        raise AuthenticationError("API key is revoked")
    if api_key_model.expires_at is not None:
        expires_at = _ensure_utc(api_key_model.expires_at)
        if expires_at <= now_utc:
            raise AuthenticationError("API key has expired")

    user_model = await load_user_model_with_roles(db, api_key_model.user_id)
    if user_model is None:
        raise AuthenticationError("API key owner not found")
    if not user_model.is_active:
        raise AuthenticationError("Account is deactivated")

    live_ctx = await load_user_auth_context(db, user_model)

    perms_str = api_key_model.permissions or ""
    raw_permissions = [p.strip() for p in perms_str.split(",") if p.strip()]
    live_role = live_ctx["global_role"]
    is_db_owner = live_role == ROLE_OWNER
    is_db_admin_or_owner = live_role in (ROLE_OWNER, ROLE_ADMIN)
    live_denied = set(live_ctx["denied_permissions"])
    live_effective = set(live_ctx["permissions"])

    filtered_permissions = _intersect_api_key_permissions(
        raw_permissions,
        live_role=live_role,
        live_denied=live_denied,
        live_effective_perms=live_effective,
    )
    perm_set = set(filtered_permissions)
    # Only honor Owner capability for API keys held by a live DB Owner AND explicitly scoped
    # with global:* / global.* (so a restricted Owner key never acquires broad role authority).
    is_owner_key = is_db_owner and bool(perm_set & {"global:*", "global.*"})
    is_broad_admin_key = is_db_admin_or_owner and bool(
        perm_set & {"admin:full", "global:*", "global.*", "global.servers.manage", "server:*"}
    )
    effective_role = _effective_api_key_role(
        live_role=live_role,
        perm_set=perm_set,
        is_owner_key=is_owner_key,
    )

    return {
        "user_id": user_model.id,
        "username": user_model.username,
        "display_name": user_model.display_name,
        "email": user_model.email,
        "is_active": True,
        "roles": [],
        "global_role": effective_role,
        "permissions": filtered_permissions,
        "denied_permissions": [] if is_broad_admin_key else live_ctx["denied_permissions"],
        "all_servers_access": (
            True
            if is_broad_admin_key
            else (
                False
                if (
                    is_db_admin_or_owner
                    or _has_explicit_server_scope(perm_set)
                    or not perm_set
                )
                else live_ctx["all_servers_access"]
            )
        ),
        "server_memberships": live_ctx["server_memberships"],
        "owned_server_ids": live_ctx["owned_server_ids"],
        "is_owner_db": is_owner_key,
        "scope": ",".join(filtered_permissions),
        "auth_type": "api_key",
        "auth_mode": "api_key",
        "db_resolved": True,
    }


async def resolve_cookie_session(
    access_token: str,
    db: AsyncSession,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Verify HttpOnly access cookie JWT (sid + sub) against live DB session and user."""
    if not access_token:
        raise AuthenticationError("Missing session cookie")

    now_utc = _ensure_utc(now)
    claims = verify_access_token(access_token, now_ts=now_utc.timestamp())
    user_id = str(claims.get("sub") or "").strip()
    session_id = str(claims.get("sid") or "").strip()
    if not user_id or not session_id:
        raise AuthenticationError("Invalid session token claims")

    auth_session = await load_active_session(db, session_id, now=now_utc)
    if auth_session is None or auth_session.user_id != user_id:
        raise AuthenticationError("Session expired or revoked")

    user_model = await load_user_model_with_roles(db, user_id)
    if user_model is None:
        raise AuthenticationError("User account not found")
    if not user_model.is_active:
        raise AuthenticationError("Account is deactivated")

    ctx = await load_user_auth_context(db, user_model)
    ctx["auth_type"] = "cookie"
    ctx["auth_mode"] = "cookie"
    ctx["session_id"] = auth_session.id
    ctx["remember_me"] = bool(auth_session.remember_me)
    return ctx


def store_auth_context_on_request(request: Request, ctx: dict[str, Any]) -> None:
    """Record full live DB auth context and consumer fields onto ``request.state``."""
    request.state.auth_context = ctx
    request.state.user_id = ctx["user_id"]
    request.state.roles = list(ctx.get("roles", []))
    request.state.permissions = list(ctx.get("permissions", []))
    request.state.denied_permissions = list(ctx.get("denied_permissions", []))
    request.state.all_servers_access = bool(ctx.get("all_servers_access", False))
    request.state.auth_type = ctx.get("auth_type", "")
    request.state.auth_mode = ctx.get("auth_mode", ctx.get("auth_type", ""))
    request.state.session_id = ctx.get("session_id")


async def authenticate_request(
    request: Request,
    db: AsyncSession,
    *,
    settings: AppSettings | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Single authoritative request authentication path for middleware and dependencies.

    Precedence (fail-closed, no fallback across presented credentials):
      1. ``Authorization`` header -> strictly ``Bearer onx_...`` API keys only.
      2. Browser session cookie ``onx_access`` (with authority + CSRF validation).
      3. Ambient local zero-login (only when NO credential header/cookie is presented).
    """
    if "authorization" in request.headers and "x-api-key" in request.headers:
        raise AuthenticationError("Conflicting API key headers")
    auth_header = request.headers.get("Authorization", "")
    if auth_header:
        if not auth_header.startswith("Bearer "):
            raise AuthenticationError("Missing or invalid Authorization header")
        token = auth_header.removeprefix("Bearer ").strip()
        if not token:
            raise AuthenticationError("Empty token")
        return await resolve_bearer_token(token, db, now=now)

    if "x-api-key" in request.headers:
        return await resolve_bearer_token(request.headers["x-api-key"].strip(), db, now=now)
    has_access_cookie = ACCESS_COOKIE_NAME in request.cookies
    has_refresh_cookie = REFRESH_COOKIE_NAME in request.cookies
    if has_access_cookie:
        validate_browser_cookie_request(request, settings)
        access_token = request.cookies.get(ACCESS_COOKIE_NAME, "")
        return await resolve_cookie_session(access_token, db, now=now)

    if has_refresh_cookie:
        raise AuthenticationError("Session cookie expired or missing")

    from app.core.local_auth import resolve_local_auto_auth

    client_host = request.client.host if request.client else None
    local_ctx = await resolve_local_auto_auth(
        client_host,
        request.headers,
        db,
        settings,
        connection=request,
    )
    if local_ctx is not None:
        return local_ctx

    raise AuthenticationError("Authentication required")
