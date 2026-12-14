from __future__ import annotations

import contextlib
import json
import os
import re
import stat
import time
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.allowlist import validate_canonical_relpath
from app.core.exceptions import MCSError, ModpackFormatError
from app.core.safe_paths import check_windows_path, open_safe_path_fd, resolve_windows_path
from app.modules.server.domain.value_objects import ServerType
from app.modules.server.infrastructure.fs import FileSystem, local_fs
from app.modules.versioning.infrastructure.modpack_parser import (
    read_zip_member_bounded,
    require_safe_zip_compression,
)

PROPERTIES_PATTERN = re.compile(
    r"((?:\\.|[^ \t\f:=\\])+)(?:[ \t\f]*[=:][ \t\f]*|[ \t\f]+)?(.*)"
)
PROPERTIES_ESCAPE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|(.))")
PROPERTY_ESCAPES = {"t": "\t", "n": "\n", "r": "\r", "f": "\f"}
PLUGIN_YML_PATTERN = re.compile(r"^([\w-]+)\s*:\s*(.*?)\s*$")
MINECRAFT_VERSION = re.compile(r"(?:1|[2-9]\d)\.\d+(?:\.\d+)?")
PROXY_SOFTWARE = re.compile(r"(?:^|[-_.])(velocity|bungeecord|waterfall)(?:$|[-_.])", re.I)
WINDOWS_DEVICE = re.compile(r"(?:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])", re.I)
MAX_METADATA_BYTES = 1024 * 1024
LOADER_ARGFILES = {
    "neoforge": "libraries/net/neoforged/neoforge",
    "forge": "libraries/net/minecraftforge/forge",
    "quilt": "libraries/org/quiltmc/quilt-loader",
}


def _decode_property(value: str) -> str:
    def replace(match: re.Match[str]) -> str:
        code, escaped = match.groups()
        if code:
            return chr(int(code, 16))
        if escaped == "u":
            raise ValueError("Invalid Unicode escape in server.properties")
        return PROPERTY_ESCAPES.get(escaped, escaped)

    decoded = PROPERTIES_ESCAPE.sub(replace, value)
    # Java properties encode supplementary characters as UTF-16 surrogate pairs.
    return decoded.encode("utf-16-le", "surrogatepass").decode("utf-16-le")


def _property_lines(text: str) -> Iterator[str]:
    pending = ""
    for raw in re.split(r"\r\n|\r|\n", text):
        line = raw.lstrip(" \t\f")
        if not pending and (not line or line.startswith(("#", "!"))):
            continue
        line = pending + line
        if (len(line) - len(line.rstrip("\\"))) % 2:
            pending = line[:-1]
            continue
        pending = ""
        yield line
    if pending:
        yield pending


def _read_properties(path: str, fs: FileSystem) -> dict[str, str]:
    if not fs.exists(path):
        return {}
    props: dict[str, str] = {}
    if not fs.is_file(path) or fs.size(path) > MAX_METADATA_BYTES:
        raise ValueError("server.properties is not a regular file or exceeds the metadata limit")
    for line in _property_lines(fs.read_text(path)):
        m = PROPERTIES_PATTERN.fullmatch(line)
        if m:
            props[_decode_property(m[1])] = _decode_property(m[2])
    return props


def _read_eula(path: str, fs: FileSystem) -> bool:
    return _read_properties(path, fs).get("eula", "").strip().lower() == "true"


def _detect_server_type(jar_name: str | None, props: dict[str, str]) -> str:
    name = (jar_name or "").lower()
    for loader in ("paper", "purpur", "fabric", "neoforge", "forge", "quilt", "spigot"):
        if loader in name:
            return loader
    if "bukkit" in name:
        return "spigot"
    settings_type = props.get("settings-type", "").lower()
    if settings_type in ServerType.known_types():
        return settings_type
    if props.get("paper-config") and props["paper-config"] != "false":
        return "paper"
    return "vanilla"


