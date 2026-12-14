"""Health aggregate, commands/queries, crash analyzer, evidence collector, and integrity tests."""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api.v1.routers.health import get_health_dashboard
from app.core.command_bus import CommandBus
from app.core.event_bus import EventBus
from app.core.persistence.db import database
from app.core.query_bus import QueryBus
from app.modules.health.application import (
    EvaluateHealthCommand,
    EvaluateHealthHandler,
    GetHealthStatusHandler,
    GetHealthStatusQuery,
    GetHealthTimelineHandler,
    GetHealthTimelineQuery,
)
from app.modules.health.application.event_handlers.health_signal_handler import (
    HealthSignalHandler,
)
from app.modules.health.application.event_handlers.server_crashed_handler import (
    HandleServerCrashHandler,
)
from app.modules.health.domain.aggregate import DiagnosticsReport, HealthStatus
from app.modules.health.domain.events import (
    CrashClassifiedEvent,
    EvidenceCollectedEvent,
    HealthStatusChangedEvent,
)
from app.modules.health.domain.value_objects import (
    CrashClassification,
    EvidenceBundle,
    HealthSignal,
    HealthStatusEnum,
    HealthTimelineEntry,
    HealthTrend,
    IntegrityCheck,
    SignalSeverity,
)
from app.modules.health.infrastructure.crash_analyzer import PatternCrashAnalyzer
from app.modules.health.infrastructure.environment import (
    HostEnvironmentScanner,
    _check_disk_space,
    _check_memory,
    _get_load_average,
)
from app.modules.health.infrastructure.evidence_collector import LogBasedEvidenceCollector
from app.modules.health.infrastructure.health_calculator import SignalHealthCalculator
from app.modules.health.infrastructure.integrity import (
    FilesystemIntegrityChecker,
    _check_jar,
    _check_modern_forge_layout,
    _compute_overall,
)
from app.modules.health.infrastructure.models import HealthStatusModel
from app.modules.health.infrastructure.recovery_orchestrator import (
    NON_RECOVERABLE_CODES,
    RecoveryOrchestrator,
)
from app.modules.health.infrastructure.repository import (
    SQLDiagnosticsRepository,
    SQLHealthRepository,
)
from app.modules.monitoring.infrastructure.collector import _parse_tick_query
from app.modules.monitoring.infrastructure.health import (
    HealthCheckRegistry,
    HealthResult,
    check_database,
    check_disk,
)
from app.modules.server.domain.diagnostics import FailureCode
from app.modules.server.domain.events import (
    ServerCrashedEvent,
    ServerStartedEvent,
    ServerStoppedEvent,
)
from app.modules.server.infrastructure.models import ServerModel
from app.modules.server.infrastructure.providers.patterns import (
    FAILURE_PATTERNS,
    detect_failure,
)

# ── Aggregates ──────────────────────────────────────────────────────────────


class TestHealthAggregates:
    def test_health_status_transitions_events_and_reset(self) -> None:
        status = HealthStatus.create("srv_1")
        assert status.classification == HealthStatusEnum.PENDING
        assert status.collect_events() == []

        # Same classification emits no event
        status.update(HealthStatusEnum.PENDING, contributing_factors=["checking"])
        assert status.collect_events() == []

        status.update(
            HealthStatusEnum.HEALTHY,
            contributing_factors=["ok"],
            trend=HealthTrend.IMPROVING,
            confidence=0.95,
        )
        events = status.collect_events()
        assert len(events) == 1 and isinstance(events[0], HealthStatusChangedEvent)
        assert (events[0].previous_status, events[0].new_status) == ("pending", "healthy")

        entry = status.to_timeline_entry()
        assert (entry.previous_status, entry.new_status) == (
            HealthStatusEnum.PENDING,
            HealthStatusEnum.HEALTHY,
        )

        # Updating without factors preserves existing factors
        status.update(HealthStatusEnum.CRITICAL)
        assert status.contributing_factors == ["ok"]

        status.reset()
        assert status.classification == HealthStatusEnum.PENDING
        assert status.contributing_factors == [] and status.confidence == 0.0

    def test_diagnostics_report_events(self) -> None:
        evidence = EvidenceBundle(server_id="srv_1", evidence_id="ev_1", latest_log_tail=["OOM"])
        report = DiagnosticsReport.create_from_evidence("srv_1", evidence)
        ev_collected = report.collect_events()
        assert len(ev_collected) == 1 and isinstance(ev_collected[0], EvidenceCollectedEvent)

        report.classify(
            CrashClassification(
                evidence_id="ev_1",
                failure_code="MEMORY_EXHAUSTED",
                confidence=0.95,
                summary="OOM",
                suggested_action="Increase -Xmx",
            )
        )
        ev_classified = report.collect_events()
        assert len(ev_classified) == 1 and isinstance(ev_classified[0], CrashClassifiedEvent)


