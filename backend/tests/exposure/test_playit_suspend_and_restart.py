"""Hermetic regression tests for playit.gg sleep/resume recovery and manual agent restart."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.event_bus import EventBus
from app.core.exceptions import ConflictError
from app.core.persistence.unit_of_work import UnitOfWork
from app.modules.exposure.application.commands import (
    RestartAgentCommand,
    RestartAgentHandler,
    _panel_encryption,
)
from app.modules.exposure.domain.aggregate import HostPlayitAgent
from app.modules.exposure.domain.value_objects import AgentProcessStatus, ExposureStatus
from app.modules.exposure.infrastructure import playit_agent as playit_agent_mod
from app.modules.exposure.infrastructure.playit_agent import (
    PlayitAgentSupervisor,
    _detect_suspend_duration,
)
from app.modules.exposure.infrastructure.repository import SQLHostAgentRepository


class _FakeProc:
    def __init__(self, pid: int = 10001) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self.terminated = False

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def kill(self) -> None:
        self.terminated = True
        self.returncode = -9

    async def wait(self) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


class TestDetectSuspendDuration:
    def test_boottime_detects_suspend_gap(self) -> None:
        # 6 hours slept: boottime advanced 21630s, monotonic advanced 30s
        gap = _detect_suspend_duration(
            prev_mono=1000.0,
            now_mono=1030.0,
            prev_boot=2000.0,
            now_boot=23630.0,
            prev_wall=1_700_000_000.0,
            now_wall=1_700_021_630.0,
            expected_interval=30.0,
        )
        assert gap is not None
        assert gap == pytest.approx(21600.0)

    def test_boottime_ignores_normal_tick_and_ntp_wall_jump(self) -> None:
        # NTP jumped wall clock by +120s, but boottime and monotonic agree
        gap = _detect_suspend_duration(
            prev_mono=1000.0,
            now_mono=1030.0,
            prev_boot=2000.0,
            now_boot=2030.1,
            prev_wall=1_700_000_000.0,
            now_wall=1_700_000_150.0,
            expected_interval=30.0,
        )
        assert gap is None

    def test_fallback_without_boottime_detects_wall_or_mono_jump(self) -> None:
        wall_jump = _detect_suspend_duration(
            prev_mono=1000.0,
            now_mono=1030.0,
            prev_boot=None,
            now_boot=None,
            prev_wall=1_700_000_000.0,
            now_wall=1_700_000_100.0,
            expected_interval=30.0,
        )
        assert wall_jump is not None
        assert wall_jump == pytest.approx(70.0)

        mono_overshoot = _detect_suspend_duration(
            prev_mono=1000.0,
            now_mono=1100.0,
            prev_boot=None,
            now_boot=None,
            prev_wall=1_700_000_000.0,
            now_wall=1_700_000_100.0,
            expected_interval=30.0,
        )
        assert mono_overshoot is not None
        assert mono_overshoot == pytest.approx(70.0)

        normal = _detect_suspend_duration(
            prev_mono=1000.0,
            now_mono=1030.2,
            prev_boot=None,
            now_boot=None,
            prev_wall=1_700_000_000.0,
            now_wall=1_700_000_030.2,
            expected_interval=30.0,
        )
        assert normal is None


class TestPlayitSupervisorSuspendRecovery:
    async def test_monitor_loop_restarts_playitd_after_suspend_and_recovers(
        self, tmp_path: Path
    ) -> None:
        procs: list[_FakeProc] = []

        async def _fake_exec(*_args, **_kwargs) -> _FakeProc:
            proc = _FakeProc(pid=20000 + len(procs))
            procs.append(proc)
            return proc

        reconcile_calls = 0

        async def _on_reconcile() -> None:
            nonlocal reconcile_calls
            reconcile_calls += 1

        # Simulate: initial boot=100, tick 1 boot=100.02 (normal -> ACTIVE),
        # tick 2 boot=100.02 + 300s (system slept 5m -> restart!), tick 3 normal -> ACTIVE.
        boot_values = iter([100.0, 100.02, 400.05, 400.06, 400.08, 400.10, 400.12])
        last_boot = 400.12

        def _fake_boottime() -> float:
            nonlocal last_boot
            try:
                last_boot = next(boot_values)
            except StopIteration:
                last_boot += 0.01
            return last_boot

        sup = PlayitAgentSupervisor(
            run_dir=tmp_path / "playit",
            health_interval=0.02,
            reconcile_interval=0.0,
        )

        terminated_pids: list[int] = []

        async def _fake_terminate() -> None:
            if sup._process is not None:
                terminated_pids.append(sup._process.pid)
                sup._process.terminate()
                sup._process = None

        with (
            patch.object(playit_agent_mod, "_get_playitd_cmd", return_value=["/usr/bin/playitd"]),
            patch.object(playit_agent_mod, "_monotonic_boottime", side_effect=_fake_boottime),
            patch.object(playit_agent_mod, "_probe_unix_socket", AsyncMock(return_value=True)),
            patch.object(sup, "_terminate_process", side_effect=_fake_terminate),
            patch("asyncio.create_subprocess_exec", side_effect=_fake_exec),
        ):
            await sup.start(b"test-secret-value", on_reconcile=_on_reconcile)
            try:
                # Wait for monitor loop to see the suspend jump and spawn a second playitd
                for _ in range(50):
                    if len(procs) >= 2 and sup.status == ExposureStatus.ACTIVE:
                        break
                    await asyncio.sleep(0.02)

                assert len(procs) >= 2, "Expected playitd to be respawned after suspend/resume"
                assert procs[0].pid in terminated_pids
                assert procs[0].terminated is True
                assert sup.status == ExposureStatus.ACTIVE
                assert reconcile_calls >= 1
            finally:
                await sup.stop()


class TestRestartAgentCommand:
    async def test_restart_agent_restarts_supervisor_preserving_secret(self) -> None:
        ciphertext = _panel_encryption().encrypt(b"keep-my-secret")
        async with UnitOfWork() as uow:
            repo = SQLHostAgentRepository(uow.session)
            agent = HostPlayitAgent(id="default")
            agent.store_secret(ciphertext)
            agent.set_process_status(AgentProcessStatus.RUNNING)
            agent.set_desired_agent_running(True)
            await repo.save(agent)
            await uow.commit()

        fake_sup = MagicMock()
        fake_sup.restart = AsyncMock()
        fake_sup.status = ExposureStatus.STARTING

        with patch(
            "app.modules.exposure.application.commands.get_playit_supervisor",
            return_value=fake_sup,
        ):
            handler = RestartAgentHandler(EventBus())
            result = await handler.handle(RestartAgentCommand(actor_id="owner-1"))

        assert result.success is True
        assert result.data["claimed"] is True
        assert result.data["process_status"] == AgentProcessStatus.STARTING.value
        fake_sup.restart.assert_awaited_once()
        assert fake_sup.restart.await_args.args[0] == b"keep-my-secret"

    async def test_restart_agent_rejects_unclaimed_agent(self) -> None:
        async with UnitOfWork() as uow:
            repo = SQLHostAgentRepository(uow.session)
            agent = HostPlayitAgent(id="default")
            await repo.save(agent)
            await uow.commit()

        handler = RestartAgentHandler(EventBus())
        with pytest.raises(ConflictError, match="not claimed"):
            await handler.handle(RestartAgentCommand(actor_id="owner-1"))