def _detect_version(
    props: dict[str, str], server_dir: Path, jar_name: str | None, argfile: str | None
) -> str:
    for key in ("minecraft_version", "mcversion", "version", "release"):
        value = props.get(key, "").strip()
        if MINECRAFT_VERSION.fullmatch(value):
            return value
    if argfile and argfile.startswith(f"{LOADER_ARGFILES['forge']}/"):
        version = Path(argfile).parent.name.split("-", 1)[0]
        if MINECRAFT_VERSION.fullmatch(version):
            return version
    if jar_name:
        try:
            with zipfile.ZipFile(server_dir / jar_name) as jar:
                require_safe_zip_compression(jar)
                info = jar.getinfo("version.json")
                if info.file_size <= MAX_METADATA_BYTES:
                    data = json.loads(
                        read_zip_member_bounded(jar, info, max_bytes=MAX_METADATA_BYTES)
                    )
                    version = data.get("id", "") if isinstance(data, dict) else ""
                    if isinstance(version, str) and MINECRAFT_VERSION.fullmatch(version):
                        return version
        except ModpackFormatError:
            return ""
        except (zipfile.BadZipFile, KeyError, ValueError, RuntimeError, NotImplementedError):
            pass
        # Loader/build numbers are not Minecraft releases. In particular, do
        # not infer a version from NeoForge or Fabric/Quilt loader filenames.
        match = re.fullmatch(
            rf"(?:minecraft_server[.-]|(?:paper|purpur|spigot|craftbukkit|vanilla|forge)-)"
            rf"({MINECRAFT_VERSION.pattern})(?:-[\w.-]+)?\.jar",
            jar_name,
            re.I,
        )
        if match:
            return match[1]
        match = re.search(rf"fabric-server-mc\.({MINECRAFT_VERSION.pattern})-", jar_name, re.I)
        if match:
            return match[1]
    return ""


def _find_server_jar(server_dir: str, fs: FileSystem) -> str | None:
    jars = [
        entry.name for entry in fs.list_dir(server_dir)
        if entry.suffix.lower() == ".jar" and entry.is_file()
        and "installer" not in entry.stem.lower().split("-")
    ]
    for name in jars:
        if any(
            keyword in name.lower()
            for keyword in (
                "server", "paper", "purpur", "fabric", "forge", "quilt", "spigot", "bukkit"
            )
        ):
            return name
    return jars[0] if len(jars) == 1 else None


def _parse_jar_metadata(jar_path: str) -> dict[str, str]:
    metadata: dict[str, str] = {}
    try:
        with zipfile.ZipFile(jar_path, "r") as zf:
            require_safe_zip_compression(zf)
            info = zf.getinfo("plugin.yml")
            if info.file_size <= MAX_METADATA_BYTES:
                content = read_zip_member_bounded(zf, info, max_bytes=MAX_METADATA_BYTES).decode(
                    "utf-8", errors="replace"
                )
                for line in content.splitlines():
                    m = PLUGIN_YML_PATTERN.match(line)
                    if m:
                        metadata[m[1]] = m[2].strip("\"'")
    except (
        zipfile.BadZipFile,
        FileNotFoundError,
        KeyError,
        RuntimeError,
        NotImplementedError,
        ModpackFormatError,
    ):
        pass
    return metadata


def _scan_plugins(server_dir: str, fs: FileSystem) -> list[dict[str, Any]]:
    plugins_dir = str(Path(server_dir) / "plugins")
    if not fs.is_dir(plugins_dir):
        return []
    plugins: list[dict[str, Any]] = []
    for entry in fs.list_dir(plugins_dir):
        if entry.suffix != ".jar" or not entry.is_file():
            continue
        meta = _parse_jar_metadata(str(entry))
        plugins.append(
            {
                "filename": entry.name,
                "size_bytes": fs.size(str(entry)),
                "name": meta.get("name", entry.stem),
                "version": meta.get("version", ""),
                "main": meta.get("main", ""),
                "api_version": meta.get("api-version", ""),
            }
        )
    return plugins


