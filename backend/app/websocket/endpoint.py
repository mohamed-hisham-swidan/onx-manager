from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request, WebSocket, status
from fastapi.responses import JSONResponse
from sqlalchemy import select

from app.api.deps import get_current_user, get_event_bus
from app.core import config as config_mod
from app.core.authorization import (
    database_has_users,
    is_owner_context,
    load_user_auth_context,
    load_user_model_with_roles,
)
from app.core.browser_authority import (
    ACCESS_COOKIE_NAME,
    RequestAuthority,
    apply_no_store_headers,
    parse_origin_header,
    require_valid_browser_authority,
    resolve_request_authority,
    validate_browser_mutation_csrf,
    validate_local_ambient_request,
)
from app.core.config import AppSettings, ConfigFactory, get_panel_bind
from app.core.event_bus import DomainEvent, EventBus, EventHandler
from app.core.exceptions import AuthenticationError, PermissionDenied
from app.core.local_auth import (
    is_local_profile_and_loopback_bound,
    is_loopback_client_ip,
)
from app.core.settings_store import get_live_settings
from app.modules.auth.domain.aggregate import AccessMode
from app.modules.auth.infrastructure.jwt import verify_access_token
from app.modules.auth.infrastructure.repository import SQLSystemStateRepository
from app.modules.auth.infrastructure.sessions import load_active_session
from app.websocket.authentication import WSAuthenticator
from app.websocket.authorization import ChannelAuthorizer
from app.websocket.buffer import OfflineMessageBuffer
from app.websocket.dispatcher import WS_DISPATCH_ALLOWLIST, EventDispatcher, MetricsBatcher
from app.websocket.handlers import WSConnectionHandler
from app.websocket.manager import ConnectionRegistry
from app.websocket.rate_limiter import WSRateLimiter
from app.websocket.serializers import MessageSerializer
from app.websocket.tickets import (
    WS_SUBPROTOCOL,
    TicketStoreOverloadError,
    WSTicketStore,
    parse_ws_ticket_subprotocols,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["websocket"])

_registry: ConnectionRegistry | None = None
_authenticator: WSAuthenticator | None = None
_authorizer: ChannelAuthorizer | None = None
_buffer: OfflineMessageBuffer | None = None
_rate_limiter: WSRateLimiter | None = None
_handler: WSConnectionHandler | None = None
_event_bus: EventBus | None = None
_batcher: MetricsBatcher | None = None
_bridge: MetricsBridgeHandler | None = None
_dispatcher: EventDispatcher | None = None
_console_stream_manager: Any = None
_ticket_store: WSTicketStore = WSTicketStore()


class MetricsBridgeHandler(EventHandler):
    """Subscribes to MetricCollectedEvent and feeds samples into MetricsBatcher."""

    def __init__(self, batcher: MetricsBatcher) -> None:
        self._batcher = batcher

    async def handle(self, event: DomainEvent) -> None:
        await self._batcher.add_sample(
            event.server_id,  # type: ignore[attr-defined]
            {
                "ts": event.timestamp,
                "tps": event.tps,  # type: ignore[attr-defined]
                "players": event.players,  # type: ignore[attr-defined]
                "ram_mb": event.ram_mb,  # type: ignore[attr-defined]
                "cpu": event.cpu,  # type: ignore[attr-defined]
            },
        )


def init_websocket(event_bus: EventBus) -> None:
    global _registry, _authenticator, _authorizer, _buffer
    global _rate_limiter, _handler, _event_bus, _console_stream_manager, _ticket_store
    _registry = ConnectionRegistry()
    _authenticator = WSAuthenticator()
    _authorizer = ChannelAuthorizer()
    _buffer = OfflineMessageBuffer()
    _rate_limiter = WSRateLimiter()
    _handler = WSConnectionHandler(_registry, _authenticator, _authorizer, _buffer, _rate_limiter)
    _event_bus = event_bus
    _ticket_store = WSTicketStore()

    from app.modules.server.infrastructure.console_stream import ConsoleStreamManager

    _console_stream_manager = ConsoleStreamManager(broadcast_channel_lines, event_bus=event_bus)
    _registry.add_subscription_listener(_console_stream_manager.on_subscription_change)


