from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, or_, select, text, update

from app.core.persistence.db import database
from app.modules.activity.infrastructure.models import ServerActivityLogModel
from app.modules.operations.domain.enums import OperationStatus
from app.modules.operations.infrastructure.models import OperationModel, OperationStepModel
from app.modules.versioning.infrastructure.models import RefreshJournalModel, ServerUpgradeModel
from app.tasks.queue import TERMINAL_TASK_STATUSES, TaskModel
from app.tasks.scheduler import validate_cleanup_params

logger = logging.getLogger(__name__)

_REFRESH_CLEANUP_BATCH_SIZE = 5000
_LEDGER_CLEANUP_BATCH_SIZE = 5000


async def run_cleanup_task(params: dict[str, Any]) -> dict[str, Any]:
    validated = validate_cleanup_params(params)
    async with database.session_factory() as session:
        counts: dict[str, int] = {}

        if validated.get("cleanup_logs", True):
            from app.modules.auth.infrastructure.audit import AuditLogger

            cutoff = datetime.now(UTC) - timedelta(days=validated.get("log_retention_days", 30))
            audit_logger = AuditLogger(session)
            counts["logs_deleted"] = await audit_logger.prune_older_than(cutoff)

        if validated.get("cleanup_idempotency", True):
            ttl_hours = validated.get("idempotency_ttl_hours")
            if ttl_hours is None:
                try:
                    from app.core.settings_store import get_live_settings

                    ttl_hours = get_live_settings().idempotency_ttl_hours
                except RuntimeError:
                    ttl_hours = 24
            cutoff = datetime.now(UTC) - timedelta(hours=max(1, int(ttl_hours)))
            result = await session.execute(
                text("DELETE FROM idempotency_keys WHERE created_at < :cutoff"),
                {"cutoff": cutoff},
            )
            counts["idempotency_keys_deleted"] = result.rowcount if result.rowcount != -1 else 0

        if validated.get("cleanup_metrics", True):
            cutoff = datetime.now(UTC) - timedelta(days=validated.get("metrics_retention_days", 7))
            result = await session.execute(
                text("DELETE FROM metric_points WHERE recorded_at < :cutoff"),
                {"cutoff": cutoff},
            )
            counts["metric_points_deleted"] = result.rowcount if result.rowcount != -1 else 0

        if validated.get("cleanup_refresh_tokens", True):
            from app.modules.auth.infrastructure.models import (
                AuthSessionModel,
                RefreshTokenModel,
            )

            now_utc = datetime.now(UTC)
            refresh_deleted = 0

            # Retain session-scoped refresh_tokens (including revoked and consumed rows)
            # through each family's absolute_expires_at horizon for reuse detection.
            # Delete only families whose absolute horizon has elapsed, clearing self-FK
            # references first and deleting child rows explicitly for SQLite/PG FK parity.
            expired_session_ids = list(
                (
                    await session.execute(
                        select(AuthSessionModel.id)
                        .where(AuthSessionModel.absolute_expires_at <= now_utc)
                        .limit(_REFRESH_CLEANUP_BATCH_SIZE)
                    )
                )
                .scalars()
                .all()
            )
            if expired_session_ids:
                await session.execute(
                    update(RefreshTokenModel)
                    .where(RefreshTokenModel.session_id.in_(expired_session_ids))
                    .values(replaces_token_id=None)
                    .execution_options(synchronize_session=False)
                )
                del_family_tokens = await session.execute(
                    delete(RefreshTokenModel)
                    .where(RefreshTokenModel.session_id.in_(expired_session_ids))
                    .execution_options(synchronize_session=False)
                )
                if del_family_tokens.rowcount and del_family_tokens.rowcount > 0:
                    refresh_deleted += int(del_family_tokens.rowcount)

                await session.execute(
                    delete(AuthSessionModel)
                    .where(AuthSessionModel.id.in_(expired_session_ids))
                    .execution_options(synchronize_session=False)
                )

            # Expired or revoked legacy tokens have no session family to retain.
            legacy_token_ids = list(
                (
                    await session.execute(
                        select(RefreshTokenModel.id)
                        .where(
                            RefreshTokenModel.session_id.is_(None),
                            or_(
                                RefreshTokenModel.expires_at <= now_utc,
                                RefreshTokenModel.is_revoked.is_(True),
                            ),
                        )
                        .limit(_REFRESH_CLEANUP_BATCH_SIZE)
                    )
                )
                .scalars()
                .all()
            )
            if legacy_token_ids:
                await session.execute(
                    update(RefreshTokenModel)
                    .where(RefreshTokenModel.replaces_token_id.in_(legacy_token_ids))
                    .values(replaces_token_id=None)
                    .execution_options(synchronize_session=False)
                )
                del_legacy = await session.execute(
                    delete(RefreshTokenModel)
                    .where(RefreshTokenModel.id.in_(legacy_token_ids))
                    .execution_options(synchronize_session=False)
                )
                if del_legacy.rowcount and del_legacy.rowcount > 0:
                    refresh_deleted += int(del_legacy.rowcount)

            counts["refresh_tokens_deleted"] = refresh_deleted

        if validated.get("cleanup_task_queue", True):
            cutoff = datetime.now(UTC) - timedelta(days=validated.get("task_retention_days", 7))
            tasks = (
                select(TaskModel.task_id)
                .where(
                    TaskModel.status.in_(TERMINAL_TASK_STATUSES),
                    TaskModel.completed_at < cutoff,
                )
                .order_by(TaskModel.completed_at, TaskModel.task_id)
                .limit(_LEDGER_CLEANUP_BATCH_SIZE)
            )
            result = await session.execute(delete(TaskModel).where(TaskModel.task_id.in_(tasks)))
            counts["tasks_deleted"] = max(0, result.rowcount or 0)

        if validated.get("cleanup_activity", True):
            cutoff = datetime.now(UTC) - timedelta(
                days=validated.get("activity_retention_days", 30)
            )
            activity = (
                select(ServerActivityLogModel.id)
                .where(ServerActivityLogModel.timestamp < cutoff.timestamp())
                .order_by(ServerActivityLogModel.timestamp, ServerActivityLogModel.id)
                .limit(_LEDGER_CLEANUP_BATCH_SIZE)
            )
            result = await session.execute(
                delete(ServerActivityLogModel).where(ServerActivityLogModel.id.in_(activity))
            )
            counts["activity_deleted"] = max(0, result.rowcount or 0)

        if validated.get("cleanup_operations", True):
            cutoff = datetime.now(UTC) - timedelta(
                days=validated.get("operation_retention_days", 30)
            )
            # Keep failed/timed-out receipts pending explicit recovery review,
            # as well as any operation still owned by actionable recovery state.
            op_ids = list(
                (
                    await session.execute(
                        select(OperationModel.id)
                        .where(
                            OperationModel.status.in_(
                                (OperationStatus.COMPLETED, OperationStatus.CANCELLED)
                            ),
                            OperationModel.finished_at < cutoff,
                            ~select(RefreshJournalModel.journal_id)
                            .where(
                                RefreshJournalModel.server_id == OperationModel.target_id,
                                or_(
                                    RefreshJournalModel.terminal.is_(False),
                                    RefreshJournalModel.previous_tree_retained.is_(True),
                                ),
                            )
                            .exists(),
                            ~select(ServerUpgradeModel.id)
                            .where(
                                ServerUpgradeModel.operation_id == OperationModel.id,
                                ServerUpgradeModel.status.not_in(
                                    ("confirmed", "rolled_back", "cancelled")
                                ),
                            )
                            .exists(),
                        )
                        .order_by(OperationModel.finished_at, OperationModel.id)
                        .limit(_LEDGER_CLEANUP_BATCH_SIZE)
                    )
                ).scalars()
            )
            if op_ids:
                await session.execute(
                    delete(OperationStepModel).where(OperationStepModel.operation_id.in_(op_ids))
                )
                result = await session.execute(
                    delete(OperationModel).where(OperationModel.id.in_(op_ids))
                )
                counts["operations_deleted"] = max(0, result.rowcount or 0)
            else:
                counts["operations_deleted"] = 0

        if validated.get("cleanup_backup_artifacts", True):
            try:
                from app.core.config import ConfigFactory
                from app.modules.backup.application.services.orphan_artifact_cleanup import (
                    cleanup_unreferenced_backup_artifacts,
                )

                artifact_result = await cleanup_unreferenced_backup_artifacts(
                    session,
                    ConfigFactory.global_settings().backup_storage_path,
                )
                counts["backup_artifacts_deleted"] = artifact_result.deleted_files
                counts["backup_artifacts_freed_bytes"] = artifact_result.freed_bytes
                if artifact_result.deleted_files:
                    logger.info(
                        "Cleaned %d unreferenced backup artifact(s) (%d bytes)",
                        artifact_result.deleted_files,
                        artifact_result.freed_bytes,
                    )
            except Exception:
                logger.warning("Unreferenced backup artifact cleanup failed", exc_info=True)

        await session.commit()

    # The pruner owns its own write sessions and leases; release the SQLite writer first.
    from app.core.host_state import resolve_host_state_layout
    from app.modules.versioning.application.refresh_recovery import RefreshStartupReconciler

    recovery = RefreshStartupReconciler(resolve_host_state_layout())
    removed = await recovery.prune_expired_previous_trees()
    if removed:
        counts["previous_trees_deleted"] = len(removed)

    logger.info("Cleanup task completed: %s", counts)
    return counts
