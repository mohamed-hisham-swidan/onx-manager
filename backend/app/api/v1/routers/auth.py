from __future__ import annotations

import json
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_command_bus,
    get_current_user,
    get_db,
    get_query_bus,
    require_permission,
)
from app.api.errors import check_command_result
from app.api.v1.middleware.rate_limit import resolve_client_ip
from app.api.v1.schemas.auth import (
    ApiKeyCreateRequest,
    ApiKeyResponse,
    LoginRequest,
    LoginResponse,
    LogoutResponse,
    RefreshResponse,
    RevokeOtherSessionsResponse,
    SessionItemResponse,
)
from app.core.browser_authority import (
    ACCESS_COOKIE_NAME,
    REFRESH_COOKIE_NAME,
    apply_no_store_headers,
    clear_auth_cookies,
    set_auth_cookies,
    validate_browser_mutation_csrf,
)
from app.core.command_bus import CommandBus
from app.core.exceptions import AuthenticationError, MCSError
from app.core.query_bus import QueryBus
from app.modules.auth.application.commands.create_api_key import CreateApiKeyCommand
from app.modules.auth.application.commands.login import LoginCommand
from app.modules.auth.application.commands.logout import LogoutCommand
from app.modules.auth.application.commands.refresh_token import RefreshTokenCommand
from app.modules.auth.application.commands.revoke_api_key import RevokeApiKeyCommand
from app.modules.auth.application.queries.get_current_user import GetCurrentUserQuery
from app.modules.auth.infrastructure.audit import AuditLogger
from app.modules.auth.infrastructure.models import ApiKeyModel
from app.modules.auth.infrastructure.sessions import list_sessions, revoke_sessions

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _remaining_seconds(expires_at: datetime, now_utc: datetime) -> int:
    delta = int((_ensure_utc(expires_at) - now_utc).total_seconds())
    return max(1, delta)


@router.post("/login", response_model=LoginResponse)
async def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
) -> LoginResponse:
    validate_browser_mutation_csrf(request)
    apply_no_store_headers(response)

    now_utc = datetime.now(UTC)
    client_ip = resolve_client_ip(request)
    identifier = (body.username or body.email or "").strip()
    result = await command_bus.send(
        LoginCommand(
            username=identifier,
            email=body.email,
            password=body.password,
            ip_address=client_ip,
            user_agent=request.headers.get("user-agent"),
            remember_me=body.remember_me,
            device_label=body.device_label,
            prior_access_token=request.cookies.get(ACCESS_COOKIE_NAME, ""),
            prior_refresh_token=request.cookies.get(REFRESH_COOKIE_NAME, ""),
            now=now_utc,
        )
    )
    data = check_command_result(result)

    remember_me = bool(data["remember_me"])
    abs_exp: datetime = data["absolute_expires_at"]
    refresh_max_age = _remaining_seconds(abs_exp, now_utc) if remember_me else None
    set_auth_cookies(
        response,
        access_token=data["access_token"],
        refresh_token=data["refresh_token"],
        remember_me=remember_me,
        access_max_age=int(data["expires_in"]),
        refresh_max_age=refresh_max_age,
    )
    return LoginResponse(
        authenticated=True,
        session_id=data["session_id"],
        user_id=data["user_id"],
        username=data["username"],
        display_name=data["display_name"],
        remember_me=remember_me,
        expires_in=int(data["expires_in"]),
        idle_expires_at=data["idle_expires_at"],
        absolute_expires_at=abs_exp,
    )