def get_ticket_store() -> WSTicketStore:
    """Return the active single-use WebSocket ticket store."""
    return _ticket_store


async def start_websocket_services() -> None:
    """Start MetricsBatcher, MetricsBridgeHandler, EventDispatcher, and ConsoleStreamManager."""
    global _batcher, _bridge, _dispatcher, _console_stream_manager
    if _registry is None or _event_bus is None or _buffer is None:
        logger.warning("start_websocket_services called before init_websocket")
        return
    # Decision 5: read the persisted metrics_interval_seconds at boot so that
    # the batcher window matches the scheduler's interval from the first frame.
    live = get_live_settings()
    _batcher = MetricsBatcher(_registry, window_seconds=live.metrics_interval_seconds)
    _bridge = MetricsBridgeHandler(_batcher)
    _event_bus.subscribe("MetricCollectedEvent", _bridge)
    await _batcher.start()
    # Decision 1: instantiate and start EventDispatcher with the 31-type allowlist.
    assert _authorizer is not None
    _dispatcher = EventDispatcher(_registry, _buffer, _event_bus, _authorizer)
    await _dispatcher.start(event_types=WS_DISPATCH_ALLOWLIST)
    if _console_stream_manager is not None:
        await _console_stream_manager.start()
    logger.info(
        "WebSocket services started (batcher window=%.2fs, dispatcher subscribed %d types)",
        live.metrics_interval_seconds,
        len(WS_DISPATCH_ALLOWLIST),
    )


async def stop_websocket_services() -> None:
    """Stop MetricsBatcher, EventDispatcher, and ConsoleStreamManager gracefully."""
    global _dispatcher, _console_stream_manager
    if _batcher is not None:
        await _batcher.stop()
    if _dispatcher is not None:
        await _dispatcher.stop()
        _dispatcher = None
    if _console_stream_manager is not None:
        await _console_stream_manager.stop()
    logger.info("WebSocket services stopped")


def get_metrics_batcher() -> MetricsBatcher | None:
    """Return the global active MetricsBatcher instance, if any."""
    return _batcher


def get_console_stream_manager() -> Any:
    """Return the active ConsoleStreamManager instance, if any."""
    return _console_stream_manager


async def broadcast_console_lines(server_id: str, lines: list[str]) -> int:
    """Broadcast console output lines to subscribers on server:<server_id>:console."""
    return await broadcast_channel_lines(f"server:{server_id}:console", lines)


async def broadcast_channel_lines(channel: str, lines: list[str]) -> int:
    """Broadcast console output lines to subscribers on any console channel (server or test)."""
    if _registry is None or not lines:
        return 0
    parts = channel.split(":")
    if len(parts) == 3 and parts[0] == "test" and parts[2] == "console":
        msg = MessageSerializer.test_console_message(parts[1], lines)
    elif len(parts) == 3 and parts[0] == "server" and parts[2] == "console":
        msg = MessageSerializer.console_message(parts[1], lines)
    else:
        from app.websocket.serializers import WSMessage

        msg = WSMessage(type="console", data={"channel": channel, "lines": lines}, channel=channel)
    return await _registry.broadcast(channel, msg.to_json())


def _acl_snapshot(ctx: dict[str, Any] | None) -> tuple[Any, ...] | None:
    if ctx is None:
        return None
    return (
        bool(ctx.get("is_active", True)),
        str(ctx.get("global_role") or ""),
        tuple(sorted(str(r) for r in (ctx.get("roles") or ()))),
        frozenset(str(p) for p in (ctx.get("permissions") or ())),
        frozenset(str(p) for p in (ctx.get("denied_permissions") or ())),
        bool(ctx.get("all_servers_access", False)),
        tuple(sorted((str(k), str(v)) for k, v in (ctx.get("server_memberships") or {}).items())),
        frozenset(str(s) for s in (ctx.get("owned_server_ids") or ())),
        bool(ctx.get("is_owner_db", False)),
    )


