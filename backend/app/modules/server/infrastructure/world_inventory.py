"""Confirmed, server-relative Minecraft world roots and their expected on-disk evidence."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import stat
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.allowlist import validate_canonical_relpath
from app.core.persistence.db import database
from app.modules.server.infrastructure.models import ServerWorldInventoryModel

WORLD_INVENTORY_MEMBER = ".onx-world-inventory.json"
_RESERVED_TOP = frozenset({"mcs_playerdata", "server.properties", "onx-jars.lock.json"})
_STRUCTURE = ("region", "DIM-1", "DIM1", "dimensions")
_WINDOWS_DEVICE = re.compile(r"(?:con|prn|aux|nul|(?:com|lpt)[1-9¹²³])(?:\..*)?$", re.I)


class WorldInventoryError(ValueError):
    """A confirmed world cannot be used without risking the wrong or incomplete data."""


@dataclass(frozen=True, slots=True)
class WorldRoot:
    path: str
    markers: tuple[str, ...]
    uid_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class WorldInventory:
    primary_world: str
    roots: tuple[WorldRoot, ...]

    @property
    def paths(self) -> tuple[str, ...]:
        return tuple(root.path for root in self.roots)

    def contains(self, relpath: str) -> bool:
        return any(_within(relpath, root.path) for root in self.roots)

    def to_dict(self) -> dict[str, Any]:
        return {
            "primary_world": self.primary_world,
            "roots": [
                {"path": root.path, "markers": list(root.markers), "uid_sha256": root.uid_sha256}
                for root in self.roots
            ],
        }

    @classmethod
    def from_dict(cls, document: Any) -> WorldInventory:
        try:
            raw = document["roots"]
            primary = document["primary_world"]
            paths = _validate_paths(primary, (item["path"] for item in raw))
            roots = []
            for path, item in zip(paths, raw, strict=True):
                markers = item["markers"]
                if not isinstance(markers, list) or not markers or len(markers) > 8:
                    raise WorldInventoryError(f"Missing or invalid world evidence for {path!r}")
                for marker in markers:
                    _portable_path(marker)
                uid = item.get("uid_sha256")
                if uid is not None and (
                    not isinstance(uid, str) or not re.fullmatch(r"[0-9a-f]{64}", uid)
                ):
                    raise WorldInventoryError(f"Invalid world UID evidence for {path!r}")
                if path == primary and "level.dat" not in markers:
                    raise WorldInventoryError("The confirmed primary world needs level.dat")
                roots.append(WorldRoot(path, tuple(markers), uid))
        except (KeyError, TypeError, ValueError) as exc:
            raise WorldInventoryError(f"Invalid confirmed world inventory: {exc}") from exc
        return cls(primary, tuple(roots))


def _within(path: str, ancestor: str) -> bool:
    return path == ancestor or path.startswith(ancestor + "/")


def _portable_path(path: str) -> str:
    try:
        validate_canonical_relpath(path)
    except ValueError as exc:
        raise WorldInventoryError(str(exc)) from exc
    parts = path.split("/")
    if (
        len(path) > 512
        or len(parts) > 16
        or any(len(part) > 255 or _WINDOWS_DEVICE.fullmatch(part) for part in parts)
        or any(ord(c) < 32 or c in '<>"|?*' for c in path)
    ):
        raise WorldInventoryError(f"Unsupported world path: {path!r}")
    return path


def _validate_paths(primary_world: str, roots: Iterable[str]) -> tuple[str, ...]:
    if "/" in _portable_path(primary_world):
        raise WorldInventoryError("The primary world must be directly under the server directory")
    paths = []
    aliases: list[str] = []
    for path in roots:
        if len(paths) >= 64:
            raise WorldInventoryError("At most 64 world roots may be confirmed")
        folded = _portable_path(path).casefold()
        first = folded.split("/", 1)[0]
        if first.startswith(".") or first in _RESERVED_TOP or folded == "plugins":
            raise WorldInventoryError(f"World root conflicts with a reserved server path: {path!r}")
        if any(_within(folded, other) or _within(other, folded) for other in aliases):
            raise WorldInventoryError(f"World roots overlap or alias each other: {path!r}")
        paths.append(path)
        aliases.append(folded)
    if primary_world not in paths:
        raise WorldInventoryError("Confirm the primary world along with any additional roots")
    return tuple(paths)


def _stat_local(path: Path) -> os.stat_result:
    try:
        info = path.lstat()
    except OSError as exc:
        raise WorldInventoryError(f"Missing or inaccessible expected world path: {path}") from exc
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & getattr(
        stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0
    ):
        raise WorldInventoryError(f"World path is a link or junction: {path}")
    return info


def _root_device(server_dir: Path) -> int:
    info = _stat_local(server_dir)
    if not stat.S_ISDIR(info.st_mode):
        raise WorldInventoryError(f"Server world container is not a directory: {server_dir}")
    return info.st_dev


def _local_path(server_dir: Path, rel: str, device: int, *, directory: bool) -> Path:
    path = server_dir
    segments = rel.split("/")
    for i, part in enumerate(segments):
        path /= part
        info = _stat_local(path)
        expected = stat.S_ISDIR if directory or i < len(segments) - 1 else stat.S_ISREG
        if not expected(info.st_mode):
            raise WorldInventoryError(f"Unexpected type for world path: {path}")
        if info.st_dev != device or os.path.ismount(path):
            raise WorldInventoryError(f"World path uses an unsupported nested mount: {path}")
    return path


def reject_world_mounts(server_dir: Path, paths: Iterable[str]) -> None:
    """Reject Linux same-device bind mounts, which stat/ismount cannot detect."""
    if sys.platform != "linux":
        return
    world_paths = tuple(server_dir.resolve() / p for p in paths)
    with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as mounts:
        for line in mounts:
            raw_mount = line.split(" ", 5)[4]
            mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), raw_mount))
            if (
                any(
                    root.is_relative_to(mount) or mount.is_relative_to(root) for root in world_paths
                )
                and mount.is_relative_to(server_dir.resolve())
                and mount != server_dir.resolve()
            ):
                raise WorldInventoryError(f"World path uses an unsupported nested mount: {mount}")


def _unescape_java_property(value: str) -> str:
    out: list[str] = []
    i = 0
    n = len(value)
    while i < n:
        ch = value[i]
        if ch == "\\" and i + 1 < n:
            nxt = value[i + 1]
            if nxt == "u" and i + 6 <= n:
                hex_part = value[i + 2 : i + 6]
                if all(c in "0123456789abcdefABCDEF" for c in hex_part):
                    out.append(chr(int(hex_part, 16)))
                    i += 6
                    continue
            out.append({"n": "\n", "r": "\r", "t": "\t", "f": "\f"}.get(nxt, nxt))
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _level_name(server_dir: Path, device: int) -> str:
    props = server_dir / "server.properties"
    if not os.path.lexists(props):
        return "world"
    props = _local_path(server_dir, props.name, device, directory=False)
    level_name = "world"
    for line in props.read_text(encoding="utf-8", errors="replace").splitlines():
        key = re.match(r"\s*level-name\s*[:=]?\s*(.*)\Z", line)
        if key is not None and re.match(r"\s*level-name(?:\s|[:=]|\Z)", line):
            level_name = _unescape_java_property(key[1].strip())
    return level_name


def _uid(path: Path) -> str:
    with path.open("rb") as fh:
        raw = fh.read(17)
    if len(raw) != 16:
        raise WorldInventoryError(f"Invalid world UUID file: {path}")
    return hashlib.sha256(raw).hexdigest()


def _world_markers(server_dir: Path, root: str, device: int) -> WorldRoot:
    path = _local_path(server_dir, root, device, directory=True)
    markers = []
    if os.path.lexists(path / "level.dat"):
        markers.append("level.dat")
    for name in _STRUCTURE:
        if os.path.lexists(path / name):
            markers.append(name)
    # The first existing Anvil region is bounded evidence that precedes a clean boot.
    # Use lexical order instead of enumeration order so repeated scans agree.
    candidates = [path / "region", path / "DIM-1" / "region", path / "DIM1" / "region"]
    dimensions = path / "dimensions"
    if "dimensions" in markers:
        _local_path(server_dir, f"{root}/dimensions", device, directory=True)
        for namespace in dimensions.iterdir():
            if namespace.is_dir() and not namespace.is_symlink():
                candidates.extend(dimension / "region" for dimension in namespace.iterdir())
    for region in sorted(candidates):
        if not os.path.lexists(region):
            continue
        rel = region.relative_to(path).as_posix()
        _local_path(server_dir, f"{root}/{rel}", device, directory=True)
        first = min(
            (p.name for p in region.iterdir() if p.suffix in (".mca", ".mcr")), default=None
        )
        if first is not None:
            markers.append(f"{rel}/{first}")
            break
    uid_path = path / "uid.dat"
    uid = None
    if os.path.lexists(uid_path):
        uid = _uid(_local_path(server_dir, f"{root}/uid.dat", device, directory=False))
    if not markers:
        raise WorldInventoryError(
            f"No Minecraft world metadata or dimension layout found at {root!r}"
        )
    return WorldRoot(root, tuple(markers), uid)


def confirm_world_inventory(
    server_dir: Path, primary_world: str, roots: Iterable[str]
) -> WorldInventory:
    paths = _validate_paths(primary_world, roots)
    device = _root_device(server_dir)
    reject_world_mounts(server_dir, paths)
    inventory = WorldInventory(
        primary_world, tuple(_world_markers(server_dir, path, device) for path in sorted(paths))
    )
    validate_world_inventory(server_dir, inventory)
    return inventory


def validate_world_root(server_dir: Path, root: WorldRoot) -> None:
    device = _root_device(server_dir)
    _local_path(server_dir, root.path, device, directory=True)
    for marker in root.markers:
        _local_path(
            server_dir,
            f"{root.path}/{marker}",
            device,
            directory=PurePosixPath(marker).suffix not in (".dat", ".mca", ".mcr"),
        )
    if root.uid_sha256 is not None:
        uid_path = _local_path(server_dir, f"{root.path}/uid.dat", device, directory=False)
        if _uid(uid_path) != root.uid_sha256:
            raise WorldInventoryError(
                f"World UUID no longer matches the confirmed root {root.path!r}"
            )


def validate_world_inventory(server_dir: Path, inventory: WorldInventory) -> None:
    device = _root_device(server_dir)
    reject_world_mounts(server_dir, inventory.paths)
    level_name = _level_name(server_dir, device)
    if level_name != inventory.primary_world:
        raise WorldInventoryError(
            f"server.properties level-name {level_name!r} differs from confirmed world "
            f"{inventory.primary_world!r}"
        )
    for root in inventory.roots:
        validate_world_root(server_dir, root)
        if root.path == inventory.primary_world and "level.dat" not in root.markers:
            raise WorldInventoryError("The confirmed primary world needs level.dat")


async def save_world_inventory(
    session: AsyncSession, server_id: str, inventory: WorldInventory
) -> None:
    row = await session.get(ServerWorldInventoryModel, str(server_id))
    if row is None:
        row = ServerWorldInventoryModel(server_id=str(server_id))
        session.add(row)
    row.inventory = inventory.to_dict()
    await session.flush()


async def load_world_inventory(session: AsyncSession, server_id: str) -> WorldInventory | None:
    row = await session.get(ServerWorldInventoryModel, str(server_id))
    return WorldInventory.from_dict(row.inventory) if row is not None else None


async def check_server_world_inventory(
    server_id: str, server_dir: Path, primary_world: str
) -> None:
    async with database.session_factory() as session:
        inventory = await load_world_inventory(session, server_id)
    if inventory is not None:
        if primary_world != inventory.primary_world:
            raise WorldInventoryError("Deployment primary world differs from the confirmed world")
        await asyncio.to_thread(validate_world_inventory, server_dir, inventory)
