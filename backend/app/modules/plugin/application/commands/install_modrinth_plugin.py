from __future__ import annotations

import logging
import os

from pydantic import Field

from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.event_bus import EventBus
from app.core.exceptions import (
    CorruptedDownloadError,
    DownloadError,
    DownloadTimeoutError,
    InvalidJarError,
    InvalidPluginJarError,
    InvalidValueError,
    ProviderError,
)
from app.core.idempotency import IdempotencyKey
from app.core.persistence.unit_of_work import UnitOfWork
from app.modules.plugin.application.services.version_selector import (
    LOADER_COMPATIBILITY,
    VersionSelection,
    compatible_loaders_for_server,
    is_version_loader_compatible,
    select_best_version,
)
from app.modules.plugin.domain.aggregate import Plugin
from app.modules.plugin.domain.repository import PluginRepository
from app.modules.plugin.infrastructure.addon_fs import (
    get_addon_dir_name,
    sanitize_addon_filename,
)
from app.modules.plugin.infrastructure.jar_metadata_parser import (
    check_jar_java_compatibility,
    validate_addon_jar,
)
from app.modules.plugin.infrastructure.providers import build_plugin_catalog_provider
from app.modules.plugin.infrastructure.providers.base import PluginFile, PluginVersionInfo
from app.modules.plugin.infrastructure.repository import SQLPluginRepository
from app.modules.server.domain.repository import ServerRepository
from app.modules.server.infrastructure.fs import FileSystem, local_fs
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import PluginId, PluginVersion, ServerId

logger = logging.getLogger(__name__)

# Server types that do NOT support plugin/mod catalog installation.
_MANUAL_SERVER_TYPES = {"vanilla"}


class InstallModrinthPluginCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    server_id: str
    project_id: str
    version_id: str | None = None
    minecraft_version: str | None = None


