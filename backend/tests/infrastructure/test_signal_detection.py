from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.server.infrastructure.signal_detection import (
    check_container_liveness,
    check_crash_reports,
    check_log_markers,
    check_pid_liveness,
    poll_boot_signals,
)


def test_check_log_markers_string() -> None:
    assert check_log_markers("Server started in 15s. Done (! For help, type help") is True
    assert check_log_markers("Loading libraries, please wait...") is False
    assert (
        check_log_markers(
            "Custom ready marker reached", markers=("Custom ready marker",)
        )
        is True
    )


def test_check_log_markers_list() -> None:
    lines = [
        "[00:00:01 INFO] Starting minecraft server version 1.21.1",
        "[00:00:05 INFO] Preparing level world",
        "[00:00:10 INFO] Done (10.234s)! For help, type help",
    ]
    assert check_log_markers(lines) is True

    lines_pending = [
        "[00:00:01 INFO] Starting minecraft server version 1.21.1",
        "[00:00:05 INFO] Preparing spawn area: 54%",
    ]
    assert check_log_markers(lines_pending) is False


def test_check_crash_reports_empty_and_missing(tmp_path: Path) -> None:
    has_crashed, reason, blamed = check_crash_reports(tmp_path / "nonexistent")
    assert has_crashed is False
    assert reason is None
    assert blamed is None

    empty_dir = tmp_path / "crash-reports"
    empty_dir.mkdir()
    has_crashed, reason, blamed = check_crash_reports(empty_dir)
    assert has_crashed is False


def test_check_crash_reports_with_report(tmp_path: Path) -> None:
    crash_dir = tmp_path / "crash-reports"
    crash_dir.mkdir()
    crash_file = crash_dir / "crash-2026-09-23_12.00.00-server.txt"
    crash_file.write_text(
        "---- Minecraft Crash Report ----\n"
        "// Don't do that.\n"
        "Time: 2026-09-23 12:00:00\n"
        "Description: Exception in server tick loop\n"
        "Suspected Mod: testmod\n"
        "java.lang.NullPointerException: Mod initialization failed\n"
        "\tat com.example.testmod.init(testmod.java:42)\n",
        encoding="utf-8",
    )

    has_crashed, reason, blamed = check_crash_reports(crash_dir)
    assert has_crashed is True
    assert reason is not None
    assert "Server crashed during boot" in reason


def test_check_crash_reports_ignores_reports_before_since(tmp_path: Path) -> None:
    crash_dir = tmp_path / "crash-reports"
    crash_dir.mkdir()
    crash_file = crash_dir / "crash-2026-09-23_12.00.00-server.txt"
    crash_file.write_text(
        "---- Minecraft Crash Report ----\n"
        "Description: Exception in server tick loop\n",
        encoding="utf-8",
    )
    old = datetime.now(UTC) - timedelta(hours=1)
    os.utime(crash_file, (old.timestamp(), old.timestamp()))

    assert check_crash_reports(crash_dir, since=datetime.now(UTC))[0] is False
    assert (
        check_crash_reports(crash_dir, since=old - timedelta(seconds=1))[0]
        is True
    )


