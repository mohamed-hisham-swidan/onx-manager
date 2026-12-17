from __future__ import annotations

import asyncio
import contextlib
import uuid
from typing import Any

from app.core.query_bus import Query, QueryHandler
from app.modules.versioning.domain.repository import VersioningRepository
from app.modules.versioning.infrastructure.git_save_commit import commit_candidates


class GetServerBranchesQuery(Query):
    server_id: str


def _branch_row(branch: Any) -> dict[str, Any]:
    status = getattr(branch.status, "value", branch.status)
    policy = (
        branch.protection_policy.to_dict()
        if getattr(branch, "protection_policy", None) is not None
        else None
    )
    created_at = branch.created_at
    active_runtime_id = getattr(branch, "active_runtime_id", None)
    runtime_status = getattr(branch, "runtime_status", None) or "stopped"
    return {
        "id": branch.id,
        "server_id": branch.server_id,
        "name": branch.name,
        "head_commit_id": branch.head_commit_id,
        "created_at": created_at.isoformat()
        if hasattr(created_at, "isoformat")
        else str(created_at),
        "status": str(status),
        "is_protected": bool(branch.is_protected),
        "protection_policy": policy,
        "worktree_path": None,
        "worktree_locked": False,
        "runtime_status": runtime_status,
        "container_provisioned": bool(active_runtime_id),
        "port_set": getattr(branch, "port_set", None),
        "active_runtime_id": active_runtime_id,
        "active_commit_sha": getattr(branch, "active_commit_sha", None),
        "active_data_template_id": getattr(branch, "active_data_template_id", None),
        "pending_merge_on_restart": bool(getattr(branch, "pending_merge_on_restart", False)),
        "pending_merge_status": getattr(branch, "pending_merge_status", None),
        "pending_merge_error": getattr(branch, "pending_merge_error", None),
        "minecraft_version": None,
        "server_type": None,
        "loader_version": None,
        "unmerged_commits_count": 0,
    }


def _read_branch_lockfile_meta(runner: Any, info: Any) -> tuple[str | None, str | None, str | None]:
    """Read (mc, loader_id, loader_version) from branch worktree or Git ref lockfile."""
    from app.modules.versioning.domain.lockfile import parse_lockfile
    from app.modules.versioning.infrastructure.git_repository import LOCKFILE_RELPATH

    raw_bytes: bytes | None = None
    wt = getattr(info, "worktree_path", None)
    if wt is not None and wt.is_dir() and not wt.is_symlink():
        lf_path = wt / LOCKFILE_RELPATH
        if lf_path.is_file() and not lf_path.is_symlink():
            with contextlib.suppress(OSError):
                raw_bytes = lf_path.read_bytes()

    if raw_bytes is None and runner is not None:
        with contextlib.suppress(Exception):
            res = runner.run("show", f"refs/heads/{info.name}:{LOCKFILE_RELPATH}", check=False)
            if res.returncode == 0 and res.stdout:
                raw_bytes = (
                    res.stdout.encode("utf-8")
                    if isinstance(res.stdout, str)
                    else res.stdout
                )

    if raw_bytes is None:
        return None, None, None
    with contextlib.suppress(Exception):
        lf = parse_lockfile(raw_bytes)
        return lf.mc, lf.loader.id, lf.loader.version
    return None, None, None


