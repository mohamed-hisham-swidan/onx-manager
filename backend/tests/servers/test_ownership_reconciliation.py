"""Tests for runtime ownership, diagnostics, reconciliation, crash reports, and boot signals."""

from __future__ import annotations

import json
import os
import signal
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import psutil
import pytest

from app.core.identity import IDENTITY
from app.core.persistence.db import database
from app.core.process_utils import ProcessIdentityCheck
from app.modules.health.application.queries.get_crash_reports import (
    GetServerCrashReportsHandler,
    GetServerCrashReportsQuery,
)
from app.modules.server.application.ownership_verifier import (
    OwnershipResult,
    OwnershipStatus,
    _get_process_cwd,
    _get_process_env,
    _get_process_start_time,
    verify_ownership,
)
from app.modules.server.application.queries.get_runtime_diagnostics import (
    GetServerRuntimeDiagnosticsHandler,
    GetServerRuntimeDiagnosticsQuery,
)
from app.modules.server.application.reconciliation import (
    cleanup_orphan_directory,
    reconcile_filesystem,
    reconcile_servers,
)
from app.modules.server.application.runtime_ownership import (
    ConflictInfo,
    ConflictReason,
    OwnershipSnapshot,
    RuntimeOwnershipManager,
    RuntimeResource,
    _is_minecraft_cmdline,
    _try_kill_tmux_session,
)
from app.modules.server.application.runtime_reconciliation import (
    MismatchType,
    ServerRuntimeState,
    _detect_mismatches,
    _get_server_state,
    reconcile_all_runtimes,
    reconcile_orphans,
    reconcile_server_runtime,
)
from app.modules.server.application.services.filesystem_reconciliation import (
    ActionType,
    FilesystemReconciliationService,
    PlanAction,
    ReconciliationResult,
    ScanCategory,
    ScanOutcome,
)
from app.modules.server.application.services.identity_writer import write_server_identity
from app.modules.server.application.services.jar_service import server_dir_name
from app.modules.server.application.supervisor import RuntimeSupervisor
from app.modules.server.domain.aggregate import Server, ServerStatus
from app.modules.server.domain.diagnostics import FailureCode
from app.modules.server.domain.repository import ServerRepository
from app.modules.server.domain.value_objects import (
    JavaArguments,
    LocationType,
    MemoryAllocation,
    PortNumber,
    RuntimeInfo,
    ServerDeployment,
    ServerProperties,
    ServerType,
)
from app.modules.server.infrastructure.providers.base import ServerHandle, ServerRuntimeStatus
from app.modules.server.infrastructure.providers.docker import DockerProvider
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.server.infrastructure.signal_detection import (
    check_container_liveness,
    check_crash_reports,
    check_log_markers,
    check_pid_liveness,
    matches_boot_done_regex,
    poll_boot_signals,
)
from app.modules.shared.value_objects import MinecraftVersion, ServerId
from app.modules.versioning.infrastructure.mc_slp import SlpProbeResult

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_server(
    sid: str,
    status: ServerStatus = ServerStatus.STOPPED,
    *,
    name: str | None = None,
    with_external_id: bool = True,
    pid: int | None = 100,
    port: int = 25565,
    provider: str = "local",
    root_path: Path | str | None = None,
    missing_since: datetime | None = None,
) -> Server:
    loc_type = LocationType.DOCKER if provider == "docker" else LocationType.LOCAL
    deployment = (
        ServerDeployment(
            location_type=loc_type,
            root_path=str(Path(root_path).resolve()) if isinstance(root_path, Path) else root_path,
            working_directory=".",
            startup_jar="server.jar",
        )
        if root_path is not None
        else None
    )
    s = Server.create(
        server_id=ServerId(sid),
        name=name or f"Server-{sid}",
        server_type=ServerType.VANILLA,
        minecraft_version=MinecraftVersion.parse("1.21"),
        memory=MemoryAllocation(1024, 2048),
        java_args=JavaArguments(),
        properties=ServerProperties(port=PortNumber(port)),
        deployment=deployment,
        runtime=RuntimeInfo(provider=provider),
    )
    s.collect_events()
    ext_id = f"onx-{sid}" if with_external_id else ""

    if status == ServerStatus.STARTING:
        s.start()
        s._runtime.external_id = ext_id
    elif status == ServerStatus.RUNNING:
        s.start()
        s.mark_running(pid=pid or 0, port=port, external_id=ext_id)
    elif status == ServerStatus.STOPPING:
        s.start()
        s.mark_running(pid=pid or 0, port=port, external_id=ext_id)
        s.stop()
    elif status == ServerStatus.STOPPED:
        s._status = ServerStatus.STOPPED
        if with_external_id:
            s._runtime = RuntimeInfo(provider=provider, external_id=ext_id)
    elif status == ServerStatus.CRASHED:
        s.start()
        s.mark_running(pid=0, port=port, external_id=ext_id)
        s.crash(exit_code=1)
    elif status == ServerStatus.PROVISIONING:
        s.begin_provisioning()

    if missing_since is not None:
        s._missing_since = missing_since
    s.collect_events()
    return s


def _populate_mc_dir(server_dir: Path, *, props: str = "server-port=25565\n") -> None:
    server_dir.mkdir(parents=True, exist_ok=True)
    (server_dir / "server.properties").write_text(props, encoding="utf-8")
    (server_dir / "eula.txt").write_text("eula=true\n", encoding="utf-8")
    (server_dir / "server.jar").write_bytes(b"PK fake server jar")


def _verified_ownership(*_args: object, **_kwargs: object) -> OwnershipResult:
    return OwnershipResult(status=OwnershipStatus.VERIFIED, has_marker=True, detail="marker")


def _cwd_verified_ownership(*_args: object, **_kwargs: object) -> OwnershipResult:
    return OwnershipResult(
        status=OwnershipStatus.VERIFIED,
        has_marker=False,
        cwd="/data/servers/my-server",
        cwd_matches=True,
        detail="cwd",
    )


def _mock_provider(verify_process: bool = True, tmux_pid: int | None = 100) -> MagicMock:
    p = MagicMock()
    p.provider_type = "local"
    p.verify_process = AsyncMock(return_value=verify_process)
    p.get_runtime_pid = AsyncMock(return_value=tmux_pid)
    return p


# ---------------------------------------------------------------------------
# Docker orphan_process exclusion & RuntimeDiagnostics conflict scoping / uptime
# ---------------------------------------------------------------------------


