"""Tests for automatic cleanup of unreferenced backup artifacts."""

from __future__ import annotations

import os
import time
import uuid
from pathlib import Path

import pytest

from app.core.config import ConfigFactory
from app.core.persistence.db import database
from app.modules.backup.application.services.orphan_artifact_cleanup import (
    cleanup_unreferenced_backup_artifacts,
)
from app.modules.backup.infrastructure.models import BackupJobModel
from app.tasks.definitions.cleanup_task import run_cleanup_task


def _age(path: Path, seconds: float = 3600) -> Path:
    moment = time.time() - seconds
    os.utime(path, (moment, moment))
    return path


def _write_old(path: Path, content: bytes = b"backup-bytes") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return _age(path)


async def _seed_job(
    *,
    status: str,
    storage_path: str,
    server_id: str = "srv-artifact-cleanup",
    pinned: bool = False,
) -> str:
    backup_id = str(uuid.uuid4())
    async with database.session_factory() as session:
        session.add(
            BackupJobModel(
                id=backup_id,
                server_id=server_id,
                backup_type="full",
                status=status,
                storage_path=storage_path,
                pinned=pinned,
            )
        )
        await session.commit()
    return backup_id


@pytest.mark.asyncio
async def test_sweep_deletes_unreferenced_old_files_and_prunes_empty_dirs(tmp_path: Path) -> None:
    root = tmp_path / "backups"
    root.mkdir(parents=True, exist_ok=True)
    top_level = _write_old(root / f"{uuid.uuid4()}.tar.gz.enc", b"top-level")
    nested = _write_old(root / "backups" / f"{uuid.uuid4()}.tar.gz.enc", b"nested-bytes")
    empty_dir = root / "empty" / "nested"
    empty_dir.mkdir(parents=True)

    async with database.session_factory() as session:
        result = await cleanup_unreferenced_backup_artifacts(session, root)

    assert result.deleted_files == 2
    assert result.freed_bytes == len(b"top-level") + len(b"nested-bytes")
    assert not top_level.exists()
    assert not nested.exists()
    assert not (root / "backups").exists()
    assert not empty_dir.exists()
    assert root.is_dir()


@pytest.mark.asyncio
async def test_sweep_preserves_files_referenced_by_any_job_status(tmp_path: Path) -> None:
    root = tmp_path / "backups"
    root.mkdir(parents=True, exist_ok=True)

    completed = _write_old(root / "keep-completed.tar.gz.enc")
    failed = _write_old(root / "keep-failed.tar.gz.enc")
    failed_timeout = _write_old(root / "keep-failed-timeout.tar.gz.enc")
    missing_server = _write_old(root / "keep-missing-server.tar.gz.enc")
    pinned = _write_old(root / "keep-pinned.tar.gz.enc")
    nested_ref = _write_old(root / "backups" / "keep-nested.tar.gz.enc")
    tier1_file = _write_old(root / "tier1" / "snapshot-1" / "world-data.bin")
    tier1_nested_file = _write_old(root / "tier1" / "snapshot-1" / "region" / "r.0.0.mca")
    unreferenced = _write_old(root / "unreferenced.tar.gz.enc")

    await _seed_job(status="completed", storage_path=str(completed))
    await _seed_job(status="failed", storage_path=f"backups/{failed.name}")
    await _seed_job(status="failed_timeout", storage_path=failed_timeout.name)
    await _seed_job(
        status="completed",
        storage_path=str(missing_server),
        server_id="srv-deleted",
    )
    await _seed_job(status="completed", storage_path=str(pinned), pinned=True)
    await _seed_job(status="completed", storage_path=f"backups/{nested_ref.name}")
    await _seed_job(status="completed", storage_path=str(root / "tier1" / "snapshot-1"))

    result = await cleanup_unreferenced_backup_artifacts(
        database.session_factory,
        root,
    )

    assert result.deleted_files == 1
    assert not unreferenced.exists()
    for preserved in (
        completed,
        failed,
        failed_timeout,
        missing_server,
        pinned,
        nested_ref,
        tier1_file,
        tier1_nested_file,
    ):
        assert preserved.exists(), preserved
    assert (root / "tier1" / "snapshot-1").is_dir()


