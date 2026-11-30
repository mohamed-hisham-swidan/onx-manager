"""Active-lock detection for pinned backup safety artifacts.

A pinned backup is *actively locked* while a still-existing server has an
in-flight upgrade or refresh journal that references it.  Historical pins on
deleted servers, confirmed upgrades, or terminal journals are considered
stale and may be released by an operator.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.server.infrastructure.models import ServerModel
from app.modules.versioning.infrastructure.models import (
    RefreshJournalModel,
    ServerUpgradeModel,
)

# Keep in sync with the upgrade lifecycle.  ``aborted`` is accepted as a
# terminal alias even though the current orchestrator does not emit it.
TERMINAL_UPGRADE_STATUSES: frozenset[str] = frozenset(
    {"confirmed", "rolled_back", "failed", "cancelled", "aborted"}
)


@dataclass
class BackupLockSummary:
    """Batch view of which backups are system-created and/or actively locked."""

    system_backup_ids: set[str] = field(default_factory=set)
    actively_locked_backup_ids: set[str] = field(default_factory=set)


async def _server_exists(session: AsyncSession, server_id: str) -> bool:
    result = await session.execute(
        select(ServerModel.id).where(ServerModel.id == str(server_id)).limit(1)
    )
    return result.scalar_one_or_none() is not None


async def is_backup_actively_locked(
    session: AsyncSession,
    backup_id: str,
    server_id: str,
) -> bool:
    """Return whether ``backup_id`` is referenced by an in-flight operation.

    A deleted server can never actively lock a backup: its safety artifacts are
    historical and must remain deletable.
    """

    backup_key = str(backup_id)
    server_key = str(server_id)
    if not await _server_exists(session, server_key):
        return False

    upgrade_hit = await session.scalar(
        select(ServerUpgradeModel.id)
        .where(
            ServerUpgradeModel.server_id == server_key,
            ServerUpgradeModel.pre_upgrade_backup_id == backup_key,
            ~ServerUpgradeModel.status.in_(tuple(TERMINAL_UPGRADE_STATUSES)),
        )
        .limit(1)
    )
    if upgrade_hit is not None:
        return True

    journal_hit = await session.scalar(
        select(RefreshJournalModel.journal_id)
        .where(
            RefreshJournalModel.server_id == server_key,
            RefreshJournalModel.pre_upgrade_backup_id == backup_key,
            RefreshJournalModel.terminal.is_(False),
        )
        .limit(1)
    )
    return journal_hit is not None


async def collect_backup_lock_summary(
    session: AsyncSession,
    backup_ids: Iterable[str],
) -> BackupLockSummary:
    """Collect system-origin and actively-locked backup IDs in two queries."""

    requested = {str(backup_id) for backup_id in backup_ids}
    summary = BackupLockSummary()
    if not requested:
        return summary

    upgrade_rows = (
        await session.execute(
            select(
                ServerUpgradeModel.pre_upgrade_backup_id,
                ServerUpgradeModel.server_id,
                ServerUpgradeModel.status,
            ).where(ServerUpgradeModel.pre_upgrade_backup_id.in_(requested))
        )
    ).all()
    journal_rows = (
        await session.execute(
            select(
                RefreshJournalModel.pre_upgrade_backup_id,
                RefreshJournalModel.server_id,
                RefreshJournalModel.terminal,
            ).where(RefreshJournalModel.pre_upgrade_backup_id.in_(requested))
        )
    ).all()

    referenced_servers = {
        str(row[1]) for row in (*upgrade_rows, *journal_rows) if row[0] is not None
    }
    existing_servers: set[str] = set()
    if referenced_servers:
        existing_servers = {
            str(server_id)
            for server_id in (
                await session.execute(
                    select(ServerModel.id).where(ServerModel.id.in_(referenced_servers))
                )
            )
            .scalars()
            .all()
        }

    for backup_id, server_id, status in upgrade_rows:
        if backup_id is None:
            continue
        backup_key = str(backup_id)
        summary.system_backup_ids.add(backup_key)
        if (
            str(server_id) in existing_servers
            and str(status) not in TERMINAL_UPGRADE_STATUSES
        ):
            summary.actively_locked_backup_ids.add(backup_key)

    for backup_id, server_id, terminal in journal_rows:
        if backup_id is None:
            continue
        backup_key = str(backup_id)
        summary.system_backup_ids.add(backup_key)
        if str(server_id) in existing_servers and not bool(terminal):
            summary.actively_locked_backup_ids.add(backup_key)

    return summary
