"""Branch telemetry collection and the branch metrics endpoint."""

from __future__ import annotations

import json
from collections import deque
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api.v1.routers import monitoring as monitoring_router
from app.core.persistence.db import database
from app.modules.monitoring.domain.aggregate import MetricPoint
from app.modules.monitoring.infrastructure import collector as collector_mod
from app.modules.monitoring.infrastructure.collector import (
    ContainerStats,
    MetricsCollector,
    parse_docker_stats_output,
)
from app.modules.versioning.infrastructure.branch_runtime_service import (
    build_branch_container_name,
)
from app.modules.versioning.infrastructure.models import (
    ServerCommitModel,
    ServerRuntimeModel,
)
from app.tasks.definitions import metrics_collector as metrics_task_mod
from tests.helpers import seed_server

SERVER_ID = "srv-branch-metrics"
BRANCH = "dev"
RUNTIME_ID = "rt-branch-1"
STARTED_AT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _runtime(status: str = "starting", started_at: datetime = STARTED_AT) -> SimpleNamespace:
    return SimpleNamespace(
        id=RUNTIME_ID,
        server_id=SERVER_ID,
        branch_name=BRANCH,
        status=status,
        started_at=started_at,
        port_set_json={"game_port": 25600, "rcon_port": 25601},
        export_path=None,
    )


def _stats(cpu_percent: float = 25.0, ram_used_mb: float = 3000.0) -> ContainerStats:
    name = build_branch_container_name(SERVER_ID, BRANCH, RUNTIME_ID)
    stats = ContainerStats(name=name, cpu_percent=cpu_percent, ram_used_mb=ram_used_mb)
    stats.ram_limit_mb = 2048.0  # type: ignore[attr-defined]
    return stats


def _point(cpu_percent: float) -> MetricPoint:
    return MetricPoint(cpu_percent=cpu_percent, ram_used_mb=100.0, timestamp=STARTED_AT)


