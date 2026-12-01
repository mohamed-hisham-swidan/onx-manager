"""Tests for monitoring domain, handlers, metrics collector, TPS clamping, and UTC serialization."""

from __future__ import annotations

import asyncio
import datetime
import json
from enum import StrEnum
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.encoders import jsonable_encoder
from pydantic import Field

from app.api.v1.schemas.backup import BackupResponse
from app.api.v1.schemas.common import BaseResponse
from app.api.v1.schemas.files import FileContentResponse
from app.api.v1.schemas.operation import OperationSummaryResponse
from app.api.v1.schemas.server import ConsoleResponse, ServerResponse
from app.api.v1.schemas.versioning import CommitResponse
from app.core.config import AppSettings
from app.core.event_bus import DomainEvent, EventBus, EventHandler
from app.core.persistence.db import database
from app.core.settings_store import LiveSettings, get_live_settings
from app.modules.monitoring.application.commands.create_alert_rule import (
    CreateAlertRuleCommand,
    CreateAlertRuleHandler,
)
from app.modules.monitoring.application.commands.update_alert_rule import (
    UpdateAlertRuleCommand,
    UpdateAlertRuleHandler,
)
from app.modules.monitoring.application.queries.get_metrics import (
    GetMetricsHandler,
    GetMetricsQuery,
)
from app.modules.monitoring.domain.aggregate import (
    AlertCondition,
    AlertRule,
    AlertSeverity,
    MetricPoint,
    MetricSeries,
)
from app.modules.monitoring.domain.events import AlertTriggeredEvent
from app.modules.monitoring.infrastructure import collector as collector_mod
from app.modules.monitoring.infrastructure.collector import (
    MetricCollectedEvent,
    MetricsCollector,
    _parse_forge_tps,
    _parse_tick_query,
)
from app.modules.monitoring.infrastructure.rcon_client import parse_tps
from app.modules.monitoring.infrastructure.repository import (
    SQLAlertRuleRepository,
    SQLMetricRepository,
)
from app.modules.server.domain.aggregate import Server
from app.modules.server.domain.value_objects import (
    JavaArguments,
    MemoryAllocation,
    PortNumber,
    ServerDeployment,
    ServerProperties,
    ServerType,
)
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import MinecraftVersion, ServerId
from app.tasks.definitions import metrics_collector as metrics_task_mod
from app.websocket.serializers import WSMessage
from tests.helpers import bearer_header, open_test_client

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_running_server(
    server_id: str,
    name: str,
    port: int,
    pid: int,
    root_path: str | None = None,
) -> Server:
    srv = Server.create(
        server_id=ServerId(server_id),
        name=name,
        server_type=ServerType.VANILLA,
        minecraft_version=MinecraftVersion.parse("1.21"),
        memory=MemoryAllocation(1024, 2048),
        java_args=JavaArguments(),
        properties=ServerProperties(port=PortNumber(port)),
        deployment=ServerDeployment(root_path=root_path) if root_path else None,
    )
    srv.start()
    srv.mark_running(pid=pid, port=port, host="127.0.0.1")
    return srv


# ---------------------------------------------------------------------------
# Domain: MetricPoint, MetricSeries, AlertRule & TPS parsing/validation
# ---------------------------------------------------------------------------