# ── Repositories, Commands, Queries, Signal Recovery & Dashboard ────────────


@pytest.mark.asyncio
class TestHealthPersistenceAndApplication:
    async def test_sql_health_and_diagnostics_repositories(self) -> None:
        async with database.session_factory() as sess:
            h_repo = SQLHealthRepository(sess)
            assert await h_repo.get("missing") is None

            s1 = HealthStatus.create("srv_1")
            s1.update(HealthStatusEnum.HEALTHY, ["ok"], HealthTrend.IMPROVING, 0.95)
            s2 = HealthStatus.create("srv_2")
            s2.update(HealthStatusEnum.WARNING, ["high cpu"])
            await h_repo.save(s1)
            await h_repo.save(s2)

            await h_repo.append_timeline(
                HealthTimelineEntry("srv_1", HealthStatusEnum.PENDING, HealthStatusEnum.HEALTHY)
            )
            await h_repo.append_timeline(
                HealthTimelineEntry("srv_1", HealthStatusEnum.HEALTHY, HealthStatusEnum.WARNING)
            )
            await sess.commit()

            loaded = await h_repo.get("srv_1")
            assert loaded is not None and loaded.classification == HealthStatusEnum.HEALTHY
            assert len(await h_repo.list_all()) == 2
            assert len(await h_repo.list_by_classification("healthy")) == 1
            tl = await h_repo.get_timeline("srv_1", limit=10)
            assert len(tl) == 2 and tl[0].new_status == HealthStatusEnum.WARNING
            assert await h_repo.get_timeline("srv_1", since=datetime(2099, 1, 1, tzinfo=UTC)) == []
            assert len(await h_repo.get_timeline_by_status("warning", limit=10)) == 1

            # F034: SQLDiagnosticsRepository indexes by server_id (resolves from evidence)
            d_repo = SQLDiagnosticsRepository(sess)
            await d_repo.save_evidence(
                EvidenceBundle(server_id="srv_diag", evidence_id="ev_diag", latest_log_tail=["OOM"])
            )
            await d_repo.save_classification(
                CrashClassification(
                    evidence_id="ev_diag",
                    failure_code="MEMORY_EXHAUSTED",
                    confidence=0.9,
                    summary="OOM",
                )
            )
            await sess.commit()
            reports = await d_repo.list_reports("srv_diag")
            assert len(reports) == 1 and reports[0].server_id == "srv_diag"
            assert await d_repo.list_reports("ev_diag") == []

    async def test_commands_queries_and_signal_recovery(
        self, command_bus: CommandBus, query_bus: QueryBus, event_bus: EventBus
    ) -> None:
        async with database.session_factory() as sess:
            sess.add(
                ServerModel(
                    id="srv_app",
                    name="AppSrv",
                    server_type="paper",
                    minecraft_version="1.21.4",
                    status="running",
                )
            )
            await sess.commit()

        command_bus.register(EvaluateHealthCommand, EvaluateHealthHandler(event_bus))
        query_bus.register(GetHealthStatusQuery, GetHealthStatusHandler())
        query_bus.register(GetHealthTimelineQuery, GetHealthTimelineHandler())

        res = await command_bus.send(EvaluateHealthCommand(server_id="srv_app"))
        assert res.success is True and res.data["server_id"] == "srv_app"
        assert (await query_bus.ask(GetHealthStatusQuery(server_id="srv_app"))) is not None
        assert (await query_bus.ask(GetHealthStatusQuery(server_id="missing"))) is None
        assert isinstance(await query_bus.ask(GetHealthTimelineQuery(server_id="srv_app")), list)

        # HealthSignalHandler clears CRITICAL on ServerStartedEvent / ServerStoppedEvent
        async with database.session_factory() as sess:
            st = HealthStatus.create("srv_app")
            st.update(HealthStatusEnum.CRITICAL, ["crash"])
            await SQLHealthRepository(sess).save(st)
            await sess.commit()

        sig_handler = HealthSignalHandler(event_bus)
        await sig_handler.handle(ServerStartedEvent(server_id="srv_app", pid=123, port=25565))
        async with database.session_factory() as sess:
            assert (await SQLHealthRepository(sess).get("srv_app")).classification == (
                HealthStatusEnum.HEALTHY
            )

        async with database.session_factory() as sess:
            st = await SQLHealthRepository(sess).get("srv_app")
            st.update(HealthStatusEnum.CRITICAL, ["crash"])
            await SQLHealthRepository(sess).save(st)
            await sess.commit()

        await sig_handler.handle(ServerStoppedEvent(server_id="srv_app"))
        async with database.session_factory() as sess:
            assert (await SQLHealthRepository(sess).get("srv_app")).classification == (
                HealthStatusEnum.PENDING
            )

    async def test_dashboard_reconciles_stale_critical_and_ignores_orphans(self) -> None:
        older = datetime.now(UTC) - timedelta(minutes=10)
        newer = datetime.now(UTC)
        async with database.session_factory() as sess:
            sess.add_all(
                [
                    ServerModel(
                        id="srv_stop",
                        name="Stopped",
                        server_type="paper",
                        minecraft_version="1.21",
                        status="stopped",
                        updated_at=newer,
                    ),
                    ServerModel(
                        id="srv_run",
                        name="Running",
                        server_type="paper",
                        minecraft_version="1.21",
                        status="running",
                        updated_at=newer,
                    ),
                    ServerModel(
                        id="srv_crash",
                        name="Crashed",
                        server_type="paper",
                        minecraft_version="1.21",
                        status="crashed",
                        updated_at=older,
                    ),
                ]
            )
            sess.add_all(
                [
                    HealthStatusModel(
                        server_id="srv_stop",
                        classification="critical",
                        contributing_factors='["crash"]',
                        trend="declining",
                        confidence=0.8,
                        last_updated=older,
                    ),
                    HealthStatusModel(
                        server_id="srv_run",
                        classification="critical",
                        contributing_factors='["crash"]',
                        trend="declining",
                        confidence=0.8,
                        last_updated=older,
                    ),
                    HealthStatusModel(
                        server_id="srv_crash",
                        classification="critical",
                        contributing_factors='["crash"]',
                        trend="declining",
                        confidence=0.8,
                        last_updated=newer,
                    ),
                    HealthStatusModel(
                        server_id="ghost-deleted",
                        classification="critical",
                        contributing_factors='["crash"]',
                        trend="declining",
                        confidence=0.8,
                        last_updated=newer,
                    ),
                ]
            )
            await sess.commit()

        resp = await get_health_dashboard(
            current_user={"user_id": "admin", "roles": ["admin"], "permissions": ["admin:full"]}
        )
        assert resp.total_servers == 3
        assert (resp.healthy, resp.pending, resp.critical) == (1, 1, 1)
        by_id = {e.server_id: e.status for e in resp.servers}
        assert by_id == {"srv_stop": "pending", "srv_run": "healthy", "srv_crash": "critical"}

        async with database.session_factory() as sess:
            assert await SQLHealthRepository(sess).prune_orphaned() == 1
            await sess.commit()


