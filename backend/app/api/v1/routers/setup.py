from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from app.api.deps import get_command_bus, get_query_bus, require_owner
from app.api.errors import check_command_result, record_redacted_auth_audit
from app.api.v1.middleware.rate_limit import resolve_client_ip
from app.api.v1.schemas.setup import (
    BootstrapRequest,
    BootstrapResponse,
    ConfigureCredentialsRequest,
    ConfigureCredentialsResponse,
    LocalCapabilityPolicy,
    SystemStatusResponse,
    UpdateAccessModeRequest,
)
from app.core.bootstrap_token import bootstrap_token_manager
from app.core.browser_authority import (
    apply_no_store_headers,
    clear_auth_cookies,
    validate_browser_mutation_csrf,
)
from app.core.command_bus import CommandBus
from app.core.config import ConfigFactory
from app.core.exceptions import ConflictError, PermissionDenied
from app.core.local_auth import compute_auth_mode, default_bootstrap_access_mode
from app.core.persistence.unit_of_work import UnitOfWork
from app.core.query_bus import QueryBus
from app.modules.auth.application import (
    BootstrapInstanceCommand,
    ConfigureCredentialsCommand,
    GetSystemStatusQuery,
    UpdateAccessModeCommand,
)
from app.modules.auth.domain.aggregate import AccessMode
from app.modules.auth.infrastructure.repository import SQLSystemStateRepository

router = APIRouter(prefix="/api/v1/setup", tags=["setup"])


def _enrich_system_status(data: dict) -> SystemStatusResponse:
    live_settings = ConfigFactory.global_settings()
    initialized = bool(data.get("initialized", False))
    data["advanced_mode_enabled"] = live_settings.advanced_mode_enabled
    data["deployment_profile"] = live_settings.deployment_profile
    password_configured = bool(
        data.get("password_configured", initialized)
    )
    data["password_configured"] = password_configured
    data["auth_mode"] = compute_auth_mode(password_configured, live_settings)
    token_required = bootstrap_token_manager.is_required(
        live_settings,
        initialized=initialized,
    )
    if token_required:
        bootstrap_token_manager.ensure_token(live_settings, initialized=False)
    data["bootstrap_token_required"] = token_required
    return SystemStatusResponse(**data)


@router.get("/status", response_model=SystemStatusResponse)
async def get_setup_status(
    query_bus: QueryBus = Depends(get_query_bus),  # noqa: B008
) -> SystemStatusResponse:
    data = dict(await query_bus.ask(GetSystemStatusQuery()))
    return _enrich_system_status(data)


@router.post("/bootstrap", response_model=BootstrapResponse, status_code=201)
async def bootstrap_instance(
    body: BootstrapRequest,
    request: Request,
    response: Response,
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
    query_bus: QueryBus = Depends(get_query_bus),  # noqa: B008
) -> BootstrapResponse:
    validate_browser_mutation_csrf(request)
    apply_no_store_headers(response)

    live_settings = ConfigFactory.global_settings()
    token_required = False
    if bootstrap_token_manager.is_required(live_settings, initialized=False):
        status_data = dict(await query_bus.ask(GetSystemStatusQuery()))
        initialized = bool(status_data.get("initialized", False))
        token_required = bootstrap_token_manager.is_required(
            live_settings,
            initialized=initialized,
        )
        if token_required:
            bootstrap_token_manager.ensure_token(live_settings, initialized=False)
            ok, reason = bootstrap_token_manager.verify(
                body.bootstrap_token,
                settings=live_settings,
                initialized=False,
            )
            if not ok:
                if reason == "EXPIRED_BOOTSTRAP_TOKEN":
                    raise HTTPException(
                        status_code=403,
                        detail=(
                            "Setup token has expired. Restart ONX Manager to "
                            "generate a fresh setup token."
                        ),
                    )
                raise HTTPException(
                    status_code=403,
                    detail=(
                        "Invalid or missing setup token. Check your server logs "
                        "(onx logs or docker compose logs backend) for the "
                        "one-time setup token."
                    ),
                )

    resolved_mode = (
        body.access_mode
        if body.access_mode is not None
        else default_bootstrap_access_mode().value
    )
    result = await command_bus.send(
        BootstrapInstanceCommand(
            username=body.username,
            email=body.email,
            password=body.password,
            display_name=body.display_name,
            access_mode=resolved_mode,
            ip_address=resolve_client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    )
    data = check_command_result(result)
    if token_required:
        bootstrap_token_manager.consume()
    return BootstrapResponse(**data)


@router.post("/credentials", response_model=ConfigureCredentialsResponse)
async def configure_credentials(
    body: ConfigureCredentialsRequest,
    request: Request,
    response: Response,
    current_user: dict = Depends(require_owner()),  # noqa: B008
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
) -> ConfigureCredentialsResponse:
    if current_user.get("auth_type") != "api_key":
        validate_browser_mutation_csrf(request)
    apply_no_store_headers(response)

    result = await command_bus.send(
        ConfigureCredentialsCommand(
            actor_user_id=current_user.get("user_id", ""),
            username=body.username,
            password=body.password,
            display_name=body.display_name,
            email=body.email,
            ip_address=resolve_client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    )
    data = check_command_result(result)
    clear_auth_cookies(response)
    return ConfigureCredentialsResponse(**data)


@router.put("/access-mode", response_model=SystemStatusResponse)
async def update_access_mode(
    body: UpdateAccessModeRequest,
    current_user: dict = Depends(require_owner()),  # noqa: B008
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
) -> SystemStatusResponse:
    from app.core.authorization import is_owner_context

    requester_roles = (
        ["owner"]
        if is_owner_context(current_user)
        else current_user.get("roles", [])
    )
    result = await command_bus.send(
        UpdateAccessModeCommand(
            access_mode=body.access_mode,
            requester_roles=requester_roles,
            requester_permissions=current_user.get("permissions", []),
        )
    )
    data = dict(check_command_result(result))
    return _enrich_system_status(data)


@router.put("/local-capability", response_model=LocalCapabilityPolicy)
async def set_local_capability_policy(
    body: LocalCapabilityPolicy,
    request: Request,
    current_user: dict = Depends(require_owner()),  # noqa: B008
) -> LocalCapabilityPolicy:
    if current_user.get("auth_type") != "local_zero_login" or not current_user.get(
        "local_capability_verified"
    ):
        raise PermissionDenied("Use a Local launcher or CLI with a verified capability")

    async with UnitOfWork() as uow:
        repo = SQLSystemStateRepository(uow.session)
        state = await repo.get_with_lock()
        if (
            not state.initialized or state.password_configured
            or state.access_mode != AccessMode.LOCAL
            or state.local_authority_epoch != current_user.get("local_authority_epoch")
        ):
            raise ConflictError("Local authority changed; reconnect and retry")
        if state.require_local_capability == body.require_local_capability:
            return body
        state.set_require_local_capability(body.require_local_capability)
        await repo.save(state)
        await record_redacted_auth_audit(
            uow.session, action="setup.local_capability.changed", actor_type="user",
            actor_id=current_user["user_id"], resource_type="system", resource_id=state.id,
            outcome="success", ip_address=resolve_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            metadata={"require_local_capability": body.require_local_capability},
        )
    from app.websocket.endpoint import disconnect_ambient_local_sockets

    await disconnect_ambient_local_sockets("Local authority changed")
    return body
