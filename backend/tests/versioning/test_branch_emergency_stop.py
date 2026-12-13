"""Emergency branch-runtime stop: identity pinning before destructive work.

With ``emergency=True`` the service must resolve the exact 64-hex container
ID, verify the container name still belongs to this branch runtime, stop
with ``-t 0`` by ID, and confirm ``State.Running == false`` -- all before any
cleanup. Unconfirmed identity or exit fails closed and must not fall back
to the graceful name-based stop.
"""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.core.config import AppSettings
from app.core.exceptions import InfrastructureError
from app.core.host_state import ensure_host_state_layout
from app.modules.versioning.infrastructure import branch_runtime_service as brs_mod
from app.modules.versioning.infrastructure.branch_runtime_service import (
    BranchRuntimeService,
    build_branch_container_name,
)

POSIX_ONLY = pytest.mark.skipif(os.name != "posix", reason="branch runtimes are POSIX-only")

SERVER_ID = "srv-emergency"
BRANCH = "dev"
RUNTIME_ID = "rt-emergency-1"
CONTAINER_ID = "a" * 64
CONTAINER_NAME = build_branch_container_name(SERVER_ID, BRANCH, RUNTIME_ID)


class _FakeSession:
    def __init__(self, runtime: SimpleNamespace) -> None:
        self._runtime = runtime
        self.executed: list[Any] = []
        self.committed = False

    async def get(self, _model: object, _pk: object) -> SimpleNamespace:
        return self._runtime

    async def execute(self, stmt: Any) -> Any:
        self.executed.append(stmt)
        return SimpleNamespace()

    async def commit(self) -> None:
        self.committed = True


def _runtime(container_id: object = CONTAINER_ID) -> SimpleNamespace:
    return SimpleNamespace(
        id=RUNTIME_ID,
        server_id=SERVER_ID,
        branch_name=BRANCH,
        container_id=container_id,
        commit_id="c" * 40,
        data_template_id=None,
        port_set_json=None,
        status="running",
    )


def _service(
    tmp_path: Path,
    runtime: SimpleNamespace,
    docker_runner: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[BranchRuntimeService, _FakeSession, AsyncMock]:
    layout = ensure_host_state_layout(
        AppSettings(
            host_state_dir=str(tmp_path / "host-state"),
            servers_data_dir=str(tmp_path / "servers"),
        )
    )
    session = _FakeSession(runtime)

    @asynccontextmanager
    async def _session_factory():  # type: ignore[no-untyped-def]
        yield session

    teardown = AsyncMock()
    monkeypatch.setattr(brs_mod, "_teardown_branch_exposure_best_effort", teardown)
    service = BranchRuntimeService(
        layout,
        session_factory=_session_factory,
        docker_runner=docker_runner,
    )
    return service, session, teardown


def _recording_runner(calls: list[list[str]], behavior: dict[str, tuple[int, str]]) -> Any:
    async def _run(args: list[str]) -> tuple[int, str]:
        calls.append(list(args))
        key = " ".join(args)
        for marker, response in behavior.items():
            if marker in key:
                return response
        return (0, "")

    return _run


def _emergency_behavior(
    *, owner: tuple[int, str] | None = None, running: tuple[int, str] | None = None
) -> dict[str, tuple[int, str]]:
    return {
        "{{.Name}}": owner or (0, f"/{CONTAINER_NAME}\n"),
        "{{.State.Running}}": running or (0, "false\n"),
        "stop -t 0": (0, ""),
    }


@POSIX_ONLY
@pytest.mark.asyncio
async def test_emergency_stop_pins_container_id_and_confirms_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    inspected_json = json.dumps([{"State": {"ExitCode": 0, "OOMKilled": False}}])
    behavior = _emergency_behavior()
    behavior[f"inspect {CONTAINER_ID}"] = (0, inspected_json)
    runner = _recording_runner(calls, behavior)
    runtime = _runtime()
    service, session, teardown = _service(tmp_path, runtime, runner, monkeypatch)

    result = await service.stop_branch_runtime(
        SERVER_ID, tmp_path, BRANCH, runtime_id=RUNTIME_ID, emergency=True
    )

    assert result.runtime_id == RUNTIME_ID
    assert result.exit_code == 0
    # Exact identity sequence first: name check, force stop by ID, exit check.
    assert calls[0] == ["inspect", "-f", "{{.Name}}", CONTAINER_ID]
    assert calls[1] == ["stop", "-t", "0", CONTAINER_ID]
    assert calls[2] == ["inspect", "-f", "{{.State.Running}}", CONTAINER_ID]
    # No graceful name-based stop anywhere in the call list.
    assert ["stop", "-t", "30", CONTAINER_NAME] not in calls
    assert all(CONTAINER_NAME not in call for call in calls if "stop" in call)
    # Cleanup only after confirmed exit; runtime row marked stopped.
    teardown.assert_awaited_once_with(SERVER_ID, BRANCH)
    assert runtime.status == "stopped"
    assert session.committed is True


@POSIX_ONLY
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "container_id",
    [None, "", "abc", "a" * 63, "a" * 65, "g" * 64, "A" * 64],
    ids=["none", "empty", "short", "63hex", "65hex", "nonhex", "upperhex"],
)
async def test_emergency_stop_rejects_unconfirmed_container_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, container_id: object
) -> None:
    calls: list[list[str]] = []
    runner = _recording_runner(calls, _emergency_behavior())
    runtime = _runtime(container_id)
    service, _session, teardown = _service(tmp_path, runtime, runner, monkeypatch)

    with pytest.raises(InfrastructureError, match="Branch runtime identity is not confirmed"):
        await service.stop_branch_runtime(
            SERVER_ID, tmp_path, BRANCH, runtime_id=RUNTIME_ID, emergency=True
        )

    assert calls == []
    teardown.assert_not_awaited()
    assert runtime.status == "running"


