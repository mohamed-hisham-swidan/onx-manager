"""Playit API client, PlayitAgentSupervisor process lifecycle, and server playit command tests."""

from __future__ import annotations

import asyncio
import copy
import gc
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.modules.exposure.infrastructure.playit_agent as playit_agent_module
from app.core.config import init_active_panel_bind
from app.core.event_bus import EventBus
from app.core.exceptions import ValidationError
from app.core.persistence.unit_of_work import UnitOfWork
from app.modules.exposure.application.commands import (
    DisableServerExposureCommand,
    DisableServerExposureHandler,
    EnableServerExposureCommand,
    EnableServerExposureHandler,
    GenerateClaimCommand,
    GenerateClaimHandler,
    RemoveCredentialsCommand,
    RemoveCredentialsHandler,
    ResetAgentCommand,
    ResetAgentHandler,
    SetPanelExposureCommand,
    SetPanelExposureHandler,
    UpdateExposureTargetCommand,
    UpdateExposureTargetHandler,
    _delete_owned_playit_route,
    _handle_playit_claimed_secret,
    _panel_encryption,
    _persist_playit_status,
    _playit_port_type_matches,
    _playit_supervisor_lock,
    _reconcile_playit_tunnels,
    _start_playit_supervisor_shared,
    _stop_playit_supervisor_if_idle,
    reconcile_orphan_playit_tunnels,
)
from app.modules.exposure.domain.value_objects import (
    AgentProcessStatus,
    ExposureStatus,
    exposure_status_to_process_status,
)
from app.modules.exposure.infrastructure.playit_agent import (
    FileLock,
    PlayitAgentSupervisor,
    PlayitClaimGenerationError,
    _is_pid_alive_and_playit,
    generate_playit_claim_code,
    get_playit_supervisor,
    reset_playit_supervisor,
)
from app.modules.exposure.infrastructure.playit_api import (
    PlayitAllocationFullError,
    PlayitApiClient,
    PlayitApiError,
    PlayitAuthError,
    PlayitRateLimitError,
    PlayitRundataDto,
    PlayitTunnelDto,
)
from app.modules.exposure.infrastructure.repository import (
    SQLHostAgentRepository,
    SQLServerExposureRepository,
)
from tests.helpers import seed_server, simulate_legacy_server_deletion

SAFE_SENTINEL_PID = 99999
SECRET_HEX = "a" * 64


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


@pytest.fixture(autouse=True)
async def _isolate_playit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MCS_BACKUP_ENCRYPTION_KEY_PATH", str(tmp_path / "backup_key.bin"))
    init_active_panel_bind("127.0.0.1", 8000)
    await get_playit_supervisor().stop()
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
        patch("os.getpgid", return_value=SAFE_SENTINEL_PID, create=True),
    ):
        yield
        await get_playit_supervisor().stop()

    reset_playit_supervisor()


async def _seed_claimed_agent() -> None:
    ciphertext = _panel_encryption().encrypt(b"valid-agent-secret")
    async with UnitOfWork() as uow:
        repo = SQLHostAgentRepository(uow.session)
        agent = await repo.get()
        agent.store_secret(ciphertext)
        await repo.save(agent)
        await uow.commit()


def _raw_playit_tunnel(
    tunnel_id: str,
    name: str,
    *,
    local_port: int = 25565,
    address: str | None = None,
    pending: bool = False,
) -> dict:
    raw: dict = {
        "id": tunnel_id,
        "name": name,
        "port_type": "tcp",
        "proto": "tcp",
        "local_ip": "127.0.0.1",
        "local_port": local_port,
        "agent_id": "agent-1",
        "origin": {
            "type": "agent",
            "data": {"agent_id": "agent-1", "local_ip": "127.0.0.1", "local_port": local_port},
        },
    }
    if pending:
        raw.update(
            {
                "is_disabled": True,
                "disabled_reason": "over-port-limit",
                "alloc": {"status": "disabled", "data": {"reason": "over-port-limit"}},
            }
        )
    else:
        addr = address or f"{tunnel_id}.tun.ply.gg"
        raw.update(
            {
                "display_address": addr,
                "assigned_domain": addr,
                "is_disabled": False,
                "alloc": {
                    "status": "allocated",
                    "data": {"assigned_domain": addr, "port_start": 20000, "port_end": 20001},
                },
            }
        )
    return raw


class _RouterResponse:
    def __init__(self, status: int, payload: dict | None = None, text: str = "") -> None:
        self.status = status
        self._payload = payload
        self._text = text

    async def json(self) -> dict:
        return copy.deepcopy(self._payload)

    async def text(self) -> str:
        return self._text


class _RouterContext:
    def __init__(self, response: _RouterResponse) -> None:
        self._response = response

    async def __aenter__(self) -> _RouterResponse:
        return self._response

    async def __aexit__(self, *args: object) -> bool:
        return False


class _PlayitRouter:
    """Stateful in-memory stand-in for the provider HTTP endpoints."""

    def __init__(self, *, fail_deletes: bool = False) -> None:
        self.fail_deletes = fail_deletes
        self.allocated: list[dict] = [
            _raw_playit_tunnel(
                "tun-live", "onx-route-live-target-1", address="live.tun.ply.gg"
            ),
            _raw_playit_tunnel("tun-stale-alloc-1", "onx-c11a55-java", local_port=25567),
            _raw_playit_tunnel("tun-stale-alloc-2", "mcs-minecraft-java", local_port=25568),
            _raw_playit_tunnel("tun-foreign", "custom-tunnel", local_port=9999),
        ]
        self.pending: list[dict] = [
            _raw_playit_tunnel("tun-stale-pending", "onx-route-dead-target-9", pending=True)
        ]
        self.delete_payloads: list[dict] = []
        self.create_calls = 0

    def request(self, method: str, url: str, headers: dict, json: dict) -> _RouterContext:
        _ = (method, headers)
        if url.endswith("/agents/rundata"):
            payload = {
                "status": "success",
                "data": {
                    "agent_id": "agent-1",
                    "agent_type": "self-managed",
                    "account_status": "ready",
                    "tunnels": copy.deepcopy(self.allocated),
                    "pending": copy.deepcopy(self.pending),
                },
            }
            return _RouterContext(_RouterResponse(200, payload))
        if url.endswith("/tunnels/list"):
            payload = {
                "status": "success",
                "data": {
                    "tcp_alloc": {
                        "allowed": 4,
                        "claimed": len(self.allocated),
                        "desired": 7,
                    },
                    "udp_alloc": {"allowed": 4, "claimed": 0, "desired": 0},
                    "tunnels": copy.deepcopy([*self.allocated, *self.pending]),
                },
            }
            return _RouterContext(_RouterResponse(200, payload))
        if url.endswith("/tunnels/create"):
            self.create_calls += 1
            if len(self.allocated) >= 4:
                return _RouterContext(
                    _RouterResponse(
                        400,
                        {
                            "status": "error",
                            "data": {
                                "type": "over_limit",
                                "message": "Maximum free tier allocation reached",
                            },
                        },
                    )
                )
            origin = (json.get("origin") or {}).get("data") or {}
            new_raw = _raw_playit_tunnel(
                "tun-new-retry",
                str(json.get("name") or ""),
                local_port=int(origin.get("local_port") or 25565),
                address="new.tun.ply.gg",
            )
            self.allocated.append(new_raw)
            return _RouterContext(
                _RouterResponse(
                    200,
                    {
                        "status": "success",
                        "data": {"id": "tun-new-retry", "name": json.get("name")},
                    },
                )
            )
        if url.endswith("/tunnels/delete"):
            self.delete_payloads.append(dict(json))
            if self.fail_deletes:
                return _RouterContext(
                    _RouterResponse(403, {"status": "fail", "data": "Forbidden"})
                )
            tunnel_id = json.get("tunnel_id") or json.get("id")
            self.allocated = [t for t in self.allocated if t["id"] != tunnel_id]
            self.pending = [t for t in self.pending if t["id"] != tunnel_id]
            return _RouterContext(_RouterResponse(200, {"status": "success", "data": {}}))
        return _RouterContext(_RouterResponse(404, None, "not found"))


async def _seed_live_playit_exposure(tmp_path: Path) -> None:
    from app.modules.exposure.domain.aggregate import (
        ServerExposure,
        ServerExposureTarget,
    )
    from app.modules.exposure.domain.value_objects import DesiredState, ExposureMethod

    await seed_server("srv-live", "Live", tmp_path / "live", port=25565, status="running")
    async with UnitOfWork() as uow:
        live_exp = ServerExposure(
            server_id="srv-live",
            method=ExposureMethod.PLAYIT,
            id="exp-live",
            desired_state=DesiredState.ENABLED,
            targets=[
                ServerExposureTarget(
                    id="live-target-1",
                    exposure_id="exp-live",
                    local_port=25565,
                    status=ExposureStatus.ACTIVE,
                    playit_tunnel_id="tun-live",
                )
            ],
        )
        await SQLServerExposureRepository(uow.session).save(live_exp)
        await uow.commit()


# ===========================================================================
# PlayitApiClient Infrastructure
# ===========================================================================


