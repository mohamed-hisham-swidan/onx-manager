"""Setup, bootstrap, access mode, local zero-login, VPS lockdown, and secret bootstrap tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.core import config as config_mod
from app.core.bootstrap_token import bootstrap_token_manager
from app.core.config import AppSettings
from app.core.exceptions import MasterKekMissingError, SecurityPermissionError
from app.core.local_auth import (
    LOCAL_ADMIN_USER_ID,
    LOCAL_ADMIN_USERNAME,
    ensure_local_admin_provisioned,
    resolve_local_auto_auth,
)
from app.core.local_capability import (
    LOCAL_CAPABILITY_HEADER,
    issue_local_capability,
    read_local_capability,
)
from app.core.persistence.db import database
from app.core.settings_store import get_live_settings
from app.modules.auth.infrastructure.models import RoleModel, SystemStateModel
from app.modules.plugin.infrastructure.providers.base import PluginSearchPage, PluginSearchResult
from app.modules.storage.encryption import load_or_create_backup_key
from app.modules.versioning.infrastructure.vault_crypto import (
    ensure_master_kek_file,
    load_master_kek,
)
from tests.helpers import (
    bootstrap_and_login_owner,
    build_test_app,
    login_browser_client,
    open_local_test_client,
    open_test_client,
    seed_api_key,
    seed_system_state,
    seed_user,
)


@pytest.mark.asyncio
async def test_local_capability_native_proof_policy_and_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ONX_DEPLOYMENT_PROFILE", "local")
    monkeypatch.setenv("ONX_PANEL_BIND_HOST", "127.0.0.1")
    monkeypatch.setattr(config_mod, "_ACTIVE_PANEL_BIND_HOST", "127.0.0.1")
    monkeypatch.setattr(config_mod, "_ACTIVE_PANEL_BIND_PORT", 8000)
    path = issue_local_capability()
    secret = read_local_capability()
    assert secret is not None
    assert issue_local_capability() == path and read_local_capability() == secret
    if os.name == "posix":
        path.chmod(0o644)
        assert read_local_capability() is None
        path.chmod(0o600)
    policy = "/api/v1/setup/local-capability"
    async with open_local_test_client(include_origin=False, fetch_site=None) as native:
        me = "/api/v1/auth/me"
        assert (await native.get(me)).status_code == 401
        proof = {LOCAL_CAPABILITY_HEADER: secret}
        for invalid in (
            {"Host": "127.0.0.1:8001"},
            {"Origin": "http://localhost:8000"},
            {"Forwarded": "for=127.0.0.1"},
            {"Sec-Fetch-Site": "cross-site"},
        ):
            assert (await native.get(me, headers={**proof, **invalid})).status_code == 401
        assert (await native.get(me, headers=proof)).json()["user_id"] == LOCAL_ADMIN_USER_ID
        assert (await native.put(
            policy, json={"require_local_capability": True},
            headers={**proof, "Sec-Fetch-Site": "same-origin"},
        )).status_code == 401
        assert (await native.put(
            policy, json={"require_local_capability": True}, headers=proof,
        )).json() == {"require_local_capability": True}
        assert (await native.get("/api/v1/setup/status")).json()["require_local_capability"]

        issue_local_capability(rotate=True)
        assert (await native.get(me, headers=proof)).status_code == 401
        replacement = read_local_capability()
        assert replacement and replacement != secret
        assert (await native.put(
            policy, json={"require_local_capability": False},
            headers={LOCAL_CAPABILITY_HEADER: replacement},
        )).json() == {"require_local_capability": False}


class TestBootstrapAndAccessMode:
    @pytest.mark.asyncio
    async def test_initial_status_blocks_registration_until_bootstrap_and_rejects_double_bootstrap(
        self,
    ) -> None:
        async with open_test_client() as client:
            status = (await client.get("/api/v1/setup/status")).json()
            assert status["initialized"] is False
            assert status["access_mode"] == "LOCAL"
            assert status["user_count"] == 0
            assert status["bootstrap_token_required"] is True

            early_reg = await client.post(
                "/api/v1/users",
                json={"username": "early", "password": "Password123!"},
            )
            assert early_reg.status_code == 403

            token = bootstrap_token_manager.ensure_token(None, initialized=False)
            assert token is not None
            boot = await client.post(
                "/api/v1/setup/bootstrap",
                json={
                    "username": "owner1",
                    "password": "OwnerPassword123!",
                    "access_mode": "GLOBAL",
                    "bootstrap_token": token,
                },
            )
            assert boot.status_code == 201
            boot_data = boot.json()
            assert boot_data["initialized"] is True
            assert boot_data["requires_login"] is True
            assert "access_token" not in boot_data
            assert "refresh_token" not in boot_data
            assert not boot.headers.get_list("set-cookie")

            # Explicit login succeeds after bootstrap
            login = await client.post(
                "/api/v1/auth/login",
                json={"username": "owner1", "password": "OwnerPassword123!"},
            )
            assert login.status_code == 200
            assert login.json()["authenticated"] is True

            after = (await client.get("/api/v1/setup/status")).json()
            assert after["initialized"] is True and after["access_mode"] == "GLOBAL"
            assert after["bootstrap_token_required"] is False

            # Double bootstrap rejected
            second = await client.post(
                "/api/v1/setup/bootstrap",
                json={
                    "username": "owner2",
                    "password": "OwnerPassword123!",
                    "access_mode": "LOCAL",
                },
            )
            assert second.status_code in (400, 409)

            # Registration blocked in GLOBAL mode
            blocked = await client.post(
                "/api/v1/users",
                json={"username": "stranger", "password": "Password123!"},
            )
            assert blocked.status_code == 403

    @pytest.mark.asyncio
    async def test_access_mode_switch_is_owner_only_and_controls_local_registration(self) -> None:
        await seed_system_state(initialized=True, access_mode="LOCAL")
        await seed_user("u_owner", "owner", role="owner")
        await seed_user("u_admin", "admin", role="admin")
        await seed_user("u_member", "member", role="member")

        owner_hdr = await seed_api_key("u_owner", ["admin:full", "global:*"])
        admin_hdr = await seed_api_key("u_admin", ["admin:full", "global:*"])
        member_hdr = await seed_api_key("u_member", ["user:read"])

        async with open_test_client() as client:
            # Non-owners and unauthenticated callers rejected (including forged global.* on admin)
            assert (
                await client.put("/api/v1/setup/access-mode", json={"access_mode": "GLOBAL"})
            ).status_code == 401
            assert (
                await client.put(
                    "/api/v1/setup/access-mode", json={"access_mode": "GLOBAL"}, headers=admin_hdr
                )
            ).status_code == 403
            assert (
                await client.put(
                    "/api/v1/setup/access-mode", json={"access_mode": "GLOBAL"}, headers=member_hdr
                )
            ).status_code == 403

            # Invalid value -> 422
            assert (
                await client.put(
                    "/api/v1/setup/access-mode", json={"access_mode": "INVALID"}, headers=owner_hdr
                )
            ).status_code == 422

            # LOCAL registration succeeds and assigns viewer role
            local_reg = await client.post(
                "/api/v1/users",
                json={"username": "localviewer", "password": "LocalPassword123!"},
            )
            assert local_reg.status_code == 201
            assert "viewer" in local_reg.json()["roles"]

            # Owner flips LOCAL -> GLOBAL: registration blocked, existing users still work
            assert (
                await client.put(
                    "/api/v1/setup/access-mode", json={"access_mode": "GLOBAL"}, headers=owner_hdr
                )
            ).status_code == 200
            assert (
                await client.post(
                    "/api/v1/users",
                    json={"username": "blockeduser", "password": "LocalPassword123!"},
                )
            ).status_code == 403
            assert (await client.get("/api/v1/auth/me", headers=member_hdr)).status_code == 200

            # Owner flips GLOBAL -> LOCAL: registration works again
            assert (
                await client.put(
                    "/api/v1/setup/access-mode", json={"access_mode": "LOCAL"}, headers=owner_hdr
                )
            ).status_code == 200
            assert (
                await client.post(
                    "/api/v1/users",
                    json={"username": "localagain", "password": "LocalPassword123!"},
                )
            ).status_code == 201


class TestLocalZeroLoginAndVpsLockdown:
    @pytest.mark.asyncio
    async def test_local_zero_login_loopback_spoofing_and_exposure_gate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ONX_DEPLOYMENT_PROFILE", "local")
        monkeypatch.delenv("ONX_PANEL_BIND_HOST", raising=False)
        monkeypatch.delenv("MCS_PANEL_BIND_HOST", raising=False)
        monkeypatch.setattr(config_mod, "_ACTIVE_PANEL_BIND_HOST", None)
        monkeypatch.setattr(config_mod, "_ACTIVE_PANEL_BIND_PORT", None)

        assert database._session_factory is not None
        async with database._session_factory() as session:
            assert await ensure_local_admin_provisioned(session) is True
            await session.commit()

        app, _, _, _ = build_test_app()
        async with open_local_test_client(app) as loopback:
            st = (await loopback.get("/api/v1/setup/status")).json()
            assert st["auth_mode"] == "local_zero_login" and st["password_configured"] is False

            me = (await loopback.get("/api/v1/auth/me")).json()
            assert me["user_id"] == LOCAL_ADMIN_USER_ID and me["username"] == LOCAL_ADMIN_USERNAME

            # Spoofed proxy headers / foreign Host / invalid Bearer fail closed (401)
            for hdrs in (
                {"X-Forwarded-For": "203.0.113.10"},
                {"X-Forwarded-For": "127.0.0.1"},
                {"Forwarded": "for=127.0.0.1"},
                {"X-Real-IP": "127.0.0.1"},
                {"Host": "evil.attacker.com:8000"},
                {"Authorization": "Bearer invalid.jwt.token"},
            ):
                assert (await loopback.get("/api/v1/servers", headers=hdrs)).status_code == 401

            # Create server; verify exposure & bind mutations fail closed until credentials set
            with patch(
                "app.modules.server.application.services.jar_service.download_server_jar",
                AsyncMock(return_value="/tmp/mock-jar/server.jar"),
            ):
                srv = await loopback.post(
                    "/api/v1/servers",
                    json={
                        "name": "LocalSrv",
                        "minecraft_version": "1.21",
                        "min_memory_mb": 1024,
                        "max_memory_mb": 2048,
                        "port": 25565,
                    },
                )
            assert srv.status_code == 201
            sid = srv.json()["server_id"]

            for method, url, payload in (
                (
                    "PUT",
                    "/api/v1/exposure/panel",
                    {"method": "playit_http", "desired_state": "ENABLED"},
                ),
                (
                    "PUT",
                    "/api/v1/exposure/panel",
                    {"method": "port_forward", "desired_state": "ENABLED"},
                ),
                ("PATCH", "/api/v1/settings", {"panel_bind_host": "0.0.0.0"}),
                ("PUT", "/api/v1/setup/access-mode", {"access_mode": "GLOBAL"}),
            ):
                r = await loopback.request(method, url, json=payload)
                assert r.status_code == 403
                assert r.json()["code"] == "PASSWORD_REQUIRED_FOR_EXPOSURE"
            # Per-server Minecraft exposure stays available in passwordless
            # local mode; only panel-wide exposure/bind changes are gated.
            srv_exp = await loopback.put(
                f"/api/v1/servers/{sid}/exposure",
                json={"method": "playit", "desired_state": "ENABLED"},
            )
            assert srv_exp.status_code == 200
            with (
                patch(
                    "app.modules.exposure.application.commands.generate_playit_claim_code",
                    return_value=("abc123def4", "https://playit.gg/claim/abc123def4"),
                ),
                patch("app.modules.exposure.application.commands.get_playit_supervisor") as get_sup,
            ):
                get_sup.return_value.start = AsyncMock()
                claim = await loopback.post("/api/v1/exposure/agent/claim")
            assert claim.status_code == 201
            get_sup.return_value.start.assert_awaited_once()
            assert get_live_settings().panel_bind_host == "127.0.0.1"

            # Configuring credentials permanently disables zero-login and requires explicit login
            cred = await loopback.post(
                "/api/v1/setup/credentials",
                json={"username": "localowner", "password": "SecureLocalPassword123!"},
            )
            assert cred.status_code == 200
            assert "access_token" not in cred.json()
            assert (await loopback.get("/api/v1/servers")).status_code == 401

        async with open_test_client(app) as authed_owner:
            await login_browser_client(
                authed_owner,
                username="localowner",
                password="SecureLocalPassword123!",
            )
            assert (
                await authed_owner.post(
                    "/api/v1/setup/credentials",
                    json={"username": "hijack", "password": "AnotherPassword123!"},
                )
            ).status_code == 409
            assert (
                await authed_owner.patch("/api/v1/settings", json={"panel_bind_host": "0.0.0.0"})
            ).status_code == 200

        # Non-loopback IP fails closed even before credentials
        async with AsyncClient(
            transport=ASGITransport(app=app, client=("192.168.1.50", 50003)),
            base_url="http://192.168.1.50:8000",
        ) as lan:
            assert (await lan.get("/api/v1/servers")).status_code == 401

    @pytest.mark.asyncio
    async def test_local_zero_login_owner_grants_marketplace_and_fails_closed_after_global(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ONX_DEPLOYMENT_PROFILE", "local")
        monkeypatch.delenv("ONX_PANEL_BIND_HOST", raising=False)
        monkeypatch.delenv("MCS_PANEL_BIND_HOST", raising=False)
        monkeypatch.setattr(config_mod, "_ACTIVE_PANEL_BIND_HOST", None)

        assert database._session_factory is not None
        async with database._session_factory() as session:
            session.add(
                RoleModel(
                    id="role-owner-json",
                    name="owner",
                    description="Owner",
                    permissions=json.dumps(["admin:full", "global:*"]),
                )
            )
            await session.commit()
            assert await ensure_local_admin_provisioned(session) is True
            await session.commit()
            claims = await resolve_local_auto_auth(
                "127.0.0.1",
                {
                    "host": "127.0.0.1:8000",
                    "x-onx-intent": "1",
                    "sec-fetch-site": "same-origin",
                },
                session,
                method="GET",
                scheme="http",
            )
            assert claims is not None and "plugin:manage" in claims["permissions"]

        class _FakeProvider:
            async def search(self, _query: str, **_kwargs: object) -> PluginSearchPage:
                return PluginSearchPage(
                    items=[PluginSearchResult(project_id="p1", slug="lithium", title="Lithium")],
                    total_hits=1,
                )

        app, _, _, _ = build_test_app()
        with patch(
            "app.api.v1.routers.marketplace.build_plugin_catalog_provider",
            return_value=_FakeProvider(),
        ):
            async with open_local_test_client(app, client_addr=("127.0.0.1", 50123)) as client:
                ok = await client.get("/api/v1/marketplace/search", params={"query": "lithium"})
                assert ok.status_code == 200 and ok.json()["total_hits"] == 1

                async with database._session_factory() as session:
                    state = await session.get(SystemStateModel, "default")
                    assert state is not None
                    state.password_configured = True
                    state.access_mode = "GLOBAL"
                    await session.commit()

                denied = await client.get("/api/v1/marketplace/search", params={"query": "lithium"})
                assert denied.status_code in (401, 403)

    @pytest.mark.asyncio
    async def test_vps_lockdown_hides_docs_even_in_debug_locks_metrics_and_defaults_global(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ONX_DEPLOYMENT_PROFILE", "vps")
        monkeypatch.setenv("ONX_PANEL_BIND_HOST", "0.0.0.0")
        monkeypatch.setenv("ONX_DEBUG", "true")

        app, _, _, _ = build_test_app()
        async with (
            open_test_client(app, client_addr=("198.51.100.50", 54321)) as owner_client,
            open_test_client(app, client_addr=("198.51.100.50", 54322)) as viewer_client,
            open_test_client(app, client_addr=("198.51.100.50", 54323)) as sa_client,
            open_test_client(app, client_addr=("198.51.100.50", 54324)) as anon_client,
        ):
            # Docs, redoc, and OpenAPI are masked (404) in VPS profile even when ONX_DEBUG=true
            assert (await anon_client.get("/docs")).status_code == 404
            assert (await anon_client.get("/redoc")).status_code == 404
            assert (await anon_client.get("/openapi.json")).status_code == 404
            assert (await anon_client.get("/metrics")).status_code == 401

            await bootstrap_and_login_owner(
                owner_client,
                username="vpsowner",
                password="owner-password-123",
                access_mode=None,
            )
            assert (await anon_client.get("/api/v1/setup/status")).json()["access_mode"] == "GLOBAL"

            # Anonymous self-registration blocked in VPS mode
            assert (
                await anon_client.post(
                    "/api/v1/users",
                    json={"username": "attacker", "password": "attacker-password-123"},
                )
            ).status_code == 403

            # Viewer vs server_admin on /metrics and /monitoring/host-resources
            for uname, role in (("v1", "viewer"), ("sa1", "server_admin")):
                assert (
                    await owner_client.post(
                        "/api/v1/users/manage",
                        json={"username": uname, "password": f"{uname}-password-123", "role": role},
                    )
                ).status_code == 201
            await login_browser_client(viewer_client, username="v1", password="v1-password-123")
            await login_browser_client(sa_client, username="sa1", password="sa1-password-123")

            assert (await viewer_client.get("/metrics")).status_code == 403
            assert (await sa_client.get("/metrics")).status_code == 403
            assert (await viewer_client.get("/api/v1/monitoring/host-resources")).status_code == 403
            assert (await sa_client.get("/api/v1/monitoring/host-resources")).status_code == 200
            assert (await owner_client.get("/metrics")).status_code in (200, 501)


class TestDeploymentProfileAndSecretBootstrap:
    def test_deployment_profile_env_parsing_and_validation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ONX_DEPLOYMENT_PROFILE", raising=False)
        monkeypatch.delenv("MCS_DEPLOYMENT_PROFILE", raising=False)
        assert AppSettings().deployment_profile == "vps"

        monkeypatch.setenv("ONX_DEPLOYMENT_PROFILE", "local")
        assert AppSettings().deployment_profile == "local"

        monkeypatch.delenv("ONX_DEPLOYMENT_PROFILE", raising=False)
        monkeypatch.setenv("MCS_DEPLOYMENT_PROFILE", "LOCAL")
        assert AppSettings().deployment_profile == "local"

        monkeypatch.setenv("ONX_DEPLOYMENT_PROFILE", "invalid-mode")
        with pytest.raises(ValidationError):
            AppSettings()

    def test_backup_key_and_master_kek_auto_bootstrap_with_0600(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bak_path = tmp_path / "config" / "backup_encryption_key.bin"
        k1 = load_or_create_backup_key(str(bak_path))
        assert len(k1) == 32 and load_or_create_backup_key(str(bak_path)) == k1
        if os.name == "posix":
            assert (bak_path.stat().st_mode & 0o777) == 0o600

        monkeypatch.delenv("ONX_MASTER_KEK", raising=False)
        monkeypatch.delenv("ONX_MASTER_KEK_FILE", raising=False)
        with pytest.raises(MasterKekMissingError):
            load_master_kek(AppSettings(master_kek="", master_kek_file=""))

        if os.name == "posix":
            kek_path = tmp_path / "config" / "master_kek.key"
            orig_kek_env = os.environ.get("ONX_MASTER_KEK_FILE")
            try:
                assert (
                    ensure_master_kek_file(
                        AppSettings(master_kek="", master_kek_file=str(kek_path))
                    )
                    == kek_path
                )
                assert (kek_path.stat().st_mode & 0o777) == 0o600
                assert len(load_master_kek().key_bytes) == 32

                os.chmod(kek_path, 0o644)
                with pytest.raises(SecurityPermissionError):
                    ensure_master_kek_file(
                        AppSettings(master_kek="", master_kek_file=str(kek_path))
                    )
            finally:
                if kek_path.exists():
                    os.chmod(kek_path, 0o600)
                if orig_kek_env is None:
                    os.environ.pop("ONX_MASTER_KEK_FILE", None)
                else:
                    os.environ["ONX_MASTER_KEK_FILE"] = orig_kek_env

        # Env KEK skips file creation
        monkeypatch.delenv("ONX_MASTER_KEK_FILE", raising=False)
        monkeypatch.setenv("ONX_MASTER_KEK", "a5" * 32)
        default_kek = tmp_path / "unused" / "master_kek.key"
        assert ensure_master_kek_file(default_path=default_kek) is None
        assert not default_kek.exists()
