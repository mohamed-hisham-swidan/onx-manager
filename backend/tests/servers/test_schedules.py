"""Tests for scheduled jobs, cron/interval validation, lockdown policy, and task queue."""

from __future__ import annotations

import asyncio
import gc
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED

from app.core.persistence.db import database
from app.tasks.base import TaskQueue, TaskStatus
from app.tasks.definitions.cleanup_task import run_cleanup_task
from app.tasks.queue import InProcessQueue, TaskModel
from app.tasks.scheduler import CronJobModel, Scheduler
from tests.helpers import (
    bootstrap_and_login_owner,
    build_test_app,
    login_browser_client,
    open_test_client,
    seed_server,
)

# ---------------------------------------------------------------------------
# Local test doubles
# ---------------------------------------------------------------------------


class _FakeSessionFactory:
    def __init__(self) -> None:
        self._store: dict[str, object] = {}

    async def __call__(self) -> _FakeSessionFactory:
        return self

    async def __aenter__(self) -> _FakeSessionFactory:
        return self

    async def __aexit__(self, *args: object) -> None:
        pass

    async def get(self, _model: type, pk: str) -> object | None:
        return self._store.get(pk)

    async def execute(self, _stmt: object) -> MagicMock:
        result = MagicMock()
        result.scalars.return_value.all.return_value = []
        return result

    def add(self, obj: object) -> None:
        if hasattr(obj, "id"):
            self._store[obj.id] = obj

    async def flush(self) -> None:
        pass

    async def commit(self) -> None:
        pass


class _FakeQueue(TaskQueue):
    def __init__(self, handlers: dict[str, object] | None = None) -> None:
        self._handlers = handlers or {}

    async def enqueue(self, _name: str, _params: dict | None = None, _delay: int = 0) -> str:
        return "tid"

    async def cancel(self, _task_id: str) -> bool:
        return True

    async def get_status(self, _task_id: str) -> TaskStatus:
        return TaskStatus.PENDING

    async def get_result(self, _task_id: str) -> object:
        return None


class _FakeTaskSession:
    def __init__(self) -> None:
        self._store: dict[str, TaskModel] = {}
        self._update_rowcount: int = 0
        self.committed_event = asyncio.Event()

    def seed(self, model: TaskModel) -> None:
        self._store[model.task_id] = model

    def set_update_rowcount(self, count: int) -> None:
        self._update_rowcount = count

    async def get(self, _model_class: type, pk: object) -> object | None:
        return self._store.get(str(pk))

    async def execute(self, stmt: object) -> MagicMock:
        result = MagicMock()
        if hasattr(stmt, "values"):
            result.rowcount = self._update_rowcount
        else:
            result.scalars.return_value.all.return_value = [
                m for m in self._store.values() if m.status == TaskStatus.PENDING
            ]
        return result

    def add(self, obj: object) -> None:
        if isinstance(obj, TaskModel) and obj.task_id:
            self._store[obj.task_id] = obj

    async def flush(self) -> None:
        pass

    async def commit(self) -> None:
        self.committed_event.set()

    async def close(self) -> None:
        pass

    async def __aenter__(self) -> _FakeTaskSession:
        return self

    async def __aexit__(self, *args: object) -> None:
        pass


def _make_task_model(
    task_id: str,
    name: str,
    status: TaskStatus,
    started_at: datetime | None = None,
    delay_until: datetime | None = None,
) -> TaskModel:
    return TaskModel(
        task_id=task_id,
        name=name,
        params_json="{}",
        status=status,
        started_at=started_at,
        created_at=datetime.now(UTC),
        delay_until=delay_until,
    )


# ---------------------------------------------------------------------------
# Scheduler lifecycle, validation, persistence & error handling
# ---------------------------------------------------------------------------


def test_scheduler_validate_expression_rejects_bad_intervals() -> None:
    Scheduler._validate_expression("interval:60s")
    Scheduler._validate_expression("0 * * * *")
    for bad in ("interval:0s", "interval:-5s", "interval:nan", "interval:inf", "interval:abc"):
        with pytest.raises(ValueError):
            Scheduler._validate_expression(bad)


