import asyncio
import contextlib
import ipaddress
import socket
from datetime import UTC, datetime

import dns.asyncresolver
import dns.exception
import dns.resolver
from fastapi import APIRouter, Depends, Query

from app.api.deps import (
    get_command_bus,
    get_query_bus,
    require_exposure_grant,
    require_owner,
    require_permission,
)
from app.api.errors import check_command_result
from app.api.v1.schemas.exposure import (
    AgentStatusResponse,
    ClaimResponse,
    PanelExposureResponse,
    PanelExposureUpdateRequest,
    ReconcileRequest,
    RegisteredPortCreateRequest,
    RegisteredPortResponse,
    ServerExposureResponse,
    ServerExposureStateUpdateRequest,
    ServerExposureUpdateRequest,
    StopAllResponse,
    TargetCreateRequest,
    TargetResponse,
    TargetUpdateRequest,
)
from app.core.command_bus import CommandBus
from app.core.query_bus import QueryBus
from app.modules.exposure.application import (
    CreateExposureTargetCommand,
    DeleteServerPortCommand,
    DisableServerExposureCommand,
    EnableServerExposureCommand,
    GenerateClaimCommand,
    GetAgentStatusQuery,
    GetPanelExposureQuery,
    GetServerExposureQuery,
    ListExposureTargetsQuery,
    ListServerPortsQuery,
    ReconcileExposureCommand,
    RegisterServerPortCommand,
    RemoveCredentialsCommand,
    RemoveServerExposureCommand,
    ResetAgentCommand,
    RestartAgentCommand,
    SetPanelExposureCommand,
    SetServerExposureCommand,
    StopAllExposuresCommand,
    UpdateExposureTargetCommand,
)

router = APIRouter(prefix="/api/v1", tags=["exposure"])

__all__ = ["router"]


@router.get("/exposure/agent", response_model=AgentStatusResponse)
async def get_agent_status(
    query_bus: QueryBus = Depends(get_query_bus),  # noqa: B008
    _current_user: dict = Depends(require_permission("exposure.credentials.manage")),  # noqa: B008
) -> AgentStatusResponse:
    return AgentStatusResponse(**await query_bus.ask(GetAgentStatusQuery()))


@router.post("/exposure/agent/claim", response_model=ClaimResponse, status_code=201)
async def generate_claim(
    restart: bool = False,
    force: bool = False,
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
    current_user: dict = Depends(require_owner()),  # noqa: B008
) -> ClaimResponse:
    result = await command_bus.send(
        GenerateClaimCommand(actor_id=current_user.get("user_id", ""), restart=restart, force=force)
    )
    return ClaimResponse(**check_command_result(result))


@router.post("/exposure/agent/reset", response_model=AgentStatusResponse)
async def reset_agent(
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
    current_user: dict = Depends(require_owner()),  # noqa: B008
) -> AgentStatusResponse:
    result = await command_bus.send(ResetAgentCommand(actor_id=current_user.get("user_id", "")))
    return AgentStatusResponse(**check_command_result(result))


@router.post("/exposure/agent/restart", response_model=AgentStatusResponse)
async def restart_agent(
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
    current_user: dict = Depends(require_permission("exposure.credentials.manage")),  # noqa: B008
) -> AgentStatusResponse:
    result = await command_bus.send(RestartAgentCommand(actor_id=current_user.get("user_id", "")))
    return AgentStatusResponse(**check_command_result(result))


@router.post("/exposure/agent/reconcile")
async def reconcile_exposure(
    body: ReconcileRequest | None = None,
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
    current_user: dict = Depends(require_permission("exposure.credentials.manage")),  # noqa: B008
) -> dict:
    scope = body.scope if body else "server"
    result = await command_bus.send(
        ReconcileExposureCommand(scope=scope, actor_id=current_user.get("user_id", ""))
    )
    return check_command_result(result)


@router.post("/exposure/stop-all", response_model=StopAllResponse)
async def stop_all_exposures(
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
    current_user: dict = Depends(require_owner()),  # noqa: B008
) -> StopAllResponse:
    result = await command_bus.send(
        StopAllExposuresCommand(actor_id=current_user.get("user_id", ""))
    )
    return StopAllResponse(**check_command_result(result))


