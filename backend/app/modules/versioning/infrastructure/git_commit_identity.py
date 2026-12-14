"""Git-authoritative commit identity helpers.

Git is the source of truth for commit subjects and lockfile identity
(``server_type`` / ``minecraft_version``). These helpers read that identity
without inventing fallback values: missing or unparseable inputs yield empty
strings, and manifest dicts omit empty identity keys so callers never render
a fabricated version badge.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.modules.versioning.domain.value_objects import normalize_server_type_str

logger = logging.getLogger(__name__)

LOCKFILE_RELPATH = "onx-jars.lock.json"
_MAX_LOCKFILE_BYTES = 16 * 1024 * 1024


def lockfile_identity_from_bytes(data: bytes | None) -> tuple[str, str]:
    """Return ``(loader_id, minecraft_version)`` parsed from lockfile bytes.

    Returns ``("", "")`` when the data is missing or unparseable.
    """
    if not data:
        return "", ""
    try:
        from app.modules.versioning.domain.lockfile import parse_lockfile

        parsed = parse_lockfile(bytes(data))
    except Exception:  # noqa: BLE001 - unparseable lockfile means unknown identity
        return "", ""
    loader_id = str(parsed.loader.id or "").strip().lower()
    mc_version = str(parsed.mc or "").strip()
    return loader_id, mc_version


def lockfile_identity_from_worktree(worktree: Path | str | None) -> tuple[str, str]:
    """Return ``(loader_id, minecraft_version)`` from a worktree lockfile."""
    if worktree is None:
        return "", ""
    root = Path(worktree)
    try:
        if not root.is_dir() or root.is_symlink():
            return "", ""
        candidate = root / LOCKFILE_RELPATH
        if candidate.is_symlink() or not candidate.is_file():
            return "", ""
        if candidate.stat().st_size > _MAX_LOCKFILE_BYTES:
            return "", ""
        data = candidate.read_bytes()
    except OSError:
        return "", ""
    return lockfile_identity_from_bytes(data)


def lockfile_identity_from_runner(runner: Any, commit_sha: str) -> tuple[str, str]:
    """Return ``(loader_id, minecraft_version)`` from ``<sha>:onx-jars.lock.json``."""
    if runner is None or not commit_sha:
        return "", ""
    try:
        result = runner.run("show", f"{commit_sha}:{LOCKFILE_RELPATH}", check=False)
    except Exception:  # noqa: BLE001 - missing blob means unknown identity
        return "", ""
    if getattr(result, "returncode", 1) != 0:
        return "", ""
    stdout = getattr(result, "stdout", "") or ""
    if not str(stdout).strip():
        return "", ""
    return lockfile_identity_from_bytes(str(stdout).encode("utf-8"))


def commit_subject_from_runner(runner: Any, commit_sha: str) -> str:
    """Return the real Git commit subject for ``commit_sha`` (``""`` if unknown)."""
    if runner is None or not commit_sha:
        return ""
    try:
        result = runner.run("show", "-s", "--format=%s", commit_sha, check=False)
    except Exception:  # noqa: BLE001 - unknown commit yields an empty subject
        return ""
    if getattr(result, "returncode", 1) != 0:
        return ""
    return str(getattr(result, "stdout", "") or "").strip()


def _clean_server_type(value: Any) -> str:
    if value is None:
        return ""
    return normalize_server_type_str(value) or ""


def _clean_version(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def manifest_dict(
    server_type: Any = "",
    minecraft_version: Any = "",
    extras: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a manifest dict carrying only non-empty identity keys.

    ``extras`` may carry ancillary data (configs, mods, env_vars, java_args);
    identity keys inside ``extras`` are replaced by the explicit arguments.
    Empty identity values are omitted entirely rather than defaulted.
    """
    result: dict[str, Any] = {}
    if extras:
        for key, value in extras.items():
            if key in ("server_type", "minecraft_version"):
                continue
            result[key] = value
    loader_id = _clean_server_type(server_type)
    mc_version = _clean_version(minecraft_version)
    if loader_id:
        result["server_type"] = loader_id
    if mc_version:
        result["minecraft_version"] = mc_version
    return result


