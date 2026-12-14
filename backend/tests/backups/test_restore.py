"""Tests for safe archive restore, two-tier restore, pending restores, and tar safety."""

from __future__ import annotations

import errno
import io
import json
import os
import tarfile
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.core.exceptions import InsufficientStorageError
from app.core.persistence.db import database
from app.modules.backup.application import restore_service as restore_module
from app.modules.backup.application.restore_service import (
    RestoreError,
    _atomic_replace_dir,
    _atomic_replace_file,
    _ensure_extract_space,
    _safe_extract_tar,
    _validate_tar_member_link,
    _validate_tar_member_name,
    consume_pending_restore,
    perform_safe_restore,
)
from app.modules.backup.application.two_tier_restore import (
    TwoTierRestoreError,
    restore_tier1_snapshot,
    restore_tier2_archive,
)
from app.modules.backup.domain.aggregate import BackupJob
from app.modules.backup.infrastructure.repository import SQLBackupRepository
from app.modules.backup.infrastructure.tier1_snapshot import create_tier1_snapshot
from app.modules.backup.infrastructure.tier2_archive import create_tier2_archive
from app.modules.shared.value_objects import BackupJobId, ServerId
from app.modules.storage.base import StorageBackend, StorageResult
from app.modules.storage.encryption import BackupEncryption
from app.modules.storage.local import LocalStorage
from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas
from app.modules.versioning.infrastructure.vault_crypto import MasterKek


class _FakeStorage(StorageBackend):
    def __init__(self) -> None:
        self._store: dict[str, bytes] = {}

    async def write(self, path: str, data: bytes) -> StorageResult:
        self._store[path] = data
        return StorageResult(path=path, size_bytes=len(data), checksum="")

    async def read(self, path: str) -> bytes:
        return self._store.get(path, b"")

    async def delete(self, path: str) -> bool:
        return self._store.pop(path, None) is not None

    async def exists(self, path: str) -> bool:
        return path in self._store

    async def list_files(self, prefix: str) -> list:
        del prefix
        return []

    async def info(self, path: str):
        del path
        return None

    async def copy(self, source: str, destination: str) -> StorageResult:
        data = await self.read(source)
        return await self.write(destination, data)


