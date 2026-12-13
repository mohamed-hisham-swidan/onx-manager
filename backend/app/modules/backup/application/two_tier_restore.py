"""Cross-tier backup restore with a crash-safe triad swap."""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
import os
import shutil
import subprocess
import tarfile
import tempfile
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO

from app.core.allowlist import (
    classify,
    validate_canonical_relpath,
)
from app.core.config import ConfigFactory
from app.core.host_state import (
    ensure_host_state_layout,
    resolve_host_state_layout,
    validate_server_segment,
)
from app.modules.backup.infrastructure.envelope_crypto import (
    ENVELOPE_MAGIC,
    BackupEncryptionError,
    EnvelopeBackupCipher,
    load_or_create_master_kek,
)
from app.modules.backup.infrastructure.tier1_snapshot import (
    open_safe_read_handle,
    resolve_safe_child_path,
    validate_tier1_complete_marker,
)
from app.modules.backup.infrastructure.tier2_archive import _sha256_file
from app.modules.storage.base import StorageBackend
from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas
from app.modules.versioning.infrastructure.directory_swap import (
    PHASE_SWAP_COMPLETED,
    ROLE_LIVE_PREIMAGE,
    ROLE_STAGED_REPLACEMENT,
    TREE_IDENTITY_MARKER_NAME,
    DirectorySwapJournal,
    SwapJournalRecord,
    SwapResult,
    TreeIdentityMarker,
    _fsync_parent,
    safe_remove_staged_tree,
    swap_directories,
    write_tree_identity_marker,
)
from app.modules.versioning.infrastructure.refresh_journal import (
    assert_server_not_fenced_sync,
    read_server_recovery_fence,
)
from app.modules.versioning.infrastructure.vault_crypto import MasterKek

_TRIAD_BUCKETS = {"class_e": "E", "class_c": "C", "class_b": "B", "lockfile": "A-LOCKFILE"}
_MAX_ARCHIVE_BYTES = 64 * 1024**3
_MAX_ARCHIVE_MEMBERS = 250_000
_MAX_MANIFEST_BYTES = 8 * 1024**2
_CHUNK_SIZE = 65536
_PRE_RESTORE_PREFIX = ".onx-pre-restore-"
_SKIPPED_CARRY_FILES = frozenset({TREE_IDENTITY_MARKER_NAME, ".onx-complete.json"})
logger = logging.getLogger(__name__)


def _resolve_restore_journal_dir(
    segment: str, server_dir: Path, journal_dir: Path | None
) -> Path:
    """Resolve the unified host-state journal directory when ``server_dir`` is managed."""
    if journal_dir is not None:
        return journal_dir
    try:
        settings = ConfigFactory.global_settings()
        servers_root = Path(os.path.realpath(Path(settings.servers_data_dir).expanduser()))
        real_server = Path(os.path.realpath(server_dir))
        real_server.relative_to(servers_root)
    except Exception:
        return server_dir.parent / ".onx-restore-journals"
    try:
        layout = ensure_host_state_layout(settings)
        return layout.journal / segment
    except Exception:
        return server_dir.parent / ".onx-restore-journals"


def _is_server_fenced(segment: str) -> bool:
    try:
        layout = resolve_host_state_layout()
        return read_server_recovery_fence(layout, segment) is not None
    except Exception:
        return False