@router.post("/refresh", response_model=RefreshResponse)
async def refresh_token(
    request: Request,
    response: Response,
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
) -> RefreshResponse | JSONResponse:
    validate_browser_mutation_csrf(request)
    apply_no_store_headers(response)

    raw_refresh = request.cookies.get(REFRESH_COOKIE_NAME, "")
    if not raw_refresh:
        err = JSONResponse(
            status_code=401,
            content={
                "error": "Invalid or revoked refresh token",
                "error_code": "AUTHENTICATION_ERROR",
            },
        )
        clear_auth_cookies(err)
        apply_no_store_headers(err)
        return err

    now_utc = datetime.now(UTC)
    client_ip = resolve_client_ip(request)
    try:
        result = await command_bus.send(
            RefreshTokenCommand(
                refresh_token=raw_refresh,
                ip_address=client_ip,
                user_agent=request.headers.get("user-agent"),
                now=now_utc,
            )
        )
        data = check_command_result(result)
    except (AuthenticationError, MCSError) as exc:
        status = getattr(exc, "http_status", 401) or 401
        code = getattr(exc, "code", "AUTHENTICATION_ERROR")
        message = getattr(exc, "message", str(exc))
        err = JSONResponse(
            status_code=status,
            content={"error": message, "error_code": code},
        )
        clear_auth_cookies(err)
        apply_no_store_headers(err)
        return err

    remember_me = bool(data["remember_me"])
    abs_exp: datetime = data["absolute_expires_at"]
    refresh_max_age = _remaining_seconds(abs_exp, now_utc) if remember_me else None
    set_auth_cookies(
        response,
        access_token=data["access_token"],
        refresh_token=data["refresh_token"],
        remember_me=remember_me,
        access_max_age=int(data["expires_in"]),
        refresh_max_age=refresh_max_age,
    )
    return RefreshResponse(
        authenticated=True,
        session_id=data["session_id"],
        remember_me=remember_me,
        expires_in=int(data["expires_in"]),
        idle_expires_at=data["idle_expires_at"],
        absolute_expires_at=abs_exp,
    )


@router.post("/logout", response_model=LogoutResponse)
async def logout(
    request: Request,
    response: Response,
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
) -> LogoutResponse:
    validate_browser_mutation_csrf(request)
    apply_no_store_headers(response)

    access_cookie = request.cookies.get(ACCESS_COOKIE_NAME, "")
    refresh_cookie = request.cookies.get(REFRESH_COOKIE_NAME, "")
    result = await command_bus.send(
        LogoutCommand(
            access_token=access_cookie,
            refresh_token=refresh_cookie,
            ip_address=resolve_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            now=datetime.now(UTC),
        )
    )
    check_command_result(result)
    clear_auth_cookies(response)
    return LogoutResponse(authenticated=False, logged_out=True)