@pytest.mark.asyncio
async def test_check_container_liveness() -> None:
    with patch("subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout="true\n")
        assert await check_container_liveness("test-container") is True

        mock_run.return_value = MagicMock(returncode=0, stdout="false\n")
        assert await check_container_liveness("test-container") is False

        mock_run.return_value = MagicMock(returncode=1, stdout="")
        assert await check_container_liveness("test-container") is False

    assert await check_container_liveness("") is False


@pytest.mark.allow_real_signals
@pytest.mark.asyncio
async def test_check_pid_liveness() -> None:
    assert await check_pid_liveness(0) is False
    assert await check_pid_liveness(-1) is False

    import os

    current_pid = os.getpid()
    assert await check_pid_liveness(current_pid) is True


@pytest.mark.asyncio
async def test_poll_boot_signals_marker_success() -> None:
    call_count = 0

    async def mock_get_logs() -> list[str]:
        nonlocal call_count
        call_count += 1
        if call_count >= 2:
            return ["[INFO] Done (5.0s)!"]
        return ["[INFO] Loading worlds..."]

    result = await poll_boot_signals(
        timeout=5.0,
        poll_interval=0.01,
        get_logs=mock_get_logs,
    )

    assert result.passed is True
    assert result.failure_reason is None
    assert result.blamed_mod is None


@pytest.mark.asyncio
async def test_poll_boot_signals_ignores_stale_latest_log(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "logs" / "latest.log"
    log_path.parent.mkdir(parents=True)
    log_path.write_text("[INFO] Done (1.0s)!\n", encoding="utf-8")
    old = datetime.now(UTC) - timedelta(hours=1)
    os.utime(log_path, (old.timestamp(), old.timestamp()))

    since_calls: list[datetime] = []

    async def get_logs_since(since: datetime) -> list[str]:
        since_calls.append(since)
        return ["[INFO] Loading worlds..."]

    async def get_logs() -> list[str]:
        raise AssertionError("since-aware polling must not use stale get_logs")

    result = await poll_boot_signals(
        timeout=0.05,
        poll_interval=0.01,
        log_path=log_path,
        log_since=datetime.now(UTC),
        get_logs=get_logs,
        get_logs_since=get_logs_since,
    )

    assert result.passed is False
    assert since_calls


@pytest.mark.asyncio
async def test_poll_boot_signals_accepts_fresh_latest_log(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "logs" / "latest.log"
    log_path.parent.mkdir(parents=True)
    log_path.write_text("[INFO] Done (1.0s)!\n", encoding="utf-8")

    result = await poll_boot_signals(
        timeout=0.05,
        poll_interval=0.01,
        log_path=log_path,
        log_since=datetime.now(UTC) - timedelta(minutes=1),
    )

    assert result.passed is True


@pytest.mark.asyncio
async def test_poll_boot_signals_does_not_fall_back_to_unfiltered_logs() -> None:
    async def get_logs() -> list[str]:
        return ["[INFO] Done (1.0s)!"]

    result = await poll_boot_signals(
        timeout=0.05,
        poll_interval=0.01,
        log_since=datetime.now(UTC),
        get_logs=get_logs,
    )

    assert result.passed is False


@pytest.mark.asyncio
async def test_poll_boot_signals_liveness_failure() -> None:
    call_count = 0

    async def mock_liveness() -> bool:
        nonlocal call_count
        call_count += 1
        return call_count <= 1

    async def mock_get_logs() -> list[str]:
        return ["[INFO] Loading worlds..."]

    result = await poll_boot_signals(
        timeout=5.0,
        poll_interval=0.01,
        liveness_check=mock_liveness,
        get_logs=mock_get_logs,
    )

    assert result.passed is False
    assert result.failure_reason is not None
    assert "terminated unexpectedly" in result.failure_reason


@pytest.mark.asyncio
async def test_poll_boot_signals_crash_detected(tmp_path: Path) -> None:
    crash_dir = tmp_path / "crash-reports"
    crash_dir.mkdir()
    crash_file = crash_dir / "crash-2026-09-23_12.00.00-server.txt"
    crash_file.write_text(
        "---- Minecraft Crash Report ----\n"
        "Description: Server initialization failed\n"
        "Suspected Mod: badmod\n"
        "java.lang.RuntimeException: Crash on startup\n",
        encoding="utf-8",
    )

    result = await poll_boot_signals(
        timeout=5.0,
        poll_interval=0.01,
        crash_dir=crash_dir,
    )

    assert result.passed is False
    assert result.failure_reason is not None
    assert "Server crashed during boot" in result.failure_reason


@pytest.mark.asyncio
async def test_poll_boot_signals_timeout() -> None:
    async def mock_get_logs() -> list[str]:
        return ["[INFO] Loading spawn area..."]

    result = await poll_boot_signals(
        timeout=0.05,
        poll_interval=0.01,
        get_logs=mock_get_logs,
    )

    assert result.passed is False
    assert result.failure_reason is not None
    assert "Server did not complete boot within" in result.failure_reason


def test_mod_loading_lines_do_not_trigger_boot_done_detection() -> None:
    from app.modules.server.infrastructure.signal_detection import matches_boot_done_regex

    false_positive_candidates = [
        (
            "[07:11:05] [modloading-worker-0/INFO] [de.ke.ko.Konkrete/]: "
            "[KONKRETE] Server-side modules initialized and ready to use!"
        ),
        (
            "[07:11:38] [modloading-worker-0/INFO] [co.pi.pi.Pixelmon/]: "
            "Started the async storage scheduler."
        ),
        (
            "[07:10:01] [main/INFO] [LaunchServiceHandler/MODLAUNCHER]: "
            "Launching target 'forgeserver' with arguments [nogui]"
        ),
        "[07:11:20] [modloading-worker-0/INFO] [SomeMod/]: Done (1.2s)!",
        "[07:11:21] [Server thread/INFO]: Done (loading 42 recipes)",
        "[07:11:22] [Server thread/INFO]: [SomeMod] Done (1.2s)!",
    ]
    for line in false_positive_candidates:
        assert matches_boot_done_regex(line) is False, f"False positive on: {line}"
        assert check_log_markers(line, use_strict_done_regex=True) is False


def test_genuine_server_ready_lines_trigger_boot_done_detection() -> None:
    from app.modules.server.infrastructure.signal_detection import matches_boot_done_regex

    genuine_lines = [
        (
            "[07:13:45] [Server thread/INFO] [net.minecraft.server.dedicated.DedicatedServer/]: "
            'Done (142.345s)! For help, type "help"'
        ),
        '[12:34:56 INFO]: Done (42.123s)! For help, type "help"',
        "[12:34:56] [Server thread/INFO]: Done (42.123s)! For help, type 'help'",
        "[00:00:01 INFO]: Done (1.23s)!",
        "12:34:56 [INFO] Listening on /0.0.0.0:25577",
    ]
    for line in genuine_lines:
        assert matches_boot_done_regex(line) is True, f"Missed genuine ready line: {line}"
        assert check_log_markers(line, use_strict_done_regex=True) is True


@pytest.mark.asyncio
async def test_docker_wait_ready_ignores_modloading_false_positives(tmp_path: Path) -> None:
    from app.modules.server.infrastructure.providers.base import ServerHandle
    from app.modules.server.infrastructure.providers.docker import DockerProvider

    provider = DockerProvider()
    srv_dir = tmp_path / "srv-neoforge"
    srv_dir.mkdir()
    handle = ServerHandle(
        provider="docker",
        server_id="test-neoforge",
        external_id="onx-test-neoforge",
        metadata={"root_path": str(srv_dir)},
    )

    mod_logs = "\n".join(
        [
            (
                "[07:10:01] [main/INFO] [LaunchServiceHandler/MODLAUNCHER]: "
                "Launching target 'forgeserver' with arguments [nogui]"
            ),
            (
                "[07:11:05] [modloading-worker-0/INFO] [de.ke.ko.Konkrete/]: "
                "[KONKRETE] Server-side modules initialized and ready to use!"
            ),
            "[07:11:20] [modloading-worker-0/INFO] [SomeMod/]: Done (loading 42 recipes)",
            (
                "[07:11:38] [modloading-worker-0/INFO] [co.pi.pi.Pixelmon/]: "
                "Started the async storage scheduler."
            ),
        ]
    )

    with patch.object(provider, "_docker_command", AsyncMock()) as mock_cmd:
        async def _docker_cmd(*args: object) -> tuple[int, str]:
            if "logs" in args:
                return (0, mod_logs)
            if "inspect" in args:
                return (0, "running 0 false\n")
            return (0, "")

        mock_cmd.side_effect = _docker_cmd
        ready = await provider.wait_ready(
            server_id="test-neoforge",
            handle=handle,
            timeout=0.05,
        )
        assert ready is False
