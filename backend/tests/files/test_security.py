"""Path traversal, symlink/reparse containment, protected folders, and sensitive file guards."""

from __future__ import annotations

import io
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.exceptions import PathContainmentError
from app.core.fs_utils import assert_inside_root
from app.main import app as main_app
from app.modules.server.application.services.filesystem_reconciliation import (
    FilesystemReconciliationService,
)
from app.modules.server.infrastructure.fs import LocalFileSystem
from app.modules.versioning.application.commands.remove_materialization import (
    RemoveMaterializationCommand,
    RemoveMaterializationHandler,
)
from app.modules.versioning.domain.entities import Materialization
from app.modules.versioning.domain.value_objects import PathClassification
from tests.helpers import open_test_client, seed_admin_header, seed_server

PROTECTED_PATHS = [
    ".onx",
    ".ONX",
    ".onx.",
    ".onx ",
    ".onx/tests/t1/server.properties",
    ".onx-manager/server.json",
    ".Onx-Manager./server.json",
    ".mcsmanager/server.json",
    ".MCSMANAGER /server.json",
    "world/.onx/data.txt",
]


def _symlink(link: Path, target: Path) -> None:
    if not hasattr(os, "symlink"):
        pytest.skip("symlink unsupported")
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symlink privilege not held")
        raise


@pytest.mark.asyncio
async def test_path_traversal_blocked(tmp_path: Path) -> None:
    root = tmp_path / "srv_sec"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "passwords.txt"
    secret.write_text("secret123")

    await seed_server("srv-sec", "Secure", root)
    admin_h = await seed_admin_header()

    async with open_test_client() as client:
        r_rel = await client.get(
            "/api/v1/servers/srv-sec/files/content",
            params={"path": "../../outside/passwords.txt"},
            headers=admin_h,
        )
        assert r_rel.status_code == 403

        r_abs = await client.get(
            "/api/v1/servers/srv-sec/files/content",
            params={"path": str(secret)},
            headers=admin_h,
        )
        assert r_abs.status_code in (403, 404)


@pytest.mark.asyncio
async def test_symlink_escape_blocked(tmp_path: Path) -> None:
    root = tmp_path / "srv_sec"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "passwords.txt"
    secret.write_text("secret123")
    _symlink(root / "escaped_link", secret)

    await seed_server("srv-sec", "Secure", root)
    admin_h = await seed_admin_header()
    async with open_test_client() as client:
        r_sym = await client.get(
            "/api/v1/servers/srv-sec/files/content",
            params={"path": "escaped_link"},
            headers=admin_h,
        )
        assert r_sym.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "env_path",
    [".env", ".env.", ".env ", ".ENV", ".Env. .", "./.env", "config/../.env", "a/b/../../.env"],
)
async def test_sensitive_env_variants_blocked_on_all_verbs(tmp_path: Path, env_path: str) -> None:
    root = tmp_path / "srv_env"
    root.mkdir()
    (root / ".env").write_text("SECRET=1\n")
    (root / "config").mkdir()
    await seed_server("srv-env", "Env Server", root)
    admin_h = await seed_admin_header()

    base = "/api/v1/servers/srv-env/files"
    async with open_test_client() as client:
        assert (
            await client.get(f"{base}/content", params={"path": env_path}, headers=admin_h)
        ).status_code == 403
        assert (
            await client.get(f"{base}/download", params={"path": env_path}, headers=admin_h)
        ).status_code == 403
        assert (
            await client.put(
                f"{base}/content",
                params={"path": env_path},
                json={"content": "HACKED=1"},
                headers=admin_h,
            )
        ).status_code == 403
        assert (
            await client.delete(base, params={"path": env_path}, headers=admin_h)
        ).status_code == 403
    assert (root / ".env").read_text() == "SECRET=1\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("rel", PROTECTED_PATHS)
async def test_protected_internal_folders_denied_across_every_operation(
    tmp_path: Path, rel: str
) -> None:
    root = tmp_path / "srv_prot"
    (root / ".onx" / "tests" / "t1").mkdir(parents=True)
    (root / ".onx" / "tests" / "t1" / "server.properties").write_text("a=b")
    (root / ".onx-manager").mkdir()
    (root / ".onx-manager" / "server.json").write_text("{}")
    (root / ".mcsmanager").mkdir()
    (root / ".mcsmanager" / "server.json").write_text("{}")
    (root / "world" / ".onx").mkdir(parents=True)
    (root / "world" / ".onx" / "data.txt").write_text("x")
    (root / "ops.txt").write_text("ok")

    await seed_server("srv-prot", "Protected", root)
    admin_h = await seed_admin_header()
    base = "/api/v1/servers/srv-prot/files"
    params = {"path": rel}

    async with open_test_client() as client:
        responses = [
            await client.get(base, params=params, headers=admin_h),
            await client.get(f"{base}/content", params=params, headers=admin_h),
            await client.get(f"{base}/download", params=params, headers=admin_h),
            await client.put(
                f"{base}/content", params=params, json={"content": "x"}, headers=admin_h
            ),
            await client.delete(base, params=params, headers=admin_h),
            await client.post(f"{base}/mkdir", params=params, headers=admin_h),
            await client.post(
                f"{base}/upload",
                params=params,
                files={"file": ("a.txt", io.BytesIO(b"x"))},
                headers=admin_h,
            ),
        ]
        assert [r.status_code for r in responses] == [403] * len(responses)

        # Listing hides all protected folders
        listed = await client.get(base, headers=admin_h)
        assert [e["name"] for e in listed.json()] == ["world", "ops.txt"]

    assert (root / ".onx" / "tests" / "t1" / "server.properties").read_text() == "a=b"