class TestPlayitApiClient:
    def _mock_http(self, status: int, body: dict | None = None) -> MagicMock:
        mock_resp = MagicMock()
        mock_resp.status = status
        if body is not None:
            mock_resp.json = AsyncMock(return_value=body)
        mock_client = MagicMock()
        mock_client.request.return_value.__aenter__.return_value = mock_resp
        return mock_client

    def _html_http(self, status: int, text: str) -> MagicMock:
        mock_resp = MagicMock()
        mock_resp.status = status
        mock_resp.json = AsyncMock(side_effect=ValueError("no json body"))
        mock_resp.text = AsyncMock(return_value=text)
        mock_client = MagicMock()
        mock_client.request.return_value.__aenter__.return_value = mock_resp
        return mock_client

    async def test_get_rundata_parses_tunnels(self) -> None:
        http = self._mock_http(
            200,
            {
                "status": "ok",
                "data": {
                    "agent_id": "test-agent-123",
                    "agent_type": "self-managed",
                    "account_status": "ready",
                    "tunnels": [
                        {
                            "id": "tun-1",
                            "name": "onx-panel",
                            "display_address": "onx-panel.at.ply.gg:12345",
                            "port_type": "tcp",
                            "local_ip": "127.0.0.1",
                            "local_port": 8000,
                            "is_disabled": False,
                        },
                        {
                            "id": "tun-2",
                            "name": "onx-server-java",
                            "display_address": "onx-play.at.ply.gg:25565",
                            "port_type": "tcp",
                            "local_ip": "127.0.0.1",
                            "local_port": 25565,
                            "is_disabled": False,
                        },
                    ],
                },
            },
        )
        with patch(
            "app.modules.exposure.infrastructure.playit_api.get_http_client", return_value=http
        ):
            rundata = await PlayitApiClient().get_rundata(SECRET_HEX)

        assert isinstance(rundata, PlayitRundataDto)
        assert rundata.agent_id == "test-agent-123"
        assert len(rundata.tunnels) == 2
        assert rundata.tunnels[0].display_address == "onx-panel.at.ply.gg:12345"

    async def test_create_and_delete_tunnel_and_generic_404_is_failure(self) -> None:
        create_http = self._mock_http(
            200,
            {
                "status": "ok",
                "data": {
                    "id": "tun-new-999",
                    "name": "onx-server-java",
                    "display_address": "crafted-land.ply.gg:30000",
                    "port_type": "tcp",
                    "local_ip": "127.0.0.1",
                    "local_port": 25565,
                },
            },
        )
        with patch(
            "app.modules.exposure.infrastructure.playit_api.get_http_client",
            return_value=create_http,
        ):
            tunnel = await PlayitApiClient().create_tunnel(
                secret=SECRET_HEX,
                name="onx-server-java",
                local_ip="127.0.0.1",
                local_port=25565,
                port_type="tcp",
                tunnel_type="minecraft-java",
            )
            assert isinstance(tunnel, PlayitTunnelDto)
            assert tunnel.id == "tun-new-999"

        ok_del = self._mock_http(200, {"status": "ok", "data": {}})
        with patch(
            "app.modules.exposure.infrastructure.playit_api.get_http_client", return_value=ok_del
        ):
            assert await PlayitApiClient().delete_tunnel(SECRET_HEX, "tun-new-999") is True

        missing_del = self._mock_http(404, {"status": "error", "data": "not found"})
        with patch(
            "app.modules.exposure.infrastructure.playit_api.get_http_client",
            return_value=missing_del,
        ):
            # A generic 404 without the typed missing-tunnel code is a
            # failure, not an idempotent success.
            assert await PlayitApiClient().delete_tunnel(SECRET_HEX, "tun-missing") is False

    async def test_get_rundata_parses_pending_tunnels(self) -> None:
        http = self._mock_http(
            200,
            {
                "status": "success",
                "data": {
                    "agent_id": "agent-9",
                    "agent_type": "self-managed",
                    "account_status": "ready",
                    "tunnels": [
                        {
                            "id": "tun-live",
                            "name": "onx-route-aaa",
                            "assigned_domain": "live.tun.ply.gg",
                            "proto": "tcp",
                            "tunnel_type": "minecraft-java",
                            "local_ip": "127.0.0.1",
                            "local_port": 25565,
                            "agent_config": {
                                "fields": [
                                    {"name": "local_ip", "value": "127.0.0.1"},
                                    {"name": "local_port", "value": "25565"},
                                ]
                            },
                        }
                    ],
                    "pending": [
                        {
                            "id": "tun-pend",
                            "name": "onx-route-bbb",
                            "proto": "udp",
                            "port_count": 1,
                            "tunnel_type": "MinecraftBedrock",
                            "is_disabled": False,
                            "region_num": 0,
                        }
                    ],
                },
            },
        )
        with patch(
            "app.modules.exposure.infrastructure.playit_api.get_http_client", return_value=http
        ):
            rundata = await PlayitApiClient().get_rundata(SECRET_HEX)

        assert rundata.agent_id == "agent-9"
        assert len(rundata.tunnels) == 1
        assert rundata.tunnels[0].alloc_status == "allocated"
        assert rundata.tunnels[0].agent_id == "agent-9"
        assert len(rundata.pending) == 1
        pending = rundata.pending[0]
        assert pending.id == "tun-pend"
        assert pending.is_pending is True
        assert pending.port_type == "udp"
        assert pending.port_count == 1
        assert pending.alloc_status == "pending"

    async def test_list_parses_nested_alloc_origin_and_counters(self) -> None:
        http = self._mock_http(
            200,
            {
                "status": "success",
                "data": {
                    "tcp_alloc": {"allowed": 4, "claimed": 4, "desired": 7},
                    "udp_alloc": {"allowed": 4, "claimed": 1, "desired": 1},
                    "tunnels": [
                        {
                            "id": "tun-listed",
                            "name": "onx-c11a55-java",
                            "tunnel_type": "minecraft-java",
                            "port_type": "tcp",
                            "port_count": 1,
                            "created_at": "2026-11-26T13:58:03.160923Z",
                            "active": True,
                            "disabled_reason": None,
                            "alloc": {
                                "status": "allocated",
                                "data": {
                                    "assigned_domain": "stallion.tun.ply.gg",
                                    "port_start": 12982,
                                    "port_end": 12983,
                                },
                            },
                            "origin": {
                                "type": "agent",
                                "data": {
                                    "agent_id": "agent-9",
                                    "local_ip": "127.0.0.1",
                                    "local_port": 25567,
                                },
                            },
                        },
                        {
                            "id": "tun-over",
                            "name": "onx-route-ccc",
                            "tunnel_type": "minecraft-java",
                            "port_type": "tcp",
                            "port_count": 1,
                            "active": True,
                            "disabled_reason": "over-port-limit",
                            "alloc": {"status": "disabled", "data": {"reason": "over-port-limit"}},
                            "origin": {
                                "type": "agent",
                                "data": {
                                    "agent_id": "agent-9",
                                    "local_ip": "127.0.0.1",
                                    "local_port": 25565,
                                },
                            },
                        },
                    ],
                },
            },
        )
        with patch(
            "app.modules.exposure.infrastructure.playit_api.get_http_client", return_value=http
        ):
            listed = await PlayitApiClient().get_tunnel_list(SECRET_HEX)

        assert listed.tcp_alloc.allowed == 4
        assert listed.tcp_alloc.claimed == 4
        assert listed.tcp_alloc.desired == 7
        assert listed.udp_alloc.claimed == 1
        assert len(listed.tunnels) == 2
        first = listed.tunnels[0]
        assert first.display_address == "stallion.tun.ply.gg:12982"
        assert first.local_port == 25567
        assert first.agent_id == "agent-9"
        assert first.alloc_status == "allocated"
        assert first.created_at.startswith("2026-11-26")
        over = listed.tunnels[1]
        assert over.alloc_status == "disabled"
        assert over.disabled_reason == "over-port-limit"
        assert over.is_disabled is True

    def test_parse_tunnel_appends_port_start_only_to_bare_non_http_addresses(self) -> None:
        client = PlayitApiClient()
        base = {
            "id": "tun-bare",
            "name": "onx-bare",
            "tunnel_type": "minecraft-java",
            "port_type": "tcp",
            "alloc": {
                "status": "allocated",
                "data": {"assigned_domain": "bare.tun.ply.gg", "port_start": 20001},
            },
            "origin": {"type": "agent", "data": {"agent_id": "agent-1", "local_port": 25565}},
        }
        assert client._parse_tunnel(base).display_address == "bare.tun.ply.gg:20001"

        explicit = {
            **base,
            "display_address": "bare.tun.ply.gg:12345",
        }
        assert client._parse_tunnel(explicit).display_address == "bare.tun.ply.gg:12345"

        http_tunnel = {**base, "tunnel_type": "http"}
        assert client._parse_tunnel(http_tunnel).display_address == "bare.tun.ply.gg"

    async def test_agent_inventory_unions_and_filters_by_agent(self) -> None:
        client = PlayitApiClient()
        rundata_res = {
            "status": "success",
            "data": {
                "agent_id": "agent-1",
                "agent_type": "self-managed",
                "account_status": "ready",
                "tunnels": [
                    {
                        "id": "tun-a",
                        "name": "onx-route-a",
                        "assigned_domain": "a.tun.ply.gg",
                        "proto": "tcp",
                        "local_ip": "127.0.0.1",
                        "local_port": 25565,
                    }
                ],
                "pending": [
                    {
                        "id": "tun-b",
                        "name": "onx-route-b",
                        "proto": "tcp",
                        "port_count": 1,
                        "tunnel_type": "MinecraftJava",
                        "is_disabled": False,
                        "region_num": 0,
                    }
                ],
            },
        }
        list_res = {
            "status": "success",
            "data": {
                "tcp_alloc": {"allowed": 4, "claimed": 1, "desired": 2},
                "udp_alloc": {"allowed": 4, "claimed": 0, "desired": 0},
                "tunnels": [
                    {
                        "id": "tun-b",
                        "name": "onx-route-b",
                        "port_type": "tcp",
                        "port_count": 1,
                        "disabled_reason": "over-port-limit",
                        "alloc": {"status": "disabled", "data": {"reason": "over-port-limit"}},
                        "origin": {
                            "type": "agent",
                            "data": {
                                "agent_id": "agent-1",
                                "local_ip": "127.0.0.1",
                                "local_port": 25566,
                            },
                        },
                    },
                    {
                        "id": "tun-other",
                        "name": "onx-route-other",
                        "port_type": "tcp",
                        "port_count": 1,
                        "alloc": {
                            "status": "allocated",
                            "data": {"assigned_domain": "other.tun.ply.gg"},
                        },
                        "origin": {
                            "type": "agent",
                            "data": {
                                "agent_id": "other-agent",
                                "local_ip": "127.0.0.1",
                                "local_port": 25567,
                            },
                        },
                    },
                ],
            },
        }
        client._request = AsyncMock(side_effect=[rundata_res, list_res])  # type: ignore[method-assign]
        inventory = await client.list_agent_inventory(SECRET_HEX)

        assert inventory.agent_id == "agent-1"
        assert inventory.tcp_alloc is not None and inventory.tcp_alloc.desired == 2
        ids = {t.id for t in inventory.tunnels}
        assert ids == {"tun-a", "tun-b"}
        merged_b = next(t for t in inventory.tunnels if t.id == "tun-b")
        assert merged_b.is_pending is True
        assert merged_b.local_port == 25566
        assert merged_b.disabled_reason == "over-port-limit"

    @pytest.mark.parametrize("status", [401, 403, 200])
    async def test_rejected_credentials_allow_new_claim(self, status: int) -> None:
        await _seed_claimed_agent()
        response = self._mock_http(status, {"status": "fail", "data": "Unauthorized"})
        with (
            patch(
                "app.modules.exposure.infrastructure.playit_api.get_http_client",
                return_value=response,
            ),
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()),
        ):
            result = await GenerateClaimHandler(EventBus()).handle(
                GenerateClaimCommand(claim_code="abc123def4")
            )
            assert result.data["claim_code"] == "abc123def4"
            response.request.assert_called_once()

    async def test_reclaim_status_skips_unusable_credentials(self) -> None:
        await _seed_claimed_agent()
        get_playit_supervisor()._set_status(ExposureStatus.RECLAIM_REQUIRED)
        with (
            patch.object(PlayitApiClient, "get_rundata") as inventory,
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()),
        ):
            result = await GenerateClaimHandler(EventBus()).handle(
                GenerateClaimCommand(claim_code="abc123def4")
            )
            inventory.assert_not_awaited()
            assert result.data["claim_url"] == "https://playit.gg/claim/abc123def4"

    async def test_network_failure_requires_explicit_force(self) -> None:
        from app.core.exceptions import ConflictError

        await _seed_claimed_agent()
        handler = GenerateClaimHandler(EventBus())
        with (
            patch.object(PlayitApiClient, "get_rundata", side_effect=TimeoutError) as inventory,
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()),
        ):
            with pytest.raises(ConflictError, match="timed out"):
                await handler.handle(GenerateClaimCommand(restart=True))
            async with UnitOfWork() as uow:
                assert (await SQLHostAgentRepository(uow.session).get()).is_claimed
            result = await handler.handle(GenerateClaimCommand(force=True, claim_code="abc123def4"))
            assert result.data["claim_code"] == "abc123def4"
            inventory.assert_awaited_once()

    async def test_error_mapping_allocation_full_auth_and_rate_limit(self) -> None:
        over_limit = self._mock_http(
            400,
            {
                "status": "error",
                "data": {"type": "over_limit", "message": "Maximum free tier allocation reached"},
            },
        )
        with (
            patch(
                "app.modules.exposure.infrastructure.playit_api.get_http_client",
                return_value=over_limit,
            ),
            pytest.raises(PlayitAllocationFullError),
        ):
            await PlayitApiClient().create_tunnel(
                secret=SECRET_HEX, name="srv", local_ip="127.0.0.1", local_port=25565
            )

        unauth = self._mock_http(401, {"status": "error", "data": "invalid secret key"})
        with (
            patch(
                "app.modules.exposure.infrastructure.playit_api.get_http_client",
                return_value=unauth,
            ),
            pytest.raises(PlayitAuthError),
        ):
            await PlayitApiClient().get_rundata(SECRET_HEX)

        rate_limited = self._mock_http(429)
        with (
            patch(
                "app.modules.exposure.infrastructure.playit_api.get_http_client",
                return_value=rate_limited,
            ),
            pytest.raises(PlayitRateLimitError),
        ):
            await PlayitApiClient().list_tunnels(SECRET_HEX)

    async def test_delete_tunnel_sends_tunnel_id_payload(self) -> None:
        http = self._mock_http(200, {"status": "ok", "data": {}})
        with patch(
            "app.modules.exposure.infrastructure.playit_api.get_http_client", return_value=http
        ):
            assert await PlayitApiClient().delete_tunnel(SECRET_HEX, "tun-123") is True

        call = http.request.call_args
        assert call.kwargs["url"].endswith("/tunnels/delete")
        assert call.kwargs["method"] == "POST"
        assert call.kwargs["json"] == {"tunnel_id": "tun-123"}
        assert "id" not in call.kwargs["json"]

    async def test_delete_tunnel_typed_missing_code_vs_generic_404(self) -> None:
        typed_cases = [
            (200, {"status": "fail", "data": "TunnelNotFound"}),
            (404, {"status": "fail", "data": {"type": "TunnelNotFound", "message": "missing"}}),
        ]
        for status, body in typed_cases:
            http = self._mock_http(status, body)
            client = PlayitApiClient()
            with patch(
                "app.modules.exposure.infrastructure.playit_api.get_http_client",
                return_value=http,
            ):
                assert await client.delete_tunnel(SECRET_HEX, "tun-gone") is True
            assert client.last_delete_error == ""

        generic_cases = [
            self._mock_http(404, {"status": "error", "data": "not found"}),
            self._mock_http(404, {"status": "fail", "data": "SomethingElse"}),
            self._html_http(404, "<html><body>404 Not Found</body></html>"),
        ]
        for http in generic_cases:
            client = PlayitApiClient()
            with patch(
                "app.modules.exposure.infrastructure.playit_api.get_http_client",
                return_value=http,
            ):
                assert await client.delete_tunnel(SECRET_HEX, "tun-gone") is False
            assert "404" in client.last_delete_error
            assert SECRET_HEX not in client.last_delete_error

    async def test_auth_and_fail_envelopes_preserve_status_and_code(self) -> None:
        # HTTP 401 surfaces as an auth failure and never as a delete success.
        http_401 = self._mock_http(401, {"status": "error", "data": "Unauthorized"})
        client_401 = PlayitApiClient()
        with patch(
            "app.modules.exposure.infrastructure.playit_api.get_http_client",
            return_value=http_401,
        ):
            assert await client_401.delete_tunnel(SECRET_HEX, "tun-123") is False
        assert "401" in client_401.last_delete_error
        assert "Unauthorized" in client_401.last_delete_error
        assert SECRET_HEX not in client_401.last_delete_error

        with (
            patch(
                "app.modules.exposure.infrastructure.playit_api.get_http_client",
                return_value=self._mock_http(401, {"status": "error", "data": "Unauthorized"}),
            ),
            pytest.raises(PlayitAuthError) as auth_exc,
        ):
            await PlayitApiClient().get_rundata(SECRET_HEX)
        assert auth_exc.value.status_code == 401
        assert auth_exc.value.provider_code == "Unauthorized"
        assert SECRET_HEX not in str(auth_exc.value)

        # HTTP 403 is a plain failure preserving status and provider code.
        http_403 = self._mock_http(403, {"status": "fail", "data": "Forbidden"})
        client_403 = PlayitApiClient()
        with patch(
            "app.modules.exposure.infrastructure.playit_api.get_http_client",
            return_value=http_403,
        ):
            assert await client_403.delete_tunnel(SECRET_HEX, "tun-123") is False
        assert "403" in client_403.last_delete_error
        assert "Forbidden" in client_403.last_delete_error
        assert SECRET_HEX not in client_403.last_delete_error

        # A 2xx fail envelope is rejected, preserving HTTP status and code.
        http_fail = self._mock_http(200, {"status": "fail", "data": "Unauthorized"})
        with (
            patch(
                "app.modules.exposure.infrastructure.playit_api.get_http_client",
                return_value=http_fail,
            ),
            pytest.raises(PlayitApiError) as fail_exc,
        ):
            await PlayitApiClient().get_rundata(SECRET_HEX)
        assert fail_exc.value.status_code == 200
        assert fail_exc.value.provider_code == "Unauthorized"
        assert SECRET_HEX not in str(fail_exc.value)

        http_fail_del = self._mock_http(200, {"status": "fail", "data": "Unauthorized"})
        client_fail = PlayitApiClient()
        with patch(
            "app.modules.exposure.infrastructure.playit_api.get_http_client",
            return_value=http_fail_del,
        ):
            assert await client_fail.delete_tunnel(SECRET_HEX, "tun-123") is False
        assert "200" in client_fail.last_delete_error
        assert "Unauthorized" in client_fail.last_delete_error
        assert SECRET_HEX not in client_fail.last_delete_error


# ===========================================================================
# PlayitAgentSupervisor Process Lifecycle, Parsing & Resilience
# ===========================================================================


