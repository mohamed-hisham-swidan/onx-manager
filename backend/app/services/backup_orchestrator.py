import asyncio
import gzip
import hashlib
import io
import logging
import os
import re
import shutil
import stat
import tarfile
import tempfile
import time
from asyncio import timeout
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from cryptography.exceptions import InvalidTag

from app.api.deps import get_optional_event_bus
from app.core.allowlist import validate_canonical_relpath
from app.core.event_bus import EventBus
from app.core.identity import IDENTITY
from app.core.persistence.unit_of_work import UnitOfWork
from app.core.saga import SagaOrchestrator, SagaStatus, SagaStep
from app.modules.backup.domain.aggregate import (
    BackupAdmissionError,
    BackupJob,
    BackupStatus,
    BackupTier,
    BackupType,
    VerifiedBackupArtifact,
)
from app.modules.backup.infrastructure.repository import SQLBackupRepository
from app.modules.server.infrastructure.providers.base import ServerHandle
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import BackupJobId, ServerId
from app.modules.storage.base import StorageBackend
from app.modules.storage.encryption import BackupEncryption

logger = logging.getLogger(__name__)

CONFIG_FILES: tuple[str, ...] = (
    "server.properties",
    "eula.txt",
    "whitelist.json",
    "ops.json",
    "banned-players.json",
    "banned-ips.json",
)

# Suffixes appended to the deployment's primary_world to form each dimension
# folder name. The base (no suffix) world folder is always required; nether and
# the_end are archived only when present on disk.
DIMENSION_SUFFIXES: tuple[str, ...] = ("", "_nether", "_the_end")

# Which dimension suffixes each backup type archives as whole folders. The base
# world (suffix "") is required for every dimension type; nether and the_end are
# archived only when present on disk. plugins/config types archive no dimension.
_BACKUP_TYPE_DIMS: dict[BackupType, tuple[str, ...]] = {
    BackupType.FULL: DIMENSION_SUFFIXES,
    BackupType.WORLDS: DIMENSION_SUFFIXES,
    BackupType.WORLD: ("",),
    BackupType.NETHER: ("_nether",),
    BackupType.END: ("_the_end",),
    BackupType.PLUGINS: (),
    BackupType.CONFIG: (),
}

STREAM_CHUNK_SIZE: int = 64 * 1024
BACKUP_TIMEOUT_SECONDS = 600.0
BACKUP_CLEANUP_TIMEOUT_SECONDS = 10.0

# Timeout for a save-all on a running server to be confirmed via console
# output. A normal world save completes in a few seconds even on a loaded
# world; 30s is an order of magnitude beyond that but still well inside the
# backup saga's 600s budget, so a genuinely stalled save fails fast without
# aborting a legitimately slow one.
SAVE_ALL_CONFIRMATION_TIMEOUT_S = 30.0
SAVE_ALL_POLL_INTERVAL_S = 0.5

# Match both vanilla ("Saved the game") and Paper/Purpur/Spigot ("Saved the world") save-all confirmations.
_SAVE_CONFIRMED_RE = re.compile(r"saved the (game|world)", re.IGNORECASE)


_CANCELLED_BACKUPS: set[str] = set()


class BackupCancelledError(Exception):
    pass


def cancel_backup(backup_id: str) -> None:
    _CANCELLED_BACKUPS.add(str(backup_id))


def is_backup_cancelled(backup_id: str) -> bool:
    return str(backup_id) in _CANCELLED_BACKUPS


def clear_cancelled_backup(backup_id: str) -> None:
    _CANCELLED_BACKUPS.discard(str(backup_id))


def artifact_path(backup_id: BackupJobId) -> str:
    return f"{backup_id}.tar.gz.enc"


@dataclass(frozen=True, slots=True)
class _ArchiveEntry:
    metadata: os.stat_result
    linkname: str = ""


@dataclass(frozen=True, slots=True)
class _ArchiveInventory:
    root: Path
    generation: tuple[int, int]
    primary_world: str
    entries: dict[str, _ArchiveEntry]


