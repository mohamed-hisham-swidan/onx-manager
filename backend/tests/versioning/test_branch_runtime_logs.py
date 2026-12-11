"""Unit tests for BranchRuntimeService Docker log ordering and onx-test-* console visibility."""

from __future__ import annotations

import asyncio
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.persistence.base import Base
from app.modules.versioning.application.queries.get_test_status import (
    GetTestStatusHandler,
    GetTestStatusQuery,
)
from app.modules.versioning.domain.entities import ServerTestRun
from app.modules.versioning.domain.value_objects import TestRunStatus
from app.modules.versioning.infrastructure.branch_runtime_service import (
    BranchRuntimeService,
    _desired_branch_jvm_lines,
    _jvm_args_digest,
)
from app.modules.versioning.infrastructure.models import ServerTestRunModel

_POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32",
    reason="Branch runtime console requires POSIX",
)


@pytest.mark.asyncio
async def test_default_docker_runner_merges_stderr_into_stdout_for_chronological_logs() -> None:
    svc = BranchRuntimeService(
        layout=MagicMock(),
        admission_scheduler=MagicMock(),
        branch_service=MagicMock(),
        clean_export_service=MagicMock(),
        class_c_service=MagicMock(),
        secret_vault=MagicMock(),
        lockfile_service=MagicMock(),
        docker_runner=None,
    )
    assert svc.docker_runner is not None

    chronological_output = (
        b"Starting org.bukkit.craftbukkit.Main\n"
        b"[13:20:15] ServerMain WARN Advanced terminal features are not available\n"
        b"[13:20:18 INFO]: [bootstrap] Loading Purpur\n"
    )
    fake_proc = MagicMock()
    fake_proc.returncode = 0
    fake_proc.communicate = AsyncMock(return_value=(chronological_output, None))

    with patch(
        "asyncio.create_subprocess_exec",
        new=AsyncMock(return_value=fake_proc),
    ) as mock_exec:
        rc, out = await svc.docker_runner(["logs", "--tail", "200", "onx-branch-test"])

    assert rc == 0
    assert out == chronological_output.decode("utf-8").strip()
    mock_exec.assert_awaited_once_with(
        "docker",
        "logs",
        "--tail",
        "200",
        "onx-branch-test",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )


def test_branch_jvm_digest_detects_edited_java_args() -> None:
    base_lines = _desired_branch_jvm_lines(
        eff_jvm_str="-XX:+UseG1GC", memory_min_mb=1024, memory_max_mb=4096, cpu_cores=2
    )
    edited_lines = _desired_branch_jvm_lines(
        eff_jvm_str="-XX:+UseZGC", memory_min_mb=1024, memory_max_mb=4096, cpu_cores=2
    )
    assert base_lines[-1] == "-XX:+UseG1GC"
    assert _jvm_args_digest("\n".join(base_lines)) != _jvm_args_digest(
        "\n".join(edited_lines)
    )
    assert _jvm_args_digest("\n".join(base_lines)) == _jvm_args_digest(
        "\n".join(base_lines) + "\n"
    )
    assert _jvm_args_digest("") == ""


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_active_test_run_surfaces_in_branch_status_and_streams_live_logs() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async with session_factory() as session:
        session.add(
            ServerTestRunModel(
                id="test-abc123",
                server_id="srv-1",
                commit_id="commit-1",
                status="RUNNING",
                branch_name="upgrade-1.21.4",
                log_output="persisted line 1\npersisted line 2",
            )
        )
        await session.commit()

    docker_calls: list[list[str]] = []

    async def fake_docker(args: list[str]) -> tuple[int, str]:
        docker_calls.append(args)
        if args[:2] == ["inspect", "-f"]:
            return (0, "true\n")
        if args[:2] == ["logs", "--tail"]:
            return (
                0,
                "[12:00:00 INFO]: Booting isolated compatibility test\n[12:00:05 INFO]: Done!",
            )
        return (1, "unexpected")

    svc = BranchRuntimeService(
        layout=MagicMock(),
        admission_scheduler=MagicMock(),
        branch_service=MagicMock(),
        clean_export_service=MagicMock(),
        class_c_service=MagicMock(),
        secret_vault=MagicMock(),
        lockfile_service=MagicMock(),
        session_factory=session_factory,
        docker_runner=fake_docker,
    )

    # Matching branch sees active_test_run + accurate provisioned status
    status = await svc.get_branch_runtime_status("srv-1", "upgrade-1.21.4")
    assert status["active_test_run"] is not None
    assert status["active_test_run"]["test_id"] == "test-abc123"
    assert status["active_test_run"]["container_name"] == "onx-test-test-abc123"
    assert status["active_test_run"]["status"] == "running"
    assert status["runtime_status"] == "running"
    assert status["container_provisioned"] is True
    assert status["container_name"] == "onx-test-test-abc123"

    # Unrelated branch does NOT inherit upgrade-1.21.4's test run
    other_status = await svc.get_branch_runtime_status("srv-1", "other-branch")
    assert other_status["active_test_run"] is None
    assert other_status["container_provisioned"] is False
    assert other_status["runtime_status"] is None

    # Live docker logs stream from onx-test-test-abc123
    logs = await svc.get_branch_console_logs("srv-1", "upgrade-1.21.4", tail=100)
    assert logs["container_name"] == "onx-test-test-abc123"
    assert logs["lines"] == [
        "[12:00:00 INFO]: Booting isolated compatibility test",
        "[12:00:05 INFO]: Done!",
    ]
    assert ["logs", "--tail", "100", "onx-test-test-abc123"] in docker_calls

    # Fallback to persisted log_output when container just exited
    async def exited_docker(_args: list[str]) -> tuple[int, str]:
        return (1, "Error: No such container: onx-test-test-abc123")

    svc.docker_runner = exited_docker
    fallback_logs = await svc.get_branch_console_logs("srv-1", "upgrade-1.21.4", tail=100)
    assert fallback_logs["lines"] == ["persisted line 1", "persisted line 2"]

    await engine.dispose()


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_active_test_run_with_dead_container_is_not_reported_running() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async with session_factory() as session:
        session.add(
            ServerTestRunModel(
                id="test-dead123",
                server_id="srv-1",
                commit_id="commit-1",
                status="RUNNING",
                branch_name="upgrade-1.21.4",
                log_output="persisted line 1",
            )
        )
        await session.commit()

    async def dead_docker(args: list[str]) -> tuple[int, str]:
        if args[:2] == ["inspect", "-f"]:
            return (0, "false\n")
        return (1, "Error: No such container")

    svc = BranchRuntimeService(
        layout=MagicMock(),
        admission_scheduler=MagicMock(),
        branch_service=MagicMock(),
        clean_export_service=MagicMock(),
        class_c_service=MagicMock(),
        secret_vault=MagicMock(),
        lockfile_service=MagicMock(),
        session_factory=session_factory,
        docker_runner=dead_docker,
    )

    status = await svc.get_branch_runtime_status("srv-1", "upgrade-1.21.4")
    assert status["active_test_run"] is not None
    assert status["container_liveness"] is False
    assert status["runtime_status"] == "stopped"
    assert status["runtime_status"] != "running"

    await engine.dispose()


@pytest.mark.asyncio
async def test_get_test_status_returns_live_container_logs_while_running() -> None:
    run = ServerTestRun(
        id="test-live-1",
        server_id="srv-1",
        commit_id="c-1",
        status=TestRunStatus.RUNNING,
        log_output=None,
        branch_name="feature-x",
    )
    repo = MagicMock()
    repo.get_test_run = AsyncMock(return_value=run)
    handler = GetTestStatusHandler(versioning_repo=repo)

    with patch(
        "app.modules.versioning.infrastructure.test_runner.read_live_test_container_logs",
        new=AsyncMock(return_value="[INFO] Live test boot output"),
    ):
        result = await handler.handle(GetTestStatusQuery(server_id="srv-1", test_id="test-live-1"))

    assert result["log_output"] == "[INFO] Live test boot output"
    assert result["branch_name"] == "feature-x"
