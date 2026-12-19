# ruff: noqa: ARG002
"""Regression tests for transparent, accurate Rollback / Restore-to-Live.

Covers: Test Boot boot-timeout resolution, cross-version cleanup, the last
truly deployed journal / ``live_commit_sha``, tracked background Operation
steps (local CAS/LEC verification, FAILED on rolled-back health gate), and the
manual rollback metadata + ref synchronisation.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.api.v1.routers import versioning as versioning_router
from app.api.v1.schemas.versioning import (
    RefreshServerHttpRequest,
    RollbackRefreshHttpRequest,
)
from app.core.command_bus import CommandResult
from app.core.host_state import HostStateLayout
from app.core.settings_store import effective_startup_timeout
from app.modules.versioning.application.lockfile_service import LockfileService
from app.modules.versioning.application.refresh_operation import (
    REFRESH_STEPS,
    run_tracked_refresh,
    run_tracked_rollback,
    verify_local_cache,
)
from app.modules.versioning.application.refresh_orchestrator import (
    LiveRefreshRequest,
    _compute_upgrade_superseded_paths,
)
from app.modules.versioning.domain.lockfile import (
    EnvServer,
    LecRef,
    LoaderRef,
    LockfileFile,
    LockfileV21,
    Origin,
    dump_lockfile,
)
from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas
from tests.helpers import seed_server
from tests.versioning.test_refresh_rollback import (
    SERVER_ID,
    STAGING_NAME,
    RefreshTestEnv,
    _FakeBackupService,
    _FakeExporter,
    _FakeRuntime,
    _live_service,
    _make_layout,
    _populate_live_minimal,
    refresh_env,  # noqa: F401 - fixture re-export
)

_POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix",
    reason="Advanced-mode refresh/swap is POSIX-only; Windows remains Simple-only",
)

BLOB = b"purpur-1.21.4-jar"


def _lock(
    mc: str,
    *,
    sha: str,
    size: int,
    loader: str = "purpur",
    plugins: tuple[tuple[str, str, int], ...] = (),
) -> LockfileV21:
    files = [
        LockfileFile(
            path="server.jar",
            sha256=sha,
            size=size,
            optional=False,
            env_server=EnvServer.REQUIRED,
            origin=Origin.USER,
        )
    ]
    for path, psha, psize in plugins:
        files.append(
            LockfileFile(
                path=path,
                sha256=psha,
                size=psize,
                optional=False,
                env_server=EnvServer.REQUIRED,
                origin=Origin.USER,
            )
        )
    return LockfileV21(
        format=2,
        mc=mc,
        loader=LoaderRef(id=loader, version="latest"),
        base_overrides={},
        files=tuple(files),
        lec=LecRef(key=f"{loader}/{mc}/latest"),
    )


class _FakeOpService:
    """Records every OperationService call the tracked pipeline makes."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.logs: list[str] = []
        self.step_context: dict[str, dict[str, Any]] = {}
        self.failed_steps: list[str] = []
        self.completed_steps: list[str] = []
        self.skipped_steps: list[str] = []
        self.started_steps: list[str] = []
        self.op_status: str | None = None
        self.failure_code: str | None = None
        self.error_message: str | None = None

    async def start_step(self, op_id: str, step_id: str, *a: Any, **k: Any) -> None:
        self.started_steps.append(step_id)

    async def complete_step(self, op_id: str, step_id: str, *a: Any, **k: Any) -> None:
        self.completed_steps.append(step_id)

    async def skip_step(self, op_id: str, step_id: str, **kwargs: Any) -> None:
        self.skipped_steps.append(step_id)

    async def is_cancellation_requested(self, op_id: str) -> bool:
        return False

    async def fail_step(self, op_id: str, step_id: str, *a: Any, **k: Any) -> None:
        self.failed_steps.append(step_id)

    async def record_step_progress(
        self, op_id: str, step_id: str, progress: Any, context: Any = None, **k: Any
    ) -> None:
        self.step_context[step_id] = dict(context or {})

    async def emit_log(self, op_id: str, message: str, **k: Any) -> None:
        self.logs.append(message)

    async def complete_operation(self, op_id: str, *a: Any, **k: Any) -> None:
        self.op_status = "COMPLETED"

    async def fail_operation(self, op_id: str, code: str, message: str, **k: Any) -> None:
        self.error_message = message
        self.op_status = "FAILED"
        self.failure_code = code

    async def confirm_cancellation(self, op_id: str) -> None:
        self.op_status = "CANCELLED"


# ----------------------------------------------------------------------
# Timeout wiring
# ----------------------------------------------------------------------


