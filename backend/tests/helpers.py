"""Shared test builders and database seeding helpers."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from alembic.config import Config
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api import deps
from app.core.command_bus import CommandBus
from app.core.event_bus import EventBus
from app.core.persistence.base import Base
from app.core.persistence.db import database
from app.core.query_bus import QueryBus
from app.core.security import generate_api_key, hash_api_key
from app.main import create_app
from app.modules.auth.infrastructure.jwt import create_access_token
from app.modules.auth.infrastructure.models import (
    ApiKeyModel,
    RoleModel,
    SystemStateModel,
    UserModel,
    UserRoleModel,
)
from app.modules.server.infrastructure.models import ServerMembershipModel, ServerModel
from app.registration import register_handlers
from app.websocket import endpoint as ws_endpoint

BACKEND_DIR = Path(__file__).resolve().parents[1]

_ROLE_DEFAULT_PERMS: dict[str, list[str]] = {
    "owner": ["admin:full", "global:*"],
    "admin": ["admin:full"],
    "server_admin": ["server:read"],
    "member": ["server:read"],
    "viewer": ["server:read"],
}


def make_alembic_cfg(db_path: Path) -> Config:
    """Build an Alembic Config pointing at an isolated SQLite test database."""
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    return cfg


def build_test_app(*, static_dir: str = "off") -> tuple[FastAPI, CommandBus, QueryBus, EventBus]:
    """Create a FastAPI app wired to fresh buses against the active isolated test DB."""
    event_bus = EventBus()
    command_bus = CommandBus()
    query_bus = QueryBus()
    register_handlers(command_bus, query_bus, event_bus)

    @asynccontextmanager
    async def _noop_lifespan(_app: FastAPI):
        yield

    app = create_app(static_dir=static_dir)
    app.router.lifespan_context = _noop_lifespan
    deps.init_buses(command_bus, query_bus, event_bus)
    ws_endpoint.init_websocket(event_bus)

    async def _get_cb() -> CommandBus:
        return command_bus

    async def _get_qb() -> QueryBus:
        return query_bus

    async def _get_eb() -> EventBus:
        return event_bus

    app.dependency_overrides[deps.get_command_bus] = _get_cb
    app.dependency_overrides[deps.get_query_bus] = _get_qb
    app.dependency_overrides[deps.get_event_bus] = _get_eb
    return app, command_bus, query_bus, event_bus


@asynccontextmanager
async def open_test_client(
    app: FastAPI | None = None,
    *,
    client_addr: tuple[str, int] = ("127.0.0.1", 50000),
    base_url: str = "http://test",
) -> AsyncIterator[AsyncClient]:
    """Open an AsyncClient against an isolated test FastAPI app."""
    if app is None:
        app, _, _, _ = build_test_app()
    async with AsyncClient(
        transport=ASGITransport(app=app, client=client_addr),
        base_url=base_url,
    ) as ac:
        yield ac


async def build_file_backed_app(tmp_path: Path, db_name: str = "test.db") -> tuple[FastAPI, Any]:
    """Create a FastAPI app backed by a temporary file SQLite DB (for concurrency/WS tests)."""
    db_file = tmp_path / db_name
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    database._engine = engine
    database._session_factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    app, _, _, _ = build_test_app()
    return app, engine


async def seed_system_state(
    *,
    initialized: bool = True,
    access_mode: str = "LOCAL",
    password_configured: bool = True,
) -> None:
    """Seed or update the singleton SystemStateModel row."""
    assert database._session_factory is not None
    async with database._session_factory() as session:
        existing = await session.get(SystemStateModel, "default")
        if existing is None:
            session.add(
                SystemStateModel(
                    id="default",
                    initialized=initialized,
                    access_mode=access_mode,
                    password_configured=password_configured,
                )
            )
        else:
            existing.initialized = initialized
            existing.access_mode = access_mode
            existing.password_configured = password_configured
        await session.commit()


async def seed_user(
    user_id: str,
    username: str,
    role: str | None = "owner",
    *,
    email: str | None = None,
    display_name: str | None = None,
    password_hash: str = "hashed-pw",
    is_active: bool = True,
    denied_permissions: list[str] | None = None,
    all_servers_access: bool | None = None,
) -> None:
    """Seed a UserModel and optional RoleModel/UserRoleModel binding."""
    assert database._session_factory is not None
    now = datetime.now(UTC)
    resolved_email = email if email is not None else f"{username}@test.local"
    resolved_all_servers = (
        all_servers_access if all_servers_access is not None else (role in {"owner", "admin"})
    )
    async with database._session_factory() as session:
        session.add(
            UserModel(
                id=user_id,
                username=username,
                email=resolved_email,
                display_name=display_name or username,
                password_hash=password_hash,
                is_active=is_active,
                denied_permissions=denied_permissions or [],
                all_servers_access=resolved_all_servers,
                created_at=now,
                updated_at=now,
            )
        )
        if role:
            role_row = (
                await session.execute(select(RoleModel).where(RoleModel.name == role))
            ).scalar_one_or_none()
            if role_row is None:
                perms = _ROLE_DEFAULT_PERMS.get(role, ["server:read"])
                role_row = RoleModel(
                    id=f"role-{role}",
                    name=role,
                    description=f"{role} role",
                    permissions=json.dumps(perms),
                )
                session.add(role_row)
                await session.flush()
            session.add(UserRoleModel(user_id=user_id, role_id=role_row.id))
        await session.commit()


async def seed_api_key(
    user_id: str,
    permissions: list[str] | None = None,
    *,
    key_id: str | None = None,
    raw_key: str | None = None,
    name: str = "test-key",
    is_revoked: bool = False,
    expires_at: datetime | None = None,
) -> dict[str, str]:
    """Seed an ApiKeyModel and return an Authorization Bearer header dict."""
    assert database._session_factory is not None
    raw = raw_key or generate_api_key()
    resolved_id = key_id or ("ak-" + hashlib.sha1(raw.encode()).hexdigest()[:16])
    perms_csv = ",".join(sorted(permissions)) if permissions else ""
    async with database._session_factory() as session:
        session.add(
            ApiKeyModel(
                id=resolved_id,
                user_id=user_id,
                name=name,
                prefix=raw[:8],
                key_hash=hash_api_key(raw),
                permissions=perms_csv,
                expires_at=expires_at,
                is_revoked=is_revoked,
            )
        )
        await session.commit()
    return {"Authorization": f"Bearer {raw}"}


async def seed_admin_header(user_id: str = "u-test-admin") -> dict[str, str]:
    """Seed an active admin user (if absent) and return an admin:full API key header."""
    assert database._session_factory is not None
    async with database._session_factory() as session:
        existing = await session.get(UserModel, user_id)
    if existing is None:
        await seed_user(user_id, user_id, role="admin", email=f"{user_id}@test.local")
    return await seed_api_key(user_id, ["admin:full"])


def bearer_header(
    user_id: str,
    roles: list[str] | None = None,
    permissions: list[str] | None = None,
) -> dict[str, str]:
    """Return an Authorization Bearer JWT header for a user."""
    token = create_access_token(
        user_id=user_id,
        roles=roles if roles is not None else ["owner"],
        permissions=permissions if permissions is not None else ["admin:full", "global:*"],
    )
    return {"Authorization": f"Bearer {token}"}


async def seed_server(
    server_id: str,
    name: str,
    root_dir: Path | str | None,
    *,
    port: int = 25565,
    mode: str = "simple",
    server_type: str = "paper",
    minecraft_version: str = "1.21.1",
    status: str = "stopped",
    location_type: str = "local",
    owner_id: str | None = None,
) -> ServerModel:
    """Seed a ServerModel row and create root_dir if it is a Path."""
    root_str: str | None
    if isinstance(root_dir, Path):
        root_dir.mkdir(parents=True, exist_ok=True)
        root_str = str(root_dir)
    else:
        root_str = root_dir
    assert database._session_factory is not None
    now = datetime.now(UTC)
    srv = ServerModel(
        id=server_id,
        name=name,
        server_type=server_type,
        minecraft_version=minecraft_version,
        port=port,
        root_path=root_str,
        mode=mode,
        status=status,
        location_type=location_type,
        owner_id=owner_id,
        created_at=now,
        updated_at=now,
    )
    async with database._session_factory() as session:
        session.add(srv)
        await session.commit()
    return srv


async def seed_membership(
    membership_id: str,
    server_id: str,
    user_id: str,
    role: str,
) -> None:
    """Seed a ServerMembershipModel binding a user to a server."""
    assert database._session_factory is not None
    async with database._session_factory() as session:
        session.add(
            ServerMembershipModel(
                id=membership_id,
                server_id=server_id,
                user_id=user_id,
                role=role,
            )
        )
        await session.commit()
