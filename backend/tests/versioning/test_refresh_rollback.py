"""Consolidated refresh, stage-and-swap, crash recovery, runtime adapter, and rollback tests.

Covers:
- Runtime & clean-export adapters, Docker container resolution/cleanup, and fail-closed guards
- Btrfs/ZFS copy-on-write snapshot driver reflink and fallback errors
- 4-step health gate, retention policy parsing, and fencing guard checks
- Journaled POSIX directory swap (RENAME_EXCHANGE + two-step fallback) and crash recovery
- Disk-full policy, mountpoint/same-device/worktree-lock preflight, and ENOSPC guards
- Complement carry, stage-and-swap orchestration, git worktree survival, and thread shielding
- Startup crash recovery reconciler, unified refresh journal CAS, and start/restart guards
- Seven-step live refresh orchestration and automatic/manual triad rollback
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session, sessionmaker

from app.api.v1.routers.modpacks_upgrades import _reset_main_ref_and_sync_state
from app.api.v1.routers.versioning import post_rollback
from app.api.v1.schemas.versioning import RollbackRefreshHttpRequest
from app.core.command_bus import CommandBus, CommandResult
from app.core.config import AppSettings
from app.core.event_bus import EventBus
from app.core.exceptions import (
    ConflictError,
    FencingTokenMismatchError,
    InsufficientStorageError,
    MCSError,
    PermissionDenied,
    RefreshRecoveryRequiredError,
    ServerModeVersioningDisabledError,
    ServerNotRunningError,
    StorageCowUnavailableError,
    ValidationError,
)
from app.core.host_state import HostStateLayout, ensure_host_state_layout
from app.core.persistence.db import create_engine, database
from app.modules.activity.infrastructure.models import ServerActivityLogModel
from app.modules.backup.domain.aggregate import BackupAdmissionError, VerifiedBackupReceipt
from app.modules.server.application.commands import (
    restart_server as restart_server_module,
)
from app.modules.server.application.commands import (
    start_server as start_server_module,
)
from app.modules.server.application.commands.restart_server import (
    RestartServerCommand,
    RestartServerHandler,
)
from app.modules.server.application.commands.start_server import (
    StartServerCommand,
    StartServerHandler,
    _resolve_main_and_deployed_shas,
)
from app.modules.server.application.commands.stop_server import StopServerCommand
from app.modules.server.application.lifecycle_lock import ServerLifecycleLeaseManager
from app.modules.server.application.services.filesystem_reconciliation import (
    FilesystemReconciliationService,
)
from app.modules.server.domain.value_objects import ServerType
from app.modules.server.infrastructure.models import ServerModel
from app.modules.versioning.application import (
    refresh_orchestrator as refresh_orchestrator_module,
)
from app.modules.versioning.application.loader_ref import derive_loader_ref_from_parts
from app.modules.versioning.application.lockfile_service import LockfileService
from app.modules.versioning.application.refresh_orchestrator import (
    STEP_BOOT_LOG,
    STEP_PROCESS_ALIVE,
    STEP_READINESS,
    STEP_STABILITY,
    ConfirmUpgradeCommand,
    ConfirmUpgradeCommandHandler,
    FencingGuard,
    HealthGateEvaluator,
    LiveRefreshRequest,
    LiveRefreshService,
    ManualRuntimeOverride,
    RefreshOrchestrator,
    RefreshServerCommand,
    RefreshServerCommandHandler,
    ReleaseRefreshPinsCommand,
    ReleaseRefreshPinsCommandHandler,
    RollbackRefreshCommand,
    RollbackRefreshCommandHandler,
    TriadRollbackService,
    _compute_upgrade_superseded_paths,
    _restore_server_metadata_snapshot,
    _sync_server_metadata_from_lockfile,
    carry_complement_entries,
    check_refresh_free_space,
    check_swap_preconditions,
    check_worktree_locks,
    discover_complement_entries,
    parse_retention_policy,
    previous_tree_path,
    required_free_bytes,
    run_health_gate,
    staging_enospc_guard,
)
from app.modules.versioning.application.refresh_recovery import RefreshStartupReconciler
from app.modules.versioning.application.repo_lease import RepoLeaseManager, RepoLeaseToken
from app.modules.versioning.domain.lockfile import (
    EnvServer,
    LecRef,
    LoaderRef,
    LockfileFile,
    LockfileV21,
    Origin,
    dump_lockfile,
    parse_lec_key,
    parse_lockfile,
)
from app.modules.versioning.domain.runtime_liveness import (
    RuntimeLiveness,
    RuntimeLivenessUnknownError,
    RuntimeState,
)
from app.modules.versioning.infrastructure import clean_export as clean_export_module
from app.modules.versioning.infrastructure import runtime_adapters as runtime_adapters_module
from app.modules.versioning.infrastructure.btrfs_zfs_driver import BtrfsZfsSnapshotDriver
from app.modules.versioning.infrastructure.clean_export import (
    EXPORT_MARKER_NAME,
    CleanExportRequest,
    CleanExportResult,
    CleanExportService,
    _unix_args_relpath,
)
from app.modules.versioning.infrastructure.directory_swap import (
    PHASE_PREPARED,
    PHASE_SWAP_COMPLETED,
    PHASE_SWAP_ROLLED_BACK,
    PHASE_SWAPPING_IN_STAGING,
    PHASE_SWAPPING_OUT_LIVE,
    DirectorySwapJournal,
    SwapJournalRecord,
    classify_swap_state,
    recover_interrupted_swap,
    rename_exchange,
    swap_directories,
)
from app.modules.versioning.infrastructure.git_branches import GitBranchService
from app.modules.versioning.infrastructure.git_repository import (
    LOCKFILE_RELPATH,
    MAIN_BRANCH,
    GitRepositoryService,
)
from app.modules.versioning.infrastructure.refresh_journal import (
    JOURNAL_FILENAME,
    RefreshJournalRecord,
    RefreshJournalRepository,
    assert_no_unresolved_refresh,
)
from app.modules.versioning.infrastructure.runtime_adapters import (
    CleanExportStageAdapter,
    DockerServerRuntimeAdapter,
    require_docker_provider,
)
from app.modules.versioning.infrastructure.server_tree_scanner import scan_server_tree
from app.registration import _build_live_refresh_service
from tests.helpers import seed_server

_POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix",
    reason="P2 Advanced-mode refresh/swap is POSIX-only; Windows remains Simple-only",
)
_REQUIRES_GIT = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="git binary is required",
)

SERVER_ID = "srv-refresh"
STAGING_NAME = f"{SERVER_ID}.staging"
LEC_KEY = "paper/1.20.4/499"
BACKUP_ID = "backup-1"
PREV_SHA = "a" * 40
TARGET_SHA = "b" * 40

EXPECTED_CARRIED = (
    ".onx",
    ".onx-manager",
    "config/custom.yml",
    "logs",
    "ops.json",
    "plugins/Essentials",
    "whitelist.json",
    "world",
    "world_custom",
    "world_nether",
)


# ----------------------------------------------------------------------
# Shared fixtures, helpers, and fakes
# ----------------------------------------------------------------------


@dataclass
class RefreshTestEnv:
    layout: HostStateLayout
    repository: RefreshJournalRepository
    servers_root: Path
    async_factory: async_sessionmaker[AsyncSession]
    sync_factory: sessionmaker[Session]


def _make_layout(tmp_path: Path) -> HostStateLayout:
    return ensure_host_state_layout(
        AppSettings(
            host_state_dir=str(tmp_path / "host-state"),
            servers_data_dir=str(tmp_path / "servers"),
        )
    )


def _sample_lockfile(*, with_lec: bool = False) -> LockfileV21:
    return LockfileV21(
        format=2,
        mc="1.20.4",
        loader=LoaderRef(id="paper", version="499"),
        base_overrides={},
        files=(),
        lec=LecRef(key=LEC_KEY) if with_lec else None,
    )


def _write(root: Path, relpath: str, data: str) -> None:
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data, encoding="utf-8")


def _write_marker(directory: Path, export_id: str = "exp-1", file_count: int = 4) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / EXPORT_MARKER_NAME).write_text(
        json.dumps({"export_id": export_id, "file_count": file_count}),
        encoding="utf-8",
    )


def _populate_live_full(live: Path) -> None:
    _write(live, "server.properties", "motd=live\n")
    _write(live, "config/app.yml", "live: true\n")
    _write(live, "config/custom.yml", "custom: true\n")
    _write(live, "plugins/sample/config.yml", "live: true\n")
    _write(live, "plugins/Essentials/warps/home.yml", "world: world\n")
    _write(live, "world/level.dat", "live-world")
    _write(live, "world_nether/region/r.0.0.mca", "nether")
    _write(live, "world_custom/level.dat", "custom-world")
    _write(live, "logs/latest.log", "log")
    _write(live, "ops.json", '["alice"]')
    _write(live, "whitelist.json", '["alice"]')
    _write(live, ".onx/worktrees/feature/notes.txt", "uncommitted")
    _write(live, ".onx-manager/server.json", '{"mode": "advanced"}')


def _populate_live_minimal(live: Path) -> None:
    _write(live, "server.properties", "motd=live\n")
    _write(live, "config/app.yml", "app: live\n")
    _write(live, "ops.json", '["alice"]')
    _write(live, "plugins/Essentials/warps/home.yml", "home: world\n")
    _write(live, "world/level.dat", "live-world")
    _write(live, ".onx/worktrees/feature/notes.txt", "uncommitted\n")


def _stage_export_files(staging: Path, export_id: str = "exp-1") -> None:
    _write(staging, "server.properties", "motd=staged\n")
    _write(staging, "config/app.yml", "staged: true\n")
    _write(staging, "plugins/sample/config.yml", "staged: true\n")
    _write_marker(staging, export_id=export_id)


@pytest.fixture
def refresh_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[RefreshTestEnv]:
    """Bind RefreshJournalRepository and RepoLeaseManager to the autouse isolated DB."""
    monkeypatch.delenv("ONX_MASTER_KEK_FILE", raising=False)
    monkeypatch.setenv("ONX_MASTER_KEK", "6c" * 32)
    assert database._engine is not None
    assert database._session_factory is not None

    sync_engine = create_engine(
        database._engine.url.set(drivername="sqlite"),
        connect_args={"check_same_thread": False, "timeout": 30.0},
    )
    sync_factory = sessionmaker(bind=sync_engine, expire_on_commit=False)

    layout = _make_layout(tmp_path)
    servers_root = tmp_path / "servers"
    servers_root.mkdir(parents=True, exist_ok=True)
    repository = RefreshJournalRepository(
        layout,
        session_factory=database._session_factory,
        sync_session_factory=sync_factory,
    )
    env = RefreshTestEnv(
        layout=layout,
        repository=repository,
        servers_root=servers_root,
        async_factory=database._session_factory,
        sync_factory=sync_factory,
    )
    try:
        yield env
    finally:
        repository.close()
        sync_engine.dispose()


@pytest.fixture
def disk_env(
    tmp_path: Path,
) -> tuple[HostStateLayout, Path, CleanExportRequest]:
    layout = _make_layout(tmp_path)
    root = tmp_path / "servers" / SERVER_ID
    root.mkdir(parents=True)
    _write(root, "config/app.yml", "feature: true\n")
    _write(root, "server.properties", "motd=Live\n")
    lockfile = _sample_lockfile()
    initialized = GitRepositoryService(layout).initialize(SERVER_ID, root, lockfile)
    request = CleanExportRequest(
        server_id=SERVER_ID,
        server_root=root,
        commit_sha=initialized.main_sha,
        destination=tmp_path / "export",
        lockfile=lockfile,
    )
    return layout, root, request


class _FakeDialectRepo:
    def __init__(self, dialect: str) -> None:
        self.dialect_name = dialect


class _FakeDockerCli:
    """Minimal stateful Docker CLI for container resolution and cleanup."""

    def __init__(
        self,
        existing: dict[str, bool | str] | None = None,
        *,
        stop_effective: bool = True,
    ) -> None:
        self.state = dict(existing or {})
        self.stop_effective = stop_effective
        self.calls: list[list[str]] = []
        self.inspect_failure: Exception | None = None
        self.roles: dict[str, str] = {}

    @staticmethod
    def container_id(name: str) -> str:
        return hashlib.sha256(name.encode()).hexdigest()

    def __call__(self, args: list[str], _timeout: float) -> str:
        self.calls.append(list(args))
        if args[0] == "ps":
            return "\n".join(
                json.dumps({
                    "ID": self.container_id(name),
                    "Names": name,
                    "Labels": ",".join((
                        f"com.onx-manager.server_id={SERVER_ID}",
                        f"com.onx-manager.role={self.roles.get(name, 'live')}",
                    )),
                })
                for name in self.state
            )
        name = next(
            (name for name in self.state if self.container_id(name) == args[-1]), None
        )
        if args[0] == "inspect":
            if self.inspect_failure is not None:
                raise self.inspect_failure
            if name is None:
                raise RuntimeError("no such container")
            state = self.state[name]
            state = ("running" if state else "exited") if isinstance(state, bool) else state
            return json.dumps({
                "id": self.container_id(name),
                "name": f"/{name}",
                "state": {
                    "Status": state,
                    "Running": state in ("running", "paused", "restarting"),
                    "Paused": state == "paused",
                    "Restarting": state == "restarting",
                },
                "labels": {"com.onx-manager.server_id": SERVER_ID},
            })
        if args[0] in ("kill", "stop") and self.stop_effective and name is not None:
            self.state[name] = False
        if args[:2] == ["rm", "-f"] and self.stop_effective and name is not None:
            del self.state[name]
        return ""

    def commands(self, verb: str) -> list[list[str]]:
        return [call for call in self.calls if call and call[0] == verb]

    def inspected_ids(self) -> list[str]:
        return [call[-1] for call in self.commands("inspect")]


def _adapter_with_docker(
    docker: _FakeDockerCli,
    *,
    container_name: str | None = None,
    start_handler: Any = None,
    stop_handler: Any = None,
    command_timeout_seconds: float = 240.0,
) -> DockerServerRuntimeAdapter:
    async def default_start(_command: StartServerCommand) -> CommandResult:
        return CommandResult(success=True)

    async def default_stop(_command: StopServerCommand) -> CommandResult:
        return CommandResult(success=True, data={"stop_confirmed": True})

    return DockerServerRuntimeAdapter(
        server_id=SERVER_ID,
        loop=asyncio.get_running_loop(),
        start_handler=start_handler or default_start,
        stop_handler=stop_handler or default_stop,
        server_dir=Path("/tmp"),
        startup_timeout_seconds=30,
        provider_name="docker",
        container_name=container_name,
        docker_command=docker,
        command_timeout_seconds=command_timeout_seconds,
    )


class _RecordingExportService:
    def __init__(self) -> None:
        self.requests: list[Any] = []
        self.thread_ids: list[int] = []

    def export(self, request: Any, *, fencing_verifier: Any = None) -> CleanExportResult:
        self.requests.append(request)
        self.thread_ids.append(threading.get_ident())
        if fencing_verifier is not None:
            fencing_verifier()
        destination = Path(request.destination)
        return CleanExportResult(
            root=destination,
            marker_path=destination / EXPORT_MARKER_NAME,
            file_count=0,
            total_bytes=0,
            export_id=request.export_id,
        )


class _ExplodingLeaseManager:
    """Fails the test if a fail-closed guard lets lease acquisition through."""

    def acquire(self, *_args: object, **_kwargs: object) -> None:
        raise AssertionError("repo lease must not be acquired on a non-POSIX host")


class _RecordingSwapJournal(DirectorySwapJournal):
    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.phases: list[str] = []

    def write(self, record: SwapJournalRecord) -> None:
        self.phases.append(record.phase)
        super().write(record)


@dataclass
class _FakeRuntime:
    running: bool = True
    stop_confirmed: bool = True
    start_ok: bool = True
    alive: bool = True
    log: str = "Done (1.234s)! For help, type help"
    ready_ok: bool = True
    events: list[str] = field(default_factory=list)
    start_hooks: list[str] = field(default_factory=list)
    refresh_start: datetime | None = None
    prepared_journal: str | None = None

    def runtime_liveness(self) -> RuntimeLiveness:
        return RuntimeLiveness(
            RuntimeState.RUNNING if self.running else RuntimeState.STOPPED,
            identity="test-runtime-generation",
        )

    def stop(self, *, expected_identity: str | None = None) -> bool:  # noqa: ARG002
        self.events.append("stop")
        if not self.stop_confirmed:
            return False
        self.running = False
        return True

    def start(self) -> bool:
        self.events.append("start")
        self.start_hooks.append("start")
        if not self.start_ok:
            return False
        self.running = True
        return True

    def mark_refresh_start(self, started_at: datetime) -> None:
        self.refresh_start = started_at
        self.start_hooks.append("mark_refresh_start")

    def prepare_start(self, journal_id: str) -> None:
        self.prepared_journal = journal_id
        self.start_hooks.append(f"prepare:{journal_id}")

    def process_alive(self) -> bool:
        return self.alive

    def boot_log(self) -> str:
        return self.log

    def ready(self) -> bool:
        return self.ready_ok


@dataclass
class _StuckStopRuntime(_FakeRuntime):
    """stop() claims success while the container remains running (B-2)."""

    def stop(self, *, expected_identity: str | None = None) -> bool:  # noqa: ARG002
        self.events.append("stop")
        return True


@dataclass
class _FakeBackupService:
    backup_id: str = BACKUP_ID
    pinned: dict[str, bool] = field(default_factory=dict)
    created: list[tuple[str, Path]] = field(default_factory=list)
    restored: list[tuple[str, str, Path]] = field(default_factory=list)
    unpinned: list[str] = field(default_factory=list)

    async def create_pinned_backup(
        self, server_id: str, live_dir: Path, *, operation_id: str
    ) -> VerifiedBackupReceipt:
        self.created.append((server_id, Path(live_dir)))
        self.pinned[self.backup_id] = False
        return VerifiedBackupReceipt(
            backup_id=self.backup_id, server_id=server_id, operation_id=operation_id
        )

    async def restore_backup(self, server_id: str, backup_id: str, live_dir: Path) -> None:
        self.restored.append((server_id, backup_id, Path(live_dir)))
        target = Path(live_dir)
        (target / "world").mkdir(parents=True, exist_ok=True)
        (target / "world" / "level.dat").write_text("backup-world", encoding="utf-8")

    async def set_pinned(self, _server_id: str, backup_id: str, pinned: bool) -> None:
        self.pinned[backup_id] = pinned
        if not pinned:
            self.unpinned.append(backup_id)


class _FakeExporter:
    def __init__(self, export_id: str = "exp-1", ops: str = '["staged"]') -> None:
        self.export_id = export_id
        self.ops = ops
        self.calls: list[tuple[Path, str]] = []
        self.kwargs: list[dict[str, Any]] = []
        self.fencing_calls = 0

    async def __call__(
        self,
        staging: Path,
        commit_sha: str,
        *,
        export_id: str = "",
        fencing_verifier: Callable[[], None] | None = None,
    ) -> None:
        self.calls.append((Path(staging), commit_sha))
        self.kwargs.append({"export_id": export_id, "fencing_verifier": fencing_verifier})
        if fencing_verifier is not None:
            fencing_verifier()
            self.fencing_calls += 1
        staging.mkdir(parents=True, exist_ok=False)
        (staging / "server.properties").write_text(f"motd={commit_sha}\n", encoding="utf-8")
        (staging / "config").mkdir()
        (staging / "config" / "app.yml").write_text(f"config={commit_sha}\n", encoding="utf-8")
        (staging / "ops.json").write_text(self.ops, encoding="utf-8")
        (staging / "plugins" / "sample").mkdir(parents=True)
        (staging / "plugins" / "sample" / "config.yml").write_text(
            "sample: true\n", encoding="utf-8"
        )
        _write_marker(staging, export_id=self.export_id, file_count=5)


class _FakeLeaseContext:
    def __init__(self, log: list[str], name: str, token: int) -> None:
        self._log = log
        self._name = name
        self._token = token

    async def __aenter__(self) -> SimpleNamespace:
        self._log.append(f"{self._name}:enter")
        return SimpleNamespace(fencing_token=self._token)

    async def __aexit__(self, *_exc: object) -> bool:
        self._log.append(f"{self._name}:exit")
        return False


class _FakeLeaseManager:
    def __init__(self, log: list[str], name: str, token: int) -> None:
        self._log = log
        self._name = name
        self._token = token

    def acquire(
        self,
        _server_id: str,
        *,
        holder: str,
        wait_timeout: float | None = None,
    ) -> _FakeLeaseContext:
        del holder, wait_timeout
        return _FakeLeaseContext(self._log, self._name, self._token)


class _LoggingRepoLeaseManager(RepoLeaseManager):
    """Real fenced repo lease recording acquire/exit ordering."""

    def __init__(self, log: list[str], **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self._log = log

    @asynccontextmanager
    async def acquire(
        self,
        server_id: str,
        *,
        holder: str,
        wait_timeout: float | None = None,
        ttl_seconds: float | None = None,
    ):
        self._log.append("repo:enter")
        try:
            async with super().acquire(
                server_id,
                holder=holder,
                wait_timeout=wait_timeout,
                ttl_seconds=ttl_seconds,
            ) as token:
                yield token
        finally:
            self._log.append("repo:exit")


class _LostRepoLeaseManager:
    def __init__(self) -> None:
        self.acquired = 0

    @asynccontextmanager
    async def acquire(self, _server_id: str, *, holder: str, wait_timeout: float | None = None):
        del holder, wait_timeout
        self.acquired += 1
        yield SimpleNamespace(fencing_token=7, is_lost=True)


class _RejectingRepoLease:
    def assert_fencing_token_sync(self, server_id: str, fencing_token: int) -> None:
        raise FencingTokenMismatchError(
            server_id=server_id,
            expected_token=fencing_token,
            actual_token=fencing_token + 1,
        )


class _StubRefreshService:
    def __init__(self, label: str) -> None:
        self.label = label
        self.requests: list[LiveRefreshRequest] = []

    async def refresh(self, request: LiveRefreshRequest) -> Any:
        self.requests.append(request)
        return SimpleNamespace(label=self.label)


def _repo_lease(env: RefreshTestEnv) -> RepoLeaseManager:
    return RepoLeaseManager(
        locks_dir=env.layout.locks,
        session_factory=env.async_factory,
        sync_session_factory=env.sync_factory,
        wait_timeout_seconds=5.0,
    )


def _orchestrator(env: RefreshTestEnv) -> RefreshOrchestrator:
    return RefreshOrchestrator(
        env.layout,
        repository=env.repository,
        servers_data_dir=env.servers_root,
    )


def _reconciler(env: RefreshTestEnv) -> RefreshStartupReconciler:
    return RefreshStartupReconciler(
        env.layout,
        repository=env.repository,
        servers_data_dir=env.servers_root,
    )


def _live_request(
    env: RefreshTestEnv,
    *,
    retention: str = "until_health_gate",
    previous_sha: str = PREV_SHA,
    target_sha: str = TARGET_SHA,
) -> LiveRefreshRequest:
    return LiveRefreshRequest(
        server_id=SERVER_ID,
        live_dir=env.servers_root / SERVER_ID,
        staging_dir=env.servers_root / STAGING_NAME,
        export_bytes=0,
        retention_policy=retention,
        previous_main_sha=previous_sha,
        target_main_sha=target_sha,
        export_id="exp-1",
    )


def _live_service(
    env: RefreshTestEnv,
    *,
    runtime: _FakeRuntime | DockerServerRuntimeAdapter,
    backup: _FakeBackupService,
    exporter: _FakeExporter,
    lifecycle: Any | None = None,
    repo: Any | None = None,
    reset_main_ref: Callable[[str, str], None] | None = None,
    now: datetime | None = None,
) -> LiveRefreshService:
    return LiveRefreshService(
        env.layout,
        repository=env.repository,
        runtime=runtime,
        backup_service=backup,
        stage_export=exporter,
        lifecycle_lease=lifecycle,
        repo_lease=repo if repo is not None else _repo_lease(env),
        reset_main_ref=reset_main_ref,
        servers_data_dir=env.servers_root,
        now=(lambda: now) if now is not None else None,
    )


def _snapshot_manifest(env: RefreshTestEnv, snapshot_id: str) -> dict[str, object]:
    path = env.layout.class_c_vault_dir(SERVER_ID) / snapshot_id / "manifest.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _retained_tree(journal: RefreshJournalRecord) -> Path:
    if journal.used_exchange:
        return Path(journal.staging_path)
    if journal.previous_path:
        return Path(journal.previous_path)
    return previous_tree_path(journal.live_path)


# ----------------------------------------------------------------------
# 1. Runtime & export adapters and fail-closed guards (cross-platform)
# ----------------------------------------------------------------------


class TestRuntimeAndExportAdapters:
    def test_require_docker_provider_fails_closed(self) -> None:
        with pytest.raises(ServerModeVersioningDisabledError, match="Docker"):
            require_docker_provider("podman")
        assert require_docker_provider("docker") == "docker"

    async def test_docker_runtime_adapter_rejects_non_docker_provider(self, tmp_path: Path) -> None:
        with pytest.raises(ServerModeVersioningDisabledError, match="Docker"):
            DockerServerRuntimeAdapter(
                server_id=SERVER_ID,
                loop=asyncio.get_running_loop(),
                start_handler=cast(Any, None),
                stop_handler=cast(Any, None),
                server_dir=tmp_path,
                startup_timeout_seconds=30,
                provider_name="podman",
            )

    def test_live_refresh_rejects_non_sqlite_dialect(self, tmp_path: Path) -> None:
        layout = _make_layout(tmp_path)
        with pytest.raises(ServerModeVersioningDisabledError, match="SQLite"):
            LiveRefreshService(
                layout,
                repository=cast(Any, _FakeDialectRepo("postgresql")),
                repo_lease=cast(Any, object()),
            )

    def test_live_refresh_accepts_sqlite_and_uses_runtime_timeout(self, tmp_path: Path) -> None:
        layout = _make_layout(tmp_path)
        runtime = SimpleNamespace(
            startup_timeout_seconds=77,
            process_alive=lambda: True,
            boot_log=lambda: "",
            ready=lambda: True,
        )
        service = LiveRefreshService(
            layout,
            repository=cast(Any, _FakeDialectRepo("sqlite")),
            runtime=cast(Any, runtime),
            repo_lease=cast(Any, object()),
        )

        evaluator = service._evaluator(cast(Any, runtime))
        assert evaluator.timeout == 77.0

    async def test_docker_runtime_adapter_routes_start_and_stop_through_handlers(self) -> None:
        container = f"onx-{SERVER_ID}"
        docker = _FakeDockerCli()
        start_commands: list[StartServerCommand] = []
        stop_commands: list[StopServerCommand] = []

        async def start_handler(command: StartServerCommand) -> CommandResult:
            start_commands.append(command)
            docker.state[container] = True
            return CommandResult(success=True)

        async def stop_handler(command: StopServerCommand) -> CommandResult:
            stop_commands.append(command)
            docker.state[container] = False
            return CommandResult(success=True, data={"stop_confirmed": True})

        adapter = _adapter_with_docker(
            docker,
            start_handler=start_handler,
            stop_handler=stop_handler,
        )
        adapter.mark_refresh_start(datetime.now(UTC))
        adapter.prepare_start("journal-own")

        assert await asyncio.to_thread(adapter.start) is True
        assert await asyncio.to_thread(adapter.stop) is True
        assert adapter.refresh_start is not None
        assert start_commands[0].server_id == SERVER_ID
        assert start_commands[0].allow_journal_id == "journal-own"
        assert stop_commands[0].server_id == SERVER_ID

    async def test_stop_server_not_running_forces_kill_from_fresh_inspect(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """B-1: a DB-derived ServerNotRunningError must force-stop Docker."""

        async def stop_handler(_command: StopServerCommand) -> CommandResult:
            raise ServerNotRunningError(SERVER_ID)

        container = f"onx-{SERVER_ID}"
        docker = _FakeDockerCli({container: True}, stop_effective=True)
        adapter = _adapter_with_docker(docker, stop_handler=stop_handler)
        monkeypatch.setattr(runtime_adapters_module, "DOCKER_STOP_VERIFY_TIMEOUT_SECONDS", 0.5)

        assert await asyncio.to_thread(adapter.stop) is True
        container_id = docker.container_id(container)
        assert docker.commands("kill") == [["kill", container_id]]
        assert docker.commands("rm") == [["rm", "-f", container_id]]
        assert container not in docker.state

    async def test_stop_returns_false_when_container_survives_force_stop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """B-1: stop() must never report success from a stale/DB value."""

        async def stop_handler(_command: StopServerCommand) -> CommandResult:
            return CommandResult(success=True, data={"stop_confirmed": True})

        container = f"onx-{SERVER_ID}"
        docker = _FakeDockerCli({container: True}, stop_effective=False)
        adapter = _adapter_with_docker(docker, stop_handler=stop_handler)
        monkeypatch.setattr(runtime_adapters_module, "DOCKER_STOP_VERIFY_TIMEOUT_SECONDS", 0.02)
        monkeypatch.setattr(runtime_adapters_module, "DOCKER_STOP_POLL_INTERVAL_SECONDS", 0.001)

        assert await asyncio.to_thread(adapter.stop) is False
        container_id = docker.container_id(container)
        assert docker.commands("kill") == [["kill", container_id]]
        assert docker.commands("rm") == [["rm", "-f", container_id]]
        assert docker.state[container] is True

    async def test_start_failure_raises_conflict_and_removes_container(self) -> None:
        """B-2: a failed start raises ConflictError and cleans up any spawned container."""
        container = f"onx-{SERVER_ID}"
        docker = _FakeDockerCli()

        async def start_handler(_command: StartServerCommand) -> CommandResult:
            docker.state[container] = True
            return CommandResult(success=False, error="boom")

        adapter = _adapter_with_docker(docker, start_handler=start_handler)
        adapter.prepare_start("journal-own")

        with pytest.raises(ConflictError, match="boom"):
            await asyncio.to_thread(adapter.start)

        container_id = docker.container_id(container)
        assert docker.commands("kill") == [["kill", container_id]]
        assert docker.commands("rm") == [["rm", "-f", container_id]]
        assert container not in docker.state

    async def test_start_timeout_kills_and_removes_container(self) -> None:
        """B-2: a timed-out start handler can still have created the container."""
        never = asyncio.Event()
        container = f"onx-{SERVER_ID}"
        docker = _FakeDockerCli()

        async def start_handler(_command: StartServerCommand) -> CommandResult:
            docker.state[container] = True
            await never.wait()
            return CommandResult(success=True)

        adapter = _adapter_with_docker(
            docker,
            start_handler=start_handler,
            command_timeout_seconds=0.02,
        )
        adapter.prepare_start("journal-own")

        with pytest.raises(TimeoutError):
            await asyncio.to_thread(adapter.start)

        container_id = docker.container_id(container)
        assert docker.commands("kill") == [["kill", container_id]]
        assert docker.commands("rm") == [["rm", "-f", container_id]]
        assert container not in docker.state

    async def test_explicit_legacy_container_name_is_used(self) -> None:
        """B-3: the DB external_id is authoritative, including legacy mcs- names."""
        container = f"mcs-{SERVER_ID}"
        docker = _FakeDockerCli({container: True})
        adapter = _adapter_with_docker(docker, container_name=container)

        observed = await asyncio.to_thread(adapter.runtime_liveness)
        assert observed.state == RuntimeState.RUNNING
        assert observed.identity == docker.container_id(container)
        assert docker.inspected_ids() == [observed.identity]

    async def test_legacy_mcs_name_resolved_when_onx_name_missing(self) -> None:
        """B-3: pre-rename containers stay operable via mcs-{server_id}."""
        legacy = f"mcs-{SERVER_ID}"
        docker = _FakeDockerCli({legacy: True})
        adapter = _adapter_with_docker(docker)

        observed = await asyncio.to_thread(adapter.runtime_liveness)
        assert observed.state == RuntimeState.RUNNING
        assert observed.identity == docker.container_id(legacy)

    async def test_explicit_name_docker_mismatch_fails_closed(self) -> None:
        """B-3: never act on a different container than the recorded handle."""
        docker = _FakeDockerCli({f"onx-{SERVER_ID}": True})
        adapter = _adapter_with_docker(docker, container_name="onx-recorded-container")

        observed = await asyncio.to_thread(adapter.runtime_liveness)
        assert observed.state == RuntimeState.UNKNOWN
        assert "mismatch" in (observed.cause or "")
        assert observed.override_allowed is False
        with pytest.raises(RuntimeLivenessUnknownError):
            await asyncio.to_thread(adapter.stop)
        assert not docker.commands("kill")
        assert not docker.commands("rm")

    async def test_isolated_branch_does_not_count_as_a_live_runtime(self) -> None:
        docker = _FakeDockerCli({"isolated-branch": True})
        docker.roles["isolated-branch"] = "branch-runtime"
        adapter = _adapter_with_docker(docker)
        assert (await asyncio.to_thread(adapter.runtime_liveness)).state == RuntimeState.STOPPED

    @pytest.mark.parametrize("status", ["paused", "restarting"])
    async def test_paused_or_restarting_container_is_not_stopped(self, status: str) -> None:
        adapter = _adapter_with_docker(_FakeDockerCli({f"onx-{SERVER_ID}": status}))
        evidence = await asyncio.to_thread(adapter.runtime_liveness)
        assert evidence.state == RuntimeState.RUNNING

    async def test_docker_stop_timeout_never_retries_or_escalates(self) -> None:
        docker = _FakeDockerCli({f"onx-{SERVER_ID}": True})
        entered = asyncio.Event()

        async def stop_handler(_command: StopServerCommand) -> CommandResult:
            entered.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        adapter = _adapter_with_docker(
            docker, stop_handler=stop_handler, command_timeout_seconds=0.05
        )
        with pytest.raises(RuntimeLivenessUnknownError, match="timed out"):
            await asyncio.to_thread(adapter.stop)
        assert entered.is_set()
        assert not docker.commands("kill")
        assert not docker.commands("rm")

    async def test_clean_export_adapter_runs_off_loop_and_forwards_request(
        self, tmp_path: Path
    ) -> None:
        layout = _make_layout(tmp_path)
        service = _RecordingExportService()
        adapter = CleanExportStageAdapter(
            layout,
            server_id=SERVER_ID,
            server_root=tmp_path,
            lockfile=_sample_lockfile(with_lec=True),
            loop=asyncio.get_running_loop(),
            export_service=cast(Any, service),
            panel_properties={"rcon.password": "secret"},
            jvm_args="-Xmx2G",
            lec_root=tmp_path / "lec",
        )
        fencing_calls: list[str] = []
        loop_thread = threading.get_ident()

        result = await adapter(
            tmp_path / "staging",
            TARGET_SHA,
            export_id="exp-adapter",
            fencing_verifier=lambda: fencing_calls.append("checked"),
        )

        assert result.export_id == "exp-adapter"
        assert service.thread_ids[0] != loop_thread
        assert fencing_calls == ["checked"]
        request = service.requests[0]
        assert request.export_id == "exp-adapter"
        assert request.secrets == {}
        assert request.panel_properties == {"rcon.password": "secret"}
        assert request.jvm_args == "-Xmx2G"
        assert Path(request.lec_root) == tmp_path / "lec"

    async def test_clean_export_adapter_requires_authoritative_lockfile(
        self, tmp_path: Path
    ) -> None:
        layout = _make_layout(tmp_path)
        adapter = CleanExportStageAdapter(
            layout,
            server_id=SERVER_ID,
            server_root=tmp_path,
            lockfile=None,
            loop=asyncio.get_running_loop(),
            export_service=cast(Any, _RecordingExportService()),
        )

        with pytest.raises(ValidationError, match="lockfile"):
            await adapter(
                tmp_path / "staging",
                TARGET_SHA,
                export_id="exp-adapter",
                fencing_verifier=lambda: None,
            )

    def test_free_bytes_uses_shutil_disk_usage(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delattr(os, "statvfs", raising=False)
        monkeypatch.setattr(
            refresh_orchestrator_module.shutil,
            "disk_usage",
            lambda _path: SimpleNamespace(free=4242),
        )
        assert refresh_orchestrator_module._free_bytes(tmp_path) == 4242

    async def test_live_refresh_service_operations_fail_closed_on_non_posix(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout = _make_layout(tmp_path)
        service = LiveRefreshService(
            layout,
            repository=cast(Any, _FakeDialectRepo("sqlite")),
            repo_lease=cast(Any, _ExplodingLeaseManager()),
        )
        request = LiveRefreshRequest(
            server_id=SERVER_ID,
            live_dir=tmp_path / "live",
            staging_dir=tmp_path / "staging",
            export_bytes=0,
        )

        def _forbidden(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("POSIX-only refresh path reached on a non-POSIX host")

        monkeypatch.setattr(os, "statvfs", _forbidden, raising=False)
        monkeypatch.setattr(refresh_orchestrator_module, "_free_bytes", _forbidden)
        monkeypatch.setattr(os, "name", "nt")

        for call in (
            lambda: service.refresh(request),
            lambda: service.rollback(SERVER_ID),
            lambda: service.confirm_upgrade_unpin(SERVER_ID),
            lambda: service.release_pins(SERVER_ID),
        ):
            with pytest.raises(ServerModeVersioningDisabledError, match="POSIX hosts"):
                await call()

    async def test_build_live_refresh_service_fails_closed_on_non_posix(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _forbidden(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("layout must not be resolved on a non-POSIX host")

        monkeypatch.setattr("app.core.host_state.ensure_host_state_layout", _forbidden)
        monkeypatch.setattr(os, "name", "nt")

        with pytest.raises(ServerModeVersioningDisabledError, match="POSIX hosts"):
            await _build_live_refresh_service(SERVER_ID, event_bus=EventBus())

    async def test_build_live_refresh_service_rejects_simple_mode_on_posix(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout = _make_layout(tmp_path)
        monkeypatch.setattr(os, "name", "posix")
        monkeypatch.setattr(
            "app.core.host_state.ensure_host_state_layout",
            lambda *_args, **_kwargs: layout,
        )

        def _forbidden(_provider: object) -> None:
            raise AssertionError("Docker provider check must not run before the mode guard")

        monkeypatch.setattr(runtime_adapters_module, "require_docker_provider", _forbidden)

        await seed_server(
            "srv-simple-build",
            "simple-build",
            None,
            server_type="vanilla",
            minecraft_version="1.20.4",
            status="STOPPED",
            port=25565,
            mode="simple",
        )

        with pytest.raises(ServerModeVersioningDisabledError, match="simple mode"):
            await _build_live_refresh_service("srv-simple-build", event_bus=EventBus())


# ----------------------------------------------------------------------
# 2. Btrfs/ZFS copy-on-write snapshot driver (cross-platform, mocked)
# ----------------------------------------------------------------------


class TestBtrfsZfsSnapshotDriver:
    def test_clone_world_invokes_reflink(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        dst = tmp_path / "dst"
        world_dir = src / "world"
        world_dir.mkdir(parents=True)
        (world_dir / "level.dat").write_bytes(b"worlddata")

        mock_proc = MagicMock(returncode=0)
        with patch("subprocess.run", return_value=mock_proc) as mock_run:
            BtrfsZfsSnapshotDriver.clone_world(src, dst, world_names=["world"])

            assert mock_run.called
            args = mock_run.call_args[0][0]
            assert args[0] == "cp"
            assert "--reflink=always" in args
            assert "-r" in args
            assert str(world_dir.resolve()) in args
            assert str((dst / "world").resolve()) in args

    def test_clone_world_failure_raises_storage_cow_error(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        dst = tmp_path / "dst"
        (src / "world").mkdir(parents=True)

        mock_proc = MagicMock(
            returncode=1,
            stderr="cp: failed to clone: Operation not supported",
        )
        with (
            patch("subprocess.run", return_value=mock_proc),
            pytest.raises(StorageCowUnavailableError) as exc_info,
        ):
            BtrfsZfsSnapshotDriver.clone_world(src, dst, world_names=["world"])

        err = exc_info.value
        assert err.code == "STORAGE_COW_UNAVAILABLE"
        assert "reflink" in err.message.lower() or "copy-on-write" in err.message.lower()

    def test_snapshot_creation_and_restore_cycle(self, tmp_path: Path) -> None:
        src = tmp_path / "live"
        snapshot = tmp_path / "snapshot"
        restored = tmp_path / "restored"

        world = src / "world"
        world.mkdir(parents=True)
        (world / "level.dat").write_bytes(b"12345678")

        def fake_cp(cmd: list[str], **_kwargs: object) -> MagicMock:
            dst_w = Path(cmd[4])
            dst_w.mkdir(parents=True, exist_ok=True)
            (dst_w / "level.dat").write_bytes(b"cloned")
            return MagicMock(returncode=0)

        with patch("subprocess.run", side_effect=fake_cp) as mock_run:
            size = BtrfsZfsSnapshotDriver.create_snapshot(src, snapshot, world_names=["world"])
            assert isinstance(size, int)
            assert (snapshot / "world").is_dir()

            BtrfsZfsSnapshotDriver.restore_snapshot(snapshot, restored, world_names=["world"])
            assert (restored / "world").is_dir()
            assert mock_run.call_count == 2

    def test_clone_world_timeout_raises_storage_cow_error(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        dst = tmp_path / "dst"
        (src / "world").mkdir(parents=True)

        with (
            patch(
                "subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd="cp", timeout=300),
            ),
            pytest.raises(StorageCowUnavailableError) as exc_info,
        ):
            BtrfsZfsSnapshotDriver.clone_world(src, dst, world_names=["world"])

        err = exc_info.value
        assert err.code == "STORAGE_COW_UNAVAILABLE"
        assert "timed out" in err.message.lower()


# ----------------------------------------------------------------------
# 3. Health gate, retention policies, and fencing guard (cross-platform)
# ----------------------------------------------------------------------


class TestHealthGateAndPolicies:
    async def test_health_gate_process_death_fails_first_step(self) -> None:
        result = await run_health_gate(process_alive=lambda: False)
        assert result.passed is False
        assert result.failed_step == STEP_PROCESS_ALIVE

    async def test_health_gate_crash_pattern_fails_boot_log_step(self) -> None:
        result = await run_health_gate(
            process_alive=lambda: True,
            boot_log=lambda: "Encountered an unexpected exception",
        )
        assert result.passed is False
        assert result.failed_step == STEP_BOOT_LOG
        assert "unexpected exception" in (result.reason or "")

    async def test_health_gate_readiness_failure(self) -> None:
        result = await run_health_gate(
            process_alive=lambda: True,
            boot_log=None,
            ready=lambda: False,
        )
        assert result.passed is False
        assert result.failed_step == STEP_READINESS

    async def test_health_gate_stability_window_rechecks_process(self) -> None:
        calls = {"count": 0}

        def alive() -> bool:
            calls["count"] += 1
            return calls["count"] == 1

        async def fake_sleep(_delay: float) -> None:
            return None

        result = await run_health_gate(
            process_alive=alive,
            stability_window=0.01,
            sleep=fake_sleep,
        )
        assert result.passed is False
        assert result.failed_step == STEP_STABILITY

    async def test_health_gate_readiness_timeout_uses_configured_bound(self) -> None:
        release = threading.Event()

        def slow_ready() -> bool:
            release.wait(1.0)
            return True

        try:
            result = await HealthGateEvaluator(
                process_alive=lambda: True,
                ready=slow_ready,
                timeout=0.01,
            ).evaluate()
        finally:
            release.set()

        assert result.passed is False
        assert result.failed_step == STEP_READINESS
        assert "within" in (result.reason or "")

    def test_health_gate_rejects_negative_window(self) -> None:
        with pytest.raises(ValidationError):
            HealthGateEvaluator(process_alive=lambda: True, stability_window=-1)

    @pytest.mark.parametrize(
        ("raw", "policy", "delta"),
        [
            ("until_health_gate", "until_health_gate", None),
            ("until_confirm", "until_confirm", None),
            (24, "24h", timedelta(hours=24)),
            ("1h", "1h", timedelta(hours=1)),
            ("168h", "168h", timedelta(hours=168)),
            ("72", "72h", timedelta(hours=72)),
        ],
    )
    def test_parse_retention_policy_accepts(
        self, raw: str | int, policy: str, delta: timedelta | None
    ) -> None:
        assert parse_retention_policy(raw) == (policy, delta)

    @pytest.mark.parametrize(
        "raw",
        [0, 169, -1, True, 3.0, "0", "0h", "-1h", "169h", "1.5h", "weekly"],
    )
    def test_parse_retention_policy_rejects(self, raw: object) -> None:
        with pytest.raises(ValidationError):
            parse_retention_policy(raw)  # type: ignore[arg-type]

    def test_fencing_guard_rejects_lost_token(self) -> None:
        guard = FencingGuard(
            SERVER_ID,
            cast(RepoLeaseToken, SimpleNamespace(fencing_token=3, is_lost=True)),
            None,
        )
        with pytest.raises(FencingTokenMismatchError):
            guard.check()

    def test_live_refresh_request_generates_export_id(self, tmp_path: Path) -> None:
        request = LiveRefreshRequest(
            server_id=SERVER_ID,
            live_dir=tmp_path / SERVER_ID,
            staging_dir=tmp_path / STAGING_NAME,
            export_bytes=0,
        )
        assert re.fullmatch(r"[0-9a-f]{32}", request.export_id)


# ----------------------------------------------------------------------
# 4. Journaled directory swap (cross-platform 2-step + POSIX-only RENAME_EXCHANGE)
# ----------------------------------------------------------------------


class TestDirectorySwap:
    @staticmethod
    def _journal(tmp_path: Path, name: str = "swap.json") -> DirectorySwapJournal:
        return DirectorySwapJournal(tmp_path.resolve() / "journal" / name)

    @staticmethod
    def _latest_phase(journal: DirectorySwapJournal) -> str:
        record = journal.read()
        assert record is not None
        return record.phase

    @staticmethod
    def _record(
        live: Path,
        staging: Path,
        phase: str,
        **overrides: object,
    ) -> SwapJournalRecord:
        values: dict[str, object] = {
            "journal_id": "journal-1",
            "server_id": SERVER_ID,
            "phase": phase,
            "live_path": str(live),
            "staging_path": str(staging),
            "previous_path": str(live.with_name(live.name + ".prev")),
        }
        values.update(overrides)
        return SwapJournalRecord(**values)  # type: ignore[arg-type]

    def test_fallback_swap_moves_staging_into_live_and_keeps_previous(self, tmp_path: Path) -> None:
        base = tmp_path.resolve()
        live = base / "live"
        staging = base / "staging"
        _write(live, "old.txt", "old")
        _write(staging, "new.txt", "new")
        journal = _RecordingSwapJournal(base / "journal" / "swap.json")

        result = swap_directories(
            live,
            staging,
            journal,
            server_id=SERVER_ID,
            exchange_supported=False,
        )

        assert result.used_exchange is False
        assert result.live_path == live
        assert result.previous_tree_path == base / "live.prev"
        assert (live / "new.txt").read_text(encoding="utf-8") == "new"
        assert not (live / "old.txt").exists()
        assert (base / "live.prev" / "old.txt").read_text(encoding="utf-8") == "old"
        assert not staging.exists()
        assert journal.phases == [
            PHASE_PREPARED,
            PHASE_SWAPPING_OUT_LIVE,
            PHASE_SWAPPING_IN_STAGING,
            PHASE_SWAP_COMPLETED,
        ]
        latest = journal.read()
        assert latest is not None
        assert latest.phase == PHASE_SWAP_COMPLETED
        assert latest.used_exchange is False

    def test_forced_exchange_on_unsupported_filesystem_fails_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        base = tmp_path.resolve()
        live = base / "live"
        staging = base / "staging"
        _write(live, "old.txt", "old")
        _write(staging, "new.txt", "new")
        journal = self._journal(base)
        monkeypatch.setattr(
            "app.modules.versioning.infrastructure.directory_swap.rename_exchange",
            lambda *_args: False,
        )

        with pytest.raises(ValidationError, match="RENAME_EXCHANGE"):
            swap_directories(
                live,
                staging,
                journal,
                server_id=SERVER_ID,
                exchange_supported=True,
            )

        assert (live / "old.txt").read_text(encoding="utf-8") == "old"
        assert (staging / "new.txt").read_text(encoding="utf-8") == "new"
        assert self._latest_phase(journal) == PHASE_SWAP_ROLLED_BACK

    def test_failed_swap_in_restores_live_and_marks_rolled_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        base = tmp_path.resolve()
        live = base / "live"
        staging = base / "staging"
        _write(live, "old.txt", "old")
        _write(staging, "new.txt", "new")
        journal = self._journal(base)
        real_rename = os.rename
        calls = {"count": 0}

        def flaky_rename(source: str, destination: str) -> None:
            calls["count"] += 1
            if calls["count"] == 2:
                raise OSError(errno.EIO, "injected rename failure")
            real_rename(source, destination)

        monkeypatch.setattr(os, "rename", flaky_rename)

        with pytest.raises(OSError, match="injected"):
            swap_directories(
                live,
                staging,
                journal,
                server_id=SERVER_ID,
                exchange_supported=False,
            )

        assert (live / "old.txt").read_text(encoding="utf-8") == "old"
        assert not (base / "live.prev").exists()
        assert self._latest_phase(journal) == PHASE_SWAP_ROLLED_BACK

    def test_recover_swapping_out_live_restores_previous_tree(self, tmp_path: Path) -> None:
        base = tmp_path.resolve()
        live = base / "live"
        previous = base / "live.prev"
        staging = base / "staging"
        _write(previous, "old.txt", "old")
        staging.mkdir()
        journal = self._journal(base)
        journal.write(self._record(live, staging, PHASE_SWAPPING_OUT_LIVE))

        result = recover_interrupted_swap(journal)

        assert result.status == "rolled_back"
        assert (live / "old.txt").read_text(encoding="utf-8") == "old"
        assert not previous.exists()
        assert self._latest_phase(journal) == PHASE_SWAP_ROLLED_BACK

    def test_recover_swapping_in_staging_restores_when_live_is_missing(
        self, tmp_path: Path
    ) -> None:
        base = tmp_path.resolve()
        live = base / "live"
        previous = base / "live.prev"
        staging = base / "staging"
        _write(previous, "old.txt", "old")
        _write(staging, "new.txt", "new")
        journal = self._journal(base)
        journal.write(self._record(live, staging, PHASE_SWAPPING_IN_STAGING))

        result = recover_interrupted_swap(journal)

        assert result.status == "rolled_back"
        assert (live / "old.txt").read_text(encoding="utf-8") == "old"
        assert (staging / "new.txt").read_text(encoding="utf-8") == "new"
        assert self._latest_phase(journal) == PHASE_SWAP_ROLLED_BACK

    def test_recover_swapping_in_staging_marks_completed_when_live_exists(
        self, tmp_path: Path
    ) -> None:
        base = tmp_path.resolve()
        live = base / "live"
        previous = base / "live.prev"
        staging = base / "staging"
        _write(live, "new.txt", "new")
        _write(previous, "old.txt", "old")
        journal = self._journal(base)
        journal.write(self._record(live, staging, PHASE_SWAPPING_IN_STAGING))

        result = recover_interrupted_swap(journal)

        assert result.status == "completed"
        assert (live / "new.txt").read_text(encoding="utf-8") == "new"
        assert (previous / "old.txt").read_text(encoding="utf-8") == "old"
        assert self._latest_phase(journal) == PHASE_SWAP_COMPLETED

    def test_recover_failed_rollback_write_classifies_as_rolled_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """B-1: live restored + staging still present + no .prev is a rollback."""
        base = tmp_path.resolve()
        live = base / "live"
        previous = base / "live.prev"
        staging = base / "staging"
        _write(live, "old.txt", "old")
        _write(staging, "new.txt", "new")
        journal = self._journal(base)

        real_write = journal.write
        real_rename = os.rename

        def flaky_write(record: SwapJournalRecord) -> None:
            if record.phase == PHASE_SWAP_ROLLED_BACK:
                raise OSError(errno.EIO, "injected SWAP_ROLLED_BACK journal write failure")
            real_write(record)

        def flaky_rename(src: object, dst: object) -> None:
            if Path(str(src)) == staging and Path(str(dst)) == live:
                raise OSError(errno.EIO, "injected staging -> live rename failure")
            real_rename(src, dst)

        monkeypatch.setattr(journal, "write", flaky_write)
        monkeypatch.setattr(os, "rename", flaky_rename)

        with pytest.raises(OSError, match="staging -> live"):
            swap_directories(
                live,
                staging,
                journal,
                server_id=SERVER_ID,
                exchange_supported=False,
            )

        assert self._latest_phase(journal) == PHASE_SWAPPING_IN_STAGING
        assert (live / "old.txt").read_text(encoding="utf-8") == "old"
        assert (staging / "new.txt").read_text(encoding="utf-8") == "new"
        assert not previous.exists()

        monkeypatch.setattr(journal, "write", real_write)
        monkeypatch.setattr(os, "rename", real_rename)

        result = recover_interrupted_swap(journal)

        assert result.status == "rolled_back"
        assert self._latest_phase(journal) == PHASE_SWAP_ROLLED_BACK
        assert result.record is not None
        assert result.record.phase == PHASE_SWAP_ROLLED_BACK

    def test_recover_prepared_swap_leaves_live_untouched(self, tmp_path: Path) -> None:
        base = tmp_path.resolve()
        live = base / "live"
        staging = base / "staging"
        _write(live, "old.txt", "old")
        _write(staging, "new.txt", "new")
        journal = self._journal(base)
        journal.write(self._record(live, staging, PHASE_PREPARED))

        result = recover_interrupted_swap(journal)

        assert result.status == "unchanged"
        assert (live / "old.txt").read_text(encoding="utf-8") == "old"
        assert self._latest_phase(journal) == PHASE_PREPARED

    def test_missing_journal_returns_none(self, tmp_path: Path) -> None:
        result = recover_interrupted_swap(self._journal(tmp_path))
        assert result.status == "none"
        assert result.record is None

    def test_invalid_journal_is_rejected(self, tmp_path: Path) -> None:
        journal = self._journal(tmp_path)
        journal.path.parent.mkdir(parents=True, exist_ok=True)
        journal.path.write_text("{not json", encoding="utf-8")
        with pytest.raises(ValidationError, match="not valid JSON"):
            journal.read()

    def test_previous_path_must_not_exist(self, tmp_path: Path) -> None:
        base = tmp_path.resolve()
        live = base / "live"
        staging = base / "staging"
        _write(live, "old.txt", "old")
        _write(staging, "new.txt", "new")
        _write(base / "live.prev", "stale.txt", "stale")
        with pytest.raises(ConflictError, match="previous path"):
            swap_directories(
                live,
                staging,
                self._journal(base),
                server_id=SERVER_ID,
                exchange_supported=False,
            )

    def test_nested_live_and_staging_are_rejected(self, tmp_path: Path) -> None:
        base = tmp_path.resolve()
        live = base / "live"
        staging = live / "staging"
        _write(live, "old.txt", "old")
        _write(staging, "new.txt", "new")
        with pytest.raises(ValidationError, match="contain each other"):
            swap_directories(
                live,
                staging,
                self._journal(base),
                server_id=SERVER_ID,
                exchange_supported=False,
            )

    def test_journal_is_valid_json_and_fsynced(self, tmp_path: Path) -> None:
        base = tmp_path.resolve()
        journal = self._journal(base)
        journal.write(
            SwapJournalRecord(
                journal_id="journal-2",
                server_id=SERVER_ID,
                phase=PHASE_PREPARED,
                live_path=str(base / "live"),
                staging_path=str(base / "staging"),
                previous_path=str(base / "live.prev"),
                previous_main_sha=PREV_SHA,
                target_main_sha=TARGET_SHA,
            )
        )
        payload = json.loads(journal.path.read_text(encoding="utf-8"))
        assert payload["journal_id"] == "journal-2"
        assert payload["phase"] == PHASE_PREPARED
        assert payload["previous_main_sha"] == PREV_SHA
        if os.name == "posix":
            assert journal.path.stat().st_mode & 0o777 == 0o600


@_POSIX_ONLY
class TestDirectorySwapPosix:
    @staticmethod
    def _journal(tmp_path: Path, name: str = "swap.json") -> DirectorySwapJournal:
        return DirectorySwapJournal(tmp_path / "journal" / name)

    @staticmethod
    def _latest_phase(journal: DirectorySwapJournal) -> str:
        record = journal.read()
        assert record is not None
        return record.phase

    def test_exchange_swap_when_supported(self, tmp_path: Path) -> None:
        live = tmp_path / "live"
        staging = tmp_path / "staging"
        _write(live, "old.txt", "old")
        _write(staging, "new.txt", "new")
        journal = self._journal(tmp_path)

        try:
            result = swap_directories(
                live,
                staging,
                journal,
                server_id=SERVER_ID,
                exchange_supported=True,
            )
        except ValidationError as exc:
            if exc.details.get("field") == "exchange_supported":
                pytest.skip("filesystem does not support RENAME_EXCHANGE")
            raise

        assert result.used_exchange is True
        assert (live / "new.txt").read_text(encoding="utf-8") == "new"
        assert (staging / "old.txt").read_text(encoding="utf-8") == "old"
        assert self._latest_phase(journal) == PHASE_SWAP_COMPLETED

    def test_rename_exchange_swaps_two_directories(self, tmp_path: Path) -> None:
        left = tmp_path / "left"
        right = tmp_path / "right"
        _write(left, "left.txt", "left")
        _write(right, "right.txt", "right")

        if not rename_exchange(left, right):
            pytest.skip("filesystem does not support RENAME_EXCHANGE")

        assert (left / "right.txt").read_text(encoding="utf-8") == "right"
        assert (right / "left.txt").read_text(encoding="utf-8") == "left"

    def test_symlinked_live_tree_is_rejected(self, tmp_path: Path) -> None:
        real = tmp_path / "real"
        _write(real, "old.txt", "old")
        live = tmp_path / "live"
        live.symlink_to(real)
        staging = tmp_path / "staging"
        _write(staging, "new.txt", "new")
        with pytest.raises(ValidationError, match="symlink"):
            swap_directories(
                live,
                staging,
                self._journal(tmp_path),
                server_id=SERVER_ID,
                exchange_supported=False,
            )


# ----------------------------------------------------------------------
# 5. Disk-full policy, mountpoint/same-device, worktree locks, ENOSPC
# ----------------------------------------------------------------------


@_POSIX_ONLY
class TestDiskFullAndPreflightPolicy:
    @staticmethod
    def _live_and_staging(tmp_path: Path) -> tuple[Path, Path]:
        live = tmp_path / "servers" / SERVER_ID
        _write(live, "server.properties", "motd=Live\n")
        return live, tmp_path / "servers" / STAGING_NAME

    def test_required_free_bytes_applies_headroom(self) -> None:
        assert required_free_bytes(0) == 0
        assert required_free_bytes(1000) == 1100
        assert required_free_bytes(1001) == 1102

    def test_preflight_rejects_below_headroom(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live, _staging = self._live_and_staging(tmp_path)
        monkeypatch.setattr(refresh_orchestrator_module, "_free_bytes", lambda _path: 1099)
        with pytest.raises(InsufficientStorageError) as exc:
            check_refresh_free_space(live, export_bytes=1000)
        assert exc.value.http_status == 507
        assert exc.value.details["required_bytes"] == 1100
        assert exc.value.details["free_bytes"] == 1099

        monkeypatch.setattr(refresh_orchestrator_module, "_free_bytes", lambda _path: 1100)
        assert check_refresh_free_space(live, export_bytes=1000) == 1100

    def test_preflight_counts_every_budget_item(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live, _staging = self._live_and_staging(tmp_path)
        monkeypatch.setattr(refresh_orchestrator_module, "_free_bytes", lambda _path: 1000)
        with pytest.raises(InsufficientStorageError) as exc:
            check_refresh_free_space(
                live,
                export_bytes=500,
                backup_bytes=200,
                class_c_snapshot_bytes=100,
                retained_prev_tree_bytes=100,
                rollback_headroom=100,
            )
        assert exc.value.details["required_bytes"] == 1100

    def test_negative_budget_is_rejected(self, tmp_path: Path) -> None:
        live, _staging = self._live_and_staging(tmp_path)
        with pytest.raises(ValidationError):
            check_refresh_free_space(live, export_bytes=-1)

    def test_mountpoint_live_dir_rejected_before_stop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live, staging = self._live_and_staging(tmp_path)
        monkeypatch.setattr(
            refresh_orchestrator_module.os.path,
            "ismount",
            lambda path: Path(path) == live,
        )
        with pytest.raises(ConflictError) as exc:
            check_swap_preconditions(live, staging)
        assert exc.value.http_status == 409
        assert "mountpoint" in str(exc.value)
        assert str(live) in str(exc.value)

    def test_cross_device_staging_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live, staging = self._live_and_staging(tmp_path)
        monkeypatch.setattr(
            refresh_orchestrator_module,
            "_st_dev",
            lambda path: 1 if Path(path) == live else 2,
        )
        with pytest.raises(ValidationError, match="share one filesystem"):
            check_swap_preconditions(live, staging)

    def test_staging_must_not_be_a_symlink(self, tmp_path: Path) -> None:
        live, staging = self._live_and_staging(tmp_path)
        real = tmp_path / "real-staging"
        real.mkdir()
        staging.symlink_to(real)
        with pytest.raises(ValidationError, match="plain directory"):
            check_swap_preconditions(live, staging)

    def test_gitdir_locked_marker_fails_closed(self, tmp_path: Path) -> None:
        live = tmp_path / "servers" / SERVER_ID
        worktree = live / ".onx" / "worktrees" / "feature"
        worktree.mkdir(parents=True)
        gitdir = tmp_path / "repo.git" / "worktrees" / "feature"
        gitdir.mkdir(parents=True)
        (worktree / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
        (gitdir / "locked").write_text("locked by operator\n", encoding="utf-8")

        with pytest.raises(ConflictError) as exc:
            check_worktree_locks(live)
        assert exc.value.http_status == 409
        assert "feature" in str(exc.value)

    def test_repo_git_worktree_lock_is_detected(self, tmp_path: Path) -> None:
        live = tmp_path / "servers" / SERVER_ID
        live.mkdir(parents=True)
        repo_git = tmp_path / "repos" / SERVER_ID / "repo.git"
        locked_dir = repo_git / "worktrees" / "review"
        locked_dir.mkdir(parents=True)
        (locked_dir / "locked").write_text("locked\n", encoding="utf-8")

        with pytest.raises(ConflictError):
            check_worktree_locks(live, repo_git_dir=repo_git)

    def test_preflight_fails_on_lock_before_space(
        self,
        disk_env: tuple[HostStateLayout, Path, CleanExportRequest],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        layout, root, _request = disk_env
        worktree = root / ".onx" / "worktrees" / "feature"
        worktree.mkdir(parents=True, exist_ok=True)
        (worktree / "locked").write_text("locked\n", encoding="utf-8")
        monkeypatch.setattr(refresh_orchestrator_module, "_free_bytes", lambda _path: 0)
        orchestrator = RefreshOrchestrator(layout)

        with pytest.raises(ConflictError):
            orchestrator.preflight(
                SERVER_ID,
                live_dir=root,
                staging_dir=root.with_name(root.name + ".staging"),
                export_bytes=10,
            )

    def test_staging_guard_removes_partial_tree_and_keeps_live(self, tmp_path: Path) -> None:
        live = tmp_path / "servers" / SERVER_ID
        _write(live, "keep.txt", "live\n")
        staging = tmp_path / "servers" / STAGING_NAME
        staging.mkdir(parents=True)
        (staging / "partial.bin").write_bytes(b"partial")

        with (
            pytest.raises(InsufficientStorageError) as exc,
            staging_enospc_guard(staging, live_dir=live),
        ):
            raise OSError(errno.ENOSPC, "No space left on device")

        assert exc.value.http_status == 507
        assert not staging.exists()
        assert (live / "keep.txt").read_text(encoding="utf-8") == "live\n"

    def test_carry_enospc_restores_live_entries(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live = tmp_path / "servers" / SERVER_ID
        staging = tmp_path / "servers" / STAGING_NAME
        _write(live, "server.properties", "live\n")
        _write(staging, "server.properties", "staged\n")
        for name in ("world", "logs", ".onx-manager"):
            _write(live, f"{name}/data.txt", name)

        real_rename = os.rename
        calls = {"count": 0}

        def flaky_rename(source: str, target: str) -> None:
            calls["count"] += 1
            if calls["count"] == 2:
                raise OSError(errno.ENOSPC, "No space left on device")
            real_rename(source, target)

        monkeypatch.setattr(refresh_orchestrator_module.os, "rename", flaky_rename)
        with pytest.raises(InsufficientStorageError):
            carry_complement_entries(live, staging)

        for name in ("world", "logs", ".onx-manager"):
            assert (live / name / "data.txt").is_file()
            assert not (staging / name).exists()
        assert (staging / "server.properties").read_text(encoding="utf-8") == "staged\n"

    def test_posix_export_no_longer_raises_cow_unavailable(
        self, disk_env: tuple[HostStateLayout, Path, CleanExportRequest]
    ) -> None:
        layout, _root, request = disk_env
        result = CleanExportService(layout).export(request)

        assert result.root == Path(request.destination)
        assert (result.root / EXPORT_MARKER_NAME).is_file()
        assert (result.root / "server.properties").is_file()

    def test_windows_export_is_simple_only(
        self,
        disk_env: tuple[HostStateLayout, Path, CleanExportRequest],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        layout, _root, request = disk_env
        service = CleanExportService(layout)
        monkeypatch.setattr(clean_export_module.os, "name", "nt")

        with pytest.raises(ServerModeVersioningDisabledError) as exc:
            service.export(request)

        assert exc.value.http_status == 409
        assert not Path(request.destination).exists()

    def test_enospc_during_export_cleans_destination_and_keeps_live(
        self,
        disk_env: tuple[HostStateLayout, Path, CleanExportRequest],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        layout, root, request = disk_env
        live_properties = (root / "server.properties").read_text(encoding="utf-8")

        def fail_injection(
            _self: CleanExportService,
            _destination: Path,
            _request: CleanExportRequest,
        ) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(CleanExportService, "_inject_class_d", fail_injection)
        with pytest.raises(InsufficientStorageError) as exc:
            CleanExportService(layout).export(request)

        assert exc.value.http_status == 507
        assert exc.value.details["path"] == str(request.destination)
        assert not Path(request.destination).exists()
        assert (root / "server.properties").read_text(encoding="utf-8") == live_properties


# ----------------------------------------------------------------------
# 6. Complement carry, stage-and-swap, worktrees, and thread shielding
# ----------------------------------------------------------------------


@_POSIX_ONLY
class TestStageCarryAndSwap:
    @staticmethod
    async def _create_journal(
        env: RefreshTestEnv,
        *,
        fencing_token: int = 1,
        export_id: str = "exp-1",
    ) -> RefreshJournalRecord:
        return await env.repository.create(
            server_id=SERVER_ID,
            fencing_token=fencing_token,
            live_path=env.servers_root / SERVER_ID,
            staging_path=env.servers_root / STAGING_NAME,
            export_id=export_id,
        )

    @staticmethod
    async def _retained_journal(
        env: RefreshTestEnv,
        *,
        policy: str = "until_health_gate",
        phase: str = "COMPLETED",
    ) -> RefreshJournalRecord:
        token = 3
        live = env.servers_root / SERVER_ID
        record = await env.repository.create(
            server_id=SERVER_ID,
            fencing_token=token,
            live_path=live,
            staging_path=env.servers_root / STAGING_NAME,
            previous_path=previous_tree_path(live),
            retention_policy=policy,
        )
        return await env.repository.transition(
            record.journal_id,
            fencing_token=token,
            phase=phase,
            previous_tree_retained=True,
        )

    @staticmethod
    def _init_git_worktree(live: Path, env: RefreshTestEnv) -> None:
        _write(live, "server.properties", "motd=live\n")
        lockfile = _sample_lockfile()
        GitRepositoryService(env.layout).initialize(SERVER_ID, live, lockfile)
        GitBranchService(env.layout).create_branch(SERVER_ID, live, "feature")

    def test_complement_carry_moves_only_unowned_entries(self, tmp_path: Path) -> None:
        live = tmp_path / "servers" / SERVER_ID
        staging = tmp_path / "servers" / STAGING_NAME
        _populate_live_full(live)
        _stage_export_files(staging)

        assert discover_complement_entries(live, staging) == list(EXPECTED_CARRIED)
        assert carry_complement_entries(live, staging) == list(EXPECTED_CARRIED)

        assert (staging / "server.properties").read_text(encoding="utf-8") == "motd=staged\n"
        assert (staging / "config" / "app.yml").read_text(encoding="utf-8") == "staged: true\n"
        assert (staging / "config" / "custom.yml").read_text(encoding="utf-8") == "custom: true\n"
        assert (staging / "plugins" / "Essentials" / "warps" / "home.yml").is_file()
        assert (staging / "world" / "level.dat").read_text(encoding="utf-8") == "live-world"
        assert (staging / ".onx" / "worktrees" / "feature" / "notes.txt").is_file()
        assert (staging / ".onx-manager" / "server.json").is_file()
        assert not (live / "world").exists()
        assert not (live / ".onx").exists()
        assert (live / "server.properties").is_file()

    async def test_carry_and_swap_journals_phases_and_retains_previous(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        _populate_live_full(live)
        _stage_export_files(staging)
        journal = await self._create_journal(env, fencing_token=7)

        result = await _orchestrator(env).carry_and_swap(journal, exchange_supported=False)

        assert result.journal.phase == "CARRIED"
        assert result.journal.carried_entries == EXPECTED_CARRIED
        assert result.journal.previous_tree_retained is True
        assert result.journal.previous_tree_expires_at is None
        assert result.swap.used_exchange is False
        assert result.swap.previous_tree_path == previous_tree_path(live)

        previous = previous_tree_path(live)
        assert previous.is_dir()
        assert (previous / "server.properties").read_text(encoding="utf-8") == "motd=live\n"
        assert not (previous / "world").exists()

        assert (live / "server.properties").read_text(encoding="utf-8") == "motd=staged\n"
        assert (live / "world" / "level.dat").read_text(encoding="utf-8") == "live-world"
        assert (live / ".onx" / "worktrees" / "feature" / "notes.txt").is_file()
        assert (live / EXPORT_MARKER_NAME).is_file()

        swap_journal = DirectorySwapJournal(env.layout.journal / SERVER_ID / "swap.json")
        swap_record = swap_journal.read()
        assert swap_record is not None
        assert swap_record.phase == PHASE_SWAP_COMPLETED
        assert swap_record.keep_previous is True

    async def test_hour_policy_records_previous_tree_expiry(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        _populate_live_full(live)
        _stage_export_files(staging)
        journal = await self._create_journal(env)
        moment = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)

        result = await _orchestrator(env).carry_and_swap(
            journal,
            retention_policy="2h",
            exchange_supported=False,
            now=moment,
        )

        assert result.journal.retention_policy == "2h"
        assert result.journal.previous_tree_expires_at == moment + timedelta(hours=2)

    @_REQUIRES_GIT
    async def test_git_worktree_and_uncommitted_edits_survive_swap(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        self._init_git_worktree(live, env)
        worktree = live / ".onx" / "worktrees" / "feature"
        (worktree / "notes.txt").write_text("uncommitted\n", encoding="utf-8")
        _stage_export_files(staging)
        journal = await self._create_journal(env)

        result = await _orchestrator(env).carry_and_swap(journal, exchange_supported=False)

        assert ".onx" in result.carried_entries
        runner = GitBranchService(env.layout).open_runner(SERVER_ID, live)
        listing = runner.run("worktree", "list", "--porcelain").stdout
        assert str(worktree) in listing
        assert "feature" in listing
        assert (worktree / "notes.txt").read_text(encoding="utf-8") == "uncommitted\n"

    @_REQUIRES_GIT
    async def test_locked_worktree_blocks_preflight_before_stop(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        self._init_git_worktree(live, env)
        gitdir = env.layout.repo_dir(SERVER_ID) / "repo.git" / "worktrees" / "feature"
        (gitdir / "locked").write_text("locked\n", encoding="utf-8")

        with pytest.raises(ConflictError) as exc:
            _orchestrator(env).preflight(
                SERVER_ID,
                live_dir=live,
                staging_dir=staging,
                export_bytes=1024,
            )

        assert exc.value.http_status == 409
        assert "feature" in str(exc.value)
        assert not previous_tree_path(live).exists()
        assert (live / ".onx" / "worktrees" / "feature").is_dir()

    async def test_unconfirmed_until_confirm_prior_tree_blocks_refresh(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        previous = previous_tree_path(env.servers_root / SERVER_ID)
        _write(previous, "server.properties", "old\n")
        record = await self._retained_journal(env, policy="until_confirm")

        with pytest.raises(ConflictError) as exc:
            await _orchestrator(env).prepare_prior_previous_tree(SERVER_ID)

        assert exc.value.http_status == 409
        assert "awaiting confirmation" in str(exc.value)
        assert record.journal_id not in str(exc.value)
        assert str(previous) not in str(exc.value)
        assert "until_confirm" not in str(exc.value)
        assert previous.is_dir()
        stored = await env.repository.get(record.journal_id)
        assert stored is not None
        assert stored.previous_tree_retained is True

    async def test_non_until_confirm_prior_tree_is_cleaned(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        previous = previous_tree_path(env.servers_root / SERVER_ID)
        _write(previous, "server.properties", "old\n")
        record = await self._retained_journal(env, policy="until_health_gate")

        removed = await _orchestrator(env).prepare_prior_previous_tree(SERVER_ID)

        assert removed == (str(previous),)
        assert not previous.exists()
        stored = await env.repository.get(record.journal_id)
        assert stored is not None
        assert stored.previous_tree_retained is False

    async def test_confirmed_until_confirm_prior_tree_is_cleaned(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        previous = previous_tree_path(env.servers_root / SERVER_ID)
        _write(previous, "server.properties", "old\n")
        await self._retained_journal(env, policy="until_confirm", phase="UPGRADE_CONFIRMED")

        removed = await _orchestrator(env).prepare_prior_previous_tree(SERVER_ID)

        assert removed == (str(previous),)
        assert not previous.exists()

    async def test_thread_shielded_swap_joins_worker_on_cancellation(
        self, refresh_env: RefreshTestEnv, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        _write(live, "server.properties", "live\n")
        _stage_export_files(staging)
        journal = await self._create_journal(env)

        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        thread_box: dict[str, threading.Thread] = {}

        def fake_swap(
            _live: Path,
            _staging: Path,
            _journal_path: DirectorySwapJournal,
            **_kwargs: object,
        ) -> SimpleNamespace:
            thread_box["thread"] = threading.current_thread()
            started.set()
            release.wait(5)
            finished.set()
            return SimpleNamespace(used_exchange=False)

        monkeypatch.setattr(refresh_orchestrator_module, "swap_directories", fake_swap)
        task = asyncio.create_task(
            _orchestrator(env).carry_and_swap(journal, exchange_supported=False)
        )
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        release.set()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)

        assert finished.is_set()
        assert thread_box["thread"] is not threading.current_thread()
        stored = await env.repository.get(journal.journal_id)
        assert stored is not None
        assert stored.phase == "CARRYING"


# ----------------------------------------------------------------------
# 7. Crash recovery reconciler, refresh journal CAS, and guards
# ----------------------------------------------------------------------


@_POSIX_ONLY
class TestCrashRecoveryAndJournal:
    @staticmethod
    def _swap_record(
        env: RefreshTestEnv,
        server_id: str,
        phase: str,
        *,
        export_id: str = "",
        keep_previous: bool = False,
    ) -> SwapJournalRecord:
        live = env.servers_root / server_id
        staging = env.servers_root / f"{server_id}.staging"
        return SwapJournalRecord(
            journal_id=f"swap-{server_id}",
            server_id=server_id,
            phase=phase,
            live_path=str(live),
            staging_path=str(staging),
            previous_path=str(live.with_name(live.name + ".prev")),
            export_id=export_id,
            keep_previous=keep_previous,
        )

    @staticmethod
    def _write_swap_journal(env: RefreshTestEnv, record: SwapJournalRecord) -> DirectorySwapJournal:
        journal = DirectorySwapJournal(env.layout.journal / record.server_id / "swap.json")
        journal.write(record)
        return journal

    def test_exchange_crash_before_journal_completion_preserves_old_live_tree(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        _write(live, "old.txt", "old")
        _write(staging, "new.txt", "new")
        _write_marker(staging, "export-1", file_count=1)

        if not rename_exchange(live, staging):
            pytest.skip("filesystem does not support RENAME_EXCHANGE")

        record = self._swap_record(
            env, SERVER_ID, PHASE_PREPARED, export_id="export-1", keep_previous=True
        )
        journal = self._write_swap_journal(env, record)
        assert classify_swap_state(record).state == "already_swapped"

        created = env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=7,
            phase="SWAPPING",
            live_path=live,
            staging_path=staging,
            previous_path=live.with_name(live.name + ".prev"),
            export_id="export-1",
        )

        summary = _reconciler(env).reconcile_sync()

        recovered = journal.read()
        assert recovered is not None
        assert recovered.phase == PHASE_SWAP_COMPLETED
        assert recovered.used_exchange is True
        assert (live / "new.txt").read_text(encoding="utf-8") == "new"
        assert (staging / "old.txt").read_text(encoding="utf-8") == "old"

        stored = env.repository.get_sync(created.journal_id)
        assert stored is not None
        assert stored.phase == "SWAP_COMPLETED"
        assert stored.terminal is False
        assert stored.used_exchange is True
        assert stored.export_id == "export-1"
        assert (staging / "old.txt").exists()
        assert SERVER_ID in summary.recovered_swaps
        assert created.journal_id in summary.transitioned_journals
        assert not summary.errors

    @pytest.mark.parametrize(
        "phase",
        [PHASE_SWAPPING_OUT_LIVE, PHASE_SWAPPING_IN_STAGING],
    )
    def test_interrupted_two_step_swap_restores_live_in_disk_and_db(
        self, refresh_env: RefreshTestEnv, phase: str
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        previous = env.servers_root / f"{SERVER_ID}.prev"
        staging = env.servers_root / STAGING_NAME
        _write(previous, "old.txt", "old")
        _write(staging, "new.txt", "new")
        journal = self._write_swap_journal(env, self._swap_record(env, SERVER_ID, phase))

        created = env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=3,
            phase="SWAPPING",
            live_path=live,
            staging_path=staging,
            previous_path=previous,
        )

        summary = _reconciler(env).reconcile_sync()

        assert (live / "old.txt").read_text(encoding="utf-8") == "old"
        assert not previous.exists()
        recovered = journal.read()
        assert recovered is not None
        assert recovered.phase == PHASE_SWAP_ROLLED_BACK
        stored = env.repository.get_sync(created.journal_id)
        assert stored is not None
        assert stored.phase == "SWAP_ROLLED_BACK"
        assert SERVER_ID in summary.recovered_swaps
        assert created.journal_id in summary.transitioned_journals
        assert not summary.errors

    def test_startup_removes_partial_staging_and_prunes_only_expired_previous(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        now = datetime.now(UTC)
        expired_server = "srv-expired"
        kept_server = "srv-kept"

        partial = env.servers_root / f"{expired_server}.staging"
        _write(partial, "partial.txt", "partial")
        expired_previous = env.servers_root / f"{expired_server}.prev"
        _write(expired_previous, "old.txt", "old")
        kept_previous = env.servers_root / f"{kept_server}.prev"
        _write(kept_previous, "keep.txt", "keep")
        _write(env.servers_root / expired_server, "server.properties", "motd=expired\n")
        _write(env.servers_root / kept_server, "server.properties", "motd=kept\n")

        expired = env.repository.create_sync(
            server_id=expired_server,
            fencing_token=1,
            live_path=env.servers_root / expired_server,
            staging_path=partial,
            previous_path=expired_previous,
        )
        expired = env.repository.transition_sync(
            expired.journal_id,
            fencing_token=1,
            phase="COMPLETED",
            previous_tree_retained=True,
            previous_tree_expires_at=now - timedelta(hours=1),
        )
        kept = env.repository.create_sync(
            server_id=kept_server,
            fencing_token=1,
            live_path=env.servers_root / kept_server,
            staging_path=env.servers_root / f"{kept_server}.staging",
            previous_path=kept_previous,
        )
        kept = env.repository.transition_sync(
            kept.journal_id,
            fencing_token=1,
            phase="COMPLETED",
            previous_tree_retained=True,
            previous_tree_expires_at=now + timedelta(hours=1),
        )

        summary = _reconciler(env).reconcile_sync()

        assert not partial.exists()
        assert not expired_previous.exists()
        assert (kept_previous / "keep.txt").read_text(encoding="utf-8") == "keep"
        assert str(partial) in summary.removed_staging
        assert str(expired_previous) in summary.pruned_previous_trees
        assert not summary.errors

        expired_after = env.repository.get_sync(expired.journal_id)
        assert expired_after is not None
        assert expired_after.previous_tree_retained is False
        assert expired_after.previous_tree_expires_at is None
        kept_after = env.repository.get_sync(kept.journal_id)
        assert kept_after is not None
        assert kept_after.previous_tree_retained is True
        assert kept_after.previous_tree_expires_at is not None

    def test_scan_filesystem_ignores_internal_swap_directories(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        servers_root = tmp_path / "servers"
        for name in (
            "alpha",
            "alpha.staging",
            "alpha.prev",
            "alpha.rollback",
            "alpha.rollback-prev",
            ".onx-work",
        ):
            (servers_root / name).mkdir(parents=True)
        (servers_root / "readme.txt").write_text("not a server", encoding="utf-8")
        monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(servers_root))

        service = FilesystemReconciliationService(cast(Any, object()))
        entries = service._scan_filesystem()
        assert [entry.name for entry in entries] == ["alpha"]

    def test_transition_rejects_stale_fencing_token_and_mirrors_json(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        created = env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=5,
            phase="QUIESCED",
            live_path=live,
            staging_path=staging,
        )

        with pytest.raises(FencingTokenMismatchError) as stale:
            env.repository.transition_sync(created.journal_id, fencing_token=6, phase="STAGING")
        assert stale.value.http_status == 409
        assert stale.value.code == "FENCING_TOKEN_MISMATCH"
        assert stale.value.details["expected_token"] == 6
        assert stale.value.details["actual_token"] == 5

        unchanged = env.repository.get_sync(created.journal_id)
        assert unchanged is not None
        assert unchanged.phase == "QUIESCED"

        completed = env.repository.transition_sync(
            created.journal_id, fencing_token=5, phase="COMPLETED"
        )
        assert completed.terminal is True

        mirror = json.loads(
            (env.layout.journal / SERVER_ID / JOURNAL_FILENAME).read_text(encoding="utf-8")
        )
        assert mirror["phase"] == "COMPLETED"
        assert mirror["terminal"] is True
        assert mirror["fencing_token"] == 5

        with pytest.raises(FencingTokenMismatchError):
            env.repository.transition_sync(
                created.journal_id, fencing_token=5, phase="FAILED_CLEAN"
            )

    def test_retained_exchange_staging_survives_sweep_until_expiry(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        now = datetime.now(UTC)
        kept_server = "srv-retained"
        expired_server = "srv-retained-expired"

        for server_id, expires_at in (
            (kept_server, now + timedelta(hours=1)),
            (expired_server, now - timedelta(hours=1)),
        ):
            live = env.servers_root / server_id
            staging = env.servers_root / f"{server_id}.staging"
            _write(live, "new.txt", "new")
            _write_marker(live, f"export-{server_id}", file_count=1)
            _write(staging, "old.txt", "old")
            record = env.repository.create_sync(
                server_id=server_id,
                fencing_token=4,
                phase="SWAPPING",
                live_path=live,
                staging_path=staging,
                previous_path=live.with_name(live.name + ".prev"),
                export_id=f"export-{server_id}",
            )
            env.repository.transition_sync(
                record.journal_id,
                fencing_token=4,
                phase="COMPLETED",
                used_exchange=True,
                previous_tree_retained=True,
                previous_tree_expires_at=expires_at,
            )

        summary = _reconciler(env).reconcile_sync()

        kept_staging = env.servers_root / f"{kept_server}.staging"
        expired_staging = env.servers_root / f"{expired_server}.staging"
        assert (kept_staging / "old.txt").read_text(encoding="utf-8") == "old"
        assert not expired_staging.exists()
        assert str(kept_staging) not in summary.removed_staging
        assert str(expired_staging) in summary.pruned_previous_trees
        assert not summary.errors

    def test_create_rejects_second_active_journal_for_server(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=1,
            phase="QUIESCED",
            live_path=live,
            staging_path=staging,
        )

        with pytest.raises(ConflictError, match="active refresh journal"):
            env.repository.create_sync(
                server_id=SERVER_ID,
                fencing_token=2,
                phase="QUIESCED",
                live_path=live,
                staging_path=staging,
            )

    def test_path_safety_rejects_out_of_root_previous_tree_before_rmtree(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        outside = env.servers_root.parent / "outside-tree"
        _write(outside, "victim.txt", "keep me")
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        _write(live, "server.properties", "motd=live\n")

        created = env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=2,
            phase="QUIESCED",
            live_path=live,
            staging_path=staging,
            previous_path=outside,
        )
        created = env.repository.transition_sync(
            created.journal_id,
            fencing_token=2,
            phase="COMPLETED",
            previous_tree_retained=True,
            previous_tree_expires_at=datetime.now(UTC) - timedelta(minutes=1),
        )

        reconciler = _reconciler(env)
        with pytest.raises(ValidationError, match="servers_data_dir"):
            reconciler.validate_swap_path(SERVER_ID, outside, field="previous_path")

        summary = reconciler.reconcile_sync()

        assert (outside / "victim.txt").read_text(encoding="utf-8") == "keep me"
        assert summary.errors
        assert not summary.pruned_previous_trees
        stored = env.repository.get_sync(created.journal_id)
        assert stored is not None
        assert stored.previous_tree_retained is True

    def test_interrupted_carrying_with_completed_swap_advances_to_swap_completed(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        _write(live, "old.txt", "old")
        _write(staging, "new.txt", "new")
        _write_marker(staging, "export-carry", file_count=1)

        if not rename_exchange(live, staging):
            pytest.skip("filesystem does not support RENAME_EXCHANGE")

        record = self._swap_record(
            env, SERVER_ID, PHASE_PREPARED, export_id="export-carry", keep_previous=True
        )
        self._write_swap_journal(env, record)
        created = env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=5,
            phase="CARRYING",
            live_path=live,
            staging_path=staging,
            previous_path=live.with_name(live.name + ".prev"),
            export_id="export-carry",
        )

        summary = _reconciler(env).reconcile_sync()

        stored = env.repository.get_sync(created.journal_id)
        assert stored is not None
        assert stored.phase == "SWAP_COMPLETED"
        assert stored.terminal is False
        assert stored.used_exchange is True
        assert (live / "new.txt").read_text(encoding="utf-8") == "new"
        assert created.journal_id in summary.transitioned_journals
        assert not summary.errors

    def test_interrupted_carrying_without_swap_journal_fails_clean_and_unblocks(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        _write(live, "server.properties", "motd=live\n")
        created = env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=6,
            phase="CARRYING",
            live_path=live,
            staging_path=staging,
            previous_path=live.with_name(live.name + ".prev"),
        )

        summary = _reconciler(env).reconcile_sync()

        stored = env.repository.get_sync(created.journal_id)
        assert stored is not None
        assert stored.phase == "FAILED_CLEAN"
        assert stored.terminal is True
        assert "complement carry" in stored.error
        assert (live / "server.properties").read_text(encoding="utf-8") == "motd=live\n"
        assert created.journal_id in summary.transitioned_journals
        assert not summary.errors

        fresh = env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=7,
            phase="QUIESCED",
            live_path=live,
            staging_path=staging,
            previous_path=live.with_name(live.name + ".prev"),
        )
        assert fresh.phase == "QUIESCED"

    def test_carrying_crash_restores_journaled_entries_before_failed_clean(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        """B-2: a mid-CARRY crash never strands carried entries in .staging."""
        env = refresh_env
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        _write(live, "server.properties", "motd=live\n")
        _write(staging, "world/level.dat", "carried-world")
        _write(staging, ".onx/worktrees/feature/notes.txt", "uncommitted\n")
        created = env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=6,
            phase="QUIESCED",
            live_path=live,
            staging_path=staging,
            previous_path=live.with_name(live.name + ".prev"),
        )
        env.repository.transition_sync(
            created.journal_id,
            fencing_token=6,
            phase="CARRYING",
            carried_entries=["world", ".onx"],
        )

        summary = _reconciler(env).reconcile_sync()

        stored = env.repository.get_sync(created.journal_id)
        assert stored is not None
        assert stored.phase == "FAILED_CLEAN"
        assert stored.terminal is True
        assert (live / "world" / "level.dat").read_text(encoding="utf-8") == "carried-world"
        assert (live / ".onx" / "worktrees" / "feature" / "notes.txt").is_file()
        assert not staging.exists()
        assert created.journal_id in summary.transitioned_journals
        assert not summary.errors

    async def test_carrying_crash_with_missing_journaled_entry_requires_rollback(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        """B-2: unrecoverable carry plans stay unresolved and block start."""
        env = refresh_env
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        _write(live, "server.properties", "motd=live\n")
        created = env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=6,
            phase="CARRYING",
            live_path=live,
            staging_path=staging,
            previous_path=live.with_name(live.name + ".prev"),
            carried_entries=["world"],
        )

        summary = await _reconciler(env).reconcile()

        stored = env.repository.get_sync(created.journal_id)
        assert stored is not None
        assert stored.phase == "ROLLBACK_REQUIRED"
        assert stored.terminal is False
        assert summary.errors
        with pytest.raises(RefreshRecoveryRequiredError):
            await assert_no_unresolved_refresh(SERVER_ID, repository=env.repository)

    @pytest.mark.parametrize(
        ("phase", "expected"),
        [
            ("QUIESCED", "FAILED_CLEAN"),
            ("BACKED_UP", "FAILED_CLEAN"),
            ("STAGING", "FAILED_CLEAN"),
            ("STARTING", "ROLLBACK_REQUIRED"),
            ("VERIFYING_HEALTH", "ROLLBACK_REQUIRED"),
            ("ROLLING_BACK", "ROLLBACK_REQUIRED"),
            ("SWAP_COMPLETED", "ROLLBACK_REQUIRED"),
            ("CARRIED", "ROLLBACK_REQUIRED"),
        ],
    )
    def test_every_non_terminal_phase_gets_explicit_recovery(
        self, refresh_env: RefreshTestEnv, phase: str, expected: str
    ) -> None:
        """B-7: no non-terminal phase can wedge the one-active-journal index."""
        env = refresh_env
        live = env.servers_root / SERVER_ID
        _write(live, "server.properties", "motd=live\n")
        created = env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=8,
            phase=phase,
            live_path=live,
            staging_path=env.servers_root / STAGING_NAME,
            previous_path=live.with_name(live.name + ".prev"),
        )

        _reconciler(env).reconcile_sync()

        stored = env.repository.get_sync(created.journal_id)
        assert stored is not None
        assert stored.phase == expected
        assert stored.terminal is (expected == "FAILED_CLEAN")

    def test_disk_only_non_terminal_journal_is_restored_to_db(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        """B-7: a DB-absent journal mirror must never be silently orphaned."""
        env = refresh_env
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        _write(live, "server.properties", "motd=live\n")
        record = RefreshJournalRecord(
            journal_id="disk-only-1",
            server_id=SERVER_ID,
            fencing_token=9,
            phase="STAGING",
            live_path=str(live),
            staging_path=str(staging),
            previous_path=str(live.with_name(live.name + ".prev")),
        )
        journal_dir = env.layout.journal / SERVER_ID
        journal_dir.mkdir(parents=True, exist_ok=True)
        (journal_dir / JOURNAL_FILENAME).write_text(json.dumps(record.to_dict()), encoding="utf-8")

        summary = _reconciler(env).reconcile_sync()

        stored = env.repository.get_sync("disk-only-1")
        assert stored is not None
        assert stored.phase == "FAILED_CLEAN"
        assert stored.terminal is True
        assert "disk-only-1" in summary.transitioned_journals
        assert not summary.errors

    def test_unknown_marker_export_id_is_treated_as_unfinalized_staging(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        """L-5: marker presence alone never protects an orphaned staging tree."""
        env = refresh_env
        unknown = env.servers_root / "srv-unknown.staging"
        _write_marker(unknown, "exp-unknown", file_count=1)
        _write(unknown, "partial.txt", "partial")

        summary = _reconciler(env).reconcile_sync()

        assert not unknown.exists()
        assert str(unknown) in summary.removed_staging

    def test_known_marker_export_id_is_not_deleted_as_unfinalized_staging(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        """L-5: only a marker whose id matches a known journal is trusted."""
        env = refresh_env
        kept = env.servers_root / STAGING_NAME
        _write_marker(kept, "exp-known", file_count=1)
        _write(kept, "staged.txt", "staged")
        live = env.servers_root / SERVER_ID
        _write(live, "server.properties", "motd=live\n")
        created = env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=3,
            phase="QUIESCED",
            live_path=live,
            staging_path=kept,
            previous_path=live.with_name(live.name + ".prev"),
            export_id="exp-known",
        )
        env.repository.transition_sync(created.journal_id, fencing_token=3, phase="COMPLETED")

        summary = _reconciler(env).reconcile_sync()

        assert (kept / "staged.txt").read_text(encoding="utf-8") == "staged"
        assert str(kept) not in summary.removed_staging

    def test_expired_previous_tree_is_not_pruned_while_not_terminal(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        """M-2: re-read the journal and never race an active rollback."""
        env = refresh_env
        live = env.servers_root / SERVER_ID
        previous = env.servers_root / f"{SERVER_ID}.prev"
        _write(live, "server.properties", "motd=live\n")
        _write(previous, "old.txt", "old")
        created = env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=4,
            phase="ROLLING_BACK",
            live_path=live,
            staging_path=env.servers_root / STAGING_NAME,
            previous_path=previous,
        )
        env.repository.transition_sync(
            created.journal_id,
            fencing_token=4,
            phase="ROLLING_BACK",
            previous_tree_retained=True,
            previous_tree_expires_at=datetime.now(UTC) - timedelta(hours=1),
        )

        summary = _reconciler(env).reconcile_sync()

        assert (previous / "old.txt").read_text(encoding="utf-8") == "old"
        assert not summary.pruned_previous_trees
        stored = env.repository.get_sync(created.journal_id)
        assert stored is not None
        assert stored.phase == "ROLLBACK_REQUIRED"

    async def test_assert_no_unresolved_refresh_fails_closed_until_terminal(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        """B-3: the start/restart guard reports 409 while a journal is active."""
        env = refresh_env
        live = env.servers_root / SERVER_ID
        created = env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=1,
            phase="QUIESCED",
            live_path=live,
            staging_path=env.servers_root / STAGING_NAME,
        )

        with pytest.raises(RefreshRecoveryRequiredError) as blocked:
            await assert_no_unresolved_refresh(SERVER_ID, repository=env.repository)
        assert blocked.value.http_status == 409
        assert blocked.value.code == "REFRESH_RECOVERY_REQUIRED"

        env.repository.transition_sync(created.journal_id, fencing_token=1, phase="FAILED_CLEAN")
        await assert_no_unresolved_refresh(SERVER_ID, repository=env.repository)

    async def test_assert_no_unresolved_refresh_allows_only_its_own_journal(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        """Only the active refresh/rollback journal is exempt."""
        env = refresh_env
        live = env.servers_root / SERVER_ID
        created = env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=1,
            phase="QUIESCED",
            live_path=live,
            staging_path=env.servers_root / STAGING_NAME,
        )

        await assert_no_unresolved_refresh(
            SERVER_ID,
            repository=env.repository,
            allow_journal_id=created.journal_id,
        )

        with pytest.raises(RefreshRecoveryRequiredError) as blocked:
            await assert_no_unresolved_refresh(
                SERVER_ID,
                repository=env.repository,
                allow_journal_id="different-journal",
            )
        assert blocked.value.http_status == 409
        assert blocked.value.code == "REFRESH_RECOVERY_REQUIRED"

    async def test_start_and_restart_handlers_block_before_any_process_work(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """B-3: both handlers call the guard before touching the runtime."""
        calls: list[tuple[str, str | None]] = []

        async def blocked(server_id: str, *, allow_journal_id: str | None = None) -> None:
            calls.append((server_id, allow_journal_id))
            raise RefreshRecoveryRequiredError(server_id, phase="VERIFYING_HEALTH")

        monkeypatch.setattr(start_server_module, "assert_no_unresolved_refresh", blocked)
        monkeypatch.setattr(restart_server_module, "assert_no_unresolved_refresh", blocked)

        with pytest.raises(RefreshRecoveryRequiredError):
            await StartServerHandler(EventBus()).handle(
                StartServerCommand(server_id=SERVER_ID, allow_journal_id="own-journal")
            )
        with pytest.raises(RefreshRecoveryRequiredError):
            await RestartServerHandler(EventBus()).handle(
                RestartServerCommand(server_id=SERVER_ID, allow_journal_id="own-journal")
            )
        assert calls == [
            (SERVER_ID, "own-journal"),
            (SERVER_ID, "own-journal"),
        ]


# ----------------------------------------------------------------------
# 8. Seven-step live refresh & automatic/manual triad rollback
# ----------------------------------------------------------------------


@_POSIX_ONLY
class TestLiveRefreshAndRollback:
    async def test_until_health_gate_refresh_completes_and_cleans_previous(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        _populate_live_minimal(live)
        runtime = _FakeRuntime()
        backup = _FakeBackupService()
        exporter = _FakeExporter()

        result = await _live_service(
            env, runtime=runtime, backup=backup, exporter=exporter
        ).refresh(_live_request(env))

        journal = result.journal
        assert result.health.passed is True
        assert result.rolled_back is False
        assert journal.phase == "COMPLETED"
        assert journal.terminal is True
        assert journal.pre_upgrade_backup_id == BACKUP_ID
        assert journal.class_c_snapshot_id
        assert journal.previous_tree_retained is False
        assert journal.retention_policy == "until_health_gate"
        assert exporter.calls[0][1] == TARGET_SHA
        assert exporter.kwargs[0]["export_id"] == "exp-1"
        assert exporter.kwargs[0]["fencing_verifier"] is not None
        assert exporter.fencing_calls == 1
        assert runtime.refresh_start is not None
        assert runtime.prepared_journal == journal.journal_id
        assert runtime.start_hooks == [
            "mark_refresh_start",
            f"prepare:{journal.journal_id}",
            "start",
        ]

        assert (live / "server.properties").read_text(encoding="utf-8") == f"motd={TARGET_SHA}\n"
        assert (live / "world" / "level.dat").read_text(encoding="utf-8") == "live-world"
        assert (live / ".onx" / "worktrees" / "feature" / "notes.txt").is_file()
        assert (live / "plugins" / "Essentials" / "warps" / "home.yml").is_file()
        assert (live / "ops.json").read_text(encoding="utf-8") == '["staged"]'
        assert not _retained_tree(journal).exists()
        assert runtime.events == ["stop", "start"]
        assert backup.pinned[BACKUP_ID] is False
        assert _snapshot_manifest(env, journal.class_c_snapshot_id)["pinned"] is False

    @pytest.mark.parametrize("policy", ["until_confirm", "24h", "72h", "until_health_gate"])
    async def test_retains_until_explicit_unpin(
        self, refresh_env: RefreshTestEnv, policy: str
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        _populate_live_minimal(live)
        backup = _FakeBackupService()
        service = _live_service(
            env, runtime=_FakeRuntime(), backup=backup, exporter=_FakeExporter()
        )

        request = _live_request(env, retention=policy)
        result = await service.refresh(
            replace(request, run_health_gate=policy != "until_health_gate")
        )

        previous = _retained_tree(result.journal)
        assert result.journal.phase == "COMPLETED"
        assert result.journal.previous_tree_retained is True
        assert previous.is_dir()
        assert backup.pinned[BACKUP_ID] is False

        confirmed = await service.confirm_upgrade_unpin(SERVER_ID)

        assert confirmed.phase == "UPGRADE_CONFIRMED"
        assert confirmed.terminal is True
        assert not previous.exists()
        assert confirmed.previous_tree_retained is False
        assert backup.pinned[BACKUP_ID] is False
        assert backup.unpinned == [BACKUP_ID]
        assert _snapshot_manifest(env, confirmed.class_c_snapshot_id)["pinned"] is False

        again = await service.confirm_upgrade_unpin(SERVER_ID)
        assert again.phase == "UPGRADE_CONFIRMED"

    @pytest.mark.parametrize("policy", ["1h", "24h", "72h", "168h", "until_confirm"])
    @pytest.mark.parametrize("upgrade", [False, True])
    async def test_edit_selection_retention(
        self,
        refresh_env: RefreshTestEnv,
        monkeypatch: pytest.MonkeyPatch,
        policy: str,
        upgrade: bool,
    ) -> None:
        from app.modules.versioning.application.edit_preview import EditPreview, EditSelection

        env = refresh_env
        now = datetime.now(UTC)
        _populate_live_minimal(env.servers_root / SERVER_ID)
        preview = EditPreview(
            SERVER_ID, "deploy", TARGET_SHA, PREV_SHA, None, "b" * 64, "a" * 64, ()
        )

        async def review(*_args, **_kwargs):
            return preview

        monkeypatch.setattr(
            "app.modules.versioning.application.refresh_orchestrator.preview_server_edit", review
        )
        service = _live_service(
            env,
            runtime=_FakeRuntime(running=False),
            backup=_FakeBackupService(),
            exporter=_FakeExporter(),
            now=now,
        )
        request = replace(
            _live_request(env, retention=policy),
            force_full_upgrade_path=upgrade,
            edit_selection=EditSelection(preview_id=preview.preview_id, choices={}),
            run_health_gate=False,
        )
        journal = (await service.refresh(request)).journal
        assert journal.phase == "COMPLETED" and journal.previous_tree_retained
        assert journal.retention_policy == ("until_confirm" if upgrade else policy)
        if upgrade or policy == "until_confirm":
            assert journal.previous_tree_expires_at is None
        else:
            assert journal.previous_tree_expires_at == now + timedelta(hours=int(policy[:-1]))

    async def test_new_refresh_auto_confirms_prior_completed_until_confirm(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        _populate_live_minimal(live)
        previous = previous_tree_path(live)
        _write(previous, "server.properties", "old\n")
        prior = await TestStageCarryAndSwap._retained_journal(env, policy="until_confirm")
        assert prior.phase == "COMPLETED"
        backup = _FakeBackupService()
        service = _live_service(
            env, runtime=_FakeRuntime(), backup=backup, exporter=_FakeExporter()
        )

        result = await service.refresh(_live_request(env, retention="until_confirm"))

        assert result.journal.phase == "COMPLETED"
        assert not previous.exists()
        stored_prior = await env.repository.get(prior.journal_id)
        assert stored_prior is not None
        assert stored_prior.phase == "UPGRADE_CONFIRMED"
        assert stored_prior.previous_tree_retained is False

    async def test_start_after_apply_starts_server_when_health_gate_skipped(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        _populate_live_minimal(live)
        runtime = _FakeRuntime()
        backup = _FakeBackupService()
        service = _live_service(
            env, runtime=runtime, backup=backup, exporter=_FakeExporter()
        )

        request = LiveRefreshRequest(
            server_id=SERVER_ID,
            live_dir=env.servers_root / SERVER_ID,
            staging_dir=env.servers_root / STAGING_NAME,
            export_bytes=0,
            previous_main_sha=PREV_SHA,
            target_main_sha=TARGET_SHA,
            export_id="exp-1",
            run_health_gate=False,
            start_after_apply=True,
        )
        result = await service.refresh(request)

        assert result.journal.phase == "COMPLETED"
        assert result.health.passed is True
        assert runtime.events == ["stop", "start"]
        assert runtime.running is True
        assert runtime.start_hooks == [f"prepare:{result.journal.journal_id}", "start"]
        assert (live / "server.properties").read_text(encoding="utf-8") == f"motd={TARGET_SHA}\n"
        assert backup.pinned[BACKUP_ID] is False
        assert _snapshot_manifest(env, result.journal.class_c_snapshot_id)["pinned"] is False

    async def test_refresh_real_leases_adapter_handlers_no_lock_order_violation(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        """Running server + retained snapshot, real lease managers end to end.

        The runtime adapter dispatches stop/start from a worker thread onto a
        fresh task; those handlers acquire the lifecycle lease. This must be
        recognized as delegation under the refresh's already-held lifecycle
        lease (acquired before the repo lease), never a lock-order violation.
        """
        from app.modules.versioning.application.refresh_orchestrator import HealthGateResult

        env = refresh_env
        live = env.servers_root / SERVER_ID
        _populate_live_minimal(live)
        previous = previous_tree_path(live)
        _write(previous, "server.properties", "old\n")
        prior = await TestStageCarryAndSwap._retained_journal(env, policy="until_confirm")

        lifecycle = ServerLifecycleLeaseManager(session_factory=env.async_factory)
        container = f"onx-{SERVER_ID}"
        docker = _FakeDockerCli({container: True})

        async def stop_handler(command: StopServerCommand) -> CommandResult:
            async with lifecycle.acquire(SERVER_ID, holder="stop-handler"):
                pinned = command.pinned_docker_stop
                assert pinned is not None
                assert await pinned.stop() is True
            return CommandResult(success=True, data={"stop_confirmed": True})

        async def start_handler(_command: StartServerCommand) -> CommandResult:
            async with lifecycle.acquire(SERVER_ID, holder="start-handler"):
                docker.state[container] = True
            return CommandResult(success=True)

        class _PassingGate:
            async def evaluate(self) -> HealthGateResult:
                return HealthGateResult(passed=True)

        adapter = _adapter_with_docker(
            docker, start_handler=start_handler, stop_handler=stop_handler
        )
        service = _live_service(
            env,
            runtime=adapter,
            backup=_FakeBackupService(),
            exporter=_FakeExporter(),
            lifecycle=lifecycle,
        )

        result = await service.refresh(
            _live_request(env, retention="until_confirm"), health_gate=_PassingGate()
        )

        assert result.journal.phase == "COMPLETED"
        assert docker.state[container] is True
        assert not previous.exists()
        stored_prior = await env.repository.get(prior.journal_id)
        assert stored_prior is not None
        assert stored_prior.phase == "UPGRADE_CONFIRMED"
        assert stored_prior.previous_tree_retained is False

    async def test_hour_policy_retains_previous_tree_with_expiry(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        _populate_live_minimal(env.servers_root / SERVER_ID)
        moment = datetime(2026, 11, 14, 9, 30, tzinfo=UTC)
        service = _live_service(
            env,
            runtime=_FakeRuntime(),
            backup=_FakeBackupService(),
            exporter=_FakeExporter(),
            now=moment,
        )

        result = await service.refresh(_live_request(env, retention="24h"))

        assert result.journal.phase == "COMPLETED"
        assert result.journal.previous_tree_retained is True
        assert result.journal.previous_tree_expires_at == moment + timedelta(hours=24)
        assert _retained_tree(result.journal).is_dir()

    async def test_carry_and_swap_persists_retention_override(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        """GLM F1: the validated override must persist to DB and mirror JSON."""
        env = refresh_env
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        _populate_live_minimal(live)
        _write(staging, "server.properties", "motd=staged\n")
        _write(staging, "config/app.yml", "config=staged\n")
        _write_marker(staging, export_id="exp-1", file_count=2)
        journal = await env.repository.create(
            server_id=SERVER_ID,
            fencing_token=3,
            live_path=live,
            staging_path=staging,
            previous_path=previous_tree_path(live),
            phase="QUIESCED",
            retention_policy="until_health_gate",
        )
        orchestrator = _orchestrator(env)

        result = await orchestrator.carry_and_swap(
            journal, retention_policy="until_confirm", exchange_supported=False
        )

        assert result.journal.retention_policy == "until_confirm"
        assert result.journal.previous_tree_expires_at is None
        stored = await env.repository.get(journal.journal_id)
        assert stored is not None
        assert stored.retention_policy == "until_confirm"
        mirror = json.loads(env.repository.journal_path(SERVER_ID).read_text(encoding="utf-8"))
        assert mirror["retention_policy"] == "until_confirm"

        with pytest.raises(ConflictError, match="confirmation"):
            await orchestrator.prepare_prior_previous_tree(SERVER_ID)

    async def test_health_failure_rolls_back_from_previous_tree(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        _populate_live_minimal(live)
        runtime = _FakeRuntime(log="Exception in server tick loop")
        backup = _FakeBackupService()
        exporter = _FakeExporter()
        resets: list[tuple[str, str]] = []

        result = await _live_service(
            env,
            runtime=runtime,
            backup=backup,
            exporter=exporter,
            reset_main_ref=lambda sid, sha: resets.append((sid, sha)),
        ).refresh(_live_request(env))

        journal = result.journal
        assert result.health.passed is False
        assert result.health.failed_step == STEP_BOOT_LOG
        assert result.rolled_back is True
        assert journal.phase == "ROLLED_BACK"
        assert journal.terminal is True
        assert journal.pre_upgrade_backup_id == BACKUP_ID
        assert journal.class_c_snapshot_id

        assert (live / "server.properties").read_text(encoding="utf-8") == "motd=live\n"
        assert (live / "config" / "app.yml").read_text(encoding="utf-8") == "app: live\n"
        assert (live / ".onx" / "worktrees" / "feature" / "notes.txt").is_file()
        assert (live / "ops.json").read_text(encoding="utf-8") == '["alice"]'
        assert (live / "world" / "level.dat").read_text(encoding="utf-8") == "backup-world"
        assert resets == [(SERVER_ID, PREV_SHA)]
        assert backup.pinned[BACKUP_ID] is False
        assert _snapshot_manifest(env, journal.class_c_snapshot_id)["pinned"] is False
        assert not _retained_tree(journal).exists()
        assert not previous_tree_path(live).exists()

    async def test_rollback_reexports_previous_release_without_previous_tree(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        _write(live, "server.properties", f"motd={TARGET_SHA}\n")
        _write(live, "config/app.yml", f"config={TARGET_SHA}\n")
        _write(live, "world/level.dat", "new-world")
        _write(live, ".onx/worktrees/feature/notes.txt", "uncommitted\n")
        created = env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=11,
            live_path=live,
            staging_path=staging,
            previous_path=previous_tree_path(live),
            phase="CARRIED",
            export_id="exp-1",
            previous_main_sha=PREV_SHA,
            target_main_sha=TARGET_SHA,
        )
        exporter = _FakeExporter(export_id="exp-prev")
        resets: list[tuple[str, str]] = []

        rollback = TriadRollbackService(
            env.layout,
            repository=env.repository,
            runtime=_FakeRuntime(running=False),
            stage_export=exporter,
            reset_main_ref=lambda sid, sha: resets.append((sid, sha)),
            servers_data_dir=env.servers_root,
        )

        result = await rollback.rollback(SERVER_ID, created.journal_id, reason="test")

        assert result.used_previous_tree is False
        assert result.restored_class_c is False
        assert result.restored_backup is False
        assert result.journal.phase == "ROLLED_BACK"
        assert exporter.calls[-1][1] == PREV_SHA
        assert (live / "server.properties").read_text(encoding="utf-8") == f"motd={PREV_SHA}\n"
        assert (live / "config" / "app.yml").read_text(encoding="utf-8") == f"config={PREV_SHA}\n"
        assert (live / "world" / "level.dat").read_text(encoding="utf-8") == "new-world"
        assert (live / ".onx" / "worktrees" / "feature" / "notes.txt").is_file()
        assert resets == [(SERVER_ID, PREV_SHA)]

    async def test_session_lock_blocks_refresh_before_any_mutation(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        _populate_live_minimal(live)
        (live / "session.lock").write_bytes(b"locked")
        runtime = _FakeRuntime()
        backup = _FakeBackupService()

        with pytest.raises(ConflictError, match="session.lock"):
            await _live_service(
                env, runtime=runtime, backup=backup, exporter=_FakeExporter()
            ).refresh(_live_request(env))

        active = await env.repository.get_active_for_server(SERVER_ID)
        assert active is not None and active.phase == "QUIESCING"
        assert backup.created == []
        assert not (env.servers_root / STAGING_NAME).exists()
        assert (live / "server.properties").read_text(encoding="utf-8") == "motd=live\n"
        assert runtime.events == ["stop"]

    @pytest.mark.parametrize("operation", ["refresh", "rollback"])
    @pytest.mark.parametrize("failure", ["timeout", "daemon"])
    async def test_unknown_liveness_fails_closed(
        self, refresh_env: RefreshTestEnv, operation: str, failure: str
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        _populate_live_minimal(live)
        previous = previous_tree_path(live)
        _write(previous, "server.properties", "motd=fallback\n")
        prior = await TestStageCarryAndSwap._retained_journal(env)
        backup = _FakeBackupService()
        exporter = _FakeExporter()
        resets: list[str] = []
        docker = _FakeDockerCli({f"onx-{SERVER_ID}": True})
        docker.inspect_failure = (
            subprocess.TimeoutExpired("docker inspect", 0)
            if failure == "timeout"
            else RuntimeError("Docker daemon unavailable")
        )
        service = _live_service(
            env, runtime=_adapter_with_docker(docker), backup=backup, exporter=exporter,
            reset_main_ref=lambda _sid, sha: resets.append(sha),
        )

        with pytest.raises(RuntimeLivenessUnknownError, match="runtime liveness is unknown"):
            if operation == "refresh":
                await service.refresh(_live_request(env))
            else:
                await service.rollback(SERVER_ID, prior.journal_id)

        assert not backup.created and not backup.restored
        assert not exporter.calls and not resets
        assert (live / "server.properties").read_text() == "motd=live\n"
        assert (previous / "server.properties").read_text() == "motd=fallback\n"
        assert await env.repository.get(prior.journal_id) == prior
        assert await env.repository.get_active_for_server(SERVER_ID) is None
        async with env.async_factory() as session:
            assert await session.scalar(select(ServerActivityLogModel.id)) is None

    @pytest.mark.parametrize("decision", ["viewer", "scoped-key", "background", "running", "admin"])
    async def test_manual_rollback_override_is_authorized_and_audited(
        self, refresh_env: RefreshTestEnv, decision: str
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        _populate_live_minimal(live)
        _write(previous_tree_path(live), "server.properties", "motd=fallback\n")
        prior = await TestStageCarryAndSwap._retained_journal(env)
        docker = _FakeDockerCli({f"onx-{SERVER_ID}": False})
        docker.inspect_failure = RuntimeError("Docker daemon unavailable")
        runtime = (
            _StuckStopRuntime(running=True)
            if decision == "running"
            else _adapter_with_docker(docker)
        )
        service = _live_service(
            env, runtime=runtime,
            backup=_FakeBackupService(), exporter=_FakeExporter(),
        )
        bus = CommandBus()
        bus.register(RollbackRefreshCommand, RollbackRefreshCommandHandler(service))
        request = RollbackRefreshHttpRequest(
            journal_id=prior.journal_id,
            allow_unknown_runtime_override=True,
            runtime_override_reason="Stopped on the host; daemon maintenance",
            background=decision == "background",
            run_health_gate=False,
        )
        actor = {
            "user_id": "operator", "roles": ["viewer" if decision == "viewer" else "admin"],
            "auth_type": "api_key" if decision == "scoped-key" else "jwt",
        }
        if decision == "admin":
            result = await post_rollback(SERVER_ID, request, bus, actor)
            assert result.rolled_back
            assert (live / "server.properties").read_text() == "motd=fallback\n"
        elif decision == "running":
            with pytest.raises(MCSError, match="still running after stop"):
                await post_rollback(SERVER_ID, request, bus, actor)
            assert (live / "server.properties").read_text() == "motd=live\n"
        else:
            error = ValidationError if decision == "background" else PermissionDenied
            with pytest.raises(error):
                await post_rollback(SERVER_ID, request, bus, actor)
            assert (live / "server.properties").read_text() == "motd=live\n"
        async with env.async_factory() as session:
            record = await session.scalar(select(ServerActivityLogModel))
        if decision == "admin":
            assert record is not None
            assert record.actor_id == "operator" and record.server_id == SERVER_ID
            assert record.event_type == "versioning.unknown_runtime_override"
            details = record.to_details_dict()
            assert details["operation"] == "rollback"
            assert details["journal_id"] == prior.journal_id
            assert details["reason"] == request.runtime_override_reason
            assert details["observed_state"] == "unknown"
        else:
            assert record is None

    @pytest.mark.parametrize("backup_ok", [False, True])
    async def test_manual_refresh_override_cannot_waive_backup_admission(
        self, refresh_env: RefreshTestEnv, monkeypatch: pytest.MonkeyPatch, backup_ok: bool
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        _populate_live_minimal(live)
        _write(previous_tree_path(live), "server.properties", "motd=fallback\n")
        prior = await TestStageCarryAndSwap._retained_journal(env)
        docker = _FakeDockerCli({f"onx-{SERVER_ID}": False})
        docker.inspect_failure = RuntimeError("Docker daemon unavailable")
        backup = _FakeBackupService()
        progress: list[str] = []
        create_backup = backup.create_pinned_backup

        async def backup_after_audit(
            server_id: str, live_dir: Path, *, operation_id: str
        ) -> VerifiedBackupReceipt:
            async with env.async_factory() as session:
                activity = await session.scalar(select(ServerActivityLogModel))
            assert activity is not None
            assert activity.to_details_dict()["journal_id"] == operation_id
            assert activity.to_details_dict()["operation"] == "refresh"
            if backup_ok:
                return await create_backup(server_id, live_dir, operation_id=operation_id)
            raise BackupAdmissionError("missing restore point")

        async def log_progress(_progress: float, detail: dict[str, Any]) -> None:
            progress.append(detail["phase"])

        monkeypatch.setattr(backup, "create_pinned_backup", backup_after_audit)
        service = _live_service(
            env, runtime=_adapter_with_docker(docker), backup=backup, exporter=_FakeExporter(),
        )
        request = replace(_live_request(env), run_health_gate=False)
        override = ManualRuntimeOverride("owner", "Verified stop on host")
        if backup_ok:
            result = await service.refresh(request, runtime_override=override)
            assert result.journal.phase == "COMPLETED"
            assert (live / "server.properties").read_text() == f"motd={TARGET_SHA}\n"
        else:
            with pytest.raises(BackupAdmissionError, match="missing restore point"):
                await service.refresh(
                    request, runtime_override=override, on_backup_progress=log_progress
                )
            assert "ready" not in progress and "merge" not in progress
            assert (live / "server.properties").read_text() == "motd=live\n"
            previous = previous_tree_path(live)
            assert (previous / "server.properties").read_text() == "motd=fallback\n"
            assert await env.repository.get(prior.journal_id) == prior

    @pytest.mark.parametrize(
        ("fault_phase", "fault", "restart_ok"),
        [
            ("QUIESCING", OSError("intent write failed"), True),
            ("QUIESCED", OSError("quiesced write failed"), True),
            ("QUIESCED", asyncio.CancelledError(), True),
            ("QUIESCED", OSError("quiesced write failed"), False),
        ],
    )
    async def test_quiesce_journal_interruption(
        self, refresh_env: RefreshTestEnv, monkeypatch: pytest.MonkeyPatch,
        fault_phase: str, fault: BaseException, restart_ok: bool,
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        _populate_live_minimal(live)
        previous = previous_tree_path(live)
        _write(previous, "server.properties", "motd=fallback\n")
        prior = await TestStageCarryAndSwap._retained_journal(env)
        runtime = _FakeRuntime(start_ok=restart_ok)
        backup = _FakeBackupService()
        write_json = env.repository._write_json
        failed = False

        def persist(record: RefreshJournalRecord) -> None:
            nonlocal failed
            if record.phase == fault_phase and not failed:
                failed = True
                if fault_phase == "QUIESCED":
                    assert not runtime.running
                    durable = env.repository._read_json(SERVER_ID)
                    assert durable is not None and durable.phase == "QUIESCING"
                    assert durable.journal_id == record.journal_id
                    assert durable.fencing_token == record.fencing_token
                    assert durable.runtime_liveness is not None
                    assert durable.runtime_liveness.state == RuntimeState.RUNNING
                    assert durable.runtime_liveness.identity == "test-runtime-generation"
                raise fault
            write_json(record)

        monkeypatch.setattr(env.repository, "_write_json", persist)
        service = _live_service(env, runtime=runtime, backup=backup, exporter=_FakeExporter())
        with pytest.raises(type(fault)):
            await service.refresh(_live_request(env))

        assert not backup.created and not backup.pinned
        assert (live / "server.properties").read_text() == "motd=live\n"
        assert (previous / "server.properties").read_text() == "motd=fallback\n"
        assert await env.repository.get(prior.journal_id) == prior
        if fault_phase == "QUIESCING":
            assert not runtime.events
            assert await env.repository.get_active_for_server(SERVER_ID) is None
        elif restart_ok:
            assert runtime.events == ["stop", "start"] and runtime.running
            assert await env.repository.get_active_for_server(SERVER_ID) is None
        else:
            assert runtime.events == ["stop", "start"] and not runtime.running
            reconciler = RefreshStartupReconciler(
                env.layout, repository=env.repository, servers_data_dir=env.servers_root
            )
            for _ in range(2):
                recovery = await reconciler.reconcile()
                assert any("runtime stop intent" in issue for issue in recovery.errors)
                with pytest.raises(RefreshRecoveryRequiredError, match="QUIESCING"):
                    await assert_no_unresolved_refresh(SERVER_ID, repository=env.repository)
                await assert_no_unresolved_refresh("another-server", repository=env.repository)
                assert (previous / "server.properties").read_text() == "motd=fallback\n"

    async def test_startup_discards_stop_intent_for_deleted_server_only(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        deleted_id = "srv-deleted-stop"
        deleted_live = env.servers_root / deleted_id
        deleted = await env.repository.create(
            server_id=deleted_id,
            fencing_token=1,
            live_path=deleted_live,
            staging_path=env.servers_root / f"{deleted_id}.staging",
            phase="QUIESCING",
        )
        assert not deleted_live.exists()

        recovery = await _reconciler(env).reconcile()
        assert not any("unresolved runtime stop intent" in e for e in recovery.errors)
        assert deleted.journal_id in recovery.transitioned_journals
        closed = await env.repository.get(deleted.journal_id)
        assert closed is not None and closed.phase == "FAILED_CLEAN" and closed.terminal

        again = await _reconciler(env).reconcile()
        assert not any("unresolved runtime stop intent" in e for e in again.errors)

        _populate_live_minimal(env.servers_root / SERVER_ID)
        await seed_server(SERVER_ID, "Refresh", env.servers_root / SERVER_ID)
        live_journal = await env.repository.create(
            server_id=SERVER_ID,
            fencing_token=1,
            live_path=env.servers_root / SERVER_ID,
            staging_path=env.servers_root / STAGING_NAME,
            previous_path=previous_tree_path(env.servers_root / SERVER_ID),
            phase="QUIESCING",
        )
        recovery2 = await _reconciler(env).reconcile()
        assert any("unresolved runtime stop intent" in e for e in recovery2.errors)
        still = await env.repository.get(live_journal.journal_id)
        assert still is not None and still.phase == "QUIESCING" and not still.terminal

    async def test_skipped_health_gate_retains_previous_live_tree(
        self, refresh_env: RefreshTestEnv,
    ) -> None:
        env = refresh_env
        _populate_live_minimal(env.servers_root / SERVER_ID)
        service = _live_service(
            env, runtime=_FakeRuntime(), backup=_FakeBackupService(), exporter=_FakeExporter(),
        )
        result = await service.refresh(replace(_live_request(env), run_health_gate=False))
        assert result.journal.previous_tree_retained
        assert (_retained_tree(result.journal) / "server.properties").read_text() == "motd=live\n"

    async def test_lifecycle_lease_is_acquired_before_repo_lease(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        _populate_live_minimal(env.servers_root / SERVER_ID)
        log: list[str] = []
        lifecycle = _FakeLeaseManager(log, "lifecycle", token=1)
        repo = _LoggingRepoLeaseManager(
            log,
            locks_dir=env.layout.locks,
            session_factory=env.async_factory,
            sync_session_factory=env.sync_factory,
            wait_timeout_seconds=5.0,
        )

        result = await _live_service(
            env,
            runtime=_FakeRuntime(running=False),
            backup=_FakeBackupService(),
            exporter=_FakeExporter(),
            lifecycle=lifecycle,
            repo=repo,
        ).refresh(_live_request(env))

        assert log == ["lifecycle:enter", "repo:enter", "repo:exit", "lifecycle:exit"]
        assert result.journal.fencing_token >= 1

    async def test_refresh_command_handler_delegates(self, refresh_env: RefreshTestEnv) -> None:
        env = refresh_env
        _populate_live_minimal(env.servers_root / SERVER_ID)
        service = _live_service(
            env,
            runtime=_FakeRuntime(),
            backup=_FakeBackupService(),
            exporter=_FakeExporter(),
        )
        handler = RefreshServerCommandHandler(service)
        request = _live_request(env)

        result = await handler(RefreshServerCommand(server_id=SERVER_ID, request=request))
        assert result.journal.phase == "COMPLETED"

        record = await ConfirmUpgradeCommandHandler(service)(
            ConfirmUpgradeCommand(server_id=SERVER_ID)
        )
        assert record.phase == "UPGRADE_CONFIRMED"

        mismatch = LiveRefreshRequest(
            server_id="srv-other",
            live_dir=request.live_dir,
            staging_dir=request.staging_dir,
            export_bytes=0,
        )
        with pytest.raises(ValidationError):
            await handler(RefreshServerCommand(server_id=SERVER_ID, request=mismatch))

    async def test_refresh_command_handler_builds_a_fresh_service_per_request(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        built: list[_StubRefreshService] = []

        async def factory(server_id: str) -> Any:
            assert server_id == SERVER_ID
            service = _StubRefreshService(f"svc-{len(built) + 1}")
            built.append(service)
            return service

        handler = RefreshServerCommandHandler(cast(Any, factory))
        request = _live_request(env)

        first = await handler(RefreshServerCommand(server_id=SERVER_ID, request=request))
        second = await handler(RefreshServerCommand(server_id=SERVER_ID, request=request))

        assert cast(Any, first).label == "svc-1"
        assert cast(Any, second).label == "svc-2"
        assert len(built) == 2
        assert built[0] is not built[1]
        assert built[0].requests == [request]
        assert built[1].requests == [request]

    async def test_lost_repo_lease_aborts_before_any_mutation(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        _populate_live_minimal(live)
        backup = _FakeBackupService()
        exporter = _FakeExporter()
        lost = _LostRepoLeaseManager()

        with pytest.raises(FencingTokenMismatchError):
            await _live_service(
                env,
                runtime=_FakeRuntime(),
                backup=backup,
                exporter=exporter,
                repo=lost,
            ).refresh(_live_request(env))

        assert lost.acquired == 1
        assert backup.created == []
        assert exporter.calls == []
        assert not (env.servers_root / STAGING_NAME).exists()
        assert await env.repository.get_active_for_server(SERVER_ID) is None
        assert (live / "server.properties").read_text(encoding="utf-8") == "motd=live\n"

    async def test_compensate_carrying_uses_orchestrator_path_guard(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        """Regression: _compensate must resolve validate_swap_path on the orchestrator."""
        env = refresh_env
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        _write(live, "server.properties", "motd=live\n")
        _write(staging, "world/level.dat", "carried-world")
        created = env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=1,
            phase="CARRYING",
            live_path=live,
            staging_path=staging,
            previous_path=previous_tree_path(live),
            carried_entries=["world"],
        )
        service = _live_service(
            env,
            runtime=_FakeRuntime(),
            backup=_FakeBackupService(),
            exporter=_FakeExporter(),
        )

        await service._compensate(created, 1, RuntimeError("simulated carry failure"))

        stored = env.repository.get_sync(created.journal_id)
        assert stored is not None
        assert stored.phase == "FAILED_CLEAN"
        assert (live / "world" / "level.dat").read_text(encoding="utf-8") == "carried-world"
        assert not (staging / "world").exists()

    async def test_bumped_fencing_token_aborts_rollback_before_previous_tree_swap(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        previous = previous_tree_path(live)
        _write(live, "server.properties", "motd=broken\n")
        _write(previous, "server.properties", "motd=previous\n")
        created = env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=11,
            live_path=live,
            staging_path=env.servers_root / STAGING_NAME,
            previous_path=previous,
            phase="CARRIED",
        )
        rollback = TriadRollbackService(
            env.layout,
            repository=env.repository,
            runtime=_FakeRuntime(running=False),
            servers_data_dir=env.servers_root,
            repo_lease=cast(Any, _RejectingRepoLease()),
        )

        with pytest.raises(FencingTokenMismatchError):
            await rollback.rollback(SERVER_ID, created.journal_id, reason="tampered")

        stored = env.repository.get_sync(created.journal_id)
        assert stored is not None
        assert stored.phase == "CARRIED"
        assert (previous / "server.properties").read_text(encoding="utf-8") == "motd=previous\n"
        assert (live / "server.properties").read_text(encoding="utf-8") == "motd=broken\n"

    async def test_crash_recovery_rollback_separates_lease_and_journal_tokens(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        """B-A1: startup recovery holds lease token 2 while the journal has token 1."""
        env = refresh_env
        live = env.servers_root / SERVER_ID
        previous = previous_tree_path(live)
        _write(live, "server.properties", f"motd={TARGET_SHA}\n")
        _write(live, "world/level.dat", "new-world")
        _write(previous, "server.properties", "motd=previous\n")

        repo_lease = _repo_lease(env)
        async with repo_lease.acquire(SERVER_ID, holder="crashed-refresh") as token:
            assert token.fencing_token == 1

        created = env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=1,
            live_path=live,
            staging_path=env.servers_root / STAGING_NAME,
            previous_path=previous,
            phase="STARTING",
            export_id="exp-1",
            previous_main_sha=PREV_SHA,
            target_main_sha=TARGET_SHA,
        )

        reconciler = RefreshStartupReconciler(
            env.layout,
            repository=env.repository,
            servers_data_dir=env.servers_root,
            repo_lease=repo_lease,
        )
        summary = await reconciler.reconcile()

        recovered = env.repository.get_sync(created.journal_id)
        assert recovered is not None
        assert recovered.phase == "ROLLBACK_REQUIRED"
        assert created.journal_id in summary.transitioned_journals

        service = _live_service(
            env,
            runtime=_FakeRuntime(running=False),
            backup=_FakeBackupService(),
            exporter=_FakeExporter(export_id="exp-prev"),
            repo=repo_lease,
        )
        result = await RollbackRefreshCommandHandler(service)(
            RollbackRefreshCommand(
                server_id=SERVER_ID,
                journal_id=created.journal_id,
                reason="crash recovery",
            )
        )

        assert result.journal.phase == "ROLLED_BACK"
        assert result.journal.terminal is True
        assert result.used_previous_tree is True
        assert (live / "server.properties").read_text(encoding="utf-8") == "motd=previous\n"
        assert not previous.exists()

    async def test_rollback_aborts_before_swap_when_runtime_survives_stop(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        """B-2: a stop claim without a dead container must not touch the live tree."""
        env = refresh_env
        live = env.servers_root / SERVER_ID
        previous = previous_tree_path(live)
        _write(live, "server.properties", "motd=broken\n")
        _write(previous, "server.properties", "motd=previous\n")
        created = env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=3,
            live_path=live,
            staging_path=env.servers_root / STAGING_NAME,
            previous_path=previous,
            phase="STARTING",
        )
        runtime = _StuckStopRuntime(running=True)
        rollback = TriadRollbackService(
            env.layout,
            repository=env.repository,
            runtime=runtime,
            servers_data_dir=env.servers_root,
        )

        with pytest.raises(ConflictError, match="still running after stop"):
            await rollback.rollback(SERVER_ID, created.journal_id, reason="test")

        stored = env.repository.get_sync(created.journal_id)
        assert stored is not None
        assert stored.phase == "ROLLING_BACK"
        assert runtime.events == ["stop"]
        assert (live / "server.properties").read_text(encoding="utf-8") == "motd=broken\n"
        assert (previous / "server.properties").read_text(encoding="utf-8") == "motd=previous\n"

    async def test_reexport_rollback_restores_carried_entries_when_swap_fails(
        self, refresh_env: RefreshTestEnv, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        _write(live, "server.properties", f"motd={TARGET_SHA}\n")
        _write(live, "world/level.dat", "new-world")
        _write(live, ".onx/worktrees/feature/notes.txt", "uncommitted\n")
        created = env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=5,
            live_path=live,
            staging_path=staging,
            previous_path=previous_tree_path(live),
            phase="CARRIED",
            export_id="exp-1",
            previous_main_sha=PREV_SHA,
            target_main_sha=TARGET_SHA,
        )

        def failing_swap(*_args: object, **_kwargs: object) -> object:
            raise RuntimeError("simulated swap failure")

        monkeypatch.setattr(refresh_orchestrator_module, "swap_directories", failing_swap)
        rollback = TriadRollbackService(
            env.layout,
            repository=env.repository,
            runtime=_FakeRuntime(running=False),
            stage_export=_FakeExporter(export_id="exp-prev"),
            servers_data_dir=env.servers_root,
        )

        with pytest.raises(RuntimeError, match="simulated swap failure"):
            await rollback.rollback(SERVER_ID, created.journal_id, reason="test")

        assert (live / "world" / "level.dat").read_text(encoding="utf-8") == "new-world"
        assert (live / ".onx" / "worktrees" / "feature" / "notes.txt").is_file()
        stored = env.repository.get_sync(created.journal_id)
        assert stored is not None
        assert stored.phase == "ROLLING_BACK"
        assert "world" in stored.carried_entries

    async def test_until_health_gate_marks_completed_before_previous_cleanup(
        self, refresh_env: RefreshTestEnv, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = refresh_env
        _populate_live_minimal(env.servers_root / SERVER_ID)
        service = _live_service(
            env,
            runtime=_FakeRuntime(),
            backup=_FakeBackupService(),
            exporter=_FakeExporter(),
        )
        observed: list[str] = []
        original = service._orchestrator.clean_previous_tree

        def wrapper(record: RefreshJournalRecord) -> bool:
            stored = env.repository.get_sync(record.journal_id)
            assert stored is not None
            observed.append(stored.phase)
            return original(record)

        monkeypatch.setattr(service._orchestrator, "clean_previous_tree", wrapper)

        result = await service.refresh(_live_request(env))

        assert observed == ["COMPLETED"]
        assert result.journal.phase == "COMPLETED"
        assert not _retained_tree(result.journal).exists()

    async def test_prepare_prior_previous_tree_refuses_non_terminal_retained_tree(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        """F1: a stuck journal's rollback artifact is never deleted by a refresh."""
        env = refresh_env
        live = env.servers_root / SERVER_ID
        previous = env.servers_root / f"{SERVER_ID}.prev"
        _write(live, "server.properties", "motd=live\n")
        _write(previous, "old.txt", "old")
        created = env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=1,
            phase="CARRIED",
            live_path=live,
            staging_path=env.servers_root / STAGING_NAME,
            previous_path=previous,
        )
        env.repository.transition_sync(
            created.journal_id,
            fencing_token=1,
            phase="ROLLBACK_REQUIRED",
            retention_policy="1h",
            previous_tree_retained=True,
            previous_tree_expires_at=datetime.now(UTC) - timedelta(hours=1),
        )

        with pytest.raises(ConflictError, match="still being resolved") as blocked:
            await _orchestrator(env).prepare_prior_previous_tree(SERVER_ID)

        assert created.journal_id not in str(blocked.value)
        assert blocked.value.http_status == 409
        assert (previous / "old.txt").read_text(encoding="utf-8") == "old"
        stored = env.repository.get_sync(created.journal_id)
        assert stored is not None
        assert stored.phase == "ROLLBACK_REQUIRED"
        assert stored.previous_tree_retained is True

    async def test_release_pins_unpins_rolled_back_artifacts(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        _populate_live_minimal(env.servers_root / SERVER_ID)
        backup = _FakeBackupService()
        service = _live_service(
            env,
            runtime=_FakeRuntime(log="Exception in server tick loop"),
            backup=backup,
            exporter=_FakeExporter(),
        )

        result = await service.refresh(_live_request(env))
        assert result.journal.phase == "ROLLED_BACK"
        assert backup.pinned[BACKUP_ID] is False
        snapshot_id = result.journal.class_c_snapshot_id
        assert _snapshot_manifest(env, snapshot_id)["pinned"] is False

        released = await ReleaseRefreshPinsCommandHandler(service)(
            ReleaseRefreshPinsCommand(server_id=SERVER_ID, journal_id=result.journal.journal_id)
        )

        assert released.phase == "ROLLED_BACK"
        assert backup.pinned[BACKUP_ID] is False
        assert backup.unpinned == [BACKUP_ID]
        assert _snapshot_manifest(env, snapshot_id)["pinned"] is False

    async def test_live_refresh_syncs_server_mc_and_loader_from_deployed_lockfile(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        from app.modules.server.infrastructure.models import ServerModel
        from app.modules.versioning.domain.lockfile import LoaderRef, LockfileV21, dump_lockfile

        env = refresh_env
        live = env.servers_root / SERVER_ID
        _populate_live_minimal(live)

        # Seed a ServerModel row in the refresh test database with older MC/loader
        sf = env.repository._session_factory
        assert sf is not None
        async with sf() as session:
            session.add(
                ServerModel(
                    id=SERVER_ID,
                    name="RefreshSyncServer",
                    minecraft_version="1.20.1",
                    server_type="fabric",
                    status="stopped",
                    mode="advanced",
                    root_path=str(live),
                    provider="docker",
                )
            )
            await session.commit()

        target_lf = LockfileV21(
            format=2,
            mc="1.21.1",
            loader=LoaderRef(id="neoforge", version="21.1.72"),
            base_overrides={},
            files=(),
        )

        class _LockfileExporter(_FakeExporter):
            async def __call__(self, staging: Path, target_sha: str, **kwargs: Any) -> None:
                await super().__call__(staging, target_sha, **kwargs)
                _write(staging, "onx-jars.lock.json", dump_lockfile(target_lf).decode("utf-8"))

        service = _live_service(
            env,
            runtime=_FakeRuntime(),
            backup=_FakeBackupService(),
            exporter=_LockfileExporter(),
        )
        result = await service.refresh(_live_request(env))
        assert result.journal.phase == "COMPLETED"
        assert result.rolled_back is False

        async with sf() as session:
            srv = await session.get(ServerModel, SERVER_ID)
            assert srv is not None
            assert srv.minecraft_version == "1.21.1"
            assert srv.server_type == "neoforge"

    async def test_live_refresh_drops_superseded_mod_jars_when_lockfiles_supplied(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        from dataclasses import replace

        from app.modules.versioning.domain.lockfile import (
            EnvServer,
            LoaderRef,
            LockfileFile,
            LockfileV21,
            Origin,
        )

        env = refresh_env
        live = env.servers_root / SERVER_ID
        _populate_live_minimal(live)
        _write(live, "mods/mod-a.jar", "old-mod-a")
        _write(live, "world/level.dat", "keep-world-data")

        deployed_lf = LockfileV21(
            format=2,
            mc="1.21.1",
            loader=LoaderRef(id="fabric", version="0.16.10"),
            base_overrides={},
            files=(
                LockfileFile(
                    path="mods/mod-a.jar",
                    sha256="a" * 64,
                    size=9,
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.MODRINTH,
                ),
            ),
        )
        target_lf = LockfileV21(
            format=2,
            mc="1.21.1",
            loader=LoaderRef(id="fabric", version="0.16.10"),
            base_overrides={},
            files=(
                LockfileFile(
                    path="mods/mod-b.jar",
                    sha256="b" * 64,
                    size=9,
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.MODRINTH,
                ),
            ),
        )

        class _ModpackBExporter(_FakeExporter):
            async def __call__(self, staging: Path, target_sha: str, **kwargs: Any) -> None:
                await super().__call__(staging, target_sha, **kwargs)
                _write(staging, "mods/mod-b.jar", "new-mod-b")

        service = _live_service(
            env,
            runtime=_FakeRuntime(),
            backup=_FakeBackupService(),
            exporter=_ModpackBExporter(),
        )
        req = replace(
            _live_request(env),
            deployed_lockfile=deployed_lf,
            target_lockfile=target_lf,
        )
        result = await service.refresh(req)
        assert result.journal.phase == "COMPLETED"
        assert not (live / "mods" / "mod-a.jar").exists()
        assert (live / "mods" / "mod-b.jar").read_text(encoding="utf-8") == "new-mod-b"
        assert (live / "world" / "level.dat").read_text(encoding="utf-8") == "keep-world-data"


class TestUpgradeDefectRegressions:
    """Deterministic regressions for D1-D4 (upgrade staging, health gate, rollback, Purpur LEC)."""

    @_POSIX_ONLY
    @_REQUIRES_GIT
    async def test_d1_stage_adapter_parses_target_commit_lockfile_str_stdout_and_fails_closed(
        self, tmp_path: Path
    ) -> None:
        from app.modules.versioning.application.lockfile_service import LockfileService
        from app.modules.versioning.application.refresh_orchestrator import (
            _read_deployed_lockfile_sync,
        )
        from app.modules.versioning.domain.lockfile import (
            LecRef,
            LoaderRef,
            LockfileInvalidError,
            LockfileV21,
            dump_lockfile,
        )
        from app.modules.versioning.infrastructure.git_repository import (
            LOCKFILE_RELPATH,
            GitRepositoryService,
        )
        from app.modules.versioning.infrastructure.git_runner import GitRunner

        layout = _make_layout(tmp_path)
        server_root = tmp_path / "servers" / SERVER_ID
        server_root.mkdir(parents=True)
        _write(server_root, "server.properties", "motd=Test\n")

        old_lf = LockfileV21(
            format=2,
            mc="1.21.4",
            loader=LoaderRef(id="purpur", version="2300"),
            base_overrides={},
            files=(),
            lec=LecRef(key="purpur/1.21.4/2300"),
        )
        new_lf = LockfileV21(
            format=2,
            mc="1.21.11",
            loader=LoaderRef(id="purpur", version="2345"),
            base_overrides={},
            files=(),
            lec=LecRef(key="purpur/1.21.11/2345"),
        )

        init_res = GitRepositoryService(layout).initialize(SERVER_ID, server_root, old_lf)
        prev_sha = init_res.main_sha
        LockfileService(layout).write(SERVER_ID, old_lf)
        (server_root / LOCKFILE_RELPATH).write_bytes(dump_lockfile(old_lf))

        # Commit upgraded 1.21.11 lockfile to main via main worktree
        repo_base = layout.repo_dir(SERVER_ID)
        runner = GitRunner(repo_path=repo_base / "repo.git", config_path=repo_base / "gitconfig")
        main_wt = server_root / ".onx" / "worktrees" / "main"
        (main_wt / LOCKFILE_RELPATH).write_bytes(dump_lockfile(new_lf))
        runner.run("add", LOCKFILE_RELPATH, cwd=main_wt)
        runner.run("commit", "-m", "upgrade to 1.21.11", cwd=main_wt)
        target_sha = runner.run("rev-parse", "HEAD", cwd=main_wt).stdout.strip()
        assert target_sha != prev_sha

        # 1. CleanExportStageAdapter must parse UTF-8 str stdout from target_sha, not stale old_lf
        recorder = _RecordingExportService()
        adapter = CleanExportStageAdapter(
            layout,
            server_id=SERVER_ID,
            server_root=server_root,
            lockfile=old_lf,
            loop=asyncio.get_running_loop(),
            export_service=cast(Any, recorder),
            panel_properties={},
            jvm_args="",
        )
        await adapter(
            tmp_path / "staging-new",
            target_sha,
            export_id="exp-d1-ok",
            fencing_verifier=lambda: None,
        )
        staged_req = recorder.requests[-1]
        assert staged_req.lockfile.mc == "1.21.11"
        assert staged_req.lockfile.loader.version == "2345"
        assert staged_req.lockfile.lec is not None
        assert staged_req.lockfile.lec.key == "purpur/1.21.11/2345"
        assert Path(staged_req.lec_root) == layout.lec / "purpur/1.21.11/2345"

        # Audit fix: _read_deployed_lockfile_sync must also parse target_sha str stdout
        deployed = _read_deployed_lockfile_sync(layout, SERVER_ID, server_root, target_sha)
        assert deployed is not None
        assert deployed.mc == "1.21.11"

        # 2. Fail closed when git show fails for an explicit commit_sha
        with pytest.raises(ValidationError, match="Failed to read"):
            await adapter(
                tmp_path / "staging-missing-sha",
                "f" * 40,
                export_id="exp-d1-missing",
                fencing_verifier=lambda: None,
            )

        # 3. Fail closed when committed lockfile is malformed JSON
        (main_wt / LOCKFILE_RELPATH).write_text("{not valid json", encoding="utf-8")
        runner.run("add", LOCKFILE_RELPATH, cwd=main_wt)
        runner.run("commit", "-m", "corrupt lockfile", cwd=main_wt)
        bad_sha = runner.run("rev-parse", "HEAD", cwd=main_wt).stdout.strip()
        with pytest.raises(LockfileInvalidError):
            await adapter(
                tmp_path / "staging-bad-lock",
                bad_sha,
                export_id="exp-d1-bad",
                fencing_verifier=lambda: None,
            )

    @_POSIX_ONLY
    async def test_d2_health_gate_failure_does_not_advance_to_finalize(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        from app.modules.versioning.application.refresh_orchestrator import HealthGateResult

        env = refresh_env
        live = env.servers_root / SERVER_ID
        _populate_live_minimal(live)

        failed_stages: list[str] = []

        async def _record_failed(stage: str) -> None:
            failed_stages.append(stage)

        class _FailingGate:
            async def evaluate(self) -> HealthGateResult:
                return HealthGateResult(
                    passed=False,
                    failed_step="startup_log",
                    reason="Server crashed before Done!",
                )

        service = _live_service(
            env,
            runtime=_FakeRuntime(),
            backup=_FakeBackupService(),
            exporter=_FakeExporter(),
        )
        res_fail = await service.refresh(
            _live_request(env),
            health_gate=_FailingGate(),
            on_stage=_record_failed,
        )
        assert res_fail.rolled_back is True
        assert res_fail.health.passed is False
        assert "HEALTH_GATE" in failed_stages
        assert failed_stages[-1] == "HEALTH_GATE"
        assert "FINALIZE" not in failed_stages

        # Passing gate must advance to FINALIZE after HEALTH_GATE
        passed_stages: list[str] = []

        async def _record_passed(stage: str) -> None:
            passed_stages.append(stage)

        res_ok = await service.refresh(
            _live_request(env),
            on_stage=_record_passed,
        )
        assert res_ok.rolled_back is False
        assert res_ok.health.passed is True
        assert passed_stages[-2:] == ["HEALTH_GATE", "FINALIZE"]

    @_POSIX_ONLY
    @_REQUIRES_GIT
    def test_d3_reset_main_ref_syncs_worktree_host_state_and_live_lockfile(
        self, tmp_path: Path
    ) -> None:
        from app.api.v1.routers.modpacks_upgrades import _reset_main_ref_and_sync_state
        from app.modules.versioning.application.lockfile_service import LockfileService
        from app.modules.versioning.domain.lockfile import (
            LoaderRef,
            LockfileV21,
            dump_lockfile,
            parse_lockfile,
        )
        from app.modules.versioning.infrastructure.git_repository import (
            LOCKFILE_RELPATH,
            GitRepositoryService,
        )
        from app.modules.versioning.infrastructure.git_runner import GitRunner

        layout = _make_layout(tmp_path)
        server_root = tmp_path / "servers" / SERVER_ID
        server_root.mkdir(parents=True)
        _write(server_root, "server.properties", "motd=Rollback\n")

        prev_lf = LockfileV21(
            format=2,
            mc="1.21.4",
            loader=LoaderRef(id="purpur", version="2300"),
            base_overrides={},
            files=(),
        )
        target_lf = LockfileV21(
            format=2,
            mc="1.21.11",
            loader=LoaderRef(id="purpur", version="2345"),
            base_overrides={},
            files=(),
        )

        init_res = GitRepositoryService(layout).initialize(SERVER_ID, server_root, prev_lf)
        prev_sha = init_res.main_sha

        repo_base = layout.repo_dir(SERVER_ID)
        runner = GitRunner(repo_path=repo_base / "repo.git", config_path=repo_base / "gitconfig")
        main_wt = server_root / ".onx" / "worktrees" / "main"
        (main_wt / LOCKFILE_RELPATH).write_bytes(dump_lockfile(target_lf))
        runner.run("add", LOCKFILE_RELPATH, cwd=main_wt)
        runner.run("commit", "-m", "target 1.21.11", cwd=main_wt)
        target_sha = runner.run("rev-parse", "HEAD", cwd=main_wt).stdout.strip()
        assert target_sha != prev_sha

        # Simulate stale target state left behind in host-state and live dir
        LockfileService(layout).write(SERVER_ID, target_lf)
        live_lock = server_root / LOCKFILE_RELPATH
        live_lock.write_bytes(dump_lockfile(target_lf))

        _reset_main_ref_and_sync_state(layout, server_root, SERVER_ID, prev_sha)

        assert runner.run("rev-parse", "refs/heads/main").stdout.strip() == prev_sha
        assert runner.run("rev-parse", "HEAD", cwd=main_wt).stdout.strip() == prev_sha
        wt_lf = parse_lockfile((main_wt / LOCKFILE_RELPATH).read_bytes())
        assert wt_lf.mc == "1.21.4"
        host_lf = LockfileService(layout).read(SERVER_ID)
        assert host_lf is not None and host_lf.mc == "1.21.4"
        live_parsed = parse_lockfile(live_lock.read_bytes())
        assert live_parsed.mc == "1.21.4"

        # Graceful handling when rollback commit has no onx-jars.lock.json
        runner.run("rm", LOCKFILE_RELPATH, cwd=main_wt)
        runner.run("commit", "-m", "commit without lockfile", cwd=main_wt)
        no_lock_sha = runner.run("rev-parse", "HEAD", cwd=main_wt).stdout.strip()
        runner.run("update-ref", "refs/heads/main", target_sha)
        runner.run("reset", "--hard", target_sha, cwd=main_wt)

        _reset_main_ref_and_sync_state(layout, server_root, SERVER_ID, no_lock_sha)
        assert runner.run("rev-parse", "refs/heads/main").stdout.strip() == no_lock_sha
        assert runner.run("rev-parse", "HEAD", cwd=main_wt).stdout.strip() == no_lock_sha

    @_POSIX_ONLY
    @_REQUIRES_GIT
    def test_d4_purpur_lec_trees_include_libraries_and_clean_export_copies_them(
        self, tmp_path: Path
    ) -> None:
        from app.modules.versioning.domain.lockfile import LecRef, LoaderRef, LockfileV21
        from app.modules.versioning.infrastructure.clean_export import (
            _LEC_TREES,
            CleanExportRequest,
            CleanExportService,
        )
        from app.modules.versioning.infrastructure.git_repository import GitRepositoryService

        assert "libraries" in _LEC_TREES["purpur"]
        assert _LEC_TREES["purpur"] == ("cache", "versions", "libraries")

        layout = _make_layout(tmp_path)
        server_root = tmp_path / "servers" / SERVER_ID
        server_root.mkdir(parents=True)
        _write(server_root, "server.properties", "motd=Purpur\n")

        purpur_lf = LockfileV21(
            format=2,
            mc="1.21.11",
            loader=LoaderRef(id="purpur", version="2345"),
            base_overrides={},
            files=(),
            lec=LecRef(key="purpur/1.21.11/2345"),
        )
        init_res = GitRepositoryService(layout).initialize(SERVER_ID, server_root, purpur_lf)

        lec_dir = layout.lec / "purpur" / "1.21.11" / "2345"
        _write(lec_dir, "cache/patched.jar", "patched-purpur")
        _write(lec_dir, "versions/1.21.11/server.jar", "vanilla-purpur")
        _write(lec_dir, "libraries/org/purpurmc/purpur-lib.jar", "purpur-library-bytes")

        dest = tmp_path / "purpur-clean-export"
        result = CleanExportService(layout).export(
            CleanExportRequest(
                server_id=SERVER_ID,
                server_root=server_root,
                commit_sha=init_res.main_sha,
                destination=dest,
                lockfile=purpur_lf,
                panel_properties={},
                jvm_args="",
                secrets={},
            )
        )
        assert (
            result.root / "cache" / "patched.jar"
        ).read_text(encoding="utf-8") == "patched-purpur"
        assert (
            result.root / "versions" / "1.21.11" / "server.jar"
        ).read_text(encoding="utf-8") == "vanilla-purpur"
        assert (
            result.root / "libraries" / "org" / "purpurmc" / "purpur-lib.jar"
        ).read_text(encoding="utf-8") == "purpur-library-bytes"


# ---------------------------------------------------------------------------
# Fallback rollback, parent-directory fsync, and recovery isolation
# ---------------------------------------------------------------------------


@_POSIX_ONLY
class TestWave0bSwapAndRecoveryAuthority:
    def test_forced_fallback_swapping_in_staging_rollback_and_failed_rollback_fencing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.versioning.infrastructure import directory_swap as ds_mod
        from app.modules.versioning.infrastructure.directory_swap import (
            PHASE_RECOVERY_REQUIRED,
            PHASE_SWAP_ROLLED_BACK,
            DirectorySwapJournal,
            recover_interrupted_swap,
            swap_directories,
        )

        # Subcase A: staging->live fails, .prev->live succeeds => exact live bytes + ROLLED_BACK
        servers = tmp_path / "servers-a"
        live_a = servers / "srv-a"
        staging_a = servers / "srv-a.staging"
        _write(live_a, "world/level.dat", "LIVE-A-ORIGINAL")
        _write(staging_a, "world/level.dat", "STAGED-A-NEW")
        journal_a = DirectorySwapJournal(tmp_path / "j-a" / "swap.json")

        real_rename = os.rename

        def fail_staging_in(src: Any, dst: Any) -> None:
            if Path(src) == staging_a and Path(dst) == live_a:
                raise OSError(errno.EIO, "simulated rename failure on staging->live")
            real_rename(src, dst)

        monkeypatch.setattr(ds_mod.os, "rename", fail_staging_in)
        with pytest.raises(OSError, match="simulated rename failure"):
            swap_directories(
                live_a,
                staging_a,
                journal_a,
                server_id="srv-a",
                exchange_supported=False,
            )

        rec_a = journal_a.read()
        assert rec_a is not None
        assert rec_a.phase == PHASE_SWAP_ROLLED_BACK
        assert (live_a / "world" / "level.dat").read_text(encoding="utf-8") == "LIVE-A-ORIGINAL"
        assert not (servers / "srv-a.prev").exists()

        # Subcase B: staging -> live fails AND .prev -> live rollback ALSO fails
        # => MUST NOT write SWAP_ROLLED_BACK; records RECOVERY_REQUIRED and preserves both trees.
        servers_b = tmp_path / "servers-b"
        live_b = servers_b / "srv-b"
        staging_b = servers_b / "srv-b.staging"
        prev_b = servers_b / "srv-b.prev"
        _write(live_b, "world/level.dat", "LIVE-B-ORIGINAL")
        _write(staging_b, "world/level.dat", "STAGED-B-NEW")
        journal_b = DirectorySwapJournal(tmp_path / "j-b" / "swap.json")

        def fail_staging_in_and_rollback(src: Any, dst: Any) -> None:
            if Path(src) == staging_b and Path(dst) == live_b:
                raise OSError(errno.EIO, "staging->live failed")
            if Path(src) == prev_b and Path(dst) == live_b:
                raise OSError(errno.EIO, "rollback prev->live failed")
            real_rename(src, dst)

        monkeypatch.setattr(ds_mod.os, "rename", fail_staging_in_and_rollback)
        with pytest.raises(OSError, match="staging->live failed"):
            swap_directories(
                live_b,
                staging_b,
                journal_b,
                server_id="srv-b",
                exchange_supported=False,
            )

        rec_b = journal_b.read()
        assert rec_b is not None
        assert rec_b.phase != PHASE_SWAP_ROLLED_BACK
        assert rec_b.phase == PHASE_RECOVERY_REQUIRED
        # Both candidate trees must still exist with exact sentinel bytes
        assert (prev_b / "world" / "level.dat").read_text(encoding="utf-8") == "LIVE-B-ORIGINAL"
        assert (staging_b / "world" / "level.dat").read_text(encoding="utf-8") == "STAGED-B-NEW"

        monkeypatch.setattr(ds_mod.os, "rename", real_rename)
        recov_b = recover_interrupted_swap(journal_b)
        assert recov_b.status == "recovery_required"
        assert (prev_b / "world" / "level.dat").read_text(encoding="utf-8") == "LIVE-B-ORIGINAL"
        assert (staging_b / "world" / "level.dat").read_text(encoding="utf-8") == "STAGED-B-NEW"

    def test_distinct_parent_fsync_on_fallback_and_error_propagation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.versioning.infrastructure import directory_swap as ds_mod
        from app.modules.versioning.infrastructure.directory_swap import (
            DirectorySwapJournal,
            _fsync_parent,
            swap_directories,
        )

        parent_live = tmp_path / "live-parent"
        parent_stage = tmp_path / "stage-parent"
        live = parent_live / "srv-fsync"
        staging = parent_stage / "srv-fsync.staging"
        _write(live, "world/level.dat", "OLD")
        _write(staging, "world/level.dat", "NEW")
        journal = DirectorySwapJournal(tmp_path / "j" / "swap.json")

        synced_parents: list[Path] = []
        real_fsync_parent = ds_mod._fsync_parent

        def track_fsync(path: Path) -> None:
            synced_parents.append(path.parent)
            real_fsync_parent(path)

        monkeypatch.setattr(ds_mod, "_fsync_parent", track_fsync)
        res = swap_directories(
            live,
            staging,
            journal,
            server_id="srv-fsync",
            exchange_supported=False,
        )
        assert res.used_exchange is False
        assert parent_live in synced_parents
        assert parent_stage in synced_parents

        # Parent fsync OSError MUST propagate, not be silently swallowed
        monkeypatch.setattr(ds_mod, "_fsync_parent", real_fsync_parent)
        monkeypatch.setattr(
            ds_mod.os,
            "fsync",
            lambda _fd: (_ for _ in ()).throw(OSError(errno.EIO, "fsync I/O error")),
        )
        with pytest.raises(OSError, match="fsync I/O error"):
            _fsync_parent(live)

    @pytest.mark.asyncio
    async def test_startup_recovery_isolation_d05_fences_only_corrupt_server(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.backup.application.two_tier_restore import (
            cleanup_pre_restore_backups,
        )
        from app.modules.versioning.application.refresh_recovery import (
            RefreshStartupReconciler,
        )
        from app.modules.versioning.infrastructure.refresh_journal import (
            RefreshJournalRepository,
            assert_no_unresolved_refresh,
            read_server_recovery_fence,
        )

        layout = _make_layout(tmp_path)
        servers_root = tmp_path / "servers"
        srv_a = "server-a-corrupt"
        srv_b = "server-b-healthy"

        # Seed Server A (live + staging + pre-restore copy) and a CORRUPT restore journal
        _write(servers_root / srv_a, "world/level.dat", "SERVER-A-LIVE")
        _write(servers_root / f"{srv_a}.staging", "world/level.dat", "SERVER-A-STAGING")
        pre_a = servers_root / f".onx-pre-restore-{srv_a}-20260101T000000Z-111111"
        _write(pre_a, "world/level.dat", "SERVER-A-PRE")
        j_dir_a = layout.journal / srv_a
        j_dir_a.mkdir(parents=True, exist_ok=True)
        (j_dir_a / "restore-bad.json").write_text("{corrupt-json-not-valid", encoding="utf-8")

        # Seed healthy Server B
        _write(servers_root / srv_b, "world/level.dat", "SERVER-B-HEALTHY")

        repo = RefreshJournalRepository(layout)
        try:
            reconciler = RefreshStartupReconciler(
                layout, repository=repo, servers_data_dir=servers_root
            )
            first = await reconciler.reconcile()
            second = await reconciler.reconcile()

            # Server A is fenced on both idempotent runs; Server B is NOT fenced
            assert first.fenced_servers == (srv_a,)
            assert second.fenced_servers == (srv_a,)
            fence_a = read_server_recovery_fence(layout, srv_a)
            assert fence_a is not None
            assert fence_a.status == "RECOVERY_REQUIRED"
            assert read_server_recovery_fence(layout, srv_b) is None

            # Server A's candidate trees are ALL preserved (no destructive GC)
            assert (servers_root / srv_a / "world" / "level.dat").read_text(
                encoding="utf-8"
            ) == "SERVER-A-LIVE"
            assert (servers_root / f"{srv_a}.staging" / "world" / "level.dat").read_text(
                encoding="utf-8"
            ) == "SERVER-A-STAGING"
            assert (pre_a / "world" / "level.dat").read_text(encoding="utf-8") == "SERVER-A-PRE"

            # Server A is blocked on start/writes via assert_no_unresolved_refresh
            with pytest.raises(RefreshRecoveryRequiredError) as exc_info:
                await assert_no_unresolved_refresh(srv_a, repository=repo, layout=layout)
            assert exc_info.value.details.get("phase") == "RECOVERY_REQUIRED"

            # Server A is blocked on pre-restore GC
            monkeypatch.setattr(
                "app.modules.backup.application.two_tier_restore.resolve_host_state_layout",
                lambda: layout,
            )
            assert cleanup_pre_restore_backups(srv_a, servers_root / srv_a) == 0
            assert (pre_a / "world" / "level.dat").read_text(encoding="utf-8") == "SERVER-A-PRE"

            # Server B remains completely healthy and startable!
            await assert_no_unresolved_refresh(srv_b, repository=repo, layout=layout)
            assert (servers_root / srv_b / "world" / "level.dat").read_text(
                encoding="utf-8"
            ) == "SERVER-B-HEALTHY"
        finally:
            repo.close()


def _init_git_repo_with_two_commits(
    tmp_path: Path,
    *,
    server_id: str,
) -> tuple[Any, Path, str, str]:
    """Create a host-state layout, bare repo, main worktree, and two lockfile commits."""
    settings = AppSettings(host_state_dir=str(tmp_path / "host-state"))
    layout = ensure_host_state_layout(settings)
    server_root = tmp_path / "server-root"
    server_root.mkdir(parents=True, exist_ok=True)

    repo_base = layout.repo_dir(server_id)
    repo_base.mkdir(parents=True, exist_ok=True)
    repo_git = repo_base / "repo.git"
    subprocess.run(
        ["git", "init", "--bare", "--initial-branch=main", str(repo_git)],
        check=True,
        capture_output=True,
    )

    main_wt = server_root / ".onx" / "worktrees" / MAIN_BRANCH
    main_wt.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", str(repo_git), str(main_wt)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(main_wt), "config", "user.email", "test@onx.local"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(main_wt), "config", "user.name", "ONX Test"],
        check=True,
    )

    lf_v1 = LockfileV21(
        format=2,
        mc="1.20.1",
        loader=LoaderRef(id="paper", version="100"),
        base_overrides={},
        files=(),
    )
    (main_wt / LOCKFILE_RELPATH).write_bytes(dump_lockfile(lf_v1))
    subprocess.run(["git", "-C", str(main_wt), "add", LOCKFILE_RELPATH], check=True)
    subprocess.run(["git", "-C", str(main_wt), "commit", "-m", "v1"], check=True)
    subprocess.run(["git", "-C", str(main_wt), "push", "origin", "main"], check=True)
    sha_v1 = subprocess.run(
        ["git", "-C", str(main_wt), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    lf_v2 = LockfileV21(
        format=2,
        mc="1.21.1",
        loader=LoaderRef(id="paper", version="113"),
        base_overrides={},
        files=(),
    )
    (main_wt / LOCKFILE_RELPATH).write_bytes(dump_lockfile(lf_v2))
    subprocess.run(["git", "-C", str(main_wt), "add", LOCKFILE_RELPATH], check=True)
    subprocess.run(["git", "-C", str(main_wt), "commit", "-m", "v2"], check=True)
    subprocess.run(["git", "-C", str(main_wt), "push", "origin", "main"], check=True)
    sha_v2 = subprocess.run(
        ["git", "-C", str(main_wt), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    # Seed live lockfile and host-state lockfile with v2 before rollback
    LockfileService(layout).write(server_id, lf_v2)
    (server_root / ".onx-manager").mkdir(parents=True, exist_ok=True)
    (server_root / ".onx-manager" / LOCKFILE_RELPATH).write_bytes(dump_lockfile(lf_v2))

    return layout, server_root, sha_v1, sha_v2


@_POSIX_ONLY
def test_cv01_reset_main_ref_and_sync_state_accepts_str_server_root(tmp_path: Path) -> None:
    server_id = f"srv-{uuid.uuid4().hex[:8]}"
    layout, server_root, sha_v1, _sha_v2 = _init_git_repo_with_two_commits(
        tmp_path, server_id=server_id
    )

    # Pass str(server_root) — previously crashed with TypeError on `server_root / ".onx"`.
    _reset_main_ref_and_sync_state(layout, str(server_root), server_id, sha_v1)

    repo_git = layout.repo_dir(server_id) / "repo.git"
    main_head = subprocess.run(
        ["git", "--git-dir", str(repo_git), "rev-parse", "refs/heads/main"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert main_head == sha_v1

    main_wt = server_root / ".onx" / "worktrees" / MAIN_BRANCH
    wt_head = subprocess.run(
        ["git", "-C", str(main_wt), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert wt_head == sha_v1

    host_lf = LockfileService(layout).read(server_id)
    assert host_lf is not None
    assert host_lf.mc == "1.20.1"
    live_lf = parse_lockfile((server_root / ".onx-manager" / LOCKFILE_RELPATH).read_bytes())
    assert live_lf.mc == "1.20.1"


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_cv05_sync_server_metadata_updates_custom_startup_jar_to_server_jar(
    tmp_path: Path,
) -> None:
    settings = AppSettings(host_state_dir=str(tmp_path / "host-state"))
    layout = ensure_host_state_layout(settings)
    server_id = f"srv-{uuid.uuid4().hex[:8]}"
    live_dir = tmp_path / "live"
    live_dir.mkdir(parents=True, exist_ok=True)
    (live_dir / "server.jar").write_bytes(b"PK\x03\x04fakejar")
    (live_dir / ".onx-manager").mkdir(parents=True, exist_ok=True)
    lf = LockfileV21(
        format=2,
        mc="1.21.1",
        loader=LoaderRef(id="fabric", version="0.16.9"),
        base_overrides={},
        files=(),
    )
    (live_dir / ".onx-manager" / LOCKFILE_RELPATH).write_bytes(dump_lockfile(lf))

    async with database.session_factory() as session:
        srv = ServerModel(
            id=server_id,
            name=f"cv05-{server_id}",
            server_type="forge",
            minecraft_version="1.20.1",
            status="stopped",
            root_path=str(live_dir),
            startup_jar="custom-imported.jar",
            launch_config_json=json.dumps(
                {
                    "startup_jar": "custom-imported.jar",
                    "startup_command": [
                        "java",
                        "@user_jvm_args.txt",
                        "@libraries/net/minecraftforge/forge/1.20.1-47.3.0/unix_args.txt",
                        "nogui",
                    ],
                }
            ),
        )
        session.add(srv)
        await session.commit()

    prev = await _sync_server_metadata_from_lockfile(
        layout,
        server_id=server_id,
        live_dir=live_dir,
        target_main_sha=None,
        session_factory=database.session_factory,
    )
    assert prev is not None
    assert prev["startup_jar"] == "custom-imported.jar"

    async with database.session_factory() as session:
        updated = await session.get(ServerModel, server_id)
        assert updated is not None
        assert updated.startup_jar == "server.jar"
        parsed_lc = json.loads(updated.launch_config_json or "{}")
        assert parsed_lc["startup_jar"] == "server.jar"
        assert "startup_command" not in parsed_lc

    # Restoring snapshot restores the original custom startup_jar
    await _restore_server_metadata_snapshot(database.session_factory, server_id, prev)
    async with database.session_factory() as session:
        restored = await session.get(ServerModel, server_id)
        assert restored is not None
        assert restored.startup_jar == "custom-imported.jar"


@_POSIX_ONLY
def test_cv06_clean_export_writes_target_main_sha_into_marker(tmp_path: Path) -> None:
    dest = tmp_path / "export"
    dest.mkdir(parents=True, exist_ok=True)
    sha = "a" * 40
    marker_path = CleanExportService._write_marker(
        dest,
        file_count=5,
        total_bytes=1234,
        export_id="exp-1",
        target_main_sha=sha,
    )
    assert marker_path == dest / EXPORT_MARKER_NAME
    payload = json.loads(marker_path.read_text(encoding="utf-8"))
    assert payload["target_main_sha"] == sha
    assert payload["export_id"] == "exp-1"


@_POSIX_ONLY
def test_cv06_first_live_refresh_superseded_paths_after_merge(tmp_path: Path) -> None:
    live = tmp_path / "live"
    staging = tmp_path / "staging"
    (live / "mods").mkdir(parents=True, exist_ok=True)
    (staging / "mods").mkdir(parents=True, exist_ok=True)
    (live / "mods" / "old-mod.jar").write_bytes(b"old")
    (staging / "mods" / "new-mod.jar").write_bytes(b"new")

    deployed_lf = LockfileV21(
        format=2,
        mc="1.20.1",
        loader=LoaderRef(id="fabric", version="0.16.0"),
        base_overrides={},
        files=(
            LockfileFile(
                path="mods/old-mod.jar",
                sha256="1" * 64,
                size=3,
                optional=False,
                env_server=EnvServer.REQUIRED,
                origin=Origin.USER,
            ),
        ),
    )
    target_lf = LockfileV21(
        format=2,
        mc="1.20.1",
        loader=LoaderRef(id="fabric", version="0.16.0"),
        base_overrides={},
        files=(
            LockfileFile(
                path="mods/new-mod.jar",
                sha256="2" * 64,
                size=3,
                optional=False,
                env_server=EnvServer.REQUIRED,
                origin=Origin.USER,
            ),
        ),
    )
    req = LiveRefreshRequest(
        server_id="srv-merge-orphan",
        live_dir=str(live),
        staging_dir=str(staging),
        export_bytes=3,
        retention_policy="until_health_gate",
        previous_main_sha="a" * 40,
        target_main_sha="b" * 40,
        export_id="exp-merge",
        deployed_lockfile=deployed_lf,
        target_lockfile=target_lf,
    )
    superseded = _compute_upgrade_superseded_paths(live, staging, req)
    assert "mods/old-mod.jar" in superseded


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_cv06_start_server_detects_diverged_live_tree(tmp_path: Path) -> None:
    server_id = f"srv-{uuid.uuid4().hex[:8]}"
    layout, server_root, sha_v1, sha_v2 = _init_git_repo_with_two_commits(
        tmp_path, server_id=server_id
    )

    with patch(
        "app.core.host_state.resolve_host_state_layout",
        return_value=layout,
    ):
        # Live tree deployed at sha_v1 while refs/heads/main is at sha_v2 -> diverged!
        (server_root / EXPORT_MARKER_NAME).write_text(
            json.dumps({"target_main_sha": sha_v1}),
            encoding="utf-8",
        )
        main_sha, deployed_sha = await _resolve_main_and_deployed_shas(server_id, server_root)
        assert main_sha == sha_v2 and deployed_sha == sha_v1 and main_sha != deployed_sha

        # Live tree deployed at sha_v2 matching refs/heads/main -> NOT diverged!
        (server_root / EXPORT_MARKER_NAME).write_text(
            json.dumps({"target_main_sha": sha_v2}),
            encoding="utf-8",
        )
        main_sha, deployed_sha = await _resolve_main_and_deployed_shas(server_id, server_root)
        assert main_sha == deployed_sha == sha_v2


def test_cv07_neoforge_1_20_1_unix_args_unified_across_clean_export_and_loader_ref(
    tmp_path: Path,
) -> None:
    parts_1201 = parse_lec_key("neoforge/1.20.1/1.20.1-47.1.106")
    assert (
        _unix_args_relpath(parts_1201)
        == "libraries/net/minecraftforge/forge/1.20.1-47.1.106/unix_args.txt"
    )

    parts_1211 = parse_lec_key("neoforge/1.21.1/21.1.72")
    assert (
        _unix_args_relpath(parts_1211)
        == "libraries/net/neoforged/neoforge/21.1.72/unix_args.txt"
    )

    # loader_ref discovers NeoForge 1.20.1-* under libraries/net/minecraftforge/forge/
    srv_dir = tmp_path / "neo1201"
    (srv_dir / "libraries" / "net" / "minecraftforge" / "forge" / "1.20.1-47.1.106").mkdir(
        parents=True, exist_ok=True
    )
    derived = derive_loader_ref_from_parts(ServerType.NEOFORGE, "1.20.1", server_root=srv_dir)
    assert derived.id == "neoforge"
    assert derived.version == "1.20.1-47.1.106"


def _make_runtime_layout(tmp_path: Path) -> HostStateLayout:
    return ensure_host_state_layout(AppSettings(host_state_dir=str(tmp_path / "host_state")))


def test_mp15_clean_export_writes_xms_xmx_active_processor_count(tmp_path: Path) -> None:
    layout = _make_runtime_layout(tmp_path)
    svc = CleanExportService(layout)
    dest = tmp_path / "export"
    dest.mkdir()
    lf = LockfileV21(
        format=2,
        mc="1.21.1",
        loader=LoaderRef(id="neoforge", version="21.1.92"),
        base_overrides={},
        files=(),
    )
    req = CleanExportRequest(
        server_id="srv1",
        server_root=tmp_path,
        commit_sha="a" * 40,
        destination=dest,
        lockfile=lf,
        jvm_args="-XX:+UseG1GC",
        memory_min_mb=1024,
        memory_max_mb=4096,
        cpu_cores=4,
    )
    svc._inject_class_d(dest, req)
    jvm_text = (dest / "user_jvm_args.txt").read_text(encoding="utf-8")
    assert "-Xms1024M" in jvm_text
    assert "-Xmx4096M" in jvm_text
    assert "-XX:ActiveProcessorCount=4" in jvm_text
    assert "-XX:+UseG1GC" in jvm_text


def test_cv23_scan_server_tree_prunes_world_dirs_and_supersedes_full_fabric(
    tmp_path: Path,
) -> None:
    root = tmp_path / "srv"
    root.mkdir()
    (root / "server.properties").write_text("server-port=25565\n", encoding="utf-8")
    (root / "world").mkdir()
    (root / "world" / "region.mca").write_bytes(b"x" * 1024)
    (root / "world_nether").mkdir()
    (root / "world_nether" / "big.mca").write_bytes(b"y" * 1024)

    report = scan_server_tree(root, max_total_bytes=256, prune_worlds=True)
    assert report.truncated is False
    assert "world" in report.skipped_dirs
    assert "world_nether" in report.skipped_dirs
    assert all(not f.path.startswith("world") for f in report.files)

    # Full .fabric directory (including .fabric/remappedJars) is superseded
    deployed = LockfileV21(
        format=2,
        mc="1.20.4",
        loader=LoaderRef(id="fabric", version="0.15.11"),
        base_overrides={},
        files=(),
    )
    target = LockfileV21(
        format=2,
        mc="1.21.1",
        loader=LoaderRef(id="fabric", version="0.16.10"),
        base_overrides={},
        files=(),
    )
    req = LiveRefreshRequest(
        server_id="srv1",
        live_dir=root,
        staging_dir=tmp_path / "staging",
        export_bytes=1,
        deployed_lockfile=deployed,
        target_lockfile=target,
        force_full_upgrade_path=True,
    )
    superseded = _compute_upgrade_superseded_paths(root, tmp_path / "staging", req)
    assert ".fabric" in superseded


# --- Rollback swap path ownership (restart must not fence) ---


class TestRollbackSwapPaths:
    def test_rollback_components_owned_for_staging_and_exchange_previous(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        reconciler = _reconciler(env)
        live = env.servers_root / SERVER_ID
        for suffix in (".rollback", ".rollback-prev"):
            owned = live.with_name(live.name + suffix)
            assert reconciler.validate_swap_path(SERVER_ID, owned, field="staging_path") == owned
            # Exchange swaps pass the retained tree as previous_path.
            assert (
                reconciler.validate_swap_path(SERVER_ID, owned, field="previous_path") == owned
            )
            assert (
                reconciler.validate_swap_path(
                    SERVER_ID, owned, field="staging_path", live_root=live
                )
                == owned
            )

    def test_unrelated_components_still_blocked(self, refresh_env: RefreshTestEnv) -> None:
        env = refresh_env
        reconciler = _reconciler(env)
        live = env.servers_root / SERVER_ID
        for bad in (
            live.with_name("other-server.rollback"),
            live.with_name(f"{SERVER_ID}.rollback-evil"),
            live.with_name(f"{SERVER_ID}.rollback-prevx"),
            live.with_name(f"{SERVER_ID}.staging-evil"),
        ):
            with pytest.raises(ValidationError):
                reconciler.validate_swap_path(SERVER_ID, bad, field="staging_path")
        with pytest.raises(ValidationError):
            reconciler.validate_swap_path(
                SERVER_ID,
                live.with_name(f"{SERVER_ID}.rollback") / "nested",
                field="staging_path",
                live_root=live,
            )
        with pytest.raises(ValidationError):
            reconciler.validate_swap_path(
                SERVER_ID,
                live.with_name(f"{SERVER_ID}.rollback"),
                field="live_path",
                live_root=live,
            )

    def test_swap_rollback_journal_restart_does_not_fence(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        rollback_prev = live.with_name(live.name + ".rollback-prev")
        rollback = live.with_name(live.name + ".rollback")
        _write(live, "server.properties", "motd=rolled-back\n")
        _write(rollback_prev, "broken.txt", "broken")
        record = SwapJournalRecord(
            journal_id="swap-rollback-1",
            server_id=SERVER_ID,
            phase=PHASE_SWAP_COMPLETED,
            live_path=str(live),
            staging_path=str(rollback_prev),
            previous_path=str(rollback),
            used_exchange=True,
            operation_kind="rollback",
        )
        journal = DirectorySwapJournal(
            env.layout.journal / SERVER_ID / "swap-rollback.json"
        )
        journal.write(record)

        summary = _reconciler(env).reconcile_sync()

        assert SERVER_ID not in summary.fenced_servers
        assert not (env.layout.journal / SERVER_ID / "recovery-required.json").exists()
        assert not any("RECOVERY_REQUIRED" in err for err in summary.errors)

    def test_short_uuid_rollback_components_accepted_without_live_root(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        reconciler = _reconciler(env)
        full_uuid = "12345678-1234-1234-1234-123456789abc"
        for suffix in (".rollback", ".rollback-prev"):
            owned = env.servers_root / f"survival-12345678{suffix}"
            assert reconciler.validate_swap_path(full_uuid, owned, field="staging_path") == owned
        for bad in (
            env.servers_root / "survival-12345678.rollback-evil",
            env.servers_root / "survival-12345678.rollback.evil",
            env.servers_root / "other-87654321.rollback",
        ):
            with pytest.raises(ValidationError):
                reconciler.validate_swap_path(full_uuid, bad, field="staging_path")


# --- CARRYING recovery with swap journals ---


class TestCarryingRecoveryWithSwapJournals:
    def _refresh_record(
        self,
        env: RefreshTestEnv,
        phase: str,
        *,
        carried: tuple[str, ...] = ("world",),
    ) -> Any:
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        return env.repository.create_sync(
            server_id=SERVER_ID,
            fencing_token=21,
            phase=phase,
            live_path=live,
            staging_path=staging,
            previous_path=live.with_name(live.name + ".prev"),
            carried_entries=list(carried),
        )

    @_POSIX_ONLY
    def test_carrying_with_rolled_back_swap_restores_worlds_then_fail_clean(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        _write(live, "server.properties", "motd=live\n")
        _write(staging, "world/level.dat", "carried-world")
        _write(staging, "world_nether/region/r.0.0.mca", "nether")
        swap_record = TestCrashRecoveryAndJournal._swap_record(
            env, SERVER_ID, PHASE_SWAPPING_OUT_LIVE
        )
        TestCrashRecoveryAndJournal._write_swap_journal(env, swap_record)
        # Carry plan also names the nether world; both sit in staging.
        created = self._refresh_record(env, "CARRYING", carried=("world", "world_nether"))

        summary = _reconciler(env).reconcile_sync()

        stored = env.repository.get_sync(created.journal_id)
        assert stored is not None and stored.phase == "FAILED_CLEAN" and stored.terminal is True
        assert (live / "world" / "level.dat").read_text(encoding="utf-8") == "carried-world"
        assert (live / "world_nether" / "region" / "r.0.0.mca").is_file()
        assert not summary.errors

        repeat = _reconciler(env).reconcile_sync()
        stored_again = env.repository.get_sync(created.journal_id)
        assert stored_again is not None and stored_again.phase == "FAILED_CLEAN"
        assert (live / "world" / "level.dat").is_file()
        assert not repeat.errors

    @_POSIX_ONLY
    def test_swapping_with_carried_entries_and_rolled_back_swap_restores_worlds(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        _write(live, "server.properties", "motd=live\n")
        _write(staging, "world/level.dat", "swapping-world")
        swap_record = TestCrashRecoveryAndJournal._swap_record(
            env, SERVER_ID, PHASE_SWAPPING_OUT_LIVE
        )
        TestCrashRecoveryAndJournal._write_swap_journal(env, swap_record)
        created = self._refresh_record(env, "SWAPPING")

        summary = _reconciler(env).reconcile_sync()

        stored = env.repository.get_sync(created.journal_id)
        assert stored is not None and stored.phase == "FAILED_CLEAN"
        assert (live / "world" / "level.dat").read_text() == "swapping-world"
        assert not summary.errors

    @_POSIX_ONLY
    def test_carrying_with_prepared_unchanged_swap_restores_and_marks_rolled_back(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        _write(live, "server.properties", "motd=live\n")
        _write(staging, "world/level.dat", "prepared-world")
        _write(staging, "new.txt", "new")
        swap_record = TestCrashRecoveryAndJournal._swap_record(env, SERVER_ID, PHASE_PREPARED)
        journal = TestCrashRecoveryAndJournal._write_swap_journal(env, swap_record)
        created = self._refresh_record(env, "CARRYING")

        summary = _reconciler(env).reconcile_sync()

        stored = env.repository.get_sync(created.journal_id)
        assert stored is not None and stored.phase == "FAILED_CLEAN"
        assert (live / "world" / "level.dat").read_text(encoding="utf-8") == "prepared-world"
        recovered_swap = journal.read()
        assert recovered_swap is not None
        assert recovered_swap.phase == PHASE_SWAP_ROLLED_BACK
        assert not summary.errors

        repeat = _reconciler(env).reconcile_sync()
        stored_again = env.repository.get_sync(created.journal_id)
        assert stored_again is not None and stored_again.phase == "FAILED_CLEAN"
        assert (live / "world" / "level.dat").is_file()
        assert not repeat.errors

    @_POSIX_ONLY
    def test_swap_rolled_back_phase_restores_worlds_before_fail_clean(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        _write(live, "server.properties", "motd=live\n")
        _write(staging, "world/level.dat", "rolled-back-world")
        created = self._refresh_record(env, "SWAP_ROLLED_BACK")

        summary = _reconciler(env).reconcile_sync()

        stored = env.repository.get_sync(created.journal_id)
        assert stored is not None and stored.phase == "FAILED_CLEAN"
        assert (live / "world" / "level.dat").read_text() == "rolled-back-world"
        assert not summary.errors

        repeat = _reconciler(env).reconcile_sync()
        assert not repeat.errors
        stored_again = env.repository.get_sync(created.journal_id)
        assert stored_again is not None and stored_again.phase == "FAILED_CLEAN"

    async def test_carrying_with_missing_world_stays_blocked(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        from app.modules.versioning.infrastructure.refresh_journal import (
            RefreshRecoveryRequiredError,
        )

        env = refresh_env
        live = env.servers_root / SERVER_ID
        staging = env.servers_root / STAGING_NAME
        _write(live, "server.properties", "motd=live\n")
        _write(staging, "new.txt", "new")
        swap_record = TestCrashRecoveryAndJournal._swap_record(env, SERVER_ID, PHASE_PREPARED)
        journal = TestCrashRecoveryAndJournal._write_swap_journal(env, swap_record)
        created = self._refresh_record(env, "CARRYING")

        summary = await _reconciler(env).reconcile()

        stored = env.repository.get_sync(created.journal_id)
        assert stored is not None and stored.phase == "ROLLBACK_REQUIRED"
        assert stored.terminal is False
        assert not (live / "world").exists()
        assert summary.errors
        recovered_swap = journal.read()
        assert recovered_swap is not None and recovered_swap.phase == PHASE_PREPARED

        repeat = await _reconciler(env).reconcile()
        stored_again = env.repository.get_sync(created.journal_id)
        assert stored_again is not None and stored_again.phase == "ROLLBACK_REQUIRED"
        _ = repeat
        with pytest.raises(RefreshRecoveryRequiredError):
            await assert_no_unresolved_refresh(SERVER_ID, repository=env.repository)


# --- Triad rollback keeps broken upgrade files out of the restored tree ---


class TestTriadRollbackSwapPreviousTree:
    def _setup(self, env: RefreshTestEnv) -> tuple[Path, Path, RefreshJournalRecord]:
        live = env.servers_root / SERVER_ID
        previous = env.servers_root / f"{SERVER_ID}.prev"
        _write(previous, "server.properties", "motd=previous\n")
        _write(previous, "config/app.yml", "app: previous\n")
        _write(live, "server.properties", "motd=broken\n")
        _write(live, "config/app.yml", "app: broken\n")
        _write(live, "config/broken.yml", "broken: true\n")
        _write(live, "mods/new-broken.jar", "broken-jar")
        _write(live, "world/level.dat", "live-world")
        _write(live, "whitelist.json", '["alice"]')
        _write(live, "ops.json", '["alice"]')
        _write(live, "custom-notes.txt", "local-notes")
        journal = RefreshJournalRecord(
            journal_id="rb-swap-1",
            server_id=SERVER_ID,
            fencing_token=1,
            phase="CARRIED",
            live_path=str(live),
            staging_path=str(env.servers_root / STAGING_NAME),
            previous_path=str(previous),
            carried_entries=("world",),
            previous_main_sha=PREV_SHA,
            target_main_sha=TARGET_SHA,
        )
        return live, previous, journal

    def _service(self, env: RefreshTestEnv) -> TriadRollbackService:
        return TriadRollbackService(
            env.layout,
            repository=env.repository,
            servers_data_dir=env.servers_root,
        )

    def test_broken_jar_and_config_excluded_planned_and_ce_present_at_swap_and_after(
        self, refresh_env: RefreshTestEnv, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.versioning.application import refresh_orchestrator as orch_mod

        env = refresh_env
        live, previous, journal = self._setup(env)
        real_swap = orch_mod.swap_directories
        captured: dict[str, list[str]] = {}

        def _spy(live_dir: Any, staging_dir: Any, swap_journal: Any, **kwargs: Any) -> Any:
            captured["live"] = sorted(
                p.relative_to(live_dir).as_posix()
                for p in Path(live_dir).rglob("*")
                if p.is_file()
            )
            captured["staging"] = sorted(
                p.relative_to(staging_dir).as_posix()
                for p in Path(staging_dir).rglob("*")
                if p.is_file()
            )
            return real_swap(live_dir, staging_dir, swap_journal, **kwargs)

        monkeypatch.setattr(orch_mod, "swap_directories", _spy)
        self._service(env)._swap_previous_tree(SERVER_ID, journal, live, previous, 1)

        # At swap time the staged (previous) tree already carries the planned
        # world plus Class-C/E local files, and nothing broken.
        assert "world/level.dat" in captured["staging"]
        assert "whitelist.json" in captured["staging"]
        assert "ops.json" in captured["staging"]
        assert "custom-notes.txt" in captured["staging"]
        assert "mods/new-broken.jar" not in captured["staging"]
        assert "config/broken.yml" not in captured["staging"]
        assert "mods/new-broken.jar" in captured["live"]

        assert (live / "server.properties").read_text(encoding="utf-8") == "motd=previous\n"
        assert (live / "config" / "app.yml").read_text(encoding="utf-8") == "app: previous\n"
        assert (live / "world" / "level.dat").read_text(encoding="utf-8") == "live-world"
        assert (live / "whitelist.json").is_file()
        assert (live / "ops.json").is_file()
        assert (live / "custom-notes.txt").read_text(encoding="utf-8") == "local-notes"
        assert not (live / "mods" / "new-broken.jar").exists()
        assert not (live / "config" / "broken.yml").exists()

    def test_swap_failure_restores_live_tree(self, refresh_env: RefreshTestEnv) -> None:
        from app.modules.versioning.application import refresh_orchestrator as orch_mod

        env = refresh_env
        live, previous, journal = self._setup(env)

        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise OSError("swap boom")

        with (
            patch.object(orch_mod, "swap_directories", side_effect=_boom),
            pytest.raises(OSError, match="swap boom"),
        ):
            self._service(env)._swap_previous_tree(SERVER_ID, journal, live, previous, 1)

        assert (live / "server.properties").read_text(encoding="utf-8") == "motd=broken\n"
        assert (live / "world" / "level.dat").read_text(encoding="utf-8") == "live-world"
        assert (live / "whitelist.json").is_file()
        assert (live / "ops.json").is_file()
        assert (live / "mods" / "new-broken.jar").exists()
        assert (previous / "server.properties").read_text(encoding="utf-8") == "motd=previous\n"
        assert not os.path.lexists(live.with_name(live.name + ".rollback-prev"))

    def test_nested_planned_carried_dir_creates_missing_parent_in_previous(
        self, refresh_env: RefreshTestEnv
    ) -> None:
        env = refresh_env
        live, previous, base_journal = self._setup(env)
        _write(live, "plugins/CustomData/state.dat", "plugin-state")
        journal = RefreshJournalRecord(
            journal_id=base_journal.journal_id,
            server_id=base_journal.server_id,
            fencing_token=base_journal.fencing_token,
            phase=base_journal.phase,
            live_path=base_journal.live_path,
            staging_path=base_journal.staging_path,
            previous_path=base_journal.previous_path,
            carried_entries=("world", "plugins/CustomData"),
            previous_main_sha=base_journal.previous_main_sha,
            target_main_sha=base_journal.target_main_sha,
        )
        assert not (previous / "plugins").exists()

        self._service(env)._swap_previous_tree(SERVER_ID, journal, live, previous, 1)

        assert (live / "plugins" / "CustomData" / "state.dat").read_text(
            encoding="utf-8"
        ) == "plugin-state"
        assert not (live / "mods" / "new-broken.jar").exists()
