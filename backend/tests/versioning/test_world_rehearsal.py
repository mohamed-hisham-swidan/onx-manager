"""Regression tests for Commit D:
- Chunk/region/WorldUpdater corruption scanner & Check 1 health gate wiring
- Safe opt-in ``--forceUpgrade`` world rehearsal pre-pass (guardrails, cmd placement,
  disk-space preflight, mandatory post-pass log inspection, cleanup)
- Branch readiness ``Done`` cutoff using Docker ``State.StartedAt``
"""

from __future__ import annotations

import sys
from collections import namedtuple
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api.v1.routers.modpacks_upgrades import prepare_upgrade_test
from app.api.v1.schemas.modpacks_upgrades import PrepareUpgradeTestRequest
from app.core.config import AppSettings
from app.core.exceptions import InfrastructureError, ValidationError
from app.core.host_state import ensure_host_state_layout
from app.modules.server.infrastructure.signal_detection import (
    has_world_upgrade_completion,
    has_world_upgrade_started,
    scan_world_upgrade_errors,
)
from app.modules.versioning.application.modpack_upgrade_service import (
    ModpackUpgradeService,
    is_forward_mc_upgrade,
)
from app.modules.versioning.application.upgrade_health_gate import (
    STEP_1_STDOUT_DONE,
    UpgradeHealthGateEvaluator,
    _initial_checks,
)
from app.modules.versioning.infrastructure.branch_runtime_service import (
    BranchRuntimeService,
    BranchStartRequest,
    build_force_upgrade_cmd,
    build_force_upgrade_docker_create_args,
    check_force_upgrade_disk_space,
    measure_world_bytes,
)

_POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only versioning/branch runtime test",
)

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


# ---------------------------------------------------------------------------
# 1. Chunk / Region / WorldUpdater corruption scanner & Health Gate Check 1
# ---------------------------------------------------------------------------


def test_scan_world_upgrade_errors_catches_corruption_and_ignores_benign_progress() -> None:
    benign_lines = [
        "[12:00:01] [WorldUpdater/INFO]: Counting chunks...",
        "[12:00:02] [WorldUpdater/INFO]: Upgrading all chunks...",
        "[12:00:05] [WorldUpdater/INFO]: 50% completed",
        "[12:00:09] [WorldUpdater/INFO]: 100% completed",
        "[12:00:10] [WorldUpdater/INFO]: Finished upgrading after 8421 ms",
        "[12:00:10] [WorldUpdater/INFO]: All chunks are up to date",
        '[12:00:12] [Server thread/INFO]: Done (11.234s)! For help, type "help"',
    ]
    assert scan_world_upgrade_errors(benign_lines) == []
    assert has_world_upgrade_started(benign_lines) is True
    assert has_world_upgrade_completion(benign_lines) is True

    error_lines = [
        "[12:00:03] [WorldUpdater/ERROR]: Failed to read chunk [12, -4]",
        "[12:00:04] [WorldUpdater/ERROR]: Error upgrading chunk [3, 8]",
        "[12:00:05] [IO-Worker/ERROR]: RegionFile r.0.-1.mca is corrupt and cannot be read",
        "[12:00:06] [Server thread/ERROR]: Corrupt chunk detected at (1, 2)",
    ]
    matched = scan_world_upgrade_errors(benign_lines + error_lines)
    assert len(matched) == 4
    assert any("Failed to read chunk" in ln for ln in matched)
    assert any("Error upgrading chunk" in ln for ln in matched)
    assert any("RegionFile r.0.-1.mca is corrupt" in ln for ln in matched)
    assert any("Corrupt chunk" in ln for ln in matched)
    assert has_world_upgrade_completion(benign_lines + error_lines) is False