async def disconnect_user_sessions(user_id: str, reason: str = "Session invalidated") -> None:
    """Force-close all active WebSocket connections for a user and clear bindings."""
    if _registry is not None:
        _registry.bump_revocation_generation()
        marked = _registry.mark_user_inactive_sync(user_id)
        if _authenticator is not None:
            for cid in marked:
                _authenticator.remove_connection(cid)
    _ticket_store.revoke_user(user_id)
    if _authorizer is not None:
        _authorizer.clear_user(user_id)
    if _registry is None:
        return
    cids = await _registry.invalidate_user(
        user_id,
        code=status.WS_1008_POLICY_VIOLATION,
        reason=reason,
        clear_bindings=True,
    )
    if _authenticator is not None:
        for cid in cids:
            _authenticator.remove_connection(cid)


async def disconnect_session_ids(
    session_ids: Iterable[str],
    reason: str = "Session revoked",
) -> int:
    """Force-close active WebSocket connections bound to specific browser session IDs."""
    target_sids = {str(s).strip() for s in session_ids if s and str(s).strip()}
    if not target_sids:
        return 0
    if _registry is not None:
        _registry.bump_revocation_generation()
    _ticket_store.revoke_session_ids(target_sids)
    if _registry is None or _authenticator is None:
        return 0

    conn_ids = _authenticator.get_connection_ids_by_session_ids(target_sids)
    if not conn_ids:
        return 0
    _registry.mark_inactive_sync(conn_ids)
    for cid in conn_ids:
        _authenticator.remove_connection(cid)
    return await _registry.invalidate_connections(
        conn_ids,
        code=status.WS_1008_POLICY_VIOLATION,
        reason=reason,
    )


async def disconnect_ambient_local_sockets(
    reason: str = "Local authority disabled",
) -> int:
    """Force-close all active ambient Local Owner WebSocket connections on authority transition."""
    if _registry is not None:
        _registry.bump_revocation_generation()
    _ticket_store.revoke_local()
    if _registry is None or _authenticator is None:
        return 0

    conn_ids = _authenticator.get_ambient_local_connection_ids()
    if not conn_ids:
        return 0
    affected_users: set[str] = set()
    for cid in conn_ids:
        info = _authenticator.get_connection(cid)
        if info is not None and info.user_id:
            affected_users.add(info.user_id)
    _registry.mark_inactive_sync(conn_ids)
    for cid in conn_ids:
        _authenticator.remove_connection(cid)

    closed = await _registry.invalidate_connections(
        conn_ids,
        code=status.WS_1008_POLICY_VIOLATION,
        reason=reason,
    )

    for uid in affected_users:
        remaining = await _registry.get_user_connection_entries(uid)
        if not remaining:
            if _authorizer is not None:
                _authorizer.clear_user(uid)
            await _registry.clear_user_bindings(uid)

    return closed


async def revalidate_user_sessions(user_id: str) -> None:
    """Recompute live DB context for connected WebSockets and enforce ACL/scope changes."""
    if _authorizer is None or _registry is None:
        return
    from app.core.persistence.db import database

    if database._session_factory is None:
        return
    try:
        async with database.session_factory() as db:
            user_model = await load_user_model_with_roles(db, user_id)
            if user_model is None:
                if await database_has_users(db):
                    await disconnect_user_sessions(user_id, reason="User account not found")
                return
            if not user_model.is_active:
                await disconnect_user_sessions(user_id, reason="Account disabled")
                return
            live_ctx = await load_user_auth_context(db, user_model)
    except Exception:
        return

    prev_ctx = _authorizer.get_user_context(user_id)
    if prev_ctx is not None:
        if (
            prev_ctx.get("auth_type") == "local_zero_login"
            and "admin:full" in live_ctx.get("permissions", [])
            and "plugin:manage" not in live_ctx["permissions"]
        ):
            live_ctx["permissions"] = sorted({*live_ctx["permissions"], "plugin:manage"})
            live_ctx["scope"] = ",".join(live_ctx["permissions"])
        for meta_key in ("auth_type", "auth_mode", "session_id"):
            if meta_key in prev_ctx and meta_key not in live_ctx:
                live_ctx[meta_key] = prev_ctx[meta_key]

        if _acl_snapshot(prev_ctx) != _acl_snapshot(live_ctx):
            await disconnect_user_sessions(user_id, reason="Permissions changed")
            return

    _authorizer.set_user_context(user_id, live_ctx)
    entries = await _registry.get_user_connection_entries(user_id)
    for cid, _ws in entries:
        subs = await _registry.get_subscriptions(cid)
        for ch in subs:
            allowed = _authorizer.can_subscribe(user_id, ch)
            if allowed and _handler is not None:
                allowed = await _handler._can_subscribe_resource_from_db(user_id, ch, live_ctx)
            if not allowed:
                await _registry.unsubscribe(cid, ch)
                await _registry.unbind_user_channel(user_id, ch)


