"""API key generation, prefix, scope/expiry validation, Owner-key ceiling, and revocation tests."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.deps import require_exposure_grant, require_server_permission
from app.api.v1.routers.auth import revoke_api_key
from app.core.auth_utils import _resolve_api_key, resolve_bearer_token
from app.core.command_bus import CommandBus, CommandResult
from app.core.exceptions import AuthenticationError, MCSError, PermissionDenied
from app.core.persistence.db import database
from app.core.security import generate_api_key, hash_api_key, hash_password, verify_api_key
from app.modules.auth.domain.aggregate import ApiKey
from app.modules.auth.domain.events import ApiKeyRevokedEvent
from app.modules.auth.infrastructure.models import ApiKeyModel
from app.modules.server.application.commands.restart_server import RestartServerCommand
from app.modules.server.application.commands.start_server import StartServerCommand
from app.modules.server.application.commands.stop_server import StopServerCommand
from app.modules.shared.value_objects import ApiKeyId
from tests.helpers import (
    bootstrap_and_login_owner,
    build_test_app,
    login_browser_client,
    open_test_client,
    seed_api_key,
    seed_server,
    seed_system_state,
    seed_user,
)


class _FakeRequest:
    def __init__(self, path_params: dict[str, str]) -> None:
        self.path_params = path_params
        self.query_params: dict[str, str] = {}
        self.headers: dict[str, str] = {}


def test_api_key_generation_onx_prefix_hashing_and_revoke_event() -> None:
    k1 = generate_api_key()
    k2 = generate_api_key()
    assert k1.startswith("onx_")
    assert not k1.startswith("mcs_")
    assert k1 != k2

    h = hash_api_key(k1)
    assert verify_api_key(k1, h) is True
    assert verify_api_key(k2, h) is False

    key = ApiKey(api_key_id=ApiKeyId("key-123"), name="ci-key", prefix="onx_")
    key.collect_events()
    key.revoke("u-1")
    assert key.is_revoked is True
    events = key.collect_events()
    assert len(events) == 1 and isinstance(events[0], ApiKeyRevokedEvent)
    assert events[0].user_id == "u-1" and events[0].key_name == "ci-key"


@pytest.mark.asyncio
async def test_legacy_mcs_prefix_and_jwt_rejected_by_bearer_resolver() -> None:
    await seed_user("u-leg", "legowner", role="owner")
    legacy_raw = "mcs_legacy_key_0123456789abcdef"
    assert database._session_factory is not None
    async with database._session_factory() as session:
        session.add(
            ApiKeyModel(
                id="ak-legacy",
                user_id="u-leg",
                name="legacy",
                prefix="mcs_lega",
                key_hash=hash_api_key(legacy_raw),
                permissions="server:read",
                is_revoked=False,
            )
        )
        await session.commit()

    async with database._session_factory() as session:
        with pytest.raises(AuthenticationError):
            await resolve_bearer_token(legacy_raw, session)
        with pytest.raises(AuthenticationError):
            await resolve_bearer_token("eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ1LWxlZyJ9.sig", session)


@pytest.mark.asyncio
async def test_sqlite_naive_api_key_expiry_handling() -> None:
    await seed_user("u-exp", "expowner", role="owner")
    now_naive = datetime.now(UTC).replace(tzinfo=None)
    raw_expired = "onx_expired_key_test_123456"
    raw_valid = "onx_valid_key_test_123456"

    assert database._session_factory is not None
    async with database._session_factory() as session:
        session.add(
            ApiKeyModel(
                id="ak-exp",
                user_id="u-exp",
                name="expired",
                prefix="onx_exp",
                key_hash=hash_api_key(raw_expired),
                permissions="server:read",
                expires_at=now_naive - timedelta(hours=1),
                is_revoked=False,
            )
        )
        session.add(
            ApiKeyModel(
                id="ak-val",
                user_id="u-exp",
                name="valid",
                prefix="onx_val",
                key_hash=hash_api_key(raw_valid),
                permissions="server:read",
                expires_at=now_naive + timedelta(hours=2),
                is_revoked=False,
            )
        )
        await session.commit()

    async with database._session_factory() as session:
        with pytest.raises(AuthenticationError, match="expired"):
            await _resolve_api_key(raw_expired, session)
        claims = await _resolve_api_key(raw_valid, session)
        assert claims["user_id"] == "u-exp"
        assert claims["auth_type"] == "api_key"
        assert claims["permissions"] == ["server:read"]


@pytest.mark.asyncio
async def test_owner_api_key_without_global_wildcard_cannot_grant_owner_or_act_as_owner() -> None:
    await seed_system_state(initialized=True, access_mode="GLOBAL")
    await seed_user(
        "u-own-cap", "owncap", role="owner", password_hash=hash_password("OwnCapPass123!")
    )
    restricted_owner_key = await seed_api_key("u-own-cap", ["admin:full", "user:write"])

    app, _, _, _ = build_test_app()
    async with open_test_client(app) as client:
        # Cannot mint global:* even though underlying DB user is Owner
        mint_owner = await client.post(
            "/api/v1/auth/api-keys",
            headers=restricted_owner_key,
            json={"name": "escalate-owner", "permissions": ["global:*"]},
        )
        assert mint_owner.status_code == 403

        # Cannot call Owner-only endpoints
        assert (
            await client.get("/api/v1/exposure/panel", headers=restricted_owner_key)
        ).status_code == 403
        assert (
            await client.put(
                "/api/v1/setup/access-mode",
                headers=restricted_owner_key,
                json={"access_mode": "LOCAL"},
            )
        ).status_code == 403

        # API keys can never mint keys: 403 and no key material is returned.
        mint_admin = await client.post(
            "/api/v1/auth/api-keys",
            headers=restricted_owner_key,
            json={"name": "scoped-ok", "permissions": ["server:read"]},
        )
        assert mint_admin.status_code == 403
        assert "key" not in mint_admin.json()
        assert "onx_" not in mint_admin.text

        # The same account through an interactive session can mint within scope.
        await login_browser_client(client, username="owncap", password="OwnCapPass123!")
        session_mint = await client.post(
            "/api/v1/auth/api-keys",
            json={"name": "scoped-ok", "permissions": ["server:read"]},
        )
        assert session_mint.status_code == 201
        assert session_mint.json()["key"].startswith("onx_")


@pytest.mark.asyncio
async def test_api_key_scope_validation_and_expires_at_bounds() -> None:
    app, _, _, _ = build_test_app()
    async with open_test_client(app) as owner_client:
        await bootstrap_and_login_owner(
            owner_client,
            username="scopeowner",
            password="owner-password-123",
            access_mode="GLOBAL",
        )

        # Unknown / malformed scopes rejected with 422
        for bad_scopes in (
            ["unknown:scope"],
            ["server:read,admin:full"],
            [" server:read"],
            ["global.*"],
        ):
            res = await owner_client.post(
                "/api/v1/auth/api-keys",
                json={"name": "bad-scope", "permissions": bad_scopes},
            )
            assert res.status_code == 422

        now = datetime.now(UTC)
        # Past, naive, and > 1 year expirations rejected with 422
        for bad_exp in (
            (now - timedelta(minutes=5)).isoformat(),
            (now + timedelta(days=366)).isoformat(),
            (now + timedelta(days=10)).replace(tzinfo=None).isoformat(),
        ):
            res = await owner_client.post(
                "/api/v1/auth/api-keys",
                json={
                    "name": "bad-exp",
                    "permissions": ["server:read"],
                    "expires_at": bad_exp,
                },
            )
            assert res.status_code == 422

        # Valid future expiration within 1 year accepted (201) with onx_ prefix
        valid_exp = (now + timedelta(days=30)).isoformat()
        ok = await owner_client.post(
            "/api/v1/auth/api-keys",
            json={
                "name": "bounded-key",
                "permissions": ["server:read"],
                "expires_at": valid_exp,
            },
        )
        assert ok.status_code == 201
        assert ok.json()["key"].startswith("onx_")
        assert ok.json()["prefix"].startswith("onx_")


@pytest.mark.asyncio
async def test_scoped_api_key_cannot_bypass_scope_via_server_ownership() -> None:
    await seed_user("u-own", "srvowner", role="owner")
    await seed_server("srv-1", "Alpha", None, owner_id="u-own")
    req = _FakeRequest(path_params={"server_id": "srv-1"})

    unscoped = {"user_id": "u-own", "roles": [], "permissions": [], "auth_type": "api_key"}
    read_only = {
        "user_id": "u-own",
        "roles": [],
        "permissions": ["server:read"],
        "auth_type": "api_key",
    }

    assert database._session_factory is not None
    async with database._session_factory() as session:
        check_console = require_server_permission("server.{id}.console")
        # Legacy empty-permission keys are denied outright; ownership no longer
        # bypasses the explicit API-key scope check.
        with pytest.raises(PermissionDenied) as exc_unscoped:
            await check_console(request=req, db=session, current_user=unscoped)
        assert exc_unscoped.value.http_status == 403

        with pytest.raises(PermissionDenied) as exc_console:
            await check_console(request=req, db=session, current_user=read_only)
        assert exc_console.value.http_status == 403

        check_view = require_server_permission("server.{id}.view")
        assert (await check_view(request=req, db=session, current_user=read_only))[
            "user_id"
        ] == "u-own"

        check_exp = require_exposure_grant("server.{id}.exposure")
        with pytest.raises(PermissionDenied) as exc_exp:
            await check_exp(request=req, db=session, current_user=read_only)
        assert exc_exp.value.http_status == 403


@pytest.mark.asyncio
async def test_demoting_admin_revokes_and_intersects_api_keys() -> None:
    app, _, _, _ = build_test_app()
    async with (
        open_test_client(app) as owner_client,
        open_test_client(app) as admin_client,
        open_test_client(app) as machine_client,
    ):
        await bootstrap_and_login_owner(
            owner_client,
            username="owner",
            password="owner-password-123",
            access_mode="GLOBAL",
        )

        mk = await owner_client.post(
            "/api/v1/users/manage",
            json={"username": "demote_admin", "password": "admin-password-123", "role": "admin"},
        )
        assert mk.status_code == 201
        target_uid = mk.json()["user_id"]

        await login_browser_client(
            admin_client, username="demote_admin", password="admin-password-123"
        )

        key_res = await admin_client.post(
            "/api/v1/auth/api-keys",
            json={"name": "admin-ci-key", "permissions": ["admin:full", "server:read"]},
        )
        assert key_res.status_code == 201
        raw_key = key_res.json()["key"]
        assert raw_key.startswith("onx_")
        key_hdr = {"Authorization": f"Bearer {raw_key}"}

        assert (await machine_client.get("/api/v1/users", headers=key_hdr)).status_code == 200

        # Demote admin -> viewer with backups denied
        demote = await owner_client.put(
            f"/api/v1/users/{target_uid}/access",
            json={
                "role": "viewer",
                "server_ids": [],
                "all_servers_access": False,
                "denied_permissions": ["backups"],
                "is_active": True,
            },
        )
        assert demote.status_code == 200
        assert (await machine_client.get("/api/v1/users", headers=key_hdr)).status_code == 401

        # Even if an unrevoked key exists in DB, live-role intersection strips elevated/denied perms
        assert database._session_factory is not None
        async with database._session_factory() as sess:
            sess.add(
                ApiKeyModel(
                    id="ak-stale-direct",
                    user_id=target_uid,
                    name="stale",
                    prefix="onx_st",
                    key_hash=hash_api_key("onx_stale_direct_key_999"),
                    permissions="admin:full,server:write,backup:read,server:read",
                    is_revoked=False,
                )
            )
            await sess.commit()

            ctx = await _resolve_api_key("onx_stale_direct_key_999", sess)
            assert ctx["permissions"] == ["server:read"]
            assert ctx["denied_permissions"] == ["backups"]


@pytest.mark.asyncio
async def test_api_key_crud_and_missing_key_returns_404() -> None:
    app, _, _, _ = build_test_app()
    async with open_test_client(app) as owner_client:
        await bootstrap_and_login_owner(
            owner_client,
            username="keyowner",
            password="owner-password-123",
            access_mode="GLOBAL",
        )

        created = await owner_client.post(
            "/api/v1/auth/api-keys",
            json={"name": "deploy", "permissions": ["server:read"]},
        )
        assert created.status_code == 201
        assert created.json()["key"].startswith("onx_")
        key_id = created.json()["api_key_id"]

        listed = await owner_client.get("/api/v1/auth/api-keys")
        assert listed.status_code == 200
        assert any(k["api_key_id"] == key_id for k in listed.json())

        revoked = await owner_client.delete(f"/api/v1/auth/api-keys/{key_id}")
        assert revoked.status_code == 204

    mock_bus = MagicMock(spec=CommandBus)
    mock_bus.send = AsyncMock(
        return_value=CommandResult(success=False, error="Key not found", error_code="NOT_FOUND")
    )
    with pytest.raises(MCSError) as exc_info:
        await revoke_api_key(
            api_key_id="missing", command_bus=mock_bus, current_user={"user_id": "u1"}
        )
    assert exc_info.value.http_status == 404


class _RecordingPowerHandler:
    """Power-boundary stub: records actions, performs no Minecraft/process side effects."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def handle(
        self, command: StartServerCommand | StopServerCommand | RestartServerCommand
    ) -> CommandResult:
        action = {
            StartServerCommand: "start",
            StopServerCommand: "stop",
            RestartServerCommand: "restart",
        }[type(command)]
        self.calls.append(action)
        status = "stopped" if action == "stop" else "running"
        return CommandResult(success=True, data={"server_id": command.server_id, "status": status})