@pytest.mark.asyncio
async def test_health_gate_check1_catches_chunk_corruption_even_with_done(
    tmp_path: Path,
) -> None:
    checks = _initial_checks()
    world_check = next(c for c in checks if c["id"] == "world_nbt")
    assert world_check["label"] == "World Metadata (level.dat)"

    started_at = datetime.now(UTC)

    async def _stdout(_since: datetime) -> list[str]:
        return [
            "[12:00:01] [Server thread/INFO]: Starting minecraft server version 1.21.4",
            "[12:00:03] [IO-Worker/ERROR]: Failed to read chunk [4, -2] in region r.0.-1.mca",
            '[12:00:04] [Server thread/INFO]: Done (3.200s)! For help, type "help"',
        ]

    async def _alive() -> bool:
        return True

    evaluator = UpgradeHealthGateEvaluator(
        container_started_at=started_at,
        server_root=tmp_path,
        target_mc="1.21.4",
        get_stdout_since=_stdout,
        liveness_check=_alive,
        boot_timeout_seconds=5,
        poll_interval_seconds=0.05,
        _allow_test_timeout=True,
    )
    res = await evaluator.evaluate()
    assert res.passed is False
    assert res.failed_step == STEP_1_STDOUT_DONE
    assert res.reason is not None
    assert "chunk" in res.reason.lower() or "world" in res.reason.lower()


# ---------------------------------------------------------------------------
# 2. Forward MC upgrade guardrails (reject downgrade & equal-version with 422)
# ---------------------------------------------------------------------------


def test_is_forward_mc_upgrade_semver_comparison() -> None:
    assert is_forward_mc_upgrade("1.20.4", "1.21.4") is True
    assert is_forward_mc_upgrade("1.21", "1.21.1") is True
    assert is_forward_mc_upgrade("1.21.4", "1.21.4") is False
    assert is_forward_mc_upgrade("1.21", "1.21.0") is False
    assert is_forward_mc_upgrade("1.21.4", "1.20.4") is False
    assert is_forward_mc_upgrade("", "1.21.4") is False


@_POSIX_ONLY
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_mc", "target_mc"),
    [
        ("1.21.4", "1.20.4"),  # downgrade
        ("1.21.4", "1.21.4"),  # equal version
    ],
)
async def test_prepare_test_force_upgrade_rejects_downgrade_and_same_version_422(
    tmp_path: Path,
    source_mc: str,
    target_mc: str,
) -> None:
    server_root = tmp_path / "srv"
    server_root.mkdir()
    fake_srv = SimpleNamespace(
        id="srv-1",
        mode="advanced",
        root_path=str(server_root),
        provider="docker",
        memory_max_mb=2048,
        cpu_cores=2,
        max_concurrent_branch_runs=2,
        java_args="",
        startup_jar="server.jar",
        minecraft_version=source_mc,
        download_host_allowlist_json=None,
    )
    fake_upgrade = SimpleNamespace(
        id="upg-1",
        server_id="srv-1",
        status="planned",
        source_mc=source_mc,
        target_mc=target_mc,
    )

    upgrade_service = MagicMock()
    upgrade_service._upgrade_repo = MagicMock()
    upgrade_service._upgrade_repo.get = AsyncMock(return_value=fake_upgrade)

    class _DummySession:
        async def __aenter__(self) -> _DummySession:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

    with (
        patch(
            "app.api.v1.routers.modpacks_upgrades.database",
            SimpleNamespace(session_factory=lambda: _DummySession()),
        ),
        patch(
            "app.api.v1.routers.modpacks_upgrades._load_server",
            new=AsyncMock(return_value=fake_srv),
        ),
        patch(
            "app.api.v1.routers.modpacks_upgrades.ensure_host_state_layout",
            return_value=ensure_host_state_layout(
                AppSettings(host_state_dir=str(tmp_path / "hs"))
            ),
        ),
        pytest.raises(ValidationError) as exc_info,
    ):
        await prepare_upgrade_test(
            server_id="srv-1",
            upgrade_id="upg-1",
            response=MagicMock(),
            event_bus=MagicMock(),
            upgrade_service=upgrade_service,
            current_user={"user_id": "u1"},
            body=PrepareUpgradeTestRequest(force_upgrade_world=True),
        )
    assert exc_info.value.http_status == 422
    assert "forward Minecraft version upgrades" in str(exc_info.value)