def _scan_mods(server_dir: str, fs: FileSystem) -> list[dict[str, Any]]:
    mods_dir = str(Path(server_dir) / "mods")
    if not fs.is_dir(mods_dir):
        return []
    mods: list[dict[str, Any]] = []
    for entry in fs.list_dir(mods_dir):
        if entry.suffix != ".jar" or not entry.is_file():
            continue
        meta = _parse_jar_metadata(str(entry))
        mods.append(
            {
                "filename": entry.name,
                "size_bytes": fs.size(str(entry)),
                "name": meta.get("name", entry.stem),
                "version": meta.get("version", ""),
            }
        )
    return mods


def _portable_path(name: str) -> str:
    try:
        validate_canonical_relpath(name)
    except ValueError as exc:
        raise ValueError("Path traversal or noncanonical name in server import") from exc
    if any(c in '<>"|?*' or ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in name):
        raise ValueError("Non-portable character in server import path")
    for part in name.split("/"):
        if len(part.encode("utf-8")) > 255 or WINDOWS_DEVICE.fullmatch(part.split(".")[0]):
            raise ValueError("Reserved or oversized path component in server import")
    return name


@dataclass(frozen=True)
class ImportLayout:
    primary_world: str
    jar: str | None
    argfile: str | None
    server_type: str

    def require_launch_target(self, root: Path) -> None:
        if self.argfile:
            return
        if self.server_type in LOADER_ARGFILES:
            raise ValueError("This loader requires a Linux unix_args.txt file")
        if not self.jar or not zipfile.is_zipfile(root / self.jar):
            raise ValueError("No valid server JAR or Linux loader argument file found")


def inspect_import_layout(
    root: Path, props: dict[str, str] | None = None, fs: FileSystem = local_fs
) -> ImportLayout:
    if props is None:
        props = _read_properties(str(root / "server.properties"), fs)
    for marker, software in (("velocity.toml", "velocity"), ("waterfall.yml", "waterfall")):
        if fs.is_file(str(root / marker)):
            _reject_proxy(software)
    for entry in fs.list_dir(str(root)):
        match = PROXY_SOFTWARE.search(entry.name)
        if entry.suffix.lower() == ".jar" and entry.is_file() and match:
            _reject_proxy(match[1].lower())
    if PROXY_SOFTWARE.fullmatch(props.get("settings-type", "")):
        _reject_proxy(props["settings-type"].lower())

    primary_world = _portable_path(props.get("level-name", "world"))
    world_path = root / primary_world
    if "/" in primary_world or world_path.is_symlink() or world_path.is_junction():
        raise ValueError("level-name must name one local server world directory")
    world_exists = fs.exists(str(world_path))
    if (world_exists or "level-name" in props) and not fs.is_file(str(world_path / "level.dat")):
        raise ValueError("The level-name world is missing its level.dat")

    argfiles = [
        (loader, path.relative_to(root).as_posix())
        for loader, library in LOADER_ARGFILES.items()
        for path in (root / library).glob("*/unix_args.txt")
        if path.is_file() and path.stat().st_size > 0
    ]
    if len(argfiles) > 1:
        raise ValueError("Multiple Linux loader argument files; keep only the active loader")
    jar = _find_server_jar(str(root), fs)
    server_type, argfile = argfiles[0] if argfiles else (_detect_server_type(jar, props), None)
    return ImportLayout(primary_world, jar, argfile, server_type)


def _reject_proxy(software: str) -> None:
    raise MCSError(
        f"Importing {software} proxies is not supported",
        code="UNSUPPORTED_PROXY_RUNTIME",
        http_status=422,
        details={"software": software},
    )