def _get_ws_header_values(ws: WebSocket, header_name: str) -> list[str]:
    target = header_name.lower()
    raw_headers = ws.scope.get("headers") or []
    return [
        v.decode("latin-1")
        for k, v in raw_headers
        if k.decode("latin-1").lower() == target
    ]


def _parse_sole_ws_origin(ws: WebSocket) -> str | None:
    origin_values = _get_ws_header_values(ws, "origin")
    if len(origin_values) != 1:
        return None
    return parse_origin_header(origin_values[0])


def _validate_ws_fetch_site(ws: WebSocket) -> bool:
    sfs_values = _get_ws_header_values(ws, "sec-fetch-site")
    if len(sfs_values) > 1:
        return False
    if len(sfs_values) == 1:
        cleaned = sfs_values[0].strip().lower()
        if cleaned and cleaned != "same-origin":
            return False
    return True


def _verified_bind_port() -> int:
    if config_mod._ACTIVE_PANEL_BIND_PORT is not None:
        return int(config_mod._ACTIVE_PANEL_BIND_PORT)
    _, configured_port = get_panel_bind()
    return int(configured_port)


def _validate_ticket_proven_local_ws_authority(
    ws: WebSocket,
    settings: AppSettings,
) -> RequestAuthority | None:
    """Documented ticket-proven WebSocket branch for local ambient authority.

    Browsers cannot attach custom ``X-ONX-Intent`` headers on a WebSocket
    upgrade. Because the ticket was already minted via ``POST /api/v1/ws/ticket``
    with strict same-origin + ``X-ONX-Intent: 1``, the upgrade re-verifies all
    remaining local authority invariants (local profile + loopback bind,
    loopback client peer IP, zero proxy headers, sole loopback Host on the
    verified bind port, ``ws`` -> ``http`` scheme, and compatible Fetch Metadata).
    """
    if not is_local_profile_and_loopback_bound(settings):
        return None

    peer_host = ws.client.host if ws.client else None
    if not is_loopback_client_ip(peer_host):
        return None

    authority = resolve_request_authority(ws, settings)
    if authority is None:
        return None
    if authority.effective_scheme != "http":
        return None
    if authority.has_proxy_headers or not authority.is_loopback_host:
        return None

    effective_port = authority.port if authority.port is not None else 80
    if effective_port != _verified_bind_port():
        return None

    if not _validate_ws_fetch_site(ws):
        return None

    return authority


def _to_utc_timestamp(dt: datetime) -> float:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC).timestamp()
    return dt.astimezone(UTC).timestamp()