class TestBootTimeoutResolution:
    """Migrated from the removed ``resolve_refresh_boot_timeout`` contract.

    Old: max(server startup, legacy health-gate boot) else a caller default.
    New: the per-server ``startup_timeout_seconds`` override is authoritative;
    without one the live ``server_startup_timeout_seconds`` (400) applies and
    the legacy health-gate column is never consulted.
    """

    def test_server_override_wins_over_live_default(self) -> None:
        assert effective_startup_timeout(300) == 300
        assert effective_startup_timeout(600) == 600

    def test_smaller_override_is_not_maxed_against_default(self) -> None:
        # Old resolve picked the largest candidate; the unified override must
        # be honored verbatim even when it is below the live default.
        assert effective_startup_timeout(90) == 90
        assert effective_startup_timeout(30) == 30
        assert effective_startup_timeout(1800) == 1800

    def test_falls_back_to_live_default_400_when_unset(self) -> None:
        assert effective_startup_timeout(None) == 400
        # Falsy 0 keeps the ``override or live`` fallback semantics.
        assert effective_startup_timeout(0) == 400

    def test_removed_resolver_is_gone(self) -> None:
        from app.modules.versioning.application import refresh_orchestrator

        assert not hasattr(refresh_orchestrator, "resolve_refresh_boot_timeout")
        assert "resolve_refresh_boot_timeout" not in refresh_orchestrator.__all__


