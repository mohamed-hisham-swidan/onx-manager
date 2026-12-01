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
        zip_bytes = _build_zip_bytes(
            {
                "server.properties": (
                    b"server-port=25577\nmotd=Upload Test Server\nserver-name=UploadedServer\n"
                ),
                "eula.txt": b"eula=true\n",
                "purpur.jar": b"PK\x03\x04fakejarcontent",
            }
        )

        async with open_test_client() as client:
            up_resp = await client.post(
                "/api/v1/servers/import/upload",
                files={"file": ("server.zip", zip_bytes, "application/zip")},
                headers=headers,
            )
            assert up_resp.status_code == 200, up_resp.text
            scan_data = up_resp.json()
            assert scan_data["name"] == "UploadedServer"
            assert scan_data["properties"]["port"] == 25577
            assert scan_data["eula_accepted"] is True
            assert scan_data["server_jar"] == "purpur.jar"
            assert Path(scan_data["path"]).exists()

            # Re-scan via import_id
            rescan = await client.post(
                "/api/v1/servers/scan",
                json={"import_id": scan_data["import_id"]},
                headers=headers,
            )
            assert rescan.status_code == 200
            assert rescan.json()["server_jar"] == "purpur.jar"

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

            # Complete import with valid import_id and verify staging cleanup
            imp_resp = await client.post(
                "/api/v1/servers/import",
                json={
                    "import_id": scan_data["import_id"],
                    "name": "Imported From Upload",
                    "server_type": "vanilla",
                    "minecraft_version": "1.20.1",
                    "min_memory_mb": 1024,
                    "max_memory_mb": 2048,
                    "port": 25577,
                },
                headers=headers,
            )
            assert imp_resp.status_code == 201, imp_resp.text
            assert "server_id" in imp_resp.json()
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

        def fake_extract(_src: object, dst: object) -> None:
            dst_path = Path(str(dst))
            stale = dst_path / IDENTITY.identity_dir_legacy
            stale.mkdir(parents=True, exist_ok=True)
            (stale / IDENTITY.identity_file).write_text('{"uid": "foreign"}', encoding="utf-8")
            (dst_path / "server.jar").write_bytes(b"PK fake jar")

        fake_zip = tmp_path / "server.zip"
        fake_zip.write_bytes(b"PK fake zip")
        with (
            patch(
                "app.modules.server.application.commands.import_server.resolve_server_dir",
                return_value=str(imported_dir),
            ),
            patch(
                "app.modules.server.application.commands.import_server._safe_extract_zip",
                side_effect=fake_extract,
            ),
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
