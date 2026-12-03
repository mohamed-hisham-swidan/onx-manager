"""API key generation, expiry, scope isolation, revocation, and admin-demotion tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.deps import require_exposure_grant, require_server_permission
from app.api.v1.routers.auth import revoke_api_key
from app.core.auth_utils import _resolve_api_key
from app.core.command_bus import CommandBus, CommandResult
from app.core.exceptions import AuthenticationError, MCSError, PermissionDenied
from app.core.persistence.db import database
from app.core.security import generate_api_key, hash_api_key, verify_api_key
from app.modules.auth.domain.aggregate import ApiKey
from app.modules.auth.domain.events import ApiKeyRevokedEvent
from app.modules.auth.infrastructure.models import ApiKeyModel
from app.modules.shared.value_objects import ApiKeyId
from tests.helpers import open_test_client, seed_server, seed_user


class _FakeRequest:
    def __init__(self, path_params: dict[str, str]) -> None:
        self.path_params = path_params
        self.query_params: dict[str, str] = {}
        self.headers: dict[str, str] = {}


def test_api_key_generation_hashing_and_revoke_event() -> None:
    k1 = generate_api_key()
    k2 = generate_api_key()
    assert k1.startswith("mcs_")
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
        assert (await check_console(request=req, db=session, current_user=unscoped))[
            "user_id"
        ] == "u-own"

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
    from app.core.bootstrap_token import bootstrap_token_manager

    token = bootstrap_token_manager.ensure_token(None, initialized=False)
    async with open_test_client() as client:
        boot = await client.post(
            "/api/v1/setup/bootstrap",
            json={
                "username": "owner",
                "password": "owner-password-123",
                "access_mode": "GLOBAL",
                "bootstrap_token": token,
            },
        )
        assert boot.status_code == 201
        owner_hdr = {"Authorization": f"Bearer {boot.json()['access_token']}"}

        mk = await client.post(
            "/api/v1/users/manage",
            headers=owner_hdr,
            json={"username": "demote_admin", "password": "admin-password-123", "role": "admin"},
        )
        assert mk.status_code == 201
        target_uid = mk.json()["user_id"]

        login = await client.post(
            "/api/v1/auth/login",
            json={"username": "demote_admin", "password": "admin-password-123"},
        )
        admin_hdr = {"Authorization": f"Bearer {login.json()['access_token']}"}

        key_res = await client.post(
            "/api/v1/auth/api-keys",
            headers=admin_hdr,
            json={"name": "admin-ci-key", "permissions": ["admin:full", "server:read"]},
        )
        assert key_res.status_code == 201
        raw_key = key_res.json()["key"]
        key_hdr = {"Authorization": f"Bearer {raw_key}"}

        assert (await client.get("/api/v1/users", headers=key_hdr)).status_code == 200

        # Demote admin -> viewer with backups denied
        demote = await client.put(
            f"/api/v1/users/{target_uid}/access",
            headers=owner_hdr,
            json={
                "role": "viewer",
                "server_ids": [],
                "all_servers_access": False,
                "denied_permissions": ["backups"],
                "is_active": True,
            },
        )
        assert demote.status_code == 200
        assert (await client.get("/api/v1/users", headers=key_hdr)).status_code == 401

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
    from app.core.bootstrap_token import bootstrap_token_manager

    token = bootstrap_token_manager.ensure_token(None, initialized=False)
    async with open_test_client() as client:
        boot = await client.post(
            "/api/v1/setup/bootstrap",
            json={
                "username": "keyowner",
                "password": "owner-password-123",
                "access_mode": "GLOBAL",
                "bootstrap_token": token,
            },
        )
        owner_hdr = {"Authorization": f"Bearer {boot.json()['access_token']}"}

        created = await client.post(
            "/api/v1/auth/api-keys",
            headers=owner_hdr,
            json={"name": "deploy", "permissions": ["server:read"]},
        )
        assert created.status_code == 201
        key_id = created.json()["api_key_id"]

        listed = await client.get("/api/v1/auth/api-keys", headers=owner_hdr)
        assert listed.status_code == 200
        assert any(k["api_key_id"] == key_id for k in listed.json())

        revoked = await client.delete(f"/api/v1/auth/api-keys/{key_id}", headers=owner_hdr)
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
