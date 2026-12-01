"""Read-only scope=logs Files API, advanced branch log isolation, and Windows fallback tests."""

from __future__ import annotations

import gzip
import io
import os
import time
import uuid
from pathlib import Path

import pytest

from app.api.v1.routers import files as files_router
from app.core.allowlist import SymlinkEscapeError
from app.core.host_state import ensure_host_state_layout
from app.core.persistence.db import database
from app.modules.versioning.domain.lockfile import LoaderRef, LockfileV21
from app.modules.versioning.infrastructure import directory_swap
from app.modules.versioning.infrastructure.git_branches import GitBranchService
from app.modules.versioning.infrastructure.git_repository import GitRepositoryService
from app.modules.versioning.infrastructure.models import (
    ServerBranchModel,
    ServerCommitModel,
    ServerRuntimeModel,
)
from tests.helpers import open_test_client, seed_admin_header, seed_server


@pytest.mark.asyncio
async def test_logs_scope_pinning_decompression_containment_and_readonly(tmp_path: Path) -> None:
    root = tmp_path / "simple-logs-srv"
    (root / "logs").mkdir(parents=True)
    (root / "crash-reports").mkdir()
    (root / "plugins" / "Essentials" / "logs" / "nested").mkdir(parents=True)

    latest = root / "logs" / "latest.log"
    latest.write_text("[12:00:00 INFO]: Done (1.2s)!\n", encoding="utf-8")
    old = root / "logs" / "2026-11-20-1.log"
    old.write_text("[10:00:00 WARN]: Old warning\n", encoding="utf-8")
    (root / "logs" / "2026-11-21-1.log.gz").write_bytes(
        gzip.compress(b"[11:00:00 INFO]: Compressed line\n")
    )
    crash = root / "crash-reports" / "crash-2026-11-24.txt"
    crash.write_text("---- Minecraft Crash Report ----\n", encoding="utf-8")
    (root / "plugins" / "Essentials" / "plugin.log").write_text("p1\n", encoding="utf-8")
    (root / "plugins" / "Essentials" / "logs" / "debug.log").write_text("p2\n", encoding="utf-8")
    (root / "plugins" / "Essentials" / "logs" / "nested" / "too_deep.log").write_text("hidden\n")
    (root / ".env").write_text("SECRET=123\n")

    outside = tmp_path / "outside.log"
    outside.write_text("TOP_SECRET\n")
    if os.name == "posix":
        os.symlink(outside, root / "logs" / "escape.log")

    now = time.time()
    os.utime(old, (now - 10, now - 10))
    os.utime(latest, (now - 1000, now - 1000))
    os.utime(crash, (now - 2000, now - 2000))

    await seed_server("srv-logs", "Logs Server", root, mode="simple")
    header = await seed_admin_header()

    async with open_test_client() as client:
        resp = await client.get(
            "/api/v1/servers/srv-logs/files", params={"scope": "logs"}, headers=header
        )
        assert resp.status_code == 200
        entries = resp.json()
        paths = [e["path"] for e in entries]
        assert paths[0] == "crash-reports/crash-2026-11-24.txt"
        assert paths[1] == "logs/latest.log"
        assert "plugins/Essentials/logs/debug.log" in paths
        assert "plugins/Essentials/logs/nested/too_deep.log" not in paths
        assert "logs/escape.log" not in paths and ".env" not in paths
        assert all(e["editable"] is False for e in entries)

        # Read plain & gzipped logs; block symlink & .env
        rd_gz = await client.get(
            "/api/v1/servers/srv-logs/files/content",
            params={"path": "logs/2026-11-21-1.log.gz", "scope": "logs"},
            headers=header,
        )
        assert rd_gz.status_code == 200 and rd_gz.json()["is_compressed"] is True
        assert "Compressed line" in rd_gz.json()["content"]

        if os.name == "posix":
            assert (
                await client.get(
                    "/api/v1/servers/srv-logs/files/content",
                    params={"path": "logs/escape.log", "scope": "logs"},
                    headers=header,
                )
            ).status_code == 403
        assert (
            await client.get(
                "/api/v1/servers/srv-logs/files/content",
                params={"path": ".env", "scope": "logs"},
                headers=header,
            )
        ).status_code == 403

        # All mutating verbs blocked with LOGS_READ_ONLY
        for method, url, kw in (
            (
                "PUT",
                "/api/v1/servers/srv-logs/files/content",
                {"params": {"path": "logs/latest.log", "scope": "logs"}, "json": {"content": "x"}},
            ),
            (
                "DELETE",
                "/api/v1/servers/srv-logs/files",
                {"params": {"path": "logs/latest.log", "scope": "logs"}},
            ),
            (
                "POST",
                "/api/v1/servers/srv-logs/files/upload",
                {
                    "params": {"path": "logs", "scope": "logs"},
                    "files": {"file": ("evil.log", io.BytesIO(b"x"), "text/plain")},
                },
            ),
            (
                "POST",
                "/api/v1/servers/srv-logs/files/mkdir",
                {"params": {"path": "logs/sub", "scope": "logs"}},
            ),
        ):
            r = await client.request(method, url, headers=header, **kw)
            assert r.status_code == 403 and r.json()["code"] == "LOGS_READ_ONLY"


