"""Consolidated server lifecycle, API contracts, mode gating, locks, supervisor,
configuration hardening, process identity, provisioning, and JAR resolution tests.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.api import deps
from app.api.v1.routers.setup import UpdateAccessModeRequest, get_setup_status, update_access_mode
from app.core.command_bus import CommandBus, CommandResult
from app.core.config import AppSettings, ConfigFactory
from app.core.event_bus import EventBus
from app.core.exceptions import (
    ConflictError,
    CorruptedDownloadError,
    DownloadError,
    DownloadTimeoutError,
    ServerNotFoundError,
    UnsupportedForgeVersionError,
)
from app.core.identity import IDENTITY
from app.core.persistence.db import database
from app.core.process_utils import ProcessIdentityCheck, verify_process_identity
from app.core.query_bus import QueryBus
from app.core.settings_store import _DEFAULTS, _coerce, get_live_settings, init_settings_store
from app.main import app
from app.modules.exposure.infrastructure.models import (
    ServerExposureModel,
    ServerExposureTargetModel,
)
from app.modules.server.application.branch_settings import save_branch_scoped_settings
from app.modules.server.application.commands.create_server import (
    CreateServerCommand,
    CreateServerHandler,
)
from app.modules.server.application.commands.delete_server import (
    DeleteServerCommand,
    DeleteServerHandler,
)
from app.modules.server.application.commands.import_server import (
    ImportServerCommand,
    ImportServerHandler,
)
from app.modules.server.application.commands.restart_server import (
    RestartServerCommand,
    RestartServerHandler,
)
from app.modules.server.application.commands.stop_server import (
    StopServerCommand,
    StopServerHandler,
    is_stop_confirmed,
)
from app.modules.server.application.commands.update_server_config import (
    UpdateServerConfigCommand,
    UpdateServerConfigHandler,
)
from app.modules.server.application.lifecycle_lock import (
    LeaseToken,
    ServerLifecycleLeaseManager,
    ServerLifecycleLockTimeoutError,
)
from app.modules.server.application.queries.get_server import GetServerHandler, GetServerQuery
from app.modules.server.application.read_models import resolve_display_name
from app.modules.server.application.runtime_ownership import RuntimeOwnershipManager
from app.modules.server.application.services.forge_provisioner import ForgeProvisioner
from app.modules.server.application.services.installer_provisioner import (
    FailureClass,
    InstallerProvisioner,
    ProvisioningRegistry,
)
from app.modules.server.application.services.jar_service import (
    _do_download,
    _parse_forge_metadata,
    _parse_neoforge_metadata,
    _resolve_fabric_url,
    clear_metadata_cache,
    download_server_jar,
    fetch_fabric_versions,
    fetch_forge_versions,
    get_fabric_meta_bases,
    resolve_forge_build,
    resolve_forge_promotion,
    resolve_neoforge_build,
)
from app.modules.server.application.services.provisioning_telemetry import (
    ProvisioningTelemetryStore,
)
from app.modules.server.application.supervisor import RuntimeSupervisor
from app.modules.server.domain.aggregate import Server, ServerStatus
from app.modules.server.domain.installer import InstallerResult, InstallerRunner, ProgressLine
from app.modules.server.domain.runtime_exceptions import (
    BuildResolutionError,
    InstallerDownloadError,
    InsufficientDiskError,
    MetadataFetchError,
)
from app.modules.server.domain.value_objects import (
    JavaArguments,
    LocationType,
    MemoryAllocation,
    PortNumber,
    ServerDeployment,
    ServerMode,
    ServerProperties,
    ServerType,
)
from app.modules.server.infrastructure.installer import SubprocessInstallerRunner
from app.modules.server.infrastructure.providers import provider_factory
from app.modules.server.infrastructure.providers.base import (
    ServerHandle,
    ServerProvider,
    ServerRuntimeStatus,
)
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import MinecraftVersion, ServerId
from app.modules.versioning.application.loader_ref import derive_loader_ref_from_parts
from app.modules.versioning.domain.lockfile import LoaderRef, LockfileV21
from app.modules.versioning.infrastructure.models import ServerUpgradeModel
from app.registration import register_handlers
from tests.helpers import seed_admin_header, seed_principal_api_key, seed_server

pytestmark = pytest.mark.usefixtures("init_test_db")
_POSIX_ONLY = pytest.mark.skipif(os.name != "posix", reason="ArtifactCas requires POSIX")


async def _auth_header(perms: list[str], roles: list[str] | None = None) -> dict[str, str]:
    role = (roles or ["viewer"])[0]
    uid = f"usr-srv-{role}"
    return await seed_principal_api_key(uid, role=role, permissions=perms)


async def _seed_runtime_server(
    server_id: str,
    *,
    status: ServerStatus = ServerStatus.RUNNING,
    port: int = 25565,
    external_id: str = "ext-123",
    pid: int = 1234,
    mode: ServerMode = ServerMode.SIMPLE,
    root_path: Path | None = None,
) -> Server:
    rp = root_path or (Path(AppSettings().servers_data_dir) / server_id)
    rp.mkdir(parents=True, exist_ok=True)
    async with database.session_factory() as session:
        srv = Server.create(
            server_id=ServerId(server_id),
            name=f"Server-{server_id}",
            server_type=ServerType.PAPER,
            minecraft_version=MinecraftVersion.parse("1.21.1"),
            memory=MemoryAllocation(1024, 2048),
            java_args=JavaArguments(),
            properties=ServerProperties(port=PortNumber(port)),
            deployment=ServerDeployment(
                location_type=LocationType.DOCKER,
                root_path=str(rp),
                working_directory=".",
                startup_jar="server.jar",
            ),
            mode=mode,
        )
        if status in (
            ServerStatus.STARTING,
            ServerStatus.RUNNING,
            ServerStatus.STOPPING,
            ServerStatus.STOPPED,
        ):
            srv.start()
            srv.record_runtime_starting(pid=pid, port=port, external_id=external_id)
            if status in (ServerStatus.RUNNING, ServerStatus.STOPPING, ServerStatus.STOPPED):
                srv.mark_running(pid=pid, port=port, external_id=external_id)
                if status == ServerStatus.STOPPING:
                    srv.stop(reason="test stopping")
                elif status == ServerStatus.STOPPED:
                    srv.stop(reason="test stopped")
                    srv.mark_stopped()
        elif status == ServerStatus.PROVISIONING:
            srv.begin_provisioning()
        srv.collect_events()
        await SQLServerRepository(session).save(srv)
        await session.commit()
        return srv


# ── API contracts, secret scrubbing, UTC serialization & mode gating ──────────


class TestServerApiAndModePolicy:
    async def test_server_secrets_scrubbing_icon_pending_upgrade_and_utc_z(self) -> None:
        cmd_bus, qry_bus, ev_bus = CommandBus(), QueryBus(), EventBus()
        register_handlers(cmd_bus, qry_bus, ev_bus)
        deps.init_buses(cmd_bus, qry_bus, ev_bus)

        hdr = await seed_admin_header()
        srv_dir = Path(AppSettings().servers_data_dir) / "srv-api-1"
        srv_dir.mkdir(parents=True, exist_ok=True)
        (srv_dir / "server.properties").write_text(
            "rcon.password=secret123\nserverPassword=pw2\napi-key=k3\ndifficulty=hard\nmotd=Hi\n",
            encoding="utf-8",
        )
        await seed_server("srv-api-1", "API Test", srv_dir, port=25565)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Detail omits secret keys & serializes UTC 'Z'
            det = await client.get("/api/v1/servers/srv-api-1", headers=hdr)
            assert det.status_code == 200
            raw = det.json().get("raw_properties", {})
            assert not ({"rcon.password", "serverPassword", "api-key"} & set(raw))
            assert raw["difficulty"] == "hard"
            assert det.json()["created_at"].endswith("Z")

            # 2. PATCH preserves omitted secrets & blocks direct or masked rcon.password overwrite
            assert (
                await client.patch(
                    "/api/v1/servers/srv-api-1",
                    json={"properties": {"motd": "Updated"}},
                    headers=hdr,
                )
            ).status_code == 200
            assert "rcon.password=secret123" in (srv_dir / "server.properties").read_text()

            assert (
                await client.patch(
                    "/api/v1/servers/srv-api-1",
                    json={"properties": {"rcon.password": "new-real"}},
                    headers=hdr,
                )
            ).status_code == 200
            assert "rcon.password=secret123" in (srv_dir / "server.properties").read_text()

            # 3. Invalid java_args rejected on create & update
            assert (
                await client.patch(
                    "/api/v1/servers/srv-api-1",
                    json={"java_args": ["-Xmx1G$(id)"]},
                    headers=hdr,
                )
            ).status_code == 422
            assert (
                await client.post(
                    "/api/v1/servers",
                    json={"name": "Bad", "minecraft_version": "1.21", "java_args": ["-Xmx1G;calc"]},
                    headers=hdr,
                )
            ).status_code == 422

            # 4. Icon data URL valid vs invalid/oversized + has_pending_upgrade flag
            png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
            (srv_dir / "server-icon.png").write_bytes(png)
            rows = (await client.get("/api/v1/servers", headers=hdr)).json()
            item = next(i for i in rows if i["server_id"] == "srv-api-1")
            expected_b64 = base64.b64encode(png).decode("ascii")
            assert item["icon_data_url"] == f"data:image/png;base64,{expected_b64}"
            assert item["has_pending_upgrade"] is False

            (srv_dir / "server-icon.png").write_bytes(b"NOT_PNG")
            item2 = next(
                i
                for i in (await client.get("/api/v1/servers", headers=hdr)).json()
                if i["server_id"] == "srv-api-1"
            )
            assert item2["icon_data_url"] is None

            async with database.session_factory() as sess:
                sess.add(
                    ServerUpgradeModel(
                        id=str(uuid.uuid4()),
                        server_id="srv-api-1",
                        kind="upgrade",
                        mode="simple",
                        status="planned",
                        target_mc="1.21.4",
                        target_loader_id="paper",
                        target_loader_version="latest",
                    )
                )
                await sess.commit()
            item3 = next(
                i
                for i in (await client.get("/api/v1/servers", headers=hdr)).json()
                if i["server_id"] == "srv-api-1"
            )
            assert item3["has_pending_upgrade"] is True

    async def test_advanced_mode_env_flag_setup_merge_and_create_import_gates(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("ONX_ADVANCED_MODE_ENABLED", raising=False)
        monkeypatch.delenv("MCS_ADVANCED_MODE_ENABLED", raising=False)
        monkeypatch.setattr(os, "name", "posix")
        assert AppSettings().advanced_mode_enabled is True
        monkeypatch.setattr(os, "name", "nt")
        assert AppSettings().advanced_mode_enabled is False
        monkeypatch.setenv("ONX_ADVANCED_MODE_ENABLED", "true")
        assert ConfigFactory.global_settings().advanced_mode_enabled is True

        # Setup route merges live flag over stale payload
        fake_bus = AsyncMock()
        fake_bus.ask.return_value = {
            "initialized": True,
            "access_mode": "LOCAL",
            "user_count": 1,
            "version": "1.0.0",
            "advanced_mode_enabled": True,
        }
        fake_bus.send.return_value = CommandResult(
            success=True,
            data={"initialized": True, "access_mode": "GLOBAL", "user_count": 1, "version": "1.0"},
        )
        with patch(
            "app.core.config.ConfigFactory.global_settings",
            return_value=AppSettings(advanced_mode_enabled=False),
        ):
            assert (await get_setup_status(query_bus=fake_bus)).advanced_mode_enabled is False
            resp = await update_access_mode(
                body=UpdateAccessModeRequest(access_mode="GLOBAL"),
                current_user={"roles": ["owner"], "permissions": ["*"]},
                command_bus=fake_bus,
            )
            assert resp.advanced_mode_enabled is False

        # Advanced create blocked when disabled; advanced import unconditionally blocked with 409
        monkeypatch.setattr(os, "name", "posix")
        with (
            patch(
                "app.core.config.ConfigFactory.global_settings",
                return_value=AppSettings(advanced_mode_enabled=False),
            ),
            patch(
                "app.modules.server.application.services.jar_service.resolve_server_dir",
                return_value=str(tmp_path / "srv-adv-fail"),
            ),
        ):
            res_c = await CreateServerHandler(EventBus()).handle(
                CreateServerCommand(name="adv-dis", minecraft_version="1.20.4", mode="advanced")
            )
            assert res_c.success is False and res_c.error_code == "VALIDATION_ERROR"

        src = tmp_path / "src_adv"
        src.mkdir()
        (src / "server.jar").write_bytes(b"PK")
        with patch(
            "app.modules.server.application.commands.import_server.resolve_server_dir",
            return_value=str(tmp_path / "imp-adv-fail"),
        ):
            res_i = await ImportServerHandler(EventBus()).handle(
                ImportServerCommand(
                    name="imp-adv",
                    source_path=str(src),
                    minecraft_version="1.20.4",
                    mode="advanced",
                )
            )
        assert res_i.success is False and res_i.error_code == "CONFLICT"

    async def test_versioning_guard_ordering_401_404_and_409_before_422_403(self) -> None:
        cmd_bus, qry_bus, ev_bus = CommandBus(), QueryBus(), EventBus()
        register_handlers(cmd_bus, qry_bus, ev_bus)
        deps.init_buses(cmd_bus, qry_bus, ev_bus)

        await seed_server("srv-simple-ord", "Simple Ord", None, mode="simple")
        await seed_server("srv-adv-ord", "Adv Ord", None, mode="advanced")
        hdr = await _auth_header(["server:version:read"])
        admin_hdr = await _auth_header(["admin:full"], roles=["admin"])

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Unauthenticated gets 401 regardless of server existence/mode
            for sid in ("srv-missing-ord", "srv-simple-ord", "srv-adv-ord"):
                r = await client.get(f"/api/v1/servers/{sid}/versioning/branches")
                assert r.status_code == 401

            # Authenticated missing gets 404
            assert (
                await client.get("/api/v1/servers/srv-missing-ord/versioning/branches", headers=hdr)
            ).status_code == 404

            # Simple server invalid body or missing commit permission returns 409 BEFORE 422 / 403
            r_422 = await client.post(
                "/api/v1/servers/srv-simple-ord/versioning/branches",
                headers=admin_hdr,
                json={"name": 123},
            )
            assert r_422.status_code == 409
            assert r_422.json().get("code") == "SERVER_MODE_VERSIONING_DISABLED"

            r_403 = await client.post(
                "/api/v1/servers/srv-simple-ord/versioning/branches",
                headers=hdr,
                json={"name": "feat"},
            )
            assert r_403.status_code == 409


# ── Lifecycle locks, commands, stop/restart/delete & supervisor ──────────────


class TestLifecycleLocksAndHandlers:
    async def test_lifecycle_lock_exclusion_expired_steal_reentrancy_and_timeout(self) -> None:
        mgr = ServerLifecycleLeaseManager(database.session_factory)
        sid = "srv-lease-1"
        async with mgr.acquire(sid, holder="h1", wait_timeout=5.0) as token:
            assert isinstance(token, LeaseToken) and not token.reentrant
            async with mgr.acquire(sid, holder="h1", wait_timeout=5.0) as re_tok:
                assert re_tok.reentrant
            async with database.session_factory() as sess:
                row = (
                    await sess.execute(
                        text("SELECT holder FROM server_lifecycle_leases WHERE server_id = :sid"),
                        {"sid": sid},
                    )
                ).fetchone()
                assert row is not None and row[0] == "h1"

        # Expired lease is stolen cleanly without SQLite raw datetime deprecation warnings
        past_iso = (datetime.now(UTC) - timedelta(seconds=100)).isoformat()
        sid_exp = "srv-lease-exp"
        async with database.session_factory() as sess:
            await sess.execute(
                text(
                    "INSERT INTO server_lifecycle_leases "
                    "(server_id, holder, owner_token, acquired_at, expires_at, updated_at) "
                    "VALUES (:sid, 'dead', 'stale-tok', :p, :p, :p)"
                ),
                {"sid": sid_exp, "p": past_iso},
            )
            await sess.commit()
        new_tok = await mgr.try_acquire(sid_exp, holder="new_worker", ttl_seconds=60.0)
        assert new_tok is not None and new_tok.holder == "new_worker"
        assert (
            await mgr.release(LeaseToken(server_id=sid_exp, owner_token="stale-tok", holder="dead"))
            is False
        )
        await mgr.release(new_tok)

        # Wait timeout
        blocker = await mgr.try_acquire("srv-lease-busy", holder="blk", ttl_seconds=60.0)
        assert blocker is not None
        with pytest.raises(ServerLifecycleLockTimeoutError):
            async with mgr.acquire("srv-lease-busy", holder="waiter", wait_timeout=0.05):
                pass
        await mgr.release(blocker)

    async def test_create_server_docker_atomicity_and_windows_error(self, tmp_path: Path) -> None:
        handler = CreateServerHandler(EventBus())
        mock_docker = AsyncMock()
        mock_docker.ping.return_value = False
        mock_docker.last_ping_error = "Docker daemon is running in 'windows' containers mode."
        target_dir = tmp_path / "never_created"

        with patch(
            "app.modules.server.infrastructure.providers.provider_factory.get",
            return_value=mock_docker,
        ):
            res = await handler.handle(
                CreateServerCommand(
                    name="fail-win",
                    server_type="vanilla",
                    minecraft_version="1.20.4",
                    provider="docker",
                    install_dir=str(target_dir),
                )
            )
        assert res.success is False and res.error_code == "DOCKER_UNAVAILABLE"
        assert "windows" in (res.error or "").lower()
        assert not target_dir.exists()
        async with database.session_factory() as sess:
            assert await SQLServerRepository(sess).list() == []

        # Success stamps identity JSON and calls ensure_image
        mock_docker.ping.return_value = True
        srv_ok_dir = tmp_path / "srv-docker-ok"
        with (
            patch(
                "app.modules.server.infrastructure.providers.provider_factory.get",
                return_value=mock_docker,
            ),
            patch(
                "app.modules.server.application.services.jar_service.download_server_jar",
                AsyncMock(),
            ),
            patch(
                "app.modules.server.application.services.jar_service.resolve_server_dir",
                return_value=str(srv_ok_dir),
            ),
        ):
            res_ok = await handler.handle(
                CreateServerCommand(
                    name="ok-docker",
                    server_type="vanilla",
                    minecraft_version="1.20.4",
                    provider="docker",
                )
            )
        assert res_ok.success is True
        mock_docker.ensure_image.assert_awaited_once_with("eclipse-temurin:17-jre-jammy")
        ident_p = srv_ok_dir / IDENTITY.identity_dir_new / IDENTITY.identity_file
        assert json.loads(ident_p.read_text())["provider"] == "docker"

    async def test_stop_restart_and_delete_handlers_and_upnp_teardown(self) -> None:
        # is_stop_confirmed contract
        assert is_stop_confirmed(None) is False
        assert (
            is_stop_confirmed(CommandResult(success=True, data={"stop_confirmed": False})) is False
        )
        assert (
            is_stop_confirmed(
                CommandResult(success=True, data={"stop_confirmed": True, "warnings": ["w"]})
            )
            is False
        )
        assert (
            is_stop_confirmed(
                CommandResult(
                    success=True,
                    data={"stop_confirmed": True, "warnings": [], "provider_errors": []},
                )
            )
            is True
        )

        ev = EventBus()
        # Confirmed stop -> STOPPED; still active -> reverts RUNNING; unconfirmed -> STOPPING
        await _seed_runtime_server("srv-s-ok", status=ServerStatus.RUNNING)
        await _seed_runtime_server("srv-s-fail", status=ServerStatus.RUNNING)
        await _seed_runtime_server("srv-s-unconf", status=ServerStatus.RUNNING, external_id="")
        for sid, prov_status, ext_ok, exp_status in [
            ("srv-s-ok", ServerRuntimeStatus.STOPPED, True, ServerStatus.STOPPED),
            ("srv-s-fail", ServerRuntimeStatus.RUNNING, False, ServerStatus.RUNNING),
            ("srv-s-unconf", ServerRuntimeStatus.STOPPED, False, ServerStatus.STOPPING),
        ]:
            mp = AsyncMock(
                stop=AsyncMock(return_value=None), status=AsyncMock(return_value=prov_status)
            )
            with (
                patch(
                    "app.modules.server.application.commands.stop_server.provider_factory.get",
                    return_value=mp,
                ),
                patch(
                    "app.modules.server.application.commands.stop_server._port_is_listening",
                    return_value=False,
                ),
                patch.object(RuntimeSupervisor, "start_for", MagicMock()),
            ):
                res = await StopServerHandler(ev).handle(StopServerCommand(server_id=sid))
                assert res.success is ext_ok
            async with database.session_factory() as sess:
                loaded = await SQLServerRepository(sess).get(ServerId(sid))
                assert loaded.status == exp_status

        # Restart aborts on unconfirmed stop without consuming restore
        await _seed_runtime_server("srv-rst-fail", status=ServerStatus.RUNNING)
        mp_run = AsyncMock(
            stop=AsyncMock(return_value=None),
            status=AsyncMock(return_value=ServerRuntimeStatus.RUNNING),
        )
        with (
            patch(
                "app.modules.server.application.commands.stop_server.provider_factory.get",
                return_value=mp_run,
            ),
            patch(
                "app.modules.server.application.commands.start_server.provider_factory.get",
                return_value=mp_run,
            ),
            patch(
                "app.modules.server.application.commands.start_server.consume_pending_restore",
                AsyncMock(),
            ) as mock_restore,
        ):
            r_fail = await RestartServerHandler(ev).handle(
                RestartServerCommand(server_id="srv-rst-fail")
            )
            assert r_fail.success is False
            mock_restore.assert_not_called()

        # Delete server tears down exposure UPnP + cloudflared, cancels provisioning tasks
        await _seed_runtime_server("srv-del-exp", status=ServerStatus.STOPPED, port=25565)
        async with database.session_factory() as sess:
            sess.add(
                ServerExposureModel(
                    id="exp-d1",
                    server_id="srv-del-exp",
                    branch_name="main",
                    method="port_forward",
                    desired_state="ENABLED",
                    aggregate_status="ACTIVE",
                )
            )
            sess.add(
                ServerExposureTargetModel(
                    id="tgt-d1",
                    exposure_id="exp-d1",
                    service_type="java",
                    protocol="tcp",
                    local_port=25565,
                    public_address="198.51.100.1:25565",
                    status="ACTIVE",
                )
            )
            await sess.commit()

        mock_upnp = MagicMock(delete_mapping=AsyncMock(return_value=True))
        mock_cf = MagicMock(stop=AsyncMock())
        mock_factory = MagicMock(
            get=MagicMock(
                return_value=MagicMock(
                    status=AsyncMock(return_value=ServerRuntimeStatus.STOPPED), destroy=AsyncMock()
                )
            )
        )
        with (
            patch(
                "app.modules.exposure.infrastructure.upnp.AsyncUPnPService",
                return_value=mock_upnp,
            ),
            patch(
                "app.modules.exposure.infrastructure.cloudflared.get_server_cloudflared_supervisor",
                return_value=mock_cf,
            ),
        ):
            d_res = await DeleteServerHandler(ev, provider_factory=mock_factory).handle(
                DeleteServerCommand(server_id="srv-del-exp")
            )
        assert d_res.success is True
        mock_upnp.delete_mapping.assert_awaited_once_with(
            25565, protocol="TCP", owner="onx-route-tgt-d1", internal_port=25565
        )

        await _seed_runtime_server("srv-del-prov", status=ServerStatus.PROVISIONING)
        task = asyncio.create_task(asyncio.sleep(60))
        ProvisioningRegistry.register_task("srv-del-prov", task)
        with patch(
            "app.modules.server.application.commands.delete_server._port_is_listening",
            return_value=False,
        ):
            assert (
                await DeleteServerHandler(ev).handle(DeleteServerCommand(server_id="srv-del-prov"))
            ).success is True
        assert task.cancelled() or task.done()

    @_POSIX_ONLY
    async def test_delete_server_cascades_host_state_and_frees_dead_cache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.core.host_state import ensure_host_state_layout
        from app.modules.versioning.domain.lockfile import (
            EnvServer,
            LecRef,
            LoaderRef,
            LockfileFile,
            LockfileV21,
            Origin,
            dump_lockfile,
        )
        from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas
        from app.modules.versioning.infrastructure.lec_store import LecStore

        monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
        monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
        monkeypatch.setenv("ONX_BACKUP_STORAGE_PATH", str(tmp_path / "backups"))

        ev = EventBus()
        dead_sid = "srv-del-host"
        live_sid = "srv-keep-host"
        await _seed_runtime_server(dead_sid, status=ServerStatus.STOPPED, port=25661)
        await _seed_runtime_server(live_sid, status=ServerStatus.STOPPED, port=25662)

        settings = AppSettings()
        layout = ensure_host_state_layout(settings)
        store = LecStore(layout, settings=settings)
        cas = ArtifactCas(layout.cas)

        dead_key = "paper/1.21.1/100"
        live_key = "paper/1.21.1/101"
        dead_digest = cas.put_bytes(b"dead-mod")
        live_digest = cas.put_bytes(b"live-mod")
        async with database.session_factory() as session:
            for key in (dead_key, live_key):
                staging = store.create_staging_dir(key)
                cache_dir = staging / "cache"
                cache_dir.mkdir(parents=True, exist_ok=True)
                (cache_dir / "paper.jar").write_bytes(b"p")
                await store.publish_staged_entry(
                    staging, key, java_major=21, session=session
                )
            await session.commit()

        def _lock(key: str, digest: bytes | str) -> bytes:
            return dump_lockfile(
                LockfileV21(
                    format=2,
                    mc="1.21.1",
                    loader=LoaderRef(id="paper", version=key.rsplit("/", 1)[-1]),
                    base_overrides={},
                    files=(
                        LockfileFile(
                            path="mods/mod.jar",
                            sha256=str(digest),
                            size=8,
                            optional=False,
                            env_server=EnvServer.REQUIRED,
                            origin=Origin.PAPERMC,
                        ),
                    ),
                    lec=LecRef(key=key),
                )
            )

        for sid, key, digest in (
            (dead_sid, dead_key, dead_digest),
            (live_sid, live_key, live_digest),
        ):
            meta_dir = layout.server_meta_dir(sid)
            meta_dir.mkdir(parents=True, exist_ok=True)
            (meta_dir / "onx-jars.lock.json").write_bytes(_lock(key, digest))

        for subdir in (layout.repos, layout.journal, layout.class_c_vault, layout.quarantine):
            per_server = subdir / dead_sid
            per_server.mkdir(parents=True, exist_ok=True)
            (per_server / "marker.txt").write_text("dead", encoding="utf-8")
        live_repos = layout.repos / live_sid
        live_repos.mkdir(parents=True, exist_ok=True)
        (live_repos / "marker.txt").write_text("live", encoding="utf-8")

        template_dir = layout.data_templates_dir(dead_sid) / "tpl-1"
        template_dir.mkdir(parents=True, exist_ok=True)
        (template_dir / "world.txt").write_text("kept", encoding="utf-8")
        backup_dir = Path(settings.backup_storage_path) / "tier1" / dead_sid / "b1"
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "marker.txt").write_text("kept", encoding="utf-8")

        mock_factory = MagicMock(
            get=MagicMock(
                return_value=MagicMock(
                    status=AsyncMock(return_value=ServerRuntimeStatus.STOPPED),
                    destroy=AsyncMock(),
                )
            )
        )
        result = await DeleteServerHandler(ev, provider_factory=mock_factory).handle(
            DeleteServerCommand(
                server_id=dead_sid,
                backup_disposition="archive",
                template_disposition="archive",
            )
        )
        assert result.success is True, result.error

        for subdir in (
            layout.repos,
            layout.server_meta,
            layout.journal,
            layout.class_c_vault,
            layout.quarantine,
        ):
            assert not (subdir / dead_sid).exists()
        assert template_dir.is_dir()
        assert backup_dir.is_dir()
        assert not store.entry_dir(dead_key).exists()
        assert not cas.has(dead_digest)
        assert store.is_ready(live_key)
        assert cas.has(live_digest)
        assert (live_repos / "marker.txt").is_file()

    async def test_supervisor_stale_deadline_cleanup_and_query_update(self) -> None:
        RuntimeSupervisor._instances.clear()
        srv = Server.create(
            server_id=ServerId("sup-srv"),
            name="Sup",
            server_type=ServerType.VANILLA,
            minecraft_version=MinecraftVersion.parse("1.21"),
            memory=MemoryAllocation(1024, 2048),
            java_args=JavaArguments(),
            properties=ServerProperties(port=PortNumber(25565)),
        )
        srv.start()
        srv.collect_events()
        prov = MagicMock(spec=ServerProvider)
        prov.wait_ready = AsyncMock(return_value=False)
        prov.verify_process = AsyncMock(return_value=True)
        prov.status = AsyncMock(return_value=ServerRuntimeStatus.RUNNING)
        prov.get_address = AsyncMock(return_value="127.0.0.1")

        now = 1000.0

        async def _fake_sleep(dur: float) -> None:
            nonlocal now
            now += min(dur, 0.1)

        with (
            patch("time.monotonic", side_effect=lambda: now),
            patch(
                "app.modules.server.application.supervisor.asyncio.sleep",
                side_effect=_fake_sleep,
            ),
        ):
            sup = RuntimeSupervisor(
                server=srv,
                provider=prov,
                handle=ServerHandle(provider="docker", server_id="sup-srv", external_id="onx-sup"),
                repo_get=AsyncMock(return_value=srv),
                repo_save=AsyncMock(),
                health_interval=0.05,
                startup_timeout=0.3,
            )
            await sup._verify_startup()
            assert srv.status == ServerStatus.STARTING
            now += 15.0
            srv.mark_stopped()
            srv.start()
            await sup.start()
            if sup._task:
                sup._task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await sup._task
            t2 = now
            await sup._verify_startup()
            assert now - t2 >= 0.25

        # _cleanup_os_resources uses subprocess & swallows TimeoutExpired
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="tmux", timeout=5)):
            await sup._cleanup_os_resources()
        RuntimeSupervisor._instances.clear()

        # GetServerHandler dynamically updates running host
        await _seed_runtime_server("srv-q-live", status=ServerStatus.RUNNING, port=25569)
        dk_prov = provider_factory.get("docker")
        with patch.object(dk_prov, "get_address", AsyncMock(return_value="172.17.0.9")):
            got = await GetServerHandler().handle(GetServerQuery(server_id="srv-q-live"))
        assert got.deployment_host == "172.17.0.9"
        with pytest.raises(ServerNotFoundError):
            await GetServerHandler().handle(GetServerQuery(server_id="no-such"))


# ── Settings hardening, CPU config, Windows grace & Process Identity ─────────


class TestSettingsAndProcessIdentity:
    async def test_port_collision_cpu_preservation_and_branch_runtime_settings(
        self, tmp_path: Path, event_bus: EventBus
    ) -> None:
        s1_dir = tmp_path / "s1"
        s2_dir = tmp_path / "s2"
        await _seed_runtime_server(
            "srv-cfg-1", status=ServerStatus.STOPPED, port=25565, root_path=s1_dir
        )
        await _seed_runtime_server(
            "srv-cfg-2", status=ServerStatus.STOPPED, port=25566, root_path=s2_dir
        )
        (s1_dir / "server.properties").write_text("server-port=25565\ncustom-key=keep\n")

        handler = UpdateServerConfigHandler(event_bus)
        with pytest.raises(ConflictError, match="already in use"):
            await handler.handle(
                UpdateServerConfigCommand(server_id="srv-cfg-1", properties={"server-port": 25566})
            )
        with (
            patch(
                "app.modules.server.application.commands.update_server_config."
                "async_get_live_docker_published_ports",
                AsyncMock(return_value={25570}),
            ),
            pytest.raises(ConflictError, match="published"),
        ):
            await handler.handle(
                UpdateServerConfigCommand(server_id="srv-cfg-1", properties={"server-port": 25570})
            )

        await handler.handle(
            UpdateServerConfigCommand(
                server_id="srv-cfg-1", cpu_cores=4, cpu_affinity="0,1", java_args=["-XX:+UseZGC"]
            )
        )
        await handler.handle(UpdateServerConfigCommand(server_id="srv-cfg-1", cpu_cores=2))
        await handler.handle(
            UpdateServerConfigCommand(server_id="srv-cfg-1", properties={"motd": "Hi"})
        )
        async with database.session_factory() as sess:
            loaded = await SQLServerRepository(sess).get(ServerId("srv-cfg-1"))
            assert loaded.cpu.cores == 2 and loaded.cpu.affinity == "0,1"
            assert loaded.java_args.as_list() == ["-XX:+UseZGC"]
            assert resolve_display_name(loaded) == "Server-srv-cfg-1"
        assert "custom-key=keep" in (s1_dir / "server.properties").read_text()

        # Branch runtime settings save validation (POSIX only)
        if os.name == "posix":
            from app.core.exceptions import InvalidValueError
            from app.core.host_state import ensure_host_state_layout
            from app.modules.server.application.branch_settings import load_branch_runtime_overrides
            from app.modules.versioning.infrastructure.git_branches import GitBranchService
            from app.modules.versioning.infrastructure.git_repository import GitRepositoryService

            layout = ensure_host_state_layout(
                AppSettings(
                    servers_data_dir=str(tmp_path / "br_servers"),
                    host_state_dir=str(tmp_path / "br_host"),
                )
            )
            srv_adv_dir = tmp_path / "br_servers" / "adv"
            srv_adv = await _seed_runtime_server(
                "srv-cfg-adv",
                status=ServerStatus.STOPPED,
                port=25580,
                mode=ServerMode.ADVANCED,
                root_path=srv_adv_dir,
            )
            lf = LockfileV21(
                format=2,
                mc="1.21.1",
                loader=LoaderRef(id="paper", version="1"),
                base_overrides={},
                files=(),
            )
            GitRepositoryService(layout).initialize("srv-cfg-adv", srv_adv_dir, lf)
            GitBranchService(layout).create_branch(
                "srv-cfg-adv", srv_adv_dir, "dev", start_point="main"
            )
            async with database.session_factory() as sess:
                with pytest.raises(InvalidValueError, match="Disallowed JVM flag"):
                    await save_branch_scoped_settings(
                        session=sess,
                        server=srv_adv,
                        branch_name="dev",
                        java_args=["-javaagent:/tmp/evil.jar"],
                        layout=layout,
                    )
                await save_branch_scoped_settings(
                    session=sess,
                    server=srv_adv,
                    branch_name="dev",
                    min_memory_mb=1536,
                    max_memory_mb=3072,
                    cpu_cores=3,
                    layout=layout,
                )
                await sess.commit()
            dev_info = GitBranchService(layout).get_branch("srv-cfg-adv", srv_adv_dir, "dev")
            assert dev_info is not None and dev_info.worktree_path is not None
            assert load_branch_runtime_overrides(dev_info.worktree_path)["cpu_cores"] == 3

    async def test_rename_syncs_server_name_in_simple_and_advanced_modes_and_survives_reconcile(
        self, tmp_path: Path, event_bus: EventBus
    ) -> None:
        from app.modules.server.application.services.filesystem_reconciliation import (
            FilesystemReconciliationService,
        )
        from app.modules.server.application.services.identity_writer import write_server_identity

        data_dir = tmp_path / "servers"
        simple_id = "11111111111111111111111111111111"
        adv_id = "22222222222222222222222222222222"
        simple_dir = data_dir / simple_id
        adv_dir = data_dir / adv_id

        await _seed_runtime_server(
            simple_id,
            status=ServerStatus.STOPPED,
            port=25581,
            mode=ServerMode.SIMPLE,
            root_path=simple_dir,
        )
        (simple_dir / "server.properties").write_text(
            "server-name=Stale Simple Name\nserver-port=25581\nmotd=Old\n",
            encoding="utf-8",
        )

        handler = UpdateServerConfigHandler(event_bus)
        await handler.handle(
            UpdateServerConfigCommand(
                server_id=simple_id,
                name="Fresh Simple Name",
                properties={"server-name": "Echoed Stale Name", "motd": "Updated"},
            )
        )
        async with database.session_factory() as sess:
            loaded_simple = await SQLServerRepository(sess).get(ServerId(simple_id))
            assert loaded_simple.name == "Fresh Simple Name"
        simple_props = (simple_dir / "server.properties").read_text(encoding="utf-8")
        assert "server-name=Fresh Simple Name" in simple_props
        assert "Echoed Stale Name" not in simple_props
        assert "motd=Updated" in simple_props

        await _seed_runtime_server(
            adv_id,
            status=ServerStatus.STOPPED,
            port=25582,
            mode=ServerMode.ADVANCED,
            root_path=adv_dir,
        )
        (adv_dir / "server.properties").write_text(
            "server-name=Stale Advanced Name\nserver-port=25582\n",
            encoding="utf-8",
        )
        (adv_dir / "eula.txt").write_text("eula=true\n", encoding="utf-8")
        (adv_dir / "server.jar").write_bytes(b"PK fake server jar")
        write_server_identity(str(adv_dir), adv_id)

        await handler.handle(
            UpdateServerConfigCommand(
                server_id=adv_id,
                name="Fresh Advanced Name",
                properties={"server-name": "Echoed Stale Advanced Name"},
            )
        )
        adv_props = (adv_dir / "server.properties").read_text(encoding="utf-8")
        assert "server-name=Fresh Advanced Name" in adv_props
        assert "Echoed Stale Advanced Name" not in adv_props

        # Even if on-disk server.properties drifts back to an older name,
        # startup reconciliation preserves SQLite servers.name.
        (adv_dir / "server.properties").write_text(
            "server-name=Drifted Disk Name\nserver-port=25582\n",
            encoding="utf-8",
        )
        async with database.session_factory() as sess:
            repo = SQLServerRepository(sess)
            with patch(
                "app.modules.server.application.services.filesystem_reconciliation.AppSettings",
                return_value=MagicMock(servers_data_dir=str(data_dir)),
            ):
                await FilesystemReconciliationService(repo=repo).reconcile()
            await sess.commit()
            loaded_adv = await repo.get(ServerId(adv_id))
            assert loaded_adv.name == "Fresh Advanced Name"

    async def test_running_start_time_and_grace_period_settings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        yaml_p = tmp_path / "settings.yaml"
        monkeypatch.setattr("app.core.settings_store._SETTINGS_FILE", yaml_p)
        init_settings_store(yaml_p)
        assert _DEFAULTS["post_running_grace_seconds"] == 30.0
        assert get_live_settings().post_running_grace_seconds == 30.0
        assert (
            _coerce("post_running_grace_seconds", 0.5),
            _coerce("post_running_grace_seconds", 450.0),
        ) == (1.0, 300.0)

        srv = await _seed_runtime_server(
            "srv-rst-persisted", status=ServerStatus.STOPPED, port=25575
        )
        srv.start()
        before = time.time()
        srv.mark_running(pid=999, port=25575, start_time=1000.0)
        after = time.time()
        assert srv.runtime.running_start_time is not None
        assert before <= srv.runtime.running_start_time <= after

        async with database.session_factory() as sess:
            await SQLServerRepository(sess).save(srv)
            await sess.commit()
            loaded = await SQLServerRepository(sess).get(ServerId("srv-rst-persisted"))
            assert loaded.runtime.running_start_time == pytest.approx(
                srv.runtime.running_start_time, 0.01
            )

    async def test_verify_process_identity_and_claim_localhost_refusal(
        self, tmp_path: Path
    ) -> None:
        assert verify_process_identity(0).verified is False
        sdir = tmp_path / "srv-id"
        sdir.mkdir()
        mp = MagicMock(
            create_time=MagicMock(return_value=1700000001.0),
            cmdline=MagicMock(return_value=["java", "-jar", "server.jar", "nogui"]),
            cwd=MagicMock(return_value=str(sdir)),
            environ=MagicMock(return_value={"ONX_MANAGED": "1"}),
        )
        with patch("psutil.Process", return_value=mp):
            ok = verify_process_identity(
                1234, expected_create_time=1700000000.0, expected_server_dir=sdir
            )
            assert ok.verified is True
            bad = verify_process_identity(
                1234,
                expected_create_time=1700000000.0 + 500.0,
                create_time_tolerance_seconds=5.0,
            )
            assert bad.reason == "create_time_mismatch"
            mp.cmdline.return_value = ["cmd.exe", "/c", "run.bat"]
            wrap = verify_process_identity(
                1234,
                expected_create_time=1700000000.0,
                expected_server_dir=sdir,
                allow_wrapper_shell=True,
            )
            assert wrap.verified is True

        # claim_localhost refuses to kill non-ONX process holding game port
        srv = await _seed_runtime_server("srv-claim", status=ServerStatus.STOPPED, port=25565)
        repo = MagicMock(get=AsyncMock(return_value=srv), list=AsyncMock(return_value=[]))
        mgr = RuntimeOwnershipManager(repo)
        with (
            patch(
                "app.modules.server.application.runtime_ownership._find_all_tmux_sessions",
                return_value=[],
            ),
            patch(
                "app.modules.server.application.runtime_ownership._find_all_java_pids",
                return_value=[],
            ),
            patch(
                "app.modules.server.application.runtime_ownership._port_is_listening",
                return_value=True,
            ),
            patch(
                "app.modules.server.application.runtime_ownership._pid_for_port",
                return_value=8888,
            ),
            patch(
                "app.modules.server.application.runtime_ownership.verify_process_identity",
                return_value=ProcessIdentityCheck(verified=False, reason="cmdline_mismatch"),
            ),
            patch(
                "app.modules.server.application.runtime_ownership._try_kill_process"
            ) as mock_kill,
        ):
            out = await mgr.claim_localhost("srv-claim")
        mock_kill.assert_not_called()
        assert out.success is False and any("not an ONX-managed" in w for w in out.warnings)


# ── Provisioning, Installer Runner, Telemetry, JAR Service & LoaderRef ───────


class TestProvisioningAndJarResolution:
    async def test_forge_provisioner_success_and_failure_preservation(self) -> None:
        srv = Server.create(
            server_id=ServerId("forge-ok"),
            name="Forge",
            server_type=ServerType.FORGE,
            minecraft_version=MinecraftVersion.parse("1.20.1"),
            memory=MemoryAllocation(1024, 2048),
            java_args=JavaArguments(),
            properties=ServerProperties(port=PortNumber(25565)),
            deployment=ServerDeployment(
                location_type=LocationType.DOCKER, root_path="/data/forge-ok", working_directory="."
            ),
        )
        srv.collect_events()
        srv.begin_provisioning()

        async def _run_ok(
            cmd: str, *, timeout: float, cwd: str | None = None
        ) -> AsyncGenerator[Any, None]:
            _ = (cmd, timeout, cwd)
            yield ProgressLine(stage="success", percent=100, message="done", raw_line="")
            yield InstallerResult(exit_code=0, output="ok")

        fs = MagicMock(
            exists=MagicMock(return_value=True),
            write_text=MagicMock(),
            delete_dir=MagicMock(),
            write_binary_atomic=MagicMock(),
            delete=MagicMock(),
        )
        with (
            patch(
                "app.modules.server.application.services.installer_provisioner._load_server",
                AsyncMock(return_value=srv),
            ),
            patch(
                "app.modules.server.application.services.installer_provisioner._save_server",
                AsyncMock(),
            ),
            patch(
                "app.modules.server.application.services.forge_provisioner.resolve_forge_build",
                AsyncMock(return_value="1.20.1-47.4.23"),
            ),
            patch(
                "app.modules.server.application.services.installer_provisioner."
                "download_installer_jar",
                AsyncMock(return_value="/data/forge-ok/forge-installer.jar"),
            ),
            patch(
                "app.modules.server.application.services.installer_provisioner.shutil.disk_usage",
                return_value=SimpleNamespace(free=64 * 1024**3),
            ),
        ):
            prov = ForgeProvisioner(
                runner=cast(InstallerRunner, SimpleNamespace(run=_run_ok)), fs=fs
            )
            await prov.provision("forge-ok", "1.20.1")
        assert srv.status == ServerStatus.CREATED and srv.launch_config is not None
        assert "run.sh" in {Path(c.args[0]).name for c in fs.delete.call_args_list}

        # Failure classification: fatal vs transient
        class _DummyProv(InstallerProvisioner):
            provider_name = "Dummy"

            async def _resolve_build(self, mc: str) -> str:
                return mc

            def _installer_url(self, fv: str) -> str:
                return fv

            def _installer_filename(self) -> str:
                return "i.jar"

            def _installer_args(self) -> str:
                return ""

            def _unix_args_relpath(self, _mc: str, _fv: str) -> str:
                return ""

        dp = _DummyProv()
        assert (
            dp._classify_failure(
                InsufficientDiskError(server_id="s", free_mb=1, required_mb=9)
            ).classification
            == FailureClass.FATAL
        )
        assert (
            dp._classify_failure(BuildResolutionError(server_id="s", detail="0")).classification
            == FailureClass.FATAL
        )
        for tr_exc in (
            MetadataFetchError(server_id="s", detail="t"),
            InstallerDownloadError(server_id="s", detail="502", url="u"),
            aiohttp.ClientError("e"),
            DownloadError("u", 503, "err"),
            DownloadTimeoutError("u", 10),
        ):
            assert dp._classify_failure(tr_exc).classification == FailureClass.TRANSIENT

    async def test_installer_failure_surfaces_bounded_output_tail(self, tmp_path: Path) -> None:
        import threading

        from app.modules.server.application.services.installer_provisioner import (
            _bounded_output_tail,
        )
        from app.modules.server.domain.runtime_exceptions import InstallerExecutionError

        srv = Server.create(
            server_id=ServerId("forge-fail"),
            name="ForgeFail",
            server_type=ServerType.FORGE,
            minecraft_version=MinecraftVersion.parse("1.20.1"),
            memory=MemoryAllocation(1024, 2048),
            java_args=JavaArguments(),
            properties=ServerProperties(port=PortNumber(25565)),
            deployment=ServerDeployment(
                location_type=LocationType.DOCKER,
                root_path="/data/forge-fail",
                working_directory=".",
            ),
        )
        srv.collect_events()
        srv.begin_provisioning()
        srv_dir = tmp_path / "forge-fail"
        srv_dir.mkdir()

        noisy_output = "\x1b[31m" + "\n".join(f"installer line {i}" for i in range(80))
        noisy_output += "\nfatal boom: missing library"

        async def _run_fail(
            cmd: str, *, timeout: float, cwd: str | None = None
        ) -> AsyncGenerator[Any, None]:
            _ = (cmd, timeout, cwd)
            yield InstallerResult(exit_code=7, output=noisy_output)

        fs = MagicMock(
            exists=MagicMock(return_value=True),
            write_text=MagicMock(),
            delete_dir=MagicMock(),
            write_binary_atomic=MagicMock(),
            delete=MagicMock(),
        )
        prov = ForgeProvisioner(
            runner=cast(InstallerRunner, SimpleNamespace(run=_run_fail)), fs=fs
        )
        tracker = MagicMock()
        tracker.start_step = AsyncMock()
        tracker.complete_step = AsyncMock()
        tracker.update_installer_progress = AsyncMock()

        main_ident = threading.get_ident()
        idents: dict[str, int] = {}

        def _disk_recorder(_server_id: str, _server_dir: str) -> None:
            idents["disk"] = threading.get_ident()

        def _cleanup_recorder(_server_dir: str, _rel: str) -> None:
            idents["cleanup"] = threading.get_ident()

        prov._check_disk_space = _disk_recorder  # type: ignore[method-assign]
        prov._cleanup_stale_loader_dirs = _cleanup_recorder  # type: ignore[method-assign]

        with (
            patch.object(prov, "_init_tracker", AsyncMock(return_value=tracker)),
            patch(
                "app.modules.server.application.services.forge_provisioner.resolve_forge_build",
                AsyncMock(return_value="1.20.1-47.4.23"),
            ),
            patch(
                "app.modules.server.application.services.installer_provisioner."
                "download_installer_jar",
                AsyncMock(return_value=str(srv_dir / "forge-installer.jar")),
            ),
            pytest.raises(InstallerExecutionError) as exc_info,
        ):
            await prov._install(ServerId("forge-fail"), srv, "1.20.1", str(srv_dir))

        exc = exc_info.value
        assert exc.exit_code == 7
        assert "fatal boom" in str(exc)
        tail = exc.diagnostics.get("output_tail", "")
        assert tail == _bounded_output_tail(noisy_output)
        assert "fatal boom" in tail
        assert "\x1b" not in tail
        assert len(tail) <= 2000
        assert tail.count("\n") < 40
        assert idents["disk"] != main_ident
        assert idents["cleanup"] != main_ident

    async def test_installer_exit_zero_with_stderr_warnings_succeeds(self) -> None:
        srv = Server.create(
            server_id=ServerId("forge-warn"),
            name="ForgeWarn",
            server_type=ServerType.FORGE,
            minecraft_version=MinecraftVersion.parse("1.20.1"),
            memory=MemoryAllocation(1024, 2048),
            java_args=JavaArguments(),
            properties=ServerProperties(port=PortNumber(25565)),
            deployment=ServerDeployment(
                location_type=LocationType.DOCKER,
                root_path="/data/forge-warn",
                working_directory=".",
            ),
        )
        srv.collect_events()
        srv.begin_provisioning()

        async def _run_warn(
            cmd: str, *, timeout: float, cwd: str | None = None
        ) -> AsyncGenerator[Any, None]:
            _ = (cmd, timeout, cwd)
            yield InstallerResult(
                exit_code=0,
                output="WARNING: remapping refmap is deprecated\nINFO: done",
            )

        fs = MagicMock(
            exists=MagicMock(return_value=True),
            write_text=MagicMock(),
            delete_dir=MagicMock(),
            write_binary_atomic=MagicMock(),
            delete=MagicMock(),
        )
        with (
            patch(
                "app.modules.server.application.services.installer_provisioner._load_server",
                AsyncMock(return_value=srv),
            ),
            patch(
                "app.modules.server.application.services.installer_provisioner._save_server",
                AsyncMock(),
            ),
            patch(
                "app.modules.server.application.services.forge_provisioner.resolve_forge_build",
                AsyncMock(return_value="1.20.1-47.4.23"),
            ),
            patch(
                "app.modules.server.application.services.installer_provisioner."
                "download_installer_jar",
                AsyncMock(return_value="/data/forge-warn/forge-installer.jar"),
            ),
            patch(
                "app.modules.server.application.services.installer_provisioner.shutil.disk_usage",
                return_value=SimpleNamespace(free=64 * 1024**3),
            ),
        ):
            prov = ForgeProvisioner(
                runner=cast(InstallerRunner, SimpleNamespace(run=_run_warn)), fs=fs
            )
            await prov.provision("forge-warn", "1.20.1")
        assert srv.status == ServerStatus.CREATED

    async def test_subprocess_installer_runner_capture_timeout_and_cancel(self) -> None:
        runner = SubprocessInstallerRunner()

        async def _collect(cmd: str, timeout: float) -> InstallerResult:
            out = None
            async for item in runner.run(cmd, timeout=timeout):
                if isinstance(item, InstallerResult):
                    out = item
            assert out is not None
            return out

        ok_res = await _collect(f'"{sys.executable}" -c "print(\'hello\')"', timeout=5.0)
        assert ok_res.exit_code == 0 and "hello" in ok_res.output

        bad_res = await _collect(f'"{sys.executable}" -c "import sys; sys.exit(3)"', timeout=5.0)
        assert bad_res.exit_code == 3

        # Timeout & cancel call platform_kill_process_tree_async instead of direct os.killpg
        async def _hang() -> None:
            await asyncio.sleep(10)

        mock_proc = AsyncMock(pid=12345, returncode=-9, wait=_hang)
        mock_proc.stdout = AsyncMock()
        mock_proc.stdout.__aiter__ = lambda _s: _s
        mock_proc.stdout.__anext__ = AsyncMock(side_effect=_hang)
        with (
            patch("asyncio.create_subprocess_shell", return_value=mock_proc),
            patch(
                "app.modules.server.infrastructure.installer.platform_kill_process_tree_async",
                new_callable=AsyncMock,
            ) as mock_kt,
            patch("os.killpg", create=True) as mock_kp,
        ):
            t_res = await _collect("dummy", timeout=0.01)
            assert t_res.timed_out is True
            mock_kt.assert_awaited_once_with(12345, proc=mock_proc)
            mock_kp.assert_not_called()

    async def test_download_telemetry_and_streaming_atomic_rename(self, tmp_path: Path) -> None:
        ProvisioningTelemetryStore.clear_all()
        chunk = b"PK\x03\x04" + b"a" * 1024

        class _Stream:
            def __init__(self) -> None:
                self._c = [chunk, chunk]

            async def read(self, _n: int) -> bytes:
                return self._c.pop(0) if self._c else b""

        resp = MagicMock()
        resp.__aenter__.return_value = resp
        resp.status = 200
        resp.content_length = len(chunk) * 2
        resp.headers = {"Content-Length": str(len(chunk) * 2)}
        resp.content = _Stream()
        calls: list[tuple[Any, ...]] = []
        clock = iter([10.0, 10.3, 10.6, 10.9])
        dest = tmp_path / "srv.jar"
        with (
            patch("aiohttp.ClientSession.get", return_value=resp),
            patch(
                "app.modules.server.application.services.jar_service.time.monotonic",
                side_effect=lambda: next(clock, 11.0),
            ),
        ):
            await _do_download(
                "https://example.com/s.jar",
                dest=str(dest),
                on_progress=lambda *a: calls.append(a),
                display_filename="srv.jar",
            )
        assert dest.exists() and calls[-1][4] == 0.0
        ProvisioningTelemetryStore.clear_all()

    async def test_jar_service_version_boundaries_mirrors_retries_and_loader_ref(
        self, tmp_path: Path
    ) -> None:
        clear_metadata_cache()
        # NeoForge & Forge strict boundaries
        nf_xml = (
            "<metadata><versioning><versions>"
            "<version>21.1.248</version><version>21.11.48</version>"
            "<version>26.1.0.0-alpha.1+snapshot-1</version><version>26.1.2.10</version>"
            "</versions></versioning></metadata>"
        )
        nf = _parse_neoforge_metadata(nf_xml, is_forge_artifact=False)
        assert await resolve_neoforge_build("1.21", entries=nf) is None
        assert await resolve_neoforge_build("26.1", entries=nf) == "26.1.2.10"

        fg_entries = _parse_forge_metadata(
            "<metadata><versioning><versions>"
            "<version>1.21-51.0.33</version><version>1.21.1-52.0.28</version>"
            "</versions></versioning></metadata>"
        )
        assert await resolve_forge_build("1.21", entries=fg_entries) == "1.21-51.0.33"
        assert await resolve_forge_build("1.21.1", entries=fg_entries) == "1.21.1-52.0.28"
        assert (
            resolve_forge_promotion("1.21.1", {"promos": {"1.21.1-recommended": "52.0.28"}})
            == "1.21.1-52.0.28"
        )

        # Fabric mirror fallback + compact launcher JAR acceptance
        def _fab_get(url: str, **_kw: object) -> MagicMock:
            if url.startswith("https://meta.fabricmc.net"):
                raise TimeoutError("connect")
            r = MagicMock(status=200)
            r.__aenter__ = AsyncMock(return_value=r)
            r.__aexit__ = AsyncMock(return_value=None)
            r.json = AsyncMock(
                return_value=(
                    [{"version": "1.21.1", "stable": True}]
                    if "game" in url
                    else [{"loader": {"version": "0.20.1", "stable": True}}]
                )
            )
            return r

        with patch("aiohttp.ClientSession.get", side_effect=_fab_get):
            assert await fetch_fabric_versions() == ["1.21.1"]
            assert "meta2.fabricmc.net" in get_fabric_meta_bases()[0]
            assert "0.20.1/1.0.1/server/jar" in await _resolve_fabric_url("1.21.1")

        # HTTP error on Forge XML recovers quickly with patched sleep & raises on bad versions
        with (
            patch("asyncio.sleep", AsyncMock()),
            patch("aiohttp.ClientSession.get", side_effect=aiohttp.ClientError("err")),
        ):
            assert await fetch_forge_versions() == []

        dep = ServerDeployment(
            location_type=LocationType.DOCKER,
            root_path=str(tmp_path),
            working_directory=".",
            startup_jar="server.jar",
        )
        with pytest.raises(UnsupportedForgeVersionError):
            await download_server_jar(
                server_id="s-fg", server_type="forge", minecraft_version="1.16.5", deployment=dep
            )
        with (
            patch(
                "app.modules.server.application.services.jar_service._resolve_download_url_async",
                AsyncMock(return_value="https://example.com/corrupt.jar"),
            ),
            patch(
                "app.modules.server.application.services.jar_service._do_download",
                AsyncMock(return_value=b"not a jar"),
            ),
            pytest.raises(CorruptedDownloadError),
        ):
            await download_server_jar(
                server_id="s-bad", server_type="vanilla", minecraft_version="1.20.4", deployment=dep
            )

        # derive_loader_ref_from_parts across loaders
        assert derive_loader_ref_from_parts(ServerType.VANILLA, "1.21.1") == LoaderRef(
            id="vanilla", version="1.21.1"
        )
        assert derive_loader_ref_from_parts(
            ServerType.PAPER, "1.21.1", startup_jar="paper-1.21.1-130.jar"
        ) == LoaderRef(id="paper", version="130")
        assert derive_loader_ref_from_parts(
            ServerType.FABRIC,
            "1.21.1",
            startup_jar="fabric-server-mc.1.21.1-loader.0.16.9.jar",
        ) == LoaderRef(id="fabric", version="0.16.9")


class TestListServersPublicAddress:
    async def test_public_address_joins_active_java_tcp_target_for_active_branch(
        self, tmp_path: Path
    ) -> None:
        from app.modules.server.application.queries.list_servers import (
            ListServersHandler,
            ListServersQuery,
        )
        from app.modules.versioning.infrastructure.models import ServerBranchModel

        async def _add_exposure(
            session: object,
            *,
            exp_id: str,
            server_id: str,
            branch_name: str,
            targets: list[tuple[str, str, str, str]],
        ) -> None:
            session.add(  # type: ignore[attr-defined]
                ServerExposureModel(
                    id=exp_id,
                    server_id=server_id,
                    branch_name=branch_name,
                    method="playit",
                    desired_state="ENABLED",
                    aggregate_status="ACTIVE",
                )
            )
            await session.flush()  # type: ignore[attr-defined]
            for idx, (service_type, protocol, status, address) in enumerate(targets):
                session.add(  # type: ignore[attr-defined]
                    ServerExposureTargetModel(
                        id=f"{exp_id}-t{idx}",
                        exposure_id=exp_id,
                        service_type=service_type,
                        protocol=protocol,
                        local_port=25565,
                        public_address=address,
                        status=status,
                    )
                )

        await seed_server("srv-addr-simple", "SimpleAddr", tmp_path / "simple")
        await seed_server(
            "srv-addr-adv", "AdvAddr", tmp_path / "adv", mode="advanced"
        )
        await seed_server("srv-addr-none", "NoAddr", tmp_path / "none")

        async with database.session_factory() as session:
            session.add(
                ServerBranchModel(
                    id="br-addr-adv",
                    server_id="srv-addr-adv",
                    name="exp",
                    runtime_status="running",
                )
            )
            await session.flush()
            await _add_exposure(
                session,
                exp_id="exp-simple-main",
                server_id="srv-addr-simple",
                branch_name="main",
                targets=[
                    ("java", "tcp", "ACTIVE", "simple-main.example:25565"),
                    ("bedrock", "udp", "ACTIVE", "bedrock.example:19132"),
                    ("java", "udp", "ACTIVE", "java-udp.example:25565"),
                    ("voice", "udp", "STARTING", "starting.example:25565"),
                ],
            )
            await _add_exposure(
                session,
                exp_id="exp-simple-test",
                server_id="srv-addr-simple",
                branch_name="test",
                targets=[("java", "tcp", "ACTIVE", "simple-test.example:25565")],
            )
            await _add_exposure(
                session,
                exp_id="exp-adv-main",
                server_id="srv-addr-adv",
                branch_name="main",
                targets=[("java", "tcp", "ACTIVE", "adv-main.example:25565")],
            )
            await _add_exposure(
                session,
                exp_id="exp-adv-exp",
                server_id="srv-addr-adv",
                branch_name="exp",
                targets=[("java", "tcp", "ACTIVE", "adv-exp.example:25565")],
            )
            await session.commit()

        models = await ListServersHandler().handle(ListServersQuery())
        by_id = {m.server_id: m for m in models}

        # Simple mode always resolves against main, and only the ACTIVE
        # java/tcp target qualifies (bedrock/udp/starting rows are ignored).
        assert by_id["srv-addr-simple"].public_address == "simple-main.example:25565"
        # Advanced mode resolves against the running non-main branch, not main.
        assert by_id["srv-addr-adv"].active_branch == "exp"
        assert by_id["srv-addr-adv"].public_address == "adv-exp.example:25565"
        assert by_id["srv-addr-none"].public_address is None


# --- Expired effect lease recovery (temporary DB, simulated Docker inspect) ---


class TestExpiredEffectLeaseRecovery:
    def _layout(self, tmp_path: Path):
        from app.core.config import AppSettings
        from app.core.host_state import ensure_host_state_layout

        return ensure_host_state_layout(
            AppSettings(
                host_state_dir=str(tmp_path / "host-state"),
                servers_data_dir=str(tmp_path / "servers"),
            )
        )

    def _provider(self, states_by_cid: dict[str, dict[str, Any]]) -> Any:
        from app.modules.server.infrastructure.providers.docker import DockerProvider

        provider = DockerProvider()

        async def _fake(*args: object, **_kwargs: object) -> tuple[int, str]:
            target = str(args[-1]) if args else ""
            state = states_by_cid.get(target)
            if state is None:
                return (1, "daemon unavailable")
            sid = state.pop("_sid")
            labels = {"com.onx-manager.server_id": sid}
            return (0, f"{target}|{json.dumps(labels)}|{json.dumps(state)}")

        provider._docker_command = _fake  # type: ignore[method-assign]
        return provider

    async def _seed(
        self,
        tmp_path: Path,
        sid: str,
        *,
        age_seconds: int = 60,
        status: str = "starting",
    ) -> tuple[str, str]:
        import hashlib

        from app.modules.server.infrastructure.models import ServerModel

        cid = hashlib.sha256(sid.encode()).hexdigest()
        owner = f"effect:{sid}-tok"
        expiry = (datetime.now(UTC) - timedelta(seconds=age_seconds)).isoformat()
        mgr = ServerLifecycleLeaseManager(database.session_factory)
        async with database.session_factory() as sess:
            await mgr._ensure_table(sess)
            now = datetime.now(UTC)
            sess.add(
                ServerModel(
                    id=sid,
                    name=f"Server-{sid}",
                    server_type="paper",
                    minecraft_version="1.21.1",
                    port=25565,
                    status=status,
                    provider="docker",
                    external_id=cid,
                    location_type="docker",
                    root_path=str(tmp_path / "servers" / sid),
                    created_at=now,
                    updated_at=now,
                )
            )
            await sess.execute(
                text(
                    "INSERT OR REPLACE INTO server_lifecycle_leases "
                    "(server_id, holder, owner_token, acquired_at, expires_at, updated_at) "
                    "VALUES (:sid, 'dead-holder', :owner, :p, :exp, :p)"
                ),
                {"sid": sid, "owner": owner, "p": expiry, "exp": expiry},
            )
            await sess.commit()
        return cid, owner

    async def _lease_owner(self, sid: str) -> str | None:
        async with database.session_factory() as sess:
            row = (
                await sess.execute(
                    text("SELECT owner_token FROM server_lifecycle_leases WHERE server_id = :sid"),
                    {"sid": sid},
                )
            ).fetchone()
            return str(row[0]) if row else None

    async def _db_status(self, sid: str) -> tuple[str | None, str | None, Any]:
        from app.modules.server.infrastructure.models import ServerModel

        async with database.session_factory() as sess:
            row = await sess.get(ServerModel, sid)
            assert row is not None
            return row.status, row.external_id, row.deployment_start_time

    @staticmethod
    def _running_state(sid: str) -> dict[str, Any]:
        return {
            "_sid": sid,
            "Status": "running",
            "Running": True,
            "Paused": False,
            "Restarting": False,
            "StartedAt": "2026-01-01T00:00:00Z",
        }

    @staticmethod
    def _exited_state(sid: str) -> dict[str, Any]:
        return {
            "_sid": sid,
            "Status": "exited",
            "Running": False,
            "Paused": False,
            "Restarting": False,
            "ExitCode": 0,
            "OOMKilled": False,
            "StartedAt": "2026-01-01T00:00:00Z",
        }

    async def test_startup_sweep_syncs_running_and_exited(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout = self._layout(tmp_path)
        monkeypatch.setattr(
            "app.core.host_state.resolve_host_state_layout", lambda *_a, **_k: layout
        )
        cid_run, _ = await self._seed(tmp_path, "srv-fx-run")
        cid_exit, _ = await self._seed(tmp_path, "srv-fx-exit")
        provider = self._provider(
            {
                cid_run: self._running_state("srv-fx-run"),
                cid_exit: self._exited_state("srv-fx-exit"),
            }
        )
        monkeypatch.setattr(provider_factory, "get", lambda _name: provider)

        mgr = ServerLifecycleLeaseManager(database.session_factory)
        await mgr.reconcile_expired_effect_leases()

        assert await self._lease_owner("srv-fx-run") is None
        assert await self._lease_owner("srv-fx-exit") is None
        status, external_id, started = await self._db_status("srv-fx-run")
        assert status == "running" and external_id == cid_run
        assert started == int(datetime(2026, 1, 1, tzinfo=UTC).timestamp())
        status, external_id, started = await self._db_status("srv-fx-exit")
        assert status == "stopped" and not external_id and started is None

    async def test_per_server_retry_reconciles_and_allows_acquire(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout = self._layout(tmp_path)
        monkeypatch.setattr(
            "app.core.host_state.resolve_host_state_layout", lambda *_a, **_k: layout
        )
        cid, _owner = await self._seed(tmp_path, "srv-fx-retry")
        provider = self._provider({cid: self._running_state("srv-fx-retry")})
        monkeypatch.setattr(provider_factory, "get", lambda _name: provider)

        mgr = ServerLifecycleLeaseManager(database.session_factory)
        assert await mgr.reconcile_expired_effect_lease("srv-fx-retry") is True
        assert await self._lease_owner("srv-fx-retry") is None
        status, _, _ = await self._db_status("srv-fx-retry")
        assert status == "running"

        token = await mgr.try_acquire("srv-fx-retry", holder="next", ttl_seconds=60.0)
        assert token is not None
        await mgr.release(token)

    async def test_recent_live_task_fence_and_unresolved_journal_refuse(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.server.application import lifecycle_lock as lease_mod
        from app.modules.versioning.infrastructure.refresh_journal import (
            RefreshJournalRepository,
        )

        layout = self._layout(tmp_path)
        monkeypatch.setattr(
            "app.core.host_state.resolve_host_state_layout", lambda *_a, **_k: layout
        )
        mgr = ServerLifecycleLeaseManager(database.session_factory)

        # Recent expiry (younger than 10s) is refused.
        cid_recent, owner_recent = await self._seed(
            tmp_path, "srv-fx-recent", age_seconds=5
        )
        provider = self._provider({cid_recent: self._running_state("srv-fx-recent")})
        monkeypatch.setattr(provider_factory, "get", lambda _name: provider)
        assert await mgr.reconcile_expired_effect_lease("srv-fx-recent") is False
        assert await self._lease_owner("srv-fx-recent") == owner_recent

        # A live in-process task owning the token is refused.
        cid_live, owner_live = await self._seed(tmp_path, "srv-fx-live")
        task = asyncio.create_task(asyncio.sleep(60))
        lease_mod._effect_tasks[owner_live] = task
        try:
            provider2 = self._provider({cid_live: self._running_state("srv-fx-live")})
            monkeypatch.setattr(provider_factory, "get", lambda _name: provider2)
            assert await mgr.reconcile_expired_effect_lease("srv-fx-live") is False
        finally:
            lease_mod._effect_tasks.pop(owner_live, None)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        assert await self._lease_owner("srv-fx-live") == owner_live

        # A recovery fence file is refused.
        cid_fence, owner_fence = await self._seed(tmp_path, "srv-fx-fence")
        fence_dir = layout.journal / "srv-fx-fence"
        fence_dir.mkdir(parents=True, exist_ok=True)
        (fence_dir / "recovery-required.json").write_text("{}", encoding="utf-8")
        provider3 = self._provider({cid_fence: self._running_state("srv-fx-fence")})
        monkeypatch.setattr(provider_factory, "get", lambda _name: provider3)
        assert await mgr.reconcile_expired_effect_lease("srv-fx-fence") is False
        assert await self._lease_owner("srv-fx-fence") == owner_fence

        # An unresolved refresh journal is refused.
        cid_journal, owner_journal = await self._seed(tmp_path, "srv-fx-journal")
        repo = RefreshJournalRepository(layout, session_factory=database.session_factory)
        try:
            repo.create_sync(
                server_id="srv-fx-journal",
                fencing_token=1,
                phase="QUIESCED",
                live_path=tmp_path / "servers" / "srv-fx-journal",
                staging_path=tmp_path / "servers" / "srv-fx-journal.staging",
            )
        finally:
            repo.close()
        provider4 = self._provider({cid_journal: self._running_state("srv-fx-journal")})
        monkeypatch.setattr(provider_factory, "get", lambda _name: provider4)
        assert await mgr.reconcile_expired_effect_lease("srv-fx-journal") is False
        assert await self._lease_owner("srv-fx-journal") == owner_journal
        status, _, _ = await self._db_status("srv-fx-journal")
        assert status == "starting"

    async def test_unsettled_and_unknown_docker_states_refuse(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout = self._layout(tmp_path)
        monkeypatch.setattr(
            "app.core.host_state.resolve_host_state_layout", lambda *_a, **_k: layout
        )
        mgr = ServerLifecycleLeaseManager(database.session_factory)
        scenarios: list[tuple[str, dict[str, Any] | None]] = [
            (
                "srv-fx-created",
                {
                    "_sid": "srv-fx-created",
                    "Status": "created",
                    "Running": False,
                    "Paused": False,
                    "Restarting": False,
                    "StartedAt": "2026-01-01T00:00:00Z",
                },
            ),
            (
                "srv-fx-restarting",
                {
                    "_sid": "srv-fx-restarting",
                    "Status": "running",
                    "Running": True,
                    "Paused": False,
                    "Restarting": True,
                    "StartedAt": "2026-01-01T00:00:00Z",
                },
            ),
            ("srv-fx-unknown", None),
        ]
        for sid, state in scenarios:
            cid, owner = await self._seed(tmp_path, sid)
            states = {cid: state} if state is not None else {}
            provider = self._provider(states)
            monkeypatch.setattr(provider_factory, "get", lambda _name, p=provider: p)
            assert await mgr.reconcile_expired_effect_lease(sid) is False
            assert await self._lease_owner(sid) == owner
            status, _, _ = await self._db_status(sid)
            assert status == "starting"


# --- Live-state file modes and custom primary world (POSIX) ---


class _FakeRconProvider:
    def __init__(self, *, fail_reload: bool = False) -> None:
        self.calls: list[str] = []
        self._fail_reload = fail_reload

    async def execute_command(self, _handle: Any, command: str) -> str:
        self.calls.append(command)
        if self._fail_reload and command != "save-all flush":
            raise RuntimeError("rcon reload unavailable")
        return "ok"


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes and flock")
class TestLiveStateModesAndPrimaryWorld:
    def _mode(self, path: Path) -> int:
        return path.stat().st_mode & 0o777

    async def _setup_layout_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.core.host_state import ensure_host_state_layout

        monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
        monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
        ensure_host_state_layout()

    async def test_stopped_running_and_rollback_writes_are_0644(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fastapi import HTTPException

        from app.api.v1.routers.files import write_live_state_content
        from app.api.v1.schemas.files import LiveStateWriteRequest
        from app.modules.server.infrastructure.models import ServerModel

        await self._setup_layout_env(tmp_path, monkeypatch)
        root = tmp_path / "srv-mode-root"
        root.mkdir(parents=True)
        target = root / "whitelist.json"
        target.write_text("[]", encoding="utf-8")
        await seed_server("srv-mode", "Mode Server", root, status="STOPPED")

        stopped = LiveStateWriteRequest(path="whitelist.json", content='["stopped"]')
        await write_live_state_content("srv-mode", stopped, {}, {})
        assert target.read_text(encoding="utf-8") == '["stopped"]'
        assert self._mode(target) == 0o644

        async with database.session_factory() as sess:
            row = await sess.get(ServerModel, "srv-mode")
            assert row is not None
            row.status = "RUNNING"
            await sess.commit()

        fake = _FakeRconProvider()
        monkeypatch.setattr(provider_factory, "get", lambda _name: fake)
        running = LiveStateWriteRequest(path="whitelist.json", content='["running"]')
        await write_live_state_content("srv-mode", running, {}, {})
        assert target.read_text(encoding="utf-8") == '["running"]'
        assert self._mode(target) == 0o644
        assert "save-all flush" in fake.calls

        failing = _FakeRconProvider(fail_reload=True)
        monkeypatch.setattr(provider_factory, "get", lambda _name: failing)
        rollback = LiveStateWriteRequest(path="whitelist.json", content='["broken"]')
        with pytest.raises(HTTPException) as exc_info:
            await write_live_state_content("srv-mode", rollback, {}, {})
        assert exc_info.value.status_code == 409
        assert target.read_text(encoding="utf-8") == '["running"]'
        assert self._mode(target) == 0o644

    async def test_custom_primary_world_session_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import fcntl

        from fastapi import HTTPException

        from app.api.v1.routers.files import write_live_state_content
        from app.api.v1.schemas.files import LiveStateWriteRequest
        from app.modules.server.infrastructure.models import ServerModel

        await self._setup_layout_env(tmp_path, monkeypatch)
        root = tmp_path / "srv-world-root"
        (root / "world").mkdir(parents=True)
        (root / "custom_world").mkdir(parents=True)
        (root / "world" / "session.lock").write_bytes(b"")
        (root / "custom_world" / "session.lock").write_bytes(b"")
        await seed_server("srv-world", "World Server", root, status="STOPPED")
        async with database.session_factory() as sess:
            row = await sess.get(ServerModel, "srv-world")
            assert row is not None
            row.primary_world = "custom_world"
            await sess.commit()

        body = LiveStateWriteRequest(path="whitelist.json", content="[]")
        # A lock on the default world must not block a custom-world server.
        with (root / "world" / "session.lock").open("rb") as held_world:
            fcntl.flock(held_world.fileno(), fcntl.LOCK_EX)
            await write_live_state_content("srv-world", body, {}, {})
        assert (root / "whitelist.json").exists()

        # A lock on the custom primary world blocks the write.
        with (root / "custom_world" / "session.lock").open("rb") as held_custom:
            fcntl.flock(held_custom.fileno(), fcntl.LOCK_EX)
            with pytest.raises(HTTPException) as exc_info:
                await write_live_state_content("srv-world", body, {}, {})
            assert exc_info.value.status_code == 409

    async def test_upload_is_0644(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import io

        from fastapi import UploadFile

        from app.api.v1.routers.files import upload_file

        root = tmp_path / "srv-upload-root"
        root.mkdir(parents=True)
        monkeypatch.setattr(
            "app.api.v1.routers.files._resolve_server_file_path",
            AsyncMock(return_value=(root, root / "up.txt", "up.txt", False, False)),
        )
        upload = UploadFile(filename="up.txt", file=io.BytesIO(b"upload-bytes"))
        resp = await upload_file(
            server_id="srv-upload",
            path="",
            file=upload,
            query_bus=AsyncMock(),
            _current_user={},
        )
        target = root / "up.txt"
        assert resp.size == len(b"upload-bytes")
        assert target.read_bytes() == b"upload-bytes"
        assert self._mode(target) == 0o644