@router.post("/exposure/credentials/remove")
async def remove_credentials(
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
    current_user: dict = Depends(require_owner()),  # noqa: B008
) -> dict:
    result = await command_bus.send(
        RemoveCredentialsCommand(actor_id=current_user.get("user_id", ""))
    )
    return check_command_result(result)


def _to_panel_exposure_response(data: dict) -> PanelExposureResponse:
    """Project internal panel payload onto API schema without ever returning secrets."""
    payload = dict(data)
    has_creds = bool(payload.pop("has_cloudflare_credentials", False))
    ephemeral = bool(payload.get("ephemeral", False))
    method = payload.get("method")
    if method == "cloudflare_tunnel":
        is_quick = ephemeral or payload.get("cloudflare_tunnel_id") == "quick"
        cf_mode = "quick" if is_quick else "token"
    else:
        cf_mode = None
    payload["token_configured"] = has_creds
    payload["cloudflare_mode"] = cf_mode
    payload["ephemeral"] = ephemeral
    return PanelExposureResponse(**payload)


@router.get("/exposure/panel", response_model=PanelExposureResponse)
async def get_panel_exposure(
    query_bus: QueryBus = Depends(get_query_bus),  # noqa: B008
    _current_user: dict = Depends(require_owner()),  # noqa: B008
) -> PanelExposureResponse:
    return _to_panel_exposure_response(await query_bus.ask(GetPanelExposureQuery()))


@router.put("/exposure/panel", response_model=PanelExposureResponse)
async def set_panel_exposure(
    body: PanelExposureUpdateRequest,
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
    current_user: dict = Depends(require_owner()),  # noqa: B008
) -> PanelExposureResponse:
    result = await command_bus.send(
        SetPanelExposureCommand(
            method=body.method,
            desired_state=body.desired_state,
            cloudflare_mode=body.cloudflare_mode,
            cloudflare_token=body.cloudflare_token,
            hostname=body.hostname,
            external_port=body.external_port,
            actor_id=current_user.get("user_id", ""),
        )
    )
    return _to_panel_exposure_response(check_command_result(result))


def _resolve_public_probe_ip(host: str) -> str | None:
    """Resolve once and return only a pinned, globally routable destination."""
    cleaned = host.strip().strip("[]").lower().rstrip(".")
    if not cleaned:
        return None
    try:
        literal = ipaddress.ip_address(cleaned.split("%", 1)[0])
        if not literal.is_global or literal.is_multicast:
            return None
        return str(literal)
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(cleaned, None, type=socket.SOCK_STREAM)
        addresses = [ipaddress.ip_address(info[4][0].split("%", 1)[0]) for info in infos]
    except (OSError, ValueError):
        return None
    if not addresses or any(not ip.is_global or ip.is_multicast for ip in addresses):
        return None
    return str(addresses[0])


def _is_blocked_ssrf_probe_host(host: str) -> bool:
    """Return True if host is empty, non-public, or resolves to any non-global address."""
    return _resolve_public_probe_ip(host) is None


def _parse_probe_host_port(result: dict) -> tuple[str, int | None] | None:
    """Resolve the (host, port) target for a live Minecraft SLP reachability probe."""
    targets = result.get("targets") or []
    if result.get("desired_state") == "ENABLED" and result.get("method") != "cloudflare_tcp":
        primary = next(
            (
                target for target in targets
                if target.get("service_type") == "java"
                and target.get("protocol") == "tcp"
                and target.get("status") == "ACTIVE"
            ),
            None,
        )
        if primary is None:
            return None
        raw_addr = (primary.get("public_address") or "").strip()
        if raw_addr:
            clean = raw_addr
            if "://" in clean:
                clean = clean.split("://", 1)[1]
            clean = clean.split("/", 1)[0].strip()
            if clean:
                if clean.startswith("[") and "]" in clean:
                    host, _, suffix = clean[1:].partition("]")
                elif clean.count(":") == 1:
                    host, _, port = clean.partition(":")
                    suffix = f":{port}"
                else:
                    host, suffix = clean, ""
                if not host:
                    return None
                if not suffix:
                    return host, None
                if not suffix.startswith(":") or not suffix[1:].isdecimal() or len(suffix) > 6:
                    return None
                port_val = int(suffix[1:])
                if 1 <= port_val <= 65535:
                    return host, port_val
    return None


