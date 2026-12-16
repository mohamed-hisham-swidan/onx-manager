from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from functools import wraps
from typing import Any
from weakref import WeakValueDictionary

from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.command_bus import Command, CommandHandler, CommandResult
from app.core.config import (
    ConfigFactory,
    get_active_panel_bind,
    local_panel_ingress_target,
    panel_ingress_target,
)
from app.core.event_bus import DomainEvent, EventBus, EventHandler
from app.core.exceptions import ConflictError, InvalidValueError, NotFoundError, ValidationError
from app.core.idempotency import IdempotencyKey
from app.core.identity import IDENTITY
from app.core.local_auth import require_password_configured_for_exposure
from app.core.persistence.unit_of_work import UnitOfWork
from app.modules.auth.domain.aggregate import AccessMode
from app.modules.auth.infrastructure.repository import SQLSystemStateRepository
from app.modules.exposure.domain.aggregate import (
    DENY_LIST_PORTS,
    HostPlayitAgent,
    PanelExposure,
    ServerExposure,
    ServerExposureTarget,
    _coerce_protocol,
    _coerce_service_type,
)
from app.modules.exposure.domain.exceptions import (
    ClaimActiveError,
    InvalidServiceTypeError,
    MethodProtocolIncompatibleError,
    NoTargetsError,
    PortAlreadyRegisteredError,
    UnregisteredPortError,
    WarningNotAcknowledgedError,
)
from app.modules.exposure.domain.repository import (
    HostAgentRepository,
    PanelExposureRepository,
    ServerExposureRepository,
)
from app.modules.exposure.domain.value_objects import (
    AgentProcessStatus,
    DesiredState,
    ExposureMethod,
    ExposureStatus,
    PanelExposureMethod,
    ServiceType,
    TargetProtocol,
    aggregate_precedence,
    exposure_status_to_process_status,
)
from app.modules.exposure.infrastructure.cloudflare import (
    CloudflareApiError,
    CloudflareAuthError,
    CloudflareClient,
)
from app.modules.exposure.infrastructure.cloudflared import (
    CloudflaredSupervisor,
    get_cloudflared_supervisor,
    get_server_cloudflared_supervisor,
    stop_server_cloudflared_supervisors,
)
from app.modules.exposure.infrastructure.models import ServerRegisteredPortModel
from app.modules.exposure.infrastructure.playit_agent import (
    PlayitClaimGenerationError,
    generate_playit_claim_code,
    get_playit_supervisor,
)
from app.modules.exposure.infrastructure.playit_api import (
    PlayitAllocationFullError,
    PlayitApiClient,
    PlayitApiError,
    PlayitAuthError,
    PlayitInventoryDto,
    PlayitTunnelDto,
)
from app.modules.exposure.infrastructure.repository import (
    SQLHostAgentRepository,
    SQLPanelExposureRepository,
    SQLServerExposureRepository,
    SQLServerRegisteredPortRepository,
)
from app.modules.exposure.infrastructure.upnp import AsyncUPnPService
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import ServerId
from app.modules.storage.encryption import build_backup_encryption

CLAIM_TTL_MINUTES = 10
logger = logging.getLogger(f"{IDENTITY.logger_prefix_new}.exposure")


async def compute_desired_agent_running(session: AsyncSession) -> bool:
    """Authoritative computation of host playit agent desired running state."""
    from sqlalchemy import select as _select

    from app.modules.server.infrastructure.models import ServerModel

    server_repo = SQLServerExposureRepository(session)
    panel_repo = SQLPanelExposureRepository(session)

    playit_servers = await server_repo.list_playit_enabled()
    if playit_servers:
        candidate_ids = {exp.server_id for exp in playit_servers}
        existing_rows = await session.execute(
            _select(ServerModel.id).where(ServerModel.id.in_(candidate_ids))
        )
        existing_ids = set(existing_rows.scalars().all())
        playit_servers = [exp for exp in playit_servers if exp.server_id in existing_ids]
    panel = await panel_repo.get()

    panel_playit_enabled = (
        panel.method == PanelExposureMethod.PLAYIT_HTTP
        and panel.desired_state == DesiredState.ENABLED
    )
    return len(playit_servers) > 0 or panel_playit_enabled


TEARDOWN_PENDING = "EXPOSURE_TEARDOWN_PENDING"

PENDING_START_CODE = "PENDING_START"


def _pending_start_message(branch_name: str) -> str:
    scope = f"branch '{branch_name}'" if branch_name and branch_name != "main" else "this server"
    return f"Saved — tunnel will activate automatically when {scope} starts."


def _is_runtime_up(ctx_info: dict[str, Any]) -> bool:
    return str(ctx_info.get("branch_runtime_status") or "").strip().lower() in (
        "running",
        "starting",
    )


def _is_pending_start(exposure: ServerExposure) -> bool:
    return exposure.aggregate_status == ExposureStatus.PENDING_START or any(
        t.error_code == PENDING_START_CODE for t in exposure.targets
    )


class _RouteLock(asyncio.Lock):
    def __init__(self):
        super().__init__()
        self.generations: dict[str, int] = {}

    @contextlib.asynccontextmanager
    async def suspended(self):
        self.release()
        try:
            yield
        finally:
            await self.acquire()


_SERVER_ROUTE_LOCKS: WeakValueDictionary[str, _RouteLock] = WeakValueDictionary()


def _server_route_lock(server_id: str) -> _RouteLock:
    lock = _SERVER_ROUTE_LOCKS.get(server_id)
    if lock is None:
        lock = _RouteLock()
        _SERVER_ROUTE_LOCKS[server_id] = lock
    return lock


def _panel_exposure_lock() -> _RouteLock:
    return _server_route_lock("@panel")


def _inventory_lock() -> _RouteLock:
    return _server_route_lock("@playit-inventory")


def _invalidate_route(route):
    work = _RouteWork(route)
    work.lock.generations[route.id] = work.generation + 1


def _invalidate_provider_work():
    for lock in list(_SERVER_ROUTE_LOCKS.values()):
        for key in lock.generations:
            lock.generations[key] += 1


class _SupersededError(Exception):
    pass


class _RouteWork:
    def __init__(self, route: ServerExposure | PanelExposure):
        self.route = route
        self.lock = (_server_route_lock(route.server_id) if isinstance(route, ServerExposure)
                     else _panel_exposure_lock())
        self.generation = self.lock.generations.setdefault(route.id, 0)
        self.method = route.method
        self.desired = route.desired_state

    async def current(self) -> bool:
        route = self.route
        async with UnitOfWork() as uow:
            if isinstance(route, ServerExposure):
                live = await SQLServerExposureRepository(uow.session).get(
                    route.server_id, branch_name=route.branch_name
                )
            else:
                live = await SQLPanelExposureRepository(uow.session).get()
        return (
            live is not None and live.id == route.id and live.method == self.method
            and live.desired_state == self.desired
            and self.lock.generations.get(route.id, 0) == self.generation
            and not (isinstance(live, ServerExposure) and self.desired == DesiredState.ENABLED
                     and live.aggregate_status == ExposureStatus.PENDING_START)
        )

    def guard(self, action):
        async def run():
            async with self.lock:
                if await self.current():
                    with contextlib.suppress(_SupersededError):
                        await action()
        return run


_rollback: ContextVar[list[tuple[Any, tuple[Any, ...], dict[str, Any]]] | None] = ContextVar(
    "route_rollback", default=None
)


def _undo_on_supersession(callback, *args, **kwargs):
    if (stack := _rollback.get()) is not None:
        stack.append((callback, args, kwargs))


@contextlib.asynccontextmanager
async def _provider_io(route):
    """Yield the transition lock during network I/O, never during publication."""
    work = _RouteWork(route)
    rollbacks: list[tuple[Any, tuple[Any, ...], dict[str, Any]]] = []
    token = _rollback.set(rollbacks)
    try:
        async with work.lock.suspended():
            yield
    finally:
        _rollback.reset(token)
        if not await work.current():
            for callback, args, kwargs in reversed(rollbacks):
                try:
                    await callback(*args, **kwargs)
                except Exception:
                    logger.warning(
                        "Failed to roll back superseded provider resource",
                        exc_info=True,
                    )
            raise _SupersededError


@contextlib.asynccontextmanager
async def _credential_transition():
    async with contextlib.AsyncExitStack() as stack:
        await stack.enter_async_context(_panel_exposure_lock())
        for key, lock in sorted(list(_SERVER_ROUTE_LOCKS.items())):
            if not key.startswith("@"):
                await stack.enter_async_context(lock)
        await stack.enter_async_context(_playit_supervisor_lock())
        yield


def _serialized_panel_route(handler):
    @wraps(handler)
    async def run(self, command):
        async with _panel_exposure_lock():
            return await handler(self, command)

    return run


def _serialized_server_route(handler):
    @wraps(handler)
    async def run(self, command):
        async with _server_route_lock(command.server_id):
            return await handler(self, command)

    return run


_PLAYIT_SUPERVISOR_LOCK_STATE: dict[str, Any] = {}


def _playit_supervisor_lock() -> asyncio.Lock:
    """Return the shared lock guarding playit supervisor start/stop transitions.

    The lock is scoped to the running event loop because handlers and tests
    may run on successive loops within one process.
    """
    try:
        loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    lock = _PLAYIT_SUPERVISOR_LOCK_STATE.get("lock")
    if lock is None or _PLAYIT_SUPERVISOR_LOCK_STATE.get("loop") is not loop:
        lock = asyncio.Lock()
        _PLAYIT_SUPERVISOR_LOCK_STATE["lock"] = lock
        _PLAYIT_SUPERVISOR_LOCK_STATE["loop"] = loop
    return lock


def _playit_port_type_matches(route_port_type: Any, expected_protocol: Any) -> bool:
    """Match a remote tunnel port type against a target protocol defensively."""
    route = str(route_port_type or "").strip().lower()
    expected = str(getattr(expected_protocol, "value", expected_protocol) or "").strip().lower()
    if not route or not expected:
        return False
    if route in {"both", "any", "*", "tcp/udp", "udp/tcp"}:
        return True
    tokens = {token for token in re.split(r"[^a-z]+", route) if token}
    if "both" in tokens:
        return True
    return expected in tokens


async def _start_playit_supervisor_shared(
    *args: Any,
    expected_ciphertext: bytes | None = None,
    **kwargs: Any,
) -> None:
    async with _playit_supervisor_lock():
        if expected_ciphertext is not None:
            async with UnitOfWork() as fresh:
                live = await SQLHostAgentRepository(fresh.session).get()
                if live.secret_ciphertext != expected_ciphertext or not (
                    await compute_desired_agent_running(fresh.session)
                ):
                    return
        await get_playit_supervisor().start(*args, **kwargs)





async def _stop_playit_supervisor_if_idle(*, force: bool = False) -> bool:
    """Stop the shared playit supervisor only when no target still needs it.

    The desired-running check is repeated under the shared supervisor lock so
    a stop queued by one server cannot kill the daemon immediately after
    another server or the panel has started it.
    """
    async with _playit_supervisor_lock():
        supervisor = get_playit_supervisor()
        try:
            running = bool(supervisor.is_running)
        except Exception:
            running = False
        if not force and not running:
            return False
        if not force:
            try:
                async with UnitOfWork() as uow:
                    desired_running = await compute_desired_agent_running(uow.session)
            except Exception:
                logger.warning(
                    "Could not recompute playit desired state before stopping supervisor",
                    exc_info=True,
                )
                return False
            if desired_running:
                return False
        await supervisor.stop()
        return True


_POST_COMMIT_INLINE_TIMEOUT_SECONDS = 2.0
_BACKGROUND_POST_COMMIT_TASKS: set[asyncio.Task[Any]] = set()


def _post_commit_error_code(exc: BaseException) -> str:
    for attr in ("code", "error_code"):
        value = getattr(exc, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    if "playit" in f"{type(exc).__name__} {exc}".lower():
        return "PLAYIT_SYNC_FAILED"
    return "EXPOSURE_SYNC_FAILED"


def _make_server_post_commit_failure_handler(exposure: ServerExposure):
    async def _persist_failure(exc: BaseException) -> None:
        code = _post_commit_error_code(exc)
        message = str(exc) or type(exc).__name__
        for target in exposure.targets:
            if target.status == ExposureStatus.DISABLED:
                continue
            with contextlib.suppress(InvalidValueError):
                target.mark_error(code=code, message=message)
        _fold_aggregate(exposure)
        async with UnitOfWork() as post_uow:
            await SQLServerExposureRepository(post_uow.session).save(exposure)
            await post_uow.commit()

    return _persist_failure


def _make_panel_post_commit_failure_handler(panel: PanelExposure):
    async def _persist_failure(exc: BaseException) -> None:
        if panel.desired_state == DesiredState.DISABLED:
            return
        panel.set_status(ExposureStatus.ERROR)
        panel.set_error(_post_commit_error_code(exc), str(exc) or type(exc).__name__)
        async with UnitOfWork() as post_uow:
            await SQLPanelExposureRepository(post_uow.session).save(panel)
            await post_uow.commit()

    return _persist_failure


async def _run_post_commit_guarded(actions, persist_failure, work=None) -> None:
    try:
        for action in actions:
            await action()
    except _SupersededError:
        return
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.exception("Post-commit exposure action failed")
        if persist_failure is not None and (work is None or await work.current()):
            try:
                await persist_failure(exc)
            except Exception:
                logger.exception("Failed to persist post-commit exposure failure")


async def _execute_post_commit(actions, *, route=None, persist_failure=None) -> None:
    """Run provider actions under the same transition lock, even after the inline wait."""
    work = _RouteWork(route) if route is not None else None
    if work:
        work.generation += 1
        work.lock.generations[route.id] = work.generation
    actions = list(actions)
    if not actions:
        return

    async def run():
        await _run_post_commit_guarded(actions, persist_failure, work)

    async with work.lock.suspended() if work else contextlib.nullcontext():
        task = asyncio.create_task(work.guard(run)() if work else run())
        done, _pending = await asyncio.wait(
            {task}, timeout=_POST_COMMIT_INLINE_TIMEOUT_SECONDS
        )
    if task in done:
        return
    _BACKGROUND_POST_COMMIT_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_POST_COMMIT_TASKS.discard)
    logger.warning(
        "Post-commit exposure action exceeded %.1fs inline wait; continuing in background",
        _POST_COMMIT_INLINE_TIMEOUT_SECONDS,
    )


def _allocated_target_port(ctx: dict, target: ServerExposureTarget) -> int | None:
    if target.service_type == ServiceType.JAVA:
        return ctx["game_port"]
    if not ctx["is_branch"]:
        return target.local_port
    ports = ctx.get("allocated_port_set") or {}
    return ports.get("plugin_ports", {}).get(target.service_type.value)


def _bind_branch_targets(exposure: ServerExposure, ctx: dict) -> None:
    for target in exposure.targets:
        port = _allocated_target_port(ctx, target)
        if port is None:
            raise UnregisteredPortError("Service has no allocated branch port")
        exposure.validate_target_port(
            local_port=port,
            server_port=ctx["game_port"],
            service_type=target.service_type,
            registered_port=port if target.service_type != ServiceType.JAVA else None,
        )
        if target.local_port != port:
            target.set_local_port(port)


def _ensure_java_target(exposure: ServerExposure, server_port: int) -> None:
    if any(t.service_type == ServiceType.JAVA for t in exposure.targets):
        return
    if not exposure.targets:
        exposure.enable(server_port=server_port, target_id=str(uuid.uuid4().hex))
        return
    exposure.create_target(
        local_port=server_port,
        server_port=server_port,
        target_id=str(uuid.uuid4().hex),
        service_type=ServiceType.JAVA,
        protocol=TargetProtocol.TCP,
    )


def _managed_target_name(target: ServerExposureTarget) -> str:
    return f"{IDENTITY.temp_prefix_new}route-{target.id}"


_MANAGED_PLAYIT_NAME_RE = re.compile(
    r"^(?:onx-route-|onx-panel-|onx-[0-9a-f]{6}(?:-|$)|mcs-(?:[0-9a-f]{6}-|minecraft-))"
)


def _is_managed_playit_name(name: str | None) -> bool:
    return bool(name and _MANAGED_PLAYIT_NAME_RE.match(name))


def _client_supports_list_inventory(client: PlayitApiClient) -> bool:
    """True when the combined list endpoint can be used safely.

    When rundata is replaced by a test double the list endpoint is not
    doubled either, and attempting it would perform a real network call;
    the rundata collections alone already cover the agent in that case.
    """
    import inspect
    import types

    if not callable(getattr(client, "list_agent_inventory", None)):
        return False
    rundata_attr = inspect.getattr_static(type(client), "get_rundata", None)
    return isinstance(rundata_attr, types.FunctionType)


async def _fetch_playit_inventory(
    client: PlayitApiClient, secret: str, *, include_list: bool = False
) -> PlayitInventoryDto:
    """Fetch the tunnel inventory visible to one agent.

    With ``include_list`` the combined allocated + pending + account-list
    union is used when the client supports it; otherwise the inventory is
    synthesized from rundata, whose tunnel and pending collections
    already cover this agent.
    """
    if include_list and _client_supports_list_inventory(client):
        return await client.list_agent_inventory(secret)  # type: ignore[attr-defined]
    rundata = await client.get_rundata(secret)  # type: ignore[attr-defined]
    tunnels = [*list(rundata.tunnels), *list(getattr(rundata, "pending", []) or [])]
    return PlayitInventoryDto(agent_id=rundata.agent_id, tunnels=tunnels)


def _alloc_counts_suffix(inventory: PlayitInventoryDto | None, protocol: str) -> str:
    if inventory is None:
        return ""
    alloc = inventory.udp_alloc if str(protocol).lower() == "udp" else inventory.tcp_alloc
    if alloc is None:
        return ""
    label = "udp" if str(protocol).lower() == "udp" else "tcp"
    return (
        f" PlayIt {label} allocation claimed {alloc.claimed} of {alloc.allowed}"
        f" allowed (desired {alloc.desired})."
    )


def _allocation_shows_room(inventory: Any, protocol: str) -> bool | None:
    """True when counters show spare capacity, False when full, None when unknown."""
    if inventory is None:
        return None
    alloc = inventory.udp_alloc if str(protocol).lower() == "udp" else inventory.tcp_alloc
    if alloc is None or not getattr(alloc, "allowed", 0):
        return None
    return bool(alloc.claimed < alloc.allowed)


def _redact_secret_text(text: str, secret: str | None) -> str:
    redacted = text or ""
    for candidate in {secret or "", (secret or "").strip()}:
        if candidate:
            redacted = redacted.replace(candidate, "***")
    return redacted


def _sweep_failure_reasons(sweep_result: Any) -> list[str]:
    if not isinstance(sweep_result, dict):
        return []
    reasons = sweep_result.get("failures") or sweep_result.get("failure_reasons") or []
    if not isinstance(reasons, list):
        return []
    return [str(item) for item in reasons if str(item).strip()]


def _sweep_failed_count(sweep_result: Any) -> int:
    if not isinstance(sweep_result, dict):
        return 0
    for key in ("remote_tunnels_failed", "failed_count"):
        value = sweep_result.get(key)
        if isinstance(value, int) and value > 0:
            return value
    return len(_sweep_failure_reasons(sweep_result))


def _sweep_failure_suffix(sweep_result: Any) -> str:
    """Compact user-facing summary of stale-tunnel cleanup failures."""
    failed = _sweep_failed_count(sweep_result)
    reasons = _sweep_failure_reasons(sweep_result)
    if not failed and not reasons:
        return ""
    detail = "; ".join(reasons[:5]) if reasons else "delete failed"
    count = failed or len(reasons)
    return f" Stale-tunnel cleanup failed for {count} tunnel(s): {detail}."


def _delete_failure_reason(
    exc: BaseException | None, client: Any, tunnel_id: str, secret: str | None
) -> str:
    """Build a compact sanitized delete-failure reason without credentials."""
    if exc is not None:
        status_code = getattr(exc, "status_code", None)
        code = str(
            getattr(exc, "provider_code", "") or getattr(exc, "provider_type", "") or ""
        ).strip()
        if status_code is not None or code:
            status_label = f"HTTP {status_code}" if status_code is not None else "HTTP ?"
            base = f"{status_label} {code}".strip() if code else status_label
            message = _redact_secret_text(str(exc).strip(), secret)
            if message and code and code.lower() not in message.lower():
                base = f"{base}: {message[:160]}"
            elif message and status_code is not None and f"HTTP {status_code}" not in message:
                base = f"{status_label}: {message[:180]}"
            return _redact_secret_text(f"{tunnel_id}: {base}"[:260], secret)
        base = _redact_secret_text(str(exc).strip()[:180], secret) or type(exc).__name__
        return f"{tunnel_id}: {base}"
    last_error = _redact_secret_text(str(getattr(client, "last_delete_error", "") or ""), secret)
    if last_error.strip():
        return f"{tunnel_id}: {last_error.strip()}"[:260]
    return f"{tunnel_id}: delete failed"


async def _delete_playit_tunnel_ids(
    client: PlayitApiClient, secret: str, tunnel_ids: list[str]
) -> bool:
    """Delete every given tunnel id; True only when every delete succeeded."""
    all_deleted = True
    for tunnel_id in tunnel_ids:
        if not tunnel_id:
            continue
        try:
            deleted = await client.delete_tunnel(secret, tunnel_id)
        except Exception:
            deleted = False
        if not deleted:
            all_deleted = False
    return all_deleted


def _forward_host(value: str) -> str:
    host = value.strip().lower()
    if re.fullmatch(r"[0-9.]+", host):
        try:
            address = ipaddress.IPv4Address(host)
        except ValueError as exc:
            raise ValidationError("Invalid IPv4 address") from exc
        if not address.is_global or address.is_multicast:
            raise ValidationError("Enter a public IPv4 address")
    elif len(host) > 253 or not re.fullmatch(
        r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host
    ):
        raise ValidationError("Enter a public IPv4 address or domain")
    return host


def _manual_java_host(exposure: ServerExposure) -> str | None:
    # An explicit root label distinguishes a manual host from legacy UPnP
    # configurations with an omitted (NULL) DNS prefix.
    if exposure.method == ExposureMethod.PORT_FORWARD and exposure.subdomain_prefix == "":
        return exposure.base_domain
    return None


async def _activate_forward(
    exposure: ServerExposure, target: ServerExposureTarget, external_port: int | None = None
) -> None:
    port = external_port or _extract_target_external_port(target)
    alias = None
    if target.service_type == ServiceType.JAVA:
        host = _manual_java_host(exposure)
        if host:
            target.mark_active(f"{host}:{port}")
            return
        if exposure.subdomain_prefix and exposure.base_domain:
            alias = f"{exposure.subdomain_prefix}.{exposure.base_domain}"
    await _attempt_server_upnp_mapping(
        exposure.server_id, target, external_port=port, subdomain_host=alias
    )


async def _attempt_server_upnp_mapping(
    _server_id: str,
    target: ServerExposureTarget,
    *,
    external_port: int | None = None,
    subdomain_host: str | None = None,
) -> None:
    upnp = AsyncUPnPService()
    req_ext = external_port if external_port is not None else target.local_port
    result = await upnp.attempt_mapping(
        internal_port=target.local_port,
        requested_external_port=req_ext,
        description=_managed_target_name(target),
        protocol=target.protocol.value.upper(),
    )
    if result.success:
        mapped_port = result.external_port or req_ext
        _undo_on_supersession(
            upnp.delete_mapping, mapped_port, protocol=target.protocol.value.upper(),
            owner=_managed_target_name(target), internal_port=target.local_port,
        )
        addr = (
            f"{subdomain_host}:{mapped_port}"
            if subdomain_host
            else f"{result.external_ip}:{mapped_port}"
        )
        target.mark_active(addr)
    else:
        target.mark_error(code=result.error_code, message=result.error_message)


def _exposure_supervisor_key(server_id: str, branch_name: str = "main") -> str:
    b = (branch_name or "main").strip() or "main"
    return server_id if b == "main" else f"{server_id}:{b}"


