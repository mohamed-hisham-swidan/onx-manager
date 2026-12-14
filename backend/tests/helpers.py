"""Shared test builders and database seeding helpers."""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import zipfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from alembic.config import Config
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import deps
from app.core.bootstrap_token import bootstrap_token_manager
from app.core.browser_authority import (
    ACCESS_COOKIE_NAME,
    INTENT_HEADER_NAME,
    INTENT_HEADER_VALUE,
    REFRESH_COOKIE_NAME,
)
from app.core.command_bus import CommandBus
from app.core.event_bus import EventBus
from app.core.persistence.base import Base
from app.core.persistence.db import create_async_engine, database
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
from app.modules.auth.infrastructure.sessions import issue_session
from app.modules.server.infrastructure.models import ServerMembershipModel, ServerModel
from app.registration import register_handlers
from app.websocket import endpoint as ws_endpoint

BACKEND_DIR = Path(__file__).resolve().parents[1]

TEST_BROWSER_ORIGIN = "https://panel.test.local"
TEST_LOCAL_ORIGIN = "http://127.0.0.1:8000"

_ROLE_DEFAULT_PERMS: dict[str, list[str]] = {
    "owner": ["admin:full", "global:*"],
    "admin": ["admin:full"],
    "server_admin": ["server:read"],
    "member": ["server:read"],
    "viewer": ["server:read"],
}


def canonical_origin_from_url(url: str) -> str:
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port
    default_port = 443 if scheme == "https" else 80
    if port is None or port == default_port:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def browser_headers(
    origin: str = TEST_BROWSER_ORIGIN,
    *,
    include_origin: bool = True,
    include_intent: bool = True,
    fetch_site: str | None = None,
) -> dict[str, str]:
    headers: dict[str, str] = {}
    if include_origin:
        headers["Origin"] = origin
    if include_intent:
        headers[INTENT_HEADER_NAME] = INTENT_HEADER_VALUE
    if fetch_site is not None:
        headers["Sec-Fetch-Site"] = fetch_site
    return headers


def local_browser_headers(
    origin: str = TEST_LOCAL_ORIGIN,
    *,
    include_origin: bool = True,
    include_intent: bool = True,
    fetch_site: str | None = "same-origin",
) -> dict[str, str]:
    return browser_headers(
        origin,
        include_origin=include_origin,
        include_intent=include_intent,
        fetch_site=fetch_site,
    )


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
    base_url: str = TEST_BROWSER_ORIGIN,
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
    include_browser_headers: bool = True,
) -> AsyncIterator[AsyncClient]:
    """Open an AsyncClient against an isolated test FastAPI app.

    Defaults to an HTTPS canonical origin with ``Origin`` + ``X-ONX-Intent: 1`` so
    ``Secure`` browser cookies and CSRF checks exercise the real production pipeline.
    Pass ``include_browser_headers=False`` or explicit ``headers`` to test missing or
    foreign headers directly.
    """
    if app is None:
        app, _, _, _ = build_test_app()
    default_headers: dict[str, str] = {}
    if include_browser_headers:
        default_headers.update(browser_headers(canonical_origin_from_url(base_url)))
    if headers:
        default_headers.update(headers)
    async with AsyncClient(
        transport=ASGITransport(app=app, client=client_addr),
        base_url=base_url,
        headers=default_headers,
        cookies=cookies,
    ) as ac:
        yield ac


