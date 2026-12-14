"""Runtime info diagnostics: Docker inspect parsing and handler population."""

from __future__ import annotations

import json
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.persistence.base import Base
from app.core.persistence.db import create_async_engine, database
from app.modules.server.application.queries.get_runtime_diagnostics import (
    GetServerRuntimeDiagnosticsHandler,
    GetServerRuntimeDiagnosticsQuery,
)
from app.modules.server.application.supervisor import RuntimeSupervisor
from app.modules.server.domain.aggregate import Server
from app.modules.server.domain.value_objects import (
    JavaArguments,
    MemoryAllocation,
    PortNumber,
    RuntimeInfo,
    ServerProperties,
    ServerType,
)
from app.modules.server.infrastructure.models import ServerModel
from app.modules.server.infrastructure.providers.base import (
    ServerHandle,
    ServerRuntimeStatus,
)
from app.modules.server.infrastructure.providers.docker import (
    DockerProvider,
    parse_container_runtime_inspect,
)
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import MinecraftVersion, ServerId
from app.modules.versioning.infrastructure.branch_runtime_service import (
    BranchRuntimeService,
)
from app.modules.versioning.infrastructure.models import ServerCommitModel, ServerRuntimeModel

CONTAINER_ID = "abcdef0123456789" + "0" * 48


def _inspect_payload(*, running: bool = True, pid: int = 4242) -> dict:
    return {
        "Id": CONTAINER_ID,
        "Name": "/onx-branch-srv-1-dev-rt123456",
        "RestartCount": 2,
        "Config": {
            "Image": "eclipse-temurin:21-jre-jammy",
            "Env": ["JAVA_VERSION=21.0.5+11", "PATH=/usr/bin"],
        },
        "State": {
            "Running": running,
            "Pid": pid if running else 0,
            "Status": "running" if running else "exited",
            "StartedAt": "2026-01-01T00:00:00.123456789Z",
        },
        "NetworkSettings": {
            "IPAddress": "172.20.0.5",
            "Ports": {
                "25565/tcp": [{"HostPort": "25566"}],
                "25575/tcp": [{"HostPort": "25576"}],
            },
            "Networks": {"onx-net": {"IPAddress": "172.20.0.5"}},
        },
    }


def test_parse_container_runtime_inspect_populates_running_fields() -> None:
    result = parse_container_runtime_inspect(_inspect_payload(), now=1767225600 + 3661)
    assert result["pid"] == 4242
    assert result["internal_ip"] == "172.20.0.5"
    assert result["container_id"] == CONTAINER_ID
    assert result["container_name"] == "onx-branch-srv-1-dev-rt123456"
    assert result["java_version"] == "21"
    assert result["restart_count"] == 2
    assert result["game_port"] == 25566
    assert result["rcon_port"] == 25576
    assert 3659.0 < result["uptime_seconds"] < 3662.0


def test_parse_container_runtime_inspect_stopped_has_no_pid_or_ip() -> None:
    result = parse_container_runtime_inspect(_inspect_payload(running=False, pid=0))
    assert result["pid"] is None
    assert result["internal_ip"] == ""
    assert result["uptime_seconds"] == 0.0
    assert result["running"] is False


@pytest.mark.asyncio
async def test_docker_provider_inspects_branch_container_by_name() -> None:
    provider = DockerProvider.__new__(DockerProvider)
    provider._docker_command = AsyncMock(  # type: ignore[attr-defined]
        return_value=(0, json.dumps([_inspect_payload()]))
    )
    handle = ServerHandle(
        provider="docker",
        server_id="srv-1",
        external_id="onx-branch-srv-1-dev-rt123456",
    )
    info = await provider.get_container_runtime_info(handle)
    assert info["pid"] == 4242
    assert info["internal_ip"] == "172.20.0.5"
    assert info["java_version"] == "21"
    assert info["container_id"]


def _make_docker_server(sid: str) -> Server:
    server = Server.create(
        server_id=ServerId(sid),
        name=f"Server-{sid}",
        server_type=ServerType.VANILLA,
        minecraft_version=MinecraftVersion.parse("1.21.4"),
        memory=MemoryAllocation(1024, 2048),
        java_args=JavaArguments(),
        properties=ServerProperties(port=PortNumber(25565)),
        runtime=RuntimeInfo(provider="docker"),
    )
    server.collect_events()
    server.start()
    server.mark_running(pid=0, port=25565, external_id=f"onx-{sid}")
    server.collect_events()
    return server