@router.post("/api/v1/ws/ticket")
async def issue_ws_ticket(
    request: Request,
    current_user: dict[str, Any] = Depends(get_current_user),  # noqa: B008
) -> JSONResponse:
    """Mint a single-use, 30s opaque WebSocket ticket for same-origin browser/local clients."""
    if request.headers.get("authorization"):
        raise PermissionDenied("Bearer API keys cannot mint WebSocket tickets")

    auth_type = str(current_user.get("auth_type") or "")
    if auth_type not in ("cookie", "local_zero_login"):
        raise PermissionDenied("WebSocket tickets require a browser session or local owner")

    user_id = str(current_user.get("user_id") or "").strip()
    if not user_id:
        raise AuthenticationError("Invalid user authentication")

    settings = ConfigFactory.global_settings()
    sid: str | None = None
    access_expires_at: float | None = None
    local_authority_epoch: int | None = None
    local_capability_verified = False

    if auth_type == "local_zero_login":
        if not is_owner_context(current_user):
            raise PermissionDenied("Local WebSocket tickets require Local Owner authority")
        authority = validate_local_ambient_request(connection=request, settings=settings)
        if authority is None:
            raise PermissionDenied("Untrusted local browser authority")
        local_authority_epoch = current_user.get("local_authority_epoch")
        local_capability_verified = current_user.get("local_capability_verified", False)
        from app.core.persistence.db import database

        async with database.session_factory() as db:
            state = await SQLSystemStateRepository(db).get()
        if (
            state.local_authority_epoch != local_authority_epoch
            or (state.require_local_capability and not local_capability_verified)
        ):
            raise PermissionDenied("Local authority changed; reconnect and retry")
    else:
        authority = validate_browser_mutation_csrf(request, settings)
        sid = str(current_user.get("session_id") or "").strip()
        if not sid:
            raise AuthenticationError("Missing browser session")
        raw_access_cookie = request.cookies.get(ACCESS_COOKIE_NAME, "")
        try:
            claims = verify_access_token(raw_access_cookie)
        except Exception:
            raise AuthenticationError("Invalid session cookie") from None
        if (
            str(claims.get("sub") or "").strip() != user_id
            or str(claims.get("sid") or "").strip() != sid
        ):
            raise AuthenticationError("Session cookie claim mismatch")
        access_expires_at = float(claims["exp"])

    try:
        ticket = _ticket_store.issue(
            user_id=user_id,
            sid=sid,
            origin=authority.canonical_origin,
            authority=authority.canonical_origin,
            auth_type=auth_type,  # type: ignore[arg-type]
            access_expires_at=access_expires_at,
            local_authority_epoch=local_authority_epoch,
            local_capability_verified=local_capability_verified,
        )
    except TicketStoreOverloadError:
        overload_resp = JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={
                "error": "Too many pending WebSocket tickets",
                "error_code": "RATE_LIMITED",
            },
        )
        apply_no_store_headers(overload_resp)
        return overload_resp

    response = JSONResponse(content={"ticket": ticket})
    apply_no_store_headers(response)
    return response


