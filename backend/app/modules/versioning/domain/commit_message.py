"""One-line suggestions derived solely from the reviewed worktree delta."""

import re
from pathlib import PurePosixPath
from typing import Any

_VERSION = re.compile(r"[-_+ ](?:v?\d|mc[-_]?\d|build[.-]?\d).*$", re.I)


def addon_name(path: str) -> str:
    stem = PurePosixPath(path).stem
    return _VERSION.sub("", stem) or stem


def _config_name(path: str) -> str:
    parts = path.split("/")
    if parts[0] in {"plugins", "mods", "config", "defaultconfigs"} and len(parts) > 1:
        name = parts[1] if len(parts) > 2 else PurePosixPath(path).stem
        return f"{name[:1].upper()}{name[1:]} config"
    return parts[-1]


def suggest_message(diff: dict[str, Any], paths: list[str]) -> str | None:
    if not paths:
        return None
    parts = []
    if diff.get("version_changed"):
        target = diff.get("target_version")
        if target and " " in target:
            parts.append(f"Upgrade to {target}")
        elif target:
            parts.append(f"Update Minecraft to {target}")
        else:
            parts.append("Update server runtime")

    mods = diff.get("mods", {})
    actions = {"added": "Add", "removed": "Remove", "modified": "Update"}
    addons = [
        (verb, item["filename"]) for key, verb in actions.items() for item in mods.get(key, [])
    ]
    configs = [path for key in actions for path in diff.get("configs", {}).get(key, [])]
    if addons:
        verbs = {verb for verb, _ in addons}
        verb = addons[0][0] if len(verbs) == 1 else "Update"
        if len(addons) > 2 or len(verbs) > 1 or (len(addons) == 2 and (parts or configs)):
            roots = {path.split("/")[0] for _, path in addons}
            noun = next(iter(roots)) if len(roots) == 1 else "addons"
            label = f"{len(addons)} {noun}"
        else:
            label = ", ".join(addon_name(path) for _, path in addons)
        parts.append(f"{verb} {label}")
    if configs:
        if len(configs) >= 3:
            label = f"{len(configs)} configs" if parts else f"{len(configs)} config files"
        elif len(configs) == 2:
            label = ", ".join(PurePosixPath(path).name for path in configs)
        else:
            label = _config_name(configs[0])
        parts.append(f"Edit {label}")
    if not parts:
        label = PurePosixPath(paths[0]).name if len(paths) == 1 else f"{len(paths)} files"
        parts.append(f"Update {label}")
    message = parts[0]
    for part in parts[1:]:
        if len(message) + len(part) + 3 > 80:
            break
        message += " & " + part[0].lower() + part[1:]
    return " ".join(message.split())[:80].rstrip(" .")