class TestMonitoringDomainAndTps:
    def test_metric_point_bounds_and_clamping(self) -> None:
        assert MetricPoint(tps=19.5, players=10, ram_used_mb=2048, cpu_percent=45.2).tps == 19.5
        assert MetricPoint(tps=20.1, players=5, ram_used_mb=1024, cpu_percent=25).tps == 20.0
        assert MetricPoint(tps=20.5, players=0, ram_used_mb=512, cpu_percent=10).tps == 20.0
        assert MetricPoint(tps=0.0, players=0, ram_used_mb=0, cpu_percent=0).tps == 0.0
        assert MetricPoint(tps=None, players=0, ram_used_mb=500, cpu_percent=10).tps is None
        assert MetricPoint().tps is None

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"tps": 20.51, "players": 0, "ram_used_mb": 0, "cpu_percent": 0},
            {"tps": 999, "players": 0, "ram_used_mb": 0, "cpu_percent": 0},
            {"tps": -1, "players": 0, "ram_used_mb": 0, "cpu_percent": 0},
            {"tps": float("nan"), "players": 0, "ram_used_mb": 0, "cpu_percent": 0},
            {"tps": float("inf"), "players": 0, "ram_used_mb": 0, "cpu_percent": 0},
            {"tps": float("-inf"), "players": 0, "ram_used_mb": 0, "cpu_percent": 0},
            {"tps": 20, "players": -1, "ram_used_mb": 0, "cpu_percent": 0},
            {"tps": 20, "players": 0, "ram_used_mb": 0, "cpu_percent": 101},
            {"tps": 20, "players": 0, "ram_used_mb": -1, "cpu_percent": 0},
        ],
    )
    def test_metric_point_rejects_invalid_values(self, kwargs: dict) -> None:
        with pytest.raises(ValueError):
            MetricPoint(**kwargs)

    def test_metric_series_window_enforced(self) -> None:
        series = MetricSeries(ServerId("s1"), max_points=3)
        assert series.latest is None
        for i in range(5):
            series.record(MetricPoint(tps=20, players=i, ram_used_mb=100, cpu_percent=10))
        assert len(series.points) == 3
        assert series.points[0].players == 2
        assert series.latest is not None and series.latest.players == 4

    def test_alert_rule_conditions_disabled_and_cooldown(self) -> None:
        gt = AlertRule(
            server_id=ServerId("s1"),
            metric_name="cpu_percent",
            condition=AlertCondition.GREATER_THAN,
            threshold=90.0,
            severity=AlertSeverity.CRITICAL,
            cooldown_minutes=60,
        )
        assert gt.evaluate(95.0) is True
        assert gt.evaluate(50.0) is False

        lt = AlertRule(
            server_id=ServerId("s1"),
            metric_name="tps",
            condition=AlertCondition.LESS_THAN,
            threshold=10.0,
            severity=AlertSeverity.WARNING,
        )
        assert lt.evaluate(5.0) is True
        assert lt.evaluate(15.0) is False

        eq = AlertRule(
            server_id=ServerId("s1"),
            metric_name="players",
            condition=AlertCondition.EQUAL,
            threshold=0.0,
        )
        assert eq.evaluate(0.0) is True
        assert eq.evaluate(1.0) is False

        disabled = AlertRule(
            server_id=ServerId("s1"),
            metric_name="cpu",
            condition=AlertCondition.GREATER_THAN,
            threshold=50.0,
            enabled=False,
        )
        assert disabled.evaluate(100.0) is False

        gt.trigger(95.0)
        events = gt.collect_events()
        assert len(events) == 1 and isinstance(events[0], AlertTriggeredEvent)
        # Cooldown suppresses second trigger immediately
        gt.trigger(96.0)
        assert gt.collect_events() == []

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("§6TPS from last 5s, 1m, 5m, 15m: §a20.1§r, §a20.0§r, §a20.0§r, §a20.0", 20.0),
            ("TPS from last 1m, 5m, 15m: 20.05, 20.0, 20.0", 20.0),
            ("TPS from last 5s: 30.0, 30.0, 30.0", 20.0),
            ("TPS from last 5s: -3.2, 20.0, 20.0", -3.2),
            ("TPS from last 5s, 1m, 5m, 15m: 19.99, 19.85, 20.0, 20.0", 19.99),
            ("Overall TPS = 20.35", 20.0),
            ("Average: 20.25", 20.0),
            ("Average: -2.5", -2.5),
        ],
    )
    def test_parse_tps_clamping_and_passthrough(self, raw: str, expected: float) -> None:
        assert parse_tps(raw) == expected

    def test_parse_tick_query_and_forge_tps(self) -> None:
        assert (
            _parse_tick_query(
                "The target tick rate is 20.0 per second. The average tick time is 0.1ms "
                "(target 50.0ms), with 20.1 ticks per second (100% of target)."
            )
            == 20.0
        )
        # Static target line alone must not synthesize fake TPS
        assert _parse_tick_query("Target tick rate: 30.0 per second.") is None
        # Lagging MSPT derives real TPS (1000 / 125 = 8.0)
        assert (
            _parse_tick_query("Target tick rate: 20.0 per second.\nAverage time per tick: 125.0ms")
            == 8.0
        )
        assert (
            _parse_tick_query("The average tick time is 10.0ms, with 30.0 ticks per second") == 20.0
        )
        assert (
            _parse_forge_tps("Dim minecraft:overworld: Mean tick time: 0.109 ms. Mean TPS: 20.100")
            == 20.0
        )
        assert _parse_forge_tps("Overworld: 30.000 TPS (0.140 ms/tick)") == 20.0


