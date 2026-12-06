"""Regression tests for v0.1.1 Wave 3: Health Gate D6, parsers, auto-LEC, bytecode guard,
container/branch runtimes, tree scanning, branch isolation, preflight, and resource hygiene.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import struct
import sys
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.config import AppSettings
from app.core.container_hardening import NON_ROOT_TMP_ENV, apply_non_root_tmp_env
from app.core.exceptions import ConflictError
from app.core.host_state import HostStateLayout, ensure_host_state_layout
from app.modules.plugin.application.branch_plugins import resolve_branch_lockfile
from app.modules.plugin.infrastructure.jar_metadata_parser import (
    detect_jar_required_java_version,
    parse_jar_metadata,
)
from app.modules.server.application.services.import_service import (
    cleanup_old_staging_directories,
)
from app.modules.versioning.application.modpack_upgrade_service import (
    ModpackUpgradeService,
)
from app.modules.versioning.application.refresh_orchestrator import (
    LiveRefreshRequest,
    _compute_upgrade_superseded_paths,
)
from app.modules.versioning.application.upgrade_health_gate import (
    CHECK_LOCAL_SLP,
    CHECK_STARTUP_LOG,
    STEP_1_STDOUT_DONE,
    STEP_2_TCP_RCON_FLUSH,
    UpgradeHealthGateEvaluator,
)
from app.modules.versioning.domain.lockfile import (
    LecRef,
    LoaderRef,
    LockfileV21,
)
from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas
from app.modules.versioning.infrastructure.branch_runtime_service import (
    BranchRuntimeService,
    build_branch_docker_create_args,
)
from app.modules.versioning.infrastructure.clean_export import (
    CleanExportRequest,
    CleanExportService,
)
from app.modules.versioning.infrastructure.curseforge_adapter import (
    download_curseforge_plan_files,
    parse_curseforge_zip,
)
from app.modules.versioning.infrastructure.mc_slp import SlpProbeResult
from app.modules.versioning.infrastructure.modpack_parser import (
    InstallPlan,
    InstallPlanFile,
    InstallPlanOverride,
)
from app.modules.versioning.infrastructure.server_tree_scanner import scan_server_tree
from app.modules.versioning.infrastructure.test_env import build_test_container_env

_POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only versioning/git/worktree test",
)


def _make_layout(tmp_path: Path) -> HostStateLayout:
    return ensure_host_state_layout(AppSettings(host_state_dir=str(tmp_path / "host_state")))


def _make_classfile_bytes(java_major: int) -> bytes:
    """Build a minimal valid JVM .class header (magic + minor=0 + major=44+java_major)."""
    return b"\xca\xfe\xba\xbe" + struct.pack(">HH", 0, 44 + java_major) + b"\x00\x01"


def _make_jar_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# CV-11 (D6): Health Gate Check 1 fatal stdout/banner & Check 2 SLP target_mc
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cv11_health_gate_fails_check2_on_slp_version_mismatch_downgrade(
    tmp_path: Path,
) -> None:
    """D6: Downgrade from 1.21.4 to 1.20.4 MUST fail Check 2 if 1.21.4 booted."""
    (tmp_path / "world").mkdir()
    evaluator = UpgradeHealthGateEvaluator(
        container_started_at=datetime.now(UTC) - timedelta(seconds=1),
        server_root=tmp_path,
        target_mc="1.20.4",
        get_stdout_since=AsyncMock(
            return_value=['[12:00:01 INFO]: Done (2.1s)! For help, type "help"']
        ),
        liveness_check=AsyncMock(return_value=True),
        slp_probe=AsyncMock(
            return_value=SlpProbeResult(reachable=True, latency_ms=4, version_name="Paper 1.21.4")
        ),
        rcon_client=None,
        boot_timeout_seconds=5,
        poll_interval_seconds=0.01,
        mtime_max_wait_seconds=0.05,
        _allow_test_timeout=True,
    )
    res = await evaluator.evaluate()
    assert res.passed is False
    assert res.failed_step == STEP_2_TCP_RCON_FLUSH
    assert "1.21.4" in (res.reason or "")
    assert "1.20.4" in (res.reason or "")
    check_map = {c["id"]: c for c in res.checks}
    assert check_map[CHECK_LOCAL_SLP]["status"] == "failed"


@pytest.mark.asyncio
async def test_cv11_health_gate_fails_check1_on_fatal_stdout_and_wrong_banner(
    tmp_path: Path,
) -> None:
    """D6: Check 1 detects fatal JVM errors and mismatched startup version banner."""
    # 1. Fatal UnsupportedClassVersionError in stdout fails Check 1 immediately
    eval_fatal = UpgradeHealthGateEvaluator(
        container_started_at=datetime.now(UTC) - timedelta(seconds=1),
        server_root=tmp_path,
        target_mc="1.21.4",
        get_stdout_since=AsyncMock(
            return_value=[
                "java.lang.UnsupportedClassVersionError: com/example/Mod "
                "(class file version 69.0)"
            ]
        ),
        liveness_check=AsyncMock(return_value=True),
        slp_probe=AsyncMock(
            return_value=SlpProbeResult(reachable=True, latency_ms=2, version_name="1.21.4")
        ),
        rcon_client=None,
        boot_timeout_seconds=5,
        poll_interval_seconds=0.01,
        _allow_test_timeout=True,
    )
    res_fatal = await eval_fatal.evaluate()
    assert res_fatal.passed is False
    assert res_fatal.failed_step == STEP_1_STDOUT_DONE
    assert "UnsupportedClassVersionError" in (res_fatal.reason or "")

    # 2. Wrong startup version banner fails Check 1
    eval_banner = UpgradeHealthGateEvaluator(
        container_started_at=datetime.now(UTC) - timedelta(seconds=1),
        server_root=tmp_path,
        target_mc="1.20.4",
        get_stdout_since=AsyncMock(
            return_value=[
                "[12:00:00 INFO]: Starting minecraft server version 1.21.4",
                '[12:00:01 INFO]: Done (1.0s)! For help, type "help"',
            ]
        ),
        liveness_check=AsyncMock(return_value=True),
        slp_probe=AsyncMock(
            return_value=SlpProbeResult(reachable=True, latency_ms=2, version_name="1.21.4")
        ),
        rcon_client=None,
        boot_timeout_seconds=5,
        poll_interval_seconds=0.01,
        _allow_test_timeout=True,
    )
    res_banner = await eval_banner.evaluate()
    assert res_banner.passed is False
    assert res_banner.failed_step == STEP_1_STDOUT_DONE
    check_map = {c["id"]: c for c in res_banner.checks}
    assert check_map[CHECK_STARTUP_LOG]["status"] == "failed"


# ---------------------------------------------------------------------------
# MP-08: Forge/NeoForge displayTest = "NONE" is NOT client-only
# ---------------------------------------------------------------------------


def test_mp08_forge_display_test_none_not_client_only() -> None:
    toml_bytes = (
        b'modLoader="javafml"\n'
        b'loaderVersion="[47,)"\n'
        b'license="MIT"\n'
        b"[[mods]]\n"
        b'modId="serverlib"\n'
        b'version="1.0.0"\n'
        b'displayName="ServerLib"\n'
        b'displayTest="NONE"\n'
    )
    jar_bytes = _make_jar_bytes({"META-INF/mods.toml": toml_bytes})
    meta = parse_jar_metadata(jar_bytes, preferred_server_type="forge")
    assert meta.mod_id == "serverlib"
    assert meta.is_client_only is False
    assert meta.environment == "both"

    # Explicit clientSideOnly=true MUST still be flagged client-only
    client_toml = b"clientSideOnly=true\n" + toml_bytes
    client_jar = _make_jar_bytes({"META-INF/mods.toml": client_toml})
    client_meta = parse_jar_metadata(client_jar, preferred_server_type="neoforge")
    assert client_meta.is_client_only is True


# ---------------------------------------------------------------------------
# MP-23 / CV-22: MR-JAR-safe Java bytecode version scanner
# ---------------------------------------------------------------------------


def test_mp23_mrjar_bytecode_scanner_detects_java25_and_ignores_mrjar_versions() -> None:
    # Base class is Java 25 (major 69) -> MUST report 25
    j25_jar = _make_jar_bytes(
        {
            "META-INF/MANIFEST.MF": b"Manifest-Version: 1.0\n",
            "com/example/Main.class": _make_classfile_bytes(25),
        }
    )
    assert detect_jar_required_java_version(j25_jar) == 25
    meta25 = parse_jar_metadata(j25_jar)
    assert meta25.required_java_version == 25

    # Valid MR-JAR: base class is Java 17, META-INF/versions/25/ has Java 25,
    # and module-info.class is Java 21 -> MUST report 17 (no false positive!)
    mr_jar = _make_jar_bytes(
        {
            "META-INF/MANIFEST.MF": b"Manifest-Version: 1.0\nMulti-Release: true\n",
            "com/example/Base.class": _make_classfile_bytes(17),
            "module-info.class": _make_classfile_bytes(21),
            "META-INF/versions/25/com/example/Base.class": _make_classfile_bytes(25),
        }
    )
    assert detect_jar_required_java_version(mr_jar) == 17


# ---------------------------------------------------------------------------
# MP-21: CurseForge resilience, skipped_client_entries, and overrides/mods filter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mp21_curseforge_modrinth_outage_resilience_and_override_filter(
    tmp_path: Path,
) -> None:
    from app.api.v1.routers.modpacks_upgrades import _filter_downloaded_client_only_jars

    # 1. Modrinth lookup raising RuntimeError during CurseForge inspect/download must not crash
    failing_modrinth = MagicMock()
    failing_modrinth.classify_client_only_jars_by_sha512 = AsyncMock(
        side_effect=RuntimeError("Modrinth 503 Service Unavailable")
    )

    cf_zip_path = tmp_path / "cf_pack.zip"
    manifest = {
        "minecraft": {
            "version": "1.21.1",
            "modLoaders": [{"id": "fabric-0.16.10", "primary": True}],
        },
        "manifestType": "minecraftModpack",
        "manifestVersion": 1,
        "name": "CF Pack",
        "version": "1.0.0",
        "overrides": "overrides",
        "files": [],
    }
    cf_zip_path.write_bytes(
        _make_jar_bytes(
            {
                "manifest.json": json.dumps(manifest).encode("utf-8"),
                "overrides/mods/client-hud.jar": _make_jar_bytes(
                    {"fabric.mod.json": b'{"schemaVersion":1,"id":"hud","environment":"both"}'}
                ),
            }
        )
    )
    plan, _ = await parse_curseforge_zip(
        cf_zip_path,
        api_key="dummy-key",
        modrinth_client=failing_modrinth,
    )
    assert "modrinth_client_filter_unavailable" in plan.warnings

    # 2. Download path populates skipped_client_entries when Modrinth marks client-only
    cas = ArtifactCas(tmp_path / "cas")
    jar_data = _make_jar_bytes(
        {
            "fabric.mod.json": json.dumps(
                {"schemaVersion": 1, "id": "iris", "environment": "client"}
            ).encode()
        }
    )
    sha256 = cas.put_bytes(jar_data)
    sha512 = hashlib.sha512(jar_data).hexdigest()
    sha1 = hashlib.sha1(jar_data).hexdigest()

    cf_plan = InstallPlan(
        source="curseforge",
        project_id="1",
        version_id="1",
        version_label="CF Test",
        index_sha256="d" * 64,
        mc_version="1.21.1",
        loader_id="fabric",
        loader_version="0.16.10",
        files=(
            InstallPlanFile(
                path="mods/iris.jar",
                sha1=sha1,
                sha512=sha512,
                sha256=sha256,
                size=len(jar_data),
                downloads=("https://edge.forgecdn.net/files/1/iris.jar",),
                env_server="required",
                optional=False,
            ),
        ),
        overrides=(),
    )
    cf_modrinth = MagicMock()
    cf_modrinth.classify_client_only_jars_by_sha512 = AsyncMock(
        return_value=({sha512}, {}, {})
    )
    updated_plan, _ = await download_curseforge_plan_files(
        cf_plan, cas, modrinth_client=cf_modrinth
    )
    assert len(updated_plan.files) == 0
    assert any(e.path == "mods/iris.jar" for e in updated_plan.skipped_client_entries)
    assert any(w.startswith("client_heavy_modpack_detected:") for w in updated_plan.warnings)

    # 3. _filter_downloaded_client_only_jars filters client-only JAR in overrides/mods/
    override_jar = _make_jar_bytes(
        {
            "fabric.mod.json": json.dumps(
                {"schemaVersion": 1, "id": "sodium", "environment": "client"}
            ).encode()
        }
    )
    ov_plan = InstallPlan(
        source="curseforge",
        project_id="1",
        version_id="1",
        version_label="Override Filter",
        index_sha256="e" * 64,
        mc_version="1.21.1",
        loader_id="fabric",
        loader_version="0.16.10",
        files=(),
        overrides=(
            InstallPlanOverride(
                path="mods/sodium-override.jar",
                archive_path="overrides/mods/sodium-override.jar",
                source_layer="overrides",
                classification="A-JAR",
                sha256=hashlib.sha256(override_jar).hexdigest(),
                sha512=hashlib.sha512(override_jar).hexdigest(),
                sha1=hashlib.sha1(override_jar).hexdigest(),
                size=len(override_jar),
            ),
        ),
    )
    ov_blobs = {"mods/sodium-override.jar": override_jar}
    filtered_plan, dropped = _filter_downloaded_client_only_jars(
        ov_plan, cas, {}, ov_blobs
    )
    assert "mods/sodium-override.jar" in dropped
    assert "mods/sodium-override.jar" not in ov_blobs
    assert len(filtered_plan.overrides) == 0
    assert any(e.path == "mods/sodium-override.jar" for e in filtered_plan.skipped_client_entries)


# ---------------------------------------------------------------------------
# MP-14 / MP-15 / MP-17: Non-root HOME/XDG, branch user_jvm_args, starting status
# ---------------------------------------------------------------------------


def test_mp14_non_root_tmp_env_applied_across_containers(tmp_path: Path) -> None:
    env: dict[str, str] = {}
    apply_non_root_tmp_env(env)
    for key, val in NON_ROOT_TMP_ENV.items():
        assert env[key] == val

    # Existing custom HOME is preserved via setdefault
    custom_env = {"HOME": "/custom"}
    apply_non_root_tmp_env(custom_env)
    assert custom_env["HOME"] == "/custom"
    assert custom_env["XDG_CACHE_HOME"] == "/tmp/.cache"

    # test_env.build_test_container_env includes HOME/XDG_*
    strat = SimpleNamespace(driver="none")
    test_env = build_test_container_env(
        server_type="paper", minecraft_version="1.21.4", strategy=strat  # type: ignore[arg-type]
    )
    assert test_env["HOME"] == "/tmp"
    assert test_env["XDG_CACHE_HOME"] == "/tmp/.cache"
    assert test_env["XDG_CONFIG_HOME"] == "/tmp/.config"

    # branch container create args include HOME/XDG_*
    args = build_branch_docker_create_args(
        container_name="onx-br-test",
        image="eclipse-temurin:21-jre-jammy",
        network="onx-internal",
        port_set=None,
        memory_min_mb=1024,
        memory_max_mb=2048,
        cpu_cores=2,
        export_root=tmp_path,
        host_mount=str(tmp_path),
        uid=1000,
        gid=1000,
        server_id="srv1",
        branch_name="dev",
        runtime_id="rt1",
        commit_sha="a" * 40,
        cmd=["java", "-jar", "server.jar"],
    )
    assert "HOME=/tmp" in args
    assert "XDG_CACHE_HOME=/tmp/.cache" in args
    assert "XDG_CONFIG_HOME=/tmp/.config" in args


def test_mp15_clean_export_writes_xms_xmx_active_processor_count(tmp_path: Path) -> None:
    layout = _make_layout(tmp_path)
    svc = CleanExportService(layout)
    dest = tmp_path / "export"
    dest.mkdir()
    lf = LockfileV21(
        format=2,
        mc="1.21.1",
        loader=LoaderRef(id="neoforge", version="21.1.92"),
        base_overrides={},
        files=(),
    )
    req = CleanExportRequest(
        server_id="srv1",
        server_root=tmp_path,
        commit_sha="a" * 40,
        destination=dest,
        lockfile=lf,
        jvm_args="-XX:+UseG1GC",
        memory_min_mb=1024,
        memory_max_mb=4096,
        cpu_cores=4,
    )
    svc._inject_class_d(dest, req)
    jvm_text = (dest / "user_jvm_args.txt").read_text(encoding="utf-8")
    assert "-Xms1024M" in jvm_text
    assert "-Xmx4096M" in jvm_text
    assert "-XX:ActiveProcessorCount=4" in jvm_text
    assert "-XX:+UseG1GC" in jvm_text


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_mp15_get_branch_runtime_status_no_stale_fallback_when_runtime_none(
    tmp_path: Path,
) -> None:
    """When runtime is None, status MUST be None even if branch_row.runtime_status was 'running'."""
    layout = _make_layout(tmp_path)
    fake_branch_row = SimpleNamespace(
        name="dev",
        runtime_status="running",
        active_runtime_id=None,
        active_commit_sha="a" * 40,
        active_data_template_id=None,
        port_set_json=None,
    )

    class _FakeExecResult:
        def __init__(self, item: Any) -> None:
            self._item = item

        def scalars(self) -> Any:
            return self

        def first(self) -> Any:
            return self._item

    class _FakeSession:
        def __init__(self) -> None:
            self._calls = 0

        async def __aenter__(self) -> _FakeSession:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def execute(self, *_a: Any, **_kw: Any) -> _FakeExecResult:
            self._calls += 1
            # 1st query: Runtime -> None; 2nd: Branch -> stale row; 3rd: TestRun -> None
            if self._calls == 2:
                return _FakeExecResult(fake_branch_row)
            return _FakeExecResult(None)

        async def get(self, *_a: Any, **_kw: Any) -> None:
            return None

    svc = BranchRuntimeService(
        layout=layout,
        session_factory=lambda: _FakeSession(),
        docker_runner=AsyncMock(return_value=(0, "")),
    )
    status = await svc.get_branch_runtime_status("srv1", "dev")
    assert status["runtime_status"] is None
    assert status["container_provisioned"] is False


# ---------------------------------------------------------------------------
# CV-23 / CV-24: Large-world pruning, .fabric cleanup, vanilla lec, fail-closed
# ---------------------------------------------------------------------------


def test_cv23_scan_server_tree_prunes_world_dirs_and_supersedes_full_fabric(
    tmp_path: Path,
) -> None:
    root = tmp_path / "srv"
    root.mkdir()
    (root / "server.properties").write_text("server-port=25565\n", encoding="utf-8")
    (root / "world").mkdir()
    (root / "world" / "region.mca").write_bytes(b"x" * 1024)
    (root / "world_nether").mkdir()
    (root / "world_nether" / "big.mca").write_bytes(b"y" * 1024)

    report = scan_server_tree(root, max_total_bytes=256, prune_worlds=True)
    assert report.truncated is False
    assert "world" in report.skipped_dirs
    assert "world_nether" in report.skipped_dirs
    assert all(not f.path.startswith("world") for f in report.files)

    # Full .fabric directory (including .fabric/remappedJars) is superseded
    deployed = LockfileV21(
        format=2,
        mc="1.20.4",
        loader=LoaderRef(id="fabric", version="0.15.11"),
        base_overrides={},
        files=(),
    )
    target = LockfileV21(
        format=2,
        mc="1.21.1",
        loader=LoaderRef(id="fabric", version="0.16.10"),
        base_overrides={},
        files=(),
    )
    req = LiveRefreshRequest(
        server_id="srv1",
        live_dir=root,
        staging_dir=tmp_path / "staging",
        export_bytes=1,
        deployed_lockfile=deployed,
        target_lockfile=target,
        force_full_upgrade_path=True,
    )
    superseded = _compute_upgrade_superseded_paths(root, tmp_path / "staging", req)
    assert ".fabric" in superseded


def test_cv24_vanilla_clears_lec_and_resolve_branch_lockfile_fails_closed(
    tmp_path: Path,
) -> None:
    current_lf = LockfileV21(
        format=2,
        mc="1.21.1",
        loader=LoaderRef(id="fabric", version="0.16.10"),
        base_overrides={},
        lec=LecRef(key="fabric/1.21.1/0.16.10/1.0.1"),
        files=(),
    )
    upgrade_stub = SimpleNamespace(
        target_mc="1.21.1",
        target_loader_id="vanilla",
        target_loader_version="1.21.1",
        target_lec_key=None,
    )
    built = ModpackUpgradeService._build_target_lockfile(
        upgrade_stub,
        current_lockfile=current_lf,
        target_files=[],
        new_base_overrides={},
        plan=None,
    )
    assert built.lec is None
    assert built.loader.id == "vanilla"

    # resolve_branch_lockfile returns None for missing non-main branch instead of main
    layout = _make_layout(tmp_path)
    srv_root = tmp_path / "srv"
    srv_root.mkdir()
    from app.modules.versioning.application.lockfile_service import LockfileService

    LockfileService(layout).write("srv1", current_lf)
    assert resolve_branch_lockfile("srv1", srv_root, "feature-missing", layout=layout) is None
    assert resolve_branch_lockfile("srv1", srv_root, "main", layout=layout) is not None


# ---------------------------------------------------------------------------
# CV-12 / MP-22: Staging TTL GC & safe bounded import_max_zip_size_mb default
# ---------------------------------------------------------------------------


def test_cv12_mp22_staging_ttl_gc_and_bounded_zip_default(tmp_path: Path) -> None:
    assert AppSettings().import_max_zip_size_mb == 1024

    hs_root = tmp_path / "host_state"
    old_pack = hs_root / "staging" / "modpacks" / "srv1" / "pack-old"
    active_pack = hs_root / "staging" / "modpacks" / "srv1" / "pack-active"
    old_upg = hs_root / "staging" / "upgrades" / "srv1" / "upg-old"
    fresh_upg = hs_root / "staging" / "upgrades" / "srv1" / "upg-fresh"
    for d in (old_pack, active_pack, old_upg, fresh_upg):
        d.mkdir(parents=True)
        (d / "marker.txt").write_text("ok", encoding="utf-8")

    old_ts = datetime.now(UTC).timestamp() - (48 * 3600)
    os.utime(old_pack, (old_ts, old_ts))
    os.utime(active_pack, (old_ts, old_ts))
    os.utime(old_upg, (old_ts, old_ts))

    deleted = cleanup_old_staging_directories(
        staging_root=tmp_path / "imports",
        max_age_seconds=24 * 3600,
        host_state_root=hs_root,
        active_ids={"pack-active"},
    )
    assert deleted == 2
    assert not old_pack.exists()
    assert not old_upg.exists()
    assert active_pack.exists()
    assert fresh_upg.exists()


# ---------------------------------------------------------------------------
# CV-12: Discard cleans up upgrade-* branch ONLY when in_place=False
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cv12_cleanup_ephemeral_upgrade_branch_respects_in_place_guard(
    tmp_path: Path,
) -> None:
    layout = _make_layout(tmp_path)
    git_branch_svc = MagicMock()
    git_branch_svc.delete_branch = MagicMock()
    branch_rt_svc = MagicMock()
    branch_rt_svc.stop_branch_runtime = AsyncMock()

    svc = ModpackUpgradeService(
        layout=layout,
        session_factory=MagicMock(),
        upgrade_repo=MagicMock(),
        git_branch_service=git_branch_svc,
        branch_runtime_service=branch_rt_svc,
    )

    # 1. in_place=True user branch MUST NEVER be deleted even if named upgrade-*
    in_place_upg = SimpleNamespace(
        upgrade_branch="upgrade-custom",
        matrix_json={"branch_policy": {"in_place": True}},
    )
    await svc._cleanup_ephemeral_upgrade_branch("srv1", tmp_path, in_place_upg)
    git_branch_svc.delete_branch.assert_not_called()

    # 2. Non-upgrade-* branch MUST NEVER be deleted
    user_branch_upg = SimpleNamespace(
        upgrade_branch="dev",
        matrix_json={"branch_policy": {"in_place": False}},
    )
    await svc._cleanup_ephemeral_upgrade_branch("srv1", tmp_path, user_branch_upg)
    git_branch_svc.delete_branch.assert_not_called()

    # 3. Ephemeral upgrade-* branch with in_place=False IS stopped and deleted
    ephemeral_upg = SimpleNamespace(
        upgrade_branch="upgrade-1.21.4-abcd",
        matrix_json={"branch_policy": {"in_place": False}},
    )
    await svc._cleanup_ephemeral_upgrade_branch("srv1", tmp_path, ephemeral_upg)
    branch_rt_svc.stop_branch_runtime.assert_awaited_once_with(
        "srv1", Path(os.path.abspath(str(tmp_path))), "upgrade-1.21.4-abcd"
    )
    git_branch_svc.delete_branch.assert_called_once()


# ---------------------------------------------------------------------------
# CV-20 / MP-18: Preflight dirty worktree fails BEFORE quiesce/backup & merge_conflicts persisted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cv20_apply_advanced_preflight_blocks_dirty_worktree_before_backup(
    tmp_path: Path,
) -> None:
    layout = _make_layout(tmp_path)
    wt = tmp_path / "wt"
    wt.mkdir()
    upgrade_row = SimpleNamespace(
        id="upg1",
        server_id="srv1",
        status="staging",
        upgrade_branch="upgrade-1.21.4",
        target_mc="1.21.4",
        data_template_id="upg-tpl-1",
        matrix_json={"branch_policy": {"targets_main": True, "in_place": False}},
    )
    repo = MagicMock()
    repo.get = AsyncMock(return_value=upgrade_row)

    git_branch_svc = MagicMock()
    git_branch_svc.get_branch = MagicMock(
        return_value=SimpleNamespace(name="upgrade-1.21.4", sha="a" * 40, worktree_path=wt)
    )
    git_branch_svc.has_uncommitted_changes = MagicMock(return_value=True)

    refresh_svc = MagicMock()
    refresh_svc.refresh = AsyncMock()

    svc = ModpackUpgradeService(
        layout=layout,
        session_factory=MagicMock(),
        upgrade_repo=repo,
        git_branch_service=git_branch_svc,
    )
    with pytest.raises(ConflictError, match="uncommitted changes"):
        await svc.apply_advanced_upgrade_to_live(
            "upg1", server_root=tmp_path, refresh_service=refresh_svc
        )
    refresh_svc.refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_cv20_merge_conflicts_persisted_in_matrix_json_and_response() -> None:
    from app.api.v1.routers.modpacks_upgrades import _upgrade_to_response

    now = datetime.now(UTC)
    conflict_item = {
        "path": "config/server.yml",
        "key_path": "difficulty",
        "reason": "both_modified",
        "base": "normal",
        "ours": "hard",
        "theirs": "peaceful",
    }
    row = SimpleNamespace(
        id="upg-c1",
        server_id="srv1",
        kind="server_upgrade",
        mode="advanced",
        status="needs_resolution",
        source_mc="1.20.4",
        target_mc="1.21.4",
        source_loader_id="fabric",
        source_loader_version="0.15.11",
        target_loader_id="fabric",
        target_loader_version="0.16.10",
        target_lec_key=None,
        upgrade_branch="upgrade-1.21.4",
        operation_id=None,
        journal_id=None,
        previous_main_sha=None,
        target_main_sha=None,
        pre_upgrade_backup_id=None,
        class_c_snapshot_id=None,
        data_template_id=None,
        plan_json=None,
        matrix_json={
            "branch_policy": {"source_branch": "main", "in_place": False, "targets_main": True},
            "merge_conflicts": [conflict_item],
            "health_gate_skipped": True,
        },
        manual_blockers_json=None,
        pinned_until_confirm=False,
        health_gate_passed=False,
        error_code=None,
        error_message=None,
        confirmed_at=None,
        rolled_back_at=None,
        created_at=now,
        updated_at=now,
    )
    resp = _upgrade_to_response(row)
    assert resp.merge_conflicts == [conflict_item]
    assert resp.matrix is not None and resp.matrix["merge_conflicts"] == [conflict_item]
    # CV-13: health_gate_skipped yields health_gate_passed=None
    assert resp.health_gate_passed is None


# ---------------------------------------------------------------------------
# CV-22: plan_upgrade emits downgrade_world_and_config_warning when target_mc < source_mc
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cv22_plan_upgrade_emits_downgrade_warning(tmp_path: Path) -> None:
    layout = _make_layout(tmp_path)
    current_lf = LockfileV21(
        format=2,
        mc="1.21.4",
        loader=LoaderRef(id="paper", version="130"),
        base_overrides={},
        files=(),
    )
    created_payload: dict[str, Any] = {}

    async def _fake_create(**kwargs: Any) -> Any:
        created_payload.update(kwargs)
        return SimpleNamespace(id="upg-down", **kwargs)

    repo = MagicMock()
    repo.create = AsyncMock(side_effect=_fake_create)
    repo.list_for_server = AsyncMock(return_value=[])

    svc = ModpackUpgradeService(
        layout=layout,
        session_factory=MagicMock(),
        upgrade_repo=repo,
    )
    await svc.plan_upgrade(
        "srv1",
        target_mc="1.20.4",
        target_loader=LoaderRef(id="paper", version="496"),
        mode="simple",
        current_lockfile=current_lf,
    )
    matrix_json = created_payload["matrix_json"]
    assert "downgrade_world_and_config_warning" in matrix_json
    assert "1.21.4" in matrix_json["downgrade_world_and_config_warning"]
    assert "1.20.4" in matrix_json["downgrade_world_and_config_warning"]


# ---------------------------------------------------------------------------
# CV-24: Marketplace search respects optional branch query parameter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cv24_marketplace_search_uses_branch_lockfile_mc_and_loader(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from app.api.v1.routers import plugins as plugins_router
    from app.modules.plugin.application import branch_plugins

    captured: dict[str, Any] = {}

    class _FakeProvider:
        async def search(self, _query: str, **kwargs: Any) -> Any:
            captured.update(kwargs)
            return SimpleNamespace(items=[], total_hits=0)

    fake_server = SimpleNamespace(
        id="srv1",
        server_type="paper",
        minecraft_version="1.20.4",
        deployment=SimpleNamespace(server_dir=str(tmp_path)),
    )
    branch_lf = LockfileV21(
        format=2,
        mc="1.21.4",
        loader=LoaderRef(id="fabric", version="0.16.10"),
        base_overrides={},
        files=(),
    )

    monkeypatch.setattr(plugins_router, "build_plugin_catalog_provider", lambda: _FakeProvider())
    monkeypatch.setattr(
        plugins_router, "_load_server_aggregate", AsyncMock(return_value=fake_server)
    )
    monkeypatch.setattr(
        branch_plugins, "resolve_branch_lockfile", lambda *_a, **_kw: branch_lf
    )

    await plugins_router.search_marketplace(
        server_id="srv1",
        query="lithium",
        limit=20,
        offset=0,
        project_type=None,
        loader="",
        sort="relevance",
        game_version=None,
        compatible_only=True,
        branch="feature-fabric-1214",
    )
    assert captured["project_type"] == "mod"
    assert captured["loader"] == "fabric"
    assert captured["game_version"] == "1.21.4"


# ---------------------------------------------------------------------------
# CV-13: execute_simple_upgrade honors run_health_gate=False & leaves server stopped
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cv13_execute_simple_upgrade_honors_run_health_gate_false(
    tmp_path: Path,
) -> None:
    from app.modules.versioning.application.lockfile_service import LockfileService

    layout = _make_layout(tmp_path)
    srv_root = tmp_path / "srv"
    srv_root.mkdir()
    prev_lf = LockfileV21(
        format=2,
        mc="1.20.4",
        loader=LoaderRef(id="vanilla", version="1.20.4"),
        base_overrides={},
        files=(),
    )
    LockfileService(layout).write("srv1", prev_lf)

    upgrade_row = SimpleNamespace(
        id="upg-hg-off",
        server_id="srv1",
        mode="simple",
        status="planned",
        source_mc="1.20.4",
        target_mc="1.21.4",
        source_loader_id="vanilla",
        source_loader_version="1.20.4",
        target_loader_id="vanilla",
        target_loader_version="1.21.4",
        target_lec_key=None,
        plan_json=None,
        matrix_json={
            "source_mc": "1.20.4",
            "target_mc": "1.21.4",
            "source_loader": {"id": "vanilla", "version": "1.20.4"},
            "target_loader": {"id": "vanilla", "version": "1.21.4"},
            "entries": [],
            "branch_policy": {"source_branch": "main", "in_place": False, "targets_main": True},
        },
        pre_upgrade_backup_id=None,
        class_c_snapshot_id=None,
    )
    status_updates: list[tuple[str, dict[str, Any]]] = []

    async def _fake_update(_upg_id: str, status: str, **kw: Any) -> Any:
        status_updates.append((status, kw))
        return upgrade_row

    repo = MagicMock()
    repo.get = AsyncMock(return_value=upgrade_row)
    repo.update_status = AsyncMock(side_effect=_fake_update)
    repo.list_for_server = AsyncMock(return_value=[])

    captured_req: list[LiveRefreshRequest] = []

    async def _fake_refresh(req: LiveRefreshRequest, **_kw: Any) -> Any:
        captured_req.append(req)
        return SimpleNamespace(
            rolled_back=False,
            journal=SimpleNamespace(journal_id="j1", target_main_sha=None),
            pre_upgrade_backup_id="bk1",
            class_c_snapshot_id="c1",
        )

    refresh_svc = MagicMock()
    refresh_svc.refresh = AsyncMock(side_effect=_fake_refresh)
    refresh_svc._repository.list_retained_previous_trees = AsyncMock(return_value=[])
    refresh_svc._repository.get_active_for_server = AsyncMock(return_value=None)

    svc = ModpackUpgradeService(layout=layout, session_factory=MagicMock(), upgrade_repo=repo)
    svc._ensure_cas_and_lec = AsyncMock(return_value=([], None))  # type: ignore[method-assign]

    await svc.execute_simple_upgrade(
        "upg-hg-off",
        server_root=srv_root,
        refresh_service=refresh_svc,
        health_gate=None,
        run_health_gate=False,
        ensure_baseline_fn=AsyncMock(),
    )
    assert len(captured_req) == 1
    assert captured_req[0].run_health_gate is False
    assert status_updates[-1][0] == "active_pinned"
    assert status_updates[-1][1]["health_gate_passed"] is False
    assert status_updates[-1][1]["matrix_json"]["health_gate_skipped"] is True

