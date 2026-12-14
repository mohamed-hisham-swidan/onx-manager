"""Unprotected-main lifecycle, forward restore commits, and dirty-main handling."""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.core.event_bus import EventBus
from app.core.exceptions import BranchProtectedError
from app.core.host_state import ensure_host_state_layout
from app.core.persistence.db import database
from app.modules.plugin.application.branch_plugins import upload_branch_addon
from app.modules.server.application.commands.restart_server import (
    RestartServerCommand,
    RestartServerHandler,
)
from app.modules.server.application.commands.start_server import (
    StartServerCommand,
    StartServerHandler,
    _evaluate_main_forward_sync,
)
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import ServerId
from app.modules.versioning.application.queries.get_branch_files_root import (
    GetBranchFilesRootHandler,
    GetBranchFilesRootQuery,
)
from app.modules.versioning.domain.lockfile import (
    LecRef,
    LoaderRef,
    LockfileV21,
    dump_lockfile,
)
from app.modules.versioning.infrastructure.git_branches import GitBranchService
from app.modules.versioning.infrastructure.git_repository import GitRepositoryService
from app.modules.versioning.infrastructure.lec_store import LecStore
from app.modules.versioning.infrastructure.models import ServerBranchModel
from tests.versioning.test_branches import _make_jar_bytes
from tests.versioning.test_merge import (
    SERVER_ID,
    _commit_file,
    _lockfile_bytes,
    _make_layout,
    _wt_git,
    advanced_http_env,
)
from tests.versioning.test_refresh_rollback import (
    _FakeBackupService,
    _FakeExporter,
    _FakeRuntime,
    _live_request,
    _live_service,
    _populate_live_minimal,
    refresh_env,
)
from tests.versioning.test_start_auto_sync_and_operations import (
    _FakeProvider,
    _main_sha,
    _patch_start_environment,
    _write_marker,
)

POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only git/worktree test")

__all__ = ["advanced_http_env", "refresh_env"]


def _main_wt(root: Path) -> Path:
    return root / ".onx" / "worktrees" / "main"


async def _seed_main_branch(*, is_protected: bool) -> None:
    async with database.session_factory() as session:
        existing = await session.get(ServerBranchModel, f"branch-main-{SERVER_ID}")
        if existing is not None:
            existing.is_protected = is_protected
        else:
            session.add(
                ServerBranchModel(
                    id=f"branch-main-{SERVER_ID}",
                    server_id=SERVER_ID,
                    name="main",
                    status="active",
                    is_protected=is_protected,
                    head_commit_id=_main_sha(),
                )
            )
        await session.commit()


async def _set_main_protected(client: Any, header: dict[str, str], *, protected: bool) -> Any:
    base = f"/api/v1/servers/{SERVER_ID}/versioning/branches/main/protection"
    if protected:
        return await client.put(base, json={"policy": {}}, headers=header)
    return await client.delete(base, headers=header)


