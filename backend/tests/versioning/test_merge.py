"""Merge engine, dynamic Class-C, native Git merge, and HTTP versioning/live-state tests."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import yaml
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request

from app.api.errors import conflict_error_handler
from app.api.v1.routers.versioning import list_dynamic_class_c
from app.core.config import AppSettings
from app.core.exceptions import (
    ConflictError,
    DirtyWorktreeError,
    MergeConflictError,
    SecretFileInGitForbiddenError,
)
from app.core.host_state import HostStateLayout, ensure_host_state_layout
from app.core.persistence.base import Base
from app.core.persistence.db import create_async_engine, create_engine, database
from app.modules.server.infrastructure import providers as provmod
from app.modules.server.infrastructure.models import ServerModel
from app.modules.versioning.application.commands import merge_commits as merge_commits_mod
from app.modules.versioning.application.commands.merge_commits import (
    MergeCommitsCommand,
    MergeCommitsHandler,
)
from app.modules.versioning.application.lockfile_service import LockfileService
from app.modules.versioning.domain.entities import BranchProtectionPolicy, ServerBranch
from app.modules.versioning.domain.lockfile import (
    EnvServer,
    LecRef,
    LoaderRef,
    LockfileFile,
    LockfileV21,
    Origin,
    dump_lockfile,
    parse_lockfile,
)
from app.modules.versioning.domain.value_objects import BranchStatus
from app.modules.versioning.infrastructure.dynamic_class_c import (
    DynamicClassCEntry,
    DynamicClassCService,
    canonical_config_ast_sha256,
)
from app.modules.versioning.infrastructure.git_branches import GitBranchService
from app.modules.versioning.infrastructure.git_merge import GitMergeResult, GitMergeService
from app.modules.versioning.infrastructure.git_repository import GitRepositoryService
from app.modules.versioning.infrastructure.merge_engine import (
    merge_class_b_file,
    merge_lockfile_bytes,
    merge_text_diff3,
)
from app.modules.versioning.infrastructure.models import ServerDynamicClassCModel
from app.modules.versioning.infrastructure.secret_scanner import (
    REDACTED_LITERAL,
    assert_no_secrets,
    redact_conflict_value,
)
from tests.helpers import (
    open_test_client,
    seed_admin_header,
    seed_api_key,
    seed_server,
    seed_system_state,
    seed_user,
)

POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix",
    reason="Advanced-mode native Git and POSIX live-state routes require a POSIX host",
)

SERVER_ID = "srv-merge-http"


# ---------------------------------------------------------------------------
# Shared test builders & fixtures
# ---------------------------------------------------------------------------


def _yaml_bytes(value: object) -> bytes:
    return yaml.safe_dump(value, sort_keys=False).encode("utf-8")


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


def _lockfile_bytes(mc: str = "1.20.4", version: str = "499") -> bytes:
    return dump_lockfile(_lockfile(mc=mc, version=version))


def _empty_lockfile() -> LockfileV21:
    return LockfileV21(
        format=2,
        mc="1.20.4",
        loader=LoaderRef(id="paper", version="499"),
        base_overrides={},
        files=(),
    )


def _make_layout(tmp_path: Path, name: str = "host-state") -> HostStateLayout:
    settings = AppSettings(
        host_state_dir=str(tmp_path / name),
        servers_data_dir=str(tmp_path / "servers"),
    )
    return ensure_host_state_layout(settings)


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_AUTHOR_NAME"] = "Merge Test"
    env["GIT_AUTHOR_EMAIL"] = "merge-test@example.com"
    env["GIT_COMMITTER_NAME"] = "Merge Test"
    env["GIT_COMMITTER_EMAIL"] = "merge-test@example.com"
    return env


def _git(repo_git: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "--git-dir", str(repo_git), *args],
        capture_output=True,
        check=True,
        env=_git_env(),
        text=True,
    )


def _wt_git(worktree: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(worktree), *args],
        capture_output=True,
        check=True,
        env=_git_env(),
        text=True,
    )


def _commit_file(worktree: Path, relpath: str, content: str, message: str) -> str:
    path = worktree / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    _wt_git(worktree, "add", "--", relpath)
    _wt_git(worktree, "commit", "-m", message)
    return _wt_git(worktree, "rev-parse", "HEAD").stdout.strip()


def _refs(repo_git: Path) -> str:
    return _git(repo_git, "for-each-ref", "--format=%(refname) %(objectname)").stdout


def _native_handler_context(
    *,
    target_branch_name: str = "release",
    protected_branch: ServerBranch | None = None,
    force: bool = True,
    force_reason: str | None = "hotfix",
    caller_permissions: list[str] | None = None,
) -> tuple[
    MergeCommitsHandler,
    MergeCommitsCommand,
    SimpleNamespace,
    SimpleNamespace,
    AsyncMock,
]:
    versioning_repo = AsyncMock()
    versioning_repo.get_branch_by_name.return_value = protected_branch
    versioning_repo.get_commit.return_value = None
    versioning_repo.advance_branch_head_optimistic.return_value = True
    command = MergeCommitsCommand(
        server_id="srv-1",
        target_branch_name=target_branch_name,
        parent_commit_ids=["a" * 40, "b" * 40],
        message="merge",
        author_id="user-1",
        force=force,
        force_reason=force_reason,
        caller_permissions=caller_permissions if caller_permissions is not None else ["admin:full"],
    )
    server = SimpleNamespace(server_type="paper", minecraft_version="1.20.4")
    context = SimpleNamespace(layout=object(), server_root=Path("/tmp"))
    return MergeCommitsHandler(), command, server, context, versioning_repo


def _fake_merge_result(target_branch_name: str = "main") -> GitMergeResult:
    return GitMergeResult(
        commit_id="c" * 40,
        target_branch_name=target_branch_name,
        parent_commit_ids=("a" * 40, "b" * 40),
        base_commit_id=None,
        changed_files=(),
        warnings=(),
    )


async def _set_server_fields(server_id: str, **fields: object) -> None:
    assert database._session_factory is not None
    async with database._session_factory() as session:
        srv = await session.get(ServerModel, server_id)
        assert srv is not None
        for key, value in fields.items():
            setattr(srv, key, value)
        await session.commit()


@pytest.fixture
def git_env(tmp_path: Path) -> tuple[HostStateLayout, Path, Path, str, str, Path]:
    layout = _make_layout(tmp_path)
    root = tmp_path / "servers" / "srv-1"
    (root / "config").mkdir(parents=True)
    (root / "config" / "app.yml").write_text("a: 1\nb: 2\n", encoding="utf-8")
    init = GitRepositoryService(layout).initialize("srv-1", root, _lockfile())
    branch = GitBranchService(layout).create_branch("srv-1", root, "feature", "main")
    return layout, root, init.repo_path, init.main_sha, branch.sha, branch.worktree_path


@pytest.fixture
async def advanced_http_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[AsyncClient, Path, Path, dict[str, str]]]:
    """Isolated FastAPI client + POSIX Advanced-mode server with Git repo & feat branch."""
    monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
    monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
    monkeypatch.setenv("ONX_MASTER_KEK", "01" * 32)

    await seed_system_state()
    root = tmp_path / "servers" / SERVER_ID
    root.mkdir(parents=True, exist_ok=True)
    (root / "server.properties").write_text("motd=Hello\n", encoding="utf-8")
    (root / "world").mkdir(parents=True, exist_ok=True)
    (root / "config").mkdir(exist_ok=True)
    (root / "config" / "app.yml").write_text("enabled: true\n", encoding="utf-8")
    (root / "whitelist.json").write_text("[]\n", encoding="utf-8")

    await seed_server(
        SERVER_ID,
        "Merge HTTP Server",
        root,
        mode="advanced",
        minecraft_version="1.20.4",
        port=29965,
        status="STOPPED",
    )
    await _set_server_fields(
        SERVER_ID,
        provider="docker",
        deployment_host="127.0.0.1",
        java_args="-Xmx1G",
        bot_verification_settings={"bot_count": 5, "duration_minutes": 10},
    )

    layout = ensure_host_state_layout()
    GitRepositoryService(layout).initialize(SERVER_ID, root, _empty_lockfile())
    LockfileService(layout).write(SERVER_ID, _empty_lockfile())
    GitBranchService(layout).create_branch(SERVER_ID, root, "feat")
    worktree = root / ".onx" / "worktrees" / "feat"
    header = await seed_admin_header()

    async with open_test_client() as client:
        yield client, root, worktree, header


# ---------------------------------------------------------------------------
# Branch compare / merge preview: core version, lockfile plugins, settings
# ---------------------------------------------------------------------------

_CORE_A = b"purpur-core-1.21.4-bytes"
_CORE_B = b"purpur-core-1.21.11-bytes"
_PLUGIN_A = b"essentials-plugin-v1-bytes"
_PLUGIN_B = b"essentials-plugin-v2-bytes"


def _purpur_lockfile(
    *,
    mc: str,
    loader_version: str,
    core_sha: str,
    plugin_sha: str,
) -> LockfileV21:
    import hashlib

    def _size_for(sha: str) -> int:
        for blob in (_CORE_A, _CORE_B, _PLUGIN_A, _PLUGIN_B):
            if hashlib.sha256(blob).hexdigest() == sha:
                return len(blob)
        return 24

    return LockfileV21(
        format=2,
        mc=mc,
        loader=LoaderRef(id="purpur", version=loader_version),
        base_overrides={},
        files=(
            LockfileFile(
                path="server.jar",
                sha256=core_sha,
                size=_size_for(core_sha),
                optional=False,
                env_server=EnvServer.REQUIRED,
                origin=Origin.USER,
            ),
            LockfileFile(
                path="plugins/Essentials.jar",
                sha256=plugin_sha,
                size=_size_for(plugin_sha),
                optional=False,
                env_server=EnvServer.REQUIRED,
                origin=Origin.USER,
            ),
        ),
    )


@pytest.fixture
async def versioned_compare_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[AsyncClient, Path, Path, dict[str, str], dict[str, str]]]:
    """Advanced Purpur server: main on 1.21.4, test branch ready to upgrade."""
    from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas

    monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
    monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
    monkeypatch.setenv("ONX_MASTER_KEK", "01" * 32)

    await seed_system_state()
    root = tmp_path / "servers" / SERVER_ID
    root.mkdir(parents=True, exist_ok=True)
    (root / "server.properties").write_text("motd=Main Server\n", encoding="utf-8")
    (root / "world").mkdir(parents=True, exist_ok=True)
    (root / "config").mkdir(exist_ok=True)
    (root / "config" / "app.yml").write_text("enabled: true\n", encoding="utf-8")

    await seed_server(
        SERVER_ID,
        "Compare Server",
        root,
        mode="advanced",
        server_type="purpur",
        minecraft_version="1.21.4",
        port=29965,
        status="STOPPED",
    )
    await _set_server_fields(SERVER_ID, provider="docker", deployment_host="127.0.0.1")

    layout = ensure_host_state_layout()
    cas = ArtifactCas(layout.cas)
    digests = {
        "core_a": cas.put_bytes(_CORE_A),
        "core_b": cas.put_bytes(_CORE_B),
        "plugin_a": cas.put_bytes(_PLUGIN_A),
        "plugin_b": cas.put_bytes(_PLUGIN_B),
    }
    main_lock = _purpur_lockfile(
        mc="1.21.4",
        loader_version="2310",
        core_sha=digests["core_a"],
        plugin_sha=digests["plugin_a"],
    )
    GitRepositoryService(layout).initialize(SERVER_ID, root, main_lock)
    LockfileService(layout).write(SERVER_ID, main_lock)
    # Live tree matches deployed main (core JAR + plugin present on disk).
    (root / "server.jar").write_bytes(_CORE_A)
    (root / "plugins").mkdir(exist_ok=True)
    (root / "plugins" / "Essentials.jar").write_bytes(_PLUGIN_A)
    GitBranchService(layout).create_branch(SERVER_ID, root, "test")
    header = await seed_admin_header()

    async with open_test_client() as client:
        yield client, root, root / ".onx" / "worktrees" / "test", header, digests


def _commit_branch_upgrade(
    *,
    root: Path,
    branch_name: str,
    lockfile: LockfileV21,
    properties_text: str | None = None,
    runtime_settings_text: str | None = None,
) -> str:
    from app.modules.versioning.infrastructure.git_save_commit import GitSaveCommitService

    layout = ensure_host_state_layout()
    worktree = root / ".onx" / "worktrees" / branch_name
    (worktree / "onx-jars.lock.json").write_bytes(dump_lockfile(lockfile))
    if properties_text is not None:
        (worktree / "server.properties").write_text(properties_text, encoding="utf-8")
    if runtime_settings_text is not None:
        runtime_path = worktree / "config" / "onx-runtime.json"
        runtime_path.parent.mkdir(parents=True, exist_ok=True)
        runtime_path.write_text(runtime_settings_text, encoding="utf-8")
    result = GitSaveCommitService(layout).save(
        SERVER_ID,
        root,
        branch_name,
        f"Upgrade {branch_name} to {lockfile.mc}",
        strict_config_parse=False,
    )
    return result.commit_id


@POSIX_ONLY
@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["source", "target"])
async def test_atomic_environment_selection(
    advanced_http_env: tuple[AsyncClient, Path, Path, dict[str, str]], choice: str,
) -> None:
    client, root, _, headers = advanced_http_env
    await _set_server_fields(SERVER_ID, status="RUNNING", minecraft_version="1.21.1")
    main = root / ".onx" / "worktrees" / "main"
    lock = "onx-jars.lock.json"

    def setup(mc: str, build: str, digest: str, count: int) -> bytes:
        snapshot = _purpur_lockfile(
            mc=mc, loader_version=build, core_sha=digest * 64, plugin_sha="c" * 64,
        )
        core, plugin = snapshot.files
        names = ["Chunky", "Despawn", f"WorldEdit-{mc}", f"VeinMiner-{mc}",
                 "TAB", "Geyser", "ViaVersion", "ViaBackwards", "SkinsRestorer"]
        files = (core, *(replace(plugin, path=f"plugins/{name}.jar") for name in names[:count]))
        return dump_lockfile(replace(snapshot, files=files, lec=LecRef(f"purpur/{mc}/{build}")))

    _commit_file(main, "server.properties", "online-mode=true\n", "Account verification")
    _commit_bytes(main, lock, setup("1.21.11", "2568", "a", 4), "Shared setup")
    GitBranchService(ensure_host_state_layout()).create_branch(SERVER_ID, root, "test")
    source = main.parent / "test"
    _commit_file(main, "plugins/Old/config.yml", "legacy: true\n", "Old config")
    old = setup("1.21.1", "2329", "b", 4)
    target_sha = _commit_bytes(main, lock, old, "Change main version")
    _commit_file(source, "server.properties", "online-mode=false\n", "Change verification")
    new = setup("1.21.11", "2568", "a", 9) + b"\n"
    source_sha = _commit_bytes(source, lock, new, "Add plugins")
    url = f"/api/v1/servers/{SERVER_ID}/versioning/commits"
    preview = await client.get(
        url + "/diff", params={"from": "main", "to": "test"}, headers=headers
    )
    assert preview.status_code == 200, preview.text
    diff = preview.json()
    assert diff["requires_environment_choice"] is True
    assert diff["online_mode_disabled_warning"] is True
    for side, branch, sha, mc, build, count in (
        ("target", "main", target_sha, "1.21.1", "2329", 4),
        ("source", "test", source_sha, "1.21.11", "2568", 9),
    ):
        summary = diff[f"{side}_summary"]
        assert summary == {
            "branch": branch, "sha": sha, "minecraft_version": mc,
            "loader": "purpur", "loader_version": build, "plugins_count": count,
            "added_plugins_sample": summary["added_plugins_sample"],
        }
        assert summary["added_plugins_sample"]
    body = {"target_branch_name": "main", "source_branch_name": "test", "message": "Apply setup"}
    blocked = await client.post(url + "/merge", json=body, headers=headers)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["code"] == "ENVIRONMENT_CHOICE_REQUIRED"
    details = blocked.json()["details"]
    assert details["online_mode_warning"] is True
    assert details["source"] == diff["source_summary"]
    assert details["target"] == diff["target_summary"]
    body.update(
        environment_choice=choice,
        expected_source_sha=source_sha,
        expected_target_sha=target_sha,
    )
    for key in ("expected_source_sha", "expected_target_sha"):
        stale = await client.post(url + "/merge", json={**body, key: "0" * 40}, headers=headers)
        assert stale.status_code == 409, stale.text
        assert stale.json()["code"] == "BRANCH_MOVED"
    assert _wt_git(main, "rev-parse", "HEAD").stdout.strip() == target_sha
    assert (main / lock).read_bytes() == old
    result = await client.post(url + "/merge", json=body, headers=headers)
    assert result.status_code == 201, result.text
    assert result.json()["parent_commit_ids"] == [target_sha, source_sha]
    expected = new if choice == "source" else old
    assert (main / lock).read_bytes() == expected
    assert (main / "plugins/Old/config.yml").exists() == (choice == "target")
    assert (main / "server.properties").read_text() == (
        "online-mode=false\n" if choice == "source" else "online-mode=true\n"
    )
    assert (await _read_server_row(SERVER_ID)).minecraft_version == parse_lockfile(expected).mc


@POSIX_ONLY
@pytest.mark.parametrize("loader", [LoaderRef("purpur", "499"), LoaderRef("paper", "500")])
def test_runtime_choice_before_fast_forward(
    git_env: tuple[HostStateLayout, Path, Path, str, str, Path], loader: LoaderRef,
) -> None:
    layout, root, repo, main, _, feature = git_env
    lock = "onx-jars.lock.json"
    changed = dump_lockfile(replace(_lockfile(), loader=loader))
    _commit_bytes(feature, lock, changed, "Change loader")
    with pytest.raises(ConflictError) as exc:
        GitMergeService(layout).merge("srv-1", root, "main", [main, "feature"], "Apply")
    assert exc.value.code == "ENVIRONMENT_CHOICE_REQUIRED"
    assert _git(repo, "rev-parse", "main").stdout.strip() == main
    for ours, theirs in ((_lockfile_bytes(), changed), (changed, _lockfile_bytes())):
        outcome = merge_lockfile_bytes(lock, _lockfile_bytes(), ours, theirs)
        assert outcome.content is None
        assert outcome.conflicts[0].reason == "environment-choice-required"


@POSIX_ONLY
@pytest.mark.asyncio
async def test_branch_compare_reports_version_lockfile_plugins_and_settings(
    versioned_compare_env: tuple[AsyncClient, Path, Path, dict[str, str], dict[str, str]],
) -> None:
    client, root, _wt, header, digests = versioned_compare_env
    layout = ensure_host_state_layout()
    git_branches = GitBranchService(layout)
    main_before = git_branches.get_branch(SERVER_ID, root, "main")
    assert main_before is not None

    upgraded = _purpur_lockfile(
        mc="1.21.11",
        loader_version="2329",
        core_sha=digests["core_b"],
        plugin_sha=digests["plugin_b"],
    )
    _commit_branch_upgrade(
        root=root,
        branch_name="test",
        lockfile=upgraded,
        properties_text="motd=Upgraded Test Server\n",
        runtime_settings_text='{"max_memory_mb": 4096}\n',
    )

    # The upgrade commit landed on test only; main is untouched.
    main_after = git_branches.get_branch(SERVER_ID, root, "main")
    assert main_after is not None and main_after.sha == main_before.sha

    res = await client.get(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits/diff",
        params={"from": "main", "to": "test"},
        headers=header,
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["has_changes"] is True
    assert body["version_changed"] is True
    assert body["core_jar_changed"] is True
    assert body["source_version"] == "Purpur 1.21.4"
    assert body["target_version"] == "Purpur 1.21.11"
    assert body["runtime_changes"] == "Purpur 1.21.4 → Purpur 1.21.11"
    assert body["minecraft_version"] == {"from": "1.21.4", "to": "1.21.11"}
    # Only the plugin entry counts as a plugin/mod change; the core JAR
    # change is reported through version/core fields instead.
    assert body["plugins_mods_changed"] == 1
    assert "plugins/Essentials.jar" in body["mods"]["modified"]
    assert body["settings_changed"] is True
    assert body["settings_changed_count"] == 2
    assert body["config_files_changed"] == 2
    assert body["commits_ahead"] >= 1


@POSIX_ONLY
@pytest.mark.asyncio
async def test_branch_compare_version_only_change_still_reports_changes(
    versioned_compare_env: tuple[AsyncClient, Path, Path, dict[str, str], dict[str, str]],
) -> None:
    client, root, _wt, header, digests = versioned_compare_env
    layout = ensure_host_state_layout()
    GitBranchService(layout).create_branch(SERVER_ID, root, "coreonly")

    upgraded = _purpur_lockfile(
        mc="1.21.11",
        loader_version="2329",
        core_sha=digests["core_b"],
        plugin_sha=digests["plugin_a"],
    )
    _commit_branch_upgrade(root=root, branch_name="coreonly", lockfile=upgraded)

    res = await client.get(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits/diff",
        params={"from": "main", "to": "coreonly"},
        headers=header,
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["version_changed"] is True
    assert body["core_jar_changed"] is True
    assert body["target_version"] == "Purpur 1.21.11"
    assert body["plugins_mods_changed"] == 0
    assert body["config_files_changed"] == 0
    assert body["settings_changed"] is False
    assert body["has_changes"] is True
    assert body["commits_ahead"] >= 1


@POSIX_ONLY
@pytest.mark.asyncio
async def test_merge_version_upgrade_into_main_propagates_and_applies_live(
    versioned_compare_env: tuple[AsyncClient, Path, Path, dict[str, str], dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.versioning.domain.runtime_liveness import (
        RuntimeLiveness,
        RuntimeState,
    )
    from app.modules.versioning.infrastructure import runtime_adapters

    class _FakeDockerRuntime:
        def __init__(self, **_kwargs: object) -> None:
            self._running = False

        def runtime_liveness(self) -> RuntimeLiveness:
            if self._running:
                return RuntimeLiveness(RuntimeState.RUNNING, identity="test-container")
            return RuntimeLiveness(RuntimeState.STOPPED)

        def stop(self, *, expected_identity: str | None = None) -> bool:  # noqa: ARG002
            self._running = False
            return True

        def start(self) -> bool:
            self._running = True
            return True

        def process_alive(self) -> bool:
            return self._running

        def boot_log(self) -> str:
            return 'Done (0.1s)! For help, type "help"\n'

        def ready(self) -> bool:
            return self._running

    monkeypatch.setattr(runtime_adapters, "DockerServerRuntimeAdapter", _FakeDockerRuntime)

    client, root, _wt, header, digests = versioned_compare_env
    upgraded = _purpur_lockfile(
        mc="1.21.11",
        loader_version="2329",
        core_sha=digests["core_b"],
        plugin_sha=digests["plugin_b"],
    )
    _commit_branch_upgrade(
        root=root,
        branch_name="test",
        lockfile=upgraded,
        properties_text="motd=Merged Upgraded Server\n",
    )

    res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits/merge",
        json={
            "target_branch_name": "main",
            "source_branch_name": "test",
            "environment_choice": "source",
            "message": "Merge upgraded test into main",
        },
        headers=header,
    )
    assert res.status_code in (200, 201), res.text
    body = res.json()
    assert body["live_sync"] == "syncing", body

    # DB identity synced from the merged main lockfile.
    async with database.session_factory() as session:
        srv = await session.get(ServerModel, SERVER_ID)
        assert srv is not None
        assert srv.minecraft_version == "1.21.11"
        assert str(srv.server_type).lower().endswith("purpur")

    # Deployed lockfile and live files carry the new core JAR and plugins.
    layout = ensure_host_state_layout()
    deadline = asyncio.get_event_loop().time() + 30.0
    live_core = root / "server.jar"
    live_plugin = root / "plugins" / "Essentials.jar"
    while asyncio.get_event_loop().time() < deadline:
        deployed = LockfileService(layout).read(SERVER_ID)
        if (
            deployed is not None
            and deployed.mc == "1.21.11"
            and live_core.is_file()
            and live_core.read_bytes() == _CORE_B
            and live_plugin.is_file()
            and live_plugin.read_bytes() == _PLUGIN_B
        ):
            break
        await asyncio.sleep(0.05)
    deployed = LockfileService(layout).read(SERVER_ID)
    assert deployed is not None and deployed.mc == "1.21.11"
    assert live_core.is_file() and live_core.read_bytes() == _CORE_B
    assert live_plugin.is_file() and live_plugin.read_bytes() == _PLUGIN_B


# ---------------------------------------------------------------------------
# 1. Pure merge engine (diff3, AST, arrays, lockfile, multi-doc, fallbacks)
# ---------------------------------------------------------------------------


def test_version_reader_diff_never_returns_free_form_values() -> None:
    from app.modules.versioning.application.queries.diff_commits import _property_changes

    patch = (
        "@@ -1,3 +1,4 @@\n-view-distance=8\n+view-distance=12\n+online-mode=true\n"
        "+motd=private\n+rcon.password=private\n+max-players=20 # private\n"
    )
    assert _property_changes(patch) == [
        "-view-distance=8", "+view-distance=12", "+online-mode=true"
    ]


def test_yaml_and_toml_diff3_first_preserves_comments_when_ast_matches() -> None:
    y_outcome = merge_class_b_file(
        "config/app.yml",
        b"a: 1\n# keep me\nb: 2\n",
        b"a: 10\n# keep me\nb: 2\n",
        b"a: 1\n# keep me\nb: 2\nc: 3\n",
    )
    assert y_outcome.conflicts == ()
    assert y_outcome.warnings == ()
    assert y_outcome.used_strategy == "diff3-preserved"
    assert y_outcome.content == b"a: 10\n# keep me\nb: 2\nc: 3\n"

    t_outcome = merge_class_b_file(
        "config/app.toml",
        b"a = 1\n# keep me\nb = 2\n",
        b"a = 10\n# keep me\nb = 2\n",
        b"a = 1\n# keep me\nb = 2\nc = 3\n",
    )
    assert t_outcome.conflicts == ()
    assert t_outcome.warnings == ()
    assert t_outcome.used_strategy == "diff3-preserved"
    assert b"# keep me" in (t_outcome.content or b"")
    assert b"c = 3" in (t_outcome.content or b"")


def test_diff3_clean_ast_but_textual_conflict_falls_back_with_exact_warning() -> None:
    y_outcome = merge_class_b_file(
        "config/app.yml",
        b"a: 1\nb: 2\n",
        b"a: 1\nx: 10\nb: 2\n",
        b"a: 1\ny: 20\nb: 2\n",
    )
    assert y_outcome.conflicts == ()
    assert y_outcome.used_strategy == "ast-canonical"
    assert y_outcome.warnings == (
        "'config/app.yml': textual diff3 could not preserve formatting cleanly; "
        "fell back to canonical yaml rewrite (comments may have been stripped)",
    )
    data = yaml.safe_load(y_outcome.content)
    assert data["x"] == 10
    assert data["y"] == 20

    t_outcome = merge_class_b_file(
        "config/app.toml",
        b"a = 1\nb = 2\n",
        b"a = 1\nx = 10\nb = 2\n",
        b"a = 1\ny = 20\nb = 2\n",
    )
    assert t_outcome.conflicts == ()
    assert t_outcome.used_strategy == "ast-canonical"
    assert t_outcome.warnings == (
        "'config/app.toml': textual diff3 could not preserve formatting cleanly; "
        "fell back to canonical toml rewrite (comments may have been stripped)",
    )


def test_textual_diff3_all_extensions_clean_and_conflict() -> None:
    for ext in (
        ".json5",
        ".snbt",
        ".cfg",
        ".conf",
        ".js",
        ".zs",
        ".sk",
        ".dsc",
        ".mcfunction",
        ".txt",
    ):
        outcome = merge_text_diff3(f"f{ext}", b"x=1\ny=2\n", b"x=9\ny=2\n", b"x=1\ny=8\n")
        assert outcome.conflicts == ()
        content = outcome.content.decode()
        assert "x=9" in content and "y=8" in content

    conflict = merge_text_diff3("f.txt", b"x=1\n", b"x=2\n", b"x=3\n")
    assert len(conflict.conflicts) == 1
    assert conflict.conflicts[0].reason == "text-hunk-conflict"
    assert b"<<<<<<<" not in (conflict.content or b"")


def test_textual_diff3_boundary_insertion_is_clean() -> None:
    base = b"a\nb\nc\n"
    outcome = merge_text_diff3("f.txt", base, b"A\nb\nc\n", b"a\nX\nb\nc\n")
    assert outcome.conflicts == ()
    assert outcome.content == b"A\nX\nb\nc\n"

    mirrored = merge_text_diff3("f.txt", base, b"a\nX\nb\nc\n", b"A\nb\nc\n")
    assert mirrored.conflicts == ()
    assert mirrored.content == b"A\nX\nb\nc\n"

    same_slice = merge_text_diff3("f.txt", base, b"a\nO\nb\nc\n", b"a\nT\nb\nc\n")
    assert len(same_slice.conflicts) == 1


def test_textual_diff3_start_and_mid_boundary_insertion_conflicts_without_data_loss() -> None:
    base = b"l1\nl2\n"
    outcome = merge_text_diff3("f.txt", base, b"L1\nl2\n", b"NEW\nl1\nl2\n")
    assert len(outcome.conflicts) == 1
    assert outcome.conflicts[0].reason == "text-hunk-conflict"
    assert outcome.conflicts[0].ours == "L1\n"
    assert "NEW" in outcome.conflicts[0].theirs
    assert b"<<<<<<<" not in (outcome.content or b"")

    mirrored = merge_text_diff3("f.txt", base, b"NEW\nl1\nl2\n", b"L1\nl2\n")
    assert len(mirrored.conflicts) == 1
    assert "NEW" in mirrored.conflicts[0].ours
    assert mirrored.conflicts[0].theirs == "L1\n"

    base2 = b"a\nb\n"
    mid = merge_text_diff3("f.txt", base2, b"a\nB\n", b"a\nX\nb\n")
    assert len(mid.conflicts) == 1
    assert mid.conflicts[0].ours == "B\n"
    assert "X" in mid.conflicts[0].theirs

    mirrored_mid = merge_text_diff3("f.txt", base2, b"a\nX\nb\n", b"a\nB\n")
    assert len(mirrored_mid.conflicts) == 1
    assert "X" in mirrored_mid.conflicts[0].ours
    assert mirrored_mid.conflicts[0].theirs == "B\n"


def test_scalar_array_atomic_by_default() -> None:
    outcome = merge_class_b_file(
        "x.yml",
        _yaml_bytes({"arr": [1, 2]}),
        _yaml_bytes({"arr": [1, 2, 3]}),
        _yaml_bytes({"arr": [1, 2, 4]}),
    )
    assert outcome.conflicts
    assert outcome.conflicts[0].reason == "scalar-array-conflict"


def test_set_mergeable_array_keys_spigot_and_type_aware_dedup() -> None:
    outcome = merge_class_b_file(
        "spigot.yml",
        _yaml_bytes({"commands": {"silent-commandblock-console-worlds": [1, True, "a"]}}),
        _yaml_bytes({"commands": {"silent-commandblock-console-worlds": [1, True, "a", 2]}}),
        _yaml_bytes({"commands": {"silent-commandblock-console-worlds": [1, "a", "b"]}}),
    )
    assert outcome.conflicts == ()
    worlds = yaml.safe_load(outcome.content)["commands"]["silent-commandblock-console-worlds"]
    assert worlds == [1, "a", 2, "b"]
    assert not any(isinstance(w, bool) for w in worlds)

    paper = merge_class_b_file(
        "config/paper-global.yml",
        _yaml_bytes({"MidTickChunkTasks": {"worlds": ["a", "b"]}}),
        _yaml_bytes({"MidTickChunkTasks": {"worlds": ["a", "b", "c"]}}),
        _yaml_bytes({"MidTickChunkTasks": {"worlds": ["a", "d"]}}),
    )
    assert paper.conflicts == ()
    paper_worlds = yaml.safe_load(paper.content)["MidTickChunkTasks"]["worlds"]
    assert "c" in paper_worlds and "d" in paper_worlds


@pytest.mark.parametrize("pk", ["id", "name", "modid", "Id"])
def test_object_array_merges_by_primary_key(pk: str) -> None:
    outcome = merge_class_b_file(
        "x.yml",
        _yaml_bytes({"items": [{pk: "k1", "v": "b"}, {pk: "k2", "v": "x"}]}),
        _yaml_bytes({"items": [{pk: "k1", "v": "ours"}, {pk: "k2", "v": "x"}]}),
        _yaml_bytes({"items": [{pk: "k1", "v": "b"}, {pk: "k2", "v": "theirs"}]}),
    )
    assert outcome.conflicts == ()
    rows = {row[pk]: row for row in yaml.safe_load(outcome.content)["items"]}
    assert rows["k1"]["v"] == "ours"
    assert rows["k2"]["v"] == "theirs"


def test_object_array_recursion_delete_modify_and_empty_dict() -> None:
    nested_outcome = merge_class_b_file(
        "x.yml",
        _yaml_bytes({"items": [{"id": 1, "nested": {"a": 1, "b": 2}}]}),
        _yaml_bytes({"items": [{"id": 1, "nested": {"a": 10, "b": 2}}]}),
        _yaml_bytes({"items": [{"id": 1, "nested": {"a": 1, "b": 20}}]}),
    )
    assert nested_outcome.conflicts == ()
    assert yaml.safe_load(nested_outcome.content)["items"][0]["nested"] == {"a": 10, "b": 20}

    del_mod = merge_class_b_file(
        "x.yml",
        _yaml_bytes({"items": [{"id": 1, "v": "b"}, {"id": 2, "v": "keep"}]}),
        _yaml_bytes({"items": [{"id": 2, "v": "keep"}]}),
        _yaml_bytes({"items": [{"id": 1, "v": "changed"}, {"id": 2, "v": "keep"}]}),
    )
    assert del_mod.conflicts
    assert del_mod.conflicts[0].key_path == "items[id=1]"
    assert del_mod.conflicts[0].reason == "object-array-conflict"

    empty_dict = merge_class_b_file(
        "x.yml",
        _yaml_bytes({"items": [{"id": 1, "v": 1}]}),
        _yaml_bytes({"items": [{"id": 1, "v": 2}, {}]}),
        _yaml_bytes({"items": [{"id": 1, "v": 3}, {}]}),
    )
    assert empty_dict.conflicts
    assert empty_dict.conflicts[0].reason in {"scalar-array-conflict", "object-array-conflict"}


def test_add_only_class_b_and_lockfile_take_changed_side() -> None:
    payload = b"a: 1\n"
    for ours, theirs in ((None, payload), (payload, None)):
        outcome = merge_class_b_file("config/app.yml", None, ours, theirs)
        assert outcome.content == payload
        assert outcome.conflicts == ()
        assert outcome.used_strategy == "fast-forward"

    lockbytes = _lockfile_bytes()
    for ours, theirs in ((None, lockbytes), (lockbytes, None)):
        outcome = merge_lockfile_bytes("onx-jars.lock.json", None, ours, theirs)
        assert outcome.conflicts == ()
        assert outcome.used_strategy == "fast-forward"
        assert outcome.content == lockbytes


def test_lockfile_three_way_merge_conflict_and_corrupt_fallback() -> None:
    base = _lockfile_bytes()

    corrupt = b"not-a-lockfile\n"
    corrupt_outcome = merge_lockfile_bytes("onx-jars.lock.json", base, corrupt, base)
    assert corrupt_outcome.content is None
    assert len(corrupt_outcome.conflicts) == 1
    assert corrupt_outcome.conflicts[0].reason == "lockfile-parse-failed"
    assert corrupt_outcome.used_strategy == "lockfile"

    shared = _lockfile(mc="1.20.5", version="500")
    left = replace(shared.files[0], path="plugins/left.jar")
    right = replace(shared.files[0], path="plugins/right.jar")
    clean = merge_lockfile_bytes(
        "onx-jars.lock.json",
        base,
        dump_lockfile(replace(shared, files=(*shared.files, left))),
        dump_lockfile(replace(shared, files=(*shared.files, right))),
    )
    assert clean.conflicts == ()
    assert clean.warnings == ()
    assert clean.used_strategy == "lockfile"
    merged = parse_lockfile(clean.content)
    assert merged.mc == "1.20.5"
    assert merged.loader.version == "500"
    assert set(merged.files) == {*shared.files, left, right}

    conflict = merge_lockfile_bytes(
        "onx-jars.lock.json",
        base,
        _lockfile_bytes(mc="1.20.5"),
        _lockfile_bytes(mc="1.20.6"),
    )
    assert len(conflict.conflicts) == 1
    assert conflict.conflicts[0].key_path == ""
    assert conflict.conflicts[0].reason == "environment-choice-required"


def test_multi_document_yaml_merge_fallback_and_invalid_utf8() -> None:
    clean = merge_class_b_file(
        "config/multi.yml",
        b"a: 1\n---\nb: 2\n",
        b"a: 10\n---\nb: 2\n",
        b"a: 1\n---\nb: 20\n",
    )
    assert clean.conflicts == ()
    assert clean.warnings == ()
    assert clean.used_strategy == "diff3-preserved"
    docs = list(yaml.safe_load_all(clean.content))
    assert docs[0]["a"] == 10
    assert docs[1]["b"] == 20

    mismatch = merge_class_b_file(
        "config/multi.yml",
        b"a: 1\n---\nb: 2\n",
        b"a: 10\n---\nb: 2\n",
        b"a: 1\n",
    )
    assert mismatch.conflicts == ()
    assert mismatch.content == b"a: 10\n---\nb: 2\n"
    assert any("structured parse failed" in w for w in mismatch.warnings)

    add_both = merge_class_b_file("a.yml", None, b"a: 1\n---\nb: 2\n", b"a: 1\n---\nc: 3\n")
    assert add_both.conflicts == ()
    assert list(yaml.safe_load_all(add_both.content)) == [{"a": 1}, {"b": 2, "c": 3}]

    ast_fallback = merge_class_b_file(
        "m.yml",
        b"a: 1\n---\nb: 2\n",
        b"a: 1\ny: 9\n---\nb: 2\n",
        b"a: 1\nz: 8\n---\nb: 2\n",
    )
    assert ast_fallback.conflicts == ()
    assert ast_fallback.used_strategy == "ast-canonical"
    assert list(yaml.safe_load_all(ast_fallback.content)) == [
        {"a": 1, "y": 9, "z": 8},
        {"b": 2},
    ]

    bad_utf8 = merge_class_b_file("a.yml", b"a: 1\n", b"\xff\xfe", b"a: 2\n")
    assert bad_utf8.conflicts == ()
    assert bad_utf8.content == b"\xff\xfe" or bad_utf8.warnings


@pytest.mark.parametrize(
    ("relpath", "base", "ours", "theirs"),
    [
        ("x.yml", b"a: 1\n", b"a: 2\n:::bad\n", b"a: 3\n"),
        ("x.toml", b"a = 1\n", b"a = [\n", b"a = 3\n"),
        ("x.json", b'{"a": 1}\n', b"{bad", b'{"a": 3}\n'),
        ("x.properties", b"a=1\n", b"no-separator\n", b"a=3\n"),
    ],
)
def test_unparseable_structured_file_live_wins_with_warning(
    relpath: str, base: bytes, ours: bytes, theirs: bytes
) -> None:
    outcome = merge_class_b_file(relpath, base, ours, theirs)
    assert outcome.conflicts == ()
    assert outcome.content == ours
    assert any("structured parse failed" in w for w in outcome.warnings)


# ---------------------------------------------------------------------------
# 2. Conflict secret redaction & HTTP 409 error contract
# ---------------------------------------------------------------------------


def test_conflict_payload_redacts_secrets_placeholders_and_containers() -> None:
    assert redact_conflict_value("config.yml", "password", "secret123") == REDACTED_LITERAL
    assert (
        redact_conflict_value("config.yml", "password", "${ONX_SECRET_FOO}") == "${ONX_SECRET_FOO}"
    )
    assert redact_conflict_value("config.yml", "password", "none") == "none"

    aws_redacted = redact_conflict_value("x.txt", "lines:1-1", "token=AKIAIOSFODNN7EXAMPLE")
    assert REDACTED_LITERAL in aws_redacted
    assert len(redact_conflict_value("x.txt", "", "a" * 3000)) == 2048

    json_redacted = redact_conflict_value(
        "config/app.json", "", '{\n  "password": "supersecret123"\n}'
    )
    assert "supersecret123" not in json_redacted

    container_redacted = redact_conflict_value(
        "config/app.yml",
        "auth_token",
        {"raw": "ghp_123456789012345678901234567890123456", "password": "hunter2"},
    )
    assert container_redacted == REDACTED_LITERAL

    webhook = redact_conflict_value("x.txt", "", "webhook_url: https://example.com/hook?token=abc")
    assert "https://example.com/hook?token=abc" not in webhook or REDACTED_LITERAL in webhook

    assert redact_conflict_value("x.txt", "redis[id=1].pass", "secret") == REDACTED_LITERAL


def test_merged_file_secret_scan_blocks_commit() -> None:
    with pytest.raises(SecretFileInGitForbiddenError):
        assert_no_secrets("config.yml", b"password: supersecretvalue\n")


@pytest.mark.asyncio
async def test_http_409_error_contract_round_trips_details_and_serializes_dates() -> None:
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/servers/srv-1/versioning/merge",
            "headers": [(b"x-request-id", b"req-1")],
            "query_string": b"",
            "server": ("testserver", 80),
            "client": ("testclient", 50000),
            "scheme": "http",
            "root_path": "",
        }
    )

    conflicts = [
        {
            "path": "config/app.yml",
            "key_path": "a",
            "reason": "scalar-conflict",
            "base": 1,
            "ours": 2,
            "theirs": 3,
        }
    ]
    response = await conflict_error_handler(
        request, MergeConflictError(conflicts=conflicts, warnings=["w"])
    )
    body = json.loads(response.body)
    assert response.status_code == 409
    assert body["code"] == "MERGE_CONFLICT"
    assert body["details"]["conflicts"] == conflicts
    assert body["details"]["warnings"] == ["w"]

    dirty = DirtyWorktreeError(branch="main", details={"dirty_paths": ["a.txt"]})
    dirty_resp = await conflict_error_handler(request, dirty)
    dirty_body = json.loads(dirty_resp.body)
    assert dirty_resp.status_code == 409
    assert dirty_body["code"] == "DIRTY_WORKTREE"
    assert dirty_body["details"]["branch"] == "main"
    assert dirty_body["details"]["dirty_paths"] == ["a.txt"]

    date_exc = MergeConflictError(
        conflicts=[
            {
                "path": "a.yml",
                "key_path": "d",
                "reason": "scalar-conflict",
                "base": date(2026, 1, 2),
                "ours": date(2026, 1, 3),
                "theirs": date(2026, 1, 4),
            }
        ],
        warnings=[],
    )
    date_resp = await conflict_error_handler(request, date_exc)
    assert date_resp.status_code == 409
    assert "2026-01-02" in date_resp.body.decode()


# ---------------------------------------------------------------------------
# 3. Native Git merge command handler
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_native_merge_into_main_allowed_without_force() -> None:
    handler, command, server, context, versioning_repo = _native_handler_context(
        target_branch_name="main",
        protected_branch=None,
        force=False,
        force_reason=None,
        caller_permissions=[],
    )
    with (
        patch.object(merge_commits_mod, "DynamicClassCService") as dyn_cls,
        patch.object(merge_commits_mod, "GitMergeService") as merge_cls,
    ):
        dyn_cls.return_value.list_paths.return_value = frozenset()
        merge_cls.return_value.merge.return_value = _fake_merge_result("main")
        result = await handler._execute_native_git(
            command, server, context, versioning_repo, None, []
        )
    assert result.success is True


@pytest.mark.asyncio
async def test_native_merge_force_bypass_writes_audit_log() -> None:
    branch = ServerBranch(
        id="branch-1",
        server_id="srv-1",
        name="release",
        head_commit_id="a" * 40,
        status=BranchStatus.ACTIVE,
        is_protected=True,
        protection_policy=BranchProtectionPolicy(
            allow_direct_commit=False, allow_force_bypass=True
        ),
    )
    handler, command, server, context, versioning_repo = _native_handler_context(
        target_branch_name="release",
        protected_branch=branch,
        force=True,
        force_reason="hotfix",
        caller_permissions=["admin:full"],
    )
    activity_repo = AsyncMock()
    with (
        patch.object(merge_commits_mod, "DynamicClassCService") as dyn_cls,
        patch.object(merge_commits_mod, "GitMergeService") as merge_cls,
    ):
        dyn_cls.return_value.list_paths.return_value = frozenset()
        merge_cls.return_value.merge.return_value = _fake_merge_result("release")
        result = await handler._execute_native_git(
            command, server, context, versioning_repo, activity_repo, []
        )
    assert result.success is True
    activity_repo.save.assert_awaited_once()
    log = activity_repo.save.await_args.args[0]
    assert log.event_type == "versioning.branch_protection_bypassed"
    assert log.details == {"branch": "release", "reason": "hotfix"}
    assert log.actor_id == "user-1"


@pytest.mark.asyncio
async def test_native_merge_db_cas_failure_raises_conflict() -> None:
    branch = ServerBranch(
        id="branch-1",
        server_id="srv-1",
        name="release",
        head_commit_id="a" * 40,
        status=BranchStatus.ACTIVE,
        is_protected=True,
        protection_policy=BranchProtectionPolicy(
            allow_direct_commit=False, allow_force_bypass=True
        ),
    )
    handler, command, server, context, versioning_repo = _native_handler_context(
        target_branch_name="release",
        protected_branch=branch,
    )
    versioning_repo.advance_branch_head_optimistic.return_value = False
    with (
        patch.object(merge_commits_mod, "DynamicClassCService") as dyn_cls,
        patch.object(merge_commits_mod, "GitMergeService") as merge_cls,
    ):
        dyn_cls.return_value.list_paths.return_value = frozenset()
        merge_cls.return_value.merge.return_value = _fake_merge_result("release")
        with pytest.raises(ConflictError, match="Concurrent merge detected"):
            await handler._execute_native_git(
                command, server, context, versioning_repo, AsyncMock(), []
            )


# ---------------------------------------------------------------------------
# 4. Dynamic Class-C service
# ---------------------------------------------------------------------------


def test_dynamic_class_c_service_requires_layout() -> None:
    with pytest.raises(ValueError, match="HostStateLayout is required"):
        DynamicClassCService(None)


def test_dynamic_class_c_promotion_exemption_auto_demote_and_reset(tmp_path: Path) -> None:
    asyncio.run(seed_server("srv1", "Dynamic", tmp_path / "server"))
    layout = _make_layout(tmp_path)
    svc = DynamicClassCService(layout, session_factory=database._session_factory)
    try:
        server_id = "srv1"
        base = b"a: 1\n"
        live = b"a: 2\n"

        promoted = svc.evaluate_file(
            server_id, "config/foo.yml", live_bytes=live, baseline_bytes=base
        )
        assert promoted.action == "promoted_to_class_c"
        assert "config/foo.yml" in svc.list_paths(server_id)

        exempt = svc.evaluate_file(
            server_id, "server.properties", live_bytes=live, baseline_bytes=base
        )
        assert exempt.action == "exempt"
        assert "server.properties" not in svc.list_paths(server_id)

        demoted = svc.evaluate_file(
            server_id, "config/foo.yml", live_bytes=base, baseline_bytes=base
        )
        assert demoted.action == "auto_returned_to_class_b"
        assert "config/foo.yml" not in svc.list_paths(server_id)

        svc.evaluate_file(server_id, "config/foo.yml", live_bytes=live, baseline_bytes=base)
        assert svc.reset_to_class_b(server_id, "config/foo.yml") is True
        assert svc.reset_to_class_b(server_id, "config/foo.yml") is False
    finally:
        svc.close()


def test_dynamic_class_c_standalone_sync_async_and_multidoc_ast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = _make_layout(tmp_path, "hs")
    base = b"a: 1\n"
    live = b"a: 2\n"

    # Async mode using an explicit in-memory async SQLite factory (file-backed derives sync)
    async_engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    async def _init_mem() -> None:
        async with async_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(
                ServerModel.__table__.insert().values(
                    id="s-async", name="Async", minecraft_version="1.21.1"
                )
            )

    asyncio.run(_init_mem())
    mem_sf = async_sessionmaker(bind=async_engine, expire_on_commit=False)
    asvc = DynamicClassCService(layout, session_factory=mem_sf)
    try:
        assert asvc._is_async is True
        assert asvc.list_paths("s-async") == frozenset()
        assert (
            asvc.evaluate_file(
                "s-async", "config/foo.yml", live_bytes=live, baseline_bytes=base
            ).action
            == "promoted_to_class_c"
        )
        assert "config/foo.yml" in asvc.list_paths("s-async")
    finally:
        asvc.close()
        asyncio.run(async_engine.dispose())

    # Standalone fallback (no factories or global DB) uses its own SQLite vault
    with monkeypatch.context() as mp:
        mp.setattr(database, "_engine", None)
        mp.setattr(database, "_session_factory", None)
        standalone = DynamicClassCService(layout)
        try:
            assert standalone._is_async is False
            assert standalone.list_paths("s-standalone") == frozenset()
            engine = create_engine(f"sqlite:///{layout.root / 'class-c-vault.db'}")
            try:
                with engine.begin() as conn:
                    conn.execute(
                        ServerModel.__table__.insert().values(
                            id="s-standalone", name="Standalone", minecraft_version="1.21.1"
                        )
                    )
            finally:
                engine.dispose()
            assert (
                standalone.evaluate_file(
                    "s-standalone", "config/foo.yml", live_bytes=live, baseline_bytes=base
                ).action
                == "promoted_to_class_c"
            )
            assert "config/foo.yml" in standalone.list_paths("s-standalone")
        finally:
            standalone.close()

    # Explicit sync sessionmaker mode (create only the single required table)
    sync_engine = create_engine(
        f"sqlite:///{(tmp_path / 'dcc.db').as_posix()}",
        connect_args={"check_same_thread": False},
    )
    ServerDynamicClassCModel.__table__.create(sync_engine)
    sf = sessionmaker(bind=sync_engine, expire_on_commit=False)
    sync_svc = DynamicClassCService(layout, sync_session_factory=sf)
    try:
        assert sync_svc._is_async is False
        assert sync_svc.list_paths("s-sync") == frozenset()
    finally:
        sync_svc.close()
        sync_engine.dispose()

    # Multi-document YAML canonical AST hashing
    ok, sha = canonical_config_ast_sha256("x.yml", b"a: 1\n---\nb: 2\n")
    assert ok is True and sha is not None


class _FakeDynamicClassCService:
    """Stand-in for DynamicClassCService returning fixed real entries."""

    entries: dict[str, list[DynamicClassCEntry]] = {}
    seen_layout: object = None
    seen_server_id: str | None = None

    def __init__(self, layout: object) -> None:
        type(self).seen_layout = layout

    def list_entries(self, server_id: str) -> list[DynamicClassCEntry]:
        type(self).seen_server_id = server_id
        return list(type(self).entries.get(server_id, []))


def _patch_dynamic_class_c_list(
    monkeypatch: pytest.MonkeyPatch,
    entries: list[DynamicClassCEntry],
) -> SimpleNamespace:
    layout = SimpleNamespace(name="fake-layout")
    _FakeDynamicClassCService.entries = {"srv-dcc": entries}
    _FakeDynamicClassCService.seen_layout = None
    _FakeDynamicClassCService.seen_server_id = None
    monkeypatch.setattr(
        "app.core.host_state.resolve_host_state_layout", lambda: layout
    )
    monkeypatch.setattr(
        "app.modules.versioning.infrastructure.dynamic_class_c.DynamicClassCService",
        _FakeDynamicClassCService,
    )
    return layout


@pytest.mark.asyncio
async def test_list_dynamic_class_c_populated_entry_without_main_commit_sha(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    promoted_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    entry = DynamicClassCEntry(
        id="entry-1",
        server_id="srv-dcc",
        relpath="config/foo.yml",
        reason="ast_diverged",
        baseline_ast_sha256="a" * 64,
        live_ast_sha256="b" * 64,
        promoted_at=promoted_at,
        updated_at=promoted_at,
    )
    # The actual infrastructure entry has no main_commit_sha attribute;
    # the endpoint must not dereference it (response field defaults to None).
    assert not hasattr(entry, "main_commit_sha")
    assert not hasattr(entry, "ast_node_summary")
    layout = _patch_dynamic_class_c_list(monkeypatch, [entry])

    result = await list_dynamic_class_c(
        server_id="srv-dcc", _current_user={"sub": "tester"}
    )

    assert _FakeDynamicClassCService.seen_layout is layout
    assert _FakeDynamicClassCService.seen_server_id == "srv-dcc"
    assert len(result) == 1
    assert result[0].server_id == "srv-dcc"
    assert result[0].relpath == "config/foo.yml"
    assert result[0].promoted_at == "2026-01-02T03:04:05+00:00"
    assert result[0].main_commit_sha is None
    assert result[0].ast_Node_summary is None


@pytest.mark.asyncio
async def test_list_dynamic_class_c_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_dynamic_class_c_list(monkeypatch, [])

    result = await list_dynamic_class_c(
        server_id="srv-dcc", _current_user={"sub": "tester"}
    )

    assert _FakeDynamicClassCService.seen_server_id == "srv-dcc"
    assert result == []


# ---------------------------------------------------------------------------
# 5. Real native Git integration for GitMergeService (POSIX-only)
# ---------------------------------------------------------------------------


@POSIX_ONLY
def test_git_merge_dirty_target_and_source_worktree_refused(
    git_env: tuple[HostStateLayout, Path, Path, str, str, Path],
) -> None:
    layout, root, repo_git, main_sha, feature_sha, feature_wt = git_env
    main_wt = root / ".onx" / "worktrees" / "main"
    before = _refs(repo_git)

    (main_wt / "config" / "app.yml").write_text("a: 99\nb: 2\n", encoding="utf-8")
    with pytest.raises(DirtyWorktreeError) as excinfo:
        GitMergeService(layout).merge(
            server_id="srv-1",
            server_root=root,
            target_branch_name="main",
            parent_commit_ids=[main_sha, feature_sha],
            message="merge",
        )
    assert excinfo.value.details["branch"] == "main"
    assert excinfo.value.details["dirty_paths"]
    assert _refs(repo_git) == before

    _wt_git(main_wt, "checkout", "--", "config/app.yml")
    (feature_wt / "config" / "app.yml").write_text("a: 98\nb: 2\n", encoding="utf-8")
    with pytest.raises(DirtyWorktreeError) as excinfo:
        GitMergeService(layout).merge(
            server_id="srv-1",
            server_root=root,
            target_branch_name="main",
            parent_commit_ids=[main_sha, "feature"],
            message="merge",
        )
    assert excinfo.value.details["branch"] == "feature"
    assert _refs(repo_git) == before


@POSIX_ONLY
def test_git_merge_conflict_makes_zero_writes(
    git_env: tuple[HostStateLayout, Path, Path, str, str, Path],
) -> None:
    layout, root, repo_git, _main_sha, _feature_sha, feature_wt = git_env
    main_wt = root / ".onx" / "worktrees" / "main"
    main_head = _commit_file(main_wt, "config/app.yml", "a: 100\nb: 2\n", "main edit")
    feature_head = _commit_file(feature_wt, "config/app.yml", "a: 200\nb: 2\n", "feature edit")
    before_refs = _refs(repo_git)
    before_head = _wt_git(main_wt, "rev-parse", "HEAD").stdout.strip()
    before_bytes = (main_wt / "config" / "app.yml").read_bytes()

    with pytest.raises(MergeConflictError) as excinfo:
        GitMergeService(layout).merge(
            server_id="srv-1",
            server_root=root,
            target_branch_name="main",
            parent_commit_ids=[main_head, feature_head],
            message="conflicting merge",
        )
    assert excinfo.value.details["conflicts"]
    assert _refs(repo_git) == before_refs
    assert _wt_git(main_wt, "rev-parse", "HEAD").stdout.strip() == before_head
    assert (main_wt / "config" / "app.yml").read_bytes() == before_bytes
    for path in main_wt.rglob("*"):
        if path.is_file() and ".git" not in path.parts:
            assert b"<<<<<<<" not in path.read_bytes()


@POSIX_ONLY
def test_git_merge_clean_creates_two_parent_commit_and_syncs_worktree(
    git_env: tuple[HostStateLayout, Path, Path, str, str, Path],
) -> None:
    layout, root, repo_git, _main_sha, _feature_sha, feature_wt = git_env
    main_wt = root / ".onx" / "worktrees" / "main"
    main_head = _commit_file(main_wt, "config/app.yml", "a: 5\nb: 2\n", "main edit")
    feature_head = _commit_file(feature_wt, "config/app.yml", "a: 1\nb: 20\n", "feature edit")

    result = GitMergeService(layout).merge(
        server_id="srv-1",
        server_root=root,
        target_branch_name="main",
        parent_commit_ids=[main_head, feature_head],
        message="clean merge",
    )
    assert len(result.commit_id) == 40
    assert result.parent_commit_ids == (main_head, feature_head)
    assert "config/app.yml" in result.changed_files
    assert _git(repo_git, "rev-parse", "refs/heads/main").stdout.strip() == result.commit_id
    parents = [
        line
        for line in _git(repo_git, "cat-file", "-p", result.commit_id).stdout.splitlines()
        if line.startswith("parent ")
    ]
    assert parents == [f"parent {main_head}", f"parent {feature_head}"]
    assert _wt_git(main_wt, "rev-parse", "HEAD").stdout.strip() == result.commit_id
    assert (main_wt / "config" / "app.yml").read_text(encoding="utf-8") == "a: 5\nb: 20\n"


@POSIX_ONLY
def test_git_merge_deletion_is_not_resurrected_as_empty_blob(
    git_env: tuple[HostStateLayout, Path, Path, str, str, Path],
) -> None:
    layout, root, repo_git, _main_sha, _feature_sha, _feature_wt = git_env
    main_wt = root / ".onx" / "worktrees" / "main"
    (main_wt / "mods").mkdir(exist_ok=True)
    (main_wt / "mods" / "old.jar").write_bytes(b"jar-bytes")
    _wt_git(main_wt, "add", "--", "mods/old.jar")
    _wt_git(main_wt, "commit", "-m", "track legacy jar")

    legacy = GitBranchService(layout).create_branch("srv-1", root, "legacy", start_point="main")
    _wt_git(main_wt, "rm", "mods/old.jar")
    _wt_git(main_wt, "commit", "-m", "delete jar on main")
    _wt_git(legacy.worktree_path, "rm", "mods/old.jar")
    _wt_git(legacy.worktree_path, "commit", "-m", "delete jar on feature")
    main_head = _wt_git(main_wt, "rev-parse", "HEAD").stdout.strip()
    legacy_head = _wt_git(legacy.worktree_path, "rev-parse", "HEAD").stdout.strip()

    result = GitMergeService(layout).merge(
        server_id="srv-1",
        server_root=root,
        target_branch_name="main",
        parent_commit_ids=[main_head, legacy_head],
        message="delete both",
    )
    tree = _git(repo_git, "ls-tree", "-r", "--name-only", result.commit_id).stdout
    assert "mods/old.jar" not in tree.splitlines()
    assert not (main_wt / "mods" / "old.jar").exists()


@POSIX_ONLY
def test_git_merge_skips_dynamic_class_c_paths_with_warning(
    git_env: tuple[HostStateLayout, Path, Path, str, str, Path],
) -> None:
    layout, root, repo_git, main_sha, _feature_sha, feature_wt = git_env
    feature_head = _commit_file(
        feature_wt,
        "plugins/dyn/config.yml",
        "runtime: true\n",
        "add runtime path",
    )
    result = GitMergeService(layout).merge(
        server_id="srv-1",
        server_root=root,
        target_branch_name="main",
        parent_commit_ids=[main_sha, feature_head],
        message="skip class c",
        dynamic_class_c={"plugins/dyn/config.yml"},
    )
    tree = _git(repo_git, "ls-tree", "-r", "--name-only", result.commit_id).stdout
    assert "plugins/dyn/config.yml" not in tree.splitlines()
    assert (
        "'plugins/dyn/config.yml' is classified as Class C and was excluded "
        "from the merged Git tree"
    ) in result.warnings


def _commit_bytes(worktree: Path, relpath: str, content: bytes, message: str) -> str:
    path = worktree / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    _wt_git(worktree, "add", "--", relpath)
    _wt_git(worktree, "commit", "-m", message)
    return _wt_git(worktree, "rev-parse", "HEAD").stdout.strip()


@POSIX_ONLY
def test_git_merge_jar_changed_on_one_side_uses_oid_fast_path_and_keeps_bytes(
    git_env: tuple[HostStateLayout, Path, Path, str, str, Path],
) -> None:
    layout, root, repo_git, _main_sha, _feature_sha, _feature_wt = git_env
    main_wt = root / ".onx" / "worktrees" / "main"
    jar_v1 = b"PK\x03\x04sample-jar-v1\x00\xff"
    jar_v2 = b"PK\x03\x04sample-jar-v2\x00\xfe"
    main_head = _commit_bytes(main_wt, "plugins/sample.jar", jar_v1, "add jar v1")
    jar_branch = GitBranchService(layout).create_branch(
        "srv-1", root, "jarfeat", start_point="main"
    )
    feature_head = _commit_bytes(jar_branch.worktree_path, "plugins/sample.jar", jar_v2, "jar v2")

    jar_v1_oid = _git(repo_git, "rev-parse", f"{main_head}:plugins/sample.jar").stdout.strip()
    jar_v2_oid = _git(repo_git, "rev-parse", f"{feature_head}:plugins/sample.jar").stdout.strip()
    config_oid = _git(repo_git, "rev-parse", f"{main_head}:config/app.yml").stdout.strip()

    svc = GitMergeService(layout)
    cat_blob_oids: list[str] = []
    original_run_git = svc._run_git

    def _spy_run_git(args, **kwargs):  # type: ignore[no-untyped-def]
        if "cat-file" in args and "blob" in args:
            cat_blob_oids.append(str(args[-1]))
        return original_run_git(args, **kwargs)

    svc._run_git = _spy_run_git  # type: ignore[method-assign]
    result = svc.merge(
        server_id="srv-1",
        server_root=root,
        target_branch_name="main",
        parent_commit_ids=[main_head, feature_head],
        message="merge one-sided jar",
    )
    assert (main_wt / "plugins" / "sample.jar").read_bytes() == jar_v2
    assert jar_v1_oid not in cat_blob_oids
    assert jar_v2_oid not in cat_blob_oids
    assert config_oid not in cat_blob_oids
    assert "plugins/sample.jar" in result.changed_files


@POSIX_ONLY
def test_git_merge_jar_changed_on_both_sides_conflicts_without_corruption(
    git_env: tuple[HostStateLayout, Path, Path, str, str, Path],
) -> None:
    layout, root, repo_git, _main_sha, _feature_sha, _feature_wt = git_env
    main_wt = root / ".onx" / "worktrees" / "main"
    jar_v1 = b"PK\x03\x04v1\x00"
    jar_v2 = b"PK\x03\x04v2-main\x00"
    jar_v3 = b"PK\x03\x04v3-feature\x00"
    _commit_bytes(main_wt, "plugins/sample.jar", jar_v1, "add jar v1")
    jar_branch = GitBranchService(layout).create_branch(
        "srv-1", root, "jarboth", start_point="main"
    )
    main_head = _commit_bytes(main_wt, "plugins/sample.jar", jar_v2, "jar v2 on main")
    feature_head = _commit_bytes(jar_branch.worktree_path, "plugins/sample.jar", jar_v3, "jar v3")
    before_refs = _refs(repo_git)

    with pytest.raises(MergeConflictError) as excinfo:
        GitMergeService(layout).merge(
            server_id="srv-1",
            server_root=root,
            target_branch_name="main",
            parent_commit_ids=[main_head, feature_head],
            message="conflicting jar merge",
        )
    conflict_paths = {c["path"]: c["reason"] for c in excinfo.value.details["conflicts"]}
    assert conflict_paths.get("plugins/sample.jar") == "binary-conflict"
    assert _refs(repo_git) == before_refs
    assert (main_wt / "plugins" / "sample.jar").read_bytes() == jar_v2


@POSIX_ONLY
def test_git_merge_jar_delete_modify_conflicts(
    git_env: tuple[HostStateLayout, Path, Path, str, str, Path],
) -> None:
    layout, root, repo_git, _main_sha, _feature_sha, _feature_wt = git_env
    main_wt = root / ".onx" / "worktrees" / "main"
    _commit_bytes(main_wt, "plugins/sample.jar", b"PK\x03\x04v1\x00", "add jar v1")
    jar_branch = GitBranchService(layout).create_branch(
        "srv-1", root, "jardel", start_point="main"
    )
    _wt_git(main_wt, "rm", "plugins/sample.jar")
    _wt_git(main_wt, "commit", "-m", "delete jar on main")
    main_head = _wt_git(main_wt, "rev-parse", "HEAD").stdout.strip()
    feature_head = _commit_bytes(
        jar_branch.worktree_path, "plugins/sample.jar", b"PK\x03\x04v2\x00", "modify jar"
    )

    with pytest.raises(MergeConflictError) as excinfo:
        GitMergeService(layout).merge(
            server_id="srv-1",
            server_root=root,
            target_branch_name="main",
            parent_commit_ids=[main_head, feature_head],
            message="delete modify jar",
        )
    conflict_paths = {c["path"]: c["reason"] for c in excinfo.value.details["conflicts"]}
    assert conflict_paths.get("plugins/sample.jar") == "binary-conflict"


@POSIX_ONLY
def test_git_merge_retry_returns_existing_commit_without_duplicate(
    git_env: tuple[HostStateLayout, Path, Path, str, str, Path],
) -> None:
    layout, root, repo_git, _main_sha, _feature_sha, feature_wt = git_env
    main_wt = root / ".onx" / "worktrees" / "main"
    main_head = _commit_file(main_wt, "config/app.yml", "a: 5\nb: 2\n", "main edit")
    feature_head = _commit_file(feature_wt, "config/app.yml", "a: 1\nb: 20\n", "feature edit")
    svc = GitMergeService(layout)
    first = svc.merge(
        server_id="srv-1",
        server_root=root,
        target_branch_name="main",
        parent_commit_ids=[main_head, feature_head],
        message="clean merge",
    )
    retried = svc.merge(
        server_id="srv-1",
        server_root=root,
        target_branch_name="main",
        parent_commit_ids=[main_head, feature_head],
        message="clean merge",
    )
    assert retried.commit_id == first.commit_id
    assert _git(repo_git, "rev-parse", "refs/heads/main").stdout.strip() == first.commit_id


def test_lockfile_serialization_failure_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.versioning.infrastructure import merge_engine as merge_engine_mod

    def _boom(_lf):  # type: ignore[no-untyped-def]
        raise ValueError("cannot serialize")

    monkeypatch.setattr(merge_engine_mod, "dump_lockfile", _boom)
    shared = _lockfile()
    extra = replace(shared.files[0], path="plugins/other.jar")
    outcome = merge_lockfile_bytes(
        "onx-jars.lock.json",
        _lockfile_bytes(),
        dump_lockfile(_empty_lockfile()),
        dump_lockfile(replace(shared, files=(*shared.files, extra))),
    )
    assert outcome.content is None
    assert len(outcome.conflicts) == 1
    assert outcome.conflicts[0].reason == "lockfile-serialization-failed"


@pytest.mark.asyncio
async def test_native_merge_db_cas_failure_rolls_back_git_ref() -> None:
    branch = ServerBranch(
        id="branch-1",
        server_id="srv-1",
        name="release",
        head_commit_id="a" * 40,
        status=BranchStatus.ACTIVE,
        is_protected=True,
        protection_policy=BranchProtectionPolicy(
            allow_direct_commit=False, allow_force_bypass=True
        ),
    )
    handler, command, server, context, versioning_repo = _native_handler_context(
        target_branch_name="release",
        protected_branch=branch,
    )
    versioning_repo.advance_branch_head_optimistic.return_value = False
    with (
        patch.object(merge_commits_mod, "DynamicClassCService") as dyn_cls,
        patch.object(merge_commits_mod, "GitMergeService") as merge_cls,
    ):
        dyn_cls.return_value.list_paths.return_value = frozenset()
        merge_cls.return_value.merge.return_value = _fake_merge_result("release")
        merge_cls.return_value.resolve_commit_ref.return_value = None
        merge_cls.return_value.existing_merge_result.return_value = None
        with pytest.raises(ConflictError, match="Concurrent merge detected"):
            await handler._execute_native_git(
                command, server, context, versioning_repo, AsyncMock(), []
            )
    rollback_call = merge_cls.return_value.rollback_ref.call_args
    assert rollback_call is not None
    assert rollback_call.kwargs["from_sha"] == "c" * 40
    assert rollback_call.kwargs["to_sha"] == "a" * 40


@pytest.mark.asyncio
async def test_db_only_merge_accepts_branch_name_parents() -> None:
    from app.modules.versioning.domain.value_objects import CommitManifest

    manifest = CommitManifest(server_type="paper", minecraft_version="1.20.4")
    main_commit = SimpleNamespace(
        id="head-main", server_id="srv-1", manifest=manifest, world_snapshot_id=None
    )
    feat_commit = SimpleNamespace(
        id="head-feat", server_id="srv-1", manifest=manifest, world_snapshot_id=None
    )
    commits = {"head-main": main_commit, "head-feat": feat_commit}
    branches = {
        "main": SimpleNamespace(
            id="br-main",
            name="main",
            status=BranchStatus.ACTIVE,
            is_protected=False,
            protection_policy=BranchProtectionPolicy(),
            head_commit_id="head-main",
        ),
        "feat": SimpleNamespace(
            id="br-feat",
            name="feat",
            status=BranchStatus.ACTIVE,
            is_protected=False,
            protection_policy=BranchProtectionPolicy(),
            head_commit_id="head-feat",
        ),
    }
    versioning_repo = AsyncMock()
    versioning_repo.get_branch_by_name.side_effect = lambda _sid, name: branches.get(name)
    versioning_repo.get_commit.side_effect = lambda cid: commits.get(cid)
    versioning_repo.get_commit_parents.return_value = []
    versioning_repo.advance_branch_head_optimistic.return_value = True
    server_repo = AsyncMock()
    server_repo.get.return_value = SimpleNamespace(server_type="paper", minecraft_version="1.20.4")
    command = MergeCommitsCommand(
        server_id="srv-1",
        target_branch_name="main",
        parent_commit_ids=["main", "feat"],
        message="merge by branch names",
    )
    handler = MergeCommitsHandler()
    with patch.object(merge_commits_mod, "git_branch_context", return_value=None):
        result = await handler._execute(command, server_repo, versioning_repo, AsyncMock(), [])
    assert result.success is True
    assert result.details["parent_commit_ids"] == ["head-main", "head-feat"]
    saved_commit = versioning_repo.save_commit.await_args.args[0]
    assert saved_commit.parent_commit_ids == ["head-main", "head-feat"]


# ---------------------------------------------------------------------------
# 6. Advanced versioning HTTP routes & live state (POSIX-only)
# ---------------------------------------------------------------------------


@POSIX_ONLY
@pytest.mark.asyncio
async def test_versioning_route_permissions_401_403_200(
    advanced_http_env: tuple[AsyncClient, Path, Path, dict[str, str]],
) -> None:
    client, _root, _worktree, admin_header = advanced_http_env
    await seed_user("u-readonly", "readonly_user", role="viewer")
    read_header = await seed_api_key("u-readonly", ["server:version:read"])

    # Unauthenticated GET & POST -> 401
    assert (await client.get(f"/api/v1/servers/{SERVER_ID}/versioning/refresh")).status_code == 401
    assert (
        await client.post(
            f"/api/v1/servers/{SERVER_ID}/versioning/commits",
            json={"message": "x", "branch_name": "feat"},
        )
    ).status_code == 401

    # Insufficient permission -> 403
    assert (
        await client.post(
            f"/api/v1/servers/{SERVER_ID}/versioning/commits",
            json={"message": "x", "branch_name": "feat"},
            headers=read_header,
        )
    ).status_code == 403

    # Authorized admin -> 200
    assert (
        await client.get(
            f"/api/v1/servers/{SERVER_ID}/versioning/refresh",
            headers=admin_header,
        )
    ).status_code == 200


@POSIX_ONLY
@pytest.mark.asyncio
async def test_native_git_commit_history_merge_diff_and_tags_e2e(
    advanced_http_env: tuple[AsyncClient, Path, Path, dict[str, str]],
) -> None:
    client, _root, _worktree, header = advanced_http_env

    # Edit Class-B file on feat and commit
    res = await client.put(
        f"/api/v1/servers/{SERVER_ID}/files/content",
        params={"branch": "feat", "path": "config/app.yml"},
        json={"content": "enabled: false\n"},
        headers=header,
    )
    assert res.status_code == 200

    res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits",
        json={"message": "feat change", "branch_name": "feat"},
        headers=header,
    )
    assert res.status_code in (200, 201), res.text

    # Branch history & commits query
    res = await client.get(
        f"/api/v1/servers/{SERVER_ID}/versioning/branches/feat/history",
        headers=header,
    )
    assert res.status_code == 200
    commits_feat = res.json()
    assert len(commits_feat) >= 1
    feat_commit = commits_feat[0]["id"]

    res = await client.get(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits",
        params={"branch": "feat"},
        headers=header,
    )
    assert res.status_code == 200
    assert len(res.json()) >= 1

    # Merge working branch into main succeeds without force bypass
    res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits/merge",
        json={
            "target_branch_name": "main",
            "source_branch_name": "feat",
            "message": "merge feat",
        },
        headers=header,
    )
    assert res.status_code in (200, 201), res.text

    res = await client.get(
        f"/api/v1/servers/{SERVER_ID}/versioning/branches/main/history",
        headers=header,
    )
    assert res.status_code == 200
    main_commit = res.json()[0]["id"] if res.json() else feat_commit

    # Diff & tags
    res = await client.get(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits/diff",
        params={"from": feat_commit, "to": main_commit},
        headers=header,
    )
    assert res.status_code == 200

    res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/tags",
        json={"name": "v1", "commit_id": main_commit},
        headers=header,
    )
    assert res.status_code in (200, 201), res.text

    res = await client.get(
        f"/api/v1/servers/{SERVER_ID}/versioning/tags",
        headers=header,
    )
    assert res.status_code == 200
    assert any(t["name"] == "v1" for t in res.json())


@POSIX_ONLY
@pytest.mark.asyncio
async def test_refresh_rollback_confirm_and_release_pins_e2e(
    advanced_http_env: tuple[AsyncClient, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _root, _worktree, header = advanced_http_env
    from app.modules.versioning.domain.runtime_liveness import RuntimeLiveness, RuntimeState
    from app.modules.versioning.infrastructure import runtime_adapters

    class _FakeDockerRuntime:
        """Hermetic ServerRuntimePort stub exercising real export, swap, journal & pins."""

        def __init__(self, **_kwargs: object) -> None:
            self._running = False
            self._refresh_start: datetime | None = None
            self._allow_journal_id: str | None = None

        def mark_refresh_start(self, started_at: datetime) -> None:
            self._refresh_start = started_at

        def prepare_start(self, journal_id: str) -> None:
            self._allow_journal_id = journal_id

        def runtime_liveness(self) -> RuntimeLiveness:
            if self._running:
                return RuntimeLiveness(RuntimeState.RUNNING, identity="test-container")
            return RuntimeLiveness(RuntimeState.STOPPED)

        def stop(self, *, expected_identity: str | None = None) -> bool:
            assert expected_identity in (None, "test-container")
            self._running = False
            return True

        def start(self) -> bool:
            self._running = True
            return True

        def process_alive(self) -> bool:
            return self._running

        def boot_log(self) -> str:
            return 'Done (0.1s)! For help, type "help"\n'

        def ready(self) -> bool:
            return self._running

    monkeypatch.setattr(runtime_adapters, "DockerServerRuntimeAdapter", _FakeDockerRuntime)

    async def deploy() -> Response:
        endpoint = f"/api/v1/servers/{SERVER_ID}/versioning/refresh"
        preview = await client.get(f"{endpoint}/preview", headers=header)
        assert preview.status_code == 200, preview.text
        review = preview.json()
        return await client.post(
            endpoint,
            json={
                "retention_policy": "until_confirm",
                "edit_selection": {
                    "preview_id": review["preview_id"],
                    "choices": {
                        item["path"]: "saved"
                        for item in review["entries"]
                        if item["action"] == "conflict"
                    },
                },
            },
            headers=header,
        )

    res = await deploy()
    assert res.status_code == 200, res.text
    journal_id = res.json()["journal_id"]

    state = await client.get(
        f"/api/v1/servers/{SERVER_ID}/versioning/refresh",
        headers=header,
    )
    assert state.status_code == 200
    assert state.json()["latest_journal"]["phase"] == "COMPLETED"
    assert state.json()["can_confirm_upgrade"] is True
    assert state.json()["can_rollback"] is True

    # Rollback from completed
    res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/rollback",
        json={"journal_id": journal_id},
        headers=header,
    )
    assert res.status_code == 200, res.text

    # Second refresh then confirm upgrade
    res = await deploy()
    assert res.status_code == 200, res.text
    journal_id2 = res.json()["journal_id"]

    res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/upgrade/confirm",
        json={"journal_id": journal_id2},
        headers=header,
    )
    assert res.status_code == 200, res.text
    assert res.json()["phase"] == "UPGRADE_CONFIRMED"

    # Release pins on rolled-back journal
    res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/refresh/release-pins",
        json={"journal_id": journal_id},
        headers=header,
    )
    assert res.status_code == 200, res.text


@POSIX_ONLY
@pytest.mark.asyncio
async def test_versioning_settings_retention_validation_and_normalization(
    advanced_http_env: tuple[AsyncClient, Path, Path, dict[str, str]],
) -> None:
    client, _root, _worktree, header = advanced_http_env

    res = await client.get(
        f"/api/v1/servers/{SERVER_ID}/versioning/settings",
        headers=header,
    )
    assert res.status_code == 200
    assert res.json()["previous_tree_retention"] == "24h"

    for raw, expected in (
        ("until_confirm", "until_confirm"), (24, "24h"), ("48h", "48h"),
        ("until_health_gate", "until_health_gate"), ("72h", "72h"),
    ):
        res = await client.put(
            f"/api/v1/servers/{SERVER_ID}/versioning/settings",
            json={"previous_tree_retention": raw},
            headers=header,
        )
        assert res.status_code == 200, res.text
        assert res.json()["previous_tree_retention"] == expected
        saved = await client.get(f"/api/v1/servers/{SERVER_ID}/versioning/settings", headers=header)
        assert saved.json()["previous_tree_retention"] == expected

    for bad in (0, 169, "invalid"):
        res = await client.put(
            f"/api/v1/servers/{SERVER_ID}/versioning/settings",
            json={"previous_tree_retention": bad},
            headers=header,
        )
        assert res.status_code == 422


@POSIX_ONLY
@pytest.mark.asyncio
async def test_live_state_list_read_and_stopped_write_guards(
    advanced_http_env: tuple[AsyncClient, Path, Path, dict[str, str]],
) -> None:
    client, _root, _worktree, header = advanced_http_env

    listed = await client.get(
        f"/api/v1/servers/{SERVER_ID}/files/live-state",
        headers=header,
    )
    assert listed.status_code == 200
    assert "/whitelist.json" in [i["path"] for i in listed.json()["items"]]

    read_ok = await client.get(
        f"/api/v1/servers/{SERVER_ID}/files/live-state/content",
        params={"path": "/whitelist.json"},
        headers=header,
    )
    assert read_ok.status_code == 200

    write_stopped = await client.put(
        f"/api/v1/servers/{SERVER_ID}/files/live-state/content",
        json={"path": "/whitelist.json", "content": '["a"]\n'},
        headers=header,
    )
    assert write_stopped.status_code == 200
    assert write_stopped.json()["rcon_flushed"] is False

    # Non-Class-C and secret files rejected
    assert (
        await client.get(
            f"/api/v1/servers/{SERVER_ID}/files/live-state/content",
            params={"path": "/server.properties"},
            headers=header,
        )
    ).status_code == 403
    assert (
        await client.get(
            f"/api/v1/servers/{SERVER_ID}/files/live-state/content",
            params={"path": "/.env"},
            headers=header,
        )
    ).status_code in (403, 422)


@POSIX_ONLY
@pytest.mark.asyncio
async def test_live_state_rcon_flock_and_status_guards(
    advanced_http_env: tuple[AsyncClient, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fcntl

    client, root, _worktree, header = advanced_http_env

    # session.lock flock held -> 409
    world = root / "world"
    world.mkdir(exist_ok=True)
    lock = world / "session.lock"
    lock.write_bytes(b"")
    with lock.open("rb") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            res = await client.put(
                f"/api/v1/servers/{SERVER_ID}/files/live-state/content",
                json={"path": "/whitelist.json", "content": "[]\n"},
                headers=header,
            )
            assert res.status_code == 409
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    # STARTING -> 409
    await _set_server_fields(SERVER_ID, status="STARTING")
    res = await client.put(
        f"/api/v1/servers/{SERVER_ID}/files/live-state/content",
        json={"path": "/whitelist.json", "content": "[]\n"},
        headers=header,
    )
    assert res.status_code == 409

    # RUNNING RCON flush + reload success -> 200
    class _OkProvider:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def execute_command(self, _handle: object, cmd: str) -> str:
            self.calls.append(cmd)
            return "ok"

    ok_prov = _OkProvider()
    monkeypatch.setattr(provmod.provider_factory, "get", lambda _name: ok_prov)
    await _set_server_fields(SERVER_ID, status="RUNNING")

    res = await client.put(
        f"/api/v1/servers/{SERVER_ID}/files/live-state/content",
        json={"path": "/whitelist.json", "content": '["x"]\n'},
        headers=header,
    )
    assert res.status_code == 200, res.text
    assert res.json()["rcon_flushed"] is True
    assert res.json()["rcon_reloaded"] is True
    assert res.json()["reload_command"] == "whitelist reload"
    assert "save-all flush" in ok_prov.calls
    assert "whitelist reload" in ok_prov.calls

    # RCON flush failure -> 409 with zero disk change
    class _FailFlushProvider:
        async def execute_command(self, _handle: object, cmd: str) -> str:
            if cmd == "save-all flush":
                raise RuntimeError("boom")
            return "ok"

    monkeypatch.setattr(provmod.provider_factory, "get", lambda _name: _FailFlushProvider())
    target = root / "whitelist.json"
    target.write_text('["x"]\n', encoding="utf-8")
    before = target.read_text(encoding="utf-8")

    res = await client.put(
        f"/api/v1/servers/{SERVER_ID}/files/live-state/content",
        json={"path": "/whitelist.json", "content": '["y"]\n'},
        headers=header,
    )
    assert res.status_code == 409
    assert target.read_text(encoding="utf-8") == before

    # Arbitrary reload_command -> 422
    monkeypatch.setattr(provmod.provider_factory, "get", lambda _name: ok_prov)
    res = await client.put(
        f"/api/v1/servers/{SERVER_ID}/files/live-state/content",
        json={
            "path": "/whitelist.json",
            "content": '["z"]\n',
            "reload_command": "op attacker",
        },
        headers=header,
    )
    assert res.status_code == 422


@POSIX_ONLY
@pytest.mark.asyncio
async def test_live_state_world_writable_false_and_content_error_codes(
    advanced_http_env: tuple[AsyncClient, Path, Path, dict[str, str]],
) -> None:
    client, root, _worktree, header = advanced_http_env

    # Dynamic Class-C file inside world/* must report writable=False
    world_dir = root / "world"
    world_dir.mkdir(parents=True, exist_ok=True)
    (world_dir / "custom.json").write_text('{"ok": true}\n', encoding="utf-8")
    assert database._session_factory is not None
    async with database._session_factory() as session:
        session.add(
            ServerDynamicClassCModel(
                id=str(uuid.uuid4()),
                server_id=SERVER_ID,
                relpath="world/custom.json",
                reason="test",
            )
        )
        await session.commit()

    res = await client.get(
        f"/api/v1/servers/{SERVER_ID}/files/live-state",
        params={"path": "/world"},
        headers=header,
    )
    assert res.status_code == 200, res.text
    by_path = {item["path"]: item for item in res.json()["items"]}
    assert "/world/custom.json" in by_path
    assert by_path["/world/custom.json"]["writable"] is False

    # Symlink escape in read_live_state_content -> 403
    outside = root.parent / "outside-secret.json"
    outside.write_text('{"secret": 1}\n', encoding="utf-8")
    wl = root / "whitelist.json"
    wl.unlink()
    os.symlink(outside, wl)
    assert (
        await client.get(
            f"/api/v1/servers/{SERVER_ID}/files/live-state/content",
            params={"path": "/whitelist.json"},
            headers=header,
        )
    ).status_code == 403

    # Directory target in read_live_state_content -> 400
    wl.unlink()
    wl.mkdir()
    assert (
        await client.get(
            f"/api/v1/servers/{SERVER_ID}/files/live-state/content",
            params={"path": "/whitelist.json"},
            headers=header,
        )
    ).status_code == 400


@POSIX_ONLY
@pytest.mark.asyncio
async def test_class_c_snapshots_and_dynamic_reset_e2e(
    advanced_http_env: tuple[AsyncClient, Path, Path, dict[str, str]],
) -> None:
    client, _root, _worktree, header = advanced_http_env

    # Create & list snapshot
    created = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/class-c/snapshots",
        json={"pinned": False},
        headers=header,
    )
    assert created.status_code in (200, 201), created.text
    snap_id = created.json()["snapshot_id"]

    listed = await client.get(
        f"/api/v1/servers/{SERVER_ID}/versioning/class-c/snapshots",
        headers=header,
    )
    assert listed.status_code == 200
    assert any(s["snapshot_id"] == snap_id for s in listed.json())

    # Restore while RUNNING -> 409; while STOPPED -> 200
    await _set_server_fields(SERVER_ID, status="RUNNING")
    assert (
        await client.post(
            f"/api/v1/servers/{SERVER_ID}/versioning/class-c/snapshots/{snap_id}/restore",
            headers=header,
        )
    ).status_code == 409

    await _set_server_fields(SERVER_ID, status="STOPPED")
    assert (
        await client.post(
            f"/api/v1/servers/{SERVER_ID}/versioning/class-c/snapshots/{snap_id}/restore",
            headers=header,
        )
    ).status_code == 200

    # Pinned snapshot delete -> 409; unpinned delete -> 200
    pinned = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/class-c/snapshots",
        json={"pinned": True},
        headers=header,
    )
    assert pinned.status_code in (200, 201)
    pinned_id = pinned.json()["snapshot_id"]
    assert (
        await client.delete(
            f"/api/v1/servers/{SERVER_ID}/versioning/class-c/snapshots/{pinned_id}",
            headers=header,
        )
    ).status_code == 409
    assert (
        await client.delete(
            f"/api/v1/servers/{SERVER_ID}/versioning/class-c/snapshots/{snap_id}",
            headers=header,
        )
    ).status_code == 200

    # Dynamic Class-C list & reset path validation
    assert (
        await client.get(
            f"/api/v1/servers/{SERVER_ID}/versioning/class-c/dynamic",
            headers=header,
        )
    ).status_code == 200
    assert (
        await client.post(
            f"/api/v1/servers/{SERVER_ID}/versioning/class-c/dynamic/reset",
            json={"path": "../evil"},
            headers=header,
        )
    ).status_code == 422
    assert (
        await client.post(
            f"/api/v1/servers/{SERVER_ID}/versioning/class-c/dynamic/reset",
            json={"path": "config/app.yml"},
            headers=header,
        )
    ).status_code == 200


@POSIX_ONLY
@pytest.mark.asyncio
async def test_secrets_extract_replace_metadata_and_delete_e2e(
    advanced_http_env: tuple[AsyncClient, Path, Path, dict[str, str]],
) -> None:
    client, _root, worktree, header = advanced_http_env

    target = worktree / "config" / "paper-global.yml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("db-password: supersecret\n", encoding="utf-8")

    extracted = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/secrets/extract",
        json={
            "branch": "feat",
            "path": "config/paper-global.yml",
            "key_name": "DB_PASSWORD",
            "secret_value": "supersecret",
        },
        headers=header,
    )
    assert extracted.status_code in (200, 201), extracted.text
    assert "supersecret" not in extracted.text
    replaced_text = target.read_text(encoding="utf-8")
    assert "supersecret" not in replaced_text
    assert "${ONX_SECRET_DB_PASSWORD}" in replaced_text

    listed = await client.get(
        f"/api/v1/servers/{SERVER_ID}/versioning/secrets",
        headers=header,
    )
    assert listed.status_code == 200
    assert "supersecret" not in listed.text
    for item in listed.json():
        assert "ciphertext" not in item
        assert "plaintext" not in item
        assert "key_name" in item
        assert "placeholder" in item

    assert (
        await client.delete(
            f"/api/v1/servers/{SERVER_ID}/versioning/secrets/DB_PASSWORD",
            headers=header,
        )
    ).status_code == 200
    assert (
        await client.delete(
            f"/api/v1/servers/{SERVER_ID}/versioning/secrets/DB_PASSWORD",
            headers=header,
        )
    ).status_code == 404


@pytest.mark.asyncio
async def test_cv20_merge_conflicts_persisted_in_matrix_json_and_response() -> None:
    from app.api.v1.routers.modpacks_upgrades import _upgrade_to_response

    now = datetime.now(UTC)
    conflict_item = {
        "path": "config/server.yml",
        "key_path": "difficulty",
        "reason": "both_modified",
        "base": "normal",
        "ours": "hard",
        "theirs": "peaceful",
    }
    row = SimpleNamespace(
        id="upg-c1",
        server_id="srv1",
        kind="server_upgrade",
        mode="advanced",
        status="needs_resolution",
        source_mc="1.20.4",
        target_mc="1.21.4",
        source_loader_id="fabric",
        source_loader_version="0.15.11",
        target_loader_id="fabric",
        target_loader_version="0.16.10",
        target_lec_key=None,
        upgrade_branch="upgrade-1.21.4",
        operation_id=None,
        journal_id=None,
        previous_main_sha=None,
        target_main_sha=None,
        pre_upgrade_backup_id=None,
        class_c_snapshot_id=None,
        data_template_id=None,
        plan_json=None,
        matrix_json={
            "branch_policy": {"source_branch": "main", "in_place": False, "targets_main": True},
            "merge_conflicts": [conflict_item],
            "health_gate_skipped": True,
        },
        manual_blockers_json=None,
        pinned_until_confirm=False,
        health_gate_passed=False,
        error_code=None,
        error_message=None,
        confirmed_at=None,
        rolled_back_at=None,
        created_at=now,
        updated_at=now,
    )
    resp = _upgrade_to_response(row)
    assert resp.merge_conflicts == [conflict_item]
    assert resp.matrix is not None and resp.matrix["merge_conflicts"] == [conflict_item]
    # health_gate_skipped yields health_gate_passed=None
    assert resp.health_gate_passed is None


# ---------------------------------------------------------------------------
# 7. Post-merge live icon & identity sync (POSIX-only)
# ---------------------------------------------------------------------------


def _png_bytes(label: bytes) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + label


async def _read_server_row(server_id: str) -> ServerModel:
    assert database._session_factory is not None
    async with database._session_factory() as session:
        row = await session.get(ServerModel, server_id)
        assert row is not None
        session.expunge(row)
        return row


def _commit_feat_identity(
    worktree: Path, *, icon: bytes, server_name: str, lockfile: bytes | None = None
) -> None:
    _commit_file(
        worktree,
        "server.properties",
        f"motd=Hello\nserver-name={server_name}\n",
        "feat identity",
    )
    (worktree / "server-icon.png").write_bytes(icon)
    _wt_git(worktree, "add", "--", "server-icon.png")
    _wt_git(worktree, "commit", "-m", "feat icon")
    if lockfile is not None:
        (worktree / "onx-jars.lock.json").write_bytes(lockfile)
        _wt_git(worktree, "add", "--", "onx-jars.lock.json")
        _wt_git(worktree, "commit", "-m", "feat lockfile")


@POSIX_ONLY
@pytest.mark.asyncio
async def test_merge_into_main_syncs_icon_and_server_identity(
    advanced_http_env: tuple[AsyncClient, Path, Path, dict[str, str]],
) -> None:
    client, root, _worktree, header = advanced_http_env
    layout = ensure_host_state_layout()
    feat = GitBranchService(layout).get_branch(SERVER_ID, root, "feat")
    assert feat is not None and feat.worktree_path is not None
    icon = _png_bytes(b"merged-main-icon")
    _commit_feat_identity(
        feat.worktree_path,
        icon=icon,
        server_name="Merged Name",
        lockfile=_lockfile_bytes(mc="1.20.5", version="500"),
    )

    res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits/merge",
        json={
            "target_branch_name": "main",
            "source_branch_name": "feat",
            "environment_choice": "source",
            "message": "merge feat identity",
        },
        headers=header,
    )
    assert res.status_code in (200, 201), res.text

    assert (root / "server-icon.png").read_bytes() == icon
    row = await _read_server_row(SERVER_ID)
    assert row.name == "Merged Name"
    assert row.minecraft_version == "1.20.5"


@POSIX_ONLY
@pytest.mark.asyncio
async def test_merge_commit_manifest_uses_merged_lockfile_version(
    advanced_http_env: tuple[AsyncClient, Path, Path, dict[str, str]],
) -> None:

    from app.modules.versioning.infrastructure.models import ServerCommitModel

    client, root, _worktree, header = advanced_http_env
    layout = ensure_host_state_layout()
    feat = GitBranchService(layout).get_branch(SERVER_ID, root, "feat")
    assert feat is not None and feat.worktree_path is not None
    _commit_feat_identity(
        feat.worktree_path,
        icon=_png_bytes(b"manifest-version-icon"),
        server_name="Manifest Version Server",
        lockfile=_lockfile_bytes(mc="1.21.11", version="2329"),
    )

    res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits/merge",
        json={
            "target_branch_name": "main",
            "source_branch_name": "feat",
            "environment_choice": "source",
            "message": "merge feat newer version",
        },
        headers=header,
    )
    assert res.status_code in (200, 201), res.text

    main_after = GitBranchService(layout).get_branch(SERVER_ID, root, "main")
    assert main_after is not None and main_after.sha
    assert database._session_factory is not None
    async with database._session_factory() as session:
        commit_row = await session.get(ServerCommitModel, main_after.sha)
        assert commit_row is not None
        manifest = commit_row.manifest_json or {}
    assert manifest["minecraft_version"] == "1.21.11"
    assert manifest["server_type"] == "paper"


@POSIX_ONLY
@pytest.mark.asyncio
async def test_merge_into_main_while_stopped_applies_live_sync(
    advanced_http_env: tuple[AsyncClient, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.v1.routers import versioning as versioning_router

    client, _root, _worktree, header = advanced_http_env
    fake_refresh = AsyncMock(return_value=SimpleNamespace(operation_id="op-live-1"))
    monkeypatch.setattr(versioning_router, "post_refresh", fake_refresh)
    monkeypatch.setattr(
        versioning_router,
        "preview_server_edit",
        AsyncMock(
            return_value=SimpleNamespace(entries=(), preview_id="0" * 64)
        ),
    )

    res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits/merge",
        json={
            "target_branch_name": "main",
            "source_branch_name": "feat",
            "message": "merge feat while stopped",
        },
        headers=header,
    )
    assert res.status_code in (200, 201), res.text
    body = res.json()
    assert body["live_sync"] == "syncing"
    assert body["server_running"] is False
    assert body["operation_id"] == "op-live-1"

    fake_refresh.assert_awaited_once()
    dispatched_body = fake_refresh.await_args.args[1]
    assert dispatched_body.background is True
    assert dispatched_body.run_health_gate is False
    assert dispatched_body.target_main_sha == body["commit_id"]


@POSIX_ONLY
@pytest.mark.asyncio
async def test_merge_into_main_while_running_defers_live_sync(
    advanced_http_env: tuple[AsyncClient, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.v1.routers import versioning as versioning_router

    client, _root, _worktree, header = advanced_http_env
    await _set_server_fields(SERVER_ID, status="RUNNING")
    fake_refresh = AsyncMock(return_value=SimpleNamespace(operation_id="op-live-1"))
    fake_preview = AsyncMock(return_value=SimpleNamespace(entries=(), preview_id="0" * 64))
    monkeypatch.setattr(versioning_router, "post_refresh", fake_refresh)
    monkeypatch.setattr(versioning_router, "preview_server_edit", fake_preview)

    res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits/merge",
        json={
            "target_branch_name": "main",
            "source_branch_name": "feat",
            "message": "merge feat while running",
        },
        headers=header,
    )
    assert res.status_code in (200, 201), res.text
    body = res.json()
    assert body["live_sync"] == "pending"
    assert body["server_running"] is True
    fake_refresh.assert_not_awaited()
    fake_preview.assert_not_awaited()


@POSIX_ONLY
@pytest.mark.asyncio
async def test_merge_into_main_with_preview_conflict_defers_live_sync(
    advanced_http_env: tuple[AsyncClient, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.v1.routers import versioning as versioning_router

    client, _root, _worktree, header = advanced_http_env
    fake_refresh = AsyncMock(return_value=SimpleNamespace(operation_id="op-live-1"))
    monkeypatch.setattr(versioning_router, "post_refresh", fake_refresh)
    monkeypatch.setattr(
        versioning_router,
        "preview_server_edit",
        AsyncMock(
            return_value=SimpleNamespace(
                entries=(SimpleNamespace(action="conflict"),),
                preview_id="0" * 64,
            )
        ),
    )

    res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits/merge",
        json={
            "target_branch_name": "main",
            "source_branch_name": "feat",
            "message": "merge feat with conflict preview",
        },
        headers=header,
    )
    assert res.status_code in (200, 201), res.text
    body = res.json()
    assert body["live_sync"] == "pending"
    assert body["server_running"] is False
    fake_refresh.assert_not_awaited()


@POSIX_ONLY
@pytest.mark.asyncio
async def test_merge_into_non_main_does_not_sync_live_icon_or_identity(
    advanced_http_env: tuple[AsyncClient, Path, Path, dict[str, str]],
) -> None:
    client, root, _worktree, header = advanced_http_env
    layout = ensure_host_state_layout()
    branch_svc = GitBranchService(layout)
    release = branch_svc.create_branch(SERVER_ID, root, "release", "main")
    feat = branch_svc.get_branch(SERVER_ID, root, "feat")
    assert feat is not None and feat.worktree_path is not None
    icon = _png_bytes(b"release-only-icon")
    _commit_feat_identity(feat.worktree_path, icon=icon, server_name="Release Name")

    res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits/merge",
        json={
            "target_branch_name": "release",
            "source_branch_name": "feat",
            "message": "merge feat into release",
        },
        headers=header,
    )
    assert res.status_code in (200, 201), res.text

    assert (release.worktree_path / "server-icon.png").read_bytes() == icon
    assert not (root / "server-icon.png").exists()
    row = await _read_server_row(SERVER_ID)
    assert row.name == "Merge HTTP Server"


@POSIX_ONLY
async def test_git_merge_never_touches_per_branch_exposure_rows(
    git_env: tuple[HostStateLayout, Path, Path, str, str, Path],
) -> None:
    """Merging branches must not copy, overwrite, or disrupt exposure config."""
    from app.core.persistence.unit_of_work import UnitOfWork
    from app.modules.exposure.domain.aggregate import ServerExposure
    from app.modules.exposure.domain.value_objects import (
        DesiredState,
        ExposureMethod,
        ExposureStatus,
    )
    from app.modules.exposure.infrastructure.repository import SQLServerExposureRepository

    layout, root, _repo_git, _main_sha, _feature_sha, feature_wt = git_env
    await seed_server("srv-1", "Merge Exposure Server", root, port=25565, mode="advanced")

    async with UnitOfWork() as uow:
        repo = SQLServerExposureRepository(uow.session)
        main_exp = ServerExposure(
            server_id="srv-1",
            branch_name="main",
            method=ExposureMethod.PLAYIT,
            id="exp-main-1",
        )
        main_exp.enable(server_port=25565, target_id="tgt-main-1")
        main_exp.targets[0].mark_active("main.ply.gg:25565")
        await repo.save(main_exp)

        feature_exp = ServerExposure(
            server_id="srv-1",
            branch_name="feature",
            method=ExposureMethod.PORT_FORWARD,
            id="exp-feature-1",
        )
        feature_exp.enable(server_port=25600, target_id="tgt-feature-1")
        feature_exp.targets[0].mark_pending_start("Saved — tunnel will activate automatically.")
        feature_exp.set_aggregate_status(ExposureStatus.PENDING_START)
        await repo.save(feature_exp)
        await uow.commit()

    main_wt = root / ".onx" / "worktrees" / "main"
    main_head = _commit_file(main_wt, "config/app.yml", "a: 5\nb: 2\n", "main edit")
    feature_head = _commit_file(feature_wt, "config/app.yml", "a: 1\nb: 20\n", "feature edit")
    result = GitMergeService(layout).merge(
        server_id="srv-1",
        server_root=root,
        target_branch_name="main",
        parent_commit_ids=[main_head, feature_head],
        message="clean merge with exposures intact",
    )
    assert len(result.commit_id) == 40

    async with UnitOfWork() as uow:
        repo = SQLServerExposureRepository(uow.session)
        main_after = await repo.get("srv-1", branch_name="main")
        feature_after = await repo.get("srv-1", branch_name="feature")
        assert main_after is not None and feature_after is not None
        assert main_after.method == ExposureMethod.PLAYIT
        assert main_after.desired_state == DesiredState.ENABLED
        assert main_after.targets[0].local_port == 25565
        assert main_after.targets[0].public_address == "main.ply.gg:25565"
        assert feature_after.method == ExposureMethod.PORT_FORWARD
        assert feature_after.desired_state == DesiredState.ENABLED
        assert feature_after.targets[0].local_port == 25600
        assert feature_after.targets[0].status == ExposureStatus.PENDING_START


def _unrecorded_baseline_preview(
    tmp_path: Path,
) -> tuple[Path, Path, str, Path]:
    """Repo initialized from live files, with no recorded deployment marker."""
    layout = _make_layout(tmp_path)
    root = tmp_path / "servers" / "srv-unrecorded"
    (root / "config").mkdir(parents=True)
    (root / "config" / "app.yml").write_text("a: 1\nb: 2\n", encoding="utf-8")
    (root / "server.properties").write_text("motd=Hello\n", encoding="utf-8")
    init = GitRepositoryService(layout).initialize(
        "srv-unrecorded", root, _empty_lockfile()
    )
    return layout, root, init.main_sha, init.repo_path


@POSIX_ONLY
def test_preview_without_recorded_deployment_skips_identical_and_applies_new_plugin(
    tmp_path: Path,
) -> None:
    from app.modules.versioning.application.edit_preview import build_edit_preview

    _layout, root, _main_sha, repo_git = _unrecorded_baseline_preview(tmp_path)
    main_wt = root / ".onx" / "worktrees" / "main"
    (main_wt / "plugins").mkdir(exist_ok=True)
    (main_wt / "plugins" / "new-plugin.jar").write_bytes(b"new-plugin-bytes")
    _wt_git(main_wt, "add", "--", "plugins/new-plugin.jar")
    _wt_git(main_wt, "commit", "-m", "add plugin")
    saved_sha = _wt_git(main_wt, "rev-parse", "HEAD").stdout.strip()

    (root / "banned-ips.json").write_text("[]\n", encoding="utf-8")

    preview = build_edit_preview(
        server_id="srv-unrecorded",
        operation="deploy",
        root=root,
        repo=repo_git,
        saved_sha=saved_sha,
        deployed_sha=None,
        host_lock=tmp_path / "missing-host-lock.json",
    )

    by_path = {row.path: row for row in preview.entries}
    assert not any(row.action == "conflict" for row in preview.entries)
    assert "config/app.yml" not in by_path
    assert "server.properties" not in by_path
    assert by_path["plugins/new-plugin.jar"].action == "saved"
    assert by_path["banned-ips.json"].action == "carry"


@POSIX_ONLY
def test_preview_without_recorded_deployment_carries_server_generated_drift(
    tmp_path: Path,
) -> None:
    from app.modules.versioning.application.edit_preview import build_edit_preview

    _layout, root, main_sha, repo_git = _unrecorded_baseline_preview(tmp_path)
    (root / "config" / "app.yml").write_text(
        "a: 1\nb: 2\n# generated on boot\n", encoding="utf-8"
    )

    preview = build_edit_preview(
        server_id="srv-unrecorded",
        operation="deploy",
        root=root,
        repo=repo_git,
        saved_sha=main_sha,
        deployed_sha=None,
        host_lock=tmp_path / "missing-host-lock.json",
    )

    by_path = {row.path: row for row in preview.entries}
    assert "config/app.yml" in by_path
    assert by_path["config/app.yml"].action == "carry"
    assert not any(row.action == "conflict" for row in preview.entries)


@POSIX_ONLY
def test_preview_without_recorded_deployment_keeps_genuine_conflict(tmp_path: Path) -> None:
    from app.modules.versioning.application.edit_preview import build_edit_preview

    _layout, root, _main_sha, repo_git = _unrecorded_baseline_preview(tmp_path)
    main_wt = root / ".onx" / "worktrees" / "main"
    saved_sha = _commit_file(main_wt, "config/app.yml", "a: 10\nb: 2\n", "saved edit")
    (root / "config" / "app.yml").write_text("a: 99\nb: 2\n", encoding="utf-8")

    preview = build_edit_preview(
        server_id="srv-unrecorded",
        operation="deploy",
        root=root,
        repo=repo_git,
        saved_sha=saved_sha,
        deployed_sha=None,
        host_lock=tmp_path / "missing-host-lock.json",
    )

    by_path = {row.path: row for row in preview.entries}
    assert by_path["config/app.yml"].action == "conflict"


@POSIX_ONLY
@pytest.mark.asyncio
async def test_merge_into_main_with_conflicts_reports_live_sync_reason(
    advanced_http_env: tuple[AsyncClient, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.v1.routers import versioning as versioning_router

    client, _root, _worktree, header = advanced_http_env
    fake_refresh = AsyncMock(return_value=SimpleNamespace(operation_id="op-live-1"))
    monkeypatch.setattr(versioning_router, "post_refresh", fake_refresh)
    monkeypatch.setattr(
        versioning_router,
        "preview_server_edit",
        AsyncMock(
            return_value=SimpleNamespace(
                entries=(
                    SimpleNamespace(action="conflict", path="config/a.yml"),
                    SimpleNamespace(action="carry", path="bukkit.yml"),
                    SimpleNamespace(action="conflict", path="config/b.yml"),
                ),
                preview_id="0" * 64,
            )
        ),
    )

    res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits/merge",
        json={
            "target_branch_name": "main",
            "source_branch_name": "feat",
            "message": "merge feat with two conflicts",
        },
        headers=header,
    )
    assert res.status_code in (200, 201), res.text
    body = res.json()
    assert body["live_sync"] == "pending"
    assert body["server_running"] is False
    assert "2" in body["live_sync_reason"]
    assert "conflict" in body["live_sync_reason"]
    assert body["conflicting_files"] == ["config/a.yml", "config/b.yml"]
    fake_refresh.assert_not_awaited()


@POSIX_ONLY
@pytest.mark.asyncio
async def test_live_sync_exception_surfaces_structured_reason(
    advanced_http_env: tuple[AsyncClient, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.v1.routers import versioning as versioning_router

    _client, _root, _worktree, _header = advanced_http_env
    cache_error = RuntimeError("Required artifacts are missing from the local cache: server.jar")
    cache_error.code = "CACHE_MISSING"  # type: ignore[attr-defined]
    monkeypatch.setattr(
        versioning_router,
        "preview_server_edit",
        AsyncMock(side_effect=cache_error),
    )
    result = await versioning_router._dispatch_live_sync_after_main_merge(
        server_id=SERVER_ID,
        commit_id="0" * 40,
        current_user={},
        command_bus=AsyncMock(),  # type: ignore[arg-type]
        event_bus=None,
    )
    assert result["live_sync"] == "pending"
    assert result["live_sync_error_code"] == "CACHE_MISSING"
    assert "CACHE_MISSING" in result["live_sync_reason"]
    assert "Required artifacts are missing" in result["live_sync_reason"]


@POSIX_ONLY
@pytest.mark.asyncio
async def test_merge_into_main_stopped_with_only_non_conflicting_entries_applies(
    advanced_http_env: tuple[AsyncClient, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.v1.routers import versioning as versioning_router

    client, _root, _worktree, header = advanced_http_env
    fake_refresh = AsyncMock(return_value=SimpleNamespace(operation_id="op-live-2"))
    monkeypatch.setattr(versioning_router, "post_refresh", fake_refresh)
    monkeypatch.setattr(
        versioning_router,
        "preview_server_edit",
        AsyncMock(
            return_value=SimpleNamespace(
                entries=(
                    SimpleNamespace(action="carry", path="bukkit.yml"),
                    SimpleNamespace(action="regenerate", path="cache/mojang.jar"),
                    SimpleNamespace(action="saved", path="plugins/new.jar"),
                ),
                preview_id="0" * 64,
            )
        ),
    )

    res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits/merge",
        json={
            "target_branch_name": "main",
            "source_branch_name": "feat",
            "message": "merge feat offline with additions only",
        },
        headers=header,
    )
    assert res.status_code in (200, 201), res.text
    body = res.json()
    assert body["live_sync"] == "syncing"
    assert "live_sync_reason" not in body
    fake_refresh.assert_awaited_once()


@POSIX_ONLY
@pytest.mark.asyncio
async def test_initial_addons_branch_commit_merge_applies_live_sync_with_jars(
    advanced_http_env: tuple[AsyncClient, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fresh stopped server: setup-branch plugin install -> commit -> merge lands live.

    Mirrors the Create Server wizard's Advanced-mode initial add-ons flow:
    a plugin is ingested into CAS and recorded in the setup branch worktree
    lockfile, the setup branch is committed, then merged into ``main``. The
    merge must report ``live_sync == "syncing"`` and the JAR must be present
    in the live ``plugins/`` directory with no pending-sync warning state.
    """
    from dataclasses import replace as _dc_replace

    from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas

    client, root, _worktree, header = advanced_http_env
    # Hermetic stopped-runtime stub (same pattern as the refresh e2e above):
    # the real Docker adapter must never be probed from tests.
    from app.modules.versioning.domain.runtime_liveness import (
        RuntimeLiveness,
        RuntimeState,
    )
    from app.modules.versioning.infrastructure import runtime_adapters

    class _FakeDockerRuntime:
        def __init__(self, **_kwargs: object) -> None:
            self._running = False

        def runtime_liveness(self) -> RuntimeLiveness:
            if self._running:
                return RuntimeLiveness(RuntimeState.RUNNING, identity="test-container")
            return RuntimeLiveness(RuntimeState.STOPPED)

        def stop(self, *, expected_identity: str | None = None) -> bool:
            assert expected_identity in (None, "test-container")
            self._running = False
            return True

        def start(self) -> bool:
            self._running = True
            return True

        def process_alive(self) -> bool:
            return self._running

        def boot_log(self) -> str:
            return 'Done (0.1s)! For help, type "help"\n'

        def ready(self) -> bool:
            return self._running

    monkeypatch.setattr(runtime_adapters, "DockerServerRuntimeAdapter", _FakeDockerRuntime)

    layout = ensure_host_state_layout()
    cas = ArtifactCas(layout.cas)

    branch = GitBranchService(layout).create_branch(SERVER_ID, root, "setup-initial-addons")
    assert branch.worktree_path is not None

    jar = b"initial-plugin-jar-bytes"
    digest = cas.put_bytes(jar)
    entry = LockfileFile(
        path="plugins/InitialPlugin.jar",
        sha256=digest,
        size=len(jar),
        optional=False,
        env_server=EnvServer.REQUIRED,
        origin=Origin.MODRINTH,
        project_id="pl-initial",
        version_id="ver-initial-1",
    )
    worktree_lock = parse_lockfile((branch.worktree_path / "onx-jars.lock.json").read_bytes())
    updated = _dc_replace(worktree_lock, files=worktree_lock.files + (entry,))
    (branch.worktree_path / "onx-jars.lock.json").write_bytes(dump_lockfile(updated))

    res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits",
        json={
            "message": "Install initial plugins",
            "branch_name": "setup-initial-addons",
        },
        headers=header,
    )
    assert res.status_code in (200, 201), res.text

    res = await client.post(
        f"/api/v1/servers/{SERVER_ID}/versioning/commits/merge",
        json={
            "target_branch_name": "main",
            "source_branch_name": "setup-initial-addons",
            "message": "Install initial plugins",
            "force": True,
            "force_bypass_protection": True,
            "force_reason": "Initial server creation add-on setup",
        },
        headers=header,
    )
    assert res.status_code in (200, 201), res.text
    body = res.json()
    assert body["live_sync"] == "syncing", body
    assert body["server_running"] is False

    live_jar = root / "plugins" / "InitialPlugin.jar"
    import time as _time

    deadline = _time.monotonic() + 30.0
    while _time.monotonic() < deadline:
        if live_jar.is_file() and live_jar.read_bytes() == jar:
            break
        await asyncio.sleep(0.05)
    assert live_jar.is_file(), "initial plugin JAR never landed in live plugins/"
    assert live_jar.read_bytes() == jar

    main_lock = LockfileService(layout).read(SERVER_ID)
    assert main_lock is not None
    _lock_deadline = _time.monotonic() + 30.0
    while _time.monotonic() < _lock_deadline and not any(
        f.path == "plugins/InitialPlugin.jar" and f.sha256 == digest for f in main_lock.files
    ):
        await asyncio.sleep(0.05)
        main_lock = LockfileService(layout).read(SERVER_ID)
        assert main_lock is not None
    assert any(
        f.path == "plugins/InitialPlugin.jar" and f.sha256 == digest for f in main_lock.files
    )

    # No pending-sync state: deployed preview against merged main is clean.
    preview = await client.get(
        f"/api/v1/servers/{SERVER_ID}/versioning/refresh/preview",
        headers=header,
    )
    assert preview.status_code == 200, preview.text
    assert not any(e["action"] == "conflict" for e in preview.json()["entries"])


