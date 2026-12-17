"""Consolidated versioning tests: branches, mode guards, isolation, runtime engine & API.

Sections:
1. Domain invariants & ServerMode / Branch Protection / Lifecycle rules
2. Server Mode Guards (simple vs advanced, fail-closed, guard ordering, conversion API,
   advanced mode flag & initialization, persistence)
3. Git Branch Engine, Worktree Locks, Branch Isolation & Protection Commands/API
4. Branch Runtime Engine, Booting Status, Admission Control, Port Sets & Allocator,
   Data Templates Quiescent Clone
5. Versioning Remediation & General Versioning API
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import _ERROR_STATUS_MAP, check_command_result
from app.api.v1.routers import conversion as conversion_router
from app.api.v1.routers import versioning as versioning_router
from app.api.v1.routers.setup import (
    UpdateAccessModeRequest,
    get_setup_status,
    update_access_mode,
)
from app.api.v1.routers.versioning import _effective_commit_permissions, get_refresh_state
from app.core.allowlist import SymlinkEscapeError
from app.core.command_bus import CommandBus, CommandResult
from app.core.config import AppSettings, ConfigFactory
from app.core.container_hardening import NON_ROOT_TMP_ENV, apply_non_root_tmp_env
from app.core.event_bus import EventBus
from app.core.exceptions import (
    BranchConcurrencyLimitError,
    BranchProtectedError,
    BranchRuntimeActiveError,
    CasUnsupportedPlatformError,
    ConflictError,
    DuplicatePortSetError,
    GitRefValidationError,
    GitRepositoryStateError,
    GuardConfigurationError,
    HotCloneRefusedError,
    InsufficientResourcesError,
    MCSError,
    NotFoundError,
    PortAllocationExhaustedError,
    SecretFileInGitForbiddenError,
    ServerModeVersioningDisabledError,
    ServerNotFoundError,
    ValidationError,
)
from app.core.host_state import HostStateLayout, ensure_host_state_layout
from app.core.persistence.db import database
from app.core.query_bus import QueryBus
from app.modules.activity.application.subscriber import ActivityEventSubscriber
from app.modules.activity.infrastructure.repository import SQLActivityRepository
from app.modules.backup.application.services import conversion_service as conversion_service_module
from app.modules.backup.application.services.conversion_service import (
    ConversionError,
    ConversionResult,
    ConversionService,
)
from app.modules.backup.domain.aggregate import BackupStatus, BackupTier
from app.modules.backup.infrastructure.repository import SQLBackupRepository
from app.modules.plugin.application.branch_plugins import resolve_branch_lockfile
from app.modules.server.application.branch_settings import auto_merge_pending_settings_on_restart
from app.modules.server.application.commands.create_server import (
    CreateServerCommand,
    CreateServerHandler,
)
from app.modules.server.application.commands.import_server import (
    ImportServerCommand,
    ImportServerHandler,
)
from app.modules.server.application.read_models import ServerDetailReadModel, ServerReadModel
from app.modules.server.domain.aggregate import Server, ServerDeployment
from app.modules.server.domain.events import (
    ServerConvertedToAdvancedEvent,
    ServerConvertedToSimpleEvent,
)
from app.modules.server.domain.value_objects import (
    JavaArguments,
    MemoryAllocation,
    PortNumber,
    ServerMode,
    ServerProperties,
    ServerType,
)
from app.modules.server.infrastructure.models import ServerModel
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import BackupJobId, MinecraftVersion, ServerId
from app.modules.versioning.application import (
    ArchiveBranchCommand,
    AutoCommitLiveChangesCommand,
    CreateBranchCommand,
    CreateCommitCommand,
    CreateTagCommand,
    DeleteBranchCommand,
    DiffCommitsQuery,
    GetBranchHistoryQuery,
    GetBranchProtectionQuery,
    GetServerBranchesQuery,
    GetServerTagQuery,
    GetServerTagsQuery,
    MergeCommitsCommand,
    RemoveBranchProtectionCommand,
    SetBranchProtectionCommand,
)
from app.modules.versioning.application import mode_guard as mode_guard_module
from app.modules.versioning.application.advanced_initialization import initialize_advanced_server
from app.modules.versioning.application.baseline_adoption import ensure_simple_baseline_lockfile
from app.modules.versioning.application.commands.archive_branch import ArchiveBranchHandler
from app.modules.versioning.application.commands.create_branch import CreateBranchHandler
from app.modules.versioning.application.commands.create_commit import CreateCommitHandler
from app.modules.versioning.application.commands.delete_branch import DeleteBranchHandler
from app.modules.versioning.application.lockfile_service import LockfileService
from app.modules.versioning.application.mode_guard import ensure_versioning_allowed
from app.modules.versioning.application.modpack_upgrade_service import ModpackUpgradeService
from app.modules.versioning.application.queries.scan_live_changes import (
    ScanLiveChangesHandler,
    ScanLiveChangesQuery,
)
from app.modules.versioning.application.scheduling.admission import (
    BRANCH_DEFAULT_MEMORY_MB,
    BRANCH_MEMORY_FLOOR_MB,
    LIGHTWEIGHT_BRANCH_MEMORY_FLOOR_MB,
    MAX_CONCURRENT_BRANCH_RUNS_LIMIT,
    RuntimeAdmissionScheduler,
    admit_branch_runtime,
)
from app.modules.versioning.domain.dag import check_cycle, traverse_history
from app.modules.versioning.domain.diff import diff_commits, diff_trees
from app.modules.versioning.domain.entities import (
    BranchProtectionPolicy,
    Materialization,
    PersistentDataset,
    Project,
    Repository,
    Runtime,
    ServerBranch,
    ServerCommit,
    Tag,
)
from app.modules.versioning.domain.lockfile import LecRef, LoaderRef, LockfileV21, dump_lockfile
from app.modules.versioning.domain.port_sets import HostPortSet
from app.modules.versioning.domain.value_objects import (
    BranchStatus,
    CommitManifest,
    MaterializationStatus,
    PathClassification,
    Revision,
    Tree,
)
from app.modules.versioning.infrastructure import data_templates as dt_module
from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas
from app.modules.versioning.infrastructure.branch_runtime_service import (
    BranchRuntimeService,
    BranchStartRequest,
    build_branch_container_name,
    build_branch_docker_create_args,
    sanitize_branch_slug,
)
from app.modules.versioning.infrastructure.class_c_snapshot import ClassCSnapshotService
from app.modules.versioning.infrastructure.clean_export import (
    EXPORT_MARKER_NAME,
    CleanExportRequest,
    CleanExportService,
)
from app.modules.versioning.infrastructure.data_templates import (
    DataTemplateService,
    _iter_class_e_files,
    _persist_template_async,
    reconcile_data_templates_and_save_off,
    reconcile_data_templates_and_save_off_async,
)
from app.modules.versioning.infrastructure.git_branches import GitBranchService
from app.modules.versioning.infrastructure.git_repository import (
    GitRepositoryService,
    RepositoryInitResult,
)
from app.modules.versioning.infrastructure.git_runner import GitRunner
from app.modules.versioning.infrastructure.models import (
    ClassCSnapshotModel,
    ServerBranchModel,
    ServerCommitModel,
    ServerDataTemplateModel,
    ServerDynamicClassCModel,
    ServerRuntimeModel,
    ServerTestRunModel,
)
from app.modules.versioning.infrastructure.port_allocator import (
    allocate_port_set,
    is_host_port_free,
    validate_port_set_atomic,
)
from app.modules.versioning.infrastructure.repository import SQLVersioningRepository
from app.modules.versioning.infrastructure.server_secret_vault import ServerSecretVault
from app.registration import register_handlers
from tests.helpers import (
    build_test_app,
    open_test_client,
    seed_admin_header,
    seed_membership,
    seed_principal_api_key,
    seed_server,
    seed_system_state,
    seed_user,
)

POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix",
    reason="Advanced-mode Git/CAS/worktree/runtime features require POSIX; Windows = Simple-only",
)

GITHUB_PAT = "ghp_" + ("A" * 36)


# =============================================================================
# Shared Builders & Fixtures
# =============================================================================


def _make_domain_server(
    *,
    server_id: str | None = None,
    name: str = "mode-aware",
    root: Path | None = None,
    mode: ServerMode | None = None,
    server_type: ServerType = ServerType.VANILLA,
) -> Server:
    kwargs: dict[str, Any] = {
        "server_id": ServerId(server_id) if server_id else ServerId(),
        "name": name,
        "server_type": server_type,
        "minecraft_version": MinecraftVersion.parse("1.20.4"),
        "memory": MemoryAllocation(min_mb=1024, max_mb=2048),
        "java_args": JavaArguments(None),
        "properties": ServerProperties(port=PortNumber(25565)),
    }
    if root is not None:
        kwargs["deployment"] = ServerDeployment(
            root_path=str(root),
            working_directory=".",
            startup_jar="server.jar",
        )
    if mode is not None:
        kwargs["mode"] = mode
    return Server.create(**kwargs)


def _empty_lockfile() -> LockfileV21:
    return LockfileV21(
        format=2,
        mc="1.20.4",
        loader=LoaderRef(id="paper", version="499"),
        base_overrides={},
        files=(),
    )


def _sample_manifest(
    configs: dict[str, str] | None = None,
    mods: list[dict[str, Any]] | None = None,
    env_vars: dict[str, str] | None = None,
    server_type: str = "vanilla",
    minecraft_version: str = "1.21.1",
    java_args: str = "",
) -> CommitManifest:
    return CommitManifest(
        server_type=server_type,
        minecraft_version=minecraft_version,
        configs=configs if configs is not None else {},
        mods=mods if mods is not None else [],
        env_vars=env_vars if env_vars is not None else {},
        java_args=java_args,
    )


def _make_commit(
    commit_id: str,
    server_id: str = "srv-1",
    parent_ids: list[str] | None = None,
    created_at: datetime | None = None,
    manifest: CommitManifest | None = None,
) -> ServerCommit:
    return ServerCommit(
        id=commit_id,
        server_id=server_id,
        message=f"Commit {commit_id}",
        manifest=manifest or _sample_manifest(),
        parent_commit_ids=parent_ids or [],
        created_at=created_at or datetime.now(UTC),
    )


def _make_host_layout(tmp_path: Path, subdir: str = "host-state") -> HostStateLayout:
    settings = AppSettings(
        host_state_dir=str(tmp_path / subdir),
        servers_data_dir=str(tmp_path / "servers"),
    )
    return ensure_host_state_layout(settings)


def _configure_host_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    kek: str = "a5" * 32,
) -> HostStateLayout:
    monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
    monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
    monkeypatch.setenv("ONX_BACKUP_STORAGE_PATH", str(tmp_path / "backups"))
    monkeypatch.setenv("ONX_MASTER_KEK", kek)
    monkeypatch.delenv("ONX_MASTER_KEK_FILE", raising=False)
    monkeypatch.delenv("ONX_HOST_STATE_HOST_DIR", raising=False)
    return ensure_host_state_layout()


def _write_file(root: Path, relpath: str, data: str | bytes) -> None:
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        path.write_bytes(data)


def _write_server_tree(root: Path, *, include_secret: bool = False) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _write_file(root, "server.jar", b"fake-server-jar")
    _write_file(root, "server.properties", "motd=Test Server\nserver-port=25565\n")
    _write_file(root, "ops.json", '["alice"]')
    _write_file(root, "world/level.dat", b"level-data")
    _write_file(root, "config/example.yml", "enabled: true\n")
    _write_file(root, "plugins/Demo/config.yml", "demo: true\n")
    if include_secret:
        _write_file(root, "config/secret.yml", f"github_token: {GITHUB_PAT}\n")


def _tree_snapshot(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file() and not p.is_symlink()
    }


def _big_headroom() -> tuple[Any, Any]:
    mem = SimpleNamespace(available=64 * 1024 * 1024 * 1024)
    return patch("psutil.virtual_memory", return_value=mem), patch("os.cpu_count", return_value=32)


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git(repo_git: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "--git-dir", str(repo_git), *args],
        capture_output=True,
        check=check,
        env=_git_env(),
        text=True,
    )


def _worktree_git(worktree: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(worktree), *args],
        capture_output=True,
        check=True,
        env=_git_env(),
        text=True,
    )


async def _seed_rich_server(
    server_id: str,
    root: Path | str | None = None,
    *,
    name: str | None = None,
    mode: str = "advanced",
    status: str = "STOPPED",
    port: int = 25565,
    server_type: str = "paper",
    minecraft_version: str = "1.20.4",
    provider: str = "local",
    memory_max_mb: int = 4096,
    cpu_cores: int = 2,
    max_concurrent_branch_runs: int = 3,
    external_id: str | None = None,
    bot_verification_settings: dict[str, Any] | None = None,
    rcon_save_off_active: bool = False,
) -> None:
    if isinstance(root, Path):
        root.mkdir(parents=True, exist_ok=True)
        root_str: str | None = str(root)
    else:
        root_str = root
    assert database._session_factory is not None
    async with database._session_factory() as session:
        session.add(
            ServerModel(
                id=server_id,
                name=name or server_id,
                server_type=server_type,
                minecraft_version=minecraft_version,
                status=status,
                root_path=root_str,
                working_directory=".",
                startup_jar="server.jar",
                deployment_host="127.0.0.1",
                deployment_port=port,
                port=port,
                java_args="-Xmx1G",
                memory_max_mb=memory_max_mb,
                cpu_cores=cpu_cores,
                mode=mode,
                provider=provider,
                location_type="local",
                max_concurrent_branch_runs=max_concurrent_branch_runs,
                external_id=external_id,
                bot_verification_settings=bot_verification_settings,
                rcon_save_off_active=rcon_save_off_active,
            )
        )
        await session.commit()


def _make_jar_bytes(plugin_name: str = "BranchSpark", version: str = "1.0.0") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "plugin.yml",
            f"name: {plugin_name}\nversion: {version}\nmain: com.example.Main\n",
        )
    return buf.getvalue()


def _fresh_buses() -> tuple[CommandBus, QueryBus, EventBus]:
    cb, qb, eb = CommandBus(), QueryBus(), EventBus()
    register_handlers(cb, qb, eb)
    return cb, qb, eb


# =============================================================================
# 1. Domain Invariants & ServerMode / Branch Protection / Lifecycle Rules
# =============================================================================


class TestServerModeDomain:
    def test_server_mode_enum_error_mapping_and_aggregate_defaults(self) -> None:
        assert issubclass(ServerMode, str)
        assert ServerMode.SIMPLE.value == "simple"
        assert ServerMode.ADVANCED.value == "advanced"
        assert ServerMode("simple") is ServerMode.SIMPLE
        assert ServerMode("advanced") is ServerMode.ADVANCED
        with pytest.raises(ValueError):
            ServerMode("creative")

        err = ServerModeVersioningDisabledError("versioning disabled for simple servers")
        assert isinstance(err, ConflictError)
        assert err.http_status == 409
        assert err.code == "SERVER_MODE_VERSIONING_DISABLED"
        assert _ERROR_STATUS_MAP["SERVER_MODE_VERSIONING_DISABLED"] == 409

        assert _make_domain_server().mode is ServerMode.SIMPLE
        assert _make_domain_server(mode=ServerMode.ADVANCED).mode is ServerMode.ADVANCED


class TestCoreVersioningDomainInvariants:
    def test_runtime_pinning_rejects_mutable_branch_and_removed_materialization(self) -> None:
        for ref in ("branch:main", "refs/heads/feature"):
            with pytest.raises(
                ValueError, match="Runtime cannot bind directly to a mutable branch"
            ):
                Runtime(id="rt-1", commit_id=ref, materialization_id="mat-1")

        rt = Runtime(id="rt-1", commit_id="commit-abc-123", materialization_id="mat-1")
        with pytest.raises(ValueError, match="Runtime commit_id is immutable"):
            rt.commit_id = "commit-def-456"

        removed_mat = Materialization(
            id="mat-1",
            commit_id="commit-abc-123",
            root_path="/srv/minecraft/.onx/tests/test-1",
            status=MaterializationStatus.REMOVED,
        )
        with pytest.raises(ValueError, match="Runtime cannot reference a removed Materialization"):
            Runtime.create(id="rt-1", commit_id="commit-abc-123", materialization=removed_mat)

        ready_mat = Materialization(
            id="mat-2",
            commit_id="commit-abc-123",
            root_path="/srv/minecraft/.onx/tests/test-1",
            status=MaterializationStatus.READY,
        )
        with pytest.raises(ValueError, match="Runtime cannot bind directly to a mutable branch"):
            Runtime.create(id="rt-1", commit_id="branch:main", materialization=ready_mat)

    def test_persistent_dataset_isolates_tracked_configs_and_mods(self) -> None:
        dataset = PersistentDataset(
            id="ds-1", runtime_id="rt-1", dataset_root="/srv/data/world", server_id="srv-1"
        )
        tree = Tree(
            server_type="paper",
            minecraft_version="1.21.1",
            configs={"server.properties": "motd=Test", "config/paper.yml": "mode=1"},
            mods=[{"filename": "mods/worldedit.jar"}],
        )
        dataset.validate_write_path("region/r.0.0.mca", tracked_tree=tree)

        with pytest.raises(ValueError, match="overlaps tracked configuration in Tree"):
            dataset.validate_write_path("server.properties", tracked_tree=tree)
        with pytest.raises(ValueError, match="overlaps tracked configuration in Tree"):
            dataset.validate_write_path("config/paper.yml", tracked_tree=tree)
        with pytest.raises(ValueError, match="overlaps tracked mod in Tree"):
            dataset.validate_write_path("mods/worldedit.jar", tracked_tree=tree)

    def test_branch_lifecycle_and_validation(self) -> None:
        branch = ServerBranch(id="b-1", server_id="srv-1", name="release")
        assert branch.status == BranchStatus.CREATED
        assert branch.head_commit_id is None

        branch.advance_head("commit-1")
        assert branch.status == BranchStatus.ACTIVE
        assert branch.head_commit_id == "commit-1"

        branch.archive()
        assert branch.status == BranchStatus.ARCHIVED

        with pytest.raises(ValueError, match="Cannot commit to archived branch"):
            branch.advance_head("commit-2")
        with pytest.raises(ValueError, match="Cannot activate archived branch"):
            branch.activate()
        with pytest.raises(ValueError, match="Branch server_id cannot be empty"):
            ServerBranch(id="b-1", server_id="", name="main")
        with pytest.raises(ValueError, match="Branch name cannot be empty"):
            ServerBranch(id="b-1", server_id="srv-1", name="")

    @pytest.mark.asyncio
    async def test_create_commit_handler_rejects_archived_branch(self) -> None:
        v_repo = MagicMock()
        s_repo = MagicMock()
        server = MagicMock()
        server.deployment.server_dir = "/tmp/srv"
        s_repo.get = AsyncMock(return_value=server)
        v_repo.get_branch_by_name = AsyncMock(
            return_value=ServerBranch(
                id="b-archived",
                server_id="srv-1",
                name="archived-feature",
                head_commit_id="commit-0",
                status=BranchStatus.ARCHIVED,
            )
        )
        handler = CreateCommitHandler(server_repo=s_repo, versioning_repo=v_repo)
        cmd = CreateCommitCommand(
            server_id="srv-1", branch_name="archived-feature", message="Attempted commit"
        )
        with (
            patch("os.path.exists", return_value=True),
            patch(
                "app.modules.versioning.infrastructure.storage_probe."
                "StorageCapabilityProbe.assert_supports_reflink"
            ),
            pytest.raises(ConflictError, match="Cannot commit to archived branch"),
        ):
            await handler.handle(cmd)

    def test_commit_ancestry_validation_and_dag_invariants(self) -> None:
        manifest = _sample_manifest(server_type="paper")
        genesis = ServerCommit(
            id="commit-0", server_id="srv-1", message="genesis", manifest=manifest
        )
        genesis.validate_parent(None)

        child = ServerCommit(
            id="commit-1",
            server_id="srv-1",
            message="child",
            manifest=manifest,
            parent_commit_id="commit-0",
        )
        assert child.parent_commit_ids == ["commit-0"]
        child.validate_parent(genesis)

        with pytest.raises(ValueError, match="Dangling parent_commit_id"):
            child.validate_parent(None)
        with pytest.raises(ValueError, match="Parent commit ID mismatch"):
            child.validate_parent(
                ServerCommit(id="commit-wrong", server_id="srv-1", message="o", manifest=manifest)
            )
        with pytest.raises(ValueError, match="Cross-server parent rejected"):
            child.validate_parent(
                ServerCommit(id="commit-0", server_id="srv-OTHER", message="x", manifest=manifest)
            )

        merge = ServerCommit(
            id="c2",
            server_id="srv-1",
            message="merge",
            manifest=manifest,
            parent_commit_ids=["p1", "p2"],
        )
        assert merge.parent_commit_id == "p1"
        assert merge.parent_commit_ids == ["p1", "p2"]

        with pytest.raises(ValueError, match="Commit id cannot be empty"):
            ServerCommit(id="", server_id="srv-1", message="m", manifest=manifest)
        with pytest.raises(ValueError, match="Commit server_id cannot be empty"):
            ServerCommit(id="c1", server_id="", message="m", manifest=manifest)
        with pytest.raises(ValueError, match="Self-parenting rejected"):
            ServerCommit(
                id="c1", server_id="srv-1", message="m", manifest=manifest, parent_commit_ids=["c1"]
            )
        with pytest.raises(ValueError, match="Duplicate parent commit references"):
            ServerCommit(
                id="c1",
                server_id="srv-1",
                message="m",
                manifest=manifest,
                parent_commit_ids=["p1", "p1"],
            )

        c_multi = _make_commit("c1", server_id="srv-1", parent_ids=["p1", "p2"])
        p1 = _make_commit("p1", server_id="srv-1")
        p2 = _make_commit("p2", server_id="srv-1")
        c_multi.validate_parents([p1, p2])
        with pytest.raises(ValueError, match="Dangling parent commit 'p2'"):
            c_multi.validate_parents([p1])
        with pytest.raises(ValueError, match="Cross-server parent rejected"):
            c_multi.validate_parents([p1, _make_commit("p2", server_id="srv-OTHER")])

    @pytest.mark.asyncio
    async def test_commit_immutability_in_repository(self) -> None:
        session = MagicMock(spec=AsyncSession)
        session.get.return_value = MagicMock()
        repo = SQLVersioningRepository(session)
        commit = ServerCommit(
            id="commit-saved-1",
            server_id="srv-1",
            message="attempted mutation",
            manifest=_sample_manifest(server_type="paper"),
        )
        with pytest.raises(ConflictError, match="is immutable and cannot be updated"):
            await repo.save_commit(commit)

    @pytest.mark.asyncio
    async def test_dag_cycle_detection_and_deterministic_traversal(self) -> None:
        async def _parents_of(graph: dict[str, list[str]]):
            async def _get(cid: str) -> list[str]:
                return graph.get(cid, [])

            return _get

        assert await check_cycle("c1", ["c1"], await _parents_of({"c1": []})) is True
        assert (
            await check_cycle(
                "c1", ["c3"], await _parents_of({"c3": ["c2"], "c2": ["c1"], "c1": []})
            )
            is True
        )
        assert (
            await check_cycle(
                "c3", ["c1", "c2"], await _parents_of({"c1": ["c0"], "c2": ["c0"], "c0": []})
            )
            is False
        )

        t0 = datetime.now(UTC)
        c0 = _make_commit("c0", created_at=t0)
        c1 = _make_commit("c1", parent_ids=["c0"], created_at=t0 + timedelta(seconds=1))
        c2 = _make_commit("c2", parent_ids=["c0"], created_at=t0 + timedelta(seconds=2))
        c3 = _make_commit("c3", parent_ids=["c1", "c2"], created_at=t0 + timedelta(seconds=3))
        db = {"c0": c0, "c1": c1, "c2": c2, "c3": c3}

        async def _get_commit(cid: str) -> ServerCommit | None:
            return db.get(cid)

        async def _get_parents(cid: str) -> list[str]:
            c = db.get(cid)
            return c.parent_commit_ids if c else []

        history = await traverse_history("c3", _get_commit, _get_parents)
        assert [c.id for c in history] == ["c3", "c2", "c1", "c0"]

    def test_revision_and_tag_invariants(self) -> None:
        rev = Revision.from_commit("c-100", "srv-1")
        assert (rev.commit_id, rev.server_id, rev.resolved_from) == (
            "c-100",
            "srv-1",
            "commit:c-100",
        )

        branch = ServerBranch(
            id="b-1",
            server_id="srv-1",
            name="main",
            head_commit_id="c-100",
            status=BranchStatus.ACTIVE,
        )
        branch_rev = Revision.from_branch(
            branch_name=branch.name,
            head_commit_id=branch.head_commit_id,
            branch_server_id=branch.server_id,
            target_server_id="srv-1",
        )
        branch.advance_head("c-200")
        assert branch_rev.commit_id == "c-100"

        with pytest.raises(ValueError, match="Cannot resolve branch 'main'"):
            Revision.from_branch("main", "c-100", "srv-1", "srv-2")
        with pytest.raises(ValueError, match="Revision commit_id cannot be empty"):
            Revision(commit_id="", server_id="srv-1", resolved_from="explicit")
        with pytest.raises(ValueError, match="Revision server_id cannot be empty"):
            Revision(commit_id="c-1", server_id="", resolved_from="explicit")

        tag = Tag(id="t1", server_id="srv-1", name="v1.0", commit_id="c1")
        assert (tag.name, tag.commit_id) == ("v1.0", "c1")
        with pytest.raises(ValueError, match="Tag id cannot be empty"):
            Tag(id="", server_id="srv-1", name="v1.0", commit_id="c1")
        with pytest.raises(ValueError, match="Tag server_id cannot be empty"):
            Tag(id="t1", server_id="", name="v1.0", commit_id="c1")
        with pytest.raises(ValueError, match="Tag name cannot be empty"):
            Tag(id="t1", server_id="srv-1", name="  ", commit_id="c1")
        with pytest.raises(ValueError, match="Tag commit_id cannot be empty"):
            Tag(id="t1", server_id="srv-1", name="v1.0", commit_id="")

        tag_rev = Revision.from_tag("v1.0", "commit-abc", "srv-1", "srv-1")
        assert tag_rev.resolved_from == "tag:v1.0@commit-abc"
        with pytest.raises(ValueError, match="Cannot resolve tag 'v1.0' from server 'srv-OTHER'"):
            Revision.from_tag("v1.0", "commit-abc", "srv-OTHER", "srv-1")
        with pytest.raises(ValueError, match="Tag 'v1.0' has no target commit to resolve"):
            Revision.from_tag("v1.0", "", "srv-1", "srv-1")

    def test_materialization_lifecycle_and_traversal_isolation(self) -> None:
        mat = Materialization(
            id="mat-1", commit_id="c-1", root_path="/srv/minecraft/.onx/tests/run-1"
        )
        assert mat.status == MaterializationStatus.PENDING
        mat.mark_ready()
        assert mat.status == MaterializationStatus.READY
        mat.mark_stale()
        assert mat.status == MaterializationStatus.STALE
        mat.mark_removed()
        assert mat.status == MaterializationStatus.REMOVED

        with pytest.raises(ValueError, match="Cannot transition removed materialization to ready"):
            mat.mark_ready()
        with pytest.raises(ValueError, match="Cannot transition removed materialization to stale"):
            mat.mark_stale()
        with pytest.raises(ValueError, match="Cannot stage path into removed materialization"):
            mat.stage_path("server.properties", PathClassification.TRACKED)

        for bad_root in ("/etc/passwd", "/srv/minecraft/.onx/tests/../../etc"):
            with pytest.raises(
                ValueError, match="Materialization root_path must be an isolated .onx/tests"
            ):
                Materialization(id="mat-bad", commit_id="c-1", root_path=bad_root)

        valid_mat = Materialization(
            id="mat-good", commit_id="c-1", root_path="/srv/minecraft/.onx/tests/run-1"
        )
        for escape in ("../escape.txt", "/absolute/path"):
            with pytest.raises(ValueError, match="Staging path escapes materialization root"):
                valid_mat.stage_path(escape, PathClassification.TRACKED)

    def test_deterministic_tree_and_commit_diff(self) -> None:
        m = _sample_manifest(
            configs={"server.properties": "motd=MCS"},
            mods=[{"filename": "modA.jar", "version": "1.0"}],
            env_vars={"JAVA_OPTS": "-Xmx2G"},
        )
        same = diff_trees(Tree.from_manifest(m), Tree.from_manifest(m))
        assert same.has_changes is False
        assert (same.configs.added, same.configs.removed, same.configs.modified) == ({}, {}, {})

        t1 = Tree.from_manifest(
            _sample_manifest(
                configs={
                    "z.txt": "old_z",
                    "b.txt": "old_b",
                    "a.txt": "common",
                    "del.txt": "to_delete",
                },
                mods=[
                    {"filename": "z_mod.jar", "version": "1.0"},
                    {"filename": "a_mod.jar", "version": "1.0"},
                    {"filename": "old_mod.jar", "version": "1.0"},
                ],
            )
        )
        t2 = Tree.from_manifest(
            _sample_manifest(
                configs={
                    "z.txt": "new_z",
                    "b.txt": "new_b",
                    "a.txt": "common",
                    "c_new.txt": "added_c",
                    "a_new.txt": "added_a",
                },
                mods=[
                    {"filename": "z_mod.jar", "version": "2.0"},
                    {"filename": "a_mod.jar", "version": "1.0"},
                    {"filename": "new_mod.jar", "version": "1.0"},
                ],
            )
        )
        diff = diff_trees(t1, t2)
        assert diff.has_changes is True
        assert list(diff.configs.added.keys()) == ["a_new.txt", "c_new.txt"]
        assert list(diff.configs.removed.keys()) == ["del.txt"]
        assert list(diff.configs.modified.keys()) == ["b.txt", "z.txt"]
        assert diff.configs.modified["b.txt"] == {"old": "old_b", "new": "new_b"}
        assert [x["filename"] for x in diff.mods.added] == ["new_mod.jar"]
        assert [x["filename"] for x in diff.mods.removed] == ["old_mod.jar"]
        assert [x["key"] for x in diff.mods.modified] == ["z_mod.jar"]

        with pytest.raises(ValueError, match="Cannot diff commits across different servers"):
            diff_commits(_make_commit("c1", "srv-1"), _make_commit("c2", "srv-2"))

    def test_project_repository_and_tree_roundtrip(self) -> None:
        assert Project(id="srv-123").id == "srv-123"
        assert Repository(project_id="srv-123").project_id == "srv-123"
        with pytest.raises(ValueError, match="Project id cannot be empty"):
            Project(id="")
        with pytest.raises(ValueError, match="Repository project_id cannot be empty"):
            Repository(project_id="")

        manifest = _sample_manifest(
            server_type="paper",
            configs={"server.properties": "motd=Hello"},
            mods=[{"filename": "mods/test.jar"}],
            env_vars={"EULA": "true"},
            java_args="-Xmx4G",
        )
        tree = Tree.from_manifest(manifest)
        roundtrip = tree.to_manifest()
        assert roundtrip.configs == manifest.configs
        assert roundtrip.minecraft_version == manifest.minecraft_version
        assert tree.java_args == "-Xmx4G"


class TestBranchProtectionDomain:
    def test_protection_policy_flags_lifecycle_and_roundtrip(self) -> None:
        branch = ServerBranch(id="b1", server_id="srv-1", name="release")
        assert branch.is_protected is False
        assert branch.protection_policy is None
        assert branch.can_commit_directly() is True
        assert branch.can_archive() is True

        policy = BranchProtectionPolicy(
            require_test_pass=True,
            allow_direct_commit=False,
            allow_force_bypass=True,
            prevent_deletion=True,
        )
        branch.protect(policy)
        assert branch.is_protected is True
        assert branch.can_commit_directly() is False
        assert branch.can_archive() is False

        branch.protect(BranchProtectionPolicy(allow_direct_commit=True, prevent_deletion=False))
        assert branch.can_commit_directly() is True
        assert branch.can_archive() is True

        branch.unprotect()
        assert branch.is_protected is False
        assert branch.protection_policy is None

        branch.archive()
        assert branch.can_commit_directly() is False
        with pytest.raises(ValueError, match="Cannot configure protection on archived branch"):
            branch.protect()

        archived_prot = ServerBranch(id="b2", server_id="srv-1", name="old")
        archived_prot.protect()
        archived_prot.archive()
        with pytest.raises(ValueError, match="Cannot unprotect archived branch"):
            archived_prot.unprotect()

        custom = BranchProtectionPolicy(
            require_test_pass=False,
            allow_direct_commit=True,
            allow_force_bypass=False,
            prevent_deletion=False,
        )
        assert BranchProtectionPolicy.from_dict(custom.to_dict()) == custom
        assert BranchProtectionPolicy.from_dict(None) == BranchProtectionPolicy()

    def test_main_branch_system_protection(self) -> None:
        main = ServerBranch(id="b1", server_id="srv-1", name="main")
        assert main.can_archive() is False
        assert main.can_commit_directly() is True

        main.protect(BranchProtectionPolicy(prevent_deletion=False))
        assert main.is_protected is True
        assert main.can_archive() is False
        assert main.can_commit_directly() is False

        main.unprotect()
        assert main.is_protected is False
        assert main.can_commit_directly() is True
        assert main.can_archive() is False

        with pytest.raises(ValueError, match="system-protected and cannot be archived"):
            main.archive()
        assert main.status != BranchStatus.ARCHIVED


class TestAdvancedModeFlagAndCreation:
    def test_advanced_mode_config_defaults_and_env_parsing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ONX_ADVANCED_MODE_ENABLED", raising=False)
        monkeypatch.delenv("MCS_ADVANCED_MODE_ENABLED", raising=False)

        monkeypatch.setattr(os, "name", "posix")
        assert AppSettings().advanced_mode_enabled is True
        assert ConfigFactory.global_settings().advanced_mode_enabled is True

        monkeypatch.setattr(os, "name", "nt")
        assert AppSettings().advanced_mode_enabled is False
        assert ConfigFactory.global_settings().advanced_mode_enabled is False

        monkeypatch.setattr(os, "name", "posix")
        for val, expected in (("false", False), ("true", True), ("1", True), ("0", False)):
            monkeypatch.setenv("ONX_ADVANCED_MODE_ENABLED", val)
            assert AppSettings().advanced_mode_enabled is expected

        monkeypatch.setattr(os, "name", "nt")
        monkeypatch.setenv("ONX_ADVANCED_MODE_ENABLED", "true")
        assert AppSettings().advanced_mode_enabled is True

        monkeypatch.delenv("ONX_ADVANCED_MODE_ENABLED", raising=False)
        for val, expected in (("true", True), ("false", False)):
            monkeypatch.setenv("MCS_ADVANCED_MODE_ENABLED", val)
            assert AppSettings().advanced_mode_enabled is expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize("flag_value", [False, True])
    async def test_setup_routes_merge_and_overwrite_live_advanced_flag(
        self, flag_value: bool
    ) -> None:
        base_payload = {
            "initialized": True,
            "access_mode": "LOCAL",
            "user_count": 1,
            "version": "1.0.0",
        }
        owner_user: dict[str, Any] = {"roles": ["owner"], "permissions": ["*"]}

        for extra in ({}, {"advanced_mode_enabled": not flag_value}):
            fake_bus = AsyncMock()
            fake_bus.ask.return_value = {**base_payload, **extra}
            fake_bus.send.return_value = CommandResult(
                success=True, data={**base_payload, "access_mode": "GLOBAL", **extra}
            )
            with patch(
                "app.core.config.ConfigFactory.global_settings",
                return_value=AppSettings(advanced_mode_enabled=flag_value),
            ):
                status_resp = await get_setup_status(query_bus=fake_bus)
                update_resp = await update_access_mode(
                    body=UpdateAccessModeRequest(access_mode="GLOBAL"),
                    current_user=owner_user,
                    command_bus=fake_bus,
                )
            assert status_resp.advanced_mode_enabled is flag_value
            assert update_resp.access_mode == "GLOBAL"
            assert update_resp.advanced_mode_enabled is flag_value

    @pytest.mark.asyncio
    async def test_setup_status_reports_platform_default_without_override(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ONX_ADVANCED_MODE_ENABLED", raising=False)
        monkeypatch.delenv("MCS_ADVANCED_MODE_ENABLED", raising=False)
        fake_bus = AsyncMock()
        fake_bus.ask.return_value = {
            "initialized": True,
            "access_mode": "LOCAL",
            "user_count": 1,
            "version": "1.0.0",
        }
        monkeypatch.setattr(os, "name", "posix")
        assert (await get_setup_status(query_bus=fake_bus)).advanced_mode_enabled is True
        monkeypatch.setattr(os, "name", "nt")
        assert (await get_setup_status(query_bus=fake_bus)).advanced_mode_enabled is False

    @pytest.mark.asyncio
    async def test_create_and_import_gating_simple_and_advanced(self, tmp_path: Path) -> None:
        assert CreateServerCommand(name="d", minecraft_version="1.20.4").mode == "simple"
        assert (
            ImportServerCommand(name="d", source_path="/tmp/x", minecraft_version="1.20.4").mode
            == "simple"
        )

        # Advanced create rejected with 422 when flag is disabled
        srv_dir = tmp_path / "srv-adv-fail"
        with (
            patch(
                "app.core.config.ConfigFactory.global_settings",
                return_value=AppSettings(advanced_mode_enabled=False),
            ),
            patch(
                "app.modules.server.application.services.jar_service.resolve_server_dir",
                return_value=str(srv_dir),
            ),
        ):
            res = await CreateServerHandler(EventBus()).handle(
                CreateServerCommand(name="adv-fail", minecraft_version="1.20.4", mode="advanced")
            )
        assert res.success is False
        assert res.error_code == "VALIDATION_ERROR"
        assert res.error == "Advanced mode is not enabled on this instance"
        assert not srv_dir.exists()
        with pytest.raises(MCSError) as exc_info:
            check_command_result(res)
        assert exc_info.value.http_status == 422

        # Advanced create rejected on non-POSIX even when flag is True
        with (
            patch(
                "app.core.config.ConfigFactory.global_settings",
                return_value=AppSettings(advanced_mode_enabled=True),
            ),
            patch("app.modules.server.application.commands.create_server.os.name", "nt"),
        ):
            nt_res = await CreateServerHandler(EventBus()).handle(
                CreateServerCommand(name="adv-nt", minecraft_version="1.20.4", mode="advanced")
            )
        assert nt_res.success is False
        assert nt_res.error == "Advanced mode is only supported on POSIX hosts in this release"

        # Advanced import rejected unconditionally (409) for both flag values
        source = tmp_path / "source-adv"
        source.mkdir()
        with zipfile.ZipFile(source / "server.jar", "w") as jar:
            jar.writestr("version.json", '{"id": "1.20.4"}')
        for flag_val in (False, True):
            target = tmp_path / f"imported-adv-{flag_val}"
            with (
                patch(
                    "app.core.config.ConfigFactory.global_settings",
                    return_value=AppSettings(advanced_mode_enabled=flag_val),
                ),
                patch(
                    "app.modules.server.application.commands.import_server.resolve_server_dir",
                    return_value=str(target),
                ),
            ):
                imp = await ImportServerHandler(EventBus()).handle(
                    ImportServerCommand(
                        name="imp-adv",
                        source_path=str(source),
                        minecraft_version="1.20.4",
                        mode="advanced",
                    )
                )
            assert imp.success is False
            assert imp.error_code == "CONFLICT"
            assert imp.details == {"mode": "advanced"}
            assert not target.exists()
            with pytest.raises(MCSError) as exc_imp:
                check_command_result(imp)
            assert exc_imp.value.http_status == 409

        # Simple create and import succeed even when flag is False
        simple_dir = tmp_path / "srv-simple"
        with (
            patch(
                "app.core.config.ConfigFactory.global_settings",
                return_value=AppSettings(advanced_mode_enabled=False),
            ),
            patch(
                "app.modules.server.application.services.jar_service.download_server_jar",
                new_callable=AsyncMock,
            ),
            patch(
                "app.modules.server.application.services.jar_service.resolve_server_dir",
                return_value=str(simple_dir),
            ),
        ):
            c_res = await CreateServerHandler(EventBus()).handle(
                CreateServerCommand(name="simple-create", minecraft_version="1.20.4")
            )
        assert c_res.success is True
        imp_target = tmp_path / "imported-simple"
        with (
            patch(
                "app.core.config.ConfigFactory.global_settings",
                return_value=AppSettings(advanced_mode_enabled=False),
            ),
            patch(
                "app.modules.server.application.commands.import_server.resolve_server_dir",
                return_value=str(imp_target),
            ),
        ):
            i_res = await ImportServerHandler(EventBus()).handle(
                ImportServerCommand(
                    name="simple-import",
                    source_path=str(source),
                    minecraft_version="1.20.4",
                    mode="simple",
                )
            )
        assert i_res.success is True

        async with database.session_factory() as session:
            repo = SQLServerRepository(session)
            assert (await repo.get(ServerId(c_res.data["server_id"]))).mode is ServerMode.SIMPLE
            assert (await repo.get(ServerId(i_res.data["server_id"]))).mode is ServerMode.SIMPLE
            names = {s.name for s in await repo.list()}
            assert "adv-fail" not in names and "imp-adv" not in names

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_create_explicit_advanced_bootstraps_git_and_unprotected_main(
        self, tmp_path: Path
    ) -> None:
        srv_dir = tmp_path / "srv-advanced-mode"
        host_state_dir = tmp_path / "host-state"
        with (
            patch(
                "app.core.config.ConfigFactory.global_settings",
                return_value=AppSettings(
                    advanced_mode_enabled=True,
                    host_state_dir=str(host_state_dir),
                    servers_data_dir=str(tmp_path / "servers"),
                ),
            ),
            patch(
                "app.modules.server.application.services.jar_service.download_server_jar",
                new_callable=AsyncMock,
            ),
            patch(
                "app.modules.server.application.services.jar_service.resolve_server_dir",
                return_value=str(srv_dir),
            ),
        ):
            result = await CreateServerHandler(EventBus()).handle(
                CreateServerCommand(
                    name="advanced-mode", minecraft_version="1.20.4", mode="advanced"
                )
            )
        assert result.success is True
        server_id = result.data["server_id"]

        assert (host_state_dir / "repos" / server_id / "repo.git").is_dir()
        main_wt = srv_dir / ".onx" / "worktrees" / "main"
        assert (main_wt / "server.properties").is_file()
        assert (main_wt / "onx-jars.lock.json").is_file()
        assert not (main_wt / "eula.txt").exists()

        async with database.session_factory() as session:
            loaded = await SQLServerRepository(session).get(ServerId(server_id))
            branch = await SQLVersioningRepository(session).get_branch_by_name(server_id, "main")
        assert loaded.mode is ServerMode.ADVANCED
        assert (
            branch is not None and branch.is_protected is False and branch.status.value == "active"
        )


class TestServerModePersistenceAndInit:
    @pytest.mark.asyncio
    async def test_mode_column_roundtrip_and_read_models(self) -> None:
        col = ServerModel.__table__.c.mode
        assert col.nullable is False
        assert (col.default.arg if col.default is not None else None) == "simple"

        simple_srv = _make_domain_server(name="persisted-simple")
        adv_srv = _make_domain_server(name="persisted-adv", mode=ServerMode.ADVANCED)
        async with database.session_factory() as session:
            repo = SQLServerRepository(session)
            await repo.save(simple_srv)
            await repo.save(adv_srv)
            await session.commit()

        async with database.session_factory() as session:
            repo = SQLServerRepository(session)
            assert (await repo.get(simple_srv.id)).mode is ServerMode.SIMPLE
            assert (await repo.get(adv_srv.id)).mode is ServerMode.ADVANCED

        assert ServerReadModel.from_domain(adv_srv).mode == "advanced"
        assert ServerDetailReadModel.from_domain(simple_srv).mode == "simple"

    @POSIX_ONLY
    def test_initialize_advanced_server_bootstrap_idempotency_and_secret_block(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout = _configure_host_env(tmp_path, monkeypatch)
        root = tmp_path / "server-init"
        root.mkdir()
        _write_file(root, "server.jar", b"PK\x03\x04paper-server")
        _write_file(root, "server.properties", "motd=Hello\nmax-players=20\n")
        _write_file(root, "config/app.yml", "enabled: true\n")
        _write_file(root, "eula.txt", "eula=true\n")
        _write_file(root, "libraries/vendor/lib.jar", b"PK\x03\x04library")
        _write_file(root, "world/level.dat", b"level")

        server = _make_domain_server(
            server_id="srv-adv-init",
            root=root,
            mode=ServerMode.ADVANCED,
            server_type=ServerType.PAPER,
        )
        first = initialize_advanced_server(server)
        assert first.server_id == "srv-adv-init"
        assert first.repository.status == "created"
        assert (first.files_count, first.cas_ingested) == (1, 1)
        assert len(first.repository.main_sha) == 40

        worktree = root / ".onx" / "worktrees" / "main"
        assert (layout.repos / "srv-adv-init" / "repo.git" / "HEAD").is_file()
        assert (worktree / "server.properties").is_file()
        assert (worktree / "config" / "app.yml").is_file()
        assert (worktree / "onx-jars.lock.json").is_file()
        assert (worktree / ".gitattributes").is_file()
        for excluded in ("server.jar", "eula.txt", "libraries", "world"):
            assert not (worktree / excluded).exists()
        assert not (root / "onx-jars.lock.json").exists()

        lockfile = LockfileService(layout).read("srv-adv-init")
        assert lockfile is not None and [i.path for i in lockfile.files] == ["server.jar"]

        second = initialize_advanced_server(server)
        assert second.repository.status == "already_initialized"
        assert second.repository.main_sha == first.repository.main_sha
        assert second.cas_ingested == 0

        # Secret file blocks before repository is created and never leaks secret value
        secret_root = tmp_path / "server-secret"
        secret_root.mkdir()
        _write_file(secret_root, "server.properties", "motd=Hello\n")
        _write_file(secret_root, "config/app.yml", f"bot-token: {GITHUB_PAT}\n")
        secret_srv = _make_domain_server(
            server_id="srv-adv-secret",
            root=secret_root,
            mode=ServerMode.ADVANCED,
            server_type=ServerType.PAPER,
        )
        with pytest.raises(SecretFileInGitForbiddenError) as exc_info:
            initialize_advanced_server(secret_srv)
        assert GITHUB_PAT not in str(exc_info.value)
        assert not (layout.repos / "srv-adv-secret" / "repo.git").exists()
        assert not (secret_root / ".onx" / "worktrees" / "main").exists()

    def test_initialize_advanced_rejects_simple_and_non_posix(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout = _configure_host_env(tmp_path, monkeypatch)
        root = tmp_path / "server-simple"
        root.mkdir()
        simple = _make_domain_server(server_id="srv-init-simple", root=root, mode=ServerMode.SIMPLE)
        with pytest.raises(ValidationError):
            initialize_advanced_server(simple)

        adv = _make_domain_server(server_id="srv-init-nt", root=root, mode=ServerMode.ADVANCED)
        monkeypatch.setattr(os, "name", "nt")
        with pytest.raises(CasUnsupportedPlatformError, match="POSIX"):
            initialize_advanced_server(adv)
        assert not (layout.repos / "srv-init-nt" / "repo.git").exists()


_CMD_MODULE_ROOT = "app.modules.versioning.application.commands"
_CMD_GUARD_SERVER_ID = "srv-mode-gate-cmd"


def _build_guard_cmd(module_name: str, class_name: str, **fields: Any) -> Any:
    mod = importlib.import_module(f"{_CMD_MODULE_ROOT}.{module_name}")
    return getattr(mod, class_name)(server_id=_CMD_GUARD_SERVER_ID, **fields)


_MODE_GUARD_COMMAND_CASES: list[tuple[str, str, Any]] = [
    (
        "archive_branch",
        "ArchiveBranchHandler",
        lambda: _build_guard_cmd("archive_branch", "ArchiveBranchCommand", name="main"),
    ),
    (
        "auto_commit_live_changes",
        "AutoCommitLiveChangesHandler",
        lambda: _build_guard_cmd(
            "auto_commit_live_changes", "AutoCommitLiveChangesCommand", branch="main"
        ),
    ),
    (
        "branch_protection",
        "SetBranchProtectionHandler",
        lambda: _build_guard_cmd(
            "branch_protection", "SetBranchProtectionCommand", branch_name="main"
        ),
    ),
    (
        "branch_protection",
        "RemoveBranchProtectionHandler",
        lambda: _build_guard_cmd(
            "branch_protection", "RemoveBranchProtectionCommand", branch_name="main"
        ),
    ),
    (
        "confirm_import_review",
        "ConfirmImportReviewHandler",
        lambda: _build_guard_cmd(
            "confirm_import_review", "ConfirmImportReviewCommand", review_id="rev-1"
        ),
    ),
    (
        "create_branch",
        "CreateBranchHandler",
        lambda: _build_guard_cmd("create_branch", "CreateBranchCommand", name="feature"),
    ),
    (
        "create_commit",
        "CreateCommitHandler",
        lambda: _build_guard_cmd("create_commit", "CreateCommitCommand", message="m"),
    ),
    (
        "create_materialization",
        "CreateMaterializationHandler",
        lambda: _build_guard_cmd(
            "create_materialization",
            "CreateMaterializationCommand",
            revision_type="commit",
            ref="c1",
        ),
    ),
    (
        "create_tag",
        "CreateTagHandler",
        lambda: _build_guard_cmd("create_tag", "CreateTagCommand", name="v1", commit_id="c1"),
    ),
    (
        "dismiss_import_review",
        "DismissImportReviewHandler",
        lambda: _build_guard_cmd(
            "dismiss_import_review", "DismissImportReviewCommand", review_id="rev-1"
        ),
    ),
    (
        "merge_commits",
        "MergeCommitsHandler",
        lambda: _build_guard_cmd(
            "merge_commits",
            "MergeCommitsCommand",
            target_branch_name="main",
            parent_commit_ids=["c1"],
            message="m",
        ),
    ),
    (
        "remove_materialization",
        "RemoveMaterializationHandler",
        lambda: _build_guard_cmd(
            "remove_materialization", "RemoveMaterializationCommand", materialization_id="mat-1"
        ),
    ),
    (
        "revert_import_review",
        "RevertImportReviewHandler",
        lambda: _build_guard_cmd(
            "revert_import_review", "RevertImportReviewCommand", review_id="rev-1"
        ),
    ),
    (
        "set_materialization_edit_mode",
        "SetMaterializationEditModeHandler",
        lambda: _build_guard_cmd(
            "set_materialization_edit_mode",
            "SetMaterializationEditModeCommand",
            materialization_id="mat-1",
            enabled=True,
        ),
    ),
    (
        "write_materialized_file",
        "WriteMaterializedFileHandler",
        lambda: _build_guard_cmd(
            "write_materialized_file",
            "WriteMaterializedFileCommand",
            materialization_id="mat-1",
            path="a.txt",
            content="x",
        ),
    ),
]


class TestModeGuardFailClosedAndCommandInvariants:
    @staticmethod
    def _stub_server(server_id: str, mode: ServerMode) -> Server:
        srv = object.__new__(Server)
        srv._id = ServerId(server_id)
        srv._mode = mode
        return srv

    @pytest.mark.asyncio
    async def test_ensure_versioning_allowed_fail_closed_contracts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mock_session = AsyncMock()
        mock_repo = AsyncMock()
        adv = self._stub_server("srv-1", ServerMode.ADVANCED)
        simple = self._stub_server("srv-simple", ServerMode.SIMPLE)

        # No source or multiple sources -> GuardConfigurationError (maps to 500)
        with pytest.raises(GuardConfigurationError):
            await ensure_versioning_allowed("srv-1")
        with pytest.raises(GuardConfigurationError):
            await ensure_versioning_allowed(adv, session=mock_session)
        with pytest.raises(GuardConfigurationError):
            await ensure_versioning_allowed("srv-1", server_repo=mock_repo, session=mock_session)

        with pytest.raises(MCSError) as exc_500:
            check_command_result(
                CommandResult(
                    success=False,
                    error="Mode guard misconfigured",
                    error_code="GUARD_CONFIGURATION_ERROR",
                )
            )
        assert (exc_500.value.http_status, exc_500.value.code) == (500, "GUARD_CONFIGURATION_ERROR")

        # Direct aggregate checks
        with pytest.raises(ServerModeVersioningDisabledError):
            await ensure_versioning_allowed(simple)
        await ensure_versioning_allowed(adv)

        # Repo missing / ServerNotFoundError -> NotFoundError
        mock_repo.get.return_value = None
        with pytest.raises(NotFoundError, match="Server 'srv-missing' not found"):
            await ensure_versioning_allowed("srv-missing", server_repo=mock_repo)
        mock_repo.get.side_effect = ServerNotFoundError("Server not found")
        with pytest.raises(NotFoundError, match="Server 'srv-missing' not found"):
            await ensure_versioning_allowed("srv-missing", server_repo=mock_repo)

        # Unrelated exceptions propagate verbatim without masking as NotFoundError
        for exc_cls, msg in (
            (RuntimeError, "database connection failed"),
            (Exception, "record not found in storage"),
            (RuntimeError, "table servers not found"),
        ):
            repo_err = AsyncMock()
            repo_err.get.side_effect = exc_cls(msg)
            with pytest.raises(exc_cls) as ei:
                await ensure_versioning_allowed("srv-err", server_repo=repo_err)
            assert not isinstance(ei.value, NotFoundError) and str(ei.value) == msg

        # Injected repo never touches global database._session_factory
        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("Global database.session_factory was invoked unexpectedly")

        monkeypatch.setattr(database, "_session_factory", _boom)
        good_repo = AsyncMock()
        good_repo.get.return_value = adv
        await ensure_versioning_allowed("srv-1", server_repo=good_repo)

    @pytest.mark.asyncio
    async def test_all_versioning_commands_block_simple_servers(self) -> None:
        await seed_server(_CMD_GUARD_SERVER_ID, "simple-cmd", None, mode="simple")

        class _SimpleRepo:
            async def get(self, server_id: Any) -> SimpleNamespace:
                return SimpleNamespace(id=str(server_id), mode="simple")

        for module_name, handler_name, command_factory in _MODE_GUARD_COMMAND_CASES:
            mod = importlib.import_module(f"{_CMD_MODULE_ROOT}.{module_name}")
            handler = getattr(mod, handler_name)(server_repo=_SimpleRepo())
            with pytest.raises(ServerModeVersioningDisabledError):
                await handler.handle(command_factory())

    @pytest.mark.asyncio
    async def test_all_versioning_commands_satisfy_i15_single_session_and_i16_guard_first(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        base_factory = database._session_factory
        assert base_factory is not None

        for module_name, handler_name, command_factory in _MODE_GUARD_COMMAND_CASES:
            mod = importlib.import_module(f"{_CMD_MODULE_ROOT}.{module_name}")
            handler = getattr(mod, handler_name)()

            created_sessions: list[Any] = []
            guard_sessions: list[Any] = []
            order: list[str] = []

            def _counting_factory(
                *args: Any,
                _sessions: list[Any] = created_sessions,
                **kwargs: Any,
            ) -> Any:
                s = base_factory(*args, **kwargs)
                _sessions.append(s)
                return s

            async def _spy_guard(
                _srv: Any,
                *,
                _gs: list[Any] = guard_sessions,
                _ord: list[str] = order,
                **kwargs: Any,
            ) -> None:
                _gs.append(kwargs.get("session"))
                _ord.append("guard")

            async def _spy_execute(
                *_args: Any, _ord: list[str] = order, **_kwargs: Any
            ) -> CommandResult:
                _ord.append("_execute")
                return CommandResult(success=True)

            monkeypatch.setattr(database, "_session_factory", _counting_factory)
            monkeypatch.setattr(mode_guard_module, "ensure_versioning_allowed", _spy_guard)
            monkeypatch.setattr(handler, "_execute", _spy_execute)

            res = await handler.handle(command_factory())
            assert res.success is True, handler_name
            assert len(created_sessions) == 1, f"{handler_name} opened {len(created_sessions)}"
            assert len(guard_sessions) == 1 and guard_sessions[0] is created_sessions[0]
            assert order == ["guard", "_execute"], f"{handler_name} order={order}"


_VERSIONING_ROUTES: list[tuple[str, str, dict[str, Any] | None]] = [
    ("GET", "/branches", None),
    ("POST", "/branches", {"name": "feature"}),
    ("POST", "/branches/main/archive", {}),
    ("GET", "/branches/main/protection", None),
    ("PUT", "/branches/main/protection", {"policy": {}}),
    ("DELETE", "/branches/main/protection", None),
    ("GET", "/branches/main/history", None),
    ("GET", "/commits", None),
    ("GET", "/commits/diff", None),
    ("POST", "/commits", {"message": "m", "branch_name": "main"}),
    ("POST", "/commits/merge", {"target_branch_name": "main", "message": "m"}),
    ("POST", "/tags", {"name": "v1", "commit_id": "c1"}),
    ("GET", "/tags", None),
    ("GET", "/tags/v1", None),
    ("GET", "/settings", None),
    ("PUT", "/settings", {}),
    ("GET", "/preflight", None),
    ("POST", "/materializations", {"revision_type": "commit", "ref": "c1"}),
    ("GET", "/materializations", None),
    ("GET", "/materializations/mat-1/tree", None),
    ("GET", "/materializations/mat-1/files", None),
    ("POST", "/materializations/mat-1/edit-mode", {"enabled": True}),
    ("PUT", "/materializations/mat-1/files", {"path": "a.txt", "content": "x"}),
    ("DELETE", "/materializations/mat-1", None),
    ("POST", "/import-review/scan", {}),
    ("POST", "/import-review/auto-commit", {}),
    ("POST", "/import-review/rev-1/confirm", {}),
    ("POST", "/import-review/rev-1/dismiss", {}),
    ("POST", "/import-review/rev-1/revert", {}),
    ("GET", "/refresh", None),
    ("POST", "/refresh", {}),
    ("POST", "/rollback", {}),
    ("POST", "/upgrade/confirm", {}),
    ("POST", "/refresh/release-pins", {}),
    ("GET", "/class-c/snapshots", None),
    ("POST", "/class-c/snapshots", {}),
    ("POST", "/class-c/snapshots/snap-1/restore", {}),
    ("DELETE", "/class-c/snapshots/snap-1", None),
    ("GET", "/class-c/dynamic", None),
    ("POST", "/class-c/dynamic/reset", {"path": "a.yml"}),
    ("GET", "/secrets", None),
    (
        "POST",
        "/secrets/extract",
        {"branch": "feat", "path": "config/a.yml", "key_name": "K", "secret_value": "v"},
    ),
    ("DELETE", "/secrets/K", None),
    ("GET", "/data-templates", None),
    ("POST", "/data-templates", {"name": "tmpl-1"}),
    ("DELETE", "/data-templates/tmpl-1", None),
    ("POST", "/branches/feat/port-set/allocate", {}),
    ("PUT", "/branches/feat/port-set", {"game_port": 25610, "rcon_port": 25611}),
    ("GET", "/branches/feat/runtime", None),
    ("POST", "/branches/feat/run", {}),
    ("POST", "/branches/feat/stop", {}),
    ("POST", "/branches/feat/save-data-template", {"name": "tmpl-1"}),
    ("GET", "/branches/feat/console", None),
    ("POST", "/branches/feat/console/command", {"command": "list"}),
    ("GET", "/github", None),
    ("POST", "/github/deploy-key/generate", {}),
    (
        "POST",
        "/github/connect",
        {
            "remote_url": "https://github.com/octo/repo.git",
            "auth_method": "pat",
            "credential_secret": "ghp_dummy_token_1234",
        },
    ),
    ("POST", "/github/credentials/rotate", {"enable_webhook": False}),
    ("DELETE", "/github", None),
    ("POST", "/github/fetch", {}),
    ("POST", "/github/push", {"branch_name": "main"}),
    ("GET", "/github/webhooks/deliveries", None),
    ("POST", "/github/webhooks/deliveries/del-1/redeliver", {}),
]

_NON_POSIX_CHECK_ROUTES: list[tuple[str, str, dict[str, Any] | None]] = [
    ("GET", "/branches", None),
    ("POST", "/branches", {"name": "feature"}),
    ("GET", "/preflight", None),
    ("GET", "/data-templates", None),
    ("POST", "/data-templates", {"name": "tmpl-1"}),
    ("DELETE", "/data-templates/tmpl-1", None),
    ("POST", "/branches/feat/port-set/allocate", {}),
    ("PUT", "/branches/feat/port-set", {"game_port": 25610, "rcon_port": 25611}),
    ("GET", "/branches/feat/runtime", None),
    ("POST", "/branches/feat/run", {}),
    ("POST", "/branches/feat/stop", {}),
    ("POST", "/branches/feat/save-data-template", {"name": "tmpl-1"}),
    ("GET", "/branches/feat/console", None),
    ("POST", "/branches/feat/console/command", {"command": "list"}),
    ("GET", "/github", None),
    ("POST", "/github/deploy-key/generate", {}),
    (
        "POST",
        "/github/connect",
        {
            "remote_url": "https://github.com/octo/repo.git",
            "auth_method": "pat",
            "credential_secret": "ghp_dummy_token_1234",
        },
    ),
    ("POST", "/github/credentials/rotate", {"enable_webhook": False}),
    ("DELETE", "/github", None),
    ("POST", "/github/fetch", {}),
    ("POST", "/github/push", {"branch_name": "main"}),
    ("GET", "/github/webhooks/deliveries", None),
    ("POST", "/github/webhooks/deliveries/del-1/redeliver", {}),
]

_LIVE_STATE_ROUTES: list[tuple[str, str, dict[str, Any] | None]] = [
    ("GET", "/live-state", None),
    ("GET", "/live-state/content?path=/whitelist.json", None),
    ("PUT", "/live-state/content", {"path": "/whitelist.json", "content": "x"}),
]


class TestHttpServerModeGuardsAndOrdering:
    @pytest.mark.asyncio
    async def test_guard_ordering_unauthenticated_401_missing_404_simple_409_precedence(
        self,
    ) -> None:
        app, _, _, _ = build_test_app()
        await seed_server("srv-ord-simple", "simple", None, mode="simple")
        await seed_server("srv-ord-adv", "adv", None, mode="advanced")

        async with open_test_client(app) as client:
            # 1. Unauthenticated cannot distinguish missing vs simple vs advanced
            for sid in ("srv-ord-missing", "srv-ord-simple", "srv-ord-adv"):
                for method, suffix, body in (
                    ("GET", "/versioning/branches", None),
                    ("POST", "/versioning/branches", {"name": "feat"}),
                    ("GET", "", None),
                ):
                    r = await client.request(method, f"/api/v1/servers/{sid}{suffix}", json=body)
                    assert r.status_code == 401
                    assert r.json().get("error_code") == "AUTHENTICATION_ERROR"

            # 2. Authenticated non-owner: simple -> 409, advanced -> not 409 on POSIX, 404 missing
            headers = await seed_principal_api_key(
                "usr-ord",
                role="server_admin",
                permissions=["server:read", "server:version:read", "server:version:commit"],
            )
            r_sr = await client.get(
                "/api/v1/servers/srv-ord-simple/versioning/branches", headers=headers
            )
            assert (
                r_sr.status_code == 409
                and r_sr.json().get("code") == "SERVER_MODE_VERSIONING_DISABLED"
            )

            r_sm = await client.post(
                "/api/v1/servers/srv-ord-simple/versioning/branches",
                headers=headers,
                json={"name": "feature-test"},
            )
            assert (
                r_sm.status_code == 409
                and r_sm.json().get("code") == "SERVER_MODE_VERSIONING_DISABLED"
            )

            r_ar = await client.get(
                "/api/v1/servers/srv-ord-adv/versioning/branches", headers=headers
            )
            r_am = await client.post(
                "/api/v1/servers/srv-ord-adv/versioning/branches",
                headers=headers,
                json={"name": "feature-test"},
            )
            if os.name == "posix":
                assert r_ar.status_code != 409 and r_am.status_code != 409
            else:
                assert r_ar.status_code == 409 and r_am.status_code == 409

            r_nonv = await client.get("/api/v1/servers/srv-ord-simple", headers=headers)
            assert r_nonv.status_code not in (401, 409)

            assert (
                await client.get(
                    "/api/v1/servers/srv-ord-missing/versioning/branches", headers=headers
                )
            ).status_code == 404
            assert (
                await client.get("/api/v1/servers/srv-ord-missing", headers=headers)
            ).status_code == 404

            # 3. Mode guard runs before body validation (409, not 422)
            admin_hdr = await seed_principal_api_key(
                "usr-ord-admin", role="admin", permissions=["admin:full"]
            )
            for invalid_body in ({}, {"name": 123}):
                r_bad = await client.post(
                    "/api/v1/servers/srv-ord-simple/versioning/branches",
                    headers=admin_hdr,
                    json=invalid_body,
                )
                assert r_bad.status_code == 409
                assert r_bad.json().get("code") == "SERVER_MODE_VERSIONING_DISABLED"

            # 4. Mode guard runs before route permission check (409, not 403)
            ro_hdr = await seed_principal_api_key(
                "usr-ord-ro", role="viewer", permissions=["server:version:read"]
            )
            r_perm = await client.post(
                "/api/v1/servers/srv-ord-simple/versioning/branches",
                headers=ro_hdr,
                json={"name": "feature-branch"},
            )
            assert r_perm.status_code == 409
            assert r_perm.json().get("code") == "SERVER_MODE_VERSIONING_DISABLED"

    @pytest.mark.asyncio
    async def test_all_versioning_and_live_state_routes_blocked_on_simple_server(self) -> None:
        app, _, _, _ = build_test_app()
        sid = "srv-mode-gate-simple"
        await seed_server(sid, "mode-gate", None, mode="simple")
        headers = await seed_principal_api_key("usr-mg", role="admin", permissions=["admin:full"])

        async with open_test_client(app) as client:
            for method, suffix, body in _VERSIONING_ROUTES:
                resp = await client.request(
                    method,
                    f"/api/v1/servers/{sid}/versioning{suffix}",
                    headers=headers,
                    json=body,
                )
                payload = resp.json() if resp.content else {}
                assert resp.status_code == 409, f"{method} {suffix} -> {resp.status_code}"
                assert payload.get("code") == "SERVER_MODE_VERSIONING_DISABLED", (
                    f"{method} {suffix}"
                )

            for method, suffix, body in _LIVE_STATE_ROUTES:
                resp = await client.request(
                    method,
                    f"/api/v1/servers/{sid}/files{suffix}",
                    headers=headers,
                    json=body,
                )
                payload = resp.json() if resp.content else {}
                assert resp.status_code == 409, f"{method} {suffix} -> {resp.status_code}"
                assert payload.get("code") in {
                    "SERVER_MODE_VERSIONING_DISABLED",
                    "VERSIONING_REQUIRES_ADVANCED_MODE",
                    "ADVANCED_MODE_DISABLED",
                }

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_all_versioning_routes_pass_mode_guard_on_advanced_server(self) -> None:
        app, _, _, _ = build_test_app()
        sid = "srv-mode-gate-adv"
        await seed_server(sid, "mode-gate-adv", None, mode="advanced")
        headers = await seed_principal_api_key("usr-mg", role="admin", permissions=["admin:full"])

        async with open_test_client(app) as client:
            for method, suffix, body in _VERSIONING_ROUTES:
                resp = await client.request(
                    method,
                    f"/api/v1/servers/{sid}/versioning{suffix}",
                    headers=headers,
                    json=body,
                )
                try:
                    payload = resp.json()
                except ValueError:
                    payload = {}
                assert not (
                    resp.status_code == 409
                    and payload.get("code") == "SERVER_MODE_VERSIONING_DISABLED"
                ), f"{method} {suffix} unexpectedly blocked by mode guard"

    @pytest.mark.asyncio
    async def test_advanced_routes_fail_closed_on_non_posix_and_missing_keeps_404(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, _, _, _ = build_test_app()
        sid = "srv-mode-gate-nt"
        await seed_server(sid, "mode-gate-nt", None, mode="advanced")
        headers = await seed_principal_api_key("usr-mg", role="admin", permissions=["admin:full"])
        monkeypatch.setattr(os, "name", "nt")

        async with open_test_client(app) as client:
            for method, suffix, body in _NON_POSIX_CHECK_ROUTES:
                resp = await client.request(
                    method,
                    f"/api/v1/servers/{sid}/versioning{suffix}",
                    headers=headers,
                    json=body,
                )
                payload = resp.json()
                assert resp.status_code == 409, f"{method} {suffix}"
                assert payload.get("code") == "SERVER_MODE_VERSIONING_DISABLED"
                assert "non-POSIX" in payload.get("message", "")

            r_missing = await client.get(
                "/api/v1/servers/srv-nonexistent/versioning/branches", headers=headers
            )
            assert r_missing.status_code == 404
            assert r_missing.json().get("code") == "NOT_FOUND"

    @pytest.mark.asyncio
    async def test_public_github_webhook_rejects_unauth_forged_simple_and_non_post(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure_host_env(tmp_path, monkeypatch, kek="22" * 32)
        app, _, _, _ = build_test_app()
        sid = "srv-webhook-guard"
        await seed_server(sid, "wh", None, mode="simple")
        forged = "sha256=" + "0" * 64

        async with open_test_client(app) as client:
            for target_sid, sig in ((sid, None), (sid, forged), ("missing-srv-id", forged)):
                hdrs = {"X-GitHub-Delivery": "guard-delivery", "X-GitHub-Event": "push"}
                if sig is not None:
                    hdrs["X-Hub-Signature-256"] = sig
                resp = await client.post(
                    f"/api/v1/webhooks/github/{target_sid}",
                    json={"ref": "refs/heads/main", "before": "a" * 40, "after": "b" * 40},
                    headers=hdrs,
                )
                assert resp.status_code == 401
                assert resp.json().get("code") == "GITHUB_WEBHOOK_SIGNATURE_INVALID"

            get_resp = await client.get(f"/api/v1/webhooks/github/{sid}")
            assert get_resp.status_code == 401
            assert get_resp.json().get("error_code") == "AUTHENTICATION_ERROR"


class _StubConversionService:
    def __init__(
        self, *, result: ConversionResult | None = None, error: Exception | None = None
    ) -> None:
        self.result = result
        self.error = error
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def apply_previewed(
        self, server_id: str, direction: str, selection: Any, **kwargs: Any
    ) -> ConversionResult:
        self.calls.append((server_id, {"direction": direction, "selection": selection, **kwargs}))
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result

    async def convert_simple_to_advanced(self, server_id: str, **kwargs: Any) -> ConversionResult:
        self.calls.append((server_id, kwargs))
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result

    async def convert_advanced_to_simple(self, server_id: str, **kwargs: Any) -> ConversionResult:
        self.calls.append((server_id, kwargs))
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result


@POSIX_ONLY
class TestModeConversionServiceAndApi:
    @staticmethod
    def _activity_bus() -> EventBus:
        bus = EventBus()
        sub = ActivityEventSubscriber(SQLActivityRepository())
        bus.subscribe("ServerConvertedToAdvancedEvent", sub)
        bus.subscribe("ServerConvertedToSimpleEvent", sub)
        return bus

    @staticmethod
    async def _prepare_advanced(
        layout: HostStateLayout, server_id: str, root: Path, *, port: int = 25566
    ) -> LockfileV21:
        _write_server_tree(root)
        await _seed_rich_server(server_id, root, mode="simple", status="stopped", port=port)
        adoption = await ensure_simple_baseline_lockfile(server_id)
        assert adoption.status in {"created", "already_present"}
        lockfile = LockfileService(layout).read(server_id)
        assert lockfile is not None
        GitRepositoryService(layout).initialize(server_id, root, lockfile)
        async with database.session_factory() as session:
            model = await session.get(ServerModel, server_id)
            assert model is not None
            cast(Any, model).mode = "advanced"
            await session.commit()
        return lockfile

    @pytest.mark.asyncio
    async def test_simple_to_advanced_in_place_persists_safety_triad_and_activity(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout = _configure_host_env(tmp_path, monkeypatch)
        sid = "srv-p72-simple"
        root = tmp_path / "servers" / sid
        _write_server_tree(root)
        await _seed_rich_server(sid, root, mode="simple", status="stopped", port=25567)
        original_tree = _tree_snapshot(root)

        result = await ConversionService(layout).convert_simple_to_advanced(
            sid, event_bus=self._activity_bus(), actor_id="usr-p72", actor_type="user"
        )
        assert (result.server_id, result.from_mode, result.to_mode, result.new_server_id) == (
            sid,
            "simple",
            "advanced",
            None,
        )
        assert result.backup_id and result.class_c_snapshot_id and result.details["main_commit_sha"]

        async with database.session_factory() as session:
            row = cast(Any, await session.get(ServerModel, sid))
            backup = await SQLBackupRepository(session).get_job(BackupJobId(result.backup_id))
            snapshot = cast(Any, await session.get(ClassCSnapshotModel, result.class_c_snapshot_id))

        assert row.mode == "advanced" and row.port == 25567
        assert backup.status is BackupStatus.COMPLETED and backup.pinned is False
        assert backup.tier is BackupTier.TIER_1 and bool(backup.storage_path)
        assert snapshot is not None and snapshot.server_id == sid and bool(snapshot.pinned) is False

        lockfile = LockfileService(layout).read(sid)
        assert lockfile is not None
        jar_entries = [e for e in lockfile.files if e.path == "server.jar"]
        assert len(jar_entries) == 1 and ArtifactCas(layout.cas).has(jar_entries[0].sha256)
        assert (root / "server.jar").read_bytes() == b"fake-server-jar"

        worktree = root / ".onx" / "worktrees" / "main"
        assert (layout.repo_dir(sid) / "repo.git").is_dir()
        assert (worktree / "onx-jars.lock.json").is_file()
        assert (worktree / ".gitattributes").is_file()
        assert (worktree / "server.properties").is_file()
        assert not list(root.parent.glob(".onx-scratch-*"))
        after_tree = _tree_snapshot(root)
        for relpath, digest in original_tree.items():
            assert after_tree.get(relpath) == digest

        logs, _ = await SQLActivityRepository().list_by_server(sid, limit=20)
        adv_logs = [e for e in logs if e.event_type == "server.converted.to_advanced"]
        assert len(adv_logs) == 1 and adv_logs[0].actor_id == "usr-p72"

    @pytest.mark.asyncio
    async def test_simple_to_advanced_validation_and_platform_guards(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout = _configure_host_env(tmp_path, monkeypatch)
        service = ConversionService(layout)

        with pytest.raises(ConversionError) as exc_404:
            await service.convert_simple_to_advanced("srv-does-not-exist")
        assert (exc_404.value.http_status, exc_404.value.code) == (404, "NOT_FOUND")

        adv_root = tmp_path / "servers" / "srv-already-adv"
        _write_server_tree(adv_root)
        await _seed_rich_server("srv-already-adv", adv_root, mode="advanced", status="stopped")
        with pytest.raises(ConversionError) as exc_409:
            await service.convert_simple_to_advanced("srv-already-adv")
        assert exc_409.value.http_status == 409

        run_root = tmp_path / "servers" / "srv-running"
        _write_server_tree(run_root)
        await _seed_rich_server("srv-running", run_root, mode="simple", status="running")
        with pytest.raises(ConflictError):
            await service.convert_simple_to_advanced("srv-running")

        monkeypatch.setattr(os, "name", "nt")
        with pytest.raises(CasUnsupportedPlatformError) as exc_501:
            await service.convert_simple_to_advanced("srv-running")
        assert exc_501.value.http_status == 501

    @pytest.mark.asyncio
    async def test_simple_to_advanced_rollback_semantics_secret_tier1_export_and_preexisting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout = _configure_host_env(tmp_path, monkeypatch)
        service = ConversionService(layout)

        # 1. Secret guard rolls back repo/worktree while preserving backups & source
        sid_sec = "srv-conv-sec"
        root_sec = tmp_path / "servers" / sid_sec
        _write_server_tree(root_sec, include_secret=True)
        await _seed_rich_server(sid_sec, root_sec, mode="simple", status="stopped")
        orig_sec = _tree_snapshot(root_sec)

        with pytest.raises(SecretFileInGitForbiddenError):
            await service.convert_simple_to_advanced(sid_sec)

        assert not (layout.repo_dir(sid_sec) / "repo.git").exists()
        assert not (root_sec / ".onx" / "worktrees" / "main").exists()
        assert _tree_snapshot(root_sec) == orig_sec
        async with database.session_factory() as session:
            row = cast(Any, await session.get(ServerModel, sid_sec))
            jobs = await SQLBackupRepository(session).list_jobs(
                ServerId(sid_sec), tier=BackupTier.TIER_1
            )
            snaps = (
                (
                    await session.execute(
                        select(ClassCSnapshotModel).where(ClassCSnapshotModel.server_id == sid_sec)
                    )
                )
                .scalars()
                .all()
            )
        assert row.mode == "simple"
        assert (
            len(jobs) == 1 and jobs[0].status is BackupStatus.COMPLETED and jobs[0].pinned is False
        )
        assert len(snaps) == 1 and bool(snaps[0].pinned) is False

        # 2. Tier-1 snapshot failure marks job FAILED and keeps mode simple
        sid_t1 = "srv-conv-t1"
        root_t1 = tmp_path / "servers" / sid_t1
        _write_server_tree(root_t1)
        await _seed_rich_server(sid_t1, root_t1, mode="simple", status="stopped")

        async def _fail_t1(*_args: Any, **_kwargs: Any) -> Any:
            raise OSError("snapshot failed")

        with monkeypatch.context() as mp:
            mp.setattr(
                "app.modules.versioning.application.refresh_orchestrator"
                ".Tier1BackupServiceAdapter.create_pinned_backup",
                _fail_t1,
            )
            with pytest.raises(OSError, match="snapshot failed"):
                await service.convert_simple_to_advanced(sid_t1)
        assert not (layout.repo_dir(sid_t1) / "repo.git").exists()

        # 3. Mid-conversion clean export failure removes newly created repo/worktree
        sid_exp = "srv-conv-exp"
        root_exp = tmp_path / "servers" / sid_exp
        _write_server_tree(root_exp)
        await _seed_rich_server(sid_exp, root_exp, mode="simple", status="stopped")
        orig_exp = _tree_snapshot(root_exp)

        def _boom(*_args: Any, **_kwargs: Any) -> None:
            raise OSError("clean export failed")

        with monkeypatch.context() as mp:
            mp.setattr(CleanExportService, "export", _boom)
            with pytest.raises(OSError, match="clean export failed"):
                await service.convert_simple_to_advanced(sid_exp)
        assert not (layout.repo_dir(sid_exp) / "repo.git").exists()
        assert not (root_exp / ".onx" / "worktrees" / "main").exists()
        assert _tree_snapshot(root_exp) == orig_exp

        # 4. Retry failure preserves pre-existing repo/worktree
        sid_pre = "srv-conv-pre"
        root_pre = tmp_path / "servers" / sid_pre
        _write_server_tree(root_pre)
        await _seed_rich_server(sid_pre, root_pre, mode="simple", status="stopped")
        await ensure_simple_baseline_lockfile(sid_pre)
        lf = LockfileService(layout).read(sid_pre)
        assert lf is not None
        GitRepositoryService(layout).initialize(sid_pre, root_pre, lf)

        with monkeypatch.context() as mp:
            mp.setattr(CleanExportService, "export", _boom)
            with pytest.raises(OSError, match="clean export failed"):
                await service.convert_simple_to_advanced(sid_pre)
        assert (layout.repo_dir(sid_pre) / "repo.git").is_dir()
        assert (root_pre / ".onx" / "worktrees" / "main").is_dir()

    @pytest.mark.asyncio
    async def test_advanced_to_simple_clone_guards_and_orphan_cleanup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout = _configure_host_env(tmp_path, monkeypatch)
        service = ConversionService(layout)
        adv_id = "srv-p72-adv"
        copy_id = "srv-p72-copy"
        source_root = tmp_path / "servers" / adv_id
        lockfile = await self._prepare_advanced(layout, adv_id, source_root, port=25566)
        source_tree = _tree_snapshot(source_root)

        result = await service.convert_advanced_to_simple(
            adv_id,
            new_server_id=copy_id,
            new_name="Copy of Advanced",
            new_port=25570,
            event_bus=self._activity_bus(),
            actor_id="usr-p72",
            actor_type="user",
        )
        assert (result.from_mode, result.to_mode, result.new_server_id) == (
            "advanced",
            "simple",
            copy_id,
        )
        new_root = tmp_path / "servers" / copy_id
        assert (new_root / "server.jar").read_bytes() == b"fake-server-jar"
        assert (new_root / "ops.json").read_text(encoding="utf-8") == '["alice"]'
        assert (new_root / "world" / "level.dat").read_bytes() == b"level-data"
        assert not (new_root / ".git").exists() and not (new_root / ".onx").exists()
        assert LockfileService(layout).path_for(copy_id).is_file()
        assert (new_root / ".onx-manager" / "onx-jars.lock.json").read_bytes() == dump_lockfile(
            lockfile
        )
        assert _tree_snapshot(source_root) == source_tree

        async with database.session_factory() as session:
            new_row = cast(Any, await session.get(ServerModel, copy_id))
        assert new_row.mode == "simple" and new_row.status == "stopped" and new_row.port == 25570
        assert new_row.deployment_pid is None and new_row.external_id is None

        logs, _ = await SQLActivityRepository().list_by_server(adv_id, limit=20)
        assert [e.event_type for e in logs if e.event_type == "server.converted.to_simple"] == [
            "server.converted.to_simple"
        ]

        # Rejects simple source (409), existing target root, missing repo (GitRepositoryStateError)
        with pytest.raises(ConversionError) as exc_s:
            await service.convert_advanced_to_simple(copy_id)
        assert exc_s.value.http_status == 409

        existing = tmp_path / "servers" / "srv-existing-target"
        existing.mkdir(parents=True)
        with pytest.raises(ConflictError):
            await service.convert_advanced_to_simple(adv_id, new_server_id="srv-existing-target")

        no_repo_root = tmp_path / "servers" / "srv-adv-norepo"
        _write_server_tree(no_repo_root)
        await _seed_rich_server("srv-adv-norepo", no_repo_root, mode="advanced", status="stopped")
        with pytest.raises(GitRepositoryStateError):
            await service.convert_advanced_to_simple("srv-adv-norepo", new_server_id="srv-nr-copy")

        # Copy failure cleans up all orphans and preserves source
        real_copy2 = shutil.copy2

        def _failing_copy2(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
            if Path(dst).name == "ops.json":
                raise PermissionError("copy denied")
            return real_copy2(src, dst, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(conversion_service_module.shutil, "copy2", _failing_copy2)
            with pytest.raises(PermissionError, match="copy denied"):
                await service.convert_advanced_to_simple(
                    adv_id, new_server_id="srv-copy-fail", new_name="Copy Fail"
                )
        assert not (tmp_path / "servers" / "srv-copy-fail").exists()
        assert not LockfileService(layout).path_for("srv-copy-fail").exists()
        assert not layout.server_meta_dir("srv-copy-fail").exists()
        async with database.session_factory() as session:
            assert await session.get(ServerModel, "srv-copy-fail") is None
        assert _tree_snapshot(source_root) == source_tree

    @pytest.mark.asyncio
    async def test_conversion_activity_wiring_and_http_rbac_and_error_mapping(
        self, tmp_path: Path
    ) -> None:
        # Registration subscribes both conversion events & subscriber persists labels
        _, _, bus = _fresh_buses()
        assert {"ServerConvertedToAdvancedEvent", "ServerConvertedToSimpleEvent"} <= set(
            bus._subscribers
        )
        await bus.publish(
            ServerConvertedToAdvancedEvent(
                ServerId("srv-ev-adv"),
                main_commit_sha="a" * 40,
                backup_id="b1",
                class_c_snapshot_id="c1",
                actor_id="usr-ev",
                actor_type="user",
            )
        )
        await bus.publish(
            ServerConvertedToSimpleEvent(
                ServerId("srv-ev-smp"),
                new_server_id="srv-ev-copy",
                name="Copy",
                actor_id="usr-ev",
                actor_type="user",
            )
        )
        adv_logs, _ = await SQLActivityRepository().list_by_server("srv-ev-adv", limit=10)
        smp_logs, _ = await SQLActivityRepository().list_by_server("srv-ev-smp", limit=10)
        assert [e.event_type for e in adv_logs] == ["server.converted.to_advanced"]
        assert [e.event_type for e in smp_logs] == ["server.converted.to_simple"]

        # HTTP API RBAC, typed responses, and error mapping
        app, _, _, _ = build_test_app()
        sid = "srv-p72-api"
        await _seed_rich_server(sid, tmp_path / "stub-api", mode="simple", status="stopped")
        await seed_user("usr-p72-api", "usr-p72-api", role="admin")
        await seed_membership("mem-p72", sid, "usr-p72-api", "server_admin")

        adv_res = ConversionResult(
            server_id=sid,
            from_mode="simple",
            to_mode="advanced",
            backup_id="backup-1",
            class_c_snapshot_id="class-c-1",
            details={
                "main_commit_sha": "a" * 40,
                "lockfile_path": "/host/server-meta/x/onx-jars.lock.json",
                "files_count": 2,
                "cas_ingested": 1,
                "worktree_path": "/servers/x/.onx/worktrees/main",
            },
        )
        smp_res = ConversionResult(
            server_id=sid,
            from_mode="advanced",
            to_mode="simple",
            new_server_id="srv-p72-copy",
            details={
                "name": "Copy",
                "root_path": "/servers/srv-p72-copy",
                "lockfile_path": "/host/server-meta/copy/onx-jars.lock.json",
                "files_count": 2,
            },
        )

        stub = _StubConversionService(result=adv_res)
        app.dependency_overrides[conversion_router._build_conversion_service] = lambda: stub
        adv_path = f"/api/v1/servers/{sid}/convert/to-advanced"
        smp_path = f"/api/v1/servers/{sid}/convert/to-simple"

        async with open_test_client(app) as client:
            assert (await client.post(adv_path)).status_code == 401
            outsider = await seed_principal_api_key(
                "usr-outsider", role="viewer", permissions=["server.read"]
            )
            assert (await client.post(adv_path, headers=outsider)).status_code == 403

            sel = {"preview_id": "0" * 64, "choices": {}}
            mgr = await seed_principal_api_key(
                "usr-p72-api", role="admin", permissions=["server.versioning.manage"]
            )
            r_adv = await client.post(adv_path, headers=mgr, json={"edit_selection": sel})
            assert r_adv.status_code == 200
            body = r_adv.json()
            assert body["mode"] == "advanced" and body["backup_id"] == "backup-1"
            assert body["worktree_path"].endswith(".onx/worktrees/main")

            admin = await seed_principal_api_key(
                "usr-p72-api", role="admin", permissions=["admin:full"]
            )
            assert (
                await client.post(adv_path, headers=admin, json={"edit_selection": sel})
            ).status_code == 200
            assert len(stub.calls) == 2 and stub.calls[0][1]["actor_id"] == "usr-p72-api"

            app.dependency_overrides[conversion_router._build_conversion_service] = lambda: (
                _StubConversionService(result=smp_res)
            )
            r_smp = await client.post(
                smp_path,
                headers=mgr,
                json={"name": "Copy", "port": 25570, "edit_selection": sel},
            )
            assert r_smp.status_code == 201
            assert r_smp.json()["new_server_id"] == "srv-p72-copy"
            assert r_smp.json()["mode"] == "simple"

            for err, expected_status, expected_code in (
                (ConversionError("missing", http_status=404, code="NOT_FOUND"), 404, "NOT_FOUND"),
                (ConversionError("busy", http_status=409, code="CONFLICT"), 409, "CONFLICT"),
                (ConflictError("mode conflict"), 409, "CONFLICT"),
                (GitRepositoryStateError("repo missing"), 409, "GIT_REPOSITORY_STATE"),
                (ValidationError("bad root", field="root_path"), 422, "VALIDATION_ERROR"),
                (
                    SecretFileInGitForbiddenError("config/secret.yml", findings=[]),
                    422,
                    "SECRET_FILE_IN_GIT_FORBIDDEN",
                ),
                (CasUnsupportedPlatformError(), 501, "CAS_UNSUPPORTED_PLATFORM"),
            ):
                app.dependency_overrides[conversion_router._build_conversion_service] = (
                    lambda _e=err: _StubConversionService(error=_e)
                )
                r_err = await client.post(adv_path, headers=admin, json={"edit_selection": sel})
                assert r_err.status_code == expected_status
                payload = r_err.json()
                detail = payload.get("detail")
                code = (
                    (detail.get("error_code") if isinstance(detail, dict) else None)
                    or payload.get("error_code")
                    or payload.get("code")
                )
                assert code == expected_code


# =============================================================================
# 3. Git Branch Engine, Worktree Locks, Branch Isolation & Protection
#    Commands / API
# =============================================================================


class TestGitBranchEngineAndWorktreeLocks:
    @staticmethod
    def _init_git_repo(tmp_path: Path) -> tuple[HostStateLayout, Path, RepositoryInitResult]:
        layout = _make_host_layout(tmp_path)
        root = tmp_path / "servers" / "srv-1"
        root.mkdir(parents=True)
        _write_file(root, "server.properties", "motd=Hello\n")
        _write_file(root, "config/app.yml", "enabled: true\n")
        init = GitRepositoryService(layout).initialize("srv-1", root, _empty_lockfile())
        return layout, root, init

    @POSIX_ONLY
    def test_create_list_collision_and_unsafe_names(self, tmp_path: Path) -> None:
        layout, root, init = self._init_git_repo(tmp_path)
        repo_git = layout.repos / "srv-1" / "repo.git"
        svc = GitBranchService(layout)

        info = svc.create_branch("srv-1", root, "feature/x")
        assert info.name == "feature/x" and info.sha == init.main_sha
        assert info.worktree_locked is False
        assert info.worktree_path == root / ".onx" / "worktrees" / "feature" / "x"
        assert _git(repo_git, "rev-parse", "refs/heads/feature/x").stdout.strip() == init.main_sha
        assert (
            _worktree_git(info.worktree_path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
            == "feature/x"
        )
        assert _worktree_git(info.worktree_path, "status", "--porcelain").stdout == ""
        assert (info.worktree_path / "server.properties").read_text(
            encoding="utf-8"
        ) == "motd=Hello\n"
        assert not (info.worktree_path / "server.jar").exists()
        assert [b.name for b in svc.list_branches("srv-1", root)] == ["feature/x", "main"]

        with pytest.raises(ConflictError, match="eagerly"):
            svc.create_branch("srv-1", root, "main")
        svc.create_branch("srv-1", root, "dev")
        with pytest.raises(ConflictError, match="already exists"):
            svc.create_branch("srv-1", root, "dev")

        for unsafe in (
            "bad name",
            "../escape",
            "-bad",
            "/bad",
            "bad/",
            "feat//x",
            "a/b.lock",
            "x" * 101,
            "ümlaut",
        ):
            with pytest.raises(GitRefValidationError):
                svc.create_branch("srv-1", root, unsafe)
        assert not (root / ".onx" / "worktrees" / "escape").exists()
        assert not (root.parent / "escape").exists()

        svc.create_branch("srv-1", root, "feat")
        with pytest.raises(GitRepositoryStateError, match="collides"):
            svc.create_branch("srv-1", root, "feat/nested")
        (root / ".onx" / "worktrees" / "ghost").mkdir(parents=True)
        with pytest.raises(GitRepositoryStateError, match="already exists"):
            svc.create_branch("srv-1", root, "ghost")

    @POSIX_ONLY
    def test_archive_delete_dirty_locked_unmerged_and_missing_repo_guards(
        self, tmp_path: Path
    ) -> None:
        layout, root, _ = self._init_git_repo(tmp_path)
        repo_git = layout.repos / "srv-1" / "repo.git"
        svc = GitBranchService(layout)

        # Archive removes clean worktree + empty parent, keeps ref, and is idempotent
        info = svc.create_branch("srv-1", root, "feature/x")
        assert info.worktree_path is not None
        res = svc.archive_branch("srv-1", root, "feature/x")
        assert (res.worktree_removed, res.ref_deleted) == (True, False)
        assert not info.worktree_path.exists()
        assert not (root / ".onx" / "worktrees" / "feature").exists()
        assert _git(repo_git, "rev-parse", "refs/heads/feature/x").stdout.strip() == info.sha
        assert svc.archive_branch("srv-1", root, "feature/x").worktree_removed is False

        # Archive refuses main, dirty tracked, untracked, and locked worktree
        with pytest.raises(BranchProtectedError, match="main"):
            svc.archive_branch("srv-1", root, "main")

        dirty = svc.create_branch("srv-1", root, "dirty")
        assert dirty.worktree_path is not None
        (dirty.worktree_path / "config" / "app.yml").write_text("changed: true\n", encoding="utf-8")
        with pytest.raises(GitRepositoryStateError, match="uncommitted changes"):
            svc.archive_branch("srv-1", root, "dirty")

        (dirty.worktree_path / "untracked.txt").write_text("keep\n", encoding="utf-8")
        _worktree_git(dirty.worktree_path, "checkout", "--", "config/app.yml")
        with pytest.raises(GitRepositoryStateError, match="uncommitted changes"):
            svc.archive_branch("srv-1", root, "dirty")

        locked = svc.create_branch("srv-1", root, "locked")
        assert locked.worktree_path is not None
        _git(repo_git, "worktree", "lock", str(locked.worktree_path))
        try:
            with pytest.raises(GitRepositoryStateError, match="locked"):
                svc.archive_branch("srv-1", root, "locked")
        finally:
            _git(repo_git, "worktree", "unlock", str(locked.worktree_path))
        assert svc.archive_branch("srv-1", root, "locked").worktree_removed is True

        # Delete protects main, deletes merged, refuses unmerged
        with pytest.raises(BranchProtectedError, match="main"):
            svc.delete_branch("srv-1", root, "main")

        svc.create_branch("srv-1", root, "merged")
        del_res = svc.delete_branch("srv-1", root, "merged")
        assert (del_res.ref_deleted, del_res.worktree_removed) == (True, True)
        assert (
            _git(repo_git, "rev-parse", "--verify", "refs/heads/merged", check=False).returncode
            != 0
        )

        wip = svc.create_branch("srv-1", root, "wip")
        assert wip.worktree_path is not None
        (wip.worktree_path / "server.properties").write_text("motd=Changed\n", encoding="utf-8")
        _worktree_git(
            wip.worktree_path,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-am",
            "wip commit",
        )
        with pytest.raises(GitRepositoryStateError, match="not merged into main"):
            svc.delete_branch("srv-1", root, "wip")
        assert wip.worktree_path.exists()

        # Operations fail closed without a repository
        empty_layout = _make_host_layout(tmp_path, subdir="empty-host-state")
        empty_root = tmp_path / "servers" / "srv-missing"
        empty_root.mkdir(parents=True)
        empty_svc = GitBranchService(empty_layout)
        with pytest.raises(GitRepositoryStateError, match="does not exist"):
            empty_svc.list_branches("srv-missing", empty_root)
        with pytest.raises(GitRepositoryStateError, match="does not exist"):
            empty_svc.create_branch("srv-missing", empty_root, "dev")
        with pytest.raises(GitRepositoryStateError, match="does not exist"):
            empty_svc.archive_branch("srv-missing", empty_root, "dev")

    @POSIX_ONLY
    def test_worktree_lock_double_lock_and_unlock_semantics(self, tmp_path: Path) -> None:
        layout, root, _ = self._init_git_repo(tmp_path)
        svc = GitBranchService(layout)
        svc.create_branch("srv-1", root, "feature/x")

        path = svc.lock_worktree("srv-1", root, "feature/x", reason="runtime:rt1")
        assert path == root / ".onx" / "worktrees" / "feature" / "x"
        info = next(b for b in svc.list_branches("srv-1", root) if b.name == "feature/x")
        assert info.worktree_locked is True and info.worktree_lock_reason == "runtime:rt1"

        with pytest.raises(BranchRuntimeActiveError):
            svc.lock_worktree("srv-1", root, "feature/x", reason="runtime:rt2")

        with pytest.raises(ConflictError):
            svc.unlock_worktree("srv-1", root, "feature/x", expected_reason="runtime:other")

        assert (
            svc.unlock_worktree("srv-1", root, "feature/x", expected_reason="runtime:rt1") is True
        )
        info2 = next(b for b in svc.list_branches("srv-1", root) if b.name == "feature/x")
        assert info2.worktree_locked is False
        assert svc.unlock_worktree("srv-1", root, "feature/x", ignore_unlocked=True) is False

    def test_worktree_lock_unlock_fails_closed_on_windows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(os, "name", "nt")
        root = tmp_path / "server"
        root.mkdir()
        svc = GitBranchService(cast(Any, None))
        with pytest.raises(ServerModeVersioningDisabledError):
            svc.lock_worktree("srv-1", root, "feature/x", reason="runtime:rt1")
        with pytest.raises(ServerModeVersioningDisabledError):
            svc.unlock_worktree("srv-1", root, "feature/x")


class TestGitBranchCommandsAndActiveGuards:
    @staticmethod
    async def _seed_git_server(server_id: str, root: Path, *, with_repository: bool = True) -> None:
        await _seed_rich_server(server_id, root, mode="advanced", status="STOPPED")
        if with_repository:
            layout = ensure_host_state_layout()
            GitRepositoryService(layout).initialize(server_id, root, _empty_lockfile())
            async with database.session_factory() as session:
                await SQLVersioningRepository(session).save_branch(
                    ServerBranch(
                        id=f"branch-main-{server_id}",
                        server_id=server_id,
                        name="main",
                        status=BranchStatus.ACTIVE,
                        is_protected=True,
                        protection_policy=BranchProtectionPolicy(),
                    )
                )
                await session.commit()

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_git_branch_commands_lifecycle_main_protection_and_unmerged_refusal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout = _configure_host_env(tmp_path, monkeypatch)
        cb, qb, _ = _fresh_buses()
        sid = "srv-git-cmd"
        root = tmp_path / "servers" / sid
        await self._seed_git_server(sid, root)

        def _git_names() -> list[str]:
            return [b.name for b in GitBranchService(layout).list_branches(sid, root)]

        assert (await cb.send(CreateBranchCommand(server_id=sid, name="dev"))).success is True
        assert _git_names() == ["dev", "main"]
        assert (root / ".onx" / "worktrees" / "dev").is_dir()

        listed = {
            item["name"]: item for item in await qb.ask(GetServerBranchesQuery(server_id=sid))
        }
        assert set(listed) == {"main", "dev"}
        assert len(listed["dev"]["head_commit_id"]) == 40
        assert listed["dev"]["worktree_path"].endswith("/.onx/worktrees/dev")

        assert (await cb.send(ArchiveBranchCommand(server_id=sid, name="dev"))).success is True
        assert not (root / ".onx" / "worktrees" / "dev").exists()
        assert (await cb.send(DeleteBranchCommand(server_id=sid, name="dev"))).success is True
        assert _git_names() == ["main"]

        # Main is neither archivable nor deletable
        for cmd in (
            ArchiveBranchCommand(server_id=sid, name="main"),
            DeleteBranchCommand(server_id=sid, name="main"),
        ):
            res = await cb.send(cmd)
            assert res.success is False and "main" in (res.error or "").lower()

        # Invalid Git name leaves no DB row
        bad = await cb.send(CreateBranchCommand(server_id=sid, name="..bad"))
        assert bad.success is False
        async with database.session_factory() as session:
            assert [r.name for r in await SQLVersioningRepository(session).list_branches(sid)] == [
                "main"
            ]

        # Delete refuses unmerged branch
        assert (await cb.send(CreateBranchCommand(server_id=sid, name="feature"))).success is True
        wt = root / ".onx" / "worktrees" / "feature"
        _write_file(wt, "config/new.yml", "enabled: true\n")
        repo_dir = layout.repo_dir(sid)
        runner = GitRunner(repo_path=repo_dir / "repo.git", config_path=repo_dir / "gitconfig")
        runner.run("add", "config/new.yml", cwd=wt)
        runner.run("commit", "-m", "feature change", cwd=wt)
        del_unmerged = await cb.send(DeleteBranchCommand(server_id=sid, name="feature"))
        assert del_unmerged.success is False and "not merged" in (del_unmerged.error or "")

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_delete_git_only_dirty_branch_and_stale_db_only_branch_reconcile_cleanly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout = _configure_host_env(tmp_path, monkeypatch)
        cb, qb, _ = _fresh_buses()
        sid = "srv-git-reconcile"
        root = tmp_path / "servers" / sid
        await self._seed_git_server(sid, root)

        git_svc = GitBranchService(layout)

        # 1. Create a Git-only branch (no ServerBranchModel row in SQLite) with dirty files
        git_only_name = "modpack-install-17447c87"
        info = git_svc.create_branch(sid, root, git_only_name, start_point="main")
        assert info.worktree_path is not None
        _write_file(info.worktree_path, "config/unsaved.toml", "dirty = true\n")

        # GET /branches synthesizes the Git-only branch into the UI list
        listed_before = [b["name"] for b in await qb.ask(GetServerBranchesQuery(server_id=sid))]
        assert git_only_name in listed_before

        # DELETE removes the dirty worktree + Git ref cleanly instead of raising 404
        del_git_only = await cb.send(DeleteBranchCommand(server_id=sid, name=git_only_name))
        assert del_git_only.success is True, del_git_only.error
        assert not (root / ".onx" / "worktrees" / git_only_name).exists()
        assert [b.name for b in git_svc.list_branches(sid, root)] == ["main"]
        listed_after = [b["name"] for b in await qb.ask(GetServerBranchesQuery(server_id=sid))]
        assert listed_after == ["main"]

        # 2. Stale DB-only branch (Git ref already gone) is cleaned up idempotently
        stale_name = "stale-ghost-branch"
        async with database.session_factory() as session:
            await SQLVersioningRepository(session).save_branch(
                ServerBranch(
                    id="branch-stale-ghost-1",
                    server_id=sid,
                    name=stale_name,
                    status=BranchStatus.ACTIVE,
                )
            )
            await session.commit()

        del_stale = await cb.send(DeleteBranchCommand(server_id=sid, name=stale_name))
        assert del_stale.success is True, del_stale.error
        async with database.session_factory() as session:
            assert (
                await SQLVersioningRepository(session).get_branch_by_name(sid, stale_name)
                is None
            )

        # 3. Missing in both DB and Git still returns NotFound
        del_missing = await cb.send(DeleteBranchCommand(server_id=sid, name="does-not-exist"))
        assert del_missing.success is False
        assert "not found" in (del_missing.error or "").lower()

    @pytest.mark.asyncio
    async def test_db_only_advanced_server_keeps_legacy_branch_lifecycle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure_host_env(tmp_path, monkeypatch)
        cb, _, _ = _fresh_buses()
        sid = "srv-git-norepo"
        root = tmp_path / "servers" / sid
        await self._seed_git_server(sid, root, with_repository=False)

        assert (await cb.send(CreateBranchCommand(server_id=sid, name="legacy"))).success is True
        assert not (root / ".onx").exists()
        assert (await cb.send(ArchiveBranchCommand(server_id=sid, name="legacy"))).success is True
        assert (await cb.send(DeleteBranchCommand(server_id=sid, name="legacy"))).success is True

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_active_runtime_status_row_and_worktree_lock_block_archive_and_delete(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout = _configure_host_env(tmp_path, monkeypatch)
        cb, _, _ = _fresh_buses()
        sid = "srv-lock-guard"
        root = tmp_path / "servers" / sid
        await self._seed_git_server(sid, root)

        # 1. runtime_status="running" blocks both archive & delete
        await cb.send(CreateBranchCommand(server_id=sid, name="dev-status"))
        async with database.session_factory() as session:
            repo = SQLVersioningRepository(session)
            br = await repo.get_branch_by_name(sid, "dev-status")
            assert br is not None
            br.runtime_status = "running"
            br.active_runtime_id = "rt-1"
            await repo.save_branch(br)
            await session.commit()
        with pytest.raises(BranchRuntimeActiveError):
            await ArchiveBranchHandler().handle(
                ArchiveBranchCommand(server_id=sid, name="dev-status")
            )
        with pytest.raises(BranchRuntimeActiveError):
            await DeleteBranchHandler().handle(
                DeleteBranchCommand(server_id=sid, name="dev-status")
            )

        # 2. Active ServerRuntimeModel row blocks archive
        await cb.send(CreateBranchCommand(server_id=sid, name="dev-row"))
        async with database.session_factory() as session:
            now = datetime.now(UTC)
            session.add(
                ServerCommitModel(id="c-lock-1", server_id=sid, message="m", manifest_json={})
            )
            session.add(
                ServerRuntimeModel(
                    id="rt-2",
                    server_id=sid,
                    commit_id="c-lock-1",
                    provider_type="docker",
                    status="running",
                    branch_name="dev-row",
                    started_at=now,
                    created_at=now,
                )
            )
            await session.commit()
        with pytest.raises(BranchRuntimeActiveError):
            await ArchiveBranchHandler().handle(ArchiveBranchCommand(server_id=sid, name="dev-row"))

        # 3. Runtime-locked worktree blocks archive; unlock restores archive & delete
        await cb.send(CreateBranchCommand(server_id=sid, name="dev-wt"))
        svc = GitBranchService(layout)
        svc.lock_worktree(sid, root, "dev-wt", reason="runtime:rt-3")
        with pytest.raises(BranchRuntimeActiveError):
            await ArchiveBranchHandler().handle(ArchiveBranchCommand(server_id=sid, name="dev-wt"))
        svc.unlock_worktree(sid, root, "dev-wt", expected_reason="runtime:rt-3")
        assert (await cb.send(ArchiveBranchCommand(server_id=sid, name="dev-wt"))).success is True
        await cb.send(CreateBranchCommand(server_id=sid, name="dev-wt2"))
        assert (await cb.send(DeleteBranchCommand(server_id=sid, name="dev-wt2"))).success is True

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_delete_stopped_branch_tears_down_exposure_and_removes_row(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import AsyncMock, patch

        from app.core.persistence.unit_of_work import UnitOfWork
        from app.modules.exposure.application.commands import _panel_encryption
        from app.modules.exposure.domain.aggregate import (
            ServerExposure,
            ServerExposureTarget,
        )
        from app.modules.exposure.domain.value_objects import (
            DesiredState as ExposureDesiredState,
        )
        from app.modules.exposure.domain.value_objects import (
            ExposureMethod,
            ExposureStatus,
        )
        from app.modules.exposure.infrastructure.playit_api import (
            PlayitRundataDto,
            PlayitTunnelDto,
        )
        from app.modules.exposure.infrastructure.repository import (
            SQLHostAgentRepository,
            SQLServerExposureRepository,
        )

        _configure_host_env(tmp_path, monkeypatch)
        cb, _, _ = _fresh_buses()
        sid = "srv-branch-exp"
        root = tmp_path / "servers" / sid
        await self._seed_git_server(sid, root)
        assert (await cb.send(CreateBranchCommand(server_id=sid, name="dev-exp"))).success is True

        async with UnitOfWork() as uow:
            agent_repo = SQLHostAgentRepository(uow.session)
            agent = await agent_repo.get()
            agent.store_secret(_panel_encryption().encrypt(b"valid-agent-secret"))
            await agent_repo.save(agent)
            await SQLServerExposureRepository(uow.session).save(
                ServerExposure(
                    server_id=sid,
                    method=ExposureMethod.PLAYIT,
                    id="exp-branch",
                    branch_name="dev-exp",
                    desired_state=ExposureDesiredState.ENABLED,
                    targets=[
                        ServerExposureTarget(
                            id="tid-branch",
                            exposure_id="exp-branch",
                            local_port=25565,
                            status=ExposureStatus.ACTIVE,
                            public_address="branch.tun.ply.gg",
                            playit_tunnel_id="tun-branch",
                        )
                    ],
                )
            )
            await uow.commit()

        live = [
            PlayitTunnelDto(
                id="tun-branch",
                name="onx-route-tid-branch",
                display_address="branch.tun.ply.gg",
                port_type="tcp",
                local_ip="127.0.0.1",
                local_port=25565,
                agent_id="a",
            )
        ]
        deleted: list[str] = []

        async def _rundata(_secret: str) -> PlayitRundataDto:
            return PlayitRundataDto("a", "s", "ready", list(live))

        async def _delete(_secret: str, tunnel_id: str) -> bool:
            deleted.append(tunnel_id)
            live[:] = [t for t in live if t.id != tunnel_id]
            return True

        with (
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.get_rundata",
                AsyncMock(side_effect=_rundata),
            ),
            patch(
                "app.modules.exposure.infrastructure.playit_api.PlayitApiClient.delete_tunnel",
                AsyncMock(side_effect=_delete),
            ),
        ):
            res = await DeleteBranchHandler().handle(
                DeleteBranchCommand(server_id=sid, name="dev-exp")
            )

        assert res.success is True
        assert deleted == ["tun-branch"]
        async with UnitOfWork() as uow:
            assert (
                await SQLServerExposureRepository(uow.session).get(sid, branch_name="dev-exp")
                is None
            )
        async with database.session_factory() as session:
            assert (
                await SQLVersioningRepository(session).get_branch_by_name(sid, "dev-exp") is None
            )


class TestVersionControlCommandsQueriesAndProtection:
    @pytest.mark.asyncio
    async def test_branch_archive_commit_block_multiparent_tags_merge_and_diff(
        self, tmp_path: Path
    ) -> None:
        cb, qb, _ = _fresh_buses()
        sid = "srv-vc-stageb"
        await _seed_rich_server(
            sid,
            tmp_path / sid,
            mode="advanced",
            server_type="vanilla",
            minecraft_version="1.21.1",
            bot_verification_settings={"bot_count": 5, "duration_minutes": 10},
        )

        # Branch status roundtrip + archive blocks commit + missing branch fails
        assert (await cb.send(CreateBranchCommand(server_id=sid, name="dev"))).success is True
        async with database.session_factory() as session:
            br = await SQLVersioningRepository(session).get_branch_by_name(sid, "dev")
            assert br is not None and br.status == BranchStatus.CREATED
        assert (await cb.send(ArchiveBranchCommand(server_id=sid, name="dev"))).success is True
        async with database.session_factory() as session:
            br2 = await SQLVersioningRepository(session).get_branch_by_name(sid, "dev")
            assert br2 is not None and br2.status == BranchStatus.ARCHIVED

        with (
            patch("os.path.exists", return_value=True),
            patch(
                "app.modules.versioning.infrastructure.storage_probe."
                "StorageCapabilityProbe.assert_supports_reflink"
            ),
            patch(
                "app.modules.versioning.infrastructure.btrfs_zfs_driver."
                "BtrfsZfsSnapshotDriver.create_snapshot",
                return_value=1024,
            ),
            patch(
                "app.modules.versioning.infrastructure.manifest_builder."
                "ManifestBuilder.build_manifest",
                return_value=_sample_manifest({"server.properties": "motd=StageB"}),
            ),
        ):
            r_arch_commit = await cb.send(
                CreateCommitCommand(server_id=sid, branch_name="dev", message="blocked")
            )
        assert r_arch_commit.success is False
        assert "Cannot commit to archived branch 'dev'" in (r_arch_commit.error or "")

        r_ghost = await cb.send(ArchiveBranchCommand(server_id=sid, name="ghost"))
        assert r_ghost.success is False and "Branch 'ghost' not found" in (r_ghost.error or "")

        # Multi-parent commit persistence roundtrip
        async with database.session_factory() as session:
            repo = SQLVersioningRepository(session)
            await repo.save_commit(_make_commit("p-1", sid, manifest=_sample_manifest({"f": "v1"})))
            await repo.save_commit(
                _make_commit("p-2", sid, manifest=_sample_manifest({"f": "v2", "f2": "new"}))
            )
            await repo.save_commit(
                ServerCommit(
                    id="merge-mp-1",
                    server_id=sid,
                    message="merge",
                    manifest=_sample_manifest({"f": "v1"}),
                    parent_commit_ids=["p-1", "p-2"],
                )
            )
            await session.commit()
        async with database.session_factory() as session:
            repo = SQLVersioningRepository(session)
            loaded = await repo.get_commit("merge-mp-1")
            assert loaded is not None and loaded.parent_commit_ids == ["p-1", "p-2"]
            assert await repo.get_commit_parents("merge-mp-1") == ["p-1", "p-2"]

        # Diff commits query
        diff = await qb.ask(
            DiffCommitsQuery(server_id=sid, from_commit_id="p-1", to_commit_id="p-2")
        )
        assert diff["has_changes"] is True
        assert diff["configs"]["modified"]["f"] == {"old": "v1", "new": "v2"}
        assert diff["configs"]["added"]["f2"] == "new"

        # Tag lifecycle & validation
        assert (
            await cb.send(CreateTagCommand(server_id=sid, name="v1.0.0", commit_id="p-1"))
        ).success is True
        tags = await qb.ask(GetServerTagsQuery(server_id=sid))
        assert len(tags) == 1 and tags[0]["name"] == "v1.0.0"
        assert (await qb.ask(GetServerTagQuery(server_id=sid, name="v1.0.0")))["commit_id"] == "p-1"
        r_dup = await cb.send(CreateTagCommand(server_id=sid, name="v1.0.0", commit_id="p-1"))
        assert r_dup.success is False and "already exists" in (r_dup.error or "")
        r_missing_c = await cb.send(CreateTagCommand(server_id=sid, name="v2", commit_id="ghost"))
        assert r_missing_c.success is False and "not found" in (r_missing_c.error or "")

        # Merge commits: conflict without manifest rejected; with manifest advances head/history
        async with database.session_factory() as session:
            repo = SQLVersioningRepository(session)
            await repo.save_commit(
                _make_commit("cm-a", sid, manifest=_sample_manifest({"motd": "A"}))
            )
            await repo.save_commit(
                _make_commit("cm-b", sid, manifest=_sample_manifest({"motd": "B"}))
            )
            await repo.save_branch(
                ServerBranch(
                    id="br-rel",
                    server_id=sid,
                    name="release",
                    head_commit_id="cm-a",
                    status=BranchStatus.ACTIVE,
                )
            )
            await session.commit()

        r_conf = await cb.send(
            MergeCommitsCommand(
                server_id=sid,
                target_branch_name="release",
                parent_commit_ids=["cm-a", "cm-b"],
                message="no resolution",
            )
        )
        assert r_conf.success is False and "Merge conflict: manifests differ" in (
            r_conf.error or ""
        )

        r_ok = await cb.send(
            MergeCommitsCommand(
                server_id=sid,
                target_branch_name="release",
                parent_commit_ids=["cm-a", "cm-b"],
                message="resolved merge",
                manifest=_sample_manifest({"motd": "Resolved"}).to_dict(),
            )
        )
        assert r_ok.success is True
        history = await qb.ask(GetBranchHistoryQuery(server_id=sid, branch_name="release"))
        assert {c["id"] for c in history} >= {r_ok.entity_id, "cm-a", "cm-b"}

    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_branch_protection_commands_merge_commit_auto_commit_and_audit(
        self, tmp_path: Path
    ) -> None:
        cb, qb, _ = _fresh_buses()
        sid = "srv-prot-cmd"
        await _seed_rich_server(
            sid, tmp_path / sid, mode="advanced", server_type="vanilla", minecraft_version="1.21.1"
        )

        # Set/get protection on main; removing main protection is allowed
        await cb.send(CreateBranchCommand(server_id=sid, name="main"))
        assert (await qb.ask(GetBranchProtectionQuery(server_id=sid, branch_name="main")))[
            "is_protected"
        ] is False
        policy = {
            "require_test_pass": True,
            "allow_direct_commit": False,
            "allow_force_bypass": True,
            "prevent_deletion": True,
        }
        r_set = await cb.send(
            SetBranchProtectionCommand(server_id=sid, branch_name="main", policy=policy)
        )
        assert r_set.success is True and r_set.details["policy"] == policy
        r_unprot_main = await cb.send(
            RemoveBranchProtectionCommand(server_id=sid, branch_name="main")
        )
        assert r_unprot_main.success is True and r_unprot_main.details["is_protected"] is False

        # Merge into main allowed without force
        async with database.session_factory() as session:
            repo = SQLVersioningRepository(session)
            await repo.save_commit(
                _make_commit("mc-1", sid, manifest=_sample_manifest(server_type="purpur"))
            )
            await repo.save_commit(
                _make_commit("mc-2", sid, manifest=_sample_manifest(server_type="purpur"))
            )
            await session.commit()
        r_main_merge = await cb.send(
            MergeCommitsCommand(
                server_id=sid,
                target_branch_name="main",
                parent_commit_ids=["mc-1", "mc-2"],
                message="m",
            )
        )
        assert r_main_merge.success is True, r_main_merge.error

        # Archived branch cannot be protected
        await cb.send(CreateBranchCommand(server_id=sid, name="old-br"))
        await cb.send(ArchiveBranchCommand(server_id=sid, name="old-br"))
        r_arch_p = await cb.send(SetBranchProtectionCommand(server_id=sid, branch_name="old-br"))
        assert r_arch_p.success is False and "archived" in (r_arch_p.error or "").lower()

        # Custom protected branch: remove protection, merge gating, bypass + audit, archive
        await cb.send(CreateBranchCommand(server_id=sid, name="release"))
        await cb.send(SetBranchProtectionCommand(server_id=sid, branch_name="release"))
        assert (
            await cb.send(RemoveBranchProtectionCommand(server_id=sid, branch_name="release"))
        ).success is True

        await cb.send(
            SetBranchProtectionCommand(
                server_id=sid,
                branch_name="release",
                policy={
                    "allow_direct_commit": False,
                    "allow_force_bypass": True,
                    "prevent_deletion": True,
                },
            )
        )

        # Merge gating on protected custom branch
        r_m_block = await cb.send(
            MergeCommitsCommand(
                server_id=sid,
                target_branch_name="release",
                parent_commit_ids=["mc-1", "mc-2"],
                message="m",
            )
        )
        assert r_m_block.success is False and r_m_block.error_code == "CONFLICT"

        r_m_noperm = await cb.send(
            MergeCommitsCommand(
                server_id=sid,
                target_branch_name="release",
                parent_commit_ids=["mc-1", "mc-2"],
                message="m",
                force=True,
                caller_permissions=["server:version:commit"],
            )
        )
        assert r_m_noperm.success is False and r_m_noperm.error_code == "PERMISSION_DENIED"

        # Auto-commit & archive blocked on protected branch
        r_auto = await cb.send(AutoCommitLiveChangesCommand(server_id=sid, branch="release"))
        assert r_auto.success is False and r_auto.error_code == "CONFLICT"
        r_arch = await cb.send(ArchiveBranchCommand(server_id=sid, name="release"))
        assert r_arch.success is False and r_arch.error_code == "CONFLICT"

        # Commit gating + force bypass + audit log
        commit_patches = (
            patch("os.path.exists", return_value=True),
            patch(
                "app.modules.versioning.infrastructure.storage_probe."
                "StorageCapabilityProbe.assert_supports_reflink"
            ),
            patch(
                "app.modules.versioning.infrastructure.btrfs_zfs_driver."
                "BtrfsZfsSnapshotDriver.create_snapshot",
                return_value=1024,
            ),
            patch(
                "app.modules.versioning.infrastructure.manifest_builder."
                "ManifestBuilder.build_manifest",
                return_value=_sample_manifest({"server.properties": "motd=StageG"}),
            ),
        )
        with commit_patches[0], commit_patches[1], commit_patches[2], commit_patches[3]:
            r_dir = await cb.send(
                CreateCommitCommand(server_id=sid, branch_name="release", message="direct")
            )
            assert r_dir.success is False and r_dir.error_code == "CONFLICT"

            r_fnoperm = await cb.send(
                CreateCommitCommand(
                    server_id=sid,
                    branch_name="release",
                    message="bypass",
                    force=True,
                    force_reason="hotfix",
                    caller_permissions=["server:version:commit"],
                )
            )
            assert r_fnoperm.success is False and r_fnoperm.error_code == "PERMISSION_DENIED"

            r_fok = await cb.send(
                CreateCommitCommand(
                    server_id=sid,
                    branch_name="release",
                    message="Emergency hotfix",
                    author_id="admin-user",
                    force=True,
                    force_reason="Critical CVE patch",
                    caller_permissions=["server:version:branch:bypass_protection"],
                )
            )
            assert r_fok.success is True

            # Disable force bypass -> both commit and merge force fail with CONFLICT
            await cb.send(
                SetBranchProtectionCommand(
                    server_id=sid,
                    branch_name="release",
                    policy={
                        "allow_direct_commit": False,
                        "allow_force_bypass": False,
                        "prevent_deletion": False,
                    },
                )
            )
            r_fdis_c = await cb.send(
                CreateCommitCommand(
                    server_id=sid,
                    branch_name="release",
                    message="blocked",
                    force=True,
                    caller_permissions=["server:version:branch:bypass_protection"],
                )
            )
            assert r_fdis_c.success is False and "Force bypass is disabled" in (
                r_fdis_c.error or ""
            )

            r_fdis_m = await cb.send(
                MergeCommitsCommand(
                    server_id=sid,
                    target_branch_name="release",
                    parent_commit_ids=["mc-1", "mc-2"],
                    message="blocked",
                    force=True,
                    caller_permissions=["server:version:branch:bypass_protection"],
                )
            )
            assert r_fdis_m.success is False and "Force bypass is disabled" in (
                r_fdis_m.error or ""
            )

        # Verify bypass audit entry
        async with database.session_factory() as session:
            logs, _ = await SQLActivityRepository(session).list_by_server(sid)
            bypass = [e for e in logs if e.event_type == "versioning.branch_protection_bypassed"]
            assert len(bypass) == 1
            assert bypass[0].actor_id == "admin-user"
            assert bypass[0].details["branch"] == "release"
            assert bypass[0].details["reason"] == "Critical CVE patch"

        # Archiving succeeds when prevent_deletion=False
        assert (await cb.send(ArchiveBranchCommand(server_id=sid, name="release"))).success is True


@POSIX_ONLY
class TestBranchVersionControlAndProtectionApi:
    @staticmethod
    async def _headers(perms: list[str]) -> dict[str, str]:
        if perms == ["server:other"]:
            return await seed_principal_api_key("usr-outsider", role="viewer", permissions=perms)
        if perms == ["server:version:read"]:
            return await seed_principal_api_key("usr-viewer", role="viewer", permissions=perms)
        return await seed_principal_api_key("usr-test", role="admin", permissions=perms)

    @pytest.mark.asyncio
    async def test_archive_tags_diff_merge_and_history_api(self, tmp_path: Path) -> None:
        app, _, _, _ = build_test_app()
        sid = "srv-b-api"
        await _seed_rich_server(
            sid, tmp_path / sid, mode="advanced", server_type="vanilla", minecraft_version="1.21.1"
        )
        await seed_user("usr-test", "usr-test", role="admin")
        await seed_user("usr-viewer", "usr-viewer", role="viewer")
        await seed_membership("mem-b-admin", sid, "usr-test", "server_admin")
        await seed_membership("mem-b-viewer", sid, "usr-viewer", "viewer")

        async with database.session_factory() as session:
            repo = SQLVersioningRepository(session)
            await repo.save_branch(ServerBranch(id="br-1", server_id=sid, name="dev"))
            c1 = _make_commit(
                "c-1", sid, manifest=_sample_manifest({"server.properties": "motd=Old"})
            )
            c2 = _make_commit(
                "c-2",
                sid,
                manifest=_sample_manifest({"server.properties": "motd=New", "extra.txt": "added"}),
            )
            cm1 = _make_commit("cm-1", sid, manifest=_sample_manifest())
            cm2 = _make_commit("cm-2", sid, manifest=_sample_manifest())
            for c in (c1, c2, cm1, cm2):
                await repo.save_commit(c)
            await repo.save_branch(
                ServerBranch(id="br-rel", server_id=sid, name="release", head_commit_id="cm-1")
            )
            await session.commit()

        async with open_test_client(app) as client:
            # Archive branch RBAC & success
            assert (
                await client.post(f"/api/v1/servers/{sid}/versioning/branches/dev/archive")
            ).status_code == 401
            assert (
                await client.post(
                    f"/api/v1/servers/{sid}/versioning/branches/dev/archive",
                    headers=await self._headers(["server:version:read"]),
                )
            ).status_code == 403
            r_arch = await client.post(
                f"/api/v1/servers/{sid}/versioning/branches/dev/archive",
                headers=await self._headers(["server:version:commit"]),
            )
            assert r_arch.status_code == 200 and r_arch.json()["status"] == "archived"

            # Tags API
            assert (
                await client.post(
                    f"/api/v1/servers/{sid}/versioning/tags",
                    json={"name": "v1.0.0", "commit_id": "c-1"},
                )
            ).status_code == 401
            assert (
                await client.post(
                    f"/api/v1/servers/{sid}/versioning/tags",
                    json={"name": "v1.0.0", "commit_id": "c-1"},
                    headers=await self._headers(["server:version:commit"]),
                )
            ).status_code == 201
            r_tags = await client.get(
                f"/api/v1/servers/{sid}/versioning/tags",
                headers=await self._headers(["server:version:read"]),
            )
            assert r_tags.status_code == 200 and r_tags.json()[0]["name"] == "v1.0.0"
            r_tag = await client.get(
                f"/api/v1/servers/{sid}/versioning/tags/v1.0.0",
                headers=await self._headers(["server:version:read"]),
            )
            assert r_tag.status_code == 200 and r_tag.json()["commit_id"] == "c-1"
            assert (
                await client.get(
                    f"/api/v1/servers/{sid}/versioning/tags/v9.9.9",
                    headers=await self._headers(["server:version:read"]),
                )
            ).status_code == 404

            # Diff commits API
            r_diff = await client.get(
                f"/api/v1/servers/{sid}/versioning/commits/diff?from=c-1&to=c-2",
                headers=await self._headers(["server:version:read"]),
            )
            assert r_diff.status_code == 200
            assert r_diff.json()["configs"]["added"]["extra.txt"] == "added"

            # Merge + branch history API
            merge_body = {
                "target_branch_name": "release",
                "parent_commit_ids": ["cm-1", "cm-2"],
                "message": "Merge via API",
            }
            assert (
                await client.post(
                    f"/api/v1/servers/{sid}/versioning/commits/merge", json=merge_body
                )
            ).status_code == 401
            r_m = await client.post(
                f"/api/v1/servers/{sid}/versioning/commits/merge",
                json=merge_body,
                headers=await self._headers(["server:version:commit"]),
            )
            assert r_m.status_code == 201 and "commit_id" in r_m.json()
            r_hist = await client.get(
                f"/api/v1/servers/{sid}/versioning/branches/release/history",
                headers=await self._headers(["server:version:read"]),
            )
            assert r_hist.status_code == 200 and len(r_hist.json()) == 3

    @pytest.mark.asyncio
    async def test_branch_protection_endpoints_and_commit_gating_api(self, tmp_path: Path) -> None:
        app, _, _, _ = build_test_app()
        sid = "srv-g-api"
        await _seed_rich_server(
            sid, tmp_path / sid, mode="advanced", server_type="vanilla", minecraft_version="1.21.1"
        )
        await seed_user("usr-test", "usr-test", role="admin")
        await seed_user("usr-viewer", "usr-viewer", role="viewer")
        await seed_membership("mem-g-admin", sid, "usr-test", "server_admin")
        await seed_membership("mem-g-viewer", sid, "usr-viewer", "viewer")

        async with database.session_factory() as session:
            repo = SQLVersioningRepository(session)
            await repo.save_branch(ServerBranch(id="br-g1", server_id=sid, name="release"))
            await repo.save_branch(
                ServerBranch(
                    id="br-g2",
                    server_id=sid,
                    name="prod",
                    is_protected=True,
                    protection_policy=BranchProtectionPolicy(allow_direct_commit=False),
                )
            )
            await session.commit()

        async with open_test_client(app) as client:
            prot_url = f"/api/v1/servers/{sid}/versioning/branches/release/protection"
            assert (await client.get(prot_url)).status_code == 401
            assert (
                await client.get(prot_url, headers=await self._headers(["server:other"]))
            ).status_code == 403
            r_get = await client.get(prot_url, headers=await self._headers(["server:version:read"]))
            assert r_get.status_code == 200 and r_get.json()["is_protected"] is False

            assert (
                await client.put(prot_url, json={"policy": {"require_test_pass": True}})
            ).status_code == 401
            assert (
                await client.put(
                    prot_url,
                    headers=await self._headers(["server:version:read"]),
                    json={"policy": {"require_test_pass": True}},
                )
            ).status_code == 403
            r_put = await client.put(
                prot_url,
                headers=await self._headers(["server:version:branch:protect"]),
                json={
                    "policy": {
                        "require_test_pass": True,
                        "allow_direct_commit": False,
                        "allow_force_bypass": True,
                        "prevent_deletion": True,
                    }
                },
            )
            assert r_put.status_code == 200 and r_put.json()["is_protected"] is True

            assert (
                await client.delete(prot_url, headers=await self._headers(["server:version:read"]))
            ).status_code == 403
            r_del = await client.delete(
                prot_url, headers=await self._headers(["server:version:branch:protect"])
            )
            assert r_del.status_code == 200 and r_del.json()["is_protected"] is False

            # Protected branch commit API gating: 409 direct, 403 force w/o perm, 201 force w/ perm
            with (
                patch("os.path.exists", return_value=True),
                patch(
                    "app.modules.versioning.infrastructure.storage_probe."
                    "StorageCapabilityProbe.assert_supports_reflink"
                ),
                patch(
                    "app.modules.versioning.infrastructure.btrfs_zfs_driver."
                    "BtrfsZfsSnapshotDriver.create_snapshot",
                    return_value=1024,
                ),
                patch(
                    "app.modules.versioning.infrastructure.manifest_builder."
                    "ManifestBuilder.build_manifest",
                    return_value=_sample_manifest(),
                ),
            ):
                r1 = await client.post(
                    f"/api/v1/servers/{sid}/versioning/commits",
                    headers=await self._headers(["server:version:commit"]),
                    json={"branch_name": "prod", "message": "Direct commit"},
                )
                assert r1.status_code == 409

                r2 = await client.post(
                    f"/api/v1/servers/{sid}/versioning/commits",
                    headers=await self._headers(["server:version:commit"]),
                    json={
                        "branch_name": "prod",
                        "message": "Forced",
                        "force": True,
                        "force_reason": "E",
                    },
                )
                assert r2.status_code == 403

                r3 = await client.post(
                    f"/api/v1/servers/{sid}/versioning/commits",
                    headers=await self._headers(
                        ["server:version:commit", "server:version:branch:bypass_protection"]
                    ),
                    json={
                        "branch_name": "prod",
                        "message": "Forced commit",
                        "force": True,
                        "force_reason": "Emergency fix",
                    },
                )
                assert r3.status_code == 201 and r3.json()["message"] == "Forced commit"


class _TrackBFakeDockerRunner:
    def __init__(self) -> None:
        self.container_spec = ""
        self.calls: list[list[str]] = []
        self.running = True
        self.logs = (
            "[Server thread/INFO]: Branch log line 1\n[Server thread/INFO]: Branch log line 2"
        )

    async def __call__(self, args: list[str]) -> tuple[int, str]:
        self.calls.append(list(args))
        if not args:
            return 0, ""
        if args[0] == "inspect":
            if self.container_spec and "-f" in args and "CpusetCpus" in args[2]:
                return 0, self.container_spec
            if "-f" in args:
                return 0, "true" if self.running else "false"
            return 0, json.dumps([{"State": {"ExitCode": 0, "OOMKilled": False}}])
        if args[0] == "logs":
            return 0, self.logs
        if args[0] == "create":
            return 0, "container-id-trackb"
        return 0, ""


@pytest.mark.parametrize(
    "event",
    ["stop", "destroy", "close", "rotate", "disconnect", "reconcile_exit", "evict_server"],
)
async def test_branch_console_persistent_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    from app.core.exceptions import InfrastructureError
    from app.modules.monitoring.infrastructure.collector import MetricsCollector
    from app.modules.versioning.domain import port_sets
    from app.modules.versioning.infrastructure import branch_runtime_service as runtimes

    posix = SimpleNamespace(name="posix")
    monkeypatch.setattr(port_sets, "os", posix)
    monkeypatch.setattr(runtimes, "os", posix)
    runtime = SimpleNamespace(
        id="runtime-1",
        server_id="server",
        branch_name="dev",
        status="running",
        port_set_json=HostPortSet(game_port=25600, rcon_port=25601).to_dict(),
    )
    session = MagicMock()
    session.get = AsyncMock(return_value=runtime)
    session.execute = AsyncMock(return_value=MagicMock())
    session.execute.return_value.scalars.return_value.first.return_value = runtime
    session.commit = AsyncMock()
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = session
    service = BranchRuntimeService(
        _configure_host_env(tmp_path, monkeypatch),
        session_factory=factory,
        branch_service=MagicMock(),
        docker_runner=AsyncMock(return_value=(0, "[]")),
    )
    service._rcon_credentials[runtime.id] = ("127.0.0.1", 25601, "first")
    with (
        patch.object(runtimes, "_teardown_branch_exposure_best_effort"),
        patch.object(runtimes, "_destroy_export_root"),
        patch.object(runtimes.PersistentRCONClient, "send_command", autospec=True) as send,
        patch.object(runtimes.PersistentRCONClient, "close", autospec=True) as close,
    ):
        send.return_value = "reply"
        result = await service.send_branch_console_command("server", "dev", "/list")
        assert result["output"] == "reply"
        first = send.await_args.args[0]
        await service.send_branch_console_command("server", "dev", "time query day")
        assert send.await_count == 2
        send.assert_awaited_with(first, "time query day")
        close.assert_not_awaited()

        if event == "stop":
            await service.stop_branch_runtime("server", tmp_path, "dev", runtime_id=runtime.id)
        elif event == "destroy":
            await service.destroy_branch_runtime(
                "server", tmp_path, "dev", runtime_id=runtime.id, keep_port_assignment=True
            )
        elif event == "rotate":
            service._rcon_credentials[runtime.id] = ("127.0.0.1", 25601, "second")
            await service.send_branch_console_command("server", "dev", "list")
            close.assert_awaited_once_with(first)
            second = send.await_args.args[0]
            assert second is not first
            assert second.password == "second"
            await service.close()
            close.assert_awaited_with(second)
            return
        elif event == "disconnect":
            send.side_effect = ConnectionError()
            with pytest.raises(InfrastructureError):
                await service.send_branch_console_command("server", "dev", "list")
        elif event == "reconcile_exit":
            select_res = MagicMock()
            select_res.mappings.return_value.all.return_value = [
                {
                    "id": runtime.id,
                    "server_id": "server",
                    "branch_name": "dev",
                    "status": "running",
                    "container_id": "dead-cid",
                    "started_at": None,
                    "created_at": None,
                    "port_set_json": None,
                }
            ]
            update_res = MagicMock(rowcount=1)
            empty_res = MagicMock()
            empty_res.mappings.return_value.all.return_value = []
            reconcile_db = MagicMock()
            reconcile_db.execute = AsyncMock(
                side_effect=[select_res, update_res, update_res, empty_res]
            )
            healed = await runtimes.reconcile_stale_branch_runtimes(
                reconcile_db,
                runtime_id=runtime.id,
                docker_runner=AsyncMock(return_value=(1, "Error: No such object")),
            )
            assert healed == [runtime.id]
            assert runtime.id not in service._rcon_credentials
        elif event == "evict_server":
            await MetricsCollector().evict_server("server")
            assert runtime.id not in service._rcon_credentials
        else:
            await service.close()
        close.assert_awaited_once_with(first)
        assert not service._rcon_clients


class _TrackBFakeRconClient:
    sent: list[tuple[str, str, int]] = []

    def __init__(self, host: str, port: int, password: str) -> None:
        self.host = host
        self.port = port
        self.password = password

    async def connect(self) -> None:
        type(self).sent.append(("connect", self.host, self.port))

    async def close(self) -> None:
        pass

    async def send_command(self, command: str) -> str:
        type(self).sent.append(("command", command, self.port))
        return f"branch-rcon:{command}"


@pytest.fixture
async def trackb_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    import psutil

    layout = _configure_host_env(tmp_path, monkeypatch, kek="22" * 32)
    monkeypatch.setattr(
        psutil, "virtual_memory", lambda: SimpleNamespace(available=64 * 1024 * 1024 * 1024)
    )
    monkeypatch.setattr(os, "cpu_count", lambda: 32)
    _TrackBFakeRconClient.sent.clear()

    await seed_system_state()
    app, _, _, _ = build_test_app()
    adv_id, simple_id = "srv-trackb", "srv-trackb-simple"

    root = tmp_path / "servers" / adv_id
    root.mkdir(parents=True, exist_ok=True)
    _write_file(
        root,
        "server.properties",
        "motd=MainWorld\nmax-players=20\nserver-port=25565\nrcon.password=super-secret\nrcon.port=25600\n",
    )
    _write_file(root, "server.jar", b"jar")
    (root / "plugins").mkdir(exist_ok=True)
    _write_file(root, "world/level.dat", b"level")
    _write_file(root, "ops.json", "[]")
    await _seed_rich_server(
        adv_id, root, mode="advanced", port=29970, provider="docker", external_id=f"onx-{adv_id}"
    )
    lockfile = _empty_lockfile()
    GitRepositoryService(layout).initialize(adv_id, root, lockfile)
    LockfileService(layout).write(adv_id, lockfile)
    await CreateBranchHandler().handle(CreateBranchCommand(server_id=adv_id, name="feat-a"))

    simple_root = tmp_path / "servers" / simple_id
    simple_root.mkdir(parents=True, exist_ok=True)
    _write_file(simple_root, "server.properties", "motd=Simple\nserver-port=29971\n")
    _write_file(simple_root, "server.jar", b"jar")
    (simple_root / "plugins").mkdir(exist_ok=True)
    await _seed_rich_server(
        simple_id,
        simple_root,
        mode="simple",
        port=29971,
        provider="docker",
        external_id=f"onx-{simple_id}",
    )

    header = await seed_admin_header("u-trackb-admin")
    runner = _TrackBFakeDockerRunner()
    service = BranchRuntimeService(
        layout,
        session_factory=database.session_factory,
        engine=database._engine,
        docker_runner=runner,
        rcon_client_factory=_TrackBFakeRconClient,
    )
    app.dependency_overrides[versioning_router.get_branch_runtime_service] = lambda: service

    async with open_test_client(app) as client:
        yield SimpleNamespace(
            client=client,
            header=header,
            server_id=adv_id,
            simple_id=simple_id,
            versioning=f"/api/v1/servers/{adv_id}/versioning",
            root=root,
            simple_root=simple_root,
            runner=runner,
            service=service,
            layout=layout,
        )


@POSIX_ONLY
async def test_worktree_preview_matches_native_commit(trackb_env: Any) -> None:
    api = trackb_env
    wt = api.root / ".onx/worktrees/feat-a"
    paths = ["config/nested/café settings.yml", "config/nested/second.yml"]
    for path in paths:
        _write_file(wt, path, "enabled: true\n")
    _write_file(wt, "ops.json", "[]")
    _write_file(wt, "logs/latest.log", "ignored")
    scan = f"{api.versioning}/import-review/scan"
    response = await api.client.post(
        scan, json={"source": "feat-a", "include_diff": True}, headers=api.header
    )
    assert response.status_code == 200
    data = response.json()
    assert data["base_commit_id"] == _worktree_git(wt, "rev-parse", "HEAD").stdout.strip()
    assert [c["path"] for c in data["changes"]] == paths
    assert data["diff"]["configs"]["added"] == paths
    assert data["diff"]["configs"]["line_counts"][paths[0]] == {"additions": 1, "deletions": 0}
    assert data["suggested_message"] == "Edit café settings.yml, second.yml"
    assert data["file_diff"] is None

    async def branches():
        response = await api.client.get(f"{api.versioning}/branches", headers=api.header)
        return {row["name"]: row for row in response.json()}

    rows = await branches()
    assert rows["feat-a"]["uncommitted_changes_count"] == 2
    assert rows["feat-a"]["has_uncommitted_changes"] is True
    assert rows["main"]["uncommitted_changes_count"] == 0
    saved = await api.client.post(
        f"{api.versioning}/commits",
        headers=api.header,
        json={"branch_name": "feat-a", "message": data["suggested_message"]},
    )
    assert saved.status_code in (200, 201)
    committed = _worktree_git(wt, "ls-tree", "-rz", "--name-only", "HEAD").stdout.split("\0")
    assert set(paths) <= set(committed) and "ops.json" not in committed
    row = (await branches())["feat-a"]
    assert row["uncommitted_changes_count"] == 0 and not row["has_uncommitted_changes"]


@POSIX_ONLY
async def test_addon_and_runtime_worktree_preview(trackb_env: Any) -> None:
    from dataclasses import replace

    from app.modules.versioning.domain.lockfile import EnvServer, LockfileFile, Origin

    api = trackb_env
    wt = api.root / ".onx/worktrees/feat-a"

    def jar(path, digest, project=None):
        return LockfileFile(
            path, digest * 64, 1, False, EnvServer.REQUIRED, Origin.USER, project_id=project
        )

    before = replace(
        _empty_lockfile(),
        files=(
            jar("plugins/LuckPerms-5.4.130.jar", "a"),
            jar("plugins/Old.jar", "b"),
            jar("mods/First.jar", "c", "stable"),
            jar("server.jar", "d"),
        ),
    )
    after = replace(
        before,
        mc="1.21.11",
        loader=LoaderRef(id="purpur", version="123"),
        files=(
            jar("plugins/LuckPerms-5.4.145.jar", "e"),
            jar("plugins/Chunky.jar", "f"),
            jar("mods/Second.jar", "a", "stable"),
            jar("server.jar", "b"),
        ),
    )
    lock = wt / "onx-jars.lock.json"
    lock.write_bytes(dump_lockfile(before))
    _worktree_git(wt, "add", lock.name)
    _worktree_git(
        wt,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-m",
        "Install addons",
    )
    lock.write_bytes(dump_lockfile(after))
    _write_file(wt, "server.properties", "max-players=33\nrcon.password=hidden-value\n")
    response = await api.client.post(
        f"{api.versioning}/import-review/scan",
        headers=api.header,
        json={"source": "feat-a", "include_diff": True},
    )
    assert response.status_code == 200 and "hidden-value" not in response.text
    diff = response.json()["diff"]
    assert diff["mods"] == {
        "added": [{"filename": "plugins/Chunky.jar"}],
        "removed": [{"filename": "plugins/Old.jar"}],
        "modified": [
            {"filename": "mods/Second.jar"},
            {"filename": "plugins/LuckPerms-5.4.145.jar"},
        ],
    }
    assert diff["summary"] == {"files": 2, "configs": 1, "mods": 4, "runtime": 1}
    assert diff["configs"]["modified"] == ["server.properties"]
    assert "+max-players=33" in diff["configs"]["server_properties_changes"]
    assert diff["core_jar_changed"] and diff["runtime_changes"] == "Paper 1.20.4 → Purpur 1.21.11"
    assert response.json()["suggested_message"].startswith("Upgrade to Purpur 1.21.11")


@POSIX_ONLY
async def test_file_preview_permissions_containment_and_limits(trackb_env: Any) -> None:
    api = trackb_env
    wt = api.root / ".onx/worktrees/feat-a"
    scan = f"{api.versioning}/import-review/scan"
    path = "config/example.yml"
    _write_file(wt, path, "password=hide1\nrcon.password=hide2\ntoken: hide3\nvisible: true\n")
    viewer = await seed_principal_api_key(
        "limited-preview", role="admin", permissions=["server:version:read"]
    )
    denied = await api.client.post(
        scan + "?scope=logs", headers=viewer, json={"source": "feat-a", "path": path}
    )
    assert denied.status_code == 403

    async def preview(name):
        return await api.client.post(
            scan, headers=api.header, json={"source": "feat-a", "path": name}
        )

    response = await preview(path)
    assert response.status_code == 200
    file = response.json()["file_diff"]
    assert file["redacted_lines"] == 3 and "hide" not in response.text
    assert file["lines"][-1] == {
        "type": "add",
        "old_line": None,
        "new_line": 4,
        "content": "visible: true",
    }
    assert file["additions"] == 4 and "[REDACTED]" in response.text
    (wt / "config/link.yml").symlink_to(api.root / "server.properties")
    (wt / "config/parent").symlink_to(api.root, target_is_directory=True)
    for bad in ("../escape", "/etc/passwd", "x\0y", "config/link.yml", "config/parent/ops.json"):
        assert (await preview(bad)).status_code in (400, 422)
    for name in ("server-icon.png", "config/binary.txt"):
        _write_file(wt, name, b"\0data")
        binary = (await preview(name)).json()["file_diff"]
        assert binary["is_binary"] and not binary["lines"]
    _write_file(wt, path, "line\n" * 500)
    capped = (await preview(path)).json()["file_diff"]
    assert capped["truncated"] and len(capped["lines"]) == 400 and capped["additions"] == 500
    _write_file(wt, path, "x" * (256 * 1024 + 1))
    large = (await preview(path)).json()["file_diff"]
    assert large["truncated"] and not large["lines"]


@POSIX_ONLY
@pytest.mark.parametrize("exchange", [True, False])
async def test_snapshot_provenance_and_retained_state(trackb_env: Any, exchange: bool) -> None:
    from app.modules.versioning.infrastructure.refresh_journal import RefreshJournalRepository

    api = trackb_env
    url = f"{api.versioning}/class-c/snapshots"
    created = await api.client.post(url, json={"pinned": True}, headers=api.header)
    assert created.status_code == 201
    manual = created.json()
    assert manual["created_at"] and manual["files_preview"] == ["ops.json"]
    assert manual["trigger"] == "manual"
    svc = ClassCSnapshotService(api.layout)
    legacy = svc.create_snapshot(api.server_id, api.root)
    for n in range(25):
        _write_file(api.root, f"plugins/Example/data/{n:02}.json", "{}")
    linked = svc.create_snapshot(api.server_id, api.root)
    repo = RefreshJournalRepository(api.layout)
    stage, prev = Path(f"{api.root}.staging"), Path(f"{api.root}.prev")
    retained = stage if exchange else prev
    retained.mkdir()
    journal = await repo.create(
        server_id=api.server_id,
        fencing_token=1,
        live_path=api.root,
        staging_path=stage,
        previous_path=prev,
        used_exchange=exchange,
        class_c_snapshot_id=linked.snapshot_id,
        retention_policy="24h",
    )

    async def state():
        return (await api.client.get(f"{api.versioning}/refresh", headers=api.header)).json()

    active = await state()
    assert active["can_rollback"] and not active["has_retained_previous_tree"]
    expiry = datetime.now(UTC) + timedelta(hours=24)
    await repo.transition(
        journal.journal_id,
        fencing_token=1,
        phase="COMPLETED",
        previous_tree_retained=True,
        previous_tree_expires_at=expiry,
    )
    completed = await state()
    assert completed["has_retained_previous_tree"]
    assert datetime.fromisoformat(completed["previous_tree_expires_at"]) == expiry
    retained.rmdir()
    assert not (await state())["has_retained_previous_tree"]
    retained.mkdir()
    await repo.mark_previous_tree_cleaned(journal.journal_id)
    cleaned = await state()
    assert not cleaned["has_retained_previous_tree"] and cleaned["previous_tree_expires_at"] is None

    listed = await api.client.get(url, headers=api.header)
    rows = {row["snapshot_id"]: row for row in listed.json()}
    assert rows[manual["snapshot_id"]] == manual
    assert rows[legacy.snapshot_id]["trigger"] == "unknown"
    assert rows[linked.snapshot_id]["trigger"] == "pre_deploy"
    assert rows[linked.snapshot_id]["files_preview"] == [
        "ops.json",
        *(f"plugins/Example/data/{n:02}.json" for n in range(19)),
    ]
    assert all(key not in listed.text for key in ("nonce", "ciphertext", "wrapped_dek"))
    legacy.manifest_path.write_text("{}")
    listed = await api.client.get(url, headers=api.header)
    rows = {row["snapshot_id"]: row for row in listed.json()}
    assert rows[legacy.snapshot_id]["files_preview"] == []


@POSIX_ONLY
class TestTrackBBranchIsolation:
    @pytest.mark.asyncio
    async def test_running_settings_restart_uses_commit_and_preserves_world(
        self, trackb_env: Any
    ) -> None:
        api = trackb_env
        branch = f"{api.versioning}/branches/feat-a"
        settings = f"/api/v1/servers/{api.server_id}?branch=feat-a"

        async def start() -> dict[str, Any]:
            result = await api.client.post(
                f"{branch}/run", json={"check_os_ports": False}, headers=api.header
            )
            assert result.status_code == 201, result.text
            return result.json()

        first = await start()
        export = api.root / ".onx" / "branch-exports" / first["runtime_id"]
        _write_file(export, "world/level.dat", b"player-progress")
        before = (export / "server.properties").read_bytes()
        response = await api.client.patch(
            settings,
            json={
                "properties": {"motd": "NewBranch"},
                "java_args": [],
                "max_memory_mb": 3072,
                "min_memory_mb": 1024,
                "cpu_cores": 2,
                "cpu_affinity": "0,1",
            },
            headers=api.header,
        )
        assert response.status_code == 200, response.text
        info = GitBranchService(api.layout).get_branch(api.server_id, api.root, "feat-a")
        assert info and info.worktree_locked and info.worktree_path
        assert info.sha != first["commit_sha"]
        assert (export / "server.properties").read_bytes() == before
        dirty = info.worktree_path / "config/onx-runtime.json"
        committed = dirty.read_bytes()
        dirty.write_text('{"max_memory_mb": 6144, "cpu_cores": 4, "cpu_affinity": "3"}')
        await api.client.post(f"{branch}/stop", json={}, headers=api.header)
        second = await start()
        assert second["runtime_id"] == first["runtime_id"]
        assert second["commit_sha"] == info.sha
        assert second["memory_max_mb"] == 3072
        assert (export / "config/onx-runtime.json").read_bytes() == committed
        assert "-Xmx3072M" in (export / "user_jvm_args.txt").read_text()
        assert "motd=NewBranch" in (export / "server.properties").read_text()
        create = next(args for args in reversed(api.runner.calls) if args[0] == "create")
        assert create[create.index("--memory") + 1] == "3584m"
        assert float(create[create.index("--cpus") + 1]) == 2
        assert create[create.index("--cpuset-cpus") + 1] == "0,1"

        dirty.write_bytes(committed)
        clear = await api.client.patch(settings, json={"cpu_affinity": ""}, headers=api.header)
        assert clear.status_code == 200, clear.text
        await api.client.post(f"{branch}/stop", json={}, headers=api.header)
        api.runner.calls.clear()
        api.runner.container_spec = f"|{3584 * 1024**2}|2000000000|0,1"
        third = await start()
        assert third["runtime_id"] == first["runtime_id"]
        recreated = next(args for args in api.runner.calls if args[0] == "create")
        assert "--cpuset-cpus" not in recreated
        assert (export / "world/level.dat").read_bytes() == b"player-progress"

    @pytest.mark.asyncio
    async def test_running_catalog_edit_serializes_with_manual_commit(
        self, trackb_env: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import hashlib

        from app.modules.plugin.application import branch_plugins
        from app.modules.plugin.infrastructure.providers.base import PluginFile, PluginVersionInfo
        from app.modules.versioning.application.repo_lease import RepoLeaseManager

        api = trackb_env
        plugins = f"/api/v1/servers/{api.server_id}/plugins"
        start = await api.client.post(
            f"{api.versioning}/branches/feat-a/run",
            json={"check_os_ports": False},
            headers=api.header,
        )
        assert start.status_code == 201
        export = api.root / ".onx" / "branch-exports" / start.json()["runtime_id"]
        jar = _make_jar_bytes("Example", "1.0")
        version = PluginVersionInfo(
            project_id="example", version_id="release", name="Example", version_number="1.0",
            loaders=["paper"], game_versions=["1.20.4"], date_published="2025-01-01T00:00:00Z",
            files=[PluginFile(
                url="https://cdn.modrinth.com/data/example/release/Example.jar",
                filename="Example.jar", size_bytes=len(jar), primary=True,
                sha512=hashlib.sha512(jar).hexdigest(), sha1=hashlib.sha1(jar).hexdigest(),
            )],
        )
        downloading = asyncio.Event()
        release = asyncio.Event()

        async def download(*_args, **_kwargs):
            downloading.set()
            await release.wait()
            return jar

        provider = SimpleNamespace(
            name="modrinth", get_version=AsyncMock(return_value=version), download=download,
        )
        monkeypatch.setattr(branch_plugins, "build_plugin_catalog_provider", lambda: provider)
        waiting = asyncio.Event()
        acquire = RepoLeaseManager._acquire_flock_async

        async def signal_wait(self, server_id, deadline):
            waiting.set()
            return await acquire(self, server_id, deadline)

        install_task = asyncio.create_task(api.client.post(
            f"{plugins}/marketplace/install?branch=feat-a",
            json={"project_id": "example", "version_id": "release"},
            headers=api.header,
        ))
        try:
            await asyncio.wait_for(downloading.wait(), timeout=5)
            monkeypatch.setattr(RepoLeaseManager, "_acquire_flock_async", signal_wait)
            commit = asyncio.create_task(api.client.post(
                f"{api.versioning}/commits",
                json={"branch_name": "feat-a", "message": "Install Example"},
                headers=api.header,
            ))
            await asyncio.wait_for(waiting.wait(), timeout=5)
            assert not commit.done()
        finally:
            release.set()
            install = await install_task
        assert install.status_code == 201, install.text
        assert (await commit).status_code == 201
        assert not (export / "plugins/Example.jar").exists()
        toggle = await api.client.post(
            f"{plugins}/toggle?branch=feat-a",
            json={"plugin_id": install.json()["plugin_id"], "enabled": False},
            headers=api.header,
        )
        assert toggle.status_code == 200 and not toggle.json()["enabled"]
        delete = await api.client.delete(
            f"{plugins}/{toggle.json()['plugin_id']}?branch=feat-a", headers=api.header
        )
        assert delete.status_code == 204
        assert not (export / "plugins/Example.jar").exists()
        upload = await api.client.post(
            f"{plugins}/upload?branch=feat-a",
            files={"file": ("Example.jar", jar, "application/java-archive")},
            headers=api.header,
        )
        assert upload.status_code == 201, upload.text
        assert not (export / "plugins/Example.jar").exists()

    @pytest.mark.asyncio
    async def test_committed_override_and_lockfile_helpers_guard_missing_repo_and_bad_sha(
        self, trackb_env: Any, tmp_path: Path
    ) -> None:
        from app.modules.plugin.application.branch_plugins import resolve_branch_lockfile
        from app.modules.server.application.branch_settings import (
            load_committed_runtime_overrides,
        )

        api = trackb_env
        missing_repo = tmp_path / "no-such-repo"
        assert load_committed_runtime_overrides(missing_repo, "deadbeef") == {}
        assert load_committed_runtime_overrides(
            api.layout.repo_dir(api.server_id), "HEAD~1"
        ) == {}
        assert (
            resolve_branch_lockfile(
                "missing-srv",
                tmp_path,
                "feat-a",
                layout=api.layout,
                commit_sha="deadbeef",
            )
            is None
        )
        assert (
            resolve_branch_lockfile(
                api.server_id,
                api.root,
                "feat-a",
                layout=api.layout,
                commit_sha="HEAD~1",
            )
            is None
        )
        bad = await api.client.post(
            f"{api.versioning}/branches/feat-a/run",
            json={"check_os_ports": False, "commit_sha": "HEAD~1"},
            headers=api.header,
        )
        assert bad.status_code == 422, bad.text

    @pytest.mark.asyncio
    async def test_b1_persistent_stop_destroy_and_branch_console_routing(
        self, trackb_env: Any
    ) -> None:
        api = trackb_env
        rt = await api.client.get(f"{api.versioning}/branches/feat-a/runtime", headers=api.header)
        assert rt.status_code == 200 and rt.json()["container_provisioned"] is False
        assert (
            await api.client.get(
                f"/api/v1/servers/{api.server_id}/console?branch=feat-a", headers=api.header
            )
        ).status_code == 404

        start = await api.client.post(
            f"{api.versioning}/branches/feat-a/run",
            json={"check_os_ports": False},
            headers=api.header,
        )
        assert start.status_code == 201, start.text
        rcon_port = start.json()["port_set"]["rcon_port"]
        export_dir = api.root / ".onx" / "branch-exports" / start.json()["runtime_id"]
        assert export_dir.is_dir()

        c_res = await api.client.get(
            f"/api/v1/servers/{api.server_id}/console?branch=feat-a", headers=api.header
        )
        assert c_res.status_code == 200 and any(
            "Branch log line 1" in x for x in c_res.json()["lines"]
        )

        cmd_res = await api.client.post(
            f"/api/v1/servers/{api.server_id}/command?branch=feat-a",
            json={"command": "list"},
            headers=api.header,
        )
        assert cmd_res.status_code == 200 and cmd_res.json()["output"] == "branch-rcon:list"
        assert ("command", "list", rcon_port) in _TrackBFakeRconClient.sent

        # Stop keeps export & container; historical console readable; resume reuses ports
        assert (
            await api.client.post(
                f"{api.versioning}/branches/feat-a/stop", json={}, headers=api.header
            )
        ).status_code == 200
        assert export_dir.exists()
        rt_stopped = (
            await api.client.get(f"{api.versioning}/branches/feat-a/runtime", headers=api.header)
        ).json()
        assert (
            rt_stopped["container_provisioned"] is True
            and rt_stopped["runtime_status"] == "stopped"
        )
        assert (
            await api.client.get(
                f"/api/v1/servers/{api.server_id}/console?branch=feat-a", headers=api.header
            )
        ).status_code == 200

        resumed = await api.client.post(
            f"{api.versioning}/branches/feat-a/run",
            json={"check_os_ports": False},
            headers=api.header,
        )
        assert resumed.status_code == 201 and resumed.json()["port_set"]["rcon_port"] == rcon_port

        # Stop then Destroy wipes export and returns console to 404
        await api.client.post(f"{api.versioning}/branches/feat-a/stop", json={}, headers=api.header)
        destroy = await api.client.post(
            f"{api.versioning}/branches/feat-a/destroy", json={}, headers=api.header
        )
        assert destroy.status_code == 200 and destroy.json()["container_provisioned"] is False
        assert not export_dir.exists()
        assert (
            await api.client.get(
                f"/api/v1/servers/{api.server_id}/console?branch=feat-a", headers=api.header
            )
        ).status_code == 404

    @pytest.mark.asyncio
    async def test_b2_b5_b6_branch_plugins_isolation_disable_pruning_and_simple_intact(
        self, trackb_env: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace

        from app.api.v1.routers import plugins as plugins_router
        from app.api.v1.routers import versioning as versioning_router

        # Hermetic: branch listing enrichment and the post-merge live-sync
        # dispatch must not reach the network or swap files in this test.
        monkeypatch.setattr(
            plugins_router,
            "batch_enrich_modrinth_metadata",
            AsyncMock(return_value={}),
        )
        monkeypatch.setattr(
            versioning_router,
            "post_refresh",
            AsyncMock(return_value=SimpleNamespace(operation_id="op-test")),
        )
        api = trackb_env
        jar = _make_jar_bytes("BranchSpark", "1.2.3")

        # Main upload blocked; feat-a isolated from main
        assert (
            await api.client.post(
                f"/api/v1/servers/{api.server_id}/plugins/upload?branch=main",
                files={"file": ("BranchSpark-1.2.3.jar", jar, "application/java-archive")},
                headers=api.header,
            )
        ).status_code in (403, 409)

        up = await api.client.post(
            f"/api/v1/servers/{api.server_id}/plugins/upload?branch=feat-a",
            files={"file": ("BranchSpark-1.2.3.jar", jar, "application/java-archive")},
            headers=api.header,
        )
        assert up.status_code == 201
        pid = up.json()["plugin_id"]
        assert not (api.root / "plugins" / "BranchSpark-1.2.3.jar").exists()
        assert (
            await api.client.get(
                f"/api/v1/servers/{api.server_id}/plugins?branch=main", headers=api.header
            )
        ).json() == []

        installed = await api.client.post(
            f"{api.versioning}/commits",
            json={"branch_name": "feat-a", "message": "Install BranchSpark"},
            headers=api.header,
        )
        assert installed.status_code == 201
        st1 = await api.client.post(
            f"{api.versioning}/branches/feat-a/run",
            json={"check_os_ports": False},
            headers=api.header,
        )
        assert st1.status_code == 201
        exp_dir = api.root / ".onx" / "branch-exports" / st1.json()["runtime_id"]
        assert (exp_dir / "plugins" / "BranchSpark-1.2.3.jar").is_file()

        assert (
            await api.client.post(
                f"/api/v1/servers/{api.server_id}/plugins/{pid}/disable?branch=feat-a",
                headers=api.header,
            )
        ).status_code == 200
        feat_items = (
            await api.client.get(
                f"/api/v1/servers/{api.server_id}/plugins?branch=feat-a", headers=api.header
            )
        ).json()
        assert (
            feat_items[0]["status"] == "disabled" and feat_items[0]["is_disabled_on_disk"] is True
        )

        assert (exp_dir / "plugins" / "BranchSpark-1.2.3.jar").is_file()
        disabled = await api.client.post(
            f"{api.versioning}/commits",
            json={"branch_name": "feat-a", "message": "Disable BranchSpark"},
            headers=api.header,
        )
        assert disabled.status_code == 201
        await api.client.post(f"{api.versioning}/branches/feat-a/stop", json={}, headers=api.header)
        st2 = await api.client.post(
            f"{api.versioning}/branches/feat-a/run",
            json={"check_os_ports": False},
            headers=api.header,
        )
        assert st2.status_code == 201
        assert not (exp_dir / "plugins" / "BranchSpark-1.2.3.jar").exists()
        assert (exp_dir / "plugins" / "BranchSpark-1.2.3.jar.disabled").is_file()

        # Merge disabled plugin into main when main had active jar -> active jar pruned on main!
        await api.client.post(f"{api.versioning}/branches/feat-a/stop", json={}, headers=api.header)
        (api.root / "plugins" / "BranchSpark-1.2.3.jar").write_bytes(jar)
        mg = await api.client.post(
            f"{api.versioning}/commits/merge",
            json={
                "target_branch_name": "main",
                "source_branch_name": "feat-a",
                "message": "Merge disabled plugin",
                "force": True,
                "force_bypass_protection": True,
                "force_reason": "sync",
            },
            headers=api.header,
        )
        assert mg.status_code == 201, mg.text
        # The post-merge live-sync dispatch is mocked above, so live
        # plugins/ pruning does not run here; main's Git lockfile
        # immediately records the disabled plugin state.
        assert (api.root / "plugins" / "BranchSpark-1.2.3.jar").is_file()
        main_items = (
            await api.client.get(
                f"/api/v1/servers/{api.server_id}/plugins?branch=main", headers=api.header
            )
        ).json()
        assert any(
            p["status"] == "disabled" and p["is_disabled_on_disk"] is True
            for p in main_items
        )

        # Toggle + delete on staging branch and auto-merge enabled addon into main
        br = "setup-initial-addons"
        assert (
            await api.client.post(
                f"{api.versioning}/branches", json={"name": br}, headers=api.header
            )
        ).status_code == 201
        addon_jar = _make_jar_bytes("InitialAddon", "1.0.0")
        up_a = await api.client.post(
            f"/api/v1/servers/{api.server_id}/plugins/upload?branch={br}",
            files={"file": ("InitialAddon-1.0.0.jar", addon_jar, "application/java-archive")},
            headers=api.header,
        )
        assert up_a.status_code == 201
        tog = await api.client.post(
            f"/api/v1/servers/{api.server_id}/plugins/toggle?branch={br}",
            json={"plugin_id": up_a.json()["plugin_id"], "enabled": False},
            headers=api.header,
        )
        assert tog.status_code == 200 and tog.json()["enabled"] is False
        assert (
            await api.client.delete(
                f"/api/v1/servers/{api.server_id}/plugins/{tog.json()['plugin_id']}?branch={br}",
                headers=api.header,
            )
        ).status_code == 204
        # Re-upload enabled, commit, force-merge into main, delete branch -> live jar exists on main
        await api.client.post(
            f"/api/v1/servers/{api.server_id}/plugins/upload?branch={br}",
            files={"file": ("InitialAddon-1.0.0.jar", addon_jar, "application/java-archive")},
            headers=api.header,
        )
        assert (
            await api.client.post(
                f"{api.versioning}/commits",
                json={"branch_name": br, "message": "Install initial addons"},
                headers=api.header,
            )
        ).status_code == 201
        assert (
            await api.client.post(
                f"{api.versioning}/commits/merge",
                json={
                    "target_branch_name": "main",
                    "source_branch_name": br,
                    "message": "Auto-merge initial addons",
                    "force": True,
                    "force_bypass_protection": True,
                    "force_reason": "setup",
                },
                headers=api.header,
            )
        ).status_code == 201
        assert (
            await api.client.delete(f"{api.versioning}/branches/{br}", headers=api.header)
        ).status_code == 200
        main_after_merge = (
            await api.client.get(
                f"/api/v1/servers/{api.server_id}/plugins?branch=main", headers=api.header
            )
        ).json()
        assert any(
            p["name"] == "InitialAddon" and p["status"] == "enabled"
            for p in main_after_merge
        )

        # Simple mode stays Git-free (409 on versioning) and accepts live plugin upload
        assert (
            await api.client.get(
                f"/api/v1/servers/{api.simple_id}/versioning/branches", headers=api.header
            )
        ).status_code == 409
        assert (
            await api.client.post(
                f"/api/v1/servers/{api.simple_id}/plugins/upload",
                files={
                    "file": (
                        "SimplePlugin-1.0.0.jar",
                        _make_jar_bytes("SimplePlugin"),
                        "application/java-archive",
                    )
                },
                headers=api.header,
            )
        ).status_code == 201
        assert (api.simple_root / "plugins" / "SimplePlugin-1.0.0.jar").exists()

    @pytest.mark.asyncio
    async def test_b3_settings_branch_isolation_pending_merge_discard_and_conflict(
        self, trackb_env: Any
    ) -> None:
        api = trackb_env

        # Working branch edit leaves main untouched
        assert (
            await api.client.patch(
                f"/api/v1/servers/{api.server_id}?branch=feat-a",
                json={
                    "min_memory_mb": 1536,
                    "properties": {"motd": "FeatAMotd", "max-players": 42},
                },
                headers=api.header,
            )
        ).status_code == 200
        feat_s = (
            await api.client.get(
                f"/api/v1/servers/{api.server_id}?branch=feat-a", headers=api.header
            )
        ).json()
        assert (feat_s["motd"], feat_s["max_players"], feat_s["min_memory_mb"]) == (
            "FeatAMotd",
            42,
            1536,
        )
        assert (
            await api.client.get(f"/api/v1/servers/{api.server_id}?branch=main", headers=api.header)
        ).json()["motd"] == "MainWorld"

        # Main edit queues settings/... branch + discard + re-queue & auto-merge on restart
        assert (
            await api.client.patch(
                f"/api/v1/servers/{api.server_id}?branch=main",
                json={"properties": {"motd": "QueuedMainMotd"}},
                headers=api.header,
            )
        ).status_code == 200
        pending = (
            await api.client.get(f"/api/v1/servers/{api.server_id}", headers=api.header)
        ).json()["pending_settings_branch"]
        assert pending is not None and pending["branch_name"].startswith("settings/")

        del_res = await api.client.delete(
            f"/api/v1/servers/{api.server_id}/settings/pending", headers=api.header
        )
        assert del_res.status_code == 200 and del_res.json()["discarded"] is True

        await api.client.patch(
            f"/api/v1/servers/{api.server_id}?branch=main",
            json={"properties": {"motd": "MergedOnRestart"}},
            headers=api.header,
        )
        applied = await auto_merge_pending_settings_on_restart(api.server_id, layout=api.layout)
        assert len(applied) == 1
        main_after = (
            await api.client.get(f"/api/v1/servers/{api.server_id}", headers=api.header)
        ).json()
        assert (
            main_after["pending_settings_branch"] is None
            and main_after["motd"] == "MergedOnRestart"
        )

        # Conflicting main commit marks pending settings branch needs_resolution
        await api.client.patch(
            f"/api/v1/servers/{api.server_id}?branch=main",
            json={"properties": {"max-players": 55}},
            headers=api.header,
        )
        info = GitBranchService(api.layout).get_branch(api.server_id, api.root, "main")
        assert info is not None and info.worktree_path is not None
        props = Path(info.worktree_path) / "server.properties"
        props.write_text(
            props.read_text(encoding="utf-8").replace("max-players=20", "max-players=99"),
            encoding="utf-8",
        )
        _worktree_git(Path(info.worktree_path), "add", "server.properties")
        _worktree_git(
            Path(info.worktree_path),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "conflicting main change",
        )
        with pytest.raises(Exception, match="."):
            await auto_merge_pending_settings_on_restart(api.server_id, layout=api.layout)
        async with database.session_factory() as session:
            row = (
                (
                    await session.execute(
                        select(ServerBranchModel).where(
                            ServerBranchModel.server_id == api.server_id,
                            ServerBranchModel.pending_merge_on_restart.is_(True),
                        )
                    )
                )
                .scalars()
                .first()
            )
            assert row is not None and row.pending_merge_status == "needs_resolution"

    @pytest.mark.asyncio
    async def test_b4_per_branch_exposure_cgnat_and_stop_teardown(
        self, trackb_env: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.exposure.application import commands as exp_cmds
        from app.modules.exposure.infrastructure.upnp import UPnPResult

        api = trackb_env
        start = await api.client.post(
            f"{api.versioning}/branches/feat-a/run",
            json={"check_os_ports": False},
            headers=api.header,
        )
        assert start.status_code == 201
        game_port = start.json()["port_set"]["game_port"]

        # Cloudflare Quick tunnel blocked on raw TCP Minecraft servers
        assert (
            await api.client.put(
                f"/api/v1/servers/{api.server_id}/exposure?branch=feat-a",
                json={
                    "method": "cloudflare_tcp",
                    "desired_state": "ENABLED",
                    "cloudflare_mode": "quick",
                    "acknowledged_warning": True,
                },
                headers=api.header,
            )
        ).status_code == 422

        async def _ok_map(_self: Any, *_a: Any, **_k: Any) -> Any:
            return UPnPResult(success=True, external_ip="203.0.113.42", external_port=game_port)

        async def _del_map(_self: Any, *_a: Any, **_k: Any) -> bool:
            return True

        monkeypatch.setattr(exp_cmds.AsyncUPnPService, "attempt_mapping", _ok_map)
        monkeypatch.setattr(exp_cmds.AsyncUPnPService, "delete_mapping", _del_map)

        assert (
            await api.client.put(
                f"/api/v1/servers/{api.server_id}/exposure?branch=feat-a",
                json={"method": "port_forward", "desired_state": "ENABLED"},
                headers=api.header,
            )
        ).status_code == 200
        exp = (
            await api.client.get(
                f"/api/v1/servers/{api.server_id}/exposure?branch=feat-a", headers=api.header
            )
        ).json()
        assert exp["branch_name"] == "feat-a" and exp["allocated_game_port"] == game_port
        assert exp["targets"][0]["public_address"] == f"203.0.113.42:{game_port}"
        assert (
            await api.client.get(
                f"/api/v1/servers/{api.server_id}/exposure?branch=main", headers=api.header
            )
        ).json()["method"] == "none"

        # Stop defers branch exposure: saved ENABLED intent is preserved for
        # automatic re-activation on the next start, with no stale address.
        await api.client.post(f"{api.versioning}/branches/feat-a/stop", json={}, headers=api.header)
        stopped_exp = (
            await api.client.get(
                f"/api/v1/servers/{api.server_id}/exposure?branch=feat-a", headers=api.header
            )
        ).json()
        assert stopped_exp["desired_state"] == "ENABLED"
        assert stopped_exp["targets"][0]["status"] == "PENDING_START"
        assert stopped_exp["targets"][0]["public_address"] is None

        # CGNAT detection with SRV hint
        await api.client.post(
            f"{api.versioning}/branches/feat-a/run",
            json={"check_os_ports": False},
            headers=api.header,
        )

        async def _cgnat_map(_self: Any, *_a: Any, **_k: Any) -> Any:
            return UPnPResult(
                success=False,
                external_ip="100.64.5.9",
                error_code="CGNAT_DETECTED",
                error_message="Router reported CGNAT WAN IP 100.64.5.9",
            )

        monkeypatch.setattr(exp_cmds.AsyncUPnPService, "attempt_mapping", _cgnat_map)
        assert (
            await api.client.put(
                f"/api/v1/servers/{api.server_id}/exposure?branch=feat-a",
                json={
                    "method": "port_forward",
                    "desired_state": "ENABLED",
                    "subdomain_prefix": "play",
                    "base_domain": "example.com",
                    "srv_record_enabled": True,
                },
                headers=api.header,
            )
        ).status_code == 200
        cgnat_body = (
            await api.client.get(
                f"/api/v1/servers/{api.server_id}/exposure?branch=feat-a", headers=api.header
            )
        ).json()
        assert cgnat_body["upnp_status"] == "CGNAT_DETECTED"
        assert cgnat_body["detected_wan_ip"] == "100.64.5.9"
        assert cgnat_body["srv_record_hint"] is not None

    @pytest.mark.asyncio
    async def test_b7_b8_b9_simple_rcon_and_branch_modrinth_loader_and_client_only_guards(
        self, trackb_env: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.plugin.application import branch_plugins
        from app.modules.plugin.infrastructure.providers.base import (
            PluginFile,
            PluginProject,
            PluginVersionInfo,
        )
        from app.modules.server.infrastructure.providers import provider_factory
        from app.modules.versioning.domain.lockfile import parse_lockfile

        api = trackb_env

        # B.7: Simple-mode /command returns RCON output via Docker provider
        async with database.session_factory() as session:
            srv = await session.get(ServerModel, api.simple_id)
            assert srv is not None
            srv.status = "running"
            await session.commit()

        class _FakeDockerProvider:
            async def execute_command(self, _handle: Any, cmd: str) -> str:
                return f"Plugins (1): TestPlugin [{cmd}]"

        monkeypatch.setattr(provider_factory, "get", lambda _name: _FakeDockerProvider())
        cmd_r = await api.client.post(
            f"/api/v1/servers/{api.simple_id}/command",
            json={"command": "plugins"},
            headers=api.header,
        )
        assert (
            cmd_r.status_code == 200
            and cmd_r.json()["output"] == "Plugins (1): TestPlugin [plugins]"
        )

        # B.8: Modrinth install rejects Fabric jar masquerading on Paper
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(
                "fabric.mod.json", '{"id": "fabric-leak", "name": "FabricLeak", "version": "1.0.0"}'
            )
        fabric_bytes = buf.getvalue()

        class _FakeFabricProvider:
            name = "modrinth"

            async def get_version(self, version_id: str) -> PluginVersionInfo:
                return PluginVersionInfo(
                    version_id=version_id,
                    project_id="proj-leak",
                    name="FabricLeak 1.0",
                    version_number="1.0.0",
                    game_versions=["1.21"],
                    loaders=["paper"],
                    files=[
                        PluginFile(
                            url="https://cdn.modrinth.com/data/proj-leak/1.0/FabricLeak.jar",
                            filename="FabricLeak.jar",
                            size_bytes=len(fabric_bytes),
                            sha1="a" * 40,
                            primary=True,
                        )
                    ],
                    dependencies=[],
                )

            async def download(self, _url: str, **_kwargs: Any) -> bytes:
                return fabric_bytes

        monkeypatch.setattr(
            branch_plugins, "build_plugin_catalog_provider", lambda *_a, **_k: _FakeFabricProvider()
        )
        r_b8 = await api.client.post(
            f"/api/v1/servers/{api.server_id}/plugins/marketplace/install?branch=feat-a",
            json={"project_id": "proj-leak", "version_id": "v-leak"},
            headers=api.header,
        )
        assert r_b8.status_code == 422 and r_b8.json()["code"] == "NO_COMPATIBLE_VERSION"

        # B.9: Modrinth install rejects client-only mod before download & preserves lockfile
        from dataclasses import replace as _dc_replace

        from app.modules.versioning.domain.lockfile import LoaderRef as _LoaderRef
        from app.modules.versioning.domain.lockfile import dump_lockfile as _dump_lf

        async with database.session_factory() as session:
            srv_adv = await session.get(ServerModel, api.server_id)
            assert srv_adv is not None
            srv_adv.server_type = ServerType.FABRIC.value
            await session.commit()
        dev_lock_path = api.root / ".onx" / "worktrees" / "feat-a" / "onx-jars.lock.json"
        cur_lf = parse_lockfile(dev_lock_path.read_bytes())
        dev_lock_path.write_bytes(
            _dump_lf(
                _dc_replace(
                    cur_lf,
                    loader=_LoaderRef(id="fabric", version="0.16.14"),
                    lec=None,
                )
            )
        )

        class _FakeClientOnlyProvider:
            name = "modrinth"

            async def get_project(self, project_id: str) -> PluginProject:
                return PluginProject(
                    project_id=project_id,
                    slug="e4mc",
                    title="e4mc",
                    server_side="unsupported",
                    client_side="required",
                )

            async def get_version(self, version_id: str) -> PluginVersionInfo:
                return PluginVersionInfo(
                    version_id=version_id,
                    project_id="qANg5Jrr",
                    name="e4mc 6.2.3",
                    version_number="6.2.3",
                    game_versions=["1.21"],
                    loaders=["fabric"],
                    files=[
                        PluginFile(
                            url="https://cdn.modrinth.com/data/qANg5Jrr/6.2.3/e4mc.jar",
                            filename="e4mc.jar",
                            size_bytes=128,
                            sha1="b" * 40,
                            primary=True,
                        )
                    ],
                    dependencies=[],
                )

            async def download(self, _url: str, **_kwargs: Any) -> bytes:
                raise AssertionError(
                    "Should reject before downloading when server_side=unsupported"
                )

        monkeypatch.setattr(
            branch_plugins,
            "build_plugin_catalog_provider",
            lambda *_a, **_k: _FakeClientOnlyProvider(),
        )
        r_b9 = await api.client.post(
            f"/api/v1/servers/{api.server_id}/plugins/marketplace/install?branch=feat-a",
            json={"project_id": "qANg5Jrr", "version_id": "v-e4mc"},
            headers=api.header,
        )
        assert r_b9.status_code == 422 and r_b9.json()["code"] == "CLIENT_ONLY_MOD"
        dev_lock = api.root / ".onx" / "worktrees" / "feat-a" / "onx-jars.lock.json"
        assert all(f.path != "mods/e4mc.jar" for f in parse_lockfile(dev_lock.read_bytes()).files)

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_create_branch_from_exact_commit_sha_and_reject_invalid_input(
        self, trackb_env: Any
    ) -> None:
        from app.modules.versioning.domain.lockfile import (
            LoaderRef,
            LockfileV21,
            dump_lockfile,
            parse_lockfile,
        )

        api = trackb_env
        # Create a branch, commit two distinct states, and verify branching from the
        # older commit checks out that exact historical state (not HEAD / main).
        r_seed = await api.client.post(
            f"/api/v1/servers/{api.server_id}/versioning/branches",
            json={"name": "hist-src"},
            headers=api.header,
        )
        assert r_seed.status_code == 201, r_seed.text

        src_wt = api.root / ".onx" / "worktrees" / "hist-src"
        (src_wt / "server.properties").write_text("motd=Historical Commit 1\n", encoding="utf-8")
        lf_v1 = LockfileV21(
            format=2,
            mc="1.20.6",
            loader=LoaderRef(id="paper", version="151"),
            base_overrides={},
            files=(),
        )
        (src_wt / "onx-jars.lock.json").write_bytes(dump_lockfile(lf_v1))
        c1_res = await api.client.post(
            f"/api/v1/servers/{api.server_id}/versioning/commits",
            json={"branch_name": "hist-src", "message": "Historical snapshot v1"},
            headers=api.header,
        )
        assert c1_res.status_code == 201, c1_res.text
        c1_sha = c1_res.json()["commit_id"]

        (src_wt / "server.properties").write_text("motd=Newer Commit 2\n", encoding="utf-8")
        lf_v2 = LockfileV21(
            format=2,
            mc="1.21.4",
            loader=LoaderRef(id="paper", version="222"),
            base_overrides={},
            files=(),
        )
        (src_wt / "onx-jars.lock.json").write_bytes(dump_lockfile(lf_v2))
        c2_res = await api.client.post(
            f"/api/v1/servers/{api.server_id}/versioning/commits",
            json={"branch_name": "hist-src", "message": "Newer snapshot v2"},
            headers=api.header,
        )
        assert c2_res.status_code == 201, c2_res.text
        assert c2_res.json()["commit_id"] != c1_sha

        # Create branch pinned strictly to c1_sha
        r_pinned = await api.client.post(
            f"/api/v1/servers/{api.server_id}/versioning/branches",
            json={"name": "hotfix-v1", "from_commit": c1_sha},
            headers=api.header,
        )
        assert r_pinned.status_code == 201, r_pinned.text
        assert r_pinned.json()["head_commit_sha"] == c1_sha

        hotfix_wt = api.root / ".onx" / "worktrees" / "hotfix-v1"
        assert (hotfix_wt / "server.properties").read_text(encoding="utf-8") == (
            "motd=Historical Commit 1\n"
        )
        assert parse_lockfile((hotfix_wt / "onx-jars.lock.json").read_bytes()).mc == "1.20.6"

        branches_res = await api.client.get(
            f"/api/v1/servers/{api.server_id}/versioning/branches",
            headers=api.header,
        )
        assert branches_res.status_code == 200
        by_name = {b["name"]: b for b in branches_res.json()}
        assert by_name["hotfix-v1"]["head_commit_id"] == c1_sha
        assert by_name["hotfix-v1"]["minecraft_version"] == "1.20.6"

        # Reject flag injection and invalid SHA formats cleanly (422)
        for bad_sha in ("--help", "HEAD~1", "not-a-sha", "abc"):
            r_bad = await api.client.post(
                f"/api/v1/servers/{api.server_id}/versioning/branches",
                json={"name": "bad-branch", "from_commit": bad_sha},
                headers=api.header,
            )
            assert r_bad.status_code == 422, f"{bad_sha}: {r_bad.status_code} {r_bad.text}"

        # Reject well-formed hex SHA that does not exist in the repo (404)
        r_missing = await api.client.post(
            f"/api/v1/servers/{api.server_id}/versioning/branches",
            json={"name": "missing-sha-branch", "from_commit": "deadbeef" * 5},
            headers=api.header,
        )
        assert r_missing.status_code == 404, r_missing.text


# =============================================================================
# 4. Branch Runtime Engine, Booting Status, Admission Control,
#    Port Sets & Allocator, Data Templates Quiescent Clone
# =============================================================================


class TestBranchRuntimeAdmission:
    @pytest.mark.asyncio
    async def test_branch_admission_windows_fail_closed_and_constants(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert BRANCH_MEMORY_FLOOR_MB == 2048
        assert LIGHTWEIGHT_BRANCH_MEMORY_FLOOR_MB == 1024
        assert BRANCH_DEFAULT_MEMORY_MB == 4096
        assert MAX_CONCURRENT_BRANCH_RUNS_LIMIT == 3

        monkeypatch.setattr(os, "name", "nt")
        with pytest.raises(ServerModeVersioningDisabledError):
            await admit_branch_runtime(server_id="srv-1", branch_name="w", commit_sha="j" * 40)

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_branch_admission_caps_same_branch_memory_floors_headroom_and_concurrency(
        self, tmp_path: Path
    ) -> None:
        engine = database._engine
        assert engine is not None
        await _seed_rich_server(
            "srv-adm-1",
            tmp_path / "srv-adm-1",
            server_type="paper",
            memory_max_mb=4096,
            cpu_cores=4,
            max_concurrent_branch_runs=1,
        )
        await _seed_rich_server(
            "srv-adm-2",
            tmp_path / "srv-adm-2",
            server_type="paper",
            memory_max_mb=4096,
            cpu_cores=4,
        )
        await _seed_rich_server(
            "srv-adm-3",
            tmp_path / "srv-adm-3",
            server_type="paper",
            memory_max_mb=4096,
            cpu_cores=4,
            max_concurrent_branch_runs=1,
        )

        # Resource floor resolution
        sched = RuntimeAdmissionScheduler()
        _, mx_def, _ = sched.resolve_branch_resources(
            server_type="paper", server_memory_max_mb=None, requested_memory_mb=None
        )
        assert mx_def == BRANCH_DEFAULT_MEMORY_MB
        with pytest.raises(ValidationError):
            sched.resolve_branch_resources(
                server_type="paper", server_memory_max_mb=None, requested_memory_mb=1024
            )
        with pytest.raises(ValidationError):
            sched.resolve_branch_resources(
                server_type="vanilla", server_memory_max_mb=None, requested_memory_mb=512
            )
        assert (
            sched.resolve_branch_resources(
                server_type="vanilla", server_memory_max_mb=None, requested_memory_mb=1024
            )[1]
            == 1024
        )
        assert (
            sched.resolve_branch_resources(
                server_type="forge", server_memory_max_mb=1024, requested_memory_mb=None
            )[1]
            >= BRANCH_MEMORY_FLOOR_MB
        )
        assert (
            sched.resolve_branch_resources(
                server_type="velocity", server_memory_max_mb=512, requested_memory_mb=None
            )[1]
            >= LIGHTWEIGHT_BRANCH_MEMORY_FLOOR_MB
        )

        # Global headroom denial
        with (
            patch("psutil.virtual_memory", return_value=SimpleNamespace(available=0)),
            patch("os.cpu_count", return_value=1),
            pytest.raises(InsufficientResourcesError),
        ):
            await admit_branch_runtime(
                server_id="srv-adm-1", branch_name="hr", commit_sha="h" * 40, engine=engine
            )

        p1, p2 = _big_headroom()
        with p1, p2:
            # Default cap=1: names running branch, hides raw id; same branch raises active error
            d1 = await admit_branch_runtime(
                server_id="srv-adm-1", branch_name="b1", commit_sha="a" * 40, engine=engine
            )
            assert d1.server_branch_cap == 1 and d1.pids_limit == 2048
            assert d1.memory_min_mb == min(1024, d1.memory_max_mb)

            with pytest.raises(BranchRuntimeActiveError):
                await admit_branch_runtime(
                    server_id="srv-adm-1", branch_name="b1", commit_sha="a" * 40, engine=engine
                )

            with pytest.raises(BranchConcurrencyLimitError) as ei:
                await admit_branch_runtime(
                    server_id="srv-adm-1", branch_name="b2", commit_sha="b" * 40, engine=engine
                )
            assert "Branch 'b1' is already running" in str(ei.value)
            assert "Stop 'b1' first" in str(ei.value)
            assert "srv-adm-1" not in str(ei.value)

            # Configurable cap up to 3; >3 rejected with ValidationError
            for i in range(3):
                d = await admit_branch_runtime(
                    server_id="srv-adm-2",
                    branch_name=f"br{i}",
                    commit_sha="c" * 40,
                    max_concurrent_branch_runs=3,
                    engine=engine,
                )
                assert d.server_branch_cap == 3
            with pytest.raises(BranchConcurrencyLimitError):
                await admit_branch_runtime(
                    server_id="srv-adm-2",
                    branch_name="brx",
                    commit_sha="d" * 40,
                    max_concurrent_branch_runs=3,
                    engine=engine,
                )
            with pytest.raises(ValidationError):
                await admit_branch_runtime(
                    server_id="srv-adm-2",
                    branch_name="bry",
                    commit_sha="e" * 40,
                    max_concurrent_branch_runs=5,
                    engine=engine,
                )

            # Concurrent gather serializes to 1 success + 2 BranchConcurrencyLimitError
            async def _attempt(name: str) -> Any:
                try:
                    return await admit_branch_runtime(
                        server_id="srv-adm-3", branch_name=name, commit_sha="i" * 40, engine=engine
                    )
                except Exception as exc:
                    return exc

            results = await asyncio.gather(_attempt("c1"), _attempt("c2"), _attempt("c3"))
            assert len([r for r in results if not isinstance(r, Exception)]) == 1
            failures = [r for r in results if isinstance(r, Exception)]
            assert len(failures) == 2 and all(
                isinstance(f, BranchConcurrencyLimitError) for f in failures
            )


@POSIX_ONLY
class TestPortSetsAndAllocator:
    def test_host_port_set_validation_properties_bindings_and_host_socket_probe(self) -> None:
        ps = HostPortSet(
            game_port=25600, rcon_port=25601, query_port=25602, plugin_ports={"voice_chat": 25603}
        )
        assert ps.all_host_ports() == {25600, 25601, 25602, 25603}
        assert (ps.container_game_port, ps.container_rcon_port) == (25565, 25575)

        with pytest.raises(ValidationError):
            HostPortSet(game_port=25600, rcon_port=25600)
        with pytest.raises(ValidationError):
            HostPortSet(game_port=80, rcon_port=25601)
        with pytest.raises(ValidationError):
            HostPortSet(game_port=25600, rcon_port=25601, plugin_ports={"Bad": 25602})

        props = HostPortSet(game_port=25600, rcon_port=25601, query_port=25602).to_panel_properties(
            "secret"
        )
        assert props["server-port"] == "25565" and props["rcon.port"] == "25575"
        assert props["rcon.password"] == "secret" and props["query.port"] == "25602"

        bindings = HostPortSet(game_port=25600, rcon_port=25601).to_docker_port_bindings()
        assert "25600:25565" in bindings and "127.0.0.1:25601:25575" in bindings

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen(1)
            assert is_host_port_free(sock.getsockname()[1]) is False

    @pytest.mark.asyncio
    async def test_atomic_validation_allocation_conflicts_excludes_and_exhaustion(self) -> None:
        async with database.session_factory() as session:
            # Disjoint allocations
            await validate_port_set_atomic(
                session, HostPortSet(game_port=25600, rcon_port=25601), check_os_ports=False
            )
            a = await allocate_port_set(session, check_os_ports=False)
            b = await allocate_port_set(session, check_os_ports=False)
            assert a.all_host_ports().isdisjoint(b.all_host_ports())

            # Conflict vs ServerModel.port + exhaustion
            session.add(
                ServerModel(
                    id="s-port",
                    name="s-port",
                    minecraft_version="1.20",
                    root_path="/tmp",
                    working_directory="/tmp",
                    startup_jar="x.jar",
                    port=26600,
                )
            )
            # Conflict vs ServerBranchModel, ServerRuntimeModel, ServerTestRunModel
            session.add(
                ServerBranchModel(
                    id="b-port",
                    server_id="s-port",
                    name="main",
                    head_commit_id="c1",
                    port_set_json={"game_port": 26610, "rcon_port": 26611},
                )
            )
            session.add(
                ServerCommitModel(
                    id="c1", server_id="s-port", message="base", manifest_json={}
                )
            )
            await session.flush()
            session.add(
                ServerRuntimeModel(
                    id="rt-port",
                    server_id="s-port",
                    commit_id="c1",
                    status="running",
                    port_set_json={"game_port": 26620, "rcon_port": 26621},
                )
            )
            session.add(
                ServerTestRunModel(
                    id="run-port",
                    server_id="s-port",
                    commit_id="c1",
                    status="PENDING",
                    port_set_json={"game_port": 26630, "rcon_port": 26631},
                )
            )
            await session.commit()

            for busy_port in (26600, 26610, 26620, 26630):
                with pytest.raises(DuplicatePortSetError):
                    await validate_port_set_atomic(
                        session,
                        HostPortSet(game_port=busy_port, rcon_port=busy_port + 5),
                        check_os_ports=False,
                    )

            # Self-exclusion allows branch/runtime to retain their own port set
            await validate_port_set_atomic(
                session,
                HostPortSet(game_port=26610, rcon_port=26611),
                exclude_branch_id="b-port",
                check_os_ports=False,
            )
            await validate_port_set_atomic(
                session,
                HostPortSet(game_port=26620, rcon_port=26621),
                exclude_runtime_id="rt-port",
                check_os_ports=False,
            )

            # Live OS socket conflict
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", 0))
                sock.listen(1)
                bound = sock.getsockname()[1]
                other = bound + 1 if bound < 65535 else bound - 1
                with pytest.raises(DuplicatePortSetError):
                    await validate_port_set_atomic(
                        session, HostPortSet(game_port=bound, rcon_port=other), check_os_ports=True
                    )

            # Range exhaustion
            with pytest.raises(PortAllocationExhaustedError):
                await allocate_port_set(
                    session, start_port=26600, end_port=26600, check_os_ports=False
                )


class _FakeContainerState:
    def __init__(self, running: bool = False) -> None:
        self._running = running

    def is_running(self) -> bool:
        return self._running


class _FakeQuiescentRcon:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def save_off(self) -> str:
        self.calls.append("save-off")
        return "ok"

    async def save_all_flush(self, timeout: float = 30.0) -> str:  # noqa: ARG002
        self.calls.append("save-all")
        return "Saved the game"

    async def save_on(self) -> str:
        self.calls.append("save-on")
        return "ok"


class _FakeSaveOffStore:
    def __init__(self) -> None:
        self.active = False

    async def set_save_off_active(self, server_id: str, active: bool) -> None:  # noqa: ARG002
        self.active = active


class TestDataTemplatesQuiescentClone:
    def test_class_e_matrix_inclusions_and_exclusions(self, tmp_path: Path) -> None:
        src = tmp_path / "server"
        _write_file(src, "world/serverconfig/forge.toml", "x")
        _write_file(src, "plugins/LuckPerms/luckperms-h2.db", b"db")
        _write_file(src, "config/a.toml", "a")
        _write_file(src, "ops.json", "{}")
        _write_file(src, "server.properties", "p")
        _write_file(src, "world/datapacks/pack/pack.mcmeta", "{}")
        _write_file(src, "world/level.dat", b"l")

        files = _iter_class_e_files(src)
        assert {
            "world/serverconfig/forge.toml",
            "plugins/LuckPerms/luckperms-h2.db",
            "world/level.dat",
        } <= set(files)
        for excluded in ("config/a.toml", "ops.json", "server.properties"):
            assert excluded not in files

    @POSIX_ONLY
    def test_class_e_symlink_raises_escape_error(self, tmp_path: Path) -> None:
        src = tmp_path / "server-sym"
        _write_file(src, "world/level.dat", b"l")
        (src / "world" / "evil.dat").symlink_to(src / "world" / "level.dat")
        with pytest.raises(SymlinkEscapeError):
            _iter_class_e_files(src)

    @pytest.mark.asyncio
    async def test_persist_template_async_inserts_row(self, tmp_path: Path) -> None:
        async with database.session_factory() as session:
            await _persist_template_async(
                session, "srv1", "tmpl1", tmp_path / "storage", 1, 5, "sha", "main", "ready"
            )
            rows = (await session.execute(select(ServerDataTemplateModel))).scalars().all()
            assert len(rows) == 1

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_stopped_reflink_two_pass_delta_and_timeout_clones(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout = _make_host_layout(tmp_path)
        src = tmp_path / "server"
        _write_file(src, "world/level.dat", b"level")
        _write_file(src, "world/region/r.0.0.mca", b"region")
        _write_file(src, "mods/a.jar", b"mod")
        _write_file(src, "session.lock", b"lock")
        svc = DataTemplateService(layout=layout)

        # 1. Stopped clone
        out_stopped = await svc.clone(
            server_id="srv1",
            source_root=src,
            template_id="tmpl-stopped",
            container_state=_FakeContainerState(False),
        )
        assert (out_stopped / "world" / "level.dat").exists()
        assert (out_stopped / ".onx-complete.json").exists()
        assert not (out_stopped / "mods" / "a.jar").exists()
        assert not (out_stopped / "session.lock").exists()

        # 2. Running reflink clone
        with monkeypatch.context() as mp:
            mp.setattr(dt_module, "_probe_reflink_support", lambda *_a, **_k: True)
            mp.setattr(dt_module, "_try_reflink_fd", lambda *_a, **_k: True)
            rcon, store = _FakeQuiescentRcon(), _FakeSaveOffStore()
            out_ref = await svc.clone(
                server_id="srv1",
                source_root=src,
                template_id="tmpl-reflink",
                rcon=rcon,
                container_state=_FakeContainerState(True),
                save_off_store=store,
            )
            assert rcon.calls == ["save-off", "save-all", "save-on"]
            assert store.active is False and (out_ref / ".onx-complete.json").exists()

        # 3. Two-pass (no reflink): happy path, flush fail, 60s cap, 30s timeout, delta+delete
        monkeypatch.setattr(dt_module, "_probe_reflink_support", lambda *_a, **_k: False)

        rcon_tp = _FakeQuiescentRcon()
        out_tp = await svc.clone(
            server_id="srv1",
            source_root=src,
            template_id="tmpl-tp",
            rcon=rcon_tp,
            container_state=_FakeContainerState(True),
            save_off_store=_FakeSaveOffStore(),
        )
        assert "save-on" in rcon_tp.calls and (out_tp / ".onx-complete.json").exists()

        class _BadFlushRcon(_FakeQuiescentRcon):
            async def save_all_flush(self, timeout: float = 30.0) -> str:  # noqa: ARG002
                self.calls.append("save-all")
                return "nope"

        with pytest.raises(HotCloneRefusedError):
            await svc.clone(
                server_id="srv1",
                source_root=src,
                template_id="tmpl-badflush",
                rcon=_BadFlushRcon(),
                container_state=_FakeContainerState(True),
                save_off_store=_FakeSaveOffStore(),
            )

        # 60s save-off cap raises, calls save-on, cleans up staging
        class _CapRcon(_FakeQuiescentRcon):
            async def save_all_flush(self, timeout: float = 30.0) -> str:  # noqa: ARG002
                self.calls.append("save-all")
                (src / "world" / "level.dat").write_bytes(b"level-mutated-cap")
                return "Saved the game"

        rcon_cap = _CapRcon()
        cap_times = iter([0.0, 5.0, 70.0, 70.0])
        with pytest.raises(HotCloneRefusedError):
            await svc.clone(
                server_id="srv1",
                source_root=src,
                template_id="tmpl60",
                rcon=rcon_cap,
                container_state=_FakeContainerState(True),
                save_off_store=_FakeSaveOffStore(),
                clock=lambda: next(cap_times),
            )
        assert "save-on" in rcon_cap.calls
        assert not (layout.data_templates / "srv1" / "tmpl60").exists()
        assert not any(
            p.name.startswith(".onx-template-") for p in (layout.data_templates / "srv1").iterdir()
        )

        # 30s flush timeout raises, calls save-on, cleans staging
        rcon_t30 = _FakeQuiescentRcon()
        t30_times = iter([0.0, 40.0])
        with pytest.raises(HotCloneRefusedError):
            await svc.clone(
                server_id="srv1",
                source_root=src,
                template_id="tmpl30",
                rcon=rcon_t30,
                container_state=_FakeContainerState(True),
                save_off_store=_FakeSaveOffStore(),
                clock=lambda: next(t30_times),
            )
        assert "save-on" in rcon_t30.calls

        # Delta pass picks up modified file & deletes removed file
        class _DeltaRcon(_FakeQuiescentRcon):
            async def save_all_flush(self, timeout: float = 30.0) -> str:  # noqa: ARG002
                self.calls.append("save-all")
                (src / "world" / "level.dat").write_bytes(b"level-mutated")
                reg = src / "world" / "region" / "r.0.0.mca"
                if reg.exists():
                    reg.unlink()
                return "Saved the game"

        out_delta = await svc.clone(
            server_id="srv1",
            source_root=src,
            template_id="tmpl-delta",
            rcon=_DeltaRcon(),
            container_state=_FakeContainerState(True),
            save_off_store=_FakeSaveOffStore(),
            clock=lambda: 0.0,
        )
        assert (out_delta / "world" / "level.dat").read_bytes() == b"level-mutated"
        assert not (out_delta / "world" / "region" / "r.0.0.mca").exists()

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_reconcile_incomplete_templates_save_off_flag_and_clean_export_overlay(
        self, tmp_path: Path
    ) -> None:
        layout = _make_host_layout(tmp_path)
        incomplete = layout.data_templates / "srv1" / "badtmpl"
        incomplete.mkdir(parents=True)
        reconcile_data_templates_and_save_off(layout)
        assert not incomplete.exists()

        # Async reconcile with vs without rcon_callback
        await _seed_rich_server("s-rec-1", tmp_path / "r1", rcon_save_off_active=True)
        await _seed_rich_server("s-rec-2", tmp_path / "r2", rcon_save_off_active=True)

        async with database.session_factory() as session:
            await reconcile_data_templates_and_save_off_async(layout, db_session=session)
            s1 = await session.get(ServerModel, "s-rec-1")
            assert s1 is not None and s1.rcon_save_off_active is True

            class _SaveOnRcon:
                async def save_on(self) -> str:
                    return "ok"

            await reconcile_data_templates_and_save_off_async(
                layout, db_session=session, rcon_callback=lambda _sid: _SaveOnRcon()
            )
            await session.refresh(s1)
            assert s1.rcon_save_off_active is False

        # CleanExport overlays data_template_dir
        root = tmp_path / "servers" / "srv-ce"
        root.mkdir(parents=True)
        _write_file(root, "server.properties", "motd=x\n")
        init = GitRepositoryService(layout).initialize("srv-ce", root, _empty_lockfile())
        tmpl_root = tmp_path / "tmpl-root"
        _write_file(tmpl_root, "world/level.dat", b"level-data")
        _write_file(
            tmpl_root,
            EXPORT_MARKER_NAME,
            json.dumps(
                {"completed_at": "2026-01-01T00:00:00Z", "file_count": 1, "total_bytes": 10}
            ),
        )
        dest = tmp_path / "export-out"
        CleanExportService(layout).export(
            CleanExportRequest(
                server_id="srv-ce",
                server_root=root,
                commit_sha=init.main_sha,
                destination=dest,
                lockfile=_empty_lockfile(),
                data_template_dir=tmpl_root,
            )
        )
        assert (dest / "world" / "level.dat").read_bytes() == b"level-data"


class TestBranchRuntimeEngineAndLifecycle:
    @staticmethod
    def _make_docker_runner(start_rc: int = 0, inspect_running: str = "false") -> Any:
        calls: list[list[str]] = []

        async def _run(args: list[str]) -> tuple[int, str]:
            calls.append(list(args))
            if args and args[0] == "create":
                return 0, "containerid"
            if args and args[0] == "start":
                return start_rc, "boom" if start_rc else ""
            if args and args[0] == "inspect":
                if len(args) > 2 and args[1] == "-f":
                    return 0, inspect_running
                return 0, json.dumps([{"State": {"ExitCode": 0, "OOMKilled": False}}])
            return 0, ""

        _run.calls = calls  # type: ignore[attr-defined]
        return _run

    @staticmethod
    async def _setup_runtime_env(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        server_properties: str | None = None,
    ) -> tuple[HostStateLayout, Path, LockfileV21]:
        layout = _configure_host_env(tmp_path, monkeypatch)
        server_root = tmp_path / "server"
        server_root.mkdir()
        if server_properties is not None:
            _write_file(server_root, "server.properties", server_properties)
        lockfile = _empty_lockfile()
        GitRepositoryService(layout).initialize("srv-1", server_root, lockfile)
        GitBranchService(layout).create_branch("srv-1", server_root, "dev")
        GitBranchService(layout).create_branch("srv-1", server_root, "dev2")
        await _seed_rich_server(
            "srv-1",
            server_root,
            server_type="vanilla",
            mode="advanced",
            provider="docker",
            memory_max_mb=4096,
            cpu_cores=2,
        )
        return layout, server_root, lockfile

    @pytest.mark.asyncio
    async def test_slug_container_name_error_map_and_cross_platform_fail_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert sanitize_branch_slug("feature/My_Test") == "feature-my-test"
        assert (
            build_branch_container_name("server1234", "feature/My_Test", "runtime5678")
            == "onx-branch-server12-feature-my-test-runtime5"
        )
        for code in (
            "BRANCH_RUNTIME_ACTIVE",
            "BRANCH_CONCURRENCY_LIMIT",
            "DUPLICATE_PORT_SET",
            "PORT_ALLOCATION_EXHAUSTED",
            "HOT_CLONE_REFUSED",
        ):
            assert _ERROR_STATUS_MAP[code] == 409

        layout = _make_host_layout(tmp_path)
        svc = BranchRuntimeService(layout)

        # Simple mode and non-docker provider fail closed
        for mode, prov in (("simple", "docker"), ("advanced", "podman")):
            with pytest.raises(ServerModeVersioningDisabledError):
                await svc.start_branch_runtime(
                    BranchStartRequest(
                        server_id="s",
                        server_root="/tmp",
                        branch_name="dev",
                        server_mode=mode,
                        server_provider=prov,
                    )
                )

        # Windows fail-closed across all runtime operations
        monkeypatch.setattr(os, "name", "nt")
        req = BranchStartRequest(server_id="s", server_root="/tmp", branch_name="dev")
        with pytest.raises(ServerModeVersioningDisabledError):
            await svc.start_branch_runtime(req)
        with pytest.raises(ServerModeVersioningDisabledError):
            await svc.stop_branch_runtime("s", "/tmp", "dev")
        with pytest.raises(ServerModeVersioningDisabledError):
            await svc.save_data_template("s", "dev", name="n")
        with pytest.raises(ServerModeVersioningDisabledError):
            await svc.get_branch_runtime_status("s", "dev")

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_docker_hardening_flags_and_main_branch_refused(self, tmp_path: Path) -> None:
        ps = HostPortSet(
            game_port=25600, rcon_port=25601, query_port=25602, plugin_ports={"voice": 25603}
        )
        args = build_branch_docker_create_args(
            container_name="c1",
            image="itzg/minecraft-server:latest",
            network="bridge",
            port_set=ps,
            memory_max_mb=4096,
            cpu_cores=2,
            export_root="/tmp/export",
            host_mount="/tmp/export",
            uid=1000,
            gid=1000,
            server_id="srv",
            branch_name="dev",
            runtime_id="rt",
            commit_sha="sha",
        )
        joined = " ".join(args)
        assert "--cap-drop=ALL" in args
        assert "--security-opt=no-new-privileges:true" in args
        assert "--pids-limit=2048" in args
        assert "--memory" in args and "--cpus" in args
        assert args[args.index("--network") + 1] == "bridge"
        assert "25600:25565" in joined and "127.0.0.1:25601:25575" in joined
        assert "25602:25565/udp" in joined or "25602/udp" in joined
        assert len([i for i, a in enumerate(args) if a == "-v"]) == 1
        assert args[args.index("--user") + 1] != "0:0"

        svc = BranchRuntimeService(_make_host_layout(tmp_path))
        with pytest.raises(ValidationError):
            await svc.start_branch_runtime(
                BranchStartRequest(
                    server_id="s", server_root="/tmp", branch_name="main", server_mode="advanced"
                )
            )

    @POSIX_ONLY
    @pytest.mark.asyncio
    @pytest.mark.parametrize("whitelist", ["false", "true"])
    async def test_class_c_overlay_cleanup_dynamic_class_c_and_whitelist_props(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, whitelist: str
    ) -> None:
        settings = f"white-list={whitelist}\nenforce-whitelist=false\n"
        layout, server_root, lockfile = await self._setup_runtime_env(
            tmp_path, monkeypatch, server_properties=settings
        )
        live = tmp_path / "live"
        _write_file(live, "ops.json", '["alice"]')
        cc = ClassCSnapshotService(layout)
        cc.create_snapshot("srv-1", live, snapshot_id="snap-cc")

        async with database.session_factory() as session:
            session.add(ServerDynamicClassCModel(id="d1", server_id="srv-1", relpath="ops.json"))
            session.add(
                ServerDynamicClassCModel(id="d2", server_id="srv-1", relpath="plugins/x.yml")
            )
            await session.commit()

        captured: dict[str, Any] = {}
        orig_export = CleanExportService.export

        def _spy_export(self_exp: Any, req: Any, *a: Any, **k: Any) -> Any:
            overlay = Path(req.class_c_overlay_dir)
            captured["overlay_ok"] = overlay
            captured["dynamic"] = req.dynamic_class_c
            assert (
                overlay.is_dir()
                and (overlay / "ops.json").read_text(encoding="utf-8") == '["alice"]'
            )
            return orig_export(self_exp, req, *a, **k)

        p1, p2 = _big_headroom()
        with p1, p2:
            with monkeypatch.context() as mp:
                mp.setattr(CleanExportService, "export", _spy_export)
                svc = BranchRuntimeService(
                    layout,
                    session_factory=database.session_factory,
                    engine=database._engine,
                    docker_runner=self._make_docker_runner(),
                    class_c_service=cc,
                )
                res = await svc.start_branch_runtime(
                    BranchStartRequest(
                        server_id="srv-1",
                        server_root=server_root,
                        branch_name="dev",
                        server_mode="advanced",
                        server_provider="docker",
                        lockfile=lockfile,
                        max_concurrent_branch_runs=3,
                        allow_public_test_join=False,
                    )
                )
            assert not captured["overlay_ok"].exists()
            assert captured["dynamic"] == frozenset({"ops.json", "plugins/x.yml"})
            props = (Path(res.export_path) / "server.properties").read_text(encoding="utf-8")
            assert set(settings.splitlines()) <= set(props.splitlines())

            # Injected export failure still cleans up ephemeral Class-C overlay
            def _fail_export(_self: Any, req: Any, *_a: Any, **_k: Any) -> Any:
                captured["overlay_fail"] = Path(req.class_c_overlay_dir)
                assert captured["overlay_fail"].is_dir()
                raise RuntimeError("injected export failure")

            with monkeypatch.context() as mp:
                mp.setattr(CleanExportService, "export", _fail_export)
                with pytest.raises(RuntimeError, match="injected export failure"):
                    await svc.start_branch_runtime(
                        BranchStartRequest(
                            server_id="srv-1",
                            server_root=server_root,
                            branch_name="dev2",
                            server_mode="advanced",
                            server_provider="docker",
                            lockfile=lockfile,
                            max_concurrent_branch_runs=3,
                        )
                    )
            assert not captured["overlay_fail"].exists()

            res2 = await svc.start_branch_runtime(
                BranchStartRequest(
                    server_id="srv-1",
                    server_root=server_root,
                    branch_name="dev2",
                    server_mode="advanced",
                    server_provider="docker",
                    lockfile=lockfile,
                    max_concurrent_branch_runs=3,
                    allow_public_test_join=True,
                )
            )
            props2 = (Path(res2.export_path) / "server.properties").read_text(encoding="utf-8")
            assert set(settings.splitlines()) <= set(props2.splitlines())
            async with database.session_factory() as session:
                row = await session.get(ServerRuntimeModel, res2.runtime_id)
                assert row is not None and row.allow_public_test_join is True

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_resume_same_commit_restores_properties_without_replacing_world(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings = "white-list=false\nenforce-whitelist=false\n"
        layout, root, lockfile = await self._setup_runtime_env(
            tmp_path, monkeypatch, server_properties=settings
        )
        svc = BranchRuntimeService(
            layout,
            session_factory=database.session_factory,
            engine=database._engine,
            docker_runner=self._make_docker_runner(),
        )
        request = BranchStartRequest(
            server_id="srv-1",
            server_root=root,
            branch_name="dev",
            server_mode="advanced",
            server_provider="docker",
            lockfile=lockfile,
            max_concurrent_branch_runs=3,
        )
        p1, p2 = _big_headroom()
        with p1, p2:
            first = await svc.start_branch_runtime(request)
            await svc.stop_branch_runtime("srv-1", root, "dev", runtime_id=first.runtime_id)
            export = Path(first.export_path)
            props = export / "server.properties"
            props.write_text("white-list=true\nenforce-whitelist=true\n", encoding="utf-8")
            _write_file(export, "world/level.dat", b"saved-world")
            resumed = await svc.start_branch_runtime(request)

        assert resumed.runtime_id == first.runtime_id
        assert resumed.commit_sha == first.commit_sha
        assert resumed.export_path == first.export_path
        assert set(settings.splitlines()) <= set(props.read_text(encoding="utf-8").splitlines())
        assert (export / "world/level.dat").read_bytes() == b"saved-world"

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_stopped_branch_runtime_resumes_same_runtime_when_commit_changes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.versioning.infrastructure.git_branches import GitBranchService
        from app.modules.versioning.infrastructure.git_save_commit import GitSaveCommitService

        layout, server_root, lockfile = await self._setup_runtime_env(tmp_path, monkeypatch)
        p1, p2 = _big_headroom()
        with p1, p2:
            svc = BranchRuntimeService(
                layout,
                session_factory=database.session_factory,
                engine=database._engine,
                docker_runner=self._make_docker_runner(),
            )
            first = await svc.start_branch_runtime(
                BranchStartRequest(
                    server_id="srv-1",
                    server_root=server_root,
                    branch_name="dev",
                    server_mode="advanced",
                    server_provider="docker",
                    lockfile=lockfile,
                    max_concurrent_branch_runs=3,
                )
            )
            await svc.stop_branch_runtime(
                "srv-1",
                server_root,
                "dev",
                runtime_id=first.runtime_id,
            )
            world_marker = Path(first.export_path) / "world" / "level.dat"
            world_marker.parent.mkdir(parents=True, exist_ok=True)
            world_marker.write_bytes(b"world-bytes")

            # Commit a new modpack config override onto 'dev' while container is stopped
            br_info = GitBranchService(layout).get_branch("srv-1", server_root, "dev")
            assert br_info is not None and br_info.worktree_path is not None
            cfg_path = br_info.worktree_path / "config" / "modpack-added.toml"
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text("enabled = true\n", encoding="utf-8")
            save_res = GitSaveCommitService(layout).save(
                "srv-1", server_root, "dev", "Add modpack config override"
            )
            assert save_res.commit_id != first.commit_sha

            # Starting 'dev' again resumes the same runtime: configs refresh
            # from the new commit while the existing world is preserved.
            async with database.session_factory() as session:
                row = await session.get(ServerRuntimeModel, first.runtime_id)
                assert row is not None
                row.started_at = datetime.now(UTC) - timedelta(days=1)
                await session.commit()
            before_resume = datetime.now(UTC)
            second = await svc.start_branch_runtime(
                BranchStartRequest(
                    server_id="srv-1",
                    server_root=server_root,
                    branch_name="dev",
                    server_mode="advanced",
                    server_provider="docker",
                    lockfile=lockfile,
                    max_concurrent_branch_runs=3,
                )
            )
            assert second.runtime_id == first.runtime_id
            assert second.commit_sha == save_res.commit_id
            assert second.export_path == first.export_path
            exported_cfg = Path(second.export_path) / "config" / "modpack-added.toml"
            assert exported_cfg.is_file()
            assert exported_cfg.read_text(encoding="utf-8") == "enabled = true\n"
            assert world_marker.read_bytes() == b"world-bytes"
            async with database.session_factory() as session:
                resumed = await session.get(ServerRuntimeModel, first.runtime_id)
                assert resumed is not None
                assert resumed.started_at.replace(tzinfo=UTC) >= before_resume
                assert resumed.commit_id == save_res.commit_id

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_d8_secret_injection_rollback_on_start_failure_and_save_template_states(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout, server_root, lockfile = await self._setup_runtime_env(
            tmp_path, monkeypatch, server_properties="motd=test\nsecret=${ONX_SECRET_FOO}\n"
        )
        p1, p2 = _big_headroom()
        with p1, p2:
            svc = BranchRuntimeService(
                layout,
                session_factory=database.session_factory,
                engine=database._engine,
                docker_runner=self._make_docker_runner(),
            )
            # Unresolved secret fails closed
            with pytest.raises(ValidationError):
                await svc.start_branch_runtime(
                    BranchStartRequest(
                        server_id="srv-1",
                        server_root=server_root,
                        branch_name="dev",
                        server_mode="advanced",
                        server_provider="docker",
                        lockfile=lockfile,
                        max_concurrent_branch_runs=3,
                        secrets={},
                    )
                )

            # Resolved secret substitutes cleanly; save_data_template live refusal & stopped success
            res = await svc.start_branch_runtime(
                BranchStartRequest(
                    server_id="srv-1",
                    server_root=server_root,
                    branch_name="dev",
                    server_mode="advanced",
                    server_provider="docker",
                    lockfile=lockfile,
                    max_concurrent_branch_runs=3,
                    secrets={"FOO": "bar"},
                )
            )
            assert "bar" in (Path(res.export_path) / "server.properties").read_text(
                encoding="utf-8"
            )

            class _BadRcon:
                async def connect(self) -> None:
                    pass

                async def close(self) -> None:
                    pass

                async def send_command(self, cmd: str) -> str:
                    return "nope" if cmd == "save-all flush" else "ok"

            svc_live = BranchRuntimeService(
                layout,
                session_factory=database.session_factory,
                engine=database._engine,
                docker_runner=self._make_docker_runner(inspect_running="true"),
                rcon_client_factory=lambda *_: _BadRcon(),
            )
            with pytest.raises(HotCloneRefusedError):
                await svc_live.save_data_template(
                    "srv-1", "dev", name="tmpl-live", runtime_id=res.runtime_id
                )

            svc_stopped = BranchRuntimeService(
                layout,
                session_factory=database.session_factory,
                engine=database._engine,
                docker_runner=self._make_docker_runner(inspect_running="false"),
            )
            out = await svc_stopped.save_data_template(
                "srv-1", "dev", name="tmpl-stopped", runtime_id=res.runtime_id
            )
            assert out.template_id is not None

            # Rollback on Docker start failure: rm -f, unlock worktree, mark crashed
            bad_runner = self._make_docker_runner(start_rc=1)
            svc_fail = BranchRuntimeService(
                layout,
                session_factory=database.session_factory,
                engine=database._engine,
                docker_runner=bad_runner,
            )
            with pytest.raises(RuntimeError):
                await svc_fail.start_branch_runtime(
                    BranchStartRequest(
                        server_id="srv-1",
                        server_root=server_root,
                        branch_name="dev2",
                        server_mode="advanced",
                        server_provider="docker",
                        lockfile=lockfile,
                        max_concurrent_branch_runs=3,
                        secrets={"FOO": "bar"},
                    )
                )
            assert any(c and c[0] == "rm" and "-f" in c for c in bad_runner.calls)
            info = GitBranchService(layout).get_branch("srv-1", server_root, "dev2")
            assert info is not None and info.worktree_locked is False
            async with database.session_factory() as session:
                rt = (
                    (
                        await session.execute(
                            select(ServerRuntimeModel).where(
                                ServerRuntimeModel.branch_name == "dev2"
                            )
                        )
                    )
                    .scalars()
                    .first()
                )
                assert rt is not None and rt.status == "crashed"

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_stale_zombie_runtime_reaped_and_live_limit_names_branch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout, server_root, lockfile = await self._setup_runtime_env(tmp_path, monkeypatch)
        GitBranchService(layout).create_branch("srv-1", server_root, "upgrade-1.21.4")

        async with database.session_factory() as s:
            s.add(
                ServerBranchModel(
                    id="br-stale",
                    server_id="srv-1",
                    name="dev",
                    runtime_status="running",
                    active_runtime_id="rt-stale-zombie",
                )
            )
            s.add(
                ServerCommitModel(
                    id="a" * 40, server_id="srv-1", message="base", manifest_json={}
                )
            )
            await s.flush()
            s.add(
                ServerRuntimeModel(
                    id="rt-stale-zombie",
                    server_id="srv-1",
                    commit_id="a" * 40,
                    branch_name="dev",
                    container_id="onx-br-dead-zombie",
                    status="running",
                )
            )
            await s.commit()

        async def _dead_zombie_runner(args: list[str]) -> tuple[int, str]:
            if (
                len(args) >= 4
                and args[:2] == ["inspect", "-f"]
                and "State.Running" in args[2]
                and args[3] == "onx-br-dead-zombie"
            ):
                return 1, "Error: No such object: onx-br-dead-zombie"
            if args and args[0] == "create":
                return 0, "cid-new-upgrade"
            return 0, ""

        p1, p2 = _big_headroom()
        with p1, p2:
            svc_reap = BranchRuntimeService(
                layout,
                session_factory=database.session_factory,
                engine=database._engine,
                docker_runner=_dead_zombie_runner,
            )
            started = await svc_reap.start_branch_runtime(
                BranchStartRequest(
                    server_id="srv-1",
                    server_root=server_root,
                    branch_name="upgrade-1.21.4",
                    server_type="paper",
                    minecraft_version="1.21.4",
                    lockfile=lockfile,
                    max_concurrent_branch_runs=1,
                    check_os_ports=False,
                )
            )
            assert started.branch_name == "upgrade-1.21.4"

            async with database.session_factory() as s:
                zombie = await s.get(ServerRuntimeModel, "rt-stale-zombie")
                stale_br = await s.get(ServerBranchModel, "br-stale")
                assert zombie is not None and zombie.status == "crashed"
                assert stale_br is not None and stale_br.runtime_status == "crashed"
                assert stale_br.active_runtime_id is None

            async def _live_runner(args: list[str]) -> tuple[int, str]:
                if len(args) >= 3 and args[:2] == ["inspect", "-f"] and "State.Running" in args[2]:
                    return 0, "true|0|false"
                return 0, ""

            svc_live = BranchRuntimeService(
                layout,
                session_factory=database.session_factory,
                engine=database._engine,
                docker_runner=_live_runner,
            )
            with pytest.raises(BranchConcurrencyLimitError) as exc_info:
                await svc_live.start_branch_runtime(
                    BranchStartRequest(
                        server_id="srv-1",
                        server_root=server_root,
                        branch_name="dev",
                        server_type="paper",
                        minecraft_version="1.21.4",
                        lockfile=lockfile,
                        max_concurrent_branch_runs=1,
                        check_os_ports=False,
                    )
                )
            assert "upgrade-1.21.4" in str(exc_info.value)
            assert "srv-1" not in str(exc_info.value)

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_full_branch_runtime_end_to_end_lifecycle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout = _configure_host_env(tmp_path, monkeypatch)
        server_root = tmp_path / "server-e2e"
        server_root.mkdir()
        _write_file(
            server_root,
            "server.properties",
            "motd=test\nrcon.password=secret\nserver-port=25565\nfoo=${ONX_SECRET_DB_PASS}\n",
        )
        _write_file(server_root, "server.jar", b"jar-bytes")

        lockfile = _empty_lockfile()
        GitRepositoryService(layout).initialize("srv-e2e", server_root, lockfile)

        await _seed_rich_server(
            "srv-e2e", server_root, server_type="vanilla", mode="advanced", provider="docker"
        )
        vault = ServerSecretVault(layout)
        vault.store_secret("srv-e2e", "DB_PASS", "s3cr3t")

        live = tmp_path / "live-e2e"
        _write_file(live, "ops.json", '["alice"]')
        _write_file(live, "whitelist.json", '{"ops":[]}')
        cc = ClassCSnapshotService(layout)
        cc.create_snapshot("srv-e2e", live, snapshot_id="snap-cc")

        await CreateBranchHandler().handle(CreateBranchCommand(server_id="srv-e2e", name="feature"))

        class _OkRcon:
            def __init__(self, *_a: Any, **_k: Any) -> None:
                pass

            async def connect(self) -> None:
                pass

            async def close(self) -> None:
                pass

            async def send_command(self, cmd: str) -> str:
                return "Saved the game" if cmd == "save-all flush" else "ok"

        svc = BranchRuntimeService(
            layout,
            session_factory=database.session_factory,
            engine=database._engine,
            docker_runner=self._make_docker_runner(inspect_running="true"),
            rcon_client_factory=_OkRcon,
            class_c_service=cc,
            secret_vault=vault,
        )

        p1, p2 = _big_headroom()
        with p1, p2:
            result = await svc.start_branch_runtime(
                BranchStartRequest(
                    server_id="srv-e2e",
                    server_root=server_root,
                    branch_name="feature",
                    server_mode="advanced",
                    server_provider="docker",
                    lockfile=lockfile,
                    secrets=vault.load_server_secrets("srv-e2e"),
                    max_concurrent_branch_runs=3,
                )
            )
        export_path = Path(result.export_path)
        props = (export_path / "server.properties").read_text(encoding="utf-8")
        assert "white-list=" not in props and "enforce-whitelist=" not in props
        assert "server-port=25565" in props
        assert "${ONX_SECRET_DB_PASS}" not in props and "s3cr3t" in props
        assert (export_path / "ops.json").exists() and (export_path / "whitelist.json").exists()
        assert not (export_path / ".git").exists()

        info = GitBranchService(layout).get_branch("srv-e2e", server_root, "feature")
        assert (
            info is not None
            and info.worktree_locked
            and (info.worktree_lock_reason or "").startswith("runtime:")
        )

        with pytest.raises(BranchRuntimeActiveError):
            await DeleteBranchHandler().handle(
                DeleteBranchCommand(server_id="srv-e2e", name="feature")
            )
        with pytest.raises(BranchRuntimeActiveError):
            await ArchiveBranchHandler().handle(
                ArchiveBranchCommand(server_id="srv-e2e", name="feature")
            )

        # Mutate export, save template, stop (keeps export + unlocks), destroy (wipes export)
        _write_file(export_path, "world/level.dat", "mutated-world")
        _write_file(export_path, "ops.json", '["bob"]')
        tmpl = await svc.save_data_template(
            "srv-e2e", "feature", name="tmpl1", runtime_id=result.runtime_id
        )

        await svc.stop_branch_runtime(
            "srv-e2e", server_root, "feature", runtime_id=result.runtime_id
        )
        assert export_path.exists()
        info2 = GitBranchService(layout).get_branch("srv-e2e", server_root, "feature")
        assert info2 is not None and not info2.worktree_locked

        destroyed = await svc.destroy_branch_runtime("srv-e2e", server_root, "feature")
        assert destroyed.released_ports is True and not export_path.exists()
        assert (layout.class_c_vault_dir("srv-e2e") / "snap-cc").is_dir()

        # Second run with saved data template restores mutated world
        p3, p4 = _big_headroom()
        with p3, p4:
            result2 = await svc.start_branch_runtime(
                BranchStartRequest(
                    server_id="srv-e2e",
                    server_root=server_root,
                    branch_name="feature",
                    server_mode="advanced",
                    server_provider="docker",
                    lockfile=lockfile,
                    data_template_id=tmpl.template_id,
                    secrets=vault.load_server_secrets("srv-e2e"),
                    max_concurrent_branch_runs=3,
                )
            )
        assert (Path(result2.export_path) / "world" / "level.dat").read_text(
            encoding="utf-8"
        ) == "mutated-world"
        await svc.stop_branch_runtime(
            "srv-e2e", server_root, "feature", runtime_id=result2.runtime_id
        )
        await ArchiveBranchHandler().handle(
            ArchiveBranchCommand(server_id="srv-e2e", name="feature")
        )
        with contextlib.suppress(Exception):
            await DeleteBranchHandler().handle(
                DeleteBranchCommand(server_id="srv-e2e", name="feature")
            )


# =============================================================================
# 5. Versioning Remediation & General Versioning API
# =============================================================================


class TestVersioningRemediation:
    def test_manifest_server_type_normalization_and_effective_commit_permissions(self) -> None:
        m_enum = CommitManifest(
            server_type=cast(Any, ServerType.PURPUR), minecraft_version="1.21.1"
        )
        assert m_enum.to_dict()["server_type"] == "purpur"

        m_legacy = CommitManifest.from_dict(
            {"server_type": "ServerType.PURPUR", "minecraft_version": "1.21.1"}
        )
        assert m_legacy.server_type == "purpur" and m_legacy.to_dict()["server_type"] == "purpur"

        db_admin = {
            "user_id": "u-admin",
            "roles": ["admin"],
            "permissions": ["server:read", "server:version:read"],
            "db_resolved": True,
        }
        assert "server:version:branch:bypass_protection" in _effective_commit_permissions(db_admin)
        member = {**db_admin, "roles": ["server_admin"]}
        assert _effective_commit_permissions(member) == member["permissions"]
        api_key = {**db_admin, "auth_type": "api_key"}
        assert _effective_commit_permissions(api_key) == api_key["permissions"]

        synthetic = {
            "user_id": "u-test",
            "roles": ["server_admin"],
            "permissions": ["server:version:commit"],
            "db_resolved": False,
        }
        assert _effective_commit_permissions(synthetic) == ["server:version:commit"]

    @pytest.mark.asyncio
    async def test_refresh_state_confirm_flag_and_native_git_scan_live_changes(
        self, tmp_path: Path
    ) -> None:
        prev_dir = tmp_path / "prev"
        prev_dir.mkdir()

        def _make_journal(phase: str) -> Any:
            now_iso = datetime.now(UTC).isoformat()
            return SimpleNamespace(
                journal_id="j-1",
                server_id="srv-1",
                phase=phase,
                terminal=True,
                target_main_sha="a" * 40,
                previous_main_sha="b" * 40,
                class_c_snapshot_id="snap-1",
                staging_path=None,
                previous_path=str(prev_dir),
                used_exchange=False,
                retention_policy="until_confirm",
                previous_tree_expires_at=None,
                error=None,
                created_at=now_iso,
                updated_at=now_iso,
            )

        fake_session = AsyncMock(get=AsyncMock(return_value=None))
        fake_ctx = AsyncMock()
        fake_ctx.__aenter__.return_value = fake_session
        fake_ctx.__aexit__.return_value = False
        fake_server_repo = MagicMock(get=AsyncMock(return_value=SimpleNamespace(id="srv-1")))
        fake_journal_repo = MagicMock(get_active_for_server=AsyncMock(return_value=None))

        with (
            patch.object(database, "_session_factory", return_value=fake_ctx),
            patch(
                "app.modules.server.infrastructure.repository.SQLServerRepository",
                return_value=fake_server_repo,
            ),
            patch(
                "app.modules.versioning.infrastructure.refresh_journal.RefreshJournalRepository",
                return_value=fake_journal_repo,
            ),
        ):
            fake_journal_repo.get_latest_for_server = AsyncMock(
                return_value=_make_journal("ROLLED_BACK")
            )
            rb = await get_refresh_state("srv-1", {"user_id": "u1"})
            assert rb.can_confirm_upgrade is False and rb.can_rollback is False

            fake_journal_repo.get_latest_for_server = AsyncMock(
                return_value=_make_journal("COMPLETED")
            )
            comp = await get_refresh_state("srv-1", {"user_id": "u1"})
            assert comp.can_confirm_upgrade is True and comp.can_rollback is True

        # Native Git ScanLiveChangesHandler: main is empty, dirty branch sorted
        wt = tmp_path / "wt-feat"
        wt.mkdir()
        fake_runner = MagicMock()
        fake_runner.run.return_value = SimpleNamespace(
            returncode=0, stdout=" M server.properties\0?? config/new.yml\0 D config/old.yml\0"
        )
        fake_service = MagicMock()
        fake_service.get_branch.return_value = SimpleNamespace(
            name="feat-1", sha="a" * 40, worktree_path=wt, worktree_locked=False
        )
        fake_service.open_runner.return_value = fake_runner
        fake_git_ctx = SimpleNamespace(
            layout=MagicMock(), server_root=tmp_path, service=fake_service
        )
        handler = ScanLiveChangesHandler(
            server_repo=MagicMock(get=AsyncMock(return_value=SimpleNamespace(id="srv-git"))),
            versioning_repo=MagicMock(),
        )
        with patch(
            "app.modules.versioning.application.git_branch_adapter.git_branch_context",
            return_value=fake_git_ctx,
        ):
            assert await handler.handle(
                ScanLiveChangesQuery(server_id="srv-git", source="main")
            ) == {
                "changes": [],
                "auto_commit": None,
            }
            feat_res = await handler.handle(
                ScanLiveChangesQuery(server_id="srv-git", source="feat-1")
            )
            assert feat_res["changes"] == [
                {"path": "config/new.yml", "change": "added", "classification": "tracked"},
                {"path": "config/old.yml", "change": "deleted", "classification": "tracked"},
                {"path": "server.properties", "change": "modified", "classification": "tracked"},
            ]


@POSIX_ONLY
class TestGeneralVersioningApi:
    @staticmethod
    async def _headers(perms: list[str]) -> dict[str, str]:
        if not perms or perms == ["server:read"]:
            return await seed_principal_api_key("usr-outsider", role="viewer", permissions=perms)
        if perms == ["server:version:read"]:
            return await seed_principal_api_key("usr-viewer", role="viewer", permissions=perms)
        return await seed_principal_api_key("usr-1", role="admin", permissions=perms)

    @pytest.mark.asyncio
    async def test_branches_settings_preflight_commits_and_test_runs_api(
        self, tmp_path: Path
    ) -> None:
        app, _, _, _ = build_test_app()
        sid = "srv-vers-api"
        srv_dir = tmp_path / sid
        _write_file(srv_dir, "server.properties", "server-port=25565\nmotd=Versioning\n")
        await _seed_rich_server(
            sid,
            srv_dir,
            mode="advanced",
            server_type="vanilla",
            minecraft_version="1.21.1",
            bot_verification_settings={"bot_count": 5, "duration_minutes": 10},
        )
        await seed_user("usr-1", "usr-1", role="admin")
        await seed_user("usr-viewer", "usr-viewer", role="viewer")
        await seed_membership("mem-v-admin", sid, "usr-1", "server_admin")
        await seed_membership("mem-v-viewer", sid, "usr-viewer", "viewer")

        async with open_test_client(app) as client:
            # Branches CRUD + RBAC
            assert (
                await client.get(f"/api/v1/servers/{sid}/versioning/branches")
            ).status_code == 401
            assert (
                await client.get(
                    f"/api/v1/servers/{sid}/versioning/branches",
                    headers=await self._headers(["server:read"]),
                )
            ).status_code == 403
            r_empty = await client.get(
                f"/api/v1/servers/{sid}/versioning/branches",
                headers=await self._headers(["server:version:read"]),
            )
            assert r_empty.status_code == 200 and r_empty.json() == []

            assert (
                await client.post(
                    f"/api/v1/servers/{sid}/versioning/branches",
                    json={"name": "feat-test"},
                    headers=await self._headers(["server:version:read"]),
                )
            ).status_code == 403
            r_cr = await client.post(
                f"/api/v1/servers/{sid}/versioning/branches",
                json={"name": "feat-test"},
                headers=await self._headers(["server:version:commit"]),
            )
            assert r_cr.status_code == 201 and r_cr.json()["name"] == "feat-test"
            r_list = await client.get(
                f"/api/v1/servers/{sid}/versioning/branches",
                headers=await self._headers(["server:version:read"]),
            )
            assert len(r_list.json()) == 1 and r_list.json()[0]["name"] == "feat-test"

            # Versioning settings GET/PUT + RBAC (retention policy only)
            r_set_get = await client.get(
                f"/api/v1/servers/{sid}/versioning/settings",
                headers=await self._headers(["server:version:read"]),
            )
            assert r_set_get.status_code == 200
            assert r_set_get.json()["previous_tree_retention"] == "24h"
            assert "effective_bot_count" not in r_set_get.json()
            assert (
                await client.put(
                    f"/api/v1/servers/{sid}/versioning/settings",
                    json={"previous_tree_retention": "24h"},
                    headers=await self._headers(["server:version:read"]),
                )
            ).status_code == 403
            r_set_put = await client.put(
                f"/api/v1/servers/{sid}/versioning/settings",
                json={"previous_tree_retention": "24h"},
                headers=await self._headers(["server:version:commit"]),
            )
            assert r_set_put.status_code == 200
            assert r_set_put.json()["previous_tree_retention"] == "24h"
            assert (
                await client.put(
                    f"/api/v1/servers/{sid}/versioning/settings",
                    json={"bot_count": 20},
                    headers=await self._headers(["server:version:commit"]),
                )
            ).status_code == 422

            # Preflight endpoint
            with patch(
                "app.modules.versioning.infrastructure.storage_probe.StorageCapabilityProbe.probe_path",
                return_value=True,
            ):
                r_pre = await client.get(
                    f"/api/v1/servers/{sid}/versioning/preflight",
                    headers=await self._headers(["server:version:read"]),
                )
                assert r_pre.status_code == 200 and r_pre.json()["reflink_supported"] is True
                assert {"available_ram_mb", "available_cores"} <= set(r_pre.json())

            # Commits endpoints
            with (
                patch(
                    "app.modules.versioning.infrastructure.storage_probe."
                    "StorageCapabilityProbe.assert_supports_reflink"
                ),
                patch(
                    "app.modules.versioning.infrastructure.btrfs_zfs_driver."
                    "BtrfsZfsSnapshotDriver.create_snapshot",
                    return_value=1024,
                ),
            ):
                assert (
                    await client.post(
                        f"/api/v1/servers/{sid}/versioning/commits",
                        json={"message": "Initial commit", "branch_name": "main"},
                        headers=await self._headers(["server:version:read"]),
                    )
                ).status_code == 403
                r_c = await client.post(
                    f"/api/v1/servers/{sid}/versioning/commits",
                    json={"message": "Initial commit", "branch_name": "main"},
                    headers=await self._headers(["server:version:commit"]),
                )
                assert r_c.status_code == 201
                commit_id = r_c.json()["commit_id"]

                assert (
                    await client.get(
                        f"/api/v1/servers/{sid}/versioning/commits", headers=await self._headers([])
                    )
                ).status_code == 403
                r_cl = await client.get(
                    f"/api/v1/servers/{sid}/versioning/commits",
                    headers=await self._headers(["server:version:read"]),
                )
                assert r_cl.status_code == 200 and r_cl.json()[0]["id"] == commit_id



_POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only versioning/git/worktree test",
)


def _make_layout(tmp_path: Path) -> HostStateLayout:
    return ensure_host_state_layout(AppSettings(host_state_dir=str(tmp_path / "host_state")))


def test_mp14_non_root_tmp_env_applied_across_containers(tmp_path: Path) -> None:
    env: dict[str, str] = {}
    apply_non_root_tmp_env(env)
    for key, val in NON_ROOT_TMP_ENV.items():
        assert env[key] == val

    # Existing custom HOME is preserved via setdefault
    custom_env = {"HOME": "/custom"}
    apply_non_root_tmp_env(custom_env)
    assert custom_env["HOME"] == "/custom"
    assert custom_env["XDG_CACHE_HOME"] == "/tmp/.cache"

    # branch container create args include HOME/XDG_*
    args = build_branch_docker_create_args(
        container_name="onx-br-test",
        image="eclipse-temurin:21-jre-jammy",
        network="onx-internal",
        port_set=None,
        memory_min_mb=1024,
        memory_max_mb=2048,
        cpu_cores=2,
        export_root=tmp_path,
        host_mount=str(tmp_path),
        uid=1000,
        gid=1000,
        server_id="srv1",
        branch_name="dev",
        runtime_id="rt1",
        commit_sha="a" * 40,
        cmd=["java", "-jar", "server.jar"],
    )
    assert "HOME=/tmp" in args
    assert "XDG_CACHE_HOME=/tmp/.cache" in args
    assert "XDG_CONFIG_HOME=/tmp/.config" in args


def test_branch_args_without_lec_discover_export_unix_args(tmp_path: Path) -> None:
    export_root = tmp_path / "export"
    args_file = (
        export_root / "libraries/net/minecraftforge/forge/1.20.1-47.2.0/unix_args.txt"
    )
    args_file.parent.mkdir(parents=True)
    args_file.write_text("-cp libraries/forge.jar net.minecraftforge.Main\n", encoding="utf-8")
    (export_root / "user_jvm_args.txt").write_text("-Xmx2G\n", encoding="utf-8")
    lockfile = LockfileV21(
        format=2,
        mc="1.20.1",
        loader=LoaderRef(id="forge", version="9.9.9"),
        base_overrides={},
        files=(),
        lec=None,
    )
    args = build_branch_docker_create_args(
        container_name="onx-br-forge",
        image="eclipse-temurin:17-jre-jammy",
        network="bridge",
        memory_min_mb=1024,
        memory_max_mb=2048,
        cpu_cores=2,
        export_root=export_root,
        host_mount=str(export_root),
        uid=1000,
        gid=1000,
        server_id="srv1",
        branch_name="dev",
        runtime_id="rt1",
        commit_sha="a" * 40,
        lockfile=lockfile,
    )
    assert "@/data/libraries/net/minecraftforge/forge/1.20.1-47.2.0/unix_args.txt" in args
    image_idx = args.index("eclipse-temurin:17-jre-jammy")
    assert "-jar" not in args[image_idx + 1 :]


def test_argfile_launch_cmd_requires_present_bootstrap(tmp_path: Path) -> None:
    from app.core.exceptions import ValidationError
    from app.modules.versioning.infrastructure.branch_runtime_service import (
        _argfile_launch_cmd,
    )

    forge_lockfile = LockfileV21(
        format=2,
        mc="1.20.1",
        loader=LoaderRef(id="forge", version="47.2.0"),
        base_overrides={},
        files=(),
        lec=None,
    )
    empty = tmp_path / "empty-export"
    empty.mkdir()
    with pytest.raises(ValidationError, match="unix_args"):
        _argfile_launch_cmd(forge_lockfile, export_root=empty, require_present=True)
    synthesized = _argfile_launch_cmd(forge_lockfile)
    assert synthesized is not None
    assert synthesized[2] == "@/data/libraries/net/minecraftforge/forge/1.20.1-47.2.0/unix_args.txt"

    neoforge_lockfile = LockfileV21(
        format=2,
        mc="1.21.1",
        loader=LoaderRef(id="neoforge", version="21.1.0"),
        base_overrides={},
        files=(),
        lec=None,
    )
    neoforge_cmd = _argfile_launch_cmd(neoforge_lockfile)
    assert neoforge_cmd is not None
    assert neoforge_cmd[2] == "@/data/libraries/net/neoforged/neoforge/21.1.0/unix_args.txt"


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_mp15_get_branch_runtime_status_no_stale_fallback_when_runtime_none(
    tmp_path: Path,
) -> None:
    """When runtime is None, status MUST be None even if branch_row.runtime_status was 'running'."""
    layout = _make_layout(tmp_path)
    fake_branch_row = SimpleNamespace(
        name="dev",
        runtime_status="running",
        active_runtime_id=None,
        active_commit_sha="a" * 40,
        active_data_template_id=None,
        port_set_json=None,
    )

    class _FakeExecResult:
        def __init__(self, item: Any) -> None:
            self._item = item

        def scalars(self) -> Any:
            return self

        def first(self) -> Any:
            return self._item

    class _FakeSession:
        def __init__(self) -> None:
            self._calls = 0

        async def __aenter__(self) -> _FakeSession:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def execute(self, *_a: Any, **_kw: Any) -> _FakeExecResult:
            self._calls += 1
            # 1st query: Runtime -> None; 2nd: Branch -> stale row; 3rd: TestRun -> None
            if self._calls == 2:
                return _FakeExecResult(fake_branch_row)
            return _FakeExecResult(None)

        async def get(self, *_a: Any, **_kw: Any) -> None:
            return None

    svc = BranchRuntimeService(
        layout=layout,
        session_factory=lambda: _FakeSession(),
        docker_runner=AsyncMock(return_value=(0, "")),
    )
    status = await svc.get_branch_runtime_status("srv1", "dev")
    assert status["runtime_status"] is None
    assert status["container_provisioned"] is False


def test_cv24_vanilla_clears_lec_and_resolve_branch_lockfile_fails_closed(
    tmp_path: Path,
) -> None:
    current_lf = LockfileV21(
        format=2,
        mc="1.21.1",
        loader=LoaderRef(id="fabric", version="0.16.10"),
        base_overrides={},
        lec=LecRef(key="fabric/1.21.1/0.16.10/1.0.1"),
        files=(),
    )
    upgrade_stub = SimpleNamespace(
        target_mc="1.21.1",
        target_loader_id="vanilla",
        target_loader_version="1.21.1",
        target_lec_key=None,
    )
    built = ModpackUpgradeService._build_target_lockfile(
        upgrade_stub,
        current_lockfile=current_lf,
        target_files=[],
        new_base_overrides={},
        plan=None,
    )
    assert built.lec is None
    assert built.loader.id == "vanilla"

    # resolve_branch_lockfile returns None for missing non-main branch instead of main
    layout = _make_layout(tmp_path)
    srv_root = tmp_path / "srv"
    srv_root.mkdir()
    from app.modules.versioning.application.lockfile_service import LockfileService

    LockfileService(layout).write("srv1", current_lf)
    assert resolve_branch_lockfile("srv1", srv_root, "feature-missing", layout=layout) is None
    assert resolve_branch_lockfile("srv1", srv_root, "main", layout=layout) is not None


class TestBranchResumeLeaseAndStartingVisibility:
    """Resume must hold the lifecycle lease with status=starting at docker start."""

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_emergency_during_create_prevents_boot_and_reconcile(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import AsyncMock

        from app.core.exceptions import InfrastructureError
        from app.modules.exposure.application import commands
        from app.modules.versioning.infrastructure.branch_runtime_service import (
            interrupt_branch_start,
        )

        helpers = TestBranchRuntimeEngineAndLifecycle
        layout, server_root, lockfile = await helpers._setup_runtime_env(tmp_path, monkeypatch)
        reconcile = AsyncMock()
        monkeypatch.setattr(commands, "reconcile_pending_exposure_on_start", reconcile)
        base_runner = helpers._make_docker_runner()
        operations = []

        async def runner(args: list[str]) -> tuple[int, str]:
            operations.append(args[0])
            result = await base_runner(args)
            if args[0] == "create":
                interrupt_branch_start("srv-1")
            return result

        p1, p2 = _big_headroom()
        with p1, p2:
            svc = BranchRuntimeService(
                layout,
                session_factory=database.session_factory,
                engine=database._engine,
                docker_runner=runner,
            )
            request = BranchStartRequest(
                server_id="srv-1",
                server_root=server_root,
                branch_name="dev",
                server_mode="advanced",
                server_provider="docker",
                lockfile=lockfile,
                max_concurrent_branch_runs=3,
            )
            with pytest.raises(InfrastructureError, match="interrupted"):
                await svc.start_branch_runtime(request)
        assert "create" in operations and "rm" in operations and "start" not in operations
        reconcile.assert_not_awaited()

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_resume_holds_lease_and_records_starting_before_docker_start(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.server.infrastructure.models import ServerLifecycleLeaseModel

        helpers = TestBranchRuntimeEngineAndLifecycle
        layout, server_root, lockfile = await helpers._setup_runtime_env(tmp_path, monkeypatch)
        captured: dict[str, Any] = {}
        base_runner = helpers._make_docker_runner()

        async def runner(args: list[str]) -> tuple[int, str]:
            if args and args[0] == "start":
                async with database.session_factory() as session:
                    rows = (
                        await session.execute(select(ServerRuntimeModel))
                    ).scalars().all()
                    captured["statuses"] = [row.status for row in rows]
                    lease = (
                        await session.execute(
                            select(ServerLifecycleLeaseModel).where(
                                ServerLifecycleLeaseModel.server_id == "srv-1"
                            )
                        )
                    ).scalars().first()
                    captured["holder"] = lease.holder if lease is not None else None
            return await base_runner(args)

        p1, p2 = _big_headroom()
        with p1, p2:
            svc = BranchRuntimeService(
                layout,
                session_factory=database.session_factory,
                engine=database._engine,
                docker_runner=runner,
            )
            request = BranchStartRequest(
                server_id="srv-1",
                server_root=server_root,
                branch_name="dev",
                server_mode="advanced",
                server_provider="docker",
                lockfile=lockfile,
                max_concurrent_branch_runs=3,
            )
            first = await svc.start_branch_runtime(request)
            await svc.stop_branch_runtime(
                "srv-1", server_root, "dev", runtime_id=first.runtime_id
            )
            captured.clear()

            second = await svc.start_branch_runtime(request)

            assert second.runtime_id == first.runtime_id
            assert captured["statuses"] == ["starting"]
            assert captured["holder"] == "branch-start"

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_resume_start_failure_reverts_starting_and_unlocks_on_stop_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.core.exceptions import InfrastructureError
        from app.modules.versioning.infrastructure.branch_runtime_service import (
            interrupt_branch_start,
        )

        helpers = TestBranchRuntimeEngineAndLifecycle
        layout, server_root, lockfile = await helpers._setup_runtime_env(tmp_path, monkeypatch)
        base_runner = helpers._make_docker_runner()
        mode = {"value": "normal"}

        async def runner(args: list[str]) -> tuple[int, str]:
            if mode["value"] == "fail_start" and args and args[0] == "start":
                return (1, "daemon start failed")
            if mode["value"] == "interrupt_stop_error" and args and args[0] == "start":
                result = await base_runner(args)
                interrupt_branch_start("srv-1")
                return result
            if mode["value"] == "interrupt_stop_error" and args and args[0] == "stop":
                raise RuntimeError("docker stop transport error")
            return await base_runner(args)

        p1, p2 = _big_headroom()
        with p1, p2:
            svc = BranchRuntimeService(
                layout,
                session_factory=database.session_factory,
                engine=database._engine,
                docker_runner=runner,
            )
            request = BranchStartRequest(
                server_id="srv-1",
                server_root=server_root,
                branch_name="dev",
                server_mode="advanced",
                server_provider="docker",
                lockfile=lockfile,
                max_concurrent_branch_runs=3,
            )
            first = await svc.start_branch_runtime(request)
            await svc.stop_branch_runtime(
                "srv-1", server_root, "dev", runtime_id=first.runtime_id
            )

            # 1. Clean docker start failure must revert status back to "stopped".
            mode["value"] = "fail_start"
            with pytest.raises(RuntimeError, match="docker start failed"):
                await svc.start_branch_runtime(request)

            async with database.session_factory() as session:
                rt = await session.get(ServerRuntimeModel, first.runtime_id)
                assert rt is not None
                assert rt.status == "stopped"

            # 2. Emergency interrupt with docker stop raising must still unlock
            # worktree and keep status="starting" (fail-closed) since stop was unconfirmed.
            mode["value"] = "interrupt_stop_error"
            with pytest.raises(InfrastructureError, match="interrupted"):
                await svc.start_branch_runtime(request)

            async with database.session_factory() as session:
                rt = await session.get(ServerRuntimeModel, first.runtime_id)
                assert rt is not None
                assert rt.status == "starting"
            branch_info = svc.branch_service.get_branch("srv-1", server_root, "dev")
            assert branch_info is not None
            assert branch_info.worktree_locked is False