class TestPlayitSupervisorLifecycle:
    async def test_claim_url_and_secret_extraction_labeled_and_bare_64_hex(
        self, tmp_path: Path
    ) -> None:
        # 1. Claim URL extraction sets CLAIM_REQUIRED.
        claim_ev = asyncio.Event()

        async def _on_status(st: ExposureStatus) -> None:
            if st == ExposureStatus.CLAIM_REQUIRED:
                claim_ev.set()

        sup_claim = PlayitAgentSupervisor(run_dir=tmp_path / "claim", health_interval=0.1)
        proc = _mock_subprocess(
            stdout_lines=[
                b"Starting playit agent...\n",
                b"Claim URL: https://playit.gg/claim/abc123xyz\n",
            ]
        )
        try:
            with (
                patch("asyncio.create_subprocess_exec", return_value=proc),
                patch(
                    "app.modules.exposure.infrastructure.playit_agent.generate_playit_claim_code",
                    new_callable=AsyncMock,
                    return_value=("abc123xyz", "https://playit.gg/claim/abc123xyz"),
                ),
            ):
                await sup_claim.start(secret=None, on_status=_on_status)
                await asyncio.wait_for(claim_ev.wait(), timeout=1.0)
                assert sup_claim.claim_code == "abc123xyz"
                assert sup_claim.claim_url == "https://playit.gg/claim/abc123xyz"
                assert sup_claim.status == ExposureStatus.CLAIM_REQUIRED
        finally:
            await sup_claim.stop()

        # 2. Labeled `secret:` and bare 64-hex secret extraction.
        bare_hex = "d08c824254113c9cccb943435abd2bcb70f54bcb45b56bc8ede3809988d1d88c"
        for idx, (line, expected) in enumerate(
            [
                (
                    b"secret: my_super_secret_playit_key_1234567890\n",
                    "my_super_secret_playit_key_1234567890",
                ),
                (f"{bare_hex}\n".encode(), bare_hex),
            ]
        ):
            got: list[str] = []
            sec_ev = asyncio.Event()

            async def _on_secret(sec: str, _got=got, _ev=sec_ev) -> None:
                _got.append(sec)
                _ev.set()

            sup = PlayitAgentSupervisor(run_dir=tmp_path / f"sec_{idx}", health_interval=0.1)
            sec_proc = _mock_subprocess(
                stdout_lines=[b"https://playit.gg/claim/6cf8d96f0f\n", line]
            )
            try:
                with patch("asyncio.create_subprocess_exec", return_value=sec_proc):
                    await sup.start(claim_code="6cf8d96f0f", on_secret=_on_secret)
                    await asyncio.wait_for(sec_ev.wait(), timeout=1.0)
                    assert got == [expected]
            finally:
                await sup.stop()

    @pytest.mark.parametrize(
        "stream_kwargs",
        [
            {"stdout_lines": [b"error: invalid secret or authorization revoked\n"]},
            {"stderr_lines": [b"error: unauthorized claim expired\n"]},
        ],
    )
    async def test_auth_markers_on_stdout_and_stderr_trigger_reclaim(
        self, tmp_path: Path, stream_kwargs: dict[str, list[bytes]]
    ) -> None:
        reclaim_ev = asyncio.Event()

        async def _on_status(st: ExposureStatus) -> None:
            if st == ExposureStatus.RECLAIM_REQUIRED:
                reclaim_ev.set()

        sup = PlayitAgentSupervisor(run_dir=tmp_path / "auth", health_interval=0.1)
        proc = _mock_subprocess(**stream_kwargs)
        try:
            with patch("asyncio.create_subprocess_exec", return_value=proc):
                await sup.start(secret=b"bad-secret", on_status=_on_status)
                await asyncio.wait_for(reclaim_ev.wait(), timeout=1.0)
                assert sup.status == ExposureStatus.RECLAIM_REQUIRED
        finally:
            await sup.stop()

    async def test_restart_claim_code_change_missing_binary_and_concurrent_start(
        self, tmp_path: Path
    ) -> None:
        # Restart and claim-code change force fresh subprocess.
        sup = PlayitAgentSupervisor(run_dir=tmp_path / "restart", health_interval=0.1)
        p1, p2, p3 = (
            _mock_subprocess(pid=1001),
            _mock_subprocess(pid=1002),
            _mock_subprocess(pid=1003),
        )
        try:
            with patch("asyncio.create_subprocess_exec", side_effect=[p1, p2, p3]):
                await sup.start(claim_code="code-1")
                assert sup.pid == 1001
                await sup.start(claim_code="code-2")
                assert sup.claim_code == "code-2" and sup.pid == 1002
                await sup.restart(secret=b"secret-2")
                assert sup.is_running is True and sup.pid == 1003
        finally:
            await sup.stop()

        # Concurrent start calls spawn exactly one process.
        sup_conc = PlayitAgentSupervisor(run_dir=tmp_path / "conc", health_interval=0.1)
        try:
            with patch(
                "asyncio.create_subprocess_exec", return_value=_mock_subprocess()
            ) as mock_exec:
                await asyncio.gather(*(sup_conc.start(secret=b"s") for _ in range(5)))
                assert sup_conc.is_running is True
                assert mock_exec.call_count == 1
        finally:
            await sup_conc.stop()

        # Missing binary sets ERROR cleanly.
        sup_missing = PlayitAgentSupervisor(run_dir=tmp_path / "missing", health_interval=0.1)
        try:
            with patch(
                "asyncio.create_subprocess_exec", side_effect=FileNotFoundError("no playit")
            ):
                await sup_missing.start(secret=b"s")
            assert sup_missing.is_running is False
            assert sup_missing.status == ExposureStatus.ERROR
            assert "playit binary" in (sup_missing.error_message or "").lower()
        finally:
            await sup_missing.stop()

    async def test_reload_reattachment_graceful_cleanup_and_unresponsive_socket(
        self, tmp_path: Path
    ) -> None:
        # 1. Reload reattachment without duplicate spawn + graceful shutdown unlinks files.
        run_dir = tmp_path / "run" / "playit"
        sup1 = PlayitAgentSupervisor(run_dir=run_dir, health_interval=0.1)
        sup2 = PlayitAgentSupervisor(run_dir=run_dir, health_interval=0.1)
        try:
            with patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess(pid=22334)):
                await sup1.start(secret=b"test-secret-bytes")
                assert sup1.pid_file_path.read_text().strip() == "22334"
                assert sup1.secret_file_path.exists()

            with (
                patch(
                    "app.modules.exposure.infrastructure.playit_agent._is_pid_alive_and_playit",
                    return_value=True,
                ),
                patch(
                    "app.modules.exposure.infrastructure.playit_agent._probe_unix_socket",
                    AsyncMock(return_value=True),
                ),
                patch("asyncio.create_subprocess_exec") as mock_exec2,
            ):
                assert await sup2.reconcile_startup() is True
                assert sup2.is_running is True
                assert sup2.pid == 22334
                assert sup2.status == ExposureStatus.ACTIVE
                mock_exec2.assert_not_called()

            await sup1.stop()
            assert sup1.status == ExposureStatus.STOPPED
            assert not sup1.pid_file_path.exists()
            assert not sup1.secret_file_path.exists()
            assert not sup1.socket_path.exists()
        finally:
            if sup1.is_running:
                await sup1.stop()
            if sup2.is_running:
                await sup2.stop()

        # 2. Alive PID with unresponsive socket triggers termination and cleanup.
        hung_dir = tmp_path / "run" / "hung"
        hung_dir.mkdir(parents=True)
        (hung_dir / "agent.pid").write_text("44556", encoding="utf-8")
        (hung_dir / "agent.sock").touch()
        sup_hung = PlayitAgentSupervisor(run_dir=hung_dir, health_interval=0.1)
        with (
            patch(
                "app.modules.exposure.infrastructure.playit_agent._is_pid_alive_and_playit",
                return_value=True,
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_agent._probe_unix_socket",
                AsyncMock(return_value=False),
            ),
            patch.object(sup_hung, "_terminate_pid_direct", new_callable=AsyncMock) as mock_term,
        ):
            assert await sup_hung.reconcile_startup() is False
            mock_term.assert_awaited_once_with(44556)
            assert not (hung_dir / "agent.pid").exists()
            assert not (hung_dir / "agent.sock").exists()

    async def test_stale_and_recycled_pid_cleanup(self, tmp_path: Path) -> None:
        # On Linux /proc/{pid}/cmdline, current pytest PID is alive but NOT playit -> False.
        if os.name == "posix" and Path(f"/proc/{os.getpid()}/cmdline").exists():
            assert _is_pid_alive_and_playit(os.getpid()) is False

        run_dir = tmp_path / "run" / "stale"
        run_dir.mkdir(parents=True)
        pid_file = run_dir / "agent.pid"
        secret_file = run_dir / "agent.secret"
        pid_file.write_text("99999", encoding="utf-8")
        secret_file.write_text("stale-secret", encoding="utf-8")

        sup = PlayitAgentSupervisor(run_dir=run_dir, health_interval=0.1)
        with patch(
            "app.modules.exposure.infrastructure.playit_agent._is_pid_alive_and_playit",
            return_value=False,
        ):
            assert await sup.reconcile_startup() is False
            assert sup.is_running is False
            assert not pid_file.exists()
            assert not secret_file.exists()

    def test_file_lock_mutual_exclusion(self, tmp_path: Path) -> None:
        lock_path = tmp_path / "test.lock"
        lock1, lock2 = FileLock(lock_path), FileLock(lock_path)

        assert lock1.acquire(timeout=0.5) is True
        assert lock2.acquire(timeout=0.05) is False
        lock1.release()
        assert lock2.acquire(timeout=0.5) is True
        lock2.release()

    async def test_reconcile_timeout_permission_error_and_windows_taskkill(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1. Bounded startup reconciliation timeout.
        monkeypatch.setattr(playit_agent_module, "RECONCILE_TIMEOUT_SECONDS", 0.05)
        sup_to = PlayitAgentSupervisor(run_dir=tmp_path / "to", health_interval=0.1)

        async def _hang() -> bool:
            await asyncio.sleep(5.0)
            return True

        with patch.object(sup_to, "_reconcile_startup_internal", side_effect=_hang):
            assert await asyncio.wait_for(sup_to.reconcile_startup(), timeout=1.0) is False

        # 2. Directory permission error sets ERROR status with actionable message.
        sup_perm = PlayitAgentSupervisor(run_dir=tmp_path / "uncreatable" / "run")
        with patch.object(Path, "mkdir", side_effect=PermissionError("Permission denied")):
            with pytest.raises(PermissionError):
                await sup_perm.start(secret=b"my-secret")
            assert sup_perm.status == ExposureStatus.ERROR
            assert "Permission denied" in (sup_perm.error_message or "")

        # 3. Windows taskkill runs off-loop via asyncio.to_thread.
        sup_win = PlayitAgentSupervisor(run_dir=tmp_path / "win")
        with (
            patch("app.modules.exposure.infrastructure.playit_agent.is_windows", return_value=True),
            patch("asyncio.to_thread", new_callable=AsyncMock) as mock_to_thread,
        ):
            await sup_win._terminate_pid_direct(9999)
            mock_to_thread.assert_awaited_once()

    async def test_background_callback_survives_gc_and_stop_cancels_tasks(
        self, tmp_path: Path
    ) -> None:
        """ISS-018: strong task refs prevent GC drop; _stop_internal cancels pending tasks."""
        sup = PlayitAgentSupervisor(run_dir=tmp_path / "gc")
        received = asyncio.Event()
        gate = asyncio.Event()

        async def _on_status(_st: ExposureStatus) -> None:
            await gate.wait()
            received.set()

        sup._on_status = _on_status
        sup._set_status(ExposureStatus.ACTIVE)
        assert len(sup._background_tasks) == 1

        gc.collect()
        gc.collect()
        gate.set()
        await asyncio.wait_for(received.wait(), timeout=1.0)
        await asyncio.gather(*list(sup._background_tasks))
        await asyncio.sleep(0)
        assert len(sup._background_tasks) == 0

        sup._on_status = None

        async def _hang() -> None:
            await asyncio.sleep(100.0)

        task = sup._spawn_background_task(_hang())
        assert task in sup._background_tasks
        await sup._stop_internal()
        assert task.cancelled()
        assert len(sup._background_tasks) == 0

    async def test_generate_playit_claim_code_timeout_kills_subprocess(self) -> None:
        proc = MagicMock(spec=asyncio.subprocess.Process)
        proc.returncode = None
        proc.kill = MagicMock()
        proc.wait = AsyncMock(return_value=-9)

        async def _hang() -> tuple[bytes, bytes]:
            await asyncio.sleep(5.0)
            return b"", b""

        proc.communicate = AsyncMock(side_effect=_hang)

        with (
            patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc)),
            pytest.raises(PlayitClaimGenerationError) as exc_info,
        ):
            await generate_playit_claim_code(timeout=0.02)

        proc.kill.assert_called_once()
        proc.wait.assert_awaited_once()
        assert exc_info.value.code == "PLAYIT_CLAIM_GENERATION_FAILED"

    async def test_generate_playit_claim_code_missing_binary_fails_closed(self) -> None:
        with (
            patch(
                "asyncio.create_subprocess_exec",
                AsyncMock(side_effect=FileNotFoundError("no playit")),
            ),
            pytest.raises(PlayitClaimGenerationError) as exc_info,
        ):
            await generate_playit_claim_code()
        assert exc_info.value.code == "PLAYIT_BINARY_MISSING"
        assert exc_info.value.error_code == "PLAYIT_BINARY_MISSING"


# ===========================================================================
# Server Playit Commands, Auto-Adoption & Agent Reset/Remove Teardown
# ===========================================================================


