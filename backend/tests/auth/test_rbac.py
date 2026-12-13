"""RBAC v2 4-tier matrix, escalation guards, server isolation, and audit hash-chain tests."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import event as sa_event
from sqlalchemy import select
from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.deps import require_server_permission
from app.core.browser_authority import ACCESS_COOKIE_NAME
from app.core.event_bus import EventBus
from app.core.exceptions import ConflictError, PermissionDenied
from app.core.local_auth import resolve_local_auto_auth
from app.core.persistence.base import Base
from app.core.persistence.db import create_async_engine, database
from app.modules.auth.application.commands.delete_user import (
    DeleteUserCommand,
    DeleteUserHandler,
)
from app.modules.auth.application.commands.update_user import (
    UpdateUserCommand,
    UpdateUserHandler,
)
from app.modules.auth.domain.aggregate import Role, User
from app.modules.auth.infrastructure.audit import AuditLogger, AuditRetentionAnchorModel
from app.modules.auth.infrastructure.jwt import create_access_token
from app.modules.auth.infrastructure.permissions import PermissionEvaluator
from app.modules.auth.infrastructure.repository import SQLUserRepository
from app.modules.monitoring.infrastructure.models import MetricPointModel
from app.modules.plugin.infrastructure.models import PluginModel
from app.modules.server.infrastructure.models import ServerModel
from app.modules.server.infrastructure.repository import SQLServerMembershipRepository
from app.modules.shared.value_objects import EmailAddress, Permission, RoleId, UserId
from tests.helpers import (
    bootstrap_and_login_owner,
    build_test_app,
    login_browser_client,
    open_test_client,
    seed_admin_header,
    seed_api_key,
    seed_membership,
    seed_server,
    seed_user,
)


class _FakeCloudflaredSupervisor:
    def __init__(self) -> None:
        self.is_running = False
        self.quick_url: str | None = None
        self.status = "DISABLED"
        self.callbacks: list[asyncio.Task] = []

    async def stop(self) -> None:
        self.is_running = False
        self.quick_url = None
        self.status = "STOPPED"

    async def start_quick(self, _target: str, on_status=None, on_url=None) -> None:
        from app.modules.exposure.domain.value_objects import ExposureStatus

        self.is_running = True
        self.quick_url = "https://rbac-v2-test.trycloudflare.com"
        self.status = "ACTIVE"
        # The real supervisor dispatches callbacks from its reader, outside the start task.
        if on_url:
            self.callbacks.append(asyncio.create_task(on_url(self.quick_url)))
        if on_status:
            self.callbacks.append(asyncio.create_task(on_status(ExposureStatus.ACTIVE)))


class _FakeReq:
    def __init__(self, path_params: dict[str, str]) -> None:
        self.path_params = path_params
        self.query_params: dict[str, str] = {}


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


class TestRbacV2EscalationAndMatrix:
    @pytest.mark.asyncio
    async def test_escalation_blocks_admin_and_forged_jwt_and_quick_tunnel_locks_global(
        self,
    ) -> None:
        app, _, _, _ = build_test_app()
        async with (
            open_test_client(app) as owner_client,
            open_test_client(app) as admin_client,
            open_test_client(app) as viewer_client,
            open_test_client(app) as anon_client,
        ):
            boot = await bootstrap_and_login_owner(
                owner_client,
                username="rootowner",
                password="owner-password-123",
                access_mode="LOCAL",
            )
            owner_id = boot["user_id"]

            # Create Admin & Viewer
            mk_admin = await owner_client.post(
                "/api/v1/users/manage",
                json={"username": "secadmin", "password": "admin-password-123", "role": "admin"},
            )
            assert mk_admin.status_code == 201
            await login_browser_client(
                admin_client, username="secadmin", password="admin-password-123"
            )

            mk_viewer = await owner_client.post(
                "/api/v1/users/manage",
                json={"username": "viewer1", "password": "viewer-password-123", "role": "viewer"},
            )
            assert mk_viewer.status_code == 201
            viewer_id = mk_viewer.json()["user_id"]
            viewer_login = await login_browser_client(
                viewer_client, username="viewer1", password="viewer-password-123"
            )

            # 1. Admin cannot mint Owner-level or unknown-scope API keys
            assert (
                await admin_client.post(
                    "/api/v1/auth/api-keys",
                    json={"name": "escalated", "permissions": ["global:*"]},
                )
            ).status_code == 403
            for unknown_perms in (["global.*"], ["panel.exposure.manage"]):
                res = await admin_client.post(
                    "/api/v1/auth/api-keys",
                    json={"name": "escalated-unknown", "permissions": unknown_perms},
                )
                assert res.status_code == 422

            # 2. Admin cannot mutate, re-scope, or delete Owner
            assert (
                await admin_client.patch(f"/api/v1/users/{owner_id}", json={"is_active": False})
            ).status_code == 403
            assert (
                await admin_client.put(
                    f"/api/v1/users/{owner_id}/access",
                    json={"role": "viewer", "server_ids": [], "all_servers_access": False},
                )
            ).status_code == 403
            assert (await admin_client.delete(f"/api/v1/users/{owner_id}")).status_code == 403

            # 3. Admin cannot touch Owner-only exposure / access-mode / setup-credentials
            for method, url, payload in (
                ("GET", "/api/v1/exposure/panel", None),
                ("PUT", "/api/v1/exposure/panel", {"method": "none", "desired_state": "DISABLED"}),
                ("PUT", "/api/v1/setup/access-mode", {"access_mode": "GLOBAL"}),
                (
                    "POST",
                    "/api/v1/setup/credentials",
                    {"username": "hijack", "password": "hijack-password-123"},
                ),
                ("POST", "/api/v1/exposure/agent/claim", None),
            ):
                assert (await admin_client.request(method, url, json=payload)).status_code == 403

            # 4a. Forged Bearer JWT is rejected (401); production bearer auth accepts onx_* only
            forged_bearer = _auth(
                create_access_token(
                    user_id=viewer_id,
                    roles=["owner", "admin"],
                    permissions=["admin:full", "global:*", "user:write"],
                )
            )
            forged = await anon_client.get("/api/v1/users", headers=forged_bearer)
            assert forged.status_code == 401

            # Forged claims on a real viewer session cannot override the live DB.
            forged_cookie_jwt = create_access_token(
                user_id=viewer_id,
                roles=["owner", "admin"],
                permissions=["admin:full", "global:*", "user:write"],
                session_id=viewer_login["session_id"],
            )
            async with open_test_client(
                app, cookies={ACCESS_COOKIE_NAME: forged_cookie_jwt}
            ) as forged_cookie_client:
                assert (await forged_cookie_client.get("/api/v1/users")).status_code == 403
                assert (await forged_cookie_client.get("/api/v1/exposure/panel")).status_code == 403
                assert (
                    await forged_cookie_client.post(
                        "/api/v1/servers",
                        json={
                            "name": "forged",
                            "server_type": "vanilla",
                            "minecraft_version": "1.21.1",
                        },
                    )
                ).status_code == 403

            # 5. Enabling Cloudflare Quick Tunnel atomically flips LOCAL -> GLOBAL
            supervisor = _FakeCloudflaredSupervisor()
            async with asyncio.timeout(10):
                with patch(
                    "app.modules.exposure.application.commands.get_cloudflared_supervisor",
                    return_value=supervisor,
                ):
                    exp_res = await owner_client.put(
                        "/api/v1/exposure/panel",
                        json={
                            "method": "cloudflare_tunnel",
                            "cloudflare_mode": "quick",
                            "desired_state": "ENABLED",
                        },
                    )
                    await asyncio.gather(*supervisor.callbacks)
            assert exp_res.status_code == 200
            assert (await anon_client.get("/api/v1/setup/status")).json()["access_mode"] == "GLOBAL"
            assert (
                await anon_client.post(
                    "/api/v1/users",
                    json={"username": "stranger", "password": "stranger-password-123"},
                )
            ).status_code == 403

            assert database._session_factory is not None
            async with database._session_factory() as sess:
                assert (
                    await resolve_local_auto_auth(
                        "127.0.0.1",
                        {
                            "host": "127.0.0.1:8000",
                            "x-onx-intent": "1",
                            "sec-fetch-site": "same-origin",
                        },
                        sess,
                        method="GET",
                        scheme="http",
                    )
                    is None
                )

    @pytest.mark.asyncio
    async def test_four_tier_isolation_denied_permissions_and_live_revocation(
        self, tmp_path: Path
    ) -> None:
        await seed_server("srv-a", "Survival A", tmp_path / "srv_a", port=25565)
        await seed_server("srv-b", "Creative B", tmp_path / "srv_b", port=25566)

        app, _, _, _ = build_test_app()
        async with (
            open_test_client(app) as owner_client,
            open_test_client(app) as sa_client,
            open_test_client(app) as viewer_client,
        ):
            await bootstrap_and_login_owner(
                owner_client,
                username="owner",
                password="owner-password-123",
                access_mode="GLOBAL",
            )

            # Server Admin scoped to srv-a with power denied
            sa_inv = await owner_client.post(
                "/api/v1/invites",
                json={
                    "role": "server_admin",
                    "server_ids": ["srv-a"],
                    "denied_permissions": ["power"],
                },
            )
            sa_acc = await sa_client.post(
                "/api/v1/invites/accept",
                json={
                    "token": sa_inv.json()["token"],
                    "username": "op_a",
                    "password": "operator-password-123",
                },
            )
            assert sa_acc.status_code == 201
            assert "access_token" not in sa_acc.json()
            sa_uid = sa_acc.json()["user_id"]
            await login_browser_client(
                sa_client, username="op_a", password="operator-password-123"
            )

            sa_me = (await sa_client.get("/api/v1/auth/me")).json()
            assert sa_me["global_role"] == "server_admin"
            assert sa_me["assigned_server_ids"] == ["srv-a"]
            assert sa_me["denied_permissions"] == ["power"]

            assert [s["server_id"] for s in (await sa_client.get("/api/v1/servers")).json()] == [
                "srv-a"
            ]
            assert (await sa_client.get("/api/v1/servers/srv-a")).status_code == 200
            assert (await sa_client.get("/api/v1/servers/srv-b")).status_code == 403
            assert (await sa_client.post("/api/v1/servers/srv-a/start")).status_code == 403
            assert (await sa_client.get("/api/v1/servers/srv-a/files")).status_code == 200
            assert (await sa_client.delete("/api/v1/servers/srv-a")).status_code == 403
            assert (await sa_client.get("/api/v1/settings")).status_code == 403
            assert (await sa_client.get("/api/v1/users")).status_code == 403

            # Viewer scoped to srv-a
            mk_v = await owner_client.post(
                "/api/v1/users/manage",
                json={
                    "username": "viewer_a",
                    "password": "viewer-password-123",
                    "role": "viewer",
                    "server_ids": ["srv-a"],
                    "denied_permissions": [],
                },
            )
            viewer_id = mk_v.json()["user_id"]
            await login_browser_client(
                viewer_client, username="viewer_a", password="viewer-password-123"
            )

            assert (await viewer_client.get("/api/v1/servers/srv-a/files")).status_code == 403
            assert (
                await viewer_client.get("/api/v1/servers/srv-a/files?scope=logs")
            ).status_code == 200
            assert (await viewer_client.get("/api/v1/backups?server_id=srv-a")).status_code == 200
            assert (await viewer_client.post("/api/v1/servers/srv-a/start")).status_code == 403
            assert (
                await viewer_client.post(
                    "/api/v1/backups",
                    json={"server_id": "srv-a", "tier": "tier_1", "scope": "full"},
                )
            ).status_code == 403

            # Live permission update takes effect immediately without re-login
            upd = await owner_client.put(
                f"/api/v1/users/{viewer_id}/access",
                json={
                    "role": "viewer",
                    "all_servers_access": True,
                    "server_ids": [],
                    "denied_permissions": ["files", "backups"],
                    "is_active": True,
                },
            )
            assert upd.status_code == 200
            assert {
                s["server_id"] for s in (await viewer_client.get("/api/v1/servers")).json()
            } == {"srv-a", "srv-b"}
            assert (
                await viewer_client.get("/api/v1/servers/srv-a/files?scope=logs")
            ).status_code == 403
            assert (await viewer_client.get("/api/v1/backups?server_id=srv-a")).status_code == 403

            # Live deactivation immediately invalidates active browser session cookie
            deact = await owner_client.put(
                f"/api/v1/users/{sa_uid}/access",
                json={
                    "role": "server_admin",
                    "server_ids": ["srv-a"],
                    "all_servers_access": False,
                    "denied_permissions": [],
                    "is_active": False,
                },
            )
            assert deact.status_code == 200
            assert (await sa_client.get("/api/v1/servers")).status_code == 401


class TestServerScopedAuthorizationMatrices:
    @pytest.mark.asyncio
    async def test_power_console_metrics_and_cross_server_isolation(self, tmp_path: Path) -> None:
        for uid, role in (
            ("u_owner", None),
            ("u_admin", "admin"),
            ("u_dev", None),
            ("u_viewer", None),
            ("u_outsider", None),
        ):
            await seed_user(uid, uid, role=role)

        await seed_server("srv-1", "Alpha", tmp_path / "srv-1", owner_id="u_owner")
        await seed_user("u_other", "u_other", role=None)
        await seed_server("srv-2", "Beta", tmp_path / "srv-2", owner_id="u_other")
        await seed_membership("m_adm", "srv-1", "u_admin", "admin")
        await seed_membership("m_dev", "srv-1", "u_dev", "dev")
        await seed_membership("m_view", "srv-1", "u_viewer", "viewer")

        assert database._session_factory is not None
        now = datetime.now(UTC)
        async with database._session_factory() as sess:
            sess.add(
                MetricPointModel(
                    server_id="srv-1",
                    tps=20.0,
                    players=3,
                    ram_used_mb=512.0,
                    cpu_percent=12.0,
                    recorded_at=now - timedelta(minutes=1),
                )
            )
            await sess.commit()

        owner_h = await seed_api_key("u_owner", ["server:write"])
        admin_h = await seed_api_key("u_admin", ["admin:full"])
        dev_h = await seed_api_key("u_dev", ["server:write"])
        viewer_h = await seed_api_key("u_viewer", ["server:read"])
        outsider_h = await seed_api_key("u_outsider", ["server:read"])

        async with open_test_client() as client:
            # Power: owner/dev allowed on own server, denied on foreign; viewer/outsider 403
            for ep in ("start", "stop", "restart"):
                assert (
                    await client.post(
                        f"/api/v1/servers/srv-1/{ep}", json={"reason": "t"}, headers=owner_h
                    )
                ).status_code != 403
                assert (
                    await client.post(
                        f"/api/v1/servers/srv-2/{ep}", json={"reason": "t"}, headers=owner_h
                    )
                ).status_code == 403
                assert (
                    await client.post(
                        f"/api/v1/servers/srv-1/{ep}", json={"reason": "t"}, headers=dev_h
                    )
                ).status_code != 403
                assert (
                    await client.post(
                        f"/api/v1/servers/srv-1/{ep}", json={"reason": "t"}, headers=viewer_h
                    )
                ).status_code == 403
                assert (
                    await client.post(
                        f"/api/v1/servers/srv-1/{ep}", json={"reason": "t"}, headers=outsider_h
                    )
                ).status_code == 403

            # Console read vs command
            assert (
                await client.get("/api/v1/servers/srv-1/console", headers=viewer_h)
            ).status_code == 200
            assert (
                await client.post(
                    "/api/v1/servers/srv-1/command", json={"command": "say x"}, headers=viewer_h
                )
            ).status_code == 403
            assert (
                await client.get("/api/v1/servers/srv-1/console", headers=outsider_h)
            ).status_code == 403

            # Metrics: member/admin allowed, outsider/cross-server 403, unauth 401
            for hdr in (owner_h, admin_h, dev_h, viewer_h):
                r = await client.get(
                    "/api/v1/monitoring/metrics", params={"server_id": "srv-1"}, headers=hdr
                )
                assert r.status_code == 200 and len(r.json()) == 1
            assert (
                await client.get(
                    "/api/v1/monitoring/metrics", params={"server_id": "srv-1"}, headers=outsider_h
                )
            ).status_code == 403
            assert (
                await client.get(
                    "/api/v1/monitoring/metrics", params={"server_id": "srv-2"}, headers=dev_h
                )
            ).status_code == 403
            assert (
                await client.get("/api/v1/monitoring/metrics", params={"server_id": "srv-1"})
            ).status_code == 401

    @pytest.mark.asyncio
    async def test_create_server_assigns_creator_as_owner_and_blocks_unauthorized(self) -> None:
        await seed_user("u_creator", "creator", role="admin")
        await seed_user("u_viewer_only", "viewer_only", role=None)
        creator_h = await seed_api_key("u_creator", ["server:create"])
        viewer_h = await seed_api_key("u_viewer_only", ["user:read"])

        payload = {
            "name": "Owned Server",
            "minecraft_version": "1.21",
            "min_memory_mb": 1024,
            "max_memory_mb": 2048,
            "port": 25566,
            "gamemode": "survival",
            "difficulty": "easy",
        }
        async with open_test_client() as client:
            assert (
                await client.post("/api/v1/servers", json=payload, headers=viewer_h)
            ).status_code == 403

            with patch(
                "app.modules.server.application.services.jar_service.download_server_jar",
                AsyncMock(return_value="/tmp/mock-jar/server.jar"),
            ):
                created = await client.post("/api/v1/servers", json=payload, headers=creator_h)
            assert created.status_code == 201
            sid = created.json()["server_id"]

        assert database._session_factory is not None
        async with database._session_factory() as sess:
            srv = (
                await sess.execute(select(ServerModel).where(ServerModel.id == sid))
            ).scalar_one()
            assert srv.owner_id == "u_creator"

    @pytest.mark.asyncio
    async def test_plugins_and_runtime_diagnostics_enforce_server_scope(self) -> None:
        await seed_user("u_own_a", "own_a", role=None)
        await seed_user("u_no_acc", "no_acc", role=None)
        await seed_user("u_mgr_b", "mgr_b", role=None)
        await seed_user("u_rt_view", "rt_view", role=None)

        await seed_server("srv-plug-a", "Server A", "/tmp/fake-a", owner_id="u_own_a")
        await seed_server("srv-plug-b", "Server B", "/tmp/fake-b", owner_id="u_mgr_b")
        await seed_membership("m_rt_view", "srv-plug-a", "u_rt_view", "viewer")

        assert database._session_factory is not None
        async with database._session_factory() as sess:
            sess.add(
                PluginModel(
                    id="plug-a-1",
                    server_id="srv-plug-a",
                    name="WorldEdit",
                    version="7.3.0",
                    filename="WorldEdit.jar",
                    status="enabled",
                    source="manual",
                )
            )
            await sess.commit()

        no_acc_h = await seed_api_key("u_no_acc", [])
        read_h = await seed_api_key("u_no_acc", ["server:read"])
        mgr_b_h = await seed_api_key("u_mgr_b", ["plugin:manage"])
        own_a_h = await seed_api_key("u_own_a", ["plugin:manage"])
        rt_view_h = await seed_api_key("u_rt_view", ["server:read"])
        admin_h = await seed_admin_header()

        async with open_test_client() as client:
            # Plugins: outsider & cross-server plugin:manage denied; owner allowed
            assert (
                await client.get("/api/v1/servers/srv-plug-a/plugins", headers=no_acc_h)
            ).status_code == 403
            assert (
                await client.post(
                    "/api/v1/servers/srv-plug-a/plugins/plug-a-1/disable", headers=mgr_b_h
                )
            ).status_code == 403
            assert (
                await client.post(
                    "/api/v1/servers/srv-plug-a/plugins/plug-a-1/disable", headers=own_a_h
                )
            ).status_code == 200
            assert (
                await client.post(
                    "/api/v1/servers/srv-plug-a/plugins/plug-a-1/enable", headers=own_a_h
                )
            ).status_code == 200

            # Runtime diagnostics & global ownership scope
            with (
                patch(
                    "app.modules.server.application.runtime_ownership._find_all_tmux_sessions",
                    return_value=[],
                ),
                patch(
                    "app.modules.server.application.runtime_ownership._find_all_java_pids",
                    return_value=[],
                ),
            ):
                assert (
                    await client.get("/api/v1/servers/srv-plug-a/runtime", headers=no_acc_h)
                ).status_code == 403
                assert (
                    await client.get("/api/v1/servers/srv-plug-a/runtime", headers=rt_view_h)
                ).status_code == 200
                assert (
                    await client.get("/api/v1/servers/does-not-exist/runtime", headers=admin_h)
                ).status_code == 404
                assert (
                    await client.get("/api/v1/servers/runtime/ownership", headers=no_acc_h)
                ).status_code == 403
                assert (
                    await client.get("/api/v1/servers/runtime/ownership", headers=read_h)
                ).status_code == 200


class TestPermissionsRepositoryAndUserProtection:
    @pytest.mark.asyncio
    async def test_last_active_owner_cannot_be_deleted_or_deactivated(self) -> None:
        await seed_user("u-sole-owner", "rootowner", role="owner")
        bus = EventBus()
        with pytest.raises(ConflictError):
            await DeleteUserHandler(bus).handle(DeleteUserCommand(user_id="u-sole-owner"))
        with pytest.raises(ConflictError):
            await UpdateUserHandler(bus).handle(
                UpdateUserCommand(user_id="u-sole-owner", is_active=False)
            )

    @pytest.mark.asyncio
    async def test_update_user_activation_and_role_removal_persistence(
        self, event_bus: EventBus
    ) -> None:
        role1 = Role(RoleId("r1"), name="Admin", permissions=[Permission.parse("system:*")])
        role2 = Role(RoleId("r2"), name="Viewer", permissions=[Permission.parse("system:view")])
        uid = UserId("u-sync-1")

        assert database._session_factory is not None
        async with database._session_factory() as session:
            repo = SQLUserRepository(session)
            await repo.save_role(role1)
            await repo.save_role(role2)
            user = User.create(
                user_id=uid,
                email=EmailAddress("sync@example.com"),
                password_hash="hash123",
                display_name="Sync User",
            )
            user.add_role(role1)
            user.add_role(role2)
            user.deactivate()
            await repo.save(user)
            await session.commit()

        res = await UpdateUserHandler(event_bus).handle(
            UpdateUserCommand(user_id=str(uid), is_active=True)
        )
        assert res.success is True and res.data["is_active"] is True

        async with database._session_factory() as session:
            repo = SQLUserRepository(session)
            loaded = await repo.get(uid)
            assert loaded.is_active is True
            loaded.remove_role(role1)
            await repo.save(loaded)
            await session.commit()

        async with database._session_factory() as session:
            reloaded = await SQLUserRepository(session).get(uid)
            assert [r.name for r in reloaded.roles] == ["Viewer"]

    @pytest.mark.asyncio
    async def test_membership_repo_and_require_server_permission_dependency(self) -> None:
        await seed_user("u_mem", "memuser", role=None)
        await seed_server("s_dep", "Dep Server", None)

        assert database._session_factory is not None
        async with database._session_factory() as session:
            repo = SQLServerMembershipRepository(session)
            mem = await repo.add_membership(
                id="m1", server_id="s_dep", user_id="u_mem", role="viewer"
            )
            assert mem.role == "viewer"
            assert len(await repo.list_memberships_for_server("s_dep")) == 1

            # Any-of check passes when viewer has server.{id}.view
            any_of = require_server_permission("server.{id}.files", "server.{id}.view")
            assert (
                await any_of(
                    request=_FakeReq({"server_id": "s_dep"}),
                    db=session,
                    current_user={"user_id": "u_mem", "permissions": []},
                )
            )["user_id"] == "u_mem"

            # Non-matching permission raises 403; nonexistent server raises 404
            strict = require_server_permission("server.{id}.files")
            with pytest.raises(PermissionDenied):
                await strict(
                    request=_FakeReq({"server_id": "s_dep"}),
                    db=session,
                    current_user={"user_id": "u_mem", "permissions": []},
                )
            with pytest.raises(HTTPException) as exc_404:
                await strict(
                    request=_FakeReq({"server_id": "missing"}),
                    db=session,
                    current_user={"user_id": "u_mem", "permissions": []},
                )
            assert exc_404.value.status_code == 404

            await repo.update_membership_role("s_dep", "u_mem", "dev")
            assert (await repo.get_membership("s_dep", "u_mem")).role == "dev"
            assert await repo.remove_membership("s_dep", "u_mem") is True

    @pytest.mark.asyncio
    async def test_permission_evaluator_wildcard_inactive_and_filtering(self) -> None:
        evaluator = PermissionEvaluator()
        admin = User.create(UserId("u1"), EmailAddress("a@t.com"), "h", "Admin")
        admin.add_role(
            Role(RoleId("r1"), "Admin", [Permission("server", "*"), Permission("backup", "create")])
        )
        viewer = User.create(UserId("u2"), EmailAddress("v@t.com"), "h", "Viewer")
        viewer.add_role(Role(RoleId("r2"), "Viewer", [Permission("server", "list")]))

        assert await evaluator.has_permission(admin, "server:write") is True
        assert await evaluator.has_permission(admin, "invalid-perm") is False
        assert await evaluator.has_permission(viewer, "server:write") is False
        assert [
            u.user_id for u in await evaluator.filter_by_permission([admin, viewer], "server:read")
        ] == [admin.user_id]

        admin.deactivate()
        assert await evaluator.has_permission(admin, "server:write") is False


class TestAuditLogHashChain:
    @pytest.mark.asyncio
    async def test_audit_chain_integrity_and_tampering_detection(self) -> None:
        assert database._session_factory is not None
        async with database._session_factory() as session:
            audit = AuditLogger(session)
            assert (await audit.verify_chain())["valid"] is True

            for i in range(4):
                await audit.log(
                    action=f"action.{i}",
                    actor_type="user",
                    actor_id="u1",
                    resource_type="server",
                    resource_id="s1",
                    outcome="success",
                )
            await session.commit()
            res = await audit.verify_chain()
            assert res["valid"] is True and res["checked"] == 4

            await session.execute(sa_text("UPDATE audit_log SET action = 'tampered' WHERE id = 2"))
            await session.commit()
            tampered = await audit.verify_chain()
            assert tampered["valid"] is False and len(tampered["errors"]) > 0

    @pytest.mark.no_isolated_db
    @pytest.mark.parametrize(
        "seed_genesis", [True, False], ids=["with_genesis", "empty_genesis_race"]
    )
    @pytest.mark.asyncio
    async def test_concurrent_audit_writes_remain_linear(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed_genesis: bool
    ) -> None:
        db_file = tmp_path / f"audit_{seed_genesis}.db"
        engine = create_async_engine(
            f"sqlite+aiosqlite:///{db_file.as_posix()}",
            connect_args={"timeout": 30.0, "check_same_thread": False},
        )

        @sa_event.listens_for(engine.sync_engine, "connect")
        def _pragma(dbapi_conn, _record) -> None:
            cur = dbapi_conn.cursor()
            try:
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA busy_timeout=30000")
            finally:
                cur.close()

        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(engine, expire_on_commit=False)

            if seed_genesis:
                async with factory() as sess:
                    await AuditLogger(sess).log(
                        action="genesis",
                        actor_type="system",
                        actor_id="sys",
                        resource_type="system",
                        resource_id="root",
                        outcome="success",
                    )
                    await sess.commit()

            barrier = asyncio.Barrier(2)
            orig_get_latest = AuditLogger._get_latest_hash
            passed = False

            async def hooked(self: AuditLogger) -> str:
                nonlocal passed
                out = await orig_get_latest(self)
                if not passed:
                    await barrier.wait()
                    passed = True
                return out

            monkeypatch.setattr(AuditLogger, "_get_latest_hash", hooked)

            async def worker(action: str, uid: str) -> None:
                async with factory() as sess:
                    await AuditLogger(sess).log(
                        action=action,
                        actor_type="user",
                        actor_id=uid,
                        resource_type="session",
                        resource_id=uid,
                        outcome="success",
                    )
                    await sess.commit()

            await asyncio.gather(worker("login.1", "u1"), worker("login.2", "u2"))

            async with factory() as sess:
                res = await AuditLogger(sess).verify_chain()
                expected = 3 if seed_genesis else 2
                assert res["valid"] is True and res["checked"] == expected
                rows = (
                    await sess.execute(
                        sa_text("SELECT previous_hash, hash FROM audit_log ORDER BY id ASC")
                    )
                ).fetchall()
                assert rows[0][0] == "0" * 64
                for idx in range(1, len(rows)):
                    assert rows[idx][0] == rows[idx - 1][1]
        finally:
            await engine.dispose()

    @pytest.mark.asyncio
    async def test_audit_prune_anchors_retained_suffix_detects_tamper_and_never_skips_interior_rows(
        self,
    ) -> None:
        assert database._session_factory is not None
        now = datetime.now(UTC)
        old_ts = now - timedelta(days=45)
        recent_ts = now - timedelta(days=5)
        cutoff = now - timedelta(days=30)

        async with database._session_factory() as session:
            audit = AuditLogger(session)
            for i in range(5):
                await audit.log(
                    action=f"evt.{i}",
                    actor_type="user",
                    actor_id="u1",
                    resource_type="server",
                    resource_id="s1",
                    outcome="success",
                )
            await session.commit()

            # Recompute hashes after adjusting timestamps:
            # rows 1, 2 old; row 3 recent; row 4 old (interior old row!); row 5 recent
            from app.modules.auth.infrastructure.audit import (
                GENESIS_HASH,
                AuditLogModel,
                _build_hash_input,
                _fmt_ts,
            )

            rows = list(
                (await session.execute(select(AuditLogModel).order_by(AuditLogModel.id.asc())))
                .scalars()
                .all()
            )
            ts_plan = [old_ts, old_ts, recent_ts, old_ts, recent_ts]
            prev = GENESIS_HASH
            for row, ts in zip(rows, ts_plan, strict=True):
                row.timestamp = ts
                row.previous_hash = prev
                row_data = {
                    "timestamp": _fmt_ts(ts),
                    "actor_type": row.actor_type,
                    "actor_id": row.actor_id,
                    "action": row.action,
                    "resource_type": row.resource_type,
                    "resource_id": row.resource_id,
                    "old_value": row.old_value,
                    "new_value": row.new_value,
                    "ip_address": row.ip_address,
                    "user_agent": row.user_agent,
                    "outcome": row.outcome,
                    "correlation_id": row.correlation_id,
                    "previous_hash": prev,
                }
                row.hash = hashlib.sha256(_build_hash_input(row_data)).hexdigest()
                prev = row.hash
            await session.commit()

            # Prune must delete ONLY the contiguous old prefix (rows 1, 2) and stop before row 3,
            # leaving interior old row 4 untouched!
            pruned = await audit.prune_older_than(cutoff)
            await session.commit()
            assert pruned == 2

            remaining_ids = list(
                (await session.execute(select(AuditLogModel.id).order_by(AuditLogModel.id.asc())))
                .scalars()
                .all()
            )
            assert remaining_ids == [3, 4, 5]

            anchor = await session.get(AuditRetentionAnchorModel, 1)
            assert anchor is not None
            assert anchor.last_pruned_audit_id == 2
            assert anchor.pruned_row_count == 2

            # Anchored suffix verifies cleanly
            verified = await audit.verify_chain()
            assert verified["valid"] is True
            assert verified["anchored"] is True
            assert verified["anchor_last_pruned_id"] == 2
            assert verified["checked"] == 3

            # Appending after prune continues seamlessly from retained head
            await audit.log(
                action="evt.after_prune",
                actor_type="user",
                actor_id="u1",
                resource_type="server",
                resource_id="s1",
                outcome="success",
            )
            await session.commit()
            assert (await audit.verify_chain())["valid"] is True

            # Tampering with the anchor fails verification
            await session.execute(
                sa_text("UPDATE audit_retention_anchor SET last_pruned_hash = :h WHERE id = 1"),
                {"h": "f" * 64},
            )
            await session.commit()
            tampered = await audit.verify_chain()
            assert tampered["valid"] is False
            assert len(tampered["errors"]) > 0
