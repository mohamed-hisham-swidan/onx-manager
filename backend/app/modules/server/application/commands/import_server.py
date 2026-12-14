import logging
import shutil
import tempfile
import zipfile
from pathlib import Path

from pydantic import Field

from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.config import AppSettings
from app.core.event_bus import EventBus
from app.core.exceptions import MCSError
from app.core.idempotency import IdempotencyKey
from app.core.identity import IDENTITY
from app.core.persistence.unit_of_work import UnitOfWork
from app.modules.server.application.services.identity_writer import write_server_identity
from app.modules.server.application.services.import_service import (
    _detect_worlds,
    _safe_extract_zip,
    get_effective_server_dir,
    inspect_import_layout,
)
from app.modules.server.application.services.jar_service import resolve_server_dir
from app.modules.server.domain.aggregate import Server
from app.modules.server.domain.repository import ServerRepository
from app.modules.server.domain.value_objects import (
    JavaArguments,
    LocationType,
    MemoryAllocation,
    PortNumber,
    RuntimeInfo,
    ServerDeployment,
    ServerMode,
    ServerProperties,
    ServerType,
)
from app.modules.server.infrastructure.fs import local_fs
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.server.infrastructure.world_inventory import (
    confirm_world_inventory,
    save_world_inventory,
)
from app.modules.shared.value_objects import MinecraftVersion, ServerId

logger = logging.getLogger(f"{IDENTITY.logger_prefix_new}.commands.import_server")

SERVERS_DATA_DIR: str = ""  # kept for backward compat with migrate_import_arch.py imports

_BLOCKED_LOCAL_PROVIDERS = frozenset({"local", "local_linux", "local_windows"})


class ImportServerCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    creator_id: str | None = None
    source_path: str
    name: str
    server_type: str = "vanilla"
    minecraft_version: str
    port: int = 25565
    max_players: int = 20
    motd: str = "A Minecraft Server"
    gamemode: str = "survival"
    difficulty: str = "easy"
    spawn_protection: int = 16
    pvp: bool = True
    enable_command_block: bool = False
    online_mode: bool = True
    whitelist: bool = False
    view_distance: int = 10
    simulation_distance: int = 10
    min_memory_mb: int = 1024
    max_memory_mb: int = 2048
    group_id: str = "default"
    mode: str = "simple"
    provider: str | None = None
    confirmed_world_roots: list[str] | None = None


