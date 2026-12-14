from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import Column, DateTime, Index, Integer, String, Text, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identity import IDENTITY
from app.core.persistence.base import Base
from app.core.platform_lock import FileLock
from app.modules.server.application.lifecycle_lock import (
    LeaseToken,
    ServerLifecycleLockTimeoutError,
    get_lifecycle_lease_manager,
)
from app.modules.server.infrastructure.models import ServerModel
from app.tasks.base import TaskQueue, TaskStatus

logger = logging.getLogger(f"{IDENTITY.logger_prefix_new}.tasks.queue")

ACTIVE_TASK_STATUSES = (TaskStatus.PENDING, TaskStatus.RUNNING)
TERMINAL_TASK_STATUSES = (TaskStatus.SUCCESS, TaskStatus.FAILED, TaskStatus.CANCELLED)
SCHEDULE_MISFIRE_GRACE_SECONDS = 60
_POLL_SECONDS = 1.0
_BACKUP_TASK = "run_backup_task"

Handler = Callable[[dict[str, Any]], Awaitable[Any]]


class TaskModel(Base):
    __tablename__ = "task_queue"

    task_id = Column(String(36), primary_key=True)
    name = Column(String(128), nullable=False)
    params_json = Column(Text, nullable=False, default="{}")
    status = Column(Integer, nullable=False, default=0)
    result_json = Column(Text, nullable=True)
    error = Column(Text, nullable=True)
    delay_until = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    schedule_id = Column(String(36), nullable=True)
    server_id = Column(String(36), nullable=True)
    backup_tier = Column(String(16), nullable=True)
    claim_generation = Column(Integer, nullable=False, default=0, server_default="0")

    __table_args__ = (
        Index("ix_task_queue_ready", "status", "delay_until", "created_at"),
        Index("ix_task_queue_schedule", "schedule_id", "status"),
        Index("ix_task_queue_server", "server_id", "status"),
        Index("ix_task_queue_retention", "status", "completed_at"),
    )


@dataclass(frozen=True, slots=True)
class _Registration:
    handler: Handler
    replay_safe: bool
    reconcile: Callable[[AsyncSession, TaskModel], Awaitable[dict[str, Any] | None]] | None


