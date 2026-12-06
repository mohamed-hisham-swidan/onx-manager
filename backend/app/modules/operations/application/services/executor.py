from __future__ import annotations

import asyncio
import logging
import os
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import case, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.event_bus import EventBus
from app.core.persistence.db import database
from app.modules.operations.domain.aggregate import Operation
from app.modules.operations.domain.enums import OperationStatus, StepStatus
from app.modules.operations.domain.events import (
    OperationFailedEvent,
    OperationLogEvent,
    OperationStepEvent,
)
from app.modules.operations.infrastructure.models import OperationModel, OperationStepModel
from app.modules.operations.infrastructure.repository import SQLOperationRepository

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(UTC)


async def get_operation_for_update(session: AsyncSession, operation_id: str) -> Operation | None:
    # SQLite has no SELECT FOR UPDATE. Take the write lock before reading the
    # aggregate so concurrent progress, cancellation and timeout cannot save
    # stale steps, metadata or status over one another.
    await session.execute(
        update(OperationModel)
        .where(OperationModel.id == operation_id)
        .values(last_event_seq=OperationModel.last_event_seq)
        .execution_options(synchronize_session=False)
    )
    return await SQLOperationRepository(session).get(operation_id)


async def reconcile_applying_upgrade(session: AsyncSession, op: Operation) -> None:
    if not op.is_terminal:
        return
    from app.modules.versioning.infrastructure.models import ServerUpgradeModel

    # Only change the journal row still owned by this worker. Compensation or
    # a newer operation may already have taken ownership.
    values: dict[str, Any] = {
        "updated_at": op.finished_at or _utcnow(),
        "error_code": op.failure_code,
        "error_message": (op.error_message or "")[:512],
    }
    if op.status == OperationStatus.CANCELLED:
        values.update(
            status=case((ServerUpgradeModel.journal_id.is_(None), "planned"), else_="cancelled"),
            error_message="Operation cancelled by operator",
        )
    elif op.status in (OperationStatus.FAILED, OperationStatus.TIMED_OUT):
        values["status"] = "failed"
    else:
        return
    await session.execute(
        update(ServerUpgradeModel)
        .where(
            ServerUpgradeModel.operation_id == op.id,
            ServerUpgradeModel.status == "applying",
        )
        .values(**values)
    )


