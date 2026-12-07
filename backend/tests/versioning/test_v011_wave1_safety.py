"""Wave 1 (`v0.1.1`) regression tests for data-safety, rollback, DooD health gate, and loaders."""

from __future__ import annotations

import json
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api.v1.routers.modpacks_upgrades import (
    _merge_modpack_server_properties,
    _reset_main_ref_and_sync_state,
    build_p55_upgrade_health_gate,
    install_modpack,
)
from app.api.v1.schemas.modpacks_upgrades import ModpackInstallRequest
from app.core.config import AppSettings
from app.core.event_bus import EventBus
from app.core.exceptions import ConflictError
from app.core.host_state import ensure_host_state_layout
from app.core.persistence.db import database
from app.modules.server.application.commands.start_server import (
    _is_live_tree_diverged_from_main,
)
from app.modules.server.application.services.jar_service import PaperBuildResolution
from app.modules.server.domain.value_objects import ServerType
from app.modules.server.infrastructure.models import ServerModel
from app.modules.versioning.application.loader_ref import derive_loader_ref_from_parts
from app.modules.versioning.application.lockfile_service import LockfileService
from app.modules.versioning.application.modpack_upgrade_service import (
    ModpackUpgradeService,
    _normalize_target_lec_key,
)
from app.modules.versioning.application.refresh_orchestrator import (
    LiveRefreshRequest,
    _compute_upgrade_superseded_paths,
    _restore_server_metadata_snapshot,
    _sync_server_metadata_from_lockfile,
)
from app.modules.versioning.domain.lockfile import (
    EnvServer,
    LoaderRef,
    LockfileFile,
    LockfileV21,
    Origin,
    dump_lockfile,
    parse_lec_key,
    parse_lockfile,
)
from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas
from app.modules.versioning.infrastructure.clean_export import (
    EXPORT_MARKER_NAME,
    CleanExportService,
    _unix_args_relpath,
)
from app.modules.versioning.infrastructure.git_repository import (
    LOCKFILE_RELPATH,
    MAIN_BRANCH,
)
from app.modules.versioning.infrastructure.lec_store import LecStore
from app.modules.versioning.infrastructure.upgrade_matrix import CompatibilityMatrix

_POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only versioning/git/worktree/live-refresh test",
)