async def test_scheduler_lifecycle_and_job_defaults() -> None:
    factory = _FakeSessionFactory()
    scheduler = Scheduler(factory)
    scheduler.set_task_queue(_FakeQueue())
    assert scheduler._running is False

    await scheduler.start()
    assert scheduler._running is True
    assert scheduler._aps is not None

    await scheduler.add_job(
        name="test_interval_job",
        cron_expression="interval:0.2s",
        task_name="run_metrics_collection",
    )
    await scheduler.add_job(
        name="test_cron_job",
        cron_expression="0 * * * *",
        task_name="run_backup_task",
    )

    jobs = scheduler._aps.get_jobs()
    assert len(jobs) == 2
    for job in jobs:
        assert job.misfire_grace_time == 60
        assert job.coalesce is True
        assert job.max_instances == 1

    await scheduler.stop()
    assert scheduler._running is False


async def test_scheduler_invalid_cron_raises_and_persists_nothing() -> None:
    factory = _FakeSessionFactory()
    scheduler = Scheduler(factory)

    with pytest.raises(ValueError, match="Invalid cron expression"):
        await scheduler.add_job("bad_job", "invalid-expression", "some_task")
    assert len(factory._store) == 0

    with pytest.raises(ValueError, match="Invalid cron expression"):
        await scheduler.update_job_expression("any_job", "bad cron expression")


async def test_scheduler_survives_restart_and_reconciles_from_db() -> None:
    """Scheduled jobs persist in DB and are reconciled/re-registered on reboot."""
    assert database._session_factory is not None

    async def _session_factory():
        assert database._session_factory is not None
        return database._session_factory()

    scheduler1 = Scheduler(_session_factory)
    scheduler1.set_task_queue(_FakeQueue())
    await scheduler1.start()

    await scheduler1.add_job(
        name="daily_server_backup",
        cron_expression="0 3 * * *",
        task_name="run_backup_task",
        params={"server_id": "srv-123"},
    )
    assert scheduler1._aps is not None
    jobs1 = scheduler1._aps.get_jobs()
    assert len(jobs1) == 1
    await scheduler1.stop()

    scheduler2 = Scheduler(_session_factory)
    scheduler2.set_task_queue(_FakeQueue())
    assert scheduler2._aps is None

    await scheduler2.start()
    assert scheduler2._aps is not None
    jobs2 = scheduler2._aps.get_jobs()
    assert len(jobs2) == 1
    assert jobs2[0].id == jobs1[0].id
    assert jobs2[0].misfire_grace_time == 60
    assert jobs2[0].max_instances == 1
    assert jobs2[0].coalesce is True
    await scheduler2.stop()


async def test_scheduler_last_run_at_update_failure_logs_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)

    class _FailingSessionFactory(_FakeSessionFactory):
        async def commit(self) -> None:
            raise RuntimeError("DB disk full on commit")

    factory = _FailingSessionFactory()
    scheduler = Scheduler(factory)
    scheduler.set_task_queue(_FakeQueue())
    await scheduler.start()

    model = CronJobModel(
        id="job-fail-test",
        name="test_failing_job",
        cron_expression="* * * * *",
        task_name="test_task",
        params_json="{}",
        enabled=1,
        created_at=datetime.now(UTC),
    )
    factory.add(model)
    scheduler._schedule_job(model)

    assert scheduler._aps is not None
    job = scheduler._aps.get_job("job-fail-test")
    assert job is not None
    await job.func()

    assert any(
        "Failed to update last_run_at for job job-fail-test" in record.message
        for record in caplog.records
    )
    await scheduler.stop()