async def _java_endpoint(host: str, port: int | None) -> tuple[str, int]:
    if port is not None:
        return host, port
    try:
        ipaddress.ip_address(host)
    except ValueError:
        try:
            answer = await dns.asyncresolver.resolve(
                f"_minecraft._tcp.{host.rstrip('.')}.", "SRV", lifetime=2.0, search=False
            )
        except (dns.resolver.NoAnswer, dns.resolver.NXDOMAIN):
            if host.rstrip(".").lower().endswith((".ply.gg", ".playit.gg", ".playit.plus")):
                raise
            return host, 25565
        record = min(answer, key=lambda srv: srv.priority)
        target = str(record.target).rstrip(".")
        if not target or not 1 <= record.port <= 65535:
            raise dns.exception.DNSException("Minecraft service unavailable") from None
        return target, record.port
    return host, 25565


_RUNNING_SERVER_STATUSES = {"running", "online"}
_PLAYIT_DNS_PENDING_WINDOW_SECONDS = 180.0


def _is_within_playit_dns_pending_window(result: dict, now: datetime) -> bool:
    """Return True while a newly updated PlayIt target is still within DNS propagation grace."""
    targets = result.get("targets") or []
    java_target = next(
        (
            t
            for t in targets
            if t.get("service_type") == "java" and t.get("protocol") == "tcp"
        ),
        None,
    )
    raw_updated = (java_target or {}).get("updated_at")
    if raw_updated is None:
        return True
    parsed: datetime | None = None
    if isinstance(raw_updated, datetime):
        parsed = raw_updated
    elif isinstance(raw_updated, str) and raw_updated.strip():
        try:
            parsed = datetime.fromisoformat(raw_updated.strip().replace("Z", "+00:00"))
        except ValueError:
            return True
    if parsed is None:
        return True
    parsed = parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    return (now - parsed).total_seconds() <= _PLAYIT_DNS_PENDING_WINDOW_SECONDS


def _trigger_playit_reconcile_nonblocking() -> None:
    """Schedule a throttled background PlayIt reconcile without blocking the probe response."""
    with contextlib.suppress(Exception):
        from app.modules.exposure.infrastructure.playit_agent import get_playit_supervisor

        supervisor = get_playit_supervisor()
        if supervisor.is_running:
            supervisor.schedule_reconcile()


def _probe_server_running(result: dict) -> bool | None:
    """Return True/False when runtime status is known, else None (unknown)."""
    raw = result.get("branch_runtime_status")
    if raw is None:
        return None
    return str(raw).strip().lower() in _RUNNING_SERVER_STATUSES


def _classify_probe_prerequisite(result: dict) -> tuple[str, str, str, str] | None:
    """Return (state, probe_reason, summary, detail) when a live probe must not run."""
    method = str(result.get("method") or "none")
    if method == "cloudflare_tcp":
        return (
            "unsupported_method",
            "unsupported_method",
            "Reachability testing is not available for Cloudflare TCP.",
            "Players connect through Cloudflare TCP client software, so this panel "
            "cannot test a public Java address directly.",
        )
    if result.get("desired_state") != "ENABLED":
        return (
            "not_configured",
            "not_configured",
            "Public exposure is not turned on.",
            "Turn on a tunnel or port forwarding method, then test reachability.",
        )
    targets = result.get("targets") or []
    java_target = next(
        (
            t
            for t in targets
            if t.get("service_type") == "java" and t.get("protocol") == "tcp"
        ),
        None,
    )
    if result.get("pending_start") or result.get("aggregate_status") == "PENDING_START":
        return (
            "pending_start",
            "pending_start",
            "Tunnel will activate when the server starts.",
            "The exposure is saved and will activate automatically when this server starts.",
        )
    java_status = str((java_target or {}).get("status") or "").upper()
    aggregate_status = str(result.get("aggregate_status") or "").upper()
    resolvable_endpoint = bool(
        java_target is not None
        and java_status == "ACTIVE"
        and str(java_target.get("public_address") or "").strip()
    )
    if aggregate_status == "CLAIM_REQUIRED" or java_status == "CLAIM_REQUIRED":
        return (
            "claim_required",
            "claim_required",
            "Tunnel claim required before reachability can be tested.",
            "Claim the playit.gg host agent before testing a public address.",
        )
    if (aggregate_status == "ERROR" or java_status == "ERROR") and not resolvable_endpoint:
        detail_parts = [
            str(result.get("error_message") or "").strip(),
            str((java_target or {}).get("error_message") or "").strip(),
        ]
        detail = " ".join(part for part in detail_parts if part) or (
            "The tunnel is in an error state and has no resolvable public address."
        )
        return (
            "error",
            "error",
            "Tunnel is in error state — fix the tunnel before testing reachability.",
            detail,
        )
    if (
        result.get("aggregate_status") == "STARTING"
        or (java_target is not None and java_target.get("status") == "STARTING")
        or (
            java_target is not None
            and not str(java_target.get("public_address") or "").strip()
        )
    ):
        return (
            "tunnel_starting",
            "tunnel_starting",
            "Tunnel is still starting — wait a moment and try again.",
            "The public connection address has not been assigned yet.",
        )
    if result.get("branch_runtime_status") == "starting":
        return (
            "tunnel_starting", "starting", "Server is starting.",
            "Wait for Minecraft to finish starting before testing reachability.",
        )
    if _probe_server_running(result) is False:
        return (
            "server_offline",
            "server_offline",
            "Server is offline — start the server before testing reachability.",
            "An active tunnel cannot reach a Minecraft server that is not running.",
        )
    if java_target is None:
        return (
            "not_configured",
            "not_configured",
            "No public Java address is configured yet.",
            "Enable an exposure method so players have a public address to connect to.",
        )
    return None


