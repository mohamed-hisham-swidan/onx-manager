from __future__ import annotations

import asyncio
from typing import Any

from app.core.query_bus import Query, QueryHandler
from app.modules.versioning.domain.repository import VersioningRepository


class GetCommitHistoryQuery(Query):
    server_id: str
    branch_id: str | None = None
    branch_name: str | None = None
    limit: int = 50


class GetCommitHistoryHandler(QueryHandler[GetCommitHistoryQuery]):
    def __init__(
        self,
        versioning_repo: VersioningRepository | None = None,
        server_repo=None,
    ) -> None:
        self._versioning_repo = versioning_repo
        self._server_repo = server_repo

    async def handle(self, query: GetCommitHistoryQuery) -> list[dict[str, Any]]:
        from app.core.persistence.db import database
        from app.modules.server.infrastructure.repository import SQLServerRepository
        from app.modules.versioning.infrastructure.repository import SQLVersioningRepository

        if self._versioning_repo is not None and self._server_repo is not None:
            return await self._execute(query, self._server_repo, self._versioning_repo)

        if self._versioning_repo is not None:
            # no server repo; db-only
            repo = self._versioning_repo
            commits = await repo.list_commits(
                server_id=query.server_id, branch_id=query.branch_id, limit=query.limit
            )
            return self._map_commits(commits)

        async with database.session_factory() as session:
            server_repo = SQLServerRepository(session)
            versioning_repo = SQLVersioningRepository(session)
            return await self._execute(query, server_repo, versioning_repo)

    @staticmethod
    def _fetch_history_records(
        git_context: Any, server_id: str, ref: str | None, limit: int
    ) -> list[dict[str, Any]] | None:
        """Fetch Git log records plus per-commit lockfile identity synchronously."""
        from app.modules.versioning.infrastructure.git_commit_identity import (
            lockfile_identity_from_runner,
        )

        runner = git_context.service.open_runner(server_id, git_context.server_root)
        bounded_limit = max(1, min(int(limit or 50), 200))
        if ref is not None:
            check = runner.run("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
            if check.returncode != 0:
                return None
            log_args: list[str] = [ref, f"-n{bounded_limit}"]
        else:
            log_args = ["--branches", f"-n{bounded_limit}"]
        log_args.append("--format=%H%x1f%P%x1f%an%x1f%aI%x1f%s%x1e")
        result = runner.run("log", *log_args, check=False)
        if result.returncode != 0:
            return None
        records: list[dict[str, Any]] = []
        for chunk in result.stdout.split("\x1e"):
            if not chunk.strip():
                continue
            parts = chunk.strip("\n").split("\x1f")
            if len(parts) < 5:
                continue
            sha = parts[0].strip()
            loader_id, mc_version = lockfile_identity_from_runner(runner, sha)
            records.append(
                {
                    "sha": sha,
                    "parents": [p for p in parts[1].split() if p],
                    "author": parts[2].strip(),
                    "created_at": parts[3].strip(),
                    "subject": parts[4].strip(),
                    "loader_id": loader_id,
                    "minecraft_version": mc_version,
                }
            )
        return records or None

    async def _execute(self, query, server_repo, versioning_repo):
        from app.modules.shared.value_objects import ServerId
        from app.modules.versioning.application.git_branch_adapter import git_branch_context

        try:
            server = await server_repo.get(ServerId(query.server_id))
        except Exception:
            server = None
        git_context = git_branch_context(server) if server is not None else None

        if git_context is not None:
            ref = None
            if query.branch_name:
                ref = f"refs/heads/{query.branch_name}"
            elif query.branch_id:
                if query.branch_id == "git:main":
                    ref = "refs/heads/main"
                else:
                    db_branch = await versioning_repo.get_branch(query.branch_id)
                    if db_branch is not None:
                        ref = f"refs/heads/{db_branch.name}"

            records = await asyncio.to_thread(
                self._fetch_history_records,
                git_context,
                str(server.id),
                ref,
                query.limit,
            )
            if records:
                out = []
                for rec in records:
                    sha = rec["sha"]
                    parents = rec["parents"]
                    db_commit = await versioning_repo.get_commit(sha)
                    if (
                        ref is None
                        and db_commit is not None
                        and db_commit.server_id != query.server_id
                    ):
                        db_commit = None
                    manifest = db_commit.manifest.to_dict() if db_commit else {}
                    loader_id = rec["loader_id"]
                    mc_version = rec["minecraft_version"]
                    if loader_id or mc_version:
                        if loader_id:
                            manifest["server_type"] = loader_id
                        if mc_version:
                            manifest["minecraft_version"] = mc_version
                    else:
                        manifest.pop("server_type", None)
                        manifest.pop("minecraft_version", None)
                    out.append(
                        {
                            "id": sha,
                            "server_id": query.server_id,
                            "branch_id": db_commit.branch_id
                            if db_commit
                            else (query.branch_id if ref is not None else None),
                            "parent_commit_id": parents[0] if parents else None,
                            "parent_commit_ids": parents,
                            "author_id": db_commit.author_id if db_commit else rec["author"],
                            "message": rec["subject"],
                            "manifest": manifest,
                            "world_snapshot_id": db_commit.world_snapshot_id
                            if db_commit
                            else None,
                            "created_at": rec["created_at"],
                            "snapshot_hash": sha,
                            "changes_summary": None,
                            "warnings": [],
                            "noop": False,
                            "source_branch": (
                                db_commit.manifest.source_branch if db_commit else None
                            ),
                            "restored_from_sha": (
                                db_commit.manifest.restored_from_sha if db_commit else None
                            ),
                        }
                    )
                return out

        # fallback db
        commits = await versioning_repo.list_commits(
            server_id=query.server_id, branch_id=query.branch_id, limit=query.limit
        )
        return self._map_commits(commits)

    def _map_commits(self, commits):
        return [
            {
                "id": c.id,
                "server_id": c.server_id,
                "branch_id": c.branch_id,
                "parent_commit_id": c.parent_commit_id,
                "parent_commit_ids": c.parent_commit_ids,
                "author_id": c.author_id,
                "message": c.message,
                "manifest": c.manifest.to_dict(),
                "world_snapshot_id": c.world_snapshot_id,
                "created_at": c.created_at.isoformat()
                if hasattr(c.created_at, "isoformat")
                else str(c.created_at),
                "source_branch": c.manifest.source_branch,
                "restored_from_sha": c.manifest.restored_from_sha,
            }
            for c in commits
        ]