async def resolve_server_branch_exposure_context(
    session: AsyncSession,
    server: Any,
    branch_name: str | None,
) -> dict[str, Any]:
    """Resolve isolated game port & runtime state for a server or branch."""
    from sqlalchemy import select as _select

    from app.modules.versioning.infrastructure.models import (
        ServerBranchModel,
        ServerRuntimeModel,
    )

    eff = (branch_name or "main").strip() or "main"
    raw_mode = getattr(server, "mode", "simple")
    mode_val = getattr(raw_mode, "value", raw_mode)
    if eff == "main" or mode_val != "advanced":
        return {
            "branch_name": "main",
            "is_branch": False,
            "game_port": server.properties.port.value,
            "branch_runtime_status": server.status.value.lower(),
            "allocated_port_set": None,
            "container_id": server.runtime.external_id if server.runtime else None,
        }

    br_res = await session.execute(
        _select(ServerBranchModel).where(
            ServerBranchModel.server_id == str(server.id),
            ServerBranchModel.name == eff,
        )
    )
    br_row = br_res.scalars().first()
    if br_row is None:
        # Check Git branches directly if DB row hasn't synced yet.
        root_path = getattr(getattr(server, "deployment", None), "root_path", None)
        if root_path:
            from app.core.host_state import resolve_host_state_layout
            from app.modules.versioning.infrastructure.git_branches import GitBranchService

            git_info = GitBranchService(resolve_host_state_layout()).get_branch(
                str(server.id), root_path, eff
            )
            if git_info is None:
                raise NotFoundError(f"Branch '{eff}' not found on server '{server.id}'")
        else:
            raise NotFoundError(f"Branch '{eff}' not found on server '{server.id}'")

    rt_res = await session.execute(
        _select(ServerRuntimeModel)
        .where(
            ServerRuntimeModel.server_id == str(server.id),
            ServerRuntimeModel.branch_name == eff,
            ServerRuntimeModel.status.in_(("starting", "running", "stopped")),
        )
        .order_by(ServerRuntimeModel.started_at.desc())
    )
    rt_row = rt_res.scalars().first()

    port_set_dict = None
    if rt_row is not None and isinstance(getattr(rt_row, "port_set_json", None), dict):
        port_set_dict = dict(rt_row.port_set_json)
    elif br_row is not None and isinstance(getattr(br_row, "port_set_json", None), dict):
        port_set_dict = dict(br_row.port_set_json)

    game_port = None
    if isinstance(port_set_dict, dict) and port_set_dict.get("game_port") is not None:
        game_port = int(port_set_dict["game_port"])

    rt_status = rt_row.status if rt_row is not None else "unprovisioned"

    return {
        "branch_name": eff,
        "is_branch": True,
        "game_port": game_port,
        "branch_runtime_status": rt_status,
        "allocated_port_set": port_set_dict,
        "container_id": rt_row.container_id if rt_row is not None else None,
        "runtime_id": rt_row.id if rt_row is not None else None,
    }


async def _delete_owned_playit_route(
    agent: HostPlayitAgent,
    *,
    owner: str | None = None,
    tunnel_id: str | None = None,
    owner_names: set[str] | None = None,
    match_prefix: str | None = None,
    client: PlayitApiClient | None = None,
    secret: str | None = None,
) -> bool:
    """Delete every tunnel owned by this route across allocated + pending.

    Matches by stored tunnel id and/or owner name (union), deletes all
    matches including duplicates, then re-verifies via a fresh inventory
    that no matching tunnel remains.
    """
    if secret is None:
        if not agent.secret_ciphertext:
            return tunnel_id is None
        secret = _panel_encryption().decrypt(agent.secret_ciphertext).decode("utf-8")
    api_client = client or PlayitApiClient()

    def _matches(route: PlayitTunnelDto) -> bool:
        if not route.id:
            return False
        if tunnel_id and route.id == tunnel_id:
            return True
        if owner and route.name == owner:
            return True
        if owner_names and route.name in owner_names:
            return True
        return bool(match_prefix and route.name.startswith(match_prefix))

    inventory = await _fetch_playit_inventory(api_client, secret)
    matches = [route for route in inventory.tunnels if _matches(route)]
    if not matches:
        return True
    if not await _delete_playit_tunnel_ids(
        api_client, secret, [route.id for route in matches]
    ):
        return False
    # Rundata may lag a confirmed delete. Retry reads only, never replay the delete.
    for delay in (0, 0.3, 0.7, 1.2):
        if delay:
            await asyncio.sleep(delay)
        try:
            refreshed = await _fetch_playit_inventory(api_client, secret)
        except PlayitApiError as exc:
            if not exc.transient_read_failure:
                raise
            continue
        if not any(_matches(route) for route in refreshed.tunnels):
            return True
    return False


async def _detach_target(
    method: ExposureMethod, target: ServerExposureTarget, agent: HostPlayitAgent
) -> bool:
    owner = _managed_target_name(target)
    if method == ExposureMethod.PORT_FORWARD and target.public_address:
        return await AsyncUPnPService().delete_mapping(
            _extract_target_external_port(target),
            protocol=target.protocol.value.upper(),
            owner=owner,
            internal_port=target.local_port,
        )
    if method == ExposureMethod.PLAYIT:
        return await _delete_owned_playit_route(
            agent, owner=owner, tunnel_id=target.playit_tunnel_id
        )
    return True


async def _detach_target_best_effort(
    method: ExposureMethod, target: ServerExposureTarget, agent: HostPlayitAgent
) -> None:
    """Best-effort remote detach before a target row is discarded.

    The broadened orphan sweep remains as backstop for any tunnel whose
    deletion could not be confirmed here.
    """
    try:
        detached = await _detach_target(method, target, agent)
    except Exception:
        detached = False
    if not detached:
        logger.warning(
            "Remote detach unconfirmed for stale target %s; orphan sweep will retry", target.id
        )


async def _detach_panel_provider(uow: UnitOfWork, panel: PanelExposure) -> bool:
    try:
        if (
            panel.method == PanelExposureMethod.PORT_FORWARD
            and panel.external_port
            and panel.upnp_last_result == "SUCCEEDED"
        ):
            return await AsyncUPnPService().delete_mapping(
                panel.external_port, owner="ONX-Manager-Panel"
            )
        if panel.method == PanelExposureMethod.PLAYIT_HTTP:
            return await _delete_owned_playit_route(
                await SQLHostAgentRepository(uow.session).get(),
                owner=f"{IDENTITY.temp_prefix_new}panel-{panel.id}",
                tunnel_id=panel.playit_tunnel_id,
                match_prefix=f"{IDENTITY.temp_prefix_new}panel-",
            )
    except Exception:
        return False
    return True


async def _disable_server_route(
    server_id: str, branch_name: str, *, event_bus: EventBus | None, defer: bool = False
) -> ServerExposure | None:
    """Retain provider retry identity until removal is confirmed."""
    async with UnitOfWork(event_bus) as uow:
        repo = SQLServerExposureRepository(uow.session)
        exposure = await repo.get(server_id, branch_name=branch_name)
        if exposure is None:
            return None
        if exposure.desired_state == DesiredState.DISABLED:
            targets = [t for t in exposure.targets if t.error_code == TEARDOWN_PENDING]
            if not targets:
                if exposure.method != ExposureMethod.CLOUDFLARE_TCP or not (
                    get_server_cloudflared_supervisor(
                        _exposure_supervisor_key(server_id, branch_name)
                    ).is_running
                ):
                    return exposure
                targets = exposure.targets
                for target in targets:
                    target.set_error(TEARDOWN_PENDING, "Managed tunnel stop is not confirmed.")
        else:
            _invalidate_route(exposure)
            if not defer:
                exposure.disable()
            targets = exposure.targets
            for target in targets:
                target.set_error(TEARDOWN_PENDING, "Managed route removal is not yet confirmed.")
            await repo.save(exposure)
            for event in exposure.collect_events():
                uow.add_event(event)
        agent = await SQLHostAgentRepository(uow.session).get()
        await uow.commit()

    detached = False
    if exposure.method == ExposureMethod.CLOUDFLARE_TCP:
        try:
            await get_server_cloudflared_supervisor(
                _exposure_supervisor_key(server_id, branch_name)
            ).stop()
            detached = True
        except Exception:
            logger.warning("Could not stop owned tunnel for %s:%s", server_id, branch_name)
            detached = False
    for target in targets:
        if exposure.method != ExposureMethod.CLOUDFLARE_TCP:
            try:
                manual = target.service_type == ServiceType.JAVA and _manual_java_host(exposure)
                detached = bool(manual) or await _detach_target(exposure.method, target, agent)
            except Exception:
                detached = False
        if detached:
            # DNS ingress remains configured when the local connector stops.
            address = target.public_address
            target.mark_disabled()
            if exposure.method == ExposureMethod.CLOUDFLARE_TCP and address:
                target.set_public_address(address)
            if defer and exposure.desired_state == DesiredState.ENABLED:
                target.mark_pending_start(_pending_start_message(branch_name))
        else:
            logger.warning(
                "Exposure teardown pending for %s:%s target %s", server_id, branch_name, target.id
            )

    _fold_aggregate(exposure)
    async with UnitOfWork(event_bus) as uow:
        await SQLServerExposureRepository(uow.session).save(exposure)
        agent_repo = SQLHostAgentRepository(uow.session)
        agent = await agent_repo.get()
        desired_running = await compute_desired_agent_running(uow.session)
        if desired_running != agent.desired_agent_running:
            agent.set_desired_agent_running(desired_running)
            await agent_repo.save(agent)
        await uow.commit()
    if not desired_running:
        await _stop_playit_supervisor_if_idle()
    return exposure


def _require_routes_detached(exposure: ServerExposure | None) -> None:
    if exposure and any(target.error_code == TEARDOWN_PENDING for target in exposure.targets):
        raise ConflictError(
            "Managed provider removal is unconfirmed. Retry disabling the route."
        )


async def routes_detached(server_id: str) -> bool:
    async with UnitOfWork() as uow:
        rows = await SQLServerExposureRepository(uow.session).list_by_server(server_id)
    return all(
        row.desired_state == DesiredState.DISABLED
        and not any(t.error_code == TEARDOWN_PENDING for t in row.targets)
        and (row.method != ExposureMethod.CLOUDFLARE_TCP or not get_server_cloudflared_supervisor(
            _exposure_supervisor_key(server_id, row.branch_name)
        ).is_running)
        for row in rows
    )


async def isolate_server_routes(server_id: str, events: EventBus | None) -> bool:
    async with _server_route_lock(server_id):
        async with UnitOfWork() as uow:
            rows = await SQLServerExposureRepository(uow.session).list_by_server(server_id)
        confirmed = True
        for row in rows:
            try:
                async with asyncio.timeout(30):
                    disabled = await _disable_server_route(
                        server_id, row.branch_name, event_bus=events
                    )
                    _require_routes_detached(disabled)
            except Exception:
                logger.warning("Route removal unconfirmed for server %s", server_id)
                confirmed = False
        return confirmed and await routes_detached(server_id)


async def teardown_server_routes(server_id: str, *, event_bus: EventBus | None = None) -> None:
    """Detach only this server's routes before deleting its runtime or exposure records."""
    async with UnitOfWork() as uow:
        exposures = await SQLServerExposureRepository(uow.session).list_by_server(server_id)
    async with _server_route_lock(server_id):
        for exposure in exposures:
            _require_routes_detached(
                await _disable_server_route(server_id, exposure.branch_name, event_bus=event_bus)
            )


class DeferCrashedExposure(EventHandler):
    async def handle(self, event: DomainEvent) -> None:
        from app.modules.server.domain.events import ServerCrashedEvent

        if not isinstance(event, ServerCrashedEvent):
            return
        sid = event.server_id
        async with _server_route_lock(sid):
            async with UnitOfWork() as uow:
                repo = SQLServerExposureRepository(uow.session)
                exposure = await repo.get(sid, branch_name="main")
                if not exposure or exposure.desired_state != DesiredState.ENABLED:
                    return
                server = await SQLServerRepository(uow.session).get(ServerId(sid))
                if server.status.value != "crashed":
                    return
                if exposure.method == ExposureMethod.PLAYIT:
                    # Retain the owned allocation and public address across restarts.
                    _invalidate_route(exposure)
                    for target in exposure.targets:
                        target.mark_pending_start(_pending_start_message("main"))
                    _fold_aggregate(exposure)
                    await repo.save(exposure)
                    return
            await _disable_server_route(sid, "main", event_bus=None, defer=True)


async def teardown_branch_exposure(
    server_id: str, branch_name: str, *, event_bus: EventBus | None = None
) -> None:
    """Retire the selected branch's route without altering sibling runtime binds."""
    branch = (branch_name or "main").strip() or "main"
    if branch != "main":
        async with _server_route_lock(server_id):
            route = await _disable_server_route(
                server_id, branch, event_bus=event_bus, defer=True
            )
            _require_routes_detached(route)


async def _sync_server_playit_targets(
    _server_id: str,
    exposure: ServerExposure,
    secret_bytes: bytes,
    api_client: PlayitApiClient | None = None,
) -> None:
    """Discover or create real playit.gg tunnels for server exposure targets."""
    secret_hex = secret_bytes.decode("utf-8")
    client = api_client or PlayitApiClient()
    try:
        inventory = await _fetch_playit_inventory(client, secret_hex)
    except Exception:
        for target in exposure.targets:
            target.mark_starting()
            target.set_error("PLAYIT_OBSERVATION_UNAVAILABLE", "Could not inspect owned tunnels.")
        return
    existing_tunnels = inventory.tunnels

    def _alloc_suffix(target: ServerExposureTarget) -> str:
        return _alloc_counts_suffix(inventory, target.protocol.value)

    for target in exposure.targets:
        owner = _managed_target_name(target)
        matches = [
            route
            for route in existing_tunnels
            if route.name == owner
            and route.id
            # Pending entries may not report a local port; the owner name
            # encodes the target id, so a nameless-port match is still exact.
            and (route.local_port == target.local_port or route.local_port == 0)
            and _playit_port_type_matches(route.port_type, target.protocol)
        ]
        if matches:
            # Keep the best match (allocated preferred over pending/disabled)
            # and delete every duplicate so retries never accumulate tunnels.
            ordered = sorted(
                matches, key=lambda route: (route.is_pending or route.is_disabled, route.id)
            )
            matched = ordered[0]
            duplicate_ids = [route.id for route in ordered[1:]]
            if duplicate_ids:
                await _delete_playit_tunnel_ids(client, secret_hex, duplicate_ids)
            target.playit_tunnel_id = matched.id
            if matched.is_pending or matched.is_disabled or matched.alloc_status == "disabled":
                target.mark_starting()
                if matched.disabled_reason == "over-port-limit":
                    target.set_error(
                        "PLAYIT_ALLOCATION_FULL",
                        "playit.gg tunnel allocation limit reached." + _alloc_suffix(target),
                    )
                else:
                    target.set_error(
                        "PLAYIT_TUNNEL_CREATION_PENDING",
                        "Tunnel exists on playit.gg but is not allocated yet."
                        + _alloc_suffix(target),
                    )
            elif matched.display_address:
                target.mark_active(matched.display_address)
            else:
                target.mark_starting()
                target.set_error(
                    "PLAYIT_TUNNEL_CREATION_PENDING",
                    "Tunnel exists on playit.gg but has no public address yet."
                    + _alloc_suffix(target),
                )
            continue
        tunnel_type = {
            ServiceType.JAVA: "minecraft-java",
            ServiceType.BEDROCK: "minecraft-bedrock",
        }.get(target.service_type)

        async def _create_owned_tunnel(
            _owner=owner, _target=target, _tunnel_type=tunnel_type, _secret=secret_hex
        ):
            created = await client.create_tunnel(
                secret=_secret,
                name=_owner,
                local_ip="127.0.0.1",
                local_port=_target.local_port,
                port_type=_target.protocol.value,
                tunnel_type=_tunnel_type,
            )
            if created.id:
                _undo_on_supersession(client.delete_tunnel, _secret, created.id)
            return created

        try:
            new_t = await _create_owned_tunnel()
            if new_t.id:
                target.playit_tunnel_id = new_t.id
            if new_t.is_pending or new_t.is_disabled:
                target.mark_starting()
                if new_t.disabled_reason == "over-port-limit":
                    target.set_error(
                        "PLAYIT_ALLOCATION_FULL",
                        "playit.gg tunnel allocation limit reached." + _alloc_suffix(target),
                    )
                else:
                    target.set_error(
                        "PLAYIT_TUNNEL_CREATION_PENDING",
                        "Tunnel exists on playit.gg but is not allocated yet."
                        + _alloc_suffix(target),
                    )
                continue
            if new_t.display_address and new_t.id:
                target.mark_active(new_t.display_address)
                continue
        except PlayitAllocationFullError:
            # Stale tunnels may be holding the allocation; sweep them once,
            # refresh the inventory, adopt an owned tunnel when present, and
            # retry creation once when capacity shows room or the sweep
            # itself succeeded. Cleanup failures stay visible in the error.
            sweep_result = await reconcile_orphan_playit_tunnels(
                secret_hex=secret_hex, api_client=client
            )
            try:
                refreshed = await _fetch_playit_inventory(client, secret_hex, include_list=True)
                inventory = refreshed
                existing_tunnels = refreshed.tunnels
                retry_match = next(
                    (
                        route
                        for route in existing_tunnels
                        if route.name == owner
                        and route.id
                        and (route.local_port == target.local_port or route.local_port == 0)
                        and _playit_port_type_matches(route.port_type, target.protocol)
                        and not route.is_pending
                        and not route.is_disabled
                        and route.display_address
                    ),
                    None,
                )
                if retry_match is not None:
                    target.playit_tunnel_id = retry_match.id
                    target.mark_active(retry_match.display_address)
                    continue
                sweep_failed = _sweep_failed_count(sweep_result)
                sweep_deleted = 0
                if isinstance(sweep_result, dict):
                    sweep_deleted = int(sweep_result.get("remote_tunnels_deleted") or 0)
                shows_room = _allocation_shows_room(refreshed, target.protocol.value)
                if shows_room is False and sweep_failed and not sweep_deleted:
                    target.mark_error(
                        code="PLAYIT_ALLOCATION_FULL",
                        message=(
                            "playit.gg tunnel allocation limit reached."
                            + _alloc_suffix(target)
                            + _sweep_failure_suffix(sweep_result)
                            + " Manage tunnels on playit.gg or remove stale tunnels, then retry."
                        ),
                    )
                    continue
                new_t = await _create_owned_tunnel()
                if new_t.id:
                    target.playit_tunnel_id = new_t.id
                if new_t.display_address and new_t.id and not new_t.is_pending:
                    target.mark_active(new_t.display_address)
                    continue
                if new_t.id:
                    target.mark_starting()
                    target.set_error(
                        "PLAYIT_TUNNEL_CREATION_PENDING",
                        "Tunnel exists on playit.gg but is not allocated yet."
                        + _alloc_suffix(target),
                    )
                    continue
            except PlayitAllocationFullError:
                target.mark_error(
                    code="PLAYIT_ALLOCATION_FULL",
                    message=(
                        "playit.gg tunnel allocation limit reached."
                        + _alloc_suffix(target)
                        + _sweep_failure_suffix(sweep_result)
                        + " Manage tunnels on playit.gg or remove stale tunnels, then retry."
                    ),
                )
                continue
            except Exception:
                logger.warning(
                    "Automatic Playit route creation retry failed for target %s", target.id
                )
        except Exception:
            logger.warning("Automatic Playit route creation failed for target %s", target.id)
        target.mark_starting()
        target.set_error(
            "PLAYIT_TUNNEL_CREATION_PENDING",
            "Tunnel creation is not confirmed. Reconcile the provider to retry.",
        )


def _extract_target_external_port(target: ServerExposureTarget) -> int:
    if target.public_address and ":" in target.public_address:
        try:
            return int(target.public_address.split(":")[-1])
        except (ValueError, IndexError):
            pass
    return target.local_port


class SetServerExposureCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    server_id: str
    branch_name: str = "main"
    method: str
    desired_state: str
    cloudflare_mode: str | None = None
    cloudflare_token: str = ""
    hostname: str = ""
    subdomain_prefix: str | None = None
    base_domain: str | None = None
    srv_record_enabled: bool = False
    external_port: int | None = None
    acknowledged_warning: bool = False
    actor_id: str = ""


