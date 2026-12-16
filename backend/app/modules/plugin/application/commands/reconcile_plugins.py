from __future__ import annotations

import asyncio
import errno
import logging
import os
import stat
from dataclasses import dataclass
from typing import Any

from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.event_bus import EventBus
from app.core.exceptions import ServerNotFoundError
from app.core.idempotency import IdempotencyKey
from app.core.persistence.db import database
from app.core.persistence.unit_of_work import UnitOfWork
from app.modules.plugin.application.services.modrinth_enrichment import (
    AddonEnrichmentInput,
    batch_enrich_modrinth_metadata,
    compute_file_hashes_sha512_sha1,
    lookup_cached_modrinth_metadata,
)
from app.modules.plugin.domain.aggregate import Plugin, PluginStatus
from app.modules.plugin.infrastructure.addon_fs import get_addon_dir_name
from app.modules.plugin.infrastructure.jar_metadata_parser import (
    ModMetadata,
    parse_jar_metadata,
)
from app.modules.plugin.infrastructure.repository import SQLPluginRepository
from app.modules.server.infrastructure.fs import FileSystem, local_fs
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import PluginId, PluginVersion, ServerId

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _DiskAddon:
    dir_name: str
    full_path: str
    is_disabled: bool
    identity: tuple[int, int, int, int, int]


async def _scan_target(session: AsyncSession, server_id: ServerId) -> tuple[str, str] | None:
    server = await SQLServerRepository(session).get(server_id)
    if server.deployment is None or not server.deployment.root_path:
        return None
    return server.deployment.server_directory(), server.server_type.value


def _parse_version(raw: str) -> tuple[PluginVersion, str | None]:
    try:
        return PluginVersion.parse(raw), None
    except ValueError:
        return PluginVersion(0, 0, 0), raw


class ReconcilePluginsCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    server_id: str
    defer_remote_enrichment: bool = False


