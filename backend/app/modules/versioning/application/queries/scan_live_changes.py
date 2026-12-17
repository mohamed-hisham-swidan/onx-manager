from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from app.core.allowlist import validate_canonical_relpath
from app.core.exceptions import GitRepositoryStateError, NotFoundError, ValidationError
from app.core.query_bus import Query, QueryHandler
from app.modules.server.domain.repository import ServerRepository
from app.modules.versioning.application.queries.worktree_diff import scan_worktree
from app.modules.versioning.domain.diff import diff_trees
from app.modules.versioning.domain.entities import ServerCommit
from app.modules.versioning.domain.repository import VersioningRepository
from app.modules.versioning.domain.value_objects import Tree
from app.modules.versioning.infrastructure.manifest_builder import ManifestBuilder


class ScanLiveChangesQuery(Query):
    server_id: str
    source: str  # commit_id or branch_name
    include_diff: bool = False
    path: str | None = None


def extract_classified_changes(source_tree: Tree, live_tree: Tree) -> list[dict[str, Any]]:
    """Diff two Trees and extract classified changes."""
    tree_diff = diff_trees(source_tree, live_tree)
    changes: list[dict[str, Any]] = []

    for path in sorted(tree_diff.configs.added.keys()):
        changes.append({"path": path, "change": "added", "classification": "tracked"})
    for path in sorted(tree_diff.configs.modified.keys()):
        changes.append({"path": path, "change": "modified", "classification": "tracked"})
    for path in sorted(tree_diff.configs.removed.keys()):
        changes.append({"path": path, "change": "removed", "classification": "tracked"})

    for mod in tree_diff.mods.added:
        fn = mod.get("filename", "")
        if fn:
            changes.append({"path": fn, "change": "added", "classification": "tracked"})
    for mod in tree_diff.mods.modified:
        fn = mod.get("filename", "")
        if fn:
            changes.append({"path": fn, "change": "modified", "classification": "tracked"})
    for mod in tree_diff.mods.removed:
        fn = mod.get("filename", "")
        if fn:
            changes.append({"path": fn, "change": "removed", "classification": "tracked"})

    changes.sort(key=lambda c: c["path"])
    return changes