# ── SignalHealthCalculator ──────────────────────────────────────────────────


def _sig(severity: str = "info", value: str = "ok", seconds_ago: float = 10.0) -> HealthSignal:
    return HealthSignal(
        server_id="srv-1",
        signal_type="test",
        severity=SignalSeverity(severity),
        value=value,
        timestamp=datetime.fromtimestamp(datetime.now(UTC).timestamp() - seconds_ago, tz=UTC),
    )


@pytest.mark.asyncio
class TestSignalHealthCalculator:
    async def test_transitions_hysteresis_window_trends_and_confidence(self) -> None:
        calc = SignalHealthCalculator()
        assert SignalHealthCalculator.status_score(HealthStatusEnum.HEALTHY) == 0
        assert SignalHealthCalculator.status_score(HealthStatusEnum.BROKEN) == 3

        # Empty signals preserve HEALTHY/PENDING/UNKNOWN, turn WARNING -> UNKNOWN
        assert (await calc.compute(HealthStatusEnum.HEALTHY, []))[0] == HealthStatusEnum.HEALTHY
        assert (await calc.compute(HealthStatusEnum.PENDING, []))[0] == HealthStatusEnum.PENDING
        assert (await calc.compute(HealthStatusEnum.WARNING, []))[0] == HealthStatusEnum.UNKNOWN

        # Window expiry ignores stale critical signal
        assert (
            await calc.compute(HealthStatusEnum.HEALTHY, [_sig("critical", "old", seconds_ago=600)])
        )[0] == HealthStatusEnum.HEALTHY

        # Two warnings -> WARNING; single critical -> CRITICAL; never jumps HEALTHY -> BROKEN
        assert (await calc.compute(HealthStatusEnum.HEALTHY, [_sig("warning"), _sig("warning")]))[
            0
        ] == HealthStatusEnum.WARNING
        assert (await calc.compute(HealthStatusEnum.HEALTHY, [_sig("critical", "oom")]))[
            0
        ] == HealthStatusEnum.CRITICAL
        assert (await calc.compute(HealthStatusEnum.HEALTHY, [_sig("critical")] * 5))[
            0
        ] != HealthStatusEnum.BROKEN

        # WARNING/CRITICAL -> BROKEN allowed; WARNING -> HEALTHY direct recovery allowed (F030)
        assert (await calc.compute(HealthStatusEnum.WARNING, [_sig("critical")] * 5))[
            0
        ] == HealthStatusEnum.BROKEN
        assert calc._apply_transition(HealthStatusEnum.WARNING, HealthStatusEnum.HEALTHY) == (
            HealthStatusEnum.HEALTHY
        )

        # Trends & confidence cap <= 0.99
        improving = await calc.compute(
            HealthStatusEnum.CRITICAL,
            [_sig("critical", seconds_ago=200), _sig("info", seconds_ago=10)],
        )
        declining = await calc.compute(
            HealthStatusEnum.WARNING,
            [_sig("info", seconds_ago=200), _sig("critical", seconds_ago=10)],
        )
        capped = await calc.compute(HealthStatusEnum.HEALTHY, [_sig("critical")] * 50)
        assert improving[3] == HealthTrend.IMPROVING
        assert declining[3] == HealthTrend.DECLINING
        assert capped[2] <= 0.99