@_POSIX_ONLY
class TestLiveRefreshStartupTimeoutWiring:
    async def test_builder_uses_server_override_and_ignores_legacy_gate_column(
        self,
        refresh_env: RefreshTestEnv,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app import registration
        from app.core.event_bus import EventBus
        from app.core.persistence.db import database
        from app.modules.server.infrastructure.models import ServerModel
        from app.modules.versioning.infrastructure import runtime_adapters

        env = refresh_env
        root = env.servers_root / SERVER_ID
        _populate_live_minimal(root)
        await seed_server(SERVER_ID, "Survival", root, mode="advanced", status="running")
        async with database.session_factory() as session:
            row = await session.get(ServerModel, SERVER_ID)
            assert row is not None
            row.startup_timeout_seconds = 1800
            # Legacy decoy: must not participate in the unified resolution.
            row.health_gate_boot_timeout_seconds = 450
            await session.commit()
        LockfileService(env.layout).write(
            SERVER_ID, _lock("1.21.4", sha="a" * 64, size=1)
        )

        adapter_timeouts: list[Any] = []
        service_kwargs: dict[str, Any] = {}

        def _capture_adapter(**kwargs: Any) -> SimpleNamespace:
            adapter_timeouts.append(kwargs.get("startup_timeout_seconds"))
            return SimpleNamespace(kwargs=kwargs)

        class _FakeLiveRefresh:
            def __init__(self, *_args: Any, **kwargs: Any) -> None:
                service_kwargs.update(kwargs)

        monkeypatch.setattr("app.core.host_state.ensure_host_state_layout", lambda: env.layout)
        monkeypatch.setattr(runtime_adapters, "DockerServerRuntimeAdapter", _capture_adapter)
        monkeypatch.setattr(
            runtime_adapters, "CleanExportStageAdapter", lambda *_a, **_kw: SimpleNamespace()
        )
        monkeypatch.setattr(registration, "Tier1BackupServiceAdapter", _FakeBackupService)
        monkeypatch.setattr(registration, "LiveRefreshService", _FakeLiveRefresh)

        service = await registration._build_live_refresh_service(
            SERVER_ID, event_bus=EventBus()
        )

        assert isinstance(service, _FakeLiveRefresh)
        assert adapter_timeouts == [1800]
        assert service_kwargs["runtime"].kwargs["startup_timeout_seconds"] == 1800


# ----------------------------------------------------------------------
# Cross-version cleanup
# ----------------------------------------------------------------------


class TestCrossVersionCleanup:
    def test_forced_full_upgrade_supersedes_stale_caches_and_jars(
        self, tmp_path: Path
    ) -> None:
        live = tmp_path / "live"
        staging = tmp_path / "staging"
        for rel in ("cache/mojang_1.21.11.jar", "versions/1.21.11/x.jar", "server.jar"):
            (live / rel).parent.mkdir(parents=True, exist_ok=True)
            (live / rel).write_bytes(b"x")
        staging.mkdir()
        deployed = _lock("1.21.11", sha="a" * 64, size=1)
        target = _lock("1.21.4", sha="b" * 64, size=1)
        req = LiveRefreshRequest(
            server_id=SERVER_ID,
            live_dir=live,
            staging_dir=staging,
            export_bytes=0,
            deployed_lockfile=deployed,
            target_lockfile=target,
            force_full_upgrade_path=True,
        )
        assert req.is_full_upgrade is True
        superseded = _compute_upgrade_superseded_paths(live, staging, req)
        assert {"cache", "versions", "libraries", "server.jar"} <= superseded


# ----------------------------------------------------------------------
# Local CAS / LEC verification
# ----------------------------------------------------------------------


@_POSIX_ONLY
class TestVerifyLocalCache:
    def test_reports_cached_and_missing_without_network(self, tmp_path: Path) -> None:
        layout = _make_layout(tmp_path)
        cas = ArtifactCas(layout.cas)
        sha = cas.put_bytes(BLOB)
        missing_sha = "c" * 64
        lock = _lock(
            "1.21.4",
            sha=sha,
            size=len(BLOB),
            plugins=(("plugins/Gone.jar", missing_sha, 5),),
        )
        lec_root = layout.lec / "purpur" / "1.21.4" / "latest" / "libraries"
        lec_root.mkdir(parents=True)

        rows = verify_local_cache(layout, lock)

        by_name = {r["name"]: r for r in rows}
        assert by_name["Purpur 1.21.4"]["status"] == "cached"
        assert by_name["Purpur 1.21.4"]["source"] == "local CAS"
        assert by_name["plugins/Gone.jar"]["status"] == "missing"
        assert by_name["Runtime Cache (Purpur 1.21.4)"]["status"] == "cached"
        assert by_name["Runtime Cache (Purpur 1.21.4)"]["source"] == "local LEC"


# ----------------------------------------------------------------------
# Tracked pipeline
# ----------------------------------------------------------------------


@_POSIX_ONLY
class TestTrackedRefreshPipeline:
    async def _seed_cache(self, env: RefreshTestEnv) -> LockfileV21:
        sha = ArtifactCas(env.layout.cas).put_bytes(BLOB)
        lock = _lock("1.21.4", sha=sha, size=len(BLOB))
        (env.layout.lec / "purpur" / "1.21.4" / "latest" / "libraries").mkdir(parents=True)
        return lock

    def _request(self, env: RefreshTestEnv, lock: LockfileV21) -> LiveRefreshRequest:
        return LiveRefreshRequest(
            server_id=SERVER_ID,
            live_dir=env.servers_root / SERVER_ID,
            staging_dir=env.servers_root / STAGING_NAME,
            export_bytes=0,
            previous_main_sha="a" * 40,
            target_main_sha="b" * 40,
            export_id="exp-1",
            target_lockfile=lock,
        )

    async def test_success_records_every_step_and_completes(
        self, refresh_env: RefreshTestEnv  # noqa: F811
    ) -> None:
        env = refresh_env
        _populate_live_minimal(env.servers_root / SERVER_ID)
        lock = await self._seed_cache(env)
        ops = _FakeOpService()
        service = _live_service(
            env,
            runtime=_FakeRuntime(),
            backup=_FakeBackupService(),
            exporter=_FakeExporter(),
        )

        result = await run_tracked_refresh(
            op_service=ops,
            op_id="op-1",
            service=service,
            request=self._request(env, lock),
            layout=env.layout,
            target_label="Purpur 1.21.4",
            target_short_sha="bbbbbbbb",
        )

        assert result is not None and result.journal.phase == "COMPLETED"
        assert ops.started_steps == [step["step_id"] for step in REFRESH_STEPS]
        assert ops.failed_steps == []
        assert ops.op_status == "COMPLETED"
        arts = {a["name"]: a for a in ops.step_context["VERIFY_CACHE"]["artifacts"]}
        assert arts["Purpur 1.21.4"]["status"] == "cached"
        assert arts["Runtime Cache (Purpur 1.21.4)"]["status"] == "cached"
        assert any("Cached (local CAS)" in line for line in ops.logs)
        assert "FINALIZE" in ops.completed_steps

    @pytest.mark.parametrize("legacy_order", [True, False], ids=["missing-lifecycle", "factory"])
    async def test_resolve_and_restart_running_server(
        self,
        refresh_env: RefreshTestEnv,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
        legacy_order: bool,
    ) -> None:
        from functools import partial
        from hashlib import sha256
        from unittest.mock import AsyncMock

        from app import registration
        from app.core.event_bus import EventBus
        from app.modules.server.application.lifecycle_lock import get_lifecycle_lease_manager
        from app.modules.versioning.application import refresh_orchestrator
        from app.modules.versioning.application.edit_preview import (
            EditPreview,
            EditRow,
            EditSelection,
        )
        from app.modules.versioning.infrastructure import runtime_adapters
        from app.modules.versioning.infrastructure.refresh_journal import (
            assert_no_unresolved_refresh,
        )
        from tests.versioning.test_refresh_rollback import (
            _adapter_with_docker,
            _FakeDockerCli,
            _write,
        )

        env = refresh_env
        live = env.servers_root / SERVER_ID
        _populate_live_minimal(live)
        path = "plugins/Veinminer/metrics-server.json"
        content = '{"enabled":true}'
        _write(live, path, content)
        await seed_server(SERVER_ID, "Survival", live, mode="advanced", status="running")
        lock = await self._seed_cache(env)
        request = self._request(env, lock)
        preview = EditPreview(
            SERVER_ID,
            "deploy",
            request.target_main_sha,
            request.previous_main_sha,
            None,
            "c" * 64,
            "d" * 64,
            (
                EditRow(
                    path, "B", "modify", "modify", "conflict", sha256(content.encode()).hexdigest()
                ),
            ),
        )
        monkeypatch.setattr(
            refresh_orchestrator, "preview_server_edit", AsyncMock(return_value=preview)
        )
        container = f"onx-{SERVER_ID}"
        docker = _FakeDockerCli({container: True})
        lifecycle = get_lifecycle_lease_manager()
        starts: list[str | None] = []

        async def stop(command: Any) -> CommandResult:
            async with lifecycle.acquire(SERVER_ID, holder="stop"):
                assert await command.pinned_docker_stop.stop()
            return CommandResult(success=True, data={"stop_confirmed": True})

        async def start(command: Any) -> CommandResult:
            async with lifecycle.acquire(SERVER_ID, holder="start"):
                await assert_no_unresolved_refresh(
                    SERVER_ID, repository=env.repository, allow_journal_id=command.allow_journal_id
                )
                starts.append(command.allow_journal_id)
                docker.state[container] = True
            return CommandResult(success=True)

        adapter = _adapter_with_docker(docker, start_handler=start, stop_handler=stop)
        adapter_startup_timeouts: list[Any] = []

        def _capture_adapter(**kwargs: Any) -> Any:
            adapter_startup_timeouts.append(kwargs.get("startup_timeout_seconds"))
            return adapter

        monkeypatch.setattr("app.core.host_state.ensure_host_state_layout", lambda: env.layout)
        monkeypatch.setattr(runtime_adapters, "DockerServerRuntimeAdapter", _capture_adapter)
        monkeypatch.setattr(
            runtime_adapters, "CleanExportStageAdapter", lambda *_a, **_kw: _FakeExporter()
        )
        monkeypatch.setattr(registration, "Tier1BackupServiceAdapter", _FakeBackupService)
        monkeypatch.setattr(
            registration,
            "LiveRefreshService",
            partial(
                refresh_orchestrator.LiveRefreshService,
                servers_data_dir=env.servers_root,
                repository=env.repository,
            ),
        )
        if legacy_order:
            # Reproduce the previous factory's missing outer lease, with both guards intact.
            monkeypatch.setattr(registration, "get_lifecycle_lease_manager", lambda: None)
        service = await registration._build_live_refresh_service(SERVER_ID, event_bus=EventBus())
        ops = _FakeOpService()
        result = await run_tracked_refresh(
            op_service=ops,
            op_id="resolve",
            service=service,
            layout=env.layout,
            request=replace(
                request,
                run_health_gate=False,
                start_after_apply=True,
                edit_selection=EditSelection(preview_id=preview.preview_id, choices={path: "live"}),
            ),
            target_label="Purpur 1.21.4",
            target_short_sha="bbbbbbbb",
        )
        if legacy_order:
            assert result is None
            assert ops.op_status == "FAILED"
            assert ops.failed_steps == ["STAGE_FILES"]
            assert ops.failure_code == "INTERNAL_ERROR"
            assert ops.error_message == (
                "Lock order violation: lifecycle lease must be acquired before repo lease"
            )
            assert starts == []
        else:
            assert ops.op_status == "COMPLETED", ops.error_message
            assert result is not None and result.journal.phase == "COMPLETED"
            assert starts == [result.journal.journal_id]
            assert ops.skipped_steps == ["HEALTH_GATE"]
            assert (live / "server.properties").read_text() == f"motd={request.target_main_sha}\n"
        assert docker.state[container] is True
        assert (live / path).read_text() == content
        # Seeded server has no startup override: the refresh builder resolves
        # via effective_startup_timeout to the live 400 default.
        assert adapter_startup_timeouts == [400]

    async def test_missing_cache_fails_at_verify_cache_before_touching_live(
        self,
        refresh_env: RefreshTestEnv,  # noqa: F811
    ) -> None:
        env = refresh_env
        _populate_live_minimal(env.servers_root / SERVER_ID)
        lock = _lock("1.21.4", sha="d" * 64, size=3)
        ops = _FakeOpService()
        runtime = _FakeRuntime()
        service = _live_service(
            env, runtime=runtime, backup=_FakeBackupService(), exporter=_FakeExporter()
        )

        await run_tracked_refresh(
            op_service=ops,
            op_id="op-2",
            service=service,
            request=self._request(env, lock),
            layout=env.layout,
            target_label="Purpur 1.21.4",
            target_short_sha="bbbbbbbb",
        )

        assert ops.op_status == "FAILED"
        assert ops.failure_code == "CACHE_MISSING"
        assert ops.failed_steps == ["VERIFY_CACHE"]
        assert runtime.events == []  # server never stopped

    async def test_health_gate_rollback_marks_health_gate_and_operation_failed(
        self, refresh_env: RefreshTestEnv  # noqa: F811
    ) -> None:
        env = refresh_env
        _populate_live_minimal(env.servers_root / SERVER_ID)
        lock = await self._seed_cache(env)
        ops = _FakeOpService()
        service = _live_service(
            env,
            runtime=_FakeRuntime(log="Exception in server tick loop"),
            backup=_FakeBackupService(),
            exporter=_FakeExporter(),
        )

        result = await run_tracked_refresh(
            op_service=ops,
            op_id="op-3",
            service=service,
            request=self._request(env, lock),
            layout=env.layout,
            target_label="Purpur 1.21.4",
            target_short_sha="bbbbbbbb",
        )

        assert result is not None and result.rolled_back is True
        assert ops.failed_steps == ["HEALTH_GATE"]
        assert "HEALTH_GATE" not in ops.completed_steps
        assert "FINALIZE" not in ops.started_steps
        assert ops.op_status == "FAILED"
        assert ops.failure_code == "HEALTH_GATE_FAILED"
        assert any("rolled back to previous live version" in m for m in ops.logs)

    async def test_run_health_gate_false_swaps_and_completes_without_booting(
        self, refresh_env: RefreshTestEnv  # noqa: F811
    ) -> None:
        env = refresh_env
        _populate_live_minimal(env.servers_root / SERVER_ID)
        lock = await self._seed_cache(env)
        ops = _FakeOpService()
        runtime = _FakeRuntime()
        service = _live_service(
            env,
            runtime=runtime,
            backup=_FakeBackupService(),
            exporter=_FakeExporter(),
        )
        req = LiveRefreshRequest(
            server_id=SERVER_ID,
            live_dir=env.servers_root / SERVER_ID,
            staging_dir=env.servers_root / STAGING_NAME,
            export_bytes=0,
            previous_main_sha="a" * 40,
            target_main_sha="b" * 40,
            export_id="exp-skip-hg",
            target_lockfile=lock,
            run_health_gate=False,
        )

        result = await run_tracked_refresh(
            op_service=ops,
            op_id="op-skip-hg",
            service=service,
            request=req,
            layout=env.layout,
            target_label="Purpur 1.21.4",
            target_short_sha="bbbbbbbb",
        )

        assert result is not None and result.journal.phase == "COMPLETED"
        assert result.rolled_back is False
        assert "start" not in runtime.events
        assert "HEALTH_GATE" not in ops.started_steps
        assert ops.skipped_steps == ["HEALTH_GATE"]
        assert "FINALIZE" in ops.completed_steps
        assert ops.op_status == "COMPLETED"
        assert any("Boot Check skipped by user" in m for m in ops.logs)

    async def test_tracked_rollback_steps(self) -> None:
        ops = _FakeOpService()

        async def _ok(_on_stage) -> str:
            return "done"

        assert await run_tracked_rollback(op_service=ops, op_id="op-4", rollback=_ok) == "done"
        assert ops.started_steps == ["SWAP_LIVE_TREE", "FINALIZE"]
        assert ops.skipped_steps == ["HEALTH_GATE"]
        assert ops.op_status == "COMPLETED"

        bad = _FakeOpService()

        async def _boom(_on_stage) -> str:
            raise RuntimeError("nope")

        await run_tracked_rollback(op_service=bad, op_id="op-5", rollback=_boom)
        assert bad.failed_steps == ["SWAP_LIVE_TREE"]
        assert bad.op_status == "FAILED"

    async def test_tracked_rollback_gate_failure_is_attributed_to_health_gate(self) -> None:
        ops = _FakeOpService()

        async def _rollback(on_stage) -> None:
            await on_stage("HEALTH_GATE")
            raise RuntimeError("restored server did not boot")

        await run_tracked_rollback(op_service=ops, op_id="op-6", rollback=_rollback)
        assert ops.completed_steps == ["SWAP_LIVE_TREE"]
        assert ops.failed_steps == ["HEALTH_GATE"]
        assert "FINALIZE" not in ops.started_steps
        assert ops.op_status == "FAILED"


# ----------------------------------------------------------------------
# Router: last deployed journal, live_commit_sha, cross-version flag, background
# ----------------------------------------------------------------------


def _git(*args: str, cwd: Path | None = None) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    out = subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True
    )
    return out.stdout.strip()