class TestBranchCollection:
    async def test_starting_branch_collects_cpu_and_ram_without_rcon(self) -> None:
        collector = MetricsCollector(per_server_timeout=5.0)
        runtime = _runtime(status="starting")
        client = MagicMock()
        client.close = AsyncMock()
        with (
            patch.object(
                collector_mod.MetricsCollector,
                "fetch_docker_stats",
                new=AsyncMock(return_value={_stats().name: _stats()}),
            ),
            patch(
                "app.modules.versioning.infrastructure.branch_runtime_service."
                "read_branch_rcon_password",
                side_effect=AssertionError("starting branches must not read RCON secrets"),
            ),
            patch.object(collector_mod, "PersistentRCONClient", return_value=client) as make_client,
            patch.object(
                collector_mod, "_collect_rcon_metrics", new=AsyncMock(return_value=(19.9, 4))
            ) as rcon,
        ):
            await collector.collect_all(branches=[runtime])

        points = collector.branch_metrics(SERVER_ID, BRANCH, 10)
        assert len(points) == 1
        assert points[0].cpu_percent == 25.0
        assert points[0].ram_used_mb == 2048.0
        assert points[0].tps is None
        assert points[0].players == 0
        make_client.assert_not_called()
        rcon.assert_not_called()

    async def test_running_branch_collects_rcon_against_branch_port(self) -> None:
        collector = MetricsCollector(per_server_timeout=5.0)
        runtime = _runtime(status="running")
        made: list[tuple[object, ...]] = []
        client = MagicMock()
        client.close = AsyncMock()

        def make_client(*args: object) -> MagicMock:
            made.append(args)
            return client

        with (
            patch.object(
                collector_mod.MetricsCollector,
                "fetch_docker_stats",
                new=AsyncMock(return_value={_stats().name: _stats(cpu_percent=10.0)}),
            ),
            patch(
                "app.modules.versioning.infrastructure.branch_runtime_service."
                "read_branch_rcon_password",
                return_value="branch-secret",
            ),
            patch.object(collector_mod, "PersistentRCONClient", side_effect=make_client),
            patch.object(
                collector_mod, "_collect_rcon_metrics", new=AsyncMock(return_value=(19.8, 3))
            ),
        ):
            await collector.collect_all(branches=[runtime])

        points = collector.branch_metrics(SERVER_ID, BRANCH, 10)
        assert len(points) == 1
        assert (points[0].tps, points[0].players) == (19.8, 3)
        assert made == [("127.0.0.1", 25601, "branch-secret")]
        client.close.assert_not_awaited()
        await collector.close()
        client.close.assert_awaited_once()

    @pytest.mark.parametrize("change", ["runtime", "password", "port", "boot"])
    async def test_branch_rcon_reuses_then_replaces_client(self, change: str) -> None:
        collector = MetricsCollector()
        runtime = _runtime("running")
        stats = {_stats().name: _stats()}
        with (
            patch.object(collector, "fetch_docker_stats", return_value=stats),
            patch(
                "app.modules.versioning.infrastructure.branch_runtime_service."
                "read_branch_rcon_password",
                return_value="first",
            ) as password,
            patch.object(collector_mod, "_collect_rcon_metrics", return_value=(20, 1)) as poll,
            patch.object(collector_mod.PersistentRCONClient, "close", autospec=True) as close,
        ):
            await collector.collect_all(branches=[runtime])
            first = poll.await_args.args[0]
            await collector.collect_all(branches=[runtime])
            assert poll.await_count == 2
            assert poll.await_args.args[0] is first
            close.assert_not_awaited()

            if change == "runtime":
                runtime.id = "rt-branch-2"
                stats[build_branch_container_name(SERVER_ID, BRANCH, runtime.id)] = _stats()
            elif change == "password":
                password.return_value = "second"
            elif change == "port":
                runtime.port_set_json["rcon_port"] += 1
            else:
                runtime.started_at = STARTED_AT.replace(hour=13)
            await collector.collect_all(branches=[runtime])
            close.assert_awaited_once_with(first)
            second = poll.await_args.args[0]
            assert second is not first
            assert second.password == password.return_value
            assert second.port == runtime.port_set_json["rcon_port"]
            await collector.close()
            close.assert_awaited_with(second)

    @pytest.mark.parametrize(
        "event", ["absent", "evict", "close", "exit", "stopped", "no_port", "no_password"]
    )
    async def test_branch_rcon_eviction(self, event: str) -> None:
        collector = MetricsCollector()
        runtime = _runtime("running")
        runtime.container_id = "branch-container"
        stats = {_stats().name: _stats()}
        module = "app.modules.versioning.infrastructure.branch_runtime_service"
        with (
            patch.object(collector, "fetch_docker_stats", return_value=stats),
            patch(f"{module}.read_branch_rcon_password", return_value="first") as password,
            patch(f"{module}.reconcile_branch_exits", return_value=True),
            patch.object(collector_mod, "_collect_rcon_metrics", return_value=(20, 1)) as poll,
            patch.object(collector_mod.PersistentRCONClient, "close", autospec=True) as close,
        ):
            await collector.collect_all(branches=[runtime])
            if event == "absent":
                await collector.collect_all(branches=[])
            elif event == "evict":
                await collector.evict_server(SERVER_ID)
            elif event == "close":
                await collector.close()
            else:
                if event == "exit":
                    stats.clear()
                elif event == "stopped":
                    runtime.status = "stopped"
                elif event == "no_port":
                    runtime.port_set_json.clear()
                else:
                    password.return_value = ""
                await collector.collect_all(branches=[runtime])
            poll.assert_awaited_once()
            close.assert_awaited_once_with(poll.await_args.args[0])
            assert not collector._branch_rcon_clients

    async def test_evict_server_during_collect_does_not_cache_stale_branch_rcon(self) -> None:
        collector = MetricsCollector()
        runtime = _runtime("running")
        stats = {_stats().name: _stats()}
        evict_done = False

        async def _stats_then_evict() -> dict[str, ContainerStats]:
            nonlocal evict_done
            if not evict_done:
                evict_done = True
                await collector.evict_server(SERVER_ID)
            return stats

        with (
            patch.object(collector, "fetch_docker_stats", side_effect=_stats_then_evict),
            patch(
                "app.modules.versioning.infrastructure.branch_runtime_service."
                "read_branch_rcon_password",
                return_value="secret",
            ),
            patch.object(collector_mod, "_collect_rcon_metrics", return_value=(20, 1)) as poll,
        ):
            await collector.collect_all(branches=[runtime])

        poll.assert_not_awaited()
        assert not collector._branch_rcon_clients

    async def test_missing_docker_stats_yields_no_branch_point(self) -> None:
        collector = MetricsCollector(per_server_timeout=5.0)
        with patch.object(
            collector_mod.MetricsCollector,
            "fetch_docker_stats",
            new=AsyncMock(return_value={}),
        ):
            await collector.collect_all(branches=[_runtime()])

        assert collector.branch_metrics(SERVER_ID, BRANCH, 10) == []

    async def test_new_boot_resets_buffer_and_absent_branch_is_dropped(self) -> None:
        collector = MetricsCollector(per_server_timeout=5.0)
        runtime = _runtime()
        stats_by_name = {_stats().name: _stats(cpu_percent=10.0)}
        with patch.object(
            collector_mod.MetricsCollector,
            "fetch_docker_stats",
            new=AsyncMock(return_value=stats_by_name),
        ):
            await collector.collect_all(branches=[runtime])
            await collector.collect_all(branches=[runtime])
            assert len(collector.branch_metrics(SERVER_ID, BRANCH, 10)) == 2

            runtime.started_at = datetime(2026, 1, 1, 13, 0, tzinfo=UTC)
            stats_by_name[_stats().name] = _stats(cpu_percent=40.0)
            await collector.collect_all(branches=[runtime])
            points = collector.branch_metrics(SERVER_ID, BRANCH, 10)
            assert len(points) == 1
            assert points[0].cpu_percent == 40.0

            await collector.collect_all(branches=[])
        assert collector.branch_metrics(SERVER_ID, BRANCH, 10) == []

    def test_branch_metrics_returns_newest_first_up_to_limit(self) -> None:
        collector = MetricsCollector()
        points: deque[MetricPoint] = deque(maxlen=120)
        for cpu in (10.0, 20.0, 30.0):
            points.append(_point(cpu))
        collector._branch_points[(SERVER_ID, BRANCH)] = points

        assert [p.cpu_percent for p in collector.branch_metrics(SERVER_ID, BRANCH, 2)] == [
            30.0,
            20.0,
        ]
        assert collector.branch_metrics(SERVER_ID, "main", 10) == []
        assert collector.branch_metrics("other-server", BRANCH, 10) == []

    async def test_evict_server_clears_branch_points(self) -> None:
        collector = MetricsCollector()
        collector._branch_points[(SERVER_ID, BRANCH)] = deque([_point(10.0)], maxlen=120)
        collector._branch_boots[(SERVER_ID, BRANCH)] = (RUNTIME_ID, STARTED_AT)

        await collector.evict_server(SERVER_ID)

        assert collector.branch_metrics(SERVER_ID, BRANCH, 10) == []
        assert collector._branch_boots == {}

    def test_parse_docker_stats_output_includes_ram_limit(self) -> None:
        raw = json.dumps(
            {
                "Name": _stats().name,
                "CPUPerc": "50.00%",
                "MemUsage": "512MiB / 2GiB",
                "NetIO": "1MiB / 2MiB",
                "BlockIO": "0B / 0B",
            }
        )

        stats = parse_docker_stats_output(raw)[_stats().name]

        assert stats.ram_used_mb == 512.0
        assert stats.ram_limit_mb == 2048.0