# ---------------------------------------------------------------------------
# Application handlers & SQL repository roundtrip
# ---------------------------------------------------------------------------


class TestMonitoringHandlers:
    async def test_create_and_update_alert_rule_handlers(self, event_bus: EventBus) -> None:
        create_res = await CreateAlertRuleHandler(event_bus).handle(
            CreateAlertRuleCommand(
                server_id="srv-1",
                metric_name="tps",
                condition="lt",
                threshold=10.0,
                severity="warning",
            )
        )
        assert create_res.success is True
        rule_id = create_res.data["alert_rule_id"]

        update_res = await UpdateAlertRuleHandler(event_bus).handle(
            UpdateAlertRuleCommand(alert_rule_id=rule_id, threshold=5.0, enabled=False)
        )
        assert update_res.success is True
        assert update_res.data["changes"]["threshold"] == 5.0
        assert update_res.data["changes"]["enabled"] is False

    async def test_get_metrics_handler_and_none_tps_roundtrip(self) -> None:
        handler = GetMetricsHandler()
        assert await handler.handle(GetMetricsQuery(server_id="srv-1")) == []

        assert database._session_factory is not None
        async with database._session_factory() as session:
            repo = SQLMetricRepository(session)
            await repo.record(
                ServerId("srv-1"),
                MetricPoint(tps=19.5, players=10, ram_used_mb=2048.0, cpu_percent=55.0),
            )
            await repo.record(
                ServerId("srv-none"),
                MetricPoint(tps=None, players=4, ram_used_mb=1024.0, cpu_percent=20.0),
            )
            await session.commit()

        res = await handler.handle(GetMetricsQuery(server_id="srv-1", limit=10))
        assert len(res) == 1
        assert res[0].tps == 19.5 and res[0].players == 10

        none_res = await handler.handle(GetMetricsQuery(server_id="srv-none", limit=10))
        assert len(none_res) == 1
        assert none_res[0].tps is None and none_res[0].players == 4


# ---------------------------------------------------------------------------
# Metrics collector task, process sampling, RCON cache & Docker stats safety
# ---------------------------------------------------------------------------