@POSIX_ONLY
@pytest.mark.asyncio
async def test_handler_created_server_addons_merge_always_applies_live_sync(
    advanced_http_env: tuple[AsyncClient, Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server created by the real create handler merges add-ons live.

    Uses the actual ``CreateServerHandler`` provisioning path (including
    every file it writes on disk) with async provisioning, then installs an
    initial plugin on a setup branch, commits, and merges into ``main``.
    The merge must report ``live_sync == "syncing"``.
    """
    from dataclasses import replace as _dc_replace

    from app.core.event_bus import EventBus
    from app.core.persistence.db import database as _db
    from app.modules.server.application.commands.create_server import (
        CreateServerCommand,
        CreateServerHandler,
    )
    from app.modules.server.infrastructure.providers import provider_factory
    from app.modules.server.infrastructure.repository import SQLServerRepository
    from app.modules.shared.value_objects import ServerId as _ServerId
    from app.modules.versioning.domain.runtime_liveness import (
        RuntimeLiveness,
        RuntimeState,
    )
    from app.modules.versioning.infrastructure import runtime_adapters
    from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas

    client, _root, _worktree, header = advanced_http_env

    class _FakeDockerRuntime:
        def __init__(self, **_kwargs: object) -> None:
            self._running = False

        def runtime_liveness(self) -> RuntimeLiveness:
            if self._running:
                return RuntimeLiveness(RuntimeState.RUNNING, identity="test-container")
            return RuntimeLiveness(RuntimeState.STOPPED)

        def stop(self, *, expected_identity: str | None = None) -> bool:
            assert expected_identity in (None, "test-container")
            self._running = False
            return True

        def start(self) -> bool:
            self._running = True
            return True

        def process_alive(self) -> bool:
            return self._running

        def boot_log(self) -> str:
            return 'Done (0.1s)! For help, type "help"\n'

        def ready(self) -> bool:
            return self._running

    monkeypatch.setattr(runtime_adapters, "DockerServerRuntimeAdapter", _FakeDockerRuntime)

    class _FakeProvider:
        async def ping(self) -> bool:
            return True

        async def ensure_image(self, _image: str) -> None:
            return None

    monkeypatch.setattr(provider_factory, "get", lambda _name: _FakeProvider())

    async def _download(*_args: object, **kwargs: object) -> str:
        deployment = kwargs["deployment"]
        target = Path(deployment.jar_path())
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"hermetic-server-jar")
        return str(target)

    monkeypatch.setattr(
        "app.modules.server.application.services.jar_service.download_server_jar",
        _download,
    )

    created = await CreateServerHandler(EventBus()).handle(
        CreateServerCommand(
            name="Handler Created Advanced",
            server_type="paper",
            minecraft_version="1.20.4",
            provider="docker",
            mode="advanced",
            async_provisioning=True,
        )
    )
    assert created.success, created
    new_id = created.data["server_id"]

    # Wait for background provisioning to finish (status leaves PROVISIONING).
    deadline = asyncio.get_running_loop().time() + 60.0
    server_root: Path | None = None
    last_status = ""
    while asyncio.get_running_loop().time() < deadline:
        async with _db.session_factory() as session:
            srv = await SQLServerRepository(session).get(_ServerId(new_id))
        assert srv is not None
        last_status = srv.status.value if hasattr(srv.status, "value") else str(srv.status)
        if last_status == "created":
            server_root = Path(srv.deployment.server_directory())
            break
        await asyncio.sleep(0.05)
    assert server_root is not None, f"provisioning never finished, last status={last_status}"
    assert server_root.is_dir()

    layout = ensure_host_state_layout()
    cas = ArtifactCas(layout.cas)
    branch = GitBranchService(layout).create_branch(new_id, server_root, "setup-initial-addons")
    assert branch.worktree_path is not None

    jar = b"handler-created-plugin-jar"
    digest = cas.put_bytes(jar)
    entry = LockfileFile(
        path="plugins/HandlerPlugin.jar",
        sha256=digest,
        size=len(jar),
        optional=False,
        env_server=EnvServer.REQUIRED,
        origin=Origin.MODRINTH,
        project_id="pl-handler",
        version_id="ver-handler-1",
    )
    worktree_lock = parse_lockfile((branch.worktree_path / "onx-jars.lock.json").read_bytes())
    updated = _dc_replace(worktree_lock, files=worktree_lock.files + (entry,))
    (branch.worktree_path / "onx-jars.lock.json").write_bytes(dump_lockfile(updated))

    res = await client.post(
        f"/api/v1/servers/{new_id}/versioning/commits",
        json={"message": "Install initial plugins", "branch_name": "setup-initial-addons"},
        headers=header,
    )
    assert res.status_code in (200, 201), res.text

    res = await client.post(
        f"/api/v1/servers/{new_id}/versioning/commits/merge",
        json={
            "target_branch_name": "main",
            "source_branch_name": "setup-initial-addons",
            "message": "Install initial plugins",
            "force": True,
            "force_bypass_protection": True,
            "force_reason": "Initial server creation add-on setup",
        },
        headers=header,
    )
    assert res.status_code in (200, 201), res.text
    body = res.json()
    assert body["live_sync"] == "syncing", body

    live_jar = server_root / "plugins" / "HandlerPlugin.jar"
    deadline = asyncio.get_running_loop().time() + 30.0
    while asyncio.get_running_loop().time() < deadline:
        if live_jar.is_file() and live_jar.read_bytes() == jar:
            break
        await asyncio.sleep(0.05)
    assert live_jar.is_file(), "handler-created server plugin JAR never landed live"
    assert live_jar.read_bytes() == jar

    preview = await client.get(
        f"/api/v1/servers/{new_id}/versioning/refresh/preview",
        headers=header,
    )
    assert preview.status_code == 200, preview.text
    assert not any(e["action"] == "conflict" for e in preview.json()["entries"])
