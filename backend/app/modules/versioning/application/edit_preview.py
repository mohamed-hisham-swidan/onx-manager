"""Content-bound saved/deployed/live plans for operator-initiated mutations."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import stat
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from app.core.allowlist import CLASS_D_PANEL_KEYS, classify
from app.core.exceptions import ConflictError
from app.core.safe_paths import open_safe_path_fd
from app.modules.versioning.domain.lockfile import LockfileV21, parse_lockfile
from app.modules.versioning.infrastructure.clean_export import _parse_properties, _render_properties

Choice = Literal["saved", "live"]
_LOCK = "onx-jars.lock.json"


async def preview_server_edit(
    layout,
    server_id: str,
    operation: str,
    ref: str | None = None,
    *,
    root: Path | None = None,
) -> EditPreview:
    from app.core.persistence.db import database
    from app.modules.server.infrastructure.repository import SQLServerRepository
    from app.modules.shared.value_objects import ServerId
    from app.modules.versioning.application.lockfile_service import LockfileService
    from app.modules.versioning.infrastructure.refresh_journal import RefreshJournalRepository

    if root is None:
        async with database.session_factory() as session:
            server = await SQLServerRepository(session).get(ServerId(server_id))
        if server is None or server.deployment is None:
            raise ConflictError("Server deployment root is unavailable")
        root = Path(server.deployment.server_directory()).absolute()
    repo = layout.repo_dir(server_id) / "repo.git"
    selected = (
        None
        if operation == "to-advanced"
        else await asyncio.to_thread(saved_revision, repo, ref or "refs/heads/main")
    )
    deployed = await asyncio.to_thread(_deployed_marker, root)
    if deployed is None and operation != "to-advanced":
        journal = await RefreshJournalRepository(layout).get_latest_deployed_for_server(server_id)
        deployed = journal.target_main_sha or None if journal is not None else None
    return await asyncio.to_thread(
        build_edit_preview,
        server_id=server_id,
        operation=operation,
        root=root,
        repo=repo,
        saved_sha=selected,
        deployed_sha=deployed,
        host_lock=LockfileService(layout).path_for(server_id),
    )


def _deployed_marker(root: Path) -> str | None:
    try:
        with _open_regular(root, ".onx-complete.json") as stream:
            sha = json.load(stream).get("target_main_sha")
    except FileNotFoundError:
        return None
    if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", sha):
        raise ConflictError("Deployed revision marker is invalid")
    return sha


_INTERNAL = {
    ".git",
    ".onx",
    ".onx-manager",
    ".mcsmanager",
    ".onx-complete.json",
    ".onx-tree-identity.json",
}
_GENERATED = {_LOCK, ".gitattributes", "eula.txt", "user_jvm_args.txt", "run.sh", "run.bat"}


def saved_lockfile(repo: Path, sha: str) -> LockfileV21:
    return parse_lockfile(_git(repo, "show", f"{sha}:{_LOCK}"))


class EditSelection(BaseModel):
    preview_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    choices: dict[str, Choice]


@dataclass(frozen=True)
class EditRow:
    path: str
    classification: str
    saved_change: str
    live_change: str
    action: str
    live_content_sha256: str | None


@dataclass(frozen=True)
class EditPreview:
    server_id: str
    operation: str
    saved_sha: str | None
    deployed_sha: str | None
    deployed_lock_sha256: str | None
    live_sha256: str
    preview_id: str
    entries: tuple[EditRow, ...]

    def resolve(self, selection: EditSelection) -> dict[str, Choice]:
        if selection.preview_id != self.preview_id:
            raise ConflictError("Saved, deployed or live sources changed; review a new preview")
        conflicts = {entry.path for entry in self.entries if entry.action == "conflict"}
        if selection.choices.keys() != conflicts:
            raise ConflictError("Choose saved or live explicitly for every conflict in the preview")
        return selection.choices

    def overlay(self, root: Path, staging: Path, selection: EditSelection) -> set[str]:
        choices = self.resolve(selection)
        # Work against the new tree only. Rollback's original bytes stay intact.
        suppressed = set()
        for entry in self.entries:
            action = choices.get(entry.path, entry.action)
            target = staging / entry.path
            if action in {"saved", "regenerate"}:
                suppressed.add(entry.path)
                continue
            if action not in {"live", "carry"}:
                continue
            if entry.path == "server.properties":
                panel = {
                    k: v for k, v in _parse_properties(target.read_bytes()).items() if _panel_key(k)
                }
                if entry.live_content_sha256 is not None:
                    with _open_regular(root, entry.path) as source:
                        raw = source.read()
                    if hashlib.sha256(raw).hexdigest() != entry.live_content_sha256:
                        raise ConflictError("Live files changed while applying the preview")
                    panel.update(_user_properties(raw))
                target.write_bytes(_render_properties(panel))
                continue
            if entry.live_content_sha256 is None:
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with _open_regular(root, entry.path) as source, target.open("wb") as dest:
                    digest = hashlib.sha256()
                    while chunk := source.read(1024 * 1024):
                        digest.update(chunk)
                        dest.write(chunk)
                    if digest.hexdigest() != entry.live_content_sha256:
                        raise ConflictError("Live files changed while applying the preview")
                    target.chmod(stat.S_IMODE(os.fstat(source.fileno()).st_mode))
        return suppressed


def _panel_key(key: str) -> bool:
    return key in CLASS_D_PANEL_KEYS or key.startswith("management-server-")


def _user_properties(raw: bytes) -> dict[str, str]:
    return {k: v for k, v in _parse_properties(raw).items() if not _panel_key(k)}


def _properties_digest(raw: bytes) -> str:
    return hashlib.sha256(_render_properties(_user_properties(raw))).hexdigest()


def _open_regular(root: Path, path: str):
    fd = open_safe_path_fd(str(root), path, flags=os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ConflictError(f"Live source is not a regular file: {path}")
    return os.fdopen(fd, "rb")


def _git(repo: Path, *args: str) -> bytes:
    result = subprocess.run(["git", "--git-dir", str(repo), *args], capture_output=True, timeout=30)
    if result.returncode != 0:
        raise ConflictError(
            "A preview Git source is unavailable; select an existing saved revision"
        )
    return result.stdout


def _root_commit(repo: Path, sha: str) -> str:
    lines = [
        line.strip()
        for line in _git(repo, "rev-list", "--max-parents=0", "--end-of-options", sha)
        .decode()
        .splitlines()
        if line.strip()
    ]
    if not lines or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", lines[0]):
        raise ConflictError("Initial saved revision is unavailable")
    return lines[0]


def saved_revision(repo: Path, ref: str = "refs/heads/main") -> str:
    sha = (
        _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
        .decode()
        .strip()
    )
    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", sha):
        raise ConflictError("Invalid saved revision")
    return sha


def _saved_files(repo: Path, sha: str | None) -> dict[str, str]:
    if sha is None:
        return {}
    files: dict[str, str] = {}
    records = _git(repo, "ls-tree", "-rz", sha).split(b"\0")
    with subprocess.Popen(
        ["git", "--git-dir", str(repo), "cat-file", "--batch"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as process:
        assert process.stdin is not None and process.stdout is not None
        try:
            for record in records:
                if not record:
                    continue
                descriptor, raw_path = record.split(b"\t", 1)
                mode, kind, oid = descriptor.split(b" ", 2)
                path = raw_path.decode()
                if mode not in {b"100644", b"100755"} or kind != b"blob":
                    raise ConflictError("Saved source contains unsupported links or submodules")
                if path in _GENERATED and path != _LOCK:
                    continue
                process.stdin.write(oid + b"\n")
                process.stdin.flush()
                header = process.stdout.readline().split()
                if len(header) != 3 or header[:2] != [oid, b"blob"]:
                    raise ConflictError("A saved file is unavailable in Git")
                size = int(header[2])
                if path in {_LOCK, "server.properties"}:
                    raw = process.stdout.read(size)
                    if len(raw) != size:
                        raise ConflictError("A saved file is incomplete in Git")
                    if path == _LOCK:
                        lock = parse_lockfile(raw)
                        for file in lock.files:
                            files.setdefault(file.path, file.sha256)
                        for override, digest in lock.base_overrides.items():
                            if override != "server.properties":
                                files.setdefault(override, digest)
                    else:
                        files[path] = _properties_digest(raw)
                else:
                    digest = hashlib.sha256()
                    while size:
                        chunk = process.stdout.read(min(size, 1024 * 1024))
                        if not chunk:
                            raise ConflictError("A saved file is incomplete in Git")
                        digest.update(chunk)
                        size -= len(chunk)
                    files[path] = digest.hexdigest()
                if process.stdout.read(1) != b"\n":
                    raise ConflictError("A saved file is incomplete in Git")
            process.stdin.close()
        except BaseException:
            process.kill()
            raise
    return files


def _change(base: str | None, value: str | None) -> str:
    if base == value:
        return "unchanged"
    if base is None:
        return "add"
    return "delete" if value is None else "modify"


def build_edit_preview(
    *,
    server_id: str,
    operation: str,
    root: Path,
    repo: Path,
    saved_sha: str | None,
    deployed_sha: str | None,
    host_lock: Path,
) -> EditPreview:
    if not root.is_dir() or root.is_symlink():
        raise ConflictError("Live source is not a plain directory")
    root_stat = root.stat()
    saved = _saved_files(repo, saved_sha)
    deployed = _saved_files(repo, deployed_sha)
    lock_digest = None
    deployed_lock = saved_lockfile(repo, deployed_sha) if deployed_sha is not None else None
    if deployed_lock is not None:
        lock_digest = hashlib.sha256(_git(repo, "show", f"{deployed_sha}:{_LOCK}")).hexdigest()
    live_lock = root / ".onx-manager" / _LOCK
    if not live_lock.exists():
        live_lock = root / _LOCK
    if live_lock.exists():
        with _open_regular(root, live_lock.relative_to(root).as_posix()) as stream:
            lock_bytes = stream.read()
        lock_digest = hashlib.sha256(lock_bytes).hexdigest()
        if deployed_sha is None:
            deployed_lock = parse_lockfile(lock_bytes)
            deployed = {file.path: file.sha256 for file in deployed_lock.files}
            deployed.update(
                {
                    path: digest
                    for path, digest in deployed_lock.base_overrides.items()
                    if path != "server.properties"
                }
            )
    if deployed_sha is None and saved_sha is not None:
        # No deployment was ever recorded (the server was created or converted
        # without a refresh marker/journal). The initial commit was staged
        # from the live tree at setup, so it is the trustworthy baseline for
        # files the live lock does not describe. Live-lock entries above win
        # where present; the initial tree only fills the gaps.
        with contextlib.suppress(ConflictError):
            baseline_sha = _root_commit(repo, saved_sha)
            for path, digest in _saved_files(repo, baseline_sha).items():
                deployed.setdefault(path, digest)
            deployed_sha = baseline_sha
            if deployed_lock is None:
                with contextlib.suppress(ConflictError):
                    deployed_lock = saved_lockfile(repo, baseline_sha)
    host_digest = (
        hashlib.sha256(host_lock.read_bytes()).hexdigest() if host_lock.is_file() else None
    )
    identity = hashlib.sha256()
    live: dict[str, str] = {}
    live_content: dict[str, str] = {}
    target_lock = saved_lockfile(repo, saved_sha) if saved_sha is not None else None
    regenerate = target_lock is not None and (
        deployed_lock is None
        or (target_lock.mc, target_lock.loader, target_lock.lec)
        != (deployed_lock.mc, deployed_lock.loader, deployed_lock.lec)
    )

    def fail(exc: OSError) -> None:
        raise exc

    for directory, dirs, names in os.walk(root, onerror=fail):
        base = Path(directory)
        if base == root:
            dirs[:] = [name for name in dirs if name not in _INTERNAL]
            names = [name for name in names if name not in _INTERNAL]
        dirs.sort()
        for name in dirs:
            if (base / name).is_symlink():
                raise ConflictError("Live source contains an unsupported symbolic link")
        for name in sorted(names):
            path = (base / name).relative_to(root).as_posix()
            category = classify(path)
            if category in {"REJECT-PATH", "QUARANTINE"}:
                raise ConflictError(f"Live source contains an unsupported path: {path}")
            with _open_regular(root, path) as stream:
                before = os.fstat(stream.fileno())
                plain = hashlib.sha256()
                while chunk := stream.read(1024 * 1024):
                    plain.update(chunk)
                if path == "server.properties":
                    stream.seek(0)
                    value = _properties_digest(stream.read())
                else:
                    value = plain.hexdigest()
                after = os.fstat(stream.fileno())
                if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                    after.st_size,
                    after.st_mtime_ns,
                    after.st_ctime_ns,
                ):
                    raise ConflictError(
                        "Live files changed while previewing; stop writes and try again"
                    )
            identity.update(json.dumps((path, plain.hexdigest(), before.st_mode)).encode())
            if path not in _GENERATED:
                live[path] = value
                live_content[path] = plain.hexdigest()

    rows: list[EditRow] = []
    for path in sorted(saved.keys() | deployed.keys() | live.keys()):
        category = classify(path)
        s, d, lv = saved.get(path), deployed.get(path), live.get(path)
        saved_change, live_change = _change(d, s), _change(d, lv)
        if operation == "to-advanced":
            action = "adopt" if category in {"B", "A-JAR", "A-CAS"} else "retain"
        elif re.fullmatch(r"plugins/[^/]+/metrics-server\.json", path):
            # Older snapshots can contain telemetry. Never restore an old
            # server identity over the plugin's current one.
            action = "carry"
        elif regenerate and any(
            path.startswith(prefix)
            for prefix in (
                "cache/",
                "versions/",
                "libraries/",
                ".fabric/",
                "plugins/.paper-remapped/",
            )
        ):
            action = "regenerate"
        elif s == lv:
            # Identical on both sides is unchanged, never a conflict -- in
            # particular when no deployed baseline was recorded.
            continue
        elif s is None and d is None:
            action = "carry"
        elif d is not None and s == d:
            # Saved side did not move from the deployed baseline, so any live
            # drift is server-generated or local-only. Preserve the live file
            # instead of demanding a choice that would revert it.
            action = "carry"
        elif deployed_sha is None and d is None and category in {"C", "E"}:
            action = "carry"
        elif lv != s and (lv != d or (deployed_sha is None and d is None)):
            action = "conflict"
        else:
            action = "saved"
        rows.append(
            EditRow(path, category, saved_change, live_change, action, live_content.get(path))
        )

    live_sha = identity.hexdigest()

    def _tree_of(sha: str | None) -> str | None:
        if sha is None:
            return None
        try:
            tree = _git(repo, "rev-parse", f"{sha}^{{tree}}").decode().strip()
        except ConflictError:
            return sha
        if re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", tree):
            return tree
        return sha

    preview_id = hashlib.sha256(
        json.dumps(
            (
                server_id,
                operation,
                str(root),
                root_stat.st_dev,
                root_stat.st_ino,
                _tree_of(saved_sha),
                _tree_of(deployed_sha),
                lock_digest,
                host_digest,
                # Deployment decisions concern only paths the export may
                # replace. Automatic carries follow the latest live bytes,
                # including files first written during graceful shutdown.
                live_sha if operation != "deploy" else None,
                [asdict(row) for row in rows if operation != "deploy" or row.action != "carry"],
            )
        ).encode()
    ).hexdigest()
    return EditPreview(
        server_id,
        operation,
        saved_sha,
        deployed_sha,
        lock_digest,
        live_sha,
        preview_id,
        tuple(rows),
    )