async def ensure_server_commit(
    session: Any,
    *,
    server_id: str,
    commit_id: str,
    message: str,
    manifest: dict[str, Any],
    branch_id: str | None = None,
    parent_commit_id: str | None = None,
    author_id: str | None = None,
    created_at: datetime | None = None,
) -> bool:
    """Insert a ``server_commits`` row if missing. Returns True when inserted.

    The caller owns transaction boundaries (flush/commit).
    """
    from sqlalchemy import select

    from app.modules.versioning.infrastructure.models import ServerCommitModel

    existing = (
        await session.execute(
            select(ServerCommitModel.id).where(ServerCommitModel.id == commit_id)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return False
    session.add(
        ServerCommitModel(
            id=commit_id,
            server_id=server_id,
            branch_id=branch_id,
            parent_commit_id=parent_commit_id,
            author_id=author_id,
            message=message,
            manifest_json=dict(manifest),
            created_at=created_at or datetime.now(UTC),
        )
    )
    return True


def branch_blocks_direct_commit_sync(server_id: str, branch_name: str) -> bool:
    """Return True when the stored branch row blocks direct commits.

    Synchronous best-effort lookup for disk-step helpers that run outside an
    async session. A missing row blocks ``main`` (fail closed, matching the
    historical default) and allows working branches.
    """
    try:
        from sqlalchemy import select
        from sqlalchemy.orm import sessionmaker

        from app.core.persistence.db import create_engine, database
        from app.modules.versioning.infrastructure.models import ServerBranchModel

        engine = getattr(database, "_engine", None)
        if engine is None:
            return branch_name == "main"
        sync_url = str(engine.url).replace("+aiosqlite", "").replace("+asyncpg", "")
        sync_engine = create_engine(sync_url, connect_args={"check_same_thread": False})
        try:
            factory = sessionmaker(bind=sync_engine, expire_on_commit=False)
            with factory() as session:
                row = session.execute(
                    select(ServerBranchModel).where(
                        ServerBranchModel.server_id == server_id,
                        ServerBranchModel.name == branch_name,
                    )
                ).scalars().first()
                if row is None:
                    return branch_name == "main"
                if not bool(getattr(row, "is_protected", False)):
                    return False
                policy = getattr(row, "protection_policy", None)
                return not (
                    isinstance(policy, dict)
                    and bool(policy.get("allow_direct_commit", False))
                )
        finally:
            sync_engine.dispose()
    except Exception:  # noqa: BLE001 - unknown protection state fails closed for main
        logger.warning(
            "Branch protection lookup failed for server %s branch %s",
            server_id,
            branch_name,
            exc_info=True,
        )
        return branch_name == "main"


def ensure_server_commit_sync(
    *,
    server_id: str,
    commit_id: str,
    manifest: dict[str, Any],
    message: str,
    branch_name: str | None = None,
    branch_id: str | None = None,
    parent_commit_id: str | None = None,
    author_id: str | None = None,
) -> bool:
    """Best-effort synchronous ``server_commits`` projection for disk-step helpers.

    Opens a short-lived synchronous session against the configured database,
    inserts the row only when missing, and never raises. Returns True when a
    row was inserted.
    """
    try:
        from sqlalchemy import select
        from sqlalchemy.orm import sessionmaker

        from app.core.persistence.db import create_engine, database
        from app.modules.versioning.infrastructure.models import (
            ServerBranchModel,
            ServerCommitModel,
        )

        engine = getattr(database, "_engine", None)
        if engine is None:
            return False
        sync_url = str(engine.url).replace("+aiosqlite", "").replace("+asyncpg", "")
        sync_engine = create_engine(sync_url, connect_args={"check_same_thread": False})
        try:
            factory = sessionmaker(bind=sync_engine, expire_on_commit=False)
            with factory() as session:
                existing = session.get(ServerCommitModel, commit_id)
                if existing is not None:
                    return False
                resolved_branch_id = branch_id
                if resolved_branch_id is None and branch_name:
                    found = session.execute(
                        select(ServerBranchModel.id).where(
                            ServerBranchModel.server_id == server_id,
                            ServerBranchModel.name == branch_name,
                        )
                    ).scalar_one_or_none()
                    resolved_branch_id = found
                session.add(
                    ServerCommitModel(
                        id=commit_id,
                        server_id=server_id,
                        branch_id=resolved_branch_id,
                        parent_commit_id=parent_commit_id,
                        author_id=author_id,
                        message=message,
                        manifest_json=dict(manifest),
                        created_at=datetime.now(UTC),
                    )
                )
                session.commit()
                return True
        finally:
            sync_engine.dispose()
    except Exception:  # noqa: BLE001 - projection is best-effort by contract
        logger.warning(
            "Best-effort commit projection failed for server %s commit %s",
            server_id,
            commit_id[:12],
            exc_info=True,
        )
        return False