def _init_git_repo_with_two_commits(
    tmp_path: Path,
    *,
    server_id: str,
) -> tuple[Any, Path, str, str]:
    """Create a host-state layout, bare repo, main worktree, and two lockfile commits."""
    settings = AppSettings(host_state_dir=str(tmp_path / "host-state"))
    layout = ensure_host_state_layout(settings)
    server_root = tmp_path / "server-root"
    server_root.mkdir(parents=True, exist_ok=True)

    repo_base = layout.repo_dir(server_id)
    repo_base.mkdir(parents=True, exist_ok=True)
    repo_git = repo_base / "repo.git"
    subprocess.run(
        ["git", "init", "--bare", "--initial-branch=main", str(repo_git)],
        check=True,
        capture_output=True,
    )

    main_wt = server_root / ".onx" / "worktrees" / MAIN_BRANCH
    main_wt.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", str(repo_git), str(main_wt)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(main_wt), "config", "user.email", "test@onx.local"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(main_wt), "config", "user.name", "ONX Test"],
        check=True,
    )

    lf_v1 = LockfileV21(
        format=2,
        mc="1.20.1",
        loader=LoaderRef(id="paper", version="100"),
        base_overrides={},
        files=(),
    )
    (main_wt / LOCKFILE_RELPATH).write_bytes(dump_lockfile(lf_v1))
    subprocess.run(["git", "-C", str(main_wt), "add", LOCKFILE_RELPATH], check=True)
    subprocess.run(["git", "-C", str(main_wt), "commit", "-m", "v1"], check=True)
    subprocess.run(["git", "-C", str(main_wt), "push", "origin", "main"], check=True)
    sha_v1 = subprocess.run(
        ["git", "-C", str(main_wt), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    lf_v2 = LockfileV21(
        format=2,
        mc="1.21.1",
        loader=LoaderRef(id="paper", version="113"),
        base_overrides={},
        files=(),
    )
    (main_wt / LOCKFILE_RELPATH).write_bytes(dump_lockfile(lf_v2))
    subprocess.run(["git", "-C", str(main_wt), "add", LOCKFILE_RELPATH], check=True)
    subprocess.run(["git", "-C", str(main_wt), "commit", "-m", "v2"], check=True)
    subprocess.run(["git", "-C", str(main_wt), "push", "origin", "main"], check=True)
    sha_v2 = subprocess.run(
        ["git", "-C", str(main_wt), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    # Seed live lockfile and host-state lockfile with v2 before rollback
    LockfileService(layout).write(server_id, lf_v2)
    (server_root / ".onx-manager").mkdir(parents=True, exist_ok=True)
    (server_root / ".onx-manager" / LOCKFILE_RELPATH).write_bytes(dump_lockfile(lf_v2))

    return layout, server_root, sha_v1, sha_v2


# ---------------------------------------------------------------------------
# CV-01: Advanced Mode Upgrade Rollback with str server_root
# ---------------------------------------------------------------------------


@_POSIX_ONLY
def test_cv01_reset_main_ref_and_sync_state_accepts_str_server_root(tmp_path: Path) -> None:
    server_id = f"srv-{uuid.uuid4().hex[:8]}"
    layout, server_root, sha_v1, _sha_v2 = _init_git_repo_with_two_commits(
        tmp_path, server_id=server_id
    )

    # Pass str(server_root) — previously crashed with TypeError on `server_root / ".onx"`.
    _reset_main_ref_and_sync_state(layout, str(server_root), server_id, sha_v1)

    repo_git = layout.repo_dir(server_id) / "repo.git"
    main_head = subprocess.run(
        ["git", "--git-dir", str(repo_git), "rev-parse", "refs/heads/main"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert main_head == sha_v1

    main_wt = server_root / ".onx" / "worktrees" / MAIN_BRANCH
    wt_head = subprocess.run(
        ["git", "-C", str(main_wt), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert wt_head == sha_v1

    host_lf = LockfileService(layout).read(server_id)
    assert host_lf is not None
    assert host_lf.mc == "1.20.1"
    live_lf = parse_lockfile((server_root / ".onx-manager" / LOCKFILE_RELPATH).read_bytes())
    assert live_lf.mc == "1.20.1"


# ---------------------------------------------------------------------------
# CV-02: DooD RCON & Local SLP Endpoint Resolution in Health Gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cv02_health_gate_resolves_dood_and_local_endpoints(tmp_path: Path) -> None:
    server_root = tmp_path / "srv"
    server_root.mkdir(parents=True, exist_ok=True)
    (server_root / "server.properties").write_text(
        "server-port=25565\nenable-rcon=true\nrcon.port=25575\nrcon.password=s3cr3t\n",
        encoding="utf-8",
    )
    (server_root / ".onx-manager").mkdir(parents=True, exist_ok=True)
    (server_root / ".onx-manager" / "rcon-runtime.json").write_text(
        json.dumps({"rcon_port": 25588, "container_rcon_port": 25575}),
        encoding="utf-8",
    )

    server = SimpleNamespace(
        id="srv-dood-test",
        root_path=str(server_root),
        primary_world="world",
        deployment_port=25599,
        port=25599,
        health_gate_boot_timeout_seconds=300,
        runtime=SimpleNamespace(external_id="onx-srv-dood-test"),
    )
    upgrade = SimpleNamespace(server_id="srv-dood-test", target_mc="1.21.1")

    inspect_payload = json.dumps(
        [
            {
                "State": {"Running": True, "StartedAt": "2026-01-01T00:00:00Z"},
                "NetworkSettings": {
                    "IPAddress": "172.20.0.15",
                    "Networks": {"onx-net": {"IPAddress": "172.20.0.15"}},
                    "Ports": {"25575/tcp": [{"HostIp": "127.0.0.1", "HostPort": "25588"}]},
                },
            }
        ]
    )

    async def _fake_create_subprocess_exec(*args: Any, **_kwargs: Any) -> Any:
        proc = MagicMock()
        out = (
            b"true|2026-01-01T00:00:00Z\n"
            if "-f" in args
            else inspect_payload.encode("utf-8")
        )
        proc.communicate = AsyncMock(return_value=(out, b""))
        proc.returncode = 0
        return proc

    connected_rcon: list[tuple[str, int, str]] = []

    class _FakeRcon:
        def __init__(self, host: str, port: int, password: str) -> None:
            connected_rcon.append((host, port, password))

        async def connect(self) -> None:
            return None

        async def close(self) -> None:
            return None

    # 1. DooD environment -> uses container IP + internal container ports
    with (
        patch("asyncio.create_subprocess_exec", side_effect=_fake_create_subprocess_exec),
        patch(
            "app.modules.server.infrastructure.providers.docker._is_dood_environment",
            return_value=True,
        ),
        patch(
            "app.modules.monitoring.infrastructure.rcon_client.AsyncRCONClient",
            _FakeRcon,
        ),
    ):
        gate = build_p55_upgrade_health_gate(upgrade, server, verify_public_network=False)  # type: ignore[arg-type]
        assert gate is not None
        assert gate._refresh_state is not None
        refreshed = await gate._refresh_state()
        assert refreshed["host"] == "172.20.0.15"
        assert refreshed["game_port"] == 25565
        await refreshed["rcon_client"].connect()
        assert connected_rcon[-1] == ("172.20.0.15", 25575, "s3cr3t")

    # 2. Local host environment -> uses 127.0.0.1 + published host ports
    with (
        patch("asyncio.create_subprocess_exec", side_effect=_fake_create_subprocess_exec),
        patch(
            "app.modules.server.infrastructure.providers.docker._is_dood_environment",
            return_value=False,
        ),
        patch(
            "app.modules.monitoring.infrastructure.rcon_client.AsyncRCONClient",
            _FakeRcon,
        ),
    ):
        gate_local = build_p55_upgrade_health_gate(upgrade, server, verify_public_network=False)  # type: ignore[arg-type]
        assert gate_local is not None
        assert gate_local._refresh_state is not None
        refreshed_local = await gate_local._refresh_state()
        assert refreshed_local["host"] == "127.0.0.1"
        assert refreshed_local["game_port"] == 25599
        await refreshed_local["rcon_client"].connect()
        assert connected_rcon[-1] == ("127.0.0.1", 25588, "s3cr3t")


# ---------------------------------------------------------------------------
# CV-04: Resolve "latest" Loader Versions Before LEC Key Creation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cv04_normalize_target_lec_key_resolves_latest_for_all_loaders() -> None:
    paper_res = PaperBuildResolution(
        mc_version="1.21.1",
        build_id=113,
        download_url="https://api.papermc.io/paper-1.21.1-113.jar",
        sha256="a" * 64,
        size=1024,
        java_min_major=21,
        channel="default",
    )

    with (
        patch(
            "app.modules.versioning.application.modpack_upgrade_service.resolve_paper_build",
            new=AsyncMock(return_value=paper_res),
        ) as mock_paper,
        patch(
            "app.modules.versioning.application.modpack_upgrade_service._resolve_purpur_latest_build",
            new=AsyncMock(return_value="2345"),
        ),
        patch(
            "app.modules.versioning.application.modpack_upgrade_service.resolve_forge_build",
            new=AsyncMock(return_value="1.20.1-47.4.23"),
        ),
        patch(
            "app.modules.versioning.application.modpack_upgrade_service.resolve_neoforge_build",
            new=AsyncMock(return_value="21.1.72"),
        ),
        patch(
            "app.modules.versioning.application.modpack_upgrade_service.resolve_quilt_loader_version",
            new=AsyncMock(return_value="0.26.4"),
        ),
        patch(
            "app.modules.versioning.application.modpack_upgrade_service._resolve_fabric_latest_loader_version",
            new=AsyncMock(return_value="0.16.9"),
        ),
        patch(
            "app.modules.versioning.application.modpack_upgrade_service.resolve_fabric_installer_version",
            new=AsyncMock(return_value="1.0.1"),
        ),
    ):
        paper_key = await _normalize_target_lec_key(
            None, target_mc="1.21.1", target_loader=LoaderRef(id="paper", version="latest")
        )
        assert paper_key == "paper/1.21.1/113"
        assert parse_lec_key(paper_key).version == "113"

        purpur_key = await _normalize_target_lec_key(
            None, target_mc="1.21.1", target_loader=LoaderRef(id="purpur", version="latest")
        )
        assert purpur_key == "purpur/1.21.1/2345"
        assert parse_lec_key(purpur_key).version == "2345"

        forge_key = await _normalize_target_lec_key(
            None, target_mc="1.20.1", target_loader=LoaderRef(id="forge", version="latest")
        )
        assert forge_key == "forge/1.20.1/47.4.23"
        assert parse_lec_key(forge_key).version == "47.4.23"

        neoforge_key = await _normalize_target_lec_key(
            None, target_mc="1.21.1", target_loader=LoaderRef(id="neoforge", version="latest")
        )
        assert neoforge_key == "neoforge/1.21.1/21.1.72"
        assert parse_lec_key(neoforge_key).version == "21.1.72"

        quilt_key = await _normalize_target_lec_key(
            None, target_mc="1.21.1", target_loader=LoaderRef(id="quilt", version="latest")
        )
        assert quilt_key == "quilt/1.21.1/0.26.4"
        assert parse_lec_key(quilt_key).version == "0.26.4"

        fabric_key = await _normalize_target_lec_key(
            None, target_mc="1.21.1", target_loader=LoaderRef(id="fabric", version="latest")
        )
        assert fabric_key == "fabric/1.21.1/0.16.9/1.0.1"
        assert parse_lec_key(fabric_key).version == "0.16.9"

        # Explicit "latest" inside pre-built target_lec_key is also resolved
        paper_from_str = await _normalize_target_lec_key("paper/1.21.1/latest")
        assert paper_from_str == "paper/1.21.1/113"

        # Concrete explicit build is preserved without extra network calls
        mock_paper.reset_mock()
        concrete_paper = await _normalize_target_lec_key(
            None, target_mc="1.21.1", target_loader=LoaderRef(id="paper", version="99")
        )
        assert concrete_paper == "paper/1.21.1/99"
        mock_paper.assert_not_awaited()


# ---------------------------------------------------------------------------
# CV-05: Materialize server.jar on Forge -> Fabric/Vanilla & Sync startup_jar
# ---------------------------------------------------------------------------


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_cv05_forge_to_fabric_materializes_server_jar_without_existing_root_jar(
    tmp_path: Path,
) -> None:
    settings = AppSettings(host_state_dir=str(tmp_path / "host-state"))
    layout = ensure_host_state_layout(settings)
    cas = ArtifactCas(layout.cas)
    lec_store = LecStore(layout)

    service = ModpackUpgradeService(
        layout,
        session_factory=database.session_factory,
        cas=cas,
        lec_store=lec_store,
    )

    # Forge source lockfile has NO root *.jar (uses argfile unix_args.txt)
    current_lockfile = LockfileV21(
        format=2,
        mc="1.20.1",
        loader=LoaderRef(id="forge", version="47.3.0"),
        base_overrides={},
        files=(),
    )
    matrix = CompatibilityMatrix(
        source_mc="1.20.1",
        target_mc="1.21.1",
        source_loader=LoaderRef(id="forge", version="47.3.0"),
        target_loader=LoaderRef(id="fabric", version="0.16.9"),
        entries=(),
    )
    fake_jar_entry = LockfileFile(
        path="server.jar",
        sha256="b" * 64,
        size=2048,
        optional=False,
        env_server=EnvServer.REQUIRED,
        origin=Origin.USER,
    )

    with patch.object(
        service,
        "_ensure_target_server_jar",
        new=AsyncMock(return_value=fake_jar_entry),
    ) as mock_ensure_jar:
        target_files, _ = await service._ensure_cas_and_lec(
            matrix=matrix,
            current_lockfile=current_lockfile,
            target_lec_key=None,
            extra_allowed_hosts=(),
            target_mc="1.21.1",
            target_loader=LoaderRef(id="fabric", version="0.16.9"),
        )
        mock_ensure_jar.assert_awaited_once()
        assert any(f.path == "server.jar" for f in target_files)


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_cv05_sync_server_metadata_updates_custom_startup_jar_to_server_jar(
    tmp_path: Path,
) -> None:
    settings = AppSettings(host_state_dir=str(tmp_path / "host-state"))
    layout = ensure_host_state_layout(settings)
    server_id = f"srv-{uuid.uuid4().hex[:8]}"
    live_dir = tmp_path / "live"
    live_dir.mkdir(parents=True, exist_ok=True)
    (live_dir / "server.jar").write_bytes(b"PK\x03\x04fakejar")
    (live_dir / ".onx-manager").mkdir(parents=True, exist_ok=True)
    lf = LockfileV21(
        format=2,
        mc="1.21.1",
        loader=LoaderRef(id="fabric", version="0.16.9"),
        base_overrides={},
        files=(),
    )
    (live_dir / ".onx-manager" / LOCKFILE_RELPATH).write_bytes(dump_lockfile(lf))

    async with database.session_factory() as session:
        srv = ServerModel(
            id=server_id,
            name=f"cv05-{server_id}",
            server_type="forge",
            minecraft_version="1.20.1",
            status="stopped",
            root_path=str(live_dir),
            startup_jar="custom-imported.jar",
            launch_config_json=json.dumps(
                {
                    "startup_jar": "custom-imported.jar",
                    "startup_command": [
                        "java",
                        "@user_jvm_args.txt",
                        "@libraries/net/minecraftforge/forge/1.20.1-47.3.0/unix_args.txt",
                        "nogui",
                    ],
                }
            ),
        )
        session.add(srv)
        await session.commit()

    prev = await _sync_server_metadata_from_lockfile(
        layout,
        server_id=server_id,
        live_dir=live_dir,
        target_main_sha=None,
        session_factory=database.session_factory,
    )
    assert prev is not None
    assert prev["startup_jar"] == "custom-imported.jar"

    async with database.session_factory() as session:
        updated = await session.get(ServerModel, server_id)
        assert updated is not None
        assert updated.startup_jar == "server.jar"
        parsed_lc = json.loads(updated.launch_config_json or "{}")
        assert parsed_lc["startup_jar"] == "server.jar"
        assert "startup_command" not in parsed_lc

    # Restoring snapshot restores the original custom startup_jar
    await _restore_server_metadata_snapshot(database.session_factory, server_id, prev)
    async with database.session_factory() as session:
        restored = await session.get(ServerModel, server_id)
        assert restored is not None
        assert restored.startup_jar == "custom-imported.jar"


# ---------------------------------------------------------------------------
# CV-06 / MP-05: .onx-complete.json target_main_sha & start_server Guard
# ---------------------------------------------------------------------------


@_POSIX_ONLY
def test_cv06_clean_export_writes_target_main_sha_into_marker(tmp_path: Path) -> None:
    dest = tmp_path / "export"
    dest.mkdir(parents=True, exist_ok=True)
    sha = "a" * 40
    marker_path = CleanExportService._write_marker(
        dest,
        file_count=5,
        total_bytes=1234,
        export_id="exp-1",
        target_main_sha=sha,
    )
    assert marker_path == dest / EXPORT_MARKER_NAME
    payload = json.loads(marker_path.read_text(encoding="utf-8"))
    assert payload["target_main_sha"] == sha
    assert payload["export_id"] == "exp-1"


@_POSIX_ONLY
def test_cv06_first_live_refresh_superseded_paths_after_merge(tmp_path: Path) -> None:
    live = tmp_path / "live"
    staging = tmp_path / "staging"
    (live / "mods").mkdir(parents=True, exist_ok=True)
    (staging / "mods").mkdir(parents=True, exist_ok=True)
    (live / "mods" / "old-mod.jar").write_bytes(b"old")
    (staging / "mods" / "new-mod.jar").write_bytes(b"new")

    deployed_lf = LockfileV21(
        format=2,
        mc="1.20.1",
        loader=LoaderRef(id="fabric", version="0.16.0"),
        base_overrides={},
        files=(
            LockfileFile(
                path="mods/old-mod.jar",
                sha256="1" * 64,
                size=3,
                optional=False,
                env_server=EnvServer.REQUIRED,
                origin=Origin.USER,
            ),
        ),
    )
    target_lf = LockfileV21(
        format=2,
        mc="1.20.1",
        loader=LoaderRef(id="fabric", version="0.16.0"),
        base_overrides={},
        files=(
            LockfileFile(
                path="mods/new-mod.jar",
                sha256="2" * 64,
                size=3,
                optional=False,
                env_server=EnvServer.REQUIRED,
                origin=Origin.USER,
            ),
        ),
    )
    req = LiveRefreshRequest(
        server_id="srv-merge-orphan",
        live_dir=str(live),
        staging_dir=str(staging),
        export_bytes=3,
        retention_policy="until_health_gate",
        previous_main_sha="a" * 40,
        target_main_sha="b" * 40,
        export_id="exp-merge",
        deployed_lockfile=deployed_lf,
        target_lockfile=target_lf,
    )
    superseded = _compute_upgrade_superseded_paths(live, staging, req)
    assert "mods/old-mod.jar" in superseded


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_cv06_start_server_detects_diverged_live_tree(tmp_path: Path) -> None:
    server_id = f"srv-{uuid.uuid4().hex[:8]}"
    layout, server_root, sha_v1, sha_v2 = _init_git_repo_with_two_commits(
        tmp_path, server_id=server_id
    )

    with patch(
        "app.core.host_state.resolve_host_state_layout",
        return_value=layout,
    ):
        # Live tree deployed at sha_v1 while refs/heads/main is at sha_v2 -> diverged!
        (server_root / EXPORT_MARKER_NAME).write_text(
            json.dumps({"target_main_sha": sha_v1}),
            encoding="utf-8",
        )
        assert await _is_live_tree_diverged_from_main(server_id, server_root) is True

        # Live tree deployed at sha_v2 matching refs/heads/main -> NOT diverged!
        (server_root / EXPORT_MARKER_NAME).write_text(
            json.dumps({"target_main_sha": sha_v2}),
            encoding="utf-8",
        )
        assert await _is_live_tree_diverged_from_main(server_id, server_root) is False


# ---------------------------------------------------------------------------
# CV-07 / MP-07: Unified NeoForge 1.20.1-* unix_args.txt & loader_ref
# ---------------------------------------------------------------------------


def test_cv07_neoforge_1_20_1_unix_args_unified_across_clean_export_and_loader_ref(
    tmp_path: Path,
) -> None:
    parts_1201 = parse_lec_key("neoforge/1.20.1/1.20.1-47.1.106")
    assert (
        _unix_args_relpath(parts_1201)
        == "libraries/net/minecraftforge/forge/1.20.1-47.1.106/unix_args.txt"
    )

    parts_1211 = parse_lec_key("neoforge/1.21.1/21.1.72")
    assert (
        _unix_args_relpath(parts_1211)
        == "libraries/net/neoforged/neoforge/21.1.72/unix_args.txt"
    )

    # loader_ref discovers NeoForge 1.20.1-* under libraries/net/minecraftforge/forge/
    srv_dir = tmp_path / "neo1201"
    (srv_dir / "libraries" / "net" / "minecraftforge" / "forge" / "1.20.1-47.1.106").mkdir(
        parents=True, exist_ok=True
    )
    derived = derive_loader_ref_from_parts(ServerType.NEOFORGE, "1.20.1", server_root=srv_dir)
    assert derived.id == "neoforge"
    assert derived.version == "1.20.1-47.1.106"


# ---------------------------------------------------------------------------
# MP-03: Preserve Class-D server.properties Keys on Simple Modpack Install
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("restore_class_d", [True, False], ids=["live", "branch"])
def test_mp03_merge_modpack_server_properties_preserves_operator_values(
    tmp_path: Path, restore_class_d: bool
) -> None:
    server_root = tmp_path / "simple-srv"
    server_root.mkdir(parents=True, exist_ok=True)
    (server_root / "server.properties").write_text(
        "\n".join(
            [
                "server-port=25577",
                "rcon.port=25588",
                "rcon.password=panel-secret",
                "enable-rcon=true",
                "query.port=25577",
                "server-ip=0.0.0.0",
                "management-server-port=25599",
                "motd=Edited modpack MOTD",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    incoming = (
        "\n".join(
            [
                "server-port=25565",
                "rcon.port=25575",
                "rcon.password=modpack-clobber",
                "enable-rcon=false",
                "query.port=25565",
                "server-ip=127.0.0.1",
                "management-server-port=12345",
                "motd=Overridden by the archive",
                "level-type=minecraft:flat",
                "enable-command-block=true",
                "max-tick-time=120000",
            ]
        )
        + "\n"
    ).encode("utf-8")

    merged = _merge_modpack_server_properties(
        server_root, incoming, restore_class_d=restore_class_d
    )
    merged_text = merged.decode("utf-8")
    merged_map = dict(
        line.split("=", 1)
        for line in merged_text.splitlines()
        if line and not line.startswith("#") and "=" in line
    )

    assert merged_map["motd"] == "Edited modpack MOTD"
    class_d = {
        "server-port": "25577",
        "rcon.port": "25588",
        "rcon.password": "panel-secret",
        "enable-rcon": "true",
        "query.port": "25577",
        "server-ip": "0.0.0.0",
        "management-server-port": "25599",
    }
    assert {key: merged_map[key] for key in class_d if key in merged_map} == (
        class_d if restore_class_d else {}
    )

    # Non-Class-D modpack properties MUST still apply
    assert merged_map["level-type"] == "minecraft:flat"
    assert merged_map["enable-command-block"] == "true"
    assert merged_map["max-tick-time"] == "120000"


# ---------------------------------------------------------------------------
# MP-04: Enforce Protected `main` Guard When branch=None in Advanced Mode
# ---------------------------------------------------------------------------


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_mp04_advanced_install_modpack_branch_none_enforces_main_protection(
    tmp_path: Path,
) -> None:
    server_id = f"srv-{uuid.uuid4().hex[:8]}"
    server_root = tmp_path / "adv-srv"
    server_root.mkdir(parents=True, exist_ok=True)

    async with database.session_factory() as session:
        srv = ServerModel(
            id=server_id,
            name=f"mp04-{server_id}",
            server_type="fabric",
            minecraft_version="1.21.1",
            status="stopped",
            mode="advanced",
            root_path=str(server_root),
        )
        session.add(srv)
        await session.commit()

    guard_mock = AsyncMock(side_effect=ConflictError("main branch is protected"))
    with (
        patch(
            "app.api.v1.routers.modpacks_upgrades._enforce_main_branch_protection",
            guard_mock,
        ),
        pytest.raises(ConflictError, match="main branch is protected"),
    ):
        await install_modpack(
            server_id=server_id,
            body=ModpackInstallRequest(staged_pack_id="staged-1", branch=None),
            response=MagicMock(),
            event_bus=EventBus(),
            upgrade_service=MagicMock(),
            lec_store=MagicMock(),
            lec_builder=MagicMock(),
            current_user={"user_id": "tester"},
        )
    guard_mock.assert_awaited_once_with(server_id)


# ---------------------------------------------------------------------------
# MP-06: Reject Simple Mode Modpack Install While Server Is Running (409)
# ---------------------------------------------------------------------------


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_mp06_simple_install_modpack_rejects_running_server_without_mutation(
    tmp_path: Path,
) -> None:
    server_id = f"srv-{uuid.uuid4().hex[:8]}"
    server_root = tmp_path / "simple-running"
    (server_root / "mods").mkdir(parents=True, exist_ok=True)
    sentinel_mod = server_root / "mods" / "existing.jar"
    sentinel_mod.write_bytes(b"existing-mod-bytes")
    sentinel_props = server_root / "server.properties"
    sentinel_props.write_text("server-port=25565\n", encoding="utf-8")

    async with database.session_factory() as session:
        srv = ServerModel(
            id=server_id,
            name=f"mp06-{server_id}",
            server_type="fabric",
            minecraft_version="1.21.1",
            status="running",
            mode="simple",
            root_path=str(server_root),
        )
        session.add(srv)
        await session.commit()

    with pytest.raises(ConflictError, match="running"):
        await install_modpack(
            server_id=server_id,
            body=ModpackInstallRequest(staged_pack_id="staged-1", branch=None),
            response=MagicMock(),
            event_bus=EventBus(),
            upgrade_service=MagicMock(),
            lec_store=MagicMock(),
            lec_builder=MagicMock(),
            current_user={"user_id": "tester"},
        )

    assert sentinel_mod.read_bytes() == b"existing-mod-bytes"
    assert sentinel_props.read_text(encoding="utf-8") == "server-port=25565\n"


# ---------------------------------------------------------------------------
# Cross-MC / Cross-Loader `loader_version` Non-Carryover Guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("src_loader", "src_mc", "src_ver", "tgt_loader", "tgt_mc", "passed_ver", "expected_ver"),
    [
        # Live bug: Purpur 1.21.1 build 2329 carried over to 1.21.11 -> HTTP 404
        ("purpur", "1.21.1", "2329", "purpur", "1.21.11", "2329", "2568"),
        ("purpur", "1.21.1", "2329", "purpur", "1.21.11", "latest", "2568"),
        # Paper cross-MC non-inheritance
        ("paper", "1.21.1", "130", "paper", "1.21.4", "130", "220"),
        ("paper", "1.21.1", "130", "paper", "1.21.4", "latest", "220"),
        # Forge -> NeoForge cross-loader & cross-MC non-inheritance
        ("forge", "1.20.1", "47.3.0", "neoforge", "1.21.1", "47.3.0", "21.1.72"),
        ("forge", "1.20.1", "47.3.0", "neoforge", "1.21.1", "latest", "21.1.72"),
    ],
)
async def test_plan_upgrade_never_carries_over_source_loader_build_across_mc_or_loader(
    tmp_path: Path,
    src_loader: str,
    src_mc: str,
    src_ver: str,
    tgt_loader: str,
    tgt_mc: str,
    passed_ver: str,
    expected_ver: str,
) -> None:
    from app.modules.versioning.application import modpack_upgrade_service as svc_mod
    from app.modules.versioning.application.modpack_upgrade_service import ModpackUpgradeService

    created_payload: dict[str, Any] = {}

    class _FakeRepo:
        async def list_for_server(self, _server_id: str) -> list[Any]:
            return []

        async def create(self, **kwargs: Any) -> Any:
            created_payload.update(kwargs)
            return MagicMock(**kwargs)

    class _FakeModrinth:
        async def identify_hashes(self, _hashes: list[str]) -> dict[str, Any]:
            return {}

    service = ModpackUpgradeService(
        layout=MagicMock(),
        session_factory=MagicMock(),
        upgrade_repo=_FakeRepo(),  # type: ignore[arg-type]
        cas=MagicMock(),
        lockfile_service=MagicMock(),
        lec_store=MagicMock(),
        lec_builder=MagicMock(),
        modrinth_client=_FakeModrinth(),  # type: ignore[arg-type]
    )

    source_lockfile = LockfileV21(
        format=2,
        mc=src_mc,
        loader=LoaderRef(id=src_loader, version=src_ver),
        base_overrides={},
        files=(),
    )

    resolve_mock = AsyncMock(return_value=expected_ver)
    with patch.object(svc_mod, "_resolve_latest_loader_version", resolve_mock):
        _row, matrix = await service.plan_upgrade(
            "srv-cross-mc",
            target_mc=tgt_mc,
            target_loader=LoaderRef(id=tgt_loader, version=passed_ver),
            current_lockfile=source_lockfile,
            mode="simple",
            server_root=tmp_path,
        )

    resolve_mock.assert_awaited_once_with(tgt_loader, tgt_mc)
    assert created_payload["target_loader_version"] == expected_ver
    assert created_payload["target_lec_key"] == f"{tgt_loader}/{tgt_mc}/{expected_ver}"
    assert matrix.target_loader.version == expected_ver
    assert matrix.target_loader.version != src_ver
