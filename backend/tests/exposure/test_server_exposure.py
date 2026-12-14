"""Server exposure tests: API & grants, derived state, SSRF probe, UoW, and multi-target ports."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import dns.exception
import dns.rdataclass
import dns.rdatatype
import dns.resolver
import pytest

from app.api.v1.routers.exposure import (
    _classify_probe_prerequisite,
    _is_blocked_ssrf_probe_host,
    _java_endpoint,
    _parse_probe_host_port,
    delete_server_port,
    remove_server_exposure,
)
from app.core.command_bus import CommandBus, CommandResult
from app.core.config import init_active_panel_bind
from app.core.event_bus import EventBus
from app.core.exceptions import InvalidValueError, MCSError, NotFoundError, ValidationError
from app.core.persistence.db import database
from app.core.persistence.unit_of_work import UnitOfWork
from app.modules.exposure.application import commands as exposure_commands
from app.modules.exposure.application.commands import (
    CreateExposureTargetCommand,
    CreateExposureTargetHandler,
    DeleteServerPortCommand,
    DeleteServerPortHandler,
    DisableServerExposureCommand,
    DisableServerExposureHandler,
    EnableServerExposureCommand,
    EnableServerExposureHandler,
    ReconcileExposureCommand,
    ReconcileExposureHandler,
    RegisterServerPortCommand,
    RegisterServerPortHandler,
    SetPanelExposureCommand,
    SetPanelExposureHandler,
    SetServerExposureCommand,
    SetServerExposureHandler,
    StopAllExposuresCommand,
    StopAllExposuresHandler,
    _fold_aggregate,
    compute_desired_agent_running,
)
from app.modules.exposure.application.queries import (
    GetServerExposureHandler,
    GetServerExposureQuery,
    ListExposureTargetsHandler,
    ListExposureTargetsQuery,
    ListServerPortsHandler,
    ListServerPortsQuery,
)
from app.modules.exposure.domain.aggregate import ServerExposure, ServerExposureTarget
from app.modules.exposure.domain.exceptions import (
    DuplicateTargetError,
    InvalidServiceTypeError,
    MethodProtocolIncompatibleError,
    PortAlreadyRegisteredError,
    UnregisteredPortError,
)
from app.modules.exposure.domain.value_objects import (
    DesiredState,
    ExposureMethod,
    ExposureStatus,
    ServiceType,
    TargetProtocol,
)
from app.modules.exposure.infrastructure.cloudflare import TunnelProvisionResult
from app.modules.exposure.infrastructure.cloudflared import (
    get_cloudflared_supervisor,
    reset_cloudflared_supervisor,
    reset_server_cloudflared_supervisors,
)
from app.modules.exposure.infrastructure.models import ServerExposureGrantModel
from app.modules.exposure.infrastructure.playit_agent import (
    get_playit_supervisor,
    reset_playit_supervisor,
)
from app.modules.exposure.infrastructure.repository import (
    SQLHostAgentRepository,
    SQLServerExposureRepository,
)
from app.modules.exposure.infrastructure.upnp import UPnPResult
from tests.helpers import (
    open_test_client,
    seed_api_key,
    seed_server,
    seed_system_state,
    seed_user,
)


class _FakeCloudflareClient:
    def __init__(self) -> None:
        self.ingresses: list[tuple[str, list[dict[str, str]]]] = []
        self.cnames: list[tuple[str, str]] = []
        self.deleted_tunnels: list[str] = []
        self.deleted_cnames: list[tuple[str, str]] = []

    async def create_named_tunnel(self, name: str) -> TunnelProvisionResult:
        _ = name
        return TunnelProvisionResult(tunnel_id="tun-srv-multi", token="tun-token-xyz")

    async def configure_ingress(self, tunnel_id: str, ingress: list[dict[str, str]]) -> None:
        self.ingresses.append((tunnel_id, ingress))

    async def create_cname(self, hostname: str, tunnel_id: str) -> str:
        self.cnames.append((hostname, tunnel_id))
        return "dns-srv-multi"

    async def delete_tunnel(self, tunnel_id: str) -> None:
        self.deleted_tunnels.append(tunnel_id)

    async def delete_cname(self, hostname: str, record_id: str) -> None:
        self.deleted_cnames.append((hostname, record_id))


class _FakeServerSupervisor:
    def __init__(self) -> None:
        self.starts: list[bytes] = []
        self.stops = 0
        self.is_running = False

    async def start(self, token: bytes, *, on_status=None) -> None:
        _ = on_status
        self.starts.append(token)
        self.is_running = True

    async def stop(self) -> None:
        self.stops += 1
        self.is_running = False


class _FakeUPnPService:
    def __init__(self) -> None:
        self.attempts: list[dict[str, object]] = []
        self.deletions: list[dict[str, object]] = []

    async def attempt_mapping(
        self,
        internal_port: int,
        requested_external_port: int,
        description: str,
        protocol: str = "TCP",
    ) -> UPnPResult:
        self.attempts.append(
            {
                "internal_port": internal_port,
                "requested_external_port": requested_external_port,
                "description": description,
                "protocol": protocol,
            }
        )
        return UPnPResult(
            success=True,
            external_ip="198.51.100.1",
            external_port=requested_external_port,
            internal_port=internal_port,
        )

    async def delete_mapping(
        self,
        port: int,
        protocol: str = "TCP",
        *,
        owner: str = "",
        internal_port: int | None = None,
    ) -> bool:
        self.deletions.append(
            {"port": port, "protocol": protocol, "owner": owner, "internal_port": internal_port}
        )
        return True


def _mock_subprocess(pid: int = 99999) -> AsyncMock:
    proc = AsyncMock()
    proc.pid = pid
    proc.returncode = None
    proc.wait = AsyncMock(return_value=0)
    proc.terminate = MagicMock()
    proc.kill = MagicMock()
    proc.stdout = AsyncMock(readline=AsyncMock(return_value=b""))
    proc.stderr = AsyncMock(readline=AsyncMock(return_value=b""))
    return proc


@pytest.fixture(autouse=True)
async def _isolate_server_exposure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MCS_BACKUP_ENCRYPTION_KEY_PATH", str(tmp_path / "backup_key.bin"))
    init_active_panel_bind("127.0.0.1", 8000)

    await get_cloudflared_supervisor().stop()
    await get_playit_supervisor().stop()
    reset_cloudflared_supervisor()
    reset_playit_supervisor()
    reset_server_cloudflared_supervisors()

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
    reset_server_cloudflared_supervisors()


async def _grant_exposure(
    server_id: str, user_id: str, *, can_manage: bool, can_view: bool
) -> None:
    assert database._session_factory is not None
    now = datetime.now(UTC)
    async with database._session_factory() as session:
        session.add(
            ServerExposureGrantModel(
                id=uuid.uuid4().hex,
                server_id=server_id,
                user_id=user_id,
                can_manage=can_manage,
                can_view=can_view,
                created_at=now,
                updated_at=now,
            )
        )
        await session.commit()


async def _seed_claimed_agent() -> None:
    ciphertext = exposure_commands._panel_encryption().encrypt(b"valid-agent-secret")
    assert database._session_factory is not None
    async with database._session_factory() as session:
        repo = SQLHostAgentRepository(session)
        agent = await repo.get()
        agent.store_secret(ciphertext)
        await repo.save(agent)
        await session.commit()


# ===========================================================================
# Exposure API: Host Agent Endpoints, Server Grants & RBAC, End-to-End Flows
# ===========================================================================


class TestExposureApiAndGrants:
    async def test_agent_endpoints_permissions_claim_conflict_and_lifecycle(self) -> None:
        await seed_system_state()
        await seed_user("u-owner", "owner", role="owner")
        await seed_user("u-admin", "admin", role="admin")
        owner = await seed_api_key("u-owner", ["admin:full", "global:*"])
        cred_mgr = await seed_api_key("u-admin", ["exposure.credentials.manage"])

        with (
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()),
            patch(
                "app.modules.exposure.application.commands.generate_playit_claim_code",
                new_callable=AsyncMock,
                side_effect=[
                    ("abc123def4", "https://playit.gg/claim/abc123def4"),
                    ("def456abc7", "https://playit.gg/claim/def456abc7"),
                ],
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(side_effect=RuntimeError("offline")),
            ),
        ):
            async with open_test_client() as ac:
                status_resp = await ac.get("/api/v1/exposure/agent", headers=cred_mgr)
                assert status_resp.status_code == 200
                sdata = status_resp.json()
                assert sdata["claimed"] is False
                assert sdata["claim_active"] is False
                assert "secret_ciphertext" not in sdata

                # Claim is owner-only.
                assert (
                    await ac.post("/api/v1/exposure/agent/claim", headers=cred_mgr)
                ).status_code == 403

                claim1 = await ac.post("/api/v1/exposure/agent/claim", headers=owner)
                assert claim1.status_code == 201
                assert claim1.json()["claim_code"]
                assert claim1.json()["claim_url"]
                assert "expires_at" in claim1.json()

                # Second claim while active returns 409 CLAIM_ACTIVE.
                claim2 = await ac.post("/api/v1/exposure/agent/claim", headers=owner)
                assert claim2.status_code == 409
                assert claim2.json()["error_code"] == "CLAIM_ACTIVE"

                supervisor = get_playit_supervisor()
                with patch.object(supervisor, "_terminate_pid_direct") as terminate:
                    fresh = await ac.post(
                        "/api/v1/exposure/agent/claim?restart=true", headers=owner
                    )
                    assert fresh.status_code == 201
                    terminate.assert_awaited_once_with(99999)
                current = (await ac.get("/api/v1/exposure/agent", headers=owner)).json()
                assert current["claim_code"] == fresh.json()["claim_code"] == "def456abc7"
                assert current["claim_url"] == "https://playit.gg/claim/def456abc7"
                assert supervisor.claim_code == current["claim_code"]
                assert "secret_ciphertext" not in current

                reset = await ac.post("/api/v1/exposure/agent/reset", headers=owner)
                assert reset.status_code == 200
                assert reset.json()["claimed"] is False
                assert reset.json()["claim_code"] is None
                assert reset.json()["claim_url"] is None

                remove = await ac.post("/api/v1/exposure/credentials/remove", headers=owner)
                assert remove.status_code == 200
                assert remove.json()["success"] is True

                reconcile = await ac.post("/api/v1/exposure/agent/reconcile", headers=cred_mgr)
                assert reconcile.status_code == 200
                assert reconcile.json()["reconciled"] is True

                stop_all = await ac.post("/api/v1/exposure/stop-all", headers=owner)
                assert stop_all.status_code == 200
                assert stop_all.json()["disabled_count"] == 0

    async def test_server_exposure_grant_enforcement_and_owner_flow(self, tmp_path: Path) -> None:
        await seed_system_state()
        await seed_user("u-owner", "owner", role="owner")
        await seed_user("u-stranger", "stranger", role="member")
        await seed_user("u-grantee", "grantee", role="server_admin")
        await seed_server(
            "srv-api-1",
            "API Server",
            tmp_path / "srv1",
            port=25565,
            owner_id="u-owner",
            status="running",
        )
        await seed_server(
            "srv-deny", "Deny Server", tmp_path / "srv2", port=25575, owner_id="u-owner"
        )

        owner = await seed_api_key("u-owner", ["admin:full", "global:*"])
        stranger = await seed_api_key("u-stranger", ["server.{id}.exposure"])
        grantee = await seed_api_key(
            "u-grantee", ["server.{id}.exposure", "server.{id}.exposure.view"]
        )
        await _grant_exposure("srv-api-1", "u-grantee", can_manage=True, can_view=True)

        with (
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(side_effect=RuntimeError("offline")),
            ),
        ):
            async with open_test_client() as ac:
                # Stranger without grant is denied.
                assert (
                    await ac.get("/api/v1/servers/srv-api-1/exposure", headers=stranger)
                ).status_code == 403

                # Grant holder can create target and view exposure.
                assert (
                    await ac.post("/api/v1/servers/srv-api-1/exposure/targets", headers=grantee)
                ).status_code == 201
                assert (
                    await ac.get("/api/v1/servers/srv-api-1/exposure", headers=grantee)
                ).status_code == 200

                # Owner lifecycle: enable -> get -> list -> patch disable -> delete -> 404.
                en = await ac.put(
                    "/api/v1/servers/srv-api-1/exposure",
                    json={"method": "playit", "desired_state": "ENABLED"},
                    headers=owner,
                )
                assert en.status_code == 200
                assert en.json()["aggregate_status"] == "CLAIM_REQUIRED"
                assert en.json()["targets"][0]["local_port"] == 25565

                listed = await ac.get("/api/v1/servers/srv-api-1/exposure/targets", headers=owner)
                assert listed.status_code == 200
                assert len(listed.json()) == 1

                patched = await ac.patch(
                    "/api/v1/servers/srv-api-1/exposure",
                    json={"desired_state": "DISABLED"},
                    headers=owner,
                )
                assert patched.status_code == 200
                assert patched.json()["desired_state"] == "DISABLED"

                deleted = await ac.delete("/api/v1/servers/srv-api-1/exposure", headers=owner)
                assert deleted.status_code == 204

                missing = await ac.get("/api/v1/servers/nonexistent/exposure", headers=owner)
                assert missing.status_code == 404

                # Server on deny-listed RCON port 25575 is rejected with 422.
                deny = await ac.post("/api/v1/servers/srv-deny/exposure/targets", headers=owner)
                assert deny.status_code == 422

    async def test_server_exposure_api_auto_target_port_forward_and_cloudflare_tcp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await seed_system_state()
        await seed_user("u-owner", "owner", role="owner")
        await seed_server(
            "srv-pf", "PF Server", tmp_path / "pf", port=25565, owner_id="u-owner", status="running"
        )
        await seed_server(
            "srv-cf", "CF Server", tmp_path / "cf", port=25566, owner_id="u-owner", status="running"
        )
        owner = await seed_api_key("u-owner", ["admin:full", "global:*"])

        async with open_test_client() as ac:
            # Port forward enable auto-creates Java target when none exist; disable deletes mapping.
            mock_upnp = UPnPResult(
                success=True,
                external_ip="198.51.100.4",
                external_port=25565,
                internal_port=25565,
            )
            with patch(
                "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
                AsyncMock(return_value=mock_upnp),
            ):
                resp = await ac.put(
                    "/api/v1/servers/srv-pf/exposure",
                    json={"method": "port_forward", "desired_state": "ENABLED"},
                    headers=owner,
                )
                assert resp.status_code == 200
                assert resp.json()["aggregate_status"] == "ACTIVE"
                assert resp.json()["targets"][0]["public_address"] == "198.51.100.4:25565"

            with patch(
                "app.modules.exposure.application.commands.AsyncUPnPService.delete_mapping",
                AsyncMock(return_value=True),
            ) as mock_del:
                dis = await ac.patch(
                    "/api/v1/servers/srv-pf/exposure",
                    json={"desired_state": "DISABLED"},
                    headers=owner,
                )
                assert dis.status_code == 200
                assert dis.json()["aggregate_status"] == "DISABLED"
                mock_del.assert_awaited_once()

            # Cloudflare TCP requires warning acknowledgment (422 WARNING_NOT_ACKNOWLEDGED).
            warn_resp = await ac.put(
                "/api/v1/servers/srv-cf/exposure",
                json={
                    "method": "cloudflare_tcp",
                    "desired_state": "ENABLED",
                    "cloudflare_token": "cf-token-123",
                    "hostname": "play.example.com",
                },
                headers=owner,
            )
            assert warn_resp.status_code == 422
            assert warn_resp.json()["error_code"] == "WARNING_NOT_ACKNOWLEDGED"
            assert "Modflared" in warn_resp.json()["error"]

            # Cloudflare TCP roundtrip enable/disable.
            sup = _FakeServerSupervisor()
            monkeypatch.setattr(
                exposure_commands, "CloudflareClient", lambda _tok: _FakeCloudflareClient()
            )
            monkeypatch.setattr(
                exposure_commands, "get_server_cloudflared_supervisor", lambda _sid: sup
            )
            en_cf = await ac.put(
                "/api/v1/servers/srv-cf/exposure",
                json={
                    "method": "cloudflare_tcp",
                    "desired_state": "ENABLED",
                    "cloudflare_token": "cf-token-123",
                    "hostname": "play.example.com",
                    "acknowledged_warning": True,
                },
                headers=owner,
            )
            assert en_cf.status_code == 200
            assert en_cf.json()["has_cloudflare_credentials"] is True
            assert en_cf.json()["targets"][0]["public_address"] == "play.example.com"
            assert sup.is_running is True

            dis_cf = await ac.patch(
                "/api/v1/servers/srv-cf/exposure",
                json={"desired_state": "DISABLED"},
                headers=owner,
            )
            assert dis_cf.status_code == 200
            assert dis_cf.json()["aggregate_status"] == "DISABLED"
            assert sup.is_running is False


# ===========================================================================
# Derived Aggregate State, Desired Agent Running, SSRF, Recovery, Router F058
# ===========================================================================


class TestDerivedStateAndSecurityRegressions:
    @pytest.mark.parametrize(
        "method",
        [ExposureMethod.PLAYIT, ExposureMethod.CLOUDFLARE_TCP, ExposureMethod.PORT_FORWARD],
    )
    async def test_main_crash_defers_owned_route(self, method, tmp_path: Path) -> None:
        from app.modules.server.domain.events import ServerCrashedEvent
        from app.modules.shared.value_objects import ServerId

        sid = "offline-main"
        await seed_server(sid, "Offline", tmp_path, status="crashed")
        route = ServerExposure(
            server_id=sid, id="route", method=method, desired_state=DesiredState.ENABLED
        )
        route._targets.append(
            ServerExposureTarget(
                id="java",
                exposure_id="route",
                local_port=25565,
                status=ExposureStatus.ACTIVE,
                public_address="host.example:25565",
                playit_tunnel_id="owned" if method == ExposureMethod.PLAYIT else None,
            )
        )
        _fold_aggregate(route)
        async with UnitOfWork() as uow:
            await SQLServerExposureRepository(uow.session).save(route)
        connector = _FakeServerSupervisor()
        with (
            patch.object(
                exposure_commands, "get_server_cloudflared_supervisor", return_value=connector
            ),
            patch.object(
                exposure_commands, "_detach_target", AsyncMock(return_value=True)
            ) as detach,
            patch.object(exposure_commands, "_stop_playit_supervisor_if_idle", AsyncMock()),
            patch.object(exposure_commands, "_delete_owned_playit_route", AsyncMock()) as delete,
        ):
            await exposure_commands.DeferCrashedExposure().handle(
                ServerCrashedEvent(ServerId(sid), 137)
            )
        delete.assert_not_called()
        async with UnitOfWork() as uow:
            saved = await SQLServerExposureRepository(uow.session).get(sid, branch_name="main")
        assert saved.desired_state == DesiredState.ENABLED
        assert saved.aggregate_status == ExposureStatus.PENDING_START
        if method == ExposureMethod.PLAYIT:
            detach.assert_not_called()
            assert saved.targets[0].playit_tunnel_id == "owned"
            assert saved.targets[0].public_address == "host.example:25565"
        elif method == ExposureMethod.CLOUDFLARE_TCP:
            assert connector.stops == 1
        else:
            detach.assert_awaited_once()

    @pytest.mark.parametrize(
        "desired_state,target_statuses,expected",
        [
            (DesiredState.DISABLED, [ExposureStatus.ACTIVE], ExposureStatus.DISABLED),
            (DesiredState.DISABLED, [ExposureStatus.ERROR], ExposureStatus.DISABLED),
            (DesiredState.DISABLED, [ExposureStatus.CLAIM_REQUIRED], ExposureStatus.DISABLED),
            (DesiredState.ENABLED, [ExposureStatus.ACTIVE], ExposureStatus.ACTIVE),
            (
                DesiredState.ENABLED,
                [ExposureStatus.ERROR, ExposureStatus.ACTIVE],
                ExposureStatus.ERROR,
            ),
            (
                DesiredState.ENABLED,
                [ExposureStatus.CLAIM_REQUIRED, ExposureStatus.ACTIVE],
                ExposureStatus.CLAIM_REQUIRED,
            ),
        ],
    )
    def test_fold_aggregate_precedence(
        self,
        desired_state: DesiredState,
        target_statuses: list[ExposureStatus],
        expected: ExposureStatus,
    ) -> None:
        exposure = ServerExposure(
            server_id="srv-fold",
            method=ExposureMethod.PLAYIT,
            id="exp-fold",
            desired_state=desired_state,
        )
        for st in target_statuses:
            exposure._targets.append(
                ServerExposureTarget(exposure_id="exp-fold", local_port=25565, status=st)
            )
        _fold_aggregate(exposure)
        assert exposure.aggregate_status == expected

    @pytest.mark.parametrize(
        "configs,expected_running",
        [
            ([("s1", ExposureMethod.PLAYIT, DesiredState.ENABLED)], True),
            ([("s1", ExposureMethod.PORT_FORWARD, DesiredState.ENABLED)], False),
            ([("s1", ExposureMethod.CLOUDFLARE_TCP, DesiredState.ENABLED)], False),
            (
                [
                    ("s1", ExposureMethod.PLAYIT, DesiredState.ENABLED),
                    ("s2", ExposureMethod.PORT_FORWARD, DesiredState.ENABLED),
                ],
                True,
            ),
            (
                [
                    ("s1", ExposureMethod.PLAYIT, DesiredState.DISABLED),
                    ("s2", ExposureMethod.PORT_FORWARD, DesiredState.ENABLED),
                ],
                False,
            ),
        ],
    )
    async def test_reconcile_derives_desired_agent_running(
        self,
        tmp_path: Path,
        configs: list[tuple[str, ExposureMethod, DesiredState]],
        expected_running: bool,
    ) -> None:
        assert database._session_factory is not None
        for idx, (sid, _method, _desired) in enumerate(configs):
            await seed_server(sid, f"Srv {sid}", tmp_path / sid, port=25565 + idx)
        async with database._session_factory() as session:
            repo = SQLServerExposureRepository(session)
            for sid, method, desired in configs:
                await repo.save(
                    ServerExposure(
                        server_id=sid, method=method, id=f"exp_{sid}", desired_state=desired
                    )
                )
            agent_repo = SQLHostAgentRepository(session)
            agent = await agent_repo.get()
            assert agent.desired_agent_running is False
            await agent_repo.save(agent)
            await session.commit()

        await ReconcileExposureHandler(EventBus()).handle(ReconcileExposureCommand())

        async with database._session_factory() as session:
            agent = await SQLHostAgentRepository(session).get()
            assert agent.desired_agent_running is expected_running

    async def test_compute_desired_agent_running_covers_server_and_panel(
        self, tmp_path: Path
    ) -> None:
        await _seed_claimed_agent()
        await seed_server("srv-agent", "Agent Srv", tmp_path / "ag", port=25565)
        bus = EventBus()

        with (
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(side_effect=RuntimeError("offline")),
            ),
        ):
            async with UnitOfWork() as uow:
                assert await compute_desired_agent_running(uow.session) is False

            await EnableServerExposureHandler(bus).handle(
                EnableServerExposureCommand(server_id="srv-agent")
            )
            async with UnitOfWork() as uow:
                assert await compute_desired_agent_running(uow.session) is True

            await DisableServerExposureHandler(bus).handle(
                DisableServerExposureCommand(server_id="srv-agent")
            )
            async with UnitOfWork() as uow:
                assert await compute_desired_agent_running(uow.session) is False

            await SetPanelExposureHandler(bus).handle(
                SetPanelExposureCommand(method="playit_http", desired_state="ENABLED")
            )
            async with UnitOfWork() as uow:
                assert await compute_desired_agent_running(uow.session) is True

    def test_exposure_ssrf_probe_blocks_dns_internal_and_invalid_ports(self) -> None:
        fake_loopback = [(2, 1, 6, "", ("127.0.0.1", 0))]
        fake_metadata = [(2, 1, 6, "", ("169.254.169.254", 0))]
        fake_public = [(2, 1, 6, "", ("93.184.216.34", 0))]

        with patch("socket.getaddrinfo", return_value=fake_loopback):
            assert _is_blocked_ssrf_probe_host("127.0.0.1.nip.io") is True
        with patch("socket.getaddrinfo", return_value=fake_metadata):
            assert _is_blocked_ssrf_probe_host("metadata.nip.io") is True
        with patch("socket.getaddrinfo", return_value=fake_public):
            assert _is_blocked_ssrf_probe_host("play.example.com") is False

        bad_port_payload = {
            "desired_state": "ENABLED",
            "aggregate_status": "ACTIVE",
            "targets": [{"service_type": "java", "public_address": "play.example.com:70000"}],
        }
        assert _parse_probe_host_port(bad_port_payload) is None

    def test_exposure_target_allows_claim_required_from_recovery_states(self) -> None:
        for start_status in (
            ExposureStatus.CLAIM_REQUIRED,
            ExposureStatus.ERROR,
            ExposureStatus.DEGRADED,
            ExposureStatus.RECLAIM_REQUIRED,
            ExposureStatus.STOPPED,
        ):
            target = ServerExposureTarget(
                exposure_id="exp-1",
                id="t1",
                service_type=ServiceType.JAVA,
                protocol=TargetProtocol.TCP,
                local_port=25565,
                status=start_status,
            )
            target._transition_to(ExposureStatus.CLAIM_REQUIRED)
            assert target.status == ExposureStatus.CLAIM_REQUIRED

    async def test_f058_exposure_router_checks_command_results(self) -> None:
        mock_cmd_bus = MagicMock(spec=CommandBus)
        mock_cmd_bus.send = AsyncMock(
            return_value=CommandResult(
                success=False, error="Exposure not found", error_code="NOT_FOUND"
            )
        )
        with pytest.raises(MCSError) as exc_not_found:
            await remove_server_exposure(
                server_id="s1",
                command_bus=mock_cmd_bus,
                current_user={"user_id": "u1"},
            )
        assert exc_not_found.value.http_status == 404

        mock_cmd_bus.send = AsyncMock(
            return_value=CommandResult(success=False, error="Port conflict", error_code="CONFLICT")
        )
        with pytest.raises(MCSError) as exc_conflict:
            await delete_server_port(
                server_id="s1",
                port_id="p1",
                branch=None,
                command_bus=mock_cmd_bus,
                current_user={"user_id": "u1"},
            )
        assert exc_conflict.value.http_status == 409


# ===========================================================================
# ISS-017: UnitOfWork Commits Before External Network Calls
# ===========================================================================


class TestUoWCommitsBeforeNetworkCalls:
    async def test_uow_commits_before_upnp_network_call(self, tmp_path: Path) -> None:
        await seed_server("srv-iss017-1", "ISS017-1", tmp_path / "i1", port=25565, status="running")
        bus = EventBus()
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-iss017-1")
        )

        call_order: list[str] = []
        orig_commit = UnitOfWork.commit

        async def tracking_commit(self: UnitOfWork) -> None:
            call_order.append("uow_commit")
            await orig_commit(self)

        async def tracking_attempt_mapping(*_args, **_kwargs) -> UPnPResult:
            call_order.append("network_upnp_mapping")
            return UPnPResult(
                success=True,
                external_ip="198.51.100.1",
                external_port=25565,
                internal_port=25565,
            )

        with (
            patch.object(UnitOfWork, "commit", tracking_commit),
            patch(
                "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
                side_effect=tracking_attempt_mapping,
            ),
        ):
            res = await SetServerExposureHandler(bus).handle(
                SetServerExposureCommand(
                    server_id="srv-iss017-1",
                    method="port_forward",
                    desired_state="ENABLED",
                )
            )
            assert res.success is True
            assert call_order.index("uow_commit") < call_order.index("network_upnp_mapping")

    async def test_network_failure_does_not_fail_db_transaction(self, tmp_path: Path) -> None:
        await seed_server("srv-iss017-2", "ISS017-2", tmp_path / "i2", port=25566, status="running")
        bus = EventBus()
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-iss017-2")
        )

        failing = UPnPResult(
            success=False,
            error_code="UPNP_DISCOVERY_TIMEOUT",
            error_message="Gateway device did not respond within timeout",
        )
        with patch(
            "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
            AsyncMock(return_value=failing),
        ):
            res = await SetServerExposureHandler(bus).handle(
                SetServerExposureCommand(
                    server_id="srv-iss017-2",
                    method="port_forward",
                    desired_state="ENABLED",
                )
            )
            assert res.success is True
            assert res.data["desired_state"] == "ENABLED"
            assert res.data["targets"][0]["status"] == "ERROR"
            assert res.data["targets"][0]["error_code"] == "UPNP_DISCOVERY_TIMEOUT"


# ===========================================================================
# Multi-Target Companion Ports, Protocol Compatibility & Deny-List
# ===========================================================================


class TestMultiTargetCompanionPorts:
    async def test_register_companion_ports_validation_and_duplicates(self, tmp_path: Path) -> None:
        await seed_server("srv-mp-1", "Survival", tmp_path / "mp1", port=25565, status="running")
        bus = EventBus()
        reg = RegisterServerPortHandler(bus)

        # Valid Bedrock UDP registration.
        res = await reg.handle(
            RegisterServerPortCommand(
                server_id="srv-mp-1",
                service_type="bedrock",
                protocol="udp",
                port=19132,
                name="Bedrock Edition",
            )
        )
        assert res.success is True
        assert res.data["port"] == 19132

        ports = await ListServerPortsHandler().handle(ListServerPortsQuery(server_id="srv-mp-1"))
        assert len(ports) == 1 and ports[0]["service_type"] == "bedrock"

        # Registering java in companion ports is rejected.
        with pytest.raises(InvalidServiceTypeError):
            await reg.handle(
                RegisterServerPortCommand(
                    server_id="srv-mp-1", service_type="java", protocol="tcp", port=25565
                )
            )

        # Deny-listed RCON port rejected.
        with pytest.raises(InvalidValueError) as exc:
            await reg.handle(
                RegisterServerPortCommand(
                    server_id="srv-mp-1", service_type="voice", protocol="udp", port=25575
                )
            )
        assert exc.value.details["field"] == "port"

        # Duplicate service type rejected (409).
        with pytest.raises(PortAlreadyRegisteredError):
            await reg.handle(
                RegisterServerPortCommand(
                    server_id="srv-mp-1", service_type="bedrock", protocol="udp", port=19133
                )
            )

        # Duplicate port/protocol rejected (409).
        with pytest.raises(PortAlreadyRegisteredError):
            await reg.handle(
                RegisterServerPortCommand(
                    server_id="srv-mp-1", service_type="voice", protocol="udp", port=19132
                )
            )

        # Nonexistent server rejected (404).
        with pytest.raises(NotFoundError):
            await reg.handle(
                RegisterServerPortCommand(
                    server_id="srv-missing", service_type="bedrock", protocol="udp", port=19132
                )
            )
        with pytest.raises(NotFoundError):
            await GetServerExposureHandler().handle(GetServerExposureQuery(server_id="srv-missing"))

    async def test_create_multi_targets_coexistence_and_rejections(self, tmp_path: Path) -> None:
        await seed_server("srv-mp-2", "Survival", tmp_path / "mp2", port=25565, status="running")
        bus = EventBus()
        reg = RegisterServerPortHandler(bus)
        create_target = CreateExposureTargetHandler(bus)

        # Unregistered companion service rejected.
        with pytest.raises(UnregisteredPortError):
            await create_target.handle(
                CreateExposureTargetCommand(
                    server_id="srv-mp-2",
                    service_type="bedrock",
                    protocol="udp",
                    local_port=19132,
                )
            )

        await reg.handle(
            RegisterServerPortCommand(
                server_id="srv-mp-2", service_type="bedrock", protocol="udp", port=19132
            )
        )
        await reg.handle(
            RegisterServerPortCommand(
                server_id="srv-mp-2", service_type="voice", protocol="udp", port=24454
            )
        )
        await reg.handle(
            RegisterServerPortCommand(
                server_id="srv-mp-2", service_type="bluemap", protocol="tcp", port=8100
            )
        )

        # Wrong protocol for bedrock rejected.
        with pytest.raises(InvalidValueError) as exc:
            await create_target.handle(
                CreateExposureTargetCommand(
                    server_id="srv-mp-2", service_type="bedrock", protocol="tcp"
                )
            )
        assert exc.value.details["field"] == "protocol"

        # Omitted fields auto-create Java TCP target; companion targets coexist.
        java_res = await create_target.handle(CreateExposureTargetCommand(server_id="srv-mp-2"))
        assert (
            java_res.data["service_type"],
            java_res.data["protocol"],
            java_res.data["local_port"],
        ) == (
            "java",
            "tcp",
            25565,
        )
        await create_target.handle(
            CreateExposureTargetCommand(server_id="srv-mp-2", service_type="bedrock")
        )
        await create_target.handle(
            CreateExposureTargetCommand(server_id="srv-mp-2", service_type="voice")
        )
        await create_target.handle(
            CreateExposureTargetCommand(server_id="srv-mp-2", service_type="bluemap")
        )

        # Duplicate service target rejected.
        with pytest.raises(DuplicateTargetError):
            await create_target.handle(
                CreateExposureTargetCommand(server_id="srv-mp-2", service_type="bedrock")
            )

        targets = await ListExposureTargetsHandler().handle(
            ListExposureTargetsQuery(server_id="srv-mp-2")
        )
        assert {t["service_type"] for t in targets} == {"java", "bedrock", "voice", "bluemap"}

    async def test_cloudflare_tcp_rejects_udp_and_allows_bluemap_tcp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await seed_server("srv-cf-udp1", "CF1", tmp_path / "c1", port=25565, status="running")
        await seed_server("srv-cf-udp2", "CF2", tmp_path / "c2", port=25566, status="running")
        await seed_server("srv-cf-bm", "CF3", tmp_path / "c3", port=25567, status="running")
        bus = EventBus()

        fake_client = _FakeCloudflareClient()
        monkeypatch.setattr(exposure_commands, "CloudflareClient", lambda _t: fake_client)
        monkeypatch.setattr(
            exposure_commands,
            "get_server_cloudflared_supervisor",
            lambda _sid: _FakeServerSupervisor(),
        )

        # 1. Rejects adding UDP target to an active cloudflare_tcp server.
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-cf-udp1", service_type="java")
        )
        await SetServerExposureHandler(bus).handle(
            SetServerExposureCommand(
                server_id="srv-cf-udp1",
                method="cloudflare_tcp",
                desired_state="ENABLED",
                cloudflare_token="tok",
                hostname="play.example.com",
                acknowledged_warning=True,
            )
        )
        await RegisterServerPortHandler(bus).handle(
            RegisterServerPortCommand(
                server_id="srv-cf-udp1", service_type="bedrock", protocol="udp", port=19132
            )
        )
        with pytest.raises(MethodProtocolIncompatibleError):
            await CreateExposureTargetHandler(bus).handle(
                CreateExposureTargetCommand(server_id="srv-cf-udp1", service_type="bedrock")
            )

        # 2. Rejects enabling cloudflare_tcp when server already has UDP target.
        await RegisterServerPortHandler(bus).handle(
            RegisterServerPortCommand(
                server_id="srv-cf-udp2", service_type="bedrock", protocol="udp", port=19132
            )
        )
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-cf-udp2", service_type="bedrock")
        )
        with pytest.raises(MethodProtocolIncompatibleError):
            await SetServerExposureHandler(bus).handle(
                SetServerExposureCommand(
                    server_id="srv-cf-udp2",
                    method="cloudflare_tcp",
                    desired_state="ENABLED",
                    cloudflare_token="tok",
                    hostname="play2.example.com",
                    acknowledged_warning=True,
                )
            )

        # 3. Allows Java TCP + BlueMap TCP with distinct ingress rules.
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(
                server_id="srv-cf-bm", service_type="java", public_address="mc.example.com"
            )
        )
        await RegisterServerPortHandler(bus).handle(
            RegisterServerPortCommand(
                server_id="srv-cf-bm", service_type="bluemap", protocol="tcp", port=8100
            )
        )
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(
                server_id="srv-cf-bm", service_type="bluemap", public_address="map.example.com"
            )
        )
        fake_client.ingresses.clear()
        res = await SetServerExposureHandler(bus).handle(
            SetServerExposureCommand(
                server_id="srv-cf-bm",
                method="cloudflare_tcp",
                desired_state="ENABLED",
                cloudflare_token="tok",
                hostname="mc.example.com",
                acknowledged_warning=True,
            )
        )
        assert res.success is True
        rules = fake_client.ingresses[0][1]
        assert rules == [
            {"hostname": "mc.example.com", "service": "tcp://127.0.0.1:25567"},
            {"hostname": "map.example.com", "service": "tcp://127.0.0.1:8100"},
            {"service": "http_status:404"},
        ]

    async def test_multi_target_upnp_playit_delete_port_and_stop_all(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await seed_server("srv-m1", "M1", tmp_path / "m1", port=25565, status="running")
        await seed_server("srv-m2", "M2", tmp_path / "m2", port=25566, status="running")
        bus = EventBus()

        fake_upnp = _FakeUPnPService()
        monkeypatch.setattr(exposure_commands, "AsyncUPnPService", lambda: fake_upnp)

        reg = await RegisterServerPortHandler(bus).handle(
            RegisterServerPortCommand(
                server_id="srv-m1", service_type="bedrock", protocol="udp", port=19132
            )
        )
        port_id = reg.data["id"]

        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-m1", service_type="java")
        )
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-m1", service_type="bedrock")
        )

        # Enable UPnP maps both TCP and UDP.
        await SetServerExposureHandler(bus).handle(
            SetServerExposureCommand(
                server_id="srv-m1", method="port_forward", desired_state="ENABLED"
            )
        )
        assert {a["protocol"] for a in fake_upnp.attempts} == {"TCP", "UDP"}

        # Deleting registered port removes Bedrock target and deletes UDP mapping.
        del_res = await DeleteServerPortHandler(bus).handle(
            DeleteServerPortCommand(server_id="srv-m1", port_id=port_id)
        )
        assert del_res.success is True
        remaining = await ListExposureTargetsHandler().handle(
            ListExposureTargetsQuery(server_id="srv-m1")
        )
        assert [t["service_type"] for t in remaining] == ["java"]
        assert any(d["protocol"] == "UDP" and d["port"] == 19132 for d in fake_upnp.deletions)

        # Re-add Bedrock on m1 and enable m2, then StopAll cleans both servers' TCP + UDP mappings.
        await RegisterServerPortHandler(bus).handle(
            RegisterServerPortCommand(
                server_id="srv-m1", service_type="bedrock", protocol="udp", port=19132
            )
        )
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-m1", service_type="bedrock")
        )
        await SetServerExposureHandler(bus).handle(
            SetServerExposureCommand(
                server_id="srv-m2", method="port_forward", desired_state="ENABLED"
            )
        )
        fake_upnp.deletions.clear()
        stop_res = await StopAllExposuresHandler(bus).handle(StopAllExposuresCommand())
        assert stop_res.data["disabled_count"] == 2
        assert {d["protocol"] for d in fake_upnp.deletions} == {"TCP", "UDP"}

    async def test_multi_target_partial_error_folds_to_error_and_playit_instructions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_claimed_agent()
        await seed_server("srv-fold-mp", "Fold", tmp_path / "f1", port=25565, status="running")
        bus = EventBus()

        await RegisterServerPortHandler(bus).handle(
            RegisterServerPortCommand(
                server_id="srv-fold-mp", service_type="bedrock", protocol="udp", port=19132
            )
        )
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-fold-mp", service_type="java")
        )
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-fold-mp", service_type="bedrock")
        )

        # Playit provisions Bedrock UDP setup instructions.
        with (
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(side_effect=RuntimeError("offline")),
            ),
        ):
            await EnableServerExposureHandler(bus).handle(
                EnableServerExposureCommand(server_id="srv-fold-mp")
            )
            targets = await ListExposureTargetsHandler().handle(
                ListExposureTargetsQuery(server_id="srv-fold-mp")
            )
            bedrock = next(t for t in targets if t["service_type"] == "bedrock")
            assert "Bedrock (UDP)" in bedrock["setup_instructions"]
            assert "19132" in bedrock["setup_instructions"]

        # Switch to port_forward where TCP succeeds and UDP fails -> aggregate ERROR.
        fake_upnp = _FakeUPnPService()

        async def _partial_attempt(
            internal_port: int,
            requested_external_port: int,
            description: str,
            protocol: str = "TCP",
        ) -> UPnPResult:
            _ = (internal_port, description)
            if protocol == "UDP":
                return UPnPResult(success=False, error_code="UPNP_TIMEOUT", error_message="Timeout")
            return UPnPResult(
                success=True, external_ip="1.2.3.4", external_port=requested_external_port
            )

        fake_upnp.attempt_mapping = _partial_attempt  # type: ignore[method-assign]
        monkeypatch.setattr(exposure_commands, "AsyncUPnPService", lambda: fake_upnp)

        from app.modules.exposure.infrastructure.playit_api import PlayitRundataDto

        with patch(
            "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
            AsyncMock(return_value=PlayitRundataDto("a", "s", "r", [])),
        ):
            res = await SetServerExposureHandler(bus).handle(
                SetServerExposureCommand(
                    server_id="srv-fold-mp", method="port_forward", desired_state="ENABLED"
                )
            )
        assert res.data["aggregate_status"] == ExposureStatus.ERROR.value


class TestJavaEndpointSrvResolution:
    """Hermetic SRV resolution for bare Java probe addresses (all DNS mocked)."""

    def _srv(self, priority: int, target: str, port: int) -> SimpleNamespace:
        return SimpleNamespace(priority=priority, target=target, port=port)

    def test_parse_probe_host_port_bare_explicit_and_invalid(self) -> None:
        base = {
            "desired_state": "ENABLED",
            "method": "playit",
            "targets": [
                {
                    "service_type": "java",
                    "protocol": "tcp",
                    "status": "ACTIVE",
                    "public_address": "play.example.com",
                }
            ],
        }
        assert _parse_probe_host_port(base) == ("play.example.com", None)
        base["targets"][0]["public_address"] = "play.example.com:25599"
        assert _parse_probe_host_port(base) == ("play.example.com", 25599)
        base["targets"][0]["public_address"] = "play.example.com:notaport"
        assert _parse_probe_host_port(base) is None
        base["targets"][0]["public_address"] = "play.example.com:0"
        assert _parse_probe_host_port(base) is None

    async def test_explicit_port_and_ip_literal_skip_dns_lookup(self) -> None:
        with patch(
            "app.api.v1.routers.exposure.dns.asyncresolver.resolve",
            new_callable=AsyncMock,
        ) as mock_resolve:
            assert await _java_endpoint("play.example.com", 25599) == (
                "play.example.com",
                25599,
            )
            assert await _java_endpoint("93.184.216.34", None) == ("93.184.216.34", 25565)
            assert await _java_endpoint("2001:4860:4860::8888", None) == (
                "2001:4860:4860::8888",
                25565,
            )
        mock_resolve.assert_not_awaited()

    async def test_srv_lowest_priority_target_and_port_win(self) -> None:
        records = [
            self._srv(20, "backup.example.com.", 25566),
            self._srv(10, "srv.example.com.", 25599),
            self._srv(30, "last.example.com.", 25567),
        ]
        with patch(
            "app.api.v1.routers.exposure.dns.asyncresolver.resolve",
            new_callable=AsyncMock,
            return_value=records,
        ) as mock_resolve:
            assert await _java_endpoint("play.example.com", None) == (
                "srv.example.com",
                25599,
            )
        mock_resolve.assert_awaited_once_with(
            "_minecraft._tcp.play.example.com.", "SRV", lifetime=2.0, search=False
        )

    @pytest.mark.parametrize(
        "error",
        [
            dns.resolver.NXDOMAIN("_minecraft._tcp.play.example.com."),
            dns.resolver.NoAnswer(
                "_minecraft._tcp.play.example.com.", dns.rdatatype.SRV, dns.rdataclass.IN
            ),
        ],
    )
    async def test_srv_nxdomain_and_noanswer_fall_back_to_default_port(
        self, error: Exception
    ) -> None:
        with patch(
            "app.api.v1.routers.exposure.dns.asyncresolver.resolve",
            new_callable=AsyncMock,
            side_effect=error,
        ):
            assert await _java_endpoint("play.example.com", None) == (
                "play.example.com",
                25565,
            )

    @pytest.mark.parametrize(
        "host",
        ["mc.example.ply.gg", "mc.example.playit.gg", "mc.example.playit.plus"],
    )
    @pytest.mark.parametrize(
        "make_error",
        [
            lambda host: dns.resolver.NXDOMAIN(f"_minecraft._tcp.{host}."),
            lambda host: dns.resolver.NoAnswer(
                f"_minecraft._tcp.{host}.", dns.rdatatype.SRV, dns.rdataclass.IN
            ),
        ],
        ids=["nxdomain", "noanswer"],
    )
    async def test_srv_missing_on_playit_host_propagates_instead_of_default_port(
        self, host: str, make_error: Callable[[str], Exception]
    ) -> None:
        error = make_error(host)
        with (
            patch(
                "app.api.v1.routers.exposure.dns.asyncresolver.resolve",
                new_callable=AsyncMock,
                side_effect=error,
            ),
            pytest.raises(type(error)),
        ):
            await _java_endpoint(host, None)

    async def test_srv_timeout_propagates_for_diagnostic_mapping(self) -> None:
        with (
            patch(
                "app.api.v1.routers.exposure.dns.asyncresolver.resolve",
                new_callable=AsyncMock,
                side_effect=dns.exception.Timeout("timed out"),
            ),
            pytest.raises(dns.exception.Timeout),
        ):
            await _java_endpoint("play.example.com", None)

    async def test_srv_invalid_record_raises_dns_exception(self) -> None:
        with (
            patch(
                "app.api.v1.routers.exposure.dns.asyncresolver.resolve",
                new_callable=AsyncMock,
                return_value=[self._srv(10, "srv.example.com.", 0)],
            ),
            pytest.raises(dns.exception.DNSException),
        ):
            await _java_endpoint("play.example.com", None)

    async def test_slp_dials_pinned_ip_with_original_handshake_host(self) -> None:
        import json as _json

        from app.modules.versioning.infrastructure.mc_slp import (
            _encode_varint,
            _pack_packet,
            probe_minecraft_slp,
        )

        payload = _json.dumps(
            {
                "version": {"name": "Purpur 1.21.11", "protocol": 770},
                "players": {"max": 20, "online": 2},
                "description": {"text": "Hi"},
            }
        ).encode("utf-8")
        buffered = _pack_packet(0x00, _encode_varint(len(payload)) + payload) + _pack_packet(
            0x01, b"12345678"
        )

        class _FakeReader:
            def __init__(self, data: bytes) -> None:
                self._buf = bytearray(data)

            async def readexactly(self, n: int) -> bytes:
                chunk = bytes(self._buf[:n])
                del self._buf[:n]
                if len(chunk) < n:
                    raise EOFError("short read")
                return chunk

        class _FakeWriter:
            def __init__(self) -> None:
                self.writes: list[bytes] = []

            def write(self, data: bytes) -> None:
                self.writes.append(bytes(data))

            async def drain(self) -> None:
                return None

            def close(self) -> None:
                return None

            async def wait_closed(self) -> None:
                return None

        writer = _FakeWriter()
        with patch(
            "asyncio.open_connection",
            new_callable=AsyncMock,
            return_value=(_FakeReader(buffered), writer),
        ) as mock_open:
            res = await probe_minecraft_slp(
                "93.184.216.34", 25599, timeout_seconds=2.0, handshake_host="play.example.com"
            )

        mock_open.assert_awaited_once_with("93.184.216.34", 25599)
        joined = b"".join(writer.writes)
        assert b"play.example.com" in joined
        assert b"93.184.216.34" not in joined
        assert res.reachable is True
        assert res.version_name == "Purpur 1.21.11"

    async def test_slp_connection_reset_is_diagnosed_with_pinned_target(self) -> None:
        from app.modules.versioning.infrastructure.mc_slp import probe_minecraft_slp

        with patch(
            "asyncio.open_connection",
            new_callable=AsyncMock,
            side_effect=ConnectionResetError("reset by peer"),
        ) as mock_open:
            res = await probe_minecraft_slp(
                "93.184.216.34", 25599, timeout_seconds=2.0, handshake_host="play.example.com"
            )

        mock_open.assert_awaited_once_with("93.184.216.34", 25599)
        assert res.reachable is False
        assert res.error is not None
        assert "93.184.216.34:25599" in res.error
        assert "reset by peer" in res.error


class TestReachabilityProbeStates:
    """Probe prerequisites must be explicit instead of an opaque unknown result."""

    def _ready_payload(self) -> dict:
        return {
            "method": "playit",
            "desired_state": "ENABLED",
            "aggregate_status": "ACTIVE",
            "branch_runtime_status": "running",
            "targets": [
                {
                    "service_type": "java",
                    "protocol": "tcp",
                    "status": "ACTIVE",
                    "public_address": "mc.example.com:25565",
                }
            ],
        }

    def test_classify_tunnel_starting_when_aggregate_starting(self) -> None:
        payload = self._ready_payload()
        payload["aggregate_status"] = "STARTING"
        payload["targets"][0]["status"] = "STARTING"
        payload["targets"][0]["public_address"] = None
        result = _classify_probe_prerequisite(payload)
        assert result is not None
        assert result[0] == "tunnel_starting"
        assert result[2] == "Tunnel is still starting — wait a moment and try again."

    def test_classify_server_offline_when_server_stopped(self) -> None:
        payload = self._ready_payload()
        payload["branch_runtime_status"] = "stopped"
        result = _classify_probe_prerequisite(payload)
        assert result is not None
        assert result[0] == "server_offline"
        assert "start the server" in result[2]

    def test_classify_branch_starting_waits_instead_of_offline_or_probe(self) -> None:
        payload = self._ready_payload()
        payload["branch_runtime_status"] = "starting"
        result = _classify_probe_prerequisite(payload)
        assert result is not None
        assert result[0] == "tunnel_starting"
        assert result[1] == "starting"
        assert result[2] == "Server is starting."

    def test_classify_unsupported_for_cloudflare_tcp(self) -> None:
        payload = self._ready_payload()
        payload["method"] = "cloudflare_tcp"
        result = _classify_probe_prerequisite(payload)
        assert result is not None
        assert result[0] == "unsupported_method"

    def test_classify_not_configured_when_disabled(self) -> None:
        payload = self._ready_payload()
        payload["desired_state"] = "DISABLED"
        result = _classify_probe_prerequisite(payload)
        assert result is not None
        assert result[0] == "not_configured"

    def test_classify_none_when_tunnel_and_server_ready(self) -> None:
        assert _classify_probe_prerequisite(self._ready_payload()) is None

    def test_classify_claim_required_without_address(self) -> None:
        payload = self._ready_payload()
        payload["aggregate_status"] = "CLAIM_REQUIRED"
        payload["targets"][0]["status"] = "CLAIM_REQUIRED"
        payload["targets"][0]["public_address"] = None
        result = _classify_probe_prerequisite(payload)
        assert result is not None
        assert result[0] == "claim_required"
        assert result[1] == "claim_required"

    def test_classify_error_without_resolvable_endpoint(self) -> None:
        payload = self._ready_payload()
        payload["aggregate_status"] = "ERROR"
        payload["targets"][0]["status"] = "ERROR"
        payload["targets"][0]["public_address"] = None
        result = _classify_probe_prerequisite(payload)
        assert result is not None
        assert result[0] == "error"
        assert result[1] == "error"

    async def _seed_probe_server(
        self,
        tmp_path: Path,
        server_id: str,
        *,
        server_status: str,
        method: ExposureMethod,
        target_status: ExposureStatus,
        public_address: str | None,
    ) -> dict:
        await seed_server(
            server_id,
            f"Probe {server_id}",
            tmp_path / server_id,
            port=25565,
            owner_id="u-owner",
            status=server_status,
        )
        exposure = ServerExposure(
            server_id=server_id,
            method=method,
            id=f"exp-{server_id}",
            desired_state=DesiredState.ENABLED,
        )
        exposure._targets.append(
            ServerExposureTarget(
                exposure_id=f"exp-{server_id}",
                id=f"tgt-{server_id}",
                local_port=25565,
                public_address=public_address,
                status=target_status,
            )
        )
        async with database._session_factory() as session:
            await SQLServerExposureRepository(session).save(exposure)
            await session.commit()
        return {"headers": await seed_api_key("u-owner", ["admin:full", "global:*"])}

    async def test_probe_api_tunnel_starting_and_server_offline(self, tmp_path: Path) -> None:
        await seed_system_state()
        await seed_user("u-owner", "owner", role="owner")

        starting = await self._seed_probe_server(
            tmp_path,
            "srv-probe-starting",
            server_status="running",
            method=ExposureMethod.PLAYIT,
            target_status=ExposureStatus.STARTING,
            public_address=None,
        )
        offline = await self._seed_probe_server(
            tmp_path,
            "srv-probe-offline",
            server_status="stopped",
            method=ExposureMethod.PLAYIT,
            target_status=ExposureStatus.ACTIVE,
            public_address="mc.example.com:25565",
        )

        with patch(
            "app.modules.versioning.infrastructure.mc_slp.probe_minecraft_slp",
            new_callable=AsyncMock,
        ) as mock_slp:
            async with open_test_client() as ac:
                resp = await ac.get(
                    "/api/v1/servers/srv-probe-starting/exposure?probe=true",
                    headers=starting["headers"],
                )
                assert resp.status_code == 200
                reach = resp.json()["reachability"]
                assert reach["state"] == "tunnel_starting"
                assert reach["reachable"] is None
                assert reach["summary"] == (
                    "Tunnel is still starting — wait a moment and try again."
                )

                resp2 = await ac.get(
                    "/api/v1/servers/srv-probe-offline/exposure?probe=true",
                    headers=offline["headers"],
                )
                assert resp2.status_code == 200
                reach2 = resp2.json()["reachability"]
                assert reach2["state"] == "server_offline"
                assert reach2["reachable"] is None
                assert "start the server" in reach2["summary"]
        mock_slp.assert_not_awaited()

    async def test_probe_api_live_reachable_unreachable_and_ssrf_skip(self, tmp_path: Path) -> None:
        from app.modules.versioning.infrastructure.mc_slp import SlpProbeResult

        await seed_system_state()
        await seed_user("u-owner", "owner", role="owner")
        seeded = await self._seed_probe_server(
            tmp_path,
            "srv-probe-live",
            server_status="running",
            method=ExposureMethod.PLAYIT,
            target_status=ExposureStatus.ACTIVE,
            public_address="mc.example.com:25565",
        )
        headers = seeded["headers"]

        with (
            patch(
                "app.api.v1.routers.exposure._resolve_public_probe_ip",
                return_value="93.184.216.34",
            ),
            patch(
                "app.modules.versioning.infrastructure.mc_slp.probe_minecraft_slp",
                new_callable=AsyncMock,
                return_value=SlpProbeResult(reachable=True, latency_ms=12),
            ) as mock_slp,
        ):
            async with open_test_client() as ac:
                resp = await ac.get(
                    "/api/v1/servers/srv-probe-live/exposure?probe=true", headers=headers
                )
                assert resp.status_code == 200
                reach = resp.json()["reachability"]
                assert reach["state"] == "reachable"
                assert reach["reachable"] is True
                assert reach["latency_ms"] == 12
            mock_slp.assert_awaited_once()

        with (
            patch(
                "app.api.v1.routers.exposure._resolve_public_probe_ip",
                return_value="93.184.216.34",
            ),
            patch(
                "app.modules.versioning.infrastructure.mc_slp.probe_minecraft_slp",
                new_callable=AsyncMock,
                return_value=SlpProbeResult(reachable=False, error="timed out"),
            ),
        ):
            async with open_test_client() as ac:
                resp = await ac.get(
                    "/api/v1/servers/srv-probe-live/exposure?probe=true", headers=headers
                )
                assert resp.json()["reachability"]["state"] == "unreachable"
                assert resp.json()["reachability"]["reachable"] is False

        with (
            patch(
                "app.api.v1.routers.exposure._resolve_public_probe_ip",
                return_value=None,
            ),
            patch(
                "app.modules.versioning.infrastructure.mc_slp.probe_minecraft_slp",
                new_callable=AsyncMock,
            ) as mock_slp_ssrf,
        ):
            async with open_test_client() as ac:
                resp = await ac.get(
                    "/api/v1/servers/srv-probe-live/exposure?probe=true", headers=headers
                )
                reach = resp.json()["reachability"]
                assert reach["state"] == "unreachable"
                assert reach["probe_reason"] == "address_not_public"
                assert reach["reachable"] is None
            mock_slp_ssrf.assert_not_awaited()

    async def test_probe_api_bare_host_uses_srv_and_original_handshake_host(
        self, tmp_path: Path
    ) -> None:
        from app.modules.versioning.infrastructure.mc_slp import SlpProbeResult

        await seed_system_state()
        await seed_user("u-owner", "owner", role="owner")
        seeded = await self._seed_probe_server(
            tmp_path,
            "srv-probe-srv",
            server_status="running",
            method=ExposureMethod.PLAYIT,
            target_status=ExposureStatus.ACTIVE,
            public_address="play.example.com",
        )
        headers = seeded["headers"]
        records = [
            SimpleNamespace(priority=20, target="backup.example.com.", port=25566),
            SimpleNamespace(priority=10, target="srv.example.com.", port=25599),
        ]
        with (
            patch(
                "app.api.v1.routers.exposure.dns.asyncresolver.resolve",
                new_callable=AsyncMock,
                return_value=records,
            ) as mock_resolve,
            patch(
                "app.api.v1.routers.exposure._resolve_public_probe_ip",
                return_value="93.184.216.34",
            ) as mock_resolve_ip,
            patch(
                "app.modules.versioning.infrastructure.mc_slp.probe_minecraft_slp",
                new_callable=AsyncMock,
                return_value=SlpProbeResult(reachable=True, latency_ms=9),
            ) as mock_slp,
        ):
            async with open_test_client() as ac:
                resp = await ac.get(
                    "/api/v1/servers/srv-probe-srv/exposure?probe=true", headers=headers
                )
            assert resp.status_code == 200
            reach = resp.json()["reachability"]
            assert reach["state"] == "reachable"
            assert reach["target_address"] == "srv.example.com:25599"
            assert reach["resolved_ip"] == "93.184.216.34"
        mock_resolve.assert_awaited_once_with(
            "_minecraft._tcp.play.example.com.", "SRV", lifetime=2.0, search=False
        )
        mock_resolve_ip.assert_called_once_with("srv.example.com")
        mock_slp.assert_awaited_once_with(
            "93.184.216.34", 25599, timeout_seconds=4.0, handshake_host="play.example.com"
        )

    async def test_probe_api_explicit_port_skips_srv_lookup(self, tmp_path: Path) -> None:
        from app.modules.versioning.infrastructure.mc_slp import SlpProbeResult

        await seed_system_state()
        await seed_user("u-owner", "owner", role="owner")
        seeded = await self._seed_probe_server(
            tmp_path,
            "srv-probe-explicit",
            server_status="running",
            method=ExposureMethod.PLAYIT,
            target_status=ExposureStatus.ACTIVE,
            public_address="mc.example.com:25565",
        )
        headers = seeded["headers"]
        with (
            patch(
                "app.api.v1.routers.exposure.dns.asyncresolver.resolve",
                new_callable=AsyncMock,
            ) as mock_resolve,
            patch(
                "app.api.v1.routers.exposure._resolve_public_probe_ip",
                return_value="93.184.216.34",
            ),
            patch(
                "app.modules.versioning.infrastructure.mc_slp.probe_minecraft_slp",
                new_callable=AsyncMock,
                return_value=SlpProbeResult(reachable=True, latency_ms=5),
            ) as mock_slp,
        ):
            async with open_test_client() as ac:
                resp = await ac.get(
                    "/api/v1/servers/srv-probe-explicit/exposure?probe=true", headers=headers
                )
            assert resp.status_code == 200
            assert resp.json()["reachability"]["state"] == "reachable"
        mock_resolve.assert_not_awaited()
        mock_slp.assert_awaited_once_with(
            "93.184.216.34", 25565, timeout_seconds=4.0, handshake_host="mc.example.com"
        )

    async def test_probe_api_srv_timeout_and_invalid_record_diagnostics(
        self, tmp_path: Path
    ) -> None:
        await seed_system_state()
        await seed_user("u-owner", "owner", role="owner")
        seeded = await self._seed_probe_server(
            tmp_path,
            "srv-probe-srv-fail",
            server_status="running",
            method=ExposureMethod.PLAYIT,
            target_status=ExposureStatus.ACTIVE,
            public_address="play.example.com",
        )
        headers = seeded["headers"]

        with (
            patch(
                "app.api.v1.routers.exposure.dns.asyncresolver.resolve",
                new_callable=AsyncMock,
                side_effect=dns.exception.Timeout("timed out"),
            ),
            patch(
                "app.modules.versioning.infrastructure.mc_slp.probe_minecraft_slp",
                new_callable=AsyncMock,
            ) as mock_slp,
        ):
            async with open_test_client() as ac:
                resp = await ac.get(
                    "/api/v1/servers/srv-probe-srv-fail/exposure?probe=true", headers=headers
                )
            assert resp.status_code == 200
            reach = resp.json()["reachability"]
            assert reach["state"] == "error"
            assert reach["probe_reason"] == "dns_lookup_failed"
            assert reach["summary"] == "DNS lookup timed out. No connection was made."
            assert reach["target_address"] == "play.example.com"
            assert reach["reachable"] is None
        mock_slp.assert_not_awaited()

        with (
            patch(
                "app.api.v1.routers.exposure.dns.asyncresolver.resolve",
                new_callable=AsyncMock,
                return_value=[
                    SimpleNamespace(priority=10, target="srv.example.com.", port=0)
                ],
            ),
            patch(
                "app.modules.versioning.infrastructure.mc_slp.probe_minecraft_slp",
                new_callable=AsyncMock,
            ) as mock_slp2,
        ):
            async with open_test_client() as ac:
                resp = await ac.get(
                    "/api/v1/servers/srv-probe-srv-fail/exposure?probe=true", headers=headers
                )
            assert resp.status_code == 200
            reach = resp.json()["reachability"]
            assert reach["state"] == "error"
            assert reach["probe_reason"] == "dns_lookup_failed"
            assert reach["summary"] == (
                "Minecraft service lookup failed. No connection was made."
            )
        mock_slp2.assert_not_awaited()

    async def test_probe_api_nonpublic_srv_target_is_rejected_without_slp(
        self, tmp_path: Path
    ) -> None:
        await seed_system_state()
        await seed_user("u-owner", "owner", role="owner")
        seeded = await self._seed_probe_server(
            tmp_path,
            "srv-probe-srv-private",
            server_status="running",
            method=ExposureMethod.PLAYIT,
            target_status=ExposureStatus.ACTIVE,
            public_address="play.example.com",
        )
        headers = seeded["headers"]
        with (
            patch(
                "app.api.v1.routers.exposure.dns.asyncresolver.resolve",
                new_callable=AsyncMock,
                return_value=[
                    SimpleNamespace(priority=10, target="internal.example.com.", port=25565)
                ],
            ),
            patch(
                "app.api.v1.routers.exposure._resolve_public_probe_ip",
                return_value=None,
            ) as mock_resolve_ip,
            patch(
                "app.modules.versioning.infrastructure.mc_slp.probe_minecraft_slp",
                new_callable=AsyncMock,
            ) as mock_slp,
        ):
            async with open_test_client() as ac:
                resp = await ac.get(
                    "/api/v1/servers/srv-probe-srv-private/exposure?probe=true", headers=headers
                )
            assert resp.status_code == 200
            reach = resp.json()["reachability"]
            assert reach["state"] == "unreachable"
            assert reach["probe_reason"] == "address_not_public"
            assert reach["target_address"] == "internal.example.com:25565"
            assert reach["reachable"] is None
        mock_resolve_ip.assert_called_once_with("internal.example.com")
        mock_slp.assert_not_awaited()

    async def test_probe_api_cloudflare_tcp_is_unsupported(self, tmp_path: Path) -> None:
        await seed_system_state()
        await seed_user("u-owner", "owner", role="owner")
        seeded = await self._seed_probe_server(
            tmp_path,
            "srv-probe-cf",
            server_status="running",
            method=ExposureMethod.CLOUDFLARE_TCP,
            target_status=ExposureStatus.ACTIVE,
            public_address="play.example.com",
        )

        with patch(
            "app.modules.versioning.infrastructure.mc_slp.probe_minecraft_slp",
            new_callable=AsyncMock,
        ) as mock_slp:
            async with open_test_client() as ac:
                resp = await ac.get(
                    "/api/v1/servers/srv-probe-cf/exposure?probe=true",
                    headers=seeded["headers"],
                )
                assert resp.status_code == 200
                reach = resp.json()["reachability"]
                assert reach["state"] == "unsupported_method"
                assert reach["reachable"] is None
        mock_slp.assert_not_awaited()

    async def test_probe_api_claim_required_and_error_skip_socket_probe(
        self, tmp_path: Path
    ) -> None:
        await seed_system_state()
        await seed_user("u-owner", "owner", role="owner")
        claim = await self._seed_probe_server(
            tmp_path,
            "srv-probe-claim",
            server_status="running",
            method=ExposureMethod.PLAYIT,
            target_status=ExposureStatus.CLAIM_REQUIRED,
            public_address=None,
        )
        errored = await self._seed_probe_server(
            tmp_path,
            "srv-probe-error",
            server_status="running",
            method=ExposureMethod.PLAYIT,
            target_status=ExposureStatus.ERROR,
            public_address=None,
        )

        with patch(
            "app.modules.versioning.infrastructure.mc_slp.probe_minecraft_slp",
            new_callable=AsyncMock,
        ) as mock_slp:
            async with open_test_client() as ac:
                resp = await ac.get(
                    "/api/v1/servers/srv-probe-claim/exposure?probe=true",
                    headers=claim["headers"],
                )
                assert resp.status_code == 200
                reach = resp.json()["reachability"]
                assert reach["state"] == "claim_required"
                assert reach["reachable"] is None

                resp2 = await ac.get(
                    "/api/v1/servers/srv-probe-error/exposure?probe=true",
                    headers=errored["headers"],
                )
                assert resp2.status_code == 200
                reach2 = resp2.json()["reachability"]
                assert reach2["state"] == "error"
                assert reach2["reachable"] is None
        mock_slp.assert_not_awaited()


class TestDeferredExposureActivation:
    """Saving exposure while stopped/unprovisioned persists as pending-start."""

    async def _set_server_status(self, server_id: str, status: str) -> None:
        from app.modules.server.infrastructure.models import ServerModel

        async with database.session_factory() as session:
            row = await session.get(ServerModel, server_id)
            assert row is not None
            row.status = status
            await session.commit()

    async def test_save_on_stopped_main_is_pending_then_reconciles_on_start(
        self, tmp_path: Path
    ) -> None:
        await seed_server("srv-deferred", "Deferred", tmp_path / "d1", port=25565)
        bus = EventBus()
        handler = SetServerExposureHandler(bus)

        res = await handler.handle(
            SetServerExposureCommand(
                server_id="srv-deferred", method="playit", desired_state="ENABLED"
            )
        )
        assert res.success is True
        assert res.data["pending_start"] is True
        assert res.data["aggregate_status"] == "PENDING_START"
        assert res.data["targets"][0]["status"] == "PENDING_START"
        assert res.data["targets"][0]["error_code"] == "PENDING_START"
        assert "activate automatically" in res.data["targets"][0]["error_message"]

        await self._set_server_status("srv-deferred", "running")
        with (
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess_dup()),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(side_effect=RuntimeError("offline")),
            ),
        ):
            assert (
                await exposure_commands.reconcile_pending_exposure_on_start(
                    "srv-deferred", "main", event_bus=bus
                )
                is True
            )

        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-deferred")
            assert exp is not None
            assert exp.aggregate_status != ExposureStatus.PENDING_START
            assert exp.targets[0].error_code != "PENDING_START"

    async def test_save_on_unprovisioned_branch_is_pending_then_reconciles(
        self, tmp_path: Path
    ) -> None:
        from app.modules.versioning.infrastructure.models import (
            ServerBranchModel,
            ServerCommitModel,
            ServerRuntimeModel,
        )

        await seed_server(
            "srv-branch-deferred", "BranchSrv", tmp_path / "bd", port=25565, mode="advanced"
        )
        async with database.session_factory() as session:
            session.add(
                ServerBranchModel(
                    id="br-test-1",
                    server_id="srv-branch-deferred",
                    name="test",
                )
            )
            await session.commit()

        bus = EventBus()
        res = await SetServerExposureHandler(bus).handle(
            SetServerExposureCommand(
                server_id="srv-branch-deferred",
                branch_name="test",
                method="playit",
                desired_state="ENABLED",
            )
        )
        assert res.success is True
        assert res.data["branch_name"] == "test"
        assert res.data["pending_start"] is True
        assert res.data["aggregate_status"] == "PENDING_START"
        assert res.data["targets"] == []

        # Provision the branch container with an isolated port set and start it.
        async with database.session_factory() as session:
            session.add(
                ServerCommitModel(
                    id="c" * 40,
                    server_id="srv-branch-deferred",
                    message="branch head",
                    manifest_json={},
                )
            )
            session.add(
                ServerRuntimeModel(
                    id="rt-test-1",
                    server_id="srv-branch-deferred",
                    commit_id="c" * 40,
                    branch_name="test",
                    status="running",
                    port_set_json={"game_port": 25600, "rcon_port": 25700},
                )
            )
            await session.commit()

        with (
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess_dup()),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(side_effect=RuntimeError("offline")),
            ),
        ):
            assert (
                await exposure_commands.reconcile_pending_exposure_on_start(
                    "srv-branch-deferred", "test", event_bus=bus
                )
                is True
            )

        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get(
                "srv-branch-deferred", branch_name="test"
            )
            assert exp is not None
            assert exp.aggregate_status != ExposureStatus.PENDING_START
            assert exp.targets[0].local_port == 25600

    async def test_deferred_enable_without_game_port_preserves_companion_targets(
        self, tmp_path: Path
    ) -> None:
        from app.modules.versioning.infrastructure.models import (
            ServerBranchModel,
            ServerCommitModel,
            ServerRuntimeModel,
        )

        await seed_server(
            "srv-branch-companion",
            "BranchCompanion",
            tmp_path / "bc",
            port=25565,
            mode="advanced",
        )
        async with database.session_factory() as session:
            session.add(
                ServerBranchModel(
                    id="br-companion-1",
                    server_id="srv-branch-companion",
                    name="test",
                )
            )
            await session.commit()

        bus = EventBus()
        await RegisterServerPortHandler(bus).handle(
            RegisterServerPortCommand(
                server_id="srv-branch-companion",
                service_type="bedrock",
                protocol="udp",
                port=19132,
                name="Bedrock Edition",
            )
        )
        async with UnitOfWork() as uow:
            exposure = ServerExposure(
                server_id="srv-branch-companion",
                branch_name="test",
                method=ExposureMethod.PLAYIT,
                id="exp-branch-companion",
                targets=[
                    ServerExposureTarget(
                        id="tgt-companion-java",
                        exposure_id="exp-branch-companion",
                        local_port=25565,
                        protocol=TargetProtocol.TCP,
                        service_type=ServiceType.JAVA,
                        status=ExposureStatus.DISABLED,
                    ),
                    ServerExposureTarget(
                        id="tgt-companion-bedrock",
                        exposure_id="exp-branch-companion",
                        local_port=25632,
                        protocol=TargetProtocol.UDP,
                        service_type=ServiceType.BEDROCK,
                        status=ExposureStatus.DISABLED,
                    ),
                ],
            )
            await SQLServerExposureRepository(uow.session).save(exposure)
            await uow.commit()

        # No runtime port set yet: deferred saves must keep every target.
        set_res = await SetServerExposureHandler(bus).handle(
            SetServerExposureCommand(
                server_id="srv-branch-companion",
                branch_name="test",
                method="playit",
                desired_state="ENABLED",
            )
        )
        assert {t["service_type"] for t in set_res.data["targets"]} == {"java", "bedrock"}
        assert all(t["status"] == "PENDING_START" for t in set_res.data["targets"])

        enable_res = await EnableServerExposureHandler(bus).handle(
            EnableServerExposureCommand(server_id="srv-branch-companion", branch_name="test")
        )
        assert {t["service_type"] for t in enable_res.data["targets"]} == {"java", "bedrock"}

        # Provision and start the branch: activation keeps java plus companions.
        async with database.session_factory() as session:
            session.add(
                ServerCommitModel(
                    id="d" * 40,
                    server_id="srv-branch-companion",
                    message="branch head",
                    manifest_json={},
                )
            )
            session.add(
                ServerRuntimeModel(
                    id="rt-companion-1",
                    server_id="srv-branch-companion",
                    commit_id="d" * 40,
                    branch_name="test",
                    status="running",
                    port_set_json={
                        "game_port": 25600,
                        "rcon_port": 25700,
                        "plugin_ports": {"bedrock": 25632},
                    },
                )
            )
            await session.commit()

        with (
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess_dup()),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(side_effect=RuntimeError("offline")),
            ),
        ):
            assert (
                await exposure_commands.reconcile_pending_exposure_on_start(
                    "srv-branch-companion", "test", event_bus=bus
                )
                is True
            )

        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get(
                "srv-branch-companion", branch_name="test"
            )
            assert exp is not None
            by_service = {t.service_type: t for t in exp.targets}
            assert set(by_service) == {ServiceType.JAVA, ServiceType.BEDROCK}
            assert by_service[ServiceType.JAVA].local_port == 25600
            assert by_service[ServiceType.BEDROCK].local_port == 25632

    async def test_put_reenable_while_teardown_pending_is_guarded(self, tmp_path: Path) -> None:
        from app.core.exceptions import ConflictError

        await seed_server(
            "srv-teardown-put", "TeardownPut", tmp_path / "tp", port=25565, status="running"
        )
        async with UnitOfWork() as uow:
            exposure = ServerExposure(
                server_id="srv-teardown-put",
                method=ExposureMethod.PLAYIT,
                id="exp-teardown-put",
                desired_state=DesiredState.ENABLED,
                targets=[
                    ServerExposureTarget(
                        id="tgt-teardown-put",
                        exposure_id="exp-teardown-put",
                        local_port=25565,
                        protocol=TargetProtocol.TCP,
                        service_type=ServiceType.JAVA,
                        status=ExposureStatus.ACTIVE,
                        public_address="mc.example.com:25565",
                        error_code="EXPOSURE_TEARDOWN_PENDING",
                        error_message="Managed route removal is not yet confirmed.",
                    )
                ],
            )
            await SQLServerExposureRepository(uow.session).save(exposure)
            await uow.commit()

        with pytest.raises(ConflictError):
            await SetServerExposureHandler(EventBus()).handle(
                SetServerExposureCommand(
                    server_id="srv-teardown-put", method="playit", desired_state="ENABLED"
                )
            )

        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-teardown-put")
            assert exp is not None
            assert exp.targets[0].error_code == "EXPOSURE_TEARDOWN_PENDING"
            assert exp.targets[0].status == ExposureStatus.ACTIVE

    async def _seed_teardown_pending_exposure(
        self,
        tmp_path: Path,
        server_id: str,
        *,
        desired_state: DesiredState,
        tunnel_id: str = "tun-pending",
        extra_target: bool = False,
    ) -> None:
        await seed_server(server_id, server_id, tmp_path / server_id, port=25565)
        targets = [
            ServerExposureTarget(
                id=f"tgt-{server_id}",
                exposure_id=f"exp-{server_id}",
                local_port=25565,
                protocol=TargetProtocol.TCP,
                service_type=ServiceType.JAVA,
                status=ExposureStatus.ACTIVE,
                public_address="mc.example.com:25565",
                playit_tunnel_id=tunnel_id,
                error_code="EXPOSURE_TEARDOWN_PENDING",
                error_message="Managed route removal is not yet confirmed.",
            )
        ]
        if extra_target:
            targets.append(
                ServerExposureTarget(
                    id=f"tgt-{server_id}-other",
                    exposure_id=f"exp-{server_id}",
                    local_port=19132,
                    protocol=TargetProtocol.UDP,
                    service_type=ServiceType.BEDROCK,
                    status=ExposureStatus.DISABLED,
                    public_address="other.example.com:19132",
                    playit_tunnel_id="tun-other",
                )
            )
        async with UnitOfWork() as uow:
            await SQLServerExposureRepository(uow.session).save(
                ServerExposure(
                    server_id=server_id,
                    method=ExposureMethod.PLAYIT,
                    id=f"exp-{server_id}",
                    desired_state=desired_state,
                    targets=targets,
                )
            )
            await uow.commit()

    async def test_disable_retries_only_pending_target_and_clears_it(self, tmp_path: Path) -> None:
        await self._seed_teardown_pending_exposure(
            tmp_path,
            "srv-teardown-disable-ok",
            desired_state=DesiredState.DISABLED,
            extra_target=True,
        )
        mock_delete = AsyncMock(return_value=True)
        with (
            patch.object(exposure_commands, "_delete_owned_playit_route", mock_delete),
            patch.object(
                exposure_commands,
                "_stop_playit_supervisor_if_idle",
                AsyncMock(return_value=None),
            ),
        ):
            res = await DisableServerExposureHandler(EventBus()).handle(
                DisableServerExposureCommand(server_id="srv-teardown-disable-ok")
            )

        assert res.success is True
        mock_delete.assert_awaited_once()
        assert mock_delete.call_args.kwargs["tunnel_id"] == "tun-pending"
        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-teardown-disable-ok")
            assert exp is not None
            by_id = {t.id: t for t in exp.targets}
            cleared = by_id["tgt-srv-teardown-disable-ok"]
            assert cleared.status == ExposureStatus.DISABLED
            assert cleared.error_code is None
            assert cleared.playit_tunnel_id is None
            assert cleared.public_address is None
            untouched = by_id["tgt-srv-teardown-disable-ok-other"]
            assert untouched.status == ExposureStatus.DISABLED
            assert untouched.playit_tunnel_id == "tun-other"
            assert untouched.public_address == "other.example.com:19132"

    async def test_disable_unconfirmed_delete_keeps_teardown_pending(self, tmp_path: Path) -> None:
        await self._seed_teardown_pending_exposure(
            tmp_path, "srv-teardown-disable-fail", desired_state=DesiredState.DISABLED
        )
        mock_delete = AsyncMock(return_value=False)
        with (
            patch.object(exposure_commands, "_delete_owned_playit_route", mock_delete),
            patch.object(
                exposure_commands,
                "_stop_playit_supervisor_if_idle",
                AsyncMock(return_value=None),
            ),
        ):
            res = await DisableServerExposureHandler(EventBus()).handle(
                DisableServerExposureCommand(server_id="srv-teardown-disable-fail")
            )

        assert res.success is True
        mock_delete.assert_awaited_once()
        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-teardown-disable-fail")
            assert exp is not None
            assert exp.targets[0].error_code == "EXPOSURE_TEARDOWN_PENDING"
            assert exp.targets[0].status == ExposureStatus.ACTIVE
            assert exp.targets[0].playit_tunnel_id == "tun-pending"

    async def test_disable_retries_stale_rundata_with_mocked_playit(self, tmp_path: Path) -> None:
        import asyncio

        from app.modules.exposure.infrastructure.playit_api import (
            PlayitApiClient,
            PlayitApiError,
            PlayitRundataDto,
            PlayitTunnelDto,
        )

        await _seed_claimed_agent()
        await self._seed_teardown_pending_exposure(
            tmp_path,
            "srv-teardown-stale",
            desired_state=DesiredState.ENABLED,
            tunnel_id="tun-stale-1",
        )
        tun = PlayitTunnelDto(
            id="tun-stale-1",
            name="stale-owner",
            display_address="x.ply.gg:25565",
            port_type="tcp",
            local_ip="127.0.0.1",
            local_port=25565,
        )

        def _rundata(tunnels: list[PlayitTunnelDto]) -> PlayitRundataDto:
            return PlayitRundataDto(
                agent_id="agent-1",
                agent_type="java",
                account_status="active",
                tunnels=tunnels,
            )

        mock_reads = AsyncMock(
            side_effect=[
                _rundata([tun]),  # initial inventory
                _rundata([tun]),  # stale rundata right after confirmed delete
                PlayitApiError("upstream", status_code=503),  # transient read
                _rundata([]),  # caught up
            ]
        )
        mock_delete_tunnel = AsyncMock(return_value=True)
        sleeps: list[float] = []

        async def _record_sleep(delay: float) -> None:
            sleeps.append(delay)

        with (
            patch.object(PlayitApiClient, "get_rundata", mock_reads),
            patch.object(PlayitApiClient, "delete_tunnel", mock_delete_tunnel),
            patch.object(asyncio, "sleep", _record_sleep),
            patch.object(
                exposure_commands,
                "_stop_playit_supervisor_if_idle",
                AsyncMock(return_value=None),
            ),
        ):
            res = await DisableServerExposureHandler(EventBus()).handle(
                DisableServerExposureCommand(server_id="srv-teardown-stale")
            )

        assert res.success is True
        assert mock_delete_tunnel.await_count == 1
        assert mock_delete_tunnel.call_args.args[1] == "tun-stale-1"
        assert mock_reads.await_count == 4
        assert sleeps == [0.3, 0.7]
        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-teardown-stale")
            assert exp is not None
            assert exp.desired_state == DesiredState.DISABLED
            assert exp.targets[0].status == ExposureStatus.DISABLED
            assert exp.targets[0].error_code is None
            assert exp.targets[0].playit_tunnel_id is None

    async def test_set_recovers_disabled_pending_after_successful_detach(
        self, tmp_path: Path
    ) -> None:
        await self._seed_teardown_pending_exposure(
            tmp_path, "srv-teardown-set-ok", desired_state=DesiredState.DISABLED
        )
        mock_delete = AsyncMock(return_value=True)
        with (
            patch.object(exposure_commands, "_delete_owned_playit_route", mock_delete),
            patch.object(
                exposure_commands,
                "_stop_playit_supervisor_if_idle",
                AsyncMock(return_value=None),
            ),
        ):
            res = await SetServerExposureHandler(EventBus()).handle(
                SetServerExposureCommand(
                    server_id="srv-teardown-set-ok", method="playit", desired_state="ENABLED"
                )
            )

        assert res.success is True
        mock_delete.assert_awaited_once()
        assert res.data["desired_state"] == "ENABLED"
        assert res.data["pending_start"] is True
        assert res.data["targets"][0]["error_code"] == "PENDING_START"
        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-teardown-set-ok")
            assert exp is not None
            assert exp.desired_state == DesiredState.ENABLED
            assert exp.targets[0].error_code == "PENDING_START"

    async def test_set_fails_closed_when_disabled_pending_detach_unconfirmed(
        self, tmp_path: Path
    ) -> None:
        from app.core.exceptions import ConflictError

        await self._seed_teardown_pending_exposure(
            tmp_path, "srv-teardown-set-fail", desired_state=DesiredState.DISABLED
        )
        mock_delete = AsyncMock(return_value=False)
        with (
            patch.object(exposure_commands, "_delete_owned_playit_route", mock_delete),
            patch.object(
                exposure_commands,
                "_stop_playit_supervisor_if_idle",
                AsyncMock(return_value=None),
            ),
            pytest.raises(ConflictError),
        ):
            await SetServerExposureHandler(EventBus()).handle(
                SetServerExposureCommand(
                    server_id="srv-teardown-set-fail", method="playit", desired_state="ENABLED"
                )
            )

        mock_delete.assert_awaited_once()
        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-teardown-set-fail")
            assert exp is not None
            assert exp.desired_state == DesiredState.DISABLED
            assert exp.targets[0].error_code == "EXPOSURE_TEARDOWN_PENDING"
            assert exp.targets[0].playit_tunnel_id == "tun-pending"

    async def test_enable_recovers_disabled_pending_after_successful_detach(
        self, tmp_path: Path
    ) -> None:
        await self._seed_teardown_pending_exposure(
            tmp_path, "srv-teardown-enable-ok", desired_state=DesiredState.DISABLED
        )
        mock_delete = AsyncMock(return_value=True)
        with (
            patch.object(exposure_commands, "_delete_owned_playit_route", mock_delete),
            patch.object(
                exposure_commands,
                "_stop_playit_supervisor_if_idle",
                AsyncMock(return_value=None),
            ),
        ):
            res = await EnableServerExposureHandler(EventBus()).handle(
                EnableServerExposureCommand(server_id="srv-teardown-enable-ok")
            )

        assert res.success is True
        mock_delete.assert_awaited_once()
        assert mock_delete.call_args.kwargs["tunnel_id"] == "tun-pending"
        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-teardown-enable-ok")
            assert exp is not None
            assert exp.desired_state == DesiredState.ENABLED
            assert exp.targets[0].error_code == "PENDING_START"

    async def test_enable_fails_closed_when_disabled_pending_detach_unconfirmed(
        self, tmp_path: Path
    ) -> None:
        from app.core.exceptions import ConflictError

        await self._seed_teardown_pending_exposure(
            tmp_path, "srv-teardown-enable-fail", desired_state=DesiredState.DISABLED
        )
        mock_delete = AsyncMock(return_value=False)
        with (
            patch.object(exposure_commands, "_delete_owned_playit_route", mock_delete),
            patch.object(
                exposure_commands,
                "_stop_playit_supervisor_if_idle",
                AsyncMock(return_value=None),
            ),
            pytest.raises(ConflictError),
        ):
            await EnableServerExposureHandler(EventBus()).handle(
                EnableServerExposureCommand(server_id="srv-teardown-enable-fail")
            )

        mock_delete.assert_awaited_once()
        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-teardown-enable-fail")
            assert exp is not None
            assert exp.desired_state == DesiredState.DISABLED
            assert exp.targets[0].error_code == "EXPOSURE_TEARDOWN_PENDING"

    async def test_enable_active_pending_guard_unchanged_without_detach_attempt(
        self, tmp_path: Path
    ) -> None:
        from app.core.exceptions import ConflictError

        await self._seed_teardown_pending_exposure(
            tmp_path, "srv-teardown-enable-active", desired_state=DesiredState.ENABLED
        )
        mock_delete = AsyncMock(return_value=True)
        with (
            patch.object(exposure_commands, "_delete_owned_playit_route", mock_delete),
            pytest.raises(ConflictError),
        ):
            await EnableServerExposureHandler(EventBus()).handle(
                EnableServerExposureCommand(server_id="srv-teardown-enable-active")
            )

        mock_delete.assert_not_awaited()
        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-teardown-enable-active")
            assert exp is not None
            assert exp.desired_state == DesiredState.ENABLED
            assert exp.targets[0].error_code == "EXPOSURE_TEARDOWN_PENDING"
            assert exp.targets[0].status == ExposureStatus.ACTIVE

    async def test_reconcile_activation_failure_records_readable_last_error(
        self, tmp_path: Path
    ) -> None:
        await seed_server("srv-deferred-fail", "DeferredFail", tmp_path / "df", port=25565)
        bus = EventBus()
        await SetServerExposureHandler(bus).handle(
            SetServerExposureCommand(
                server_id="srv-deferred-fail", method="playit", desired_state="ENABLED"
            )
        )
        await self._set_server_status("srv-deferred-fail", "running")

        class _BoomHandler:
            def __init__(self, _bus: object) -> None:
                pass

            async def handle(self, _cmd: object) -> object:
                raise RuntimeError("provider unreachable")

            async def _handle_locked(self, _cmd: object) -> object:
                raise RuntimeError("provider unreachable")

        with patch.object(exposure_commands, "SetServerExposureHandler", _BoomHandler):
            assert (
                await exposure_commands.reconcile_pending_exposure_on_start(
                    "srv-deferred-fail", "main", event_bus=bus
                )
                is True
            )

        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-deferred-fail")
            assert exp is not None
            assert exp.targets[0].error_code == "ACTIVATION_FAILED"
            assert "provider unreachable" in (exp.targets[0].error_message or "")


def _mock_subprocess_dup() -> AsyncMock:
    proc = AsyncMock()
    proc.pid = 424243
    proc.returncode = None
    proc.wait = AsyncMock(return_value=0)
    proc.terminate = MagicMock()
    proc.kill = MagicMock()

    async def _readline() -> bytes:
        return b""

    proc.stdout = AsyncMock(readline=AsyncMock(side_effect=_readline))
    proc.stderr = AsyncMock(readline=AsyncMock(side_effect=_readline))
    return proc


class TestPortForwardManualAndUpnp:
    """Manual port_forward hosts skip UPnP for Java; blank hosts use mock IGD only."""

    async def _seed_owner(self, tmp_path: Path, server_id: str, *, status: str = "running") -> dict:
        await seed_system_state()
        await seed_user("u-owner", "owner", role="owner")
        await seed_server(
            server_id,
            f"PF {server_id}",
            tmp_path / server_id,
            port=25565,
            owner_id="u-owner",
            status=status,
        )
        return {"headers": await seed_api_key("u-owner", ["admin:full", "global:*"])}

    async def test_api_put_manual_ipv4_save_get_probe_and_disable_without_upnp(
        self, tmp_path: Path
    ) -> None:
        from app.modules.versioning.infrastructure.mc_slp import SlpProbeResult

        seeded = await self._seed_owner(tmp_path, "srv-pf-manual-ip")
        headers = seeded["headers"]
        with (
            patch(
                "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
                new_callable=AsyncMock,
            ) as mock_attempt,
            patch(
                "app.modules.exposure.application.commands.AsyncUPnPService.delete_mapping",
                new_callable=AsyncMock,
                return_value=True,
            ) as mock_delete,
        ):
            async with open_test_client() as ac:
                resp = await ac.put(
                    "/api/v1/servers/srv-pf-manual-ip/exposure",
                    json={
                        "method": "port_forward",
                        "desired_state": "ENABLED",
                        "hostname": "93.184.216.34",
                        "external_port": 25599,
                    },
                    headers=headers,
                )
                assert resp.status_code == 200
                body = resp.json()
                assert body["upnp_status"] == "MANUAL"
                assert body["base_domain"] == "93.184.216.34"
                assert body["subdomain_prefix"] == ""
                assert body["targets"][0]["public_address"] == "93.184.216.34:25599"
                assert body["targets"][0]["status"] == "ACTIVE"
                assert body["targets"][0]["local_port"] == 25565

                got = await ac.get("/api/v1/servers/srv-pf-manual-ip/exposure", headers=headers)
                assert got.status_code == 200
                assert got.json()["upnp_status"] == "MANUAL"
                assert got.json()["targets"][0]["public_address"] == "93.184.216.34:25599"
            mock_attempt.assert_not_awaited()

            with (
                patch(
                    "app.api.v1.routers.exposure.dns.asyncresolver.resolve",
                    new_callable=AsyncMock,
                ) as mock_resolve,
                patch(
                    "app.api.v1.routers.exposure._resolve_public_probe_ip",
                    return_value="93.184.216.34",
                ),
                patch(
                    "app.modules.versioning.infrastructure.mc_slp.probe_minecraft_slp",
                    new_callable=AsyncMock,
                    return_value=SlpProbeResult(reachable=True, latency_ms=4),
                ) as mock_slp,
            ):
                async with open_test_client() as ac:
                    probed = await ac.get(
                        "/api/v1/servers/srv-pf-manual-ip/exposure?probe=true", headers=headers
                    )
                assert probed.status_code == 200
                reach = probed.json()["reachability"]
                assert reach["state"] == "reachable"
                assert reach["target_address"] == "93.184.216.34:25599"
                assert reach["resolved_ip"] == "93.184.216.34"
            mock_resolve.assert_not_awaited()
            mock_slp.assert_awaited_once_with(
                "93.184.216.34", 25599, timeout_seconds=4.0, handshake_host="93.184.216.34"
            )

            async with open_test_client() as ac:
                dis = await ac.patch(
                    "/api/v1/servers/srv-pf-manual-ip/exposure",
                    json={"desired_state": "DISABLED"},
                    headers=headers,
                )
                assert dis.status_code == 200
                assert dis.json()["desired_state"] == "DISABLED"
            mock_delete.assert_not_awaited()

    async def test_api_put_manual_domain_isolates_java_external_port_from_companion(
        self, tmp_path: Path
    ) -> None:
        seeded = await self._seed_owner(tmp_path, "srv-pf-manual-domain")
        headers = seeded["headers"]
        bus = EventBus()
        await RegisterServerPortHandler(bus).handle(
            RegisterServerPortCommand(
                server_id="srv-pf-manual-domain",
                service_type="bedrock",
                protocol="udp",
                port=19132,
            )
        )
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-pf-manual-domain", service_type="bedrock")
        )
        fake_upnp = _FakeUPnPService()
        with patch.object(exposure_commands, "AsyncUPnPService", lambda: fake_upnp):
            async with open_test_client() as ac:
                resp = await ac.put(
                    "/api/v1/servers/srv-pf-manual-domain/exposure",
                    json={
                        "method": "port_forward",
                        "desired_state": "ENABLED",
                        "hostname": "manual.example.com",
                        "external_port": 25599,
                    },
                    headers=headers,
                )
                assert resp.status_code == 200
                body = resp.json()
                assert body["upnp_status"] == "MANUAL"
                by_service = {t["service_type"]: t for t in body["targets"]}
                assert by_service["java"]["public_address"] == "manual.example.com:25599"
                assert by_service["java"]["local_port"] == 25565
                assert by_service["bedrock"]["local_port"] == 19132
                assert by_service["bedrock"]["public_address"] == "198.51.100.1:19132"
        assert len(fake_upnp.attempts) == 1
        assert fake_upnp.attempts[0]["internal_port"] == 19132
        assert fake_upnp.attempts[0]["requested_external_port"] == 19132
        assert fake_upnp.attempts[0]["protocol"] == "UDP"

    async def test_api_put_blank_hostname_uses_upnp_with_alias_and_external_port(
        self, tmp_path: Path
    ) -> None:
        seeded = await self._seed_owner(tmp_path, "srv-pf-blank-alias")
        headers = seeded["headers"]
        fake_upnp = _FakeUPnPService()
        with patch.object(exposure_commands, "AsyncUPnPService", lambda: fake_upnp):
            async with open_test_client() as ac:
                resp = await ac.put(
                    "/api/v1/servers/srv-pf-blank-alias/exposure",
                    json={
                        "method": "port_forward",
                        "desired_state": "ENABLED",
                        "external_port": 25599,
                        "subdomain_prefix": "play",
                        "base_domain": "example.com",
                        "srv_record_enabled": True,
                    },
                    headers=headers,
                )
                assert resp.status_code == 200
                body = resp.json()
                assert body["upnp_status"] != "MANUAL"
                assert body["targets"][0]["public_address"] == "play.example.com:25599"
                assert body["srv_record_hint"] == (
                    "_minecraft._tcp.play.example.com 300 IN SRV 0 5 25599 play.example.com"
                )
        assert len(fake_upnp.attempts) == 1
        assert fake_upnp.attempts[0]["internal_port"] == 25565
        assert fake_upnp.attempts[0]["requested_external_port"] == 25599

    async def test_manual_target_edit_recovers_after_upnp_failure(self, tmp_path: Path) -> None:
        seeded = await self._seed_owner(tmp_path, "srv-pf-recover")
        headers = seeded["headers"]
        failing = UPnPResult(
            success=False,
            error_code="UPNP_DISCOVERY_TIMEOUT",
            error_message="Gateway device did not respond within timeout",
        )
        with patch(
            "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
            AsyncMock(return_value=failing),
        ):
            async with open_test_client() as ac:
                resp = await ac.put(
                    "/api/v1/servers/srv-pf-recover/exposure",
                    json={"method": "port_forward", "desired_state": "ENABLED"},
                    headers=headers,
                )
                assert resp.status_code == 200
                target = resp.json()["targets"][0]
                assert target["status"] == "ERROR"
                target_id = target["id"]

                patched = await ac.put(
                    f"/api/v1/servers/srv-pf-recover/exposure/targets/{target_id}",
                    json={"public_address": "manual.example.com:25599"},
                    headers=headers,
                )
                assert patched.status_code == 200
                assert patched.json()["public_address"] == "manual.example.com:25599"
                assert patched.json()["status"] == "ACTIVE"

                got = await ac.get("/api/v1/servers/srv-pf-recover/exposure", headers=headers)
                assert got.status_code == 200
                assert got.json()["upnp_status"] == "MANUAL"
                assert got.json()["base_domain"] == "manual.example.com"
                assert got.json()["targets"][0]["public_address"] == "manual.example.com:25599"

    async def test_manual_save_while_stopped_is_pending_then_activates_on_start(
        self, tmp_path: Path
    ) -> None:
        await seed_server("srv-pf-pending", "Pending PF", tmp_path / "pfp", port=25565)
        bus = EventBus()
        fake_upnp = _FakeUPnPService()
        with patch.object(exposure_commands, "AsyncUPnPService", lambda: fake_upnp):
            res = await SetServerExposureHandler(bus).handle(
                SetServerExposureCommand(
                    server_id="srv-pf-pending",
                    method="port_forward",
                    desired_state="ENABLED",
                    hostname="manual.example.com",
                    external_port=25599,
                )
            )
            assert res.success is True
            assert res.data["pending_start"] is True
            assert res.data["aggregate_status"] == "PENDING_START"
            assert res.data["upnp_status"] == "MANUAL"
            assert res.data["targets"][0]["status"] == "PENDING_START"
            assert res.data["targets"][0]["public_address"] == "manual.example.com:25599"
            assert fake_upnp.attempts == []

            async with database.session_factory() as session:
                from app.modules.server.infrastructure.models import ServerModel

                row = await session.get(ServerModel, "srv-pf-pending")
                assert row is not None
                row.status = "running"
                await session.commit()

            assert (
                await exposure_commands.reconcile_pending_exposure_on_start(
                    "srv-pf-pending", "main", event_bus=bus
                )
                is True
            )
            assert fake_upnp.attempts == []

        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-pf-pending")
            assert exp is not None
            java = next(t for t in exp.targets if t.service_type == ServiceType.JAVA)
            assert java.status == ExposureStatus.ACTIVE
            assert java.public_address == "manual.example.com:25599"

    async def test_invalid_manual_host_and_reserved_external_port_rejected(
        self, tmp_path: Path
    ) -> None:
        await seed_server(
            "srv-pf-invalid", "Invalid PF", tmp_path / "pfi", port=25565, status="running"
        )
        bus = EventBus()
        handler = SetServerExposureHandler(bus)

        with pytest.raises(ValidationError, match="public IPv4 address"):
            await handler.handle(
                SetServerExposureCommand(
                    server_id="srv-pf-invalid",
                    method="port_forward",
                    desired_state="ENABLED",
                    hostname="192.168.1.10",
                    external_port=25599,
                )
            )
        with pytest.raises(ValidationError, match="Invalid or reserved external port"):
            await handler.handle(
                SetServerExposureCommand(
                    server_id="srv-pf-invalid",
                    method="port_forward",
                    desired_state="ENABLED",
                    hostname="manual.example.com",
                    external_port=25575,
                )
            )
        with pytest.raises(ValidationError, match="Invalid or reserved external port"):
            await handler.handle(
                SetServerExposureCommand(
                    server_id="srv-pf-invalid",
                    method="port_forward",
                    desired_state="ENABLED",
                    external_port=70000,
                )
            )


class TestBranchIsolatedTargets:
    """Branch targets must validate against the branch port set only."""

    async def _seed_branch_runtime(
        self,
        tmp_path: Path,
        sid: str,
        *,
        status: str = "running",
        plugin_ports: dict[str, int] | None = None,
        game_port: int = 25600,
    ) -> EventBus:
        from app.modules.versioning.infrastructure.models import (
            ServerBranchModel,
            ServerCommitModel,
            ServerRuntimeModel,
        )

        await seed_server(sid, sid, tmp_path / sid, port=25565, mode="advanced", status="running")
        async with database.session_factory() as session:
            session.add(
                ServerBranchModel(id=f"br-{sid}", server_id=sid, name="dev")
            )
            session.add(
                ServerCommitModel(
                    id="c" * 40, server_id=sid, message="branch head", manifest_json={}
                )
            )
            await session.flush()
            session.add(
                ServerRuntimeModel(
                    id=f"rt-{sid}",
                    server_id=sid,
                    commit_id="c" * 40,
                    branch_name="dev",
                    status=status,
                    port_set_json={
                        "game_port": game_port,
                        "rcon_port": 25601,
                        "plugin_ports": plugin_ports or {},
                    },
                )
            )
            await session.commit()
        return EventBus()

    async def test_branch_context_keeps_starting_status(self, tmp_path: Path) -> None:
        from app.modules.exposure.application.commands import (
            resolve_server_branch_exposure_context,
        )
        from app.modules.server.infrastructure.repository import SQLServerRepository
        from app.modules.shared.value_objects import ServerId

        bus = await self._seed_branch_runtime(tmp_path, "srv-ctx-starting", status="starting")
        _ = bus
        async with UnitOfWork() as uow:
            server = await SQLServerRepository(uow.session).get(ServerId("srv-ctx-starting"))
            assert server is not None
            ctx = await resolve_server_branch_exposure_context(uow.session, server, "dev")

        assert ctx["is_branch"] is True
        assert ctx["branch_runtime_status"] == "starting"
        assert ctx["game_port"] == 25600

    async def test_create_java_target_on_branch_uses_branch_game_port(
        self, tmp_path: Path
    ) -> None:
        bus = await self._seed_branch_runtime(tmp_path, "srv-branch-java")
        res = await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-branch-java", branch_name="dev")
        )
        assert res.data["local_port"] == 25600

        with pytest.raises(InvalidValueError):
            await CreateExposureTargetHandler(bus).handle(
                CreateExposureTargetCommand(
                    server_id="srv-branch-java",
                    branch_name="dev",
                    service_type="java",
                    local_port=25565,
                )
            )

    async def test_create_java_target_on_unprovisioned_branch_raises_validation_error(
        self, tmp_path: Path
    ) -> None:
        from app.modules.versioning.infrastructure.models import ServerBranchModel

        sid = "srv-branch-java-unprov"
        await seed_server(sid, sid, tmp_path / sid, port=25565, mode="advanced", status="running")
        async with database.session_factory() as session:
            session.add(ServerBranchModel(id=f"br-{sid}", server_id=sid, name="dev"))
            await session.commit()

        bus = EventBus()
        with pytest.raises(ValidationError):
            await CreateExposureTargetHandler(bus).handle(
                CreateExposureTargetCommand(server_id=sid, branch_name="dev")
            )
        async with UnitOfWork() as uow:
            saved = await SQLServerExposureRepository(uow.session).get(sid, branch_name="dev")
        assert saved is None or saved.targets == []

    async def test_create_companion_on_branch_uses_allocated_port_not_main_registration(
        self, tmp_path: Path
    ) -> None:
        bus = await self._seed_branch_runtime(
            tmp_path, "srv-branch-bedrock", plugin_ports={"bedrock": 25632}
        )
        await RegisterServerPortHandler(bus).handle(
            RegisterServerPortCommand(
                server_id="srv-branch-bedrock",
                service_type="bedrock",
                protocol="udp",
                port=19132,
            )
        )
        res = await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(
                server_id="srv-branch-bedrock", branch_name="dev", service_type="bedrock"
            )
        )
        assert res.data["service_type"] == "bedrock"
        assert res.data["local_port"] == 25632

    async def test_create_companion_on_branch_without_allocated_port_never_falls_back(
        self, tmp_path: Path
    ) -> None:
        bus = await self._seed_branch_runtime(
            tmp_path, "srv-branch-bedrock-missing", plugin_ports={"voice": 25603}
        )
        await RegisterServerPortHandler(bus).handle(
            RegisterServerPortCommand(
                server_id="srv-branch-bedrock-missing",
                service_type="bedrock",
                protocol="udp",
                port=19132,
            )
        )
        with pytest.raises(UnregisteredPortError):
            await CreateExposureTargetHandler(bus).handle(
                CreateExposureTargetCommand(
                    server_id="srv-branch-bedrock-missing",
                    branch_name="dev",
                    service_type="bedrock",
                )
            )
        async with UnitOfWork() as uow:
            dev = await SQLServerExposureRepository(uow.session).get(
                "srv-branch-bedrock-missing", branch_name="dev"
            )
        assert dev is None or dev.targets == []

    async def test_cloudflare_enable_forwards_branch_name_and_port(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bus = await self._seed_branch_runtime(tmp_path, "srv-branch-cf-enable")
        exposure_id = "exp-branch-cf-enable"
        async with UnitOfWork() as uow:
            await SQLServerExposureRepository(uow.session).save(
                ServerExposure(
                    server_id="srv-branch-cf-enable",
                    branch_name="dev",
                    method=ExposureMethod.CLOUDFLARE_TCP,
                    id=exposure_id,
                    desired_state=DesiredState.DISABLED,
                    targets=[
                        ServerExposureTarget(
                            id="tgt-branch-cf-enable",
                            exposure_id=exposure_id,
                            local_port=25600,
                            protocol=TargetProtocol.TCP,
                            service_type=ServiceType.JAVA,
                            status=ExposureStatus.DISABLED,
                        )
                    ],
                )
            )
            await uow.commit()

        fake_client = _FakeCloudflareClient()
        monkeypatch.setattr(exposure_commands, "CloudflareClient", lambda _t: fake_client)
        monkeypatch.setattr(
            exposure_commands,
            "get_server_cloudflared_supervisor",
            lambda _sid: _FakeServerSupervisor(),
        )
        res = await EnableServerExposureHandler(bus).handle(
            EnableServerExposureCommand(
                server_id="srv-branch-cf-enable",
                branch_name="dev",
                cloudflare_token="tok",
                hostname="mc.example.com",
                acknowledged_warning=True,
            )
        )

        assert res.data["branch_name"] == "dev"
        assert fake_client.ingresses[0][1] == [
            {"hostname": "mc.example.com", "service": "tcp://127.0.0.1:25600"},
            {"service": "http_status:404"},
        ]
        async with UnitOfWork() as uow:
            main = await SQLServerExposureRepository(uow.session).get("srv-branch-cf-enable")
        assert main is None

    async def test_router_mapping_moves_to_resumed_branch_port(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bus = await self._seed_branch_runtime(tmp_path, "srv-router", game_port=25602)
        upnp = _FakeUPnPService()
        monkeypatch.setattr(exposure_commands, "AsyncUPnPService", lambda: upnp)
        exposure = ServerExposure(
            server_id="srv-router",
            branch_name="dev",
            method=ExposureMethod.PORT_FORWARD,
            id="branch-router",
            desired_state=DesiredState.ENABLED,
            targets=[
                ServerExposureTarget(
                    id="branch-router-java",
                    exposure_id="branch-router",
                    local_port=25600,
                    status=ExposureStatus.PENDING_START,
                    error_code="PENDING_START",
                )
            ],
        )
        async with UnitOfWork() as uow:
            await SQLServerExposureRepository(uow.session).save(exposure)
            await uow.commit()

        assert await exposure_commands.reconcile_pending_exposure_on_start(
            "srv-router", "dev", event_bus=bus
        )
        assert [mapping["internal_port"] for mapping in upnp.attempts] == [25602]
        async with UnitOfWork() as uow:
            saved = await SQLServerExposureRepository(uow.session).get("srv-router", "dev")
        assert saved is not None
        assert saved.targets[0].local_port == 25602
        assert saved.targets[0].status == ExposureStatus.ACTIVE

    async def test_cloudflare_port_drift_fails_closed_with_ingress_changed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bus = await self._seed_branch_runtime(
            tmp_path, "srv-branch-cf-drift", game_port=25602
        )
        exposure_id = "exp-branch-cf-drift"
        exposure = ServerExposure(
            server_id="srv-branch-cf-drift",
            branch_name="dev",
            method=ExposureMethod.CLOUDFLARE_TCP,
            id=exposure_id,
            desired_state=DesiredState.ENABLED,
            targets=[
                ServerExposureTarget(
                    id="tgt-branch-cf-drift",
                    exposure_id=exposure_id,
                    local_port=25600,
                    protocol=TargetProtocol.TCP,
                    service_type=ServiceType.JAVA,
                    status=ExposureStatus.PENDING_START,
                    public_address="mc.example.com",
                    error_code="PENDING_START",
                    error_message="saved",
                )
            ],
        )
        exposure.set_cloudflare_credentials(
            "tun-cf-1", exposure_commands._panel_encryption().encrypt(b"cf-token")
        )
        async with UnitOfWork() as uow:
            await SQLServerExposureRepository(uow.session).save(exposure)
            await uow.commit()
        monkeypatch.setattr(
            exposure_commands,
            "get_server_cloudflared_supervisor",
            lambda _sid: _FakeServerSupervisor(),
        )

        result = await exposure_commands.reconcile_pending_exposure_on_start(
            "srv-branch-cf-drift", "dev", event_bus=bus
        )

        assert result is False
        async with UnitOfWork() as uow:
            saved = await SQLServerExposureRepository(uow.session).get(
                "srv-branch-cf-drift", branch_name="dev"
            )
        assert saved is not None
        assert saved.desired_state == DesiredState.ENABLED
        assert saved.has_cloudflare_credentials is False
        assert saved.cloudflare_tunnel_id is None
        assert saved.targets[0].local_port == 25602
        assert saved.targets[0].error_code == "INGRESS_CHANGED"
        assert saved.targets[0].status == ExposureStatus.ERROR


class TestBranchGameSecurityWarnings:
    def _server(self, root: Path, *, online: bool = True, whitelist: bool = True):
        return SimpleNamespace(
            deployment=SimpleNamespace(root_path=str(root)),
            properties=SimpleNamespace(online_mode=online, whitelist=whitelist),
        )

    def _write_branch_props(self, root: Path, content: str) -> None:
        props = root / ".onx" / "worktrees" / "dev" / "server.properties"
        props.parent.mkdir(parents=True, exist_ok=True)
        props.write_text(content, encoding="utf-8")

    def test_branch_props_online_mode_off_and_whitelist_off_warn(self, tmp_path: Path) -> None:
        from app.modules.exposure.application.queries import _game_security_warnings

        self._write_branch_props(tmp_path, "online-mode=false\nwhite-list=false\n")
        ctx = {"is_branch": True, "branch_name": "dev", "allow_public_test_join": True}

        warnings = _game_security_warnings(self._server(tmp_path), ctx)

        assert warnings == [
            "online-mode=false: Minecraft does not verify player identities.",
            "The Minecraft whitelist is not enabled.",
        ]

    def test_branch_props_secure_values_produce_no_warnings(self, tmp_path: Path) -> None:
        from app.modules.exposure.application.queries import _game_security_warnings

        self._write_branch_props(tmp_path, "online-mode=true\nwhite-list=true\n")
        ctx = {"is_branch": True, "branch_name": "dev", "allow_public_test_join": False}

        assert _game_security_warnings(self._server(tmp_path), ctx) == []

    def test_branch_whitelist_off_warns_even_with_legacy_flag_false(self, tmp_path: Path) -> None:
        from app.modules.exposure.application.queries import _game_security_warnings

        self._write_branch_props(tmp_path, "online-mode=true\nwhite-list=false\n")
        ctx = {"is_branch": True, "branch_name": "dev", "allow_public_test_join": False}

        assert _game_security_warnings(self._server(tmp_path), ctx) == [
            "The Minecraft whitelist is not enabled."
        ]

    def test_branch_missing_props_falls_back_to_unknown_warning(self, tmp_path: Path) -> None:
        from app.modules.exposure.application.queries import _game_security_warnings

        ctx = {"is_branch": True, "branch_name": "dev", "allow_public_test_join": False}

        assert _game_security_warnings(self._server(tmp_path), ctx) == [
            "Branch authentication and whitelist state are unknown; "
            "verify server.properties."
        ]

    def test_branch_props_symlink_is_not_followed(self, tmp_path: Path) -> None:
        from app.modules.exposure.application.queries import _game_security_warnings

        outside = tmp_path / "outside.properties"
        outside.write_text("online-mode=false\nwhite-list=false\n", encoding="utf-8")
        props = tmp_path / ".onx" / "worktrees" / "dev" / "server.properties"
        props.parent.mkdir(parents=True, exist_ok=True)
        props.symlink_to(outside)
        ctx = {"is_branch": True, "branch_name": "dev", "allow_public_test_join": False}

        assert _game_security_warnings(self._server(tmp_path), ctx) == [
            "Branch authentication and whitelist state are unknown; "
            "verify server.properties."
        ]

    def test_main_warnings_still_use_server_properties(self, tmp_path: Path) -> None:
        from app.modules.exposure.application.queries import _game_security_warnings

        server = self._server(tmp_path, online=False, whitelist=False)

        assert _game_security_warnings(server, {"is_branch": False}) == [
            "online-mode=false: Minecraft does not verify player identities.",
            "The Minecraft whitelist is not enabled.",
        ]


class TestBranchScopedDeletePort:
    async def _setup_branch_targets(
        self, tmp_path: Path, sid: str
    ) -> tuple[EventBus, str, str]:
        await seed_server(sid, sid, tmp_path / sid, port=25565, status="running")
        bus = EventBus()
        reg = await RegisterServerPortHandler(bus).handle(
            RegisterServerPortCommand(
                server_id=sid, service_type="bedrock", protocol="udp", port=19132
            )
        )
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id=sid, service_type="java")
        )
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(
                server_id=sid, branch_name="dev", service_type="bedrock"
            )
        )
        async with UnitOfWork() as uow:
            dev = await SQLServerExposureRepository(uow.session).get(sid, branch_name="dev")
        assert dev is not None and len(dev.targets) == 1
        return bus, reg.data["id"], dev.targets[0].id or ""

    async def _targets(self, sid: str, branch: str) -> list[str]:
        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get(sid, branch_name=branch)
        assert exp is not None
        return [t.service_type.value for t in exp.targets]

    async def test_explicit_branch_registered_port_deletes_only_that_branch(
        self, tmp_path: Path
    ) -> None:
        bus, port_id, _dev_target_id = await self._setup_branch_targets(tmp_path, "srv-del-dev")
        res = await DeleteServerPortHandler(bus).handle(
            DeleteServerPortCommand(
                server_id="srv-del-dev", port_id=port_id, branch_name="dev"
            )
        )
        assert res.success is True
        assert await self._targets("srv-del-dev", "dev") == []
        assert await self._targets("srv-del-dev", "main") == ["java"]
        ports = await ListServerPortsHandler().handle(
            ListServerPortsQuery(server_id="srv-del-dev")
        )
        assert ports == []

    async def test_omitted_branch_searches_all_branches(self, tmp_path: Path) -> None:
        bus, _port_id, dev_target_id = await self._setup_branch_targets(
            tmp_path, "srv-del-any"
        )
        res = await DeleteServerPortHandler(bus).handle(
            DeleteServerPortCommand(server_id="srv-del-any", port_id=dev_target_id)
        )
        assert res.success is True
        assert await self._targets("srv-del-any", "dev") == []
        assert await self._targets("srv-del-any", "main") == ["java"]

    async def test_explicit_wrong_branch_does_not_delete_dev_target(
        self, tmp_path: Path
    ) -> None:
        bus, _port_id, dev_target_id = await self._setup_branch_targets(
            tmp_path, "srv-del-wrong"
        )
        with pytest.raises(NotFoundError):
            await DeleteServerPortHandler(bus).handle(
                DeleteServerPortCommand(
                    server_id="srv-del-wrong",
                    port_id=dev_target_id,
                    branch_name="main",
                )
            )
        assert await self._targets("srv-del-wrong", "dev") == ["bedrock"]


class TestProviderIoOutsideUoW:
    async def test_create_target_upnp_attempt_after_commit_with_no_open_session(
        self, tmp_path: Path
    ) -> None:
        await seed_server(
            "srv-io-create", "IoCreate", tmp_path / "ic", port=25565, status="running"
        )
        bus = EventBus()
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-io-create")
        )
        ok = UPnPResult(
            success=True, external_ip="198.51.100.9", external_port=25565, internal_port=25565
        )
        with patch(
            "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
            AsyncMock(return_value=ok),
        ):
            await SetServerExposureHandler(bus).handle(
                SetServerExposureCommand(
                    server_id="srv-io-create", method="port_forward", desired_state="ENABLED"
                )
            )
        await RegisterServerPortHandler(bus).handle(
            RegisterServerPortCommand(
                server_id="srv-io-create", service_type="bedrock", protocol="udp", port=19132
            )
        )

        call_order: list[str] = []
        pools: list[int] = []
        orig_commit = UnitOfWork.commit

        async def tracking_commit(self: UnitOfWork) -> None:
            call_order.append("uow_commit")
            await orig_commit(self)

        async def tracking_attempt(*_args: object, **_kwargs: object) -> UPnPResult:
            call_order.append("network_attempt")
            assert database.engine is not None
            pools.append(database.engine.pool.checkedout())
            return UPnPResult(
                success=True,
                external_ip="198.51.100.9",
                external_port=19132,
                internal_port=19132,
            )

        with (
            patch.object(UnitOfWork, "commit", tracking_commit),
            patch(
                "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
                side_effect=tracking_attempt,
            ),
        ):
            res = await CreateExposureTargetHandler(bus).handle(
                CreateExposureTargetCommand(
                    server_id="srv-io-create", service_type="bedrock"
                )
            )
        assert res.success is True
        assert call_order.index("uow_commit") < call_order.index("network_attempt")
        assert pools == [0]
        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-io-create")
        assert exp is not None
        bedrock = next(t for t in exp.targets if t.service_type == ServiceType.BEDROCK)
        assert bedrock.public_address == "198.51.100.9:19132"

    async def test_delete_port_detach_runs_with_no_open_session(self, tmp_path: Path) -> None:
        await seed_server(
            "srv-io-delete", "IoDelete", tmp_path / "id", port=25565, status="running"
        )
        bus = EventBus()
        reg = await RegisterServerPortHandler(bus).handle(
            RegisterServerPortCommand(
                server_id="srv-io-delete", service_type="bedrock", protocol="udp", port=19132
            )
        )
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-io-delete")
        )
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-io-delete", service_type="bedrock")
        )
        async with UnitOfWork() as uow:
            repo = SQLServerExposureRepository(uow.session)
            exp = await repo.get("srv-io-delete")
            assert exp is not None
            bedrock = next(t for t in exp.targets if t.service_type == ServiceType.BEDROCK)
            bedrock.set_public_address("198.51.100.9:19132")
            exp.set_method(ExposureMethod.PORT_FORWARD)
            await repo.save(exp)
            await uow.commit()

        pools: list[int] = []

        async def tracking_delete(*_args: object, **_kwargs: object) -> bool:
            assert database.engine is not None
            pools.append(database.engine.pool.checkedout())
            return True

        with patch(
            "app.modules.exposure.application.commands.AsyncUPnPService.delete_mapping",
            side_effect=tracking_delete,
        ):
            res = await DeleteServerPortHandler(bus).handle(
                DeleteServerPortCommand(server_id="srv-io-delete", port_id=reg.data["id"])
            )
        assert res.success is True
        assert pools == [0]
        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-io-delete")
        assert exp is not None
        assert [t.service_type for t in exp.targets] == [ServiceType.JAVA]

    async def test_create_target_on_pending_start_never_attempts_upnp(
        self, tmp_path: Path
    ) -> None:
        await seed_server(
            "srv-io-pending", "IoPending", tmp_path / "ip", port=25565, status="stopped"
        )
        bus = EventBus()
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-io-pending")
        )
        attempt = AsyncMock(
            return_value=UPnPResult(
                success=True, external_ip="198.51.100.9", external_port=25565, internal_port=25565
            )
        )
        with patch(
            "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
            attempt,
        ):
            await SetServerExposureHandler(bus).handle(
                SetServerExposureCommand(
                    server_id="srv-io-pending", method="port_forward", desired_state="ENABLED"
                )
            )
            attempt.assert_not_awaited()
            await RegisterServerPortHandler(bus).handle(
                RegisterServerPortCommand(
                    server_id="srv-io-pending", service_type="bedrock", protocol="udp", port=19132
                )
            )
            res = await CreateExposureTargetHandler(bus).handle(
                CreateExposureTargetCommand(server_id="srv-io-pending", service_type="bedrock")
            )
            attempt.assert_not_awaited()
        assert res.data["status"] == "PENDING_START"


class TestDelayedProviderIoSupersession:
    """Delayed provider I/O must never overwrite a newer Off/switch state."""

    async def _wait_for(self, predicate: Callable[[], bool]) -> None:
        for _ in range(200):
            if predicate():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("condition not met in time")

    async def _seed_enabled_target(self, tmp_path: Path, sid: str) -> EventBus:
        await seed_server(sid, sid, tmp_path / sid, port=25565, status="running")
        bus = EventBus()
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id=sid)
        )
        return bus

    async def _load(self, sid: str) -> ServerExposure:
        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get(sid)
        assert exp is not None
        return exp

    async def test_disable_before_release_compensates_upnp_and_keeps_off(
        self, tmp_path: Path
    ) -> None:
        sid = "srv-delay-disable"
        bus = await self._seed_enabled_target(tmp_path, sid)
        started, release = asyncio.Event(), asyncio.Event()
        delete_mock = AsyncMock(return_value=True)

        async def blocking_attempt(*_args: object, **_kwargs: object) -> UPnPResult:
            started.set()
            await release.wait()
            return UPnPResult(
                success=True,
                external_ip="198.51.100.5",
                external_port=25565,
                internal_port=25565,
            )

        with (
            patch(
                "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
                side_effect=blocking_attempt,
            ),
            patch(
                "app.modules.exposure.application.commands.AsyncUPnPService.delete_mapping",
                delete_mock,
            ),
        ):
            res = await SetServerExposureHandler(bus).handle(
                SetServerExposureCommand(
                    server_id=sid, method="port_forward", desired_state="ENABLED"
                )
            )
            assert started.is_set() and not release.is_set()
            dis = await DisableServerExposureHandler(bus).handle(
                DisableServerExposureCommand(server_id=sid)
            )
            assert dis.data["desired_state"] == "DISABLED"
            release.set()
            await self._wait_for(lambda: delete_mock.await_count >= 1)

        assert res.success is True
        assert delete_mock.await_count == 1
        assert delete_mock.await_args.args[0] == 25565
        exp = await self._load(sid)
        assert exp.desired_state == DesiredState.DISABLED
        assert exp.targets[0].status == ExposureStatus.DISABLED
        assert exp.targets[0].public_address is None

    async def test_provider_failure_after_disable_never_overwrites_off(
        self, tmp_path: Path
    ) -> None:
        sid = "srv-delay-failure"
        bus = await self._seed_enabled_target(tmp_path, sid)
        started, release = asyncio.Event(), asyncio.Event()

        async def failing_attempt(*_args: object, **_kwargs: object) -> UPnPResult:
            started.set()
            await release.wait()
            raise RuntimeError("provider boom after disable")

        with patch(
            "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
            side_effect=failing_attempt,
        ):
            await SetServerExposureHandler(bus).handle(
                SetServerExposureCommand(
                    server_id=sid, method="port_forward", desired_state="ENABLED"
                )
            )
            assert started.is_set()
            await DisableServerExposureHandler(bus).handle(
                DisableServerExposureCommand(server_id=sid)
            )
            release.set()
            await asyncio.sleep(0.3)

        exp = await self._load(sid)
        assert exp.desired_state == DesiredState.DISABLED
        assert exp.targets[0].status == ExposureStatus.DISABLED
        assert exp.targets[0].error_code is None

    async def test_reenable_before_release_compensates_only_stale_mapping(
        self, tmp_path: Path
    ) -> None:
        sid = "srv-delay-reenable"
        bus = await self._seed_enabled_target(tmp_path, sid)
        started, release = asyncio.Event(), asyncio.Event()
        delete_mock = AsyncMock(return_value=True)
        calls = 0

        async def attempt(*_args: object, **_kwargs: object) -> UPnPResult:
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                await release.wait()
                return UPnPResult(
                    success=True,
                    external_ip="198.51.100.5",
                    external_port=25565,
                    internal_port=25565,
                )
            return UPnPResult(
                success=True,
                external_ip="198.51.100.6",
                external_port=25565,
                internal_port=25565,
            )

        with (
            patch(
                "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
                side_effect=attempt,
            ),
            patch(
                "app.modules.exposure.application.commands.AsyncUPnPService.delete_mapping",
                delete_mock,
            ),
        ):
            await SetServerExposureHandler(bus).handle(
                SetServerExposureCommand(
                    server_id=sid, method="port_forward", desired_state="ENABLED"
                )
            )
            assert started.is_set()
            second = await SetServerExposureHandler(bus).handle(
                SetServerExposureCommand(
                    server_id=sid, method="port_forward", desired_state="ENABLED"
                )
            )
            assert second.data["targets"][0]["public_address"] == "198.51.100.6:25565"
            release.set()
            await self._wait_for(lambda: delete_mock.await_count >= 1)
            await asyncio.sleep(0.1)

        assert delete_mock.await_count == 1
        exp = await self._load(sid)
        assert exp.desired_state == DesiredState.ENABLED
        assert exp.targets[0].status == ExposureStatus.ACTIVE
        assert exp.targets[0].public_address == "198.51.100.6:25565"

    async def test_reconcile_delayed_upnp_compensated_and_off_preserved(
        self, tmp_path: Path
    ) -> None:
        sid = "srv-delay-reconcile"
        await seed_server(sid, sid, tmp_path / sid, port=25565, status="running")
        exp = ServerExposure(
            server_id=sid,
            method=ExposureMethod.PORT_FORWARD,
            id="exp-delay-reconcile",
            desired_state=DesiredState.ENABLED,
            targets=[
                ServerExposureTarget(
                    id="t-delay-reconcile",
                    exposure_id="exp-delay-reconcile",
                    local_port=25565,
                    status=ExposureStatus.ACTIVE,
                    public_address="198.51.100.5:25565",
                )
            ],
        )
        async with UnitOfWork() as uow:
            await SQLServerExposureRepository(uow.session).save(exp)
            await uow.commit()

        bus = EventBus()
        started, release = asyncio.Event(), asyncio.Event()
        delete_mock = AsyncMock(return_value=True)

        async def blocking_attempt(*_args: object, **_kwargs: object) -> UPnPResult:
            started.set()
            await release.wait()
            return UPnPResult(
                success=True,
                external_ip="198.51.100.5",
                external_port=25565,
                internal_port=25565,
            )

        with (
            patch(
                "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
                side_effect=blocking_attempt,
            ),
            patch(
                "app.modules.exposure.application.commands.AsyncUPnPService.delete_mapping",
                delete_mock,
            ),
        ):
            # Reconcile awaits guarded actions inline (no inline timeout), so
            # drive it as a task and release the provider from the test task.
            reconcile_task = asyncio.create_task(
                ReconcileExposureHandler(bus).handle(ReconcileExposureCommand())
            )
            await asyncio.wait_for(started.wait(), timeout=2.0)
            await DisableServerExposureHandler(bus).handle(
                DisableServerExposureCommand(server_id=sid)
            )
            count_after_disable = delete_mock.await_count
            release.set()
            await asyncio.wait_for(reconcile_task, timeout=2.0)
            assert delete_mock.await_count > count_after_disable

        assert delete_mock.await_count >= 2
        saved = await self._load(sid)
        assert saved.desired_state == DesiredState.DISABLED
        assert saved.targets[0].status == ExposureStatus.DISABLED

    async def test_method_switch_before_release_compensates_stale_upnp(
        self, tmp_path: Path
    ) -> None:
        sid = "srv-delay-switch"
        bus = await self._seed_enabled_target(tmp_path, sid)
        started, release = asyncio.Event(), asyncio.Event()
        delete_mock = AsyncMock(return_value=True)

        async def blocking_attempt(*_args: object, **_kwargs: object) -> UPnPResult:
            started.set()
            await release.wait()
            return UPnPResult(
                success=True,
                external_ip="198.51.100.5",
                external_port=25565,
                internal_port=25565,
            )

        with (
            patch(
                "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
                side_effect=blocking_attempt,
            ),
            patch(
                "app.modules.exposure.application.commands.AsyncUPnPService.delete_mapping",
                delete_mock,
            ),
            patch("asyncio.create_subprocess_exec", return_value=_mock_subprocess()),
            patch.object(
                exposure_commands,
                "get_playit_supervisor",
                lambda: SimpleNamespace(
                    start=AsyncMock(),
                    stop=AsyncMock(),
                    is_running=False,
                    status=ExposureStatus.STOPPED,
                ),
            ),
        ):
            await SetServerExposureHandler(bus).handle(
                SetServerExposureCommand(
                    server_id=sid, method="port_forward", desired_state="ENABLED"
                )
            )
            assert started.is_set()
            switched = await SetServerExposureHandler(bus).handle(
                SetServerExposureCommand(
                    server_id=sid, method="playit", desired_state="ENABLED"
                )
            )
            assert switched.data["method"] == "playit"
            release.set()
            await self._wait_for(lambda: delete_mock.await_count >= 1)
            await asyncio.sleep(0.1)

        assert delete_mock.await_count == 1
        exp = await self._load(sid)
        assert exp.method == ExposureMethod.PLAYIT
        assert exp.desired_state == DesiredState.ENABLED
        assert exp.targets[0].status == ExposureStatus.CLAIM_REQUIRED
        assert exp.targets[0].public_address is None
