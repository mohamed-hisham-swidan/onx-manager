"""Git-authoritative history, manifest, admission, and commit projection tests.

Covers real-repository history reads where Git subjects and per-commit
lockfiles win over stored rows, empty-manifest fail-closed behavior, branch
runtime admission projection, and commit creation identity.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.core.host_state import ensure_host_state_layout
from app.core.persistence.db import database
from app.modules.server.domain.aggregate import (
    Server,
    ServerDeployment,
    ServerId,
    ServerMode,
    ServerType,
)
from app.modules.server.domain.value_objects import (
    JavaArguments,
    MemoryAllocation,
    PortNumber,
    ServerProperties,
)
from app.modules.shared.value_objects import MinecraftVersion
from app.modules.versioning.application.commands.create_commit import (
    CreateCommitCommand,
    CreateCommitHandler,
)
from app.modules.versioning.application.queries.get_branch_history import (
    GetBranchHistoryHandler,
    GetBranchHistoryQuery,
)
from app.modules.versioning.application.queries.get_commit_history import (
    GetCommitHistoryHandler,
    GetCommitHistoryQuery,
)
from app.modules.versioning.application.scheduling.admission import admit_branch_runtime
from app.modules.versioning.domain.lockfile import LoaderRef, LockfileV21, dump_lockfile
from app.modules.versioning.domain.value_objects import CommitManifest
from app.modules.versioning.infrastructure.git_branches import GitBranchService
from app.modules.versioning.infrastructure.git_repository import GitRepositoryService
from app.modules.versioning.infrastructure.models import ServerCommitModel
from app.modules.versioning.infrastructure.repository import SQLVersioningRepository
from tests.helpers import seed_server

POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix",
    reason="POSIX-only Advanced-mode Git contract; Windows = Simple-only",
)

SERVER_ID = "srv-git-history"


def _lockfile(mc: str) -> LockfileV21:
    return LockfileV21(
        format=2,
        mc=mc,
        loader=LoaderRef(id="purpur", version="2345"),
        base_overrides={},
        files=(),
    )


def _setup_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
    monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
    layout = ensure_host_state_layout()
    monkeypatch.setattr(
        "app.modules.versioning.application.git_branch_adapter.resolve_host_state_layout",
        lambda: layout,
    )
    monkeypatch.setattr(
        "app.core.host_state.resolve_host_state_layout",
        lambda _settings=None: layout,
    )
    return layout


def _make_server(root: Path, *, minecraft_version: str = "1.21.4") -> Server:
    return Server.create(
        server_id=ServerId(SERVER_ID),
        name="history-server",
        server_type=ServerType.PURPUR,
        minecraft_version=MinecraftVersion.parse(minecraft_version),
        memory=MemoryAllocation(min_mb=1024, max_mb=2048),
        java_args=JavaArguments(None),
        properties=ServerProperties(port=PortNumber(25565)),
        deployment=ServerDeployment(
            root_path=str(root),
            working_directory=".",
            startup_jar="server.jar",
        ),
        mode=ServerMode.ADVANCED,
    )


class _FakeServerRepo:
    def __init__(self, server: Server) -> None:
        self._server = server

    async def get(self, server_id: Any) -> Server:
        assert str(server_id) == SERVER_ID
        return self._server


def _commit_in_worktree(runner: Any, worktree: Path, message: str) -> str:
    runner.run("add", "-A", cwd=worktree)
    runner.run("commit", "-m", message, cwd=worktree)
    return runner.run("rev-parse", "HEAD", cwd=worktree).stdout.strip()


def _seed_server_files(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "server.properties").write_text("motd=Hello\nserver-port=25565\n", encoding="utf-8")
    (root / "config").mkdir(exist_ok=True)
    (root / "config" / "app.yml").write_text("enabled: true\n", encoding="utf-8")


@POSIX_ONLY
@pytest.mark.asyncio
async def test_history_handlers_prefer_git_subjects_and_lockfile_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = _setup_layout(tmp_path, monkeypatch)
    root = tmp_path / "server"
    _seed_server_files(root)
    initialized = GitRepositoryService(layout).initialize(SERVER_ID, root, _lockfile("1.21.4"))
    first_sha = initialized.main_sha

    runner = GitBranchService(layout).open_runner(SERVER_ID, root)
    worktree = root / ".onx" / "worktrees" / "main"
    first_subject = runner.run("show", "-s", "--format=%s", first_sha).stdout.strip()

    (worktree / "onx-jars.lock.json").write_bytes(dump_lockfile(_lockfile("1.21.11")))
    second_sha = _commit_in_worktree(runner, worktree, "Upgrade runtime to 1.21.11")

    (worktree / "server.properties").write_text("motd=Tuned\nserver-port=25565\n", encoding="utf-8")
    third_sha = _commit_in_worktree(runner, worktree, "Tune welcome message")

    now = datetime.now(UTC)
    async with database.session_factory() as session:
        session.add_all(
            [
                ServerCommitModel(
                    id=second_sha,
                    server_id=SERVER_ID,
                    message="Recorded upgrade subject",
                    manifest_json={
                        "server_type": "purpur",
                        "minecraft_version": "1.21.4",
                        "configs": {},
                        "mods": [],
                        "env_vars": {},
                        "java_args": "",
                    },
                    created_at=now,
                ),
                ServerCommitModel(
                    id=third_sha,
                    server_id=SERVER_ID,
                    message=f"Git commit {third_sha[:12]}",
                    manifest_json={},
                    created_at=now,
                ),
            ]
        )
        await session.commit()

    fake_servers = _FakeServerRepo(_make_server(root))
    async with database.session_factory() as session:
        versioning_repo = SQLVersioningRepository(session)
        commit_history = await GetCommitHistoryHandler(
            versioning_repo=versioning_repo, server_repo=fake_servers
        ).handle(
            GetCommitHistoryQuery(server_id=SERVER_ID, branch_name="main", limit=10)
        )
        branch_history = await GetBranchHistoryHandler(
            server_repo=fake_servers, versioning_repo=versioning_repo
        ).handle(GetBranchHistoryQuery(server_id=SERVER_ID, branch_name="main", limit=10))

    expected_ids = [third_sha, second_sha, first_sha]
    expected_messages = ["Tune welcome message", "Upgrade runtime to 1.21.11", first_subject]
    expected_identities = [
        ("purpur", "1.21.11"),
        ("purpur", "1.21.11"),
        ("purpur", "1.21.4"),
    ]
    for rows in (commit_history, branch_history):
        assert [row["id"] for row in rows] == expected_ids
        assert [row["message"] for row in rows] == expected_messages
        assert [
            (row["manifest"].get("server_type"), row["manifest"].get("minecraft_version"))
            for row in rows
        ] == expected_identities
        blob = json.dumps(rows)
        assert f"Git commit {third_sha[:12]}" not in blob
        assert '"1.21.1"' not in blob
        assert "vanilla" not in blob.lower()


def test_commit_manifest_empty_dict_fails_closed_without_fabricated_identity() -> None:
    manifest = CommitManifest.from_dict({})
    assert manifest.server_type == ""
    assert manifest.minecraft_version == ""
    rendered = manifest.to_dict()
    assert "server_type" not in rendered
    assert "minecraft_version" not in rendered
    assert "vanilla" not in rendered.values()
    assert "1.21.1" not in rendered.values()

    nullish = CommitManifest.from_dict({"server_type": None, "minecraft_version": None})
    assert nullish.server_type == ""
    assert nullish.minecraft_version == ""


def test_commit_manifest_explicit_values_round_trip() -> None:
    manifest = CommitManifest.from_dict(
        {"server_type": "ServerType.PURPUR", "minecraft_version": "1.21.11"}
    )
    assert manifest.server_type == "purpur"
    assert manifest.minecraft_version == "1.21.11"
    assert CommitManifest.from_dict(manifest.to_dict()) == manifest


@POSIX_ONLY
@pytest.mark.asyncio
async def test_branch_admission_projects_real_git_subject_and_lockfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = _setup_layout(tmp_path, monkeypatch)
    root = tmp_path / "server"
    _seed_server_files(root)
    await seed_server(
        SERVER_ID,
        "Admission Server",
        root,
        mode="advanced",
        server_type="purpur",
        minecraft_version="1.21.4",
    )
    GitRepositoryService(layout).initialize(SERVER_ID, root, _lockfile("1.21.4"))
    runner = GitBranchService(layout).open_runner(SERVER_ID, root)
    worktree = root / ".onx" / "worktrees" / "main"
    (worktree / "onx-jars.lock.json").write_bytes(dump_lockfile(_lockfile("1.21.11")))
    upgraded_sha = _commit_in_worktree(runner, worktree, "Upgrade runtime to 1.21.11")

    mem = SimpleNamespace(available=64 * 1024 * 1024 * 1024)
    with (
        patch("psutil.virtual_memory", return_value=mem),
        patch("os.cpu_count", return_value=32),
    ):
        decision = await admit_branch_runtime(
            server_id=SERVER_ID,
            branch_name="feat",
            commit_sha=upgraded_sha,
            engine=database._engine,
        )
    assert decision.commit_sha == upgraded_sha

    async with database.session_factory() as session:
        row = (
            await session.execute(
                select(ServerCommitModel).where(ServerCommitModel.id == upgraded_sha)
            )
        ).scalar_one()
    assert row.message == "Upgrade runtime to 1.21.11"
    assert row.message != f"Git commit {upgraded_sha[:12]}"
    assert row.manifest_json == {"server_type": "purpur", "minecraft_version": "1.21.11"}


@POSIX_ONLY
@pytest.mark.asyncio
async def test_create_commit_records_lockfile_identity_over_stored_server_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = _setup_layout(tmp_path, monkeypatch)
    root = tmp_path / "server"
    _seed_server_files(root)
    GitRepositoryService(layout).initialize(SERVER_ID, root, _lockfile("1.21.4"))
    runner = GitBranchService(layout).open_runner(SERVER_ID, root)
    main_worktree = root / ".onx" / "worktrees" / "main"
    (main_worktree / "onx-jars.lock.json").write_bytes(dump_lockfile(_lockfile("1.21.11")))
    _commit_in_worktree(runner, main_worktree, "Upgrade runtime to 1.21.11")

    GitBranchService(layout).create_branch(SERVER_ID, root, "feat")
    feature_worktree = root / ".onx" / "worktrees" / "feat"
    (feature_worktree / "config" / "app.yml").write_text("enabled: false\n", encoding="utf-8")

    fake_servers = _FakeServerRepo(_make_server(root, minecraft_version="1.21.4"))
    async with database.session_factory() as session:
        versioning_repo = SQLVersioningRepository(session)
        result = await CreateCommitHandler(
            server_repo=fake_servers, versioning_repo=versioning_repo
        ).handle(
            CreateCommitCommand(
                server_id=SERVER_ID,
                branch_name="feat",
                message="Tune feature config",
            )
        )
        assert result.success, result.error
        await session.commit()
        committed = (
            await session.execute(
                select(ServerCommitModel).where(ServerCommitModel.id == result.entity_id)
            )
        ).scalar_one()

    assert committed.message == "Tune feature config"
    assert committed.manifest_json["server_type"] == "purpur"
    assert committed.manifest_json["minecraft_version"] == "1.21.11"