# ── CrashAnalyzer, Failure Patterns & EvidenceCollector ─────────────────────


@pytest.mark.asyncio
class TestCrashAnalysisAndEvidence:
    @pytest.mark.parametrize(
        ("log_line", "expected_code"),
        [
            ("java.lang.OutOfMemoryError: Java heap space", FailureCode.MEMORY_EXHAUSTED),
            ("Port already in use: 25565", FailureCode.PORT_CONFLICT),
            ("java.net.BindException: Address already in use", FailureCode.PORT_ALREADY_BOUND),
            (
                "UnsupportedClassVersionError: major.minor version",
                FailureCode.JAVA_VERSION_MISMATCH,
            ),
            (
                "Minecraft 26.1 and newer requires running the server with Java 25 or above.",
                FailureCode.JAVA_VERSION_MISMATCH,
            ),
            ("Unable to access jarfile server.jar", FailureCode.INVALID_JAR_PATH),
            ("Could not reserve enough space", FailureCode.MEMORY_CONFIGURATION_ERROR),
            ("Failed to bind to port: java.net.BindException", FailureCode.NETWORK_BIND_FAILURE),
            ("java.io.FileNotFoundException: server.properties", FailureCode.FILE_NOT_FOUND),
            ("Permission denied", FailureCode.PERMISSION_ERROR),
            ("tmux: session not found: onx-test-1", FailureCode.TMUX_SESSION_LOST),
        ],
    )
    async def test_pattern_detection_and_classifier(
        self, log_line: str, expected_code: FailureCode
    ) -> None:
        analyzer = PatternCrashAnalyzer()
        bundle = EvidenceBundle(
            server_id="srv-1",
            evidence_id=uuid.uuid4().hex,
            latest_log_tail=[log_line],
            timestamp=datetime.now(UTC),
        )
        res = await analyzer.classify(bundle)
        assert res.failure_code == expected_code.value

    async def test_patterns_uniqueness_exit_codes_and_mod_blaming(self) -> None:
        codes = [fp.failure_code for fp in FAILURE_PATTERNS]
        assert len(codes) == len(set(codes)) and all(fp.name for fp in FAILURE_PATTERNS)
        assert detect_failure([]) == (None, "")
        assert detect_failure(["[INFO] Done! For help, type 'help'"]) == (None, "")

        analyzer = PatternCrashAnalyzer()
        # Exit code 137 -> OOM; provider failure_code fallback; empty fallback
        assert (
            await analyzer.classify(
                EvidenceBundle(server_id="s", provider_diagnostics={"exit_code": 137})
            )
        ).failure_code == FailureCode.MEMORY_EXHAUSTED.value
        assert (
            await analyzer.classify(
                EvidenceBundle(
                    server_id="s", provider_diagnostics={"failure_code": "TMUX_SESSION_LOST"}
                )
            )
        ).failure_code == FailureCode.TMUX_SESSION_LOST.value
        unknown = await analyzer.classify(EvidenceBundle(server_id="s"))
        assert unknown.failure_code == FailureCode.UNKNOWN_RUNTIME_FAILURE.value
        assert unknown.confidence == 0.2

        # Forge / FML / Fabric mod-blame analysis
        for crash_text, expected_mod in (
            (
                "net.minecraftforge.fml.ModLoadingException: Mod ironchest (id ironchest) "
                "encountered an error",
                "ironchest",
            ),
            (
                "cpw.mods.fml.common.LoaderExceptionModCrash: Caught exception from jei (11.6)",
                "jei",
            ),
            (
                "net.fabricmc.loader.impl.FormattedException: Some of your mods are incompatible!\n"
                "\t - Mod 'Sodium' (sodium) requires version 0.5.0 or later",
                "sodium",
            ),
        ):
            analysis = analyzer.analyze_crash_content(crash_text)
            assert analysis.failure_code == FailureCode.MOD_CRASH
            assert analysis.blamed_mod == expected_mod
            assert expected_mod in analysis.suggested_remediation

    async def test_evidence_collector_limits_and_missing_dir(self, tmp_path: Path) -> None:
        collector = LogBasedEvidenceCollector()
        missing = await collector.collect("srv-1", str(tmp_path / "nope"))
        assert len(missing.evidence_id) == 32
        assert any("Server directory not found" in e for e in missing.collection_errors)

        srv_dir = tmp_path / "srv"
        (srv_dir / "logs").mkdir(parents=True)
        (srv_dir / "logs" / "latest.log").write_text("\n".join(f"line{i}" for i in range(250)))
        (srv_dir / "crash-reports").mkdir()
        (srv_dir / "crash-reports" / "ignored.log").write_text("not txt")
        for i in range(10):
            (srv_dir / "crash-reports" / f"crash-{i}.txt").write_text(f"crash {i}")
        (srv_dir / ".provider-diagnostics.json").write_text(
            json.dumps({"failure_code": "MEMORY_EXHAUSTED", "exit_code": 137})
        )

        bundle = await collector.collect("srv-1", str(srv_dir))
        assert len(bundle.latest_log_tail) == collector.MAX_LOG_LINES
        assert len(bundle.crash_reports) == collector.MAX_CRASH_REPORTS
        assert all(r["filename"].endswith(".txt") for r in bundle.crash_reports)
        assert bundle.provider_diagnostics["failure_code"] == "MEMORY_EXHAUSTED"
        assert {"disk_total_gb", "disk_free_gb", "captured_at", "host_environment"} <= set(
            bundle.system_snapshot
        )

    async def test_crash_handler_does_not_mutate_frozen_evidence_bundle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Frozen EvidenceBundle is replaced safely when latest.log is empty."""
        handler = HandleServerCrashHandler(EventBus())
        empty_bundle = EvidenceBundle(server_id="srv-crash-frozen", latest_log_tail=[])
        assert dataclasses.is_dataclass(empty_bundle)

        handler._collector.collect = AsyncMock(return_value=empty_bundle)  # type: ignore[method-assign]
        handler._classifier.classify = AsyncMock(
            return_value=CrashClassification(
                failure_code="UNKNOWN_CRASH",
                confidence=0.5,
                summary="crash",
                suggested_action="check logs",
                evidence_id=empty_bundle.evidence_id,
            )
        )  # type: ignore[method-assign]
        handler._recovery.trigger = AsyncMock(return_value=MagicMock(events=[]))  # type: ignore[method-assign]

        await handler.handle(
            ServerCrashedEvent(
                server_id="srv-crash-frozen",
                exit_code=1,
                last_log_lines=["Error: UnsupportedClassVersionError"],
            )
        )
        called_bundle = handler._classifier.classify.call_args.args[0]
        assert called_bundle.latest_log_tail == ["Error: UnsupportedClassVersionError"]

        # F035: resolves server dir from MCS_SERVERS_DATA_DIR
        servers_dir = tmp_path / "servers"
        (servers_dir / "srv-f035" / "logs").mkdir(parents=True)
        (servers_dir / "srv-f035" / "logs" / "latest.log").write_text("ERROR: Crash\n")
        monkeypatch.setenv("MCS_SERVERS_DATA_DIR", str(servers_dir))
        real_handler = HandleServerCrashHandler(EventBus())
        collected = await real_handler._collector.collect("srv-f035")
        assert not any("Server directory not found" in e for e in collected.collection_errors)


# ── Integrity Checker, Recovery Orchestrator & Monitoring Health ────────────


@pytest.mark.asyncio
class TestIntegrityRecoveryAndMonitoringHealth:
    async def test_filesystem_integrity_checker_and_forge_layouts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        checker = FilesystemIntegrityChecker()
        assert (await checker.check("nonexistent-srv")).overall_status == "fail"

        srvd = tmp_path / "srv-ok"
        (srvd / "world").mkdir(parents=True)
        (srvd / "server.jar").write_text("jar")
        (srvd / "server.properties").write_text(
            "server-port=25565\nlevel-name=world\ngamemode=survival\n"
        )
        (srvd / "eula.txt").write_text("eula=true")
        (srvd / "world" / "level.dat").write_text("bin")

        monkeypatch.setattr(
            "app.modules.health.infrastructure.integrity._resolve_path",
            lambda _sid, _root_path=None: srvd,
        )
        assert (await checker.check("srv-ok")).overall_status == "pass"
        quick = await checker.check("srv-ok", scope="quick")
        assert "disk_space" not in [c.check_name for c in quick.checks]

        # Modern Forge run.sh & Windows run.bat layouts pass
        for script_name in ("run.sh", "run.bat"):
            fdir = tmp_path / f"forge-{script_name}"
            (fdir / "libraries").mkdir(parents=True)
            (fdir / script_name).write_text("java")
            checks: list[IntegrityCheck] = []
            _check_modern_forge_layout(fdir, checks)
            assert len(checks) == 1 and checks[0].status == "pass"

        empty_dir = tmp_path / "no-jar"
        empty_dir.mkdir()
        jar_checks: list[IntegrityCheck] = []
        _check_jar(empty_dir, jar_checks)
        assert jar_checks[0].status == "fail"

        assert _compute_overall([IntegrityCheck("a", "critical", "pass")]) == "pass"
        assert _compute_overall([IntegrityCheck("a", "warning", "warn")]) == "warn"
        assert _compute_overall([IntegrityCheck("a", "critical", "fail")]) == "fail"

    async def test_recovery_orchestrator_policies_and_crash_loop_escalation(self) -> None:
        orch = RecoveryOrchestrator()
        assert FailureCode.INVALID_JAR_PATH.value in NON_RECOVERABLE_CODES
        assert FailureCode.JAVA_VERSION_MISMATCH.value in NON_RECOVERABLE_CODES

        # Non-recoverable returns none and still records history
        nr = await orch.trigger("srv-nr", FailureCode.INVALID_JAR_PATH.value)
        assert nr.action == "none" and len(orch._crash_history["srv-nr"]) == 1

        # Recoverable emits event and escalates after threshold across mixed codes
        first = await orch.trigger("srv-loop", FailureCode.MEMORY_EXHAUSTED.value)
        assert first.action == "restart" and len(first.events) == 1
        for code in (
            FailureCode.PORT_CONFLICT.value,
            FailureCode.RUNTIME_PROCESS_LOST.value,
            FailureCode.TMUX_SESSION_LOST.value,
        ):
            last = await orch.trigger("srv-loop", code)
        assert last.action == "escalate"

        # Per-server isolation + report_success/failure
        assert (
            await orch.trigger("srv-other", FailureCode.PORT_CONFLICT.value)
        ).action == "restart"
        assert (await orch.report_success("srv-other", "restart", 5.0)).duration_seconds == 5.0
        assert "OOM" in (await orch.report_failure("srv-other", "restart", "OOM")).failure_reason

    async def test_monitoring_health_checks_tps_and_registry(self) -> None:
        # F024: _parse_tick_query parses actual TPS & MSPT fallback
        assert (
            _parse_tick_query(
                "The target tick rate is 20.0 per second. The average tick time is 70.4ms "
                "(target 50.0ms), with 14.2 ticks per second (71% of target)."
            )
            == 14.2
        )
        assert _parse_tick_query("Target tick rate: 20.0 per second.") is None
        assert _parse_tick_query("Average time per tick: 80.0ms") == 12.5

        # Database and disk checks
        assert (await check_database()).status == "up"
        assert (await check_disk()).status in ("up", "degraded")
        with patch("shutil.disk_usage", side_effect=OSError("Drive unavailable")):
            assert (await check_disk()).status == "degraded"

        # HealthCheckRegistry
        reg = HealthCheckRegistry()
        assert await reg.run_all() == {}

        async def _ok() -> HealthResult:
            return HealthResult(status="up", detail="ok")

        async def _boom() -> HealthResult:
            raise RuntimeError("boom")

        reg.register("ok", _ok)
        reg.register("fail", _boom)
        results = await reg.run_all()
        assert results["ok"].status == "up" and results["ok"].latency_ms >= 0
        assert results["fail"].status == "down"

    async def test_host_environment_scanner_and_resource_probes(self) -> None:
        scanner = HostEnvironmentScanner()
        report = await scanner.scan()
        assert report.timestamp is not None
        assert isinstance(report.available_disk_mb, float)
        assert isinstance(report.available_memory_mb, float)
        assert isinstance(report.java_versions, list)
        assert isinstance(report.prerequisites, dict)
        assert await scanner.scan(server_id="test-srv") is not None
        assert isinstance(_check_disk_space(), float) and _check_disk_space() >= 0
        assert isinstance(_check_memory(), float)
        assert isinstance(_get_load_average(), float) and _get_load_average() >= 0


class TestGuardEventLoopHygiene:
    async def test_environment_scan_runs_probe_off_event_loop(self, monkeypatch) -> None:
        import threading

        from app.modules.health.infrastructure import environment as environment_module

        main_ident = threading.get_ident()
        seen: dict[str, int] = {}

        def fake_detect() -> list[str]:
            seen["ident"] = threading.get_ident()
            return ["java=21"]

        monkeypatch.setattr(environment_module, "_detect_java_versions", fake_detect)
        report = await HostEnvironmentScanner().scan("srv-guard")
        assert report.java_versions == ["java=21"]
        assert seen["ident"] != main_ident

    def test_java_version_probe_result_is_cached(self, monkeypatch) -> None:
        from types import SimpleNamespace

        from app.modules.health.infrastructure import environment as environment_module

        environment_module._clear_java_versions_cache()
        calls = {"count": 0}

        def fake_run(*_args: object, **_kwargs: object) -> object:
            calls["count"] += 1
            return SimpleNamespace(stderr='openjdk version "21.0.3" 2024', stdout="")

        monkeypatch.setattr(environment_module.subprocess, "run", fake_run)
        try:
            first = environment_module._detect_java_versions()
            second = environment_module._detect_java_versions()
        finally:
            environment_module._clear_java_versions_cache()
        assert first == second
        assert calls["count"] == 4

    async def test_integrity_check_runs_scan_off_event_loop(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        import threading

        from app.modules.health.infrastructure import integrity as integrity_module

        main_ident = threading.get_ident()
        seen: dict[str, int] = {}
        original_check_jar = integrity_module._check_jar

        def spy_check_jar(srvd: Path, checks: list) -> None:
            seen["ident"] = threading.get_ident()
            original_check_jar(srvd, checks)

        monkeypatch.setattr(integrity_module, "_check_jar", spy_check_jar)

        srv_dir = tmp_path / "srv-integrity"
        srv_dir.mkdir()
        (srv_dir / "server.properties").write_text(
            "server-port=25565\nlevel-name=world\ngamemode=survival\n", encoding="utf-8"
        )
        (srv_dir / "eula.txt").write_text("eula=true\n", encoding="utf-8")
        (srv_dir / "server.jar").write_bytes(b"fake-jar")

        report = await FilesystemIntegrityChecker().check(
            "srv-integrity", scope="quick", root_path=str(srv_dir)
        )
        assert seen["ident"] != main_ident
        assert report.overall_status == "pass"


@pytest.mark.asyncio
class TestHealthLaunchProof:
    """Desktop launch-nonce proof on GET /health (exact HMAC, bounded challenge)."""

    async def test_exact_hmac_for_valid_challenges_and_no_nonce_echo(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from httpx import ASGITransport, AsyncClient

        from app.main import create_app
        from app.modules.server.infrastructure.providers.docker import DockerProvider

        async def _no_docker(_self: DockerProvider) -> bool:
            return False

        monkeypatch.setattr(DockerProvider, "ping", _no_docker)
        nonce = "synthetic-launch-nonce-for-health-proof-tests"
        monkeypatch.setenv("ONX_LAUNCH_NONCE", nonce)
        app = create_app(static_dir="off")
        async with AsyncClient(
            transport=ASGITransport(app=app, client=("127.0.0.1", 50000)),
            base_url="http://test",
        ) as client:
            for challenge in ("a", "AbC123", "A" * 64, "Zx9DistinctiveChallenge"):
                resp = await client.get("/health", params={"challenge": challenge})
                assert resp.status_code == 200
                assert resp.json()["status"] == "ok"
                expected = hmac.new(
                    nonce.encode(), challenge.encode("ascii"), hashlib.sha256
                ).hexdigest()
                assert resp.headers.get("x-onx-health-proof") == expected
                assert nonce not in resp.text
                assert all(nonce not in value for value in resp.headers.values())
            distinctive = await client.get(
                "/health", params={"challenge": "Zx9DistinctiveChallenge"}
            )
            assert distinctive.status_code == 200
            assert "Zx9DistinctiveChallenge" not in distinctive.text

    async def test_no_proof_for_missing_empty_invalid_long_or_non_ascii_challenge(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from httpx import ASGITransport, AsyncClient

        from app.main import create_app
        from app.modules.server.infrastructure.providers.docker import DockerProvider

        async def _no_docker(_self: DockerProvider) -> bool:
            return False

        monkeypatch.setattr(DockerProvider, "ping", _no_docker)
        monkeypatch.setenv("ONX_LAUNCH_NONCE", "synthetic-launch-nonce-for-health-proof-tests")
        app = create_app(static_dir="off")
        async with AsyncClient(
            transport=ASGITransport(app=app, client=("127.0.0.1", 50000)),
            base_url="http://test",
        ) as client:
            cases: list[dict[str, str] | None] = [
                None,
                {"challenge": ""},
                {"challenge": "A" * 65},
                {"challenge": "bad-challenge_1!"},
                {"challenge": "café"},
                {"challenge": "é" * 8},
            ]
            for params in cases:
                resp = await client.get("/health", params=params)
                assert resp.status_code == 200
                assert resp.json()["status"] == "ok"
                assert "x-onx-health-proof" not in resp.headers

    async def test_no_proof_when_launch_nonce_unset_or_empty(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from httpx import ASGITransport, AsyncClient

        from app.main import create_app
        from app.modules.server.infrastructure.providers.docker import DockerProvider

        async def _no_docker(_self: DockerProvider) -> bool:
            return False

        monkeypatch.setattr(DockerProvider, "ping", _no_docker)
        app = create_app(static_dir="off")
        async with AsyncClient(
            transport=ASGITransport(app=app, client=("127.0.0.1", 50000)),
            base_url="http://test",
        ) as client:
            monkeypatch.delenv("ONX_LAUNCH_NONCE", raising=False)
            resp = await client.get("/health", params={"challenge": "AbC123"})
            assert resp.status_code == 200
            assert resp.json()["status"] == "ok"
            assert "x-onx-health-proof" not in resp.headers

            monkeypatch.setenv("ONX_LAUNCH_NONCE", "")
            resp = await client.get("/health", params={"challenge": "AbC123"})
            assert resp.status_code == 200
            assert "x-onx-health-proof" not in resp.headers