def _make_archive(source_dir: str, names: list[str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in names:
            tar.add(os.path.join(source_dir, name), arcname=name)
    return buf.getvalue()


def _raw_tar(members: list[tuple[str, bytes | None]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in members:
            info = tarfile.TarInfo(name=name)
            if data is None:
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _write(base: Path, rel: str, content: str = "") -> Path:
    path = base / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


async def _seed_job(
    backup_id: str,
    server_id: str,
    storage_path: str,
    size: int,
    checksum: str,
) -> None:
    async with database.session_factory() as session:
        repo = SQLBackupRepository(session)
        job = BackupJob.create(backup_id=BackupJobId(backup_id), server_id=ServerId(server_id))
        job.mark_completed(size_bytes=size, checksum=checksum, storage_path=storage_path)
        await repo.save_job(job)
        await session.commit()


async def _pending(server_id: str) -> tuple[str, datetime] | None:
    async with database.session_factory() as session:
        return await SQLBackupRepository(session).get_pending_restore(ServerId(server_id))


# ---------------------------------------------------------------------------
# Safe Archive Restore
# ---------------------------------------------------------------------------


class TestPerformSafeRestore:
    async def _build_artifact(
        self, source_dir: str, names: list[str]
    ) -> tuple[_FakeStorage, BackupEncryption, str, int, str]:
        encryption = BackupEncryption()
        encrypted = encryption.encrypt(_make_archive(source_dir, names))
        storage = _FakeStorage()
        path = "res-svc.tar.gz.enc"
        await storage.write(path, encrypted)
        return storage, encryption, path, len(encrypted), encryption.checksum(encrypted)

    async def test_swaps_present_dimensions_and_leaves_others(self, tmp_path: Path) -> None:
        server_dir = tmp_path / "server"
        _write(server_dir, "world/level.dat", "old-world")
        _write(server_dir, "world_nether/DIM1.dat", "old-nether")
        _write(server_dir, "plugins/p.jar", "keep-me")

        source = tmp_path / "src"
        _write(source, "world/level.dat", "new-world")
        _write(source, "world_nether/DIM1.dat", "new-nether")

        storage, encryption, path, size, checksum = await self._build_artifact(
            str(source), ["world", "world_nether"]
        )
        await _seed_job("res-svc-ok", "srv-1", path, size, checksum)

        restored = await perform_safe_restore(
            BackupJobId("res-svc-ok"), str(server_dir), storage=storage, encryption=encryption
        )
        assert restored == ["world", "world_nether"]
        assert (server_dir / "world" / "level.dat").read_text(encoding="utf-8") == "new-world"
        assert (server_dir / "world_nether" / "DIM1.dat").read_text(
            encoding="utf-8"
        ) == "new-nether"
        assert (server_dir / "plugins" / "p.jar").read_text(encoding="utf-8") == "keep-me"
        assert not (server_dir / "world.onx-old").exists()
        assert not (server_dir / "world.mcs-old").exists()

    async def test_stages_extraction_on_same_filesystem_as_server(self, tmp_path: Path) -> None:
        server_dir = tmp_path / "server"
        _write(server_dir, "world/level.dat", "old-world")
        source = tmp_path / "src"
        _write(source, "world/level.dat", "new-world")

        storage, encryption, path, size, checksum = await self._build_artifact(
            str(source), ["world"]
        )
        await _seed_job("res-svc-stage-fs", "srv-1", path, size, checksum)

        captured_dir: list[str] = []
        real_mkdtemp = tempfile.mkdtemp

        def _mkdtemp(*args, **kwargs):
            captured_dir.append(kwargs.get("dir") or "")
            return real_mkdtemp(*args, **kwargs)

        with patch(
            "app.modules.backup.application.restore_service.tempfile.mkdtemp",
            side_effect=_mkdtemp,
        ):
            restored = await perform_safe_restore(
                BackupJobId("res-svc-stage-fs"),
                str(server_dir),
                storage=storage,
                encryption=encryption,
            )

        assert restored == ["world"]
        assert (server_dir / "world" / "level.dat").read_text(encoding="utf-8") == "new-world"
        assert captured_dir == [os.path.dirname(os.path.abspath(str(server_dir)))]
        assert os.stat(captured_dir[0]).st_dev == os.stat(str(server_dir)).st_dev
        assert not list(tmp_path.glob("onx-restore-*"))
        assert not list(tmp_path.glob("mcs-restore-*"))

    async def test_custom_primary_world_and_level_name_selection(self, tmp_path: Path) -> None:
        server_dir = tmp_path / "server"
        _write(server_dir, "mypvp/level.dat", "old")
        source = tmp_path / "src"
        _write(source, "mypvp/level.dat", "new")
        storage, encryption, path, size, checksum = await self._build_artifact(
            str(source), ["mypvp"]
        )
        await _seed_job("res-svc-pvp", "srv-1", path, size, checksum)

        restored = await perform_safe_restore(
            BackupJobId("res-svc-pvp"),
            str(server_dir),
            base_world="mypvp",
            storage=storage,
            encryption=encryption,
        )
        assert restored == ["mypvp"]
        assert (server_dir / "mypvp" / "level.dat").read_text(encoding="utf-8") == "new"

        # server.properties level-name
        srv2 = tmp_path / "server2"
        _write(srv2, "server.properties", "motd=x\nlevel-name=mypvp\n")
        _write(srv2, "mypvp/level.dat", "old-custom")
        src2 = tmp_path / "src2"
        _write(src2, "mypvp/level.dat", "new-custom")
        st2, enc2, p2, sz2, cs2 = await self._build_artifact(str(src2), ["mypvp"])
        await _seed_job("res-svc-ln", "srv-1", p2, sz2, cs2)
        assert await perform_safe_restore(
            BackupJobId("res-svc-ln"), str(srv2), storage=st2, encryption=enc2
        ) == ["mypvp"]
        assert (srv2 / "mypvp" / "level.dat").read_text(encoding="utf-8") == "new-custom"

        # Traversal-shaped level-name falls back to default "world"
        srv3 = tmp_path / "server3"
        _write(srv3, "server.properties", "level-name=../escape\n")
        _write(srv3, "world/level.dat", "old-world")
        src3 = tmp_path / "src3"
        _write(src3, "world/level.dat", "new-world")
        st3, enc3, p3, sz3, cs3 = await self._build_artifact(str(src3), ["world"])
        await _seed_job("res-svc-ln-esc", "srv-1", p3, sz3, cs3)
        assert await perform_safe_restore(
            BackupJobId("res-svc-ln-esc"), str(srv3), storage=st3, encryption=enc3
        ) == ["world"]
        assert (srv3 / "world" / "level.dat").read_text(encoding="utf-8") == "new-world"
        assert not (tmp_path / "escape").exists()

    async def test_rejects_checksum_size_and_missing_artifact(self, tmp_path: Path) -> None:
        server_dir = tmp_path / "server"
        _write(server_dir, "world/level.dat", "old")
        source = tmp_path / "src"
        _write(source, "world/level.dat", "new")
        storage, encryption, path, size, checksum = await self._build_artifact(
            str(source), ["world"]
        )

        await _seed_job("res-bad-cs", "srv-1", path, size, "deadbeef")
        with pytest.raises(RestoreError, match="checksum"):
            await perform_safe_restore(
                BackupJobId("res-bad-cs"), str(server_dir), storage=storage, encryption=encryption
            )

        await _seed_job("res-bad-sz", "srv-1", path, size + 100, checksum)
        with pytest.raises(RestoreError, match="size"):
            await perform_safe_restore(
                BackupJobId("res-bad-sz"), str(server_dir), storage=storage, encryption=encryption
            )

        await _seed_job("res-miss", "srv-1", "gone.tar.gz.enc", 0, "x")
        with pytest.raises(RestoreError, match="missing"):
            await perform_safe_restore(
                BackupJobId("res-miss"),
                str(server_dir),
                storage=_FakeStorage(),
                encryption=encryption,
            )
        assert (server_dir / "world" / "level.dat").read_text(encoding="utf-8") == "old"

    async def test_swaps_plugins_configs_playerdata_and_full_archive(self, tmp_path: Path) -> None:
        # Plugins
        srv_plug = tmp_path / "srv_plug"
        _write(srv_plug, "plugins/old.jar", "old-plugin")
        _write(srv_plug, "world/level.dat", "keep-world")
        src_plug = tmp_path / "src_plug"
        _write(src_plug, "plugins/new.jar", "new-plugin")
        st, enc, p, sz, cs = await self._build_artifact(str(src_plug), ["plugins"])
        await _seed_job("res-plug", "srv-1", p, sz, cs)
        assert await perform_safe_restore(
            BackupJobId("res-plug"), str(srv_plug), storage=st, encryption=enc
        ) == ["plugins"]
        assert (srv_plug / "plugins" / "new.jar").read_text(encoding="utf-8") == "new-plugin"
        assert not (srv_plug / "plugins" / "old.jar").exists()
        assert (srv_plug / "world" / "level.dat").read_text(encoding="utf-8") == "keep-world"

        # Config files
        srv_cfg = tmp_path / "srv_cfg"
        _write(srv_cfg, "server.properties", "old-motd")
        _write(srv_cfg, "eula.txt", "old-eula")
        _write(srv_cfg, "world/level.dat", "keep-world")
        src_cfg = tmp_path / "src_cfg"
        _write(src_cfg, "server.properties", "new-motd")
        st, enc, p, sz, cs = await self._build_artifact(str(src_cfg), ["server.properties"])
        await _seed_job("res-cfg", "srv-1", p, sz, cs)
        assert await perform_safe_restore(
            BackupJobId("res-cfg"), str(srv_cfg), storage=st, encryption=enc
        ) == ["server.properties"]
        assert (srv_cfg / "server.properties").read_text(encoding="utf-8") == "new-motd"
        assert (srv_cfg / "eula.txt").read_text(encoding="utf-8") == "old-eula"

        # Playerdata namespace swaps only nested subfolder and skips missing dimension
        srv_pd = tmp_path / "srv_pd"
        _write(srv_pd, "world/level.dat", "old-level")
        _write(srv_pd, "world/playerdata/abc.dat", "old-pd")
        _write(srv_pd, "world_nether/DIM-1/region.dat", "old-nether")
        src_pd = tmp_path / "src_pd"
        _write(src_pd, "mcs_playerdata/world/playerdata/abc.dat", "new-pd")
        st, enc, p, sz, cs = await self._build_artifact(
            str(src_pd), ["mcs_playerdata/world/playerdata"]
        )
        await _seed_job("res-pd", "srv-1", p, sz, cs)
        assert await perform_safe_restore(
            BackupJobId("res-pd"), str(srv_pd), storage=st, encryption=enc
        ) == ["playerdata:world"]
        assert (srv_pd / "world" / "playerdata" / "abc.dat").read_text(encoding="utf-8") == "new-pd"
        assert (srv_pd / "world" / "level.dat").read_text(encoding="utf-8") == "old-level"

        srv_pd_skip = tmp_path / "srv_pd_skip"
        _write(srv_pd_skip, "world/level.dat", "keep-level")
        src_pd_skip = tmp_path / "src_pd_skip"
        _write(src_pd_skip, "mcs_playerdata/world_nether/playerdata/abc.dat", "orphan-pd")
        st, enc, p, sz, cs = await self._build_artifact(
            str(src_pd_skip), ["mcs_playerdata/world_nether/playerdata"]
        )
        await _seed_job("res-pd-skip", "srv-1", p, sz, cs)
        assert (
            await perform_safe_restore(
                BackupJobId("res-pd-skip"), str(srv_pd_skip), storage=st, encryption=enc
            )
            == []
        )
        assert not (srv_pd_skip / "world_nether").exists()

        # Full archive restores dims, plugins, configs together
        srv_full = tmp_path / "srv_full"
        _write(srv_full, "world/level.dat", "old")
        _write(srv_full, "plugins/old.jar", "old")
        src_full = tmp_path / "src_full"
        _write(src_full, "world/level.dat", "new-level")
        _write(src_full, "world_nether/DIM-1/region.dat", "new-nether")
        _write(src_full, "world_the_end/DIM1/region.dat", "new-end")
        _write(src_full, "plugins/new.jar", "new-plugin")
        _write(src_full, "server.properties", "new-motd")
        _write(src_full, "eula.txt", "new-eula")
        st, enc, p, sz, cs = await self._build_artifact(
            str(src_full),
            ["world", "world_nether", "world_the_end", "plugins", "server.properties", "eula.txt"],
        )
        await _seed_job("res-full", "srv-1", p, sz, cs)
        restored_full = await perform_safe_restore(
            BackupJobId("res-full"), str(srv_full), storage=st, encryption=enc
        )
        assert set(restored_full) == {
            "world",
            "world_nether",
            "world_the_end",
            "plugins",
            "server.properties",
            "eula.txt",
        }
        assert (srv_full / "eula.txt").read_text(encoding="utf-8") == "new-eula"

    async def test_enospc_mid_restore_rolls_back_applied_dimensions(self, tmp_path: Path) -> None:
        server_dir = tmp_path / "server"
        _write(server_dir, "world/level.dat", "old-world")
        _write(server_dir, "world_nether/DIM1.dat", "old-nether")
        source = tmp_path / "src"
        _write(source, "world/level.dat", "new-world")
        _write(source, "world_nether/DIM1.dat", "new-nether")
        storage, encryption, path, size, checksum = await self._build_artifact(
            str(source), ["world", "world_nether"]
        )
        await _seed_job("res-svc-enospc", "srv-1", path, size, checksum)

        real_replace = restore_module._atomic_replace_dir
        applied: list[str] = []

        def flaky_replace(src: str, dst: str, backup_dir: str | None = None) -> str | None:
            if applied:
                raise OSError(errno.ENOSPC, "injected disk full")
            applied.append(dst)
            return real_replace(src, dst, backup_dir)

        with (
            patch.object(restore_module, "_atomic_replace_dir", side_effect=flaky_replace),
            pytest.raises(InsufficientStorageError) as excinfo,
        ):
            await perform_safe_restore(
                BackupJobId("res-svc-enospc"),
                str(server_dir),
                storage=storage,
                encryption=encryption,
            )

        assert excinfo.value.http_status == 507
        assert applied == [os.path.join(str(server_dir), "world")]
        assert (server_dir / "world" / "level.dat").read_text(encoding="utf-8") == "old-world"
        assert (server_dir / "world_nether" / "DIM1.dat").read_text(
            encoding="utf-8"
        ) == "old-nether"

    async def test_trailing_dot_member_fails_closed_before_live_dir_changes(
        self, tmp_path: Path
    ) -> None:
        server_dir = tmp_path / "server"
        _write(server_dir, "world/level.dat", "old-world")
        source = tmp_path / "src"
        _write(source, "world/level.dat", "new-world")

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            tar.add(os.path.join(str(source), "world"), arcname="world")
            info = tarfile.TarInfo(name="plugins/bad.yml.")
            info.size = 3
            tar.addfile(info, io.BytesIO(b"bad"))

        encryption = BackupEncryption()
        encrypted = encryption.encrypt(buf.getvalue())
        storage = _FakeStorage()
        await storage.write("bad-member.tar.gz.enc", encrypted)
        await _seed_job(
            "res-bad-member",
            "srv-1",
            "bad-member.tar.gz.enc",
            len(encrypted),
            encryption.checksum(encrypted),
        )

        with pytest.raises(
            RestoreError, match="Unsafe or trailing-dot/space member path in backup archive"
        ):
            await perform_safe_restore(
                BackupJobId("res-bad-member"),
                str(server_dir),
                storage=storage,
                encryption=encryption,
            )

        assert (server_dir / "world" / "level.dat").read_text(encoding="utf-8") == "old-world"
        assert not (server_dir / "plugins").exists()
        assert not list(tmp_path.glob("onx-restore-*"))


class TestConsumePendingRestore:
    async def test_no_pending_and_apply_and_failure_cleanup(self, tmp_path: Path) -> None:
        assert await consume_pending_restore("srv-none", str(tmp_path)) is None

        server_dir = tmp_path / "server"
        _write(server_dir, "world/level.dat", "old")
        source = tmp_path / "src"
        _write(source, "world/level.dat", "new")
        encryption = BackupEncryption()
        encrypted = encryption.encrypt(_make_archive(str(source), ["world"]))
        storage = _FakeStorage()
        await storage.write("ready.tar.gz.enc", encrypted)
        await _seed_job(
            "res-consume-ok",
            "srv-consume",
            "ready.tar.gz.enc",
            len(encrypted),
            encryption.checksum(encrypted),
        )

        async with database.session_factory() as session:
            await SQLBackupRepository(session).upsert_pending_restore(
                ServerId("srv-consume"), BackupJobId("res-consume-ok"), datetime.now(UTC)
            )
            await session.commit()

        with (
            patch(
                "app.modules.backup.application.restore_service.build_storage_backend",
                return_value=storage,
            ),
            patch(
                "app.modules.backup.application.restore_service.build_backup_encryption",
                return_value=encryption,
            ),
        ):
            assert await consume_pending_restore("srv-consume", str(server_dir)) == "res-consume-ok"
        assert (server_dir / "world" / "level.dat").read_text(encoding="utf-8") == "new"
        assert await _pending("srv-consume") is None

        # Failure clears pending row and raises RestoreError
        await _seed_job("res-consume-fail", "srv-consume-fail", "missing.tar.gz.enc", 10, "zzz")
        async with database.session_factory() as session:
            await SQLBackupRepository(session).upsert_pending_restore(
                ServerId("srv-consume-fail"), BackupJobId("res-consume-fail"), datetime.now(UTC)
            )
            await session.commit()
        with (
            patch(
                "app.modules.backup.application.restore_service.build_storage_backend",
                return_value=_FakeStorage(),
            ),
            patch(
                "app.modules.backup.application.restore_service.build_backup_encryption",
                return_value=BackupEncryption(),
            ),
            pytest.raises(RestoreError),
        ):
            await consume_pending_restore("srv-consume-fail", str(server_dir))
        assert await _pending("srv-consume-fail") is None


# ---------------------------------------------------------------------------
# Preflight Disk Space, Safe Tar Extract, & Atomic Swap
# ---------------------------------------------------------------------------


class TestTarSafetyAndAtomicSwap:
    def _tar_with_size(self, size: int) -> tarfile.TarFile:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            info = tarfile.TarInfo(name="world/level.dat")
            info.size = size
            tar.addfile(info, io.BytesIO(b"x" * size))
        buf.seek(0)
        return tarfile.open(fileobj=buf, mode="r:gz")

    def test_extract_space_uses_disk_usage_and_raises_507(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _forbidden(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("os.statvfs must not be used directly")

        calls: list[str] = []
        monkeypatch.setattr(os, "statvfs", _forbidden, raising=False)
        monkeypatch.setattr(
            restore_module.shutil,
            "disk_usage",
            lambda path: calls.append(str(path)) or SimpleNamespace(free=10**12),
        )
        with self._tar_with_size(1) as tar:
            _ensure_extract_space(str(tmp_path), tar)
        assert calls == [str(tmp_path)]

        monkeypatch.setattr(
            restore_module.shutil, "disk_usage", lambda _p: SimpleNamespace(free=1000)
        )
        with self._tar_with_size(1000) as tar, pytest.raises(InsufficientStorageError) as exc:
            _ensure_extract_space(str(tmp_path), tar)
        assert exc.value.http_status == 507
        assert exc.value.details == {"needed_bytes": 1000, "free_bytes": 1000}

        def _raise_os(_path: str):
            raise OSError(errno.ENOENT, "missing mount")

        monkeypatch.setattr(restore_module.shutil, "disk_usage", _raise_os)
        with self._tar_with_size(1000) as tar:
            _ensure_extract_space(str(tmp_path), tar)

    @pytest.mark.parametrize(
        ("member_name", "is_symlink", "linkname", "match"),
        [
            ("../../evil.txt", False, "", "Path traversal detected in backup archive"),
            ("/etc/passwd", False, "", "Path traversal detected in backup archive"),
            (
                "symlink_escape",
                True,
                "../../some_system_file",
                "Symlink traversal detected in backup archive",
            ),
        ],
    )
    def test_tar_slip_traversal_rejected(
        self,
        tmp_path: Path,
        member_name: str,
        is_symlink: bool,
        linkname: str,
        match: str,
    ) -> None:
        target_dir = tmp_path / "extract_target"
        target_dir.mkdir()
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            info = tarfile.TarInfo(name=member_name)
            if is_symlink:
                info.type = tarfile.SYMTYPE
                info.linkname = linkname
                tar.addfile(info)
            else:
                info.size = 4
                tar.addfile(info, io.BytesIO(b"evil"))

        buf.seek(0)
        with (
            tarfile.open(fileobj=buf, mode="r:gz") as tar,
            pytest.raises(RestoreError, match=match),
        ):
            _safe_extract_tar(tar, str(target_dir))
        assert not (tmp_path / "evil.txt").exists()

    @pytest.mark.parametrize(
        "bad_name",
        ["plugins/bad.yml.", "plugins/bad./ok.yml", "plugins/bad.yml ", "plugins/bad /ok.yml"],
    )
    def test_rejects_trailing_dot_or_space_members(self, tmp_path: Path, bad_name: str) -> None:
        target_dir = tmp_path / "extract_target"
        target_dir.mkdir()
        payload = _raw_tar([(bad_name, b"bad")])
        with (
            tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tar,
            pytest.raises(
                RestoreError, match="Unsafe or trailing-dot/space member path in backup archive"
            ),
        ):
            _safe_extract_tar(tar, str(target_dir))
        assert list(target_dir.iterdir()) == []

    def test_rejects_backslash_and_nul_member_names(self, tmp_path: Path) -> None:
        target_dir = tmp_path / "extract_target"
        target_dir.mkdir()
        payload = _raw_tar([("plugins/evil\\name.yml", b"bad")])
        with (
            tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tar,
            pytest.raises(RestoreError, match="Unsafe member path"),
        ):
            _safe_extract_tar(tar, str(target_dir))
        with pytest.raises(RestoreError, match="Unsafe member path"):
            _validate_tar_member_name(tarfile.TarInfo(name="plugins/evil\x00name.yml"))

    @pytest.mark.parametrize("root_name", [".", "./"])
    def test_benign_root_directory_and_regular_file_root_rejection(
        self, tmp_path: Path, root_name: str
    ) -> None:
        target_dir = tmp_path / "extract_target"
        target_dir.mkdir()
        payload = _raw_tar([(root_name, None), ("plugins/ok.yml", b"ok")])
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tar:
            _safe_extract_tar(tar, str(target_dir))
        assert (target_dir / "plugins" / "ok.yml").read_bytes() == b"ok"

        bad_root = _raw_tar([(".", b"not-a-directory")])
        with (
            tarfile.open(fileobj=io.BytesIO(bad_root), mode="r:gz") as tar,
            pytest.raises(
                RestoreError, match="Unsafe or trailing-dot/space member path in backup archive"
            ),
        ):
            _safe_extract_tar(tar, str(tmp_path / "extract2"))

    def test_link_validation_rules(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # Allowed relative symlink & root-relative hardlink inside root
        sym_ok = tarfile.TarInfo(name="config/link.yml")
        sym_ok.type = tarfile.SYMTYPE
        sym_ok.linkname = "../plugins/ok.yml"
        _validate_tar_member_link(sym_ok)

        hard_ok = tarfile.TarInfo(name="plugins/a/b/hard.yml")
        hard_ok.type = tarfile.LNKTYPE
        hard_ok.linkname = "world/level.dat"
        _validate_tar_member_link(hard_ok)

        # Rejected trailing dot/space, collapsing bad segment, empty/dot targets, hardlink escape
        for ltype, lname in [
            (tarfile.SYMTYPE, "../plugins/bad."),
            (tarfile.SYMTYPE, "../plugins/bad "),
            (tarfile.LNKTYPE, "../plugins/bad."),
            (tarfile.SYMTYPE, "bad./../ok.yml"),
        ]:
            m = tarfile.TarInfo(name="plugins/a/link.yml")
            m.type = ltype
            m.linkname = lname
            with pytest.raises(
                RestoreError, match="Unsafe or trailing-dot/space link target in backup archive"
            ):
                _validate_tar_member_link(m)

        for empty_name in ("", "."):
            m = tarfile.TarInfo(name="plugins/a/link.yml")
            m.type = tarfile.SYMTYPE
            m.linkname = empty_name
            with pytest.raises(RestoreError, match="Unsafe or empty link target in backup archive"):
                _validate_tar_member_link(m)

        # Link validation must never use os.path.abspath (strips trailing dots on Windows)
        class _PathProxy:
            def __getattr__(self, name: str):
                return getattr(os.path, name)

            def abspath(self, _path: object) -> str:
                raise AssertionError("os.path.abspath must not be used for link validation")

        class _OsProxy:
            def __init__(self) -> None:
                self.path = _PathProxy()

            def __getattr__(self, name: str):
                return getattr(os, name)

        sym_bad = tarfile.TarInfo(name="plugins/a/link.yml")
        sym_bad.type = tarfile.SYMTYPE
        sym_bad.linkname = "../plugins/bad."
        with (
            patch.object(restore_module, "os", _OsProxy()),
            pytest.raises(
                RestoreError, match="Unsafe or trailing-dot/space link target in backup archive"
            ),
        ):
            _validate_tar_member_link(sym_bad)

        # Hardlink escaping root rejected
        target_dir = tmp_path / "extract_hard"
        target_dir.mkdir()
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            info = tarfile.TarInfo(name="plugins/a/b/hard.yml")
            info.type = tarfile.LNKTYPE
            info.linkname = "../ok.yml"
            tar.addfile(info)
        with (
            tarfile.open(fileobj=io.BytesIO(buf.getvalue()), mode="r:gz") as tar,
            pytest.raises(RestoreError, match="Symlink traversal detected in backup archive"),
        ):
            _safe_extract_tar(tar, str(target_dir))

        # Windows cross-drive commonpath ValueError raises RestoreError
        def _raise_drive(_paths: object) -> str:
            raise ValueError("Paths don't have the same drive")

        monkeypatch.setattr(os.path, "commonpath", _raise_drive)
        with (
            tarfile.open(
                fileobj=io.BytesIO(_raw_tar([("plugins/ok.yml", b"ok")])), mode="r:gz"
            ) as tar,
            pytest.raises(RestoreError, match="Path traversal detected in backup archive"),
        ):
            _safe_extract_tar(tar, str(target_dir))

    def test_atomic_replace_file_and_dir_use_uuid_and_clean_src(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        src_file = tmp_path / "src.txt"
        src_file.write_text("hello", encoding="utf-8")
        dst_file = tmp_path / "dst.txt"

        replaced: list[tuple[str, str]] = []
        real_replace = os.replace

        def tracked_replace(src_p, dst_p):
            replaced.append((src_p, dst_p))
            return real_replace(src_p, dst_p)

        monkeypatch.setattr(os, "replace", tracked_replace)
        _atomic_replace_file(str(src_file), str(dst_file))
        assert len(replaced) == 1
        assert len(os.path.basename(replaced[0][0])) > 32
        assert dst_file.read_text(encoding="utf-8") == "hello"

        replaced.clear()
        src_dir = tmp_path / "src_dir"
        src_dir.mkdir()
        (src_dir / "data.txt").write_text("restored data", encoding="utf-8")
        dst_dir = tmp_path / "target_dir" / "live"
        dst_dir.parent.mkdir()
        dst_dir.mkdir()
        (dst_dir / "data.txt").write_text("old data", encoding="utf-8")

        _atomic_replace_dir(str(src_dir), str(dst_dir))
        assert (dst_dir / "data.txt").read_text(encoding="utf-8") == "restored data"
        assert not src_dir.exists()
        assert any(".stage" in s for s, _ in replaced)


# ---------------------------------------------------------------------------
# Two-Tier Restore (Tier-1 Snapshot & Tier-2 Archive)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(os.name != "posix", reason="ArtifactCas requires POSIX")
class TestTwoTierRestore:
    def _seed_server(self, server_dir: Path, cas: ArtifactCas) -> str:
        (server_dir / "world").mkdir(parents=True, exist_ok=True)
        (server_dir / "world" / "level.dat").write_bytes(b"original-world")
        (server_dir / "ops.json").write_text('[{"name":"orig"}]', encoding="utf-8")
        (server_dir / "server.properties").write_text("motd=Original\n", encoding="utf-8")
        (server_dir / "mods").mkdir(exist_ok=True)
        (server_dir / "mods" / "keep.jar").write_bytes(b"class-a-jar")
        user_sha = cas.put_bytes(b"user-jar-bytes")
        (server_dir / "onx-jars.lock.json").write_text(
            json.dumps(
                {"files": [{"path": "mods/user.jar", "sha256": user_sha, "origin": "user"}]}
            ),
            encoding="utf-8",
        )
        return user_sha

    async def test_tier1_and_tier2_restore_roundtrip_and_cas_repopulation(
        self, tmp_path: Path
    ) -> None:
        server_dir = tmp_path / "srv"
        snaps_root = tmp_path / "snaps"
        cas = ArtifactCas(tmp_path / "cas")
        storage = LocalStorage(str(tmp_path / "backups"))
        kek = MasterKek(kek_version=1, key_bytes=b"\x55" * 32)
        user_sha = self._seed_server(server_dir, cas)

        t1 = await create_tier1_snapshot(
            server_id="srv-1", server_dir=server_dir, snapshots_root=snaps_root, backup_id="t1-good"
        )
        t2 = await create_tier2_archive(
            server_id="srv-1",
            server_dir=server_dir,
            backup_id="t2-good",
            storage=storage,
            archive_format="tar.zst",
            include_cas_jars=True,
            kek=kek,
            cas=cas,
        )

        (server_dir / "world" / "level.dat").write_bytes(b"corrupted-world")
        (server_dir / "ops.json").write_text("[]", encoding="utf-8")
        (server_dir / "server.properties").write_text("motd=Mutated\n", encoding="utf-8")

        r1 = await restore_tier1_snapshot(
            server_id="srv-1",
            server_dir=server_dir,
            snapshot_dir=Path(t1.snapshot_dir),
            backup_id="t1-good",
        )
        assert r1.tier == "tier_1"
        assert (server_dir / "world" / "level.dat").read_bytes() == b"original-world"
        assert (server_dir / "mods" / "keep.jar").read_bytes() == b"class-a-jar"

        (server_dir / "world" / "level.dat").write_bytes(b"mutated-2")
        fresh_cas = ArtifactCas(tmp_path / "cas2")
        r2 = await restore_tier2_archive(
            server_id="srv-1",
            server_dir=server_dir,
            storage_path=t2.storage_path,
            backup_id="t2-good",
            storage=storage,
            expected_checksum=t2.checksum,
            kek=kek,
            cas=fresh_cas,
        )
        assert r2.tier == "tier_2" and r2.cas_blobs_restored == 1
        assert fresh_cas.has(user_sha)
        assert (server_dir / "world" / "level.dat").read_bytes() == b"original-world"
        assert (server_dir / "server.properties").read_text(encoding="utf-8") == "motd=Original\n"

    async def test_tier2_rejects_path_escape_symlinks_and_swap_rollback(
        self, tmp_path: Path
    ) -> None:
        server_dir = tmp_path / "srv"
        self._seed_server(server_dir, ArtifactCas(tmp_path / "cas"))

        evil_tar = tmp_path / "evil.tar.gz"
        with tarfile.open(evil_tar, "w:gz") as tf:
            info = tarfile.TarInfo(name="../escape.txt")
            info.size = 4
            tf.addfile(info, io.BytesIO(b"evil"))
        with pytest.raises(TwoTierRestoreError, match="Invalid path|unsafe|escape|Corrupt"):
            await restore_tier2_archive(
                server_id="srv-1",
                server_dir=server_dir,
                storage_path=str(evil_tar),
                backup_id="b-evil",
            )
        assert not (tmp_path / "escape.txt").exists()

        sym_tar = tmp_path / "sym.tar.gz"
        with tarfile.open(sym_tar, "w:gz") as tf:
            info = tarfile.TarInfo(name="triad/class_e/world/link")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            tf.addfile(info)
        with pytest.raises(TwoTierRestoreError, match="unsafe link"):
            await restore_tier2_archive(
                server_id="srv-1",
                server_dir=server_dir,
                storage_path=str(sym_tar),
                backup_id="b-sym",
            )

        t1 = await create_tier1_snapshot(
            server_id="srv-1",
            server_dir=server_dir,
            snapshots_root=tmp_path / "snaps",
            backup_id="t1-swapfail",
        )
        with (
            patch(
                "app.modules.backup.application.two_tier_restore.swap_directories",
                side_effect=OSError("disk error during swap"),
            ),
            pytest.raises(TwoTierRestoreError, match="disk error"),
        ):
            await restore_tier1_snapshot(
                server_id="srv-1",
                server_dir=server_dir,
                snapshot_dir=Path(t1.snapshot_dir),
                backup_id="t1-swapfail",
            )
        assert (server_dir / "world" / "level.dat").read_bytes() == b"original-world"


@pytest.mark.asyncio
async def test_pre_restore_rollback_copy_off_loop_and_stopped_stale_external_id(
    tmp_path: Path,
) -> None:
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from app.core.event_bus import EventBus
    from app.core.persistence.db import database
    from app.modules.backup.application.commands.restore_backup import (
        RestoreBackupCommand,
        RestoreBackupHandler,
    )
    from app.modules.backup.application.two_tier_restore import cleanup_pre_restore_backups
    from app.modules.backup.domain.aggregate import BackupJob
    from app.modules.backup.infrastructure.repository import SQLBackupRepository
    from app.modules.server.domain.aggregate import Server
    from app.modules.server.domain.value_objects import (
        JavaArguments,
        LocationType,
        MemoryAllocation,
        PortNumber,
        ServerDeployment,
        ServerProperties,
        ServerType,
    )
    from app.modules.server.infrastructure.models import ServerModel
    from app.modules.server.infrastructure.providers.base import ServerRuntimeStatus
    from app.modules.server.infrastructure.repository import SQLServerRepository
    from app.modules.shared.value_objects import BackupJobId, MinecraftVersion, ServerId

    server_dir = tmp_path / "servers" / "srv-pre"
    (server_dir / "world").mkdir(parents=True)
    (server_dir / "world" / "level.dat").write_bytes(b"v1-original")
    (server_dir / "server.properties").write_text("motd=V1\n", encoding="utf-8")

    snap = await create_tier1_snapshot(
        server_id="srv-pre",
        server_dir=server_dir,
        snapshots_root=tmp_path / "snaps",
        backup_id="bak-v1",
    )
    (server_dir / "world" / "level.dat").write_bytes(b"v2-before-restore")

    with patch(
        "app.modules.backup.application.two_tier_restore.asyncio.to_thread",
        wraps=asyncio.to_thread,
    ) as spy_to_thread:
        res = await restore_tier1_snapshot(
            server_id="srv-pre",
            server_dir=server_dir,
            snapshot_dir=Path(snap.snapshot_dir),
            backup_id="bak-v1",
        )
        assert spy_to_thread.await_count >= 1

    assert res.restored_files >= 1
    assert (server_dir / "world" / "level.dat").read_bytes() == b"v1-original"

    retained = list((tmp_path / "servers").glob(".onx-pre-restore-srv-pre-*"))
    assert len(retained) == 1
    assert (retained[0] / "world" / "level.dat").read_bytes() == b"v2-before-restore"
    assert cleanup_pre_restore_backups("srv-pre", server_dir) == 1
    assert list((tmp_path / "servers").glob(".onx-pre-restore-srv-pre-*")) == []

    # Stopped server with stale external_id restores immediately rather than deferring
    assert database._session_factory is not None
    async with database._session_factory() as sess:
        srv = Server.create(
            server_id=ServerId("srv-stale"),
            name="Stale",
            server_type=ServerType.PAPER,
            minecraft_version=MinecraftVersion.parse("1.21.1"),
            memory=MemoryAllocation(1024, 2048),
            java_args=JavaArguments(),
            properties=ServerProperties(port=PortNumber(25565)),
            deployment=ServerDeployment(
                location_type=LocationType.LOCAL,
                root_path=str(tmp_path / "servers" / "srv-stale"),
                working_directory=".",
            ),
        )
        srv.start()
        srv.mark_running(pid=999999, port=25565, external_id="onx-stale-container")
        srv.stop(reason="test")
        srv.mark_stopped()
        srv.collect_events()
        await SQLServerRepository(sess).save(srv)
        row = await sess.get(ServerModel, "srv-stale")
        assert row is not None
        row.external_id = "onx-stale-container"
        job = BackupJob.create(backup_id=BackupJobId("bak-stale"), server_id=ServerId("srv-stale"))
        job.mark_completed(size_bytes=123, checksum="abc", storage_path="bak.tar.gz.enc")
        await SQLBackupRepository(sess).save_job(job)
        await sess.commit()

    fake_provider = MagicMock()
    fake_provider.status = AsyncMock(return_value=ServerRuntimeStatus.STOPPED)
    with (
        patch(
            "app.modules.server.infrastructure.providers.provider_factory.get",
            return_value=fake_provider,
        ),
        patch(
            "app.modules.backup.application.commands.restore_backup._port_is_listening",
            return_value=False,
        ),
        patch(
            "app.modules.backup.application.commands.restore_backup.perform_safe_restore",
            AsyncMock(return_value=["world"]),
        ),
    ):
        cmd_res = await RestoreBackupHandler(EventBus()).handle(
            RestoreBackupCommand(backup_id="bak-stale")
        )
    assert cmd_res.success is True and cmd_res.data["deferred"] is False


# ---------------------------------------------------------------------------
# Restore fault matrix
# ---------------------------------------------------------------------------


def _make_test_host_layout(base: Path) -> object:
    from app.core.host_state import HostStateLayout

    root = base / "host-state"
    layout = HostStateLayout(
        root=root,
        server_meta=root / "server-meta",
        class_c_vault=root / "class-c-vault",
        quarantine=root / "quarantine",
        lec=root / "lec",
        cas=root / "cas",
        repos=root / "repos",
        locks=root / "locks",
        journal=root / "journal",
        data_templates=root / "data-templates",
    )
    for d in (
        layout.root,
        layout.server_meta,
        layout.class_c_vault,
        layout.quarantine,
        layout.lec,
        layout.cas,
        layout.repos,
        layout.locks,
        layout.journal,
    ):
        d.mkdir(parents=True, exist_ok=True)
    return layout


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory swap and markers required")
class TestTwoTierRestoreFaultMatrix:
    def _seed(self, server_dir: Path, sentinel: bytes) -> None:
        (server_dir / "world").mkdir(parents=True, exist_ok=True)
        (server_dir / "world" / "level.dat").write_bytes(sentinel)
        (server_dir / "server.properties").write_text("motd=Seed\n", encoding="utf-8")

    @pytest.mark.asyncio
    async def test_fault_at_prepared_write_enospc_preserves_live_and_cleans_staging(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.versioning.infrastructure.directory_swap import (
            PHASE_PREPARED,
            DirectorySwapJournal,
        )

        servers_root = tmp_path / "servers"
        server_dir = servers_root / "srv-prep"
        self._seed(server_dir, b"BACKUP-TARGET-SENTINEL")
        snap = await create_tier1_snapshot(
            server_id="srv-prep",
            server_dir=server_dir,
            snapshots_root=tmp_path / "snaps",
            backup_id="b-prep",
        )
        live_sentinel = b"CURRENT-LIVE-SENTINEL-MUST-SURVIVE"
        (server_dir / "world" / "level.dat").write_bytes(live_sentinel)

        real_write = DirectorySwapJournal.write

        def fail_on_prepared(self_j: DirectorySwapJournal, rec: object) -> None:
            if rec.phase == PHASE_PREPARED:
                raise OSError(errno.ENOSPC, "No space left on device")
            real_write(self_j, rec)

        monkeypatch.setattr(DirectorySwapJournal, "write", fail_on_prepared)

        with pytest.raises(TwoTierRestoreError, match="No space left on device"):
            await restore_tier1_snapshot(
                server_id="srv-prep",
                server_dir=server_dir,
                snapshot_dir=Path(snap.snapshot_dir),
                backup_id="b-prep",
            )

        assert (server_dir / "world" / "level.dat").read_bytes() == live_sentinel
        assert list(servers_root.glob(".onx-restore-stage-srv-prep-*")) == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tier", ["tier_1", "tier_2"])
    async def test_fault_at_swap_completed_real_exchange_enospc_preserves_old_live_and_recovers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tier: str
    ) -> None:
        """Recover from ENOSPC after a real Linux RENAME_EXCHANGE swap."""
        from app.modules.versioning.application.refresh_recovery import (
            RefreshStartupReconciler,
        )
        from app.modules.versioning.infrastructure.directory_swap import (
            PHASE_SWAP_COMPLETED,
            ROLE_LIVE_PREIMAGE,
            ROLE_STAGED_REPLACEMENT,
            DirectorySwapJournal,
            read_tree_identity_marker,
            rename_exchange,
        )

        # Verify kernel/fs supports real RENAME_EXCHANGE on tmp_path
        probe_a = tmp_path / "probe-a"
        probe_b = tmp_path / "probe-b"
        probe_a.mkdir()
        probe_b.mkdir()
        if not rename_exchange(probe_a, probe_b):
            pytest.skip("Filesystem does not support real RENAME_EXCHANGE")

        layout = _make_test_host_layout(tmp_path)
        servers_root = tmp_path / "servers"
        server_id = f"srv-p002-{tier.replace('_', '')}"
        server_dir = servers_root / server_id
        backup_sentinel = b"RESTORE-TARGET-BYTES-V1"
        prior_live_sentinel = b"PRIOR-LIVE-WORLD-BYTES-DO-NOT-DELETE"
        self._seed(server_dir, backup_sentinel)

        journal_dir = layout.journal / server_id
        if tier == "tier_1":
            snap = await create_tier1_snapshot(
                server_id=server_id,
                server_dir=server_dir,
                snapshots_root=tmp_path / "snaps",
                backup_id="b-p002",
            )
            t2 = None
            storage = None
            kek = None
        else:
            snap = None
            storage = LocalStorage(str(tmp_path / "backups"))
            kek = MasterKek(kek_version=1, key_bytes=b"\x33" * 32)
            t2 = await create_tier2_archive(
                server_id=server_id,
                server_dir=server_dir,
                backup_id="b-p002",
                storage=storage,
                archive_format="tar.gz",
                include_cas_jars=False,
                kek=kek,
            )

        (server_dir / "world" / "level.dat").write_bytes(prior_live_sentinel)

        real_write = DirectorySwapJournal.write
        fault_active = True

        def fail_on_swap_completed(self_j: DirectorySwapJournal, rec: object) -> None:
            if fault_active and rec.phase == PHASE_SWAP_COMPLETED:
                raise OSError(errno.ENOSPC, "No space left on device")
            real_write(self_j, rec)

        monkeypatch.setattr(DirectorySwapJournal, "write", fail_on_swap_completed)

        with pytest.raises(TwoTierRestoreError, match="No space left on device"):
            if tier == "tier_1":
                assert snap is not None
                await restore_tier1_snapshot(
                    server_id=server_id,
                    server_dir=server_dir,
                    snapshot_dir=Path(snap.snapshot_dir),
                    backup_id="b-p002",
                    journal_dir=journal_dir,
                    exchange_supported=True,
                )
            else:
                assert t2 is not None
                await restore_tier2_archive(
                    server_id=server_id,
                    server_dir=server_dir,
                    storage_path=t2.storage_path,
                    backup_id="b-p002",
                    storage=storage,
                    expected_checksum=t2.checksum,
                    kek=kek,
                    journal_dir=journal_dir,
                    exchange_supported=True,
                )

        # Exchange happened: live now has the backup target, AND the old live
        # tree at staging MUST NOT have been deleted by the exception handler!
        assert (server_dir / "world" / "level.dat").read_bytes() == backup_sentinel
        live_marker = read_tree_identity_marker(server_dir)
        assert live_marker is not None and live_marker.role == ROLE_STAGED_REPLACEMENT

        staged_dirs = list(servers_root.glob(f".onx-restore-stage-{server_id}-*"))
        assert len(staged_dirs) == 1, "Previous live tree was deleted after exchange!"
        old_live_at_staging = staged_dirs[0]
        assert (old_live_at_staging / "world" / "level.dat").read_bytes() == prior_live_sentinel
        old_marker = read_tree_identity_marker(old_live_at_staging)
        assert old_marker is not None and old_marker.role == ROLE_LIVE_PREIMAGE

        # Clear ENOSPC fault and run startup recovery TWICE (must be idempotent)
        fault_active = False
        reconciler = RefreshStartupReconciler(layout, servers_data_dir=servers_root)
        first = await reconciler.reconcile()
        assert server_id in first.recovered_swaps
        assert first.fenced_servers == ()
        assert first.errors == ()

        second = await reconciler.reconcile()
        assert second.recovered_swaps == ()
        assert second.fenced_servers == ()
        assert second.errors == ()

        journal_record = DirectorySwapJournal(journal_dir / "restore-b-p002.json").read()
        assert journal_record is not None
        assert journal_record.phase == PHASE_SWAP_COMPLETED
        assert journal_record.used_exchange is True
        assert (server_dir / "world" / "level.dat").read_bytes() == backup_sentinel
        assert (old_live_at_staging / "world" / "level.dat").read_bytes() == prior_live_sentinel

    @pytest.mark.asyncio
    async def test_fault_at_swap_completed_forced_fallback_preserves_prev_and_recovers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.versioning.application.refresh_recovery import (
            RefreshStartupReconciler,
        )
        from app.modules.versioning.infrastructure.directory_swap import (
            PHASE_SWAP_COMPLETED,
            DirectorySwapJournal,
        )

        layout = _make_test_host_layout(tmp_path)
        servers_root = tmp_path / "servers"
        server_id = "srv-fb-comp"
        server_dir = servers_root / server_id
        backup_sentinel = b"FALLBACK-TARGET-V1"
        prior_sentinel = b"FALLBACK-PRIOR-LIVE-BYTES"
        self._seed(server_dir, backup_sentinel)

        snap = await create_tier1_snapshot(
            server_id=server_id,
            server_dir=server_dir,
            snapshots_root=tmp_path / "snaps",
            backup_id="b-fb",
        )
        (server_dir / "world" / "level.dat").write_bytes(prior_sentinel)

        real_write = DirectorySwapJournal.write
        fault_active = True

        def fail_on_completed(self_j: DirectorySwapJournal, rec: object) -> None:
            if fault_active and rec.phase == PHASE_SWAP_COMPLETED:
                raise OSError(errno.ENOSPC, "No space left on device")
            real_write(self_j, rec)

        monkeypatch.setattr(DirectorySwapJournal, "write", fail_on_completed)

        # Write journal into legacy sibling .onx-restore-journals to also prove
        # startup recovery discovers legacy restore journals!
        with pytest.raises(TwoTierRestoreError, match="No space left on device"):
            await restore_tier1_snapshot(
                server_id=server_id,
                server_dir=server_dir,
                snapshot_dir=Path(snap.snapshot_dir),
                backup_id="b-fb",
                exchange_supported=False,
            )

        prev_dir = servers_root / f"{server_id}.prev"
        assert prev_dir.is_dir()
        assert (prev_dir / "world" / "level.dat").read_bytes() == prior_sentinel
        assert (server_dir / "world" / "level.dat").read_bytes() == backup_sentinel

        fault_active = False
        reconciler = RefreshStartupReconciler(layout, servers_data_dir=servers_root)
        first = await reconciler.reconcile()
        assert server_id in first.recovered_swaps
        assert first.fenced_servers == ()
        second = await reconciler.reconcile()
        assert second.recovered_swaps == ()
        assert second.fenced_servers == ()
        assert (prev_dir / "world" / "level.dat").read_bytes() == prior_sentinel

    @pytest.mark.asyncio
    async def test_post_commit_retention_failure_keeps_earlier_copies_and_succeeds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.backup.application import two_tier_restore as ttr_mod

        servers_root = tmp_path / "servers"
        server_id = "srv-retain"
        server_dir = servers_root / server_id
        self._seed(server_dir, b"TARGET-BYTES")
        snap = await create_tier1_snapshot(
            server_id=server_id,
            server_dir=server_dir,
            snapshots_root=tmp_path / "snaps",
            backup_id="b-ret",
        )
        (server_dir / "world" / "level.dat").write_bytes(b"LIVE-BEFORE-RESTORE")

        older_copy = servers_root / f".onx-pre-restore-{server_id}-20260101T000000Z-aaaaaa"
        (older_copy / "world").mkdir(parents=True)
        (older_copy / "world" / "level.dat").write_bytes(b"OLDER-RETAINED")

        real_replace = os.replace

        def fail_retention_rename(src: object, dst: object) -> None:
            if ".onx-pre-restore-" in str(dst):
                raise OSError(errno.EIO, "Simulated retention rename failure")
            real_replace(src, dst)

        monkeypatch.setattr(ttr_mod.os, "replace", fail_retention_rename)

        res = await restore_tier1_snapshot(
            server_id=server_id,
            server_dir=server_dir,
            snapshot_dir=Path(snap.snapshot_dir),
            backup_id="b-ret",
        )
        assert res.tier == "tier_1"
        assert (server_dir / "world" / "level.dat").read_bytes() == b"TARGET-BYTES"
        # Earlier retained copy MUST NOT have been pruned when retention rename failed
        assert (older_copy / "world" / "level.dat").read_bytes() == b"OLDER-RETAINED"

    @pytest.mark.asyncio
    async def test_legacy_restore_failed_reversal_preserves_originals_and_unhandled_pending_kept(
        self, tmp_path: Path
    ) -> None:
        # 1. Failed reversal in legacy restore must NOT delete temp_dir/prev
        server_dir = tmp_path / "srv-legacy"
        _write(server_dir, "world/level.dat", "orig-world-bytes")
        _write(server_dir, "world_nether/DIM1.dat", "orig-nether-bytes")

        src = tmp_path / "src"
        _write(src, "world/level.dat", "new-world")
        _write(src, "world_nether/DIM1.dat", "new-nether")

        encryption = BackupEncryption()
        encrypted = encryption.encrypt(_make_archive(str(src), ["world", "world_nether"]))
        storage = _FakeStorage()
        await storage.write("legacy-rb.tar.gz.enc", encrypted)
        await _seed_job(
            "res-leg-rb",
            "srv-legacy",
            "legacy-rb.tar.gz.enc",
            len(encrypted),
            encryption.checksum(encrypted),
        )

        real_replace_dir = restore_module._atomic_replace_dir
        call_count = 0

        def flaky_dir(s: str, d: str, bdir: str | None = None) -> str | None:
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_replace_dir(s, d, bdir)

        with (
            patch.object(restore_module, "_atomic_replace_dir", side_effect=flaky_dir),
            patch.object(restore_module, "_rollback_applied", return_value=False),
            pytest.raises(InsufficientStorageError),
        ):
            await perform_safe_restore(
                BackupJobId("res-leg-rb"),
                str(server_dir),
                storage=storage,
                encryption=encryption,
            )

        preserved = list(tmp_path.glob("onx-restore-*"))
        assert len(preserved) == 1, "temp_dir with unrecovered originals was wiped!"
        assert any((preserved[0] / "prev").iterdir())

        # 2. Unhandled non-RestoreError in consume_pending_restore must NOT clear pending row
        await _seed_job("res-unhandled", "srv-unhandled", "any.tar.gz.enc", 10, "abc")
        async with database.session_factory() as session:
            await SQLBackupRepository(session).upsert_pending_restore(
                ServerId("srv-unhandled"), BackupJobId("res-unhandled"), datetime.now(UTC)
            )
            await session.commit()

        with (
            patch.object(
                restore_module,
                "dispatch_two_tier_restore",
                side_effect=InsufficientStorageError(details={"reason": "disk full"}),
            ),
            pytest.raises(InsufficientStorageError),
        ):
            await consume_pending_restore("srv-unhandled", str(server_dir))

        assert await _pending("srv-unhandled") is not None


# --- Tier-2 bucket validation, archive caps, and streaming I/O ---


@pytest.mark.skipif(os.name != "posix", reason="POSIX-only archive restore tests")
class TestTier2BucketValidation:
    def _build(
        self, tmp_path: Path, bucket_files: dict[str, dict[str, bytes]]
    ) -> tuple[Path, Path, Path]:
        server_dir = tmp_path / "srv"
        server_dir.mkdir(parents=True, exist_ok=True)
        triad_root = tmp_path / "triad"
        staging_tree = tmp_path / "staging-tree"
        staging_tree.mkdir(parents=True, exist_ok=True)
        for bucket, files in bucket_files.items():
            for rel, data in files.items():
                path = triad_root / bucket / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        return server_dir, triad_root, staging_tree

    def test_legal_triad_buckets_restore(self, tmp_path: Path) -> None:
        from app.modules.backup.application.two_tier_restore import _build_staged_live_tree

        server_dir, triad_root, staging_tree = self._build(
            tmp_path,
            {
                "class_e": {"world/level.dat": b"world-bytes"},
                "class_c": {"whitelist.json": b'["alice"]'},
                "class_b": {"server.properties": b"motd=restored\n"},
                "lockfile": {"onx-jars.lock.json": b'{"files": []}'},
            },
        )
        restored = _build_staged_live_tree(
            server_dir=server_dir, triad_root=triad_root, staging_tree=staging_tree
        )
        assert restored == 4
        assert (staging_tree / "world" / "level.dat").read_bytes() == b"world-bytes"
        assert (staging_tree / "whitelist.json").read_bytes() == b'["alice"]'
        assert (staging_tree / "server.properties").read_bytes() == b"motd=restored\n"
        assert (staging_tree / "onx-jars.lock.json").is_file()

    @pytest.mark.parametrize(
        ("bucket", "rel"),
        [
            ("class_e", "ops.json"),
            ("class_e", "whitelist.json"),
            ("class_b", "whitelist.json"),
            ("class_e", "mods/evil.jar"),
            ("class_b", "config/evil.jar"),
            ("lockfile", "server.properties"),
        ],
    )
    def test_swapped_or_forbidden_buckets_rejected(
        self, tmp_path: Path, bucket: str, rel: str
    ) -> None:
        from app.modules.backup.application.two_tier_restore import _build_staged_live_tree

        server_dir, triad_root, staging_tree = self._build(
            tmp_path, {bucket: {rel: b"payload"}}
        )
        with pytest.raises(TwoTierRestoreError, match="Unexpected path"):
            _build_staged_live_tree(
                server_dir=server_dir, triad_root=triad_root, staging_tree=staging_tree
            )

    def test_onx_manager_dir_in_bucket_rejected(self, tmp_path: Path) -> None:
        from app.modules.backup.application.two_tier_restore import _build_staged_live_tree

        server_dir, triad_root, staging_tree = self._build(
            tmp_path, {"class_e": {".onx-manager/server.json": b"{}"}}
        )
        with pytest.raises(TwoTierRestoreError):
            _build_staged_live_tree(
                server_dir=server_dir, triad_root=triad_root, staging_tree=staging_tree
            )


@pytest.mark.skipif(os.name != "posix", reason="POSIX-only archive restore tests")
class TestTier2ArchiveCaps:
    def _tar_bytes(self, members: list[tuple[str, bytes]], *, gzip_mode: bool) -> bytes:
        buf = io.BytesIO()
        mode = "w:gz" if gzip_mode else "w"
        with tarfile.open(fileobj=buf, mode=mode) as tar:
            for name, data in members:
                info = tarfile.TarInfo(name=name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return buf.getvalue()

    def test_plain_tar_byte_cap(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.modules.backup.application import two_tier_restore as tt_mod

        tar_file = tmp_path / "big.tar"
        tar_file.write_bytes(self._tar_bytes([("world/level.dat", b"x" * 5000)], gzip_mode=False))
        extract_dir = tmp_path / "extract"
        extract_dir.mkdir()
        monkeypatch.setattr(tt_mod, "_MAX_ARCHIVE_BYTES", 100)
        with pytest.raises(TwoTierRestoreError, match="decompressed byte limit"):
            tt_mod._validate_and_extract_tar(tar_file, extract_dir, is_gzip=False)

    def test_gzip_decompressed_byte_cap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.backup.application import two_tier_restore as tt_mod

        tar_file = tmp_path / "bomb.tar.gz"
        tar_file.write_bytes(
            self._tar_bytes([("world/level.dat", b"\x00" * 100_000)], gzip_mode=True)
        )
        extract_dir = tmp_path / "extract"
        extract_dir.mkdir()
        monkeypatch.setattr(tt_mod, "_MAX_ARCHIVE_BYTES", 1000)
        with pytest.raises(TwoTierRestoreError, match="decompressed byte"):
            tt_mod._validate_and_extract_tar(tar_file, extract_dir, is_gzip=True)

    def test_member_count_cap(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.modules.backup.application import two_tier_restore as tt_mod

        tar_file = tmp_path / "many.tar.gz"
        tar_file.write_bytes(
            self._tar_bytes(
                [("a.txt", b"a"), ("b.txt", b"b"), ("c.txt", b"c")], gzip_mode=True
            )
        )
        extract_dir = tmp_path / "extract"
        extract_dir.mkdir()
        monkeypatch.setattr(tt_mod, "_MAX_ARCHIVE_MEMBERS", 2)
        with pytest.raises(TwoTierRestoreError, match="member count limit"):
            tt_mod._validate_and_extract_tar(tar_file, extract_dir, is_gzip=True)
        assert not (extract_dir / "c.txt").exists()

    def test_free_space_budget_cap(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.modules.backup.application import two_tier_restore as tt_mod

        tar_file = tmp_path / "roomy.tar"
        tar_file.write_bytes(self._tar_bytes([("world/level.dat", b"x" * 5000)], gzip_mode=False))
        extract_dir = tmp_path / "extract"
        extract_dir.mkdir()
        monkeypatch.setattr(
            tt_mod.shutil, "disk_usage", lambda _p: SimpleNamespace(free=100)
        )
        with pytest.raises(TwoTierRestoreError, match="byte or disk space limit"):
            tt_mod._validate_and_extract_tar(tar_file, extract_dir, is_gzip=False)

    def test_zstd_decompressed_byte_cap_and_ok(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import shutil as _shutil
        import subprocess

        from app.modules.backup.application import two_tier_restore as tt_mod

        zstd_bin = _shutil.which("zstd")
        if not zstd_bin:
            pytest.skip("zstd binary unavailable")
        raw_tar = self._tar_bytes([("world/level.dat", b"y" * 50_000)], gzip_mode=False)
        proc = subprocess.run(
            [zstd_bin, "-q", "-c"], input=raw_tar, capture_output=True, check=True
        )
        zst_file = tmp_path / "bomb.tar.zst"
        zst_file.write_bytes(proc.stdout)

        monkeypatch.setattr(tt_mod, "_MAX_ARCHIVE_BYTES", 1000)
        out = tmp_path / "out.tar"
        with pytest.raises(TwoTierRestoreError, match="decompressed byte"):
            tt_mod._decompress_zst_to_tar(zst_file, out)

        monkeypatch.setattr(tt_mod, "_MAX_ARCHIVE_BYTES", 64 * 1024**3)
        ok_out = tmp_path / "ok.tar"
        tt_mod._decompress_zst_to_tar(zst_file, ok_out)
        assert ok_out.read_bytes() == raw_tar

    def test_zstandard_decompressor_uses_128mib_window_size(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import sys
        import types

        from app.modules.backup.application import two_tier_restore as tt_mod

        seen: list[int] = []

        class _FakeDecompressor:
            def __init__(self, *, max_window_size: int) -> None:
                seen.append(max_window_size)

            def stream_reader(self, _src: object) -> io.BytesIO:
                return io.BytesIO(b"decompressed-tar-bytes")

        fake_mod = types.ModuleType("zstandard")
        fake_mod.ZstdDecompressor = _FakeDecompressor  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "zstandard", fake_mod)

        zst_file = tmp_path / "sample.tar.zst"
        zst_file.write_bytes(b"fake-zst")
        out = tmp_path / "sample.tar"
        tt_mod._decompress_zst_to_tar(zst_file, out)

        assert seen == [128 * 1024 * 1024]
        assert out.read_bytes() == b"decompressed-tar-bytes"


class _StreamingFakeStorage(StorageBackend):
    def __init__(self) -> None:
        self._store: dict[str, bytes] = {}
        self.write_chunk_sizes: list[int] = []
        self.read_chunk_sizes: list[int] = []
        self.write_calls = 0
        self.read_calls = 0

    async def write(self, path: str, data: bytes) -> StorageResult:
        self.write_calls += 1
        self._store[path] = data
        import hashlib

        return StorageResult(
            path=path, size_bytes=len(data), checksum=hashlib.sha256(data).hexdigest()
        )

    async def stream_write(self, path: str, chunks) -> StorageResult:
        import hashlib

        digest = hashlib.sha256()
        buf = bytearray()
        async for chunk in chunks:
            self.write_chunk_sizes.append(len(chunk))
            digest.update(chunk)
            buf.extend(chunk)
        self._store[path] = bytes(buf)
        return StorageResult(
            path=path, size_bytes=len(buf), checksum=digest.hexdigest()
        )

    async def stream_read(self, path: str, chunk_size: int = 65536):
        data = self._store[path]
        for start in range(0, len(data), chunk_size):
            chunk = data[start : start + chunk_size]
            self.read_chunk_sizes.append(len(chunk))
            yield chunk

    async def read(self, path: str) -> bytes:
        self.read_calls += 1
        return self._store.get(path, b"")

    async def delete(self, path: str) -> bool:
        return self._store.pop(path, None) is not None

    async def exists(self, path: str) -> bool:
        return path in self._store

    async def list_files(self, prefix: str) -> list:
        del prefix
        return []

    async def info(self, path: str):
        del path
        return None

    async def copy(self, source: str, destination: str) -> StorageResult:
        return await self.write(destination, await self.read(source))


@pytest.mark.skipif(os.name != "posix", reason="POSIX-only tier-2 streaming tests")
class TestTier2StreamingIo:
    async def test_create_and_restore_stream_in_64k_chunks(self, tmp_path: Path) -> None:
        import hashlib

        server_dir = tmp_path / "srv-stream"
        (server_dir / "world").mkdir(parents=True)
        import random

        big = random.Random(1234).randbytes(300_000)  # incompressible, forces chunks
        (server_dir / "world" / "big.dat").write_bytes(big)
        (server_dir / "world" / "level.dat").write_bytes(b"stream-world")
        (server_dir / "server.properties").write_text("motd=Stream\n", encoding="utf-8")
        (server_dir / "whitelist.json").write_text('["stream"]', encoding="utf-8")

        storage = _StreamingFakeStorage()
        kek = MasterKek(kek_version=1, key_bytes=b"\x55" * 32)
        result = await create_tier2_archive(
            server_id="srv-stream",
            server_dir=server_dir,
            backup_id="t2-stream",
            storage=storage,
            archive_format="tar.gz",
            include_cas_jars=False,
            kek=kek,
        )

        stored = storage._store[result.storage_path]
        assert result.size_bytes == len(stored)
        assert result.checksum == hashlib.sha256(stored).hexdigest()
        assert storage.write_calls == 0
        assert storage.write_chunk_sizes
        assert all(size <= 65536 for size in storage.write_chunk_sizes)
        assert len(storage.write_chunk_sizes) > 1

        (server_dir / "world" / "big.dat").write_bytes(b"mutated")
        (server_dir / "world" / "level.dat").write_bytes(b"mutated")

        restored = await restore_tier2_archive(
            server_id="srv-stream",
            server_dir=server_dir,
            storage_path=result.storage_path,
            backup_id="t2-stream",
            storage=storage,
            expected_checksum=result.checksum,
            kek=kek,
            cas=ArtifactCas(tmp_path / "cas-stream"),
        )

        assert restored.tier == "tier_2"
        assert storage.read_calls == 0
        assert storage.read_chunk_sizes
        assert all(size <= 65536 for size in storage.read_chunk_sizes)
        assert len(storage.read_chunk_sizes) > 1
        assert (server_dir / "world" / "big.dat").read_bytes() == big
        assert (server_dir / "world" / "level.dat").read_bytes() == b"stream-world"
