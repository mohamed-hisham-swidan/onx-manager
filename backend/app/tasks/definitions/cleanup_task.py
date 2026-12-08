from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, or_, select, text, update

from app.core.persistence.db import database
from app.tasks.scheduler import validate_cleanup_params

logger = logging.getLogger(__name__)

_REFRESH_CLEANUP_BATCH_SIZE = 5000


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

        if validated.get("cleanup_events", True):
            cutoff = datetime.now(UTC) - timedelta(days=validated.get("event_retention_days", 90))
            result = await session.execute(
                text("DELETE FROM event_store WHERE created_at < :cutoff"),
                {"cutoff": cutoff},
            )
            counts["events_deleted"] = result.rowcount if result.rowcount != -1 else 0

        if validated.get("cleanup_metrics", True):
            cutoff = datetime.now(UTC) - timedelta(
                days=validated.get("metrics_retention_days", 7)
            )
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
                ).scalars().all()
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
                ).scalars().all()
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
            result = await session.execute(
                text("DELETE FROM task_queue WHERE created_at < :cutoff"),
                {"cutoff": cutoff},
            )
            counts["tasks_deleted"] = result.rowcount if result.rowcount != -1 else 0

        await session.commit()

        # MP-22 / CV-12: TTL-prune expired staging/modpacks/* & staging/upgrades/* dirs
        # while preserving any IDs referenced by active/non-terminal operations or upgrades.
        active_ids: set[str] = set()
        try:
            res_upg = await session.execute(
                text(
                    "SELECT id FROM server_upgrades "
                    "WHERE status NOT IN ('confirmed', 'rolled_back', 'failed', 'cancelled')"
                )
            )
            active_ids.update(str(row[0]) for row in res_upg.fetchall() if row and row[0])
        except Exception:
            pass
        try:
            import asyncio

            from app.modules.server.application.services.import_service import (
                cleanup_old_staging_directories,
            )

            counts["staging_dirs_deleted"] = await asyncio.to_thread(
                cleanup_old_staging_directories,
                active_ids=active_ids,
            )
        except Exception as exc:
            logger.debug("Staging directory TTL sweep skipped: %s", exc)

    logger.info("Cleanup task completed: %s", counts)
    return counts
