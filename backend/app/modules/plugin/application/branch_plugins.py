"""Branch-scoped plugin and mod management via host CAS and branch ``onx-jars.lock.json``.

In Advanced mode:
- A protected ``main`` is read-only for plugins/mods (fails closed with
  ``BranchProtectedError``); an unprotected ``main`` is writable like any branch.
- Working branches (``branch != "main"``) read from and write to
  ``<server_root>/.onx/worktrees/<branch>/onx-jars.lock.json`` and ingest JAR
  bytes into the host SHA-256 ``ArtifactCas``. They NEVER read or mutate
  ``<server_root>/plugins/`` or ``main``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import threading
import uuid
from collections import OrderedDict
from dataclasses import replace
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from typing import Any

from app.core.allowlist import open_safe_path_fd, validate_canonical_relpath
from app.core.event_bus import EventBus
from app.core.exceptions import (
    BranchProtectedError,
    ConflictError,
    CorruptedDownloadError,
    DownloadError,
    DownloadTimeoutError,
    InvalidJarError,
    InvalidPluginJarError,
    InvalidValueError,
    MCSError,
    NotFoundError,
    ProviderError,
    ValidationError,
)
from app.core.host_state import (
    HostStateLayout,
    check_not_symlink_or_reparse,
    resolve_host_state_layout,
)
from app.modules.plugin.application.services.version_selector import (
    LOADER_COMPATIBILITY,
    compatible_loaders_for_server,
    is_version_loader_compatible,
    select_best_version,
)
from app.modules.plugin.domain.events import (
    PluginDisabledEvent,
    PluginEnabledEvent,
    PluginInstalledEvent,
    PluginUninstalledEvent,
)
from app.modules.plugin.infrastructure.addon_fs import (
    get_addon_dir_name,
    sanitize_addon_filename,
)
from app.modules.plugin.infrastructure.jar_metadata_parser import (
    ModMetadata,
    check_jar_java_compatibility,
    parse_jar_metadata,
    validate_addon_jar,
)
from app.modules.plugin.infrastructure.providers import build_plugin_catalog_provider
from app.modules.plugin.infrastructure.providers.base import PluginFile
from app.modules.server.domain.aggregate import Server
from app.modules.versioning.application.lockfile_service import LockfileService
from app.modules.versioning.application.repo_lease import RepoLeaseManager
from app.modules.versioning.domain.lockfile import (
    EnvServer,
    LoaderRef,
    LockfileFile,
    LockfileV21,
    Origin,
    dump_lockfile,
    parse_lockfile,
)
from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas
from app.modules.versioning.infrastructure.fs_atomic import atomic_write_private
from app.modules.versioning.infrastructure.git_branches import GitBranchService
from app.modules.versioning.infrastructure.git_repository import (
    LOCKFILE_RELPATH,
    MAIN_BRANCH,
)
from app.modules.versioning.infrastructure.git_runner import GitRunner

_SHA1_RE = re.compile(r"^[0-9a-f]{40}\Z")
_SHA512_RE = re.compile(r"^[0-9a-f]{128}\Z")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
_SERVER_TYPE_SLUG_RE = re.compile(r"[^a-z0-9_-]+")
_JAR_META_CACHE_MAX = 2048
_JAR_META_CACHE: OrderedDict[tuple[str, str], ModMetadata] = OrderedDict()
_JAR_SECONDARY_HASH_CACHE: OrderedDict[str, tuple[str, str]] = OrderedDict()
_JAR_META_CACHE_LOCK = threading.Lock()
_BRANCH_LIST_CACHE_MAX = 128
_BRANCH_LIST_CACHE: OrderedDict[
    tuple[str, str, str],
    tuple[tuple[Any, ...], list[dict[str, Any]], bool],
] = OrderedDict()
_BRANCH_LIST_CACHE_LOCK = threading.Lock()


def invalidate_branch_plugin_cache(
    server_id: str | None = None,
    branch_name: str | None = None,
) -> None:
    """Invalidate cached branch plugin listings (all, per-server, or per-branch)."""
    with _BRANCH_LIST_CACHE_LOCK:
        if server_id is None and branch_name is None:
            _BRANCH_LIST_CACHE.clear()
            return
        to_remove = [
            key
            for key in _BRANCH_LIST_CACHE
            if (server_id is None or key[1] == server_id)
            and (branch_name is None or key[2] == branch_name)
        ]
        for key in to_remove:
            _BRANCH_LIST_CACHE.pop(key, None)


def clear_jar_metadata_cache() -> None:
    """Clear the bounded SHA-256 JAR metadata, secondary hash, and branch list LRU caches."""
    with _JAR_META_CACHE_LOCK:
        _JAR_META_CACHE.clear()
        _JAR_SECONDARY_HASH_CACHE.clear()
    invalidate_branch_plugin_cache()


def _disk_jar_meta_path(
    layout: HostStateLayout,
    sha256: str,
    preferred_server_type: str | None,
) -> Path | None:
    norm_sha = (sha256 or "").strip().lower()
    if not _SHA256_RE.match(norm_sha):
        return None
    raw_type = (preferred_server_type or "default").strip().lower()
    slug = _SERVER_TYPE_SLUG_RE.sub("_", raw_type).strip("_") or "default"
    return layout.root / "jar-meta-cache" / norm_sha[:2] / f"{norm_sha}_{slug}.json"


def _read_disk_jar_metadata(
    layout: HostStateLayout | None,
    sha256: str,
    preferred_server_type: str | None,
) -> ModMetadata | None:
    if layout is None:
        return None
    path = _disk_jar_meta_path(layout, sha256, preferred_server_type)
    if path is None:
        return None
    try:
        if path.is_symlink() or not path.is_file():
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return None
        return ModMetadata(
            mod_id=payload.get("mod_id"),
            name=payload.get("name"),
            version=payload.get("version"),
            description=payload.get("description"),
            authors=list(payload.get("authors") or []),
            website=payload.get("website"),
            dependencies=list(payload.get("dependencies") or []),
            loader=payload.get("loader"),
            warning=payload.get("warning"),
            icon_data_url=payload.get("icon_data_url"),
            required_java_version=payload.get("required_java_version"),
        )
    except Exception:
        return None


def _write_disk_jar_metadata(
    layout: HostStateLayout | None,
    sha256: str,
    preferred_server_type: str | None,
    meta: ModMetadata,
) -> None:
    if layout is None:
        return
    path = _disk_jar_meta_path(layout, sha256, preferred_server_type)
    if path is None:
        return
    try:
        cache_root = layout.root / "jar-meta-cache"
        check_not_symlink_or_reparse(cache_root)
        path.parent.mkdir(parents=True, exist_ok=True)
        check_not_symlink_or_reparse(path.parent)
        raw = json.dumps(
            {
                "mod_id": meta.mod_id,
                "name": meta.name,
                "version": meta.version,
                "description": meta.description,
                "authors": list(meta.authors),
                "website": meta.website,
                "dependencies": list(meta.dependencies),
                "loader": meta.loader,
                "warning": meta.warning,
                "icon_data_url": meta.icon_data_url,
                "required_java_version": meta.required_java_version,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        atomic_write_private(path, raw)
    except Exception:
        pass


def _read_branch_head_sha_fast(
    layout: HostStateLayout,
    server_id: str,
    branch_name: str,
) -> str | None:
    """Resolve branch HEAD commit SHA directly from git ref files without spawning git."""
    if not branch_name or ".." in branch_name or branch_name.startswith("/"):
        return None
    repo_git = layout.repo_dir(server_id) / "repo.git"
    if not repo_git.is_dir():
        return None
    ref_rel = f"refs/heads/{branch_name}"
    ref_file = repo_git / ref_rel
    try:
        if ref_file.is_file() and not ref_file.is_symlink():
            sha = ref_file.read_text(encoding="utf-8").strip()
            if sha:
                return sha
    except OSError:
        pass
    packed = repo_git / "packed-refs"
    try:
        if packed.is_file() and not packed.is_symlink():
            suffix = f" {ref_rel}"
            for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.endswith(suffix) and not line.startswith("#") and not line.startswith("^"):
                    parts = line.split(" ", 1)
                    if len(parts) == 2 and parts[1] == ref_rel:
                        return parts[0].strip()
    except OSError:
        pass
    return None


def _compute_branch_list_signature(
    layout: HostStateLayout,
    server_id: str,
    branch_name: str,
    worktree: Path,
    addon_dir_name: str,
) -> tuple[Any, ...] | None:
    if not worktree.is_dir() or worktree.is_symlink():
        return None
    head_sha = _read_branch_head_sha_fast(layout, server_id, branch_name)
    if head_sha is None:
        return None
    lock_path = worktree / LOCKFILE_RELPATH
    try:
        lst = lock_path.stat()
        lock_sig: tuple[int, int] | None = (lst.st_mtime_ns, lst.st_size)
    except OSError:
        lock_sig = None

    addon_dir = worktree / addon_dir_name
    jar_entries: list[tuple[str, int, int]] = []
    if addon_dir.is_dir() and not addon_dir.is_symlink():
        try:
            with os.scandir(addon_dir) as it:
                for entry in it:
                    low = entry.name.lower()
                    if not (low.endswith(".jar") or low.endswith(".jar.disabled")):
                        continue
                    try:
                        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                            continue
                        st = entry.stat(follow_symlinks=False)
                        jar_entries.append((entry.name, st.st_mtime_ns, st.st_size))
                    except OSError:
                        continue
        except OSError:
            return None
    jar_entries.sort()
    return (str(worktree), head_sha, lock_sig, addon_dir_name, tuple(jar_entries))


def _clone_cached_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cloned: list[dict[str, Any]] = []
    for item in items:
        copy = dict(item)
        deps = copy.get("dependencies")
        if isinstance(deps, list):
            copy["dependencies"] = list(deps)
        cloned.append(copy)
    return cloned


def _get_cached_jar_metadata(key: tuple[str, str]) -> ModMetadata | None:
    with _JAR_META_CACHE_LOCK:
        meta = _JAR_META_CACHE.get(key)
        if meta is not None:
            _JAR_META_CACHE.move_to_end(key)
        return meta


def _set_cached_jar_metadata(key: tuple[str, str], meta: ModMetadata) -> None:
    with _JAR_META_CACHE_LOCK:
        _JAR_META_CACHE[key] = meta
        _JAR_META_CACHE.move_to_end(key)
        while len(_JAR_META_CACHE) > _JAR_META_CACHE_MAX:
            _JAR_META_CACHE.popitem(last=False)


def _get_or_compute_secondary_hashes(
    sha256: str,
    *,
    raw_bytes: bytes | None = None,
    cas: ArtifactCas | None = None,
) -> tuple[str | None, str | None]:
    with _JAR_META_CACHE_LOCK:
        cached = _JAR_SECONDARY_HASH_CACHE.get(sha256)
        if cached is not None:
            _JAR_SECONDARY_HASH_CACHE.move_to_end(sha256)
            return cached

    sha512_hex: str | None = None
    sha1_hex: str | None = None
    if raw_bytes is not None:
        sha512_hex = hashlib.sha512(raw_bytes).hexdigest()
        sha1_hex = hashlib.sha1(raw_bytes).hexdigest()
    elif cas is not None and cas.has(sha256):
        with contextlib.suppress(Exception):
            sha512_hex, sha1_hex, _ = cas.compute_blob_hashes(sha256)

    if sha512_hex and sha1_hex:
        with _JAR_META_CACHE_LOCK:
            _JAR_SECONDARY_HASH_CACHE[sha256] = (sha512_hex, sha1_hex)
            _JAR_SECONDARY_HASH_CACHE.move_to_end(sha256)
            while len(_JAR_SECONDARY_HASH_CACHE) > _JAR_META_CACHE_MAX:
                _JAR_SECONDARY_HASH_CACHE.popitem(last=False)
    return sha512_hex, sha1_hex


def branch_plugin_id(server_id: str, branch_name: str, relpath: str) -> str:
    """Deterministic UUIDv5 identifier for a branch lockfile plugin/mod entry."""
    return str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"branch-plugin:{server_id}:{branch_name}:{relpath}",
        )
    )


def _read_lockfile_bytes(worktree: Path) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = open_safe_path_fd(str(worktree), LOCKFILE_RELPATH, flags=flags)
    except FileNotFoundError:
        return None
    try:
        chunks: list[bytes] = []
        total = 0
        max_bytes = 16 * 1024 * 1024
        while total < max_bytes:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def resolve_branch_lockfile(
    server_id: str,
    server_root: Path,
    branch_name: str,
    *,
    layout: HostStateLayout | None = None,
    commit_sha: str | None = None,
) -> LockfileV21 | None:
    """Resolve the authoritative lockfile for ``branch_name`` (worktree -> Git ref -> host)."""
    eff_layout = layout or resolve_host_state_layout()
    if commit_sha:
        repo_dir = eff_layout.repo_dir(server_id)
        repo_git = repo_dir / "repo.git"
        if not repo_git.is_dir() or not re.fullmatch(r"[0-9a-fA-F]{4,64}", commit_sha):
            return None
        runner = GitRunner(repo_path=repo_git, config_path=repo_dir / "gitconfig")
        result = runner.run("show", f"{commit_sha}:{LOCKFILE_RELPATH}", check=False)
        return parse_lockfile(result.stdout.encode("utf-8")) if result.returncode == 0 else None

    branch_svc = GitBranchService(eff_layout)
    git_info = None
    with contextlib.suppress(Exception):
        git_info = branch_svc.get_branch(server_id, server_root, branch_name)
    if git_info is not None and git_info.worktree_path and git_info.worktree_path.is_dir():
        with contextlib.suppress(Exception):
            check_not_symlink_or_reparse(git_info.worktree_path)
            raw_bytes = _read_lockfile_bytes(git_info.worktree_path)
            if raw_bytes is not None:
                return parse_lockfile(raw_bytes)

    head = _read_head_lockfile(eff_layout, server_id, branch_name)
    if head is not None:
        return head

    # Fail closed for non-main branches instead of silently leaking host
    # main lockfile when the target branch lockfile is explicitly missing.
    if branch_name == "main":
        return LockfileService(eff_layout).read(server_id)
    return None


def sync_lockfile_addons_to_dir(
    server_type: str,
    target_dir: Path,
    lockfile: LockfileV21,
    cas: ArtifactCas,
    *,
    prune: bool = True,
) -> None:
    """Materialize active/disabled addon JARs from ``lockfile`` into ``target_dir``."""
    if not target_dir.is_dir():
        return
    check_not_symlink_or_reparse(target_dir)

    addon_dir_name = get_addon_dir_name(server_type)
    addon_dir = target_dir / addon_dir_name
    addon_dir.mkdir(parents=True, exist_ok=True)
    check_not_symlink_or_reparse(addon_dir)

    desired_filenames: set[str] = set()
    for entry in lockfile.files:
        try:
            relpath = validate_canonical_relpath(entry.path)
        except ValueError:
            continue
        if not relpath.startswith(f"{addon_dir_name}/"):
            continue
        filename = Path(relpath).name
        desired_filenames.add(filename)

        # Always remove toggled counterpart (e.g., Foo.jar vs Foo.jar.disabled)
        if filename.lower().endswith(".jar.disabled"):
            counterpart = addon_dir / filename[:-9]
        elif filename.lower().endswith(".jar"):
            counterpart = addon_dir / f"{filename}.disabled"
        else:
            counterpart = None
        if counterpart is not None and counterpart.is_file() and not counterpart.is_symlink():
            with contextlib.suppress(OSError):
                counterpart.unlink(missing_ok=True)

        if not cas.has(entry.sha256):
            continue
        dest = target_dir / relpath
        if dest.is_symlink():
            continue
        needs_write = True
        if dest.is_file():
            try:
                fd = open_safe_path_fd(str(target_dir), relpath, flags=os.O_RDONLY)
                try:
                    h = hashlib.sha256()
                    while True:
                        chunk = os.read(fd, 65536)
                        if not chunk:
                            break
                        h.update(chunk)
                    needs_write = h.hexdigest() != entry.sha256
                finally:
                    os.close(fd)
            except Exception:
                needs_write = True
        if needs_write:
            with cas.open_blob(entry.sha256) as fh:
                data = fh.read()
            atomic_write_private(dest, data)

    if prune and addon_dir.is_dir():
        for existing in list(addon_dir.iterdir()):
            if existing.is_symlink() or not existing.is_file():
                continue
            low = existing.name.lower()
            if not (low.endswith(".jar") or low.endswith(".jar.disabled")):
                continue
            if existing.name not in desired_filenames:
                with contextlib.suppress(OSError):
                    existing.unlink(missing_ok=True)


def _read_head_lockfile(
    layout: HostStateLayout,
    server_id: str,
    branch_name: str,
) -> LockfileV21 | None:
    try:
        repo_dir = layout.repo_dir(server_id)
        runner = GitRunner(
            repo_path=repo_dir / "repo.git",
            config_path=repo_dir / "gitconfig",
        )
        res = runner.run(
            "show",
            f"refs/heads/{branch_name}:{LOCKFILE_RELPATH}",
            check=False,
        )
        if res.returncode == 0 and res.stdout:
            return parse_lockfile(res.stdout.encode("utf-8"))
    except Exception:
        return None
    return None


def _effective_branch_loader(lockfile: LockfileV21 | None, server: Server) -> str:
    """Resolve branch loader from lockfile first, falling back to global server row."""
    if lockfile is not None and getattr(lockfile, "loader", None) is not None:
        loader_id = (lockfile.loader.id or "").strip().lower()
        if loader_id:
            return loader_id
    return (
        server.server_type.value.lower()
        if hasattr(server.server_type, "value")
        else str(server.server_type or "vanilla").lower()
    )


def _effective_branch_mc(lockfile: LockfileV21 | None, server: Server) -> str:
    """Resolve branch Minecraft version from lockfile first, falling back to server row."""
    if lockfile is not None:
        mc = (getattr(lockfile, "mc", None) or "").strip()
        if mc:
            return mc
    return str(server.minecraft_version)


def _default_lockfile_for_server(server: Server, layout: HostStateLayout) -> LockfileV21:
    existing = LockfileService(layout).read(str(server.id))
    if existing is not None:
        return existing
    raw_type = (
        server.server_type.value.lower()
        if hasattr(server.server_type, "value")
        else "vanilla"
    )
    valid_loaders = {"paper", "purpur", "fabric", "forge", "neoforge", "quilt"}
    loader_id = raw_type if raw_type in valid_loaders else "paper"
    return LockfileV21(
        format=2,
        mc=str(server.minecraft_version),
        loader=LoaderRef(id=loader_id, version="latest"),
        base_overrides={},
        files=(),
    )


def _resolve_worktree_and_lockfile(
    server: Server,
    branch_name: str,
    *,
    layout: HostStateLayout | None = None,
    require_writable: bool = False,
) -> tuple[HostStateLayout, Path, Path, LockfileV21]:
    eff_layout = layout or resolve_host_state_layout()
    if server.deployment is None or not server.deployment.root_path:
        raise ValidationError("Server root path not configured", field="root_path")
    server_root = Path(server.deployment.root_path)
    branch_svc = GitBranchService(eff_layout)
    git_info = branch_svc.get_branch(str(server.id), server_root, branch_name)
    if git_info is None:
        raise NotFoundError(f"Branch '{branch_name}' not found on server '{server.id}'")

    if require_writable and branch_name == MAIN_BRANCH:
        from app.modules.versioning.infrastructure.git_commit_identity import (
            branch_blocks_direct_commit_sync,
        )

        if branch_blocks_direct_commit_sync(str(server.id), branch_name):
            raise BranchProtectedError(
                "Branch 'main' is protected in Advanced Mode. Switch to or create a working "
                "branch to install, toggle, or remove plugins."
            )


    worktree = git_info.worktree_path
    if worktree is None or not worktree.is_dir():
        raise NotFoundError(
            f"Worktree for branch '{branch_name}' is missing or not materialized"
        )
    check_not_symlink_or_reparse(worktree)

    raw_bytes = _read_lockfile_bytes(worktree)
    if raw_bytes is not None:
        lockfile = parse_lockfile(raw_bytes)
    else:
        head_lf = _read_head_lockfile(eff_layout, str(server.id), branch_name)
        lockfile = (
            head_lf
            if head_lf is not None
            else _default_lockfile_for_server(server, eff_layout)
        )
    return eff_layout, server_root, worktree, lockfile


def _parse_jar_from_cas_or_worktree(
    cas: ArtifactCas,
    worktree: Path,
    relpath: str,
    sha256: str,
    *,
    preferred_server_type: str | None = None,
    layout: HostStateLayout | None = None,
) -> ModMetadata | None:
    cache_key = (sha256, preferred_server_type or "")
    cached = _get_cached_jar_metadata(cache_key)
    if cached is not None:
        return cached

    disk_cached = _read_disk_jar_metadata(layout, sha256, preferred_server_type)
    if disk_cached is not None:
        _set_cached_jar_metadata(cache_key, disk_cached)
        return disk_cached

    meta: ModMetadata | None = None
    if cas.has(sha256):
        with contextlib.suppress(Exception), cas.open_blob(sha256, verify=False) as fh:
            meta = parse_jar_metadata(
                fh,
                preferred_server_type=preferred_server_type,
                include_java_version=False,
            )
    if meta is None:
        with contextlib.suppress(Exception):
            fd = open_safe_path_fd(str(worktree), relpath, flags=os.O_RDONLY)
            with os.fdopen(fd, "rb") as fh:
                meta = parse_jar_metadata(
                    fh,
                    preferred_server_type=preferred_server_type,
                    include_java_version=False,
                )

    if meta is not None:
        _set_cached_jar_metadata(cache_key, meta)
        _write_disk_jar_metadata(layout, sha256, preferred_server_type, meta)
    return meta


def _write_branch_lockfile(worktree: Path, lockfile: LockfileV21) -> None:
    target = worktree / LOCKFILE_RELPATH
    atomic_write_private(target, dump_lockfile(lockfile))


def _uncommitted_jars_in_worktree(
    worktree: Path,
    addon_dir_name: str,
    known_paths: set[str],
) -> list[tuple[str, bytes]]:
    addon_dir = worktree / addon_dir_name
    if not addon_dir.is_dir() or addon_dir.is_symlink():
        return []
    found: list[tuple[str, bytes]] = []
    for entry in sorted(addon_dir.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_file():
            continue
        low = entry.name.lower()
        if not (low.endswith(".jar") or low.endswith(".jar.disabled")):
            continue
        rel = f"{addon_dir_name}/{entry.name}"
        if rel in known_paths:
            continue
        with contextlib.suppress(Exception):
            fd = open_safe_path_fd(str(worktree), rel, flags=os.O_RDONLY)
            try:
                chunks: list[bytes] = []
                while True:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                found.append((rel, b"".join(chunks)))
            finally:
                os.close(fd)
    return found


def list_branch_plugins(
    server: Server,
    branch_name: str,
    *,
    layout: HostStateLayout | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """List plugins/mods from the branch worktree's ``onx-jars.lock.json`` + CAS."""
    eff_layout = layout or resolve_host_state_layout()
    cache_key = (str(eff_layout.root), str(server.id), branch_name)
    with _BRANCH_LIST_CACHE_LOCK:
        cached_entry = _BRANCH_LIST_CACHE.get(cache_key)
        if cached_entry is not None:
            _BRANCH_LIST_CACHE.move_to_end(cache_key)

    if cached_entry is not None:
        cached_sig, cached_items, cached_has_uncommitted = cached_entry
        cached_worktree = Path(cached_sig[0])
        cached_addon_dir = str(cached_sig[3])
        current_sig = _compute_branch_list_signature(
            eff_layout, str(server.id), branch_name, cached_worktree, cached_addon_dir
        )
        if current_sig is not None and current_sig == cached_sig:
            return _clone_cached_items(cached_items), cached_has_uncommitted

    eff_layout, _server_root, worktree, lockfile = _resolve_worktree_and_lockfile(
        server, branch_name, layout=eff_layout, require_writable=False
    )
    branch_loader = _effective_branch_loader(lockfile, server)
    addon_dir_name = get_addon_dir_name(branch_loader)
    head_lf = _read_head_lockfile(eff_layout, str(server.id), branch_name)
    committed_map: dict[str, str] = {}
    if head_lf is not None:
        for hf in head_lf.files:
            committed_map[hf.path] = hf.sha256

    cas = ArtifactCas(eff_layout.cas)
    now = datetime.now(UTC)
    results: list[dict[str, Any]] = []
    known_paths: set[str] = set()
    has_uncommitted = False

    # Detect lockfile deletions compared to HEAD
    worktree_paths = {f.path for f in lockfile.files}
    for hpath in committed_map:
        if hpath.startswith(f"{addon_dir_name}/") and hpath not in worktree_paths:
            has_uncommitted = True
            break

    for entry in lockfile.files:
        known_paths.add(entry.path)
        if not entry.path.startswith(f"{addon_dir_name}/"):
            continue
        filename = Path(entry.path).name
        is_disabled = filename.lower().endswith(".jar.disabled")
        is_committed = committed_map.get(entry.path) == entry.sha256
        if not is_committed:
            has_uncommitted = True

        meta = _parse_jar_from_cas_or_worktree(
            cas,
            worktree,
            entry.path,
            entry.sha256,
            preferred_server_type=branch_loader,
            layout=eff_layout,
        )
        display_name = (meta.name if meta and meta.name else None) or (
            meta.mod_id if meta and meta.mod_id else None
        ) or filename.removesuffix(".jar.disabled").removesuffix(".jar")
        version = (meta.version if meta and meta.version else None) or "locked"
        description = (meta.description if meta and meta.description else None) or ""
        author = ", ".join(meta.authors) if meta and meta.authors else ""
        loader = (meta.loader if meta and meta.loader else None) or lockfile.loader.id
        mod_id = meta.mod_id if meta else None
        warning = meta.warning if meta else None
        deps = list(meta.dependencies) if meta and meta.dependencies else []
        icon_url = meta.icon_data_url if meta else None
        sha512_val = entry.sha512
        sha1_val = entry.sha1
        if not icon_url and not entry.project_id and not sha512_val and not sha1_val:
            sha512_val, sha1_val = _get_or_compute_secondary_hashes(entry.sha256, cas=cas)

        results.append(
            {
                "plugin_id": branch_plugin_id(str(server.id), branch_name, entry.path),
                "server_id": str(server.id),
                "name": display_name,
                "version": version,
                "description": description,
                "author": author,
                "status": "disabled" if is_disabled else "enabled",
                "dependencies": deps,
                "installed_at": now,
                "updated_at": now,
                "source": (
                    entry.origin.value
                    if hasattr(entry.origin, "value")
                    else str(entry.origin)
                ),
                "filename": filename,
                "pending_deletion": False,
                "pending_deletion_requested_at": None,
                "external_project_id": entry.project_id,
                "external_version_id": entry.version_id,
                "external_url": None,
                "checksum": entry.sha256,
                "icon_url": icon_url,
                "loader": loader,
                "mod_id": mod_id,
                "is_disabled_on_disk": is_disabled,
                "warning": warning,
                "branch_name": branch_name,
                "is_committed": is_committed,
                "_sha256": entry.sha256,
                "_sha512": sha512_val,
                "_sha1": sha1_val,
            }
        )

    # Also surface any uncommitted .jar dropped directly in the worktree addon folder
    for rel, raw_bytes in _uncommitted_jars_in_worktree(worktree, addon_dir_name, known_paths):
        has_uncommitted = True
        filename = Path(rel).name
        is_disabled = filename.lower().endswith(".jar.disabled")
        digest = hashlib.sha256(raw_bytes).hexdigest()
        server_type_str = branch_loader or ""
        cache_key = (digest, server_type_str)
        meta = _get_cached_jar_metadata(cache_key)
        if meta is None:
            with contextlib.suppress(Exception):
                meta = parse_jar_metadata(
                    raw_bytes,
                    preferred_server_type=branch_loader,
                    include_java_version=False,
                )
            if meta is not None:
                _set_cached_jar_metadata(cache_key, meta)
        icon_url = meta.icon_data_url if meta else None
        sha512_val: str | None = None
        sha1_val: str | None = None
        if not icon_url:
            sha512_val, sha1_val = _get_or_compute_secondary_hashes(digest, raw_bytes=raw_bytes)
        display_name = (meta.name if meta and meta.name else None) or (
            meta.mod_id if meta and meta.mod_id else None
        ) or filename.removesuffix(".jar.disabled").removesuffix(".jar")
        results.append(
            {
                "plugin_id": branch_plugin_id(str(server.id), branch_name, rel),
                "server_id": str(server.id),
                "name": display_name,
                "version": (meta.version if meta and meta.version else None) or "uncommitted",
                "description": (meta.description if meta and meta.description else None) or "",
                "author": ", ".join(meta.authors) if meta and meta.authors else "",
                "status": "disabled" if is_disabled else "enabled",
                "dependencies": list(meta.dependencies) if meta and meta.dependencies else [],
                "installed_at": now,
                "updated_at": now,
                "source": "worktree",
                "filename": filename,
                "pending_deletion": False,
                "pending_deletion_requested_at": None,
                "external_project_id": None,
                "external_version_id": None,
                "external_url": None,
                "checksum": digest,
                "icon_url": icon_url,
                "loader": meta.loader if meta else lockfile.loader.id,
                "mod_id": meta.mod_id if meta else None,
                "is_disabled_on_disk": is_disabled,
                "warning": meta.warning if meta else None,
                "branch_name": branch_name,
                "is_committed": False,
                "_sha256": digest,
                "_sha512": sha512_val,
                "_sha1": sha1_val,
            }
        )

    sig = _compute_branch_list_signature(
        eff_layout, str(server.id), branch_name, worktree, addon_dir_name
    )
    if sig is not None:
        with _BRANCH_LIST_CACHE_LOCK:
            _BRANCH_LIST_CACHE[cache_key] = (
                sig,
                _clone_cached_items(results),
                has_uncommitted,
            )
            _BRANCH_LIST_CACHE.move_to_end(cache_key)
            while len(_BRANCH_LIST_CACHE) > _BRANCH_LIST_CACHE_MAX:
                _BRANCH_LIST_CACHE.popitem(last=False)

    return results, has_uncommitted