class SetServerExposureHandler(CommandHandler[SetServerExposureCommand]):
    """Create or update the exposure for a server or branch."""

    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    @_serialized_server_route
    async def handle(self, command: SetServerExposureCommand) -> CommandResult:
        return await self._handle_locked(command)

    async def _handle_locked(self, command: SetServerExposureCommand) -> CommandResult:
        server_id = ServerId(command.server_id)
        raw_method = command.method.lower()
        # Off never reconfigures a runtime or overwrites the provider retry identity.
        desired = DesiredState(command.desired_state.upper())
        if raw_method in ("none", "host_port") or desired == DesiredState.DISABLED:
            from app.modules.exposure.application.queries import (
                GetServerExposureHandler,
                GetServerExposureQuery,
            )

            query = GetServerExposureQuery(
                server_id=command.server_id, branch_name=command.branch_name
            )
            handler = GetServerExposureHandler()
            snapshot = await handler.handle(query)
            await _disable_server_route(
                command.server_id, snapshot["branch_name"], event_bus=self._event_bus
            )
            return CommandResult(success=True, data=await handler.handle(query))
        method = ExposureMethod(raw_method)
        manual_host = None
        host = ""
        if method == ExposureMethod.PORT_FORWARD:
            if command.external_port is not None and (
                not 1 <= command.external_port <= 65535 or command.external_port in DENY_LIST_PORTS
            ):
                raise ValidationError("Invalid or reserved external port")
            if command.hostname.strip():
                manual_host = _forward_host(command.hostname)
            elif command.subdomain_prefix and command.base_domain:
                _forward_host(f"{command.subdomain_prefix.strip()}.{command.base_domain.strip()}")
            elif command.subdomain_prefix or command.base_domain:
                raise ValidationError("Provide both a DNS prefix and base domain")

        if method == ExposureMethod.CLOUDFLARE_TCP:
            if command.cloudflare_mode == "quick":
                raise ValidationError(
                    "Cloudflare Quick Tunnels only support HTTP, not Minecraft TCP.",
                    field="cloudflare_mode",
                )
            host = command.hostname.strip()
            if not host and command.subdomain_prefix and command.base_domain:
                host = f"{command.subdomain_prefix.strip()}.{command.base_domain.strip()}"
            if host and re.fullmatch(r"[0-9.]+", _forward_host(host)):
                raise ValidationError("A Cloudflare DNS hostname is required", field="hostname")

        post_commit: list[Callable[[], Awaitable[None]]] = []

        # Server-side warning enforcement: must run before any Cloudflare API calls or DB writes
        if (
            method == ExposureMethod.CLOUDFLARE_TCP
            and desired == DesiredState.ENABLED
            and command.cloudflare_mode != "quick"
            and not command.acknowledged_warning
        ):
            raise WarningNotAcknowledgedError()

        async with UnitOfWork(self._event_bus) as uow:
            server_repo = SQLServerRepository(uow.session)
            server = await server_repo.get(server_id)
            if server is None:
                raise NotFoundError(f"Server {command.server_id} not found")
            ctx_info = await resolve_server_branch_exposure_context(
                uow.session, server, command.branch_name
            )
            previous = await SQLServerExposureRepository(uow.session).get(
                command.server_id, branch_name=ctx_info["branch_name"]
            )

        if method == ExposureMethod.PORT_FORWARD and command.external_port and (
            ctx_info["game_port"] is None
            or (
                not _is_runtime_up(ctx_info)
                and not manual_host
                and command.external_port != ctx_info["game_port"]
            )
        ):
            raise ValidationError("Start the server before requesting a custom router mapping")

        if previous is not None and previous.desired_state == DesiredState.ENABLED:
            _require_routes_detached(previous)

        if previous is not None and (
            previous.method != method
            or any(
                t.error_code == TEARDOWN_PENDING
                or t.local_port != _allocated_target_port(ctx_info, t)
                for t in previous.targets
            )
            or (
                method == ExposureMethod.PORT_FORWARD
                and (
                    bool(manual_host) != bool(_manual_java_host(previous))
                    or any(
                        t.service_type == ServiceType.JAVA
                        and t.public_address
                        and _extract_target_external_port(t)
                        != (command.external_port or t.local_port)
                        for t in previous.targets
                    )
                )
            )
        ):
            _require_routes_detached(
                await _disable_server_route(
                    command.server_id, ctx_info["branch_name"], event_bus=self._event_bus,
                    defer=ctx_info["is_branch"] and previous.method == method,
                )
            )

        async with UnitOfWork(self._event_bus) as uow:
            repo: ServerExposureRepository = SQLServerExposureRepository(uow.session)
            agent_repo: HostAgentRepository = SQLHostAgentRepository(uow.session)
            eff_branch = ctx_info["branch_name"]
            target_game_port = ctx_info["game_port"]

            exposure = await repo.get(command.server_id, branch_name=eff_branch)
            if exposure is None:
                exposure = ServerExposure(
                    server_id=command.server_id,
                    branch_name=eff_branch,
                    method=method,
                    id=str(uuid.uuid4().hex),
                )
            else:
                if exposure.method == ExposureMethod.CLOUDFLARE_TCP and method != exposure.method:
                    exposure.clear_cloudflare_credentials()
                exposure.set_method(method)

            if desired == DesiredState.ENABLED:
                deferred = target_game_port is None or not _is_runtime_up(ctx_info)
                if deferred:
                    message = _pending_start_message(eff_branch)
                    sub_prefix_d = (
                        command.subdomain_prefix.strip() if command.subdomain_prefix else None
                    )
                    base_dom_d = command.base_domain.strip() if command.base_domain else None
                    cf_mode_d = command.cloudflare_mode
                    exposure.set_branch_routing(
                        cloudflare_mode=cf_mode_d
                        if method == ExposureMethod.CLOUDFLARE_TCP
                        else None,
                        subdomain_prefix="" if manual_host else sub_prefix_d,
                        base_domain=manual_host or base_dom_d,
                        srv_record_enabled=(
                            bool(command.srv_record_enabled)
                            if method != ExposureMethod.PLAYIT
                            else False
                        ),
                        ephemeral=(
                            cf_mode_d == "quick" and method == ExposureMethod.CLOUDFLARE_TCP
                        ),
                    )
                    if target_game_port is not None:
                        stale = [
                            t
                            for t in exposure.targets
                            if t.service_type == ServiceType.JAVA
                            and t.local_port != target_game_port
                        ]
                        if stale:
                            stale_agent = await agent_repo.get()
                            for st in stale:
                                await _detach_target_best_effort(
                                    exposure.method, st, stale_agent
                                )
                                exposure.remove_target(st.id or "")
                        _ensure_java_target(exposure, target_game_port)
                        ports_repo_d = SQLServerRegisteredPortRepository(uow.session)
                        for t in exposure.targets:
                            reg_port = None
                            if t.service_type != ServiceType.JAVA:
                                reg_model = await ports_repo_d.get_by_service_type(
                                    command.server_id, t.service_type.value
                                )
                                reg_port = reg_model.port if reg_model else None
                                if ctx_info["is_branch"]:
                                    allocated = ctx_info.get("allocated_port_set") or {}
                                    reg_port = allocated.get("plugin_ports", {}).get(
                                        t.service_type.value
                                    )
                            exposure.validate_target_port(
                                local_port=t.local_port,
                                server_port=target_game_port,
                                service_type=t.service_type,
                                registered_port=reg_port,
                            )
                            if manual_host and t.service_type == ServiceType.JAVA:
                                port = command.external_port or t.local_port
                                t.set_public_address(f"{manual_host}:{port}")
                            t.mark_pending_start(message)
                    else:
                        for t in exposure.targets:
                            t.mark_pending_start(message)
                    exposure.set_desired_state(DesiredState.ENABLED)
                    if method == ExposureMethod.CLOUDFLARE_TCP:
                        _validate_tcp_targets(exposure, host, command.cloudflare_token.strip())
                        if command.cloudflare_token.strip():
                            ciphertext = _panel_encryption().encrypt(
                                command.cloudflare_token.strip().encode("utf-8")
                            )
                            exposure.set_cloudflare_credentials(
                                exposure.cloudflare_tunnel_id or "", ciphertext
                            )

                    _fold_aggregate(exposure)
                    await repo.save(exposure)
                    agent_d = await agent_repo.get()
                    desired_running_d = await compute_desired_agent_running(uow.session)
                    if desired_running_d != agent_d.desired_agent_running:
                        agent_d.set_desired_agent_running(desired_running_d)
                        await agent_repo.save(agent_d)
                    for event in exposure.collect_events():
                        uow.add_event(event)
                    async with _inventory_lock():
                        await uow.commit()
                    return CommandResult(
                        success=True,
                        data=_exposure_payload(exposure, branch_context=ctx_info),
                    )
                assert target_game_port is not None

                _ensure_java_target(exposure, target_game_port)
                if ctx_info["is_branch"]:
                    _bind_branch_targets(exposure, ctx_info)
                if not exposure.targets:
                    raise NoTargetsError()
                ports_repo = SQLServerRegisteredPortRepository(uow.session)
                for target in exposure.targets if not ctx_info["is_branch"] else ():
                    reg_port = None
                    if target.service_type != ServiceType.JAVA:
                        reg_model = await ports_repo.get_by_service_type(
                            command.server_id, target.service_type.value
                        )
                        reg_port = reg_model.port if reg_model else None
                    exposure.validate_target_port(
                        local_port=target.local_port,
                        server_port=target_game_port,
                        service_type=target.service_type,
                        registered_port=reg_port,
                    )
                exposure.set_desired_state(DesiredState.ENABLED)

                sub_prefix = command.subdomain_prefix.strip() if command.subdomain_prefix else None
                base_dom = command.base_domain.strip() if command.base_domain else None
                cf_mode = command.cloudflare_mode

                if method == ExposureMethod.PORT_FORWARD:
                    exposure.set_branch_routing(
                        cloudflare_mode=None,
                        subdomain_prefix="" if manual_host else sub_prefix,
                        base_domain=manual_host or base_dom,
                        srv_record_enabled=bool(command.srv_record_enabled),
                        ephemeral=False,
                    )
                    for target in exposure.targets:
                        target.mark_starting()

                    async def _run_server_upnp(exp_ref=exposure, ep_req=command.external_port):
                        async with _provider_io(exp_ref):
                            for target in exp_ref.targets:
                                port = ep_req if target.service_type == ServiceType.JAVA else None
                                await _activate_forward(exp_ref, target, port)
                        _fold_aggregate(exp_ref)
                        async with UnitOfWork() as post_uow:
                            p_repo = SQLServerExposureRepository(post_uow.session)
                            await p_repo.save(exp_ref)
                            await post_uow.commit()

                    post_commit.append(_run_server_upnp)
                elif method == ExposureMethod.PLAYIT:
                    exposure.set_branch_routing(
                        cloudflare_mode=None,
                        subdomain_prefix=sub_prefix,
                        base_domain=base_dom,
                        srv_record_enabled=False,
                        ephemeral=False,
                    )
                    agent = await agent_repo.get()
                    if agent.is_claimed and agent.secret_ciphertext:
                        agent.set_desired_agent_running(True)
                        await agent_repo.save(agent)
                        try:
                            ctext = agent.secret_ciphertext
                            secret_bytes = _panel_encryption().decrypt(ctext)
                            for target in exposure.targets:
                                target.mark_starting()

                            async def _run_server_playit(
                                s=secret_bytes,
                                exp_ref=exposure,
                                sid=command.server_id,
                                expected_ct=ctext,
                            ):
                                async with _provider_io(exp_ref):
                                    await _sync_server_playit_targets(sid, exp_ref, s)
                                _fold_aggregate(exp_ref)
                                async with UnitOfWork() as post_uow:
                                    p_repo = SQLServerExposureRepository(post_uow.session)
                                    await p_repo.save(exp_ref)
                                    await post_uow.commit()
                                await _start_playit_supervisor_shared(
                                    s,
                                    expected_ciphertext=expected_ct,
                                    on_status=_persist_playit_status,
                                    on_reconcile=_reconcile_playit_tunnels,
                                )

                            post_commit.append(_run_server_playit)
                        except Exception:
                            for target in exposure.targets:
                                target.mark_reclaim_required(
                                    code="RECLAIM_REQUIRED",
                                    message="Stored playit agent secret cannot be decrypted",
                                )
                    else:
                        for target in exposure.targets:
                            target._transition_to(ExposureStatus.CLAIM_REQUIRED)
                            target.set_error(
                                "CLAIM_REQUIRED",
                                "playit.gg host agent claim required before tunnel activation",
                            )
                        post_commit.append(
                            lambda: _start_playit_supervisor_shared(
                                None,
                                on_status=_persist_playit_status,
                                on_secret=_handle_playit_claimed_secret,
                                on_reconcile=_reconcile_playit_tunnels,
                            )
                        )

                elif method == ExposureMethod.CLOUDFLARE_TCP:
                    exposure.set_branch_routing(
                        cloudflare_mode=cf_mode,
                        subdomain_prefix=sub_prefix,
                        base_domain=base_dom,
                        srv_record_enabled=bool(command.srv_record_enabled),
                        ephemeral=(cf_mode == "quick"),
                    )
                    await self._enable_server_cloudflare_tcp(
                        exposure=exposure,
                        command=command,
                        post_commit=post_commit,
                    )

            _fold_aggregate(exposure)
            await repo.save(exposure)

            agent = await agent_repo.get()
            desired_running = await compute_desired_agent_running(uow.session)
            if desired_running != agent.desired_agent_running:
                agent.set_desired_agent_running(desired_running)
                await agent_repo.save(agent)
                if not desired_running:
                    post_commit.append(lambda: _stop_playit_supervisor_if_idle())

            for event in exposure.collect_events():
                uow.add_event(event)
            async with _inventory_lock():
                await uow.commit()

        await _execute_post_commit(
            post_commit, route=exposure,
            persist_failure=_make_server_post_commit_failure_handler(exposure),
        )

        return CommandResult(
            success=True,
            data=_exposure_payload(exposure, branch_context=ctx_info),
        )

    async def _start_server_supervisor(
        self,
        supervisor: CloudflaredSupervisor,
        token: bytes,
        on_status: Callable[[ExposureStatus], Awaitable[None]],
    ) -> None:
        if supervisor.is_running:
            await supervisor.stop()
        await supervisor.start(token, on_status=on_status)

    async def _enable_server_cloudflare_tcp(
        self,
        exposure: ServerExposure,
        command: SetServerExposureCommand | EnableServerExposureCommand,
        post_commit: list[Callable[[], Awaitable[None]]],
    ) -> None:


        token = command.cloudflare_token.strip()
        hostname = command.hostname.strip()
        if (
            not hostname
            and getattr(command, "subdomain_prefix", None)
            and getattr(command, "base_domain", None)
        ):
            hostname = f"{command.subdomain_prefix.strip()}.{command.base_domain.strip()}"

        sup_key = _exposure_supervisor_key(exposure.server_id, exposure.branch_name)
        supervisor = get_server_cloudflared_supervisor(sup_key)
        on_status = _make_persist_server_cloudflare_status(
            exposure.server_id, branch_name=exposure.branch_name
        )

        if (
            exposure.has_cloudflare_credentials
            and exposure.aggregate_status in {ExposureStatus.ACTIVE, ExposureStatus.STARTING}
            and supervisor.is_running
            and hostname
            and any(
                t.service_type == ServiceType.JAVA and t.public_address == hostname.lower()
                for t in exposure.targets
            )
            and not _looks_like_tunnel_token(token)
        ):
            # Replaying setup is not rotation. Never store the provisioning key
            # as the connector credential of an already configured route.
            return
        _validate_tcp_targets(exposure, hostname, token)
        # Case 1: Token provided
        if token:
            # Subcase 1a: Tunnel already exists -> Token Rotation
            if exposure.cloudflare_tunnel_id:
                fallback = exposure.targets[0].public_address if exposure.targets else ""
                resolved_hostname = hostname or fallback
                if not resolved_hostname:
                    raise ValidationError(
                        "Hostname is required for Cloudflare TCP exposure",
                        field="hostname",
                    )
                ciphertext = _panel_encryption().encrypt(token.encode("utf-8"))
                exposure.set_cloudflare_credentials(exposure.cloudflare_tunnel_id, ciphertext)
                for target in exposure.targets:
                    target.mark_starting()
                    target.set_public_address(target.public_address or resolved_hostname)
                token_bytes = token.encode("utf-8")
                post_commit.append(
                    lambda t=token_bytes: self._start_server_supervisor(supervisor, t, on_status)
                )
                return

            # Subcase 1b: Fresh setup
            if not hostname:
                raise ValidationError(
                    "Hostname is required for Cloudflare TCP exposure",
                    field="hostname",
                )

            for target in exposure.targets:
                target.mark_starting()

            async def _run_fresh_cloudflare(tok=token, host=hostname):
                client = CloudflareClient(tok)
                ingress_rules: list[dict[str, str]] = []
                for target in exposure.targets:
                    target_host = target.public_address or host
                    ingress_rules.append(
                        {"hostname": target_host, "service": f"tcp://127.0.0.1:{target.local_port}"}
                    )
                ingress_rules.append({"service": "http_status:404"})

                try:
                    tunnel_name = f"{IDENTITY.temp_prefix_new}srv-{exposure.server_id[:8]}"
                    if exposure.branch_name != "main":
                        tunnel_name += f"-{exposure.targets[0].id}"
                    async with _provider_io(exposure):
                        provisioned = await _provision_named_tunnel(
                            client, tunnel_name, ingress_rules
                        )
                except CloudflareAuthError as exc:
                    for target in exposure.targets:
                        target.mark_reclaim_required(code="RECLAIM_REQUIRED", message=str(exc))
                    exposure.clear_cloudflare_credentials()
                    _fold_aggregate(exposure)
                    async with UnitOfWork() as post_uow:
                        p_repo = SQLServerExposureRepository(post_uow.session)
                        await p_repo.save(exposure)
                        await post_uow.commit()
                    return
                except CloudflareApiError as exc:
                    for target in exposure.targets:
                        target.mark_error(code="CLOUDFLARE_API_ERROR", message=str(exc))
                    exposure.clear_cloudflare_credentials()
                    _fold_aggregate(exposure)
                    async with UnitOfWork() as post_uow:
                        p_repo = SQLServerExposureRepository(post_uow.session)
                        await p_repo.save(exposure)
                        await post_uow.commit()
                    return

                ciphertext = _panel_encryption().encrypt(provisioned.token.encode("utf-8"))
                exposure.set_cloudflare_credentials(provisioned.tunnel_id, ciphertext)
                for target in exposure.targets:
                    target.mark_starting()
                    target.set_public_address(target.public_address or host)

                _fold_aggregate(exposure)
                async with UnitOfWork() as post_uow:
                    p_repo = SQLServerExposureRepository(post_uow.session)
                    await p_repo.save(exposure)
                    await post_uow.commit()

                token_bytes = provisioned.token.encode("utf-8")
                await self._start_server_supervisor(supervisor, token_bytes, on_status)

            post_commit.append(_run_fresh_cloudflare)
            return

        # Case 2: No token provided (reuse existing stored credentials)
        if exposure.has_cloudflare_credentials and exposure.cloudflare_token_ciphertext:
            for target in exposure.targets:
                target.mark_starting()
                if not target.public_address and hostname:
                    target.set_public_address(hostname)
            try:
                plaintext = _panel_encryption().decrypt(exposure.cloudflare_token_ciphertext)
                post_commit.append(
                    lambda t=plaintext: self._start_server_supervisor(supervisor, t, on_status)
                )
            except Exception:
                for target in exposure.targets:
                    target.mark_reclaim_required(
                        code="RECLAIM_REQUIRED",
                        message="Stored Cloudflare credentials cannot be decrypted",
                    )
                exposure.clear_cloudflare_credentials()
            return

        # Case 3: No token and no existing credentials
        raise ValidationError(
            "Cloudflare API token is required for Cloudflare TCP exposure",
            field="cloudflare_token",
        )


class EnableServerExposureCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    server_id: str
    branch_name: str = "main"
    cloudflare_token: str = ""
    hostname: str = ""
    acknowledged_warning: bool = False
    actor_id: str = ""
    desired_state: str = "ENABLED"


class EnableServerExposureHandler(CommandHandler[EnableServerExposureCommand]):
    """Enable exposure (route #11). Auto-creates java/tcp target from game port."""

    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    @_serialized_server_route
    async def handle(self, command: EnableServerExposureCommand) -> CommandResult:
        server_id = ServerId(command.server_id)
        post_commit: list[Callable[[], Awaitable[None]]] = []

        async with UnitOfWork(self._event_bus) as uow:
            server = await SQLServerRepository(uow.session).get(server_id)
            if server is None:
                raise NotFoundError(f"Server {command.server_id} not found")
            ctx = await resolve_server_branch_exposure_context(
                uow.session, server, command.branch_name
            )

            previous = await SQLServerExposureRepository(uow.session).get(
                command.server_id, branch_name=ctx["branch_name"]
            )

        if previous and previous.desired_state == DesiredState.DISABLED and any(
            t.error_code == TEARDOWN_PENDING for t in previous.targets
        ):
            _require_routes_detached(
                await _disable_server_route(
                    command.server_id, ctx["branch_name"], event_bus=self._event_bus
                )
            )

        async with UnitOfWork(self._event_bus) as uow:
            repo: ServerExposureRepository = SQLServerExposureRepository(uow.session)
            agent_repo: HostAgentRepository = SQLHostAgentRepository(uow.session)
            exposure = await repo.get(command.server_id, branch_name=ctx["branch_name"])
            _require_routes_detached(exposure)
            if exposure is None:
                exposure = ServerExposure(
                    server_id=command.server_id,
                    branch_name=ctx["branch_name"],
                    method=ExposureMethod.PLAYIT,
                    id=str(uuid.uuid4().hex),
                )

            # Warning check if method is CLOUDFLARE_TCP
            if (
                exposure.method == ExposureMethod.CLOUDFLARE_TCP
                and not command.acknowledged_warning
            ):
                raise WarningNotAcknowledgedError()

            game_port = ctx["game_port"]
            if game_port is None or not _is_runtime_up(ctx):
                exposure.set_desired_state(DesiredState.ENABLED)
                if game_port is not None:
                    stale_e = [
                        t
                        for t in exposure.targets
                        if t.service_type == ServiceType.JAVA and t.local_port != game_port
                    ]
                    if stale_e:
                        stale_agent_e = await agent_repo.get()
                        for st in stale_e:
                            await _detach_target_best_effort(exposure.method, st, stale_agent_e)
                            exposure.remove_target(st.id or "")
                    _ensure_java_target(exposure, game_port)
                    for t in exposure.targets:
                        t.mark_pending_start(_pending_start_message(ctx["branch_name"]))
                else:
                    for t in exposure.targets:
                        t.mark_pending_start(_pending_start_message(ctx["branch_name"]))
                _fold_aggregate(exposure)
                await repo.save(exposure)
                desired_running_e = await compute_desired_agent_running(uow.session)
                agent_e = await agent_repo.get()
                if desired_running_e != agent_e.desired_agent_running:
                    agent_e.set_desired_agent_running(desired_running_e)
                    await agent_repo.save(agent_e)
                for event in exposure.collect_events():
                    uow.add_event(event)
                async with _inventory_lock():
                    await uow.commit()
                payload_e = _exposure_payload(exposure, branch_context=ctx)
                payload_e["target"] = payload_e["targets"][-1] if payload_e["targets"] else None
                return CommandResult(success=True, data=payload_e)
            exposure.set_desired_state(DesiredState.ENABLED)
            _ensure_java_target(exposure, game_port)
            if ctx["is_branch"]:
                _bind_branch_targets(exposure, ctx)

            agent = await agent_repo.get()

            if exposure.method == ExposureMethod.PORT_FORWARD:
                for t in exposure.targets:
                    t.mark_starting()

                async def _run_enable_upnp():
                    async with _provider_io(exposure):
                        for t in exposure.targets:
                            await _activate_forward(exposure, t)
                    _fold_aggregate(exposure)
                    async with UnitOfWork() as post_uow:
                        p_repo = SQLServerExposureRepository(post_uow.session)
                        await p_repo.save(exposure)
                        await post_uow.commit()

                post_commit.append(_run_enable_upnp)
            elif exposure.method == ExposureMethod.PLAYIT:
                if agent.is_claimed and agent.secret_ciphertext:
                    agent.set_desired_agent_running(True)
                    await agent_repo.save(agent)
                    try:
                        ctext = agent.secret_ciphertext
                        secret_bytes = _panel_encryption().decrypt(ctext)
                        for t in exposure.targets:
                            t.mark_starting()

                        async def _run_enable_playit(s=secret_bytes, expected_ct=ctext):
                            async with _provider_io(exposure):
                                await _sync_server_playit_targets(command.server_id, exposure, s)
                            _fold_aggregate(exposure)
                            async with UnitOfWork() as post_uow:
                                p_repo = SQLServerExposureRepository(post_uow.session)
                                await p_repo.save(exposure)
                                await post_uow.commit()
                            await _start_playit_supervisor_shared(
                                s,
                                expected_ciphertext=expected_ct,
                                on_status=_persist_playit_status,
                                on_reconcile=_reconcile_playit_tunnels,
                            )

                        post_commit.append(_run_enable_playit)

                    except Exception:
                        for t in exposure.targets:
                            t.mark_reclaim_required(
                                code="RECLAIM_REQUIRED",
                                message="Stored playit agent secret cannot be decrypted",
                            )
                else:
                    for t in exposure.targets:
                        t._transition_to(ExposureStatus.CLAIM_REQUIRED)
                        t.set_error(
                            "CLAIM_REQUIRED",
                            "playit.gg host agent claim required before tunnel activation",
                        )
                    post_commit.append(
                        lambda: _start_playit_supervisor_shared(
                            None,
                            on_status=_persist_playit_status,
                            on_secret=_handle_playit_claimed_secret,
                            on_reconcile=_reconcile_playit_tunnels,
                        )
                    )

            elif exposure.method == ExposureMethod.CLOUDFLARE_TCP:
                handler = SetServerExposureHandler(self._event_bus)
                set_cmd = SetServerExposureCommand(
                    server_id=command.server_id,
                    branch_name=ctx["branch_name"],
                    method=ExposureMethod.CLOUDFLARE_TCP.value,
                    desired_state="ENABLED",
                    cloudflare_token=command.cloudflare_token,
                    hostname=command.hostname,
                    acknowledged_warning=command.acknowledged_warning,
                )
                await handler._enable_server_cloudflare_tcp(
                    exposure=exposure,
                    command=set_cmd,
                    post_commit=post_commit,
                )

            _fold_aggregate(exposure)
            await repo.save(exposure)

            desired_running = await compute_desired_agent_running(uow.session)
            if desired_running != agent.desired_agent_running:
                agent.set_desired_agent_running(desired_running)
                await agent_repo.save(agent)

            for event in exposure.collect_events():
                uow.add_event(event)
            async with _inventory_lock():
                await uow.commit()

        await _execute_post_commit(
            post_commit, route=exposure,
            persist_failure=_make_server_post_commit_failure_handler(exposure),
        )

        payload = _exposure_payload(exposure, branch_context=ctx)
        payload["target"] = payload["targets"][-1] if payload["targets"] else None
        return CommandResult(success=True, data=payload)


class DisableServerExposureCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    server_id: str
    branch_name: str = "main"
    actor_id: str = ""


class DisableServerExposureHandler(CommandHandler[DisableServerExposureCommand]):
    """Disable exposure (route #11)."""

    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    @_serialized_server_route
    async def handle(self, command: DisableServerExposureCommand) -> CommandResult:
        exposure = await _disable_server_route(
            command.server_id, command.branch_name, event_bus=self._event_bus
        )
        if exposure is None:
            raise NotFoundError(f"Exposure not found for server {command.server_id}")
        ctx = None
        if command.branch_name != "main":
            async with UnitOfWork() as uow:
                server = await SQLServerRepository(uow.session).get(ServerId(command.server_id))
                if server:
                    ctx = await resolve_server_branch_exposure_context(
                        uow.session, server, command.branch_name
                    )
        return CommandResult(success=True, data=_exposure_payload(exposure, branch_context=ctx))


class RemoveServerExposureCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    server_id: str
    branch_name: str = "main"
    actor_id: str = ""


class RemoveServerExposureHandler(CommandHandler[RemoveServerExposureCommand]):
    """Remove exposure config entirely (route #12, idempotent 204)."""

    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    @_serialized_server_route
    async def handle(self, command: RemoveServerExposureCommand) -> CommandResult:
        exposure = await _disable_server_route(
            command.server_id, command.branch_name, event_bus=self._event_bus
        )
        if exposure is None:
            return CommandResult(success=True, data={"removed": False})
        _require_routes_detached(exposure)
        async with UnitOfWork(self._event_bus) as uow:
            exposure.mark_deleted()
            await SQLServerExposureRepository(uow.session).delete(exposure)
            for event in exposure.collect_events():
                uow.add_event(event)
            await uow.commit()
        return CommandResult(success=True, data={"removed": True})


class CreateExposureTargetCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    server_id: str
    branch_name: str = "main"
    service_type: str = "java"
    protocol: str | None = None
    local_port: int | None = None
    public_address: str | None = None
    actor_id: str = ""


