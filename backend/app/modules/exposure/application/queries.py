from __future__ import annotations

import asyncio
import os
import stat
from datetime import UTC, datetime

from app.core.exceptions import NotFoundError
from app.core.identity import IDENTITY
from app.core.persistence.unit_of_work import UnitOfWork
from app.core.query_bus import Query, QueryHandler
from app.modules.auth.infrastructure.repository import SQLSystemStateRepository
from app.modules.exposure.application.commands import (
    _agent_payload,
    _exposure_payload,
    _fold_aggregate,
    _panel_payload,
    _target_payload,
    resolve_server_branch_exposure_context,
)
from app.modules.exposure.domain.repository import (
    HostAgentRepository,
    PanelExposureRepository,
    ServerExposureRepository,
)
from app.modules.exposure.infrastructure.repository import (
    SQLHostAgentRepository,
    SQLPanelExposureRepository,
    SQLServerExposureRepository,
    SQLServerRegisteredPortRepository,
)
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import ServerId


async def _observe_network(server, ctx: dict, routes: list[dict]) -> dict:
    """Observe exact managed Docker publishes, not the container's listening sockets."""
    from app.modules.server.infrastructure.providers.docker import DockerProvider

    runtime = server.runtime
    is_docker = ctx["is_branch"] or (runtime is not None and runtime.provider == "docker")
    observed = {
        "observed_at": datetime.now(UTC),
        "service_bind": "unknown",
        "docker_publish": "unknown" if is_docker else "not_applicable",
        "bindings": [],
    }
    if not is_docker or not ctx.get("container_id"):
        return observed
    try:
        record = await asyncio.wait_for(
            DockerProvider()._inspect_container_json(ctx["container_id"]), timeout=2.0
        )
    except (OSError, TimeoutError):
        return observed
    if not record:
        return observed
    prefix = IDENTITY.docker_label_prefix_new
    labels = (record.get("Config") or {}).get("Labels") or {}
    if labels.get(f"{prefix}.managed") != "true" or (
        labels.get(f"{prefix}.server_id") != str(server.id)
    ):
        return observed
    if ctx["is_branch"]:
        if (
            labels.get(f"{prefix}.branch_name") != ctx["branch_name"]
            or labels.get(f"{prefix}.runtime_id") != ctx["runtime_id"]
        ):
            return observed
    elif labels.get(f"{prefix}.branch_name"):
        return observed
    running = (record.get("State") or {}).get("Running")
    config, field = ("NetworkSettings", "Ports") if running else ("HostConfig", "PortBindings")
    published = (record.get(config) or {}).get(field)
    if not isinstance(published, dict):
        return observed
    expected = {(target["local_port"], target["protocol"]) for target in routes}
    expected.add((ctx["game_port"], "tcp"))
    for endpoint, entries in published.items():
        port, _, protocol = endpoint.partition("/")
        for entry in entries or ():
            address, host_port = entry.get("HostIp"), entry.get("HostPort")
            if port.isdecimal() and str(host_port).isdecimal() and (
                int(host_port), protocol
            ) in expected:
                observed["bindings"].append(
                    {
                        "address": address or None,
                        "host_port": int(host_port),
                        "container_port": int(port),
                        "protocol": protocol,
                    }
                )
    observed["docker_publish"] = "observed" if running else "configured"
    return observed


def _game_security_warnings(server, ctx: dict) -> list[str]:
    if ctx["is_branch"]:
        from app.core.allowlist import open_safe_path_fd
        from app.modules.server.application.branch_settings import _parse_properties_text

        unknown = [
            "Branch authentication and whitelist state are unknown; "
            "verify server.properties."
        ]
        root = getattr(getattr(server, "deployment", None), "root_path", None)
        if not root or not ctx.get("branch_name"):
            return unknown
        try:
            fd = open_safe_path_fd(
                str(root), f".onx/worktrees/{ctx['branch_name']}/server.properties",
                flags=os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            )
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    return unknown
                data = stream.read(65537)
            if len(data) > 65536:
                return unknown
            props = _parse_properties_text(data.decode("utf-8"))
        except (OSError, ValueError):
            return unknown
        online = props.get("online-mode", "true").lower() == "true"
        whitelist = not ctx.get("allow_public_test_join", False) or (
            props.get("white-list", "false").lower() == "true"
        )
    else:
        online = server.properties.online_mode
        whitelist = server.properties.whitelist
    warnings = []
    if not online:
        warnings.append("online-mode=false: Minecraft does not verify player identities.")
    if not whitelist:
        warnings.append("The Minecraft whitelist is not enabled.")
    return warnings