class TestDockerOwnershipAndDiagnostics:
    async def test_discover_all_ignores_java_pids_inside_onx_docker_containers(self) -> None:
        repo = MagicMock(spec_set=["get", "list", "save", "delete"])
        repo.list = AsyncMock(return_value=[])
        manager = RuntimeOwnershipManager(repo)

        with (
            patch(
                "app.modules.server.application.runtime_ownership._find_all_tmux_sessions",
                return_value=[],
            ),
            patch(
                "app.modules.server.application.runtime_ownership._find_all_java_pids",
                return_value=[7777],
            ),
            patch(
                "app.modules.server.application.runtime_ownership._find_docker_container_pids",
                return_value={7777},
            ),
            patch(
                "app.modules.server.application.runtime_ownership._get_java_cmdline",
                return_value="java -jar server.jar nogui",
            ),
            patch(
                "app.modules.server.application.runtime_ownership._is_minecraft_cmdline",
                return_value=True,
            ),
        ):
            snapshot = await manager.discover_all()

        assert snapshot.orphan_processes == []
        assert not any(c.reason == ConflictReason.ORPHAN_PROCESS for c in snapshot.conflicts)

    async def test_get_runtime_diagnostics_scopes_conflicts_to_requested_server(self) -> None:
        target_sid = "srv-diag-target"
        other_sid = "srv-diag-other"

        assert database._session_factory is not None
        async with database._session_factory() as session:
            await SQLServerRepository(session).save(
                _make_server(target_sid, ServerStatus.CREATED, name="Target")
            )
            await session.commit()

        snapshot = OwnershipSnapshot(
            timestamp=1.0,
            active_servers=[],
            orphan_tmux=[],
            orphan_processes=[],
            stale_db_records=[],
            stale_supervisors=[],
            conflicts=[
                ConflictInfo(
                    reason=ConflictReason.ORPHAN_PROCESS,
                    detail="1 orphan Minecraft processes: PIDs 9999",
                    auto_resolvable=True,
                ),
                ConflictInfo(
                    reason=ConflictReason.DUPLICATE_PORT,
                    detail=f"Port 25567 claimed by {other_sid}",
                    auto_resolvable=True,
                    affected_servers=[other_sid],
                ),
                ConflictInfo(
                    reason=ConflictReason.DUPLICATE_PID,
                    detail=f"PID 1234 conflict with {target_sid}",
                    auto_resolvable=True,
                    resource=RuntimeResource(
                        resource_type="process",
                        identifier="1234",
                        pid=1234,
                        server_id=target_sid,
                    ),
                    affected_servers=[target_sid],
                ),
            ],
        )

        with (
            patch(
                "app.modules.server.application.queries.get_runtime_diagnostics.provider_factory.get",
                return_value=_mock_provider(True, 1234),
            ),
            patch(
                "app.modules.server.application.runtime_ownership.RuntimeOwnershipManager"
            ) as mock_mgr,
        ):
            mock_mgr.return_value.discover_all = AsyncMock(return_value=snapshot)
            mock_mgr.return_value.validate_runtime = AsyncMock(return_value=MagicMock(chain=[]))
            result = await GetServerRuntimeDiagnosticsHandler().handle(
                GetServerRuntimeDiagnosticsQuery(server_id=target_sid)
            )

        conflicts = result.data["owner_conflicts"]
        assert len(conflicts) == 1
        assert conflicts[0]["reason"] == ConflictReason.DUPLICATE_PID.value
        assert target_sid in conflicts[0]["detail"]

    async def test_exited_docker_container_has_no_uptime(self) -> None:
        server = _make_server("exited", ServerStatus.RUNNING, provider="docker")
        server.runtime.start_time = 100
        provider = _mock_provider(False, None)
        provider.status = AsyncMock(return_value=ServerRuntimeStatus.EXITED_ERROR)
        provider.get_container_runtime_info = AsyncMock(
            return_value={"running": False, "state": "exited"}
        )
        with (
            patch.object(SQLServerRepository, "get", AsyncMock(return_value=server)),
            patch(
                "app.modules.server.application.queries.get_runtime_diagnostics.provider_factory.get",
                return_value=provider,
            ),
            patch(
                "app.modules.server.application.runtime_ownership._port_is_listening",
                return_value=False,
            ),
            patch("app.modules.server.application.runtime_ownership.RuntimeOwnershipManager"),
            patch.object(
                RuntimeSupervisor, "get_for", return_value=MagicMock(is_running=True, uptime=99)
            ),
        ):
            result = await GetServerRuntimeDiagnosticsHandler().handle(
                GetServerRuntimeDiagnosticsQuery(server_id="exited")
            )
        from app.api.v1.schemas.server import RuntimeDiagnosticsResponse

        assert RuntimeDiagnosticsResponse(**result.data).uptime_seconds is None and not result.alive
        assert result.data["provider_status"] == "exited" and result.data["pid"] is None

    async def test_runtime_diagnostics_uptime_sources(self) -> None:
        assert database._session_factory is not None
        s_sup = _make_server("srv-sup", ServerStatus.RUNNING, pid=1001)
        s_unsup = _make_server("srv-unsup", ServerStatus.RUNNING, pid=1002)
        s_unsup.runtime.start_time = time.time() - 50.0
        s_docker = _make_server("srv-dk-up", ServerStatus.RUNNING, pid=0)
        s_docker.runtime.start_time = None
        s_docker.runtime.running_start_time = time.time() - 120.0
        s_stopped = _make_server("srv-stop", ServerStatus.CREATED)

        async with database._session_factory() as session:
            repo = SQLServerRepository(session)
            for s in (s_sup, s_unsup, s_docker, s_stopped):
                await repo.save(s)
            await session.commit()

        mock_sup = MagicMock(
            is_running=True, uptime=123.45, last_heartbeat=time.time(), start_duration=2.5
        )
        handler = GetServerRuntimeDiagnosticsHandler()

        with (
            patch(
                "app.modules.server.application.queries.get_runtime_diagnostics.provider_factory.get",
                return_value=_mock_provider(True, 1001),
            ),
            patch(
                "app.modules.server.application.runtime_ownership.RuntimeOwnershipManager"
            ) as mock_mgr,
        ):
            mock_mgr.return_value.validate_runtime = AsyncMock(return_value=MagicMock(chain=[]))
            mock_mgr.return_value.discover_all = AsyncMock(
                return_value=OwnershipSnapshot(
                    timestamp=1.0,
                    active_servers=[],
                    orphan_tmux=[],
                    orphan_processes=[],
                    stale_db_records=[],
                    stale_supervisors=[],
                    conflicts=[],
                )
            )

            with (
                patch.object(RuntimeSupervisor, "get_for", return_value=mock_sup),
                patch.object(RuntimeSupervisor, "is_supervised", return_value=True),
            ):
                r_sup = await handler.handle(GetServerRuntimeDiagnosticsQuery(server_id="srv-sup"))
            assert r_sup.data["uptime_seconds"] == 123.45 and r_sup.data["supervised"] is True

            with (
                patch.object(RuntimeSupervisor, "get_for", return_value=None),
                patch.object(RuntimeSupervisor, "is_supervised", return_value=False),
            ):
                r_unsup = await handler.handle(
                    GetServerRuntimeDiagnosticsQuery(server_id="srv-unsup")
                )
                r_dk = await handler.handle(GetServerRuntimeDiagnosticsQuery(server_id="srv-dk-up"))
                r_stop = await handler.handle(
                    GetServerRuntimeDiagnosticsQuery(server_id="srv-stop")
                )

        assert 48.0 <= r_unsup.data["uptime_seconds"] <= 55.0
        assert 115.0 <= r_dk.data["uptime_seconds"] <= 125.0
        assert r_stop.data["uptime_seconds"] == 0.0


# ---------------------------------------------------------------------------
# OwnershipVerifier & RuntimeOwnershipManager
# ---------------------------------------------------------------------------


