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
    mock_start_sup.assert_not_called()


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