@POSIX_ONLY
@pytest.mark.asyncio
async def test_unprotected_main_direct_workflows_and_protection_toggle(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
) -> None:
    client, root, _feat_wt, header = advanced_http_env
    layout = ensure_host_state_layout()
    await _seed_main_branch(is_protected=False)
    main_wt = _main_wt(root)

    branches = (
        await client.get(f"/api/v1/servers/{SERVER_ID}/versioning/branches", headers=header)
    ).json()
    by_name = {b["name"]: b for b in branches}
    assert by_name["main"]["is_protected"] is False

    files_root = await GetBranchFilesRootHandler().handle(
        GetBranchFilesRootQuery(server_id=SERVER_ID, branch="main")
    )
    assert files_root is not None and files_root.read_only is False

    # Installing a plugin directly on unprotected main succeeds.
    async with database.session_factory() as session:
        server_domain = await SQLServerRepository(session).get(ServerId(SERVER_ID))
    assert server_domain is not None
    upload_res = await upload_branch_addon(
        server=server_domain,
        branch_name="main",
        filename="DirectPlugin.jar",
        file_content=_make_jar_bytes("DirectPlugin"),
        layout=layout,
    )
    assert upload_res["filename"] == "DirectPlugin.jar"

    # Committing directly on unprotected main succeeds.
    commit_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits",
        json={"message": "Direct main commit", "branch_name": "main"},
        headers=header,
    )
    assert commit_res.status_code == 201, commit_res.text
    direct_head = _main_sha()
    assert (main_wt / "config" / "app.yml").is_file()

    # Saving settings goes straight to main: no settings branch is created.
    settings_res = await client.patch(
        f"/api/v1/servers/{SERVER_ID}?branch=main",
        json={"properties": {"motd": "DirectMainMotd"}},
        headers=header,
    )
    assert settings_res.status_code == 200, settings_res.text
    branches2 = (
        await client.get(f"/api/v1/servers/{SERVER_ID}/versioning/branches", headers=header)
    ).json()
    assert not any(b["name"].startswith("settings/") for b in branches2)
    assert "motd=DirectMainMotd" in (main_wt / "server.properties").read_text(encoding="utf-8")
    assert _main_sha() != direct_head
    detail = (await client.get(f"/api/v1/servers/{SERVER_ID}", headers=header)).json()
    assert detail["pending_settings_branch"] is None

    # Toggling protection back on re-enables every block.
    put_res = await _set_main_protected(client, header, protected=True)
    assert put_res.status_code == 200 and put_res.json()["is_protected"] is True

    files_root = await GetBranchFilesRootHandler().handle(
        GetBranchFilesRootQuery(server_id=SERVER_ID, branch="main")
    )
    assert files_root is not None and files_root.read_only is True

    (main_wt / "config" / "app.yml").write_text("enabled: blocked\n", encoding="utf-8")
    blocked_commit = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits",
        json={"message": "Blocked main commit", "branch_name": "main"},
        headers=header,
    )
    assert blocked_commit.status_code == 409, blocked_commit.text
    _wt_git(main_wt, "checkout", "--", "config/app.yml")

    with pytest.raises(BranchProtectedError):
        await upload_branch_addon(
            server=server_domain,
            branch_name="main",
            filename="BlockedPlugin.jar",
            file_content=_make_jar_bytes("BlockedPlugin"),
            layout=layout,
        )

    queued = await client.patch(
        f"/api/v1/servers/{SERVER_ID}?branch=main",
        json={"properties": {"motd": "QueuedWhileProtected"}},
        headers=header,
    )
    assert queued.status_code == 200, queued.text
    pending = (await client.get(f"/api/v1/servers/{SERVER_ID}", headers=header)).json()[
        "pending_settings_branch"
    ]
    assert pending is not None and pending["branch_name"].startswith("settings/")

    # Deleting or archiving main stays blocked regardless of protection.
    delete_res = await client.delete(
        f"/api/v1/servers/{SERVER_ID}/versioning/branches/main?force=true", headers=header
    )
    assert delete_res.status_code == 409, delete_res.text
    archive_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/branches/main/archive", json={}, headers=header
    )
    assert archive_res.status_code == 409, archive_res.text

    del_res = await _set_main_protected(client, header, protected=False)
    assert del_res.status_code == 200 and del_res.json()["is_protected"] is False
    branches3 = (
        await client.get(f"/api/v1/servers/{SERVER_ID}/versioning/branches", headers=header)
    ).json()
    assert any(b["name"] == "main" for b in branches3)


