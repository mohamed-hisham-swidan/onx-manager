"""Panel exposure tests: API auth, Cloudflare modes/reclaim/restart, Playit HTTP, and UPnP."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.config import init_active_panel_bind
from app.core.event_bus import EventBus
from app.core.persistence.db import database
from app.core.persistence.unit_of_work import UnitOfWork
from app.core.settings_store import get_live_settings
from app.core.settings_store import update_settings as update_settings_store
from app.modules.auth.domain.aggregate import AccessMode
from app.modules.auth.infrastructure.repository import SQLSystemStateRepository
from app.modules.exposure.application import commands as exposure_commands
from app.modules.exposure.application.commands import (
    ReconcileExposureCommand,
    ReconcileExposureHandler,
    SetPanelExposureCommand,
    SetPanelExposureHandler,
    _panel_payload,
    _persist_panel_status,
    reconcile_panel_exposure_on_startup,
)
from app.modules.exposure.application.queries import (
    GetPanelExposureHandler,
    GetPanelExposureQuery,
)
from app.modules.exposure.domain.aggregate import PanelExposure
from app.modules.exposure.domain.value_objects import (
    DesiredState,
    ExposureStatus,
    PanelExposureMethod,
)
from app.modules.exposure.infrastructure.cloudflare import (
    CloudflareAuthError,
    TunnelProvisionResult,
)
from app.modules.exposure.infrastructure.cloudflared import (
    CloudflaredSupervisor,
    get_cloudflared_supervisor,
    reset_cloudflared_supervisor,
)
from app.modules.exposure.infrastructure.playit_agent import (
    get_playit_supervisor,
    reset_playit_supervisor,
)
from app.modules.exposure.infrastructure.playit_api import (
    PlayitAllocationFullError,
    PlayitRundataDto,
    PlayitTunnelDto,
)
from app.modules.exposure.infrastructure.repository import (
    SQLHostAgentRepository,
    SQLPanelExposureRepository,
)
from app.modules.exposure.infrastructure.upnp import UPnPResult
from app.modules.storage.encryption import build_backup_encryption
from tests.helpers import (
    open_test_client,
    seed_api_key,
    seed_server,
    seed_system_state,
    seed_user,
)

_HOSTNAME = "panel.example.com"
_API_TOKEN = "cf-api-token-abcdef123456"
_TUNNEL_TOKEN = "provisioned-tunnel-token-xyz"
_ROTATION_TOKEN = "replacement-tunnel-token-rotate-123"
_INVALID_ROTATION_TOKEN = "replacement-tunnel-token-invalid-999"


class FakeCloudflareClient:
    """Fake of the external Cloudflare HTTPS API boundary."""

    def __init__(self, *, auth_error: bool = False) -> None:
        self._auth_error = auth_error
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
        self.created_names.append(name)
        return TunnelProvisionResult(tunnel_id="tun-abc", token=_TUNNEL_TOKEN)

    async def configure_ingress(self, tunnel_id: str, ingress: list[dict[str, str]]) -> None:
        self.ingresses.append((tunnel_id, ingress))

    async def create_cname(self, hostname: str, tunnel_id: str) -> str:
        self.cnames.append((hostname, tunnel_id))
        return "dns-1"

    async def delete_tunnel(self, tunnel_id: str) -> None:
        self.deleted_tunnels.append(tunnel_id)

    async def delete_cname(self, hostname: str, record_id: str) -> None:
        self.deleted_cnames.append((hostname, record_id))


class FakeCloudflaredSupervisor:
    """Fake of the cloudflared subprocess boundary supporting named, token, and quick modes."""

    def __init__(self, *, quick_url: str = "https://preview-test-123.trycloudflare.com") -> None:
        self.stops = 0
        self.starts: list[bytes] = []
        self.token_env_starts: list[bytes] = []
        self.quick_starts: list[str] = []
        self._running = False
        self.status = ExposureStatus.STOPPED
        self.quick_url: str | None = None
        self.error_code: str | None = None
        self.error_message: str | None = None
        self._resolved_quick_url = quick_url
        self.last_on_status = None

    @property
    def is_running(self) -> bool:
        return self._running

    async def start(self, token: bytes, *, on_status=None) -> None:
        self.starts.append(token)
        self.last_on_status = on_status
        self._running = True
        self.status = ExposureStatus.STARTING

    async def start_token(self, token: bytes, *, on_status=None) -> None:
        self.token_env_starts.append(token)
        self._running = True
        self.status = ExposureStatus.ACTIVE
        if on_status is not None:
            # Mirror the real supervisor: status callbacks are dispatched as
            # background tasks, never awaited inline on the caller's task.
            asyncio.create_task(on_status(ExposureStatus.ACTIVE))

    async def start_quick(self, local_url: str, *, on_status=None, on_url=None) -> None:
        self.quick_starts.append(local_url)
        self._running = True
        self.quick_url = self._resolved_quick_url
        self.status = ExposureStatus.ACTIVE
        if on_url is not None:
            asyncio.create_task(on_url(self._resolved_quick_url))
        if on_status is not None:
            asyncio.create_task(on_status(ExposureStatus.ACTIVE))

    async def stop(self) -> None:
        self.stops += 1
        self._running = False
        self.status = ExposureStatus.STOPPED


@pytest.fixture
def key_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    path = str(tmp_path / "backup_encryption_key.bin")
    monkeypatch.setenv("MCS_BACKUP_ENCRYPTION_KEY_PATH", path)
    return path


@pytest.fixture(autouse=True)
async def _isolate_panel_exposure(key_path: str, monkeypatch: pytest.MonkeyPatch):
    _ = key_path
    monkeypatch.delenv("MCS_PANEL_BIND_HOST", raising=False)
    monkeypatch.delenv("MCS_PANEL_BIND_PORT", raising=False)
    monkeypatch.delenv("ONX_PANEL_BIND_HOST", raising=False)
    monkeypatch.delenv("ONX_PANEL_BIND_PORT", raising=False)
    init_active_panel_bind("127.0.0.1", 8000)

    await get_cloudflared_supervisor().stop()
    await get_playit_supervisor().stop()
    reset_cloudflared_supervisor()
    reset_playit_supervisor()
    killed_pids: set[int] = set()

    def _fake_kill(pid: int, sig: int) -> None:
        if sig == 0:
            if pid in killed_pids:
                raise ProcessLookupError(pid)
            return
        killed_pids.add(pid)

    with (
        patch("os.kill", side_effect=_fake_kill),
        patch("os.killpg", create=True),
        patch("os.getpgid", return_value=99999, create=True),
    ):
        yield
        await get_cloudflared_supervisor().stop()
        await get_playit_supervisor().stop()
    reset_cloudflared_supervisor()
    reset_playit_supervisor()


def _patch_cloudflare_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    client: FakeCloudflareClient,
    supervisor: FakeCloudflaredSupervisor,
) -> None:
    monkeypatch.setattr(exposure_commands, "CloudflareClient", lambda _token: client)
    monkeypatch.setattr(exposure_commands, "get_cloudflared_supervisor", lambda: supervisor)


async def _load_panel() -> PanelExposure:
    assert database._session_factory is not None
    async with database._session_factory() as session:
        return await SQLPanelExposureRepository(session).get()


async def _set_panel_reclaim_required() -> None:
    assert database._session_factory is not None
    async with database._session_factory() as session:
        repo = SQLPanelExposureRepository(session)
        panel = await repo.get()
        panel.set_status(ExposureStatus.RECLAIM_REQUIRED)
        panel.set_error("RECLAIM_REQUIRED", "cloudflared reported an invalid/revoked tunnel token")
        await repo.save(panel)
        await session.commit()


async def _seed_claimed_agent() -> None:
    ciphertext = exposure_commands._panel_encryption().encrypt(b"valid-agent-secret")
    async with UnitOfWork() as uow:
        repo = SQLHostAgentRepository(uow.session)
        agent = await repo.get()
        agent.store_secret(ciphertext)
        await repo.save(agent)
        await uow.commit()


def _mock_playit_subprocess(pid: int = 99999) -> AsyncMock:
    proc = AsyncMock()
    proc.pid = pid
    proc.returncode = None
    proc.wait = AsyncMock(return_value=0)
    proc.terminate = MagicMock()
    proc.kill = MagicMock()
    proc.stdout = AsyncMock(readline=AsyncMock(return_value=b""))
    proc.stderr = AsyncMock(readline=AsyncMock(return_value=b""))
    return proc


# ===========================================================================
# Panel Exposure API: Auth, Validation, and End-to-End Flows
# ===========================================================================


class TestPanelExposureApi:
    @pytest.mark.parametrize(
        "role,permissions",
        [
            ("admin", ["exposure.panel.manage"]),
            ("admin", ["admin:full"]),
            ("member", ["server:read"]),
        ],
    )
    async def test_non_owner_denied_even_with_panel_or_admin_full_permission(
        self, role: str, permissions: list[str]
    ) -> None:
        """Decision 4: panel exposure endpoints are strictly owner-only."""
        await seed_system_state()
        await seed_user("u-non-owner", "nonowner", role=role)
        header = await seed_api_key("u-non-owner", permissions)

        async with open_test_client() as client:
            assert (await client.get("/api/v1/exposure/panel", headers=header)).status_code == 403
            resp = await client.put(
                "/api/v1/exposure/panel",
                json={"method": "cloudflare_tunnel", "desired_state": "ENABLED"},
                headers=header,
            )
            assert resp.status_code == 403

    async def test_named_cloudflare_roundtrip_idempotency_and_validation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await seed_system_state()
        await seed_user("u-owner", "owner", role="owner")
        owner = await seed_api_key("u-owner", ["admin:full", "global:*"])

        cf_client = FakeCloudflareClient()
        supervisor = FakeCloudflaredSupervisor()
        _patch_cloudflare_boundaries(monkeypatch, cf_client, supervisor)

        async with open_test_client() as ac:
            initial = await ac.get("/api/v1/exposure/panel", headers=owner)
            assert initial.status_code == 200
            assert initial.json()["method"] == "none"

            # Named mode requires both token and hostname.
            missing_both = await ac.put(
                "/api/v1/exposure/panel",
                json={"method": "cloudflare_tunnel", "desired_state": "ENABLED"},
                headers=owner,
            )
            assert missing_both.status_code == 422

            missing_host = await ac.put(
                "/api/v1/exposure/panel",
                json={
                    "method": "cloudflare_tunnel",
                    "desired_state": "ENABLED",
                    "cloudflare_token": _API_TOKEN,
                },
                headers=owner,
            )
            assert missing_host.status_code == 422

            # Enable succeeds without leaking token.
            payload = {
                "method": "cloudflare_tunnel",
                "desired_state": "ENABLED",
                "cloudflare_token": _API_TOKEN,
                "hostname": _HOSTNAME,
            }
            enabled = await ac.put("/api/v1/exposure/panel", json=payload, headers=owner)
            assert enabled.status_code == 200
            data = enabled.json()
            assert data["method"] == "cloudflare_tunnel"
            assert data["desired_state"] == "ENABLED"
            assert data["status"] == "STARTING"
            assert data["cloudflare_tunnel_id"] == "tun-abc"
            assert data["public_address"] == _HOSTNAME
            assert "token" not in data
            assert _API_TOKEN not in enabled.text
            assert _TUNNEL_TOKEN not in enabled.text
            assert cf_client.create_attempts == 1
            assert len(supervisor.starts) == 1

            # Idempotent re-issue does not re-provision.
            reissue = await ac.put("/api/v1/exposure/panel", json=payload, headers=owner)
            assert reissue.status_code == 200
            assert cf_client.create_attempts == 1

            # Disable stops supervisor and clears credentials.
            disabled = await ac.put(
                "/api/v1/exposure/panel",
                json={"method": "cloudflare_tunnel", "desired_state": "DISABLED"},
                headers=owner,
            )
            assert disabled.status_code == 200
            ddata = disabled.json()
            assert ddata["status"] == "DISABLED"
            assert ddata["cloudflare_tunnel_id"] is None
            assert ddata["public_address"] is None
            assert supervisor.stops == 1

    async def test_modern_token_and_quick_modes_api_never_leak_secret(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await seed_system_state()
        await seed_user("u-owner", "owner", role="owner")
        owner = await seed_api_key("u-owner", ["admin:full", "global:*"])

        sup = FakeCloudflaredSupervisor(quick_url="https://api-quick.trycloudflare.com")
        _patch_cloudflare_boundaries(monkeypatch, FakeCloudflareClient(), sup)

        async with open_test_client() as ac:
            secret_tok = "eyJhIjoiSuperSecretApiTunnelToken987654"
            resp = await ac.put(
                "/api/v1/exposure/panel",
                json={
                    "method": "cloudflare_tunnel",
                    "desired_state": "ENABLED",
                    "cloudflare_mode": "token",
                    "cloudflare_token": secret_tok,
                },
                headers=owner,
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["cloudflare_mode"] == "token"
            assert body["token_configured"] is True
            assert body["ephemeral"] is False
            assert body["status"] == "ACTIVE"
            assert secret_tok not in resp.text

            get_resp = await ac.get("/api/v1/exposure/panel", headers=owner)
            assert get_resp.status_code == 200
            assert get_resp.json()["token_configured"] is True
            assert secret_tok not in get_resp.text

            quick_resp = await ac.put(
                "/api/v1/exposure/panel",
                json={
                    "method": "cloudflare_tunnel",
                    "desired_state": "ENABLED",
                    "cloudflare_mode": "quick",
                },
                headers=owner,
            )
            assert quick_resp.status_code == 200
            qbody = quick_resp.json()
            assert qbody["cloudflare_mode"] == "quick"
            assert qbody["ephemeral"] is True
            assert qbody["public_address"] == "https://api-quick.trycloudflare.com"
            assert qbody["status"] == "ACTIVE"

    async def test_playit_http_and_port_forward_api(self) -> None:
        await seed_system_state()
        await seed_user("u-owner", "owner", role="owner")
        owner = await seed_api_key("u-owner", ["admin:full", "global:*"])

        async with open_test_client() as ac:
            with patch(
                "app.modules.exposure.application.commands.get_playit_supervisor",
                return_value=AsyncMock(),
            ):
                resp = await ac.put(
                    "/api/v1/exposure/panel",
                    json={"method": "playit_http", "desired_state": "ENABLED"},
                    headers=owner,
                )
                assert resp.status_code == 200
                data = resp.json()
                assert data["method"] == "playit_http"
                assert data["status"] == "CLAIM_REQUIRED"
                assert data["tls"] is False
                assert data["protocol"] == "http"

            mock_upnp = UPnPResult(
                success=True,
                external_ip="198.51.100.99",
                external_port=8080,
                internal_port=8000,
            )
            with (
                patch(
                    "app.modules.exposure.application.commands.get_active_panel_bind",
                    return_value=("0.0.0.0", 8000),
                ),
                patch(
                    "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
                    AsyncMock(return_value=mock_upnp),
                ),
            ):
                resp2 = await ac.put(
                    "/api/v1/exposure/panel",
                    json={
                        "method": "port_forward",
                        "desired_state": "ENABLED",
                        "external_port": 8080,
                    },
                    headers=owner,
                )
                assert resp2.status_code == 200
                d2 = resp2.json()
                assert d2["method"] == "port_forward"
                assert d2["status"] == "ACTIVE"
                assert d2["public_address"] == "http://198.51.100.99:8080"
                assert d2["external_port"] == 8080

    @pytest.mark.parametrize("bad_port", ["800e", "80.5", "abc", 0, -1, 65536, 3.14, True])
    async def test_strict_external_port_validation_422(self, bad_port: object) -> None:
        await seed_system_state()
        await seed_user("u-owner", "owner", role="owner")
        owner = await seed_api_key("u-owner", ["admin:full", "global:*"])

        async with open_test_client() as ac:
            resp = await ac.put(
                "/api/v1/exposure/panel",
                json={
                    "method": "port_forward",
                    "desired_state": "ENABLED",
                    "external_port": bad_port,
                },
                headers=owner,
            )
            assert resp.status_code == 422


# ===========================================================================
# Panel Cloudflare Commands: Orchestration, Reclaim, Modern Modes, Restart
# ===========================================================================


class TestPanelCloudflareCommands:
    async def test_enable_full_orchestration_encrypts_token_and_never_exposes_it(
        self, key_path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = FakeCloudflareClient()
        supervisor = FakeCloudflaredSupervisor()
        _patch_cloudflare_boundaries(monkeypatch, client, supervisor)
        handler = SetPanelExposureHandler(event_bus=EventBus())

        result = await handler.handle(
            SetPanelExposureCommand(
                method="cloudflare_tunnel",
                desired_state="ENABLED",
                cloudflare_token=_API_TOKEN,
                hostname=_HOSTNAME,
            )
        )
        assert result.success
        assert result.data["status"] == "STARTING"
        assert result.data["cloudflare_tunnel_id"] == "tun-abc"
        assert result.data["public_address"] == _HOSTNAME
        assert "token" not in repr(result.data).lower()
        assert "cloudflare_token_ciphertext" not in result.data

        # Exactly one tunnel, loopback ingress + 404 catch-all, single CNAME.
        assert client.created_names == [f"onx-panel-{_HOSTNAME}"]
        tunnel_id, ingress = client.ingresses[0]
        assert tunnel_id == "tun-abc"
        assert {"hostname": _HOSTNAME, "service": "http://127.0.0.1:8000"} in ingress
        assert {"service": "http_status:404"} in ingress
        assert client.cnames == [(_HOSTNAME, "tun-abc")]
        # Supervisor started with the PROVISIONED tunnel token (never API token).
        assert supervisor.starts == [_TUNNEL_TOKEN.encode("utf-8")]

        # Ciphertext persisted encrypted and round-trips via AES-GCM.
        panel = await _load_panel()
        ct = panel.cloudflare_token_ciphertext
        assert isinstance(ct, bytes)
        assert ct != _TUNNEL_TOKEN.encode("utf-8")
        assert build_backup_encryption(key_path).decrypt(ct) == _TUNNEL_TOKEN.encode("utf-8")

        payload = _panel_payload(panel)
        assert "cloudflare_token_ciphertext" not in payload
        assert _TUNNEL_TOKEN not in repr(payload)

    async def test_auth_error_maps_to_reclaim_required_without_reissue(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = FakeCloudflareClient(auth_error=True)
        supervisor = FakeCloudflaredSupervisor()
        _patch_cloudflare_boundaries(monkeypatch, client, supervisor)

        result = await SetPanelExposureHandler(EventBus()).handle(
            SetPanelExposureCommand(
                method="cloudflare_tunnel",
                desired_state="ENABLED",
                cloudflare_token=_API_TOKEN,
                hostname=_HOSTNAME,
            )
        )
        assert result.success
        assert result.data["status"] == "RECLAIM_REQUIRED"
        assert result.data["error_code"] == "RECLAIM_REQUIRED"
        assert result.data["cloudflare_tunnel_id"] is None
        assert client.create_attempts == 1
        assert supervisor.starts == []

        panel = await _load_panel()
        assert panel.status == ExposureStatus.RECLAIM_REQUIRED
        assert panel.cloudflare_token_ciphertext is None

    async def test_reconcile_restarts_from_ciphertext_and_respects_disable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = FakeCloudflareClient()
        first = FakeCloudflaredSupervisor()
        _patch_cloudflare_boundaries(monkeypatch, client, first)
        set_handler = SetPanelExposureHandler(EventBus())

        await set_handler.handle(
            SetPanelExposureCommand(
                method="cloudflare_tunnel",
                desired_state="ENABLED",
                cloudflare_token=_API_TOKEN,
                hostname=_HOSTNAME,
            )
        )

        # Fresh supervisor simulates app restart: starts from stored ciphertext, no new tunnel.
        second = FakeCloudflaredSupervisor()
        _patch_cloudflare_boundaries(monkeypatch, client, second)
        res = await ReconcileExposureHandler(EventBus()).handle(ReconcileExposureCommand())
        assert res.success
        assert second.starts == [_TUNNEL_TOKEN.encode("utf-8")]
        assert client.create_attempts == 1

        # Disable then reconcile leaves supervisor stopped.
        await set_handler.handle(
            SetPanelExposureCommand(method="cloudflare_tunnel", desired_state="DISABLED")
        )
        second.starts.clear()
        second.stops = 0
        await ReconcileExposureHandler(EventBus()).handle(ReconcileExposureCommand())
        assert second.starts == []
        assert second.stops == 1
        assert (await _load_panel()).status == ExposureStatus.DISABLED

    async def test_reclaim_rotation_in_place_idempotent_and_invalid_token_retry(
        self, key_path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = FakeCloudflareClient()
        supervisor = FakeCloudflaredSupervisor()
        _patch_cloudflare_boundaries(monkeypatch, client, supervisor)
        handler = SetPanelExposureHandler(EventBus())

        await handler.handle(
            SetPanelExposureCommand(
                method="cloudflare_tunnel",
                desired_state="ENABLED",
                cloudflare_token=_API_TOKEN,
                hostname=_HOSTNAME,
            )
        )
        old_ct = (await _load_panel()).cloudflare_token_ciphertext
        await _set_panel_reclaim_required()

        rotation_cmd = SetPanelExposureCommand(
            method="cloudflare_tunnel",
            desired_state="ENABLED",
            cloudflare_token=_ROTATION_TOKEN,
            hostname=_HOSTNAME,
        )
        rotated = await handler.handle(rotation_cmd)
        assert rotated.success
        assert rotated.data["status"] == "STARTING"
        assert rotated.data["error_code"] is None
        assert rotated.data["cloudflare_tunnel_id"] == "tun-abc"
        assert _ROTATION_TOKEN not in repr(rotated.data)
        assert client.create_attempts == 1  # No duplicate tunnel minted.
        assert supervisor.stops == 1
        assert supervisor.starts == [
            _TUNNEL_TOKEN.encode("utf-8"),
            _ROTATION_TOKEN.encode("utf-8"),
        ]

        new_ct = (await _load_panel()).cloudflare_token_ciphertext
        assert new_ct is not None and new_ct != old_ct
        assert build_backup_encryption(key_path).decrypt(new_ct) == _ROTATION_TOKEN.encode("utf-8")

        # Repeated identical rotation after leaving RECLAIM_REQUIRED is a no-op.
        starts_before = list(supervisor.starts)
        await handler.handle(rotation_cmd)
        assert supervisor.starts == starts_before
        assert (await _load_panel()).cloudflare_token_ciphertext == new_ct

        # Invalid replacement token: supervisor auth feedback re-persists RECLAIM_REQUIRED.
        await _set_panel_reclaim_required()
        await handler.handle(
            SetPanelExposureCommand(
                method="cloudflare_tunnel",
                desired_state="ENABLED",
                cloudflare_token=_INVALID_ROTATION_TOKEN,
                hostname=_HOSTNAME,
            )
        )
        assert supervisor.starts[-1] == _INVALID_ROTATION_TOKEN.encode("utf-8")
        await _persist_panel_status(ExposureStatus.RECLAIM_REQUIRED)
        panel = await _load_panel()
        assert panel.status == ExposureStatus.RECLAIM_REQUIRED
        assert panel.cloudflare_tunnel_id == "tun-abc"
        assert client.create_attempts == 1

    async def test_modern_token_and_quick_modes_skip_api_calls(
        self, key_path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = FakeCloudflareClient()
        supervisor = FakeCloudflaredSupervisor(
            quick_url="https://quick-demo-panel.trycloudflare.com"
        )
        _patch_cloudflare_boundaries(monkeypatch, client, supervisor)
        monkeypatch.setenv("ONX_PANEL_BIND_HOST", "0.0.0.0")
        handler = SetPanelExposureHandler(EventBus())

        tunnel_token = "eyJhIjoiTestPermanentTunnelToken12345"
        res = await handler.handle(
            SetPanelExposureCommand(
                method="cloudflare_tunnel",
                desired_state="ENABLED",
                cloudflare_mode="token",
                cloudflare_token=tunnel_token,
            )
        )
        assert res.success
        assert res.data["status"] == "ACTIVE"
        assert res.data["has_cloudflare_credentials"] is True
        assert res.data["ephemeral"] is False
        assert tunnel_token not in repr(res.data)
        assert client.create_attempts == 0
        assert supervisor.token_env_starts == [tunnel_token.encode("utf-8")]

        panel = await _load_panel()
        assert panel.cloudflare_tunnel_id == "token"
        assert build_backup_encryption(key_path).decrypt(
            panel.cloudflare_token_ciphertext
        ) == tunnel_token.encode("utf-8")

        # Quick mode requires zero inputs and captures ephemeral URL.
        qres = await handler.handle(
            SetPanelExposureCommand(
                method="cloudflare_tunnel",
                desired_state="ENABLED",
                cloudflare_mode="quick",
            )
        )
        assert qres.success
        assert qres.data["ephemeral"] is True
        assert qres.data["public_address"] == "https://quick-demo-panel.trycloudflare.com"
        assert qres.data["security_advisory"] is None
        assert supervisor.quick_starts == ["http://127.0.0.1:8000"]
        assert client.create_attempts == 0

        off = await handler.handle(SetPanelExposureCommand(method="none", desired_state="DISABLED"))
        assert off.data["status"] == "DISABLED"
        assert supervisor.stops >= 1

    async def test_quick_tunnel_restart_does_not_get_stuck_stopped_and_captures_new_url(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression: restarting Quick Tunnel with real CloudflaredSupervisor must not let
        the prior run's stop/exit overwrite DB status to STOPPED."""
        supervisor = CloudflaredSupervisor(health_interval=0.05, backoff_base=0.01)
        monkeypatch.setattr(
            exposure_commands, "CloudflareClient", lambda _t: FakeCloudflareClient()
        )
        monkeypatch.setattr(exposure_commands, "get_cloudflared_supervisor", lambda: supervisor)

        procs: list[AsyncMock] = []

        def _make_proc(pid: int, url: str):
            proc = AsyncMock()
            proc.pid = pid
            proc.returncode = None
            stopped_ev = asyncio.Event()

            async def _wait():
                await stopped_ev.wait()
                return proc.returncode if proc.returncode is not None else 0

            def _terminate():
                proc.returncode = -15
                stopped_ev.set()

            proc.wait = AsyncMock(side_effect=_wait)
            proc.terminate = MagicMock(side_effect=_terminate)
            proc.kill = MagicMock(side_effect=_terminate)

            err_lines = [
                b"INF Requesting new quick Tunnel on trycloudflare.com...\n",
                f"INF |  {url}  |\n".encode(),
            ]

            async def _readline_out():
                await stopped_ev.wait()
                return b""

            async def _readline_err():
                if err_lines:
                    return err_lines.pop(0)
                await stopped_ev.wait()
                return b""

            proc.stdout = AsyncMock(readline=AsyncMock(side_effect=_readline_out))
            proc.stderr = AsyncMock(readline=AsyncMock(side_effect=_readline_err))
            procs.append(proc)
            return proc

        urls = [
            (101, "https://first-quick-101.trycloudflare.com"),
            (202, "https://second-quick-202.trycloudflare.com"),
        ]

        async def _fake_exec(*_args, **_kwargs):
            pid, url = urls.pop(0)
            return _make_proc(pid, url)

        handler = SetPanelExposureHandler(EventBus())
        with (
            patch(
                "app.modules.exposure.infrastructure.cloudflared.os.killpg",
                side_effect=lambda pgid, _sig: [p.terminate() for p in procs if p.pid == pgid],
                create=True,
            ),
            patch(
                "app.modules.exposure.infrastructure.cloudflared.os.getpgid",
                side_effect=lambda pid: pid,
                create=True,
            ),
            patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=_fake_exec)),
        ):
            try:
                first = await handler.handle(
                    SetPanelExposureCommand(
                        method="cloudflare_tunnel",
                        desired_state="ENABLED",
                        cloudflare_mode="quick",
                    )
                )
                assert first.data["status"] == "ACTIVE"
                assert first.data["public_address"] == "https://first-quick-101.trycloudflare.com"

                restarted = await handler.handle(
                    SetPanelExposureCommand(
                        method="cloudflare_tunnel",
                        desired_state="ENABLED",
                        cloudflare_mode="quick",
                    )
                )
                assert restarted.data["status"] == "ACTIVE"
                assert (
                    restarted.data["public_address"] == "https://second-quick-202.trycloudflare.com"
                )

                # Yield to let any pending background callbacks settle.
                await asyncio.sleep(0)
                panel = await _load_panel()
                assert panel.status == ExposureStatus.ACTIVE
                assert panel.public_address == "https://second-quick-202.trycloudflare.com"
                assert procs[0].returncode is not None

                async with UnitOfWork() as uow:
                    sys_state = await SQLSystemStateRepository(uow.session).get()
                    assert sys_state.access_mode == AccessMode.GLOBAL
            finally:
                await supervisor.stop()

    async def test_quick_tunnel_early_exit_sets_error_not_stopped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Early exit without emitting a URL sets DB status=ERROR with error_message."""
        supervisor = CloudflaredSupervisor(health_interval=0.05, backoff_base=0.01)
        monkeypatch.setattr(
            exposure_commands, "CloudflareClient", lambda _t: FakeCloudflareClient()
        )
        monkeypatch.setattr(exposure_commands, "get_cloudflared_supervisor", lambda: supervisor)

        proc = AsyncMock()
        proc.pid = 303
        proc.returncode = 1
        proc.wait = AsyncMock(return_value=1)
        proc.terminate = MagicMock()
        proc.kill = MagicMock()
        err_lines = [b"ERR failed to register quick tunnel: edge unreachable\n"]
        proc.stdout = AsyncMock(readline=AsyncMock(return_value=b""))
        proc.stderr = AsyncMock(
            readline=AsyncMock(side_effect=lambda: err_lines.pop(0) if err_lines else b"")
        )

        try:
            with patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=proc)):
                res = await SetPanelExposureHandler(EventBus()).handle(
                    SetPanelExposureCommand(
                        method="cloudflare_tunnel",
                        desired_state="ENABLED",
                        cloudflare_mode="quick",
                    )
                )
            assert res.data["status"] == "ERROR"
            assert res.data["public_address"] is None
            assert res.data["error_message"]
            panel = await _load_panel()
            assert panel.status == ExposureStatus.ERROR
            assert panel.error_message
        finally:
            await supervisor.stop()


# ===========================================================================
# Panel Playit HTTP & UPnP Port Forward Commands
# ===========================================================================


class TestPanelPlayitHttpCommands:
    async def test_claimed_adopts_existing_tunnel_without_creating_duplicate(self) -> None:
        await _seed_claimed_agent()
        proc = _mock_playit_subprocess()
        rundata = PlayitRundataDto(
            agent_id="agent-123",
            agent_type="self-managed",
            account_status="ready",
            tunnels=[
                PlayitTunnelDto(
                    id="tun-panel-existing",
                    name="onx-panel-default",
                    display_address="existing-panel.at.ply.gg:8000",
                    port_type="tcp",
                    local_ip="127.0.0.1",
                    local_port=8000,
                )
            ],
        )

        with (
            patch("asyncio.create_subprocess_exec", return_value=proc),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(return_value=rundata),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.create_tunnel"
            ) as mock_create,
        ):
            res = await SetPanelExposureHandler(EventBus()).handle(
                SetPanelExposureCommand(method="playit_http", desired_state="ENABLED")
            )
            assert res.success is True
            assert res.data["status"] == "ACTIVE"
            assert res.data["playit_tunnel_id"] == "tun-panel-existing"
            assert res.data["public_address"] == "http://existing-panel.at.ply.gg:8000"
            assert res.data["protocol"] == "http"
            assert (
                "Playit.gg free tier exposes the panel over raw TCP (HTTP)"
                in res.data["security_advisory"]
            )
            mock_create.assert_not_called()

    async def test_claimed_creates_and_teardown_deletes_remote_tunnel(self) -> None:
        await _seed_claimed_agent()
        proc = _mock_playit_subprocess()
        created = PlayitTunnelDto(
            id="tun-del-123",
            name="onx-panel-default",
            display_address="del-panel.at.ply.gg:8000",
            port_type="tcp",
            local_ip="127.0.0.1",
            local_port=8000,
        )
        handler = SetPanelExposureHandler(EventBus())
        state = {"created": False, "deleted": False}

        async def _fake_rundata(_secret: str) -> PlayitRundataDto:
            if state["deleted"]:
                return PlayitRundataDto("a", "s", "ready", [])
            if state["created"]:
                return PlayitRundataDto("a", "s", "ready", [created])
            return PlayitRundataDto("a", "s", "ready", [])

        async def _fake_create(**_kwargs: object) -> PlayitTunnelDto:
            state["created"] = True
            return created

        async def _fake_delete(_secret: str, _tunnel_id: str) -> bool:
            state["deleted"] = True
            return True

        with (
            patch("asyncio.create_subprocess_exec", return_value=proc),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(side_effect=_fake_rundata),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.create_tunnel",
                AsyncMock(side_effect=_fake_create),
            ) as mock_create,
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.delete_tunnel",
                AsyncMock(side_effect=_fake_delete),
            ) as mock_delete,
        ):
            en = await handler.handle(
                SetPanelExposureCommand(method="playit_http", desired_state="ENABLED")
            )
            assert en.data["status"] == "ACTIVE"
            assert en.data["playit_tunnel_id"] == "tun-del-123"
            assert en.data["public_address"] == "http://del-panel.at.ply.gg:8000"
            mock_create.assert_awaited_once()

            dis = await handler.handle(
                SetPanelExposureCommand(method="playit_http", desired_state="DISABLED")
            )
            assert dis.data["status"] == "DISABLED"
            assert dis.data["playit_tunnel_id"] is None
            assert dis.data["public_address"] is None
            mock_delete.assert_awaited_once_with("valid-agent-secret", "tun-del-123")

    async def test_allocation_full_transitions_to_error_with_error_code(self) -> None:
        await _seed_claimed_agent()
        proc = _mock_playit_subprocess()

        with (
            patch("asyncio.create_subprocess_exec", return_value=proc),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(return_value=PlayitRundataDto("a", "s", "ready", [])),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.create_tunnel",
                AsyncMock(side_effect=PlayitAllocationFullError("Limit reached")),
            ),
        ):
            res = await SetPanelExposureHandler(EventBus()).handle(
                SetPanelExposureCommand(method="playit_http", desired_state="ENABLED")
            )
            assert res.data["status"] == "ERROR"
            assert res.data["error_code"] == "PLAYIT_ALLOCATION_FULL"

    async def test_unclaimed_agent_starts_claim_flow_and_returns_claim_required(self) -> None:
        sup = AsyncMock()
        sup.is_running = True
        sup.status = ExposureStatus.CLAIM_REQUIRED
        sup.claim_url = "https://playit.gg/claim/abc123"
        sup.claim_code = "abc123"

        with patch(
            "app.modules.exposure.application.commands.get_playit_supervisor",
            return_value=sup,
        ):
            res = await SetPanelExposureHandler(EventBus()).handle(
                SetPanelExposureCommand(method="playit_http", desired_state="ENABLED")
            )
            assert res.success is True
            assert res.data["status"] == "CLAIM_REQUIRED"
            sup.start.assert_awaited_once()
            assert sup.start.await_args[0][0] is None


class TestPanelPortForwardCommands:
    async def test_loopback_bind_mismatch_persists_until_restart_and_clears_on_reconcile(
        self,
    ) -> None:
        """Regression F-72B-06: auto-fixing settings.yaml must not report ACTIVE until restart."""
        init_active_panel_bind("127.0.0.1", 8000)
        bus = EventBus()
        handler = SetPanelExposureHandler(bus)
        cmd = SetPanelExposureCommand(
            method="port_forward", desired_state="ENABLED", external_port=8080
        )

        # First attempt auto-fixes settings.yaml to 0.0.0.0 but returns BIND_MISMATCH.
        res1 = await handler.handle(cmd)
        assert res1.data["status"] == "ERROR"
        assert res1.data["error_code"] == "BIND_MISMATCH"
        assert res1.data["auto_fixed"] is True
        assert "bound to loopback" in res1.data["error_message"]
        assert "0.0.0.0" in res1.data["fix_hint"]
        assert "config/settings.yaml" in res1.data["fix_hint"]
        assert res1.data["public_address"] is None
        assert get_live_settings().panel_bind_host == "0.0.0.0"

        # Repeated attempt in same un-restarted process must still report BIND_MISMATCH.
        res2 = await handler.handle(cmd)
        assert res2.data["status"] == "ERROR"
        assert res2.data["error_code"] == "BIND_MISMATCH"
        assert res2.data["auto_fixed"] is True
        assert res2.data["public_address"] is None

        # Simulate process restart bound to 0.0.0.0 -> startup reconcile clears mismatch.
        init_active_panel_bind("0.0.0.0", 8000)
        mock_ok = UPnPResult(
            success=True,
            external_ip="203.0.113.42",
            external_port=8080,
            internal_port=8000,
        )
        with patch(
            "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
            AsyncMock(return_value=mock_ok),
        ):
            await reconcile_panel_exposure_on_startup(bus)
            after = await GetPanelExposureHandler().handle(GetPanelExposureQuery())
            assert after["status"] == "ACTIVE"
            assert after["error_code"] is None
            assert after["public_address"] == "http://203.0.113.42:8080"

    @pytest.mark.parametrize("initial_mode", [AccessMode.LOCAL, AccessMode.GLOBAL])
    async def test_enable_success_advisory_and_upgrades_local_to_global(
        self, initial_mode: AccessMode
    ) -> None:
        init_active_panel_bind("0.0.0.0", 8000)
        async with UnitOfWork() as uow:
            state_repo = SQLSystemStateRepository(uow.session)
            state = await state_repo.get()
            state.set_access_mode(initial_mode)
            await state_repo.save(state)
            await uow.commit()

        mock_ok = UPnPResult(
            success=True,
            external_ip="93.184.216.34",
            external_port=8080,
            internal_port=8000,
        )
        with patch(
            "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
            AsyncMock(return_value=mock_ok),
        ):
            result = await SetPanelExposureHandler(EventBus()).handle(
                SetPanelExposureCommand(
                    method="port_forward", desired_state="ENABLED", external_port=8080
                )
            )
            data = result.data
            assert data["status"] == "ACTIVE"
            assert data["public_address"] == "http://93.184.216.34:8080"
            assert data["tls"] is False
            assert data["protocol"] == "http"
            assert data["upnp_last_result"] == "SUCCEEDED"
            assert "unencrypted HTTP" in data["security_advisory"]
            assert "Open self-registration" not in data["security_advisory"]

        async with UnitOfWork() as uow:
            assert (await SQLSystemStateRepository(uow.session).get()).access_mode == (
                AccessMode.GLOBAL
            )

    async def test_deny_list_port_rejected(self) -> None:
        init_active_panel_bind("0.0.0.0", 8000)
        result = await SetPanelExposureHandler(EventBus()).handle(
            SetPanelExposureCommand(
                method="port_forward", desired_state="ENABLED", external_port=25575
            )
        )
        assert result.data["status"] == "ERROR"
        assert result.data["error_code"] == "DENY_LIST_VIOLATION"
        assert "reserved for internal services" in (result.data["error_message"] or "")

    @pytest.mark.parametrize(
        "error_code,external_ip,expected_hint_substr",
        [
            ("UPNP_UNSUPPORTED", None, None),
            ("DOUBLE_NAT_DETECTED", None, None),
            ("CGNAT_DETECTED", "100.64.10.2", "Cloudflare"),
        ],
    )
    async def test_upnp_error_codes_and_cgnat_fix_hint(
        self,
        error_code: str,
        external_ip: str | None,
        expected_hint_substr: str | None,
    ) -> None:
        init_active_panel_bind("0.0.0.0", 8000)
        mock_err = UPnPResult(
            success=False,
            external_ip=external_ip,
            error_code=error_code,
            error_message=f"Simulated {error_code}",
        )
        with patch(
            "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
            AsyncMock(return_value=mock_err),
        ):
            res = await SetPanelExposureHandler(EventBus()).handle(
                SetPanelExposureCommand(
                    method="port_forward", desired_state="ENABLED", external_port=8000
                )
            )
            assert res.data["status"] == "ERROR"
            assert res.data["error_code"] == error_code
            assert res.data["public_address"] is None
            if expected_hint_substr:
                assert expected_hint_substr in (res.data["fix_hint"] or "")

    async def test_disable_and_method_switch_to_none_delete_mapping_and_restore_loopback(
        self,
    ) -> None:
        init_active_panel_bind("0.0.0.0", 8000)
        update_settings_store({"panel_bind_host": "0.0.0.0"})
        async with UnitOfWork() as uow:
            await SQLPanelExposureRepository(uow.session).save(
                PanelExposure(
                    id="default",
                    method=PanelExposureMethod.PORT_FORWARD,
                    desired_state=DesiredState.ENABLED,
                    status=ExposureStatus.ACTIVE,
                    public_address="http://203.0.113.42:8080",
                    external_port=8080,
                    upnp_last_result="SUCCEEDED",
                )
            )
            await uow.commit()

        with patch(
            "app.modules.exposure.application.commands.AsyncUPnPService.delete_mapping",
            AsyncMock(return_value=True),
        ) as mock_del:
            res = await SetPanelExposureHandler(EventBus()).handle(
                SetPanelExposureCommand(method="none", desired_state="DISABLED")
            )
            assert res.data["method"] == "none"
            assert res.data["status"] == "DISABLED"
            assert res.data["public_address"] is None
            mock_del.assert_awaited_once_with(8080, owner="ONX-Manager-Panel")
            assert get_live_settings().panel_bind_host == "127.0.0.1"


class TestStopAllExposuresPanelOutcome:
    """StopAll must disable the panel and stop daemons even with zero server rows."""

    async def _seed_panel(self, panel: PanelExposure) -> None:
        async with UnitOfWork() as uow:
            await SQLPanelExposureRepository(uow.session).save(panel)
            await uow.commit()

    async def test_panel_only_playit_stop_recomputes_idle(self, monkeypatch) -> None:
        await self._seed_panel(PanelExposure(
            id="default", method=PanelExposureMethod.PLAYIT_HTTP,
            desired_state=DesiredState.ENABLED, status=ExposureStatus.ACTIVE,
        ))
        daemon = AsyncMock()
        daemon.is_running = True
        monkeypatch.setattr(exposure_commands, "get_playit_supervisor", lambda: daemon)
        monkeypatch.setattr(
            exposure_commands, "_detach_panel_provider", AsyncMock(return_value=True)
        )
        result = await exposure_commands.StopAllExposuresHandler(EventBus()).handle(
            exposure_commands.StopAllExposuresCommand()
        )
        daemon.stop.assert_awaited_once()
        assert result.data["panel_disabled"] and not result.data["pending"]
        assert (await _load_panel()).desired_state == DesiredState.DISABLED

    async def test_zero_server_rows_still_disables_panel_preserving_cf_credentials(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.api.v1.schemas.exposure import StopAllResponse
        from app.modules.exposure.application.commands import (
            StopAllExposuresCommand,
            StopAllExposuresHandler,
        )

        await self._seed_panel(
            PanelExposure(
                id="default",
                method=PanelExposureMethod.CLOUDFLARE_TUNNEL,
                desired_state=DesiredState.ENABLED,
                status=ExposureStatus.ACTIVE,
                public_address="panel.example.com",
                cloudflare_tunnel_id="tun-preserve",
                cloudflare_token_ciphertext=b"keep-this-ciphertext",
            )
        )
        cf_sup = FakeCloudflaredSupervisor()
        cf_sup._running = True
        monkeypatch.setattr(exposure_commands, "get_cloudflared_supervisor", lambda: cf_sup)
        idle_stop = AsyncMock(return_value=True)
        monkeypatch.setattr(exposure_commands, "_stop_playit_supervisor_if_idle", idle_stop)

        res = await StopAllExposuresHandler(EventBus()).handle(StopAllExposuresCommand())

        assert res.data["disabled_count"] == 0
        assert res.data["panel_disabled"] is True
        assert res.data["pending"] == []
        # Response schema serializes the pending/panel outcome fields.
        assert StopAllResponse(**res.data).panel_disabled is True
        assert cf_sup.stops == 1
        idle_stop.assert_awaited_once_with()
        panel = await _load_panel()
        assert panel.desired_state == DesiredState.DISABLED
        assert panel.status == ExposureStatus.DISABLED
        assert panel.public_address is None
        # StopAll preserves credentials (route #5): only the route is disabled.
        assert panel.cloudflare_tunnel_id == "tun-preserve"
        assert panel.cloudflare_token_ciphertext == b"keep-this-ciphertext"

    async def test_panel_detach_failure_is_pending_and_daemons_still_stopped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.exposure.application.commands import (
            StopAllExposuresCommand,
            StopAllExposuresHandler,
        )

        await self._seed_panel(
            PanelExposure(
                id="default",
                method=PanelExposureMethod.PORT_FORWARD,
                desired_state=DesiredState.ENABLED,
                status=ExposureStatus.ACTIVE,
                public_address="http://203.0.113.42:18080",
                cloudflare_tunnel_id="tun-preserve",
                cloudflare_token_ciphertext=b"keep-this-ciphertext",
                external_port=18080,
                upnp_last_result="SUCCEEDED",
            )
        )
        cf_sup = FakeCloudflaredSupervisor()
        cf_sup._running = True
        monkeypatch.setattr(exposure_commands, "get_cloudflared_supervisor", lambda: cf_sup)
        idle_stop = AsyncMock(return_value=True)
        monkeypatch.setattr(exposure_commands, "_stop_playit_supervisor_if_idle", idle_stop)

        with patch(
            "app.modules.exposure.application.commands.AsyncUPnPService.delete_mapping",
            AsyncMock(return_value=False),
        ):
            res = await StopAllExposuresHandler(EventBus()).handle(StopAllExposuresCommand())

        assert res.data["panel_disabled"] is False
        assert res.data["pending"] == [{"scope": "panel"}]
        assert cf_sup.stops == 1
        idle_stop.assert_awaited_once_with()
        panel = await _load_panel()
        assert panel.desired_state == DesiredState.DISABLED
        assert panel.status == ExposureStatus.ERROR
        assert panel.error_code == "EXPOSURE_TEARDOWN_PENDING"
        assert panel.cloudflare_tunnel_id == "tun-preserve"

    async def test_server_disable_failure_serialized_in_pending(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.api.v1.schemas.exposure import StopAllResponse
        from app.modules.exposure.application.commands import (
            StopAllExposuresCommand,
            StopAllExposuresHandler,
        )
        from app.modules.exposure.domain.aggregate import (
            ServerExposure,
            ServerExposureTarget,
        )
        from app.modules.exposure.domain.value_objects import ExposureMethod
        from app.modules.exposure.infrastructure.repository import (
            SQLServerExposureRepository,
        )

        await seed_server("srv-stopall-fail", "Stop all", None)
        async with UnitOfWork() as uow:
            await SQLServerExposureRepository(uow.session).save(
                ServerExposure(
                    server_id="srv-stopall-fail",
                    method=ExposureMethod.PORT_FORWARD,
                    id="exp-stopall-fail",
                    desired_state=DesiredState.ENABLED,
                    targets=[
                        ServerExposureTarget(
                            id="t-stopall-fail",
                            exposure_id="exp-stopall-fail",
                            local_port=25565,
                            status=ExposureStatus.ACTIVE,
                        )
                    ],
                )
            )
            await uow.commit()

        cf_sup = FakeCloudflaredSupervisor()
        monkeypatch.setattr(exposure_commands, "get_cloudflared_supervisor", lambda: cf_sup)
        monkeypatch.setattr(
            exposure_commands,
            "_stop_playit_supervisor_if_idle",
            AsyncMock(return_value=True),
        )
        monkeypatch.setattr(
            exposure_commands,
            "_disable_server_route",
            AsyncMock(side_effect=RuntimeError("provider boom")),
        )

        res = await StopAllExposuresHandler(EventBus()).handle(StopAllExposuresCommand())

        assert res.data["disabled_count"] == 1
        assert res.data["pending"] == [
            {"server_id": "srv-stopall-fail", "branch_name": "main"}
        ]
        assert res.data["panel_disabled"] is True
        assert StopAllResponse(**res.data).pending == res.data["pending"]


class TestDelayedPanelSupersession:
    """Delayed panel provider I/O must never overwrite a newer Off state."""

    async def test_panel_upnp_disable_before_release_compensates_and_keeps_off(
        self,
    ) -> None:
        started, release = asyncio.Event(), asyncio.Event()
        delete_mock = AsyncMock(return_value=True)

        async def blocking_attempt(*_args: object, **_kwargs: object) -> UPnPResult:
            started.set()
            await release.wait()
            return UPnPResult(
                success=True,
                external_ip="198.51.100.8",
                external_port=18080,
                internal_port=8000,
            )

        with (
            patch.object(
                exposure_commands,
                "get_active_panel_bind",
                return_value=("0.0.0.0", 8000),
            ),
            patch(
                "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
                side_effect=blocking_attempt,
            ),
            patch(
                "app.modules.exposure.application.commands.AsyncUPnPService.delete_mapping",
                delete_mock,
            ),
        ):
            await SetPanelExposureHandler(EventBus()).handle(
                SetPanelExposureCommand(
                    method="port_forward", desired_state="ENABLED", external_port=18080
                )
            )
            assert started.is_set() and not release.is_set()
            dis = await SetPanelExposureHandler(EventBus()).handle(
                SetPanelExposureCommand(method="none", desired_state="DISABLED")
            )
            assert dis.data["desired_state"] == "DISABLED"
            release.set()
            for _ in range(200):
                if delete_mock.await_count:
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.1)

        assert delete_mock.await_count == 1
        assert delete_mock.await_args.args[0] == 18080
        panel = await _load_panel()
        assert panel.desired_state == DesiredState.DISABLED
        assert panel.status == ExposureStatus.DISABLED
        assert panel.public_address is None

    async def test_panel_cf_disable_before_release_compensates_tunnel_and_dns(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = FakeCloudflareClient()
        started, release = asyncio.Event(), asyncio.Event()
        real_create = client.create_named_tunnel

        async def blocking_create(name: str) -> TunnelProvisionResult:
            started.set()
            await release.wait()
            return await real_create(name)

        client.create_named_tunnel = blocking_create  # type: ignore[method-assign]
        sup = FakeCloudflaredSupervisor()
        _patch_cloudflare_boundaries(monkeypatch, client, sup)

        await SetPanelExposureHandler(EventBus()).handle(
            SetPanelExposureCommand(
                method="cloudflare_tunnel",
                desired_state="ENABLED",
                cloudflare_token=_API_TOKEN,
                hostname=_HOSTNAME,
            )
        )
        assert started.is_set() and not release.is_set()
        dis = await SetPanelExposureHandler(EventBus()).handle(
            SetPanelExposureCommand(method="none", desired_state="DISABLED")
        )
        assert dis.data["desired_state"] == "DISABLED"
        release.set()
        for _ in range(200):
            if client.deleted_tunnels:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)

        assert client.deleted_tunnels == ["tun-abc"]
        assert client.deleted_cnames == [(_HOSTNAME, "dns-1")]
        panel = await _load_panel()
        assert panel.desired_state == DesiredState.DISABLED
        assert panel.cloudflare_tunnel_id is None
        assert panel.cloudflare_token_ciphertext is None

    async def test_panel_playit_disable_before_release_compensates_created_tunnel(
        self,
    ) -> None:
        await _seed_claimed_agent()
        proc = _mock_playit_subprocess()
        created = PlayitTunnelDto(
            id="tun-panel-delayed",
            name="onx-panel-default",
            display_address="delayed-panel.at.ply.gg:8000",
            port_type="tcp",
            local_ip="127.0.0.1",
            local_port=8000,
        )
        state = {"created": False, "deleted": False}
        started, release = asyncio.Event(), asyncio.Event()
        deleted: list[str] = []

        async def _fake_rundata(_secret: str) -> PlayitRundataDto:
            if state["deleted"]:
                return PlayitRundataDto("a", "s", "ready", [])
            if state["created"]:
                return PlayitRundataDto("a", "s", "ready", [created])
            return PlayitRundataDto("a", "s", "ready", [])

        async def _fake_create(**_kwargs: object) -> PlayitTunnelDto:
            started.set()
            await release.wait()
            state["created"] = True
            return created

        async def _fake_delete(_secret: str, tunnel_id: str) -> bool:
            deleted.append(tunnel_id)
            state["deleted"] = True
            return True

        handler = SetPanelExposureHandler(EventBus())
        with (
            patch("asyncio.create_subprocess_exec", return_value=proc),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(side_effect=_fake_rundata),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.create_tunnel",
                AsyncMock(side_effect=_fake_create),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.delete_tunnel",
                AsyncMock(side_effect=_fake_delete),
            ),
        ):
            await handler.handle(
                SetPanelExposureCommand(method="playit_http", desired_state="ENABLED")
            )
            assert started.is_set() and not release.is_set()
            dis = await handler.handle(
                SetPanelExposureCommand(method="playit_http", desired_state="DISABLED")
            )
            assert dis.data["desired_state"] == "DISABLED"
            release.set()
            for _ in range(200):
                if deleted:
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.1)

        assert deleted == ["tun-panel-delayed"]
        panel = await _load_panel()
        assert panel.desired_state == DesiredState.DISABLED
        assert panel.playit_tunnel_id is None
        assert panel.public_address is None

    async def test_panel_playit_rollback_error_after_disable_never_resurrects(
        self,
    ) -> None:
        await _seed_claimed_agent()
        proc = _mock_playit_subprocess()
        created = PlayitTunnelDto(
            id="tun-panel-rberr",
            name="onx-panel-default",
            display_address="rberr-panel.at.ply.gg:8000",
            port_type="tcp",
            local_ip="127.0.0.1",
            local_port=8000,
        )
        started, release = asyncio.Event(), asyncio.Event()
        delete_attempted = asyncio.Event()

        async def _fake_create(**_kwargs: object) -> PlayitTunnelDto:
            started.set()
            await release.wait()
            return created

        async def _failing_delete(_secret: str, _tunnel_id: str) -> bool:
            delete_attempted.set()
            raise RuntimeError("transient playit delete failure")

        handler = SetPanelExposureHandler(EventBus())
        with (
            patch("asyncio.create_subprocess_exec", return_value=proc),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(return_value=PlayitRundataDto("a", "s", "ready", [])),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.create_tunnel",
                AsyncMock(side_effect=_fake_create),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.delete_tunnel",
                AsyncMock(side_effect=_failing_delete),
            ),
        ):
            await handler.handle(
                SetPanelExposureCommand(method="playit_http", desired_state="ENABLED")
            )
            assert started.is_set() and not release.is_set()
            await handler.handle(
                SetPanelExposureCommand(method="playit_http", desired_state="DISABLED")
            )
            release.set()
            await asyncio.wait_for(delete_attempted.wait(), timeout=2.0)
            await asyncio.sleep(0.1)

        panel = await _load_panel()
        assert panel.desired_state == DesiredState.DISABLED
        assert panel.status == ExposureStatus.DISABLED
        assert panel.error_code is None

    async def test_stop_all_cloudflared_stop_error_persists_teardown_pending(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.exposure.application.commands import (
            StopAllExposuresCommand,
            StopAllExposuresHandler,
        )

        async with UnitOfWork() as uow:
            await SQLPanelExposureRepository(uow.session).save(
                PanelExposure(
                    id="default",
                    method=PanelExposureMethod.CLOUDFLARE_TUNNEL,
                    desired_state=DesiredState.ENABLED,
                    status=ExposureStatus.ACTIVE,
                    public_address="panel.example.com",
                    cloudflare_tunnel_id="tun-stop-err",
                    cloudflare_token_ciphertext=b"keep-cipher",
                )
            )
            await uow.commit()

        cf_sup = FakeCloudflaredSupervisor()
        cf_sup._running = True
        cf_sup.stop = AsyncMock(side_effect=RuntimeError("kill failed"))  # type: ignore[method-assign]
        monkeypatch.setattr(exposure_commands, "get_cloudflared_supervisor", lambda: cf_sup)
        monkeypatch.setattr(
            exposure_commands, "_stop_playit_supervisor_if_idle", AsyncMock(return_value=True)
        )

        res = await StopAllExposuresHandler(EventBus()).handle(StopAllExposuresCommand())

        assert res.data["panel_disabled"] is False
        assert res.data["pending"] == [{"scope": "panel"}]
        panel = await _load_panel()
        assert panel.desired_state == DesiredState.DISABLED
        assert panel.status == ExposureStatus.ERROR
        assert panel.error_code == "EXPOSURE_TEARDOWN_PENDING"
        assert panel.cloudflare_tunnel_id == "tun-stop-err"