def _branch_mutation(operation):
    @wraps(operation)
    async def run(*, server: Server, branch_name: str, layout=None, **kwargs):
        from sqlalchemy import select

        from app.core.persistence.db import database
        from app.modules.versioning.infrastructure.models import ServerBranchModel

        layout = layout or resolve_host_state_layout()
        async with RepoLeaseManager(locks_dir=layout.locks).acquire(
            str(server.id), holder=operation.__name__
        ):
            if branch_name != MAIN_BRANCH:
                async with database.session_factory() as session:
                    row = await session.scalar(
                        select(ServerBranchModel).where(
                            ServerBranchModel.server_id == str(server.id),
                            ServerBranchModel.name == branch_name,
                        )
                    )
                    if row and (row.status == "archived" or row.is_protected):
                        raise BranchProtectedError(f"Branch '{branch_name}' is read-only")
            try:
                return await operation(
                    server=server, branch_name=branch_name, layout=layout, **kwargs
                )
            finally:
                invalidate_branch_plugin_cache(str(server.id), branch_name)

    return run


@_branch_mutation
async def install_branch_modrinth_plugin(
    *,
    server: Server,
    branch_name: str,
    project_id: str,
    version_id: str | None = None,
    minecraft_version: str | None = None,
    event_bus: EventBus | None = None,
    provider: Any = None,
    layout: HostStateLayout | None = None,
) -> dict[str, Any]:
    """Download Modrinth JAR into CAS and register it in branch ``onx-jars.lock.json``."""
    eff_layout, _server_root, worktree, lockfile = _resolve_worktree_and_lockfile(
        server, branch_name, layout=layout, require_writable=True
    )
    server_type = _effective_branch_loader(lockfile, server)
    if server_type == "vanilla":
        raise ValidationError(
            "Vanilla servers do not support plugin installs from a catalog",
            field="server_type",
        )

    eff_provider = provider or build_plugin_catalog_provider()
    mc_ver = minecraft_version or _effective_branch_mc(lockfile, server)
    all_candidates: list[Any] = []
    if version_id:
        try:
            ver = await eff_provider.get_version(version_id)
        except (DownloadError, DownloadTimeoutError) as exc:
            raise ProviderError(eff_provider.name, "fetch-version", str(exc)) from exc
        if ver.project_id != project_id:
            raise ValidationError(
                "Requested version does not belong to this project", field="version_id"
            )
        if not is_version_loader_compatible(server_type, ver.loaders):
            raise ValidationError(
                f"Version '{ver.version_number}' targets {', '.join(ver.loaders)} "
                f"and is not compatible with server loader '{server_type}'",
                field="version_id",
            )
        from app.modules.plugin.application.services.version_selector import (
            _game_version_matches,
            is_mc26_incompatible_for_server,
        )

        if is_mc26_incompatible_for_server(mc_ver, ver.game_versions):
            raise ValidationError(
                f"Version '{ver.version_number}' requires Minecraft 26.x (Java 25) "
                f"and cannot run on Minecraft {mc_ver}",
                field="version_id",
            )
        notice = ""
        notice_kind = ""
        if ver.game_versions and not any(
            _game_version_matches(mc_ver, gv) for gv in ver.game_versions
        ):
            notice = (
                f"Selected version '{ver.version_number}' does not explicitly list "
                f"Minecraft {mc_ver} compatibility."
            )
            notice_kind = "version_mismatch"
        all_candidates = [ver]
    else:
        try:
            page = await eff_provider.get_project_versions(project_id)
        except (DownloadError, DownloadTimeoutError) as exc:
            raise ProviderError(eff_provider.name, "fetch-versions", str(exc)) from exc
        selection = select_best_version(server_type, mc_ver, page.items)
        if selection.selected is None:
            raise ValidationError(
                selection.notice or "No compatible plugin version found", field="version_id"
            )
        ver = selection.selected
        notice = selection.notice
        notice_kind = selection.notice_kind
        all_candidates = list(selection.available)

    addon_dir_name = get_addon_dir_name(server_type)
    project_info = None
    if hasattr(eff_provider, "get_project"):
        with contextlib.suppress(Exception):
            project_info = await eff_provider.get_project(project_id)

    if (
        project_info is not None
        and str(getattr(project_info, "server_side", "") or "").strip().lower()
        == "unsupported"
    ):
        mod_title = (
            (getattr(project_info, "title", None) or "").strip()
            or ver.name
            or project_id
        )
        raise MCSError(
            message=(
                f"{mod_title} is a client-only mod and cannot be installed "
                "on a dedicated server"
            ),
            code="CLIENT_ONLY_MOD",
            http_status=422,
        )

    allowed_loaders = compatible_loaders_for_server(server_type)
    tried_version_ids: set[str] = set()
    skipped_java_build: tuple[str, int, int] | None = None
    max_java_fallback_attempts = 1 if version_id else 5

    plugin_file: PluginFile | None = None
    safe_filename = ""
    relpath = ""
    content = b""
    meta: ModMetadata | None = None
    meta_loader: str | None = None

    for _attempt in range(max_java_fallback_attempts):
        tried_version_ids.add(ver.version_id)
        plugin_file = None
        for f in ver.files:
            if f.primary:
                plugin_file = f
                break
        if plugin_file is None and ver.files:
            plugin_file = ver.files[0]
        if plugin_file is None:
            raise InvalidValueError(
                field="version.files",
                value=ver.version_id,
                reason="version has no downloadable file",
            )

        raw_filename = plugin_file.filename
        if not raw_filename or ".." in raw_filename or "/" in raw_filename or "\\" in raw_filename:
            raise InvalidValueError(
                field="filename", value=raw_filename, reason="Invalid plugin filename"
            )

        target_path = sanitize_addon_filename(raw_filename, worktree / addon_dir_name)
        safe_filename = target_path.name
        relpath = validate_canonical_relpath(f"{addon_dir_name}/{safe_filename}")

        if any(f.path.casefold() == relpath.casefold() for f in lockfile.files):
            raise ConflictError(
                f"A file named '{safe_filename}' already exists on branch '{branch_name}'"
            )

        if not plugin_file.sha1 and not plugin_file.sha512:
            raise CorruptedDownloadError(
                plugin_file.url,
                "catalog supplied neither sha1 nor sha512 checksum for verification",
            )
        content = await eff_provider.download(
            plugin_file.url,
            expected_sha1=plugin_file.sha1 or None,
            expected_sha512=plugin_file.sha512 or None,
        )

        try:
            meta = validate_addon_jar(
                safe_filename,
                content,
                server_type=server_type,
            )
        except (InvalidJarError, InvalidPluginJarError) as exc:
            raise MCSError(
                message=(
                    f"Downloaded addon '{safe_filename}' is incompatible with "
                    f"'{server_type}': {exc.message}"
                ),
                code="NO_COMPATIBLE_VERSION",
                http_status=422,
            ) from exc

        meta_loader = meta.loader.strip().lower() if meta and meta.loader else None
        if (
            meta_loader
            and server_type.strip().lower() in LOADER_COMPATIBILITY
            and allowed_loaders
            and meta_loader not in allowed_loaders
        ):
            raise MCSError(
                message=(
                    f"Downloaded addon '{safe_filename}' targets loader '{meta_loader}', "
                    f"which is incompatible with '{server_type}'."
                ),
                code="NO_COMPATIBLE_VERSION",
                http_status=422,
            )

        if meta.is_client_only:
            mod_title = (
                (getattr(project_info, "title", None) or "").strip()
                or meta.name
                or meta.mod_id
                or safe_filename
            )
            raise MCSError(
                message=(
                    f"{mod_title} is a client-only mod and cannot be installed "
                    "on a dedicated server"
                ),
                code="CLIENT_ONLY_MOD",
                http_status=422,
            )

        java_ok, target_java, _java_reason = check_jar_java_compatibility(
            meta.required_java_version,
            minecraft_version=mc_ver,
        )
        if java_ok:
            break

        assert meta.required_java_version is not None and target_java is not None
        if skipped_java_build is None:
            skipped_java_build = (
                ver.version_number,
                meta.required_java_version,
                target_java,
            )
        if version_id:
            raise MCSError(
                message=(
                    f"Version '{ver.version_number}' ({safe_filename}) requires "
                    f"Java {meta.required_java_version}, but this branch runs "
                    f"Java {target_java} (Minecraft {mc_ver})."
                ),
                code="NO_COMPATIBLE_VERSION",
                http_status=422,
            )

        remaining = [v for v in all_candidates if v.version_id not in tried_version_ids]
        next_sel = (
            select_best_version(server_type, mc_ver, remaining)
            if remaining
            else None
        )
        if next_sel is None or next_sel.selected is None:
            first_ver, first_req_java, first_srv_java = skipped_java_build
            raise MCSError(
                message=(
                    f"No compatible build found for Java {first_srv_java} "
                    f"(Minecraft {mc_ver}): build '{first_ver}' requires "
                    f"Java {first_req_java}, but this branch runs Java {first_srv_java}."
                ),
                code="NO_COMPATIBLE_VERSION",
                http_status=422,
            )
        ver = next_sel.selected
        notice = next_sel.notice
        notice_kind = next_sel.notice_kind
    else:
        assert skipped_java_build is not None
        first_ver, first_req_java, first_srv_java = skipped_java_build
        raise MCSError(
            message=(
                f"No compatible build found for Java {first_srv_java} "
                f"(Minecraft {mc_ver}): build '{first_ver}' requires "
                f"Java {first_req_java}, but this branch runs Java {first_srv_java}."
            ),
            code="NO_COMPATIBLE_VERSION",
            http_status=422,
        )

    assert plugin_file is not None and meta is not None
    if skipped_java_build is not None:
        skipped_ver, skipped_req_java, target_srv_java = skipped_java_build
        notice = (
            f"Skipped {skipped_ver} (requires Java {skipped_req_java}, branch runs "
            f"Java {target_srv_java}) — installed compatible version {ver.version_number}."
        )
        notice_kind = "java_fallback"

    cas = ArtifactCas(eff_layout.cas)
    sha256_digest = cas.put_bytes(content)

    sha1_val = (
        plugin_file.sha1.lower()
        if plugin_file.sha1 and _SHA1_RE.match(plugin_file.sha1.lower())
        else None
    )
    sha512_val = (
        plugin_file.sha512.lower()
        if plugin_file.sha512 and _SHA512_RE.match(plugin_file.sha512.lower())
        else None
    )

    new_entry = LockfileFile(
        path=relpath,
        sha256=sha256_digest,
        size=len(content),
        optional=False,
        env_server=EnvServer.REQUIRED,
        origin=Origin.MODRINTH,
        sha512=sha512_val,
        sha1=sha1_val,
        project_id=project_id,
        version_id=ver.version_id,
    )
    updated_lockfile = replace(lockfile, files=lockfile.files + (new_entry,))
    _write_branch_lockfile(worktree, updated_lockfile)

    normalized_ver_loaders = {
        str(ldr).strip().lower()
        for ldr in (ver.loaders or ())
        if str(ldr).strip()
    }
    matched_ver_loader = next(
        (ldr for ldr in allowed_loaders if ldr in normalized_ver_loaders),
        None,
    )
    resolved_loader = (
        meta.loader
        if meta and meta_loader and (not allowed_loaders or meta_loader in allowed_loaders)
        else matched_ver_loader
        or (meta.loader if meta else None)
        or (ver.loaders[0] if ver.loaders else None)
    )

    pid = branch_plugin_id(str(server.id), branch_name, relpath)
    if event_bus is not None:
        await event_bus.publish(
            PluginInstalledEvent(
                plugin_id=pid,
                server_id=str(server.id),
                version=ver.version_number,
                name=ver.name or project_id,
                file_name=safe_filename,
                source="modrinth",
                branch_name=branch_name,
            )
        )

    return {
        "plugin_id": pid,
        "version": ver.version_number,
        "filename": safe_filename,
        "source": eff_provider.name,
        "notice": notice,
        "notice_kind": notice_kind,
        "loader": resolved_loader,
        "mod_id": meta.mod_id if meta else None,
        "warning": meta.warning if meta else None,
        "checksum": sha256_digest,
        "branch_name": branch_name,
        "is_committed": False,
    }