def _count_unmerged_commits(runner: Any, branch_name: str) -> int:
    """Count commits on ``branch_name`` not reachable from ``main``."""
    if runner is None or branch_name == "main":
        return 0
    with contextlib.suppress(Exception):
        res = runner.run(
            "rev-list",
            "--count",
            f"refs/heads/main..refs/heads/{branch_name}",
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            parsed = int(res.stdout.strip())
            return max(0, parsed)
    return 0


def _with_git_metadata(server: Any, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Overlay Git refs/worktrees and keep create/delete/list 1:1 with Git."""
    from app.modules.versioning.application.git_branch_adapter import git_branch_context

    context = git_branch_context(server)
    if context is None:
        return rows

    git_branches = context.service.list_branches(str(server.id), context.server_root)
    git_by_name = {info.name: info for info in git_branches}
    runner: Any = None
    with contextlib.suppress(Exception):
        runner = context.service.open_runner(str(server.id), context.server_root)

    live_main_lf: Any = None
    with contextlib.suppress(Exception):
        from app.core.config import AppSettings
        from app.core.host_state import (
            ensure_host_state_layout,
        )
        from app.modules.versioning.application.lockfile_service import LockfileService

        live_main_lf = LockfileService(ensure_host_state_layout(AppSettings())).read(
            str(server.id)
        )

    meta_by_name: dict[str, tuple[str | None, str | None, str | None, int]] = {}
    for info in git_branches:
        mc_ver, loader_id, loader_ver = _read_branch_lockfile_meta(runner, info)
        if info.name == "main" and live_main_lf is not None:
            mc_ver = live_main_lf.mc or mc_ver
            if getattr(live_main_lf, "loader", None) is not None:
                loader_id = live_main_lf.loader.id or loader_id
                loader_ver = live_main_lf.loader.version or loader_ver
        unmerged = _count_unmerged_commits(runner, info.name)
        meta_by_name[info.name] = (mc_ver, loader_id, loader_ver, unmerged)

    merged: list[dict[str, Any]] = []
    seen: set[str] = set()

    for row in rows:
        info = git_by_name.get(row["name"])
        if info is None:
            # Git is authoritative for ref existence.
            continue
        mc_ver, loader_id, loader_ver, unmerged = meta_by_name.get(
            info.name, (None, None, None, 0)
        )
        row["head_commit_id"] = info.sha
        row["worktree_path"] = str(info.worktree_path) if info.worktree_path else None
        row["worktree_locked"] = info.worktree_locked
        row["minecraft_version"] = mc_ver
        row["server_type"] = loader_id
        row["loader_version"] = loader_ver
        row["unmerged_commits_count"] = unmerged
        if info.worktree_path is not None and row["status"] != "archived":
            row["status"] = "active"
        merged.append(row)
        seen.add(row["name"])

    for info in git_branches:
        if info.name in seen:
            continue
        mc_ver, loader_id, loader_ver, unmerged = meta_by_name.get(
            info.name, (None, None, None, 0)
        )
        merged.append(
            {
                "id": str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        f"onx-branch:{server.id}:{info.name}",
                    )
                ),
                "server_id": str(server.id),
                "name": info.name,
                "head_commit_id": info.sha,
                "created_at": "",
                "status": "active" if info.worktree_path is not None else "created",
                "is_protected": False,
                "protection_policy": None,
                "worktree_path": str(info.worktree_path) if info.worktree_path else None,
                "worktree_locked": info.worktree_locked,
                "minecraft_version": mc_ver,
                "server_type": loader_id,
                "loader_version": loader_ver,
                "unmerged_commits_count": unmerged,
            }
        )

    for row in merged:
        info = git_by_name[row["name"]]
        wt = info.worktree_path
        if (
            runner is None or row["is_protected"] or row["status"] == "archived"
            or (info.name == "main" and info.name not in seen)
            or wt is None or wt.is_symlink() or not wt.is_dir()
            or wt != context.server_root / ".onx" / "worktrees" / info.name
            or wt.resolve() != wt
        ):
            continue
        count = len(commit_candidates(runner, wt))
        row["uncommitted_changes_count"] = count
        row["has_uncommitted_changes"] = count > 0

    merged.sort(key=lambda item: item["name"])
    return merged


class GetServerBranchesHandler(QueryHandler[GetServerBranchesQuery]):
    def __init__(self, versioning_repo: VersioningRepository | None = None) -> None:
        self._versioning_repo = versioning_repo

    async def handle(self, query: GetServerBranchesQuery) -> list[dict[str, Any]]:
        from app.core.persistence.db import database
        from app.modules.server.domain.value_objects import ServerMode
        from app.modules.server.infrastructure.repository import SQLServerRepository
        from app.modules.shared.value_objects import ServerId
        from app.modules.versioning.infrastructure.repository import SQLVersioningRepository

        if self._versioning_repo is not None:
            branches = await self._versioning_repo.list_branches(server_id=query.server_id)
            return [_branch_row(branch) for branch in branches]

        async with database.session_factory() as session:
            server = await SQLServerRepository(session).get(ServerId(query.server_id))
            repo = SQLVersioningRepository(session)
            branches = await repo.list_branches(server_id=query.server_id)
            rows = [_branch_row(branch) for branch in branches]
            if server is not None and server.mode == ServerMode.ADVANCED:
                rows = await asyncio.to_thread(_with_git_metadata, server, rows)
        return rows