class OperationExecutor:
    def __init__(self, event_bus: EventBus | None = None) -> None:
        self._running_tasks: dict[str, asyncio.Task[Any]] = {}
        self._server_tasks: dict[str, str] = {}
        self._registered_operation_ids: set[str] = set()
        self._timeout_watchers: dict[str, asyncio.Task[Any]] = {}
        self._expiring_watchers: set[asyncio.Task[Any]] = set()
        self._warning_publishers: set[asyncio.Task[None]] = set()
        self._shutting_down = False
        self._event_bus = event_bus

    def register_task(
        self, operation_id: str, task: asyncio.Task[Any], *, server_id: str | None = None
    ) -> None:
        self._registered_operation_ids.add(operation_id)
        self._running_tasks[operation_id] = task
        if server_id is not None:
            self._server_tasks[server_id] = operation_id

        def _cleanup(done: asyncio.Task[Any]) -> None:
            if self._running_tasks.get(operation_id) is not done:
                return
            self._running_tasks.pop(operation_id)
            if server_id is not None and self._server_tasks.get(server_id) == operation_id:
                self._server_tasks.pop(server_id)
            watcher = self._timeout_watchers.get(operation_id)
            if watcher is not None and watcher not in self._expiring_watchers:
                self._timeout_watchers.pop(operation_id)
                watcher.cancel()

        task.add_done_callback(_cleanup)

    def has_live_task(self, operation_id: str) -> bool:
        """Return True when the operation has an active, non-done asyncio Task."""
        task = self._running_tasks.get(operation_id)
        return task is not None and not task.done()

    def get_task(self, operation_id: str) -> asyncio.Task[Any] | None:
        """Return the currently registered asyncio Task for an operation, if any."""
        return self._running_tasks.get(operation_id)

    def live_server_operation(self, server_id: str) -> str | None:
        operation_id = self._server_tasks.get(server_id)
        if operation_id is not None and self.has_live_task(operation_id):
            return operation_id
        return None

    async def wait_for_task(self, operation_id: str, *, timeout_seconds: float) -> bool:
        """Wait for unwind without propagating worker errors or cancelling the worker."""
        task = self.get_task(operation_id)
        if task is None or task.done():
            return True
        if task is asyncio.current_task():
            return False
        done, _ = await asyncio.wait((task,), timeout=timeout_seconds)
        return bool(done)

    @property
    def shutting_down(self) -> bool:
        return self._shutting_down

    def was_task_registered_and_exited(self, operation_id: str) -> bool:
        """Return True if a task was previously registered in this process and is no longer live."""
        return (
            operation_id in self._registered_operation_ids
            and not self.has_live_task(operation_id)
        )

    def cancel_task(self, operation_id: str) -> bool:
        task = self._running_tasks.get(operation_id)
        if task and not task.done():
            if not task.cancelling():
                task.cancel()
            return True
        return False

    def schedule_timeout_watch(
        self,
        operation_id: str,
        timeout_seconds: float | None,
        *,
        soft_warn_seconds: float | None = None,
    ) -> asyncio.Task[Any] | None:
        """Arm the designed per-operation timeout watcher (Stage A §5.4).

        An explicit ``soft_warn_seconds`` schedules one non-blocking warning.
        Existing callers that omit it only get the hard deadline. A warning
        at the hard deadline itself is emitted immediately before timeout.
        """
        if self._shutting_down or timeout_seconds is None or timeout_seconds <= 0:
            return None
        existing = self._timeout_watchers.get(operation_id)
        if existing is not None and not existing.done():
            return existing

        hard = float(timeout_seconds)
        soft = (
            float(soft_warn_seconds)
            if soft_warn_seconds is not None and 0 < soft_warn_seconds <= hard
            else None
        )

        try:
            watcher = asyncio.get_running_loop().create_task(
                self._timeout_watch(operation_id, hard, soft_warn_seconds=soft)
            )
        except RuntimeError:
            return None
        self._timeout_watchers[operation_id] = watcher

        def _forget(done: asyncio.Task[Any]) -> None:
            if self._timeout_watchers.get(operation_id) is done:
                self._timeout_watchers.pop(operation_id)
            self._expiring_watchers.discard(done)

        watcher.add_done_callback(_forget)
        return watcher

    async def _timeout_watch(
        self,
        operation_id: str,
        timeout_seconds: float,
        *,
        soft_warn_seconds: float | None = None,
    ) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        try:
            if soft_warn_seconds is not None:
                await asyncio.sleep(soft_warn_seconds)
                try:
                    await self._emit_soft_warning(
                        operation_id,
                        elapsed_seconds=soft_warn_seconds,
                        timeout_seconds=timeout_seconds,
                    )
                except Exception:
                    logger.exception("Soft timeout warning failed for operation %s", operation_id)
            await asyncio.sleep(max(0.0, deadline - loop.time()))
            watcher = asyncio.current_task()
            assert watcher is not None
            self._expiring_watchers.add(watcher)
            worker = self.get_task(operation_id)
            timed_out = await self._handle_timeout(operation_id, timeout_seconds=timeout_seconds)
            if timed_out and worker is not None:
                await asyncio.wait((worker,))
                async with database.session_factory() as session:
                    op = await get_operation_for_update(session, operation_id)
                    if op is not None and op.status == OperationStatus.TIMED_OUT:
                        await reconcile_applying_upgrade(session, op)
                    await session.commit()
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("Timeout handling failed for operation %s", operation_id)

    async def _emit_soft_warning(
        self,
        operation_id: str,
        *,
        elapsed_seconds: float,
        timeout_seconds: float,
    ) -> bool:
        """Emit a calm, non-blocking slow-step warning without aborting the operation."""
        try:
            session_factory = database.session_factory
        except RuntimeError:
            return False

        step_evt: OperationStepEvent | None = None
        log_evt: OperationLogEvent | None = None
        try:
            async with session_factory() as session:
                op = await get_operation_for_update(session, operation_id)
                if (
                    op is None
                    or op.status not in (OperationStatus.PREPARING, OperationStatus.RUNNING)
                    or op.metadata.get("slow_warning")
                ):
                    return False
                active_step = next(
                    (s for s in op.steps if s.status == StepStatus.IN_PROGRESS),
                    None,
                )
                active_step_id = (
                    active_step.step_id if active_step is not None else op.current_step_id
                )
                step_label = (active_step_id or "operation setup").replace("_", " ").lower()
                now = _utcnow()
                now_ts = now.timestamp()
                warn_msg = f"Taking longer than usual on {step_label} — still working."
                if active_step is not None:
                    active_step.context.update(
                        {
                            "slow_warning": True,
                            "active_step_id": active_step.step_id,
                            "slow_warning_step": active_step.step_id,
                            "slow_warning_message": warn_msg,
                            "slow_warning_elapsed_seconds": int(elapsed_seconds),
                            "timeout_seconds": int(timeout_seconds),
                        }
                    )
                    op.next_event_seq()
                    step_seq = op.last_event_seq
                else:
                    step_seq = None

                logs = list(op.metadata.get("logs") or [])
                logs.append(
                    {
                        "level": "warning",
                        "line": warn_msg,
                        "step_id": active_step_id,
                        "timestamp": now_ts,
                    }
                )
                op.metadata["logs"] = logs[-200:]
                op.metadata["slow_warning"] = True
                op.next_event_seq()
                log_seq = op.last_event_seq
                await SQLOperationRepository(session).save(op)
                await session.commit()

                if self._event_bus:
                    server_id = op.target_id if op.target_type == "server" else None
                    if active_step is not None and step_seq is not None:
                        step_evt = OperationStepEvent(
                            operation_id=op.id,
                            event_seq=step_seq,
                            server_id=server_id,
                            step_id=active_step.step_id,
                            sequence=active_step.sequence,
                            status=active_step.status.value,
                            progress=active_step.progress,
                            elapsed_ms=active_step.elapsed_ms,
                            message_key=active_step.message_key,
                            safe_to_retry=active_step.safe_to_retry,
                            context=dict(active_step.context),
                        )
                    log_evt = OperationLogEvent(
                        operation_id=op.id,
                        event_seq=log_seq,
                        server_id=server_id,
                        step_id=active_step_id,
                        level="warning",
                        message=warn_msg,
                        timestamp=now_ts,
                    )
        except Exception:
            logger.debug("Soft warning persistence failed for %s", operation_id, exc_info=True)
            return False

        if step_evt is not None or log_evt is not None:
            publisher = asyncio.create_task(self._publish_warning(step_evt, log_evt))
            self._warning_publishers.add(publisher)
            publisher.add_done_callback(self._warning_publishers.discard)
        return True

    async def _publish_warning(
        self, step_evt: OperationStepEvent | None, log_evt: OperationLogEvent | None
    ) -> None:
        if self._event_bus is None:
            return
        for evt in (step_evt, log_evt):
            if evt is not None:
                try:
                    await self._event_bus.publish(evt)
                except Exception:
                    logger.exception(
                        "Failed publishing soft warning for operation %s", evt.operation_id
                    )

    async def _handle_timeout(
        self, operation_id: str, *, timeout_seconds: float | None = None
    ) -> bool:
        """Designed timeout path (Stage A §5.4): atomic TIMED_OUT wins or yields.

        Returns True when this call committed the TIMED_OUT transition,
        False when cancellation/completion won the race (rowcount == 0) or
        when persistence is unavailable.
        """
        try:
            session_factory = database.session_factory
        except RuntimeError:
            logger.debug("Database not initialized; skipping timeout for %s", operation_id)
            return False

        try:
            async with session_factory() as session:
                repo = SQLOperationRepository(session)
                won = await repo.atomic_timeout(operation_id)
                if not won:
                    return False
                op = await repo.get(operation_id)
                if op is not None:
                    now = op.finished_at or _utcnow()
                    active_step = next(
                        (s for s in op.steps if s.status == StepStatus.IN_PROGRESS),
                        None,
                    )
                    active_step_id = (
                        active_step.step_id if active_step is not None else op.current_step_id
                    )
                    elapsed_ms = max(
                        0, int((now - (op.started_at or op.created_at)).total_seconds() * 1000)
                    )
                    elapsed_seconds = elapsed_ms / 1000
                    limit = op.timeout_seconds if timeout_seconds is None else timeout_seconds
                    location = f" during step '{active_step_id}'" if active_step_id else ""
                    timeout_err = (
                        f"Operation timed out after {elapsed_seconds:.1f}s{location} "
                        f"(configured limit: {limit:g}s)"
                    )
                    op.error_message = timeout_err
                    if active_step_id:
                        op.current_step_id = active_step_id
                    for step in op.steps:
                        if step.status == StepStatus.IN_PROGRESS:
                            step.fail(
                                at=now,
                                context={"error": timeout_err, "timeout_elapsed_ms": elapsed_ms},
                            )
                    # Keep the per-operation sequence monotonic for the
                    # timeout event published below.
                    op.last_event_seq += 1
                    op = await repo.save(op)
                    if not self.has_live_task(operation_id):
                        await reconcile_applying_upgrade(session, op)
                await session.commit()
        except Exception:
            logger.exception("Timeout persistence failed for operation %s", operation_id)
            return False

        # Commit the winning status before signalling; disconnect handlers
        # must see TIMED_OUT and preserve it while they clean up.
        self.cancel_task(operation_id)
        await self._publish_timeout(op)
        return True

    async def _publish_timeout(self, op: Operation | None) -> None:
        if self._event_bus and op is not None:
            try:
                evt = OperationFailedEvent(
                    operation_id=op.id,
                    event_seq=op.last_event_seq,
                    target_type=op.target_type,
                    target_id=op.target_id,
                    server_id=op.target_id if op.target_type == "server" else None,
                    type=op.type,
                    failure_code="OPERATION_TIMEOUT",
                    error_message=op.error_message
                    or "Operation exceeded configured timeout limit",
                    failed_step_id=op.current_step_id,
                    elapsed_ms=op.elapsed_ms,
                )
                await self._event_bus.publish(evt)
            except Exception:
                logger.exception(
                    "Failed publishing timeout event for operation %s", op.id
                )

    async def shutdown(self, grace_seconds: float = 10.0) -> None:
        """Graceful shutdown of running operations during server lifespan shutdown."""
        self._shutting_down = True
        workers = dict(self._running_tasks)
        background = (*self._timeout_watchers.values(), *self._warning_publishers)
        for task in background:
            task.cancel()
        if background:
            await asyncio.gather(*background, return_exceptions=True)
        if not workers:
            return
        logger.info(
            "Shutting down OperationExecutor with %d running tasks (grace period %.1fs)",
            len(workers),
            grace_seconds,
        )

        for operation_id in workers:
            self.cancel_task(operation_id)
        await asyncio.wait(tuple(workers.values()), timeout=grace_seconds)

        async with database.session_factory() as session:
            repo = SQLOperationRepository(session)
            now = _utcnow()
            for operation_id in workers:
                op = await get_operation_for_update(session, operation_id)
                if op is None:
                    continue
                if not op.is_terminal:
                    op.fail(
                        "SERVER_SHUTDOWN",
                        "Operation interrupted by server shutdown",
                        at=now,
                    )
                    op.next_event_seq()
                    await repo.save(op)
                await reconcile_applying_upgrade(session, op)
            await session.commit()