@pytest.mark.asyncio
async def test_runtime_diagnostics_handler_populates_container_fields() -> None:
    assert database._session_factory is not None
    sid = "srv-runtime-info"
    async with database._session_factory() as session:
        await SQLServerRepository(session).save(_make_docker_server(sid))
        await session.commit()

    parsed = parse_container_runtime_inspect(_inspect_payload(running=True))
    fake_provider = MagicMock()
    fake_provider.provider_type = "docker"
    fake_provider.status = AsyncMock(return_value=ServerRuntimeStatus.RUNNING)
    fake_provider.get_container_runtime_info = AsyncMock(return_value=parsed)
    fake_provider.get_runtime_pid = AsyncMock(return_value=4242)

    with (
        patch(
            "app.modules.server.application.queries.get_runtime_diagnostics.provider_factory.get",
            return_value=fake_provider,
        ),
        patch(
            "app.modules.server.application.runtime_ownership.RuntimeOwnershipManager"
        ) as mock_mgr,
        patch.object(RuntimeSupervisor, "get_for", return_value=None),
        patch.object(RuntimeSupervisor, "is_supervised", return_value=False),
    ):
        mock_mgr.return_value.discover_all = AsyncMock(
            return_value=MagicMock(conflicts=[])
        )
        mock_mgr.return_value.validate_runtime = AsyncMock(
            return_value=MagicMock(chain=[])
        )
        result = await GetServerRuntimeDiagnosticsHandler().handle(
            GetServerRuntimeDiagnosticsQuery(server_id=sid)
        )

    assert result.data["pid"] == 4242
    assert result.data["internal_ip"] == "172.20.0.5"
    assert result.data["container_id"] == CONTAINER_ID
    assert result.data["java_version"] == "21"
    assert result.data["restart_count"] == 2
    assert result.data["rcon_port"] == 25576
    assert result.data["uptime_seconds"] > 0


@pytest.mark.asyncio
async def test_unprovisioned_branch_diagnostics_never_leak_main_container() -> None:
    assert database._session_factory is not None
    sid = "srv-runtime-info-branch"
    async with database._session_factory() as session:
        await SQLServerRepository(session).save(_make_docker_server(sid))
        await session.commit()

    fake_provider = MagicMock()
    fake_provider.provider_type = "docker"
    fake_provider.status = AsyncMock(return_value=ServerRuntimeStatus.RUNNING)
    fake_provider.get_container_runtime_info = AsyncMock(
        return_value=parse_container_runtime_inspect(_inspect_payload(running=True))
    )
    fake_provider.get_runtime_pid = AsyncMock(return_value=4242)

    with (
        patch(
            "app.modules.server.application.queries.get_runtime_diagnostics.provider_factory.get",
            return_value=fake_provider,
        ),
        patch.object(RuntimeSupervisor, "get_for", return_value=None),
        patch.object(RuntimeSupervisor, "is_supervised", return_value=False),
    ):
        result = await GetServerRuntimeDiagnosticsHandler().handle(
            GetServerRuntimeDiagnosticsQuery(server_id=sid, branch="dev")
        )

    fake_provider.status.assert_not_awaited()
    fake_provider.get_container_runtime_info.assert_not_awaited()
    data = result.data
    assert data["status"] == "unprovisioned"
    assert data["provider_status"] == "unprovisioned"
    assert data["alive"] is False
    assert data["pid"] is None
    assert data["port"] is None
    assert data["rcon_port"] is None
    assert data["runtime_handle"] is None
    assert data["container_name"] is None
    assert data["container_id"] is None
    assert data["internal_ip"] is None
    assert data["uptime_seconds"] == 0.0
    assert data["supervised"] is False
    assert data["restart_count"] == 0
    assert data["last_crash_time"] is None


@pytest.mark.skipif(sys.platform == "win32", reason="Branch runtime requires POSIX")
@pytest.mark.asyncio
async def test_branch_runtime_status_populates_container_fields() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async with session_factory() as session:
        session.add(ServerModel(id="srv-1", name="Runtime", minecraft_version="1.21.1"))
        session.add(
            ServerCommitModel(id="commit-1", server_id="srv-1", message="base", manifest_json={})
        )
        await session.flush()
        session.add(
            ServerRuntimeModel(
                id="rt12345678",
                server_id="srv-1",
                commit_id="commit-1",
                branch_name="dev",
                status="running",
                container_id=CONTAINER_ID,
                port_set_json={
                    "game_port": 25666,
                    "rcon_port": 25676,
                    "query_port": None,
                    "plugin_ports": {},
                },
            )
        )
        await session.commit()

    async def fake_docker(args: list[str]) -> tuple[int, str]:
        if args[:2] == ["inspect", "-f"]:
            return (0, "true\n")
        if args[:1] == ["inspect"]:
            return (0, json.dumps([_inspect_payload(running=True)]))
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

    status = await svc.get_branch_runtime_status("srv-1", "dev")
    assert status["pid"] == 4242
    assert status["internal_ip"] == "172.20.0.5"
    assert status["container_id"] == CONTAINER_ID
    assert status["java_version"] == "21"
    assert status["restart_count"] == 2
    assert status["uptime_seconds"] > 0
    assert status["started_at"] is not None