class TestOwnershipVerifierAndManager:
    def test_procfs_helpers_and_verify_ownership_cases(self) -> None:
        mock_file = MagicMock()
        mock_file.__enter__.return_value.read.return_value = (
            b"HOME=/root\x00PATH=/usr/bin\x00MCS_MANAGED=1\x00"
        )
        with patch("builtins.open", return_value=mock_file):
            assert _get_process_env(123)["MCS_MANAGED"] == "1"
        with (
            patch("builtins.open", side_effect=OSError),
            patch("psutil.Process", side_effect=psutil.NoSuchProcess(999)),
        ):
            assert _get_process_env(999) == {}

        with patch("os.readlink", return_value="/data/servers/my-server"):
            assert _get_process_cwd(123) == "/data/servers/my-server"
        with (
            patch("os.readlink", side_effect=OSError),
            patch("psutil.Process", side_effect=psutil.NoSuchProcess(999)),
        ):
            assert _get_process_cwd(999) is None

        fake_stat = (
            "12345 (java) S 1 100 200 34816 "
            "0 0 0 0 0 5000 6000 7000 8000 9000 10000 11000 12000 13000 14000 15000 16000"
        )
        stat_file = MagicMock()
        stat_file.__enter__.return_value.read.return_value = fake_stat
        with patch("builtins.open", return_value=stat_file):
            assert _get_process_start_time(12345) == 14000
        with (
            patch("builtins.open", side_effect=FileNotFoundError),
            patch("psutil.Process", side_effect=psutil.NoSuchProcess(99999)),
        ):
            assert _get_process_start_time(99999) is None

        # verify_ownership decision matrix
        with patch(
            "app.modules.server.application.ownership_verifier._is_pid_alive", return_value=False
        ):
            assert verify_ownership(999).status == OwnershipStatus.NOT_FOUND

        with (
            patch(
                "app.modules.server.application.ownership_verifier._is_pid_alive", return_value=True
            ),
            patch(
                "app.modules.server.application.ownership_verifier._get_process_start_time",
                return_value=50000,
            ),
        ):
            # Marker verification
            with (
                patch(
                    "app.modules.server.application.ownership_verifier._get_process_env",
                    return_value={"MCS_MANAGED": "1"},
                ),
                patch(
                    "app.modules.server.application.ownership_verifier._get_process_cwd",
                    return_value="/other",
                ),
            ):
                r_mark = verify_ownership(100, stored_start_time=50000)
                assert r_mark.status == OwnershipStatus.VERIFIED and r_mark.has_marker is True

                # Recycled PID rejected by start_time mismatch
                r_recycled = verify_ownership(100, stored_start_time=11111)
                assert r_recycled.status == OwnershipStatus.NOT_OWNED
                assert "start_time mismatch" in r_recycled.detail

            # CWD verification without marker
            with (
                patch(
                    "app.modules.server.application.ownership_verifier._get_process_env",
                    return_value={},
                ),
                patch(
                    "app.modules.server.application.ownership_verifier._get_process_cwd",
                    return_value="/data/servers/smp",
                ),
            ):
                r_cwd = verify_ownership(100, servers_data_dir="/data/servers")
                assert r_cwd.status == OwnershipStatus.VERIFIED and r_cwd.cwd_matches is True

            # Unknown when neither marker nor matching CWD
            with (
                patch(
                    "app.modules.server.application.ownership_verifier._get_process_env",
                    return_value={},
                ),
                patch(
                    "app.modules.server.application.ownership_verifier._get_process_cwd",
                    return_value="/opt/custom",
                ),
            ):
                assert verify_ownership(100, servers_data_dir="/data/servers").status == (
                    OwnershipStatus.UNKNOWN
                )

    def test_minecraft_cmdline_matcher_and_safe_tmux_kill(self) -> None:
        for ok in (
            "java -jar server.jar nogui",
            "java -Xmx2G -jar paper-1.21.jar nogui",
            "/usr/bin/java -jar fabric-server.jar",
            "java -jar spigot-1.21.jar",
            "MinecraftServer",
        ):
            assert _is_minecraft_cmdline(ok)
        for bad in ("java -jar application.jar", "python3 server.py", ""):
            assert not _is_minecraft_cmdline(bad)

        # Hostile tmux session name passed as argv list, never shell-interpolated
        hostile = "onx-uuid;rm -rf /;$(reboot)"
        with (
            patch(
                "app.modules.server.application.runtime_ownership._get_tmux_pane_pid",
                return_value=None,
            ),
            patch("subprocess.run") as mock_run,
        ):
            killed, _ = _try_kill_tmux_session(hostile)
            assert killed is True
            assert mock_run.call_args.args[0] == ["tmux", "kill-session", "-t", hostile]
            assert mock_run.call_args.kwargs.get("check") is False

        with (
            patch(
                "app.modules.server.application.runtime_ownership._get_tmux_pane_pid",
                return_value=None,
            ),
            patch("subprocess.run", side_effect=FileNotFoundError("No tmux")),
        ):
            assert _try_kill_tmux_session("onx-session")[0] is True

    async def test_discover_all_healthy_stale_orphans_and_duplicate_port(self) -> None:
        s1 = _make_server("s1", ServerStatus.RUNNING, port=25565)
        s2 = _make_server("s2", ServerStatus.RUNNING, port=25565)
        stale = _make_server("stale", ServerStatus.RUNNING, port=25566)
        repo = MagicMock(spec_set=["get", "list", "save", "delete"])
        repo.list = AsyncMock(return_value=[s1, s2, stale])
        manager = RuntimeOwnershipManager(repo)

        with (
            patch(
                "app.modules.server.application.runtime_ownership._find_all_tmux_sessions",
                return_value=[("onx-s1", 100), ("onx-s2", 200), ("onx-orphan", 999)],
            ),
            patch(
                "app.modules.server.application.runtime_ownership._find_minecraft_child_pids",
                return_value=[101],
            ),
            patch(
                "app.modules.server.application.runtime_ownership._find_all_java_pids",
                return_value=[100, 200, 101, 999, 5000, 9000],
            ),
            patch(
                "app.modules.server.application.runtime_ownership._find_docker_container_pids",
                return_value=set(),
            ),
            patch(
                "app.modules.server.application.runtime_ownership._get_java_cmdline",
                side_effect=lambda p: (
                    "java -jar server.jar nogui" if p == 5000 else "java -jar app.jar"
                ),
            ),
            patch(
                "app.modules.server.application.runtime_ownership._port_is_listening",
                return_value=True,
            ),
            patch(
                "app.modules.server.application.runtime_ownership.RuntimeSupervisor.is_supervised",
                return_value=True,
            ),
        ):
            snap = await manager.discover_all()

        assert len(snap.active_servers) == 2
        assert len(snap.stale_db_records) == 1 and snap.stale_db_records[0]["server_id"] == "stale"
        assert len(snap.orphan_tmux) == 1 and snap.orphan_tmux[0].identifier == "onx-orphan"
        assert len(snap.orphan_processes) == 1 and snap.orphan_processes[0].pid == 5000
        reasons = {c.reason for c in snap.conflicts}
        assert {
            ConflictReason.DUPLICATE_PORT,
            ConflictReason.ORPHAN_TMUX,
            ConflictReason.ORPHAN_PROCESS,
        }.issubset(reasons)

    async def test_claim_localhost_displaces_other_and_cleans_orphans(self) -> None:
        other = _make_server("other", ServerStatus.RUNNING)
        target = _make_server("s1", ServerStatus.STARTING)
        repo = MagicMock(spec_set=["get", "list", "save", "delete"])
        repo.list = AsyncMock(return_value=[other])
        repo.get = AsyncMock(side_effect=lambda sid: other if str(sid) == "other" else target)
        repo.save = AsyncMock()
        manager = RuntimeOwnershipManager(repo)

        mock_provider = MagicMock(stop=AsyncMock())
        with (
            patch(
                "app.modules.server.application.runtime_ownership._find_all_tmux_sessions",
                return_value=[("onx-other", 500), ("onx-orphan", 999)],
            ),
            patch(
                "app.modules.server.application.runtime_ownership._find_minecraft_child_pids",
                return_value=[],
            ),
            patch(
                "app.modules.server.application.runtime_ownership._find_all_java_pids",
                return_value=[500, 999, 7777],
            ),
            patch(
                "app.modules.server.application.runtime_ownership._find_docker_container_pids",
                return_value=set(),
            ),
            patch(
                "app.modules.server.application.runtime_ownership._get_java_cmdline",
                return_value="java -jar server.jar",
            ),
            patch(
                "app.modules.server.application.runtime_ownership._port_is_listening",
                return_value=False,
            ),
            patch(
                "app.modules.server.application.runtime_ownership._is_pid_alive",
                return_value=False,
            ),
            patch(
                "app.modules.server.application.runtime_ownership.RuntimeSupervisor.is_supervised",
                return_value=True,
            ),
            patch(
                "app.modules.server.application.runtime_ownership.RuntimeSupervisor.stop_for",
                AsyncMock(),
            ),
            patch(
                "app.modules.server.application.runtime_ownership.verify_ownership",
                side_effect=_cwd_verified_ownership,
            ),
            patch(
                "app.modules.server.application.runtime_ownership._try_kill_tmux_session",
                return_value=(True, "killed"),
            ),
            patch(
                "app.modules.server.application.runtime_ownership._try_kill_process",
                return_value=(True, "killed"),
            ),
            patch.object(manager._provider_factory, "get", return_value=mock_provider),
        ):
            res = await manager.claim_localhost("s1")

        assert res.success is True
        assert res.conflicts_resolved >= 3
        assert any("other" in a for a in res.actions)
        repo.save.assert_called_once()

    async def test_cleanup_orphans_and_validate_runtime(self) -> None:
        stale = _make_server("stale", ServerStatus.RUNNING)
        repo = MagicMock(spec_set=["get", "list", "save", "delete"])
        repo.list = AsyncMock(return_value=[stale])
        repo.get = AsyncMock(return_value=stale)
        repo.save = AsyncMock()
        manager = RuntimeOwnershipManager(repo)

        with (
            patch(
                "app.modules.server.application.runtime_ownership._find_all_tmux_sessions",
                return_value=[("onx-orphan", 888)],
            ),
            patch(
                "app.modules.server.application.runtime_ownership._find_minecraft_child_pids",
                return_value=[],
            ),
            patch(
                "app.modules.server.application.runtime_ownership._find_all_java_pids",
                return_value=[888, 6666],
            ),
            patch(
                "app.modules.server.application.runtime_ownership._find_docker_container_pids",
                return_value=set(),
            ),
            patch(
                "app.modules.server.application.runtime_ownership._get_java_cmdline",
                return_value="java -jar server.jar",
            ),
            patch(
                "app.modules.server.application.runtime_ownership.verify_ownership",
                side_effect=_verified_ownership,
            ),
            patch("app.modules.server.application.runtime_ownership.os.kill"),
            patch("app.modules.server.application.runtime_ownership.os.popen"),
        ):
            actions = await manager.cleanup_orphans()

        types = {a["type"] for a in actions}
        assert types == {"orphan_tmux", "orphan_process", "stale_db_record"}
        assert stale.status == ServerStatus.CRASHED

        # validate_runtime healthy vs missing tmux vs stopped
        live = _make_server("live", ServerStatus.RUNNING)
        repo.get = AsyncMock(return_value=live)
        with (
            patch(
                "app.modules.server.application.runtime_ownership._find_all_tmux_sessions",
                return_value=[("onx-live", 100)],
            ),
            patch(
                "app.modules.server.application.runtime_ownership._find_minecraft_child_pids",
                return_value=[200],
            ),
            patch(
                "app.modules.server.application.runtime_ownership._is_pid_alive",
                return_value=True,
            ),
            patch(
                "app.modules.server.application.runtime_ownership._port_is_listening",
                return_value=True,
            ),
            patch(
                "app.modules.server.application.runtime_ownership.RuntimeSupervisor.get_for",
                return_value=MagicMock(is_running=True),
            ),
        ):
            v_ok = await manager.validate_runtime("live")
        assert v_ok.healthy is True and v_ok.minecraft_ok is True

        with (
            patch(
                "app.modules.server.application.runtime_ownership._find_all_tmux_sessions",
                return_value=[],
            ),
            patch(
                "app.modules.server.application.runtime_ownership.RuntimeSupervisor.get_for",
                return_value=MagicMock(is_running=True),
            ),
        ):
            v_bad = await manager.validate_runtime("live")
        assert v_bad.healthy is False and v_bad.tmux_ok is False

        repo.get = AsyncMock(return_value=_make_server("s3", ServerStatus.STOPPED))
        v_stop = await manager.validate_runtime("s3")
        assert v_stop.healthy is False and v_stop.db_ok is False


