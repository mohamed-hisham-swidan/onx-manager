from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Column, DateTime, Integer, String, Text, delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.persistence.base import Base
from app.modules.backup.domain.aggregate import BackupTier, BackupType, parse_backup_tier
from app.modules.server.infrastructure.models import ServerModel
from app.tasks.base import TaskStatus
from app.tasks.queue import (
    ACTIVE_TASK_STATUSES,
    SCHEDULE_MISFIRE_GRACE_SECONDS,
    TERMINAL_TASK_STATUSES,
    InProcessQueue,
    TaskModel,
)

logger = logging.getLogger("onx.tasks.scheduler")


ALLOWED_SERVER_TASKS: frozenset[str] = frozenset({"run_backup_task"})
ALLOWED_GLOBAL_TASKS: frozenset[str] = frozenset(
    {"run_backup_task", "run_cleanup_task", "run_metrics_collection"}
)
MIN_USER_SCHEDULE_INTERVAL_SECONDS: float = 60.0

_CLEANUP_RETENTION_KEYS: tuple[str, ...] = (
    "retention_days",
    "log_retention_days",
    "metrics_retention_days",
    "task_retention_days",
    "idempotency_ttl_hours",
    "activity_retention_days",
    "operation_retention_days",
)


def validate_cleanup_params(params: dict[str, Any] | None) -> dict[str, Any]:
    """Validate cleanup task parameters, enforcing retention >= 1."""
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise ValueError("Cleanup parameters must be a JSON object")
    for key in _CLEANUP_RETENTION_KEYS:
        if key not in params or params[key] is None:
            continue
        val = params[key]
        if isinstance(val, bool) or not isinstance(val, int) or val < 1:
            raise ValueError(f"{key} must be an integer >= 1")
    return params


def schedule_scope(
    task_name: str,
    params: dict[str, Any],
) -> tuple[str | None, str | None, dict[str, Any]]:
    """Normalize the authorized payload before storing an immutable task target."""
    if task_name != "run_backup_task":
        if "server_id" in params or "tier" in params:
            raise ValueError("This task is global and does not accept a server or backup tier")
        return None, None, params

    server_id = params.get("server_id")
    if not isinstance(server_id, str) or not server_id.strip() or len(server_id) > 36:
        raise ValueError("A backup schedule requires a valid server_id")
    unsupported = params.keys() - {
        "server_id",
        "tier",
        "backup_type",
        "archive_format",
        "include_cas_jars",
        "encrypt",
    }
    if unsupported:
        raise ValueError(
            f"Unsupported scheduled backup parameters: {', '.join(sorted(unsupported))}"
        )
    tier = parse_backup_tier(params.get("tier", BackupTier.TIER_1))
    backup_type = BackupType(params.get("backup_type", BackupType.FULL))
    if tier == BackupTier.TIER_2 and backup_type != BackupType.FULL:
        raise ValueError("Tier 2 schedules require a full backup")
    if params.get("archive_format", "tar.zst") not in ("tar.zst", "tar.gz"):
        raise ValueError("archive_format must be tar.zst or tar.gz")
    for flag in ("include_cas_jars", "encrypt"):
        if flag in params and params[flag] is not None and not isinstance(params[flag], bool):
            raise ValueError(f"{flag} must be a boolean")
    return server_id, tier.value, {**params, "tier": tier.value, "backup_type": backup_type.value}


class CronJobModel(Base):
    __tablename__ = "cron_jobs"

    id = Column(String(36), primary_key=True)
    name = Column(String(128), nullable=False, unique=True)
    cron_expression = Column(String(64), nullable=False)
    task_name = Column(String(128), nullable=False)
    params_json = Column(Text, nullable=False, default="{}")
    enabled = Column(Integer, nullable=False, default=1)
    last_run_at = Column(DateTime(timezone=True), nullable=True)  # dispatch, not success
    last_success_at = Column(DateTime(timezone=True), nullable=True)
    server_id = Column(String(36), nullable=True, index=True)
    backup_tier = Column(String(16), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)


async def lock_schedule_server(session: AsyncSession, server_id: str) -> bool:
    """Serialize task/schedule admission against server deletion (SQLite and PostgreSQL)."""
    result = await session.execute(
        update(ServerModel).where(ServerModel.id == server_id).values(status=ServerModel.status)
    )
    return result.rowcount == 1


