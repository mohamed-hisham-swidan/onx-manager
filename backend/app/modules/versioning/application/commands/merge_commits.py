from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import uuid
from functools import partial
from pathlib import Path
from typing import Any

from sqlalchemy.exc import OperationalError

from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.event_bus import DomainEvent, EventBus
from app.core.exceptions import (
    BranchProtectedError,
    BranchRuntimeActiveError,
    ConflictError,
    NotFoundError,
    PermissionDenied,
)
from app.modules.activity.domain.entities import ServerActivityLog
from app.modules.activity.domain.repository import ActivityRepository
from app.modules.server.domain.repository import ServerRepository
from app.modules.versioning.application.git_branch_adapter import git_branch_context
from app.modules.versioning.application.refresh_orchestrator import run_thread_shielded
from app.modules.versioning.application.repo_lease import RepoLeaseManager
from app.modules.versioning.domain.dag import check_cycle
from app.modules.versioning.domain.entities import BranchProtectionPolicy, ServerCommit
from app.modules.versioning.domain.events import CommitCreatedEvent, MergeCommitCreatedEvent
from app.modules.versioning.domain.repository import VersioningRepository
from app.modules.versioning.domain.value_objects import (
    BranchStatus,
    CommitManifest,
    normalize_server_type_str,
)
from app.modules.versioning.infrastructure.dynamic_class_c import DynamicClassCService
from app.modules.versioning.infrastructure.git_merge import GitMergeResult, GitMergeService

_logger = logging.getLogger(__name__)
_SERVER_ICON_RELPATH = "server-icon.png"
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_RUNTIME_SETTINGS_RELPATH = "config/onx-runtime.json"


def _merge_target_blocks_direct(branch: Any, target_branch_name: str) -> bool:
    """Whether a merge into the target needs force-bypass permission.

    Merging into ``main`` is the promotion path, so ``main`` never blocks a
    merge; every other protected branch blocks unless its policy allows
    direct commits.
    """
    if branch is None or target_branch_name == "main":
        return False
    if not bool(getattr(branch, "is_protected", False)):
        return False
    can_direct = getattr(branch, "can_commit_directly", None)
    return not bool(can_direct()) if callable(can_direct) else True