class TestServerPlayitCommands:
    async def test_multi_server_and_panel_share_single_agent_process(self, tmp_path: Path) -> None:
        await _seed_claimed_agent()
        await seed_server("srv-1", "Server 1", tmp_path / "s1", port=25565, status="running")
        await seed_server("srv-2", "Server 2", tmp_path / "s2", port=25566, status="running")

        bus = EventBus()
        en = EnableServerExposureHandler(bus)
        dis = DisableServerExposureHandler(bus)
        panel = SetPanelExposureHandler(bus)

        with (
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()) as mock_exec,
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(return_value=PlayitRundataDto("a", "s", "r", [])),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.create_tunnel",
                AsyncMock(side_effect=RuntimeError("offline")),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.delete_tunnel",
                AsyncMock(return_value=True),
            ),
        ):
            r1 = await en.handle(EnableServerExposureCommand(server_id="srv-1"))
            r2 = await en.handle(EnableServerExposureCommand(server_id="srv-2"))
            p_res = await panel.handle(
                SetPanelExposureCommand(method="playit_http", desired_state="ENABLED")
            )
            assert r1.success and r2.success and p_res.success
            assert mock_exec.call_count == 1
            assert "127.0.0.1:25565" in r1.data["targets"][0]["setup_instructions"]
            assert r1.data["targets"][0]["dashboard_url"] == "https://playit.gg/account/tunnels"

            # Disabling srv-1 and panel keeps agent running while srv-2 is active.
            await dis.handle(DisableServerExposureCommand(server_id="srv-1"))
            await panel.handle(SetPanelExposureCommand(method="none", desired_state="DISABLED"))
            sup = get_playit_supervisor()
            assert sup.is_running is True

            # Disabling final server stops the shared host agent.
            await dis.handle(DisableServerExposureCommand(server_id="srv-2"))
            assert sup.is_running is False
            assert sup.status == ExposureStatus.STOPPED
            async with UnitOfWork() as uow:
                assert (
                    await SQLHostAgentRepository(uow.session).get()
                ).desired_agent_running is False

    async def test_unclaimed_target_and_manual_public_address_validation(
        self, tmp_path: Path
    ) -> None:
        await seed_server("srv-addr", "Addr", tmp_path / "a", port=25565, status="running")
        bus = EventBus()

        with patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()):
            res = await EnableServerExposureHandler(bus).handle(
                EnableServerExposureCommand(server_id="srv-addr")
            )
            assert res.data["aggregate_status"] == "CLAIM_REQUIRED"
            assert res.data["targets"][0]["error_code"] == "CLAIM_REQUIRED"

        target_id = res.data["targets"][0]["id"]
        upd = UpdateExposureTargetHandler(bus)
        ok = await upd.handle(
            UpdateExposureTargetCommand(
                server_id="srv-addr", target_id=target_id, public_address="mc.playit.gg:12345"
            )
        )
        assert ok.data["public_address"] == "mc.playit.gg:12345"

        with pytest.raises(ValidationError):
            await upd.handle(
                UpdateExposureTargetCommand(
                    server_id="srv-addr",
                    target_id=target_id,
                    public_address="invalid address with spaces!!!",
                )
            )

    async def test_claimed_secret_handler_and_status_enum_persistence(self, tmp_path: Path) -> None:
        await seed_server("srv-enum", "Enum", tmp_path / "e", port=25565)
        secret_hex = "d08c824254113c9cccb943435abd2bcb70f54bcb45b56bc8ede3809988d1d88c"
        # The claimed-secret handler only accepts a secret while a claim is
        # recorded in the DB (stale captures after reset/remove are dropped).
        async with UnitOfWork() as uow:
            agent_repo = SQLHostAgentRepository(uow.session)
            agent = await agent_repo.get()
            agent.generate_claim(
                "claim-enum-1", datetime.now(UTC) + timedelta(minutes=5)
            )
            await agent_repo.save(agent)
            await uow.commit()

        with patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()):
            await _handle_playit_claimed_secret(secret_hex)
            sup = get_playit_supervisor()
            assert sup.is_running is True
            assert sup._secret_file is not None
            assert sup._secret_file.read_bytes() == secret_hex.encode("utf-8")

        # F-04 regression: _persist_playit_status maps ExposureStatus.ACTIVE -> RUNNING cleanly.
        assert (
            exposure_status_to_process_status(ExposureStatus.ACTIVE) == AgentProcessStatus.RUNNING
        )
        assert (
            exposure_status_to_process_status(ExposureStatus.RECLAIM_REQUIRED)
            == AgentProcessStatus.ERROR
        )
        await _persist_playit_status(ExposureStatus.ACTIVE)
        async with UnitOfWork() as uow:
            agent = await SQLHostAgentRepository(uow.session).get()
            assert agent.is_claimed is True
            assert agent.process_status == AgentProcessStatus.RUNNING

    async def test_server_playit_tunnel_create_delete_and_reconcile_auto_adoption(
        self, tmp_path: Path
    ) -> None:
        await _seed_claimed_agent()
        await seed_server("srv-mc", "MC", tmp_path / "mc", port=25565, status="running")
        await seed_server("srv-adopt", "Adopt", tmp_path / "ad", port=25566, status="running")
        bus = EventBus()
        en = EnableServerExposureHandler(bus)
        dis = DisableServerExposureHandler(bus)

        created_tunnels: list[PlayitTunnelDto] = []

        async def _fake_create(
            *,
            secret: str,
            name: str,
            local_ip: str,
            local_port: int,
            port_type: str,
            **_extra: object,
        ) -> PlayitTunnelDto:
            _ = secret
            dto = PlayitTunnelDto(
                id="tun-srv-mc",
                name=name,
                display_address="mc-play.at.ply.gg:25565",
                port_type=port_type,
                local_ip=local_ip,
                local_port=local_port,
            )
            created_tunnels.append(dto)
            return dto

        async def _fake_delete(_secret: str, tunnel_id: str) -> bool:
            created_tunnels[:] = [t for t in created_tunnels if t.id != tunnel_id]
            return True

        with (
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(
                    side_effect=lambda _s: PlayitRundataDto("a", "s", "r", list(created_tunnels))
                ),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.create_tunnel",
                AsyncMock(side_effect=_fake_create),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.delete_tunnel",
                AsyncMock(side_effect=_fake_delete),
            ) as mock_del,
        ):
            r_en = await en.handle(EnableServerExposureCommand(server_id="srv-mc"))
            assert r_en.data["aggregate_status"] == "ACTIVE"
            assert r_en.data["targets"][0]["public_address"] == "mc-play.at.ply.gg:25565"

            r_dis = await dis.handle(DisableServerExposureCommand(server_id="srv-mc"))
            assert r_dis.data["aggregate_status"] == "DISABLED"
            mock_del.assert_awaited_once_with("valid-agent-secret", "tun-srv-mc")

        # Auto-adoption: creation failure -> STARTING/PENDING; reconcile adopts owned tunnel.
        with (
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(return_value=PlayitRundataDto("a", "s", "r", [])),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.create_tunnel",
                AsyncMock(side_effect=RuntimeError("API offline")),
            ),
        ):
            pending = await en.handle(EnableServerExposureCommand(server_id="srv-adopt"))
            assert pending.data["targets"][0]["status"] == "STARTING"
            assert pending.data["targets"][0]["error_code"] == "PLAYIT_TUNNEL_CREATION_PENDING"
            adopt_target_id = pending.data["targets"][0]["id"]

        discovered = PlayitRundataDto(
            agent_id="a",
            agent_type="s",
            account_status="ready",
            tunnels=[
                PlayitTunnelDto(
                    id="tun-discovered-99",
                    name=f"onx-route-{adopt_target_id}",
                    display_address="dash-play.at.ply.gg:25566",
                    port_type="tcp",
                    local_ip="127.0.0.1",
                    local_port=25566,
                )
            ],
        )
        with patch(
            "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
            AsyncMock(return_value=discovered),
        ):
            await _reconcile_playit_tunnels()

        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-adopt")
            assert exp is not None
            assert exp.aggregate_status == ExposureStatus.ACTIVE
            assert exp.targets[0].playit_tunnel_id == "tun-discovered-99"
            assert exp.targets[0].public_address == "dash-play.at.ply.gg:25566"

    async def test_reset_and_remove_credentials_handlers_stop_supervisor(self) -> None:
        bus = EventBus()
        sup = get_playit_supervisor()
        sup.stop = AsyncMock()  # type: ignore[method-assign]

        r1 = await ResetAgentHandler(bus).handle(ResetAgentCommand())
        assert r1.success is True
        assert sup.stop.await_count == 1

        r2 = await RemoveCredentialsHandler(bus).handle(RemoveCredentialsCommand())
        assert r2.success is True
        assert sup.stop.await_count == 2

    async def test_disable_clears_playit_tunnel_id_on_targets(self, tmp_path: Path) -> None:
        from app.modules.exposure.application.commands import (
            DisableServerExposureCommand,
            DisableServerExposureHandler,
        )

        await seed_server(
            "srv-clear-tid", "ClearTid", tmp_path / "srv-clear-tid", port=25565, status="running"
        )
        bus = EventBus()

        async with UnitOfWork() as uow:
            agent_repo = SQLHostAgentRepository(uow.session)
            agent = await agent_repo.get()
            agent.store_secret(_panel_encryption().encrypt(b"a" * 64))
            await agent_repo.save(agent)
            await uow.commit()

        created_list: list[PlayitTunnelDto] = []

        async def _create_owned(
            *,
            secret: str,
            name: str,
            local_ip: str,
            local_port: int,
            port_type: str,
            **_extra: object,
        ) -> PlayitTunnelDto:
            _ = secret
            dto = PlayitTunnelDto(
                id="tun-stale-123",
                name=name,
                display_address="clear-tid.tun.ply.gg",
                port_type=port_type,
                local_ip=local_ip,
                local_port=local_port,
            )
            created_list.append(dto)
            return dto

        async def _fake_delete_clear(_secret: str, tunnel_id: str) -> bool:
            created_list[:] = [t for t in created_list if t.id != tunnel_id]
            return True

        sup = get_playit_supervisor()
        sup.start = AsyncMock()  # type: ignore[method-assign]
        sup.stop = AsyncMock()  # type: ignore[method-assign]

        with (
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(
                    side_effect=lambda _s: PlayitRundataDto("a", "s", "r", list(created_list))
                ),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.create_tunnel",
                AsyncMock(side_effect=_create_owned),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.delete_tunnel",
                AsyncMock(side_effect=_fake_delete_clear),
            ) as mock_delete,
        ):
            en = await EnableServerExposureHandler(bus).handle(
                EnableServerExposureCommand(server_id="srv-clear-tid")
            )
            assert en.success is True

            async with UnitOfWork() as uow:
                exp = await SQLServerExposureRepository(uow.session).get("srv-clear-tid")
                assert exp is not None
                assert exp.targets[0].playit_tunnel_id == "tun-stale-123"

            dis = await DisableServerExposureHandler(bus).handle(
                DisableServerExposureCommand(server_id="srv-clear-tid")
            )
            assert dis.success is True
            mock_delete.assert_awaited_once()

            async with UnitOfWork() as uow:
                exp_after = await SQLServerExposureRepository(uow.session).get("srv-clear-tid")
                assert exp_after is not None
                assert exp_after.targets[0].status == ExposureStatus.DISABLED
                assert exp_after.targets[0].public_address is None
                assert exp_after.targets[0].playit_tunnel_id is None

    async def test_sync_existing_pending_tunnel_does_not_create_duplicate(
        self, tmp_path: Path
    ) -> None:
        await _seed_claimed_agent()
        await seed_server("srv-pend", "Pend", tmp_path / "pend", port=25565, status="running")
        bus = EventBus()
        en = EnableServerExposureHandler(bus)

        with (
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(return_value=PlayitRundataDto("a", "s", "r", [])),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.create_tunnel",
                AsyncMock(side_effect=RuntimeError("offline")),
            ),
        ):
            first = await en.handle(EnableServerExposureCommand(server_id="srv-pend"))
            assert first.data["targets"][0]["error_code"] == "PLAYIT_TUNNEL_CREATION_PENDING"
        target_id = first.data["targets"][0]["id"]

        pending_dto = PlayitRundataDto(
            "a",
            "s",
            "r",
            [],
            pending=[
                PlayitTunnelDto(
                    id="tun-pending-1",
                    name=f"onx-route-{target_id}",
                    display_address="",
                    port_type="tcp",
                    local_ip="127.0.0.1",
                    local_port=0,
                    is_disabled=True,
                    alloc_status="disabled",
                    disabled_reason="over-port-limit",
                    is_pending=True,
                )
            ],
        )
        with (
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(return_value=pending_dto),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.create_tunnel",
                AsyncMock(side_effect=RuntimeError("must not create")),
            ) as mock_create,
        ):
            second = await en.handle(EnableServerExposureCommand(server_id="srv-pend"))
            assert second.success is True
            mock_create.assert_not_called()

        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-pend")
            assert exp is not None
            assert exp.targets[0].playit_tunnel_id == "tun-pending-1"
            assert exp.targets[0].error_code == "PLAYIT_ALLOCATION_FULL"

    async def test_sync_collapses_duplicate_tunnels_to_one(self, tmp_path: Path) -> None:
        await _seed_claimed_agent()
        await seed_server("srv-dupe", "Dupe", tmp_path / "dupe", port=25565, status="running")
        bus = EventBus()
        en = EnableServerExposureHandler(bus)

        with (
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(return_value=PlayitRundataDto("a", "s", "r", [])),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.create_tunnel",
                AsyncMock(side_effect=RuntimeError("offline")),
            ),
        ):
            first = await en.handle(EnableServerExposureCommand(server_id="srv-dupe"))
        target_id = first.data["targets"][0]["id"]

        keep = PlayitTunnelDto(
            id="tun-keep",
            name=f"onx-route-{target_id}",
            display_address="keep.tun.ply.gg",
            port_type="tcp",
            local_ip="127.0.0.1",
            local_port=25565,
        )
        extra = PlayitTunnelDto(
            id="tun-extra",
            name=f"onx-route-{target_id}",
            display_address="",
            port_type="tcp",
            local_ip="127.0.0.1",
            local_port=0,
            is_pending=True,
        )
        deleted: list[str] = []

        async def _fake_delete(_secret: str, tunnel_id: str) -> bool:
            deleted.append(tunnel_id)
            return True

        with (
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(
                    return_value=PlayitRundataDto("a", "s", "r", [keep], pending=[extra])
                ),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.create_tunnel",
                AsyncMock(side_effect=RuntimeError("must not create")),
            ) as mock_create,
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.delete_tunnel",
                AsyncMock(side_effect=_fake_delete),
            ),
        ):
            second = await en.handle(EnableServerExposureCommand(server_id="srv-dupe"))
            assert second.success is True
            mock_create.assert_not_called()

        assert deleted == ["tun-extra"]
        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-dupe")
            assert exp is not None
            assert exp.targets[0].status == ExposureStatus.ACTIVE
            assert exp.targets[0].playit_tunnel_id == "tun-keep"
            assert exp.targets[0].public_address == "keep.tun.ply.gg"

    async def test_stale_java_target_purge_detaches_remote_tunnel(self, tmp_path: Path) -> None:
        from app.modules.exposure.application.commands import (
            SetServerExposureCommand,
            SetServerExposureHandler,
        )
        from app.modules.exposure.domain.aggregate import (
            ServerExposure,
            ServerExposureTarget,
        )
        from app.modules.exposure.domain.value_objects import (
            DesiredState,
            ExposureMethod,
            ServiceType,
            TargetProtocol,
        )

        await _seed_claimed_agent()
        await seed_server(
            "srv-stale-purge", "StalePurge", tmp_path / "stale", port=25565, status="stopped"
        )
        async with UnitOfWork() as uow:
            await SQLServerExposureRepository(uow.session).save(
                ServerExposure(
                    server_id="srv-stale-purge",
                    method=ExposureMethod.PORT_FORWARD,
                    id="exp-stale-purge",
                    desired_state=DesiredState.DISABLED,
                    targets=[
                        ServerExposureTarget(
                            id="stale-tid",
                            exposure_id="exp-stale-purge",
                            local_port=25566,
                            service_type=ServiceType.JAVA,
                            protocol=TargetProtocol.TCP,
                            status=ExposureStatus.ACTIVE,
                            playit_tunnel_id="tun-stale",
                        )
                    ],
                )
            )
            await uow.commit()

        live = [
            PlayitTunnelDto(
                id="tun-stale",
                name="onx-route-stale-tid",
                display_address="stale.tun.ply.gg",
                port_type="tcp",
                local_ip="127.0.0.1",
                local_port=25566,
            )
        ]
        deleted: list[str] = []

        async def _rundata(_secret: str) -> PlayitRundataDto:
            return PlayitRundataDto("a", "s", "r", list(live))

        async def _delete(_secret: str, tunnel_id: str) -> bool:
            deleted.append(tunnel_id)
            live[:] = [t for t in live if t.id != tunnel_id]
            return True

        with (
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(side_effect=_rundata),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.delete_tunnel",
                AsyncMock(side_effect=_delete),
            ),
        ):
            res = await SetServerExposureHandler(EventBus()).handle(
                SetServerExposureCommand(
                    server_id="srv-stale-purge", method="playit", desired_state="ENABLED"
                )
            )
            assert res.success is True

        assert deleted == ["tun-stale"]
        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-stale-purge")
            assert exp is not None
            assert [t.local_port for t in exp.targets] == [25565]

    async def test_companion_target_removal_detaches_even_when_disabled(
        self, tmp_path: Path
    ) -> None:
        from app.modules.exposure.application.commands import (
            DeleteServerPortCommand,
            DeleteServerPortHandler,
        )
        from app.modules.exposure.domain.aggregate import (
            ServerExposure,
            ServerExposureTarget,
        )
        from app.modules.exposure.domain.value_objects import (
            DesiredState,
            ExposureMethod,
            ServiceType,
            TargetProtocol,
        )

        await _seed_claimed_agent()
        await seed_server(
            "srv-companion", "Companion", tmp_path / "comp", port=25565, status="running"
        )
        async with UnitOfWork() as uow:
            await SQLServerExposureRepository(uow.session).save(
                ServerExposure(
                    server_id="srv-companion",
                    method=ExposureMethod.PLAYIT,
                    id="exp-companion",
                    desired_state=DesiredState.DISABLED,
                    targets=[
                        ServerExposureTarget(
                            id="tid-java",
                            exposure_id="exp-companion",
                            local_port=25565,
                            service_type=ServiceType.JAVA,
                            protocol=TargetProtocol.TCP,
                            status=ExposureStatus.DISABLED,
                            playit_tunnel_id="tun-java",
                        ),
                        ServerExposureTarget(
                            id="tid-companion",
                            exposure_id="exp-companion",
                            local_port=19132,
                            service_type=ServiceType.BEDROCK,
                            protocol=TargetProtocol.UDP,
                            status=ExposureStatus.ACTIVE,
                            public_address="comp.tun.ply.gg",
                            playit_tunnel_id="tun-companion",
                        ),
                    ],
                )
            )
            await uow.commit()

        live = [
            PlayitTunnelDto(
                id="tun-companion",
                name="onx-route-tid-companion",
                display_address="comp.tun.ply.gg",
                port_type="udp",
                local_ip="127.0.0.1",
                local_port=19132,
            )
        ]
        deleted: list[str] = []

        async def _rundata(_secret: str) -> PlayitRundataDto:
            return PlayitRundataDto("a", "s", "r", list(live))

        async def _delete(_secret: str, tunnel_id: str) -> bool:
            deleted.append(tunnel_id)
            live[:] = [t for t in live if t.id != tunnel_id]
            return True

        with (
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(side_effect=_rundata),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.delete_tunnel",
                AsyncMock(side_effect=_delete),
            ),
        ):
            res = await DeleteServerPortHandler(EventBus()).handle(
                DeleteServerPortCommand(server_id="srv-companion", port_id="tid-companion")
            )
            assert res.success is True

        assert deleted == ["tun-companion"]
        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-companion")
            assert exp is not None
            assert [t.id for t in exp.targets] == ["tid-java"]

    async def _seed_reset_fixture(self, tmp_path: Path) -> tuple[str, str, list[str]]:
        from app.modules.exposure.domain.aggregate import (
            ServerExposure,
            ServerExposureTarget,
        )
        from app.modules.exposure.domain.value_objects import (
            DesiredState,
            ExposureMethod,
            ServiceType,
            TargetProtocol,
        )

        await _seed_claimed_agent()
        await seed_server("srv-reset", "Reset", tmp_path / "reset", port=25565, status="running")
        async with UnitOfWork() as uow:
            await SQLServerExposureRepository(uow.session).save(
                ServerExposure(
                    server_id="srv-reset",
                    method=ExposureMethod.PLAYIT,
                    id="exp-reset",
                    desired_state=DesiredState.ENABLED,
                    targets=[
                        ServerExposureTarget(
                            id="tid-reset",
                            exposure_id="exp-reset",
                            local_port=25565,
                            service_type=ServiceType.JAVA,
                            protocol=TargetProtocol.TCP,
                            status=ExposureStatus.ACTIVE,
                            public_address="live.tun.ply.gg",
                            playit_tunnel_id="tun-reset",
                        )
                    ],
                )
            )
            await uow.commit()
        return "srv-reset", "tid-reset", []

    def _reset_fakes(self, live: list[PlayitTunnelDto], deleted: list[str]):
        async def _rundata(_secret: str) -> PlayitRundataDto:
            return PlayitRundataDto("a", "s", "r", list(live))

        async def _delete(_secret: str, tunnel_id: str) -> bool:
            deleted.append(tunnel_id)
            live[:] = [t for t in live if t.id != tunnel_id]
            return True

        return _rundata, _delete

    async def test_reset_agent_deletes_tunnels_before_clearing_secret(
        self, tmp_path: Path
    ) -> None:
        _sid, _tid, _ = await self._seed_reset_fixture(tmp_path)
        live = [
            PlayitTunnelDto(
                id="tun-reset",
                name="onx-route-tid-reset",
                display_address="live.tun.ply.gg",
                port_type="tcp",
                local_ip="127.0.0.1",
                local_port=25565,
                agent_id="a",
            ),
            PlayitTunnelDto(
                id="tun-panel-x",
                name="onx-panel-default",
                display_address="panel.tun.ply.gg",
                port_type="tcp",
                local_ip="127.0.0.1",
                local_port=8000,
                agent_id="a",
            ),
        ]
        deleted: list[str] = []
        rundata_fn, delete_fn = self._reset_fakes(live, deleted)
        sup = get_playit_supervisor()
        sup.stop = AsyncMock()  # type: ignore[method-assign]

        with (
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(side_effect=rundata_fn),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.delete_tunnel",
                AsyncMock(side_effect=delete_fn),
            ),
        ):
            res = await ResetAgentHandler(EventBus()).handle(ResetAgentCommand())
            assert res.success is True

        assert sorted(deleted) == ["tun-panel-x", "tun-reset"]
        async with UnitOfWork() as uow:
            agent = await SQLHostAgentRepository(uow.session).get()
            assert agent.is_claimed is False
            exp = await SQLServerExposureRepository(uow.session).get("srv-reset")
            assert exp is not None
            assert exp.targets[0].playit_tunnel_id is None
            assert exp.targets[0].public_address is None
            assert exp.targets[0].status == ExposureStatus.CLAIM_REQUIRED

    async def test_reset_agent_keeps_secret_when_remote_delete_fails(self, tmp_path: Path) -> None:
        from app.core.exceptions import ConflictError

        await self._seed_reset_fixture(tmp_path)
        live = [
            PlayitTunnelDto(
                id="tun-reset",
                name="onx-route-tid-reset",
                display_address="live.tun.ply.gg",
                port_type="tcp",
                local_ip="127.0.0.1",
                local_port=25565,
                agent_id="a",
            )
        ]

        async def _rundata(_secret: str) -> PlayitRundataDto:
            return PlayitRundataDto("a", "s", "r", list(live))

        with (
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(side_effect=_rundata),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.delete_tunnel",
                AsyncMock(return_value=False),
            ),
            pytest.raises(ConflictError),
        ):
            await ResetAgentHandler(EventBus()).handle(ResetAgentCommand())

        async with UnitOfWork() as uow:
            agent = await SQLHostAgentRepository(uow.session).get()
            assert agent.is_claimed is True

    async def test_remove_credentials_deletes_tunnels_before_wipe(self, tmp_path: Path) -> None:
        await self._seed_reset_fixture(tmp_path)
        live = [
            PlayitTunnelDto(
                id="tun-reset",
                name="onx-route-tid-reset",
                display_address="live.tun.ply.gg",
                port_type="tcp",
                local_ip="127.0.0.1",
                local_port=25565,
                agent_id="a",
            )
        ]
        deleted: list[str] = []
        rundata_fn, delete_fn = self._reset_fakes(live, deleted)
        sup = get_playit_supervisor()
        sup.stop = AsyncMock()  # type: ignore[method-assign]

        with (
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(side_effect=rundata_fn),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.delete_tunnel",
                AsyncMock(side_effect=delete_fn),
            ),
        ):
            res = await RemoveCredentialsHandler(EventBus()).handle(RemoveCredentialsCommand())
            assert res.success is True

        assert deleted == ["tun-reset"]
        async with UnitOfWork() as uow:
            agent = await SQLHostAgentRepository(uow.session).get()
            assert agent.is_claimed is False
            exp = await SQLServerExposureRepository(uow.session).get("srv-reset")
            assert exp is not None
            assert exp.targets[0].playit_tunnel_id is None
            assert exp.targets[0].public_address is None

    async def test_generate_claim_reclaim_deletes_tunnels_first(self) -> None:
        await _seed_claimed_agent()
        live = [
            PlayitTunnelDto(
                id="tun-old",
                name="onx-route-old-target",
                display_address="old.tun.ply.gg",
                port_type="tcp",
                local_ip="127.0.0.1",
                local_port=25565,
                agent_id="a",
            )
        ]
        deleted: list[str] = []
        rundata_fn, delete_fn = self._reset_fakes(live, deleted)

        with (
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()),
            patch(
                "app.modules.exposure.application.commands.generate_playit_claim_code",
                new_callable=AsyncMock,
                return_value=("code9999aa", "https://playit.gg/claim/code9999aa"),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(side_effect=rundata_fn),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.delete_tunnel",
                AsyncMock(side_effect=delete_fn),
            ),
        ):
            res = await GenerateClaimHandler(EventBus()).handle(GenerateClaimCommand())
            assert res.success is True

        assert deleted == ["tun-old"]
        async with UnitOfWork() as uow:
            agent = await SQLHostAgentRepository(uow.session).get()
            assert agent.claim_code == "code9999aa"
            assert agent.is_claimed is False

        await get_playit_supervisor().stop()

    async def test_generate_claim_keeps_secret_when_remote_delete_fails(self) -> None:
        from app.core.exceptions import ConflictError

        await _seed_claimed_agent()
        live = [
            PlayitTunnelDto(
                id="tun-old",
                name="onx-route-old-target",
                display_address="old.tun.ply.gg",
                port_type="tcp",
                local_ip="127.0.0.1",
                local_port=25565,
                agent_id="a",
            )
        ]

        async def _rundata(_secret: str) -> PlayitRundataDto:
            return PlayitRundataDto("a", "s", "r", list(live))

        with (
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(side_effect=_rundata),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.delete_tunnel",
                AsyncMock(return_value=False),
            ),
            pytest.raises(ConflictError),
        ):
            await GenerateClaimHandler(EventBus()).handle(GenerateClaimCommand())

        async with UnitOfWork() as uow:
            agent = await SQLHostAgentRepository(uow.session).get()
            assert agent.is_claimed is True
            assert agent.claim_code is None

    async def test_compute_desired_agent_running_ignores_orphaned_deleted_server_exposures(
        self,
    ) -> None:
        from app.modules.exposure.application.commands import compute_desired_agent_running
        from app.modules.exposure.domain.aggregate import ServerExposure
        from app.modules.exposure.domain.value_objects import DesiredState, ExposureMethod

        await seed_server("deleted-server-orphan-999", "Legacy", None, port=25566)
        async with UnitOfWork() as uow:
            exp = ServerExposure(
                server_id="deleted-server-orphan-999",
                method=ExposureMethod.PLAYIT,
                desired_state=DesiredState.ENABLED,
                aggregate_status=ExposureStatus.ACTIVE,
            )
            await SQLServerExposureRepository(uow.session).save(exp)
            await uow.commit()

        simulate_legacy_server_deletion("deleted-server-orphan-999")
        async with UnitOfWork() as uow:
            assert await compute_desired_agent_running(uow.session) is False


