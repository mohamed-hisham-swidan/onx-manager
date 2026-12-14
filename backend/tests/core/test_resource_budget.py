"""Host resource budget, preflight probe, process utils, and signal safety guard tests."""

from __future__ import annotations

import ast
import json
import os
import signal
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core import resource_budget as rb_mod
from app.core.config import AppSettings
from app.core.event_bus import EventBus
from app.core.exceptions import (
    InsufficientHostResourcesError,
    InsufficientResourcesError,
)
from app.core.persistence.db import database
from app.core.process_utils import (
    PROCESS_QUERY_LIMITED_INFORMATION,
    STILL_ACTIVE,
    _windows_pid_alive,
    platform_kill_process_tree_sync,
    platform_pid_alive,
)
from app.core.resource_budget import ResourceBudgetService
from app.core.settings_store import update_settings
from app.modules.server.application.commands.create_server import (
    CreateServerCommand,
    CreateServerHandler,
)
from app.modules.server.application.commands.start_server import (
    StartServerCommand,
    StartServerHandler,
)
from app.modules.server.domain.value_objects import LocationType, ServerDeployment
from app.modules.server.infrastructure.models import ServerModel
from app.modules.server.infrastructure.providers.base import ServerRuntimeStatus
from app.modules.server.infrastructure.providers.docker import DockerProvider
from app.modules.versioning.application.scheduling.admission import admit_branch_runtime
from app.modules.versioning.infrastructure.branch_runtime_service import (
    build_branch_docker_create_args,
    reconcile_stale_branch_runtimes,
)
from app.modules.versioning.infrastructure.models import (
    ServerBranchModel,
    ServerCommitModel,
    ServerRuntimeModel,
)
from app.modules.versioning.infrastructure.port_allocator import HostPortSet
from app.modules.versioning.infrastructure.resource_probe import ResourcePreflightProbe
from tests.conftest import _ORIGINAL_OS_KILL
from tests.helpers import BACKEND_DIR, open_test_client, seed_owner_header