@pytest.mark.asyncio
async def test_sweep_preserves_recent_transient_symlink_and_journal_files(
    tmp_path: Path,
) -> None:
    root = tmp_path / "backups"
    root.mkdir(parents=True, exist_ok=True)

    recent = root / "recent.tar.gz.enc"
    recent.write_bytes(b"recent")
    transient_tmp = _write_old(root / "partial.tar.gz.enc.tmp")
    transient_part = _write_old(root / "partial.tar.gz.enc.part")
    transient_lock = _write_old(root / "backup.tar.gz.enc.lock")
    journal_file = _write_old(root / ".onx-restore-journals" / "journal.json")
    orphan = _write_old(root / "orphan.tar.gz.enc")

    target = _write_old(tmp_path / "outside-target.tar.gz.enc")
    link = root / "linked.tar.gz.enc"
    link.symlink_to(target)
    _age(target)

    async with database.session_factory() as session:
        result = await cleanup_unreferenced_backup_artifacts(session, root)

    assert result.deleted_files == 1
    assert not orphan.exists()
    assert recent.exists()
    assert transient_tmp.exists()
    assert transient_part.exists()
    assert transient_lock.exists()
    assert journal_file.exists()
    assert link.is_symlink()
    assert target.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("active_status", ["pending", "running"])
async def test_sweep_skips_while_backup_job_is_active(
    tmp_path: Path,
    active_status: str,
) -> None:
    root = tmp_path / "backups"
    root.mkdir(parents=True, exist_ok=True)
    orphan = _write_old(root / "orphan.tar.gz.enc")
    await _seed_job(status=active_status, storage_path="in-progress.tar.gz.enc")

    async with database.session_factory() as session:
        result = await cleanup_unreferenced_backup_artifacts(session, root)

    assert result.deleted_files == 0
    assert result.freed_bytes == 0
    assert result.skipped_active is True
    assert orphan.exists()


@pytest.mark.asyncio
async def test_cleanup_task_sweeps_unreferenced_artifacts_from_settings_path() -> None:
    root = Path(ConfigFactory.global_settings().backup_storage_path)
    referenced = _write_old(root / "referenced.tar.gz.enc")
    orphan = _write_old(root / "orphan.tar.gz.enc")
    await _seed_job(status="completed", storage_path=str(referenced))

    counts = await run_cleanup_task(
        {
            "cleanup_logs": False,
            "cleanup_idempotency": False,
            "cleanup_metrics": False,
            "cleanup_refresh_tokens": False,
            "cleanup_task_queue": False,
            "cleanup_activity": False,
            "cleanup_operations": False,
        }
    )

    assert counts["backup_artifacts_deleted"] == 1
    assert not orphan.exists()
    assert referenced.exists()


@pytest.mark.asyncio
async def test_sweep_preserves_sidecars_and_retains_deleted_server_rows(
    tmp_path: Path,
) -> None:
    root = tmp_path / "backups"
    root.mkdir(parents=True, exist_ok=True)

    artifact_id = str(uuid.uuid4())
    artifact = _write_old(root / f"{artifact_id}.tar.gz.enc")
    manifest = _write_old(root / f"{artifact_id}.manifest.json")
    checksum_sidecar = _write_old(root / f"{artifact_id}.tar.gz.enc.sha256")
    metadata_sidecar = _write_old(root / f"{artifact_id}-metadata.json")
    orphan = _write_old(root / "orphan.tar.gz.enc")

    async with database.session_factory() as session:
        session.add(
            BackupJobModel(
                id=artifact_id,
                server_id="srv-deleted",
                backup_type="full",
                status="completed",
                storage_path=str(artifact),
            )
        )
        await session.commit()

    async with database.session_factory() as session:
        result = await cleanup_unreferenced_backup_artifacts(session, root)

    assert result.deleted_files == 1
    assert not orphan.exists()
    assert artifact.exists()
    assert manifest.exists()
    assert checksum_sidecar.exists()
    assert metadata_sidecar.exists()

    async with database.session_factory() as session:
        retained = await session.get(BackupJobModel, artifact_id)
    assert retained is not None
    assert retained.server_id == "srv-deleted"
    assert retained.storage_path == str(artifact)


def test_backup_storage_path_is_isolated_in_tests(tmp_path: Path) -> None:
    settings = ConfigFactory.global_settings()
    storage_path = Path(settings.backup_storage_path).resolve()

    assert storage_path == (tmp_path / "backups").resolve()
    assert storage_path.is_relative_to(tmp_path.resolve())
