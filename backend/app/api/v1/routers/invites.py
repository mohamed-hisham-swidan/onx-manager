from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response, status
from pydantic import BaseModel, Field, model_validator

from app.api.deps import (
    get_command_bus,
    get_query_bus,
    require_admin_or_owner,
)
from app.api.errors import check_command_result
from app.api.v1.middleware.rate_limit import resolve_client_ip
from app.api.v1.schemas.common import BaseResponse
from app.core.authorization import is_owner_context
from app.core.browser_authority import (
    _get_verified_bind_port,
    apply_no_store_headers,
    resolve_request_authority,
    validate_browser_mutation_csrf,
)
from app.core.command_bus import CommandBus
from app.core.config import ConfigFactory
from app.core.local_auth import is_local_profile_and_loopback_bound
from app.core.query_bus import QueryBus
from app.modules.auth.application import (
    AcceptInviteCommand,
    CreateInviteCommand,
    ListInvitesQuery,
    RevokeInviteCommand,
    VerifyInviteQuery,
)

router = APIRouter(prefix="/api/v1/invites", tags=["invites"])


def _resolve_canonical_invite_base_url(request: Request) -> str | None:
    """Use the configured public origin or the approved direct loopback origin."""
    settings = ConfigFactory.global_settings()
    if settings.panel_origin.startswith("https://"):
        return settings.panel_origin
    if not is_local_profile_and_loopback_bound(settings):
        return None

    bind_port = _get_verified_bind_port()
    authority = resolve_request_authority(request, settings)
    if authority is not None:
        effective_port = authority.port or (443 if authority.is_https else 80)
        if (
            authority.is_loopback_host
            and not authority.has_proxy_headers
            and effective_port == bind_port
        ):
            return authority.canonical_origin

    return None


class CreateInviteRequest(BaseModel):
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


class CreateInviteResponse(BaseResponse):
    invite_id: str
    token: str
    token_prefix: str
    invite_url: str | None = None
    email: str | None = None
    role: str = "viewer"
    global_role: str
    server_id: str | None = None
    server_ids: list[str] = []
    server_role: str | None = None
    all_servers_access: bool = False
    denied_permissions: list[str] = []
    status: str
    max_uses: int
    expires_at: str | None = None


class VerifyInviteRequest(BaseModel):
    token: str


class VerifyInviteResponse(BaseResponse):
    valid: bool
    email: str | None = None
    expires_at: str | None = None


class AcceptInviteRequest(BaseModel):
    token: str
    username: str | None = None
    email: str | None = None
    password: str = Field(min_length=8)
    display_name: str | None = None

    @model_validator(mode="after")
    def validate_identifier(self) -> AcceptInviteRequest:
        if not (self.username or self.email or "").strip():
            raise ValueError("username is required")
        return self


class AcceptInviteResponse(BaseResponse):
    success: bool = True
    message: str = "Invitation accepted successfully. Please sign in."
    user_id: str
    username: str
    display_name: str
    requires_login: bool = True


class InviteListItemResponse(BaseResponse):
    invite_id: str
    token_prefix: str
    creator_id: str
    email: str | None = None
    role: str = "viewer"
    global_role: str
    server_id: str | None = None
    server_ids: list[str] = []
    server_role: str | None = None
    all_servers_access: bool = False
    denied_permissions: list[str] = []
    status: str
    max_uses: int
    use_count: int
    expires_at: str | None = None
    used_at: str | None = None
    created_at: str | None = None


@router.post("", response_model=CreateInviteResponse, status_code=201)
async def create_invite(
    body: CreateInviteRequest,
    request: Request,
    response: Response,
    current_user: dict = Depends(require_admin_or_owner("user:write")),  # noqa: B008
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
) -> CreateInviteResponse:
    apply_no_store_headers(response)
    creator_id = current_user.get("sub") or current_user.get("user_id") or ""
    result = await command_bus.send(
        CreateInviteCommand(
            creator_id=creator_id,
            email=body.email,
            role=body.role,
            global_role=body.global_role,
            server_id=body.server_id,
            server_ids=body.server_ids,
            server_role=body.server_role,
            all_servers_access=body.all_servers_access,
            denied_permissions=body.denied_permissions,
            max_uses=body.max_uses,
            expires_in_hours=body.expires_in_hours,
            caller_auth_type=current_user.get("auth_type"),
            caller_roles=list(current_user.get("roles", [])),
            caller_global_role=current_user.get("global_role"),
            caller_permissions=list(current_user.get("permissions", [])),
            caller_denied_permissions=list(current_user.get("denied_permissions", [])),
            caller_is_owner=is_owner_context(current_user),
            caller_all_servers_access=bool(current_user.get("all_servers_access", False)),
            caller_server_memberships=dict(current_user.get("server_memberships") or {}),
            caller_owned_server_ids=list(current_user.get("owned_server_ids") or []),
            ip_address=resolve_client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    )
    data = dict(check_command_result(result))
    base_url = _resolve_canonical_invite_base_url(request)
    data["invite_url"] = f"{base_url}/invite#token={data['token']}" if base_url else None
    return CreateInviteResponse(**data)


@router.get("", response_model=list[InviteListItemResponse])
async def list_invites(
    _current_user: dict = Depends(require_admin_or_owner("user:write")),  # noqa: B008
    query_bus: QueryBus = Depends(get_query_bus),  # noqa: B008
) -> list[InviteListItemResponse]:
    items = await query_bus.ask(ListInvitesQuery())
    return [InviteListItemResponse(**item) for item in items]


@router.delete("/{invite_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_invite(
    invite_id: str,
    _current_user: dict = Depends(require_admin_or_owner("user:write")),  # noqa: B008
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
) -> None:
    result = await command_bus.send(RevokeInviteCommand(invitation_id=invite_id))
    check_command_result(result)


@router.post("/verify", response_model=VerifyInviteResponse)
async def verify_invite(
    body: VerifyInviteRequest,
    response: Response,
    query_bus: QueryBus = Depends(get_query_bus),  # noqa: B008
) -> VerifyInviteResponse:
    apply_no_store_headers(response)
    data = await query_bus.ask(VerifyInviteQuery(token=body.token))
    return VerifyInviteResponse(**data)


@router.post("/accept", response_model=AcceptInviteResponse, status_code=201)
async def accept_invite(
    body: AcceptInviteRequest,
    request: Request,
    response: Response,
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
) -> AcceptInviteResponse:
    validate_browser_mutation_csrf(request)
    apply_no_store_headers(response)
    result = await command_bus.send(
        AcceptInviteCommand(
            token=body.token,
            username=body.username,
            email=body.email,
            password=body.password,
            display_name=body.display_name,
            ip_address=resolve_client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    )
    data = check_command_result(result)
    return AcceptInviteResponse(**data)