async def test_connectivity(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.main import _probe_internet

    monkeypatch.setenv("ONX_CONNECTIVITY_DISABLED", "1")
    with patch("app.main.aiohttp.ClientSession") as session:
        assert not await _probe_internet()
        session.assert_not_called()

    headers = await seed_owner_header("owner-1")
    path = "/api/v1/system/connectivity"
    async with open_test_client() as client:
        with patch("app.main._probe_internet", side_effect=[True, False]) as probe:
            first = (await client.get(path, headers=headers)).json()
            assert first["online"] is True
            assert first["latency_ms"] >= 0
            assert datetime.fromisoformat(first["checked_at"]).tzinfo is not None
            assert (await client.get(path, headers=headers)).json() == first
            probe.assert_awaited_once()
            refreshed = (await client.get(f"{path}?refresh=true", headers=headers)).json()
            assert refreshed["online"] is False
            assert refreshed["latency_ms"] is None
            assert (await client.get(path, headers=headers)).json() == refreshed
            assert probe.await_count == 2


# ── ResourceBudgetService, admission, and Docker resource caps ──────────────


class TestOsReserveAndCgroupDetection:
    def test_local_vs_vps_reserve_policies_and_overrides(self) -> None:
        local_ram, local_cpu = ResourceBudgetService.compute_os_reserve(16384, 8.0, "local")
        vps_ram, vps_cpu = ResourceBudgetService.compute_os_reserve(16384, 8.0, "vps")
        assert (local_ram, local_cpu) == (4096, 2.0)
        assert (vps_ram, vps_cpu) == (2457, 0.8)

        # Small 4 GB host caps reserve cleanly at 60% instead of starving
        small_local_ram, _ = ResourceBudgetService.compute_os_reserve(4096, 4.0, "local")
        small_vps_ram, _ = ResourceBudgetService.compute_os_reserve(4096, 4.0, "vps")
        assert (small_local_ram, small_vps_ram) == (2457, 1024)

        ovr_ram, ovr_cpu = ResourceBudgetService.compute_os_reserve(
            16384, 8.0, "local", ram_override_mb=6144, cpu_override=3.0
        )
        assert (ovr_ram, ovr_cpu) == (6144, 3.0)

    def test_cgroup_limits_cap_host_capacity(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "psutil.virtual_memory", lambda: SimpleNamespace(total=64 * 1024 * 1024 * 1024)
        )
        monkeypatch.setattr("os.cpu_count", lambda: 16)
        monkeypatch.setattr("os.name", "posix")
        monkeypatch.setattr(rb_mod, "_read_cgroup_memory_limit_mb", lambda: 8192)
        monkeypatch.setattr(rb_mod, "_read_cgroup_cpu_limit", lambda: 4.0)

        assert ResourceBudgetService.detect_host_capacity() == (8192, 4.0)


@pytest.mark.asyncio
class TestHostBudgetAdmissionAndApi:
    @pytest.fixture
    def host_10gb_local(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
        monkeypatch.setenv("ONX_DEPLOYMENT_PROFILE", "local")
        monkeypatch.setattr(
            "psutil.virtual_memory",
            lambda: SimpleNamespace(total=10240 * 1024 * 1024),  # 10 GB -> 4096 reserve
        )
        monkeypatch.setattr("os.cpu_count", lambda: 8)
        monkeypatch.setattr(rb_mod, "_read_cgroup_memory_limit_mb", lambda: None)
        monkeypatch.setattr(rb_mod, "_read_cgroup_cpu_limit", lambda: None)

    async def test_endpoint_counts_servers_and_branch_runtimes(
        self,
        host_10gb_local: None,  # noqa: ARG002
    ) -> None:
        async with database._session_factory() as session:
            session.add_all(
                [
                    ServerModel(
                        id="srv-run",
                        name="Survival",
                        server_type="paper",
                        minecraft_version="1.21",
                        memory_min_mb=1024,
                        memory_max_mb=3072,
                        cpu_cores=2,
                        status="running",
                    ),
                    ServerModel(
                        id="srv-stop",
                        name="Stopped One",
                        server_type="vanilla",
                        minecraft_version="1.21",
                        memory_min_mb=1024,
                        memory_max_mb=4096,
                        cpu_cores=4,
                        status="stopped",
                    ),
                    ServerModel(
                        id="srv-adv",
                        name="Modded Dev",
                        server_type="fabric",
                        minecraft_version="1.21",
                        memory_min_mb=1024,
                        memory_max_mb=2048,
                        cpu_cores=2,
                        status="stopped",
                        mode="advanced",
                    ),
                ]
            )
            await session.flush()
            session.add(
                ServerCommitModel(id="c-1", server_id="srv-adv", message="init", manifest_json={})
            )
            await session.flush()
            session.add(
                ServerRuntimeModel(
                    id="rt-1",
                    server_id="srv-adv",
                    commit_id="c-1",
                    branch_name="exp-feature",
                    status="running",
                )
            )
            await session.commit()

        headers = await seed_owner_header("owner-1")
        async with open_test_client() as client:
            res = await client.get("/api/v1/monitoring/host-resources", headers=headers)
            assert res.status_code == 200
            data = res.json()
            assert data["total_ram_mb"] == 10240
            assert data["os_reserve_ram_mb"] == 4096
            assert data["allocatable_ram_mb"] == 6144
            assert data["allocated_ram_mb"] == 5120
            assert data["available_ram_mb"] == 1024
            assert data["allocated_cpus"] == 4.0
            assert data["profile"] == "local"
            assert {item["kind"] for item in data["allocations"]} == {"server", "branch_runtime"}

            patch_res = await client.patch(
                "/api/v1/settings",
                json={"host_ram_reserve_mb": 5120, "host_cpu_reserve": 3.0},
                headers=headers,
            )
            assert patch_res.status_code == 200
            res2 = await client.get("/api/v1/monitoring/host-resources", headers=headers)
            assert res2.json()["os_reserve_ram_mb"] == 5120
            assert res2.json()["available_ram_mb"] == 0
            update_settings({"host_ram_reserve_mb": 0, "host_cpu_reserve": 0.0})

    async def test_get_budget_telemetry_and_disk_probe_fail_safe(
        self,
        host_10gb_local: None,  # noqa: ARG002
    ) -> None:
        fake_usage = SimpleNamespace(total=1000, used=400, free=600)
        fake_vm = SimpleNamespace(total=10240 * 1024 * 1024, used=2048 * 1024 * 1024)
        async with database._session_factory() as session:
            with (
                patch.object(rb_mod.shutil, "disk_usage", return_value=fake_usage),
                patch.object(rb_mod.psutil, "cpu_percent", return_value=12.34),
                patch.object(rb_mod.psutil, "virtual_memory", return_value=fake_vm),
            ):
                data = (await ResourceBudgetService.get_budget(session)).to_dict()

        assert data["disk_path"] is not None
        assert (data["disk_total_bytes"], data["disk_used_bytes"], data["disk_free_bytes"]) == (
            1000,
            400,
            600,
        )
        assert data["host_cpu_percent"] == 12.3
        assert data["host_ram_used_mb"] == 2048

        async with database._session_factory() as session:
            with patch.object(rb_mod.shutil, "disk_usage", side_effect=OSError("boom")):
                budget = await ResourceBudgetService.get_budget(session)
        assert budget.disk_path is None and budget.disk_total_bytes is None

    @pytest.mark.usefixtures("host_10gb_local")
    async def test_create_start_and_branch_admission_enforce_budget(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            "app.modules.versioning.infrastructure.port_allocator._observe_docker_published_bindings",
            lambda *_args: set(),
        )
        monkeypatch.setattr(
            DockerProvider, "status", AsyncMock(return_value=ServerRuntimeStatus.STOPPED)
        )
        bus = EventBus()
        with pytest.raises(InsufficientHostResourcesError) as exc_info:
            await CreateServerHandler(bus).handle(
                CreateServerCommand(
                    name="TooBig",
                    server_type="vanilla",
                    minecraft_version="1.21",
                    min_memory_mb=1024,
                    max_memory_mb=8192,
                )
            )
        assert exc_info.value.code == "INSUFFICIENT_HOST_RESOURCES"
        assert "needs 8.0 GB" in str(exc_info.value)
        assert "Host Reserve in Settings" in str(exc_info.value)

        s1_dir, s2_dir = tmp_path / "servers" / "s1", tmp_path / "servers" / "s2"
        for d in (s1_dir, s2_dir):
            d.mkdir(parents=True, exist_ok=True)
            (d / "eula.txt").write_text("eula=true\n")
            (d / "server.jar").write_bytes(b"fake-jar")

        async with database._session_factory() as session:
            session.add_all(
                [
                    ServerModel(
                        id="s1",
                        name="First",
                        server_type="vanilla",
                        minecraft_version="1.21",
                        memory_min_mb=1024,
                        memory_max_mb=4096,
                        cpu_cores=4,
                        port=25565,
                        provider="docker",
                        location_type="docker",
                        root_path=str(s1_dir),
                        working_directory=".",
                        startup_jar="server.jar",
                        status="running",
                    ),
                    ServerModel(
                        id="s2",
                        name="Second",
                        server_type="vanilla",
                        minecraft_version="1.21",
                        memory_min_mb=1024,
                        memory_max_mb=4096,
                        cpu_cores=2,
                        port=25566,
                        provider="docker",
                        location_type="docker",
                        root_path=str(s2_dir),
                        working_directory=".",
                        startup_jar="server.jar",
                        status="stopped",
                    ),
                    ServerModel(
                        id="srv-adv",
                        name="Adv",
                        server_type="fabric",
                        minecraft_version="1.21",
                        memory_min_mb=1024,
                        memory_max_mb=3072,
                        cpu_cores=4,
                        status="stopped",
                        mode="advanced",
                        root_path=str(tmp_path / "srv-adv"),
                    ),
                ]
            )
            await session.commit()

        with (
            patch(
                "app.modules.server.application.commands.start_server.check_startup_readiness",
                AsyncMock(return_value=SimpleNamespace(allowed=True, reasons=[], warnings=[])),
            ),
            pytest.raises(InsufficientHostResourcesError) as start_exc,
        ):
            await StartServerHandler(bus).handle(StartServerCommand(server_id="s2"))
        assert start_exc.value.code == "INSUFFICIENT_HOST_RESOURCES"
        assert start_exc.value.http_status == 409
        assert "Not enough free memory" in str(start_exc.value)
        async with database._session_factory() as session:
            with pytest.raises(
                InsufficientHostResourcesError, match="Not enough CPU capacity",
            ) as cpu:
                await ResourceBudgetService.check_admission(
                    session, requested_ram_mb=1024, requested_cpu_cores=8,
                )
        assert "Lower the server’s CPU limit" in str(cpu.value)

        if Path("/").anchor == "/":
            with (
                patch(
                    "app.modules.versioning.infrastructure.resource_probe.ResourcePreflightProbe.check_headroom",
                    return_value=SimpleNamespace(
                        passed=True,
                        available_ram_mb=16384,
                        available_cores=16,
                        required_ram_mb=3072,
                        required_cores=2,
                        message="ok",
                    ),
                ),
                pytest.raises(InsufficientHostResourcesError),
            ):
                await admit_branch_runtime(
                    server_id="srv-adv",
                    branch_name="exp-heavy",
                    commit_sha="b" * 40,
                    requested_memory_mb=3072,
                    requested_cpu_cores=2,
                    engine=database._engine,
                )

        # Stopping s1 releases the 4096 MB budget immediately
        async with database._session_factory() as session:
            srv1 = await session.get(ServerModel, "s1")
            assert srv1 is not None
            srv1.status = "stopped"
            await session.commit()

        async with database._session_factory() as session:
            budget_after = await ResourceBudgetService.get_budget(session)
            assert (budget_after.allocated_ram_mb, budget_after.available_ram_mb) == (0, 6144)

    async def test_zombie_branch_runtime_self_heals_on_budget_and_admission(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Dead branch runtime with container_id self-heals on get_budget() & check_admission()."""
        monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
        monkeypatch.setenv("ONX_DEPLOYMENT_PROFILE", "local")
        monkeypatch.setattr(
            "psutil.virtual_memory",
            lambda: SimpleNamespace(total=14907 * 1024 * 1024),  # 10811 MB allocatable
        )
        monkeypatch.setattr("os.cpu_count", lambda: 8)
        monkeypatch.setattr(rb_mod, "_read_cgroup_memory_limit_mb", lambda: None)
        monkeypatch.setattr(rb_mod, "_read_cgroup_cpu_limit", lambda: None)

        async with database._session_factory() as session:
            session.add_all(
                [
                    ServerModel(
                        id="srv-live",
                        name="Survival SMP",
                        server_type="paper",
                        minecraft_version="1.21.1",
                        memory_min_mb=2048,
                        memory_max_mb=4096,
                        cpu_cores=0,
                        status="running",
                    ),
                    ServerModel(
                        id="srv-stopped",
                        name="BetterMC",
                        server_type="fabric",
                        minecraft_version="1.21.1",
                        memory_min_mb=2048,
                        memory_max_mb=4096,
                        cpu_cores=0,
                        status="stopped",
                        mode="advanced",
                    ),
                ]
            )
            await session.flush()
            session.add(
                ServerCommitModel(
                    id="c-modback",
                    server_id="srv-stopped",
                    message="init",
                    manifest_json={},
                )
            )
            await session.flush()
            session.add(
                ServerBranchModel(
                    id="br-modback",
                    server_id="srv-stopped",
                    name="modback",
                    runtime_status="running",
                    active_runtime_id="rt-dead",
                )
            )
            session.add(
                ServerRuntimeModel(
                    id="rt-dead",
                    server_id="srv-stopped",
                    commit_id="c-modback",
                    branch_name="modback",
                    container_id="dead-cid",
                    status="running",
                )
            )
            await session.commit()

        async def _dead_runner(args: list[str]) -> tuple[int, str]:
            assert args[0] == "inspect" and args[-1] == "dead-cid"
            return 0, "false|1|false"

        async with database._session_factory() as session:
            budget = await ResourceBudgetService.check_admission(
                session,
                requested_ram_mb=4096,
                docker_runner=_dead_runner,
            )
            assert budget.allocated_ram_mb == 4096
            assert budget.available_ram_mb == 10811 - 4096
            assert session.info.get("reconciled_branch_runtimes") == ["rt-dead"]
            rt = await session.get(ServerRuntimeModel, "rt-dead")
            br = await session.get(ServerBranchModel, "br-modback")
            assert rt is not None
            assert rt.status == "crashed"
            assert rt.exit_code == 1
            assert rt.oom_killed is False
            assert rt.stopped_at is not None
            assert br is not None
            assert br.runtime_status == "crashed"
            assert br.active_runtime_id is None
            await session.commit()

    async def test_docker_unreachable_fails_safe_and_preserves_active_branch(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
        monkeypatch.setenv("ONX_DEPLOYMENT_PROFILE", "local")
        monkeypatch.setattr(
            "psutil.virtual_memory",
            lambda: SimpleNamespace(total=14907 * 1024 * 1024),
        )
        monkeypatch.setattr("os.cpu_count", lambda: 8)
        monkeypatch.setattr(rb_mod, "_read_cgroup_memory_limit_mb", lambda: None)
        monkeypatch.setattr(rb_mod, "_read_cgroup_cpu_limit", lambda: None)

        async with database._session_factory() as session:
            session.add(
                ServerModel(
                    id="srv-a",
                    name="Alpha",
                    server_type="fabric",
                    minecraft_version="1.21.1",
                    memory_min_mb=2048,
                    memory_max_mb=4096,
                    cpu_cores=2,
                    status="stopped",
                    mode="advanced",
                )
            )
            await session.flush()
            session.add(
                ServerCommitModel(id="c-a", server_id="srv-a", message="init", manifest_json={})
            )
            await session.flush()
            session.add(
                ServerBranchModel(
                    id="br-a",
                    server_id="srv-a",
                    name="exp",
                    runtime_status="running",
                    active_runtime_id="rt-a",
                )
            )
            session.add(
                ServerRuntimeModel(
                    id="rt-a",
                    server_id="srv-a",
                    commit_id="c-a",
                    branch_name="exp",
                    container_id="cid-a",
                    status="running",
                )
            )
            await session.commit()

        async def _missing_cli(_args: list[str]) -> tuple[int, str]:
            raise FileNotFoundError("docker not installed")

        async def _daemon_down(_args: list[str]) -> tuple[int, str]:
            return 1, "Cannot connect to the Docker daemon at unix:///var/run/docker.sock"

        for bad_runner in (_missing_cli, _daemon_down):
            async with database._session_factory() as session:
                healed = await reconcile_stale_branch_runtimes(session, docker_runner=bad_runner)
                assert healed == []
                rt = await session.get(ServerRuntimeModel, "rt-a")
                br = await session.get(ServerBranchModel, "br-a")
                assert rt is not None and rt.status == "running"
                assert br is not None and br.runtime_status == "running"

    async def test_global_branch_reconciliation_reaps_dead_and_preserves_live_and_grace(
        self,
    ) -> None:
        async with database._session_factory() as session:
            session.add_all(
                [
                    ServerModel(
                        id="srv-1",
                        name="One",
                        server_type="fabric",
                        minecraft_version="1.21.1",
                        memory_min_mb=2048,
                        memory_max_mb=4096,
                        status="stopped",
                        mode="advanced",
                    ),
                    ServerModel(
                        id="srv-2",
                        name="Two",
                        server_type="paper",
                        minecraft_version="1.21.1",
                        memory_min_mb=2048,
                        memory_max_mb=4096,
                        status="stopped",
                        mode="advanced",
                    ),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    ServerCommitModel(
                        id="c-1", server_id="srv-1", message="init", manifest_json={}
                    ),
                    ServerCommitModel(
                        id="c-2", server_id="srv-2", message="init", manifest_json={}
                    ),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    ServerBranchModel(
                        id="br-1-crashed",
                        server_id="srv-1",
                        name="b-crash",
                        runtime_status="running",
                        active_runtime_id="rt-crash",
                    ),
                    ServerBranchModel(
                        id="br-1-live",
                        server_id="srv-1",
                        name="b-live",
                        runtime_status="running",
                        active_runtime_id="rt-live",
                    ),
                    ServerBranchModel(
                        id="br-2-clean",
                        server_id="srv-2",
                        name="b-clean",
                        runtime_status="running",
                        active_runtime_id="rt-clean",
                    ),
                    ServerBranchModel(
                        id="br-2-starting",
                        server_id="srv-2",
                        name="b-start",
                        runtime_status="starting",
                        active_runtime_id="rt-starting",
                    ),
                ]
            )
            session.add_all(
                [
                    ServerRuntimeModel(
                        id="rt-crash",
                        server_id="srv-1",
                        commit_id="c-1",
                        branch_name="b-crash",
                        container_id="cid-crash",
                        status="running",
                    ),
                    ServerRuntimeModel(
                        id="rt-live",
                        server_id="srv-1",
                        commit_id="c-1",
                        branch_name="b-live",
                        container_id="cid-live",
                        status="running",
                    ),
                    ServerRuntimeModel(
                        id="rt-clean",
                        server_id="srv-2",
                        commit_id="c-2",
                        branch_name="b-clean",
                        container_id="cid-clean",
                        status="running",
                    ),
                    ServerRuntimeModel(
                        id="rt-starting",
                        server_id="srv-2",
                        commit_id="c-2",
                        branch_name="b-start",
                        container_id=None,
                        status="starting",
                    ),
                ]
            )
            await session.commit()

        async def _mixed_runner(args: list[str]) -> tuple[int, str]:
            target = args[-1]
            if target == "cid-crash":
                return 0, "false|137|true"
            if target == "cid-clean":
                return 0, "false|0|false"
            if target == "cid-live":
                return 0, "true|0|false"
            return 1, f"Error: No such object: {target}"

        async with database._session_factory() as session:
            healed = await reconcile_stale_branch_runtimes(session, docker_runner=_mixed_runner)
            assert set(healed) == {"rt-crash", "rt-clean"}
            await session.commit()

        async with database._session_factory() as session:
            rt_crash = await session.get(ServerRuntimeModel, "rt-crash")
            rt_clean = await session.get(ServerRuntimeModel, "rt-clean")
            rt_live = await session.get(ServerRuntimeModel, "rt-live")
            rt_start = await session.get(ServerRuntimeModel, "rt-starting")
            br_crash = await session.get(ServerBranchModel, "br-1-crashed")
            br_clean = await session.get(ServerBranchModel, "br-2-clean")

            assert rt_crash is not None and rt_crash.status == "crashed"
            assert rt_crash.exit_code == 137 and rt_crash.oom_killed is True
            assert br_crash is not None and br_crash.runtime_status == "crashed"
            assert br_crash.active_runtime_id is None

            assert rt_clean is not None and rt_clean.status == "stopped"
            assert rt_clean.exit_code == 0 and rt_clean.oom_killed is False
            assert br_clean is not None and br_clean.runtime_status == "stopped"
            assert br_clean.active_runtime_id is None

            assert rt_live is not None and rt_live.status == "running"
            assert rt_start is not None and rt_start.status == "starting"

    async def test_reconciliation_promotes_live_starting_branch_after_boot_done(
        self,
    ) -> None:
        started_at = datetime.now(UTC) - timedelta(minutes=10)
        started_iso = started_at.strftime("%Y-%m-%dT%H:%M:%S.000000000Z")
        done_line = (
            f"{(started_at + timedelta(seconds=30)).strftime('%Y-%m-%dT%H:%M:%S.000000000Z')} "
            '[10:05:30] [Server thread/INFO]: Done (12.0s)! For help, type "help"'
        )
        async with database._session_factory() as session:
            session.add(
                ServerModel(
                    id="srv-promote",
                    name="Promote",
                    server_type="paper",
                    minecraft_version="1.21.1",
                    memory_min_mb=2048,
                    memory_max_mb=4096,
                    status="stopped",
                    mode="advanced",
                )
            )
            await session.flush()
            session.add(
                ServerCommitModel(
                    id="c-promote",
                    server_id="srv-promote",
                    message="init",
                    manifest_json={},
                )
            )
            await session.flush()
            session.add(
                ServerBranchModel(
                    id="br-promote",
                    server_id="srv-promote",
                    name="b-promote",
                    runtime_status="starting",
                    active_runtime_id="rt-promote",
                )
            )
            session.add(
                ServerRuntimeModel(
                    id="rt-promote",
                    server_id="srv-promote",
                    commit_id="c-promote",
                    branch_name="b-promote",
                    container_id="cid-promote",
                    status="starting",
                    started_at=started_at,
                )
            )
            await session.commit()

        async def _promote_runner(args: list[str]) -> tuple[int, str]:
            if args[:1] == ["inspect"] and any("{{.State.StartedAt}}" in a for a in args):
                return 0, started_iso
            if args[:1] == ["inspect"]:
                return 0, "true|0|false"
            if args[:1] == ["logs"]:
                return 0, done_line
            return 1, "unexpected"

        async with database._session_factory() as session:
            healed = await reconcile_stale_branch_runtimes(
                session, docker_runner=_promote_runner
            )
            assert healed == ["rt-promote"]
            await session.commit()

        async with database._session_factory() as session:
            rt = await session.get(ServerRuntimeModel, "rt-promote")
            br = await session.get(ServerBranchModel, "br-promote")
            assert rt is not None and rt.status == "running"
            assert br is not None and br.runtime_status == "running"
            assert br.active_runtime_id == "rt-promote"

    async def test_live_branch_runtime_still_enforces_ram_admission(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
        monkeypatch.setenv("ONX_DEPLOYMENT_PROFILE", "local")
        monkeypatch.setattr(
            "psutil.virtual_memory",
            lambda: SimpleNamespace(total=14907 * 1024 * 1024),  # 10811 MB allocatable
        )
        monkeypatch.setattr("os.cpu_count", lambda: 8)
        monkeypatch.setattr(rb_mod, "_read_cgroup_memory_limit_mb", lambda: None)
        monkeypatch.setattr(rb_mod, "_read_cgroup_cpu_limit", lambda: None)

        async with database._session_factory() as session:
            session.add_all(
                [
                    ServerModel(
                        id="srv-run-1",
                        name="Survival SMP",
                        server_type="paper",
                        minecraft_version="1.21.1",
                        memory_min_mb=2048,
                        memory_max_mb=4096,
                        status="running",
                    ),
                    ServerModel(
                        id="srv-adv-1",
                        name="BetterMC",
                        server_type="fabric",
                        minecraft_version="1.21.1",
                        memory_min_mb=2048,
                        memory_max_mb=4096,
                        status="stopped",
                        mode="advanced",
                    ),
                ]
            )
            await session.flush()
            session.add(
                ServerCommitModel(
                    id="c-live", server_id="srv-adv-1", message="init", manifest_json={}
                )
            )
            await session.flush()
            session.add(
                ServerRuntimeModel(
                    id="rt-live-1",
                    server_id="srv-adv-1",
                    commit_id="c-live",
                    branch_name="modback",
                    container_id="cid-still-running",
                    status="running",
                )
            )
            await session.commit()

        async def _live_runner(_args: list[str]) -> tuple[int, str]:
            return 0, "true|0|false"

        async with database._session_factory() as session:
            budget = await ResourceBudgetService.get_budget(session, docker_runner=_live_runner)
            assert budget.allocated_ram_mb == 8192
            assert budget.available_ram_mb == 2619
            with pytest.raises(InsufficientHostResourcesError):
                await ResourceBudgetService.check_admission(
                    session,
                    requested_ram_mb=4096,
                    docker_runner=_live_runner,
                )


@pytest.mark.asyncio
async def test_docker_and_branch_providers_emit_memory_swap_and_cpus(tmp_path: Path) -> None:
    provider = DockerProvider()
    captured: list[tuple[str, ...]] = []

    async def fake_cmd(*args: str, **_kwargs: object) -> tuple[int, str]:
        captured.append(args)
        if args and args[0] == "create":
            return 0, "container-123"
        if args and args[0] == "inspect":
            if "--format" in args and "{{json .}}" in args:
                return 1, "No such object"
            return 0, "172.17.0.2"
        return 0, ""

    server_dir = tmp_path / "srv"
    server_dir.mkdir()
    (server_dir / "server.jar").write_bytes(b"jar")
    deployment = ServerDeployment(
        location_type=LocationType.DOCKER,
        root_path=str(server_dir),
        working_directory=".",
        startup_jar="server.jar",
    )

    with (
        patch.object(provider, "_docker_command", side_effect=fake_cmd),
        patch.object(provider, "_ensure_image", AsyncMock()),
        patch("app.modules.server.infrastructure.providers.docker.AppSettings") as mock_cfg,
    ):
        mock_cfg.return_value = AppSettings(servers_data_dir=str(tmp_path))
        await provider.start(
            "srv-docker",
            {
                "server_dir": str(server_dir),
                "memory_min_mb": 1024,
                "memory_max_mb": 3072,
                "cpu_cores": 2,
                "minecraft_version": "1.21",
                "port": 25565,
            },
            deployment=deployment,
        )

    create_args = next(c for c in captured if c and c[0] == "create")
    assert create_args[create_args.index("--memory") + 1] == "3840m"
    assert create_args[create_args.index("--memory-swap") + 1] == "4352m"
    assert create_args[create_args.index("--cpus") + 1] == "2"

    if os.name == "posix":
        branch_args = build_branch_docker_create_args(
            container_name="onx-branch-1",
            image="eclipse-temurin:21-jre-jammy",
            network="bridge",
            port_set=HostPortSet(game_port=25600, rcon_port=25601),
            memory_min_mb=1024,
            memory_max_mb=2048,
            cpu_cores=2,
            export_root=str(server_dir),
            host_mount=str(server_dir),
            uid=1000,
            gid=1000,
            server_id="srv-docker",
            branch_name="exp",
            runtime_id="rt-1",
            commit_sha="a" * 40,
        )
        assert branch_args[branch_args.index("--memory") + 1] == "2560m"
        assert branch_args[branch_args.index("--memory-swap") + 1] == "2560m"
        assert branch_args[branch_args.index("--cpus") + 1] == "2"


# ── ResourcePreflightProbe ──────────────────────────────────────────────────


class TestResourcePreflightProbe:
    def test_scaling_and_headroom_checks(self) -> None:
        assert ResourcePreflightProbe.calculate_required_resources("vanilla") == (4096, 2)
        assert ResourcePreflightProbe.calculate_required_resources("forge") == (6144, 2)
        assert ResourcePreflightProbe.calculate_required_resources(
            "vanilla", custom_floor_mb=2048, custom_floor_cores=1
        ) == (2048, 1)

        # Sufficient headroom passes
        with (
            patch("psutil.virtual_memory", return_value=SimpleNamespace(available=8 * 1024**3)),
            patch("os.cpu_count", return_value=8),
        ):
            res = ResourcePreflightProbe.assert_sufficient_resources(server_type="vanilla")
            assert res.passed is True and res.available_ram_mb == 8192

        # Insufficient RAM raises 422
        with (
            patch("psutil.virtual_memory", return_value=SimpleNamespace(available=2 * 1024**3)),
            patch("os.cpu_count", return_value=8),
            pytest.raises(InsufficientResourcesError) as ram_exc,
        ):
            ResourcePreflightProbe.assert_sufficient_resources(server_type="vanilla")
        assert ram_exc.value.code == "INSUFFICIENT_RESOURCES"
        assert ram_exc.value.http_status == 422
        assert ram_exc.value.details["available_ram_mb"] == 2048

        # Insufficient cores raises
        with (
            patch("psutil.virtual_memory", return_value=SimpleNamespace(available=16 * 1024**3)),
            patch("os.cpu_count", return_value=1),
            pytest.raises(InsufficientResourcesError) as cpu_exc,
        ):
            ResourcePreflightProbe.assert_sufficient_resources(server_type="vanilla")
        assert cpu_exc.value.details["available_cores"] == 1


# ── Process utilities (platform_pid_alive & kill_process_tree safety) ───────


class TestProcessUtilsSafety:
    @pytest.mark.allow_real_signals
    def test_posix_pid_alive_and_error_handling(self) -> None:
        assert platform_pid_alive(0) is False
        assert platform_pid_alive(-1) is False

        if sys.platform != "win32":
            with patch("sys.platform", "linux"):
                assert platform_pid_alive(os.getpid()) is True
                assert platform_pid_alive(4194304) is False

        with (
            patch("app.core.process_utils.os.kill", return_value=None) as mk,
            patch("sys.platform", "linux"),
        ):
            assert platform_pid_alive(12345) is True
            mk.assert_called_once_with(12345, 0)

        for err in (OSError("EPERM"), ProcessLookupError("ESRCH")):
            with (
                patch("app.core.process_utils.os.kill", side_effect=err),
                patch("sys.platform", "linux"),
            ):
                assert platform_pid_alive(12345) is False

    def test_windows_pid_alive_simulation(self) -> None:
        assert PROCESS_QUERY_LIMITED_INFORMATION == 0x1000
        assert STILL_ACTIVE == 259

        def _make_win_mocks(handle: int, exit_ok: bool, exit_code: int):
            k32 = MagicMock()
            k32.OpenProcess.return_value = handle
            k32.GetExitCodeProcess.return_value = exit_ok
            wintypes = MagicMock()
            wintypes.DWORD.return_value = SimpleNamespace(value=exit_code)
            ctypes_mod = MagicMock(wintypes=wintypes)
            ctypes_mod.windll.kernel32 = k32
            return k32, ctypes_mod, wintypes

        # Alive (STILL_ACTIVE)
        k32, ct, wt = _make_win_mocks(0x1234, True, STILL_ACTIVE)
        with (
            patch.dict("sys.modules", {"ctypes": ct, "ctypes.wintypes": wt}),
            patch("sys.platform", "win32"),
        ):
            assert platform_pid_alive(12345) is True
        k32.CloseHandle.assert_called_once_with(0x1234)

        # Dead exit code, NULL handle, GetExitCodeProcess failure, and exception fallback
        for handle, ok, code, expect_close in (
            (0x1234, True, 0, True),
            (0, True, STILL_ACTIVE, False),
            (0x1234, False, STILL_ACTIVE, True),
        ):
            k32, ct, wt = _make_win_mocks(handle, ok, code)
            with (
                patch.dict("sys.modules", {"ctypes": ct, "ctypes.wintypes": wt}),
                patch("sys.platform", "win32"),
            ):
                assert platform_pid_alive(12345) is False
            assert k32.CloseHandle.called is expect_close

        with patch.dict("sys.modules", {"ctypes": None}), patch("sys.platform", "win32"):
            assert platform_pid_alive(12345) is False

        bad_ct = MagicMock()
        bad_ct.windll.kernel32.OpenProcess.side_effect = RuntimeError("fail")
        with patch.dict("sys.modules", {"ctypes": bad_ct, "ctypes.wintypes": MagicMock()}):
            assert _windows_pid_alive(12345) is False

    def test_kill_process_tree_guards_self_ancestor_create_time_and_pgrp(self) -> None:
        # 1. Create time mismatch -> skip kill
        reused = MagicMock()
        reused.create_time.return_value = 200.0
        with (
            patch("os.getpid", return_value=1),
            patch("psutil.Process", return_value=reused),
            patch("os.killpg", create=True) as mock_kpg,
            patch("subprocess.run") as mock_run,
        ):
            platform_kill_process_tree_sync(pid=5555, expected_create_time=100.0)
        mock_kpg.assert_not_called()
        mock_run.assert_not_called()

        # 2. Refuses to kill self
        with patch("os.killpg", create=True) as mock_kpg, patch("subprocess.run") as mock_run:
            platform_kill_process_tree_sync(pid=os.getpid())
        mock_kpg.assert_not_called()
        mock_run.assert_not_called()

        # 3. Refuses to kill ancestor
        cur_proc = MagicMock()
        cur_proc.parents.return_value = [SimpleNamespace(pid=999)]
        with (
            patch(
                "psutil.Process",
                side_effect=lambda p: cur_proc if p == os.getpid() else SimpleNamespace(pid=p),
            ),
            patch("os.killpg", create=True) as mock_kpg,
            patch("subprocess.run") as mock_run,
        ):
            platform_kill_process_tree_sync(pid=999)
        mock_kpg.assert_not_called()
        mock_run.assert_not_called()

        # 4. Same pgrp as backend bypasses os.killpg and signals only target PID
        if sys.platform != "win32":
            target = MagicMock()
            target.create_time.return_value = 100.0
            target.children.return_value = []
            with (
                patch("sys.platform", "linux"),
                patch("os.getpid", return_value=100),
                patch("os.getpgrp", return_value=500),
                patch("os.getpgid", return_value=500),
                patch("os.kill") as mock_kill,
                patch("os.killpg", create=True) as mock_kpg,
                patch("psutil.Process", return_value=target),
            ):
                platform_kill_process_tree_sync(pid=501)
            mock_kpg.assert_not_called()
            mock_kill.assert_called_once_with(501, signal.SIGKILL)


# ── Hermetic signal safety guard & repo-wide AST bypass scanner ─────────────


def _scan_banned_signal_patterns(file_path: Path) -> list[tuple[int, str, str]]:
    violations: list[tuple[int, str, str]] = []
    tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "os":
            for alias in node.names:
                if alias.name in ("kill", "killpg"):
                    violations.append(
                        (node.lineno, "banned_import", f"from os import {alias.name}")
                    )
        if isinstance(node, ast.Attribute) and node.attr in ("raise_signal", "pthread_kill"):
            violations.append((node.lineno, "banned_signal_function", f"signal.{node.attr}"))
        if isinstance(node, ast.ImportFrom) and node.module == "signal":
            for alias in node.names:
                if alias.name in ("raise_signal", "pthread_kill"):
                    violations.append(
                        (node.lineno, "banned_signal_function", f"from signal import {alias.name}")
                    )
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("kill", "terminate")
            and isinstance(node.func.value, ast.Call)
        ):
            tf = node.func.value.func
            if (isinstance(tf, ast.Attribute) and tf.attr == "Process") or (
                isinstance(tf, ast.Name) and tf.id == "Process"
            ):
                violations.append(
                    (node.lineno, "banned_psutil_kill", f"psutil.Process(...).{node.func.attr}()")
                )
    return violations


class TestSignalSafetyGuard:
    def test_blocks_unrelated_pid_and_pgid(self) -> None:
        with pytest.raises(AssertionError, match=r"real os\.kill\(999999, .*\) blocked in tests"):
            os.kill(999999, signal.SIGTERM)
        if sys.platform != "win32":
            with pytest.raises(
                AssertionError, match=r"real os\.killpg\(999999, .*\) blocked in tests"
            ):
                os.killpg(999999, signal.SIGTERM)

    def test_allows_descendant_child_kill(self) -> None:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
        try:
            assert proc.poll() is None
            os.kill(proc.pid, signal.SIGTERM)
            proc.wait(timeout=3.0)
            assert proc.poll() is not None
        finally:
            if proc.poll() is None:
                proc.kill()

    @pytest.mark.allow_real_signals
    def test_opt_out_marker_restores_original_kill(self) -> None:
        assert os.kill is _ORIGINAL_OS_KILL

    def test_repo_wide_no_banned_signal_bypass_patterns(self, tmp_path: Path) -> None:
        # Self-test scanner detects all 3 banned classes
        bad = tmp_path / "bad.py"
        bad.write_text(
            "from os import kill\n"
            "import signal, psutil\n"
            "signal.raise_signal(signal.SIGTERM)\n"
            "psutil.Process(123).kill()\n"
        )
        assert {p for _, p, _ in _scan_banned_signal_patterns(bad)} == {
            "banned_import",
            "banned_signal_function",
            "banned_psutil_kill",
        }

        allowlist_path = BACKEND_DIR / "tests" / "signal_bypass_allowlist.json"
        allowed: set[tuple[str, int, str] | tuple[str, str]] = set()
        if allowlist_path.exists():
            data = json.loads(allowlist_path.read_text(encoding="utf-8"))
            for item in data.get("allowed_bypasses", []):
                if "line" in item:
                    allowed.add((item.get("file", ""), int(item["line"]), item.get("pattern", "")))
                else:
                    allowed.add((item.get("file", ""), item.get("pattern", "")))

        violations: list[str] = []
        for search_dir in (BACKEND_DIR / "app", BACKEND_DIR / "tests"):
            for py_file in search_dir.rglob("*.py"):
                rel = py_file.relative_to(BACKEND_DIR).as_posix()
                for lineno, pattern, desc in _scan_banned_signal_patterns(py_file):
                    if (rel, lineno, pattern) not in allowed and (rel, pattern) not in allowed:
                        violations.append(f"{rel}:{lineno} [{pattern}] {desc}")
        assert not violations, "\n".join(violations)
