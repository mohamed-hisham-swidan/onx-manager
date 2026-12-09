"""Operations aggregate, repo, API, reconciler/timeout, WS projection, and activity tests."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from fastapi import Response
from sqlalchemy.exc import IntegrityError

from app.api.v1.routers import modpacks_upgrades as router
from app.core.event_bus import DomainEvent, EventBus, EventHandler
from app.core.idempotency import reset_idempotency_store
from app.core.persistence.db import database
from app.modules.activity.application.subscriber import ActivityEventSubscriber
from app.modules.activity.domain.entities import ServerActivityLog
from app.modules.activity.infrastructure.repository import SQLActivityRepository
from app.modules.backup.domain.events import BackupCompletedEvent, BackupRestoredEvent
from app.modules.operations.application.services import executor as executor_module
from app.modules.operations.application.services import operation_service as op_svc_mod
from app.modules.operations.application.services.executor import OperationRecoveryReconciler
from app.modules.operations.application.services.operation_service import (
    OperationService,
    get_operation_service,
    reset_operation_service,
)
from app.modules.operations.domain import (
    InvalidStateTransitionError,
    Operation,
    OperationCancelledEvent,
    OperationCompletedEvent,
    OperationFailedEvent,
    OperationLogEvent,
    OperationStartedEvent,
    OperationStatus,
    OperationStepEvent,
    OperationTerminalConflictError,
    OperationType,
    StepStatus,
    TargetType,
)
from app.modules.operations.infrastructure.repository import SQLOperationRepository
from app.modules.plugin.domain.events import (
    PluginDisabledEvent,
    PluginEnabledEvent,
    PluginInstalledEvent,
)
from app.modules.server.domain.events import (
    ServerConfigChangedEvent,
    ServerCrashedEvent,
    ServerCreatedEvent,
    ServerStartedEvent,
    ServerStoppedEvent,
)
from app.modules.shared.value_objects import ServerId
from app.modules.versioning.application.commands.run_isolated_test import (
    RunIsolatedTestCommand,
    RunIsolatedTestHandler,
)
from app.modules.versioning.domain.events import (
    BranchCreatedEvent,
    CommitCreatedEvent,
    CommitPromotedEvent,
    TestRunCompletedEvent,
    TestRunStartedEvent,
)
from app.modules.versioning.domain.paths import resolve_test_dir
from app.modules.versioning.domain.value_objects import TestRunStatus
from app.modules.versioning.infrastructure.models import ServerUpgradeModel
from app.modules.versioning.infrastructure.test_runner import (
    DockerTestExecutionRunner,
    TestHandle,
)
from app.websocket.authorization import ChannelAuthorizer
from app.websocket.buffer import OfflineMessageBuffer
from app.websocket.dispatcher import WS_DISPATCH_ALLOWLIST, EventDispatcher
from app.websocket.manager import ConnectionRegistry
from tests.helpers import (
    BACKEND_DIR,
    build_test_app,
    open_test_client,
    seed_membership,
    seed_principal_api_key,
    seed_server,
)

RUN_TEST_STEPS = [
    {"step_id": "ADMISSION_CHECK", "sequence": 1},
    {"step_id": "MATERIALIZE_STAGING", "sequence": 2, "safe_to_retry": True},
    {"step_id": "BOOTSTRAP_VERIFY", "sequence": 3, "safe_to_retry": True},
    {"step_id": "SYNTHETIC_PLAYER", "sequence": 4, "safe_to_retry": True},
    {"step_id": "CLEANUP", "sequence": 5},
]


class _FakeBus:
    def __init__(self) -> None:
        self.events: list[object] = []

    async def publish(self, evt: object) -> None:
        self.events.append(evt)


async def _make_run_test_op(svc: OperationService, **kwargs: object) -> Operation:
    kwargs.setdefault("type", "RUN_TEST")
    kwargs.setdefault("target_type", "server")
    kwargs.setdefault("target_id", "srv-gap-1")
    kwargs.setdefault("initial_steps", [dict(s) for s in RUN_TEST_STEPS])
    return await svc.create_operation(**kwargs)  # type: ignore[arg-type]


async def _cleanup_service_tasks(svc: OperationService) -> None:
    ex = svc.executor
    stray = [
        t
        for t in list(ex._running_tasks.values()) + list(ex._timeout_watchers.values())
        if not t.done()
    ]
    for t in stray:
        t.cancel()
    for t in stray:
        with contextlib.suppress(asyncio.CancelledError):
            await t
    ex._running_tasks.clear()
    ex._timeout_watchers.clear()


@pytest.fixture(autouse=True)
async def _reset_operation_singletons():
    reset_idempotency_store()
    reset_operation_service()
    yield
    if op_svc_mod._global_operation_service is not None:
        await _cleanup_service_tasks(op_svc_mod._global_operation_service)
    reset_operation_service()
    reset_idempotency_store()


# ---------------------------------------------------------------------------
# Operation domain aggregate state machine & invariants
# ---------------------------------------------------------------------------


def test_operation_aggregate_lifecycle_steps_and_monotonic_seq() -> None:
    op = Operation.create(
        type=OperationType.START_SERVER.value,
        target_type=TargetType.SERVER.value,
        target_id="srv-1",
        actor_id="user-1",
        idempotency_key="idem-1",
    )
    assert op.status == OperationStatus.QUEUED
    assert op.is_active is True
    assert op.is_terminal is False
    assert op.last_event_seq == 0

    step1 = op.add_step("ADMISSION_CHECK", message_key="ops.admission")
    step2 = op.add_step("MATERIALIZE_STAGING", message_key="ops.materialize")
    assert (step1.sequence, step2.sequence) == (1, 2)
    assert op.current_step_id == "ADMISSION_CHECK"

    assert [op.next_event_seq(), op.next_event_seq(), op.next_event_seq()] == [1, 2, 3]
    assert op.last_event_seq == 3

    op.prepare()
    assert op.status == OperationStatus.PREPARING
    op.start()
    assert op.status == OperationStatus.RUNNING and op.started_at is not None

    started = op.start_step("ADMISSION_CHECK")
    assert started.status == StepStatus.IN_PROGRESS
    op.update_step_progress("ADMISSION_CHECK", 0.5)
    assert started.progress == 0.5
    op.complete_step("ADMISSION_CHECK")
    assert started.status == StepStatus.COMPLETED

    op.complete()
    assert op.status == OperationStatus.COMPLETED
    assert op.is_terminal is True and op.finished_at is not None


def test_operation_aggregate_invalid_transitions_and_terminal_conflicts() -> None:
    op = Operation.create(
        type=OperationType.START_SERVER.value,
        target_type=TargetType.SERVER.value,
    )
    with pytest.raises(InvalidStateTransitionError):
        op.complete()

    op.prepare()
    op.start()
    op.complete()

    with pytest.raises(OperationTerminalConflictError):
        op.fail("ERR", "Failed after complete")
    with pytest.raises(OperationTerminalConflictError):
        op.request_cancellation()


def test_operation_aggregate_cancellation_and_retry_semantics() -> None:
    op = Operation.create(
        type=OperationType.RUN_TEST.value,
        target_type=TargetType.SERVER.value,
    )
    op.add_step("STEP_1")
    op.prepare()
    op.start()
    op.start_step("STEP_1")

    op.request_cancellation()
    assert op.status == OperationStatus.CANCEL_REQUESTED
    assert op.cancellation_requested is True
    op.cancel()
    assert op.status == OperationStatus.CANCELLED
    assert op.is_terminal is True
    step1 = op.get_step("STEP_1")
    assert step1 is not None and step1.status == StepStatus.CANCELLED

    # Retry requires safe_to_retry on failed step
    retry_op = Operation.create(
        type=OperationType.RUN_TEST.value,
        target_type=TargetType.SERVER.value,
    )
    retry_op.add_step("STEP_1")
    retry_op.prepare()
    retry_op.start()
    retry_op.start_step("STEP_1")
    retry_op.fail_step("STEP_1", safe_to_retry=False)
    retry_op.fail("STEP_FAILED", "Failed in step 1")

    with pytest.raises(InvalidStateTransitionError):
        retry_op.retry()

    retry_step = retry_op.get_step("STEP_1")
    assert retry_step is not None
    retry_step.safe_to_retry = True
    retry_op.retry()
    assert retry_op.status == OperationStatus.PREPARING
    assert retry_op.failure_code is None
    assert retry_op.finished_at is None


# ---------------------------------------------------------------------------
# SQLOperationRepository persistence, uniqueness, and atomic transitions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_operation_repository_persist_update_and_active_queries() -> None:
    op = Operation.create(
        type="RUN_TEST",
        target_type="server",
        target_id="srv-100",
        actor_id="user-1",
        idempotency_key="key-abc",
        timeout_seconds=300,
        metadata={"branch": "main"},
    )
    op.add_step("ADMISSION_CHECK", sequence=1, message_key="ops.admission")
    op.add_step("MATERIALIZE_STAGING", sequence=2, safe_to_retry=True)

    done_op = Operation.create(type="BACKUP", target_type="server", target_id="srv-100")
    done_op.start()
    done_op.complete()

    async with database.session_factory() as session:
        repo = SQLOperationRepository(session)
        await repo.save(op)
        await repo.save(done_op)
        await session.commit()

    async with database.session_factory() as session:
        repo = SQLOperationRepository(session)
        loaded = await repo.get(op.id)
        assert loaded is not None
        assert loaded.metadata == {"branch": "main"}
        assert loaded.timeout_seconds == 300
        assert [s.step_id for s in loaded.steps] == ["ADMISSION_CHECK", "MATERIALIZE_STAGING"]
        assert loaded.steps[1].safe_to_retry is True

        loaded.start()
        loaded.start_step("ADMISSION_CHECK")
        loaded.update_step_progress("ADMISSION_CHECK", 0.5, context={"detail": "halfway"})
        await repo.save(loaded)
        await session.commit()

    async with database.session_factory() as session:
        repo = SQLOperationRepository(session)
        reloaded = await repo.get(op.id)
        assert reloaded is not None
        assert reloaded.status == OperationStatus.RUNNING
        assert reloaded.current_step_id == "ADMISSION_CHECK"
        step = reloaded.get_step("ADMISSION_CHECK")
        assert step is not None and step.progress == 0.5 and step.context == {"detail": "halfway"}

        active = await repo.get_active_for_target("server", "srv-100")
        assert [a.id for a in active] == [op.id]
        all_ops = await repo.list_operations(target_type="server", target_id="srv-100")
        assert len(all_ops) == 2


@pytest.mark.asyncio
async def test_operation_repository_idempotency_lookup_and_uniqueness() -> None:
    op1 = Operation.create(
        type="SERVER_START",
        target_type="server",
        target_id="srv-400",
        idempotency_key="same-key",
    )
    op2 = Operation.create(
        type="SERVER_START",
        target_type="server",
        target_id="srv-400",
        idempotency_key="same-key",
    )

    async with database.session_factory() as session:
        repo = SQLOperationRepository(session)
        await repo.save(op1)
        await session.commit()

    async with database.session_factory() as session:
        repo = SQLOperationRepository(session)
        found = await repo.get_by_idempotency_key("server", "srv-400", "same-key")
        assert found is not None and found.id == op1.id
        assert await repo.get_by_idempotency_key("server", "srv-400", "other-key") is None

    with pytest.raises(IntegrityError):
        async with database.session_factory() as session:
            repo = SQLOperationRepository(session)
            await repo.save(op2)
            await session.commit()


@pytest.mark.asyncio
async def test_operation_repository_atomic_cancel_and_timeout_guards() -> None:
    op_cancel = Operation.create(type="RUN_TEST", target_type="server", target_id="srv-500")
    op_timeout = Operation.create(type="RUN_TEST", target_type="server", target_id="srv-600")
    op_timeout.prepare()
    op_timeout.start()

    async with database.session_factory() as session:
        repo = SQLOperationRepository(session)
        await repo.save(op_cancel)
        await repo.save(op_timeout)
        await session.commit()

    async with database.session_factory() as session:
        repo = SQLOperationRepository(session)
        assert await repo.atomic_request_cancellation(op_cancel.id) is True
        await session.commit()

    async with database.session_factory() as session:
        repo = SQLOperationRepository(session)
        assert await repo.atomic_request_cancellation(op_cancel.id) is False
        assert await repo.atomic_timeout(op_timeout.id) is True
        await session.commit()

    async with database.session_factory() as session:
        repo = SQLOperationRepository(session)
        loaded = await repo.get(op_timeout.id)
        assert loaded is not None
        assert loaded.status == OperationStatus.TIMED_OUT
        assert loaded.failure_code == "OPERATION_TIMEOUT"
        assert await repo.atomic_timeout(op_timeout.id) is False


# ---------------------------------------------------------------------------
# Operations API auth, idempotency, concurrency exemption, cancel/retry, reaping
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_operations_api_permissions() -> None:
    app, _, _, _ = build_test_app()
    await seed_server("srv-1", "srv-1", None, minecraft_version="1.21.4")
    await seed_membership("mem-srv-1-admin", "srv-1", "usr-test-1", "server_admin")
    await seed_membership("mem-srv-1-viewer", "srv-1", "usr-viewer-1", "viewer")

    outsider = await seed_principal_api_key(
        "usr-outsider", role="viewer", permissions=["backup:read"]
    )
    viewer = await seed_principal_api_key(
        "usr-viewer-1", role="viewer", permissions=["server:read"]
    )
    writer = await seed_principal_api_key(
        "usr-test-1", role="server_admin", permissions=["server:write"]
    )

    async with open_test_client(app) as client:
        assert (await client.get("/api/v1/operations")).status_code == 401

        assert (
            await client.get(
                "/api/v1/operations?target_type=server&target_id=srv-1", headers=outsider
            )
        ).status_code == 403
        res_unfiltered = await client.get("/api/v1/operations", headers=outsider)
        assert res_unfiltered.status_code == 200 and res_unfiltered.json() == []

        res_viewer = await client.get("/api/v1/operations", headers=viewer)
        assert res_viewer.status_code == 200 and res_viewer.json() == []

        assert (
            await client.post(
                "/api/v1/operations",
                json={"type": "BACKUP_RESTORE", "target_type": "server", "target_id": "srv-1"},
                headers=viewer,
            )
        ).status_code == 403

        created = await client.post(
            "/api/v1/operations",
            json={"type": "BACKUP_RESTORE", "target_type": "server", "target_id": "srv-1"},
            headers=writer,
        )
        assert created.status_code == 202
        op_id = created.json()["id"]
        assert created.json()["status"] == "QUEUED"

        fetched = await client.get(f"/api/v1/operations/{op_id}", headers=viewer)
        assert fetched.status_code == 200 and fetched.json()["id"] == op_id


@pytest.mark.asyncio
async def test_operations_api_idempotency_and_concurrency_exemption() -> None:
    app, _, _, _ = build_test_app()
    await seed_server("srv-idem", "srv-idem", None, minecraft_version="1.21.4")
    await seed_membership("mem-idem", "srv-idem", "usr-test-1", "server_admin")
    await seed_server("srv-shared", "srv-shared", None, minecraft_version="1.21.4")
    await seed_membership("mem-shared", "srv-shared", "usr-test-1", "server_admin")

    writer = await seed_principal_api_key(
        "usr-test-1", role="server_admin", permissions=["server:write"]
    )
    async with open_test_client(app) as client:
        idem_headers = {**writer, "Idempotency-Key": "idem-key-123"}
        payload = {"type": "BACKUP_RESTORE", "target_type": "server", "target_id": "srv-idem"}
        r1 = await client.post("/api/v1/operations", json=payload, headers=idem_headers)
        r2 = await client.post("/api/v1/operations", json=payload, headers=idem_headers)
        assert r1.status_code == 202 and r2.status_code == 202
        assert r1.json()["id"] == r2.json()["id"]

        # Concurrent mutating ops conflict (409), while RUN_TEST is exempted
        c1 = await client.post(
            "/api/v1/operations",
            json={"type": "BACKUP_RESTORE", "target_type": "server", "target_id": "srv-shared"},
            headers=writer,
        )
        assert c1.status_code == 202
        c2 = await client.post(
            "/api/v1/operations",
            json={"type": "STOP_SERVER", "target_type": "server", "target_id": "srv-shared"},
            headers=writer,
        )
        assert c2.status_code == 409
        assert "is already active" in c2.json()["message"]

        for _ in range(2):
            rt = await client.post(
                "/api/v1/operations",
                json={"type": "RUN_TEST", "target_type": "server", "target_id": "srv-shared"},
                headers=writer,
            )
            assert rt.status_code == 202 and rt.json()["type"] == "RUN_TEST"


@pytest.mark.asyncio
async def test_operations_api_cancel_and_retry_flow() -> None:
    app, _, _, _ = build_test_app()
    await seed_server("srv-lifecycle", "srv-lifecycle", None, minecraft_version="1.21.4")
    await seed_membership("mem-life", "srv-lifecycle", "usr-test-1", "server_admin")
    await seed_server("srv-failed", "srv-failed", None, minecraft_version="1.21.4")
    await seed_membership("mem-fail", "srv-failed", "usr-test-1", "server_admin")

    writer = await seed_principal_api_key(
        "usr-test-1", role="server_admin", permissions=["server:write"]
    )
    reader = await seed_principal_api_key(
        "usr-test-1", role="server_admin", permissions=["server:read"]
    )

    async with open_test_client(app) as client:
        created = await client.post(
            "/api/v1/operations",
            json={"type": "SERVER_START", "target_type": "server", "target_id": "srv-lifecycle"},
            headers=writer,
        )
        op_id = created.json()["id"]

        c1 = await client.post(f"/api/v1/operations/{op_id}/cancel", headers=writer)
        c2 = await client.post(f"/api/v1/operations/{op_id}/cancel", headers=writer)
        assert c1.status_code == 202 and c2.status_code == 202
        assert c1.json()["status"] in ("CANCEL_REQUESTED", "CANCELLED")
        assert (await client.get(f"/api/v1/operations/{op_id}", headers=reader)).status_code == 200

        # Retrying a CANCELLED op is rejected
        retry_cancelled = await client.post(f"/api/v1/operations/{op_id}/retry", headers=writer)
        assert retry_cancelled.status_code in (400, 409)

        # Seed a FAILED op and retry it -> PREPARING
        async with database.session_factory() as session:
            repo = SQLOperationRepository(session)
            failed_op = Operation.create(
                type="BACKUP_RESTORE", target_type="server", target_id="srv-failed"
            )
            failed_op.prepare()
            failed_op.fail("BACKUP_CORRUPTED", "Backup checksum mismatch")
            saved = await repo.save(failed_op)
            await session.commit()

        retried = await client.post(f"/api/v1/operations/{saved.id}/retry", headers=writer)
        assert retried.status_code == 202
        assert retried.json()["id"] == saved.id
        assert retried.json()["status"] == "PREPARING"


@pytest.mark.asyncio
async def test_operations_api_stale_orphan_reaped_and_live_conflict_returns_op_id() -> None:
    app, _, _, _ = build_test_app()
    await seed_server("srv-orphan-reap", "srv-orphan-reap", None, minecraft_version="1.21.4")
    await seed_membership("mem-reap", "srv-orphan-reap", "usr-test-1", "server_admin")

    writer = await seed_principal_api_key(
        "usr-test-1", role="server_admin", permissions=["server:write"]
    )
    reader = await seed_principal_api_key(
        "usr-test-1", role="server_admin", permissions=["server:read"]
    )

    async with database.session_factory() as session:
        repo = SQLOperationRepository(session)
        stale_op = Operation.create(
            type="SERVER_UPGRADE", target_type="server", target_id="srv-orphan-reap"
        )
        past = datetime.now(UTC) - timedelta(hours=2)
        stale_op.created_at = past
        stale_op.start(at=past)
        stale_id = (await repo.save(stale_op)).id
        await session.commit()

    async with open_test_client(app) as client:
        res_new = await client.post(
            "/api/v1/operations",
            json={
                "type": "SERVER_UPGRADE",
                "target_type": "server",
                "target_id": "srv-orphan-reap",
            },
            headers=writer,
        )
        assert res_new.status_code == 202
        live_op_id = res_new.json()["id"]
        assert live_op_id != stale_id

        stale_state = (await client.get(f"/api/v1/operations/{stale_id}", headers=reader)).json()
        assert stale_state["status"] == OperationStatus.FAILED.value
        assert stale_state["failure_code"] == "PROCESS_TERMINATED"

        # Live registered task produces 409 carrying the active operation_id
        svc = get_operation_service()
        live_task = asyncio.create_task(asyncio.Event().wait())
        svc.executor.register_task(live_op_id, live_task)
        try:
            conflict = await client.post(
                "/api/v1/operations",
                json={
                    "type": "SERVER_UPGRADE",
                    "target_type": "server",
                    "target_id": "srv-orphan-reap",
                },
                headers=writer,
            )
            assert conflict.status_code == 409
            body = conflict.json()
            assert "Mutating operation 'SERVER_UPGRADE' is already active" in body["message"]
            assert body["detail"]["operation_id"] == live_op_id
        finally:
            live_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await live_task


# ---------------------------------------------------------------------------
# Stage A gap fixes: cooperative cancel, cleanup, progress, timeout, startup policy
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_operation_cooperative_vs_immediate_cancellation() -> None:
    svc = OperationService(event_bus=_FakeBus())

    # Without registered executor task -> immediate CANCELLED
    op_imm = await _make_run_test_op(svc)
    assert svc.executor.cancel_task(op_imm.id) is False
    assert (await svc.request_cancellation(op_imm.id)).status == OperationStatus.CANCELLED

    # With registered task -> CANCEL_REQUESTED, task cancelled, idempotent confirm -> CANCELLED
    op_coop = await _make_run_test_op(svc)
    await svc.start_step(op_coop.id, "ADMISSION_CHECK")
    worker = asyncio.create_task(asyncio.Event().wait())
    svc.executor.register_task(op_coop.id, worker)

    assert (await svc.request_cancellation(op_coop.id)).status == OperationStatus.CANCEL_REQUESTED
    with contextlib.suppress(asyncio.CancelledError):
        await worker
    assert worker.cancelled()

    assert (await svc.confirm_cancellation(op_coop.id)).status == OperationStatus.CANCELLED
    assert (await svc.confirm_cancellation(op_coop.id)).status == OperationStatus.CANCELLED


@pytest.mark.asyncio
async def test_runner_cleanup_cancelled_and_normal_paths(tmp_path: Path) -> None:
    bus = _FakeBus()
    svc = get_operation_service(event_bus=bus)
    runner = DockerTestExecutionRunner()
    server_dir = tmp_path / "srv-gap-1"
    server_dir.mkdir(parents=True, exist_ok=True)

    # 1. Cancelled path: retains debug logs, marks CANCELLED, rejects missing server_dir
    op_cancel = await _make_run_test_op(svc)
    await svc.start_step(op_cancel.id, "SYNTHETIC_PLAYER")
    worker = asyncio.create_task(asyncio.Event().wait())
    svc.executor.register_task(op_cancel.id, worker)
    assert (await svc.request_cancellation(op_cancel.id)).status == OperationStatus.CANCEL_REQUESTED
    with contextlib.suppress(asyncio.CancelledError):
        await worker

    cancel_dir = resolve_test_dir(server_dir, "t-cancel")
    cancel_dir.mkdir(parents=True, exist_ok=True)
    (cancel_dir / "debug.log").write_text("keep me")

    handle_no_srv = TestHandle(
        test_id="t-cancel",
        server_id="srv-gap-1",
        container_name="onx-test-missing-xyz",
        test_dir=str(cancel_dir),
        server_dir="",
        sidecar_runner=None,
        status=TestRunStatus.FAILED,
        operation_id=op_cancel.id,
    )
    with pytest.raises(ValueError, match="authoritative server_dir is required"):
        await runner.cleanup_test(handle_no_srv, passed=False, cancelled=True)

    handle_cancel = TestHandle(
        test_id="t-cancel",
        server_id="srv-gap-1",
        container_name="onx-test-missing-xyz",
        test_dir=str(cancel_dir),
        server_dir=str(server_dir),
        sidecar_runner=None,
        status=TestRunStatus.FAILED,
        operation_id=op_cancel.id,
    )
    await runner.cleanup_test(handle_cancel, passed=False, cancelled=True, server_dir=server_dir)
    reloaded_cancel = await svc.get_operation(op_cancel.id)
    assert reloaded_cancel.status == OperationStatus.CANCELLED
    assert reloaded_cancel.failure_code is None
    assert reloaded_cancel.get_step("CLEANUP") is not None
    assert (cancel_dir / "debug.log").exists()

    # 2. Passed path -> COMPLETED and removes staging dir
    op_ok = await _make_run_test_op(svc)
    await svc.start_step(op_ok.id, "SYNTHETIC_PLAYER")
    ok_dir = resolve_test_dir(server_dir, "t-ok")
    ok_dir.mkdir(parents=True, exist_ok=True)
    await runner.cleanup_test(
        TestHandle(
            test_id="t-ok",
            server_id="srv-gap-1",
            container_name="onx-test-missing-xyz",
            test_dir=str(ok_dir),
            server_dir=str(server_dir),
            sidecar_runner=None,
            status=TestRunStatus.PASSED,
            operation_id=op_ok.id,
        ),
        passed=True,
        server_dir=server_dir,
    )
    assert (await svc.get_operation(op_ok.id)).status == OperationStatus.COMPLETED
    assert not ok_dir.exists()

    # 3. Failed path -> FAILED with TEST_FAILED
    op_bad = await _make_run_test_op(svc)
    await svc.start_step(op_bad.id, "SYNTHETIC_PLAYER")
    bad_dir = resolve_test_dir(server_dir, "t-bad")
    bad_dir.mkdir(parents=True, exist_ok=True)
    await runner.cleanup_test(
        TestHandle(
            test_id="t-bad",
            server_id="srv-gap-1",
            container_name="onx-test-missing-xyz",
            test_dir=str(bad_dir),
            server_dir=str(server_dir),
            sidecar_runner=None,
            status=TestRunStatus.FAILED,
            operation_id=op_bad.id,
        ),
        passed=False,
        server_dir=server_dir,
    )
    reloaded_bad = await svc.get_operation(op_bad.id)
    assert reloaded_bad.status == OperationStatus.FAILED
    assert reloaded_bad.failure_code == "TEST_FAILED"


@pytest.mark.asyncio
async def test_record_step_progress_persists_emits_and_runner_best_effort() -> None:
    bus = _FakeBus()
    svc = OperationService(event_bus=bus)
    op = await _make_run_test_op(svc)
    await svc.start_step(op.id, "SYNTHETIC_PLAYER")
    seq_before = (await svc.get_operation(op.id)).last_event_seq

    step = await svc.record_step_progress(op.id, "SYNTHETIC_PLAYER", 0.4, context={"spawn_ok": 2})
    assert step.progress == 0.4 and step.context["spawn_ok"] == 2

    reloaded = await svc.get_operation(op.id)
    reloaded_step = reloaded.get_step("SYNTHETIC_PLAYER")
    assert reloaded_step is not None and reloaded_step.progress == 0.4
    assert reloaded.last_event_seq == seq_before + 1
    assert bus.events[-1].event_type == "OperationStepEvent"  # type: ignore[attr-defined]
    assert bus.events[-1].progress == 0.4  # type: ignore[attr-defined]

    # Runner progress ping swallows missing/unknown operation IDs without raising
    runner = DockerTestExecutionRunner()
    await runner._report_progress(None, "SYNTHETIC_PLAYER", 0.5)
    await runner._report_progress("op-does-not-exist", "SYNTHETIC_PLAYER", 0.5)


@pytest.mark.asyncio
async def test_operation_timeout_commits_yields_to_cancel_and_watcher() -> None:
    bus = _FakeBus()
    svc = OperationService(event_bus=bus)

    # 1. Direct timeout commits TIMED_OUT once and emits OperationFailedEvent
    op_t = await _make_run_test_op(svc, timeout_seconds=600)
    await svc.start_step(op_t.id, "BOOTSTRAP_VERIFY")
    assert await svc.executor._handle_timeout(op_t.id) is True
    reloaded = await svc.get_operation(op_t.id)
    assert reloaded.status == OperationStatus.TIMED_OUT
    assert reloaded.failure_code == "OPERATION_TIMEOUT"
    assert bus.events[-1].event_type == "OperationFailedEvent"  # type: ignore[attr-defined]
    assert bus.events[-1].event_seq == reloaded.last_event_seq  # type: ignore[attr-defined]
    assert await svc.executor._handle_timeout(op_t.id) is False

    # 2. Timeout yields to in-flight cancellation
    op_c = await _make_run_test_op(svc)
    await svc.start_step(op_c.id, "BOOTSTRAP_VERIFY")
    task = asyncio.create_task(asyncio.Event().wait())
    svc.executor.register_task(op_c.id, task)
    try:
        assert (await svc.request_cancellation(op_c.id)).status == OperationStatus.CANCEL_REQUESTED
        assert await svc.executor._handle_timeout(op_c.id) is False
        assert (await svc.get_operation(op_c.id)).status == OperationStatus.CANCEL_REQUESTED
    finally:
        with contextlib.suppress(asyncio.CancelledError):
            await task

    # 3. Watcher ignores non-positive budgets and fires on active operation
    assert svc.executor.schedule_timeout_watch("op-x", 0) is None
    assert svc.executor.schedule_timeout_watch("op-x", -5) is None
    assert svc.executor.schedule_timeout_watch("op-x", None) is None

    op_w = await _make_run_test_op(svc)
    await svc.start_step(op_w.id, "BOOTSTRAP_VERIFY")
    watcher = svc.executor.schedule_timeout_watch(op_w.id, 0.02)
    assert watcher is not None
    await asyncio.wait_for(watcher, timeout=5)
    assert (await svc.get_operation(op_w.id)).status == OperationStatus.TIMED_OUT
    assert op_w.id not in svc.executor._timeout_watchers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env_policy", "expected_queued_status", "expected_failure_code"),
    [
        (None, OperationStatus.FAILED, "QUEUE_PURGED_ON_RESTART"),
        ("RE_DISPATCH", OperationStatus.QUEUED, None),
        ("BOGUS_VALUE", OperationStatus.FAILED, "QUEUE_PURGED_ON_RESTART"),
    ],
)
async def test_startup_reconciler_queue_policies(
    monkeypatch: pytest.MonkeyPatch,
    env_policy: str | None,
    expected_queued_status: OperationStatus,
    expected_failure_code: str | None,
) -> None:
    if env_policy is None:
        monkeypatch.delenv("ONX_OPERATION_STARTUP_QUEUE_POLICY", raising=False)
    else:
        monkeypatch.setenv("ONX_OPERATION_STARTUP_QUEUE_POLICY", env_policy)

    bus = _FakeBus()
    svc = OperationService(event_bus=bus)
    queued = await _make_run_test_op(svc)
    running = await _make_run_test_op(svc)
    await svc.start_step(running.id, "ADMISSION_CHECK")

    await OperationRecoveryReconciler(event_bus=bus).reconcile_on_startup()

    q = await svc.get_operation(queued.id)
    assert q.status == expected_queued_status
    assert q.failure_code == expected_failure_code

    r = await svc.get_operation(running.id)
    assert r.status == OperationStatus.FAILED
    assert r.failure_code == "PROCESS_TERMINATED"


@pytest.mark.asyncio
async def test_run_isolated_test_timeout_budget_covers_full_run(tmp_path: Path) -> None:
    """RUN_TEST op timeout = boot + duration + watchdog (no 600s false-fire)."""
    bus = _FakeBus()
    svc = get_operation_service(event_bus=bus)
    captured: dict[str, object] = {}

    server = SimpleNamespace(
        server_id="srv-gap-1",
        server_type="vanilla",
        minecraft_version="1.21.1",
        deployment=SimpleNamespace(server_dir=str(tmp_path)),
        bot_verification_settings=None,
        startup_timeout_seconds=None,
        mode="advanced",
    )
    commit = SimpleNamespace(
        id="commit-1",
        server_id="srv-gap-1",
        manifest=SimpleNamespace(
            server_type="vanilla", minecraft_version="1.21.1", configs={}, mods=[]
        ),
    )

    class _ServerRepo:
        async def get(self, _sid: str) -> object:
            return server

    class _VersioningRepo:
        async def list_commits(self, _sid: str, limit: int = 1) -> list[object]:
            return [commit][:limit]

        async def get_commit(self, _cid: str) -> object:
            return commit

        async def get_test_definition(self, _did: str) -> None:
            return None

        async def save_test_run(self, run: object) -> object:
            captured["run"] = run
            return run

    class _Runner:
        async def run_test(self, spec: SimpleNamespace) -> TestHandle:
            captured["spec"] = spec
            return TestHandle(
                test_id=spec.test_id,
                server_id=spec.server_id,
                container_name="onx-test-x",
                test_dir=str(tmp_path),
                sidecar_runner=None,
                status=TestRunStatus.BOOTING,
                operation_id=spec.operation_id,
            )

        async def cleanup_test(self, _handle: TestHandle, passed: bool = True) -> None:
            _ = passed

    handler = RunIsolatedTestHandler(
        server_repo=_ServerRepo(),  # type: ignore[arg-type]
        versioning_repo=_VersioningRepo(),  # type: ignore[arg-type]
        test_runner=_Runner(),  # type: ignore[arg-type]
        event_bus=bus,  # type: ignore[arg-type]
    )
    res = await handler.handle(RunIsolatedTestCommand(server_id="srv-gap-1"))
    assert res.success is True

    op = await svc.get_operation(res.details["operation_id"])
    assert op.timeout_seconds == 120 + 15 * 60 + 5 * 60
    assert captured["spec"].operation_id == op.id  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Operation WS projection, authorization, and operation event field inventory
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_operation_ws_projection_authorization_and_yaml_contract() -> None:
    # 1. WS channel authorization for operation:<id> vs operation:*
    authorizer = ChannelAuthorizer()
    authorizer.set_permissions("user_normal", {"server:read"})
    assert authorizer.can_subscribe("user_normal", "operation:op_123") is True
    assert authorizer.can_subscribe("user_normal", "operation:*") is False

    authorizer.set_permissions("user_admin", {"admin:full"})
    assert authorizer.can_subscribe("user_admin", "operation:*") is True
    assert authorizer.can_subscribe("user_admin", "operation:op_123") is True

    assert ChannelAuthorizer.validate_channel("operation:op_123") is True
    assert ChannelAuthorizer.validate_channel("operation:*") is True
    assert ChannelAuthorizer.validate_channel("operation:op:extra:invalid") is False

    # 2. WS projection allowlist, channel resolution, and dispatched frame payload
    for et in ("OperationStartedEvent", "OperationStepEvent", "OperationCompletedEvent"):
        assert et in WS_DISPATCH_ALLOWLIST

    registry = ConnectionRegistry()
    dispatcher = EventDispatcher(registry, OfflineMessageBuffer(), EventBus())
    op_started = OperationStartedEvent(
        operation_id="op_test_1",
        event_seq=1,
        type="RUN_TEST",
        target_type="server",
        target_id="srv_456",
        server_id="srv_456",
    )
    assert {"operation:op_test_1", "operation:*", "server:srv_456", "server:*"}.issubset(
        dispatcher._resolve_channels(op_started)
    )

    mock_ws = AsyncMock()
    await registry.register("conn_1", mock_ws)
    await registry.subscribe("conn_1", "operation:op_test_1")
    await dispatcher.handle(op_started)

    sent_payload = json.loads(mock_ws.send_bytes.call_args[0][0].decode("utf-8"))
    assert sent_payload["type"] == "event"
    assert sent_payload["event"]["event_type"] == "OperationStartedEvent"
    assert sent_payload["event"]["operation_id"] == "op_test_1"
    assert sent_payload["event"]["event_seq"] == 1

    # 3. contracts/events.yaml v1 schema parity for all 6 operation events
    events_file = BACKEND_DIR.parent / "contracts" / "events.yaml"
    with open(events_file, encoding="utf-8") as f:
        events_spec = yaml.safe_load(f)["events"]

    for yaml_key, event_cls in (
        ("operation.started", OperationStartedEvent),
        ("operation.step", OperationStepEvent),
        ("operation.log", OperationLogEvent),
        ("operation.completed", OperationCompletedEvent),
        ("operation.failed", OperationFailedEvent),
        ("operation.cancelled", OperationCancelledEvent),
    ):
        assert yaml_key in events_spec
        spec = events_spec[yaml_key]
        assert spec["version"] == 1
        assert spec["payload"]["event_seq"] == "integer"
        for field_name in spec["payload"]:
            assert field_name in event_cls.model_fields, (
                f"Field '{field_name}' for '{yaml_key}' missing from {event_cls}"
            )


# ---------------------------------------------------------------------------
# Activity repository, subscriber, and API
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_activity_repository_persistence_filters_retention_and_lock_retry() -> None:
    repo = SQLActivityRepository()
    base_time = 1000.0

    for i in range(10):
        await repo.save(
            ServerActivityLog(
                server_id="srv-filter",
                event_type="plugin.installed" if i % 2 == 0 else "server.config_changed",
                summary=f"Action {i}",
                timestamp=base_time + (i * 10),
                actor_type="user" if i == 0 else "system",
                actor_id="user-123" if i == 0 else None,
                details={"index": i},
            )
        )
    await repo.save(
        ServerActivityLog(
            server_id="srv-other",
            event_type="server.started",
            summary="Other server",
            timestamp=base_time + 200,
        )
    )

    # Newest-first ordering, server scoping, and pagination
    page1, total = await repo.list_by_server("srv-filter", limit=4, offset=0)
    assert total == 10 and len(page1) == 4 and page1[0].summary == "Action 9"
    page2, _ = await repo.list_by_server("srv-filter", limit=4, offset=4)
    assert len(page2) == 4 and page2[0].summary == "Action 5"

    # event_type and timestamp range filters
    plugins, p_total = await repo.list_by_server("srv-filter", event_type="plugin.installed")
    assert p_total == 5 and all(p.event_type == "plugin.installed" for p in plugins)

    ranged, r_total = await repo.list_by_server(
        "srv-filter", from_date=base_time + 25, to_date=base_time + 75
    )
    assert r_total == 5 and len(ranged) == 5

    # Retention cleanup
    deleted = await repo.delete_older_than(cutoff_timestamp=base_time + 75)
    assert deleted == 8  # timestamps 1000..1070
    remaining, rem_total = await repo.list_by_server("srv-filter")
    assert rem_total == 2 and remaining[0].summary == "Action 9"

    # Shared-session rollback and retry on SQLite lock
    async with database.session_factory() as session:
        shared_repo = SQLActivityRepository(session=session)
        real_commit = session.commit
        calls = 0

        async def _flaky_commit() -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise Exception("database is locked")
            await real_commit()

        session.commit = _flaky_commit  # type: ignore[method-assign]
        await shared_repo.save(
            ServerActivityLog(
                server_id="srv-retry",
                event_type="test",
                summary="Retry test",
                timestamp=100.0,
            ),
            max_retries=2,
        )
        assert calls == 2
        retry_items, retry_total = await shared_repo.list_by_server("srv-retry")
        assert retry_total == 1 and retry_items[0].summary == "Retry test"


@pytest.mark.asyncio
async def test_activity_subscriber_maps_domain_events_and_handles_edge_cases() -> None:
    class _InMemoryRepo:
        def __init__(self) -> None:
            self.logs: list[ServerActivityLog] = []

        async def save(self, log: ServerActivityLog) -> None:
            self.logs.append(log)

        async def list_by_server(self, *_args: object, **_kwargs: object):
            return self.logs, len(self.logs)

        async def delete_older_than(self, *_args: object, **_kwargs: object) -> int:
            return 0

    repo = _InMemoryRepo()
    sub = ActivityEventSubscriber(repo)  # type: ignore[arg-type]
    sid = ServerId("srv-life-1")

    for evt in (
        ServerCreatedEvent(server_id=sid, name="My Test Server", minecraft_version="1.21.1"),
        ServerStartedEvent(server_id=sid, pid=1234, port=25565),
        ServerConfigChangedEvent(server_id=sid, changed_keys=["motd", "pvp"]),
        ServerCrashedEvent(server_id=sid, exit_code=1, last_log_lines=["Crash!"]),
        ServerStoppedEvent(server_id=sid),
        PluginInstalledEvent(
            plugin_id="essentialsx", server_id="srv-p", version="2.20.1", name="EssentialsX"
        ),
        PluginEnabledEvent(
            plugin_id="03b2ea67c4db450faac98f39f021b318",
            server_id="srv-p",
            name="SkinsRestorer 15.12.6",
            filename="SkinsRestorer.jar",
        ),
        PluginDisabledEvent(
            plugin_id="47dde75b8c0b4008a5e100762fb66824",
            server_id="srv-p",
            name="6.2.1",
            filename="TAB v6.2.1.jar",
        ),
        BackupCompletedEvent(
            backup_id="bk-123456789", server_id="srv-p", size_bytes=1048576, checksum="abc123sha"
        ),
        BackupRestoredEvent(backup_id="bk-123456789", server_id="srv-p"),
        BranchCreatedEvent(server_id="srv-v1", branch_name="feature-mod-update", branch_id="br-1"),
        CommitCreatedEvent(
            server_id="srv-v1",
            commit_id="cm-abcdef123",
            message="Add Dynmap",
            branch_name="feature-mod-update",
        ),
        TestRunStartedEvent(
            server_id="srv-v1",
            test_id="test-run-1",
            commit_id="cm-abcdef123",
            bot_count=5,
            duration_minutes=10,
        ),
        TestRunCompletedEvent(
            server_id="srv-v1", test_id="test-run-1", commit_id="cm-abcdef123", passed=True
        ),
    ):
        await sub.handle(evt)

    # Historical CommitPromotedEvent JSON backwards-compatibility
    historical_json = (
        '{"event_id": "e-hist-1", "event_type": "CommitPromotedEvent", '
        '"timestamp": 1700000000.0, "correlation_id": "", "schema_version": 1, '
        '"server_id": "srv-v1", "commit_id": "cm-abcdef123", '
        '"test_id": "test-run-1", "keep_world_changes": false, '
        '"forced": true, "actor_id": "admin-1"}'
    )
    promoted = CommitPromotedEvent.model_validate_json(historical_json)
    assert promoted.forced is True and promoted.actor_id == "admin-1"
    await sub.handle(promoted)

    assert [log.event_type for log in repo.logs] == [
        "server.created",
        "server.started",
        "server.config_changed",
        "server.crashed",
        "server.stopped",
        "plugin.installed",
        "plugin.enabled",
        "plugin.disabled",
        "backup.completed",
        "backup.restored",
        "versioning.branch_created",
        "versioning.commit_created",
        "versioning.test_started",
        "versioning.test_completed",
        "versioning.promoted",
    ]
    assert "exit code: 1" in repo.logs[3].summary
    assert repo.logs[6].summary == "Plugin/mod 'SkinsRestorer 15.12.6' enabled"
    assert repo.logs[7].summary == "Plugin/mod 'TAB v6.2.1' disabled"
    assert "5 bots" in repo.logs[12].summary
    assert "verification passed" in repo.logs[13].summary
    assert "cm-abcde" in repo.logs[14].summary

    # Ignores global events without server_id
    class _GlobalEvent(DomainEvent):
        name: str

    count_before = len(repo.logs)
    await sub.handle(_GlobalEvent(name="global_settings_changed"))
    assert len(repo.logs) == count_before

    # Resilient to repository save failures (does not propagate)
    failing_repo = AsyncMock()
    failing_repo.save.side_effect = RuntimeError("DB connection dropped")
    await ActivityEventSubscriber(failing_repo).handle(
        ServerStoppedEvent(server_id=ServerId("srv-resilient"))
    )
    failing_repo.save.assert_called_once()


@pytest.mark.asyncio
async def test_activity_api_auth_pagination_filters_and_not_found() -> None:
    app, _, _, _ = build_test_app()
    await seed_server(
        "srv-act-1",
        "ActivityServer",
        "/tmp/test_srv_act_1",
        server_type="vanilla",
        owner_id="usr-owner",
    )
    await seed_membership("mem-act-1", "srv-act-1", "usr-viewer", "viewer")

    now = time.time()
    repo = SQLActivityRepository()
    for i in range(15):
        await repo.save(
            ServerActivityLog(
                server_id="srv-act-1",
                event_type="server.started" if i % 2 == 0 else "plugin.installed",
                summary=f"Activity log entry {i}",
                timestamp=now - (15 - i) * 10,
                actor_type="user" if i % 2 == 0 else "system",
                actor_id="usr-owner" if i % 2 == 0 else None,
                details={"index": i},
            )
        )

    owner_hdr = await seed_principal_api_key("usr-owner", role="viewer")
    viewer_hdr = await seed_principal_api_key("usr-viewer", role="viewer")
    outsider_hdr = await seed_principal_api_key("usr-other", role="viewer")

    async with open_test_client(app) as client:
        assert (await client.get("/api/v1/servers/srv-act-1/activity")).status_code == 401
        assert (
            await client.get("/api/v1/servers/srv-act-1/activity", headers=outsider_hdr)
        ).status_code == 403
        assert (
            await client.get("/api/v1/servers/srv-act-1/activity", headers=viewer_hdr)
        ).status_code == 200
        assert (
            await client.get("/api/v1/servers/srv-nonexistent/activity", headers=owner_hdr)
        ).status_code == 404

        p1 = (
            await client.get(
                "/api/v1/servers/srv-act-1/activity?limit=5&offset=0", headers=owner_hdr
            )
        ).json()
        assert p1["total"] == 15 and len(p1["items"]) == 5
        assert p1["items"][0]["summary"] == "Activity log entry 14"

        p2 = (
            await client.get(
                "/api/v1/servers/srv-act-1/activity?limit=5&offset=5", headers=owner_hdr
            )
        ).json()
        assert len(p2["items"]) == 5
        assert p2["items"][0]["summary"] == "Activity log entry 9"

        filtered = (
            await client.get(
                "/api/v1/servers/srv-act-1/activity?event_type=plugin.installed", headers=owner_hdr
            )
        ).json()
        assert filtered["total"] == 7
        assert all(item["event_type"] == "plugin.installed" for item in filtered["items"])


class _Events(EventHandler):
    def __init__(self, bus: EventBus, *types: type[DomainEvent]) -> None:
        self.events: list[DomainEvent] = []
        for event_type in types:
            bus.subscribe(event_type.__name__, self)

    async def handle(self, event: DomainEvent) -> None:
        self.events.append(event)


async def _upgrade_row(upgrade_id: str) -> ServerUpgradeModel:
    async with database.session_factory() as session:
        row = await session.get(ServerUpgradeModel, upgrade_id)
        assert row is not None
        return row


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout, warning", [(900, 600), (1200, 600), (300, 201), (60, 40)])
async def test_timeout_warning_and_failure_report_the_active_step(
    monkeypatch: pytest.MonkeyPatch, timeout: int, warning: int
) -> None:
    bus = EventBus()
    events = _Events(bus, OperationStepEvent, OperationLogEvent, OperationFailedEvent)
    svc = OperationService(event_bus=bus)
    calls: asyncio.Queue[tuple[float, Callable[[], None]]] = asyncio.Queue()
    loop = asyncio.get_running_loop()
    virtual_now = 0.0
    warning_published = asyncio.Event()

    class _WarningSignal(EventHandler):
        async def handle(self, _event: DomainEvent) -> None:
            warning_published.set()

    bus.subscribe("OperationLogEvent", _WarningSignal())

    async def controlled_sleep(seconds: float) -> None:
        released = asyncio.Event()

        def release() -> None:
            nonlocal virtual_now
            virtual_now += seconds
            released.set()

        calls.put_nowait((seconds, release))
        await released.wait()

    clock_loop = SimpleNamespace(time=lambda: virtual_now, create_task=loop.create_task)
    monkeypatch.setattr(
        executor_module,
        "asyncio",
        SimpleNamespace(
            sleep=controlled_sleep,
            CancelledError=asyncio.CancelledError,
            get_running_loop=lambda: clock_loop,
            current_task=asyncio.current_task,
            create_task=asyncio.create_task,
            wait=asyncio.wait,
        ),
    )
    op = await svc.create_operation(
        type="MODPACK_INSTALL", target_type="server", target_id="timeout-regression",
        timeout_seconds=timeout,
        initial_steps=[{"step_id": "DOWNLOAD_MODS", "sequence": 1}],
    )
    await svc.start_step(op.id, "DOWNLOAD_MODS")

    async def run() -> None:
        await asyncio.Event().wait()

    response = Response()
    await router._run_upgrade_worker(svc, op, run, None, async_mode=True, response=response)
    worker = svc.executor.get_task(op.id)
    assert worker is not None
    watcher = svc.executor._timeout_watchers[op.id]
    assert watcher is not None
    try:
        async with asyncio.timeout(5):
            delay, release = await calls.get()
            assert delay == warning
            release()
            await warning_published.wait()
            delay, release = await calls.get()
            assert delay == timeout - warning
            slow = await svc.get_operation(op.id)
            assert slow.status == OperationStatus.RUNNING
            assert not worker.done()
            logs = [e for e in events.events if isinstance(e, OperationLogEvent)]
            slow_step = slow.get_step("DOWNLOAD_MODS")
            assert slow_step is not None
            assert slow_step.context["slow_warning"] is True
            assert slow_step.context["active_step_id"] == "DOWNLOAD_MODS"
            assert len(logs) == 1
            assert logs[0].level == "warning" and logs[0].step_id == "DOWNLOAD_MODS"
            assert any(
                isinstance(e, OperationStepEvent) and e.context.get("slow_warning")
                for e in events.events
            )
            release()
            await watcher
            with pytest.raises(asyncio.CancelledError):
                await worker
    finally:
        watcher.cancel()
        worker.cancel()
        await asyncio.gather(watcher, worker, return_exceptions=True)

    failed = await svc.get_operation(op.id)
    assert failed.status == OperationStatus.TIMED_OUT
    assert failed.failure_code == "OPERATION_TIMEOUT"
    failed_step = failed.get_step("DOWNLOAD_MODS")
    assert failed_step is not None and failed_step.status == StepStatus.FAILED
    assert failed_step.context["timeout_elapsed_ms"] >= 0
    failures = [e for e in events.events if isinstance(e, OperationFailedEvent)]
    assert len(failures) == 1
    assert failures[0].failed_step_id == "DOWNLOAD_MODS"
    assert str(timeout) in failures[0].error_message
    assert "DOWNLOAD_MODS" in failures[0].error_message


@pytest.mark.asyncio
@pytest.mark.parametrize("recover", ["shutdown", "startup"])
async def test_recovery_does_not_leave_modpack_or_upgrade_applying(recover: str) -> None:
    await seed_server("recovery-regression", "Recovery regression", None)
    svc = OperationService(event_bus=EventBus())
    op = await svc.create_operation(
        type="MODPACK_INSTALL", target_type="server", target_id="recovery-regression",
        initial_steps=[{"step_id": "DOWNLOAD_MODS", "sequence": 1}],
    )
    await svc.start_step(op.id, "DOWNLOAD_MODS")
    async with database.session_factory() as session:
        session.add(ServerUpgradeModel(
            id="recovery-install", server_id="recovery-regression", kind="modpack_install",
            mode="simple", status="applying", operation_id=op.id, target_mc="1.21.1",
            target_loader_id="fabric", target_loader_version="0.16.5",
        ))
        if recover == "startup":
            session.add(ServerUpgradeModel(
                id="orphan-upgrade", server_id="recovery-regression", kind="server_upgrade",
                mode="simple", status="applying", target_mc="1.21.1", target_loader_id="fabric",
                target_loader_version="0.16.5",
            ))
        await session.commit()

    if recover == "shutdown":
        worker = asyncio.create_task(asyncio.Event().wait())
        svc.executor.register_task(op.id, worker)
        await svc.executor.shutdown(grace_seconds=1)
        expected = "SERVER_SHUTDOWN"
        assert worker.cancelled()
    else:
        await OperationRecoveryReconciler().reconcile_on_startup()
        expected = "PROCESS_TERMINATED"
        orphan = await _upgrade_row("orphan-upgrade")
        assert (orphan.status, orphan.error_code) == ("failed", expected)
    failed = await svc.get_operation(op.id)
    assert (failed.status, failed.failure_code) == (OperationStatus.FAILED, expected)
    assert failed.get_step("DOWNLOAD_MODS").status == StepStatus.FAILED
    install = await _upgrade_row("recovery-install")
    assert (install.status, install.error_code) == ("failed", expected)
