"""Tests for server import upload/zip security, staging cleanup, location, and identity."""

from __future__ import annotations

import collections
import contextlib
import io
import json
import os
import stat
import time
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.core.event_bus import EventBus
from app.core.identity import IDENTITY
from app.core.persistence.db import database
from app.modules.server.application.commands.create_server import (
    CreateServerCommand,
    CreateServerHandler,
)
from app.modules.server.application.commands.import_server import (
    ImportServerCommand,
    ImportServerHandler,
)
from app.modules.server.application.services import import_service as import_srv_mod
from app.modules.server.application.services.identity_writer import (
    build_server_identity_doc,
    write_server_identity,
)
from app.modules.server.application.services.import_service import (
    _safe_extract_zip,
    cleanup_old_staging_directories,
    get_effective_server_dir,
)
from app.modules.server.domain.value_objects import LocationType, ServerDeployment
from app.modules.server.infrastructure.fs import LocalFileSystem, local_fs
from app.modules.server.infrastructure.location import (
    LocalLocationHandler,
    LocationHandlerRegistry,
    handler_registry,
)
from app.modules.server.infrastructure.models import ServerModel
from tests.helpers import open_test_client, seed_admin_header


def _build_zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Zip extraction security & staging cleanup
# ---------------------------------------------------------------------------