@router.get(
    "/servers/{server_id}/exposure",
    response_model=ServerExposureResponse,
)
async def get_server_exposure(
    server_id: str,
    branch: str | None = Query(default=None),
    probe: bool = Query(default=False),
    query_bus: QueryBus = Depends(get_query_bus),  # noqa: B008
    _current_user: dict = Depends(require_exposure_grant("server.{id}.exposure.view")),  # noqa: B008
) -> ServerExposureResponse:
    result = await query_bus.ask(
        GetServerExposureQuery(server_id=server_id, branch_name=branch or "main")
    )
    if probe:
        from app.modules.versioning.infrastructure.mc_slp import probe_minecraft_slp

        observation = {
            "reachable": None,
            "target_address": "",
            "vantage": "panel_host",
            "protocol": "java_status_tcp",
            "observed_at": datetime.now(UTC),
        }
        prerequisite = _classify_probe_prerequisite(result)
        if prerequisite is not None:
            state, probe_reason, summary, detail = prerequisite
            java_target = next(
                (
                    t
                    for t in (result.get("targets") or [])
                    if t.get("service_type") == "java" and t.get("protocol") == "tcp"
                ),
                None,
            )
            observation.update(
                state=state,
                probe_reason=probe_reason,
                summary=summary,
                detail=detail,
                error=summary,
                target_address=str(
                    (java_target or {}).get("public_address") or ""
                ).strip(),
            )
        else:
            parsed = _parse_probe_host_port(result)
            probe_ip = None
            lookup_error = None
            if parsed is not None:
                handshake_host = parsed[0]
                try:
                    host, port = await _java_endpoint(*parsed)
                    # Pin the final destination, never the pre-SRV name.
                    probe_ip = await asyncio.wait_for(
                        asyncio.to_thread(_resolve_public_probe_ip, host), timeout=2
                    )
                except (dns.resolver.NoAnswer, dns.resolver.NXDOMAIN):
                    now_utc = datetime.now(UTC)
                    if _is_within_playit_dns_pending_window(result, now_utc):
                        observation.update(
                            state="tunnel_starting",
                            probe_reason="dns_pending",
                            summary="Waiting for the PlayIt DNS record to propagate.",
                            detail="Try again after the Minecraft service record is published.",
                            target_address=handshake_host,
                        )
                    else:
                        _trigger_playit_reconcile_nonblocking()
                        observation.update(
                            reachable=False,
                            state="unreachable",
                            probe_reason="dns_not_found",
                            summary=(
                                "The PlayIt DNS record could not be found. "
                                "The tunnel may be stale or removed — click Reconcile to re-sync."
                            ),
                            detail=(
                                "DNS lookup for the assigned PlayIt hostname returned no record "
                                "after the propagation window elapsed. A background reconcile "
                                "has been triggered."
                            ),
                            error="The PlayIt DNS record could not be found.",
                            target_address=handshake_host,
                        )
                    return ServerExposureResponse(**{**result, "reachability": observation})
                except (TimeoutError, dns.exception.Timeout):
                    lookup_error = "DNS lookup timed out. No connection was made."
                except dns.exception.DNSException:
                    lookup_error = "Minecraft service lookup failed. No connection was made."
            if lookup_error:
                observation.update(
                    state="error",
                    probe_reason="dns_lookup_failed",
                    summary=lookup_error,
                    error=lookup_error,
                    target_address=handshake_host,
                )
            elif parsed is None:
                observation.update(
                    state="not_configured",
                    probe_reason="not_configured",
                    summary="No eligible public Java address could be tested.",
                    detail="No eligible public Java/TCP endpoint could be tested.",
                    error="No eligible public Java/TCP endpoint could be tested.",
                )
            elif probe_ip is None:
                observation.update(
                    state="unreachable",
                    probe_reason="address_not_public",
                    summary=(
                        "The tunnel address could not be verified as public, "
                        "so no connection was made."
                    ),
                    detail=(
                        "The address did not resolve to a public internet "
                        "address. Testing was skipped for safety."
                    ),
                    error=(
                        "The tunnel address could not be verified as a "
                        "public internet address."
                    ),
                    target_address=f"[{host}]:{port}" if ":" in host else f"{host}:{port}",
                )
            else:
                slp = await probe_minecraft_slp(
                    probe_ip, port, timeout_seconds=4.0, handshake_host=handshake_host
                )
                live_state = "reachable" if slp.reachable else "unreachable"
                observation.update(
                    reachable=slp.reachable,
                    state=live_state,
                    probe_reason=live_state,
                    summary=(
                        "Reachable — the Minecraft server responded."
                        if slp.reachable
                        else "Unreachable — the Minecraft server did not respond."
                    ),
                    detail=slp.error,
                    target_address=f"[{host}]:{port}" if ":" in host else f"{host}:{port}",
                    resolved_ip=probe_ip,
                    latency_ms=slp.latency_ms,
                    version_name=slp.version_name,
                    protocol_version=slp.protocol_version,
                    players_online=slp.players_online,
                    players_max=slp.players_max,
                    motd=slp.motd,
                    error=slp.error,
                )
        result = {**result, "reachability": observation}
    return ServerExposureResponse(**result)