@asynccontextmanager
async def _external_bot_clients(tmp_path: Path):
    app, command_bus, _, _ = build_test_app()
    recorder = _RecordingPowerHandler()
    # Real auth/router/buses/tracked operations stay wired; only the three power
    # command handlers are replaced so no Minecraft/Docker side effects occur.
    for cmd_type in (StartServerCommand, StopServerCommand, RestartServerCommand):
        command_bus.register(cmd_type, recorder)

    # External client: fresh AsyncClient, empty cookie jar, no browser headers.
    async with (
        open_test_client(app) as owner_client,
        open_test_client(app, include_browser_headers=False, cookies={}) as external,
    ):
        owner = await bootstrap_and_login_owner(
            owner_client,
            username="e2eowner",
            password="owner-password-123",
            access_mode="GLOBAL",
        )
        server_id = "srv-key-e2e"
        await seed_server(
            server_id,
            "Key E2E",
            tmp_path / server_id,
            owner_id=owner["user_id"],
            status="stopped",
        )

        async def issue(name: str, perms: list[str]) -> tuple[dict[str, str], str]:
            res = await owner_client.post(
                "/api/v1/auth/api-keys", json={"name": name, "permissions": perms}
            )
            assert res.status_code == 201
            body = res.json()
            return {"Authorization": f"Bearer {body['key']}"}, body["api_key_id"]

        yield owner_client, external, server_id, issue, recorder