class ImportServerHandler(CommandHandler[ImportServerCommand]):
    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    async def handle(self, command: ImportServerCommand) -> CommandResult:
        if command.mode == "advanced":
            return CommandResult(
                success=False,
                error="Advanced mode imports are not supported in this release",
                error_code="CONFLICT",
                details={"mode": "advanced"},
            )

        raw_provider = (command.provider or "").strip().lower()
        if raw_provider in _BLOCKED_LOCAL_PROVIDERS or (
            raw_provider and raw_provider != "docker"
        ):
            return CommandResult(
                success=False,
                error=(
                    "Local runtime providers are deprecated and blocked; "
                    "Docker is the only supported runtime"
                ),
                error_code="INVALID_PROVIDER",
            )

        source = Path(command.source_path).expanduser().resolve()
        is_zip = source.is_file() and source.name.lower().endswith(".zip")
        if not source.is_dir() and not is_zip:
            return CommandResult(
                success=False,
                error=f"Directory or zip archive not found: {command.source_path}",
            )

        def _cleanup_staging() -> None:
            try:
                staging_root = Path(AppSettings().import_staging_dir).resolve()
                if source.is_relative_to(staging_root):
                    rel_parts = source.relative_to(staging_root).parts
                    if rel_parts:
                        import_dir = staging_root / rel_parts[0]
                        local_fs.delete_dir(str(import_dir))
            except Exception as cleanup_err:
                logger.warning(
                    "Failed to clean up staging directory for %s: %s",
                    source,
                    cleanup_err,
                )

        try:
            with tempfile.TemporaryDirectory() as td:
                import_source = source
                if is_zip:
                    import_source = Path(td) / "extracted"
                    import_source.mkdir()
                    _safe_extract_zip(source, import_source)
                    import_source = get_effective_server_dir(import_source)
                layout = inspect_import_layout(import_source)
                layout.require_launch_target(import_source)
                if layout.server_type != command.server_type:
                    raise ValueError("Selected server software does not match the inspected source")

                server_id = ServerId()
                target = Path(resolve_server_dir(str(server_id), name=command.name)).absolute()
                provider_type = "docker"
                server = Server.create(
                    server_id=server_id,
                    name=command.name,
                    server_type=ServerType(layout.server_type),
                    minecraft_version=MinecraftVersion.parse(command.minecraft_version),
                    memory=MemoryAllocation(
                        min_mb=command.min_memory_mb,
                        max_mb=command.max_memory_mb,
                    ),
                    java_args=JavaArguments([]),
                    properties=ServerProperties(
                        port=PortNumber(command.port),
                        motd=command.motd,
                        max_players=command.max_players,
                        gamemode=command.gamemode,
                        difficulty=command.difficulty,
                        spawn_protection=command.spawn_protection,
                        pvp=command.pvp,
                        enable_command_block=command.enable_command_block,
                        online_mode=command.online_mode,
                        whitelist=command.whitelist,
                        view_distance=command.view_distance,
                        simulation_distance=command.simulation_distance,
                    ),
                    group_id=command.group_id,
                    deployment=ServerDeployment(
                        location_type=LocationType.DOCKER,
                        location_uri=target.as_uri(),
                        root_path=str(target),
                        startup_jar=layout.jar or "",
                        startup_command=f"@{layout.argfile}" if layout.argfile else "",
                        primary_world=layout.primary_world,
                    ),
                    runtime=RuntimeInfo(provider=provider_type, port=command.port),
                    owner_id=command.creator_id,
                    mode=ServerMode.SIMPLE,
                )

                async with UnitOfWork(self._event_bus) as uow:
                    target.mkdir(parents=True, exist_ok=False)
                    uow.defer_cleanup(lambda: local_fs.delete_dir(str(target)))
                    local_fs.copy_dir(str(import_source), str(target))
                    excluded = {
                        ".git", ".onx-tree-identity.json",
                        IDENTITY.identity_dir_new, IDENTITY.identity_dir_legacy,
                    }
                    for entry in target.iterdir():
                        if entry.name.casefold() in excluded:
                            if entry.is_dir():
                                shutil.rmtree(entry)
                            else:
                                entry.unlink()
                    write_server_identity(target, str(server_id), provider_type, fs=local_fs)
                    repo: ServerRepository = SQLServerRepository(uow.session)
                    await repo.save(server)
                    detected_roots = [
                        w["path"] for w in _detect_worlds(str(target), layout.primary_world, local_fs)
                    ]
                    roots_to_confirm = (
                        command.confirmed_world_roots
                        if command.confirmed_world_roots is not None
                        else detected_roots
                    )
                    if roots_to_confirm:
                        inventory = confirm_world_inventory(
                            target, layout.primary_world, roots_to_confirm
                        )
                        await save_world_inventory(uow.session, str(server_id), inventory)
                    for event in server.collect_events():
                        uow.add_event(event)
                    await uow.commit()
        except (ValueError, zipfile.BadZipFile) as exc:
            return CommandResult(success=False, error=str(exc), error_code="INVALID_SERVER_IMPORT")
        except MCSError as exc:
            return CommandResult(
                success=False, error=exc.message, error_code=exc.code, details=exc.details
            )
        except OSError as exc:
            logger.warning("Failed to stage imported server: %s", type(exc).__name__)
            return CommandResult(
                success=False,
                error="Could not copy imported files. Check disk space and filesystem permissions.",
                error_code="IMPORT_FILESYSTEM_ERROR",
            )

        _cleanup_staging()
        return CommandResult(success=True, data={"server_id": str(server_id)})