def _detect_worlds(server_dir: str, level_name: str, fs: FileSystem) -> list[dict[str, Any]]:
    worlds = []
    for entry in fs.list_dir(server_dir):
        if entry.is_symlink() or entry.is_junction() or not entry.is_dir():
            continue
        is_split = entry.name in {f"{level_name}_nether", f"{level_name}_the_end"}
        if not fs.is_file(str(entry / "level.dat")) and not (
            is_split and any(fs.is_dir(str(entry / dim)) for dim in ("DIM-1", "DIM1"))
        ):
            continue
        worlds.append({
            "name": entry.name,
            "path": entry.name,
            "size_bytes": sum(fs.size(f) for f in fs.walk(str(entry))),
        })
    return worlds


def _detect_icon(server_dir: str, fs: FileSystem) -> str | None:
    icon = str(Path(server_dir) / "server-icon.png")
    return icon if fs.exists(icon) else None


def _read_json_list(path: str, fs: FileSystem, key: str = "name") -> list[str]:
    if not fs.exists(path):
        return []
    try:
        data = json.loads(fs.read_text(path))
        if isinstance(data, list):
            return [
                entry.get(key, "") for entry in data if isinstance(entry, dict) and entry.get(key)
            ]
    except (json.JSONDecodeError, OSError):
        pass
    return []


def _safe_parse_int(value: str, default: int) -> int:
    try:
        return int(value)
    except (ValueError, TypeError):
        return default