@POSIX_ONLY
@pytest.mark.asyncio
async def test_forward_restore_without_apply_then_start_syncs_restore(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, root, _feat_wt, header = advanced_http_env
    await _seed_main_branch(is_protected=False)
    main_wt = _main_wt(root)
    ancestor_sha = _main_sha()
    head_b = _commit_file(main_wt, "config/app.yml", "enabled: false\n", "Main B")
    (root / "config" / "app.yml").write_text("enabled: false\n", encoding="utf-8")
    _write_marker(root, head_b)

    payload = {
        "target_main_sha": ancestor_sha,
        "apply_to_live": False,
    }
    res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/refresh", json=payload, headers=header
    )
    assert res.status_code == 200, res.text
    body = res.json()
    restore_sha = body["commit_sha"]
    assert body["status"] == "ok"
    assert body["target_main_sha"] == restore_sha
    assert body["applied_to_live"] is False
    assert restore_sha not in (ancestor_sha, head_b)
    assert _main_sha() == restore_sha

    # R carries ancestor A's tree with main head as its only parent.
    restored_config = _wt_git(main_wt, "show", f"{restore_sha}:config/app.yml").stdout
    assert restored_config == "enabled: true\n"
    parents = _wt_git(main_wt, "rev-parse", f"{restore_sha}^").stdout.strip()
    assert parents == head_b

    # Live tree was not touched.
    assert (root / "config" / "app.yml").read_text(encoding="utf-8") == "enabled: false\n"

    history = (
        await client.get(
            f"/api/v1/servers/{SERVER_ID}/versioning/branches/main/history", headers=header
        )
    ).json()
    assert history[0]["id"] == restore_sha
    assert history[0]["restored_from_sha"] == ancestor_sha

    # The next Start syncs R to live and never undoes the restore.
    _patch_start_environment(monkeypatch, root)
    start_result = await StartServerHandler(EventBus(), provider=_FakeProvider()).handle(
        StartServerCommand(server_id=SERVER_ID)
    )
    assert start_result.success is True, start_result.error
    marker = __import__("json").loads((root / ".onx-complete.json").read_text(encoding="utf-8"))
    assert marker["target_main_sha"] == restore_sha
    assert _main_sha() == restore_sha


@POSIX_ONLY
@pytest.mark.asyncio
async def test_forward_restore_dirty_main_and_missing_cache_fail_closed(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
) -> None:
    client, root, _feat_wt, header = advanced_http_env
    await _seed_main_branch(is_protected=False)
    main_wt = _main_wt(root)
    ancestor_sha = _main_sha()
    head_b = _commit_file(main_wt, "config/app.yml", "enabled: false\n", "Main B")

    payload = {
        "edit_selection": {"preview_id": "a" * 64, "choices": {}},
        "target_main_sha": ancestor_sha,
        "apply_to_live": False,
    }
    (main_wt / "config" / "app.yml").write_text("enabled: dirty\n", encoding="utf-8")
    dirty_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/refresh", json=payload, headers=header
    )
    assert dirty_res.status_code == 409, dirty_res.text
    assert _main_sha() == head_b
    _wt_git(main_wt, "checkout", "--", "config/app.yml")

    # A target whose lockfile references missing CAS blobs is refused before
    # the main ref moves.
    cache_target = _commit_file(
        main_wt,
        "onx-jars.lock.json",
        _lockfile_bytes().decode("utf-8"),
        "Lockfile with missing blob",
    )
    head_d = _commit_file(main_wt, "config/app.yml", "enabled: d\n", "Main D")
    missing_payload = dict(payload, target_main_sha=cache_target)
    missing_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/refresh",
        json=missing_payload,
        headers=header,
    )
    assert missing_res.status_code == 409, missing_res.text
    assert _main_sha() == head_d


@POSIX_ONLY
@pytest.mark.asyncio
async def test_refresh_state_reports_dirty_main(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
) -> None:
    client, root, _feat_wt, header = advanced_http_env
    await _seed_main_branch(is_protected=False)
    _write_marker(root, _main_sha())
    (_main_wt(root) / "config" / "app.yml").write_text("enabled: dirty\n", encoding="utf-8")

    res = await client.get(f"/api/v1/servers/{SERVER_ID}/versioning/refresh", headers=header)
    assert res.status_code == 200, res.text
    assert res.json()["main_sync_state"] == "dirty_main"


