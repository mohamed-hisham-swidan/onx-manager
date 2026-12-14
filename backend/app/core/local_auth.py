"""Local zero-login provisioning and strict fail-closed loopback enforcement."""

from __future__ import annotations

import ipaddress
import logging
import os
from collections.abc import Mapping
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import HTTPConnection

from app.core import config as config_mod
from app.core.authorization import (
    load_user_auth_context,
    load_user_model_with_roles,
)
from app.core.browser_authority import (
    has_any_proxy_headers,
    parse_sole_host,
    validate_local_ambient_request,
)
from app.core.config import AppSettings, ConfigFactory, get_panel_bind
from app.core.exceptions import NotFoundError, PasswordRequiredForExposureError
from app.core.local_capability import (
    parse_local_capability_header,
    verify_local_capability,
)
from app.modules.auth.domain.aggregate import AccessMode, Role, User
from app.modules.auth.infrastructure.repository import (
    SQLSystemStateRepository,
    SQLUserRepository,
)
from app.modules.shared.value_objects import Permission, RoleId, UserId

logger = logging.getLogger(__name__)

LOCAL_ADMIN_USER_ID = "local-admin"
LOCAL_ADMIN_USERNAME = "local-admin"
LOCAL_ADMIN_DISPLAY_NAME = "Local Admin"
PASSWORDLESS_HASH_SENTINEL = "!PASSWORDLESS_LOCAL_ONLY!"

PROXY_FORWARD_HEADERS: tuple[str, ...] = (
    "x-forwarded-for",
    "forwarded",
    "x-real-ip",
    "cf-connecting-ip",
    "true-client-ip",
    "x-client-ip",
)


def is_loopback_bind_host(host: str | None) -> bool:
    """Return True only when *host* designates a loopback-only bind target."""
    if not host:
        return False
    cleaned = host.strip().lower()
    if not cleaned:
        return False
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if cleaned == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return addr.is_loopback


def is_loopback_client_ip(host: str | None) -> bool:
    """Return True strictly when *host* is a loopback IP literal (127.0.0.0/8 or ::1)."""
    if not host:
        return False
    cleaned = host.strip()
    if not cleaned:
        return False
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return addr.is_loopback


def has_proxy_forwarding_headers(headers: Mapping[str, str]) -> bool:
    """Return True if any X-Forwarded-* or known reverse-proxy header is present."""
    return has_any_proxy_headers(headers)


def is_loopback_host_header(
    headers: Mapping[str, str],
    *,
    expected_port: int | None = None,
) -> bool:
    """Return True only when a sole, valid HTTP Host header targets loopback (and expected port)."""
    parsed = parse_sole_host(headers)
    if parsed is None:
        return False
    parsed_host, parsed_port = parsed
    if not is_loopback_bind_host(parsed_host):
        return False
    if expected_port is not None:
        effective_port = parsed_port if parsed_port is not None else 80
        if effective_port != expected_port:
            return False
    return True


def is_strict_loopback_request(
    client_host: str | None,
    headers: Mapping[str, str],
    *,
    expected_port: int | None = None,
) -> bool:
    """Fail-closed check: client socket must be loopback, no proxy headers, loopback Host."""
    return (
        is_loopback_client_ip(client_host)
        and not has_proxy_forwarding_headers(headers)
        and is_loopback_host_header(headers, expected_port=expected_port)
    )


def is_local_profile_and_loopback_bound(settings: AppSettings | None = None) -> bool:
    """Return True only when deployment_profile=='local' and panel bind is strictly loopback."""
    cfg = settings or ConfigFactory.global_settings()
    if cfg.deployment_profile != "local":
        return False
    configured_host, _ = get_panel_bind()
    if not is_loopback_bind_host(configured_host):
        return False
    active_host = config_mod._ACTIVE_PANEL_BIND_HOST
    return active_host is None or is_loopback_bind_host(active_host)


def default_bootstrap_access_mode(settings: AppSettings | None = None) -> AccessMode:
    """Default to invite-only GLOBAL on VPS/non-loopback, LOCAL otherwise."""
    explicit_profile = (
        os.environ.get("ONX_DEPLOYMENT_PROFILE")
        or os.environ.get("MCS_DEPLOYMENT_PROFILE")
        or ""
    ).strip().lower()
    if settings is not None and "deployment_profile" in getattr(
        settings, "model_fields_set", set()
    ):
        explicit_profile = str(settings.deployment_profile).strip().lower()
    configured_host, _ = get_panel_bind()
    active_host = config_mod._ACTIVE_PANEL_BIND_HOST
    non_loopback = not is_loopback_bind_host(configured_host) or (
        active_host is not None and not is_loopback_bind_host(active_host)
    )
    if explicit_profile == "vps" or non_loopback:
        return AccessMode.GLOBAL
    return AccessMode.LOCAL


def compute_auth_mode(
    password_configured: bool,
    settings: AppSettings | None = None,
) -> Literal["local_zero_login", "jwt"]:
    """Compute effective authentication mode exposed to UI/Desktop clients."""
    if is_local_profile_and_loopback_bound(settings) and not password_configured:
        return "local_zero_login"
    return "jwt"