@_branch_mutation
async def upload_branch_addon(
    *,
    server: Server,
    branch_name: str,
    filename: str,
    file_content: bytes,
    event_bus: EventBus | None = None,
    layout: HostStateLayout | None = None,
) -> dict[str, Any]:
    """Ingest uploaded JAR into CAS and register it in branch ``onx-jars.lock.json``."""
    eff_layout, _server_root, worktree, lockfile = _resolve_worktree_and_lockfile(
        server, branch_name, layout=layout, require_writable=True
    )
    branch_loader = _effective_branch_loader(lockfile, server)
    branch_mc = _effective_branch_mc(lockfile, server)
    meta = validate_addon_jar(
        filename,
        file_content,
        server_type=branch_loader,
    )
    java_ok, target_java, _java_reason = check_jar_java_compatibility(
        meta.required_java_version,
        minecraft_version=branch_mc,
    )
    if not java_ok and meta.required_java_version is not None and target_java is not None:
        raise InvalidPluginJarError(
            f"Uploaded addon '{filename}' requires Java {meta.required_java_version}, "
            f"but branch '{branch_name}' runs Java {target_java} (Minecraft {branch_mc})."
        )
    addon_dir_name = get_addon_dir_name(branch_loader)
    target_path = sanitize_addon_filename(filename, worktree / addon_dir_name)
    safe_filename = target_path.name
    relpath = validate_canonical_relpath(f"{addon_dir_name}/{safe_filename}")

    if any(f.path.casefold() == relpath.casefold() for f in lockfile.files):
        raise ConflictError(
            f"A file named '{safe_filename}' already exists on branch '{branch_name}'"
        )
    cas = ArtifactCas(eff_layout.cas)
    sha256_digest = cas.put_bytes(file_content)

    new_entry = LockfileFile(
        path=relpath,
        sha256=sha256_digest,
        size=len(file_content),
        optional=False,
        env_server=EnvServer.REQUIRED,
        origin=Origin.USER,
    )
    updated_lockfile = replace(lockfile, files=lockfile.files + (new_entry,))
    _write_branch_lockfile(worktree, updated_lockfile)

    pid = branch_plugin_id(str(server.id), branch_name, relpath)
    mod_name = meta.name or meta.mod_id or target_path.stem
    if event_bus is not None:
        await event_bus.publish(
            PluginInstalledEvent(
                plugin_id=pid,
                server_id=str(server.id),
                version=meta.version or "unknown",
                name=mod_name,
                file_name=safe_filename,
                source="user",
                branch_name=branch_name,
            )
        )

    return {
        "plugin_id": pid,
        "name": mod_name,
        "version": meta.version or "unknown",
        "filename": safe_filename,
        "source": "user",
        "checksum": sha256_digest,
        "loader": meta.loader,
        "mod_id": meta.mod_id,
        "warning": meta.warning,
        "branch_name": branch_name,
        "is_committed": False,
    }