def _prune_old_pre_restore_copies(
    parent_dir: Path,
    segment: str,
    *,
    keep_latest: int = 0,
    exclude: Path | None = None,
) -> None:
    if _is_server_fenced(segment):
        logger.warning(
            "Skipping pre-restore copy prune for fenced server %s (RECOVERY_REQUIRED)",
            segment,
        )
        return
    prefix = f"{_PRE_RESTORE_PREFIX}{segment}-"
    if not parent_dir.is_dir():
        return
    exclude_real = os.path.realpath(exclude) if exclude is not None else None
    candidates = sorted(
        (
            p
            for p in parent_dir.iterdir()
            if p.is_dir()
            and not p.is_symlink()
            and p.name.startswith(prefix)
            and (exclude_real is None or os.path.realpath(p) != exclude_real)
        ),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for stale in candidates[keep_latest:]:
        shutil.rmtree(stale, ignore_errors=True)


def cleanup_pre_restore_backups(server_id: str, server_dir: Path) -> int:
    """Remove retained pre-restore rollback copies after a server starts cleanly."""
    segment = validate_server_segment(server_id)
    if _is_server_fenced(segment):
        logger.warning(
            "Refusing to clean pre-restore backups for fenced server %s (RECOVERY_REQUIRED)",
            segment,
        )
        return 0
    prefix = f"{_PRE_RESTORE_PREFIX}{segment}-"
    parent_dir = server_dir.parent
    if not parent_dir.is_dir():
        return 0
    removed = 0
    for entry in list(parent_dir.iterdir()):
        if entry.is_dir() and not entry.is_symlink() and entry.name.startswith(prefix):
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
    return removed


class TwoTierRestoreError(Exception):
    """Raised when a Tier-1 or Tier-2 restore fails validation, decryption, or swap."""


@dataclass(frozen=True)
class TwoTierRestoreResult:
    backup_id: str
    server_id: str
    tier: str
    restored_files: int
    used_exchange: bool
    cas_blobs_restored: int = 0


def _byte_budget(directory: Path) -> int:
    return min(_MAX_ARCHIVE_BYTES, int(shutil.disk_usage(directory).free / 1.10))


def _copy_bounded(source: BinaryIO, target: Path, limit: int) -> int:
    total = 0
    with target.open("xb") as output:
        while chunk := source.read(min(_CHUNK_SIZE, limit - total + 1)):
            total += len(chunk)
            if total > limit:
                raise TwoTierRestoreError("Archive exceeds decompressed byte or disk space limit")
            output.write(chunk)
    return total


def _decompress_zst_to_tar(zst_path: Path, tar_path: Path) -> None:
    try:
        import zstandard as zstd  # type: ignore[import-not-found]

        dctx = zstd.ZstdDecompressor(max_window_size=128 * 1024 * 1024)
        with zst_path.open("rb") as src, dctx.stream_reader(src) as reader:
            _copy_bounded(reader, tar_path, _byte_budget(tar_path.parent))
        return
    except ImportError:
        pass

    zstd_bin = shutil.which("zstd")
    if not zstd_bin:
        raise TwoTierRestoreError(
            "zstd archive cannot be extracted: no zstandard library or zstd binary"
        )
    with zst_path.open("rb") as src:
        proc = subprocess.Popen(
            [zstd_bin, "-d", "-q", "-c"],
            stdin=src,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            assert proc.stdout is not None
            _copy_bounded(proc.stdout, tar_path, _byte_budget(tar_path.parent))
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        stderr = proc.stderr.read() if proc.stderr is not None else b""
        proc.wait()
    if proc.returncode != 0:
        err = stderr.decode("utf-8", errors="replace").strip()
        raise TwoTierRestoreError(f"zstd decompression failed: {err}")


def _validate_and_extract_tar(tar_file: Path, extract_dir: Path, *, is_gzip: bool) -> None:
    """Safely extract tar archive after validating every member with ``resolve_safe_disk_path``."""
    try:
        if is_gzip:
            with tempfile.TemporaryDirectory(dir=extract_dir.parent) as tmp:
                raw = Path(tmp) / "archive.tar"
                with gzip.open(tar_file, "rb") as compressed:
                    _copy_bounded(compressed, raw, _byte_budget(raw.parent))
                _validate_and_extract_tar(raw, extract_dir, is_gzip=False)
            return
        if tar_file.stat().st_size > _MAX_ARCHIVE_BYTES:
            raise TwoTierRestoreError("Archive exceeds decompressed byte limit")
        remaining = _byte_budget(extract_dir)
        with tarfile.open(tar_file, "r|", bufsize=_CHUNK_SIZE) as tf:
            for count, member in enumerate(tf, 1):
                if count > _MAX_ARCHIVE_MEMBERS:
                    raise TwoTierRestoreError("Archive exceeds member count limit")
                if member.size < 0 or member.size > remaining or member.issparse():
                    raise TwoTierRestoreError("Archive exceeds byte or disk space limit")
                remaining -= member.size
                if (
                    member.issym()
                    or member.islnk()
                    or member.ischr()
                    or member.isblk()
                    or member.isfifo()
                ):
                    raise TwoTierRestoreError(
                        f"Archive contains unsafe link/device entry: {member.name!r}"
                    )
                raw_name = member.name.rstrip("/")
                if not raw_name or raw_name == ".":
                    continue
                if raw_name.startswith("/") or "\\" in raw_name or "\x00" in raw_name:
                    raise TwoTierRestoreError(f"Archive contains unsafe path: {member.name!r}")
                norm = validate_canonical_relpath(raw_name)
                dest = resolve_safe_child_path(extract_dir, norm)
                if member.isdir():
                    dest.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    src_fh = tf.extractfile(member)
                    if src_fh is None:
                        raise TwoTierRestoreError(f"Could not extract file member: {norm}")
                    with src_fh:
                        if _copy_bounded(src_fh, dest, member.size) != member.size:
                            raise TwoTierRestoreError("Truncated tar member")
                else:
                    raise TwoTierRestoreError(f"Unsupported tar member type for {member.name!r}")
    except TwoTierRestoreError:
        raise
    except Exception as exc:
        raise TwoTierRestoreError(f"Corrupt or invalid archive: {exc}") from exc


def _build_staged_live_tree(
    *,
    server_dir: Path,
    triad_root: Path,
    staging_tree: Path,
) -> int:
    """Stage replacement tree on ``server_dir`` FS (keep Class A, swap triad)."""
    staging_tree.mkdir(parents=True, exist_ok=True)

    # 1. Carry over non-triad files (Class A mods/plugins, server.jar, .onx-manager, etc.)
    for root, dirs, files in os.walk(server_dir, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d != ".git")
        root_path = Path(root)
        for fname in sorted(files):
            src = root_path / fname
            if src.is_symlink() or not src.is_file():
                continue
            rel = src.relative_to(server_dir).as_posix()
            if rel in _SKIPPED_CARRY_FILES:
                continue
            if rel.startswith(".onx-manager/"):
                dst = staging_tree / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                continue
            norm = validate_canonical_relpath(rel)
            cls_name = classify(norm)
            if norm == "onx-jars.lock.json" or cls_name in ("E", "C", "B"):
                # Replaced by snapshot/archive triad below
                continue
            dst = resolve_safe_child_path(staging_tree, norm)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    # 2. Copy validated triad files from snapshot/extracted staging via open_safe_path_fd
    restored_count = 0
    for bucket, expected in _TRIAD_BUCKETS.items():
        bucket_dir = triad_root / bucket
        if bucket_dir.is_symlink():
            raise TwoTierRestoreError("Symlink in triad root")
        if not bucket_dir.is_dir():
            continue
        for root, dirs, files in os.walk(bucket_dir, followlinks=False):
            dirs[:] = sorted(dirs)
            if any(
                (Path(root) / name).is_symlink() or name.casefold() == ".onx-manager"
                for name in dirs
            ):
                raise TwoTierRestoreError("Unsafe directory in triad bucket")
            root_path = Path(root)
            for fname in sorted(files):
                fpath = root_path / fname
                if fpath.is_symlink():
                    raise TwoTierRestoreError(f"Symlink detected in triad bucket {bucket}: {fname}")
                if not fpath.is_file():
                    continue
                rel_in_bucket = fpath.relative_to(bucket_dir).as_posix()
                norm_rel = validate_canonical_relpath(rel_in_bucket)
                if (
                    norm_rel.casefold() == ".onx-manager"
                    or classify(norm_rel) != expected
                ):
                    raise TwoTierRestoreError(f"Unexpected path in {bucket}: {norm_rel}")
                if norm_rel in _SKIPPED_CARRY_FILES:
                    continue
                dst = resolve_safe_child_path(staging_tree, norm_rel)
                dst.parent.mkdir(parents=True, exist_ok=True)
                with open_safe_read_handle(bucket_dir, norm_rel) as s_fh, dst.open("wb") as d_fh:
                    shutil.copyfileobj(s_fh, d_fh, length=65536)
                restored_count += 1

    return restored_count


def _record_retained_locator_best_effort(
    journal: DirectorySwapJournal, retained: Path
) -> None:
    """Persist the retained previous-tree locator into a completed swap journal."""
    try:
        current = journal.read()
        if current is None or current.phase != PHASE_SWAP_COMPLETED:
            return
        updated = SwapJournalRecord(
            journal_id=current.journal_id,
            server_id=current.server_id,
            phase=current.phase,
            live_path=current.live_path,
            staging_path=current.staging_path,
            previous_path=current.previous_path,
            previous_main_sha=current.previous_main_sha,
            target_main_sha=current.target_main_sha,
            pre_upgrade_backup_id=current.pre_upgrade_backup_id,
            class_c_snapshot_id=current.class_c_snapshot_id,
            export_id=current.export_id,
            keep_previous=current.keep_previous,
            used_exchange=current.used_exchange,
            error=current.error,
            updated_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            operation_id=current.operation_id,
            live_tree_generation=current.live_tree_generation,
            staged_tree_generation=current.staged_tree_generation,
            operation_kind=current.operation_kind,
            retained_previous_path=str(retained),
        )
        journal.write(updated)
    except Exception:
        logger.warning(
            "Could not record retained locator %s in swap journal %s",
            retained,
            journal.path,
            exc_info=True,
        )


def _retain_previous_tree_post_commit(
    *,
    server_id: str,
    server_dir: Path,
    swap_result: SwapResult,
    journal: DirectorySwapJournal,
) -> Path | None:
    """Post-commit retention & cleanup, strictly separated from swap commit.

    Renames the old live tree into a bounded sibling rollback copy FIRST,
    records its locator, and ONLY AFTER THAT prunes earlier pre-restore copies.
    Errors here are logged and never misreport a committed live swap as failed.
    """
    old_tree = swap_result.previous_tree_path
    if not old_tree.exists():
        return None
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    retained = (
        server_dir.parent
        / f"{_PRE_RESTORE_PREFIX}{server_id}-{ts}-{uuid.uuid4().hex[:6]}"
    )
    try:
        os.replace(old_tree, retained)
        try:
            _fsync_parent(retained)
        except OSError:
            logger.warning("Post-commit parent fsync failed for retained tree %s", retained)
    except OSError:
        logger.warning(
            "Could not rename pre-restore tree %s to %s; keeping previous tree in place "
            "and skipping old-copy prune",
            old_tree,
            retained,
        )
        return None

    _record_retained_locator_best_effort(journal, retained)

    try:
        _prune_old_pre_restore_copies(
            server_dir.parent, server_id, keep_latest=0, exclude=retained
        )
    except Exception:
        logger.warning(
            "Post-commit pruning of older pre-restore copies failed for server %s",
            server_id,
            exc_info=True,
        )
    return retained


def _execute_triad_swap(
    *,
    server_id: str,
    server_dir: Path,
    staging_tree: Path,
    journal_dir: Path,
    backup_id: str,
    operation_id: str,
    transaction_id: str,
    live_tree_generation: str,
    staged_tree_generation: str,
    operation_kind: str,
    exchange_supported: bool | None = None,
) -> tuple[SwapResult, DirectorySwapJournal]:
    journal = DirectorySwapJournal(journal_dir / f"restore-{backup_id}.json")
    result = swap_directories(
        server_dir,
        staging_tree,
        journal,
        server_id=server_id,
        pre_upgrade_backup_id=backup_id,
        export_id=transaction_id,
        keep_previous=True,
        exchange_supported=exchange_supported,
        operation_id=operation_id,
        transaction_id=transaction_id,
        live_tree_generation=live_tree_generation,
        staged_tree_generation=staged_tree_generation,
        operation_kind=operation_kind,
    )
    return result, journal


def _restore_tier1_sync(
    *,
    segment: str,
    server_dir: Path,
    snapshot_dir: Path,
    backup_id: str,
    journal_dir: Path | None,
    exchange_supported: bool | None,
) -> TwoTierRestoreResult:
    assert_server_not_fenced_sync(segment)
    try:
        validate_tier1_complete_marker(snapshot_dir)
    except Exception as exc:
        raise TwoTierRestoreError(str(exc)) from exc

    transaction_id = uuid.uuid4().hex
    operation_id = f"restore-t1-{backup_id}-{transaction_id[:8]}"
    live_generation = uuid.uuid4().hex
    staged_generation = uuid.uuid4().hex
    staging_tree = server_dir.parent / f".onx-restore-stage-{segment}-{uuid.uuid4().hex[:8]}"
    active_journal_dir = _resolve_restore_journal_dir(segment, server_dir, journal_dir)
    try:
        staging_tree.mkdir(parents=True, exist_ok=True)
        write_tree_identity_marker(
            staging_tree,
            TreeIdentityMarker(
                operation_id=operation_id,
                transaction_id=transaction_id,
                generation=staged_generation,
                server_id=segment,
                role=ROLE_STAGED_REPLACEMENT,
            ),
        )
        restored_count = _build_staged_live_tree(
            server_dir=server_dir,
            triad_root=snapshot_dir,
            staging_tree=staging_tree,
        )
        write_tree_identity_marker(
            server_dir,
            TreeIdentityMarker(
                operation_id=operation_id,
                transaction_id=transaction_id,
                generation=live_generation,
                server_id=segment,
                role=ROLE_LIVE_PREIMAGE,
            ),
        )
        swap_result, journal = _execute_triad_swap(
            server_id=segment,
            server_dir=server_dir,
            staging_tree=staging_tree,
            journal_dir=active_journal_dir,
            backup_id=backup_id,
            operation_id=operation_id,
            transaction_id=transaction_id,
            live_tree_generation=live_generation,
            staged_tree_generation=staged_generation,
            operation_kind="restore_tier1",
            exchange_supported=exchange_supported,
        )
    except TwoTierRestoreError:
        safe_remove_staged_tree(
            staging_tree,
            expected_server_id=segment,
            expected_transaction_id=transaction_id,
            live_preimage_generation=live_generation,
        )
        raise
    except Exception as exc:
        safe_remove_staged_tree(
            staging_tree,
            expected_server_id=segment,
            expected_transaction_id=transaction_id,
            live_preimage_generation=live_generation,
        )
        raise TwoTierRestoreError(f"Tier-1 restore failed: {exc}") from exc

    # Post-commit retention and cleanup run OUTSIDE the restore error handler so
    # a late rename/prune failure never misreports a committed swap as failed.
    _retain_previous_tree_post_commit(
        server_id=segment,
        server_dir=server_dir,
        swap_result=swap_result,
        journal=journal,
    )
    return TwoTierRestoreResult(
        backup_id=backup_id,
        server_id=segment,
        tier="tier_1",
        restored_files=restored_count,
        used_exchange=swap_result.used_exchange,
    )


async def restore_tier1_snapshot(
    *,
    server_id: str,
    server_dir: Path,
    snapshot_dir: Path,
    backup_id: str,
    journal_dir: Path | None = None,
    exchange_supported: bool | None = None,
) -> TwoTierRestoreResult:
    """Validate Tier-1 snapshot marker/paths, stage on target FS, and triad-swap."""
    segment = validate_server_segment(server_id)
    if not server_dir.is_dir():
        raise TwoTierRestoreError(f"Target server directory does not exist: {server_dir}")
    return await asyncio.to_thread(
        _restore_tier1_sync,
        segment=segment,
        server_dir=server_dir,
        snapshot_dir=snapshot_dir,
        backup_id=backup_id,
        journal_dir=journal_dir,
        exchange_supported=exchange_supported,
    )


def _restore_tier2_sync(
    *,
    segment: str,
    server_dir: Path,
    storage_path: str,
    backup_id: str,
    raw_download: Path,
    expected_checksum: str | None,
    kek: MasterKek | None,
    kek_file_path: Path | None,
    cas: ArtifactCas | None,
    journal_dir: Path | None,
    exchange_supported: bool | None,
) -> TwoTierRestoreResult:
    with tempfile.TemporaryDirectory(prefix="onx-tier2-restore-") as tmp_str:
        tmp_dir = Path(tmp_str)
        if expected_checksum:
            _, actual_sha = _sha256_file(raw_download)
            if actual_sha != expected_checksum:
                raise TwoTierRestoreError("Tier-2 archive SHA-256 checksum mismatch")

        with raw_download.open("rb") as fh:
            prefix = fh.read(len(ENVELOPE_MAGIC))

        archive_path = raw_download
        if prefix == ENVELOPE_MAGIC or storage_path.endswith(".enc"):
            active_kek = kek
            if active_kek is None:
                try:
                    active_kek = load_or_create_master_kek(
                        kek_file_path=kek_file_path,
                        allow_create=False,
                    )
                except BackupEncryptionError as exc:
                    raise TwoTierRestoreError(f"Cannot load Master KEK: {exc}") from exc
            decrypted = tmp_dir / "decrypted.archive"
            try:
                EnvelopeBackupCipher(active_kek).decrypt_file(raw_download, decrypted)
            except BackupEncryptionError as exc:
                raise TwoTierRestoreError(f"Envelope decryption failed: {exc}") from exc
            archive_path = decrypted

        extract_dir = tmp_dir / "extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)
        with open(archive_path, "rb") as _magic_fh:
            magic_hdr = _magic_fh.read(6)
        is_gzip = magic_hdr[:2] == b"\x1f\x8b" or storage_path.endswith(
            (".tar.gz", ".tar.gz.enc")
        )
        is_zst = magic_hdr[:4] == b"\x28\xb5\x2f\xfd" or storage_path.endswith(
            (".tar.zst", ".tar.zst.enc")
        )

        if is_gzip:
            _validate_and_extract_tar(archive_path, extract_dir, is_gzip=True)
        elif is_zst:
            uncompressed_tar = tmp_dir / "archive.tar"
            _decompress_zst_to_tar(archive_path, uncompressed_tar)
            _validate_and_extract_tar(uncompressed_tar, extract_dir, is_gzip=False)
        else:
            _validate_and_extract_tar(archive_path, extract_dir, is_gzip=False)

        manifest_path = extract_dir / "manifest.json"
        if not manifest_path.is_file():
            raise TwoTierRestoreError("Tier-2 archive missing manifest.json")
        if manifest_path.stat().st_size > _MAX_MANIFEST_BYTES:
            raise TwoTierRestoreError("Tier-2 manifest exceeds byte limit")
        try:
            manifest: dict[str, Any] = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise TwoTierRestoreError(f"Invalid manifest.json in Tier-2 archive: {exc}") from exc
        if manifest.get("tier") != "tier_2":
            raise TwoTierRestoreError(f"Unexpected archive tier: {manifest.get('tier')!r}")

        cas_restored = 0
        if cas is not None:
            for entry in manifest.get("cas_blobs", []) or []:
                digest = str(entry.get("sha256") or "")
                if not digest:
                    raise TwoTierRestoreError("Invalid CAS blob entry in manifest.json")
                blob_file = resolve_safe_child_path(extract_dir, f"cas_blobs/{digest}")
                if not blob_file.is_file():
                    raise TwoTierRestoreError(f"Missing bundled CAS blob {digest} in archive")
                if _sha256_file(blob_file)[1] != digest:
                    raise TwoTierRestoreError(f"CAS blob SHA-256 mismatch for {digest}")
                cas.put_file(blob_file)
                cas_restored += 1

        triad_root = extract_dir / "triad"
        if not triad_root.is_dir():
            raise TwoTierRestoreError("Tier-2 archive missing triad/ directory")

        assert_server_not_fenced_sync(segment)
        transaction_id = uuid.uuid4().hex
        operation_id = f"restore-t2-{backup_id}-{transaction_id[:8]}"
        live_generation = uuid.uuid4().hex
        staged_generation = uuid.uuid4().hex
        staging_tree = server_dir.parent / f".onx-restore-stage-{segment}-{uuid.uuid4().hex[:8]}"
        active_journal_dir = _resolve_restore_journal_dir(segment, server_dir, journal_dir)
        try:
            staging_tree.mkdir(parents=True, exist_ok=True)
            write_tree_identity_marker(
                staging_tree,
                TreeIdentityMarker(
                    operation_id=operation_id,
                    transaction_id=transaction_id,
                    generation=staged_generation,
                    server_id=segment,
                    role=ROLE_STAGED_REPLACEMENT,
                ),
            )
            restored_count = _build_staged_live_tree(
                server_dir=server_dir,
                triad_root=triad_root,
                staging_tree=staging_tree,
            )
            write_tree_identity_marker(
                server_dir,
                TreeIdentityMarker(
                    operation_id=operation_id,
                    transaction_id=transaction_id,
                    generation=live_generation,
                    server_id=segment,
                    role=ROLE_LIVE_PREIMAGE,
                ),
            )
            swap_result, journal = _execute_triad_swap(
                server_id=segment,
                server_dir=server_dir,
                staging_tree=staging_tree,
                journal_dir=active_journal_dir,
                backup_id=backup_id,
                operation_id=operation_id,
                transaction_id=transaction_id,
                live_tree_generation=live_generation,
                staged_tree_generation=staged_generation,
                operation_kind="restore_tier2",
                exchange_supported=exchange_supported,
            )
        except TwoTierRestoreError:
            safe_remove_staged_tree(
                staging_tree,
                expected_server_id=segment,
                expected_transaction_id=transaction_id,
                live_preimage_generation=live_generation,
            )
            raise
        except Exception as exc:
            safe_remove_staged_tree(
                staging_tree,
                expected_server_id=segment,
                expected_transaction_id=transaction_id,
                live_preimage_generation=live_generation,
            )
            raise TwoTierRestoreError(f"Tier-2 restore failed: {exc}") from exc

        _retain_previous_tree_post_commit(
            server_id=segment,
            server_dir=server_dir,
            swap_result=swap_result,
            journal=journal,
        )
        return TwoTierRestoreResult(
            backup_id=backup_id,
            server_id=segment,
            tier="tier_2",
            restored_files=restored_count,
            used_exchange=swap_result.used_exchange,
            cas_blobs_restored=cas_restored,
        )


async def restore_tier2_archive(
    *,
    server_id: str,
    server_dir: Path,
    storage_path: str,
    backup_id: str,
    storage: StorageBackend | None = None,
    expected_checksum: str | None = None,
    kek: MasterKek | None = None,
    kek_file_path: Path | None = None,
    cas: ArtifactCas | None = None,
    journal_dir: Path | None = None,
    exchange_supported: bool | None = None,
) -> TwoTierRestoreResult:
    """Verify, decrypt, safely extract, populate CAS blobs, and atomically swap Tier-2 archive."""
    segment = validate_server_segment(server_id)
    if not server_dir.is_dir():
        raise TwoTierRestoreError(f"Target server directory does not exist: {server_dir}")

    with tempfile.TemporaryDirectory(prefix="onx-tier2-download-") as tmp:
        download = Path(tmp) / "artifact.bin"
        remaining = _byte_budget(download.parent)
        if storage is None:
            source = Path(storage_path)
            if not source.is_file():
                raise TwoTierRestoreError("Tier-2 archive not found")
            with source.open("rb") as stream:
                await asyncio.to_thread(_copy_bounded, stream, download, remaining)
        else:
            with download.open("xb") as output:
                async for chunk in storage.stream_read(storage_path, _CHUNK_SIZE):
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise TwoTierRestoreError("Download exceeds archive or disk space limit")
                    output.write(chunk)
        return await asyncio.to_thread(
            _restore_tier2_sync,
            segment=segment,
            server_dir=server_dir,
            storage_path=storage_path,
            backup_id=backup_id,
            raw_download=download,
            expected_checksum=expected_checksum,
            kek=kek,
            kek_file_path=kek_file_path,
            cas=cas,
            journal_dir=journal_dir,
            exchange_supported=exchange_supported,
        )