def _make_repo(layout: HostStateLayout, tmp: Path, locks: list[LockfileV21]) -> list[str]:
    repo_git = layout.repo_dir(SERVER_ID) / "repo.git"
    repo_git.parent.mkdir(parents=True, exist_ok=True)
    _git("init", "--bare", "-b", "main", str(repo_git))
    wt = tmp / "wt"
    wt.mkdir()
    _git("init", "-b", "main", cwd=wt)
    shas: list[str] = []
    for lock in locks:
        (wt / "onx-jars.lock.json").write_bytes(dump_lockfile(lock))
        _git("add", "-A", cwd=wt)
        _git("commit", "-m", f"lock {lock.mc}", cwd=wt)
        shas.append(_git("rev-parse", "HEAD", cwd=wt))
    _git("push", str(repo_git), f"{shas[-1]}:refs/heads/main", cwd=wt)
    for sha in shas[:-1]:
        _git("push", str(repo_git), f"{sha}:refs/heads/old-{sha[:6]}", cwd=wt)
    return shas


class _CapturingBus:
    def __init__(self) -> None:
        self.commands: list[Any] = []

    async def send(self, cmd: Any) -> CommandResult:
        self.commands.append(cmd)
        journal = SimpleNamespace(journal_id="j-new", phase="COMPLETED", error=None)
        return CommandResult(
            success=True,
            data=SimpleNamespace(journal=journal, rolled_back=False, health=None),
        )


