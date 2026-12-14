"""Resolve the Files API root for an Advanced branch worktree.

The Files API is branch-aware only for servers with a native Git repository.
Simple servers and legacy DB-only Advanced servers keep the live deployment
root; repositories without a checked-out worktree are rejected instead of
silently falling back to the live root.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

from app.core.exceptions import ConflictError, NotFoundError
from app.core.query_bus import Query, QueryHandler
from app.modules.versioning.infrastructure.git_repository import MAIN_BRANCH


@dataclass(frozen=True)
class BranchFilesRoot:
    """Filesystem scope and write policy for one branch."""

    branch: str
    root_path: Path
    read_only: bool
    git_scoped: bool = True


class GetBranchFilesRootQuery(Query):
    server_id: str
    branch: str | None = None
    include_live: bool = False


class GetBranchFilesRootHandler(QueryHandler[GetBranchFilesRootQuery]):
    async def handle(self, query: GetBranchFilesRootQuery) -> BranchFilesRoot | None:
        from app.core.persistence.db import database
        from app.modules.server.domain.value_objects import ServerMode
        from app.modules.server.infrastructure.repository import SQLServerRepository
        from app.modules.shared.value_objects import ServerId
        from app.modules.versioning.application.git_branch_adapter import git_branch_context

        async with database.session_factory() as session:
            server = await SQLServerRepository(session).get(ServerId(query.server_id))
            main_protected = True
            if server.mode == ServerMode.ADVANCED:
                from sqlalchemy import select

                from app.modules.versioning.infrastructure.models import ServerBranchModel

                _res = await session.execute(
                    select(ServerBranchModel).where(
                        ServerBranchModel.server_id == query.server_id,
                        ServerBranchModel.name == MAIN_BRANCH,
                    )
                )
                _main_row = _res.scalars().first()
                if _main_row is not None:
                    _policy = getattr(_main_row, "protection_policy", None)
                    _allow_direct = (
                        bool(_policy.get("allow_direct_commit", False))
                        if isinstance(_policy, dict)
                        else False
                    )
                    main_protected = bool(getattr(_main_row, "is_protected", False)) and (
                        not _allow_direct
                    )

        context = git_branch_context(server) if server.mode == ServerMode.ADVANCED else None
        if context is None:
            if query.branch and server.mode == ServerMode.ADVANCED:
                raise ConflictError("Branch-scoped Files require a native Git repository")
            if not query.include_live or not server.deployment or not server.deployment.root_path:
                return None
            return BranchFilesRoot(
                branch=MAIN_BRANCH, root_path=Path(server.deployment.root_path),
                read_only=False, git_scoped=False,
            )

        name = query.branch or MAIN_BRANCH
        branch = await asyncio.to_thread(
            context.service.get_branch, str(server.id), context.server_root, name
        )
        if branch is None:
            raise NotFoundError(f"Branch '{name}' not found")
        if branch.worktree_path is None:
            raise ConflictError(
                f"Branch '{name}' has no active worktree; restore or recreate it first"
            )

        return BranchFilesRoot(
            branch=branch.name,
            root_path=branch.worktree_path,
            read_only=branch.name == MAIN_BRANCH and main_protected,
        )


__all__ = ["BranchFilesRoot", "GetBranchFilesRootHandler", "GetBranchFilesRootQuery"]
