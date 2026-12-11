"""Regression tests for force-delete, ghost commits, dirty-worktree merge
resolution, and per-branch version and loader isolation.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import os
import sys
import zipfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import update

from app.core.host_state import ensure_host_state_layout
from app.core.persistence.db import database
from app.modules.plugin.application.branch_plugins import (
    list_branch_plugins,
    upload_branch_addon,
)
from app.modules.server.infrastructure.models import ServerModel
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import ServerId
from app.modules.versioning.application.lockfile_service import LockfileService
from app.modules.versioning.application.modpack_upgrade_service import ModpackUpgradeService
from app.modules.versioning.domain.lockfile import (
    EnvServer,
    LoaderRef,
    LockfileFile,
    LockfileV21,
    Origin,
    dump_lockfile,
)
from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas
from app.modules.versioning.infrastructure.branch_runtime_service import (
    BranchRuntimeService,
    BranchStartRequest,
)
from app.modules.versioning.infrastructure.git_branches import GitBranchService
from app.modules.versioning.infrastructure.git_repository import GitRepositoryService
from app.modules.versioning.infrastructure.git_save_commit import GitSaveCommitService
from app.modules.versioning.infrastructure.models import ServerBranchModel, ServerUpgradeModel
from tests.helpers import open_test_client, seed_admin_header, seed_server, seed_system_state

_POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32" or os.name != "posix",
    reason="Advanced native Git requires POSIX",
)

SERVER_ID = "srv-wave1-unblocks"


def _make_lockfile(
    mc: str = "1.20.4",
    loader_id: str = "paper",
    loader_version: str = "496",
    files: tuple[LockfileFile, ...] = (),
) -> LockfileV21:
    return LockfileV21(
        format=2,
        mc=mc,
        loader=LoaderRef(id=loader_id, version=loader_version),
        base_overrides={},
        files=files,
    )


def _make_fabric_mod_jar(mod_id: str = "testmod", version: str = "1.0.0") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "fabric.mod.json",
            f'{{"schemaVersion": 1, "id": "{mod_id}", "version": "{version}", "name": "Test Mod"}}',
        )
    return buf.getvalue()


@pytest_asyncio.fixture
async def wave1_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[AsyncClient, Path, Path, dict[str, str]]]:
    """Isolated POSIX Advanced server with Git repo, main branch, and feat branch."""
    monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
    monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
    monkeypatch.setenv("ONX_MASTER_KEK", "02" * 32)

    await seed_system_state()
    root = tmp_path / "servers" / SERVER_ID
    root.mkdir(parents=True, exist_ok=True)
    (root / "server.properties").write_text("motd=Main Server\n", encoding="utf-8")
    (root / "config").mkdir(exist_ok=True)
    (root / "config" / "app.yml").write_text("enabled: true\n", encoding="utf-8")

    await seed_server(
        SERVER_ID,
        "Wave1 Server",
        root,
        mode="advanced",
        server_type="paper",
        minecraft_version="1.20.4",
        port=29865,
        status="STOPPED",
    )
    async with database.session_factory() as session:
        await session.execute(
            update(ServerModel)
            .where(ServerModel.id == SERVER_ID)
            .values(provider="docker", deployment_host="127.0.0.1")
        )
        await session.commit()

    layout = ensure_host_state_layout()
    main_lf = _make_lockfile(mc="1.20.4", loader_id="paper", loader_version="496")
    init_res = GitRepositoryService(layout).initialize(SERVER_ID, root, main_lf)
    LockfileService(layout).write(SERVER_ID, main_lf)

    async with database.session_factory() as session:
        session.add(
            ServerBranchModel(
                id="branch-main-wave1",
                server_id=SERVER_ID,
                name="main",
                head_commit_id=init_res.main_sha,
                status="active",
                is_protected=True,
            )
        )
        await session.commit()

    header = await seed_admin_header()
    async with open_test_client() as client:
        create_res = await client.post(
            f"/api/v1/servers/{SERVER_ID}/versioning/branches",
            json={"name": "feat"},
            headers=header,
        )
        assert create_res.status_code == 201, create_res.text
        feat_wt = root / ".onx" / "worktrees" / "feat"
        yield client, root, feat_wt, header


# ---------------------------------------------------------------------------
# TRACK D: Force-delete, unmerged_commits_count & no-op merge guard
# ---------------------------------------------------------------------------


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_track_d_delete_unmerged_refusal_force_delete_and_guards(
    wave1_env: tuple[AsyncClient, Path, Path, dict[str, str]],
) -> None:
    client, root, feat_wt, header = wave1_env
    layout = ensure_host_state_layout()

    # Fresh branch has 0 unmerged commits
    branches_resp = await client.get(
        f"/api/v1/servers/{SERVER_ID}/versioning/branches",
        headers=header,
    )
    assert branches_resp.status_code == 200
    by_name = {b["name"]: b for b in branches_resp.json()}
    assert by_name["main"]["unmerged_commits_count"] == 0
    assert by_name["feat"]["unmerged_commits_count"] == 0

    # Create 2 commits on feat
    (feat_wt / "config" / "app.yml").write_text("enabled: false\n", encoding="utf-8")
    GitSaveCommitService(layout).save(SERVER_ID, root, "feat", "First feat change")
    (feat_wt / "config" / "app.yml").write_text("enabled: true\nextra: 1\n", encoding="utf-8")
    GitSaveCommitService(layout).save(SERVER_ID, root, "feat", "Second feat change")

    branches_resp2 = await client.get(
        f"/api/v1/servers/{SERVER_ID}/versioning/branches",
        headers=header,
    )
    by_name2 = {b["name"]: b for b in branches_resp2.json()}
    assert by_name2["feat"]["unmerged_commits_count"] == 2
    assert by_name2["main"]["unmerged_commits_count"] == 0

    # Delete without force refuses with 409 and exact unmerged_commits_count
    refused = await client.delete(
        f"/api/v1/servers/{SERVER_ID}/versioning/branches/feat",
        headers=header,
    )
    assert refused.status_code == 409, refused.text
    payload = refused.json()
    assert payload["details"]["reason"] == "unmerged_commits"
    assert payload["details"]["unmerged_commits_count"] == 2
    assert "not merged into main" in payload["message"]

    # Main cannot be force-deleted
    refused_main = await client.delete(
        f"/api/v1/servers/{SERVER_ID}/versioning/branches/main?force=true",
        headers=header,
    )
    assert refused_main.status_code == 409

    # Locked/active runtime branch cannot be force-deleted
    GitBranchService(layout).lock_worktree(SERVER_ID, root, "feat", reason="runtime:rt-active")
    try:
        refused_locked = await client.delete(
            f"/api/v1/servers/{SERVER_ID}/versioning/branches/feat?force=true",
            headers=header,
        )
        assert refused_locked.status_code == 409
        assert refused_locked.json()["code"] == "BRANCH_RUNTIME_ACTIVE"
    finally:
        GitBranchService(layout).unlock_worktree(
            SERVER_ID, root, "feat", expected_reason="runtime:rt-active"
        )

    # Force-delete succeeds once unlocked
    forced = await client.delete(
        f"/api/v1/servers/{SERVER_ID}/versioning/branches/feat?force=true",
        headers=header,
    )
    assert forced.status_code == 200, forced.text
    assert forced.json()["status"] == "deleted"
    assert not feat_wt.exists()


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_track_d_noop_upgrade_merge_does_not_create_ghost_commit(
    wave1_env: tuple[AsyncClient, Path, Path, dict[str, str]],
) -> None:
    _client, root, _feat_wt, _header = wave1_env
    layout = ensure_host_state_layout()
    branch_svc = GitBranchService(layout)
    runner = branch_svc.open_runner(SERVER_ID, root)

    main_before = branch_svc.get_branch(SERVER_ID, root, "main")
    assert main_before is not None

    # Create upgrade branch pointing at the exact same commit/tree as main
    branch_svc.create_branch(SERVER_ID, root, "upgrade-1.20.4", start_point="main")

    upgrade_id = "upg-noop-1"
    async with database.session_factory() as session:
        session.add(
            ServerUpgradeModel(
                id=upgrade_id,
                server_id=SERVER_ID,
                kind="server_upgrade",
                mode="advanced",
                status="staging",
                source_mc="1.20.4",
                target_mc="1.20.4",
                source_loader_id="paper",
                source_loader_version="496",
                target_loader_id="paper",
                target_loader_version="496",
                upgrade_branch="upgrade-1.20.4",
            )
        )
        await session.commit()

    captured_sha: list[str] = []

    class _FakeRefreshService:
        def __init__(self) -> None:
            self._repository = MagicMock()
            self._repository.list_retained_previous_trees = AsyncMock(return_value=[])
            self._repository.get_active_for_server = AsyncMock(return_value=None)

        async def refresh(self, req: Any, *, pre_stage_hook: Any = None, **_kwargs: Any) -> Any:
            target_sha = (
                await pre_stage_hook(MagicMock())
                if pre_stage_hook
                else req.target_main_sha
            )
            captured_sha.append(target_sha)
            res = MagicMock()
            res.rolled_back = False
            res.pre_upgrade_backup_id = None
            res.class_c_snapshot_id = None
            res.journal = MagicMock(journal_id="j-noop", target_main_sha=target_sha)
            return res

    svc = ModpackUpgradeService(layout, database.session_factory)
    await svc.apply_advanced_upgrade_to_live(
        upgrade_id,
        server_root=root,
        refresh_service=_FakeRefreshService(),  # type: ignore[arg-type]
    )

    main_after = branch_svc.get_branch(SERVER_ID, root, "main")
    assert main_after is not None
    assert main_after.sha == main_before.sha
    assert captured_sha == [main_before.sha]
    count_res = runner.run("rev-list", "--count", "refs/heads/main")
    assert int(count_res.stdout.strip()) == 1


# ---------------------------------------------------------------------------
# TRACK C: Merge dirty-worktree transparency & on_dirty commit / discard
# ---------------------------------------------------------------------------


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_track_c_merge_dirty_reject_commit_discard_and_main_protection(
    wave1_env: tuple[AsyncClient, Path, Path, dict[str, str]],
) -> None:
    client, root, feat_wt, header = wave1_env
    layout = ensure_host_state_layout()

    # 1. Dirty source branch -> default on_dirty='reject' returns 409 DIRTY_WORKTREE + dirty_paths
    (feat_wt / "config" / "app.yml").write_text("enabled: false\n", encoding="utf-8")
    rejected = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits/merge",
        json={
            "target_branch_name": "main",
            "source_branch_name": "feat",
            "message": "Merge feat into main",
        },
        headers=header,
    )
    assert rejected.status_code == 409, rejected.text
    rej_body = rejected.json()
    assert rej_body["code"] == "DIRTY_WORKTREE"
    assert rej_body["details"]["branch"] == "feat"
    assert "config/app.yml" in rej_body["details"]["dirty_paths"]

    # 2. on_dirty='commit' saves dirty changes on feat and merges cleanly into main
    committed_merge = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits/merge",
        json={
            "target_branch_name": "main",
            "source_branch_name": "feat",
            "message": "Merge feat with auto-save",
            "on_dirty": "commit",
        },
        headers=header,
    )
    assert committed_merge.status_code == 201, committed_merge.text
    main_wt = root / ".onx" / "worktrees" / "main"
    assert "enabled: false" in (main_wt / "config" / "app.yml").read_text(encoding="utf-8")

    # 3. on_dirty='discard' discards tracked + Class-B untracked edits, preserves Class-C/E files
    (feat_wt / "config" / "app.yml").write_text("enabled: broken\n", encoding="utf-8")
    (feat_wt / "config" / "temp-untracked.yml").write_text("temp: true\n", encoding="utf-8")
    (feat_wt / "world").mkdir(exist_ok=True)
    world_marker = feat_wt / "world" / "level.dat"
    world_marker.write_bytes(b"world-bytes")

    # Make one committed change on feat so there is real work to merge after discard
    # (first create another branch so we have a clean commit, then dirty it)
    c2 = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/branches",
        json={"name": "feat-discard"},
        headers=header,
    )
    assert c2.status_code == 201
    discard_wt = root / ".onx" / "worktrees" / "feat-discard"
    (discard_wt / "config" / "committed.yml").write_text("keep: true\n", encoding="utf-8")
    GitSaveCommitService(layout).save(SERVER_ID, root, "feat-discard", "Commit kept file")

    # Introduce uncommitted tracked edit, untracked Class-B file, and Class-C/E world file
    (discard_wt / "config" / "committed.yml").write_text("keep: dirty\n", encoding="utf-8")
    untracked_cfg = discard_wt / "config" / "scratch.yml"
    untracked_cfg.write_text("scratch: true\n", encoding="utf-8")
    (discard_wt / "world").mkdir(exist_ok=True)
    preserved_world = discard_wt / "world" / "level.dat"
    preserved_world.write_bytes(b"keep-world-safe")

    discard_merge = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits/merge",
        json={
            "target_branch_name": "main",
            "source_branch_name": "feat-discard",
            "message": "Merge feat-discard after discard",
            "on_dirty": "discard",
        },
        headers=header,
    )
    assert discard_merge.status_code == 201, discard_merge.text
    # Dirty tracked edit and untracked Class-B file were discarded
    assert (discard_wt / "config" / "committed.yml").read_text(encoding="utf-8") == "keep: true\n"
    assert not untracked_cfg.exists()
    # Class-C/E world file was preserved!
    assert preserved_world.exists() and preserved_world.read_bytes() == b"keep-world-safe"
    # Committed content merged cleanly into main
    assert (main_wt / "config" / "committed.yml").read_text(encoding="utf-8") == "keep: true\n"

    # 4. Dirty main: discard still rejects, but commit saves main and merges.
    (main_wt / "config" / "app.yml").write_text("main: dirty\n", encoding="utf-8")
    res_main_discard = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits/merge",
        json={
            "target_branch_name": "main",
            "source_branch_name": "feat-discard",
            "message": "Should reject discarding dirty main",
            "on_dirty": "discard",
        },
        headers=header,
    )
    assert res_main_discard.status_code == 409, res_main_discard.text
    discard_body = res_main_discard.json()
    assert discard_body["code"] == "DIRTY_WORKTREE"
    assert discard_body["details"]["branch"] == "main"
    assert "config/app.yml" in discard_body["details"]["dirty_paths"]

    res_main_commit = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits/merge",
        json={
            "target_branch_name": "main",
            "source_branch_name": "feat-discard",
            "message": "Save dirty main and merge",
            "on_dirty": "commit",
        },
        headers=header,
    )
    assert res_main_commit.status_code == 201, res_main_commit.text
    assert "main: dirty" in (main_wt / "config" / "app.yml").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# TRACK A: Per-branch version / loader / addon isolation
# ---------------------------------------------------------------------------


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_track_a_per_branch_version_loader_and_addon_isolation(
    wave1_env: tuple[AsyncClient, Path, Path, dict[str, str]],
) -> None:
    client, root, feat_wt, header = wave1_env
    layout = ensure_host_state_layout()

    # Change feat branch's lockfile to Fabric 1.21.11 (while main remains Paper 1.20.4)
    feat_lf = _make_lockfile(mc="1.21.11", loader_id="fabric", loader_version="0.16.14")
    (feat_wt / "onx-jars.lock.json").write_bytes(dump_lockfile(feat_lf))
    GitSaveCommitService(layout).save(SERVER_ID, root, "feat", "Switch feat to fabric 1.21.11")

    # 1. GET /servers/{id}?branch=... returns each branch's own MC version & loader
    main_detail = await client.get(f"/api/v1/servers/{SERVER_ID}?branch=main", headers=header)
    assert main_detail.status_code == 200
    assert main_detail.json()["minecraft_version"] == "1.20.4"
    assert main_detail.json()["server_type"] == "paper"

    feat_detail = await client.get(f"/api/v1/servers/{SERVER_ID}?branch=feat", headers=header)
    assert feat_detail.status_code == 200
    assert feat_detail.json()["minecraft_version"] == "1.21.11"
    assert feat_detail.json()["server_type"] == "fabric"

    # 2. GET /branches exposes per-branch minecraft_version, server_type, loader_version
    branches_resp = await client.get(
        f"/api/v1/servers/{SERVER_ID}/versioning/branches",
        headers=header,
    )
    assert branches_resp.status_code == 200
    by_name = {b["name"]: b for b in branches_resp.json()}
    assert by_name["main"]["minecraft_version"] == "1.20.4"
    assert by_name["main"]["server_type"] == "paper"
    assert by_name["main"]["loader_version"] == "496"
    assert by_name["feat"]["minecraft_version"] == "1.21.11"
    assert by_name["feat"]["server_type"] == "fabric"
    assert by_name["feat"]["loader_version"] == "0.16.14"

    # 3. branch_plugins.py uses feat's lockfile loader ('fabric' -> mods/) over global 'paper'
    async with database.session_factory() as session:
        server_domain = await SQLServerRepository(session).get(ServerId(SERVER_ID))
    assert server_domain is not None
    assert server_domain.server_type.value == "paper"

    fabric_jar = _make_fabric_mod_jar("sodium-test", "0.6.0")
    upload_res = await upload_branch_addon(
        server=server_domain,
        branch_name="feat",
        filename="sodium-test.jar",
        file_content=fabric_jar,
        layout=layout,
    )
    assert upload_res["filename"] == "sodium-test.jar"
    listed_items, has_uncommitted = list_branch_plugins(server_domain, "feat", layout=layout)
    assert has_uncommitted is True
    assert any(item["filename"] == "sodium-test.jar" for item in listed_items)
    # Lockfile entry was written under mods/, not plugins/
    raw_feat_lf = (feat_wt / "onx-jars.lock.json").read_text(encoding="utf-8")
    assert '"path": "mods/sodium-test.jar"' in raw_feat_lf

    # 4. branch_runtime_service passes lockfile loader ('fabric') to admission scheduler
    admitted_server_types: list[str] = []

    class _StopAfterAdmitError(RuntimeError):
        pass

    class _CaptureAdmission:
        async def admit_branch_runtime(self, **kwargs: Any) -> Any:
            admitted_server_types.append(str(kwargs.get("server_type")))
            raise _StopAfterAdmitError("captured")

    rt_svc = BranchRuntimeService(
        layout,
        session_factory=database.session_factory,
        admission_scheduler=_CaptureAdmission(),
        docker_runner=AsyncMock(return_value=(0, "")),
    )
    with contextlib.suppress(_StopAfterAdmitError):
        await rt_svc.start_branch_runtime(
            BranchStartRequest(
                server_id=SERVER_ID,
                server_root=root,
                branch_name="feat",
                server_type="paper",  # global row value; lockfile is fabric!
                minecraft_version="1.20.4",
            )
        )
    assert admitted_server_types == ["fabric"]

    # 5. _resume_stopped_runtime syncs lockfile addons using lockfile loader ('fabric' -> mods/)
    cas = ArtifactCas(layout.cas)
    jar_sha = cas.put_bytes(fabric_jar)
    export_dir = root / ".onx" / "branch-exports" / "rt-sync-test"
    export_dir.mkdir(parents=True, exist_ok=True)
    feat_lf_with_mod = _make_lockfile(
        mc="1.21.11",
        loader_id="fabric",
        loader_version="0.16.14",
        files=(
            LockfileFile(
                path="mods/sodium-test.jar",
                sha256=jar_sha,
                size=len(fabric_jar),
                optional=False,
                env_server=EnvServer.REQUIRED,
                origin=Origin.USER,
                sha512=hashlib.sha512(fabric_jar).hexdigest(),
                sha1=hashlib.sha1(fabric_jar).hexdigest(),
            ),
        ),
    )
    from app.modules.plugin.application.branch_plugins import sync_lockfile_addons_to_dir

    sync_lockfile_addons_to_dir(
        feat_lf_with_mod.loader.id,
        export_dir,
        feat_lf_with_mod,
        cas,
        prune=True,
    )
    assert (export_dir / "mods" / "sodium-test.jar").is_file()
