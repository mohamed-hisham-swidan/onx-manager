from pathlib import Path
from typing import Any

from app.core.allowlist import classify
from app.core.exceptions import ValidationError
from app.modules.versioning.application.queries.diff_commits import _property_changes
from app.modules.versioning.domain.commit_message import suggest_message
from app.modules.versioning.domain.diff import disables_online_mode
from app.modules.versioning.domain.lockfile import parse_lockfile
from app.modules.versioning.domain.worktree_addons import compare_addons
from app.modules.versioning.infrastructure.git_repository import LOCKFILE_RELPATH
from app.modules.versioning.infrastructure.git_runner import GitRunner
from app.modules.versioning.infrastructure.git_save_commit import (
    MAX_LOCKFILE_BYTES,
    _read_lockfile,
    commit_candidates,
)
from app.modules.versioning.infrastructure.worktree_file import (
    file_preview,
    read_blob,
    read_worktree,
)


def _config_summary(
    runner: GitRunner, root: Path, sha: str, changes: dict[str, str]
) -> dict[str, Any]:
    files = {path: kind for path, kind in changes.items() if classify(path) == "B"}
    groups: dict[str, list[str]] = {"added": [], "removed": [], "modified": []}
    counts = {}
    properties = []
    warning = False
    if files:
        stats = runner.run(
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--numstat",
            "-z",
            sha,
            "--",
            cwd=root,
        )
        for record in stats.stdout.split("\0"):
            fields = record.split("\t", 2)
            if len(fields) == 3 and fields[2] in files and fields[0].isdigit():
                counts[fields[2]] = {"additions": int(fields[0]), "deletions": int(fields[1])}
    for path, kind in files.items():
        groups["removed" if kind == "deleted" else kind].append(path)
        if kind == "added" and path not in counts:
            raw = read_worktree(root, path)
            if raw is not None and b"\0" not in raw and not path.endswith(".png"):
                counts[path] = {"additions": len(raw.splitlines()), "deletions": 0}
        if path == "server.properties":
            old = "" if kind == "added" else read_blob(runner, sha, path)
            data = b"" if kind == "deleted" else read_worktree(root, path)
            if old is not None and data is not None:
                new = data.decode("utf-8", errors="replace")
                warning = disables_online_mode(old, new)
                before, after = set(old.splitlines()), set(new.splitlines())
                patch = ["-" + line for line in sorted(before - after)]
                patch.extend("+" + line for line in sorted(after - before))
                properties = _property_changes("\n".join(patch))
    settings = len(
        files.keys() & {"server.properties", "config/onx-runtime.json", "server-icon.png"}
    )
    return {
        "config_files_changed": len(files),
        "settings_changed_count": settings,
        "settings_changed": bool(settings),
        "online_mode_disabled_warning": warning,
        "configs": {
            **groups,
            "line_counts": counts,
            "server_properties_changes": properties,
            "line_changes": {
                p: {"added": v["additions"], "removed": v["deletions"]} for p, v in counts.items()
            },
            "property_changes": properties,
        },
    }


def scan_worktree(
    runner: GitRunner, root: Path, sha: str, source: str, *, include_diff: bool, path: str | None
) -> dict[str, Any]:
    if not root.is_dir() or root.is_symlink() or root.resolve() != root:
        return {"changes": [], "auto_commit": None}
    changes = commit_candidates(runner, root)
    result: dict[str, Any] = {
        "changes": [
            {"path": p, "change": changes[p], "classification": "tracked"} for p in sorted(changes)
        ],
        "auto_commit": None,
        "base_commit_id": sha,
    }
    if path is not None:
        if path not in changes:
            raise ValidationError("Choose a changed, committable file", field="path")
        result["file_diff"] = file_preview(runner, root, sha, path, changes[path])
    if include_diff:
        raw = read_blob(runner, sha, LOCKFILE_RELPATH, MAX_LOCKFILE_BYTES)
        if raw is None:
            raise ValidationError("Committed lockfile exceeds size limit", field="path")
        before = parse_lockfile(raw.encode())
        after = _read_lockfile(root) if LOCKFILE_RELPATH in changes else before
        diff = {
            "from_commit_id": sha,
            "to_commit_id": source,
            "has_changes": bool(changes),
            "java_args": {},
            "env_vars": {},
            **compare_addons(before, after, changes),
            **_config_summary(runner, root, sha, changes),
        }
        diff["summary"] = {
            "configs": diff["config_files_changed"],
            "mods": diff["plugins_mods_changed"],
            "runtime": int(diff["version_changed"]),
            "files": len(changes),
        }
        result.update(diff=diff, suggested_message=suggest_message(diff, list(changes)))
    return result