class TestMetricsCollector:
    async def test_metrics_task_skips_when_unconfigured_or_overlapping_and_releases_on_cancel(
        self,
    ) -> None:
        metrics_task_mod._collector = None
        empty = await metrics_task_mod.run_metrics_collection_task({})
        assert empty == {"server_count": 0, "results": {}}

        started = asyncio.Event()
        release = asyncio.Event()
        calls: list[int] = []

        async def slow_collect_all() -> dict[str, object]:
            calls.append(1)
            started.set()
            await release.wait()
            return {}

        mock_collector = MagicMock()
        mock_collector.collect_all = slow_collect_all
        metrics_task_mod._collector = mock_collector

        try:
            first = asyncio.create_task(metrics_task_mod.run_metrics_collection_task({}))
            await started.wait()
            overlap = await metrics_task_mod.run_metrics_collection_task({})
            assert overlap["skipped"] is True

            release.set()
            first_result = await first
            assert "skipped" not in first_result
            assert calls == [1]

            # Cancellation must release _collection_lock
            started.clear()
            release.clear()
            cancellable = asyncio.create_task(metrics_task_mod.run_metrics_collection_task({}))
            await started.wait()
            assert metrics_task_mod._collection_lock.locked()
            cancellable.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancellable
            assert not metrics_task_mod._collection_lock.locked()
        finally:
            metrics_task_mod._collector = None

    def test_collect_process_metrics_fresh_cached_stale_and_no_psutil(self) -> None:
        fresh_proc = MagicMock()
        fresh_proc.create_time.return_value = 123.0
        fresh_proc.memory_info.return_value = MagicMock(rss=1024 * 1024 * 300)
        fresh_proc.cpu_percent.return_value = 42.0

        with (
            patch.object(collector_mod, "_HAS_PSUTIL", True),
            patch.object(
                collector_mod,
                "_psutil",
                MagicMock(Process=lambda _pid: fresh_proc, cpu_count=lambda: 2),
            ),
        ):
            cache: dict[int, tuple[float, object]] = {}
            ram_mb, cpu = collector_mod._collect_process_metrics(777, cache)
            assert (ram_mb, cpu) == (300.0, 21.0)
            assert fresh_proc.cpu_percent.call_args.kwargs == {"interval": 0.1}

            # Cached active PID uses instant baseline (interval=0)
            fresh_proc.is_running.return_value = True
            fresh_proc.cpu_percent.return_value = 7.0
            ram_mb2, cpu2 = collector_mod._collect_process_metrics(777, cache)
            assert (ram_mb2, cpu2) == (300.0, 3.5)
            assert fresh_proc.cpu_percent.call_args.kwargs == {"interval": 0}

        # Stale PID refreshes and resamples with interval=0.1
        old_proc = MagicMock()
        old_proc.is_running.return_value = False
        old_proc.create_time.return_value = 100.0
        new_proc = MagicMock()
        new_proc.create_time.return_value = 200.0
        new_proc.memory_info.return_value = MagicMock(rss=0)
        new_proc.cpu_percent.return_value = 12.0
        with (
            patch.object(collector_mod, "_HAS_PSUTIL", True),
            patch.object(
                collector_mod,
                "_psutil",
                MagicMock(Process=lambda _pid: new_proc, cpu_count=lambda: 2),
            ),
        ):
            ram_mb3, cpu3 = collector_mod._collect_process_metrics(777, {777: (100.0, old_proc)})
            assert (ram_mb3, cpu3) == (0.0, 6.0)
            assert new_proc.cpu_percent.call_args.kwargs == {"interval": 0.1}

        with patch.object(collector_mod, "_HAS_PSUTIL", False):
            assert collector_mod._collect_process_metrics(777, {}) == (0.0, 0.0)

    async def test_collect_all_bounds_slow_server_and_runs_concurrently(self) -> None:
        fast_done = asyncio.Event()
        completion_order: list[str] = []

        async def collect_concurrent(server_id: str) -> collector_mod.ServerMetrics:
            if server_id == "slow":
                await asyncio.wait_for(fast_done.wait(), timeout=2.0)
                completion_order.append(server_id)
                return collector_mod.ServerMetrics(server_id="slow")
            completion_order.append(server_id)
            fast_done.set()
            return collector_mod.ServerMetrics(server_id=server_id)

        concurrent_inst = MetricsCollector(known_servers=["slow", "fast"], per_server_timeout=5.0)
        concurrent_inst.collect = collect_concurrent  # type: ignore[method-assign]
        res = await concurrent_inst.collect_all()
        assert set(res) == {"slow", "fast"}
        assert completion_order == ["fast", "slow"]

        # Timeout bounds hung server
        async def hung_collect(server_id: str) -> collector_mod.ServerMetrics:
            await asyncio.sleep(5)
            return collector_mod.ServerMetrics(server_id=server_id)

        bounded_inst = MetricsCollector(known_servers=["s1", "s2"], per_server_timeout=0.02)
        bounded_inst.collect = hung_collect  # type: ignore[method-assign]
        bounded_res = await bounded_inst.collect_all()
        assert set(bounded_res) == {"s1", "s2"}

    async def test_rcon_client_rebuilds_on_config_change_evicts_when_disabled_and_normalizes_host(
        self, tmp_path: Path
    ) -> None:
        props_file = tmp_path / "server.properties"
        props_file.write_text(
            "enable-rcon=true\nrcon.port=25575\nrcon.password=old-secret\n", encoding="utf-8"
        )

        fake_server = MagicMock()
        fake_server.name = "SMP"
        fake_server.runtime.pid = None
        fake_server.runtime.external_id = None
        fake_server.runtime.host = "0.0.0.0"
        fake_server.deployment.root_path = str(tmp_path)
        fake_server.deployment.properties_path.return_value = str(props_file)

        session_ctx = MagicMock()
        session_ctx.__aenter__ = AsyncMock(return_value=session_ctx)
        session_ctx.__aexit__ = AsyncMock(return_value=None)
        session_ctx.commit = AsyncMock()
        session_ctx.add = MagicMock()
        fake_db = MagicMock(session_factory=lambda: session_ctx)
        fake_repo = MagicMock(get=AsyncMock(return_value=fake_server))

        def make_client(host: str, port: int, password: str) -> MagicMock:
            c = MagicMock(host=host, port=port, password=password)
            c.close = AsyncMock()
            return c

        collector = MetricsCollector(known_servers=["s1"], per_server_timeout=5.0)

        with (
            patch.object(collector_mod, "database", fake_db),
            patch.object(collector_mod, "SQLServerRepository", return_value=fake_repo),
            patch.object(collector_mod, "PersistentRCONClient", side_effect=make_client),
            patch.object(
                collector_mod, "_collect_rcon_metrics", new=AsyncMock(return_value=(20.0, 2))
            ),
        ):
            metric = await collector.collect("s1")
            client1 = collector._rcon_clients["s1"]
            assert client1.host == "127.0.0.1"
            assert client1.password == "old-secret"
            assert metric.players == 2

            # Password rotation closes old client and builds a new one
            props_file.write_text(
                "enable-rcon=true\nrcon.port=25575\nrcon.password=new-secret\n", encoding="utf-8"
            )
            await collector.collect("s1")
            client2 = collector._rcon_clients["s1"]
            assert client2 is not client1
            assert client2.password == "new-secret"
            client1.close.assert_awaited_once()

            # Disabling RCON closes and evicts cached client
            props_file.write_text("enable-rcon=false\n", encoding="utf-8")
            await collector.collect("s1")
            assert "s1" not in collector._rcon_clients
            client2.close.assert_awaited_once()

    def test_default_metrics_interval_and_stale_properties_fallback(self, tmp_path: Path) -> None:
        assert AppSettings().metrics_interval_seconds == 5.0
        assert get_live_settings().metrics_interval_seconds == 5.0
        assert LiveSettings().metrics_interval_seconds == 5.0

        servers_dir = tmp_path / "servers"
        sid = "deadbeef111122223333444455556666"
        named_dir = servers_dir / f"my-smp-{sid[:8]}"
        named_dir.mkdir(parents=True)
        real_props = named_dir / "server.properties"
        real_props.write_text("enable-rcon=true\nrcon.password=topsecret\n", encoding="utf-8")

        with patch(
            "app.core.config.AppSettings", return_value=MagicMock(servers_data_dir=str(servers_dir))
        ):
            resolved = collector_mod._resolve_server_properties_path(
                sid,
                "/stale/data/servers/server/server.properties",
                server_name="My SMP",
            )
        assert resolved == str(real_props)

    async def test_fetch_docker_stats_reaps_process_on_cancel_and_timeout(self) -> None:
        collector = MetricsCollector()

        cancel_proc = AsyncMock()
        cancel_proc.kill = MagicMock()
        cancel_proc.returncode = None
        cancel_proc.communicate.side_effect = asyncio.CancelledError()
        with (
            patch("asyncio.create_subprocess_exec", AsyncMock(return_value=cancel_proc)),
            pytest.raises(asyncio.CancelledError),
        ):
            await collector.fetch_docker_stats()
        cancel_proc.kill.assert_called_once()
        cancel_proc.wait.assert_awaited_once()

        timeout_proc = AsyncMock()
        timeout_proc.kill = MagicMock()
        timeout_proc.returncode = None

        async def _timeout_wait_for(coro: object, **_kwargs: object) -> None:
            if hasattr(coro, "close"):
                coro.close()
            raise TimeoutError()

        with (
            patch("asyncio.create_subprocess_exec", AsyncMock(return_value=timeout_proc)),
            patch("asyncio.wait_for", side_effect=_timeout_wait_for),
        ):
            assert await collector.fetch_docker_stats() == {}
        timeout_proc.kill.assert_called_once()
        timeout_proc.wait.assert_awaited_once()

    async def test_collect_skips_synthetic_zero_and_carries_forward_on_docker_stats_timeout(
        self,
    ) -> None:
        event_bus = MagicMock(publish=AsyncMock())
        collector = MetricsCollector(
            event_bus=event_bus, known_servers=["srv-docker-1"], per_server_timeout=5.0
        )

        fake_server = MagicMock()
        fake_server.name = "DockerSMP"
        fake_server.status.value = "running"
        fake_server.runtime.pid = None
        fake_server.runtime.external_id = "onx-srv-docker-1"
        fake_server.runtime.host = "172.17.0.5"
        fake_server.deployment.root_path = None

        session_ctx = MagicMock()
        session_ctx.__aenter__ = AsyncMock(return_value=session_ctx)
        session_ctx.__aexit__ = AsyncMock(return_value=None)
        session_ctx.commit = AsyncMock()
        session_ctx.add = MagicMock()
        fake_db = MagicMock(session_factory=lambda: session_ctx)
        fake_repo = MagicMock(get=AsyncMock(return_value=fake_server))
        metric_repo = MagicMock(record=AsyncMock())

        with (
            patch.object(collector_mod, "database", fake_db),
            patch.object(collector_mod, "SQLServerRepository", return_value=fake_repo),
            patch.object(collector_mod, "SQLMetricRepository", return_value=metric_repo),
        ):
            # Cold timeout must not persist or publish synthetic 0.0 MB
            collector._docker_stats_cache = {}
            await collector.collect("srv-docker-1")
            metric_repo.record.assert_not_awaited()
            event_bus.publish.assert_not_awaited()

            # Valid sample cached
            collector._docker_stats_cache = {
                "onx-srv-docker-1": collector_mod.ContainerStats(
                    name="onx-srv-docker-1", cpu_percent=18.5, ram_used_mb=1536.0
                )
            }
            valid = await collector.collect("srv-docker-1")
            assert (valid.ram_used_mb, valid.cpu_percent) == (1536.0, 18.5)
            assert metric_repo.record.await_count == 1

            # Subsequent timeout carries forward last valid sample
            collector._docker_stats_cache = {}
            carried = await collector.collect("srv-docker-1")
            assert (carried.ram_used_mb, carried.cpu_percent) == (1536.0, 18.5)
            assert metric_repo.record.await_count == 2

    async def test_collector_persists_clamped_tps_isolates_garbage_and_handles_missing_rcon(
        self,
    ) -> None:
        s_good = _make_running_server("srv-good", "Good", 25565, 12345, "/tmp/srv-good")
        s_bad = _make_running_server("srv-bad", "Bad", 25566, 12346, "/tmp/srv-bad")
        s_no_rcon = _make_running_server("srv-no-rcon", "NoRcon", 25567, 12347)
        s_fail_rcon = _make_running_server("srv-fail-rcon", "FailRcon", 25568, 12348)

        assert database._session_factory is not None
        async with database._session_factory() as session:
            repo = SQLServerRepository(session)
            for srv in (s_good, s_bad, s_no_rcon, s_fail_rcon):
                await repo.save(srv)
            await session.commit()

        events: list[DomainEvent] = []
        event_bus = EventBus()

        class _Capture(EventHandler):
            async def handle(self, event: DomainEvent) -> None:
                events.append(event)

        event_bus.subscribe("MetricCollectedEvent", _Capture())

        async def mock_collect_rcon(client: MagicMock) -> tuple[float, int]:
            if client.password == "secret-bad":
                return (999.0, 0)
            if client.password == "secret-fail":
                raise ConnectionRefusedError("RCON not up")
            return (20.1, 3)

        def mock_read_props(path: str) -> dict[str, str]:
            p = str(path)
            if "srv-bad" in p:
                return {"enable-rcon": "true", "rcon.password": "secret-bad"}
            if "srv-good" in p:
                return {"enable-rcon": "true", "rcon.password": "secret-good"}
            return {"enable-rcon": "false"}

        collector = MetricsCollector(event_bus=event_bus, known_servers=["srv-bad", "srv-good"])
        with (
            patch.object(collector_mod, "_collect_rcon_metrics", side_effect=mock_collect_rcon),
            patch.object(collector_mod, "_read_server_properties", side_effect=mock_read_props),
            patch.object(collector_mod, "_collect_process_metrics", return_value=(500.0, 10.0)),
        ):
            results = await collector.collect_all()
            assert {"srv-bad", "srv-good"}.issubset(results)

            no_rcon_metric = await collector.collect("srv-no-rcon")
            assert no_rcon_metric.tps is None

        # RCON connection failure also persists None TPS cleanly
        with (
            patch.object(collector_mod, "_collect_rcon_metrics", side_effect=mock_collect_rcon),
            patch.object(
                collector_mod,
                "_read_server_properties",
                return_value={"enable-rcon": "true", "rcon.password": "secret-fail"},
            ),
            patch.object(collector_mod, "_collect_process_metrics", return_value=(256.0, 2.0)),
        ):
            fail_metric = await collector.collect("srv-fail-rcon")
            assert fail_metric.tps is None

        async with database._session_factory() as session:
            m_repo = SQLMetricRepository(session)
            assert await m_repo.get_series(ServerId("srv-bad")) == []
            good_pts = await m_repo.get_series(ServerId("srv-good"))
            assert len(good_pts) == 1 and good_pts[0].tps == 20.0
            no_rcon_pts = await m_repo.get_series(ServerId("srv-no-rcon"))
            assert len(no_rcon_pts) == 1 and no_rcon_pts[0].tps is None
            fail_pts = await m_repo.get_series(ServerId("srv-fail-rcon"))
            assert len(fail_pts) == 1 and fail_pts[0].tps is None

        assert any(isinstance(e, MetricCollectedEvent) and e.tps == 20.0 for e in events)
        assert any(isinstance(e, MetricCollectedEvent) and e.tps is None for e in events)


