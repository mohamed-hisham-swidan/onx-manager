"""UPnP infrastructure service and server UPnP port-forwarding command tests."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.config import init_active_panel_bind
from app.core.event_bus import EventBus
from app.core.exceptions import InvalidValueError
from app.core.persistence.unit_of_work import UnitOfWork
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
    StopAllExposuresCommand,
    StopAllExposuresHandler,
)
from app.modules.exposure.domain.aggregate import DENY_LIST_PORTS, ServerExposure
from app.modules.exposure.domain.value_objects import (
    ExposureMethod,
    ExposureStatus,
    ServiceType,
    TargetProtocol,
)
from app.modules.exposure.infrastructure.playit_agent import (
    get_playit_supervisor,
    reset_playit_supervisor,
)
from app.modules.exposure.infrastructure.repository import SQLServerExposureRepository
from app.modules.exposure.infrastructure.upnp import AsyncUPnPService, UPnPResult
from app.modules.server.domain.value_objects import PortNumber
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import ServerId
from tests.helpers import seed_server


@pytest.fixture(autouse=True)
async def _isolate_upnp():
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
        patch("os.getpgid", return_value=99999, create=True),
    ):
        yield
        await get_playit_supervisor().stop()
    reset_playit_supervisor()


async def _seed_port_forward_exposure(server_id: str) -> None:
    async with UnitOfWork() as uow:
        await SQLServerExposureRepository(uow.session).save(
            ServerExposure(server_id=server_id, method=ExposureMethod.PORT_FORWARD)
        )
        await uow.commit()


# ===========================================================================
# AsyncUPnPService Infrastructure
# ===========================================================================


class TestAsyncUPnPService:
    @pytest.mark.parametrize(
        "ip,is_private",
        [
            ("192.168.1.1", True),
            ("10.0.0.5", True),
            ("172.16.0.1", True),
            ("100.64.0.1", True),
            ("100.127.255.254", True),
            ("127.0.0.1", True),
            ("8.8.8.8", False),
            ("1.1.1.1", False),
            ("93.184.216.34", False),
        ],
    )
    def test_is_private_or_cgnat(self, ip: str, is_private: bool) -> None:
        assert AsyncUPnPService.is_private_or_cgnat(ip) is is_private

    @pytest.mark.parametrize(
        "port,valid,err_code",
        [
            (8000, True, None),
            (8080, True, None),
            (25565, True, None),
            (0, False, "INVALID_PORT"),
            (65536, False, "INVALID_PORT"),
            (-1, False, "INVALID_PORT"),
            (25575, False, "DENY_LIST_VIOLATION"),
            (3306, False, "DENY_LIST_VIOLATION"),
            (5432, False, "DENY_LIST_VIOLATION"),
            (6379, False, "DENY_LIST_VIOLATION"),
            (27017, False, "DENY_LIST_VIOLATION"),
            (9090, False, "DENY_LIST_VIOLATION"),
            (9100, False, "DENY_LIST_VIOLATION"),
        ],
    )
    def test_validate_external_port(self, port: int, valid: bool, err_code: str | None) -> None:
        is_val, code, _msg = AsyncUPnPService.validate_external_port(port)
        assert is_val is valid
        assert code == err_code

    async def test_attempt_mapping_unsupported_router(self) -> None:
        service = AsyncUPnPService(timeout=1)
        with patch.object(service, "_discover_igd", return_value=None):
            result = await service.attempt_mapping(internal_port=8000, requested_external_port=8000)
            assert result.success is False
            assert result.error_code == "UPNP_UNSUPPORTED"
            assert "UPnP is disabled" in (result.error_message or "")

    @pytest.mark.parametrize(
        "wan_ip",
        [
            "10.0.0.1",
            "172.16.5.20",
            "192.168.1.1",
            "100.64.0.1",
            "100.127.255.254",
            "127.0.0.1",
            "169.254.1.1",
            "2001:4860:4860::8888",
            "224.0.0.1",
            "not-an-ip",
        ],
    )
    async def test_attempt_mapping_rejects_non_public_wan_ips_without_mapping(
        self, wan_ip: str
    ) -> None:
        service = AsyncUPnPService(timeout=1)
        mock_upnp = MagicMock()
        mock_upnp.get_external_ip = AsyncMock(return_value=wan_ip)
        mock_upnp.add_port_mapping = AsyncMock(return_value=None)

        with patch.object(service, "_discover_igd", return_value=mock_upnp):
            result = await service.attempt_mapping(internal_port=8000, requested_external_port=8000)
            assert result.success is False
            assert result.error_code == "CGNAT_DETECTED"
            assert result.external_ip == wan_ip
            assert wan_ip in (result.error_message or "")
            assert "Cloudflare" in (result.fix_hint or "")
            mock_upnp.add_port_mapping.assert_not_awaited()

    async def test_add_timeout_does_not_open_an_adjacent_port(self) -> None:
        service = AsyncUPnPService(timeout=1)
        router = MagicMock(lan_address="192.168.1.100")
        router.get_external_ip = AsyncMock(return_value="93.184.216.34")
        router.add_port_mapping = AsyncMock(side_effect=TimeoutError)
        with patch.object(service, "_discover_igd", return_value=router):
            result = await service.attempt_mapping(internal_port=8000, requested_external_port=8000)
        assert not result.success and result.error_code == "UPNP_TIMEOUT"
        router.add_port_mapping.assert_awaited_once()
        assert router.add_port_mapping.await_args.kwargs["external_port"] == 8000

    async def test_attempt_mapping_success_conflict_retry_and_delete(self) -> None:
        service = AsyncUPnPService(timeout=1)
        mock_upnp = MagicMock()
        mock_upnp.get_external_ip = AsyncMock(return_value="93.184.216.34")
        mock_upnp.lan_address = "192.168.1.100"
        mock_upnp.add_port_mapping = AsyncMock(return_value=None)
        mock_upnp.delete_port_mapping = AsyncMock(return_value=None)

        with patch.object(service, "_discover_igd", return_value=mock_upnp):
            res = await service.attempt_mapping(internal_port=8000, requested_external_port=8000)
            assert res.success is True
            assert res.external_ip == "93.184.216.34"
            assert res.external_port == 8000
            assert res.auto_fixed is False
            mock_upnp.add_port_mapping.assert_awaited_once_with(
                external_port=8000,
                protocol="TCP",
                internal_port=8000,
                lan_address="192.168.1.100",
                description="ONX-Manager-Panel",
            )

            # Conflict on 8000 retries on 8001 with auto_fixed=True.
            mock_upnp.add_port_mapping = AsyncMock(
                side_effect=[Exception("ConflictInMappingEntry"), None]
            )
            retry_res = await service.attempt_mapping(
                internal_port=8000, requested_external_port=8000
            )
            assert retry_res.success is True
            assert retry_res.external_port == 8001
            assert retry_res.auto_fixed is True
            assert "alternate port 8001" in (retry_res.fix_hint or "")
            assert mock_upnp.add_port_mapping.await_count == 2

            mock_upnp.get_specific_port_mapping = AsyncMock(
                return_value=SimpleNamespace(
                    description="ONX-Manager-Panel",
                    internal_port=8000,
                    lan_address="192.168.1.100",
                )
            )
            assert (
                await service.delete_mapping(external_port=8000, owner="ONX-Manager-Panel") is True
            )
            mock_upnp.delete_port_mapping.assert_awaited_once_with(
                external_port=8000, protocol="TCP"
            )

    async def test_rpc_timeout_returns_structured_error(self) -> None:
        fake_igd = MagicMock()

        async def _hang_ip() -> str:
            await asyncio.sleep(5.0)
            return "1.2.3.4"

        fake_igd.get_external_ip = _hang_ip
        svc = AsyncUPnPService(timeout=1, rpc_timeout=0.02)

        with patch.object(svc, "_discover_igd", AsyncMock(return_value=fake_igd)):
            result = await svc.attempt_mapping(internal_port=25565, requested_external_port=25565)
        assert result.success is False
        assert result.error_code == "UPNP_TIMEOUT"


# ===========================================================================
# Server UPnP Commands: Mapping, Errors, Deny-List, Validation & Cleanup
# ===========================================================================


class TestServerUPnPCommands:
    async def test_mapping_success_address_format_conflict_retry_and_idempotency(
        self, tmp_path: Path
    ) -> None:
        await seed_server("srv-upnp-1", "S1", tmp_path / "s1", port=25565, status="running")
        await seed_server("srv-upnp-2", "S2", tmp_path / "s2", port=25565, status="running")
        bus = EventBus()

        # 1. Direct success reports bare {ip}:{port} (no http:// scheme) and is idempotent.
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-upnp-1")
        )
        ok_result = UPnPResult(
            success=True, external_ip="203.0.113.50", external_port=25565, internal_port=25565
        )
        with patch(
            "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
            AsyncMock(return_value=ok_result),
        ):
            r1 = await SetServerExposureHandler(bus).handle(
                SetServerExposureCommand(
                    server_id="srv-upnp-1", method="port_forward", desired_state="ENABLED"
                )
            )
            assert r1.data["aggregate_status"] == "ACTIVE"
            addr = r1.data["targets"][0]["public_address"]
            assert addr == "203.0.113.50:25565"
            assert not addr.startswith(("http://", "https://"))

            r2 = await EnableServerExposureHandler(bus).handle(
                EnableServerExposureCommand(server_id="srv-upnp-1")
            )
            assert r2.success is True
            assert r2.data["aggregate_status"] == "ACTIVE"

        # 2. Alternate port retry reports mapped alternate port.
        await _seed_port_forward_exposure("srv-upnp-2")
        retry_result = UPnPResult(
            success=True,
            external_ip="198.51.100.4",
            external_port=25566,
            internal_port=25565,
            auto_fixed=True,
            fix_hint="Mapped to alternate port 25566.",
        )
        with patch(
            "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
            AsyncMock(return_value=retry_result),
        ):
            r_retry = await EnableServerExposureHandler(bus).handle(
                EnableServerExposureCommand(server_id="srv-upnp-2")
            )
            assert r_retry.data["aggregate_status"] == "ACTIVE"
            assert r_retry.data["target"]["public_address"] == "198.51.100.4:25566"

    @pytest.mark.parametrize(
        "error_code,message",
        [
            ("UPNP_UNSUPPORTED", "UPnP is disabled or not supported by your local router."),
            ("PORT_CONFLICT", "Requested port 25565 and adjacent alternate ports are mapped."),
            ("DOUBLE_NAT_DETECTED", "Router WAN 192.168.1.1 is RFC1918 private (Double-NAT)."),
            ("DOUBLE_NAT_DETECTED", "Router WAN 100.64.0.1 is RFC6598 CGNAT."),
        ],
    )
    async def test_upnp_failure_codes_transition_target_to_error(
        self, tmp_path: Path, error_code: str, message: str
    ) -> None:
        sid = f"srv-err-{error_code.lower()}"
        await seed_server(sid, "ErrSrv", tmp_path / sid, port=25565, status="running")
        await _seed_port_forward_exposure(sid)

        err_result = UPnPResult(success=False, error_code=error_code, error_message=message)
        with patch(
            "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
            AsyncMock(return_value=err_result),
        ):
            res = await EnableServerExposureHandler(EventBus()).handle(
                EnableServerExposureCommand(server_id=sid)
            )
            assert res.data["aggregate_status"] == "ERROR"
            assert res.data["target"]["status"] == "ERROR"
            assert res.data["target"]["error_code"] == error_code

    @pytest.mark.parametrize("blocked_port", [25575, 3306, 5432, 6379, 27017, 9090, 9100])
    async def test_deny_list_ports_rejected_for_targets_and_upnp_validation(
        self, tmp_path: Path, blocked_port: int
    ) -> None:
        assert blocked_port in DENY_LIST_PORTS
        valid, code, _ = AsyncUPnPService.validate_external_port(blocked_port)
        assert valid is False and code == "DENY_LIST_VIOLATION"

        sid = f"srv-deny-{blocked_port}"
        await seed_server(sid, "DenySrv", tmp_path / sid, port=blocked_port, status="running")
        with pytest.raises(InvalidValueError, match="deny-list|reserved for internal services"):
            await CreateExposureTargetHandler(EventBus()).handle(
                CreateExposureTargetCommand(server_id=sid)
            )

    async def test_protocol_service_and_port_change_validation(self, tmp_path: Path) -> None:
        exp = ServerExposure(server_id="srv-val", method=ExposureMethod.PORT_FORWARD)

        # Mismatched local_port rejected.
        with pytest.raises(InvalidValueError, match="must equal the server's game port"):
            exp.create_target(local_port=25566, server_port=25565, target_id="t-1")

        # Protocol/service affinity enforced (Java requires TCP, Bedrock requires UDP).
        with pytest.raises(InvalidValueError, match="requires protocol tcp"):
            exp.create_target(
                local_port=25565,
                server_port=25565,
                target_id="t-2",
                service_type=ServiceType.JAVA,
                protocol=TargetProtocol.UDP,
            )
        with pytest.raises(InvalidValueError, match="requires protocol udp"):
            exp.create_target(
                local_port=19132,
                server_port=25565,
                target_id="t-3",
                service_type=ServiceType.BEDROCK,
                protocol=TargetProtocol.TCP,
                registered_port=19132,
            )

        # Changing server's game port invalidates stale exposure target on enable.
        await seed_server("srv-pchg", "PortChange", tmp_path / "pc", port=25565, status="running")
        bus = EventBus()
        await CreateExposureTargetHandler(bus).handle(
            CreateExposureTargetCommand(server_id="srv-pchg")
        )
        async with UnitOfWork() as uow:
            srv_repo = SQLServerRepository(uow.session)
            srv = await srv_repo.get(ServerId("srv-pchg"))
            assert srv is not None
            srv.update_properties(port=PortNumber(25566))
            await srv_repo.save(srv)
            await uow.commit()

        with pytest.raises(InvalidValueError, match="must equal the server's game port"):
            await SetServerExposureHandler(bus).handle(
                SetServerExposureCommand(
                    server_id="srv-pchg", method="port_forward", desired_state="ENABLED"
                )
            )

    async def test_reconcile_recovers_missing_mapping_and_restart(self, tmp_path: Path) -> None:
        await seed_server("srv-rec", "RecSrv", tmp_path / "rec", port=25565, status="running")
        await _seed_port_forward_exposure("srv-rec")
        bus = EventBus()

        # Initial router failure -> ERROR.
        err = UPnPResult(success=False, error_code="UPNP_UNSUPPORTED", error_message="Rebooted")
        with patch(
            "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
            AsyncMock(return_value=err),
        ):
            await EnableServerExposureHandler(bus).handle(
                EnableServerExposureCommand(server_id="srv-rec")
            )

        # Fresh ReconcileExposureHandler (simulating restart) restores ACTIVE mapping.
        ok = UPnPResult(
            success=True, external_ip="198.51.100.4", external_port=25565, internal_port=25565
        )
        with patch(
            "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
            AsyncMock(return_value=ok),
        ) as mock_attempt:
            res = await ReconcileExposureHandler(EventBus()).handle(ReconcileExposureCommand())
            assert res.success is True
            assert mock_attempt.called

        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-rec")
            assert exp is not None
            assert exp.aggregate_status == ExposureStatus.ACTIVE
            assert exp.targets[0].public_address == "198.51.100.4:25565"

    @pytest.mark.parametrize("cleanup_action", ["disable", "stop_all", "remove", "method_switch"])
    async def test_cleanup_paths_delete_upnp_mapping(
        self, tmp_path: Path, cleanup_action: str
    ) -> None:
        sid = f"srv-clean-{cleanup_action}"
        await seed_server(sid, "CleanSrv", tmp_path / sid, port=25565, status="running")
        await _seed_port_forward_exposure(sid)
        bus = EventBus()

        ok = UPnPResult(
            success=True, external_ip="198.51.100.4", external_port=25565, internal_port=25565
        )
        with patch(
            "app.modules.exposure.application.commands.AsyncUPnPService.attempt_mapping",
            AsyncMock(return_value=ok),
        ):
            await EnableServerExposureHandler(bus).handle(
                EnableServerExposureCommand(server_id=sid)
            )

        fake_proc = AsyncMock()
        fake_proc.pid = 99999
        fake_proc.returncode = None
        fake_proc.wait = AsyncMock(return_value=0)
        fake_proc.terminate = MagicMock()
        fake_proc.kill = MagicMock()
        fake_proc.stdout = AsyncMock(readline=AsyncMock(return_value=b""))
        fake_proc.stderr = AsyncMock(readline=AsyncMock(return_value=b""))

        with (
            patch(
                "app.modules.exposure.application.commands.AsyncUPnPService.delete_mapping",
                AsyncMock(return_value=True),
            ) as mock_delete,
            patch("asyncio.create_subprocess_exec", return_value=fake_proc),
        ):
            if cleanup_action == "disable":
                res = await DisableServerExposureHandler(bus).handle(
                    DisableServerExposureCommand(server_id=sid)
                )
                assert res.data["aggregate_status"] == "DISABLED"
            elif cleanup_action == "stop_all":
                res = await StopAllExposuresHandler(bus).handle(StopAllExposuresCommand())
                assert res.data["disabled_count"] >= 1
            elif cleanup_action == "remove":
                res = await RemoveServerExposureHandler(bus).handle(
                    RemoveServerExposureCommand(server_id=sid)
                )
                assert res.data["removed"] is True
            elif cleanup_action == "method_switch":
                res = await SetServerExposureHandler(bus).handle(
                    SetServerExposureCommand(
                        server_id=sid, method="playit", desired_state="ENABLED"
                    )
                )
                assert res.data["method"] == "playit"

            mock_delete.assert_awaited_once()
            assert mock_delete.await_args[0][0] == 25565