class TestZipExtractionAndStaging:
    def test_safe_extract_zip_normal_and_effective_server_dir(self, tmp_path: Path) -> None:
        zip_file = tmp_path / "test.zip"
        zip_file.write_bytes(
            _build_zip_bytes(
                {
                    "server.properties": b"server-port=25565\n",
                    "nested/config.yml": b"key: value\n",
                }
            )
        )
        target_dir = tmp_path / "extracted"
        target_dir.mkdir()
        _safe_extract_zip(zip_file, target_dir)
        assert (target_dir / "server.properties").read_bytes() == b"server-port=25565\n"
        assert (target_dir / "nested" / "config.yml").read_bytes() == b"key: value\n"

        # Flat layout
        flat = tmp_path / "flat"
        flat.mkdir()
        (flat / "server.jar").touch()
        (flat / "server.properties").touch()
        assert get_effective_server_dir(flat) == flat

        # Single nested folder (with macOS metadata noise ignored)
        nested = tmp_path / "nested_mac"
        inner = nested / "MyServer"
        inner.mkdir(parents=True)
        (inner / "server.jar").touch()
        (nested / "__MACOSX").mkdir()
        (nested / ".DS_Store").touch()
        assert get_effective_server_dir(nested) == inner

    @pytest.mark.parametrize(
        ("entry_name", "pattern"),
        [
            ("../evil.txt", "Path traversal"),
            ("sub/../../escaped.txt", "traversal|Path traversal"),
            ("/etc/passwd", "Absolute path|traversal|unsafe"),
        ],
    )
    def test_safe_extract_zip_rejects_path_traversal(
        self, tmp_path: Path, entry_name: str, pattern: str
    ) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(entry_name, b"evil")
        zp = tmp_path / "evil.zip"
        zp.write_bytes(buf.getvalue())
        out = tmp_path / "out"
        out.mkdir()

        with pytest.raises(ValueError, match=pattern):
            _safe_extract_zip(zp, out)
        assert not (tmp_path / "evil.txt").exists()

    def test_safe_extract_zip_rejects_symlink_bomb_and_caps(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        out = tmp_path / "out"
        out.mkdir()

        # Symlink entry
        zinfo = zipfile.ZipInfo("link_entry")
        zinfo.external_attr = (stat.S_IFLNK | 0o777) << 16
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(zinfo, b"/etc/passwd")
        sym_zip = tmp_path / "symlink.zip"
        sym_zip.write_bytes(buf.getvalue())
        with pytest.raises(ValueError, match="symlink|device|unsafe|forbidden"):
            _safe_extract_zip(sym_zip, out)

        # Compression ratio bomb
        bomb_zip = tmp_path / "bomb.zip"
        bomb_zip.write_bytes(_build_zip_bytes({"zeros.bin": b"\x00" * 2_000_000}))
        with pytest.raises(ValueError, match="compression ratio|exceeds limit"):
            _safe_extract_zip(bomb_zip, out)

        # Member count cap
        monkeypatch.setattr(import_srv_mod, "MAX_ZIP_MEMBERS", 3)
        many_zip = tmp_path / "many.zip"
        many_zip.write_bytes(_build_zip_bytes({f"f_{i}.txt": b"ok" for i in range(5)}))
        with pytest.raises(ValueError, match="member count .* exceeds limit"):
            _safe_extract_zip(many_zip, out)

        # Uncompressed byte cap
        monkeypatch.setattr(import_srv_mod, "MAX_ZIP_MEMBERS", 100)
        monkeypatch.setattr(import_srv_mod, "MAX_ZIP_UNCOMPRESSED_BYTES", 50)
        big_zip = tmp_path / "big.zip"
        big_zip.write_bytes(_build_zip_bytes({"f.txt": b"A" * 100}))
        with pytest.raises(ValueError, match="uncompressed size exceeds limit"):
            _safe_extract_zip(big_zip, out)

    def test_copy_dir_never_follows_symlink_and_staging_cleanup(self, tmp_path: Path) -> None:
        src = tmp_path / "staging_src"
        src.mkdir()
        (src / "real.txt").write_text("hello", encoding="utf-8")
        outside = tmp_path / "outside.txt"
        outside.write_text("secret", encoding="utf-8")
        with contextlib.suppress(OSError):
            (src / "link.txt").symlink_to(outside)

        dest = tmp_path / "dest"
        LocalFileSystem().copy_dir(str(src), str(dest))
        assert (dest / "real.txt").read_text(encoding="utf-8") == "hello"
        if (dest / "link.txt").exists() or (dest / "link.txt").is_symlink():
            assert (dest / "link.txt").is_symlink()

        # Staging sweep deletes aged dirs and ignores missing root
        staging = tmp_path / "staging_sweep"
        old_dir = staging / "old_import"
        new_dir = staging / "new_import"
        old_dir.mkdir(parents=True)
        new_dir.mkdir(parents=True)
        past = time.time() - (25 * 3600)
        os.utime(old_dir, (past, past))

        assert cleanup_old_staging_directories(staging, max_age_seconds=24 * 3600) == 1
        assert not old_dir.exists()
        assert new_dir.exists()
        assert cleanup_old_staging_directories(tmp_path / "missing") == 0


# ---------------------------------------------------------------------------
# Import upload, scan & finalize API endpoints
# ---------------------------------------------------------------------------


class TestServerImportApi:
    async def test_upload_validation_errors(self, monkeypatch: pytest.MonkeyPatch) -> None:
        headers = await seed_admin_header()
        async with open_test_client() as client:
            r_ext = await client.post(
                "/api/v1/servers/import/upload",
                files={"file": ("server.tar.gz", b"fake tar", "application/gzip")},
                headers=headers,
            )
            assert r_ext.status_code == 400
            assert "Only .zip archives are supported" in r_ext.json()["detail"]

            r_corrupt = await client.post(
                "/api/v1/servers/import/upload",
                files={"file": ("server.zip", b"not a valid zip", "application/zip")},
                headers=headers,
            )
            assert r_corrupt.status_code == 400
            assert "Corrupted or invalid zip file" in r_corrupt.json()["detail"]

            monkeypatch.setenv("MCS_IMPORT_MAX_ZIP_SIZE_MB", "1")
            r_big = await client.post(
                "/api/v1/servers/import/upload",
                files={"file": ("big.zip", b"x" * (2 * 1024 * 1024), "application/zip")},
                headers=headers,
            )
            assert r_big.status_code == 413
            assert "exceeds the maximum allowed size" in r_big.json()["detail"]

            monkeypatch.delenv("MCS_IMPORT_MAX_ZIP_SIZE_MB", raising=False)
            Usage = collections.namedtuple("usage", ["total", "used", "free"])
            zip_bytes = _build_zip_bytes({"server.properties": b"server-port=25565\n"})
            with patch("shutil.disk_usage", return_value=Usage(total=1000, used=999, free=1)):
                r_disk = await client.post(
                    "/api/v1/servers/import/upload",
                    files={"file": ("server.zip", zip_bytes, "application/zip")},
                    headers=headers,
                )
            assert r_disk.status_code == 507
            assert "Insufficient disk space" in r_disk.json()["detail"]

    async def test_upload_scan_and_import_cleans_staging_and_rejects_raw_source_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        staging_root = tmp_path / "staging"
        staging_root.mkdir()
        monkeypatch.setenv("MCS_IMPORT_STAGING_DIR", str(staging_root))

        headers = await seed_admin_header()
        properties = (
            b"server-port=25577\nmotd=Upload Test Server\nserver-name=UploadedServer\n"
            rb"level-name : Realm\u0020One" b"\nwhite-list=true\nonline-mode=false\n"
        )
        runtime_jar = _build_zip_bytes({"version.json": b'{"id":"1.21.4"}'})
        entries = {
            "server.properties": properties,
            "eula.txt": b"# eula=false\neula=true\n",
            "paper.jar": runtime_jar,
            "Realm One/level.dat": b"fixture world metadata",
            "Realm One/dimensions/pack/example/region/r.0.0.mca": b"modded dimension",
            "Realm One_nether/DIM-1/region/r.0.0.mca": b"nether region",
            "Secondary/level.dat": b"plugin world metadata",
            "plugins/example.jar": _build_zip_bytes({
                "plugin.yml": b"name: Example\nversion: '2.5'\nmain: org.example.Plugin\n",
            }),
            "mods/example-addon.jar": _build_zip_bytes({
                "fabric.mod.json": b'{"name":"Fixture mod","version":"1.0"}',
            }),
            ".git/config": b"previous installation metadata",
        }
        archive = tmp_path / "server.zip"
        with zipfile.ZipFile(archive, "w") as package:
            for name, data in entries.items():
                package.writestr(f"عالم Example/{name}", data)

        async with open_test_client() as client:
            with archive.open("rb") as upload:
                up_resp = await client.post(
                    "/api/v1/servers/import/upload",
                    files={"file": ("server.zip", upload, "application/zip")},
                    headers=headers,
                )
            assert up_resp.status_code == 200, up_resp.text
            scan_data = up_resp.json()
            assert scan_data["name"] == "UploadedServer"
            assert scan_data["properties"]["port"] == 25577
            assert scan_data["eula_accepted"] is True
            assert scan_data["server_type"] == "paper"
            assert scan_data["minecraft_version"] == "1.21.4"
            assert scan_data["server_jar"] == "paper.jar"
            assert scan_data["plugins"][0]["name"] == "Example"
            assert scan_data["plugins"][0]["version"] == "2.5"
            assert scan_data["mods"][0]["filename"] == "example-addon.jar"
            assert {world["path"] for world in scan_data["worlds"]} == {
                "Realm One", "Realm One_nether", "Secondary",
            }
            assert Path(scan_data["path"]).exists()

            # Re-scan via import_id
            rescan = await client.post(
                "/api/v1/servers/scan",
                json={"import_id": scan_data["import_id"]},
                headers=headers,
            )
            assert rescan.status_code == 200
            assert rescan.json() == scan_data

            # Raw source_path is rejected (422)
            bad_resp = await client.post(
                "/api/v1/servers/import",
                json={
                    "source_path": "/some/arbitrary/path",
                    "name": "Rejected Raw Path",
                    "server_type": "vanilla",
                    "minecraft_version": "1.20.1",
                    "port": 25577,
                },
                headers=headers,
            )
            assert bad_resp.status_code == 422

            payload = {
                "import_id": scan_data["import_id"],
                "name": scan_data["name"],
                "server_type": scan_data["server_type"],
                "minecraft_version": scan_data["minecraft_version"],
                **scan_data["properties"],
            }
            advanced = await client.post(
                "/api/v1/servers/import", json={**payload, "mode": "advanced"}, headers=headers,
            )
            assert advanced.status_code == 409
            imp_resp = await client.post("/api/v1/servers/import", json=payload, headers=headers)
            assert imp_resp.status_code == 201, imp_resp.text
            server_id = imp_resp.json()["server_id"]
            reused = await client.post("/api/v1/servers/import", json=payload, headers=headers)
            assert reused.status_code == 404

        async with database.session_factory() as session:
            server = await session.get(ServerModel, server_id)
        assert server is not None
        assert (server.mode, server.provider, server.status) == ("simple", "docker", "created")
        assert (server.server_type, server.minecraft_version) == ("paper", "1.21.4")
        assert (server.port, server.motd, server.startup_jar) == (
            25577, "Upload Test Server", "paper.jar",
        )
        assert server.whitelist_enabled and not server.online_mode
        assert server.primary_world == "Realm One"
        target = Path(server.root_path)
        for name, data in entries.items():
            if not name.startswith(".git/"):
                assert (target / name).read_bytes() == data
        assert not (target / ".git").exists()
        identity_file = target / IDENTITY.identity_dir_new / IDENTITY.identity_file
        assert json.loads(identity_file.read_bytes())["server_id"] == server_id
        assert list(staging_root.iterdir()) == []

    async def test_neoforge_loader_build_needs_manual_minecraft_version(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("MCS_IMPORT_STAGING_DIR", str(tmp_path / "staging"))
        headers = await seed_admin_header()
        argfile = "libraries/net/neoforged/neoforge/21.4.109/unix_args.txt"
        archive = tmp_path / "neoforge.zip"
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr("server.properties", "motd=Imported NeoForge")
            package.writestr(argfile, "net.neoforged.bootstraplauncher.BootstrapLauncher")
            package.writestr("world/level.dat", b"world data")
        async with open_test_client() as client:
            with archive.open("rb") as upload:
                response = await client.post(
                    "/api/v1/servers/import/upload",
                    files={"file": (archive.name, upload)}, headers=headers,
                )
            assert response.status_code == 200, response.text
            scan = response.json()
            assert (scan["server_type"], scan["minecraft_version"], scan["server_jar"]) == (
                "neoforge", "", f"@{argfile}",
            )
            body = {"import_id": scan["import_id"], "name": "NeoForge", "server_type": "neoforge"}
            missing = await client.post("/api/v1/servers/import", json=body, headers=headers)
            assert missing.status_code == 422
            unknown = await client.post(
                "/api/v1/servers/import", json={**body, "minecraft_version": "unknown"},
                headers=headers,
            )
            assert unknown.status_code == 422
            imported = await client.post(
                "/api/v1/servers/import", json={**body, "minecraft_version": "1.21.4"},
                headers=headers,
            )
            assert imported.status_code == 201, imported.text
        async with database.session_factory() as session:
            server = await session.get(ServerModel, imported.json()["server_id"])
        assert server is not None
        assert server.minecraft_version == "1.21.4"
        assert server.startup_command == f"@{argfile}"
        assert (Path(server.root_path) / argfile).is_file()

    @pytest.mark.parametrize(
        ("extra", "expected_status", "error"),
        [
            ({"../invalid.dat": b"invalid"}, 400, "Path traversal"),
            ({"world/CON.txt": b"invalid"}, 400, "Reserved"),
            ({"World/other.dat": b"invalid"}, 400, "Conflicting archive paths"),
            ({"world/cafe\u0301.dat": b"invalid"}, 400, "noncanonical"),
            ({"server.properties": b"level-name=missing"}, 400, "missing its level.dat"),
            ({"velocity.toml": b"bind='127.0.0.1:25577'"}, 422, "UNSUPPORTED_PROXY_RUNTIME"),
            ({"BungeeCord.jar": b""}, 422, "UNSUPPORTED_PROXY_RUNTIME"),
            ({"Waterfall.jar": b""}, 422, "UNSUPPORTED_PROXY_RUNTIME"),
        ],
    )
    async def test_archive_admission_rejects_invalid_layout_without_staging(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        extra: dict[str, bytes], expected_status: int, error: str,
    ) -> None:
        staging_root = tmp_path / "staging"
        monkeypatch.setenv("MCS_IMPORT_STAGING_DIR", str(staging_root))
        headers = await seed_admin_header()
        files = {
            "server.properties": b"motd=Test",
            "world/level.dat": b"test world",
            "paper-1.21.4.jar": _build_zip_bytes({"version.json": b'{"id":"1.21.4"}'}),
            **extra,
        }
        archive = tmp_path / "test.zip"
        with zipfile.ZipFile(archive, "w") as package:
            for path, data in files.items():
                package.writestr(path, data)
        async with open_test_client() as client:
            with archive.open("rb") as upload:
                response = await client.post(
                    "/api/v1/servers/import/upload",
                    files={"file": (archive.name, upload)}, headers=headers,
                )
        assert response.status_code == expected_status, response.text
        assert error in response.text
        assert list(staging_root.iterdir()) == []


# ---------------------------------------------------------------------------
# Location handler & identity writer
# ---------------------------------------------------------------------------


class TestLocationAndIdentityWriter:
    def test_local_location_handler_paths_and_registry(self, tmp_path: Path) -> None:
        deployment = ServerDeployment(
            location_type=LocationType.LOCAL,
            root_path=str(tmp_path / "srv"),
            working_directory="nested/sub",
            startup_jar="paper.jar",
            primary_world="my-world",
        )
        handler = LocalLocationHandler()
        assert handler.supports(LocationType.LOCAL) is True
        assert handler.supports(LocationType.DOCKER) is False
        assert handler.supports(LocationType.SSH) is False

        ensured = Path(handler.ensure_server_dir(deployment))
        assert ensured.exists() and ensured.is_dir()
        assert Path(handler.resolve_jar_path(deployment)).name == "paper.jar"
        assert Path(handler.resolve_properties_path(deployment)).name == "server.properties"
        assert Path(handler.resolve_eula_path(deployment)).name == "eula.txt"
        assert Path(handler.resolve_world_path(deployment)).name == "my-world"
        assert Path(handler.resolve_world_path(deployment, "nether")).name == "nether"

        registry = LocationHandlerRegistry()
        registry.register(handler)
        assert registry.get(LocationType.LOCAL) is handler
        assert registry.get_for_deployment(deployment) is handler
        assert isinstance(handler_registry.get(LocationType.LOCAL), LocalLocationHandler)

    def test_identity_doc_and_atomic_write(self, tmp_path: Path) -> None:
        doc = build_server_identity_doc(uid="uid-1", created_at="2026-09-13T00:00:00Z")
        assert doc["uid"] == "uid-1" and doc["server_id"] == "uid-1"
        assert doc["provider"] == "docker"
        assert doc["manager"] == IDENTITY.manager_field_new
        assert doc["schema_version"] == IDENTITY.schema_version

        server_dir = tmp_path / "srv"
        server_dir.mkdir()
        first = write_server_identity(server_dir, uid="srv-old", provider="local", fs=local_fs)
        assert first == server_dir / IDENTITY.identity_dir_new / IDENTITY.identity_file
        assert not (server_dir / IDENTITY.identity_dir_legacy).exists()

        second = write_server_identity(server_dir, uid="srv-new", provider="docker", fs=local_fs)
        data = json.loads(second.read_text(encoding="utf-8"))
        assert data["uid"] == "srv-new" and data["provider"] == "docker"

    async def test_create_and_import_handlers_stamp_canonical_identity(
        self, tmp_path: Path
    ) -> None:
        event_bus = EventBus()
        create_handler = CreateServerHandler(event_bus)

        # Blocked local providers rejected without creating directory
        for blocked in ("local", "local_linux", "local_windows"):
            res = await create_handler.handle(
                CreateServerCommand(
                    name=f"srv-{blocked}",
                    server_type="vanilla",
                    minecraft_version="1.20.4",
                    provider=blocked,
                )
            )
            assert res.success is False
            assert res.error_code == "INVALID_PROVIDER"

        # Default/Docker create stamps canonical identity
        created_dir = tmp_path / "srv-created"
        with (
            patch(
                "app.modules.server.application.services.jar_service.download_server_jar",
                new_callable=AsyncMock,
            ),
            patch(
                "app.modules.server.application.services.jar_service.resolve_server_dir",
                return_value=str(created_dir),
            ),
        ):
            create_res = await create_handler.handle(
                CreateServerCommand(
                    name="new-docker-srv",
                    server_type="vanilla",
                    minecraft_version="1.20.4",
                )
            )
        assert create_res.success is True
        id_file = created_dir / IDENTITY.identity_dir_new / IDENTITY.identity_file
        assert (
            json.loads(id_file.read_text(encoding="utf-8"))["server_id"]
            == (create_res.data["server_id"])
        )

        # Import strips legacy .mcsmanager identity dir and stamps canonical .onx identity
        imported_dir = tmp_path / "srv-imported"

        fake_zip = tmp_path / "server.zip"
        with zipfile.ZipFile(fake_zip, "w") as package:
            package.writestr(f"{IDENTITY.identity_dir_legacy}/{IDENTITY.identity_file}", "{}")
            package.writestr("server.jar", _build_zip_bytes({"version.json": b'{"id":"1.20.4"}'}))
        with patch(
            "app.modules.server.application.commands.import_server.resolve_server_dir",
            return_value=str(imported_dir),
        ):
            imp_res = await ImportServerHandler(event_bus).handle(
                ImportServerCommand(
                    name="imported-srv",
                    source_path=str(fake_zip),
                    minecraft_version="1.20.4",
                )
            )
        assert imp_res.success is True
        assert not (imported_dir / IDENTITY.identity_dir_legacy).exists()
        imp_doc = json.loads(
            (imported_dir / IDENTITY.identity_dir_new / IDENTITY.identity_file).read_text(
                encoding="utf-8"
            )
        )
        assert imp_doc["server_id"] == imp_res.data["server_id"]
        assert imp_doc["provider"] == "docker"

    async def test_import_e2e_zip_world_inventory_proxy_rejection_and_zip_slip(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.server.infrastructure.models import ServerModel
        from app.modules.server.infrastructure.world_inventory import load_world_inventory

        staging_root = tmp_path / "staging"
        servers_root = tmp_path / "servers"
        staging_root.mkdir()
        servers_root.mkdir()
        monkeypatch.setenv("ONX_IMPORT_STAGING_DIR", str(staging_root))
        monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(servers_root))
        monkeypatch.setenv("MCS_SERVERS_DATA_DIR", str(servers_root))

        headers = await seed_admin_header()

        # 1. End-to-end real ZIP with custom level-name + split dimensions + Paper jar
        paper_jar = _build_zip_bytes({"version.json": b'{"id":"1.21.4"}'})
        good_zip = _build_zip_bytes(
            {
                "my_pack/server.properties": (
                    b"level-name=my_realm\nserver-port=25571\nmotd=Hermetic Realm\n"
                ),
                "my_pack/paper-1.21.4-123.jar": paper_jar,
                "my_pack/my_realm/level.dat": b"\x1f\x8b\x08\x00fake-nbt",
                "my_pack/my_realm/region/r.0.0.mca": b"\x00" * 16,
                "my_pack/my_realm_nether/DIM-1/region/r.0.0.mca": b"\x00" * 16,
                "my_pack/my_realm_the_end/DIM1/region/r.0.0.mca": b"\x00" * 16,
            }
        )

        async with open_test_client() as client:
            up = await client.post(
                "/api/v1/servers/import/upload",
                headers=headers,
                files={"file": ("realm.zip", good_zip, "application/zip")},
            )
            assert up.status_code == 200, up.text
            import_id = up.json()["import_id"]

            scan = await client.post(
                "/api/v1/servers/scan",
                headers=headers,
                json={"import_id": import_id},
            )
            assert scan.status_code == 200, scan.text
            scan_data = scan.json()
            assert scan_data["server_type"] == "paper"
            assert scan_data["minecraft_version"] == "1.21.4"
            assert {w["path"] for w in scan_data["worlds"]} == {
                "my_realm",
                "my_realm_nether",
                "my_realm_the_end",
            }

            # Advanced mode import is explicitly rejected with 409 CONFLICT
            adv = await client.post(
                "/api/v1/servers/import",
                headers=headers,
                json={
                    "import_id": import_id,
                    "name": "Realm Adv",
                    "server_type": "paper",
                    "minecraft_version": "1.21.4",
                    "mode": "advanced",
                },
            )
            assert adv.status_code == 409

            # Simple mode import succeeds and persists DB row + world inventory + identity
            imp = await client.post(
                "/api/v1/servers/import",
                headers=headers,
                json={
                    "import_id": import_id,
                    "name": "Realm Simple",
                    "server_type": "paper",
                    "minecraft_version": "1.21.4",
                    "port": 25571,
                    "mode": "simple",
                },
            )
            assert imp.status_code == 201, imp.text
            sid = imp.json()["server_id"]

            async with database.session_factory() as session:
                row = await session.get(ServerModel, sid)
                assert row is not None
                assert row.mode == "simple"
                assert row.server_type == "paper"
                assert row.minecraft_version == "1.21.4"
                inv = await load_world_inventory(session, sid)
                assert inv is not None
                assert inv.primary_world == "my_realm"
                assert set(inv.paths) == {"my_realm", "my_realm_nether", "my_realm_the_end"}
                assert Path(row.root_path, "my_realm", "level.dat").is_file()
            assert not (staging_root / import_id).exists()

            # 2. Proxy runtime archive (Velocity) is rejected with 422 UNSUPPORTED_PROXY_RUNTIME
            proxy_zip = _build_zip_bytes(
                {
                    "velocity.toml": b'bind = "0.0.0.0:25577"\n',
                    "velocity-3.4.0.jar": b"PK\x03\x04",
                }
            )
            proxy_up = await client.post(
                "/api/v1/servers/import/upload",
                headers=headers,
                files={"file": ("proxy.zip", proxy_zip, "application/zip")},
            )
            assert proxy_up.status_code == 422
            assert "UNSUPPORTED_PROXY_RUNTIME" in proxy_up.text

            # 3. Zip-Slip archive is rejected on upload without escaping staging
            slip_zip = _build_zip_bytes({"../../evil.txt": b"pwned"})
            slip_up = await client.post(
                "/api/v1/servers/import/upload",
                headers=headers,
                files={"file": ("slip.zip", slip_zip, "application/zip")},
            )
            assert slip_up.status_code in (400, 422)
            assert not (tmp_path / "evil.txt").exists()


# --- ZIP compression-method gate and bounded metadata reads ---


def _zip_with_compression(
    path: Path, entries: dict[str, bytes], compression: int
) -> Path:
    with zipfile.ZipFile(path, "w", compression=compression) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return path


class TestZipCompressionGate:
    @pytest.mark.parametrize(
        "compression", [zipfile.ZIP_LZMA, zipfile.ZIP_BZIP2], ids=["lzma", "bzip2"]
    )
    def test_safe_extract_rejects_unsafe_compression_before_inflation(
        self, tmp_path: Path, compression: int
    ) -> None:
        zip_file = _zip_with_compression(
            tmp_path / "bomb.zip",
            {"server.properties": b"server-port=25565\n"},
            compression,
        )
        out = tmp_path / "out"
        out.mkdir()
        with pytest.raises(ValueError, match="Unsupported ZIP compression"):
            _safe_extract_zip(zip_file, out)
        assert list(out.iterdir()) == []

    def test_safe_extract_allows_deflate_and_stored(self, tmp_path: Path) -> None:
        for compression in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED):
            zip_file = _zip_with_compression(
                tmp_path / f"ok-{compression}.zip",
                {"nested/file.txt": b"payload"},
                compression,
            )
            out = tmp_path / f"out-{compression}"
            out.mkdir()
            _safe_extract_zip(zip_file, out)
            assert (out / "nested" / "file.txt").read_bytes() == b"payload"

    @pytest.mark.parametrize(
        "compression", [zipfile.ZIP_LZMA, zipfile.ZIP_BZIP2], ids=["lzma", "bzip2"]
    )
    def test_detect_version_rejects_unsafe_compression(
        self, tmp_path: Path, compression: int
    ) -> None:
        from app.modules.server.application.services.import_service import _detect_version

        jar_dir = tmp_path / "srv"
        jar_dir.mkdir()
        _zip_with_compression(
            jar_dir / "server.jar",
            {"version.json": b'{"id": "1.21.1"}'},
            compression,
        )
        assert _detect_version({}, jar_dir, "server.jar", None) == ""

    def test_detect_version_reads_deflated_version_json(self, tmp_path: Path) -> None:
        from app.modules.server.application.services.import_service import _detect_version

        jar_dir = tmp_path / "srv"
        jar_dir.mkdir()
        _zip_with_compression(
            jar_dir / "server.jar",
            {"version.json": b'{"id": "1.21.1"}'},
            zipfile.ZIP_DEFLATED,
        )
        assert _detect_version({}, jar_dir, "server.jar", None) == "1.21.1"

    @pytest.mark.parametrize(
        "compression", [zipfile.ZIP_LZMA, zipfile.ZIP_BZIP2], ids=["lzma", "bzip2"]
    )
    def test_parse_jar_metadata_rejects_unsafe_compression(
        self, tmp_path: Path, compression: int
    ) -> None:
        from app.modules.server.application.services.import_service import (
            _parse_jar_metadata,
        )

        jar = _zip_with_compression(
            tmp_path / "plugin.jar",
            {"plugin.yml": b"name: TestPlugin\nversion: 1.2.3\n"},
            compression,
        )
        assert _parse_jar_metadata(str(jar)) == {}

    def test_parse_jar_metadata_reads_deflated_and_caps_oversize(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.server.application.services.import_service import (
            _parse_jar_metadata,
        )

        jar = _zip_with_compression(
            tmp_path / "plugin.jar",
            {"plugin.yml": b"name: TestPlugin\nversion: 1.2.3\n"},
            zipfile.ZIP_DEFLATED,
        )
        assert _parse_jar_metadata(str(jar)) == {
            "name": "TestPlugin",
            "version": "1.2.3",
        }

        monkeypatch.setattr(import_srv_mod, "MAX_METADATA_BYTES", 4)
        assert _parse_jar_metadata(str(jar)) == {}
