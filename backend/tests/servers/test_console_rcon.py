"""Tests for RCON self-healing, Docker/persistent RCON, console streaming, and port isolation."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import struct
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, PropertyMock, patch

import pytest
from pydantic import ValidationError

from app.api.v1.schemas.server import CommandRequest
from app.core.event_bus import EventBus
from app.core.exceptions import InfrastructureError, ProviderError
from app.core.persistence.db import database
from app.modules.activity.infrastructure.models import ServerActivityLogModel
from app.modules.exposure.infrastructure.models import ServerRegisteredPortModel
from app.modules.monitoring.infrastructure.rcon_client import (
    PACKET_AUTH_RESPONSE,
    PACKET_COMMAND,
    PACKET_LOGIN,
    PACKET_RESPONSE,
    AsyncRCONClient,
    AuthenticationError,
    PersistentRCONClient,
    RCONCommandNotSentError,
    RCONDeliveryUnknownError,
)
from app.modules.server.application.commands.delete_server import (
    DeleteServerCommand,
    DeleteServerHandler,
)
from app.modules.server.application.commands.restart_server import (
    RestartServerCommand,
    RestartServerHandler,
)
from app.modules.server.application.commands.start_server import (
    StartServerCommand,
    StartServerHandler,
)
from app.modules.server.application.logging_utils import persist_crash_evidence
from app.modules.server.application.queries.get_server_console import (
    GetServerConsoleHandler,
    GetServerConsoleQuery,
    read_log_tail_from_disk,
)
from app.modules.server.application.services.jar_service import ensure_rcon_enabled
from app.modules.server.domain.aggregate import Server, ServerStatus
from app.modules.server.domain.value_objects import (
    JavaArguments,
    LocationType,
    MemoryAllocation,
    PortNumber,
    RuntimeInfo,
    ServerDeployment,
    ServerMode,
    ServerProperties,
    ServerType,
)
from app.modules.server.infrastructure import console_stream as console_stream_mod
from app.modules.server.infrastructure.console_stream import (
    ConsoleStreamManager,
    partition_lines_by_size,
)
from app.modules.server.infrastructure.models import ServerModel
from app.modules.server.infrastructure.providers.base import (
    DeploymentResult,
    ServerHandle,
    ServerRuntimeStatus,
)
from app.modules.server.infrastructure.providers.docker import (
    RCON_DISABLED_MESSAGE,
    DockerProvider,
    allocate_host_rcon_port,
)
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import BackupJobId, MinecraftVersion, ServerId
from app.modules.versioning.infrastructure.models import (
    ServerBranchModel,
    ServerCommitModel,
    ServerRuntimeModel,
    ServerTestRunModel,
)
from app.modules.versioning.infrastructure.port_allocator import (
    _ALLOCATED_PORTS,
    allocate_port_set,
    parse_docker_published_ports,
    reclaim_dead_port_reservations,
)
from app.services.backup_orchestrator import BackupSaga
from tests.helpers import open_test_client, seed_admin_header, simulate_legacy_server_deletion

# ---------------------------------------------------------------------------
# Helpers & wire-level RCON server double
# ---------------------------------------------------------------------------


def _parse_props(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = v.strip()
    return out


def _seed_server_dir(base: Path, *, port: int, rcon_password: str) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    (base / "server.jar").write_bytes(b"fake-jar")
    (base / "eula.txt").write_text("eula=true\n", encoding="utf-8")
    (base / "server.properties").write_text(
        f"server-port={port}\nenable-rcon=true\nrcon.port=25575\nrcon.password={rcon_password}\n",
        encoding="utf-8",
    )
    return base


def _pack_packet(req_id: int, ptype: int, body: str) -> tuple[bytes, bytes]:
    payload = body.encode("utf-8") + b"\x00\x00"
    header = struct.pack("<iii", 8 + len(payload), req_id, ptype)
    return header, payload


def _rcon_packet(req_id: int, ptype: int, body: str = "") -> bytes:
    payload = body.encode("utf-8") + b"\x00"
    return struct.pack("<iii", 10 + len(payload), req_id, ptype) + payload + b"\x00\x00"


def _memory_rcon_connection(
    on_write: Callable[[asyncio.StreamReader, int, int, str], None],
) -> tuple[asyncio.StreamReader, MagicMock]:
    reader = asyncio.StreamReader()

    def write(packet: bytes) -> None:
        _, req_id, kind = struct.unpack("<iii", packet[:12])
        on_write(reader, req_id, kind, packet[12:-2].decode())

    return reader, MagicMock(
        write=write,
        drain=AsyncMock(),
        is_closing=MagicMock(return_value=False),
        wait_closed=AsyncMock(),
    )


class _MockRCONServer:
    """Minimal asyncio RCON server for exercising the real wire protocol."""

    def __init__(
        self,
        password: str = "pw",
        resp_id: int | None = None,
        fragment: bool = False,
    ) -> None:
        self._password = password
        self._resp_id = resp_id
        self._fragment = fragment
        self._server: asyncio.AbstractServer | None = None
        self.port: int = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    def _write_response(
        self, writer: asyncio.StreamWriter, req_id: int, ptype: int, body: str
    ) -> None:
        if not self._fragment or len(body) <= 4096:
            writer.write(_rcon_packet(req_id, ptype, body))
            return
        while body:
            writer.write(_rcon_packet(req_id, ptype, body[:4096]))
            body = body[4096:]

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                header = await reader.readexactly(12)
                length, req_id, ptype = struct.unpack("<iii", header)
                body = await reader.readexactly(length - 8)
                if ptype == 3:
                    password = body[:-2].rstrip(b"\x00").decode()
                    auth_id = req_id if password == self._password else -1
                    writer.write(_rcon_packet(auth_id, 2))
                else:
                    resp_id = self._resp_id if self._resp_id is not None else req_id
                    self._write_response(writer, resp_id, 0, f"out:{body[:-2].decode()}")
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()


class _MockStreamReader:
    def __init__(self, lines: list[bytes]) -> None:
        self._lines = list(lines)

    async def readline(self) -> bytes:
        if self._lines:
            return self._lines.pop(0)
        return b""


def _mock_db_ctx(server_model: object) -> MagicMock:
    mock_session = AsyncMock()
    mock_session.get.return_value = server_model
    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(return_value=mock_session)
    mock_ctx.__aexit__ = AsyncMock(return_value=None)
    return mock_ctx


# ---------------------------------------------------------------------------
# Class-D RCON self-healing (ensure_rcon_enabled + Start/Restart handlers)
# ---------------------------------------------------------------------------


class TestClassDRconSelfHealing:
    def test_ensure_rcon_enabled_heals_disabled_blank_preserves_existing_and_handles_missing(
        self, tmp_path: Path
    ) -> None:
        # Missing file
        assert ensure_rcon_enabled(tmp_path) is False

        # Disabled RCON + blank password -> healed & idempotent
        props_file = tmp_path / "server.properties"
        props_file.write_text(
            "#Minecraft server properties\n"
            "server-port=25565\n"
            "motd=Survival SMP\n"
            "enable-rcon=false\n"
            "rcon.port=25580\n"
            "rcon.password=\n",
            encoding="utf-8",
        )
        assert ensure_rcon_enabled(tmp_path) is True
        parsed = _parse_props(props_file)
        assert parsed["enable-rcon"] == "true"
        assert parsed["rcon.port"] == "25580"
        assert len(parsed["rcon.password"]) == 32
        text = props_file.read_text(encoding="utf-8")
        assert "#Minecraft server properties" in text
        assert "server-port=25565" in text
        assert "motd=Survival SMP" in text

        assert ensure_rcon_enabled(tmp_path) is False
        assert _parse_props(props_file) == parsed

        # Existing password preserved when only enable-rcon=false
        sub = tmp_path / "existing_pw"
        sub.mkdir()
        p2 = sub / "server.properties"
        p2.write_text("enable-rcon=false\nrcon.password=existing-secret\n", encoding="utf-8")
        assert ensure_rcon_enabled(sub) is True
        parsed2 = _parse_props(p2)
        assert parsed2["enable-rcon"] == "true"
        assert parsed2["rcon.port"] == "25575"
        assert parsed2["rcon.password"] == "existing-secret"

    async def test_start_server_heals_rcon_before_port_allocation(self, tmp_path: Path) -> None:
        sid = "srv-start-heal"
        srv_dir = tmp_path / sid
        srv_dir.mkdir(parents=True)
        (srv_dir / "server.jar").write_bytes(b"jar")
        props_file = srv_dir / "server.properties"
        props_file.write_text(
            "server-port=25565\nenable-rcon=false\nrcon.port=25575\nrcon.password=\n",
            encoding="utf-8",
        )

        assert database._session_factory is not None
        async with database._session_factory() as session:
            server = Server.create(
                server_id=ServerId(sid),
                name="Start Heal SMP",
                server_type=ServerType.PAPER,
                minecraft_version=MinecraftVersion.parse("1.21.4"),
                memory=MemoryAllocation(1024, 2048),
                java_args=JavaArguments([]),
                properties=ServerProperties(PortNumber(25565)),
                deployment=ServerDeployment(
                    location_type=LocationType.DOCKER,
                    root_path=str(srv_dir),
                    working_directory=".",
                    startup_jar="server.jar",
                ),
                runtime=RuntimeInfo(provider="docker", port=25565),
            )
            await SQLServerRepository(session).save(server)
            await session.commit()

        mock_provider = MagicMock()
        mock_provider.name = "docker"
        mock_provider.status = AsyncMock(
            side_effect=[ServerRuntimeStatus.STOPPED, ServerRuntimeStatus.RUNNING]
        )
        mock_provider.prepare_environment = AsyncMock()
        mock_provider.start = AsyncMock(
            return_value=DeploymentResult(
                status=ServerRuntimeStatus.RUNNING,
                address="127.0.0.1",
                port=25565,
                pid=12345,
                metadata={"container_id": f"onx-{sid}"},
                start_time=1767225600,
            )
        )

        with (
            patch(
                "app.modules.server.application.commands.start_server._port_is_listening",
                return_value=False,
            ),
            patch(
                "app.modules.server.application.commands.start_server.check_startup_readiness",
                AsyncMock(return_value=MagicMock(ready=True, blockers=[], warnings=[])),
            ),
            patch(
                "app.modules.server.application.commands.start_server.RuntimeSupervisor.start_for",
                MagicMock(),
            ),
            patch(
                "app.modules.versioning.infrastructure.port_allocator.async_get_live_docker_published_ports",
                AsyncMock(return_value=set()),
            ),
        ):
            res = await StartServerHandler(EventBus(), provider=mock_provider).handle(
                StartServerCommand(server_id=sid)
            )

        assert res.success is True
        parsed = _parse_props(props_file)
        assert parsed["enable-rcon"] == "true"
        assert len(parsed["rcon.password"]) == 32
        start_cfg = mock_provider.start.await_args.kwargs["config"]
        assert isinstance(start_cfg.get("rcon_port"), int) and start_cfg["rcon_port"] > 0

    async def test_restart_server_heals_rcon_before_port_allocation(self, tmp_path: Path) -> None:
        sid = "srv-restart-heal"
        srv_dir = tmp_path / sid
        srv_dir.mkdir(parents=True)
        (srv_dir / "server.jar").write_bytes(b"jar")
        props_file = srv_dir / "server.properties"
        props_file.write_text(
            "server-port=25566\nenable-rcon=false\nrcon.port=25575\nrcon.password=\n",
            encoding="utf-8",
        )

        assert database._session_factory is not None
        async with database._session_factory() as session:
            server = Server.create(
                server_id=ServerId(sid),
                name="Restart Heal SMP",
                server_type=ServerType.PAPER,
                minecraft_version=MinecraftVersion.parse("1.21.4"),
                memory=MemoryAllocation(1024, 2048),
                java_args=JavaArguments([]),
                properties=ServerProperties(PortNumber(25566)),
                deployment=ServerDeployment(
                    location_type=LocationType.DOCKER,
                    root_path=str(srv_dir),
                    working_directory=".",
                    startup_jar="server.jar",
                ),
                runtime=RuntimeInfo(provider="docker", external_id=f"onx-{sid}", port=25566),
            )
            server.start()
            server.mark_running(pid=4321, port=25566, host="127.0.0.1", external_id=f"onx-{sid}")
            await SQLServerRepository(session).save(server)
            await session.commit()

        mock_provider = MagicMock()
        mock_provider.name = "docker"
        mock_provider.status = AsyncMock(
            side_effect=[
                ServerRuntimeStatus.STOPPED,
                ServerRuntimeStatus.STOPPED,
                ServerRuntimeStatus.RUNNING,
            ]
        )
        mock_provider.stop = AsyncMock(return_value=True)
        mock_provider.prepare_environment = AsyncMock()
        mock_provider.start = AsyncMock(
            return_value=DeploymentResult(
                status=ServerRuntimeStatus.RUNNING,
                address="127.0.0.1",
                port=25566,
                pid=22345,
                metadata={"container_id": f"onx-{sid}"},
                start_time=1767225600,
            )
        )

        with (
            patch(
                "app.modules.server.application.commands.stop_server.provider_factory.get",
                return_value=mock_provider,
            ),
            patch(
                "app.modules.server.application.commands.start_server.provider_factory.get",
                return_value=mock_provider,
            ),
            patch(
                "app.modules.server.application.commands.start_server._port_is_listening",
                return_value=False,
            ),
            patch(
                "app.modules.server.application.commands.start_server.check_startup_readiness",
                AsyncMock(return_value=MagicMock(ready=True, blockers=[], warnings=[])),
            ),
            patch(
                "app.modules.server.application.commands.stop_server.RuntimeSupervisor.stop_for",
                AsyncMock(),
            ),
            patch(
                "app.modules.server.application.commands.start_server.RuntimeSupervisor.start_for",
                MagicMock(),
            ),
            patch(
                "app.modules.versioning.infrastructure.port_allocator.async_get_live_docker_published_ports",
                AsyncMock(return_value=set()),
            ),
        ):
            res = await RestartServerHandler(EventBus()).handle(RestartServerCommand(server_id=sid))

        assert res.success is True
        parsed = _parse_props(props_file)
        assert parsed["enable-rcon"] == "true"
        assert len(parsed["rcon.password"]) == 32
        start_cfg = mock_provider.start.await_args.kwargs["config"]
        assert isinstance(start_cfg.get("rcon_port"), int) and start_cfg["rcon_port"] > 0


# ---------------------------------------------------------------------------
# Command injection guard, AsyncRCONClient & PersistentRCONClient
# ---------------------------------------------------------------------------


class TestRconClientsAndCommandGuard:
    def test_command_request_rejects_cr_lf_nul(self) -> None:
        for valid in ("help", "say hello world", "-X", "C-c"):
            assert CommandRequest(command=valid).command == valid
        for bad in ("say hello\nstop", "help\r", "say test\0payload", "line1\r\nline2"):
            with pytest.raises(ValidationError):
                CommandRequest(command=bad)

    async def test_async_rcon_wire_success_auth_failure_timeout_and_mismatch(self) -> None:
        # Success
        client = AsyncRCONClient(host="127.0.0.1", port=25575, password="test_secret")
        reader = MagicMock(readexactly=AsyncMock(), at_eof=MagicMock(return_value=False))
        writer = MagicMock(drain=AsyncMock(), wait_closed=AsyncMock())
        writer.is_closing.return_value = False
        auth_hdr, auth_body = _pack_packet(2, PACKET_AUTH_RESPONSE, "")
        cmd_hdr, cmd_body = _pack_packet(3, PACKET_RESPONSE, "There are 2 players online")
        reader.readexactly.side_effect = [auth_hdr, auth_body, cmd_hdr, cmd_body]

        with patch("asyncio.open_connection", AsyncMock(return_value=(reader, writer))):
            await client.connect()
            assert await client.send_command("list") == "There are 2 players online"
            await client.close()
        writer.close.assert_called_once()

        # Auth failure
        fail_client = AsyncRCONClient(host="127.0.0.1", port=25575, password="wrong")
        fail_reader = AsyncMock()
        fail_reader.readexactly.side_effect = list(_pack_packet(-1, PACKET_AUTH_RESPONSE, ""))
        with (
            patch("asyncio.open_connection", AsyncMock(return_value=(fail_reader, writer))),
            pytest.raises(AuthenticationError, match="RCON authentication failed"),
        ):
            await fail_client.connect()

        # Timeout
        timeout_client = AsyncRCONClient(host="127.0.0.1", port=25575, password="any", timeout=0.1)
        with (
            patch("asyncio.open_connection", AsyncMock(side_effect=TimeoutError("timed out"))),
            pytest.raises(RCONCommandNotSentError, match="Failed to connect to 127.0.0.1:25575"),
        ):
            await timeout_client.connect()

        # Response ID mismatch against live wire server
        srv = _MockRCONServer(resp_id=999)
        await srv.start()
        c_mis = AsyncRCONClient("127.0.0.1", srv.port, "pw", timeout=2)
        try:
            await c_mis.connect()
            with pytest.raises(RCONDeliveryUnknownError, match="RCON response mismatch"):
                await c_mis.send_command("tps")
        finally:
            await c_mis.close()
            await srv.close()

    async def test_persistent_rcon_retries_unsent_and_reuses_the_connection(self) -> None:
        commands: list[str] = []

        def respond(reader: asyncio.StreamReader, req_id: int, kind: int, body: str) -> None:
            if kind == PACKET_LOGIN:
                reader.feed_data(_rcon_packet(req_id, PACKET_AUTH_RESPONSE))
            else:
                commands.append(body)
                reader.feed_data(_rcon_packet(req_id, PACKET_RESPONSE, f"ok:{body}"))

        connect = AsyncMock(
            side_effect=[ConnectionRefusedError(), _memory_rcon_connection(respond)]
        )
        client = PersistentRCONClient("127.0.0.1", 25575, "pw", max_retries=3, retry_delay=0)
        with patch("asyncio.open_connection", connect):
            try:
                results = await asyncio.gather(
                    client.send_command("list"), client.send_command("tps")
                )
                assert results == ["ok:list", "ok:tps"]
            finally:
                await client.close()
        assert connect.await_count == 2
        assert commands == ["list", "tps"]

    async def test_persistent_rcon_auth_failure_does_not_retry(self) -> None:
        kinds: list[int] = []

        def reject(reader: asyncio.StreamReader, _req_id: int, kind: int, _body: str) -> None:
            kinds.append(kind)
            reader.feed_data(_rcon_packet(-1, PACKET_AUTH_RESPONSE))

        connect = AsyncMock(return_value=_memory_rcon_connection(reject))
        client = PersistentRCONClient("127.0.0.1", 25575, "bad", max_retries=3, retry_delay=0)
        with patch("asyncio.open_connection", connect), pytest.raises(AuthenticationError):
            await client.send_command("list")
        connect.assert_awaited_once()
        assert kinds == [PACKET_LOGIN]

    async def test_rcon_deadline_covers_reconnect_and_authentication(self) -> None:
        loop = asyncio.get_running_loop()
        clock = loop.time
        elapsed = 0.0
        writes: list[int] = []

        def respond(reader: asyncio.StreamReader, req_id: int, kind: int, _body: str) -> None:
            nonlocal elapsed
            writes.append(kind)
            if kind == PACKET_LOGIN:
                elapsed += 3
                reader.feed_data(_rcon_packet(req_id, PACKET_AUTH_RESPONSE))
            else:
                reader.feed_data(_rcon_packet(req_id, PACKET_RESPONSE, "unexpected"))

        attempts = 0

        async def connect(_host: str, _port: int) -> tuple[asyncio.StreamReader, MagicMock]:
            nonlocal attempts, elapsed
            attempts += 1
            if attempts == 1:
                elapsed += 3
                raise ConnectionRefusedError()
            return _memory_rcon_connection(respond)

        client = PersistentRCONClient("127.0.0.1", 25575, "pw", timeout=5, retry_delay=0)
        with (
            patch.object(loop, "time", new=lambda: clock() + elapsed),
            patch("asyncio.open_connection", connect),
            pytest.raises(RCONCommandNotSentError),
        ):
            await client.send_command("say hello")
        assert attempts == 2
        assert writes == [PACKET_LOGIN]

    async def test_rcon_retry_backoff_cannot_outlive_deadline(self) -> None:
        loop = asyncio.get_running_loop()
        clock = loop.time
        elapsed = 0.0

        def expire() -> None:
            nonlocal elapsed
            elapsed += 6

        async def refuse(_host: str, _port: int) -> None:
            loop.call_soon(expire)
            raise ConnectionRefusedError()

        connect = AsyncMock(side_effect=refuse)
        client = PersistentRCONClient(
            "127.0.0.1", 25575, "pw", timeout=5, max_retries=3, retry_delay=60
        )
        with (
            patch.object(loop, "time", new=lambda: clock() + elapsed),
            patch("asyncio.open_connection", connect),
            pytest.raises(RCONCommandNotSentError, match="deadline expired"),
        ):
            await asyncio.wait_for(client.send_command("list"), timeout=7)
        connect.assert_awaited_once()

    @pytest.mark.parametrize(
        "failure", ["lost-reply", "drain", "timeout", "fragment", "fragment-eof", "mismatch"]
    )
    async def test_rcon_ambiguous_delivery_is_not_replayed(self, failure: str) -> None:
        loop = asyncio.get_running_loop()
        clock = loop.time
        elapsed = 0.0
        commands: list[str] = []

        def expire() -> None:
            nonlocal elapsed
            elapsed += 6

        def fail(reader: asyncio.StreamReader, req_id: int, kind: int, body: str) -> None:
            if kind == PACKET_LOGIN:
                reader.feed_data(_rcon_packet(req_id, PACKET_AUTH_RESPONSE))
                return
            assert kind == PACKET_COMMAND
            commands.append(body)
            if failure == "lost-reply":
                reader.feed_eof()
            elif failure in {"fragment", "fragment-eof"}:
                reader.feed_data(_rcon_packet(req_id, PACKET_RESPONSE, "x" * 4096) + b"\x10")
                if failure == "fragment-eof":
                    reader.feed_eof()
                else:
                    loop.call_soon(expire)
            elif failure == "timeout":
                loop.call_soon(expire)
            elif failure == "mismatch":
                reader.feed_data(_rcon_packet(req_id + 1, PACKET_RESPONSE, "stale"))

        def recover(reader: asyncio.StreamReader, req_id: int, kind: int, body: str) -> None:
            if kind == PACKET_LOGIN:
                reader.feed_data(_rcon_packet(req_id, PACKET_AUTH_RESPONSE))
            else:
                commands.append(body)
                reader.feed_data(_rcon_packet(req_id, PACKET_RESPONSE, "ok"))

        bad_connection = _memory_rcon_connection(fail)
        if failure == "drain":
            bad_connection[1].drain.side_effect = [None, ConnectionResetError()]
        connect = AsyncMock(side_effect=[bad_connection, _memory_rcon_connection(recover)])
        client = PersistentRCONClient("127.0.0.1", 25575, "pw", timeout=5, retry_delay=0)
        with (
            patch.object(loop, "time", new=lambda: clock() + elapsed),
            patch("asyncio.open_connection", connect),
        ):
            try:
                with pytest.raises(RCONDeliveryUnknownError, match="may have executed"):
                    await asyncio.wait_for(client.send_command("say hello"), timeout=7)
                assert await client.send_command("list") == "ok"
            finally:
                await client.close()
        assert commands == ["say hello", "list"]

    async def test_rcon_cancellation_discards_only_an_inflight_connection(self) -> None:
        started = asyncio.Event()
        commands: list[str] = []

        def respond(reader: asyncio.StreamReader, req_id: int, kind: int, body: str) -> None:
            if kind == PACKET_LOGIN:
                reader.feed_data(_rcon_packet(req_id, PACKET_AUTH_RESPONSE))
            else:
                commands.append(body)
                if body == "list":
                    reader.feed_data(_rcon_packet(req_id, PACKET_RESPONSE, "ok"))
                else:
                    started.set()

        connect = AsyncMock(side_effect=[_memory_rcon_connection(respond) for _ in range(2)])
        client = PersistentRCONClient("127.0.0.1", 25575, "pw", max_retries=3, retry_delay=0)
        with patch("asyncio.open_connection", connect):
            inflight = asyncio.create_task(client.send_command("say hello"))
            try:
                await asyncio.wait_for(started.wait(), timeout=1)
                queued = asyncio.create_task(client.send_command("tps"))
                await asyncio.sleep(0)
                queued.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await queued
                assert client.is_connected

                inflight.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await inflight
                assert await client.send_command("list") == "ok"
            finally:
                inflight.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await inflight
                await client.close()
        assert commands == ["say hello", "list"]
        assert connect.await_count == 2

    async def test_persistent_rcon_against_real_wire_server(self) -> None:
        server = _MockRCONServer(password="s3cret", fragment=True)
        await server.start()
        client = PersistentRCONClient("127.0.0.1", server.port, "s3cret", timeout=2, max_retries=1)
        try:
            assert await client.send_command("say " + "x" * 5000) == "out:say " + "x" * 5000
            result = await client.send_command("list")
            assert result.rstrip("\x00") == "out:list"
        finally:
            await client.close()
            await server.close()


# ---------------------------------------------------------------------------
# Docker RCON execution, no rcon-cli fallback, graceful stop & console polish
# ---------------------------------------------------------------------------


class TestDockerRconAndGracefulStop:
    async def test_execute_command_uses_rcon_safely_with_no_exec_fallback(self) -> None:
        provider = DockerProvider()
        handle = ServerHandle(provider="docker", server_id="srv-rcon", external_id="onx-srv-rcon")

        sent: list[str] = []
        mock_rcon = MagicMock(connect=AsyncMock(), close=AsyncMock())

        async def _send(cmd: str) -> str:
            sent.append(cmd)
            return f"ok:{cmd}"

        mock_rcon.send_command = AsyncMock(side_effect=_send)

        with (
            patch.object(
                provider,
                "_resolve_rcon_credentials",
                AsyncMock(return_value=("127.0.0.1", 25575, "secret123")),
            ),
            patch(
                "app.modules.server.infrastructure.providers.docker.PersistentRCONClient",
                return_value=mock_rcon,
            ),
            patch.object(provider, "_docker_command", AsyncMock()) as mock_docker,
        ):
            assert (
                await provider.execute_command(handle, "/say hello world") == "ok:say hello world"
            )
            assert await provider.execute_command(handle, "-h") == "ok:-h"

        assert sent == ["say hello world", "-h"]
        mock_docker.assert_not_called()

    async def test_docker_rcon_ambiguous_delivery_never_invites_retry(self) -> None:
        provider = DockerProvider()
        handle = ServerHandle(provider="docker", server_id="srv-rcon", external_id="onx-srv-rcon")
        mock_rcon = MagicMock(
            send_command=AsyncMock(
                side_effect=RCONDeliveryUnknownError("private transport detail")
            ),
        )
        with (
            patch.object(
                provider,
                "_resolve_rcon_credentials",
                AsyncMock(return_value=("localhost", 1, "pw")),
            ),
            patch(
                "app.modules.server.infrastructure.providers.docker.PersistentRCONClient",
                return_value=mock_rcon,
            ),
            patch.object(provider, "status", AsyncMock()) as status,
            patch.object(provider, "_docker_command", AsyncMock()) as docker,
            pytest.raises(InfrastructureError, match="may have executed") as exc,
        ):
            await provider.execute_command(handle, "say hello")
        assert exc.value.retryable is False
        assert exc.value.details["delivery"] == "unknown"
        assert "private transport detail" not in str(exc.value)
        mock_rcon.send_command.assert_awaited_once_with("say hello")
        status.assert_not_called()
        docker.assert_not_called()

    async def test_execute_command_auth_failure_never_leaks_password(self) -> None:
        provider = DockerProvider()
        handle = ServerHandle(provider="docker", server_id="srv-auth", external_id="onx-srv-auth")
        mock_rcon = MagicMock(
            send_command=AsyncMock(side_effect=AuthenticationError("RCON authentication failed")),
            close=AsyncMock(),
        )
        with (
            patch.object(
                provider,
                "_resolve_rcon_credentials",
                AsyncMock(return_value=("127.0.0.1", 25575, "super_sensitive_pw_123")),
            ),
            patch(
                "app.modules.server.infrastructure.providers.docker.PersistentRCONClient",
                return_value=mock_rcon,
            ),
            pytest.raises(ProviderError) as exc_info,
        ):
            await provider.execute_command(handle, "list")
        assert "RCON authentication failed" in str(exc_info.value)
        assert "super_sensitive_pw_123" not in str(exc_info.value)

    @pytest.mark.parametrize(
        "props",
        [
            "enable-rcon=false\nrcon.password=secret\n",
            "enable-rcon=true\nrcon.password=\n",
        ],
    )
    async def test_execute_command_reports_rcon_disabled_truthfully(
        self, tmp_path: Path, props: str
    ) -> None:
        (tmp_path / "server.properties").write_text(props, encoding="utf-8")
        provider = DockerProvider()
        handle = ServerHandle(
            provider="docker",
            server_id="srv-rcon",
            external_id="onx-srv-rcon",
            metadata={"server_dir": str(tmp_path)},
        )
        with pytest.raises(ProviderError) as exc_info:
            await provider.execute_command(handle, "list")
        assert RCON_DISABLED_MESSAGE in str(exc_info.value)
        assert "still starting up" not in str(exc_info.value)

    async def test_execute_command_rcon_unavailable_starting_and_stopped_never_call_rcon_cli(
        self,
    ) -> None:
        provider = DockerProvider()
        handle = ServerHandle(provider="docker", server_id="srv-err", external_id="onx-srv-err")

        # Missing credentials while running -> RCON not ready, zero docker exec
        with (
            patch.object(provider, "_resolve_rcon_credentials", AsyncMock(return_value=None)),
            patch.object(provider, "status", AsyncMock(return_value=ServerRuntimeStatus.RUNNING)),
            patch.object(provider, "_docker_command", AsyncMock()) as mock_docker,
            pytest.raises(ProviderError, match="RCON is not ready yet"),
        ):
            await provider.execute_command(handle, "help")
        mock_docker.assert_not_called()

        # Connection refused while running -> friendly starting-up message, zero docker exec
        refused_rcon = MagicMock(
            send_command=AsyncMock(side_effect=RCONCommandNotSentError("Connection refused")),
            close=AsyncMock(),
        )
        with (
            patch.object(
                provider,
                "_resolve_rcon_credentials",
                AsyncMock(return_value=("127.0.0.1", 25575, "secret")),
            ),
            patch(
                "app.modules.server.infrastructure.providers.docker.PersistentRCONClient",
                return_value=refused_rcon,
            ),
            patch.object(provider, "status", AsyncMock(return_value=ServerRuntimeStatus.RUNNING)),
            patch.object(provider, "_docker_command", AsyncMock()) as mock_docker2,
            pytest.raises(ProviderError) as exc_start,
        ):
            await provider.execute_command(handle, "time set day")
        mock_docker2.assert_not_called()
        assert "Server console is still starting up" in str(exc_start.value)
        assert "rcon-cli" not in str(exc_start.value)

        # Stopped container -> "not running", zero docker exec
        with (
            patch.object(
                provider,
                "_resolve_rcon_credentials",
                AsyncMock(return_value=("127.0.0.1", 25575, "secret")),
            ),
            patch(
                "app.modules.server.infrastructure.providers.docker.PersistentRCONClient",
                return_value=refused_rcon,
            ),
            patch.object(provider, "status", AsyncMock(return_value=ServerRuntimeStatus.STOPPED)),
            patch.object(provider, "_docker_command", AsyncMock()) as mock_docker3,
            pytest.raises(ProviderError, match="not running"),
        ):
            await provider.execute_command(handle, "whitelist reload")
        mock_docker3.assert_not_called()

    async def test_execute_command_persistent_rcon_reuse_invalidation_and_teardown(
        self,
    ) -> None:
        provider = DockerProvider()
        handle = ServerHandle(
            provider="docker", server_id="srv-persist", external_id="onx-srv-persist"
        )
        created: list[MagicMock] = []

        def _make_client(host: str, port: int, password: str, **_kw: object) -> MagicMock:
            client = MagicMock()
            client.host = host
            client.port = port
            client.password = password
            client.send_command = AsyncMock(
                side_effect=lambda cmd: (
                    "Saved the game" if cmd == "save-all flush" else f"{port}:{cmd}"
                )
            )
            client.close = AsyncMock()
            created.append(client)
            return client

        creds = ("127.0.0.1", 25575, "pw-1")

        async def _resolve(_h: ServerHandle) -> tuple[str, int, str]:
            return creds

        running_obs = (ServerRuntimeStatus.RUNNING, "a" * 64, "2026-01-01T00:00:00Z")
        with (
            patch.object(provider, "_resolve_rcon_credentials", side_effect=_resolve),
            patch(
                "app.modules.server.infrastructure.providers.docker.PersistentRCONClient",
                side_effect=_make_client,
            ),
            patch.object(provider, "_observe_runtime", AsyncMock(return_value=running_obs)),
            patch.object(
                provider,
                "_wait_for_container_exit",
                AsyncMock(return_value=(ServerRuntimeStatus.STOPPED, True)),
            ),
            patch.object(provider, "_docker_command", AsyncMock(return_value=(0, ""))),
        ):
            # 1. Two sequential commands reuse the exact same PersistentRCONClient with zero close()
            assert await provider.execute_command(handle, "/list") == "25575:list"
            assert await provider.execute_command(handle, "tps") == "25575:tps"
            assert len(created) == 1
            created[0].close.assert_not_awaited()
            assert created[0].send_command.await_count == 2

            # 2. Credential/port change closes old client and caches a new one
            creds = ("127.0.0.1", 25576, "pw-2")
            assert await provider.execute_command(handle, "list") == "25576:list"
            assert len(created) == 2
            created[0].close.assert_awaited_once()
            created[1].close.assert_not_awaited()

            # 3. stop() closes and removes cached client
            await provider.stop(handle, force=False)
            created[1].close.assert_awaited_once()
            assert "srv-persist" not in provider._rcon_clients

            # 4. destroy() closes and removes cached client
            assert await provider.execute_command(handle, "list") == "25576:list"
            assert len(created) == 3
            await provider.destroy(handle)
            created[2].close.assert_awaited_once()
            assert "srv-persist" not in provider._rcon_clients

            # 5. _evict_rcon_state() pops and schedules close()
            assert await provider.execute_command(handle, "list") == "25576:list"
            assert len(created) == 4
            provider._evict_rcon_state(handle)
            await asyncio.sleep(0)
            created[3].close.assert_awaited_once()
            assert "srv-persist" not in provider._rcon_clients

    async def test_docker_stop_rcon_first_and_fallback_paths(self) -> None:
        provider = DockerProvider()
        handle = ServerHandle(provider="docker", server_id="srv-stop", external_id="onx-srv-stop")

        running_obs = (ServerRuntimeStatus.RUNNING, "a" * 64, "2026-01-01T00:00:00Z")
        # Clean RCON save + stop avoids docker stop
        with (
            patch.object(provider, "_observe_runtime", AsyncMock(return_value=running_obs)),
            patch.object(
                provider, "execute_command", AsyncMock(return_value="Saved the game")
            ) as mock_exec,
            patch.object(
                provider,
                "_wait_for_container_exit",
                AsyncMock(return_value=(ServerRuntimeStatus.STOPPED, True)),
            ),
            patch.object(provider, "_docker_command", AsyncMock()) as mock_docker,
        ):
            await provider.stop(handle, force=False)
        assert [c.args[1] for c in mock_exec.await_args_list] == ["save-all flush", "stop"]
        mock_docker.assert_not_called()

        # RCON save failure fails closed without unconfirmed docker stop
        with (
            patch.object(provider, "_observe_runtime", AsyncMock(return_value=running_obs)),
            patch.object(
                provider,
                "execute_command",
                AsyncMock(side_effect=ProviderError("docker", "execute_command", "failed")),
            ),
            patch.object(provider, "_docker_command", AsyncMock(return_value=(0, ""))) as mock_d2,
            pytest.raises(ProviderError, match="failed"),
        ):
            await provider.stop(handle, force=False)
        mock_d2.assert_not_called()

        # Wait timeout after stop raises ProviderError
        with (
            patch.object(provider, "_observe_runtime", AsyncMock(return_value=running_obs)),
            patch.object(provider, "execute_command", AsyncMock(return_value="Saved the game")),
            patch.object(provider, "_wait_for_container_exit", AsyncMock(side_effect=TimeoutError)),
            patch.object(provider, "_docker_command", AsyncMock(return_value=(0, ""))) as mock_d3,
            pytest.raises(ProviderError, match="exit is unconfirmed"),
        ):
            await provider.stop(handle, force=False)
        mock_d3.assert_not_called()

    async def test_session_console_excludes_prior_boot_without_tail_cutoff(self) -> None:
        from datetime import UTC, datetime

        provider = DockerProvider()
        handle = ServerHandle(provider="docker", server_id="srv-c", external_id="onx-srv-c")
        started = datetime(2026, 1, 2, tzinfo=UTC)
        output = "2026-01-01T23:59:59Z old\n2026-01-02T00:00:01Z new\n"
        with (
            patch.object(provider, "get_container_started_at", AsyncMock(return_value=started)),
            patch.object(provider, "_docker_command", AsyncMock(return_value=(0, output))) as cmd,
        ):
            assert await provider.session_console(handle) == ["2026-01-02T00:00:01Z new"]
        assert cmd.await_args.args[1:3] == ("--tail", "all")
        assert "--since" in cmd.await_args.args
    async def test_backup_save_all_uses_docker_rcon_and_console_uses_docker_logs(self) -> None:
        provider = DockerProvider()
        handle = ServerHandle(provider="docker", server_id="srv-c", external_id="onx-srv-c")
        with patch.object(provider, "_docker_command", AsyncMock(return_value=(0, "a\nb\n"))) as c:
            assert await provider.console(handle, tail=50) == ["a", "b"]
        assert c.await_count == 1 and c.await_args.args[0] == "logs"

        saga = BackupSaga(AsyncMock())
        server_id = ServerId("srv-backup-docker")
        mock_server = MagicMock(spec=Server)
        mock_server.id = server_id
        mock_server.status = ServerStatus.RUNNING
        mock_server.runtime = RuntimeInfo(provider="docker", external_id="onx-srv-backup-docker")
        mock_server.deployment = ServerDeployment(
            location_type=LocationType.DOCKER, root_path="/tmp/test_backup"
        )
        mock_docker_provider = AsyncMock()
        mock_docker_provider.console.side_effect = [
            ["[12:00:00 INFO]: Preparing spawn area"],
            ["[12:00:00 INFO]: Preparing spawn area", "[12:00:01 INFO]: Saved the game"],
        ]
        mock_docker_provider.execute_command.return_value = "Saved the game"

        with (
            patch.object(saga, "_server_is_running", AsyncMock(return_value=True)),
            patch.object(saga, "_load_server", AsyncMock(return_value=mock_server)),
            patch(
                "app.modules.server.infrastructure.providers.provider_factory.get",
                return_value=mock_docker_provider,
            ),
        ):
            await saga._save_world(BackupJobId("bkp-123"), server_id)()

        mock_docker_provider.execute_command.assert_awaited_once_with(ANY, "save-all")
        handle_arg = mock_docker_provider.execute_command.call_args[0][0]
        assert handle_arg.external_id == "onx-srv-backup-docker"

    async def test_multi_server_docker_rcon_isolation_and_restart_inspect(
        self, tmp_path: Path
    ) -> None:
        srv1_dir = _seed_server_dir(tmp_path / "srv-1", port=25565, rcon_password="pw_srv1")
        srv2_dir = _seed_server_dir(tmp_path / "srv-2", port=25566, rcon_password="pw_srv2")

        provider = DockerProvider()
        captured_creates: list[list[str]] = []
        busy_ports: set[int] = set()
        started_containers: set[str] = set()

        async def fake_docker_cmd(*args: str, **_kwargs: object) -> tuple[int, str]:
            if args[0] == "inspect" and "--format" in args:
                fmt = args[args.index("--format") + 1]
                if "{{json .}}" in fmt:
                    target = args[-1]
                    if target == "onx-srv-2" and target in started_containers:
                        return (
                            0,
                            '{"NetworkSettings":{"Ports":'
                            '{"25575/tcp":[{"HostIp":"127.0.0.1","HostPort":"25576"}]}}}',
                        )
                    return (1, "")
                return (0, "12345 172.17.0.2")
            if args[0] == "create":
                captured_creates.append(list(args))
                return (0, "cid-new")
            if args[0] == "start":
                started_containers.add(args[1])
                if args[1] == "onx-srv-1":
                    busy_ports.add(25575)
                return (0, "")
            return (0, "")

        with (
            patch.dict(
                os.environ,
                {"MCS_SERVERS_DATA_DIR": str(tmp_path), "ONX_SERVERS_DATA_DIR": str(tmp_path)},
            ),
            patch.object(provider, "_ensure_image", AsyncMock()),
            patch.object(provider, "_docker_command", side_effect=fake_docker_cmd),
            patch(
                "app.modules.server.infrastructure.providers.docker.prepare_data_ownership",
                AsyncMock(),
            ),
            patch(
                "app.modules.server.infrastructure.providers.docker.is_loopback_port_free",
                side_effect=lambda p: p not in busy_ports,
            ),
        ):
            res1 = await provider.start("srv-1", {"port": 25565, "server_dir": str(srv1_dir)})
            res2 = await provider.start("srv-2", {"port": 25566, "server_dir": str(srv2_dir)})

        assert res1.metadata["rcon_port"] == 25575
        assert res2.metadata["rcon_port"] == 25576
        srv2_ports = [
            captured_creates[1][i + 1] for i, v in enumerate(captured_creates[1]) if v == "-p"
        ]
        assert "127.0.0.1:25576:25575" in srv2_ports
        assert "127.0.0.1:25575:25575" not in srv2_ports
        assert provider._rcon_cache["srv-2"]["port"] == 25576

        # Route commands and graceful stop independently
        mock_rcon = MagicMock(
            connect=AsyncMock(),
            send_command=AsyncMock(return_value="Saved the game"),
            close=AsyncMock(),
        )
        created_clients: list[tuple[str, int, str]] = []

        def make_client(host: str, port: int, password: str, **_kw: object) -> MagicMock:
            created_clients.append((host, port, password))
            return mock_rcon

        running_obs = (ServerRuntimeStatus.RUNNING, "b" * 64, "2026-01-01T00:00:00Z")
        with (
            patch(
                "app.modules.server.infrastructure.providers.docker.PersistentRCONClient",
                side_effect=make_client,
            ),
            patch.object(provider, "_observe_runtime", AsyncMock(return_value=running_obs)),
            patch.object(
                provider,
                "_wait_for_container_exit",
                AsyncMock(return_value=(ServerRuntimeStatus.STOPPED, True)),
            ),
        ):
            await provider.execute_command(
                ServerHandle(provider="docker", server_id="srv-1", external_id="onx-srv-1"), "list"
            )
            await provider.execute_command(
                ServerHandle(provider="docker", server_id="srv-2", external_id="onx-srv-2"), "list"
            )
            await provider.stop(
                ServerHandle(provider="docker", server_id="srv-2", external_id="onx-srv-2"),
                force=False,
            )

        assert ("127.0.0.1", 25575, "pw_srv1") in created_clients
        assert ("127.0.0.1", 25576, "pw_srv2") in created_clients
        mock_rcon.send_command.assert_any_await("stop")

        # After cache clear, inspect still resolves host port 25576
        provider._rcon_cache.clear()
        with patch.object(provider, "_docker_command", side_effect=fake_docker_cmd):
            creds = await provider.resolve_rcon_endpoint(
                ServerHandle(
                    provider="docker",
                    server_id="srv-2",
                    external_id="onx-srv-2",
                    metadata={"server_dir": str(srv2_dir)},
                )
            )
        assert creds == ("127.0.0.1", 25576, "pw_srv2")


# ---------------------------------------------------------------------------
# Offline console & Stage-E console stream manager
# ---------------------------------------------------------------------------


class TestOfflineConsoleAndStreaming:
    def test_read_log_tail_from_disk_edge_cases_and_large_seek(self, tmp_path: Path) -> None:
        assert read_log_tail_from_disk(tmp_path / "missing.log", tail=50) == [
            "No log file exists on disk yet"
        ]
        empty = tmp_path / "empty.log"
        empty.write_text("", encoding="utf-8")
        assert read_log_tail_from_disk(empty, tail=50) == ["No log file exists on disk yet"]

        normal = tmp_path / "latest.log"
        normal.write_text(
            "\n".join(f"[INFO] Log line {i}" for i in range(1, 101)), encoding="utf-8"
        )
        lines = read_log_tail_from_disk(normal, tail=10)
        assert len(lines) == 10 and lines[0] == "[INFO] Log line 91"
        assert lines[-1] == "[INFO] Log line 100"

        large = tmp_path / "large.log"
        repeated = "[INFO] Minecraft server tick monitor heartbeat event log entry\n"
        with open(large, "wb") as f:
            for i in range(5000):
                f.write(f"[{i:05d}] {repeated}".encode())
            f.write(b"[09999] [INFO] Final line of the massive log file\n")
        assert large.stat().st_size > 300 * 1024
        large_tail = read_log_tail_from_disk(large, tail=5, buffer_size=4096)
        assert len(large_tail) == 5
        assert large_tail[-1] == "[09999] [INFO] Final line of the massive log file"

    async def test_get_server_console_handler_offline_disk_empty_and_crash_activity(
        self, tmp_path: Path
    ) -> None:
        assert database._session_factory is not None
        srv_with_log = tmp_path / "srv_log"
        (srv_with_log / "logs").mkdir(parents=True)
        (srv_with_log / "logs" / "latest.log").write_text(
            "[12:00:00] [INFO] Starting\n[12:00:11] [INFO] Saving worlds\n", encoding="utf-8"
        )
        srv_no_log = tmp_path / "srv_no_log"
        srv_no_log.mkdir()
        srv_crash = tmp_path / "srv_crash"
        srv_crash.mkdir()

        async with database._session_factory() as session:
            repo = SQLServerRepository(session)
            for sid, path in (
                ("srv-off-1", srv_with_log),
                ("srv-off-2", srv_no_log),
                ("srv-off-crash", srv_crash),
            ):
                s = Server.create(
                    server_id=ServerId(sid),
                    name=sid,
                    server_type=ServerType.PAPER,
                    minecraft_version=MinecraftVersion.parse("1.20.4"),
                    memory=MemoryAllocation(1024, 2048),
                    java_args=JavaArguments([]),
                    properties=ServerProperties(PortNumber(25565)),
                    deployment=ServerDeployment(
                        location_type=LocationType.LOCAL, root_path=str(path)
                    ),
                )
                await repo.save(s)
            crash_row = await session.get(ServerModel, "srv-off-crash")
            assert crash_row is not None
            crash_row.status = ServerStatus.CRASHED.value
            crash_row.external_id = ""
            session.add(
                ServerActivityLogModel(
                    id="act-crash-1",
                    server_id="srv-off-crash",
                    timestamp=1795517943.3,
                    event_type="server.crashed",
                    actor_type="system",
                    summary="Server crashed (exit code: -1)",
                    details_json=json.dumps(
                        {
                            "exit_code": -1,
                            "last_log_lines": [
                                "docker start failed: Bind for 127.0.0.1:25575 failed\n"
                                "failed to start containers: onx-test"
                            ],
                        }
                    ),
                )
            )
            await session.commit()

        handler = GetServerConsoleHandler()
        r1 = await handler.handle(GetServerConsoleQuery(server_id="srv-off-1", tail=10))
        assert len(r1.lines) == 2 and "Saving worlds" in r1.lines[-1]

        r2 = await handler.handle(GetServerConsoleQuery(server_id="srv-off-2", tail=10))
        assert r2.lines == ["No log file exists on disk yet"]

        r3 = await handler.handle(GetServerConsoleQuery(server_id="srv-off-crash", tail=100))
        assert len(r3.lines) == 2
        assert r3.lines[0].startswith("[ERROR] docker start failed:")
        assert "failed to start containers: onx-test" in r3.lines[1]

    def test_partition_lines_by_size(self) -> None:
        small = ["line 1", "line 2", "line 3"]
        assert partition_lines_by_size(small, max_bytes=1000) == [small]

        lines = [f"{i}-{'A' * 1000}" for i in range(20)]
        chunks = partition_lines_by_size(lines, max_bytes=3000)
        assert len(chunks) > 1
        assert [item for chunk in chunks for item in chunk] == lines

    async def test_console_stream_lifecycle_debounce_backpressure_and_flusher(self) -> None:
        manager = ConsoleStreamManager(
            broadcast_fn=AsyncMock(return_value=1), debounce_seconds=0.02
        )
        await manager.start()

        async def fake_loop(_ch: str) -> None:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(60)

        with patch.object(manager, "_run_stream_loop", side_effect=fake_loop):
            # Lifecycle: join -> extra sub -> drop to 0 -> debounced shutdown
            ch1 = "server:s01:console"
            await manager.on_subscription_change(ch1, 1)
            await manager.on_subscription_change(ch1, 2)
            assert manager.is_channel_active(ch1)
            await manager.on_subscription_change(ch1, 0)
            assert ch1 in manager._debounce_tasks
            await asyncio.sleep(0.05)
            assert not manager.is_channel_active(ch1)

            # Debounce cancellation when subscriber rejoins before timer fires
            ch2 = "test:t01:console"
            await manager.on_subscription_change(ch2, 1)
            await manager.on_subscription_change(ch2, 0)
            assert ch2 in manager._debounce_tasks
            await manager.on_subscription_change(ch2, 1)
            assert ch2 not in manager._debounce_tasks
            await asyncio.sleep(0.04)
            assert manager.is_channel_active(ch2)

        # Backpressure flood drops surplus lines and inserts visible overflow marker
        flood_mgr = ConsoleStreamManager(
            broadcast_fn=AsyncMock(return_value=1), max_buffer_lines=100, batch_lines=20
        )
        queue: asyncio.Queue[str] = asyncio.Queue()
        for i in range(150):
            await flood_mgr._enqueue_line(queue, f"flood-line-{i}")
        drained = []
        while not queue.empty():
            drained.append(queue.get_nowait())
        markers = [ln for ln in drained if "lines dropped — buffer overflow" in ln]
        assert len(markers) >= 1 and markers[0].startswith("[") and markers[0].endswith("]")

        # Flusher batches all 7 lines cleanly
        flushed: list[list[str]] = []
        done = asyncio.Event()

        async def _capture(_ch: str, lines: list[str]) -> int:
            flushed.append(list(lines))
            if sum(len(c) for c in flushed) >= 7:
                done.set()
            return len(lines)

        flush_mgr = ConsoleStreamManager(broadcast_fn=_capture, batch_lines=5, batch_timeout=0.02)
        flush_mgr._running = True
        fq: asyncio.Queue[str] = asyncio.Queue()
        flusher_task = asyncio.create_task(flush_mgr._flusher("server:s1:console", fq))
        for i in range(7):
            await fq.put(f"line-{i}")
        await asyncio.wait_for(done.wait(), timeout=1.0)
        flush_mgr._running = False
        flusher_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await flusher_task
        assert sum(len(c) for c in flushed) == 7

        await manager.stop()

    async def test_file_tail_producer_streams_appended_created_and_rotated_files(
        self, tmp_path: Path
    ) -> None:
        real_sleep = asyncio.sleep

        async def fast_sleep(delay: float) -> None:
            await real_sleep(min(delay, 0.005))

        with patch.object(console_stream_mod.asyncio, "sleep", side_effect=fast_sleep):
            # Growing existing file (tail 0 skips initial lines)
            log_file = tmp_path / "latest.log"
            log_file.write_text("initial-1\ninitial-2\n", encoding="utf-8")
            mgr = ConsoleStreamManager(broadcast_fn=AsyncMock())
            mgr._running = True
            q: asyncio.Queue[str] = asyncio.Queue()
            prod = asyncio.create_task(mgr._file_tail_producer(log_file, q))
            await real_sleep(0.02)
            assert q.empty()
            with open(log_file, "a", encoding="utf-8") as f:
                f.write("appended-1\nappended-2\n")
            got = [
                await asyncio.wait_for(q.get(), timeout=1.0),
                await asyncio.wait_for(q.get(), timeout=1.0),
            ]
            assert got == ["appended-1", "appended-2"]
            mgr._running = False
            prod.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await prod

            # Missing -> created -> truncated/rotated file
            rot_file = tmp_path / "rotated.log"
            mgr2 = ConsoleStreamManager(broadcast_fn=AsyncMock())
            mgr2._running = True
            q2: asyncio.Queue[str] = asyncio.Queue()
            prod2 = asyncio.create_task(mgr2._file_tail_producer(rot_file, q2))
            await real_sleep(0.02)
            assert not prod2.done() and q2.empty()

            rot_file.write_text("created-1\ncreated-2\n", encoding="utf-8")
            assert [
                await asyncio.wait_for(q2.get(), timeout=1.0),
                await asyncio.wait_for(q2.get(), timeout=1.0),
            ] == ["created-1", "created-2"]

            rot_file.write_text("rotated-1\n", encoding="utf-8")
            assert await asyncio.wait_for(q2.get(), timeout=1.0) == "rotated-1"

            mgr2._running = False
            prod2.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await prod2

    async def test_resolve_target_await_container_and_docker_logs_producer(
        self, tmp_path: Path
    ) -> None:
        manager = ConsoleStreamManager(broadcast_fn=AsyncMock())

        # Test channel routes to docker
        assert await manager._resolve_target("test:run-123:console") == (
            "onx-test-run-123",
            "docker",
            None,
        )

        # Active docker server routes to external_id
        doc_srv = SimpleNamespace(
            id="s-doc",
            provider="docker",
            external_id="ext-docker",
            root_path=None,
            working_directory=".",
        )
        with patch.object(
            type(database),
            "session_factory",
            new_callable=PropertyMock,
            return_value=lambda: _mock_db_ctx(doc_srv),
        ):
            assert await manager._resolve_target("server:s-doc:console") == (
                "ext-docker",
                "docker",
                None,
            )

        # Stopped docker server (empty external_id) and ghost server never fabricate onx-server-*
        stopped_srv = SimpleNamespace(
            id="s-stopped",
            provider="docker",
            external_id="",
            root_path="/srv/mc_data/s-stopped",
            working_directory=".",
        )
        with patch.object(
            type(database),
            "session_factory",
            new_callable=PropertyMock,
            return_value=lambda: _mock_db_ctx(stopped_srv),
        ):
            target, mode, log_path = await manager._resolve_target("server:s-stopped:console")
            assert target == "" and mode == "file_tail"
            assert log_path == Path("/srv/mc_data/s-stopped/logs/latest.log")

        with patch.object(
            type(database),
            "session_factory",
            new_callable=PropertyMock,
            return_value=lambda: _mock_db_ctx(None),
        ):
            target, mode, log_path = await manager._resolve_target("server:s-ghost:console")
            assert target == "" and mode == "file_tail" and log_path is not None

        # Stopped server waits for container instead of tailing latest.log
        manager._running = True
        queue: asyncio.Queue[str] = asyncio.Queue()
        resolutions = [("", "file_tail", Path("x")), ("onx-srv", "docker", None)]
        docker_calls: list[tuple[str, str]] = []

        async def _fake_resolve(_ch: str):
            return resolutions.pop(0) if len(resolutions) > 1 else resolutions[0]

        async def _fake_docker(name: str, _q: asyncio.Queue[str], tail: str = "0") -> None:
            docker_calls.append((name, tail))

        with (
            patch.object(manager, "_resolve_target", _fake_resolve),
            patch.object(manager, "_docker_logs_producer", _fake_docker),
            patch.object(manager, "_file_tail_producer", AsyncMock()) as file_tail,
        ):
            await manager._await_container_producer("server:srv:console", queue, poll_seconds=0.005)
        assert docker_calls == [("onx-srv", "200")]
        file_tail.assert_not_called()

        # Empty external_id does not invoke docker logs or tail latest.log
        server_dir = tmp_path / "srv_stopped"
        (server_dir / "logs").mkdir(parents=True)
        (server_dir / "logs" / "latest.log").write_text("initial\n", encoding="utf-8")
        no_ext_srv = SimpleNamespace(
            id="srv-stopped-1",
            provider="docker",
            external_id=None,
            root_path=str(server_dir),
            working_directory=".",
        )
        broadcast_lines: list[list[str]] = []

        async def _rec(_ch: str, lines: list[str]) -> int:
            broadcast_lines.append(list(lines))
            return len(lines)

        m2 = ConsoleStreamManager(broadcast_fn=_rec, batch_lines=1, batch_timeout=0.01)
        m2._running = True
        with (
            patch.object(
                type(database),
                "session_factory",
                new_callable=PropertyMock,
                return_value=lambda: _mock_db_ctx(no_ext_srv),
            ),
            patch("asyncio.create_subprocess_exec") as mock_exec,
        ):
            st = asyncio.create_task(m2._run_stream_loop("server:srv-stopped-1:console"))
            await asyncio.sleep(0.02)
            with open(server_dir / "logs" / "latest.log", "a", encoding="utf-8") as f:
                f.write("should-not-tail\n")
            await asyncio.sleep(0.02)
            m2._running = False
            st.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await st
        assert mock_exec.call_count == 0
        assert "should-not-tail" not in [ln for ch in broadcast_lines for ln in ch]

        # _docker_logs_producer ignores daemon stderr and streams active stdout
        err_proc = MagicMock(
            stdout=_MockStreamReader([]),
            stderr=_MockStreamReader(
                [b"Error response from daemon: No such container: onx-server-123\n"]
            ),
            returncode=1,
            kill=MagicMock(),
            wait=AsyncMock(),
        )
        q_err: asyncio.Queue[str] = asyncio.Queue()
        m3 = ConsoleStreamManager(broadcast_fn=AsyncMock())
        m3._running = True
        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=err_proc)):
            t_err = asyncio.create_task(m3._docker_logs_producer("onx-server-123", q_err))
            await asyncio.sleep(0.02)
            m3._running = False
            t_err.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await t_err
        assert q_err.empty()

        ok_line = b'2026-09-29T12:00:00.000Z [INFO] Done (1.234s)! For help, type "help"\n'
        ok_proc = MagicMock(
            stdout=_MockStreamReader([ok_line]),
            stderr=_MockStreamReader([]),
            returncode=0,
            kill=MagicMock(),
            wait=AsyncMock(),
        )
        q_ok: asyncio.Queue[str] = asyncio.Queue()
        m4 = ConsoleStreamManager(broadcast_fn=AsyncMock())
        m4._running = True
        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=ok_proc)):
            t_ok = asyncio.create_task(m4._docker_logs_producer("onx-real", q_ok))
            got_line = await asyncio.wait_for(q_ok.get(), timeout=1.0)
            m4._running = False
            t_ok.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await t_ok
        assert got_line == '2026-09-29T12:00:00.000Z [INFO] Done (1.234s)! For help, type "help"'


# ---------------------------------------------------------------------------
# Port allocation, RCON isolation & crash-log lifecycle via API
# ---------------------------------------------------------------------------


class TestPortAllocationAndRconIsolation:
    def test_parse_docker_published_ports(self) -> None:
        spec = (
            "0.0.0.0:25565->25565/tcp, [::]:25565->25565/tcp, "
            "127.0.0.1:25575->25575/tcp, 8082/tcp, 127.0.0.1:25600-25602->25600-25602/tcp"
        )
        assert parse_docker_published_ports(spec) == {25565, 25575, 25600, 25601, 25602}

    async def test_live_socket_probe_skips_untracked_bound_loopback_port(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as bound:
            bound.bind(("127.0.0.1", 0))
            bound.listen(1)
            occupied_port = bound.getsockname()[1]

            allocated_rcon = allocate_host_rcon_port(
                game_port=25565,
                preferred_rcon_port=occupied_port,
                reserved_ports=set(),
                check_os=True,
            )
            assert allocated_rcon != occupied_port

            if os.name == "posix":
                assert database._session_factory is not None
                async with database._session_factory() as session:
                    with patch(
                        "app.modules.versioning.infrastructure.port_allocator.get_live_docker_published_ports",
                        return_value=set(),
                    ):
                        ps = await allocate_port_set(
                            session,
                            start_port=occupied_port,
                            end_port=occupied_port + 20,
                            check_os_ports=True,
                        )
                assert occupied_port not in ps.all_host_ports()
                _ALLOCATED_PORTS.difference_update(ps.all_host_ports())

    async def test_advanced_second_server_allocates_free_rcon_and_routes_independently(
        self, tmp_path: Path
    ) -> None:
        srv1_id = "srv-simple-25565"
        srv2_id = "srv-advanced-25566"
        srv1_dir = _seed_server_dir(tmp_path / srv1_id, port=25565, rcon_password="pw_simple_1")
        srv2_dir = _seed_server_dir(tmp_path / srv2_id, port=25566, rcon_password="pw_adv_2")

        assert database._session_factory is not None
        async with database._session_factory() as session:
            repo = SQLServerRepository(session)
            s1 = Server.create(
                server_id=ServerId(srv1_id),
                name="SimpleOne",
                server_type=ServerType.PURPUR,
                minecraft_version=MinecraftVersion.parse("1.21.11"),
                memory=MemoryAllocation(1024, 2048),
                java_args=JavaArguments([]),
                properties=ServerProperties(PortNumber(25565)),
                deployment=ServerDeployment(
                    location_type=LocationType.DOCKER,
                    root_path=str(srv1_dir),
                    working_directory=".",
                    startup_jar="server.jar",
                ),
                runtime=RuntimeInfo(
                    status="running",
                    provider="docker",
                    host="172.17.0.5",
                    port=25565,
                    pid=1001,
                    external_id=f"onx-{srv1_id}",
                ),
                mode=ServerMode.SIMPLE,
            )
            s1._status = ServerStatus.RUNNING
            await repo.save(s1)

            s2 = Server.create(
                server_id=ServerId(srv2_id),
                name="AdvancedTwo",
                server_type=ServerType.PURPUR,
                minecraft_version=MinecraftVersion.parse("1.21.11"),
                memory=MemoryAllocation(1024, 2048),
                java_args=JavaArguments([]),
                properties=ServerProperties(PortNumber(25566)),
                deployment=ServerDeployment(
                    location_type=LocationType.DOCKER,
                    root_path=str(srv2_dir),
                    working_directory=".",
                    startup_jar="server.jar",
                ),
                runtime=RuntimeInfo(provider="docker", port=25565),
                mode=ServerMode.ADVANCED,
            )
            await repo.save(s2)
            row2 = await session.get(ServerModel, srv2_id)
            assert row2 is not None
            row2.deployment_port = 25565
            await session.commit()

        provider = DockerProvider()
        captured_creates: list[list[str]] = []
        busy_ports: set[int] = {25565, 25575}

        created_srv2 = False
        srv2_cid = "c" * 64

        async def fake_docker_cmd(*args: str, **_kwargs: object) -> tuple[int, str]:
            nonlocal created_srv2
            if args[0] == "ps":
                return (
                    0,
                    f"onx-{srv1_id}\t0.0.0.0:25565->25565/tcp, 127.0.0.1:25575->25575/tcp\n",
                )
            if args[0] == "inspect" and "--format" in args:
                fmt = args[args.index("--format") + 1]
                target = args[-1]
                if "{{.Id}}|{{json .Config.Labels}}|{{json .State}}" in fmt:
                    if not created_srv2:
                        return (1, f"Error: No such container: {target}")
                    labels = f'{{"com.onx-manager.server_id":"{srv2_id}"}}'
                    from datetime import UTC, datetime

                    started_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                    state = (
                        '{"Status":"running","Running":true,"Paused":false,'
                        '"Restarting":false,"ExitCode":0,"OOMKilled":false,'
                        f'"StartedAt":"{started_iso}"}}'
                    )
                    return (0, f"{srv2_cid}|{labels}|{state}\n")
                if "{{json .}}" in fmt:
                    if target == f"onx-{srv1_id}":
                        return (
                            0,
                            '{"NetworkSettings":{"Ports":'
                            '{"25575/tcp":[{"HostIp":"127.0.0.1","HostPort":"25575"}]}}}',
                        )
                    return (1, "")
                return (0, "2002 172.17.0.6")
            if args[0] == "create":
                captured_creates.append(list(args))
                created_srv2 = True
                return (0, srv2_cid)
            return (0, "")

        with (
            patch.dict(
                os.environ,
                {"MCS_SERVERS_DATA_DIR": str(tmp_path), "ONX_SERVERS_DATA_DIR": str(tmp_path)},
            ),
            patch.object(provider, "_ensure_image", AsyncMock()),
            patch.object(provider, "_docker_command", side_effect=fake_docker_cmd),
            patch(
                "app.modules.server.infrastructure.providers.docker.prepare_data_ownership",
                AsyncMock(),
            ),
            patch(
                "app.modules.server.infrastructure.providers.docker.is_loopback_port_free",
                side_effect=lambda p: p not in busy_ports,
            ),
            patch(
                "app.modules.versioning.infrastructure.port_allocator.get_live_docker_published_ports",
                return_value={25565, 25575},
            ),
            patch(
                "app.modules.server.application.commands.start_server._port_is_listening",
                return_value=False,
            ),
            patch(
                "app.modules.server.application.commands.start_server.RuntimeSupervisor.start_for",
                MagicMock(),
            ),
        ):
            start_res = await StartServerHandler(EventBus(), provider=provider).handle(
                StartServerCommand(server_id=srv2_id)
            )

        assert start_res.success is True and start_res.data["port"] == 25566
        published = [
            captured_creates[0][i + 1] for i, tok in enumerate(captured_creates[0]) if tok == "-p"
        ]
        assert "25566:25566" in published and "127.0.0.1:25576:25575" in published
        assert "127.0.0.1:25575:25575" not in published

        async with database._session_factory() as session:
            row2 = await session.get(ServerModel, srv2_id)
            assert row2 is not None and row2.deployment_port == 25566
            row2.status = ServerStatus.RUNNING.value
            await session.commit()

        rcon_calls: list[tuple[str, int, str, str]] = []

        def make_fake_rcon(host: str, port: int, password: str, **_kw: object) -> MagicMock:
            async def _send(cmd: str) -> str:
                rcon_calls.append((host, port, password, cmd))
                return f"ok:{port}:{cmd}"

            return MagicMock(
                connect=AsyncMock(), close=AsyncMock(), send_command=AsyncMock(side_effect=_send)
            )

        headers = await seed_admin_header()
        async with open_test_client() as client:
            with (
                patch(
                    "app.modules.server.infrastructure.providers.provider_factory.get",
                    return_value=provider,
                ),
                patch.object(provider, "_docker_command", side_effect=fake_docker_cmd),
                patch(
                    "app.modules.server.infrastructure.providers.docker.PersistentRCONClient",
                    side_effect=make_fake_rcon,
                ),
            ):
                r1 = await client.post(
                    f"/api/v1/servers/{srv1_id}/command", json={"command": "list"}, headers=headers
                )
                r2 = await client.post(
                    f"/api/v1/servers/{srv2_id}/command", json={"command": "seed"}, headers=headers
                )
        assert r1.status_code == 200 and r2.status_code == 200
        assert ("127.0.0.1", 25575, "pw_simple_1", "list") in rcon_calls
        assert ("127.0.0.1", 25576, "pw_adv_2", "seed") in rcon_calls

    async def test_dead_port_reservations_reclaimed_on_reconcile_and_delete(
        self, tmp_path: Path
    ) -> None:
        live_sid = "srv-live-keep"
        del_sid = "srv-to-delete"
        orphan_sid = "srv-already-gone"
        del_dir = _seed_server_dir(tmp_path / del_sid, port=25568, rcon_password="pw_del")
        live_dir = _seed_server_dir(tmp_path / live_sid, port=25567, rcon_password="pw_live")
        rcon_file = live_dir / ".onx-manager" / "rcon-runtime.json"
        rcon_file.parent.mkdir(parents=True, exist_ok=True)
        rcon_file.write_text('{"rcon_port": 25577}', encoding="utf-8")

        assert database._session_factory is not None
        async with database._session_factory() as session:
            session.add_all(
                [
                    ServerModel(
                        id=live_sid,
                        name="LiveCrashed",
                        minecraft_version="1.21.11",
                        status="crashed",
                        port=25567,
                        deployment_port=25565,
                        root_path=str(live_dir),
                        working_directory=".",
                        startup_jar="server.jar",
                    ),
                    ServerModel(
                        id=del_sid,
                        name="ToDelete",
                        minecraft_version="1.21.11",
                        status="stopped",
                        port=25568,
                        deployment_port=25568,
                        root_path=str(del_dir),
                        working_directory=".",
                        startup_jar="server.jar",
                    ),
                    ServerModel(id=orphan_sid, name="Legacy", minecraft_version="1.21.1"),
                    ServerCommitModel(
                        id="c1", server_id=live_sid, message="base", manifest_json={}
                    ),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    ServerRegisteredPortModel(
                        id="reg-orphan-1",
                        server_id=orphan_sid,
                        service_type="bedrock",
                        protocol="udp",
                        port=19132,
                        name="OrphanBedrock",
                    ),
                    ServerBranchModel(
                        id="br-orphan-1",
                        server_id=orphan_sid,
                        name="feat-orphan",
                        status="active",
                        port_set_json={"game_port": 26100, "rcon_port": 26101},
                    ),
                    ServerRuntimeModel(
                        id="rt-crashed-1",
                        server_id=live_sid,
                        commit_id="c1",
                        status="crashed",
                        port=26102,
                        port_set_json={"game_port": 26102, "rcon_port": 26103},
                    ),
                    ServerTestRunModel(
                        id="tr-orphan-1",
                        server_id=orphan_sid,
                        commit_id="c1",
                        status="FAILED",
                        port_set_json={"game_port": 26104, "rcon_port": 26105},
                    ),
                    ServerBranchModel(
                        id="br-del-1",
                        server_id=del_sid,
                        name="feat-del",
                        status="active",
                        port_set_json={"game_port": 26110, "rcon_port": 26111},
                    ),
                ]
            )
            await session.commit()

        simulate_legacy_server_deletion(orphan_sid)
        _ALLOCATED_PORTS.update({26100, 26101, 26102, 26103, 26104, 26105, 26110, 26111})
        try:
            async with database._session_factory() as session:
                summary = await reclaim_dead_port_reservations(session)
                await session.commit()

            assert summary["orphaned_registered_ports"] == 1
            assert summary["orphaned_branches"] == 1
            assert summary["orphaned_test_runs"] == 1
            assert summary["cleared_dead_port_sets"] >= 1
            assert summary["healed_deployment_ports"] == 1
            assert summary["cleared_rcon_files"] == 1
            assert not rcon_file.exists()
            assert {26100, 26101, 26102, 26103, 26104, 26105}.isdisjoint(_ALLOCATED_PORTS)

            mock_factory = MagicMock()
            mock_provider = MagicMock(
                status=AsyncMock(return_value=MagicMock(value="stopped")),
                destroy=AsyncMock(),
            )
            mock_factory.get.return_value = mock_provider

            with patch.dict(
                os.environ,
                {"MCS_SERVERS_DATA_DIR": str(tmp_path), "ONX_SERVERS_DATA_DIR": str(tmp_path)},
            ):
                del_res = await DeleteServerHandler(
                    EventBus(), provider_factory=mock_factory
                ).handle(DeleteServerCommand(server_id=del_sid))
            assert del_res.success is True
            assert {26110, 26111}.isdisjoint(_ALLOCATED_PORTS)
            async with database._session_factory() as session:
                assert await session.get(ServerBranchModel, "br-del-1") is None
        finally:
            _ALLOCATED_PORTS.difference_update(
                {26100, 26101, 26102, 26103, 26104, 26105, 26110, 26111}
            )

    async def test_fast_docker_start_crash_logs_surfaced_and_cleared_on_restart(
        self, tmp_path: Path
    ) -> None:
        sid = "srv-fast-crash-cycle"
        srv_dir = _seed_server_dir(tmp_path / sid, port=25569, rcon_password="pw_clear")

        assert database._session_factory is not None
        async with database._session_factory() as session:
            s = Server.create(
                server_id=ServerId(sid),
                name="FastCrashCycle",
                server_type=ServerType.PURPUR,
                minecraft_version=MinecraftVersion.parse("1.21.11"),
                memory=MemoryAllocation(1024, 2048),
                java_args=JavaArguments([]),
                properties=ServerProperties(PortNumber(25569)),
                deployment=ServerDeployment(
                    location_type=LocationType.DOCKER,
                    root_path=str(srv_dir),
                    working_directory=".",
                    startup_jar="server.jar",
                ),
                runtime=RuntimeInfo(provider="docker", port=25565),
                mode=ServerMode.ADVANCED,
            )
            await SQLServerRepository(session).save(s)
            row = await session.get(ServerModel, sid)
            assert row is not None
            row.deployment_port = 25565
            await session.commit()

        # 1. Fast provider start failure heals stale deployment_port and surfaces full error
        fail_provider = MagicMock(
            name="docker",
            status=AsyncMock(return_value=ServerRuntimeStatus.STOPPED),
            prepare_environment=AsyncMock(),
            start=AsyncMock(
                side_effect=ProviderError(
                    "docker",
                    "start",
                    "Container start failed: Bind for 127.0.0.1:25575 failed: "
                    "port is already allocated",
                )
            ),
        )
        fail_provider.name = "docker"
        with patch(
            "app.modules.server.application.commands.start_server._port_is_listening",
            return_value=False,
        ):
            fail_res = await StartServerHandler(EventBus(), provider=fail_provider).handle(
                StartServerCommand(server_id=sid)
            )
        assert fail_res.success is False and fail_res.error_code == "PROVIDER_START_FAILED"

        async with database._session_factory() as session:
            row = await session.get(ServerModel, sid)
            assert row is not None and row.deployment_port == 25569
            await persist_crash_evidence(
                session, sid, ["[ERROR] docker start failed: stale old bind error"]
            )
            await session.commit()

        headers = await seed_admin_header()
        async with open_test_client() as client:
            crash_console = await client.get(f"/api/v1/servers/{sid}/console", headers=headers)
            assert crash_console.status_code == 200
            assert any("stale old bind error" in ln for ln in crash_console.json()["lines"])

            # 2. Successful restart clears stale crash logs while STARTING/RUNNING
            ok_provider = MagicMock(
                status=AsyncMock(
                    side_effect=[ServerRuntimeStatus.STOPPED, ServerRuntimeStatus.RUNNING]
                ),
                prepare_environment=AsyncMock(),
                start=AsyncMock(
                    return_value=DeploymentResult(
                        status=ServerRuntimeStatus.RUNNING,
                        address="172.17.0.9",
                        port=25569,
                        pid=9001,
                        metadata={"session_name": f"onx-{sid}", "rcon_port": 25579},
                        start_time=1767225600,
                    )
                ),
                console=AsyncMock(return_value=[]),
            )
            ok_provider.name = "docker"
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
            ):
                ok_res = await StartServerHandler(EventBus(), provider=ok_provider).handle(
                    StartServerCommand(server_id=sid)
                )
                assert ok_res.success is True

                starting_console = await client.get(
                    f"/api/v1/servers/{sid}/console", headers=headers
                )
                assert starting_console.json()["lines"] == []

                ok_provider.console = AsyncMock(
                    return_value=["[12:00:00 INFO]: Starting minecraft server version 1.21.11"]
                )
                live_console = await client.get(f"/api/v1/servers/{sid}/console", headers=headers)
                assert live_console.json()["lines"] == [
                    "[12:00:00 INFO]: Starting minecraft server version 1.21.11"
                ]
