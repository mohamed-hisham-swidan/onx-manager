"""Windows POSIX-guard API contract tests for modpacks and Change Version endpoints.

Runs natively on Windows CI and simulates ``os.name == "nt"`` on POSIX CI so
every mutation/execution route in ``modpacks_upgrades.py`` is verified to fail
closed with HTTP 501 ``CAS_UNSUPPORTED_PLATFORM`` (never HTTP 500 or an
unhandled ``NotImplementedError``).
"""

from __future__ import annotations

import os
import secrets
import uuid

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.deps import get_event_bus
from app.core.event_bus import EventBus
from app.core.persistence.base import Base
from app.core.persistence.db import create_async_engine, database
from app.core.security import hash_api_key
from app.main import create_app
from app.modules.auth.infrastructure.models import ApiKeyModel, RoleModel, UserModel
from app.modules.server.infrastructure.models import ServerModel


@pytest.mark.asyncio
async def test_windows_modpack_and_upgrade_endpoints_return_501(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every modpack, upgrade, and LEC mutation route returns 501 on Windows."""
    from app.api.v1.routers import modpacks_upgrades as mu_router

    monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
    monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
    if os.name != "nt":

        class _NtOsProxy:
            name = "nt"

            def __getattr__(self, item: str) -> object:
                return getattr(os, item)

        monkeypatch.setattr(mu_router, "os", _NtOsProxy())

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    prev_engine = database._engine
    prev_factory = database._session_factory
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_factory = async_sessionmaker(
            bind=engine, class_=AsyncSession, expire_on_commit=False
        )
        database._engine = engine
        database._session_factory = session_factory

        raw_key = f"onx_{secrets.token_hex(24)}"
        async with session_factory() as session:
            role = RoleModel(
                id=str(uuid.uuid4()),
                name="owner",
                description="Windows POSIX guard test owner",
                permissions="global:*",
            )
            user = UserModel(
                id=str(uuid.uuid4()),
                username="win-guard-owner",
                display_name="Windows Guard Owner",
                password_hash="!test-disabled",
                is_active=True,
                roles=[role],
            )
            api_key = ApiKeyModel(
                id=str(uuid.uuid4()),
                user_id=user.id,
                name="win-guard-key",
                prefix=raw_key[:12],
                key_hash=hash_api_key(raw_key),
                permissions="global:*",
                is_revoked=False,
            )
            server = ServerModel(
                id="srv-win-1",
                name="Windows Test Server",
                server_type="fabric",
                minecraft_version="1.21.1",
                mode="simple",
            )
            session.add_all([role, user, server])
            await session.flush()
            session.add(api_key)
            await session.commit()

        app = create_app()
        event_bus = EventBus()
        app.dependency_overrides[get_event_bus] = lambda: event_bus
        headers = {"Authorization": f"Bearer {raw_key}"}
        sid = "srv-win-1"
        uid = "upg-win-1"

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            cases = [
                (
                    f"/api/v1/servers/{sid}/modpacks/inspect",
                    {
                        "files": {
                            "file": (
                                "pack.mrpack",
                                b"PK\x03\x04",
                                "application/octet-stream",
                            )
                        }
                    },
                ),
                (
                    f"/api/v1/servers/{sid}/modpacks/install",
                    {"json": {"staged_pack_id": "pack-1"}},
                ),
                (
                    f"/api/v1/servers/{sid}/upgrades/plan",
                    {
                        "json": {
                            "target_mc": "1.21.4",
                            "target_loader_id": "paper",
                            "target_loader_version": "latest",
                        }
                    },
                ),
                (
                    f"/api/v1/servers/{sid}/upgrades/{uid}/manual-upload",
                    {
                        "files": {"file": ("mod.jar", b"PK\x03\x04", "application/java-archive")},
                        "data": {"path": "mods/mod.jar"},
                    },
                ),
                (
                    f"/api/v1/servers/{sid}/upgrades/{uid}/prepare-test",
                    {"json": {}},
                ),
                (
                    f"/api/v1/servers/{sid}/upgrades/{uid}/apply",
                    {"json": {}},
                ),
                (
                    f"/api/v1/servers/{sid}/upgrades/{uid}/confirm",
                    {},
                ),
                (
                    f"/api/v1/servers/{sid}/upgrades/{uid}/rollback",
                    {"json": {}},
                ),
                (
                    "/api/v1/lec/prewarm",
                    {
                        "json": {
                            "loader_id": "paper",
                            "mc_version": "1.21.4",
                            "loader_version": "1",
                        }
                    },
                ),
                (
                    "/api/v1/lec/gc",
                    {"json": {}},
                ),
            ]

            for path, kwargs in cases:
                resp = await client.post(path, headers=headers, **kwargs)
                assert resp.status_code == 501, (
                    f"{path}: expected 501, got {resp.status_code} ({resp.text})"
                )
                body = resp.json()
                assert body.get("error_code") == "CAS_UNSUPPORTED_PLATFORM", (
                    f"{path}: unexpected body {body}"
                )
                assert "v0.1.2" in resp.text, f"{path}: expected v0.1.2 note in {resp.text}"
    finally:
        database._engine = prev_engine
        database._session_factory = prev_factory
        await engine.dispose()