@POSIX_ONLY
def test_edit_preview_binds_to_tree_so_forward_restore_commit_resolves(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
) -> None:
    from app.modules.versioning.application.edit_preview import EditSelection, build_edit_preview

    _client, root, _feat_wt, _header = advanced_http_env
    layout = ensure_host_state_layout()
    main_wt = _main_wt(root)
    ancestor_sha = _main_sha()
    head_b = _commit_file(main_wt, "config/app.yml", "enabled: false\n", "Main B")
    (root / "config" / "app.yml").write_text("enabled: false\n", encoding="utf-8")
    _write_marker(root, head_b)

    restore_sha = _wt_git(
        main_wt,
        "commit-tree",
        f"{ancestor_sha}^{{tree}}",
        "-p",
        head_b,
        "-m",
        "Restore main",
    ).stdout.strip()
    assert restore_sha not in (ancestor_sha, head_b)

    common: dict[str, Any] = {
        "server_id": SERVER_ID,
        "operation": "deploy",
        "root": root,
        "repo": layout.repo_dir(SERVER_ID) / "repo.git",
        "deployed_sha": head_b,
        "host_lock": root / ".onx" / "missing-host-lock.json",
    }
    preview_a = build_edit_preview(saved_sha=ancestor_sha, **common)
    preview_r = build_edit_preview(saved_sha=restore_sha, **common)
    assert preview_a.preview_id == preview_r.preview_id

    choices = {
        entry.path: "saved" for entry in preview_r.entries if entry.action == "conflict"
    }
    resolved = preview_r.resolve(
        EditSelection(preview_id=preview_a.preview_id, choices=choices)  # type: ignore[arg-type]
    )
    assert resolved == choices


@POSIX_ONLY
@pytest.mark.asyncio
@pytest.mark.parametrize("change_config", [False, True])
async def test_resolve_running_deploy_rechecks_only_decisions_on_stop(
    refresh_env: Any, change_config: bool,
) -> None:
    from app.core.exceptions import MCSError
    from app.modules.versioning.application.edit_preview import EditSelection, preview_server_edit
    from tests.versioning.test_refresh_rollback import _sample_lockfile

    env = refresh_env
    live = env.servers_root / "srv-refresh"
    _populate_live_minimal(live)
    metrics = live / "plugins/Veinminer/metrics-server.json"
    metrics.parent.mkdir(parents=True)
    metrics.write_text("{}")
    repo = GitRepositoryService(env.layout).initialize("srv-refresh", live, _sample_lockfile())
    wt = _main_wt(live)
    _commit_file(wt, "plugins/Veinminer/metrics-server.json", '{"old":1}', "Old metrics")
    target = _commit_file(wt, "config/app.yml", "app: saved", "Change app")
    config = live / "config/app.yml"
    config.write_text("app: edited")
    _write_marker(live, repo.main_sha)
    preview = await preview_server_edit(env.layout, "srv-refresh", "deploy", target, root=live)
    assert {row.path for row in preview.entries if row.action == "conflict"} == {"config/app.yml"}

    class ShutdownWrites(_FakeRuntime):
        def stop(self, *, expected_identity: str | None = None) -> bool:
            metrics.write_text('{"now":2}')
            (live / "usercache.json").write_text("[]")
            (live / "world/level.dat").write_text("saved on stop")
            if change_config:
                config.write_text("app: changed again")
            return super().stop(expected_identity=expected_identity)

    runtime = ShutdownWrites(running=True)
    request = dataclasses.replace(
        _live_request(env, previous_sha=repo.main_sha, target_sha=target),
        edit_selection=EditSelection(
            preview_id=preview.preview_id, choices={"config/app.yml": "live"}
        ),
        start_after_apply=True,
    )
    service = _live_service(
        env, runtime=runtime, backup=_FakeBackupService(), exporter=_FakeExporter()
    )
    if change_config:
        with pytest.raises(MCSError) as caught:
            await service.refresh(request)
        assert caught.value.code == "LIVE_SYNC_CONFLICT"
        assert config.read_text() == "app: changed again"
        assert runtime.events == ["stop"]
        return
    result = await service.refresh(request)
    assert result.journal.phase == "COMPLETED"
    assert runtime.running
    assert config.read_text() == "app: edited"
    assert metrics.read_text() == '{"now":2}'
    assert (live / "world/level.dat").read_text() == "saved on stop"
    assert (live / "usercache.json").read_text() == "[]"


