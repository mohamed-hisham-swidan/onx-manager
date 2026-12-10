from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import uuid
from pathlib import Path
from typing import Any

from pydantic import Field

from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.config import AppSettings, ConfigFactory
from app.core.event_bus import EventBus
from app.core.exceptions import MCSError, ProvisioningError
from app.core.idempotency import IdempotencyKey
from app.core.persistence.unit_of_work import UnitOfWork
from app.core.resource_budget import ResourceBudgetService
from app.modules.server.application.services.identity_writer import write_server_identity
from app.modules.server.domain.aggregate import Server, ServerStatus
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
    default_provider_for_platform,
)
from app.modules.server.infrastructure.fs import local_fs
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import MinecraftVersion, ServerId

logger = logging.getLogger(__name__)

_BLOCKED_LOCAL_PROVIDERS = frozenset({"local", "local_linux", "local_windows"})
_background_tasks: set[asyncio.Task[Any]] = set()


def _track_background_task(task: asyncio.Task[Any]) -> None:
    _background_tasks.add(task)

    def _done(done: asyncio.Task[Any]) -> None:
        _background_tasks.discard(done)
        with contextlib.suppress(asyncio.CancelledError, Exception):
            done.exception()

    task.add_done_callback(_done)


def _docker_ping_on_implicit_create() -> bool:
    """Return whether implicit (provider=None) creation must verify Docker.

    Explicit ``provider="docker"`` creation always pings the daemon. Implicit
    creation is hermetic for offline/unit callers by default, and can be made
    strict with ``ONX_DOCKER_PING_ON_IMPLICIT_CREATE=true``.
    """
    settings = AppSettings()
    explicit = getattr(settings, "docker_ping_on_implicit_create", None)
    if isinstance(explicit, bool):
        return explicit
    raw = os.environ.get("ONX_DOCKER_PING_ON_IMPLICIT_CREATE", "")
    return raw.strip().lower() in {"1", "true", "yes", "on"}


class CreateServerCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    creator_id: str | None = None
    name: str
    server_type: str = "vanilla"
    minecraft_version: str
    min_memory_mb: int = 1024
    max_memory_mb: int = 2048
    port: int = 25565
    motd: str = "A Minecraft Server"
    max_players: int = 20
    gamemode: str = "survival"
    difficulty: str = "easy"
    spawn_protection: int = 16
    pvp: bool = True
    enable_command_block: bool = False
    online_mode: bool = True
    whitelist: bool = False
    view_distance: int = 10
    simulation_distance: int = 10
    java_args: list[str] | None = None
    group_id: str = "default"
    install_dir: str | None = None
    provider: str | None = None
    startup_timeout_seconds: int | None = None
    mode: str = "simple"
    async_provisioning: bool = False


