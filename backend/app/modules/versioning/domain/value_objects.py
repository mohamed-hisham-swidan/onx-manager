from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Any


class RuntimeStatus(enum.StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    TERMINATED = "terminated"
    CRASHED = "crashed"


class BranchStatus(enum.StrEnum):
    CREATED = "created"
    ACTIVE = "active"
    ARCHIVED = "archived"


class MaterializationStatus(enum.StrEnum):
    PENDING = "pending"
    READY = "ready"
    STALE = "stale"
    REMOVED = "removed"


class MaterializationMode(enum.StrEnum):
    READONLY = "readonly"
    EDITABLE = "editable"


class ImportReviewStatus(enum.StrEnum):
    PENDING = "pending"
    CONFIRMED = "confirmed"
    REVERTED = "reverted"
    DISMISSED = "dismissed"


MATERIALIZATION_ROOT_TESTS: str = ".onx/tests"
MATERIALIZATION_ROOT_WORKTREES: str = ".onx/worktrees"
ALLOWED_MATERIALIZATION_ROOTS: tuple[str, ...] = (
    MATERIALIZATION_ROOT_TESTS,
    MATERIALIZATION_ROOT_WORKTREES,
)


class PathClassification(enum.StrEnum):
    TRACKED = "tracked"
    PERSISTENT = "persistent"
    GENERATED = "generated"
    IGNORED = "ignored"
    EPHEMERAL = "ephemeral"


@dataclass(frozen=True)
class ModReference:
    filename: str
    mod_id: str = ""
    name: str = ""
    version: str = ""
    loader: str = ""
    sha256: str = ""
    source: str = "custom"  # custom | modrinth


def normalize_server_type_str(value: Any) -> str:
    """Normalize ServerType enum or persisted 'ServerType.X' strings to lowercase slug."""
    if value is None:
        return ""
    raw = value.value if hasattr(value, "value") else str(value)
    if raw.startswith("ServerType."):
        raw = raw[len("ServerType.") :]
    return raw.strip().lower()


@dataclass(frozen=True)
class CommitManifest:
    """Immutable manifest of all non-world server state captured in a commit."""

    server_type: str
    minecraft_version: str
    configs: dict[str, str] = field(default_factory=dict)  # relative path -> content
    mods: list[dict[str, Any]] = field(default_factory=list)  # list of ModReference dicts
    env_vars: dict[str, str] = field(default_factory=dict)
    java_args: str = ""
    source_branch: str | None = None
    restored_from_sha: str | None = None

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "configs": self.configs,
            "mods": self.mods,
            "env_vars": self.env_vars,
            "java_args": self.java_args,
        }
        server_type = normalize_server_type_str(self.server_type)
        if server_type:
            result["server_type"] = server_type
        minecraft_version = str(self.minecraft_version or "").strip()
        if minecraft_version:
            result["minecraft_version"] = minecraft_version
        if self.source_branch:
            result["source_branch"] = self.source_branch
        if self.restored_from_sha:
            result["restored_from_sha"] = self.restored_from_sha
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CommitManifest:
        raw = data if isinstance(data, dict) else {}
        raw_type = raw.get("server_type")
        raw_version = raw.get("minecraft_version")
        return cls(
            server_type=normalize_server_type_str(raw_type) if raw_type else "",
            minecraft_version=str(raw_version).strip() if raw_version else "",
            configs=raw.get("configs", {}),
            mods=raw.get("mods", []),
            env_vars=raw.get("env_vars", {}),
            java_args=raw.get("java_args", ""),
            source_branch=str(raw["source_branch"]) if raw.get("source_branch") else None,
            restored_from_sha=(
                str(raw["restored_from_sha"]) if raw.get("restored_from_sha") else None
            ),
        )


@dataclass(frozen=True)
class Tree:
    """Represents tracked files and configuration associated with a commit snapshot.

    Formalizes CommitManifest into the version control domain model.
    """

    server_type: str
    minecraft_version: str
    configs: dict[str, str] = field(default_factory=dict)
    mods: list[dict[str, Any]] = field(default_factory=list)
    env_vars: dict[str, str] = field(default_factory=dict)
    java_args: str = ""
    source_branch: str | None = None
    restored_from_sha: str | None = None

    @classmethod
    def from_manifest(cls, manifest: CommitManifest) -> Tree:
        return cls(
            server_type=str(
                manifest.server_type.value
                if hasattr(manifest.server_type, "value")
                else manifest.server_type
            ),
            minecraft_version=str(manifest.minecraft_version),
            configs=dict(manifest.configs),
            mods=list(manifest.mods),
            env_vars=dict(manifest.env_vars),
            java_args=manifest.java_args,
            source_branch=manifest.source_branch,
            restored_from_sha=manifest.restored_from_sha,
        )

    def to_manifest(self) -> CommitManifest:
        return CommitManifest(
            server_type=self.server_type,
            minecraft_version=self.minecraft_version,
            configs=dict(self.configs),
            mods=list(self.mods),
            env_vars=dict(self.env_vars),
            java_args=self.java_args,
            source_branch=self.source_branch,
            restored_from_sha=self.restored_from_sha,
        )


@dataclass(frozen=True)
class Revision:
    """Immutable value object binding a specific resolved Commit ID.

    Formalizes commit resolution. A Revision represents an explicit, fixed
    resolved version. Moving a Branch reference does not alter an already-resolved
    Revision.
    """

    commit_id: str
    server_id: str
    resolved_from: str
    source_branch: str | None = None

    def __post_init__(self) -> None:
        if not self.commit_id:
            raise ValueError("Revision commit_id cannot be empty")
        if not self.server_id:
            raise ValueError("Revision server_id cannot be empty")

    @classmethod
    def from_commit(cls, commit_id: str, server_id: str) -> Revision:
        if not commit_id:
            raise ValueError("Cannot create Revision from empty commit_id")
        if not server_id:
            raise ValueError("Cannot create Revision from empty server_id")
        return cls(
            commit_id=commit_id,
            server_id=server_id,
            resolved_from=f"commit:{commit_id}",
        )

    @classmethod
    def from_branch(
        cls,
        branch_name: str,
        head_commit_id: str,
        branch_server_id: str,
        target_server_id: str,
    ) -> Revision:
        if branch_server_id != target_server_id:
            raise ValueError(
                f"Cannot resolve branch '{branch_name}' from server '{branch_server_id}' "
                f"for target server '{target_server_id}'"
            )
        if not head_commit_id:
            raise ValueError(f"Branch '{branch_name}' has no head commit to resolve")
        return cls(
            commit_id=head_commit_id,
            server_id=target_server_id,
            resolved_from=f"branch:{branch_name}@{head_commit_id}",
            source_branch=branch_name,
        )

    @classmethod
    def from_tag(
        cls,
        tag_name: str,
        commit_id: str,
        tag_server_id: str,
        target_server_id: str,
    ) -> Revision:
        if tag_server_id != target_server_id:
            raise ValueError(
                f"Cannot resolve tag '{tag_name}' from server '{tag_server_id}' "
                f"for target server '{target_server_id}'"
            )
        if not commit_id:
            raise ValueError(f"Tag '{tag_name}' has no target commit to resolve")
        return cls(
            commit_id=commit_id,
            server_id=target_server_id,
            resolved_from=f"tag:{tag_name}@{commit_id}",
        )