async def test_playit_monitor_stays_starting_until_socket_responds(tmp_path: Path) -> None:
    """A running agent process alone must not flip the tunnel to ACTIVE."""
    sup = PlayitAgentSupervisor(run_dir=tmp_path / "monitor", health_interval=0.01)
    sup._process = _mock_subprocess(pid=424242)
    sup._set_status(ExposureStatus.STARTING)
    assert sup.is_running is True

    task = asyncio.create_task(sup._monitor_loop())
    try:
        with patch(
            "app.modules.exposure.infrastructure.playit_agent._probe_unix_socket",
            new_callable=AsyncMock,
            return_value=False,
        ):
            await asyncio.sleep(0.06)
            assert sup.status == ExposureStatus.STARTING

        with patch(
            "app.modules.exposure.infrastructure.playit_agent._probe_unix_socket",
            new_callable=AsyncMock,
            return_value=True,
        ):
            await asyncio.sleep(0.06)
            assert sup.status == ExposureStatus.ACTIVE
    finally:
        sup._stop_event.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_playit_monitor_starting_times_out_with_actionable_error(tmp_path: Path) -> None:
    """A socket that never answers must surface ERROR instead of hanging on STARTING."""
    sup = PlayitAgentSupervisor(
        run_dir=tmp_path / "ready-timeout", health_interval=0.01, ready_timeout=0.05
    )
    sup._process = _mock_subprocess(pid=515151)
    assert sup.is_running is True

    clock = SimpleNamespace(monotonic=MagicMock(return_value=10.0))
    with (
        patch.object(playit_agent_module, "time", clock),
        patch.object(playit_agent_module, "_probe_unix_socket", AsyncMock(return_value=False)),
    ):
        sup._set_status(ExposureStatus.STARTING)
        clock.monotonic.return_value += 0.06
        task = asyncio.create_task(sup._monitor_loop())
        try:
            await asyncio.wait_for(_wait_for_status(sup, ExposureStatus.ERROR), timeout=2.0)
        finally:
            sup._stop_event.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert "did not become ready" in (sup.error_message or "")
    assert "socket" in (sup.error_message or "").lower()