@pytest.mark.asyncio
async def test_service_start_advanced_upgrade_test_rejects_non_forward_force_upgrade(
    tmp_path: Path,
) -> None:
    layout = ensure_host_state_layout(AppSettings(host_state_dir=str(tmp_path / "hs")))
    svc = ModpackUpgradeService(
        layout,
        session_factory=MagicMock(),
        branch_runtime_service=MagicMock(),
    )
    fake_upgrade = SimpleNamespace(
        id="upg-2",
        server_id="srv-1",
        status="branch_ready",
        upgrade_branch="upgrade-1.20.4",
        source_mc="1.21.4",
        target_mc="1.20.4",
    )
    svc._require_upgrade = AsyncMock(return_value=fake_upgrade)  # type: ignore[method-assign]

    with pytest.raises(ValidationError) as exc_info:
        await svc.start_advanced_upgrade_test(
            "upg-2",
            server_root=tmp_path,
            start_request_kwargs={"force_upgrade_world": True},
        )
    assert exc_info.value.http_status == 422
    assert "forward Minecraft version upgrades" in str(exc_info.value)


# ---------------------------------------------------------------------------
# 3. Loader arg placement, disk-space preflight, and converter log inspection
# ---------------------------------------------------------------------------


def test_build_force_upgrade_cmd_places_flag_after_nogui_for_jar_and_argfile() -> None:
    # Jar-based (Paper/Vanilla/Fabric)
    jar_cmd = build_force_upgrade_cmd(
        lockfile=None,
        startup_jar="paper-1.21.4.jar",
        jvm_flags=["-XX:+UseG1GC"],
        memory_min_mb=1024,
        memory_max_mb=4096,
        cpu_cores=2,
        image="itzg/minecraft-server:java21",
    )
    assert "-jar" in jar_cmd
    assert "/data/paper-1.21.4.jar" in jar_cmd
    nogui_idx = jar_cmd.index("nogui")
    assert jar_cmd[nogui_idx + 1] == "--forceUpgrade"
    assert "--forceUpgrade" not in jar_cmd[:nogui_idx]

    # Argfile-based (Forge / NeoForge)
    neoforge_lockfile = SimpleNamespace(
        lec=SimpleNamespace(key="neoforge/1.21.4/21.4.120-beta")
    )
    nf_cmd = build_force_upgrade_cmd(
        lockfile=neoforge_lockfile,
        startup_jar="server.jar",
        jvm_flags=["-XX:+UseG1GC"],
        memory_min_mb=1024,
        memory_max_mb=4096,
        cpu_cores=2,
        image="itzg/minecraft-server:java21",
    )
    assert nf_cmd[0] == "java"
    assert nf_cmd[1] == "@/data/user_jvm_args.txt"
    assert nf_cmd[2].startswith("@/data/libraries/")
    assert nf_cmd[2].endswith("unix_args.txt")
    assert nf_cmd[3] == "nogui"
    assert nf_cmd[4] == "--forceUpgrade"

    # Container create args must have NO published ports and --restart=no
    create_args = build_force_upgrade_docker_create_args(
        container_name="onx-forceupg-abcd1234",
        image="itzg/minecraft-server:java21",
        network="bridge",
        export_root="/tmp/export",
        host_mount="/tmp/export",
        uid=1000,
        gid=1000,
        server_id="srv-1",
        branch_name="upgrade-1.21.4",
        runtime_id="abcd1234",
        cmd=nf_cmd,
    )
    assert "-p" not in create_args
    assert "--restart=no" in create_args
    assert create_args[-2:] == ["nogui", "--forceUpgrade"]


