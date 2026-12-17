"""Hermetic regression tests for playit.gg reconciliation, port parsing, and DNS probing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import dns.resolver
import pytest

from app.api.v1.routers.exposure import get_server_exposure
from app.core.event_bus import EventBus
from app.core.identity import IDENTITY
from app.core.persistence.unit_of_work import UnitOfWork
from app.modules.exposure.application.commands import (
    ReconcileExposureCommand,
    ReconcileExposureHandler,
    _panel_encryption,
    _reconcile_playit_tunnels,
    reconcile_orphan_playit_tunnels,
)
from app.modules.exposure.domain.aggregate import (
    HostPlayitAgent,
    ServerExposure,
    ServerExposureTarget,
)
from app.modules.exposure.domain.value_objects import (
    AgentProcessStatus,
    DesiredState,
    ExposureMethod,
    ExposureStatus,
)
from app.modules.exposure.infrastructure.playit_api import (
    PlayitApiClient,
    PlayitRundataDto,
    PlayitTunnelDto,
)
from app.modules.exposure.infrastructure.repository import (
    SQLHostAgentRepository,
    SQLServerExposureRepository,
)
from tests.helpers import seed_server


async def _seed_claimed_host_agent(secret: str = "valid-agent-secret") -> None:
    ciphertext = _panel_encryption().encrypt(secret.encode("utf-8"))
    async with UnitOfWork() as uow:
        repo = SQLHostAgentRepository(uow.session)
        agent = HostPlayitAgent(id="default")
        agent.store_secret(ciphertext)
        agent.set_process_status(AgentProcessStatus.RUNNING)
        agent.set_desired_agent_running(True)
        await repo.save(agent)
        await uow.commit()


class TestPlayitReconcileAndDns:
    async def test_stale_rundata_snapshot_cannot_overwrite_newer_target(
        self, tmp_path: Path
    ) -> None:
        await _seed_claimed_host_agent()
        await seed_server("srv-race", "Race", tmp_path / "race", port=25565, status="running")
        target_id = "tgt-race-1"
        owner_name = f"{IDENTITY.temp_prefix_new}route-{target_id}"

        async with UnitOfWork() as uow:
            await SQLServerExposureRepository(uow.session).save(
                ServerExposure(
                    id="exp-race",
                    server_id="srv-race",
                    method=ExposureMethod.PLAYIT,
                    desired_state=DesiredState.ENABLED,
                    aggregate_status=ExposureStatus.STARTING,
                    targets=[
                        ServerExposureTarget(
                            id=target_id,
                            exposure_id="exp-race",
                            local_port=25565,
                            status=ExposureStatus.STARTING,
                        )
                    ],
                )
            )
            await uow.commit()

        async def _slow_stale_rundata(_secret: str) -> PlayitRundataDto:
            # While the snapshot is in flight, a newer write updates the target
            # with a newly created tunnel ID and address.
            async with UnitOfWork() as uow:
                repo = SQLServerExposureRepository(uow.session)
                exp = await repo.get("srv-race")
                assert exp is not None
                exp.targets[0].playit_tunnel_id = "tun-new-live"
                exp.targets[0].mark_active("fresh-live.tun.ply.gg:16897")
                exp.set_aggregate_status(ExposureStatus.ACTIVE)
                await repo.save(exp)
                await uow.commit()

            return PlayitRundataDto(
                agent_id="agent-1",
                agent_type="self-managed",
                account_status="ready",
                tunnels=[
                    PlayitTunnelDto(
                        id="tun-old-deleted",
                        name=owner_name,
                        display_address="stale-deleted.tun.ply.gg:12000",
                        port_type="tcp",
                        local_ip="127.0.0.1",
                        local_port=25565,
                        agent_id="agent-1",
                    )
                ],
            )

        with (
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(side_effect=_slow_stale_rundata),
            ),
            patch(
                "app.modules.exposure.application.commands.reconcile_orphan_playit_tunnels",
                AsyncMock(return_value={}),
            ),
        ):
            await _reconcile_playit_tunnels()

        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-race")
            assert exp is not None
            assert exp.targets[0].playit_tunnel_id == "tun-new-live"
            assert exp.targets[0].public_address == "fresh-live.tun.ply.gg:16897"
            assert exp.targets[0].status == ExposureStatus.ACTIVE

    async def test_active_target_drift_heals_and_missing_tunnel_leaves_active(
        self, tmp_path: Path
    ) -> None:
        await _seed_claimed_host_agent()
        await seed_server("srv-heal", "Heal", tmp_path / "heal", port=25600, status="running")
        target_id = "tgt-heal-1"
        owner_name = f"{IDENTITY.temp_prefix_new}route-{target_id}"

        async with UnitOfWork() as uow:
            await SQLServerExposureRepository(uow.session).save(
                ServerExposure(
                    id="exp-heal",
                    server_id="srv-heal",
                    method=ExposureMethod.PLAYIT,
                    desired_state=DesiredState.ENABLED,
                    aggregate_status=ExposureStatus.ACTIVE,
                    targets=[
                        ServerExposureTarget(
                            id=target_id,
                            exposure_id="exp-heal",
                            local_port=25600,
                            public_address="dead-old.tun.ply.gg",
                            playit_tunnel_id="tun-dead-old",
                            status=ExposureStatus.ACTIVE,
                        )
                    ],
                )
            )
            await uow.commit()

        # Case 1: stored ACTIVE tunnel ID disappeared, but a live replacement exists.
        live_rundata = PlayitRundataDto(
            agent_id="agent-1",
            agent_type="self-managed",
            account_status="ready",
            tunnels=[
                PlayitTunnelDto(
                    id="tun-live-replacement",
                    name=owner_name,
                    display_address="live-new.tun.ply.gg:16897",
                    port_type="tcp",
                    local_ip="127.0.0.1",
                    local_port=25600,
                    agent_id="agent-1",
                    created_at="2026-12-15T18:49:39Z",
                )
            ],
        )
        with (
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(return_value=live_rundata),
            ),
            patch(
                "app.modules.exposure.application.commands.reconcile_orphan_playit_tunnels",
                AsyncMock(return_value={}),
            ),
        ):
            await _reconcile_playit_tunnels()

        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-heal")
            assert exp is not None
            assert exp.aggregate_status == ExposureStatus.ACTIVE
            assert exp.targets[0].playit_tunnel_id == "tun-live-replacement"
            assert exp.targets[0].public_address == "live-new.tun.ply.gg:16897"

        # Case 2: remote tunnel disappears completely -> target must leave false ACTIVE.
        empty_rundata = PlayitRundataDto(
            agent_id="agent-1",
            agent_type="self-managed",
            account_status="ready",
            tunnels=[],
        )
        with (
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(return_value=empty_rundata),
            ),
            patch(
                "app.modules.exposure.application.commands.reconcile_orphan_playit_tunnels",
                AsyncMock(return_value={}),
            ),
        ):
            await _reconcile_playit_tunnels()

        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-heal")
            assert exp is not None
            assert exp.aggregate_status == ExposureStatus.ERROR
            assert exp.targets[0].status == ExposureStatus.ERROR
            assert exp.targets[0].error_code == "PLAYIT_TUNNEL_MISSING"
            assert exp.targets[0].playit_tunnel_id is None
            assert exp.targets[0].public_address is None

    async def test_orphan_sweep_deletes_duplicate_tunnel_sharing_live_route_name(
        self, tmp_path: Path
    ) -> None:
        await seed_server("srv-dup", "Dup", tmp_path / "dup", port=25600, status="running")
        target_id = "tgt-dup-1"
        owner_name = f"{IDENTITY.temp_prefix_new}route-{target_id}"

        async with UnitOfWork() as uow:
            await SQLServerExposureRepository(uow.session).save(
                ServerExposure(
                    id="exp-dup",
                    server_id="srv-dup",
                    method=ExposureMethod.PLAYIT,
                    desired_state=DesiredState.ENABLED,
                    aggregate_status=ExposureStatus.ACTIVE,
                    targets=[
                        ServerExposureTarget(
                            id=target_id,
                            exposure_id="exp-dup",
                            local_port=25600,
                            public_address="tracked.tun.ply.gg:16897",
                            playit_tunnel_id="tun-tracked",
                            status=ExposureStatus.ACTIVE,
                        )
                    ],
                )
            )
            await uow.commit()

        class _DuplicateClient:
            def __init__(self) -> None:
                self.deleted: list[str] = []

            async def get_rundata(self, _secret: str) -> PlayitRundataDto:
                return PlayitRundataDto(
                    agent_id="agent-1",
                    agent_type="self-managed",
                    account_status="ready",
                    tunnels=[
                        PlayitTunnelDto(
                            id="tun-tracked",
                            name=owner_name,
                            display_address="tracked.tun.ply.gg:16897",
                            port_type="tcp",
                            local_ip="127.0.0.1",
                            local_port=25600,
                            agent_id="agent-1",
                        ),
                        PlayitTunnelDto(
                            id="tun-duplicate-untracked",
                            name=owner_name,
                            display_address="ghost.tun.ply.gg:16898",
                            port_type="tcp",
                            local_ip="127.0.0.1",
                            local_port=25600,
                            agent_id="agent-1",
                        ),
                    ],
                )

            async def delete_tunnel(self, _secret: str, tunnel_id: str) -> bool:
                self.deleted.append(tunnel_id)
                return True

        client = _DuplicateClient()
        counts = await reconcile_orphan_playit_tunnels(
            secret_hex="valid-agent-secret",
            api_client=client,  # type: ignore[arg-type]
        )

        assert client.deleted == ["tun-duplicate-untracked"]
        assert counts["remote_tunnels_deleted"] == 1

    async def test_manual_reconcile_handler_heals_drifted_active_playit_target(
        self, tmp_path: Path
    ) -> None:
        await _seed_claimed_host_agent()
        await seed_server("srv-rec", "Rec", tmp_path / "rec", port=25565, status="running")
        target_id = "tgt-rec-1"
        owner_name = f"{IDENTITY.temp_prefix_new}route-{target_id}"

        async with UnitOfWork() as uow:
            await SQLServerExposureRepository(uow.session).save(
                ServerExposure(
                    id="exp-rec",
                    server_id="srv-rec",
                    method=ExposureMethod.PLAYIT,
                    desired_state=DesiredState.ENABLED,
                    aggregate_status=ExposureStatus.ACTIVE,
                    targets=[
                        ServerExposureTarget(
                            id=target_id,
                            exposure_id="exp-rec",
                            local_port=25565,
                            public_address="old-dead.tun.ply.gg",
                            playit_tunnel_id="tun-old-dead",
                            status=ExposureStatus.ACTIVE,
                        )
                    ],
                )
            )
            await uow.commit()

        fresh_rundata = PlayitRundataDto(
            agent_id="agent-1",
            agent_type="self-managed",
            account_status="ready",
            tunnels=[
                PlayitTunnelDto(
                    id="tun-live-healed",
                    name=owner_name,
                    display_address="healed.tun.ply.gg:17001",
                    port_type="tcp",
                    local_ip="127.0.0.1",
                    local_port=25565,
                    agent_id="agent-1",
                )
            ],
        )

        fake_sup = MagicMock()
        fake_sup.is_running = True
        with (
            patch(
                "app.modules.exposure.application.commands.get_playit_supervisor",
                return_value=fake_sup,
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(return_value=fresh_rundata),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.delete_tunnel",
                AsyncMock(return_value=True),
            ),
        ):
            res = await ReconcileExposureHandler(EventBus()).handle(
                ReconcileExposureCommand(scope="server")
            )
            assert res.success is True

        async with UnitOfWork() as uow:
            exp = await SQLServerExposureRepository(uow.session).get("srv-rec")
            assert exp is not None
            assert exp.aggregate_status == ExposureStatus.ACTIVE
            assert exp.targets[0].playit_tunnel_id == "tun-live-healed"
            assert exp.targets[0].public_address == "healed.tun.ply.gg:17001"

    def test_parse_tunnel_extracts_rundata_port_dict_without_touching_local_port(self) -> None:
        client = PlayitApiClient()
        dto = client._parse_tunnel(
            {
                "id": "tun-port-dict",
                "name": "onx-route-abc",
                "tunnel_type": "minecraft-java",
                "proto": "tcp",
                "port": {"from": 16897, "to": 16898},
                "assigned_domain": "example.tun.ply.gg",
                "local_ip": "127.0.0.1",
                "local_port": 25600,
            }
        )
        assert dto.display_address == "example.tun.ply.gg:16897"
        assert dto.local_port == 25600

    async def test_create_tunnel_polls_pending_until_allocated(self) -> None:
        client = PlayitApiClient()
        rundata_responses = [
            # Initial get_rundata before /tunnels/create
            PlayitRundataDto("agent-1", "self-managed", "ready", []),
            # Immediate get_rundata after /tunnels/create: still pending
            PlayitRundataDto(
                "agent-1",
                "self-managed",
                "ready",
                tunnels=[],
                pending=[
                    PlayitTunnelDto(
                        id="tun-poll-1",
                        name="onx-route-poll",
                        display_address="",
                        port_type="tcp",
                        local_ip="127.0.0.1",
                        local_port=25565,
                        is_pending=True,
                    )
                ],
            ),
            # Second poll: allocated with display_address
            PlayitRundataDto(
                "agent-1",
                "self-managed",
                "ready",
                tunnels=[
                    PlayitTunnelDto(
                        id="tun-poll-1",
                        name="onx-route-poll",
                        display_address="allocated.tun.ply.gg:16897",
                        port_type="tcp",
                        local_ip="127.0.0.1",
                        local_port=25565,
                        is_pending=False,
                    )
                ],
            ),
        ]

        with (
            patch(
                "app.modules.exposure.infrastructure.playit_api._CREATE_ALLOC_POLL_DELAYS",
                (0.0, 0.0, 0.0),
            ),
            patch.object(client, "get_rundata", AsyncMock(side_effect=rundata_responses)),
            patch.object(
                client,
                "_request",
                AsyncMock(return_value={"status": "success", "data": {"id": "tun-poll-1"}}),
            ),
        ):
            created = await client.create_tunnel(
                secret="valid-agent-secret",
                name="onx-route-poll",
                local_ip="127.0.0.1",
                local_port=25565,
                port_type="tcp",
                tunnel_type="minecraft-java",
            )

        assert created.id == "tun-poll-1"
        assert created.is_pending is False
        assert created.display_address == "allocated.tun.ply.gg:16897"

    @pytest.mark.parametrize(
        ("age_seconds", "expected_state", "expected_reason", "expect_reconcile"),
        [
            (30, "tunnel_starting", "dns_pending", False),
            (300, "unreachable", "dns_not_found", True),
        ],
    )
    async def test_playit_dns_probe_bounds_waiting_window_and_triggers_reconcile(
        self,
        age_seconds: int,
        expected_state: str,
        expected_reason: str,
        expect_reconcile: bool,
    ) -> None:
        updated_at = (datetime.now(UTC) - timedelta(seconds=age_seconds)).isoformat()
        fake_query_result = {
            "server_id": "srv-dns",
            "branch_name": "main",
            "branch_runtime_status": "running",
            "allocated_game_port": 25565,
            "allocated_port_set": None,
            "method": "playit",
            "desired_state": "ENABLED",
            "aggregate_status": "ACTIVE",
            "pending_start": False,
            "last_error": None,
            "error_code": None,
            "error_message": None,
            "cloudflare_tunnel_id": None,
            "has_cloudflare_credentials": False,
            "cloudflare_mode": None,
            "subdomain_prefix": None,
            "base_domain": None,
            "srv_record_enabled": False,
            "srv_record_hint": None,
            "ephemeral": False,
            "upnp_status": None,
            "detected_wan_ip": None,
            "targets": [
                {
                    "id": "tgt-dns-1",
                    "exposure_id": "exp-dns-1",
                    "protocol": "tcp",
                    "service_type": "java",
                    "local_port": 25565,
                    "public_address": "missing-record.tun.ply.gg",
                    "status": "ACTIVE",
                    "error_code": None,
                    "error_message": None,
                    "updated_at": updated_at,
                }
            ],
            "game_security_warnings": [],
            "network_observation": None,
        }

        query_bus = MagicMock()
        query_bus.ask = AsyncMock(return_value=fake_query_result)
        fake_sup = MagicMock()
        fake_sup.is_running = True
        fake_sup.schedule_reconcile = MagicMock()

        with (
            patch(
                "app.api.v1.routers.exposure.dns.asyncresolver.resolve",
                AsyncMock(side_effect=dns.resolver.NoAnswer()),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_agent.get_playit_supervisor",
                return_value=fake_sup,
            ),
        ):
            response = await get_server_exposure(
                server_id="srv-dns",
                branch="main",
                probe=True,
                query_bus=query_bus,
                _current_user={"user_id": "owner-1"},
            )

        assert response.reachability is not None
        assert response.reachability.state == expected_state
        assert response.reachability.probe_reason == expected_reason
        if expect_reconcile:
            assert response.reachability.reachable is False
            fake_sup.schedule_reconcile.assert_called_once()
        else:
            fake_sup.schedule_reconcile.assert_not_called()
