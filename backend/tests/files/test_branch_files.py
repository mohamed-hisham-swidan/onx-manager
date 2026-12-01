"""Branch-aware Files API tests for Advanced Git worktrees vs Simple live roots."""

from __future__ import annotations

import io
import os
from pathlib import Path

import pytest

from app.core.host_state import ensure_host_state_layout
from app.modules.versioning.domain.lockfile import LoaderRef, LockfileV21
from app.modules.versioning.infrastructure.git_branches import GitBranchService
from app.modules.versioning.infrastructure.git_repository import GitRepositoryService
from tests.helpers import open_test_client, seed_admin_header, seed_server

SERVER_ID = "srv-branch-files"


def _empty_lockfile() -> LockfileV21:
    return LockfileV21(
        format=2,
        mc="1.20.4",
        loader=LoaderRef(id="paper", version="499"),
        base_overrides={},
        files=(),
    )


async def _setup_advanced_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, object, dict[str, str]]:
    monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
    monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
    root = tmp_path / "server"
    root.mkdir()
    (root / "server.properties").write_text("motd=Hello\nserver-port=25565\n", encoding="utf-8")
    (root / "config").mkdir()
    (root / "config" / "app.yml").write_text("enabled: true\n", encoding="utf-8")
    await seed_server(SERVER_ID, "Branch Files", root, mode="advanced", minecraft_version="1.20.4")

    layout = ensure_host_state_layout()
    GitRepositoryService(layout).initialize(SERVER_ID, root, _empty_lockfile())
    GitBranchService(layout).create_branch(SERVER_ID, root, "dev")
    header = await seed_admin_header()
    return root, layout, header


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="POSIX-only Git branch/worktree API tests")
async def test_main_branch_readonly_and_git_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _, header = await _setup_advanced_server(tmp_path, monkeypatch)
    async with open_test_client() as client:
        listed = await client.get(f"/api/v1/servers/{SERVER_ID}/files", headers=header)
        assert listed.status_code == 200
        names = {e["name"] for e in listed.json()}
        assert "server.properties" in names and ".git" not in names

        assert (
            await client.get(
                f"/api/v1/servers/{SERVER_ID}/files", params={"path": ".git"}, headers=header
            )
        ).status_code == 403
        assert (
            await client.put(
                f"/api/v1/servers/{SERVER_ID}/files/content",
                params={"path": "server.properties", "branch": "main"},
                json={"content": "motd=Changed\n"},
                headers=header,
            )
        ).status_code == 403
        assert (
            await client.post(
                f"/api/v1/servers/{SERVER_ID}/files/upload",
                params={"path": "config", "branch": "main"},
                files={"file": ("blocked.yml", io.BytesIO(b"x: 1\n"), "text/yaml")},
                headers=header,
            )
        ).status_code == 403

    assert (root / "server.properties").read_text(encoding="utf-8").startswith("motd=Hello")


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="POSIX-only Git branch/worktree API tests")
async def test_feature_branch_crud_class_b_enforcement_and_reserved_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, layout, header = await _setup_advanced_server(tmp_path, monkeypatch)
    worktree = root / ".onx" / "worktrees" / "dev"

    async with open_test_client() as client:
        # Class-B write, upload, mkdir, delete isolated to dev worktree
        assert (
            await client.put(
                f"/api/v1/servers/{SERVER_ID}/files/content",
                params={"path": "config/feature.yml", "branch": "dev"},
                json={"content": "feature: true\n"},
                headers=header,
            )
        ).status_code == 200
        assert (worktree / "config" / "feature.yml").read_text() == "feature: true\n"
        assert not (root / "config" / "feature.yml").exists()

        up_ok = await client.post(
            f"/api/v1/servers/{SERVER_ID}/files/upload",
            params={"path": "config", "branch": "dev"},
            files={"file": ("extra.yml", io.BytesIO(b"k: v\n"), "text/yaml")},
            headers=header,
        )
        assert up_ok.status_code == 201 and (worktree / "config" / "extra.yml").exists()

        assert (
            await client.post(
                f"/api/v1/servers/{SERVER_ID}/files/mkdir",
                params={"path": "newdir", "branch": "dev"},
                headers=header,
            )
        ).status_code == 201
        assert (
            await client.delete(
                f"/api/v1/servers/{SERVER_ID}/files",
                params={"path": "config/feature.yml", "branch": "dev"},
                headers=header,
            )
        ).status_code == 204

        # Non-Class-B edits & uploads (.jar, .pem, .db, random.txt) blocked on branch
        for bad_path in ("mods/example.jar", "config/server.pem", "random.txt"):
            r = await client.put(
                f"/api/v1/servers/{SERVER_ID}/files/content",
                params={"path": bad_path, "branch": "dev"},
                json={"content": "x\n"},
                headers=header,
            )
            assert r.status_code == 403, bad_path

        for path_arg, fname in (("config", "bad.db"), ("plugins", "BadPlugin.jar")):
            r = await client.post(
                f"/api/v1/servers/{SERVER_ID}/files/upload",
                params={"path": path_arg, "branch": "dev"},
                files={"file": (fname, io.BytesIO(b"PK\x03\x04"), "application/octet-stream")},
                headers=header,
            )
            assert r.status_code == 403, fname

        # Reserved panel-managed files immutable
        for name in ("onx-jars.lock.json", ".gitattributes"):
            orig = (worktree / name).read_bytes()
            assert (
                await client.put(
                    f"/api/v1/servers/{SERVER_ID}/files/content",
                    params={"path": name, "branch": "dev"},
                    json={"content": "tampered\n"},
                    headers=header,
                )
            ).status_code == 403
            assert (
                await client.delete(
                    f"/api/v1/servers/{SERVER_ID}/files",
                    params={"path": name, "branch": "dev"},
                    headers=header,
                )
            ).status_code == 403
            assert (worktree / name).read_bytes() == orig

        # Unknown (404) and archived (409) branches rejected
        assert (
            await client.get(
                f"/api/v1/servers/{SERVER_ID}/files", params={"branch": "missing"}, headers=header
            )
        ).status_code == 404
        GitBranchService(layout).create_branch(SERVER_ID, root, "archived-branch")
        GitBranchService(layout).archive_branch(SERVER_ID, root, "archived-branch")
        assert (
            await client.get(
                f"/api/v1/servers/{SERVER_ID}/files",
                params={"branch": "archived-branch"},
                headers=header,
            )
        ).status_code == 409


@pytest.mark.asyncio
async def test_simple_server_ignores_branch_param_and_uses_live_root(tmp_path: Path) -> None:
    root = tmp_path / "simple-srv"
    root.mkdir()
    (root / "ops.txt").write_text("live-root\n", encoding="utf-8")
    await seed_server("srv-simple-files", "Simple", root, mode="simple")
    header = await seed_admin_header()

    async with open_test_client() as client:
        resp = await client.get(
            "/api/v1/servers/srv-simple-files/files", params={"branch": "dev"}, headers=header
        )
        assert resp.status_code == 200
        assert "ops.txt" in {e["name"] for e in resp.json()}