async def test_scheduler_shutdown_cancellation_produces_no_error_or_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    factory = _FakeSessionFactory()
    scheduler = Scheduler(factory)

    job_started = asyncio.Event()
    job_finished = asyncio.Event()

    async def in_flight_handler(_params: dict) -> None:
        job_started.set()
        try:
            await asyncio.sleep(10)
        finally:
            job_finished.set()

    scheduler.set_task_queue(_FakeQueue({"run_metrics_collection": in_flight_handler}))
    await scheduler.start()
    assert scheduler._aps is not None

    error_events: list[object] = []

    def on_event(event: object) -> None:
        if getattr(event, "code", None) == EVENT_JOB_ERROR:
            error_events.append(event)

    scheduler._aps.add_listener(on_event, EVENT_JOB_ERROR | EVENT_JOB_EXECUTED)

    model = CronJobModel(
        id="job-shutdown-cancel",
        name="metrics_collect",
        cron_expression="interval:0.05s",
        task_name="run_metrics_collection",
        params_json="{}",
        enabled=1,
        created_at=datetime.now(UTC),
    )
    factory.add(model)
    scheduler._schedule_job(model)

    await asyncio.wait_for(job_started.wait(), timeout=2.0)
    await scheduler.stop()
    await asyncio.wait_for(job_finished.wait(), timeout=1.0)

    error_logs = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert error_logs == []
    assert error_events == []


async def test_scheduler_preserves_ordinary_exception_and_unrelated_cancellation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.ERROR)
    factory = _FakeSessionFactory()
    scheduler = Scheduler(factory)

    async def broken_handler(_params: dict) -> None:
        raise RuntimeError("database connection failed")

    async def cancelling_handler(_params: dict) -> None:
        raise asyncio.CancelledError()

    scheduler.set_task_queue(
        _FakeQueue({"broken_task": broken_handler, "cancel_task": cancelling_handler})
    )
    await scheduler.start()
    assert scheduler._aps is not None

    broken_model = CronJobModel(
        id="job-broken-test",
        name="broken_job",
        cron_expression="interval:1.0s",
        task_name="broken_task",
        params_json="{}",
        enabled=1,
        created_at=datetime.now(UTC),
    )
    cancel_model = CronJobModel(
        id="job-cancel-test",
        name="cancel_job",
        cron_expression="interval:1.0s",
        task_name="cancel_task",
        params_json="{}",
        enabled=1,
        created_at=datetime.now(UTC),
    )
    factory.add(broken_model)
    factory.add(cancel_model)
    scheduler._schedule_job(broken_model)
    scheduler._schedule_job(cancel_model)

    broken_job = scheduler._aps.get_job("job-broken-test")
    assert broken_job is not None
    await broken_job.func()
    assert any(
        'Sub-minute task "broken_task" failed (direct execution)' in r.message
        for r in caplog.records
    )

    cancel_job = scheduler._aps.get_job("job-cancel-test")
    assert cancel_job is not None
    with pytest.raises(asyncio.CancelledError):
        await cancel_job.func()

    await scheduler.stop()


# ---------------------------------------------------------------------------
# Scheduler API security lockdown (allowlist, RBAC, interval floor, retention)
# ---------------------------------------------------------------------------