class CreateExposureTargetHandler(CommandHandler[CreateExposureTargetCommand]):
    """Create a target for a server exposure (route #14). Validates port + deny-list."""

    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    @_serialized_server_route
    async def handle(self, command: CreateExposureTargetCommand) -> CommandResult:
        async with UnitOfWork(self._event_bus) as uow:
            repo: ServerExposureRepository = SQLServerExposureRepository(uow.session)
            ports_repo = SQLServerRegisteredPortRepository(uow.session)
            server_repo = SQLServerRepository(uow.session)
            server = await server_repo.get(ServerId(command.server_id))
            if server is None:
                raise NotFoundError(f"Server {command.server_id} not found")
            ctx = await resolve_server_branch_exposure_context(
                uow.session, server, command.branch_name
            )
            game_port = ctx["game_port"]

            exposure = await repo.get(command.server_id, branch_name=command.branch_name)
            if exposure is None:
                exposure = ServerExposure(
                    server_id=command.server_id,
                    branch_name=command.branch_name,
                    method=ExposureMethod.PLAYIT,
                    id=str(uuid.uuid4().hex),
                )

            st = _coerce_service_type(command.service_type)

            if st == ServiceType.JAVA:
                proto = TargetProtocol.TCP
                if command.protocol and _coerce_protocol(command.protocol) != proto:
                    raise InvalidValueError(
                        field="protocol",
                        value=command.protocol,
                        reason="Java target requires TCP protocol",
                    )
                if game_port is None:
                    raise ValidationError(
                        "Start the branch container before creating a Java exposure target",
                        field="local_port",
                    )
                port = game_port
                if command.local_port is not None and command.local_port != port:
                    raise InvalidValueError(
                        field="local_port",
                        value=command.local_port,
                        reason=f"Java target port must equal server game port ({port})",
                    )
                registered_port = None
            else:
                registered = await ports_repo.get_by_service_type(command.server_id, st.value)
                if registered is None:
                    raise UnregisteredPortError(
                        f"Service type {st.value} has no registered port "
                        f"for server {command.server_id}"
                    )
                registered_port = registered.port
                if ctx["is_branch"]:
                    allocated = ctx.get("allocated_port_set") or {}
                    registered_port = allocated.get("plugin_ports", {}).get(st.value)
                    if registered_port is None:
                        raise UnregisteredPortError("Service has no allocated branch port")
                port = command.local_port if command.local_port is not None else registered_port
                proto = (
                    _coerce_protocol(command.protocol)
                    if command.protocol
                    else _coerce_protocol(registered.protocol)
                )

            # Fail-fast check if method is CLOUDFLARE_TCP and protocol is UDP
            if exposure.method == ExposureMethod.CLOUDFLARE_TCP and proto == TargetProtocol.UDP:
                raise MethodProtocolIncompatibleError()

            target = exposure.create_target(
                local_port=port,
                server_port=game_port,
                target_id=str(uuid.uuid4().hex),
                service_type=st,
                protocol=proto,
                registered_port=registered_port,
            )
            if command.public_address:
                val = command.public_address.strip()
                if not re.match(r"^[a-zA-Z0-9.-]+(:\d{1,5})?$", val):
                    raise ValidationError("Invalid public address format")
                target.set_public_address(val)

            pending = _is_pending_start(exposure)
            if pending:
                target.mark_pending_start(_pending_start_message(exposure.branch_name))
            _fold_aggregate(exposure)
            await repo.save(exposure)
            for event in exposure.collect_events():
                uow.add_event(event)
            async with _inventory_lock():
                await uow.commit()

        _invalidate_route(exposure)
        if (not pending and exposure.desired_state == DesiredState.ENABLED
                and exposure.method == ExposureMethod.PORT_FORWARD):
            await _attempt_server_upnp_mapping(command.server_id, target)
            _fold_aggregate(exposure)
            async with UnitOfWork(self._event_bus) as uow:
                await SQLServerExposureRepository(uow.session).save(exposure)
                await uow.commit()
        return CommandResult(success=True, data=_target_payload(target))


class UpdateExposureTargetCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    server_id: str
    branch_name: str = "main"
    target_id: str
    public_address: str | None = None
    actor_id: str = ""


class UpdateExposureTargetHandler(CommandHandler[UpdateExposureTargetCommand]):
    """Update an existing exposure target (e.g. manual public_address entry)."""

    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    @_serialized_server_route
    async def handle(self, command: UpdateExposureTargetCommand) -> CommandResult:
        async with UnitOfWork(self._event_bus) as uow:
            repo: ServerExposureRepository = SQLServerExposureRepository(uow.session)
            exposure = await repo.get(command.server_id, branch_name=command.branch_name)
            if exposure is None:
                raise NotFoundError(f"Exposure for server {command.server_id} not found")

            target = next((t for t in exposure.targets if t.id == command.target_id), None)
            if target is None:
                raise NotFoundError(
                    f"Target {command.target_id} not found on server {command.server_id}"
                )

            val = (command.public_address or "").strip()
            if val and not re.fullmatch(r"[a-zA-Z0-9.-]+(:[0-9]{1,5})?", val):
                raise ValidationError("Invalid public address format")
            host, _, raw_port = val.partition(":")
            if raw_port and not 1 <= int(raw_port) <= 65535:
                raise ValidationError("Invalid public port")
            if exposure.method == ExposureMethod.PORT_FORWARD:
                _require_routes_detached(exposure)
                host = _forward_host(host)
                port = int(raw_port) if raw_port else _extract_target_external_port(target)
                if port in DENY_LIST_PORTS:
                    raise ValidationError("Reserved external port")
                if target.service_type == ServiceType.JAVA:
                    if target.public_address and not _manual_java_host(exposure):
                        raise ConflictError("Use Port Forward settings to change a router mapping")
                    exposure.set_branch_routing(
                        subdomain_prefix="",
                        base_domain=host,
                        srv_record_enabled=exposure.srv_record_enabled,
                    )
                elif port != _extract_target_external_port(target):
                    raise ValidationError("Keep the mapped companion port")
                val = f"{host}:{port}"
                if (
                    exposure.desired_state == DesiredState.ENABLED
                    and target.status != ExposureStatus.PENDING_START
                ):
                    target.mark_active(val)
            target.set_public_address(val or None)

            _fold_aggregate(exposure)
            await repo.save(exposure)
            for event in exposure.collect_events():
                uow.add_event(event)
            await uow.commit()

        return CommandResult(success=True, data=_target_payload(target))


class RegisterServerPortCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    server_id: str
    service_type: str
    protocol: str
    port: int
    name: str | None = None
    actor_id: str = ""


class RegisterServerPortHandler(CommandHandler[RegisterServerPortCommand]):
    """Register a companion service port for a server."""

    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    async def handle(self, command: RegisterServerPortCommand) -> CommandResult:
        async with UnitOfWork(self._event_bus) as uow:
            server_repo = SQLServerRepository(uow.session)
            server = await server_repo.get(ServerId(command.server_id))
            if server is None:
                raise NotFoundError(f"Server {command.server_id} not found")

            st = _coerce_service_type(command.service_type)
            if st == ServiceType.JAVA:
                raise InvalidServiceTypeError(
                    "Java primary port cannot be registered in server_registered_ports "
                    "(managed via ServerModel.port)"
                )

            proto = _coerce_protocol(command.protocol)

            affinity_map = {
                ServiceType.BEDROCK: TargetProtocol.UDP,
                ServiceType.VOICE: TargetProtocol.UDP,
                ServiceType.BLUEMAP: TargetProtocol.TCP,
            }
            expected_proto = affinity_map.get(st, TargetProtocol.TCP)
            if expected_proto != proto:
                raise InvalidValueError(
                    field="protocol",
                    value=proto.value,
                    reason=f"Service type {st.value} requires protocol {expected_proto.value}",
                )

            if command.port < 1 or command.port > 65535:
                raise InvalidValueError(
                    field="port",
                    value=command.port,
                    reason="Port must be between 1 and 65535",
                )

            if command.port in DENY_LIST_PORTS:
                raise InvalidValueError(
                    field="port",
                    value=command.port,
                    reason="Port is on the deny-list (management/RCON/DB/metrics)",
                )

            ports_repo = SQLServerRegisteredPortRepository(uow.session)
            existing_type = await ports_repo.get_by_service_type(command.server_id, st.value)
            if existing_type is not None:
                raise PortAlreadyRegisteredError(
                    f"A port for service type {st.value} is already registered on this server"
                )

            existing_port = await ports_repo.get_by_port_protocol(
                command.server_id, command.port, proto.value
            )
            if existing_port is not None:
                raise PortAlreadyRegisteredError(
                    f"Port {command.port}/{proto.value} is already registered on this server"
                )

            model = ServerRegisteredPortModel(
                id=uuid.uuid4().hex,
                server_id=command.server_id,
                service_type=st.value,
                protocol=proto.value,
                port=command.port,
                name=command.name,
            )
            await ports_repo.save(model)
            await uow.commit()

        return CommandResult(
            success=True,
            data={
                "id": model.id,
                "server_id": model.server_id,
                "service_type": model.service_type,
                "protocol": model.protocol,
                "port": model.port,
                "name": model.name,
                "created_at": model.created_at.isoformat() if model.created_at else None,
                "updated_at": model.updated_at.isoformat() if model.updated_at else None,
            },
        )


class DeleteServerPortCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    server_id: str
    port_id: str
    actor_id: str = ""
    branch_name: str | None = None


class DeleteServerPortHandler(CommandHandler[DeleteServerPortCommand]):
    """Delete a registered companion port and clean up associated exposure target."""

    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    @_serialized_server_route
    async def handle(self, command: DeleteServerPortCommand) -> CommandResult:
        async with UnitOfWork(self._event_bus) as uow:
            ports_repo = SQLServerRegisteredPortRepository(uow.session)
            repo: ServerExposureRepository = SQLServerExposureRepository(uow.session)
            port_model = await ports_repo.get(command.port_id)
            if command.branch_name is not None:
                selected = await repo.get(command.server_id, branch_name=command.branch_name)
                rows = [selected] if selected else []
            else:
                rows = await repo.list_by_server(command.server_id)
            registered = port_model is not None and port_model.server_id == command.server_id
            matches = [
                (exp, target) for exp in rows for target in exp.targets
                if (target.service_type.value == port_model.service_type if registered
                    else target.id == command.port_id)
            ]
            if not registered and not matches:
                raise NotFoundError(
                    f"Registered port or target {command.port_id} not found "
                    f"on server {command.server_id}"
                )
            if registered:
                port_ids = [command.port_id]
            else:
                service = matches[0][1].service_type
                port_ids = [p.id for p in await ports_repo.list_for_server(command.server_id)
                            if p.service_type == service.value]
            for exp, target in matches:
                if target.service_type == ServiceType.JAVA:
                    raise ValidationError(
                        "Cannot delete the primary Java game target.", field="target_id"
                    )
                if (
                    exp.method == ExposureMethod.CLOUDFLARE_TCP
                    and exp.desired_state == DesiredState.ENABLED
                ):
                    raise ConflictError(
                        "Turn the managed Cloudflare route off before removing a target."
                    )
            agent = await SQLHostAgentRepository(uow.session).get()

        for exp, target in matches:
            try:
                detached = await _detach_target(exp.method, target, agent)
            except Exception:
                detached = False
            if not detached and (agent.secret_ciphertext or exp.method != ExposureMethod.PLAYIT):
                raise ConflictError("Provider removal is unconfirmed; retry removing this port.")

        async with UnitOfWork(self._event_bus) as uow:
            ports_repo = SQLServerRegisteredPortRepository(uow.session)
            repo = SQLServerExposureRepository(uow.session)
            for exp, target in matches:
                exp.remove_target(target.id)
                _fold_aggregate(exp)
                await repo.save(exp)
                _invalidate_route(exp)
            for port_id in port_ids:
                await ports_repo.delete(port_id)
            await uow.commit()

        return CommandResult(success=True, data={"deleted": True})


class StopAllExposuresCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    actor_id: str = ""


class StopAllExposuresHandler(CommandHandler[StopAllExposuresCommand]):
    """Disable all exposures, keep credentials (route #5)."""

    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    async def handle(self, _command: StopAllExposuresCommand) -> CommandResult:
        async with UnitOfWork() as uow:
            exposures = await SQLServerExposureRepository(uow.session).list()
        count = 0
        failures = []
        for exposure in exposures:
            if exposure.desired_state == DesiredState.ENABLED:
                count += 1
            try:
                async with _server_route_lock(exposure.server_id):
                    disabled = await _disable_server_route(
                        exposure.server_id, exposure.branch_name, event_bus=self._event_bus
                    )
            except Exception:
                logger.warning("Server exposure stop unconfirmed for %s", exposure.server_id)
                disabled = None
            if disabled is None or any(t.error_code == TEARDOWN_PENDING for t in disabled.targets):
                failures.append(
                    {"server_id": exposure.server_id, "branch_name": exposure.branch_name}
                )
        async with _panel_exposure_lock():
            async with UnitOfWork(self._event_bus) as uow:
                repo = SQLPanelExposureRepository(uow.session)
                panel = await repo.get()
                detached = await _detach_panel_provider(uow, panel)
                panel.update(panel.method, DesiredState.DISABLED)
                panel.set_public_address(None)
                if detached:
                    panel.set_status(ExposureStatus.DISABLED)
                    panel.set_error(None)
                    panel.clear_port_forward_details()
                    panel.clear_playit_credentials()
                else:
                    panel.set_status(ExposureStatus.ERROR)
                    panel.set_error(TEARDOWN_PENDING, "Managed panel route removal is unconfirmed.")
                await repo.save(panel)
                agent_repo = SQLHostAgentRepository(uow.session)
                agent = await agent_repo.get()
                agent.set_desired_agent_running(await compute_desired_agent_running(uow.session))
                await agent_repo.save(agent)
                await uow.commit()
            _restore_loopback_panel_bind()
            try:
                await get_cloudflared_supervisor().stop()
            except Exception:
                detached = False
                with contextlib.suppress(Exception):
                    async with UnitOfWork(self._event_bus) as err_uow:
                        err_repo = SQLPanelExposureRepository(err_uow.session)
                        err_panel = await err_repo.get()
                        err_panel.set_status(ExposureStatus.ERROR)
                        err_panel.set_error(
                            TEARDOWN_PENDING,
                            "Managed panel tunnel stop is unconfirmed.",
                        )
                        await err_repo.save(err_panel)
                        await err_uow.commit()
        if not detached:
            failures.append({"scope": "panel"})
        try:
            await _stop_playit_supervisor_if_idle()
        except Exception:
            failures.append({"scope": "playit"})
        return CommandResult(success=True, data={
            "disabled_count": count, "pending": failures, "panel_disabled": detached,
        })


async def _snapshot_agent_secret(event_bus: EventBus | None) -> str | None:
    """Decrypt the stored agent secret in a short read session (None if absent/unusable)."""
    async with UnitOfWork(event_bus) as uow:
        agent = await SQLHostAgentRepository(uow.session).get()
        if not agent.is_claimed or not agent.secret_ciphertext:
            return None
        try:
            return _panel_encryption().decrypt(agent.secret_ciphertext).decode("utf-8")
        except Exception:
            return None


async def _playit_reclaim_required() -> bool:
    status = get_playit_supervisor().status
    if status in (ExposureStatus.ACTIVE, ExposureStatus.RECLAIM_REQUIRED):
        return status == ExposureStatus.RECLAIM_REQUIRED
    async with UnitOfWork() as uow:
        panel = await SQLPanelExposureRepository(uow.session).get()
        exposures = await SQLServerExposureRepository(uow.session).list_playit_enabled()
        states = {target.status for exposure in exposures for target in exposure.targets}
        if panel.method == PanelExposureMethod.PLAYIT_HTTP:
            states.add(panel.status)
        return ExposureStatus.RECLAIM_REQUIRED in states and ExposureStatus.ACTIVE not in states


async def _clear_current_agent_tunnels(
    secret_hex: str, api_client: PlayitApiClient | None = None, *, reclaim: bool = False
) -> bool:
    """Only a new claim may replace credentials rejected by the provider."""
    client = api_client or PlayitApiClient()
    reason = "PlayIt could not be reached."
    try:
        inventory = await _fetch_playit_inventory(client, secret_hex, include_list=True)
        for tunnel in inventory.tunnels:
            if tunnel.id and not await client.delete_tunnel(secret_hex, tunnel.id):
                if client.last_delete_auth_failure:
                    return reclaim
                reason = client.last_delete_error or "PlayIt rejected tunnel deletion."
                break
        else:
            refreshed = await _fetch_playit_inventory(client, secret_hex, include_list=True)
            if not any(tunnel.id for tunnel in refreshed.tunnels):
                return True
            reason = "PlayIt still reports tunnels for this agent."
    except PlayitAuthError:
        return reclaim
    except PlayitApiError as exc:
        if exc.status_code in (401, 403):
            return reclaim
        reason = str(exc) or reason
    except TimeoutError:
        reason = "PlayIt timed out."
    except Exception:
        reason = "PlayIt inventory could not be verified."
    if reclaim:
        raise ConflictError(f"{_redact_secret_text(reason, secret_hex)} {_AGENT_CLEAR_CONFLICT}")
    return False


_AGENT_CLEAR_CONFLICT = (
    "PlayIt tunnels could not be verified deleted; the stored agent secret was kept. "
    "Retry, or remove the tunnels on playit.gg, then try again."
)


class GenerateClaimCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    actor_id: str = ""
    claim_code: str = ""
    claim_url: str = ""
    restart: bool = False
    force: bool = False


class GenerateClaimHandler(CommandHandler[GenerateClaimCommand]):
    """Generate a playit agent claim (route #2). 409 if active claim."""

    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    async def handle(self, command: GenerateClaimCommand) -> CommandResult:
        async with _playit_supervisor_lock():
            return await self._generate(command)

    async def _generate(self, command: GenerateClaimCommand) -> CommandResult:
        # A new claim replaces the stored secret, so the current agent's
        # tunnels must be deleted first; otherwise they are abandoned on
        # the account with no usable secret left to remove them.
        if not command.force:
            existing_secret = await _snapshot_agent_secret(self._event_bus)
            if existing_secret and not await _playit_reclaim_required():
                await _clear_current_agent_tunnels(existing_secret, reclaim=True)

        async with UnitOfWork(self._event_bus) as uow:
            repo: HostAgentRepository = SQLHostAgentRepository(uow.session)
            agent = await repo.get()

            if agent.has_active_claim and not (command.restart or command.force):
                raise ClaimActiveError()

            if command.claim_code:
                claim_code = command.claim_code
                claim_url = command.claim_url or f"https://playit.gg/claim/{claim_code}"
            else:
                # Fail closed: a missing/broken binary raises here, before
                # any bogus claim is persisted.
                claim_code, claim_url = await generate_playit_claim_code()

            expires_at = datetime.now(UTC) + timedelta(minutes=CLAIM_TTL_MINUTES)
            agent.generate_claim(claim_code, expires_at)
            await repo.save(agent)
            for event in agent.collect_events():
                uow.add_event(event)
            await uow.commit()

        supervisor = get_playit_supervisor()

        async def _fail_claim_spawn(code: str, message: str) -> None:
            # Roll the persisted claim back so no unusable claim is left behind.
            async with UnitOfWork(self._event_bus) as rollback_uow:
                rollback_agent = await SQLHostAgentRepository(rollback_uow.session).get()
                rollback_agent.clear_claim_fields()
                rollback_agent.set_process_status(AgentProcessStatus.STOPPED)
                await SQLHostAgentRepository(rollback_uow.session).save(rollback_agent)
                await rollback_uow.commit()
            raise PlayitClaimGenerationError(code, message)

        try:
            start = supervisor.restart if command.restart or command.force else supervisor.start
            await start(
                claim_code=claim_code,
                on_status=_persist_playit_status,
                on_secret=lambda secret: _handle_playit_claimed_secret(secret, claim_code),
                on_reconcile=_reconcile_playit_tunnels,
            )
        except PlayitClaimGenerationError:
            await _fail_claim_spawn(
                "PLAYIT_CLAIM_GENERATION_FAILED",
                "The playit claim process could not be started. "
                "Check that the installed playit binary is working, then try again.",
            )
        except Exception as exc:
            logger.warning(
                "Failed to start playit supervisor in claim exchange mode", exc_info=True
            )
            sup_code = getattr(supervisor, "error_code", None)
            sup_message = getattr(supervisor, "error_message", None)
            await _fail_claim_spawn(
                sup_code
                if isinstance(sup_code, str) and sup_code
                else "PLAYIT_CLAIM_GENERATION_FAILED",
                sup_message if isinstance(sup_message, str) and sup_message else str(exc),
            )
        if supervisor.status == ExposureStatus.ERROR:
            sup_code = getattr(supervisor, "error_code", None)
            sup_message = getattr(supervisor, "error_message", None)
            await _fail_claim_spawn(
                sup_code if isinstance(sup_code, str) and sup_code else "PLAYIT_BINARY_MISSING",
                sup_message
                if isinstance(sup_message, str) and sup_message
                else "The playit claim process could not be started.",
            )

        return CommandResult(
            success=True,
            data={
                "claim_code": claim_code,
                "claim_url": claim_url,
                "expires_at": expires_at.isoformat(),
            },
        )


class ResetAgentCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    actor_id: str = ""
    force: bool = False


class RestartAgentCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    actor_id: str = ""


class RestartAgentHandler(CommandHandler[RestartAgentCommand]):
    """Restart the shared playit.gg host agent without resetting credentials or tunnels."""

    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    async def handle(self, _command: RestartAgentCommand) -> CommandResult:
        async with _playit_supervisor_lock():
            async with UnitOfWork(self._event_bus) as uow:
                repo: HostAgentRepository = SQLHostAgentRepository(uow.session)
                agent = await repo.get()
                if not agent.is_claimed or not agent.secret_ciphertext:
                    raise ConflictError(
                        "playit.gg host agent is not claimed; claim the agent before restarting."
                    )
                try:
                    secret_bytes = _panel_encryption().decrypt(agent.secret_ciphertext)
                except Exception as exc:
                    raise ConflictError(
                        "Stored playit.gg agent credentials could not be decrypted; "
                        "reset and re-claim the agent."
                    ) from exc

            supervisor = get_playit_supervisor()
            await supervisor.restart(
                secret_bytes,
                on_status=_persist_playit_status,
                on_secret=_handle_playit_claimed_secret,
                on_reconcile=_reconcile_playit_tunnels,
            )

            async with UnitOfWork(self._event_bus) as uow:
                repo = SQLHostAgentRepository(uow.session)
                refreshed = await repo.get()
                payload = _agent_payload(refreshed)
                if supervisor.status == ExposureStatus.STARTING:
                    payload["process_status"] = AgentProcessStatus.STARTING.value
                elif supervisor.status == ExposureStatus.ACTIVE:
                    payload["process_status"] = AgentProcessStatus.RUNNING.value
                elif supervisor.status == ExposureStatus.ERROR:
                    payload["process_status"] = AgentProcessStatus.ERROR.value

        return CommandResult(success=True, data=payload)


class ResetAgentHandler(CommandHandler[ResetAgentCommand]):
    """Reset the host agent (route #3). Clears secret; targets → CLAIM_REQUIRED."""

    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    async def handle(self, command: ResetAgentCommand) -> CommandResult:
        async with _credential_transition():
            return await self._clear(command)

    async def _clear(self, command: ResetAgentCommand) -> CommandResult:
        # Delete the current agent's remote tunnels BEFORE wiping its
        # secret; fail closed (secret kept) when deletion is unverified.
        if not command.force:
            existing_secret = await _snapshot_agent_secret(self._event_bus)
            if existing_secret and not await _clear_current_agent_tunnels(existing_secret):
                raise ConflictError(_AGENT_CLEAR_CONFLICT)

        async with UnitOfWork(self._event_bus) as uow:
            repo: HostAgentRepository = SQLHostAgentRepository(uow.session)
            exp_repo: ServerExposureRepository = SQLServerExposureRepository(uow.session)
            agent = await repo.get()
            agent.reset()
            await repo.save(agent)
            for event in agent.collect_events():
                uow.add_event(event)
            for exp in await exp_repo.list_playit_enabled():
                for target in exp.targets:
                    target._transition_to(ExposureStatus.CLAIM_REQUIRED)
                    target.set_error(
                        "CLAIM_REQUIRED",
                        "playit.gg host agent was reset; claim required to restore tunnels",
                    )
                    target.playit_tunnel_id = None
                    target.set_public_address(None)
                _fold_aggregate(exp)
                await exp_repo.save(exp)
            panel_repo = SQLPanelExposureRepository(uow.session)
            panel = await panel_repo.get()
            if panel.method == PanelExposureMethod.PLAYIT_HTTP:
                panel.clear_playit_credentials()
                panel.set_public_address(None)
                if panel.desired_state == DesiredState.ENABLED:
                    panel.set_status(ExposureStatus.CLAIM_REQUIRED)
                    panel.set_error(
                        "CLAIM_REQUIRED",
                        "playit.gg host agent was reset; claim required to restore tunnels",
                    )
                await panel_repo.save(panel)
            await uow.commit()

        _invalidate_provider_work()
        await get_playit_supervisor().stop()

        return CommandResult(success=True, data=_agent_payload(agent))


class RemoveCredentialsCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    actor_id: str = ""
    force: bool = False


class RemoveCredentialsHandler(CommandHandler[RemoveCredentialsCommand]):
    """Wipe agent credentials (route #6)."""

    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    async def handle(self, command: RemoveCredentialsCommand) -> CommandResult:
        async with _credential_transition():
            return await self._clear(command)

    async def _clear(self, command: RemoveCredentialsCommand) -> CommandResult:
        if not command.force:
            existing_secret = await _snapshot_agent_secret(self._event_bus)
            if existing_secret and not await _clear_current_agent_tunnels(existing_secret):
                raise ConflictError(_AGENT_CLEAR_CONFLICT)

        async with UnitOfWork(self._event_bus) as uow:
            repo: HostAgentRepository = SQLHostAgentRepository(uow.session)
            exp_repo: ServerExposureRepository = SQLServerExposureRepository(uow.session)
            agent = await repo.get()
            agent.remove_credentials()
            await repo.save(agent)
            for event in agent.collect_events():
                uow.add_event(event)
            for exp in await exp_repo.list():
                exp.clear_cloudflare_credentials()
                if exp.method == ExposureMethod.CLOUDFLARE_TCP:
                    exp.disable()
                    for target in exp.targets:
                        target.mark_disabled()
                    _fold_aggregate(exp)
                elif exp.method == ExposureMethod.PLAYIT:
                    for target in exp.targets:
                        target.playit_tunnel_id = None
                        target.set_public_address(None)
                        if exp.desired_state == DesiredState.ENABLED:
                            target._transition_to(ExposureStatus.CLAIM_REQUIRED)
                            target.set_error("CLAIM_REQUIRED", "Agent credentials were removed.")
                    _fold_aggregate(exp)
                await exp_repo.save(exp)
            panel_repo = SQLPanelExposureRepository(uow.session)
            panel = await panel_repo.get()
            panel.clear_cloudflare_credentials()
            panel.clear_playit_credentials()
            if panel.method == PanelExposureMethod.CLOUDFLARE_TUNNEL:
                panel.update(panel.method, DesiredState.DISABLED)
                panel.set_status(ExposureStatus.DISABLED)
                panel.set_error(None)
                panel.set_public_address(None)
            elif panel.method == PanelExposureMethod.PLAYIT_HTTP:
                panel.set_public_address(None)
                if panel.desired_state == DesiredState.ENABLED:
                    panel.set_status(ExposureStatus.CLAIM_REQUIRED)
                    panel.set_error("CLAIM_REQUIRED", "Agent credentials were removed.")
            await panel_repo.save(panel)
            await uow.commit()

        _invalidate_provider_work()
        await asyncio.gather(
            get_playit_supervisor().stop(), get_cloudflared_supervisor().stop(),
            stop_server_cloudflared_supervisors(),
        )

        return CommandResult(success=True, data={"success": True})


class SetPanelExposureCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    method: str
    desired_state: str
    cloudflare_mode: str | None = None
    cloudflare_token: str = ""
    hostname: str = ""
    external_port: int | None = None
    actor_id: str = ""


def _panel_encryption():
    settings = ConfigFactory.global_settings()
    return build_backup_encryption(settings.backup_encryption_key_path or None)


def _is_loopback_bind_host(host: str) -> bool:
    """Return True if *host* represents a loopback-only bind address."""
    normalized = (host or "").strip().lower()
    return normalized in ("127.0.0.1", "localhost", "::1") or normalized.startswith("127.")


def _restore_loopback_panel_bind() -> None:
    """Restore ``panel_bind_host`` to ``127.0.0.1`` when leaving port forwarding.

    Cloudflare Tunnel and playit.gg agents run locally and connect to loopback
    without exposing the panel directly on LAN/WAN interfaces (security invariant).
    Only persists when currently set to ``0.0.0.0`` so unit tests with default
    config do not rewrite disk settings unnecessarily.
    """
    from app.core.settings_store import get_live_settings
    from app.core.settings_store import update_settings as update_settings_store

    live = get_live_settings()
    if (live.panel_bind_host or "").strip() == "0.0.0.0":
        update_settings_store({"panel_bind_host": "127.0.0.1"})


def _validate_tcp_targets(
    exposure: ServerExposure, hostname: str, token: str
) -> None:
    """Validate before either persisting a deferred request or starting a tunnel."""
    if any(t.protocol == TargetProtocol.UDP for t in exposure.targets):
        raise MethodProtocolIncompatibleError(
            "Cloudflare TCP exposure does not support UDP targets (Bedrock / Voice Chat). "
            "Use playit.gg or Port Forwarding instead."
        )
    if not token and not exposure.cloudflare_token_ciphertext:
        raise ValidationError(
            "Cloudflare API token is required for Cloudflare TCP exposure", field="cloudflare_token"
        )
    if token and exposure.cloudflare_tunnel_id and not _looks_like_tunnel_token(token):
        raise ValidationError("Use a tunnel connector token for rotation", field="cloudflare_token")
    java = next((t for t in exposure.targets if t.service_type == ServiceType.JAVA), None)
    current = java.public_address if java else None
    if not hostname and not (exposure.cloudflare_tunnel_id and current):
        raise ValidationError("Hostname is required for Cloudflare TCP exposure", field="hostname")
    if (
        exposure.cloudflare_tunnel_id and current and hostname
        and current.lower() != hostname.lower()
    ):
        raise ValidationError(
            "Reconfigure the Cloudflare route before changing its hostname", field="hostname"
        )
    seen: set[str] = set()
    for target in exposure.targets:
        address = hostname if target is java and hostname else target.public_address
        if not address:
            raise ValidationError("Each Cloudflare TCP service needs its own DNS hostname")
        address = _forward_host(address)
        if re.fullmatch(r"[0-9.]+", address) or address in seen:
            raise ValidationError("Each Cloudflare TCP service needs a distinct DNS hostname")
        seen.add(address)
        target.set_public_address(address)

async def _provision_named_tunnel(
    client: CloudflareClient, name: str, ingress: list[dict[str, str]]
):
    provisioned = await client.create_named_tunnel(name=name)
    created: list[tuple[str, str]] = []
    try:
        await client.configure_ingress(provisioned.tunnel_id, ingress)
        for rule in ingress:
            if host := rule.get("hostname"):
                record = await client.create_cname(host, provisioned.tunnel_id)
                created.append((host, record))
    except (CloudflareAuthError, CloudflareApiError, asyncio.CancelledError):
        # Never remove a pre-existing record on a DNS collision.
        for host, record in reversed(created):
            try:
                await client.delete_cname(host, record)
            except (CloudflareAuthError, CloudflareApiError):
                logger.warning("Cloudflare could not remove the newly created DNS record")
        try:
            await client.delete_tunnel(provisioned.tunnel_id)
        except (CloudflareAuthError, CloudflareApiError):
            logger.warning("Cloudflare could not remove the unconfigured tunnel")
        raise
    _undo_on_supersession(client.delete_tunnel, provisioned.tunnel_id)
    for host, record in created:
        _undo_on_supersession(client.delete_cname, host, record)
    return provisioned


def _looks_like_tunnel_token(token: str) -> bool:
    """Return True if *token* matches a Cloudflare Tunnel connector JWT (eyJ...)."""
    clean = token.strip()
    return clean.startswith("eyJ") and len(clean) >= 32 and not any(c.isspace() for c in clean)


