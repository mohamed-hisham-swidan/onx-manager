"""Hermetic regression tests for plugin/mod listing latency, negative caching, and invalidation."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import time
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.v1.routers.plugins import (
    _BRANCH_ENRICHMENT_TASKS,
    clear_simple_jar_icon_cache,
)
from app.core.config import AppSettings, ConfigFactory
from app.core.host_state import resolve_host_state_layout
from app.core.persistence.db import database
from app.core.security import generate_api_key, hash_api_key
from app.modules.auth.infrastructure.models import ApiKeyModel, RoleModel, UserModel, UserRoleModel
from app.modules.plugin.application.branch_plugins import (
    clear_jar_metadata_cache,
    list_branch_plugins,
)
from app.modules.plugin.application.services.modrinth_enrichment import (
    AddonEnrichmentInput,
    batch_enrich_modrinth_metadata,
    clear_enrichment_cache,
    lookup_cached_modrinth_metadata,
)
from app.modules.plugin.infrastructure.icon_cache import (
    clear_icon_cache,
    fetch_and_cache_remote_icon,
    is_icon_negatively_cached,
)
from app.modules.server.domain.aggregate import Server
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
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import MinecraftVersion, ServerId
from app.modules.versioning.domain.lockfile import (
    EnvServer,
    LoaderRef,
    LockfileFile,
    LockfileV21,
    Origin,
    dump_lockfile,
)
from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas
from app.modules.versioning.infrastructure.git_branches import GitBranchService
from app.modules.versioning.infrastructure.git_repository import (
    LOCKFILE_RELPATH,
    GitRepositoryService,
)
from tests.helpers import build_test_app

_POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix", reason="Advanced plugin tests require POSIX artifact CAS and Git worktrees"
)


def _make_jar(entries: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data.encode("utf-8") if isinstance(data, str) else data)
    return buf.getvalue()


async def _seed_admin_headers() -> dict[str, str]:
    async with database.session_factory() as session:
        role = RoleModel(
            id="role-admin-latency",
            name="admin",
            description="Admin",
            permissions='["admin:full"]',
        )
        session.add(role)
        user = UserModel(
            id="user-admin-latency",
            username="latencyadmin",
            email="latencyadmin@test.local",
            password_hash="not-used",
            display_name="Latency Admin",
            is_active=True,
            all_servers_access=True,
        )
        session.add(user)
        await session.flush()
        session.add(UserRoleModel(user_id=user.id, role_id=role.id))
        raw_key = generate_api_key()
        session.add(
            ApiKeyModel(
                id="key-latency-1",
                user_id=user.id,
                name="test",
                prefix=raw_key[:8],
                key_hash=hash_api_key(raw_key),
                permissions="admin:full",
                is_revoked=False,
            )
        )
        await session.commit()
    return {"Authorization": f"Bearer {raw_key}"}


class _FailingHttpResponse:
    def __init__(self, status: int, url: str) -> None:
        self.status = status
        self.url = url
        self.headers: dict[str, str] = {}

    async def __aenter__(self) -> _FailingHttpResponse:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


class TestNonBlockingEnrichment:
    @_POSIX_ONLY
    @pytest.mark.asyncio
    async def test_advanced_list_plugins_returns_immediately_when_modrinth_is_slow(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clear_jar_metadata_cache()
        clear_enrichment_cache()
        clear_icon_cache()

        host_dir = tmp_path / "host-slow"
        host_dir.mkdir(parents=True, exist_ok=True)
        srv_root = tmp_path / "servers" / "srv-slow-adv"
        srv_root.mkdir(parents=True)

        settings = AppSettings(
            host_state_dir=str(host_dir),
            servers_data_dir=str(tmp_path / "servers"),
        )
        monkeypatch.setattr(ConfigFactory, "global_settings", staticmethod(lambda: settings))

        headers = await _seed_admin_headers()
        server = Server.create(
            server_id=ServerId("srv-slow-adv"),
            name="Slow Modrinth Server",
            server_type=ServerType.FABRIC,
            minecraft_version=MinecraftVersion.parse("1.21.1"),
            memory=MemoryAllocation(1024, 2048),
            java_args=JavaArguments(),
            properties=ServerProperties(port=PortNumber(25565)),
            deployment=ServerDeployment(location_type=LocationType.LOCAL, root_path=str(srv_root)),
            mode=ServerMode.ADVANCED,
        )
        async with database.session_factory() as session:
            await SQLServerRepository(session).save(server)
            await session.commit()

        jar_bytes = _make_jar(
            {
                "fabric.mod.json": json.dumps(
                    {"id": "slowmod", "name": "Slow Mod", "version": "1.0.0"}
                )
            }
        )
        layout = resolve_host_state_layout()
        cas = ArtifactCas(layout.cas)
        sha256 = cas.put_bytes(jar_bytes)
        sha512 = hashlib.sha512(jar_bytes).hexdigest()
        sha1 = hashlib.sha1(jar_bytes).hexdigest()

        lockfile = LockfileV21(
            format=2,
            mc="1.21.1",
            loader=LoaderRef(id="fabric", version="0.16.0"),
            base_overrides={},
            files=(
                LockfileFile(
                    path="mods/slowmod.jar",
                    sha256=sha256,
                    size=len(jar_bytes),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.MODRINTH,
                    sha512=sha512,
                    sha1=sha1,
                ),
            ),
        )
        GitRepositoryService(layout).initialize("srv-slow-adv", srv_root, lockfile)
        br_info = GitBranchService(layout).create_branch("srv-slow-adv", srv_root, "feat-slow")
        (br_info.worktree_path / LOCKFILE_RELPATH).write_bytes(dump_lockfile(lockfile))

        release_event = asyncio.Event()
        enrich_calls = 0

        async def _slow_enrich(_inputs: Any) -> dict[str, Any]:
            nonlocal enrich_calls
            enrich_calls += 1
            await release_event.wait()
            return {}

        app, _, _, _ = build_test_app()
        with patch(
            "app.api.v1.routers.plugins.batch_enrich_modrinth_metadata",
            side_effect=_slow_enrich,
        ):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                t0 = time.perf_counter()
                resp1 = await client.get(
                    "/api/v1/servers/srv-slow-adv/plugins?branch=feat-slow",
                    headers=headers,
                )
                elapsed1 = time.perf_counter() - t0

                assert resp1.status_code == 200
                assert elapsed1 < 1.5
                assert resp1.headers.get("X-ONX-Enrichment-Pending") == "true"
                body1 = resp1.json()
                assert len(body1) == 1
                assert body1[0]["name"] == "Slow Mod"

                # Rapid second request while first bg task is in-flight: single-flight deduplicated
                t1 = time.perf_counter()
                resp2 = await client.get(
                    "/api/v1/servers/srv-slow-adv/plugins?branch=feat-slow",
                    headers=headers,
                )
                elapsed2 = time.perf_counter() - t1
                assert resp2.status_code == 200
                assert elapsed2 < 1.0
                assert resp2.headers.get("X-ONX-Enrichment-Pending") == "true"
                assert enrich_calls == 1

            # Cleanly unblock background task before teardown
            release_event.set()
            bg = _BRANCH_ENRICHMENT_TASKS.get(("srv-slow-adv", "feat-slow"))
            if bg is not None:
                await asyncio.wait_for(bg, timeout=2.0)


class TestNegativeCaching:
    @pytest.mark.asyncio
    async def test_unmatched_modrinth_hashes_and_errors_are_negatively_cached(self) -> None:
        clear_enrichment_cache()

        sha512 = "a" * 128
        sha1 = "b" * 40
        inp = AddonEnrichmentInput(key="unmatched.jar", sha512=sha512, sha1=sha1)

        fake_client = AsyncMock()
        fake_client.lookup_version_files_by_hashes = AsyncMock(return_value={})
        fake_client.get_projects_by_ids = AsyncMock(return_value={})

        res1 = await batch_enrich_modrinth_metadata([inp], modrinth_client=fake_client)
        assert res1 == {}
        assert fake_client.lookup_version_files_by_hashes.await_count == 2  # sha512 + sha1 fallback

        # Subsequent lookup must treat it as negatively cached (not uncached)
        hits, uncached = lookup_cached_modrinth_metadata([inp])
        assert hits == {}
        assert uncached == []

        # Second batch_enrich call must NOT hit Modrinth again
        res2 = await batch_enrich_modrinth_metadata([inp], modrinth_client=fake_client)
        assert res2 == {}
        assert fake_client.lookup_version_files_by_hashes.await_count == 2

        # Missing project_id and network errors are also negatively cached
        clear_enrichment_cache()
        pid_inp = AddonEnrichmentInput(key="missing-proj", project_id="nonexistent-pid")
        failing_client = AsyncMock()
        failing_client.get_projects_by_ids = AsyncMock(side_effect=RuntimeError("Modrinth down"))
        res_err = await batch_enrich_modrinth_metadata([pid_inp], modrinth_client=failing_client)
        assert res_err == {}
        hits_err, uncached_err = lookup_cached_modrinth_metadata([pid_inp])
        assert hits_err == {}
        assert uncached_err == []

    @pytest.mark.asyncio
    async def test_failed_remote_icon_is_negatively_cached(self, tmp_path: Path) -> None:
        clear_icon_cache()
        bad_url = "https://cdn.modrinth.com/data/missing/icon.png"
        fake_session = MagicMock(
            get=MagicMock(return_value=_FailingHttpResponse(404, bad_url))
        )

        first = await fetch_and_cache_remote_icon(
            bad_url,
            cache_keys=[f"url:{bad_url}"],
            session=fake_session,
            cache_dir=tmp_path,
        )
        assert first is None
        assert fake_session.get.call_count == 1
        assert is_icon_negatively_cached(f"url:{bad_url}") is True

        # Second call skips network completely due to negative cache
        second = await fetch_and_cache_remote_icon(
            bad_url,
            cache_keys=[f"url:{bad_url}"],
            session=fake_session,
            cache_dir=tmp_path,
        )
        assert second is None
        assert fake_session.get.call_count == 1


class TestCacheInvalidation:
    @_POSIX_ONLY
    @pytest.mark.asyncio
    async def test_branch_plugin_cache_invalidates_immediately_on_toggle_and_remove(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clear_jar_metadata_cache()
        clear_enrichment_cache()
        clear_icon_cache()

        host_dir = tmp_path / "host-inv"
        host_dir.mkdir(parents=True, exist_ok=True)
        srv_root = tmp_path / "servers" / "srv-inv-adv"
        srv_root.mkdir(parents=True)

        settings = AppSettings(
            host_state_dir=str(host_dir),
            servers_data_dir=str(tmp_path / "servers"),
        )
        monkeypatch.setattr(ConfigFactory, "global_settings", staticmethod(lambda: settings))

        headers = await _seed_admin_headers()
        server = Server.create(
            server_id=ServerId("srv-inv-adv"),
            name="Invalidation Server",
            server_type=ServerType.FABRIC,
            minecraft_version=MinecraftVersion.parse("1.21.1"),
            memory=MemoryAllocation(1024, 2048),
            java_args=JavaArguments(),
            properties=ServerProperties(port=PortNumber(25565)),
            deployment=ServerDeployment(location_type=LocationType.LOCAL, root_path=str(srv_root)),
            mode=ServerMode.ADVANCED,
        )
        async with database.session_factory() as session:
            await SQLServerRepository(session).save(server)
            await session.commit()

        jar_bytes = _make_jar(
            {
                "fabric.mod.json": json.dumps(
                    {"id": "invmod", "name": "Inv Mod", "version": "1.0.0"}
                )
            }
        )
        layout = resolve_host_state_layout()
        cas = ArtifactCas(layout.cas)
        sha256 = cas.put_bytes(jar_bytes)

        lockfile = LockfileV21(
            format=2,
            mc="1.21.1",
            loader=LoaderRef(id="fabric", version="0.16.0"),
            base_overrides={},
            files=(
                LockfileFile(
                    path="mods/invmod.jar",
                    sha256=sha256,
                    size=len(jar_bytes),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.MODRINTH,
                ),
            ),
        )
        GitRepositoryService(layout).initialize("srv-inv-adv", srv_root, lockfile)
        br_info = GitBranchService(layout).create_branch("srv-inv-adv", srv_root, "feat-inv")
        (br_info.worktree_path / LOCKFILE_RELPATH).write_bytes(dump_lockfile(lockfile))

        # Populate branch list cache
        items_before, _ = list_branch_plugins(server, "feat-inv", layout=layout)
        assert len(items_before) == 1
        assert items_before[0]["status"] == "enabled"
        plugin_id = items_before[0]["plugin_id"]

        app, _, _, _ = build_test_app()
        with patch(
            "app.api.v1.routers.plugins.batch_enrich_modrinth_metadata",
            new=AsyncMock(return_value={}),
        ):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                # Toggle disable -> must invalidate cache immediately
                dis = await client.post(
                    f"/api/v1/servers/srv-inv-adv/plugins/{plugin_id}/disable?branch=feat-inv",
                    headers=headers,
                )
                assert dis.status_code == 200

                after_disable = await client.get(
                    "/api/v1/servers/srv-inv-adv/plugins?branch=feat-inv",
                    headers=headers,
                )
                assert after_disable.status_code == 200
                disabled_items = after_disable.json()
                assert len(disabled_items) == 1
                assert disabled_items[0]["status"] == "disabled"
                disabled_id = disabled_items[0]["plugin_id"]

                # Uninstall -> must invalidate cache immediately
                rm = await client.delete(
                    f"/api/v1/servers/srv-inv-adv/plugins/{disabled_id}?branch=feat-inv",
                    headers=headers,
                )
                assert rm.status_code == 204

                after_remove = await client.get(
                    "/api/v1/servers/srv-inv-adv/plugins?branch=feat-inv",
                    headers=headers,
                )
                assert after_remove.status_code == 200
                assert after_remove.json() == []

    @pytest.mark.asyncio
    async def test_simple_mode_skips_reconcile_when_unchanged_and_invalidates_on_disk_change(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clear_simple_jar_icon_cache()
        clear_enrichment_cache()
        clear_icon_cache()

        host_dir = tmp_path / "host-simple-skip"
        srv_root = tmp_path / "servers" / "srv-simple-skip"
        mods_dir = srv_root / "mods"
        mods_dir.mkdir(parents=True)

        settings = AppSettings(
            host_state_dir=str(host_dir),
            servers_data_dir=str(tmp_path / "servers"),
        )
        monkeypatch.setattr(ConfigFactory, "global_settings", staticmethod(lambda: settings))

        headers = await _seed_admin_headers()
        server = Server.create(
            server_id=ServerId("srv-simple-skip"),
            name="Simple Skip Server",
            server_type=ServerType.FABRIC,
            minecraft_version=MinecraftVersion.parse("1.21.1"),
            memory=MemoryAllocation(1024, 2048),
            java_args=JavaArguments(),
            properties=ServerProperties(port=PortNumber(25565)),
            deployment=ServerDeployment(location_type=LocationType.LOCAL, root_path=str(srv_root)),
            mode=ServerMode.SIMPLE,
        )
        async with database.session_factory() as session:
            await SQLServerRepository(session).save(server)
            await session.commit()

        (mods_dir / "mod-a.jar").write_bytes(
            _make_jar(
                {"fabric.mod.json": json.dumps({"id": "moda", "name": "Mod A", "version": "1.0.0"})}
            )
        )

        app, _, _, _ = build_test_app()

        # Spy on ReconcilePluginsHandler._prepare_updates to verify reconcile is skipped on 2nd GET
        from app.modules.plugin.application.commands.reconcile_plugins import (
            ReconcilePluginsHandler,
        )

        orig_prepare = ReconcilePluginsHandler._prepare_updates
        prepare_calls = 0

        def _counting_prepare(self: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal prepare_calls
            prepare_calls += 1
            return orig_prepare(self, *args, **kwargs)

        with (
            patch(
                "app.modules.plugin.application.commands.reconcile_plugins.batch_enrich_modrinth_metadata",
                new=AsyncMock(return_value={}),
            ),
            patch.object(ReconcilePluginsHandler, "_prepare_updates", _counting_prepare),
        ):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                r1 = await client.get("/api/v1/servers/srv-simple-skip/plugins", headers=headers)
                assert r1.status_code == 200
                assert len(r1.json()) == 1
                # Wait briefly for any single-flight background enrichment task from r1 to settle
                await asyncio.sleep(0.05)
                calls_after_r1 = prepare_calls
                assert calls_after_r1 >= 1

                # Second GET with unchanged directory -> skips reconcile completely
                r2 = await client.get("/api/v1/servers/srv-simple-skip/plugins", headers=headers)
                assert r2.status_code == 200
                assert len(r2.json()) == 1
                assert prepare_calls == calls_after_r1

                # Adding a new JAR on disk -> signature changes -> reconciles automatically
                (mods_dir / "mod-b.jar").write_bytes(
                    _make_jar(
                        {
                            "fabric.mod.json": json.dumps(
                                {"id": "modb", "name": "Mod B", "version": "2.0.0"}
                            )
                        }
                    )
                )
                r3 = await client.get("/api/v1/servers/srv-simple-skip/plugins", headers=headers)
                assert r3.status_code == 200
                assert len(r3.json()) == 2
                await asyncio.sleep(0.05)
                calls_after_r3 = prepare_calls
                assert calls_after_r3 > calls_after_r1

                # Explicit Rescan (POST /reconcile) -> always reconciles
                r_rescan = await client.post(
                    "/api/v1/servers/srv-simple-skip/plugins/reconcile",
                    headers=headers,
                )
                assert r_rescan.status_code == 200
                assert prepare_calls == calls_after_r3 + 1
