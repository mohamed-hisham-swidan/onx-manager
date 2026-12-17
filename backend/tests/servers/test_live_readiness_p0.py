"""P0 regression tests for Docker StartedAt readiness cutoff, lifecycle bypasses,
and live CPU/RAM metrics streaming during ``starting``.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.event_bus import EventBus
from app.core.exceptions import ConflictError
from app.core.persistence.db import database
from app.modules.monitoring.infrastructure.collector import (
    ContainerStats,
    MetricsCollector,
)
from app.modules.server.application.commands.stop_server import (
    PinnedDockerStop,
    StopServerCommand,
    StopServerHandler,
)
from app.modules.server.application.reconciliation import reconcile_servers
from app.modules.server.application.supervisor import RuntimeSupervisor
from app.modules.server.domain.aggregate import Server, ServerStatus
from app.modules.server.domain.diagnostics import RuntimeDiagnostics
from app.modules.server.domain.value_objects import (
    JavaArguments,
    MemoryAllocation,
    PortNumber,
    RuntimeInfo,
    ServerDeployment,
    ServerProperties,
    ServerType,
)
from app.modules.server.infrastructure.providers.base import (
    ServerHandle,
    ServerRuntimeStatus,
)
from app.modules.server.infrastructure.providers.docker import DockerProvider
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.server.infrastructure.signal_detection import (
    check_runtime_boot_readiness,
    matches_boot_done_regex,
)
from app.modules.shared.value_objects import MinecraftVersion, ServerId
from app.tasks.definitions import metrics_collector as mc_task


def _make_server(
    server_id: str,
    *,
    status: ServerStatus = ServerStatus.STARTING,
    external_id: str = "onx-srv-p0",
    provider: str = "docker",
    root_path: str | None = None,
    start_time: int | None = None,
) -> Server:
    srv = Server.create(
        server_id=ServerId(server_id),
        name=f"P0 Test {server_id[:6]}",
        server_type=ServerType.FORGE,
        minecraft_version=MinecraftVersion(1, 20, 1),
        memory=MemoryAllocation(min_mb=1024, max_mb=4096),
        java_args=JavaArguments(""),
        properties=ServerProperties(port=PortNumber(25565)),
        deployment=ServerDeployment(root_path=root_path or f"/tmp/{server_id}"),
        runtime=RuntimeInfo(
            status=status.value,
            provider=provider,
            host="127.0.0.1",
            port=25565,
            pid=4242,
            start_time=start_time,
            external_id=external_id,
        ),
    )
    srv._status = status
    srv.collect_events()
    return srv


@pytest.mark.asyncio
@pytest.mark.allow_real_signals
async def test_quick_restart_stale_latest_log_fresh_mtime_cannot_mark_docker_ready(
    tmp_path: Path,
) -> None:
    """Quick restart: fresh-mtime logs/latest.log from previous boot contains Done!
    while `docker logs --since <StartedAt>` only shows Forge booting -> MUST stay False.
    """
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True)
    latest_log = logs_dir / "latest.log"
    latest_log.write_text(
        '[10:00:00] [Server thread/INFO] [net.minecraft.server.dedicated.DedicatedServer/]: '
        'Done (25.073s)! For help, type "help"\n',
        encoding="utf-8",
    )
    now = datetime.now(UTC)
    os.utime(latest_log, (now.timestamp(), now.timestamp()))

    started_at_iso = (now - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S.000000Z")

    provider = DockerProvider()
    seen_commands: list[tuple[str, ...]] = []

    async def fake_docker_command(*args: str, **_kwargs: object) -> tuple[int, str]:
        seen_commands.append(args)
        if args[0] == "inspect" and any("{{.State.StartedAt}}" in a for a in args):
            return 0, f"{started_at_iso}\n"
        if args[0] == "inspect" and any("{{.Id}}|" in a for a in args):
            cid = "a" * 64
            lbl = '{"com.onx-manager.server_id":"srv-quick-restart"}'
            st = (
                '{"Status":"running","Running":true,"ExitCode":0,'
                f'"OOMKilled":false,"StartedAt":"{started_at_iso}"}}'
            )
            return 0, f"{cid}|{lbl}|{st}\n"
        if args[0] == "logs":
            assert "--since" in args, f"Expected --since in docker logs call, got {args}"
            ts = now.strftime("%Y-%m-%dT%H:%M:%S.500000000Z")
            return (
                0,
                f"{ts} [10:00:02] [main/INFO] [cp.mo.mo.Launcher/MODLAUNCHER]: "
                "Launching target 'forgeserver' with arguments []\n",
            )
        return 0, ""

    provider._docker_command = AsyncMock(side_effect=fake_docker_command)  # type: ignore[method-assign]

    handle = ServerHandle(
        provider="docker",
        server_id="srv-quick-restart",
        external_id="onx-srv-quick-restart",
        metadata={
            "server_dir": str(tmp_path),
            "start_time": int((now - timedelta(seconds=1)).timestamp()),
        },
    )

    ready = await provider.wait_ready("srv-quick-restart", handle, timeout=0.05)
    assert ready is False
    assert any(cmd[0] == "logs" and "--since" in cmd for cmd in seen_commands)


@pytest.mark.asyncio
@pytest.mark.allow_real_signals
async def test_reused_container_ignores_pre_cutoff_done_and_passes_only_after_cutoff() -> None:
    """Reused container: docker logs receives --since from StartedAt and filters out
    any pre-cutoff Done line, returning True only once a post-cutoff Done appears.
    """
    cutoff = datetime(2026, 12, 7, 10, 0, 0, tzinfo=UTC)
    started_at_iso = "2026-12-07T10:00:00.000000000Z"
    pre_done = (
        "2026-12-07T09:59:50.123456789Z [09:59:50] [Server thread/INFO]: "
        'Done (18.420s)! For help, type "help"'
    )
    post_booting = (
        "2026-12-07T10:00:02.000000000Z [10:00:02] [main/INFO]: "
        "Launching target 'forgeserver'"
    )
    post_done = (
        "2026-12-07T10:00:45.500000000Z [10:00:45] [Server thread/INFO]: "
        'Done (43.100s)! For help, type "help"'
    )

    provider = DockerProvider()
    phase = {"ready": False}
    logged_since_args: list[str] = []

    async def fake_docker_command(*args: str, **_kwargs: object) -> tuple[int, str]:
        if args[0] == "inspect" and any("{{.State.StartedAt}}" in a for a in args):
            return 0, f"{started_at_iso}\n"
        if args[0] == "inspect" and any("{{.Id}}|" in a for a in args):
            cid = "a" * 64
            lbl = '{"com.onx-manager.server_id":"srv-reused"}'
            st = (
                '{"Status":"running","Running":true,"ExitCode":0,'
                f'"OOMKilled":false,"StartedAt":"{started_at_iso}"}}'
            )
            return 0, f"{cid}|{lbl}|{st}\n"
        if args[0] == "logs":
            assert "--since" in args
            idx = args.index("--since")
            logged_since_args.append(args[idx + 1])
            if not phase["ready"]:
                # Even if Docker/mock returns a pre-cutoff Done line, filter_lines_since
                # must drop it so wait_ready stays False.
                return 0, f"{pre_done}\n{post_booting}\n"
            return 0, f"{pre_done}\n{post_booting}\n{post_done}\n"
        return 0, ""

    provider._docker_command = AsyncMock(side_effect=fake_docker_command)  # type: ignore[method-assign]
    handle = ServerHandle(
        provider="docker",
        server_id="srv-reused",
        external_id="onx-srv-reused",
        metadata={"start_time": int(cutoff.timestamp())},
    )

    assert await provider.wait_ready("srv-reused", handle, timeout=0.05) is False
    assert logged_since_args and logged_since_args[0].startswith("2026-12-07T10:00:00")

    phase["ready"] = True
    assert await provider.wait_ready("srv-reused", handle, timeout=0.5) is True


def test_listening_on_does_not_mark_minecraft_server_ready() -> None:
    """Premature `Listening on /` must not satisfy Minecraft boot readiness."""
    assert matches_boot_done_regex("12:34:56 [INFO] Listening on /0.0.0.0:25565") is False
    assert (
        matches_boot_done_regex(
            '[10:00:45] [Server thread/INFO] [net.minecraft.server.dedicated.DedicatedServer/]: '
            'Done (25.073s)! For help, type "help"'
        )
        is True
    )


@pytest.mark.asyncio
@pytest.mark.allow_real_signals
async def test_check_runtime_boot_readiness_docker_skips_disk_latest_log(
    tmp_path: Path,
) -> None:
    """Docker readiness check must ignore disk latest.log even when mtime is fresh."""
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True)
    latest_log = logs_dir / "latest.log"
    latest_log.write_text(
        '[10:00:00] [Server thread/INFO]: Done (12.0s)! For help, type "help"\n',
        encoding="utf-8",
    )
    now = datetime.now(UTC)
    os.utime(latest_log, (now.timestamp(), now.timestamp()))

    provider = DockerProvider()
    provider.get_container_started_at = AsyncMock(return_value=now - timedelta(seconds=1))  # type: ignore[method-assign]
    provider.console = AsyncMock(return_value=[f"{now.isoformat()} [main/INFO] Booting..."])  # type: ignore[method-assign]

    handle = ServerHandle(
        provider="docker",
        server_id="srv-readiness",
        external_id="onx-srv-readiness",
    )

    ready = await check_runtime_boot_readiness(
        provider=provider,
        handle=handle,
        server_dir=tmp_path,
        host="127.0.0.1",
        port=None,
        since=now - timedelta(seconds=1),
    )
    assert ready is False


@pytest.mark.asyncio
async def test_failed_stop_on_starting_server_restores_starting_not_running() -> None:
    """If stopping a server that was still STARTING fails while the container is alive,
    StopServerHandler must restore STARTING (not promote to RUNNING).
    """
    sid = "srv-stop-starting-p0"
    server = _make_server(
        sid,
        status=ServerStatus.STARTING,
        external_id=f"onx-{sid}",
        start_time=int(datetime.now(UTC).timestamp()),
    )
    async with database.session_factory() as session:
        repo = SQLServerRepository(session)
        await repo.save(server)
        await session.commit()

    fake_provider = MagicMock()
    fake_provider.provider_type = "docker"
    fake_provider.stop = AsyncMock(side_effect=RuntimeError("docker stop timed out"))
    fake_provider.status = AsyncMock(return_value=ServerRuntimeStatus.RUNNING)

    with (
        patch(
            "app.modules.server.application.commands.stop_server.provider_factory.get",
            return_value=fake_provider,
        ),
        patch.object(RuntimeSupervisor, "stop_for", new=AsyncMock()),
        patch.object(RuntimeSupervisor, "get_for", return_value=None),
        patch.object(RuntimeSupervisor, "start_for") as mock_start_sup,
    ):
        handler = StopServerHandler(EventBus())
        result = await handler.handle(StopServerCommand(server_id=sid, force=True))

    assert result.success is False
    assert result.data is not None
    assert result.data["status"] == "starting"
    mock_start_sup.assert_called_once()

    async with database.session_factory() as verify_session:
        verify_repo = SQLServerRepository(verify_session)
        reloaded = await verify_repo.get(ServerId(sid))
        assert reloaded.status == ServerStatus.STARTING


@pytest.mark.asyncio
@pytest.mark.parametrize("handle_changed", [False, True], ids=["timeout", "changed-handle"])
async def test_pinned_maintenance_stop_never_escalates_unknown(handle_changed: bool) -> None:
    sid = "srv-pinned-stop-changed" if handle_changed else "srv-pinned-stop-timeout"
    recorded_handle = f"onx-{sid}"
    server = _make_server(
        sid,
        status=ServerStatus.STARTING,
        external_id=f"{recorded_handle}-replacement" if handle_changed else recorded_handle,
    )
    async with database.session_factory() as session:
        await SQLServerRepository(session).save(server)
        await session.commit()

    pinned_stop = AsyncMock(side_effect=TimeoutError("Docker stop timed out"))
    provider = MagicMock(stop=AsyncMock(), status=AsyncMock())
    command = StopServerCommand(
        server_id=sid,
        pinned_docker_stop=PinnedDockerStop(recorded_handle, pinned_stop),
    )
    with (
        patch(
            "app.modules.server.application.commands.stop_server.provider_factory.get",
            return_value=provider,
        ),
        patch.object(RuntimeSupervisor, "stop_for", new=AsyncMock()) as stop_supervisor,
    ):
        handler = StopServerHandler(EventBus())
        if handle_changed:
            with pytest.raises(ConflictError, match="runtime handle changed"):
                await handler.handle(command)
            pinned_stop.assert_not_awaited()
            stop_supervisor.assert_not_awaited()
        else:
            with pytest.raises(TimeoutError, match="Docker stop timed out"):
                await handler.handle(command)
            pinned_stop.assert_awaited_once()

    provider.stop.assert_not_awaited()
    provider.status.assert_not_awaited()
    async with database.session_factory() as session:
        reloaded = await SQLServerRepository(session).get(ServerId(sid))
        assert reloaded.status == (
            ServerStatus.STARTING if handle_changed else ServerStatus.STOPPING
        )


@pytest.mark.asyncio
async def test_reconciliation_crashed_live_container_not_ready_recovers_to_starting() -> None:
    """Recovering a live container from CRASHED must check readiness; if still booting,
    keep it in STARTING and attach RuntimeSupervisor instead of promoting to RUNNING.
    """
    sid = "srv-crashed-recover-p0"
    server = _make_server(
        sid,
        status=ServerStatus.CRASHED,
        external_id=f"onx-{sid}",
        start_time=int(datetime.now(UTC).timestamp()),
    )
    async with database.session_factory() as session:
        repo = SQLServerRepository(session)
        await repo.save(server)
        await session.commit()

    fake_provider = MagicMock()
    fake_provider.provider_type = "docker"
    fake_provider.status = AsyncMock(return_value=ServerRuntimeStatus.RUNNING)

    with (
        patch(
            "app.modules.server.application.reconciliation.provider_factory.get",
            return_value=fake_provider,
        ),
        patch(
            "app.modules.server.infrastructure.signal_detection.check_runtime_boot_readiness",
            new=AsyncMock(return_value=False),
        ),
        patch.object(RuntimeSupervisor, "get_for", return_value=None),
        patch.object(RuntimeSupervisor, "start_for") as mock_start_sup,
    ):
        async with database.session_factory() as session:
            repo = SQLServerRepository(session)
            results = await reconcile_servers(repo)
            await session.commit()

    matched = [r for r in results if r["server_id"] == sid]
    assert len(matched) == 1
    assert matched[0]["new_status"] == "starting"
    assert matched[0]["action"] == "recovered_starting"
    mock_start_sup.assert_called_once()

    async with database.session_factory() as verify_session:
        verify_repo = SQLServerRepository(verify_session)
        reloaded = await verify_repo.get(ServerId(sid))
        assert reloaded.status == ServerStatus.STARTING


@pytest.mark.asyncio
async def test_reconciliation_running_live_container_not_ready_demotes_to_starting() -> None:
    """A RUNNING row whose container is alive but not boot-ready must demote to
    STARTING and attach the supervisor instead of staying fake-online.
    """
    sid = "srv-running-demote-p0"
    server = _make_server(
        sid,
        status=ServerStatus.RUNNING,
        external_id=f"onx-{sid}",
        start_time=int(datetime.now(UTC).timestamp()),
    )
    async with database.session_factory() as session:
        repo = SQLServerRepository(session)
        await repo.save(server)
        await session.commit()

    fake_provider = MagicMock()
    fake_provider.provider_type = "docker"
    fake_provider.status = AsyncMock(return_value=ServerRuntimeStatus.RUNNING)
    fake_provider.wait_ready = AsyncMock(return_value=False)

    with (
        patch(
            "app.modules.server.application.reconciliation.provider_factory.get",
            return_value=fake_provider,
        ),
        patch(
            "app.modules.server.infrastructure.signal_detection.check_runtime_boot_readiness",
            new=AsyncMock(return_value=False),
        ),
        patch.object(RuntimeSupervisor, "get_for", return_value=None),
        patch.object(RuntimeSupervisor, "start_for") as mock_start_sup,
    ):
        async with database.session_factory() as session:
            repo = SQLServerRepository(session)
            results = await reconcile_servers(repo)
            await session.commit()

    matched = [r for r in results if r["server_id"] == sid]
    assert len(matched) == 1
    assert matched[0]["new_status"] == "starting"
    assert matched[0]["action"] == "demoted_starting"
    mock_start_sup.assert_called_once()

    async with database.session_factory() as verify_session:
        verify_repo = SQLServerRepository(verify_session)
        reloaded = await verify_repo.get(ServerId(sid))
        assert reloaded.status == ServerStatus.STARTING


@pytest.mark.parametrize(
    "initial", [ServerStatus.RUNNING, ServerStatus.STARTING, ServerStatus.CRASHED]
)
async def test_ready_server_watch_publishes_external_exit(initial, tmp_path: Path) -> None:
    from app.modules.health.application.event_handlers.server_crashed_handler import (
        HandleServerCrashHandler,
    )
    from app.modules.health.domain.value_objects import EvidenceBundle

    sid = "ready-watch"
    server = _make_server(sid, status=initial, start_time=100, root_path=str(tmp_path))
    async with database.session_factory() as session:
        await SQLServerRepository(session).save(server)
        await session.commit()
    bus = EventBus()
    handler = HandleServerCrashHandler(bus)
    handler._collector.collect = AsyncMock(return_value=EvidenceBundle(sid, "exit-evidence"))
    handler._recovery.trigger = AsyncMock(return_value=MagicMock(events=[]))
    classified = MagicMock(handle=AsyncMock())
    crashed = MagicMock(handle=AsyncMock())
    bus.subscribe("ServerCrashedEvent", handler)
    bus.subscribe("ServerCrashedEvent", crashed)
    bus.subscribe("CrashClassifiedEvent", classified)
    provider = MagicMock(provider_type="docker")
    provider.status = AsyncMock(
        side_effect=[ServerRuntimeStatus.RUNNING, ServerRuntimeStatus.EXITED_ERROR]
    )
    provider.verify_process = AsyncMock(return_value=False)
    provider.collect_diagnostics = AsyncMock(
        return_value=RuntimeDiagnostics(
            exit_code=143,
            last_log_lines=["process terminated"],
        )
    )
    with (
        patch(
            "app.modules.server.application.reconciliation.provider_factory.get",
            return_value=provider,
        ),
        patch(
            "app.modules.server.infrastructure.signal_detection.check_runtime_boot_readiness",
            AsyncMock(return_value=True),
        ) as ready,
        patch.object(RuntimeSupervisor, "start", new=AsyncMock()),
        patch.object(RuntimeSupervisor, "_verify_startup", new=AsyncMock()) as verify,
        patch("app.modules.server.application.supervisor.asyncio.sleep", new=AsyncMock()),
    ):
        async with database.session_factory() as session:
            result = await reconcile_servers(SQLServerRepository(session), event_bus=bus)
        assert result[0]["new_status"] == "running"
        supervisor = RuntimeSupervisor.get_for(sid)
        assert supervisor is not None
        await supervisor._run()
    ready.assert_awaited_once()
    verify.assert_not_awaited()
    crashed.handle.assert_awaited_once()
    assert crashed.handle.await_args.args[0].exit_code == 143
    classified.handle.assert_awaited_once()
    async with database.session_factory() as session:
        assert (
            await SQLServerRepository(session).get(ServerId(sid))
        ).status == ServerStatus.CRASHED


@pytest.mark.parametrize(
    "status", [ServerStatus.RUNNING, ServerStatus.STARTING, ServerStatus.STOPPING]
)
async def test_missing_stats_confirm_exit_without_metric_replay(status, tmp_path: Path) -> None:
    sid = "lost-runtime"
    server = _make_server(sid, status=status, start_time=100, root_path=str(tmp_path))
    async with database.session_factory() as session:
        await SQLServerRepository(session).save(server)
        await session.commit()
    bus = EventBus()
    listener = MagicMock(handle=AsyncMock())
    stopping = status == ServerStatus.STOPPING
    bus.subscribe("ServerStoppedEvent" if stopping else "ServerCrashedEvent", listener)
    collector = MetricsCollector(bus)
    collector._last_valid_container_stats[sid] = (100.0, ContainerStats("old", ram_used_mb=512))
    provider = MagicMock()
    provider.status = AsyncMock(
        return_value=(ServerRuntimeStatus.STOPPED if stopping else ServerRuntimeStatus.EXITED_ERROR)
    )
    provider.collect_diagnostics = AsyncMock(
        return_value=RuntimeDiagnostics(
            exit_code=0 if stopping else 137,
            oom_killed=not stopping,
            finished_at="2026-01-01T00:00:00Z",
            last_log_lines=["last message"],
        )
    )
    prometheus = MagicMock()
    with (
        patch.object(mc_task, "_collector", collector),
        patch.object(mc_task, "_prometheus", prometheus),
        patch.object(collector, "fetch_docker_stats", AsyncMock(return_value={})),
        patch(
            "app.modules.server.application.reconciliation.provider_factory.get",
            return_value=provider,
        ),
        patch(
            "app.modules.monitoring.infrastructure.collector.SQLMetricRepository.record"
        ) as record,
    ):
        await mc_task.run_metrics_collection_task({})
    listener.handle.assert_awaited_once()
    if not stopping:
        event = listener.handle.await_args.args[0]
        assert event.exit_code == 137 and event.oom_killed
        assert event.last_log_lines == ["last message"]
        assert event.finished_at == "2026-01-01T00:00:00Z"
    assert sid not in collector._last_valid_container_stats
    record.assert_not_called()
    prometheus.update_cpu.assert_not_called()
    prometheus.update_ram.assert_not_called()
    async with database.session_factory() as session:
        saved = await SQLServerRepository(session).get(ServerId(sid))
        assert saved.status == (ServerStatus.STOPPED if stopping else ServerStatus.CRASHED)


async def test_dead_branch_missing_from_stats_publishes_exit() -> None:
    from app.modules.versioning.infrastructure import branch_runtime_service as service
    from app.modules.versioning.infrastructure.models import (
        ServerBranchModel,
        ServerCommitModel,
        ServerRuntimeModel,
    )
    from tests.helpers import seed_server

    await seed_server("branch-host", "Branch host", None)
    runtime = ServerRuntimeModel(
        id="lost",
        server_id="branch-host",
        branch_name="dev",
        status="running",
        container_id="gone",
        commit_id="a" * 40,
    )
    async with database.session_factory() as session:
        session.add(
            ServerCommitModel(
                id="a" * 40, server_id="branch-host", message="base", manifest_json={}
            )
        )
        session.add(
            ServerBranchModel(
                id="dev",
                server_id="branch-host",
                name="dev",
                active_runtime_id="lost",
                runtime_status="running",
            )
        )
        await session.flush()
        session.add(runtime)
        await session.commit()
    bus = EventBus()
    listener = MagicMock(handle=AsyncMock())
    bus.subscribe("BranchRuntimeStoppedEvent", listener)
    collector = MetricsCollector(bus)
    finished_at = runtime.started_at + timedelta(seconds=5)
    timestamp = finished_at.isoformat().replace("+00:00", "Z")
    runner = AsyncMock(side_effect=[(0, f"false|137|true|exited|{timestamp}"), (0, "end")])
    with (
        patch.object(collector, "fetch_docker_stats", AsyncMock(return_value={})),
        patch.object(service, "_default_reconcile_docker_runner", runner),
        patch.object(service, "_teardown_branch_exposure_best_effort", AsyncMock()),
    ):
        await collector.collect_all(branches=[runtime])
        await collector.collect_all(branches=[runtime])
    listener.handle.assert_awaited_once()
    event = listener.handle.await_args.args[0]
    assert event.branch_name == "dev" and event.exit_code == 137 and event.oom_killed
    assert event.last_log_lines == ["end"]
    assert runner.await_count == 2
    async with database.session_factory() as session:
        row = await session.get(ServerRuntimeModel, "lost")
        assert row.status == "crashed" and row.stopped_at.replace(tzinfo=UTC) == finished_at
        assert (await session.get(ServerBranchModel, "dev")).runtime_status == "crashed"


@pytest.mark.asyncio
async def test_stop_server_does_not_race_with_metrics_collector_or_console_exit_check(
    tmp_path: Path,
) -> None:
    from app.modules.server.application.lifecycle_lock import get_lifecycle_lease_manager
    from app.modules.server.infrastructure.console_stream import ConsoleStreamManager

    sid = "stop-race-docker"
    server = _make_server(
        sid,
        status=ServerStatus.RUNNING,
        external_id="cid-stop-race",
        start_time=100,
        root_path=str(tmp_path),
    )
    async with database.session_factory() as session:
        await SQLServerRepository(session).save(server)
        await session.commit()

    bus = EventBus()
    crashed_listener = MagicMock(handle=AsyncMock())
    stopped_listener = MagicMock(handle=AsyncMock())
    bus.subscribe("ServerCrashedEvent", crashed_listener)
    bus.subscribe("ServerStoppedEvent", stopped_listener)

    collector = MetricsCollector(bus)
    stream_manager = ConsoleStreamManager(AsyncMock(), event_bus=bus)
    console_saw_exit: list[bool] = []

    provider = MagicMock(provider_type="docker")
    provider.status = AsyncMock(return_value=ServerRuntimeStatus.EXITED_ERROR)
    provider.collect_diagnostics = AsyncMock(
        return_value=RuntimeDiagnostics(exit_code=137, last_log_lines=["killed"])
    )

    async def _stop_with_concurrent_observers(_handle: object, force: bool = False) -> bool:
        assert force is True
        # Simulate both MetricsCollector and ConsoleStreamManager observing the
        # just-killed container while StopServerHandler holds the lifecycle lease.
        await mc_task.run_metrics_collection_task({})
        exited = await stream_manager._container_exited(f"server:{sid}:console", "cid-stop-race")
        console_saw_exit.append(exited)
        return False

    provider.stop = AsyncMock(side_effect=_stop_with_concurrent_observers)

    with (
        patch.object(mc_task, "_collector", collector),
        patch.object(collector, "fetch_docker_stats", AsyncMock(return_value={})),
        patch(
            "app.modules.server.application.commands.stop_server.provider_factory.get",
            return_value=provider,
        ),
        patch(
            "app.modules.server.application.reconciliation.provider_factory.get",
            return_value=provider,
        ),
        patch(
            "app.modules.server.infrastructure.providers.provider_factory.get",
            return_value=provider,
        ),
    ):
        result = await StopServerHandler(bus).handle(
            StopServerCommand(server_id=sid, force=True, reason="user_force_stop")
        )

    assert result.success is True
    assert result.data is not None and result.data["stop_confirmed"] is True
    assert console_saw_exit == [True]
    crashed_listener.handle.assert_not_awaited()
    stopped_listener.handle.assert_awaited_once()
    assert not await get_lifecycle_lease_manager().has_active_lease(sid)
    async with database.session_factory() as session:
        saved = await SQLServerRepository(session).get(ServerId(sid))
        assert saved.status == ServerStatus.STOPPED


@pytest.mark.asyncio
async def test_docker_cli_absent_does_not_crash_exit_check_or_runtime_reconciliation(
    tmp_path: Path,
) -> None:
    from app.modules.server.application.reconciliation import check_container_exit
    from app.modules.server.application.runtime_reconciliation import reconcile_server_runtime

    sid = "no-docker-cli"
    server = _make_server(
        sid,
        status=ServerStatus.RUNNING,
        external_id="cid-no-docker",
        start_time=100,
        root_path=str(tmp_path),
    )
    async with database.session_factory() as session:
        await SQLServerRepository(session).save(server)
        await session.commit()

    bus = EventBus()
    provider = MagicMock(provider_type="docker")
    provider.verify_process = AsyncMock(side_effect=FileNotFoundError("docker"))
    provider.status = AsyncMock(side_effect=FileNotFoundError("docker"))

    with (
        patch(
            "app.modules.server.application.reconciliation.provider_factory.get",
            return_value=provider,
        ),
        patch(
            "app.modules.server.application.runtime_reconciliation.provider_factory.get",
            return_value=provider,
        ),
    ):
        assert await check_container_exit(server, bus) is False
        async with database.session_factory() as session:
            repo = SQLServerRepository(session)
            outcome = await reconcile_server_runtime(server, repo, bus)
            assert outcome.repaired is False
            saved = await repo.get(ServerId(sid))
            assert saved.status == ServerStatus.RUNNING


@pytest.mark.asyncio
async def test_reconciliation_running_boot_ready_stays_confirmed() -> None:
    sid = "srv-running-ready-p0"
    server = _make_server(
        sid,
        status=ServerStatus.RUNNING,
        external_id=f"onx-{sid}",
        start_time=int(datetime.now(UTC).timestamp()),
    )
    async with database.session_factory() as session:
        repo = SQLServerRepository(session)
        await repo.save(server)
        await session.commit()

    fake_provider = MagicMock()
    fake_provider.provider_type = "docker"
    fake_provider.status = AsyncMock(return_value=ServerRuntimeStatus.RUNNING)
    fake_provider.wait_ready = AsyncMock(return_value=True)

    with (
        patch(
            "app.modules.server.application.reconciliation.provider_factory.get",
            return_value=fake_provider,
        ),
        patch(
            "app.modules.server.infrastructure.signal_detection.check_runtime_boot_readiness",
            new=AsyncMock(return_value=True),
        ),
        patch.object(RuntimeSupervisor, "get_for", return_value=None),
        patch.object(RuntimeSupervisor, "start_for") as mock_start_sup,
    ):
        async with database.session_factory() as session:
            repo = SQLServerRepository(session)
            results = await reconcile_servers(repo)
            await session.commit()

    matched = [r for r in results if r["server_id"] == sid]
    assert len(matched) == 1
    assert matched[0]["new_status"] == "running"
    assert matched[0]["action"] == "confirmed"
    mock_start_sup.assert_called_once()
    assert mock_start_sup.call_args.kwargs["watch_running"] is True
    assert mock_start_sup.call_args.kwargs["server"].status == ServerStatus.RUNNING


@pytest.mark.asyncio
async def test_supervisor_reattach_running_not_ready_demotes_to_starting() -> None:
    """Reattaching a supervisor to a RUNNING row must re-verify readiness; a
    live-but-not-ready process is demoted instead of staying fake-online.
    """
    RuntimeSupervisor._instances.clear()
    sid = "srv-reattach-p0"
    srv = _make_server(
        sid,
        status=ServerStatus.STARTING,
        external_id=f"onx-{sid}",
        start_time=int(datetime.now(UTC).timestamp()),
    )
    srv.mark_running(
        pid=4242,
        port=25565,
        host="127.0.0.1",
        external_id=f"onx-{sid}",
        start_time=int(datetime.now(UTC).timestamp()),
    )
    prov = MagicMock()
    prov.provider_type = "docker"
    prov.wait_ready = AsyncMock(return_value=False)
    prov.verify_process = AsyncMock(return_value=True)
    prov.status = AsyncMock(return_value=ServerRuntimeStatus.RUNNING)
    prov.get_address = AsyncMock(return_value="127.0.0.1")
    prov.collect_diagnostics = AsyncMock(return_value=MagicMock(failure_code=None))

    saved: list[Server] = []

    async def _save(server_obj: Server) -> None:
        saved.append(server_obj)

    now = [1000.0]

    async def _fake_sleep(_dur: float) -> None:
        now[0] += 10.0

    with (
        patch("time.monotonic", side_effect=lambda: now[0]),
        patch(
            "app.modules.server.application.supervisor.asyncio.sleep",
            side_effect=_fake_sleep,
        ),
    ):
        sup = RuntimeSupervisor(
            server=srv,
            provider=prov,
            handle=ServerHandle(
                provider="docker", server_id=sid, external_id=f"onx-{sid}", metadata={}
            ),
            repo_get=AsyncMock(return_value=srv),
            repo_save=_save,
            health_interval=0.05,
            startup_timeout=0.01,
        )
        await sup._verify_startup()

    assert sup._startup_verified is False
    assert srv.status == ServerStatus.STARTING
    assert saved and saved[0].status == ServerStatus.STARTING
    RuntimeSupervisor._instances.clear()


@pytest.mark.asyncio
async def test_supervisor_reattach_running_ready_keeps_fast_path() -> None:
    RuntimeSupervisor._instances.clear()
    sid = "srv-reattach-ready-p0"
    srv = _make_server(
        sid,
        status=ServerStatus.STARTING,
        external_id=f"onx-{sid}",
        start_time=int(datetime.now(UTC).timestamp()),
    )
    srv.mark_running(
        pid=4242,
        port=25565,
        host="127.0.0.1",
        external_id=f"onx-{sid}",
        start_time=int(datetime.now(UTC).timestamp()),
    )
    prov = MagicMock()
    prov.provider_type = "docker"
    prov.wait_ready = AsyncMock(return_value=True)
    prov.verify_process = AsyncMock(return_value=True)
    prov.status = AsyncMock(return_value=ServerRuntimeStatus.RUNNING)
    prov.get_address = AsyncMock(return_value="127.0.0.1")

    sup = RuntimeSupervisor(
        server=srv,
        provider=prov,
        handle=ServerHandle(
            provider="docker", server_id=sid, external_id=f"onx-{sid}", metadata={}
        ),
        repo_get=AsyncMock(return_value=srv),
        repo_save=AsyncMock(),
        health_interval=0.05,
        startup_timeout=0.01,
    )
    await sup._verify_startup()

    assert sup._startup_verified is True
    assert srv.status == ServerStatus.RUNNING
    RuntimeSupervisor._instances.clear()


@pytest.mark.asyncio
async def test_metrics_collector_streams_cpu_ram_for_starting_server_without_rcon(
    tmp_path: Path,
) -> None:
    """Metrics collector includes STARTING servers with a live external_id, collects
    container CPU/RAM, and skips RCON/TPS queries until status == 'running'.
    """
    sid = "srv-starting-metrics-p0"
    props_file = tmp_path / "server.properties"
    props_file.write_text(
        "enable-rcon=true\nrcon.port=25575\nrcon.password=secret\n",
        encoding="utf-8",
    )
    server = _make_server(
        sid,
        status=ServerStatus.STARTING,
        external_id=f"onx-{sid}",
        root_path=str(tmp_path),
    )
    async with database.session_factory() as session:
        repo = SQLServerRepository(session)
        await repo.save(server)
        await session.commit()

    collector = MetricsCollector(event_bus=EventBus())
    mc_task.init_collector(collector)

    fake_stats = {
        f"onx-{sid}": ContainerStats(
            name=f"onx-{sid}",
            cpu_percent=62.5,
            ram_used_mb=1536.0,
        )
    }

    with (
        patch.object(collector, "fetch_docker_stats", new=AsyncMock(return_value=fake_stats)),
        patch(
            "app.modules.monitoring.infrastructure.collector._collect_rcon_metrics",
            new=AsyncMock(return_value=(20.0, 3)),
        ) as mock_rcon,
    ):
        summary = await mc_task.run_metrics_collection_task({})

    assert summary["server_count"] >= 1
    assert sid in summary["results"]
    assert summary["results"][sid]["cpu"] == pytest.approx(62.5)
    assert summary["results"][sid]["ram_mb"] == pytest.approx(1536.0)
    assert summary["results"][sid]["tps"] is None
    assert summary["results"][sid]["players"] == 0
    mock_rcon.assert_not_awaited()
