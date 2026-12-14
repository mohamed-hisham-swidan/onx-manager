"""Hermetic regressions for ports, reconciliation, upgrades, Git, admission, and SQLite."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import sqlite3
import struct
import subprocess
import threading
import zipfile
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError

from app.core.config import AppSettings
from app.core.host_state import ensure_host_state_layout
from app.core.persistence.db import (
    create_async_engine,
    create_engine,
    database,
    prune_sqlite_orphans,
    write_transaction,
)
from app.core.resource_budget import ResourceBudgetService
from app.modules.server.infrastructure.models import ServerModel
from app.modules.versioning.domain.lockfile import (
    EnvServer,
    LoaderRef,
    LockfileFile,
    LockfileV21,
    Origin,
)
from app.modules.versioning.domain.port_sets import HostPortSet
from app.modules.versioning.infrastructure.models import (
    ServerBranchModel,
    ServerCommitModel,
    ServerRuntimeModel,
    ServerTestRunModel,
)
from tests.helpers import seed_membership, seed_server, seed_user

POSIX_ONLY = pytest.mark.skipif(os.name != "posix", reason="requires a POSIX host")


def _layout(tmp_path: Path, name: str = "host-state") -> Any:
    settings = AppSettings(
        host_state_dir=str(tmp_path / name),
        servers_data_dir=str(tmp_path / "servers"),
    )
    return ensure_host_state_layout(settings)


def _lockfile(mc: str = "1.20.4", version: str = "499") -> LockfileV21:
    return LockfileV21(
        format=2,
        mc=mc,
        loader=LoaderRef(id="paper", version=version),
        base_overrides={},
        files=(
            LockfileFile(
                path="plugins/sample.jar",
                sha256="a" * 64,
                size=3,
                optional=False,
                env_server=EnvServer.REQUIRED,
                origin=Origin.USER,
            ),
        ),
    )


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "Hermetic Test",
            "GIT_AUTHOR_EMAIL": "hermetic-test@example.com",
            "GIT_COMMITTER_NAME": "Hermetic Test",
            "GIT_COMMITTER_EMAIL": "hermetic-test@example.com",
        }
    )
    return env


def _raw_git(
    repo_git: Path,
    *args: str,
    index_file: Path | None = None,
    input_bytes: bytes | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    env = _git_env()
    if index_file is not None:
        env["GIT_INDEX_FILE"] = str(index_file)
    proc = subprocess.run(
        ["git", "--git-dir", str(repo_git), *args],
        capture_output=True,
        env=env,
        input=input_bytes,
        check=False,
    )
    if check and proc.returncode != 0:
        raise AssertionError(proc.stderr.decode("utf-8", "replace"))
    return proc


def _wt_git(worktree: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(worktree), *args],
        capture_output=True,
        check=True,
        env=_git_env(),
        text=True,
    )


def _blob_oid(repo_git: Path, content: bytes) -> str:
    proc = _raw_git(repo_git, "hash-object", "-w", "--stdin", input_bytes=content)
    return proc.stdout.decode().strip()


def _plumbing_commit(
    repo_git: Path,
    parent_sha: str,
    message: str,
    *,
    changes: dict[str, tuple[str, str]] | None = None,
    remove: list[str] | None = None,
    index_path: Path,
    worktree: Path | None = None,
) -> str:
    index_path.unlink(missing_ok=True)

    def _run(*args: str, input_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        env = _git_env()
        env["GIT_INDEX_FILE"] = str(index_path)
        if worktree is not None:
            cmd = ["git", "-C", str(worktree), *args]
        else:
            cmd = ["git", "--git-dir", str(repo_git), *args]
        proc = subprocess.run(cmd, capture_output=True, env=env, input=input_bytes, check=False)
        if proc.returncode != 0:
            raise AssertionError(proc.stderr.decode("utf-8", "replace"))
        return proc

    _run("read-tree", parent_sha)
    for path, (mode, oid) in (changes or {}).items():
        _run("update-index", "--add", "--cacheinfo", f"{mode},{oid},{path}")
    for path in remove or []:
        _run("update-index", "--force-remove", "--", path)
    tree = _run("write-tree").stdout.decode().strip()
    proc = _run("commit-tree", tree, "-p", parent_sha, "-m", message)
    return proc.stdout.decode().strip()


def _build_git_repo(
    tmp_path: Path, sid: str = "srv-git-hermetic"
) -> tuple[Any, Path, Path, str, Path]:
    from app.modules.versioning.infrastructure.git_branches import GitBranchService
    from app.modules.versioning.infrastructure.git_repository import GitRepositoryService

    layout = _layout(tmp_path)
    root = tmp_path / "servers" / sid
    (root / "config").mkdir(parents=True)
    (root / "config" / "app.yml").write_text("a: 1\nb: 2\n", encoding="utf-8")
    init = GitRepositoryService(layout).initialize(sid, root, _lockfile())
    branch = GitBranchService(layout).create_branch(sid, root, "feat", "main")
    return layout, root, init.repo_path, init.main_sha, branch.worktree_path


def _refs_text(repo_git: Path) -> str:
    return _raw_git(
        repo_git, "for-each-ref", "--format=%(refname) %(objectname)"
    ).stdout.decode()


def _big_headroom() -> ExitStack:
    stack = ExitStack()
    stack.enter_context(
        patch(
            "psutil.virtual_memory",
            return_value=SimpleNamespace(available=64 * 1024 * 1024 * 1024),
        )
    )
    stack.enter_context(patch("os.cpu_count", return_value=32))
    return stack


async def _fetch(model: Any, pk: Any) -> Any:
    assert database._session_factory is not None
    async with database.session_factory() as session:
        row = await session.get(model, pk)
        if row is not None:
            session.expunge(row)
        return row


async def _count(model: Any, server_id: str) -> int:
    assert database._session_factory is not None
    async with database.session_factory() as session:
        rows = (
            await session.execute(select(model).where(model.server_id == server_id))
        ).scalars().all()
        return len(rows)


# ---------------------------------------------------------------------------
# Docker host RCON port resolution
# ---------------------------------------------------------------------------


def _rcon_server(sid: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=sid,
        deployment=None,
        properties=SimpleNamespace(port=SimpleNamespace(value=25565)),
    )


def _seeded_rcon_dir(tmp_path: Path) -> Path:
    server_dir = tmp_path / "rcon-server"
    server_dir.mkdir(parents=True, exist_ok=True)
    (server_dir / "server.properties").write_text(
        "enable-rcon=true\nrcon.port=25575\n", encoding="utf-8"
    )
    return server_dir


class TestDockerHostRconPortResolution:
    async def test_live_docker_collision_skips_preferred_port(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.server.application.runtime_ownership import (
            resolve_docker_host_rcon_port,
        )

        async def _fake_live(*_args: Any, **_kwargs: Any) -> set[int]:
            return {25575}

        monkeypatch.setattr(
            "app.modules.versioning.infrastructure.port_allocator."
            "async_get_live_docker_published_ports",
            _fake_live,
        )
        monkeypatch.setattr(
            "app.modules.server.infrastructure.providers.docker.is_loopback_port_free",
            lambda _port: True,
        )
        result = await resolve_docker_host_rcon_port(
            _rcon_server("srv-rcon-live"), SimpleNamespace(), str(_seeded_rcon_dir(tmp_path))
        )
        assert result == 25576

    async def test_db_branch_runtime_testrun_and_plugin_collisions_are_reserved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.server.application.runtime_ownership import (
            resolve_docker_host_rcon_port,
        )
        from app.modules.versioning.infrastructure.port_allocator import _ports_from_mapping

        assert _ports_from_mapping(
            {
                "game_port": 25575,
                "rcon_port": "bad",
                "query_port": 25580,
                "plugin_ports": {"voice_chat": 25581},
                "ignored": 1,
            }
        ) == {25575, 25580, 25581}
        assert _ports_from_mapping(None) == set()

        other = tmp_path / "other"
        await seed_server("srv-rcon-other", "Other", other, port=25565)
        assert database._session_factory is not None
        async with database.session_factory() as session:
            session.add_all(
                [
                    ServerCommitModel(
                        id="commit-rcon-1",
                        server_id="srv-rcon-other",
                        message="seed",
                        manifest_json={},
                    ),
                    ServerBranchModel(
                        id="branch-rcon-1",
                        server_id="srv-rcon-other",
                        name="feat",
                        port_set_json={"game_port": 25575, "rcon_port": 25600},
                        runtime_status="stopped",
                    ),
                    ServerRuntimeModel(
                        id="runtime-rcon-1",
                        server_id="srv-rcon-other",
                        commit_id="commit-rcon-1",
                        status="running",
                        port=25576,
                        branch_name="feat",
                        port_set_json={"plugin_ports": {"voice_chat": 25577}},
                    ),
                    ServerTestRunModel(
                        id="testrun-rcon-1",
                        server_id="srv-rcon-other",
                        commit_id="commit-rcon-1",
                        status="RUNNING",
                        ephemeral_port=25578,
                        branch_name="feat",
                    ),
                ]
            )
            await session.commit()

        async def _fake_live(*_args: Any, **_kwargs: Any) -> set[int]:
            return set()

        monkeypatch.setattr(
            "app.modules.versioning.infrastructure.port_allocator."
            "async_get_live_docker_published_ports",
            _fake_live,
        )
        monkeypatch.setattr(
            "app.modules.server.infrastructure.providers.docker.is_loopback_port_free",
            lambda _port: True,
        )
        result = await resolve_docker_host_rcon_port(
            _rcon_server("srv-rcon-db"), SimpleNamespace(), str(_seeded_rcon_dir(tmp_path))
        )
        assert result == 25579

    async def test_live_docker_failure_still_reads_database_reservations(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging

        from app.modules.server.application.runtime_ownership import (
            resolve_docker_host_rcon_port,
        )

        await seed_server("srv-rcon-fail-other", "Other", tmp_path / "other2", port=25565)
        assert database._session_factory is not None
        async with database.session_factory() as session:
            session.add(
                ServerBranchModel(
                    id="branch-rcon-2",
                    server_id="srv-rcon-fail-other",
                    name="feat",
                    port_set_json={"rcon_port": 25575},
                    runtime_status="stopped",
                )
            )
            await session.commit()

        async def _failing_live(*_args: Any, **_kwargs: Any) -> set[int]:
            raise RuntimeError("daemon unavailable")

        monkeypatch.setattr(
            "app.modules.versioning.infrastructure.port_allocator."
            "async_get_live_docker_published_ports",
            _failing_live,
        )
        monkeypatch.setattr(
            "app.modules.server.infrastructure.providers.docker.is_loopback_port_free",
            lambda _port: True,
        )
        with caplog.at_level(
            logging.WARNING,
            logger="app.modules.server.application.runtime_ownership",
        ):
            result = await resolve_docker_host_rcon_port(
                _rcon_server("srv-rcon-fail"),
                SimpleNamespace(),
                str(_seeded_rcon_dir(tmp_path)),
            )
        assert result == 25576
        assert "Cannot inspect published Docker ports" in caplog.text


# ---------------------------------------------------------------------------
# Vanished-server filesystem reconciliation
# ---------------------------------------------------------------------------


class TestVanishedServerReconciliation:
    async def test_two_pass_vanished_cleanup_and_retained_history(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.backup.infrastructure.models import (
            BackupJobModel,
            BackupPolicyModel,
            PendingRestoreModel,
        )
        from app.modules.exposure.infrastructure.models import (
            ServerExposureGrantModel,
            ServerExposureModel,
            ServerExposureTargetModel,
            ServerRegisteredPortModel,
        )
        from app.modules.health.infrastructure.models import HealthStatusModel
        from app.modules.monitoring.infrastructure.models import AlertRuleModel, MetricPointModel
        from app.modules.server.application.services import filesystem_reconciliation as fs_mod
        from app.modules.server.application.services.filesystem_reconciliation import (
            FilesystemReconciliationService,
        )
        from app.modules.server.infrastructure.repository import SQLServerRepository
        from app.modules.versioning.infrastructure.models import ClassCSnapshotModel
        from app.tasks.scheduler import CronJobModel

        sid = "srv-vanished-hermetic"
        data_dir = tmp_path / "servers"
        (data_dir / "placeholder").mkdir(parents=True)
        gone_root = str(data_dir / "vanished-srv")
        await seed_server(sid, "Vanished", gone_root, status="stopped")
        await seed_user("user-vanished", "vanished_user", role="owner")
        await seed_membership("membership-vanished", sid, "user-vanished", "owner")

        now = datetime.now(UTC)
        assert database._session_factory is not None
        async with database.session_factory() as session:
            session.add_all(
                [
                    ServerCommitModel(
                        id="commit-vanished-1",
                        server_id=sid,
                        message="history",
                        manifest_json={},
                    ),
                    ServerBranchModel(
                        id="branch-vanished-1",
                        server_id=sid,
                        name="feat",
                        runtime_status="stopped",
                    ),
                    ServerRuntimeModel(
                        id="runtime-vanished-1",
                        server_id=sid,
                        commit_id="commit-vanished-1",
                        status="stopped",
                        branch_name="feat",
                    ),
                    ServerTestRunModel(
                        id="testrun-vanished-1",
                        server_id=sid,
                        commit_id="commit-vanished-1",
                        status="COMPLETED",
                        branch_name="feat",
                    ),
                    ServerExposureModel(id="exposure-vanished-1", server_id=sid, method="playit"),
                    ServerExposureTargetModel(
                        id="exposure-target-1",
                        exposure_id="exposure-vanished-1",
                        local_port=25565,
                    ),
                    ServerExposureGrantModel(
                        id="exposure-grant-1", server_id=sid, user_id="user-vanished"
                    ),
                    ServerRegisteredPortModel(
                        id="registered-port-1",
                        server_id=sid,
                        service_type="java",
                        protocol="tcp",
                        port=25565,
                    ),
                    AlertRuleModel(
                        id="alert-vanished-1",
                        server_id=sid,
                        metric_name="tps",
                        condition="<",
                        threshold=10.0,
                    ),
                    MetricPointModel(server_id=sid, recorded_at=now),
                    HealthStatusModel(server_id=sid, last_updated=now),
                    CronJobModel(
                        id="cron-vanished-1",
                        name="backup-vanished-hermetic",
                        cron_expression="0 3 * * *",
                        task_name="run_backup_task",
                        params_json=json.dumps({"server_id": sid}),
                        enabled=1,
                        server_id=sid,
                        created_at=now,
                    ),
                    BackupPolicyModel(server_id=sid, schedule="0 3 * * *"),
                    PendingRestoreModel(
                        server_id=sid, backup_id="backup-vanished-1", requested_at=now
                    ),
                    BackupJobModel(
                        id="backup-vanished-1", server_id=sid, pinned=True, status="completed"
                    ),
                    ClassCSnapshotModel(
                        snapshot_id="snapshot-vanished-1",
                        server_id=sid,
                        manifest_sha256="a" * 64,
                        pinned=True,
                    ),
                ]
            )
            await session.commit()

        monkeypatch.setattr(
            fs_mod,
            "AppSettings",
            lambda: SimpleNamespace(servers_data_dir=str(data_dir)),
        )
        monkeypatch.setattr(
            "app.modules.exposure.application.commands.teardown_server_routes",
            AsyncMock(),
        )
        fake_provider = SimpleNamespace(destroy=AsyncMock())
        fake_factory = SimpleNamespace(get=lambda _kind: fake_provider)

        async with database.session_factory() as session:
            repo = SQLServerRepository(session)
            service = FilesystemReconciliationService(repo=repo, provider_factory=fake_factory)
            first = await service.reconcile()
            await session.commit()
            assert first.total_missing == 1 and first.total_deleted == 0
            second = await service.reconcile()
            await session.commit()
            assert second.total_deleted == 1

        async with database.session_factory() as session:
            assert await session.get(ServerModel, sid) is None
            for model, pk in (
                (ServerBranchModel, "branch-vanished-1"),
                (ServerRuntimeModel, "runtime-vanished-1"),
                (ServerTestRunModel, "testrun-vanished-1"),
                (ServerExposureModel, "exposure-vanished-1"),
                (ServerExposureTargetModel, "exposure-target-1"),
                (ServerExposureGrantModel, "exposure-grant-1"),
                (ServerRegisteredPortModel, "registered-port-1"),
                (AlertRuleModel, "alert-vanished-1"),
                (CronJobModel, "cron-vanished-1"),
                (BackupPolicyModel, sid),
                (PendingRestoreModel, sid),
                (HealthStatusModel, sid),
            ):
                assert await session.get(model, pk) is None, model
            assert (
                await session.execute(
                    select(MetricPointModel).where(MetricPointModel.server_id == sid)
                )
            ).scalars().all() == []
            assert (
                await session.execute(
                    select(ServerModel).where(ServerModel.id == sid)
                )
            ).scalars().all() == []
            backup = await session.get(BackupJobModel, "backup-vanished-1")
            assert backup is not None and backup.pinned is False
            snapshot = await session.get(ClassCSnapshotModel, "snapshot-vanished-1")
            assert snapshot is not None and snapshot.pinned is False
            commit = await session.get(ServerCommitModel, "commit-vanished-1")
            assert commit is not None


# ---------------------------------------------------------------------------
# Modpack upgrade bytecode warnings
# ---------------------------------------------------------------------------


def _class_bytes(major: int) -> bytes:
    return struct.pack(">IHH", 0xCAFEBABE, 0, major) + b"\x00" * 8


def _mr_jar_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "META-INF/MANIFEST.MF", "Manifest-Version: 1.0\nMulti-Release: true\n\n"
        )
        zf.writestr("com/example/Base.class", _class_bytes(65))
        zf.writestr("META-INF/versions/25/com/example/Base.class", _class_bytes(69))
    return buf.getvalue()


class _FakeModrinth:
    async def lookup_version_files_by_hashes(
        self, _hashes: list[str], *, algorithm: str = "sha512"
    ) -> dict[str, Any]:
        assert algorithm == "sha512"
        return {}

    async def lookup_version_updates_by_hashes(
        self, _hashes: list[str], **_kwargs: Any
    ) -> dict[str, Any]:
        return {}

    async def get_projects_by_ids(self, _ids: list[str]) -> dict[str, Any]:
        return {}

    async def get_versions_by_ids(self, _ids: list[str]) -> dict[str, Any]:
        return {}


class TestModpackUpgradeBytecodeWarnings:
    @POSIX_ONLY
    async def test_plan_upgrade_warns_for_kept_and_unchanged_base_classes_only(
        self, tmp_path: Path
    ) -> None:
        from app.modules.versioning.application.modpack_upgrade_service import (
            ModpackUpgradeService,
        )
        from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas

        layout = _layout(tmp_path)
        cas = ArtifactCas(layout.cas)
        jar_bytes = _mr_jar_bytes()
        sha256 = cas.put_bytes(jar_bytes)
        sha512 = hashlib.sha512(jar_bytes).hexdigest()
        sha1 = hashlib.sha1(jar_bytes).hexdigest()
        kept = LockfileFile(
            path="mods/kept.jar",
            sha256=sha256,
            sha512=sha512,
            sha1=sha1,
            size=len(jar_bytes),
            optional=False,
            env_server=EnvServer.REQUIRED,
            origin=Origin.USER,
        )
        unchanged = LockfileFile(
            path="plugins/unchanged.jar",
            sha256=sha256,
            sha512=sha512,
            sha1=sha1,
            size=len(jar_bytes),
            optional=False,
            env_server=EnvServer.REQUIRED,
            origin=Origin.PAPERMC,
        )
        current = LockfileV21(
            format=2,
            mc="1.20.4",
            loader=LoaderRef(id="paper", version="130"),
            base_overrides={},
            files=(kept, unchanged),
        )
        captured: dict[str, Any] = {}

        async def _fake_create(**kwargs: Any) -> Any:
            captured.update(kwargs)
            return SimpleNamespace(id="upgrade-hermetic", **kwargs)

        repo = MagicMock()
        repo.create = AsyncMock(side_effect=_fake_create)
        repo.list_for_server = AsyncMock(return_value=[])
        svc = ModpackUpgradeService(
            layout=layout,
            session_factory=database.session_factory,
            upgrade_repo=repo,
            cas=cas,
            modrinth_client=_FakeModrinth(),  # type: ignore[arg-type]
        )
        _row, matrix = await svc.plan_upgrade(
            "srv-hermetic-upgrade",
            target_mc="1.20.4",
            target_loader=LoaderRef(id="paper", version="496"),
            mode="simple",
            current_lockfile=current,
            keep_paths=["mods/kept.jar"],
        )
        by_path = {entry.path: entry for entry in matrix.entries}
        assert by_path["mods/kept.jar"].action_label == "kept_current"
        assert by_path["plugins/unchanged.jar"].action_label == "compatible"
        warnings = captured["matrix_json"]["bytecode_warnings"]
        assert {item["path"] for item in warnings} == {"mods/kept.jar", "plugins/unchanged.jar"}
        assert all(item["required_java"] == 21 for item in warnings)
        assert all(item["target_java"] == 17 for item in warnings)
        assert any("mods/kept.jar" in text for text in captured["matrix_json"]["warnings"])


# ---------------------------------------------------------------------------
# Repository lease serialization
# ---------------------------------------------------------------------------


class TestRepoLeaseSerialization:
    async def test_reentrant_same_task_only_and_lifecycle_order(
        self, tmp_path: Path
    ) -> None:
        from app.modules.server.application.lifecycle_lock import ServerLifecycleLeaseManager
        from app.modules.versioning.application.repo_lease import (
            RepoLeaseManager,
            RepoLeaseTimeoutError,
        )

        manager = RepoLeaseManager(
            locks_dir=tmp_path / "locks", session_factory=database.session_factory
        )
        async with manager.acquire("srv-lease-reentry", holder="outer") as outer:
            async with manager.acquire("srv-lease-reentry", holder="inner") as inner:
                assert inner is outer
            with pytest.raises(RuntimeError, match="Lock order"):
                await ServerLifecycleLeaseManager().try_acquire(
                    "srv-lease-reentry", holder="lifecycle"
                )

            async def _child() -> None:
                async with manager.acquire(
                    "srv-lease-reentry", holder="child", wait_timeout=0.3
                ):
                    return

            child_task = asyncio.create_task(_child())
            with pytest.raises(RepoLeaseTimeoutError):
                await asyncio.wait_for(asyncio.shield(child_task), timeout=5)
            async with manager.acquire("srv-lease-other", holder="other") as other:
                assert other.server_id == "srv-lease-other"

    async def test_merge_execute_reenters_lease_already_held_by_handle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.core.command_bus import CommandResult
        from app.modules.versioning.application.commands import merge_commits as merge_mod
        from app.modules.versioning.application.commands.merge_commits import (
            MergeCommitsCommand,
            MergeCommitsHandler,
        )
        from app.modules.versioning.application.repo_lease import RepoLeaseManager

        monkeypatch.setattr(
            merge_mod, "git_branch_context", lambda _server: SimpleNamespace(layout=object())
        )
        handler = MergeCommitsHandler()
        handler._execute_native_git = AsyncMock(  # type: ignore[method-assign]
            return_value=CommandResult(success=True)
        )
        server_repo = AsyncMock()
        server_repo.get.return_value = SimpleNamespace(id="srv-lease-reentry")
        command = MergeCommitsCommand(
            server_id="srv-lease-reentry",
            target_branch_name="main",
            parent_commit_ids=["a" * 40, "b" * 40],
            message="merge reentry",
            author_id="user-1",
        )
        manager = RepoLeaseManager(
            locks_dir=tmp_path / "locks2", session_factory=database.session_factory
        )
        async with manager.acquire("srv-lease-reentry", holder="outer"):
            result = await asyncio.wait_for(
                handler._execute(command, server_repo, AsyncMock(), AsyncMock(), []),
                timeout=10,
            )
        assert result.success is True
        handler._execute_native_git.assert_awaited_once()  # type: ignore[attr-defined]

    async def _assert_blocked_then_released(self, sid: str, coro_factory: Any) -> BaseException:
        from app.modules.versioning.application.repo_lease import RepoLeaseManager

        holder = RepoLeaseManager(session_factory=database.session_factory)
        async with holder.acquire(sid, holder="external"):
            task = asyncio.create_task(coro_factory())
            await asyncio.sleep(0.5)
            assert not task.done()
        with pytest.raises(Exception) as exc_info:  # noqa: B017 - gate outcome asserted below
            await asyncio.wait_for(asyncio.shield(task), timeout=15)
        assert "not found" in str(exc_info.value).lower()
        return exc_info.value

    async def test_merge_handler_serializes_on_repo_lease(self, tmp_path: Path) -> None:
        from app.core.exceptions import NotFoundError
        from app.modules.versioning.application.commands.merge_commits import (
            MergeCommitsCommand,
            MergeCommitsHandler,
        )

        sid = "srv-merge-lease"
        await seed_server(sid, "MergeLease", str(tmp_path / "merge-lease"), mode="advanced")
        command = MergeCommitsCommand(
            server_id=sid,
            target_branch_name="main",
            parent_commit_ids=["a" * 40, "b" * 40],
            message="blocked merge",
            author_id="user-1",
        )
        handler = MergeCommitsHandler()
        error = await self._assert_blocked_then_released(sid, lambda: handler.handle(command))
        assert isinstance(error, NotFoundError)

    async def test_delete_handler_serializes_and_runs_git_in_thread_outside_transaction(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.versioning.application.commands import delete_branch as delete_mod
        from app.modules.versioning.application.commands.delete_branch import (
            DeleteBranchCommand,
            DeleteBranchHandler,
        )

        sid = "srv-delete-lease"
        await seed_server(sid, "DeleteLease", str(tmp_path / "delete-lease"), mode="advanced")
        assert database._session_factory is not None
        async with database.session_factory() as session:
            session.add(
                ServerBranchModel(
                    id="branch-delete-1",
                    server_id=sid,
                    name="feat",
                    runtime_status="stopped",
                )
            )
            await session.commit()

        calls: list[dict[str, Any]] = []
        captured_sessions: list[Any] = []
        from app.modules.server.infrastructure.repository import SQLServerRepository

        original_init = SQLServerRepository.__init__

        def _recording_init(self: Any, session: Any) -> None:
            captured_sessions.append(session)
            original_init(self, session)

        monkeypatch.setattr(SQLServerRepository, "__init__", _recording_init)

        def _in_transaction() -> Any:
            if not captured_sessions:
                return "no-session"
            try:
                return captured_sessions[0].in_transaction()
            except Exception as exc:  # noqa: BLE001
                return f"error:{exc!r}"

        class _FakeGitService:
            def list_branches(self, _sid: str, _root: Any) -> list[Any]:
                calls.append(
                    {
                        "call": "list",
                        "thread": threading.get_ident(),
                        "in_transaction": _in_transaction(),
                    }
                )
                return [
                    SimpleNamespace(
                        name="feat", worktree_locked=False, worktree_lock_reason=None
                    )
                ]

            def delete_branch(self, *_args: Any, **_kwargs: Any) -> None:
                calls.append(
                    {
                        "call": "delete",
                        "thread": threading.get_ident(),
                        "in_transaction": _in_transaction(),
                    }
                )

        monkeypatch.setattr(
            delete_mod,
            "git_branch_context",
            lambda _server: SimpleNamespace(
                service=_FakeGitService(), server_root=tmp_path / "delete-lease", layout=None
            ),
        )
        result = await DeleteBranchHandler().handle(DeleteBranchCommand(server_id=sid, name="feat"))
        assert result.success is True
        main_thread = threading.get_ident()
        by_call = {item["call"]: item for item in calls}
        assert set(by_call) == {"list", "delete"}
        for item in by_call.values():
            assert item["thread"] != main_thread
            assert item["in_transaction"] is False
        assert await _fetch(ServerBranchModel, "branch-delete-1") is None

    async def test_delete_handler_serializes_on_repo_lease(self, tmp_path: Path) -> None:
        from app.core.exceptions import NotFoundError
        from app.modules.versioning.application.commands.delete_branch import (
            DeleteBranchCommand,
            DeleteBranchHandler,
        )

        sid = "srv-delete-blocked"
        await seed_server(sid, "DeleteBlocked", str(tmp_path / "delete-blocked"), mode="advanced")
        handler = DeleteBranchHandler()
        error = await self._assert_blocked_then_released(
            sid, lambda: handler.handle(DeleteBranchCommand(server_id=sid, name="feat"))
        )
        assert isinstance(error, NotFoundError)

    async def test_settings_restart_merge_serializes_on_repo_lease(
        self, tmp_path: Path
    ) -> None:
        from app.modules.server.application.branch_settings import (
            auto_merge_pending_settings_on_restart,
        )
        from app.modules.versioning.application.repo_lease import RepoLeaseManager

        sid = "srv-settings-lease"
        await seed_server(sid, "SettingsLease", str(tmp_path / "settings-lease"), mode="simple")
        layout = _layout(tmp_path, "settings-host")
        holder = RepoLeaseManager(
            locks_dir=layout.locks, session_factory=database.session_factory
        )
        async with holder.acquire(sid, holder="external"):
            task = asyncio.create_task(
                auto_merge_pending_settings_on_restart(sid, layout=layout)
            )
            await asyncio.sleep(0.5)
            assert not task.done()
        assert await asyncio.wait_for(task, timeout=15) == []


# ---------------------------------------------------------------------------
# Git merge tree modes and projection rollback
# ---------------------------------------------------------------------------


@POSIX_ONLY
class TestGitMergeTreeModes:
    @pytest.mark.parametrize(
        ("mode", "path"),
        [("120000", "config/link"), ("160000", "submod")],
    )
    def test_merge_rejects_unsupported_tree_modes_before_ref_moves(
        self, tmp_path: Path, mode: str, path: str
    ) -> None:
        from app.core.exceptions import ConflictError
        from app.modules.versioning.infrastructure.git_branches import GitBranchService
        from app.modules.versioning.infrastructure.git_merge import GitMergeService

        sid = "srv-git-hermetic"
        layout, root, repo_git, base_sha, _feat_wt = _build_git_repo(tmp_path, sid)
        main_info = GitBranchService(layout).get_branch(sid, root, "main")
        assert main_info is not None and main_info.worktree_path is not None
        main_wt = main_info.worktree_path
        oid = _blob_oid(repo_git, b"/etc/passwd") if mode == "120000" else base_sha
        bad_sha = _plumbing_commit(
            repo_git,
            base_sha,
            "bad tree",
            changes={path: (mode, oid)},
            index_path=tmp_path / "index-merge",
        )
        refs_before = _refs_text(repo_git)
        status_before = _wt_git(main_wt, "status", "--porcelain").stdout
        service = GitMergeService(layout)
        with pytest.raises(ConflictError, match=f"Unsupported Git tree mode {mode}"):
            service.merge(sid, root, "main", [base_sha, bad_sha], "merge bad")
        assert _refs_text(repo_git) == refs_before
        assert not (main_wt / path).exists()
        assert not (main_wt / path).is_symlink()
        assert _wt_git(main_wt, "status", "--porcelain").stdout == status_before

    @pytest.mark.parametrize(
        ("mode", "path"),
        [("120000", "config/link"), ("160000", "submod")],
    )
    def test_forward_restore_rejects_unsupported_tree_modes_before_reset(
        self, tmp_path: Path, mode: str, path: str
    ) -> None:
        from app.core.exceptions import ConflictError
        from app.modules.versioning.infrastructure.git_branches import GitBranchService
        from app.modules.versioning.infrastructure.git_merge import GitMergeService

        sid = "srv-git-hermetic"
        layout, root, repo_git, base_sha, _feat_wt = _build_git_repo(tmp_path, sid)
        main_info = GitBranchService(layout).get_branch(sid, root, "main")
        assert main_info is not None and main_info.worktree_path is not None
        main_wt = main_info.worktree_path
        oid = _blob_oid(repo_git, b"/etc/passwd") if mode == "120000" else base_sha
        bad_sha = _plumbing_commit(
            repo_git,
            base_sha,
            "bad ancestor",
            changes={path: (mode, oid)},
            index_path=tmp_path / "index-restore-bad",
            worktree=main_wt,
        )
        ok_oid = _blob_oid(repo_git, b"ok\n")
        clean_sha = _plumbing_commit(
            repo_git,
            bad_sha,
            "clean",
            changes={"config/restored.txt": ("100644", ok_oid)},
            remove=[path],
            index_path=tmp_path / "index-restore-clean",
            worktree=main_wt,
        )
        _raw_git(repo_git, "update-ref", "refs/heads/main", clean_sha, base_sha)
        _wt_git(main_wt, "reset", "--hard", clean_sha)
        refs_before = _refs_text(repo_git)
        status_before = _wt_git(main_wt, "status", "--porcelain").stdout
        service = GitMergeService(layout)
        with pytest.raises(ConflictError, match=f"Unsupported Git tree mode {mode}"):
            service.create_forward_restore_commit(sid, root, bad_sha, "restore bad")
        assert _refs_text(repo_git) == refs_before
        main_ref = _raw_git(repo_git, "rev-parse", "refs/heads/main").stdout.decode().strip()
        assert main_ref == clean_sha
        assert not (main_wt / path).exists()
        assert not (main_wt / path).is_symlink()
        assert _wt_git(main_wt, "status", "--porcelain").stdout == status_before

    def test_run_git_hardening_overrides_are_effective(self, tmp_path: Path) -> None:
        from app.modules.versioning.infrastructure.git_merge import GitMergeService

        sid = "srv-git-hermetic"
        layout, _root, repo_git, _base, _feat_wt = _build_git_repo(tmp_path, sid)
        service = GitMergeService(layout)
        proc = service._run_git(
            ["git", "config", "--get", "core.fsmonitor"],
            cwd=repo_git,
            env=dict(os.environ),
        )
        assert proc.returncode == 0
        assert proc.stdout.decode().strip() == "false"

    async def test_merge_projection_failure_restores_ref_and_clean_worktree(
        self, tmp_path: Path
    ) -> None:
        from app.core.exceptions import ConflictError
        from app.modules.versioning.application.commands.merge_commits import (
            MergeCommitsCommand,
            MergeCommitsHandler,
        )
        from app.modules.versioning.domain.entities import BranchProtectionPolicy, ServerBranch
        from app.modules.versioning.domain.value_objects import BranchStatus
        from app.modules.versioning.infrastructure.git_branches import GitBranchService

        sid = "srv-git-hermetic"
        layout, root, repo_git, main_sha, feat_wt = _build_git_repo(tmp_path, sid)
        (feat_wt / "config" / "app.yml").write_text("a: 1\nb: 2\nc: 3\n", encoding="utf-8")
        _wt_git(feat_wt, "add", "--", "config/app.yml")
        _wt_git(feat_wt, "commit", "-m", "feat change")
        feat_sha = _wt_git(feat_wt, "rev-parse", "HEAD").stdout.strip()

        branch = ServerBranch(
            id="branch-main-projection",
            server_id=sid,
            name="main",
            head_commit_id=main_sha,
            status=BranchStatus.ACTIVE,
            is_protected=True,
            protection_policy=BranchProtectionPolicy(
                allow_direct_commit=False, allow_force_bypass=True
            ),
        )
        versioning_repo = AsyncMock()
        versioning_repo.get_branch_by_name.return_value = branch
        versioning_repo.get_commit.return_value = None
        versioning_repo.advance_branch_head_optimistic.return_value = False
        server = SimpleNamespace(server_type="paper", minecraft_version="1.20.4")
        context = SimpleNamespace(
            layout=layout,
            server_root=root,
            service=GitBranchService(layout),
        )
        command = MergeCommitsCommand(
            server_id=sid,
            target_branch_name="main",
            parent_commit_ids=[main_sha, feat_sha],
            message="merge feat",
            author_id="user-1",
            force=True,
            force_reason="hotfix",
            caller_permissions=["admin:full"],
            source_branch_name="feat",
        )
        with pytest.raises(ConflictError, match="Concurrent merge detected"):
            await MergeCommitsHandler()._execute_native_git(
                command, server, context, versioning_repo, AsyncMock(), []
            )
        main_ref = _raw_git(repo_git, "rev-parse", "refs/heads/main").stdout.decode().strip()
        assert main_ref == main_sha
        main_info = GitBranchService(layout).get_branch(sid, root, "main")
        assert main_info is not None and main_info.worktree_path is not None
        assert _wt_git(main_info.worktree_path, "status", "--porcelain").stdout == ""
        assert (
            main_info.worktree_path / "config" / "app.yml"
        ).read_text(encoding="utf-8") == "a: 1\nb: 2\n"


# ---------------------------------------------------------------------------
# Branch admission and stopped-runtime resume
# ---------------------------------------------------------------------------


async def _seed_admission_server(sid: str, root: Path, *, cap: int = 1) -> None:
    await seed_server(sid, sid, root, mode="advanced", status="stopped")
    assert database._session_factory is not None
    async with database.session_factory() as session:
        row = await session.get(ServerModel, sid)
        assert row is not None
        row.memory_max_mb = 4096
        row.memory_min_mb = 1024
        row.cpu_cores = 2
        row.max_concurrent_branch_runs = cap
        await session.commit()


async def _seed_runtime_row(
    sid: str,
    *,
    runtime_id: str,
    branch_name: str,
    status: str,
    port_set: HostPortSet,
    commit_id: str = "commit-admission-1",
    container_id: str | None = None,
) -> None:
    assert database._session_factory is not None
    async with database.session_factory() as session:
        if await session.get(ServerCommitModel, commit_id) is None:
            session.add(
                ServerCommitModel(
                    id=commit_id,
                    server_id=sid,
                    message="seed",
                    manifest_json={},
                )
            )
            await session.flush()
        branch = await session.get(ServerBranchModel, f"branch-{branch_name}")
        if branch is None:
            session.add(
                ServerBranchModel(
                    id=f"branch-{branch_name}",
                    server_id=sid,
                    name=branch_name,
                    runtime_status="starting" if status in ("running", "starting") else "stopped",
                    active_runtime_id=runtime_id if status in ("running", "starting") else None,
                    port_set_json=port_set.to_dict(),
                )
            )
        session.add(
            ServerRuntimeModel(
                id=runtime_id,
                server_id=sid,
                commit_id=commit_id,
                status=status,
                branch_name=branch_name,
                port=port_set.game_port,
                port_set_json=port_set.to_dict(),
                container_id=container_id,
                stopped_at=datetime.now(UTC) if status == "stopped" else None,
            )
        )
        await session.commit()


@POSIX_ONLY
class TestResumeAdmission:
    async def test_resume_updates_stopped_row_to_starting(self, tmp_path: Path) -> None:
        from app.modules.versioning.application.scheduling.admission import (
            RuntimeAdmissionScheduler,
        )
        from app.modules.versioning.infrastructure.models import ServerAdmissionLeaseModel

        sid = "srv-resume-ok"
        await _seed_admission_server(sid, tmp_path / sid, cap=1)
        port_set = HostPortSet(game_port=25610, rcon_port=25611)
        await _seed_runtime_row(
            sid,
            runtime_id="runtime-resume-ok",
            branch_name="feat",
            status="stopped",
            port_set=port_set,
        )
        scheduler = RuntimeAdmissionScheduler(engine=database._engine)
        with _big_headroom():
            decision = await scheduler.admit_branch_runtime(
                server_id=sid,
                branch_name="feat",
                commit_sha="commit-admission-1",
                server_type="paper",
                runtime_id="runtime-resume-ok",
                port_set=port_set,
                check_os_ports=False,
                resume=True,
            )
        assert decision.runtime_id == "runtime-resume-ok"
        runtime = await _fetch(ServerRuntimeModel, "runtime-resume-ok")
        assert runtime is not None and runtime.status == "starting" and runtime.stopped_at is None
        assert runtime.started_at is not None
        branch = await _fetch(ServerBranchModel, "branch-feat")
        assert branch is not None
        assert branch.runtime_status == "starting"
        assert branch.active_runtime_id == "runtime-resume-ok"
        lease = await _fetch(ServerAdmissionLeaseModel, 1)
        assert lease is not None and lease.holder == f"branch-admit:{sid}:feat"
        assert await _count(ServerRuntimeModel, sid) == 1

    async def test_resume_at_cap_leaves_stopped_row_unchanged(self, tmp_path: Path) -> None:
        from app.core.exceptions import BranchConcurrencyLimitError
        from app.modules.versioning.application.scheduling.admission import (
            RuntimeAdmissionScheduler,
        )

        sid = "srv-resume-cap"
        await _seed_admission_server(sid, tmp_path / sid, cap=1)
        await _seed_runtime_row(
            sid,
            runtime_id="runtime-running",
            branch_name="other",
            status="running",
            port_set=HostPortSet(game_port=25620, rcon_port=25621),
        )
        await _seed_runtime_row(
            sid,
            runtime_id="runtime-stopped",
            branch_name="feat",
            status="stopped",
            port_set=HostPortSet(game_port=25610, rcon_port=25611),
        )
        before = await _fetch(ServerRuntimeModel, "runtime-stopped")
        assert before is not None
        scheduler = RuntimeAdmissionScheduler(engine=database._engine)
        with _big_headroom(), pytest.raises(BranchConcurrencyLimitError, match="other"):
            await scheduler.admit_branch_runtime(
                server_id=sid,
                branch_name="feat",
                commit_sha="commit-admission-1",
                server_type="paper",
                runtime_id="runtime-stopped",
                port_set=HostPortSet(game_port=25610, rcon_port=25611),
                check_os_ports=False,
                resume=True,
            )
        after = await _fetch(ServerRuntimeModel, "runtime-stopped")
        assert after is not None and after.status == "stopped"
        assert after.stopped_at == before.stopped_at
        branch = await _fetch(ServerBranchModel, "branch-feat")
        assert branch is not None and branch.runtime_status == "stopped"
        assert branch.active_runtime_id is None
        assert await _count(ServerRuntimeModel, sid) == 2

    async def test_concurrent_resume_of_same_runtime_only_one_wins(self, tmp_path: Path) -> None:
        from app.core.exceptions import BranchRuntimeActiveError
        from app.modules.versioning.application.scheduling.admission import (
            RuntimeAdmissionScheduler,
        )

        sid = "srv-resume-concurrent"
        await _seed_admission_server(sid, tmp_path / sid, cap=3)
        port_set = HostPortSet(game_port=25610, rcon_port=25611)
        await _seed_runtime_row(
            sid, runtime_id="runtime-race", branch_name="feat", status="stopped", port_set=port_set
        )
        scheduler = RuntimeAdmissionScheduler(engine=database._engine)

        async def _attempt() -> Any:
            try:
                return await scheduler.admit_branch_runtime(
                    server_id=sid,
                    branch_name="feat",
                    commit_sha="commit-admission-1",
                    server_type="paper",
                    runtime_id="runtime-race",
                    port_set=port_set,
                    check_os_ports=False,
                    resume=True,
                    max_concurrent_branch_runs=3,
                )
            except Exception as exc:  # noqa: BLE001
                return exc

        with _big_headroom():
            results = await asyncio.gather(_attempt(), _attempt())
        successes = [item for item in results if not isinstance(item, Exception)]
        failures = [item for item in results if isinstance(item, Exception)]
        assert len(successes) == 1
        assert len(failures) == 1 and isinstance(failures[0], BranchRuntimeActiveError)
        assert await _count(ServerRuntimeModel, sid) == 1
        runtime = await _fetch(ServerRuntimeModel, "runtime-race")
        assert runtime is not None and runtime.status == "starting"

    async def _resume_service(self, tmp_path: Path, sid: str, docker_runner: Any) -> Any:
        from app.modules.versioning.infrastructure.branch_runtime_service import (
            BranchRuntimeService,
        )

        layout = _layout(tmp_path, f"{sid}-host")
        branch_service = MagicMock()
        branch_service.has_uncommitted_changes.return_value = False
        svc = BranchRuntimeService(
            layout,
            session_factory=database.session_factory,
            engine=database._engine,
            branch_service=branch_service,
            docker_runner=docker_runner,
        )
        svc._reconcile_stale_active_runtimes = AsyncMock(return_value=0)  # type: ignore[method-assign]
        return svc

    async def test_resume_stopped_runtime_at_cap_raises_before_start(self, tmp_path: Path) -> None:
        from app.core.exceptions import BranchConcurrencyLimitError
        from app.modules.versioning.infrastructure.branch_runtime_service import (
            BranchStartRequest,
        )

        sid = "srv-resume-service-cap"
        await _seed_admission_server(sid, tmp_path / sid, cap=1)
        await _seed_runtime_row(
            sid,
            runtime_id="runtime-running-svc",
            branch_name="other",
            status="running",
            port_set=HostPortSet(game_port=25620, rcon_port=25621),
        )
        await _seed_runtime_row(
            sid,
            runtime_id="runtime-stopped-svc",
            branch_name="feat",
            status="stopped",
            port_set=HostPortSet(game_port=25610, rcon_port=25611),
        )
        docker_calls: list[Any] = []

        async def _docker(args: list[str]) -> tuple[int, str]:
            docker_calls.append(list(args))
            return (0, "")

        svc = await self._resume_service(tmp_path, sid, _docker)
        runtime = await _fetch(ServerRuntimeModel, "runtime-stopped-svc")
        assert runtime is not None
        export_root = tmp_path / "export-cap"
        export_root.mkdir()
        request = BranchStartRequest(
            server_id=sid,
            server_root=tmp_path / sid,
            branch_name="feat",
            server_type="paper",
            minecraft_version="1.20.4",
            port_set=HostPortSet(game_port=25610, rcon_port=25611),
            check_os_ports=False,
            max_concurrent_branch_runs=1,
        )
        lockfile = SimpleNamespace(loader=SimpleNamespace(id="paper"), mc="1.20.4", files=())
        with _big_headroom(), pytest.raises(BranchConcurrencyLimitError, match="other"):
            await svc._resume_stopped_runtime(
                request=request,
                runtime=runtime,
                commit_sha="commit-admission-1",
                export_root=export_root,
                lockfile=lockfile,
                secrets={},
            )
        assert docker_calls == []
        svc.branch_service.lock_worktree.assert_not_called()
        after = await _fetch(ServerRuntimeModel, "runtime-stopped-svc")
        assert after is not None and after.status == "stopped"

    async def test_resume_stopped_runtime_starts_existing_container(self, tmp_path: Path) -> None:
        from app.modules.versioning.infrastructure.branch_runtime_service import (
            BranchStartRequest,
        )

        sid = "srv-resume-service-ok"
        await _seed_admission_server(sid, tmp_path / sid, cap=1)
        port_set = HostPortSet(game_port=25610, rcon_port=25611)
        await _seed_runtime_row(
            sid,
            runtime_id="runtime-stopped-ok",
            branch_name="feat",
            status="stopped",
            port_set=port_set,
            container_id="cid-old",
        )
        docker_calls: list[list[str]] = []

        async def _docker(args: list[str]) -> tuple[int, str]:
            docker_calls.append(list(args))
            if args and args[0] == "inspect":
                return (1, "no such container")
            if args and args[0] == "start":
                return (0, "")
            return (0, "cid-old")

        svc = await self._resume_service(tmp_path, sid, _docker)
        refresh = MagicMock()
        svc.clean_export_service.refresh_branch = refresh
        runtime = await _fetch(ServerRuntimeModel, "runtime-stopped-ok")
        assert runtime is not None
        old_started_at = datetime(2020, 1, 1, tzinfo=UTC)
        runtime.started_at = old_started_at
        assert database._session_factory is not None
        async with database.session_factory() as session:
            row = await session.get(ServerRuntimeModel, "runtime-stopped-ok")
            assert row is not None
            row.started_at = old_started_at
            await session.commit()
        export_root = tmp_path / "export-ok"
        export_root.mkdir()
        request = BranchStartRequest(
            server_id=sid,
            server_root=tmp_path / sid,
            branch_name="feat",
            server_type="paper",
            minecraft_version="1.20.4",
            port_set=port_set,
            check_os_ports=False,
            max_concurrent_branch_runs=1,
        )
        lockfile = SimpleNamespace(loader=SimpleNamespace(id="paper"), mc="1.20.4", files=())
        with _big_headroom():
            result = await svc._resume_stopped_runtime(
                request=request,
                runtime=runtime,
                commit_sha="commit-admission-1",
                export_root=export_root,
                lockfile=lockfile,
                secrets={},
            )
        assert result.runtime_id == "runtime-stopped-ok"
        refresh.assert_called_once()
        refresh_request, previous_commit = refresh.call_args.args
        assert refresh_request.commit_sha == previous_commit == "commit-admission-1"
        assert refresh_request.destination == export_root
        assert any(call and call[0] == "start" for call in docker_calls)
        svc.branch_service.lock_worktree.assert_called_once()
        after = await _fetch(ServerRuntimeModel, "runtime-stopped-ok")
        assert after is not None and after.status == "starting" and after.stopped_at is None
        assert after.started_at is not None
        assert after.started_at.replace(tzinfo=UTC) > old_started_at
        branch = await _fetch(ServerBranchModel, "branch-feat")
        assert branch is not None and branch.runtime_status == "starting"

    async def test_resume_with_new_commit_refreshes_configs_and_preserves_world(
        self, tmp_path: Path
    ) -> None:
        from app.modules.versioning.infrastructure.branch_runtime_service import (
            BranchStartRequest,
        )

        sid = "srv-resume-commit-change"
        await _seed_admission_server(sid, tmp_path / sid, cap=1)
        port_set = HostPortSet(game_port=25610, rcon_port=25611)
        await _seed_runtime_row(
            sid,
            runtime_id="runtime-stopped-commit",
            branch_name="feat",
            status="stopped",
            port_set=port_set,
            container_id="cid-old",
        )
        docker_calls: list[list[str]] = []

        async def _docker(args: list[str]) -> tuple[int, str]:
            docker_calls.append(list(args))
            if args and args[0] == "inspect":
                return (1, "no such container")
            if args and args[0] == "start":
                return (0, "")
            return (0, "cid-old")

        svc = await self._resume_service(tmp_path, sid, _docker)
        refresh = MagicMock()
        svc.clean_export_service = MagicMock(refresh_branch=refresh)
        runtime = await _fetch(ServerRuntimeModel, "runtime-stopped-commit")
        assert runtime is not None
        old_started_at = datetime(2020, 1, 1, tzinfo=UTC)
        runtime.started_at = old_started_at
        assert database._session_factory is not None
        async with database.session_factory() as session:
            row = await session.get(ServerRuntimeModel, "runtime-stopped-commit")
            assert row is not None
            row.started_at = old_started_at
            await session.commit()
        export_root = tmp_path / "export-commit-change"
        export_root.mkdir()
        world_marker = export_root / "world" / "level.dat"
        world_marker.parent.mkdir()
        world_marker.write_bytes(b"world-bytes")
        request = BranchStartRequest(
            server_id=sid,
            server_root=tmp_path / sid,
            branch_name="feat",
            server_type="paper",
            minecraft_version="1.20.4",
            port_set=port_set,
            check_os_ports=False,
            max_concurrent_branch_runs=1,
        )
        lockfile = SimpleNamespace(loader=SimpleNamespace(id="paper"), mc="1.20.4", files=())
        with _big_headroom():
            result = await svc._resume_stopped_runtime(
                request=request,
                runtime=runtime,
                commit_sha="commit-new-2",
                export_root=export_root,
                lockfile=lockfile,
                secrets={},
            )

        assert result.runtime_id == "runtime-stopped-commit"
        refresh.assert_called_once()
        refresh_request, previous_commit = refresh.call_args.args
        assert refresh_request.commit_sha == "commit-new-2"
        assert refresh_request.destination == export_root
        assert previous_commit == "commit-admission-1"
        assert world_marker.read_bytes() == b"world-bytes"
        assert any(call and call[0] == "start" for call in docker_calls)
        after = await _fetch(ServerRuntimeModel, "runtime-stopped-commit")
        assert after is not None and after.status == "starting"
        assert after.commit_id == "commit-new-2"
        assert after.started_at is not None
        assert after.started_at.replace(tzinfo=UTC) > old_started_at

    async def test_resume_crashed_runtime_preserves_world_and_updates_started_at(
        self, tmp_path: Path
    ) -> None:
        from app.modules.versioning.infrastructure.branch_runtime_service import (
            BranchStartRequest,
        )

        sid = "srv-resume-crashed-ok"
        await _seed_admission_server(sid, tmp_path / sid, cap=1)
        port_set = HostPortSet(game_port=25620, rcon_port=25621)
        export_root = tmp_path / "export-crashed"
        export_root.mkdir()
        world_marker = export_root / "world" / "level.dat"
        world_marker.parent.mkdir()
        world_marker.write_bytes(b"crashed-world-bytes")
        await _seed_runtime_row(
            sid,
            runtime_id="runtime-crashed-ok",
            branch_name="feat",
            status="crashed",
            port_set=port_set,
            container_id="cid-crashed",
        )
        old_started_at = datetime(2020, 1, 1, tzinfo=UTC)
        assert database._session_factory is not None
        async with database.session_factory() as session:
            row = await session.get(ServerRuntimeModel, "runtime-crashed-ok")
            assert row is not None
            row.started_at = old_started_at
            row.export_path = str(export_root)
            await session.commit()

        docker_calls: list[list[str]] = []

        async def _docker(args: list[str]) -> tuple[int, str]:
            docker_calls.append(list(args))
            if args and args[0] == "inspect":
                return (1, "no such container")
            if args and args[0] == "start":
                return (0, "")
            return (0, "cid-crashed")

        svc = await self._resume_service(tmp_path, sid, _docker)
        refresh = MagicMock()
        svc.clean_export_service = MagicMock(
            refresh_branch=refresh, assert_no_unresolved_secrets=MagicMock()
        )
        svc.branch_service.get_branch.return_value = SimpleNamespace(
            name="feat", sha="commit-crashed-fix", worktree_path=tmp_path / sid
        )
        request = BranchStartRequest(
            server_id=sid,
            server_root=tmp_path / sid,
            branch_name="feat",
            server_type="paper",
            minecraft_version="1.20.4",
            port_set=port_set,
            check_os_ports=False,
            max_concurrent_branch_runs=1,
            allow_public_test_join=True,
            lockfile=SimpleNamespace(loader=SimpleNamespace(id="paper"), mc="1.20.4", files=()),
            secrets={},
        )
        with _big_headroom():
            result = await svc.start_branch_runtime(request)

        assert result.runtime_id == "runtime-crashed-ok"
        assert result.allow_public_test_join is True
        refresh.assert_called_once()
        assert world_marker.read_bytes() == b"crashed-world-bytes"
        assert any(call and call[0] == "start" for call in docker_calls)
        after = await _fetch(ServerRuntimeModel, "runtime-crashed-ok")
        assert after is not None and after.status == "starting" and after.stopped_at is None
        assert after.commit_id == "commit-crashed-fix"
        assert after.started_at is not None
        assert after.started_at.replace(tzinfo=UTC) > old_started_at


# ---------------------------------------------------------------------------
# SQLite foreign keys, write transactions, and orphan pruning
# ---------------------------------------------------------------------------


class TestSqliteForeignKeysAndTransactions:
    async def test_pragma_foreign_keys_on_sync_and_async_pooled_connections(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "pragma.db"
        sync_engine = create_engine(
            f"sqlite:///{db_path.as_posix()}", pool_size=3, max_overflow=0
        )
        try:
            with sync_engine.connect() as first, sync_engine.connect() as second:
                assert first.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
                assert second.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
        finally:
            sync_engine.dispose()

        async_engine = create_async_engine(
            f"sqlite+aiosqlite:///{db_path.as_posix()}", pool_size=3, max_overflow=0
        )
        try:
            async with async_engine.connect() as first, async_engine.connect() as second:
                assert (await first.exec_driver_sql("PRAGMA foreign_keys")).scalar() == 1
                assert (await second.exec_driver_sql("PRAGMA foreign_keys")).scalar() == 1
        finally:
            await async_engine.dispose()

    async def test_foreign_key_enforcement_and_database_cascade(self, tmp_path: Path) -> None:
        from app.modules.auth.infrastructure.models import UserModel
        from app.modules.server.infrastructure.models import ServerMembershipModel

        sid = "srv-fk-cascade"
        await seed_server(sid, "FkCascade", tmp_path / sid)
        await seed_user("user-fk-cascade", "fk_cascade_user", role="owner")
        await seed_membership("membership-fk-1", sid, "user-fk-cascade", "owner")
        assert database._session_factory is not None
        async with database.session_factory() as session:
            session.add(
                ServerMembershipModel(
                    id="membership-fk-bad",
                    server_id="missing-server",
                    user_id="user-fk-cascade",
                    role="owner",
                )
            )
            with pytest.raises(IntegrityError):
                await session.flush()
            await session.rollback()
        async with database._engine.connect() as conn:
            await conn.exec_driver_sql("DELETE FROM servers WHERE id = :sid", {"sid": sid})
            await conn.commit()
            remaining = (
                await conn.exec_driver_sql(
                    "SELECT COUNT(*) FROM server_memberships WHERE server_id = :sid",
                    {"sid": sid},
                )
            ).scalar()
            assert remaining == 0
        assert await _fetch(UserModel, "user-fk-cascade") is not None

    async def test_write_transaction_commit_rollback_and_nested_begin_error(
        self, tmp_path: Path
    ) -> None:
        sid = "srv-write-tx"
        await seed_server(sid, "WriteTx", tmp_path / sid)
        engine = database._engine
        assert engine is not None
        async with write_transaction(engine) as conn:
            await conn.exec_driver_sql(
                "UPDATE servers SET motd = :motd WHERE id = :sid",
                {"motd": "committed", "sid": sid},
            )
        row = await _fetch(ServerModel, sid)
        assert row is not None and row.motd == "committed"

        with pytest.raises(RuntimeError, match="rollback-marker"):
            async with write_transaction(engine) as conn:
                await conn.exec_driver_sql(
                    "UPDATE servers SET motd = :motd WHERE id = :sid",
                    {"motd": "discarded", "sid": sid},
                )
                raise RuntimeError("rollback-marker")
        row = await _fetch(ServerModel, sid)
        assert row is not None and row.motd == "committed"

        with pytest.raises(OperationalError, match="cannot start a transaction"):
            async with write_transaction(engine) as conn:
                await conn.exec_driver_sql("BEGIN IMMEDIATE")

    async def test_concurrent_write_transaction_contenders_on_disk_file(self) -> None:
        from app.modules.server.application.lifecycle_lock import ServerLifecycleLeaseManager

        sid = "srv-lease-contended"
        engine = database._engine
        assert engine is not None

        async def _writer(server_id: str) -> None:
            async with write_transaction(engine) as conn:
                await conn.exec_driver_sql(
                    "INSERT OR IGNORE INTO server_lifecycle_leases "
                    "(server_id, updated_at) VALUES (:sid, :now)",
                    {"sid": server_id, "now": datetime.now(UTC).isoformat()},
                )
                await asyncio.sleep(0.15)

        started = asyncio.get_running_loop().time()
        await asyncio.gather(_writer(sid), _writer("srv-lease-contended-2"))
        assert asyncio.get_running_loop().time() - started >= 0.15

        manager = ServerLifecycleLeaseManager()
        first = await manager.try_acquire(sid, holder="first", ttl_seconds=30)
        assert first is not None
        try:
            second = await manager.try_acquire(sid, holder="second", ttl_seconds=30)
            assert second is None
        finally:
            assert await manager.release(first) is True
        third = await manager.try_acquire(sid, holder="third", ttl_seconds=30)
        assert third is not None
        assert await manager.release(third) is True

    async def test_admission_lock_serializes_budget_decisions(self) -> None:
        lock = ResourceBudgetService.admission_lock()
        order: list[str] = []

        async def _hold() -> None:
            async with lock:
                order.append("first-acquired")
                await asyncio.sleep(0.2)
                order.append("first-releasing")

        async def _wait() -> None:
            async with lock:
                order.append("second-acquired")

        await asyncio.gather(_hold(), _wait())
        assert order == ["first-acquired", "first-releasing", "second-acquired"]

    async def test_prune_sqlite_orphans_repairs_legacy_file_idempotently(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "legacy.db"
        raw = sqlite3.connect(db_path)
        try:
            raw.executescript(
                """
                CREATE TABLE parents (id TEXT PRIMARY KEY);
                CREATE TABLE cascade_children (
                    id TEXT PRIMARY KEY,
                    parent_id TEXT REFERENCES parents(id) ON DELETE CASCADE
                );
                CREATE TABLE setnull_children (
                    id TEXT PRIMARY KEY,
                    parent_id TEXT REFERENCES parents(id) ON DELETE SET NULL
                );
                INSERT INTO parents VALUES ('p1');
                INSERT INTO cascade_children VALUES ('ok', 'p1');
                INSERT INTO cascade_children VALUES ('orphan', 'missing');
                INSERT INTO setnull_children VALUES ('ok2', 'p1');
                INSERT INTO setnull_children VALUES ('orphan2', 'missing');
                """
            )
            raw.commit()
            assert raw.execute("PRAGMA foreign_key_check").fetchall()
        finally:
            raw.close()

        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
        try:
            await prune_sqlite_orphans(engine)
            await prune_sqlite_orphans(engine)
            async with engine.connect() as conn:
                assert (await conn.exec_driver_sql("PRAGMA foreign_key_check")).all() == []
                cascade_ids = {
                    row[0]
                    for row in (
                        await conn.exec_driver_sql("SELECT id FROM cascade_children")
                    ).all()
                }
                assert cascade_ids == {"ok"}
                setnull_rows = {
                    row[0]: row[1]
                    for row in (
                        await conn.exec_driver_sql("SELECT id, parent_id FROM setnull_children")
                    ).all()
                }
                assert setnull_rows == {"ok2": "p1", "orphan2": None}
        finally:
            await engine.dispose()


class TestSecurityGateLockAndRollbackRegressions:
    async def test_reconcile_mixed_mark_missing_and_delete_no_sqlite_self_deadlock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.server.application.services import filesystem_reconciliation as fs_mod
        from app.modules.server.application.services.filesystem_reconciliation import (
            FilesystemReconciliationService,
        )
        from app.modules.server.infrastructure.repository import SQLServerRepository

        data_dir = tmp_path / "servers"
        (data_dir / "placeholder").mkdir(parents=True)
        await seed_server("srv-mix-1", "FirstMissing", str(data_dir / "gone-1"), status="stopped")
        await seed_server("srv-mix-2", "SecondDelete", str(data_dir / "gone-2"), status="missing")
        assert database._session_factory is not None
        async with database.session_factory() as seed_session:
            row2 = await seed_session.get(ServerModel, "srv-mix-2")
            assert row2 is not None
            row2.missing_since = datetime.now(UTC)
            await seed_session.commit()

        monkeypatch.setattr(
            fs_mod,
            "AppSettings",
            lambda: SimpleNamespace(servers_data_dir=str(data_dir)),
        )
        monkeypatch.setattr(
            "app.modules.exposure.application.commands.teardown_server_routes",
            AsyncMock(),
        )
        fake_provider = SimpleNamespace(destroy=AsyncMock())
        fake_factory = SimpleNamespace(get=lambda _kind: fake_provider)

        assert database._session_factory is not None
        async with database.session_factory() as session:
            service = FilesystemReconciliationService(
                repo=SQLServerRepository(session), provider_factory=fake_factory
            )
            res = await asyncio.wait_for(service.reconcile(), timeout=10)
            await session.commit()

        assert res.errors == []
        assert res.total_missing == 1
        assert res.total_deleted == 1
        first = await _fetch(ServerModel, "srv-mix-1")
        assert first is not None and first.missing_since is not None
        assert await _fetch(ServerModel, "srv-mix-2") is None

    async def test_child_task_spawned_under_repo_lease_can_acquire_lifecycle_lease(
        self, tmp_path: Path
    ) -> None:
        from app.modules.server.application.lifecycle_lock import ServerLifecycleLeaseManager
        from app.modules.versioning.application.repo_lease import RepoLeaseManager

        repo_mgr = RepoLeaseManager(
            locks_dir=tmp_path / "locks", session_factory=database.session_factory
        )
        lifecycle_mgr = ServerLifecycleLeaseManager()

        async def _child(server_id: str) -> bool:
            token = await lifecycle_mgr.try_acquire(server_id, holder="child-bg", ttl_seconds=30)
            if token is None:
                return False
            try:
                return True
            finally:
                await lifecycle_mgr.release(token)

        async with repo_mgr.acquire("srv-parent-lease", holder="parent"):
            with pytest.raises(RuntimeError, match="Lock order"):
                await lifecycle_mgr.try_acquire("srv-parent-lease", holder="same-task")
            during_task = asyncio.create_task(_child("srv-child-during"))
            assert await asyncio.wait_for(during_task, timeout=10) is True
            after_gate = asyncio.Event()

            async def _child_after() -> bool:
                await after_gate.wait()
                return await _child("srv-child-after")

            after_task = asyncio.create_task(_child_after())

        after_gate.set()
        assert await asyncio.wait_for(after_task, timeout=10) is True

    @POSIX_ONLY
    async def test_stale_server_start_and_branch_admission_no_abba_deadlock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.server.application.commands import start_server as start_mod
        from app.modules.server.application.commands.start_server import (
            StartServerCommand,
            StartServerHandler,
        )
        from app.modules.server.infrastructure.providers.base import ServerRuntimeStatus
        from app.modules.versioning.application.scheduling.admission import (
            RuntimeAdmissionScheduler,
        )

        stale_root = tmp_path / "srv-stale-abba"
        stale_root.mkdir()
        await seed_server("srv-stale-abba", "StaleAbba", stale_root, status="running")
        assert database._session_factory is not None
        async with database.session_factory() as seed_session:
            stale_row = await seed_session.get(ServerModel, "srv-stale-abba")
            assert stale_row is not None
            stale_row.external_id = "cid-stale-abba"
            await seed_session.commit()
        await _seed_admission_server("srv-branch-abba", tmp_path / "srv-branch-abba", cap=1)
        await _seed_runtime_row(
            "srv-branch-abba",
            runtime_id="rt-abba-seed",
            branch_name="other",
            status="stopped",
            port_set=HostPortSet(game_port=25640, rcon_port=25641),
        )

        reached_guard = asyncio.Event()
        admission_done = asyncio.Event()

        async def _blocking_readiness(*_args: Any, **_kwargs: Any) -> Any:
            reached_guard.set()
            await asyncio.wait_for(admission_done.wait(), timeout=10)
            return SimpleNamespace(allowed=False, reasons=["test-stop"], warnings=[])

        from app.core.event_bus import EventBus

        monkeypatch.setattr(start_mod, "check_startup_readiness", _blocking_readiness)
        fake_provider = SimpleNamespace(status=AsyncMock(return_value=ServerRuntimeStatus.STOPPED))
        handler = StartServerHandler(EventBus(), provider=fake_provider)
        scheduler = RuntimeAdmissionScheduler(engine=database._engine)

        async def _run_start() -> Any:
            return await handler.handle(StartServerCommand(server_id="srv-stale-abba"))

        async def _run_admit() -> Any:
            await asyncio.wait_for(reached_guard.wait(), timeout=10)
            try:
                return await scheduler.admit_branch_runtime(
                    server_id="srv-branch-abba",
                    branch_name="feat",
                    commit_sha="commit-admission-1",
                    server_type="paper",
                    port_set=HostPortSet(game_port=25650, rcon_port=25651),
                    check_os_ports=False,
                )
            finally:
                admission_done.set()

        with _big_headroom():
            start_res, decision = await asyncio.wait_for(
                asyncio.gather(_run_start(), _run_admit()),
                timeout=10,
            )

        assert start_res.error_code == "STARTUP_BLOCKED"
        assert decision.branch_name == "feat"
        reconciled = await _fetch(ServerModel, "srv-stale-abba")
        assert reconciled is not None and reconciled.status == "stopped"

    @POSIX_ONLY
    async def test_retry_existing_merge_projection_failure_resets_target_worktree(
        self, tmp_path: Path
    ) -> None:
        from app.core.exceptions import ConflictError
        from app.modules.versioning.application.commands.merge_commits import (
            MergeCommitsCommand,
            MergeCommitsHandler,
        )
        from app.modules.versioning.domain.entities import BranchProtectionPolicy, ServerBranch
        from app.modules.versioning.domain.value_objects import BranchStatus
        from app.modules.versioning.infrastructure.git_branches import GitBranchService
        from app.modules.versioning.infrastructure.git_merge import GitMergeService

        sid = "srv-git-retry-rollback"
        layout, root, repo_git, main_sha, feat_wt = _build_git_repo(tmp_path, sid)
        (feat_wt / "config" / "app.yml").write_text("a: 1\nb: 2\nc: 99\n", encoding="utf-8")
        _wt_git(feat_wt, "add", "--", "config/app.yml")
        _wt_git(feat_wt, "commit", "-m", "feat retry change")
        feat_sha = _wt_git(feat_wt, "rev-parse", "HEAD").stdout.strip()

        # Simulate a prior attempt that merged in Git before crashing prior to DB projection.
        prior = GitMergeService(layout).merge(sid, root, "main", [main_sha, feat_sha], "merge feat")
        assert prior.commit_id != main_sha

        branch = ServerBranch(
            id="branch-main-retry",
            server_id=sid,
            name="main",
            head_commit_id=main_sha,
            status=BranchStatus.ACTIVE,
            is_protected=True,
            protection_policy=BranchProtectionPolicy(
                allow_direct_commit=False, allow_force_bypass=True
            ),
        )
        versioning_repo = AsyncMock()
        versioning_repo.get_branch_by_name.return_value = branch
        versioning_repo.get_commit.return_value = None
        versioning_repo.advance_branch_head_optimistic.return_value = False
        server = SimpleNamespace(server_type="paper", minecraft_version="1.20.4")
        context = SimpleNamespace(
            layout=layout,
            server_root=root,
            service=GitBranchService(layout),
        )
        command = MergeCommitsCommand(
            server_id=sid,
            target_branch_name="main",
            parent_commit_ids=[main_sha, feat_sha],
            message="merge feat",
            author_id="user-1",
            force=True,
            force_reason="hotfix",
            caller_permissions=["admin:full"],
            source_branch_name="feat",
        )
        with pytest.raises(ConflictError, match="Concurrent merge detected"):
            await MergeCommitsHandler()._execute_native_git(
                command, server, context, versioning_repo, AsyncMock(), []
            )
        main_ref = _raw_git(repo_git, "rev-parse", "refs/heads/main").stdout.decode().strip()
        assert main_ref == main_sha
        main_info = GitBranchService(layout).get_branch(sid, root, "main")
        assert main_info is not None and main_info.worktree_path is not None
        assert _wt_git(main_info.worktree_path, "status", "--porcelain").stdout == ""
        assert (
            main_info.worktree_path / "config" / "app.yml"
        ).read_text(encoding="utf-8") == "a: 1\nb: 2\n"
