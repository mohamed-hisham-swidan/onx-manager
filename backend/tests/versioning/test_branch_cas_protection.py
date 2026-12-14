"""Branch plugin CAS blobs must survive cache GC and be recoverable at deploy.

Regression coverage for a live-apply failure where plugins installed on a
working branch were reported missing from the local cache even though the
branch had booted successfully: freshly installed branch blobs were only
referenced by the branch worktree lockfile (not yet committed), cache GC did
not count worktree lockfiles as references, and the tracked live refresh
failed instead of recovering a hash-matching jar already on disk.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from app.core.config import AppSettings
from app.core.exceptions import ConflictError, ValidationError
from app.core.host_state import ensure_host_state_layout
from app.modules.versioning.application.refresh_operation import verify_local_cache
from app.modules.versioning.domain.lockfile import (
    EnvServer,
    LoaderRef,
    LockfileFile,
    LockfileV21,
    Origin,
    dump_lockfile,
)
from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas
from app.modules.versioning.infrastructure.git_branches import GitBranchService
from app.modules.versioning.infrastructure.git_repository import GitRepositoryService
from app.modules.versioning.infrastructure.git_save_commit import GitSaveCommitService
from app.modules.versioning.infrastructure.lec_store import LecStore

_POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix",
    reason="Advanced-mode versioning is POSIX-only; Windows remains Simple-only",
)

SERVER_ID = "srv-branch-cas"


def _layout(tmp_path: Path):
    settings = AppSettings(
        host_state_dir=str(tmp_path / "host-state"),
        servers_data_dir=str(tmp_path / "servers"),
        backup_storage_path=str(tmp_path / "backups"),
    )
    return settings, ensure_host_state_layout(settings)


def _lockfile(*files: LockfileFile) -> LockfileV21:
    return LockfileV21(
        format=2,
        mc="1.21.4",
        loader=LoaderRef(id="paper", version="latest"),
        base_overrides={},
        files=tuple(files),
    )


def _entry(path: str, data: bytes) -> LockfileFile:
    return LockfileFile(
        path=path,
        sha256=hashlib.sha256(data).hexdigest(),
        size=len(data),
        optional=False,
        env_server=EnvServer.REQUIRED,
        origin=Origin.USER,
    )


def _git(worktree: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", "-C", str(worktree), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_gc_purge_orphans_protects_branch_worktree_lockfile_blobs(
    tmp_path: Path,
) -> None:
    settings, layout = _layout(tmp_path)
    store = LecStore(layout, settings=settings)
    cas = ArtifactCas(layout.cas)

    jar = b"branch-plugin-jar-bytes"
    digest = cas.put_bytes(jar)
    stale = cas.put_bytes(b"stale-unreferenced-jar")

    root = tmp_path / "servers" / SERVER_ID
    worktree = root / ".onx" / "worktrees" / "test"
    worktree.mkdir(parents=True)
    # Uncommitted branch lockfile: the only reference to the fresh blob.
    (worktree / "onx-jars.lock.json").write_bytes(
        dump_lockfile(_lockfile(_entry("plugins/BranchPlugin.jar", jar)))
    )

    report = await store.gc_unused_caches(
        min_age_days=0,
        settings=settings,
        live_servers=[(SERVER_ID, "Branch CAS", str(root))],
        live_server_ids=[SERVER_ID],
        purge_orphans=True,
    )

    assert cas.has(digest)
    assert digest not in report.pruned_cas_digests
    assert stale in report.pruned_cas_digests


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_gc_purge_orphans_protects_committed_branch_lockfile_blobs(
    tmp_path: Path,
) -> None:
    settings, layout = _layout(tmp_path)
    store = LecStore(layout, settings=settings)
    cas = ArtifactCas(layout.cas)
    root = tmp_path / "servers" / SERVER_ID
    root.mkdir(parents=True)
    (root / "server.properties").write_text("motd=Hello\n", encoding="utf-8")
    (root / "config").mkdir()
    (root / "config" / "app.yml").write_text("enabled: true\n", encoding="utf-8")
    GitRepositoryService(layout).initialize(SERVER_ID, root, _lockfile())
    GitBranchService(layout).create_branch(SERVER_ID, root, "dev")
    worktree = root / ".onx" / "worktrees" / "dev"

    jar = b"committed-branch-jar"
    entry = _entry("plugins/Committed.jar", jar)
    jar_path = worktree / "plugins" / "Committed.jar"
    jar_path.parent.mkdir(parents=True)
    jar_path.write_bytes(jar)
    (worktree / "onx-jars.lock.json").write_bytes(dump_lockfile(_lockfile(entry)))
    GitSaveCommitService(layout).save(SERVER_ID, root, "dev", "Add committed plugin")
    assert cas.has(entry.sha256)

    report = await store.gc_unused_caches(
        min_age_days=0,
        settings=settings,
        live_servers=[(SERVER_ID, "Branch CAS", str(root))],
        live_server_ids=[SERVER_ID],
        purge_orphans=True,
    )

    assert cas.has(entry.sha256)
    assert entry.sha256 not in report.pruned_cas_digests


@_POSIX_ONLY
def test_verify_local_cache_self_heals_matching_worktree_jar(tmp_path: Path) -> None:
    _settings, layout = _layout(tmp_path)
    cas = ArtifactCas(layout.cas)
    jar = b"healed-plugin-jar"
    entry = _entry("plugins/Healed.jar", jar)
    assert not cas.has(entry.sha256)

    worktree = tmp_path / "servers" / SERVER_ID / ".onx" / "worktrees" / "test"
    jar_path = worktree / "plugins" / "Healed.jar"
    jar_path.parent.mkdir(parents=True)
    jar_path.write_bytes(jar)

    rows = verify_local_cache(layout, _lockfile(entry), search_roots=[worktree])

    by_path = {r["path"]: r for r in rows}
    assert by_path["plugins/Healed.jar"]["status"] == "cached"
    assert cas.has(entry.sha256)


@_POSIX_ONLY
def test_verify_local_cache_rejects_hash_mismatch_from_worktree(tmp_path: Path) -> None:
    _settings, layout = _layout(tmp_path)
    cas = ArtifactCas(layout.cas)
    entry = _entry("plugins/Wrong.jar", b"expected-bytes")

    worktree = tmp_path / "servers" / SERVER_ID / ".onx" / "worktrees" / "test"
    jar_path = worktree / "plugins" / "Wrong.jar"
    jar_path.parent.mkdir(parents=True)
    jar_path.write_bytes(b"different-bytes")

    rows = verify_local_cache(layout, _lockfile(entry), search_roots=[worktree])

    by_path = {r["path"]: r for r in rows}
    assert by_path["plugins/Wrong.jar"]["status"] == "missing"
    assert not cas.has(entry.sha256)


@_POSIX_ONLY
def test_http_schema_defaults_test_boot_off() -> None:
    from app.api.v1.schemas.versioning import (
        RefreshServerHttpRequest,
        RollbackRefreshHttpRequest,
    )

    assert RefreshServerHttpRequest(
        edit_selection={"preview_id": "a" * 64, "choices": {}}
    ).run_health_gate is False
    assert RollbackRefreshHttpRequest().run_health_gate is False


@_POSIX_ONLY
def test_git_save_commit_heals_missing_cas_blob_from_worktree_jar(tmp_path: Path) -> None:
    _settings, layout = _layout(tmp_path)
    cas = ArtifactCas(layout.cas)
    root = tmp_path / "servers" / SERVER_ID
    root.mkdir(parents=True)
    (root / "server.properties").write_text("motd=Hello\n", encoding="utf-8")
    (root / "config").mkdir()
    (root / "config" / "app.yml").write_text("enabled: true\n", encoding="utf-8")

    GitRepositoryService(layout).initialize(SERVER_ID, root, _lockfile())
    GitBranchService(layout).create_branch(SERVER_ID, root, "dev")
    worktree = root / ".onx" / "worktrees" / "dev"

    jar = b"save-healed-plugin-jar"
    entry = _entry("plugins/SavedHeal.jar", jar)
    jar_path = worktree / "plugins" / "SavedHeal.jar"
    jar_path.parent.mkdir(parents=True)
    jar_path.write_bytes(jar)
    assert not cas.has(entry.sha256)

    # Branch lockfile gains the entry while its blob is absent from CAS,
    # plus an unrelated config change so the save has something to commit.
    (worktree / "onx-jars.lock.json").write_bytes(dump_lockfile(_lockfile(entry)))
    (worktree / "config" / "app.yml").write_text("enabled: false\n", encoding="utf-8")

    GitSaveCommitService(layout).save(SERVER_ID, root, "dev", "Save branch plugin")

    assert cas.has(entry.sha256)


@_POSIX_ONLY
def test_git_save_commit_refuses_dangling_lockfile_entry(tmp_path: Path) -> None:
    _settings, layout = _layout(tmp_path)
    root = tmp_path / "servers" / SERVER_ID
    root.mkdir(parents=True)
    (root / "server.properties").write_text("motd=Hello\n", encoding="utf-8")
    (root / "config").mkdir()
    (root / "config" / "app.yml").write_text("enabled: true\n", encoding="utf-8")

    GitRepositoryService(layout).initialize(SERVER_ID, root, _lockfile())
    GitBranchService(layout).create_branch(SERVER_ID, root, "dev")
    worktree = root / ".onx" / "worktrees" / "dev"
    head_before = _git(worktree, "rev-parse", "HEAD").stdout.strip()

    entry = _entry("plugins/Gone.jar", b"nowhere-on-disk")
    (worktree / "onx-jars.lock.json").write_bytes(dump_lockfile(_lockfile(entry)))
    (worktree / "config" / "app.yml").write_text("enabled: false\n", encoding="utf-8")

    with pytest.raises((ValidationError, ConflictError)):
        GitSaveCommitService(layout).save(SERVER_ID, root, "dev", "Save dangling plugin")

    assert _git(worktree, "rev-parse", "HEAD").stdout.strip() == head_before


# --- Missing CAS root reports details instead of TypeError ---


def test_open_root_fd_missing_root_raises_cas_error_with_details(tmp_path: Path) -> None:
    from app.core.exceptions import CasBlobNotFoundError

    root = tmp_path / "missing-cas-root"
    cas = ArtifactCas(root)
    with pytest.raises(CasBlobNotFoundError) as exc_info:
        cas._open_root_fd()
    assert exc_info.value.details["root"] == str(root)[:128]
    assert "CAS root does not exist" in str(exc_info.value)
