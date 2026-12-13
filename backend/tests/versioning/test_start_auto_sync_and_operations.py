"""Auto-sync of merged main on start/restart and standalone operation tracking."""

from __future__ import annotations

import inspect
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.core.command_bus import CommandBus, CommandResult
from app.core.event_bus import EventBus
from app.core.exceptions import MCSError
from app.core.host_state import ensure_host_state_layout
from app.core.persistence.db import database
from app.modules.operations.infrastructure.models import OperationModel
from app.modules.server.application.commands.restart_server import (
    RestartServerCommand,
    RestartServerHandler,
)
from app.modules.server.application.commands.start_server import (
    StartServerCommand,
    StartServerHandler,
    _evaluate_main_forward_sync,
)
from app.modules.server.infrastructure.providers.base import ServerRuntimeStatus
from tests.versioning.test_merge import (
    SERVER_ID,
    _commit_file,
    advanced_http_env,
)

POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only git/worktree test")

__all__ = ["advanced_http_env"]


def _main_sha() -> str:
    layout = ensure_host_state_layout()
    repo_git = layout.repo_dir(SERVER_ID) / "repo.git"
    return (
        subprocess.run(
            ["git", "--git-dir", str(repo_git), "rev-parse", "refs/heads/main"],
            capture_output=True,
            text=True,
            check=True,
        )
        .stdout.strip()
    )


def _write_marker(root: Path, sha: str) -> None:
    (root / ".onx-complete.json").write_text(
        json.dumps({"target_main_sha": sha}), encoding="utf-8"
    )


