"""Addon config resolution endpoint tests for live and branch worktree roots."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.api.v1.routers.files import _normalize_addon_name, _user_can_write_files
from app.core.host_state import ensure_host_state_layout
from app.modules.versioning.domain.lockfile import LoaderRef, LockfileV21
from app.modules.versioning.infrastructure.git_branches import GitBranchService
from app.modules.versioning.infrastructure.git_repository import GitRepositoryService
from tests.helpers import open_test_client, seed_admin_header, seed_server

SERVER_ID = "srv-resolve-config"
SIMPLE_SERVER_ID = "srv-resolve-config-simple"
NOT_GENERATED_MESSAGE = "No config files yet — start the server once to generate them."
PROTECTED_MESSAGE = (
    "Config was generated on the live server. "
    "Switch to a branch or unprotect main to import and edit it."
)


def _empty_lockfile() -> LockfileV21:
    return LockfileV21(
        format=2,
        mc="1.20.4",
        loader=LoaderRef(id="paper", version="499"),
        base_overrides={},
        files=(),
    )


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


async def _setup_advanced_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, dict[str, str]]:
    monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
    monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
    root = tmp_path / "server"
    root.mkdir()
    _write(root / "server.properties", "motd=Hello\nserver-port=25565\n")
    _write(root / "config" / "app.yml", "enabled: true\n")
    await seed_server(
        SERVER_ID, "Resolve Config", root, mode="advanced", minecraft_version="1.20.4"
    )

    layout = ensure_host_state_layout()
    GitRepositoryService(layout).initialize(SERVER_ID, root, _empty_lockfile())
    GitBranchService(layout).create_branch(SERVER_ID, root, "dev")
    header = await seed_admin_header()
    return root, header


def _seed_live_chunky_config(root: Path) -> None:
    _write(root / "plugins" / "Chunky" / "config.yml", "live-config: true\n")
    _write(root / "plugins" / "Chunky" / "nested" / "deep.yml", "live-deep: true\n")
    _write(root / "plugins" / "Chunky" / "Chunky.jar", "jar-bytes")
    _write(root / "plugins" / "Chunky" / "data.db", "db-bytes")
    _write(root / "plugins" / "Chunky" / "key.pem", "secret")


@pytest.mark.asyncio
async def test_simple_mode_resolves_plugin_dir_mod_file_and_mod_dir(tmp_path: Path) -> None:
    root = tmp_path / "simple-server"
    root.mkdir()
    _write(root / "plugins" / "Veinminer" / "config.yml", "veinminer: true\n")
    _write(root / "plugins" / "Chunky" / "config.yml", "chunky: true\n")
    _write(root / "config" / "alexsmobs.toml", "general.enabled = true\n")
    _write(root / "config" / "appleskin-client.toml", "enabled = true\n")
    _write(root / "config" / "chunky" / "general.yml", "chunky: true\n")
    await seed_server(SIMPLE_SERVER_ID, "Simple Resolve", root, mode="simple")
    header = await seed_admin_header()
    url = f"/api/v1/servers/{SIMPLE_SERVER_ID}/files/resolve-addon-config"

    async with open_test_client() as client:
        plugin_res = await client.post(
            url,
            json={"addon_kind": "plugin", "candidates": ["veinminer-paper-2.14.1"]},
            headers=header,
        )
        assert plugin_res.status_code == 200
        plugin_body = plugin_res.json()
        assert plugin_body["status"] == "found"
        assert plugin_body["path"] == "plugins/Veinminer"
        assert plugin_body["file"] is None

        chunky_res = await client.post(
            url,
            json={"addon_kind": "plugin", "candidates": ["Chunky-Bukkit-1.4.40"]},
            headers=header,
        )
        assert chunky_res.json()["path"] == "plugins/Chunky"

        file_res = await client.post(
            url,
            json={"addon_kind": "mod", "candidates": ["alexsmobs"]},
            headers=header,
        )
        file_body = file_res.json()
        assert file_body["status"] == "found"
        assert file_body["path"] == "config"
        assert file_body["file"] == "config/alexsmobs.toml"
        assert file_body["highlight"] == "alexsmobs.toml"

        prefix_file_res = await client.post(
            url,
            json={"addon_kind": "mod", "candidates": ["appleskin"]},
            headers=header,
        )
        assert prefix_file_res.json()["file"] == "config/appleskin-client.toml"

        dir_res = await client.post(
            url,
            json={"addon_kind": "mod", "candidates": ["chunky"]},
            headers=header,
        )
        assert dir_res.json()["status"] == "found"
        assert dir_res.json()["path"] == "config/chunky"

        missing_res = await client.post(
            url,
            json={"addon_kind": "mod", "candidates": ["absent-addon"]},
            headers=header,
        )
        assert missing_res.json()["status"] == "not_generated"
        assert missing_res.json()["message"] == NOT_GENERATED_MESSAGE
        assert missing_res.json()["path"] is None


@pytest.mark.asyncio
async def test_simple_mode_rejects_traversal_candidates(tmp_path: Path) -> None:
    root = tmp_path / "simple-traversal"
    root.mkdir()
    _write(root / "config" / "alexsmobs.toml", "enabled = true\n")
    await seed_server(SIMPLE_SERVER_ID, "Simple Traversal", root, mode="simple")
    header = await seed_admin_header()

    async with open_test_client() as client:
        res = await client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/files/resolve-addon-config",
            json={"addon_kind": "mod", "candidates": ["../secret", "..\\windows", "a/b"]},
            headers=header,
        )
        assert res.status_code == 200
        assert res.json()["status"] == "not_generated"
        assert res.json()["path"] is None
        assert res.json()["file"] is None


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="POSIX-only branch worktree resolution tests")
async def test_branch_worktree_match_wins_without_importing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, header = await _setup_advanced_server(tmp_path, monkeypatch)
    dev_worktree = root / ".onx" / "worktrees" / "dev"
    _write(dev_worktree / "plugins" / "Veinminer" / "config.yml", "worktree: true\n")
    _seed_live_chunky_config(root)

    async with open_test_client() as client:
        res = await client.post(
            f"/api/v1/servers/{SERVER_ID}/files/resolve-addon-config",
            json={
                "addon_kind": "plugin",
                "candidates": ["veinminer-paper-2.14.1"],
                "branch": "dev",
            },
            headers=header,
        )
        assert res.status_code == 200
        assert res.json()["status"] == "found"
        assert res.json()["path"] == "plugins/Veinminer"
        assert res.json()["imported_files"] == 0


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="POSIX-only branch worktree resolution tests")
async def test_branch_never_imports_class_b_files_from_main_live_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, header = await _setup_advanced_server(tmp_path, monkeypatch)
    dev_worktree = root / ".onx" / "worktrees" / "dev"
    _seed_live_chunky_config(root)

    async with open_test_client() as client:
        res = await client.post(
            f"/api/v1/servers/{SERVER_ID}/files/resolve-addon-config",
            json={"addon_kind": "plugin", "candidates": ["chunky"], "branch": "dev"},
            headers=header,
        )
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "not_generated"
        assert body["message"] == NOT_GENERATED_MESSAGE
        assert body["path"] is None
        assert body["imported_files"] == 0

    assert not (dev_worktree / "plugins" / "Chunky").exists()
    assert (root / "plugins" / "Chunky" / "config.yml").read_text() == "live-config: true\n"


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="POSIX-only branch worktree resolution tests")
async def test_branch_imports_class_b_files_from_branch_export_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.persistence.db import database
    from app.modules.versioning.infrastructure.models import (
        ServerBranchModel,
        ServerCommitModel,
        ServerRuntimeModel,
    )

    root, header = await _setup_advanced_server(tmp_path, monkeypatch)
    dev_worktree = root / ".onx" / "worktrees" / "dev"
    _seed_live_chunky_config(root)
    export_root = root / ".onx" / "branch-exports" / "rt-export-1"
    _write(export_root / "plugins" / "Chunky" / "config.yml", "export-config: true\n")
    _write(export_root / "plugins" / "Chunky" / "nested" / "deep.yml", "export-deep: true\n")
    _write(export_root / "plugins" / "Chunky" / "Chunky.jar", "export-jar")
    assert database._session_factory is not None
    async with database.session_factory() as session:
        session.add(
            ServerCommitModel(
                id="commit-export-1",
                server_id=SERVER_ID,
                message="export seed",
                manifest_json={},
            )
        )
        await session.flush()
        from sqlalchemy import select

        branch_row = (
            await session.execute(
                select(ServerBranchModel).where(
                    ServerBranchModel.server_id == SERVER_ID,
                    ServerBranchModel.name == "dev",
                )
            )
        ).scalars().first()
        if branch_row is None:
            session.add(
                ServerBranchModel(
                    id="br-export-1",
                    server_id=SERVER_ID,
                    name="dev",
                    active_runtime_id="rt-export-1",
                )
            )
        else:
            branch_row.active_runtime_id = "rt-export-1"
        session.add(
            ServerRuntimeModel(
                id="rt-export-1",
                server_id=SERVER_ID,
                commit_id="commit-export-1",
                branch_name="dev",
                status="stopped",
                export_path=str(export_root),
            )
        )
        await session.commit()

    async with open_test_client() as client:
        res = await client.post(
            f"/api/v1/servers/{SERVER_ID}/files/resolve-addon-config",
            json={"addon_kind": "plugin", "candidates": ["chunky"], "branch": "dev"},
            headers=header,
        )
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "imported"
        assert body["imported_files"] == 2
        assert body["path"] == "plugins/Chunky"

    assert (dev_worktree / "plugins" / "Chunky" / "config.yml").read_text() == (
        "export-config: true\n"
    )
    assert (dev_worktree / "plugins" / "Chunky" / "nested" / "deep.yml").read_text() == (
        "export-deep: true\n"
    )
    assert not (dev_worktree / "plugins" / "Chunky" / "Chunky.jar").exists()


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="POSIX-only branch worktree resolution tests")
async def test_existing_worktree_files_are_never_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, header = await _setup_advanced_server(tmp_path, monkeypatch)
    dev_worktree = root / ".onx" / "worktrees" / "dev"
    _write(dev_worktree / "plugins" / "Chunky" / "config.yml", "worktree-edit: true\n")
    _seed_live_chunky_config(root)

    async with open_test_client() as client:
        res = await client.post(
            f"/api/v1/servers/{SERVER_ID}/files/resolve-addon-config",
            json={"addon_kind": "plugin", "candidates": ["chunky"], "branch": "dev"},
            headers=header,
        )
        assert res.json()["status"] == "found"

    assert (dev_worktree / "plugins" / "Chunky" / "config.yml").read_text() == (
        "worktree-edit: true\n"
    )


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="POSIX-only branch worktree resolution tests")
async def test_protected_main_returns_protected_branch_for_live_only_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, header = await _setup_advanced_server(tmp_path, monkeypatch)
    main_worktree = root / ".onx" / "worktrees" / "main"
    _seed_live_chunky_config(root)
    (root / "plugins" / "WorldEdit").mkdir(parents=True, exist_ok=True)

    async with open_test_client() as client:
        res = await client.post(
            f"/api/v1/servers/{SERVER_ID}/files/resolve-addon-config",
            json={"addon_kind": "plugin", "candidates": ["chunky"], "branch": "main"},
            headers=header,
        )
        assert res.status_code == 200
        assert res.json()["status"] == "protected_branch"
        assert res.json()["message"] == PROTECTED_MESSAGE

        empty_res = await client.post(
            f"/api/v1/servers/{SERVER_ID}/files/resolve-addon-config",
            json={"addon_kind": "plugin", "candidates": ["worldedit"], "branch": "main"},
            headers=header,
        )
        assert empty_res.json()["status"] == "protected_branch"

        missing_res = await client.post(
            f"/api/v1/servers/{SERVER_ID}/files/resolve-addon-config",
            json={"addon_kind": "plugin", "candidates": ["absent-addon"], "branch": "dev"},
            headers=header,
        )
        assert missing_res.json()["status"] == "not_generated"
        assert missing_res.json()["message"] == NOT_GENERATED_MESSAGE

    assert not (main_worktree / "plugins" / "Chunky").exists()


def test_addon_name_normalization_and_write_permission_helpers() -> None:
    assert _normalize_addon_name("veinminer-paper-2.14.1") == "veinminer"
    assert _normalize_addon_name("Chunky-Bukkit-1.4.40") == "chunky"
    assert _normalize_addon_name("alexsmobs") == "alexsmobs"
    assert _normalize_addon_name("../secret") is None
    assert _normalize_addon_name("a/b") is None
    assert _user_can_write_files({"permissions": ["admin:full"]}, "srv-x", None) is True
    viewer_ctx = {
        "user_id": "u-viewer",
        "global_role": "viewer",
        "server_memberships": {"srv-x": "viewer"},
        "db_resolved": True,
        "permissions": [],
    }
    assert _user_can_write_files(viewer_ctx, "srv-x", None) is False