@POSIX_ONLY
@pytest.mark.asyncio
async def test_refresh_quiesces_running_server_for_edit_selection_when_starting_after(
    refresh_env: Any,
) -> None:
    from app.core.exceptions import MCSError
    from app.modules.versioning.application.edit_preview import EditSelection

    env = refresh_env
    live = env.servers_root / "srv-refresh"
    _populate_live_minimal(live)
    runtime = _FakeRuntime(running=True)

    request = dataclasses.replace(
        _live_request(env),
        edit_selection=EditSelection(preview_id="0" * 64, choices={}),
        start_after_apply=True,
    )
    with pytest.raises(MCSError) as excinfo:
        await _live_service(
            env,
            runtime=runtime,
            backup=_FakeBackupService(),
            exporter=_FakeExporter(),
        ).refresh(request)

    assert excinfo.value.code == "LIVE_SYNC_CONFLICT"
    assert runtime.events == ["stop"]
    assert runtime.running is False


@POSIX_ONLY
@pytest.mark.asyncio
async def test_refresh_rejects_edit_selection_on_running_server_without_start_after(
    refresh_env: Any,
) -> None:
    from app.core.exceptions import ConflictError
    from app.modules.versioning.application.edit_preview import EditSelection

    env = refresh_env
    live = env.servers_root / "srv-refresh"
    _populate_live_minimal(live)
    runtime = _FakeRuntime(running=True)

    request = dataclasses.replace(
        _live_request(env),
        edit_selection=EditSelection(preview_id="0" * 64, choices={}),
        start_after_apply=False,
    )
    with pytest.raises(ConflictError):
        await _live_service(
            env,
            runtime=runtime,
            backup=_FakeBackupService(),
            exporter=_FakeExporter(),
        ).refresh(request)

    assert runtime.events == []
    assert runtime.running is True


@POSIX_ONLY
@pytest.mark.asyncio
async def test_dirty_main_scan_start_guard_and_move_dirty_from(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, root, _feat_wt, header = advanced_http_env
    await _seed_main_branch(is_protected=False)
    main_wt = _main_wt(root)
    _write_marker(root, _main_sha())

    (main_wt / "config" / "app.yml").write_text("enabled: dirty-main\n", encoding="utf-8")
    (main_wt / "config" / "moved.yml").write_text("moved: true\n", encoding="utf-8")

    scan_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/import-review/scan",
        json={"source": "main"},
        headers=header,
    )
    assert scan_res.status_code == 200, scan_res.text
    scanned = {c["path"] for c in scan_res.json()["changes"]}
    assert "config/app.yml" in scanned

    decision = await _evaluate_main_forward_sync(SERVER_ID, root)
    assert decision.action == "dirty_main"
    assert "config/app.yml" in decision.conflicting_paths

    _patch_start_environment(monkeypatch, root)
    start_result = await StartServerHandler(EventBus(), provider=_FakeProvider()).handle(
        StartServerCommand(server_id=SERVER_ID)
    )
    assert start_result.success is False
    assert start_result.error_code == "LIVE_SYNC_DIRTY_MAIN"
    assert start_result.details is not None
    assert start_result.details["branch"] == "main"
    assert "config/app.yml" in start_result.details["dirty_paths"]

    moved_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/branches",
        json={"name": "moved-work", "move_dirty_from": "main"},
        headers=header,
    )
    assert moved_res.status_code == 201, moved_res.text
    moved_wt = root / ".onx" / "worktrees" / "moved-work"
    assert (moved_wt / "config" / "app.yml").read_text(encoding="utf-8") == "enabled: dirty-main\n"
    assert (moved_wt / "config" / "moved.yml").is_file()

    layout = ensure_host_state_layout()
    assert GitBranchService(layout).has_uncommitted_changes(SERVER_ID, root, "main") is False

    # The same move is refused while main is protected.
    (main_wt / "config" / "app.yml").write_text("enabled: dirty-again\n", encoding="utf-8")
    put_res = await _set_main_protected(client, header, protected=True)
    assert put_res.status_code == 200
    refused = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/branches",
        json={"name": "refused-work", "move_dirty_from": "main"},
        headers=header,
    )
    assert refused.status_code == 409, refused.text
    scan_protected = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/import-review/scan",
        json={"source": "main"},
        headers=header,
    )
    assert scan_protected.json()["changes"] == []