class SetPanelExposureHandler(CommandHandler[SetPanelExposureCommand]):
    """Set panel exposure method + desired_state (route #8).

    Supports:
      - ``cloudflare_tunnel``: Permanent Mode (Tunnel Token via ``TUNNEL_TOKEN`` env),
        Quick Preview Mode (ephemeral ``trycloudflare.com`` URL), or legacy named tunnel API.
      - ``playit_http``: HTTP edge tunnel via PlayitAgentSupervisor.
      - ``port_forward``: Local IGD port mapping via AsyncUPnPService with CGNAT detection.
      - ``none``: Disables and tears down any active panel exposure and restores 127.0.0.1 bind.
    """

    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    @_serialized_panel_route
    async def handle(self, command: SetPanelExposureCommand) -> CommandResult:
        return await self._handle_locked(command)

    async def _handle_locked(self, command: SetPanelExposureCommand) -> CommandResult:
        method = PanelExposureMethod(command.method.lower())
        desired = DesiredState(command.desired_state.upper())
        requested_cf_mode = (command.cloudflare_mode or "").strip().lower() or None
        if requested_cf_mode is not None and requested_cf_mode not in ("token", "quick"):
            raise ValidationError("cloudflare_mode must be 'token' or 'quick'")

        post_commit: list[callable] = []

        async with UnitOfWork(self._event_bus) as uow:
            if desired == DesiredState.ENABLED and method != PanelExposureMethod.NONE:
                await require_password_configured_for_exposure(
                    uow.session, action=f"panel_exposure:{method.value}"
                )

            repo: PanelExposureRepository = SQLPanelExposureRepository(uow.session)
            state_repo = SQLSystemStateRepository(uow.session)

            async def close_local_authority() -> None:
                from app.websocket.endpoint import disconnect_ambient_local_sockets

                await disconnect_ambient_local_sockets()

            panel = await repo.get()
            system_state = await state_repo.get_with_lock("default")
            access_mode = system_state.access_mode
            access_mode_changed = False
            if (
                desired == DesiredState.ENABLED
                and method != PanelExposureMethod.NONE
                and access_mode != AccessMode.GLOBAL
            ):
                system_state.set_access_mode(AccessMode.GLOBAL)
                await state_repo.save(system_state)
                access_mode = AccessMode.GLOBAL
                access_mode_changed = True

            # Evaluate idempotency while allowing retries from ERROR/STOPPED,
            # RECLAIM_REQUIRED credential rotation, port changes, and Cloudflare mode switches.
            if (
                panel.method == method
                and panel.desired_state == desired
                and panel.error_code != TEARDOWN_PENDING
            ):
                is_reclaim_rotation = (
                    method == PanelExposureMethod.CLOUDFLARE_TUNNEL
                    and desired == DesiredState.ENABLED
                    and panel.status == ExposureStatus.RECLAIM_REQUIRED
                    and bool((command.cloudflare_token or "").strip())
                )
                is_error_retry = desired == DesiredState.ENABLED and (
                    panel.status
                    in (
                        ExposureStatus.ERROR,
                        ExposureStatus.STOPPED,
                        ExposureStatus.DISABLED,
                    )
                    or (
                        panel.status == ExposureStatus.STARTING
                        and method == PanelExposureMethod.PLAYIT_HTTP
                    )
                )
                is_port_change = (
                    method == PanelExposureMethod.PORT_FORWARD
                    and desired == DesiredState.ENABLED
                    and command.external_port is not None
                    and command.external_port != panel.external_port
                )
                current_cf_mode = "quick" if panel.cloudflare_tunnel_id == "quick" else "token"
                is_cf_mode_switch = (
                    method == PanelExposureMethod.CLOUDFLARE_TUNNEL
                    and desired == DesiredState.ENABLED
                    and (
                        (requested_cf_mode is not None and requested_cf_mode != current_cf_mode)
                        or requested_cf_mode == "quick"
                        or (
                            requested_cf_mode == "token"
                            and (
                                bool((command.cloudflare_token or "").strip())
                                or not get_cloudflared_supervisor().is_running
                            )
                        )
                    )
                )
                if not (
                    is_reclaim_rotation
                    or is_error_retry
                    or is_port_change
                    or is_cf_mode_switch
                    or access_mode_changed
                ):
                    return CommandResult(
                        success=True, data=_panel_payload(panel, access_mode=access_mode)
                    )
                if access_mode_changed and not (
                    is_reclaim_rotation or is_error_retry or is_port_change or is_cf_mode_switch
                ):
                    await uow.commit()
                    await close_local_authority()
                    return CommandResult(
                        success=True, data=_panel_payload(panel, access_mode=access_mode)
                    )

            prev_method = panel.method
            boundary_changed = prev_method != method or panel.desired_state != desired
            if boundary_changed and not access_mode_changed:
                await state_repo.save(system_state, advance_authority=True)
            replace_mapping = (
                prev_method == method == PanelExposureMethod.PORT_FORWARD
                and command.external_port is not None
                and command.external_port != panel.external_port
            )
            if (
                prev_method != method
                or desired == DesiredState.DISABLED
                or replace_mapping
                or panel.error_code == TEARDOWN_PENDING
            ) and not await _detach_panel_provider(uow, panel):
                panel.update(prev_method, DesiredState.DISABLED)
                panel.set_status(ExposureStatus.ERROR)
                panel.set_error(TEARDOWN_PENDING, "Managed panel route removal is unconfirmed.")
                if prev_method == PanelExposureMethod.PORT_FORWARD:
                    _restore_loopback_panel_bind()
                await repo.save(panel)
                await uow.commit()
                await close_local_authority()
                logger.warning("Exposure teardown pending for panel method %s", prev_method.value)
                return CommandResult(
                    success=True, data=_panel_payload(panel, access_mode=access_mode)
                )

            # Tear down previous active method runtime process or router mapping on switch.
            if prev_method != method and method != PanelExposureMethod.NONE:
                await self._teardown_previous_panel_method(
                    uow=uow,
                    panel=panel,
                    prev_method=prev_method,
                    target_method=method,
                    post_commit=post_commit,
                )

            if method == PanelExposureMethod.CLOUDFLARE_TUNNEL:
                if desired == DesiredState.ENABLED:
                    await self._enable_cloudflare(
                        uow, repo, panel, command, requested_cf_mode, post_commit
                    )
                else:
                    await self._disable_cloudflare(uow, repo, panel, post_commit)
            elif method == PanelExposureMethod.PLAYIT_HTTP:
                if desired == DesiredState.ENABLED:
                    await self._enable_playit_http(uow, repo, panel, post_commit)
                else:
                    await self._disable_playit_http(uow, repo, panel, post_commit)
            elif method == PanelExposureMethod.PORT_FORWARD:
                if desired == DesiredState.ENABLED:
                    await self._enable_port_forward(uow, repo, panel, command, post_commit)
                else:
                    await self._disable_port_forward(uow, repo, panel, post_commit)
            else:
                await self._disable_all_panel_methods(uow, repo, panel, post_commit)

            await repo.save(panel)
            for event in panel.collect_events():
                uow.add_event(event)
            async with _inventory_lock():
                await uow.commit()
        if boundary_changed or access_mode_changed:
            await close_local_authority()

        await _execute_post_commit(
            post_commit, route=panel,
            persist_failure=_make_panel_post_commit_failure_handler(panel),
        )

        # Refresh panel entity if post-commit callbacks mutated it asynchronously in DB.
        if post_commit:
            async with UnitOfWork() as check_uow:
                panel = await SQLPanelExposureRepository(check_uow.session).get()

        return CommandResult(success=True, data=_panel_payload(panel, access_mode=access_mode))

    async def _teardown_previous_panel_method(
        self,
        *,
        uow: UnitOfWork,
        panel: PanelExposure,
        prev_method: PanelExposureMethod,
        target_method: PanelExposureMethod,
        post_commit: list[callable],
    ) -> None:
        """Stop processes and router mappings left behind by the previously active method."""
        if prev_method == PanelExposureMethod.CLOUDFLARE_TUNNEL:
            post_commit.append(self._stop_supervisor)
            panel.clear_cloudflare_credentials()
        elif prev_method == PanelExposureMethod.PORT_FORWARD:
            panel.clear_port_forward_details()
            if target_method != PanelExposureMethod.PORT_FORWARD:
                _restore_loopback_panel_bind()
        elif prev_method == PanelExposureMethod.PLAYIT_HTTP:
            agent_repo = SQLHostAgentRepository(uow.session)
            agent = await agent_repo.get()
            panel.clear_playit_credentials()
            # Ensure panel method reflects departure before checking desired agent running state.
            panel.update(target_method, DesiredState.DISABLED)
            await SQLPanelExposureRepository(uow.session).save(panel)
            desired_running = await compute_desired_agent_running(uow.session)
            if desired_running != agent.desired_agent_running:
                agent.set_desired_agent_running(desired_running)
                await agent_repo.save(agent)
                if not desired_running:
                    post_commit.append(self._stop_playit_supervisor)

    async def _enable_cloudflare(
        self,
        _uow: UnitOfWork,
        _repo: PanelExposureRepository,
        panel: PanelExposure,
        command: SetPanelExposureCommand,
        cloudflare_mode: str | None,
        post_commit: list[callable],
    ) -> None:
        raw_token = (command.cloudflare_token or "").strip()
        hostname = (command.hostname or "").strip().lower()

        _restore_loopback_panel_bind()
        panel.clear_playit_credentials()
        panel.clear_port_forward_details()

        # Mode 2: Quick Preview (Temporary *.trycloudflare.com URL — zero inputs)
        if cloudflare_mode == "quick":
            local_target = local_panel_ingress_target()
            panel.clear_cloudflare_credentials()
            panel.set_cloudflare_quick_mode()
            panel.update(PanelExposureMethod.CLOUDFLARE_TUNNEL, DesiredState.ENABLED)
            panel.set_public_address(None)
            panel.set_status(ExposureStatus.STARTING)
            panel.set_error(None)

            async def _run_quick_cf(target=local_target) -> None:
                sup = get_cloudflared_supervisor()
                await sup.stop()
                if hasattr(sup, "start_quick"):
                    await sup.start_quick(
                        target,
                        on_status=_persist_panel_status,
                        on_url=_persist_panel_quick_url,
                    )
                else:
                    return

                # Wait briefly for immediate URL capture or early exit / error.
                for _ in range(60):
                    if (
                        getattr(sup, "quick_url", None)
                        or sup.status == ExposureStatus.ERROR
                        or not sup.is_running
                    ):
                        break
                    await asyncio.sleep(0.05)

                # If the child exited before _monitor processed its exit, give _monitor a moment.
                if (
                    not getattr(sup, "quick_url", None)
                    and not sup.is_running
                    and sup.status != ExposureStatus.ERROR
                ):
                    for _ in range(10):
                        if sup.status == ExposureStatus.ERROR or getattr(sup, "quick_url", None):
                            break
                        await asyncio.sleep(0.05)

                if getattr(sup, "quick_url", None):
                    await _persist_panel_quick_url_locked(sup.quick_url)
                elif sup.status == ExposureStatus.ERROR or not sup.is_running:
                    await _persist_panel_status_locked(ExposureStatus.ERROR)

            post_commit.append(_run_quick_cf)
            return

        # RECLAIM_REQUIRED recovery (legacy named tunnel or token mode rotation)
        if (
            panel.status == ExposureStatus.RECLAIM_REQUIRED
            and panel.cloudflare_tunnel_id
            and panel.cloudflare_tunnel_id != "quick"
        ):
            if not raw_token:
                raise ValidationError(
                    "cloudflare_token is required to replace an invalidated tunnel token"
                )
            await self._rotate_cloudflare_token(panel, raw_token, hostname, post_commit)
            return

        # Mode 1: Permanent Mode via Tunnel Token (TUNNEL_TOKEN env var — no API DNS calls)
        use_token_mode = cloudflare_mode == "token" or (
            cloudflare_mode is None and not hostname and _looks_like_tunnel_token(raw_token)
        )
        if use_token_mode:
            token_str = raw_token
            if token_str:
                if len(token_str) < 12 or any(ch.isspace() for ch in token_str):
                    raise ValidationError(
                        "A valid Cloudflare Tunnel Token is required (no spaces or line breaks)."
                    )
            elif panel.cloudflare_token_ciphertext and panel.cloudflare_tunnel_id != "quick":
                try:
                    token_str = (
                        _panel_encryption()
                        .decrypt(panel.cloudflare_token_ciphertext)
                        .decode("utf-8")
                    )
                except Exception as exc:
                    raise ValidationError(
                        "Stored Cloudflare Tunnel Token could not be decrypted; "
                        "please enter a fresh token."
                    ) from exc
            else:
                raise ValidationError(
                    "cloudflare_token is required to enable Cloudflare Tunnel Token mode"
                )

            local_panel_ingress_target()  # enforce loopback/wildcard invariant
            token_bytes = token_str.encode("utf-8")
            ciphertext = _panel_encryption().encrypt(token_bytes)
            tunnel_id = (
                panel.cloudflare_tunnel_id
                if (panel.cloudflare_tunnel_id and panel.cloudflare_tunnel_id != "quick")
                else "token"
            )
            panel.update(PanelExposureMethod.CLOUDFLARE_TUNNEL, DesiredState.ENABLED)
            panel.set_cloudflare_credentials(tunnel_id, ciphertext)
            panel.set_public_address(hostname or None)
            panel.set_status(ExposureStatus.STARTING)
            panel.set_error(None)

            async def _run_token_cf(tok_bytes=token_bytes) -> None:
                sup = get_cloudflared_supervisor()
                if sup.is_running:
                    await sup.stop()
                if hasattr(sup, "start_token"):
                    await sup.start_token(tok_bytes, on_status=_persist_panel_status)
                else:
                    await sup.start(tok_bytes, on_status=_persist_panel_status)

                for _ in range(10):
                    if sup.status != ExposureStatus.STARTING or not sup.is_running:
                        break
                    await asyncio.sleep(0.05)

                if sup.status in (
                    ExposureStatus.ERROR,
                    ExposureStatus.RECLAIM_REQUIRED,
                    ExposureStatus.ACTIVE,
                ):
                    await _persist_panel_status_locked(sup.status)

            post_commit.append(_run_token_cf)
            return

        # Legacy API flow (cloudflare_token API token + hostname required)
        if not raw_token:
            raise ValidationError("cloudflare_token is required to enable cloudflare_tunnel")
        if not hostname:
            raise ValidationError("hostname is required to enable cloudflare_tunnel")

        ingress = panel_ingress_target()
        panel.update(PanelExposureMethod.CLOUDFLARE_TUNNEL, DesiredState.ENABLED)
        panel.set_public_address(hostname)
        panel.set_status(ExposureStatus.STARTING)
        panel.set_error(None)

        async def _run_panel_cf(tok=raw_token, host=hostname, ing=ingress):
            client = CloudflareClient(tok)
            try:
                async with _provider_io(panel):
                    provisioned = await _provision_named_tunnel(
                        client,
                        f"{IDENTITY.temp_prefix_new}panel-{host}",

                        [{"hostname": host, "service": ing}, {"service": "http_status:404"}],
                    )
            except CloudflareAuthError as exc:
                panel.set_status(ExposureStatus.RECLAIM_REQUIRED)
                panel.set_public_address(None)
                panel.set_error("RECLAIM_REQUIRED", str(exc))
                panel.clear_cloudflare_credentials()
                async with UnitOfWork() as post_uow:
                    p_repo = SQLPanelExposureRepository(post_uow.session)
                    await p_repo.save(panel)
                    await post_uow.commit()
                return
            except CloudflareApiError as exc:
                panel.set_status(ExposureStatus.ERROR)
                panel.set_public_address(None)
                panel.set_error("CLOUDFLARE_API_ERROR", str(exc))
                panel.clear_cloudflare_credentials()
                async with UnitOfWork() as post_uow:
                    p_repo = SQLPanelExposureRepository(post_uow.session)
                    await p_repo.save(panel)
                    await post_uow.commit()
                return

            ciphertext = _panel_encryption().encrypt(provisioned.token.encode("utf-8"))
            panel.set_cloudflare_credentials(provisioned.tunnel_id, ciphertext)
            panel.set_public_address(host)
            panel.set_status(ExposureStatus.STARTING)
            panel.set_error(None)

            async with UnitOfWork() as post_uow:
                p_repo = SQLPanelExposureRepository(post_uow.session)
                await p_repo.save(panel)
                await post_uow.commit()

            token_bytes = provisioned.token.encode("utf-8")
            await self._start_supervisor(token_bytes)

        post_commit.append(_run_panel_cf)

    async def _rotate_cloudflare_token(
        self,
        panel: PanelExposure,
        token: str,
        hostname: str,
        post_commit: list[callable],
    ) -> None:
        """RECLAIM_REQUIRED recovery: replace the tunnel token in place."""
        is_token_mode = panel.cloudflare_tunnel_id == "token"
        resolved_hostname = hostname or panel.public_address or ""
        if not resolved_hostname and not is_token_mode:
            raise ValidationError("hostname is required to enable cloudflare_tunnel")
        ciphertext = _panel_encryption().encrypt(token.encode("utf-8"))
        panel.set_cloudflare_credentials(panel.cloudflare_tunnel_id, ciphertext)
        panel.set_public_address(resolved_hostname or None)
        panel.set_status(ExposureStatus.STARTING)
        panel.set_error(None)
        token_bytes = token.encode("utf-8")
        if is_token_mode:

            async def _restart_tok(t=token_bytes):
                sup = get_cloudflared_supervisor()
                if sup.is_running:
                    await sup.stop()
                if hasattr(sup, "start_token"):
                    await sup.start_token(t, on_status=_persist_panel_status)
                else:
                    await sup.start(t, on_status=_persist_panel_status)

            post_commit.append(_restart_tok)
        else:
            post_commit.append(lambda t=token_bytes: self._restart_supervisor(t))

    async def _disable_cloudflare(
        self,
        _uow: UnitOfWork,
        _repo: PanelExposureRepository,
        panel: PanelExposure,
        post_commit: list[callable],
    ) -> None:
        panel.update(PanelExposureMethod.CLOUDFLARE_TUNNEL, DesiredState.DISABLED)
        panel.set_status(ExposureStatus.DISABLED)
        panel.set_public_address(None)
        panel.set_error(None)
        panel.clear_cloudflare_credentials()
        post_commit.append(self._stop_supervisor)

    async def _enable_playit_http(
        self,
        uow: UnitOfWork,
        _repo: PanelExposureRepository,
        panel: PanelExposure,
        post_commit: list[callable],
    ) -> None:
        agent_repo = SQLHostAgentRepository(uow.session)
        agent = await agent_repo.get()

        panel.clear_cloudflare_credentials()
        panel.clear_port_forward_details()

        if agent.is_claimed and agent.secret_ciphertext:
            agent.set_desired_agent_running(True)
            await agent_repo.save(agent)
            try:
                secret_bytes = _panel_encryption().decrypt(agent.secret_ciphertext)
                secret_hex = secret_bytes.decode("utf-8")
            except Exception:
                panel.update(PanelExposureMethod.PLAYIT_HTTP, DesiredState.ENABLED)
                panel.set_status(ExposureStatus.RECLAIM_REQUIRED)
                panel.set_public_address(None)
                panel.set_error(
                    "RECLAIM_REQUIRED",
                    "Stored playit agent secret cannot be decrypted",
                )
                return

            _active_host, internal_port = get_active_panel_bind()
            panel.update(PanelExposureMethod.PLAYIT_HTTP, DesiredState.ENABLED)
            panel.set_status(ExposureStatus.STARTING)
            panel.set_public_address(None)
            panel.set_error(None)

            async def _run_panel_playit(s_hex=secret_hex, port=internal_port):
                api_client = PlayitApiClient()
                tunnel_obj = None

                panel_name = f"{IDENTITY.temp_prefix_new}panel-{panel.id}"
                panel_inventory: PlayitInventoryDto | None = None

                async def _save_panel_state() -> None:
                    async with UnitOfWork() as post_uow:
                        p_repo = SQLPanelExposureRepository(post_uow.session)
                        await p_repo.save(panel)
                        await post_uow.commit()

                def _panel_matches(t: PlayitTunnelDto) -> bool:
                    return (
                        t.name == panel_name
                        and (t.local_port == port or t.local_port == 0)
                        and _playit_port_type_matches(t.port_type, "tcp")
                    )

                # 1. Idempotency check across allocated + pending inventory
                try:
                    async with _provider_io(panel):
                        panel_inventory = await _fetch_playit_inventory(api_client, s_hex)
                    allocated = [
                        t
                        for t in panel_inventory.tunnels
                        if _panel_matches(t) and not t.is_pending and not t.is_disabled
                    ]
                    unallocated = [
                        t
                        for t in panel_inventory.tunnels
                        if _panel_matches(t) and (t.is_pending or t.is_disabled)
                    ]
                    if allocated:
                        tunnel_obj = allocated[0]
                        for extra in allocated[1:]:
                            await _delete_playit_tunnel_ids(api_client, s_hex, [extra.id])
                    elif unallocated:
                        pending_tunnel = unallocated[0]
                        panel.set_playit_tunnel(pending_tunnel.id)
                        panel.set_public_address(None)
                        if pending_tunnel.disabled_reason == "over-port-limit":
                            panel.set_status(ExposureStatus.ERROR)
                            panel.set_error(
                                "PLAYIT_ALLOCATION_FULL",
                                "playit.gg tunnel allocation limit reached."
                                + _alloc_counts_suffix(panel_inventory, "tcp"),
                            )
                        else:
                            panel.set_status(ExposureStatus.STARTING)
                            panel.set_error(
                                "PLAYIT_TUNNEL_CREATION_PENDING",
                                "Tunnel exists on playit.gg but is not allocated yet."
                                + _alloc_counts_suffix(panel_inventory, "tcp"),
                            )
                        await _save_panel_state()
                        return
                except _SupersededError:
                    raise
                except Exception as exc:
                    logger.warning("Failed to query playit inventory on panel enable: %s", exc)

                # 2. Attempt creation if not found; on allocation-full,
                # sweep stale tunnels once and retry creation once.
                if tunnel_obj is None:

                    async def _create_panel_tunnel() -> PlayitTunnelDto:
                        async with _provider_io(panel):
                            created = await api_client.create_tunnel(
                                secret=s_hex,
                                name=panel_name,
                                local_ip="127.0.0.1",
                                local_port=port,
                                port_type="tcp",
                            )
                            if created.id:
                                _undo_on_supersession(api_client.delete_tunnel, s_hex, created.id)
                            return created

                    try:
                        tunnel_obj = await _create_panel_tunnel()
                    except PlayitAllocationFullError:
                        sweep_result = await reconcile_orphan_playit_tunnels(
                            secret_hex=s_hex, api_client=api_client
                        )
                        with contextlib.suppress(Exception):
                            panel_inventory = await _fetch_playit_inventory(
                                api_client, s_hex, include_list=True
                            )
                        adopted_panel = None
                        if panel_inventory is not None:
                            adopted_panel = next(
                                (
                                    route
                                    for route in panel_inventory.tunnels
                                    if _panel_matches(route)
                                    and not route.is_pending
                                    and not route.is_disabled
                                    and route.display_address
                                ),
                                None,
                            )
                        if adopted_panel is not None:
                            tunnel_obj = adopted_panel
                        else:
                            sweep_failed = _sweep_failed_count(sweep_result)
                            sweep_deleted = 0
                            if isinstance(sweep_result, dict):
                                sweep_deleted = int(
                                    sweep_result.get("remote_tunnels_deleted") or 0
                                )
                            shows_room = _allocation_shows_room(panel_inventory, "tcp")
                            if shows_room is False and sweep_failed and not sweep_deleted:
                                panel.set_status(ExposureStatus.ERROR)
                                panel.set_public_address(None)
                                panel.set_error(
                                    "PLAYIT_ALLOCATION_FULL",
                                    "playit.gg tunnel allocation limit reached."
                                    + _alloc_counts_suffix(panel_inventory, "tcp")
                                    + _sweep_failure_suffix(sweep_result)
                                    + " Manage tunnels in playit.gg dashboard, then retry.",
                                )
                                await _save_panel_state()
                                return
                            try:
                                tunnel_obj = await _create_panel_tunnel()
                            except PlayitAllocationFullError:
                                panel.set_status(ExposureStatus.ERROR)
                                panel.set_public_address(None)
                                panel.set_error(
                                    "PLAYIT_ALLOCATION_FULL",
                                    "playit.gg tunnel allocation limit reached."
                                    + _alloc_counts_suffix(panel_inventory, "tcp")
                                    + _sweep_failure_suffix(sweep_result)
                                    + " Manage tunnels in playit.gg dashboard, then retry.",
                                )
                                await _save_panel_state()
                                return
                    except PlayitAuthError:
                        panel.set_status(ExposureStatus.RECLAIM_REQUIRED)
                        panel.set_public_address(None)
                        panel.set_error(
                            "RECLAIM_REQUIRED",
                            "playit.gg reported an invalid or revoked agent secret",
                        )
                        await _save_panel_state()
                        return
                    except _SupersededError:
                        raise
                    except Exception as exc:
                        logger.warning("Automatic playit tunnel creation failed: %s", exc)
                        panel.set_status(ExposureStatus.STARTING)
                        panel.set_public_address(None)
                        panel.set_error(
                            "PLAYIT_TUNNEL_CREATION_PENDING",
                            "Tunnel creation pending on playit.gg. "
                            "The panel will auto-detect it once created.",
                        )
                        await _save_panel_state()
                        return

                    if tunnel_obj is not None and (tunnel_obj.is_pending or tunnel_obj.is_disabled):
                        panel.set_playit_tunnel(tunnel_obj.id or None)
                        panel.set_public_address(None)
                        if tunnel_obj.disabled_reason == "over-port-limit":
                            panel.set_status(ExposureStatus.ERROR)
                            panel.set_error(
                                "PLAYIT_ALLOCATION_FULL",
                                "playit.gg tunnel allocation limit reached."
                                + _alloc_counts_suffix(panel_inventory, "tcp"),
                            )
                        else:
                            panel.set_status(ExposureStatus.STARTING)
                            panel.set_error(
                                "PLAYIT_TUNNEL_CREATION_PENDING",
                                "Tunnel exists on playit.gg but is not allocated yet."
                                + _alloc_counts_suffix(panel_inventory, "tcp"),
                            )
                        await _save_panel_state()
                        return

                if tunnel_obj is not None and tunnel_obj.display_address:
                    addr = tunnel_obj.display_address
                    address = f"http://{addr}" if not addr.startswith("http") else addr
                    panel.set_playit_tunnel(tunnel_obj.id)
                    panel.set_public_address(address)
                    panel.set_status(ExposureStatus.ACTIVE)
                    panel.set_error(None)
                    async with UnitOfWork() as post_uow:
                        p_repo = SQLPanelExposureRepository(post_uow.session)
                        await p_repo.save(panel)
                        await post_uow.commit()

            post_commit.append(lambda s=secret_bytes: self._start_playit_supervisor(s))
            post_commit.append(_run_panel_playit)
        else:
            panel.update(PanelExposureMethod.PLAYIT_HTTP, DesiredState.ENABLED)
            panel.set_status(ExposureStatus.CLAIM_REQUIRED)
            panel.set_public_address(None)
            panel.set_error(
                "CLAIM_REQUIRED",
                "playit.gg host agent claim required before panel tunnel activation",
            )
            post_commit.append(lambda: self._start_playit_supervisor(None))

    async def _disable_playit_http(
        self,
        uow: UnitOfWork,
        _repo: PanelExposureRepository,
        panel: PanelExposure,
        post_commit: list[callable],
    ) -> None:
        agent_repo = SQLHostAgentRepository(uow.session)
        agent = await agent_repo.get()

        panel.update(PanelExposureMethod.PLAYIT_HTTP, DesiredState.DISABLED)
        panel.set_status(ExposureStatus.DISABLED)
        panel.set_public_address(None)
        panel.set_error(None)
        panel.clear_playit_credentials()

        desired_running = await compute_desired_agent_running(uow.session)
        if desired_running != agent.desired_agent_running:
            agent.set_desired_agent_running(desired_running)
            await agent_repo.save(agent)
            if not desired_running:
                post_commit.append(self._stop_playit_supervisor)

    async def _enable_port_forward(
        self,
        _uow: UnitOfWork,
        _repo: PanelExposureRepository,
        panel: PanelExposure,
        command: SetPanelExposureCommand,
        _post_commit: list[callable],
    ) -> None:
        active_bind_host, internal_port = get_active_panel_bind()
        requested_port = command.external_port or internal_port

        panel.clear_cloudflare_credentials()
        panel.clear_playit_credentials()

        normalized_host = active_bind_host.strip().lower()
        if normalized_host in ("127.0.0.1", "localhost", "::1") or normalized_host.startswith(
            "127."
        ):
            from app.core.settings_store import update_settings as update_settings_store

            update_settings_store({"panel_bind_host": "0.0.0.0"})
            panel.update(PanelExposureMethod.PORT_FORWARD, DesiredState.ENABLED)
            panel.set_status(ExposureStatus.ERROR)
            panel.set_public_address(None)
            panel.set_error(
                "BIND_MISMATCH",
                f"Panel is bound to loopback ({active_bind_host}). Bind address was automatically "
                "updated to 0.0.0.0 in config/settings.yaml. Restart the panel for this to "
                "take effect, then port forwarding will activate.",
            )
            panel.set_port_forward_details(requested_port, "BIND_MISMATCH", datetime.now(UTC))
            return

        valid, err_code, err_msg = AsyncUPnPService.validate_external_port(requested_port)
        if not valid:
            panel.update(PanelExposureMethod.PORT_FORWARD, DesiredState.ENABLED)
            panel.set_status(ExposureStatus.ERROR)
            panel.set_public_address(None)
            panel.set_error(err_code, err_msg)
            panel.set_port_forward_details(requested_port, err_code, datetime.now(UTC))
            return

        panel.update(PanelExposureMethod.PORT_FORWARD, DesiredState.ENABLED)
        panel.set_status(ExposureStatus.STARTING)

        async def _run_panel_upnp(in_port=internal_port, req_port=requested_port):
            upnp = AsyncUPnPService()
            async with _provider_io(panel):
                result = await upnp.attempt_mapping(
                    internal_port=in_port,
                    requested_external_port=req_port,
                    description="ONX-Manager-Panel",
                )
                if result.success:
                    _undo_on_supersession(
                        upnp.delete_mapping, result.external_port, owner="ONX-Manager-Panel"
                    )
            if result.success:
                panel.set_public_address(f"http://{result.external_ip}:{result.external_port}")
                panel.set_port_forward_details(result.external_port, "SUCCEEDED", datetime.now(UTC))
                panel.set_status(ExposureStatus.ACTIVE)
                panel.set_error(None)
            else:
                panel.set_public_address(None)
                panel.set_port_forward_details(req_port, result.error_code, datetime.now(UTC))
                panel.set_status(ExposureStatus.ERROR)
                panel.set_error(result.error_code, result.error_message)

            async with UnitOfWork() as post_uow:
                p_repo = SQLPanelExposureRepository(post_uow.session)
                await p_repo.save(panel)
                await post_uow.commit()

        _post_commit.append(_run_panel_upnp)

    async def _disable_port_forward(
        self,
        _uow: UnitOfWork,
        _repo: PanelExposureRepository,
        panel: PanelExposure,
        _post_commit: list[callable],
    ) -> None:
        panel.update(PanelExposureMethod.PORT_FORWARD, DesiredState.DISABLED)
        panel.set_status(ExposureStatus.DISABLED)
        panel.set_public_address(None)
        panel.set_error(None)
        panel.clear_port_forward_details()
        _restore_loopback_panel_bind()

    async def _disable_all_panel_methods(
        self,
        uow: UnitOfWork,
        repo: PanelExposureRepository,
        panel: PanelExposure,
        post_commit: list[callable],
    ) -> None:
        prev_method = panel.method
        if prev_method == PanelExposureMethod.CLOUDFLARE_TUNNEL:
            await self._disable_cloudflare(uow, repo, panel, post_commit)
        elif prev_method == PanelExposureMethod.PLAYIT_HTTP:
            await self._disable_playit_http(uow, repo, panel, post_commit)
        elif prev_method == PanelExposureMethod.PORT_FORWARD:
            await self._disable_port_forward(uow, repo, panel, post_commit)
        else:
            post_commit.append(self._stop_supervisor)
            _restore_loopback_panel_bind()

        panel.update(PanelExposureMethod.NONE, DesiredState.DISABLED)
        panel.set_status(ExposureStatus.DISABLED)
        panel.set_public_address(None)
        panel.set_error(None)
        panel.clear_cloudflare_credentials()
        panel.clear_playit_credentials()
        panel.clear_port_forward_details()

    async def _start_supervisor(self, token: bytes) -> None:
        supervisor = get_cloudflared_supervisor()
        await supervisor.start(token, on_status=_persist_panel_status)

    async def _restart_supervisor(self, token: bytes) -> None:
        supervisor = get_cloudflared_supervisor()
        if supervisor.is_running:
            await supervisor.stop()
        await supervisor.start(token, on_status=_persist_panel_status)

    async def _stop_supervisor(self) -> None:
        supervisor = get_cloudflared_supervisor()
        await supervisor.stop()

    async def _start_playit_supervisor(self, secret: bytes | None) -> None:
        await _start_playit_supervisor_shared(
            secret,
            on_status=_persist_playit_status,
            on_secret=_handle_playit_claimed_secret,
            on_reconcile=_reconcile_playit_tunnels,
        )

    async def _stop_playit_supervisor(self) -> None:
        await _stop_playit_supervisor_if_idle()


async def reconcile_orphan_playit_tunnels(
    *,
    secret_hex: str | None = None,
    api_client: PlayitApiClient | None = None,
) -> dict[str, Any]:
    """Delete orphan exposure rows and stale managed remote tunnels.

    Best-effort self-healing pass, safe to run on startup, during periodic
    reconciliation, and before failing on allocation-full: orphan exposure
    rows (``server_id`` no longer in ``servers``) are removed from SQLite,
    and unreferenced tunnels on the current agent matching managed or
    legacy naming patterns are deleted across allocated and pending
    states. Only tunnels actively owned by an ENABLED playit server
    exposure (existing server) or by an ENABLED playit panel exposure are
    protected; tunnels of deleted servers, disabled exposures, and
    exposures switched to another method are swept. Unmanaged custom
    tunnel names are never touched. Confirmed deletions and failed
    deletions are counted separately, with a compact sanitized failure
    list, so callers can surface cleanup failures instead of hiding them.
    """
    failure_reasons: list[str] = []
    counts: dict[str, Any] = {
        "exposure_rows_deleted": 0,
        "remote_tunnels_deleted": 0,
        "remote_tunnels_failed": 0,
        "deleted_count": 0,
        "failed_count": 0,
        "failures": failure_reasons,
        "failure_reasons": failure_reasons,
    }
    client = api_client or PlayitApiClient()
    try:
        from sqlalchemy import delete as _sa_delete
        from sqlalchemy import select as _sa_select

        from app.core.persistence.db import database
        from app.modules.exposure.infrastructure.models import (
            ServerExposureGrantModel,
            ServerExposureModel,
            ServerExposureTargetModel,
            ServerRegisteredPortModel,
        )
        from app.modules.server.infrastructure.models import ServerModel

        # Phase 1 (read-only, short session): resolve credentials and snapshot
        # orphan/live identifiers, then CLOSE the session before any network
        # call. Holding a transaction across playit HTTP calls keeps SQLite
        # locks alive for the whole round-trip and, at startup, collides with
        # the caller's own session.
        resolved_secret = secret_hex
        orphan_exposure_ids: list[str] = []
        orphan_server_ids: set[str] = set()
        live_target_tunnel_ids: dict[str, str | None] = {}
        live_tunnel_ids: set[str] = set()
        live_panel_name: str | None = None
        live_panel_tunnel_id: str | None = None
        async with database.session_factory() as session:
            if resolved_secret is None:
                agent = await SQLHostAgentRepository(session).get()
                if agent.is_claimed and agent.secret_ciphertext:
                    try:
                        resolved_secret = _panel_encryption().decrypt(
                            agent.secret_ciphertext
                        ).decode("utf-8")
                    except Exception:
                        resolved_secret = None

            exposures = await SQLServerExposureRepository(session).list()
            existing_server_rows = await session.execute(_sa_select(ServerModel.id))
            existing_server_ids = {str(v) for v in existing_server_rows.scalars().all()}
            orphan_exposure_ids = [
                str(exp.id)
                for exp in exposures
                if str(exp.server_id) not in existing_server_ids and exp.id
            ]
            orphan_server_ids = {
                str(exp.server_id)
                for exp in exposures
                if str(exp.server_id) not in existing_server_ids and exp.id
            }
            for exp in exposures:
                if str(exp.server_id) not in existing_server_ids:
                    continue
                if (
                    exp.method != ExposureMethod.PLAYIT
                    or exp.desired_state != DesiredState.ENABLED
                ):
                    continue
                for target in exp.targets:
                    if target.id:
                        live_target_tunnel_ids[str(target.id)] = target.playit_tunnel_id
                    if target.playit_tunnel_id:
                        live_tunnel_ids.add(str(target.playit_tunnel_id))

            panel = await SQLPanelExposureRepository(session).get()
            if (
                panel.method == PanelExposureMethod.PLAYIT_HTTP
                and panel.desired_state == DesiredState.ENABLED
            ):
                live_panel_name = f"{IDENTITY.temp_prefix_new}panel-{panel.id}"
                if panel.playit_tunnel_id:
                    live_panel_tunnel_id = str(panel.playit_tunnel_id)

        # Phase 2 (no open DB transaction): best-effort remote tunnel deletes
        # across the full allocated + pending inventory of this agent.
        if resolved_secret:
            try:
                inventory = await _fetch_playit_inventory(
                    client, resolved_secret, include_list=True
                )
                route_prefix = f"{IDENTITY.temp_prefix_new}route-"
                agent_tunnels = [
                    t
                    for t in inventory.tunnels
                    if t.id
                    and not (
                        t.agent_id
                        and inventory.agent_id
                        and t.agent_id != inventory.agent_id
                    )
                ]
                inventory_ids = {t.id for t in agent_tunnels}

                # Compute the exact set of remote tunnel IDs protected by live
                # targets. When a target's stored tunnel ID is alive in the
                # inventory, protect ONLY that ID so duplicate tunnels sharing
                # the same managed name are eligible for cleanup. When the
                # stored ID is absent/None, protect only the single canonical
                # newest matching tunnel so reconciliation can adopt it.
                protected_tunnel_ids: set[str] = set()
                fallback_protected_by_name: dict[str, str] = {}
                for target_id, tracked_tid in live_target_tunnel_ids.items():
                    if tracked_tid and tracked_tid in inventory_ids:
                        protected_tunnel_ids.add(tracked_tid)
                    else:
                        route_name = f"{route_prefix}{target_id}"
                        candidates = [t for t in agent_tunnels if (t.name or "") == route_name]
                        if candidates:
                            chosen = _select_canonical_playit_tunnel(candidates)
                            protected_tunnel_ids.add(chosen.id)
                            fallback_protected_by_name[route_name] = chosen.id

                deleted_allocated = 0
                deleted_pending = 0
                untracked_left = 0
                for tunnel in inventory.tunnels:
                    if not tunnel.id:
                        continue
                    if (
                        tunnel.agent_id
                        and inventory.agent_id
                        and tunnel.agent_id != inventory.agent_id
                    ):
                        continue
                    if (
                        tunnel.id in protected_tunnel_ids
                        or tunnel.id in live_tunnel_ids
                        or tunnel.id == live_panel_tunnel_id
                    ):
                        continue
                    name = tunnel.name or ""
                    if name and name == live_panel_name:
                        continue
                    if not _is_managed_playit_name(name):
                        untracked_left += 1
                        logger.debug(
                            "Playit tunnel %s (%s) is not managed by this app; leaving untouched",
                            tunnel.id,
                            name,
                        )
                        continue
                    delete_exc: BaseException | None = None
                    deleted_ok = False
                    try:
                        async with _inventory_lock():
                            async with database.session_factory() as fresh:
                                rows = await SQLServerExposureRepository(
                                    fresh
                                ).list_playit_enabled()
                                panel = await SQLPanelExposureRepository(fresh).get()
                                existing = await fresh.scalars(_sa_select(ServerModel.id))
                                owners = {str(sid) for sid in existing}

                                def _is_protected_in_fresh(
                                    tid: str = tunnel.id,
                                    tname: str = name,
                                    fresh_rows=rows,
                                    fresh_owners=owners,
                                    fresh_panel=panel,
                                ) -> bool:
                                    for row in fresh_rows:
                                        if str(row.server_id) not in fresh_owners:
                                            continue
                                        for target in row.targets:
                                            if target.playit_tunnel_id == tid:
                                                return True
                                            if _managed_target_name(target) != tname:
                                                continue
                                            # If this target already points to a different
                                            # verified-alive tunnel in the same inventory,
                                            # this tunnel is a duplicate and must be swept.
                                            if (
                                                target.playit_tunnel_id
                                                and target.playit_tunnel_id in inventory_ids
                                            ):
                                                continue
                                            chosen_id = fallback_protected_by_name.get(tname)
                                            if chosen_id is None or chosen_id == tid:
                                                return True
                                    return bool(
                                        fresh_panel.method == PanelExposureMethod.PLAYIT_HTTP
                                        and fresh_panel.desired_state == DesiredState.ENABLED
                                        and (
                                            fresh_panel.playit_tunnel_id == tid
                                            or tname
                                            == f"{IDENTITY.temp_prefix_new}panel-{fresh_panel.id}"
                                        )
                                    )

                                if _is_protected_in_fresh():
                                    continue
                            deleted_ok = bool(
                                await client.delete_tunnel(resolved_secret, tunnel.id)
                            )
                    except Exception as exc:
                        delete_exc = exc
                        deleted_ok = False
                    if deleted_ok:
                        counts["remote_tunnels_deleted"] += 1
                        counts["deleted_count"] = counts["remote_tunnels_deleted"]
                        if tunnel.is_pending:
                            deleted_pending += 1
                        else:
                            deleted_allocated += 1
                    else:
                        reason = _delete_failure_reason(
                            delete_exc, client, str(tunnel.id), resolved_secret
                        )
                        counts["remote_tunnels_failed"] += 1
                        counts["failed_count"] = counts["remote_tunnels_failed"]
                        if len(failure_reasons) < 10:
                            failure_reasons.append(reason)
                        logger.warning(
                            "Orphan playit tunnel %s delete failed: %s", tunnel.id, reason
                        )
                failed_total = int(counts["remote_tunnels_failed"])
                if counts["remote_tunnels_deleted"] or untracked_left or failed_total:
                    logger.info(
                        "Orphan playit sweep deleted %d allocated and %d pending tunnels "
                        "(%d total, %d failed); %d untracked custom tunnels left untouched",
                        deleted_allocated,
                        deleted_pending,
                        counts["remote_tunnels_deleted"],
                        failed_total,
                        untracked_left,
                    )
                if failed_total:
                    logger.warning(
                        "Orphan playit sweep finished with %d failed delete(s): %s",
                        failed_total,
                        "; ".join(failure_reasons[:5]),
                    )
            except Exception as exc:
                logger.warning(
                    "Orphan playit remote sweep skipped: %s",
                    _redact_secret_text(str(exc)[:200], resolved_secret),
                )

        # Phase 3 (single short write transaction): re-verify orphans still
        # have no server row, delete their rows, and commit once.
        if orphan_exposure_ids:
            async with database.session_factory() as session:
                still_existing_rows = await session.execute(
                    _sa_select(ServerModel.id).where(ServerModel.id.in_(orphan_server_ids))
                )
                still_existing_ids = {
                    str(v) for v in still_existing_rows.scalars().all()
                }
                live_orphan_ids = orphan_server_ids - still_existing_ids
                if live_orphan_ids:
                    ids_result = await session.execute(
                        _sa_select(ServerExposureModel.id).where(
                            ServerExposureModel.server_id.in_(live_orphan_ids)
                        )
                    )
                    live_exposure_ids = [str(v) for v in ids_result.scalars().all()]
                    if live_exposure_ids:
                        await session.execute(
                            _sa_delete(ServerExposureTargetModel).where(
                                ServerExposureTargetModel.exposure_id.in_(live_exposure_ids)
                            )
                        )
                        deleted = await session.execute(
                            _sa_delete(ServerExposureModel).where(
                                ServerExposureModel.id.in_(live_exposure_ids)
                            )
                        )
                        await session.execute(
                            _sa_delete(ServerExposureGrantModel).where(
                                ServerExposureGrantModel.server_id.in_(live_orphan_ids)
                            )
                        )
                        await session.execute(
                            _sa_delete(ServerRegisteredPortModel).where(
                                ServerRegisteredPortModel.server_id.in_(live_orphan_ids)
                            )
                        )
                        await session.commit()
                        counts["exposure_rows_deleted"] = int(deleted.rowcount or 0)
    except Exception:
        logger.warning("Orphan playit reconciliation failed", exc_info=True)
    counts["deleted_count"] = counts["remote_tunnels_deleted"]
    counts["failed_count"] = counts["remote_tunnels_failed"]
    if (
        counts["exposure_rows_deleted"]
        or counts["remote_tunnels_deleted"]
        or counts["remote_tunnels_failed"]
    ):
        logger.info("Orphan playit reconciliation cleaned up: %s", counts)
    return counts


