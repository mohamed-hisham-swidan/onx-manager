"""Files API CRUD, permissions, binary detection, size caps, and atomic LocalFileSystem tests."""

from __future__ import annotations

import io
import os
import stat
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException, UploadFile

from app.api.v1.routers.files import upload_file
from app.modules.server.infrastructure.fs import LocalFileSystem, local_fs
from tests.helpers import (
    open_test_client,
    seed_admin_header,
    seed_api_key,
    seed_membership,
    seed_server,
    seed_user,
)


class TestFilesApiCrudAndLimits:
    @pytest.mark.asyncio
    async def test_missing_server_and_unconfigured_root_path(self) -> None:
        await seed_server("srv-no-root", "No Root", None)
        admin_h = await seed_admin_header()

        async with open_test_client() as client:
            r404 = await client.get("/api/v1/servers/nonexistent/files", headers=admin_h)
            assert r404.status_code == 404

            r400 = await client.get("/api/v1/servers/srv-no-root/files", headers=admin_h)
            assert r400.status_code == 400
            assert "root path" in (r400.json().get("detail") or "").lower()

    @pytest.mark.asyncio
    async def test_crud_upload_binary_metadata_and_mkdir_conflict(self, tmp_path: Path) -> None:
        root = tmp_path / "srv_crud"
        root.mkdir()
        (root / "ops.txt").write_bytes(b"motd=Hello World\nport=25565")
        (root / "server.properties").write_text("motd=Hello\nserver-port=25565\n")
        (root / "server.jar").write_bytes(b"\x50\x4b\x03\x04")
        (root / "binary.dat").write_bytes(b"\x80\x81\xff\xfe\x00\x01")
        (root / ".env").write_text("SECRET=1\n")

        await seed_server("srv-crud", "CRUD Server", root)
        admin_h = await seed_admin_header()

        async with open_test_client() as client:
            # List hides .env and returns file_class/editable metadata
            listed = await client.get("/api/v1/servers/srv-crud/files", headers=admin_h)
            assert listed.status_code == 200
            by_name = {e["name"]: e for e in listed.json()}
            assert ".env" not in by_name
            assert by_name["server.properties"]["file_class"] == "B"
            assert by_name["server.properties"]["editable"] is True
            assert by_name["server.jar"]["file_class"] == "A"
            assert by_name["server.jar"]["editable"] is False

            # Read text & binary
            rd = await client.get(
                "/api/v1/servers/srv-crud/files/content",
                params={"path": "ops.txt"},
                headers=admin_h,
            )
            assert rd.status_code == 200
            assert rd.json()["content"].replace("\r\n", "\n") == "motd=Hello World\nport=25565"

            rd_bin = await client.get(
                "/api/v1/servers/srv-crud/files/content",
                params={"path": "binary.dat"},
                headers=admin_h,
            )
            assert rd_bin.status_code == 200
            assert rd_bin.json()["is_binary"] is True and rd_bin.json()["content"] == ""

            # Mkdir & conflict on existing file
            mk = await client.post(
                "/api/v1/servers/srv-crud/files/mkdir",
                params={"path": "config/plugins"},
                headers=admin_h,
            )
            assert mk.status_code == 201 and (root / "config" / "plugins").is_dir()
            assert (
                await client.post(
                    "/api/v1/servers/srv-crud/files/mkdir",
                    params={"path": "ops.txt"},
                    headers=admin_h,
                )
            ).status_code == 409

            # Write, download, upload, delete
            wr = await client.put(
                "/api/v1/servers/srv-crud/files/content",
                params={"path": "config/plugins/settings.txt"},
                json={"content": "enabled=true"},
                headers=admin_h,
            )
            assert wr.status_code == 200
            assert (root / "config" / "plugins" / "settings.txt").read_text() == "enabled=true"

            dl = await client.get(
                "/api/v1/servers/srv-crud/files/download",
                params={"path": "server.properties"},
                headers=admin_h,
            )
            assert dl.status_code == 200 and b"server-port=25565" in dl.content

            up = await client.post(
                "/api/v1/servers/srv-crud/files/upload",
                params={"path": "plugins"},
                files={"file": ("plug.jar", io.BytesIO(b"jar-bytes"), "application/java-archive")},
                headers=admin_h,
            )
            assert up.status_code == 201
            assert (root / "plugins" / "plug.jar").read_bytes() == b"jar-bytes"

            assert (
                await client.delete(
                    "/api/v1/servers/srv-crud/files", params={"path": "config"}, headers=admin_h
                )
            ).status_code == 204
            assert not (root / "config").exists()

    @pytest.mark.asyncio
    async def test_5mb_content_cap_and_oversized_upload_413_cleanup(self, tmp_path: Path) -> None:
        root = tmp_path / "srv_cap"
        root.mkdir()
        (root / "huge.log").write_bytes(b"a" * (5 * 1024 * 1024 + 1))
        await seed_server("srv-cap", "Cap Server", root)
        admin_h = await seed_admin_header()

        async with open_test_client() as client:
            rd = await client.get(
                "/api/v1/servers/srv-cap/files/content",
                params={"path": "huge.log"},
                headers=admin_h,
            )
            assert rd.status_code == 413 and rd.json()["code"] == "FILE_TOO_LARGE"

            wr = await client.put(
                "/api/v1/servers/srv-cap/files/content",
                params={"path": "too_big.txt"},
                json={"content": "b" * (5 * 1024 * 1024 + 1)},
                headers=admin_h,
            )
            assert wr.status_code == 413 and wr.json()["code"] == "FILE_TOO_LARGE"
            assert not (root / "too_big.txt").exists()

        # Streaming upload size cap cleans up partial/temp files
        mock_qb = AsyncMock()
        mock_srv = MagicMock()
        mock_srv.deployment.root_path = str(root)
        mock_qb.ask = AsyncMock(return_value=mock_srv)
        upload = UploadFile(filename="huge.bin", file=io.BytesIO(b"0123456789" * 100))

        with (
            patch("app.api.v1.routers.files.AppSettings") as settings_cls,
            patch(
                "app.api.v1.routers.files._resolve_server_file_path",
                return_value=(root, root / "huge.bin", "huge.bin", False, False),
            ),
        ):
            settings_cls.return_value.files_max_upload_size_mb = 0.00001
            with pytest.raises(HTTPException) as exc:
                await upload_file(
                    server_id="srv-cap",
                    path="",
                    file=upload,
                    query_bus=mock_qb,
                    _current_user={"permissions": ["admin:full"]},
                )
            assert exc.value.status_code == 413
            assert not (root / "huge.bin").exists()
            assert list(root.glob("*.tmp")) == []

    @pytest.mark.asyncio
    async def test_files_role_permissions_matrix(self, tmp_path: Path) -> None:
        root = tmp_path / "srv_perm"
        root.mkdir()
        (root / "eula.txt").write_text("eula=true")

        for uid in ("u_owner", "u_dev", "u_viewer", "u_outsider"):
            await seed_user(uid, uid, role=None)
        await seed_server("srv-perm", "Perm Server", root, owner_id="u_owner")
        await seed_membership("m_dev", "srv-perm", "u_dev", "dev")
        await seed_membership("m_view", "srv-perm", "u_viewer", "viewer")

        owner_h = await seed_api_key("u_owner", ["server:write"])
        dev_h = await seed_api_key("u_dev", ["server:write"])
        viewer_h = await seed_api_key("u_viewer", ["server:read"])
        outsider_h = await seed_api_key("u_outsider", ["server:read"])

        async with open_test_client() as client:
            assert (await client.get("/api/v1/servers/srv-perm/files")).status_code == 401
            for denied_h in (outsider_h, viewer_h):
                assert (
                    await client.get("/api/v1/servers/srv-perm/files", headers=denied_h)
                ).status_code == 403
                assert (
                    await client.get(
                        "/api/v1/servers/srv-perm/files/download",
                        params={"path": "eula.txt"},
                        headers=denied_h,
                    )
                ).status_code == 403
                assert (
                    await client.put(
                        "/api/v1/servers/srv-perm/files/content",
                        params={"path": "eula.txt"},
                        json={"content": "x"},
                        headers=denied_h,
                    )
                ).status_code == 403

            for allowed_h in (owner_h, dev_h):
                assert (
                    await client.get("/api/v1/servers/srv-perm/files", headers=allowed_h)
                ).status_code == 200
                assert (
                    await client.get(
                        "/api/v1/servers/srv-perm/files/content",
                        params={"path": "eula.txt"},
                        headers=allowed_h,
                    )
                ).status_code == 200

    @pytest.mark.asyncio
    async def test_create_only_rejects_existing_file_without_overwriting(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "srv_create_only"
        root.mkdir()
        (root / "existing.yml").write_text("original: true\n", encoding="utf-8")

        await seed_user("u_co", "u_co", role="admin")
        await seed_server("srv-co", "CreateOnly Server", root)
        headers = await seed_api_key("u_co", ["admin:full"])

        async with open_test_client() as client:
            # Creating an existing file with create_only=True must return 409 and preserve bytes
            conflict = await client.put(
                "/api/v1/servers/srv-co/files/content",
                params={"path": "existing.yml"},
                json={"content": "overwritten: true\n", "create_only": True},
                headers=headers,
            )
            assert conflict.status_code == 409
            assert conflict.json()["code"] == "FILE_ALREADY_EXISTS"
            assert (root / "existing.yml").read_text(encoding="utf-8") == "original: true\n"

            # Creating a brand-new file with create_only=True succeeds
            created = await client.put(
                "/api/v1/servers/srv-co/files/content",
                params={"path": "nested/brand_new.yml"},
                json={"content": "fresh: true\n", "create_only": True},
                headers=headers,
            )
            assert created.status_code == 200
            assert (root / "nested/brand_new.yml").read_text(encoding="utf-8") == "fresh: true\n"


class TestLocalFileSystemAtomicity:
    def test_atomic_write_fsync_short_writes_and_mode_preservation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fs = LocalFileSystem()
        dest = tmp_path / "config.txt"
        dest.write_text("initial", encoding="utf-8")
        if os.name == "posix":
            os.chmod(dest, 0o644)
        initial_mode = stat.S_IMODE(dest.stat().st_mode)

        events: list[str] = []
        real_fsync, real_replace, real_write = os.fsync, os.replace, os.write

        def rec_fsync(fd: int) -> None:
            events.append("fsync")
            real_fsync(fd)

        def rec_replace(src: str, dst: str) -> None:
            events.append("replace")
            real_replace(src, dst)

        def short_write(fd: int, data: memoryview) -> int:
            return real_write(fd, bytes(memoryview(data)[:3]))

        monkeypatch.setattr(os, "fsync", rec_fsync)
        monkeypatch.setattr(os, "replace", rec_replace)
        monkeypatch.setattr(os, "write", short_write)

        local_fs.write_text_atomic(str(dest), "héllo ☃ world")

        assert dest.read_bytes() == "héllo ☃ world".encode()
        assert stat.S_IMODE(dest.stat().st_mode) == initial_mode
        assert events.index("fsync") < events.index("replace")
        assert list(tmp_path.glob("*.tmp")) == []
        assert fs.exists(str(dest))

    def test_atomic_write_cleans_fd_and_preserves_original_on_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fs = LocalFileSystem()
        dest = tmp_path / "config.bin"
        dest.write_bytes(b"original")
        events: list[str] = []
        real_close, real_unlink = os.close, os.unlink

        monkeypatch.setattr(os, "close", lambda fd: (events.append("close"), real_close(fd))[1])
        monkeypatch.setattr(os, "unlink", lambda p: (events.append("unlink"), real_unlink(p))[1])
        monkeypatch.setattr(os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError("fsync boom")))

        with pytest.raises(OSError, match="fsync boom"):
            fs.write_binary_atomic(str(dest), b"new")

        assert dest.read_bytes() == b"original"
        assert list(tmp_path.glob("*.tmp")) == []
        assert events.index("close") < events.index("unlink")

        # Close failure never masks original write exception
        real_mkstemp = tempfile.mkstemp
        opened: list[int] = []

        def rec_mkstemp(*a, **kw):
            fd, p = real_mkstemp(*a, **kw)
            opened.append(fd)
            return fd, p

        def bad_close(fd: int) -> None:
            real_close(fd)
            if fd in opened:
                raise OSError("close boom")

        monkeypatch.setattr(tempfile, "mkstemp", rec_mkstemp)
        monkeypatch.setattr(os, "close", bad_close)
        monkeypatch.setattr(
            os, "write", lambda _fd, _d: (_ for _ in ()).throw(RuntimeError("write boom"))
        )
        with pytest.raises(RuntimeError, match="write boom"):
            fs.write_binary_atomic(str(dest), b"new")
        assert dest.read_bytes() == b"original"

    def test_delete_raises_on_persistent_permission_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = tmp_path / "locked.txt"
        target.write_text("locked")
        monkeypatch.setattr(
            Path, "unlink", lambda _self: (_ for _ in ()).throw(PermissionError("denied"))
        )
        with pytest.raises(PermissionError, match="File could not be completely removed"):
            LocalFileSystem().delete(str(target))
        assert target.exists()