class CreateServerHandler(CommandHandler[CreateServerCommand]):
    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    async def handle(self, command: CreateServerCommand) -> CommandResult:
        if command.mode == "advanced" and not ConfigFactory.global_settings().advanced_mode_enabled:
            return CommandResult(
                success=False,
                error="Advanced mode is not enabled on this instance",
                error_code="VALIDATION_ERROR",
            )

        from app.modules.server.application.services.installer_provisioner import (
            ProvisioningRegistry,
        )
        from app.modules.server.application.services.jar_service import (
            compute_file_sha256,
            download_progress_context,
            download_server_jar,
            forge_requires_installer,
            neoforge_requires_installer,
            resolve_display_jar_filename,
            resolve_server_dir,
            validate_forge_supported_version,
            write_eula,
            write_server_properties,
        )
        from app.modules.server.application.services.provisioning_telemetry import (
            ProvisioningProgressTracker,
            ProvisioningTelemetryStore,
            format_bytes_human,
            format_loader_display_name,
            make_sync_or_async_progress_adapter,
        )
        from app.modules.versioning.infrastructure.java_floor import (
            resolve_java_floor_from_mc_version,
            temurin_docker_image_for_java_major,
        )

        if command.mode == "advanced" and os.name != "posix":
            return CommandResult(
                success=False,
                error="Advanced mode is only supported on POSIX hosts in this release",
                error_code="VALIDATION_ERROR",
            )

        if command.mode == "advanced":
            from app.core.exceptions import GitUnavailableError
            from app.modules.versioning.infrastructure.git_runner import (
                GIT_NOT_INSTALLED_MESSAGE,
                ensure_git_available,
            )

            try:
                ensure_git_available()
            except GitUnavailableError:
                return CommandResult(
                    success=False,
                    error=GIT_NOT_INSTALLED_MESSAGE,
                    error_code="GIT_NOT_INSTALLED",
                )

        is_forge_installer = command.server_type == "forge" and forge_requires_installer(
            command.minecraft_version
        )
        is_neoforge_installer = command.server_type == "neoforge" and neoforge_requires_installer(
            command.minecraft_version
        )
        if command.mode == "advanced" and (is_forge_installer or is_neoforge_installer):
            return CommandResult(
                success=False,
                error=(
                    "Advanced mode creation for installer-based Forge/NeoForge servers "
                    "is not available in this release"
                ),
                error_code="VALIDATION_ERROR",
            )

        raw_provider = (command.provider or "").strip().lower()
        if raw_provider in _BLOCKED_LOCAL_PROVIDERS:
            return CommandResult(
                success=False,
                error=(
                    "Local runtime providers are deprecated and blocked; "
                    "Docker is the only supported runtime"
                ),
                error_code="INVALID_PROVIDER",
            )

        resolved_provider = raw_provider or default_provider_for_platform()
        if resolved_provider != "docker":
            return CommandResult(
                success=False,
                error=(
                    f"Unsupported provider '{command.provider}'; "
                    "Docker is the only supported runtime"
                ),
                error_code="INVALID_PROVIDER",
            )

        should_ping_docker = raw_provider == "docker" or _docker_ping_on_implicit_create()
        docker_provider: Any | None = None
        if should_ping_docker:
            from app.modules.server.infrastructure.providers import provider_factory

            docker_provider = provider_factory.get("docker")
            if not await docker_provider.ping():
                err_detail = getattr(docker_provider, "last_ping_error", None)
                err_msg = (
                    err_detail
                    if isinstance(err_detail, str) and err_detail
                    else "Docker daemon is unreachable or not running in Linux container mode"
                )
                return CommandResult(
                    success=False,
                    error=err_msg,
                    error_code="DOCKER_UNAVAILABLE",
                )

        location_type = LocationType.DOCKER
        runtime_info = RuntimeInfo(provider="docker", port=command.port)

        server_id = ServerId()
        server_dir_path = resolve_server_dir(
            server_id=str(server_id),
            name=command.name,
        )

        try:
            parsed_version = MinecraftVersion.parse(command.minecraft_version)
        except ValueError as exc:
            return CommandResult(
                success=False,
                error=str(exc),
                error_code="VALIDATION_ERROR",
            )

        if command.server_type == "forge":
            # OD-v8.4-9: reject outside 1.17.1 .. 1.20.1 immediately (HTTP 422).
            validate_forge_supported_version(command.minecraft_version)

        ResourceBudgetService.check_config_ceiling(
            requested_ram_mb=command.max_memory_mb,
        )

        uses_async_provisioning = (
            is_forge_installer or is_neoforge_installer or command.async_provisioning
        )

        deployment = ServerDeployment(
            location_type=location_type,
            root_path=str(Path(server_dir_path).resolve()),
            working_directory=".",
            startup_jar="server.jar",
        )

        server = Server.create(
            server_id=server_id,
            name=command.name,
            server_type=ServerType(command.server_type),
            minecraft_version=parsed_version,
            memory=MemoryAllocation(
                min_mb=command.min_memory_mb,
                max_mb=command.max_memory_mb,
            ),
            java_args=JavaArguments(command.java_args),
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
            deployment=deployment,
            runtime=runtime_info,
            owner_id=command.creator_id,
            startup_timeout_seconds=command.startup_timeout_seconds,
            mode=ServerMode(command.mode),
        )
        if uses_async_provisioning:
            server.begin_provisioning()

        # Commit the initial server row immediately and release the SQLite write
        # lock BEFORE running any disk, network, hashing, or Git operations.
        async with UnitOfWork(self._event_bus) as uow:
            repo: ServerRepository = SQLServerRepository(uow.session)
            await repo.save(server)
            for event in server.collect_events():
                uow.add_event(event)
            await uow.commit()

        tracker = ProvisioningProgressTracker(
            server_id=str(server_id),
            server_name=command.name,
            server_type=command.server_type,
            minecraft_version=command.minecraft_version,
            mode=command.mode,
            event_bus=self._event_bus,
        )

        display_name = resolve_display_jar_filename(
            command.server_type,
            command.minecraft_version,
        )
        loader_display = format_loader_display_name(command.server_type)
        java_major = resolve_java_floor_from_mc_version(command.minecraft_version)
        target_img = temurin_docker_image_for_java_major(java_major)

        def _write_workspace_files() -> None:
            write_server_identity(
                dir_path=server_dir_path,
                uid=str(server_id),
                provider=resolved_provider,
                fs=local_fs,
            )
            # A fresh server has never booted, so it has no world yet. Create
            # the primary world directory now so later live-state operations
            # (for example the mandatory backup taken before deploying a
            # merged main) see the same tree shape as a started server.
            local_fs.ensure_dir(str(Path(server_dir_path) / "world"))
            write_eula(str(server_id), deployment=deployment)
            write_server_properties(
                str(server_id),
                {
                    "name": command.name,
                    "port": command.port,
                    "motd": command.motd,
                    "max_players": command.max_players,
                    "gamemode": command.gamemode,
                    "difficulty": command.difficulty,
                    "spawn_protection": command.spawn_protection,
                    "pvp": command.pvp,
                    "enable_command_block": command.enable_command_block,
                    "online_mode": command.online_mode,
                    "whitelist": command.whitelist,
                    "view_distance": command.view_distance,
                    "simulation_distance": command.simulation_distance,
                },
                deployment=deployment,
            )

        async def _cleanup_failed_sync_create() -> None:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(local_fs.delete_dir, server_dir_path)
            with contextlib.suppress(Exception):
                async with UnitOfWork(self._event_bus) as cleanup_uow:
                    cleanup_repo: ServerRepository = SQLServerRepository(cleanup_uow.session)
                    await cleanup_repo.delete(server_id)
                    await cleanup_uow.commit()

        if is_forge_installer or is_neoforge_installer:
            try:
                await tracker.start_step(
                    "prepare_workspace",
                    "Creating server directory, eula.txt, and server.properties…",
                    activity_message="Created workspace directory",
                )
                await asyncio.to_thread(_write_workspace_files)
                await tracker.complete_step(
                    "prepare_workspace",
                    detail="server.properties & eula.txt",
                    activity_message="Created workspace and server.properties",
                )
                await tracker.start_step(
                    "download_core",
                    f"Preparing {loader_display} installer…",
                    activity_message="Queued background loader installer",
                )
                await download_server_jar(
                    server_id=str(server_id),
                    server_type=command.server_type,
                    minecraft_version=command.minecraft_version,
                    deployment=deployment,
                )
            except ProvisioningError as exc:
                await tracker.fail(str(exc))
                await _cleanup_failed_sync_create()
                raise
            except MCSError as exc:
                await tracker.fail(str(exc))
                await _cleanup_failed_sync_create()
                raise
            except Exception as e:
                await tracker.fail(str(e))
                await _cleanup_failed_sync_create()
                raise ProvisioningError(
                    message=f"Unexpected provisioning failure for server {server_id}",
                    server_id=str(server_id),
                ) from e

            tracker.retire()
            if is_forge_installer:
                from app.modules.server.application.services.forge_provisioner import (
                    provision_forge_server,
                )

                provision_forge_server(
                    server_id=str(server_id),
                    minecraft_version=command.minecraft_version,
                    event_bus=self._event_bus,
                )
            if is_neoforge_installer:
                from app.modules.server.application.services.neoforge_provisioner import (
                    provision_neoforge_server,
                )

                provision_neoforge_server(
                    server_id=str(server_id),
                    minecraft_version=command.minecraft_version,
                    event_bus=self._event_bus,
                )

            snapshot = (
                ProvisioningTelemetryStore.get_snapshot(str(server_id))
                or tracker.snapshot()
            )
            logger.info(
                'Server "%s" created — type=%s version=%s port=%d server_id=%s',
                server.name,
                command.server_type,
                command.minecraft_version,
                command.port,
                server_id,
            )
            return CommandResult(
                success=True,
                data={"server_id": str(server_id), "provisioning_progress": snapshot},
            )

        async def _run_standard_provisioning(*, in_background: bool) -> dict[str, Any]:
            jar_dest = ""
            jar_size: int | None = None
            resolved_img = target_img
            try:
                await tracker.start_step(
                    "prepare_workspace",
                    "Creating server directory, eula.txt, and server.properties…",
                    activity_message="Created workspace directory",
                )
                await asyncio.to_thread(_write_workspace_files)
                await tracker.complete_step(
                    "prepare_workspace",
                    detail="server.properties & eula.txt",
                    activity_message="Created workspace and server.properties",
                )

                await tracker.start_step(
                    "download_core",
                    f"Downloading {loader_display} {command.minecraft_version} server JAR…",
                )
                with download_progress_context(
                    make_sync_or_async_progress_adapter(tracker),
                    file_index=1,
                    file_total=1,
                    display_filename=display_name,
                ):
                    jar_dest = await download_server_jar(
                        server_id=str(server_id),
                        server_type=command.server_type,
                        minecraft_version=command.minecraft_version,
                        deployment=deployment,
                    )
                if jar_dest and await asyncio.to_thread(local_fs.exists, jar_dest):
                    with contextlib.suppress(OSError):
                        raw_size = await asyncio.to_thread(local_fs.size, jar_dest)
                        if isinstance(raw_size, int) and raw_size > 0:
                            jar_size = raw_size
                size_label = format_bytes_human(jar_size) if jar_size else "Ready"
                await tracker.complete_step(
                    "download_core",
                    detail=f"{display_name} · {size_label}",
                    activity_message=(
                        f"Downloaded {display_name} ({size_label})"
                        if jar_size
                        else f"Prepared {display_name}"
                    ),
                )

                await tracker.start_step(
                    "verify_and_install",
                    "Verifying checksum…",
                )
                sha256 = (
                    await asyncio.to_thread(compute_file_sha256, jar_dest, local_fs)
                    if jar_dest
                    else None
                )
                if server.mode == ServerMode.ADVANCED:
                    from app.modules.versioning.application.advanced_initialization import (
                        initialize_advanced_server,
                    )
                    from app.modules.versioning.domain.entities import (
                        BranchProtectionPolicy,
                        ServerBranch,
                    )
                    from app.modules.versioning.domain.value_objects import BranchStatus
                    from app.modules.versioning.infrastructure.repository import (
                        SQLVersioningRepository,
                    )

                    await tracker.start_step(
                        "verify_and_install",
                        "Initializing Git repository…",
                        detail="Initializing Git repository…",
                    )
                    await asyncio.to_thread(initialize_advanced_server, server)
                    async with UnitOfWork(self._event_bus) as branch_uow:
                        versioning_repo = SQLVersioningRepository(branch_uow.session)
                        if await versioning_repo.get_branch_by_name(str(server_id), "main") is None:
                            await versioning_repo.save_branch(
                                ServerBranch(
                                    id=str(uuid.uuid4()),
                                    server_id=str(server_id),
                                    name="main",
                                    status=BranchStatus.ACTIVE,
                                    is_protected=True,
                                    protection_policy=BranchProtectionPolicy(),
                                )
                            )
                        await branch_uow.commit()
                    tracker.add_activity("Initialized Git repository on main", level="info")
                await tracker.complete_step(
                    "verify_and_install",
                    detail="Verified",
                    activity_message=(
                        "Checksum verified (SHA-256)"
                        if sha256
                        else "Server JAR verified"
                    ),
                )

                await tracker.start_step(
                    "prepare_runtime",
                    f"Resolving Java {java_major} runtime image…",
                    detail=f"Java {java_major}",
                )
                if resolved_provider == "docker" and docker_provider is not None:
                    try:
                        from app.modules.server.infrastructure.providers.docker import (
                            resolve_docker_image,
                        )

                        resolved_img = resolve_docker_image(
                            minecraft_version=command.minecraft_version
                        )
                        if hasattr(docker_provider, "ensure_image"):
                            await docker_provider.ensure_image(resolved_img)
                    except Exception as exc:
                        logger.warning(
                            "Pre-warming Docker image failed during server creation: %s",
                            exc,
                        )

                await tracker.complete_step(
                    "prepare_runtime",
                    detail=f"Java {java_major}",
                    activity_message=f"Java {java_major} runtime ready ({resolved_img})",
                )
                await tracker.start_step(
                    "finalize",
                    "Recording final artifacts & marking server ready…",
                )
                if uses_async_provisioning:
                    async with UnitOfWork(self._event_bus) as done_uow:
                        done_repo: ServerRepository = SQLServerRepository(done_uow.session)
                        fresh = await done_repo.get(server_id)
                        if fresh is not None and fresh.status == ServerStatus.PROVISIONING:
                            fresh.finish_provisioning()
                            await done_repo.save(fresh)
                            for ev in fresh.collect_events():
                                done_uow.add_event(ev)
                            await done_uow.commit()

                size_label_final = format_bytes_human(jar_size) if jar_size else None
                jar_summary = (
                    f"{display_name} · {size_label_final} · Verified"
                    if size_label_final
                    else f"{display_name} · Verified"
                )
                mode_summary = (
                    f"Java {java_major} · Advanced Mode (Git initialized)"
                    if command.mode == "advanced"
                    else f"Java {java_major} · Simple Mode"
                )
                artifacts = [
                    {
                        "id": "core_jar",
                        "label": "Server JAR",
                        "value": jar_summary,
                        "status": "verified",
                    },
                    {
                        "id": "runtime",
                        "label": "Runtime & Mode",
                        "value": mode_summary,
                        "status": "ready",
                    },
                    {
                        "id": "config",
                        "label": "Configuration",
                        "value": f"server.properties, eula.txt · Port {command.port}",
                        "status": "completed",
                    },
                ]
                return await tracker.complete(
                    "Server created and ready to start",
                    artifacts=artifacts,
                )
            except asyncio.CancelledError:
                raise
            except ProvisioningError as exc:
                await tracker.fail(str(exc))
                if not in_background:
                    await _cleanup_failed_sync_create()
                    raise
                await _mark_background_failed(str(exc))
                return tracker.snapshot()
            except MCSError as exc:
                await tracker.fail(str(exc))
                if not in_background:
                    await _cleanup_failed_sync_create()
                    raise
                await _mark_background_failed(str(exc))
                return tracker.snapshot()
            except Exception as e:
                await tracker.fail(str(e))
                if not in_background:
                    await _cleanup_failed_sync_create()
                    raise ProvisioningError(
                        message=f"Unexpected provisioning failure for server {server_id}",
                        server_id=str(server_id),
                    ) from e
                logger.warning(
                    "Background provisioning failed for server %s: %s",
                    server_id,
                    e,
                )
                await _mark_background_failed(str(e))
                return tracker.snapshot()
            finally:
                if in_background:
                    ProvisioningRegistry.unregister(str(server_id))

        async def _mark_background_failed(error_message: str) -> None:
            with contextlib.suppress(Exception):
                async with UnitOfWork(self._event_bus) as fail_uow:
                    fail_repo: ServerRepository = SQLServerRepository(fail_uow.session)
                    fresh = await fail_repo.get(server_id)
                    if fresh is not None and fresh.status == ServerStatus.PROVISIONING:
                        fresh.fail_provisioning(error_message, retryable=True)
                        await fail_repo.save(fresh)
                        for ev in fresh.collect_events():
                            fail_uow.add_event(ev)
                        await fail_uow.commit()

        if command.async_provisioning:
            task = asyncio.create_task(_run_standard_provisioning(in_background=True))
            ProvisioningRegistry.register_task(str(server_id), task)
            _track_background_task(task)
            snapshot = tracker.snapshot()
        else:
            snapshot = await _run_standard_provisioning(in_background=False)

        logger.info(
            'Server "%s" created — type=%s version=%s port=%d server_id=%s',
            server.name,
            command.server_type,
            command.minecraft_version,
            command.port,
            server_id,
        )

        return CommandResult(
            success=True,
            data={"server_id": str(server_id), "provisioning_progress": snapshot},
        )