cleanup_orphan_playit_tunnels = reconcile_orphan_playit_tunnels


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _select_canonical_playit_tunnel(candidates: list[PlayitTunnelDto]) -> PlayitTunnelDto:
    """Pick the single canonical tunnel among matches: allocated first, then newest."""
    return max(
        candidates,
        key=lambda t: (
            not t.is_pending and not t.is_disabled and bool(t.display_address),
            not t.is_disabled,
            t.created_at or "",
            t.id or "",
        ),
    )


async def _reconcile_playit_tunnels() -> None:
    """Reconcile playit.gg inventory against persisted targets and heal drift."""
    try:
        pre_snapshot_targets: dict[
            str, tuple[str | None, str | None, ExposureStatus, datetime | None]
        ] = {}
        async with UnitOfWork() as uow:
            agent_repo: HostAgentRepository = SQLHostAgentRepository(uow.session)
            agent = await agent_repo.get()
            if not agent.is_claimed or not agent.secret_ciphertext:
                return

            try:
                secret_bytes = _panel_encryption().decrypt(agent.secret_ciphertext)
                secret_hex = secret_bytes.decode("utf-8")
            except Exception:
                return

            for pre_exp in await SQLServerExposureRepository(uow.session).list_playit_enabled():
                for pre_target in pre_exp.targets:
                    if pre_target.id:
                        pre_snapshot_targets[pre_target.id] = (
                            pre_target.playit_tunnel_id,
                            pre_target.public_address,
                            pre_target.status,
                            _as_utc(pre_target.updated_at),
                        )

        api_client = PlayitApiClient()
        snapshot_started_at = datetime.now(UTC)
        inventory = await _fetch_playit_inventory(api_client, secret_hex, include_list=True)
        tunnels_by_id = {t.id: t for t in inventory.tunnels if t.id}
        duplicate_tunnel_ids: list[str] = []

        async with _credential_transition(), UnitOfWork() as uow:
            current_agent = await SQLHostAgentRepository(uow.session).get()
            if current_agent.secret_ciphertext != agent.secret_ciphertext:
                return
            panel_repo = SQLPanelExposureRepository(uow.session)
            panel = await panel_repo.get()
            if (
                panel.method == PanelExposureMethod.PLAYIT_HTTP
                and panel.desired_state == DesiredState.ENABLED
                and (panel.status != ExposureStatus.ACTIVE or not panel.playit_tunnel_id)
            ):
                _active_host, internal_port = get_active_panel_bind()
                for t in inventory.tunnels:
                    if (
                        t.name == f"{IDENTITY.temp_prefix_new}panel-{panel.id}"
                        and t.local_port == internal_port
                        and _playit_port_type_matches(t.port_type, "tcp")
                        and t.id
                        and t.display_address
                        and not t.is_pending
                        and not t.is_disabled
                    ):
                        addr = t.display_address
                        address = f"http://{addr}" if not addr.startswith("http") else addr
                        panel.set_playit_tunnel(t.id)
                        panel.set_public_address(address)
                        panel.set_status(ExposureStatus.ACTIVE)
                        panel.set_error(None)
                        await panel_repo.save(panel)
                        break

            # Reconcile Server Exposures (including ACTIVE targets for drift healing)
            server_repo = SQLServerExposureRepository(uow.session)
            exposures = await server_repo.list_playit_enabled()
            for exposure in exposures:
                changed = False
                for target in exposure.targets:
                    if (
                        target.error_code == PENDING_START_CODE
                        or target.status == ExposureStatus.DISABLED
                    ):
                        continue
                    # Never apply a snapshot taken before this target was created or mutated.
                    target_updated = _as_utc(target.updated_at)
                    if target_updated is not None and target_updated > snapshot_started_at:
                        continue
                    current_state = (
                        target.playit_tunnel_id,
                        target.public_address,
                        target.status,
                        target_updated,
                    )
                    if target.id and pre_snapshot_targets.get(target.id) != current_state:
                        continue

                    owner_name = _managed_target_name(target)
                    stored_id = target.playit_tunnel_id
                    if stored_id and stored_id in tunnels_by_id:
                        live = tunnels_by_id[stored_id]
                        if not live.is_pending and not live.is_disabled and live.display_address:
                            if (
                                target.status != ExposureStatus.ACTIVE
                                or target.public_address != live.display_address
                            ):
                                target.mark_active(live.display_address)
                                changed = True
                        elif live.disabled_reason == "over-port-limit":
                            if (
                                target.status != ExposureStatus.ERROR
                                or target.error_code != "PLAYIT_ALLOCATION_FULL"
                            ):
                                target.mark_error(
                                    code="PLAYIT_ALLOCATION_FULL",
                                    message="playit.gg tunnel allocation limit reached.",
                                )
                                changed = True
                        else:
                            if target.status == ExposureStatus.ACTIVE or target.public_address:
                                target.set_public_address(None)
                                target.mark_starting()
                                target.set_error(
                                    "PLAYIT_TUNNEL_CREATION_PENDING",
                                    "Tunnel exists on playit.gg but is not allocated yet.",
                                )
                                changed = True
                        for other in inventory.tunnels:
                            if (
                                other.id
                                and other.id != stored_id
                                and other.name == owner_name
                            ):
                                duplicate_tunnel_ids.append(other.id)
                        continue

                    # Stored tunnel ID is None or absent from the fresh inventory.
                    matching = [
                        t
                        for t in inventory.tunnels
                        if t.name == owner_name
                        and t.id
                        and (t.local_port == target.local_port or t.local_port == 0)
                        and _playit_port_type_matches(t.port_type, target.protocol)
                    ]
                    allocated = [
                        t
                        for t in matching
                        if not t.is_pending and not t.is_disabled and t.display_address
                    ]
                    if allocated:
                        chosen = _select_canonical_playit_tunnel(allocated)
                        target.playit_tunnel_id = chosen.id
                        target.mark_active(chosen.display_address)
                        changed = True
                        for other in matching:
                            if other.id and other.id != chosen.id:
                                duplicate_tunnel_ids.append(other.id)
                    elif matching:
                        chosen = _select_canonical_playit_tunnel(matching)
                        target.playit_tunnel_id = chosen.id
                        if chosen.disabled_reason == "over-port-limit":
                            target.mark_error(
                                code="PLAYIT_ALLOCATION_FULL",
                                message="playit.gg tunnel allocation limit reached.",
                            )
                        else:
                            target.set_public_address(None)
                            target.mark_starting()
                            target.set_error(
                                "PLAYIT_TUNNEL_CREATION_PENDING",
                                "Tunnel exists on playit.gg but is not allocated yet.",
                            )
                        changed = True
                        for other in matching:
                            if other.id and other.id != chosen.id:
                                duplicate_tunnel_ids.append(other.id)
                    elif (
                        target.status == ExposureStatus.ACTIVE
                        or target.playit_tunnel_id
                        or target.public_address
                    ):
                        target.playit_tunnel_id = None
                        target.set_public_address(None)
                        target.mark_error(
                            code="PLAYIT_TUNNEL_MISSING",
                            message=(
                                "The playit.gg tunnel for this target was not found remotely. "
                                "Click Reconcile or re-enable exposure to recreate it."
                            ),
                        )
                        changed = True

                if changed:
                    _fold_aggregate(exposure)
                    await server_repo.save(exposure)

            await uow.commit()

        if duplicate_tunnel_ids:
            unique_dups = list(dict.fromkeys(duplicate_tunnel_ids))
            await _delete_playit_tunnel_ids(api_client, secret_hex, unique_dups)

        await reconcile_orphan_playit_tunnels(secret_hex=secret_hex, api_client=api_client)
    except Exception as exc:
        logger.debug("Playit background tunnel reconciliation skipped/failed: %s", exc)


async def _persist_panel_status(status: ExposureStatus) -> None:
    async with _panel_exposure_lock():
        await _persist_panel_status_locked(status)


async def _persist_panel_status_locked(status: ExposureStatus) -> None:
    try:
        sup = get_cloudflared_supervisor()
        async with UnitOfWork() as uow:
            repo: PanelExposureRepository = SQLPanelExposureRepository(uow.session)
            panel = await repo.get()
            if (
                panel.desired_state == DesiredState.DISABLED
                or panel.method != PanelExposureMethod.CLOUDFLARE_TUNNEL
            ):
                return
            # An enabled exposure must never silently revert to STOPPED from an old stop callback.
            if status == ExposureStatus.STOPPED:
                return
            # Never downgrade an already-ACTIVE tunnel with a public address back to STARTING.
            if (
                status == ExposureStatus.STARTING
                and panel.status == ExposureStatus.ACTIVE
                and panel.public_address
            ):
                return
            # A stale STARTING callback queued on this lock must not revert a
            # terminal/non-initial state recorded by a later callback.
            if status == ExposureStatus.STARTING and panel.status in (
                ExposureStatus.ERROR,
                ExposureStatus.RECLAIM_REQUIRED,
                ExposureStatus.ACTIVE,
                ExposureStatus.DEGRADED,
            ):
                return
            panel.set_status(status)
            if status == ExposureStatus.RECLAIM_REQUIRED:
                panel.set_error(
                    "RECLAIM_REQUIRED",
                    getattr(sup, "error_message", None)
                    or "cloudflared reported an invalid/revoked tunnel token",
                )
            elif status == ExposureStatus.ERROR:
                if (
                    panel.method == PanelExposureMethod.CLOUDFLARE_TUNNEL
                    and panel.cloudflare_tunnel_id == "quick"
                ):
                    panel.set_public_address(None)
                panel.set_error(
                    getattr(sup, "error_code", None) or "CLOUDFLARED_ERROR",
                    getattr(sup, "error_message", None)
                    or "cloudflared exited unexpectedly or failed health check",
                )
            elif status == ExposureStatus.ACTIVE:
                panel.set_error(None)
            await repo.save(panel)
            await uow.commit()
    except Exception:
        logger.exception("Failed to persist panel status %s", status.value)


async def _persist_panel_quick_url(url: str) -> None:
    """Persist ephemeral Quick Tunnel HTTPS URL once parsed from cloudflared output."""
    async with _panel_exposure_lock():
        await _persist_panel_quick_url_locked(url)


async def _persist_panel_quick_url_locked(url: str) -> None:
    try:
        async with UnitOfWork() as uow:
            repo: PanelExposureRepository = SQLPanelExposureRepository(uow.session)
            panel = await repo.get()
            if (
                panel.desired_state == DesiredState.DISABLED
                or panel.method != PanelExposureMethod.CLOUDFLARE_TUNNEL
            ):
                return
            panel.set_public_address(url)
            panel.set_status(ExposureStatus.ACTIVE)
            panel.set_error(None)
            await repo.save(panel)
            await uow.commit()
    except Exception:
        logger.exception("Failed to persist panel quick tunnel URL %s", url)


def _make_persist_server_cloudflare_status(
    server_id: str,
    branch_name: str = "main",
) -> Callable[[ExposureStatus], Awaitable[None]]:
    async def _persist_status(status: ExposureStatus) -> None:
        try:
            async with _server_route_lock(server_id), UnitOfWork() as uow:
                repo: ServerExposureRepository = SQLServerExposureRepository(uow.session)
                exposure = await repo.get(server_id, branch_name=branch_name)
                if (
                    exposure is None
                    or exposure.desired_state == DesiredState.DISABLED
                    or exposure.method != ExposureMethod.CLOUDFLARE_TCP
                    or _is_pending_start(exposure)
                ):
                    return
                for target in exposure.targets:
                    if target.status != ExposureStatus.DISABLED:
                        if status == ExposureStatus.ACTIVE:
                            if target.public_address:
                                target.mark_active(target.public_address)
                            else:
                                target.mark_starting()
                        elif status == ExposureStatus.RECLAIM_REQUIRED:
                            target.mark_reclaim_required(
                                code="RECLAIM_REQUIRED",
                                message="cloudflared reported an invalid/revoked tunnel token",
                            )
                        elif status == ExposureStatus.DEGRADED:
                            target.mark_degraded()
                        elif status == ExposureStatus.ERROR:
                            target.mark_error(
                                code="CLOUDFLARED_CRASHED",
                                message="cloudflared process crashed or failed health check",
                            )
                        elif status == ExposureStatus.STARTING:
                            target.mark_starting()
                        elif status == ExposureStatus.STOPPED:
                            target.mark_stopped()
                _fold_aggregate(exposure)
                await repo.save(exposure)
                await uow.commit()
        except Exception:
            logger.exception(
                "Failed to persist server %s cloudflare status %s",
                server_id,
                status.value,
            )

    return _persist_status


async def _persist_playit_status(status: ExposureStatus) -> None:
    try:
        supervisor = get_playit_supervisor()
        sup_error_code = getattr(supervisor, "error_code", None)
        sup_error_message = getattr(supervisor, "error_message", None)
        async with _credential_transition(), UnitOfWork() as uow:
            # Targeted column update only: a full-row save from a stale
            # snapshot could resurrect claim/secret fields changed meanwhile.
            from sqlalchemy import update as _sa_update

            from app.modules.exposure.infrastructure.models import HostPlayitAgentModel

            agent = await SQLHostAgentRepository(uow.session).get()
            update_result = await uow.session.execute(
                _sa_update(HostPlayitAgentModel)
                .where(HostPlayitAgentModel.id == agent.id)
                .values(
                    process_status=exposure_status_to_process_status(status).value,
                )
            )
            if not update_result.rowcount:
                agent.set_process_status(exposure_status_to_process_status(status))
                await SQLHostAgentRepository(uow.session).save(agent)
            await uow.session.flush()

            server_repo: ServerExposureRepository = SQLServerExposureRepository(uow.session)
            exposures = await server_repo.list_playit_enabled()
            for exposure in exposures:
                for target in exposure.targets:
                    if target.error_code == PENDING_START_CODE:
                        continue
                    if target.status == ExposureStatus.DISABLED:
                        continue
                    try:
                        if status == ExposureStatus.ACTIVE:
                            if target.public_address:
                                target.mark_active(target.public_address)
                            else:
                                target.mark_starting()
                        elif status == ExposureStatus.STARTING:
                            target.mark_starting()
                            target.set_error(None)
                        elif status == ExposureStatus.RECLAIM_REQUIRED:
                            target.mark_reclaim_required(
                                code="RECLAIM_REQUIRED",
                                message=sup_error_message
                                or "playit.gg reported an invalid or revoked agent secret",
                            )
                        elif status == ExposureStatus.DEGRADED:
                            target.mark_degraded()
                        elif status == ExposureStatus.ERROR:
                            target.mark_error(
                                code=sup_error_code or "AGENT_CRASHED",
                                message=sup_error_message or "playit agent process crashed",
                            )
                        elif status == ExposureStatus.CLAIM_REQUIRED:
                            target.mark_claim_required(
                                code="CLAIM_REQUIRED",
                                message=sup_error_message
                                or "playit.gg host agent claim required before tunnel activation",
                            )
                        elif status == ExposureStatus.STOPPED:
                            target.mark_stopped()
                    except InvalidValueError:
                        # One unmigratable target must not abort the whole
                        # status write (including the agent row above).
                        logger.warning(
                            "Skipping playit status %s for target %s",
                            status.value,
                            target.id,
                        )
                        continue
                _fold_aggregate(exposure)
                await server_repo.save(exposure)

            panel_repo: PanelExposureRepository = SQLPanelExposureRepository(uow.session)
            panel = await panel_repo.get()
            if (
                panel.method == PanelExposureMethod.PLAYIT_HTTP
                and panel.desired_state == DesiredState.ENABLED
            ):
                downgrade_starting = (
                    status == ExposureStatus.STARTING
                    and panel.status == ExposureStatus.ACTIVE
                    and bool(panel.public_address)
                )
                effective_status = status
                if status == ExposureStatus.ACTIVE and not panel.public_address:
                    effective_status = ExposureStatus.STARTING
                if not downgrade_starting:
                    panel.set_status(effective_status)
                if downgrade_starting or effective_status == ExposureStatus.ACTIVE:
                    panel.set_error(None)
                elif status == ExposureStatus.RECLAIM_REQUIRED:
                    panel.set_error(
                        "RECLAIM_REQUIRED",
                        sup_error_message
                        or "playit.gg reported an invalid or revoked agent secret",
                    )
                elif status == ExposureStatus.ERROR:
                    panel.set_error(
                        sup_error_code or "AGENT_CRASHED",
                        sup_error_message or "playit agent process crashed",
                    )
                elif status == ExposureStatus.CLAIM_REQUIRED:
                    panel.set_error(
                        "CLAIM_REQUIRED",
                        sup_error_message
                        or "playit.gg host agent claim required before panel tunnel activation",
                    )
                await panel_repo.save(panel)

            await uow.commit()
    except Exception:
        logger.exception("Failed to persist playit status %s", status.value)


async def _handle_playit_claimed_secret(secret: str, expected_code: str | None = None) -> None:
    """Invoked when PlayitAgentSupervisor captures the secret key from claim exchange."""
    async with _playit_supervisor_lock():
        try:
            secret_bytes = secret.strip().encode("utf-8")
            ciphertext = _panel_encryption().encrypt(secret_bytes)

            from app.api.deps import get_event_bus

            event_bus = None
            try:
                event_bus = await get_event_bus()
            except RuntimeError:
                event_bus = None

            async with UnitOfWork(event_bus) as uow:
                repo: HostAgentRepository = SQLHostAgentRepository(uow.session)
                agent = await repo.get()
                if not agent.claim_code or (
                    expected_code is not None and agent.claim_code != expected_code
                ):
                    return
                agent.store_secret(ciphertext)
                agent.set_process_status(AgentProcessStatus.STARTING)
                await repo.save(agent)
                for event in agent.collect_events():
                    uow.add_event(event)
                await uow.commit()

            logger.info("Host playit agent secret encrypted and persisted to database")

            # Now start the daemon with the newly encrypted secret
            await get_playit_supervisor().restart(
                secret=secret_bytes,
                on_status=_persist_playit_status,
                on_reconcile=_reconcile_playit_tunnels,
            )
        except Exception as exc:
            logger.exception("Failed to handle playit claimed secret: %s", exc)


class ReconcileExposureCommand(Command):
    idempotency_key: IdempotencyKey = Field(default_factory=IdempotencyKey)
    scope: str = "server"
    actor_id: str = ""


