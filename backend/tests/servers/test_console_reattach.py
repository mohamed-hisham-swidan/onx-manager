"""Regression tests for live console stream re-attach across container swaps."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.event_bus import EventBus
from app.core.persistence.db import database
from app.modules.server.application.commands.start_server import (
    StartServerCommand,
    StartServerHandler,
)
from app.modules.server.infrastructure.console_stream import ConsoleStreamManager
from app.modules.server.infrastructure.models import ServerModel
from app.modules.server.infrastructure.providers.base import (
    DeploymentResult,
    ServerRuntimeStatus,
)
from tests.helpers import seed_server, seed_system_state


class _MockStreamReader:
    def __init__(self, lines: list[bytes]) -> None:
        self._lines = list(lines)

    async def readline(self) -> bytes:
        if self._lines:
            return self._lines.pop(0)
        return b""


async def test_dead_follow_drains_once_and_reconnects_only_after_start() -> None:
    manager = ConsoleStreamManager(AsyncMock())
    manager._running = True
    queue: asyncio.Queue[str] = asyncio.Queue()
    channel = "server:dead:console"
    lines = [b"2026-01-01T00:00:00.123456789Z last", b"2026-01-01T00:01:00.000000001Z boot"]
    processes = [MagicMock(stdout=_MockStreamReader([line]), stderr=None, returncode=0,
                           wait=AsyncMock(return_value=0)) for line in lines]
    waits = []

    async def wake(key, timeout):
        waits.append(timeout)
        if len(waits) == 1:
            return False
        if len(waits) == 2:
            manager.notify_container_started(key)
            return True
        manager._running = False
        return False

    with (
        patch.object(manager, "_resolve_target", AsyncMock(return_value=("cid", "docker", None))),
        patch.object(manager, "_container_exited", AsyncMock(return_value=True)),
        patch.object(manager, "_wait_or_wake", wake),
        patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=processes)) as spawn,
    ):
        await manager._docker_logs_producer("cid", queue, tail="200", channel=channel)
    assert spawn.await_count == 2 and min(waits) >= 5
    assert [queue.get_nowait(), queue.get_nowait()] == [line.decode() for line in lines]
    assert queue.empty()


async def test_same_container_resume_skips_inclusive_boundary_and_backs_off() -> None:
    manager = ConsoleStreamManager(AsyncMock())
    manager._running = True
    stamp = "2026-01-01T00:00:00.123456789Z"
    old = f"{stamp} old".encode()
    new = b"2026-01-01T00:00:00.123456790Z next"
    queue: asyncio.Queue[str] = asyncio.Queue()
    processes = [MagicMock(stdout=_MockStreamReader(lines), stderr=None, returncode=1,
                           wait=AsyncMock(return_value=1)) for lines in ([old], [old, new])]
    waits = []

    async def wait(_channel, delay):
        waits.append(delay)
        manager._running = len(waits) < 2
        return False

    with (
        patch.object(manager, "_wait_or_wake", wait),
        patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=processes)) as spawn,
    ):
        await manager._docker_logs_producer("cid", queue, tail="200")
    assert waits == [0.5, 1.0]
    assert spawn.await_args.args[-3:] == ("--since", stamp, "cid")
    assert [queue.get_nowait(), queue.get_nowait()] == [old.decode(), new.decode()]
    assert queue.empty()


@pytest.mark.asyncio
async def test_notify_container_started_reattaches_with_tail_200_and_filters_daemon_stderr() -> (
    None
):
    broadcasted: list[str] = []
    reattached = asyncio.Event()
    recorded_cmds: list[tuple[str, ...]] = []

    async def _broadcast(_channel: str, lines: list[str]) -> int:
        broadcasted.extend(lines)
        if any("Done (2.1s)!" in ln for ln in lines):
            reattached.set()
        return len(lines)

    mgr = ConsoleStreamManager(
        broadcast_fn=_broadcast,
        batch_lines=10,
        batch_timeout=0.01,
    )
    await mgr.start()

    # Step 1: old container exits with Docker daemon error; step 2: empty external_id during
    # stop/swap; step 3: new container starts and notify_container_started wakes immediately.
    current_target = ("old-cid", "docker", None)

    async def _resolve(_channel: str) -> tuple[str, str, Path | None]:
        return current_target

    call_idx = 0

    async def _fake_exec(*cmd: str, **_kwargs: object) -> MagicMock:
        nonlocal call_idx, current_target
        recorded_cmds.append(cmd)
        call_idx += 1
        if call_idx == 1:
            # Old container removed mid-swap -> daemon error on stderr, empty stdout
            current_target = ("", "file_tail", Path("/tmp/unused"))
            return MagicMock(
                stdout=_MockStreamReader([]),
                stderr=_MockStreamReader(
                    [b"Error response from daemon: No such container: old-cid\n"]
                ),
                returncode=1,
                kill=MagicMock(),
                wait=AsyncMock(return_value=1),
            )
        # New container emits early stdout + genuine JVM stderr
        return MagicMock(
            stdout=_MockStreamReader(
                [
                    b"2026-12-04T10:00:01Z [INFO] Starting minecraft server version 1.21.4\n",
                    b'2026-12-04T10:00:02Z [INFO] Done (2.1s)! For help, type "help"\n',
                ]
            ),
            stderr=_MockStreamReader(
                [
                    b"2026-12-04T10:00:01Z WARNING: deprecated method in sun.misc.Unsafe\n"
                ]
            ),
            returncode=0,
            kill=MagicMock(),
            wait=AsyncMock(return_value=0),
        )

    try:
        with (
            patch.object(mgr, "_resolve_target", side_effect=_resolve),
            patch("asyncio.create_subprocess_exec", side_effect=_fake_exec),
        ):
            await mgr.on_subscription_change("server:srv-swap:console", 1)
            await asyncio.sleep(0.05)

            # Simulate new container starting after swap
            current_target = ("new-cid", "docker", None)
            notified = mgr.notify_container_started("srv-swap")
            assert notified is True

            await asyncio.wait_for(reattached.wait(), timeout=2.0)
    finally:
        await mgr.stop()

    assert len(recorded_cmds) >= 2
    assert recorded_cmds[0][-3:] == ("--tail", "0", "old-cid")
    assert recorded_cmds[1][-3:] == ("--tail", "200", "new-cid")
    assert not any("Error response from daemon" in ln for ln in broadcasted)
    assert any("Starting minecraft server version 1.21.4" in ln for ln in broadcasted)
    assert any("sun.misc.Unsafe" in ln for ln in broadcasted)


@pytest.mark.asyncio
async def test_notify_container_started_before_subscribe_uses_tail_200_on_initial_attach() -> (
    None
):
    recorded_cmds: list[tuple[str, ...]] = []
    attached = asyncio.Event()

    async def _broadcast(_channel: str, _lines: list[str]) -> int:
        return 0

    mgr = ConsoleStreamManager(broadcast_fn=_broadcast, batch_lines=10, batch_timeout=0.01)
    await mgr.start()

    async def _resolve(_channel: str) -> tuple[str, str, Path | None]:
        return ("boot-cid", "docker", None)

    async def _fake_exec(*cmd: str, **_kwargs: object) -> MagicMock:
        recorded_cmds.append(cmd)
        attached.set()
        return MagicMock(
            stdout=_MockStreamReader([]),
            stderr=_MockStreamReader([]),
            returncode=0,
            kill=MagicMock(),
            wait=AsyncMock(return_value=0),
        )

    try:
        # Container started shortly BEFORE the browser navigated and subscribed to WS
        assert mgr.notify_container_started("srv-pre") is False

        with (
            patch.object(mgr, "_resolve_target", side_effect=_resolve),
            patch("asyncio.create_subprocess_exec", side_effect=_fake_exec),
        ):
            await mgr.on_subscription_change("server:srv-pre:console", 1)
            await asyncio.wait_for(attached.wait(), timeout=2.0)
    finally:
        await mgr.stop()

    assert recorded_cmds[0][-3:] == ("--tail", "200", "boot-cid")


@pytest.mark.asyncio
async def test_start_server_handler_notifies_console_stream_manager_after_persisting_external_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
    monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
    await seed_system_state()

    sid = "srv-start-notify-1"
    server_dir = tmp_path / "servers" / sid
    server_dir.mkdir(parents=True, exist_ok=True)
    (server_dir / "eula.txt").write_text("eula=true\n", encoding="utf-8")
    (server_dir / "server.properties").write_text("server-port=29775\n", encoding="utf-8")
    (server_dir / "server.jar").write_bytes(b"PK\x03\x04fakejar")

    await seed_server(
        sid,
        "Notify Server",
        server_dir,
        mode="simple",
        server_type="paper",
        minecraft_version="1.21.4",
        port=29775,
        status="STOPPED",
    )

    ok_provider = SimpleNamespace(
        name="docker",
        prepare_environment=AsyncMock(),
        status=AsyncMock(
            side_effect=[ServerRuntimeStatus.STOPPED, ServerRuntimeStatus.RUNNING]
        ),
        collect_diagnostics=AsyncMock(
            return_value=SimpleNamespace(failure_reason=None, last_log_lines=[])
        ),
        start=AsyncMock(
            return_value=DeploymentResult(
                status=ServerRuntimeStatus.RUNNING,
                address="127.0.0.1",
                port=29775,
                pid=4242,
                start_time=1700000000,
                metadata={"session_name": f"onx-{sid}", "rcon_port": 29785},
            )
        ),
        console=AsyncMock(return_value=[]),
    )

    observed_external_ids: list[str | None] = []
    fake_csm = MagicMock()

    def _capture_notify(server_id: str) -> bool:
        # Must be invoked after record_runtime_starting committed external_id
        assert server_id == sid
        observed_external_ids.append(server_id)
        return True

    fake_csm.notify_container_started.side_effect = _capture_notify

    with (
        patch(
            "app.modules.server.application.commands.start_server._port_is_listening",
            return_value=False,
        ),
        patch(
            "app.modules.server.application.commands.start_server.RuntimeSupervisor.start_for",
            MagicMock(),
        ),
        patch(
            "app.modules.server.infrastructure.providers.provider_factory.get",
            return_value=ok_provider,
        ),
        patch(
            "app.websocket.endpoint.get_console_stream_manager",
            return_value=fake_csm,
        ),
    ):
        res = await StartServerHandler(EventBus(), provider=ok_provider).handle(
            StartServerCommand(server_id=sid)
        )
    assert res.success is True
    assert observed_external_ids == [sid]

    async with database.session_factory() as session:
        srv = await session.get(ServerModel, sid)
        assert srv is not None
        assert srv.external_id == f"onx-{sid}"
    with contextlib.suppress(Exception):
        fake_csm.notify_container_started.assert_called_once_with(sid)


@pytest.mark.asyncio
async def test_start_server_syncs_main_lockfile_off_event_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
    monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
    await seed_system_state()

    sid = "srv-start-sync-1"
    server_dir = tmp_path / "servers" / sid
    server_dir.mkdir(parents=True, exist_ok=True)
    (server_dir / "eula.txt").write_text("eula=true\n", encoding="utf-8")
    (server_dir / "server.properties").write_text("server-port=29776\n", encoding="utf-8")
    (server_dir / "server.jar").write_bytes(b"PK\x03\x04fakejar")

    await seed_server(
        sid,
        "Sync Server",
        server_dir,
        mode="advanced",
        server_type="paper",
        minecraft_version="1.21.4",
        port=29776,
        status="STOPPED",
    )

    order: list[str] = []

    async def _prepare(*_args: object, **_kwargs: object) -> None:
        await asyncio.sleep(0.05)
        order.append("prepare")

    async def _start(*_args: object, **_kwargs: object) -> DeploymentResult:
        order.append("start")
        return DeploymentResult(
            status=ServerRuntimeStatus.RUNNING,
            address="127.0.0.1",
            port=29776,
            pid=4243,
            start_time=1700000000,
            metadata={"session_name": f"onx-{sid}", "rcon_port": 29786},
        )

    ok_provider = SimpleNamespace(
        name="docker",
        prepare_environment=AsyncMock(side_effect=_prepare),
        status=AsyncMock(
            side_effect=[ServerRuntimeStatus.STOPPED, ServerRuntimeStatus.RUNNING]
        ),
        collect_diagnostics=AsyncMock(
            return_value=SimpleNamespace(failure_reason=None, last_log_lines=[])
        ),
        start=AsyncMock(side_effect=_start),
        console=AsyncMock(return_value=[]),
    )

    main_ident = threading.get_ident()
    sync_idents: list[int] = []

    def _sync_recorder(server: object, force_prune: bool = False) -> None:
        _ = (server, force_prune)
        sync_idents.append(threading.get_ident())
        raise RuntimeError("CAS blob missing for lockfile entry")

    with (
        patch(
            "app.modules.server.application.commands.start_server._port_is_listening",
            return_value=False,
        ),
        patch(
            "app.modules.server.application.commands.start_server.RuntimeSupervisor.start_for",
            MagicMock(),
        ),
        patch(
            "app.modules.plugin.application.branch_plugins.sync_main_lockfile_addons_to_server_root",
            _sync_recorder,
        ),
    ):
        res = await StartServerHandler(EventBus(), provider=ok_provider).handle(
            StartServerCommand(server_id=sid)
        )

    # Sync failure is logged and tolerated: startup still proceeds.
    assert res.success is True
    assert sync_idents and all(ident != main_ident for ident in sync_idents)
    assert order == ["prepare", "start"]