@pytest.mark.asyncio
async def test_logs_scope_large_file_tail_truncates_while_download_is_full(tmp_path: Path) -> None:
    root = tmp_path / "tail-srv"
    (root / "logs").mkdir(parents=True)
    padding = b"INFO padding line\n" * 300_000
    marker = b"[12:34:56 ERROR]: FINAL_CRASH_TAIL_MARKER\n"
    (root / "logs" / "latest.log").write_bytes(padding + marker)

    await seed_server("srv-tail", "Tail Server", root, mode="simple")
    header = await seed_admin_header()

    async with open_test_client() as client:
        rd = await client.get(
            "/api/v1/servers/srv-tail/files/content",
            params={"path": "logs/latest.log", "scope": "logs"},
            headers=header,
        )
        assert rd.status_code == 200 and rd.json()["truncated"] is True
        assert "FINAL_CRASH_TAIL_MARKER" in rd.json()["content"]

        dl = await client.get(
            "/api/v1/servers/srv-tail/files/download",
            params={"path": "logs/latest.log", "scope": "logs"},
            headers=header,
        )
        assert dl.status_code == 200 and len(dl.content) == len(padding) + len(marker)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="POSIX-only Git branch runtime logs test")
async def test_logs_scope_advanced_branch_runtime_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
    monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
    root = tmp_path / "adv-srv"
    (root / "logs").mkdir(parents=True)
    (root / "server.properties").write_text("motd=Hello\n")
    (root / "logs" / "latest.log").write_text("[INFO] MAIN_RUNTIME_LOG\n")

    sid = "srv-adv-logs"
    await seed_server(sid, "Adv Logs", root, mode="advanced", minecraft_version="1.20.4")
    layout = ensure_host_state_layout()
    lf = LockfileV21(
        format=2,
        mc="1.20.4",
        loader=LoaderRef(id="paper", version="499"),
        base_overrides={},
        files=(),
    )
    GitRepositoryService(layout).initialize(sid, root, lf)
    GitBranchService(layout).create_branch(sid, root, "dev")
    header = await seed_admin_header()

    async with open_test_client() as client:
        # Unprovisioned dev branch returns [] and never leaks main logs
        empty = await client.get(
            f"/api/v1/servers/{sid}/files",
            params={"branch": "dev", "scope": "logs"},
            headers=header,
        )
        assert empty.status_code == 200 and empty.json() == []
        assert (
            await client.get(
                f"/api/v1/servers/{sid}/files/content",
                params={"path": "logs/latest.log", "branch": "dev", "scope": "logs"},
                headers=header,
            )
        ).status_code == 404

        # Provisioned dev branch export serves its own logs only
        rt_id = uuid.uuid4().hex
        export_dir = root / ".onx" / "branch-exports" / rt_id
        (export_dir / "logs").mkdir(parents=True)
        (export_dir / "logs" / "latest.log").write_text("[INFO] DEV_BRANCH_RUNTIME_LOG\n")

        assert database._session_factory is not None
        async with database._session_factory() as sess:
            cid = "c" * 40
            sess.add(ServerCommitModel(id=cid, server_id=sid, message="init", manifest_json={}))
            sess.add(
                ServerBranchModel(
                    id=uuid.uuid4().hex,
                    server_id=sid,
                    name="dev",
                    head_commit_id=cid,
                    active_runtime_id=rt_id,
                )
            )
            sess.add(
                ServerRuntimeModel(
                    id=rt_id,
                    server_id=sid,
                    commit_id=cid,
                    status="running",
                    branch_name="dev",
                    export_path=str(export_dir),
                )
            )
            await sess.commit()

        dev_rd = await client.get(
            f"/api/v1/servers/{sid}/files/content",
            params={"path": "logs/latest.log", "branch": "dev", "scope": "logs"},
            headers=header,
        )
        assert dev_rd.status_code == 200
        assert "DEV_BRANCH_RUNTIME_LOG" in dev_rd.json()["content"]
        assert "MAIN_RUNTIME_LOG" not in dev_rd.json()["content"]


