from pydantic import Field

from app.api.deps import build_storage_backend
from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.config import ConfigFactory
from app.core.event_bus import EventBus
from app.core.exceptions import BackupPinnedError
from app.core.idempotency import IdempotencyKey
from app.core.persistence.unit_of_work import UnitOfWork
from app.modules.backup.application.active_lock import is_backup_actively_locked
from app.modules.backup.domain.repository import BackupRepository
from app.modules.backup.infrastructure.repository import SQLBackupRepository
from app.modules.shared.value_objects import BackupJobId

_ACTIVE_LOCK_DELETE_MESSAGE = (
    "Backup is actively locked by an in-progress upgrade or refresh"
)
_ACTIVE_LOCK_UNPIN_MESSAGE = (
    "Backup is actively locked by an in-progress upgrade or refresh and "
    "cannot be unpinned yet"
)


class DeleteBackupCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    backup_id: str
    force: bool = False
    unpin_only: bool = False


class DeleteBackupHandler(CommandHandler[DeleteBackupCommand]):
    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    async def handle(self, command: DeleteBackupCommand) -> CommandResult:
        backup_id = BackupJobId(command.backup_id)

        async with UnitOfWork(self._event_bus) as uow:
            repo: BackupRepository = SQLBackupRepository(uow.session)
            job = await repo.get_job(backup_id)

            if command.unpin_only:
                if not job.pinned:
                    return CommandResult(
                        success=True,
                        data={
                            "backup_id": command.backup_id,
                            "unpinned": False,
                            "deleted": False,
                        },
                    )
                if await is_backup_actively_locked(
                    uow.session, str(backup_id), str(job.server_id)
                ):
                    raise BackupPinnedError(
                        command.backup_id, _ACTIVE_LOCK_UNPIN_MESSAGE
                    )
                await repo.set_pinned(backup_id, False)
                await uow.commit()
                return CommandResult(
                    success=True,
                    data={
                        "backup_id": command.backup_id,
                        "unpinned": True,
                        "deleted": False,
                    },
                )

            if job.pinned:
                if not command.force:
                    raise BackupPinnedError(command.backup_id)
                if await is_backup_actively_locked(
                    uow.session, str(backup_id), str(job.server_id)
                ):
                    raise BackupPinnedError(
                        command.backup_id, _ACTIVE_LOCK_DELETE_MESSAGE
                    )
            storage_path = job.storage_path

        if storage_path:
            try:
                settings = ConfigFactory.global_settings()
                import shutil
                from pathlib import Path

                normalized_path = storage_path.replace("\\", "/")
                candidate = Path(storage_path)
                is_local_tier1_dir = "/tier1/" in normalized_path or (
                    candidate.is_absolute() and candidate.is_dir()
                )
                if is_local_tier1_dir:
                    if not candidate.is_absolute():
                        candidate = Path(settings.backup_storage_path).resolve() / candidate
                    resolved = candidate.resolve()
                    allowed_root = Path(settings.backup_storage_path).resolve()
                    if resolved.is_relative_to(allowed_root) and resolved != allowed_root:
                        if resolved.is_dir():
                            shutil.rmtree(resolved)
                        elif resolved.exists():
                            resolved.unlink()
                    else:
                        storage = build_storage_backend(settings)
                        await storage.delete(storage_path)
                else:
                    storage = build_storage_backend(settings)
                    await storage.delete(storage_path)
            except Exception as exc:
                return CommandResult(
                    success=False,
                    error=(f"Failed to delete backup artifact at {storage_path}: {exc}"),
                )

        async with UnitOfWork(self._event_bus) as uow:
            repo: BackupRepository = SQLBackupRepository(uow.session)
            job = await repo.get_job(backup_id)
            if job.pinned:
                if not command.force:
                    raise BackupPinnedError(command.backup_id)
                if await is_backup_actively_locked(
                    uow.session, str(backup_id), str(job.server_id)
                ):
                    raise BackupPinnedError(
                        command.backup_id, _ACTIVE_LOCK_DELETE_MESSAGE
                    )
                await repo.set_pinned(backup_id, False)
            job.mark_deleted()
            await repo.delete_job(backup_id)
            for event in job.collect_events():
                uow.add_event(event)
            await uow.commit()

        return CommandResult(success=True, data={"backup_id": command.backup_id})
