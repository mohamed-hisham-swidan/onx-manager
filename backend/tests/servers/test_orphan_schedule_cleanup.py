"""Deleted-server leftovers must not keep firing scheduled backups.

Startup loading retires ``run_backup_task`` cron jobs whose server row is
gone, and deleting a server retires its schedules in the same transaction
as the server record.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy import select

from app.core.config import AppSettings
from app.core.event_bus import EventBus
from app.core.persistence.db import database
from app.modules.server.application.commands.delete_server import (
    DeleteServerCommand,
    DeleteServerHandler,
)
from app.modules.server.infrastructure.providers.base import ServerRuntimeStatus
from app.tasks.base import TaskQueue, TaskStatus
from app.tasks.queue import TaskModel
from app.tasks.scheduler import CronJobModel, Scheduler
from tests.helpers import seed_server


class _FakeQueue(TaskQueue):
    async def enqueue(self, _name: str, _params: dict | None = None, _delay: int = 0) -> str:
        return "tid"

    async def cancel(self, _task_id: str) -> bool:
        return True

    async def get_status(self, _task_id: str) -> TaskStatus:
        return TaskStatus.PENDING

    async def get_result(self, _task_id: str) -> object:
        return None


async def _session_factory():
    assert database._session_factory is not None
    return database._session_factory()


def _cron_job(*, name: str, server_id: str) -> CronJobModel:
    return CronJobModel(
        id=uuid.uuid4().hex,
        name=name,
        cron_expression="0 3 * * *",
        task_name="run_backup_task",
        params_json=json.dumps({"server_id": server_id}),
        enabled=1,
        server_id=server_id,
        created_at=datetime.now(UTC),
    )


async def _job_ids() -> set[str]:
    async with database.session_factory() as session:
        rows = (
            await session.execute(select(CronJobModel.id, CronJobModel.server_id))
        ).all()
    return {str(row[0]) for row in rows}


async def test_startup_scheduler_retires_backup_job_for_deleted_server(tmp_path: Path) -> None:
    await seed_server("srv-live-sched", "Live", tmp_path / "live", status="stopped")
    orphan = _cron_job(name="backup_gone_daily", server_id="srv-gone-sched")
    live = _cron_job(name="backup_live_daily", server_id="srv-live-sched")
    async with database.session_factory() as session:
        session.add_all([orphan, live])
        await session.commit()

    scheduler = Scheduler(_session_factory)
    scheduler.set_task_queue(_FakeQueue())
    await scheduler.start()
    try:
        assert scheduler._aps is not None
        assert scheduler._aps.get_job(orphan.id) is None
        assert scheduler._aps.get_job(live.id) is not None
    finally:
        await scheduler.stop()

    remaining = await _job_ids()
    assert orphan.id not in remaining
    assert live.id in remaining


async def test_delete_server_retires_its_schedules(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
    monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))

    sid = "srv-del-sched"
    keep_sid = "srv-keep-sched"
    root = Path(AppSettings().servers_data_dir) / sid
    await seed_server(sid, "Doomed", root, status="stopped")
    await seed_server(keep_sid, "Keep", tmp_path / "keep", status="stopped")

    doomed_job = _cron_job(name="backup_doomed_daily", server_id=sid)
    keep_job = _cron_job(name="backup_keep_daily", server_id=keep_sid)
    pending_task = TaskModel(
        task_id=uuid.uuid4().hex,
        name="run_backup_task",
        server_id=sid,
        schedule_id=doomed_job.id,
        params_json="{}",
        status=TaskStatus.PENDING,
        created_at=datetime.now(UTC),
    )
    async with database.session_factory() as session:
        session.add_all([doomed_job, keep_job, pending_task])
        await session.commit()

    mock_factory = MagicMock(
        get=MagicMock(
            return_value=MagicMock(
                status=AsyncMock(return_value=ServerRuntimeStatus.STOPPED),
                destroy=AsyncMock(),
            )
        )
    )
    result = await DeleteServerHandler(EventBus(), provider_factory=mock_factory).handle(
        DeleteServerCommand(server_id=sid)
    )
    assert result.success is True, result.error

    remaining = await _job_ids()
    assert doomed_job.id not in remaining
    assert keep_job.id in remaining

    async with database.session_factory() as session:
        task = await session.get(TaskModel, pending_task.task_id)
    assert task is not None
    assert str(task.status) == str(TaskStatus.CANCELLED) or task.status == TaskStatus.CANCELLED