@asynccontextmanager
async def open_local_test_client(
    app: FastAPI | None = None,
    *,
    client_addr: tuple[str, int] = ("127.0.0.1", 50001),
    base_url: str = TEST_LOCAL_ORIGIN,
    headers: dict[str, str] | None = None,
    include_origin: bool = True,
    include_intent: bool = True,
    fetch_site: str | None = "same-origin",
) -> AsyncIterator[AsyncClient]:
    """Open an AsyncClient configured with approved Local loopback browser headers."""
    merged = local_browser_headers(
        canonical_origin_from_url(base_url),
        include_origin=include_origin,
        include_intent=include_intent,
        fetch_site=fetch_site,
    )
    if headers:
        merged.update(headers)
    async with open_test_client(
        app,
        client_addr=client_addr,
        base_url=base_url,
        headers=merged,
        include_browser_headers=False,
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


async def seed_principal_api_key(
    user_id: str,
    *,
    username: str | None = None,
    role: str | None = "owner",
    permissions: list[str] | None = None,
    denied_permissions: list[str] | None = None,
    all_servers_access: bool | None = None,
    is_active: bool = True,
    expires_at: datetime | None = None,
) -> dict[str, str]:
    """Idempotently seed a DB user and return a persisted ``Bearer onx_*`` header."""
    assert database._session_factory is not None
    async with database._session_factory() as session:
        existing = await session.get(UserModel, user_id)
    if existing is None:
        await seed_user(
            user_id,
            username or user_id,
            role=role,
            email=f"{username or user_id}@test.local",
            is_active=is_active,
            denied_permissions=denied_permissions,
            all_servers_access=all_servers_access,
        )
    resolved_perms = (
        permissions
        if permissions is not None
        else list(_ROLE_DEFAULT_PERMS.get(role or "", []))
    )
    return await seed_api_key(user_id, resolved_perms, expires_at=expires_at)


async def seed_owner_header(user_id: str = "u-test-owner") -> dict[str, str]:
    """Seed an active Owner user (if absent) and return a full Owner API key header."""
    return await seed_principal_api_key(
        user_id,
        role="owner",
        permissions=["admin:full", "global:*"],
    )


async def seed_admin_header(user_id: str = "u-test-admin") -> dict[str, str]:
    """Seed an active admin user (if absent) and return an admin:full API key header."""
    return await seed_principal_api_key(
        user_id,
        role="admin",
        permissions=["admin:full"],
    )


async def seed_browser_session(
    user_id: str,
    *,
    username: str | None = None,
    role: str | None = "owner",
    remember_me: bool = False,
    device_label: str | None = "Test Browser",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Seed a persisted browser session + signed access cookie for a DB user."""
    assert database._session_factory is not None
    async with database._session_factory() as session:
        existing = await session.get(UserModel, user_id)
    if existing is None:
        await seed_user(
            user_id,
            username or user_id,
            role=role,
            email=f"{username or user_id}@test.local",
        )
    now_utc = now or datetime.now(UTC)
    async with database._session_factory() as session:
        auth_session, raw_refresh = await issue_session(
            session,
            user_id,
            remember_me=remember_me,
            device_label=device_label,
            now=now_utc,
        )
        await session.commit()
    access_token = create_access_token(
        user_id=user_id,
        roles=[role] if role else [],
        permissions=list(_ROLE_DEFAULT_PERMS.get(role or "", [])),
        session_id=auth_session.id,
        now_ts=int(now_utc.timestamp()),
    )
    return {
        "session_id": auth_session.id,
        "access_token": access_token,
        "refresh_token": raw_refresh,
        "cookies": {
            ACCESS_COOKIE_NAME: access_token,
            REFRESH_COOKIE_NAME: raw_refresh,
        },
    }


async def login_browser_client(
    client: AsyncClient,
    *,
    username: str | None = None,
    email: str | None = None,
    password: str,
    remember_me: bool = False,
    device_label: str | None = None,
) -> dict[str, Any]:
    """Perform a real POST /api/v1/auth/login on ``client`` and return its JSON body."""
    payload: dict[str, Any] = {"password": password, "remember_me": remember_me}
    if username is not None:
        payload["username"] = username
    if email is not None:
        payload["email"] = email
    if device_label is not None:
        payload["device_label"] = device_label
    resp = await client.post("/api/v1/auth/login", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def bootstrap_and_login_owner(
    client: AsyncClient,
    *,
    username: str | None = "owner",
    email: str | None = None,
    password: str = "OwnerPassword123!",
    display_name: str | None = None,
    access_mode: str | None = "GLOBAL",
    bootstrap_token: str | None = None,
    remember_me: bool = False,
) -> dict[str, Any]:
    """Bootstrap an instance (201, no credentials) and explicitly sign in as Owner."""
    tok = bootstrap_token
    if tok is None:
        tok = bootstrap_token_manager.ensure_token(None, initialized=False)
    boot_payload: dict[str, Any] = {"password": password}
    if username is not None:
        boot_payload["username"] = username
    if email is not None:
        boot_payload["email"] = email
    if display_name is not None:
        boot_payload["display_name"] = display_name
    if access_mode is not None:
        boot_payload["access_mode"] = access_mode
    if tok is not None:
        boot_payload["bootstrap_token"] = tok

    boot = await client.post("/api/v1/setup/bootstrap", json=boot_payload)
    assert boot.status_code == 201, boot.text
    boot_data = boot.json()
    assert "access_token" not in boot_data
    assert "refresh_token" not in boot_data
    assert not boot.headers.get_list("set-cookie")

    login_data = await login_browser_client(
        client,
        username=username,
        email=email,
        password=password,
        remember_me=remember_me,
    )
    return {
        "bootstrap": boot_data,
        "login": login_data,
        "user_id": boot_data["user_id"],
        "session_id": login_data["session_id"],
    }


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


def simulate_legacy_server_deletion(server_id: str) -> None:
    """Reproduce a pre-enforcement file before the application reads it."""
    from contextlib import closing

    path = database.engine.url.database
    assert path and Path(path).is_file() and Path(path).name.startswith("test_")
    with closing(sqlite3.connect(path)) as legacy, legacy:
        assert legacy.execute("DELETE FROM servers WHERE id = ?", (server_id,)).rowcount == 1
        assert legacy.execute("PRAGMA foreign_key_check").fetchone() is not None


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


def make_jar_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()