@router.get("/sessions", response_model=list[SessionItemResponse])
async def list_my_sessions(
    current_user: dict = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> list[SessionItemResponse]:
    if not (current_sid := current_user.get("session_id")):
        raise HTTPException(status_code=403, detail="Browser session required")
    now_utc = datetime.now(UTC)
    sessions = await list_sessions(db, current_user["user_id"], now=now_utc)
    return [
        SessionItemResponse(
            session_id=s.id,
            current=s.id == current_sid,
            remember_me=bool(s.remember_me),
            device_label=s.device_label,
            created_at=s.created_at,
            last_activity_at=s.last_activity_at,
            idle_expires_at=s.idle_expires_at,
            absolute_expires_at=s.absolute_expires_at,
        )
        for s in sessions
    ]


@router.delete("/sessions/{session_id}", status_code=204)
async def revoke_my_session(
    session_id: str,
    request: Request,
    current_user: dict = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> Response:
    if not current_user.get("session_id"):
        raise HTTPException(status_code=403, detail="Browser session required")
    now_utc = datetime.now(UTC)
    affected = await revoke_sessions(
        db,
        current_user["user_id"],
        now=now_utc,
        only_session_id=session_id,
    )
    if not affected:
        raise HTTPException(status_code=404, detail="Session not found")

    audit = AuditLogger(db)
    await audit.log(
        action="auth.session.revoked",
        actor_type="user",
        actor_id=current_user["user_id"],
        resource_type="session",
        resource_id=session_id,
        outcome="success",
        ip_address=resolve_client_ip(request) or None,
        user_agent=request.headers.get("user-agent"),
    )
    await db.commit()
    from app.websocket.endpoint import disconnect_session_ids

    await disconnect_session_ids(affected)

    out = Response(status_code=204)
    apply_no_store_headers(out)
    if current_user.get("session_id") == session_id:
        clear_auth_cookies(out)
    return out


@router.post("/sessions/revoke-others", response_model=RevokeOtherSessionsResponse)
async def revoke_other_sessions(
    request: Request,
    current_user: dict = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> RevokeOtherSessionsResponse:
    if not (current_sid := current_user.get("session_id")):
        raise HTTPException(status_code=403, detail="Browser session required")
    now_utc = datetime.now(UTC)
    affected = await revoke_sessions(
        db,
        current_user["user_id"],
        now=now_utc,
        except_session_id=current_sid,
    )
    audit = AuditLogger(db)
    await audit.log(
        action="auth.sessions.revoke_others",
        actor_type="user",
        actor_id=current_user["user_id"],
        resource_type="session",
        resource_id=current_sid,
        outcome="success",
        new_value=json.dumps({"revoked_count": len(affected)}),
        ip_address=resolve_client_ip(request) or None,
        user_agent=request.headers.get("user-agent"),
    )
    await db.commit()
    from app.websocket.endpoint import disconnect_session_ids

    await disconnect_session_ids(affected)
    return RevokeOtherSessionsResponse(revoked_count=len(affected))


@router.get("/me", response_model=dict)
async def get_current_user_info(
    current_user: dict = Depends(get_current_user),  # noqa: B008
    query_bus: QueryBus = Depends(get_query_bus),  # noqa: B008
) -> dict:
    user_data = await query_bus.ask(GetCurrentUserQuery(user_id=current_user["user_id"]))
    if user_data is None:
        raise HTTPException(status_code=404, detail="User not found")
    user_data["auth_type"] = current_user["auth_type"]
    if current_user.get("auth_type") == "api_key":
        for field in (
            "roles", "global_role", "permissions", "denied_permissions", "all_servers_access"
        ):
            user_data[field] = current_user[field]
    if current_user.get("session_id"):
        user_data["session_id"] = current_user["session_id"]
    return user_data


def _interactive_user(current_user: dict = Depends(get_current_user)) -> dict:  # noqa: B008
    if current_user.get("auth_type") == "api_key":
        raise HTTPException(status_code=403, detail="Interactive authentication required")
    return current_user


@router.get(
    "/api-keys", response_model=list[ApiKeyResponse], dependencies=[Depends(_interactive_user)]
)
async def list_api_keys(
    current_user: dict = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> list[ApiKeyResponse]:
    stmt = (
        select(ApiKeyModel)
        .where(ApiKeyModel.user_id == current_user["user_id"])
        .where(ApiKeyModel.is_revoked == False)  # noqa: E712
        .order_by(ApiKeyModel.created_at.desc())
    )
    result = await db.execute(stmt)
    keys = result.scalars().all()
    return [
        ApiKeyResponse(
            api_key_id=k.id,
            name=k.name,
            prefix=k.prefix,
            key=None,
            permissions=k.permissions.split(",") if k.permissions else [],
            expires_at=k.expires_at,
            is_revoked=k.is_revoked,
            created_at=k.created_at,
        )
        for k in keys
    ]


@router.post("/api-keys", response_model=ApiKeyResponse, status_code=201,
             dependencies=[Depends(_interactive_user)])
async def create_api_key(
    body: ApiKeyCreateRequest,
    request: Request,
    response: Response,
    current_user: dict = Depends(require_permission("user:write")),  # noqa: B008
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
) -> ApiKeyResponse:
    from app.core.authorization import is_owner_context

    apply_no_store_headers(response)
    result = await command_bus.send(
        CreateApiKeyCommand(
            user_id=current_user["user_id"],
            name=body.name,
            permissions=body.permissions,
            expires_at=body.expires_at,
            caller_permissions=list(current_user.get("permissions", [])),
            caller_roles=list(current_user.get("roles", [])),
            caller_global_role=current_user.get("global_role"),
            caller_denied_permissions=list(current_user.get("denied_permissions", [])),
            caller_auth_type=current_user.get("auth_type"),
            caller_is_owner=is_owner_context(current_user),
            ip_address=resolve_client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    )
    data = check_command_result(result)
    return ApiKeyResponse(
        api_key_id=data["api_key_id"],
        name=data["name"],
        prefix=data["prefix"],
        key=data["key"],
        permissions=data["permissions"],
        expires_at=data.get("expires_at"),
        is_revoked=data["is_revoked"],
        created_at=data["created_at"],
    )


@router.delete("/api-keys/{api_key_id}", status_code=204, dependencies=[Depends(_interactive_user)])
async def revoke_api_key(
    api_key_id: str,
    current_user: dict = Depends(require_permission("user:write")),  # noqa: B008
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
) -> None:
    result = await command_bus.send(
        RevokeApiKeyCommand(
            user_id=current_user["user_id"],
            api_key_id=api_key_id,
        )
    )
    check_command_result(result)