async def test_scheduler_lockdown_task_allowlist_interval_and_retention(tmp_path: Path) -> None:
    app, _, _, _ = build_test_app()
    async with (
        open_test_client(app, client_addr=("127.0.0.1", 50001)) as owner_client,
        open_test_client(app, client_addr=("127.0.0.1", 50002)) as sa_client,
    ):
        await bootstrap_and_login_owner(
            owner_client,
            username="owner",
            password="owner-password-123",
            access_mode="GLOBAL",
        )

        await seed_server("srv-1", "Alpha", tmp_path / "srv-1")

        sa_create = await owner_client.post(
            "/api/v1/users/manage",
            json={
                "username": "srvadmin",
                "password": "srvadmin-password-123",
                "role": "server_admin",
                "server_ids": ["srv-1"],
            },
        )
        assert sa_create.status_code == 201
        await login_browser_client(
            sa_client, username="srvadmin", password="srvadmin-password-123"
        )

        # server_admin blocked from scheduling run_cleanup_task (403)
        r_cleanup = await sa_client.post(
            "/api/v1/schedules",
            json={
                "cron_expression": "0 0 * * *",
                "task_name": "run_cleanup_task",
                "params": {"server_id": "srv-1", "metrics_retention_days": 7},
            },
        )
        assert r_cleanup.status_code == 403

        # server_admin allowed to schedule run_backup_task for assigned server
        r_ok = await sa_client.post(
            "/api/v1/schedules",
            json={
                "cron_expression": "0 2 * * *",
                "task_name": "run_backup_task",
                "params": {"server_id": "srv-1"},
            },
        )
        assert r_ok.status_code == 201

        # Sub-floor interval rejected (400)
        r_dos = await owner_client.post(
            "/api/v1/schedules",
            json={
                "cron_expression": "interval:0.01s",
                "task_name": "run_backup_task",
                "params": {"server_id": "srv-1"},
            },
        )
        assert r_dos.status_code == 400

        # Non-positive retention parameters rejected (400)
        for bad_params in (
            {"retention_days": 0},
            {"metrics_retention_days": 0},
            {"log_retention_days": -1},
        ):
            r_ret = await owner_client.post(
                "/api/v1/schedules",
                json={
                    "cron_expression": "0 3 * * *",
                    "task_name": "run_cleanup_task",
                    "params": bad_params,
                },
            )
            assert r_ret.status_code == 400

        # Arbitrary unknown task rejected even for owner (400)
        r_arb = await owner_client.post(
            "/api/v1/schedules",
            json={
                "cron_expression": "0 3 * * *",
                "task_name": "os.system",
                "params": {},
            },
        )
        assert r_arb.status_code == 400

        with pytest.raises(ValueError, match=">= 1"):
            await run_cleanup_task({"metrics_retention_days": 0})


# ---------------------------------------------------------------------------
# InProcessQueue execution, cancellation, reclaim & GC safety
# ---------------------------------------------------------------------------


async def test_task_queue_enqueue_cancel_and_missing_lookups() -> None:
    session = _FakeTaskSession()

    async def get_session() -> _FakeTaskSession:
        return session

    queue = InProcessQueue(get_session)
    task_id = await queue.enqueue("test_task", {"x": 1})
    assert isinstance(task_id, str) and len(task_id) > 0
    assert await queue.cancel(task_id) is True

    assert await queue.cancel("nonexistent") is False
    assert await queue.get_status("nonexistent") == TaskStatus.FAILED
    assert await queue.get_result("nonexistent") is None


async def test_task_queue_reclaim_pending_unregistered_and_claim_failure() -> None:
    session = _FakeTaskSession()
    session.seed(_make_task_model("t-registered", "registered_task", TaskStatus.PENDING))
    session.seed(_make_task_model("t-unregistered", "unknown_task", TaskStatus.PENDING))
    session.set_update_rowcount(0)

    async def factory() -> _FakeTaskSession:
        return session

    queue = InProcessQueue(factory)
    queue.register("registered_task", AsyncMock(return_value={"ok": True}))

    result = await queue.reclaim_pending()
    assert result == {"reclaimed": 0, "skipped_unregistered": 1, "errors": 0}


