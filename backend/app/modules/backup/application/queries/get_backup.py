from sqlalchemy import select

from app.core.persistence.db import database
from app.core.query_bus import Query, QueryHandler
from app.modules.backup.application.active_lock import collect_backup_lock_summary
from app.modules.backup.application.queries.list_backups import (
    BackupReadModel,
    resolve_backup_can_unpin,
    resolve_backup_origin,
)
from app.modules.backup.domain.repository import BackupRepository
from app.modules.backup.infrastructure.repository import SQLBackupRepository
from app.modules.server.infrastructure.models import ServerModel
from app.modules.shared.value_objects import BackupJobId


class GetBackupQuery(Query):
    backup_id: str


class GetBackupHandler(QueryHandler[GetBackupQuery]):
    async def handle(self, query: GetBackupQuery) -> BackupReadModel:
        async with database.session_factory() as session:
            repo: BackupRepository = SQLBackupRepository(session)
            job = await repo.get_job(BackupJobId(query.backup_id))
            stmt = select(ServerModel.name).where(ServerModel.id == str(job.server_id))
            server_name = (await session.execute(stmt)).scalar_one_or_none()
            summary = await collect_backup_lock_summary(session, [str(job.backup_id)])
            return BackupReadModel.from_domain(
                job,
                server_name=server_name,
                server_deleted=server_name is None,
                origin=resolve_backup_origin(job, summary),
                can_unpin=resolve_backup_can_unpin(job, summary),
            )