@router.put(
    "/servers/{server_id}/exposure",
    response_model=ServerExposureResponse,
)
async def set_server_exposure(
    server_id: str,
    body: ServerExposureUpdateRequest,
    branch: str | None = Query(default=None),
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
    current_user: dict = Depends(require_exposure_grant("server.{id}.exposure")),  # noqa: B008
) -> ServerExposureResponse:
    result = await command_bus.send(
        SetServerExposureCommand(
            server_id=server_id,
            branch_name=branch or "main",
            method=body.method,
            desired_state=body.desired_state,
            cloudflare_mode=body.cloudflare_mode,
            cloudflare_token=body.cloudflare_token,
            hostname=body.hostname,
            subdomain_prefix=body.subdomain_prefix,
            base_domain=body.base_domain,
            srv_record_enabled=body.srv_record_enabled,
            external_port=body.external_port,
            acknowledged_warning=body.acknowledged_warning,
            actor_id=current_user.get("user_id", ""),
        )
    )
    return ServerExposureResponse(**check_command_result(result))


@router.patch(
    "/servers/{server_id}/exposure",
    response_model=ServerExposureResponse,
)
async def set_server_exposure_state(
    server_id: str,
    body: ServerExposureStateUpdateRequest,
    branch: str | None = Query(default=None),
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
    _current_user: dict = Depends(require_exposure_grant("server.{id}.exposure")),  # noqa: B008
) -> ServerExposureResponse:
    if body.desired_state == "ENABLED":
        cmd = EnableServerExposureCommand(
            server_id=server_id,
            branch_name=branch or "main",
            cloudflare_token=body.cloudflare_token,
            hostname=body.hostname,
            acknowledged_warning=body.acknowledged_warning,
        )
    else:
        cmd = DisableServerExposureCommand(server_id=server_id, branch_name=branch or "main")
    result = await command_bus.send(cmd)
    return ServerExposureResponse(**check_command_result(result))


