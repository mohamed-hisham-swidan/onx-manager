from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.core.event_bus import EventBus
from app.core.identity import IDENTITY
from app.core.persistence.db import database
from app.modules.health.domain.value_objects import EnvironmentReport
from app.modules.health.infrastructure.environment import HostEnvironmentScanner
from app.modules.server.application.commands.create_server import (
    CreateServerCommand,
    CreateServerHandler,
)
from app.modules.server.application.commands.start_server import (
    StartServerCommand,
    StartServerHandler,
)
from app.modules.server.application.commands.stop_server import StopServerCommand, StopServerHandler
from app.modules.server.application.queries.get_server_console import (
    GetServerConsoleHandler,
    GetServerConsoleQuery,
)
from app.modules.server.application.supervisor import RuntimeSupervisor
from app.modules.server.domain.aggregate import ServerStatus
from app.modules.server.infrastructure.providers import provider_factory
from app.modules.server.infrastructure.providers.docker import DockerProvider
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import ServerId
from app.modules.versioning.application.git_branch_adapter import git_branch_context

pytestmark = pytest.mark.usefixtures("init_test_db")
_POSIX_ONLY = pytest.mark.skipif(os.name != "posix", reason="Advanced mode requires native Git")


@_POSIX_ONLY
@pytest.mark.parametrize("action", ["boot", "early-exit", "stop-during-boot"])
async def test_advanced_paper_1_21_4_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    workspace = tmp_path / "servers" / "paper"
    servers_dir = workspace.parent
    provider = DockerProvider()
    container_id = "a" * 64
    epoch = "2026-01-01T00:00:00Z"
    sid = ""
    state = "absent"
    jar = b"hermetic Paper artifact"

    async def download(*_args: Any, **kwargs: Any) -> str:
        nonlocal workspace
        target = Path(kwargs["deployment"].jar_path())
        workspace = target.parent
        target.write_bytes(jar)
        return str(target)

    async def docker(*args: str, **_kwargs: Any) -> tuple[int, str]:
        nonlocal state
        if args[0] == "create":
            assert "eclipse-temurin:21-jre-jammy" in args
            assert args[-3:] == ("-jar", "/data/server.jar", "nogui")
            assert (workspace / "server.jar").read_bytes() == jar
            return 0, container_id
        if args[0] == "start":
            state = "exited" if action == "early-exit" else "running"
            return 0, ""
        if args[0] == "stop":
            assert args == ("stop", "--time", "20", container_id)
            state = "exited"
            return 0, ""
        if args[0] == "inspect" and "{{.Id}}|{{json .Config.Labels}}|{{json .State}}" in args:
            if state == "absent":
                return 1, "Error response from daemon: No such container: onx-paper"
            labels = json.dumps({f"{IDENTITY.docker_label_prefix_new}.server_id": sid})
            payload = json.dumps({
                "StartedAt": epoch, "Status": state, "Running": state == "running",
                "Paused": False, "Restarting": False, "ExitCode": int(state == "exited"),
            })
            return 0, f"{container_id}|{labels}|{payload}"
        if args[0] == "inspect" and "{{.State.StartedAt}}" in args:
            return 1, "Formatted Docker timestamp temporarily unavailable"
        if args[0] == "inspect" and "{{.State.Pid}} {{json .NetworkSettings}}" in args:
            return 0, "4242 {}"
        if args[0] == "logs":
            return 0, "Paper failed to initialize its world"
        if args[0] == "inspect":
            return 1, "No such container"
        if args[:2] == ("image", "inspect") or args[0] == "ps":
            return 0, ""
        raise AssertionError(args)

    monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(servers_dir))
    monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
    monkeypatch.setattr(provider_factory, "get", lambda _name: provider)
    monkeypatch.setattr(provider, "ping", AsyncMock(return_value=True))
    monkeypatch.setattr(provider, "_docker_command", docker)
    rcon = AsyncMock(side_effect=AssertionError("RCON is not ready"))
    monkeypatch.setattr(provider, "execute_command", rcon)
    monkeypatch.setattr(
        "app.modules.server.application.services.jar_service.download_server_jar", download,
    )
    monkeypatch.setattr(
        "app.modules.server.application.commands.start_server._port_is_listening",
        lambda _port: False,
    )
    monkeypatch.setattr(
        "app.modules.server.infrastructure.providers.docker.prepare_data_ownership", AsyncMock(),
    )
    monkeypatch.setattr(HostEnvironmentScanner, "scan", AsyncMock(return_value=EnvironmentReport(
        available_disk_mb=10000, provider_ready=True, prerequisites={"docker": True},
    )))
    monkeypatch.setattr(RuntimeSupervisor, "start_for", lambda **_kwargs: None)

    bus = EventBus()
    created = await CreateServerHandler(bus).handle(CreateServerCommand(
        name="Paper QA", server_type="paper", minecraft_version="1.21.4", provider="docker",
        mode="advanced", install_dir=str(workspace),
    ))
    assert created.success, created
    sid = created.data["server_id"]
    async with database.session_factory() as session:
        server = await SQLServerRepository(session).get(ServerId(sid))
    branch = git_branch_context(server)
    assert branch is not None
    assert branch.service.get_branch(sid, workspace, "main") is not None

    result = await StartServerHandler(bus, provider=provider).handle(
        StartServerCommand(server_id=sid)
    )
    async with database.session_factory() as session:
        current = await SQLServerRepository(session).get(ServerId(sid))
    if action == "early-exit":
        assert not result.success
        assert current.status == ServerStatus.CRASHED
        console = await GetServerConsoleHandler().handle(GetServerConsoleQuery(server_id=sid))
        assert "[ERROR]" in console.lines[0]
        assert "Paper failed to initialize its world" in console.lines
        return

    assert result.success, result
    assert current.status == ServerStatus.STARTING
    assert current.runtime.external_id == container_id
    if action == "stop-during-boot":
        stopped = await StopServerHandler(bus).handle(StopServerCommand(server_id=sid))
        assert stopped.success and stopped.data["status"] == "stopped"
        assert stopped.data["stop_confirmed"] and not stopped.data["save_confirmed"]
        assert state == "exited"
        rcon.assert_not_awaited()