@pytest.mark.asyncio
async def test_symlink_deletion_safety_and_dangling_listing(tmp_path: Path) -> None:
    root = tmp_path / "srv_sym"
    (root / "real").mkdir(parents=True)
    (root / "real" / "keep.txt").write_text("keep")
    (root / "ops.txt").write_text("ok")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "victim.txt").write_text("v")

    _symlink(root / "link", root / "real")
    _symlink(root / "flink", root / "ops.txt")
    _symlink(root / "broken", root / "nope")
    _symlink(root / "esc", outside)

    await seed_server("srv-sym", "Symlink", root)
    admin_h = await seed_admin_header()
    base = "/api/v1/servers/srv-sym/files"

    async with open_test_client() as client:
        # Listing survives dangling symlink
        listed = await client.get(base, headers=admin_h)
        assert listed.status_code == 200 and "broken" in [e["name"] for e in listed.json()]

        # Deleting symlinks removes only the link, preserving targets
        for name in ("link", "flink", "broken"):
            assert (
                await client.delete(base, params={"path": name}, headers=admin_h)
            ).status_code == 204
            assert not (root / name).is_symlink()
        assert (root / "real" / "keep.txt").read_text() == "keep"
        assert (root / "ops.txt").read_text() == "ok"

        # Deleting through an escaping directory symlink is refused
        assert (
            await client.delete(base, params={"path": "esc/victim.txt"}, headers=admin_h)
        ).status_code == 403
        assert (outside / "victim.txt").exists()


def test_no_file_rename_or_move_route_exists() -> None:
    for path in main_app.openapi()["paths"]:
        assert "/files/" not in path or not any(
            seg in path.lower() for seg in ("/rename", "/move")
        ), f"unexpected rename/move route: {path}"


class TestPathContainmentPrimitives:
    def test_assert_inside_root_and_delete_dir_reject_escapes(self, tmp_path: Path) -> None:
        root = tmp_path / "server"
        sibling = tmp_path / "server2"
        child = root / "a" / "b"
        child.mkdir(parents=True)
        sibling.mkdir()
        (root / "keep.txt").write_text("x")

        assert assert_inside_root(child, root) == child.resolve()
        for bad in (root, tmp_path, sibling):
            with pytest.raises(PathContainmentError):
                assert_inside_root(bad, root)
            with pytest.raises(PathContainmentError):
                LocalFileSystem().delete_dir(str(bad), root=str(root))

        LocalFileSystem().delete_dir(str(child), root=str(root))
        assert not child.exists()

    def test_assert_inside_root_and_delete_dir_reject_symlink_escape(self, tmp_path: Path) -> None:
        root = tmp_path / "server"
        root.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "data.txt").write_text("x")
        link = root / "esc_link"
        _symlink(link, outside)
        with pytest.raises(PathContainmentError):
            assert_inside_root(link, root)
        with pytest.raises(PathContainmentError):
            LocalFileSystem().delete_dir(str(link), root=str(root))
        assert (outside / "data.txt").exists()

    @pytest.mark.asyncio
    async def test_materialization_and_reconciliation_containment(self, tmp_path: Path) -> None:
        container = tmp_path / "srv" / ".onx" / "tests"
        target = container / "t1"
        target.mkdir(parents=True)
        (target / "f.txt").write_text("x")

        # stage_path blocks sibling-prefix trick (t1 vs t12)
        mat = Materialization(id="m1", commit_id="c1", root_path=str(target), server_id="s1")
        assert mat.stage_path("sub/file.txt", PathClassification.TRACKED) == os.path.normpath(
            target / "sub" / "file.txt"
        )
        with pytest.raises(ValueError, match="escapes materialization root"):
            mat.stage_path("../t12/file.txt", PathClassification.TRACKED)

        def _make_handler(path: str) -> RemoveMaterializationHandler:
            repo = MagicMock()
            repo.get_materialization = AsyncMock(
                return_value=Materialization(
                    id="m1", commit_id="c1", root_path=path, server_id="s1"
                )
            )
            repo.save_materialization = AsyncMock()
            srepo = MagicMock()
            srepo.get = AsyncMock(return_value=SimpleNamespace(mode="advanced"))
            return RemoveMaterializationHandler(server_repo=srepo, versioning_repo=repo)

        with pytest.raises(PathContainmentError):
            await _make_handler(str(container)).handle(
                RemoveMaterializationCommand(materialization_id="m1", server_id="s1")
            )

        res = await _make_handler(str(target)).handle(
            RemoveMaterializationCommand(materialization_id="m1", server_id="s1")
        )
        assert res.success is True and not target.exists()

        # FilesystemReconciliationService rejects sibling prefix (servers vs servers2)
        data_dir = tmp_path / "servers"
        sibling = tmp_path / "servers2" / "x"
        child = data_dir / "x"
        sibling.mkdir(parents=True)
        child.mkdir(parents=True)
        assert FilesystemReconciliationService._is_outside_data_dir(
            None, SimpleNamespace(deployment=SimpleNamespace(root_path=str(sibling))), str(data_dir)
        )
        assert not FilesystemReconciliationService._is_outside_data_dir(
            None, SimpleNamespace(deployment=SimpleNamespace(root_path=str(child))), str(data_dir)
        )