class OperationRecoveryReconciler:
    """Startup reconciler for operations interrupted by unexpected process termination."""

    def __init__(self, event_bus: EventBus | None = None) -> None:
        self._event_bus = event_bus

    async def reconcile_on_startup(self) -> None:
        raw_policy = os.environ.get("ONX_OPERATION_STARTUP_QUEUE_POLICY", "PURGE")
        queue_policy = (raw_policy or "PURGE").strip().upper()
        if queue_policy not in ("PURGE", "RE_DISPATCH"):
            logger.warning(
                "Unknown ONX_OPERATION_STARTUP_QUEUE_POLICY=%r — falling back "
                "to the documented safe default PURGE",
                raw_policy,
            )
            queue_policy = "PURGE"
        now = _utcnow()

        async with database.session_factory() as session:
            # 1. PREPARING and RUNNING -> FAILED with PROCESS_TERMINATED
            stmt_running = select(OperationModel).where(
                OperationModel.status.in_(
                    [
                        OperationStatus.PREPARING.value,
                        OperationStatus.RUNNING.value,
                        OperationStatus.CANCEL_REQUESTED.value,
                    ]
                )
            )
            res_running = await session.execute(stmt_running)
            interrupted_ops = res_running.scalars().all()

            def _close_step_model(
                step_row: OperationStepModel,
                end_dt: datetime,
                reason: str,
            ) -> None:
                step_row.status = StepStatus.FAILED.value
                step_row.completed_at = end_dt
                if step_row.started_at is not None:
                    st = (
                        step_row.started_at
                        if step_row.started_at.tzinfo is not None
                        else step_row.started_at.replace(tzinfo=UTC)
                    )
                    end_utc = (
                        end_dt if end_dt.tzinfo is not None else end_dt.replace(tzinfo=UTC)
                    )
                    step_row.elapsed_ms = max(
                        int(step_row.elapsed_ms or 0),
                        max(0, int((end_utc - st).total_seconds() * 1000)),
                    )
                ctx = dict(step_row.context_json or {})
                ctx.setdefault("error", reason)
                step_row.context_json = ctx

            for op in interrupted_ops:
                op.status = OperationStatus.FAILED.value
                op.failure_code = "PROCESS_TERMINATED"
                op.error_message = (
                    "Operation execution aborted due to unexpected backend termination"
                )
                op.finished_at = now
                op.last_event_seq += 1
                for step_row in op.steps:
                    if step_row.status == StepStatus.IN_PROGRESS.value:
                        _close_step_model(step_row, now, op.error_message)

                if self._event_bus:
                    evt = OperationFailedEvent(
                        operation_id=op.id,
                        event_seq=op.last_event_seq,
                        target_type=op.target_type,
                        target_id=op.target_id,
                        server_id=op.target_id if op.target_type == "server" else None,
                        type=op.type,
                        failure_code="PROCESS_TERMINATED",
                        error_message=op.error_message,
                    )
                    await self._event_bus.publish(evt)

            # 1b. Close any orphaned IN_PROGRESS steps whose parent Operation is already terminal
            terminal_statuses = [
                OperationStatus.COMPLETED.value,
                OperationStatus.FAILED.value,
                OperationStatus.TIMED_OUT.value,
                OperationStatus.CANCELLED.value,
            ]
            stmt_orphaned_steps = (
                select(OperationStepModel, OperationModel)
                .join(OperationModel, OperationStepModel.operation_id == OperationModel.id)
                .where(
                    OperationStepModel.status == StepStatus.IN_PROGRESS.value,
                    OperationModel.status.in_(terminal_statuses),
                )
            )
            orphaned_rows = (await session.execute(stmt_orphaned_steps)).all()
            for step_row, parent_op in orphaned_rows:
                end_dt = parent_op.finished_at or now
                reason = parent_op.error_message or "Operation terminated before step completed"
                _close_step_model(step_row, end_dt, reason)

            # 1c. Reconcile any ServerUpgradeModel rows stranded in 'applying' whose operation
            # is already terminal or missing (never touches running Docker containers).
            try:
                from app.modules.versioning.infrastructure.models import ServerUpgradeModel

                stmt_applying = select(ServerUpgradeModel).where(
                    ServerUpgradeModel.status == "applying"
                )
                applying_upgrades = (await session.execute(stmt_applying)).scalars().all()
                for upg in applying_upgrades:
                    op_is_active = False
                    if upg.operation_id:
                        parent_op = await session.get(OperationModel, str(upg.operation_id))
                        if parent_op is not None and parent_op.status not in terminal_statuses:
                            op_is_active = True
                    if not op_is_active:
                        upg.status = "failed"
                        upg.error_code = upg.error_code or "PROCESS_TERMINATED"
                        upg.error_message = (
                            upg.error_message
                            or "Upgrade was interrupted by backend restart"
                        )
                        upg.updated_at = now
            except Exception:
                logger.exception("Failed reconciling stranded applying server upgrades")

            # 2. QUEUED operations handling per ONX_OPERATION_STARTUP_QUEUE_POLICY
            if queue_policy == "PURGE":
                stmt_queued = select(OperationModel).where(
                    OperationModel.status == OperationStatus.QUEUED.value
                )
                res_queued = await session.execute(stmt_queued)
                queued_ops = res_queued.scalars().all()

                for op in queued_ops:
                    op.status = OperationStatus.FAILED.value
                    op.failure_code = "QUEUE_PURGED_ON_RESTART"
                    op.error_message = (
                        "Operation was queued when backend restarted and was purged "
                        "per default startup policy"
                    )
                    op.finished_at = now
                    op.last_event_seq += 1

                    if self._event_bus:
                        evt = OperationFailedEvent(
                            operation_id=op.id,
                            event_seq=op.last_event_seq,
                            target_type=op.target_type,
                            target_id=op.target_id,
                            server_id=op.target_id if op.target_type == "server" else None,
                            type=op.type,
                            failure_code="QUEUE_PURGED_ON_RESTART",
                            error_message=op.error_message,
                        )
                        await self._event_bus.publish(evt)
            else:
                # RE_DISPATCH: per the approved design (§5.5), QUEUED rows are
                # left untouched for re-dispatch in created_at order. Stage A
                # ships no generic re-execution substrate (only RUN_TEST is
                # operation-wired and its container died with the process), so
                # the reconciler preserves the rows and logs them for an
                # external dispatcher instead of claiming an enqueue it cannot
                # perform. The documented safe default remains PURGE.
                stmt_queued = (
                    select(OperationModel)
                    .where(OperationModel.status == OperationStatus.QUEUED.value)
                    .order_by(OperationModel.created_at)
                )
                res_queued = await session.execute(stmt_queued)
                queued_ops = res_queued.scalars().all()
                if queued_ops:
                    logger.info(
                        "ONX_OPERATION_STARTUP_QUEUE_POLICY=RE_DISPATCH: "
                        "preserving %d QUEUED operation(s) for re-dispatch",
                        len(queued_ops),
                    )

            await session.commit()
