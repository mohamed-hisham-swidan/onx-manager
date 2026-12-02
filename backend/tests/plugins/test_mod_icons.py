from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import struct
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.host_state import HostStateLayout
from app.core.persistence.db import database
from app.core.security import generate_api_key, hash_api_key
from app.modules.auth.infrastructure.models import ApiKeyModel, RoleModel, UserModel, UserRoleModel
from app.modules.plugin.application.branch_plugins import (
    clear_jar_metadata_cache,
    list_branch_plugins,
)
from app.modules.plugin.application.services.modrinth_enrichment import (
    EnrichedAddonMetadata,
)
from app.modules.plugin.infrastructure.icon_cache import (
    cache_remote_icons_bounded,
    clear_icon_cache,
    fetch_and_cache_remote_icon,
    get_cached_icon_data_url,
)
from app.modules.plugin.infrastructure.jar_metadata_parser import (
    encode_safe_raster_icon_data_url,
    parse_jar_metadata,
)
from app.modules.plugin.infrastructure.models import PluginModel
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
    os.name != "posix",
    reason="CAS / LEC / staging swap requires a POSIX host; Windows is Simple-only",
)


def _make_png(width: int = 16, height: int = 16, extra: bytes = b"") -> bytes:
    header = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    return header + struct.pack(">II", width, height) + b"\x08\x06\x00\x00\x00" + extra


def _make_webp() -> bytes:
    return b"RIFF\x10\x00\x00\x00WEBP" + b"\x00" * 12


def _make_jpeg() -> bytes:
    return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"


def _make_gif() -> bytes:
    return (
        b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff"
        b"!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
    )


def _make_jar(files: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content.encode("utf-8") if isinstance(content, str) else content)
    return buf.getvalue()