def _safe_parse_bool(value: str, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.lower() in ("true", "yes", "1")
    return default


def scan_server_directory(
    path: str, fs: FileSystem | None = None, *, require_launch: bool = False
) -> dict[str, Any]:
    fs = fs or local_fs
    server_dir = str(Path(path).expanduser().resolve())

    if not fs.is_dir(server_dir):
        raise NotADirectoryError(f"Path is not a directory: {path}")
    if not fs.list_dir(server_dir):
        raise ValueError(f"Directory is empty: {path}")

    props_path = str(Path(server_dir) / "server.properties")
    eula_path = str(Path(server_dir) / "eula.txt")
    props = _read_properties(props_path, fs)
    eula = _read_eula(eula_path, fs)
    layout = inspect_import_layout(Path(server_dir), props, fs)
    if require_launch:
        layout.require_launch_target(Path(server_dir))
    jar_name = layout.jar
    run_script = next(
        (name for name in ("run.sh", "run.bat") if fs.is_file(str(Path(server_dir) / name))),
        None,
    )
    version = _detect_version(props, Path(server_dir), jar_name, layout.argfile)

    raw_server_name = (props.get("server-name") or "").strip()
    is_placeholder_name = raw_server_name.lower() in {"unknown server"}
    server_name_declared = bool(raw_server_name) and not is_placeholder_name
    name = (raw_server_name if server_name_declared else "") or Path(server_dir).name
    effective_jar = f"@{layout.argfile}" if layout.argfile else jar_name
    jar_full_path = str(Path(server_dir) / jar_name) if jar_name else None

    return {
        "path": server_dir,
        "name": name,
        "server_name_declared": server_name_declared,
        "server_type": layout.server_type,
        "minecraft_version": version,
        "eula_accepted": eula,
        "server_jar": effective_jar,
        "run_script": run_script,
        "jar_size_bytes": fs.size(jar_full_path)
        if jar_full_path and fs.exists(jar_full_path)
        else 0,
        "properties": {
            "port": _safe_parse_int(props.get("server-port", "25565"), 25565),
            "motd": props.get("motd", "A Minecraft Server"),
            "max_players": _safe_parse_int(props.get("max-players", "20"), 20),
            "gamemode": props.get("gamemode", "survival"),
            "difficulty": props.get("difficulty", "easy"),
            "spawn_protection": _safe_parse_int(props.get("spawn-protection", "16"), 16),
            "pvp": _safe_parse_bool(props.get("pvp", "true"), True),
            "enable_command_block": _safe_parse_bool(
                props.get("enable-command-block", "false"), False
            ),
            "online_mode": _safe_parse_bool(props.get("online-mode", "true"), True),
            "whitelist": _safe_parse_bool(props.get("white-list", "false"), False),
            "view_distance": _safe_parse_int(props.get("view-distance", "10"), 10),
            "simulation_distance": _safe_parse_int(props.get("simulation-distance", "10"), 10),
        },
        "plugins": _scan_plugins(server_dir, fs),
        "mods": _scan_mods(server_dir, fs),
        "worlds": _detect_worlds(server_dir, layout.primary_world, fs),
        "icon": _detect_icon(server_dir, fs),
        "ops": _read_json_list(str(Path(server_dir) / "ops.json"), fs),
        "banned_players": _read_json_list(str(Path(server_dir) / "banned-players.json"), fs),
        "whitelisted_players": _read_json_list(str(Path(server_dir) / "whitelist.json"), fs),
    }


MAX_ZIP_MEMBERS: int = 10_000
MAX_ZIP_UNCOMPRESSED_BYTES: int = 4 * 1024 * 1024 * 1024  # 4 GiB
MAX_ZIP_COMPRESSION_RATIO: float = 100.0  # 100:1 max ratio
STAGING_MAX_AGE_SECONDS: int = 24 * 3600  # 24 hours


def cleanup_old_staging_directories(
    staging_root: str | Path | None = None,
    max_age_seconds: int = STAGING_MAX_AGE_SECONDS,
    *,
    host_state_root: str | Path | None = None,
    active_ids: set[str] | frozenset[str] = frozenset(),
) -> int:
    """Delete staging directories older than max_age_seconds. Safe when dir missing.

    Also TTL-prunes stale ``<host_state>/staging/modpacks/<server>/<id>`` and
    ``<host_state>/staging/upgrades/<server>/<id>`` directories while skipping
    any directory whose ID is listed in ``active_ids``.
    """
    from app.core.config import AppSettings

    settings: AppSettings | None = None
    if staging_root is None:
        settings = AppSettings()
        staging_root = Path(settings.import_staging_dir)

    now = time.time()
    cleaned = 0

    root = Path(staging_root).resolve()
    if root.is_dir():
        try:
            entries = list(root.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            if not entry.is_dir() or entry.name in active_ids:
                continue
            try:
                mtime = entry.stat().st_mtime
                if (now - mtime) >= max_age_seconds:
                    local_fs.delete_dir(str(entry))
                    cleaned += 1
            except OSError:
                continue

    # TTL-prune <host_state>/staging/modpacks/*/* and staging/upgrades/*/*
    hs_root: Path | None = None
    if host_state_root is not None:
        hs_root = Path(host_state_root).resolve()
    else:
        with contextlib.suppress(Exception):
            from app.core.host_state import (
                ensure_host_state_layout,
            )

            if settings is None:
                settings = AppSettings()
            hs_root = ensure_host_state_layout(settings).root.resolve()

    if hs_root is not None:
        for bucket in ("modpacks", "upgrades"):
            bucket_root = hs_root / "staging" / bucket
            if not bucket_root.is_dir():
                continue
            try:
                server_dirs = list(bucket_root.iterdir())
            except OSError:
                continue
            for srv_dir in server_dirs:
                if not srv_dir.is_dir() or srv_dir.is_symlink():
                    continue
                try:
                    staged_entries = list(srv_dir.iterdir())
                except OSError:
                    continue
                for staged in staged_entries:
                    if not staged.is_dir() or staged.is_symlink():
                        continue
                    if staged.name in active_ids:
                        continue
                    try:
                        mtime = staged.stat().st_mtime
                        if (now - mtime) >= max_age_seconds:
                            local_fs.delete_dir(str(staged))
                            cleaned += 1
                    except OSError:
                        continue
    return cleaned


def _is_symlink_or_device(member: zipfile.ZipInfo) -> bool:
    mode = member.external_attr >> 16
    if not mode:
        return False
    return (
        stat.S_ISLNK(mode)
        or stat.S_ISCHR(mode)
        or stat.S_ISBLK(mode)
        or stat.S_ISFIFO(mode)
        or stat.S_ISSOCK(mode)
    )


def _safe_extract_zip(zip_path: str | Path, target_dir: str | Path) -> None:
    """Safely extract zip archive preventing Zip Slip, symlinks/devices, and zip bombs."""
    if os.name == "nt":
        check_windows_path(Path(target_dir))
    resolved_target = Path(target_dir).resolve()
    with zipfile.ZipFile(str(zip_path), "r") as zf:
        members = zf.infolist()
        if len(members) > MAX_ZIP_MEMBERS:
            raise ValueError(
                f"Archive member count {len(members)} exceeds limit of {MAX_ZIP_MEMBERS}"
            )

        try:
            require_safe_zip_compression(zf)
        except ModpackFormatError as exc:
            raise ValueError("Unsupported ZIP compression method") from exc
        total_uncompressed = 0
        total_compressed = 0
        entries: dict[str, tuple[str, bool]] = {}
        explicit: set[str] = set()

        for member in members:
            # ZipInfo.filename strips NULs and can normalize separators on
            # Windows. Validate the original spelling before writing anything.
            filename = _portable_path(member.orig_filename.removesuffix("/"))
            is_dir = member.is_dir()
            parts = filename.split("/")
            path = ""
            for index, part in enumerate(parts):
                path = f"{path}/{part}" if path else part
                entry = (path, is_dir or index < len(parts) - 1)
                previous = entries.setdefault(path.casefold(), entry)
                if previous != entry:
                    raise ValueError("Conflicting archive paths on a case-insensitive filesystem")
            if filename in explicit:
                raise ValueError("Duplicate archive member")
            explicit.add(filename)
            if member.flag_bits & 1:
                raise ValueError("Encrypted ZIP entries are not supported")
            if _is_symlink_or_device(member):
                raise ValueError("Forbidden symlink or device entry in archive")

            destination = (resolved_target / filename).resolve()
            if not destination.is_relative_to(resolved_target):
                raise ValueError("Path traversal detected in archive entry")

            total_uncompressed += member.file_size
            total_compressed += member.compress_size
            if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                raise ValueError(
                    f"Archive uncompressed size exceeds limit of "
                    f"{MAX_ZIP_UNCOMPRESSED_BYTES} bytes"
                )

        if total_compressed > 0:
            ratio = total_uncompressed / total_compressed
            if ratio > MAX_ZIP_COMPRESSION_RATIO:
                raise ValueError(
                    f"Archive compression ratio ({ratio:.1f}:1) exceeds limit of "
                    f"{MAX_ZIP_COMPRESSION_RATIO:.1f}:1"
                )
        elif total_uncompressed > 0:
            raise ValueError("Archive compression ratio exceeds limit")

        resolved_target.mkdir(parents=True, exist_ok=True)
        for member in members:
            name = member.orig_filename.removesuffix("/")
            if member.is_dir():
                if os.name == "nt":
                    resolve_windows_path(str(resolved_target), name, create_directory=True)
                else:
                    (resolved_target / name).mkdir(parents=True, exist_ok=True)
                continue
            with zf.open(member) as source:
                fd = open_safe_path_fd(
                    str(resolved_target), name, flags=os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    allow_create_parents=True,
                )
                with os.fdopen(fd, "wb") as output:
                    remaining = member.file_size
                    while chunk := source.read(min(65536, remaining + 1)):
                        remaining -= len(chunk)
                        if remaining < 0:
                            raise ValueError("ZIP member exceeds declared size")
                        output.write(chunk)
                    if remaining:
                        raise ValueError("Truncated ZIP member")


def get_effective_server_dir(extracted_dir: Path) -> Path:
    """If the zip archive was packed with a single root directory, return that inner directory."""
    entries = [
        e for e in extracted_dir.iterdir()
        if not e.name.startswith(".") and e.name != "__MACOSX"
    ]
    if len(entries) == 1 and entries[0].is_dir():
        if entries[0].is_symlink() or entries[0].is_junction():
            raise ValueError("Server archive root must be a real directory")
        return entries[0]
    return extracted_dir