class TestPlayitRecoveryClaimAndOrphans:
    async def test_allocation_full_transitions_server_exposure_to_error(
        self, tmp_path: Path
    ) -> None:
        await _seed_claimed_agent()
        await seed_server("srv-full", "Full", tmp_path / "full", port=25565, status="running")

        with (
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(return_value=PlayitRundataDto("a", "s", "r", [])),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.create_tunnel",
                AsyncMock(side_effect=PlayitAllocationFullError("limit reached")),
            ) as mock_create,
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.delete_tunnel",
                AsyncMock(return_value=True),
            ),
        ):
            res = await EnableServerExposureHandler(EventBus()).handle(
                EnableServerExposureCommand(server_id="srv-full")
            )

        # One create attempt, one orphan sweep, one retry, then terminal ERROR.
        assert mock_create.await_count == 2
        assert res.data["aggregate_status"] == "ERROR"
        assert res.data["targets"][0]["status"] == "ERROR"
        assert res.data["targets"][0]["error_code"] == "PLAYIT_ALLOCATION_FULL"
        assert "allocation limit" in res.data["targets"][0]["error_message"]

    async def test_readiness_error_recovers_and_restart_budget_resets(
        self, tmp_path: Path
    ) -> None:
        sup = PlayitAgentSupervisor(run_dir=tmp_path / "recover", health_interval=0.01)
        sup._process = _mock_subprocess(pid=616161)
        sup._error_message = "playit agent did not become ready"
        sup._error_code = "PLAYIT_AGENT_NOT_READY"
        sup._restart_count = 3
        sup._set_status(ExposureStatus.ERROR)
        assert sup.is_running is True

        task = asyncio.create_task(sup._monitor_loop())
        try:
            with patch(
                "app.modules.exposure.infrastructure.playit_agent._probe_unix_socket",
                new_callable=AsyncMock,
                return_value=True,
            ):
                await asyncio.wait_for(_wait_for_status(sup, ExposureStatus.ACTIVE), timeout=2.0)
                await asyncio.sleep(0.08)
        finally:
            sup._stop_event.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        assert sup.status == ExposureStatus.ACTIVE
        assert sup.error_message is None
        assert sup.error_code is None
        assert sup._restart_count == 0

    async def test_explicit_restart_from_starting_and_error_respawns(
        self, tmp_path: Path
    ) -> None:
        sup = PlayitAgentSupervisor(run_dir=tmp_path / "restart-states", health_interval=10.0)
        proc_first = _mock_subprocess(pid=7001)
        proc_second = _mock_subprocess(pid=7002)
        proc_third = _mock_subprocess(pid=7003)
        try:
            with patch(
                "asyncio.create_subprocess_exec",
                side_effect=[proc_first, proc_second, proc_third],
            ) as mock_exec:
                await sup.start(secret=b"state-secret")
                assert sup.status == ExposureStatus.STARTING
                assert sup.pid == 7001

                # Explicit restart while STARTING spawns a fresh process.
                await sup.restart(secret=b"state-secret")
                assert sup.pid == 7002

                # A plain start() while in ERROR restarts instead of reusing.
                sup._set_status(ExposureStatus.ERROR)
                await sup.start(secret=b"state-secret")
                assert sup.pid == 7003
                assert mock_exec.call_count == 3
        finally:
            await sup.stop()

    async def test_reconcile_runs_in_background_without_starving_probes(
        self, tmp_path: Path
    ) -> None:
        sup = PlayitAgentSupervisor(run_dir=tmp_path / "bg-reconcile", health_interval=0.01)
        sup._process = _mock_subprocess(pid=717171)
        sup._restart_count = 2
        sup._set_status(ExposureStatus.STARTING)

        reconcile_calls = 0
        reconcile_started = asyncio.Event()

        async def _hanging_reconcile() -> None:
            nonlocal reconcile_calls
            reconcile_calls += 1
            reconcile_started.set()
            await asyncio.sleep(10.0)

        sup._on_reconcile = _hanging_reconcile
        task = asyncio.create_task(sup._monitor_loop())
        try:
            with patch(
                "app.modules.exposure.infrastructure.playit_agent._probe_unix_socket",
                new_callable=AsyncMock,
                return_value=True,
            ):
                await asyncio.wait_for(reconcile_started.wait(), timeout=2.0)
                # Probes keep flipping the agent ACTIVE despite the hung reconcile.
                await asyncio.wait_for(_wait_for_status(sup, ExposureStatus.ACTIVE), timeout=2.0)
                await asyncio.sleep(0.08)
                status_after = sup.status
                restart_count_after = sup._restart_count
        finally:
            sup._stop_event.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await sup._stop_internal()

        assert reconcile_calls == 1
        assert status_after == ExposureStatus.ACTIVE
        assert restart_count_after == 0

    async def test_startup_reattach_binds_callbacks_and_syncs_status(
        self, tmp_path: Path
    ) -> None:
        run_dir = tmp_path / "run" / "playit-reattach"
        sup1 = PlayitAgentSupervisor(run_dir=run_dir, health_interval=0.05)
        sup2 = PlayitAgentSupervisor(run_dir=run_dir, health_interval=0.05)
        seen_statuses: list[ExposureStatus] = []
        status_event = asyncio.Event()
        reconcile_event = asyncio.Event()

        async def _on_status(st: ExposureStatus) -> None:
            seen_statuses.append(st)
            status_event.set()

        async def _on_reconcile() -> None:
            reconcile_event.set()

        try:
            with patch(
                "asyncio.create_subprocess_exec", return_value=_mock_subprocess(pid=22335)
            ):
                await sup1.start(secret=b"reattach-secret")

            with (
                patch(
                    "app.modules.exposure.infrastructure.playit_agent._is_pid_alive_and_playit",
                    return_value=True,
                ),
                patch(
                    "app.modules.exposure.infrastructure.playit_agent._probe_unix_socket",
                    AsyncMock(return_value=True),
                ),
            ):
                assert (
                    await sup2.reconcile_startup(
                        on_status=_on_status, on_reconcile=_on_reconcile
                    )
                    is True
                )
            assert sup2._on_status is _on_status
            assert sup2._on_reconcile is _on_reconcile
            await asyncio.wait_for(status_event.wait(), timeout=2.0)
            assert ExposureStatus.ACTIVE in seen_statuses
            await asyncio.wait_for(reconcile_event.wait(), timeout=2.0)

            sup2._set_status(ExposureStatus.DEGRADED)
            await asyncio.wait_for(
                _wait_for_status_in_list(seen_statuses, ExposureStatus.DEGRADED), timeout=2.0
            )
        finally:
            await sup1.stop()
            await sup2.stop()

    async def test_claim_secret_capture_restarts_without_self_cancel(self) -> None:
        secret_hex = "d08c824254113c9cccb943435abd2bcb70f54bcb45b56bc8ede3809988d1d88c"
        claim_proc = _mock_subprocess(
            pid=9101, stdout_lines=[f"{secret_hex}\n".encode()]
        )
        daemon_proc = _mock_subprocess(pid=9102)
        # Pre-create the singleton agent row so the concurrent status
        # persistence and secret storage updates cannot race on insert.
        # Record the in-flight claim in the DB, mirroring GenerateClaimHandler:
        # the claimed-secret handler drops captures with no recorded claim.
        async with UnitOfWork() as uow:
            agent_repo = SQLHostAgentRepository(uow.session)
            agent = await agent_repo.get()
            agent.generate_claim(
                "6cf8d96f0f", datetime.now(UTC) + timedelta(minutes=5)
            )
            await agent_repo.save(agent)
            await uow.commit()
        sup = get_playit_supervisor()
        try:
            with patch(
                "asyncio.create_subprocess_exec", side_effect=[claim_proc, daemon_proc]
            ):
                await sup.start(
                    claim_code="6cf8d96f0f",
                    on_status=_persist_playit_status,
                    on_secret=_handle_playit_claimed_secret,
                    on_reconcile=_reconcile_playit_tunnels,
                )
                for _ in range(200):
                    if sup.is_running and sup._secret_file is not None:
                        break
                    await asyncio.sleep(0.01)
                else:
                    raise AssertionError("authenticated daemon was not spawned after claim")

                assert sup.pid == 9102
                assert sup._secret_file.read_bytes() == secret_hex.encode("utf-8")
            async with UnitOfWork() as uow:
                agent = await SQLHostAgentRepository(uow.session).get()
                assert agent.is_claimed is True
        finally:
            await sup.stop()

    async def test_unclaimed_spawn_uses_exchange_with_bounded_wait_and_secret_hook(
        self, tmp_path: Path
    ) -> None:
        async def _on_secret(_sec: str) -> None:
            return None

        sup = PlayitAgentSupervisor(run_dir=tmp_path / "spawn-claimed")
        try:
            with patch(
                "asyncio.create_subprocess_exec", return_value=_mock_subprocess()
            ) as mock_exec:
                await sup.start(claim_code="abc123def4", on_secret=_on_secret)
            argv = mock_exec.call_args.args
            assert argv[1:] == (
                "claim",
                "exchange",
                "abc123def4",
                "--wait",
                "600",
            )
            assert sup._on_secret is _on_secret
        finally:
            await sup.stop()

        sup2 = PlayitAgentSupervisor(run_dir=tmp_path / "spawn-generated")
        try:
            with (
                patch(
                    "asyncio.create_subprocess_exec", return_value=_mock_subprocess()
                ) as mock_exec,
                patch(
                    "app.modules.exposure.infrastructure.playit_agent.generate_playit_claim_code",
                    new_callable=AsyncMock,
                    return_value=("code9999aa", "https://playit.gg/claim/code9999aa"),
                ),
            ):
                await sup2.start(on_secret=_on_secret)
            argv = mock_exec.call_args.args
            assert argv[1:] == ("claim", "exchange", "code9999aa", "--wait", "600")
            assert sup2.claim_code == "code9999aa"
            assert sup2.claim_url == "https://playit.gg/claim/code9999aa"
        finally:
            await sup2.stop()

    async def test_generate_claim_handler_fails_closed_on_spawn_failure(self) -> None:
        bus = EventBus()
        sup = get_playit_supervisor()
        try:
            with (
                patch(
                    "app.modules.exposure.application.commands.generate_playit_claim_code",
                    new_callable=AsyncMock,
                    return_value=("deadbeef99", "https://playit.gg/claim/deadbeef99"),
                ),
                patch(
                    "asyncio.create_subprocess_exec",
                    AsyncMock(side_effect=FileNotFoundError("no playit")),
                ),
                pytest.raises(PlayitClaimGenerationError) as exc_info,
            ):
                await GenerateClaimHandler(bus).handle(GenerateClaimCommand())
            assert exc_info.value.code == "PLAYIT_BINARY_MISSING"
            assert sup.status == ExposureStatus.ERROR
            async with UnitOfWork() as uow:
                agent = await SQLHostAgentRepository(uow.session).get()
                assert agent.claim_code is None
        finally:
            await sup.stop()

    async def test_persist_playit_status_preserves_error_and_stopped_transitions(
        self, tmp_path: Path
    ) -> None:
        from app.modules.exposure.domain.aggregate import ServerExposureTarget

        # Aggregate level: STOPPED/STARTING persist cleanly from live states.
        for from_status in (
            ExposureStatus.ACTIVE,
            ExposureStatus.ERROR,
            ExposureStatus.CLAIM_REQUIRED,
            ExposureStatus.DEGRADED,
            ExposureStatus.STARTING,
        ):
            target = ServerExposureTarget(
                exposure_id="exp-x", local_port=25565, status=from_status
            )
            target.mark_stopped()
            assert target.status == ExposureStatus.STOPPED
            target.mark_starting()
            assert target.status == ExposureStatus.STARTING

        await _seed_claimed_agent()
        await seed_server("srv-persist", "Persist", tmp_path / "p", port=25565, status="running")
        with (
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(return_value=PlayitRundataDto("a", "s", "r", [])),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.create_tunnel",
                AsyncMock(
                    return_value=PlayitTunnelDto(
                        id="tun-persist",
                        name="onx-route-x",
                        display_address="persist.at.ply.gg:25565",
                        port_type="tcp",
                        local_ip="127.0.0.1",
                        local_port=25565,
                    )
                ),
            ),
        ):
            res = await EnableServerExposureHandler(EventBus()).handle(
                EnableServerExposureCommand(server_id="srv-persist")
            )
            assert res.data["targets"][0]["status"] == "ACTIVE"

        sup = get_playit_supervisor()
        sup._error_code = "PLAYIT_AGENT_NOT_READY"
        sup._error_message = "playit agent did not become ready: socket silent"
        await _persist_playit_status(ExposureStatus.ERROR)
        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-persist")
            assert exp is not None
            assert exp.targets[0].status == ExposureStatus.ERROR
            assert exp.targets[0].error_code == "PLAYIT_AGENT_NOT_READY"
            assert (
                exp.targets[0].error_message
                == "playit agent did not become ready: socket silent"
            )
            agent = await SQLHostAgentRepository(uow.session).get()
            assert agent.process_status == AgentProcessStatus.ERROR

        # Persisting STOPPED from ERROR lands cleanly without losing the write.
        await _persist_playit_status(ExposureStatus.STOPPED)
        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-persist")
            assert exp is not None
            assert exp.targets[0].status == ExposureStatus.STOPPED
            agent = await SQLHostAgentRepository(uow.session).get()
            assert agent.process_status == AgentProcessStatus.STOPPED

    async def test_persist_playit_active_without_address_stays_starting(
        self, tmp_path: Path
    ) -> None:
        from app.modules.exposure.domain.aggregate import (
            ServerExposure,
            ServerExposureTarget,
        )
        from app.modules.exposure.domain.value_objects import (
            DesiredState,
            ExposureMethod,
            PanelExposureMethod,
            ServiceType,
            TargetProtocol,
        )
        from app.modules.exposure.infrastructure.repository import SQLPanelExposureRepository

        # Aggregate guard: an empty address never reports ACTIVE.
        bare = ServerExposureTarget(
            exposure_id="exp-bare",
            local_port=25565,
            protocol=TargetProtocol.TCP,
            service_type=ServiceType.JAVA,
            status=ExposureStatus.STARTING,
        )
        bare.mark_active("")
        assert bare.status == ExposureStatus.STARTING
        assert not bare.public_address
        bare.mark_active("mc.example.com:25565")
        assert bare.status == ExposureStatus.ACTIVE

        # Remote port type matching tolerates case and combined tunnels.
        assert _playit_port_type_matches("TCP", "tcp")
        assert _playit_port_type_matches("both", "udp")
        assert _playit_port_type_matches("both", TargetProtocol.TCP)
        assert not _playit_port_type_matches("udp", "tcp")

        await _seed_claimed_agent()
        await seed_server(
            "srv-persist-empty", "PersistEmpty", tmp_path / "pe", port=25565, status="running"
        )
        async with UnitOfWork() as uow:
            exp = ServerExposure(
                server_id="srv-persist-empty",
                method=ExposureMethod.PLAYIT,
                id="exp-persist-empty",
                desired_state=DesiredState.ENABLED,
                targets=[
                    ServerExposureTarget(
                        id="tgt-empty",
                        exposure_id="exp-persist-empty",
                        local_port=25565,
                        protocol=TargetProtocol.TCP,
                        service_type=ServiceType.JAVA,
                        status=ExposureStatus.STARTING,
                        error_code="STALE",
                        error_message="stale target error",
                    )
                ],
            )
            await SQLServerExposureRepository(uow.session).save(exp)
            panel_repo = SQLPanelExposureRepository(uow.session)
            panel = await panel_repo.get()
            panel.update(PanelExposureMethod.PLAYIT_HTTP, DesiredState.ENABLED)
            panel.set_status(ExposureStatus.ACTIVE)
            panel.set_public_address("http://panel.example.com:8000")
            panel.set_error("STALE_PANEL", "stale panel error")
            await panel_repo.save(panel)
            await uow.commit()

        await _persist_playit_status(ExposureStatus.ACTIVE)
        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-persist-empty")
            assert exp is not None
            assert exp.targets[0].status == ExposureStatus.STARTING
            assert not exp.targets[0].public_address
            panel = await SQLPanelExposureRepository(uow.session).get()
            assert panel.status == ExposureStatus.ACTIVE
            assert panel.error_code is None
            assert panel.error_message is None

        # A stale STARTING callback must not downgrade the addressed panel tunnel.
        async with UnitOfWork() as uow:
            panel_repo = SQLPanelExposureRepository(uow.session)
            panel = await panel_repo.get()
            panel.set_error("STALE_PANEL", "stale panel error")
            await panel_repo.save(panel)
            await uow.commit()
        await _persist_playit_status(ExposureStatus.STARTING)
        async with UnitOfWork() as uow:
            panel = await SQLPanelExposureRepository(uow.session).get()
            assert panel.status == ExposureStatus.ACTIVE
            assert panel.public_address == "http://panel.example.com:8000"

        await _persist_playit_status(ExposureStatus.ACTIVE)
        async with UnitOfWork() as uow:
            panel = await SQLPanelExposureRepository(uow.session).get()
            assert panel.status == ExposureStatus.ACTIVE
            assert panel.error_code is None
            assert panel.error_message is None

    async def test_shared_supervisor_stop_if_idle_waits_for_lock_and_rechecks(
        self, tmp_path: Path
    ) -> None:
        from app.modules.exposure.domain.aggregate import (
            ServerExposure,
            ServerExposureTarget,
        )
        from app.modules.exposure.domain.value_objects import (
            DesiredState,
            ExposureMethod,
            ServiceType,
            TargetProtocol,
        )

        await _seed_claimed_agent()
        await seed_server("srv-lock-a", "LockA", tmp_path / "la", port=25565, status="running")
        await seed_server("srv-lock-b", "LockB", tmp_path / "lb", port=25566, status="running")

        async def _save_exposure(server_id: str, exp_id: str, port: int, enabled: bool) -> None:
            async with UnitOfWork() as uow:
                exp = ServerExposure(
                    server_id=server_id,
                    method=ExposureMethod.PLAYIT,
                    id=exp_id,
                    desired_state=DesiredState.ENABLED
                    if enabled
                    else DesiredState.DISABLED,
                    targets=[
                        ServerExposureTarget(
                            id=f"tgt-{server_id}",
                            exposure_id=exp_id,
                            local_port=port,
                            protocol=TargetProtocol.TCP,
                            service_type=ServiceType.JAVA,
                            status=ExposureStatus.STARTING,
                        )
                    ],
                )
                await SQLServerExposureRepository(uow.session).save(exp)
                await uow.commit()

        await _save_exposure("srv-lock-a", "exp-lock-a", 25565, True)
        await _save_exposure("srv-lock-b", "exp-lock-b", 25566, True)

        with patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()):
            await _start_playit_supervisor_shared(b"valid-agent-secret")
        sup = get_playit_supervisor()
        assert sup.is_running is True

        # Server A goes away while server B still needs the shared agent.
        await _save_exposure("srv-lock-a", "exp-lock-a", 25565, False)
        assert await _stop_playit_supervisor_if_idle() is False
        assert sup.is_running is True

        # The stop must wait for the shared lock, then re-check and stand down.
        lock = _playit_supervisor_lock()
        await lock.acquire()
        stop_task = asyncio.create_task(_stop_playit_supervisor_if_idle())
        await asyncio.sleep(0.05)
        assert not stop_task.done()
        lock.release()
        assert await stop_task is False
        assert sup.is_running is True

        # Once no playit target remains enabled, the guarded stop proceeds.
        await _save_exposure("srv-lock-b", "exp-lock-b", 25566, False)
        assert await _stop_playit_supervisor_if_idle() is True
        assert sup.is_running is False

    async def test_post_commit_sync_failure_is_persisted_not_swallowed(
        self, tmp_path: Path
    ) -> None:
        import app.modules.exposure.application.commands as exposure_commands

        await _seed_claimed_agent()
        await seed_server(
            "srv-postfail", "PostFail", tmp_path / "pf", port=25565, status="running"
        )
        await seed_server(
            "srv-postslow", "PostSlow", tmp_path / "ps", port=25566, status="running"
        )

        async def _boom(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("remote sync exploded")

        with patch.object(
            exposure_commands,
            "_sync_server_playit_targets",
            AsyncMock(side_effect=_boom),
        ):
            res = await EnableServerExposureHandler(EventBus()).handle(
                EnableServerExposureCommand(server_id="srv-postfail")
            )
        assert res.data["targets"][0]["status"] == "ERROR"
        assert res.data["targets"][0]["error_code"] == "EXPOSURE_SYNC_FAILED"
        assert "remote sync exploded" in (res.data["targets"][0]["error_message"] or "")
        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-postfail")
            assert exp is not None
            assert exp.targets[0].status == ExposureStatus.ERROR
            assert "remote sync exploded" in (exp.targets[0].error_message or "")

        async def _slow_boom(*_args: object, **_kwargs: object) -> None:
            await asyncio.sleep(0.6)
            raise RuntimeError("slow sync exploded")

        with (
            patch.object(exposure_commands, "_POST_COMMIT_INLINE_TIMEOUT_SECONDS", 0.2),
            patch.object(
                exposure_commands,
                "_sync_server_playit_targets",
                AsyncMock(side_effect=_slow_boom),
            ),
        ):
            slow_res = await EnableServerExposureHandler(EventBus()).handle(
                EnableServerExposureCommand(server_id="srv-postslow")
            )
        assert slow_res.data["targets"][0]["status"] == "STARTING"

        persisted = None
        for _ in range(60):
            async with UnitOfWork() as uow:
                persisted = await SQLServerExposureRepository(uow.session).get("srv-postslow")
            if persisted is not None and persisted.targets[0].status == ExposureStatus.ERROR:
                break
            await asyncio.sleep(0.05)
        assert persisted is not None
        assert persisted.targets[0].status == ExposureStatus.ERROR
        assert "slow sync exploded" in (persisted.targets[0].error_message or "")

    async def test_orphan_reconciler_removes_rows_and_only_managed_remote_tunnels(
        self, tmp_path: Path
    ) -> None:
        from app.modules.exposure.domain.aggregate import (
            ServerExposure,
            ServerExposureTarget,
        )
        from app.modules.exposure.domain.value_objects import DesiredState, ExposureMethod

        await seed_server("srv-live", "Live", tmp_path / "live", port=25565, status="running")

        await seed_server("deleted-server-orphan-999", "Legacy", None, port=25566)
        async with UnitOfWork() as uow:
            live_exp = ServerExposure(
                server_id="srv-live",
                method=ExposureMethod.PLAYIT,
                id="exp-live",
                desired_state=DesiredState.ENABLED,
                targets=[
                    ServerExposureTarget(
                        id="live-target-1",
                        exposure_id="exp-live",
                        local_port=25565,
                        status=ExposureStatus.ACTIVE,
                        playit_tunnel_id="tun-live",
                    )
                ],
            )
            await SQLServerExposureRepository(uow.session).save(live_exp)
            orphan_exp = ServerExposure(
                server_id="deleted-server-orphan-999",
                method=ExposureMethod.PLAYIT,
                id="exp-orphan",
                desired_state=DesiredState.ENABLED,
                aggregate_status=ExposureStatus.ACTIVE,
                targets=[
                    ServerExposureTarget(
                        id="orphan-target-9",
                        exposure_id="exp-orphan",
                        local_port=25566,
                        status=ExposureStatus.ACTIVE,
                        playit_tunnel_id="tun-orphan",
                    )
                ],
            )
            await SQLServerExposureRepository(uow.session).save(orphan_exp)
            await uow.commit()
        simulate_legacy_server_deletion("deleted-server-orphan-999")

        deleted_ids: list[str] = []

        class _FakeApiClient:
            async def get_rundata(self, _secret: str) -> PlayitRundataDto:
                return PlayitRundataDto(
                    agent_id="a",
                    agent_type="self-managed",
                    account_status="ready",
                    tunnels=[
                        PlayitTunnelDto(
                            id="tun-orphan",
                            name="onx-route-orphan-target-9",
                            display_address="orphan.at.ply.gg:25566",
                            port_type="tcp",
                            local_ip="127.0.0.1",
                            local_port=25566,
                        ),
                        PlayitTunnelDto(
                            id="tun-live",
                            name="onx-route-live-target-1",
                            display_address="live.at.ply.gg:25565",
                            port_type="tcp",
                            local_ip="127.0.0.1",
                            local_port=25565,
                        ),
                        PlayitTunnelDto(
                            id="tun-foreign",
                            name="someone-elses-tunnel",
                            display_address="foreign.at.ply.gg:9999",
                            port_type="tcp",
                            local_ip="127.0.0.1",
                            local_port=9999,
                        ),
                        PlayitTunnelDto(
                            id="tun-panel",
                            name="onx-panel-default",
                            display_address="panel.at.ply.gg:8000",
                            port_type="tcp",
                            local_ip="127.0.0.1",
                            local_port=8000,
                        ),
                    ],
                )

            async def delete_tunnel(self, _secret: str, tunnel_id: str) -> bool:
                deleted_ids.append(tunnel_id)
                return True

        counts = await reconcile_orphan_playit_tunnels(
            secret_hex="valid-agent-secret", api_client=_FakeApiClient()  # type: ignore[arg-type]
        )

        # The orphan route and the stale panel tunnel (panel exposure is not
        # playit_http ENABLED) are swept; the live route and the foreign
        # custom tunnel are preserved.
        assert counts["exposure_rows_deleted"] == 1
        assert counts["remote_tunnels_deleted"] == 2
        assert counts["deleted_count"] == 2
        assert counts["remote_tunnels_failed"] == 0
        assert counts["failed_count"] == 0
        assert counts["failures"] == []
        assert counts["failure_reasons"] == []
        assert deleted_ids == ["tun-orphan", "tun-panel"]
        async with UnitOfWork() as uow:
            repo = SQLServerExposureRepository(uow.session)
            assert await repo.get("deleted-server-orphan-999") is None
            live = await repo.get("srv-live")
            assert live is not None
            assert live.targets[0].playit_tunnel_id == "tun-live"

    async def test_orphan_reconciler_counts_failed_deletes(self, tmp_path: Path) -> None:
        from app.modules.exposure.domain.aggregate import (
            ServerExposure,
            ServerExposureTarget,
        )
        from app.modules.exposure.domain.value_objects import DesiredState, ExposureMethod

        await seed_server("srv-live2", "Live2", tmp_path / "live2", port=25565, status="running")
        async with UnitOfWork() as uow:
            live_exp = ServerExposure(
                server_id="srv-live2",
                method=ExposureMethod.PLAYIT,
                id="exp-live2",
                desired_state=DesiredState.ENABLED,
                targets=[
                    ServerExposureTarget(
                        id="live-target-2",
                        exposure_id="exp-live2",
                        local_port=25565,
                        status=ExposureStatus.ACTIVE,
                        playit_tunnel_id="tun-live2",
                    )
                ],
            )
            await SQLServerExposureRepository(uow.session).save(live_exp)
            await uow.commit()

        class _MixedClient:
            def __init__(self) -> None:
                self.last_delete_error = ""

            async def get_rundata(self, _secret: str) -> PlayitRundataDto:
                return PlayitRundataDto(
                    agent_id="a",
                    agent_type="self-managed",
                    account_status="ready",
                    tunnels=[
                        PlayitTunnelDto(
                            id="tun-stale-ok",
                            name="onx-c11a55-java",
                            display_address="stale.tun.ply.gg",
                            port_type="tcp",
                            local_ip="127.0.0.1",
                            local_port=25567,
                        ),
                        PlayitTunnelDto(
                            id="tun-stale-bad",
                            name="mcs-minecraft-java",
                            display_address="bad.tun.ply.gg",
                            port_type="tcp",
                            local_ip="127.0.0.1",
                            local_port=25568,
                        ),
                        PlayitTunnelDto(
                            id="tun-live2",
                            name="onx-route-live-target-2",
                            display_address="live2.tun.ply.gg",
                            port_type="tcp",
                            local_ip="127.0.0.1",
                            local_port=25565,
                        ),
                    ],
                )

            async def delete_tunnel(self, _secret: str, tunnel_id: str) -> bool:
                if tunnel_id == "tun-stale-bad":
                    self.last_delete_error = (
                        "playit.gg API error (HTTP 403, type=, code=Forbidden): Forbidden"
                    )
                    return False
                self.last_delete_error = ""
                return True

        counts = await reconcile_orphan_playit_tunnels(
            secret_hex="valid-agent-secret", api_client=_MixedClient()  # type: ignore[arg-type]
        )
        assert counts["deleted_count"] == 1
        assert counts["remote_tunnels_deleted"] == 1
        assert counts["failed_count"] == 1
        assert counts["remote_tunnels_failed"] == 1
        assert len(counts["failures"]) == 1
        assert "tun-stale-bad" in counts["failures"][0]
        assert "403" in counts["failures"][0]
        assert "Forbidden" in counts["failures"][0]
        assert "valid-agent-secret" not in counts["failures"][0]

    async def test_allocation_full_sweep_then_retry_succeeds(self, tmp_path: Path) -> None:
        await _seed_claimed_agent()
        await _seed_live_playit_exposure(tmp_path)
        await seed_server("srv-new", "New", tmp_path / "new", port=25565, status="running")
        router = _PlayitRouter(fail_deletes=False)

        with (
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()),
            patch(
                "app.modules.exposure.infrastructure.playit_api.get_http_client",
                return_value=router,
            ),
        ):
            res = await EnableServerExposureHandler(EventBus()).handle(
                EnableServerExposureCommand(server_id="srv-new")
            )

        assert res.data["targets"][0]["status"] == "ACTIVE"
        assert res.data["targets"][0]["public_address"] == "new.tun.ply.gg:20000"
        assert router.create_calls == 2
        deleted_keys = {payload.get("tunnel_id") for payload in router.delete_payloads}
        assert deleted_keys == {"tun-stale-alloc-1", "tun-stale-alloc-2", "tun-stale-pending"}
        assert all(set(payload.keys()) == {"tunnel_id"} for payload in router.delete_payloads)
        remaining = {tunnel["id"] for tunnel in router.allocated}
        assert remaining == {"tun-live", "tun-foreign", "tun-new-retry"}
        assert router.pending == []

    async def test_allocation_full_surfaces_sweep_failures(self, tmp_path: Path) -> None:
        await _seed_claimed_agent()
        await _seed_live_playit_exposure(tmp_path)
        await seed_server("srv-stuck", "Stuck", tmp_path / "stuck", port=25565, status="running")
        router = _PlayitRouter(fail_deletes=True)

        with (
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()),
            patch(
                "app.modules.exposure.infrastructure.playit_api.get_http_client",
                return_value=router,
            ),
        ):
            res = await EnableServerExposureHandler(EventBus()).handle(
                EnableServerExposureCommand(server_id="srv-stuck")
            )

        assert res.data["targets"][0]["status"] == "ERROR"
        assert res.data["targets"][0]["error_code"] == "PLAYIT_ALLOCATION_FULL"
        message = res.data["targets"][0]["error_message"]
        assert "claimed 4 of 4" in message
        assert "Stale-tunnel cleanup failed" in message
        assert "403" in message
        assert "Forbidden" in message
        assert "tun-stale-alloc-1" in message
        assert "valid-agent-secret" not in message
        assert router.create_calls == 1
        deleted_keys = {payload.get("tunnel_id") for payload in router.delete_payloads}
        assert deleted_keys == {"tun-stale-alloc-1", "tun-stale-alloc-2", "tun-stale-pending"}
        assert all(set(payload.keys()) == {"tunnel_id"} for payload in router.delete_payloads)
        remaining = {tunnel["id"] for tunnel in router.allocated}
        assert "tun-live" in remaining
        assert "tun-stale-alloc-1" in remaining


