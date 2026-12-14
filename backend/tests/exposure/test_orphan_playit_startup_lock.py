"""Startup orphan playit reconciliation must not self-lock SQLite.

The startup path keeps one long-lived session open across reconciliation
steps. Earlier steps may leave flushed writes pending on that session, which
holds SQLite's write lock; the playit reconciler runs on its own sessions.
These tests pin the contract that the reconciler never holds a DB
transaction across playit API calls and completes cleanly alongside the
still-open startup session once its transaction is released.
"""

from __future__ import annotations

import logging
from pathlib import Path

from sqlalchemy import select, update

from app.core.persistence.db import database
from app.core.persistence.unit_of_work import UnitOfWork
from app.modules.exposure.application.commands import reconcile_orphan_playit_tunnels
from app.modules.exposure.domain.aggregate import ServerExposure, ServerExposureTarget
from app.modules.exposure.domain.value_objects import (
    DesiredState,
    ExposureMethod,
    ExposureStatus,
)
from app.modules.exposure.infrastructure.playit_api import (
    PlayitRundataDto,
    PlayitTunnelDto,
)
from app.modules.exposure.infrastructure.repository import SQLServerExposureRepository
from app.modules.server.infrastructure.models import ServerModel
from tests.helpers import seed_server, simulate_legacy_server_deletion


async def _seed_exposures() -> None:
    await seed_server("deleted-server-orphan-999", "Legacy", None, port=25566)
    async with UnitOfWork() as uow:
        await SQLServerExposureRepository(uow.session).save(
            ServerExposure(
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
        )
        await SQLServerExposureRepository(uow.session).save(
            ServerExposure(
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
        )
        await uow.commit()


class _ProbingApiClient:
    """Fake playit API that probes for a free DB writer mid-network-call."""

    def __init__(self) -> None:
        self.probe_error: str | None = None
        self.deleted_ids: list[str] = []
        self.pool_checked_out: int | None = None

    async def _probe_write(self) -> None:
        try:
            async with database.session_factory() as session:
                await session.execute(
                    update(ServerModel)
                    .where(ServerModel.id == "srv-live")
                    .values(name="Live-probed")
                )
                await session.commit()
        except Exception as exc:  # noqa: BLE001 - recorded for assertion
            self.probe_error = f"{type(exc).__name__}: {exc}"

    async def get_rundata(self, _secret: str) -> PlayitRundataDto:
        # Record how many pooled connections are checked out mid-call: only
        # the caller's startup session may be open while the reconciler is
        # talking to the playit API (its read phase must already be closed).
        self.pool_checked_out = database.engine.pool.checkedout()
        await self._probe_write()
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
            ],
        )

    async def delete_tunnel(self, _secret: str, tunnel_id: str) -> bool:
        self.deleted_ids.append(tunnel_id)
        return True


async def test_orphan_reconciliation_releases_db_before_network(tmp_path: Path, caplog) -> None:
    await seed_server("srv-live", "Live", tmp_path / "live", port=25565, status="running")
    await _seed_exposures()
    simulate_legacy_server_deletion("deleted-server-orphan-999")

    client = _ProbingApiClient()

    # Mirror the fixed startup sequence: the long-lived startup session is
    # still open (with a flushed, uncommitted write from an earlier step),
    # its transaction is released, then the reconciler runs on its own
    # short sessions while the startup session stays open.
    async with database.session_factory() as outer:
        await outer.execute(
            update(ServerModel).where(ServerModel.id == "srv-live").values(name="Live-step")
        )
        await outer.flush()
        await outer.commit()

        with caplog.at_level(logging.WARNING):
            counts = await reconcile_orphan_playit_tunnels(
                secret_hex="valid-agent-secret", api_client=client  # type: ignore[arg-type]
            )

        # The startup session must remain usable afterwards.
        names = (
            await outer.execute(select(ServerModel.name).where(ServerModel.id == "srv-live"))
        ).scalars().all()
        assert names == ["Live-probed"]

    assert "database is locked" not in caplog.text
    assert "Orphan playit reconciliation failed" not in caplog.text
    assert client.probe_error is None
    # The startup session's transaction was released above, so no pooled
    # connection may be checked out while the reconciler is in its network
    # phase: its read session must already be closed.
    assert client.pool_checked_out == 0
    assert counts["exposure_rows_deleted"] == 1
    assert counts["remote_tunnels_deleted"] == 1
    assert counts["deleted_count"] == 1
    assert counts["remote_tunnels_failed"] == 0
    assert counts["failed_count"] == 0
    assert counts["failures"] == []
    assert client.deleted_ids == ["tun-orphan"]

    async with UnitOfWork() as uow:
        repo = SQLServerExposureRepository(uow.session)
        assert await repo.get("deleted-server-orphan-999") is None
        live = await repo.get("srv-live")
        assert live is not None
        assert live.targets[0].playit_tunnel_id == "tun-live"


