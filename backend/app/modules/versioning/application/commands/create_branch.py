from __future__ import annotations

import asyncio
import re
import uuid
from contextlib import suppress

from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.event_bus import DomainEvent, EventBus
from app.core.exceptions import (
    BranchProtectedError,
    BranchRuntimeActiveError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from app.modules.server.domain.repository import ServerRepository
from app.modules.versioning.application.git_branch_adapter import git_branch_context
from app.modules.versioning.domain.entities import ServerBranch
from app.modules.versioning.domain.events import BranchCreatedEvent
from app.modules.versioning.domain.repository import VersioningRepository

MAX_DB_BRANCH_NAME_LENGTH = 64
_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


class CreateBranchCommand(Command):
    server_id: str
    name: str
    head_commit_id: str | None = None
    from_commit: str | None = None
    move_dirty_from: str | None = None


class CreateBranchHandler(CommandHandler[CreateBranchCommand]):
    def __init__(
        self,
        server_repo: ServerRepository | None = None,
        versioning_repo: VersioningRepository | None = None,
        event_bus: EventBus | None = None,
    ) -> None:
        self._server_repo = server_repo
        self._versioning_repo = versioning_repo
        self._event_bus = event_bus

    async def handle(self, command: CreateBranchCommand) -> CommandResult:
        from app.core.persistence.db import database
        from app.modules.server.infrastructure.repository import SQLServerRepository
        from app.modules.versioning.application.mode_guard import ensure_versioning_allowed
        from app.modules.versioning.infrastructure.repository import SQLVersioningRepository

        events: list[DomainEvent] = []

        if self._server_repo is not None:
            await ensure_versioning_allowed(command.server_id, server_repo=self._server_repo)

        if self._server_repo is not None and self._versioning_repo is not None:
            res = await self._execute(command, self._server_repo, self._versioning_repo, events)
        else:
            max_retries = 3
            for attempt in range(max_retries):
                try:
                    async with database.session_factory() as session:
                        await ensure_versioning_allowed(command.server_id, session=session)
                        server_repo = self._server_repo or SQLServerRepository(session)
                        versioning_repo = self._versioning_repo or SQLVersioningRepository(session)
                        events.clear()
                        res = await self._execute(command, server_repo, versioning_repo, events)
                        await session.commit()
                    break
                except Exception as exc:
                    is_lock = "locked" in str(exc).lower() or "busy" in str(exc).lower()
                    if is_lock and attempt < max_retries - 1:
                        await asyncio.sleep(0.05 * (2**attempt))
                        continue
                    raise

        if self._event_bus is not None and res.success:
            for ev in events:
                await self._event_bus.publish(ev)

        return res

    @staticmethod
    def _transfer_main_dirty(git_context: object, server_id: str, main_wt: object, new_wt: object) -> list[str]:  # noqa: E501
        """Copy uncommitted Class-A/B changes from main worktree to a new branch worktree.

        The caller holds the repo lease. ``main`` is reset to clean HEAD and
        transferred untracked files are removed from it afterwards.
        """
        import contextlib
        import shutil
        from pathlib import Path

        from app.core.allowlist import classify, validate_canonical_relpath

        main_path = Path(main_wt)  # type: ignore[arg-type]
        new_path = Path(new_wt)  # type: ignore[arg-type]
        runner = git_context.service.open_runner(server_id, git_context.server_root)  # type: ignore[attr-defined]
        result = runner.run(
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--no-renames",
            cwd=main_path,
            check=False,
        )
        if result.returncode != 0:
            return []

        moved: list[str] = []
        untracked_moved: list[str] = []
        for entry in result.stdout.split("\x00"):
            if not entry or len(entry) < 4:
                continue
            xy = entry[:2]
            relpath = entry[3:]
            cls = classify(relpath)
            if cls in ("C", "E", "QUARANTINE", "REJECT-PATH"):
                continue
            try:
                canonical = validate_canonical_relpath(relpath)
            except ValueError:
                continue
            src = main_path / canonical
            dst = new_path / canonical
            if xy == "??":
                if src.is_symlink() or not src.is_file():
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)
                moved.append(canonical)
                untracked_moved.append(canonical)
            elif "D" in xy:
                with contextlib.suppress(OSError):
                    dst.unlink(missing_ok=True)
                moved.append(canonical)
            else:
                if src.is_symlink() or not src.is_file():
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)
                moved.append(canonical)

        runner.run("reset", "--hard", "HEAD", cwd=main_path, check=False)
        for relpath in untracked_moved:
            target = main_path / relpath
            with contextlib.suppress(OSError):
                target.unlink(missing_ok=True)
            parent = target.parent
            while parent != main_path:
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
        return moved

    async def _execute(
        self,
        command: CreateBranchCommand,
        server_repo: ServerRepository,
        versioning_repo: VersioningRepository,
        events: list[DomainEvent] | None = None,
    ) -> CommandResult:
        from app.modules.shared.value_objects import ServerId

        # Verify server exists
        try:
            server = await server_repo.get(ServerId(command.server_id))
        except Exception as exc:
            raise NotFoundError(f"Server '{command.server_id}' not found") from exc

        if len(command.name) > MAX_DB_BRANCH_NAME_LENGTH:
            raise ValidationError(
                f"Branch name must be at most {MAX_DB_BRANCH_NAME_LENGTH} characters",
                field="name",
            )

        # Check existing branch with same name
        existing = await versioning_repo.get_branch_by_name(command.server_id, command.name)
        if existing:
            raise ConflictError(
                f"Branch '{command.name}' already exists on server '{command.server_id}'"
            )

        if command.head_commit_id:
            head_commit = await versioning_repo.get_commit(command.head_commit_id)
            if head_commit is None or head_commit.server_id != command.server_id:
                raise NotFoundError(
                    f"Head commit '{command.head_commit_id}' not found on "
                    f"server '{command.server_id}'"
                )

        from app.modules.versioning.domain.value_objects import BranchStatus

        from_commit = command.from_commit.strip() if command.from_commit else None
        if from_commit is not None and not _COMMIT_SHA_RE.fullmatch(from_commit):
            raise ValidationError(
                "from_commit must be a 7-40 character hexadecimal commit SHA",
                field="from_commit",
            )

        move_from = command.move_dirty_from.strip() if command.move_dirty_from else None
        if move_from is not None and move_from != "main":
            raise ValidationError(
                "move_dirty_from must be 'main'",
                field="move_dirty_from",
            )
        if move_from == "main" and (command.head_commit_id or from_commit is not None):
            raise ValidationError(
                "move_dirty_from cannot be combined with head_commit_id or from_commit",
                field="move_dirty_from",
            )

        git_context = git_branch_context(server)
        resolved_head_sha: str | None = None
        moved_dirty_paths: list[str] = []
        if git_context is not None:
            if command.head_commit_id:
                raise ValidationError(
                    "head_commit_id is not supported for Git-backed branches; "
                    "use from_commit to start from a specific commit SHA",
                    field="head_commit_id",
                )
            if move_from == "main":
                main_db = await versioning_repo.get_branch_by_name(command.server_id, "main")
                if main_db is None or main_db.is_protected:
                    raise BranchProtectedError(
                        "Branch 'main' must be unprotected before its uncommitted "
                        "changes can be moved to a new branch"
                    )
                main_info = git_context.service.get_branch(
                    command.server_id, git_context.server_root, "main"
                )
                if main_info is None or main_info.worktree_path is None:
                    raise NotFoundError("Branch 'main' worktree not found")
                if main_info.worktree_locked:
                    raise BranchRuntimeActiveError(
                        "Cannot move uncommitted changes while the 'main' worktree "
                        "runtime is active. Stop the server first."
                    )
                from app.modules.versioning.application.repo_lease import RepoLeaseManager

                async with RepoLeaseManager(
                    locks_dir=git_context.layout.locks
                ).acquire(command.server_id, holder="branch-move-dirty"):
                    branch_info = git_context.service.create_branch(
                        command.server_id,
                        git_context.server_root,
                        command.name,
                        from_commit=None,
                    )
                    if branch_info.worktree_path is not None:
                        moved_dirty_paths = await asyncio.to_thread(
                            self._transfer_main_dirty,
                            git_context,
                            command.server_id,
                            main_info.worktree_path,
                            branch_info.worktree_path,
                        )
            else:
                branch_info = git_context.service.create_branch(
                    command.server_id,
                    git_context.server_root,
                    command.name,
                    from_commit=from_commit,
                )
            resolved_head_sha = branch_info.sha
            branch = ServerBranch(
                id=str(uuid.uuid4()),
                server_id=command.server_id,
                name=command.name,
                head_commit_id=None,
                status=BranchStatus.ACTIVE,
            )
            try:
                await versioning_repo.save_branch(branch)
            except Exception:
                with suppress(Exception):
                    git_context.service.delete_branch(
                        command.server_id,
                        git_context.server_root,
                        command.name,
                        force=True,
                    )
                raise
        else:
            if move_from == "main":
                raise ValidationError(
                    "move_dirty_from requires a Git-backed repository",
                    field="move_dirty_from",
                )
            effective_head = command.head_commit_id
            if from_commit is not None:
                found_commit = await versioning_repo.get_commit(from_commit)
                if found_commit is None or found_commit.server_id != command.server_id:
                    raise NotFoundError(
                        f"Commit '{from_commit}' not found on server '{command.server_id}'"
                    )
                effective_head = found_commit.id
            branch = ServerBranch(
                id=str(uuid.uuid4()),
                server_id=command.server_id,
                name=command.name,
                head_commit_id=effective_head,
                status=BranchStatus.ACTIVE if effective_head else BranchStatus.CREATED,
            )
            await versioning_repo.save_branch(branch)

        event = BranchCreatedEvent(
            server_id=command.server_id,
            branch_name=branch.name,
            branch_id=branch.id,
        )
        if events is not None:
            events.append(event)
        elif self._event_bus is not None:
            await self._event_bus.publish(event)

        details: dict[str, object] = {
            "branch_id": branch.id,
            "name": branch.name,
            "server_id": command.server_id,
        }
        if resolved_head_sha is not None:
            details["head_commit_sha"] = resolved_head_sha
        if moved_dirty_paths:
            details["moved_dirty_paths"] = moved_dirty_paths
        return CommandResult(
            success=True,
            entity_id=branch.id,
            details=details,
        )