# ---------------------------------------------------------------------------
# Datetime UTC timezone serialization (schemas, BaseResponse & API responses)
# ---------------------------------------------------------------------------


class TestDatetimeTimezoneSerialization:
    def test_schema_and_websocket_datetimes_serialize_with_utc_z(self) -> None:
        naive_dt = datetime.datetime(2026, 10, 3, 11, 0, 0)
        sr = ServerResponse(
            server_id="s1",
            name="2026-10-03T12:00:00",  # ISO-shaped non-timestamp string must stay intact
            server_type="purpur",
            minecraft_version="1.20.4",
            status="starting",
            group_id="default",
            port=25565,
            motd="motd",
            max_players=20,
            gamemode="survival",
            difficulty="normal",
            created_at=naive_dt,
            updated_at=naive_dt,
        )
        dumped_sr = sr.model_dump(mode="json")
        assert dumped_sr["name"] == "2026-10-03T12:00:00"
        assert dumped_sr["created_at"] == "2026-10-03T11:00:00Z"
        assert jsonable_encoder(sr)["updated_at"].endswith("Z")

        cr = CommitResponse(
            id="c1",
            server_id="s1",
            message="2026-10-03T12:00:00",
            manifest={},
            created_at="2026-10-03 12:00:00",
        )
        dumped_cr = cr.model_dump(mode="json")
        assert dumped_cr["message"] == "2026-10-03T12:00:00"
        assert dumped_cr["created_at"] == "2026-10-03T12:00:00Z"

        br = BackupResponse(
            backup_id="b1",
            server_id="s1",
            backup_type="full",
            status="completed",
            size_bytes=1024,
            checksum="abc",
            error_message="",
            created_at=naive_dt,
            completed_at=naive_dt,
        )
        assert br.model_dump(mode="json")["completed_at"].endswith("Z")

        op = OperationSummaryResponse(
            id="op1",
            type="server.start",
            target_type="server",
            status="RUNNING",
            created_at="2026-10-03T11:00:00",
            started_at="2026-10-03T11:00:01",
        )
        assert op.model_dump(mode="json")["started_at"].endswith("Z")

        # Non-timestamp content/lines must not be rewritten
        assert (
            FileContentResponse(path="/a", content="2026-10-03T12:00:00").model_dump(mode="json")[
                "content"
            ]
            == "2026-10-03T12:00:00"
        )
        assert ConsoleResponse(server_id="s1", lines=["2026-10-03T12:00:00"]).model_dump(
            mode="json"
        )["lines"] == ["2026-10-03T12:00:00"]

        ws_parsed = json.loads(
            WSMessage(type="state", data={"timestamp": naive_dt}).to_json().decode("utf-8")
        )
        assert ws_parsed["timestamp"].endswith("Z")

    def test_base_response_preserves_enums_aliases_exclude_flags_and_nested_models(self) -> None:
        class ExampleStatus(StrEnum):
            PENDING = "pending"
            COMPLETED = "completed"

        class NestedModel(BaseResponse):
            nested_id: str
            nested_created_at: datetime.datetime
            status: ExampleStatus

        class ParentModel(BaseResponse):
            server_name: str
            created_at: datetime.datetime
            synced_at: str
            aliased_code: str = Field(alias="aliasedCode")
            status: ExampleStatus
            optional_value: str | None = None
            default_value: str = "default"
            nested: NestedModel

        obj = ParentModel(
            server_name="2026-10-03T12:00:00",
            created_at=datetime.datetime(2026, 10, 3, 12, 0, 0),
            synced_at="2026-10-03 12:00:00",
            aliasedCode="CODE-123",
            status=ExampleStatus.COMPLETED,
            optional_value=None,
            nested=NestedModel(
                nested_id="nest-1",
                nested_created_at=datetime.datetime(2026, 10, 3, 14, 0, 0),
                status=ExampleStatus.PENDING,
            ),
        )

        dumped = obj.model_dump(mode="json", by_alias=True, exclude_none=True, exclude_unset=True)
        assert dumped["server_name"] == "2026-10-03T12:00:00"
        assert dumped["created_at"] == "2026-10-03T12:00:00Z"
        assert dumped["synced_at"] == "2026-10-03T12:00:00Z"
        assert dumped["aliasedCode"] == "CODE-123"
        assert dumped["status"] == "completed"
        assert "optional_value" not in dumped
        assert "default_value" not in dumped
        assert dumped["nested"]["nested_created_at"] == "2026-10-03T14:00:00Z"

    async def test_api_endpoints_emit_utc_z_timestamps(self) -> None:
        sid = ServerId("tz-api-server")
        assert database._session_factory is not None
        async with database._session_factory() as session:
            srv = Server.create(
                server_id=sid,
                name="TZ Server",
                server_type=ServerType.VANILLA,
                minecraft_version=MinecraftVersion.parse("1.20.4"),
                memory=MemoryAllocation(1024, 2048),
                java_args=JavaArguments([]),
                properties=ServerProperties(port=PortNumber(25568)),
            )
            srv.start()
            await SQLServerRepository(session).save(srv)
            await SQLMetricRepository(session).record(
                sid, MetricPoint(tps=20.0, players=2, ram_used_mb=512, cpu_percent=12.5)
            )
            rule = AlertRule(
                server_id=sid,
                metric_name="cpu_percent",
                condition=AlertCondition.GREATER_THAN,
                threshold=85.0,
                severity=AlertSeverity.WARNING,
            )
            rule._last_triggered_at = datetime.datetime(2026, 10, 3, 14, 0, 0)
            await SQLAlertRuleRepository(session).save(rule)
            await session.commit()

        headers = bearer_header(
            "admin_user",
            roles=["admin", "owner"],
            permissions=["admin:full", "global.settings"],
        )
        async with open_test_client() as client:
            detail = (await client.get(f"/api/v1/servers/{sid}", headers=headers)).json()
            assert detail["created_at"].endswith("Z")
            assert detail["updated_at"].endswith("Z")

            listing = (await client.get("/api/v1/servers", headers=headers)).json()
            found_srv = next(s for s in listing if s["server_id"] == str(sid))
            assert found_srv["created_at"].endswith("Z")

            metrics = (
                await client.get(
                    f"/api/v1/monitoring/metrics?server_id={sid}&limit=5", headers=headers
                )
            ).json()
            assert len(metrics) >= 1 and metrics[0]["timestamp"].endswith("Z")

            alerts = (
                await client.get(f"/api/v1/monitoring/alerts?server_id={sid}", headers=headers)
            ).json()
            found_alert = next(r for r in alerts if r["server_id"] == str(sid))
            assert found_alert["last_triggered_at"].endswith("Z")

            sched_post = await client.post(
                "/api/v1/schedules",
                json={
                    "name": "tz-backup-job",
                    "cron_expression": "0 2 * * *",
                    "task_name": "backup",
                    "enabled": True,
                },
                headers=headers,
            )
            assert sched_post.status_code == 201
            assert sched_post.json()["created_at"].endswith("Z")
            sched_list = (await client.get("/api/v1/schedules", headers=headers)).json()
            found_sched = next(s for s in sched_list if s["name"] == "tz-backup-job")
            assert found_sched["created_at"].endswith("Z")