async def test_task_queue_reclaim_pending_dispatches_and_respects_delay() -> None:
    session = _FakeTaskSession()
    session.seed(_make_task_model("t-immediate", "immediate_task", TaskStatus.PENDING))
    session.set_update_rowcount(1)

    async def factory() -> _FakeTaskSession:
        return session

    done = asyncio.Event()

    async def _immediate(_params: dict) -> dict:
        done.set()
        return {"ok": True}

    queue = InProcessQueue(factory)
    queue.register("immediate_task", _immediate)

    result = await queue.reclaim_pending()
    await asyncio.wait_for(done.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert result == {"reclaimed": 1, "skipped_unregistered": 0, "errors": 0}
    assert session._store["t-immediate"].status == TaskStatus.SUCCESS

    # Delayed task must not run before delay_until expires
    session2 = _FakeTaskSession()
    due_in_future = datetime.now(UTC) + timedelta(seconds=0.06)
    session2.seed(
        _make_task_model("t-delayed", "delayed_task", TaskStatus.PENDING, delay_until=due_in_future)
    )
    session2.set_update_rowcount(1)

    async def factory2() -> _FakeTaskSession:
        return session2

    delayed_done = asyncio.Event()

    async def _delayed(_params: dict) -> dict:
        delayed_done.set()
        return {"ok": True}

    queue2 = InProcessQueue(factory2)
    queue2.register("delayed_task", _delayed)

    res2 = await queue2.reclaim_pending()
    assert res2["reclaimed"] == 1
    assert not delayed_done.is_set()
    await asyncio.wait_for(delayed_done.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert session2._store["t-delayed"].status == TaskStatus.SUCCESS


async def test_task_queue_mark_stale_running_failed_returns_rowcount() -> None:
    session = _FakeTaskSession()
    session.set_update_rowcount(2)

    async def factory() -> _FakeTaskSession:
        return session

    queue = InProcessQueue(factory)
    assert await queue.mark_stale_running_failed(max_age_minutes=30) == 2


async def test_delayed_task_survives_gc_and_handler_exception_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.ERROR)
    session = _FakeTaskSession()

    async def get_session() -> _FakeTaskSession:
        return session

    queue = InProcessQueue(get_session)
    executed = asyncio.Event()

    async def delayed_handler(_params: dict) -> dict:
        executed.set()
        return {"result": "done"}

    queue.register("delayed_op", delayed_handler)
    delayed_id = await queue.enqueue("delayed_op", {"foo": "bar"}, delay=0.02)
    gc.collect()
    gc.collect()
    await asyncio.wait_for(executed.wait(), timeout=1.0)
    await asyncio.sleep(0.01)
    model = await session.get(TaskModel, delayed_id)
    assert model is not None
    assert model.status == TaskStatus.SUCCESS

    # Failing handler must mark FAILED and log the error
    fail_done = asyncio.Event()

    async def failing_handler(_params: dict) -> None:
        try:
            raise ValueError("kaboom failure in handler")
        finally:
            fail_done.set()

    queue.register("fail_op", failing_handler)
    fail_id = await queue.enqueue("fail_op", {}, delay=0)
    await asyncio.wait_for(fail_done.wait(), timeout=1.0)
    await asyncio.sleep(0.01)

    fail_model = await session.get(TaskModel, fail_id)
    assert fail_model is not None
    assert fail_model.status == TaskStatus.FAILED
    assert "ValueError: kaboom failure in handler" in (fail_model.error or "")
    assert any(
        "fail_op" in record.message or "kaboom failure" in str(record.exc_info)
        for record in caplog.records
    )


def test_weekly_cron_day_names_fire_on_exact_weekday_in_apscheduler() -> None:
    """Canonical 3-letter weekday names ('sun', 'mon', 'wed') eliminate APScheduler 0=Mon shift."""
    from apscheduler.triggers.cron import CronTrigger

    # Fixed reference: Friday 2026-01-02 00:00:00 UTC
    ref = datetime(2026, 1, 2, 0, 0, 0, tzinfo=UTC)

    sun_trigger = CronTrigger(**Scheduler._parse_cron("30 3 * * sun"), timezone=UTC)
    next_sun = sun_trigger.get_next_fire_time(None, ref)
    assert next_sun is not None
    assert next_sun.weekday() == 6  # Python datetime Sunday == 6
    assert (next_sun.year, next_sun.month, next_sun.day, next_sun.hour, next_sun.minute) == (
        2026,
        1,
        4,
        3,
        30,
    )

    mon_trigger = CronTrigger(**Scheduler._parse_cron("30 3 * * mon"), timezone=UTC)
    next_mon = mon_trigger.get_next_fire_time(None, ref)
    assert next_mon is not None
    assert next_mon.weekday() == 0  # Python datetime Monday == 0
    assert (next_mon.year, next_mon.month, next_mon.day) == (2026, 1, 5)