class _BroadSweepApiClient:
    """Fake playit API serving allocated + pending tunnels for one agent."""

    def __init__(self) -> None:
        self.deleted_ids: list[str] = []

    async def get_rundata(self, _secret: str) -> PlayitRundataDto:
        def _tun(tid: str, name: str, port: int, proto: str = "tcp", agent: str = "agent-1"):
            return PlayitTunnelDto(
                id=tid,
                name=name,
                display_address=f"{tid}.tun.ply.gg",
                port_type=proto,
                local_ip="127.0.0.1",
                local_port=port,
                agent_id=agent,
            )

        return PlayitRundataDto(
            agent_id="agent-1",
            agent_type="self-managed",
            account_status="ready",
            tunnels=[
                _tun("tun-live", "onx-route-live-target-1", 25565),
                _tun("tun-dis", "onx-route-dis-target", 25566),
                _tun("tun-sw", "onx-route-sw-target", 25567),
                _tun("tun-legacy1", "onx-c11a55-java", 25568),
                _tun("tun-mcs-java", "mcs-minecraft-java", 25569),
                _tun("tun-mcs-bedrock", "mcs-minecraft-bedrock", 19132, proto="udp"),
                _tun("tun-custom", "my-custom-tunnel", 25570),
                _tun("tun-other", "onx-route-foreign-target", 25571, agent="other-agent"),
            ],
            pending=[
                PlayitTunnelDto(
                    id="tun-pend1",
                    name="onx-route-gone-target",
                    display_address="",
                    port_type="tcp",
                    local_ip="127.0.0.1",
                    local_port=0,
                    agent_id="agent-1",
                    is_pending=True,
                ),
                PlayitTunnelDto(
                    id="tun-pend2",
                    name="onx-6e0102-java",
                    display_address="",
                    port_type="tcp",
                    local_ip="127.0.0.1",
                    local_port=0,
                    agent_id="agent-1",
                    is_pending=True,
                ),
            ],
        )

    async def delete_tunnel(self, _secret: str, tunnel_id: str) -> bool:
        self.deleted_ids.append(tunnel_id)
        return True


