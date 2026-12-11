from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import sys
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator
from enum import Enum
from typing import Any, NamedTuple, cast

import aiohttp

from app.core.config import AppSettings
from app.core.event_bus import EventBus
from app.core.exceptions import DownloadError, DownloadTimeoutError, UnsupportedForgeVersionError
from app.core.persistence.db import database
from app.core.persistence.unit_of_work import UnitOfWork
from app.modules.server.application.services.jar_service import (
    download_installer_jar,
    download_progress_context,
)
from app.modules.server.application.services.provisioning_telemetry import (
    ProvisioningProgressTracker,
    format_bytes_human,
    get_active_provisioning_tracker,
    make_sync_or_async_progress_adapter,
    provisioning_tracker_context,
)
from app.modules.server.domain.aggregate import Server, ServerStatus
from app.modules.server.domain.installer import (
    InstallerResult,
    InstallerRunner,
    ProgressLine,
    RunnerOutput,
)
from app.modules.server.domain.runtime_exceptions import (
    BuildResolutionError,
    InstallerDownloadError,
    InstallerExecutionError,
    InsufficientDiskError,
    MetadataFetchError,
)
from app.modules.server.domain.value_objects import LaunchConfiguration
from app.modules.server.infrastructure.fs import FileSystem, local_fs
from app.modules.server.infrastructure.installer import resolve_installer_runner
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import ServerId
from app.modules.versioning.infrastructure.java_floor import (
    resolve_java_floor_from_mc_version,
    temurin_docker_image_for_java_major,
)

logger = logging.getLogger(__name__)

INSTALL_TIMEOUT_SECONDS: float = 1800.0
MIN_FREE_DISK_MB: int = 4096
JVM_ARGS_FILENAME: str = "user_jvm_args.txt"
MAX_PROVISION_RETRIES: int = 3

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_INSTALLER_OUTPUT_TAIL_LINES = 40
_INSTALLER_OUTPUT_TAIL_CHARS = 2000


def _bounded_output_tail(output: str) -> str:
    """Return a bounded, sanitized tail of captured installer output."""
    if not output:
        return ""
    tail = "\n".join(output.splitlines()[-_INSTALLER_OUTPUT_TAIL_LINES:])
    if len(tail) > _INSTALLER_OUTPUT_TAIL_CHARS:
        tail = tail[-_INSTALLER_OUTPUT_TAIL_CHARS:]
    tail = _ANSI_ESCAPE_RE.sub("", tail)
    tail = "".join(
        char if (char in ("\n", "\t") or ord(char) >= 32) else " " for char in tail
    )
    return tail.strip()


class FailureClass(Enum):
    TRANSIENT = "transient"
    AMBIGUOUS = "ambiguous"
    FATAL = "fatal"


class FailureDisposition(NamedTuple):
    classification: FailureClass
    preserve_directory: bool
    retryable: bool
    target_status: ServerStatus


class ProvisioningRegistry:
    _tasks: dict[str, asyncio.Task[Any]] = {}
    _processes: dict[str, Any] = {}

    @classmethod
    def register_task(cls, server_id: str, task: asyncio.Task[Any]) -> None:
        cls._tasks[str(server_id)] = task

    @classmethod
    def register_process(cls, server_id: str, proc: Any) -> None:
        cls._processes[str(server_id)] = proc

    @classmethod
    def unregister(cls, server_id: str) -> None:
        sid = str(server_id)
        cls._tasks.pop(sid, None)
        cls._processes.pop(sid, None)

    @classmethod
    async def cancel_and_wait(cls, server_id: str, timeout: float = 15.0) -> bool:
        sid = str(server_id)
        proc = cls._processes.pop(sid, None)
        task = cls._tasks.pop(sid, None)

        if proc is not None:
            try:
                if hasattr(proc, "terminate"):
                    proc.terminate()
                elif hasattr(proc, "kill"):
                    proc.kill()
            except Exception as exc:
                logger.debug("Error terminating provisioning process for %s: %s", sid, exc)

        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
            except (asyncio.CancelledError, TimeoutError, Exception) as exc:
                logger.debug("Wait for cancelled provisioning task %s ended with %s", sid, exc)

        if proc is not None:
            try:
                if hasattr(proc, "kill"):
                    proc.kill()
            except Exception:
                pass

        return True