class TestBranchMetricsAccessors:
    def test_get_branch_metrics_without_collector_returns_empty(self, monkeypatch) -> None:
        monkeypatch.setattr(metrics_task_mod, "_collector", None)
        assert metrics_task_mod.get_branch_metrics(SERVER_ID, BRANCH, 10) == []

    def test_get_branch_metrics_delegates_to_collector(self, monkeypatch) -> None:
        collector = MetricsCollector()
        point = _point(15.0)
        collector._branch_points[(SERVER_ID, BRANCH)] = deque([point], maxlen=120)
        monkeypatch.setattr(metrics_task_mod, "_collector", collector)

        assert metrics_task_mod.get_branch_metrics(SERVER_ID, BRANCH, 10) == [point]


class TestBranchMetricsRoute:
    async def test_non_main_branch_uses_ring_buffer_not_query_bus(self, monkeypatch) -> None:
        point = MetricPoint(
            tps=19.5,
            players=2,
            ram_used_mb=512.0,
            cpu_percent=12.5,
            timestamp=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
        )
        seen: list[tuple[str, str, int]] = []

        def fake_branch_metrics(server_id: str, branch: str, limit: int) -> list[MetricPoint]:
            seen.append((server_id, branch, limit))
            return [point]

        monkeypatch.setattr(metrics_task_mod, "get_branch_metrics", fake_branch_metrics)
        query_bus = MagicMock(ask=AsyncMock(side_effect=AssertionError("must not query main")))

        result = await monitoring_router.get_metrics(
            server_id=SERVER_ID,
            limit=10,
            branch=f" {BRANCH} ",
            query_bus=query_bus,
            _current_user={},
        )

        assert seen == [(SERVER_ID, BRANCH, 10)]
        query_bus.ask.assert_not_called()
        assert result == [
            {
                "tps": 19.5,
                "players": 2,
                "ram_used_mb": 512.0,
                "cpu_percent": 12.5,
                "timestamp": "2026-01-01T12:00:00Z",
            }
        ]

    @pytest.mark.parametrize("branch", [None, "", "main", " main "])
    async def test_main_and_blank_branch_use_query_bus(self, branch, monkeypatch) -> None:
        point = _point(33.0)
        monkeypatch.setattr(
            metrics_task_mod,
            "get_branch_metrics",
            MagicMock(side_effect=AssertionError("must not use branch buffer")),
        )
        query_bus = MagicMock(ask=AsyncMock(return_value=[point]))

        result = await monitoring_router.get_metrics(
            server_id=SERVER_ID,
            limit=5,
            branch=branch,
            query_bus=query_bus,
            _current_user={},
        )

        query_bus.ask.assert_awaited_once()
        assert result[0]["cpu_percent"] == 33.0


