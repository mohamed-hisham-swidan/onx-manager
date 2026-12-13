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
        # Hermetic: never call the real api.ipify.org lookup from tests.
        # Tests that exercise WAN/public mismatch monkeypatch it explicitly.
        patch.object(
            AsyncUPnPService, "_public_ipv4", new=AsyncMock(return_value=None)
        ),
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
        # Missing gateway/IGD: discovery returns None.
        service = AsyncUPnPService(timeout=1)
        with patch.object(service, "_discover_igd", return_value=None):
            result = await service.attempt_mapping(internal_port=8000, requested_external_port=8000)
            assert result.success is False
            assert result.error_code == "UPNP_UNSUPPORTED"
            assert "UPnP is unavailable or disabled" in (result.error_message or "")
            assert "forward TCP 8000 manually" in (result.error_message or "")
            assert "Enable UPnP" in (result.fix_hint or "")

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
            "224.0.0.1",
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
            assert "CGNAT detected" in (result.error_message or "")
            assert wan_ip in (result.error_message or "")
            assert "playit.gg" in (result.fix_hint or "")
            mock_upnp.add_port_mapping.assert_not_awaited()

    @pytest.mark.parametrize(
        "wan_ip",
        [
            "2001:4860:4860::8888",
            "not-an-ip",
            "",
            "   ",
        ],
    )
    async def test_attempt_mapping_rejects_unparseable_wan_without_mapping(
        self, wan_ip: str
    ) -> None:
        service = AsyncUPnPService(timeout=1)
        mock_upnp = MagicMock()
        mock_upnp.get_external_ip = AsyncMock(return_value=wan_ip)
        mock_upnp.add_port_mapping = AsyncMock(return_value=None)

        with patch.object(service, "_discover_igd", return_value=mock_upnp):
            result = await service.attempt_mapping(internal_port=8000, requested_external_port=8000)
            assert result.success is False
            assert result.error_code == "UPNP_UNSUPPORTED"
            assert result.external_ip is None
            assert (
                result.error_message
                == "Unable to read a valid WAN IPv4 address from your router."
            )
            mock_upnp.add_port_mapping.assert_not_awaited()

    @pytest.mark.parametrize("private_ip", ["192.168.1.1", "100.64.0.1", "10.0.0.1"])
    async def test_native_gateway_reports_private_wan_without_mapping(
        self, private_ip: str
    ) -> None:
        from app.modules.exposure.infrastructure.upnp import _Gateway

        service = AsyncUPnPService(timeout=1)
        native = MagicMock(lanaddr="192.168.1.22")
        native.externalipaddress.return_value = private_ip
        mock_upnp = _Gateway(native)

        with patch.object(service, "_discover_igd", return_value=mock_upnp):
            result = await service.attempt_mapping(internal_port=8000, requested_external_port=8000)
            assert result.success is False
            assert result.error_code == "CGNAT_DETECTED"
            assert result.external_ip == private_ip
            assert private_ip in (result.error_message or "")
            native.addportmapping.assert_not_called()

    async def test_native_igd_map_and_delete_only_owned_mapping(self) -> None:
        service = AsyncUPnPService(timeout=1)
        native = MagicMock(lanaddr="192.168.1.22")
        native.discover.return_value = 1
        native.externalipaddress.return_value = "93.184.216.34"
        with patch("miniupnpc.UPnP", return_value=native):
            result = await service.attempt_mapping(25565, 25566, description="ONX-test")
            assert result.success and result.external_port == 25566
            native.selectigd.assert_called_once()
            native.addportmapping.assert_called_once_with(
                25566, "TCP", "192.168.1.22", 25565, "ONX-test", ""
            )
            native.getspecificportmapping.return_value = ("192.168.1.22", 25565, "other", True, 0)
            assert (
                await service.delete_mapping(25566, owner="ONX-test", internal_port=25565) is False
            )
            native.deleteportmapping.assert_not_called()
            native.getspecificportmapping.return_value = (
                "192.168.1.22", 25565, "ONX-test", True, 0
            )
            assert await service.delete_mapping(25566, owner="ONX-test", internal_port=25565)
            native.deleteportmapping.assert_called_once_with(25566, "TCP")

    @pytest.mark.parametrize("deleted", [0, None, ""], ids=["zero", "none", "empty"])
    async def test_gateway_delete_port_mapping_rejects_unconfirmed_removal(
        self, deleted: object
    ) -> None:
        from app.modules.exposure.infrastructure.upnp import _Gateway

        calls: list[tuple[int, str]] = []

        def _delete(external_port: int, protocol: str) -> object:
            calls.append((external_port, protocol))
            return deleted

        native = SimpleNamespace(lanaddr="192.168.1.22", deleteportmapping=_delete)
        gateway = _Gateway(native)  # type: ignore[arg-type]

        with pytest.raises(RuntimeError, match="Router did not confirm mapping removal"):
            await gateway.delete_port_mapping(25566, "TCP")
        assert calls == [(25566, "TCP")]

    @pytest.mark.parametrize("deleted", [1, True], ids=["one", "true"])
    async def test_gateway_delete_port_mapping_accepts_confirmed_removal(
        self, deleted: object
    ) -> None:
        from app.modules.exposure.infrastructure.upnp import _Gateway

        native = SimpleNamespace(
            lanaddr="192.168.1.22",
            deleteportmapping=lambda _port, _proto: deleted,
        )
        gateway = _Gateway(native)  # type: ignore[arg-type]

        await gateway.delete_port_mapping(25566, "TCP")

    async def test_delete_mapping_returns_false_when_router_does_not_confirm(self) -> None:
        from app.modules.exposure.infrastructure.upnp import _Gateway

        service = AsyncUPnPService(timeout=1)
        native = MagicMock(lanaddr="192.168.1.22")
        native.getspecificportmapping.return_value = ("192.168.1.22", 25565, "ONX-test", True, 0)
        native.deleteportmapping.return_value = 0
        with patch.object(service, "_discover_igd", return_value=_Gateway(native)):
            assert (
                await service.delete_mapping(25566, owner="ONX-test", internal_port=25565)
                is False
            )
        native.deleteportmapping.assert_called_once_with(25566, "TCP")


    async def test_attempt_mapping_generic_external_ip_error_is_unsupported(self) -> None:
        service = AsyncUPnPService(timeout=1)
        mock_upnp = MagicMock()
        mock_upnp.get_external_ip = AsyncMock(side_effect=RuntimeError("router exploded"))
        mock_upnp.add_port_mapping = AsyncMock(return_value=None)

        with patch.object(service, "_discover_igd", return_value=mock_upnp):
            result = await service.attempt_mapping(internal_port=8000, requested_external_port=8000)
            assert result.success is False
            assert result.error_code == "UPNP_UNSUPPORTED"
            assert (
                result.error_message
                == "Unable to read a valid WAN IPv4 address from your router."
            )
            mock_upnp.add_port_mapping.assert_not_awaited()

    async def test_attempt_mapping_wan_mismatch_with_observed_public_ip_is_cgnat(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Router WAN is globally routable, but the independently observed
        # public IPv4 disagrees (upstream NAT/VPN) -> CGNAT_DETECTED.
        async def _observed() -> str:
            return "8.8.8.8"

        monkeypatch.setattr(
            AsyncUPnPService, "_public_ipv4", staticmethod(_observed)
        )
        service = AsyncUPnPService(timeout=1)
        mock_upnp = MagicMock()
        mock_upnp.get_external_ip = AsyncMock(return_value="93.184.216.34")
        mock_upnp.lan_address = "192.168.1.100"
        mock_upnp.add_port_mapping = AsyncMock(return_value=None)

        with patch.object(service, "_discover_igd", return_value=mock_upnp):
            result = await service.attempt_mapping(internal_port=8000, requested_external_port=8000)
            assert result.success is False
            assert result.error_code == "CGNAT_DETECTED"
            assert result.external_ip == "93.184.216.34"
            assert "93.184.216.34" in (result.error_message or "")
            mock_upnp.add_port_mapping.assert_not_awaited()

    async def test_attempt_mapping_wan_match_with_observed_public_ip_succeeds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _observed() -> str:
            return "93.184.216.34"

        monkeypatch.setattr(
            AsyncUPnPService, "_public_ipv4", staticmethod(_observed)
        )
        service = AsyncUPnPService(timeout=1)
        mock_upnp = MagicMock()
        mock_upnp.get_external_ip = AsyncMock(return_value="93.184.216.34")
        mock_upnp.lan_address = "192.168.1.100"
        mock_upnp.add_port_mapping = AsyncMock(return_value=None)

        with patch.object(service, "_discover_igd", return_value=mock_upnp):
            result = await service.attempt_mapping(internal_port=8000, requested_external_port=8000)
            assert result.success is True
            assert result.external_ip == "93.184.216.34"
            assert result.external_port == 8000
            mock_upnp.add_port_mapping.assert_awaited_once()

    async def test_attempt_mapping_refusal_is_port_mapping_refused_without_retry(
        self,
    ) -> None:
        service = AsyncUPnPService(timeout=1)
        mock_upnp = MagicMock()
        mock_upnp.get_external_ip = AsyncMock(return_value="93.184.216.34")
        mock_upnp.lan_address = "192.168.1.100"
        mock_upnp.add_port_mapping = AsyncMock(side_effect=RuntimeError("403 Forbidden"))

        with patch.object(service, "_discover_igd", return_value=mock_upnp):
            result = await service.attempt_mapping(internal_port=8000, requested_external_port=8000)
            assert result.success is False
            assert result.error_code == "PORT_MAPPING_REFUSED"
            assert result.error_message == "Your router refused the TCP 8000 mapping."
            # A refusal is terminal: no alternate-port retry.
            assert mock_upnp.add_port_mapping.await_count == 1

    async def test_attempt_mapping_persistent_conflict_exhausts_alternate_ports(
        self,
    ) -> None:
        service = AsyncUPnPService(timeout=1)
        mock_upnp = MagicMock()
        mock_upnp.get_external_ip = AsyncMock(return_value="93.184.216.34")
        mock_upnp.lan_address = "192.168.1.100"
        mock_upnp.add_port_mapping = AsyncMock(
            side_effect=Exception("ConflictInMappingEntry (718)")
        )

        with patch.object(service, "_discover_igd", return_value=mock_upnp):
            result = await service.attempt_mapping(internal_port=8000, requested_external_port=8000)
            assert result.success is False
            assert result.error_code == "PORT_CONFLICT"
            assert result.external_ip == "93.184.216.34"
            assert "alternate" in (result.error_message or "")
            attempted = [
                call.kwargs["external_port"]
                for call in mock_upnp.add_port_mapping.await_args_list
            ]
            # Requested port plus MAX_ALTERNATE_PORT_ATTEMPTS (3) alternates.
            assert attempted == [8000, 8001, 8002, 8003]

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


class TestDeleteMappingNativeProbe:
    """delete_mapping must prove absence live before reporting detached."""

    def _service_with_native(self, native: object) -> AsyncUPnPService:
        from app.modules.exposure.infrastructure.upnp import _Gateway

        service = AsyncUPnPService(timeout=1)
        # Patch discovery on the instance to return the native-backed gateway.
        service._discover_igd = AsyncMock(return_value=_Gateway(native))  # type: ignore[attr-defined,arg-type]
        return service

    async def test_specific_none_generic_exhausted_live_gateway_returns_true(self) -> None:
        native = MagicMock(lanaddr="192.168.1.22")
        native.getspecificportmapping.return_value = None
        native.getgenericportmapping.side_effect = [
            (8000, "TCP", 8000, "192.168.1.22", "other-app", True, 0),
            None,
        ]
        native.statusinfo.return_value = (True, "Connected", "")
        service = self._service_with_native(native)

        assert await service.delete_mapping(25566, owner="ONX-test", internal_port=25565) is True
        native.deleteportmapping.assert_not_called()
        assert [c.args[0] for c in native.getgenericportmapping.call_args_list] == [0, 1]
        native.statusinfo.assert_called_once_with()

    async def test_specific_none_generic_conflict_fails_closed(self) -> None:
        native = MagicMock(lanaddr="192.168.1.22")
        native.getspecificportmapping.return_value = None
        native.getgenericportmapping.side_effect = [
            (25566, "TCP", 25565, "192.168.1.22", "ONX-test", True, 0),
        ]
        native.statusinfo.return_value = (True, "Connected", "")
        service = self._service_with_native(native)

        assert await service.delete_mapping(25566, owner="ONX-test", internal_port=25565) is False
        native.deleteportmapping.assert_not_called()

    @pytest.mark.parametrize(
        "statusinfo", [(False, "Disconnected", ""), None, ("", "Connected", "")],
        ids=["false", "none", "empty"],
    )
    async def test_specific_none_gateway_liveness_unconfirmed_fails_closed(
        self, statusinfo: object
    ) -> None:
        native = MagicMock(lanaddr="192.168.1.22")
        native.getspecificportmapping.return_value = None
        native.getgenericportmapping.return_value = None
        native.statusinfo.return_value = statusinfo
        service = self._service_with_native(native)

        assert await service.delete_mapping(25566, owner="ONX-test", internal_port=25565) is False
        native.deleteportmapping.assert_not_called()

    @pytest.mark.parametrize(
        "mapping",
        [
            ("192.168.1.22", 25565, "foreign-owner", True, 0),
            ("192.168.1.22", 25599, "ONX-test", True, 0),
            ("192.168.1.99", 25565, "ONX-test", True, 0),
        ],
        ids=["foreign-owner", "internal-mismatch", "lan-mismatch"],
    )
    async def test_foreign_or_conflicting_mapping_fails_closed(self, mapping: tuple) -> None:
        native = MagicMock(lanaddr="192.168.1.22")
        native.getspecificportmapping.return_value = mapping
        service = self._service_with_native(native)

        assert await service.delete_mapping(25566, owner="ONX-test", internal_port=25565) is False
        native.deleteportmapping.assert_not_called()
        native.getgenericportmapping.assert_not_called()

    async def test_transport_failure_fails_closed(self) -> None:
        native = MagicMock(lanaddr="192.168.1.22")
        native.getspecificportmapping.return_value = None
        native.getgenericportmapping.side_effect = RuntimeError("soap transport down")
        service = self._service_with_native(native)

        assert await service.delete_mapping(25566, owner="ONX-test", internal_port=25565) is False
        native.deleteportmapping.assert_not_called()

    async def test_missing_gateway_fails_closed(self) -> None:
        service = AsyncUPnPService(timeout=1)
        service._discover_igd = AsyncMock(return_value=None)  # type: ignore[attr-defined]
        assert await service.delete_mapping(25566, owner="ONX-test", internal_port=25565) is False