async def ensure_local_admin_provisioned(
    session: AsyncSession,
    settings: AppSettings | None = None,
) -> bool:
    """Auto-provision passwordless `local-admin` owner in local loopback mode when unconfigured.

    Returns True when changes were flushed to *session* (caller should commit).
    """
    if not is_local_profile_and_loopback_bound(settings):
        return False

    sys_repo = SQLSystemStateRepository(session)
    state = await sys_repo.get_with_lock("default")
    if state.initialized and state.password_configured:
        return False

    user_repo = SQLUserRepository(session)
    user_count = await user_repo.count_users()
    if not state.initialized and user_count > 0:
        return False

    owner_role = await user_repo.get_role_by_name("owner")
    if owner_role is None:
        owner_role = Role(
            role_id=RoleId(LOCAL_ADMIN_USER_ID + "-owner-role"),
            name="owner",
            permissions=[Permission("admin", "full"), Permission("global", "*")],
            description="Instance Owner",
        )
        await user_repo.save_role(owner_role)

    existing_user: User | None = None
    try:
        existing_user = await user_repo.get(UserId(LOCAL_ADMIN_USER_ID))
    except NotFoundError:
        existing_user = await user_repo.get_by_username(LOCAL_ADMIN_USERNAME)

    changed = False
    if existing_user is None and user_count == 0:
        local_user = User.create(
            user_id=UserId(LOCAL_ADMIN_USER_ID),
            username=LOCAL_ADMIN_USERNAME,
            email=None,
            password_hash=PASSWORDLESS_HASH_SENTINEL,
            display_name=LOCAL_ADMIN_DISPLAY_NAME,
        )
        local_user.add_role(owner_role)
        await user_repo.save(local_user)
        changed = True
    elif existing_user is not None and not any(r.name == "owner" for r in existing_user.roles):
        existing_user.add_role(owner_role)
        await user_repo.save(existing_user)
        changed = True

    if not state.initialized:
        state.mark_initialized(access_mode=AccessMode.LOCAL, password_configured=False)
        await sys_repo.save(state)
        changed = True

    return changed


async def resolve_local_auto_auth(
    client_host: str | None,
    headers: Mapping[str, str],
    session: AsyncSession,
    settings: AppSettings | None = None,
    *,
    connection: HTTPConnection | None = None,
    method: str | None = None,
    scheme: str | None = None,
) -> dict[str, Any] | None:
    """Resolve `local-admin` security context for strictly loopback local-mode requests.

    Fail-closed: returns None unless all local-mode, loopback-bind, strict-loopback-client,
    sole Host/port, HTTP intent, Origin/Fetch-Metadata, exposure, and passwordless-state
    conditions hold.
    """
    if not is_local_profile_and_loopback_bound(settings):
        return None

    header_source: HTTPConnection | Mapping[str, str] = (
        connection if connection is not None else headers
    )
    cap_status, cap_token = parse_local_capability_header(header_source)
    if cap_status == "invalid":
        return None

    local_capability_verified = False
    if cap_status == "present":
        if cap_token is None or not verify_local_capability(cap_token):
            return None
        local_capability_verified = True

    authority = validate_local_ambient_request(
        connection=connection,
        settings=settings,
        client_host=client_host,
        headers=headers,
        method=method,
        scheme=scheme,
        native_capability=local_capability_verified,
    )
    if authority is None:
        return None

    sys_repo = SQLSystemStateRepository(session)
    state = await sys_repo.get("default")
    if state.password_configured:
        return None
    access_mode_val = (
        state.access_mode.value
        if isinstance(state.access_mode, AccessMode)
        else str(state.access_mode)
    )
    if state.initialized and access_mode_val != AccessMode.LOCAL.value:
        return None
    if state.require_local_capability and not local_capability_verified:
        return None

    try:
        from app.modules.exposure.infrastructure.models import PanelExposureModel

        panel_row = (
            await session.execute(select(PanelExposureModel).limit(1))
        ).scalar_one_or_none()
        if (
            panel_row is not None
            and str(panel_row.desired_state).upper() == "ENABLED"
            and str(panel_row.method).lower() != "none"
        ):
            return None
    except Exception:
        logger.warning(
            "Panel exposure lookup failed during local auto-auth; failing closed",
            exc_info=True,
        )
        return None

    if not state.initialized:
        provisioned = await ensure_local_admin_provisioned(session, settings)
        if provisioned:
            await session.commit()
        state = await sys_repo.get("default")
        if not state.initialized or state.password_configured:
            return None
        access_mode_after = (
            state.access_mode.value
            if isinstance(state.access_mode, AccessMode)
            else str(state.access_mode)
        )
        if access_mode_after != AccessMode.LOCAL.value:
            return None
        if state.require_local_capability and not local_capability_verified:
            return None

    user_repo = SQLUserRepository(session)
    user: User | None = None
    try:
        user = await user_repo.get(UserId(LOCAL_ADMIN_USER_ID))
    except NotFoundError:
        user = await user_repo.get_by_username(LOCAL_ADMIN_USERNAME)

    if user is None or not user.is_active:
        return None

    user_model = await load_user_model_with_roles(session, str(user.user_id))
    if user_model is None or not user_model.is_active:
        return None

    ctx = await load_user_auth_context(session, user_model)
    if "admin:full" in ctx.get("permissions", []) and "plugin:manage" not in ctx["permissions"]:
        ctx["permissions"] = sorted({*ctx["permissions"], "plugin:manage"})
        ctx["scope"] = ",".join(ctx["permissions"])
    ctx["auth_mode"] = "local_zero_login"
    ctx["auth_type"] = "local_zero_login"
    ctx["local_capability_verified"] = local_capability_verified
    ctx["local_authority_epoch"] = int(state.local_authority_epoch)
    return ctx


async def require_password_configured_for_exposure(
    session: AsyncSession,
    *,
    action: str = "external_exposure",
    settings: AppSettings | None = None,
) -> None:
    """Block tunnels, remote exposure, or non-loopback bind when in passwordless local mode."""
    cfg = settings or ConfigFactory.global_settings()
    if cfg.deployment_profile != "local":
        return

    state = await SQLSystemStateRepository(session).get("default")
    if not state.password_configured:
        raise PasswordRequiredForExposureError(
            details={
                "reason": "passwordless_local_mode",
                "action": action,
            }
        )