@POSIX_ONLY
@pytest.mark.asyncio
async def test_start_on_last_commit_skips_dirty_main_guard_and_preserves_dirty_work(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client, root, _feat_wt, _header = advanced_http_env
    await _seed_main_branch(is_protected=False)
    main_wt = _main_wt(root)
    _write_marker(root, _main_sha())
    (main_wt / "config" / "app.yml").write_text("enabled: dirty-main\n", encoding="utf-8")
    (main_wt / "config" / "moved.yml").write_text("moved: true\n", encoding="utf-8")

    guarded = await _evaluate_main_forward_sync(SERVER_ID, root)
    assert guarded.action == "dirty_main"
    skipped = await _evaluate_main_forward_sync(
        SERVER_ID, root, start_on_last_commit=True
    )
    assert skipped.action == "current"

    fake_refresh = _patch_start_environment(monkeypatch, root)
    provider = _FakeProvider()
    result = await StartServerHandler(EventBus(), provider=provider).handle(
        StartServerCommand(server_id=SERVER_ID, start_on_last_commit=True)
    )

    assert result.success is True, result.error
    assert provider.start_calls == 1
    assert fake_refresh.requests == []
    # Dirty (uncommitted) main work is preserved verbatim, not
    # stashed, committed, or discarded by the start.
    assert (main_wt / "config" / "app.yml").read_text(encoding="utf-8") == (
        "enabled: dirty-main\n"
    )
    assert (main_wt / "config" / "moved.yml").read_text(encoding="utf-8") == "moved: true\n"
    layout = ensure_host_state_layout()
    assert GitBranchService(layout).has_uncommitted_changes(SERVER_ID, root, "main") is True


@POSIX_ONLY
@pytest.mark.asyncio
async def test_restart_on_last_commit_skips_dirty_guard_and_preserves_dirty_work(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client, root, _feat_wt, _header = advanced_http_env
    await _seed_main_branch(is_protected=False)
    main_wt = _main_wt(root)
    _write_marker(root, _main_sha())
    (main_wt / "config" / "app.yml").write_text("enabled: dirty-main\n", encoding="utf-8")
    (main_wt / "config" / "moved.yml").write_text("moved: true\n", encoding="utf-8")

    _patch_start_environment(monkeypatch, root)
    provider = _FakeProvider()
    monkeypatch.setattr(
        "app.modules.server.infrastructure.providers.provider_factory.get",
        lambda _name: provider,
    )
    merge_mock = AsyncMock(return_value=False)
    monkeypatch.setattr(
        "app.modules.server.application.commands.restart_server"
        ".auto_merge_pending_settings_on_restart",
        merge_mock,
    )

    class _StopOk:
        def __init__(self, _bus: EventBus) -> None:
            pass

        async def handle(self, _command: Any) -> Any:
            from app.core.command_bus import CommandResult

            return CommandResult(
                success=True, data={"server_id": SERVER_ID, "stop_confirmed": True}
            )

    monkeypatch.setattr(
        "app.modules.server.application.commands.restart_server.StopServerHandler",
        _StopOk,
    )

    result = await RestartServerHandler(EventBus()).handle(
        RestartServerCommand(server_id=SERVER_ID, start_on_last_commit=True)
    )

    assert result.success is True, result.error
    assert provider.start_calls == 1
    # Restart on the last commit must not auto-merge pending settings.
    merge_mock.assert_not_awaited()
    assert (main_wt / "config" / "app.yml").read_text(encoding="utf-8") == (
        "enabled: dirty-main\n"
    )
    assert (main_wt / "config" / "moved.yml").read_text(encoding="utf-8") == "moved: true\n"
    layout = ensure_host_state_layout()
    assert GitBranchService(layout).has_uncommitted_changes(SERVER_ID, root, "main") is True


@POSIX_ONLY
@pytest.mark.asyncio
async def test_normal_commit_via_endpoint_clears_dirty_guard_then_normal_start(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, root, _feat_wt, header = advanced_http_env
    await _seed_main_branch(is_protected=False)
    main_wt = _main_wt(root)
    initial_sha = _main_sha()
    _write_marker(root, initial_sha)
    (main_wt / "config" / "app.yml").write_text("enabled: dirty-main\n", encoding="utf-8")
    (main_wt / "config" / "moved.yml").write_text("moved: true\n", encoding="utf-8")

    guarded = await _evaluate_main_forward_sync(SERVER_ID, root)
    assert guarded.action == "dirty_main"

    fake_refresh = _patch_start_environment(monkeypatch, root)
    provider = _FakeProvider()
    blocked = await StartServerHandler(EventBus(), provider=provider).handle(
        StartServerCommand(server_id=SERVER_ID)
    )
    assert blocked.success is False
    assert blocked.error_code == "LIVE_SYNC_DIRTY_MAIN"
    assert provider.start_calls == 0

    # Normal path: commit the dirty main work through the existing
    # create-commit endpoint, then a normal start proceeds.
    commit_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits",
        json={"message": "Commit dirty main work", "branch_name": "main"},
        headers=header,
    )
    assert commit_res.status_code == 201, commit_res.text
    new_sha = _main_sha()
    assert new_sha != initial_sha
    assert (main_wt / "config" / "app.yml").read_text(encoding="utf-8") == (
        "enabled: dirty-main\n"
    )
    assert (main_wt / "config" / "moved.yml").read_text(encoding="utf-8") == "moved: true\n"
    layout = ensure_host_state_layout()
    assert GitBranchService(layout).has_uncommitted_changes(SERVER_ID, root, "main") is False

    decision = await _evaluate_main_forward_sync(SERVER_ID, root)
    assert decision.action == "sync"

    result = await StartServerHandler(EventBus(), provider=provider).handle(
        StartServerCommand(server_id=SERVER_ID)
    )

    assert result.success is True, result.error
    assert provider.start_calls == 1
    assert len(fake_refresh.requests) == 1
    assert fake_refresh.requests[0].target_main_sha == new_sha
    assert fake_refresh.requests[0].previous_main_sha == initial_sha


@POSIX_ONLY
@pytest.mark.asyncio
async def test_merge_source_branch_and_restore_badges_in_histories(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
) -> None:
    client, root, feat_wt, header = advanced_http_env
    await _seed_main_branch(is_protected=True)
    (feat_wt / "config" / "app.yml").write_text("enabled: merged\n", encoding="utf-8")
    layout = ensure_host_state_layout()
    from app.modules.versioning.infrastructure.git_save_commit import GitSaveCommitService

    GitSaveCommitService(layout).save(SERVER_ID, root, "feat", "Feat change")

    merge_res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits/merge",
        json={
            "target_branch_name": "main",
            "source_branch_name": "feat",
            "message": "Merge feat into main",
        },
        headers=header,
    )
    assert merge_res.status_code == 201, merge_res.text
    merge_sha = merge_res.json()["commit_id"]

    commits = (
        await client.get(
            f"/api/v1/servers/{SERVER_ID}/versioning/commits?branch=main", headers=header
        )
    ).json()
    by_id = {c["id"]: c for c in commits}
    assert by_id[merge_sha]["source_branch"] == "feat"

    history = (
        await client.get(
            f"/api/v1/servers/{SERVER_ID}/versioning/branches/main/history", headers=header
        )
    ).json()
    hist_by_id = {c["id"]: c for c in history}
    assert hist_by_id[merge_sha]["source_branch"] == "feat"


@POSIX_ONLY
@pytest.mark.asyncio
async def test_class_c_snapshot_unpin_only_keeps_snapshot(
    advanced_http_env: tuple[Any, Path, Path, dict[str, str]],
) -> None:
    client, _root, _feat_wt, header = advanced_http_env
    created = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/class-c/snapshots",
        json={"pinned": True},
        headers=header,
    )
    assert created.status_code == 201, created.text
    snapshot_id = created.json()["snapshot_id"]

    refused = await client.delete(
        f"/api/v1/servers/{SERVER_ID}/versioning/class-c/snapshots/{snapshot_id}",
        headers=header,
    )
    assert refused.status_code == 409, refused.text

    unpinned = await client.delete(
        f"/api/v1/servers/{SERVER_ID}/versioning/class-c/snapshots/{snapshot_id}"
        "?unpin_only=true",
        headers=header,
    )
    assert unpinned.status_code == 200, unpinned.text
    assert unpinned.json()["status"] == "unpinned"

    remaining = (
        await client.get(
            f"/api/v1/servers/{SERVER_ID}/versioning/class-c/snapshots", headers=header
        )
    ).json()
    match = [s for s in remaining if s["snapshot_id"] == snapshot_id]
    assert len(match) == 1 and match[0]["pinned"] is False