async def test_orphan_sweep_broadened_inventory_and_live_set(tmp_path: Path, caplog) -> None:
    await seed_server("srv-live", "Live", tmp_path / "live", port=25565, status="running")
    await seed_server("srv-disabled", "Off", tmp_path / "off", port=25566, status="stopped")
    await seed_server("srv-switched", "Sw", tmp_path / "sw", port=25567, status="stopped")

    async with UnitOfWork() as uow:
        repo = SQLServerExposureRepository(uow.session)
        await repo.save(
            ServerExposure(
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
        )
        await repo.save(
            ServerExposure(
                server_id="srv-disabled",
                method=ExposureMethod.PLAYIT,
                id="exp-disabled",
                desired_state=DesiredState.DISABLED,
                targets=[
                    ServerExposureTarget(
                        id="dis-target",
                        exposure_id="exp-disabled",
                        local_port=25566,
                        status=ExposureStatus.DISABLED,
                        playit_tunnel_id="tun-dis",
                    )
                ],
            )
        )
        await repo.save(
            ServerExposure(
                server_id="srv-switched",
                method=ExposureMethod.PORT_FORWARD,
                id="exp-switched",
                desired_state=DesiredState.ENABLED,
                targets=[
                    ServerExposureTarget(
                        id="sw-target",
                        exposure_id="exp-switched",
                        local_port=25567,
                        status=ExposureStatus.ACTIVE,
                        playit_tunnel_id="tun-sw",
                    )
                ],
            )
        )
        await uow.commit()

    client = _BroadSweepApiClient()
    with caplog.at_level(logging.WARNING):
        counts = await reconcile_orphan_playit_tunnels(
            secret_hex="valid-agent-secret", api_client=client  # type: ignore[arg-type]
        )

    assert "database is locked" not in caplog.text
    assert counts["remote_tunnels_deleted"] == 7
    assert counts["exposure_rows_deleted"] == 0
    # Disabled-exposure, switched-method, legacy, MCS and pending orphans are
    # swept; the live ENABLED tunnel, the custom tunnel, and the other
    # agent's tunnel are preserved.
    assert client.deleted_ids == [
        "tun-dis",
        "tun-sw",
        "tun-legacy1",
        "tun-mcs-java",
        "tun-mcs-bedrock",
        "tun-pend1",
        "tun-pend2",
    ]


class _LateLiveApiClient:
    """Adds live server+panel tunnels after the phase-1 snapshot, before deletes."""

    def __init__(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path
        self.deleted_ids: list[str] = []

    async def get_rundata(self, _secret: str) -> PlayitRundataDto:
        from app.core.identity import IDENTITY
        from app.modules.exposure.domain.aggregate import PanelExposure
        from app.modules.exposure.domain.value_objects import PanelExposureMethod
        from app.modules.exposure.infrastructure.repository import (
            SQLPanelExposureRepository,
        )

        route_name = f"{IDENTITY.temp_prefix_new}route-late-target"
        panel_name = f"{IDENTITY.temp_prefix_new}panel-default"
        # Between snapshot and deletion: a live server target and an enabled
        # panel tunnel appear. The pre-delete requery must protect both.
        async with UnitOfWork() as uow:
            await SQLServerExposureRepository(uow.session).save(
                ServerExposure(
                    server_id="srv-live",
                    method=ExposureMethod.PLAYIT,
                    id="exp-late",
                    desired_state=DesiredState.ENABLED,
                    targets=[
                        ServerExposureTarget(
                            id="late-target",
                            exposure_id="exp-late",
                            local_port=25565,
                            status=ExposureStatus.ACTIVE,
                            playit_tunnel_id="tun-late",
                        )
                    ],
                )
            )
            await SQLPanelExposureRepository(uow.session).save(
                PanelExposure(
                    id="default",
                    method=PanelExposureMethod.PLAYIT_HTTP,
                    desired_state=DesiredState.ENABLED,
                    status=ExposureStatus.ACTIVE,
                    playit_tunnel_id="tun-late-panel",
                )
            )
            await uow.commit()

        def _tun(tid: str, name: str) -> PlayitTunnelDto:
            return PlayitTunnelDto(
                id=tid,
                name=name,
                display_address=f"{tid}.tun.ply.gg",
                port_type="tcp",
                local_ip="127.0.0.1",
                local_port=25565,
                agent_id="agent-1",
            )

        return PlayitRundataDto(
            agent_id="agent-1",
            agent_type="self-managed",
            account_status="ready",
            tunnels=[
                _tun("tun-late", route_name),
                _tun("tun-late-panel", panel_name),
                _tun("tun-orphan-real", f"{IDENTITY.temp_prefix_new}route-gone-target"),
            ],
        )

    async def delete_tunnel(self, _secret: str, tunnel_id: str) -> bool:
        self.deleted_ids.append(tunnel_id)
        return True


async def test_orphan_requery_skips_tunnels_that_became_live(tmp_path: Path) -> None:
    await seed_server("srv-live", "Live", tmp_path / "live", port=25565, status="running")
    client = _LateLiveApiClient(tmp_path)

    counts = await reconcile_orphan_playit_tunnels(
        secret_hex="valid-agent-secret", api_client=client  # type: ignore[arg-type]
    )

    assert client.deleted_ids == ["tun-orphan-real"]
    assert counts["remote_tunnels_deleted"] == 1
    assert counts["remote_tunnels_failed"] == 0

    async with UnitOfWork() as uow:
        live = await SQLServerExposureRepository(uow.session).get("srv-live")
        assert live is not None
        assert live.targets[0].playit_tunnel_id == "tun-late"