class InstallModrinthPluginHandler(CommandHandler[InstallModrinthPluginCommand]):
    def __init__(
        self,
        event_bus: EventBus,
        fs: FileSystem | None = None,
        provider=None,
    ) -> None:
        self._event_bus = event_bus
        self._fs = fs or local_fs
        self._provider = provider

    async def handle(self, command: InstallModrinthPluginCommand) -> CommandResult:
        server_id = ServerId(command.server_id)
        provider = self._provider or build_plugin_catalog_provider()

        async with UnitOfWork(self._event_bus) as uow:
            server_repo: ServerRepository = SQLServerRepository(uow.session)
            server = await server_repo.get(server_id)

            if server.deployment is None or not server.deployment.root_path:
                return CommandResult(
                    success=False,
                    error="Server has no deployment; cannot resolve plugin directory.",
                    error_code="NO_DEPLOYMENT",
                )

            server_type = server.server_type.value
            minecraft_version = command.minecraft_version or str(server.minecraft_version)

            if not _server_supports_plugins(server_type):
                return CommandResult(
                    success=False,
                    error=(
                        f"Server type '{server_type}' does not support plugin installs "
                        "from a catalog. Install plugins manually."
                    ),
                    error_code="PLUGINS_UNSUPPORTED",
                )

            selection = await self._resolve_version(
                provider=provider,
                server_type=server_type,
                minecraft_version=minecraft_version,
                project_id=command.project_id,
                version_id=command.version_id,
            )
            if selection.selected is None:
                return CommandResult(
                    success=False,
                    error=selection.notice or "No compatible plugin version found.",
                    error_code="NO_COMPATIBLE_VERSION",
                )

            addon_dir_name = get_addon_dir_name(server_type)
            plugin_dir = os.path.join(server.deployment.server_directory(), addon_dir_name)
            if not self._fs.exists(plugin_dir):
                self._fs.ensure_dir(plugin_dir)

            project_info = None
            try:
                project_info = await provider.get_project(command.project_id)
            except Exception as e:
                logger.warning("Failed to fetch project info: %s", e)

            if (
                project_info is not None
                and str(getattr(project_info, "server_side", "") or "").strip().lower()
                == "unsupported"
            ):
                mod_title = (
                    (getattr(project_info, "title", None) or "").strip()
                    or selection.selected.name
                    or command.project_id
                )
                return CommandResult(
                    success=False,
                    error=(
                        f"{mod_title} is a client-only mod and cannot be installed "
                        "on a dedicated server"
                    ),
                    error_code="CLIENT_ONLY_MOD",
                )

            allowed_loaders = compatible_loaders_for_server(server_type)
            tried_version_ids: set[str] = set()
            skipped_java_build: tuple[str, int, int] | None = None
            all_candidates = list(selection.available)
            current_selection = selection
            version = current_selection.selected
            assert version is not None
            max_java_fallback_attempts = 1 if command.version_id else 5

            plugin_file: PluginFile | None = None
            safe_filename = ""
            dest = ""
            disabled_dest = ""
            content = b""
            meta = None
            meta_loader: str | None = None
            repo: PluginRepository = SQLPluginRepository(uow.session)
            all_server_plugins = await repo.list_all_by_server(server_id)

            for _attempt in range(max_java_fallback_attempts):
                assert version is not None
                tried_version_ids.add(version.version_id)
                plugin_file = _pick_primary_file(version)

                raw_filename = plugin_file.filename
                if (
                    not raw_filename
                    or ".." in raw_filename
                    or "/" in raw_filename
                    or "\\" in raw_filename
                ):
                    return CommandResult(
                        success=False,
                        error=(
                            f"Invalid plugin filename '{raw_filename}': "
                            "path traversal or separator detected"
                        ),
                        error_code="INVALID_FILENAME",
                    )

                try:
                    target_path = sanitize_addon_filename(raw_filename, plugin_dir)
                except InvalidValueError as e:
                    return CommandResult(
                        success=False,
                        error=f"Invalid plugin filename '{raw_filename}': {e.message}",
                        error_code="INVALID_FILENAME",
                    )

                safe_filename = target_path.name
                dest = str(target_path)

                resolved_plugin_dir = os.path.abspath(plugin_dir)
                resolved_dest = os.path.abspath(dest)
                if os.path.commonpath([resolved_plugin_dir, resolved_dest]) != resolved_plugin_dir:
                    return CommandResult(
                        success=False,
                        error=f"Invalid destination path '{safe_filename}'",
                        error_code="INVALID_FILENAME",
                    )

                disabled_dest = f"{dest}.disabled"
                existing_rows = [p for p in all_server_plugins if p.filename == safe_filename]
                pending_rows = [p for p in existing_rows if p.pending_deletion]
                if pending_rows and len(pending_rows) == len(existing_rows):
                    # Re-installing a plugin that was queued for deletion on a stopped server:
                    # remove the stale file and pending DB rows cleanly.
                    for stale_path in (dest, disabled_dest):
                        if self._fs.exists(stale_path):
                            self._fs.delete(stale_path)
                    for p in pending_rows:
                        await repo.delete(p.plugin_id)

                if self._fs.exists(dest) or self._fs.exists(disabled_dest):
                    return CommandResult(
                        success=False,
                        error=(
                            f"A file named '{safe_filename}' already exists "
                            f"in the {addon_dir_name} folder."
                        ),
                        error_code="FILE_CONFLICT",
                    )

                try:
                    if not plugin_file.sha1 and not plugin_file.sha512:
                        raise CorruptedDownloadError(
                            plugin_file.url,
                            "catalog supplied neither sha1 nor sha512 checksum for verification",
                        )
                    content = await provider.download(
                        plugin_file.url,
                        expected_sha1=plugin_file.sha1 or None,
                        expected_sha512=plugin_file.sha512 or None,
                    )
                except (DownloadError, DownloadTimeoutError, CorruptedDownloadError) as e:
                    return CommandResult(
                        success=False,
                        error=f"Failed to download plugin: {e}",
                        error_code="DOWNLOAD_FAILED",
                    )

                try:
                    meta = validate_addon_jar(
                        plugin_file.filename,
                        content,
                        server_type=server_type,
                    )
                except (InvalidJarError, InvalidPluginJarError) as e:
                    return CommandResult(
                        success=False,
                        error=(
                            f"Downloaded addon '{plugin_file.filename}' is incompatible with "
                            f"'{server_type}': {e.message}"
                        ),
                        error_code="NO_COMPATIBLE_VERSION",
                    )

                meta_loader = meta.loader.strip().lower() if meta and meta.loader else None
                if (
                    meta_loader
                    and server_type.strip().lower() in LOADER_COMPATIBILITY
                    and allowed_loaders
                    and meta_loader not in allowed_loaders
                ):
                    return CommandResult(
                        success=False,
                        error=(
                            f"Downloaded addon '{plugin_file.filename}' targets loader "
                            f"'{meta_loader}', which is incompatible with '{server_type}'."
                        ),
                        error_code="NO_COMPATIBLE_VERSION",
                    )

                if meta.is_client_only:
                    mod_title = (
                        (getattr(project_info, "title", None) or "").strip()
                        or meta.name
                        or meta.mod_id
                        or safe_filename
                    )
                    return CommandResult(
                        success=False,
                        error=(
                            f"{mod_title} is a client-only mod and cannot be installed "
                            "on a dedicated server"
                        ),
                        error_code="CLIENT_ONLY_MOD",
                    )

                java_ok, target_java, _java_reason = check_jar_java_compatibility(
                    meta.required_java_version,
                    minecraft_version=minecraft_version,
                )
                if java_ok:
                    break

                assert meta.required_java_version is not None and target_java is not None
                if skipped_java_build is None:
                    skipped_java_build = (
                        version.version_number,
                        meta.required_java_version,
                        target_java,
                    )

                if command.version_id:
                    return CommandResult(
                        success=False,
                        error=(
                            f"Version '{version.version_number}' ({safe_filename}) requires "
                            f"Java {meta.required_java_version}, but this server runs "
                            f"Java {target_java} (Minecraft {minecraft_version})."
                        ),
                        error_code="NO_COMPATIBLE_VERSION",
                    )

                remaining = [v for v in all_candidates if v.version_id not in tried_version_ids]
                next_sel = (
                    select_best_version(server_type, minecraft_version, remaining)
                    if remaining
                    else None
                )
                if next_sel is None or next_sel.selected is None:
                    first_ver, first_req_java, first_srv_java = skipped_java_build
                    return CommandResult(
                        success=False,
                        error=(
                            f"No compatible build found for Java {first_srv_java} "
                            f"(Minecraft {minecraft_version}): build '{first_ver}' requires "
                            f"Java {first_req_java}, but this server runs Java {first_srv_java}."
                        ),
                        error_code="NO_COMPATIBLE_VERSION",
                    )
                current_selection = next_sel
                version = next_sel.selected
            else:
                assert skipped_java_build is not None
                first_ver, first_req_java, first_srv_java = skipped_java_build
                return CommandResult(
                    success=False,
                    error=(
                        f"No compatible build found for Java {first_srv_java} "
                        f"(Minecraft {minecraft_version}): build '{first_ver}' requires "
                        f"Java {first_req_java}, but this server runs Java {first_srv_java}."
                    ),
                    error_code="NO_COMPATIBLE_VERSION",
                )

            assert plugin_file is not None and version is not None
            effective_notice = current_selection.notice
            effective_notice_kind = current_selection.notice_kind
            if skipped_java_build is not None:
                skipped_ver, skipped_req_java, target_srv_java = skipped_java_build
                effective_notice = (
                    f"Skipped {skipped_ver} (requires Java {skipped_req_java}, server runs "
                    f"Java {target_srv_java}) — installed compatible version "
                    f"{version.version_number}."
                )
                effective_notice_kind = "java_fallback"

            try:
                self._fs.ensure_dir(plugin_dir)
                self._fs.write_binary_atomic(dest, content)
            except OSError as e:
                return CommandResult(
                    success=False,
                    error=f"Failed to write plugin file: {e}",
                    error_code="WRITE_FAILED",
                )

            try:
                parsed_version = PluginVersion.parse(version.version_number)
                version_raw = None
            except ValueError:
                parsed_version = PluginVersion(0, 0, 0)
                version_raw = version.version_number

            icon_url = getattr(project_info, "icon_url", None) or None

            raw_title = getattr(project_info, "title", None) if project_info else None
            raw_author = getattr(project_info, "author", None) if project_info else None
            raw_desc = getattr(project_info, "description", None) if project_info else None

            plugin_name = (
                (raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else "")
                or version.name
                or command.project_id
            )
            plugin_author = (
                raw_author.strip() if isinstance(raw_author, str) and raw_author.strip() else ""
            )
            plugin_description = (
                raw_desc.strip() if isinstance(raw_desc, str) and raw_desc.strip() else ""
            )

            project_type = "mod" if addon_dir_name == "mods" else "plugin"
            normalized_ver_loaders = {
                str(ldr).strip().lower()
                for ldr in (version.loaders or ())
                if str(ldr).strip()
            }
            matched_ver_loader = next(
                (ldr for ldr in allowed_loaders if ldr in normalized_ver_loaders),
                None,
            )
            loader = (
                matched_ver_loader
                or (
                    meta.loader
                    if meta and meta_loader and (not allowed_loaders or meta_loader in allowed_loaders)
                    else None
                )
                or (meta.loader if meta else None)
                or (version.loaders[0] if version.loaders else None)
            )
            mod_id = meta.mod_id if meta else None
            warning = meta.warning if meta else None

            plugin_id = PluginId()
            plugin = Plugin.install(
                plugin_id=plugin_id,
                server_id=server_id,
                name=plugin_name,
                version=parsed_version,
                description=plugin_description,
                author=plugin_author,
                website="",
                source=provider.name,
                filename=safe_filename,
                external_project_id=command.project_id,
                external_version_id=version.version_id,
                external_url=plugin_file.url,
                checksum=plugin_file.sha1 or plugin_file.sha512 or None,
                version_raw=version_raw,
                icon_url=icon_url,
                project_type=project_type,
                loader=loader,
                mod_id=mod_id,
                is_disabled_on_disk=False,
            )
            await repo.save(plugin)
            for event in plugin.collect_events():
                uow.add_event(event)
            await uow.commit()

        data: dict = {
            "plugin_id": str(plugin_id),
            "version": version.version_number,
            "filename": safe_filename,
            "source": provider.name,
            "notice": effective_notice,
            "notice_kind": effective_notice_kind,
            "loader": loader,
            "mod_id": mod_id,
            "warning": warning,
        }
        return CommandResult(success=True, data=data)

    async def _resolve_version(
        self,
        provider,
        server_type: str,
        minecraft_version: str,
        project_id: str,
        version_id: str | None,
    ) -> VersionSelection:
        if version_id:
            try:
                version = await provider.get_version(version_id)
            except (DownloadError, DownloadTimeoutError) as e:
                raise ProviderError(provider.name, "fetch-version", str(e)) from e
            if version.project_id != project_id:
                return VersionSelection(
                    selected=None,
                    available=(),
                    notice="Requested version does not belong to this project.",
                    notice_kind="incompatible",
                )
            if not is_version_loader_compatible(server_type, version.loaders):
                return VersionSelection(
                    selected=None,
                    available=(version,),
                    notice=(
                        f"Version '{version.version_number}' targets "
                        f"{', '.join(version.loaders)} and is not compatible with "
                        f"server loader '{server_type}'."
                    ),
                    notice_kind="incompatible",
                )
            from app.modules.plugin.application.services.version_selector import (
                _game_version_matches,
                is_mc26_incompatible_for_server,
            )

            if is_mc26_incompatible_for_server(minecraft_version, version.game_versions):
                return VersionSelection(
                    selected=None,
                    available=(version,),
                    notice=(
                        f"Version '{version.version_number}' requires Minecraft 26.x (Java 25) "
                        f"and cannot run on Minecraft {minecraft_version}."
                    ),
                    notice_kind="incompatible",
                )
            notice = ""
            notice_kind = ""
            if version.game_versions and not any(
                _game_version_matches(minecraft_version, gv) for gv in version.game_versions
            ):
                notice = (
                    f"Selected version '{version.version_number}' does not explicitly list "
                    f"Minecraft {minecraft_version} compatibility."
                )
                notice_kind = "version_mismatch"
            return VersionSelection(
                selected=version,
                available=(version,),
                notice=notice,
                notice_kind=notice_kind,
            )

        try:
            page = await provider.get_project_versions(project_id)
        except (DownloadError, DownloadTimeoutError) as e:
            raise ProviderError(provider.name, "fetch-versions", str(e)) from e

        return select_best_version(server_type, minecraft_version, page.items)


def _pick_primary_file(version: PluginVersionInfo) -> PluginFile:
    for f in version.files:
        if f.primary:
            return f
    if version.files:
        return version.files[0]
    raise InvalidValueError(
        field="version.files",
        value=version.version_id,
        reason="version has no downloadable file",
    )


def _server_supports_plugins(server_type: str) -> bool:
    return server_type not in _MANUAL_SERVER_TYPES