class InstallerProvisioner(ABC):
    """Abstract base class for Forge and NeoForge server provisioning flows."""

    def __init__(
        self,
        runner: InstallerRunner | None = None,
        fs: FileSystem | None = None,
        event_bus: EventBus | None = None,
        *,
        install_timeout: float = INSTALL_TIMEOUT_SECONDS,
        min_free_disk_mb: int = MIN_FREE_DISK_MB,
        max_retries: int = MAX_PROVISION_RETRIES,
    ) -> None:
        self._runner = resolve_installer_runner(runner)
        self._fs = fs or local_fs
        self._event_bus = event_bus or EventBus()
        self._install_timeout = install_timeout
        self._min_free_disk_mb = min_free_disk_mb
        self._max_retries = max_retries

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Human-readable provider name (e.g. 'Forge' or 'NeoForge')."""
        ...

    @abstractmethod
    async def _resolve_build(self, minecraft_version: str) -> str | None:
        """Resolve full version string for the given Minecraft version."""
        ...

    @abstractmethod
    def _installer_url(self, full_version: str) -> str:
        """Return the remote Maven URL to download the installer jar."""
        ...

    @abstractmethod
    def _installer_filename(self) -> str:
        """Return the local installer filename (e.g. 'forge-installer.jar')."""
        ...

    @abstractmethod
    def _installer_args(self) -> str:
        """Return the CLI command string to execute the installer."""
        ...

    @abstractmethod
    def _unix_args_relpath(self, minecraft_version: str, full_version: str) -> str:
        """Return the canonical ``libraries/.../unix_args.txt`` relative path."""
        ...

    def _run_sh_name(self) -> str:
        """Return the expected launcher script name."""
        return "run.sh"

    def _detect_launch_script(self, server_dir: str) -> tuple[str, list[str]]:
        """Detect whether run.sh or run.bat was produced.

        Returns (script_name, startup_command).
        """
        run_sh = self._run_sh_name()
        run_bat = "run.bat"
        sh_path = os.path.join(server_dir, run_sh)
        bat_path = os.path.join(server_dir, run_bat)

        sh_exists = self._fs.exists(sh_path)
        bat_exists = self._fs.exists(bat_path)

        if sys.platform == "win32":
            if bat_exists:
                return run_bat, [run_bat, "nogui"]
            if sh_exists:
                return run_sh, ["bash", run_sh, "nogui"]
        else:
            if sh_exists:
                return run_sh, ["bash", run_sh, "nogui"]
            if bat_exists:
                return run_bat, [run_bat, "nogui"]

        return "", []

    def _classify_failure(self, exc: Exception) -> FailureDisposition:
        """Classify a provisioning exception into TRANSIENT, AMBIGUOUS, or FATAL."""
        if isinstance(exc, (InsufficientDiskError, UnsupportedForgeVersionError)):
            return FailureDisposition(
                classification=FailureClass.FATAL,
                preserve_directory=False,
                retryable=False,
                target_status=ServerStatus.BROKEN,
            )

        if isinstance(exc, BuildResolutionError) and not exc.underlying_fetch_failed:
            # Metadata fetch succeeded but genuinely returned zero builds for this version
            return FailureDisposition(
                classification=FailureClass.FATAL,
                preserve_directory=False,
                retryable=False,
                target_status=ServerStatus.BROKEN,
            )

        if isinstance(
            exc,
            (
                MetadataFetchError,
                InstallerDownloadError,
                asyncio.TimeoutError,
                TimeoutError,
                aiohttp.ClientError,
                DownloadError,
                DownloadTimeoutError,
            ),
        ):
            return FailureDisposition(
                classification=FailureClass.TRANSIENT,
                preserve_directory=True,
                retryable=True,
                target_status=ServerStatus.PROVISIONING_FAILED,
            )

        # InstallerExecutionError, BuildResolutionError with underlying fetch failed, or unknown
        return FailureDisposition(
            classification=FailureClass.AMBIGUOUS,
            preserve_directory=True,
            retryable=False,
            target_status=ServerStatus.PROVISIONING_FAILED,
        )

    async def provision(self, server_id: str, minecraft_version: str) -> None:
        """Run the provisioning flow with auto-retry on TRANSIENT failures."""
        sid = ServerId(server_id)
        server_dir: str | None = None
        tracker: ProvisioningProgressTracker | None = None

        try:
            for attempt in range(self._max_retries):
                try:
                    server = await _load_server(sid)
                    if server.deployment is None:
                        raise InstallerExecutionError(
                            server_id=str(sid),
                            detail="server has no deployment directory",
                        )
                    server_dir = server.deployment.server_directory()

                    tracker = await self._init_tracker(
                        server,
                        minecraft_version,
                        new_attempt=(attempt > 0),
                    )
                    with provisioning_tracker_context(tracker):
                        server = await self._install(
                            sid,
                            server,
                            minecraft_version,
                            server_dir,
                        )
                    try:
                        fresh_check = await _load_server(sid)
                        if fresh_check is None:
                            logger.info(
                                "Server %s was deleted during provisioning; skipping finish save",
                                sid,
                            )
                            return
                    except Exception:
                        logger.info(
                            "Server %s was deleted during provisioning; skipping finish save",
                            sid,
                        )
                        return

                    await _save_server(server, self._event_bus)
                    if tracker is not None:
                        java_major = resolve_java_floor_from_mc_version(minecraft_version)
                        mode_label = (
                            "Advanced Mode"
                            if server.mode.value == "advanced"
                            else "Simple Mode"
                        )
                        port_val = server.properties.port.value
                        artifacts = tracker.snapshot().get("artifacts") or [
                            {
                                "id": "core_jar",
                                "label": f"{self.provider_name} Loader",
                                "value": f"{self.provider_name} ({minecraft_version}) · Verified",
                                "status": "verified",
                            },
                            {
                                "id": "runtime",
                                "label": "Runtime & Mode",
                                "value": f"Java {java_major} · {mode_label}",
                                "status": "ready",
                            },
                            {
                                "id": "config",
                                "label": "Configuration",
                                "value": (
                                    "server.properties, eula.txt, user_jvm_args.txt "
                                    f"· Port {port_val}"
                                ),
                                "status": "completed",
                            },
                        ]
                        await tracker.complete(
                            "Server created and ready to start",
                            artifacts=artifacts,
                        )
                    logger.info(
                        '%s provisioning complete for server "%s" (%s) — '
                        'start_command="bash %s nogui"',
                        self.provider_name,
                        server.name,
                        sid,
                        self._run_sh_name(),
                    )
                    return
                except Exception as exc:
                    disp = self._classify_failure(exc)
                    if (
                        disp.classification == FailureClass.TRANSIENT
                        and attempt < self._max_retries - 1
                    ):
                        backoff = 1.0 * (2**attempt)
                        logger.warning(
                            "%s provisioning attempt %d/%d for server %s failed "
                            "transiently (%s: %s). Retrying in %.1fs...",
                            self.provider_name,
                            attempt + 1,
                            self._max_retries,
                            sid,
                            type(exc).__name__,
                            exc,
                            backoff,
                        )
                        if tracker is not None:
                            tracker.add_activity(
                                (
                                    f"Retrying after transient error "
                                    f"({attempt + 2}/{self._max_retries})..."
                                ),
                                level="warning",
                            )
                        await asyncio.sleep(backoff)
                        continue

                    if (
                        disp.classification == FailureClass.TRANSIENT
                        and attempt >= self._max_retries - 1
                    ):
                        logger.error(
                            "%s provisioning exhausted %d attempts for server %s (%s: %s). "
                            "Manual intervention required.",
                            self.provider_name,
                            self._max_retries,
                            sid,
                            type(exc).__name__,
                            exc,
                        )
                        await self._fail_provisioning(
                            sid, server_dir, exc, force_retryable=False, tracker=tracker
                        )
                        raise

                    # Non-transient (FATAL or AMBIGUOUS)
                    await self._fail_provisioning(sid, server_dir, exc, tracker=tracker)
                    raise
        finally:
            ProvisioningRegistry.unregister(str(sid))

    async def _init_tracker(
        self,
        server: Server,
        minecraft_version: str,
        *,
        new_attempt: bool = False,
    ) -> ProvisioningProgressTracker:
        tracker = ProvisioningProgressTracker(
            server_id=str(server.id),
            server_name=server.name,
            server_type=server.server_type.value,
            minecraft_version=minecraft_version,
            mode=server.mode.value,
            event_bus=self._event_bus,
            new_attempt=new_attempt,
        )
        await tracker.complete_step(
            "prepare_workspace",
            detail="server.properties & eula.txt",
            activity_message="Workspace and configuration files ready",
        )
        return tracker

    async def _install(
        self,
        sid: ServerId,
        server: Server,
        minecraft_version: str,
        server_dir: str,
    ) -> Server:
        """Template method executing the complete installation pipeline."""
        active_tracker = get_active_provisioning_tracker() or await self._init_tracker(
            server, minecraft_version
        )
        await asyncio.to_thread(self._check_disk_space, str(sid), server_dir)

        await active_tracker.start_step(
            "download_core",
            f"Resolving {self.provider_name} build for Minecraft {minecraft_version}...",
        )
        full_version = await self._resolve_build(minecraft_version)
        if full_version is None:
            raise BuildResolutionError(
                server_id=str(sid),
                detail=f"no {self.provider_name} build found for Minecraft {minecraft_version}",
                underlying_fetch_failed=False,
            )

        installer_filename = self._installer_filename()
        installer_url = self._installer_url(full_version)
        installer_dest = os.path.join(server_dir, installer_filename)

        await active_tracker.start_step(
            "download_core",
            f"Downloading {installer_filename}...",
            activity_message=f"Resolved {self.provider_name} build {full_version}",
        )
        with download_progress_context(
            make_sync_or_async_progress_adapter(active_tracker),
            file_index=1,
            file_total=2,
            display_filename=installer_filename,
        ):
            await download_installer_jar(installer_url, installer_dest, fs=self._fs)

        installer_size: int | None = None
        with __import__("contextlib").suppress(Exception):
            raw_sz = self._fs.size(installer_dest)
            if isinstance(raw_sz, int) and raw_sz > 0:
                installer_size = raw_sz
        size_label = format_bytes_human(installer_size) if installer_size else "Ready"
        await active_tracker.complete_step(
            "download_core",
            detail=f"{installer_filename} · {size_label}",
            activity_message=(
                f"Downloaded {installer_filename} ({size_label})"
                if installer_size
                else f"Downloaded {installer_filename}"
            ),
        )

        await active_tracker.start_step(
            "verify_and_install",
            f"Verifying installer & running {self.provider_name} setup...",
            activity_message=f"Running {self.provider_name} installer...",
        )

        expected_unix_args_rel = self._unix_args_relpath(minecraft_version, full_version)
        await asyncio.to_thread(
            self._cleanup_stale_loader_dirs, server_dir, expected_unix_args_rel
        )

        result: InstallerResult | None = None
        installer_stream = cast(
            AsyncGenerator[RunnerOutput, None],
            self._runner.run(
                self._installer_args(),
                timeout=self._install_timeout,
                cwd=server_dir,
            ),
        )
        async for progress in installer_stream:
            if isinstance(progress, ProgressLine):
                await active_tracker.update_installer_progress(
                    stage=progress.stage,
                    percent=progress.percent,
                    message=progress.message,
                    installer_filename=installer_filename,
                )
            elif isinstance(progress, InstallerResult):
                result = progress

        if result is None:
            raise InstallerExecutionError(
                server_id=str(sid),
                detail="installer did not return a result",
            )

        if result.timed_out:
            raise InstallerExecutionError(
                server_id=str(sid),
                detail=f"installer timed out after {self._install_timeout}s",
                timed_out=True,
                output_tail=_bounded_output_tail(result.output or ""),
            )
        if result.exit_code != 0:
            raise InstallerExecutionError(
                server_id=str(sid),
                detail=f"installer exited with code {result.exit_code}",
                exit_code=result.exit_code,
                output_tail=_bounded_output_tail(result.output or ""),
            )

        script_name = ""
        startup_command: list[str] = []
        if AppSettings().allow_legacy_run_sh:
            script_name, startup_command = await asyncio.to_thread(
                self._detect_launch_script, server_dir
            )
            if not script_name:
                raise InstallerExecutionError(
                    server_id=str(sid),
                    detail=(
                        f"installer finished but neither {self._run_sh_name()} "
                        "nor run.bat was produced"
                    ),
                )
        else:
            unix_args_rel = expected_unix_args_rel
            unix_args_path = os.path.join(server_dir, unix_args_rel)
            if not self._fs.exists(unix_args_path):
                raise InstallerExecutionError(
                    server_id=str(sid),
                    detail=f"installer finished but {unix_args_rel} was not produced",
                )
            await asyncio.to_thread(self._cleanup_stale_loader_dirs, server_dir, unix_args_rel)
            startup_command = [
                "java",
                "@user_jvm_args.txt",
                f"@{unix_args_rel}",
                "nogui",
            ]
            for name in (
                "run.sh",
                "run.bat",
                "ServerStarterJar",
                "serverstarter.jar",
                self._installer_filename(),
            ):
                target = os.path.join(server_dir, name)
                try:
                    if self._fs.exists(target):
                        self._fs.delete(target)
                except Exception as exc:
                    logger.warning(
                        "Could not remove builder artifact %s (server %s, %s: %s)",
                        target,
                        sid,
                        type(exc).__name__,
                        exc,
                    )

        try:
            self._fs.delete(installer_dest)
        except Exception as exc:
            logger.warning(
                "Could not remove installer jar %s after successful install (server %s, %s: %s)",
                installer_dest,
                sid,
                type(exc).__name__,
                exc,
            )

        self._write_user_jvm_args(server, server_dir)

        await active_tracker.complete_step(
            "verify_and_install",
            detail=f"{self.provider_name} {full_version} installed",
            activity_message=f"Completed {self.provider_name} {full_version} installation",
        )

        java_major = resolve_java_floor_from_mc_version(minecraft_version)
        target_img = temurin_docker_image_for_java_major(java_major)
        await active_tracker.start_step(
            "prepare_runtime",
            f"Verifying Java {java_major} runtime readiness...",
            detail=f"Java {java_major}",
        )
        await active_tracker.complete_step(
            "prepare_runtime",
            detail=f"Java {java_major}",
            activity_message=f"Java {java_major} runtime ready ({target_img})",
        )

        await active_tracker.start_step(
            "finalize",
            "Recording launch configuration & artifacts...",
        )
        active_tracker.set_artifacts(
            [
                {
                    "id": "core_jar",
                    "label": f"{self.provider_name} Loader",
                    "value": f"{self.provider_name} {full_version} · Verified",
                    "status": "verified",
                },
                {
                    "id": "runtime",
                    "label": "Runtime & Mode",
                    "value": (
                        f"Java {java_major} · Advanced Mode"
                        if server.mode.value == "advanced"
                        else f"Java {java_major} · Simple Mode"
                    ),
                    "status": "ready",
                },
                {
                    "id": "config",
                    "label": "Configuration",
                    "value": (
                        "server.properties, eula.txt, user_jvm_args.txt "
                        f"· Port {server.properties.port.value}"
                    ),
                    "status": "completed",
                },
            ]
        )

        server.update_launch_config(
            LaunchConfiguration(startup_command=startup_command),
        )
        server.finish_provisioning()
        return server

    def _check_disk_space(self, server_id: str, server_dir: str) -> None:
        try:
            free_mb = int(shutil.disk_usage(server_dir).free / (1024 * 1024))
        except OSError:
            free_mb = 0
        if free_mb < self._min_free_disk_mb:
            raise InsufficientDiskError(
                server_id=server_id,
                free_mb=free_mb,
                required_mb=self._min_free_disk_mb,
            )

    def _cleanup_stale_loader_dirs(self, server_dir: str, unix_args_rel: str) -> None:
        """Remove stale Forge/NeoForge loader version dirs so only ``unix_args_rel`` boots."""
        normalized_target = unix_args_rel.replace("\\", "/").lstrip("./")
        for base_rel in (
            "libraries/net/neoforged/neoforge",
            "libraries/net/minecraftforge/forge",
        ):
            base_dir = os.path.join(server_dir, base_rel)
            try:
                if self._fs.is_dir(base_dir) is not True:
                    continue
                entries = self._fs.list_dir(base_dir)
            except OSError:
                continue
            if not isinstance(entries, list):
                continue
            for entry in entries:
                name = getattr(entry, "name", "")
                if not name:
                    continue
                candidate_unix = f"{base_rel}/{name}/unix_args.txt"
                if candidate_unix == normalized_target:
                    continue
                try:
                    self._fs.delete_dir(str(entry), root=server_dir)
                except Exception as exc:
                    logger.warning(
                        "Could not remove stale loader dir %s (%s: %s)",
                        entry,
                        type(exc).__name__,
                        exc,
                    )

    def _write_user_jvm_args(self, server: Server, server_dir: str) -> None:
        content = f"-Xms{server.memory.min_mb}M\n-Xmx{server.memory.max_mb}M\n"
        self._fs.write_text(
            os.path.join(server_dir, JVM_ARGS_FILENAME),
            content,
        )

    async def _fail_provisioning(
        self,
        sid: ServerId,
        server_dir: str | None,
        exc: Exception,
        force_retryable: bool | None = None,
        tracker: ProvisioningProgressTracker | None = None,
    ) -> None:
        disp = self._classify_failure(exc)
        retryable = disp.retryable if force_retryable is None else force_retryable

        if tracker is not None:
            await tracker.fail(str(exc))

        logger.error(
            "%s provisioning failed for server %s (%s) — %s: %s",
            self.provider_name,
            sid,
            disp.classification.value,
            type(exc).__name__,
            exc,
        )

        if not disp.preserve_directory and server_dir:
            try:
                self._fs.delete_dir(server_dir)
            except Exception as cleanup_exc:
                logger.exception(
                    "Failed to clean up server directory %s after fatal provisioning "
                    "error (%s: %s)",
                    server_dir,
                    type(cleanup_exc).__name__,
                    cleanup_exc,
                )

        try:
            server = await _load_server(sid)
            if server is None:
                logger.info("Server %s was deleted; skipping fail_provisioning save", sid)
                return
        except Exception:
            logger.info("Server %s was deleted; skipping fail_provisioning save", sid)
            return

        server.fail_provisioning(
            error=str(exc),
            retryable=retryable,
            fatal=(disp.classification == FailureClass.FATAL),
        )
        try:
            await _save_server(server, self._event_bus)
        except Exception as state_exc:
            logger.exception(
                "Failed to persist failed provisioning state for server %s (%s: %s)",
                sid,
                type(state_exc).__name__,
                state_exc,
            )


async def _load_server(server_id: ServerId) -> Server:
    async with database.session_factory() as session:
        repo = SQLServerRepository(session)
        return await repo.get(server_id)


async def _save_server(server: Server, event_bus: EventBus) -> None:
    async with UnitOfWork(event_bus) as uow:
        repo = SQLServerRepository(uow.session)
        await repo.save(server)
        for event in server.collect_events():
            uow.add_event(event)
        await uow.commit()