async def _wait_for_status_in_list(
    seen: list[ExposureStatus], wanted: ExposureStatus
) -> None:
    for _ in range(400):
        if wanted in seen:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"status {wanted} never observed in {seen}")


async def _wait_for_status(sup: PlayitAgentSupervisor, wanted: ExposureStatus) -> None:
    for _ in range(400):
        if sup.status == wanted:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"status stayed {sup.status}, expected {wanted}")


def _teardown_tunnel(tunnel_id: str = "tun-1", name: str = "owner-1") -> PlayitTunnelDto:
    return PlayitTunnelDto(
        id=tunnel_id,
        name=name,
        display_address="x.ply.gg:25565",
        port_type="tcp",
        local_ip="127.0.0.1",
        local_port=25565,
    )


def _rundata_with(
    tunnels: list[PlayitTunnelDto] | None = None,
    pending: list[PlayitTunnelDto] | None = None,
) -> PlayitRundataDto:
    return PlayitRundataDto(
        agent_id="agent-1",
        agent_type="java",
        account_status="active",
        tunnels=tunnels or [],
        pending=pending or [],
    )


class _StaleRundataClient:
    """Deterministic PlayIt client: scripted rundata reads, recorded deletes."""

    def __init__(self, reads: list[Any]) -> None:
        self._reads = list(reads)
        self.delete_calls: list[str] = []
        self.read_calls = 0

    async def get_rundata(self, _secret: str) -> PlayitRundataDto:
        self.read_calls += 1
        item = self._reads.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def delete_tunnel(self, _secret: str, tunnel_id: str) -> bool:
        self.delete_calls.append(tunnel_id)
        return True


class TestPlayitTeardownVerificationRetries:
    """Post-delete rundata may lag: retry reads only, never replay the delete."""

    def test_transient_read_failure_classification(self) -> None:
        # Transport failures (no status) and provider 5xx are transient.
        assert PlayitApiError("boom").transient_read_failure is True
        assert PlayitApiError("boom", status_code=500).transient_read_failure is True
        assert PlayitApiError("boom", status_code=503).transient_read_failure is True
        # Client errors are not retried as inventory reads.
        assert PlayitApiError("boom", status_code=403).transient_read_failure is False
        assert PlayitApiError("boom", status_code=404).transient_read_failure is False
        assert PlayitApiError("boom", status_code=429).transient_read_failure is False
        # Auth / rate-limit subclasses never count as transient, even on 5xx.
        assert PlayitAuthError("denied", status_code=401).transient_read_failure is False
        assert PlayitAuthError("denied", status_code=500).transient_read_failure is False
        assert PlayitRateLimitError("slow down", status_code=429).transient_read_failure is False
        assert PlayitRateLimitError("slow down", status_code=500).transient_read_failure is False

    async def test_stale_rundata_after_confirmed_delete_retries_reads_only(self) -> None:
        tun = _teardown_tunnel()
        client = _StaleRundataClient(
            [
                _rundata_with(tunnels=[tun]),  # initial inventory
                _rundata_with(pending=[tun]),  # stale: still pending after delete
                _rundata_with(tunnels=[tun]),  # stale again
                _rundata_with(),  # rundata catches up
            ]
        )
        sleeps: list[float] = []

        async def _record_sleep(delay: float) -> None:
            sleeps.append(delay)

        with patch.object(asyncio, "sleep", _record_sleep):
            result = await _delete_owned_playit_route(
                SimpleNamespace(secret_ciphertext=None),  # type: ignore[arg-type]
                owner="owner-1",
                tunnel_id="tun-1",
                client=client,  # type: ignore[arg-type]
                secret="test-secret",
            )

        assert result is True
        assert client.delete_calls == ["tun-1"]  # delete replayed never
        assert client.read_calls == 4
        assert sleeps == [0.3, 0.7]

    async def test_transient_verification_reads_retry_then_succeed(self) -> None:
        tun = _teardown_tunnel()
        client = _StaleRundataClient(
            [
                _rundata_with(tunnels=[tun]),
                PlayitApiError("upstream", status_code=503),
                PlayitApiError("transport down"),
                _rundata_with(),
            ]
        )
        sleeps: list[float] = []

        async def _record_sleep(delay: float) -> None:
            sleeps.append(delay)

        with patch.object(asyncio, "sleep", _record_sleep):
            result = await _delete_owned_playit_route(
                SimpleNamespace(secret_ciphertext=None),  # type: ignore[arg-type]
                tunnel_id="tun-1",
                client=client,  # type: ignore[arg-type]
                secret="test-secret",
            )

        assert result is True
        assert client.delete_calls == ["tun-1"]
        assert client.read_calls == 4
        assert sleeps == [0.3, 0.7]

    async def test_auth_rejection_on_verification_fails_closed_without_retry(self) -> None:
        tun = _teardown_tunnel()
        client = _StaleRundataClient(
            [
                _rundata_with(tunnels=[tun]),
                PlayitAuthError("denied", status_code=403),
                _rundata_with(),  # must never be consumed
            ]
        )
        sleeps: list[float] = []

        async def _record_sleep(delay: float) -> None:
            sleeps.append(delay)

        with (
            patch.object(asyncio, "sleep", _record_sleep),
            pytest.raises(PlayitAuthError),
        ):
            await _delete_owned_playit_route(
                SimpleNamespace(secret_ciphertext=None),  # type: ignore[arg-type]
                tunnel_id="tun-1",
                client=client,  # type: ignore[arg-type]
                secret="test-secret",
            )

        assert client.delete_calls == ["tun-1"]
        assert client.read_calls == 2
        assert sleeps == []

    async def test_route_still_visible_after_all_retries_fails_closed(self) -> None:
        tun = _teardown_tunnel()
        client = _StaleRundataClient([_rundata_with(tunnels=[tun])] * 5)
        sleeps: list[float] = []

        async def _record_sleep(delay: float) -> None:
            sleeps.append(delay)

        with patch.object(asyncio, "sleep", _record_sleep):
            result = await _delete_owned_playit_route(
                SimpleNamespace(secret_ciphertext=None),  # type: ignore[arg-type]
                tunnel_id="tun-1",
                client=client,  # type: ignore[arg-type]
                secret="test-secret",
            )

        assert result is False
        assert client.delete_calls == ["tun-1"]
        assert client.read_calls == 5  # initial + 4 verification reads (0/0.3/0.7/1.2s)
        assert sleeps == [0.3, 0.7, 1.2]

    async def test_route_absent_initially_skips_delete_and_verification(self) -> None:
        client = _StaleRundataClient([_rundata_with()])
        sleeps: list[float] = []

        async def _record_sleep(delay: float) -> None:
            sleeps.append(delay)

        with patch.object(asyncio, "sleep", _record_sleep):
            result = await _delete_owned_playit_route(
                SimpleNamespace(secret_ciphertext=None),  # type: ignore[arg-type]
                tunnel_id="tun-1",
                client=client,  # type: ignore[arg-type]
                secret="test-secret",
            )

        assert result is True
        assert client.delete_calls == []
        assert client.read_calls == 1
        assert sleeps == []