class GetServerExposureQuery(Query):
    server_id: str
    branch_name: str = "main"


class GetServerExposureHandler(QueryHandler[GetServerExposureQuery]):
    async def handle(self, query: GetServerExposureQuery) -> dict:
        async with UnitOfWork() as uow:
            repo: ServerExposureRepository = SQLServerExposureRepository(uow.session)
            server_repo = SQLServerRepository(uow.session)
            server = await server_repo.get(ServerId(query.server_id))
            if server is None:
                raise NotFoundError(
                    f"Server {query.server_id} not found",
                )

            ctx = await resolve_server_branch_exposure_context(
                uow.session, server, query.branch_name
            )
            exposure = await repo.get(query.server_id, branch_name=ctx["branch_name"])
            if exposure is None:
                payload = {
                    "server_id": query.server_id,
                    "branch_name": ctx["branch_name"],
                    "branch_runtime_status": ctx.get("branch_runtime_status"),
                    "allocated_game_port": ctx.get("game_port"),
                    "allocated_port_set": ctx.get("allocated_port_set"),
                    "method": "none",
                    "desired_state": "DISABLED",
                    "aggregate_status": "DISABLED",
                    "error_code": None,
                    "error_message": None,
                    "cloudflare_tunnel_id": None,
                    "has_cloudflare_credentials": False,
                    "cloudflare_mode": None,
                    "subdomain_prefix": None,
                    "base_domain": None,
                    "srv_record_enabled": False,
                    "srv_record_hint": None,
                    "ephemeral": False,
                    "upnp_status": "IDLE",
                    "detected_wan_ip": None,
                    "targets": [],
                }
            else:
                _fold_aggregate(exposure)
                payload = _exposure_payload(exposure, branch_context=ctx)
        payload["game_security_warnings"] = _game_security_warnings(server, ctx)
        payload["network_observation"] = await _observe_network(server, ctx, payload["targets"])
        return payload


class GetAgentStatusQuery(Query):
    pass


class GetAgentStatusHandler(QueryHandler[GetAgentStatusQuery]):
    async def handle(self, _query: GetAgentStatusQuery) -> dict:
        async with UnitOfWork() as uow:
            repo: HostAgentRepository = SQLHostAgentRepository(uow.session)
            agent = await repo.get()
            return _agent_payload(agent)


class GetPanelExposureQuery(Query):
    pass


class GetPanelExposureHandler(QueryHandler[GetPanelExposureQuery]):
    async def handle(self, _query: GetPanelExposureQuery) -> dict:
        async with UnitOfWork() as uow:
            repo: PanelExposureRepository = SQLPanelExposureRepository(uow.session)
            state_repo = SQLSystemStateRepository(uow.session)
            panel = await repo.get()
            system_state = await state_repo.get()
            access_mode = system_state.access_mode

        return _panel_payload(panel, access_mode=access_mode)


class ListExposureTargetsQuery(Query):
    server_id: str
    branch_name: str = "main"


class ListExposureTargetsHandler(QueryHandler[ListExposureTargetsQuery]):
    async def handle(self, query: ListExposureTargetsQuery) -> list[dict]:
        async with UnitOfWork() as uow:
            repo: ServerExposureRepository = SQLServerExposureRepository(uow.session)
            exposure = await repo.get(query.server_id, branch_name=query.branch_name)
            if exposure is None:
                raise NotFoundError(
                    f"Exposure not found for server {query.server_id}",
                )
            return [_target_payload(t, method=exposure.method) for t in exposure.targets]


class ListServerPortsQuery(Query):
    server_id: str


class ListServerPortsHandler(QueryHandler[ListServerPortsQuery]):
    async def handle(self, query: ListServerPortsQuery) -> list[dict]:
        async with UnitOfWork() as uow:
            ports_repo = SQLServerRegisteredPortRepository(uow.session)
            ports = await ports_repo.list_for_server(query.server_id)
            return [
                {
                    "id": p.id,
                    "server_id": p.server_id,
                    "service_type": p.service_type,
                    "protocol": p.protocol,
                    "port": p.port,
                    "name": p.name,
                    "created_at": p.created_at.isoformat() if p.created_at else None,
                    "updated_at": p.updated_at.isoformat() if p.updated_at else None,
                }
                for p in ports
            ]