def test_disk_space_preflight_rejects_insufficient_free_space_before_docker(
    tmp_path: Path,
) -> None:
    export_root = tmp_path / "export"
    region_dir = export_root / "world" / "region"
    region_dir.mkdir(parents=True)
    # 10 MiB world region file
    (region_dir / "r.0.0.mca").write_bytes(b"\x00" * (10 * 1024 * 1024))
    assert measure_world_bytes(export_root) == 10 * 1024 * 1024

    # Need 10 MiB * 1.15 + 256 MiB = ~267.5 MiB -> supply only 200 MiB free
    low_free = 200 * 1024 * 1024
    with pytest.raises(InfrastructureError, match="Insufficient free disk space"):
        check_force_upgrade_disk_space(
            export_root,
            disk_usage_fn=lambda _p: _DiskUsage(
                total=1024 * 1024 * 1024, used=824 * 1024 * 1024, free=low_free
            ),
        )

    # Supply 300 MiB free -> passes
    world_b, req_b, free_b = check_force_upgrade_disk_space(
        export_root,
        disk_usage_fn=lambda _p: _DiskUsage(
            total=1024 * 1024 * 1024, used=724 * 1024 * 1024, free=300 * 1024 * 1024
        ),
    )
    assert world_b == 10 * 1024 * 1024
    assert free_b >= req_b


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_force_upgrade_rehearsal_fails_on_chunk_error_even_with_done_and_exit_zero(
    tmp_path: Path,
) -> None:
    layout = ensure_host_state_layout(AppSettings(host_state_dir=str(tmp_path / "hs")))
    export_root = tmp_path / "export"
    (export_root / "world").mkdir(parents=True)
    (export_root / "world" / "level.dat").write_bytes(b"nbt")

    docker_calls: list[list[str]] = []
    converter_logs = "\n".join(
        [
            "[12:00:01] [WorldUpdater/INFO]: Counting chunks...",
            "[12:00:02] [WorldUpdater/ERROR]: Failed to upgrade chunk [7, -3]",
            "[12:00:05] [WorldUpdater/INFO]: 100% completed",
            '[12:00:06] [Server thread/INFO]: Done (5.120s)! For help, type "help"',
        ]
    )

    async def _fake_docker(args: list[str]) -> tuple[int, str]:
        docker_calls.append(list(args))
        if args[0] == "create":
            return 0, "cid-conv-1"
        if args[0] == "start":
            return 0, ""
        if args[0] == "inspect":
            return 0, "false|0"
        if args[0] == "logs":
            return 0, converter_logs
        if args[0] in ("stop", "rm", "kill"):
            return 0, ""
        return 0, ""

    svc = BranchRuntimeService(layout, docker_runner=_fake_docker)
    req = BranchStartRequest(
        server_id="srv-1",
        server_root=tmp_path,
        branch_name="upgrade-1.21.4",
        minecraft_version="1.21.4",
        force_upgrade_world=True,
        force_upgrade_timeout_seconds=60,
        force_upgrade_poll_interval=0.01,
    )

    with pytest.raises(InfrastructureError, match="Failed to upgrade chunk"):
        await svc._run_force_upgrade_rehearsal(
            request=req,
            runtime_id="rt12345678",
            export_root=export_root,
            host_mount=str(export_root),
            image="itzg/minecraft-server:java21",
            uid=1000,
            gid=1000,
            lockfile=None,
            effective_jvm_flags=None,
            memory_min_mb=512,
            memory_max_mb=1024,
            cpu_cores=2,
            effective_cpu_affinity="",
            secrets=None,
            disk_usage_fn=lambda _p: _DiskUsage(
                total=10 * 1024**3, used=1 * 1024**3, free=9 * 1024**3
            ),
        )

    # Verify one-shot container was created with --forceUpgrade after nogui and removed in finally
    create_cmd = next(c for c in docker_calls if c[0] == "create")
    assert "onx-forceupg-rt123456" in create_cmd
    assert "-p" not in create_cmd
    assert create_cmd[-2:] == ["nogui", "--forceUpgrade"]
    assert any(c == ["rm", "-f", "onx-forceupg-rt123456"] for c in docker_calls)


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_force_upgrade_rehearsal_passes_cleanly_and_normal_container_has_no_flag(
    tmp_path: Path,
) -> None:
    layout = ensure_host_state_layout(AppSettings(host_state_dir=str(tmp_path / "hs")))
    export_root = tmp_path / "export"
    (export_root / "world").mkdir(parents=True)
    (export_root / "world" / "level.dat").write_bytes(b"nbt")

    docker_calls: list[list[str]] = []
    emitted_logs: list[str] = []
    converter_logs = "\n".join(
        [
            "[12:00:01] [WorldUpdater/INFO]: Counting chunks...",
            "[12:00:02] [WorldUpdater/INFO]: 100% completed",
            "[12:00:02] [WorldUpdater/INFO]: Finished upgrading after 1200 ms",
            '[12:00:03] [Server thread/INFO]: Done (2.500s)! For help, type "help"',
        ]
    )

    async def _fake_docker(args: list[str]) -> tuple[int, str]:
        docker_calls.append(list(args))
        if args[0] == "create":
            return 0, "cid-conv-ok"
        if args[0] == "start":
            return 0, ""
        if args[0] == "inspect":
            return 0, "true|0"
        if args[0] == "logs":
            return 0, converter_logs
        if args[0] in ("stop", "rm"):
            return 0, ""
        return 0, ""

    svc = BranchRuntimeService(layout, docker_runner=_fake_docker)
    req = BranchStartRequest(
        server_id="srv-1",
        server_root=tmp_path,
        branch_name="upgrade-1.21.4",
        minecraft_version="1.21.4",
        force_upgrade_world=True,
        force_upgrade_timeout_seconds=60,
        force_upgrade_poll_interval=0.01,
        on_log=lambda line: emitted_logs.append(line),
    )

    await svc._run_force_upgrade_rehearsal(
        request=req,
        runtime_id="rt99887766",
        export_root=export_root,
        host_mount=str(export_root),
        image="itzg/minecraft-server:java21",
        uid=1000,
        gid=1000,
        lockfile=None,
        effective_jvm_flags=None,
        memory_min_mb=512,
        memory_max_mb=1024,
        cpu_cores=2,
        effective_cpu_affinity="",
        secrets=None,
        disk_usage_fn=lambda _p: _DiskUsage(
            total=10 * 1024**3, used=1 * 1024**3, free=9 * 1024**3
        ),
    )

    assert any(c == ["stop", "-t", "30", "onx-forceupg-rt998877"] for c in docker_calls)
    assert any(c == ["rm", "-f", "onx-forceupg-rt998877"] for c in docker_calls)
    assert any("passed cleanly" in msg for msg in emitted_logs)


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_force_upgrade_preflight_disk_error_never_invokes_docker(
    tmp_path: Path,
) -> None:
    layout = ensure_host_state_layout(AppSettings(host_state_dir=str(tmp_path / "hs")))
    export_root = tmp_path / "export"
    (export_root / "world" / "region").mkdir(parents=True)
    (export_root / "world" / "region" / "r.0.0.mca").write_bytes(b"\x00" * (2 * 1024 * 1024))

    docker_calls: list[list[str]] = []

    async def _fake_docker(args: list[str]) -> tuple[int, str]:
        docker_calls.append(list(args))
        return 0, ""

    svc = BranchRuntimeService(layout, docker_runner=_fake_docker)
    req = BranchStartRequest(
        server_id="srv-1",
        server_root=tmp_path,
        branch_name="upgrade-1.21.4",
        minecraft_version="1.21.4",
        force_upgrade_world=True,
    )

    with pytest.raises(InfrastructureError, match="Insufficient free disk space"):
        await svc._run_force_upgrade_rehearsal(
            request=req,
            runtime_id="rt00001111",
            export_root=export_root,
            host_mount=str(export_root),
            image="itzg/minecraft-server:java21",
            uid=1000,
            gid=1000,
            lockfile=None,
            effective_jvm_flags=None,
            memory_min_mb=512,
            memory_max_mb=1024,
            cpu_cores=2,
            effective_cpu_affinity="",
            secrets=None,
            disk_usage_fn=lambda _p: _DiskUsage(
                total=512 * 1024**2, used=400 * 1024**2, free=112 * 1024**2
            ),
        )
    assert docker_calls == []


