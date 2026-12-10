"""Regression tests for branch-aware upgrade targeting.

Covers:
1. Offline non-`main` branch upgrades in-place (no extra `upgrade-*` branch, `main` untouched).
2. Fail-closed HTTP 409 when an in-place branch becomes online between Plan and Prepare.
3. Online non-`main` branch spawns `upgrade-*` off that branch (inheriting its lockfile & configs).
4. `POST /upgrades/{id}/apply` on a `targets_main=False` upgrade never merges to `main`,
   never swaps the live tree, and never mutates the global `servers` SQLite row.
5. `main` branch upgrade preserves `in_place=False, targets_main=True`.
"""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select, update

from app.core.exceptions import ValidationError
from app.core.host_state import ensure_host_state_layout
from app.core.persistence.db import database
from app.modules.server.infrastructure.models import ServerModel
from app.modules.versioning.application.lockfile_service import LockfileService
from app.modules.versioning.application.modpack_upgrade_service import ModpackUpgradeService
from app.modules.versioning.domain.lockfile import (
    LoaderRef,
    LockfileV21,
    dump_lockfile,
    parse_lockfile,
)
from app.modules.versioning.domain.port_sets import HostPortSet
from app.modules.versioning.infrastructure.branch_runtime_service import (
    BranchStartResult,
)
from app.modules.versioning.infrastructure.git_branches import GitBranchService
from app.modules.versioning.infrastructure.git_repository import GitRepositoryService
from app.modules.versioning.infrastructure.git_save_commit import GitSaveCommitService
from app.modules.versioning.infrastructure.models import ServerBranchModel
from tests.helpers import open_test_client, seed_admin_header, seed_server, seed_system_state

_POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32" or os.name != "posix",
    reason="Advanced native Git requires POSIX",
)

SERVER_ID = "srv-wave2-trackb"


def _make_lockfile(
    mc: str = "1.20.4",
    loader_id: str = "paper",
    loader_version: str = "496",
) -> LockfileV21:
    return LockfileV21(
        format=2,
        mc=mc,
        loader=LoaderRef(id=loader_id, version=loader_version),
        base_overrides={},
        files=(),
    )