class InProcessQueue(TaskQueue):
    """One worker pool per host-state directory. Age is never proof that work exited.

    A kernel lock proves the previous local panel process stopped before a new
    owner reclaims RUNNING work. Workers claim and finish by generation; stopping
    drains current effects without starting pending work or cancelling a copy.
    """

    def __init__(
        self,
        session_factory: Callable[[], Awaitable[AsyncSession]],
        *,
        lock_path: Path,
        concurrency: int = 4,
    ) -> None:
        self._session_factory = session_factory
        self._lock = FileLock(lock_path)
        self._concurrency = concurrency
        self._handlers: dict[str, _Registration] = {}
        self._wake = asyncio.Event()
        self._dispatcher: asyncio.Task[None] | None = None
        self._running_tasks: dict[asyncio.Task[None], tuple[str, str | None]] = {}
        self._stopping = False

    def register(
        self,
        name: str,
        handler: Handler,
        *,
        replay_safe: bool = False,
        reconcile: Callable[[AsyncSession, TaskModel], Awaitable[dict[str, Any] | None]]
        | None = None,
    ) -> None:
        self._handlers[name] = _Registration(handler, replay_safe, reconcile)

    async def start(self) -> None:
        if self._dispatcher is not None:
            return
        if not self._lock.acquire(0):
            raise RuntimeError(
                "Another panel owns the task queue, or its host-state lock is unavailable"
            )
        try:
            await self._recover_interrupted()
        except BaseException:
            self._lock.release()
            raise
        self._stopping = False
        self._dispatcher = asyncio.create_task(self._dispatch(), name="task-queue-dispatch")

    async def stop(self) -> None:
        if self._dispatcher is None:
            return
        self._stopping = True
        self.wake()
        # Do not release the owner on cancellation of the caller. A subsequent
        # stop can join the same dispatcher; process exit also drops the lock.
        await asyncio.shield(self._dispatcher)
        self._dispatcher = None
        self._lock.release()

    def wake(self) -> None:
        self._wake.set()

    async def enqueue(
        self,
        name: str,
        params: dict[str, Any] | None = None,
        delay: int = 0,
    ) -> str:
        if name not in self._handlers:
            raise ValueError(f"Task {name!r} has no registered handler")
        params = params or {}
        task_id = uuid.uuid4().hex
        now = datetime.now(UTC)
        server_id = params["server_id"] if name == _BACKUP_TASK else None
        tier = params.get("tier", "tier_1") if server_id else None
        async with await self._session_factory() as session:
            if server_id is not None:
                from app.tasks.scheduler import lock_schedule_server

                if not await lock_schedule_server(session, server_id):
                    raise ValueError(f"Server {server_id!r} does not exist")
            session.add(
                TaskModel(
                    task_id=task_id,
                    name=name,
                    params_json=json.dumps(params),
                    server_id=server_id,
                    backup_tier=tier,
                    status=TaskStatus.PENDING,
                    delay_until=now + timedelta(seconds=delay) if delay > 0 else None,
                    created_at=now,
                )
            )
            await session.commit()
        self.wake()
        return task_id

    async def cancel(self, task_id: str) -> bool:
        async with await self._session_factory() as session:
            result = await session.execute(
                update(TaskModel)
                .where(TaskModel.task_id == task_id, TaskModel.status == TaskStatus.PENDING)
                .values(status=TaskStatus.CANCELLED, completed_at=datetime.now(UTC))
            )
            await session.commit()
        return result.rowcount == 1

    async def get_status(self, task_id: str) -> TaskStatus:
        async with await self._session_factory() as session:
            model = await session.get(TaskModel, task_id)
            return TaskStatus(model.status) if model is not None else TaskStatus.FAILED

    async def get_result(self, task_id: str) -> Any:
        async with await self._session_factory() as session:
            model = await session.get(TaskModel, task_id)
            if model is None:
                return None
            if model.status == TaskStatus.SUCCESS:
                return json.loads(model.result_json) if model.result_json else None
            if model.status in (TaskStatus.FAILED, TaskStatus.RECOVERY_REQUIRED):
                raise RuntimeError(model.error or "Task failed")
            return None

    async def _dispatch(self) -> None:
        while not self._stopping:
            self._wake.clear()
            try:
                now = datetime.now(UTC)
                free = self._concurrency - len(self._running_tasks)
                if free:
                    active_ids = {task_id for task_id, _ in self._running_tasks.values()}
                    active_servers = {sid for _, sid in self._running_tasks.values() if sid}
                    async with await self._session_factory() as session:
                        jobs = (
                            (
                                await session.execute(
                                    select(TaskModel)
                                    .where(
                                        TaskModel.status == TaskStatus.PENDING,
                                        TaskModel.name.in_(self._handlers),
                                        or_(
                                            TaskModel.delay_until.is_(None),
                                            TaskModel.delay_until <= now,
                                        ),
                                        TaskModel.task_id.not_in(active_ids),
                                        or_(
                                            TaskModel.server_id.is_(None),
                                            TaskModel.server_id.not_in(active_servers),
                                        ),
                                    )
                                    .order_by(
                                        func.coalesce(TaskModel.delay_until, TaskModel.created_at),
                                        TaskModel.task_id,
                                    )
                                    .limit(self._concurrency * 4)
                                )
                            )
                            .scalars()
                            .all()
                        )
                    for job in jobs:
                        if self._stopping or not free:
                            break
                        if job.server_id and job.server_id in active_servers:
                            continue
                        worker = asyncio.create_task(self._run(job), name=f"task:{job.task_id}")
                        self._running_tasks[worker] = (job.task_id, job.server_id)
                        worker.add_done_callback(self._worker_finished)
                        if job.server_id:
                            active_servers.add(job.server_id)
                        free -= 1
            except Exception:
                logger.exception("Task queue could not load pending work")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=_POLL_SECONDS)
        if self._running_tasks:
            await asyncio.gather(*self._running_tasks, return_exceptions=True)

    def _worker_finished(self, worker: asyncio.Task[None]) -> None:
        self._running_tasks.pop(worker)
        if not worker.cancelled() and (error := worker.exception()) is not None:
            logger.error("Task worker could not persist its outcome", exc_info=error)
        self.wake()

    async def _run(self, job: TaskModel) -> None:
        if self._stopping:
            return
        if job.server_id:
            # Lock order: lifecycle -> task claim -> backup. Delete takes the
            # lifecycle lease before retiring schedules and cancelling pending work.
            try:
                async with get_lifecycle_lease_manager().acquire(
                    job.server_id,
                    holder=f"task:{job.task_id}",
                    wait_timeout=0,
                ) as lease:
                    await self._claim_and_run(job, lease)
            except ServerLifecycleLockTimeoutError:
                # Leave the row pending while the current lease owner is active.
                # Back off rather than immediately selecting the same busy row.
                await asyncio.sleep(_POLL_SECONDS)
        else:
            await self._claim_and_run(job)

    async def _claim_and_run(self, job: TaskModel, lease: LeaseToken | None = None) -> None:
        if self._stopping:
            return
        now = datetime.now(UTC)
        generation = job.claim_generation + 1
        async with await self._session_factory() as session:
            if job.server_id and await session.get(ServerModel, job.server_id) is None:
                await self.cancel(job.task_id)
                return
            if job.schedule_id:
                from app.tasks.scheduler import CronJobModel

                created_at = job.created_at
                if created_at.tzinfo is None:
                    created_at = created_at.replace(tzinfo=UTC)
                if created_at < now - timedelta(seconds=SCHEDULE_MISFIRE_GRACE_SECONDS):
                    await self.cancel(job.task_id)
                    return
                schedule_is_live = (
                    select(CronJobModel.id)
                    .where(
                        CronJobModel.id == job.schedule_id,
                        CronJobModel.enabled == 1,
                    )
                    .exists()
                )
            else:
                schedule_is_live = True
            claim = await session.execute(
                update(TaskModel)
                .where(
                    TaskModel.task_id == job.task_id,
                    TaskModel.status == TaskStatus.PENDING,
                    TaskModel.claim_generation == job.claim_generation,
                    schedule_is_live,
                )
                .values(status=TaskStatus.RUNNING, started_at=now, claim_generation=generation)
            )
            await session.commit()
        if claim.rowcount != 1:
            return

        registration = self._handlers[job.name]
        status = TaskStatus.SUCCESS
        error = result_json = None
        try:
            params = json.loads(job.params_json)
            if job.server_id:
                params["server_id"] = job.server_id
            if job.backup_tier:
                params["tier"] = job.backup_tier
            result = await registration.handler(params)
            if isinstance(result, dict) and result.get("status") in ("failed", "failed_timeout"):
                status = TaskStatus.FAILED
                error = str(result.get("error") or result["status"])
            elif isinstance(result, dict) and result.get("skipped"):
                status = TaskStatus.CANCELLED
            if result is not None:
                result_json = json.dumps(result)
        except Exception as exc:
            logger.exception("Task %s (%s) failed", job.task_id, job.name)
            error = f"{type(exc).__name__}: {exc}"
            status = TaskStatus.FAILED
        if lease is not None and lease.is_lost:
            status = TaskStatus.RECOVERY_REQUIRED
            error = "Server lifecycle lease was lost during task execution"
        async with await self._session_factory() as session:
            await self._finish(
                session, job, generation, status, error=error, result_json=result_json
            )
            await session.commit()

    async def _finish(
        self,
        session: AsyncSession,
        job: TaskModel,
        generation: int,
        status: TaskStatus,
        *,
        error: str | None = None,
        result_json: str | None = None,
        completed_at: datetime | None = None,
    ) -> None:
        from app.tasks.scheduler import CronJobModel

        now = completed_at or datetime.now(UTC)
        # Match retirement's schedule -> task lock order before touching both rows.
        if status == TaskStatus.SUCCESS and job.schedule_id:
            await session.execute(
                update(CronJobModel)
                .where(
                    CronJobModel.id == job.schedule_id,
                    or_(CronJobModel.last_success_at.is_(None), CronJobModel.last_success_at < now),
                    select(TaskModel.task_id)
                    .where(
                        TaskModel.task_id == job.task_id,
                        TaskModel.status == TaskStatus.RUNNING,
                        TaskModel.claim_generation == generation,
                    )
                    .exists(),
                )
                .values(last_success_at=now)
            )
        await session.execute(
            update(TaskModel)
            .where(
                TaskModel.task_id == job.task_id,
                TaskModel.status == TaskStatus.RUNNING,
                TaskModel.claim_generation == generation,
            )
            .values(status=status, result_json=result_json, error=error, completed_at=now)
        )

    async def _recover_interrupted(self) -> None:
        """Only the new kernel owner can reconcile effects left by its predecessor."""
        while True:
            async with await self._session_factory() as session:
                interrupted = (
                    (
                        await session.execute(
                            select(TaskModel)
                            .where(TaskModel.status == TaskStatus.RUNNING)
                            .limit(100)
                        )
                    )
                    .scalars()
                    .all()
                )
                if not interrupted:
                    return
                for job in interrupted:
                    registration = self._handlers.get(job.name)
                    if registration and registration.replay_safe and job.schedule_id is None:
                        # Refresh cleanup may safely resume. Scheduled housekeeping
                        # instead waits for the next tick; do not backfill missed fires.
                        job.status = TaskStatus.PENDING
                        job.started_at = None
                    elif registration and registration.replay_safe:
                        await self._finish(
                            session,
                            job,
                            job.claim_generation,
                            TaskStatus.CANCELLED,
                            error="Interrupted scheduled housekeeping; next tick will refresh",
                        )
                    else:
                        reconciled = (
                            await registration.reconcile(session, job)
                            if registration and registration.reconcile
                            else None
                        )
                        if reconciled is not None:
                            await self._finish(
                                session,
                                job,
                                job.claim_generation,
                                TaskStatus.SUCCESS,
                                result_json=json.dumps(reconciled),
                            )
                        else:
                            await self._finish(
                                session,
                                job,
                                job.claim_generation,
                                TaskStatus.RECOVERY_REQUIRED,
                                error=(
                                    "Interrupted task was not replayed; "
                                    "inspect its recorded owner and artifacts"
                                ),
                            )
                await session.commit()


_task_queue: TaskQueue | None = None


def init_task_queue(queue: TaskQueue) -> None:
    global _task_queue
    _task_queue = queue


def get_task_queue() -> TaskQueue:
    if _task_queue is None:
        raise RuntimeError("TaskQueue not initialized")
    return _task_queue
