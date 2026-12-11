"""Consolidated versioning tests for commits, CAS, lockfiles, scanning, export, and secrets.

Sections:
1. Git Runner, Git Repository, Save-Commit & Save-Commit API
2. HEAD CAS Concurrency, Repository CAS & Repo Lease Fencing
3. Lockfile v2.1, Lockfile Service, Artifact CAS & Roundtrip, Manifest
4. Server Tree Scanner (POSIX & Windows) & Clean Export (POSIX & non-POSIX Windows CI)
5. Baseline Adoption
6. Secret Scanner, Secret Properties & Class-C Vault
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import contextlib
import copy
import errno
import hashlib
import inspect
import io
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import time
import types
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import create_engine, event, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, sessionmaker

import app.modules.versioning.application.lockfile_service as lockfile_service_mod
import app.modules.versioning.infrastructure.artifact_cas as cas_module
import app.modules.versioning.infrastructure.fs_atomic as fs_atomic_mod
import app.modules.versioning.infrastructure.git_runner as git_runner_mod
import app.modules.versioning.infrastructure.server_tree_scanner as scanner_mod
from app.core.allowlist import SymlinkEscapeError
from app.core.config import AppSettings
from app.core.exceptions import (
    BranchProtectedError,
    CasBlobNotFoundError,
    CasContainmentError,
    CasCorruptionError,
    CaseCollisionError,
    CasInvalidDigestError,
    CasInvalidSourceError,
    CasUnsupportedPlatformError,
    CasWriteError,
    ConflictError,
    FencingTokenMismatchError,
    GitCommandError,
    GitConfigurationError,
    GitError,
    GitRefValidationError,
    GitRemoteUrlError,
    GitRepositoryStateError,
    GitTimeoutError,
    GitUnavailableError,
    GitUnsupportedPlatformError,
    InsufficientStorageError,
    InvalidValueError,
    LecMissingError,
    LockfileFormatError,
    LockfileInvalidError,
    MasterKekInvalidError,
    MasterKekMissingError,
    MasterKekVersionMismatchError,
    OversizedGitTrackedFileError,
    SecretFileInGitForbiddenError,
    SecurityPermissionError,
    ServerModeVersioningDisabledError,
    ValidationError,
)
from app.core.host_state import (
    HostStateContainmentError,
    HostStateLayout,
    ensure_host_state_layout,
    resolve_host_state_layout,
)
from app.core.persistence.base import Base
from app.core.persistence.db import database
from app.core.persistence.unit_of_work import UnitOfWork
from app.modules.server.application.lifecycle_lock import ServerLifecycleLeaseManager
from app.modules.server.application.read_models import is_secret_property_key
from app.modules.server.domain.aggregate import (
    Server,
    ServerDeployment,
    ServerId,
    ServerMode,
    ServerType,
)
from app.modules.server.domain.repository import ServerRepository
from app.modules.server.domain.value_objects import (
    JavaArguments,
    MemoryAllocation,
    PortNumber,
    ServerProperties,
)
from app.modules.server.infrastructure.models import ServerModel
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import MinecraftVersion
from app.modules.versioning.application.baseline_adoption import (
    BaselineAdoptionResult,
    ensure_simple_baseline_lockfile,
)
from app.modules.versioning.application.commands.create_branch import (
    CreateBranchCommand,
    CreateBranchHandler,
)
from app.modules.versioning.application.commands.create_commit import (
    CreateCommitCommand,
    CreateCommitHandler,
)
from app.modules.versioning.application.commands.discard_test import (
    DiscardTestCommand,
    DiscardTestHandler,
)
from app.modules.versioning.application.commands.merge_commits import (
    MergeCommitsCommand,
    MergeCommitsHandler,
)
from app.modules.versioning.application.lockfile_service import (
    MAX_LOCKFILE_BYTES,
    LockfileService,
    LockfileServiceError,
)
from app.modules.versioning.application.queries.get_commit_history import (
    GetCommitHistoryHandler,
    GetCommitHistoryQuery,
)
from app.modules.versioning.application.queries.get_server_branches import (
    GetServerBranchesHandler,
    GetServerBranchesQuery,
)
from app.modules.versioning.application.queries.get_test_status import (
    GetTestStatusHandler,
    GetTestStatusQuery,
)
from app.modules.versioning.application.refresh_orchestrator import (
    RETENTION_UNTIL_CONFIRM,
    RETENTION_UNTIL_HEALTH_GATE,
    parse_retention_policy,
)
from app.modules.versioning.application.refresh_recovery import RefreshStartupReconciler
from app.modules.versioning.application.repo_lease import (
    RepoLeaseManager,
    RepoLeaseTimeoutError,
    RepoLeaseToken,
)
from app.modules.versioning.domain.entities import (
    ServerBranch,
    ServerCommit,
    ServerTestRun,
    ServerWorldSnapshot,
)
from app.modules.versioning.domain.lockfile import (
    EnvServer,
    LecRef,
    LoaderRef,
    LockfileFile,
    LockfileV21,
    ModpackRef,
    Origin,
    dump_lockfile,
    parse_lec_key,
    parse_lockfile,
)
from app.modules.versioning.domain.repository import VersioningRepository
from app.modules.versioning.domain.value_objects import (
    BranchStatus,
    CommitManifest,
    TestRunStatus,
)
from app.modules.versioning.infrastructure import runtime_adapters
from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas
from app.modules.versioning.infrastructure.class_c_snapshot import (
    BLOBS_DIRNAME,
    CHUNK_SIZE,
    COMPLETE_MARKER_NAME,
    FORMAT_VERSION,
    MANIFEST_FILENAME,
    ClassCReconcileSummary,
    ClassCSnapshotService,
    chunk_aad,
    dek_wrap_aad,
    derive_chunk_nonce,
)
from app.modules.versioning.infrastructure.clean_export import (
    EXPORT_MARKER_NAME,
    CleanExportRequest,
    CleanExportResult,
    CleanExportService,
)
from app.modules.versioning.infrastructure.fs_atomic import atomic_write_private
from app.modules.versioning.infrastructure.git_branches import GitBranchService
from app.modules.versioning.infrastructure.git_repository import (
    GITATTRIBUTES_RELPATH,
    LOCKFILE_RELPATH,
    MAIN_BRANCH,
    MAX_GIT_TRACKED_FILE_BYTES,
    PANEL_GITATTRIBUTES_CONTENT,
    GitRepositoryService,
)
from app.modules.versioning.infrastructure.git_runner import (
    GIT_HARDENING_OVERRIDES,
    GitResult,
    GitRunner,
    validate_remote_url,
)
from app.modules.versioning.infrastructure.git_save_commit import (
    GitSaveCommitService,
    _validate_structured,
)
from app.modules.versioning.infrastructure.manifest_builder import ManifestBuilder
from app.modules.versioning.infrastructure.models import (
    ServerBranchModel,
    ServerCommitModel,
    ServerSecretModel,
)
from app.modules.versioning.infrastructure.repository import SQLVersioningRepository
from app.modules.versioning.infrastructure.runtime_adapters import CleanExportStageAdapter
from app.modules.versioning.infrastructure.secret_scanner import assert_no_secrets, scan_bytes
from app.modules.versioning.infrastructure.server_secret_vault import (
    ServerSecretVault,
    extract_secret_from_bytes,
    normalize_key_name,
)
from app.modules.versioning.infrastructure.server_tree_scanner import (
    ScannedFile,
    ScanReport,
    scan_server_tree,
)
from app.modules.versioning.infrastructure.storage_probe import StorageCapabilityProbe
from app.modules.versioning.infrastructure.test_runner import TestExecutionRunner
from app.modules.versioning.infrastructure.vault_crypto import MasterKek, load_master_kek
from tests.helpers import open_test_client, seed_admin_header, seed_server, seed_system_state

# ---------------------------------------------------------------------------
# Shared markers & helpers
# ---------------------------------------------------------------------------

POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix",
    reason=(
        "POSIX-only Advanced-mode Git/CAS/vault/symlink/permission contract; "
        "Windows = Simple-only"
    ),
)

SAMPLE_SHA256 = "a" * 64
SAMPLE_SHA512 = "b" * 128
SAMPLE_SHA1 = "c" * 40
PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"png-payload"

PATCH_REFLINK = (
    "app.modules.versioning.infrastructure.storage_probe.StorageCapabilityProbe"
    ".assert_supports_reflink"
)
PATCH_DRIVER = (
    "app.modules.versioning.infrastructure.btrfs_zfs_driver.BtrfsZfsSnapshotDriver"
    ".create_snapshot"
)


def _make_lockfile(
    *files: LockfileFile,
    lec: LecRef | None = None,
    loader: LoaderRef | None = None,
    mc: str = "1.20.4",
) -> LockfileV21:
    return LockfileV21(
        format=2,
        mc=mc,
        loader=loader or LoaderRef(id="paper", version="499"),
        base_overrides={},
        files=tuple(files),
        lec=lec,
    )


def _write_file(root: Path, relpath: str, data: str | bytes) -> None:
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)


def _make_layout(tmp_path: Path, *, ensure: bool = True) -> HostStateLayout:
    settings = AppSettings(
        host_state_dir=str(tmp_path / "host-state"),
        servers_data_dir=str(tmp_path / "servers"),
    )
    if ensure:
        return ensure_host_state_layout(settings)
    return resolve_host_state_layout(settings)


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git_dir_cmd(repo_git: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "--git-dir", str(repo_git), *args],
        capture_output=True,
        check=True,
        env=_git_env(),
        text=True,
    )


def _git_dir_bytes(repo_git: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "--git-dir", str(repo_git), *args],
        capture_output=True,
        check=True,
        env=_git_env(),
    ).stdout


def _worktree_git(worktree: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(worktree), *args],
        capture_output=True,
        check=True,
        env=_git_env(),
        text=True,
    )


def _git_head(worktree: Path) -> str:
    return _worktree_git(worktree, "rev-parse", "HEAD").stdout.strip()


def _create_wal_sqlite_engine(db_file: Path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file.as_posix()}",
        connect_args={"timeout": 30.0, "check_same_thread": False},
    )

    @event.listens_for(engine.sync_engine, "connect")
    def set_sqlite_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.execute("PRAGMA synchronous=NORMAL")
        except Exception:
            pass
        finally:
            cursor.close()

    return engine


@contextlib.contextmanager
def _sync_engine_for_isolated_db() -> Iterator[tuple[Any, sessionmaker[Session]]]:
    """Bind a sync SQLAlchemy engine to the autouse per-test isolated SQLite DB."""
    sync_url = database.engine.url.set(drivername="sqlite")
    engine = create_engine(
        sync_url,
        connect_args={"check_same_thread": False, "timeout": 30.0},
    )
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield engine, factory
    finally:
        engine.dispose()


# ===========================================================================
# SECTION 1: Git Runner, Git Repository, Save-Commit & Save-Commit API
# ===========================================================================


class TestGitRunner:
    """Hardened native Git runner contract, isolation, and validation."""

    @staticmethod
    def _runner(tmp_path: Path, **kwargs: Any) -> GitRunner:
        repo = tmp_path / "repo"
        repo.mkdir(exist_ok=True)
        return GitRunner(repo_path=repo, config_path=tmp_path / "gitconfig", **kwargs)

    @staticmethod
    def _capture_run(
        monkeypatch: pytest.MonkeyPatch,
        *,
        returncode: int = 0,
        stdout: str = "",
        stderr: str = "",
    ) -> list[tuple[list[str], dict[str, object]]]:
        calls: list[tuple[list[str], dict[str, object]]] = []

        def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

        monkeypatch.setattr(git_runner_mod.subprocess, "run", fake_run)
        return calls

    @POSIX_ONLY
    def test_hardening_overrides_are_exact_and_precede_subcommand(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runner = self._runner(tmp_path)
        calls = self._capture_run(monkeypatch)

        runner.run("status", "--porcelain")

        expected = ["git"]
        for key, value in GIT_HARDENING_OVERRIDES:
            expected.extend(["-c", f"{key}={value}"])
        expected.extend(["status", "--porcelain"])
        argv, kwargs = calls[0]
        assert argv == expected
        assert kwargs["shell"] is False
        assert kwargs["cwd"] == str(runner.repo_path)

    @POSIX_ONLY
    def test_stdin_is_closed_unless_input_is_supplied(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runner = self._runner(tmp_path)
        calls = self._capture_run(monkeypatch)

        runner.run("status")
        assert calls[0][1]["stdin"] is subprocess.DEVNULL
        assert "input" not in calls[0][1]

        runner.run("commit", "-F", "-", input_text="message\n")
        assert calls[1][1]["input"] == "message\n"
        assert "stdin" not in calls[1][1]

    @POSIX_ONLY
    def test_environment_is_isolated(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runner = self._runner(
            tmp_path,
            env={
                "HOME": str(tmp_path),
                "PATH": os.environ.get("PATH", ""),
                "GIT_DIR": "/tmp/poison",
                "GIT_WORK_TREE": "/tmp/poison",
                "GIT_CONFIG_GLOBAL": "/tmp/poison",
                "GIT_ASKPASS": "/tmp/poison",
                "SSH_ASKPASS": "/tmp/poison",
            },
        )
        calls = self._capture_run(monkeypatch)

        runner.run("status")

        env = calls[0][1]["env"]
        assert isinstance(env, dict)
        assert env["GIT_CONFIG_GLOBAL"] == str(runner.config_path)
        assert env["GIT_CONFIG_NOSYSTEM"] == "1"
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert env["GIT_ATTR_NOSYSTEM"] == "1"
        assert env["GIT_PAGER"] == "cat"
        assert env["GIT_EDITOR"] == "true"
        assert env["LC_ALL"] == "C"
        for poisoned in ("GIT_DIR", "GIT_WORK_TREE", "GIT_ASKPASS", "SSH_ASKPASS"):
            assert poisoned not in env

    @POSIX_ONLY
    def test_isolated_config_is_private_and_minimal(self, tmp_path: Path) -> None:
        runner = self._runner(tmp_path)
        runner.run("status", check=False)

        content = runner.config_path.read_text(encoding="utf-8")
        assert content.count("directory =") == 1
        assert f'directory = "{runner.repo_path}"' in content
        assert "defaultBranch = main" in content
        assert "filemode = true" in content
        assert "gpgsign = false" in content
        assert "name = ONX Manager" in content
        assert "email = onx-manager@localhost" in content
        assert stat.S_IMODE(runner.config_path.stat().st_mode) == 0o600

    @POSIX_ONLY
    def test_isolated_config_is_reused_without_rewrite(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runner = self._runner(tmp_path)
        self._capture_run(monkeypatch)
        writes: list[Path] = []
        original = git_runner_mod.atomic_write_private

        def counting_write(dst: str | Path, content: str | bytes, **kwargs: Any) -> int:
            writes.append(Path(dst))
            return original(dst, content, **kwargs)

        monkeypatch.setattr(git_runner_mod, "atomic_write_private", counting_write)

        runner.run("status")
        runner.run("status")

        assert writes == [runner.config_path]

    @POSIX_ONLY
    def test_config_symlink_is_rejected(self, tmp_path: Path) -> None:
        runner = self._runner(tmp_path)
        target = tmp_path / "target"
        target.write_text("not a config", encoding="utf-8")
        runner.config_path.symlink_to(target)

        with pytest.raises(GitConfigurationError, match="symlink") as exc_info:
            runner.run("status", check=False)
        assert exc_info.value.http_status == 500

    @POSIX_ONLY
    def test_config_parent_must_exist(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()

        with pytest.raises(GitConfigurationError, match="parent") as exc_info:
            GitRunner(repo_path=repo, config_path=tmp_path / "missing" / "gitconfig")
        assert exc_info.value.http_status == 500

    @POSIX_ONLY
    def test_non_zero_exit_raises_typed_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runner = self._runner(tmp_path)
        self._capture_run(monkeypatch, returncode=128, stderr="fatal: bad revision")

        with pytest.raises(GitCommandError) as exc_info:
            runner.run("rev-parse", "HEAD")

        error = exc_info.value
        assert error.code == "GIT_COMMAND_FAILED"
        assert error.http_status == 500
        assert error.returncode == 128
        assert "fatal: bad revision" in error.stderr
        assert error.details["returncode"] == 128
        assert "rev-parse" in error.details["command"]

    @POSIX_ONLY
    def test_check_false_returns_result(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runner = self._runner(tmp_path)
        self._capture_run(monkeypatch, returncode=1, stdout="out", stderr="err")

        result = runner.run("status", check=False)

        assert result == GitResult(argv=result.argv, returncode=1, stdout="out", stderr="err")
        assert result.ok is False

    @POSIX_ONLY
    def test_timeout_raises_typed_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runner = self._runner(tmp_path)

        def timeout_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"], stderr=b"partial")

        monkeypatch.setattr(git_runner_mod.subprocess, "run", timeout_run)

        with pytest.raises(GitTimeoutError) as exc_info:
            runner.run("status", timeout=1.5)

        error = exc_info.value
        assert error.code == "GIT_TIMEOUT"
        assert error.http_status == 504
        assert error.retryable is True
        assert error.timeout_seconds == 1.5
        assert error.stderr == "partial"

    @POSIX_ONLY
    def test_missing_executable_raises_unavailable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runner = self._runner(tmp_path)

        def missing_run(_argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            raise FileNotFoundError(2, "No such file or directory", "git")

        monkeypatch.setattr(git_runner_mod.subprocess, "run", missing_run)

        with pytest.raises(GitUnavailableError) as exc_info:
            runner.run("status")

        assert exc_info.value.code == "GIT_UNAVAILABLE"
        assert exc_info.value.http_status == 503
        assert exc_info.value.retryable is True

    @POSIX_ONLY
    def test_missing_working_directory_is_rejected_before_invocation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runner = self._runner(tmp_path)
        called = False

        def unexpected_run(_argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal called
            called = True
            raise AssertionError("subprocess.run must not be called")

        monkeypatch.setattr(git_runner_mod.subprocess, "run", unexpected_run)

        with pytest.raises(GitCommandError, match="working directory"):
            runner.run("status", cwd=tmp_path / "missing")
        assert called is False

    @POSIX_ONLY
    def test_relative_working_directory_is_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runner = self._runner(tmp_path)
        self._capture_run(monkeypatch)

        with pytest.raises(GitCommandError, match="absolute"):
            runner.run("status", cwd="relative")

    @POSIX_ONLY
    def test_subcommand_must_not_begin_with_dash(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runner = self._runner(tmp_path)
        called = False

        def unexpected_run(_argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal called
            called = True
            raise AssertionError("subprocess.run must not be called")

        monkeypatch.setattr(git_runner_mod.subprocess, "run", unexpected_run)

        with pytest.raises(GitError, match="subcommand"):
            runner.run("--version")
        assert called is False

    @POSIX_ONLY
    def test_nul_argument_is_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runner = self._runner(tmp_path)
        self._capture_run(monkeypatch)

        with pytest.raises(GitError, match="NUL"):
            runner.run("status", "bad\x00arg")

    def test_platform_guard_rejects_non_posix(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()

        with pytest.raises(GitUnsupportedPlatformError) as exc_info:
            GitRunner(repo_path=repo, config_path=tmp_path / "gitconfig", platform_name="nt")
        assert exc_info.value.code == "GIT_UNSUPPORTED_PLATFORM"
        assert exc_info.value.http_status == 501

    @POSIX_ONLY
    def test_real_git_init_commit_and_panel_identity(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        runner = GitRunner(repo_path=repo, config_path=tmp_path / "gitconfig")

        runner.run("init", "-q")
        assert runner.run("symbolic-ref", "--short", "HEAD").stdout.strip() == "main"

        (repo / "hello.txt").write_text("hello\n", encoding="utf-8")
        runner.run("add", "hello.txt")
        runner.run("commit", "-q", "-m", "initial")

        log = runner.run("log", "-1", "--format=%an <%ae>|%s").stdout.strip()
        assert log == "ONX Manager <onx-manager@localhost>|initial"

    @POSIX_ONLY
    @pytest.mark.parametrize("name", ["main", "feature/x", "release-1.0", "a.b_c-d"])
    def test_validate_branch_name_accepts_valid_names(self, tmp_path: Path, name: str) -> None:
        runner = self._runner(tmp_path)
        assert runner.validate_branch_name(name) == name

    @POSIX_ONLY
    @pytest.mark.parametrize(
        "name",
        [
            "",
            "-evil",
            "bad name",
            "a..b",
            "a~1",
            "a^",
            "a:",
            "a\\b",
            "a.lock",
            ".hidden",
            "a/",
            "/a",
            "a//b",
            "a.",
            "HEAD",
            "@{-1}",
            "a@{b",
            "refs/heads/x",
        ],
    )
    def test_validate_branch_name_rejects_invalid_names(self, tmp_path: Path, name: str) -> None:
        runner = self._runner(tmp_path)
        with pytest.raises(GitRefValidationError) as exc_info:
            runner.validate_branch_name(name)
        assert exc_info.value.code == "GIT_REF_INVALID"
        assert exc_info.value.http_status == 422

    @POSIX_ONLY
    def test_validate_branch_name_rejects_leading_dash_before_git(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runner = self._runner(tmp_path)
        called = False

        def unexpected_run(_argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal called
            called = True
            raise AssertionError("subprocess.run must not be called")

        monkeypatch.setattr(git_runner_mod.subprocess, "run", unexpected_run)

        with pytest.raises(GitRefValidationError, match="begin"):
            runner.validate_branch_name("-evil")
        assert called is False

    @pytest.mark.parametrize(
        "url",
        [
            "https://github.com/owner/repo",
            "https://github.com/owner/repo.git",
            "https://github.com/owner-name/repo_name.js",
            "ssh://git@github.com/owner/repo",
            "ssh://git@github.com/owner/repo.git",
        ],
    )
    def test_validate_remote_url_accepts_approved_forms(self, url: str) -> None:
        assert validate_remote_url(url) == url

    @pytest.mark.parametrize(
        "url",
        [
            "",
            "http://github.com/owner/repo",
            "https://gitlab.com/owner/repo",
            "https://github.com/owner",
            "https://github.com/owner/repo/extra",
            "https://user:pass@github.com/owner/repo",
            "https://github.com/owner/repo\n",
            "https://github.com/owner/repo ",
            "ssh://git@github.com:22/owner/repo",
            "file:///tmp/repo",
            "ext::sh -c whoami",
            "fd::3",
            "ssh://git@github.com/owner/..",
            "https://github.com/-owner/repo",
        ],
    )
    def test_validate_remote_url_rejects_invalid_forms(self, url: str) -> None:
        with pytest.raises(GitRemoteUrlError) as exc_info:
            validate_remote_url(url)
        assert exc_info.value.code == "GIT_REMOTE_URL_INVALID"
        assert exc_info.value.http_status == 422

    @pytest.mark.parametrize("token", ["ext::", "fd::", "file::"])
    def test_validate_remote_url_rejects_forbidden_protocol_tokens(self, token: str) -> None:
        with pytest.raises(GitRemoteUrlError, match="protocol token"):
            validate_remote_url(f"https://github.com/owner/repo{token}x")


@POSIX_ONLY
class TestGitRepository:
    """Native Git repository initialization, worktree setup, and containment."""

    @staticmethod
    def _repo_lockfile() -> LockfileV21:
        return _make_lockfile(
            LockfileFile(
                path="plugins/sample.jar",
                sha256=SAMPLE_SHA256,
                size=3,
                optional=False,
                env_server=EnvServer.REQUIRED,
                origin=Origin.USER,
            )
        )

    @pytest.fixture
    def layout_and_root(self, tmp_path: Path) -> tuple[HostStateLayout, Path]:
        layout = _make_layout(tmp_path)
        root = tmp_path / "servers" / "srv-1"
        root.mkdir(parents=True)
        return layout, root

    @staticmethod
    def _populate_server(root: Path) -> None:
        _write_file(
            root,
            "server.properties",
            "#Minecraft server properties\r\n"
            "#Fri Nov 13 00:00:00 UTC 2026\r\n"
            "motd=Hello\r\n"
            "max-players=20\r\n"
            "server-port=25565\r\n"
            "rcon.password=secret\r\n"
            "management-server-token=secret\r\n"
            "online-mode=true\r\n",
        )
        _write_file(root, "config/app.yml", "enabled: true\r\n")
        _write_file(root, "plugins/sample/config.yml", "key: value\r\n")
        _write_file(root, "server-icon.png", PNG_BYTES)
        _write_file(root, "server.jar", b"class-a-jar-bytes")
        _write_file(root, "plugins/sample.jar", b"class-a-jar-bytes")
        _write_file(root, "ops.json", b"[]")
        _write_file(root, "whitelist.json", b"[]")
        _write_file(root, "world/level.dat", b"class-e-world")
        _write_file(root, "eula.txt", b"eula=true\n")
        _write_file(root, ".gitattributes", "* filter=evil\n")
        _write_file(root, "logs/latest.log", b"class-e-log")
        _write_file(root, ".onx/tests/legacy.txt", b"legacy-panel-data")
        _write_file(root, LOCKFILE_RELPATH, b'{"format":1}\n')

    def test_initialize_creates_external_repo_main_commit_and_worktree(
        self, layout_and_root: tuple[HostStateLayout, Path]
    ) -> None:
        layout, root = layout_and_root
        self._populate_server(root)
        lockfile = self._repo_lockfile()

        result = GitRepositoryService(layout).initialize("srv-1", root, lockfile)

        repo_git = layout.repos / "srv-1" / "repo.git"
        assert result.status == "created"
        assert result.repo_path == repo_git
        assert result.config_path == layout.repos / "srv-1" / "gitconfig"
        assert result.worktree_path == root / ".onx" / "worktrees" / MAIN_BRANCH
        assert result.file_count == 6
        assert len(result.main_sha) == 40

        with pytest.raises(ValueError):
            result.repo_path.relative_to(root)
        assert not (root / ".git").exists()

        assert _git_dir_cmd(repo_git, "rev-parse", "--is-bare-repository").stdout.strip() == "true"
        assert (
            _git_dir_cmd(repo_git, "rev-parse", f"refs/heads/{MAIN_BRANCH}").stdout.strip()
            == result.main_sha
        )

        expected_paths = [
            GITATTRIBUTES_RELPATH,
            "config/app.yml",
            LOCKFILE_RELPATH,
            "plugins/sample/config.yml",
            "server-icon.png",
            "server.properties",
        ]
        assert (
            _git_dir_cmd(repo_git, "ls-tree", "-r", "--name-only", MAIN_BRANCH).stdout.splitlines()
            == expected_paths
        )

        committed_props = _git_dir_cmd(repo_git, "show", f"{MAIN_BRANCH}:server.properties").stdout
        assert committed_props == "max-players=20\nmotd=Hello\nonline-mode=true\n"
        assert (
            _git_dir_cmd(repo_git, "show", f"{MAIN_BRANCH}:config/app.yml").stdout
            == "enabled: true\n"
        )
        assert (
            _git_dir_cmd(repo_git, "show", f"{MAIN_BRANCH}:{GITATTRIBUTES_RELPATH}").stdout.encode(
                "utf-8"
            )
            == PANEL_GITATTRIBUTES_CONTENT
        )
        assert _git_dir_cmd(repo_git, "show", f"{MAIN_BRANCH}:{LOCKFILE_RELPATH}").stdout.encode(
            "utf-8"
        ) == dump_lockfile(lockfile)
        assert _git_dir_bytes(repo_git, "show", f"{MAIN_BRANCH}:server-icon.png") == PNG_BYTES

        assert (result.worktree_path / ".git").is_file()
        assert (result.worktree_path / ".git").read_text(encoding="utf-8").startswith("gitdir: ")
        assert (
            _worktree_git(result.worktree_path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
            == MAIN_BRANCH
        )
        assert _worktree_git(result.worktree_path, "status", "--porcelain").stdout == ""
        assert (result.worktree_path / "server.properties").read_text(encoding="utf-8") == (
            "max-players=20\nmotd=Hello\nonline-mode=true\n"
        )
        assert (result.worktree_path / "config/app.yml").read_text(encoding="utf-8") == (
            "enabled: true\n"
        )
        assert (result.worktree_path / ".gitattributes").read_bytes() == PANEL_GITATTRIBUTES_CONTENT
        assert (result.worktree_path / "server-icon.png").read_bytes() == PNG_BYTES
        for excluded in ("server.jar", "plugins/sample.jar", "ops.json", "world", "eula.txt"):
            assert not (result.worktree_path / excluded).exists()

        assert stat.S_IMODE((layout.repos / "srv-1").stat().st_mode) == 0o700
        assert stat.S_IMODE(result.config_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(repo_git.stat().st_mode) == 0o700

    def test_initialize_works_with_only_lockfile_and_gitattributes(
        self, layout_and_root: tuple[HostStateLayout, Path]
    ) -> None:
        layout, root = layout_and_root

        result = GitRepositoryService(layout).initialize("srv-1", root, self._repo_lockfile())

        repo_git = layout.repos / "srv-1" / "repo.git"
        assert result.status == "created"
        assert result.file_count == 2
        assert _git_dir_cmd(
            repo_git, "ls-tree", "-r", "--name-only", MAIN_BRANCH
        ).stdout.splitlines() == [GITATTRIBUTES_RELPATH, LOCKFILE_RELPATH]
        assert (result.worktree_path / LOCKFILE_RELPATH).is_file()
        assert (result.worktree_path / GITATTRIBUTES_RELPATH).is_file()

    def test_initialize_is_idempotent_and_never_rewrites_main(
        self, layout_and_root: tuple[HostStateLayout, Path]
    ) -> None:
        layout, root = layout_and_root
        _write_file(root, "server.properties", "motd=first\n")
        service = GitRepositoryService(layout)

        first = service.initialize("srv-1", root, self._repo_lockfile())
        _write_file(root, "server.properties", "motd=second\n")
        second = service.initialize("srv-1", root, self._repo_lockfile())

        assert second.status == "already_initialized"
        assert second.main_sha == first.main_sha
        assert second.repo_path == first.repo_path
        assert second.worktree_path == first.worktree_path
        assert (
            _git_dir_cmd(second.repo_path, "show", f"{MAIN_BRANCH}:server.properties").stdout
            == "motd=first\n"
        )
        assert (second.worktree_path / "server.properties").read_text(encoding="utf-8") == (
            "motd=first\n"
        )

    def test_initialize_rejects_oversized_class_b_before_creating_repo(
        self, layout_and_root: tuple[HostStateLayout, Path]
    ) -> None:
        layout, root = layout_and_root
        _write_file(root, "server-icon.png", b"x" * (MAX_GIT_TRACKED_FILE_BYTES + 1))

        with pytest.raises(OversizedGitTrackedFileError) as exc_info:
            GitRepositoryService(layout).initialize("srv-1", root, self._repo_lockfile())

        error = exc_info.value
        assert error.code == "GIT_TRACKED_FILE_TOO_LARGE"
        assert error.http_status == 413
        assert error.details["path"] == "server-icon.png"
        assert error.details["size_bytes"] == MAX_GIT_TRACKED_FILE_BYTES + 1
        assert not (layout.repos / "srv-1" / "repo.git").exists()
        assert not list((layout.repos / "srv-1").glob(".stage-*"))

    def test_initialize_rejects_existing_unregistered_main_worktree(
        self, layout_and_root: tuple[HostStateLayout, Path]
    ) -> None:
        layout, root = layout_and_root
        (root / ".onx" / "worktrees" / MAIN_BRANCH).mkdir(parents=True)

        with pytest.raises(GitRepositoryStateError, match="Main worktree path already exists"):
            GitRepositoryService(layout).initialize("srv-1", root, self._repo_lockfile())

        assert not (layout.repos / "srv-1" / "repo.git").exists()

    def test_repository_storage_may_not_sit_inside_server_tree(self, tmp_path: Path) -> None:
        root = tmp_path / "server"
        root.mkdir()
        host_state = root / "host-state"
        layout = HostStateLayout(
            root=host_state,
            server_meta=host_state / "server-meta",
            class_c_vault=host_state / "class-c-vault",
            quarantine=host_state / "quarantine",
            lec=host_state / "lec",
            cas=host_state / "cas",
            repos=host_state / "repos",
            locks=host_state / "locks",
            journal=host_state / "journal",
        )

        with pytest.raises(HostStateContainmentError) as exc_info:
            GitRepositoryService(layout).initialize("srv-1", root, self._repo_lockfile())

        assert exc_info.value.code == "HOST_STATE_CONTAINMENT_VIOLATION"
        assert not host_state.exists()


@POSIX_ONLY
class TestGitSaveCommit:
    """Native Git Save & Commit normalization, secret blocking, CAS routing, and guards."""

    SERVER_ID = "srv-save-commit"

    @pytest.fixture
    def save_repo(self, tmp_path: Path) -> tuple[HostStateLayout, Path, Path, str]:
        layout = _make_layout(tmp_path)
        root = tmp_path / "servers" / self.SERVER_ID
        root.mkdir(parents=True)
        _write_file(
            root,
            "server.properties",
            "#Minecraft server properties\r\n"
            "motd=Hello\r\n"
            "server-port=25565\r\n"
            "rcon.password=secret\r\n"
            "online-mode=true\r\n",
        )
        _write_file(root, "config/app.yml", "enabled: true\n")
        _write_file(root, "plugins/sample/config.yml", "key: value\n")
        _write_file(root, "server-icon.png", b"\x89PNG\r\n\x1a\npng")

        result = GitRepositoryService(layout).initialize(self.SERVER_ID, root, _make_lockfile())
        GitBranchService(layout).create_branch(self.SERVER_ID, root, "dev")
        worktree = root / ".onx" / "worktrees" / "dev"
        return layout, root, worktree, result.main_sha

    def _save(self, layout: HostStateLayout, root: Path, message: str = "Save branch changes"):
        return GitSaveCommitService(layout).save(self.SERVER_ID, root, "dev", message)

    @staticmethod
    def _show(worktree: Path, relpath: str) -> str:
        return _worktree_git(worktree, "show", f"HEAD:{relpath}").stdout

    def test_normalizes_server_properties_and_commits_allowed_paths(
        self, save_repo: tuple[HostStateLayout, Path, Path, str]
    ) -> None:
        layout, root, worktree, main_sha = save_repo
        _write_file(
            worktree,
            "server.properties",
            "#Minecraft server properties\r\n"
            "#Fri Nov 13 00:00:00 UTC 2026\r\n"
            "motd=Changed\r\n"
            "server-port=25566\r\n"
            "rcon.password=another-secret\r\n"
            "management-server-token=secret\r\n"
            "max-players=30\r\n"
            "online-mode=false\r\n",
        )
        _write_file(worktree, "config/feature.yml", "feature: true\r\n")

        result = self._save(layout, root, "Update config")

        assert result.branch_name == "dev"
        assert result.parent_commit_id == main_sha
        assert result.commit_id == _git_head(worktree)
        assert "server.properties" in result.files
        assert "config/feature.yml" in result.files

        properties = self._show(worktree, "server.properties")
        assert properties == "max-players=30\nmotd=Changed\nonline-mode=false\n"
        assert "rcon.password" not in properties
        assert "management-server-token" not in properties
        assert self._show(worktree, "config/feature.yml") == "feature: true\n"
        assert self._show(worktree, GITATTRIBUTES_RELPATH) == PANEL_GITATTRIBUTES_CONTENT.decode()
        assert "rcon.password" not in self._show(worktree, LOCKFILE_RELPATH)
        assert _worktree_git(worktree, "log", "-1", "--format=%s").stdout.strip() == "Update config"
        assert _worktree_git(worktree, "status", "--porcelain").stdout == ""

    def test_secret_is_rejected_without_leaking_the_value(
        self, save_repo: tuple[HostStateLayout, Path, Path, str]
    ) -> None:
        layout, root, worktree, _ = save_repo
        before = _git_head(worktree)
        _write_file(worktree, "plugins/sample/config.yml", "api-key: super-secret-value\n")

        with pytest.raises(SecretFileInGitForbiddenError) as exc_info:
            self._save(layout, root)

        assert exc_info.value.http_status == 422
        assert "super-secret-value" not in str(exc_info.value)
        assert "super-secret-value" not in repr(exc_info.value.details)
        assert _git_head(worktree) == before

    @pytest.mark.parametrize(
        ("relpath", "payload"),
        [
            ("config/broken.yml", "key: [unterminated\n"),
            ("config/broken.json", '{"key": }\n'),
            ("config/broken.toml", "key = [\n"),
            ("config/markers.yml", "key: value\n<<<<<<< HEAD\nother: value\n"),
            ("config/multi.yml", "---\nkey: value\n---\n: [unclosed\n"),
        ],
    )
    def test_invalid_or_conflicted_configs_are_rejected(
        self,
        save_repo: tuple[HostStateLayout, Path, Path, str],
        relpath: str,
        payload: str,
    ) -> None:
        layout, root, worktree, _ = save_repo
        before = _git_head(worktree)
        _write_file(worktree, relpath, payload)

        with pytest.raises(ValidationError):
            self._save(layout, root)

        assert _git_head(worktree) == before

    def test_valid_multi_document_yaml_saves_cleanly(
        self, save_repo: tuple[HostStateLayout, Path, Path, str]
    ) -> None:
        layout, root, worktree, _ = save_repo
        payload = "---\nenabled: true\n---\nmotd: Hello\n"
        _write_file(worktree, "config/multi.yml", payload)

        result = self._save(layout, root, "Add multi-document config")

        assert "config/multi.yml" in result.files
        assert self._show(worktree, "config/multi.yml") == payload

    def test_multi_document_yaml_secret_in_second_document_is_rejected(
        self, save_repo: tuple[HostStateLayout, Path, Path, str]
    ) -> None:
        layout, root, worktree, _ = save_repo
        before = _git_head(worktree)
        _write_file(
            worktree,
            "config/multi.yml",
            "---\nfoo: bar\n---\ndata:\n  password: multi-doc-secret-value\n",
        )

        with pytest.raises(SecretFileInGitForbiddenError) as exc_info:
            self._save(layout, root)

        assert "multi-doc-secret-value" not in str(exc_info.value)
        assert "multi-doc-secret-value" not in repr(exc_info.value.details)
        assert _git_head(worktree) == before
        with pytest.raises(subprocess.CalledProcessError):
            _worktree_git(worktree, "cat-file", "-e", "HEAD:config/multi.yml")

    def test_oversized_icon_is_rejected(
        self, save_repo: tuple[HostStateLayout, Path, Path, str]
    ) -> None:
        layout, root, worktree, _ = save_repo
        _write_file(worktree, "server-icon.png", b"x" * (1024 * 1024 + 1))

        with pytest.raises(OversizedGitTrackedFileError) as exc_info:
            self._save(layout, root)

        assert exc_info.value.http_status == 413
        assert exc_info.value.details["max_bytes"] == 1024 * 1024

    def test_class_b_over_16_mib_is_rejected(
        self, save_repo: tuple[HostStateLayout, Path, Path, str]
    ) -> None:
        layout, root, worktree, _ = save_repo
        path = worktree / "config" / "huge.yml"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as handle:
            handle.truncate(16 * 1024 * 1024 + 1)

        with pytest.raises(OversizedGitTrackedFileError) as exc_info:
            self._save(layout, root)

        assert exc_info.value.details["max_bytes"] == 16 * 1024 * 1024

    def test_large_class_b_is_routed_to_cas_and_lockfile(
        self, save_repo: tuple[HostStateLayout, Path, Path, str]
    ) -> None:
        layout, root, worktree, _ = save_repo
        payload = b"key: " + b"x" * (1024 * 1024) + b"\n"
        _write_file(worktree, "config/big.yml", payload)

        result = self._save(layout, root)

        assert result.routed_to_cas == ("config/big.yml",)
        assert not (worktree / "config" / "big.yml").exists()
        lockfile = parse_lockfile((worktree / LOCKFILE_RELPATH).read_bytes())
        entry = next(item for item in lockfile.files if item.path == "config/big.yml")
        assert entry.size == len(payload)
        assert ArtifactCas(layout.cas).has(entry.sha256)
        assert "config/big.yml" not in result.files

    def test_tracked_class_b_growth_is_routed_and_removed_from_head(
        self, save_repo: tuple[HostStateLayout, Path, Path, str]
    ) -> None:
        layout, root, worktree, _ = save_repo
        payload = b"key: " + b"x" * (1024 * 1024) + b"\n"
        _write_file(worktree, "config/app.yml", payload)

        result = self._save(layout, root)

        assert result.routed_to_cas == ("config/app.yml",)
        assert "config/app.yml" in result.files
        assert not (worktree / "config" / "app.yml").exists()
        lockfile = parse_lockfile((worktree / LOCKFILE_RELPATH).read_bytes())
        entry = next(item for item in lockfile.files if item.path == "config/app.yml")
        assert ArtifactCas(layout.cas).has(entry.sha256)
        with pytest.raises(subprocess.CalledProcessError):
            _worktree_git(worktree, "cat-file", "-e", "HEAD:config/app.yml")
        assert _worktree_git(worktree, "status", "--porcelain").stdout == ""

    def test_class_a_jar_is_ingested_and_removed_from_worktree(
        self, save_repo: tuple[HostStateLayout, Path, Path, str]
    ) -> None:
        layout, root, worktree, _ = save_repo
        _write_file(worktree, "mods/example.jar", b"jar-bytes")

        result = self._save(layout, root)

        assert result.routed_to_cas == ("mods/example.jar",)
        assert not (worktree / "mods" / "example.jar").exists()
        lockfile = parse_lockfile((worktree / LOCKFILE_RELPATH).read_bytes())
        entry = next(item for item in lockfile.files if item.path == "mods/example.jar")
        assert entry.size == len(b"jar-bytes")
        assert ArtifactCas(layout.cas).has(entry.sha256)

    def test_hostile_config_executable_is_quarantined_not_committed(
        self, save_repo: tuple[HostStateLayout, Path, Path, str]
    ) -> None:
        layout, root, worktree, _ = save_repo
        _write_file(worktree, "config/evil.sh", "#!/bin/sh\nrm -rf /\n")
        _write_file(worktree, "config/app.yml", "enabled: false\n")

        result = self._save(layout, root)

        assert result.quarantined == ("config/evil.sh",)
        assert not (worktree / "config" / "evil.sh").exists()
        quarantine = layout.quarantine_dir(self.SERVER_ID) / "config" / "evil.sh"
        assert quarantine.read_text(encoding="utf-8").startswith("#!/bin/sh")
        assert "config/evil.sh" not in result.files
        assert "config/app.yml" in result.files

    def test_class_c_and_e_changes_are_not_committed(
        self, save_repo: tuple[HostStateLayout, Path, Path, str]
    ) -> None:
        layout, root, worktree, _ = save_repo
        _write_file(worktree, "config/server.pem", "-----BEGIN PRIVATE KEY-----\n")
        _write_file(worktree, "world/level.dat", b"world-data")
        _write_file(worktree, "notes.txt", "untracked")
        _write_file(worktree, "config/app.yml", "enabled: false\n")

        result = self._save(layout, root)

        assert result.files == ("config/app.yml",)
        assert (worktree / "config" / "server.pem").exists()
        assert (worktree / "world" / "level.dat").exists()
        assert (worktree / "notes.txt").exists()
        assert _worktree_git(worktree, "status", "--porcelain").stdout != ""

    def test_no_changes_returns_conflict(
        self, save_repo: tuple[HostStateLayout, Path, Path, str]
    ) -> None:
        layout, root, _, _ = save_repo
        with pytest.raises(ConflictError):
            self._save(layout, root)

    def test_main_branch_cannot_be_committed(
        self, save_repo: tuple[HostStateLayout, Path, Path, str]
    ) -> None:
        layout, root, _, _ = save_repo
        with pytest.raises(
            BranchProtectedError, match="Direct commits to branch 'main' are forbidden"
        ):
            GitSaveCommitService(layout).save(self.SERVER_ID, root, "main", "Save main")

    def test_deleted_lockfile_is_rejected(
        self, save_repo: tuple[HostStateLayout, Path, Path, str]
    ) -> None:
        layout, root, worktree, _ = save_repo
        (worktree / LOCKFILE_RELPATH).unlink()

        with pytest.raises(ValidationError):
            self._save(layout, root)

    def test_archived_branch_cannot_be_committed(
        self, save_repo: tuple[HostStateLayout, Path, Path, str]
    ) -> None:
        layout, root, _, _ = save_repo
        GitBranchService(layout).archive_branch(self.SERVER_ID, root, "dev")

        with pytest.raises(ConflictError):
            self._save(layout, root)


@POSIX_ONLY
class TestSaveCommitApi:
    """API tests for native Git Save & Commit via shared test client helpers."""

    SERVER_ID = "srv-save-commit-api"

    @staticmethod
    async def _setup_advanced_server(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[Path, Path, dict[str, str]]:
        monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
        monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
        await seed_system_state()

        root = tmp_path / "server"
        root.mkdir()
        (root / "server.properties").write_text("motd=Hello\nserver-port=25565\n", encoding="utf-8")
        (root / "config").mkdir()
        (root / "config" / "app.yml").write_text("enabled: true\n", encoding="utf-8")
        await seed_server(
            TestSaveCommitApi.SERVER_ID,
            "Save Commit Server",
            root,
            port=25565,
            mode="advanced",
            server_type="paper",
            minecraft_version="1.20.4",
            status="STOPPED",
        )

        layout = ensure_host_state_layout()
        GitRepositoryService(layout).initialize(TestSaveCommitApi.SERVER_ID, root, _make_lockfile())
        GitBranchService(layout).create_branch(TestSaveCommitApi.SERVER_ID, root, "dev")
        worktree = root / ".onx" / "worktrees" / "dev"
        header = await seed_admin_header()
        return root, worktree, header

    @pytest.mark.asyncio
    async def test_save_commit_commits_branch_worktree(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root, worktree, header = await self._setup_advanced_server(tmp_path, monkeypatch)
        async with open_test_client() as client:
            resp = await client.put(
                f"/api/v1/servers/{self.SERVER_ID}/files/content",
                params={"path": "config/app.yml", "branch": "dev"},
                json={"content": "enabled: false\n"},
                headers=header,
            )
            assert resp.status_code == 200

            resp = await client.post(
                f"/api/v1/servers/{self.SERVER_ID}/versioning/commits",
                json={"message": "Toggle feature", "branch_name": "dev"},
                headers=header,
            )
            assert resp.status_code == 201, resp.text
            body = resp.json()
            assert len(body["commit_id"]) == 40
            assert body["branch_name"] == "dev"
            assert body["engine"] == "native-git"
            assert "config/app.yml" in body["files"]
            assert (worktree / "config" / "app.yml").read_text(encoding="utf-8") == (
                "enabled: false\n"
            )
            assert (root / "config" / "app.yml").read_text(encoding="utf-8") == "enabled: true\n"

    @pytest.mark.asyncio
    async def test_save_commit_rejects_secret_without_advancing_head(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, worktree, header = await self._setup_advanced_server(tmp_path, monkeypatch)
        async with open_test_client() as client:
            resp = await client.put(
                f"/api/v1/servers/{self.SERVER_ID}/files/content",
                params={"path": "config/api.yml", "branch": "dev"},
                json={"content": "api-key: very-secret-value\n"},
                headers=header,
            )
            assert resp.status_code == 200

            before = _git_head(worktree)
            resp = await client.post(
                f"/api/v1/servers/{self.SERVER_ID}/versioning/commits",
                json={"message": "Add API config", "branch_name": "dev"},
                headers=header,
            )
            assert resp.status_code == 422, resp.text
            assert "very-secret-value" not in resp.text
            assert _git_head(worktree) == before

    @pytest.mark.asyncio
    async def test_save_commit_on_main_requires_actual_changes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, _, header = await self._setup_advanced_server(tmp_path, monkeypatch)
        async with open_test_client() as client:
            resp = await client.post(
                f"/api/v1/servers/{self.SERVER_ID}/versioning/commits",
                json={"message": "No changes", "branch_name": "main"},
                headers=header,
            )
            assert resp.status_code == 409, resp.text


# ===========================================================================
# SECTION 2: HEAD CAS Concurrency, Repository CAS & Repo Lease Fencing
# ===========================================================================


class _InMemoryVersioningRepository(VersioningRepository):
    def __init__(self) -> None:
        self.branches: dict[str, ServerBranch] = {}
        self.commits: dict[str, ServerCommit] = {}
        self.snapshots: dict[str, ServerWorldSnapshot] = {}
        self.test_runs: dict[str, ServerTestRun] = {}

    async def get_branch(self, branch_id: str) -> ServerBranch | None:
        return self.branches.get(branch_id)

    async def get_branch_by_name(self, server_id: str, name: str) -> ServerBranch | None:
        for branch in self.branches.values():
            if branch.server_id == server_id and branch.name == name:
                return branch
        return None

    async def list_branches(self, server_id: str) -> list[ServerBranch]:
        return [b for b in self.branches.values() if b.server_id == server_id]

    async def save_branch(self, branch: ServerBranch) -> ServerBranch:
        self.branches[branch.id] = branch
        return branch

    async def advance_branch_head_optimistic(
        self, branch_id: str, new_head: str, expected_head: str | None
    ) -> bool:
        branch = self.branches.get(branch_id)
        if branch is None or branch.status == BranchStatus.ARCHIVED:
            return False
        if branch.head_commit_id != expected_head:
            return False
        branch.advance_head(new_head)
        return True

    async def get_commit(self, commit_id: str) -> ServerCommit | None:
        return self.commits.get(commit_id)

    async def list_commits(
        self, server_id: str, branch_id: str | None = None, limit: int = 50
    ) -> list[ServerCommit]:
        res = [c for c in self.commits.values() if c.server_id == server_id]
        if branch_id:
            res = [c for c in res if c.branch_id == branch_id]
        return res[:limit]

    async def save_commit(self, commit: ServerCommit) -> ServerCommit:
        self.commits[commit.id] = commit
        return commit

    async def get_snapshot(self, snapshot_id: str) -> ServerWorldSnapshot | None:
        return self.snapshots.get(snapshot_id)

    async def save_snapshot(self, snapshot: ServerWorldSnapshot) -> ServerWorldSnapshot:
        self.snapshots[snapshot.id] = snapshot
        return snapshot

    async def get_test_run(self, test_run_id: str) -> ServerTestRun | None:
        return self.test_runs.get(test_run_id)

    async def get_active_test_run_for_server(self, server_id: str) -> ServerTestRun | None:
        for run in self.test_runs.values():
            if run.server_id == server_id and run.status in (
                TestRunStatus.PENDING,
                TestRunStatus.RUNNING,
            ):
                return run
        return None

    async def list_test_runs(self, server_id: str, limit: int = 20) -> list[ServerTestRun]:
        return [r for r in self.test_runs.values() if r.server_id == server_id][:limit]

    async def save_test_run(self, test_run: ServerTestRun) -> ServerTestRun:
        self.test_runs[test_run.id] = test_run
        return test_run


class _StaleOverrideInMemoryRepo(_InMemoryVersioningRepository):
    """In-memory repo returning a pinned stale branch view for CAS race tests."""

    def __init__(
        self,
        canonical_repo: _InMemoryVersioningRepository | None = None,
        stale_branch: ServerBranch | None = None,
    ) -> None:
        if canonical_repo is not None:
            self.branches = canonical_repo.branches
            self.commits = canonical_repo.commits
            self.snapshots = canonical_repo.snapshots
            self.test_runs = canonical_repo.test_runs
        else:
            super().__init__()
        self.stale_branch = stale_branch

    async def get_branch_by_name(self, server_id: str, name: str) -> ServerBranch | None:
        if self.stale_branch is not None and self.stale_branch.name == name:
            return self.stale_branch
        return await super().get_branch_by_name(server_id, name)


def _make_mock_server_repo(tmp_path: Path, dirname: str) -> AsyncMock:
    srv_dir = tmp_path / dirname
    srv_dir.mkdir()
    (srv_dir / "server.properties").write_text("motd=Test\n", encoding="utf-8")
    world_dir = srv_dir / "world"
    world_dir.mkdir()
    (world_dir / "level.dat").write_bytes(b"dat")

    mock_server = MagicMock(spec=Server)
    mock_server.id = ServerId("srv-1")
    mock_server.server_type = "vanilla"
    mock_server.minecraft_version = "1.21.1"
    mock_server.java_args = "-Xmx2G"
    mock_server.deployment = ServerDeployment(root_path=str(srv_dir), working_directory=".")

    server_repo = AsyncMock(spec=ServerRepository)
    server_repo.get.return_value = mock_server
    return server_repo


class TestHeadCasConcurrency:
    """CreateCommit / MergeCommits HEAD CAS concurrency, validation, and workflow handlers."""

    @pytest.mark.asyncio
    async def test_create_commit_stale_head_raises_conflict_and_leaves_no_orphan(
        self, tmp_path: Path
    ) -> None:
        server_repo = _make_mock_server_repo(tmp_path, "srv-fake")
        shared_repo = _StaleOverrideInMemoryRepo()
        await shared_repo.save_branch(
            ServerBranch(
                id="br-shared",
                server_id="srv-1",
                name="main",
                head_commit_id=None,
                status=BranchStatus.CREATED,
            )
        )

        handler_a = CreateCommitHandler(server_repo, shared_repo)
        with patch(PATCH_REFLINK), patch(PATCH_DRIVER, return_value=100):
            res_a = await handler_a.handle(
                CreateCommitCommand(server_id="srv-1", message="Commit A", branch_name="main")
            )
            assert res_a.success is True
            commit_a = res_a.entity_id
            assert shared_repo.branches["br-shared"].head_commit_id == commit_a

        stale_branch = ServerBranch(
            id="br-shared",
            server_id="srv-1",
            name="main",
            head_commit_id=None,
            status=BranchStatus.CREATED,
        )
        stale_repo = _StaleOverrideInMemoryRepo(
            canonical_repo=shared_repo, stale_branch=stale_branch
        )

        handler_b = CreateCommitHandler(server_repo, stale_repo)
        with (
            patch(PATCH_REFLINK),
            patch(PATCH_DRIVER, return_value=100),
            pytest.raises(ConflictError) as exc_info,
        ):
            await handler_b.handle(
                CreateCommitCommand(server_id="srv-1", message="Commit B", branch_name="main")
            )
        assert exc_info.value.http_status == 409
        assert shared_repo.branches["br-shared"].head_commit_id == commit_a
        assert set(shared_repo.commits.keys()) == {commit_a}

    @pytest.mark.no_isolated_db
    @pytest.mark.asyncio
    async def test_create_commit_real_db_stale_head_conflict_two_engines(
        self, tmp_path: Path
    ) -> None:
        db_file = tmp_path / "handler-cas.sqlite3"
        engine_a = _create_wal_sqlite_engine(db_file)
        engine_b = _create_wal_sqlite_engine(db_file)

        try:
            async with engine_a.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)

            factory_a = async_sessionmaker(
                bind=engine_a, class_=AsyncSession, expire_on_commit=False
            )
            factory_b = async_sessionmaker(
                bind=engine_b, class_=AsyncSession, expire_on_commit=False
            )

            server_id = "srv-cas-db"
            srv_dir = tmp_path / "srv-real"
            srv_dir.mkdir()
            (srv_dir / "server.properties").write_text("motd=Real\n", encoding="utf-8")
            (srv_dir / "world").mkdir()
            (srv_dir / "world" / "level.dat").write_bytes(b"dat")
            initial_head = "c-initial"

            async with factory_a() as sess:
                sess.add(
                    ServerModel(
                        id=server_id,
                        name="CasServer",
                        server_type="paper",
                        minecraft_version="1.21.4",
                        status="STOPPED",
                        root_path=str(srv_dir),
                        port=25565,
                        mode="advanced",
                    )
                )
                sess.add(
                    ServerBranchModel(
                        id="br-cas",
                        server_id=server_id,
                        name="main",
                        head_commit_id=initial_head,
                        status="active",
                        is_protected=False,
                        created_at=datetime.now(UTC),
                    )
                )
                sess.add(
                    ServerCommitModel(
                        id=initial_head,
                        server_id=server_id,
                        message="Initial head",
                        manifest_json={},
                        branch_id="br-cas",
                        created_at=datetime.now(UTC),
                    )
                )
                await sess.commit()

            read_done = asyncio.Event()
            gate = asyncio.Event()

            class GatedSQLVersioningRepository(SQLVersioningRepository):
                async def get_branch_by_name(self, s_id: str, name: str) -> ServerBranch | None:
                    branch = await super().get_branch_by_name(s_id, name)
                    read_done.set()
                    await gate.wait()
                    return branch

                async def save_snapshot(self, snapshot: ServerWorldSnapshot) -> ServerWorldSnapshot:
                    return snapshot

            session_b = factory_b()
            handler_b = CreateCommitHandler(
                SQLServerRepository(session_b), GatedSQLVersioningRepository(session_b)
            )
            session_a = factory_a()
            handler_a = CreateCommitHandler(
                SQLServerRepository(session_a), SQLVersioningRepository(session_a)
            )

            with patch(PATCH_REFLINK), patch(PATCH_DRIVER, return_value=100):
                task_b = asyncio.create_task(
                    handler_b.handle(
                        CreateCommitCommand(
                            server_id=server_id, message="Commit B", branch_name="main"
                        )
                    )
                )
                try:
                    try:
                        await asyncio.wait_for(read_done.wait(), timeout=30)
                    except TimeoutError:
                        if task_b.done() and not task_b.cancelled():
                            exc = task_b.exception()
                            if exc is not None:
                                raise exc from None
                        raise

                    res_a = await handler_a.handle(
                        CreateCommitCommand(
                            server_id=server_id, message="Commit A", branch_name="main"
                        )
                    )
                    assert res_a.success is True
                    commit_a = res_a.entity_id
                    await session_a.commit()
                    await session_a.close()

                    gate.set()

                    with pytest.raises(ConflictError) as exc_info:
                        await task_b
                    assert exc_info.value.http_status == 409
                finally:
                    if not task_b.done():
                        task_b.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await task_b

            await session_b.close()

            async with factory_a() as sess:
                repo = SQLVersioningRepository(sess)
                branch = await repo.get_branch("br-cas")
                assert branch is not None
                assert branch.head_commit_id == commit_a
                commits = await repo.list_commits(server_id)
                assert {c.id for c in commits} == {initial_head, commit_a}
        finally:
            await engine_a.dispose()
            await engine_b.dispose()

    @pytest.mark.asyncio
    async def test_create_commit_validates_existing_parent(self, tmp_path: Path) -> None:
        server_repo = _make_mock_server_repo(tmp_path, "srv-parent")
        fake_repo = _InMemoryVersioningRepository()
        await fake_repo.save_branch(
            ServerBranch(
                id="br-parent-test",
                server_id="srv-1",
                name="main",
                head_commit_id="c-parent",
                status=BranchStatus.ACTIVE,
            )
        )
        await fake_repo.save_commit(
            ServerCommit(
                id="c-parent",
                server_id="srv-OTHER",
                message="Foreign parent",
                manifest=CommitManifest(
                    server_type="vanilla", minecraft_version="1.21.1", configs={}
                ),
            )
        )

        handler = CreateCommitHandler(server_repo, fake_repo)
        with (
            patch(PATCH_REFLINK),
            patch(PATCH_DRIVER, return_value=100),
            pytest.raises(ValueError, match="Cross-server parent rejected"),
        ):
            await handler.handle(
                CreateCommitCommand(server_id="srv-1", message="Child", branch_name="main")
            )

    @pytest.mark.asyncio
    async def test_merge_stale_head_raises_conflict_and_keeps_head(self) -> None:
        server_repo = AsyncMock(spec=ServerRepository)
        mock_server = MagicMock(spec=Server)
        mock_server.id = ServerId("srv-1")
        server_repo.get.return_value = mock_server

        manifest = CommitManifest(server_type="vanilla", minecraft_version="1.21.1", configs={})
        canonical_repo = _StaleOverrideInMemoryRepo()
        for cid, msg in (("c-1", "P1"), ("c-2", "P2"), ("c-3", "P3")):
            await canonical_repo.save_commit(
                ServerCommit(id=cid, server_id="srv-1", message=msg, manifest=manifest)
            )

        await canonical_repo.save_branch(
            ServerBranch(
                id="br-merge",
                server_id="srv-1",
                name="feature-merge",
                head_commit_id="c-1",
                status=BranchStatus.ACTIVE,
            )
        )
        stale_branch = ServerBranch(
            id="br-merge",
            server_id="srv-1",
            name="feature-merge",
            head_commit_id="c-1",
            status=BranchStatus.ACTIVE,
        )
        stale_repo = _StaleOverrideInMemoryRepo(
            canonical_repo=canonical_repo, stale_branch=stale_branch
        )
        canonical_repo.branches["br-merge"].head_commit_id = "c-3"

        handler = MergeCommitsHandler(server_repo, stale_repo)
        with pytest.raises(ConflictError) as exc_info:
            await handler.handle(
                MergeCommitsCommand(
                    server_id="srv-1",
                    target_branch_name="feature-merge",
                    parent_commit_ids=["c-1", "c-2"],
                    message="Merge",
                )
            )

        assert exc_info.value.http_status == 409
        assert canonical_repo.branches["br-merge"].head_commit_id == "c-3"
        assert set(canonical_repo.commits.keys()) == {"c-1", "c-2", "c-3"}

    @pytest.mark.asyncio
    async def test_create_commit_second_commit_on_non_null_head_succeeds(
        self, tmp_path: Path
    ) -> None:
        server_repo = _make_mock_server_repo(tmp_path, "srv-second")
        repo = _InMemoryVersioningRepository()
        manifest = CommitManifest(server_type="vanilla", minecraft_version="1.21.1", configs={})
        await repo.save_commit(
            ServerCommit(id="c-1", server_id="srv-1", message="C1", manifest=manifest)
        )
        await repo.save_branch(
            ServerBranch(
                id="br-second",
                server_id="srv-1",
                name="main",
                head_commit_id="c-1",
                status=BranchStatus.ACTIVE,
            )
        )

        handler = CreateCommitHandler(server_repo, repo)
        with patch(PATCH_REFLINK), patch(PATCH_DRIVER, return_value=100):
            res = await handler.handle(
                CreateCommitCommand(server_id="srv-1", message="C2", branch_name="main")
            )
            assert res.success is True
            c2_id = res.entity_id
            reloaded = await repo.get_branch("br-second")
            assert reloaded is not None
            assert reloaded.head_commit_id == c2_id
            c2 = await repo.get_commit(c2_id)
            assert c2 is not None
            assert c2.parent_commit_id == "c-1"

    @pytest.mark.asyncio
    async def test_first_commit_transitions_created_to_active(self, tmp_path: Path) -> None:
        server_repo = _make_mock_server_repo(tmp_path, "srv-trans")
        repo = _InMemoryVersioningRepository()
        await repo.save_branch(
            ServerBranch(
                id="br-trans",
                server_id="srv-1",
                name="main",
                head_commit_id=None,
                status=BranchStatus.CREATED,
            )
        )

        handler = CreateCommitHandler(server_repo, repo)
        with patch(PATCH_REFLINK), patch(PATCH_DRIVER, return_value=100):
            res = await handler.handle(
                CreateCommitCommand(server_id="srv-1", message="First", branch_name="main")
            )
            assert res.success is True
            reloaded = await repo.get_branch("br-trans")
            assert reloaded is not None
            assert reloaded.status == BranchStatus.ACTIVE

    @pytest.mark.asyncio
    async def test_successful_cas_does_not_persist_stale_branch_object(
        self, tmp_path: Path
    ) -> None:
        server_repo = _make_mock_server_repo(tmp_path, "srv-spy")
        repo = _InMemoryVersioningRepository()
        manifest = CommitManifest(server_type="vanilla", minecraft_version="1.21.1", configs={})
        await repo.save_commit(
            ServerCommit(id="c-1", server_id="srv-1", message="C1", manifest=manifest)
        )
        await repo.save_branch(
            ServerBranch(
                id="br-spy",
                server_id="srv-1",
                name="main",
                head_commit_id="c-1",
                status=BranchStatus.ACTIVE,
            )
        )

        original_save = repo.save_branch
        save_branch_calls: list[ServerBranch] = []

        async def spy_save(b: ServerBranch) -> ServerBranch:
            save_branch_calls.append(b)
            return await original_save(b)

        repo.save_branch = spy_save  # type: ignore[method-assign]

        handler = CreateCommitHandler(server_repo, repo)
        with patch(PATCH_REFLINK), patch(PATCH_DRIVER, return_value=100):
            res = await handler.handle(
                CreateCommitCommand(server_id="srv-1", message="C2", branch_name="main")
            )
            assert res.success is True

        assert len(save_branch_calls) == 0
        reloaded = await repo.get_branch("br-spy")
        assert reloaded is not None
        assert reloaded.head_commit_id == res.entity_id
        assert reloaded.status == BranchStatus.ACTIVE

    @pytest.mark.asyncio
    async def test_archived_branch_named_locked_main_is_not_retried(self, tmp_path: Path) -> None:
        server_id = f"srv-lock-{uuid.uuid4().hex[:6]}"
        srv_dir = tmp_path / server_id
        srv_dir.mkdir()
        (srv_dir / "server.properties").write_text("motd=Lock\n", encoding="utf-8")

        await seed_server(
            server_id,
            "LockedServer",
            srv_dir,
            mode="advanced",
            server_type="paper",
            minecraft_version="1.21.4",
            status="STOPPED",
        )
        async with database.session_factory() as sess:
            sess.add(
                ServerBranchModel(
                    id=f"br-{uuid.uuid4().hex[:6]}",
                    server_id=server_id,
                    name="locked-main",
                    head_commit_id="c-1",
                    status="archived",
                    is_protected=False,
                    created_at=datetime.now(UTC),
                )
            )
            await sess.commit()

        handler = CreateCommitHandler()
        call_count = 0
        orig_execute = handler._execute

        async def counting_execute(*args: Any, **kwargs: Any) -> Any:
            nonlocal call_count
            call_count += 1
            return await orig_execute(*args, **kwargs)

        handler._execute = counting_execute  # type: ignore[method-assign]

        with (
            patch(PATCH_REFLINK),
            patch(PATCH_DRIVER, return_value=100),
            pytest.raises(ConflictError) as exc_info,
        ):
            await handler.handle(
                CreateCommitCommand(server_id=server_id, message="msg", branch_name="locked-main")
            )

        assert exc_info.value.http_status == 409
        assert call_count == 1

    @pytest.mark.asyncio
    async def test_merge_archived_branch_named_locked_main_is_not_retried(self) -> None:
        server_id = f"srv-merge-lock-{uuid.uuid4().hex[:6]}"
        await seed_server(
            server_id,
            "MergeLockServer",
            "/tmp/null",
            mode="advanced",
            server_type="paper",
            minecraft_version="1.21.4",
            status="STOPPED",
        )
        async with database.session_factory() as sess:
            sess.add(
                ServerBranchModel(
                    id=f"br-{uuid.uuid4().hex[:6]}",
                    server_id=server_id,
                    name="locked-main",
                    head_commit_id="c-1",
                    status="archived",
                    is_protected=False,
                    created_at=datetime.now(UTC),
                )
            )
            await sess.commit()

        handler = MergeCommitsHandler()
        call_count = 0
        orig_execute = handler._execute

        async def counting_execute(*args: Any, **kwargs: Any) -> Any:
            nonlocal call_count
            call_count += 1
            return await orig_execute(*args, **kwargs)

        handler._execute = counting_execute  # type: ignore[method-assign]

        with pytest.raises(ConflictError) as exc_info:
            await handler.handle(
                MergeCommitsCommand(
                    server_id=server_id,
                    target_branch_name="locked-main",
                    parent_commit_ids=["c-1", "c-2"],
                    message="merge",
                )
            )

        assert exc_info.value.http_status == 409
        assert call_count == 1

    @pytest.mark.asyncio
    async def test_create_branch_and_commit_workflow(self, tmp_path: Path) -> None:
        server_repo = _make_mock_server_repo(tmp_path, "srv-workflow")
        v_repo = _InMemoryVersioningRepository()

        b_res = await CreateBranchHandler(server_repo, v_repo).handle(
            CreateBranchCommand(server_id="srv-1", name="feat-trial")
        )
        assert b_res.is_success
        assert len(v_repo.branches) == 1

        commit_handler = CreateCommitHandler(server_repo, v_repo)
        with (
            patch.object(StorageCapabilityProbe, "assert_supports_reflink", return_value=None),
            patch("subprocess.run", return_value=MagicMock(returncode=0)),
        ):
            c_res = await commit_handler.handle(
                CreateCommitCommand(
                    server_id="srv-1", message="Initial trial commit", branch_name="feat-trial"
                )
            )
            assert c_res.is_success
            assert len(v_repo.commits) == 1
            commit = v_repo.commits[c_res.entity_id]
            assert commit.message == "Initial trial commit"
            assert "server.properties" in commit.manifest.configs
            assert v_repo.branches[b_res.entity_id].head_commit_id == commit.id

    @pytest.mark.asyncio
    async def test_discard_test_workflow(self) -> None:
        server_repo = AsyncMock(spec=ServerRepository)
        mock_server = MagicMock(spec=Server)
        mock_server.deployment = ServerDeployment(root_path="/tmp/srv", working_directory=".")
        server_repo.get.return_value = mock_server

        v_repo = _InMemoryVersioningRepository()
        await v_repo.save_test_run(
            ServerTestRun(
                id="t-discard", server_id="srv-1", commit_id="c-1", status=TestRunStatus.RUNNING
            )
        )

        test_runner = AsyncMock(spec=TestExecutionRunner)
        res = await DiscardTestHandler(server_repo, v_repo, test_runner=test_runner).handle(
            DiscardTestCommand(server_id="srv-1", test_id="t-discard")
        )
        assert res.is_success
        assert res.details["status"] == "CANCELLED"
        assert v_repo.test_runs["t-discard"].status == TestRunStatus.CANCELLED
        assert test_runner.cleanup_test.called

    @pytest.mark.asyncio
    async def test_versioning_query_handlers(self) -> None:
        v_repo = _InMemoryVersioningRepository()
        await v_repo.save_branch(
            ServerBranch(id="b-1", server_id="srv-1", name="main", head_commit_id="c-1")
        )
        manifest = CommitManifest(
            server_type="paper", minecraft_version="1.21.1", configs={"paper.yml": ""}
        )
        await v_repo.save_commit(
            ServerCommit(
                id="c-1", server_id="srv-1", branch_id="b-1", message="First", manifest=manifest
            )
        )
        await v_repo.save_test_run(
            ServerTestRun(
                id="t-1",
                server_id="srv-1",
                commit_id="c-1",
                status=TestRunStatus.PASSED,
                bot_count=2,
                duration_minutes=5,
            )
        )

        branches = await GetServerBranchesHandler(v_repo).handle(
            GetServerBranchesQuery(server_id="srv-1")
        )
        assert len(branches) == 1
        assert branches[0]["name"] == "main"

        commits = await GetCommitHistoryHandler(v_repo).handle(
            GetCommitHistoryQuery(server_id="srv-1")
        )
        assert len(commits) == 1
        assert commits[0]["message"] == "First"

        t_status = await GetTestStatusHandler(v_repo).handle(
            GetTestStatusQuery(server_id="srv-1", test_id="t-1")
        )
        assert t_status["status"] == "PASSED"
        assert t_status["bot_count"] == 2


class TestVersioningRepositoryCas:
    """SQLite CAS repository invariants across single-engine and two-engine WAL setups."""

    @pytest.mark.no_isolated_db
    @pytest.mark.asyncio
    async def test_advance_branch_head_optimistic_rejects_stale_expected_head(
        self, tmp_path: Path
    ) -> None:
        db_file = tmp_path / "cas_stale.sqlite3"
        engine1 = _create_wal_sqlite_engine(db_file)
        engine2 = _create_wal_sqlite_engine(db_file)
        try:
            async with engine1.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)

            factory1 = async_sessionmaker(
                bind=engine1, class_=AsyncSession, expire_on_commit=False
            )
            factory2 = async_sessionmaker(
                bind=engine2, class_=AsyncSession, expire_on_commit=False
            )
            branch_id = f"b-{uuid.uuid4().hex[:8]}"
            h0, h1, h2 = "c-initial", "c-advance-a", "c-advance-b"

            async with factory1() as session:
                await SQLVersioningRepository(session).save_branch(
                    ServerBranch(
                        id=branch_id,
                        server_id="srv-1",
                        name="main",
                        head_commit_id=h0,
                        status=BranchStatus.ACTIVE,
                    )
                )
                await session.commit()

            async with factory1() as session1:
                assert (
                    await SQLVersioningRepository(session1).advance_branch_head_optimistic(
                        branch_id, h1, h0
                    )
                    is True
                )
                await session1.commit()

            async with factory2() as session2:
                assert (
                    await SQLVersioningRepository(session2).advance_branch_head_optimistic(
                        branch_id, h2, h0
                    )
                    is False
                )
                await session2.commit()

            async with factory1() as session:
                reloaded = await SQLVersioningRepository(session).get_branch(branch_id)
                assert reloaded is not None
                assert reloaded.head_commit_id == h1
        finally:
            await engine1.dispose()
            await engine2.dispose()

    @pytest.mark.asyncio
    async def test_advance_branch_head_optimistic_matches_null_head(self) -> None:
        branch_id = f"b-{uuid.uuid4().hex[:8]}"
        async with database.session_factory() as session:
            await SQLVersioningRepository(session).save_branch(
                ServerBranch(
                    id=branch_id,
                    server_id="srv-1",
                    name="feature",
                    head_commit_id=None,
                    status=BranchStatus.CREATED,
                )
            )
            await session.commit()

        async with database.session_factory() as session:
            ok1 = await SQLVersioningRepository(session).advance_branch_head_optimistic(
                branch_id, "c-first", None
            )
            assert ok1 is True
            await session.commit()

        async with database.session_factory() as session:
            ok2 = await SQLVersioningRepository(session).advance_branch_head_optimistic(
                branch_id, "c-second", None
            )
            assert ok2 is False
            await session.commit()

        async with database.session_factory() as session:
            reloaded = await SQLVersioningRepository(session).get_branch(branch_id)
            assert reloaded is not None
            assert reloaded.head_commit_id == "c-first"

    @pytest.mark.asyncio
    async def test_advance_branch_head_sets_status_active(self) -> None:
        branch_id = f"b-{uuid.uuid4().hex[:8]}"
        async with database.session_factory() as session:
            await SQLVersioningRepository(session).save_branch(
                ServerBranch(
                    id=branch_id,
                    server_id="srv-1",
                    name="dev",
                    head_commit_id=None,
                    status=BranchStatus.CREATED,
                )
            )
            await session.commit()

        async with database.session_factory() as session:
            ok = await SQLVersioningRepository(session).advance_branch_head_optimistic(
                branch_id, "c-1", None
            )
            assert ok is True
            await session.commit()

        async with database.session_factory() as session:
            reloaded = await SQLVersioningRepository(session).get_branch(branch_id)
            assert reloaded is not None
            assert reloaded.status == BranchStatus.ACTIVE

    @pytest.mark.asyncio
    async def test_advance_branch_head_rejects_archived_branch(self) -> None:
        branch_id = f"b-{uuid.uuid4().hex[:8]}"
        async with database.session_factory() as session:
            await SQLVersioningRepository(session).save_branch(
                ServerBranch(
                    id=branch_id,
                    server_id="srv-1",
                    name="old-branch",
                    head_commit_id="c-old",
                    status=BranchStatus.ARCHIVED,
                )
            )
            await session.commit()

        async with database.session_factory() as session:
            ok = await SQLVersioningRepository(session).advance_branch_head_optimistic(
                branch_id, "c-new", "c-old"
            )
            assert ok is False
            await session.commit()

        async with database.session_factory() as session:
            reloaded = await SQLVersioningRepository(session).get_branch(branch_id)
            assert reloaded is not None
            assert reloaded.head_commit_id == "c-old"
            assert reloaded.status == BranchStatus.ARCHIVED

    @pytest.mark.no_isolated_db
    @pytest.mark.asyncio
    async def test_archived_race_between_read_and_cas_keeps_archived(self, tmp_path: Path) -> None:
        db_file = tmp_path / "cas_archived_race.sqlite3"
        engine_a = _create_wal_sqlite_engine(db_file)
        engine_b = _create_wal_sqlite_engine(db_file)
        try:
            async with engine_a.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)

            factory_a = async_sessionmaker(
                bind=engine_a, class_=AsyncSession, expire_on_commit=False
            )
            factory_b = async_sessionmaker(
                bind=engine_b, class_=AsyncSession, expire_on_commit=False
            )
            branch_id = f"b-{uuid.uuid4().hex[:8]}"
            initial_head = "c-initial"

            async with factory_a() as session:
                await SQLVersioningRepository(session).save_branch(
                    ServerBranch(
                        id=branch_id,
                        server_id="srv-1",
                        name="race-branch",
                        head_commit_id=initial_head,
                        status=BranchStatus.ACTIVE,
                    )
                )
                await session.commit()

            async with factory_a() as session_a:
                repo_a = SQLVersioningRepository(session_a)
                branch_a = await repo_a.get_branch(branch_id)
                assert branch_a is not None
                assert branch_a.status == BranchStatus.ACTIVE

                async with factory_b() as session_b:
                    repo_b = SQLVersioningRepository(session_b)
                    branch_b = await repo_b.get_branch(branch_id)
                    assert branch_b is not None
                    branch_b.archive()
                    await repo_b.save_branch(branch_b)
                    await session_b.commit()

                ok = await repo_a.advance_branch_head_optimistic(
                    branch_id, "c-after-archive", initial_head
                )
                assert ok is False
                await session_a.commit()

            async with factory_b() as session:
                reloaded = await SQLVersioningRepository(session).get_branch(branch_id)
                assert reloaded is not None
                assert reloaded.status == BranchStatus.ARCHIVED
                assert reloaded.head_commit_id == initial_head
        finally:
            await engine_a.dispose()
            await engine_b.dispose()

    @pytest.mark.asyncio
    async def test_stale_metadata_save_does_not_clobber_head(self) -> None:
        branch_id = f"b-{uuid.uuid4().hex[:8]}"
        h0, h1 = "c-0", "c-1"

        async with database.session_factory() as session:
            await SQLVersioningRepository(session).save_branch(
                ServerBranch(
                    id=branch_id,
                    server_id="srv-1",
                    name="target",
                    head_commit_id=h0,
                    status=BranchStatus.ACTIVE,
                )
            )
            await session.commit()

        async with database.session_factory() as session:
            stale_branch = await SQLVersioningRepository(session).get_branch(branch_id)
            assert stale_branch is not None
            assert stale_branch.head_commit_id == h0

        async with database.session_factory() as session:
            await session.execute(
                update(ServerBranchModel)
                .where(ServerBranchModel.id == branch_id)
                .values(head_commit_id=h1, status=BranchStatus.ACTIVE.value)
            )
            await session.commit()

        stale_branch.name = "target-renamed"
        async with database.session_factory() as session:
            await SQLVersioningRepository(session).save_branch(stale_branch)
            await session.commit()

        async with database.session_factory() as session:
            reloaded = await SQLVersioningRepository(session).get_branch(branch_id)
            assert reloaded is not None
            assert reloaded.head_commit_id == h1
            assert reloaded.name == "target-renamed"
            assert reloaded.status == BranchStatus.ACTIVE

    @pytest.mark.no_isolated_db
    @pytest.mark.asyncio
    async def test_file_backed_two_engine_losing_cas_surface(self, tmp_path: Path) -> None:
        db_file = tmp_path / "cas.sqlite3"
        engine_a = _create_wal_sqlite_engine(db_file)
        engine_b = _create_wal_sqlite_engine(db_file)

        try:
            async with engine_a.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)

            factory_a = async_sessionmaker(
                bind=engine_a, class_=AsyncSession, expire_on_commit=False
            )
            factory_b = async_sessionmaker(
                bind=engine_b, class_=AsyncSession, expire_on_commit=False
            )
            branch_id = "b-cas-r2"
            h = "H-initial"

            async with factory_a() as sess:
                sess.add(
                    ServerBranchModel(
                        id=branch_id,
                        server_id="srv-1",
                        name="r2-test",
                        head_commit_id=h,
                        status="active",
                        is_protected=False,
                        created_at=datetime.now(UTC),
                    )
                )
                await sess.commit()

            session_a = factory_a()
            branch_a = (
                await session_a.execute(
                    select(ServerBranchModel).where(ServerBranchModel.id == branch_id)
                )
            ).scalar_one()
            assert branch_a.head_commit_id == h

            async with factory_b() as session_b:
                res_b = await session_b.execute(
                    update(ServerBranchModel)
                    .where(
                        ServerBranchModel.id == branch_id,
                        ServerBranchModel.status != "archived",
                        ServerBranchModel.head_commit_id == h,
                    )
                    .values(head_commit_id="H-writer-B", status="active")
                    .execution_options(synchronize_session="fetch")
                )
                await session_b.commit()
                assert res_b.rowcount == 1

            cas_a_stmt = (
                update(ServerBranchModel)
                .where(
                    ServerBranchModel.id == branch_id,
                    ServerBranchModel.status != "archived",
                    ServerBranchModel.head_commit_id == h,
                )
                .values(head_commit_id="H-writer-A", status="active")
                .execution_options(synchronize_session="fetch")
            )

            outcome_kind = None
            rowcount_seen = None
            exc_seen: OperationalError | None = None
            try:
                res_a = await session_a.execute(cas_a_stmt)
                await session_a.flush()
                outcome_kind = "rowcount"
                rowcount_seen = res_a.rowcount
            except OperationalError as exc:
                outcome_kind = "operational_error"
                exc_seen = exc
            finally:
                await session_a.close()

            if outcome_kind == "rowcount":
                assert rowcount_seen == 0
            elif outcome_kind == "operational_error":
                orig = getattr(exc_seen, "orig", None)
                sqlite_code = getattr(orig, "sqlite_errorcode", None)
                sqlite_name = getattr(orig, "sqlite_errorname", None)
                assert sqlite_name == "SQLITE_BUSY_SNAPSHOT" or sqlite_code == 517
            else:
                pytest.fail(f"Unexpected outcome kind: {outcome_kind}")
        finally:
            await engine_a.dispose()
            await engine_b.dispose()


class TestRepoLeaseFencing:
    """Repo lease monotonic fencing, heartbeat renewal, flock serialization, and fail-closed checks."""  # noqa: E501

    SERVER_ID = "srv-lease"

    @pytest.fixture
    def lease_env(self) -> Iterator[tuple[Any, sessionmaker[Session]]]:
        with _sync_engine_for_isolated_db() as (engine, factory):
            yield engine, factory

    @staticmethod
    def _manager(
        sync_factory: sessionmaker[Session],
        tmp_path: Path,
        *,
        ttl_seconds: float = 30.0,
        heartbeat_interval_seconds: float = 10.0,
        wait_timeout_seconds: float = 5.0,
    ) -> RepoLeaseManager:
        return RepoLeaseManager(
            sync_session_factory=sync_factory,
            locks_dir=tmp_path / "locks",
            ttl_seconds=ttl_seconds,
            heartbeat_interval_seconds=heartbeat_interval_seconds,
            wait_timeout_seconds=wait_timeout_seconds,
        )

    @staticmethod
    def _force_expiry(engine: Any, server_id: str) -> None:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE server_repo_leases "
                    "SET expires_at = '2000-01-01 00:00:00.000' "
                    "WHERE server_id = :sid"
                ),
                {"sid": server_id},
            )

    @staticmethod
    def _host_repo(tmp_path: Path, server_id: str) -> tuple[HostStateLayout, Path, str]:
        layout = _make_layout(tmp_path)
        root = tmp_path / "servers" / server_id
        root.mkdir(parents=True)
        _write_file(root, "server.properties", "motd=Hello\n")
        result = GitRepositoryService(layout).initialize(server_id, root, _make_lockfile())
        return layout, root, result.main_sha

    @classmethod
    def _stale_token_error(cls) -> None:
        raise FencingTokenMismatchError(
            server_id=cls.SERVER_ID,
            expected_token=1,
            actual_token=99,
        )

    @POSIX_ONLY
    def test_fencing_token_monotonic_across_release_and_reacquire(
        self, lease_env: tuple[Any, sessionmaker[Session]], tmp_path: Path
    ) -> None:
        _, factory = lease_env
        manager = self._manager(factory, tmp_path)

        first = manager.try_acquire_sync(self.SERVER_ID, holder="a", ttl_seconds=30)
        assert first is not None and first.fencing_token == 1
        assert manager.try_acquire_sync(self.SERVER_ID, holder="b", ttl_seconds=30) is None
        assert manager.release_sync(first) is True

        second = manager.try_acquire_sync(self.SERVER_ID, holder="b", ttl_seconds=30)
        assert second is not None and second.fencing_token == 2
        assert manager.release_sync(second) is True

        third = manager.try_acquire_sync(self.SERVER_ID, holder="c", ttl_seconds=30)
        assert third is not None and third.fencing_token == 3
        assert manager.release_sync(third) is True

    @POSIX_ONLY
    def test_fencing_token_increments_after_expiry(
        self, lease_env: tuple[Any, sessionmaker[Session]], tmp_path: Path
    ) -> None:
        engine, factory = lease_env
        manager = self._manager(factory, tmp_path)

        first = manager.try_acquire_sync(self.SERVER_ID, holder="a", ttl_seconds=30)
        assert first is not None and first.fencing_token == 1
        self._force_expiry(engine, self.SERVER_ID)

        second = manager.try_acquire_sync(self.SERVER_ID, holder="b", ttl_seconds=30)
        assert second is not None and second.fencing_token == 2
        assert second.holder == "b"

    @POSIX_ONLY
    def test_assert_fencing_token_rejects_stale_released_and_expired(
        self, lease_env: tuple[Any, sessionmaker[Session]], tmp_path: Path
    ) -> None:
        engine, factory = lease_env
        manager = self._manager(factory, tmp_path)

        holder = manager.try_acquire_sync(self.SERVER_ID, holder="a", ttl_seconds=30)
        assert holder is not None

        with pytest.raises(FencingTokenMismatchError) as stale:
            manager.assert_fencing_token_sync(self.SERVER_ID, holder.fencing_token + 10)
        assert stale.value.http_status == 409
        assert stale.value.code == "FENCING_TOKEN_MISMATCH"
        assert stale.value.details["expected_token"] == holder.fencing_token + 10

        manager.assert_fencing_token_sync(self.SERVER_ID, holder.fencing_token)
        assert manager.release_sync(holder) is True
        with pytest.raises(FencingTokenMismatchError):
            manager.assert_fencing_token_sync(self.SERVER_ID, holder.fencing_token)

        expired = manager.try_acquire_sync(self.SERVER_ID, holder="b", ttl_seconds=30)
        assert expired is not None and expired.fencing_token == 2
        self._force_expiry(engine, self.SERVER_ID)
        with pytest.raises(FencingTokenMismatchError):
            manager.assert_fencing_token_sync(self.SERVER_ID, expired.fencing_token)

    @POSIX_ONLY
    def test_heartbeat_keeps_lease_alive(
        self,
        lease_env: tuple[Any, sessionmaker[Session]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _, factory = lease_env
        manager = self._manager(
            factory,
            tmp_path,
            ttl_seconds=0.15,
            heartbeat_interval_seconds=0.04,
        )
        renewals = 0
        renewed_past_ttl = threading.Event()
        orig_renew = manager._renew_sync

        def tracking_renew(tok: RepoLeaseToken, ttl: float) -> bool:
            nonlocal renewals
            ok = orig_renew(tok, ttl)
            if ok:
                renewals += 1
                if renewals >= 4:
                    renewed_past_ttl.set()
            return ok

        monkeypatch.setattr(manager, "_renew_sync", tracking_renew)

        with manager.acquire_sync(self.SERVER_ID, holder="hb", ttl_seconds=0.15) as token:
            assert renewed_past_ttl.wait(timeout=5.0)
            assert token.is_lost is False
            manager.assert_fencing_token_sync(self.SERVER_ID, token.fencing_token)

        with pytest.raises(FencingTokenMismatchError):
            manager.assert_fencing_token_sync(self.SERVER_ID, token.fencing_token)

    @POSIX_ONLY
    def test_flock_serializes_threads(
        self, lease_env: tuple[Any, sessionmaker[Session]], tmp_path: Path
    ) -> None:
        _, factory = lease_env
        first = self._manager(factory, tmp_path)
        second = self._manager(factory, tmp_path)
        order: list[str] = []
        entered = threading.Event()
        release = threading.Event()

        def worker(manager: RepoLeaseManager, name: str) -> None:
            with manager.acquire_sync(
                self.SERVER_ID, holder=name, wait_timeout=5.0, ttl_seconds=10.0
            ):
                order.append(f"{name}-enter")
                if name == "a":
                    entered.set()
                    release.wait(5.0)
                order.append(f"{name}-exit")

        thread_a = threading.Thread(target=worker, args=(first, "a"))
        thread_a.start()
        assert entered.wait(5.0)
        thread_b = threading.Thread(target=worker, args=(second, "b"))
        thread_b.start()
        thread_b.join(timeout=0.05)
        assert thread_b.is_alive()
        assert order == ["a-enter"]
        release.set()
        thread_a.join(5.0)
        thread_b.join(5.0)
        assert order == ["a-enter", "a-exit", "b-enter", "b-exit"]

    @POSIX_ONLY
    def test_flock_timeout_raises_repo_lease_timeout(
        self, lease_env: tuple[Any, sessionmaker[Session]], tmp_path: Path
    ) -> None:
        _, factory = lease_env
        first = self._manager(factory, tmp_path)
        second = self._manager(factory, tmp_path)

        with (
            first.acquire_sync(self.SERVER_ID, holder="a", ttl_seconds=10.0),
            pytest.raises(RepoLeaseTimeoutError) as timeout,
            second.acquire_sync(self.SERVER_ID, holder="b", wait_timeout=0.1, ttl_seconds=10.0),
        ):
            pass
        assert timeout.value.http_status == 409
        assert timeout.value.code == "REPO_LEASE_TIMEOUT"

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_async_try_acquire_and_assert(
        self, lease_env: tuple[Any, sessionmaker[Session]]
    ) -> None:
        _, sync_factory = lease_env
        manager = RepoLeaseManager(
            sync_session_factory=sync_factory,
            session_factory=database.session_factory,
            ttl_seconds=30.0,
        )
        first = await manager.try_acquire(self.SERVER_ID, holder="a", ttl_seconds=30)
        assert first is not None and first.fencing_token == 1
        assert await manager.try_acquire(self.SERVER_ID, holder="b") is None
        await manager.assert_fencing_token(self.SERVER_ID, first.fencing_token)
        assert await manager.release(first) is True
        with pytest.raises(FencingTokenMismatchError):
            await manager.assert_fencing_token(self.SERVER_ID, first.fencing_token)
        second = await manager.try_acquire(self.SERVER_ID, holder="b", ttl_seconds=30)
        assert second is not None and second.fencing_token == 2
        assert await manager.release(second) is True

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_lock_order_rejects_lifecycle_after_repo(
        self, lease_env: tuple[Any, sessionmaker[Session]], tmp_path: Path
    ) -> None:
        _, sync_factory = lease_env
        manager = RepoLeaseManager(
            sync_session_factory=sync_factory,
            session_factory=database.session_factory,
            locks_dir=tmp_path / "locks",
            ttl_seconds=30.0,
        )
        lifecycle = ServerLifecycleLeaseManager(session_factory=database.session_factory)
        async with manager.acquire(
            self.SERVER_ID, holder="repo", wait_timeout=2.0, ttl_seconds=10.0
        ):
            with pytest.raises(RuntimeError, match="Lock order violation"):
                async with lifecycle.acquire(self.SERVER_ID, holder="lifecycle", wait_timeout=0):
                    pass

    def test_non_sqlite_async_factory_without_sync_factory_fails_fast(self) -> None:
        fake_bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
        fake_factory = SimpleNamespace(kw={"bind": fake_bind})

        with pytest.raises(RuntimeError, match="sync_session_factory"):
            RepoLeaseManager(session_factory=fake_factory)  # type: ignore[arg-type]

    @POSIX_ONLY
    def test_clean_export_fails_closed_on_stale_fencing_token(self, tmp_path: Path) -> None:
        layout, root, sha = self._host_repo(tmp_path, self.SERVER_ID)
        request = CleanExportRequest(
            server_id=self.SERVER_ID,
            server_root=root,
            commit_sha=sha,
            destination=tmp_path / "export",
            lockfile=_make_lockfile(),
        )

        with pytest.raises(FencingTokenMismatchError):
            CleanExportService(layout).export(request, fencing_verifier=self._stale_token_error)

        assert not (tmp_path / "export").exists()

    @POSIX_ONLY
    def test_git_branch_mutations_fail_closed_on_stale_fencing_token(self, tmp_path: Path) -> None:
        layout, root, _ = self._host_repo(tmp_path, self.SERVER_ID)
        service = GitBranchService(layout)

        with pytest.raises(FencingTokenMismatchError):
            service.create_branch(
                self.SERVER_ID, root, "feature/x", fencing_verifier=self._stale_token_error
            )
        assert service.get_branch(self.SERVER_ID, root, "feature/x") is None

        service.create_branch(self.SERVER_ID, root, "kept")
        with pytest.raises(FencingTokenMismatchError):
            service.archive_branch(
                self.SERVER_ID, root, "kept", fencing_verifier=self._stale_token_error
            )
        assert service.get_branch(self.SERVER_ID, root, "kept") is not None

        service.create_branch(self.SERVER_ID, root, "to-delete")
        with pytest.raises(FencingTokenMismatchError):
            service.delete_branch(
                self.SERVER_ID, root, "to-delete", fencing_verifier=self._stale_token_error
            )
        assert service.get_branch(self.SERVER_ID, root, "to-delete") is not None


# ===========================================================================
# SECTION 3: Lockfile v2.1, Lockfile Service, Artifact CAS & Roundtrip, Manifest
# ===========================================================================


def _make_valid_lockfile_doc(**overrides: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "format": 2,
        "mc": "1.20.4",
        "loader": {"id": "paper", "version": "499"},
        "lec": {"key": "paper/1.20.4/499"},
        "modpack": {
            "source": "modrinth",
            "project_id": "P7dR8mSH",
            "version_id": "998R2rNP",
            "version_label": "1.4.2",
            "index_sha256": SAMPLE_SHA256,
        },
        "base_overrides": {"config/fancymenu/options.txt": SAMPLE_SHA256},
        "files": [
            {
                "path": "mods/example.jar",
                "sha256": SAMPLE_SHA256,
                "sha512": SAMPLE_SHA512,
                "sha1": SAMPLE_SHA1,
                "size": 1797522,
                "optional": False,
                "env_server": "required",
                "origin": "modrinth",
                "project_id": "P7dR8mSH",
                "version_id": "998R2rNP",
            }
        ],
    }
    doc.update(overrides)
    return doc


class TestLockfileV21:
    """Lockfile Format 2.1 domain model, parser, serializer, LEC grammar, and error secrecy."""

    def test_valid_minimal_doc(self) -> None:
        doc = {
            "format": 2,
            "mc": "1.20.4",
            "loader": {"id": "vanilla", "version": "1.20.4"},
            "base_overrides": {},
            "files": [],
        }
        lf = parse_lockfile(json.dumps(doc).encode("utf-8"))
        assert lf.format == 2
        assert lf.mc == "1.20.4"
        assert lf.loader.id == "vanilla"
        assert lf.loader.version == "1.20.4"
        assert len(lf.base_overrides) == 0
        assert len(lf.files) == 0
        assert lf.lec is None
        assert lf.modpack is None

    def test_valid_full_doc_roundtrip(self) -> None:
        lf = parse_lockfile(json.dumps(_make_valid_lockfile_doc()).encode("utf-8"))
        assert parse_lockfile(dump_lockfile(lf)) == lf

    @pytest.mark.parametrize(
        ("loader_id", "loader_ver", "lec_key"),
        [
            ("paper", "499", "paper/1.20.4/499"),
            ("fabric", "0.16.10", "fabric/1.20.4/0.16.10/1.0.1"),
            ("quilt", "0.26.0", "quilt/1.20.4/0.26.0"),
            ("neoforge", "20.4.80-beta", "neoforge/1.20.4/20.4.80-beta"),
            ("forge", "49.0.30", "forge/1.20.4/49.0.30"),
        ],
    )
    def test_valid_five_loaders(self, loader_id: str, loader_ver: str, lec_key: str) -> None:
        doc = _make_valid_lockfile_doc(
            loader={"id": loader_id, "version": loader_ver},
            lec={"key": lec_key},
        )
        lf = parse_lockfile(json.dumps(doc).encode("utf-8"))
        assert lf.loader.id == loader_id
        assert lf.lec is not None
        assert lf.lec.key == lec_key

    def test_valid_unicode_version_label(self) -> None:
        doc = _make_valid_lockfile_doc()
        doc["modpack"]["version_label"] = "v1.0-Über-🚀"
        lf = parse_lockfile(json.dumps(doc, ensure_ascii=False).encode("utf-8"))
        assert lf.modpack is not None
        assert lf.modpack.version_label == "v1.0-Über-🚀"

    def test_valid_all_origins_and_env_servers(self) -> None:
        for origin in Origin:
            doc = _make_valid_lockfile_doc()
            doc["files"][0]["origin"] = origin.value
            assert parse_lockfile(json.dumps(doc).encode("utf-8")).files[0].origin == origin

        for env_server in EnvServer:
            doc = _make_valid_lockfile_doc()
            doc["files"][0]["env_server"] = env_server.value
            assert parse_lockfile(json.dumps(doc).encode("utf-8")).files[0].env_server == env_server

    @pytest.mark.parametrize("bad_format", [1, 3, "2", 2.0, True, None])
    def test_reject_format_values(self, bad_format: Any) -> None:
        doc = _make_valid_lockfile_doc(format=bad_format)
        with pytest.raises(LockfileFormatError) as exc_info:
            parse_lockfile(json.dumps(doc).encode("utf-8"))
        assert exc_info.value.code == "LOCKFILE_FORMAT_UNSUPPORTED"

    def test_reject_missing_format(self) -> None:
        doc = _make_valid_lockfile_doc()
        del doc["format"]
        with pytest.raises(LockfileFormatError):
            parse_lockfile(json.dumps(doc).encode("utf-8"))

    def test_reject_legacy_format_2_missing_base_overrides(self) -> None:
        doc = _make_valid_lockfile_doc()
        del doc["base_overrides"]
        with pytest.raises(LockfileFormatError) as exc_info:
            parse_lockfile(json.dumps(doc).encode("utf-8"))
        assert exc_info.value.code == "LOCKFILE_FORMAT_UNSUPPORTED"

    @pytest.mark.parametrize("raw_input", [b"[]", b'"string"', b"123", b"null", b"", b"   \n\t"])
    def test_reject_top_level_non_object(self, raw_input: bytes) -> None:
        with pytest.raises((LockfileFormatError, LockfileInvalidError)):
            parse_lockfile(raw_input)

    @pytest.mark.parametrize("req_field", ["mc", "loader", "files"])
    def test_reject_missing_required_top_field(self, req_field: str) -> None:
        doc = _make_valid_lockfile_doc()
        del doc[req_field]
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(json.dumps(doc).encode("utf-8"))

    @pytest.mark.parametrize(
        ("field", "bad_val"),
        [
            ("mc", 1204),
            ("loader", "paper"),
            ("lec", "paper/1.20.4/499"),
            ("modpack", ["source", "modrinth"]),
            ("base_overrides", ["config/test.txt"]),
            ("files", {}),
        ],
    )
    def test_reject_wrong_top_field_types(self, field: str, bad_val: Any) -> None:
        doc = _make_valid_lockfile_doc(**{field: bad_val})
        with pytest.raises((LockfileInvalidError, LockfileFormatError)):
            parse_lockfile(json.dumps(doc).encode("utf-8"))

    def test_reject_loader_version_over_64(self) -> None:
        doc = _make_valid_lockfile_doc()
        doc["loader"]["version"] = "1" * 65
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(json.dumps(doc).encode("utf-8"))

    def test_loader_id_validation(self) -> None:
        for bad_id in ("Fabric", "a" * 33):
            doc = _make_valid_lockfile_doc()
            doc.pop("lec", None)
            doc["loader"]["id"] = bad_id
            with pytest.raises(LockfileInvalidError):
                parse_lockfile(json.dumps(doc).encode("utf-8"))

        doc = _make_valid_lockfile_doc()
        doc.pop("lec", None)
        doc["loader"]["id"] = "a" * 32
        assert parse_lockfile(json.dumps(doc).encode("utf-8")).loader.id == "a" * 32

    @pytest.mark.parametrize("bad_mc", ["1.20.4\n", "1.20.4\r", "1.20.4\t", "1.20.4\x00"])
    def test_reject_mc_control_characters(self, bad_mc: str) -> None:
        doc = _make_valid_lockfile_doc(mc=bad_mc)
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(json.dumps(doc).encode("utf-8"))

        with pytest.raises(LockfileInvalidError):
            LockfileV21(
                format=2,
                mc=bad_mc,
                loader=LoaderRef(id="paper", version="499"),
                base_overrides={},
                files=(),
            )

    def test_base_overrides_wrong_type_consistency(self) -> None:
        doc = _make_valid_lockfile_doc()
        doc["base_overrides"] = []
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(json.dumps(doc).encode("utf-8"))

        with pytest.raises(LockfileInvalidError):
            LockfileV21(
                format=2,
                mc="1.20.4",
                loader=LoaderRef(id="vanilla", version="1.20.4"),
                base_overrides=[],  # type: ignore[arg-type]
                files=(),
            )

    @pytest.mark.parametrize(
        "field_path",
        [
            "files_path",
            "base_overrides_key",
            "modpack_project_id",
            "modpack_version_id",
            "modpack_version_label",
            "files_project_id",
            "files_version_id",
        ],
    )
    def test_reject_lone_surrogates(self, field_path: str) -> None:
        doc = _make_valid_lockfile_doc()
        if field_path == "files_path":
            doc["files"][0]["path"] = "mods/test_\ud800.jar"
        elif field_path == "base_overrides_key":
            doc["base_overrides"] = {"config/test_\ud800.txt": SAMPLE_SHA256}
        elif field_path == "modpack_project_id":
            doc["modpack"]["project_id"] = "proj_\ud800"
        elif field_path == "modpack_version_id":
            doc["modpack"]["version_id"] = "ver_\ud800"
        elif field_path == "modpack_version_label":
            doc["modpack"]["version_label"] = "label_\ud800"
        elif field_path == "files_project_id":
            doc["files"][0]["project_id"] = "proj_\ud800"
        elif field_path == "files_version_id":
            doc["files"][0]["version_id"] = "ver_\ud800"

        with pytest.raises(LockfileInvalidError):
            parse_lockfile(json.dumps(doc).encode("utf-8"))

    @pytest.mark.parametrize("bad_val", [42, ["not_a_string"], {"nested": "obj"}])
    @pytest.mark.parametrize("target_field", ["project_id", "version_id"])
    def test_reject_non_str_project_version_id(self, bad_val: Any, target_field: str) -> None:
        doc = _make_valid_lockfile_doc()
        doc["files"][0][target_field] = bad_val
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(json.dumps(doc).encode("utf-8"))

    def test_reject_unknown_top_and_nested_keys(self) -> None:
        doc = _make_valid_lockfile_doc(extra_unknown_key=123)
        with pytest.raises(LockfileInvalidError) as exc_info:
            parse_lockfile(json.dumps(doc).encode("utf-8"))
        assert exc_info.value.code == "LOCKFILE_INVALID"

        for nested in ("loader", "lec", "modpack"):
            doc = _make_valid_lockfile_doc()
            doc[nested]["extra"] = "val"
            with pytest.raises(LockfileInvalidError):
                parse_lockfile(json.dumps(doc).encode("utf-8"))

        doc = _make_valid_lockfile_doc()
        doc["files"][0]["extra"] = "val"
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(json.dumps(doc).encode("utf-8"))

    @pytest.mark.parametrize("opt_field", ["sha512", "sha1", "project_id", "version_id"])
    def test_reject_null_in_optional_fields(self, opt_field: str) -> None:
        doc = _make_valid_lockfile_doc()
        doc["files"][0][opt_field] = None
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(json.dumps(doc).encode("utf-8"))

    @pytest.mark.parametrize(
        ("field", "bad_hash"),
        [
            ("sha512", "invalid_sha512"),
            ("sha512", "A" * 128),
            ("sha512", "0" * 127),
            ("sha1", "invalid_sha1"),
            ("sha1", "A" * 40),
            ("sha1", "0" * 39),
        ],
    )
    def test_reject_bad_hash_format_in_files(self, field: str, bad_hash: str) -> None:
        doc = _make_valid_lockfile_doc()
        doc["files"][0][field] = bad_hash
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(json.dumps(doc).encode("utf-8"))

    @pytest.mark.parametrize("bad_hash", ["invalid_sha256", "A" * 64, "0" * 63, "0" * 65])
    def test_reject_bad_modpack_index_sha256(self, bad_hash: str) -> None:
        doc = _make_valid_lockfile_doc()
        doc["modpack"]["index_sha256"] = bad_hash
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(json.dumps(doc).encode("utf-8"))

    @pytest.mark.parametrize("bad_size", [True, -1, 1.5, "100", 1e999])
    def test_reject_invalid_size(self, bad_size: Any) -> None:
        doc = _make_valid_lockfile_doc()
        doc["files"][0]["size"] = bad_size
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(json.dumps(doc).encode("utf-8"))

    @pytest.mark.parametrize("bad_opt", [0, 1, "true", None])
    def test_reject_invalid_optional_bool(self, bad_opt: Any) -> None:
        doc = _make_valid_lockfile_doc()
        doc["files"][0]["optional"] = bad_opt
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(json.dumps(doc).encode("utf-8"))

    @pytest.mark.parametrize("bad_hash", ["A" * 64, "a" * 63, "a" * 65, "g" * 64, None])
    def test_reject_bad_sha256(self, bad_hash: Any) -> None:
        doc = _make_valid_lockfile_doc()
        doc["files"][0]["sha256"] = bad_hash
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(json.dumps(doc).encode("utf-8"))

    def test_json_strictness_rejects_malformed_invalid_utf8_trailing_dup_nan_and_bom(self) -> None:
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(b'{"format": 2, ')
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(b"\xff\xfe\x00\x00")
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(json.dumps(_make_valid_lockfile_doc()).encode("utf-8") + b"   junk")
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(
                b'{"format": 2, "mc": "1.20.4", "mc": "1.20.4", '
                b'"loader": {"id": "vanilla", "version": "1.20.4"}, '
                b'"base_overrides": {}, "files": []}'
            )
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(
                b'{"format": 2, "mc": "1.20.4", "loader": {"id": "vanilla", "version": "1.20.4"}, '
                b'"base_overrides": {"a.txt": "'
                + SAMPLE_SHA256.encode("utf-8")
                + b'", "a.txt": "'
                + SAMPLE_SHA256.encode("utf-8")
                + b'"}, "files": []}'
            )
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(
                b'{"format": 2, "mc": "1.20.4", '
                b'"loader": {"id": "vanilla", "version": "1.20.4"}, '
                b'"base_overrides": {}, '
                b'"files": [{"path": "mods/a.jar", "sha256": "'
                + SAMPLE_SHA256.encode("utf-8")
                + b'", "size": NaN, "optional": false, '
                b'"env_server": "required", "origin": "modrinth"}]}'
            )
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(b"\xef\xbb\xbf" + json.dumps(_make_valid_lockfile_doc()).encode("utf-8"))

    @pytest.mark.parametrize(
        "bad_path",
        [
            "/mods/test.jar",
            "mods/../test.jar",
            "./mods/test.jar",
            "mods//test.jar",
            "mods\\test.jar",
            "mods:test.jar",
            "mods/test.jar\x00",
            "mods/test.jar\n",
            "mods/test.jar ",
            "mods/test.jar.",
            "mods/test.%2e%2e.jar",
            "mods/test%2f.jar",
            "mods/test%5c.jar",
            "mods/test%00.jar",
        ],
    )
    def test_reject_hostile_paths_in_files(self, bad_path: str) -> None:
        doc = _make_valid_lockfile_doc()
        doc["files"][0]["path"] = bad_path
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(json.dumps(doc).encode("utf-8"))

    def test_reject_duplicate_path_and_casefold_collisions(self) -> None:
        # Exact duplicate in files
        doc = _make_valid_lockfile_doc()
        doc["files"].append(copy.deepcopy(doc["files"][0]))
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(json.dumps(doc).encode("utf-8"))

        # Casefold collision in files
        doc = _make_valid_lockfile_doc()
        f2 = copy.deepcopy(doc["files"][0])
        f2["path"] = "MODS/example.jar"
        doc["files"].append(f2)
        with pytest.raises(CaseCollisionError) as exc_info:
            parse_lockfile(json.dumps(doc).encode("utf-8"))
        assert exc_info.value.code == "CASE_COLLISION"

        # Exact collision between files and base_overrides
        doc = _make_valid_lockfile_doc()
        doc["base_overrides"]["mods/example.jar"] = SAMPLE_SHA256
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(json.dumps(doc).encode("utf-8"))

        # Casefold collision between files and base_overrides
        doc = _make_valid_lockfile_doc()
        doc["base_overrides"]["MODS/EXAMPLE.JAR"] = SAMPLE_SHA256
        with pytest.raises(CaseCollisionError):
            parse_lockfile(json.dumps(doc).encode("utf-8"))

        # Casefold collision within base_overrides
        doc = _make_valid_lockfile_doc()
        doc["base_overrides"] = {"config/A.txt": SAMPLE_SHA256, "config/a.txt": SAMPLE_SHA256}
        with pytest.raises(CaseCollisionError):
            parse_lockfile(json.dumps(doc).encode("utf-8"))

    @pytest.mark.parametrize(
        ("path_a", "path_b"),
        [
            ("config/groß.txt", "config/gross.txt"),
            ("config/\ufb01le.txt", "config/file.txt"),
        ],
    )
    def test_casefold_unicode_and_ligature_collisions(self, path_a: str, path_b: str) -> None:
        doc = _make_valid_lockfile_doc()
        doc["files"] = [
            {
                "path": path_a,
                "sha256": SAMPLE_SHA256,
                "size": 10,
                "optional": False,
                "env_server": "required",
                "origin": "override",
            },
            {
                "path": path_b,
                "sha256": SAMPLE_SHA256,
                "size": 10,
                "optional": False,
                "env_server": "required",
                "origin": "override",
            },
        ]
        with pytest.raises(CaseCollisionError):
            parse_lockfile(json.dumps(doc).encode("utf-8"))

    def test_reject_non_nfc_path(self) -> None:
        doc = _make_valid_lockfile_doc()
        doc["files"][0]["path"] = "config/e\u0301.txt"
        with pytest.raises(LockfileInvalidError):
            parse_lockfile(json.dumps(doc).encode("utf-8"))

    @pytest.mark.parametrize(
        ("key", "expected_loader", "expected_mc", "expected_ver", "expected_inst"),
        [
            ("paper/1.20.4/499", "paper", "1.20.4", "499", None),
            ("fabric/1.20.4/0.16.10/1.0.1", "fabric", "1.20.4", "0.16.10", "1.0.1"),
            ("quilt/1.20.4/0.26.0", "quilt", "1.20.4", "0.26.0", None),
            ("neoforge/1.20.4/20.4.80-beta", "neoforge", "1.20.4", "20.4.80-beta", None),
            ("forge/1.20.4/49.0.30", "forge", "1.20.4", "49.0.30", None),
        ],
    )
    def test_parse_lec_key_valid(
        self,
        key: str,
        expected_loader: str,
        expected_mc: str,
        expected_ver: str,
        expected_inst: str | None,
    ) -> None:
        parts = parse_lec_key(key)
        assert parts.loader == expected_loader
        assert parts.mc == expected_mc
        assert parts.version == expected_ver
        assert parts.installer == expected_inst
        assert parts.loader_version == expected_ver

    @pytest.mark.parametrize(
        "bad_key",
        [
            "unknown/1.20.4/1",
            "paper/1.20.4",
            "paper/1.20.4/499/extra",
            "fabric/1.20.4/0.16.10",
            "paper/1.20.4/0",
            "paper/1.20.4/012",
            "paper/1.20.4/-5",
            "paper/not_a_version/499",
            "paper/1.20.4/%20",
            "paper/1.20.4/build..",
            "paper/1.20.4/" + "a" * 65,
            "a" * 260,
        ],
    )
    def test_parse_lec_key_invalid(self, bad_key: str) -> None:
        with pytest.raises(LockfileInvalidError):
            parse_lec_key(bad_key)

    def test_lec_consistency_checks(self) -> None:
        for overrides in (
            {"loader": {"id": "paper", "version": "499"}, "lec": {"key": "quilt/1.20.4/499"}},
            {
                "mc": "1.20.4",
                "loader": {"id": "paper", "version": "499"},
                "lec": {"key": "paper/1.21.1/499"},
            },
            {"loader": {"id": "paper", "version": "500"}, "lec": {"key": "paper/1.20.4/499"}},
        ):
            with pytest.raises(LockfileInvalidError):
                parse_lockfile(json.dumps(_make_valid_lockfile_doc(**overrides)).encode("utf-8"))

        # Fabric installer version is independent of loader version
        doc = _make_valid_lockfile_doc(
            loader={"id": "fabric", "version": "0.16.10"},
            lec={"key": "fabric/1.20.4/0.16.10/some-other-installer"},
        )
        lf = parse_lockfile(json.dumps(doc).encode("utf-8"))
        assert lf.loader.version == "0.16.10"
        assert lf.lec is not None and lf.lec.key == "fabric/1.20.4/0.16.10/some-other-installer"

    def test_dump_lockfile_determinism_and_golden_bytes(self) -> None:
        lf = LockfileV21(
            format=2,
            mc="1.20.4",
            loader=LoaderRef(id="vanilla", version="1.20.4"),
            base_overrides={"z.txt": SAMPLE_SHA256, "a.txt": SAMPLE_SHA256},
            files=(
                LockfileFile(
                    path="mods/b.jar",
                    sha256=SAMPLE_SHA256,
                    size=200,
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.MODRINTH,
                ),
                LockfileFile(
                    path="mods/a.jar",
                    sha256=SAMPLE_SHA256,
                    size=100,
                    optional=True,
                    env_server=EnvServer.OPTIONAL,
                    origin=Origin.USER,
                ),
            ),
        )
        b1 = dump_lockfile(lf)
        assert b1 == dump_lockfile(lf)
        assert b1.endswith(b"\n")
        parsed_doc = json.loads(b1.decode("utf-8"))
        assert list(parsed_doc["base_overrides"].keys()) == ["a.txt", "z.txt"]
        assert [f["path"] for f in parsed_doc["files"]] == ["mods/b.jar", "mods/a.jar"]

        minimal = LockfileV21(
            format=2,
            mc="1.20.4",
            loader=LoaderRef(id="paper", version="499"),
            base_overrides={},
            files=(),
        )
        expected = (
            b"{\n"
            b'  "format": 2,\n'
            b'  "mc": "1.20.4",\n'
            b'  "loader": {\n'
            b'    "id": "paper",\n'
            b'    "version": "499"\n'
            b"  },\n"
            b'  "base_overrides": {},\n'
            b'  "files": []\n'
            b"}\n"
        )
        assert dump_lockfile(minimal) == expected

    def test_error_secrecy_sentinels_and_10k_bounded_details(self) -> None:
        sentinel_source = "SECRET_SOURCE_TOKEN_12345"
        sentinel_proj = "SECRET_PROJ_99999"
        sentinel_ver = "SECRET_VER_88888"
        sentinel_label = "SECRET_LABEL_77777"

        with pytest.raises(LockfileInvalidError) as exc_info:
            ModpackRef(
                source=sentinel_source,
                project_id=sentinel_proj,
                version_id=sentinel_ver,
                version_label=sentinel_label + "\x00",
                index_sha256=SAMPLE_SHA256,
            )
        err_str, err_repr = str(exc_info.value), repr(exc_info.value)
        for s in (sentinel_label, sentinel_source, sentinel_proj, sentinel_ver):
            assert s not in err_str and s not in err_repr

        sentinel = "PLANTED_SECRET_SENTINEL_98765"
        doc_a = _make_valid_lockfile_doc()
        doc_a["files"][0]["path"] = "mods/" + "p" * 5000 + sentinel + "q" * 5000 + "/../bad"
        with pytest.raises(LockfileInvalidError) as exc_a:
            parse_lockfile(json.dumps(doc_a).encode("utf-8"))

        k_b = "dup_" + "d" * 5000 + sentinel + "e" * 5000
        raw_b = (
            f'{{"format": 2, "mc": "1.20.4", "loader": {{"id": "paper", "version": "499"}}, '
            f'"base_overrides": {{}}, "files": [], "{k_b}": 1, "{k_b}": 2}}'
        ).encode()
        with pytest.raises(LockfileInvalidError) as exc_b:
            parse_lockfile(raw_b)

        k_c = "unk_" + "u" * 5000 + sentinel + "v" * 5000
        raw_c = (
            f'{{"format": 2, "mc": "1.20.4", "loader": {{"id": "paper", "version": "499"}}, '
            f'"base_overrides": {{}}, "files": [], "{k_c}": 1}}'
        ).encode()
        with pytest.raises(LockfileInvalidError) as exc_c:
            parse_lockfile(raw_c)

        p1 = "mods/" + "c" * 5000 + sentinel + "w" * 5000 + ".jar"
        p2 = "mods/" + "C" * 5000 + sentinel + "w" * 5000 + ".jar"
        doc_d = _make_valid_lockfile_doc()
        doc_d["files"] = [
            {
                "path": p1,
                "sha256": SAMPLE_SHA256,
                "size": 10,
                "optional": False,
                "env_server": "required",
                "origin": "override",
            },
            {
                "path": p2,
                "sha256": SAMPLE_SHA256,
                "size": 10,
                "optional": False,
                "env_server": "required",
                "origin": "override",
            },
        ]
        with pytest.raises(CaseCollisionError) as exc_d:
            parse_lockfile(json.dumps(doc_d).encode("utf-8"))

        for exc in (exc_a.value, exc_b.value, exc_c.value, exc_d.value):
            assert len(str(exc)) < 1000
            assert sentinel not in str(exc) and sentinel not in repr(exc)
            if hasattr(exc, "details") and exc.details:
                for val in exc.details.values():
                    if isinstance(val, str):
                        assert len(val) <= 128
                        assert sentinel not in val


class TestLockfileServiceAndAtomicWrite:
    """Authoritative host lockfile service, atomic private write, and Windows portability."""

    @pytest.fixture
    def lf_layout(self, tmp_path: Path) -> HostStateLayout:
        return _make_layout(tmp_path, ensure=False)

    @pytest.fixture
    def lf_service(self, lf_layout: HostStateLayout) -> LockfileService:
        return LockfileService(lf_layout)

    @pytest.fixture
    def sample_lockfile(self) -> LockfileV21:
        return parse_lockfile(json.dumps(_make_valid_lockfile_doc()).encode("utf-8"))

    def test_missing_lockfile_returns_none(self, lf_service: LockfileService) -> None:
        assert lf_service.exists("srv-1") is False
        assert lf_service.read("srv-1") is None

    def test_write_read_round_trip_preserves_all_fields(
        self, lf_service: LockfileService, sample_lockfile: LockfileV21
    ) -> None:
        written_path = lf_service.write("srv-1", sample_lockfile)
        assert written_path.exists()
        assert lf_service.exists("srv-1") is True

        loaded = lf_service.read("srv-1")
        assert loaded == sample_lockfile

    @POSIX_ONLY
    def test_file_and_parent_modes_on_posix(
        self, lf_service: LockfileService, sample_lockfile: LockfileV21
    ) -> None:
        written_path = lf_service.write("srv-perms", sample_lockfile)
        parent = written_path.parent
        assert stat.S_IMODE(written_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(parent.stat().st_mode) == 0o700

        os.chmod(parent, 0o755)
        assert stat.S_IMODE(parent.stat().st_mode) == 0o755
        lf_service.write("srv-perms", sample_lockfile)
        assert stat.S_IMODE(parent.stat().st_mode) == 0o700

    def test_deterministic_bytes(
        self, lf_service: LockfileService, sample_lockfile: LockfileV21
    ) -> None:
        bytes1 = lf_service.write("srv-det", sample_lockfile).read_bytes()
        bytes2 = lf_service.write("srv-det", sample_lockfile).read_bytes()
        assert bytes1 == bytes2 == dump_lockfile(sample_lockfile)

    def test_malformed_truncated_content_raises_domain_exception(
        self, lf_service: LockfileService, sample_lockfile: LockfileV21
    ) -> None:
        written_path = lf_service.write("srv-malformed", sample_lockfile)
        original_bytes = written_path.read_bytes()

        malformed_bytes = b'{"format": 2, "mc":'
        written_path.write_bytes(malformed_bytes)
        with pytest.raises((LockfileFormatError, LockfileInvalidError)):
            lf_service.read("srv-malformed")
        assert written_path.read_bytes() == malformed_bytes

        written_path.write_bytes(original_bytes)
        assert lf_service.read("srv-malformed") == sample_lockfile

    def test_oversized_file_rejected(
        self, lf_service: LockfileService, sample_lockfile: LockfileV21
    ) -> None:
        written_path = lf_service.write("srv-oversized", sample_lockfile)
        oversized = b" " * (MAX_LOCKFILE_BYTES + 1)
        written_path.write_bytes(oversized)

        with pytest.raises(LockfileServiceError, match="exceeds maximum size"):
            lf_service.read("srv-oversized")
        assert written_path.read_bytes() == oversized

    def test_atomic_replace_failure_preserves_existing_and_cleans_tmp(
        self, lf_service: LockfileService, sample_lockfile: LockfileV21
    ) -> None:
        written_path = lf_service.write("srv-atomic-fail", sample_lockfile)
        parent = written_path.parent
        assert list(parent.glob(".*.tmp")) == []
        original_bytes = written_path.read_bytes()

        updated_doc = {
            "format": 2,
            "mc": "1.20.2",
            "loader": {"id": "paper", "version": "500"},
            "lec": {"key": "paper/1.20.2/500"},
            "base_overrides": {},
            "files": [],
        }
        updated_lockfile = parse_lockfile(json.dumps(updated_doc).encode("utf-8"))

        with (
            patch("os.replace", side_effect=OSError("Disk write error")),
            pytest.raises(LockfileServiceError, match="Failed to write lockfile"),
        ):
            lf_service.write("srv-atomic-fail", updated_lockfile)

        assert written_path.read_bytes() == original_bytes
        assert lf_service.read("srv-atomic-fail") == sample_lockfile
        assert list(parent.glob(".*.tmp")) == []

    @POSIX_ONLY
    def test_symlinked_parent_rejected_on_write(
        self,
        lf_layout: HostStateLayout,
        lf_service: LockfileService,
        sample_lockfile: LockfileV21,
        tmp_path: Path,
    ) -> None:
        parent = lf_layout.server_meta_dir("srv-sym-parent")
        parent.parent.mkdir(parents=True, exist_ok=True)
        target_dir = tmp_path / "outside_dir"
        target_dir.mkdir(parents=True, exist_ok=True)
        os.symlink(target_dir, parent)

        with pytest.raises(LockfileServiceError, match="Parent directory is a symlink"):
            lf_service.write("srv-sym-parent", sample_lockfile)

        assert list(parent.glob(".*.tmp")) == []
        assert list(target_dir.glob(".*.tmp")) == []

    @POSIX_ONLY
    def test_symlinked_server_meta_rejected_on_write(
        self,
        lf_layout: HostStateLayout,
        lf_service: LockfileService,
        sample_lockfile: LockfileV21,
        tmp_path: Path,
    ) -> None:
        target_dir = tmp_path / "outside_meta"
        target_dir.mkdir(parents=True, exist_ok=True)
        lf_layout.root.mkdir(parents=True, exist_ok=True)
        if lf_layout.server_meta.exists():
            lf_layout.server_meta.rmdir()
        os.symlink(target_dir, lf_layout.server_meta)

        with pytest.raises(LockfileServiceError, match="server_meta is a symlink"):
            lf_service.write("srv-meta-sym", sample_lockfile)

        assert list(target_dir.glob(".*.tmp")) == []
        assert list(tmp_path.glob(".*.tmp")) == []

    @POSIX_ONLY
    def test_symlinked_lockfile_rejected_on_read_and_write(
        self, lf_service: LockfileService, sample_lockfile: LockfileV21, tmp_path: Path
    ) -> None:
        lockfile_path = lf_service.path_for("srv-sym-file")
        lockfile_path.parent.mkdir(parents=True, exist_ok=True)
        target_file = tmp_path / "outside.json"
        target_file.write_bytes(dump_lockfile(sample_lockfile))
        os.symlink(target_file, lockfile_path)

        assert lf_service.exists("srv-sym-file") is False
        with pytest.raises(LockfileServiceError, match="Failed to open lockfile"):
            lf_service.read("srv-sym-file")
        with pytest.raises(LockfileServiceError, match="Destination is a symlink"):
            lf_service.write("srv-sym-file", sample_lockfile)
        assert list(lockfile_path.parent.glob(".*.tmp")) == []

    @pytest.mark.parametrize(
        "invalid_id",
        [
            "",
            "../escape",
            "a/b",
            "a\\b",
            "CON",
            "PRN",
            "AUX",
            "NUL",
            "COM1",
            "LPT1",
            "has space",
            ".hidden",
            "a" * 65,
        ],
    )
    def test_server_id_validation_rejects_illegal_segments(
        self, lf_service: LockfileService, sample_lockfile: LockfileV21, invalid_id: str
    ) -> None:
        for action in (
            lambda: lf_service.path_for(invalid_id),
            lambda: lf_service.exists(invalid_id),
            lambda: lf_service.read(invalid_id),
            lambda: lf_service.write(invalid_id, sample_lockfile),
        ):
            with pytest.raises(InvalidValueError):
                action()

    def test_atomic_write_private_byte_count_modes_and_overwrite(self, tmp_path: Path) -> None:
        target = tmp_path / "private.txt"
        content = "hello world \u2603"
        written_len = atomic_write_private(target, content, mode=0o600)
        assert written_len == len(content.encode("utf-8"))
        assert target.read_text(encoding="utf-8") == content
        if os.name == "posix":
            assert stat.S_IMODE(target.stat().st_mode) == 0o600

        atomic_write_private(target, b"new updated content")
        assert target.read_bytes() == b"new updated content"

    @POSIX_ONLY
    def test_atomic_write_private_rejects_symlink_destination_and_parent(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "target.txt"
        target.write_bytes(b"target")
        symlink = tmp_path / "link.txt"
        os.symlink(target, symlink)

        with pytest.raises(SymlinkEscapeError, match="Destination is a symlink"):
            atomic_write_private(symlink, b"exploit")
        assert target.read_bytes() == b"target"
        assert list(tmp_path.glob(".*.tmp")) == []

        real_dir = tmp_path / "real_dir"
        real_dir.mkdir()
        symlink_dir = tmp_path / "sym_dir"
        os.symlink(real_dir, symlink_dir)
        with pytest.raises(SymlinkEscapeError, match="Parent directory is a symlink"):
            atomic_write_private(symlink_dir / "file.txt", b"exploit")
        assert list(real_dir.glob(".*.tmp")) == []
        assert list(tmp_path.glob(".*.tmp")) == []

    def test_atomic_write_private_cleans_tmp_on_failure(self, tmp_path: Path) -> None:
        target = tmp_path / "fail.txt"
        with (
            patch("os.replace", side_effect=OSError("Replace failed")),
            pytest.raises(OSError, match="Replace failed"),
        ):
            atomic_write_private(target, b"some content")
        assert list(tmp_path.glob(".*.tmp")) == []
        assert not target.exists()

    def test_windows_portability_no_posix_only_imports_and_simulated_nt(
        self, lf_layout: HostStateLayout, sample_lockfile: LockfileV21
    ) -> None:
        forbidden = ("fcntl", "pwd", "grp", "termios", "resource")
        for mod in (lockfile_service_mod, fs_atomic_mod):
            for name in forbidden:
                assert not hasattr(mod, name)
                assert name not in sys.modules or mod.__dict__.get(name) is None
            source = inspect.getsource(mod)
            for name in forbidden:
                assert f"import {name}" not in source

        service = LockfileService(lf_layout)
        with patch("os.name", "nt"):
            written_path = service.write("srv-win-test", sample_lockfile)
            assert written_path.exists()
            assert service.exists("srv-win-test") is True
            assert service.read("srv-win-test") == sample_lockfile


class TestArtifactCasAndRoundtrip:
    """Host-level SHA-256 ArtifactCas security, atomicity, concurrency, and lockfile roundtrip."""

    HELLO_BYTES = b"hello world\n"
    HELLO_SHA256 = hashlib.sha256(HELLO_BYTES).hexdigest()
    EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()

    @pytest.mark.parametrize(
        "bad_digest",
        ["..", "/", "a/b", "A" * 64, "a" * 63, "a" * 65, "g" * 64, "", 12345, None],
    )
    def test_digest_validation_methods(self, tmp_path: Path, bad_digest: Any) -> None:
        cas = ArtifactCas(tmp_path / "cas")
        with pytest.raises(CasInvalidDigestError):
            cas.has(bad_digest)
        with pytest.raises(CasInvalidDigestError):
            cas.open_blob(bad_digest)
        with pytest.raises(CasInvalidDigestError):
            cas.blob_path(bad_digest)

    def test_constructor_no_disk_io_and_error_secrecy_and_non_posix_guard(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cas_path = tmp_path / "no_io_cas"
        cas = ArtifactCas(cas_path)
        assert not cas_path.exists()
        assert cas.root.is_absolute()

        with pytest.raises(CasInvalidDigestError) as exc_info:
            cas.has("g" * 64)
        assert exc_info.value.digest == "g" * 64
        assert exc_info.value.details["digest"] == "g" * 64

        with pytest.raises(CasInvalidDigestError) as exc_long:
            cas.has("a" * 10000)
        assert len(exc_long.value.digest) <= 128
        assert len(exc_long.value.details["digest"]) <= 128
        assert len(str(exc_long.value)) < 1000

        monkeypatch.setattr(cas_module.os, "name", "nt")
        with pytest.raises(CasUnsupportedPlatformError):
            cas.has(self.HELLO_SHA256)
        with pytest.raises(CasUnsupportedPlatformError):
            cas.open_blob(self.HELLO_SHA256)
        with pytest.raises(CasUnsupportedPlatformError):
            cas.put_bytes(self.HELLO_BYTES)
        assert not cas_path.exists()

    @POSIX_ONLY
    def test_put_bytes_file_zero_byte_and_5mib(self, tmp_path: Path) -> None:
        cas = ArtifactCas(tmp_path / "cas")
        digest = cas.put_bytes(self.HELLO_BYTES)
        assert digest == self.HELLO_SHA256
        assert cas.has(digest)
        with cas.open_blob(digest) as f:
            assert f.read() == self.HELLO_BYTES

        src = tmp_path / "src_hello.txt"
        src.write_bytes(self.HELLO_BYTES)
        assert cas.put_file(src) == self.HELLO_SHA256

        empty_src = tmp_path / "empty.txt"
        empty_src.write_bytes(b"")
        empty_digest = cas.put_file(empty_src)
        assert empty_digest == self.EMPTY_SHA256
        with cas.open_blob(empty_digest) as f:
            assert f.read() == b""

        large_data = b"X" * (5 * 1024 * 1024)
        large_src = tmp_path / "large.bin"
        large_src.write_bytes(large_data)
        large_digest = cas.put_file(large_src)
        assert large_digest == hashlib.sha256(large_data).hexdigest()
        target_path = cas.blob_path(large_digest)
        assert target_path == cas.root / "sha256" / large_digest[:2] / large_digest
        assert target_path.stat().st_size == len(large_data)

    @POSIX_ONLY
    def test_dedupe_put_twice_preserves_inode_and_mtime(self, tmp_path: Path) -> None:
        cas = ArtifactCas(tmp_path / "cas")
        digest1 = cas.put_bytes(self.HELLO_BYTES)
        blob = cas.blob_path(digest1)
        past = time.time() - 60
        os.utime(blob, (past, past))
        st1 = blob.stat()

        digest2 = cas.put_bytes(self.HELLO_BYTES)
        st2 = blob.stat()
        assert digest1 == digest2
        assert (st1.st_ino, st1.st_mtime_ns) == (st2.st_ino, st2.st_mtime_ns)

        src = tmp_path / "src.txt"
        src.write_bytes(self.HELLO_BYTES)
        assert cas.put_file(src) == digest1
        assert list((cas.root / ".tmp").glob("*.part")) == []

    @POSIX_ONLY
    def test_atomicity_replace_fsync_and_enospc_failures_clean_tmp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cas = ArtifactCas(tmp_path / "cas")
        final_blob = cas.root / "sha256" / self.HELLO_SHA256[:2] / self.HELLO_SHA256

        with monkeypatch.context() as mp:
            mp.setattr(
                os,
                "replace",
                lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.EIO, "replace err")),
            )
            with pytest.raises(CasWriteError):
                cas.put_bytes(self.HELLO_BYTES)
            assert not final_blob.exists()
            assert list((cas.root / ".tmp").glob("*.part")) == []

        with monkeypatch.context() as mp:
            mp.setattr(
                os,
                "fsync",
                lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.EIO, "fsync err")),
            )
            with pytest.raises(CasWriteError):
                cas.put_bytes(self.HELLO_BYTES)
            assert not final_blob.exists()
            assert list((cas.root / ".tmp").glob("*.part")) == []

        with monkeypatch.context() as mp:
            mp.setattr(
                os,
                "write",
                lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.ENOSPC, "disk full")),
            )
            with pytest.raises(InsufficientStorageError) as exc_info:
                cas.put_bytes(self.HELLO_BYTES)
            assert exc_info.value.code == "INSUFFICIENT_STORAGE"
            assert not final_blob.exists()
            assert list((cas.root / ".tmp").glob("*.part")) == []

    @POSIX_ONLY
    def test_concurrent_same_and_different_payloads(self, tmp_path: Path) -> None:
        cas = ArtifactCas(tmp_path / "cas")
        payload = b"CONCURRENT_CONTENT_" * 1000
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            same_results = list(pool.map(lambda _: cas.put_bytes(payload), range(8)))
            diff_results = dict(
                pool.map(lambda i: (i, cas.put_bytes(f"payload_{i}".encode())), range(8))
            )

        expected = hashlib.sha256(payload).hexdigest()
        assert all(r == expected for r in same_results)
        with cas.open_blob(expected) as f:
            assert f.read() == payload
        assert list((cas.root / ".tmp").glob("*.part")) == []

        for i, digest in diff_results.items():
            data = f"payload_{i}".encode()
            assert digest == hashlib.sha256(data).hexdigest()
            with cas.open_blob(digest) as f:
                assert f.read() == data

    @POSIX_ONLY
    def test_corruption_detection_and_quarantine(self, tmp_path: Path) -> None:
        cas = ArtifactCas(tmp_path / "cas")
        digest = cas.put_bytes(self.HELLO_BYTES)
        blob = cas.blob_path(digest)
        os.chmod(blob, 0o600)
        blob.write_bytes(b"corrupted content")
        os.chmod(blob, 0o400)

        assert cas.has(digest) is True
        with pytest.raises(CasCorruptionError) as exc_info:
            cas.open_blob(digest)
        assert exc_info.value.code == "CAS_CORRUPTION"

        assert cas.put_bytes(self.HELLO_BYTES) == digest
        with cas.open_blob(digest) as f:
            assert f.read() == self.HELLO_BYTES

        q_files = list((cas.root / "quarantine" / "sha256" / digest[:2]).glob(f"{digest}.*"))
        assert len(q_files) == 1
        assert q_files[0].read_bytes() == b"corrupted content"

    @POSIX_ONLY
    def test_quarantine_replace_failure_leaves_corrupt_blob(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cas = ArtifactCas(tmp_path / "cas")
        digest = cas.put_bytes(self.HELLO_BYTES)
        blob = cas.blob_path(digest)
        os.chmod(blob, 0o600)
        blob.write_bytes(b"corrupt")
        os.chmod(blob, 0o400)

        monkeypatch.setattr(
            os,
            "replace",
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.EIO, "quarantine replace")),
        )
        with pytest.raises(CasWriteError):
            cas.put_bytes(self.HELLO_BYTES)
        assert blob.exists() and blob.read_bytes() == b"corrupt"

    @POSIX_ONLY
    def test_containment_symlinks_missing_root_and_file_root(self, tmp_path: Path) -> None:
        # Symlinked root
        real_root = tmp_path / "real_cas"
        real_root.mkdir()
        sym_root = tmp_path / "sym_cas"
        sym_root.symlink_to(real_root)
        sym_cas = ArtifactCas(sym_root)
        for op in (
            lambda: sym_cas.put_bytes(self.HELLO_BYTES),
            lambda: sym_cas.open_blob(self.HELLO_SHA256),
            lambda: sym_cas.blob_path(self.HELLO_SHA256),
            lambda: sym_cas.has(self.HELLO_SHA256),
        ):
            with pytest.raises(CasContainmentError):
                op()

        # Symlinked ancestor
        real_base = tmp_path / "real_base"
        real_base.mkdir()
        a_link = tmp_path / "a_link"
        a_link.symlink_to(real_base)
        with pytest.raises(CasContainmentError):
            ArtifactCas(a_link / "sub" / "cas").put_bytes(self.HELLO_BYTES)
        assert not (real_base / "sub").exists()

        # Symlinked final blob
        cas = ArtifactCas(tmp_path / "cas_final_sym")
        prefix_dir = cas.root / "sha256" / self.HELLO_SHA256[:2]
        prefix_dir.mkdir(parents=True, mode=0o700)
        outside = tmp_path / "outside.txt"
        outside.write_bytes(b"secret file")
        (prefix_dir / self.HELLO_SHA256).symlink_to(outside)
        with pytest.raises(CasContainmentError):
            cas.open_blob(self.HELLO_SHA256)
        with pytest.raises(CasContainmentError):
            cas.put_bytes(self.HELLO_BYTES)
        assert outside.read_bytes() == b"secret file"

        # Symlinked prefix & dangling final blob_path
        cas2 = ArtifactCas(tmp_path / "cas_prefix_sym")
        prefix2 = cas2.root / "sha256" / self.HELLO_SHA256[:2]
        prefix2.parent.mkdir(parents=True, mode=0o700)
        real_prefix = tmp_path / "real_prefix"
        real_prefix.mkdir(mode=0o700)
        prefix2.symlink_to(real_prefix)
        with pytest.raises(CasContainmentError):
            cas2.blob_path(self.HELLO_SHA256)

        prefix2.unlink()
        prefix2.mkdir(mode=0o700)
        (prefix2 / self.HELLO_SHA256).symlink_to(tmp_path / "nonexistent_target")
        with pytest.raises(CasContainmentError):
            cas2.blob_path(self.HELLO_SHA256)

        # Missing root & file root & symlink source
        missing_cas = ArtifactCas(tmp_path / "nonexistent_cas")
        assert missing_cas.has(self.HELLO_SHA256) is False
        with pytest.raises(CasBlobNotFoundError):
            missing_cas.open_blob(self.HELLO_SHA256)

        file_root = tmp_path / "file_root"
        file_root.write_bytes(b"not a dir")
        with pytest.raises(CasCorruptionError):
            ArtifactCas(file_root).put_bytes(self.HELLO_BYTES)

        real_src = tmp_path / "real.txt"
        real_src.write_bytes(self.HELLO_BYTES)
        sym_src = tmp_path / "sym.txt"
        sym_src.symlink_to(real_src)
        with pytest.raises(CasInvalidSourceError):
            ArtifactCas(tmp_path / "cas_src_sym").put_file(sym_src)

    @POSIX_ONLY
    def test_permissions_enforced_including_umask_077(self, tmp_path: Path) -> None:
        old_umask = os.umask(0o077)
        try:
            cas = ArtifactCas(tmp_path / "cas_umask")
            digest_bytes = cas.put_bytes(self.HELLO_BYTES)
            src_file = tmp_path / "src.txt"
            src_file.write_bytes(b"src file content")
            digest_file = cas.put_file(src_file)

            for directory in (
                cas.root,
                cas.root / "sha256",
                cas.root / "sha256" / digest_bytes[:2],
                cas.root / "sha256" / digest_file[:2],
                cas.root / ".tmp",
            ):
                assert stat.S_IMODE(directory.stat().st_mode) == 0o700

            assert stat.S_IMODE(cas.blob_path(digest_bytes).stat().st_mode) == 0o400
            assert stat.S_IMODE(cas.blob_path(digest_file).stat().st_mode) == 0o400
        finally:
            os.umask(old_umask)

    @POSIX_ONLY
    def test_stale_temp_cleanup_and_symlinked_tmp_rejected(self, tmp_path: Path) -> None:
        cas = ArtifactCas(tmp_path / "cas")
        cas.put_bytes(self.HELLO_BYTES)

        tmp_dir = cas.root / ".tmp"
        old_time = time.time() - 172800
        old_part = tmp_dir / "old.part"
        old_part.write_bytes(b"old")
        os.utime(old_part, (old_time, old_time))

        new_part = tmp_dir / "new.part"
        new_part.write_bytes(b"new")

        outside = tmp_path / "outside_stale.txt"
        outside.write_bytes(b"keep me")
        sym_part = tmp_dir / "sym.part"
        sym_part.symlink_to(outside)
        os.utime(sym_part, (old_time, old_time), follow_symlinks=False)

        assert cas.cleanup_stale_temp(max_age_seconds=86400.0) == 2
        assert not old_part.exists()
        assert new_part.exists()
        assert outside.exists()
        assert not sym_part.exists(follow_symlinks=False)

        # Symlinked .tmp directory raises containment error
        for p in tmp_dir.glob("*"):
            p.unlink()
        tmp_dir.rmdir()
        outside_dir = tmp_path / "outside_dir"
        outside_dir.mkdir()
        tmp_dir.symlink_to(outside_dir)
        with pytest.raises(CasContainmentError):
            cas.cleanup_stale_temp()

    @POSIX_ONLY
    def test_streaming_short_writes_zero_writes_mutation_and_bytearray(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cas = ArtifactCas(tmp_path / "cas")

        # Streaming chunk size
        with monkeypatch.context() as mp:
            mp.setattr(cas_module, "_CHUNK_SIZE", 7)
            data = b"0123456789" * 10
            src = tmp_path / "stream_src.txt"
            src.write_bytes(data)
            digest = cas.put_file(src)
            assert digest == hashlib.sha256(data).hexdigest()
            with cas.open_blob(digest) as f:
                assert f.read() == data

        # Short writes
        with monkeypatch.context() as mp:
            real_write = os.write
            mp.setattr(os, "write", lambda fd, d: real_write(fd, d[:1]) if d else 0)
            payload = b"short_writes_regression_content_12345"
            src = tmp_path / "short_src.txt"
            src.write_bytes(payload)
            digest = cas.put_file(src)
            assert digest == hashlib.sha256(payload).hexdigest()
            with cas.open_blob(digest) as f:
                assert f.read() == payload

        # Zero-byte write cleans up for both put_bytes and put_file
        with monkeypatch.context() as mp:
            mp.setattr(os, "write", lambda _fd, _d: 0)
            with pytest.raises(CasWriteError):
                cas.put_bytes(self.HELLO_BYTES)
            assert list((cas.root / ".tmp").glob("*.part")) == []

            zsrc = tmp_path / "zero_src.txt"
            zsrc.write_bytes(self.HELLO_BYTES)
            with pytest.raises(CasWriteError):
                cas.put_file(zsrc)
            assert list((cas.root / ".tmp").glob("*.part")) == []

        # Source mutated between hash pass and copy pass
        with monkeypatch.context() as mp:
            src = tmp_path / "mutated_src.txt"
            src.write_bytes(b"initial_content")
            first_pass = True
            real_read, real_lseek = os.read, os.lseek

            def mutating_read(fd: int, n: int) -> bytes:
                chunk = real_read(fd, n)
                return b"different_mutated_content" if (not first_pass and chunk) else chunk

            def hook_lseek(fd: int, pos: int, how: int) -> int:
                nonlocal first_pass
                first_pass = False
                return real_lseek(fd, pos, how)

            mp.setattr(os, "read", mutating_read)
            mp.setattr(os, "lseek", hook_lseek)
            with pytest.raises(CasWriteError):
                cas.put_file(src)
            expected_digest = hashlib.sha256(b"initial_content").hexdigest()
            assert not (cas.root / "sha256" / expected_digest[:2] / expected_digest).exists()

        # Bytearray mutation resilience
        with monkeypatch.context() as mp:
            buf = bytearray(b"original data for cas")
            orig_snapshot = bytes(buf)
            real_write = os.write

            def mutating_write(fd: int, data: Any) -> int:
                buf[0] = ord(b"Z")
                return real_write(fd, data)

            mp.setattr(os, "write", mutating_write)
            ret_digest = cas.put_bytes(buf)
            assert ret_digest == hashlib.sha256(orig_snapshot).hexdigest()
            with cas.open_blob(ret_digest) as f:
                assert f.read() == orig_snapshot

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX mkfifo required")
    def test_fifo_final_path_and_source_fail_closed_without_hanging(self, tmp_path: Path) -> None:
        cas = ArtifactCas(tmp_path / "cas")
        prefix_dir = cas.root / "sha256" / self.HELLO_SHA256[:2]
        prefix_dir.mkdir(parents=True, mode=0o700)
        os.mkfifo(prefix_dir / self.HELLO_SHA256)

        assert cas.has(self.HELLO_SHA256) is False
        with pytest.raises(CasCorruptionError):
            cas.open_blob(self.HELLO_SHA256)
        with pytest.raises(CasCorruptionError):
            cas.put_bytes(self.HELLO_BYTES)

        fifo_src = tmp_path / "src.fifo"
        os.mkfifo(fifo_src)
        with pytest.raises(CasInvalidSourceError):
            cas.put_file(fifo_src)

    @POSIX_ONLY
    def test_lockfile_cas_roundtrip_and_corruption_isolation(self, tmp_path: Path) -> None:
        cas = ArtifactCas(tmp_path / "cas")
        payload_mod = b"PK\x03\x04FAKE_JAR_CONTENT_MOD"
        payload_override = b"option.enable=true\n"
        src_override = tmp_path / "options.txt"
        src_override.write_bytes(payload_override)

        digest_mod = cas.put_bytes(payload_mod)
        digest_override = cas.put_file(src_override)

        lockfile = LockfileV21(
            format=2,
            mc="1.20.4",
            loader=LoaderRef(id="paper", version="499"),
            base_overrides={"config/fancymenu/options.txt": digest_override},
            files=(
                LockfileFile(
                    path="mods/example.jar",
                    sha256=digest_mod,
                    size=len(payload_mod),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.MODRINTH,
                ),
            ),
        )
        raw_lockfile = dump_lockfile(lockfile)
        parsed = parse_lockfile(raw_lockfile)
        assert parsed == lockfile

        with cas.open_blob(parsed.files[0].sha256) as f:
            assert f.read() == payload_mod
        with cas.open_blob(parsed.base_overrides["config/fancymenu/options.txt"]) as f:
            assert f.read() == payload_override

        mod_blob = cas.blob_path(parsed.files[0].sha256)
        os.chmod(mod_blob, 0o600)
        mod_blob.write_bytes(b"corrupted_bytes")
        os.chmod(mod_blob, 0o400)

        assert parse_lockfile(raw_lockfile) == lockfile
        with pytest.raises(CasCorruptionError) as exc_info:
            cas.open_blob(parsed.files[0].sha256)
        assert exc_info.value.code == "CAS_CORRUPTION"


class TestManifestBuilder:
    """Legacy commit manifest builder captures configs, mods, and roundtrips cleanly."""

    def test_manifest_builder_captures_configs_and_mods(self, tmp_path: Path) -> None:
        (tmp_path / "server.properties").write_text(
            "motd=Hello World\nonline-mode=true\n", encoding="utf-8"
        )
        (tmp_path / "spigot.yml").write_text(
            "settings:\n  save-user-cache-on-stop-only: false\n", encoding="utf-8"
        )
        cfg_sub = tmp_path / "config" / "subfolder"
        cfg_sub.mkdir(parents=True)
        (cfg_sub / "plugin_cfg.json").write_text('{"key": "value"}', encoding="utf-8")

        mods_dir = tmp_path / "mods"
        mods_dir.mkdir()
        (mods_dir / "fabric-api-0.90.0.jar").write_bytes(b"PK\x03\x04mockjarcontent")

        manifest = ManifestBuilder.build_manifest(
            tmp_path,
            server_type="fabric",
            minecraft_version="1.21.1",
            env_vars={"JAVA_HOME": "/opt/java"},
            java_args="-Xmx4G",
        )
        assert isinstance(manifest, CommitManifest)
        assert manifest.server_type == "fabric"
        assert manifest.minecraft_version == "1.21.1"
        assert manifest.java_args == "-Xmx4G"
        assert manifest.env_vars == {"JAVA_HOME": "/opt/java"}
        assert "online-mode=true" in manifest.configs["server.properties"]
        assert "spigot.yml" in manifest.configs
        assert "config/subfolder/plugin_cfg.json" in manifest.configs
        assert len(manifest.mods) == 1
        assert manifest.mods[0]["filename"] == "mods/fabric-api-0.90.0.jar"
        assert len(manifest.mods[0]["sha256"]) == 64

        restored = CommitManifest.from_dict(manifest.to_dict())
        assert restored.server_type == manifest.server_type
        assert restored.configs == manifest.configs
        assert restored.mods == manifest.mods


# ===========================================================================
# SECTION 4: Server Tree Scanner (POSIX & Windows) & Clean Export
# ===========================================================================


class _SyntheticDirEntry:
    """Minimal ``os.DirEntry`` stand-in for cross-OS trailing-dot/space scanner tests."""

    def __init__(self, name: str, path: str, *, is_dir: bool = False, size: int = 1) -> None:
        self.name = name
        self.path = path
        self._is_dir = is_dir
        self._size = size

    def is_symlink(self) -> bool:
        return False

    def is_dir(self, *, follow_symlinks: bool = True) -> bool:
        del follow_symlinks
        return self._is_dir

    def is_file(self, *, follow_symlinks: bool = True) -> bool:
        del follow_symlinks
        return not self._is_dir

    def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
        del follow_symlinks
        mode = (stat.S_IFDIR | 0o755) if self._is_dir else (stat.S_IFREG | 0o644)
        size = 0 if self._is_dir else self._size
        return os.stat_result((mode, 1, 1, 1, 0, 0, size, 0, 0, 0))


class _ScandirProxy:
    """Expose ``os`` with ``scandir`` overridden for selected directories only."""

    def __init__(self, real_os: Any, entries: dict[str, list[_SyntheticDirEntry]]) -> None:
        self._real_os = real_os
        self._entries = entries

    def scandir(self, path: str = ".") -> Any:
        synthetic = self._entries.get(os.path.normpath(str(path)))
        if synthetic is None:
            return self._real_os.scandir(path)
        return contextlib.nullcontext(iter(synthetic))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real_os, name)


def _build_synthetic_server_tree(root: Path) -> None:
    (root / "server.jar").write_bytes(b"server-jar")
    (root / "run.sh").write_bytes(b"run-script")
    (root / "eula.txt").write_bytes(b"eula=true")

    plugins_dir = root / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    (plugins_dir / "a.jar").write_bytes(b"plugin-a")

    mods_dir = root / "mods"
    mods_nested = mods_dir / "nested"
    mods_nested.mkdir(parents=True, exist_ok=True)
    (mods_dir / "b.jar").write_bytes(b"mod-b")
    (mods_nested / "c.jar").write_bytes(b"mod-c")

    shader_dir = root / "shaderpacks"
    shader_dir.mkdir(parents=True, exist_ok=True)
    (shader_dir / "pack.zip").write_bytes(b"shaderpack-zip")

    config_dir = root / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "settings.yml").write_bytes(b"settings: true")
    (config_dir / "evil.jar").write_bytes(b"evil-payload")

    world_region = root / "world" / "region"
    world_region.mkdir(parents=True, exist_ok=True)
    (world_region / "r.0.0.mca").write_bytes(b"region-data")

    lib_dir = root / "libraries" / "lib"
    lib_dir.mkdir(parents=True, exist_ok=True)
    (lib_dir / "x.jar").write_bytes(b"library-x")


class TestServerTreeScanner:
    """Server tree scanner classification, pruning, symlink safety, and Windows reparse checks."""

    def test_synthetic_tree_classification_and_quarantine(self, tmp_path: Path) -> None:
        root = tmp_path / "server"
        root.mkdir()
        _build_synthetic_server_tree(root)

        report = scan_server_tree(root)
        assert isinstance(report, ScanReport)
        assert report.root == root
        assert report.truncated is False
        assert report.quarantined == ("config/evil.jar",)
        evil_file = next(f for f in report.files if f.path == "config/evil.jar")
        assert evil_file.classification == "QUARANTINE"

        assert report.by_class["A-JAR"] == 4
        assert report.by_class["A-CAS"] == 1
        assert report.by_class["B"] == 1
        assert report.by_class["E"] == 3
        assert report.by_class["QUARANTINE"] == 1
        assert report.by_class["A-LOCKFILE"] == 0
        assert report.by_class["C"] == 0
        assert len(report.files) == 10
        assert sum(report.by_class.values()) == 10
        assert report.total_bytes == sum(f.size for f in report.files)

    def test_pruned_directories(self, tmp_path: Path) -> None:
        root = tmp_path / "server"
        root.mkdir()
        _build_synthetic_server_tree(root)

        (root / ".git").mkdir()
        (root / ".git" / "config").write_bytes(b"git-config")
        (root / "plugins" / "cache").mkdir()
        (root / "plugins" / "cache" / "temp.dat").write_bytes(b"cache-data")
        (root / ".onx" / "worktrees" / "main").mkdir(parents=True)
        (root / ".onx" / "worktrees" / "main" / "server.properties").write_bytes(b"motd=x")

        report = scan_server_tree(root)
        for pruned in ("libraries", ".git", ".onx", "plugins/cache"):
            assert pruned in report.skipped_dirs
        scanned_paths = [f.path for f in report.files]
        for prefix in ("libraries/", ".git/", ".onx/", "plugins/cache/"):
            assert not any(p.startswith(prefix) for p in scanned_paths)

    @POSIX_ONLY
    def test_symlinked_file_and_directory_skipped_not_visited(self, tmp_path: Path) -> None:
        root = tmp_path / "server"
        root.mkdir()
        outside_dir = tmp_path / "outside_dir"
        outside_dir.mkdir()
        (outside_dir / "sentinel.txt").write_bytes(b"secret")
        outside_target_file = tmp_path / "outside_file.txt"
        outside_target_file.write_bytes(b"target-file")

        os.symlink(outside_dir, root / "symlinked_dir")
        os.symlink(outside_target_file, root / "symlinked_file.txt")
        (root / "server.jar").write_bytes(b"server")

        report = scan_server_tree(root)
        assert "symlinked_dir" in report.skipped_symlinks
        assert "symlinked_file.txt" in report.skipped_symlinks
        assert "symlinked_dir" not in report.skipped_dirs
        assert [f.path for f in report.files] == ["server.jar"]

    def test_casefold_collision_raises_case_collision_error(self, tmp_path: Path) -> None:
        root = tmp_path / "server"
        root.mkdir()
        mods_upper = root / "Mods"
        mods_upper.mkdir()
        (mods_upper / "A.jar").write_bytes(b"modA")
        mods_lower = root / "mods"
        try:
            mods_lower.mkdir()
            (mods_lower / "a.jar").write_bytes(b"moda")
        except OSError:
            pytest.skip("Filesystem does not support case-variant directory creation")

        with pytest.raises(CaseCollisionError) as exc_info:
            scan_server_tree(root)
        assert "Casefold collision" in str(exc_info.value)
        assert {exc_info.value.path_a, exc_info.value.path_b} == {"Mods/A.jar", "mods/a.jar"}

    def test_invalid_path_propagates_value_error(self, tmp_path: Path) -> None:
        root = tmp_path / "server"
        root.mkdir()
        for bad_name in ("trail .jar ", "trail.jar."):
            with contextlib.suppress(OSError):
                (root / bad_name).write_bytes(b"bad-trailing-char")
            if os.name == "nt" and bad_name not in os.listdir(root):
                extended = "\\\\?\\" + str(root / bad_name)
                with contextlib.suppress(OSError), open(extended, "wb") as handle:
                    handle.write(b"bad-trailing-char")

        try:
            survived = [name for name in os.listdir(root) if name.endswith((" ", "."))]
            if not survived:
                pytest.skip("Host OS stripped trailing-dot/space names during file creation")
            with pytest.raises(ValueError, match="trailing-dot/space segment"):
                scan_server_tree(root)
        finally:
            for name in os.listdir(root):
                if not name.endswith((" ", ".")):
                    continue
                target = "\\\\?\\" + str(root / name) if os.name == "nt" else str(root / name)
                with contextlib.suppress(OSError):
                    os.unlink(target)

    @pytest.mark.parametrize("bad_name", ["trail .jar ", "trail.jar."])
    def test_trailing_dot_or_space_file_always_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_name: str
    ) -> None:
        root = tmp_path / "server"
        root.mkdir()
        entries = {
            os.path.normpath(str(root)): [_SyntheticDirEntry(bad_name, str(root / bad_name))]
        }
        monkeypatch.setattr(scanner_mod, "os", _ScandirProxy(os, entries))
        with pytest.raises(ValueError, match="trailing-dot/space segment"):
            scan_server_tree(root)

    @pytest.mark.parametrize("bad_dir", ["sub ", "sub."])
    def test_nested_trailing_dot_or_space_dir_always_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_dir: str
    ) -> None:
        root = tmp_path / "server"
        plugins = root / "plugins"
        plugins.mkdir(parents=True)
        bad_dir_path = plugins / bad_dir
        entries = {
            os.path.normpath(str(plugins)): [
                _SyntheticDirEntry(bad_dir, str(bad_dir_path), is_dir=True)
            ],
            os.path.normpath(str(bad_dir_path)): [
                _SyntheticDirEntry("cfg.yml", str(bad_dir_path / "cfg.yml"))
            ],
        }
        monkeypatch.setattr(scanner_mod, "os", _ScandirProxy(os, entries))
        with pytest.raises(ValueError, match="trailing-dot/space segment"):
            scan_server_tree(root)

    @pytest.mark.parametrize("bad_dir", ["sub ", "sub."])
    def test_scandir_proxy_preserves_trailing_dot_and_space_keys(
        self, tmp_path: Path, bad_dir: str
    ) -> None:
        key = os.path.normpath(str(tmp_path / bad_dir))
        assert key.endswith(bad_dir)
        proxy = _ScandirProxy(os, {key: []})
        with proxy.scandir(str(tmp_path / bad_dir)) as it:
            assert list(it) == []

    def test_max_files_and_max_bytes_truncation_and_empty_dir(self, tmp_path: Path) -> None:
        root = tmp_path / "server"
        root.mkdir()
        _build_synthetic_server_tree(root)

        r1 = scan_server_tree(root, max_files=2)
        r2 = scan_server_tree(root, max_files=2)
        assert r1.truncated is True and r2.truncated is True
        assert len(r1.files) == 2
        assert [f.path for f in r1.files] == [f.path for f in r2.files]

        r_bytes = scan_server_tree(root, max_total_bytes=5)
        assert r_bytes.truncated is True
        assert r_bytes.total_bytes >= 0

        empty = tmp_path / "empty_server"
        empty.mkdir()
        r_empty = scan_server_tree(empty)
        assert r_empty.root == empty
        assert r_empty.files == ()
        assert r_empty.total_bytes == 0
        assert r_empty.truncated is False
        assert all(count == 0 for count in r_empty.by_class.values())

    @POSIX_ONLY
    def test_symlinked_root_rejected(self, tmp_path: Path) -> None:
        target_dir = tmp_path / "real_server"
        target_dir.mkdir()
        symlink_root = tmp_path / "symlink_server"
        os.symlink(target_dir, symlink_root)
        with pytest.raises(SymlinkEscapeError, match="Root itself is a symlink"):
            scan_server_tree(symlink_root)

    def test_dynamic_class_c_override_and_invalid_roots(self, tmp_path: Path) -> None:
        root = tmp_path / "server"
        root.mkdir()
        _build_synthetic_server_tree(root)

        report = scan_server_tree(root, dynamic_class_c={"config/settings.yml"})
        settings_file = next(f for f in report.files if f.path == "config/settings.yml")
        assert settings_file.classification == "C"
        assert report.by_class["C"] == 1
        assert report.by_class["B"] == 0

        with pytest.raises(ValueError, match="Root must be an absolute path"):
            scan_server_tree("relative/path")
        with pytest.raises(ValueError, match="Root does not exist"):
            scan_server_tree(tmp_path / "does_not_exist")
        regular_file = tmp_path / "file.txt"
        regular_file.write_bytes(b"hello")
        with pytest.raises(ValueError, match="Root is not an existing directory"):
            scan_server_tree(regular_file)

    @POSIX_ONLY
    def test_unreadable_subdirectory_and_root_raise_value_error(self, tmp_path: Path) -> None:
        if os.geteuid() == 0:
            pytest.skip("Running as root bypasses directory permissions")

        root = tmp_path / "server"
        root.mkdir()
        (root / "server.jar").write_bytes(b"server")
        unreadable_dir = root / "unreadable"
        unreadable_dir.mkdir()
        (unreadable_dir / "secret.jar").write_bytes(b"secret")

        os.chmod(unreadable_dir, 0o000)
        try:
            with pytest.raises(ValueError, match="Cannot read directory"):
                scan_server_tree(root)
        finally:
            os.chmod(unreadable_dir, 0o755)

        unreadable_root = tmp_path / "unreadable_root"
        unreadable_root.mkdir()
        (unreadable_root / "server.jar").write_bytes(b"server")
        os.chmod(unreadable_root, 0o000)
        try:
            with pytest.raises(ValueError, match="Cannot read directory"):
                scan_server_tree(unreadable_root)
        finally:
            os.chmod(unreadable_root, 0o755)

    def test_file_stat_failure_raises_value_error(self, tmp_path: Path) -> None:
        root = tmp_path / "server"
        root.mkdir()
        (root / "server.jar").write_bytes(b"content")

        real_stat = os.DirEntry.stat

        def failing_stat(
            self: os.DirEntry[str], *, follow_symlinks: bool = True
        ) -> os.stat_result:
            if self.name == "server.jar":
                raise OSError("Disk I/O error")
            return real_stat(self, follow_symlinks=follow_symlinks)

        with (
            patch.object(os.DirEntry, "stat", failing_stat),
            pytest.raises(ValueError, match="Cannot stat"),
        ):
            scan_server_tree(root)


class TestServerTreeScannerWindows:
    """Windows portability verification (runs on ALL OSes): no POSIX imports and reparse points."""

    def test_no_forbidden_posix_tokens_or_imports(self) -> None:
        forbidden = ("fcntl", "pwd", "grp", "termios", "resource")
        for name in forbidden:
            assert not hasattr(scanner_mod, name)
            assert name not in sys.modules or scanner_mod.__dict__.get(name) is None

        source = inspect.getsource(scanner_mod)
        for name in forbidden:
            assert f"import {name}" not in source
        assert "dir_fd" not in source
        for token in ("O_DIRECTORY", "O_NOFOLLOW"):
            assert token not in source

    def test_reparse_point_root_rejected(self, tmp_path: Path) -> None:
        root = tmp_path / "server_root"
        root.mkdir()
        fake_stat = types.SimpleNamespace(
            st_file_attributes=0x400,
            st_mode=stat.S_IFDIR | 0o755,
        )
        with (
            patch("os.lstat", return_value=fake_stat),
            pytest.raises(SymlinkEscapeError, match="reparse point"),
        ):
            scan_server_tree(root)

    def test_reparse_point_entry_skipped(self, tmp_path: Path) -> None:
        root = tmp_path / "server_root"
        root.mkdir()
        (root / "normal.jar").write_bytes(b"normal-file")
        junction_dir = root / "junction_dir"
        junction_dir.mkdir()
        (junction_dir / "ignored.jar").write_bytes(b"ignored-file")

        real_stat = os.DirEntry.stat

        def mock_entry_stat(
            self: os.DirEntry[str], *, follow_symlinks: bool = True
        ) -> os.stat_result:
            if self.name == "junction_dir":
                return types.SimpleNamespace(  # type: ignore[return-value]
                    st_file_attributes=0x400,
                    st_mode=stat.S_IFDIR | 0o755,
                    st_size=0,
                )
            return real_stat(self, follow_symlinks=follow_symlinks)

        with patch.object(os.DirEntry, "stat", mock_entry_stat):
            report = scan_server_tree(root)

        assert "junction_dir" in report.skipped_symlinks
        assert "junction_dir" not in report.skipped_dirs
        assert [f.path for f in report.files] == ["normal.jar"]

    def test_clean_import_under_simulated_windows(self) -> None:
        with patch("os.name", "nt"):
            assert scanner_mod.PRUNED_DIR_NAMES is not None
            assert "libraries" in scanner_mod.PRUNED_DIR_NAMES


class TestCleanExport:
    """Clean Export five-step composition (POSIX) and non-POSIX fail-closed Windows CI check."""

    SERVER_ID = "srv-clean-export"
    PAPER_LEC_KEY = "paper/1.20.4/499"
    FORGE_LEC_KEY = "forge/1.20.1/47.2.0"
    FORGE_ARGS_RELPATH = "libraries/net/minecraftforge/forge/1.20.1-47.2.0/unix_args.txt"

    @pytest.fixture
    def export_repo(self, tmp_path: Path) -> tuple[HostStateLayout, Path, str]:
        layout = _make_layout(tmp_path)
        root = tmp_path / "servers" / self.SERVER_ID
        root.mkdir(parents=True)
        _write_file(
            root,
            "server.properties",
            "#Minecraft server properties\r\n"
            "motd=Repo MOTD\r\n"
            "server-port=25565\r\n"
            "rcon.password=repo-secret\r\n"
            "max-players=42\r\n"
            "online-mode=true\r\n",
        )
        _write_file(root, "config/app.yml", "feature: true\n")
        _write_file(root, "plugins/sample/config.yml", "token: ${ONX_SECRET_PLUGIN_TOKEN}\n")
        _write_file(root, "server-icon.png", b"\x89PNG\r\n\x1a\nicons")

        result = GitRepositoryService(layout).initialize(self.SERVER_ID, root, _make_lockfile())
        return layout, root, result.main_sha

    @classmethod
    def _request(
        cls,
        root: Path,
        sha: str,
        *,
        destination: Path,
        lockfile: LockfileV21 | None = None,
        **overrides: object,
    ) -> CleanExportRequest:
        values: dict[str, object] = {
            "server_id": cls.SERVER_ID,
            "server_root": root,
            "commit_sha": sha,
            "destination": destination,
            "lockfile": lockfile or _make_lockfile(lec=LecRef(key=cls.PAPER_LEC_KEY)),
            "panel_properties": {
                "motd": "Panel MOTD",
                "server-port": "25566",
                "rcon.password": "${ONX_SECRET_RCON_PASSWORD}",
            },
            "jvm_args": "-Xmx2G\n-Dtoken=${ONX_SECRET_PLUGIN_TOKEN}",
            "secrets": {
                "RCON_PASSWORD": "rcon-secret",
                "PLUGIN_TOKEN": "plugin-secret",
            },
            "joinable_test_container": True,
        }
        values.update(overrides)
        return CleanExportRequest(**values)  # type: ignore[arg-type]

    @staticmethod
    def _prepare_lec(layout: HostStateLayout) -> None:
        lec = layout.lec / "paper" / "1.20.4" / "499"
        _write_file(lec, "cache/patched.jar", b"patched-paper")
        _write_file(lec, "versions/1.20.4/server.jar", b"vanilla-paper")
        _write_file(lec, "libraries/com/example/paper-lib.jar", b"paper-lib")

    @staticmethod
    def _write_marker(path: Path, file_count: int = 1) -> None:
        _write_file(
            path,
            EXPORT_MARKER_NAME,
            json.dumps(
                {
                    "completed_at": "2026-11-13T00:00:00Z",
                    "file_count": file_count,
                    "total_bytes": 128,
                }
            ),
        )

    @classmethod
    def _prepare_overlays(cls, tmp_path: Path) -> tuple[Path, Path]:
        template = tmp_path / "data-template"
        _write_file(template, "world/level.dat", b"level-data")
        _write_file(template, "world/playerdata/steve.dat", b"player-data")
        _write_file(template, "run.sh", "#!/bin/sh\nexit 1\n")
        cls._write_marker(template, file_count=2)
        class_c = tmp_path / "class-c-snapshot"
        _write_file(class_c, "ops.json", b'{"uuid": {"level": 4}}')
        _write_file(class_c, "plugins/Essentials/warps/home.yml", "world: world\n")
        cls._write_marker(class_c, file_count=2)
        return template, class_c

    @POSIX_ONLY
    def test_export_without_lec_stages_live_argfile_libraries(
        self, export_repo: tuple[HostStateLayout, Path, str], tmp_path: Path
    ) -> None:
        layout, root, sha = export_repo
        args_rel = "libraries/net/minecraftforge/forge/1.20.1-47.2.0/unix_args.txt"
        _write_file(root, args_rel, "-cp libraries/forge.jar net.minecraftforge.Main\n")
        _write_file(
            root,
            "libraries/net/minecraftforge/forge/1.20.1-47.2.0/forge.jar",
            b"forge-runtime",
        )
        lockfile = _make_lockfile(
            loader=LoaderRef(id="forge", version="47.2.0"), mc="1.20.1", lec=None
        )
        destination = tmp_path / "export-live-libs"
        result = CleanExportService(layout).export(
            self._request(root, sha, destination=destination, lockfile=lockfile)
        )
        assert (result.root / args_rel).read_text() == (
            "-cp libraries/forge.jar net.minecraftforge.Main\n"
        )
        forge_jar = result.root / "libraries/net/minecraftforge/forge/1.20.1-47.2.0/forge.jar"
        assert forge_jar.read_bytes() == b"forge-runtime"
        assert result.marker_path.is_file()

    @POSIX_ONLY
    def test_export_without_lec_uses_synthesized_store_entry(
        self, export_repo: tuple[HostStateLayout, Path, str], tmp_path: Path
    ) -> None:
        layout, root, sha = export_repo
        store_entry = layout.lec / "forge" / "1.20.1" / "47.2.0"
        _write_file(store_entry, self.FORGE_ARGS_RELPATH, "-p libraries/forge.jar\n")
        _write_file(
            store_entry,
            "libraries/net/minecraftforge/forge/1.20.1-47.2.0/forge.jar",
            b"store-runtime",
        )
        lockfile = _make_lockfile(
            loader=LoaderRef(id="forge", version="47.2.0"), mc="1.20.1", lec=None
        )
        destination = tmp_path / "export-store-libs"
        result = CleanExportService(layout).export(
            self._request(root, sha, destination=destination, lockfile=lockfile)
        )
        assert (result.root / self.FORGE_ARGS_RELPATH).read_text() == "-p libraries/forge.jar\n"

    @POSIX_ONLY
    def test_export_without_lec_or_live_libraries_fails_clearly(
        self, export_repo: tuple[HostStateLayout, Path, str], tmp_path: Path
    ) -> None:
        layout, root, sha = export_repo
        lockfile = _make_lockfile(
            loader=LoaderRef(id="forge", version="47.2.0"), mc="1.20.1", lec=None
        )
        destination = tmp_path / "export-missing-libs"
        with pytest.raises(LecMissingError) as exc_info:
            CleanExportService(layout).export(
                self._request(root, sha, destination=destination, lockfile=lockfile)
            )
        assert exc_info.value.code == "LEC_MISSING"
        assert "unix_args.txt" in str(exc_info.value)
        assert not destination.exists()

    def test_export_non_posix_fails_closed_with_versioning_disabled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Runs on ALL OSes: Windows/Simple mode fails closed before touching export tree."""
        layout = _make_layout(tmp_path)
        root = tmp_path / "servers" / self.SERVER_ID
        root.mkdir(parents=True)
        destination = tmp_path / "export"
        service = CleanExportService(layout)
        request = self._request(root, "0" * 40, destination=destination)

        with monkeypatch.context() as patched:
            patched.setattr(os, "name", "nt")
            with pytest.raises(ServerModeVersioningDisabledError) as exc_info:
                service.export(request)

        assert exc_info.value.code == "SERVER_MODE_VERSIONING_DISABLED"
        assert exc_info.value.http_status == 409
        assert not destination.exists()

    @POSIX_ONLY
    def test_export_composes_five_steps_and_writes_marker(
        self, export_repo: tuple[HostStateLayout, Path, str], tmp_path: Path
    ) -> None:
        layout, root, sha = export_repo
        self._prepare_lec(layout)
        template, class_c = self._prepare_overlays(tmp_path)
        jar_bytes = b"PK\x03\x04paper-server-jar"
        digest = ArtifactCas(layout.cas).put_bytes(jar_bytes)
        lockfile = _make_lockfile(
            LockfileFile(
                path="server.jar",
                sha256=digest,
                size=len(jar_bytes),
                optional=False,
                env_server=EnvServer.REQUIRED,
                origin=Origin.PAPERMC,
            ),
            lec=LecRef(key=self.PAPER_LEC_KEY),
        )
        destination = tmp_path / "export"

        result = CleanExportService(layout).export(
            self._request(
                root,
                sha,
                destination=destination,
                lockfile=lockfile,
                data_template_dir=template,
                class_c_overlay_dir=class_c,
            )
        )

        assert result.root == destination
        assert result.marker_path == destination / EXPORT_MARKER_NAME
        assert (destination / "config" / "app.yml").read_text() == "feature: true\n"
        assert (destination / "server-icon.png").read_bytes() == b"\x89PNG\r\n\x1a\nicons"
        assert (destination / "server.jar").read_bytes() == jar_bytes
        assert stat.S_ISREG((destination / "server.jar").stat().st_mode)
        assert (destination / "cache" / "patched.jar").read_bytes() == b"patched-paper"
        assert (destination / "versions" / "1.20.4" / "server.jar").read_bytes() == b"vanilla-paper"
        assert (
            destination / "libraries" / "com" / "example" / "paper-lib.jar"
        ).read_bytes() == b"paper-lib"
        assert (destination / "world" / "level.dat").read_bytes() == b"level-data"
        assert (destination / "world" / "playerdata" / "steve.dat").read_bytes() == b"player-data"
        assert (destination / "ops.json").read_text() == '{"uuid": {"level": 4}}'
        assert (destination / "plugins" / "Essentials" / "warps" / "home.yml").read_text() == (
            "world: world\n"
        )
        assert not (destination / "run.sh").exists()
        assert [p.name for p in destination.rglob(EXPORT_MARKER_NAME)] == [EXPORT_MARKER_NAME]

        properties = (destination / "server.properties").read_text()
        assert "motd=Panel MOTD" in properties
        assert "server-port=25566" in properties
        assert "rcon.password=rcon-secret" in properties
        assert "max-players=42" in properties
        assert "white-list=true" in properties
        assert "enforce-whitelist=true" in properties
        assert "repo-secret" not in properties
        assert "server-port=25565" not in properties
        assert (destination / "eula.txt").read_text() == "eula=true\n"
        assert (destination / "user_jvm_args.txt").read_text() == "-Xmx2G\n-Dtoken=plugin-secret\n"
        assert (destination / "plugins" / "sample" / "config.yml").read_text() == (
            "token: plugin-secret\n"
        )
        assert not (destination / ".git").exists()

        marker = json.loads(result.marker_path.read_text())
        assert marker["file_count"] == result.file_count
        assert marker["total_bytes"] == result.total_bytes
        all_files = [p for p in destination.rglob("*") if p.is_file()]
        assert len(all_files) == result.file_count + 1
        assert all(p.stat().st_nlink == 1 for p in all_files)

    @POSIX_ONLY
    def test_optional_missing_class_a_is_skipped(
        self, export_repo: tuple[HostStateLayout, Path, str], tmp_path: Path
    ) -> None:
        layout, root, sha = export_repo
        self._prepare_lec(layout)
        entry = LockfileFile(
            path="mods/optional.jar",
            sha256="0" * 64,
            size=10,
            optional=True,
            env_server=EnvServer.OPTIONAL,
            origin=Origin.USER,
        )
        result = CleanExportService(layout).export(
            self._request(
                root,
                sha,
                destination=tmp_path / "export",
                lockfile=_make_lockfile(entry, lec=LecRef(key=self.PAPER_LEC_KEY)),
            )
        )
        assert not (result.root / "mods" / "optional.jar").exists()
        assert result.marker_path.is_file()

    @POSIX_ONLY
    def test_mandatory_missing_class_a_fails_and_removes_export(
        self, export_repo: tuple[HostStateLayout, Path, str], tmp_path: Path
    ) -> None:
        layout, root, sha = export_repo
        self._prepare_lec(layout)
        entry = LockfileFile(
            path="server.jar",
            sha256="1" * 64,
            size=10,
            optional=False,
            env_server=EnvServer.REQUIRED,
            origin=Origin.PAPERMC,
        )
        destination = tmp_path / "export"
        with pytest.raises(ValidationError, match="CAS blob is missing"):
            CleanExportService(layout).export(
                self._request(
                    root,
                    sha,
                    destination=destination,
                    lockfile=_make_lockfile(entry, lec=LecRef(key=self.PAPER_LEC_KEY)),
                )
            )
        assert not destination.exists()

    @POSIX_ONLY
    def test_invalid_commit_and_existing_destination_rejected(
        self, export_repo: tuple[HostStateLayout, Path, str], tmp_path: Path
    ) -> None:
        layout, root, sha = export_repo
        dest_bad = tmp_path / "export-bad-sha"
        with pytest.raises(ValidationError, match="does not exist"):
            CleanExportService(layout).export(self._request(root, "0" * 40, destination=dest_bad))
        assert not dest_bad.exists()

        dest_exists = tmp_path / "export-exists"
        dest_exists.mkdir()
        with pytest.raises(ValidationError, match="already exists"):
            CleanExportService(layout).export(self._request(root, sha, destination=dest_exists))
        assert dest_exists.is_dir()

    @POSIX_ONLY
    def test_preflight_scans_committed_tree_and_unresolved_secrets_fail(
        self, export_repo: tuple[HostStateLayout, Path, str], tmp_path: Path
    ) -> None:
        layout, root, sha = export_repo
        service = CleanExportService(layout)
        with pytest.raises(ValidationError, match="unresolved secret placeholders"):
            service.assert_no_unresolved_secrets(self.SERVER_ID, root, sha)

        clean_id = "srv-clean-export-clean"
        clean_root = tmp_path / "servers" / clean_id
        clean_root.mkdir(parents=True)
        _write_file(clean_root, "server.properties", "motd=clean\n")
        clean = GitRepositoryService(layout).initialize(clean_id, clean_root, _make_lockfile())
        service.assert_no_unresolved_secrets(clean_id, clean_root, clean.main_sha)

        self._prepare_lec(layout)
        destination = tmp_path / "export-missing-secret"
        with pytest.raises(ValidationError, match="Unresolved secret"):
            service.export(self._request(root, sha, destination=destination, secrets={}))
        assert not destination.exists()

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_stage_export_adapter_fails_closed_on_unresolved_secret(
        self, export_repo: tuple[HostStateLayout, Path, str], tmp_path: Path
    ) -> None:
        layout, root, sha = export_repo
        self._prepare_lec(layout)
        destination = tmp_path / "adapter-export"

        adapter = CleanExportStageAdapter(
            layout,
            server_id=self.SERVER_ID,
            server_root=root,
            lockfile=_make_lockfile(lec=LecRef(key=self.PAPER_LEC_KEY)),
            loop=asyncio.get_running_loop(),
            panel_properties={"rcon.password": "${ONX_SECRET_RCON_PASSWORD}"},
            jvm_args="",
        )
        with pytest.raises(ValidationError, match="Unresolved secret"):
            await adapter(
                destination, sha, export_id="exp-adapter", fencing_verifier=lambda: None
            )
        assert not destination.exists()

    @POSIX_ONLY
    def test_overlay_validation_symlinks_markers_and_classes(
        self, export_repo: tuple[HostStateLayout, Path, str], tmp_path: Path
    ) -> None:
        layout, root, sha = export_repo
        self._prepare_lec(layout)

        # Symlink in data template
        tpl_sym = tmp_path / "tpl-sym"
        tpl_sym.mkdir()
        target = tmp_path / "outside.txt"
        target.write_text("outside\n")
        self._write_marker(tpl_sym)
        (tpl_sym / "link").symlink_to(target)
        dest = tmp_path / "export-sym"
        with pytest.raises(ValidationError, match="symlink"):
            CleanExportService(layout).export(
                self._request(root, sha, destination=dest, data_template_dir=tpl_sym)
            )
        assert not dest.exists()

        # Data template missing marker
        tpl_nomark = tmp_path / "tpl-nomark"
        _write_file(tpl_nomark, "world/level.dat", b"level-data")
        dest = tmp_path / "export-nomark"
        with pytest.raises(ValidationError, match="marker"):
            CleanExportService(layout).export(
                self._request(root, sha, destination=dest, data_template_dir=tpl_nomark)
            )
        assert not dest.exists()

        # Non-class-E path in data template
        tpl_badclass = tmp_path / "tpl-badclass"
        _write_file(tpl_badclass, "config/template.yml", "template: true\n")
        self._write_marker(tpl_badclass)
        dest = tmp_path / "export-badclass"
        with pytest.raises(ValidationError, match="class-E"):
            CleanExportService(layout).export(
                self._request(root, sha, destination=dest, data_template_dir=tpl_badclass)
            )
        assert not dest.exists()

        # Non-class-C path in class-C overlay
        snap_bad = tmp_path / "snap-badclass"
        _write_file(snap_bad, "world/level.dat", b"level-data")
        self._write_marker(snap_bad)
        dest = tmp_path / "export-bad-c"
        with pytest.raises(ValidationError, match="class-C"):
            CleanExportService(layout).export(
                self._request(root, sha, destination=dest, class_c_overlay_dir=snap_bad)
            )
        assert not dest.exists()

    @POSIX_ONLY
    def test_plain_copy_fallback_is_used_when_reflink_is_unavailable(
        self,
        export_repo: tuple[HostStateLayout, Path, str],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        layout, root, sha = export_repo
        self._prepare_lec(layout)
        jar_bytes = b"PK\x03\x04plain-copy"
        digest = ArtifactCas(layout.cas).put_bytes(jar_bytes)
        lockfile = _make_lockfile(
            LockfileFile(
                path="server.jar",
                sha256=digest,
                size=len(jar_bytes),
                optional=False,
                env_server=EnvServer.REQUIRED,
                origin=Origin.PAPERMC,
            ),
            lec=LecRef(key=self.PAPER_LEC_KEY),
        )
        monkeypatch.setattr(
            CleanExportService, "_try_reflink", staticmethod(lambda *_args: False)
        )
        result = CleanExportService(layout).export(
            self._request(root, sha, destination=tmp_path / "export", lockfile=lockfile)
        )
        assert (result.root / "server.jar").read_bytes() == jar_bytes
        assert (result.root / "server.jar").stat().st_nlink == 1

    @POSIX_ONLY
    def test_forge_lec_requires_non_empty_unix_args(
        self, export_repo: tuple[HostStateLayout, Path, str], tmp_path: Path
    ) -> None:
        layout, root, sha = export_repo
        lec = layout.lec / "forge" / "1.20.1" / "47.2.0"
        _write_file(lec, self.FORGE_ARGS_RELPATH, b"")
        forge_lf = _make_lockfile(
            lec=LecRef(key=self.FORGE_LEC_KEY),
            loader=LoaderRef(id="forge", version="47.2.0"),
            mc="1.20.1",
        )
        destination = tmp_path / "export"
        with pytest.raises(ValidationError, match="non-empty unix_args"):
            CleanExportService(layout).export(
                self._request(root, sha, destination=destination, lockfile=forge_lf)
            )
        assert not destination.exists()

        _write_file(lec, self.FORGE_ARGS_RELPATH, "-p libraries/forge.jar\n")
        result = CleanExportService(layout).export(
            self._request(root, sha, destination=tmp_path / "export-forge", lockfile=forge_lf)
        )
        assert (result.root / self.FORGE_ARGS_RELPATH).read_text() == "-p libraries/forge.jar\n"

    @POSIX_ONLY
    def test_archive_symlink_and_traversal_are_rejected(
        self, export_repo: tuple[HostStateLayout, Path, str], tmp_path: Path
    ) -> None:
        layout, _, _ = export_repo
        service = CleanExportService(layout)
        target = tmp_path / "extract"
        target.mkdir()

        symlink_tar = tmp_path / "symlink.tar"
        with tarfile.open(symlink_tar, "w") as archive:
            member = tarfile.TarInfo("escape")
            member.type = tarfile.SYMTYPE
            member.linkname = "/etc/passwd"
            archive.addfile(member)
        with pytest.raises(ValidationError, match="non-regular"):
            service._extract_archive(symlink_tar, target)

        traversal_tar = tmp_path / "traversal.tar"
        with tarfile.open(traversal_tar, "w") as archive:
            member = tarfile.TarInfo("../escape.txt")
            member.size = 1
            archive.addfile(member, io.BytesIO(b"x"))
        with pytest.raises(ValidationError, match="canonical relative path"):
            service._extract_archive(traversal_tar, target)

    @POSIX_ONLY
    @pytest.mark.parametrize(
        "member_name",
        ["run.sh", "run.bat", "user_jvm_args.txt", "libraries/net/x.jar", ".fabric/server/x.jar"],
    )
    def test_archive_reserved_paths_are_rejected(
        self, export_repo: tuple[HostStateLayout, Path, str], tmp_path: Path, member_name: str
    ) -> None:
        layout, _, _ = export_repo
        service = CleanExportService(layout)
        target = tmp_path / "extract"
        target.mkdir()
        archive_path = tmp_path / "reserved.tar"
        with tarfile.open(archive_path, "w") as archive:
            member = tarfile.TarInfo(member_name)
            member.size = 1
            archive.addfile(member, io.BytesIO(b"x"))
        with pytest.raises(ValidationError, match="reserved for the export service"):
            service._extract_archive(archive_path, target)

    @POSIX_ONLY
    def test_missing_and_empty_lec_fail_with_lec_missing_error(
        self, export_repo: tuple[HostStateLayout, Path, str], tmp_path: Path
    ) -> None:
        layout, root, sha = export_repo
        dest_missing = tmp_path / "export-missing-lec"
        with pytest.raises(LecMissingError) as exc_info:
            CleanExportService(layout).export(self._request(root, sha, destination=dest_missing))
        assert exc_info.value.http_status == 409
        assert "LEC missing" in str(exc_info.value)
        assert not dest_missing.exists()

        (layout.lec / "paper" / "1.20.4" / "499").mkdir(parents=True)
        dest_empty = tmp_path / "export-empty-lec"
        with pytest.raises(LecMissingError, match="LEC missing"):
            CleanExportService(layout).export(self._request(root, sha, destination=dest_empty))
        assert not dest_empty.exists()


# ===========================================================================
# SECTION 5: Baseline Adoption
# ===========================================================================


class TestBaselineAdoption:
    """Simple-mode baseline lockfile adoption, CAS ingest, quarantine, and error handling."""

    @pytest.fixture(autouse=True)
    def _host_state_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        host_state_dir = tmp_path / "host-state"
        monkeypatch.setenv("ONX_HOST_STATE_DIR", str(host_state_dir))
        return host_state_dir

    @staticmethod
    async def _seed_domain_server(
        server_id: str,
        server_root: Path | None = None,
        *,
        root_path: str | None = None,
        mode: ServerMode = ServerMode.SIMPLE,
        server_type: ServerType = ServerType.PAPER,
        startup_jar: str = "paper-1.20.4-499.jar",
        working_directory: str = ".",
        has_deployment: bool = True,
    ) -> Server:
        deployment = None
        if has_deployment:
            resolved_root = root_path if root_path is not None else str(server_root or "")
            deployment = ServerDeployment(
                root_path=resolved_root,
                working_directory=working_directory,
                startup_jar=startup_jar,
            )

        server = Server.create(
            server_id=ServerId(server_id),
            name="test-server",
            server_type=server_type,
            minecraft_version=MinecraftVersion.parse("1.20.4"),
            memory=MemoryAllocation(1024, 2048),
            java_args=JavaArguments(None),
            properties=ServerProperties(port=PortNumber(25565)),
            deployment=deployment,
            mode=mode,
        )
        async with UnitOfWork() as uow:
            await SQLServerRepository(uow.session).save(server)
            await uow.commit()
        return server

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_simple_paper_server_created_successfully(self, tmp_path: Path) -> None:
        server_dir = tmp_path / "server_data"
        (server_dir / "mods").mkdir(parents=True)
        (server_dir / "plugins").mkdir(parents=True)
        (server_dir / "server.jar").write_bytes(b"content-server-jar")
        (server_dir / "mods" / "a.jar").write_bytes(b"content-mod-a")
        (server_dir / "plugins" / "b.jar").write_bytes(b"content-plugin-b")

        server_id = "srv-paper-1"
        await self._seed_domain_server(server_id, server_dir)

        res = await ensure_simple_baseline_lockfile(server_id)
        assert isinstance(res, BaselineAdoptionResult)
        assert res.status == "created"
        assert res.files_count == 3
        assert res.cas_ingested == 3
        assert res.quarantined == ()
        assert res.warnings == ()

        layout = ensure_host_state_layout()
        service = LockfileService(layout)
        assert service.exists(server_id) is True
        lockfile = service.read(server_id)
        assert lockfile is not None
        assert lockfile.format == 2
        assert lockfile.mc == "1.20.4"
        assert lockfile.loader.id == "paper"
        assert lockfile.loader.version == "499"
        assert lockfile.base_overrides == {}
        assert lockfile.lec is None
        assert lockfile.modpack is None
        assert [f.path for f in lockfile.files] == ["mods/a.jar", "plugins/b.jar", "server.jar"]

        cas = ArtifactCas(layout.cas)
        for lf_file in lockfile.files:
            assert cas.has(lf_file.sha256) is True
            expected_hash = hashlib.sha256((server_dir / lf_file.path).read_bytes()).hexdigest()
            assert lf_file.sha256 == expected_hash

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_rerun_returns_already_present_without_rescanning(self, tmp_path: Path) -> None:
        server_dir = tmp_path / "server_data"
        server_dir.mkdir()
        (server_dir / "server.jar").write_bytes(b"jar-bytes")

        server_id = "srv-rerun"
        await self._seed_domain_server(server_id, server_dir)

        assert (await ensure_simple_baseline_lockfile(server_id)).status == "created"
        with patch(
            "app.modules.versioning.application.baseline_adoption.scan_server_tree",
            side_effect=AssertionError("scanner should not be called"),
        ):
            res2 = await ensure_simple_baseline_lockfile(server_id)
        assert res2.status == "already_present"
        assert res2.reason == "lockfile_already_exists"
        assert res2.files_count == 1

    @pytest.mark.asyncio
    async def test_malformed_existing_lockfile_propagates_domain_error(
        self, tmp_path: Path
    ) -> None:
        server_dir = tmp_path / "server_data"
        server_dir.mkdir()
        (server_dir / "server.jar").write_bytes(b"jar-bytes")

        server_id = "srv-malformed"
        await self._seed_domain_server(server_id, server_dir)

        lockfile_path = LockfileService(ensure_host_state_layout()).path_for(server_id)
        lockfile_path.parent.mkdir(parents=True, exist_ok=True)
        malformed_bytes = b'{"format": 2, "mc":'
        lockfile_path.write_bytes(malformed_bytes)

        with pytest.raises((LockfileFormatError, LockfileInvalidError)):
            await ensure_simple_baseline_lockfile(server_id)
        assert lockfile_path.read_bytes() == malformed_bytes

    @pytest.mark.asyncio
    async def test_advanced_no_deployment_and_empty_root_skipped(self, tmp_path: Path) -> None:
        server_dir = tmp_path / "server_data"
        server_dir.mkdir()

        await self._seed_domain_server("srv-advanced", server_dir, mode=ServerMode.ADVANCED)
        res_adv = await ensure_simple_baseline_lockfile("srv-advanced")
        assert res_adv.status == "skipped" and res_adv.reason == "not_simple"

        await self._seed_domain_server("srv-no-dep", server_dir, has_deployment=False)
        res_nd = await ensure_simple_baseline_lockfile("srv-no-dep")
        assert res_nd.status == "skipped" and res_nd.reason == "no_deployment"

        await self._seed_domain_server("srv-empty-root", root_path="")
        res_er = await ensure_simple_baseline_lockfile("srv-empty-root")
        assert res_er.status == "skipped" and res_er.reason == "no_deployment"

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_working_directory_honoured(self, tmp_path: Path) -> None:
        raw_root = tmp_path / "raw_root"
        sub_dir = raw_root / "minecraft_server"
        sub_dir.mkdir(parents=True)
        (sub_dir / "server.jar").write_bytes(b"nested-server-jar")
        (raw_root / "decoy.jar").write_bytes(b"decoy-should-not-be-scanned")

        await self._seed_domain_server(
            "srv-workdir", raw_root, working_directory="minecraft_server"
        )
        res = await ensure_simple_baseline_lockfile("srv-workdir")
        assert res.status == "created" and res.files_count == 1
        lockfile = LockfileService(ensure_host_state_layout()).read("srv-workdir")
        assert lockfile is not None
        assert [f.path for f in lockfile.files] == ["server.jar"]

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_quarantined_evil_jar_recorded_and_excluded(self, tmp_path: Path) -> None:
        server_dir = tmp_path / "server_data"
        (server_dir / "config").mkdir(parents=True)
        (server_dir / "server.jar").write_bytes(b"valid-server")
        (server_dir / "config" / "evil.jar").write_bytes(b"evil-jar-content")

        await self._seed_domain_server("srv-quarantine", server_dir)
        res = await ensure_simple_baseline_lockfile("srv-quarantine")
        assert res.status == "created"
        assert res.quarantined == ("config/evil.jar",)
        assert res.files_count == 1 and res.cas_ingested == 1
        lockfile = LockfileService(ensure_host_state_layout()).read("srv-quarantine")
        assert lockfile is not None
        assert [f.path for f in lockfile.files] == ["server.jar"]

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_symlinked_jar_skipped_and_directory_swap_fails(self, tmp_path: Path) -> None:
        server_dir = tmp_path / "server_data"
        mods_dir = server_dir / "mods"
        mods_dir.mkdir(parents=True)
        outside_target = tmp_path / "outside.jar"
        outside_target.write_bytes(b"outside-jar")
        os.symlink(outside_target, mods_dir / "sym.jar")
        (server_dir / "server.jar").write_bytes(b"normal-server")

        await self._seed_domain_server("srv-symlink", server_dir)
        res = await ensure_simple_baseline_lockfile("srv-symlink")
        assert res.status == "created" and res.files_count == 1

        server_dir_swap = tmp_path / "server_swap"
        server_dir_swap.mkdir()
        (server_dir_swap / "server.jar").write_bytes(b"server")
        await self._seed_domain_server("srv-swap", server_dir_swap)

        service = LockfileService(ensure_host_state_layout())
        with (
            patch(
                "app.modules.versioning.application.baseline_adoption.open_safe_path_fd",
                side_effect=SymlinkEscapeError("Directory swapped for symlink"),
            ),
            pytest.raises(SymlinkEscapeError, match="Directory swapped for symlink"),
        ):
            await ensure_simple_baseline_lockfile("srv-swap")
        assert service.exists("srv-swap") is False

    @pytest.mark.asyncio
    async def test_truncated_scan_raises_validation_error(self, tmp_path: Path) -> None:
        server_dir = tmp_path / "server_data"
        server_dir.mkdir()
        (server_dir / "server.jar").write_bytes(b"server")
        await self._seed_domain_server("srv-truncated", server_dir)

        truncated_report = ScanReport(
            root=server_dir,
            files=(ScannedFile(path="server.jar", classification="A-JAR", size=6),),
            by_class={"A-JAR": 1},
            quarantined=(),
            skipped_symlinks=(),
            skipped_dirs=(),
            case_collisions=(),
            total_bytes=6,
            truncated=True,
        )
        service = LockfileService(ensure_host_state_layout())
        with (
            patch(
                "app.modules.versioning.application.baseline_adoption.scan_server_tree",
                return_value=truncated_report,
            ),
            pytest.raises(ValidationError, match="Server tree scan was truncated"),
        ):
            await ensure_simple_baseline_lockfile("srv-truncated")
        assert service.exists("srv-truncated") is False

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_cas_ingest_and_copy_phase_errors_leave_no_lockfile_or_tmp(
        self, tmp_path: Path
    ) -> None:
        server_dir = tmp_path / "server_data"
        server_dir.mkdir()
        (server_dir / "server.jar").write_bytes(b"server")
        await self._seed_domain_server("srv-cas-fail", server_dir)

        layout = ensure_host_state_layout()
        service = LockfileService(layout)
        with (
            patch.object(ArtifactCas, "put_file", side_effect=OSError("CAS disk error")),
            pytest.raises(OSError, match="CAS disk error"),
        ):
            await ensure_simple_baseline_lockfile("srv-cas-fail")
        assert service.exists("srv-cas-fail") is False
        meta = layout.server_meta_dir("srv-cas-fail")
        if meta.exists():
            assert list(meta.glob(".*.tmp")) == []

        await self._seed_domain_server("srv-fsync-fail", server_dir)
        with (
            patch("os.fsync", side_effect=OSError(28, "No space left on device")),
            pytest.raises(OSError, match="No space left on device"),
        ):
            await ensure_simple_baseline_lockfile("srv-fsync-fail")
        assert service.exists("srv-fsync-fail") is False
        meta2 = layout.server_meta_dir("srv-fsync-fail")
        if meta2.exists():
            assert list(meta2.glob(".onx-adopt.*.tmp")) == []

    @pytest.mark.asyncio
    async def test_non_posix_preflight_and_containment_violation(self, tmp_path: Path) -> None:
        server_dir = tmp_path / "server_data"
        server_dir.mkdir()
        (server_dir / "server.jar").write_bytes(b"server")
        await self._seed_domain_server("srv-non-posix", server_dir)

        with (
            patch(
                "app.modules.versioning.application.baseline_adoption._platform_is_posix",
                return_value=False,
            ),
            pytest.raises(CasUnsupportedPlatformError, match="only supported on POSIX"),
        ):
            await ensure_simple_baseline_lockfile("srv-non-posix")

        layout = ensure_host_state_layout()
        server_inside = layout.root / "sub_server"
        server_inside.mkdir(parents=True, exist_ok=True)
        await self._seed_domain_server("srv-containment", server_inside)
        with pytest.raises(ValidationError, match="cannot be inside host-state directory"):
            await ensure_simple_baseline_lockfile("srv-containment")

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_reconcile_addons_reflects_live_plugin_add_and_delete(
        self, tmp_path: Path
    ) -> None:
        server_dir = tmp_path / "server_reconcile"
        plugins_dir = server_dir / "plugins"
        plugins_dir.mkdir(parents=True)
        (server_dir / "server.jar").write_bytes(b"paper-jar")
        old_jar = plugins_dir / "OldPlugin.jar"
        old_jar.write_bytes(b"old-plugin-bytes")

        server_id = "srv-reconcile-addons"
        await self._seed_domain_server(server_id, server_dir)

        first = await ensure_simple_baseline_lockfile(server_id)
        assert first.status == "created" and first.files_count == 2

        old_jar.unlink()
        (plugins_dir / "NewPlugin.jar").write_bytes(b"new-plugin-bytes")

        noop = await ensure_simple_baseline_lockfile(server_id)
        assert noop.status == "already_present" and noop.files_count == 2

        reconciled = await ensure_simple_baseline_lockfile(server_id, reconcile_addons=True)
        assert reconciled.status == "reconciled" and reconciled.files_count == 2
        lf = LockfileService(ensure_host_state_layout()).read(server_id)
        assert lf is not None
        relpaths = [f.path for f in lf.files]
        assert "plugins/NewPlugin.jar" in relpaths
        assert "plugins/OldPlugin.jar" not in relpaths


# ===========================================================================
# SECTION 6: Secret Scanner, Secret Properties & Class-C Vault
# ===========================================================================


class TestSecretPropertiesAndScanner:
    """Secret property classification, structured & pattern secret scanner, and Git init guard."""

    DISCORD_BOT_TOKEN = "M" + ("A" * 24) + "." + ("B" * 6) + "." + ("C" * 27)
    GITHUB_PAT = "ghp_" + ("A" * 36)
    GITHUB_FINE_GRAINED_PAT = "github_pat_" + ("B" * 30)
    AWS_ACCESS_KEY = "AKIA" + ("A" * 16)
    DISCORD_WEBHOOK = (
        "https://discord.com/api/webhooks/123456789012345678/abcdefghijklmnopqrstuvwxyzABCDEF"
    )
    SLACK_WEBHOOK = "https://hooks.slack.com/services/T00000000/B00000000/XXXXXXXXXXXXXXXXXXXXXXXX"
    PRIVATE_KEY = "-----BEGIN RSA PRIVATE KEY-----\nMIIEexample\n-----END RSA PRIVATE KEY-----"
    LUCKPERMS_SECRET = "S3cr3t-LuckPerms-Pass-2026"
    LUCKPERMS_CONFIG = (
        "storage-method: MySQL\n"
        "data:\n"
        '  address: "localhost:3306"\n'
        '  database: "luckperms"\n'
        '  username: "luckperms"\n'
        f'  password: "{LUCKPERMS_SECRET}"\n'
    )
    MULTI_DOC_SECRET = "S3cr3t-Multi-Doc-Pass-2026"

    def test_secret_property_key_positive_and_negative(self) -> None:
        redacted_keys = [
            "rcon.password",
            "RCON_PASSWORD",
            "serverPassword",
            "api-key",
            "my-token",
            "my_secret",
            "password",
            "secret",
            "token",
            "apikey",
            "auth.token",
            "api_key",
            "server-password",
        ]
        for key in redacted_keys:
            assert is_secret_property_key(key) is True, f"Expected {key} to be redacted"

        visible_keys = [
            "monkey",
            "turkey",
            "level-seed",
            "query.port",
            "motd",
            "whitelist",
            "server-port",
            "difficulty",
            "gamemode",
            "max-players",
            "secretkey",
        ]
        for key in visible_keys:
            assert is_secret_property_key(key) is False, f"Expected {key} to be visible"

    @pytest.mark.parametrize(
        ("path", "text", "kind"),
        [
            ("config/key.pem", PRIVATE_KEY, "forbidden-extension"),
            ("config/app.yml", PRIVATE_KEY, "private-key"),
            ("config/app.yml", DISCORD_BOT_TOKEN, "discord-bot-token"),
            ("config/app.yml", DISCORD_WEBHOOK, "discord-webhook"),
            ("config/app.yml", SLACK_WEBHOOK, "slack-webhook"),
            ("config/app.yml", GITHUB_PAT, "github-pat"),
            ("config/app.yml", GITHUB_FINE_GRAINED_PAT, "github-pat"),
            ("config/app.yml", AWS_ACCESS_KEY, "aws-access-key"),
        ],
    )
    def test_pattern_findings(self, path: str, text: str, kind: str) -> None:
        findings = scan_bytes(path, text.encode("utf-8"))
        assert kind in {finding.kind for finding in findings}

    def test_forbidden_extensions_binary_and_secret_redaction(self) -> None:
        for suffix in (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".KEY"):
            assert scan_bytes(f"config/server{suffix}", b"not necessarily a secret")[0].kind == (
                "forbidden-extension"
            )

        png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"payload"
        assert scan_bytes("server-icon.png", png) == ()
        assert scan_bytes("config/key.pem", png)[0].kind == "forbidden-extension"

        with pytest.raises(SecretFileInGitForbiddenError) as exc_info:
            assert_no_secrets("config/app.yml", f"token: {self.GITHUB_PAT}\n".encode())
        assert self.GITHUB_PAT not in str(exc_info.value)
        assert self.GITHUB_PAT not in json.dumps(exc_info.value.details)
        assert exc_info.value.code == "SECRET_FILE_IN_GIT_FORBIDDEN"
        assert exc_info.value.http_status == 422
        assert exc_info.value.details["findings"][0]["kind"] == "github-pat"

    @pytest.mark.parametrize(
        ("path", "text", "expected_key"),
        [
            ("plugins/LuckPerms/config.yml", LUCKPERMS_CONFIG, "data.password"),
            ("config/app.yml", "rcon:\n  password: secret-value\n", "rcon.password"),
            ("config/app.json", '{"rcon": {"password": "secret-value"}}', "rcon.password"),
            ("config/app.toml", '[rcon]\npassword = "secret-value"\n', "rcon.password"),
            ("config/app.properties", "rcon.password=secret-value\n", "rcon.password"),
            ("config/app.yml", "bot-token: secret-value\n", "bot-token"),
            ("config/app.yml", "database:\n  password: secret-value\n", "database.password"),
            ("config/app.json", '{"api_key": "secret-value"}', "api_key"),
            (
                "config/app.yml",
                "data:\n  mongo:\n    password: nested-secret\n",
                "data.mongo.password",
            ),
            (
                "config/app.yml",
                "settings:\n  database:\n    password: nested-secret\n",
                "settings.database.password",
            ),
            ("config/app.yml", "rabbitmq:\n  password: broker-secret\n", "rabbitmq.password"),
            ("config/app.yml", "nats:\n  password: broker-secret\n", "nats.password"),
            (
                "config/app.yml",
                "accounts:\n  - name: one\n    password: list-secret\n",
                "accounts[0].password",
            ),
            ("config/app.yml", "rcon:\n  - pass: rcon-secret\n", "rcon[0].pass"),
            ("config/app.json", '[{"password": "top-level-array-secret"}]', "[0].password"),
            (
                "config/app.json",
                '{"items": [{"password": "nested-array-secret"}]}',
                "items[0].password",
            ),
            ("config/app.toml", '[data]\npassword = "toml-secret"\n', "data.password"),
            (
                "config/app.toml",
                '[[databases]]\npassword = "toml-array-secret"\n',
                "databases[0].password",
            ),
            ("config/app.properties", "db.password=properties-secret\n", "db.password"),
            ("config/app.properties", "storage.password=properties-secret\n", "storage.password"),
            ("config/app.yml", "data:\n  passwd: passwd-secret\n", "data.passwd"),
            ("config/app.yml", "data:\n  pwd: pwd-secret\n", "data.pwd"),
        ],
    )
    def test_sensitive_structured_key_vectors(
        self, path: str, text: str, expected_key: str
    ) -> None:
        findings = scan_bytes(path, text.encode("utf-8"))
        assert any(
            finding.kind == "sensitive-key" and finding.key == expected_key for finding in findings
        ), findings

    @pytest.mark.parametrize(
        ("path", "text"),
        [
            ("config/app.yml", "rcon:\n  password: ${ONX_SECRET_RCON_PASSWORD}\n"),
            ("config/app.json", '{"rcon": {"password": ""}}'),
            ("config/app.toml", '[rcon]\npassword = "none"\n'),
            ("config/app.properties", "rcon.password=changeme\n"),
            ("config/app.yml", "bot-token: password\n"),
            ("config/app.yml", "motd: Hello\nmax-players: 20\n"),
            ("config/app.json", '{"motd": "Hello", "view-distance": 10}'),
            (
                "plugins/LuckPerms/config.yml",
                LUCKPERMS_CONFIG.replace(
                    f'"{LUCKPERMS_SECRET}"', '"${ONX_SECRET_LUCKPERMS_DB_PASSWORD}"'
                ),
            ),
            ("config/app.yml", "password-required: true\n"),
            ("config/app.yml", 'password-policy: "min length 8"\n'),
            ("config/app.yml", 'password: ""\n'),
            ("config/app.yml", "password: false\n"),
            ("config/app.yml", "password: true\n"),
            ("config/app.yml", "password: changeme\n"),
            ("config/app.yml", 'password: "   "\n'),
            ("config/app.yml", 'password: "null"\n'),
            ("config/app.yml", 'password: "~"\n'),
            ("config/app.yml", 'password: "NONE"\n'),
            ("config/app.yml", "password: ${onx_secret_luckperms_db_password}\n"),
            ("config/app.json", '{"password": true}'),
            ("config/app.properties", "password=false\n"),
            ("config/app.properties", "password-required true\n"),
            ("config/app.properties", "password=   \n"),
            ("config/app.properties", "password=${ONX_SECRET_DB_PASSWORD}\n"),
            ("config/app.properties", 'password="none"\n'),
        ],
    )
    def test_placeholders_booleans_and_non_sensitive_values_allowed(
        self, path: str, text: str
    ) -> None:
        assert scan_bytes(path, text.encode("utf-8")) == ()

    @pytest.mark.parametrize(
        ("path", "text", "expected_keys"),
        [
            (
                "config/case.yml",
                "Password: Case-Secret\nPASSWORD: Upper-Secret\nBot_Token: Case-Token\n",
                {"Password", "PASSWORD", "Bot_Token"},
            ),
            (
                "config/quoted.yml",
                '"password": Quoted-Secret\n\'data.password\': Quoted-Dot-Secret\n',
                {"password", "data.password"},
            ),
            (
                "config/app.properties",
                '"db.password"=Quoted-Prop-Secret\n\'storage.password\'=Quoted-Storage-Secret\n',
                {"db.password", "storage.password"},
            ),
            (
                "config/anchors.yml",
                "defaults:\n  password: &pw Anchored-Secret\ndata:\n  password: *pw\n",
                {"defaults.password", "data.password"},
            ),
            (
                "config/merge.yml",
                "defaults: &pw\n  password: Merged-Secret\ndata:\n  <<: *pw\n",
                {"defaults.password", "data.password"},
            ),
            ("config/whitespace.yml", 'password: "  padded secret  "\n', {"password"}),
            ("config/app.properties", "password=  padded secret  \n", {"password"}),
            ("config/app.properties", "password space-separated-secret\n", {"password"}),
            ("config/quoted.toml", '"password" = "toml-quoted-secret"\n', {"password"}),
        ],
    )
    def test_bypass_attempts_are_detected(
        self, path: str, text: str, expected_keys: set[str]
    ) -> None:
        findings = scan_bytes(path, text.encode("utf-8"))
        found = {finding.key for finding in findings if finding.kind == "sensitive-key"}
        assert expected_keys <= found, (expected_keys, findings)

    def test_redaction_keeps_only_kind_and_key_metadata_and_malformed_pattern_scan(self) -> None:
        with pytest.raises(SecretFileInGitForbiddenError) as exc_info:
            assert_no_secrets("plugins/LuckPerms/config.yml", self.LUCKPERMS_CONFIG.encode())
        assert self.LUCKPERMS_SECRET not in str(exc_info.value)
        assert self.LUCKPERMS_SECRET not in json.dumps(exc_info.value.details)
        assert exc_info.value.details["findings"] == [
            {"kind": "sensitive-key", "key": "data.password"}
        ]
        assert all(set(f) == {"kind", "key"} for f in exc_info.value.details["findings"])

        assert any(
            f.kind == "github-pat"
            for f in scan_bytes("config/broken.json", f'{{"token": "{self.GITHUB_PAT}"'.encode())
        )
        assert scan_bytes("config/broken.json", b'{"token": ') == ()

    @pytest.mark.parametrize(
        ("text", "expected_key"),
        [
            (f"---\ndata:\n  password: {MULTI_DOC_SECRET}\n---\nother: 1\n", "data.password"),
            (f"---\nfoo: bar\n---\ndata:\n  password: {MULTI_DOC_SECRET}\n", "data.password"),
            (f"---\n---\npassword: {MULTI_DOC_SECRET}\n", "password"),
            (f"---\npassword: {MULTI_DOC_SECRET}\n---\n: [unclosed\n", "password"),
        ],
    )
    def test_multi_document_yaml_secrets_detected(self, text: str, expected_key: str) -> None:
        findings = scan_bytes("config/multi.yml", text.encode("utf-8"))
        assert any(
            finding.kind == "sensitive-key" and finding.key == expected_key for finding in findings
        ), findings

    def test_multi_document_yaml_placeholders_redaction_and_validate_structured(self) -> None:
        placeholder_doc = (
            "---\ndata:\n  password: ${ONX_SECRET_DB_PASSWORD}\n"
            "---\nbot-token: changeme\n---\nenabled: false\n"
        )
        assert scan_bytes("config/multi.yml", placeholder_doc.encode("utf-8")) == ()

        secret_doc = f"---\nfoo: bar\n---\ndata:\n  password: {self.MULTI_DOC_SECRET}\n"
        with pytest.raises(SecretFileInGitForbiddenError) as exc_info:
            assert_no_secrets("config/multi.yml", secret_doc.encode("utf-8"))
        assert self.MULTI_DOC_SECRET not in str(exc_info.value)
        assert self.MULTI_DOC_SECRET not in json.dumps(exc_info.value.details)
        assert exc_info.value.details["findings"] == [
            {"kind": "sensitive-key", "key": "data.password"}
        ]

        _validate_structured("config/multi.yml", b"---\nenabled: true\n---\nmotd: Hello\n")
        with pytest.raises(ValidationError):
            _validate_structured("config/multi.yml", b"---\nkey: value\n---\n: [unclosed\n")

    @POSIX_ONLY
    def test_initial_commit_blocks_secret_and_allows_placeholders(self, tmp_path: Path) -> None:
        layout = _make_layout(tmp_path)
        root_blocked = tmp_path / "servers" / "srv-1"
        root_blocked.mkdir(parents=True)
        _write_file(root_blocked, "server.properties", "motd=Hello\n")
        _write_file(root_blocked, "config/app.yml", f"bot-token: {self.DISCORD_BOT_TOKEN}\n")

        with pytest.raises(SecretFileInGitForbiddenError) as exc_info:
            GitRepositoryService(layout).initialize("srv-1", root_blocked, _make_lockfile())
        assert self.DISCORD_BOT_TOKEN not in str(exc_info.value)
        assert not (layout.repos / "srv-1" / "repo.git").exists()
        assert not (root_blocked / ".onx" / "worktrees" / "main").exists()

        root_ok = tmp_path / "servers" / "srv-2"
        root_ok.mkdir(parents=True)
        _write_file(root_ok, "server.properties", "motd=Hello\n")
        _write_file(root_ok, "config/app.yml", "bot-token: ${ONX_SECRET_BOT_TOKEN}\n")
        result = GitRepositoryService(layout).initialize("srv-2", root_ok, _make_lockfile())
        assert result.status == "created"
        assert (root_ok / ".onx" / "worktrees" / "main" / "config" / "app.yml").read_text(
            encoding="utf-8"
        ) == "bot-token: ${ONX_SECRET_BOT_TOKEN}\n"
        assert (result.worktree_path / GITATTRIBUTES_RELPATH).is_file()


@dataclass
class _ClassCVaultEnv:
    layout: HostStateLayout
    engine: Any
    factory: sessionmaker[Session]
    service: ClassCSnapshotService
    vault: ServerSecretVault


class _RecordingExportService:
    def __init__(self) -> None:
        self.requests: list[Any] = []
        self.secret_checks: list[dict[str, str]] = []

    def assert_no_unresolved_secrets(
        self,
        _server_id: str,
        _server_root: str | Path,
        _commit_sha: str,
        *,
        secrets: dict[str, str] | None = None,
    ) -> None:
        self.secret_checks.append(dict(secrets or {}))

    def export(self, request: Any, *, fencing_verifier: Any) -> CleanExportResult:
        fencing_verifier()
        self.requests.append(request)
        return CleanExportResult(
            root=Path(request.destination),
            marker_path=Path(request.destination) / ".onx-complete.json",
            file_count=0,
            total_bytes=0,
            export_id=request.export_id,
        )


class TestClassCVaultAndSecrets:
    """Encrypted Class-C vault, server_secrets AES-GCM/AAD, KEK, reconciliation, and retention."""

    SERVER_A = "srv-p33-a"
    SERVER_B = "srv-p33-b"
    SERVER_RETENTION = "srv-p33-retention"
    SERVER_LEASE = "srv-p33-lease"
    SERVER_SECRETS = "srv-p33-secrets"
    SECRET = "correct-horse-battery-staple"
    KEY_A = bytes.fromhex("a5" * 32)
    KEY_B = bytes.fromhex("5a" * 32)

    @pytest.fixture
    def vault_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> Iterator[_ClassCVaultEnv]:
        monkeypatch.delenv("ONX_MASTER_KEK_FILE", raising=False)
        monkeypatch.setenv("ONX_MASTER_KEK", self.KEY_A.hex())
        layout = _make_layout(tmp_path)
        with _sync_engine_for_isolated_db() as (engine, factory):
            with factory() as session:
                for server_id in (
                    self.SERVER_A,
                    self.SERVER_B,
                    self.SERVER_RETENTION,
                    self.SERVER_LEASE,
                    self.SERVER_SECRETS,
                ):
                    session.add(
                        ServerModel(
                            id=server_id,
                            name=server_id,
                            minecraft_version="1.21",
                            server_type="paper",
                        )
                    )
                session.commit()
            service = ClassCSnapshotService(layout, sync_session_factory=factory)
            vault = ServerSecretVault(layout, sync_session_factory=factory)
            try:
                yield _ClassCVaultEnv(
                    layout=layout, engine=engine, factory=factory, service=service, vault=vault
                )
            finally:
                vault.close()
                service.close()

    @staticmethod
    def _set_env_kek(
        monkeypatch: pytest.MonkeyPatch, key: bytes, *, version: int | None = None
    ) -> None:
        monkeypatch.delenv("ONX_MASTER_KEK_FILE", raising=False)
        material = key.hex() if version in (None, 1) else f"{version}:{key.hex()}"
        monkeypatch.setenv("ONX_MASTER_KEK", material)

    @staticmethod
    def _clear_kek(monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ONX_MASTER_KEK", raising=False)
        monkeypatch.delenv("ONX_MASTER_KEK_FILE", raising=False)

    @staticmethod
    def _write_big_live(live: Path) -> bytes:
        live.mkdir(parents=True)
        (live / "ops.json").write_text('["alice"]', encoding="utf-8")
        warps_dir = live / "plugins" / "Essentials" / "warps"
        warps_dir.mkdir(parents=True)
        payload = bytes(range(256)) * (CHUNK_SIZE * 2 // 256) + b"tail" * 25
        (warps_dir / "big.yml").write_bytes(payload)
        return payload

    @staticmethod
    def _write_small_live(live: Path) -> None:
        live.mkdir(parents=True)
        (live / "ops.json").write_text('["alice"]', encoding="utf-8")
        (live / "plugins" / "Essentials" / "warps").mkdir(parents=True)
        (live / "plugins" / "Essentials" / "warps" / "home.yml").write_text(
            "home: 1\n", encoding="utf-8"
        )

    @staticmethod
    def _manifest(root: Path) -> dict[str, Any]:
        return json.loads((root / MANIFEST_FILENAME).read_text(encoding="utf-8"))

    @staticmethod
    def _canonical_bytes(payload: dict[str, Any]) -> bytes:
        return (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")

    @classmethod
    def _rewrite_manifest(
        cls,
        env: _ClassCVaultEnv,
        server_id: str,
        snapshot_id: str,
        manifest: dict[str, Any],
        *,
        sync_db: bool = True,
    ) -> str:
        root = env.layout.class_c_vault_dir(server_id) / snapshot_id
        raw = cls._canonical_bytes(manifest)
        (root / MANIFEST_FILENAME).write_bytes(raw)
        digest = hashlib.sha256(raw).hexdigest()
        if sync_db:
            env.service.repository.update_snapshot(server_id, snapshot_id, manifest_sha256=digest)
        return digest

    @staticmethod
    def _frames(blob: bytes) -> list[bytes]:
        frames: list[bytes] = []
        offset = 0
        while offset < len(blob):
            length = int.from_bytes(blob[offset : offset + 4], "big")
            offset += 4
            frames.append(blob[offset : offset + length])
            offset += length
        assert offset == len(blob)
        return frames

    @staticmethod
    def _frame(chunk: bytes) -> bytes:
        return len(chunk).to_bytes(4, "big") + chunk

    @staticmethod
    def _entry(manifest: dict[str, Any], relpath: str) -> dict[str, Any]:
        return next(item for item in manifest["files"] if item["relpath"] == relpath)

    @classmethod
    def _rewrite_blob(
        cls,
        env: _ClassCVaultEnv,
        server_id: str,
        snapshot_id: str,
        relpath: str,
        blob: bytes,
    ) -> dict[str, Any]:
        root = env.layout.class_c_vault_dir(server_id) / snapshot_id
        manifest = cls._manifest(root)
        entry = cls._entry(manifest, relpath)
        (root / entry["blob_relpath"]).write_bytes(blob)
        entry["ciphertext_size"] = len(blob)
        entry["ciphertext_sha256"] = hashlib.sha256(blob).hexdigest()
        cls._rewrite_manifest(env, server_id, snapshot_id, manifest)
        return manifest

    @staticmethod
    def _target_with_sentinel(tmp_path: Path) -> Path:
        target = tmp_path / "restore-target"
        target.mkdir()
        (target / "sentinel.txt").write_text("keep", encoding="utf-8")
        return target

    @staticmethod
    def _assert_untouched(target: Path) -> None:
        assert (target / "sentinel.txt").read_text(encoding="utf-8") == "keep"
        assert sorted(p.name for p in target.iterdir()) == ["sentinel.txt"]

    @staticmethod
    def _unwrap_dek(
        manifest: dict[str, Any], server_id: str, snapshot_id: str, key: bytes
    ) -> bytes:
        return AESGCM(key).decrypt(
            bytes.fromhex(manifest["dek_wrap_nonce"]),
            bytes.fromhex(manifest["wrapped_dek"]),
            dek_wrap_aad(server_id, snapshot_id, int(manifest["kek_version"])),
        )

    @staticmethod
    def _stored_secret_row(
        env: _ClassCVaultEnv, server_id: str, key_name: str
    ) -> ServerSecretModel:
        with env.factory() as session:
            return session.execute(
                select(ServerSecretModel).where(
                    ServerSecretModel.server_id == server_id,
                    ServerSecretModel.key_name == key_name,
                )
            ).scalar_one()

    @classmethod
    def _create_big_snapshot(cls, env: _ClassCVaultEnv, tmp_path: Path, snapshot_id: str) -> Path:
        live = tmp_path / f"live-{snapshot_id}"
        cls._write_big_live(live)
        env.service.create_snapshot(cls.SERVER_A, live, snapshot_id=snapshot_id)
        return env.layout.class_c_vault_dir(cls.SERVER_A) / snapshot_id

    @staticmethod
    def _init_export_repo(
        env: _ClassCVaultEnv, server_id: str, tmp_path: Path, files: dict[str, str]
    ) -> tuple[Path, str]:
        root = tmp_path / f"export-root-{server_id}"
        root.mkdir(parents=True)
        for relpath, content in files.items():
            _write_file(root, relpath, content)
        result = GitRepositoryService(env.layout).initialize(
            server_id, root, _make_lockfile(mc="1.21")
        )
        return root, result.main_sha

    # --- 1. Nonce & DEK uniqueness ---

    @POSIX_ONLY
    def test_nonce_and_dek_uniqueness(self, vault_env: _ClassCVaultEnv, tmp_path: Path) -> None:
        live = tmp_path / "live-big"
        payload = self._write_big_live(live)

        first = vault_env.service.create_snapshot(self.SERVER_A, live, snapshot_id="snap-nonce-1")
        second = vault_env.service.create_snapshot(self.SERVER_A, live, snapshot_id="snap-nonce-2")
        first_manifest = self._manifest(first.root)
        second_manifest = self._manifest(second.root)
        entry = self._entry(first_manifest, "plugins/Essentials/warps/big.yml")

        assert entry["chunk_count"] == 3
        assert entry["size"] == len(payload)
        base_nonce = bytes.fromhex(entry["base_nonce"])
        assert len({derive_chunk_nonce(base_nonce, idx) for idx in range(3)}) == 3
        assert len({bytes.fromhex(item["base_nonce"]) for item in first_manifest["files"]}) == 2
        assert first_manifest["wrapped_dek"] != second_manifest["wrapped_dek"]
        assert first_manifest["dek_wrap_nonce"] != second_manifest["dek_wrap_nonce"]
        assert (
            self._entry(first_manifest, "ops.json")["base_nonce"]
            != self._entry(second_manifest, "ops.json")["base_nonce"]
        )

    def test_derive_chunk_nonce_rejects_invalid_parameters(self) -> None:
        with pytest.raises(ValidationError):
            derive_chunk_nonce(b"short", 0)
        with pytest.raises(ValidationError):
            derive_chunk_nonce(b"0" * 12, -1)
        with pytest.raises(ValidationError):
            derive_chunk_nonce(b"0" * 12, 1 << 32)

    @POSIX_ONLY
    def test_secret_reextraction_rotates_dek_and_nonce(self, vault_env: _ClassCVaultEnv) -> None:
        vault_env.vault.store_secret(self.SERVER_SECRETS, "RCON_PASSWORD", "first-secret")
        first = self._stored_secret_row(vault_env, self.SERVER_SECRETS, "RCON_PASSWORD")

        vault_env.vault.store_secret(self.SERVER_SECRETS, "RCON_PASSWORD", "second-secret")
        second = self._stored_secret_row(vault_env, self.SERVER_SECRETS, "RCON_PASSWORD")

        assert bytes(first.wrapped_dek) != bytes(second.wrapped_dek)
        assert bytes(first.nonce) != bytes(second.nonce)
        assert bytes(first.ciphertext) != bytes(second.ciphertext)
        assert vault_env.vault.load_server_secrets(self.SERVER_SECRETS) == {
            "RCON_PASSWORD": "second-secret"
        }

    # --- 2. AAD binding ---

    @POSIX_ONLY
    @pytest.mark.parametrize(
        ("wrong_server", "wrong_snapshot", "wrong_relpath"),
        [
            (SERVER_B, "snap-aad", "ops.json"),
            (SERVER_A, "snap-other", "ops.json"),
            (SERVER_A, "snap-aad", "plugins/other.yml"),
        ],
    )
    def test_snapshot_chunk_aad_rejects_substitution(
        self,
        vault_env: _ClassCVaultEnv,
        tmp_path: Path,
        wrong_server: str,
        wrong_snapshot: str,
        wrong_relpath: str,
    ) -> None:
        live = tmp_path / "live-aad"
        self._write_small_live(live)
        vault_env.service.create_snapshot(self.SERVER_A, live, snapshot_id="snap-aad")
        root = vault_env.layout.class_c_vault_dir(self.SERVER_A) / "snap-aad"
        manifest = self._manifest(root)
        entry = self._entry(manifest, "ops.json")
        dek = self._unwrap_dek(manifest, self.SERVER_A, "snap-aad", self.KEY_A)
        base_nonce = bytes.fromhex(entry["base_nonce"])

        forged = AESGCM(dek).encrypt(
            derive_chunk_nonce(base_nonce, 0),
            b'["alice"]',
            chunk_aad(wrong_server, wrong_snapshot, wrong_relpath, 0, is_final=True),
        )
        self._rewrite_blob(vault_env, self.SERVER_A, "snap-aad", "ops.json", self._frame(forged))

        target = self._target_with_sentinel(tmp_path)
        with pytest.raises(ValidationError, match="authentication failed"):
            vault_env.service.restore_snapshot(self.SERVER_A, "snap-aad", target)
        self._assert_untouched(target)

    @POSIX_ONLY
    def test_secret_aad_rejects_cross_server_and_cross_key(
        self, vault_env: _ClassCVaultEnv
    ) -> None:
        vault_env.vault.store_secret(self.SERVER_SECRETS, "RCON_PASSWORD", self.SECRET)
        with vault_env.factory() as session:
            row = session.execute(
                select(ServerSecretModel).where(
                    ServerSecretModel.server_id == self.SERVER_SECRETS,
                    ServerSecretModel.key_name == "RCON_PASSWORD",
                )
            ).scalar_one()
            row.key_name = "OTHER_KEY"
            session.commit()
        with pytest.raises(ValidationError, match="Unable to decrypt server secret"):
            vault_env.vault.load_server_secrets(self.SERVER_SECRETS)

        vault_env.vault.store_secret(self.SERVER_SECRETS, "RCON_PASSWORD", self.SECRET)
        with vault_env.factory() as session:
            row = session.execute(
                select(ServerSecretModel).where(
                    ServerSecretModel.server_id == self.SERVER_SECRETS,
                    ServerSecretModel.key_name == "RCON_PASSWORD",
                )
            ).scalar_one()
            row.server_id = self.SERVER_A
            session.commit()
        with pytest.raises(ValidationError, match="Unable to decrypt server secret"):
            vault_env.vault.load_server_secrets(self.SERVER_A)

    @POSIX_ONLY
    def test_secret_aad_and_placeholder_normalization(self, vault_env: _ClassCVaultEnv) -> None:
        assert normalize_key_name("  rcon_password ") == "RCON_PASSWORD"
        with pytest.raises(ValidationError):
            normalize_key_name("bad-key!")

        result = extract_secret_from_bytes(
            self.SERVER_SECRETS,
            "plugins/example/config.yml",
            b"password: hunter2\n",
            secret_value="hunter2",
            key_name="example_password",
            vault=vault_env.vault,
        )
        assert result.content == b"password: ${ONX_SECRET_EXAMPLE_PASSWORD}\n"
        assert result.replaced_count == 1
        assert result.updated_content == result.content
        assert vault_env.vault.load_server_secrets(self.SERVER_SECRETS) == {
            "EXAMPLE_PASSWORD": "hunter2"
        }

    # --- 3. Truncation & tamper ---

    @POSIX_ONLY
    def test_restore_rejects_dropped_final_chunk(
        self, vault_env: _ClassCVaultEnv, tmp_path: Path
    ) -> None:
        root = self._create_big_snapshot(vault_env, tmp_path, "snap-truncated")
        entry = self._entry(self._manifest(root), "plugins/Essentials/warps/big.yml")
        frames = self._frames((root / entry["blob_relpath"]).read_bytes())
        assert len(frames) == 3
        self._rewrite_blob(
            vault_env,
            self.SERVER_A,
            "snap-truncated",
            "plugins/Essentials/warps/big.yml",
            self._frame(frames[0]) + self._frame(frames[1]),
        )

        target = self._target_with_sentinel(tmp_path)
        with pytest.raises(ValidationError, match="truncated"):
            vault_env.service.restore_snapshot(self.SERVER_A, "snap-truncated", target)
        self._assert_untouched(target)

    @POSIX_ONLY
    def test_restore_rejects_swapped_chunks_flipped_byte_and_altered_manifest(
        self, vault_env: _ClassCVaultEnv, tmp_path: Path
    ) -> None:
        # Swapped chunks
        root_swap = self._create_big_snapshot(vault_env, tmp_path, "snap-swapped")
        entry = self._entry(self._manifest(root_swap), "plugins/Essentials/warps/big.yml")
        frames = self._frames((root_swap / entry["blob_relpath"]).read_bytes())
        self._rewrite_blob(
            vault_env,
            self.SERVER_A,
            "snap-swapped",
            "plugins/Essentials/warps/big.yml",
            self._frame(frames[1]) + self._frame(frames[0]) + self._frame(frames[2]),
        )
        target = self._target_with_sentinel(tmp_path)
        with pytest.raises(ValidationError, match="authentication failed"):
            vault_env.service.restore_snapshot(self.SERVER_A, "snap-swapped", target)
        self._assert_untouched(target)

        # Flipped ciphertext byte
        root_flip = self._create_big_snapshot(vault_env, tmp_path, "snap-flipped")
        entry = self._entry(self._manifest(root_flip), "plugins/Essentials/warps/big.yml")
        blob = bytearray((root_flip / entry["blob_relpath"]).read_bytes())
        blob[-1] ^= 0x01
        (root_flip / entry["blob_relpath"]).write_bytes(bytes(blob))
        with pytest.raises(ValidationError, match="digest"):
            vault_env.service.restore_snapshot(self.SERVER_A, "snap-flipped", target)
        self._assert_untouched(target)

        # Altered manifest AAD field
        root_aad = self._create_big_snapshot(vault_env, tmp_path, "snap-aad-manifest")
        manifest = self._manifest(root_aad)
        self._entry(manifest, "plugins/Essentials/warps/big.yml")["relpath"] = (
            "plugins/Essentials/renamed.bin"
        )
        self._rewrite_manifest(vault_env, self.SERVER_A, "snap-aad-manifest", manifest)
        with pytest.raises(ValidationError, match="authentication failed"):
            vault_env.service.restore_snapshot(self.SERVER_A, "snap-aad-manifest", target)
        self._assert_untouched(target)

    @POSIX_ONLY
    def test_restore_rejects_corrupt_manifest_and_missing_marker(
        self, vault_env: _ClassCVaultEnv, tmp_path: Path
    ) -> None:
        live = tmp_path / "live-corrupt"
        self._write_small_live(live)
        vault_env.service.create_snapshot(self.SERVER_A, live, snapshot_id="snap-corrupt")
        root = vault_env.layout.class_c_vault_dir(self.SERVER_A) / "snap-corrupt"
        target = self._target_with_sentinel(tmp_path)

        (root / MANIFEST_FILENAME).write_bytes(b"{not-json")
        with pytest.raises(ValidationError, match="not valid JSON"):
            vault_env.service.restore_snapshot(self.SERVER_A, "snap-corrupt", target)
        self._assert_untouched(target)

        payload = {
            "created_at": "2026-11-16T00:00:00Z",
            "dek_wrap_nonce": "0" * 24,
            "files": [],
            "format_version": FORMAT_VERSION,
            "kek_version": 1,
            "pinned": True,
            "server_id": self.SERVER_A,
            "snapshot_id": "snap-corrupt",
            "wrapped_dek": "0" * 96,
        }
        (root / MANIFEST_FILENAME).write_bytes(self._canonical_bytes(payload))
        (root / COMPLETE_MARKER_NAME).unlink()
        with pytest.raises(ValidationError, match="missing"):
            vault_env.service.restore_snapshot(self.SERVER_A, "snap-corrupt", target)
        self._assert_untouched(target)

    @POSIX_ONLY
    def test_empty_file_round_trip_and_tamper_rejection(
        self, vault_env: _ClassCVaultEnv, tmp_path: Path
    ) -> None:
        live = tmp_path / "live-empty"
        live.mkdir()
        (live / "ops.json").write_text("[]", encoding="utf-8")
        empty = live / "plugins" / "Essentials" / "warps" / "empty.yml"
        empty.parent.mkdir(parents=True)
        empty.write_bytes(b"")

        vault_env.service.create_snapshot(self.SERVER_A, live, snapshot_id="snap-empty")
        root = vault_env.layout.class_c_vault_dir(self.SERVER_A) / "snap-empty"
        entry = self._entry(self._manifest(root), "plugins/Essentials/warps/empty.yml")
        assert entry["size"] == 0 and entry["chunk_count"] == 1 and entry["ciphertext_size"] == 20
        assert len(self._frames((root / entry["blob_relpath"]).read_bytes())) == 1

        restore = tmp_path / "restore-empty"
        restore.mkdir()
        assert vault_env.service.restore_snapshot(self.SERVER_A, "snap-empty", restore) == 2
        assert (restore / "plugins" / "Essentials" / "warps" / "empty.yml").read_bytes() == b""
        assert (restore / "ops.json").read_text(encoding="utf-8") == "[]"

        blob = bytearray((root / entry["blob_relpath"]).read_bytes())
        blob[-1] ^= 0x80
        (root / entry["blob_relpath"]).write_bytes(bytes(blob))
        with pytest.raises(ValidationError):
            vault_env.service.restore_snapshot(self.SERVER_A, "snap-empty", restore)
        assert (restore / "plugins" / "Essentials" / "warps" / "empty.yml").read_bytes() == b""

    # --- 4. manifest_sha256 ledger verification ---

    @POSIX_ONLY
    def test_restore_rejects_unregistered_or_mismatched_manifest_and_ledger_rows(
        self, vault_env: _ClassCVaultEnv, tmp_path: Path
    ) -> None:
        live = tmp_path / "live-ledger"
        self._write_small_live(live)
        vault_env.service.create_snapshot(self.SERVER_A, live, snapshot_id="snap-ledger")
        root = vault_env.layout.class_c_vault_dir(self.SERVER_A) / "snap-ledger"
        target = self._target_with_sentinel(tmp_path)

        # On-disk manifest modified without updating ledger
        orig_raw = (root / MANIFEST_FILENAME).read_bytes()
        manifest = self._manifest(root)
        manifest["pinned"] = False
        (root / MANIFEST_FILENAME).write_bytes(self._canonical_bytes(manifest))
        with pytest.raises(ValidationError, match="manifest digest"):
            vault_env.service.restore_snapshot(self.SERVER_A, "snap-ledger", target)
        self._assert_untouched(target)
        (root / MANIFEST_FILENAME).write_bytes(orig_raw)

        # Mismatched DB digest
        vault_env.service.repository.update_snapshot(
            self.SERVER_A, "snap-ledger", manifest_sha256="0" * 64
        )
        with pytest.raises(ValidationError, match="manifest digest"):
            vault_env.service.restore_snapshot(self.SERVER_A, "snap-ledger", target)
        self._assert_untouched(target)

        # Non-active status
        vault_env.service.repository.update_snapshot(self.SERVER_A, "snap-ledger", status="missing")
        with pytest.raises(ValidationError, match="not active"):
            vault_env.service.restore_snapshot(self.SERVER_A, "snap-ledger", target)
        self._assert_untouched(target)

        # Deleted ledger row
        vault_env.service.repository.delete_snapshot(self.SERVER_A, "snap-ledger")
        with pytest.raises(ValidationError, match="no active database ledger row"):
            vault_env.service.restore_snapshot(self.SERVER_A, "snap-ledger", target)
        self._assert_untouched(target)

    # --- 5. kek_version mismatch ---

    @POSIX_ONLY
    def test_snapshot_and_secret_vault_reject_kek_version_mismatch(
        self, vault_env: _ClassCVaultEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live = tmp_path / "live-kek-version"
        self._write_small_live(live)
        vault_env.service.create_snapshot(self.SERVER_A, live, snapshot_id="snap-kek-v1")
        vault_env.vault.store_secret(self.SERVER_SECRETS, "RCON_PASSWORD", self.SECRET)

        self._set_env_kek(monkeypatch, self.KEY_B, version=2)
        target = self._target_with_sentinel(tmp_path)
        with pytest.raises(MasterKekVersionMismatchError) as exc:
            vault_env.service.restore_snapshot(self.SERVER_A, "snap-kek-v1", target)
        assert exc.value.code == "MASTER_KEK_VERSION_MISMATCH"
        assert exc.value.http_status == 409
        assert exc.value.details == {"stored_kek_version": 1, "active_kek_version": 2}
        assert "stored kek_version=1" in str(exc.value)
        assert "active kek_version=2" in str(exc.value)
        self._assert_untouched(target)

        self._set_env_kek(monkeypatch, self.KEY_B, version=3)
        with pytest.raises(MasterKekVersionMismatchError) as exc2:
            vault_env.vault.load_server_secrets(self.SERVER_SECRETS)
        assert exc2.value.details == {"stored_kek_version": 1, "active_kek_version": 3}

    # --- 6. KEK errors, precedence, permissions & Simple-mode isolation ---

    def test_missing_and_invalid_kek_fail_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._clear_kek(monkeypatch)
        with pytest.raises(MasterKekMissingError) as missing:
            load_master_kek()
        assert missing.value.code == "MASTER_KEK_MISSING"
        assert missing.value.http_status == 503

        for bad_val in ("not-a-valid-key", "0:" + self.KEY_A.hex(), "1:" + "ab" * 31):
            monkeypatch.setenv("ONX_MASTER_KEK", bad_val)
            with pytest.raises(MasterKekInvalidError) as invalid:
                load_master_kek()
            assert invalid.value.code == "MASTER_KEK_INVALID"
            assert invalid.value.http_status == 503

    def test_kek_file_precedence_and_encodings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        kek_file = tmp_path / "master-kek"
        kek_file.write_text(self.KEY_A.hex(), encoding="utf-8")
        os.chmod(kek_file, 0o600)
        monkeypatch.setenv("ONX_MASTER_KEK_FILE", str(kek_file))
        monkeypatch.setenv("ONX_MASTER_KEK", self.KEY_B.hex())

        with caplog.at_level(
            logging.WARNING, logger="app.modules.versioning.infrastructure.vault_crypto"
        ):
            loaded = load_master_kek()

        assert loaded.key_bytes == self.KEY_A and loaded.kek_version == 1
        assert any(
            "Both ONX_MASTER_KEK_FILE and ONX_MASTER_KEK are set" in rec.getMessage()
            for rec in caplog.records
        )
        assert str(kek_file) in caplog.text
        assert self.KEY_A.hex() not in caplog.text
        assert self.KEY_B.hex() not in caplog.text

        self._clear_kek(monkeypatch)
        raw_file = tmp_path / "raw-kek"
        raw_file.write_bytes(bytes(range(32)))
        os.chmod(raw_file, 0o600)
        raw = load_master_kek(AppSettings(master_kek_file=str(raw_file)))
        assert raw.kek_version == 1 and raw.key_bytes == bytes(range(32))

        versioned = tmp_path / "versioned-kek"
        versioned.write_text(f"7:{self.KEY_A.hex()}", encoding="utf-8")
        os.chmod(versioned, 0o600)
        ver_loaded = load_master_kek(AppSettings(master_kek_file=str(versioned)))
        assert ver_loaded.kek_version == 7 and ver_loaded.key_bytes == self.KEY_A

        encoded = tmp_path / "base64-kek"
        encoded.write_text(base64.b64encode(self.KEY_B).decode("ascii"), encoding="utf-8")
        os.chmod(encoded, 0o600)
        assert load_master_kek(AppSettings(master_kek_file=str(encoded))).key_bytes == self.KEY_B

    @POSIX_ONLY
    def test_insecure_symlink_and_non_regular_kek_files_fail_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._clear_kek(monkeypatch)
        kek_file = tmp_path / "insecure-kek"
        kek_file.write_text(self.KEY_A.hex(), encoding="utf-8")
        os.chmod(kek_file, 0o644)

        with pytest.raises(SecurityPermissionError) as exc:
            load_master_kek(AppSettings(master_kek_file=str(kek_file), allow_insecure_keys=True))
        assert exc.value.code == "SECURITY_PERMISSION_ERROR"
        assert "Insecure file permissions" in str(exc.value)
        assert self.KEY_A.hex() not in str(exc.value)
        assert stat.S_IMODE(kek_file.stat().st_mode) == 0o644

        target = tmp_path / "real-kek"
        target.write_text(self.KEY_A.hex(), encoding="utf-8")
        os.chmod(target, 0o600)
        link = tmp_path / "linked-kek"
        link.symlink_to(target)
        with pytest.raises(SecurityPermissionError):
            load_master_kek(AppSettings(master_kek_file=str(link)))

        directory = tmp_path / "kek-dir"
        directory.mkdir()
        with pytest.raises(SecurityPermissionError):
            load_master_kek(AppSettings(master_kek_file=str(directory)))

    def test_simple_mode_and_empty_secrets_need_no_kek(
        self, vault_env: _ClassCVaultEnv, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._clear_kek(monkeypatch)
        assert vault_env.vault.load_server_secrets(self.SERVER_A) == {}
        assert vault_env.service.reconcile_snapshots() == ClassCReconcileSummary()
        assert AppSettings().advanced_mode_enabled is (os.name == "posix")

    @POSIX_ONLY
    def test_standalone_ledger_fallback_uses_layout_root(
        self, vault_env: _ClassCVaultEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert vault_env.layout.root.is_dir()
        monkeypatch.setattr(database, "_engine", None)
        monkeypatch.setattr(database, "_session_factory", None)
        settings = AppSettings(
            host_state_dir=str(tmp_path / "standalone-host-state"),
            servers_data_dir=str(tmp_path / "standalone-servers"),
        )
        layout = ensure_host_state_layout(settings)
        service = ClassCSnapshotService(layout)
        vault = ServerSecretVault(layout)
        live = tmp_path / "live-standalone"
        self._write_small_live(live)
        try:
            service.create_snapshot("srv-standalone", live, snapshot_id="snap-standalone")
            assert (layout.root / "class-c-vault.db").is_file()
            assert service.repository.get_snapshot("srv-standalone", "snap-standalone") is not None
            restore = tmp_path / "standalone-restore"
            restore.mkdir()
            assert service.restore_snapshot("srv-standalone", "snap-standalone", restore) == 2
            vault.store_secret("srv-standalone", "RCON_PASSWORD", self.SECRET)
            assert vault.load_server_secrets("srv-standalone") == {"RCON_PASSWORD": self.SECRET}
        finally:
            vault.close()
            service.close()

    # --- 7. Disk/DB crash reconciliation ---

    @POSIX_ONLY
    def test_reconcile_removes_orphans_marks_missing_and_runs_from_startup(
        self, vault_env: _ClassCVaultEnv, tmp_path: Path
    ) -> None:
        live = tmp_path / "live-reconcile"
        self._write_small_live(live)
        vault_env.service.create_snapshot(self.SERVER_A, live, snapshot_id="snap-keep")
        vault_env.service.create_snapshot(self.SERVER_A, live, snapshot_id="snap-orphan-db")
        vault_env.service.create_snapshot(self.SERVER_A, live, snapshot_id="snap-missing-disk")
        vault = vault_env.layout.class_c_vault_dir(self.SERVER_A)

        vault_env.service.repository.delete_snapshot(self.SERVER_A, "snap-orphan-db")
        (vault / "snap-missing-disk" / COMPLETE_MARKER_NAME).unlink()
        staging = vault / ".onx-snapshot-crash-abc"
        staging.mkdir()
        (staging / "partial").write_text("x", encoding="utf-8")
        incomplete = vault / "snap-incomplete-dir"
        incomplete.mkdir()
        (incomplete / MANIFEST_FILENAME).write_text("{}", encoding="utf-8")

        summary = vault_env.service.reconcile_snapshots(self.SERVER_A)
        assert "srv-p33-a/snap-orphan-db" in summary.removed_directories
        assert "srv-p33-a/snap-incomplete-dir" in summary.removed_directories
        assert "srv-p33-a/.onx-snapshot-crash-abc" in summary.removed_directories
        assert summary.removed_dirs == summary.removed_directories
        assert "srv-p33-a/snap-missing-disk" in summary.marked_missing
        assert summary.missing_snapshots == summary.marked_missing
        assert not (vault / "snap-orphan-db").exists()
        assert not staging.exists() and not incomplete.exists()
        assert (vault / "snap-keep").is_dir()

        row = vault_env.service.repository.get_snapshot(self.SERVER_A, "snap-missing-disk")
        assert row is not None and row.status == "missing"

        target = self._target_with_sentinel(tmp_path)
        with pytest.raises(ValidationError, match="not found"):
            vault_env.service.restore_snapshot(self.SERVER_A, "snap-missing-disk", target)
        self._assert_untouched(target)

        # Startup reconciler integration
        orphan = vault / "snap-startup-orphan"
        orphan.mkdir(parents=True)
        (orphan / COMPLETE_MARKER_NAME).write_text("{}", encoding="utf-8")
        (orphan / MANIFEST_FILENAME).write_text("{}", encoding="utf-8")
        reconciler = RefreshStartupReconciler(
            vault_env.layout,
            repository=SimpleNamespace(
                _session_factory=None, _sync_session_factory=vault_env.factory
            ),
            servers_data_dir=vault_env.layout.root / "servers",
        )
        errors: list[str] = []
        reconciler._reconcile_class_c_vault(errors)
        assert errors == []
        assert not orphan.exists()

    @POSIX_ONLY
    def test_reconcile_marks_missing_when_vault_root_deleted_and_rejects_symlink_root(
        self, vault_env: _ClassCVaultEnv, tmp_path: Path
    ) -> None:
        live = tmp_path / "live-lost-vault"
        self._write_small_live(live)
        vault_env.service.create_snapshot(self.SERVER_A, live, snapshot_id="snap-lost-vault")
        shutil.rmtree(vault_env.layout.class_c_vault)

        summary = vault_env.service.reconcile_snapshots()
        assert "srv-p33-a/snap-lost-vault" in summary.marked_missing
        row = vault_env.service.repository.get_snapshot(self.SERVER_A, "snap-lost-vault")
        assert row is not None and row.status == "missing"

        target = self._target_with_sentinel(tmp_path)
        with pytest.raises(ValidationError, match="not found"):
            vault_env.service.restore_snapshot(self.SERVER_A, "snap-lost-vault", target)
        self._assert_untouched(target)

        outside = tmp_path / "outside-vault"
        outside.mkdir()
        vault_env.layout.class_c_vault.symlink_to(outside)
        with pytest.raises(ValidationError, match="symlink"):
            vault_env.service.reconcile_snapshots()

    # --- 8. Zero secret leakage & POSIX modes ---

    @POSIX_ONLY
    def test_posix_modes_no_plaintext_and_failure_paths_never_leak(
        self, vault_env: _ClassCVaultEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live = tmp_path / "live-modes"
        self._write_small_live(live)
        vault_env.service.create_snapshot(self.SERVER_A, live, snapshot_id="snap-modes")
        vault_env.vault.store_secret(self.SERVER_SECRETS, "RCON_PASSWORD", self.SECRET)

        vault_dir = vault_env.layout.class_c_vault_dir(self.SERVER_A)
        root = vault_dir / "snap-modes"
        assert stat.S_IMODE(vault_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(root.stat().st_mode) == 0o700
        assert stat.S_IMODE((root / BLOBS_DIRNAME).stat().st_mode) == 0o700
        assert stat.S_IMODE((root / MANIFEST_FILENAME).stat().st_mode) == 0o600
        assert stat.S_IMODE((root / COMPLETE_MARKER_NAME).stat().st_mode) == 0o600
        for blob in (root / BLOBS_DIRNAME).rglob("*.enc"):
            assert stat.S_IMODE(blob.stat().st_mode) == 0o600
            assert b'["alice"]' not in blob.read_bytes()
            assert b"home: 1" not in blob.read_bytes()

        kek_obj = MasterKek(kek_version=9, key_bytes=self.KEY_A)
        assert self.KEY_A.hex() not in repr(kek_obj)
        assert "***REDACTED***" in repr(kek_obj)
        assert self.KEY_A.hex() not in str(kek_obj)

        self._set_env_kek(monkeypatch, self.KEY_B)
        target = self._target_with_sentinel(tmp_path)
        with pytest.raises(ValidationError) as wrong_key:
            vault_env.service.restore_snapshot(self.SERVER_A, "snap-modes", target)
        assert self.KEY_A.hex() not in repr(wrong_key.value)
        assert self.KEY_B.hex() not in repr(wrong_key.value)
        assert "REDACTED" not in repr(wrong_key.value)

        with vault_env.factory() as session:
            row = session.execute(
                select(ServerSecretModel).where(
                    ServerSecretModel.server_id == self.SERVER_SECRETS
                )
            ).scalar_one()
            row.ciphertext = b"\x00" * 17
            session.commit()
        with pytest.raises(ValidationError) as secret_error:
            vault_env.vault.load_server_secrets(self.SERVER_SECRETS)
        assert self.SECRET not in repr(secret_error.value)
        assert self.SECRET not in json.dumps(secret_error.value.details, default=str)
        assert "Unable to decrypt server secret" in str(secret_error.value)

    # --- 9. Retention, GC roots, lease concurrency & export substitution ---

    @POSIX_ONLY
    def test_retention_pinned_exempt_and_gc_roots(
        self, vault_env: _ClassCVaultEnv, tmp_path: Path
    ) -> None:
        live = tmp_path / "live-retention"
        live.mkdir()
        (live / "ops.json").write_text("[]", encoding="utf-8")

        for index in range(12):
            vault_env.service.create_snapshot(
                self.SERVER_RETENTION, live, snapshot_id=f"snap-{index:02d}", pinned=False
            )
        for index in range(2):
            vault_env.service.create_snapshot(
                self.SERVER_RETENTION, live, snapshot_id=f"pin-{index}", pinned=True
            )

        active = vault_env.service.repository.list_active(self.SERVER_RETENTION)
        assert len(active) == 12
        ids = {row.snapshot_id for row in active}
        assert "snap-00" not in ids and "snap-01" not in ids
        assert {"pin-0", "pin-1"} <= ids
        assert sum(1 for row in active if row.pinned) == 2
        vault = vault_env.layout.class_c_vault_dir(self.SERVER_RETENTION)
        assert not (vault / "snap-00").exists() and not (vault / "snap-01").exists()

        roots = vault_env.service.collect_gc_roots(self.SERVER_RETENTION)
        assert len(roots.snapshot_ids) == 12
        assert len(roots.snapshot_dirs) == 12
        assert len(roots.manifest_sha256s) == 12
        assert roots.blob_paths and all(p.is_file() for p in roots.blob_paths)

        vault_env.service.unpin_snapshot(self.SERVER_RETENTION, "pin-0")
        assert len(vault_env.service.repository.list_active(self.SERVER_RETENTION)) == 11
        vault_env.service.unpin_snapshot(self.SERVER_RETENTION, "pin-1")
        remaining = vault_env.service.repository.list_active(self.SERVER_RETENTION)
        assert len(remaining) == 10
        assert all(not row.pinned for row in remaining)
        assert {row.snapshot_id for row in remaining} == {
            f"snap-{index:02d}" for index in range(4, 12)
        } | {"pin-0", "pin-1"}
        assert len(vault_env.service.collect_gc_roots(self.SERVER_RETENTION).snapshot_ids) == 10

    @POSIX_ONLY
    def test_repo_lease_serializes_encrypted_snapshot_creation(
        self, vault_env: _ClassCVaultEnv, tmp_path: Path
    ) -> None:
        live = tmp_path / "live-lease"
        live.mkdir()
        (live / "ops.json").write_text("[]", encoding="utf-8")
        with vault_env.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO server_repo_leases "
                    "(server_id, fencing_token, previous_tree_retention, updated_at) "
                    "VALUES (:sid, 0, 'until_health_gate', CURRENT_TIMESTAMP)"
                ),
                {"sid": self.SERVER_LEASE},
            )
        lease = RepoLeaseManager(
            sync_session_factory=vault_env.factory,
            ttl_seconds=30.0,
            heartbeat_interval_seconds=10.0,
            wait_timeout_seconds=10.0,
        )
        barrier = threading.Barrier(2)
        intervals: list[tuple[float, float]] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def worker(index: int) -> None:
            try:
                barrier.wait(timeout=5)
                with lease.acquire_sync(self.SERVER_LEASE, holder=f"worker-{index}"):
                    started = time.monotonic()
                    vault_env.service.create_snapshot(
                        self.SERVER_LEASE, live, snapshot_id=f"lease-{index}"
                    )
                    finished = time.monotonic()
                with lock:
                    intervals.append((started, finished))
            except BaseException as exc:
                with lock:
                    errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(idx,), name=f"lease-worker-{idx}")
            for idx in range(2)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        assert not errors
        assert len(intervals) == 2
        first, second = sorted(intervals)
        assert first[1] <= second[0]
        assert {
            row.snapshot_id for row in vault_env.service.repository.list_active(self.SERVER_LEASE)
        } == {"lease-0", "lease-1"}

    def test_previous_tree_retention_policies(self) -> None:
        assert RETENTION_UNTIL_HEALTH_GATE == "until_health_gate"
        assert RETENTION_UNTIL_CONFIRM == "until_confirm"
        assert parse_retention_policy("until_health_gate") == ("until_health_gate", None)
        assert parse_retention_policy("until_confirm") == ("until_confirm", None)
        policy, window = parse_retention_policy("24h")
        assert policy == "24h"
        assert window is not None and window.total_seconds() == 24 * 3600

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_clean_export_adapter_substitutes_vault_secrets(
        self, vault_env: _ClassCVaultEnv, tmp_path: Path
    ) -> None:
        vault_env.vault.store_secret(self.SERVER_SECRETS, "RCON_PASSWORD", self.SECRET)
        recorder = _RecordingExportService()
        adapter = CleanExportStageAdapter(
            vault_env.layout,
            server_id=self.SERVER_SECRETS,
            server_root=tmp_path,
            lockfile=SimpleNamespace(lec=None),  # type: ignore[arg-type]
            loop=asyncio.get_running_loop(),
            export_service=recorder,  # type: ignore[arg-type]
            panel_properties={"rcon.password": "${ONX_SECRET_RCON_PASSWORD}"},
            jvm_args="",
            secret_vault=vault_env.vault,
        )
        result = await adapter(
            tmp_path / "staging", "0" * 40, export_id="exp-p33", fencing_verifier=lambda: None
        )
        assert result.export_id == "exp-p33"
        assert recorder.requests[0].secrets == {"RCON_PASSWORD": self.SECRET}

        empty = _RecordingExportService()
        adapter_empty = CleanExportStageAdapter(
            vault_env.layout,
            server_id=self.SERVER_A,
            server_root=tmp_path,
            lockfile=SimpleNamespace(lec=None),  # type: ignore[arg-type]
            loop=asyncio.get_running_loop(),
            export_service=empty,  # type: ignore[arg-type]
            secret_vault=vault_env.vault,
        )
        await adapter_empty(
            tmp_path / "staging-empty",
            "0" * 40,
            export_id="exp-empty",
            fencing_verifier=lambda: None,
        )
        assert empty.requests[0].secrets == {}

    # --- 10. format_version = 1 retirement ---

    @POSIX_ONLY
    def test_format_version_one_is_retired(
        self, vault_env: _ClassCVaultEnv, tmp_path: Path
    ) -> None:
        live = tmp_path / "live-v1"
        self._write_small_live(live)
        vault_env.service.create_snapshot(self.SERVER_A, live, snapshot_id="snap-v1")
        root = vault_env.layout.class_c_vault_dir(self.SERVER_A) / "snap-v1"
        for name in (MANIFEST_FILENAME, COMPLETE_MARKER_NAME):
            payload = json.loads((root / name).read_text(encoding="utf-8"))
            payload["format_version"] = 1
            (root / name).write_bytes(self._canonical_bytes(payload))

        target = self._target_with_sentinel(tmp_path)
        with pytest.raises(ValidationError, match="format_version"):
            vault_env.service.restore_snapshot(self.SERVER_A, "snap-v1", target)
        self._assert_untouched(target)

        summary = vault_env.service.reconcile_snapshots(self.SERVER_A)
        assert "srv-p33-a/snap-v1" in summary.removed_directories
        assert not root.exists()

    # --- 11. Default vault construction, exact-case preflight & JS script substitution ---

    @POSIX_ONLY
    @pytest.mark.asyncio
    async def test_clean_export_adapter_defaults_to_server_secret_vault(
        self, vault_env: _ClassCVaultEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vault_env.vault.store_secret(self.SERVER_SECRETS, "RCON_PASSWORD", self.SECRET)
        root, sha = self._init_export_repo(
            vault_env,
            self.SERVER_SECRETS,
            tmp_path,
            {"config/rcon.yml": "password: ${ONX_SECRET_RCON_PASSWORD}\n"},
        )
        default_vaults: list[ServerSecretVault] = []

        def _default_vault(layout: HostStateLayout) -> ServerSecretVault:
            vault = ServerSecretVault(layout, sync_session_factory=vault_env.factory)
            default_vaults.append(vault)
            return vault

        monkeypatch.setattr(runtime_adapters, "ServerSecretVault", _default_vault)
        adapter = CleanExportStageAdapter(
            vault_env.layout,
            server_id=self.SERVER_SECRETS,
            server_root=root,
            lockfile=_make_lockfile(mc="1.21"),
            loop=asyncio.get_running_loop(),
            panel_properties={},
            jvm_args="",
        )
        await asyncio.to_thread(
            adapter.assert_no_unresolved_secrets, self.SERVER_SECRETS, root, sha
        )
        result = await adapter(
            tmp_path / "default-vault-export",
            sha,
            export_id="exp-default-vault",
            fencing_verifier=lambda: None,
        )

        assert default_vaults
        exported = (result.root / "config" / "rcon.yml").read_text(encoding="utf-8")
        assert exported == f"password: {self.SECRET}\n"
        assert "${ONX_SECRET_" not in exported
        for vault in default_vaults:
            vault.close()

    @POSIX_ONLY
    def test_preflight_rejects_lowercase_secret_placeholder(
        self, vault_env: _ClassCVaultEnv, tmp_path: Path
    ) -> None:
        root, sha = self._init_export_repo(
            vault_env,
            self.SERVER_SECRETS,
            tmp_path,
            {"config/rcon.yml": "password: ${ONX_SECRET_rcon_pass}\n"},
        )
        service = CleanExportService(vault_env.layout)
        with pytest.raises(ValidationError, match="unresolved secret placeholders"):
            service.assert_no_unresolved_secrets(
                self.SERVER_SECRETS, root, sha, secrets={"RCON_PASS": "hunter2"}
            )
        service.assert_no_unresolved_secrets(
            self.SERVER_SECRETS, root, sha, secrets={"rcon_pass": "hunter2"}
        )

    @POSIX_ONLY
    def test_javascript_text_secret_is_substituted_and_fails_closed(
        self, vault_env: _ClassCVaultEnv, tmp_path: Path
    ) -> None:
        root, sha = self._init_export_repo(
            vault_env,
            self.SERVER_SECRETS,
            tmp_path,
            {"kubejs/server_scripts/hook.js": "const apiKey = '${ONX_SECRET_API_KEY}';\n"},
        )
        service = CleanExportService(vault_env.layout)
        result = service.export(
            CleanExportRequest(
                server_id=self.SERVER_SECRETS,
                server_root=root,
                commit_sha=sha,
                destination=tmp_path / "js-export",
                lockfile=_make_lockfile(mc="1.21"),
                secrets={"API_KEY": "api-secret"},
            )
        )
        exported = (result.root / "kubejs" / "server_scripts" / "hook.js").read_text(
            encoding="utf-8"
        )
        assert exported == "const apiKey = 'api-secret';\n"
        assert "${ONX_SECRET_" not in exported

        missing = tmp_path / "js-export-missing"
        with pytest.raises(ValidationError, match="Unresolved secret"):
            service.export(
                CleanExportRequest(
                    server_id=self.SERVER_SECRETS,
                    server_root=root,
                    commit_sha=sha,
                    destination=missing,
                    lockfile=_make_lockfile(mc="1.21"),
                    secrets={},
                )
            )
        assert not missing.exists()