@_POSIX_ONLY
class TestRefreshRouter:
    @pytest.fixture
    async def env(
        self,
        refresh_env: RefreshTestEnv,  # noqa: F811
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> RefreshTestEnv:
        monkeypatch.setattr(
            "app.core.host_state.resolve_host_state_layout", lambda *_a, **_k: refresh_env.layout
        )
        root = refresh_env.servers_root / SERVER_ID
        _populate_live_minimal(root)
        await seed_server(
            SERVER_ID, "Survival", root, mode="advanced", server_type="purpur",
            minecraft_version="1.21.11",
        )
        return refresh_env

    async def _deployed(
        self, env: RefreshTestEnv, sha: str, phase: str, token: int
    ) -> None:
        from sqlalchemy import update

        from app.modules.versioning.infrastructure.models import RefreshJournalModel

        rec = await env.repository.create(
            server_id=SERVER_ID,
            fencing_token=token,
            live_path=env.servers_root / SERVER_ID,
            staging_path=env.servers_root / STAGING_NAME,
            phase="QUIESCED",
            target_main_sha=sha,
            previous_main_sha=sha,
        )
        async with env.async_factory() as session:
            await session.execute(
                update(RefreshJournalModel)
                .where(RefreshJournalModel.journal_id == rec.journal_id)
                .values(phase=phase, terminal=True)
            )
            await session.commit()

    async def test_restore_older_commit_uses_last_completed_journal_and_full_upgrade(
        self, env: RefreshTestEnv, tmp_path: Path
    ) -> None:
        new_lock = _lock("1.21.11", sha="e" * 64, size=1)
        old_lock = _lock("1.21.4", sha="f" * 64, size=1)
        old_sha, new_sha = _make_repo(env.layout, tmp_path, [old_lock, new_lock])
        # live was deployed at new_sha (COMPLETED), then a later attempt rolled back
        await self._deployed(env, new_sha, "COMPLETED", 1)
        await self._deployed(env, old_sha, "ROLLED_BACK", 2)

        # Seed the local cache so the forward-restore preflight passes: the
        # old target's server.jar blob and its loader environment cache.
        from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas

        _cas = ArtifactCas(env.layout.cas)
        _blob = _cas.blob_path("f" * 64)
        _blob.parent.mkdir(parents=True, exist_ok=True)
        _blob.write_bytes(b"x")
        (env.layout.lec / "purpur" / "1.21.4" / "latest" / "cache").mkdir(
            parents=True, exist_ok=True
        )

        bus = _CapturingBus()
        resp = SimpleNamespace(status_code=200)
        out = await versioning_router.post_refresh(
            SERVER_ID,
            RefreshServerHttpRequest(
                target_main_sha=old_sha, edit_selection={"preview_id": "a" * 64, "choices": {}}
            ),
            bus,  # type: ignore[arg-type]
            {"user_id": "u1"},
            resp,  # type: ignore[arg-type]
            SimpleNamespace(),  # type: ignore[arg-type]
        )

        req = bus.commands[0].request
        assert req.previous_main_sha == new_sha  # NOT the ROLLED_BACK journal's target
        # Restoring an ancestor deploys a new forward commit on main instead
        # of rewinding the ref to the ancestor itself.
        assert req.target_main_sha != old_sha
        assert out.commit_sha == req.target_main_sha
        assert req.reset_main_ref_to == new_sha
        assert req.force_full_upgrade_path is True
        assert req.is_full_upgrade is True
        assert out.status == "ok" and out.rolled_back is False

    async def test_get_refresh_live_commit_ignores_rolled_back_journal(
        self, env: RefreshTestEnv, tmp_path: Path
    ) -> None:
        old_lock = _lock("1.21.4", sha="f" * 64, size=1)
        new_lock = _lock("1.21.11", sha="e" * 64, size=1)
        old_sha, new_sha = _make_repo(env.layout, tmp_path, [old_lock, new_lock])
        await self._deployed(env, old_sha, "COMPLETED", 1)
        await self._deployed(env, new_sha, "ROLLED_BACK", 2)

        state = await versioning_router.get_refresh_state(SERVER_ID, {"user_id": "u1"})

        assert state.latest_journal is not None
        assert state.latest_journal.phase == "ROLLED_BACK"
        assert state.latest_journal.target_main_sha == new_sha
        assert state.live_commit_sha == old_sha

    async def test_get_refresh_live_commit_is_none_without_journal(
        self, env: RefreshTestEnv, tmp_path: Path
    ) -> None:
        old_lock = _lock("1.21.4", sha="f" * 64, size=1)
        _make_repo(env.layout, tmp_path, [old_lock])

        state = await versioning_router.get_refresh_state(SERVER_ID, {"user_id": "u1"})

        assert state.latest_journal is None
        assert state.live_commit_sha is None

    async def test_sync_rolled_back_response_is_reported_not_ok(
        self, env: RefreshTestEnv, tmp_path: Path
    ) -> None:
        lock = _lock("1.21.4", sha="f" * 64, size=1)
        (sha,) = _make_repo(env.layout, tmp_path, [lock])

        class _RolledBackBus:
            async def send(self, cmd: Any) -> CommandResult:
                return CommandResult(
                    success=True,
                    data=SimpleNamespace(
                        journal=SimpleNamespace(
                            journal_id="j", phase="ROLLED_BACK", error="timeout"
                        ),
                        rolled_back=True,
                        health=SimpleNamespace(reason="server did not report ready within 300s"),
                    ),
                )

        out = await versioning_router.post_refresh(
            SERVER_ID,
            RefreshServerHttpRequest(
                target_main_sha=sha, edit_selection={"preview_id": "a" * 64, "choices": {}}
            ),
            _RolledBackBus(),  # type: ignore[arg-type]
            {"user_id": "u1"},
            SimpleNamespace(status_code=200),  # type: ignore[arg-type]
            SimpleNamespace(),  # type: ignore[arg-type]
        )

        assert out.rolled_back is True
        assert out.status == "rolled_back"
        assert out.phase == "ROLLED_BACK"
        assert "300s" in (out.error or "")

    async def test_background_refresh_propagates_run_health_gate_false(
        self,
        env: RefreshTestEnv,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        lock = _lock("1.21.4", sha="f" * 64, size=1)
        (sha,) = _make_repo(env.layout, tmp_path, [lock])
        captured: dict[str, Any] = {}

        class _DummyService:
            async def refresh(self, request: Any, **_kwargs: Any) -> Any:
                captured["service_request"] = request
                return SimpleNamespace(
                    journal=SimpleNamespace(phase="COMPLETED"),
                    rolled_back=False,
                    health=None,
                )

        class _Op:
            id = "op-bg-skip"

        class _OpService:
            async def create_operation(self, **kwargs: Any) -> _Op:
                captured["metadata"] = kwargs.get("metadata")
                captured["timeout_seconds"] = kwargs.get("timeout_seconds")
                return _Op()

        async def _fake_build(*_a: Any, **_k: Any) -> _DummyService:
            return _DummyService()

        async def _fake_run_tracked_refresh(**kwargs: Any) -> None:
            captured["request"] = kwargs["request"]
            captured["op_id"] = kwargs["op_id"]

        tasks: list[asyncio.Task[Any]] = []

        def _run_now(
            _op_service: Any, _op: Any, coro: Any, *, name: str
        ) -> asyncio.Task[Any]:
            captured["task_name"] = name
            task = asyncio.ensure_future(coro)
            tasks.append(task)
            return task

        monkeypatch.setattr(
            "app.registration._build_live_refresh_service", _fake_build
        )
        monkeypatch.setattr(
            "app.modules.operations.application.services.operation_service.get_operation_service",
            lambda _bus: _OpService(),
        )
        monkeypatch.setattr(
            "app.modules.versioning.application.refresh_operation.run_tracked_refresh",
            _fake_run_tracked_refresh,
        )
        monkeypatch.setattr(
            "app.modules.versioning.application.refresh_operation.new_background_task",
            _run_now,
        )

        resp = SimpleNamespace(status_code=200)
        out = await versioning_router.post_refresh(
            SERVER_ID,
            RefreshServerHttpRequest(
                target_main_sha=sha,
                background=True,
                run_health_gate=False,
                edit_selection={"preview_id": "a" * 64, "choices": {}},
            ),
            _CapturingBus(),  # type: ignore[arg-type]
            {"user_id": "u1"},
            resp,  # type: ignore[arg-type]
            SimpleNamespace(),  # type: ignore[arg-type]
        )

        assert out.status == "accepted"
        assert out.operation_id == "op-bg-skip"
        assert resp.status_code == 202
        assert tasks
        await tasks[0]
        assert captured["request"].run_health_gate is False
        assert captured["metadata"]["run_health_gate"] is False
        assert captured["op_id"] == "op-bg-skip"
        assert captured["task_name"] == "live-refresh:op-bg-skip"
        # Seeded server has no startup override -> boot 400, so the refresh
        # operation timeout is max(900, 400 + 600).
        assert captured["timeout_seconds"] == 1000

    async def test_rollback_router_propagates_run_health_gate_toggle(
        self, env: RefreshTestEnv
    ) -> None:
        bus = _CapturingBus()
        await versioning_router.post_rollback(
            SERVER_ID,
            RollbackRefreshHttpRequest(journal_id="j-old", run_health_gate=False),
            bus,  # type: ignore[arg-type]
            {"user_id": "u1"},
            SimpleNamespace(status_code=200),  # type: ignore[arg-type]
            SimpleNamespace(),  # type: ignore[arg-type]
        )
        assert bus.commands[0].run_health_gate is False

        bus = _CapturingBus()
        await versioning_router.post_rollback(
            SERVER_ID,
            RollbackRefreshHttpRequest(journal_id="j-old"),
            bus,  # type: ignore[arg-type]
            {"user_id": "u1"},
            SimpleNamespace(status_code=200),  # type: ignore[arg-type]
            SimpleNamespace(),  # type: ignore[arg-type]
        )
        # Test-boot is opt-in: clients that omit the field never boot a test server.
        assert bus.commands[0].run_health_gate is False

    def test_background_flag_defaults_false_for_backward_compat(self) -> None:
        selection = {"preview_id": "a" * 64, "choices": {}}
        assert RefreshServerHttpRequest(edit_selection=selection).background is False
        assert RollbackRefreshHttpRequest().background is False
        assert RollbackRefreshHttpRequest().run_health_gate is False
        assert RefreshServerHttpRequest(edit_selection=selection).run_health_gate is False


# ----------------------------------------------------------------------
# Manual rollback: SQLite identity, host-state lockfile, refs/heads/main
# ----------------------------------------------------------------------


@_POSIX_ONLY
class TestRollbackFullSync:
    async def test_rollback_restores_identity_lockfile_and_main_ref(
        self,
        refresh_env: RefreshTestEnv,  # noqa: F811
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from sqlalchemy import select

        from app.core.persistence.db import database
        from app.modules.server.infrastructure.models import ServerModel

        env = refresh_env
        old_lock = _lock("1.21.4", sha="f" * 64, size=1)
        new_lock = _lock("1.21.11", sha="e" * 64, size=1)
        root = env.servers_root / SERVER_ID
        _populate_live_minimal(root)
        # Live tree that rollback will restore carries the OLD lockfile.
        await seed_server(
            SERVER_ID, "Survival", root, mode="advanced", server_type="purpur",
            minecraft_version="1.21.11",
        )
        old_sha, new_sha = _make_repo(env.layout, tmp_path, [old_lock, new_lock])
        LockfileService(env.layout).write(SERVER_ID, new_lock)

        class _RestoringBackup(_FakeBackupService):
            async def restore_backup(self, server_id: str, backup_id: str, live_dir: Path) -> None:
                await super().restore_backup(server_id, backup_id, live_dir)
                (Path(live_dir) / "onx-jars.lock.json").write_bytes(dump_lockfile(old_lock))

        resets: list[tuple[str, str]] = []

        def _reset(sid: str, sha: str) -> None:
            resets.append((sid, sha))
            subprocess.run(
                ["git", "--git-dir", str(env.layout.repo_dir(sid) / "repo.git"),
                 "update-ref", "refs/heads/main", sha],
                check=True,
            )

        runtime = _FakeRuntime()
        service = _live_service(
            env,
            runtime=runtime,
            backup=_RestoringBackup(),
            exporter=_FakeExporter(),
            reset_main_ref=_reset,
        )
        req = LiveRefreshRequest(
            server_id=SERVER_ID,
            live_dir=root,
            staging_dir=env.servers_root / STAGING_NAME,
            export_bytes=0,
            retention_policy="until_confirm",
            previous_main_sha=old_sha,
            target_main_sha=new_sha,
            export_id="exp-1",
        )
        done = await service.refresh(req)
        assert done.journal.phase == "COMPLETED"
        runtime.events.clear()

        rolled = await service.rollback(SERVER_ID, done.journal.journal_id, reason="undo")

        assert rolled.journal.phase == "ROLLED_BACK"
        # Default rollback leaves the restored server stopped; no Test Boot boot.
        assert runtime.events == ["stop"]
        assert resets == [(SERVER_ID, old_sha)]
        head = _git("--git-dir", str(env.layout.repo_dir(SERVER_ID) / "repo.git"),
                    "rev-parse", "refs/heads/main")
        assert head == old_sha
        restored = LockfileService(env.layout).read(SERVER_ID)
        assert restored is not None and restored.mc == "1.21.4"
        async with database.session_factory() as session:
            row = (
                await session.execute(select(ServerModel).where(ServerModel.id == SERVER_ID))
            ).scalar_one()
            assert row.minecraft_version == "1.21.4"
            assert row.server_type == "purpur"
        _ = json

    async def test_rollback_run_health_gate_true_boots_restored_tree(
        self,
        refresh_env: RefreshTestEnv,  # noqa: F811
        tmp_path: Path,
    ) -> None:
        env = refresh_env
        old_lock = _lock("1.21.4", sha="f" * 64, size=1)
        new_lock = _lock("1.21.11", sha="e" * 64, size=1)
        root = env.servers_root / SERVER_ID
        _populate_live_minimal(root)
        await seed_server(
            SERVER_ID,
            "Survival",
            root,
            mode="advanced",
            server_type="purpur",
            minecraft_version="1.21.11",
        )
        old_sha, new_sha = _make_repo(env.layout, tmp_path, [old_lock, new_lock])
        LockfileService(env.layout).write(SERVER_ID, new_lock)

        runtime = _FakeRuntime()
        service = _live_service(
            env,
            runtime=runtime,
            backup=_FakeBackupService(),
            exporter=_FakeExporter(),
        )
        req = LiveRefreshRequest(
            server_id=SERVER_ID,
            live_dir=root,
            staging_dir=env.servers_root / STAGING_NAME,
            export_bytes=0,
            retention_policy="until_confirm",
            previous_main_sha=old_sha,
            target_main_sha=new_sha,
            export_id="exp-hg-rollback",
        )
        done = await service.refresh(req)
        assert done.journal.phase == "COMPLETED"
        runtime.events.clear()

        rolled = await service.rollback(
            SERVER_ID,
            done.journal.journal_id,
            reason="undo",
            run_health_gate=True,
        )

        assert rolled.journal.phase == "ROLLED_BACK"
        assert runtime.events == ["stop", "start"]