class BackupSaga:
    def __init__(
        self,
        saga_orchestrator: SagaOrchestrator,
        event_bus: EventBus | None = None,
    ) -> None:
        self._saga = saga_orchestrator
        self._event_bus = event_bus
        self._result_size: int = 0
        self._result_checksum: str = ""
        self._result_storage_path: str = ""
        self._temp_dir: str | None = None
        self._tar_path: str | None = None
        self._enc_path: str | None = None
        self._upload_started = False
        self._inventory: _ArchiveInventory | None = None

    def _resolve_event_bus(self) -> EventBus | None:
        return self._event_bus if self._event_bus is not None else get_optional_event_bus()

    async def execute(
        self,
        backup_id: BackupJobId,
        server_id: ServerId,
        storage: StorageBackend,
        encryption: BackupEncryption | None = None,
        backup_type: BackupType = BackupType.FULL,
        *,
        expected_live_dir: Path | None = None,
    ) -> VerifiedBackupArtifact | None:
        mandatory = expected_live_dir is not None
        if mandatory:
            async with UnitOfWork() as uow:
                job = await SQLBackupRepository(uow.session).get_job(backup_id)
                self._require_pending_tier1_backup(job, server_id, backup_type)

        # A required backup runs under the offline maintenance lease. A stale
        # running status in the server row must not trigger an online save.
        steps = [
            SagaStep(
                "compress_backup",
                self._compress(backup_id, server_id, backup_type, expected_live_dir),
            ),
            SagaStep("encrypt_backup", self._encrypt(backup_id, encryption)),
            SagaStep("upload_backup", self._upload(backup_id, storage, mandatory)),
            SagaStep(
                "verify_backup",
                self._verify(backup_id, storage, encryption, server_id, expected_live_dir),
            ),
        ]
        if not mandatory:
            steps.insert(0, SagaStep("save_world", self._save_world(backup_id, server_id)))

        # A verified publication is retained if the completion transaction's
        # outcome is uncertain, so a committed pin never points at deleted data.
        verified = False
        try:
            try:
                async with timeout(BACKUP_TIMEOUT_SECONDS if mandatory else None):
                    instance = await self._saga.create_saga(
                        "backup", steps, timeout_seconds=BACKUP_TIMEOUT_SECONDS
                    )
                    result = await self._saga.execute(instance.saga_id)
            except TimeoutError as exc:
                if not mandatory:
                    raise
                reason = "Required backup timed out"
                await self._persist_result(
                    backup_id, server_id, backup_type, mandatory, failure=reason, timed_out=True
                )
                raise BackupAdmissionError(reason) from exc
            except asyncio.CancelledError:
                if mandatory:
                    try:
                        await self._persist_result(
                            backup_id,
                            server_id,
                            backup_type,
                            mandatory,
                            failure="Required backup was cancelled",
                            timed_out=True,
                        )
                    except Exception:
                        logger.exception("Could not record cancellation of backup %s", backup_id)
                raise

            cancelled = is_backup_cancelled(str(backup_id))
            verified = result.status is SagaStatus.COMPLETED and not (mandatory and cancelled)
            if verified:
                await self._persist_result(backup_id, server_id, backup_type, mandatory)
                if mandatory:
                    return VerifiedBackupArtifact(
                        self._result_size, self._result_checksum, self._result_storage_path
                    )
                return None

            reason = result.error or "Backup saga failed"
            if mandatory:
                if cancelled:
                    reason = "Required backup was cancelled"
                elif detail := result.steps[result.current_step].error:
                    reason = f"{reason}: {detail}"
            error = reason.lower()
            await self._persist_result(
                backup_id,
                server_id,
                backup_type,
                mandatory,
                failure=reason,
                timed_out=(
                    cancelled or "cancelled" in error or "timeout" in error
                    or (mandatory and "timed out" in error)
                ),
            )
            if mandatory:
                raise BackupAdmissionError(reason)
            return None
        finally:
            clear_cancelled_backup(str(backup_id))
            self._inventory = None
            self._cleanup_temp_dir()
            upload_started = self._upload_started
            self._upload_started = False
            if upload_started and not verified:
                path = artifact_path(backup_id)
                try:
                    async with asyncio.timeout(BACKUP_CLEANUP_TIMEOUT_SECONDS):
                        if await storage.delete(path):
                            logger.info("Removed failed backup publication: %s", path)
                except Exception:
                    logger.exception("Could not remove failed backup publication %s", path)

    @staticmethod
    def _require_pending_tier1_backup(
        job: BackupJob, server_id: ServerId, backup_type: BackupType
    ) -> None:
        if (
            job.server_id != server_id
            or backup_type is not BackupType.FULL
            or job.backup_type is not backup_type
            or job.tier is not BackupTier.TIER_1
            or job.status is not BackupStatus.PENDING
        ):
            raise BackupAdmissionError("Required backup has no matching pending Tier-1 backup")

    async def _persist_result(
        self,
        backup_id: BackupJobId,
        server_id: ServerId,
        backup_type: BackupType,
        mandatory: bool,
        *,
        failure: str | None = None,
        timed_out: bool = False,
    ) -> None:
        async with UnitOfWork(event_bus=self._resolve_event_bus()) as uow:
            repo = SQLBackupRepository(uow.session)
            job = await repo.get_job(backup_id)
            if mandatory:
                self._require_pending_tier1_backup(job, server_id, backup_type)
            if failure is None:
                job.mark_completed(
                    size_bytes=self._result_size,
                    checksum=self._result_checksum,
                    storage_path=self._result_storage_path,
                )
            elif timed_out:
                job.mark_failed_timeout(failure)
            else:
                job.mark_failed(failure)
            await repo.save_job(job)
            for event in job.collect_events():
                uow.add_event(event)
            await uow.commit()

    def _save_world(self, backup_id: BackupJobId, server_id: ServerId):
        async def fn() -> None:
            if is_backup_cancelled(str(backup_id)):
                raise BackupCancelledError(f"Backup {backup_id} cancelled due to timeout")
            if not await self._server_is_running(server_id):
                logger.info(
                    "World save not required — server %s is not running (backup %s)",
                    server_id,
                    backup_id,
                )
                return

            server = await self._load_server(server_id)
            if not server.runtime or not server.runtime.external_id:
                raise RuntimeError(
                    f"Server {server_id} is running but has no runtime handle — "
                    f"cannot send save-all for backup {backup_id}",
                )

            from app.modules.server.domain.value_objects import (
                build_server_handle,
                default_provider_for_platform,
            )
            from app.modules.server.infrastructure.providers import provider_factory

            provider_type = server.runtime.provider or default_provider_for_platform()
            handle = build_server_handle(server, provider_type)
            provider = provider_factory.get(provider_type)
            baseline_lines = await provider.console(handle, tail=200)
            await provider.execute_command(handle, "save-all")
            await self._wait_for_save_confirmed(
                backup_id, server_id, provider, handle, baseline_lines=baseline_lines
            )
            logger.info(
                "Save-all confirmed for server %s (backup %s) — proceeding with backup",
                server_id,
                backup_id,
            )

        return fn

    async def _wait_for_save_confirmed(
        self,
        backup_id: BackupJobId,
        server_id: ServerId,
        provider,
        handle: ServerHandle,
        baseline_lines: list[str] | None = None,
    ) -> None:
        deadline = time.monotonic() + SAVE_ALL_CONFIRMATION_TIMEOUT_S
        base = baseline_lines or []

        while True:
            lines = await provider.console(handle, tail=200)
            # Extract only lines that appeared after the baseline snapshot
            new_lines = lines
            if base:
                max_k = min(len(base), len(lines))
                matched = False
                for k in range(max_k, 0, -1):
                    if base[-k:] == lines[:k]:
                        new_lines = lines[k:]
                        matched = True
                        break
                if not matched and len(lines) > len(base):
                    new_lines = lines[len(base):]

            for line in new_lines:
                if _SAVE_CONFIRMED_RE.search(line):
                    return
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"save-all confirmation not observed within "
                    f"{SAVE_ALL_CONFIRMATION_TIMEOUT_S:.0f}s for server {server_id}, "
                    f"backup {backup_id}",
                )
            await asyncio.sleep(SAVE_ALL_POLL_INTERVAL_S)

    def _compress(
        self,
        backup_id: BackupJobId,
        server_id: ServerId,
        backup_type: BackupType = BackupType.FULL,
        expected_live_dir: Path | None = None,
    ):
        async def fn() -> None:
            if is_backup_cancelled(str(backup_id)):
                raise BackupCancelledError(f"Backup {backup_id} cancelled due to timeout")
            server_dir, primary_world = await self._resolve_server_dir(server_id)
            self._temp_dir = tempfile.mkdtemp(
                prefix=f"{IDENTITY.temp_prefix_new}backup-{str(backup_id)[:8]}-"
            )
            self._tar_path = os.path.join(self._temp_dir, f"{backup_id}.tar.gz")
            tar_path = self._tar_path

            def capture() -> _ArchiveInventory | None:
                source = Path(server_dir)
                inventory = None
                if expected_live_dir is not None:
                    source, generation = self._source_generation(source, expected_live_dir)
                    if "/" in validate_canonical_relpath(primary_world):
                        raise ValueError("Primary world must name a directory directly under live")
                    world = source / primary_world
                    if not world.is_dir() or world.is_symlink():
                        raise FileNotFoundError(f"Primary world directory not found: {world}")
                    inventory = _ArchiveInventory(
                        source,
                        generation,
                        primary_world,
                        self._capture_inventory(source, primary_world, backup_type),
                    )
                self._write_tar(
                    tar_path, str(source), primary_world, backup_type, backup_id=str(backup_id)
                )
                return inventory

            self._inventory = await asyncio.to_thread(capture)
            if is_backup_cancelled(str(backup_id)):
                raise BackupCancelledError(f"Backup {backup_id} cancelled due to timeout")
            logger.info(
                "Backup compressed: %s (%d bytes)",
                backup_id,
                os.path.getsize(self._tar_path),
            )

        return fn

    def _encrypt(self, backup_id: BackupJobId, encryption: BackupEncryption | None):
        async def fn() -> None:
            if is_backup_cancelled(str(backup_id)):
                raise BackupCancelledError(f"Backup {backup_id} cancelled due to timeout")
            if encryption is None:
                raise RuntimeError(f"Encryption is required to complete backup {backup_id}")
            if not self._tar_path or not os.path.exists(self._tar_path):
                raise RuntimeError(f"Compressed artifact missing for backup {backup_id}")
            self._enc_path = f"{self._tar_path}.enc"

            def _encrypt_file_sync() -> tuple[int, int]:
                chunks: list[bytes] = []
                with open(self._tar_path, "rb") as f:
                    while chunk := f.read(STREAM_CHUNK_SIZE):
                        chunks.append(chunk)
                plaintext = b"".join(chunks)
                encrypted = encryption.encrypt(plaintext)
                with open(self._enc_path, "wb") as f:
                    for offset in range(0, len(encrypted), STREAM_CHUNK_SIZE):
                        f.write(encrypted[offset : offset + STREAM_CHUNK_SIZE])
                return len(plaintext), len(encrypted)

            pt_len, enc_len = await asyncio.to_thread(_encrypt_file_sync)
            os.remove(self._tar_path)
            if is_backup_cancelled(str(backup_id)):
                raise BackupCancelledError(f"Backup {backup_id} cancelled due to timeout")
            logger.info(
                "Backup encrypted: %s (%d bytes plaintext -> %d bytes ciphertext)",
                backup_id,
                pt_len,
                enc_len,
            )

        return fn

    def _upload(
        self,
        backup_id: BackupJobId,
        storage: StorageBackend,
        mandatory: bool = False,
    ):
        async def fn() -> None:
            if is_backup_cancelled(str(backup_id)):
                raise BackupCancelledError(f"Backup {backup_id} cancelled due to timeout")
            if not self._enc_path or not os.path.exists(self._enc_path):
                raise RuntimeError(f"Encrypted artifact missing for backup {backup_id}")

            def _read_enc_chunks() -> tuple[bytes, str]:
                chunks: list[bytes] = []
                digest = hashlib.sha256()
                with open(self._enc_path, "rb") as f:
                    while chunk := f.read(STREAM_CHUNK_SIZE):
                        digest.update(chunk)
                        chunks.append(chunk)
                return b"".join(chunks), digest.hexdigest()

            encrypted, checksum = await asyncio.to_thread(_read_enc_chunks)
            path = artifact_path(backup_id)
            if mandatory and await storage.exists(path):
                raise RuntimeError(f"Backup artifact already exists: {path}")
            self._upload_started = mandatory
            result = await storage.write(path, encrypted)
            self._upload_started = True
            if mandatory and not result.success:
                raise RuntimeError(f"Backup publication failed: {result.error or path}")
            self._result_size = len(encrypted)
            self._result_checksum = checksum
            self._result_storage_path = path
            logger.info(
                "Backup uploaded: %s -> %s (%d bytes, sha256=%s)",
                backup_id,
                path,
                self._result_size,
                self._result_checksum[:16],
            )
            self._cleanup_temp_dir()

        return fn

    def _verify(
        self,
        backup_id: BackupJobId,
        storage: StorageBackend,
        encryption: BackupEncryption | None,
        server_id: ServerId,
        expected_live_dir: Path | None,
    ):
        async def fn() -> None:
            if is_backup_cancelled(str(backup_id)):
                raise BackupCancelledError(f"Backup {backup_id} cancelled due to timeout")
            path = artifact_path(backup_id)
            data = await storage.read(path)
            actual_size = len(data)
            if actual_size != self._result_size:
                raise RuntimeError(
                    f"Backup {backup_id} size mismatch: expected {self._result_size}, got {actual_size}",
                )
            actual_checksum = await asyncio.to_thread(lambda: hashlib.sha256(data).hexdigest())
            if actual_checksum != self._result_checksum:
                raise RuntimeError(
                    f"Backup {backup_id} checksum mismatch: expected {self._result_checksum}, got {actual_checksum}",
                )
            if expected_live_dir is not None:
                assert encryption is not None and self._inventory is not None
                inventory = self._inventory
                await asyncio.to_thread(self._verify_inventory, data, encryption, inventory)
                server_dir, primary_world = await self._resolve_server_dir(server_id)
                root, generation = self._source_generation(Path(server_dir), expected_live_dir)
                if (root, generation, primary_world) != (
                    inventory.root,
                    inventory.generation,
                    inventory.primary_world,
                ):
                    raise RuntimeError("Backup source generation changed during capture")
                self._inventory = None
            logger.info(
                "Backup verified: %s (%d bytes, sha256=%s)",
                backup_id,
                actual_size,
                actual_checksum[:16],
            )

        return fn

    def _cleanup_temp_dir(self) -> None:
        if self._temp_dir and os.path.isdir(self._temp_dir):
            shutil.rmtree(self._temp_dir, ignore_errors=True)
            self._temp_dir = None

    @staticmethod
    def _source_generation(source: Path, expected: Path) -> tuple[Path, tuple[int, int]]:
        root = Path(os.path.abspath(source))
        if root != Path(os.path.abspath(expected)) or root.resolve(strict=True) != root:
            raise ValueError(
                f"Backup source {source} does not match expected live directory {expected}"
            )
        metadata = root.lstat()
        if not stat.S_ISDIR(metadata.st_mode):
            raise ValueError(f"Backup source is not a directory: {root}")
        return root, (metadata.st_dev, metadata.st_ino)

    @classmethod
    def _capture_inventory(
        cls, root: Path, primary_world: str, backup_type: BackupType
    ) -> dict[str, _ArchiveEntry]:
        """Enumerate the selected filesystem scope separately from tar generation."""
        pending = list(cls._archive_sources(root, primary_world, backup_type))
        entries: dict[str, _ArchiveEntry] = {}
        while pending:
            source, name = pending.pop()
            validate_canonical_relpath(name)
            metadata = source.lstat()
            mode = metadata.st_mode
            if stat.S_ISDIR(mode):
                pending.extend((child, f"{name}/{child.name}") for child in source.iterdir())
            elif stat.S_ISLNK(mode):
                entries[name] = _ArchiveEntry(metadata, os.readlink(source))
                continue
            elif not stat.S_ISREG(mode):
                raise ValueError(f"Unsupported entry in backup source: {name}")
            entries[name] = _ArchiveEntry(metadata)
        primary = entries.get(primary_world)
        if primary is None or not stat.S_ISDIR(primary.metadata.st_mode):
            raise FileNotFoundError(f"Primary world directory not found: {root / primary_world}")
        return entries

    @staticmethod
    def _verify_inventory(
        ciphertext: bytes, encryption: BackupEncryption, inventory: _ArchiveInventory
    ) -> None:
        # Match restore's link-safety rules without extracting into any directory.
        from app.modules.backup.application.restore_service import _validate_tar_member_link

        try:
            plaintext = encryption.decrypt(ciphertext)
        except InvalidTag as exc:
            raise ValueError("Published backup is not decryptable") from exc

        entries = inventory.entries
        seen: set[str] = set()
        with (
            gzip.GzipFile(fileobj=io.BytesIO(plaintext), mode="rb") as stream,
            tarfile.open(fileobj=stream, mode="r:") as archive,
        ):
            for _ in entries:
                member = archive.next()
                if member is None:
                    raise ValueError("Backup archive inventory is incomplete")
                name = member.name
                entry = entries.get(name)
                if entry is None or name in seen:
                    raise ValueError(f"Unexpected member in backup archive inventory: {name!r}")
                mode = entry.metadata.st_mode
                if member.islnk() or member.issym():
                    _validate_tar_member_link(member)
                    tarfile.data_filter(member, str(inventory.root))
                if member.islnk():
                    matches = (
                        stat.S_ISREG(mode)
                        and member.size == 0
                        and member.linkname in seen
                        and os.path.samestat(entry.metadata, entries[member.linkname].metadata)
                    )
                elif member.issym():
                    matches = (
                        stat.S_ISLNK(mode)
                        and member.size == 0
                        and member.linkname == entry.linkname
                    )
                elif member.isdir():
                    matches = stat.S_ISDIR(mode) and member.size == 0
                else:
                    matches = (
                        member.type in (tarfile.REGTYPE, tarfile.AREGTYPE)
                        and stat.S_ISREG(mode)
                        and member.size == entry.metadata.st_size
                    )
                if not matches:
                    raise ValueError(f"Backup archive inventory mismatch for {name!r}")
                seen.add(name)

            # offset is just past the last member's padded payload. Read all
            # remaining zero blocks, including gzip's integrity check at EOF.
            stream.seek(archive.offset)
            trailer_bytes = 0
            while chunk := stream.read(STREAM_CHUNK_SIZE):
                if chunk.strip(b"\0"):
                    raise ValueError("Unexpected data after backup archive inventory")
                trailer_bytes += len(chunk)
            if trailer_bytes < 2 * tarfile.BLOCKSIZE:
                raise ValueError("Backup archive is missing its end marker")

    def _write_tar(
        self,
        tar_path: str,
        server_dir: str,
        primary_world: str = "world",
        backup_type: BackupType = BackupType.FULL,
        backup_id: str = "",
    ) -> None:
        root = Path(server_dir)

        required_suffix = {
            BackupType.WORLDS: "",
            BackupType.WORLD: "",
            BackupType.NETHER: "_nether",
            BackupType.END: "_the_end",
        }.get(backup_type)
        if required_suffix is not None:
            required_dir = root / f"{primary_world}{required_suffix}"
            if not required_dir.is_dir():
                raise FileNotFoundError(f"World directory not found: {required_dir}")

        with tarfile.open(tar_path, "w:gz") as tar:
            def check_cancelled(member: tarfile.TarInfo) -> tarfile.TarInfo:
                if backup_id and is_backup_cancelled(backup_id):
                    raise BackupCancelledError(f"Backup {backup_id} cancelled due to timeout")
                return member

            for candidate, name in self._archive_sources(root, primary_world, backup_type):
                tar.add(candidate, arcname=name, filter=check_cancelled if backup_id else None)

    @staticmethod
    def _archive_sources(
        root: Path, primary_world: str, backup_type: BackupType
    ) -> Iterator[tuple[Path, str]]:
        dim_suffixes = _BACKUP_TYPE_DIMS[backup_type]
        for suffix in dim_suffixes:
            name = f"{primary_world}{suffix}"
            candidate = root / name
            if candidate.is_dir():
                yield candidate, name

        # Use a separate namespace so playerdata from a nonselected dimension
        # cannot be restored as a whole world.
        if dim_suffixes and len(dim_suffixes) < len(DIMENSION_SUFFIXES):
            for suffix in DIMENSION_SUFFIXES:
                if suffix in dim_suffixes:
                    continue
                name = f"{primary_world}{suffix}"
                candidate = root / name / "playerdata"
                if candidate.is_dir():
                    yield candidate, f"mcs_playerdata/{name}/playerdata"

        if backup_type in (BackupType.FULL, BackupType.PLUGINS):
            candidate = root / "plugins"
            if candidate.is_dir():
                yield candidate, "plugins"
        if backup_type in (BackupType.FULL, BackupType.CONFIG):
            for name in CONFIG_FILES:
                candidate = root / name
                if candidate.is_file():
                    yield candidate, name

    async def _resolve_server_dir(self, server_id: ServerId) -> tuple[str, str]:
        async with UnitOfWork() as uow:
            repo = SQLServerRepository(uow.session)
            server = await repo.get(server_id)
            if server.deployment is None or not server.deployment.root_path:
                raise ValueError(f"Server {server_id} has no deployment root path — cannot back up")
            primary_world = server.deployment.primary_world or "world"
            return server.deployment.server_directory(), primary_world

    async def _server_is_running(self, server_id: ServerId) -> bool:
        async with UnitOfWork() as uow:
            repo = SQLServerRepository(uow.session)
            server = await repo.get(server_id)
            return server.status.value == "running"

    async def _load_server(self, server_id: ServerId):
        async with UnitOfWork() as uow:
            repo = SQLServerRepository(uow.session)
            return await repo.get(server_id)
