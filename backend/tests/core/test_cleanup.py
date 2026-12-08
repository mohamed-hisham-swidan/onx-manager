"""Cleanup task & cron, CQRS/event buses, idempotency, saga, UoW, event store, and settings."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml
from sqlalchemy import event as sa_event
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.modules.event_store.models  # noqa: F401
from app.core.command_bus import Command, CommandBus, CommandHandler, CommandResult, Middleware
from app.core.config import AppSettings
from app.core.event_bus import DomainEvent, EventBus, EventHandler, Priority
from app.core.idempotency import IdempotencyKey, IdempotencyMiddleware, InMemoryIdempotencyStore
from app.core.logging import configure_logging
from app.core.persistence.base import Base
from app.core.persistence.db import database
from app.core.persistence.unit_of_work import UnitOfWork
from app.core.query_bus import Query, QueryBus, QueryHandler, QueryMiddleware
from app.core.saga import SagaOrchestrator, SagaStatus, SagaStep, SagaStepStatus
from app.core.settings_store import (
    _persist,
    get_live_settings,
    get_ui_setting_defaults,
    init_settings_store,
    update_settings,
)
from app.main import ensure_cleanup_cron_job
from app.modules.event_store import repository as event_repo_mod
from app.modules.event_store.chain import EventChain, compute_hash
from app.modules.event_store.dead_letter import DeadLetterService
from app.modules.event_store.models import DeadLetterEventModel, StoredEventModel
from app.modules.event_store.repository import EventFilters, SQLEventRepository
from app.modules.shared.value_objects import PluginVersion
from app.tasks.base import TaskQueue, TaskStatus
from app.tasks.definitions.cleanup_task import run_cleanup_task
from app.tasks.scheduler import CronJobModel, Scheduler
from tests.helpers import open_test_client, seed_principal_api_key, seed_user

# ── Cleanup task & idempotent cron registration ─────────────────────────────


@pytest.mark.asyncio
class TestCleanupTaskAndCron:
    async def test_cleanup_task_requires_db_and_respects_ttl_hot_reload(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with patch.object(database, "_session_factory", None), pytest.raises(RuntimeError):
            await run_cleanup_task({})

        mock_session = AsyncMock()
        mock_result = MagicMock(rowcount=0)
        mock_result.fetchall.return_value = []
        mock_session.execute = AsyncMock(return_value=mock_result)
        mock_sf = MagicMock()
        mock_sf.return_value.__aenter__ = AsyncMock(return_value=mock_session)
        mock_sf.return_value.__aexit__ = AsyncMock(return_value=None)
        monkeypatch.setattr(database, "_session_factory", mock_sf)

        params = {
            "cleanup_logs": False,
            "cleanup_idempotency": True,
            "cleanup_events": False,
            "cleanup_task_queue": False,
            "cleanup_metrics": False,
            "cleanup_refresh_tokens": False,
        }
        await run_cleanup_task(params)
        update_settings({"idempotency_ttl_hours": 12})
        await run_cleanup_task(params)
        idempotency_calls = [
            call
            for call in mock_session.execute.call_args_list
            if "idempotency_keys" in str(call.args[0])
        ]
        assert len(idempotency_calls) == 2
        first_cutoff = idempotency_calls[0].args[1]["cutoff"]
        second_cutoff = idempotency_calls[1].args[1]["cutoff"]
        assert second_cutoff > first_cutoff

    async def test_startup_ensures_cleanup_cron_job_idempotently(self) -> None:
        async def _sf():
            return database.session_factory()

        class _DummyQueue(TaskQueue):
            async def enqueue(self, _n: str, _p: dict | None = None, _d: int = 0) -> str:
                return "tid"

            async def cancel(self, _tid: str) -> bool:
                return True

            async def get_status(self, _tid: str) -> TaskStatus:
                return TaskStatus.PENDING

            async def get_result(self, _tid: str):
                return None

        scheduler = Scheduler(_sf)
        scheduler.set_task_queue(_DummyQueue())
        await scheduler.start()
        try:
            assert await ensure_cleanup_cron_job(scheduler, _sf) is True
            assert await ensure_cleanup_cron_job(scheduler, _sf) is False

            async with database.session_factory() as sess:
                rows = (
                    (
                        await sess.execute(
                            select(CronJobModel).where(CronJobModel.task_name == "run_cleanup_task")
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(rows) == 1
                assert rows[0].name == "system_cleanup_daily"
                assert rows[0].cron_expression == "interval:86400s"
        finally:
            await scheduler.stop()

    async def test_cleanup_retains_consumed_session_tokens_until_family_absolute_expiry(
        self,
    ) -> None:
        from datetime import timedelta

        from app.modules.auth.infrastructure.models import AuthSessionModel, RefreshTokenModel
        from app.modules.auth.infrastructure.sessions import (
            RotationOutcome,
            issue_session,
            rotate_session,
        )

        await seed_user("u-clean", "cleanuser", role="viewer")
        now = datetime.now(UTC)

        assert database._session_factory is not None
        async with database._session_factory() as sess:
            live_sess, live_tok = await issue_session(
                sess, "u-clean", remember_me=False, device_label="Live", now=now
            )
            rot = await rotate_session(sess, live_tok, now=now + timedelta(minutes=1))
            assert rot.outcome == RotationOutcome.ROTATED
            live_sid = live_sess.id

            expired_sess, expired_tok = await issue_session(
                sess,
                "u-clean",
                remember_me=False,
                device_label="Expired",
                now=now - timedelta(days=2),
            )
            expired_sid = expired_sess.id
            await sess.commit()

        counts = await run_cleanup_task(
            {
                "cleanup_logs": False,
                "cleanup_idempotency": False,
                "cleanup_events": False,
                "cleanup_task_queue": False,
                "cleanup_metrics": False,
                "cleanup_refresh_tokens": True,
            }
        )
        assert counts["refresh_tokens_deleted"] == 1

        async with database._session_factory() as sess:
            # Expired family & its token are removed
            assert await sess.get(AuthSessionModel, expired_sid) is None
            exp_rows = (
                (
                    await sess.execute(
                        select(RefreshTokenModel).where(RefreshTokenModel.session_id == expired_sid)
                    )
                )
                .scalars()
                .all()
            )
            assert exp_rows == []

            # Live family's consumed + active tokens survive until absolute_expires_at
            assert await sess.get(AuthSessionModel, live_sid) is not None
            live_rows = (
                (
                    await sess.execute(
                        select(RefreshTokenModel).where(RefreshTokenModel.session_id == live_sid)
                    )
                )
                .scalars()
                .all()
            )
            assert len(live_rows) == 2
            assert any(r.consumed_at is not None for r in live_rows)
            # Reuse detection still works against retained consumed evidence
            reuse = await rotate_session(sess, live_tok, now=now + timedelta(minutes=2))
            assert reuse.outcome == RotationOutcome.REUSE
            await sess.commit()


# ── CommandBus, QueryBus, EventBus & full pipeline ──────────────────────────


class _EchoCmd(Command):
    value: str
    idempotency_key: IdempotencyKey | None = None


class _EchoQuery(Query):
    item_id: str


class _SampleEvent(DomainEvent):
    data: str = ""


@pytest.mark.asyncio
class TestBusesAndPipeline:
    async def test_command_and_query_bus_dispatch_and_middleware_order(
        self, command_bus: CommandBus, query_bus: QueryBus
    ) -> None:
        assert (await command_bus.send(_EchoCmd(value="x"))).error_code == "HANDLER_NOT_FOUND"
        with pytest.raises(Exception) as q_exc:
            await query_bus.ask(_EchoQuery(item_id="x"))
        assert q_exc.value.code == "HANDLER_NOT_FOUND"

        order: list[str] = []

        class _CM(Middleware):
            def __init__(self, tag: str) -> None:
                self.tag = tag

            async def __call__(self, cmd: Command, nxt) -> CommandResult:
                order.append(f"{self.tag}_in")
                res = await nxt(cmd)
                order.append(f"{self.tag}_out")
                return res

        class _CH(CommandHandler[_EchoCmd]):
            async def handle(self, command: _EchoCmd) -> CommandResult:
                return CommandResult(success=True, data={"echo": command.value})

        command_bus.register(_EchoCmd, _CH())
        command_bus.add_middleware(_CM("m1"))
        command_bus.add_middleware(_CM("m2"))
        c_res = await command_bus.send(_EchoCmd(value="hi"))
        assert c_res.success is True and c_res.data == {"echo": "hi"}
        assert order == ["m1_in", "m2_in", "m2_out", "m1_out"]

        q_order: list[str] = []

        class _QM(QueryMiddleware):
            def __init__(self, tag: str) -> None:
                self.tag = tag

            async def __call__(self, q: Query, nxt):
                q_order.append(self.tag)
                return await nxt(q)

        class _QH(QueryHandler[_EchoQuery]):
            async def handle(self, query: _EchoQuery) -> dict:
                return {"id": query.item_id}

        query_bus.register(_EchoQuery, _QH())
        query_bus.add_middleware(_QM("q1"))
        query_bus.add_middleware(_QM("q2"))
        assert await query_bus.ask(_EchoQuery(item_id="abc")) == {"id": "abc"}
        assert q_order == ["q1", "q2"]

    async def test_command_dispatch_redacts_unexpected_failure(self, command_bus, caplog) -> None:
        class FailingCommand(CommandHandler[_EchoCmd]):
            async def handle(self, command: _EchoCmd) -> CommandResult:
                raise RuntimeError(command.value)

        command_bus.register(_EchoCmd, FailingCommand())
        error = await command_bus.send(_EchoCmd(value="private-test-credential"))

        assert error.error_code == "UNEXPECTED_ERROR"
        assert "private-test-credential" not in (error.error or "")
        assert "private-test-credential" not in caplog.text

    async def test_event_bus_priority_tiers_unsubscribe_and_dlq(self, event_bus: EventBus) -> None:
        tier_order: list[str] = []

        class _TierHandler(EventHandler):
            def __init__(self, name: str, delay: float = 0.0) -> None:
                self.name = name
                self.delay = delay

            async def handle(self, _event: DomainEvent) -> None:
                if self.delay:
                    await asyncio.sleep(self.delay)
                tier_order.append(self.name)

        event_bus.subscribe("_SampleEvent", _TierHandler("low"), priority=Priority.LOW)
        event_bus.subscribe("_SampleEvent", _TierHandler("normal"), priority=Priority.NORMAL)
        event_bus.subscribe("_SampleEvent", _TierHandler("high"), priority=Priority.HIGH)
        sub_crit = event_bus.subscribe(
            "_SampleEvent", _TierHandler("critical", delay=0.02), priority=Priority.CRITICAL
        )

        ev = _SampleEvent(data="go")
        await event_bus.publish(ev)
        assert ev.event_type == "_SampleEvent"
        assert tier_order == ["critical", "high", "normal", "low"]

        # Unsubscribe removes handler
        event_bus.unsubscribe(sub_crit)
        tier_order.clear()
        await event_bus.publish(_SampleEvent(data="go2"))
        assert "critical" not in tier_order

        # Exhausted retries send event to bounded DLQ
        class _AlwaysFail(EventHandler):
            calls = 0

            async def handle(self, _event: DomainEvent) -> None:
                self.calls += 1
                raise RuntimeError("boom")

        failing = _AlwaysFail()
        event_bus.subscribe("dlq.test", failing)
        await event_bus.publish(DomainEvent(event_type="dlq.test"))
        assert event_bus.dead_letter_count == 1
        assert event_bus._dead_letter_queue.maxlen == 1000
        assert failing.calls == event_bus.retry_attempts

    async def test_idempotency_pipeline_expiry_concurrency_and_failure_retry(self) -> None:
        # Store expiry
        short_store = InMemoryIdempotencyStore(ttl_hours=0)
        await short_store.mark_completed("exp", CommandResult(success=True))
        await asyncio.sleep(0.01)
        assert await short_store.is_duplicate("exp") is False

        # ISS-002: concurrent identical keys execute handler exactly once
        @dataclass
        class _IdemCmd:
            idempotency_key: IdempotencyKey
            name: str

        store = InMemoryIdempotencyStore()
        mw = IdempotencyMiddleware(store)
        call_count = 0

        async def _slow_next(cmd: _IdemCmd) -> CommandResult:
            nonlocal call_count
            call_count += 1
            await asyncio.sleep(0.02)
            return CommandResult(success=True, data={"for": cmd.name, "count": call_count})

        key = IdempotencyKey("idem-concurrent")
        r1, r2 = await asyncio.gather(
            mw(_IdemCmd(key, "c1"), _slow_next),
            mw(_IdemCmd(key, "c2"), _slow_next),
        )
        assert call_count == 1
        assert r1.data == r2.data == {"for": "c1", "count": 1}

        # Exception clears reservation so retry succeeds
        should_fail = True

        async def _flaky(_cmd: _IdemCmd) -> CommandResult:
            if should_fail:
                raise RuntimeError("transient")
            return CommandResult(success=True, data={"recovered": True})

        retry_cmd = _IdemCmd(IdempotencyKey("idem-retry"), "r")
        with pytest.raises(RuntimeError, match="transient"):
            await mw(retry_cmd, _flaky)
        should_fail = False
        assert (await mw(retry_cmd, _flaky)).data == {"recovered": True}


# ── Saga orchestrator & compensation ────────────────────────────────────────


@pytest.mark.asyncio
class TestSagaOrchestrator:
    async def test_success_compensation_failure_and_nonexistent(self) -> None:
        orch = SagaOrchestrator()
        executed: list[str] = []
        s_ok = await orch.create_saga(
            "ok",
            [
                SagaStep("s1", forward=lambda: executed.append("1")),
                SagaStep("s2", forward=lambda: executed.append("2")),
            ],
        )
        assert (await orch.execute(s_ok.saga_id)).status == SagaStatus.COMPLETED
        assert executed == ["1", "2"]

        with pytest.raises(ValueError, match="not found"):
            await orch.execute("missing-saga")

        # ISS-003: failed forward step is never compensated; prior steps are compensated
        comp1, comp2 = MagicMock(), MagicMock()
        s_comp = await orch.create_saga(
            "comp",
            [
                SagaStep("s1", forward=MagicMock(), compensate=comp1),
                SagaStep(
                    "s2", forward=MagicMock(side_effect=RuntimeError("boom")), compensate=comp2
                ),
            ],
        )
        res_comp = await orch.execute(s_comp.saga_id)
        assert res_comp.status == SagaStatus.COMPENSATED
        assert comp1.called and not comp2.called

        # Compensation raising marks saga FAILED and records error
        step1 = SagaStep(
            "s1",
            forward=MagicMock(),
            compensate=MagicMock(side_effect=RuntimeError("comp exploded")),
        )
        step2 = SagaStep("s2", forward=MagicMock(side_effect=RuntimeError("fwd boom")))
        s_fail = await orch.create_saga("comp_fail", [step1, step2])
        res_fail = await orch.execute(s_fail.saga_id)
        assert res_fail.status == SagaStatus.FAILED
        assert "comp exploded" in (res_fail.error or "")
        assert step1.status == SagaStepStatus.FAILED

    async def test_timeout_compensates_executed_steps(self) -> None:
        orch = SagaOrchestrator()
        comp = MagicMock()

        async def _slow() -> None:
            await asyncio.sleep(0.03)

        step1 = SagaStep("s1", forward=_slow, compensate=comp)
        step2 = SagaStep("s2", forward=MagicMock())
        saga = await orch.create_saga("timeout", [step1, step2], timeout_seconds=0.005)
        res = await orch.execute(saga.saga_id)
        assert res.status == SagaStatus.COMPENSATED
        assert res.error == "Saga timed out"
        assert comp.called and step1.status == SagaStepStatus.COMPENSATED

        # Immediate timeout before step 1 runs does not compensate
        comp_imm = MagicMock()
        saga_imm = await orch.create_saga(
            "imm", [SagaStep("s1", forward=MagicMock(), compensate=comp_imm)], timeout_seconds=0.0
        )
        await asyncio.sleep(0.005)
        res_imm = await orch.execute(saga_imm.saga_id)
        assert res_imm.status == SagaStatus.FAILED and not comp_imm.called


# ── UnitOfWork ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestUnitOfWork:
    async def test_session_closing_and_partial_event_publish_failure(self) -> None:
        with pytest.raises(RuntimeError, match="not started"):
            _ = UnitOfWork().session

        for commit_err in (None, RuntimeError("commit boom")):
            session = AsyncMock()
            session.close = AsyncMock()
            if commit_err:
                session.commit.side_effect = commit_err
            msf = AsyncMock()
            msf.__aenter__ = AsyncMock(return_value=session)
            with patch("app.core.persistence.unit_of_work.database") as mock_db:
                mock_db.session_factory.return_value = msf
                if commit_err:
                    with pytest.raises(RuntimeError, match="commit boom"):
                        async with UnitOfWork():
                            pass
                else:
                    async with UnitOfWork():
                        pass
            session.close.assert_awaited_once()

        # Partial event publishing failure still publishes remaining events and clears queue
        bus = EventBus()
        seen: list[str] = []

        async def _failing_publish(ev: DomainEvent) -> None:
            seen.append(ev.event_type)
            if ev.event_type == "event.fail":
                raise RuntimeError("publish failed")

        bus.publish = _failing_publish  # type: ignore[method-assign]
        uow = UnitOfWork(event_bus=bus)
        uow.add_event(DomainEvent(event_type="event.fail"))
        uow.add_event(DomainEvent(event_type="event.ok"))
        await uow.commit()
        await uow.commit()
        assert seen == ["event.fail", "event.ok"]
        assert [entry.event.event_type for entry in bus.dead_letter_queue] == ["event.fail"]

        # Durable DB commit survives post-commit publish error without rolling back
        from app.modules.auth.infrastructure.models import SystemStateModel

        bus2 = EventBus()

        async def _always_boom(_ev: DomainEvent) -> None:
            raise RuntimeError("subscriber crashed")

        bus2.publish = _always_boom  # type: ignore[method-assign]
        async with UnitOfWork(event_bus=bus2) as live_uow:
            live_uow.session.add(
                SystemStateModel(
                    id="uow-durable",
                    initialized=True,
                    access_mode="GLOBAL",
                    password_configured=True,
                )
            )
            live_uow.add_event(DomainEvent(event_type="post.commit.boom"))

        assert [entry.event.event_type for entry in bus2.dead_letter_queue] == ["post.commit.boom"]
        async with database.session_factory() as verify_sess:
            persisted = await verify_sess.get(SystemStateModel, "uow-durable")
            assert persisted is not None and persisted.access_mode == "GLOBAL"

    async def test_defer_cleanup_lifo_mixed_sync_async_and_exception_suppression(self) -> None:
        uow = UnitOfWork()
        calls: list[str] = []

        async def _async_ok() -> None:
            calls.append("async")

        async def _async_fail() -> None:
            raise RuntimeError("cleanup boom")

        uow.defer_cleanup(_async_ok)
        uow.defer_cleanup(_async_fail)
        uow.defer_cleanup(lambda: calls.append("sync"))
        uow.add_event(DomainEvent(event_type="cleared"))
        await uow.rollback()
        assert calls == ["sync", "async"]
        assert uow._events == []

        # Commit clears deferred cleanups without running them
        calls.clear()
        uow.defer_cleanup(lambda: calls.append("should-not-run"))
        await uow.commit()
        assert calls == []


# ── EventStore hash chain, concurrency, dead letter & repository ────────────


@pytest.mark.asyncio
class TestEventStoreChainAndDeadLetter:
    async def test_hash_chain_verify_from_id_and_concurrent_append_linearity(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        h1 = compute_hash("a", "t", "c", "{}", 1, 100.0, "")
        h2 = compute_hash("a", "t", "c", "{}", 1, 100.0, "")
        h3 = compute_hash("b", "t", "c", "{}", 1, 100.0, "")
        assert h1 == h2 and len(h1) == 64 and h1 != h3

        engine = create_async_engine(
            f"sqlite+aiosqlite:///{tmp_path.as_posix()}/chain_concurrency.db",
            connect_args={"timeout": 30.0, "check_same_thread": False},
        )

        @sa_event.listens_for(engine.sync_engine, "connect")
        def _pragma(dbapi_conn, _record):
            cur = dbapi_conn.cursor()
            try:
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA busy_timeout=30000")
                cur.execute("PRAGMA synchronous=NORMAL")
            finally:
                cur.close()

        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(engine, expire_on_commit=False)

            async with factory() as sess:
                chain = EventChain(sess)
                assert await chain.verify_chain() is True
                await chain.append_chain(DomainEvent(event_type="genesis", event_id="id-1"))
                await sess.commit()

            # Force TOCTOU overlap with asyncio.Barrier -> retry-on-conflict keeps chain linear
            barrier = asyncio.Barrier(2)
            orig_get_last = event_repo_mod.SQLEventRepository.get_last_event
            barrier_passed = False

            async def _hooked_get_last(self):
                nonlocal barrier_passed
                res = await orig_get_last(self)
                if not barrier_passed:
                    await barrier.wait()
                    barrier_passed = True
                return res

            monkeypatch.setattr(
                event_repo_mod.SQLEventRepository, "get_last_event", _hooked_get_last
            )

            async def _worker(eid: str, etype: str):
                async with factory() as s:
                    stored = await EventChain(s).append_chain(
                        DomainEvent(event_type=etype, event_id=eid)
                    )
                    await s.commit()
                    return stored

            stored_a, stored_b = await asyncio.gather(
                _worker("id-2", "race.a"),
                _worker("id-3", "race.b"),
            )

            async with factory() as sess:
                rows = list(
                    (
                        await sess.execute(
                            select(StoredEventModel).order_by(StoredEventModel.id.asc())
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(rows) == 3
                assert stored_a.previous_hash != stored_b.previous_hash
                assert rows[2].previous_hash == rows[1].hash

                chain = EventChain(sess)
                assert await chain.verify_chain(from_id=1) is True
                assert await chain.verify_chain(from_id=2) is True
                assert await chain.verify_chain(from_id=3) is True
                assert await chain.verify_chain_from_id("id-2") is True
                assert await chain.verify_chain_from_id("id-3") is True
        finally:
            await engine.dispose()

    async def test_dead_letter_service_and_repository_replay(self) -> None:
        class _ConcreteDLQEvent(DomainEvent):
            event_type: str = "_ConcreteDLQEvent"
            extra_data: str = ""

        async with database.session_factory() as sess:
            repo = SQLEventRepository(sess)
            await repo.append(DomainEvent(event_type="test.a"), hash_value="h1", previous_hash="")
            await repo.append(DomainEvent(event_type="test.b"), hash_value="h2", previous_hash="h1")
            await sess.commit()
            assert await repo.count() == 2
            assert len(await repo.query(EventFilters(event_type="test.a"))) == 1

            # DeadLetterService missing operations return False
            mock_bus = AsyncMock()
            svc = DeadLetterService(sess, mock_bus)
            assert await svc.replay("missing") is False
            assert await svc.delete("missing") is False
            assert await svc.resolve("missing") is False

            # Replay reconstructs concrete DomainEvent subclass, marks resolved, increments count
            dl_row = DeadLetterEventModel(
                event_id="dl-concrete-1",
                event_type="_ConcreteDLQEvent",
                data_json=json.dumps(
                    {"extra_data": "payload_val", "event_type": "_ConcreteDLQEvent"}
                ),
                error="failure",
                created_at=datetime.now(UTC),
                resolved=0,
                replay_count=0,
            )
            sess.add(dl_row)
            await sess.commit()

            assert await svc.replay("dl-concrete-1") is True
            dispatched = mock_bus.publish.call_args[0][0]
            assert isinstance(dispatched, _ConcreteDLQEvent)
            assert dispatched.extra_data == "payload_val"
            assert dl_row.resolved == 1 and dl_row.replay_count == 1


# ── Settings persistence, hot-reload, log lifecycle & SemVer ────────────────


class TestSettingsPersistenceAndLogLifecycle:
    def test_dual_env_precedence_and_legacy_app_name_migration(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MCS_LOG_LEVEL", "DEBUG")
        monkeypatch.delenv("ONX_LOG_LEVEL", raising=False)
        assert AppSettings().log_level == "DEBUG"
        monkeypatch.setenv("ONX_LOG_LEVEL", "WARNING")
        assert AppSettings().log_level == "WARNING"

        legacy_yaml = tmp_path / "legacy_settings.yaml"
        legacy_yaml.write_text("app_name: mcs-manager\n", encoding="utf-8")
        monkeypatch.setattr("app.core.settings_store._SETTINGS_FILE", legacy_yaml)
        init_settings_store(legacy_yaml)
        assert get_live_settings().app_name == "onx-manager"
        assert "app_name: onx-manager" in legacy_yaml.read_text(encoding="utf-8")

    def test_update_coercion_persistence_and_posix_mode(self, tmp_path: Path) -> None:
        live, restart = update_settings(
            {
                "rate_limit_per_minute": 0,
                "idempotency_ttl_hours": -5,
                "circuit_breaker_max_failures": 999,
                "circuit_breaker_timeout_seconds": 0,
                "event_bus_retry_attempts": -2,
                "saga_timeout_seconds": 1,
                "log_level": "  warning ",
                "app_name": "   ",
            }
        )
        assert (live.rate_limit_per_minute, live.idempotency_ttl_hours) == (10, 1)
        assert (live.circuit_breaker_max_failures, live.circuit_breaker_timeout_seconds) == (100, 1)
        assert (live.event_bus_retry_attempts, live.saga_timeout_seconds) == (0, 10)
        assert live.log_level == "WARNING" and live.app_name == "onx-manager"
        assert "log_level" in restart and "rate_limit_per_minute" not in restart

        live_bad, _ = update_settings({"log_level": "NOT_A_LEVEL"})
        assert live_bad.log_level == "INFO"

        if os.name == "posix":
            target = tmp_path / "perm_settings.yaml"
            target.write_text("rate_limit_per_minute: 60\n")
            os.chmod(target, 0o600)
            _persist(get_live_settings(), path=target)
            assert (target.stat().st_mode & 0o777) == 0o600
            assert yaml.safe_load(target.read_text())["rate_limit_per_minute"] == 10

    @pytest.mark.asyncio
    async def test_hot_reload_and_settings_api_endpoints(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        eb = EventBus()
        assert eb.retry_attempts == 3
        update_settings({"event_bus_retry_attempts": 1})
        assert eb.retry_attempts == 1

        orch = SagaOrchestrator()
        update_settings({"saga_timeout_seconds": 150})
        inst = await orch.create_saga("s", [SagaStep("s1", forward=lambda: None)])
        assert inst.timeout_seconds == 150.0

        async with open_test_client() as client:
            no_perm = await seed_principal_api_key("u-noperm", role="viewer", permissions=[])
            assert (await client.get("/api/v1/settings", headers=no_perm)).status_code == 403
            assert (
                await client.patch(
                    "/api/v1/settings", json={"rate_limit_per_minute": 100}, headers=no_perm
                )
            ).status_code == 403

            admin = await seed_principal_api_key(
                "u-admin", role="admin", permissions=["admin:full"]
            )
            res_get = await client.get("/api/v1/settings", headers=admin)
            assert res_get.status_code == 200
            data = res_get.json()
            assert data["defaults"] == get_ui_setting_defaults()
            assert set(data["requires_restart"]) == {
                "app_name",
                "log_level",
                "debug",
                "panel_bind_host",
            }

            res_patch = await client.patch(
                "/api/v1/settings",
                json={"rate_limit_per_minute": -10, "log_level": "WARNING"},
                headers=admin,
            )
            assert res_patch.status_code == 200
            assert res_patch.json()["settings"]["rate_limit_per_minute"] == 10
            assert res_patch.json()["requires_restart"] == ["log_level"]

            with (
                caplog.at_level(logging.WARNING),
                patch(
                    "app.websocket.endpoint.get_metrics_batcher",
                    side_effect=RuntimeError("batcher exploded"),
                ),
            ):
                res_warn = await client.patch(
                    "/api/v1/settings",
                    json={"metrics_interval_seconds": 2.5},
                    headers=admin,
                )
                assert res_warn.status_code == 200
                assert any(
                    "Failed to update metrics batcher or scheduler interval" in r.message
                    for r in caplog.records
                )

    def test_log_file_truncates_on_start_and_preserves_on_stop(self, tmp_path: Path) -> None:
        log_file = tmp_path / "panel.log"
        rotated = tmp_path / "panel.log.1"
        log_file.write_text("stale\n", encoding="utf-8")
        rotated.write_text("stale-rot\n", encoding="utf-8")
        try:
            configure_logging(json_output=False, log_level="INFO", log_file=log_file)
            assert not rotated.exists()
            logger = logging.getLogger("onx.test.session")
            logger.info("session-one")
            for h in logging.getLogger().handlers:
                h.flush()
            content = log_file.read_text(encoding="utf-8")
            assert "stale" not in content and "session-one" in content

            root = logging.getLogger()
            for existing in list(root.handlers):
                if getattr(existing, "_onx_configured", False):
                    root.removeHandler(existing)
                    existing.close()
            assert "session-one" in log_file.read_text(encoding="utf-8")

            configure_logging(json_output=False, log_level="INFO", log_file=log_file)
            logger.info("session-two")
            for h in logging.getLogger().handlers:
                h.flush()
            restarted = log_file.read_text(encoding="utf-8")
            assert "session-one" not in restarted and "session-two" in restarted
        finally:
            configure_logging(json_output=False, log_level="INFO")

    def test_plugin_version_semver_ignores_build_metadata(self) -> None:
        v1 = PluginVersion.parse("1.2.3+build.1")
        v2 = PluginVersion.parse("1.2.3+build.2")
        v_pre = PluginVersion.parse("1.2.3-rc.1+build.1")
        assert v1 == v2 and hash(v1) == hash(v2)
        assert not (v1 < v2) and not (v1 > v2)
        assert v_pre < v1