class TestRemoveCredentialsWipeAll:
    """RemoveCredentials wipes every row (incl. disabled), panel, and token files."""

    async def test_wipe_all_rows_panel_supervisors_and_token_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.exposure.application import commands as exposure_commands
        from app.modules.exposure.domain.aggregate import (
            PanelExposure,
            ServerExposure,
            ServerExposureTarget,
        )
        from app.modules.exposure.domain.value_objects import (
            DesiredState,
            ExposureMethod,
            ExposureStatus,
            PanelExposureMethod,
        )
        from app.modules.exposure.infrastructure.cloudflared import (
            get_server_cloudflared_supervisor,
            reset_server_cloudflared_supervisors,
        )
        from app.modules.exposure.infrastructure.repository import (
            SQLPanelExposureRepository,
        )

        await _seed_claimed_agent()
        await seed_server("srv-wipe-cf", "WipeCf", tmp_path / "wcf", port=25565, status="stopped")
        await seed_server(
            "srv-wipe-playit", "WipePl", tmp_path / "wpl", port=25566, status="running"
        )

        cf_exp = ServerExposure(
            server_id="srv-wipe-cf",
            method=ExposureMethod.CLOUDFLARE_TCP,
            id="exp-wipe-cf",
            desired_state=DesiredState.DISABLED,
            targets=[
                ServerExposureTarget(
                    id="t-wipe-cf",
                    exposure_id="exp-wipe-cf",
                    local_port=25565,
                    status=ExposureStatus.DISABLED,
                )
            ],
        )
        cf_exp.set_cloudflare_credentials("tun-wipe-cf", b"cf-ciphertext-wipe")
        playit_exp = ServerExposure(
            server_id="srv-wipe-playit",
            method=ExposureMethod.PLAYIT,
            id="exp-wipe-playit",
            desired_state=DesiredState.ENABLED,
            targets=[
                ServerExposureTarget(
                    id="t-wipe-playit",
                    exposure_id="exp-wipe-playit",
                    local_port=25566,
                    status=ExposureStatus.ACTIVE,
                    playit_tunnel_id="tun-wipe-playit",
                    public_address="wipe.at.ply.gg:25566",
                )
            ],
        )
        panel = PanelExposure(
            id="default",
            method=PanelExposureMethod.CLOUDFLARE_TUNNEL,
            desired_state=DesiredState.ENABLED,
            status=ExposureStatus.ACTIVE,
            public_address="panel-wipe.example.com",
        )
        panel.set_cloudflare_credentials("tun-panel-wipe", b"panel-cf-ciphertext")
        panel.set_playit_tunnel("tun-panel-playit-wipe")
        async with UnitOfWork() as uow:
            repo = SQLServerExposureRepository(uow.session)
            await repo.save(cf_exp)
            await repo.save(playit_exp)
            await SQLPanelExposureRepository(uow.session).save(panel)
            await uow.commit()

        reset_server_cloudflared_supervisors()
        token_path = tmp_path / "srv-wipe-cf.token"
        token_path.write_bytes(b"wipe-token-secret")
        registry_sup = get_server_cloudflared_supervisor("srv-wipe-cf")
        registry_sup._token_file = token_path

        panel_cf_stop = AsyncMock()
        monkeypatch.setattr(
            exposure_commands,
            "get_cloudflared_supervisor",
            lambda: SimpleNamespace(stop=panel_cf_stop, is_running=True),
        )
        playit_sup = get_playit_supervisor()
        playit_sup.stop = AsyncMock()  # type: ignore[method-assign]

        try:
            res = await RemoveCredentialsHandler(EventBus()).handle(
                RemoveCredentialsCommand(force=True)
            )
        finally:
            reset_server_cloudflared_supervisors()

        assert res.success is True
        playit_sup.stop.assert_awaited_once()  # type: ignore[attr-defined]
        panel_cf_stop.assert_awaited_once()
        assert not token_path.exists()

        async with UnitOfWork() as uow:
            agent = await SQLHostAgentRepository(uow.session).get()
            assert agent.is_claimed is False
            wiped_cf = await SQLServerExposureRepository(uow.session).get("srv-wipe-cf")
            assert wiped_cf is not None
            assert wiped_cf.cloudflare_tunnel_id is None
            assert wiped_cf.cloudflare_token_ciphertext is None
            assert wiped_cf.desired_state == DesiredState.DISABLED
            wiped_playit = await SQLServerExposureRepository(uow.session).get("srv-wipe-playit")
            assert wiped_playit is not None
            assert wiped_playit.targets[0].playit_tunnel_id is None
            assert wiped_playit.targets[0].public_address is None
            wiped_panel = await SQLPanelExposureRepository(uow.session).get()
            assert wiped_panel.cloudflare_tunnel_id is None
            assert wiped_panel.cloudflare_token_ciphertext is None
            assert wiped_panel.playit_tunnel_id is None
            assert wiped_panel.desired_state == DesiredState.DISABLED
            assert wiped_panel.status == ExposureStatus.DISABLED
            assert wiped_panel.public_address is None


class TestPlayitClaimRaceAndStaleCallbacks:
    """Claimed-secret serialization, stale STOPPED suppression, secret streams."""

    async def _seed_claim(self, code: str) -> None:
        async with UnitOfWork() as uow:
            repo = SQLHostAgentRepository(uow.session)
            agent = await repo.get()
            agent.generate_claim(code, datetime.now(UTC) + timedelta(minutes=5))
            await repo.save(agent)
            await uow.commit()

    @pytest.mark.parametrize("remove_all", [False, True])
    async def test_claimed_secret_serialized_before_reset_no_delayed_rewrite(
        self, remove_all: bool
    ) -> None:
        handler = RemoveCredentialsHandler if remove_all else ResetAgentHandler
        command = RemoveCredentialsCommand if remove_all else ResetAgentCommand
        secret_hex = "d08c824254113c9cccb943435abd2bcb70f54bcb45b56bc8ede3809988d1d88c"
        await self._seed_claim("claim-race-1")
        sup = get_playit_supervisor()
        restart_started = asyncio.Event()
        restart_release = asyncio.Event()

        async def _blocking_restart(*_args: object, **_kwargs: object) -> None:
            restart_started.set()
            await restart_release.wait()

        sup.restart = _blocking_restart  # type: ignore[method-assign]
        claim_task = asyncio.create_task(
            _handle_playit_claimed_secret(secret_hex, expected_code="claim-race-1")
        )
        await asyncio.wait_for(restart_started.wait(), timeout=2.0)
        async with UnitOfWork() as uow:
            stored = await SQLHostAgentRepository(uow.session).get()
            assert stored.is_claimed is True

        reset_task = asyncio.create_task(
            handler(EventBus()).handle(command(force=True))
        )
        await asyncio.sleep(0.1)
        assert not reset_task.done()
        restart_release.set()
        await asyncio.wait_for(claim_task, timeout=2.0)
        await asyncio.wait_for(reset_task, timeout=2.0)

        async with UnitOfWork() as uow:
            agent = await SQLHostAgentRepository(uow.session).get()
            assert agent.is_claimed is False
            assert agent.claim_code is None

    @pytest.mark.parametrize("remove_all", [False, True])
    async def test_claimed_secret_after_reset_is_dropped(
        self, remove_all: bool
    ) -> None:
        handler = RemoveCredentialsHandler if remove_all else ResetAgentHandler
        command = RemoveCredentialsCommand if remove_all else ResetAgentCommand
        secret_hex = "d08c824254113c9cccb943435abd2bcb70f54bcb45b56bc8ede3809988d1d88c"
        await self._seed_claim("claim-old-1")
        sup = get_playit_supervisor()
        sup.restart = AsyncMock()  # type: ignore[method-assign]

        await _handle_playit_claimed_secret(secret_hex, expected_code="claim-other")
        sup.restart.assert_not_awaited()  # type: ignore[attr-defined]
        async with UnitOfWork() as uow:
            agent = await SQLHostAgentRepository(uow.session).get()
            assert agent.is_claimed is False
            assert agent.claim_code == "claim-old-1"

        await handler(EventBus()).handle(command(force=True))
        await _handle_playit_claimed_secret(secret_hex, expected_code="claim-old-1")
        await _handle_playit_claimed_secret(secret_hex)
        sup.restart.assert_not_awaited()  # type: ignore[attr-defined]
        async with UnitOfWork() as uow:
            agent = await SQLHostAgentRepository(uow.session).get()
            assert agent.is_claimed is False
            assert agent.claim_code is None

    async def test_stale_stopped_callback_dropped_after_restart_generation(
        self, tmp_path: Path
    ) -> None:
        seen: list[ExposureStatus] = []

        async def _on_status(status: ExposureStatus) -> None:
            seen.append(status)

        sup = PlayitAgentSupervisor(run_dir=tmp_path / "stale-gen", health_interval=0.1)
        sup._on_status = _on_status
        sup._status = ExposureStatus.ACTIVE
        try:
            sup._set_status(ExposureStatus.STOPPED)
            sup._run_generation += 1
            sup._set_status(ExposureStatus.ACTIVE)
            for _ in range(100):
                if seen:
                    break
                await asyncio.sleep(0.01)
            assert seen == [ExposureStatus.ACTIVE]
        finally:
            await sup.stop()

    async def test_bare_hex_secret_only_accepted_from_stdout(self, tmp_path: Path) -> None:
        captured: list[str] = []

        async def _on_secret(secret: str) -> None:
            captured.append(secret)

        sup = PlayitAgentSupervisor(run_dir=tmp_path / "streams", health_interval=0.1)
        sup._on_secret = _on_secret
        bare_hex = "a" * 64
        await sup._process_output_line(f"{bare_hex}\n", "stderr")
        for noise in ("https://example.org/path/to/agent", "/var/lib/onx/agent/logs",
                      "2026-12-13T15:15:15.999Z"):
            await sup._process_output_line(noise, "stderr")
        await sup._process_output_line(f"agent registered {'b' * 64}\n", "stderr")
        await sup._process_output_line(f"noise {'c' * 64} tail\n", "stdout")
        await asyncio.sleep(0.05)
        assert captured == []

        await sup._process_output_line(f"{bare_hex}\n", "stdout")
        for _ in range(100):
            if captured:
                break
            await asyncio.sleep(0.01)
        assert captured == [bare_hex]


class TestDelayedPlayitSupersession:
    async def test_disable_before_release_compensates_created_tunnel(
        self, tmp_path: Path
    ) -> None:
        from app.modules.exposure.domain.value_objects import DesiredState as _DesiredState

        await _seed_claimed_agent()
        await seed_server(
            "srv-delay-playit", "DelayPlayit", tmp_path / "dp", port=25565, status="running"
        )
        bus = EventBus()
        sup = get_playit_supervisor()
        sup.start = AsyncMock()  # type: ignore[method-assign]
        sup.stop = AsyncMock()  # type: ignore[method-assign]

        created: list[PlayitTunnelDto] = []
        deleted: list[str] = []
        started, release = asyncio.Event(), asyncio.Event()

        async def _create_blocked(
            *,
            secret: str,
            name: str,
            local_ip: str,
            local_port: int,
            port_type: str,
            **_extra: object,
        ) -> PlayitTunnelDto:
            _ = secret
            started.set()
            await release.wait()
            dto = PlayitTunnelDto(
                id="tun-delayed-playit",
                name=name,
                display_address="delayed.at.ply.gg:25565",
                port_type=port_type,
                local_ip=local_ip,
                local_port=local_port,
            )
            created.append(dto)
            return dto

        async def _delete_fake(_secret: str, tunnel_id: str) -> bool:
            deleted.append(tunnel_id)
            created[:] = [t for t in created if t.id != tunnel_id]
            return True

        with (
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(
                    side_effect=lambda _s: PlayitRundataDto("a", "s", "r", list(created))
                ),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.create_tunnel",
                AsyncMock(side_effect=_create_blocked),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.delete_tunnel",
                AsyncMock(side_effect=_delete_fake),
            ),
        ):
            await EnableServerExposureHandler(bus).handle(
                EnableServerExposureCommand(server_id="srv-delay-playit")
            )
            assert started.is_set() and not release.is_set()
            dis = await DisableServerExposureHandler(bus).handle(
                DisableServerExposureCommand(server_id="srv-delay-playit")
            )
            assert dis.data["desired_state"] == "DISABLED"
            release.set()
            for _ in range(200):
                if deleted:
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.1)

        assert deleted == ["tun-delayed-playit"]
        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-delay-playit")
            assert exp is not None
            assert exp.desired_state == _DesiredState.DISABLED
            assert exp.targets[0].status == ExposureStatus.DISABLED
            assert exp.targets[0].playit_tunnel_id is None

    async def test_stop_during_crash_backoff_does_not_deadlock_or_respawn(
        self, tmp_path: Path
    ) -> None:
        sup = PlayitAgentSupervisor(
            run_dir=tmp_path / "stop-backoff",
            health_interval=0.02,
            backoff_base=5.0,
        )
        sup._secret_file = tmp_path / "stop-backoff" / "agent.secret"
        sup._status = ExposureStatus.ACTIVE
        spawn_calls = 0

        async def _fake_spawn() -> bool:
            nonlocal spawn_calls
            spawn_calls += 1
            return True

        sup._spawn_child = _fake_spawn  # type: ignore[method-assign]
        sup._stop_event.clear()
        sup._monitor_task = asyncio.create_task(sup._monitor_loop())
        try:
            for _ in range(100):
                if sup._restart_count >= 1:
                    break
                await asyncio.sleep(0.01)
            assert sup._restart_count == 1
            await asyncio.wait_for(sup.stop(), timeout=2.0)
        finally:
            sup._stop_event.set()
            if sup._monitor_task is not None and not sup._monitor_task.done():
                sup._monitor_task.cancel()
                await asyncio.gather(sup._monitor_task, return_exceptions=True)

        assert sup._stop_event.is_set() is True
        assert spawn_calls == 0

    async def test_start_playit_supervisor_shared_skips_wiped_secret(self) -> None:
        await _seed_claimed_agent()
        async with UnitOfWork() as uow:
            old_ctext = (await SQLHostAgentRepository(uow.session).get()).secret_ciphertext
        assert old_ctext is not None

        await ResetAgentHandler(EventBus()).handle(ResetAgentCommand(force=True))
        sup = get_playit_supervisor()
        sup.start = AsyncMock()  # type: ignore[method-assign]

        await _start_playit_supervisor_shared(
            b"stale-secret",
            expected_ciphertext=old_ctext,
        )
        sup.start.assert_not_awaited()  # type: ignore[attr-defined]