async def _seed_admin_headers() -> dict[str, str]:
    async with database.session_factory() as session:
        role = RoleModel(
            id="role-admin-icons",
            name="admin",
            description="Admin",
            permissions='["admin:full"]',
        )
        session.add(role)
        user = UserModel(
            id="user-admin-icons",
            username="iconadmin",
            email="iconadmin@test.local",
            password_hash="not-used",
            display_name="Icon Admin",
            is_active=True,
            all_servers_access=True,
        )
        session.add(user)
        await session.flush()
        session.add(UserRoleModel(user_id=user.id, role_id=role.id))
        raw_key = generate_api_key()
        session.add(
            ApiKeyModel(
                id="key-icons-1",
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


class TestJarIconExtraction:
    def test_encode_safe_raster_magic_and_guards(self) -> None:
        png = _make_png(64, 64)
        data_url = encode_safe_raster_icon_data_url(png)
        assert data_url == f"data:image/png;base64,{base64.b64encode(png).decode('ascii')}"

        assert encode_safe_raster_icon_data_url(_make_webp()).startswith("data:image/webp;base64,")
        assert encode_safe_raster_icon_data_url(_make_jpeg()).startswith("data:image/jpeg;base64,")
        assert encode_safe_raster_icon_data_url(_make_gif()).startswith("data:image/gif;base64,")

        # Reject empty, SVG/XML, oversize, and invalid PNG dimensions
        assert encode_safe_raster_icon_data_url(b"") is None
        svg_bytes = b"<svg xmlns='http://www.w3.org/2000/svg'></svg>"
        assert encode_safe_raster_icon_data_url(svg_bytes) is None
        assert encode_safe_raster_icon_data_url(b"<?xml version='1.0'?><svg/>") is None
        assert encode_safe_raster_icon_data_url(_make_png(0, 16)) is None
        assert encode_safe_raster_icon_data_url(_make_png(16, 1025)) is None
        assert encode_safe_raster_icon_data_url(_make_png(16, 16, extra=b"x" * 131_100)) is None

    def test_fabric_str_and_dict_icon_extraction(self) -> None:
        png_16 = _make_png(16, 16)
        png_64 = _make_png(64, 64)
        png_256 = _make_png(256, 256)

        jar_str = _make_jar(
            {
                "fabric.mod.json": json.dumps(
                    {
                        "id": "fabstr",
                        "name": "FabStr",
                        "version": "1.0.0",
                        "icon": "./assets/fabstr/icon.png",
                    }
                ),
                "Assets/FabStr/Icon.png": png_64,
            }
        )
        meta_str = parse_jar_metadata(jar_str)
        assert meta_str.icon_data_url == encode_safe_raster_icon_data_url(png_64)

        jar_dict = _make_jar(
            {
                "fabric.mod.json": json.dumps(
                    {
                        "id": "fabdict",
                        "name": "FabDict",
                        "version": "1.0.0",
                        "icon": {
                            "16": "/assets/fabdict/16.png",
                            "64": "assets/fabdict/64.png",
                            "256": "assets/fabdict/256.png",
                        },
                    }
                ),
                "assets/fabdict/16.png": png_16,
                "assets/fabdict/64.png": png_64,
                "assets/fabdict/256.png": png_256,
            }
        )
        meta_dict = parse_jar_metadata(jar_dict)
        assert meta_dict.icon_data_url == encode_safe_raster_icon_data_url(png_64)

        # If all sizes > 128, pick smallest integer key
        jar_large_only = _make_jar(
            {
                "fabric.mod.json": json.dumps(
                    {
                        "id": "fablarge",
                        "version": "1.0.0",
                        "icon": {"512": "assets/512.png", "256": "assets/256.png"},
                    }
                ),
                "assets/256.png": png_256,
                "assets/512.png": _make_png(512, 512),
            }
        )
        expected_256 = encode_safe_raster_icon_data_url(png_256)
        assert parse_jar_metadata(jar_large_only).icon_data_url == expected_256

    def test_quilt_forge_and_neoforge_icon_extraction(self) -> None:
        png = _make_png(32, 32)
        expected = encode_safe_raster_icon_data_url(png)

        quilt_jar = _make_jar(
            {
                "quilt.mod.json": json.dumps(
                    {
                        "schema_version": 1,
                        "quilt_loader": {
                            "id": "quiltmod",
                            "version": "1.0.0",
                            "metadata": {"name": "QuiltMod", "icon": "assets/quiltmod/icon.png"},
                        },
                    }
                ),
                "assets/quiltmod/icon.png": png,
            }
        )
        assert parse_jar_metadata(quilt_jar).icon_data_url == expected

        forge_jar = _make_jar(
            {
                "META-INF/mods.toml": (
                    'modLoader="javafml"\nlogoFile="logo.png"\n'
                    '[[mods]]\nmodId="forgemod"\nversion="1.0.0"\n'
                ),
                "logo.png": png,
            }
        )
        assert parse_jar_metadata(forge_jar).icon_data_url == expected

        neo_jar = _make_jar(
            {
                "META-INF/neoforge.mods.toml": (
                    'modLoader="javafml"\n'
                    '[[mods]]\nmodId="neomod"\nversion="1.0.0"\n'
                    'iconFile="assets/neomod/icon.png"\n'
                ),
                "assets/neomod/icon.png": png,
            }
        )
        assert parse_jar_metadata(neo_jar).icon_data_url == expected

    def test_rejects_traversal_backslash_oversize_and_svg_icons(self) -> None:
        png = _make_png(16, 16)
        for bad_path in ("../secret.png", "assets\\icon.png", "assets/icon.png\x00", ""):
            jar = _make_jar(
                {
                    "fabric.mod.json": json.dumps(
                        {"id": "bad", "version": "1.0.0", "icon": bad_path}
                    ),
                    "secret.png": png,
                    "assets\\icon.png": png,
                }
            )
            assert parse_jar_metadata(jar).icon_data_url is None

        svg_jar = _make_jar(
            {
                "fabric.mod.json": json.dumps(
                    {"id": "svgmod", "version": "1.0.0", "icon": "icon.svg"}
                ),
                "icon.svg": "<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
            }
        )
        assert parse_jar_metadata(svg_jar).icon_data_url is None

        oversize_jar = _make_jar(
            {
                "fabric.mod.json": json.dumps({"id": "big", "version": "1.0.0", "icon": "big.png"}),
                "big.png": _make_png(64, 64, extra=b"A" * 140_000),
            }
        )
        assert parse_jar_metadata(oversize_jar).icon_data_url is None


class _FakeStreamContent:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    async def iter_chunked(self, size: int):
        for idx in range(0, len(self._payload), size):
            yield self._payload[idx : idx + size]


class _FakeHttpResponse:
    def __init__(
        self,
        status: int,
        url: str,
        payload: bytes,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self.url = url
        self.headers = headers or {}
        self.content = _FakeStreamContent(payload)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False


class TestIconDiskCache:
    @pytest.mark.asyncio
    async def test_persists_to_disk_and_reloads_offline_after_memory_clear(
        self, tmp_path: Path
    ) -> None:
        clear_icon_cache()
        cache_dir = tmp_path / "icon-cache"
        png = _make_png(32, 32)
        expected = encode_safe_raster_icon_data_url(png)
        url = "https://cdn.modrinth.com/data/abc123/icon.png"

        fake_session = MagicMock()
        fake_session.get = MagicMock(return_value=_FakeHttpResponse(200, url, png))

        res = await fetch_and_cache_remote_icon(
            url,
            cache_keys=[f"url:{url}", "jar:deadbeef"],
            session=fake_session,
            cache_dir=cache_dir,
        )
        assert res == expected
        fake_session.get.assert_called_once()

        # Clear memory LRU completely -> disk reload must work offline with 0 network calls
        clear_icon_cache()
        assert get_cached_icon_data_url(f"url:{url}", cache_dir=cache_dir) == expected
        assert get_cached_icon_data_url("jar:deadbeef", cache_dir=cache_dir) == expected

    @pytest.mark.asyncio
    async def test_rejects_non_allowlisted_svg_oversize_and_network_errors(
        self, tmp_path: Path
    ) -> None:
        clear_icon_cache()
        cache_dir = tmp_path / "icon-cache"

        # Non-allowlisted host
        assert (
            await fetch_and_cache_remote_icon(
                "https://evil.example.com/icon.png",
                cache_keys=["url:evil"],
                cache_dir=cache_dir,
            )
            is None
        )

        # SVG payload from allowlisted CDN
        svg_session = MagicMock()
        svg_url = "https://cdn.modrinth.com/data/svg/icon.svg"
        svg_session.get = MagicMock(return_value=_FakeHttpResponse(200, svg_url, b"<svg/>"))
        assert (
            await fetch_and_cache_remote_icon(
                svg_url,
                cache_keys=[f"url:{svg_url}"],
                session=svg_session,
                cache_dir=cache_dir,
            )
            is None
        )

        # Oversize payload
        big_url = "https://cdn.modrinth.com/data/big/icon.png"
        big_session = MagicMock()
        big_session.get = MagicMock(
            return_value=_FakeHttpResponse(200, big_url, _make_png(32, 32, extra=b"B" * 140_000))
        )
        assert (
            await fetch_and_cache_remote_icon(
                big_url,
                cache_keys=[f"url:{big_url}"],
                session=big_session,
                cache_dir=cache_dir,
            )
            is None
        )

        # Offline network timeout fails silently
        err_url = "https://cdn.modrinth.com/data/offline/icon.png"
        err_session = MagicMock()
        err_session.get = MagicMock(side_effect=TimeoutError("offline"))
        res_map = await cache_remote_icons_bounded(
            [(err_url, [f"url:{err_url}"])],
            session=err_session,
            cache_dir=cache_dir,
        )
        assert res_map == {}


class TestPluginIconPipelineIntegration:
    @_POSIX_ONLY
    @pytest.mark.asyncio
    async def test_branch_plugins_caches_jar_metadata_and_embedded_icon_offline(
        self, tmp_path: Path
    ) -> None:
        clear_jar_metadata_cache()
        layout = HostStateLayout(
            root=tmp_path / "host",
            server_meta=tmp_path / "host" / "server-meta",
            class_c_vault=tmp_path / "host" / "class-c-vault",
            quarantine=tmp_path / "host" / "quarantine",
            lec=tmp_path / "host" / "lec",
            cas=tmp_path / "host" / "cas",
            repos=tmp_path / "host" / "repos",
            locks=tmp_path / "host" / "locks",
            journal=tmp_path / "host" / "journal",
        )
        for p in (layout.root, layout.cas, layout.repos, layout.locks, layout.journal):
            p.mkdir(parents=True, exist_ok=True)

        srv_root = tmp_path / "srv-branch-icon"
        srv_root.mkdir(parents=True)
        server = Server.create(
            server_id=ServerId("srv-br-icon"),
            name="Branch Icon Server",
            server_type=ServerType.FABRIC,
            minecraft_version=MinecraftVersion.parse("1.21.1"),
            memory=MemoryAllocation(1024, 2048),
            java_args=JavaArguments(),
            properties=ServerProperties(port=PortNumber(25565)),
            deployment=ServerDeployment(location_type=LocationType.LOCAL, root_path=str(srv_root)),
            mode=ServerMode.ADVANCED,
        )

        png = _make_png(32, 32)
        expected_data_url = encode_safe_raster_icon_data_url(png)
        jar_bytes = _make_jar(
            {
                "fabric.mod.json": json.dumps(
                    {
                        "id": "sodium",
                        "name": "Sodium",
                        "version": "0.5.8",
                        "icon": "assets/sodium/icon.png",
                    }
                ),
                "assets/sodium/icon.png": png,
            }
        )
        cas = ArtifactCas(layout.cas)
        digest = cas.put_bytes(jar_bytes)

        lockfile = LockfileV21(
            format=2,
            mc="1.21.1",
            loader=LoaderRef(id="fabric", version="0.16.0"),
            base_overrides={},
            files=(
                LockfileFile(
                    path="mods/sodium.jar",
                    sha256=digest,
                    size=len(jar_bytes),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.USER,
                ),
            ),
        )
        GitRepositoryService(layout).initialize("srv-br-icon", srv_root, lockfile)
        br_info = GitBranchService(layout).create_branch("srv-br-icon", srv_root, "feat-icons")
        (br_info.worktree_path / LOCKFILE_RELPATH).write_bytes(dump_lockfile(lockfile))

        # Also drop an uncommitted JAR in worktree mods/
        uncommitted_jar = _make_jar(
            {
                "fabric.mod.json": json.dumps(
                    {"id": "iris", "name": "Iris", "version": "1.7.0", "icon": "icon.png"}
                ),
                "icon.png": png,
            }
        )
        mods_dir = br_info.worktree_path / "mods"
        mods_dir.mkdir(parents=True, exist_ok=True)
        (mods_dir / "iris.jar").write_bytes(uncommitted_jar)

        with patch(
            "app.modules.plugin.application.branch_plugins.parse_jar_metadata",
            wraps=parse_jar_metadata,
        ) as spy_parse:
            items1, has_uncommitted = list_branch_plugins(server, "feat-icons", layout=layout)
            assert has_uncommitted is True
            assert len(items1) == 2
            assert all(it["icon_url"] == expected_data_url for it in items1)
            assert all("_sha256" in it for it in items1)
            assert spy_parse.call_count == 2

            # Repeat call must hit SHA-256 LRU cache and do ZERO JAR parsing
            items2, _ = list_branch_plugins(server, "feat-icons", layout=layout)
            assert len(items2) == 2
            assert spy_parse.call_count == 2

    @_POSIX_ONLY
    @pytest.mark.asyncio
    async def test_advanced_mode_router_enriches_and_caches_remote_icon(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clear_jar_metadata_cache()
        clear_icon_cache()
        host_dir = tmp_path / "host-state"
        srv_root = tmp_path / "servers" / "srv-adv-icon"
        srv_root.mkdir(parents=True)
        monkeypatch.setenv("ONX_HOST_STATE_DIR", str(host_dir))
        monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))

        from app.core.config import AppSettings, ConfigFactory

        settings = AppSettings(
            host_state_dir=str(host_dir),
            servers_data_dir=str(tmp_path / "servers"),
        )
        monkeypatch.setattr(ConfigFactory, "global_settings", staticmethod(lambda: settings))

        headers = await _seed_admin_headers()
        server = Server.create(
            server_id=ServerId("srv-adv-icon"),
            name="Adv Icon Server",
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

        from app.core.host_state import resolve_host_state_layout

        layout = resolve_host_state_layout(settings)
        for p in (layout.root, layout.cas, layout.repos, layout.locks, layout.journal):
            p.mkdir(parents=True, exist_ok=True)

        # JAR without an embedded icon
        jar_bytes = _make_jar(
            {
                "fabric.mod.json": json.dumps(
                    {"id": "lithium", "name": "Lithium", "version": "0.13.0"}
                )
            }
        )
        sha256 = ArtifactCas(layout.cas).put_bytes(jar_bytes)
        sha512 = hashlib.sha512(jar_bytes).hexdigest()
        sha1 = hashlib.sha1(jar_bytes).hexdigest()

        lockfile = LockfileV21(
            format=2,
            mc="1.21.1",
            loader=LoaderRef(id="fabric", version="0.16.0"),
            base_overrides={},
            files=(
                LockfileFile(
                    path="mods/lithium.jar",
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
        GitRepositoryService(layout).initialize("srv-adv-icon", srv_root, lockfile)
        br_info = GitBranchService(layout).create_branch("srv-adv-icon", srv_root, "feat-adv")
        (br_info.worktree_path / LOCKFILE_RELPATH).write_bytes(dump_lockfile(lockfile))

        png = _make_png(48, 48)
        expected_data_url = encode_safe_raster_icon_data_url(png)
        cdn_url = "https://cdn.modrinth.com/data/gvQqBUqZ/icon.png"

        app, _, _, _ = build_test_app()
        with (
            patch(
                "app.api.v1.routers.plugins.batch_enrich_modrinth_metadata",
                new=AsyncMock(return_value={}),
            ) as mock_enrich,
            patch(
                "app.modules.plugin.infrastructure.icon_cache.get_http_client",
                return_value=MagicMock(
                    get=MagicMock(return_value=_FakeHttpResponse(200, cdn_url, png))
                ),
            ),
        ):
            async def _fake_enrich(inputs):
                return {
                    inp.key: EnrichedAddonMetadata(
                        project_id="gvQqBUqZ",
                        icon_url=cdn_url,
                        description="Server optimization mod",
                    )
                    for inp in inputs
                }

            mock_enrich.side_effect = _fake_enrich

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.get(
                    "/api/v1/servers/srv-adv-icon/plugins?branch=feat-adv",
                    headers=headers,
                )
                assert resp.status_code == 200
                data = resp.json()
                assert len(data) == 1
                assert data[0]["icon_url"] == expected_data_url
                assert data[0]["description"] == "Server optimization mod"
                assert "_sha256" not in data[0]
                assert "_sha512" not in data[0]
                assert "_sha1" not in data[0]

                # Simulate offline restart: clear memory cache, verify disk cache serves icon
                clear_icon_cache()
                mock_enrich.reset_mock()
                mock_enrich.side_effect = AsyncMock(return_value={})

                resp_offline = await client.get(
                    "/api/v1/servers/srv-adv-icon/plugins?branch=feat-adv",
                    headers=headers,
                )
                assert resp_offline.status_code == 200
                assert resp_offline.json()[0]["icon_url"] == expected_data_url

    @pytest.mark.asyncio
    async def test_simple_mode_attaches_embedded_icon_in_memory_without_db_data_uri(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.api.v1.routers.plugins import clear_simple_jar_icon_cache
        from app.core.config import AppSettings, ConfigFactory

        clear_simple_jar_icon_cache()
        clear_icon_cache()

        host_dir = tmp_path / "host-simple"
        srv_root = tmp_path / "servers" / "srv-simple-icon"
        mods_dir = srv_root / "mods"
        mods_dir.mkdir(parents=True)

        settings = AppSettings(
            host_state_dir=str(host_dir),
            servers_data_dir=str(tmp_path / "servers"),
        )
        monkeypatch.setattr(ConfigFactory, "global_settings", staticmethod(lambda: settings))

        headers = await _seed_admin_headers()
        server = Server.create(
            server_id=ServerId("srv-simple-icon"),
            name="Simple Icon Server",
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

        png = _make_png(32, 32)
        expected_data_url = encode_safe_raster_icon_data_url(png)
        (mods_dir / "custom-local.jar").write_bytes(
            _make_jar(
                {
                    "fabric.mod.json": json.dumps(
                        {
                            "id": "customlocal",
                            "name": "Custom Local",
                            "version": "1.0.0",
                            "icon": "icon.png",
                        }
                    ),
                    "icon.png": png,
                }
            )
        )

        app, _, _, _ = build_test_app()
        with patch(
            "app.modules.plugin.application.commands.reconcile_plugins.batch_enrich_modrinth_metadata",
            new=AsyncMock(return_value={}),
        ):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.get(
                    "/api/v1/servers/srv-simple-icon/plugins",
                    headers=headers,
                )
                assert resp.status_code == 200
                data = resp.json()
                assert len(data) == 1
                assert data[0]["icon_url"] == expected_data_url

        # Verify PluginModel.icon_url in DB does NOT contain a data: URI
        async with database.session_factory() as session:
            row = (
                await session.execute(
                    PluginModel.__table__.select().where(
                        PluginModel.server_id == "srv-simple-icon"
                    )
                )
            ).mappings().first()
            assert row is not None
            assert row["icon_url"] is None