async def retire_schedules(
    session: AsyncSession,
    *,
    schedule_id: str | None = None,
    server_id: str | None = None,
) -> list[str]:
    """Delete schedules and cancel only unclaimed executions in the caller's transaction."""
    predicate = (
        CronJobModel.id == schedule_id
        if schedule_id is not None
        else CronJobModel.server_id == server_id
    )
    retired = list(
        (
            await session.execute(delete(CronJobModel).where(predicate).returning(CronJobModel.id))
        ).scalars()
    )
    task_scope = TaskModel.schedule_id.in_(retired)
    if server_id is not None:
        task_scope = or_(task_scope, TaskModel.server_id == server_id)
    await session.execute(
        update(TaskModel)
        .where(task_scope, TaskModel.status == TaskStatus.PENDING)
        .values(
            status=TaskStatus.CANCELLED,
            completed_at=datetime.now(UTC),
            error="Schedule or server retired before execution",
        )
    )
    return retired


class Scheduler:
    def __init__(self, session_factory: Callable[[], Awaitable[AsyncSession]]) -> None:
        self._session_factory = session_factory
        self._aps: Any = None
        self._task_queue: InProcessQueue | None = None
        self._dispatch_lock = asyncio.Lock()
        self._running = False
        self._stopping = False

    def set_task_queue(self, queue: InProcessQueue) -> None:
        self._task_queue = queue

    def _is_shutdown_cancellation(self) -> bool:
        return self._stopping or not self._running

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._stopping = False

        import logging

        from apscheduler.schedulers.asyncio import AsyncIOScheduler

        logging.getLogger("apscheduler.executors.default").setLevel(logging.ERROR)
        self._aps = AsyncIOScheduler()

        jobs = await self._load_jobs()
        for job in jobs:
            try:
                self.schedule_job(job)
            except Exception as exc:
                logger.warning(
                    "Skipping invalid persisted schedule '%s' (%s): %s",
                    getattr(job, "name", "?"),
                    getattr(job, "cron_expression", "?"),
                    exc,
                )

        self._aps.start()

    async def stop(self) -> None:
        self._stopping = True
        self._running = False
        if self._aps:
            self._aps.shutdown(wait=False)
        # A committing APS callback must settle before database shutdown.
        async with self._dispatch_lock:
            pass

    @classmethod
    def _validate_expression(
        cls,
        expression: str,
        *,
        min_interval_seconds: float = MIN_USER_SCHEDULE_INTERVAL_SECONDS,
    ) -> None:
        import math

        from apscheduler.triggers.cron import CronTrigger

        if not isinstance(expression, str) or not expression.strip():
            raise ValueError(f"Invalid schedule expression: {expression!r}")

        if expression.startswith("interval:"):
            parts = expression.split(":")
            if len(parts) != 2 or not parts[1]:
                raise ValueError(f"Invalid interval expression: {expression!r}")
            secs_str = parts[1].rstrip("s")
            try:
                secs = float(secs_str)
            except ValueError as exc:
                raise ValueError(f"Invalid interval expression: {expression!r}") from exc
            if not math.isfinite(secs) or secs <= 0:
                raise ValueError(
                    f"Interval duration must be a positive finite number: {expression!r}"
                )
            if secs < min_interval_seconds:
                min_s = int(min_interval_seconds)
                raise ValueError(f"Interval duration must be at least {min_s}s: {expression!r}")
        else:
            parsed = cls._parse_cron(expression)
            if min_interval_seconds >= 60.0 and "second" in parsed:
                sec_field = parsed["second"].strip()
                if not sec_field.isdigit() or not (0 <= int(sec_field) <= 59):
                    raise ValueError(
                        f"Sub-minute cron second schedules are not allowed: {expression!r}"
                    )
            try:
                CronTrigger(**parsed)
            except Exception as exc:
                raise ValueError(f"Invalid cron expression {expression!r}: {exc}") from exc

    def _validate_cron_expression(
        self,
        expression: str,
        *,
        min_interval_seconds: float = MIN_USER_SCHEDULE_INTERVAL_SECONDS,
    ) -> None:
        self._validate_expression(expression, min_interval_seconds=min_interval_seconds)

    async def add_job(
        self,
        name: str,
        cron_expression: str,
        task_name: str,
        params: dict[str, Any] | None = None,
    ) -> None:
        min_interval = (
            0.0 if task_name == "run_metrics_collection" else MIN_USER_SCHEDULE_INTERVAL_SECONDS
        )
        self._validate_cron_expression(cron_expression, min_interval_seconds=min_interval)
        job_id = uuid.uuid4().hex
        now = datetime.now(UTC)
        server_id, tier, payload = schedule_scope(task_name, params or {})
        async with await self._session_factory() as session:
            if server_id and not await lock_schedule_server(session, server_id):
                raise ValueError(f"Server {server_id!r} does not exist")
            model = CronJobModel(
                id=job_id,
                name=name,
                cron_expression=cron_expression,
                task_name=task_name,
                params_json=json.dumps(payload),
                server_id=server_id,
                backup_tier=tier,
                enabled=1,
                created_at=now,
            )
            session.add(model)
            await session.commit()

        self.schedule_job(model)

    async def remove_job(self, job_id: str) -> bool:
        async with await self._session_factory() as session:
            removed = await retire_schedules(session, schedule_id=job_id)
            await session.commit()
        self.forget_jobs(removed)
        return bool(removed)

    def forget_jobs(self, job_ids: list[str]) -> None:
        if self._aps:
            for job_id in job_ids:
                if self._aps.get_job(job_id):
                    self._aps.remove_job(job_id)

    def next_run(self, job_id: str) -> datetime | None:
        job = self._aps.get_job(job_id) if self._aps else None
        return job.next_run_time if job else None

    async def update_job_expression(self, job_name: str, new_expression: str) -> bool:
        min_interval = 0.0 if job_name == "metrics_collect" else MIN_USER_SCHEDULE_INTERVAL_SECONDS
        self._validate_cron_expression(new_expression, min_interval_seconds=min_interval)
        async with await self._session_factory() as session:
            stmt = select(CronJobModel).where(CronJobModel.name == job_name)
            result = await session.execute(stmt)
            model = result.scalar_one_or_none()
            if model is None:
                return False
            model.cron_expression = new_expression
            await session.commit()

        self.schedule_job(model)
        return True

    @staticmethod
    def _job_server_id(model: CronJobModel) -> str | None:
        """Return the server a backup job targets (column, else legacy params)."""
        if model.server_id:
            return str(model.server_id)
        if model.task_name != "run_backup_task":
            return None
        try:
            params = json.loads(model.params_json or "{}")
        except (TypeError, ValueError):
            return None
        value = params.get("server_id") if isinstance(params, dict) else None
        return str(value) if value else None

    async def _load_jobs(self) -> list[CronJobModel]:
        # Retire backup schedules whose server was deleted while the
        # scheduler was down, in one short transaction, so a doomed daily
        # backup is never loaded and fired forever.
        async with await self._session_factory() as session:
            stmt = select(CronJobModel).where(
                CronJobModel.enabled == 1,
                CronJobModel.task_name == "run_backup_task",
            )
            result = await session.execute(stmt)
            backup_jobs = list(result.scalars().all())
            if backup_jobs:
                server_rows = await session.execute(select(ServerModel.id))
                live_server_ids = {str(v) for v in server_rows.scalars().all()}
                orphan_ids = [
                    job.id
                    for job in backup_jobs
                    if (target := self._job_server_id(job)) is not None
                    and target not in live_server_ids
                ]
                for job_id in orphan_ids:
                    await retire_schedules(session, schedule_id=job_id)
                if orphan_ids:
                    await session.commit()
                    logger.info(
                        "Retired %d scheduled backup job(s) for deleted server(s): %s",
                        len(orphan_ids),
                        ", ".join(sorted(orphan_ids)),
                    )

        async with await self._session_factory() as session:
            stmt = select(CronJobModel).where(CronJobModel.enabled == 1)
            result = await session.execute(stmt)
            return list(result.scalars().all())

    @staticmethod
    def _parse_cron(expression: str) -> dict[str, str]:
        parts = expression.strip().split()
        fields = ["second", "minute", "hour", "day", "month", "day_of_week"]
        if len(parts) == 5:
            fields = ["minute", "hour", "day", "month", "day_of_week"]
        elif len(parts) == 6:
            fields = ["second", "minute", "hour", "day", "month", "day_of_week"]
        else:
            raise ValueError(f"Invalid cron expression: {expression!r} (expected 5 or 6 fields)")
        return dict(zip(fields, parts, strict=True))

    def schedule_job(self, model: CronJobModel) -> None:
        if self._aps is None or not model.enabled:
            return
        if model.task_name not in ALLOWED_GLOBAL_TASKS:
            logger.warning("Ignoring unsupported schedule %s", model.id)
            return
        if model.task_name == "run_backup_task" and not model.server_id:
            logger.warning("Ignoring unowned backup schedule %s", model.id)
            return
        if model.cron_expression.startswith("interval:"):
            secs_str = model.cron_expression.split(":")[1].rstrip("s")
            secs = float(secs_str)
            trigger_type = "interval"
            trigger_kwargs = {"seconds": secs}
        else:
            trigger_type = "cron"
            trigger_kwargs = self._parse_cron(model.cron_expression)

        async def run_job() -> None:
            try:
                await self._dispatch_job(model.id, model.cron_expression, model.server_id)
            except asyncio.CancelledError:
                if self._is_shutdown_cancellation():
                    logger.debug(
                        'Scheduled job "%s" (%s) cancelled during scheduler shutdown',
                        model.name,
                        model.task_name,
                    )
                    return
                raise

        # Coalesce near-term APScheduler misfires. Older and overlapping fires
        # are skipped, never backfilled at startup.
        self._aps.add_job(
            run_job,
            trigger=trigger_type,
            id=model.id,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=SCHEDULE_MISFIRE_GRACE_SECONDS,
            **trigger_kwargs,
        )

    async def _dispatch_job(
        self,
        job_id: str,
        expression: str,
        server_id: str | None,
    ) -> None:
        queue = self._task_queue
        if queue is None or not self._running:
            return
        async with self._dispatch_lock, await self._session_factory() as session:
            if not self._running:
                return
            if server_id and not await lock_schedule_server(session, server_id):
                return
            # Lock before inspecting overlap. Schedule retirement takes the same
            # row lock before cancelling pending tasks.
            locked = await session.execute(
                update(CronJobModel)
                .where(
                    CronJobModel.id == job_id,
                    CronJobModel.enabled == 1,
                    CronJobModel.cron_expression == expression,
                    CronJobModel.server_id == server_id,
                )
                .values(last_run_at=CronJobModel.last_run_at)
            )
            if locked.rowcount != 1:
                return
            model = await session.get(CronJobModel, job_id)
            now = datetime.now(UTC)
            scope = or_(
                TaskModel.schedule_id == job_id,
                TaskModel.server_id == server_id
                if server_id
                else TaskModel.name == model.task_name,
            )
            await session.execute(
                update(TaskModel)
                .where(
                    scope,
                    TaskModel.schedule_id.is_not(None),
                    TaskModel.status == TaskStatus.PENDING,
                    TaskModel.created_at < now - timedelta(seconds=SCHEDULE_MISFIRE_GRACE_SECONDS),
                )
                .values(
                    status=TaskStatus.CANCELLED, completed_at=now, error="Scheduled fire expired"
                )
            )
            overlapping = await session.scalar(
                select(TaskModel.task_id)
                .where(
                    scope,
                    TaskModel.status.in_(ACTIVE_TASK_STATUSES),
                )
                .limit(1)
            )
            if overlapping is None:
                task_id = uuid.uuid4().hex
                payload = model.params_json
                if model.task_name == "run_backup_task":
                    params = json.loads(payload)
                    _, _, params = schedule_scope(model.task_name, params)
                    params.update(
                        backup_id=task_id,
                        scheduled=True,
                        two_tier=model.backup_tier == BackupTier.TIER_2.value
                        or params["backup_type"] == BackupType.FULL.value,
                    )
                    payload = json.dumps(params)
                elif model.task_name == "run_metrics_collection":
                    # High-frequency observations keep the current outcome, not
                    # a new permanent task-history row every few seconds.
                    await session.execute(
                        delete(TaskModel).where(
                            TaskModel.schedule_id == job_id,
                            TaskModel.status.in_(TERMINAL_TASK_STATUSES),
                        )
                    )
                session.add(
                    TaskModel(
                        task_id=task_id,
                        name=model.task_name,
                        server_id=server_id,
                        backup_tier=model.backup_tier,
                        schedule_id=job_id,
                        params_json=payload,
                        status=TaskStatus.PENDING,
                        created_at=now,
                    )
                )
                model.last_run_at = now
            await session.commit()
        if overlapping is None:
            queue.wake()


_global_scheduler: Scheduler | None = None


def init_global_scheduler(scheduler: Scheduler) -> None:
    global _global_scheduler
    _global_scheduler = scheduler


def get_scheduler() -> Scheduler | None:
    return _global_scheduler