@_branch_mutation
async def remove_branch_plugin(
    *,
    server: Server,
    branch_name: str,
    plugin_identifier: str,
    event_bus: EventBus | None = None,
    layout: HostStateLayout | None = None,
) -> None:
    """Remove a plugin/mod entry from branch ``onx-jars.lock.json`` without touching main or CAS."""
    _eff_layout, _server_root, worktree, lockfile = _resolve_worktree_and_lockfile(
        server, branch_name, layout=layout, require_writable=True
    )
    server_id = str(server.id)
    addon_dir_name = get_addon_dir_name(_effective_branch_loader(lockfile, server))

    remaining: list[LockfileFile] = []
    removed: LockfileFile | None = None
    for entry in lockfile.files:
        bid = branch_plugin_id(server_id, branch_name, entry.path)
        fname = Path(entry.path).name
        targets = (bid, entry.path, fname, entry.project_id or "")
        if removed is None and plugin_identifier in targets:
            removed = entry
            continue
        remaining.append(entry)

    # Also check uncommitted raw files in worktree addon dir
    removed_untracked_rel: str | None = None
    if removed is None:
        tracked = {f.path for f in lockfile.files}
        for rel, _ in _uncommitted_jars_in_worktree(worktree, addon_dir_name, tracked):
            bid = branch_plugin_id(server_id, branch_name, rel)
            if plugin_identifier in (bid, rel, Path(rel).name):
                removed_untracked_rel = rel
                break

    if removed is None and removed_untracked_rel is None:
        raise NotFoundError(f"Plugin '{plugin_identifier}' not found on branch '{branch_name}'")

    target_rel = removed.path if removed is not None else removed_untracked_rel
    if removed is not None:
        updated_lockfile = replace(lockfile, files=tuple(remaining))
        _write_branch_lockfile(worktree, updated_lockfile)

    # Remove any matching jar inside the branch worktree (never in CAS, never in live server root).
    if target_rel:
        candidate = worktree / target_rel
        if candidate.is_file() and not candidate.is_symlink():
            with contextlib.suppress(OSError):
                candidate.unlink(missing_ok=True)

    if event_bus is not None:
        await event_bus.publish(
            PluginUninstalledEvent(
                plugin_id=plugin_identifier,
                server_id=server_id,
                name=Path(target_rel).name if target_rel else plugin_identifier,
                branch_name=branch_name,
            )
        )