class ReconcileExposureHandler(CommandHandler[ReconcileExposureCommand]):
    """Manual reconciliation trigger (route #4). Recomputes derived state."""

    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

    async def handle(self, _command: ReconcileExposureCommand) -> CommandResult:
        post_commit: list[callable] = []

        async with UnitOfWork(self._event_bus) as uow:
            repo: ServerExposureRepository = SQLServerExposureRepository(uow.session)
            agent_repo: HostAgentRepository = SQLHostAgentRepository(uow.session)
            agent = await agent_repo.get()

            playit_sync_exposures: list[ServerExposure] = []
            exposures = await repo.list()
            for exposure in exposures:
                is_branch_enabled = exposure.branch_name != "main" and (
                    exposure.desired_state == DesiredState.ENABLED
                )
                if is_branch_enabled:
                    server_repo = SQLServerRepository(uow.session)
                    server = await server_repo.get(ServerId(exposure.server_id))
                    if not server:
                        continue
                    try:
                        ctx = await resolve_server_branch_exposure_context(
                            uow.session, server, exposure.branch_name
                        )
                    except NotFoundError:
                        continue
                    if not _is_runtime_up(ctx) or any(
                        t.local_port != _allocated_target_port(ctx, t)
                        for t in exposure.targets
                    ):
                        continue
                if (
                    exposure.desired_state == DesiredState.ENABLED
                    and exposure.method == ExposureMethod.PLAYIT
                    and not _is_pending_start(exposure)
                ):
                    playit_sync_exposures.append(exposure)
                elif (
                    exposure.desired_state == DesiredState.ENABLED
                    and exposure.method == ExposureMethod.PORT_FORWARD
                ):

                    def _make_reconcile_upnp(exp=exposure):
                        async def _act():
                            async with _provider_io(exp):
                                for target in exp.targets:
                                    if target.status != ExposureStatus.PENDING_START:
                                        await _activate_forward(exp, target)
                            _fold_aggregate(exp)
                            async with UnitOfWork() as post_uow:
                                p_repo = SQLServerExposureRepository(post_uow.session)
                                await p_repo.save(exp)
                                await post_uow.commit()

                        return _act

                    post_commit.append(_RouteWork(exposure).guard(_make_reconcile_upnp()))
                elif (
                    exposure.desired_state == DesiredState.ENABLED
                    and exposure.method == ExposureMethod.CLOUDFLARE_TCP
                    and exposure.has_cloudflare_credentials
                ):
                    sup_key = _exposure_supervisor_key(exposure.server_id, exposure.branch_name)
                    srv_supervisor = get_server_cloudflared_supervisor(sup_key)
                    should_start = (
                        exposure.aggregate_status != ExposureStatus.RECLAIM_REQUIRED
                        and exposure.aggregate_status != ExposureStatus.PENDING_START
                        and not srv_supervisor.is_running
                    )
                    if should_start:

                        def _make_reconcile_cf(
                            sid=exposure.server_id,
                            bname=exposure.branch_name,
                            skey=sup_key,
                            ctext=exposure.cloudflare_token_ciphertext,
                        ):
                            async def _act():
                                sup = get_server_cloudflared_supervisor(skey)
                                if sup.is_running:
                                    return
                                try:
                                    plaintext = _panel_encryption().decrypt(ctext)
                                    on_status = _make_persist_server_cloudflare_status(
                                        sid, branch_name=bname
                                    )
                                    await sup.start(plaintext, on_status=on_status)
                                except Exception:
                                    logger.exception(
                                        "Failed to decrypt server cloudflare token on reconcile"
                                    )

                            return _act

                        post_commit.append(_RouteWork(exposure).guard(_make_reconcile_cf()))
                elif (
                    exposure.desired_state == DesiredState.DISABLED
                    and exposure.method == ExposureMethod.CLOUDFLARE_TCP
                ):
                    sup_key = _exposure_supervisor_key(exposure.server_id, exposure.branch_name)
                    srv_supervisor = get_server_cloudflared_supervisor(sup_key)
                    if srv_supervisor.is_running:
                        post_commit.append(_RouteWork(exposure).guard(srv_supervisor.stop))
                _fold_aggregate(exposure)
                await repo.save(exposure)

            desired_running = await compute_desired_agent_running(uow.session)
            if desired_running != agent.desired_agent_running:
                agent.set_desired_agent_running(desired_running)
                await agent_repo.save(agent)

            supervisor = get_playit_supervisor()
            if desired_running and agent.is_claimed and agent.secret_ciphertext:
                if not supervisor.is_running:

                    def _make_reconcile_playit(ctext=agent.secret_ciphertext):
                        async def _act():
                            sup = get_playit_supervisor()
                            if sup.is_running:
                                return
                            try:
                                async with _playit_supervisor_lock():
                                    async with UnitOfWork() as fresh:
                                        live = await SQLHostAgentRepository(fresh.session).get()
                                        if live.secret_ciphertext != ctext or not (
                                            await compute_desired_agent_running(fresh.session)
                                        ):
                                            return
                                    secret_bytes = _panel_encryption().decrypt(ctext)
                                    await sup.start(
                                        secret_bytes,
                                        on_status=_persist_playit_status,
                                        on_secret=_handle_playit_claimed_secret,
                                        on_reconcile=_reconcile_playit_tunnels,
                                    )
                            except Exception:
                                logger.exception("Failed to decrypt secret on reconcile")

                        return _act

                    post_commit.append(_make_reconcile_playit())

                def _make_reconcile_playit_targets(
                    ctext=agent.secret_ciphertext,
                    exps=tuple(playit_sync_exposures),
                ):
                    async def _act():
                        await _reconcile_playit_tunnels()
                        if not exps:
                            return
                        try:
                            secret_bytes = _panel_encryption().decrypt(ctext)
                        except Exception:
                            return
                        for exp in exps:

                            async def _sync_if_missing(exp_ref=exp, s=secret_bytes):
                                async with UnitOfWork() as check_uow:
                                    live_exp = await SQLServerExposureRepository(
                                        check_uow.session
                                    ).get(exp_ref.server_id, branch_name=exp_ref.branch_name)
                                if (
                                    live_exp is None
                                    or live_exp.desired_state != DesiredState.ENABLED
                                    or live_exp.method != ExposureMethod.PLAYIT
                                    or _is_pending_start(live_exp)
                                ):
                                    return
                                needs_sync = any(
                                    t.status != ExposureStatus.DISABLED
                                    and t.error_code != PENDING_START_CODE
                                    and (
                                        t.status != ExposureStatus.ACTIVE
                                        or not t.playit_tunnel_id
                                        or not t.public_address
                                    )
                                    for t in live_exp.targets
                                )
                                if not needs_sync:
                                    return
                                async with _provider_io(live_exp):
                                    await _sync_server_playit_targets(
                                        live_exp.server_id, live_exp, s
                                    )
                                _fold_aggregate(live_exp)
                                async with UnitOfWork() as save_uow:
                                    await SQLServerExposureRepository(save_uow.session).save(
                                        live_exp
                                    )
                                    await save_uow.commit()

                            await _RouteWork(exp).guard(_sync_if_missing)()

                    return _act

                post_commit.append(_make_reconcile_playit_targets())
            elif not desired_running and supervisor.is_running:
                post_commit.append(lambda: _stop_playit_supervisor_if_idle())

            await self._reconcile_panel(uow, post_commit)
            await uow.commit()

        for action in post_commit:
            try:
                await action()
            except Exception:
                logger.exception("Post-commit reconcile action failed")

        return CommandResult(success=True, data={"reconciled": True})

    async def _reconcile_panel(self, uow: UnitOfWork, post_commit: list[callable]) -> None:
        """Restore the panel exposure runtime state from the persisted desired state.

        Uses only the stored aggregate (desired_state, method, credentials):
          - ENABLED + cloudflare_tunnel (quick) -> restart ephemeral quick tunnel.
          - ENABLED + cloudflare_tunnel (token/legacy) + stored credentials
            -> restart the supervised child.
          - ENABLED + port_forward -> verify bind & restore UPnP port mapping if
            bound on a non-loopback address (clears BIND_MISMATCH after restart).
          - RECLAIM_REQUIRED -> leave it; the owner must provide a new token.
          - DISABLED -> ensure the child is stopped.
        """
        repo: PanelExposureRepository = SQLPanelExposureRepository(uow.session)
        panel = await repo.get()
        supervisor = get_cloudflared_supervisor()

        if (
            panel.method == PanelExposureMethod.CLOUDFLARE_TUNNEL
            and panel.desired_state == DesiredState.ENABLED
        ):
            if panel.status == ExposureStatus.RECLAIM_REQUIRED:
                return
            if supervisor.is_running:
                return
            if panel.cloudflare_tunnel_id == "quick":
                local_target = local_panel_ingress_target()

                def _make_panel_quick(target=local_target):
                    async def _act():
                        sup = get_cloudflared_supervisor()
                        if sup.is_running:
                            return
                        if hasattr(sup, "start_quick"):
                            await sup.start_quick(
                                target,
                                on_status=_persist_panel_status,
                                on_url=_persist_panel_quick_url,
                            )

                    return _act

                post_commit.append(_RouteWork(panel).guard(_make_panel_quick()))
            elif panel.has_cloudflare_credentials:
                is_token_mode = panel.cloudflare_tunnel_id == "token"

                def _make_panel_cf(
                    ctext=panel.cloudflare_token_ciphertext,
                    tok_mode=is_token_mode,
                ):
                    async def _act():
                        sup = get_cloudflared_supervisor()
                        if sup.is_running:
                            return
                        try:
                            plaintext = _panel_encryption().decrypt(ctext)
                            if tok_mode and hasattr(sup, "start_token"):
                                await sup.start_token(plaintext, on_status=_persist_panel_status)
                            else:
                                await sup.start(plaintext, on_status=_persist_panel_status)
                        except Exception:
                            logger.exception(
                                "Failed to decrypt panel cloudflare token on reconcile"
                            )

                    return _act

                post_commit.append(_RouteWork(panel).guard(_make_panel_cf()))
        elif (
            panel.method == PanelExposureMethod.PORT_FORWARD
            and panel.desired_state == DesiredState.ENABLED
        ):
            active_host, _ = get_active_panel_bind()
            if not _is_loopback_bind_host(active_host):
                ext_port = panel.external_port
                eb = self._event_bus

                def _make_panel_upnp(port=ext_port, bus=eb):
                    async def _act():
                        await SetPanelExposureHandler(bus)._handle_locked(
                            SetPanelExposureCommand(
                                method="port_forward",
                                desired_state="ENABLED",
                                external_port=port,
                            )
                        )

                    return _act

                post_commit.append(_RouteWork(panel).guard(_make_panel_upnp()))
        elif (
            panel.method == PanelExposureMethod.CLOUDFLARE_TUNNEL
            and panel.desired_state == DesiredState.DISABLED
        ):
            post_commit.append(_RouteWork(panel).guard(supervisor.stop))


async def reconcile_panel_exposure_on_startup(event_bus: EventBus) -> None:
    """Reconcile persisted Panel Exposure state on backend startup.

    Ensures:
      - ``port_forward`` left in ``BIND_MISMATCH`` clears automatically once the
        backend restarts bound to ``0.0.0.0`` (or re-validates UPnP mapping).
      - ``cloudflare_tunnel`` resumes automatically in Permanent Token or Quick
        Preview mode when ``desired_state == ENABLED``.
    """
    async with _panel_exposure_lock():
        await _restore_panel_locked(event_bus)


async def _restore_panel_locked(event_bus):
    async with UnitOfWork() as uow:
        repo = SQLPanelExposureRepository(uow.session)
        panel = await repo.get()

    if panel.desired_state != DesiredState.ENABLED:
        return

    if panel.method == PanelExposureMethod.PORT_FORWARD:
        active_host, _ = get_active_panel_bind()
        if not _is_loopback_bind_host(active_host):
            await SetPanelExposureHandler(event_bus)._handle_locked(
                SetPanelExposureCommand(
                    method="port_forward",
                    desired_state="ENABLED",
                    external_port=panel.external_port,
                )
            )
    elif (
        panel.method == PanelExposureMethod.CLOUDFLARE_TUNNEL
        and panel.status != ExposureStatus.RECLAIM_REQUIRED
    ):
        supervisor = get_cloudflared_supervisor()
        if supervisor.is_running:
            return
        if panel.cloudflare_tunnel_id == "quick":
            await supervisor.start_quick(
                local_panel_ingress_target(),
                on_status=_persist_panel_status,
                on_url=_persist_panel_quick_url,
            )
        elif panel.has_cloudflare_credentials and panel.cloudflare_token_ciphertext:
            plaintext = _panel_encryption().decrypt(panel.cloudflare_token_ciphertext)
            if panel.cloudflare_tunnel_id == "token":
                await supervisor.start_token(plaintext, on_status=_persist_panel_status)
            else:
                await supervisor.start(plaintext, on_status=_persist_panel_status)


def _fold_aggregate(exposure: ServerExposure) -> None:
    """Recompute the derived aggregate_status cache.

    desired_state=DISABLED overrides every target status (§4.3). For an
    ENABLED exposure the approved precedence applies; NO_TARGETS for an
    enabled exposure is rejected at the API layer, so an enabled fold always
    sees one or more targets.
    """
    if exposure.desired_state == DesiredState.DISABLED:
        exposure.set_aggregate_status(ExposureStatus.DISABLED)
        return
    statuses = [t.status for t in exposure.targets]
    if not statuses:
        # Enabled with no provisioned port/target yet: saved, waiting for start.
        if exposure.aggregate_status != ExposureStatus.ERROR:
            exposure.set_aggregate_status(ExposureStatus.PENDING_START)
        return
    folded = aggregate_precedence(statuses)
    exposure.set_aggregate_status(folded)


async def reconcile_pending_exposure_on_start(
    server_id: str,
    branch_name: str = "main",
    *,
    event_bus: EventBus | None = None,
) -> bool:
    """Activate a saved exposure once its container has started.

    Returns True when a pending exposure was found and activation ran.
    Activation failures are recorded on the exposure targets as a readable
    error instead of raising into the container-start lifecycle.
    """
    async with _server_route_lock(server_id):
        return await _activate_pending_locked(server_id, branch_name, event_bus)


async def _activate_pending_locked(server_id, branch_name, event_bus):
    eff_branch = (branch_name or "main").strip() or "main"
    async with UnitOfWork(event_bus) as uow:
        exposure = await SQLServerExposureRepository(uow.session).get(
            server_id, branch_name=eff_branch
        )
        if exposure is None or exposure.desired_state != DesiredState.ENABLED:
            return False
        method = exposure.method
        drift = False
        if eff_branch != "main":
            server = await SQLServerRepository(uow.session).get(ServerId(server_id))
            if not server:
                return False
            ctx = await resolve_server_branch_exposure_context(uow.session, server, eff_branch)
            if not _is_runtime_up(ctx) or not ctx["game_port"]:
                return False
            drift = any(t.local_port != _allocated_target_port(ctx, t) for t in exposure.targets)
        if not drift and not _is_pending_start(exposure):
            return False
        cf_mode = exposure.cloudflare_mode
        cf_token = ""
        if exposure.cloudflare_token_ciphertext:
            try:
                cf_token = (
                    _panel_encryption()
                    .decrypt(exposure.cloudflare_token_ciphertext)
                    .decode("utf-8")
                )
            except Exception:
                cf_token = ""
        java = next((t for t in exposure.targets if t.service_type == ServiceType.JAVA), None)
        hostname = (
            _manual_java_host(exposure) or ""
            if method == ExposureMethod.PORT_FORWARD
            else next((t.public_address for t in exposure.targets if t.public_address), "")
        )
        cmd = SetServerExposureCommand(
            server_id=server_id,
            branch_name=eff_branch,
            method=method.value,
            desired_state="ENABLED",
            cloudflare_mode=cf_mode if method == ExposureMethod.CLOUDFLARE_TCP else None,
            cloudflare_token=cf_token,
            hostname=hostname.split("://", 1)[-1].split("/", 1)[0].split(":")[0]
            if hostname
            else "",
            subdomain_prefix=exposure.subdomain_prefix,
            base_domain=exposure.base_domain,
            srv_record_enabled=exposure.srv_record_enabled,
            external_port=(
                _extract_target_external_port(java)
                if method == ExposureMethod.PORT_FORWARD and java and java.public_address
                else None
            ),
            acknowledged_warning=True,
            actor_id="container-start",
        )
    if drift and method == ExposureMethod.CLOUDFLARE_TCP and exposure.cloudflare_tunnel_id:
        # A connector credential cannot change remotely managed ingress.
        route = await _disable_server_route(server_id, eff_branch, event_bus=event_bus, defer=True)
        _require_routes_detached(route)
        if route is None:
            return False
        route.clear_cloudflare_credentials()
        for target in route.targets:
            if target.service_type == ServiceType.JAVA:
                target.set_local_port(ctx["game_port"])
            target.mark_error(
                "INGRESS_CHANGED", "Branch port changed. Reconfigure Cloudflare ingress."
            )
        _fold_aggregate(route)
        async with UnitOfWork(event_bus) as uow:
            await SQLServerExposureRepository(uow.session).save(route)
            await uow.commit()
        return False
    try:
        result = await SetServerExposureHandler(event_bus or EventBus())._handle_locked(cmd)
        if not result.success:
            raise ConflictError(result.error or "Exposure activation failed after container start.")
    except Exception as exc:
        logger.warning(
            "Deferred exposure activation failed for %s:%s: %s", server_id, eff_branch, exc
        )
        message = (
            f"Could not activate the saved tunnel when the server started: {exc}. "
            "Open Network & Public Exposure to review and retry."
        )
        async with UnitOfWork(event_bus) as uow:
            repo = SQLServerExposureRepository(uow.session)
            current = await repo.get(server_id, branch_name=eff_branch)
            if current is not None:
                for t in current.targets:
                    if t.error_code == PENDING_START_CODE:
                        with contextlib.suppress(Exception):
                            t.mark_error(code="ACTIVATION_FAILED", message=message)
                if not current.targets:
                    current.set_aggregate_status(ExposureStatus.ERROR)
                else:
                    _fold_aggregate(current)
                await repo.save(current)
                await uow.commit()
        return True
    return True


def _agent_payload(agent: HostPlayitAgent) -> dict:
    code = agent.claim_code if agent.has_active_claim else None
    return {
        "claimed": agent.is_claimed,
        "process_status": agent.process_status.value,
        "desired_agent_running": agent.desired_agent_running,
        "last_health_at": agent.last_health_at.isoformat() if agent.last_health_at else None,
        "claim_active": bool(code),
        "claim_code": code,
        "claim_url": f"https://playit.gg/claim/{code}" if code else None,
        "claim_expires_at": agent.claim_expires_at.isoformat() if agent.claim_expires_at else None,
    }


def _panel_payload(
    panel: PanelExposure,
    access_mode: AccessMode | str = AccessMode.LOCAL,
) -> dict:
    is_port_forward = panel.method == PanelExposureMethod.PORT_FORWARD
    is_playit = panel.method == PanelExposureMethod.PLAYIT_HTTP
    is_enabled = panel.desired_state == DesiredState.ENABLED
    sec_advisory = None
    mode_str = access_mode.value if isinstance(access_mode, AccessMode) else str(access_mode)

    if is_port_forward and is_enabled:
        if mode_str.upper() == "LOCAL":
            sec_advisory = (
                "Port forwarding exposes the panel over unencrypted HTTP while Access Mode "
                "is LOCAL. Open self-registration is exposed to the public Internet! Switch to "
                "GLOBAL (Invite-Only) mode in Settings -> Access to secure the instance."
            )
        else:
            sec_advisory = (
                "Port forwarding exposes the panel over unencrypted HTTP. "
                "Ensure credentials are not transmitted across untrusted public networks."
            )
    elif is_playit and is_enabled:
        sec_advisory = (
            "Playit.gg free tier exposes the panel over raw TCP (HTTP). Credentials are "
            "transmitted without TLS encryption. For encrypted HTTPS access, switch to "
            "Cloudflare Tunnel or upgrade to Playit Premium."
        )

    fix_hint = None
    auto_fixed = False
    if panel.error_code == "BIND_MISMATCH":
        auto_fixed = True
        fix_hint = (
            "Panel bind address updated to 0.0.0.0 in config/settings.yaml. "
            "Restart the panel for this to take effect, then port forwarding will activate."
        )
    elif panel.error_code in ("CGNAT_DETECTED", "DOUBLE_NAT_DETECTED"):
        fix_hint = (
            "Your ISP or upstream router uses CGNAT / Double-NAT (non-public WAN IP). "
            "Switch to Cloudflare Tunnel or playit.gg instead."
        )
    elif panel.error_code in ("UPNP_UNSUPPORTED", "UPNP_TIMEOUT"):
        fix_hint = (
            "Enable UPnP in your router settings, forward the port manually, "
            "or switch to Cloudflare Tunnel / playit.gg."
        )
    elif panel.error_code == "CLOUDFLARED_NOT_FOUND":
        fix_hint = "Install the cloudflared binary on this host and retry."
    elif panel.error_code in ("DENY_LIST_VIOLATION", "INVALID_PORT"):
        fix_hint = (
            "Choose an unreserved port between 1024 and 65535 "
            "(or leave blank to default to the panel port)."
        )

    return {
        "method": panel.method.value,
        "desired_state": panel.desired_state.value,
        "status": panel.status.value,
        "public_address": panel.public_address,
        "tls": not (is_port_forward or is_playit),
        "protocol": "http" if (is_port_forward or is_playit) else "https",
        "external_port": panel.external_port,
        "cloudflare_tunnel_id": panel.cloudflare_tunnel_id,
        "has_cloudflare_credentials": bool(panel.cloudflare_token_ciphertext),
        "ephemeral": bool(
            panel.method == PanelExposureMethod.CLOUDFLARE_TUNNEL
            and panel.cloudflare_tunnel_id == "quick"
        ),
        "playit_tunnel_id": panel.playit_tunnel_id,
        "upnp_last_result": panel.upnp_last_result,
        "error_code": panel.error_code,
        "error_message": panel.error_message,
        "fix_hint": fix_hint,
        "auto_fixed": auto_fixed,
        "security_advisory": sec_advisory,
    }


def _target_payload(
    target: ServerExposureTarget,
    *,
    method: ExposureMethod | None = None,
) -> dict:
    dashboard_url = None
    setup_instructions = None
    if (
        method == ExposureMethod.PLAYIT
        and target.status in (ExposureStatus.STARTING, ExposureStatus.ACTIVE)
        and not target.public_address
    ):
        dashboard_url = "https://playit.gg/account/tunnels"
        st_name = target.service_type.value.capitalize()
        proto_name = target.protocol.value.upper()
        setup_instructions = (
            f"Add a {st_name} ({proto_name}) tunnel on playit.gg pointing to local address "
            f"127.0.0.1:{target.local_port}."
        )
    return {
        "id": target.id,
        "exposure_id": target.exposure_id,
        "protocol": target.protocol.value,
        "service_type": target.service_type.value,
        "local_port": target.local_port,
        "public_address": (
            None
            if target.error_code == TEARDOWN_PENDING
            or (target.error_code == PENDING_START_CODE and method != ExposureMethod.PORT_FORWARD)
            else target.public_address
        ),
        "dashboard_url": dashboard_url,
        "setup_instructions": setup_instructions,
        "status": target.status.value,
        "error_code": target.error_code,
        "error_message": target.error_message,
        "updated_at": target.updated_at.isoformat() if target.updated_at else None,
    }


def _exposure_payload(
    exposure: ServerExposure,
    *,
    branch_context: dict[str, Any] | None = None,
) -> dict:
    ctx = branch_context or {}
    allocated_port = ctx.get("game_port")
    java = next((t for t in exposure.targets if t.service_type == ServiceType.JAVA), None)
    if allocated_port is None and java:
        allocated_port = java.local_port

    upnp_status = None
    detected_wan_ip = None
    error_code = None
    error_message = None
    for t in exposure.targets:
        if t.error_code:
            error_code = t.error_code
            error_message = t.error_message
            if t.error_code == "CGNAT_DETECTED":
                upnp_status = "CGNAT_DETECTED"
                import re as _re

                m = _re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", t.error_message or "")
                if m:
                    detected_wan_ip = m.group(0)
            break
    if _manual_java_host(exposure):
        upnp_status = "MANUAL"
    elif upnp_status is None and exposure.method == ExposureMethod.PORT_FORWARD:
        if exposure.aggregate_status == ExposureStatus.ACTIVE:
            upnp_status = "ACTIVE"
        elif exposure.aggregate_status == ExposureStatus.ERROR:
            upnp_status = "ERROR"
        else:
            upnp_status = "IDLE"

    srv_hint = None
    fqdn = _manual_java_host(exposure)
    if exposure.subdomain_prefix and exposure.base_domain:
        fqdn = f"{exposure.subdomain_prefix}.{exposure.base_domain}"
    if fqdn and exposure.srv_record_enabled and not fqdn[-1].isdigit() and java:
        ext_port = _extract_target_external_port(java)
        srv_hint = f"_minecraft._tcp.{fqdn} 300 IN SRV 0 5 {ext_port} {fqdn}"

    reported_method = (
        "none"
        if exposure.desired_state == DesiredState.DISABLED
        and exposure.method == ExposureMethod.PORT_FORWARD
        else exposure.method.value
    )

    if error_code is None and exposure.aggregate_status == ExposureStatus.PENDING_START:
        error_code = PENDING_START_CODE
        error_message = _pending_start_message(exposure.branch_name)

    return {
        "server_id": exposure.server_id,
        "branch_name": exposure.branch_name,
        "branch_runtime_status": ctx.get("branch_runtime_status"),
        "allocated_game_port": allocated_port,
        "allocated_port_set": ctx.get("allocated_port_set"),
        "method": reported_method,
        "desired_state": exposure.desired_state.value,
        "aggregate_status": exposure.aggregate_status.value,
        "pending_start": exposure.aggregate_status == ExposureStatus.PENDING_START,
        "last_error": error_message if exposure.aggregate_status == ExposureStatus.ERROR else None,
        "error_code": error_code,
        "error_message": error_message,
        "cloudflare_tunnel_id": exposure.cloudflare_tunnel_id,
        "has_cloudflare_credentials": exposure.has_cloudflare_credentials,
        "cloudflare_mode": exposure.cloudflare_mode,
        "subdomain_prefix": exposure.subdomain_prefix,
        "base_domain": exposure.base_domain,
        "srv_record_enabled": exposure.srv_record_enabled,
        "srv_record_hint": srv_hint,
        "ephemeral": exposure.ephemeral,
        "upnp_status": upnp_status,
        "detected_wan_ip": detected_wan_ip,
        "targets": [_target_payload(t, method=exposure.method) for t in exposure.targets],
    }