@pytest.mark.asyncio
async def test_windows_fallback_helpers_and_reparse_point_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(directory_swap, "_is_posix", lambda: False)
    swap_child = tmp_path / "swap" / "child.txt"
    swap_child.parent.mkdir(parents=True)
    directory_swap._fsync_parent(swap_child)

    root = tmp_path / "win-srv"
    (root / "logs").mkdir(parents=True)
    (root / "crash-reports").mkdir()
    (root / "logs" / "latest.log").write_text("[INFO] win log\n")
    (root / "crash-reports" / "crash-1.txt").write_text("crash\n")
    (root / ".env").write_text("SECRET=1\n")

    outside = tmp_path / "outside.log"
    outside.write_text("NOPE\n")
    if os.name == "posix":
        os.symlink(outside, root / "logs" / "escape.log")

    monkeypatch.setattr(files_router, "_is_posix", lambda: False)

    with pytest.raises(ValueError):
        files_router._resolve_safe_disk_path_win(str(root), "../outside.log")
    with pytest.raises(ValueError):
        files_router._resolve_safe_disk_path_win(str(root), "C:outside.log")
    if os.name == "posix":
        with pytest.raises(SymlinkEscapeError):
            files_router._resolve_safe_disk_path_win(str(root), "logs/escape.log")
        with pytest.raises(SymlinkEscapeError):
            files_router._open_safe_path_fd_win(str(root), "logs/escape.log")

    # Simulated NTFS reparse point rejected
    reparse_dir = root / "plugins" / "JunctionPlugin"
    reparse_dir.mkdir(parents=True)
    reparse_flag = getattr(files_router.stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    monkeypatch.setattr(
        files_router.stat, "FILE_ATTRIBUTE_REPARSE_POINT", reparse_flag, raising=False
    )
    orig_lstat = files_router.os.lstat

    def _fake_lstat(p, *a, **kw):
        st = orig_lstat(p, *a, **kw)
        if Path(p) == reparse_dir:

            class _FakeStat:
                st_mode = st.st_mode
                st_mtime = st.st_mtime
                st_size = st.st_size
                st_file_attributes = reparse_flag

            return _FakeStat()
        return st

    monkeypatch.setattr(files_router.os, "lstat", _fake_lstat)
    with pytest.raises(SymlinkEscapeError):
        files_router._resolve_safe_disk_path_win(str(root), "plugins/JunctionPlugin/cfg.yml")
    monkeypatch.setattr(files_router.os, "lstat", orig_lstat)

    await seed_server("srv-win-sim", "Win Sim", root, mode="simple")
    header = await seed_admin_header()
    async with open_test_client() as client:
        r_logs = await client.get(
            "/api/v1/servers/srv-win-sim/files", params={"scope": "logs"}, headers=header
        )
        assert r_logs.status_code == 200
        assert [e["path"] for e in r_logs.json()] == [
            "crash-reports/crash-1.txt",
            "logs/latest.log",
        ]
        assert (
            await client.get(
                "/api/v1/servers/srv-win-sim/files/content",
                params={"path": ".env"},
                headers=header,
            )
        ).status_code == 403