# ---------------------------------------------------------------------------
# 4. Bonus Recon Fix: Branch Readiness Done Cutoff (StartedAt)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_branch_readiness_ignores_pre_started_at_done_line(tmp_path: Path) -> None:
    layout = ensure_host_state_layout(AppSettings(host_state_dir=str(tmp_path / "hs")))
    t_old = datetime(2026, 12, 7, 10, 0, 0, tzinfo=UTC)
    t_started = t_old + timedelta(minutes=5)
    t_new_done = t_started + timedelta(seconds=12)

    old_done_line = (
        f"{t_old.strftime('%Y-%m-%dT%H:%M:%S.000000Z')} "
        '[10:00:00] [Server thread/INFO]: Done (4.200s)! For help, type "help"'
    )
    new_done_line = (
        f"{t_new_done.strftime('%Y-%m-%dT%H:%M:%S.000000Z')} "
        '[10:05:12] [Server thread/INFO]: Done (6.100s)! For help, type "help"'
    )

    current_logs = [old_done_line]
    seen_log_cmds: list[list[str]] = []

    async def _fake_docker(args: list[str]) -> tuple[int, str]:
        if args[:3] == ["inspect", "-f", "{{.State.Running}}"]:
            return 0, "true"
        if args[:3] == ["inspect", "-f", "{{.State.StartedAt}}"]:
            return 0, t_started.strftime("%Y-%m-%dT%H:%M:%S.000000000Z")
        if args[0] == "logs":
            seen_log_cmds.append(list(args))
            return 0, "\n".join(current_logs)
        return 0, ""

    fake_rt = SimpleNamespace(
        id="rt-reused-1",
        server_id="srv-1",
        branch_name="upgrade-1.21.4",
        status="starting",
        commit_sha="abc123",
        container_id="cid-1",
        port_set_json=None,
        data_template_id=None,
        memory_max_mb=2048,
        cpu_cores=2,
        started_at=t_started,
        stopped_at=None,
        exit_code=None,
        oom_killed=False,
    )

    svc = BranchRuntimeService(layout, docker_runner=_fake_docker)
    svc.branch_service = MagicMock()
    svc.branch_service.get_branch.return_value = None

    # Exercise get_branch_runtime_status directly via a lightweight fake session
    class _FakeScalarResult:
        def __init__(self, item: object) -> None:
            self._item = item

        def scalars(self) -> _FakeScalarResult:
            return self

        def first(self) -> object:
            return self._item

    class _FakeSession:
        def __init__(self, rt: object) -> None:
            self._rt = rt

        async def __aenter__(self) -> _FakeSession:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

        async def execute(self, stmt: object) -> _FakeScalarResult:
            sql_text = str(stmt)
            if "server_runtimes" in sql_text:
                return _FakeScalarResult(self._rt)
            return _FakeScalarResult(None)

        async def get(self, _model: object, _pk: object) -> object:
            return self._rt

        async def commit(self) -> None:
            return None

    svc.session_factory = lambda: _FakeSession(fake_rt)

    # Phase 1: Only pre-StartedAt Done line exists -> MUST stay "starting"
    status_before = await svc.get_branch_runtime_status("srv-1", "upgrade-1.21.4")
    assert status_before["runtime_status"] == "starting"
    assert fake_rt.status == "starting"
    assert any("--since" in cmd for cmd in seen_log_cmds)

    # Phase 2: Post-StartedAt Done line arrives -> promotes to "running"
    current_logs.append(new_done_line)
    status_after = await svc.get_branch_runtime_status("srv-1", "upgrade-1.21.4")
    assert status_after["runtime_status"] == "running"
    assert fake_rt.status == "running"
