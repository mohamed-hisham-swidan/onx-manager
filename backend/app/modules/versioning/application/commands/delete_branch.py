from __future__ import annotations

import asyncio
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.event_bus import DomainEvent, EventBus
from app.core.exceptions import BranchProtectedError, BranchRuntimeActiveError, NotFoundError
from app.modules.server.domain.repository import ServerRepository
from app.modules.versioning.application.git_branch_adapter import git_branch_context
from app.modules.versioning.application.repo_lease import RepoLeaseManager
from app.modules.versioning.domain.repository import VersioningRepository
from app.modules.versioning.infrastructure.git_repository import MAIN_BRANCH


class DeleteBranchCommand(Command):
    server_id: str
    name: str
    force: bool = False


class DeleteBranchHandler(CommandHandler[DeleteBranchCommand]):
    def __init__(
        self,
        server_repo: ServerRepository | None = None,
        versioning_repo: VersioningRepository | None = None,
        event_bus: EventBus | None = None,
    ) -> None:
        self._server_repo = server_repo
        self._versioning_repo = versioning_repo
        self._event_bus = event_bus

    async def handle(self, command: DeleteBranchCommand) -> CommandResult:
        from app.core.persistence.db import database
        from app.modules.server.infrastructure.repository import SQLServerRepository
        from app.modules.versioning.application.mode_guard import ensure_versioning_allowed
        from app.modules.versioning.infrastructure.repository import SQLVersioningRepository

        events: list[DomainEvent] = []

        if self._server_repo is not None:
            await ensure_versioning_allowed(command.server_id, server_repo=self._server_repo)

        if self._server_repo is not None and self._versioning_repo is not None:
            async with RepoLeaseManager().acquire(command.server_id, holder="delete-branch"):
                res = await self._execute(command, self._server_repo, self._versioning_repo, events)
        else:
            max_retries = 3
            for attempt in range(max_retries):
                try:
                    async with (
                        RepoLeaseManager().acquire(command.server_id, holder="delete-branch"),
                        database.session_factory() as session,
                    ):
                        await ensure_versioning_allowed(command.server_id, session=session)
                        server_repo = self._server_repo or SQLServerRepository(session)
                        versioning_repo = self._versioning_repo or SQLVersioningRepository(session)
                        events.clear()
                        res = await self._execute(
                            command, server_repo, versioning_repo, events, read_session=session
                        )
                        await session.commit()
                    break
                except Exception as exc:
                    is_lock = "locked" in str(exc).lower() or "busy" in str(exc).lower()
                    if is_lock and attempt < max_retries - 1:
                        await asyncio.sleep(0.05 * (2**attempt))
                        continue
                    raise
            else:
                raise RuntimeError("Branch deletion retry loop exhausted without a result")

        if self._event_bus is not None and res.success:
            for ev in events:
                await self._event_bus.publish(ev)

        return res

    async def _execute(
        self,
        command: DeleteBranchCommand,
        server_repo: ServerRepository,
        versioning_repo: VersioningRepository,
        _events: list[DomainEvent] | None = None,
        *,
        read_session: AsyncSession | None = None,
    ) -> CommandResult:
        from app.modules.shared.value_objects import ServerId

        try:
            server = await server_repo.get(ServerId(command.server_id))
        except Exception as exc:
            raise NotFoundError(f"Server '{command.server_id}' not found") from exc

        if command.name == MAIN_BRANCH:
            raise BranchProtectedError("Branch 'main' is protected and cannot be deleted")

        branch = await versioning_repo.get_branch_by_name(command.server_id, command.name)
        git_context = git_branch_context(server)

        if branch is not None:
            if branch.name == MAIN_BRANCH:
                raise BranchProtectedError("Branch 'main' is protected and cannot be deleted")

            if branch.is_protected and not branch.can_archive():
                raise BranchProtectedError(
                    f"Cannot delete protected branch '{branch.name}'. "
                    "Unprotect the branch before deleting."
                )

            if branch.runtime_status in ("starting", "running"):
                raise BranchRuntimeActiveError(
                    f"Cannot delete branch '{branch.name}' while a runtime is active "
                    f"(status={branch.runtime_status}); stop the branch runtime first.",
                    details={
                        "branch": branch.name,
                        "runtime_status": branch.runtime_status,
                        "active_runtime_id": branch.active_runtime_id,
                    },
                )

        active_rt = await versioning_repo.get_active_runtime_for_branch(
            command.server_id, command.name
        )
        if active_rt is not None:
            raise BranchRuntimeActiveError(
                f"Cannot delete branch '{command.name}' while a runtime is active.",
                details={
                    "branch": command.name,
                    "active_runtime_id": active_rt.id,
                    "runtime_status": active_rt.status.value
                    if hasattr(active_rt.status, "value")
                    else str(active_rt.status),
                },
            )
        git_info = None
        if git_context is not None:
            # End only the read transaction owned by this handler.
            if read_session is not None:
                await read_session.rollback()
            branches = await asyncio.to_thread(
                git_context.service.list_branches, command.server_id, git_context.server_root
            )
            git_info = next((info for info in branches if info.name == command.name), None)

        if branch is None and git_info is None:
            raise NotFoundError(
                f"Branch '{command.name}' not found on server '{command.server_id}'"
            )
        if (
            git_info is not None
            and git_info.worktree_locked
            and (git_info.worktree_lock_reason or "").startswith("runtime:")
        ):
            raise BranchRuntimeActiveError(
                f"Cannot delete branch '{command.name}' while a runtime is active.",
                details={
                    "branch": command.name,
                    "worktree_lock_reason": git_info.worktree_lock_reason,
                },
            )

        # Detach this branch's remote exposure routes before any rows are
        # removed, whether or not a branch runtime is currently active.
        # An unconfirmed remote removal aborts the delete (retryable) so
        # the exposure row is never discarded with a live tunnel behind it.
        from app.modules.exposure.application.commands import teardown_branch_exposure

        await teardown_branch_exposure(command.server_id, command.name)

        if branch is not None and branch.active_runtime_id:
            from app.modules.versioning.infrastructure.branch_runtime_service import (
                close_cached_branch_rcon_clients,
            )

            await close_cached_branch_rcon_clients(runtime_id=branch.active_runtime_id)

        if (
            branch is not None
            and branch.active_runtime_id
            and server.deployment
            and server.deployment.root_path
        ):
            import contextlib as _cl

            from app.core.host_state import resolve_host_state_layout
            from app.core.persistence.db import database as _db
            from app.modules.versioning.infrastructure.branch_runtime_service import (
                BranchRuntimeService,
            )

            with _cl.suppress(Exception):
                svc = BranchRuntimeService(
                    resolve_host_state_layout(),
                    session_factory=_db.session_factory,
                    engine=_db._engine,
                )
                await svc.destroy_branch_runtime(
                    command.server_id,
                    server.deployment.root_path,
                    branch.name,
                    runtime_id=branch.active_runtime_id,
                    keep_port_assignment=False,
                )

        if git_context is not None and git_info is not None:
            should_force = (
                command.force
                or branch is None
                or command.name.startswith("modpack-install-")
            )
            await asyncio.to_thread(
                git_context.service.delete_branch,
                command.server_id,
                git_context.server_root,
                command.name,
                force=should_force,
                force_worktree=True,
            )

        branch_id = (
            branch.id
            if branch is not None
            else str(
                uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"onx-branch:{command.server_id}:{command.name}",
                )
            )
        )
        # Remove the branch-scoped exposure row (routes already detached
        # above) before the branch row itself is deleted.
        from app.core.persistence.unit_of_work import UnitOfWork as _ExposureUnitOfWork
        from app.modules.exposure.infrastructure.repository import (
            SQLServerExposureRepository as _ExposureRepository,
        )

        async with _ExposureUnitOfWork() as _exp_uow:
            _branch_exposure = await _ExposureRepository(_exp_uow.session).get(
                command.server_id, branch_name=command.name
            )
            if _branch_exposure is not None:
                _branch_exposure.mark_deleted()
                await _ExposureRepository(_exp_uow.session).delete(_branch_exposure)
                for _event in _branch_exposure.collect_events():
                    _exp_uow.add_event(_event)
                await _exp_uow.commit()

        if branch is not None:
            deleted = await versioning_repo.delete_branch(branch.id)
            if not deleted and git_info is None:
                raise NotFoundError(
                    f"Branch '{command.name}' not found on server '{command.server_id}'"
                )

        if _events is not None:
            from app.modules.versioning.domain.events import BranchDeletedEvent

            _events.append(
                BranchDeletedEvent(
                    server_id=command.server_id,
                    branch_name=command.name,
                    branch_id=branch_id,
                )
            )

        return CommandResult(
            success=True,
            entity_id=branch_id,
            details={
                "branch_id": branch_id,
                "name": command.name,
                "server_id": command.server_id,
                "status": "deleted",
            },
        )