@pytest.mark.asyncio
async def test_api_key_bearer_external_client_read_scopes_and_auth_denials(tmp_path: Path) -> None:
    async with _external_bot_clients(tmp_path) as clients:
        owner_client, external, server_id, issue, recorder = clients
        read_hdr, _ = await issue("e2e-read", ["server:read"])
        listed = await external.get("/api/v1/servers", headers=read_hdr)
        assert listed.status_code == 200
        matches = [s for s in listed.json() if s["server_id"] == server_id]
        assert len(matches) == 1 and matches[0]["status"] == "stopped"
        detail = await external.get(f"/api/v1/servers/{server_id}", headers=read_hdr)
        assert detail.status_code == 200
        assert detail.json()["server_id"] == server_id
        assert detail.json()["status"] == "stopped"

        # Explicit server:read alone never reaches the power handler.
        for ep in ("start", "stop", "restart"):
            res = await external.post(f"/api/v1/servers/{server_id}/{ep}", headers=read_hdr)
            assert res.status_code == 403
        assert recorder.calls == []

        settings_hdr, _ = await issue("e2e-settings", ["settings:read"])
        res = await external.get("/api/v1/servers", headers=settings_hdr)
        assert res.status_code == 403
        res = await external.get(f"/api/v1/servers/{server_id}", headers=settings_hdr)
        assert res.status_code == 403

        bogus_hdr = {"Authorization": "Bearer onx_invalid_key_for_e2e_0000"}
        res = await external.get("/api/v1/servers", headers=bogus_hdr)
        assert res.status_code == 401
        res = await external.get(f"/api/v1/servers/{server_id}", headers=bogus_hdr)
        assert res.status_code == 401

        revoke_hdr, revoke_id = await issue("e2e-revoke", ["server:read"])
        res = await external.get("/api/v1/servers", headers=revoke_hdr)
        assert res.status_code == 200
        res = await owner_client.delete(f"/api/v1/auth/api-keys/{revoke_id}")
        assert res.status_code == 204
        res = await external.get("/api/v1/servers", headers=revoke_hdr)
        assert res.status_code == 401
        res = await external.get(f"/api/v1/servers/{server_id}", headers=revoke_hdr)
        assert res.status_code == 401


@pytest.mark.asyncio
async def test_api_key_bearer_power_scopes_are_granular(tmp_path: Path) -> None:
    async with _external_bot_clients(tmp_path) as clients:
        _, external, server_id, issue, recorder = clients
        full_hdr, _ = await issue(
            "e2e-power",
            ["server:read", "server:start", "server:stop", "server:restart"],
        )
        for ep, expected_status in (
            ("start", "running"),
            ("stop", "stopped"),
            ("restart", "running"),
        ):
            res = await external.post(f"/api/v1/servers/{server_id}/{ep}", headers=full_hdr)
            assert res.status_code == 200
            assert res.json()["status"] == expected_status
        assert recorder.calls == ["start", "stop", "restart"]

        start_hdr, _ = await issue("e2e-start-only", ["server:read", "server:start"])
        res = await external.post(f"/api/v1/servers/{server_id}/start", headers=start_hdr)
        assert res.status_code == 200
        res = await external.post(f"/api/v1/servers/{server_id}/stop", headers=start_hdr)
        assert res.status_code == 403
        res = await external.post(f"/api/v1/servers/{server_id}/restart", headers=start_hdr)
        assert res.status_code == 403
        assert recorder.calls == ["start", "stop", "restart", "start"]