class ReconcilePluginsHandler(CommandHandler[ReconcilePluginsCommand]):
    """Make the plugins DB table reflect the actual filesystem state.

    The filesystem (``<server_dir>/plugins/*.jar`` and ``<server_dir>/mods/*.jar``,
    along with their ``.jar.disabled`` variants) is the source of truth for which
    plugins/mods exist. The DB is a metadata cache layered on top of it.
    """

    def __init__(
        self,
        event_bus: EventBus | None,
        fs: FileSystem | None = None,
        modrinth_client: Any | None = None,
    ) -> None:
        self._event_bus = event_bus
        self._fs = fs or local_fs
        self._modrinth_client = modrinth_client

    async def handle(self, command: ReconcilePluginsCommand) -> CommandResult:
        server_id = ServerId(command.server_id)
        added: list[str] = []
        removed: list[str] = []

        async with database.session_factory() as session:
            target = await _scan_target(session, server_id)
            existing, expected = (
                await SQLPluginRepository(session).reconciliation_snapshot(server_id)
                if target is not None
                else ([], {})
            )

        if target is None:
            logger.info(
                "Plugin reconciliation skipped — no deployment root for server_id=%s", server_id
            )
            return CommandResult(
                success=True,
                data={"server_id": str(server_id), "added": added, "removed": removed},
            )

        # A concurrent upload, toggle, uninstall, or reconciliation wins for
        # any filename it touched.
        tracked: dict[str, Plugin] = {}
        deletes: list[tuple[str, PluginId]] = []
        for plugin in existing:
            name = plugin.filename
            if not name:
                continue
            previous = tracked.get(name)
            if previous is None:
                tracked[name] = plugin
            elif previous.source == "detected" and plugin.source != "detected":
                deletes.append((name, previous.plugin_id))
                tracked[name] = plugin
            else:
                deletes.append((name, plugin.plugin_id))

        disk_addons, saves, enrichment_inputs = await asyncio.to_thread(
            self._prepare_updates, server_id, target, tracked
        )
        enrichment_pending = False
        if enrichment_inputs:
            if command.defer_remote_enrichment and self._modrinth_client is None:
                enriched, uncached_inputs = lookup_cached_modrinth_metadata(enrichment_inputs)
                enrichment_pending = bool(uncached_inputs)
            else:
                enriched = await batch_enrich_modrinth_metadata(
                    enrichment_inputs,
                    modrinth_client=self._modrinth_client,
                    use_cache=(self._modrinth_client is None),
                )
            for name, meta in enriched.items():
                plugin = saves.get(name) or tracked[name]
                if plugin.apply_catalog_metadata(
                    source="modrinth",
                    external_project_id=meta.project_id,
                    external_version_id=meta.version_id,
                    icon_url=meta.icon_url,
                    name=meta.title,
                    description=meta.description,
                    raw_filename_stem=name.rsplit(".", 1)[0],
                ):
                    saves[name] = plugin

        for name, plugin in tracked.items():
            if name not in disk_addons and not plugin.pending_deletion:
                deletes.append((name, plugin.plugin_id))

        names = set(saves)
        names.update(name for name, _ in deletes)
        if names:
            # Files may have changed during parsing/hashing or network enrichment.
            # Do a cheap identity check without taking a database lock or rehashing.
            current_disk = await asyncio.to_thread(self._scan_disk, *target)
            stable_names = {
                name for name in names if disk_addons.get(name) == current_disk.get(name)
            }
            if stable_names:
                async with UnitOfWork(self._event_bus) as uow:
                    conn = await uow.session.connection()
                    if conn.dialect.name == "sqlite":
                        # Fence the revision check and writes against other SQLite writers.
                        await conn.exec_driver_sql("BEGIN IMMEDIATE")
                    try:
                        current_target = await _scan_target(uow.session, server_id)
                    except ServerNotFoundError:
                        current_target = None
                    if current_target == target:
                        repo = SQLPluginRepository(uow.session)
                        current = await repo.reconciliation_revisions(server_id)
                        applicable = {
                            name for name in stable_names if expected.get(name) == current.get(name)
                        }
                        for name, plugin in saves.items():
                            if name not in applicable:
                                continue
                            await repo.save(plugin)
                            if name not in expected:
                                added.append(name)
                                for event in plugin.collect_events():
                                    uow.add_event(event)
                        for name, plugin_id in deletes:
                            if name in applicable:
                                await repo.delete(plugin_id)
                                removed.append(name)

        if added or removed:
            logger.info(
                "Plugin reconciliation changed filesystem state — server_id=%s added=%s removed=%s",
                str(server_id),
                added,
                removed,
            )

        result_data: dict[str, Any] = {
            "server_id": str(server_id),
            "added": added,
            "removed": removed,
        }
        if command.defer_remote_enrichment and enrichment_pending:
            result_data["enrichment_pending"] = True
        return CommandResult(success=True, data=result_data)

    def _scan_disk(self, server_dir: str, server_type: str) -> dict[str, _DiskAddon]:
        primary_dir = get_addon_dir_name(server_type)
        disk_addons: dict[str, _DiskAddon] = {}
        for dir_name in dict.fromkeys((primary_dir, "plugins", "mods")):
            try:
                entries = self._fs.list_dir(os.path.join(server_dir, dir_name))
            except (FileNotFoundError, NotADirectoryError):
                continue
            for path in entries:
                name = path.name
                lower_name = name.lower()
                if lower_name.endswith(".jar.disabled"):
                    base_name, disabled = name[:-9], True
                elif lower_name.endswith(".jar"):
                    base_name, disabled = name, False
                else:
                    continue

                # Prefer the primary addon directory, then active jars.
                previous = disk_addons.get(base_name)
                if previous is not None and (
                    (previous.dir_name == primary_dir and dir_name != primary_dir)
                    or (not previous.is_disabled and disabled)
                ):
                    continue
                try:
                    info = path.stat()
                except OSError as exc:
                    # Match Path.is_file() for missing paths and broken symlink chains.
                    if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EBADF):
                        continue
                    raise
                if stat.S_ISREG(info.st_mode):
                    disk_addons[base_name] = _DiskAddon(
                        dir_name,
                        str(path),
                        disabled,
                        (
                            info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
                            info.st_ctime_ns,
                        ),
                    )
        return disk_addons

    def _prepare_updates(
        self, server_id: ServerId, target: tuple[str, str], tracked: dict[str, Plugin]
    ) -> tuple[dict[str, _DiskAddon], dict[str, Plugin], list[AddonEnrichmentInput]]:
        disk_addons = self._scan_disk(*target)
        _, server_type = target
        saves: dict[str, Plugin] = {}
        enrichment_inputs: list[AddonEnrichmentInput] = []
        for name in sorted(disk_addons):
            addon = disk_addons[name]
            plugin = tracked.get(name)
            meta = None
            if plugin is None or plugin.display_version == "unknown" or not plugin.loader:
                try:
                    meta = parse_jar_metadata(
                        addon.full_path,
                        preferred_server_type=server_type,
                        include_java_version=False,
                    )
                except Exception as exc:
                    logger.debug("Failed parsing metadata for %s: %s", addon.full_path, exc)

            if plugin is None:
                stem = name.rsplit(".", 1)[0]
                meta = meta or ModMetadata(name=stem)
                version, raw_version = _parse_version(meta.version or "unknown")
                plugin = Plugin.install(
                    plugin_id=PluginId(),
                    server_id=server_id,
                    name=meta.name or meta.mod_id or stem,
                    version=version,
                    description=meta.description or "",
                    author=", ".join(meta.authors) if meta.authors else "",
                    website=meta.website or "",
                    dependencies=meta.dependencies,
                    source="detected",
                    filename=name,
                    version_raw=raw_version,
                    project_type="mod" if addon.dir_name == "mods" else "plugin",
                    loader=meta.loader,
                    mod_id=meta.mod_id,
                    is_disabled_on_disk=addon.is_disabled,
                )
                if addon.is_disabled:
                    plugin._status = PluginStatus.DISABLED
                saves[name] = plugin
            else:
                if addon.is_disabled != plugin.is_disabled_on_disk:
                    plugin.set_disabled_on_disk(addon.is_disabled)
                    if addon.is_disabled:
                        plugin.disable()
                    else:
                        plugin.enable()
                    saves[name] = plugin
                if meta is not None:
                    if (
                        meta.version
                        and meta.version != "unknown"
                        and plugin.display_version == "unknown"
                    ):
                        version, raw_version = _parse_version(meta.version)
                        plugin.update_version(version, version_raw=raw_version)
                        saves[name] = plugin
                    if meta.loader and not plugin.loader:
                        plugin._loader = meta.loader
                        saves[name] = plugin
                    if meta.mod_id and not plugin.mod_id:
                        plugin._mod_id = meta.mod_id
                        saves[name] = plugin

            if plugin.icon_url or plugin.pending_deletion:
                continue
            if plugin.external_project_id:
                enrichment_inputs.append(
                    AddonEnrichmentInput(key=name, project_id=plugin.external_project_id)
                )
            else:
                hashes = compute_file_hashes_sha512_sha1(addon.full_path, fs=self._fs)
                if hashes is not None:
                    enrichment_inputs.append(
                        AddonEnrichmentInput(key=name, sha512=hashes[0], sha1=hashes[1])
                    )
        return disk_addons, saves, enrichment_inputs


async def reconcile_server_plugins(
    server_id: str, *, event_bus: EventBus | None = None, modrinth_client: Any | None = None
) -> None:
    """Best-effort plugin reconciliation after committing live server changes."""
    if event_bus is None:
        from app.api.deps import get_optional_event_bus

        event_bus = get_optional_event_bus()
    try:
        await ReconcilePluginsHandler(event_bus, modrinth_client=modrinth_client).handle(
            ReconcilePluginsCommand(server_id=server_id)
        )
    except Exception:
        logger.debug("Plugin reconciliation failed for server_id=%s", server_id, exc_info=True)