@_branch_mutation
async def toggle_branch_plugin(
    *,
    server: Server,
    branch_name: str,
    plugin_identifier: str,
    enabled: bool,
    event_bus: EventBus | None = None,
    layout: HostStateLayout | None = None,
) -> dict[str, Any]:
    """Enable/disable a plugin/mod in the branch ``onx-jars.lock.json`` (.jar <-> .jar.disabled)."""
    _eff_layout, _server_root, worktree, lockfile = _resolve_worktree_and_lockfile(
        server, branch_name, layout=layout, require_writable=True
    )
    server_id = str(server.id)
    new_files: list[LockfileFile] = []
    toggled: LockfileFile | None = None
    updated_entry: LockfileFile | None = None

    for entry in lockfile.files:
        bid = branch_plugin_id(server_id, branch_name, entry.path)
        fname = Path(entry.path).name
        targets = (bid, entry.path, fname, entry.project_id or "")
        if toggled is None and plugin_identifier in targets:
            toggled = entry
            if enabled and entry.path.lower().endswith(".jar.disabled"):
                new_path = entry.path[:-9]
            elif not enabled and entry.path.lower().endswith(".jar"):
                new_path = f"{entry.path}.disabled"
            else:
                new_path = entry.path
            updated_entry = replace(entry, path=new_path)
            new_files.append(updated_entry)
        else:
            new_files.append(entry)

    if toggled is None or updated_entry is None:
        addon_dir_name = get_addon_dir_name(_effective_branch_loader(lockfile, server))
        tracked = {f.path for f in lockfile.files}
        matched_untracked: tuple[str, Path] | None = None
        for rel, _raw_bytes in _uncommitted_jars_in_worktree(worktree, addon_dir_name, tracked):
            bid = branch_plugin_id(server_id, branch_name, rel)
            if plugin_identifier in (bid, rel, Path(rel).name):
                matched_untracked = (rel, worktree / rel)
                break

        if matched_untracked is None:
            raise NotFoundError(
                f"Plugin '{plugin_identifier}' not found on branch '{branch_name}'"
            )

        old_rel, old_disk_path = matched_untracked
        if enabled and old_rel.lower().endswith(".jar.disabled"):
            new_rel = old_rel[:-9]
        elif not enabled and old_rel.lower().endswith(".jar"):
            new_rel = f"{old_rel}.disabled"
        else:
            new_rel = old_rel

        if new_rel != old_rel:
            new_disk_path = worktree / new_rel
            old_disk_path.rename(new_disk_path)

        fname = Path(new_rel).name
        if event_bus is not None:
            clean_name = fname[:-9] if fname.lower().endswith(".disabled") else fname
            clean_name = clean_name[:-4] if clean_name.lower().endswith(".jar") else clean_name
            ev_cls = PluginEnabledEvent if enabled else PluginDisabledEvent
            await event_bus.publish(
                ev_cls(
                    plugin_id=branch_plugin_id(server_id, branch_name, new_rel),
                    server_id=server_id,
                    name=clean_name or fname,
                    filename=fname,
                    branch_name=branch_name,
                )
            )
        return {
            "plugin_id": branch_plugin_id(server_id, branch_name, new_rel),
            "enabled": enabled,
            "filename": fname,
            "branch_name": branch_name,
        }

    if toggled.path != updated_entry.path:
        _write_branch_lockfile(worktree, replace(lockfile, files=tuple(new_files)))

    if event_bus is not None:
        fname = Path(updated_entry.path).name
        clean_name = fname[:-9] if fname.lower().endswith(".disabled") else fname
        clean_name = clean_name[:-4] if clean_name.lower().endswith(".jar") else clean_name
        ev_cls = PluginEnabledEvent if enabled else PluginDisabledEvent
        await event_bus.publish(
            ev_cls(
                plugin_id=branch_plugin_id(server_id, branch_name, updated_entry.path),
                server_id=server_id,
                name=clean_name or fname,
                filename=fname,
                branch_name=branch_name,
            )
        )

    return {
        "plugin_id": branch_plugin_id(server_id, branch_name, updated_entry.path),
        "enabled": enabled,
        "filename": Path(updated_entry.path).name,
        "branch_name": branch_name,
    }


def sync_main_lockfile_addons_to_server_root(
    server: Server,
    *,
    layout: HostStateLayout | None = None,
    force_prune: bool = False,
) -> None:
    """Sync ``main``'s lockfile and materialize CAS addon JARs to the live server root."""
    deployment = getattr(server, "deployment", None)
    if deployment is None or not deployment.root_path:
        return
    server_root = Path(deployment.root_path)
    if not server_root.is_dir():
        return
    check_not_symlink_or_reparse(server_root)

    eff_layout = layout or resolve_host_state_layout()
    head_lf = _read_head_lockfile(eff_layout, str(server.id), MAIN_BRANCH)
    if head_lf is None:
        return

    with contextlib.suppress(Exception):
        LockfileService(eff_layout).write(str(server.id), head_lf)

    status_val = str(getattr(server.status, "value", server.status) or "").lower()
    sync_lockfile_addons_to_dir(
        _effective_branch_loader(head_lf, server),
        server_root,
        head_lf,
        ArtifactCas(eff_layout.cas),
        prune=force_prune or status_val == "stopped",
    )
