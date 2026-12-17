from collections import defaultdict
from typing import Any

from app.modules.versioning.domain.commit_message import addon_name
from app.modules.versioning.domain.lockfile import LockfileFile, LockfileV21


def _addons(lock: LockfileV21) -> dict[str, LockfileFile]:
    return {
        item.path: item
        for item in lock.files
        if item.path.startswith(("plugins/", "mods/")) and item.path.lower().endswith(".jar")
    }


def _identity(item: LockfileFile, project: bool) -> tuple[str, ...] | None:
    kind = item.path.split("/", 1)[0]
    if project:
        return (kind, item.origin.value, item.project_id) if item.project_id else None
    return kind, addon_name(item.path).casefold()


def _unique(items: dict[str, LockfileFile], project: bool) -> dict[tuple[str, ...], str]:
    groups: dict[tuple[str, ...], list[str]] = defaultdict(list)
    for item in items.values():
        key = _identity(item, project)
        if key:
            groups[key].append(item.path)
    return {key: paths[0] for key, paths in groups.items() if len(paths) == 1}


def _core(lock: LockfileV21) -> dict[str, str]:
    return {
        item.path: item.sha256
        for item in lock.files
        if "/" not in item.path and item.path.lower().endswith(".jar")
    }


def compare_addons(
    before: LockfileV21, after: LockfileV21, changes: dict[str, str]
) -> dict[str, Any]:
    old, new = _addons(before), _addons(after)
    delta: dict[str, str] = {}
    for path in old.keys() & new.keys():
        if old.pop(path).sha256 != new.pop(path).sha256:
            delta[path] = "modified"
    # Never pair ambiguous stems or treat conflicting project IDs as an upgrade.
    for project in (True, False):
        left, right = _unique(old, project), _unique(new, project)
        for key in left.keys() & right.keys():
            a, b = old[left[key]], new[right[key]]
            if not project and a.project_id and b.project_id:
                continue
            del old[a.path], new[b.path]
            delta[b.path] = "modified"
    delta.update(dict.fromkeys(old, "removed"))
    delta.update(dict.fromkeys(new, "added"))
    core = _core(before) != _core(after)
    for path, status in changes.items():
        if not path.endswith(".jar"):
            continue
        if "/" not in path:
            core = True
        elif path.startswith(("mods/", "plugins/")):
            delta.setdefault(path, "removed" if status == "deleted" else status)
    mods: dict[str, list[dict[str, str]]] = {"added": [], "removed": [], "modified": []}
    for path in sorted(delta):
        mods[delta[path]].append({"filename": path})

    def transition(a: str, b: str) -> dict[str, str] | None:
        return {"from": a, "to": b} if a != b else None

    source = f"{before.loader.id.capitalize()} {before.mc}"
    target = f"{after.loader.id.capitalize()} {after.mc}"
    changed = (
        core or before.loader != after.loader or before.mc != after.mc or before.lec != after.lec
    )
    return {
        "mods": mods,
        "plugins_mods_changed": len(delta),
        "server_type": transition(before.loader.id, after.loader.id),
        "loader_version": transition(before.loader.version, after.loader.version),
        "minecraft_version": transition(before.mc, after.mc),
        "loader_changed": before.loader.id != after.loader.id,
        "core_jar_changed": core,
        "version_changed": changed,
        "source_version": source,
        "target_version": target,
        "runtime_changes": f"{source} → {target}" if changed else None,
    }
