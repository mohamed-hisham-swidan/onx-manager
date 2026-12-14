"""Cloudflared infrastructure, Cloudflare API client, and Server Cloudflare TCP command tests."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.modules.exposure.infrastructure.cloudflared as cloudflared_module
from app.core.config import get_panel_bind, init_active_panel_bind, panel_ingress_target
from app.core.event_bus import EventBus
from app.core.exceptions import InvalidValueError, ValidationError
from app.modules.exposure.application import commands as exposure_commands
from app.modules.exposure.application.commands import (
    CreateExposureTargetCommand,
    CreateExposureTargetHandler,
    DisableServerExposureCommand,
    DisableServerExposureHandler,
    EnableServerExposureCommand,
    EnableServerExposureHandler,
    ReconcileExposureCommand,
    ReconcileExposureHandler,
    RemoveServerExposureCommand,
    RemoveServerExposureHandler,
    SetServerExposureCommand,
    SetServerExposureHandler,
)
from app.modules.exposure.application.queries import (
    GetServerExposureHandler,
    GetServerExposureQuery,
)
from app.modules.exposure.domain.aggregate import ServerExposure
from app.modules.exposure.domain.exceptions import WarningNotAcknowledgedError
from app.modules.exposure.domain.value_objects import ExposureMethod, ExposureStatus
from app.modules.exposure.infrastructure.cloudflare import (
    CloudflareApiError,
    CloudflareAuthError,
    CloudflareClient,
    TunnelProvisionResult,
)
from app.modules.exposure.infrastructure.cloudflared import (
    CloudflaredSupervisor,
    reset_server_cloudflared_supervisors,
    resolve_cloudflared_binary,
)
from tests.helpers import seed_server

SAFE_SENTINEL_PID = 99999
_PATCH_GET_HTTP_CLIENT = "app.modules.exposure.infrastructure.cloudflare.get_http_client"
_HOSTNAME = "play.example.com"
_API_TOKEN = "cf-api-token-srv-123456"
_TUNNEL_TOKEN = "provisioned-srv-tunnel-token-xyz"
_ROTATION_TOKEN = "eyJ" + "x" * 48


def _write_executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    if os.name == "posix":
        path.chmod(0o755)
    return path


def _bundled_path(repo_root: Path) -> Path:
    name = "cloudflared.exe" if cloudflared_module.is_windows() else "cloudflared"
    return repo_root / ".runtime" / "bin" / name


def _mock_subprocess(
    pid: int = SAFE_SENTINEL_PID,
    stdout_lines: list[bytes] | None = None,
    stderr_lines: list[bytes] | None = None,
) -> AsyncMock:
    proc = AsyncMock()
    proc.pid = pid
    proc.returncode = None
    proc.wait = AsyncMock(return_value=0)
    proc.terminate = MagicMock()
    proc.kill = MagicMock()

    out_lines = list(stdout_lines or [])
    err_lines = list(stderr_lines or [])

    async def _readline_out() -> bytes:
        return out_lines.pop(0) if out_lines else b""

    async def _readline_err() -> bytes:
        return err_lines.pop(0) if err_lines else b""

    proc.stdout = AsyncMock(readline=AsyncMock(side_effect=_readline_out))
    proc.stderr = AsyncMock(readline=AsyncMock(side_effect=_readline_err))
    return proc


class _FakeHttpResponse:
    def __init__(self, body: dict, status: int = 200) -> None:
        self._body = body
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, **_kwargs):
        return self._body


class _FakeHttp:
    def __init__(self, *responses: dict) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, str, dict]] = []

    def request(self, method: str, url: str, **kwargs):
        self.calls.append((method, url, kwargs))
        resp = self._responses.pop(0)
        return _FakeHttpResponse(resp["body"], resp.get("status", 200))


class _FakeCloudflareClient:
    def __init__(self, *, auth_error: bool = False, api_error: bool = False) -> None:
        self._auth_error = auth_error
        self._api_error = api_error
        self.create_attempts = 0
        self.created_names: list[str] = []
        self.ingresses: list[tuple[str, list[dict[str, str]]]] = []
        self.cnames: list[tuple[str, str]] = []
        self.deleted_tunnels: list[str] = []
        self.deleted_cnames: list[tuple[str, str]] = []

    async def create_named_tunnel(self, name: str) -> TunnelProvisionResult:
        self.create_attempts += 1
        if self._auth_error:
            raise CloudflareAuthError("Cloudflare API rejected the token (HTTP 401)")
        if self._api_error:
            raise CloudflareApiError("Cloudflare API request failed (HTTP 500)")
        self.created_names.append(name)
        return TunnelProvisionResult(tunnel_id="tun-srv-abc", token=_TUNNEL_TOKEN)

    async def configure_ingress(self, tunnel_id: str, ingress: list[dict[str, str]]) -> None:
        self.ingresses.append((tunnel_id, ingress))

    async def create_cname(self, hostname: str, tunnel_id: str) -> str:
        self.cnames.append((hostname, tunnel_id))
        return "dns-srv-1"

    async def delete_tunnel(self, tunnel_id: str) -> None:
        self.deleted_tunnels.append(tunnel_id)

    async def delete_cname(self, hostname: str, record_id: str) -> None:
        self.deleted_cnames.append((hostname, record_id))


class _FakeServerSupervisor:
    def __init__(self, server_id: str = "srv-1") -> None:
        self.server_id = server_id
        self.stops = 0
        self.starts: list[bytes] = []
        self._running = False
        self.last_on_status = None

    @property
    def is_running(self) -> bool:
        return self._running

    async def start(self, token: bytes, *, on_status=None) -> None:
        self.starts.append(token)
        self.last_on_status = on_status
        self._running = True

    async def stop(self) -> None:
        self.stops += 1
        self._running = False


@pytest.fixture(autouse=True)
def _isolate_cloudflared_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for key in (
        "MCS_PANEL_BIND_HOST",
        "MCS_PANEL_BIND_PORT",
        "ONX_PANEL_BIND_HOST",
        "ONX_PANEL_BIND_PORT",
        "ONX_CLOUDFLARED_PATH",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MCS_BACKUP_ENCRYPTION_KEY_PATH", str(tmp_path / "backup_key.bin"))
    init_active_panel_bind("127.0.0.1", 8000)
    reset_server_cloudflared_supervisors()

    with (
        patch("os.kill"),
        patch("os.killpg", create=True),
        patch("os.getpgid", return_value=SAFE_SENTINEL_PID, create=True),
    ):
        yield

    reset_server_cloudflared_supervisors()


# ===========================================================================
# Runtime Binary Resolution & Panel Ingress Loopback Normalization
# ===========================================================================


class TestCloudflaredRuntimeResolution:
    def test_resolution_priority_order(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1. PATH fallback when no override or bundled binary exists.
        monkeypatch.setattr(
            cloudflared_module.shutil, "which", lambda _name: "/opt/bin/cloudflared"
        )
        assert resolve_cloudflared_binary(repo_root=tmp_path) == "/opt/bin/cloudflared"

        # 2. Bundled .runtime/bin binary wins when PATH lookup is empty.
        bundled = _write_executable(_bundled_path(tmp_path))
        monkeypatch.setattr(cloudflared_module.shutil, "which", lambda _name: None)
        assert resolve_cloudflared_binary(repo_root=tmp_path) == str(bundled)

        # 3. ONX_CLOUDFLARED_PATH environment override wins over bundled.
        env_bin = _write_executable(tmp_path / "env" / "cloudflared-env")
        monkeypatch.setenv("ONX_CLOUDFLARED_PATH", str(env_bin))
        assert resolve_cloudflared_binary(repo_root=tmp_path) == str(env_bin)

        # 4. Explicit configured_path wins over env, bundled, and PATH.
        explicit = _write_executable(tmp_path / "custom" / "cloudflared-custom")
        monkeypatch.setattr(
            cloudflared_module.shutil, "which", lambda _name: "/usr/bin/cloudflared"
        )
        assert resolve_cloudflared_binary(str(explicit), repo_root=tmp_path) == str(explicit)

    async def test_supervisor_uses_bundled_binary_when_path_empty(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bundled = _write_executable(_bundled_path(tmp_path))
        monkeypatch.setattr(cloudflared_module, "_repo_root", lambda: tmp_path)
        monkeypatch.setattr(cloudflared_module.shutil, "which", lambda _name: None)

        supervisor = CloudflaredSupervisor()
        assert supervisor.is_installed() is True

        captured: list[tuple] = []

        def fake_create(*args, **_kwargs):
            captured.append(args)
            proc = AsyncMock()
            proc.pid = 4242
            proc.returncode = 0
            proc.stderr = None
            proc.stdout = None
            return proc

        with patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=fake_create)):
            assert await supervisor._spawn_quick("http://127.0.0.1:8000") is True

        assert list(captured[0])[0] == str(bundled)

    @pytest.mark.skipif(os.name != "posix", reason="POSIX executable-bit semantics only")
    def test_non_executable_bundled_binary_ignored_on_posix(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bundled = _bundled_path(tmp_path)
        bundled.parent.mkdir(parents=True, exist_ok=True)
        bundled.write_text("not executable", encoding="utf-8")
        bundled.chmod(0o644)
        monkeypatch.setattr(cloudflared_module.shutil, "which", lambda _name: None)

        assert resolve_cloudflared_binary(repo_root=tmp_path) is None


class TestPanelBindAndIngressNormalization:
    def test_bind_defaults_and_env_overrides(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert get_panel_bind() == ("127.0.0.1", 8000)

        monkeypatch.setenv("MCS_PANEL_BIND_HOST", "127.0.0.2")
        monkeypatch.setenv("MCS_PANEL_BIND_PORT", "9000")
        assert get_panel_bind() == ("127.0.0.2", 9000)

        monkeypatch.setenv("ONX_PANEL_BIND_PORT", "9005")
        assert get_panel_bind()[1] == 9005

    @pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
    def test_ingress_normalizes_loopback(self, host: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MCS_PANEL_BIND_HOST", host)
        assert panel_ingress_target() == "http://127.0.0.1:8000"

    @pytest.mark.parametrize(
        "host",
        ["0.0.0.0", "::", "::0", "0:0:0:0:0:0:0:0", "", "192.168.1.10"],
    )
    def test_ingress_rejects_non_loopback(self, host: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MCS_PANEL_BIND_HOST", host)
        with pytest.raises(InvalidValueError):
            panel_ingress_target()


# ===========================================================================
# Cloudflare API Client
# ===========================================================================


class TestCloudflareClient:
    @pytest.mark.parametrize(
        "status,expected", [(403, CloudflareAuthError), (502, CloudflareApiError)]
    )
    async def test_sanitized_provider_errors(self, status: int, expected: type[Exception]) -> None:
        reply = _FakeHttpResponse({}, status)
        reply.json = AsyncMock(side_effect=ValueError("private response body"))
        with patch(_PATCH_GET_HTTP_CLIENT) as http:
            http.return_value.request.return_value = reply
            with pytest.raises(expected) as caught:
                await CloudflareClient("fixture").create_named_tunnel("test")
        assert "private response body" not in str(caught.value)

    async def test_partial_dns_failure_compensates_only_new_resources(self) -> None:
        client = AsyncMock(spec=CloudflareClient)
        client.create_named_tunnel.return_value = TunnelProvisionResult("new", "fixture")
        client.create_cname.side_effect = ["created", CloudflareApiError("DNS collision")]
        rules = [{"hostname": "first.example.com"}, {"hostname": "existing.example.com"}]
        with pytest.raises(CloudflareApiError, match="DNS collision"):
            await exposure_commands._provision_named_tunnel(client, "test", rules)
        client.delete_cname.assert_awaited_once_with("first.example.com", "created")
        client.delete_tunnel.assert_awaited_once_with("new")

    async def test_tunnel_ingress_and_cname_requests(self) -> None:
        http = _FakeHttp(
            {"body": {"success": True, "result": [{"id": "acc-1"}]}},
            {"body": {"success": True, "result": {"id": "tun-1", "token": "tok"}}},
            {"body": {"success": True, "result": [{"id": "acc-1"}]}},
            {"body": {"success": True, "result": {}}},
            {"body": {"success": True, "result": [{"id": "zone-1"}]}},
            {"body": {"success": True, "result": {"id": "dns-id"}}},
        )
        with patch(_PATCH_GET_HTTP_CLIENT, return_value=http):
            client = CloudflareClient("tok")
            result = await client.create_named_tunnel(name="onx-panel-x.example.com")
            assert result.tunnel_id == "tun-1"
            assert result.token == "tok"

            await client.configure_ingress(
                "tun-1",
                [
                    {"hostname": "x.example.com", "service": "http://127.0.0.1:8000"},
                    {"service": "http_status:404"},
                ],
            )
            await client.create_cname("panel.example.com", "tun-1")

        ingress_payload = http.calls[3][2]["json"]
        assert ingress_payload["config"]["ingress"][-1] == {"service": "http_status:404"}

        cname_payload = http.calls[5][2]["json"]
        assert cname_payload["type"] == "CNAME"
        assert cname_payload["name"] == "panel.example.com"
        assert cname_payload["content"] == "tun-1.cfargotunnel.com"
        assert cname_payload["proxied"] is True

    @pytest.mark.parametrize(
        "response,expected_exc",
        [
            (
                {
                    "body": {
                        "success": False,
                        "errors": [{"code": 10000, "message": "Authentication error"}],
                    }
                },
                CloudflareAuthError,
            ),
            ({"body": {"success": False, "errors": []}, "status": 401}, CloudflareAuthError),
            (
                {
                    "body": {
                        "success": False,
                        "errors": [{"code": 81044, "message": "Zone not found"}],
                    }
                },
                CloudflareApiError,
            ),
        ],
    )
    async def test_api_error_mapping(self, response: dict, expected_exc: type[Exception]) -> None:
        http = _FakeHttp(response)
        with patch(_PATCH_GET_HTTP_CLIENT, return_value=http), pytest.raises(expected_exc):
            await CloudflareClient("tok").create_named_tunnel(name="onx-panel-x.example.com")


# ===========================================================================
# CloudflaredSupervisor: Token Security, Quick URL, Health Probe, Windows
# ===========================================================================


class TestCloudflaredSupervisor:
    async def test_token_file_mode_never_passes_token_in_argv_and_cleans_up(self) -> None:
        """VULN-118896: uses --token-file (0600 on POSIX), never --token or plaintext argv."""
        captured: list[tuple] = []

        def fake_create(*args, **_kwargs):
            captured.append(args)
            return _mock_subprocess()

        supervisor = CloudflaredSupervisor()
        token = b"plaintext-tunnel-token-do-not-leak"
        with patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=fake_create)):
            await supervisor.start(token)
        try:
            argv = list(captured[0])
            assert Path(argv[0]).name in ("cloudflared", "cloudflared.exe")
            assert argv[1:3] == ["tunnel", "run"]
            assert "--token-file" in argv
            assert "--token" not in argv
            assert token.decode("ascii") not in " ".join(argv)

            token_file = supervisor._token_file
            assert token_file is not None
            assert Path(token_file).exists()
            assert argv[argv.index("--token-file") + 1] == str(token_file)
            if sys.platform != "win32":
                assert Path(token_file).stat().st_mode & 0o777 == 0o600
            assert Path(token_file).read_bytes() == token

            await supervisor.stop()
            assert supervisor._token_file is None
            assert not Path(token_file).exists()
            assert supervisor.status == ExposureStatus.STOPPED
        finally:
            if supervisor.is_running or supervisor._token_file is not None:
                await supervisor.stop()

    async def test_start_token_passes_tunnel_token_strictly_in_env(self) -> None:
        captured_cmds: list[tuple] = []
        captured_envs: list[dict | None] = []

        def fake_create(*args, **kwargs):
            captured_cmds.append(args)
            captured_envs.append(kwargs.get("env"))
            return _mock_subprocess()

        supervisor = CloudflaredSupervisor()
        token = b"eyJhIjoiTestTunnelTokenSecret123456"
        with patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=fake_create)):
            await supervisor.start_token(token)
        try:
            argv = list(captured_cmds[0])
            assert [Path(argv[0]).name, *argv[1:]] == [
                "cloudflared",
                "tunnel",
                "--no-autoupdate",
                "run",
            ]
            assert "--token" not in argv
            assert "--token-file" not in argv
            assert token.decode("utf-8") not in " ".join(argv)
            assert supervisor._token_file is None
            assert captured_envs[0] is not None
            assert captured_envs[0]["TUNNEL_TOKEN"] == token.decode("utf-8")
        finally:
            await supervisor.stop()

    async def test_start_quick_parses_trycloudflare_url_from_stderr(self) -> None:
        captured_cmds: list[tuple] = []
        captured_urls: list[str] = []
        url_ready = asyncio.Event()

        async def _on_url(url: str) -> None:
            captured_urls.append(url)
            url_ready.set()

        proc = _mock_subprocess(
            stderr_lines=[
                b"INF Requesting new quick Tunnel on trycloudflare.com...\n",
                b"INF |  https://gentle-breeze-1234.trycloudflare.com  |\n",
            ]
        )

        def fake_create(*args, **_kwargs):
            captured_cmds.append(args)
            return proc

        supervisor = CloudflaredSupervisor()
        with patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=fake_create)):
            await supervisor.start_quick("http://127.0.0.1:8000", on_url=_on_url)
            await asyncio.wait_for(url_ready.wait(), timeout=1.0)
        try:
            argv = list(captured_cmds[0])
            assert [Path(argv[0]).name, *argv[1:]] == [
                "cloudflared",
                "tunnel",
                "--no-autoupdate",
                "--url",
                "http://127.0.0.1:8000",
            ]
            assert supervisor.quick_url == "https://gentle-breeze-1234.trycloudflare.com"
            assert captured_urls == ["https://gentle-breeze-1234.trycloudflare.com"]
            assert supervisor.status == ExposureStatus.ACTIVE
        finally:
            await supervisor.stop()

    async def test_missing_binary_auth_markers_and_restart_bound(self) -> None:
        # 1. Missing binary sets CLOUDFLARED_NOT_FOUND.
        sup_missing = CloudflaredSupervisor()
        with patch("asyncio.create_subprocess_exec", side_effect=FileNotFoundError("no binary")):
            await sup_missing.start_token(b"eyJhIjoiTestToken")
        assert sup_missing.is_running is False
        assert sup_missing.status == ExposureStatus.ERROR
        assert sup_missing.error_code == "CLOUDFLARED_NOT_FOUND"

        # 2. Stderr auth marker transitions to RECLAIM_REQUIRED.
        sup_auth = CloudflaredSupervisor()
        with patch(
            "asyncio.create_subprocess_exec", new=AsyncMock(return_value=_mock_subprocess())
        ):
            await sup_auth.start(b"tok")
        try:
            reader = AsyncMock()
            reader.readline = AsyncMock(
                side_effect=[
                    b"2026/01/01 ERR failed to connect: Invalid access token\n",
                    b"",
                ]
            )
            await sup_auth._read_stderr(reader)
            assert sup_auth.status == ExposureStatus.RECLAIM_REQUIRED
        finally:
            await sup_auth.stop()

        # 3. Restart bound reached sets ERROR and stop event.
        sup_bound = CloudflaredSupervisor(max_restarts=2, backoff_base=0.01)
        sup_bound._restart_count = 2
        proc = AsyncMock(returncode=1, pid=SAFE_SENTINEL_PID, stderr=None)
        sup_bound._process = proc
        try:
            await sup_bound._handle_process_exit()
            assert sup_bound.status == ExposureStatus.ERROR
            assert sup_bound._stop_event.is_set()
        finally:
            sup_bound._process = None

    @pytest.mark.parametrize("port", [20241, 20242, 20243, 20244, 20245, 39671])
    async def test_health_probe_uses_only_announced_listener(self, port: int) -> None:
        supervisor = CloudflaredSupervisor()
        with patch("asyncio.open_connection", new_callable=AsyncMock) as connect:
            assert not await supervisor._probe_health()
            connect.assert_not_awaited()
            stream = asyncio.StreamReader()
            stream.feed_data(f"INF Starting metrics server on 127.0.0.1:{port}/metrics\n".encode())
            stream.feed_eof()
            await supervisor._read_stderr(stream)
            writer = AsyncMock()
            writer.close = MagicMock()
            writer.write = MagicMock()
            reader = AsyncMock()
            reader.readline.side_effect = [b"HTTP/1.1 503 Not Ready\r\n", b"HTTP/1.1 200 OK\r\n"]
            connect.return_value = reader, writer
            assert not await supervisor._probe_health()
            assert await supervisor._probe_health()
            assert writer.write.call_args.args[0].startswith(b"GET /ready ")
            assert writer.close.call_count == 2
            connect.side_effect = ConnectionRefusedError
            assert not await supervisor._probe_health()
            assert [c.args for c in connect.await_args_list] == [("127.0.0.1", port)] * 3

    async def test_stop_before_restart_blocks_stale_generation(self) -> None:
        seen_statuses: list[ExposureStatus] = []
        active_ev = asyncio.Event()

        async def _on_status(st: ExposureStatus) -> None:
            seen_statuses.append(st)
            if st == ExposureStatus.ACTIVE:
                active_ev.set()

        procs = [
            _mock_subprocess(pid=111, stderr_lines=[b"INF |  https://gen1.trycloudflare.com  |\n"]),
            _mock_subprocess(pid=222, stderr_lines=[b"INF |  https://gen2.trycloudflare.com  |\n"]),
        ]
        supervisor = CloudflaredSupervisor()

        with patch(
            "asyncio.create_subprocess_exec",
            new=AsyncMock(side_effect=lambda *_a, **_k: procs.pop(0)),
        ):
            await supervisor.start_quick("http://127.0.0.1:8000", on_status=_on_status)
            await asyncio.wait_for(active_ev.wait(), timeout=1.0)
            stale_gen = supervisor._run_generation

            await supervisor.stop()
            supervisor._set_status(ExposureStatus.ERROR, "stale", generation=stale_gen)
            assert supervisor.status == ExposureStatus.STOPPED

            active_ev.clear()
            await supervisor.start_quick("http://127.0.0.1:8000", on_status=_on_status)
            await asyncio.wait_for(active_ev.wait(), timeout=1.0)
        try:
            assert ExposureStatus.STOPPED not in seen_statuses
            assert supervisor.quick_url == "https://gen2.trycloudflare.com"
            assert supervisor.status == ExposureStatus.ACTIVE
        finally:
            await supervisor.stop()

    async def test_windows_start_does_not_hang_on_streaming_daemon(self) -> None:
        """ISS-014: on Windows, start() must not block when stdout/stderr never EOF."""
        supervisor = CloudflaredSupervisor()
        proc = AsyncMock()
        proc.pid = 12345
        proc.returncode = None
        proc.wait = AsyncMock(return_value=0)
        proc.terminate = MagicMock()
        proc.kill = MagicMock()

        never_eof = asyncio.Event()

        async def _hang() -> bytes:
            await never_eof.wait()
            return b""

        proc.stdout = AsyncMock(readline=AsyncMock(side_effect=_hang))
        proc.stderr = AsyncMock(readline=AsyncMock(side_effect=_hang))
        token_path = Path(tempfile.gettempdir()) / f"test-cf-hang-{os.getpid()}.token"

        with (
            patch("app.modules.exposure.infrastructure.cloudflared.is_windows", return_value=True),
            patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=proc)),
            patch.object(supervisor, "_write_token_file", return_value=token_path),
            patch.object(supervisor, "_probe_health", new=AsyncMock(return_value=True)),
        ):
            try:
                await asyncio.wait_for(supervisor.start(b"dummy-token"), timeout=2.0)
                assert supervisor.is_running
                assert supervisor._drain_task is not None
                assert not supervisor._drain_task.done()

                await asyncio.wait_for(supervisor.stop(), timeout=2.0)
                assert not supervisor.is_running
                assert supervisor._drain_task is None
            finally:
                never_eof.set()
                token_path.unlink(missing_ok=True)


# ===========================================================================
# Server Cloudflare TCP Commands
# ===========================================================================


class TestServerCloudflareTcpCommands:
    def _patch_boundaries(
        self,
        monkeypatch: pytest.MonkeyPatch,
        client: _FakeCloudflareClient,
        supervisors: dict[str, _FakeServerSupervisor] | None = None,
    ) -> None:
        monkeypatch.setattr(exposure_commands, "CloudflareClient", lambda _tok: client)
        if supervisors is not None:

            def _get_sup(srv_id: str) -> _FakeServerSupervisor:
                if srv_id not in supervisors:
                    supervisors[srv_id] = _FakeServerSupervisor(srv_id)
                return supervisors[srv_id]

            monkeypatch.setattr(exposure_commands, "get_server_cloudflared_supervisor", _get_sup)

    @pytest.mark.parametrize("ack", [None, False])
    async def test_warning_acknowledgment_required(
        self, ack: bool | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await seed_server("srv-w", "WarnSrv", tmp_path / "w", port=25565, status="running")
        client = _FakeCloudflareClient()
        self._patch_boundaries(monkeypatch, client)

        kwargs: dict[str, object] = {
            "server_id": "srv-w",
            "method": "cloudflare_tcp",
            "desired_state": "ENABLED",
            "cloudflare_token": _API_TOKEN,
            "hostname": _HOSTNAME,
        }
        if ack is not None:
            kwargs["acknowledged_warning"] = ack

        with pytest.raises(WarningNotAcknowledgedError) as exc:
            await SetServerExposureHandler(EventBus()).handle(SetServerExposureCommand(**kwargs))
        assert exc.value.code == "WARNING_NOT_ACKNOWLEDGED"
        assert client.create_attempts == 0

    async def test_missing_token_or_hostname_rejected(self, tmp_path: Path) -> None:
        await seed_server("srv-val", "ValSrv", tmp_path / "v", port=25565, status="running")
        bus = EventBus()
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-val")
        )

        with pytest.raises(ValidationError, match="(?i)token is required"):
            await SetServerExposureHandler(bus).handle(
                SetServerExposureCommand(
                    server_id="srv-val",
                    method="cloudflare_tcp",
                    desired_state="ENABLED",
                    cloudflare_token="",
                    hostname=_HOSTNAME,
                    acknowledged_warning=True,
                )
            )

        with pytest.raises(ValidationError, match="(?i)hostname is required"):
            await SetServerExposureHandler(bus).handle(
                SetServerExposureCommand(
                    server_id="srv-val",
                    method="cloudflare_tcp",
                    desired_state="ENABLED",
                    cloudflare_token=_API_TOKEN,
                    hostname="",
                    acknowledged_warning=True,
                )
            )

    async def test_enable_idempotency_token_redaction_disable_reconcile_and_remove(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await seed_server("srv-1", "Survival", tmp_path / "s1", port=25565, status="running")
        client = _FakeCloudflareClient()
        supervisors: dict[str, _FakeServerSupervisor] = {}
        self._patch_boundaries(monkeypatch, client, supervisors)
        bus = EventBus()

        target_res = await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-1")
        )
        assert (target_res.data["service_type"], target_res.data["protocol"]) == ("java", "tcp")

        res = await SetServerExposureHandler(bus).handle(
            SetServerExposureCommand(
                server_id="srv-1",
                method="cloudflare_tcp",
                desired_state="ENABLED",
                cloudflare_token=_API_TOKEN,
                hostname="mc.mydomain.org",
                acknowledged_warning=True,
            )
        )
        assert res.success is True
        assert res.data["cloudflare_tunnel_id"] == "tun-srv-abc"
        assert res.data["has_cloudflare_credentials"] is True
        assert res.data["targets"][0]["public_address"] == "mc.mydomain.org"
        assert client.created_names == ["onx-srv-srv-1"]
        assert client.cnames == [("mc.mydomain.org", "tun-srv-abc")]
        assert supervisors["srv-1"].starts == [_TUNNEL_TOKEN.encode("utf-8")]

        # Query response never exposes token or ciphertext.
        q = await GetServerExposureHandler().handle(GetServerExposureQuery(server_id="srv-1"))
        assert q["has_cloudflare_credentials"] is True
        assert "cloudflare_token" not in q
        assert "token" not in q
        assert "ciphertext" not in str(q)

        # Repeated enable with stored credentials does not mint duplicate tunnel.
        res2 = await EnableServerExposureHandler(bus).handle(
            EnableServerExposureCommand(server_id="srv-1", acknowledged_warning=True)
        )
        assert res2.success is True
        assert client.create_attempts == 1

        # Restart recovery via reconcile restarts stopped supervisor.
        await supervisors["srv-1"].stop()
        assert supervisors["srv-1"].is_running is False
        await ReconcileExposureHandler(bus).handle(ReconcileExposureCommand())
        assert supervisors["srv-1"].is_running is True

        # Disable stops supervisor.
        await DisableServerExposureHandler(bus).handle(
            DisableServerExposureCommand(server_id="srv-1")
        )
        assert supervisors["srv-1"].is_running is False

        # Re-enable then remove exposure cleans up supervisor.
        await EnableServerExposureHandler(bus).handle(
            EnableServerExposureCommand(server_id="srv-1", acknowledged_warning=True)
        )
        assert supervisors["srv-1"].is_running is True
        rem = await RemoveServerExposureHandler(bus).handle(
            RemoveServerExposureCommand(server_id="srv-1")
        )
        assert rem.data["removed"] is True
        assert supervisors["srv-1"].is_running is False

    async def test_reclaim_rotation_degraded_and_provider_errors(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await seed_server("srv-rot", "RotSrv", tmp_path / "rot", port=25565, status="running")
        await seed_server("srv-auth", "AuthSrv", tmp_path / "auth", port=25566, status="running")
        await seed_server("srv-api", "ApiSrv", tmp_path / "api", port=25567, status="running")
        bus = EventBus()

        # 1. Status callbacks (DEGRADED, RECLAIM_REQUIRED) + in-place rotation recovery.
        client = _FakeCloudflareClient()
        supervisors: dict[str, _FakeServerSupervisor] = {}
        self._patch_boundaries(monkeypatch, client, supervisors)

        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-rot")
        )
        await SetServerExposureHandler(bus).handle(
            SetServerExposureCommand(
                server_id="srv-rot",
                method="cloudflare_tcp",
                desired_state="ENABLED",
                cloudflare_token=_API_TOKEN,
                hostname=_HOSTNAME,
                acknowledged_warning=True,
            )
        )
        on_status = supervisors["srv-rot"].last_on_status
        assert on_status is not None

        await on_status(ExposureStatus.DEGRADED)
        assert (
            await GetServerExposureHandler().handle(GetServerExposureQuery(server_id="srv-rot"))
        )["aggregate_status"] == "DEGRADED"

        await on_status(ExposureStatus.RECLAIM_REQUIRED)
        assert (
            await GetServerExposureHandler().handle(GetServerExposureQuery(server_id="srv-rot"))
        )["aggregate_status"] == "RECLAIM_REQUIRED"

        rotated = await SetServerExposureHandler(bus).handle(
            SetServerExposureCommand(
                server_id="srv-rot",
                method="cloudflare_tcp",
                desired_state="ENABLED",
                cloudflare_token=_ROTATION_TOKEN,
                hostname=_HOSTNAME,
                acknowledged_warning=True,
            )
        )
        assert rotated.data["aggregate_status"] == "STARTING"
        assert supervisors["srv-rot"].starts[-1] == _ROTATION_TOKEN.encode("utf-8")
        assert client.create_attempts == 1

        # Invalid replacement token stays RECLAIM_REQUIRED on callback.
        await on_status(ExposureStatus.RECLAIM_REQUIRED)
        assert (
            await GetServerExposureHandler().handle(GetServerExposureQuery(server_id="srv-rot"))
        )["aggregate_status"] == "RECLAIM_REQUIRED"

        # 2. Initial provider auth error -> RECLAIM_REQUIRED.
        self._patch_boundaries(monkeypatch, _FakeCloudflareClient(auth_error=True), supervisors)
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-auth")
        )
        auth_res = await SetServerExposureHandler(bus).handle(
            SetServerExposureCommand(
                server_id="srv-auth",
                method="cloudflare_tcp",
                desired_state="ENABLED",
                cloudflare_token=_API_TOKEN,
                hostname=_HOSTNAME,
                acknowledged_warning=True,
            )
        )
        assert auth_res.data["aggregate_status"] == "RECLAIM_REQUIRED"

        # 3. Provider API 500 -> ERROR / CLOUDFLARE_API_ERROR.
        self._patch_boundaries(monkeypatch, _FakeCloudflareClient(api_error=True), supervisors)
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-api")
        )
        api_res = await SetServerExposureHandler(bus).handle(
            SetServerExposureCommand(
                server_id="srv-api",
                method="cloudflare_tcp",
                desired_state="ENABLED",
                cloudflare_token=_API_TOKEN,
                hostname=_HOSTNAME,
                acknowledged_warning=True,
            )
        )
        assert api_res.data["aggregate_status"] == "ERROR"
        assert api_res.data["targets"][0]["error_code"] == "CLOUDFLARE_API_ERROR"

    async def test_server_isolation_concurrent_enable_and_port_guards(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await seed_server("srv-a", "A", tmp_path / "a", port=25565, status="running")
        await seed_server("srv-b", "B", tmp_path / "b", port=25566, status="running")
        client = _FakeCloudflareClient()
        supervisors: dict[str, _FakeServerSupervisor] = {}
        self._patch_boundaries(monkeypatch, client, supervisors)
        bus = EventBus()

        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-a")
        )
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-b")
        )

        cmd = SetServerExposureCommand(
            server_id="srv-a",
            method="cloudflare_tcp",
            desired_state="ENABLED",
            cloudflare_token=_API_TOKEN,
            hostname="a.example.com",
            acknowledged_warning=True,
        )
        handler = SetServerExposureHandler(bus)
        r1, r2 = await asyncio.gather(handler.handle(cmd), handler.handle(cmd))
        assert r1.success is True and r2.success is True
        assert supervisors["srv-a"].is_running is True
        assert "srv-b" not in supervisors or supervisors["srv-b"].is_running is False

        # Mismatched port and deny-listed port rejected on domain validation.
        exp = ServerExposure(server_id="srv-a", method=ExposureMethod.CLOUDFLARE_TCP)
        with pytest.raises(InvalidValueError):
            exp.validate_target_port(25566, 25565)
        with pytest.raises(InvalidValueError, match="(?i)deny-list"):
            exp.validate_target_port(25575, 25575)


class TestDisabledCloudflareSupervisorStop:
    """A disabled CF-TCP exposure must still stop a running supervisor."""

    async def test_disabled_cf_running_supervisor_stopped_and_detached(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.core.persistence.unit_of_work import UnitOfWork
        from app.modules.exposure.application.commands import routes_detached
        from app.modules.exposure.domain.aggregate import ServerExposureTarget
        from app.modules.exposure.domain.value_objects import DesiredState
        from app.modules.exposure.infrastructure.repository import (
            SQLServerExposureRepository,
        )

        await seed_server("srv-dcf", "DisabledCf", tmp_path / "dcf", port=25565, status="running")
        exp = ServerExposure(
            server_id="srv-dcf",
            method=ExposureMethod.CLOUDFLARE_TCP,
            id="exp-dcf",
            desired_state=DesiredState.DISABLED,
            targets=[
                ServerExposureTarget(
                    id="t-dcf",
                    exposure_id="exp-dcf",
                    local_port=25565,
                    status=ExposureStatus.ACTIVE,
                    public_address="mc.example.com",
                )
            ],
        )
        exp.set_cloudflare_credentials("tun-dcf", b"cf-cipher-dcf")
        async with UnitOfWork() as uow:
            await SQLServerExposureRepository(uow.session).save(exp)
            await uow.commit()

        supervisors: dict[str, _FakeServerSupervisor] = {}
        TestServerCloudflareTcpCommands()._patch_boundaries(
            monkeypatch, _FakeCloudflareClient(), supervisors
        )
        sup = exposure_commands.get_server_cloudflared_supervisor("srv-dcf")
        sup._running = True
        assert await routes_detached("srv-dcf") is False

        res = await DisableServerExposureHandler(EventBus()).handle(
            DisableServerExposureCommand(server_id="srv-dcf")
        )
        assert res.success is True
        assert sup.stops == 1
        assert sup.is_running is False
        assert await routes_detached("srv-dcf") is True

        async with UnitOfWork() as uow:
            saved = await SQLServerExposureRepository(uow.session).get("srv-dcf")
        assert saved is not None
        assert saved.targets[0].status == ExposureStatus.DISABLED
        assert saved.targets[0].error_code is None
        assert saved.targets[0].public_address == "mc.example.com"

        # Idempotent second disable: supervisor already stopped, no re-stop.
        await DisableServerExposureHandler(EventBus()).handle(
            DisableServerExposureCommand(server_id="srv-dcf")
        )
        assert sup.stops == 1


class TestCloudflareSwitchAwayAndPendingReconcile:
    async def test_switch_away_clears_cf_credentials_then_api_token_reprovisions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.exposure.infrastructure.upnp import UPnPResult

        await seed_server("srv-switch", "Switch", tmp_path / "sw", port=25565, status="running")
        client = _FakeCloudflareClient()
        supervisors: dict[str, _FakeServerSupervisor] = {}
        TestServerCloudflareTcpCommands()._patch_boundaries(monkeypatch, client, supervisors)
        bus = EventBus()
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-switch")
        )
        await SetServerExposureHandler(bus).handle(
            SetServerExposureCommand(
                server_id="srv-switch",
                method="cloudflare_tcp",
                desired_state="ENABLED",
                cloudflare_token=_API_TOKEN,
                hostname="mc.switch.example.com",
                acknowledged_warning=True,
            )
        )
        sup = supervisors["srv-switch"]
        assert sup.is_running is True
        assert client.create_attempts == 1

        with patch(
            "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
            AsyncMock(
                return_value=UPnPResult(
                    success=True,
                    external_ip="198.51.100.7",
                    external_port=25565,
                    internal_port=25565,
                )
            ),
        ):
            switched = await SetServerExposureHandler(bus).handle(
                SetServerExposureCommand(
                    server_id="srv-switch", method="port_forward", desired_state="ENABLED"
                )
            )
        assert switched.data["method"] == "port_forward"
        assert switched.data["has_cloudflare_credentials"] is False
        assert sup.is_running is False

        # Switching back with an API token provisions a fresh tunnel.
        delete_mapping = AsyncMock(return_value=True)
        monkeypatch.setattr(exposure_commands.AsyncUPnPService, "delete_mapping", delete_mapping)
        reenabled = await SetServerExposureHandler(bus).handle(
            SetServerExposureCommand(
                server_id="srv-switch",
                method="cloudflare_tcp",
                desired_state="ENABLED",
                cloudflare_token=_API_TOKEN,
                hostname="mc.switch.example.com",
                acknowledged_warning=True,
            )
        )
        delete_mapping.assert_awaited_once()
        assert reenabled.data["has_cloudflare_credentials"] is True
        assert reenabled.data["cloudflare_tunnel_id"] == "tun-srv-abc"
        assert client.create_attempts == 2
        assert sup.is_running is True

    async def test_pending_start_reconcile_does_not_spawn_cloudflare(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.core.persistence.unit_of_work import UnitOfWork
        from app.modules.exposure.domain.aggregate import ServerExposureTarget
        from app.modules.exposure.domain.value_objects import DesiredState
        from app.modules.exposure.infrastructure.repository import (
            SQLServerExposureRepository,
        )

        await seed_server("srv-pendcf", "PendCf", tmp_path / "pcf", port=25565, status="running")
        exp = ServerExposure(
            server_id="srv-pendcf",
            method=ExposureMethod.CLOUDFLARE_TCP,
            id="exp-pendcf",
            desired_state=DesiredState.ENABLED,
            aggregate_status=ExposureStatus.PENDING_START,
            targets=[
                ServerExposureTarget(
                    id="t-pendcf",
                    exposure_id="exp-pendcf",
                    local_port=25565,
                    status=ExposureStatus.PENDING_START,
                )
            ],
        )
        exp.set_cloudflare_credentials("tun-pendcf", b"cipher-pendcf")
        async with UnitOfWork() as uow:
            await SQLServerExposureRepository(uow.session).save(exp)
            await uow.commit()

        supervisors: dict[str, _FakeServerSupervisor] = {}
        TestServerCloudflareTcpCommands()._patch_boundaries(
            monkeypatch, _FakeCloudflareClient(), supervisors
        )
        sup = exposure_commands.get_server_cloudflared_supervisor("srv-pendcf")

        await ReconcileExposureHandler(EventBus()).handle(ReconcileExposureCommand())

        assert sup.starts == []
        assert sup.is_running is False


class TestCloudflaredTokenFileAndRespawn:
    async def test_token_file_in_private_0700_dir_with_0600_contents(self) -> None:
        supervisor = CloudflaredSupervisor(server_id="srv-token-dir")
        token_file = supervisor._write_token_file(b"token-dir-secret")
        try:
            assert token_file.read_bytes() == b"token-dir-secret"
            assert token_file.parent.name == "cloudflared"
            if sys.platform != "win32":
                assert token_file.parent.stat().st_mode & 0o777 == 0o700
                assert token_file.stat().st_mode & 0o777 == 0o600
        finally:
            token_file.unlink(missing_ok=True)

    async def test_token_file_write_failure_leaves_no_file(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        supervisor = CloudflaredSupervisor(server_id="srv-token-fail")
        created: list[Path] = []
        real_mkstemp = cloudflared_module.tempfile.mkstemp

        def _tracking_mkstemp(*args: object, **kwargs: object) -> tuple[int, str]:
            fd, path = real_mkstemp(*args, **kwargs)  # type: ignore[arg-type]
            created.append(Path(path))
            return fd, path

        class _FailingStream:
            def __init__(self, fd: int, _mode: str) -> None:
                self.fd = fd

            def __enter__(self) -> _FailingStream:
                return self

            def __exit__(self, *exc: object) -> bool:
                os.close(self.fd)
                return False

            def write(self, _data: bytes) -> int:
                raise OSError("simulated write failure")

        monkeypatch.setattr(cloudflared_module.tempfile, "mkstemp", _tracking_mkstemp)
        monkeypatch.setattr(os, "fdopen", _FailingStream)
        with pytest.raises(OSError, match="simulated write failure"):
            supervisor._write_token_file(b"token-write-fail")
        assert created and all(not path.exists() for path in created)

    async def test_spawn_failure_deletes_token_file(self) -> None:
        captured_paths: list[str] = []

        def fake_create(*args: object, **_kwargs: object) -> object:
            argv = list(args)  # type: ignore[arg-type]
            captured_paths.append(argv[argv.index("--token-file") + 1])
            raise FileNotFoundError("no binary")

        supervisor = CloudflaredSupervisor()
        with patch(
            "asyncio.create_subprocess_exec", new=AsyncMock(side_effect=fake_create)
        ):
            await supervisor.start(b"spawn-fail-token")
        assert supervisor.is_running is False
        assert supervisor._token_file is None
        assert captured_paths
        assert not Path(captured_paths[0]).exists()

    @pytest.mark.parametrize(
        "interrupt", ["stop-event", "generation"], ids=["stop-event", "generation"]
    )
    async def test_stop_during_respawn_prevents_spawn_after_backoff(
        self, interrupt: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Windows exits immediately; exercise the respawn policy on every runner.
        monkeypatch.setattr(cloudflared_module, "is_windows", lambda: False)
        supervisor = CloudflaredSupervisor(backoff_base=0.05)
        supervisor._mode = "token_file"
        supervisor._token_secret = b"respawn-token"
        supervisor._status = ExposureStatus.STARTING
        supervisor._run_generation = 7
        spawn = AsyncMock(return_value=True)
        supervisor._spawn = spawn  # type: ignore[method-assign]
        try:
            async with supervisor._lifecycle_lock:
                task = asyncio.create_task(supervisor._handle_process_exit(7))
                await asyncio.sleep(0.15)
                assert not task.done()
                if interrupt == "stop-event":
                    supervisor._stop_event.set()
                else:
                    supervisor._run_generation += 1
            await asyncio.wait_for(task, timeout=2.0)
        finally:
            supervisor._stop_event.set()
            supervisor._process = None
        spawn.assert_not_awaited()


class TestDelayedCloudflareSupersession:
    async def test_disable_before_release_compensates_tunnel_and_dns(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.core.persistence.unit_of_work import UnitOfWork
        from app.modules.exposure.domain.value_objects import DesiredState
        from app.modules.exposure.infrastructure.repository import (
            SQLServerExposureRepository,
        )

        await seed_server(
            "srv-dcf-delay", "CfDelay", tmp_path / "dcfd", port=25565, status="running"
        )
        client = _FakeCloudflareClient()
        started, release = asyncio.Event(), asyncio.Event()
        real_create = client.create_named_tunnel

        async def blocking_create(name: str) -> TunnelProvisionResult:
            started.set()
            await release.wait()
            return await real_create(name)

        client.create_named_tunnel = blocking_create  # type: ignore[method-assign]
        supervisors: dict[str, _FakeServerSupervisor] = {}
        TestServerCloudflareTcpCommands()._patch_boundaries(monkeypatch, client, supervisors)
        bus = EventBus()
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-dcf-delay")
        )

        res = await SetServerExposureHandler(bus).handle(
            SetServerExposureCommand(
                server_id="srv-dcf-delay",
                method="cloudflare_tcp",
                desired_state="ENABLED",
                cloudflare_token=_API_TOKEN,
                hostname="mc.delay.example.com",
                acknowledged_warning=True,
            )
        )
        assert started.is_set() and not release.is_set()
        dis = await DisableServerExposureHandler(bus).handle(
            DisableServerExposureCommand(server_id="srv-dcf-delay")
        )
        assert dis.data["desired_state"] == "DISABLED"
        release.set()
        for _ in range(200):
            if client.deleted_tunnels:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)

        assert res.success is True
        assert client.deleted_tunnels == ["tun-srv-abc"]
        assert client.deleted_cnames == [("mc.delay.example.com", "dns-srv-1")]
        async with UnitOfWork() as uow:
            saved = await SQLServerExposureRepository(uow.session).get("srv-dcf-delay")
        assert saved is not None
        assert saved.desired_state == DesiredState.DISABLED
        assert saved.cloudflare_tunnel_id is None
        assert saved.targets[0].status == ExposureStatus.DISABLED

    async def test_rollback_api_error_after_disable_never_resurrects_server(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.core.persistence.unit_of_work import UnitOfWork
        from app.modules.exposure.domain.value_objects import DesiredState
        from app.modules.exposure.infrastructure.repository import (
            SQLServerExposureRepository,
        )

        await seed_server(
            "srv-dcf-rberr", "CfRbErr", tmp_path / "dcfrb", port=25565, status="running"
        )
        client = _FakeCloudflareClient()
        started, release = asyncio.Event(), asyncio.Event()
        rollback_attempted = asyncio.Event()
        real_create = client.create_named_tunnel

        async def blocking_create(name: str) -> TunnelProvisionResult:
            started.set()
            await release.wait()
            return await real_create(name)

        async def failing_delete_cname(_hostname: str, _record_id: str) -> None:
            rollback_attempted.set()
            raise CloudflareApiError("transient delete_cname failure")

        client.create_named_tunnel = blocking_create  # type: ignore[method-assign]
        client.delete_cname = failing_delete_cname  # type: ignore[method-assign]
        supervisors: dict[str, _FakeServerSupervisor] = {}
        TestServerCloudflareTcpCommands()._patch_boundaries(monkeypatch, client, supervisors)
        bus = EventBus()
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-dcf-rberr")
        )

        await SetServerExposureHandler(bus).handle(
            SetServerExposureCommand(
                server_id="srv-dcf-rberr",
                method="cloudflare_tcp",
                desired_state="ENABLED",
                cloudflare_token=_API_TOKEN,
                hostname="mc.rberr.example.com",
                acknowledged_warning=True,
            )
        )
        assert started.is_set() and not release.is_set()
        await DisableServerExposureHandler(bus).handle(
            DisableServerExposureCommand(server_id="srv-dcf-rberr")
        )
        release.set()
        await asyncio.wait_for(rollback_attempted.wait(), timeout=2.0)
        for _ in range(100):
            if client.deleted_tunnels:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)

        assert client.deleted_tunnels == ["tun-srv-abc"]
        async with UnitOfWork() as uow:
            saved = await SQLServerExposureRepository(uow.session).get("srv-dcf-rberr")
        assert saved is not None
        assert saved.desired_state == DesiredState.DISABLED
        assert saved.targets[0].status == ExposureStatus.DISABLED
        assert saved.targets[0].error_code is None
