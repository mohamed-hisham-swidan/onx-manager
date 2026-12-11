"""Server deletion playit tunnel teardown timeout and continuation tests."""

from __future__ import annotations

from app.core.persistence.unit_of_work import UnitOfWork
from app.modules.exposure.application.commands import _panel_encryption
from app.modules.exposure.domain.aggregate import ServerExposure, ServerExposureTarget
from app.modules.exposure.domain.value_objects import (
    DesiredState,
    ExposureMethod,
    ExposureStatus,
    ServiceType,
    TargetProtocol,
)
from app.modules.exposure.infrastructure.playit_api import PlayitRundataDto, PlayitTunnelDto
from app.modules.exposure.infrastructure.repository import (
    SQLHostAgentRepository,
    SQLServerExposureRepository,
)
from app.modules.server.application.commands.delete_server import (
    PLAYIT_TEARDOWN_TIMEOUT_SECONDS,
    _teardown_server_exposures,
)
from tests.helpers import seed_server


async def _seed_claimed_agent() -> None:
    ciphertext = _panel_encryption().encrypt(b"valid-agent-secret")
    async with UnitOfWork() as uow:
        repo = SQLHostAgentRepository(uow.session)
        agent = await repo.get()
        agent.store_secret(ciphertext)
        await repo.save(agent)
        await uow.commit()


async def test_teardown_timeout_exceeds_http_client_total() -> None:
    # The shared HTTP client total timeout is 30s; teardown must not cancel
    # a still-valid delete request before that budget elapses.
    assert PLAYIT_TEARDOWN_TIMEOUT_SECONDS >= 30.0


async def test_teardown_continues_past_failed_tunnel_delete(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    await _seed_claimed_agent()
    await seed_server(
        "srv-teardown", "Teardown", tmp_path / "srv-teardown", port=25565, status="running"
    )

    async with UnitOfWork() as uow:
        exposure = ServerExposure(
            server_id="srv-teardown",
            method=ExposureMethod.PLAYIT,
            id="exp-teardown",
            desired_state=DesiredState.ENABLED,
            aggregate_status=ExposureStatus.ACTIVE,
            targets=[
                ServerExposureTarget(
                    id="target-one",
                    exposure_id="exp-teardown",
                    local_port=25565,
                    status=ExposureStatus.ACTIVE,
                    playit_tunnel_id="tun-one",
                ),
                ServerExposureTarget(
                    id="target-two",
                    exposure_id="exp-teardown",
                    local_port=25566,
                    protocol=TargetProtocol.UDP,
                    service_type=ServiceType.BEDROCK,
                    status=ExposureStatus.ACTIVE,
                    playit_tunnel_id="tun-two",
                ),
            ],
        )
        await SQLServerExposureRepository(uow.session).save(exposure)
        await uow.commit()

    deleted: list[str] = []

    class _FakePlayitApiClient:
        def __init__(self) -> None:
            self.tunnels = [
                PlayitTunnelDto(
                    id="tun-one",
                    name="onx-route-target-one",
                    display_address="one.at.ply.gg",
                    port_type="tcp",
                    local_ip="127.0.0.1",
                    local_port=25565,
                ),
                PlayitTunnelDto(
                    id="tun-two",
                    name="onx-route-target-two",
                    display_address="two.at.ply.gg",
                    port_type="udp",
                    local_ip="127.0.0.1",
                    local_port=25566,
                ),
            ]

        async def get_rundata(self, _secret: str) -> PlayitRundataDto:
            return PlayitRundataDto("a", "s", "r", list(self.tunnels))

        async def delete_tunnel(self, _secret: str, tunnel_id: str) -> bool:
            deleted.append(tunnel_id)
            if tunnel_id == "tun-one":
                raise TimeoutError("slow playit API")
            self.tunnels = [t for t in self.tunnels if t.id != tunnel_id]
            return True

    monkeypatch.setattr(
        "app.modules.exposure.infrastructure.playit_api.PlayitApiClient",
        lambda *_args, **_kwargs: _FakePlayitApiClient(),
    )

    await _teardown_server_exposures("srv-teardown")

    # The first tunnel failing must not abort teardown of the remaining one;
    # anything left behind is swept by orphan reconciliation afterwards.
    assert deleted == ["tun-one", "tun-two"]


async def test_teardown_removes_tunnels_within_bounded_timeout(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    await _seed_claimed_agent()
    await seed_server(
        "srv-teardown-2", "Teardown2", tmp_path / "srv-teardown-2", port=25567, status="running"
    )

    async with UnitOfWork() as uow:
        exposure = ServerExposure(
            server_id="srv-teardown-2",
            method=ExposureMethod.PLAYIT,
            id="exp-teardown-2",
            desired_state=DesiredState.ENABLED,
            aggregate_status=ExposureStatus.ACTIVE,
            targets=[
                ServerExposureTarget(
                    id="target-ok",
                    exposure_id="exp-teardown-2",
                    local_port=25567,
                    status=ExposureStatus.ACTIVE,
                    playit_tunnel_id="tun-ok",
                )
            ],
        )
        await SQLServerExposureRepository(uow.session).save(exposure)
        await uow.commit()

    deleted: list[str] = []

    class _FakePlayitApiClient:
        def __init__(self) -> None:
            self.tunnels = [
                PlayitTunnelDto(
                    id="tun-ok",
                    name="onx-route-target-ok",
                    display_address="ok.at.ply.gg",
                    port_type="tcp",
                    local_ip="127.0.0.1",
                    local_port=25567,
                )
            ]

        async def get_rundata(self, _secret: str) -> PlayitRundataDto:
            return PlayitRundataDto("a", "s", "r", list(self.tunnels))

        async def delete_tunnel(self, _secret: str, tunnel_id: str) -> bool:
            deleted.append(tunnel_id)
            self.tunnels = [t for t in self.tunnels if t.id != tunnel_id]
            return True

    monkeypatch.setattr(
        "app.modules.exposure.infrastructure.playit_api.PlayitApiClient",
        lambda *_args, **_kwargs: _FakePlayitApiClient(),
    )

    await _teardown_server_exposures("srv-teardown-2")
    assert deleted == ["tun-ok"]