def _read_worktree_bytes(worktree: Path, relpath: str, *, max_bytes: int) -> bytes | None:
    """Read one regular file from a worktree without following symlinks."""
    from app.core.allowlist import open_safe_path_fd

    if not worktree.is_dir() or worktree.is_symlink():
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = open_safe_path_fd(str(worktree), relpath, flags=flags)
    except (FileNotFoundError, OSError, ValueError):
        return None
    try:
        chunks: list[bytes] = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(fd, min(65536, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            return None
        return b"".join(chunks)
    finally:
        os.close(fd)


def _merged_lockfile_identity(worktree: Path) -> tuple[str | None, str | None]:
    """Return ``(minecraft_version, loader_id)`` from a worktree lockfile."""
    lockfile_bytes = _read_worktree_bytes(
        worktree, "onx-jars.lock.json", max_bytes=16 * 1024 * 1024
    )
    if not lockfile_bytes:
        return None, None
    try:
        from app.modules.versioning.domain.lockfile import parse_lockfile

        merged = parse_lockfile(lockfile_bytes)
    except Exception:  # noqa: BLE001 - fall back to stored server identity
        return None, None
    mc = (str(merged.mc or "")).strip() or None
    loader = (str(merged.loader.id or "")).strip().lower() or None
    return mc, loader


def _parse_merged_properties(text: str) -> dict[str, str]:
    from app.modules.server.application.read_models import is_secret_property_key

    parsed: dict[str, str] = {}
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.strip()
        if not line or line.startswith(("#", "!")) or "=" not in line:
            continue
        key, _, value = line.partition("=")
        clean_key = key.strip()
        if is_secret_property_key(clean_key):
            continue
        parsed[clean_key] = value.strip()
    return parsed


def _sync_server_icon_to_live(server_root: Path, worktree: Path | None, changed_files) -> None:
    """Mirror the merged main icon into the live directory (or remove it)."""
    from app.modules.versioning.infrastructure.fs_atomic import atomic_write_private
    from app.modules.versioning.infrastructure.git_save_commit import MAX_CLASS_B_FILE_BYTES

    live_icon = server_root / _SERVER_ICON_RELPATH
    icon_bytes: bytes | None = None
    if worktree is not None:
        icon_bytes = _read_worktree_bytes(
            worktree, _SERVER_ICON_RELPATH, max_bytes=MAX_CLASS_B_FILE_BYTES
        )
    if icon_bytes:
        if len(icon_bytes) > MAX_CLASS_B_FILE_BYTES or not icon_bytes.startswith(
            _PNG_SIGNATURE
        ):
            _logger.warning("Skipping invalid merged server icon for %s", server_root)
            return
        if live_icon.is_symlink():
            _logger.warning("Skipping symlinked live server icon for %s", server_root)
            return
        atomic_write_private(live_icon, icon_bytes, mode=0o644)
        return
    if _SERVER_ICON_RELPATH in set(changed_files or ()):
        with contextlib.suppress(OSError):
            live_icon.unlink(missing_ok=True)


class MergeCommitsCommand(Command):
    server_id: str
    target_branch_name: str
    parent_commit_ids: list[str]
    message: str
    author_id: str | None = None
    manifest: dict[str, Any] | None = None
    force: bool = False
    force_reason: str | None = None
    caller_permissions: list[str] | None = None
    on_dirty: str = "reject"
    source_branch_name: str | None = None
    environment_choice: str | None = None
    expected_target_sha: str | None = None
    expected_source_sha: str | None = None


class MergeCommitsHandler(CommandHandler[MergeCommitsCommand]):
    def __init__(
        self,
        server_repo: ServerRepository | None = None,
        versioning_repo: VersioningRepository | None = None,
        event_bus: EventBus | None = None,
        activity_repo: ActivityRepository | None = None,
    ) -> None:
        self._server_repo = server_repo
        self._versioning_repo = versioning_repo
        self._event_bus = event_bus
        self._activity_repo = activity_repo

    async def handle(self, command: MergeCommitsCommand) -> CommandResult:
        from app.core.persistence.db import database
        from app.modules.server.infrastructure.repository import SQLServerRepository
        from app.modules.versioning.application.mode_guard import ensure_versioning_allowed
        from app.modules.versioning.infrastructure.repository import SQLVersioningRepository

        events: list[DomainEvent] = []

        if self._server_repo is not None:
            await ensure_versioning_allowed(command.server_id, server_repo=self._server_repo)

        if self._server_repo is not None and self._versioning_repo is not None:
            from app.modules.activity.infrastructure.repository import SQLActivityRepository

            activity_repo = self._activity_repo or SQLActivityRepository()
            res = await self._execute(
                command, self._server_repo, self._versioning_repo, activity_repo, events
            )  # noqa: E501
        else:
            max_retries = 3
            for attempt in range(max_retries):
                try:
                    async with (
                        RepoLeaseManager().acquire(command.server_id, holder="merge"),
                        database.session_factory() as session,
                    ):
                        await ensure_versioning_allowed(command.server_id, session=session)
                        server_repo = self._server_repo or SQLServerRepository(session)
                        versioning_repo = self._versioning_repo or SQLVersioningRepository(session)
                        from app.modules.activity.infrastructure.repository import (
                            SQLActivityRepository,
                        )

                        activity_repo = self._activity_repo or SQLActivityRepository(session)
                        events.clear()
                        res = await self._execute(
                            command, server_repo, versioning_repo, activity_repo, events
                        )  # noqa: E501
                        await session.commit()
                    break
                except ConflictError:
                    raise
                except Exception as exc:
                    is_lock = isinstance(exc, OperationalError) and (
                        "locked" in str(exc).lower() or "busy" in str(exc).lower()
                    )
                    if is_lock and attempt < max_retries - 1:
                        await asyncio.sleep(0.05 * (2**attempt))
                        continue
                    raise

        if self._event_bus is not None and res.success:
            for ev in events:
                await self._event_bus.publish(ev)

        return res

    async def _execute(
        self,
        command: MergeCommitsCommand,
        server_repo: ServerRepository,
        versioning_repo: VersioningRepository,
        activity_repo: ActivityRepository | None = None,  # noqa: ARG002
        events: list[DomainEvent] | None = None,
    ) -> CommandResult:
        from app.modules.shared.value_objects import ServerId

        # 1. Verify server exists
        try:
            server = await server_repo.get(ServerId(command.server_id))
        except Exception as exc:
            raise NotFoundError(f"Server '{command.server_id}' not found") from exc

        # 2. Native-Git vs DB-only dispatch
        git_context = await asyncio.to_thread(git_branch_context, server)
        if git_context is not None:
            async with RepoLeaseManager().acquire(command.server_id, holder="merge"):
                return await self._execute_native_git(
                    command,
                    server,
                    git_context,
                    versioning_repo,
                    activity_repo,
                    events,
                    server_repo,
                )

        # DB-only manifest merge flow (legacy)
        # 2. Verify target branch exists and is not archived
        branch = await versioning_repo.get_branch_by_name(
            command.server_id, command.target_branch_name
        )
        if branch is None:
            raise NotFoundError(
                f"Branch '{command.target_branch_name}' not found on server '{command.server_id}'"
            )
        if branch.status == BranchStatus.ARCHIVED:
            raise ConflictError(f"Cannot commit to archived branch '{branch.name}'")

        effective_protected = _merge_target_blocks_direct(branch, branch.name)
        policy = branch.protection_policy or BranchProtectionPolicy()
        if effective_protected:
            if not command.force:
                raise BranchProtectedError(
                    f"Direct merge commit into protected branch '{branch.name}' is forbidden."
                )
            if not policy.allow_force_bypass:
                raise BranchProtectedError(
                    f"Force bypass is disabled by protection policy on branch '{branch.name}'"
                )
            perms = command.caller_permissions or []
            if "admin:full" not in perms and "server:version:branch:bypass_protection" not in perms:
                raise PermissionDenied(
                    "Caller lacks 'server:version:branch:bypass_protection' "
                    "to bypass branch protection"
                )

        expected_head = branch.head_commit_id

        # 3. Validate parents
        if len(command.parent_commit_ids) < 2:
            raise ValueError("A merge commit requires at least two parent commits")

        if len(command.parent_commit_ids) != len(set(command.parent_commit_ids)):
            raise ValueError("Duplicate parent commit references are not allowed")

        resolved_parent_ids: list[str] = []
        parent_commits: list[ServerCommit] = []
        for pid in command.parent_commit_ids:
            parent = await versioning_repo.get_commit(pid)
            resolved_pid = pid
            if parent is None:
                parent_branch = await versioning_repo.get_branch_by_name(
                    command.server_id, pid
                )
                if parent_branch is not None and parent_branch.head_commit_id:
                    resolved_pid = parent_branch.head_commit_id
                    parent = await versioning_repo.get_commit(resolved_pid)
            if parent is None:
                raise NotFoundError(
                    f"Parent commit '{pid}' not found on server '{command.server_id}'"
                )
            resolved_parent_ids.append(resolved_pid)
            if parent.server_id != command.server_id:
                raise ValueError(
                    f"Cross-server parent rejected: parent server '{parent.server_id}' "
                    f"does not match commit server '{command.server_id}'"
                )
            parent_commits.append(parent)

        new_commit_id = str(uuid.uuid4())

        # 4. Cycle check
        has_cycle = await check_cycle(
            new_commit_id, resolved_parent_ids, versioning_repo.get_commit_parents
        )
        if has_cycle:
            raise ValueError("Merge rejected: introduces a cycle in the commit DAG")

        # 5. Determine resolved manifest
        if command.manifest is not None:
            resolved_manifest = CommitManifest.from_dict(command.manifest)
        else:
            first_manifest = parent_commits[0].manifest
            if all(p.manifest == first_manifest for p in parent_commits[1:]):
                resolved_manifest = first_manifest
            else:
                raise ConflictError(
                    "Merge conflict: manifests differ and no resolved manifest was provided"
                )

        source_branch_name = command.source_branch_name
        if not source_branch_name and len(parent_commits) >= 2:
            src_branch_id = getattr(parent_commits[1], "branch_id", None)
            if src_branch_id:
                with contextlib.suppress(Exception):
                    src_branch = await versioning_repo.get_branch(src_branch_id)
                    if src_branch is not None:
                        source_branch_name = src_branch.name
        if source_branch_name and not getattr(resolved_manifest, "source_branch", None):
            from dataclasses import replace as _dc_replace

            resolved_manifest = _dc_replace(resolved_manifest, source_branch=source_branch_name)

        # 6. Create merge commit
        commit = ServerCommit(
            id=new_commit_id,
            server_id=command.server_id,
            message=command.message,
            manifest=resolved_manifest,
            branch_id=branch.id,
            parent_commit_ids=list(resolved_parent_ids),
            author_id=command.author_id,
            world_snapshot_id=parent_commits[0].world_snapshot_id,
        )

        # 7. Advance branch head via CAS and save commit
        updated = await versioning_repo.advance_branch_head_optimistic(
            branch.id, new_commit_id, expected_head
        )
        if not updated:
            raise ConflictError(
                f"Concurrent merge detected for branch id '{branch.id}': head moved "
                f"from {expected_head!r} while the merge was being created."
            )
        await versioning_repo.save_commit(commit)

        commit_event = CommitCreatedEvent(
            server_id=command.server_id,
            commit_id=commit.id,
            message=commit.message,
            branch_name=branch.name,
        )
        merge_event = MergeCommitCreatedEvent(
            server_id=command.server_id,
            commit_id=commit.id,
            parent_commit_ids=list(resolved_parent_ids),
            branch_name=branch.name,
        )

        if events is not None:
            events.append(commit_event)
            events.append(merge_event)
        elif self._event_bus is not None:
            await self._event_bus.publish(commit_event)
            await self._event_bus.publish(merge_event)

        return CommandResult(
            success=True,
            entity_id=commit.id,
            details={
                "commit_id": commit.id,
                "server_id": command.server_id,
                "branch_name": branch.name,
                "parent_commit_ids": resolved_parent_ids,
            },
        )

    async def _execute_native_git(
        self,
        command,
        server,
        git_context,
        versioning_repo,
        activity_repo=None,
        events=None,
        server_repo=None,
    ):  # noqa: E501

        # validate parent count
        if len(command.parent_commit_ids) < 2:
            raise ValueError("A merge commit requires at least two parent commits")
        if len(command.parent_commit_ids) != len(set(command.parent_commit_ids)):
            raise ValueError("Duplicate parent commit references are not allowed")

        # check DB branch record
        branch = await versioning_repo.get_branch_by_name(
            command.server_id, command.target_branch_name
        )
        if branch is not None and branch.status == BranchStatus.ARCHIVED:
            raise ConflictError(f"Cannot commit to archived branch '{branch.name}'")

        effective_protected = _merge_target_blocks_direct(branch, command.target_branch_name)
        policy = (
            branch.protection_policy if branch is not None else None
        ) or BranchProtectionPolicy()
        _bypass = False
        if effective_protected:
            if not command.force:
                raise BranchProtectedError(
                    f"Direct merge commit into protected branch '{command.target_branch_name}' is forbidden."  # noqa: E501
                )
            if not policy.allow_force_bypass:
                raise BranchProtectedError(
                    f"Force bypass is disabled by protection policy on branch '{command.target_branch_name}'"  # noqa: E501
                )
            perms = command.caller_permissions or []
            if "admin:full" not in perms and "server:version:branch:bypass_protection" not in perms:
                raise PermissionDenied(
                    "Caller lacks 'server:version:branch:bypass_protection' to bypass branch protection"  # noqa: E501
                )
            _bypass = True

        # audit written after successful merge (below)

        # load dynamic class c
        def _load_dynamic_class_c() -> frozenset[str]:
            dyn_service = DynamicClassCService(git_context.layout)
            try:
                return dyn_service.list_paths(command.server_id)
            finally:
                dyn_service.close()

        dynamic_class_c = await asyncio.to_thread(_load_dynamic_class_c)

        # Optional pre-merge dirty worktree resolution for the target or the
        # source branch. Runs before parent SHAs are pinned so a save on
        # either branch is reflected in the pinned heads.
        on_dirty = (command.on_dirty or "reject").strip().lower()
        if on_dirty in ("commit", "discard"):
            await self._resolve_dirty_worktrees(
                command=command,
                server=server,
                git_context=git_context,
                versioning_repo=versioning_repo,
                dynamic_class_c=dynamic_class_c,
                mode=on_dirty,
            )

        git_merge = GitMergeService(git_context.layout)

        def _pin_parent_shas() -> list[str]:
            pinned: list[str] = []
            for ref in command.parent_commit_ids:
                resolved = None
                resolve = getattr(git_merge, "resolve_commit_ref", None)
                if callable(resolve):
                    try:
                        resolved = resolve(command.server_id, ref)
                    except Exception:  # noqa: BLE001
                        resolved = None
                pinned.append(resolved if isinstance(resolved, str) and resolved else ref)
            return pinned

        pinned_parent_ids = await asyncio.to_thread(_pin_parent_shas)
        for expected, pinned, branch_name in (
            (command.expected_target_sha, pinned_parent_ids[0], command.target_branch_name),
            (command.expected_source_sha, pinned_parent_ids[1], command.source_branch_name),
        ):
            if expected is None:
                continue
            if expected != pinned or (
                branch_name and await asyncio.to_thread(
                    git_merge.resolve_commit_ref, command.server_id, f"refs/heads/{branch_name}"
                ) != expected
            ):
                error = ConflictError("A branch changed. Review the latest setup before merging.")
                error.code = "BRANCH_MOVED"
                raise error

        merge_result = None
        if len(pinned_parent_ids) >= 2:
            existing = await asyncio.to_thread(
                git_merge.existing_merge_result,
                command.server_id,
                command.target_branch_name,
                pinned_parent_ids[0],
                pinned_parent_ids[1],
            )
            if isinstance(existing, GitMergeResult):
                merge_result = existing

        if merge_result is None:
            merge_result = await run_thread_shielded(
                partial(
                    git_merge.merge,
                    server_id=command.server_id,
                    server_root=git_context.server_root,
                    target_branch_name=command.target_branch_name,
                    parent_commit_ids=pinned_parent_ids,
                    message=command.message,
                    environment_choice=command.environment_choice,
                    source_branch_name=command.source_branch_name or command.parent_commit_ids[1],
                    dynamic_class_c=dynamic_class_c,
                    ignore_source_dirty=(on_dirty == "ignore"),
                )
            )

        if _bypass and activity_repo is not None:
            audit_branch = branch.name if branch is not None else command.target_branch_name
            audit_log = ServerActivityLog(
                id=str(__import__("uuid").uuid4()),
                server_id=command.server_id,
                event_type="versioning.branch_protection_bypassed",
                summary=f"Merge commit to protected branch '{audit_branch}' was force-bypassed",
                actor_type="user" if command.author_id else "system",
                actor_id=command.author_id,
                details={"branch": audit_branch, "reason": command.force_reason or ""},
            )
            await activity_repo.save(audit_log)

        # D-7 projection. The Git ref has already advanced, so any DB
        # failure here must roll the ref back to the pre-merge head.
        try:
            _parent_ids = list(merge_result.parent_commit_ids or ())
            if (
                len(_parent_ids) == len(set(_parent_ids))
                and await versioning_repo.get_commit(merge_result.commit_id) is None
            ):
                manifest_mc = str(server.minecraft_version)
                manifest_type = normalize_server_type_str(server.server_type)
                with contextlib.suppress(Exception):
                    merged_info = await asyncio.to_thread(
                        git_context.service.get_branch,
                        command.server_id,
                        git_context.server_root,
                        command.target_branch_name,
                    )
                    if merged_info is not None:
                        merged_mc, merged_loader = _merged_lockfile_identity(
                            merged_info.worktree_path
                        )
                        if merged_mc:
                            manifest_mc = merged_mc
                        if merged_loader:
                            manifest_type = normalize_server_type_str(merged_loader)
                source_branch_name = command.source_branch_name
                if not source_branch_name:
                    _src_heads = {
                        str(p)
                        for p in (merge_result.parent_commit_ids or ())
                        if p
                    }
                    with contextlib.suppress(Exception):
                        for _cand in await versioning_repo.list_branches(
                            server_id=command.server_id
                        ):
                            if (
                                _cand.name != command.target_branch_name
                                and _cand.head_commit_id in _src_heads
                            ):
                                source_branch_name = _cand.name
                                break
                commit = ServerCommit(
                    id=merge_result.commit_id,
                    server_id=command.server_id,
                    message=command.message,
                    manifest=CommitManifest(
                        server_type=manifest_type,
                        minecraft_version=manifest_mc,
                        source_branch=source_branch_name,
                    ),
                    branch_id=branch.id if branch is not None else None,
                    parent_commit_ids=list(merge_result.parent_commit_ids),
                    author_id=command.author_id,
                )
                await versioning_repo.save_commit(commit)
            if branch is not None and branch.head_commit_id != merge_result.commit_id:
                updated = await versioning_repo.advance_branch_head_optimistic(
                    branch.id, merge_result.commit_id, branch.head_commit_id
                )
                if not updated:
                    raise ConflictError(
                        f"Concurrent merge detected for branch id '{branch.id}': head moved "
                        f"from {branch.head_commit_id!r} while the merge was being created."
                    )
        except Exception:
            parent_ids = list(merge_result.parent_commit_ids or ())
            if len(parent_ids) >= 2 and isinstance(merge_result.commit_id, str):
                try:
                    rollback_wt = merge_result.target_worktree
                    if rollback_wt is None and git_context is not None:
                        with contextlib.suppress(Exception):
                            branch_info = await asyncio.to_thread(
                                git_context.service.get_branch,
                                command.server_id,
                                git_context.server_root,
                                command.target_branch_name,
                            )
                            candidate_wt = getattr(branch_info, "worktree_path", None)
                            if isinstance(candidate_wt, (str, Path)):
                                rollback_wt = Path(candidate_wt)
                    restored = await asyncio.to_thread(
                        git_merge.rollback_ref,
                        command.server_id,
                        command.target_branch_name,
                        from_sha=merge_result.commit_id,
                        to_sha=parent_ids[0],
                        target_worktree=rollback_wt,
                    )
                    if not restored:
                        _logger.error("Git merge rollback failed for %s", command.server_id)
                except Exception:  # noqa: BLE001
                    _logger.warning(
                        "Failed to roll back Git ref after DB merge projection failure",
                        exc_info=True,
                    )
            raise

        await self._sync_main_identity_after_merge(
            command=command,
            server=server,
            git_context=git_context,
            merge_result=merge_result,
            server_repo=server_repo,
        )

        # Do NOT eagerly overwrite host-state LockfileService or live mods/ on merge
        # to `main`: Live Refresh diffs deployed_lockfile vs target_lockfile to trigger
        # is_full_upgrade + superseded_paths orphan cleanup cleanly.

        commit_event = CommitCreatedEvent(
            server_id=command.server_id,
            commit_id=merge_result.commit_id,
            message=command.message,
            branch_name=command.target_branch_name,
        )
        merge_event = MergeCommitCreatedEvent(
            server_id=command.server_id,
            commit_id=merge_result.commit_id,
            parent_commit_ids=list(merge_result.parent_commit_ids),
            branch_name=command.target_branch_name,
        )
        if events is not None:
            events.append(commit_event)
            events.append(merge_event)

        return CommandResult(
            success=True,
            entity_id=merge_result.commit_id,
            details={
                "commit_id": merge_result.commit_id,
                "server_id": command.server_id,
                "branch_name": merge_result.target_branch_name,
                "parent_commit_ids": list(merge_result.parent_commit_ids),
                "files": list(merge_result.changed_files),
                "warnings": list(merge_result.warnings),
                "engine": "native-git",
            },
        )

    async def _sync_main_identity_after_merge(
        self, *, command, server, git_context, merge_result, server_repo
    ) -> None:
        """Sync live icon and identity metadata after a successful merge to main.

        Only merges into ``main`` mutate the live directory or the stored
        server fields; merges into any other branch leave both untouched.
        """
        if command.target_branch_name != "main":
            return
        server_root = Path(git_context.server_root)
        worktree: Path | None = None
        with contextlib.suppress(Exception):
            info = await asyncio.to_thread(
                git_context.service.get_branch, command.server_id, server_root, "main"
            )
            if info is not None:
                worktree = info.worktree_path
        try:
            await asyncio.to_thread(
                _sync_server_icon_to_live,
                server_root,
                worktree,
                merge_result.changed_files,
            )
        except Exception:  # noqa: BLE001 - post-merge sync must not fail the merge
            _logger.warning(
                "Failed to sync server icon after merge for server %s",
                command.server_id,
                exc_info=True,
            )
        if worktree is None:
            return

        changed = False

        def _mark() -> None:
            nonlocal changed
            changed = True

        # Server properties from the merged main tree.
        props_bytes = _read_worktree_bytes(worktree, "server.properties", max_bytes=2 * 1024 * 1024)
        if props_bytes:
            props = _parse_merged_properties(props_bytes.decode("utf-8", errors="replace"))
            server_name = (props.get("server-name") or "").strip()
            if server_name:
                with contextlib.suppress(Exception):
                    if callable(getattr(server, "rename", None)):
                        before = getattr(server, "name", None)
                        server.rename(server_name)
                        if getattr(server, "name", None) != before:
                            _mark()
                    elif getattr(server, "name", None) != server_name:
                        server.name = server_name  # type: ignore[attr-defined]
                        _mark()
            prop_updates: dict[str, Any] = {}
            for file_key, field in (
                ("motd", "motd"),
                ("gamemode", "gamemode"),
                ("difficulty", "difficulty"),
            ):
                if file_key in props:
                    prop_updates[field] = props[file_key]
            for file_key, field in (
                ("max-players", "max_players"),
                ("spawn-protection", "spawn_protection"),
                ("view-distance", "view_distance"),
                ("simulation-distance", "simulation_distance"),
                ("server-port", "port"),
            ):
                if file_key in props:
                    with contextlib.suppress(ValueError):
                        prop_updates[field] = int(props[file_key].strip())
            for file_key, field in (
                ("pvp", "pvp"),
                ("enable-command-block", "enable_command_block"),
                ("online-mode", "online_mode"),
                ("white-list", "whitelist"),
            ):
                if file_key in props:
                    prop_updates[field] = props[file_key].strip().lower() in (
                        "true",
                        "1",
                        "yes",
                    )
            if prop_updates and callable(getattr(server, "update_properties", None)):
                with contextlib.suppress(Exception):
                    server.update_properties(**prop_updates)
                    _mark()

        # Runtime overrides (memory / CPU / JVM args) from the merged tree.
        runtime_bytes = _read_worktree_bytes(
            worktree, _RUNTIME_SETTINGS_RELPATH, max_bytes=1024 * 1024
        )
        if runtime_bytes:
            with contextlib.suppress(Exception):
                rt_doc = json.loads(runtime_bytes.decode("utf-8", errors="replace"))
                if isinstance(rt_doc, dict):
                    from app.modules.server.domain.value_objects import (
                        CpuAllocation,
                        JavaArguments,
                        MemoryAllocation,
                    )

                    if "min_memory_mb" in rt_doc or "max_memory_mb" in rt_doc:
                        current_min = int(getattr(server.memory, "min_mb", 128))
                        current_max = int(getattr(server.memory, "max_mb", 128))
                        server.update_memory(
                            MemoryAllocation(
                                min_mb=int(rt_doc.get("min_memory_mb", current_min)),
                                max_mb=int(rt_doc.get("max_memory_mb", current_max)),
                            )
                        )
                        _mark()
                    if "cpu_cores" in rt_doc or "cpu_affinity" in rt_doc:
                        current_cores = int(getattr(server.cpu, "cores", 0))
                        current_affinity = str(getattr(server.cpu, "affinity", ""))
                        server.update_cpu(
                            CpuAllocation(
                                cores=int(rt_doc.get("cpu_cores", current_cores)),
                                affinity=str(rt_doc.get("cpu_affinity", current_affinity)),
                            )
                        )
                        _mark()
                    if "java_args" in rt_doc:
                        server.update_java_args(
                            JavaArguments(str(rt_doc["java_args"]).split())
                        )
                        _mark()

        # Minecraft version / loader / modpack identity from the merged lockfile.
        lockfile_bytes = _read_worktree_bytes(
            worktree, "onx-jars.lock.json", max_bytes=16 * 1024 * 1024
        )
        if lockfile_bytes:
            with contextlib.suppress(Exception):
                from app.modules.server.domain.value_objects import ServerType
                from app.modules.shared.value_objects import MinecraftVersion
                from app.modules.versioning.domain.lockfile import parse_lockfile

                merged_lockfile = parse_lockfile(lockfile_bytes)
                if (
                    merged_lockfile.mc
                    and hasattr(server, "_minecraft_version")
                    and str(server.minecraft_version) != merged_lockfile.mc
                ):
                    server._minecraft_version = MinecraftVersion.parse(merged_lockfile.mc)
                    _mark()
                loader_id = (merged_lockfile.loader.id or "").strip().lower()
                if loader_id in ServerType.known_types() and hasattr(server, "_server_type"):
                    current_loader = getattr(server.server_type, "value", str(server.server_type))
                    if current_loader != loader_id:
                        server._server_type = ServerType(loader_id)
                        _mark()

        if changed and server_repo is not None:
            with contextlib.suppress(Exception):
                await server_repo.save(server)

    async def _resolve_dirty_worktrees(
        self,
        *,
        command: MergeCommitsCommand,
        server: Any,
        git_context: Any,
        versioning_repo: VersioningRepository,
        dynamic_class_c: set[str],
        mode: str,
    ) -> None:
        """Commit or discard uncommitted changes on the target or source branch.

        Saving is allowed on any involved branch, including ``main`` when it
        is the target. Discarding is refused on ``main``.
        """
        import contextlib
        import os

        from app.core.allowlist import classify, validate_canonical_relpath
        from app.core.exceptions import DirtyWorktreeError
        from app.modules.versioning.infrastructure.git_repository import MAIN_BRANCH
        from app.modules.versioning.infrastructure.git_save_commit import GitSaveCommitService

        if len(command.parent_commit_ids) < 2:
            return
        source_ref = (command.parent_commit_ids[1] or "").strip()
        branch_names: list[str] = []
        for candidate in (command.target_branch_name, source_ref):
            if candidate and candidate not in branch_names:
                branch_names.append(candidate)

        runner = await asyncio.to_thread(
            git_context.service.open_runner, command.server_id, git_context.server_root
        )

        for branch_name in branch_names:
            ref_check = await asyncio.to_thread(
                runner.run,
                "rev-parse",
                "--verify",
                "--quiet",
                f"refs/heads/{branch_name}",
                check=False,
            )
            if ref_check.returncode != 0:
                continue

            branch_info = await asyncio.to_thread(
                git_context.service.get_branch,
                command.server_id,
                git_context.server_root,
                branch_name,
            )
            if branch_info is None or branch_info.worktree_path is None:
                continue
            wt: Path = branch_info.worktree_path
            if not wt.is_dir() or wt.is_symlink():
                continue

            status_res = await asyncio.to_thread(
                runner.run,
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
                "--no-renames",
                cwd=wt,
                check=False,
            )
            if status_res.returncode != 0 or not status_res.stdout:
                continue

            tracked_dirty: list[str] = []
            tracked_deleted: list[str] = []
            untracked_cleanable: list[str] = []
            dyn_frozen = frozenset(dynamic_class_c)
            for entry in status_res.stdout.split("\x00"):
                if not entry or len(entry) < 4:
                    continue
                xy = entry[:2]
                relpath = entry[3:]
                cls = classify(relpath, dynamic_class_c=dyn_frozen)
                if xy.strip() != "" and xy != "??":
                    tracked_dirty.append(relpath)
                    if "D" in xy:
                        tracked_deleted.append(relpath)
                elif xy == "??":
                    if cls in ("C", "E"):
                        continue
                    untracked_cleanable.append(relpath)

            if not tracked_dirty and not untracked_cleanable:
                continue

            if branch_info.worktree_locked:
                lock_reason = branch_info.worktree_lock_reason or "locked"
                raise BranchRuntimeActiveError(
                    f"Cannot {mode} uncommitted changes while branch '{branch_name}' "
                    "runtime is active "
                    f"({lock_reason}). Stop the branch container first.",
                    details={
                        "branch": branch_name,
                        "worktree_lock_reason": branch_info.worktree_lock_reason,
                    },
                )

            dirty_paths = [*tracked_dirty, *untracked_cleanable]
            if mode == "discard" and branch_name == MAIN_BRANCH:
                raise DirtyWorktreeError(
                    branch=branch_name,
                    details={"branch": branch_name, "dirty_paths": dirty_paths[:20]},
                )

            if mode == "commit":
                save_msg = f"chore(merge): save uncommitted changes on {branch_name}"
                save_commit_id: str | None = None
                save_parent_id: str | None = None
                if branch_name == MAIN_BRANCH:
                    # The save service refuses direct commits to main, so an
                    # explicitly requested save on the target worktree lands
                    # here with the same class filtering and secret scan.
                    if "onx-jars.lock.json" in tracked_deleted:
                        raise DirtyWorktreeError(
                            branch=branch_name,
                            details={
                                "branch": branch_name,
                                "dirty_paths": dirty_paths[:20],
                            },
                        )

                    def _save_main_worktree(
                        _wt: Path = wt,
                        _tracked: list[str] = tracked_dirty,
                        _untracked: list[str] = untracked_cleanable,
                        _deleted: list[str] = tracked_deleted,
                        _dyn: frozenset[str] = dyn_frozen,
                        _msg: str = save_msg,
                    ) -> tuple[str | None, str | None]:
                        from app.modules.versioning.infrastructure.secret_scanner import (
                            assert_no_secrets,
                        )

                        stage_paths: list[str] = []
                        for relpath in [*_tracked, *_untracked]:
                            path_cls = classify(relpath, dynamic_class_c=_dyn)
                            if path_cls in ("C", "E", "QUARANTINE", "REJECT-PATH"):
                                continue
                            stage_paths.append(relpath)
                            if path_cls == "B" and relpath not in _deleted:
                                data = _read_worktree_bytes(
                                    _wt, relpath, max_bytes=16 * 1024 * 1024
                                )
                                if data is not None:
                                    assert_no_secrets(relpath, data)
                        if not stage_paths:
                            return None, None
                        runner.run("add", "--", *stage_paths, cwd=_wt, check=True)
                        runner.run("commit", "-m", _msg, cwd=_wt, check=True)
                        head_res = runner.run("rev-parse", "HEAD", cwd=_wt, check=False)
                        parent_res = runner.run("rev-parse", "HEAD^", cwd=_wt, check=False)
                        head = head_res.stdout.strip() or None
                        parent = (
                            parent_res.stdout.strip()
                            if parent_res.returncode == 0 and parent_res.stdout.strip()
                            else None
                        )
                        return head, parent

                    save_commit_id, save_parent_id = await run_thread_shielded(
                        _save_main_worktree
                    )
                    if not save_commit_id:
                        continue
                else:
                    try:
                        save_res = await run_thread_shielded(
                            partial(
                                GitSaveCommitService(git_context.layout).save,
                                command.server_id,
                                git_context.server_root,
                                branch_name,
                                save_msg,
                            )
                        )
                    except ConflictError as exc:
                        if "no changes to commit" in str(exc).lower():
                            continue
                        raise
                    save_commit_id = save_res.commit_id
                    save_parent_id = save_res.parent_commit_id
                branch_db = await versioning_repo.get_branch_by_name(command.server_id, branch_name)
                if branch_db is not None and save_commit_id:
                    if await versioning_repo.get_commit(save_commit_id) is None:
                        save_mc, save_loader = _merged_lockfile_identity(wt)
                        commit = ServerCommit(
                            id=save_commit_id,
                            server_id=command.server_id,
                            branch_id=branch_db.id,
                            message=save_msg,
                            author_id=command.author_id,
                            parent_commit_id=save_parent_id,
                            parent_commit_ids=[save_parent_id] if save_parent_id else [],
                            manifest=CommitManifest(
                                server_type=normalize_server_type_str(
                                    save_loader or server.server_type
                                ),
                                minecraft_version=save_mc
                                or str(server.minecraft_version),
                            ),
                        )
                        await versioning_repo.save_commit(commit)
                    branch_db.head_commit_id = save_commit_id
                    await versioning_repo.save_branch(branch_db)
                continue

            def _discard_changes(
                _wt: Path = wt,
                _tracked: list[str] = tracked_dirty,
                _untracked: list[str] = untracked_cleanable,
            ) -> None:
                if _tracked:
                    runner.run("reset", "--hard", "HEAD", cwd=_wt)
                wt_real = os.path.realpath(_wt)
                for relpath in _untracked:
                    try:
                        canonical = validate_canonical_relpath(relpath)
                    except ValueError:
                        continue
                    target = _wt / canonical
                    if target.is_symlink():
                        continue
                    if not target.exists():
                        continue
                    target_real = os.path.realpath(target)
                    try:
                        outside_wt = (
                            os.path.commonpath([wt_real, target_real]) != wt_real
                            or target_real == wt_real
                        )
                        if outside_wt:
                            continue
                    except ValueError:
                        continue
                    if target.is_file():
                        with contextlib.suppress(OSError):
                            target.unlink(missing_ok=True)
                        parent = target.parent
                        while parent != _wt:
                            try:
                                os.rmdir(parent)
                            except OSError:
                                break
                            parent = parent.parent

            await run_thread_shielded(_discard_changes)

    async def _resolve_dirty_source_worktree(self, **kwargs: Any) -> None:
        await self._resolve_dirty_worktrees(**kwargs)