@pytest_asyncio.fixture
async def wave2_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[AsyncClient, Path, Path, dict[str, str]]]:
    """Isolated POSIX Advanced server with `main` (1.20.4) and `feat` (1.21.1)."""
    monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
    monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
    monkeypatch.setenv("ONX_MASTER_KEK", "03" * 32)

    # Avoid outbound network calls during artifact/CAS resolution in tests.
    monkeypatch.setattr(
        ModpackUpgradeService,
        "_ensure_cas_and_lec",
        AsyncMock(return_value=([], None)),
    )

    await seed_system_state()
    root = tmp_path / "servers" / SERVER_ID
    root.mkdir(parents=True, exist_ok=True)
    (root / "server.properties").write_text("motd=Main Server\n", encoding="utf-8")
    (root / "config").mkdir(exist_ok=True)
    (root / "config" / "app.yml").write_text("branch: main\n", encoding="utf-8")

    await seed_server(
        SERVER_ID,
        "Wave2 Server",
        root,
        mode="advanced",
        server_type="paper",
        minecraft_version="1.20.4",
        port=29965,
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
                id="branch-main-wave2",
                server_id=SERVER_ID,
                name="main",
                head_commit_id=init_res.main_sha,
                status="active",
                is_protected=True,
                runtime_status="stopped",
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
        feat_lf = _make_lockfile(mc="1.21.1", loader_id="paper", loader_version="132")
        (feat_wt / "onx-jars.lock.json").write_bytes(dump_lockfile(feat_lf))
        (feat_wt / "config").mkdir(exist_ok=True)
        (feat_wt / "config" / "feat.yml").write_text("branch: feat\n", encoding="utf-8")
        GitSaveCommitService(layout).save(
            SERVER_ID,
            root,
            "feat",
            "Configure feat branch on 1.21.1",
            strict_config_parse=False,
        )
        yield client, root, feat_wt, header


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_offline_non_main_branch_upgrades_in_place_without_touching_main(
    wave2_env: tuple[AsyncClient, Path, Path, dict[str, str]],
) -> None:
    client, root, feat_wt, header = wave2_env
    layout = ensure_host_state_layout()
    git_branches = GitBranchService(layout)
    main_before = git_branches.get_branch(SERVER_ID, root, "main")
    feat_before = git_branches.get_branch(SERVER_ID, root, "feat")
    assert main_before is not None and feat_before is not None

    plan_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/upgrades/plan",
        json={
            "branch": "feat",
            "target_mc": "1.21.4",
            "target_loader_id": "paper",
            "target_loader_version": "222",
        },
        headers=header,
    )
    assert plan_res.status_code == 201, plan_res.text
    plan_data = plan_res.json()
    assert plan_data["source_branch"] == "feat"
    assert plan_data["source_mc"] == "1.21.1"
    assert plan_data["in_place"] is True
    assert plan_data["targets_main"] is False
    assert plan_data["upgrade_branch"] == "feat"

    prep_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/upgrades/{plan_data['id']}/prepare-test",
        json={"start_test": False},
        headers=header,
    )
    assert prep_res.status_code == 200, prep_res.text
    prep_upgrade = prep_res.json()["upgrade"]
    assert prep_upgrade["upgrade_branch"] == "feat"
    assert prep_upgrade["in_place"] is True
    assert prep_upgrade["targets_main"] is False

    # No extra upgrade-* branch spawned
    branch_names = {b.name for b in git_branches.list_branches(SERVER_ID, root)}
    assert branch_names == {"main", "feat"}

    # feat updated in-place and preserved its own config
    feat_after = git_branches.get_branch(SERVER_ID, root, "feat")
    assert feat_after is not None and feat_after.sha != feat_before.sha
    feat_lf_after = parse_lockfile((feat_wt / "onx-jars.lock.json").read_bytes())
    assert feat_lf_after.mc == "1.21.4"
    assert (feat_wt / "config" / "feat.yml").read_text(encoding="utf-8") == "branch: feat\n"

    # main and global server SQLite row completely untouched
    main_after = git_branches.get_branch(SERVER_ID, root, "main")
    assert main_after is not None and main_after.sha == main_before.sha
    async with database.session_factory() as session:
        srv = await session.get(ServerModel, SERVER_ID)
        assert srv is not None
        assert srv.minecraft_version == "1.20.4"
        assert srv.server_type == "paper"


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_in_place_upgrade_fail_closed_when_branch_becomes_online(
    wave2_env: tuple[AsyncClient, Path, Path, dict[str, str]],
) -> None:
    client, _root, _feat_wt, header = wave2_env

    plan_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/upgrades/plan",
        json={
            "branch": "feat",
            "target_mc": "1.21.4",
            "target_loader_id": "paper",
            "target_loader_version": "222",
        },
        headers=header,
    )
    assert plan_res.status_code == 201, plan_res.text
    plan_data = plan_res.json()
    assert plan_data["in_place"] is True

    # Simulate branch starting before prepare-test executes
    async with database.session_factory() as session:
        await session.execute(
            update(ServerBranchModel)
            .where(
                ServerBranchModel.server_id == SERVER_ID,
                ServerBranchModel.name == "feat",
            )
            .values(runtime_status="running")
        )
        await session.commit()

    prep_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/upgrades/{plan_data['id']}/prepare-test",
        json={"start_test": False},
        headers=header,
    )
    assert prep_res.status_code == 409, prep_res.text


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_online_non_main_branch_spawns_staging_branch_off_source_branch(
    wave2_env: tuple[AsyncClient, Path, Path, dict[str, str]],
) -> None:
    client, root, feat_wt, header = wave2_env
    layout = ensure_host_state_layout()
    git_branches = GitBranchService(layout)
    main_before = git_branches.get_branch(SERVER_ID, root, "main")
    feat_before = git_branches.get_branch(SERVER_ID, root, "feat")
    assert main_before is not None and feat_before is not None

    async with database.session_factory() as session:
        await session.execute(
            update(ServerBranchModel)
            .where(
                ServerBranchModel.server_id == SERVER_ID,
                ServerBranchModel.name == "feat",
            )
            .values(runtime_status="running")
        )
        await session.commit()

    plan_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/upgrades/plan",
        json={
            "branch": "feat",
            "target_mc": "1.21.4",
            "target_loader_id": "paper",
            "target_loader_version": "222",
        },
        headers=header,
    )
    assert plan_res.status_code == 201, plan_res.text
    plan_data = plan_res.json()
    assert plan_data["source_branch"] == "feat"
    assert plan_data["source_mc"] == "1.21.1"
    assert plan_data["in_place"] is False
    assert plan_data["targets_main"] is False
    assert plan_data["upgrade_branch"] is None

    prep_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/upgrades/{plan_data['id']}/prepare-test",
        json={"start_test": False},
        headers=header,
    )
    assert prep_res.status_code == 200, prep_res.text
    staged_branch = prep_res.json()["upgrade"]["upgrade_branch"]
    assert staged_branch and staged_branch.startswith("upgrade-")

    staged_info = git_branches.get_branch(SERVER_ID, root, staged_branch)
    assert staged_info is not None and staged_info.worktree_path is not None
    # Inherited feat's unique file (proves start_point="feat", NOT "main")
    assert (staged_info.worktree_path / "config" / "feat.yml").read_text(
        encoding="utf-8"
    ) == "branch: feat\n"
    staged_lf = parse_lockfile((staged_info.worktree_path / "onx-jars.lock.json").read_bytes())
    assert staged_lf.mc == "1.21.4"

    # Both feat and main remained untouched
    feat_after = git_branches.get_branch(SERVER_ID, root, "feat")
    main_after = git_branches.get_branch(SERVER_ID, root, "main")
    assert feat_after is not None and feat_after.sha == feat_before.sha
    assert main_after is not None and main_after.sha == main_before.sha
    assert parse_lockfile((feat_wt / "onx-jars.lock.json").read_bytes()).mc == "1.21.1"


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_planned_online_branch_upgrades_in_place_when_stopped_before_prepare(
    wave2_env: tuple[AsyncClient, Path, Path, dict[str, str]],
) -> None:
    """Plan while `feat` is running, stop it, then prepare: upgrade lands on `feat` itself."""
    client, root, feat_wt, header = wave2_env
    layout = ensure_host_state_layout()
    git_branches = GitBranchService(layout)
    main_before = git_branches.get_branch(SERVER_ID, root, "main")
    feat_before = git_branches.get_branch(SERVER_ID, root, "feat")
    assert main_before is not None and feat_before is not None

    async with database.session_factory() as session:
        await session.execute(
            update(ServerBranchModel)
            .where(
                ServerBranchModel.server_id == SERVER_ID,
                ServerBranchModel.name == "feat",
            )
            .values(runtime_status="running")
        )
        await session.commit()

    plan_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/upgrades/plan",
        json={
            "branch": "feat",
            "target_mc": "1.21.4",
            "target_loader_id": "paper",
            "target_loader_version": "222",
        },
        headers=header,
    )
    assert plan_res.status_code == 201, plan_res.text
    plan_data = plan_res.json()
    assert plan_data["in_place"] is False
    assert plan_data["upgrade_branch"] is None

    # Operator stops the branch container before running the upgrade.
    async with database.session_factory() as session:
        await session.execute(
            update(ServerBranchModel)
            .where(
                ServerBranchModel.server_id == SERVER_ID,
                ServerBranchModel.name == "feat",
            )
            .values(runtime_status="stopped")
        )
        await session.commit()

    prep_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/upgrades/{plan_data['id']}/prepare-test",
        json={"start_test": False},
        headers=header,
    )
    assert prep_res.status_code == 200, prep_res.text
    prep_upgrade = prep_res.json()["upgrade"]
    assert prep_upgrade["upgrade_branch"] == "feat"
    assert prep_upgrade["in_place"] is True

    # No staging branch spawned; the upgrade commit is on feat itself.
    branch_names = {b.name for b in git_branches.list_branches(SERVER_ID, root)}
    assert branch_names == {"main", "feat"}
    feat_after = git_branches.get_branch(SERVER_ID, root, "feat")
    assert feat_after is not None and feat_after.sha != feat_before.sha
    assert parse_lockfile((feat_wt / "onx-jars.lock.json").read_bytes()).mc == "1.21.4"
    main_after = git_branches.get_branch(SERVER_ID, root, "main")
    assert main_after is not None and main_after.sha == main_before.sha

    # Branch compare against main truthfully reports the version change.
    diff_res = await client.get(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits/diff",
        params={"from": "main", "to": "feat"},
        headers=header,
    )
    assert diff_res.status_code == 200, diff_res.text
    diff_body = diff_res.json()
    assert diff_body["has_changes"] is True
    assert diff_body["version_changed"] is True
    assert diff_body["source_version"] == "Paper 1.20.4"
    assert diff_body["target_version"] == "Paper 1.21.4"
    assert diff_body["commits_ahead"] >= 1


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_apply_endpoint_on_branch_scoped_upgrade_never_touches_main_or_server_row(
    wave2_env: tuple[AsyncClient, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, root, feat_wt, header = wave2_env
    layout = ensure_host_state_layout()
    git_branches = GitBranchService(layout)
    main_before = git_branches.get_branch(SERVER_ID, root, "main")
    assert main_before is not None

    started_requests: list[Any] = []

    async def _fake_start(_self: Any, req: Any) -> BranchStartResult:
        started_requests.append(req)
        return BranchStartResult(
            runtime_id="rt-wave2-in-place",
            server_id=req.server_id,
            branch_name=req.branch_name,
            commit_sha=str(req.commit_sha or "deadbeef"),
            container_name="onx-branch-feat",
            container_id="cid-feat-1",
            port_set=HostPortSet(
                game_port=30100,
                rcon_port=30101,
                query_port=30102,
            ),
            data_template_id=req.data_template_id,
            allow_public_test_join=False,
            uncommitted_changes_warning=False,
            memory_max_mb=2048,
            cpu_cores=2,
            export_path=str(root / ".onx" / "branch-exports" / "rt-wave2-in-place"),
        )

    from app.api.v1.routers import modpacks_upgrades as modpacks_upgrades_router
    from app.modules.versioning.infrastructure.branch_runtime_service import BranchRuntimeService

    monkeypatch.setattr(BranchRuntimeService, "start_branch_runtime", _fake_start)
    monkeypatch.setattr(
        modpacks_upgrades_router,
        "_verify_branch_container_boot",
        AsyncMock(return_value=(True, None, 1.4)),
    )

    plan_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/upgrades/plan",
        json={
            "branch": "feat",
            "target_mc": "1.21.4",
            "target_loader_id": "paper",
            "target_loader_version": "222",
        },
        headers=header,
    )
    assert plan_res.status_code == 201, plan_res.text
    uid = plan_res.json()["id"]

    apply_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/upgrades/{uid}/apply",
        json={"async_mode": False},
        headers=header,
    )
    assert apply_res.status_code == 200, apply_res.text
    applied = apply_res.json()
    assert applied["status"] == "confirmed"
    assert applied["pinned_until_confirm"] is False
    assert applied["in_place"] is True
    assert applied["targets_main"] is False
    assert applied["upgrade_branch"] == "feat"
    assert applied["operation_id"] is not None
    assert applied["health_gate_passed"] is True
    assert applied["matrix"]["health_gate_checks"][0]["status"] == "passed"

    assert len(started_requests) == 1
    assert started_requests[0].branch_name == "feat"
    assert started_requests[0].minecraft_version == "1.21.4"

    # feat updated; main & global server row completely untouched
    assert parse_lockfile((feat_wt / "onx-jars.lock.json").read_bytes()).mc == "1.21.4"
    main_after = git_branches.get_branch(SERVER_ID, root, "main")
    assert main_after is not None and main_after.sha == main_before.sha
    async with database.session_factory() as session:
        srv = await session.get(ServerModel, SERVER_ID)
        assert srv is not None
        assert srv.minecraft_version == "1.20.4"
        assert srv.server_type == "paper"
        # Also verify direct service guard blocks apply_advanced_upgrade_to_live
        br = (
            await session.execute(
                select(ServerBranchModel).where(
                    ServerBranchModel.server_id == SERVER_ID,
                    ServerBranchModel.name == "feat",
                )
            )
        ).scalar_one()
        assert br.head_commit_id is not None

    from app.api.v1.routers.modpacks_upgrades import (
        get_lec_builder,
        get_lec_store,
        get_modpack_upgrade_service,
    )

    svc = get_modpack_upgrade_service(get_lec_store(), get_lec_builder(), None)
    with pytest.raises(ValidationError):
        await svc.apply_advanced_upgrade_to_live(
            uid,
            server_root=root,
            refresh_service=AsyncMock(),
        )


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_main_branch_upgrade_preserves_production_targets_main_policy(
    wave2_env: tuple[AsyncClient, Path, Path, dict[str, str]],
) -> None:
    client, _root, _feat_wt, header = wave2_env

    plan_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/upgrades/plan",
        json={
            "branch": "main",
            "target_mc": "1.21.4",
            "target_loader_id": "paper",
            "target_loader_version": "222",
        },
        headers=header,
    )
    assert plan_res.status_code == 201, plan_res.text
    data = plan_res.json()
    assert data["source_branch"] == "main"
    assert data["source_mc"] == "1.20.4"
    assert data["in_place"] is False
    assert data["targets_main"] is True
    assert data["upgrade_branch"] is None


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_background_apply_offline_branch_tracks_stepper_and_fails_cleanly_on_boot_error(
    wave2_env: tuple[AsyncClient, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, root, feat_wt, header = wave2_env
    layout = ensure_host_state_layout()
    git_branches = GitBranchService(layout)
    main_before = git_branches.get_branch(SERVER_ID, root, "main")
    assert main_before is not None

    from app.api.v1.routers import modpacks_upgrades as modpacks_upgrades_router
    from app.modules.versioning.infrastructure.branch_runtime_service import BranchRuntimeService

    async def _fake_start(_self: Any, req: Any) -> BranchStartResult:
        return BranchStartResult(
            runtime_id="rt-bg-feat",
            server_id=req.server_id,
            branch_name=req.branch_name,
            commit_sha=str(req.commit_sha or "deadbeef"),
            container_name=f"onx-branch-{req.branch_name}",
            container_id="cid-bg-1",
            port_set=HostPortSet(game_port=30110, rcon_port=30111, query_port=30112),
            data_template_id=req.data_template_id,
            allow_public_test_join=False,
            uncommitted_changes_warning=False,
            memory_max_mb=2048,
            cpu_cores=2,
            export_path=str(root / ".onx" / "branch-exports" / "rt-bg-feat"),
        )

    stop_mock = AsyncMock()
    monkeypatch.setattr(BranchRuntimeService, "start_branch_runtime", _fake_start)
    monkeypatch.setattr(BranchRuntimeService, "stop_branch_runtime", stop_mock)
    monkeypatch.setattr(
        modpacks_upgrades_router,
        "_verify_branch_container_boot",
        AsyncMock(return_value=(True, None, 2.3)),
    )

    plan_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/upgrades/plan",
        json={
            "branch": "feat",
            "target_mc": "1.21.4",
            "target_loader_id": "paper",
            "target_loader_version": "222",
        },
        headers=header,
    )
    assert plan_res.status_code == 201, plan_res.text
    uid = plan_res.json()["id"]

    apply_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/upgrades/{uid}/apply",
        json={"async_mode": True},
        headers=header,
    )
    assert apply_res.status_code == 202, apply_res.text
    body = apply_res.json()
    assert body["status"] == "applying"
    op_id = body["operation_id"]
    assert op_id

    final_op: dict[str, Any] = {}
    for _ in range(200):
        res = await client.get(f"/api/v1/operations/{op_id}", headers=header)
        if res.status_code == 200:
            final_op = res.json()
            if final_op.get("status") in ("COMPLETED", "FAILED", "CANCELLED"):
                break
        await asyncio.sleep(0.02)

    assert final_op["status"] == "COMPLETED", final_op
    step_ids = [s["step_id"] for s in final_op["steps"]]
    assert step_ids == ["PREPARE_AND_DOWNLOAD", "STAGE_FILES", "HEALTH_GATE", "FINALIZE"]
    hg_step = next(s for s in final_op["steps"] if s["step_id"] == "HEALTH_GATE")
    assert hg_step["status"] == "COMPLETED"
    assert hg_step["context"]["branch"] == "feat"
    assert hg_step["context"]["checks"][0]["status"] == "passed"
    assert parse_lockfile((feat_wt / "onx-jars.lock.json").read_bytes()).mc == "1.21.4"

    # Second run: boot readiness fails -> HEALTH_GATE MUST be FAILED, branch NOT deleted
    monkeypatch.setattr(
        modpacks_upgrades_router,
        "_verify_branch_container_boot",
        AsyncMock(return_value=(False, "Container exited with code 1", 1.1)),
    )
    plan2 = await client.post(
        f"/api/v1/servers/{SERVER_ID}/upgrades/plan",
        json={
            "branch": "feat",
            "target_mc": "1.21.5",
            "target_loader_id": "paper",
            "target_loader_version": "225",
        },
        headers=header,
    )
    assert plan2.status_code == 201, plan2.text
    uid2 = plan2.json()["id"]
    apply2 = await client.post(
        f"/api/v1/servers/{SERVER_ID}/upgrades/{uid2}/apply",
        json={"async_mode": True},
        headers=header,
    )
    assert apply2.status_code == 202, apply2.text
    op2_id = apply2.json()["operation_id"]

    failed_op: dict[str, Any] = {}
    for _ in range(200):
        res = await client.get(f"/api/v1/operations/{op2_id}", headers=header)
        if res.status_code == 200:
            failed_op = res.json()
            if failed_op.get("status") in ("COMPLETED", "FAILED", "CANCELLED"):
                break
        await asyncio.sleep(0.02)

    assert failed_op["status"] == "FAILED", failed_op
    hg2 = next(s for s in failed_op["steps"] if s["step_id"] == "HEALTH_GATE")
    assert hg2["status"] == "FAILED"
    assert hg2["context"]["checks"][0]["status"] == "failed"
    assert stop_mock.await_count >= 1
    assert git_branches.get_branch(SERVER_ID, root, "feat") is not None
    main_after = git_branches.get_branch(SERVER_ID, root, "main")
    assert main_after is not None and main_after.sha == main_before.sha


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_background_apply_online_branch_spawns_staging_branch_with_operation_stepper(
    wave2_env: tuple[AsyncClient, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, root, feat_wt, header = wave2_env
    layout = ensure_host_state_layout()
    git_branches = GitBranchService(layout)
    main_before = git_branches.get_branch(SERVER_ID, root, "main")
    feat_before = git_branches.get_branch(SERVER_ID, root, "feat")
    assert main_before is not None and feat_before is not None

    async with database.session_factory() as session:
        await session.execute(
            update(ServerBranchModel)
            .where(
                ServerBranchModel.server_id == SERVER_ID,
                ServerBranchModel.name == "feat",
            )
            .values(runtime_status="running")
        )
        await session.commit()

    from app.api.v1.routers import modpacks_upgrades as modpacks_upgrades_router
    from app.modules.versioning.infrastructure.branch_runtime_service import BranchRuntimeService

    async def _fake_start(_self: Any, req: Any) -> BranchStartResult:
        return BranchStartResult(
            runtime_id="rt-bg-online",
            server_id=req.server_id,
            branch_name=req.branch_name,
            commit_sha=str(req.commit_sha or "deadbeef"),
            container_name=f"onx-branch-{req.branch_name}",
            container_id="cid-bg-online",
            port_set=HostPortSet(game_port=30120, rcon_port=30121, query_port=30122),
            data_template_id=req.data_template_id,
            allow_public_test_join=False,
            uncommitted_changes_warning=False,
            memory_max_mb=2048,
            cpu_cores=2,
            export_path=str(root / ".onx" / "branch-exports" / "rt-bg-online"),
        )

    monkeypatch.setattr(BranchRuntimeService, "start_branch_runtime", _fake_start)
    monkeypatch.setattr(
        modpacks_upgrades_router,
        "_verify_branch_container_boot",
        AsyncMock(return_value=(True, None, 1.8)),
    )

    plan_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/upgrades/plan",
        json={
            "branch": "feat",
            "target_mc": "1.21.4",
            "target_loader_id": "paper",
            "target_loader_version": "222",
        },
        headers=header,
    )
    assert plan_res.status_code == 201, plan_res.text
    uid = plan_res.json()["id"]

    apply_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/upgrades/{uid}/apply",
        json={"async_mode": True},
        headers=header,
    )
    assert apply_res.status_code == 202, apply_res.text
    op_id = apply_res.json()["operation_id"]

    final_op: dict[str, Any] = {}
    for _ in range(200):
        res = await client.get(f"/api/v1/operations/{op_id}", headers=header)
        if res.status_code == 200:
            final_op = res.json()
            if final_op.get("status") in ("COMPLETED", "FAILED", "CANCELLED"):
                break
        await asyncio.sleep(0.02)

    assert final_op["status"] == "COMPLETED", final_op
    hg_step = next(s for s in final_op["steps"] if s["step_id"] == "HEALTH_GATE")
    staged_branch = hg_step["context"]["branch"]
    assert staged_branch.startswith("upgrade-")
    staged_info = git_branches.get_branch(SERVER_ID, root, staged_branch)
    assert staged_info is not None and staged_info.worktree_path is not None
    assert (staged_info.worktree_path / "config" / "feat.yml").read_text(
        encoding="utf-8"
    ) == "branch: feat\n"
    assert (
        parse_lockfile((staged_info.worktree_path / "onx-jars.lock.json").read_bytes()).mc
        == "1.21.4"
    )
    # Neither running feat nor main was mutated
    assert parse_lockfile((feat_wt / "onx-jars.lock.json").read_bytes()).mc == "1.21.1"
    main_after = git_branches.get_branch(SERVER_ID, root, "main")
    assert main_after is not None and main_after.sha == main_before.sha


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_background_apply_non_main_branch_skip_health_gate_commits_without_boot(
    wave2_env: tuple[AsyncClient, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, root, feat_wt, header = wave2_env
    layout = ensure_host_state_layout()
    git_branches = GitBranchService(layout)
    main_before = git_branches.get_branch(SERVER_ID, root, "main")
    assert main_before is not None

    from app.modules.versioning.infrastructure.branch_runtime_service import BranchRuntimeService

    start_mock = AsyncMock()
    monkeypatch.setattr(BranchRuntimeService, "start_branch_runtime", start_mock)

    plan_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/upgrades/plan",
        json={
            "branch": "feat",
            "target_mc": "1.21.4",
            "target_loader_id": "paper",
            "target_loader_version": "222",
        },
        headers=header,
    )
    assert plan_res.status_code == 201, plan_res.text
    uid = plan_res.json()["id"]

    apply_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/upgrades/{uid}/apply",
        json={"async_mode": True, "run_health_gate": False},
        headers=header,
    )
    assert apply_res.status_code == 202, apply_res.text
    op_id = apply_res.json()["operation_id"]

    final_op: dict[str, Any] = {}
    for _ in range(200):
        res = await client.get(f"/api/v1/operations/{op_id}", headers=header)
        if res.status_code == 200:
            final_op = res.json()
            if final_op.get("status") in ("COMPLETED", "FAILED", "CANCELLED"):
                break
        await asyncio.sleep(0.02)

    assert final_op["status"] == "COMPLETED", final_op
    start_mock.assert_not_awaited()
    hg_step = next(s for s in final_op["steps"] if s["step_id"] == "HEALTH_GATE")
    assert hg_step["status"] == "SKIPPED"
    assert hg_step["context"]["checks"][0]["status"] == "skipped"
    assert parse_lockfile((feat_wt / "onx-jars.lock.json").read_bytes()).mc == "1.21.4"
    main_after = git_branches.get_branch(SERVER_ID, root, "main")
    assert main_after is not None and main_after.sha == main_before.sha