@POSIX_ONLY
@pytest.mark.asyncio
async def test_forward_restore_boot_failure_rewinds_to_prior_main_head(
    refresh_env: Any,
) -> None:
    env = refresh_env
    live = env.servers_root / "srv-refresh"
    _populate_live_minimal(live)
    runtime = _FakeRuntime(log="Exception in server tick loop")
    resets: list[tuple[str, str]] = []
    prior_main_head = "c" * 40

    request = dataclasses.replace(
        _live_request(env), reset_main_ref_to=prior_main_head
    )
    result = await _live_service(
        env,
        runtime=runtime,
        backup=_FakeBackupService(),
        exporter=_FakeExporter(),
        reset_main_ref=lambda sid, sha: resets.append((sid, sha)),
    ).refresh(request)

    assert result.rolled_back is True
    assert resets[-1] == ("srv-refresh", prior_main_head)


@POSIX_ONLY
def test_lec_gc_retains_history_referenced_keys(tmp_path: Path) -> None:
    layout = _make_layout(tmp_path)
    root = tmp_path / "servers" / "srv-lec-history"
    root.mkdir(parents=True)
    (root / "config").mkdir(exist_ok=True)
    (root / "config" / "app.yml").write_text("a: 1\n", encoding="utf-8")

    def _lf(key: str) -> LockfileV21:
        return LockfileV21(
            format=2,
            mc="1.20.4",
            loader=LoaderRef(id="paper", version=key.rsplit("/", 1)[-1]),
            base_overrides={},
            files=(),
            lec=LecRef(key=key),
        )

    GitRepositoryService(layout).initialize("srv-lec-history", root, _lf("paper/1.20.4/499"))
    main_wt = root / ".onx" / "worktrees" / "main"
    _commit_file(
        main_wt,
        "onx-jars.lock.json",
        dump_lockfile(_lf("paper/1.20.4/500")).decode("utf-8"),
        "Bump loader cache key",
    )

    store = LecStore(layout)
    head_keys, _ = store._git_references(layout.repo_dir("srv-lec-history"))
    assert head_keys == {"paper/1.20.4/500"}

    history_keys, _ = store._git_references(
        layout.repo_dir("srv-lec-history"), history_cas=True
    )
    assert history_keys == {"paper/1.20.4/499", "paper/1.20.4/500"}
