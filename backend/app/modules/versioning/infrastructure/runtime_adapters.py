"""Per-request Docker runtime and clean-export adapters for live refresh.

These adapters keep the refresh/rollback domain free of server-module imports while
still driving lifecycle through the canonical command handlers:

* :class:`DockerServerRuntimeAdapter` dispatches ``StartServerCommand`` and
  ``StopServerCommand`` through ``StartServerHandler`` / ``StopServerHandler``
  (Option B), so DB state, the runtime supervisor, port claims, and events stay
  in sync. Only the active refresh/rollback's own ``journal_id`` is exempted
  from the boot guard.
* :class:`CleanExportStageAdapter` runs ``CleanExportService.export`` inside
  ``asyncio.to_thread`` and fails closed when an unresolved ``${ONX_SECRET_*}``
  placeholder reaches the export.

Both adapters assert that their blocking half never executes on the event-loop
thread. A non-Docker runtime provider fails closed with
:class:`ServerModeVersioningDisabledError` (HTTP 409).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

from app.core.allowlist import CLASS_D_PANEL_KEYS
from app.core.command_bus import CommandResult
from app.core.exceptions import (
    ConflictError,
    ServerModeVersioningDisabledError,
    ServerNotRunningError,
    ValidationError,
)
from app.core.host_state import HostStateLayout
from app.core.identity import IDENTITY
from app.modules.server.application.commands.start_server import StartServerCommand
from app.modules.server.application.commands.stop_server import PinnedDockerStop, StopServerCommand
from app.modules.server.application.lifecycle_lock import (
    get_lifecycle_lease_manager,
    inherited_lifecycle_token,
)
from app.modules.server.domain.value_objects import default_provider_for_platform
from app.modules.server.infrastructure.signal_detection import poll_boot_signals
from app.modules.versioning.application.repo_lease import assert_no_repo_lease_held
from app.modules.versioning.domain.lockfile import LockfileV21
from app.modules.versioning.domain.runtime_liveness import (
    RuntimeLiveness,
    RuntimeLivenessUnknownError,
    RuntimeState,
)
from app.modules.versioning.infrastructure.clean_export import (
    CleanExportRequest,
    CleanExportResult,
    CleanExportService,
)
from app.modules.versioning.infrastructure.server_secret_vault import (
    ServerSecretVault,
)

logger = logging.getLogger(__name__)

DEFAULT_COMMAND_TIMEOUT_SECONDS = 240.0
DEFAULT_DOCKER_TIMEOUT_SECONDS = 15.0
DOCKER_STOP_VERIFY_TIMEOUT_SECONDS = 10.0
DOCKER_STOP_POLL_INTERVAL_SECONDS = 0.2
_DOCKER_STOP_GRACE_SECONDS = 30
_DOCKER_INSPECT_FORMAT = (
    '{"id":{{json .Id}},"name":{{json .Name}},"state":{{json .State}},'
    '"labels":{{json .Config.Labels}}}'
)
_DOCKER_OWNER_LABELS = (
    f"{IDENTITY.docker_label_prefix_new}.server_id",
    f"{IDENTITY.docker_label_prefix_legacy}.server_id",
    "com.mcs-manager.server_id",
)
_ISOLATED_RUNTIME_LABELS = frozenset(
    f"{key.removesuffix('.server_id')}.role={role}"
    for key in _DOCKER_OWNER_LABELS
    for role in ("branch-runtime", "force-upgrade-rehearsal")
)
_DOCKER_ID = re.compile(r"[0-9a-f]{64}")
_DOCKER_ID_PREFIX = re.compile(r"[0-9a-f]{1,64}")
_DOCKER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


class _DockerIdentityConflictError(ValueError):
    """Docker supplied concrete evidence that does not identify the live runtime."""


def require_docker_provider(provider: str | None) -> str:
    """Return the effective provider name or fail closed for non-Docker hosts."""
    effective = (provider or default_provider_for_platform()).strip() or "unknown"
    if effective != "docker":
        raise ServerModeVersioningDisabledError(
            "Live refresh requires the Docker runtime provider; "
            f"this server uses '{effective}'"
        )
    return effective


def _assert_off_loop(loop_thread_id: int, adapter_name: str) -> None:
    if threading.get_ident() == loop_thread_id:
        raise RuntimeError(
            f"{adapter_name} must be invoked off the event-loop thread"
        )


class DockerServerRuntimeAdapter:
    """Synchronous runtime port that routes all lifecycle work through commands."""

    def __init__(
        self,
        *,
        server_id: str,
        loop: asyncio.AbstractEventLoop,
        start_handler: Callable[[StartServerCommand], Awaitable[CommandResult]],
        stop_handler: Callable[[StopServerCommand], Awaitable[CommandResult]],
        server_dir: str | Path,
        startup_timeout_seconds: float,
        provider_name: str | None = None,
        container_name: str | None = None,
        docker_command: Callable[[list[str], float], str] | None = None,
        command_timeout_seconds: float = DEFAULT_COMMAND_TIMEOUT_SECONDS,
    ) -> None:
        require_docker_provider(provider_name)
        if startup_timeout_seconds <= 0:
            raise ValidationError(
                "startup_timeout_seconds must be positive",
                field="startup_timeout_seconds",
            )
        self._server_id = server_id
        self._loop = loop
        self._loop_thread_id = threading.get_ident()
        self._start_handler = start_handler
        self._stop_handler = stop_handler
        self._server_dir = Path(server_dir)
        self._startup_timeout_seconds = float(startup_timeout_seconds)
        self._authoritative_handle = str(container_name).strip() if container_name else ""
        self._default_container_name = f"{IDENTITY.temp_prefix_new}{server_id}"
        self._legacy_container_name = f"{IDENTITY.temp_prefix_legacy}{server_id}"
        self._container_candidates = {
            self._authoritative_handle,
            self._default_container_name,
            self._legacy_container_name,
        }
        self._owner_markers = {f"{label}={server_id}" for label in _DOCKER_OWNER_LABELS}
        self._unresolved_action: str | None = None
        self._docker_command = docker_command or _default_docker_command
        self._command_timeout_seconds = float(command_timeout_seconds)
        self._refresh_start: datetime | None = None
        self._allow_journal_id: str | None = None

    # ------------------------------------------------------------------
    # Refresh-scoped state (called on the loop before start())
    # ------------------------------------------------------------------

    @property
    def startup_timeout_seconds(self) -> float:
        return self._startup_timeout_seconds

    @property
    def refresh_start(self) -> datetime | None:
        return self._refresh_start

    def mark_refresh_start(self, started_at: datetime) -> None:
        """Record the cutoff used by every boot-log / crash-report probe."""
        self._refresh_start = started_at

    def prepare_start(self, journal_id: str) -> None:
        """Bind the exact journal whose boot guard exemption applies."""
        if not journal_id:
            raise ValidationError("journal_id must be non-empty", field="journal_id")
        self._allow_journal_id = journal_id

    # ------------------------------------------------------------------
    # ServerRuntimePort
    # ------------------------------------------------------------------

    def runtime_liveness(self) -> RuntimeLiveness:
        self._assert_worker_thread()
        return self._runtime_liveness()

    def process_alive(self) -> bool:
        return self.runtime_liveness().state is RuntimeState.RUNNING

    def boot_log(self) -> str:
        self._assert_worker_thread()
        try:
            return self._docker_logs(self._refresh_start)
        except Exception as exc:  # noqa: BLE001 - a missing log is not alive evidence
            logger.warning("Unable to read Docker logs for %s: %s", self._server_id, exc)
            return ""

    def start(self) -> bool:
        self._assert_worker_thread()
        before = self._known_liveness()
        if before.state is RuntimeState.RUNNING:
            raise ConflictError(
                f"Server '{self._server_id}' already has an active Docker container"
            )
        # Always stamp fresh refresh_start right before spawning the post-swap container.
        self._refresh_start = datetime.now(UTC)
        command = StartServerCommand(
            server_id=self._server_id,
            allow_journal_id=self._allow_journal_id,
        )
        try:
            result = self._dispatch(
                lambda: self._start_handler(command), timeout=self._command_timeout_seconds
            )
        except BaseException as exc:
            self._cleanup_failed_start(
                before.identity,
                timed_out=isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)),
            )
            raise
        if not result.success:
            self._cleanup_failed_start(
                before.identity, timed_out=result.error_code == "STARTUP_TIMEOUT"
            )
            raise ConflictError(
                result.error
                or f"Server '{self._server_id}' failed to start after the swap"
            )
        # The provider creates the current managed name after a successful start.
        self._authoritative_handle = self._default_container_name
        return True

    def stop(self, *, expected_identity: str | None = None) -> bool:
        self._assert_worker_thread()
        before = self._known_liveness(expected_identity)
        if before.state is RuntimeState.STOPPED:
            return True
        identity = before.identity
        assert identity is not None
        pinned_stop_called = False

        async def stop_pinned_container() -> bool:
            nonlocal pinned_stop_called
            pinned_stop_called = True
            return await asyncio.to_thread(self._stop_pinned_container, identity)

        command = StopServerCommand(
            server_id=self._server_id,
            reason="live refresh",
            pinned_docker_stop=PinnedDockerStop(
                self._authoritative_handle,
                stop_pinned_container,
                expected_container_id=identity,
            ),
        )
        try:
            self._dispatch(
                lambda: self._stop_handler(command), timeout=self._command_timeout_seconds
            )
        except ServerNotRunningError:
            # A stale DB status does not prove that the verified container stopped.
            pass
        except (TimeoutError, subprocess.TimeoutExpired) as exc:
            cause = (
                f"Docker stop for server '{self._server_id}' timed out; "
                "the stop action may still be in progress"
            )
            self._unresolved_action = cause
            raise RuntimeLivenessUnknownError(cause) from exc
        except RuntimeLivenessUnknownError as exc:
            self._unresolved_action = exc.message
            raise
        except ConflictError as exc:
            self._unresolved_action = exc.message
            raise RuntimeLivenessUnknownError(exc.message) from exc

        after = self._known_liveness(identity)
        if after.state is RuntimeState.STOPPED:
            return True
        if pinned_stop_called:
            return False
        # A stale database status can prevent dispatch; only Docker's current
        # evidence can authorize acting on the same immutable container.
        return self._force_remove_container(after)

    def ready(self) -> bool:
        self._assert_worker_thread()
        if self._refresh_start is None:
            return False
        future = asyncio.run_coroutine_threadsafe(self._ready_async(), self._loop)
        try:
            return bool(
                future.result(timeout=self._startup_timeout_seconds + 30.0)
            )
        except Exception as exc:  # noqa: BLE001 - readiness is a boolean port
            logger.warning("Docker readiness probe failed for %s: %s", self._server_id, exc)
            future.cancel()
            return False

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _assert_worker_thread(self) -> None:
        _assert_off_loop(self._loop_thread_id, "DockerServerRuntimeAdapter")

    def _dispatch(
        self, invoke: Callable[[], Awaitable[CommandResult]], *, timeout: float
    ) -> CommandResult:
        async def _run() -> CommandResult:
            # A refresh holds the lifecycle lease (then the repo lease) in the
            # parent task and joins this worker before releasing either. The
            # handler runs on a fresh task with a copied context, so bind the
            # inherited lifecycle lease to this task; without the binding its
            # acquire would look like a new, out-of-order acquisition.
            token = inherited_lifecycle_token(self._server_id)
            if token is None:
                assert_no_repo_lease_held(joined_server_id=self._server_id)
                return await invoke()
            async with get_lifecycle_lease_manager().adopt(token):
                return await invoke()

        future = asyncio.run_coroutine_threadsafe(_run(), self._loop)
        try:
            return future.result(timeout=timeout)
        except BaseException:
            future.cancel()
            raise

    def _discover_container(self, expected_identity: str | None) -> tuple[str, str] | None:
        # Inspect errors are never absence evidence. Successful inventory covers
        # the recorded handle, both generations of managed names, and owner labels.
        output = self._docker_command(
            ["ps", "--all", "--no-trunc", "--format", "{{json .}}"],
            DEFAULT_DOCKER_TIMEOUT_SECONDS,
        )
        handle = self._authoritative_handle
        id_prefix = handle if _DOCKER_ID_PREFIX.fullmatch(handle) else None
        candidate: tuple[str, str] | None = None
        for line in output.splitlines():
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError("unexpected Docker inventory record")
            identity, names, labels = row.get("ID"), row.get("Names"), row.get("Labels")
            if not isinstance(identity, str) or not _DOCKER_ID.fullmatch(identity):
                raise ValueError("invalid container ID in Docker inventory")
            if not isinstance(names, str) or not isinstance(labels, str):
                raise ValueError("missing container names or labels in Docker inventory")
            listed_names = names.split(",")
            if not all(_DOCKER_NAME.fullmatch(name) for name in listed_names):
                raise ValueError("invalid container name in Docker inventory")
            matches_handle = handle in listed_names or (
                id_prefix is not None and identity.startswith(id_prefix)
            )
            managed_name = any(name in self._container_candidates for name in listed_names)
            container_labels = labels.split(",")
            isolated = not _ISOLATED_RUNTIME_LABELS.isdisjoint(container_labels)
            if isolated:
                if matches_handle or identity == expected_identity or managed_name:
                    raise _DockerIdentityConflictError(
                        "Live runtime handle names an isolated container"
                    )
                continue
            if not (
                matches_handle or identity == expected_identity or managed_name
                or not self._owner_markers.isdisjoint(container_labels)
            ):
                continue
            if candidate is not None:
                raise _DockerIdentityConflictError(
                    "Multiple managed Docker containers match server"
                )
            if len(listed_names) != 1:
                raise _DockerIdentityConflictError(
                    "Docker did not report a unique container name"
                )
            candidate = (identity, listed_names[0])

        if candidate is not None:
            identity, name = candidate
            if (
                (handle and name != handle and not (id_prefix and identity.startswith(id_prefix)))
                or (not handle and name not in self._container_candidates)
                or (expected_identity is not None and identity != expected_identity)
            ):
                expected = expected_identity or handle or self._default_container_name
                raise _DockerIdentityConflictError(
                    f"Docker reports mismatched container '{name}' ({identity}); "
                    f"expected runtime '{expected}'"
                )
        return candidate

    def _inspect_liveness(self, identity: str, name: str) -> RuntimeLiveness:
        output = self._docker_command(
            ["inspect", "--type", "container", "--format", _DOCKER_INSPECT_FORMAT, identity],
            DEFAULT_DOCKER_TIMEOUT_SECONDS,
        )
        record = json.loads(output)
        if not isinstance(record, dict):
            raise ValueError("unexpected Docker inspect record")
        if record.get("id") != identity or record.get("name") != f"/{name}":
            raise _DockerIdentityConflictError(f"Docker container identity changed for '{name}'")
        labels = record.get("labels")
        owners = (
            {labels[key] for key in _DOCKER_OWNER_LABELS if key in labels}
            if isinstance(labels, dict)
            else set()
        )
        if owners != {self._server_id}:
            raise _DockerIdentityConflictError(
                f"Docker container '{name}' has a missing or mismatched owner label"
            )
        if any(f"{key}={value}" in _ISOLATED_RUNTIME_LABELS for key, value in labels.items()):
            raise _DockerIdentityConflictError(f"Docker container '{name}' is not a live runtime")
        state = record.get("state")
        if not isinstance(state, dict):
            raise ValueError(f"Docker did not report state for container '{name}'")
        status = state.get("Status")
        flags = (state.get("Running"), state.get("Paused"), state.get("Restarting"))
        if not isinstance(status, str) or not all(isinstance(value, bool) for value in flags):
            raise ValueError(f"Docker reported invalid state for container '{name}'")
        if status in ("running", "paused", "restarting"):
            return RuntimeLiveness(RuntimeState.RUNNING, identity=identity)
        if status in ("created", "exited", "dead") and not any(flags):
            return RuntimeLiveness(RuntimeState.STOPPED, identity=identity)
        raise ValueError(
            f"Docker reported inconsistent or unsupported state '{status}' for '{name}'"
        )

    def _runtime_liveness(self, expected_identity: str | None = None) -> RuntimeLiveness:
        if self._unresolved_action is not None:
            return RuntimeLiveness(RuntimeState.UNKNOWN, cause=self._unresolved_action)
        identity = None
        try:
            candidate = self._discover_container(expected_identity)
            if candidate is None:
                return RuntimeLiveness(RuntimeState.STOPPED)
            identity, name = candidate
            return self._inspect_liveness(identity, name)
        except Exception as exc:  # noqa: BLE001 - failed read-only evidence is unknown
            return RuntimeLiveness(
                RuntimeState.UNKNOWN,
                cause=f"Cannot establish Docker liveness for server '{self._server_id}': {exc}",
                identity=identity,
                override_allowed=not isinstance(exc, _DockerIdentityConflictError),
            )

    def _known_liveness(self, expected_identity: str | None = None) -> RuntimeLiveness:
        liveness = self._runtime_liveness(expected_identity)
        if liveness.state is RuntimeState.UNKNOWN:
            assert liveness.cause is not None
            raise RuntimeLivenessUnknownError(liveness.cause)
        return liveness

    def _stop_pinned_container(self, identity: str) -> bool:
        if self._known_liveness(identity).state is RuntimeState.STOPPED:
            return True
        self._run_docker_stop_action(
            ["stop", "--time", str(_DOCKER_STOP_GRACE_SECONDS), identity],
            timeout=_DOCKER_STOP_GRACE_SECONDS + DEFAULT_DOCKER_TIMEOUT_SECONDS,
        )
        after = self._known_liveness(identity)
        return after.state is RuntimeState.STOPPED or self._force_remove_container(after)

    def _run_docker_stop_action(
        self, args: list[str], *, timeout: float = DEFAULT_DOCKER_TIMEOUT_SECONDS
    ) -> None:
        if self._unresolved_action is not None:
            raise RuntimeLivenessUnknownError(self._unresolved_action)
        try:
            self._docker_command(args, timeout)
        except (TimeoutError, subprocess.TimeoutExpired) as exc:
            cause = (
                f"Docker {args[0]} timed out for server '{self._server_id}'; "
                "the stop action may still be in progress"
            )
            self._unresolved_action = cause
            raise RuntimeLivenessUnknownError(cause) from exc
        except (OSError, RuntimeError) as exc:
            cause = (
                f"Docker {args[0]} failed for server '{self._server_id}'; "
                f"the stop action is unconfirmed: {exc}"
            )
            self._unresolved_action = cause
            raise RuntimeLivenessUnknownError(cause) from exc

    def _force_remove_container(self, liveness: RuntimeLiveness) -> bool:
        identity = liveness.identity
        assert identity is not None
        logger.warning("Forcing removal of Docker container %s for %s", identity, self._server_id)
        if liveness.state is RuntimeState.RUNNING:
            self._run_docker_stop_action(["kill", identity])
            if self._known_liveness(identity).identity is None:
                return True
        self._run_docker_stop_action(["rm", "-f", identity])
        deadline = time.monotonic() + DOCKER_STOP_VERIFY_TIMEOUT_SECONDS
        while True:
            if self._known_liveness(identity).state is RuntimeState.STOPPED:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(DOCKER_STOP_POLL_INTERVAL_SECONDS)

    def _cleanup_failed_start(self, previous_identity: str | None, *, timed_out: bool) -> None:
        """Remove only a verified, owned container affected by this start."""
        try:
            live = self._known_liveness()
            if (
                live.identity is not None
                and (live.identity != previous_identity or live.state is RuntimeState.RUNNING)
                and not self._force_remove_container(live)
            ):
                logger.warning("Docker container for %s survived cleanup", self._server_id)
        except RuntimeLivenessUnknownError as exc:
            logger.warning("Could not prove failed-start cleanup for %s: %s", self._server_id, exc)
        finally:
            if timed_out and self._unresolved_action is None:
                self._unresolved_action = (
                    f"Docker start for server '{self._server_id}' timed out; "
                    "the start action may still be in progress"
                )

    async def _container_running_async(self) -> bool:
        return await asyncio.to_thread(self.process_alive)

    def _docker_logs(self, since: datetime | None) -> str:
        identity = self._known_liveness().identity
        if identity is None:
            return ""
        args = ["logs", "--tail", "200"]
        if since is not None:
            args.extend(["--since", since.astimezone(UTC).isoformat()])
        args.extend(["--timestamps", identity])
        return self._docker_command(args, DEFAULT_DOCKER_TIMEOUT_SECONDS)

    async def _ready_async(self) -> bool:
        assert self._refresh_start is not None
        since = self._refresh_start

        async def _logs_since(_since: datetime) -> str:
            return await asyncio.to_thread(self._docker_logs, since)

        result = await poll_boot_signals(
            timeout=self._startup_timeout_seconds,
            liveness_check=self._container_running_async,
            crash_dir=self._server_dir / "crash-reports",
            log_path=self._server_dir / "logs" / "latest.log",
            log_since=since,
            get_logs_since=_logs_since,
        )
        return result.passed


class CleanExportStageAdapter:
    """``stage_export`` port that keeps clean export off the event loop."""

    def __init__(
        self,
        layout: HostStateLayout,
        *,
        server_id: str,
        server_root: str | Path,
        lockfile: LockfileV21 | None,
        loop: asyncio.AbstractEventLoop,
        export_service: CleanExportService | None = None,
        panel_properties: Mapping[str, str] | None = None,
        jvm_args: str | None = None,
        lec_root: str | Path | None = None,
        secret_vault: ServerSecretVault | None = None,
        secrets: Mapping[str, str] | None = None,
    ) -> None:
        self._layout = layout
        self._server_id = server_id
        self._server_root = Path(server_root)
        self._lockfile = lockfile
        self._loop = loop
        self._loop_thread_id = threading.get_ident()
        self._service = export_service or CleanExportService(layout)
        self._panel_properties = (
            dict(panel_properties) if panel_properties is not None else None
        )
        self._jvm_args = jvm_args
        self._lec_root = Path(lec_root) if lec_root is not None else None
        self._secret_vault = secret_vault or ServerSecretVault(layout)
        self._secrets = dict(secrets) if secrets is not None else None

    def _resolve_secrets(self) -> dict[str, str]:
        if self._secrets is not None:
            return dict(self._secrets)
        if self._secret_vault is not None:
            return self._secret_vault.load_server_secrets(self._server_id)
        return {}

    async def __call__(
        self,
        staging: Path,
        commit_sha: str,
        *,
        export_id: str,
        fencing_verifier: Callable[[], None],
    ) -> CleanExportResult:
        return await asyncio.to_thread(
            self._stage_sync,
            Path(staging),
            commit_sha,
            export_id,
            fencing_verifier,
        )

    def assert_no_unresolved_secrets(
        self,
        server_id: str,
        server_root: str | Path,
        commit_sha: str,
    ) -> None:
        """M-5: fail before quiesce when the committed tree has placeholders."""
        _assert_off_loop(self._loop_thread_id, "CleanExportStageAdapter")
        self._service.assert_no_unresolved_secrets(
            server_id, server_root, commit_sha, secrets=self._resolve_secrets()
        )

    def _stage_sync(
        self,
        staging: Path,
        commit_sha: str,
        export_id: str,
        fencing_verifier: Callable[[], None],
    ) -> CleanExportResult:
        _assert_off_loop(self._loop_thread_id, "CleanExportStageAdapter")
        effective_lockfile = self._lockfile
        # Re-read the lockfile from the target commit so post-merge Advanced
        # upgrades always materialize the upgraded lockfile rather than a stale
        # pre-upgrade snapshot captured before the merge. Fail closed whenever
        # commit_sha is explicitly provided and repo.git exists so an upgrade
        # can never silently fall back to an older server JAR on disk.
        if commit_sha:
            from app.modules.versioning.domain.lockfile import parse_lockfile
            from app.modules.versioning.infrastructure.git_repository import LOCKFILE_RELPATH
            from app.modules.versioning.infrastructure.git_runner import GitRunner

            repo_base = self._layout.repo_dir(self._server_id)
            repo_git = repo_base / "repo.git"
            config_path = repo_base / "gitconfig"
            if repo_git.exists():
                runner = GitRunner(repo_path=repo_git, config_path=config_path)
                git_out = runner.run(
                    "show",
                    f"{commit_sha}:{LOCKFILE_RELPATH}",
                    check=False,
                )
                if git_out.returncode != 0 or not git_out.stdout.strip():
                    stderr = (git_out.stderr or "").strip()
                    raise ValidationError(
                        f"Failed to read {LOCKFILE_RELPATH} from commit {commit_sha[:12]}"
                        + (f": {stderr[:200]}" if stderr else ""),
                        field="lockfile",
                    )
                raw_lock = (
                    git_out.stdout.encode("utf-8")
                    if isinstance(git_out.stdout, str)
                    else git_out.stdout
                )
                effective_lockfile = parse_lockfile(raw_lock)
        elif effective_lockfile is None:
            from app.modules.versioning.application.lockfile_service import LockfileService

            effective_lockfile = LockfileService(self._layout).read(self._server_id)
        if effective_lockfile is None:
            raise ValidationError(
                "Clean export requires an authoritative server lockfile",
                field="lockfile",
            )
        panel_properties = self._panel_properties
        if panel_properties is None:
            panel_properties = _read_panel_properties(self._server_root)
        jvm_args = self._jvm_args
        if jvm_args is None:
            jvm_args = _read_jvm_args(self._server_root)
        lec_root = self._lec_root
        if lec_root is None and effective_lockfile.lec is not None:
            lec_root = self._layout.lec / effective_lockfile.lec.key
        request = CleanExportRequest(
            server_id=self._server_id,
            server_root=self._server_root,
            commit_sha=commit_sha,
            destination=staging,
            lockfile=effective_lockfile,
            panel_properties=panel_properties,
            jvm_args=jvm_args,
            secrets=self._resolve_secrets(),
            lec_root=lec_root,
            export_id=export_id,
        )
        return self._service.export(request, fencing_verifier=fencing_verifier)


def _read_panel_properties(server_root: Path) -> dict[str, str]:
    """Return only Class-D panel-owned keys from ``server.properties``."""
    path = server_root / "server.properties"
    if path.is_symlink():
        raise ValidationError("server.properties must not be a symlink", field="path")
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ValidationError(
            f"Unable to read server.properties: {exc}", field="path"
        ) from exc
    props: dict[str, str] = {}
    for raw_line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw_line.strip()
        if not line or line.startswith(("#", "!")):
            continue
        if "=" not in line:
            raise ValidationError(
                "server.properties contains a line that is not key=value",
                field="path",
            )
        key, value = line.split("=", 1)
        key = key.strip()
        if key in CLASS_D_PANEL_KEYS or key.startswith("management-server-"):
            props[key] = value.strip()
    return props


def _read_jvm_args(server_root: Path) -> str:
    path = server_root / "user_jvm_args.txt"
    if path.is_symlink():
        raise ValidationError("user_jvm_args.txt must not be a symlink", field="path")
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except OSError as exc:
        raise ValidationError(
            f"Unable to read user_jvm_args.txt: {exc}", field="path"
        ) from exc


def _default_docker_command(args: list[str], timeout: float) -> str:
    completed = subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"docker {' '.join(args[:2])} failed: "
            f"{(completed.stderr or completed.stdout).strip()[:256]}"
        )
    return completed.stdout


__all__ = [
    "CleanExportStageAdapter",
    "DockerServerRuntimeAdapter",
    "require_docker_provider",
]