# ---------------------------------------------------------------------------
# Server, filesystem, adopt/heal, and FX3 reconciliation
# ---------------------------------------------------------------------------


class TestReconciliationAndAdoptHeal:
    @patch.object(RuntimeSupervisor, "start_for")
    async def test_reconcile_servers_state_transitions_and_supervisor_reattach(self, watch) -> None:
        # Stopped / Created -> untouched
        repo = MagicMock(
            list=AsyncMock(
                return_value=[
                    _make_server("s1", ServerStatus.STOPPED),
                    _make_server("s2", ServerStatus.CREATED),
                ]
            ),
            save=AsyncMock(),
        )
        assert await reconcile_servers(repo) == []
        repo.save.assert_not_called()

        # RUNNING confirmed (boot-ready) vs crashed
        s_run = _make_server("s-run", ServerStatus.RUNNING)
        repo.list = AsyncMock(return_value=[s_run])
        with patch(
            "app.modules.server.application.reconciliation.provider_factory.get",
            return_value=MagicMock(
                status=AsyncMock(return_value=ServerRuntimeStatus.RUNNING),
                console=AsyncMock(
                    return_value=[
                        '[07:13:45] [Server thread/INFO]: Done (14.3s)! For help, type "help"'
                    ]
                ),
                wait_ready=AsyncMock(return_value=True),
            ),
        ):
            res = await reconcile_servers(repo)
        assert res[0]["action"] == "confirmed"
        assert watch.call_args.kwargs["watch_running"] is True

        with patch(
            "app.modules.server.application.reconciliation.provider_factory.get",
            return_value=MagicMock(status=AsyncMock(return_value=ServerRuntimeStatus.STOPPED)),
        ):
            res = await reconcile_servers(repo)
        assert res[0]["action"] == "repaired" and res[0]["new_status"] == "crashed"

        # STARTING alive loading mods stays STARTING; Done log promotes to RUNNING
        s_boot = _make_server("s-boot", ServerStatus.STARTING)
        repo.list = AsyncMock(return_value=[s_boot])
        repo.save.reset_mock()
        mod_provider = MagicMock(
            status=AsyncMock(return_value=ServerRuntimeStatus.RUNNING),
            console=AsyncMock(
                return_value=[
                    "[07:11:05] [modloading-worker-0/INFO]: "
                    "[KONKRETE] Server-side modules initialized and ready to use!"
                ]
            ),
        )
        with (
            patch(
                "app.modules.server.application.reconciliation.provider_factory.get",
                return_value=mod_provider,
            ),
            patch(
                "app.modules.versioning.infrastructure.mc_slp.probe_minecraft_slp",
                AsyncMock(return_value=SlpProbeResult(reachable=False, error="refused")),
            ),
            patch.object(RuntimeSupervisor, "get_for", return_value=None),
            patch.object(RuntimeSupervisor, "start_for") as mock_start_for,
        ):
            res = await reconcile_servers(repo)
        assert res[0]["action"] == "kept_starting" and s_boot.status == ServerStatus.STARTING
        mock_start_for.assert_called_once()

        mod_provider.console = AsyncMock(
            return_value=['[07:13:45] [Server thread/INFO]: Done (14.3s)! For help, type "help"']
        )
        with patch(
            "app.modules.server.application.reconciliation.provider_factory.get",
            return_value=mod_provider,
        ):
            res = await reconcile_servers(repo)
        assert res[0]["action"] == "corrected" and s_boot.status == ServerStatus.RUNNING

        # Stale PROVISIONING -> BROKEN and cleans directory
        s_prov = _make_server(
            "s-prov", ServerStatus.PROVISIONING, root_path="/tmp/srv-provisioning-stale"
        )
        repo.list = AsyncMock(return_value=[s_prov])
        with (
            patch(
                "app.modules.server.application.reconciliation.provider_factory.get",
                return_value=MagicMock(status=AsyncMock(return_value=ServerRuntimeStatus.STOPPED)),
            ),
            patch("app.modules.server.application.reconciliation.local_fs.delete_dir") as mock_del,
        ):
            res = await reconcile_servers(repo)
        assert s_prov.status == ServerStatus.BROKEN and res[0]["new_status"] == "broken"
        mock_del.assert_called_once_with(s_prov.deployment.server_directory())

        # CRASHED recovered when container still running and confirmed boot-ready
        s_cr = _make_server("s-cr", ServerStatus.CRASHED)
        repo.list = AsyncMock(return_value=[s_cr])
        with patch(
            "app.modules.server.application.reconciliation.provider_factory.get",
            return_value=MagicMock(
                status=AsyncMock(return_value=ServerRuntimeStatus.RUNNING),
                console=AsyncMock(
                    return_value=[
                        '[07:13:45] [Server thread/INFO]: Done (14.3s)! For help, type "help"'
                    ]
                ),
            ),
        ):
            res = await reconcile_servers(repo)
        assert res[0]["action"] == "recovered" and res[0]["new_status"] == "running"
        assert watch.call_count == 3
        assert all(call.kwargs["watch_running"] for call in watch.call_args_list)

        # STOPPING reverted to RUNNING passes port, startup_timeout, and repo_get
        s_reattach = _make_server("srv-f2", ServerStatus.STOPPING, port=25577)
        s_reattach._startup_timeout_seconds = 75
        repo.list = AsyncMock(return_value=[s_reattach])
        repo.get = AsyncMock()
        with (
            patch(
                "app.modules.server.application.reconciliation.provider_factory.get",
                return_value=MagicMock(
                    name="local", status=AsyncMock(return_value=ServerRuntimeStatus.RUNNING)
                ),
            ),
            patch.object(RuntimeSupervisor, "get_for", return_value=None),
            patch.object(RuntimeSupervisor, "start_for") as mock_reattach,
        ):
            res = await reconcile_servers(repo)
        assert res[0]["action"] == "reverted"
        kwargs = mock_reattach.call_args.kwargs
        assert kwargs["startup_timeout"] == 75.0
        assert kwargs["handle"].metadata["port"] == 25577
        with patch(
            "app.modules.server.application.reconciliation.sql_get_server", AsyncMock()
        ) as mock_sql_get:
            await kwargs["repo_get"]("srv-f2")
            mock_sql_get.assert_called_once_with("srv-f2")
        repo.get.assert_not_called()

    async def test_reconcile_filesystem_slug_raw_and_orphan_detection(self, tmp_path: Path) -> None:
        data_dir = tmp_path / "servers"
        data_dir.mkdir()
        sid = "be193e92e2aa4728a0854cad9e37cca1"
        sid2 = "ae193e92e2aa4728a0854cad9e37cca2"
        slug_dir = server_dir_name("OneBlock Reborn", sid)
        (data_dir / slug_dir).mkdir()
        (data_dir / sid2).mkdir()
        (data_dir / "no-match-aaaaaaaa").mkdir()
        (data_dir / "not-a-dir.txt").write_text("file", encoding="utf-8")

        repo = MagicMock(
            list=AsyncMock(
                return_value=[
                    _make_server(sid, ServerStatus.STOPPED, name="OneBlock Reborn"),
                    _make_server(sid2, ServerStatus.STOPPED, name="RawUUID"),
                ]
            )
        )
        with patch("app.modules.server.application.reconciliation.SERVERS_DATA_DIR", str(data_dir)):
            results = await reconcile_filesystem(repo)
        assert len(results) == 1 and results[0]["server_id"] == "no-match-aaaaaaaa"

        with patch("app.modules.server.application.reconciliation.local_fs.delete_dir") as mock_del:
            cleaned = await cleanup_orphan_directory(str(data_dir / "no-match-aaaaaaaa"))
        assert cleaned["action"] == "deleted" and cleaned["success"] is True
        mock_del.assert_called_once()

    async def test_filesystem_reconciliation_name_drift_and_placeholder_protection(
        self, tmp_path: Path
    ) -> None:
        data_dir = tmp_path / "servers"
        sid_drift = "c82221ba2c9c49d3a4c7068a6f053944"
        sid_unk = "b2c3d4e5f60718293a4b5c6d7e8f9011"
        sid_none = "a1b2c3d4e5f60718293a4b5c6d7e8f90"

        for sid, props in (
            (sid_drift, "server-name=Drifted Disk Name\nserver-port=25565\n"),
            (sid_unk, "server-name=Unknown Server\nserver-port=25565\n"),
            (sid_none, "server-port=25565\nmotd=A Minecraft Server\n"),
        ):
            d = data_dir / sid
            _populate_mc_dir(d, props=props)
            id_dir = d / ".mcsmanager"
            id_dir.mkdir()
            (id_dir / "server.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "uid": sid,
                        "created_at": "2026-08-19T00:00:00Z",
                        "manager": "mcs",
                        "schema_version": 1,
                    }
                ),
                encoding="utf-8",
            )

        s_drift = _make_server(
            sid_drift, ServerStatus.CREATED, name="Old DB Name", root_path=data_dir / sid_drift
        )
        s_unk = _make_server(
            sid_unk, ServerStatus.STOPPED, name="my smp", root_path=data_dir / sid_unk
        )
        s_none = _make_server(
            sid_none, ServerStatus.CREATED, name="Custom Name", root_path=data_dir / sid_none
        )

        repo = MagicMock(list=AsyncMock(return_value=[s_drift, s_unk, s_none]), save=AsyncMock())
        with patch(
            "app.modules.server.application.services.filesystem_reconciliation.AppSettings",
            return_value=MagicMock(servers_data_dir=str(data_dir)),
        ):
            res = await FilesystemReconciliationService(repo=repo).reconcile()

        assert res.total_updated == 0 and res.total_unchanged == 3
        assert s_drift.name == "Old DB Name"
        assert s_unk.name == "my smp"
        assert s_none.name == "Custom Name"

        # Even if a deployment update is triggered (e.g., startup_jar changed),
        # reconciliation must preserve DB servers.name and not overwrite from disk.
        s_drift.update_deployment(
            ServerDeployment(
                location_type=LocationType.LOCAL,
                root_path=str((data_dir / sid_drift).resolve()),
                working_directory=".",
                startup_jar="old-server.jar",
            )
        )
        with patch(
            "app.modules.server.application.services.filesystem_reconciliation.AppSettings",
            return_value=MagicMock(servers_data_dir=str(data_dir)),
        ):
            res2 = await FilesystemReconciliationService(repo=repo).reconcile()

        assert res2.total_updated == 1 and res2.total_unchanged == 2
        assert s_drift.name == "Old DB Name"

    async def test_adopt_heal_corrupt_duplicate_unmanaged_and_fx3_safety(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        data_dir = tmp_path / "servers"
        data_dir.mkdir()

        # 1. Missing identity with matching DB row heals without duplicate; clears missing_since
        sid_heal = "a1111111111111111111111111111111"
        dir_heal = data_dir / "heal-srv"
        _populate_mc_dir(dir_heal)
        s_heal = _make_server(
            sid_heal,
            ServerStatus.STOPPED,
            name="heal-srv",
            provider="docker",
            root_path=dir_heal,
            missing_since=datetime.now(UTC),
        )

        # 2. Corrupt identity JSON heals with original UUID
        sid_corrupt = "44444444444444444444444444444444"
        dir_corrupt = data_dir / "corrupt-srv"
        _populate_mc_dir(dir_corrupt)
        (dir_corrupt / IDENTITY.identity_dir_new).mkdir()
        (dir_corrupt / IDENTITY.identity_dir_new / IDENTITY.identity_file).write_text(
            "{not-json", encoding="utf-8"
        )
        s_corrupt = _make_server(
            sid_corrupt,
            ServerStatus.STOPPED,
            name="corrupt-srv",
            provider="docker",
            root_path=dir_corrupt,
        )

        # 3. Duplicate DB rows for same root_path deterministically adopts active Docker row
        dir_dup = data_dir / "dup-srv"
        _populate_mc_dir(dir_dup)
        sid_active = "22222222222222222222222222222222"
        sid_stale = "33333333333333333333333333333333"
        s_active = _make_server(
            sid_active, ServerStatus.RUNNING, name="Active", provider="docker", root_path=dir_dup
        )
        s_stale = _make_server(
            sid_stale, ServerStatus.STOPPED, name="Stale", provider="local", root_path=dir_dup
        )

        # 4. Unmanaged directory imports as new server
        _populate_mc_dir(data_dir / "unmanaged-srv")

        repo = MagicMock(
            list=AsyncMock(return_value=[s_heal, s_corrupt, s_stale, s_active]),
            save=AsyncMock(),
            delete=AsyncMock(),
        )
        with patch(
            "app.modules.server.application.services.filesystem_reconciliation.AppSettings",
            return_value=MagicMock(servers_data_dir=str(data_dir)),
        ):
            res = await FilesystemReconciliationService(repo=repo).reconcile()

        assert res.total_healed == 3 and res.total_imported == 1 and res.total_missing == 1
        assert s_heal.missing_since is None
        assert (
            json.loads(
                (dir_corrupt / IDENTITY.identity_dir_new / IDENTITY.identity_file).read_text(
                    encoding="utf-8"
                )
            )["server_id"]
            == sid_corrupt
        )
        assert (
            json.loads(
                (dir_dup / IDENTITY.identity_dir_new / IDENTITY.identity_file).read_text(
                    encoding="utf-8"
                )
            )["server_id"]
            == sid_active
        )

        # 5. FX3: Scan errors never delete; removed dir deletes pass 2; reappeared aborts
        fx_dir = tmp_path / "fx3_servers"
        fx_dir.mkdir()
        (fx_dir / "keep-nonempty").mkdir()
        err_dir = fx_dir / "err-srv"
        err_dir.mkdir()
        sid_err = "b1111111111111111111111111111111"
        write_server_identity(err_dir, uid=sid_err, provider="local")
        s_err = _make_server(sid_err, ServerStatus.STOPPED, name="err", root_path=err_dir)

        repo_err = MagicMock(
            list=AsyncMock(return_value=[s_err]), save=AsyncMock(), delete=AsyncMock()
        )
        svc_err = FilesystemReconciliationService(repo=repo_err)
        failed_scan = ScanOutcome(
            scanned=None,
            category=ScanCategory.SCAN_FAILED,
            is_minecraft=False,
            is_broken=False,
            broken_reasons=[],
            scan_error="Permission denied",
        )
        with (
            patch(
                "app.modules.server.application.services.filesystem_reconciliation.AppSettings",
                return_value=MagicMock(servers_data_dir=str(fx_dir)),
            ),
            patch.object(svc_err, "_detect_single", return_value=failed_scan),
        ):
            for _ in range(2):
                r = await svc_err.reconcile()
                assert r.total_missing == 0 and r.total_deleted == 0
        repo_err.delete.assert_not_called()

        # Truly removed directory: missing on pass 1, deleted on pass 2
        sid_gone = "b3333333333333333333333333333333"
        s_gone = _make_server(
            sid_gone, ServerStatus.STOPPED, name="gone", root_path=fx_dir / "gone"
        )
        repo_gone = MagicMock(
            list=AsyncMock(return_value=[s_gone]), save=AsyncMock(), delete=AsyncMock()
        )
        svc_gone = FilesystemReconciliationService(repo=repo_gone)
        with patch(
            "app.modules.server.application.services.filesystem_reconciliation.AppSettings",
            return_value=MagicMock(servers_data_dir=str(fx_dir)),
        ):
            r1 = await svc_gone.reconcile()
            assert r1.total_missing == 1 and r1.total_deleted == 0
            r2 = await svc_gone.reconcile()
            assert r2.total_deleted == 1
        repo_gone.delete.assert_awaited_once_with(s_gone.id)

        # Delete aborts if directory reappears at execution time
        reappeared = fx_dir / "reappeared"
        reappeared.mkdir()
        s_re = _make_server(
            "b4444444444444444444444444444444",
            ServerStatus.STOPPED,
            root_path=reappeared,
            missing_since=datetime.now(UTC),
        )
        repo_re = MagicMock(delete=AsyncMock())
        res_re = ReconciliationResult()
        await FilesystemReconciliationService(repo=repo_re)._handle_delete(
            PlanAction(action=ActionType.DELETE, db_server=s_re), res_re
        )
        assert res_re.total_deleted == 0
        repo_re.delete.assert_not_called()

        # Relative root_path normalized while preserving LocationType.DOCKER
        monkeypatch.chdir(tmp_path)
        rel_data = Path("rel_data") / "servers"
        adv_dir = (tmp_path / rel_data / "adv-srv").resolve()
        _populate_mc_dir(adv_dir)
        sid_adv = "b5555555555555555555555555555555"
        write_server_identity(adv_dir, uid=sid_adv, provider="docker")
        s_adv = _make_server(sid_adv, ServerStatus.STOPPED, name="adv-srv", root_path=adv_dir)
        s_adv.update_deployment(
            ServerDeployment(
                location_type=LocationType.DOCKER,
                root_path="rel_data/servers/adv-srv",
                working_directory=".",
                startup_jar="server.jar",
            )
        )
        repo_adv = MagicMock(
            list=AsyncMock(return_value=[s_adv]), save=AsyncMock(), delete=AsyncMock()
        )
        with patch(
            "app.modules.server.application.services.filesystem_reconciliation.AppSettings",
            return_value=MagicMock(servers_data_dir=str(rel_data)),
        ):
            await FilesystemReconciliationService(repo=repo_adv).reconcile()
        assert os.path.isabs(s_adv.deployment.root_path)
        assert s_adv.deployment.location_type == LocationType.DOCKER

    async def test_handle_delete_tears_down_exposures_before_repo_delete(
        self, tmp_path: Path
    ) -> None:
        sid = "c6666666666666666666666666666666"
        gone = _make_server(
            sid, ServerStatus.STOPPED, name="gone-teardown", root_path=tmp_path / "gone-teardown"
        )
        order: list[str] = []

        async def _fake_delete(server_id) -> None:  # type: ignore[no-untyped-def]
            order.append(f"repo-delete:{server_id}")

        repo = MagicMock(delete=AsyncMock(side_effect=_fake_delete))
        res = ReconciliationResult()
        with patch(
            "app.modules.exposure.application.commands.teardown_server_routes",
            new_callable=AsyncMock,
        ) as mock_teardown:

            async def _record_teardown(server_id: str) -> None:
                order.append(f"teardown:{server_id}")

            mock_teardown.side_effect = _record_teardown
            await FilesystemReconciliationService(repo=repo)._handle_delete(
                PlanAction(action=ActionType.DELETE, db_server=gone), res
            )

        mock_teardown.assert_awaited_once_with(sid)
        assert order == [f"teardown:{sid}", f"repo-delete:{gone.id}"]


# ---------------------------------------------------------------------------
# Runtime reconciliation, orphan cleanup scoping & grace window
# ---------------------------------------------------------------------------


class TestRuntimeReconciliationAndGraceWindow:
    async def test_reconcile_server_runtime_and_batch_filtering(self) -> None:
        # Healthy running
        s1 = _make_server("s1", ServerStatus.RUNNING)
        repo = MagicMock(spec_set=["get", "list", "save", "delete"])
        repo.save = AsyncMock()
        with (
            patch(
                "app.modules.server.application.runtime_reconciliation.provider_factory.get",
                return_value=_mock_provider(True, 100),
            ),
            patch(
                "app.modules.server.application.runtime_reconciliation.platform_pid_alive",
                return_value=True,
            ),
            patch(
                "app.modules.server.application.runtime_reconciliation.RuntimeSupervisor.get_for",
                return_value=MagicMock(is_running=True),
            ),
        ):
            out = await reconcile_server_runtime(s1, repo)
        assert out.mismatches == [] and out.repaired is False

        # Running with missing tmux + no supervisor -> transitions to CRASHED
        s2 = _make_server("s2", ServerStatus.RUNNING)
        with (
            patch(
                "app.modules.server.application.runtime_reconciliation.provider_factory.get",
                return_value=_mock_provider(False, None),
            ),
            patch(
                "app.modules.server.application.runtime_reconciliation.RuntimeSupervisor.get_for",
                return_value=None,
            ),
        ):
            out2 = await reconcile_server_runtime(s2, repo)
        assert out2.repaired is True and s2.status == ServerStatus.CRASHED

        # Starting with live PID & listening port -> promoted to RUNNING
        s3 = _make_server("s3", ServerStatus.STARTING, pid=None)
        with (
            patch(
                "app.modules.server.application.runtime_reconciliation.provider_factory.get",
                return_value=_mock_provider(True, 200),
            ),
            patch(
                "app.modules.server.application.runtime_reconciliation.platform_pid_alive",
                return_value=True,
            ),
            patch(
                "app.modules.server.application.runtime_reconciliation._port_is_listening",
                return_value=True,
            ),
            patch(
                "app.modules.server.application.runtime_reconciliation.RuntimeSupervisor.get_for",
                return_value=None,
            ),
            patch.object(RuntimeSupervisor, "start_for") as watch,
        ):
            out3 = await reconcile_server_runtime(s3, repo)
            assert watch.call_args.kwargs["watch_running"] is True
            repaired = await reconcile_server_runtime(s3, repo)
            assert repaired.repaired and watch.call_count == 2
        assert out3.repaired is True and s3.status == ServerStatus.RUNNING

        # Unknown provider reports error; non-active statuses are no-ops
        s_bad_prov = _make_server("s-prov", ServerStatus.RUNNING)
        s_bad_prov._runtime = RuntimeInfo(status="running", provider="nonexistent")
        err_out = await reconcile_server_runtime(s_bad_prov, repo)
        assert "provider" in (err_out.error or "").lower()

        for st in (ServerStatus.CREATED, ServerStatus.STOPPED, ServerStatus.CRASHED):
            o = await reconcile_server_runtime(_make_server(f"st-{st.value}", st), repo)
            assert o.repaired is False and o.mismatches == []

        # server_ids filter
        b1, b2 = _make_server("b1", ServerStatus.RUNNING), _make_server("b2", ServerStatus.RUNNING)
        repo.get = AsyncMock(side_effect=lambda sid: b1 if str(sid) == "b1" else b2)
        with (
            patch(
                "app.modules.server.application.runtime_reconciliation.provider_factory.get",
                return_value=_mock_provider(True, 100),
            ),
            patch(
                "app.modules.server.application.runtime_reconciliation.platform_pid_alive",
                return_value=True,
            ),
            patch(
                "app.modules.server.application.runtime_reconciliation.RuntimeSupervisor.get_for",
                return_value=MagicMock(is_running=True),
            ),
        ):
            filtered = await reconcile_all_runtimes(repo, server_ids=["b1"])
        assert [str(o.server_id) for o in filtered] == ["b1"]

    async def test_reconcile_orphans_ownership_scoping_and_fail_closed(self) -> None:
        with patch(
            "app.modules.server.application.runtime_reconciliation.verify_process_identity",
            return_value=ProcessIdentityCheck(verified=True, reason="mocked"),
        ):
            # Skips non-owned tmux & java in project scope; kills owned and logs KILL_DECISION
            with (
                patch(
                    "app.modules.server.application.runtime_reconciliation._find_all_tmux_sessions",
                    return_value=["onx-untracked"],
                ),
                patch(
                    "app.modules.server.application.runtime_reconciliation._get_tmux_pid",
                    return_value=99999,
                ),
                patch(
                    "app.modules.server.application.runtime_reconciliation._is_project_owned_process",
                    return_value=False,
                ),
                patch("app.modules.server.application.runtime_reconciliation.os.kill") as mock_kill,
                patch("app.modules.server.application.runtime_reconciliation.os.popen"),
                patch(
                    "app.modules.server.application.runtime_reconciliation._find_all_java_pids",
                    return_value=[8888],
                ),
                patch(
                    "app.modules.server.application.runtime_reconciliation._is_minecraft_java_pid",
                    return_value=True,
                ),
            ):
                actions = await reconcile_orphans()
            assert len(actions) == 1 and actions[0]["type"] == "orphan_tmux_skipped"
            mock_kill.assert_not_called()

            # Ownership check exception fails closed (skips without killing)
            with (
                patch(
                    "app.modules.server.application.runtime_reconciliation._find_all_tmux_sessions",
                    return_value=["onx-err"],
                ),
                patch(
                    "app.modules.server.application.runtime_reconciliation._get_tmux_pid",
                    return_value=1234,
                ),
                patch(
                    "app.modules.server.application.runtime_reconciliation."
                    "_is_project_owned_process",
                    side_effect=PermissionError("denied"),
                ),
                patch("app.modules.server.application.runtime_reconciliation.os.kill") as mk2,
                patch("app.modules.server.application.runtime_reconciliation.os.popen"),
                patch(
                    "app.modules.server.application.runtime_reconciliation._find_all_java_pids",
                    return_value=[],
                ),
            ):
                actions_err = await reconcile_orphans()
            assert actions_err[0]["type"] == "orphan_tmux_skipped"
            mk2.assert_not_called()

            # Repository error aborts without killing anything
            bad_repo = AsyncMock(spec=ServerRepository)
            bad_repo.list = AsyncMock(side_effect=RuntimeError("DB down"))
            with (
                patch(
                    "app.modules.server.application.runtime_reconciliation._find_all_tmux_sessions",
                    return_value=["onx-potential"],
                ),
                patch(
                    "app.modules.server.application.runtime_reconciliation._get_tmux_pid",
                    return_value=1234,
                ),
                patch(
                    "app.modules.server.application.runtime_reconciliation."
                    "_is_project_owned_process",
                    return_value=True,
                ),
                patch("app.modules.server.application.runtime_reconciliation.os.kill") as mk3,
                patch(
                    "app.modules.server.application.runtime_reconciliation.platform_force_kill"
                ) as mock_fk,
                patch(
                    "app.modules.server.application.runtime_reconciliation._find_all_java_pids",
                    return_value=[9999],
                ),
                patch(
                    "app.modules.server.application.runtime_reconciliation._is_minecraft_java_pid",
                    return_value=True,
                ),
            ):
                assert await reconcile_orphans(bad_repo) == []
            mk3.assert_not_called()
            mock_fk.assert_not_called()

            # Protects active external_id & PID while killing actual orphan and logging decision
            running = _make_server("srv-live", ServerStatus.RUNNING)
            running._runtime = RuntimeInfo(status="running", pid=7777, external_id="custom-sess")
            ok_repo = AsyncMock(spec=ServerRepository)
            ok_repo.list = AsyncMock(side_effect=[[running], []])
            with (
                patch(
                    "app.modules.server.application.runtime_reconciliation._find_all_tmux_sessions",
                    return_value=["custom-sess", "onx-actual-orphan"],
                ),
                patch(
                    "app.modules.server.application.runtime_reconciliation._get_tmux_pid",
                    return_value=5555,
                ),
                patch(
                    "app.modules.server.application.runtime_reconciliation."
                    "_is_project_owned_process",
                    return_value=True,
                ),
                patch("app.modules.server.application.runtime_reconciliation.os.kill") as mk4,
                patch("app.modules.server.application.runtime_reconciliation.os.popen"),
                patch("app.modules.server.application.runtime_reconciliation.subprocess.run"),
                patch(
                    "app.modules.server.application.runtime_reconciliation._find_all_java_pids",
                    return_value=[7777, 9999],
                ),
                patch(
                    "app.modules.server.application.runtime_reconciliation._is_minecraft_java_pid",
                    return_value=True,
                ),
                patch(
                    "app.modules.server.application.runtime_reconciliation.logger.info"
                ) as mock_log,
            ):
                res = await reconcile_orphans(ok_repo)
            assert {a["type"] for a in res} == {"orphan_tmux", "orphan_java"}
            mk4.assert_any_call(5555, signal.SIGTERM)
            mk4.assert_any_call(9999, signal.SIGTERM)
            assert any("KILL_DECISION" in str(c.args) for c in mock_log.call_args_list)

    async def test_grace_window_and_docker_starting_mod_loading_protection(self) -> None:
        # Fresh STARTING not promoted until boot_ready/port_listening
        assert (
            _detect_mismatches(
                ServerRuntimeState(
                    server_id="s1",
                    server_name="S1",
                    db_status=ServerStatus.STARTING,
                    has_supervisor=False,
                    supervisor_running=False,
                    has_tmux=True,
                    tmux_pid=1001,
                    pid_alive=True,
                    port_listening=False,
                    boot_ready=False,
                    start_age_seconds=15.0,
                )
            )
            == []
        )

        # RUNNING with tmux dead: inside grace vs past grace vs None fail-safe vs custom grace
        def _run_state(age: float | None, pid_alive: bool = False) -> ServerRuntimeState:
            return ServerRuntimeState(
                server_id="s1",
                server_name="S1",
                db_status=ServerStatus.RUNNING,
                has_supervisor=True,
                supervisor_running=True,
                has_tmux=False,
                tmux_pid=None,
                pid_alive=pid_alive,
                running_age_seconds=age,
            )

        assert MismatchType.DB_RUNNING_NO_TMUX not in {
            m.mismatch_type for m in _detect_mismatches(_run_state(100.0, pid_alive=True))
        }
        assert MismatchType.DB_RUNNING_NO_TMUX not in {
            m.mismatch_type for m in _detect_mismatches(_run_state(10.0))
        }
        assert MismatchType.DB_RUNNING_NO_TMUX in {
            m.mismatch_type for m in _detect_mismatches(_run_state(45.0))
        }
        assert MismatchType.DB_RUNNING_NO_TMUX in {
            m.mismatch_type for m in _detect_mismatches(_run_state(None))
        }
        with patch(
            "app.modules.server.application.runtime_reconciliation._get_post_running_grace_seconds",
            return_value=50.0,
        ):
            assert MismatchType.DB_RUNNING_NO_TMUX not in {
                m.mismatch_type for m in _detect_mismatches(_run_state(40.0))
            }

        # Docker STARTING container loading mods is NOT promoted even if docker-proxy opens port
        s_dk = _make_server("s-dk-boot", ServerStatus.STARTING, provider="docker", pid=None)
        repo = MagicMock(spec_set=["get", "list", "save", "delete"])
        repo.save = AsyncMock()
        dk_prov = MagicMock(
            name="docker",
            provider_type="docker",
            verify_process=AsyncMock(return_value=True),
            get_runtime_pid=AsyncMock(return_value=4242),
            get_address=AsyncMock(return_value="172.17.0.9"),
            console=AsyncMock(
                return_value=[
                    "[07:11:05] [modloading-worker-0/INFO]: "
                    "[KONKRETE] Server-side modules initialized and ready to use!"
                ]
            ),
        )
        with (
            patch(
                "app.modules.server.application.runtime_reconciliation.provider_factory.get",
                return_value=dk_prov,
            ),
            patch(
                "app.modules.server.application.runtime_reconciliation._port_is_listening",
                return_value=True,
            ),
            patch(
                "app.modules.server.application.runtime_reconciliation.RuntimeSupervisor.get_for",
                return_value=None,
            ),
            patch(
                "app.modules.versioning.infrastructure.mc_slp.probe_minecraft_slp",
                AsyncMock(return_value=SlpProbeResult(reachable=False, error="EOF")),
            ),
        ):
            outcome = await reconcile_server_runtime(s_dk, repo)
        assert outcome.repaired is False and s_dk.status == ServerStatus.STARTING

        # _get_server_state age computation
        now_ts = 1700000100
        s_age = _make_server("s-age", ServerStatus.RUNNING)
        s_age._runtime = RuntimeInfo(
            status="running", start_time=now_ts - 50, running_start_time=float(now_ts - 40)
        )
        with patch(
            "app.modules.server.application.runtime_reconciliation.time.time",
            return_value=float(now_ts),
        ):
            st = await _get_server_state(s_age, _mock_provider(False, None))
        assert st.running_age_seconds == pytest.approx(40.0, 0.1)


# ---------------------------------------------------------------------------
# Crash reports & boot signal detection
# ---------------------------------------------------------------------------


class TestCrashReportsAndBootSignals:
    async def test_get_crash_reports_scans_blamed_mod_and_handles_empty(
        self, tmp_path: Path
    ) -> None:
        assert database._session_factory is not None
        crashed_dir = tmp_path / "srv_crashed"
        (crashed_dir / "crash-reports").mkdir(parents=True)
        (crashed_dir / "crash-reports" / "crash-2026-09-14_01.00.00-server.txt").write_text(
            "---- Minecraft Crash Report ----\n"
            "Time: 2026-09-14 01:00:00 UTC\n"
            "Description: Exception in server tick loop\n\n"
            "net.minecraftforge.fml.ModLoadingException: Mod biomesoplenty (id biomesoplenty) "
            "encountered an error during common_setup\n"
            "\tat net.minecraftforge.fml.ModLoader.load(ModLoader.java:50)\n",
            encoding="utf-8",
        )
        clean_dir = tmp_path / "srv_clean"
        clean_dir.mkdir()

        async with database._session_factory() as session:
            repo = SQLServerRepository(session)
            await repo.save(
                _make_server("srv-crash-1", ServerStatus.STOPPED, root_path=crashed_dir)
            )
            await repo.save(_make_server("srv-clean-1", ServerStatus.STOPPED, root_path=clean_dir))
            await session.commit()

        handler = GetServerCrashReportsHandler()
        reports = await handler.handle(GetServerCrashReportsQuery(server_id="srv-crash-1"))
        assert len(reports) == 1
        assert reports[0].failure_code == FailureCode.MOD_CRASH.value
        assert reports[0].blamed_mod == "biomesoplenty"
        assert "ModLoadingException" in reports[0].stack_trace_snippet

        assert await handler.handle(GetServerCrashReportsQuery(server_id="srv-clean-1")) == []

    def test_boot_done_regex_rejects_mod_false_positives_and_matches_genuine(self) -> None:
        false_positives = [
            "[07:11:05] [modloading-worker-0/INFO] [de.ke.ko.Konkrete/]: "
            "[KONKRETE] Server-side modules initialized and ready to use!",
            "[07:11:38] [modloading-worker-0/INFO] [co.pi.pi.Pixelmon/]: "
            "Started the async storage scheduler.",
            "[07:11:20] [modloading-worker-0/INFO] [SomeMod/]: Done (1.2s)!",
            "[07:11:21] [Server thread/INFO]: Done (loading 42 recipes)",
            "[07:11:22] [Server thread/INFO]: [SomeMod] Done (1.2s)!",
            "12:34:56 [INFO] Listening on /0.0.0.0:25577",
        ]
        for ln in false_positives:
            assert matches_boot_done_regex(ln) is False
            assert check_log_markers(ln, use_strict_done_regex=True) is False

        genuine = [
            "[07:13:45] [Server thread/INFO] [net.minecraft.server.dedicated.DedicatedServer/]: "
            'Done (142.345s)! For help, type "help"',
            '[12:34:56 INFO]: Done (42.123s)! For help, type "help"',
            "[00:00:01 INFO]: Done (1.23s)!",
        ]
        for ln in genuine:
            assert matches_boot_done_regex(ln) is True
            assert check_log_markers(ln, use_strict_done_regex=True) is True

    @pytest.mark.allow_real_signals
    async def test_signal_detection_liveness_crash_since_and_poll_outcomes(
        self, tmp_path: Path
    ) -> None:
        # Container & PID liveness
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="true\n")
            assert await check_container_liveness("c1") is True
            mock_run.return_value = MagicMock(returncode=0, stdout="false\n")
            assert await check_container_liveness("c1") is False
        assert await check_container_liveness("") is False
        assert await check_pid_liveness(0) is False
        assert await check_pid_liveness(os.getpid()) is True

        # Crash reports since filter
        crash_dir = tmp_path / "crash-reports"
        crash_dir.mkdir()
        crash_file = crash_dir / "crash-2026-09-23_12.00.00-server.txt"
        crash_file.write_text(
            "---- Minecraft Crash Report ----\nDescription: Exception in server tick loop\n",
            encoding="utf-8",
        )
        old = datetime.now(UTC) - timedelta(hours=1)
        os.utime(crash_file, (old.timestamp(), old.timestamp()))
        assert check_crash_reports(crash_dir, since=datetime.now(UTC))[0] is False
        assert check_crash_reports(crash_dir, since=old - timedelta(seconds=1))[0] is True

        # poll_boot_signals: marker ok, stale latest.log ignored, fresh accepted, fail cases
        calls = 0

        async def _logs() -> list[str]:
            nonlocal calls
            calls += 1
            return ["[INFO] Done (5.0s)!"] if calls >= 2 else ["[INFO] Loading..."]

        assert (await poll_boot_signals(timeout=2.0, poll_interval=0.005, get_logs=_logs)).passed

        stale_log = tmp_path / "logs" / "latest.log"
        stale_log.parent.mkdir()
        stale_log.write_text("[INFO] Done (1.0s)!\n", encoding="utf-8")
        os.utime(stale_log, (old.timestamp(), old.timestamp()))
        r_stale = await poll_boot_signals(
            timeout=0.02,
            poll_interval=0.005,
            log_path=stale_log,
            log_since=datetime.now(UTC),
            get_logs_since=AsyncMock(return_value=["[INFO] Loading..."]),
        )
        assert r_stale.passed is False

        assert (
            await poll_boot_signals(
                timeout=0.05,
                poll_interval=0.005,
                log_path=stale_log,
                log_since=old - timedelta(minutes=1),
            )
        ).passed is True

        assert (
            await poll_boot_signals(
                timeout=0.02,
                poll_interval=0.005,
                log_since=datetime.now(UTC),
                get_logs=AsyncMock(return_value=["[INFO] Done (1.0s)!"]),
            )
        ).passed is False

        r_dead = await poll_boot_signals(
            timeout=2.0,
            poll_interval=0.005,
            liveness_check=AsyncMock(return_value=False),
            get_logs=AsyncMock(return_value=["[INFO] Loading..."]),
        )
        assert r_dead.passed is False and "terminated unexpectedly" in (r_dead.failure_reason or "")

        r_crash = await poll_boot_signals(timeout=2.0, poll_interval=0.005, crash_dir=crash_dir)
        assert r_crash.passed is False and "Server crashed during boot" in (
            r_crash.failure_reason or ""
        )

        # DockerProvider.wait_ready ignores modloading false positives
        provider = DockerProvider()
        handle = ServerHandle(
            provider="docker",
            server_id="test-nf",
            external_id="onx-test-nf",
            metadata={"root_path": str(tmp_path)},
        )
        mod_logs = (
            "[07:11:05] [modloading-worker-0/INFO]: "
            "[KONKRETE] Server-side modules initialized and ready to use!\n"
            "[07:11:20] [modloading-worker-0/INFO]: Done (loading 42 recipes)"
        )

        async def _dk(*args: object) -> tuple[int, str]:
            if "logs" in args:
                return (0, mod_logs)
            return (0, "running 0 false\n")

        with patch.object(provider, "_docker_command", side_effect=_dk):
            assert await provider.wait_ready("test-nf", handle=handle, timeout=0.03) is False