class TestMetricsTaskBranchSelection:
    async def test_run_collection_passes_only_active_non_main_runtimes(self, tmp_path, monkeypatch):
        await seed_server(SERVER_ID, "Branch Metrics", tmp_path / SERVER_ID, status="running")
        assert database._session_factory is not None
        async with database.session_factory() as session:
            session.add(
                ServerCommitModel(
                    id="commit-branch-metrics",
                    server_id=SERVER_ID,
                    message="seed",
                    manifest_json={},
                )
            )
            await session.flush()
            for runtime_id, branch, status in [
                ("rt-starting", "dev", "starting"),
                ("rt-running", "feat", "running"),
                ("rt-main", "main", "running"),
                ("rt-stopped", "old", "stopped"),
            ]:
                session.add(
                    ServerRuntimeModel(
                        id=runtime_id,
                        server_id=SERVER_ID,
                        commit_id="commit-branch-metrics",
                        branch_name=branch,
                        status=status,
                        port_set_json={"game_port": 25600, "rcon_port": 25601},
                    )
                )
            await session.commit()

        collector = MagicMock()
        collector.collect_all = AsyncMock(return_value={})
        monkeypatch.setattr(metrics_task_mod, "_collector", collector)
        monkeypatch.setattr(metrics_task_mod, "_prometheus", None)

        await metrics_task_mod._run_collection({})

        collector.collect_all.assert_awaited_once()
        branches = collector.collect_all.await_args.kwargs["branches"]
        assert {rt.branch_name for rt in branches} == {"dev", "feat"}
        assert {rt.status for rt in branches} == {"starting", "running"}
