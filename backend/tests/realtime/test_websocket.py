"""WebSocket auth, RBAC v2 scoping, fail-closed errors, delivery, buffering, exec, and telemetry."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.websockets import WebSocketDisconnect

from app.core import config as config_mod
from app.core.event_bus import DomainEvent, EventBus, EventHandler
from app.core.local_capability import (
    LOCAL_CAPABILITY_HEADER,
    issue_local_capability,
    read_local_capability,
)
from app.core.persistence.base import Base
from app.core.persistence.db import create_async_engine, database
from app.core.security import hash_password
from app.core.settings_store import LiveSettings
from app.modules.auth.infrastructure.models import RoleModel, UserModel, UserRoleModel
from app.modules.health.application.event_handlers.server_crashed_handler import (
    HandleServerCrashHandler,
)
from app.modules.monitoring.infrastructure.collector import (
    ContainerStats,
    MetricCollectedEvent,
    MetricsCollector,
    _parse_size_str_to_mb,
    parse_docker_stats_output,
)
from app.modules.server.domain.events import ForgeProvisionProgressEvent
from app.modules.shared.value_objects import ServerId
from app.registration import _register_event_handlers
from app.websocket import endpoint as ws_endpoint
from app.websocket.authentication import WSAuthenticator
from app.websocket.authorization import ChannelAuthorizer
from app.websocket.buffer import BufferedMessage, OfflineMessageBuffer
from app.websocket.dispatcher import WS_DISPATCH_ALLOWLIST, EventDispatcher, MetricsBatcher
from app.websocket.handlers import WSConnectionHandler
from app.websocket.manager import ConnectionRegistry
from app.websocket.rate_limiter import WSRateLimiter
from app.websocket.serializers import MAX_MESSAGE_SIZE, MessageSerializer, WSMessage
from app.websocket.tickets import WS_SUBPROTOCOL, WSTicketStore
from tests.helpers import (
    TEST_BROWSER_ORIGIN,
    TEST_LOCAL_ORIGIN,
    browser_headers,
    build_test_app,
    local_browser_headers,
    seed_api_key,
    seed_server,
)


def _bind_file_db_factory(db_file: Path):
    async def _bind(create_tables: bool = True) -> object:
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}", echo=False)
        if create_tables:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        database._engine = engine
        database._session_factory = async_sessionmaker(
            bind=engine, class_=AsyncSession, expire_on_commit=False
        )
        return engine

    async def _unbind(engine: object) -> None:
        database._engine = None
        database._session_factory = None
        await engine.dispose()  # type: ignore[attr-defined]

    return _bind, _unbind


class _FakeWS:
    def __init__(self) -> None:
        self.sent_bytes: list[bytes] = []
        self.closed = False

    async def send_bytes(self, data: bytes) -> None:
        self.sent_bytes.append(data)

    async def close(self, **_kwargs: Any) -> None:
        self.closed = True

    def frames(self) -> list[dict[str, Any]]:
        return [json.loads(b.decode("utf-8")) for b in self.sent_bytes]


class _QuietWS(_FakeWS):
    def __init__(self) -> None:
        super().__init__()
        self.receiving = asyncio.Event()
        self.disconnected = asyncio.Event()
        self.close_details: dict[str, Any] = {}

    async def receive_text(self) -> str:
        self.receiving.set()
        await self.disconnected.wait()
        raise WebSocketDisconnect

    async def close(self, **kwargs: Any) -> None:
        await super().close(**kwargs)
        self.close_details = kwargs
        self.disconnected.set()


class _ServerStartedEvent(DomainEvent):
    event_type: str = "ServerStartedEvent"
    server_id: str = "srv-test"


class _ServerCrashedEvent(DomainEvent):
    event_type: str = "ServerCrashedEvent"
    server_id: str = "srv-test"


class _BackupEvent(DomainEvent):
    event_type: str = "BackupCompleted"
    server_id: str = "s01"


class _PluginEvent(DomainEvent):
    event_type: str = "PluginInstalled"
    server_id: str = "s01"


class _UserCreatedEvent(DomainEvent):
    event_type: str = "UserCreatedEvent"


class _MetricEvent(DomainEvent):
    event_type: str = "MetricCollectedEvent"
    server_id: str = "srv-test"
    tps: float = 20.0
    players: int = 5
    ram_mb: float = 2048.0
    cpu: float = 45.0


# ---------------------------------------------------------------------------
# Preserved core auth, RBAC v2, local zero-login, and fail-closed DB tests
# ---------------------------------------------------------------------------


@pytest.mark.no_isolated_db
def test_ws_rbac_v2_wildcard_scope_exec_input_and_live_revocation(tmp_path: Path) -> None:
    app, _, _, _ = build_test_app()
    bind, unbind = _bind_file_db_factory(tmp_path / "rbac_ws.db")

    async def _setup():
        engine = await bind(True)
        await seed_server("srv-a", "WS Alpha", tmp_path / "ws_a", port=25575)
        await seed_server("srv-b", "WS Beta", tmp_path / "ws_b", port=25576)
        return engine

    async def _get_uid(username: str) -> str:
        assert database._session_factory is not None
        async with database._session_factory() as sess:
            return str(
                (await sess.execute(select(UserModel).where(UserModel.username == username)))
                .scalar_one()
                .id
            )

    from app.core.bootstrap_token import bootstrap_token_manager

    token = bootstrap_token_manager.ensure_token(None, initialized=False)
    hdrs = browser_headers(TEST_BROWSER_ORIGIN)
    with (
        TestClient(app, base_url=TEST_BROWSER_ORIGIN, headers=hdrs) as owner_tc,
        TestClient(app, base_url=TEST_BROWSER_ORIGIN, headers=hdrs) as viewer_tc,
    ):
        engine = owner_tc.portal.call(_setup)
        try:
            boot = owner_tc.post(
                "/api/v1/setup/bootstrap",
                json={
                    "username": "wsowner",
                    "password": "owner-password-123",
                    "access_mode": "GLOBAL",
                    "bootstrap_token": token,
                },
            )
            assert boot.status_code == 201
            assert (
                owner_tc.post(
                    "/api/v1/auth/login",
                    json={"username": "wsowner", "password": "owner-password-123"},
                ).status_code
                == 200
            )
            assert (
                owner_tc.post(
                    "/api/v1/users/manage",
                    json={
                        "username": "wsviewer",
                        "password": "viewer-password-123",
                        "role": "viewer",
                        "server_ids": ["srv-a"],
                        "denied_permissions": [],
                    },
                ).status_code
                == 201
            )
            assert (
                viewer_tc.post(
                    "/api/v1/auth/login",
                    json={"username": "wsviewer", "password": "viewer-password-123"},
                ).status_code
                == 200
            )
            viewer_id = owner_tc.portal.call(_get_uid, "wsviewer")

            ticket_res = viewer_tc.post("/api/v1/ws/ticket")
            assert ticket_res.status_code == 200
            ticket = ticket_res.json()["ticket"]

            with viewer_tc.websocket_connect(
                f"{TEST_BROWSER_ORIGIN.replace('https:', 'wss:', 1)}/ws",
                subprotocols=[WS_SUBPROTOCOL, f"ticket.{ticket}"],
                headers={"Origin": TEST_BROWSER_ORIGIN},
            ) as ws:
                assert ws.accepted_subprotocol == WS_SUBPROTOCOL
                ws.send_text('{"type": "subscribe", "channels": ["server:*"]}')
                assert b"PERMISSION_DENIED" in ws.receive_bytes()

                ws.send_text('{"type": "subscribe", "channels": ["server:srv-b"]}')
                assert b"PERMISSION_DENIED" in ws.receive_bytes()

                ws.send_text(
                    json.dumps(
                        {"type": "subscribe", "channels": ["server:srv-a", "server:srv-a:console"]}
                    )
                )
                ws.send_text('{"type": "ping"}')
                assert b"pong" in ws.receive_bytes()
                assert (
                    len(owner_tc.portal.call(ws_endpoint._registry.get_by_channel, "server:srv-a"))
                    == 1
                )
                assert (
                    len(
                        owner_tc.portal.call(
                            ws_endpoint._registry.get_by_channel, "server:srv-a:console"
                        )
                    )
                    == 1
                )

                ws.send_text(
                    json.dumps(
                        {
                            "type": "exec_input",
                            "target_type": "server",
                            "target_id": "srv-a",
                            "input": "say hi",
                        }
                    )
                )
                assert b"PERMISSION_DENIED" in ws.receive_bytes()

                # Live console denial prunes console subscription
                assert (
                    owner_tc.put(
                        f"/api/v1/users/{viewer_id}/access",
                        json={
                            "role": "viewer",
                            "server_ids": ["srv-a"],
                            "all_servers_access": False,
                            "denied_permissions": ["console"],
                            "is_active": True,
                        },
                    ).status_code
                    == 200
                )
                assert (
                    len(
                        owner_tc.portal.call(
                            ws_endpoint._registry.get_by_channel, "server:srv-a:console"
                        )
                    )
                    == 0
                )

                # Live disconnect clears remaining subscriptions
                owner_tc.portal.call(ws_endpoint.disconnect_user_sessions, viewer_id)
                assert (
                    len(owner_tc.portal.call(ws_endpoint._registry.get_by_channel, "server:srv-a"))
                    == 0
                )
        finally:
            owner_tc.portal.call(unbind, engine)


@pytest.mark.no_isolated_db
def test_ws_local_zero_login_and_proxy_header_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ONX_DEPLOYMENT_PROFILE", "local")
    monkeypatch.delenv("ONX_PANEL_BIND_HOST", raising=False)
    monkeypatch.delenv("MCS_PANEL_BIND_HOST", raising=False)
    monkeypatch.setattr(config_mod, "_ACTIVE_PANEL_BIND_HOST", None)
    monkeypatch.setattr(config_mod, "_ACTIVE_PANEL_BIND_PORT", None)

    app, _, _, _ = build_test_app()
    bind, unbind = _bind_file_db_factory(tmp_path / "ws_local.db")
    local_hdrs = local_browser_headers(TEST_LOCAL_ORIGIN)

    with TestClient(
        app,
        client=("127.0.0.1", 50010),
        base_url=TEST_LOCAL_ORIGIN,
        headers=local_hdrs,
    ) as tc:
        engine = tc.portal.call(bind, True)
        try:
            # Positive local origin proof: mint ticket and connect with subprotocol
            t_res = tc.post("/api/v1/ws/ticket")
            assert t_res.status_code == 200
            ticket = t_res.json()["ticket"]

            with tc.websocket_connect(
                "/ws",
                subprotocols=[WS_SUBPROTOCOL, f"ticket.{ticket}"],
                headers={
                    "Host": "127.0.0.1:8000",
                    "Origin": TEST_LOCAL_ORIGIN,
                    "Sec-Fetch-Site": "same-origin",
                },
            ) as ws:
                assert ws.accepted_subprotocol == WS_SUBPROTOCOL
                ws.send_text('{"type": "ping"}')
                assert json.loads(ws.receive_bytes().decode("utf-8"))["type"] == "pong"

            # Forwarding, foreign Host and foreign Origin all fail closed.
            for spoofed in (
                {
                    "Host": "127.0.0.1:8000",
                    "Origin": TEST_LOCAL_ORIGIN,
                    "X-Forwarded-For": "198.51.100.1",
                },
                {
                    "Host": "127.0.0.1:8000",
                    "Origin": TEST_LOCAL_ORIGIN,
                    "Forwarded": "for=203.0.113.5",
                },
                {"Host": "evil.attacker.com:8000", "Origin": TEST_LOCAL_ORIGIN},
                {"Host": "127.0.0.1:8000", "Origin": "http://evil.attacker.com:8000"},
            ):
                fresh = tc.post("/api/v1/ws/ticket").json()["ticket"]
                with (
                    pytest.raises(WebSocketDisconnect),
                    tc.websocket_connect(
                        "/ws",
                        subprotocols=[WS_SUBPROTOCOL, f"ticket.{fresh}"],
                        headers=spoofed,
                    ),
                ):
                    pass

            # The policy change invalidates both quiet sockets and unconsumed local tickets.
            monkeypatch.chdir(tmp_path)
            issue_local_capability()
            capability = read_local_capability()
            assert capability is not None
            proof = {LOCAL_CAPABILITY_HEADER: capability}
            policy = "/api/v1/setup/local-capability"
            assert tc.put(policy, json={"require_local_capability": True}).status_code == 403
            upgrade_headers = {"Host": "127.0.0.1:8000", "Origin": TEST_LOCAL_ORIGIN}
            unused = tc.post("/api/v1/ws/ticket").json()["ticket"]
            live = tc.post("/api/v1/ws/ticket").json()["ticket"]
            with tc.websocket_connect(
                "/ws",
                subprotocols=[WS_SUBPROTOCOL, f"ticket.{live}"],
                headers=dict(upgrade_headers),
            ) as ws:
                assert tc.put(
                    policy, json={"require_local_capability": True}, headers=proof,
                ).json() == {"require_local_capability": True}
                with pytest.raises(WebSocketDisconnect) as closed:
                    ws.receive_bytes()
                assert closed.value.code == 1008
                assert closed.value.reason == "Local authority changed"

            with (
                pytest.raises(WebSocketDisconnect),
                tc.websocket_connect(
                    "/ws", subprotocols=[WS_SUBPROTOCOL, f"ticket.{unused}"],
                    headers=dict(upgrade_headers),
                ),
            ):
                pytest.fail("A ticket minted before the policy transition was admitted")
            assert tc.post("/api/v1/ws/ticket").status_code == 401
            fresh = tc.post("/api/v1/ws/ticket", headers=proof).json()["ticket"]
            with tc.websocket_connect(
                "/ws",
                subprotocols=[WS_SUBPROTOCOL, f"ticket.{fresh}"],
                headers=dict(upgrade_headers),
            ) as ws:
                ws.send_text('{"type":"ping"}')
                assert json.loads(ws.receive_bytes())["type"] == "pong"
        finally:
            tc.portal.call(unbind, engine)

    with TestClient(
        app, client=("198.51.100.5", 50011), base_url=TEST_LOCAL_ORIGIN, headers=local_hdrs
    ) as remote:
        engine = remote.portal.call(bind, False)
        try:
            assert remote.post("/api/v1/ws/ticket").status_code == 401
            with pytest.raises(WebSocketDisconnect), remote.websocket_connect("/ws"):
                pass
        finally:
            remote.portal.call(unbind, engine)


@pytest.mark.no_isolated_db
def test_ws_local_zero_login_populates_live_ctx_and_authorizes_console_channels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ONX_DEPLOYMENT_PROFILE", "local")
    monkeypatch.delenv("ONX_PANEL_BIND_HOST", raising=False)
    monkeypatch.delenv("MCS_PANEL_BIND_HOST", raising=False)
    monkeypatch.setattr(config_mod, "_ACTIVE_PANEL_BIND_HOST", None)
    monkeypatch.setattr(config_mod, "_ACTIVE_PANEL_BIND_PORT", None)

    app, _, _, _ = build_test_app()
    bind, unbind = _bind_file_db_factory(tmp_path / "ws_local_subs.db")
    local_hdrs = local_browser_headers(TEST_LOCAL_ORIGIN)

    async def _setup():
        engine = await bind(True)
        await seed_server("srv-local-1", "Local Purpur", tmp_path / "srv_local_1", port=25565)
        return engine

    async def _get_active_subs() -> set[str]:
        assert ws_endpoint._registry is not None
        entries = await ws_endpoint._registry.get_user_connection_entries("local-admin")
        assert entries
        cid = entries[0][0]
        return set(await ws_endpoint._registry.get_subscriptions(cid))

    with TestClient(
        app,
        client=("127.0.0.1", 50012),
        base_url=TEST_LOCAL_ORIGIN,
        headers=local_hdrs,
    ) as tc:
        engine = tc.portal.call(_setup)
        try:
            ticket = tc.post("/api/v1/ws/ticket").json()["ticket"]
            with tc.websocket_connect(
                "/ws",
                subprotocols=[WS_SUBPROTOCOL, f"ticket.{ticket}"],
                headers={
                    "Host": "127.0.0.1:8000",
                    "Origin": TEST_LOCAL_ORIGIN,
                    "Sec-Fetch-Site": "same-origin",
                },
            ) as ws:
                assert ws_endpoint._authorizer is not None
                live_ctx = ws_endpoint._authorizer.get_user_context("local-admin")
                assert live_ctx is not None
                assert live_ctx.get("db_resolved") is True
                assert live_ctx.get("is_active") is True

                channels = ["server:*", "server:srv-local-1:console", "metrics:srv-local-1"]
                ws.send_text(json.dumps({"type": "subscribe", "channels": channels}))
                ws.send_text('{"type": "ping"}')
                reply = json.loads(ws.receive_bytes().decode("utf-8"))
                assert reply["type"] == "pong", f"Unexpected frame before pong: {reply}"

                subs = tc.portal.call(_get_active_subs)
                assert set(channels).issubset(subs)
        finally:
            tc.portal.call(unbind, engine)

    # Remote / unauthenticated connection must still fail closed.
    with TestClient(
        app, client=("203.0.113.10", 50013), base_url=TEST_LOCAL_ORIGIN, headers=local_hdrs
    ) as remote:
        engine = remote.portal.call(bind, False)
        try:
            with pytest.raises(WebSocketDisconnect), remote.websocket_connect("/ws"):
                pass
        finally:
            remote.portal.call(unbind, engine)


@pytest.mark.no_isolated_db
def test_ws_handshake_and_console_permissions_fail_closed(tmp_path: Path) -> None:
    app, _, _, _ = build_test_app()
    bind, unbind = _bind_file_db_factory(tmp_path / "ws_failclosed.db")

    async def _setup():
        engine = await bind(True)
        assert database._session_factory is not None
        async with database._session_factory() as sess:
            sess.add(RoleModel(id="r-view", name="viewer", permissions="server:read"))
            sess.add(
                UserModel(
                    id="u-ws",
                    username="wsuser",
                    password_hash=hash_password("WsUserPass123!"),
                    display_name="WS",
                    is_active=True,
                )
            )
            sess.add(
                UserModel(
                    id="u_writer",
                    username="wswriter",
                    password_hash=hash_password("WsWriterPass123!"),
                    display_name="WS Writer",
                    is_active=True,
                )
            )
            await sess.flush()
            sess.add(UserRoleModel(user_id="u-ws", role_id="r-view"))
            await sess.commit()
        return engine

    hdrs = browser_headers(TEST_BROWSER_ORIGIN)
    with (
        TestClient(app, base_url=TEST_BROWSER_ORIGIN, headers=hdrs) as ws_tc,
        TestClient(app, base_url=TEST_BROWSER_ORIGIN, headers=hdrs) as writer_tc,
    ):
        engine = ws_tc.portal.call(_setup)
        try:
            # Missing subprotocol/ticket rejected with 1008
            with (
                pytest.raises(WebSocketDisconnect) as missing_exc,
                ws_tc.websocket_connect("/ws", headers={"Origin": TEST_BROWSER_ORIGIN}) as ws,
            ):
                ws.receive_bytes()
            assert missing_exc.value.code == 1008

            assert (
                ws_tc.post(
                    "/api/v1/auth/login",
                    json={"username": "wsuser", "password": "WsUserPass123!"},
                ).status_code
                == 200
            )
            tok_db = ws_tc.post("/api/v1/ws/ticket").json()["ticket"]

            # Query credential protocol is unsupported (rejected with 1008)
            with (
                pytest.raises(WebSocketDisconnect) as query_exc,
                ws_tc.websocket_connect(
                    f"/ws?ticket={tok_db}",
                    subprotocols=[WS_SUBPROTOCOL, f"ticket.{tok_db}"],
                    headers={"Origin": TEST_BROWSER_ORIGIN},
                ) as ws,
            ):
                ws.receive_bytes()
            assert query_exc.value.code == 1008

            # Handshake fails closed with 1008 on DB error
            tok_db2 = ws_tc.post("/api/v1/ws/ticket").json()["ticket"]
            with (
                patch(
                    "app.websocket.endpoint.load_user_model_with_roles",
                    side_effect=OperationalError("stmt", {}, Exception("database is locked")),
                ),
                pytest.raises(WebSocketDisconnect) as db_exc,
                ws_tc.websocket_connect(
                    f"{TEST_BROWSER_ORIGIN.replace('https:', 'wss:', 1)}/ws",
                    subprotocols=[WS_SUBPROTOCOL, f"ticket.{tok_db2}"],
                    headers={"Origin": TEST_BROWSER_ORIGIN},
                ) as ws,
            ):
                ws.receive_bytes()
            assert db_exc.value.code == 1008

            # Writer without server:read denied console subscription
            assert (
                writer_tc.post(
                    "/api/v1/auth/login",
                    json={"username": "wswriter", "password": "WsWriterPass123!"},
                ).status_code
                == 200
            )
            writer_ticket = writer_tc.post("/api/v1/ws/ticket").json()["ticket"]
            with writer_tc.websocket_connect(
                f"{TEST_BROWSER_ORIGIN.replace('https:', 'wss:', 1)}/ws",
                subprotocols=[WS_SUBPROTOCOL, f"ticket.{writer_ticket}"],
                headers={"Origin": TEST_BROWSER_ORIGIN},
            ) as ws:
                ws.send_text('{"type": "subscribe", "channels": ["server:s01:console"]}')
                assert b"PERMISSION_DENIED" in ws.receive_bytes()
        finally:
            ws_tc.portal.call(unbind, engine)


@pytest.mark.no_isolated_db
def test_ws_ticket_strict_origin_fake_clock_expiry_one_use_and_revocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _, _, _ = build_test_app()
    bind, unbind = _bind_file_db_factory(tmp_path / "ws_tickets.db")

    fake_now = [1000.0]
    monkeypatch.setattr(
        ws_endpoint,
        "_ticket_store",
        WSTicketStore(ttl_seconds=30.0, clock=lambda: fake_now[0]),
    )

    async def _setup():
        engine = await bind(True)
        assert database._session_factory is not None
        async with database._session_factory() as sess:
            sess.add(RoleModel(id="r-own", name="owner", permissions='["admin:full","global:*"]'))
            sess.add(
                UserModel(
                    id="u-tkt",
                    username="tktuser",
                    password_hash=hash_password("TicketPass123!"),
                    display_name="Ticket User",
                    is_active=True,
                )
            )
            await sess.flush()
            sess.add(UserRoleModel(user_id="u-tkt", role_id="r-own"))
            await sess.commit()
        return engine

    async def _deactivate_user():
        assert database._session_factory is not None
        async with database._session_factory() as sess:
            user = await sess.get(UserModel, "u-tkt")
            assert user is not None
            user.is_active = False
            await sess.commit()

    hdrs = browser_headers(TEST_BROWSER_ORIGIN)
    with TestClient(app, base_url=TEST_BROWSER_ORIGIN, headers=hdrs) as tc:
        engine = tc.portal.call(_setup)
        try:
            # API key cannot mint WS ticket (403)
            api_key_hdr = tc.portal.call(seed_api_key, "u-tkt", ["admin:full", "global:*"])
            assert tc.post("/api/v1/ws/ticket", headers=api_key_hdr).status_code == 403

            assert (
                tc.post(
                    "/api/v1/auth/login",
                    json={"username": "tktuser", "password": "TicketPass123!"},
                ).status_code
                == 200
            )

            # Strict origin mint: foreign Origin rejected with 403
            assert (
                tc.post(
                    "/api/v1/ws/ticket",
                    headers={"Origin": "https://evil.test.local", "X-ONX-Intent": "1"},
                ).status_code
                == 403
            )

            # 1. One-use exactly once + subprotocol negotiated as onx.v1
            t1 = tc.post("/api/v1/ws/ticket").json()["ticket"]
            with tc.websocket_connect(
                f"{TEST_BROWSER_ORIGIN.replace('https:', 'wss:', 1)}/ws",
                subprotocols=[WS_SUBPROTOCOL, f"ticket.{t1}"],
                headers={"Origin": TEST_BROWSER_ORIGIN},
            ) as ws:
                assert ws.accepted_subprotocol == WS_SUBPROTOCOL
                ws.send_text('{"type": "ping"}')
                assert b"pong" in ws.receive_bytes()

            with (
                pytest.raises(WebSocketDisconnect) as replay_exc,
                tc.websocket_connect(
                    f"{TEST_BROWSER_ORIGIN.replace('https:', 'wss:', 1)}/ws",
                    subprotocols=[WS_SUBPROTOCOL, f"ticket.{t1}"],
                    headers={"Origin": TEST_BROWSER_ORIGIN},
                ) as ws,
            ):
                ws.receive_bytes()
            assert replay_exc.value.code == 1008

            # 2. Strict origin mismatch on handshake rejects ticket
            t_origin = tc.post("/api/v1/ws/ticket").json()["ticket"]
            with (
                pytest.raises(WebSocketDisconnect) as origin_exc,
                tc.websocket_connect(
                    "/ws",
                    subprotocols=[WS_SUBPROTOCOL, f"ticket.{t_origin}"],
                    headers={"Origin": "https://evil.test.local"},
                ) as ws,
            ):
                ws.receive_bytes()
            assert origin_exc.value.code == 1008

            # 3. 30s deterministic fake clock expiry
            t_exp = tc.post("/api/v1/ws/ticket").json()["ticket"]
            fake_now[0] = 1030.0
            with (
                pytest.raises(WebSocketDisconnect) as exp_exc,
                tc.websocket_connect(
                    f"{TEST_BROWSER_ORIGIN.replace('https:', 'wss:', 1)}/ws",
                    subprotocols=[WS_SUBPROTOCOL, f"ticket.{t_exp}"],
                    headers={"Origin": TEST_BROWSER_ORIGIN},
                ) as ws,
            ):
                ws.receive_bytes()
            assert exp_exc.value.code == 1008

            # 4. Revoked (logged-out) cookie session cannot mint or admit a ticket
            t_before_logout = tc.post("/api/v1/ws/ticket").json()["ticket"]
            assert tc.post("/api/v1/auth/logout").status_code == 200
            assert tc.post("/api/v1/ws/ticket").status_code == 401
            with (
                pytest.raises(WebSocketDisconnect) as revoked_exc,
                tc.websocket_connect(
                    f"{TEST_BROWSER_ORIGIN.replace('https:', 'wss:', 1)}/ws",
                    subprotocols=[WS_SUBPROTOCOL, f"ticket.{t_before_logout}"],
                    headers={"Origin": TEST_BROWSER_ORIGIN},
                ) as ws,
            ):
                ws.receive_bytes()
            assert revoked_exc.value.code == 1008

            # 5. Deactivated user cannot mint or admit a pending ticket
            assert (
                tc.post(
                    "/api/v1/auth/login",
                    json={"username": "tktuser", "password": "TicketPass123!"},
                ).status_code
                == 200
            )
            t_before_deact = tc.post("/api/v1/ws/ticket").json()["ticket"]
            tc.portal.call(_deactivate_user)
            assert tc.post("/api/v1/ws/ticket").status_code == 401
            with (
                pytest.raises(WebSocketDisconnect) as deact_exc,
                tc.websocket_connect(
                    f"{TEST_BROWSER_ORIGIN.replace('https:', 'wss:', 1)}/ws",
                    subprotocols=[WS_SUBPROTOCOL, f"ticket.{t_before_deact}"],
                    headers={"Origin": TEST_BROWSER_ORIGIN},
                ) as ws,
            ):
                ws.receive_bytes()
            assert deact_exc.value.code == 1008
        finally:
            tc.portal.call(unbind, engine)


@pytest.mark.asyncio
async def test_ws_handler_subscribe_and_exec_fail_closed_on_db_error() -> None:
    reg = ConnectionRegistry()
    authz = ChannelAuthorizer()
    handler = WSConnectionHandler(
        reg, WSAuthenticator(), authz, OfflineMessageBuffer(), WSRateLimiter()
    )
    ws = _FakeWS()
    await reg.register("c1", ws)
    authz.set_user_context(
        "u-1",
        {
            "user_id": "u-1",
            "is_active": True,
            "db_resolved": True,
            "roles": ["admin"],
            "permissions": ["admin:full"],
        },
    )

    with patch(
        "app.websocket.handlers.load_user_model_with_roles",
        side_effect=OperationalError("stmt", {}, Exception("database is locked")),
    ):
        await handler._handle_message(
            "c1", "u-1", {"type": "subscribe", "channels": ["server:srv-1"]}
        )
        await handler._handle_message(
            "c1",
            "u-1",
            {"type": "exec_input", "target_type": "server", "target_id": "srv-1", "input": "stop"},
        )

    frames = ws.frames()
    assert len(frames) == 2 and all(f["code"] == "PERMISSION_DENIED" for f in frames)
    assert await reg.get_by_channel("server:srv-1") == []


# ---------------------------------------------------------------------------
# Serialization limits, rate limiting, authenticator, and channel authorization
# ---------------------------------------------------------------------------


def test_ws_message_serializer_roundtrip_and_size_limit() -> None:
    original = WSMessage("subscribe", {"channels": ["server:*"]})
    parsed = MessageSerializer.deserialize(MessageSerializer.serialize(original))
    assert parsed["type"] == "subscribe"
    assert parsed["channels"] == ["server:*"]

    oversized_msg = WSMessage("event", {"data": "x" * MAX_MESSAGE_SIZE})
    with pytest.raises(ValueError, match="exceeds maximum size"):
        oversized_msg.to_json()

    with pytest.raises(ValueError, match="exceeds maximum size"):
        MessageSerializer.deserialize("x" * (MAX_MESSAGE_SIZE + 1))


def test_ws_rate_limiter_enforces_limit_per_connection() -> None:
    limiter = WSRateLimiter(max_messages=3, window_seconds=60)
    for _ in range(3):
        assert limiter.check("conn1") is True
    assert limiter.check("conn1") is False
    # Other connections have independent buckets
    assert limiter.check("conn2") is True


def test_ws_authenticator_expiry_session_lookup_and_idle() -> None:
    auth = WSAuthenticator()
    now = time.time()
    auth.register_connection("expired", "u1", sid="sid-old", auth_expires_at=now - 10)
    assert auth.is_auth_expired("expired", now=now) is True

    auth.register_connection("live", "u1", sid="sid-live", auth_expires_at=now + 60)
    auth.register_connection("local", "local-admin", is_local=True)
    assert auth.is_auth_expired("live", now=now) is False
    assert auth.is_auth_expired("local", now=now) is False
    assert auth.get_connection_ids_by_session_ids(["sid-live"]) == ["live"]
    assert auth.get_ambient_local_connection_ids() == ["local"]

    info = auth.get_connection("live")
    assert info is not None and info.sid == "sid-live"
    info.last_activity = now - (WSAuthenticator.IDLE_TIMEOUT + 10)
    assert auth.is_idle("live") is True
    auth.update_activity("live")
    assert auth.is_idle("live") is False


def test_channel_authorizer_permissions_console_provision_and_cross_user() -> None:
    ca = ChannelAuthorizer()

    # Cross-user subscription blocked even with user:read
    ca.set_permissions("user-a", {"user:read", "server:read"})
    assert ca.can_subscribe("user-a", "user:user-a") is True
    assert ca.can_subscribe("user-a", "user:user-b") is False

    # Singular server:read grants server, console (view-level), and provision channels
    ca.set_permissions("reader", {"server:read"})
    assert ca.can_subscribe("reader", "server:s01") is True
    assert ca.can_subscribe("reader", "server:*") is True
    assert ca.can_subscribe("reader", "server:s01:console") is True
    assert ca.can_subscribe("reader", "provision:s01") is True
    assert ca.can_subscribe("reader", "provision:*") is True
    assert ca.can_subscribe("reader", "backup:*") is False

    # server:write alone or unrelated permissions do not grant server/console/provision
    ca.set_permissions("writer", {"server:write"})
    assert ca.can_subscribe("writer", "server:s01:console") is False
    ca.set_permissions("backup_only", {"backup:create"})
    assert ca.can_subscribe("backup_only", "server:s01") is False
    assert ca.can_subscribe("backup_only", "plugin:*") is False
    assert ca.can_subscribe("backup_only", "user:u01") is False
    ca.set_permissions("mon_only", {"monitoring:read"})
    assert ca.can_subscribe("mon_only", "monitoring:s01") is False
    ca.set_permissions("user_only", {"user:read"})
    assert ca.can_subscribe("user_only", "provision:srv-1") is False
    assert ca.can_subscribe("nobody", "server:*") is False

    # admin:full grants all channels
    ca.set_permissions("admin", {"admin:full"})
    for channel in (
        "server:*",
        "server:s01",
        "server:s01:console",
        "provision:s01",
        "backup:*",
        "plugin:*",
        "monitoring:s01",
        "metrics:*",
        "auth:*",
        "user:u01",
    ):
        assert ca.can_subscribe("admin", channel) is True

    # Channel syntax validation
    for valid in (
        "server:s01",
        "monitoring:*",
        "server:s01:console",
        "provision:s01",
        "provision:*",
    ):
        assert ChannelAuthorizer.validate_channel(valid) is True
    for invalid in (
        "invalid",
        "",
        "unknown:test",
        "a:b:c",
        "monitoring:s01:other",
        "server:s01:console:extra",
        "provision:s01:invalid",
    ):
        assert ChannelAuthorizer.validate_channel(invalid) is False


@pytest.mark.asyncio
async def test_connection_registry_broadcast_unsubscribe_and_failed_cleanup() -> None:
    reg = ConnectionRegistry()
    good_ws = _FakeWS()
    bad_ws = _FakeWS()

    async def _failing_send(_data: bytes) -> None:
        raise ConnectionResetError("client disconnected")

    bad_ws.send_bytes = _failing_send  # type: ignore[method-assign]

    await reg.register("c_good", good_ws)
    await reg.register("c_bad", bad_ws)
    await reg.subscribe("c_good", "server:s01")
    await reg.subscribe("c_bad", "server:s01")

    assert await reg.broadcast("server:s01", b"hello") == 1
    assert good_ws.sent_bytes == [b"hello"]
    assert await reg.get("c_bad") is None
    assert await reg.get("c_good") is good_ws
    assert await reg.get_channel_subscriber_count("server:s01") == 1

    await reg.unsubscribe("c_good", "server:s01")
    assert await reg.broadcast("server:s01", b"again") == 0


@pytest.mark.asyncio
async def test_ws_quiet_session_expires_without_an_inbound_or_outbound_frame() -> None:
    registry = ConnectionRegistry()
    handler = WSConnectionHandler(
        registry, WSAuthenticator(), ChannelAuthorizer(), OfflineMessageBuffer(), WSRateLimiter()
    )
    ws = _QuietWS()
    # Advance wall time only once the socket is idle, independent of CI scheduling.
    deadline = time.time() + 60
    clock = MagicMock()
    clock.time.side_effect = lambda: deadline if ws.receiving.is_set() else deadline - 60
    with (
        patch("app.websocket.authentication.time", clock),
        patch("app.websocket.manager.time", clock),
        patch("app.websocket.handlers.time", clock),
    ):
        await asyncio.wait_for(
            handler.handle(ws, "u", {"server:read"}, sid="s", auth_expires_at=deadline),
            timeout=1,
        )
    assert ws.receiving.is_set()
    assert ws.close_details == {"code": 1008, "reason": "Authentication expired"}
    assert ws.sent_bytes == []
    assert registry.active_connections == 0


@pytest.mark.asyncio
async def test_ws_fanout_isolates_blocked_and_unauthorized_recipients() -> None:
    registry = ConnectionRegistry(send_timeout=0.25)
    slow_started = asyncio.Event()
    good_received = asyncio.Event()

    class Slow(_FakeWS):
        async def send_bytes(self, data: bytes) -> None:
            slow_started.set()
            await asyncio.Future()
            await super().send_bytes(data)

    class Good(_FakeWS):
        async def send_bytes(self, data: bytes) -> None:
            await super().send_bytes(data)
            good_received.set()

    good, slow, denied = Good(), Slow(), _FakeWS()
    await registry.register("good", good)
    await registry.register("slow", slow)
    await registry.register("denied", denied, channel_authorizer=lambda _channel: False)
    for connection_id in ("good", "slow", "denied"):
        await registry.subscribe(connection_id, "server:s01")
    await registry.subscribe("good", "server:*")

    fanout = asyncio.create_task(registry.broadcast_channels({"server:s01", "server:*"}, b"frame"))
    await asyncio.wait_for(slow_started.wait(), 1)
    await asyncio.wait_for(good_received.wait(), 1)
    assert not fanout.done()
    assert await fanout == 1
    assert good.sent_bytes == [b"frame"]
    assert denied.sent_bytes == []
    assert slow.closed


@pytest.mark.asyncio
async def test_ws_revoke_cancels_a_blocked_send_before_deregistering() -> None:
    registry = ConnectionRegistry()
    sending, cancelled = asyncio.Event(), asyncio.Event()

    class Blocked(_FakeWS):
        async def send_bytes(self, data: bytes) -> None:
            sending.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            await super().send_bytes(data)

    ws = Blocked()
    await registry.register("connection", ws)
    sending_task = asyncio.create_task(registry.send("connection", b"private"))
    await asyncio.wait_for(sending.wait(), 1)
    await registry.invalidate_connections(["connection"], reason="Session revoked")
    assert not await sending_task
    assert cancelled.is_set() and ws.closed and ws.sent_bytes == []


# ---------------------------------------------------------------------------
# Offline buffer, reconnect state_sync drain, and refresh_token validation
# ---------------------------------------------------------------------------


def test_offline_buffer_max_events_ttl_and_clear() -> None:
    buf = OfflineMessageBuffer(max_events=3, ttl_seconds=60)
    now = time.time()
    for i in range(5):
        buf.add("u1", BufferedMessage({"seq": i}, now, ["server:*"]))
    assert len(buf.get_pending("u1")) == 3

    buf.clear("u1")
    assert buf.get_pending("u1") == []

    expiring = OfflineMessageBuffer(ttl_seconds=0)
    expiring.add("u1", BufferedMessage({"type": "event"}, now - 10, ["server:*"]))
    expiring._last_cleanup = 0.0
    assert expiring.get_pending("u1") == []


@pytest.mark.asyncio
async def test_offline_buffer_preserves_bindings_fills_on_disconnect_and_drains_on_reconnect() -> (
    None
):
    eb = EventBus()
    reg = ConnectionRegistry()
    auth = WSAuthenticator()
    authz = ChannelAuthorizer()
    buf = OfflineMessageBuffer()
    disp = EventDispatcher(reg, buf, eb, authz)
    handler = WSConnectionHandler(reg, auth, authz, buf, WSRateLimiter())
    await disp.start(event_types=["ServerStartedEvent"])

    try:
        ws1 = _FakeWS()
        await reg.register("c1", ws1)
        await reg.link_user("alice", "c1")
        await reg.subscribe("c1", "server:*")
        await reg.bind_user_channel("alice", "server:*")
        authz.set_user_context(
            "alice",
            {"user_id": "alice", "permissions": ["admin:full"], "is_active": True},
        )

        # Disconnect preserves user channel bindings while clearing active connections
        await reg.deregister("c1")
        assert "server:*" in reg._user_channel_bindings.get("alice", set())
        assert "alice" not in reg._user_connections

        # Publish while offline -> buffered
        await eb.publish(_ServerStartedEvent())
        assert len(buf.get_pending("alice")) == 1

        # Reconnect -> handler drains via state_sync and clears buffer
        ws2 = _FakeWS()
        await reg.register("c2", ws2)
        await reg.link_user("alice", "c2")
        auth.register_connection("c2", "alice")
        await handler._send_pending_events("c2", "alice")

        sync_frames = [f for f in ws2.frames() if f.get("type") == "state_sync"]
        assert len(sync_frames) == 1
        assert len(sync_frames[0]["events"]) == 1
        assert buf.get_pending("alice") == []
    finally:
        await disp.stop()


@pytest.mark.asyncio
async def test_offline_buffer_drain_filters_events_after_permission_downgrade() -> None:
    reg = ConnectionRegistry()
    authz = ChannelAuthorizer()
    buf = OfflineMessageBuffer()
    auth = WSAuthenticator()
    handler = WSConnectionHandler(reg, auth, authz, buf, WSRateLimiter())

    buf.add(
        "bob",
        BufferedMessage(
            data={"event_type": "ServerStartedEvent", "server_id": "srv-x"},
            timestamp=time.time(),
            channels=["server:*"],
        ),
    )

    ws = _FakeWS()
    await reg.register("c-new", ws)
    await reg.link_user("bob", "c-new")
    auth.register_connection("c-new", "bob")
    authz.set_permissions("bob", set())  # downgraded: no server:read

    await handler._send_pending_events("c-new", "bob")
    assert buf.get_pending("bob") == []
    assert [f for f in ws.frames() if f.get("type") == "state_sync"] == []


@pytest.mark.asyncio
async def test_ws_handler_rejects_deprecated_refresh_token_message() -> None:
    reg = ConnectionRegistry()
    auth = WSAuthenticator()
    authz = ChannelAuthorizer()
    handler = WSConnectionHandler(reg, auth, authz, OfflineMessageBuffer(), WSRateLimiter())

    ws = _FakeWS()
    await reg.register("c1", ws)
    auth.register_connection("c1", "user-1", sid="sid-1", auth_expires_at=time.time() + 300)
    authz.set_permissions("user-1", set())

    await handler._handle_message(
        "c1", "user-1", {"type": "refresh_token", "token": "legacy.jwt.token"}
    )
    assert ws.frames()[-1]["type"] == "error"
    assert authz.can_subscribe("user-1", "server:s01") is False


# ---------------------------------------------------------------------------
# EventDispatcher allowlist, service lifecycle, crash-chain timeouts, metrics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ws_services_lifecycle_subscriptions_and_batcher_interval() -> None:
    eb = EventBus()
    ws_endpoint.init_websocket(eb)

    custom = LiveSettings(metrics_interval_seconds=1.5)
    with patch("app.websocket.endpoint.get_live_settings", return_value=custom):
        await ws_endpoint.start_websocket_services()
        try:
            assert ws_endpoint._batcher is not None
            assert ws_endpoint._batcher._window_seconds == 1.5
            subscribed = set(eb._subscribers.keys())
            assert set(WS_DISPATCH_ALLOWLIST).issubset(subscribed)
        finally:
            await ws_endpoint.stop_websocket_services()

    # Stop cancels all allowlist subscriptions
    for et in WS_DISPATCH_ALLOWLIST:
        assert not [s for s in eb._subscribers.get(et, []) if not s.cancelled]

    # Restart does not duplicate active subscriptions
    await ws_endpoint.start_websocket_services()
    try:
        active = [s for s in eb._subscribers.get("ServerStartedEvent", []) if not s.cancelled]
        assert len(active) == 1
    finally:
        await ws_endpoint.stop_websocket_services()


@pytest.mark.asyncio
async def test_event_dispatcher_channel_resolution_delivery_and_privacy_allowlist() -> None:
    eb = EventBus()
    reg = ConnectionRegistry()
    authz = ChannelAuthorizer()
    authz.set_user_context(
        "admin_user",
        {"user_id": "admin_user", "permissions": ["admin:full"], "is_active": True},
    )
    disp = EventDispatcher(reg, OfflineMessageBuffer(), eb, authz)

    # Privacy & duplicate-metrics guard on allowlist
    for excluded in (
        "MetricCollectedEvent",
        "MetricRecordedEvent",
        "UserCreatedEvent",
        "UserLoggedInEvent",
        "ApiKeyCreatedEvent",
    ):
        assert excluded not in WS_DISPATCH_ALLOWLIST
    assert "ForgeProvisionProgressEvent" in WS_DISPATCH_ALLOWLIST

    # Channel routing
    assert {"server:srv-test", "server:*"}.issubset(disp._resolve_channels(_ServerStartedEvent()))
    assert "backup:*" in disp._resolve_channels(_BackupEvent())
    assert "plugin:*" in disp._resolve_channels(_PluginEvent())
    assert "server:*" in disp._resolve_channels(DomainEvent(event_type="UnknownEvent"))
    prov_channels = disp._resolve_channels(
        ForgeProvisionProgressEvent(
            server_id=ServerId("srv-prov-1"),
            stage="downloading_libraries",
            percent=42,
            message="Downloading...",
        )
    )
    assert {"provision:srv-prov-1", "server:srv-prov-1", "server:*"}.issubset(prov_channels)

    # Delivery vs exclusion
    ws = _FakeWS()
    await reg.register("c1", ws)
    await reg.link_user("admin_user", "c1")
    await reg.subscribe("c1", "server:*")
    await disp.start(event_types=WS_DISPATCH_ALLOWLIST)
    try:
        await eb.publish(_ServerStartedEvent())
        await eb.publish(_ServerCrashedEvent())
        await eb.publish(_MetricEvent())
        await eb.publish(_UserCreatedEvent())
    finally:
        await disp.stop()

    delivered_types = [f["event"]["event_type"] for f in ws.frames() if f.get("type") == "event"]
    assert delivered_types == ["ServerStartedEvent", "ServerCrashedEvent"]


@pytest.mark.asyncio
async def test_crash_chain_wiring_and_per_subscriber_timeout_override() -> None:
    eb = EventBus()
    _register_event_handlers(eb)

    crash_subs = eb._subscribers.get("ServerCrashedEvent", [])
    assert crash_subs
    assert any(isinstance(s.handler, HandleServerCrashHandler) for s in crash_subs)
    assert crash_subs[0].timeout == 60.0

    for et in ("CrashClassifiedEvent", "RuntimeHealthSignalEvent", "IntegrityCheckFailedEvent"):
        subs = eb._subscribers.get(et, [])
        assert subs and subs[0].timeout is None

    # Per-subscriber timeout override honored over global timeout
    bus = EventBus()
    bus.retry_attempts = 1
    bus._subscriber_timeout = 0.25
    fast_done: list[bool] = []
    slow_done: list[bool] = []

    class _HangingFast(EventHandler):
        async def handle(self, _event: DomainEvent) -> None:
            await asyncio.Event().wait()
            fast_done.append(True)

    class _CompletingSlow(EventHandler):
        async def handle(self, _event: DomainEvent) -> None:
            await asyncio.sleep(0.03)
            slow_done.append(True)

    bus.subscribe("TimeoutProbe", _HangingFast(), timeout=0.02)
    bus.subscribe("TimeoutProbe", _CompletingSlow())
    await bus.publish(DomainEvent(event_type="TimeoutProbe"))

    assert not fast_done
    assert slow_done == [True]
    assert bus.dead_letter_count == 1


@pytest.mark.asyncio
async def test_metrics_batcher_bridge_and_concurrent_flush_snapshot() -> None:
    eb = EventBus()
    reg = ConnectionRegistry()
    batcher = MetricsBatcher(reg, window_seconds=0.1)
    eb.subscribe("MetricCollectedEvent", ws_endpoint.MetricsBridgeHandler(batcher))

    ws = _FakeWS()
    await reg.register("c1", ws)
    await reg.subscribe("c1", "metrics:s01")

    await eb.publish(
        MetricCollectedEvent(server_id="s01", tps=19.5, players=3, ram_mb=2048.0, cpu=45.0)
    )
    await batcher._flush()

    frames = ws.frames()
    assert len(frames) == 1
    assert frames[0]["type"] == "metrics_batch"
    assert frames[0]["server_id"] == "s01"
    sample = frames[0]["samples"][0]
    assert sample["tps"] == 19.5
    assert sample["players"] == 3
    assert sample["ram_mb"] == 2048.0
    assert sample["cpu"] == 45.0
    assert isinstance(sample["ts"], float)

    # Flush must snapshot before awaiting broadcast so concurrent samples are not lost
    async def _broadcast_with_concurrent_sample(_channel: str, _data: bytes) -> int:
        await batcher.add_sample("s02", {"ts": 2.0})
        return 1

    reg.broadcast = _broadcast_with_concurrent_sample  # type: ignore[method-assign]
    await batcher.add_sample("s01", {"ts": 1.0})
    await batcher._flush()

    assert "s01" not in batcher._samples
    assert len(batcher._samples["s02"]) == 1


# ---------------------------------------------------------------------------
# Telemetry parsing/merging and WS exec_input / exec_resize
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_docker_stats_parsing_and_collector_merging() -> None:
    assert _parse_size_str_to_mb("512MiB") == 512.0
    assert _parse_size_str_to_mb("1.5GiB") == 1.5 * 1024.0
    assert _parse_size_str_to_mb("1024KiB") == 1.0
    assert _parse_size_str_to_mb("") == 0.0

    raw_output = "\n".join(
        [
            json.dumps(
                {
                    "Name": "onx-server-s01",
                    "Container": "c01",
                    "CPUPerc": "25.5%",
                    "MemUsage": "1.2GiB / 4GiB",
                    "NetIO": "15MB / 5MB",
                    "BlockIO": "100MB / 50MB",
                }
            ),
            json.dumps(
                {
                    "Name": "onx-test-t01",
                    "Container": "c02",
                    "CPUPerc": "350.0%",  # multi-core burst clamped to <= 100
                    "MemUsage": "800MiB / 2GiB",
                    "NetIO": "2MB / 1MB",
                    "BlockIO": "10MB / 5MB",
                }
            ),
            "invalid json line",
        ]
    )
    stats = parse_docker_stats_output(raw_output)
    assert stats["onx-server-s01"].ram_used_mb == 1.2 * 1024.0
    assert stats["onx-server-s01"].net_rx_mb == 15.0
    assert stats["onx-server-s01"].block_read_mb == 100.0
    assert stats["onx-test-t01"].ram_used_mb == 800.0
    assert stats["onx-test-t01"].cpu_percent <= 100.0

    # MetricsCollector merges cached docker stats for live servers and test runs
    eb = MagicMock()
    eb.publish = AsyncMock()
    collector = MetricsCollector(event_bus=eb)
    collector._docker_stats_cache = {
        "onx-server-srv1": ContainerStats(
            name="onx-server-srv1",
            cpu_percent=12.5,
            ram_used_mb=1500.0,
            net_rx_mb=20.0,
            net_tx_mb=10.0,
            block_read_mb=50.0,
            block_write_mb=25.0,
        ),
        "onx-test-run-1": ContainerStats(
            name="onx-test-run-1",
            cpu_percent=45.0,
            ram_used_mb=2048.0,
        ),
    }

    fake_server = MagicMock()
    fake_server.runtime.pid = 9999
    fake_server.runtime.external_id = "onx-server-srv1"
    fake_server.runtime.host = "127.0.0.1"
    fake_server.deployment = None

    with (
        patch(
            "app.modules.server.infrastructure.repository.SQLServerRepository.get",
            new_callable=AsyncMock,
            return_value=fake_server,
        ),
        patch.object(collector, "_rcon_clients", {}),
        patch(
            "app.modules.monitoring.infrastructure.repository.SQLMetricRepository.record",
            new_callable=AsyncMock,
        ),
    ):
        metrics = await collector.collect("srv1")
        assert metrics.ram_used_mb == 1500.0
        assert metrics.cpu_percent == 12.5
        assert metrics.net_rx_mb == 20.0
        assert metrics.block_read_mb == 50.0

    eb.publish.reset_mock()
    m_test = await collector.collect_test_run("run-1")
    assert m_test is not None
    assert m_test.server_id == "test:run-1"
    assert m_test.ram_used_mb == 2048.0
    assert m_test.tps is None
    eb.publish.assert_called_once()
    assert await collector.collect_test_run("run-disappeared") is None


@pytest.mark.asyncio
async def test_ws_exec_input_live_server_auth_dispatch_and_no_runtime() -> None:
    handler = WSConnectionHandler(
        ConnectionRegistry(),
        WSAuthenticator(),
        ChannelAuthorizer(),
        OfflineMessageBuffer(),
        WSRateLimiter(),
    )

    fake_server = MagicMock()
    fake_server.runtime.provider = "docker"
    fake_server.runtime.external_id = "onx-server-s01"
    fake_provider = MagicMock()
    fake_provider.write_exec_input = AsyncMock(return_value="Executed command successfully")

    mock_repo = MagicMock()
    mock_repo.get = AsyncMock(return_value=fake_server)

    # 1. Authorized console user -> exec_result
    handler._authorizer.set_permissions("u_admin", {"server.s01.console"})
    ws_ok = _FakeWS()
    await handler._registry.register("c_1", ws_ok)
    with (
        patch(
            "app.modules.server.infrastructure.repository.SQLServerRepository",
            return_value=mock_repo,
        ),
        patch(
            "app.modules.server.infrastructure.providers.provider_factory.get",
            return_value=fake_provider,
        ),
    ):
        await handler._handle_message(
            "c_1",
            "u_admin",
            {"type": "exec_input", "target_type": "server", "target_id": "s01", "input": "say Hi"},
        )
    resp_ok = ws_ok.frames()[0]
    assert resp_ok["type"] == "exec_result"
    assert resp_ok["output"] == "Executed command successfully"
    fake_provider.write_exec_input.assert_called_once()

    # 2. Viewer with server:read -> PERMISSION_DENIED
    handler._authorizer.set_permissions("u_viewer", {"server:read"})
    ws_denied = _FakeWS()
    await handler._registry.register("c_2", ws_denied)
    with patch(
        "app.modules.server.infrastructure.repository.SQLServerRepository",
        return_value=mock_repo,
    ):
        await handler._handle_message(
            "c_2",
            "u_viewer",
            {"type": "exec_input", "target_type": "server", "target_id": "s01", "input": "stop"},
        )
    assert ws_denied.frames()[0]["code"] == "PERMISSION_DENIED"

    # 3. Server without active runtime -> EXEC_FAILED
    fake_server.runtime = None
    ws_no_rt = _FakeWS()
    await handler._registry.register("c_3", ws_no_rt)
    with patch(
        "app.modules.server.infrastructure.repository.SQLServerRepository",
        return_value=mock_repo,
    ):
        await handler._handle_message(
            "c_3",
            "u_admin",
            {"type": "exec_input", "target_type": "server", "target_id": "s01", "input": "say Hi"},
        )
    resp_no_rt = ws_no_rt.frames()[0]
    assert resp_no_rt["code"] == "EXEC_FAILED"
    assert "no active runtime process" in resp_no_rt["message"]


@pytest.mark.asyncio
async def test_ws_exec_input_test_container_and_exec_resize() -> None:
    handler = WSConnectionHandler(
        ConnectionRegistry(),
        WSAuthenticator(),
        ChannelAuthorizer(),
        OfflineMessageBuffer(),
        WSRateLimiter(),
    )

    fake_test_run = MagicMock(id="tr-100", server_id="srv-parent")
    fake_provider = MagicMock()
    fake_provider.write_exec_input = AsyncMock(return_value="[Test Server] Bot command executed")

    async def _fake_execute(_stmt: Any) -> Any:
        res = MagicMock()
        res.scalar_one_or_none.return_value = fake_test_run
        return res

    mock_session = AsyncMock()
    mock_session.execute = _fake_execute
    mock_factory = MagicMock()
    mock_factory.return_value.__aenter__ = AsyncMock(return_value=mock_session)
    mock_factory.return_value.__aexit__ = AsyncMock(return_value=None)

    # 1. Authorized test executor -> dispatches to onx-test-tr-100
    handler._authorizer.set_permissions("u_tester", {"server:test:execute"})
    ws_ok = _FakeWS()
    await handler._registry.register("c_1", ws_ok)
    with (
        patch.object(database, "_session_factory", mock_factory),
        patch(
            "app.modules.server.infrastructure.providers.provider_factory.get",
            return_value=fake_provider,
        ),
    ):
        await handler._handle_message(
            "c_1",
            "u_tester",
            {
                "type": "exec_input",
                "target_type": "test",
                "target_id": "tr-100",
                "input": "time set day",
            },
        )
    resp = ws_ok.frames()[0]
    assert resp["type"] == "exec_result"
    assert resp["target_type"] == "test"
    assert resp["output"] == "[Test Server] Bot command executed"
    assert fake_provider.write_exec_input.call_args[0][0].external_id == "onx-test-tr-100"

    # 2. User with console perm on unrelated server -> PERMISSION_DENIED
    handler._authorizer.set_permissions("u_other", {"server.other_server.console"})
    ws_denied = _FakeWS()
    await handler._registry.register("c_2", ws_denied)
    with patch.object(database, "_session_factory", mock_factory):
        await handler._handle_message(
            "c_2",
            "u_other",
            {
                "type": "exec_input",
                "target_type": "test",
                "target_id": "tr-100",
                "input": "kill @e",
            },
        )
    assert ws_denied.frames()[0]["code"] == "PERMISSION_DENIED"

    # 3. exec_resize ack
    ws_resize = _FakeWS()
    await handler._registry.register("c_3", ws_resize)
    await handler._handle_message(
        "c_3", "u_tester", {"type": "exec_resize", "cols": 120, "rows": 40}
    )
    assert ws_resize.frames()[0] == {"type": "exec_resize_ack", "cols": 120, "rows": 40}