@router.delete(
    "/servers/{server_id}/exposure",
    status_code=204,
)
async def remove_server_exposure(
    server_id: str,
    branch: str | None = Query(default=None),
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
    current_user: dict = Depends(require_exposure_grant("server.{id}.exposure")),  # noqa: B008
) -> None:
    effective_branch = branch if isinstance(branch, str) and branch else "main"
    result = await command_bus.send(
        RemoveServerExposureCommand(
            server_id=server_id,
            branch_name=effective_branch,
            actor_id=current_user.get("user_id", ""),
        )
    )
    check_command_result(result)


@router.get(
    "/servers/{server_id}/exposure/targets",
    response_model=list[TargetResponse],
)
async def list_exposure_targets(
    server_id: str,
    branch: str | None = Query(default=None),
    query_bus: QueryBus = Depends(get_query_bus),  # noqa: B008
    _current_user: dict = Depends(require_exposure_grant("server.{id}.exposure.view")),  # noqa: B008
) -> list[TargetResponse]:
    return [
        TargetResponse(**t)
        for t in await query_bus.ask(
            ListExposureTargetsQuery(server_id=server_id, branch_name=branch or "main")
        )
    ]


@router.post(
    "/servers/{server_id}/exposure/targets",
    response_model=TargetResponse,
    status_code=201,
)
async def create_exposure_target(
    server_id: str,
    body: TargetCreateRequest | None = None,
    branch: str | None = Query(default=None),
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
    current_user: dict = Depends(require_exposure_grant("server.{id}.exposure")),  # noqa: B008
) -> TargetResponse:
    result = await command_bus.send(
        CreateExposureTargetCommand(
            server_id=server_id,
            branch_name=branch or "main",
            service_type=body.service_type if body else "java",
            protocol=body.protocol if body else None,
            local_port=body.local_port if body else None,
            public_address=body.public_address if body else None,
            actor_id=current_user.get("user_id", ""),
        )
    )
    return TargetResponse(**check_command_result(result))


@router.put(
    "/servers/{server_id}/exposure/targets/{target_id}",
    response_model=TargetResponse,
)
async def update_exposure_target(
    server_id: str,
    target_id: str,
    body: TargetUpdateRequest,
    branch: str | None = Query(default=None),
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
    current_user: dict = Depends(require_exposure_grant("server.{id}.exposure")),  # noqa: B008
) -> TargetResponse:
    result = await command_bus.send(
        UpdateExposureTargetCommand(
            server_id=server_id,
            branch_name=branch or "main",
            target_id=target_id,
            public_address=body.public_address,
            actor_id=current_user.get("user_id", ""),
        )
    )
    return TargetResponse(**check_command_result(result))


@router.get(
    "/servers/{server_id}/ports",
    response_model=list[RegisteredPortResponse],
)
async def list_server_ports(
    server_id: str,
    query_bus: QueryBus = Depends(get_query_bus),  # noqa: B008
    _current_user: dict = Depends(require_exposure_grant("server.{id}.exposure.view")),  # noqa: B008
) -> list[RegisteredPortResponse]:
    result = await query_bus.ask(ListServerPortsQuery(server_id=server_id))
    return [RegisteredPortResponse(**p) for p in result]


@router.post(
    "/servers/{server_id}/ports",
    response_model=RegisteredPortResponse,
    status_code=201,
)
async def register_server_port(
    server_id: str,
    body: RegisteredPortCreateRequest,
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
    current_user: dict = Depends(require_exposure_grant("server.{id}.exposure")),  # noqa: B008
) -> RegisteredPortResponse:
    result = await command_bus.send(
        RegisterServerPortCommand(
            server_id=server_id,
            service_type=body.service_type,
            protocol=body.protocol,
            port=body.port,
            name=body.name,
            actor_id=current_user.get("user_id", ""),
        )
    )
    return RegisteredPortResponse(**check_command_result(result))


@router.delete(
    "/servers/{server_id}/ports/{port_id}",
    status_code=204,
)
async def delete_server_port(
    server_id: str,
    port_id: str,
    branch: str | None = Query(default=None),
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
    current_user: dict = Depends(require_exposure_grant("server.{id}.exposure")),  # noqa: B008
) -> None:
    result = await command_bus.send(
        DeleteServerPortCommand(
            server_id=server_id,
            port_id=port_id,
            branch_name=branch,
            actor_id=current_user.get("user_id", ""),
        )
    )
    check_command_result(result)