class ScanLiveChangesHandler(QueryHandler[ScanLiveChangesQuery]):
    def __init__(
        self,
        server_repo: ServerRepository | None = None,
        versioning_repo: VersioningRepository | None = None,
    ) -> None:
        self._server_repo = server_repo
        self._versioning_repo = versioning_repo

    async def handle(self, query: ScanLiveChangesQuery) -> dict[str, Any]:
        from app.core.persistence.db import database
        from app.modules.server.infrastructure.repository import SQLServerRepository
        from app.modules.versioning.infrastructure.repository import SQLVersioningRepository

        if self._server_repo is not None and self._versioning_repo is not None:
            return await self._execute(query, self._server_repo, self._versioning_repo)

        async with database.session_factory() as session:
            server_repo = SQLServerRepository(session)
            versioning_repo = SQLVersioningRepository(session)
            return await self._execute(query, server_repo, versioning_repo)

    async def _execute(
        self,
        query: ScanLiveChangesQuery,
        server_repo: ServerRepository,
        versioning_repo: VersioningRepository,
    ) -> dict[str, Any]:
        from app.modules.shared.value_objects import ServerId

        try:
            server = await server_repo.get(ServerId(query.server_id))
        except Exception as exc:
            raise NotFoundError(f"Server '{query.server_id}' not found") from exc

        source = (query.source or "").strip()
        if query.path is not None:
            try:
                validate_canonical_relpath(query.path)
            except ValueError as exc:
                raise ValidationError("Invalid worktree path", field="path") from exc

        from app.modules.versioning.application.git_branch_adapter import git_branch_context

        git_context = await asyncio.to_thread(git_branch_context, server)
        if git_context is not None:
            return await self._execute_native_git(
                query, server, source, git_context, versioning_repo
            )

        # Legacy non-Git path: resolve source commit from SQLite
        commit: ServerCommit | None = await versioning_repo.get_commit(source)
        if commit is None or commit.server_id != query.server_id:
            branch = await versioning_repo.get_branch_by_name(query.server_id, source)
            if branch is not None and branch.head_commit_id:
                commit = await versioning_repo.get_commit(branch.head_commit_id)

        # Fallback to main branch if source was pseudo-source 'server' or empty
        if commit is None and source in ("server", ""):
            branch = await versioning_repo.get_branch_by_name(query.server_id, "main")
            if branch is not None and branch.head_commit_id:
                commit = await versioning_repo.get_commit(branch.head_commit_id)

        if commit is None:
            if source in ("server", "main", ""):
                return {"changes": [], "auto_commit": None}
            raise NotFoundError(
                f"Source '{query.source}' (commit or branch) not found on server "
                f"'{query.server_id}'"
            )

        server_dir = (
            server.deployment.server_directory()
            if server.deployment
            else getattr(server, "root_path", "")
        )
        if not server_dir or not Path(server_dir).is_dir():
            return {"changes": [], "auto_commit": None}

        live_manifest = ManifestBuilder.build_manifest(
            server_dir=server_dir,
            server_type=getattr(server, "server_type", "") or "",
            minecraft_version=getattr(server, "minecraft_version", "") or "",
        )
        live_tree = Tree.from_manifest(live_manifest)

        changes = extract_classified_changes(commit.tree, live_tree)
        return {"changes": changes, "auto_commit": None}

    async def _execute_native_git(
        self,
        query: ScanLiveChangesQuery,
        server: Any,
        source: str,
        git_context: Any,
        versioning_repo: VersioningRepository,
    ) -> dict[str, Any]:
        # On native-Git servers, live disk is governed by Deploy/Refresh &
        # Class-C exclusions. A protected 'main' is never scanned; an
        # unprotected 'main' worktree is scanned like any working branch.
        if source in ("", "server"):
            return {"changes": [], "auto_commit": None}
        if source == "main":
            import inspect

            _branch_result = versioning_repo.get_branch_by_name(query.server_id, "main")
            main_branch = (
                await _branch_result if inspect.isawaitable(_branch_result) else _branch_result
            )
            if main_branch is None or getattr(main_branch, "is_protected", True):
                return {"changes": [], "auto_commit": None}

        try:
            info = await asyncio.to_thread(
                git_context.service.get_branch, str(server.id), git_context.server_root, source
            )
        except ValidationError:
            info = None
        except GitRepositoryStateError:
            # A registered Git worktree may have disappeared since the last listing.
            expected = git_context.server_root / ".onx" / "worktrees" / source
            if not expected.is_symlink() and not expected.exists():
                return {"changes": [], "auto_commit": None}
            raise
        runner = await asyncio.to_thread(
            git_context.service.open_runner, str(server.id), git_context.server_root
        )
        if info is None:
            rev = await asyncio.to_thread(
                runner.run, "rev-parse", "--verify", "--quiet", "--end-of-options",
                f"{source}^{{commit}}", check=False,
            )
            if rev.returncode == 0:
                return {"changes": [], "auto_commit": None}
            db_branch = await versioning_repo.get_branch_by_name(query.server_id, source)
            db_commit = await versioning_repo.get_commit(source)
            if db_branch is not None or (
                db_commit is not None and db_commit.server_id == query.server_id
            ):
                return {"changes": [], "auto_commit": None}
            raise NotFoundError(
                f"Source '{query.source}' (commit or branch) not found on server "
                f"'{query.server_id}'"
            )

        if info.worktree_path is None:
            return {"changes": [], "auto_commit": None}
        return await asyncio.to_thread(
            scan_worktree, runner, info.worktree_path, info.sha, source,
            include_diff=query.include_diff, path=query.path,
        )