def _advance_main(root: Path, content: str = "enabled: false\n") -> str:
    main_wt = root / ".onx" / "worktrees" / "main"
    assert main_wt.is_dir()
    _commit_file(main_wt, "config/app.yml", content, "main config change")
    head_sha = (
        subprocess.run(
            ["git", "-C", str(main_wt), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
        .stdout.strip()
    )
    if head_sha != _main_sha():
        layout = ensure_host_state_layout()
        repo_git = layout.repo_dir(SERVER_ID) / "repo.git"
        subprocess.run(
            ["git", "--git-dir", str(repo_git), "update-ref", "refs/heads/main", head_sha],
            capture_output=True,
            text=True,
            check=True,
        )
    return _main_sha()


class _FakeProvider:
    def __init__(self) -> None:
        self.started = False
        self.start_calls = 0
        self.configs: list[dict[str, Any]] = []

    async def status(self, handle: Any) -> ServerRuntimeStatus:  # noqa: ARG002
        return ServerRuntimeStatus.RUNNING if self.started else ServerRuntimeStatus.STOPPED

    async def prepare_environment(self, **kwargs: Any) -> None:
        self.configs.append(dict(kwargs.get("config") or {}))

    async def start(self, **kwargs: Any) -> Any:
        _ = kwargs
        self.start_calls += 1
        self.started = True
        return SimpleNamespace(
            pid=4242,
            port=29965,
            address="127.0.0.1",
            metadata={"container_id": "f" * 64},
            start_time="2026-01-01T00:00:00Z",
        )

    async def collect_diagnostics(self, handle: Any) -> Any:  # noqa: ARG002
        return SimpleNamespace(failure_reason=None, last_log_lines=[])


class _RecordingRefreshService:
    """Fake live refresh that applies the merged config like the real swap."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.requests: list[Any] = []

    async def refresh(self, request: Any) -> Any:
        self.requests.append(request)
        (self.root / "config" / "app.yml").write_text("enabled: false\n", encoding="utf-8")
        _write_marker(self.root, str(request.target_main_sha))
        async with database.session_factory() as session:
            from app.modules.server.infrastructure.models import ServerModel

            row = await session.get(ServerModel, SERVER_ID)
            assert row is not None
            row.minecraft_version = "1.21.1"
            await session.commit()
        return SimpleNamespace(journal_id="journal-test", rolled_back=False)


def _patch_start_environment(
    monkeypatch: pytest.MonkeyPatch, root: Path
) -> _RecordingRefreshService:
    fake_refresh = _RecordingRefreshService(root)

    async def _build_service_redirect(server_id: str, event_bus: EventBus) -> Any:
        _ = (server_id, event_bus)
        return fake_refresh

    monkeypatch.setattr(
        "app.modules.server.application.commands.start_server"
        "._build_refresh_service_for_start_sync",
        _build_service_redirect,
    )
    monkeypatch.setattr(
        "app.modules.server.application.commands.start_server._port_is_listening",
        lambda _port: False,
    )
    monkeypatch.setattr(
        "app.modules.server.application.commands.start_server.check_startup_readiness",
        AsyncMock(return_value=SimpleNamespace(allowed=True, reasons=[], warnings=[])),
    )
    monkeypatch.setattr(
        "app.modules.server.application.supervisor.RuntimeSupervisor.start_for",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(
        "app.modules.server.application.supervisor.RuntimeSupervisor.stop_for",
        AsyncMock(),
    )
    return fake_refresh


def test_server_startup_timeout_defaults_to_600_seconds() -> None:
    from app.core.config import AppSettings
    from app.core.settings_store import LiveSettings, get_ui_setting_defaults
    from app.modules.server.application.supervisor import RuntimeSupervisor

    # Field defaults (not instances) keep this independent of process env.
    assert AppSettings.model_fields["server_startup_timeout_seconds"].default == 600
    assert LiveSettings().server_startup_timeout_seconds == 600
    assert get_ui_setting_defaults()["server_startup_timeout_seconds"] == 600
    assert (
        inspect.signature(RuntimeSupervisor.__init__).parameters["startup_timeout"].default
        == 600.0
    )
    assert (
        inspect.signature(RuntimeSupervisor.start_for).parameters["startup_timeout"].default
        == 600.0
    )


@POSIX_ONLY
@pytest.mark.asyncio
async def test_evaluate_main_forward_sync_decisions(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
) -> None:
    _client, root, _feat_wt, _header = advanced_http_env
    initial_sha = _main_sha()
    _write_marker(root, initial_sha)

    current = await _evaluate_main_forward_sync(SERVER_ID, root)
    assert current.action == "current"

    new_sha = _advance_main(root)
    assert new_sha != initial_sha
    clean = await _evaluate_main_forward_sync(SERVER_ID, root)
    assert clean.action == "sync"
    assert clean.deployed_sha == initial_sha
    assert clean.main_sha == new_sha

    (root / "config" / "app.yml").write_text("enabled: local\n", encoding="utf-8")
    conflict = await _evaluate_main_forward_sync(SERVER_ID, root)
    assert conflict.action == "conflict"
    assert "config/app.yml" in conflict.conflicting_paths


@POSIX_ONLY
@pytest.mark.asyncio
async def test_evaluate_preserves_rolled_back_and_non_ancestor_trees(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
) -> None:
    _client, root, _feat_wt, _header = advanced_http_env
    initial_sha = _main_sha()
    _advance_main(root)

    _write_marker(root, "f" * 40)
    diverged = await _evaluate_main_forward_sync(SERVER_ID, root)
    assert diverged.action == "diverged"

    layout = ensure_host_state_layout()
    from app.modules.versioning.infrastructure.refresh_journal import (
        RefreshJournalRepository,
    )

    repo = RefreshJournalRepository(layout)
    record = await repo.create(
        server_id=SERVER_ID,
        fencing_token=1,
        live_path=str(root),
        staging_path=f"{root}-staging",
        previous_path=f"{root}-previous",
        phase="QUIESCING",
        previous_main_sha=initial_sha,
        target_main_sha=_main_sha(),
    )
    await repo.transition(record.journal_id, fencing_token=1, phase="ROLLED_BACK")

    _write_marker(root, initial_sha)
    rolled_back = await _evaluate_main_forward_sync(SERVER_ID, root)
    assert rolled_back.action == "diverged"


@POSIX_ONLY
@pytest.mark.asyncio
async def test_start_applies_clean_forward_merge_before_spawn(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client, root, _feat_wt, _header = advanced_http_env
    initial_sha = _main_sha()
    _write_marker(root, initial_sha)
    new_sha = _advance_main(root)
    fake_refresh = _patch_start_environment(monkeypatch, root)
    provider = _FakeProvider()

    result = await StartServerHandler(EventBus(), provider=provider).handle(
        StartServerCommand(server_id=SERVER_ID)
    )

    assert result.success is True, result.error
    assert len(fake_refresh.requests) == 1
    request = fake_refresh.requests[0]
    assert request.target_main_sha == new_sha
    assert request.previous_main_sha == initial_sha
    assert request.run_health_gate is False
    assert provider.start_calls == 1
    assert provider.configs and provider.configs[0]["minecraft_version"] == "1.21.1"
    assert (root / "config" / "app.yml").read_text(encoding="utf-8") == "enabled: false\n"


@POSIX_ONLY
@pytest.mark.asyncio
async def test_start_fails_on_live_edit_conflict_without_overwriting(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client, root, _feat_wt, _header = advanced_http_env
    initial_sha = _main_sha()
    _write_marker(root, initial_sha)
    _advance_main(root)
    (root / "config" / "app.yml").write_text("enabled: local\n", encoding="utf-8")
    fake_refresh = _patch_start_environment(monkeypatch, root)
    provider = _FakeProvider()

    result = await StartServerHandler(EventBus(), provider=provider).handle(
        StartServerCommand(server_id=SERVER_ID)
    )

    assert result.success is False
    assert result.error_code == "LIVE_SYNC_CONFLICT"
    assert "Live files conflict with main. Resolve conflicts before starting." in (
        result.error or ""
    )
    assert "Apply Changes" not in (result.error or "")
    assert result.details is not None
    assert result.details["main_sha"] == _main_sha()
    assert result.details["deployed_sha"] == initial_sha
    assert "config/app.yml" in result.details["conflicting_files"]
    assert result.details["preview_id"]
    assert fake_refresh.requests == []
    assert provider.start_calls == 0
    assert (root / "config" / "app.yml").read_text(encoding="utf-8") == "enabled: local\n"

    async with database.session_factory() as session:
        from app.modules.server.infrastructure.models import ServerModel

        row = await session.get(ServerModel, SERVER_ID)
        assert row is not None
        assert str(row.status).lower() == "stopped"


@POSIX_ONLY
@pytest.mark.asyncio
async def test_start_on_last_commit_query_bool_propagated_to_start_and_restart(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _root, _feat_wt, header = advanced_http_env
    sent: list[Any] = []

    async def _capture(self_: CommandBus, command: Any) -> CommandResult:
        _ = self_
        sent.append(command)
        return CommandResult(
            success=True, data={"server_id": SERVER_ID, "status": "running"}
        )

    monkeypatch.setattr(CommandBus, "send", _capture)

    start_true = await client.post(
        f"/api/v1/servers/{SERVER_ID}/start?start_on_last_commit=true",
        headers=header,
    )
    assert start_true.status_code == 200, start_true.text
    start_default = await client.post(
        f"/api/v1/servers/{SERVER_ID}/start",
        headers=header,
    )
    assert start_default.status_code == 200, start_default.text
    restart_true = await client.post(
        f"/api/v1/servers/{SERVER_ID}/restart?start_on_last_commit=true",
        headers=header,
    )
    assert restart_true.status_code == 200, restart_true.text
    restart_false = await client.post(
        f"/api/v1/servers/{SERVER_ID}/restart?start_on_last_commit=false",
        headers=header,
    )
    assert restart_false.status_code == 200, restart_false.text

    assert [type(command) for command in sent] == [
        StartServerCommand,
        StartServerCommand,
        RestartServerCommand,
        RestartServerCommand,
    ]
    assert [command.start_on_last_commit for command in sent] == [True, False, True, False]
    assert all(command.server_id == SERVER_ID for command in sent)


@POSIX_ONLY
@pytest.mark.asyncio
async def test_start_on_last_commit_still_blocks_on_live_edit_conflict(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # start_on_last_commit skips only the dirty-main guard; the live-file
    # conflict guard must still fail closed before any spawn.
    _client, root, _feat_wt, _header = advanced_http_env
    initial_sha = _main_sha()
    _write_marker(root, initial_sha)
    _advance_main(root)
    (root / "config" / "app.yml").write_text("enabled: local\n", encoding="utf-8")
    fake_refresh = _patch_start_environment(monkeypatch, root)
    provider = _FakeProvider()

    result = await StartServerHandler(EventBus(), provider=provider).handle(
        StartServerCommand(server_id=SERVER_ID, start_on_last_commit=True)
    )

    assert result.success is False
    assert result.error_code == "LIVE_SYNC_CONFLICT"
    assert fake_refresh.requests == []
    assert provider.start_calls == 0
    assert (root / "config" / "app.yml").read_text(encoding="utf-8") == "enabled: local\n"


@POSIX_ONLY
@pytest.mark.asyncio
async def test_start_fails_closed_when_forward_sync_errors_unexpectedly(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client, root, _feat_wt, _header = advanced_http_env
    initial_sha = _main_sha()
    _write_marker(root, initial_sha)
    _advance_main(root)
    _patch_start_environment(monkeypatch, root)
    provider = _FakeProvider()

    async def _boom(**_kwargs: Any) -> None:
        raise RuntimeError("sync exploded")

    monkeypatch.setattr(
        "app.modules.server.application.commands.start_server._run_main_forward_sync",
        _boom,
    )

    result = await StartServerHandler(EventBus(), provider=provider).handle(
        StartServerCommand(server_id=SERVER_ID)
    )

    assert result.success is False
    assert result.error_code == "LIVE_SYNC_FAILED"
    assert provider.start_calls == 0
    assert result.details is not None
    assert result.details["main_sha"] == _main_sha()
    assert result.details["deployed_sha"] == initial_sha

    async with database.session_factory() as session:
        from app.modules.server.infrastructure.models import ServerModel

        row = await session.get(ServerModel, SERVER_ID)
        assert row is not None
        assert str(row.status).lower() == "stopped"


@POSIX_ONLY
@pytest.mark.asyncio
async def test_refresh_state_reports_main_sync_state(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
) -> None:
    client, root, _feat_wt, header = advanced_http_env
    initial_sha = _main_sha()
    _write_marker(root, initial_sha)

    current = await client.get(
        f"/api/v1/servers/{SERVER_ID}/versioning/refresh", headers=header
    )
    assert current.status_code == 200, current.text
    assert current.json()["main_sync_state"] == "current"

    _advance_main(root)
    sync = await client.get(f"/api/v1/servers/{SERVER_ID}/versioning/refresh", headers=header)
    assert sync.status_code == 200, sync.text
    assert sync.json()["main_sync_state"] == "sync"

    (root / "config" / "app.yml").write_text("enabled: local\n", encoding="utf-8")
    conflict = await client.get(
        f"/api/v1/servers/{SERVER_ID}/versioning/refresh", headers=header
    )
    assert conflict.status_code == 200, conflict.text
    assert conflict.json()["main_sync_state"] == "conflict"

    (root / "config" / "app.yml").write_text("enabled: true\n", encoding="utf-8")
    _write_marker(root, "f" * 40)
    diverged = await client.get(
        f"/api/v1/servers/{SERVER_ID}/versioning/refresh", headers=header
    )
    assert diverged.status_code == 200, diverged.text
    assert diverged.json()["main_sync_state"] == "diverged"


@POSIX_ONLY
@pytest.mark.asyncio
async def test_restart_also_applies_clean_forward_merge(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client, root, _feat_wt, _header = advanced_http_env
    initial_sha = _main_sha()
    _write_marker(root, initial_sha)
    _advance_main(root)
    fake_refresh = _patch_start_environment(monkeypatch, root)
    provider = _FakeProvider()
    monkeypatch.setattr(
        "app.modules.server.infrastructure.providers.provider_factory.get",
        lambda _name: provider,
    )

    class _StopOk:
        def __init__(self, _bus: EventBus) -> None:
            pass

        async def handle(self, _command: Any) -> CommandResult:
            return CommandResult(
                success=True, data={"server_id": SERVER_ID, "stop_confirmed": True}
            )

    monkeypatch.setattr(
        "app.modules.server.application.commands.restart_server.StopServerHandler",
        _StopOk,
    )

    result = await RestartServerHandler(EventBus()).handle(
        __import__(
            "app.modules.server.application.commands.restart_server",
            fromlist=["RestartServerCommand"],
        ).RestartServerCommand(server_id=SERVER_ID)
    )

    assert result.success is True, result.error
    assert len(fake_refresh.requests) == 1
    assert provider.start_calls == 1


@POSIX_ONLY
@pytest.mark.asyncio
async def test_standalone_merge_and_create_branch_create_tracked_operations(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
) -> None:
    client, root, feat_wt, header = advanced_http_env

    created = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/branches",
        json={"name": "tracked-branch"},
        headers=header,
    )
    assert created.status_code == 201, created.text
    assert created.json().get("operation_id")

    _commit_file(feat_wt, "tracked.txt", "tracked\n", "tracked change")
    merged = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits/merge",
        json={
            "target_branch_name": "main",
            "source_branch_name": "feat",
            "message": "merge tracked branch",
        },
        headers=header,
    )
    assert merged.status_code in (200, 201), merged.text
    assert merged.json().get("merge_operation_id")

    assert database.session_factory is not None
    async with database.session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(OperationModel).where(OperationModel.target_id == SERVER_ID)
                )
            )
            .scalars()
            .all()
        )
    by_type: dict[str, list[Any]] = {}
    for row in rows:
        by_type.setdefault(str(row.type), []).append(row)
    assert len(by_type.get("CREATE_BRANCH", [])) == 1
    assert by_type["CREATE_BRANCH"][0].metadata_json.get("kind") == "create_branch"
    assert str(by_type["CREATE_BRANCH"][0].status) == "COMPLETED"
    assert len(by_type.get("MERGE_BRANCH", [])) == 1
    assert by_type["MERGE_BRANCH"][0].metadata_json.get("kind") == "merge_branch"
    assert str(by_type["MERGE_BRANCH"][0].status) == "COMPLETED"


@POSIX_ONLY
@pytest.mark.asyncio
async def test_internal_merge_command_creates_no_merge_operation(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
) -> None:
    _client, _root, feat_wt, _header = advanced_http_env
    _commit_file(feat_wt, "internal.txt", "internal\n", "internal change")

    from app.api.deps import get_command_bus
    from app.modules.versioning.application.commands.merge_commits import (
        MergeCommitsCommand,
    )

    command_bus = await get_command_bus()
    result = await command_bus.send(
        MergeCommitsCommand(
            server_id=SERVER_ID,
            target_branch_name="main",
            parent_commit_ids=["main", "feat"],
            message="internal merge",
            author_id="system",
        )
    )
    assert result.success is True, result.error

    assert database.session_factory is not None
    async with database.session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(OperationModel).where(OperationModel.type == "MERGE_BRANCH")
                )
            )
            .scalars()
            .all()
        )
    assert rows == []


@pytest.mark.asyncio
async def test_power_commands_create_tracked_operations() -> None:
    from app.api.v1.routers.servers import _send_tracked_power_command
    from app.modules.operations.domain.enums import OperationType

    class _OkBus:
        async def send(self, _command: Any) -> CommandResult:
            return CommandResult(success=True, data={"server_id": SERVER_ID, "status": "running"})

    data = await _send_tracked_power_command(
        EventBus(),
        op_type=OperationType.START_SERVER.value,
        server_id=SERVER_ID,
        actor_id="tester",
        timeout_seconds=600,
        command=SimpleNamespace(server_id=SERVER_ID),
        command_bus=_OkBus(),  # type: ignore[arg-type]
    )
    assert data["operation_id"]

    class _FailBus:
        async def send(self, _command: Any) -> CommandResult:
            return CommandResult(success=False, error="boom", error_code="BOOM")

    with pytest.raises(MCSError):
        await _send_tracked_power_command(
            EventBus(),
            op_type=OperationType.STOP_SERVER.value,
            server_id=SERVER_ID,
            actor_id="tester",
            timeout_seconds=600,
            command=SimpleNamespace(server_id=SERVER_ID),
            command_bus=_FailBus(),  # type: ignore[arg-type]
        )

    assert database.session_factory is not None
    async with database.session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(OperationModel).where(OperationModel.target_id == SERVER_ID)
                )
            )
            .scalars()
            .all()
        )
    by_type = {str(row.type): row for row in rows}
    assert str(by_type["START_SERVER"].status) == "COMPLETED"
    assert by_type["START_SERVER"].metadata_json.get("kind") == "start_server"
    assert str(by_type["STOP_SERVER"].status) == "FAILED"


# --- Journal-boot exemption and addon-prune / settings reload on start ---


def _patch_noop_pending_consumers(monkeypatch: pytest.MonkeyPatch, restored: str | None) -> None:
    monkeypatch.setattr(
        "app.modules.server.application.commands.start_server.consume_pending_restore",
        AsyncMock(return_value=restored),
    )
    monkeypatch.setattr(
        "app.modules.server.application.commands.start_server"
        ".consume_pending_plugin_deletions",
        AsyncMock(return_value=None),
    )


def _patch_addon_sync_recorder(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    calls: list[bool] = []

    def _record(_server: Any, *, force_prune: bool = False) -> None:
        calls.append(force_prune)

    monkeypatch.setattr(
        "app.modules.plugin.application.branch_plugins"
        ".sync_main_lockfile_addons_to_server_root",
        _record,
    )
    return calls


@POSIX_ONLY
@pytest.mark.asyncio
async def test_start_with_allow_journal_skips_forward_sync_and_auto_merge(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client, root, _feat_wt, _header = advanced_http_env
    _write_marker(root, _main_sha())
    fake_refresh = _patch_start_environment(monkeypatch, root)
    _patch_noop_pending_consumers(monkeypatch, restored=None)
    counts = {"evaluate": 0, "run": 0, "merge": 0}

    async def _evaluate(*_args: Any, **_kwargs: Any) -> Any:
        counts["evaluate"] += 1
        raise AssertionError("forward-sync evaluation must be skipped for journal boot")

    async def _run(**_kwargs: Any) -> None:
        counts["run"] += 1

    async def _merge(*_args: Any, **_kwargs: Any) -> bool:
        counts["merge"] += 1
        return True

    monkeypatch.setattr(
        "app.modules.server.application.commands.start_server._evaluate_main_forward_sync",
        _evaluate,
    )
    monkeypatch.setattr(
        "app.modules.server.application.commands.start_server._run_main_forward_sync",
        _run,
    )
    monkeypatch.setattr(
        "app.modules.server.application.branch_settings"
        ".auto_merge_pending_settings_on_restart",
        _merge,
    )
    prune_calls = _patch_addon_sync_recorder(monkeypatch)
    provider = _FakeProvider()

    result = await StartServerHandler(EventBus(), provider=provider).handle(
        StartServerCommand(server_id=SERVER_ID, allow_journal_id="journal-own")
    )

    assert result.success is True, result.error
    assert provider.start_calls == 1
    assert counts == {"evaluate": 0, "run": 0, "merge": 0}
    assert fake_refresh.requests == []
    assert prune_calls == []


@POSIX_ONLY
@pytest.mark.asyncio
async def test_start_after_pending_restore_preserves_plugins_without_prune(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.server.application.commands.start_server import _MainForwardSyncDecision

    _client, root, _feat_wt, _header = advanced_http_env
    fake_refresh = _patch_start_environment(monkeypatch, root)
    _patch_noop_pending_consumers(monkeypatch, restored="bak-deferred-1")
    decision = _MainForwardSyncDecision(
        "current", deployed_sha="a" * 40, main_sha="a" * 40
    )

    async def _evaluate(*_args: Any, **_kwargs: Any) -> Any:
        return decision

    monkeypatch.setattr(
        "app.modules.server.application.commands.start_server._evaluate_main_forward_sync",
        _evaluate,
    )
    monkeypatch.setattr(
        "app.modules.server.application.branch_settings"
        ".auto_merge_pending_settings_on_restart",
        AsyncMock(return_value=False),
    )
    prune_calls = _patch_addon_sync_recorder(monkeypatch)
    provider = _FakeProvider()

    result = await StartServerHandler(EventBus(), provider=provider).handle(
        StartServerCommand(server_id=SERVER_ID)
    )

    assert result.success is True, result.error
    assert provider.start_calls == 1
    assert fake_refresh.requests == []
    assert prune_calls == [False]


@POSIX_ONLY
@pytest.mark.asyncio
async def test_start_with_missing_deployed_sha_preserves_plugins_without_prune(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.server.application.commands.start_server import _MainForwardSyncDecision

    _client, root, _feat_wt, _header = advanced_http_env
    _patch_start_environment(monkeypatch, root)
    _patch_noop_pending_consumers(monkeypatch, restored=None)
    decision = _MainForwardSyncDecision("current", deployed_sha=None, main_sha="b" * 40)

    async def _evaluate(*_args: Any, **_kwargs: Any) -> Any:
        return decision

    monkeypatch.setattr(
        "app.modules.server.application.commands.start_server._evaluate_main_forward_sync",
        _evaluate,
    )
    monkeypatch.setattr(
        "app.modules.server.application.branch_settings"
        ".auto_merge_pending_settings_on_restart",
        AsyncMock(return_value=False),
    )
    prune_calls = _patch_addon_sync_recorder(monkeypatch)
    provider = _FakeProvider()

    result = await StartServerHandler(EventBus(), provider=provider).handle(
        StartServerCommand(server_id=SERVER_ID)
    )

    assert result.success is True, result.error
    assert provider.start_calls == 1
    assert prune_calls == [False]


@POSIX_ONLY
@pytest.mark.asyncio
async def test_applied_settings_reload_current_runtime_on_non_sync_start(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.server.application.commands.start_server import _MainForwardSyncDecision
    from app.modules.server.infrastructure.models import ServerModel

    _client, root, _feat_wt, _header = advanced_http_env
    _patch_start_environment(monkeypatch, root)
    _patch_noop_pending_consumers(monkeypatch, restored=None)
    decision = _MainForwardSyncDecision(
        "current", deployed_sha="a" * 40, main_sha="a" * 40
    )

    async def _evaluate(*_args: Any, **_kwargs: Any) -> Any:
        return decision

    async def _merge(sid: str, event_bus: Any = None) -> bool:
        _ = event_bus
        async with database.session_factory() as session:
            row = await session.get(ServerModel, sid)
            assert row is not None
            row.port = 31001
            row.memory_min_mb = 512
            row.memory_max_mb = 4096
            row.cpu_cores = 3
            row.java_args = "-Xms512M -Xmx4096M"
            await session.commit()
        return True

    monkeypatch.setattr(
        "app.modules.server.application.commands.start_server._evaluate_main_forward_sync",
        _evaluate,
    )
    monkeypatch.setattr(
        "app.modules.server.application.branch_settings"
        ".auto_merge_pending_settings_on_restart",
        _merge,
    )
    prune_calls = _patch_addon_sync_recorder(monkeypatch)
    provider = _FakeProvider()

    result = await StartServerHandler(EventBus(), provider=provider).handle(
        StartServerCommand(server_id=SERVER_ID)
    )

    assert result.success is True, result.error
    assert provider.start_calls == 1
    config = provider.configs[-1]
    assert config["port"] == 31001
    assert config["memory_min_mb"] == 512
    assert config["memory_max_mb"] == 4096
    assert config["cpu_cores"] == 3
    assert config["java_args"] == ["-Xms512M", "-Xmx4096M"]
    # A plain non-sync start with a deployed sha still prunes as before.
    assert prune_calls == [True]