@router.websocket("/ws")
async def websocket_endpoint(
    ws: WebSocket,
    event_bus: EventBus = Depends(get_event_bus),  # noqa: B008
) -> None:
    if _handler is None:
        init_websocket(event_bus)

    # Reject any query string (tickets/tokens are never permitted in URLs).
    if ws.scope.get("query_string"):
        await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
        return

    raw_ticket = parse_ws_ticket_subprotocols(ws)
    if raw_ticket is None:
        await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
        return

    # Atomic single-use pop BEFORE any await (DB lookup or ws.accept()).
    record = _ticket_store.consume(raw_ticket)
    if record is None:
        await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
        return

    parsed_origin = _parse_sole_ws_origin(ws)
    if parsed_origin is None or parsed_origin != record.origin:
        await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
        return

    settings = ConfigFactory.global_settings()
    if record.is_local:
        authority = _validate_ticket_proven_local_ws_authority(ws, settings)
        if (
            authority is None
            or authority.canonical_origin != record.authority
            or authority.canonical_origin != parsed_origin
        ):
            await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
            return
    else:
        if not _validate_ws_fetch_site(ws):
            await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
            return
        try:
            authority = require_valid_browser_authority(ws, settings)
        except PermissionDenied:
            await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
            return
        if (
            authority.canonical_origin != record.authority
            or authority.canonical_origin != parsed_origin
        ):
            await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
            return

    from app.core.persistence.db import database

    if database._session_factory is None:
        await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
        return

    now_utc = datetime.now(UTC)
    admission_gen = _registry.revocation_generation if _registry is not None else None
    live_ctx: dict[str, Any] | None = None
    permissions: set[str] = set()
    auth_expires_at: float | None = None
    sid: str | None = None

    try:
        async with database.session_factory() as db:
            if record.is_local:
                sys_state = await SQLSystemStateRepository(db).get("default")
                access_mode_val = (
                    sys_state.access_mode.value
                    if isinstance(sys_state.access_mode, AccessMode)
                    else str(sys_state.access_mode)
                )
                if (
                    not sys_state.initialized
                    or sys_state.password_configured
                    or access_mode_val != AccessMode.LOCAL.value
                    or record.local_authority_epoch != sys_state.local_authority_epoch
                    or (sys_state.require_local_capability and not record.local_capability_verified)
                ):
                    await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
                    return

                from app.modules.exposure.infrastructure.models import PanelExposureModel

                panel_row = (
                    await db.execute(select(PanelExposureModel).limit(1))
                ).scalar_one_or_none()
                if (
                    panel_row is not None
                    and str(panel_row.desired_state).upper() == "ENABLED"
                    and str(panel_row.method).lower() != "none"
                ):
                    await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
                    return

                user_model = await load_user_model_with_roles(db, record.user_id)
                if user_model is None or not user_model.is_active:
                    await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
                    return

                live_ctx = await load_user_auth_context(db, user_model)
                if not is_owner_context(live_ctx):
                    await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
                    return

                if (
                    "admin:full" in live_ctx.get("permissions", [])
                    and "plugin:manage" not in live_ctx["permissions"]
                ):
                    live_ctx["permissions"] = sorted({*live_ctx["permissions"], "plugin:manage"})
                    live_ctx["scope"] = ",".join(live_ctx["permissions"])
                live_ctx["auth_mode"] = "local_zero_login"
                live_ctx["auth_type"] = "local_zero_login"
                permissions = set(live_ctx.get("permissions", []))
                auth_expires_at = None
                sid = None
            else:
                if not record.sid:
                    await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
                    return

                auth_session = await load_active_session(db, record.sid, now=now_utc)
                if auth_session is None or auth_session.user_id != record.user_id:
                    await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
                    return

                user_model = await load_user_model_with_roles(db, record.user_id)
                if user_model is None or not user_model.is_active:
                    await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
                    return

                live_ctx = await load_user_auth_context(db, user_model)
                live_ctx["auth_type"] = "cookie"
                live_ctx["auth_mode"] = "cookie"
                live_ctx["session_id"] = auth_session.id
                permissions = set(live_ctx.get("permissions", []))

                session_deadline = min(
                    _to_utc_timestamp(auth_session.idle_expires_at),
                    _to_utc_timestamp(auth_session.absolute_expires_at),
                )
                if record.access_expires_at is not None:
                    session_deadline = min(session_deadline, record.access_expires_at)
                if session_deadline <= now_utc.timestamp():
                    await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
                    return

                auth_expires_at = session_deadline
                sid = auth_session.id
    except Exception as exc:
        logger.warning(
            "WebSocket admission check failed: user_id=%s error_type=%s",
            record.user_id,
            type(exc).__name__,
        )
        await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
        return

    if (
        _registry is not None
        and admission_gen is not None
        and _registry.revocation_generation != admission_gen
    ):
        await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
        return

    # Accept strictly with "onx.v1" so the offered ticket subprotocol is never echoed.
    await ws.accept(subprotocol=WS_SUBPROTOCOL)

    if (
        _registry is not None
        and admission_gen is not None
        and _registry.revocation_generation != admission_gen
    ):
        with contextlib.suppress(Exception):
            await asyncio.wait_for(
                ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized"),
                timeout=1.0,
            )
        return

    handler = _handler
    if handler is not None:
        await handler.handle(
            ws,
            record.user_id,
            permissions,
            sid=sid,
            auth_expires_at=auth_expires_at,
            is_local=record.is_local,
            user_context=live_ctx,
            expected_revocation_gen=admission_gen,
        )