@POSIX_ONLY
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "owner",
    [(0, "/onx-other-runtime\n"), (0, "onx-no-slash\n"), (1, f"/{CONTAINER_NAME}")],
    ids=["wrong-name", "missing-slash", "inspect-rc"],
)
async def test_emergency_stop_rejects_changed_container_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owner: tuple[int, str],
) -> None:
    calls: list[list[str]] = []
    runner = _recording_runner(calls, _emergency_behavior(owner=owner))
    runtime = _runtime()
    service, _session, teardown = _service(tmp_path, runtime, runner, monkeypatch)

    with pytest.raises(InfrastructureError, match="Branch container identity changed"):
        await service.stop_branch_runtime(
            SERVER_ID, tmp_path, BRANCH, runtime_id=RUNTIME_ID, emergency=True
        )

    assert calls == [["inspect", "-f", "{{.Name}}", CONTAINER_ID]]
    teardown.assert_not_awaited()
    assert runtime.status == "running"


@POSIX_ONLY
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "running",
    [(0, "true\n"), (0, ""), (1, "false")],
    ids=["still-running", "empty-state", "inspect-rc"],
)
async def test_emergency_stop_rejects_unconfirmed_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    running: tuple[int, str],
) -> None:
    calls: list[list[str]] = []
    runner = _recording_runner(calls, _emergency_behavior(running=running))
    runtime = _runtime()
    service, _session, teardown = _service(tmp_path, runtime, runner, monkeypatch)

    with pytest.raises(InfrastructureError, match="Branch runtime exit is not confirmed"):
        await service.stop_branch_runtime(
            SERVER_ID, tmp_path, BRANCH, runtime_id=RUNTIME_ID, emergency=True
        )

    assert calls == [
        ["inspect", "-f", "{{.Name}}", CONTAINER_ID],
        ["stop", "-t", "0", CONTAINER_ID],
        ["inspect", "-f", "{{.State.Running}}", CONTAINER_ID],
    ]
    teardown.assert_not_awaited()
    assert runtime.status == "running"


@POSIX_ONLY
@pytest.mark.asyncio
async def test_graceful_stop_still_uses_name_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    inspected_json = json.dumps([{"State": {"ExitCode": 0, "OOMKilled": False}}])
    behavior = {f"inspect {CONTAINER_NAME}": (0, inspected_json)}
    runner = _recording_runner(calls, behavior)
    runtime = _runtime(container_id="not-a-pinned-id")
    service, _session, teardown = _service(tmp_path, runtime, runner, monkeypatch)

    result = await service.stop_branch_runtime(
        SERVER_ID, tmp_path, BRANCH, runtime_id=RUNTIME_ID
    )

    assert result.runtime_id == RUNTIME_ID
    assert ["stop", "-t", "30", CONTAINER_NAME] in calls
    assert all("{{.Name}}" not in call for call in calls)
    teardown.assert_awaited_once_with(SERVER_ID, BRANCH)
