"""Unit tests for BranchRuntimeService default Docker runner log ordering."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.versioning.infrastructure.branch_runtime_service import (
    BranchRuntimeService,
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
